"""Who the factory acts as, and what it may reach."""

from unittest.mock import Mock

import pytest

SITE = "https://jira.example.test"
GATEWAY = "https://api.atlassian.com/ex/jira/cloud-123"


@pytest.fixture
def jira(monkeypatch, worker):
    """Records the URL of every Jira request."""
    urls = []

    def request(url, **kwargs):
        urls.append(url)
        body = {"issues": [], "key": "FAC-2", "transitions": [{"id": "1", "to": {"name": "Build"}}]}
        return Mock(json=lambda: body)

    for method in ("get", "post", "put"):
        monkeypatch.setattr(worker.requests, method, request)
    return urls


def test_api_url_is_the_site_unless_a_cloud_id_is_set(worker):
    # conftest sets JIRA_CLOUD_ID to "", as a blank line in .env would.
    assert worker.JIRA_API_URL == SITE
    assert worker.jira_api_url(SITE, None) == SITE
    assert worker.jira_api_url(SITE, "cloud-123") == GATEWAY


def test_every_jira_call_uses_the_api_url(monkeypatch, worker, jira):
    monkeypatch.setattr(worker, "JIRA_API_URL", GATEWAY)

    worker.fetch_ready_issues()
    worker.transition_issue("FAC-1", "Build")
    worker.create_subtask("FAC-1", "FAC", "Phase 1", "text")
    worker.add_label("FAC-1", "reviewed")
    worker.remove_label("FAC-1", "reviewed")
    worker.add_comment("FAC-1", "text")

    issue = f"{GATEWAY}/rest/api/3/issue"
    assert jira == [
        f"{GATEWAY}/rest/api/3/search/jql",
        f"{issue}/FAC-1/transitions",
        f"{issue}/FAC-1/transitions",
        issue,
        f"{issue}/FAC-1",
        f"{issue}/FAC-1",
        f"{issue}/FAC-1/comment",
    ]


def test_slack_links_still_use_the_site_url(monkeypatch, worker, slack):
    monkeypatch.setattr(worker, "JIRA_API_URL", GATEWAY)

    worker.post_review_card("FAC-1", "Title", "Spec", "Plan", None, "opus", "output")

    message = str(slack.call_args)
    assert f"{SITE}/browse/FAC-1" in message
    assert GATEWAY not in message
