import pytest
import requests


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
    worker.clear_run_state("FAC-1")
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

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs["timeout"]))
            return worker.subprocess.CompletedProcess(cmd, next(codes), "{}", "")

        monkeypatch.setattr(worker.subprocess, "run", fake_run)
        rc, _, _ = worker.run_stage({"skill": "/factory-spec", "harness": "claude", **stage}, "FAC-1", tmp_path)
        return rc, calls

    return _launch


def flag(cmd, name):
    return cmd[cmd.index(name) + 1] if name in cmd else None


def test_failure_without_fallback_is_not_retried(launch):
    rc, calls = launch({"harness": "claude", "model": "claude-x"}, [1])
    assert rc == 1
    assert [cmd[0] for cmd, _ in calls] == ["claude"]


def test_success_does_not_use_fallback(launch):
    rc, calls = launch({"fallback_harness": "agy"}, [0])
    assert rc == 0
    assert [cmd[0] for cmd, _ in calls] == ["claude"]


@pytest.mark.parametrize("fallback_model", [None, "gemini-x"])
def test_fallback_never_gets_primary_model(launch, fallback_model):
    stage = {"model": "claude-x", "fallback_harness": "agy"}
    if fallback_model:
        stage["fallback_model"] = fallback_model
    rc, calls = launch(stage, [1, 0])
    assert rc == 0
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
        worker, "run_harness", lambda harness, *args: harnesses.append(harness) or (1, "", "boom")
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
        return 1, "", "boom"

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
    rc, calls = launch({}, [0])
    assert rc == 0
    assert "--model" not in calls[0][0]
