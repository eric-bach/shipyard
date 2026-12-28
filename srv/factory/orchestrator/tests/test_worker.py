import json
import os
import sys
import time

from unittest.mock import Mock

import pytest
import requests

DONE = json.dumps({"result": "All good\nFACTORY_STATUS: DONE"})


# --- Test isolation ---
def test_external_calls_are_blocked(worker):
    with pytest.raises(AssertionError, match="HTTP"):
        requests.get("https://jira.example.test")
    with pytest.raises(AssertionError, match="subprocess"):
        worker.subprocess.run(["git", "status"])
    with pytest.raises(AssertionError, match="Slack"):
        worker.app.client.chat_postMessage(channel="C", text="hi")


# --- Config parsing ---
@pytest.mark.parametrize(
    "value, expected",
    [("45s", 45), ("15m", 900), ("2h", 7200), (" 10 M ", 600), ("soon", 7), ("90", 7)],
)
def test_parse_timeout_seconds(worker, value, expected):
    assert worker.parse_timeout_seconds(value, default=7) == expected


def write_stage(repo, name, text):
    stages = repo / ".factory" / "stages"
    stages.mkdir(parents=True, exist_ok=True)
    (stages / name).write_text(text, encoding="utf-8")


def test_load_stage_config_matches_board_status(worker, tmp_path):
    write_stage(tmp_path, "notes.md", "no front matter")
    write_stage(tmp_path, "spec.md", "---\nboard_status: Spec\nskill: /factory-spec\n---\nRules")
    write_stage(tmp_path, "plan.md", "---\nboard_status: Plan\nskill: /factory-plan\n---\n")

    assert worker.load_stage_config(tmp_path, "Plan")["skill"] == "/factory-plan"
    assert worker.load_stage_config(tmp_path, "Backlog") is None


def test_load_stage_config_without_stages_dir(worker, tmp_path):
    assert worker.load_stage_config(tmp_path, "Spec") is None


# --- Run and phase state ---
@pytest.mark.parametrize("state", ["running", "done", "failed"])
def test_run_state_is_handled_per_status(worker, state):
    assert not worker.is_already_handled("FAC-1", "Spec")
    worker.set_run_state("FAC-1", "Spec", state)
    assert worker.is_already_handled("FAC-1", "Spec")
    assert not worker.is_already_handled("FAC-1", "Plan")
    assert worker.release_run("FAC-1", "Spec", state)
    assert not worker.is_already_handled("FAC-1", "Spec")


def test_phase_state(worker):
    worker.insert_phase("FAC-1", 2, "FAC-3", "UI", "factory/fac-1-p2", "factory/fac-1-p1")
    worker.insert_phase("FAC-1", 1, "FAC-2", "API", "factory/fac-1-p1", "main")
    worker.insert_phase("FAC-1", 1, "FAC-9", "Duplicate", "other", "main")

    worker.update_phase("FAC-1", 1, "awaiting_review", pr_number=10)
    worker.update_phase("FAC-1", 1, "approved")

    phases = worker.get_phases("FAC-1")
    assert [(p["phase_id"], p["title"], p["state"], p["pr_number"]) for p in phases] == [
        (1, "API", "approved", 10),
        (2, "UI", "pending", None),
    ]


# --- Harness commands, limits and fallback ---
@pytest.fixture
def launch(monkeypatch, worker, tmp_path):
    """Runs a stage with fake CLIs. Returns the launched commands and timeouts."""

    def _launch(stage, exit_codes):
        calls = []
        codes = iter(exit_codes)

        def fake_cli(cmd, cwd, timeout):
            calls.append((cmd, timeout))
            code = next(codes)
            if code == "timeout":
                raise worker.subprocess.TimeoutExpired(cmd, timeout)
            if isinstance(code, str):
                return 0, code, ""
            return code, DONE, ""

        monkeypatch.setattr(worker, "run_cli", fake_cli)
        result = worker.run_stage({"skill": "/factory-spec", "harness": "claude", **stage}, "FAC-1", tmp_path)
        return result, calls

    return _launch


def flag(cmd, name):
    return cmd[cmd.index(name) + 1] if name in cmd else None


def test_failure_without_fallback_is_not_retried(launch):
    result, calls = launch({"harness": "claude", "model": "claude-x"}, [1])
    assert not result.ok
    assert [cmd[0] for cmd, _ in calls] == ["claude"]


def test_success_does_not_use_fallback(launch):
    result, calls = launch({"fallback_harness": "agy"}, [0])
    assert result.ok
    assert [cmd[0] for cmd, _ in calls] == ["claude"]


@pytest.mark.parametrize("fallback_model", [None, "gemini-x"])
def test_fallback_never_gets_primary_model(launch, fallback_model):
    stage = {"model": "claude-x", "fallback_harness": "agy"}
    if fallback_model:
        stage["fallback_model"] = fallback_model
    result, calls = launch(stage, [1, 0])
    assert result.ok
    assert [cmd[0] for cmd, _ in calls] == ["claude", "agy"]
    assert flag(calls[0][0], "--model") == "claude-x"
    assert flag(calls[1][0], "--model") == fallback_model


@pytest.mark.parametrize(
    "limits, expected",
    [
        ({}, 600),
        ({"print_timeout": "20m"}, 1200),
        ({"timeout": "60m"}, 3600),
        ({"timeout": "60m", "print_timeout": "20m"}, 3600),
    ],
)
def test_timeout_keys(launch, limits, expected):
    _, calls = launch(limits, [0])
    assert calls[0][1] == expected + 60


def test_timeout_reaches_agy(launch):
    _, calls = launch({"harness": "agy", "timeout": "60m"}, [0])
    assert flag(calls[0][0], "--print-timeout") == "60m"


def test_claude_turn_and_budget_limits(launch):
    _, calls = launch({"max_turns": 120}, [0])
    assert flag(calls[0][0], "--max-turns") == "120"
    assert "--max-budget-usd" not in calls[0][0]

    _, calls = launch({"max_budget_usd": 7.5}, [0])
    assert flag(calls[0][0], "--max-budget-usd") == "7.5"


def test_process_issue_failure_runs_once(monkeypatch, worker, slack, tmp_path):
    stage = {"harness": "claude", "skill": "/factory-spec", "next_status": "Plan", "done_label": "spec-ready"}
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: stage)
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: tmp_path)
    harnesses = []
    monkeypatch.setattr(
        worker, "run_harness", lambda harness, *args: harnesses.append(harness)
        or worker.StageResult(False, "boom", "claude broke", harness_error=True)
    )

    worker.process_issue(
        {"key": "FAC-1", "fields": {"status": {"name": "Spec"}, "summary": "Thing", "labels": []}}
    )

    assert harnesses == ["claude"]
    assert "failed in `Spec`" in slack.call_args.kwargs["text"]


def test_phase_build_failure_runs_once(monkeypatch, worker, slack, tmp_path):
    worker.insert_phase("FAC-1", 1, "FAC-2", "API", "factory/fac-1-p1", "main")
    monkeypatch.setattr(worker, "checkout_phase_branch", lambda *args: None)
    calls = []

    def fake_harness(harness, skill, skill_args, stage, cwd):
        calls.append((harness, skill_args))
        return worker.StageResult(False, "boom", "claude broke", harness_error=True)

    monkeypatch.setattr(worker, "run_harness", fake_harness)
    stage = {"harness": "claude", "skill": "/factory-build", "next_status": "Review"}
    phase = worker.get_phases("FAC-1")[0]
    worker.run_phase_build("FAC-1", "Thing", "Build", stage, "sandbox", tmp_path, phase, 1)

    assert calls == [("claude", "FAC-1 --phase 1")]
    assert worker.get_phases("FAC-1")[0]["state"] == "failed"
    slack.assert_called_once()


# --- Harness configuration ---
@pytest.mark.parametrize(
    "config, message",
    [
        ({}, "No `harness` set"),
        ({"harness": None}, "No `harness` set"),
        ({"harness": "cluade"}, "Unsupported `harness: cluade`"),
        ({"harness": "claude", "fallback_harness": "agi"}, "Unsupported `fallback_harness: agi`"),
    ],
)
def test_bad_harness_config_stops_before_any_work(monkeypatch, worker, slack, config, message):
    stage = {"board_status": "Build", "skill": "/factory-build", "next_status": "Review", **config}
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: stage)
    # ensure_worktree is not faked: reaching it would hit the blocked subprocess call

    worker.process_issue(
        {"key": "FAC-1", "fields": {"status": {"name": "Build"}, "summary": "Thing", "labels": []}}
    )

    text = slack.call_args.kwargs["text"]
    assert message in text and "'Build'" in text
    assert worker.is_already_handled("FAC-1", "Build")


def test_run_stage_rejects_missing_harness(launch):
    with pytest.raises(ValueError, match="No `harness` set"):
        launch({"harness": None}, [])


def test_missing_model_uses_cli_default(launch):
    result, calls = launch({}, [0])
    assert result.ok
    assert "--model" not in calls[0][0]


# --- Stage outcomes ---
def reply(text, **extra):
    return json.dumps({"result": text, **extra})


@pytest.mark.parametrize("last_line", ["FACTORY_STATUS: DONE", "**FACTORY_STATUS: DONE**", "`FACTORY_STATUS: DONE`\n"])
def test_done_status_succeeds(worker, last_line):
    result = worker.parse_result("claude", 0, reply(f"Summary\n{last_line}"), "")
    assert (result.ok, result.text) == (True, "Summary")


@pytest.mark.parametrize(
    "rc, out, reason, harness_error",
    [
        (0, reply("Stuck\nFACTORY_STATUS: BLOCKED"), "reported `BLOCKED`", False),
        (0, reply("Bad plan\nFACTORY_STATUS: PLAN_INVALID"), "reported `PLAN_INVALID`", False),
        (0, reply("Looks fine to me"), "did not report", False),
        (0, reply("FACTORY_STATUS: DONE\nOne more thing"), "did not report", False),
        (0, reply("I will not say FACTORY_STATUS: DONE"), "did not report", False),
        (0, reply(""), "did not report", False),
        (0, "not json", "unreadable output", True),
        (0, "[1]", "unreadable output", True),
        (1, "", "exited with code 1", True),
        (1, DONE, "exit code 1", True),
        (0, reply("Login failed", is_error=True, subtype="success"), "reported an error", True),
        (1, json.dumps({"subtype": "error_max_turns", "is_error": True}), "`max_turns` limit", True),
    ],
)
def test_other_outcomes_fail_with_reason(worker, rc, out, reason, harness_error):
    result = worker.parse_result("claude", rc, out, "")
    assert not result.ok
    assert reason in result.reason
    assert result.harness_error is harness_error


def test_timeout_is_reported(launch):
    result, _ = launch({"timeout": "30m"}, ["timeout"])
    assert not result.ok
    assert "timed out after 31 minutes" in result.reason


@pytest.mark.parametrize(
    "outcome, harnesses",
    [
        ("timeout", ["claude", "agy"]),
        (reply("FACTORY_STATUS: BLOCKED"), ["claude"]),
        (reply("no status"), ["claude"]),
    ],
)
def test_fallback_only_runs_on_harness_errors(launch, outcome, harnesses):
    _, calls = launch({"fallback_harness": "agy"}, [outcome, 0])
    assert [cmd[0] for cmd, _ in calls] == harnesses


def test_blocked_stage_gets_no_label_or_approve_button(monkeypatch, worker, slack, buttons, tmp_path):
    stage = {"harness": "claude", "skill": "/factory-spec", "next_status": "Plan", "done_label": "spec-ready"}
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: stage)
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: tmp_path)
    monkeypatch.setattr(worker, "run_cli", lambda *args: (0, reply("No ticket\nFACTORY_STATUS: BLOCKED"), ""))

    # add_label is not faked: calling it would hit the blocked HTTP layer
    worker.process_issue(
        {"key": "FAC-1", "fields": {"status": {"name": "Spec"}, "summary": "Thing", "labels": []}}
    )

    slack.assert_called_once()
    message = slack.call_args.kwargs
    assert buttons() == ["factory_retry"]
    assert "`BLOCKED`" in message["text"] and "No ticket" in message["text"]


def test_run_cli_returns_output(worker, real_subprocess, tmp_path):
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    rc, out, err = worker.run_cli([sys.executable, "-c", code], tmp_path, 30)
    assert (rc, out.strip(), err.strip()) == (3, "out", "err")


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_timeout_kills_child_processes(worker, real_subprocess, tmp_path):
    marker = tmp_path / "child-survived"
    child = f"import time; time.sleep(3); open({str(marker)!r}, 'w').close()"
    parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
    with pytest.raises(worker.subprocess.TimeoutExpired):
        worker.run_cli([sys.executable, "-c", parent], tmp_path, 1)
    time.sleep(3)
    assert not marker.exists()


@pytest.mark.parametrize(
    "out, logged",
    [
        (json.dumps({"is_error": True, "result": "Not logged in"}), "Not logged in"),
        (json.dumps({"is_error": True, "subtype": "error_new_kind"}), "error_new_kind"),
    ],
)
def test_harness_errors_are_logged_with_their_reason(monkeypatch, worker, tmp_path, caplog, out, logged):
    # Claude reports most errors in its JSON output and leaves stderr empty
    monkeypatch.setattr(worker, "run_cli", lambda *args: (1, out, ""))
    worker.run_stage({"skill": "/factory-spec", "harness": "claude"}, "FAC-1", tmp_path)
    assert "claude reported an error (exit code 1)" in caplog.text
    assert logged in caplog.text


# --- Jira status ---
@pytest.mark.parametrize("current, moved", [("Build", True), ("Done", False)])
def test_transition_that_jira_does_not_offer(monkeypatch, worker, caplog, current, moved):
    body = {"transitions": [{"id": "1", "to": {"name": "Plan"}}], "fields": {"status": {"name": current}}}
    monkeypatch.setattr(worker.requests, "get", Mock(return_value=Mock(json=lambda: body)))
    assert worker.transition_issue("FAC-2", "Build") is moved
    assert ("Jira offers: Plan" in caplog.text) is not moved


@pytest.mark.parametrize("jira", [Mock(return_value=True), Mock(side_effect=RuntimeError("Jira is down"))])
def test_subtask_follows_the_phase(monkeypatch, worker, slack, tmp_path, jira):
    worker.insert_phase("FAC-1", 1, "FAC-2", "API", "factory/fac-1-p1", "main")
    monkeypatch.setattr(worker, "transition_issue", jira)
    monkeypatch.setattr(worker, "checkout_phase_branch", lambda *args: None)
    monkeypatch.setattr(worker, "get_pr_number", lambda *args: 10)
    monkeypatch.setattr(worker, "check_pushed", lambda *args: None)

    def run_stage(*args):
        jira.assert_called_once_with("FAC-2", "Build")
        return worker.StageResult(True, "Built it")

    monkeypatch.setattr(worker, "run_stage", run_stage)
    phase = worker.get_phases("FAC-1")[0]
    worker.run_phase_build("FAC-1", "Thing", "Build", {"next_status": "Review"}, "sandbox", tmp_path, phase, 1)

    assert [c.args for c in jira.call_args_list] == [("FAC-2", "Build"), ("FAC-2", "Review")]
    assert worker.get_phases("FAC-1")[0]["state"] == "awaiting_review"
