"""Import worker.py without real credentials, network access or /srv paths."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

import dotenv
import pytest
import requests
from slack_sdk import WebClient

_TMP = Path(tempfile.gettempdir()) / "factory-worker-tests-unused"

# Overwrite rather than setdefault, so real values in the shell are never used.
os.environ.update(
    {
        "JIRA_BASE_URL": "https://jira.example.test",
        "JIRA_EMAIL": "factory@example.test",
        "JIRA_API_TOKEN": "test-jira-token",
        "JIRA_PROJECT_REPO_MAP": '{"FAC": "sandbox"}',
        "SLACK_BOT_TOKEN": "xoxb-test",
        "SLACK_APP_TOKEN": "xapp-test",
        "SLACK_CHANNEL_ID": "C_TEST",
        "FACTORY_REPOS_DIR": str(_TMP / "repos"),
        "FACTORY_WORKTREES_DIR": str(_TMP / "worktrees"),
        "FACTORY_DB_PATH": str(_TMP / "factory.db"),
    }
)

# worker.py loads the server's .env and builds the Slack App at import time.
dotenv.load_dotenv = lambda *args, **kwargs: False
WebClient.auth_test = lambda self, **kwargs: {
    "ok": True,
    "bot_id": "B_TEST",
    "user_id": "U_BOT",
    "team_id": "T_TEST",
}

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import worker as worker_module  # noqa: E402


def _blocked(name):
    def fail(*args, **kwargs):
        raise AssertionError(f"Unexpected real {name} call: {args}")

    return fail


@pytest.fixture(autouse=True)
def worker(monkeypatch, tmp_path):
    """The worker module with a fresh database and all external calls blocked."""
    monkeypatch.setattr(worker_module, "DB_PATH", str(tmp_path / "factory.db"))
    monkeypatch.setattr(worker_module, "REPOS_DIR", tmp_path / "repos")
    monkeypatch.setattr(worker_module, "WORKTREES_DIR", tmp_path / "worktrees")
    monkeypatch.setattr(requests.Session, "request", _blocked("HTTP"))
    monkeypatch.setattr(WebClient, "api_call", _blocked("Slack"))
    monkeypatch.setattr(worker_module.subprocess, "run", _blocked("subprocess"))
    worker_module.init_db()
    return worker_module


@pytest.fixture
def slack(monkeypatch, worker):
    """Records Slack messages posted by the worker."""
    post = Mock()
    monkeypatch.setattr(worker.app.client, "chat_postMessage", post)
    return post
