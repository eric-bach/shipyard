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

load_dotenv("/srv/factory/orchestrator/.env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("factory-worker")

# --- Config ---
JIRA_BASE_URL = os.environ["JIRA_BASE_URL"].rstrip("/")
JIRA_AUTH = HTTPBasicAuth(os.environ["JIRA_EMAIL"], os.environ["JIRA_API_TOKEN"])
JIRA_PROJECT_REPO_MAP: dict[str, str] = json.loads(os.environ["JIRA_PROJECT_REPO_MAP"])

SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]
SLACK_CHANNEL_ID = os.environ["SLACK_CHANNEL_ID"]

SUPPORTED_HARNESSES = ("claude", "agy")
DEFAULT_TIMEOUT = "10m"

REPOS_DIR = Path(os.environ["FACTORY_REPOS_DIR"])
WORKTREES_DIR = Path(os.environ["FACTORY_WORKTREES_DIR"])
DB_PATH = os.environ["FACTORY_DB_PATH"]
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "30"))

app = App(token=SLACK_BOT_TOKEN)
db_lock = threading.Lock()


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


def is_already_handled(issue_key: str, status: str) -> bool:
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT status, state FROM runs WHERE issue_key = ?", (issue_key,)
        ).fetchone()
        return row is not None and row[0] == status and row[1] in ("running", "done", "failed")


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


def clear_run_state(issue_key: str):
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM runs WHERE issue_key = ?", (issue_key,))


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


# --- Jira Helpers ---
def fetch_ready_issues():
    projects = ", ".join(JIRA_PROJECT_REPO_MAP.keys())
    jql = f"project IN ({projects}) AND issuetype NOT IN subTaskIssueTypes() AND statusCategory != Done"

    resp = requests.get(
        f"{JIRA_BASE_URL}/rest/api/3/search/jql",
        auth=JIRA_AUTH,
        headers={"Accept": "application/json"},
        params={"jql": jql, "fields": "summary,status,labels"},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("issues", [])


def transition_issue(issue_key: str, target_status: str) -> bool:
    url = f"{JIRA_BASE_URL}/rest/api/3/issue/{issue_key}/transitions"
    resp = requests.get(url, auth=JIRA_AUTH, timeout=15)
    resp.raise_for_status()

    for t in resp.json().get("transitions", []):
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

    log.error("No transition found for %s -> %s", issue_key, target_status)
    return False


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
    url = f"{JIRA_BASE_URL}/rest/api/3/issue"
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


def add_label(issue_key: str, label: str):
    url = f"{JIRA_BASE_URL}/rest/api/3/issue/{issue_key}"
    resp = requests.put(
        url,
        auth=JIRA_AUTH,
        json={"update": {"labels": [{"add": label}]}},
        timeout=15,
    )
    resp.raise_for_status()
    log.info("Added label '%s' to %s", label, issue_key)


def remove_label(issue_key: str, label: str):
    url = f"{JIRA_BASE_URL}/rest/api/3/issue/{issue_key}"
    resp = requests.put(
        url,
        auth=JIRA_AUTH,
        json={"update": {"labels": [{"remove": label}]}},
        timeout=15,
    )
    resp.raise_for_status()


def add_comment(issue_key: str, text: str):
    url = f"{JIRA_BASE_URL}/rest/api/3/issue/{issue_key}/comment"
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


def sync_base_repo(repo_path: Path):
    subprocess.run(["git", "fetch", "origin"], cwd=repo_path, check=True)
    subprocess.run(["git", "merge", "--ff-only", "origin/main"], cwd=repo_path, check=True)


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
    subprocess.run(["git", "fetch", "origin"], cwd=repo_path, check=True)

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
    subprocess.run(["git", "fetch", "origin"], cwd=wt_path, check=True)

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
    existing = get_phases(issue_key)
    if existing:
        return existing

    stack_file = resolve_feature_dir(wt_path, issue_key) / "stack.json"
    for p in load_stack(stack_file, issue_key):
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


def run_cli(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
    """Run a CLI in its own process group, so a timeout also kills anything it started."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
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
            "Bash,Read,Write,Edit,mcp__mcp-atlassian__*",
            "--max-turns",
            str(stage.get("max_turns", 15)),
            "--output-format",
            "json",
        ]
        if stage.get("max_budget_usd"):
            cmd.extend(["--max-budget-usd", str(stage["max_budget_usd"])])
    elif harness == "agy":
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

    log.info("Running [%s | model=%s] in %s: %s", harness, model or "default", cwd, prompt)
    proc_timeout = parse_timeout_seconds(timeout, default=600) + 60
    try:
        rc, out, err = run_cli(cmd, cwd, proc_timeout)
    except subprocess.TimeoutExpired:
        log.error("%s timed out after %ss: %s", harness, proc_timeout, prompt)
        return StageResult(False, "", f"{harness} timed out after {proc_timeout // 60} minutes", harness_error=True)

    if rc != 0:
        log.error("Harness stderr: %s", err)
    return parse_result(harness, rc, out, err)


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


def run_stage(stage: dict, skill_args: str, cwd: Path) -> StageResult:
    """Run the stage's harness, then its fallback if that CLI failed and one is configured."""
    check_harness_config(stage)
    harness = stage["harness"]
    result = run_harness(harness, stage["skill"], skill_args, stage, cwd)

    fallback = stage.get("fallback_harness")
    if result.harness_error and fallback and fallback != harness:
        log.warning("%s for %s; falling back to %s", result.reason, skill_args, fallback)
        # Model IDs are harness-specific, so never pass the primary model to the fallback
        fallback_stage = {**stage, "model": stage.get("fallback_model")}
        result = run_harness(fallback, stage["skill"], skill_args, fallback_stage, cwd)

    return result


# --- Slack Notifications ---
def post_failure(label: str, status: str, result: StageResult):
    output = f"\n```{result.text[:2500]}```" if result.text else ""
    app.client.chat_postMessage(
        channel=SLACK_CHANNEL_ID,
        text=f":rotating_light: *{label}* failed in `{status}`: {result.reason}{output}",
    )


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
):
    issue_url = f"{JIRA_BASE_URL}/browse/{issue_key}"
    payload = json.dumps({
        "issue_key": issue_key,
        "summary": summary,
        "status": status,
        "done_label": done_label,
        "target": next_status,
        "merge_stack": merge_stack,
        "repo_name": repo_name,
    })

    btn_text = "Approve & Merge Stack" if merge_stack else f"Approve -> {next_status}"

    app.client.chat_postMessage(
        channel=SLACK_CHANNEL_ID,
        text=f"{issue_key}: {summary} — ready for {next_status}",
        blocks=[
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*<{issue_url}|{issue_key}: {summary}>*\n*Next stage:* `{next_status}` | *Model:* `{model}`\n\n```{output[:2500]}```",
                },
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": btn_text},
                        "style": "primary",
                        "action_id": "factory_approve",
                        "value": payload,
                    },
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
):
    phase_id = phase["phase_id"]
    is_final = phase_id == total_phases
    issue_url = f"{JIRA_BASE_URL}/browse/{issue_key}"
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

    pr_label = f"PR #{pr_number}" if pr_number else phase["branch"]
    app.client.chat_postMessage(
        channel=SLACK_CHANNEL_ID,
        text=f"{issue_key} Phase {phase_id}/{total_phases}: {phase['title']} — ready for review",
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
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": btn_text},
                        "style": "primary",
                        "action_id": "factory_approve",
                        "value": payload,
                    },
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


@app.action("factory_approve")
def handle_approve(ack, body, respond):
    ack()
    data = json.loads(body["actions"][0]["value"])
    issue_key = data["issue_key"]
    summary = data.get("summary", "")
    target = data["target"]
    issue_link = f"*<{JIRA_BASE_URL}/browse/{issue_key}|{issue_key}: {summary}>*"

    # 1. Review stage approval -> merge stacked PRs and move to Done
    if data.get("merge_stack"):
        respond(f":hourglass_flowing_sand: {issue_link} review approved. Merging stacked PRs...")

        def _merge_and_close():
            wt_path = WORKTREES_DIR / issue_key
            repo_path = REPOS_DIR / data["repo_name"] if data.get("repo_name") else None
            try:
                merge_pr_stack(issue_key, wt_path, repo_path)
                transition_issue(issue_key, target)
                set_run_state(issue_key, target, "done")
                app.client.chat_postMessage(
                    channel=SLACK_CHANNEL_ID,
                    text=f":rocket: {issue_link} — stacked PRs merged and moved to `{target}`.",
                )
            except Exception as exc:
                log.exception("Failed to merge PR stack for %s", issue_key)
                app.client.chat_postMessage(
                    channel=SLACK_CHANNEL_ID,
                    text=f":rotating_light: Failed to merge PR stack for {issue_link}: `{exc}`",
                )

        threading.Thread(target=_merge_and_close, daemon=True).start()
        return

    # 2. Standard non-phased approval (Spec, Plan, or legacy Build)
    if not data.get("is_phase"):
        if transition_issue(issue_key, target):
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

    # Later phases build on this one, so do not approve it while its CI is failing
    try:
        phase = next(p for p in get_phases(issue_key) if p["phase_id"] == phase_id)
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

    update_phase(issue_key, phase_id, "approved")
    if subtask_key:
        transition_issue(subtask_key, "Done")

    if phase_id < total_phases:
        respond(f":white_check_mark: {issue_link} *Phase {phase_id}/{total_phases}* approved. Starting Phase {phase_id + 1}...{ci_note}")

        def _start_next_phase():
            repo_path = REPOS_DIR / repo_name
            wt_path = WORKTREES_DIR / issue_key
            stage = load_stage_config(repo_path, status)
            phases = get_phases(issue_key)
            next_phase = next((p for p in phases if p["phase_id"] == phase_id + 1), None)
            if stage and next_phase:
                run_phase_build(issue_key, summary, status, stage, repo_name, wt_path, next_phase, total_phases)

        threading.Thread(target=_start_next_phase, daemon=True).start()
    else:
        if done_label:
            add_label(issue_key, done_label)
        set_run_state(issue_key, status, "done")
        if transition_issue(issue_key, target):
            respond(f":white_check_mark: {issue_link} final phase approved and moved to `{target}`.{ci_note}")
        else:
            respond(f":warning: Final phase approved, but failed to move {issue_link} to `{target}`.{ci_note}")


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
        issue_link = f"*<{JIRA_BASE_URL}/browse/{issue_key}|{issue_key}: {summary}>*"

        try:
            # 1. Phased Build rejection -> re-run just this Phase
            if data.get("is_phase"):
                phase_id = data["phase_id"]
                total_phases = data["total_phases"]
                add_comment(issue_key, f"[Rejected in {status} — Phase {phase_id}/{total_phases} via Slack]\n\n{reason}")
                update_phase(issue_key, phase_id, "pending")

                msg_text = (
                    f":x: {issue_link} *Phase {phase_id}/{total_phases}* rejected. "
                    f"Feedback posted to Jira; re-running Phase {phase_id}...\n> {reason}"
                )
                if data.get("channel_id") and data.get("message_ts"):
                    client.chat_update(channel=data["channel_id"], ts=data["message_ts"], text=msg_text, blocks=[])
                else:
                    client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=msg_text)

                repo_name = data["repo_name"]
                repo_path = REPOS_DIR / repo_name
                wt_path = WORKTREES_DIR / issue_key
                stage = load_stage_config(repo_path, status)
                phase = next((p for p in get_phases(issue_key) if p["phase_id"] == phase_id), None)
                if stage and phase:
                    run_phase_build(issue_key, summary, status, stage, repo_name, wt_path, phase, total_phases)
                return

            # 2. Review rejection -> reset top Phase and send back to Build
            if data.get("merge_stack"):
                add_comment(issue_key, f"[Rejected in {status} via Slack]\n\n{reason}")
                if done_label:
                    remove_label(issue_key, done_label)

                # Also strip Build's done_label (e.g., pr-ready) so Build doesn't skip re-running
                if data.get("repo_name"):
                    build_stage = load_stage_config(REPOS_DIR / data["repo_name"], "Build")
                    if build_stage and build_stage.get("done_label"):
                        remove_label(issue_key, str(build_stage["done_label"]))

                clear_run_state(issue_key)

                phases = get_phases(issue_key)
                if phases:
                    update_phase(issue_key, phases[-1]["phase_id"], "pending")
                transition_issue(issue_key, "Build")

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
            clear_run_state(issue_key)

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


def check_pushed(wt_path: Path, branch: str):
    """Raise ValueError unless the phase branch is checked out, clean and pushed."""

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=wt_path, check=True, capture_output=True, text=True).stdout

    current = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    if current != branch:
        raise ValueError(f"the worktree is on `{current}` instead of `{branch}`")

    # Untracked symlinks are the .env links made by sync_env_files, not agent work
    changes = [
        line
        for line in git("status", "--porcelain", "--untracked-files=all", "-z").split("\0")
        if line and not (line.startswith("?? ") and (wt_path / line[3:]).is_symlink())
    ]
    if changes:
        raise ValueError(f"the agent left uncommitted changes: {', '.join(changes[:5])}")

    subprocess.run(["git", "fetch", "origin", branch], cwd=wt_path, check=True, capture_output=True)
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
    update_phase(issue_key, phase_id, "running")
    try:
        checkout_phase_branch(wt_path, issue_key, phase_id, phase["branch"], phase["base_branch"])
        result = run_stage(stage, f"{issue_key} --phase {phase_id}", wt_path)
        if result.ok:
            pr_number = get_pr_number(phase["branch"], wt_path)
            if not pr_number:
                update_phase(issue_key, phase_id, "failed")
                app.client.chat_postMessage(
                    channel=SLACK_CHANNEL_ID,
                    text=f":rotating_light: *{issue_key} (Phase {phase_id}/{total_phases})* exited without opening a PR:\n```{result.text[:2500]}```",
                )
                return

            try:
                check_pushed(wt_path, phase["branch"])
            except ValueError as exc:
                update_phase(issue_key, phase_id, "failed", pr_number=pr_number)
                post_failure(
                    f"{issue_key} (Phase {phase_id}/{total_phases})", status, StageResult(False, result.text, str(exc))
                )
                return

            update_phase(issue_key, phase_id, "awaiting_review", pr_number=pr_number)
            link_pr_stack(issue_key, wt_path)
            if phase.get("subtask_key"):
                transition_issue(phase["subtask_key"], "In Progress")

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
            )
        else:
            update_phase(issue_key, phase_id, "failed")
            post_failure(f"{issue_key} (Phase {phase_id}/{total_phases})", status, result)
    except Exception as exc:
        log.exception("Error processing %s Phase %s", issue_key, phase_id)
        update_phase(issue_key, phase_id, "failed")
        app.client.chat_postMessage(
            channel=SLACK_CHANNEL_ID,
            text=f":rotating_light: Orchestrator error on *{issue_key} Phase {phase_id}*: `{exc}`",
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

    set_run_state(issue_key, status, "running")
    try:
        check_harness_config(stage)
        wt_path = ensure_worktree(repo_path, issue_key)
        resolve_feature_dir(wt_path, issue_key, summary)

        skill = stage["skill"].lstrip("/")

        # Build runs one phase at a time from stack.json
        if skill == "factory-build":
            phases = seed_phases_from_stack(issue_key, project_key, wt_path)
            next_phase = next((p for p in phases if p["state"] == "pending"), None)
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

        result = run_stage(stage, issue_key, wt_path)
        if result.ok:
            try:
                check_artifacts(skill, wt_path, issue_key)
            except ValueError as exc:
                result = StageResult(False, result.text, str(exc))
        if result.ok:
            if done_label:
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
            )
        else:
            set_run_state(issue_key, status, "failed")
            post_failure(issue_key, status, result)
    except Exception as exc:
        log.exception("Error processing %s", issue_key)
        set_run_state(issue_key, status, "failed")
        app.client.chat_postMessage(
            channel=SLACK_CHANNEL_ID,
            text=f":rotating_light: Orchestrator error on *{issue_key}*: `{exc}`",
        )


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


if __name__ == "__main__":
    init_db()
    threading.Thread(target=poll_loop, daemon=True).start()
    SocketModeHandler(app, SLACK_APP_TOKEN).start()