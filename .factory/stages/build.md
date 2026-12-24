---
board_status: Build
next_status: Review
done_label: pr-ready
harness: agy
# fallback_harness: claude
model: gemini-helium
skill: /factory-build
max_turns: 20
print_timeout: 15m
verify_cmd: 'cd frontend && npm ci && npx convex codegen && npm run test && npx tsc --noEmit'
---

# Repo-Specific Build Rules

- All new functions or behavior changes must include unit tests in `test_app.py`.
- Run `pytest` and ensure it exits with code `0` before committing and opening the PR.
- Keep diffs focused strictly on the approved plan in `docs/features/`.
