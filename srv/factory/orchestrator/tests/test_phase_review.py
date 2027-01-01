"""Each phase is reviewed after it is built, before a human is asked to approve it."""

import json
from unittest.mock import Mock

import pytest
from test_retry import BUILD, click_retry, is_queued, pipeline  # noqa: F401
from test_review import REVIEW
from test_state import add_phases, click_approve, states, submit_reject

FLAGGED = "VERDICT: FLAGGED\nScope: Phase 2\n\n- Critical: race in app.py:10"
PASSED = "VERDICT: PASS\nScope: Phase 2"


@pytest.fixture
def build(monkeypatch, worker, slack, pipeline, tmp_path):  # noqa: F811
    """Builds Phase 2 and reviews it with the given outcome, or a list of them. Returns the Slack message."""
    add_phases(worker, "approved", "pending")
    worker.set_run_state("FAC-1", "Build", "running")
    stages = {"Build": BUILD, "Review": REVIEW}
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, s: stages.get(s))
    monkeypatch.setattr(worker, "get_pr_number", lambda *args: 22)
    monkeypatch.setattr(worker, "check_pushed", lambda *args: None)
    monkeypatch.setattr(worker, "link_pr_stack", lambda *args: None)
    monkeypatch.setattr(worker, "move_subtask", Mock())
    monkeypatch.setattr(worker, "worktree_state", Mock())
    monkeypatch.setattr(worker, "undo_review_changes", Mock(return_value=None))

    def _build(review, builds=None):
        reviews = list(review) if isinstance(review, list) else None

        def run_stage(stage, skill_args, cwd):
            if stage["skill"] == "/factory-build":
                return builds.pop(0) if builds else worker.StageResult(True, "Built it")
            if reviews is not None:
                return reviews.pop(0)
            if isinstance(review, BaseException):
                raise review
            return review() if callable(review) else review

        pipeline.side_effect = run_stage
        worker.run_phase_build("FAC-1", "Thing", "Build", BUILD, "sandbox", tmp_path, worker.get_phases("FAC-1")[1], 2)
        return slack.call_args.kwargs

    _build.agent = pipeline
    _build.stages = stages
    return _build


def build_inputs(build):
    return [c.args[1] for c in build.agent.call_args_list if c.args[0]["skill"] == "/factory-build"]


def review_result(worker, *findings):
    text = "\n".join(["VERDICT: FLAGGED", "Scope: Phase 2", *findings]) if findings else PASSED
    return worker.StageResult(True, text)


def sections(message):
    return [b["text"]["text"] for b in message["blocks"] if b["type"] == "section"]


def approve_button(message):
    return message["blocks"][-1]["elements"][0]


def test_review_runs_before_the_human_is_asked(worker, slack, build):
    def review():
        slack.assert_not_called()
        phase = worker.get_phases("FAC-1")[1]
        assert (phase["state"], phase["pr_number"]) == ("running", 22)
        return worker.StageResult(True, PASSED)

    message = build(review)

    assert [c.args[:2] for c in build.agent.call_args_list] == [
        (BUILD, "FAC-1 --phase 2"),
        (REVIEW, "FAC-1 --phase 2"),
    ]
    slack.assert_called_once()
    assert "review passed" in message["text"]
    assert "Review passed" in sections(message)[1] and "Built it" in sections(message)[0]
    assert "confirm" not in approve_button(message)
    assert states(worker) == ["approved", "awaiting_review"]


def test_flagged_review_needs_confirmation_to_approve(worker, build, buttons):
    message = build(worker.StageResult(True, FLAGGED))
    assert "review found problems" in message["text"]
    assert "race in app.py:10" in sections(message)[1]
    assert buttons() == ["factory_approve", "factory_reject"]
    assert approve_button(message)["text"]["text"] == "Approve anyway" and approve_button(message)["confirm"]
    assert states(worker) == ["approved", "awaiting_review"]


def test_broken_review_still_asks_the_human(worker, build, buttons):
    timed_out = worker.StageResult(False, "", "claude timed out after 16 minutes", harness_error=True)
    no_verdict = worker.StageResult(True, "Looks good")
    for outcome, reason in [
        (timed_out, "timed out"),
        (no_verdict, "one clear"),
        (RuntimeError("git broke"), "git broke"),
    ]:
        worker.update_phase("FAC-1", 2, "pending")
        message = build(outcome)
        assert "not reviewed" in message["text"]
        assert "Not reviewed" in sections(message)[1] and reason in sections(message)[1]
        assert buttons() == ["factory_approve", "factory_reject"]
        assert states(worker) == ["approved", "awaiting_review"]


def test_review_that_changed_the_code_is_not_trusted(worker, build):
    worker.undo_review_changes.return_value = "the review changed the code"
    message = build(worker.StageResult(True, PASSED))
    assert "the review changed the code" in sections(message)[1]
    assert "Review passed" not in sections(message)[1]
    assert states(worker) == ["approved", "awaiting_review"]


@pytest.mark.parametrize("review_stage", [None, {"skill": "/something-else"}])
def test_without_a_review_stage_nothing_changes(worker, build, review_stage):
    build.stages["Review"] = review_stage
    message = build(AssertionError("must not run"))
    build.agent.assert_called_once()
    assert "ready for review" in message["text"] and len(sections(message)) == 1
    assert approve_button(message)["text"]["text"] == "Approve -> Review"
    assert states(worker) == ["approved", "awaiting_review"]


def test_long_output_fits_slack_limits(worker, build):
    for ok, reason in ((True, ""), (False, "r" * 5000)):
        worker.update_phase("FAC-1", 2, "pending")
        message = build(worker.StageResult(ok, FLAGGED + "x" * 9000, reason))
        assert all(len(text) <= 3000 for text in sections(message))


def test_restart_during_the_review_offers_retry(worker, slack, build):
    with pytest.raises(KeyboardInterrupt):
        build(KeyboardInterrupt())
    worker.recover_interrupted_runs()
    assert states(worker) == ["approved", "failed"]
    assert worker.get_phases("FAC-1")[1]["pr_number"] == 22
    assert is_queued(click_retry(worker, slack.call_args.kwargs))
    assert states(worker) == ["approved", "pending"]


# --- Sending findings back to Build ---
def test_passing_review_needs_no_fix(worker, build):
    message = build([review_result(worker)])
    assert build_inputs(build) == ["FAC-1 --phase 2"]
    assert "*Automatic fixes:* 0" in sections(message)[1]


def test_findings_are_fixed_before_the_human_is_asked(worker, slack, build):
    message = build([review_result(worker, "- Critical: race"), review_result(worker)])
    first, second = build_inputs(build)
    assert first == "FAC-1 --phase 2"
    assert "Source: Review (automatic)" in second and "- Critical: race" in second
    slack.assert_called_once()
    assert "review passed" in message["text"] and "*Automatic fixes:* 1" in sections(message)[1]
    assert [c.args[1] for c in worker.move_subtask.call_args_list] == ["Build", "Review", "Build", "Review"]
    assert worker.with_feedback("x", "FAC-1", "Build", 2) == "x"


def test_loop_stops_after_the_limit(worker, slack, build):
    message = build([review_result(worker, f"- Required: bug {n}") for n in (1, 2, 3)])
    inputs = build_inputs(build)
    assert len(inputs) == 1 + worker.MAX_REVIEW_FIXES == 3
    assert "bug 2" in inputs[2] and "bug 1" not in inputs[2]
    slack.assert_called_once()
    assert "review found problems" in message["text"] and "*Automatic fixes:* 2" in sections(message)[1]
    assert states(worker) == ["approved", "awaiting_review"]


@pytest.mark.parametrize("source", ["Build", "Review"])  # rejected at the phase card, or at the final review
def test_human_feedback_is_kept_through_the_loop(worker, build, source):
    worker.save_feedback("FAC-1", "Build", 2, source, "Keep the old name")
    build([review_result(worker, "- Critical: race"), review_result(worker)])
    assert all("Keep the old name" in text for text in build_inputs(build))
    left = worker.with_feedback("x", "FAC-1", "Build", 2)
    assert "Keep the old name" in left and "race" not in left


def test_reject_sends_remaining_findings_and_comments(monkeypatch, worker, build):
    monkeypatch.setattr(worker, "add_comment", Mock())
    flagged = [review_result(worker, f"- Required: bug {n}") for n in (1, 2, 3)]
    card = json.loads(approve_button(build(flagged))["value"])

    build.agent.reset_mock(side_effect=True)
    outcomes = {"/factory-build": worker.StageResult(True, "Built it")}
    later = [review_result(worker, "- Required: bug 4"), review_result(worker, "- Required: bug 5"), review_result(worker)]
    build.agent.side_effect = lambda stage, *args: outcomes.get(stage["skill"]) or later.pop(0)
    submit_reject(monkeypatch, worker, card, "Also fix the title")

    inputs = build_inputs(build)
    assert "bug 3" in inputs[0] and "Also fix the title" in inputs[0]
    assert len(inputs) == 3, "the fix count starts again"
    assert states(worker) == ["approved", "awaiting_review"]


def test_approving_clears_remaining_findings(monkeypatch, worker, build):
    monkeypatch.setattr(worker, "get_ci_checks", lambda *args: [])
    monkeypatch.setattr(worker, "add_label", Mock())
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=True))
    message = build([review_result(worker, "- Required: bug")] * 3)
    click_approve(worker, json.loads(approve_button(message)["value"]))
    assert states(worker) == ["approved", "approved"]
    assert worker.with_feedback("x", "FAC-1", "Build", 2) == "x"


def test_failed_fix_offers_retry_and_keeps_the_findings(worker, slack, build, buttons):
    builds = [worker.StageResult(True, "Built it"), worker.StageResult(False, "log", "it broke")]
    build([review_result(worker, "- Critical: race")], builds)
    slack.assert_called_once()
    assert buttons() == ["factory_retry"]
    assert states(worker) == ["approved", "failed"]
    worker.set_run_state("FAC-1", "Build", "failed")
    assert is_queued(click_retry(worker, slack.call_args.kwargs))
    assert "- Critical: race" in worker.with_feedback("x", "FAC-1", "Build", 2)


def test_broken_review_does_not_start_a_fix(worker, build):
    message = build([review_result(worker, "- Critical: race"), worker.StageResult(False, "", "timed out")])
    assert len(build_inputs(build)) == 2
    assert "not reviewed" in message["text"] and "*Automatic fixes:* 1" in sections(message)[1]
