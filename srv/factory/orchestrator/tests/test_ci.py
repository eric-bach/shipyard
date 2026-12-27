import json
from unittest.mock import Mock

import pytest

BRANCH = "factory/fac-1-p1"


# --- Work must be committed and pushed ---
@pytest.fixture
def git(worker, real_subprocess, tmp_path):
    """A repo on BRANCH, pushed to a local bare remote."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def _git(*args):
        identity = ["-c", "user.name=Test", "-c", "user.email=test@example.test"]
        worker.subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True)

    _git("init", "--bare", str(tmp_path / "remote.git"))
    _git("init")
    _git("remote", "add", "origin", str(tmp_path / "remote.git"))
    _git("checkout", "-b", BRANCH)
    _git("commit", "--allow-empty", "-m", "start")
    _git("push", "-u", "origin", BRANCH)
    _git.repo = repo
    return _git


def test_clean_pushed_branch_is_accepted(worker, git):
    worker.check_pushed(git.repo, BRANCH)


def test_unpushed_commit_is_rejected(worker, git):
    git("commit", "--allow-empty", "-m", "local only")
    with pytest.raises(ValueError, match="does not match"):
        worker.check_pushed(git.repo, BRANCH)


def test_uncommitted_file_is_rejected(worker, git):
    (git.repo / "left over.py").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="left over.py"):
        worker.check_pushed(git.repo, BRANCH)


def test_wrong_branch_is_rejected(worker, git):
    git("checkout", "-b", "elsewhere")
    with pytest.raises(ValueError, match="`elsewhere` instead of"):
        worker.check_pushed(git.repo, BRANCH)


def test_env_symlink_from_worker_is_ignored(worker, git, tmp_path):
    source = tmp_path / ".env.local"
    source.write_text("A=1", encoding="utf-8")
    try:
        (git.repo / ".env.local").symlink_to(source)
    except OSError:
        pytest.skip("symlinks need extra rights on Windows")
    worker.check_pushed(git.repo, BRANCH)


def test_unpushed_build_fails_the_phase(monkeypatch, worker, slack, buttons, tmp_path):
    worker.insert_phase("FAC-1", 1, "FAC-2", "API", BRANCH, "main")
    monkeypatch.setattr(worker, "checkout_phase_branch", lambda *args: None)
    monkeypatch.setattr(worker, "run_stage", lambda *args: worker.StageResult(True, "Built it"))
    monkeypatch.setattr(worker, "get_pr_number", lambda *args: 10)
    monkeypatch.setattr(worker, "check_pushed", Mock(side_effect=ValueError("not pushed")))

    phase = worker.get_phases("FAC-1")[0]
    worker.run_phase_build("FAC-1", "Thing", "Build", {}, "sandbox", tmp_path, phase, 1)

    assert worker.get_phases("FAC-1")[0]["state"] == "failed"
    assert buttons() == ["factory_retry"]
    assert "not pushed" in slack.call_args.kwargs["text"]


# --- Reading CI status ---
@pytest.mark.parametrize(
    "code, out, err, expected",
    [
        (0, '[{"name": "test", "bucket": "pass"}]', "", [{"name": "test", "bucket": "pass"}]),
        (8, '[{"name": "test", "bucket": "pending"}]', "", [{"name": "test", "bucket": "pending"}]),
        (1, "", "no checks reported on the 'x' branch", []),
    ],
)
def test_get_ci_checks(monkeypatch, worker, tmp_path, code, out, err, expected):
    run = Mock(return_value=worker.subprocess.CompletedProcess([], code, out, err))
    monkeypatch.setattr(worker.subprocess, "run", run)
    assert worker.get_ci_checks(10, tmp_path) == expected


def test_gh_error_is_not_treated_as_no_checks(monkeypatch, worker, tmp_path):
    run = Mock(return_value=worker.subprocess.CompletedProcess([], 1, "", "HTTP 401"))
    monkeypatch.setattr(worker.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="401"):
        worker.get_ci_checks(10, tmp_path)


# --- Approving a phase ---
@pytest.fixture
def approve(monkeypatch, worker):
    """Clicks Approve on the only phase. Returns the respond mock."""
    worker.insert_phase("FAC-1", 1, None, "API", BRANCH, "main")
    worker.update_phase("FAC-1", 1, "awaiting_review", pr_number=10)
    monkeypatch.setattr(worker, "transition_issue", Mock(return_value=True))

    def _approve(checks):
        monkeypatch.setattr(worker, "get_ci_checks", checks)
        value = {
            "is_phase": True, "issue_key": "FAC-1", "summary": "Thing", "status": "Build",
            "repo_name": "sandbox", "phase_id": 1, "total_phases": 1, "target": "Review",
        }
        respond = Mock()
        worker.handle_approve(Mock(), {"actions": [{"value": json.dumps(value)}]}, respond)
        return respond

    return _approve


def bucket(name):
    return Mock(return_value=[{"name": "lint", "bucket": "pass"}, {"name": "tests", "bucket": name}])


@pytest.mark.parametrize(
    "checks, message",
    [
        (bucket("fail"), "CI failed: tests"),
        (bucket("cancel"), "CI failed: tests"),
        (bucket("pending"), "still running: tests"),
        (Mock(side_effect=RuntimeError("HTTP 401")), "could not read CI status"),
    ],
)
def test_approval_is_blocked_and_buttons_stay(worker, approve, checks, message):
    respond = approve(checks)
    assert worker.get_phases("FAC-1")[0]["state"] == "awaiting_review"
    worker.transition_issue.assert_not_called()
    respond.assert_called_once()
    assert message in respond.call_args.args[0]
    assert respond.call_args.kwargs == {"replace_original": False}


@pytest.mark.parametrize(
    "checks, unverified",
    [(bucket("pass"), False), (bucket("skipping"), False), (Mock(return_value=[]), True)],
)
def test_approval_goes_through(worker, approve, checks, unverified):
    respond = approve(checks)
    assert worker.get_phases("FAC-1")[0]["state"] == "approved"
    worker.transition_issue.assert_called_once_with("FAC-1", "Review")
    assert ("not independently verified" in respond.call_args.args[0]) is unverified
