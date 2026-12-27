from unittest.mock import Mock

import pytest
from test_retry import click_retry, is_queued, issue, pipeline  # noqa: F401
from test_state import REVIEW_CARD, add_phases, click_approve, phase_card, submit_reject

SPEC_CARD = {
    "issue_key": "FAC-1", "summary": "Thing", "status": "Spec", "done_label": "spec-ready", "target": "Plan",
}


@pytest.fixture
def agent(monkeypatch, worker, pipeline):  # noqa: F811
    """The fake agent, with Jira and CI faked so cards can be approved and rejected."""
    monkeypatch.setattr(worker, "add_comment", Mock())
    monkeypatch.setattr(worker, "add_label", Mock())
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=True))
    monkeypatch.setattr(worker, "get_ci_checks", lambda *args: [])
    return pipeline


def last_input(agent):
    return agent.call_args.args[1]


def test_first_run_has_no_feedback_section(worker, agent):
    worker.process_issue(issue("Spec"))
    assert last_input(agent) == "FAC-1"


def test_spec_rejection_reaches_the_rerun(monkeypatch, worker, agent):
    worker.set_run_state("FAC-1", "Spec", "done")
    submit_reject(monkeypatch, worker, SPEC_CARD, "Cover the empty case\n- and nulls")
    worker.process_issue(issue("Spec"))

    lines = last_input(agent).splitlines()
    assert lines[0] == "FAC-1"
    assert "## Reviewer Feedback" in lines and "### For attempt 2" in lines and "Source: Spec" in lines
    assert lines[-2:] == ["Cover the empty case", "- and nulls"]


def test_feedback_survives_failure_retry_and_restart(monkeypatch, worker, slack, agent):
    worker.set_run_state("FAC-1", "Spec", "done")
    submit_reject(monkeypatch, worker, SPEC_CARD, "Fix the title")
    worker.process_issue(issue("Spec"))  # the fake agent fails
    assert is_queued(click_retry(worker, slack.call_args.kwargs))
    worker.init_db()  # as on a restart
    worker.process_issue(issue("Spec"))
    assert agent.call_count == 2
    assert "Fix the title" in last_input(agent)


def test_repeated_rejections_are_sent_in_order(monkeypatch, worker, agent):
    for reason in ("First", "Second"):
        worker.set_run_state("FAC-1", "Spec", "done")
        submit_reject(monkeypatch, worker, SPEC_CARD, reason)
    worker.process_issue(issue("Spec"))
    text = last_input(agent)
    assert text.count("## Reviewer Feedback") == 1
    assert text.index("### For attempt 2") < text.index("First") < text.index("### For attempt 3") < text.index("Second")


def test_phase_rejection_reaches_only_that_phase(monkeypatch, worker, agent):
    add_phases(worker, "awaiting_review", "pending")
    worker.set_run_state("FAC-1", "Build", "running")
    submit_reject(monkeypatch, worker, phase_card(), "Rename it")
    assert last_input(agent).startswith("FAC-1 --phase 1\n\n## Reviewer Feedback")
    assert "Source: Build\n\nRename it" in last_input(agent)
    assert worker.with_feedback("x", "FAC-1", "Build", 2) == "x"
    assert worker.with_feedback("x", "FAC-1", "Spec", None) == "x"
    assert worker.with_feedback("x", "FAC-2", "Build", 1) == "x"


def test_review_rejection_reaches_the_top_phase_as_review(monkeypatch, worker, agent):
    add_phases(worker, "approved", "approved")
    worker.set_run_state("FAC-1", "Review", "done")
    submit_reject(monkeypatch, worker, REVIEW_CARD, "Fix the race")
    worker.process_issue(issue("Build"))
    assert last_input(agent).startswith("FAC-1 --phase 2\n")
    assert "Source: Review\n\nFix the race" in last_input(agent)


def test_approving_a_stage_resolves_its_feedback(monkeypatch, worker, agent):
    worker.set_run_state("FAC-1", "Spec", "done")
    submit_reject(monkeypatch, worker, SPEC_CARD, "Old point")
    click_approve(worker, SPEC_CARD)
    assert worker.with_feedback("x", "FAC-1", "Spec", None) == "x"

    # Attempt numbers keep counting if the stage is rejected again later
    worker.save_feedback("FAC-1", "Spec", None, "Spec", "New point")
    text = worker.with_feedback("x", "FAC-1", "Spec", None)
    assert "For attempt 3" in text and "Old point" not in text


@pytest.mark.parametrize("phase_id", [1, 2])
def test_approving_a_phase_resolves_only_its_feedback(monkeypatch, worker, agent, phase_id):
    monkeypatch.setattr(worker, "start_next_phase", Mock())
    add_phases(worker, *["approved"] * (phase_id - 1), "awaiting_review", *["pending"] * (2 - phase_id))
    for number in (1, 2):
        worker.save_feedback("FAC-1", "Build", number, "Build", f"Point {number}")
    click_approve(worker, phase_card(phase_id=phase_id))
    assert worker.with_feedback("x", "FAC-1", "Build", phase_id) == "x"
    assert "Point" in worker.with_feedback("x", "FAC-1", "Build", 3 - phase_id)


def test_failed_approval_keeps_feedback(monkeypatch, worker, agent):
    add_phases(worker, "awaiting_review")
    worker.save_feedback("FAC-1", "Build", 1, "Build", "Still open")
    monkeypatch.setattr(worker, "transition_issue", Mock(side_effect=RuntimeError("Jira is down")))
    click_approve(worker, phase_card(total=1))
    assert "Still open" in worker.with_feedback("x", "FAC-1", "Build", 1)


def test_resubmitting_after_an_error_does_not_duplicate_feedback(monkeypatch, worker, agent):
    add_phases(worker, "approved")
    worker.set_run_state("FAC-1", "Review", "done")
    monkeypatch.setattr(worker, "transition_issue", Mock(side_effect=[False, True]))
    for _ in range(2):
        submit_reject(monkeypatch, worker, REVIEW_CARD, "Fix the race")
    assert worker.with_feedback("x", "FAC-1", "Build", 1).count("Fix the race") == 1


def test_feedback_is_not_written_to_the_log(monkeypatch, worker, caplog, tmp_path):
    monkeypatch.setattr(worker, "run_cli", Mock(return_value=(0, "{}", "")))
    with caplog.at_level("INFO"):
        worker.run_stage(
            {"harness": "claude", "skill": "/factory-spec"}, "FAC-1\n\n## Reviewer Feedback\n\nSecret plan", tmp_path
        )
    assert "/factory-spec FAC-1" in caplog.text and "Secret plan" not in caplog.text
    assert "Secret plan" in worker.run_cli.call_args.args[0][2]
