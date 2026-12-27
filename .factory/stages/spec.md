---
board_status: 'Spec'
next_status: 'Plan'
done_label: 'spec-ready'
harness: claude
# fallback_harness: agy
model: claude-fable-5-2
skill: /factory-spec
max_turns: 12
print_timeout: 20m
---

# Repo-Specific Spec Rules

- Keep specs concise (under 150 lines) and tailored to this lightweight Python sandbox.
- Reference existing files (e.g., `app.py`, `test_app.py`) directly when outlining the technical design.
- Keep acceptance criteria concrete and directly verifiable via `pytest`.
