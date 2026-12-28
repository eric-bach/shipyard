import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from test_artifacts import make_phase, write_stack

STAGE = {"harness": "claude", "skill": "/factory-build", "next_status": "Review", "done_label": "pr-ready"}


def add_phases(worker, *states):
    for number, state in enumerate(states, start=1):
        base = f"factory/fac-1-p{number - 1}" if number > 1 else "main"
        worker.insert_phase("FAC-1", number, None, f"Phase {number}", f"factory/fac-1-p{number}", base)
        worker.update_phase("FAC-1", number, state, pr_number=number * 10)


def states(worker):
    return [p["state"] for p in worker.get_phases("FAC-1")]


def run_together(func, count=8):
    """Call func from several threads that all start at the same moment."""
    barrier = threading.Barrier(count)

    def call(_):
        barrier.wait()
        return func()

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(call, range(count)))


def wait_until(condition):
    deadline = time.time() + 5
    while not condition():
        assert time.time() < deadline, "timed out"
        time.sleep(0.01)


# --- Atomic claims ---
def test_only_one_caller_claims_a_run(worker):
    assert run_together(lambda: worker.claim_run("FAC-1", "Spec")).count(True) == 1
    assert worker.claim_run("FAC-1", "Plan"), "the next stage must still be claimable"


def test_only_one_caller_claims_a_phase(worker):
    add_phases(worker, "pending")
    results = run_together(lambda: worker.claim_phase("FAC-1", 1, "pending", "running"))
    assert results.count(True) == 1


def test_run_changes_need_the_expected_state(worker):
    worker.set_run_state("FAC-1", "Spec", "running")
    assert not worker.release_run("FAC-1", "Spec", "failed")
    assert not worker.move_run("FAC-1", "Plan", "running", "done")
    assert worker.get_run("FAC-1") == ("Spec", "running")


def test_double_poll_starts_one_agent(monkeypatch, worker, slack, tmp_path):
    stage = {**STAGE, "skill": "/factory-spec"}
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: stage)
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: tmp_path)
    agent = Mock(return_value=worker.StageResult(False, "", "stop here"))
    monkeypatch.setattr(worker, "run_stage", agent)
    issue = {"key": "FAC-1", "fields": {"status": {"name": "Spec"}, "summary": "Thing", "labels": []}}

    run_together(lambda: worker.process_issue(issue))
    agent.assert_called_once()


def test_git_on_one_repo_takes_turns(monkeypatch, worker, tmp_path):
    active, overlaps = [], []

    def fake_run(cmd, **kwargs):
        active.append(cmd)
        overlaps.append(len(active) > 1)
        time.sleep(0.01)
        active.pop()

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    run_together(lambda: worker.sync_base_repo(tmp_path), count=4)
    assert len(overlaps) == 8 and not any(overlaps)
    assert worker.repo_lock(tmp_path) is not worker.repo_lock(tmp_path / "other")


# --- Phase order ---
@pytest.mark.parametrize(
    "phase_states, expected",
    [
        (["pending", "pending"], 1),
        (["approved", "pending"], 2),
        (["merged", "approved", "pending"], 3),
        (["failed", "pending"], None),
        (["awaiting_review", "pending"], None),
        (["running", "pending"], None),
        (["approved", "failed", "pending"], None),
        (["approved", "approved"], None),
        ([], None),
    ],
)
def test_next_runnable_phase(worker, phase_states, expected):
    add_phases(worker, *phase_states)
    phase = worker.next_runnable_phase(worker.get_phases("FAC-1"))
    assert (phase and phase["phase_id"]) == expected


def test_poll_does_not_skip_a_failed_phase(monkeypatch, worker, tmp_path):
    add_phases(worker, "failed", "pending")
    feature_dir = tmp_path / "docs" / "features" / "FAC-1-thing"
    feature_dir.mkdir(parents=True)
    write_stack(feature_dir, [make_phase(1), make_phase(2)])
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: STAGE)
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: tmp_path)
    build = Mock()
    monkeypatch.setattr(worker, "run_phase_build", build)
    worker.process_issue(
        {"key": "FAC-1", "fields": {"status": {"name": "Build"}, "summary": "Thing", "labels": []}}
    )
    build.assert_not_called()
    assert worker.get_run("FAC-1") == ("Build", "running"), "seeding should have succeeded"


# --- Slack buttons ---
def phase_card(phase_id=1, total=2):
    return {
        "is_phase": True, "issue_key": "FAC-1", "summary": "Thing", "status": "Build",
        "repo_name": "sandbox", "phase_id": phase_id, "total_phases": total, "target": "Review",
    }


REVIEW_CARD = {
    "issue_key": "FAC-1", "summary": "Thing", "status": "Review", "done_label": "reviewed",
    "target": "Done", "merge_stack": True, "repo_name": "sandbox",
}


def click_approve(worker, card):
    respond = Mock()
    worker.handle_approve(Mock(), {"actions": [{"value": json.dumps(card)}]}, respond)
    return respond


def submit_reject(monkeypatch, worker, card, reason="Fix it"):
    """Submit the reject form and wait for its background thread."""
    threads = []

    class RecordedThread(threading.Thread):
        def start(self):
            threads.append(self)
            super().start()

    monkeypatch.setattr(worker.threading, "Thread", RecordedThread)
    client = Mock()
    values = {"reason_block": {"reason_input": {"value": reason}}}
    view = {"private_metadata": json.dumps(card), "state": {"values": values}}
    worker.handle_reject_submission(Mock(), {"view": view}, client)
    for thread in threads:
        thread.join(5)
    return client


def test_double_approve_starts_next_phase_once(monkeypatch, worker):
    add_phases(worker, "awaiting_review", "pending")
    monkeypatch.setattr(worker, "get_ci_checks", lambda *args: [])
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: STAGE)
    build = Mock()
    monkeypatch.setattr(worker, "run_phase_build", build)

    responses = run_together(lambda: click_approve(worker, phase_card()), count=4)

    texts = [r.call_args.args[0] for r in responses]
    assert sum("Starting Phase 2" in t for t in texts) == 1
    assert sum("out of date" in t for t in texts) == 3
    wait_until(lambda: build.called)
    assert build.call_count == 1
    assert build.call_args.args[6]["phase_id"] == 2


@pytest.mark.parametrize("state", ["pending", "running", "approved", "failed", "merged"])
def test_old_phase_card_changes_nothing(worker, state):
    add_phases(worker, state, "pending")
    respond = click_approve(worker, phase_card())
    assert "out of date" in respond.call_args.args[0]
    assert states(worker) == [state, "pending"]


def test_double_merge_click_merges_once(monkeypatch, worker, slack):
    worker.set_run_state("FAC-1", "Review", "done")
    merge = Mock()
    monkeypatch.setattr(worker, "merge_pr_stack", merge)
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=True))

    run_together(lambda: click_approve(worker, REVIEW_CARD), count=4)
    wait_until(lambda: worker.get_run("FAC-1") == ("Done", "done"))
    merge.assert_called_once()


def test_failed_merge_can_be_tried_again(monkeypatch, worker, slack):
    worker.set_run_state("FAC-1", "Review", "done")
    monkeypatch.setattr(worker, "merge_pr_stack", Mock(side_effect=RuntimeError("conflict")))
    click_approve(worker, REVIEW_CARD)
    wait_until(lambda: slack.called)
    assert worker.get_run("FAC-1") == ("Review", "done")


def test_merge_reports_a_ticket_that_did_not_move(monkeypatch, worker, slack):
    worker.set_run_state("FAC-1", "Review", "done")
    monkeypatch.setattr(worker, "merge_pr_stack", Mock())
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=False))
    click_approve(worker, REVIEW_CARD)
    wait_until(lambda: slack.called)
    assert "could not move it" in slack.call_args.kwargs["text"]
    assert worker.get_run("FAC-1") == ("Review", "done")


def test_reject_reruns_the_same_phase(monkeypatch, worker):
    add_phases(worker, "approved", "awaiting_review")
    monkeypatch.setattr(worker, "add_comment", Mock())
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: STAGE)
    build = Mock()
    monkeypatch.setattr(worker, "run_phase_build", build)

    submit_reject(monkeypatch, worker, phase_card(phase_id=2))
    build.assert_called_once()
    assert build.call_args.args[6]["phase_id"] == 2


def test_repeated_reject_does_not_disturb_the_rerun(monkeypatch, worker):
    comment = Mock()
    monkeypatch.setattr(worker, "add_comment", comment)
    worker.set_run_state("FAC-1", "Spec", "running")
    card = {"issue_key": "FAC-1", "summary": "Thing", "status": "Spec", "done_label": "spec-ready", "target": "Plan"}

    client = submit_reject(monkeypatch, worker, card)
    comment.assert_not_called()
    assert worker.get_run("FAC-1") == ("Spec", "running")
    assert "out of date" in client.chat_postMessage.call_args.kwargs["text"]


def test_review_reject_resets_only_the_top_phase(monkeypatch, worker):
    add_phases(worker, "approved", "approved")
    worker.set_run_state("FAC-1", "Review", "done")
    for name in ("add_comment", "remove_label"):
        monkeypatch.setattr(worker, name, Mock())
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, status: STAGE)

    def transition(issue_key, target):
        assert worker.is_already_handled("FAC-1", "Review"), "Review could restart before the ticket moves"
        return True

    monkeypatch.setattr(worker, "transition_issue", Mock(side_effect=transition))
    submit_reject(monkeypatch, worker, REVIEW_CARD)

    worker.transition_issue.assert_called_once_with("FAC-1", "Build")
    assert states(worker) == ["approved", "pending"]
    assert worker.claim_run("FAC-1", "Build")
