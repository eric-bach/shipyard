"""Ideas in Slack: which messages count, how turns run, and what the agent may touch."""

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from slack_bolt import App, BoltRequest

import ideation as ideation_module
from ideation import (
    CreateError,
    CreateUnclear,
    Ideation,
    brief_text,
    build_brief_adf,
    clean_message,
    sections,
    split_text,
)

CHANNEL = "C_IDEAS"
THREAD_URL = "https://slack.example.test/archives/C_IDEAS/p10"
JIRA = "https://jira.example.test"
SCHEMA_FILE = Path(__file__).resolve().parents[4] / ".agents/skills/factory-ideate/turn.schema.json"
BRIEF = {
    "title": "Add <median>",
    "priority": "High",
    "component": None,
    "labels": ["maths"],
    "blocked_by": [{"key": "FAC-1", "reason": "Needed first"}],
    "background": "People & teams ask for it.",
    "objective": "Add it.",
    "in_scope": [{"area": "Library", "items": ["One", "Two"]}],
    "out_of_scope": ["Mean: exists"],
    "dependencies": [],
    "success_criteria": ["Works"],
    "assumptions_and_open_questions": [],
}


def turn(reply="Hello", questions=(), brief=None):
    return {"reply": reply, "questions": list(questions), "brief": brief}


def output(value):
    return 0, json.dumps({"is_error": False, "structured_output": value, "total_cost_usd": 0.1}), ""


@pytest.fixture
def ideas(monkeypatch, tmp_path):
    """Builds an Ideation with Slack and Claude faked. Calling it again acts like a restart."""

    def build(**changes):
        app = App(token="xoxb-test")
        client = Mock()
        # Bolt copies the client for each request, so replace its methods and not the client
        client.chat_getPermalink.return_value = {"permalink": THREAD_URL}
        for name in (
            "chat_postMessage", "chat_postEphemeral", "chat_update", "chat_getPermalink",
            "reactions_add", "reactions_remove",
        ):  # fmt: skip
            monkeypatch.setattr(app.client, name, getattr(client, name))
        settings = {
            "channel_id": CHANNEL,
            "ideator_ids": {"U_ONE", "U_TWO"},
            "project_repos": {"FAC": tmp_path / "repos" / "sandbox"},
            "checkouts_dir": tmp_path / "worktrees",
            "db_path": str(tmp_path / "ideas.db"),
            "schema": {"type": "object"},
            "model": "test-model",
            "run_cli": Mock(return_value=output(turn())),
            "repo_lock": lambda path: threading.Lock(),
            "private_dirs": [Path("/srv/factory/orchestrator")],
            "jira_url": JIRA,
            "create_feature": Mock(return_value=("FAC-9", [])),
        }
        it = Ideation(app, **{**settings, **changes})
        it.ensure_checkout = Mock(return_value=tmp_path)
        it.register()
        it.client = client
        return it

    return build


def send(it, ts, text="", *, thread=None, user="U_ONE", kind=None, channel=CHANNEL, wait=True, **extra):
    """Deliver an event through Bolt, the way Slack does."""
    event = {"type": kind or ("message" if thread else "app_mention"), "channel": channel, "user": user}
    event |= {"ts": ts, "text": text, **({"thread_ts": thread} if thread else {}), **extra}
    body = {"type": "event_callback", "team_id": "T_TEST", "event": event}
    response = it.app.dispatch(BoltRequest(mode="socket_mode", body=body))
    assert response.status == 200
    if wait:
        settle(it)


def settle(it):
    deadline = time.time() + 5
    time.sleep(0.05)  # Bolt runs handlers in its own threads
    while it._active or it.app.listener_runner.listener_executor._work_queue.qsize():
        assert time.time() < deadline, "the runner did not stop"
        time.sleep(0.01)


def posts(it):
    return [
        "\n".join(b["text"]["text"] for b in c.kwargs["blocks"] if b["type"] == "section")
        for c in it.client.chat_postMessage.call_args_list
    ]


def commands(it):
    return [c.args[0] for c in it.run_cli.call_args_list]


def option(cmd, name):
    return cmd[cmd.index(name) + 1]


# --- Conversation ---
def test_mention_starts_and_replies_continue_one_session(ideas):
    it = ideas()
    send(it, "1.0", "<@U_BOT> a plant tracker")
    send(it, "2.0", "for gardeners", thread="1.0")

    first, second = commands(it)
    assert first[2] == "/factory-ideate a plant tracker"
    assert option(second, "--resume") == option(first, "--session-id")
    assert "From U_ONE:\nfor gardeners" in second[2]
    assert "plant" not in second[2]
    assert {c.kwargs["thread_ts"] for c in it.client.chat_postMessage.call_args_list} == {"1.0"}


def test_threads_have_separate_sessions(ideas):
    it = ideas()
    send(it, "1.0", "one")
    send(it, "2.0", "two")
    assert len({option(c, "--session-id") for c in commands(it)}) == 2


def test_questions_are_numbered(ideas):
    questions = [{"number": 2, "question": "Who?", "guess": "You"}, {"number": 5, "question": "When?", "guess": "Now"}]
    it = ideas(run_cli=Mock(return_value=output(turn("Hi", questions))))
    send(it, "1.0", "idea")
    assert posts(it) == ["Hi\n\n*2.* Who?\n_My guess:_ You\n\n*5.* When?\n_My guess:_ Now"]


@pytest.mark.parametrize(
    "event",
    [
        {"ts": "1.0", "text": "idea", "channel": "C_OTHER"},
        {"ts": "3.0", "text": "a mention inside a thread", "thread": "1.0", "kind": "app_mention"},
        {"ts": "3.0", "text": "not a mention", "kind": "message"},
        {"ts": "3.0", "text": "unknown thread", "thread": "9.0"},
        {"ts": "3.0", "text": "from a bot", "thread": "1.0", "bot_id": "B_OTHER"},
        {"ts": "3.0", "text": "edited", "thread": "1.0", "subtype": "message_changed"},
        {"ts": "3.0", "text": "joined", "thread": "1.0", "subtype": "channel_join"},
        {"ts": "3.0", "text": "  ", "thread": "1.0"},
    ],
)
def test_other_events_are_ignored(ideas, event):
    it = ideas()
    send(it, "1.0", "idea")
    it.run_cli.reset_mock()
    it.client.reset_mock()
    send(it, **event)
    it.run_cli.assert_not_called()
    assert it.client.mock_calls == []


@pytest.mark.parametrize("subtype", ["thread_broadcast", "file_share"])
def test_replies_with_extras_still_count(ideas, subtype):
    it = ideas()
    send(it, "1.0", "idea")
    send(it, "2.0", "answer", thread="1.0", subtype=subtype)
    assert len(commands(it)) == 2


def test_mention_without_an_idea_explains_what_to_do(ideas):
    it = ideas()
    send(it, "1.0", "<@U_BOT>")
    it.run_cli.assert_not_called()
    assert "with your idea" in posts(it)[0]


@pytest.mark.parametrize("thread", [None, "1.0"])
def test_people_not_on_the_list_are_refused_privately(ideas, thread):
    it = ideas()
    send(it, "1.0", "idea")
    it.run_cli.reset_mock()
    it.client.reset_mock()

    send(it, "2.0", "me too", thread=thread, user="U_OTHER")

    it.run_cli.assert_not_called()
    it.client.chat_postMessage.assert_not_called()
    assert it.client.chat_postEphemeral.call_args.kwargs["user"] == "U_OTHER"


# --- One turn at a time ---
def test_repeated_events_are_answered_once(ideas):
    it = ideas()
    for _ in range(2):
        send(it, "1.0", "idea")
        send(it, "2.0", "reply", thread="1.0")
    assert len(commands(it)) == 2


def test_messages_during_a_turn_are_answered_together(ideas):
    started, finish = threading.Event(), threading.Event()
    running, most = [], []

    def run_cli(cmd, cwd, timeout):
        running.append(1)
        most.append(len(running))
        started.set()
        assert finish.wait(5)
        running.pop()
        return output(turn())

    it = ideas(run_cli=Mock(side_effect=run_cli))
    send(it, "1.0", "idea", wait=False)
    assert started.wait(5)
    send(it, "2.0", "1: yes", thread="1.0", wait=False)
    send(it, "3.0", "2: no", thread="1.0", user="U_TWO", wait=False)
    time.sleep(0.2)
    finish.set()
    settle(it)

    assert len(commands(it)) == 2
    assert "From U_ONE:\n1: yes\n\nFrom U_TWO:\n2: no" in commands(it)[1][2]
    assert max(most) == 1


def test_concurrent_turns_are_limited(ideas):
    finish, running, most, lock = threading.Event(), [], [], threading.Lock()

    def run_cli(cmd, cwd, timeout):
        with lock:
            running.append(1)
            most.append(len(running))
        assert finish.wait(5)
        with lock:
            running.pop()
        return output(turn())

    it = ideas(run_cli=Mock(side_effect=run_cli))
    for n in range(1, 5):
        send(it, f"{n}.0", "idea", wait=False)
    time.sleep(0.3)
    finish.set()
    settle(it)
    assert len(commands(it)) == 4
    assert max(most) == ideation_module.MAX_CONCURRENT_TURNS


# --- Failures and restarts ---
@pytest.mark.parametrize(
    "failure, message",
    [
        ((1, "", "secret path /srv/x"), "Claude reported an error"),
        ((0, "not json", ""), "Claude reported an error"),
        ((0, json.dumps({"is_error": True, "structured_output": turn()}), ""), "Claude reported an error"),
        ((1, "", "No conversation found with session ID: x"), "expired"),
        (subprocess.TimeoutExpired("claude", 1), "longer than 10 minutes"),
        (OSError("secret path /srv/x"), "something went wrong"),
    ],
)
def test_a_failed_turn_is_reported_and_retried_with_the_next_reply(ideas, failure, message):
    it = ideas(run_cli=Mock(side_effect=[failure, output(turn("Better"))]))
    send(it, "1.0", "idea")
    assert message in posts(it)[0]
    assert "secret" not in posts(it)[0]

    send(it, "2.0", "try again", thread="1.0")
    assert commands(it)[1][2] == "/factory-ideate idea\n\ntry again"
    assert option(commands(it)[1], "--session-id") != option(commands(it)[0], "--session-id")
    assert posts(it)[1] == "Better"


def test_restart_answers_waiting_messages_and_keeps_sessions(ideas):
    before = ideas()
    send(before, "1.0", "idea")
    before.start = Mock()  # the worker stops before answering
    send(before, "2.0", "reply", thread="1.0")

    after = ideas()
    after.recover()
    settle(after)

    (cmd,) = commands(after)
    assert option(cmd, "--resume") == option(commands(before)[0], "--session-id")
    assert "reply" in cmd[2]

    again = ideas()
    again.recover()
    settle(again)
    again.run_cli.assert_not_called()


def test_the_message_shows_progress(ideas):
    it = ideas()
    it.client.reactions_add.side_effect = RuntimeError("no permission")  # not a reason to fail
    send(it, "1.0", "idea")
    assert it.client.reactions_add.call_args.kwargs["timestamp"] == "1.0"
    assert it.client.reactions_remove.call_args.kwargs["timestamp"] == "1.0"
    assert posts(it) == ["Hello"]


# --- Choosing a project ---
@pytest.fixture
def projects(ideas, tmp_path):
    repos = {"BRF": "briefly-ai", "FAC": "factory-sandbox", "WEB": "website", "SHP": "shipyard"}
    return ideas(project_repos={key: tmp_path / name for key, name in repos.items()})


def chosen(it):
    return it.ensure_checkout.call_args.args[0].name


@pytest.mark.parametrize(
    "idea, repo",
    [
        ("Follow-up chat for the briefly-ai app (BRF)", "briefly-ai"),
        ("Follow-up chat for the briefly-ai app", "briefly-ai"),
        ("Briefly AI: follow-up chat", "briefly-ai"),
        ("add chat to briefly_ai.", "briefly-ai"),
        ("WEB: a dark mode", "website"),
        ("Make BRF look like the website", "briefly-ai"),  # a key is the clearest signal
    ],
)
def test_project_is_worked_out_from_the_idea(projects, idea, repo):
    send(projects, "1.0", idea)
    assert chosen(projects) == repo
    (reply,) = posts(projects)
    assert reply.startswith(f"_Project: *{repo}*.")

    send(projects, "2.0", "and more", thread="1.0")
    assert posts(projects)[1] == "Hello"  # said once


@pytest.mark.parametrize("idea", ["a web page", "for shipyard or briefly-ai", "FAC or WEB", "something brief"])
@pytest.mark.parametrize("answer", ["briefly-ai", "Briefly", "the briefly ai one", "brf"])
def test_unclear_project_is_asked_for_by_name(projects, idea, answer):
    send(projects, "1.0", idea)
    projects.run_cli.assert_not_called()
    assert posts(projects) == [
        "Which project is this for? Reply with its name:\n• briefly-ai\n• factory-sandbox\n• shipyard\n• website"
    ]

    projects.recover()  # a restart does not ask again
    settle(projects)
    assert len(posts(projects)) == 1

    send(projects, "2.0", answer, thread="1.0")
    assert chosen(projects) == "briefly-ai"
    assert commands(projects)[0][2].startswith(f"/factory-ideate {idea}")


def test_similar_project_names(ideas, tmp_path):
    it = ideas(project_repos={"A": tmp_path / "briefly", "B": tmp_path / "briefly-ai"})
    send(it, "1.0", "for briefly-ai please")
    assert chosen(it) == "briefly-ai"
    send(it, "2.0", "for briefly please")
    assert chosen(it) == "briefly"


def test_projects_sharing_a_repo_show_their_keys(ideas, tmp_path):
    it = ideas(project_repos={"ONE": tmp_path / "app", "TWO": tmp_path / "app"})
    send(it, "1.0", "for the app")
    assert "• app (ONE)\n• app (TWO)" in posts(it)[0]
    send(it, "2.0", "TWO", thread="1.0")
    assert it.thread("1.0")["project_key"] == "TWO"


# --- What the agent may do ---
def test_agent_limits(ideas):
    it = ideas()
    send(it, "1.0", "idea")
    (cmd,) = commands(it)
    assert option(cmd, "--tools") == "Read,Glob,Grep,WebSearch,WebFetch"
    assert option(cmd, "--allowedTools") == "Read(./**),WebSearch,WebFetch"
    denied = option(cmd, "--disallowedTools").split(",")
    assert {"Read(**/.env*)", "Read(//srv/factory/orchestrator/**)", "WebFetch(domain:localhost)"} <= set(denied)
    assert "--strict-mcp-config" in cmd
    assert option(cmd, "--model") == "test-model"


def test_messages_cannot_attach_files_or_run_commands(ideas):
    it = ideas()
    send(it, "1.0", "see @/etc/passwd")
    send(it, "2.0", "/clear", thread="1.0")
    first, second = (cmd[2] for cmd in commands(it))
    assert "@" not in first and "/etc/passwd" in first
    assert not second.startswith("/")


def test_slack_text_is_decoded():
    assert clean_message("<@U_BOT|bot> a &lt; b &amp;&amp; c") == "a < b && c"
    assert clean_message("<@U_BOT> ask <@U_TWO>") == "ask U_TWO"


def test_checkout_follows_main_and_has_no_env_file(ideas, real_subprocess, tmp_path):
    def git(*args, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd, check=True)

    origin, repo = tmp_path / "origin", tmp_path / "repos" / "sandbox"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    (origin / "app.py").write_text("one")
    git("add", ".", cwd=origin)
    git("commit", "-qm", "one", cwd=origin)
    git("clone", "-q", str(origin), str(repo), cwd=tmp_path)
    (repo / ".env").write_text("SECRET=1")

    it = ideas()
    del it.ensure_checkout  # use the real one
    path = it.ensure_checkout(repo, refresh=True)
    assert (path / "app.py").read_text() == "one"
    assert not (path / ".env").exists()

    (origin / "app.py").write_text("two")
    git("commit", "-qam", "two", cwd=origin)
    it.ensure_checkout(repo, refresh=False)
    assert (path / "app.py").read_text() == "one"
    assert it.ensure_checkout(repo, refresh=True) == path
    assert (path / "app.py").read_text() == "two"


# --- Briefs and formatting ---
def test_brief_is_posted_and_saved(ideas):
    it = ideas(run_cli=Mock(return_value=output(turn("Ready", brief=BRIEF))))
    send(it, "1.0", "idea")
    assert posts(it) == ["Ready", brief_text(BRIEF)]
    send(it, "2.0", "change it", thread="1.0")
    saved = it.thread("1.0")
    assert (json.loads(saved["brief"]), saved["brief_version"]) == (BRIEF, 2)


def test_brief_layout():
    text = brief_text(BRIEF)
    assert text.startswith("*Add &lt;median&gt;*\n*Issue Type:* Feature\n*Priority:* High\n*Labels:* maths\n")
    assert "*Blocked By:* FAC-1: Needed first" in text
    assert "People &amp; teams" in text
    assert "*1. Library*\n• One\n• Two" in text
    assert "☐ Works" in text
    assert "Component" not in text and "Dependencies" not in text and "Assumptions" not in text


def test_brief_uses_every_field_the_skill_returns():
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert set(schema["properties"]["brief"]["anyOf"][1]["required"]) == set(BRIEF)


@pytest.mark.parametrize("text", ["word " * 3000, "line\n" * 3000, "x" * 9000])
def test_long_text_fits_slack_limits(text):
    blocks = sections(text)
    assert all(0 < len(b["text"]["text"]) <= 3000 for b in blocks)
    assert "".join("".join(split_text(text)).split()) == "".join(text.split())


def test_replies_cannot_notify_the_channel(ideas):
    it = ideas(run_cli=Mock(return_value=output(turn("<!channel> see <https://example.com|this>"))))
    send(it, "1.0", "idea")
    assert posts(it) == ["&lt;!channel> see <https://example.com|this>"]


# --- Creating the Jira feature ---
def button(it, index=-1):
    """The button on one of the posted messages, if it has one."""
    last = it.client.chat_postMessage.call_args_list[index].kwargs["blocks"][-1]
    return last["elements"][0] if last["type"] == "actions" else None


def click(it, pressed):
    blocks = [*sections("the brief"), {"type": "actions", "elements": [pressed]}]
    it.on_create({"user": {"id": "U_APPROVER"}, "actions": [pressed], "message": {"ts": "5.0", "blocks": blocks}})


def private_replies(it):
    return [c.kwargs["text"] for c in it.client.chat_postEphemeral.call_args_list]


@pytest.fixture
def briefed(ideas):
    """An idea whose brief is waiting for an approver."""

    def build(**changes):
        it = ideas(**{"run_cli": Mock(return_value=output(turn("Ready", brief=BRIEF))), **changes})
        send(it, "1.0", "idea")
        return it

    return build


def test_button_creates_the_ticket(briefed):
    it = briefed()
    assert button(it)["text"]["text"] == "Create in Backlog"
    assert button(it, 0) is None  # only the brief has one

    click(it, button(it))

    it.create_feature.assert_called_once_with("FAC", BRIEF, build_brief_adf(BRIEF, THREAD_URL), "idea-1.0")
    link = f"*<{JIRA}/browse/FAC-9|FAC-9: Add &lt;median&gt;>*"
    assert link in posts(it)[-1]
    assert "Please check" not in posts(it)[-1]
    update = it.client.chat_update.call_args.kwargs
    assert update["ts"] == "5.0"
    assert [b["type"] for b in update["blocks"]] == ["section", "section"]
    assert link in update["blocks"][-1]["text"]["text"]


def test_ticket_notes_are_shown_in_the_thread(briefed):
    it = briefed(create_feature=Mock(return_value=("FAC-9", ["Component '<x>' was left out"])))
    it.client.chat_update.side_effect = RuntimeError("Slack is down")  # not a reason to fail
    click(it, button(it))
    assert "Please check:\n• Component '&lt;x&gt;' was left out" in posts(it)[-1]


def test_double_click_creates_one_ticket(briefed):
    started, finish = threading.Event(), threading.Event()

    def create(*args):
        started.set()
        assert finish.wait(5)
        return "FAC-9", []

    it = briefed(create_feature=Mock(side_effect=create))
    pressed = button(it)
    first = threading.Thread(target=click, args=(it, pressed))
    first.start()
    assert started.wait(5)
    click(it, pressed)
    send(it, "2.0", "one more thing", thread="1.0")
    finish.set()
    first.join(5)
    click(it, pressed)

    assert it.create_feature.call_count == 1
    assert len(commands(it)) == 1
    assert "already being created" in private_replies(it)[0]
    assert "already in Jira as" in private_replies(it)[1]
    assert any("didn't use this reply" in post for post in posts(it))


def test_old_button_changes_nothing(briefed):
    it = briefed()
    old = button(it)
    send(it, "2.0", "change it", thread="1.0")
    click(it, old)
    it.create_feature.assert_not_called()
    assert "out of date" in private_replies(it)[0]
    click(it, button(it))
    it.create_feature.assert_called_once()


def test_button_waits_while_a_reply_is_being_answered(briefed):
    it = briefed()
    it._active.add("1.0")
    click(it, button(it))
    it.create_feature.assert_not_called()
    assert "newer reply" in private_replies(it)[0]


def test_replies_after_creation_are_told_about_the_ticket(briefed):
    it = briefed()
    click(it, button(it))
    send(it, "2.0", "also add dark mode", thread="1.0")
    assert len(commands(it)) == 1
    assert "already in Jira as" in posts(it)[-1] and "FAC-9" in posts(it)[-1]


@pytest.mark.parametrize(
    "error, message",
    [(CreateError("Jira answered 400. bad <field>"), "bad &lt;field&gt;"), (OSError("secret /srv/x"), "something went wrong")],
)
def test_refused_ticket_can_be_retried_or_refined(briefed, error, message):
    it = briefed(create_feature=Mock(side_effect=[error, ("FAC-9", [])]))
    click(it, button(it))
    assert message in posts(it)[-1] and "secret" not in posts(it)[-1]
    retry = button(it)
    assert retry["text"]["text"] == "Retry"

    send(it, "2.0", "change it", thread="1.0")  # the conversation is still open
    assert len(commands(it)) == 2
    click(it, retry)
    assert "out of date" in private_replies(it)[0]
    click(it, button(it))
    assert it.thread("1.0")["issue_key"] == "FAC-9"


def test_unclear_result_asks_to_check_before_retrying(briefed):
    errors = [CreateUnclear("Jira did not confirm the ticket"), OSError("search failed"), ("FAC-9", [])]
    it = briefed(create_feature=Mock(side_effect=errors))
    click(it, button(it))
    assert "look for the label `idea-1.0`" in posts(it)[-1]

    # The ticket may hold this brief, so the brief must not change, even after another failure
    for ts in ("2.0", "3.0"):
        send(it, ts, "change it", thread="1.0")
        assert "don't know yet" in posts(it)[-1]
        click(it, button(it, 2))
    assert len(commands(it)) == 1
    assert it.thread("1.0")["state"] == "created"


def test_restart_while_creating_offers_a_retry(briefed, ideas):
    before = briefed()
    before._update_thread("1.0", state="creating")

    after = ideas()
    after.recover()
    after.create_feature.assert_not_called()
    assert "worker restarted" in posts(after)[0]
    click(after, button(after))
    assert after.thread("1.0")["state"] == "created"

    again = ideas()
    again.recover()
    assert posts(again) == []


def adf_lines(node):
    """The text of each heading and paragraph."""
    if node["type"] in ("heading", "paragraph"):
        return ["".join(child["text"] for child in node["content"])]
    return [line for child in node["content"] for line in adf_lines(child)]


def test_description_has_every_section():
    brief = {
        **BRIEF,
        "background": "One.\n\nTwo (https://a.example.test/x).",
        "dependencies": ["A key"],
        "assumptions_and_open_questions": ["Assumption: fine"],
    }
    doc = build_brief_adf(brief, THREAD_URL)
    assert adf_lines(doc) == [
        "Refined in this Slack thread",
        "Background & Problem Statement", "One.", "Two (https://a.example.test/x).",
        "Objective", "Add it.",
        "In Scope", "1. Library", "One", "Two",
        "Out of Scope", "Mean: exists",
        "Dependencies & Prerequisites", "Blocked by FAC-1: Needed first", "A key",
        "Success Criteria", "Works",
        "Assumptions & Open Questions", "Assumption: fine",
    ]  # fmt: skip
    for url in (THREAD_URL, "https://a.example.test/x"):
        assert json.dumps({"href": url}) in json.dumps(doc)


def test_description_leaves_out_empty_sections():
    lines = adf_lines(build_brief_adf({**BRIEF, "blocked_by": []}, THREAD_URL))
    assert "Dependencies & Prerequisites" not in lines and "Assumptions & Open Questions" not in lines


class FakeJira:
    """Answers the requests that creating a feature makes, and records what was posted."""

    def __init__(self):
        self.posted = []
        self.found = []
        self.status = "Backlog"
        self.create = (201, {"key": "FAC-9"})
        self.link_status = 201
        self.types = [{"id": "1", "name": "Bug"}, {"id": "2", "name": "Feature"}]
        self.fields = [
            {"fieldId": "labels"},
            {"fieldId": "priority", "allowedValues": [{"id": "20", "name": "High"}]},
            {"fieldId": "components", "allowedValues": [{"id": "30", "name": "Maths"}]},
        ]

    @staticmethod
    def answer(status, body):
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(body).encode()
        return resp

    def get(self, url, params=None, **kwargs):
        path = url.removeprefix(f"{JIRA}/rest/api/3/")
        if path == "search/jql":
            assert params["jql"] == 'project = "FAC" AND labels = "idea-1.0"'
            return self.answer(200, {"issues": self.found})
        bodies = {
            "issue/createmeta/FAC/issuetypes": {"issueTypes": self.types},
            "issue/createmeta/FAC/issuetypes/2": {"fields": self.fields},
            "issue/FAC-9/transitions": {"transitions": [{"id": "7", "to": {"name": "Backlog"}}]},
            "issue/FAC-9": {"fields": {"status": {"name": self.status}}},
        }
        if path.endswith("transitions") and self.status == "Backlog":
            return self.answer(200, {"transitions": []})  # Jira does not offer the current status
        return self.answer(200, bodies[path])

    def post(self, url, json=None, **kwargs):
        path = url.removeprefix(f"{JIRA}/rest/api/3/")
        self.posted.append((path, json))
        if path == "issue":
            if isinstance(self.create, Exception):
                raise self.create
            return self.answer(*self.create)
        return self.answer(self.link_status if path == "issueLink" else 204, {})

    def sent(self, path):
        return [body for posted, body in self.posted if posted == path]


@pytest.fixture
def jira(monkeypatch, worker):
    fake = FakeJira()
    monkeypatch.setattr(worker.requests, "get", fake.get)
    monkeypatch.setattr(worker.requests, "post", fake.post)
    return fake


def create(worker, **changes):
    return worker.create_feature("FAC", {**BRIEF, **changes}, {"type": "doc"}, "idea-1.0")


def test_ticket_fields_and_links(worker, jira):
    assert create(worker, component="maths", title="Add\nmedian") == ("FAC-9", [])
    assert jira.sent("issue") == [
        {
            "fields": {
                "project": {"key": "FAC"},
                "issuetype": {"id": "2"},
                "summary": "Add median",
                "description": {"type": "doc"},
                "labels": ["idea-1.0", "maths"],
                "priority": {"id": "20"},
                "components": [{"id": "30"}],
            }
        }
    ]
    assert jira.sent("issueLink") == [
        {"type": {"name": "Blocks"}, "inwardIssue": {"key": "FAC-1"}, "outwardIssue": {"key": "FAC-9"}}
    ]
    assert jira.sent("issue/FAC-9/transitions") == []


def test_ticket_that_starts_elsewhere_moves_to_backlog(worker, jira):
    jira.status = "To Do"
    assert create(worker) == ("FAC-9", [])
    assert jira.sent("issue/FAC-9/transitions") == [{"transition": {"id": "7"}}]


@pytest.mark.parametrize("failure", [Mock(return_value=False), Mock(side_effect=requests.Timeout())])
def test_ticket_that_cannot_move_is_reported(monkeypatch, worker, jira, failure):
    monkeypatch.setattr(worker, "transition_issue", failure)
    key, notes = create(worker)
    assert key == "FAC-9"
    assert "could not move it to Backlog" in notes[0]


def test_what_jira_does_not_accept_is_left_out(worker, jira):
    jira.fields = [f for f in jira.fields if f["fieldId"] != "priority"]
    jira.link_status = 404
    key, notes = create(worker, component="Unknown")
    assert key == "FAC-9"
    assert not {"priority", "components"} & set(jira.sent("issue")[0]["fields"])
    assert [note.split(",")[0] for note in notes] == [
        "Priority 'High' was left out",
        "Component 'Unknown' was left out",
        "I could not add the link 'is blocked by FAC-1'.",
    ]


@pytest.mark.parametrize("status", ["Backlog", "Spec"])
def test_retry_uses_the_ticket_that_exists(worker, jira, status):
    jira.found = [{"key": "FAC-9", "fields": {"status": {"name": status}}}]
    key, notes = create(worker)
    assert key == "FAC-9"
    assert [path for path, _ in jira.posted] == ["issueLink"]  # neither created nor moved
    assert ("It is in Spec, not Backlog." in notes) == (status == "Spec")


@pytest.mark.parametrize("answer", [requests.Timeout(), requests.ConnectionError(), (502, {}), (201, {})])
def test_unconfirmed_ticket_is_unclear(worker, jira, answer):
    jira.create = answer
    with pytest.raises(CreateUnclear):
        create(worker)


def test_refused_ticket_gives_jiras_reason(worker, jira):
    jira.create = (400, {"errorMessages": [], "errors": {"customfield_1": "Team is required."}})
    with pytest.raises(CreateError, match="customfield_1: Team is required."):
        create(worker)


def test_ticket_needs_the_issue_type_and_labels(monkeypatch, worker, jira):
    jira.fields = []
    with pytest.raises(CreateError, match="Labels"):
        create(worker)
    monkeypatch.setattr(worker, "JIRA_IDEA_ISSUE_TYPE", "Epic")
    with pytest.raises(CreateError, match="no issue type Epic.*bug, feature"):
        create(worker)
    assert jira.posted == []


# --- Connecting to the worker ---
@pytest.fixture
def installed_skill(monkeypatch, tmp_path, worker):
    skill = tmp_path / "claude" / "skills" / "factory-ideate"
    skill.mkdir(parents=True)
    (skill / "turn.schema.json").write_text(SCHEMA_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("SLACK_IDEAS_CHANNEL_ID", CHANNEL)
    monkeypatch.delenv("SLACK_IDEATOR_IDS", raising=False)
    monkeypatch.setattr(worker, "app", App(token="xoxb-test"))
    return skill


def test_off_without_a_channel(monkeypatch, worker, installed_skill, caplog):
    monkeypatch.setenv("SLACK_IDEAS_CHANNEL_ID", "")
    assert worker.start_ideation() is None
    assert worker.app._listeners == []
    assert "SLACK_IDEAS_CHANNEL_ID is not set" in caplog.text


def test_startup_log_says_what_is_running(worker, installed_skill, caplog):
    caplog.set_level("INFO")
    worker.log_listening(worker.start_ideation())
    assert "Factory worker is running: projects FAC (sandbox), approvals in Slack channel C_TEST" in caplog.text
    assert f"Ideation bot is listening: Slack channel {CHANNEL}" in caplog.text

    caplog.clear()
    worker.log_listening(None)
    assert "Factory worker is running" in caplog.text
    assert "Ideation bot is not running" in caplog.text


def test_on_with_a_channel(monkeypatch, worker, installed_skill):
    it = worker.start_ideation()
    assert len(worker.app._listeners) == 2
    assert it.ideator_ids == {"U_APPROVER"}
    assert it.create_feature is worker.create_feature
    assert it.project_repos == {"FAC": worker.REPOS_DIR / "sandbox"}
    monkeypatch.setenv("SLACK_IDEATOR_IDS", "U1, U2")
    assert worker.start_ideation().ideator_ids == {"U1", "U2"}


def test_button_reaches_the_ideation_bot(monkeypatch, worker, caplog):
    body = {"actions": []}
    worker.handle_create_idea(Mock(), body)
    assert "ideation is off" in caplog.text
    monkeypatch.setattr(worker, "ideation", Mock())
    worker.handle_create_idea(Mock(), body)
    worker.ideation.on_create.assert_called_once_with(body)


def test_a_missing_skill_does_not_stop_the_factory(worker, installed_skill, caplog):
    os.remove(installed_skill / "turn.schema.json")
    assert worker.start_ideation() is None
    assert "Ideation is off" in caplog.text
