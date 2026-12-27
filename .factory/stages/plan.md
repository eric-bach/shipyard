---
board_status: Plan
next_status: Build
done_label: plan-ready
skill: /factory-plan
harness: claude
model: claude-fable-5-2
# fallback_harness: agy
# fallback_model: gemini-4-neon-high
max_turns: 40
timeout: 20m
---

# Repo-Specific Planning Rules

- Keep tasks small and atomic (typically 2–6 tasks for this sandbox repo).
- Map each task explicitly to the files it will touch (e.g., `app.py`, `test_app.py`).
- Every implementation task must have a corresponding unit test entry in `## Verification & Test Plan` using `pytest`.
- Do not introduce external dependencies unless explicitly required by the approved spec.
