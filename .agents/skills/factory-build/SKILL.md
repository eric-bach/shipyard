---
name: factory-build
description: Non-interactive factory stage that implements a single Phase from an approved plan (1 commit per Task), verifies Acceptance Criteria, and opens a stacked PR.
disable-model-invocation: true
---

# Factory Stage: Build, Verify & Stacked PR

You are running inside an automated, headless software factory inside an isolated git worktree. You are NOT in an interactive chat.

## Headless Guardrails

1. **Never wait for input:** Do NOT ask clarifying questions or invoke `AskUserQuestion`.
2. **Stay on the phase branch:** The orchestrator has already checked out the target phase branch in this worktree. Never switch branches, never push directly to `main` or `master`, and never force-push.
3. **Strict phase scope:** Implement ONLY the Tasks belonging to the requested Phase. Do not implement tasks from later Phases.
4. **Never skip verification:** Do not open a PR claiming tests passed unless you actually ran them and observed exit code `0`.

## Procedure

1. **Parse arguments, locate feature directory & load context:**
   - Parse `<ISSUE_KEY>` and `<PHASE_ID>` from `$ARGUMENTS` (format: `<ISSUE_KEY> --phase <PHASE_ID>`, e.g., `FAC-9 --phase 2`; if `--phase` is omitted, default to Phase `1`).
   - Locate `<FEATURE_DIR>` by matching `docs/features/<ISSUE_KEY>-*` (or `docs/features/<ISSUE_KEY>`).
   - Use the `mcp-atlassian` Jira tools (`jira_get_issue` with `comment_limit: 20`) to fetch `<ISSUE_KEY>` and its full comment history.
   - **Incorporate revision feedback:** Review all comments in chronological order. Any human comment or `[Rejected in ...]` comment posted after the previous build/PR summary for this Phase is a **mandatory revision**. Update the implementation, tests, and PR branch to address every point explicitly, and call out what changed in your final summary.
   - Read `<FEATURE_DIR>/stack.json` and locate the entry in `phases` where `id == <PHASE_ID>`. Extract its `title`, `user_story`, `acceptance_criteria`, `branch`, `base`, and `tasks`.
   - Read `<FEATURE_DIR>/plan.md` and `<FEATURE_DIR>/spec.md` (if present) for full technical context.
   - Read `.factory/stages/build.md` (if present) to extract `verify_cmd` and any repo-specific rules.

2. **Implement (1 commit per Task):**
   - Execute each Task in the current Phase's `tasks` list in order, following existing codebase conventions.
   - Add or update all tests required for this Phase.
   - **Commit after each Task:** Once a Task is complete, stage and commit its changes before moving to the next Task:
     ```bash
     git add -A
     git commit -m "[<ISSUE_KEY>][P<PHASE_ID>] <concise task summary>"
     ```
   - _(On a rejection re-run, commit your revision fixes cleanly with `[<ISSUE_KEY>][P<PHASE_ID>] Address review feedback: <summary>`.)_

3. **Verify & self-correct:**
   - Check every item in this Phase's `acceptance_criteria` against your implementation.
   - Run the repo's verification command (from `.factory/stages/build.md`, or the repo's standard test/lint/typecheck suite).
   - If any test, linter, or build check fails, diagnose and fix the issue, commit the fix, and re-run until green.
   - If you remain blocked after 3 fix attempts, stop, document the exact failure output, and exit with a clear failure summary rather than looping indefinitely.

4. **Push, open stacked PR, and link back to Jira:**
   - Push the current phase branch to `origin`:
     ```bash
     git push -u origin <branch>
     ```
   - Check if a PR already exists for `<branch>` (`gh pr view <branch>`):
     - If it **exists**, pushing your new commits updates it automatically.
     - If it **does not exist**, open a **ready-for-review (non-draft)** stacked PR targeting `<base>` from `stack.json` (do NOT pass `--draft`):

       ```bash
       gh pr create \
         --base "<base>" \
         --head "<branch>" \
         --title "[<ISSUE_KEY>] Phase <PHASE_ID>: <title>" \
         --body "<PR body>"
       ```

     - Format the PR body to include:
       - `Part of <ISSUE_KEY> — Phase <PHASE_ID> of <TOTAL_PHASES> (Base: \`<base>\`)`
       - `### User Story` (the phase's `user_story`)
       - `### Acceptance Criteria` (checked `- [x]` list of the phase's `acceptance_criteria`)
       - `### Verification` (exact command run and pass result)

   - Use the `mcp-atlassian` Jira comment tool to post the Phase number, PR URL, and verification summary back onto `<ISSUE_KEY>`.

5. **Final output:**
   - End with a plain-text summary containing: `<ISSUE_KEY>`, Phase `<PHASE_ID>/<TOTAL_PHASES>`, the PR URL, commits/files changed, and the exact verification command + pass/fail status.
