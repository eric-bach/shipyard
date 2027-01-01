import json
from unittest.mock import Mock

import pytest
from test_ci import BRANCH, git  # noqa: F401 (fixture)
from test_retry import BUILD, issue
from test_state import add_phases, states, submit_reject

REVIEW = {"harness": "claude", "skill": "/factory-review", "next_status": "Done", "done_label": "reviewed"}
FLAGGED = "VERDICT: FLAGGED\n- Critical: race in app.py:10"


@pytest.fixture
def review(monkeypatch, worker, slack, tmp_path):
    """Runs a review with the given output on a two-phase stack. Returns the Slack message."""
    add_phases(worker, "approved", "approved")
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, s: {"Build": BUILD, "Review": REVIEW}.get(s))
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: tmp_path)
    monkeypatch.setattr(worker.subprocess, "run", Mock())  # git checkout of the top branch
    monkeypatch.setattr(worker, "worktree_state", Mock())
    monkeypatch.setattr(worker, "undo_review_changes", Mock(return_value=None))
    for name in ("add_label", "remove_label", "add_comment"):
        monkeypatch.setattr(worker, name, Mock())
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=True))

    def _review(text):
        monkeypatch.setattr(worker, "run_stage", Mock(return_value=worker.StageResult(True, text)))
        worker.process_issue(issue("Review"))
        return slack.call_args.kwargs

    return _review


def elements(message):
    return message["blocks"][-1]["elements"]


def click_send_back(worker, message):
    respond = Mock()
    body = {"actions": [{"value": elements(message)[0]["value"]}], "message": {"blocks": message["blocks"]}}
    worker.handle_send_back(Mock(), body, respond)
    return respond


def build_input(worker):
    return worker.with_feedback("FAC-1 --phase 2", "FAC-1", "Build", 2)


# --- Reading the verdict ---
@pytest.mark.parametrize(
    "text, flagged",
    [
        ("VERDICT: PASS\n- Nit: name", False),
        ("**VERDICT: FLAGGED**\n- Critical: bug", True),
        ("Review complete.\n\n## VERDICT: PASS", False),
        ("VERDICT: FLAGGED\nScope: Phase 2\n\n- Required: missing test", True),
        ("VERDICT: FLAGGED\n- Earlier review said `VERDICT: PASS` but the bug is still there", True),
    ],
)
def test_verdict_is_read(worker, text, flagged):
    assert worker.is_flagged(text) is flagged


@pytest.mark.parametrize("text", ["", "Looks good", "VERDICT: MAYBE", "VERDICT: PASS\nVERDICT: FLAGGED"])
def test_unclear_verdict_is_an_error(worker, text):
    with pytest.raises(ValueError, match="one clear"):
        worker.is_flagged(text)


# --- Review cards ---
def test_pass_offers_merge(worker, review, buttons):
    message = review("VERDICT: PASS")
    assert buttons() == ["factory_approve", "factory_reject"]
    assert elements(message)[0]["text"]["text"] == "Approve & Merge Stack"
    worker.add_label.assert_called_once_with("FAC-1", "reviewed")
    assert build_input(worker) == "FAC-1 --phase 2"


def test_missing_verdict_fails_the_review(worker, review, buttons):
    message = review("Looks good to me")
    assert buttons() == ["factory_retry"]
    assert "one clear" in message["text"]
    worker.add_label.assert_not_called()
    assert worker.get_run("FAC-1") == ("Review", "failed")


def test_flagged_review_needs_confirmation_to_merge(worker, review, buttons):
    message = review(FLAGGED)
    assert buttons() == ["factory_send_back", "factory_reject", "factory_approve"]
    send_back, _, merge = elements(message)
    assert send_back["style"] == "primary" and "confirm" not in send_back
    assert merge["text"]["text"] == "Merge anyway" and merge["confirm"]
    assert "ready for Done" not in message["text"]
    worker.add_label.assert_not_called()
    assert worker.get_run("FAC-1") == ("Review", "done")


# --- Sending findings back ---
def test_send_back_gives_build_the_findings(worker, review):
    message = review(FLAGGED)
    respond = click_send_back(worker, message)

    worker.transition_issue.assert_called_once_with("FAC-1", "Build")
    worker.remove_label.assert_any_call("FAC-1", "pr-ready")
    assert states(worker) == ["approved", "pending"]
    assert "Source: Review" in build_input(worker) and "race in app.py:10" in build_input(worker)

    blocks = respond.call_args.kwargs["blocks"]
    assert "race in app.py:10" in blocks[0]["text"]["text"]
    assert all(b["type"] != "actions" for b in blocks)


def test_send_back_with_comments_includes_findings_and_comments(monkeypatch, worker, review):
    card = json.loads(elements(review(FLAGGED))[1]["value"])
    submit_reject(monkeypatch, worker, card, "Ignore the race, fix the title")
    text = build_input(worker)
    assert text.index("race in app.py:10") < text.index("Ignore the race")
    assert states(worker) == ["approved", "pending"]


def test_send_back_can_be_clicked_again_after_a_jira_error(monkeypatch, worker, review):
    message = review(FLAGGED)
    monkeypatch.setattr(worker, "transition_issue", Mock(side_effect=[RuntimeError("Jira is down"), True]))
    respond = click_send_back(worker, message)
    assert "Jira is down" in respond.call_args.args[0]
    assert respond.call_args.kwargs == {"replace_original": False}
    assert "sent back" in click_send_back(worker, message).call_args.kwargs["text"]
    assert build_input(worker).count("race in app.py:10") == 1


def test_old_send_back_button_changes_nothing(worker, review):
    message = review(FLAGGED)
    worker.set_run_state("FAC-1", "Build", "running")
    worker.update_phase("FAC-1", 2, "running")
    respond = click_send_back(worker, message)
    assert "out of date" in respond.call_args.args[0]
    worker.transition_issue.assert_not_called()
    assert states(worker) == ["approved", "running"]


def test_new_review_replaces_older_findings(worker, review):
    review(FLAGGED)
    worker.release_run("FAC-1", "Review", "done")
    review("VERDICT: FLAGGED\n- Required: missing test")
    assert "missing test" in build_input(worker)
    assert "race in app.py" not in build_input(worker)


# --- Reviews must not change the code ---
@pytest.fixture
def review_agent(monkeypatch, worker, git):  # noqa: F811
    """Runs an agent action between the two worktree checks. Returns the problem found."""
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{name}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{name}_EMAIL", "test@example.test")
    (git.repo / "app.py").write_text("original", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "app")
    git("push")

    def _run(action):
        before = worker.worktree_state(git.repo)
        action()
        problem = worker.undo_review_changes(git.repo, before)
        assert worker.worktree_state(git.repo) == before
        worker.check_pushed(git.repo, BRANCH)
        return problem

    return _run


def test_review_that_changes_nothing_is_accepted(review_agent):
    assert review_agent(lambda: None) is None


def test_uncommitted_review_changes_are_undone_but_recoverable(worker, git, review_agent):  # noqa: F811
    def edit():
        (git.repo / "app.py").write_text("changed", encoding="utf-8")
        (git.repo / "new file.py").write_text("new", encoding="utf-8")

    problem = review_agent(edit)

    assert "app.py" in problem and "new file.py" in problem
    assert (git.repo / "app.py").read_text(encoding="utf-8") == "original"
    git("stash", "pop")
    assert (git.repo / "app.py").read_text(encoding="utf-8") == "changed"


def test_review_commit_is_undone(git, review_agent):  # noqa: F811
    assert "commit" in review_agent(lambda: git("commit", "--allow-empty", "-m", "sneaky"))


def test_review_on_another_branch_is_undone(git, review_agent):  # noqa: F811
    def switch():
        git("checkout", "-b", "elsewhere")
        git("commit", "--allow-empty", "-m", "sneaky")
        (git.repo / "app.py").write_text("changed", encoding="utf-8")

    assert "elsewhere" in review_agent(switch)


def test_review_that_changed_the_code_fails(worker, review, buttons):
    worker.undo_review_changes.return_value = "the review changed the code"

    message = review("VERDICT: PASS")

    assert buttons() == ["factory_retry"]
    assert "the review changed the code" in message["text"]
    worker.add_label.assert_not_called()
