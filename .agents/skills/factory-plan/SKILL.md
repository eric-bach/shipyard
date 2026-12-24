---
name: factory-plan
description: Non-interactive factory stage that breaks an approved spec into User Story Phases, Acceptance Criteria, atomic technical Tasks, and a stacked-PR manifest.
disable-model-invocation: true
---

# Factory Stage: Implementation Plan

You are running inside an automated, headless software factory. You are NOT in an interactive chat.

## Headless Guardrails

1. **Never wait for input:** Do NOT ask clarifying questions or invoke `AskUserQuestion`.
2. **Respect human feedback:** Check the latest comments on the Jira issue—the reviewer may have answered open questions or requested changes during Spec Review or Plan Review.
3. **Do not implement code:** Only produce the phased plan, test matrix, and stack manifest.

## Procedure

1. **Load context & locate feature directory:**
   - Parse `<ISSUE_KEY>` from `$ARGUMENTS` (e.g., `FAC-9`).
   - Use the `mcp-atlassian` Jira tools (`jira_get_issue` with `comment_limit: 20`) to fetch `<ISSUE_KEY>`, including its summary, description, and full comment history.
   - Locate `<FEATURE_DIR>` by matching `docs/features/<ISSUE_KEY>-*` (or `docs/features/<ISSUE_KEY>`). The orchestrator creates this folder automatically; if running standalone and none exists, create `docs/features/<ISSUE_KEY>-<kebab-case-summary-max-40-chars>/`.
   - **Incorporate revision feedback:** Review all comments in chronological order. Any human comment or `[Rejected in ...]` comment posted after the previous plan summary is a **mandatory revision**. Update both `<FEATURE_DIR>/plan.md` and `<FEATURE_DIR>/stack.json` to address every point explicitly, and call out what changed in your final summary.
   - Read `<FEATURE_DIR>/spec.md` (if present) and `.factory/stages/plan.md` (if present).
   - Inspect the exact files that will be modified or created.

2. **Decompose into Phases (User Stories) and Tasks:**
   - Break the Feature into **1 or more sequential Phases** (use 1 Phase for simple features; multiple Phases for larger features).
   - Each **Phase** must represent a cohesive **User Story** that delivers incremental business or user value (e.g., Phase 1: Backend API, Phase 2: Frontend UI) and will become its own GitHub PR in a stacked PR chain.
   - Each **Phase** must include:
     - **User Story:** `As a <role>, I want <capability>, so that <business value>.`
     - **Acceptance Criteria:** Concrete, testable bullet points that define when the Phase is done.
     - **Tasks:** Ordered, granular technical implementation steps (exact file paths, functions, schemas, or code changes). Each Task must be atomic enough to map **1:1 to a single git commit**.

3. **Write the Markdown plan (`<FEATURE_DIR>/plan.md`):**
   - Create or update `<FEATURE_DIR>/plan.md` starting with `# Implementation Plan: <ISSUE_KEY> <Issue Title>` followed by:
     - `## Spec Adjustments` (any reviewer feedback from Jira comments incorporated into this plan)
     - `## Phases`
       - For each Phase (`### Phase <N>: <Title>`):
         - **User Story**
         - **Acceptance Criteria** (bulleted checklist)
         - **Tasks** (numbered list with exact file paths, concrete technical changes, and which Acceptance Criteria they satisfy)
     - `## Verification & Test Plan` (exact unit/integration tests to add per phase and the shell commands to verify them)
     - `## Risks & Rollback` (brief notes on breaking changes or edge cases)

4. **Write the machine-readable stack manifest (`<FEATURE_DIR>/stack.json`):**
   - Let `<key_lower>` be `<ISSUE_KEY>` in lowercase (e.g., `fac-9`).
   - Phase 1 uses `"base": "main"` and `"branch": "factory/<key_lower>-p1"`.
   - Phase `N` (`N > 1`) uses `"base": "factory/<key_lower>-p<N-1>"` and `"branch": "factory/<key_lower>-p<N>"`.
   - Output valid JSON matching this exact schema:

     ```json
     {
       "feature": "<ISSUE_KEY>",
       "phases": [
         {
           "id": 1,
           "title": "Short phase title",
           "user_story": "As a ..., I want ..., so that ...",
           "acceptance_criteria": ["Testable criterion 1", "Testable criterion 2"],
           "branch": "factory/<key_lower>-p1",
           "base": "main",
           "tasks": ["Concrete technical task 1 (exact file/function)", "Concrete technical task 2 (exact file/function)"]
         }
       ]
     }
     ```

5. **Publish for review:**
   - Check the existing comments on `<ISSUE_KEY>` (already fetched in Step 1) for a comment starting with `# Implementation Plan: <ISSUE_KEY>`.
   - If found and an edit-comment tool is available in `mcp-atlassian`, update that comment in place with the full contents of `<FEATURE_DIR>/plan.md`. Otherwise, post it as a new comment.
   - Commit both `<FEATURE_DIR>/plan.md` and `<FEATURE_DIR>/stack.json` to the current branch.

6. **Final output:**
   - End with a plain-text 3–5 line summary containing: `<ISSUE_KEY>`, `<FEATURE_DIR>`, total number of Phases and Tasks, files to be touched, test command(s) to be run, and confirmation that the plan comment was posted to Jira.
