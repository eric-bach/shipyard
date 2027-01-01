"""Refines ideas in Slack threads. Each thread is one resumable Claude session.

Do not import worker.py here: the server runs it as `__main__`, so importing it would run it a
second time and build another Slack app. The worker passes in what this module needs instead.
"""

import html
import json
import logging
import re
import sqlite3
import subprocess
import threading
import uuid
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from slack_bolt import App

log = logging.getLogger("factory-ideation")

TOOLS = "Read,Glob,Grep,WebSearch,WebFetch"
# Plain `Read` would allow any file on the server. These rules also cover Glob and Grep.
ALLOWED_TOOLS = "Read(./**),WebSearch,WebFetch"
DENIED_TOOLS = [
    "Read(**/.env*)",
    "Read(~/.ssh/**)",
    "Read(~/.claude/**)",
    "Read(~/.config/**)",
    "WebFetch(domain:localhost)",
    "WebFetch(domain:127.0.0.1)",
    "WebFetch(domain:0.0.0.0)",
    "WebFetch(domain:169.254.169.254)",
]
MAX_TURNS = 30
TURN_TIMEOUT = 600
GIT_TIMEOUT = 300
MAX_CONCURRENT_TURNS = 2
# Slack allows 3,000 characters in a section. Escaping happens first, so this is the final length.
SECTION_LIMIT = 2900
WORKING_EMOJI = "hourglass_flowing_sand"
CREATE_ACTION = "factory_create_idea"  # handled in worker.py


class TurnError(Exception):
    """A turn failed. The message is shown in the thread."""


class CreateError(Exception):
    """Jira refused, so there is no ticket. The message is shown in the thread."""


class CreateUnclear(Exception):
    """Jira did not answer properly, so the ticket may or may not exist."""


# --- Text helpers ---
def clean_message(text: str) -> str:
    """Make Slack text safe to use in a Claude prompt."""
    text = re.sub(r"^(\s*<@[^>]+>)+", "", text)  # the mention that called the bot
    text = html.unescape(re.sub(r"<@([^>|]+)[^>]*>", r"\1", text)).strip()
    # Claude Code attaches the file after an "@", even one its Read rules do not allow
    return text.replace("@", "＠")


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def without_broadcasts(text: str) -> str:
    """Keep the agent's Slack formatting, but never let it notify a channel."""
    return text.replace("<!", "&lt;!")


def split_text(text: str, limit: int = SECTION_LIMIT) -> list[str]:
    """Split text into pieces that fit the limit, at line breaks or spaces where possible."""
    pieces = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), 0) or max(text.rfind(" ", 0, limit), 0) or limit
        pieces.append(text[:cut])
        text = text[cut:].lstrip("\n ")
    return [*pieces, text] if text else pieces


def sections(text: str) -> list[dict]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": piece}} for piece in split_text(text)]


def reply_text(turn: dict) -> str:
    """The agent's message, followed by its numbered questions."""
    questions = [f"*{q['number']}.* {q['question']}\n_My guess:_ {q['guess']}" for q in turn["questions"]]
    return without_broadcasts("\n\n".join([turn["reply"], *questions]))


def brief_text(brief: dict) -> str:
    """The brief in Slack formatting, laid out like the Jira feature it will become."""

    def bullets(items: list[str], mark: str = "•") -> str:
        return "\n".join(f"{mark} {escape(item)}" for item in items)

    fields = [f"*{escape(brief['title'])}*", "*Issue Type:* Feature", f"*Priority:* {brief['priority']}"]
    if brief["component"]:
        fields.append(f"*Component:* {escape(brief['component'])}")
    if brief["labels"]:
        fields.append(f"*Labels:* {', '.join(brief['labels'])}")
    fields += [f"*Blocked By:* {b['key']}: {escape(b['reason'])}" for b in brief["blocked_by"]]

    areas = [f"*{n}. {escape(a['area'])}*\n{bullets(a['items'])}" for n, a in enumerate(brief["in_scope"], 1)]
    parts = [
        ("Background & Problem Statement", escape(brief["background"])),
        ("Objective", escape(brief["objective"])),
        ("In Scope", "\n\n".join(areas)),
        ("Out of Scope", bullets(brief["out_of_scope"])),
        ("Dependencies & Prerequisites", bullets(brief["dependencies"])),
        ("Success Criteria", bullets(brief["success_criteria"], "☐")),
        ("Assumptions & Open Questions", bullets(brief["assumptions_and_open_questions"])),
    ]
    return "\n".join(fields) + "".join(f"\n\n*{escape(name)}*\n{text}" for name, text in parts if text)


def build_brief_adf(brief: dict, thread_url: str) -> dict:
    """The Jira description, with the same sections as `brief_text`."""

    def text(value: str) -> list[dict]:
        """Jira only makes an address clickable if it is marked as a link."""
        nodes = []
        for piece in re.split(r"(https?://[^\s<>()]*[^\s<>().,;:!?'\"])", value):
            if piece:
                node = {"type": "text", "text": piece}
                if piece.startswith(("http://", "https://")):
                    node["marks"] = [{"type": "link", "attrs": {"href": piece}}]
                nodes.append(node)
        return nodes

    def paragraph(value: str) -> dict:
        return {"type": "paragraph", "content": text(value)}

    def paragraphs(value: str) -> list[dict]:
        return [paragraph(part.strip()) for part in re.split(r"\n\s*\n", value) if part.strip()]

    def heading(value: str, level: int) -> dict:
        return {"type": "heading", "attrs": {"level": level}, "content": [{"type": "text", "text": value}]}

    def bullets(items: list[str]) -> list[dict]:
        entries = [{"type": "listItem", "content": [paragraph(item)]} for item in items]
        return [{"type": "bulletList", "content": entries}] if entries else []

    scope = []
    for n, area in enumerate(brief["in_scope"], 1):
        scope += [heading(f"{n}. {area['area']}", 3), *bullets(area["items"])]
    # Jira links have no room for the reason, so it is kept here
    blockers = [f"Blocked by {b['key']}: {b['reason']}" for b in brief["blocked_by"]]
    parts = [
        ("Background & Problem Statement", paragraphs(brief["background"])),
        ("Objective", paragraphs(brief["objective"])),
        ("In Scope", scope),
        ("Out of Scope", bullets(brief["out_of_scope"])),
        ("Dependencies & Prerequisites", bullets(blockers + brief["dependencies"])),
        ("Success Criteria", bullets(brief["success_criteria"])),
        ("Assumptions & Open Questions", bullets(brief["assumptions_and_open_questions"])),
    ]
    link = {"type": "text", "text": "Slack thread", "marks": [{"type": "link", "attrs": {"href": thread_url}}]}
    content = [{"type": "paragraph", "content": [{"type": "text", "text": "Refined in this "}, link]}]
    for name, blocks in parts:
        if blocks:
            content += [heading(name, 2), *blocks]
    return {"type": "doc", "version": 1, "content": content}


class Ideation:
    def __init__(
        self,
        app: App,
        *,
        channel_id: str,
        ideator_ids: set[str],
        project_repos: dict[str, Path],
        checkouts_dir: Path,
        db_path: str,
        schema: dict,
        model: str,
        run_cli: Callable[[list[str], Path, int], tuple[int, str, str]],
        repo_lock: Callable[[Path], threading.Lock],
        private_dirs: list[Path],
        jira_url: str,
        create_feature: Callable[[str, dict, dict, str], tuple[str, list[str]]],
    ):
        self.app = app
        self.channel_id = channel_id
        self.ideator_ids = ideator_ids
        self.project_repos = project_repos
        self.checkouts_dir = checkouts_dir
        self.db_path = db_path
        self.schema = schema
        self.model = model
        self.run_cli = run_cli
        self.repo_lock = repo_lock
        self.jira_url = jira_url
        # Takes the project key, brief, description and label. Returns the issue key and any notes.
        self.create_feature = create_feature
        # Two slashes mark an absolute path in Claude's permission rules
        self.denied_tools = [*DENIED_TOOLS, *(f"Read(//{d.as_posix().lstrip('/')}/**)" for d in private_dirs)]

        self._lock = threading.Lock()
        self._active: set[str] = set()  # threads that have a runner
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_TURNS)
        self._init_db()

    def register(self):
        self.app.event("app_mention")(self.on_mention)
        self.app.event("message")(self.on_message)

    # --- SQLite state ---
    def _query(self, sql: str, params: tuple = ()) -> tuple[list[sqlite3.Row], int]:
        """Run one statement. Returns its rows and how many rows it changed."""
        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(sql, params)
            return cur.fetchall(), cur.rowcount

    def _init_db(self):
        self._query(
            """
            CREATE TABLE IF NOT EXISTS idea_threads (
                thread_ts TEXT PRIMARY KEY,
                project_key TEXT, -- NULL until we know which project the idea is for
                session_id TEXT, -- NULL until the first turn succeeds
                state TEXT NOT NULL DEFAULT 'open',
                    -- open | needs_project | creating | unclear (may be in Jira) | created
                brief TEXT, -- the latest brief, as JSON
                brief_version INTEGER NOT NULL DEFAULT 0,
                issue_key TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self._query(
            """
            CREATE TABLE IF NOT EXISTS idea_messages (
                ts TEXT PRIMARY KEY, -- Slack can send an event twice
                thread_ts TEXT NOT NULL,
                user_id TEXT NOT NULL,
                text TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0
            )
            """
        )

    def thread(self, thread_ts: str) -> dict | None:
        rows, _ = self._query("SELECT * FROM idea_threads WHERE thread_ts = ?", (thread_ts,))
        return dict(rows[0]) if rows else None

    def _update_thread(self, thread_ts: str, **values):
        columns = ", ".join(f"{name} = ?" for name in values)
        self._query(f"UPDATE idea_threads SET {columns} WHERE thread_ts = ?", (*values.values(), thread_ts))

    def _pending(self, thread_ts: str) -> list[dict]:
        rows, _ = self._query(
            "SELECT * FROM idea_messages WHERE thread_ts = ? AND done = 0 ORDER BY ts", (thread_ts,)
        )
        return [dict(row) for row in rows]

    def _save_message(self, event: dict, thread_ts: str, text: str) -> bool:
        """Returns False if this message was already saved."""
        _, changed = self._query(
            "INSERT OR IGNORE INTO idea_messages (ts, thread_ts, user_id, text) VALUES (?, ?, ?, ?)",
            (event["ts"], thread_ts, event["user"], text),
        )
        return changed == 1

    # --- Slack ---
    def on_mention(self, event: dict):
        """A mention outside a thread starts an idea. Replies in threads arrive as messages too."""
        if event.get("channel") != self.channel_id or event.get("thread_ts") or not self._from_person(event):
            return
        if not self._allowed(event):
            return
        ts, text = event["ts"], clean_message(event.get("text", ""))
        if not text:
            self._post(ts, "Mention me again with your idea in the same message, and I'll help you refine it.")
            return
        self._query("INSERT OR IGNORE INTO idea_threads (thread_ts) VALUES (?)", (ts,))
        if self._save_message(event, ts, text):
            self.start(ts)

    def on_message(self, event: dict):
        """A reply in a thread that started with an idea."""
        thread_ts = event.get("thread_ts")
        if event.get("channel") != self.channel_id or not thread_ts or thread_ts == event.get("ts"):
            return
        if event.get("subtype") not in (None, "thread_broadcast", "file_share") or not self._from_person(event):
            return
        if not self.thread(thread_ts) or not self._allowed(event):
            return
        text = clean_message(event.get("text", ""))
        if text and self._save_message(event, thread_ts, text) and not self.start(thread_ts):
            self._post(thread_ts, self._closed_text(self.thread(thread_ts)))

    @staticmethod
    def _from_person(event: dict) -> bool:
        return bool(event.get("user")) and not event.get("bot_id")

    def _allowed(self, event: dict) -> bool:
        """The worker's approver check skips events, so every handler here must call this."""
        user = event["user"]
        if user in self.ideator_ids:
            return True
        log.warning("Refused an idea message from %s", user)
        self.app.client.chat_postEphemeral(
            channel=self.channel_id,
            user=user,
            thread_ts=event.get("thread_ts"),
            text=f":lock: You are not on the list of people who can use this. Your Slack member ID is `{user}`.",
        )
        return False

    def _post(self, thread_ts: str, text: str, button: dict | None = None):
        self.app.client.chat_postMessage(
            channel=self.channel_id,
            thread_ts=thread_ts,
            text=text[:SECTION_LIMIT],  # used for notifications
            blocks=sections(text) + ([{"type": "actions", "elements": [button]}] if button else []),
            unfurl_links=False,
            unfurl_media=False,
        )

    def _show_working(self, ts: str, working: bool):
        """An emoji on the newest message. It is only a hint, so a failure here is not a problem."""
        react = self.app.client.reactions_add if working else self.app.client.reactions_remove
        try:
            react(channel=self.channel_id, timestamp=ts, name=WORKING_EMOJI)
        except Exception as exc:
            log.warning("Could not update the reaction on %s: %s", ts, exc)

    # --- Running turns ---
    def start(self, thread_ts: str) -> bool:
        """Answer the thread's waiting messages in the background, unless that is already happening.

        Returns False if the idea has gone to Jira, so the conversation is over.
        """
        with self._lock:
            if thread_ts in self._active:
                return True  # the current runner picks up new messages before it stops
            if self.thread(thread_ts)["state"] in ("creating", "unclear", "created"):
                return False
            self._active.add(thread_ts)
        threading.Thread(target=self._run_thread, args=(thread_ts,), daemon=True).start()
        return True

    def recover(self):
        """At startup, answer anything a restart cut off."""
        rows, _ = self._query(
            """
            SELECT DISTINCT thread_ts FROM idea_messages JOIN idea_threads USING (thread_ts)
            WHERE done = 0 AND state = 'open'
            """
        )
        for row in rows:
            self.start(row["thread_ts"])

        rows, _ = self._query("SELECT thread_ts FROM idea_threads WHERE state = 'creating'")
        for row in rows:
            self._update_thread(row["thread_ts"], state="unclear")
            try:
                self._post_unclear(self.thread(row["thread_ts"]), "the worker restarted while creating the ticket")
            except Exception:
                log.exception("Could not offer a retry in idea thread %s", row["thread_ts"])

    def _run_thread(self, thread_ts: str):
        tried: set[str] = set()
        while True:
            # Checked and released together, so a message can never arrive unnoticed in between
            with self._lock:
                try:
                    messages = self._pending(thread_ts)
                except Exception:
                    log.exception("Could not read idea thread %s", thread_ts)
                    messages = []
                # After a failure, only a new message is a reason to try again
                if {m["ts"] for m in messages} <= tried:
                    self._active.discard(thread_ts)
                    return
            tried |= {m["ts"] for m in messages}
            self._answer(thread_ts, messages)

    def _answer(self, thread_ts: str, messages: list[dict]):
        newest = messages[-1]["ts"]
        self._show_working(newest, True)
        try:
            thread = self.thread(thread_ts)
            project_key = thread["project_key"] or self._find_project(messages)
            if not project_key:
                self._update_thread(thread_ts, state="needs_project")
                names = "\n".join(f"• {name}" for name in sorted(map(self._project_name, self.project_repos)))
                self._post(thread_ts, f"Which project is this for? Reply with its name:\n{names}")
                return
            self._update_thread(thread_ts, project_key=project_key, state="open")

            with self._slots:
                turn = self._run_turn(thread_ts, project_key, thread["session_id"], messages)

            text = reply_text(turn)
            if not thread["session_id"] and len(self.project_repos) > 1:
                # The project may have been worked out from the message, so make a wrong guess easy to spot
                name = self._project_name(project_key)
                text = f"_Project: *{name}*. If that's wrong, start a new thread and name the right one._\n\n{text}"
            self._post(thread_ts, text)
            if turn["brief"]:
                self._query(
                    "UPDATE idea_threads SET brief = ?, brief_version = brief_version + 1 WHERE thread_ts = ?",
                    (json.dumps(turn["brief"]), thread_ts),
                )
                button = self._create_button(self.thread(thread_ts), "Create in Backlog")
                self._post(thread_ts, brief_text(turn["brief"]), button)
            for message in messages:
                self._query("UPDATE idea_messages SET done = 1 WHERE ts = ?", (message["ts"],))
        except Exception as exc:
            log.exception("Idea thread %s failed", thread_ts)
            # Other errors can contain commands and paths, which belong in the log
            reason = str(exc) if isinstance(exc, TurnError) else "something went wrong; the worker log has details"
            try:
                self._post(thread_ts, f":x: I couldn't answer: {reason}")
            except Exception:
                log.exception("Could not report the failure in idea thread %s", thread_ts)
        finally:
            self._show_working(newest, False)

    # --- Creating the Jira feature ---
    @staticmethod
    def _create_button(thread: dict, label: str) -> dict:
        value = {"thread_ts": thread["thread_ts"], "brief_version": thread["brief_version"]}
        return {
            "type": "button",
            "text": {"type": "plain_text", "text": label},
            "action_id": CREATE_ACTION,
            "value": json.dumps(value),
        }

    def _issue_link(self, thread: dict) -> str:
        title = escape(json.loads(thread["brief"])["title"])
        return f"*<{self.jira_url}/browse/{thread['issue_key']}|{thread['issue_key']}: {title}>*"

    def _closed_text(self, thread: dict) -> str:
        """Why a reply was not answered."""
        if thread["state"] == "created":
            return (
                f":information_source: This idea is already in Jira as {self._issue_link(thread)}. "
                "Make changes there, or start a new thread for another idea."
            )
        if thread["state"] == "unclear":
            return (
                ":information_source: I don't know yet whether this idea reached Jira, so I can't change the brief. "
                "An approver needs to press *Retry* first."
            )
        return ":information_source: The ticket is being created from the last brief, so I didn't use this reply."

    def _post_unclear(self, thread: dict, reason: str):
        title = escape(json.loads(thread["brief"])["title"])
        text = (
            f":warning: {reason[:1].upper()}{reason[1:]}, so I don't know whether *{title}* is in Jira.\n"
            f"Wait a minute, then look for the label `{self._label(thread)}` in Jira. New tickets can take a moment to "
            "appear in search. Then press *Retry*: it uses the ticket if it finds one, and creates it if not."
        )
        self._post(thread["thread_ts"], text, self._create_button(thread, "Retry"))

    @staticmethod
    def _label(thread: dict) -> str:
        """Marks the ticket as this thread's, so a retry can find it."""
        return f"idea-{thread['thread_ts']}"

    def _claim_create(self, thread_ts: str, brief_version: int) -> tuple[dict | None, str]:
        """Reserve the thread for one click. Returns it as it was before, or None and the reason."""
        with self._lock:  # also stops a turn from starting
            thread = self.thread(thread_ts)
            if not thread:
                return None, "I no longer have this idea. Start a new thread."
            if thread["state"] == "created":
                return None, f"This idea is already in Jira as {self._issue_link(thread)}."
            if thread["state"] == "creating":
                return None, "The ticket is already being created."
            if thread_ts in self._active:
                return None, "I'm still answering a newer reply, which may change the brief. Try again after that."
            if thread["brief_version"] != brief_version:
                return None, "This brief is out of date, so nothing was created. Use the newest one in the thread."
            self._update_thread(thread_ts, state="creating")
            return thread, ""

    def on_create(self, body: dict):
        """The worker has already checked that an approver clicked."""
        data = json.loads(body["actions"][0]["value"])
        thread_ts = data["thread_ts"]
        thread, refusal = self._claim_create(thread_ts, data["brief_version"])
        if not thread:
            self.app.client.chat_postEphemeral(
                channel=self.channel_id,
                user=body["user"]["id"],
                thread_ts=thread_ts,
                text=f":information_source: {refusal}",
            )
            return

        try:
            brief = json.loads(thread["brief"])
            url = self.app.client.chat_getPermalink(channel=self.channel_id, message_ts=thread_ts)["permalink"]
            issue_key, notes = self.create_feature(
                thread["project_key"], brief, build_brief_adf(brief, url), self._label(thread)
            )
        except CreateUnclear as exc:
            log.exception("Idea thread %s may or may not be in Jira", thread_ts)
            self._update_thread(thread_ts, state="unclear")
            self._post_unclear(thread, str(exc))
            return
        except Exception as exc:
            log.exception("Could not create the ticket for idea thread %s", thread_ts)
            # Nothing new was created, but an earlier attempt may still be unclear
            self._update_thread(thread_ts, state=thread["state"])
            reason = escape(str(exc)) if isinstance(exc, CreateError) else "something went wrong; the worker log has details"
            self._post(thread_ts, f":x: I couldn't create the ticket: {reason}", self._create_button(thread, "Retry"))
            return

        self._update_thread(thread_ts, state="created", issue_key=issue_key)
        link = self._issue_link(self.thread(thread_ts))
        log.info("Idea thread %s is now %s", thread_ts, issue_key)
        self._replace_button(body, f":white_check_mark: In Jira as {link}")
        text = f":white_check_mark: {link} is in Jira. Move it to `Spec` when you want the factory to start."
        if notes:
            text += "\n\n:warning: Please check:\n" + "\n".join(f"• {escape(note)}" for note in notes)
        self._post(thread_ts, text)

    def _replace_button(self, body: dict, note: str):
        """Swap the clicked button for a note. The ticket exists by now, so a failure here is not a problem."""
        try:
            message = body["message"]
            blocks = [b for b in message["blocks"] if b["type"] != "actions"] + sections(note)
            self.app.client.chat_update(channel=self.channel_id, ts=message["ts"], text=note, blocks=blocks)
        except Exception as exc:
            log.warning("Could not replace the button: %s", exc)

    # --- Projects and checkouts ---
    def _find_project(self, messages: list[dict]) -> str | None:
        """The project named in the newest message that names exactly one."""
        if len(self.project_repos) == 1:
            return next(iter(self.project_repos))
        for message in reversed(messages):
            for named in (self._named_by_key(message["text"]), self._named_by_repo(message["text"])):
                if len(named) == 1:
                    return named[0]
        return None

    def _named_by_key(self, text: str) -> list[str]:
        # Match capitals only, because keys can be ordinary words. A one-word reply is clear enough.
        if len(text.split()) == 1:
            text = text.upper()
        return [key for key in self.project_repos if re.search(rf"\b{re.escape(key)}\b", text)]

    def _named_by_repo(self, text: str) -> list[str]:
        """Match repo names, however they are written: `briefly-ai`, `Briefly AI` or `briefly_ai`."""

        def words(value: str) -> str:
            return " ".join(re.findall(r"[a-z0-9]+", value.lower()))

        said = words(text)
        names = {key: words(repo.name) for key, repo in self.project_repos.items()}
        found = {key: name for key, name in names.items() if f" {name} " in f" {said} "}
        # "briefly ai" also contains "briefly", so keep only the most specific names
        found = {k: n for k, n in found.items() if not any(n != other and n in other for other in found.values())}
        if not found and len(text.split()) == 1 and len(said) >= 3:
            # A short answer such as "briefly" is enough if only one name contains it
            found = {key: name for key, name in names.items() if said in name}
        return list(found)

    def _project_name(self, key: str) -> str:
        """The repo name, which people know better than the Jira key."""
        name = self.project_repos[key].name
        shared = [repo.name for repo in self.project_repos.values()].count(name) > 1
        return f"{name} ({key})" if shared else name

    def ensure_checkout(self, repo_path: Path, refresh: bool) -> Path:
        """A checkout of origin/main for reading. Unlike a stage's worktree, it gets no .env files."""
        path = self.checkouts_dir / f"ideas-{repo_path.name}"
        with self.repo_lock(repo_path):
            if path.exists() and not refresh:
                return path

            def git(*args: str, cwd: Path = repo_path):
                subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=GIT_TIMEOUT)

            git("fetch", "origin")
            if path.exists():
                git("checkout", "--quiet", "--detach", "origin/main", cwd=path)
            else:
                # --force also replaces the record of a folder that was deleted by hand
                git("worktree", "add", "--force", "--detach", str(path), "origin/main")
        return path

    def _run_turn(self, thread_ts: str, project_key: str, session_id: str | None, messages: list[dict]) -> dict:
        # Sessions belong to a folder, so every turn must run in the same one
        cwd = self.ensure_checkout(self.project_repos[project_key], refresh=session_id is None)
        if session_id:
            session = ["--resume", session_id]
            # The fixed first line stops a message such as "/clear" from running as a command
            replies = "\n\n".join(f"From {m['user_id']}:\n{m['text']}" for m in messages)
            prompt = f"Replies from the Slack thread:\n\n{replies}"
        else:
            session_id = str(uuid.uuid4())
            session = ["--session-id", session_id]
            prompt = "/factory-ideate " + "\n\n".join(m["text"] for m in messages)

        cmd = [
            "claude", "-p", prompt, *session,
            "--model", self.model,
            "--tools", TOOLS,
            "--allowedTools", ALLOWED_TOOLS,
            "--disallowedTools", ",".join(self.denied_tools),
            "--strict-mcp-config",
            "--json-schema", json.dumps(self.schema),
            "--max-turns", str(MAX_TURNS),
            "--output-format", "json",
        ]  # fmt: skip
        log.info("Idea thread %s: running a turn on %s with %s", thread_ts, project_key, self.model)
        try:
            rc, out, err = self.run_cli(cmd, cwd, TURN_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise TurnError(f"it took longer than {TURN_TIMEOUT // 60} minutes. Reply to try again.") from None

        turn = self._parse_turn(rc, out, err)
        self._update_thread(thread_ts, session_id=session_id)
        return turn

    @staticmethod
    def _parse_turn(rc: int, out: str, err: str) -> dict:
        if "No conversation found" in err:
            raise TurnError("this conversation has expired. Mention me in a new message to start again.")
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            data = None
        turn = data.get("structured_output") if isinstance(data, dict) else None
        if rc != 0 or not turn or data.get("is_error"):
            log.error("Claude exited with code %s: %s", rc, (err.strip() or out)[:2000])
            raise TurnError("Claude reported an error; the worker log has details. Reply to try again.")
        log.info("Idea session %s: $%.2f so far at list price", data.get("session_id"), data.get("total_cost_usd") or 0)
        return turn
