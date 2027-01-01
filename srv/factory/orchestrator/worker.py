import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests
import yaml
from dotenv import load_dotenv
from requests.auth import HTTPBasicAuth
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from ideation import CreateError, CreateUnclear, Ideation

load_dotenv("/srv/factory/orchestrator/.env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("factory-worker")

# --- Config ---
def jira_api_url(site_url: str, cloud_id: str | None) -> str:
    """Service account tokens only work through Atlassian's API gateway."""
    return f"https://api.atlassian.com/ex/jira/{cloud_id}" if cloud_id else site_url


# These use the same names as mcp-atlassian, which has its own copy of them.
JIRA_URL = os.environ["JIRA_URL"].rstrip("/")  # links for people
JIRA_API_URL = jira_api_url(JIRA_URL, os.environ.get("JIRA_CLOUD_ID"))
JIRA_AUTH = HTTPBasicAuth(os.environ["JIRA_USERNAME"], os.environ["JIRA_API_TOKEN"])
JIRA_PROJECT_REPO_MAP: dict[str, str] = json.loads(os.environ["JIRA_PROJECT_REPO_MAP"])
JIRA_IDEA_ISSUE_TYPE = os.environ.get("JIRA_IDEA_ISSUE_TYPE") or "Feature"
IDEA_STATUS = "Backlog"  # has no stage file, so the factory waits until someone moves the ticket

SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]
SLACK_CHANNEL_ID = os.environ["SLACK_CHANNEL_ID"]


def parse_approver_ids(value: str | None) -> set[str]:
    ids = {name.strip() for name in (value or "").split(",")} - {""}
    if not ids:
        raise SystemExit("Set SLACK_APPROVER_IDS to the Slack member IDs that may approve, reject and retry")
    return ids


SLACK_APPROVER_IDS = parse_approver_ids(os.environ.get("SLACK_APPROVER_IDS"))

SUPPORTED_HARNESSES = ("claude", "agy")
DEFAULT_TIMEOUT = "10m"
# How often a phase goes back to Build on its own before a human is asked
MAX_REVIEW_FIXES = 2
DEFAULT_TOOLS = "Bash,Read,Write,Edit,WebSearch,WebFetch,mcp__mcp-atlassian__*"

REPOS_DIR = Path(os.environ["FACTORY_REPOS_DIR"])
WORKTREES_DIR = Path(os.environ["FACTORY_WORKTREES_DIR"])
DB_PATH = os.environ["FACTORY_DB_PATH"]
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "30"))

app = App(token=SLACK_BOT_TOKEN)
db_lock = threading.Lock()
_repo_locks: dict[str, threading.Lock] = {}
ideation: Ideation | None = None  # set at startup if the ideas channel is configured


# --- SQLite State ---
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                issue_key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                state TEXT NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS phase_runs (
                issue_key TEXT NOT NULL,
                phase_id INTEGER NOT NULL,
                subtask_key TEXT,
                title TEXT NOT NULL,
                branch TEXT NOT NULL,
                base_branch TEXT NOT NULL,
                pr_number INTEGER,
                state TEXT NOT NULL, -- pending | running | awaiting_review | approved | merged | failed
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (issue_key, phase_id)
                );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stage_comments (
                issue_key TEXT NOT NULL,
                stage_key TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (issue_key, stage_key)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY,
                issue_key TEXT NOT NULL,
                status TEXT NOT NULL, -- board status of the stage that must act on it
                phase_id INTEGER, -- NULL for stages without phases
                source TEXT NOT NULL, -- board status of the stage that was rejected
                attempt INTEGER NOT NULL, -- the attempt this feedback is for; the first run is 1
                text TEXT NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def is_already_handled(issue_key: str, status: str) -> bool:
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT status, state FROM runs WHERE issue_key = ?", (issue_key,)
        ).fetchone()
        return row is not None and row[0] == status and row[1] in ("running", "done", "failed", "merging")


def claim_run(issue_key: str, status: str) -> bool:
    """Mark this stage as running. Only one caller can win, until the run is released."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO runs (issue_key, status, state, updated_at)
            VALUES (?, ?, 'running', CURRENT_TIMESTAMP)
            ON CONFLICT(issue_key) DO UPDATE SET
                status = excluded.status,
                state = excluded.state,
                updated_at = CURRENT_TIMESTAMP
            WHERE runs.status != excluded.status
            """,
            (issue_key, status),
        )
        return cur.rowcount == 1


def move_run(issue_key: str, status: str, from_state: str, to_state: str) -> bool:
    """Change the run's state only if it is still in from_state."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE runs SET state = ?, updated_at = CURRENT_TIMESTAMP
            WHERE issue_key = ? AND status = ? AND state = ?
            """,
            (to_state, issue_key, status, from_state),
        )
        return cur.rowcount == 1


def release_run(issue_key: str, status: str, from_state: str) -> bool:
    """Forget the run so the poller starts it again, only if it is still in from_state."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "DELETE FROM runs WHERE issue_key = ? AND status = ? AND state = ?",
            (issue_key, status, from_state),
        )
        return cur.rowcount == 1


def get_run(issue_key: str) -> tuple[str, str] | None:
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        return conn.execute("SELECT status, state FROM runs WHERE issue_key = ?", (issue_key,)).fetchone()


def set_run_state(issue_key: str, status: str, state: str):
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO runs (issue_key, status, state, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(issue_key) DO UPDATE SET
                status = excluded.status,
                state = excluded.state,
                updated_at = CURRENT_TIMESTAMP
            """,
            (issue_key, status, state),
        )


def get_phases(issue_key: str) -> list[dict]:
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM phase_runs WHERE issue_key = ? ORDER BY phase_id ASC",
            (issue_key,),
        ).fetchall()
        return [dict(r) for r in rows]


def insert_phase(issue_key: str, phase_id: int, subtask_key: str, title: str, branch: str, base_branch: str):
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO phase_runs
                (issue_key, phase_id, subtask_key, title, branch, base_branch, state)
            VALUES (?, ?, ?, ?, ?, ?, 'pending')
            """,
            (issue_key, phase_id, subtask_key, title, branch, base_branch),
        )


def update_phase(issue_key: str, phase_id: int, state: str, pr_number: int | None = None):
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        if pr_number is not None:
            conn.execute(
                """
                UPDATE phase_runs
                SET state = ?, pr_number = ?, updated_at = CURRENT_TIMESTAMP
                WHERE issue_key = ? AND phase_id = ?
                """,
                (state, pr_number, issue_key, phase_id),
            )
        else:
            conn.execute(
                """
                UPDATE phase_runs
                SET state = ?, updated_at = CURRENT_TIMESTAMP
                WHERE issue_key = ? AND phase_id = ?
                """,
                (state, issue_key, phase_id),
            )


def claim_phase(issue_key: str, phase_id: int, from_state: str, to_state: str) -> bool:
    """Change the phase's state only if it is still in from_state."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE phase_runs SET state = ?, updated_at = CURRENT_TIMESTAMP
            WHERE issue_key = ? AND phase_id = ? AND state = ?
            """,
            (to_state, issue_key, phase_id, from_state),
        )
        return cur.rowcount == 1


def first_unfinished_phase(phases: list[dict]) -> dict | None:
    return next((p for p in phases if p["state"] not in ("approved", "merged")), None)


def next_runnable_phase(phases: list[dict]) -> dict | None:
    """The first unfinished phase, if it is ready to start. Later phases never jump ahead of it."""
    phase = first_unfinished_phase(phases)
    return phase if phase and phase["state"] == "pending" else None


def save_feedback(issue_key: str, status: str, phase_id: int | None, source: str, text: str):
    """Store rejection feedback for the stage or phase that will re-run."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        # `IS` also matches NULL phase IDs
        last = conn.execute(
            """
            SELECT attempt, source, text, resolved FROM feedback
            WHERE issue_key = ? AND status = ? AND phase_id IS ? ORDER BY id DESC LIMIT 1
            """,
            (issue_key, status, phase_id),
        ).fetchone()
        if last and last[1:] == (source, text, 0):
            return  # the same form was submitted again
        conn.execute(
            "INSERT INTO feedback (issue_key, status, phase_id, source, attempt, text) VALUES (?, ?, ?, ?, ?, ?)",
            (issue_key, status, phase_id, source, last[0] + 1 if last else 2, text),
        )


def resolve_feedback(issue_key: str, status: str, phase_id: int | None, source: str | None = None):
    """Mark feedback as handled: all of it, or only what came from one source."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE feedback SET resolved = 1
            WHERE issue_key = ? AND status = ? AND phase_id IS ? AND (? IS NULL OR source = ?)
            """,
            (issue_key, status, phase_id, source, source),
        )


def with_feedback(first_line: str, issue_key: str, status: str, phase_id: int | None) -> str:
    """Build the skill input: the first line, then any feedback not yet approved."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT attempt, source, text FROM feedback
            WHERE issue_key = ? AND status = ? AND phase_id IS ? AND resolved = 0 ORDER BY id
            """,
            (issue_key, status, phase_id),
        ).fetchall()
    if not rows:
        return first_line
    parts = [first_line, "## Reviewer Feedback", "If points conflict, follow the latest attempt."]
    parts += [f"### For attempt {attempt}\nSource: {source}\n\n{text}" for attempt, source, text in rows]
    return "\n\n".join(parts)


# --- Jira Helpers ---
def fetch_ready_issues():
    projects = ", ".join(JIRA_PROJECT_REPO_MAP.keys())
    jql = f"project IN ({projects}) AND issuetype NOT IN subTaskIssueTypes() AND statusCategory != Done"

    resp = requests.get(
        f"{JIRA_API_URL}/rest/api/3/search/jql",
        auth=JIRA_AUTH,
        headers={"Accept": "application/json"},
        params={"jql": jql, "fields": "summary,status,labels"},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("issues", [])


def transition_issue(issue_key: str, target_status: str) -> bool:
    url = f"{JIRA_API_URL}/rest/api/3/issue/{issue_key}/transitions"
    resp = requests.get(url, auth=JIRA_AUTH, timeout=15)
    resp.raise_for_status()

    transitions = resp.json().get("transitions", [])
    for t in transitions:
        if t["to"]["name"].lower() == target_status.lower():
            post = requests.post(
                url,
                auth=JIRA_AUTH,
                json={"transition": {"id": t["id"]}},
                timeout=15,
            )
            post.raise_for_status()
            log.info("Transitioned %s -> %s", issue_key, target_status)
            return True

    # Jira does not offer the status an issue is already in
    issue = requests.get(
        f"{JIRA_API_URL}/rest/api/3/issue/{issue_key}",
        auth=JIRA_AUTH,
        params={"fields": "status"},
        timeout=15,
    )
    issue.raise_for_status()
    current = issue.json()["fields"]["status"]["name"]
    if current.lower() == target_status.lower():
        return True

    offered = ", ".join(t["to"]["name"] for t in transitions) or "none"
    log.warning("Cannot move %s from %s to %s. Jira offers: %s", issue_key, current, target_status, offered)
    return False


def move_subtask(subtask_key: str | None, target_status: str | None):
    """Show a phase's progress in Jira. A failure here never stops the phase."""
    if not subtask_key or not target_status:
        return
    try:
        transition_issue(subtask_key, target_status)
    except Exception:
        log.exception("Could not move sub-task %s to %s", subtask_key, target_status)


def build_phase_adf(phase: dict) -> dict:
    content = [
        {"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": "User Story"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": phase.get("user_story", "")}]},
    ]

    ac_items = phase.get("acceptance_criteria", [])
    if ac_items:
        content.append(
            {"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": "Acceptance Criteria"}]}
        )
        content.append(
            {
                "type": "bulletList",
                "content": [
                    {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": ac}]}]}
                    for ac in ac_items
                ],
            }
        )

    tasks = phase.get("tasks", [])
    if tasks:
        content.append(
            {"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": "Tasks"}]}
        )
        content.append(
            {
                "type": "orderedList",
                "content": [
                    {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": t}]}]}
                    for t in tasks
                ],
            }
        )

    return {"type": "doc", "version": 1, "content": content}


def create_subtask(parent_key: str, project_key: str, summary: str, description: str | dict) -> str:
    url = f"{JIRA_API_URL}/rest/api/3/issue"
    adf_doc = (
        description
        if isinstance(description, dict)
        else {
            "type": "doc",
            "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": description}]}],
        }
    )
    payload = {
        "fields": {
            "project": {"key": project_key},
            "parent": {"key": parent_key},
            "issuetype": {"name": "Phase"},
            "summary": summary,
            "description": adf_doc,
        }
    }
    resp = requests.post(url, auth=JIRA_AUTH, json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()["key"]


def jira_error(resp: requests.Response) -> str:
    """Jira's own explanation, such as a required field that is missing."""
    try:
        data = resp.json()
        reasons = [*data.get("errorMessages", []), *(f"{k}: {v}" for k, v in data.get("errors", {}).items())]
    except (ValueError, AttributeError):
        reasons = []
    return f"Jira answered {resp.status_code}. {' '.join(reasons)}".strip()[:500]


def feature_fields(project_key: str) -> tuple[str, dict[str, dict]]:
    """The ID of the idea issue type, and the fields Jira accepts when creating one."""

    def read(path: str) -> dict:
        url = f"{JIRA_API_URL}/rest/api/3/issue/createmeta/{project_key}/issuetypes{path}"
        resp = requests.get(url, auth=JIRA_AUTH, params={"maxResults": 200}, timeout=15)
        if not resp.ok:
            raise CreateError(jira_error(resp))
        return resp.json()

    types = {t["name"].lower(): t["id"] for t in read("")["issueTypes"]}
    type_id = types.get(JIRA_IDEA_ISSUE_TYPE.lower())
    if not type_id:
        raise CreateError(
            f"{project_key} has no issue type {JIRA_IDEA_ISSUE_TYPE} that I can create. "
            f"It has: {', '.join(types) or 'none'}. Set JIRA_IDEA_ISSUE_TYPE to one of them."
        )
    return type_id, {f["fieldId"]: f for f in read(f"/{type_id}")["fields"]}


def find_by_label(project_key: str, label: str) -> dict | None:
    resp = requests.get(
        f"{JIRA_API_URL}/rest/api/3/search/jql",
        auth=JIRA_AUTH,
        params={"jql": f'project = "{project_key}" AND labels = "{label}"', "fields": "status", "maxResults": 1},
        timeout=20,
    )
    resp.raise_for_status()
    return next(iter(resp.json().get("issues", [])), None)


def create_feature(project_key: str, brief: dict, description: dict, label: str) -> tuple[str, list[str]]:
    """Create the ticket for an idea, or finish the one that already has its label.

    Returns the issue key, and notes on anything Jira did not accept.
    """
    notes = []
    existing = find_by_label(project_key, label)
    if existing:
        issue_key, status = existing["key"], existing["fields"]["status"]["name"]
        notes.append(f"{issue_key} was already there from an earlier attempt, so I used it.")
        # Someone may have moved it on purpose, so leave it where it is
        if status.lower() != IDEA_STATUS.lower():
            notes.append(f"It is in {status}, not {IDEA_STATUS}.")
    else:
        issue_key = post_feature(project_key, brief, description, label, notes)
        try:
            moved = transition_issue(issue_key, IDEA_STATUS)
        except Exception:
            log.exception("Could not move %s to %s", issue_key, IDEA_STATUS)
            moved = False
        if not moved:
            notes.append(f"I could not move it to {IDEA_STATUS}. Check its status, because a stage may start on it.")

    for blocker in brief["blocked_by"]:
        try:
            link_blocker(issue_key, blocker["key"])
        except Exception:
            log.exception("Could not link %s to %s", issue_key, blocker["key"])
            notes.append(f"I could not add the link 'is blocked by {blocker['key']}'.")
    return issue_key, notes


def post_feature(project_key: str, brief: dict, description: dict, label: str, notes: list[str]) -> str:
    type_id, accepted = feature_fields(project_key)
    if "labels" not in accepted:
        # Without the label, a retry could not find this ticket and would create another
        raise CreateError(f"add the Labels field to the {JIRA_IDEA_ISSUE_TYPE} create screen in {project_key} first.")

    fields = {
        "project": {"key": project_key},
        "issuetype": {"id": type_id},
        "summary": " ".join(brief["title"].split()),
        "description": description,
        "labels": [label, *brief["labels"]],
    }
    for name, field_id, value in (
        ("Priority", "priority", brief["priority"]),
        ("Component", "components", brief["component"]),
    ):
        if not value:
            continue
        options = accepted.get(field_id, {}).get("allowedValues", [])
        match = next((o for o in options if o["name"].lower() == value.strip().lower()), None)
        if match:
            fields[field_id] = [{"id": match["id"]}] if field_id == "components" else {"id": match["id"]}
        else:
            notes.append(f"{name} '{value}' was left out, because {project_key} does not offer it.")

    try:
        resp = requests.post(f"{JIRA_API_URL}/rest/api/3/issue", auth=JIRA_AUTH, json={"fields": fields}, timeout=30)
        if 400 <= resp.status_code < 500:
            raise CreateError(jira_error(resp))
        resp.raise_for_status()
        issue_key = resp.json()["key"]
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise CreateUnclear("Jira did not confirm the ticket") from exc
    log.info("Created %s for %s", issue_key, label)
    return issue_key


def link_blocker(issue_key: str, blocker_key: str):
    """Jira reads this as: the inward issue blocks the outward one. Repeating it adds nothing."""
    resp = requests.post(
        f"{JIRA_API_URL}/rest/api/3/issueLink",
        auth=JIRA_AUTH,
        json={"type": {"name": "Blocks"}, "inwardIssue": {"key": blocker_key}, "outwardIssue": {"key": issue_key}},
        timeout=15,
    )
    resp.raise_for_status()


def add_label(issue_key: str, label: str):
    url = f"{JIRA_API_URL}/rest/api/3/issue/{issue_key}"
    resp = requests.put(
        url,
        auth=JIRA_AUTH,
        json={"update": {"labels": [{"add": label}]}},
        timeout=15,
    )
    resp.raise_for_status()
    log.info("Added label '%s' to %s", label, issue_key)


def remove_label(issue_key: str, label: str):
    url = f"{JIRA_API_URL}/rest/api/3/issue/{issue_key}"
    resp = requests.put(
        url,
        auth=JIRA_AUTH,
        json={"update": {"labels": [{"remove": label}]}},
        timeout=15,
    )
    resp.raise_for_status()


def add_comment(issue_key: str, text: str):
    url = f"{JIRA_API_URL}/rest/api/3/issue/{issue_key}/comment"
    payload = {
        "body": {
            "type": "doc",
            "version": 1,
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": text}]}
            ],
        }
    }
    resp = requests.post(url, auth=JIRA_AUTH, json=payload, timeout=15)
    resp.raise_for_status()


# --- Repo, Stage Config & Worktree Helpers ---
ENV_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", ".next"}
ENV_SKIP_SUFFIXES = (".example", ".sample", ".template")


GIT_FETCH_TIMEOUT = 300


def repo_lock(repo_path: Path) -> threading.Lock:
    """Worktrees share one .git directory, so git commands on the same repo take turns."""
    return _repo_locks.setdefault(str(repo_path), threading.Lock())


def sync_base_repo(repo_path: Path):
    with repo_lock(repo_path):
        subprocess.run(["git", "fetch", "origin"], cwd=repo_path, check=True, timeout=GIT_FETCH_TIMEOUT)
        subprocess.run(["git", "merge", "--quiet", "--ff-only", "origin/main"], cwd=repo_path, check=True)


def load_stage_config(repo_path: Path, board_status: str) -> dict | None:
    stages_dir = repo_path / ".factory" / "stages"
    if not stages_dir.exists():
        return None

    for md_file in stages_dir.glob("*.md"):
        text = md_file.read_text(encoding="utf-8")
        if not text.startswith("---"):
            continue
        parts = text.split("---", 2)
        if len(parts) < 3:
            continue
        meta = yaml.safe_load(parts[1]) or {}
        if meta.get("board_status") == board_status:
            return meta
    return None


def ensure_worktree(repo_path: Path, issue_key: str) -> Path:
    wt_path = WORKTREES_DIR / issue_key
    branch = f"factory/{issue_key.lower()}"

    # Always refresh origin/main so Build and Review see the latest main
    subprocess.run(["git", "fetch", "origin"], cwd=repo_path, check=True, timeout=GIT_FETCH_TIMEOUT)

    if wt_path.exists():
        sync_env_files(repo_path, wt_path)
        return wt_path

    # Reuse existing branch if present, otherwise branch off origin/main
    branch_exists = (
        subprocess.run(
            ["git", "show-ref", "--verify", f"refs/heads/{branch}"],
            cwd=repo_path,
            capture_output=True,
        ).returncode
        == 0
    )
    if branch_exists:
        cmd = ["git", "worktree", "add", str(wt_path), branch]
    else:
        cmd = ["git", "worktree", "add", "-b", branch, str(wt_path), "origin/main"]

    subprocess.run(cmd, cwd=repo_path, check=True)
    sync_env_files(repo_path, wt_path)
    return wt_path


def sync_env_files(repo_path: Path, wt_path: Path):
    for env_file in repo_path.rglob(".env*"):
        if not env_file.is_file():
            continue
        if any(part in ENV_SKIP_DIRS for part in env_file.parts):
            continue
        if env_file.name.endswith(ENV_SKIP_SUFFIXES):
            continue

        rel = env_file.relative_to(repo_path)
        target = wt_path / rel
        if not target.exists() and not target.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(env_file)


def checkout_phase_branch(wt_path: Path, feature_key: str, phase_id: int, branch: str, base_branch: str):
    feature_branch = f"factory/{feature_key.lower()}"
    subprocess.run(["git", "fetch", "origin"], cwd=wt_path, check=True, timeout=GIT_FETCH_TIMEOUT)

    exists = subprocess.run(
        ["git", "show-ref", "--verify", f"refs/heads/{branch}"],
        cwd=wt_path,
        capture_output=True,
    ).returncode == 0

    if exists:
        subprocess.run(["git", "checkout", branch], cwd=wt_path, check=True)
        remote_exists = subprocess.run(
            ["git", "show-ref", "--verify", f"refs/remotes/origin/{branch}"],
            cwd=wt_path,
            capture_output=True,
        ).returncode == 0
        if remote_exists:
            subprocess.run(["git", "merge", "--ff-only", f"origin/{branch}"], cwd=wt_path, check=True)
        return

    # Before cutting Phase 1, rebase the feature branch (spec/plan docs only) onto latest origin/main
    if phase_id == 1:
        subprocess.run(["git", "checkout", feature_branch], cwd=wt_path, check=True)
        rebase = subprocess.run(["git", "rebase", "origin/main"], cwd=wt_path, capture_output=True, text=True)
        if rebase.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=wt_path, check=False)
            raise RuntimeError(f"Failed to rebase {feature_branch} onto origin/main:\n{rebase.stderr}")
        start_point = feature_branch
    else:
        # Prefer origin/<base_branch> so manual commits pushed to the previous phase PR are included
        remote_base = subprocess.run(
            ["git", "show-ref", "--verify", f"refs/remotes/origin/{base_branch}"],
            cwd=wt_path,
            capture_output=True,
        ).returncode == 0
        start_point = f"origin/{base_branch}" if remote_base else base_branch

    subprocess.run(["git", "checkout", "-b", branch, start_point], cwd=wt_path, check=True)


def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-")


def resolve_feature_dir(wt_path: Path, issue_key: str, summary: str = "") -> Path:
    features_root = wt_path / "docs" / "features"
    if features_root.exists():
        matches = sorted(features_root.glob(f"{issue_key}-*"))
        if matches:
            return matches[0]
        exact = features_root / issue_key
        if exact.exists():
            return exact

    slug = slugify(summary) if summary else ""
    folder_name = f"{issue_key}-{slug}" if slug else issue_key
    feature_dir = features_root / folder_name
    feature_dir.mkdir(parents=True, exist_ok=True)
    return feature_dir


def require_committed(wt_path: Path, path: Path):
    """Raise ValueError unless the file exists and its current content is committed."""
    rel = path.relative_to(wt_path).as_posix()
    if not path.is_file():
        raise ValueError(f"`{rel}` was not created")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args, "--", rel], cwd=wt_path, check=True, capture_output=True, text=True
        ).stdout

    if not git("ls-tree", "HEAD") or git("status", "--porcelain"):
        raise ValueError(f"`{rel}` is not committed")


def load_stack(stack_file: Path, issue_key: str) -> list[dict]:
    """Return the phases in stack.json, or raise ValueError if they break the Plan contract."""
    if not stack_file.is_file():
        raise ValueError(f"`{stack_file.name}` is missing. Re-run the Plan stage")
    try:
        stack = json.loads(stack_file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"`{stack_file.name}` is not valid JSON: {exc}") from exc

    phases = stack.get("phases") if isinstance(stack, dict) else None
    if not isinstance(phases, list) or not phases:
        raise ValueError(f"`{stack_file.name}` has no phases")

    def is_text(value) -> bool:
        return isinstance(value, str) and bool(value.strip())

    base = "main"
    for number, phase in enumerate(phases, start=1):
        where = f"`{stack_file.name}` phase {number}"
        if not isinstance(phase, dict):
            raise ValueError(f"{where} is not an object")
        branch = f"factory/{issue_key.lower()}-p{number}"
        for key, expected in (("id", number), ("branch", branch), ("base", base)):
            if phase.get(key) != expected:
                raise ValueError(f"{where}: `{key}` must be {expected!r}, not {phase.get(key)!r}")
        for key in ("title", "user_story"):
            if not is_text(phase.get(key)):
                raise ValueError(f"{where}: `{key}` is empty")
        for key in ("acceptance_criteria", "tasks"):
            items = phase.get(key)
            if not isinstance(items, list) or not items or not all(is_text(i) for i in items):
                raise ValueError(f"{where}: `{key}` must be a list of non-empty text")
        base = branch
    return phases


def check_artifacts(skill: str, wt_path: Path, issue_key: str):
    """Raise ValueError if a finished Spec or Plan stage did not leave the files it must."""
    feature_dir = resolve_feature_dir(wt_path, issue_key)
    if skill == "factory-spec":
        require_committed(wt_path, feature_dir / "spec.md")
    elif skill == "factory-plan":
        require_committed(wt_path, feature_dir / "plan.md")
        require_committed(wt_path, feature_dir / "stack.json")
        load_stack(feature_dir / "stack.json", issue_key)


def seed_phases_from_stack(issue_key: str, project_key: str, wt_path: Path) -> list[dict]:
    # Skip phases already created, so a retry can finish a list that Jira interrupted
    existing = {p["phase_id"] for p in get_phases(issue_key)}
    stack_file = resolve_feature_dir(wt_path, issue_key) / "stack.json"
    for p in load_stack(stack_file, issue_key):
        if p["id"] in existing:
            continue
        subtask_key = create_subtask(
            parent_key=issue_key,
            project_key=project_key,
            summary=f"Phase {p['id']}: {p['title']}",
            description=build_phase_adf(p),
        )
        insert_phase(
            issue_key=issue_key,
            phase_id=p["id"],
            subtask_key=subtask_key,
            title=p["title"],
            branch=p["branch"],
            base_branch=p["base"],
        )

    return get_phases(issue_key)


# --- CLI Execution ---
def parse_timeout_seconds(val: str, default: int = 900) -> int:
    m = re.fullmatch(r"(\d+)\s*([smh])", str(val).strip().lower())
    if not m:
        return default
    amount, unit = int(m.group(1)), m.group(2)
    return amount * {"s": 1, "m": 60, "h": 3600}[unit]


@dataclass
class StageResult:
    ok: bool
    text: str
    reason: str = ""
    # True when the CLI itself failed, rather than the agent reporting a problem
    harness_error: bool = False


# The only variables agents receive, so the worker's own secrets stay with the worker.
# Add names for a particular server with AGENT_ENV_ALLOW rather than here.
AGENT_ENV = {
    # System
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
    # Config folders, and the keyring where CLIs may keep their sign-in
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    # Network
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    # Sign-in for claude, gh and git push
    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR",
    "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "SSH_AUTH_SOCK",
}


def agent_env() -> dict[str, str]:
    extra = {name.strip() for name in os.environ.get("AGENT_ENV_ALLOW", "").split(",")}
    return {name: value for name, value in os.environ.items() if name in AGENT_ENV | extra}


def run_cli(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
    """Run a CLI in its own process group, so a timeout also kills anything it started."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=agent_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.wait()
        raise
    return proc.returncode, out, err


def tool_list(value: str | list[str]) -> str:
    return value if isinstance(value, str) else ",".join(value)


def run_harness(harness: str, skill: str, issue_key: str, stage: dict, cwd: Path) -> StageResult:
    prompt = f"{skill} {issue_key}"
    model = stage.get("model")
    # `print_timeout` is the older name for `timeout`
    timeout = str(stage.get("timeout") or stage.get("print_timeout") or DEFAULT_TIMEOUT)

    if harness == "claude":
        cmd = [
            "claude",
            "-p",
            prompt,
            "--allowedTools",
            tool_list(stage.get("allowed_tools") or DEFAULT_TOOLS),
            "--max-turns",
            str(stage.get("max_turns", 15)),
            "--output-format",
            "json",
        ]
        # allowed_tools only skips the permission prompt; this removes tools altogether
        if stage.get("disallowed_tools"):
            cmd.extend(["--disallowedTools", tool_list(stage["disallowed_tools"])])
        if stage.get("max_budget_usd"):
            cmd.extend(["--max-budget-usd", str(stage["max_budget_usd"])])
    elif harness == "agy":
        if stage.get("allowed_tools") or stage.get("disallowed_tools"):
            log.warning("agy cannot limit tools, so this stage's tool settings are ignored")
        cmd = [
            "agy",
            "-p",
            prompt,
            "--dangerously-skip-permissions",
            "--print-timeout",
            timeout,
            "--output-format",
            "json",
        ]
    else:
        raise ValueError(f"Unsupported harness: {harness}")

    if model:
        cmd.extend(["--model", model])

    log.info("Running [%s | model=%s] in %s: %s", harness, model or "default", cwd, prompt.splitlines()[0])
    proc_timeout = parse_timeout_seconds(timeout, default=600) + 60
    try:
        rc, out, err = run_cli(cmd, cwd, proc_timeout)
    except subprocess.TimeoutExpired:
        log.error("%s timed out after %ss: %s", harness, proc_timeout, prompt.splitlines()[0])
        return StageResult(False, "", f"{harness} timed out after {proc_timeout // 60} minutes", harness_error=True)

    result = parse_result(harness, rc, out, err)
    if result.harness_error:
        # Claude reports most errors in its JSON output and leaves stderr empty
        log.error("%s: %s", result.reason, (result.text or out)[:2000])
        if err.strip():
            log.error("Harness stderr: %s", err)
    return result


STATUS_LINE = re.compile(r"FACTORY_STATUS:\s*(DONE|BLOCKED|PLAN_INVALID)")
LIMIT_ERRORS = {
    "error_max_turns": "hit the `max_turns` limit",
    "error_max_budget_usd": "hit the `max_budget_usd` limit",
}


def parse_result(harness: str, rc: int, out: str, err: str) -> StageResult:
    """Succeed only if the CLI exited cleanly and the agent's last line says DONE."""
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        reason = f"{harness} exited with code {rc}" if rc != 0 else f"{harness} returned unreadable output"
        return StageResult(False, (out or err).strip(), reason, harness_error=True)

    text = str(data.get("result") or data.get("response") or "").strip()
    if rc != 0 or data.get("is_error"):
        limit = LIMIT_ERRORS.get(data.get("subtype"))
        reason = f"{harness} {limit}" if limit else f"{harness} reported an error (exit code {rc})"
        return StageResult(False, text or err.strip(), reason, harness_error=True)

    body, _, last_line = text.rpartition("\n")
    match = STATUS_LINE.fullmatch(last_line.strip(" *`"))
    if not match:
        return StageResult(False, text, "the agent did not report a `FACTORY_STATUS`")
    status = match.group(1)
    if status != "DONE":
        return StageResult(False, body.strip(), f"the agent reported `{status}`")
    return StageResult(True, body.strip())


def check_harness_config(stage: dict):
    """Fail early, and clearly, if the stage file does not name a usable harness."""
    supported = ", ".join(SUPPORTED_HARNESSES)
    where = f".factory/stages config for '{stage.get('board_status', 'unknown')}'"

    harness = stage.get("harness")
    if not harness:
        raise ValueError(f"No `harness` set in {where}. Use one of: {supported}")
    for key in ("harness", "fallback_harness"):
        value = stage.get(key)
        if value and value not in SUPPORTED_HARNESSES:
            raise ValueError(f"Unsupported `{key}: {value}` in {where}. Use one of: {supported}")


VERDICT_LINE = re.compile(r"VERDICT:\s*(PASS|FLAGGED)")


def is_flagged(review: str) -> bool:
    """Read the review's verdict. Raise ValueError if it is missing or contradictory."""
    matches = (VERDICT_LINE.fullmatch(line.strip(" *`#")) for line in review.splitlines())
    verdicts = {m.group(1) for m in matches if m}
    if len(verdicts) != 1:
        raise ValueError("the review did not give one clear `VERDICT: PASS` or `VERDICT: FLAGGED`")
    return verdicts == {"FLAGGED"}


def run_stage(stage: dict, skill_args: str, cwd: Path) -> StageResult:
    """Run the stage's harness, then its fallback if that CLI failed and one is configured."""
    check_harness_config(stage)
    harness = stage["harness"]
    result = run_harness(harness, stage["skill"], skill_args, stage, cwd)

    fallback = stage.get("fallback_harness")
    if result.harness_error and fallback and fallback != harness:
        log.warning("%s for %s; falling back to %s", result.reason, skill_args.splitlines()[0], fallback)
        # Model IDs are harness-specific, so never pass the primary model to the fallback
        fallback_stage = {**stage, "model": stage.get("fallback_model")}
        result = run_harness(fallback, stage["skill"], skill_args, fallback_stage, cwd)

    return result


def run_review(stage: dict, skill_args: str, wt_path: Path) -> tuple[StageResult, bool]:
    """Run a review that must leave the code alone. Returns its result, and whether it found problems."""
    before = worktree_state(wt_path)
    result = run_stage(stage, skill_args, wt_path)
    problem = undo_review_changes(wt_path, before)
    if problem:
        reason = f"{result.reason}; {problem}" if result.reason else problem
        return StageResult(False, result.text, reason), False
    if not result.ok:
        return result, False
    try:
        return result, is_flagged(result.text)
    except ValueError as exc:
        return StageResult(False, result.text, str(exc)), False


# --- Slack Notifications ---
def post_failure(issue_key: str, status: str, result: StageResult, phase_id: int | None = None):
    """Report a failed stage or phase, with a Retry button."""
    label = f"{issue_key} (Phase {phase_id})" if phase_id else issue_key
    output = f"\n```{result.text[:2200]}```" if result.text else ""
    text = f":rotating_light: *{label}* failed in `{status}`: {result.reason[:500]}{output}"
    retry = {"issue_key": issue_key, "status": status, "phase_id": phase_id}
    post_with_button(text, "Retry", "factory_retry", json.dumps(retry))


def post_with_button(text: str, label: str, action_id: str, value: str):
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
        "value": value,
    }
    app.client.chat_postMessage(
        channel=SLACK_CHANNEL_ID,
        text=text,
        blocks=[
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            {"type": "actions", "elements": [button]},
        ],
    )


def confirm_despite_findings(action: str) -> dict:
    """Ask before an approval that ignores the review's findings."""
    return {
        "title": {"type": "plain_text", "text": f"{action} despite the findings?"},
        "text": {"type": "plain_text", "text": "The review found problems that have not been fixed."},
        "confirm": {"type": "plain_text", "text": f"{action} anyway"},
        "deny": {"type": "plain_text", "text": "Cancel"},
        "style": "danger",
    }


def post_review_card(
    issue_key: str,
    summary: str,
    status: str,
    next_status: str,
    done_label: str | None,
    model: str,
    output: str,
    merge_stack: bool = False,
    repo_name: str | None = None,
    flagged: bool = False,
):
    issue_url = f"{JIRA_URL}/browse/{issue_key}"
    payload = json.dumps({
        "issue_key": issue_key,
        "summary": summary,
        "status": status,
        "done_label": done_label,
        "target": next_status,
        "merge_stack": merge_stack,
        "repo_name": repo_name,
    })

    def button(text: str, action_id: str, **extra) -> dict:
        label = {"type": "plain_text", "text": text}
        return {"type": "button", "text": label, "action_id": action_id, "value": payload, **extra}

    if flagged:
        headline = "review found problems"
        next_step = ":warning: *Review found problems*"
        buttons = [
            button("Send findings to Build", "factory_send_back", style="primary"),
            button("Send back with comments", "factory_reject"),
            button(
                "Merge anyway",
                "factory_approve",
                style="danger",
                confirm=confirm_despite_findings("Merge"),
            ),
        ]
    else:
        headline = f"ready for {next_status}"
        next_step = f"*Next stage:* `{next_status}`"
        btn_text = "Approve & Merge Stack" if merge_stack else f"Approve -> {next_status}"
        buttons = [
            button(btn_text, "factory_approve", style="primary"),
            button("Reject", "factory_reject", style="danger"),
        ]

    app.client.chat_postMessage(
        channel=SLACK_CHANNEL_ID,
        text=f"{issue_key}: {summary} — {headline}",
        blocks=[
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*<{issue_url}|{issue_key}: {summary}>*\n{next_step} | *Model:* `{model}`\n\n```{output[:2500]}```",
                },
            },
            {"type": "actions", "elements": buttons},
        ],
    )


def post_phase_review_card(
    issue_key: str,
    summary: str,
    status: str,
    stage: dict,
    repo_name: str,
    phase: dict,
    total_phases: int,
    pr_number: int | None,
    output: str,
    review: tuple[StageResult, bool] | None = None,
    fixes: int = 0,
):
    """Ask a human to approve the phase. `review` is run_review()'s result, or None without a Review stage."""
    phase_id = phase["phase_id"]
    is_final = phase_id == total_phases
    issue_url = f"{JIRA_URL}/browse/{issue_key}"
    btn_text = f"Approve -> {stage['next_status']}" if is_final else f"Approve Phase {phase_id}/{total_phases}"

    payload = json.dumps({
        "is_phase": True,
        "issue_key": issue_key,
        "summary": summary,
        "status": status,
        "repo_name": repo_name,
        "phase_id": phase_id,
        "total_phases": total_phases,
        "subtask_key": phase.get("subtask_key"),
        "done_label": str(stage["done_label"]) if stage.get("done_label") else None,
        "target": stage["next_status"],
    })

    headline = "ready for review"
    approve = {
        "type": "button",
        "text": {"type": "plain_text", "text": btn_text},
        "style": "primary",
        "action_id": "factory_approve",
        "value": payload,
    }
    review_blocks = []
    if review:
        result, flagged = review
        if flagged:
            headline = "review found problems"
            verdict = ":warning: *Review found problems*"
            approve["text"]["text"] = "Approve anyway"
            approve["style"] = "danger"
            approve["confirm"] = confirm_despite_findings("Approve")
        elif result.ok:
            headline = "review passed"
            verdict = ":white_check_mark: *Review passed*"
        else:
            headline = "not reviewed"
            verdict = f":grey_question: *Not reviewed:* {result.reason[:500]}"
        verdict += f"\n*Automatic fixes:* {fixes}"
        text = f"{verdict}\n\n```{result.text[:2200]}```" if result.text else verdict
        review_blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]

    pr_label = f"PR #{pr_number}" if pr_number else phase["branch"]
    app.client.chat_postMessage(
        channel=SLACK_CHANNEL_ID,
        text=f"{issue_key} Phase {phase_id}/{total_phases}: {phase['title']} — {headline}",
        blocks=[
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*<{issue_url}|{issue_key}: {summary}>*\n"
                        f"*Phase {phase_id}/{total_phases}:* {phase['title']} (`{pr_label}` -> `{phase['base_branch']}`)\n"
                        f"*Sub-task:* `{phase.get('subtask_key', 'n/a')}` | *Model:* `{stage.get('model', 'default')}`\n\n"
                        f"```{output[:2400]}```"
                    ),
                },
            },
            *review_blocks,
            {
                "type": "actions",
                "elements": [
                    approve,
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Reject"},
                        "style": "danger",
                        "action_id": "factory_reject",
                        "value": payload,
                    },
                ],
            },
        ],
    )


def out_of_date(issue_link: str) -> str:
    return f":information_source: {issue_link}: this message is out of date, so nothing was changed."


@app.middleware
def require_approver(body, context, ack, next):
    """Runs before every Slack handler, so new buttons are covered too."""
    if body.get("type") == "event_callback":  # channel activity, not something a person clicked
        return next()

    if body.get("actions"):
        action, value = body["actions"][0].get("action_id"), body["actions"][0].get("value")
    else:
        view = body.get("view", {})
        action, value = view.get("callback_id"), view.get("private_metadata")
    data = json.loads(value or "{}")
    phase = f" (Phase {data['phase_id']})" if data.get("phase_id") else ""
    subject = data.get("issue_key") or f"idea {data.get('thread_ts')}"
    what = f"{action} by {context.user_id} on {subject}{phase}"

    if context.user_id in SLACK_APPROVER_IDS:
        log.info("Slack action: %s", what)
        return next()

    log.warning("Refused %s", what)
    # Answer where they clicked: people in the ideas channel may not be in the approvals channel
    app.client.chat_postEphemeral(
        channel=body.get("channel", {}).get("id") or SLACK_CHANNEL_ID,
        thread_ts=body.get("message", {}).get("thread_ts"),
        user=context.user_id,
        text=f":lock: Only factory approvers can do that. Your Slack member ID is `{context.user_id}`.",
    )
    return ack()


@app.action("factory_approve")
def handle_approve(ack, body, respond):
    ack()
    data = json.loads(body["actions"][0]["value"])
    issue_key = data["issue_key"]
    summary = data.get("summary", "")
    target = data["target"]
    issue_link = f"*<{JIRA_URL}/browse/{issue_key}|{issue_key}: {summary}>*"

    # 1. Review stage approval -> merge stacked PRs and move to Done
    if data.get("merge_stack"):
        if not move_run(issue_key, data["status"], "done", "merging"):
            respond(out_of_date(issue_link), replace_original=False)
            return
        respond(f":hourglass_flowing_sand: {issue_link} review approved. Merging stacked PRs...")

        def _merge_and_close():
            wt_path = WORKTREES_DIR / issue_key
            repo_path = REPOS_DIR / data["repo_name"] if data.get("repo_name") else None
            try:
                merge_pr_stack(issue_key, wt_path, repo_path)
                if not transition_issue(issue_key, target):
                    # Keep the Review run recorded, so the poller does not review it again
                    move_run(issue_key, data["status"], "merging", "done")
                    app.client.chat_postMessage(
                        channel=SLACK_CHANNEL_ID,
                        text=f":warning: {issue_link} — stacked PRs merged, but Jira could not move it to `{target}`. Move it by hand.",
                    )
                    return
                set_run_state(issue_key, target, "done")
                app.client.chat_postMessage(
                    channel=SLACK_CHANNEL_ID,
                    text=f":rocket: {issue_link} — stacked PRs merged and moved to `{target}`.",
                )
            except Exception as exc:
                log.exception("Failed to merge PR stack for %s", issue_key)
                move_run(issue_key, data["status"], "merging", "done")
                post_with_button(
                    f":rotating_light: Failed to merge PR stack for {issue_link}: `{str(exc)[:500]}`",
                    "Retry merge",
                    "factory_approve",
                    json.dumps(data),
                )

        threading.Thread(target=_merge_and_close, daemon=True).start()
        return

    # 2. Standard non-phased approval (Spec, Plan, or legacy Build)
    if not data.get("is_phase"):
        if transition_issue(issue_key, target):
            resolve_feedback(issue_key, data["status"], None)
            respond(f":white_check_mark: {issue_link} approved and moved to `{target}`.")
        else:
            respond(f":warning: Failed to move {issue_link} to `{target}`. Check worker logs.")
        return

    # 3. Phased Build approval
    phase_id = data["phase_id"]
    total_phases = data["total_phases"]
    subtask_key = data.get("subtask_key")
    repo_name = data["repo_name"]
    status = data["status"]
    done_label = data.get("done_label")

    phase = next((p for p in get_phases(issue_key) if p["phase_id"] == phase_id), None)
    if not phase or phase["state"] != "awaiting_review":
        respond(out_of_date(issue_link), replace_original=False)
        return

    # Later phases build on this one, so do not approve it while its CI is failing
    try:
        checks = get_ci_checks(phase["pr_number"], WORKTREES_DIR / issue_key)
        problem = ci_approval_problem(checks)
    except Exception as exc:
        log.exception("Could not read CI status for %s Phase %s", issue_key, phase_id)
        problem = f"could not read CI status: `{exc}`"
    if problem:
        respond(
            f":warning: {issue_link} *Phase {phase_id}/{total_phases}* not approved. {problem}",
            replace_original=False,
        )
        return
    ci_note = "" if checks else " _No CI checks found, so this was not independently verified._"

    if not claim_phase(issue_key, phase_id, "awaiting_review", "approved"):
        respond(out_of_date(issue_link), replace_original=False)
        return
    move_subtask(subtask_key, "Done")

    if phase_id < total_phases:
        resolve_feedback(issue_key, status, phase_id)
        respond(f":white_check_mark: {issue_link} *Phase {phase_id}/{total_phases}* approved. Starting Phase {phase_id + 1}...{ci_note}")

        threading.Thread(
            target=start_next_phase, args=(issue_key, summary, status, repo_name), daemon=True
        ).start()
    else:
        try:
            if done_label:
                add_label(issue_key, done_label)
            set_run_state(issue_key, status, "done")
            moved = transition_issue(issue_key, target)
        except Exception as exc:
            log.exception("Could not finish the Build approval for %s", issue_key)
            set_run_state(issue_key, status, "running")
            update_phase(issue_key, phase_id, "awaiting_review")
            respond(f":warning: {issue_link} not approved. Jira error: `{exc}`", replace_original=False)
            return
        resolve_feedback(issue_key, status, phase_id)
        if moved:
            respond(f":white_check_mark: {issue_link} final phase approved and moved to `{target}`.{ci_note}")
        else:
            respond(f":warning: Final phase approved, but failed to move {issue_link} to `{target}`.{ci_note}")


def repo_path_for(issue_key: str) -> Path:
    return REPOS_DIR / JIRA_PROJECT_REPO_MAP[issue_key.split("-", 1)[0]]


@app.action("factory_retry")
def handle_retry(ack, body, respond):
    """Release a failed stage so the poller runs it again. Approved phases are kept."""
    ack()
    data = json.loads(body["actions"][0]["value"])
    issue_key, status, phase_id = data["issue_key"], data["status"], data["phase_id"]
    issue_link = f"*<{JIRA_URL}/browse/{issue_key}|{issue_key}>*"

    phase = first_unfinished_phase(get_phases(issue_key))
    same_phase = phase_id is None or (phase is not None and phase["phase_id"] == phase_id)
    if get_run(issue_key) != (status, "failed") or not same_phase:
        respond(out_of_date(issue_link), replace_original=False)
        return

    try:
        # The poller skips issues that already have the stage's done_label
        stage = load_stage_config(repo_path_for(issue_key), status)
        if stage and stage.get("done_label"):
            remove_label(issue_key, str(stage["done_label"]))
    except Exception as exc:
        log.exception("Could not retry %s", issue_key)
        respond(f":warning: Could not retry {issue_link}: `{exc}`", replace_original=False)
        return

    if phase:
        claim_phase(issue_key, phase["phase_id"], "failed", "pending")
    if not release_run(issue_key, status, "failed"):
        respond(out_of_date(issue_link), replace_original=False)
        return

    # Keep the failure details but swap the button for a note
    note = f":repeat: Retry queued. It starts within about {POLL_INTERVAL} seconds."
    blocks = body["message"]["blocks"][:-1] + [{"type": "section", "text": {"type": "mrkdwn", "text": note}}]
    respond(text=note, blocks=blocks, replace_original=True)


def send_review_to_build(data: dict, reason: str | None = None):
    """Re-open the top phase and move the ticket back to Build. Raises if Jira refuses."""
    issue_key, status = data["issue_key"], data["status"]
    if data.get("done_label"):
        remove_label(issue_key, data["done_label"])

    # Also strip Build's done_label (e.g., pr-ready) so Build doesn't skip re-running
    if data.get("repo_name"):
        build_stage = load_stage_config(REPOS_DIR / data["repo_name"], "Build")
        if build_stage and build_stage.get("done_label"):
            remove_label(issue_key, str(build_stage["done_label"]))

    # Keep the Review run recorded until the ticket moves, so the poller cannot restart Review
    phases = get_phases(issue_key)
    if phases:
        top_phase = phases[-1]["phase_id"]
        if reason:
            save_feedback(issue_key, "Build", top_phase, status, reason)
        claim_phase(issue_key, top_phase, "approved", "pending")
    if not transition_issue(issue_key, "Build"):
        raise RuntimeError("Jira has no transition to Build")


@app.action("factory_send_back")
def handle_send_back(ack, body, respond):
    """Return a flagged review to Build. Its findings were saved when the review finished."""
    ack()
    data = json.loads(body["actions"][0]["value"])
    issue_key = data["issue_key"]
    issue_link = f"*<{JIRA_URL}/browse/{issue_key}|{issue_key}: {data.get('summary', '')}>*"
    if get_run(issue_key) != (data["status"], "done"):
        respond(out_of_date(issue_link), replace_original=False)
        return
    try:
        send_review_to_build(data)
    except Exception as exc:
        log.exception("Could not send %s back to Build", issue_key)
        respond(f":warning: Could not send {issue_link} back to Build: `{exc}`", replace_original=False)
        return

    # Keep the findings but swap the buttons for a note
    note = ":leftwards_arrow_with_hook: Findings sent back to `Build`."
    blocks = body["message"]["blocks"][:-1] + [{"type": "section", "text": {"type": "mrkdwn", "text": note}}]
    respond(text=note, blocks=blocks, replace_original=True)


@app.action("factory_reject")
def handle_reject(ack, body, client):
    ack()
    data = json.loads(body["actions"][0]["value"])
    data["channel_id"] = body["channel"]["id"]
    data["message_ts"] = body["message"]["ts"]

    client.views_open(
        trigger_id=body["trigger_id"],
        view={
            "type": "modal",
            "callback_id": "factory_reject_modal",
            "private_metadata": json.dumps(data),
            "title": {"type": "plain_text", "text": f"Reject {data['issue_key']}"},
            "submit": {"type": "plain_text", "text": "Reject & Re-run"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [
                {
                    "type": "input",
                    "block_id": "reason_block",
                    "label": {"type": "plain_text", "text": "Rejection feedback (posted to Jira)"},
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "reason_input",
                        "multiline": True,
                        "placeholder": {"type": "plain_text", "text": "What should the agent change?"},
                    },
                }
            ],
        },
    )


@app.view("factory_reject_modal")
def handle_reject_submission(ack, body, client):
    ack()
    data = json.loads(body["view"]["private_metadata"])
    reason = body["view"]["state"]["values"]["reason_block"]["reason_input"]["value"]

    def _process_rejection():
        issue_key = data["issue_key"]
        summary = data.get("summary", "")
        status = data.get("status", "current stage")
        done_label = data.get("done_label")
        issue_link = f"*<{JIRA_URL}/browse/{issue_key}|{issue_key}: {summary}>*"

        try:
            # Ignore old or repeated submissions, so they cannot restart work that has moved on
            if data.get("is_phase"):
                current = next((p for p in get_phases(issue_key) if p["phase_id"] == data["phase_id"]), None)
                is_current = current is not None and current["state"] == "awaiting_review"
            else:
                is_current = get_run(issue_key) == (status, "done")
            if not is_current:
                client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=out_of_date(issue_link))
                return

            # 1. Phased Build rejection -> re-run just this Phase
            if data.get("is_phase"):
                phase_id = data["phase_id"]
                total_phases = data["total_phases"]
                add_comment(issue_key, f"[Rejected in {status} — Phase {phase_id}/{total_phases} via Slack]\n\n{reason}")
                save_feedback(issue_key, status, phase_id, status, reason)
                if not claim_phase(issue_key, phase_id, "awaiting_review", "pending"):
                    return

                msg_text = (
                    f":x: {issue_link} *Phase {phase_id}/{total_phases}* rejected. "
                    f"Feedback posted to Jira; re-running Phase {phase_id}...\n> {reason}"
                )
                if data.get("channel_id") and data.get("message_ts"):
                    client.chat_update(channel=data["channel_id"], ts=data["message_ts"], text=msg_text, blocks=[])
                else:
                    client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=msg_text)

                start_next_phase(issue_key, summary, status, data["repo_name"])
                return

            # 2. Review rejection -> reset top Phase and send back to Build
            if data.get("merge_stack"):
                add_comment(issue_key, f"[Rejected in {status} via Slack]\n\n{reason}")
                send_review_to_build(data, reason)

                msg_text = (
                    f":x: {issue_link} rejected in `{status}`. "
                    f"Feedback posted to Jira; moved back to `Build` to fix the top PR.\n> {reason}"
                )
                if data.get("channel_id") and data.get("message_ts"):
                    client.chat_update(channel=data["channel_id"], ts=data["message_ts"], text=msg_text, blocks=[])
                else:
                    client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=msg_text)
                return

            # 3. Standard rejection (Spec or Plan) -> clear state so poller re-runs it
            add_comment(issue_key, f"[Rejected in {status} via Slack]\n\n{reason}")
            if done_label:
                remove_label(issue_key, done_label)
            save_feedback(issue_key, status, None, status, reason)
            release_run(issue_key, status, "done")

            msg_text = f":x: {issue_link} rejected in `{status}`. Feedback posted to Jira; queued for re-run.\n> {reason}"
            if data.get("channel_id") and data.get("message_ts"):
                client.chat_update(
                    channel=data["channel_id"],
                    ts=data["message_ts"],
                    text=msg_text,
                    blocks=[],
                )
            else:
                client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=msg_text)
        except Exception as exc:
            log.exception("Failed to process rejection for %s", issue_key)
            client.chat_postMessage(
                channel=SLACK_CHANNEL_ID,
                text=f":rotating_light: Failed to process rejection for {issue_link}: `{exc}`",
            )

    threading.Thread(target=_process_rejection, daemon=True).start()


# --- Worker Pipeline ---
def get_pr_number(branch: str, cwd: Path) -> int | None:
    proc = subprocess.run(
        ["gh", "pr", "view", branch, "--json", "number", "-q", ".number"],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip().isdigit():
        return int(proc.stdout.strip())
    return None


def uncommitted_changes(wt_path: Path) -> list[str]:
    """Changed files as `git status` lines, such as `?? new.py`."""
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--no-renames", "-z"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # Untracked symlinks are the .env links made by sync_env_files, not agent work
    return [
        line
        for line in status.split("\0")
        if line and not (line.startswith("?? ") and (wt_path / line[3:]).is_symlink())
    ]


def worktree_state(wt_path: Path) -> tuple[str, str, list[str]]:
    """The current branch, commit and uncommitted changes."""

    def rev_parse(*args: str) -> str:
        cmd = ["git", "rev-parse", *args, "HEAD"]
        return subprocess.run(cmd, cwd=wt_path, check=True, capture_output=True, text=True).stdout.strip()

    return rev_parse("--abbrev-ref"), rev_parse(), uncommitted_changes(wt_path)


def undo_review_changes(wt_path: Path, before: tuple[str, str, list[str]]) -> str | None:
    """Put the worktree back as it was before the review. Returns what changed, or None.

    Without this, a retried review would treat the previous one's changes as part of the code.
    """
    after = worktree_state(wt_path)
    if after == before:
        return None

    branch, commit, old_changes = before
    changes = [line for line in after[2] if line not in old_changes]
    if changes:
        # A stash, so that nothing is lost
        paths = [line[3:] for line in changes]
        stash = ["stash", "push", "--include-untracked", "-m", "Undone review changes"]
        subprocess.run(["git", "--literal-pathspecs", *stash, "--", *paths], cwd=wt_path, check=True)
    subprocess.run(["git", "checkout", "-B", branch, commit], cwd=wt_path, check=True)

    details = list(changes[:5])
    if after[0] != branch:
        details.append(f"switched to `{after[0]}`")
    if after[1] != commit:
        details.append(f"new commit {after[1][:10]}")
    return (
        f"the review changed the code, which it must not do ({', '.join(details)}). "
        "This was undone in the worktree, but check the PR for anything it pushed"
    )


def check_pushed(wt_path: Path, branch: str):
    """Raise ValueError unless the phase branch is checked out, clean and pushed."""

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=wt_path, check=True, capture_output=True, text=True).stdout

    current = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    if current != branch:
        raise ValueError(f"the worktree is on `{current}` instead of `{branch}`")

    changes = uncommitted_changes(wt_path)
    if changes:
        raise ValueError(f"the agent left uncommitted changes: {', '.join(changes[:5])}")

    subprocess.run(
        ["git", "fetch", "origin", branch],
        cwd=wt_path,
        check=True,
        capture_output=True,
        timeout=GIT_FETCH_TIMEOUT,
    )
    if git("rev-parse", "HEAD") != git("rev-parse", "FETCH_HEAD"):
        raise ValueError(f"`{branch}` does not match `origin/{branch}`")


def get_ci_checks(pr_number: int, cwd: Path) -> list[dict]:
    """Return the PR's checks as {name, bucket}. An empty list means it has none."""
    proc = subprocess.run(
        ["gh", "pr", "checks", str(pr_number), "--json", "name,bucket"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )
    # gh can exit non-zero for failed or pending checks, so rely on the output instead
    if proc.stdout.strip():
        return json.loads(proc.stdout)
    if "no checks reported" in proc.stderr:
        return []
    raise RuntimeError(proc.stderr.strip() or f"gh exited with code {proc.returncode}")


def ci_approval_problem(checks: list[dict]) -> str | None:
    """Explain why these checks block approval, or return None if they do not."""
    failed = [c["name"] for c in checks if c["bucket"] in ("fail", "cancel")]
    pending = [c["name"] for c in checks if c["bucket"] == "pending"]
    if failed:
        return f"CI failed: {', '.join(failed)}"
    if pending:
        return f"CI is still running: {', '.join(pending)}. Try again when it finishes"
    return None


def link_pr_stack(issue_key: str, wt_path: Path):
    pr_nums = [str(p["pr_number"]) for p in get_phases(issue_key) if p.get("pr_number")]
    if len(pr_nums) >= 2:
        subprocess.run(["gh", "stack", "link", *pr_nums], cwd=wt_path, check=True)
        log.info("Linked GitHub stack for %s: PRs %s", issue_key, ", ".join(pr_nums))


def merge_pr_stack(issue_key: str, wt_path: Path, repo_path: Path | None = None):
    phases = get_phases(issue_key)
    top_pr = phases[-1]["pr_number"]
    if not top_pr:
        raise RuntimeError(f"Missing top PR number for {issue_key}")

    subprocess.run(["git", "checkout", "--detach"], cwd=wt_path, check=False)
    if len(phases) == 1:
        cmd = ["gh", "pr", "merge", str(top_pr), "--squash", "--delete-branch"]
    else:
        cmd = ["gh", "stack", "merge", str(top_pr), "--yes", "--squash"]

    subprocess.run(cmd, cwd=wt_path, check=True)
    for p in phases:
        update_phase(issue_key, p["phase_id"], "merged")

    if repo_path and wt_path.exists():
        subprocess.run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_path, check=False)
        subprocess.run(["git", "worktree", "prune"], cwd=repo_path, check=False)
        log.info("Cleaned up worktree for %s", issue_key)


def fail_phase(issue_key: str, status: str, phase_id: int, result: StageResult, pr_number: int | None = None):
    update_phase(issue_key, phase_id, "failed", pr_number=pr_number)
    set_run_state(issue_key, status, "failed")
    post_failure(issue_key, status, result, phase_id)


def review_phase(
    stage: dict, issue_key: str, phase_id: int, repo_name: str, wt_path: Path
) -> tuple[StageResult, bool] | None:
    """Review a built phase with the stage that follows Build. Returns None if the repo has no such stage.

    Never raises: a broken review must not lose a finished build.
    """
    try:
        review_stage = load_stage_config(REPOS_DIR / repo_name, stage.get("next_status", ""))
        if not review_stage or str(review_stage.get("skill", "")).lstrip("/") != "factory-review":
            return None
        return run_review(review_stage, f"{issue_key} --phase {phase_id}", wt_path)
    except Exception as exc:
        log.exception("Could not review %s Phase %s", issue_key, phase_id)
        return StageResult(False, "", f"orchestrator error: `{exc}`"), False


def run_phase_build(
    issue_key: str,
    summary: str,
    status: str,
    stage: dict,
    repo_name: str,
    wt_path: Path,
    phase: dict,
    total_phases: int,
):
    phase_id = phase["phase_id"]
    if not claim_phase(issue_key, phase_id, "pending", "running"):
        log.info("%s Phase %s is already running or finished", issue_key, phase_id)
        return
    move_subtask(phase.get("subtask_key"), status)
    lock = repo_lock(REPOS_DIR / repo_name)
    try:
        with lock:
            checkout_phase_branch(wt_path, issue_key, phase_id, phase["branch"], phase["base_branch"])
        fixes = 0
        while True:
            skill_input = with_feedback(f"{issue_key} --phase {phase_id}", issue_key, status, phase_id)
            result = run_stage(stage, skill_input, wt_path)
            if not result.ok:
                fail_phase(issue_key, status, phase_id, result)
                return
            pr_number = get_pr_number(phase["branch"], wt_path)
            if not pr_number:
                fail_phase(issue_key, status, phase_id, StageResult(False, result.text, "no PR was opened"))
                return

            try:
                with lock:
                    check_pushed(wt_path, phase["branch"])
            except ValueError as exc:
                fail_phase(issue_key, status, phase_id, StageResult(False, result.text, str(exc)), pr_number)
                return

            # Still "running", so a restart during the review offers Retry
            update_phase(issue_key, phase_id, "running", pr_number=pr_number)
            link_pr_stack(issue_key, wt_path)
            move_subtask(phase.get("subtask_key"), stage.get("next_status"))

            review = review_phase(stage, issue_key, phase_id, repo_name, wt_path)
            flagged = False
            if review and review[0].ok:
                flagged = review[1]
                # Replace the last review's findings. Its own source keeps human feedback apart.
                source = f"{stage['next_status']} (automatic)"
                resolve_feedback(issue_key, status, phase_id, source)
                if flagged:
                    save_feedback(issue_key, status, phase_id, source, review[0].text)
            if not flagged or fixes >= MAX_REVIEW_FIXES:
                break
            fixes += 1
            log.info("%s Phase %s: review found problems, starting fix %s/%s", issue_key, phase_id, fixes, MAX_REVIEW_FIXES)
            move_subtask(phase.get("subtask_key"), status)

        update_phase(issue_key, phase_id, "awaiting_review")
        post_phase_review_card(
            issue_key=issue_key,
            summary=summary,
            status=status,
            stage=stage,
            repo_name=repo_name,
            phase=phase,
            total_phases=total_phases,
            pr_number=pr_number,
            output=result.text,
            review=review,
            fixes=fixes,
        )
    except Exception as exc:
        log.exception("Error processing %s Phase %s", issue_key, phase_id)
        fail_phase(issue_key, status, phase_id, StageResult(False, "", f"orchestrator error: `{exc}`"))


def start_next_phase(issue_key: str, summary: str, status: str, repo_name: str):
    """Run the next phase after one is approved or rejected."""
    phases = get_phases(issue_key)
    phase = next_runnable_phase(phases)
    if not phase:
        return
    try:
        stage = load_stage_config(REPOS_DIR / repo_name, status)
        if not stage:
            raise RuntimeError(f"No .factory/stages/*.md matches '{status}'")
    except Exception as exc:
        log.exception("Could not start %s Phase %s", issue_key, phase["phase_id"])
        fail_phase(issue_key, status, phase["phase_id"], StageResult(False, "", str(exc)))
        return
    run_phase_build(
        issue_key, summary, status, stage, repo_name, WORKTREES_DIR / issue_key, phase, len(phases)
    )


def process_issue(issue: dict):
    issue_key = issue["key"]
    fields = issue["fields"]
    status = fields["status"]["name"]
    summary = fields["summary"]

    project_key = issue_key.split("-", 1)[0]
    repo_name = JIRA_PROJECT_REPO_MAP.get(project_key)
    if not repo_name:
        log.warning("Skipping %s: No repo mapped for project '%s'", issue_key, project_key)
        return

    repo_path = REPOS_DIR / repo_name
    sync_base_repo(repo_path)
    stage = load_stage_config(repo_path, status)
    if not stage:
        log.debug("Skipping %s: No .factory/stages/*.md matches '%s'", issue_key, status)
        return

    labels = fields.get("labels", [])
    raw_label = stage.get("done_label")
    done_label: str | None = str(raw_label) if raw_label else None
    if done_label and done_label in labels:
        return

    if not claim_run(issue_key, status):
        return
    try:
        check_harness_config(stage)
        with repo_lock(repo_path):
            wt_path = ensure_worktree(repo_path, issue_key)
        resolve_feature_dir(wt_path, issue_key, summary)

        skill = stage["skill"].lstrip("/")

        # Build runs one phase at a time from stack.json
        if skill == "factory-build":
            phases = seed_phases_from_stack(issue_key, project_key, wt_path)
            next_phase = next_runnable_phase(phases)
            if next_phase:
                run_phase_build(
                    issue_key, summary, status, stage, repo_name, wt_path, next_phase, len(phases)
                )
            return

        # Review stage: check out the top phase branch so diff covers the entire stack
        is_review = skill == "factory-review"
        if is_review:
            phases = get_phases(issue_key)
            if phases:
                subprocess.run(["git", "checkout", phases[-1]["branch"]], cwd=wt_path, check=True)

        skill_input = with_feedback(issue_key, issue_key, status, None)
        flagged = False
        if is_review:
            result, flagged = run_review(stage, skill_input, wt_path)
        else:
            result = run_stage(stage, skill_input, wt_path)
        if result.ok:
            try:
                check_artifacts(skill, wt_path, issue_key)
            except ValueError as exc:
                result = StageResult(False, result.text, str(exc))
        if result.ok:
            if is_review and phases:
                # Replace any older findings with this review's, ready for Build if it is sent back
                top_phase = phases[-1]["phase_id"]
                resolve_feedback(issue_key, "Build", top_phase)
                if flagged:
                    save_feedback(issue_key, "Build", top_phase, status, result.text)
            if done_label and not flagged:
                add_label(issue_key, done_label)
            set_run_state(issue_key, status, "done")
            post_review_card(
                issue_key,
                summary,
                status,
                stage["next_status"],
                done_label,
                stage.get("model", "default"),
                result.text,
                merge_stack=is_review,
                repo_name=repo_name,
                flagged=flagged,
            )
        else:
            set_run_state(issue_key, status, "failed")
            post_failure(issue_key, status, result)
    except Exception as exc:
        log.exception("Error processing %s", issue_key)
        set_run_state(issue_key, status, "failed")
        post_failure(issue_key, status, StageResult(False, "", f"orchestrator error: `{exc}`"))


def recover_interrupted_runs():
    """At startup no agent is running yet, so offer Retry for anything a restart cut off."""
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT issue_key, status FROM runs WHERE state IN ('running', 'merging')"
        ).fetchall()

    interrupted = StageResult(False, "", "the worker restarted before this finished")
    for issue_key, status in rows:
        try:
            stage = load_stage_config(repo_path_for(issue_key), status) or {}
            phases = get_phases(issue_key)
            if phases and str(stage.get("skill", "")).lstrip("/") == "factory-build":
                # If all are approved, the restart hit the final approval, so redo the last phase
                phase = first_unfinished_phase(phases) or phases[-1]
                if phase["state"] != "awaiting_review":
                    fail_phase(issue_key, status, phase["phase_id"], interrupted)
            else:
                set_run_state(issue_key, status, "failed")
                post_failure(issue_key, status, interrupted)
        except Exception:
            log.exception("Could not recover %s", issue_key)


def poll_loop():
    log.info("Jira poller started (interval=%ss)", POLL_INTERVAL)
    while True:
        try:
            for issue in fetch_ready_issues():
                key = issue["key"]
                status = issue["fields"]["status"]["name"]
                if not is_already_handled(key, status):
                    threading.Thread(target=process_issue, args=(issue,), daemon=True).start()
        except Exception:
            log.exception("Polling error")
        time.sleep(POLL_INTERVAL)


# --- Ideas ---
def start_ideation() -> Ideation | None:
    """Connect the ideas channel. It is optional, so a problem here must not stop the factory."""
    channel_id = os.environ.get("SLACK_IDEAS_CHANNEL_ID", "").strip()
    if not channel_id:
        log.warning("Ideation is off because SLACK_IDEAS_CHANNEL_ID is not set")
        return None
    
    # The reply format is installed with the skill, so the two always match
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    schema_file = config_dir / "skills" / "factory-ideate" / "turn.schema.json"
    ideators = {name.strip() for name in os.environ.get("SLACK_IDEATOR_IDS", "").split(",")} - {""}
    
    try:
        ideation = Ideation(
            app,
            channel_id=channel_id,
            ideator_ids=ideators or SLACK_APPROVER_IDS,
            project_repos={key: REPOS_DIR / repo for key, repo in JIRA_PROJECT_REPO_MAP.items()},
            checkouts_dir=WORKTREES_DIR,
            db_path=DB_PATH,
            schema=json.loads(schema_file.read_text(encoding="utf-8")),
            model=os.environ.get("IDEATION_MODEL") or "claude-opus-5-6",
            run_cli=run_cli,
            repo_lock=repo_lock,
            private_dirs=[Path(__file__).resolve().parent, REPOS_DIR.resolve()],
            jira_url=JIRA_URL,
            create_feature=create_feature,
        )
    
        ideation.register()
        ideation.recover()
    except Exception:
        log.exception("Ideation is off because it could not start")
    
        return None
    
    return ideation


@app.action("factory_create_idea")
def handle_create_idea(ack, body):
    """Create the Jira feature from a brief. It is here so the approver check and its tests cover it."""
    ack()
    if ideation:
        ideation.on_create(body)
    else:
        log.warning("Ignored a click on a brief, because ideation is off")


def log_listening(ideation: Ideation | None):
    """Say what is running. Call this only once Slack is connected."""
    projects = ", ".join(f"{key} ({repo})" for key, repo in JIRA_PROJECT_REPO_MAP.items())
    log.info("Factory worker is running: projects %s, approvals in Slack channel %s", projects, SLACK_CHANNEL_ID)
    if ideation:
        log.info(
            "Ideation bot is listening: Slack channel %s, model %s, %s allowed to chat",
            ideation.channel_id, ideation.model, len(ideation.ideator_ids),
        )
    else:
        log.info("Ideation bot is not running; an earlier log line says why")


if __name__ == "__main__":
    init_db()
    log.info("Variables not passed to agents: %s", ", ".join(sorted(os.environ.keys() - agent_env().keys())))
    recover_interrupted_runs()
    ideation = start_ideation()
    threading.Thread(target=poll_loop, daemon=True).start()
    SocketModeHandler(app, SLACK_APP_TOKEN).connect()
    log_listening(ideation)
    threading.Event().wait()  # everything runs in background threads
