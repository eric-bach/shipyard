import json
from unittest.mock import Mock

import pytest


def make_phase(number, **overrides):
    return {
        "id": number,
        "title": f"Phase {number}",
        "user_story": "As a user, I want it, so that it works.",
        "acceptance_criteria": ["It works"],
        "branch": f"factory/fac-1-p{number}",
        "base": "main" if number == 1 else f"factory/fac-1-p{number - 1}",
        "tasks": ["Do it"],
        **overrides,
    }


@pytest.fixture
def git(worker, real_subprocess, tmp_path):
    def _git(*args):
        identity = ["-c", "user.name=Test", "-c", "user.email=test@example.test"]
        worker.subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)

    _git("init")
    _git("commit", "--allow-empty", "-m", "start")
    return _git


@pytest.fixture
def feature_dir(tmp_path):
    path = tmp_path / "docs" / "features" / "FAC-1-thing"
    path.mkdir(parents=True)
    return path


def write_stack(feature_dir, phases):
    path = feature_dir / "stack.json"
    path.write_text(json.dumps({"feature": "FAC-1", "phases": phases}), encoding="utf-8")
    return path


# --- stack.json contract ---
def test_valid_stack(worker, feature_dir):
    path = write_stack(feature_dir, [make_phase(1), make_phase(2)])
    assert [p["id"] for p in worker.load_stack(path, "FAC-1")] == [1, 2]


@pytest.mark.parametrize(
    "phases, message",
    [
        ([], "no phases"),
        (["one"], "not an object"),
        ([make_phase(2)], "`id` must be 1"),
        ([make_phase(1), make_phase(1)], "phase 2: `id` must be 2"),
        ([make_phase(1, branch="main")], "`branch` must be"),
        ([make_phase(1), make_phase(2, base="main")], "`base` must be 'factory/fac-1-p1'"),
        ([make_phase(1, title=" ")], "`title` is empty"),
        ([make_phase(1, tasks=[])], "`tasks` must be a list"),
        ([make_phase(1, acceptance_criteria=[""])], "`acceptance_criteria` must be a list"),
    ],
)
def test_invalid_stack(worker, feature_dir, phases, message):
    with pytest.raises(ValueError, match=message):
        worker.load_stack(write_stack(feature_dir, phases), "FAC-1")


@pytest.mark.parametrize("content, message", [(None, "is missing"), ("{", "not valid JSON"), ("[]", "no phases")])
def test_unreadable_stack(worker, feature_dir, content, message):
    path = feature_dir / "stack.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        worker.load_stack(path, "FAC-1")


# --- Committed files ---
def test_spec_must_exist_and_be_committed(worker, git, feature_dir, tmp_path):
    def check():
        worker.check_artifacts("factory-spec", tmp_path, "FAC-1")

    with pytest.raises(ValueError, match="was not created"):
        check()

    spec = feature_dir / "spec.md"
    spec.write_text("# Spec", encoding="utf-8")
    with pytest.raises(ValueError, match="not committed"):
        check()

    git("add", ".")
    with pytest.raises(ValueError, match="not committed"):
        check()

    git("commit", "-m", "spec")
    check()

    spec.write_text("# Changed", encoding="utf-8")
    with pytest.raises(ValueError, match="not committed"):
        check()


def test_plan_needs_both_files_and_a_valid_stack(worker, git, feature_dir, tmp_path):
    def check():
        worker.check_artifacts("factory-plan", tmp_path, "FAC-1")

    (feature_dir / "plan.md").write_text("# Plan", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "plan")
    with pytest.raises(ValueError, match="stack.json` was not created"):
        check()

    write_stack(feature_dir, [make_phase(2)])
    git("add", ".")
    git("commit", "-m", "bad stack")
    with pytest.raises(ValueError, match="`id` must be 1"):
        check()

    write_stack(feature_dir, [make_phase(1)])
    git("commit", "-am", "good stack")
    check()


# --- Effect on the pipeline ---
def run_issue(monkeypatch, worker, wt_path, status, skill):
    stage = {"harness": "claude", "skill": f"/{skill}", "next_status": "Next", "done_label": "ready"}
    monkeypatch.setattr(worker, "sync_base_repo", lambda repo: None)
    monkeypatch.setattr(worker, "load_stage_config", lambda repo, name: stage)
    monkeypatch.setattr(worker, "ensure_worktree", lambda repo, key: wt_path)
    worker.process_issue(
        {"key": "FAC-1", "fields": {"status": {"name": status}, "summary": "Thing", "labels": []}}
    )


def test_done_without_a_spec_file_fails_the_stage(monkeypatch, worker, slack, buttons, tmp_path):
    monkeypatch.setattr(worker, "run_stage", lambda *args: worker.StageResult(True, "Wrote the spec"))
    run_issue(monkeypatch, worker, tmp_path, "Spec", "factory-spec")

    message = slack.call_args.kwargs
    assert buttons() == ["factory_retry"]
    assert "spec.md` was not created" in message["text"] and "Wrote the spec" in message["text"]


@pytest.mark.parametrize("phases", [None, [make_phase(1), make_phase(3)]])
def test_build_stops_before_creating_subtasks(monkeypatch, worker, slack, feature_dir, tmp_path, phases):
    if phases:
        write_stack(feature_dir, phases)
    create = Mock()
    monkeypatch.setattr(worker, "create_subtask", create)
    monkeypatch.setattr(worker, "run_stage", Mock(side_effect=AssertionError("agent must not run")))
    run_issue(monkeypatch, worker, tmp_path, "Build", "factory-build")

    create.assert_not_called()
    assert worker.get_phases("FAC-1") == []
    assert "stack.json" in slack.call_args.kwargs["text"]
