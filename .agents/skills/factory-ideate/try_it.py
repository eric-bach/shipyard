"""Try the factory-ideate skill in a terminal, with the limits it will have in Slack.

    python .agents/skills/factory-ideate/try_it.py --repo D:/Projects/factory-sandbox "my rough idea"

Each line you type is one Slack message. Press Enter on an empty line to stop.
The agent sees a temporary clone of the repo's last commit, without .env files or uncommitted work.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent
TOOLS = "Read,Glob,Grep,WebSearch,WebFetch"
ALLOWED = "Read(./**),WebSearch,WebFetch"
DENIED = "Read(**/.env*),WebFetch(domain:localhost),WebFetch(domain:127.0.0.1)"
TURN_TIMEOUT = 600


def run_turn(claude: str, model: str, prompt: str, session: list[str], cwd: Path) -> dict:
    schema = json.loads((SKILL_DIR / "turn.schema.json").read_text(encoding="utf-8"))
    cmd = [
        claude, "-p", prompt, *session,
        "--model", model,
        "--tools", TOOLS,
        "--allowedTools", ALLOWED,
        "--disallowedTools", DENIED,
        "--strict-mcp-config",
        "--json-schema", json.dumps(schema),
        "--output-format", "json",
        "--max-turns", "30",
    ]  # fmt: skip
    proc = subprocess.run(
        cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=TURN_TIMEOUT
    )
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        data = {}
    if proc.returncode or data.get("is_error") or not data.get("structured_output"):
        raise RuntimeError(data.get("result") or proc.stderr or proc.stdout or "claude returned nothing")
    return data


def no_attachments(text: str) -> str:
    """Claude Code attaches the file after an "@", even one its Read rules do not allow."""
    return text.replace("@", "＠")


def show(turn: dict):
    print(f"\n{turn['reply']}\n")
    for q in turn["questions"]:
        print(f"{q['number']}. {q['question']}\n   My guess: {q['guess']}")
    if turn["brief"]:
        print(f"--- BRIEF ---\n{format_brief(turn['brief'])}")


def format_brief(brief: dict) -> str:
    """The brief laid out like the Jira feature it will become."""

    def bullets(items: list[str], mark: str = "-") -> str:
        return "\n".join(f"{mark} {item}" for item in items)

    fields = [f"# {brief['title']}\n", "- **Issue Type:** Feature", f"- **Priority:** {brief['priority']}"]
    if brief["component"]:
        fields.append(f"- **Component:** {brief['component']}")
    if brief["labels"]:
        fields.append(f"- **Labels:** {', '.join(brief['labels'])}")
    fields += [f"- **Blocked By:** [{b['key']}] {b['reason']}" for b in brief["blocked_by"]]

    areas = [f"{n}. {a['area']}\n{bullets(a['items'])}" for n, a in enumerate(brief["in_scope"], 1)]
    sections = [
        ("Background & Problem Statement", brief["background"]),
        ("Objective", brief["objective"]),
        ("In Scope", "\n\n".join(areas)),
        ("Out of Scope", bullets(brief["out_of_scope"])),
        ("Dependencies & Prerequisites", bullets(brief["dependencies"])),
        ("Success Criteria", bullets(brief["success_criteria"], "- [ ]")),
        ("Assumptions & Open Questions", bullets(brief["assumptions_and_open_questions"])),
    ]
    return "\n".join(fields) + "".join(f"\n\n## {name}\n\n{text}" for name, text in sections if text)


def remove_clone(path: str):
    def make_writable(func, target, _):  # git marks its files read-only on Windows
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(path, onerror=make_writable)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("idea")
    parser.add_argument("--repo", default=".", help="the project the idea is about")
    parser.add_argument("--model", default="claude-opus-5-6")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    claude = shutil.which("claude")
    if not claude:
        sys.exit("The `claude` command was not found")

    tmp = tempfile.mkdtemp(prefix="factory-ideate-")
    try:
        clone = Path(tmp) / "repo"
        subprocess.run(["git", "clone", "--quiet", str(Path(args.repo).resolve()), str(clone)], check=True)
        shutil.copytree(SKILL_DIR, clone / ".claude" / "skills" / "factory-ideate", dirs_exist_ok=True)

        session_id = str(uuid.uuid4())
        session, prompt = ["--session-id", session_id], f"/factory-ideate {no_attachments(args.idea)}"
        while True:
            print("\n(thinking...)", flush=True)
            try:
                data = run_turn(claude, args.model, prompt, session, clone)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                sys.exit(f"The turn failed: {exc}")
            cost = data.get("total_cost_usd") or 0  # already covers the whole session
            show(data["structured_output"])
            print(f"\n[{data['duration_ms'] / 1000:.0f}s, ${cost:.2f} so far at list price]")
            try:
                message = input("\nyou> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not message:
                break
            # The fixed first line stops a message such as "/clear" from running as a command
            session, prompt = ["--resume", session_id], f"Reply from the Slack thread:\n{no_attachments(message)}"
    finally:
        remove_clone(tmp)


if __name__ == "__main__":
    main()
