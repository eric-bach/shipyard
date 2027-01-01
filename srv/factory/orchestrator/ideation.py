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


class TurnError(Exception):
    """A turn failed. The message is shown in the thread."""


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
                state TEXT NOT NULL DEFAULT 'open', -- open | needs_project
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
        if text and self._save_message(event, thread_ts, text):
            self.start(thread_ts)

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

    def _post(self, thread_ts: str, text: str):
        self.app.client.chat_postMessage(
            channel=self.channel_id,
            thread_ts=thread_ts,
            text=text[:SECTION_LIMIT],  # used for notifications
            blocks=sections(text),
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
    def start(self, thread_ts: str):
        """Answer the thread's waiting messages in the background, unless that is already happening."""
        with self._lock:
            if thread_ts in self._active:
                return  # the current runner picks up new messages before it stops
            self._active.add(thread_ts)
        threading.Thread(target=self._run_thread, args=(thread_ts,), daemon=True).start()

    def recover(self):
        """At startup, answer anything a restart cut off."""
        rows, _ = self._query(
            """
            SELECT DISTINCT thread_ts FROM idea_messages JOIN idea_threads USING (thread_ts)
            WHERE done = 0 AND state != 'needs_project'
            """
        )
        for row in rows:
            self.start(row["thread_ts"])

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
                self._post(thread_ts, brief_text(turn["brief"]))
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
