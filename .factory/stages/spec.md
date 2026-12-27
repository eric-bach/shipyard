---
board_status: Spec
next_status: Plan
done_label: spec-ready
skill: /factory-spec
harness: claude
model: claude-fable-5-2
# fallback_harness: agy
# fallback_model: gemini-4-neon-high
max_turns: 40
timeout: 20m
---

# Repo-Specific Spec Rules

- Keep specs concise (under 150 lines) and tailored to this lightweight Python sandbox.
- Reference existing files (e.g., `app.py`, `test_app.py`) directly when outlining the technical design.
- Keep acceptance criteria concrete and directly verifiable via `pytest`.
