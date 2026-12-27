---
board_status: Build
next_status: Review
done_label: pr-ready
skill: /factory-build
harness: claude
model: claude-sonnet-5-6
# fallback_harness: agy
# fallback_model: gemini-helium
max_turns: 60
timeout: 30m
verify_cmd: "pytest"
---

# Repo-Specific Build Rules

- All new functions or behavior changes must include unit tests in `test_app.py`.
- Run `pytest` and ensure it exits with code `0` before committing and opening the PR.
- Keep diffs focused strictly on the approved plan in `docs/features/`.
