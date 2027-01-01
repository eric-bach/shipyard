"""Who the factory acts as, and what it may reach."""

import json
import logging
import sys
from unittest.mock import Mock

import pytest
from slack_bolt import BoltRequest, BoltResponse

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


@pytest.fixture
def child_env(worker, real_subprocess, tmp_path):
    """The environment a real agent process receives."""

    def _child_env():
        code = "import json, os; print(json.dumps(dict(os.environ)))"
        rc, out, err = worker.run_cli([sys.executable, "-c", code], tmp_path, 30)
        assert rc == 0, err
        return json.loads(out)

    return _child_env


def test_agents_do_not_get_the_workers_secrets(monkeypatch, child_env):
    monkeypatch.setenv("SOME_NEW_SECRET", "x")

    env = child_env()

    assert not [name for name in env if name.startswith(("SLACK_", "JIRA_", "FACTORY_"))]
    assert "SOME_NEW_SECRET" not in env


def test_agents_get_what_their_tools_need(monkeypatch, child_env):
    needed = ("HOME", "SSH_AUTH_SOCK", "GH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
    for name in needed:
        monkeypatch.setenv(name, f"test-{name}")

    env = child_env()

    assert {name: env.get(name) for name in needed} == {name: f"test-{name}" for name in needed}
    assert env["PATH"]


def test_extra_variables_can_be_allowed(monkeypatch, child_env):
    monkeypatch.setenv("JAVA_HOME", "/opt/java")
    monkeypatch.setenv("NVM_DIR", "/opt/nvm")
    monkeypatch.setenv("AGENT_ENV_ALLOW", "JAVA_HOME, NVM_DIR,NOT_SET,")

    env = child_env()

    assert (env["JAVA_HOME"], env["NVM_DIR"]) == ("/opt/java", "/opt/nvm")
    assert "NOT_SET" not in env


# --- Tools per stage ---
@pytest.fixture
def command(monkeypatch, worker, tmp_path):
    """The command a stage launches."""

    def _command(**stage):
        run_cli = Mock(return_value=(0, "{}", ""))
        monkeypatch.setattr(worker, "run_cli", run_cli)
        worker.run_stage({"skill": "/factory-review", "harness": "claude", **stage}, "FAC-1", tmp_path)
        return run_cli.call_args.args[0]

    return _command


def option(cmd, name):
    return cmd[cmd.index(name) + 1] if name in cmd else None


def test_default_tools(command):
    cmd = command()
    assert option(cmd, "--allowedTools") == "Bash,Read,Write,Edit,WebSearch,WebFetch,mcp__mcp-atlassian__*"
    assert "--disallowedTools" not in cmd


@pytest.mark.parametrize("as_list", [True, False])
def test_stage_file_sets_tools(command, as_list):
    allowed, disallowed = ["Bash(git log *)", "Read"], ["Write", "Edit"]
    if not as_list:
        allowed, disallowed = ",".join(allowed), ",".join(disallowed)

    cmd = command(allowed_tools=allowed, disallowed_tools=disallowed)

    assert option(cmd, "--allowedTools") == "Bash(git log *),Read"
    assert option(cmd, "--disallowedTools") == "Write,Edit"


def test_agy_warns_that_it_cannot_limit_tools(command, caplog):
    with caplog.at_level(logging.WARNING):
        cmd = command(harness="agy", disallowed_tools=["Write"])
    assert "--disallowedTools" not in cmd
    assert "agy cannot limit tools" in caplog.text


# --- Slack approvers ---
BUTTONS = ("factory_approve", "factory_reject", "factory_retry", "factory_send_back", "factory_create_idea")
ACTIONS = (*BUTTONS, "factory_reject_modal")


@pytest.fixture
def send(monkeypatch, worker):
    """Sends a Slack action through Bolt. Returns whether its handler ran, and any private reply."""

    def _send(action, user):
        run = Mock(return_value=BoltResponse(status=200))
        private_reply = Mock()
        monkeypatch.setattr(worker.app._listener_runner, "run", run)
        monkeypatch.setattr(worker.app.client, "chat_postEphemeral", private_reply)

        body = {"team": {"id": "T_TEST"}, "user": {"id": user}}
        value = json.dumps({"issue_key": "FAC-1", "phase_id": 2})
        if action in BUTTONS:
            body |= {"type": "block_actions", "actions": [{"type": "button", "action_id": action, "value": value}]}
        else:
            view = {"type": "modal", "callback_id": action, "private_metadata": value}
            body |= {"type": "view_submission", "view": view}

        response = worker.app.dispatch(BoltRequest(mode="socket_mode", body=body))
        assert response.status == 200
        return run.called, private_reply

    return _send


def test_every_slack_handler_is_covered_here(worker):
    assert len(worker.app._listeners) == len(ACTIONS)


@pytest.mark.parametrize("action", ACTIONS)
def test_approver_can_use_every_action(send, caplog, action):
    with caplog.at_level(logging.INFO):
        handled, private_reply = send(action, "U_APPROVER")

    assert handled
    private_reply.assert_not_called()
    assert f"{action} by U_APPROVER on FAC-1 (Phase 2)" in caplog.text


@pytest.mark.parametrize("action", ACTIONS)
def test_other_users_are_refused_privately(send, slack, caplog, action):
    handled, private_reply = send(action, "U_OTHER")

    assert not handled
    assert private_reply.call_args.kwargs["user"] == "U_OTHER"
    slack.assert_not_called()
    assert f"Refused {action} by U_OTHER on FAC-1 (Phase 2)" in caplog.text


def test_refusal_appears_where_the_button_was_clicked(monkeypatch, worker):
    private_reply = Mock()
    monkeypatch.setattr(worker.app.client, "chat_postEphemeral", private_reply)
    value = json.dumps({"thread_ts": "1.0", "brief_version": 1})
    body = {
        "type": "block_actions",
        "team": {"id": "T_TEST"},
        "user": {"id": "U_OTHER"},
        "channel": {"id": "C_IDEAS"},
        "message": {"ts": "2.0", "thread_ts": "1.0"},
        "actions": [{"type": "button", "action_id": "factory_create_idea", "value": value}],
    }
    worker.app.dispatch(BoltRequest(mode="socket_mode", body=body))
    assert private_reply.call_args.kwargs["channel"] == "C_IDEAS"
    assert private_reply.call_args.kwargs["thread_ts"] == "1.0"


def test_approver_ids_are_read_from_a_list(worker):
    assert worker.parse_approver_ids("U1, U2,") == {"U1", "U2"}


@pytest.mark.parametrize("value", [None, "", " , "])
def test_worker_needs_an_approver(worker, value):
    with pytest.raises(SystemExit, match="SLACK_APPROVER_IDS"):
        worker.parse_approver_ids(value)
