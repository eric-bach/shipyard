import json
from unittest.mock import Mock

import pytest
from test_artifacts import make_phase, write_stack
from test_state import REVIEW_CARD, add_phases, click_approve, phase_card, run_together, states, wait_until

BUILD = {"harness": "claude", "skill": "/factory-build", "next_status": "Review", "done_label": "pr-ready"}
SPEC = {"harness": "claude", "skill": "/factory-spec", "next_status": "Plan", "done_label": "spec-ready"}


def issue(status):
    return {"key": "FAC-1", "fields": {"status": {"name": status}, "summary": "Thing", "labels": []}}


@pytest.fixture
def pipeline(monkeypatch, worker, slack, tmp_path):
    """Fakes everything around the agent. Returns the agent mock."""
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, s: {"Build": BUILD, "Spec": SPEC}.get(s))
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: tmp_path)
    monkeypatch.setattr(worker, "checkout_phase_branch", lambda *args: None)
    monkeypatch.setattr(worker, "remove_label", Mock())
    feature_dir = tmp_path / "docs" / "features" / "FAC-1-thing"
    feature_dir.mkdir(parents=True)
    write_stack(feature_dir, [make_phase(1), make_phase(2)])
    agent = Mock(return_value=worker.StageResult(False, "log output", "it broke"))
    monkeypatch.setattr(worker, "run_stage", agent)
    return agent


def click_retry(worker, message):
    """Click the button on a posted failure message."""
    respond = Mock()
    button = message["blocks"][-1]["elements"][0]
    body = {"actions": [{"value": button["value"]}], "message": {"blocks": message["blocks"]}}
    worker.handle_retry(Mock(), body, respond)
    return respond


def is_queued(respond):
    return "Retry queued" in respond.call_args.kwargs.get("text", "")


# --- Retry ---
def test_retry_failed_stage(worker, slack, buttons, pipeline):
    worker.process_issue(issue("Spec"))
    assert buttons() == ["factory_retry"]
    assert worker.is_already_handled("FAC-1", "Spec")

    respond = click_retry(worker, slack.call_args.kwargs)
    assert is_queued(respond)
    worker.remove_label.assert_called_once_with("FAC-1", "spec-ready")
    blocks = respond.call_args.kwargs["blocks"]
    assert "log output" in blocks[0]["text"]["text"]
    assert all(b["type"] != "actions" for b in blocks)

    assert not worker.is_already_handled("FAC-1", "Spec")
    worker.process_issue(issue("Spec"))
    assert pipeline.call_count == 2


def test_retry_failed_phase_keeps_earlier_approvals(worker, slack, pipeline):
    add_phases(worker, "approved", "pending")
    worker.process_issue(issue("Build"))
    assert states(worker) == ["approved", "failed"]

    assert is_queued(click_retry(worker, slack.call_args.kwargs))
    worker.process_issue(issue("Build"))
    assert [c.args[1] for c in pipeline.call_args_list] == ["FAC-1 --phase 2"] * 2


def test_double_retry_click_queues_once(worker, slack, pipeline):
    worker.process_issue(issue("Spec"))
    message = slack.call_args.kwargs
    responses = run_together(lambda: click_retry(worker, message), count=4)
    assert sum(is_queued(r) for r in responses) == 1


def test_old_retry_button_changes_nothing(worker, slack, pipeline):
    add_phases(worker, "pending", "pending")
    worker.process_issue(issue("Build"))
    old_message = slack.call_args.kwargs

    # Phase 1 later succeeded, and now Phase 2 has failed
    worker.update_phase("FAC-1", 1, "approved")
    worker.update_phase("FAC-1", 2, "failed")
    respond = click_retry(worker, old_message)
    assert "out of date" in respond.call_args.args[0]
    assert states(worker) == ["approved", "failed"]
    assert worker.get_run("FAC-1") == ("Build", "failed")


def test_retry_survives_a_jira_error(monkeypatch, worker, slack, pipeline):
    worker.process_issue(issue("Spec"))
    monkeypatch.setattr(worker, "remove_label", Mock(side_effect=RuntimeError("Jira is down")))
    respond = click_retry(worker, slack.call_args.kwargs)
    assert "Jira is down" in respond.call_args.args[0]
    assert respond.call_args.kwargs == {"replace_original": False}
    assert worker.get_run("FAC-1") == ("Spec", "failed")


def test_retry_finishes_interrupted_subtask_creation(monkeypatch, worker, slack, pipeline):
    create = Mock(side_effect=["FAC-2", RuntimeError("Jira is down"), "FAC-3"])
    monkeypatch.setattr(worker, "create_subtask", create)
    worker.process_issue(issue("Build"))
    pipeline.assert_not_called()

    assert is_queued(click_retry(worker, slack.call_args.kwargs))
    worker.process_issue(issue("Build"))
    assert [p["subtask_key"] for p in worker.get_phases("FAC-1")] == ["FAC-2", "FAC-3"]
    assert pipeline.call_args.args[1] == "FAC-1 --phase 1"


def test_long_failure_fits_slack_limits(worker, slack):
    worker.post_failure("FAC-1", "Build", worker.StageResult(False, "x" * 9000, "y" * 9000), 1)
    blocks = slack.call_args.kwargs["blocks"]
    assert len(blocks[0]["text"]["text"]) <= 3000
    assert blocks[0]["text"]["text"].endswith("```")


def test_failed_merge_offers_retry(monkeypatch, worker, slack, buttons):
    worker.set_run_state("FAC-1", "Review", "done")
    merge = Mock(side_effect=[RuntimeError("conflict"), None])
    monkeypatch.setattr(worker, "merge_pr_stack", merge)
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=True))
    click_approve(worker, REVIEW_CARD)
    wait_until(lambda: slack.called)
    assert buttons() == ["factory_approve"]

    click_approve(worker, json.loads(slack.call_args.kwargs["blocks"][-1]["elements"][0]["value"]))
    wait_until(lambda: worker.get_run("FAC-1") == ("Done", "done"))
    assert merge.call_count == 2


def test_jira_error_on_final_approval_can_be_clicked_again(monkeypatch, worker):
    add_phases(worker, "awaiting_review")
    worker.set_run_state("FAC-1", "Build", "running")
    monkeypatch.setattr(worker, "get_ci_checks", lambda *args: [])
    monkeypatch.setattr(worker, "transition_issue", Mock(side_effect=[RuntimeError("Jira is down"), True]))
    card = phase_card(total=1)

    assert "Jira is down" in click_approve(worker, card).call_args.args[0]
    assert states(worker) == ["awaiting_review"]
    assert "moved to `Review`" in click_approve(worker, card).call_args.args[0]
    assert states(worker) == ["approved"]


# --- Startup recovery ---
@pytest.mark.parametrize("run_state", ["running", "merging"])
def test_interrupted_stage_gets_retry(worker, slack, buttons, pipeline, run_state):
    worker.set_run_state("FAC-1", "Spec", run_state)
    worker.recover_interrupted_runs()
    assert worker.get_run("FAC-1") == ("Spec", "failed")
    assert buttons() == ["factory_retry"]
    assert is_queued(click_retry(worker, slack.call_args.kwargs))


@pytest.mark.parametrize(
    "before, after",
    [
        (["running", "pending"], ["failed", "pending"]),
        (["approved", "running"], ["approved", "failed"]),
        (["approved", "pending"], ["approved", "failed"]),
        (["approved", "approved"], ["approved", "failed"]),
        (["failed", "pending"], ["failed", "pending"]),
    ],
)
def test_interrupted_phase_gets_retry(worker, slack, pipeline, before, after):
    add_phases(worker, *before)
    worker.set_run_state("FAC-1", "Build", "running")
    worker.recover_interrupted_runs()
    assert states(worker) == after

    assert is_queued(click_retry(worker, slack.call_args.kwargs))
    worker.process_issue(issue("Build"))
    pipeline.assert_called_once()


def test_work_waiting_for_a_human_is_left_alone(worker, slack, pipeline):
    add_phases(worker, "approved", "awaiting_review")
    worker.set_run_state("FAC-1", "Build", "running")
    worker.set_run_state("FAC-2", "Spec", "done")
    worker.set_run_state("FAC-3", "Spec", "failed")
    worker.recover_interrupted_runs()
    slack.assert_not_called()
    assert states(worker) == ["approved", "awaiting_review"]
    assert worker.get_run("FAC-1") == ("Build", "running")


def test_one_bad_row_does_not_stop_recovery(worker, slack, pipeline):
    worker.set_run_state("GONE-1", "Spec", "running")  # project no longer mapped
    worker.set_run_state("FAC-1", "Spec", "running")
    worker.recover_interrupted_runs()
    assert worker.get_run("FAC-1") == ("Spec", "failed")
