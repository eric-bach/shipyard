---
name: factory-spec
description: Non-interactive factory stage that turns a Jira issue into a technical specification.
disable-model-invocation: true
---

# Factory Stage: Spec Generation

You are running inside an automated, headless software factory. You are NOT in an interactive chat.

## Headless Guardrails

1. **Never wait for input:** Do NOT ask clarifying questions or invoke `AskUserQuestion`.
2. **Surface ambiguities explicitly:** If requirements are unclear or missing, choose the simplest reasonable engineering assumption and document it under `## Open Questions & Assumptions` at the top of the spec so the human reviewer can catch it in Slack.
3. **Do not implement code:** Only read the codebase and write the specification document.

## Procedure

1. **Load context & locate feature directory:**
   - Parse `<ISSUE_KEY>` from `$ARGUMENTS` (e.g., `FAC-9`).
   - Use the `mcp-atlassian` Jira tools (`jira_get_issue` with `comment_limit: 20`) to fetch `<ISSUE_KEY>`, including its summary, description, and full comment history.
   - Locate `<FEATURE_DIR>` by matching `docs/features/<ISSUE_KEY>-*` (or `docs/features/<ISSUE_KEY>`). The orchestrator creates this folder automatically; if running standalone and none exists, create `docs/features/<ISSUE_KEY>-<kebab-case-summary-max-40-chars>/`.
   - **Incorporate revision feedback:** Review all comments in chronological order. Any human comment or `[Rejected in ...]` comment posted after the previous spec summary is a **mandatory revision**. Update the existing `<FEATURE_DIR>/spec.md` to address every point explicitly, and call out what changed in your final summary.
   - If `.factory/stages/spec.md` exists in the repo, read it and follow any repo-specific constraints.
   - Inspect the repository layout, existing patterns, and relevant files.

2. **Write the spec:**
   - Create or update `<FEATURE_DIR>/spec.md` starting with `# Spec: <ISSUE_KEY> <Issue Title>` followed by:
     - `## Open Questions & Assumptions` (omit only if zero ambiguities exist)
     - `## Goal & Scope` (what is in scope and explicitly out of scope)
     - `## Technical Design` (affected files, data/API shapes, edge cases)
     - `## Acceptance Criteria` (concrete, testable checklist)

3. **Publish for review:**
   - Check the existing comments on `<ISSUE_KEY>` (already fetched in Step 1) for a comment starting with `# Spec: <ISSUE_KEY>`.
   - If found and an edit-comment tool is available in `mcp-atlassian`, update that comment in place with the full contents of `<FEATURE_DIR>/spec.md`. Otherwise, post it as a new comment.
   - Commit `<FEATURE_DIR>/spec.md` to the current branch (do not push to `main`).

4. **Final output:**
   - End with a plain-text 3–5 line summary containing: `<ISSUE_KEY>`, the `<FEATURE_DIR>/spec.md` path, key assumptions made (if any), and confirmation that the spec comment was posted to Jira.
