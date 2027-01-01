# Tasks: Review each phase before the human gate

Background, decisions and risks are in [plan.md](plan.md).

- Run tests from `srv/factory/orchestrator` with `uv run pytest`. Baseline on 2026-12-31: 195 passed, 2 skipped.
- Leave changes uncommitted after each task, so they can be reviewed in the IDE first.

---

## A. Prove the reviewer

### [x] Task 1: Teach `factory-review` to review one phase

**Status:** written and tested, waiting for your review.

**Description:** Accept `<ISSUE_KEY> --phase <N>` and review only that phase's PR. Add the checks that would have caught the bugs found by hand. Without `--phase`, the skill still reviews the whole stack.

**Acceptance criteria:**
- [x] With `--phase N`: the diff is `origin/<base>...HEAD`, with `base` from `stack.json`. It is checked against that phase's acceptance criteria, work planned for later phases is not reported as missing, and the review is posted to the PR only, not Jira.
- [x] Three checks are added:
  - **Outside services:** what each external call raises or returns when it fails, is partial, stale or rejected, and whether test fakes can fail the same way. Check the library source or docs.
  - **Consumers:** every changed value, error or return type still works everywhere it is used.
  - **Verification:** the command in the PR's `### Verification` section covers the files that changed.
- [x] The spec and plan can be questioned. Such findings start with `Spec gap:` and state the safest fix.
- [x] Every review has a `Scope: Phase N` or `Scope: Full stack` line below the verdict. Earlier findings are taken from the latest review of **each** scope on the PR.

**Verification:**
- [x] Read through both modes step by step; the whole-stack instructions are otherwise unchanged.
- [x] `uv run pytest tests/test_review.py` passes, and `is_flagged()` accepts a sample review that includes the scope line.
- [x] The wording is general, with nothing specific to PEC-4, so that Task 2 is a fair test.

**Dependencies:** None
**Files:** `.agents/skills/factory-review/SKILL.md`, `srv/factory/orchestrator/tests/test_review.py`
**Scope:** S

### [x] Task 2: Replay it on the known PEC-4 bugs

**Status:** all 8 runs done. The pass bar was missed on 1 of 3 bugs: code 2110 was never reported as blocking. Results are in `plan.md`.

**Description:** Run the new skill on PEC-4 Phases 2 and 4 from before the fixes, and on the fixed versions as a control. Setup is under "Replay design" in `plan.md`.

**Acceptance criteria:**
- [ ] Each of the 3 known bugs is reported as `Critical` or `Required` in at least 2 of 3 runs.
- [x] The 2 control runs have no false blocking findings. Any new finding is checked against the code before it is called real or false.
- [x] The results are added to `plan.md`: found or missed per run, false findings, time and cost.

**Verification:**
- [x] In each clone, `git log --all` shows neither the fix commits nor anything later (old-commit runs only; the controls contain the fixes by design).
- [x] `git status` and the branches in `pecuniary` are the same before and after.
- [x] Nothing was posted to GitHub or Jira.

**Dependencies:** Task 1
**Files:** `tasks/plan.md` (results only; scripts stay in the scratchpad)
**Scope:** S, 8 Opus runs

### Checkpoint A: go or no-go
- [x] You have reviewed the skill and the replay results.
- [x] **Decision (2026-12-31): go.** The bar was missed only on code 2110, and that miss is accepted for now, without adjusting the skill or replaying.

---

## B. Build the loop

### [x] Task 3: Review each phase before the Slack card

**Status:** done, committed in `c79395a`.

**Description:** After a successful build, run the Review stage on that phase, then post the card with the verdict. Nothing is sent back to Build yet. Move the review steps that `process_issue()` already has (worktree check, run, undo changes, read verdict) into one helper that both paths use.

**Acceptance criteria:**
- [x] The review runs as `KEY --phase N` with the config of the stage named by Build's `next_status`. The phase stays `running`, and its PR number is saved before the review starts.
- [x] The card shows one of: review passed, review found problems, or not reviewed with the reason. It includes the review text and fits Slack's 3,000-character block limit. With problems, approving needs confirmation, as on the final review card.
- [x] A crash, timeout, missing verdict or changed code in the review still leads to the card, never to a failed phase.
- [x] Without a Review stage, the card and behavior are the same as today.

**Verification:**
- [x] New `tests/test_phase_review.py` covers each outcome above, plus a restart during the review leading to Retry.
- [x] `uv run pytest` passes, with the existing review tests unchanged.

**Dependencies:** Checkpoint A
**Files:** `srv/factory/orchestrator/worker.py`, `srv/factory/orchestrator/tests/test_phase_review.py`
**Scope:** S

### [x] Task 4: Send blocking findings back to Build

**Status:** written and tested, waiting for your review.

**Description:** If the phase review is flagged, save its findings as feedback and run Build again, then review again. Stop on a pass, or after `MAX_REVIEW_FIXES = 2`.

**Acceptance criteria:**
- [x] A flagged review re-runs Build with the findings under `Source: Review (automatic)`, so they stay apart from a human's comment at the final review. After 2 fixes the card is posted even if problems remain, and it always shows how many fixes were made.
- [x] `resolve_feedback()` can clear one source only. A new review replaces older review findings, and human feedback stays until the phase is approved.
- [x] Rejecting a flagged card sends Build the remaining findings and the human's comments. The fix count then starts again.
- [x] If a fix build fails, the phase fails with a Retry button as today, and Retry still sends the findings.

**Verification:**
- [x] Tests cover: pass first time, pass after 1 fix, still flagged after 2, human feedback kept across a loop, reject after a flagged review, and a fix build that fails.
- [x] `uv run pytest` passes.

**Dependencies:** Task 3
**Files:** `srv/factory/orchestrator/worker.py`, `srv/factory/orchestrator/tests/test_phase_review.py`
**Scope:** M

### [x] Task 5: Make `factory-build` smaller

**Status:** written, waiting for your review. Not yet tried with a real agent.

**Description:** Remove the review work that the Review stage now does, and say how to handle its findings.

**Acceptance criteria:**
- [x] The self-review pass in Step 4 is reduced to confirming each acceptance criterion is met and tested. The simplicity scan and the separate "Refine and simplify" commit are gone.
- [x] For a `Spec gap:` finding, Build applies the safest fix and records it under `## Deviations`, instead of stopping with `PLAN_INVALID`.
- [x] If Build can show that a review finding is wrong, it leaves the code alone and explains why in a PR comment. That counts as handled. This does not apply to human feedback, which stays mandatory.
- [x] From a factory review, Build fixes only `Critical` and `Required` findings. `Optional` and `Nit` findings wait for the human, whose feedback can ask for them.
- [x] Each fix is its own commit, so it can be reviewed separately.

**Verification:**
- [x] No step refers to the removed pass. The file is not shorter: the new feedback rules added slightly more than the self-review pass took out (1,544 to 1,590 words).
- [x] The feedback, guardrail and status-line rules agree with each other for both human and review feedback.

**Dependencies:** Task 1 (uses its `Spec gap:` label)
**Files:** `.agents/skills/factory-build/SKILL.md`
**Scope:** XS

### Checkpoint B: ready to deploy
- [ ] `uv run pytest` passes.
- [ ] You have reviewed the diff and committed it.

---

## C. Roll out

### [ ] Task 6: Install it and try it in `factory-sandbox`

**Description:** Needs you, because it runs on the server. Install the skills first, then the worker, and run one small two-phase sandbox ticket through the loop.

To make sure the loop is used, add a temporary rule to `factory-sandbox`'s `review.md` that Build does not know about, such as "Required: every public function's docstring has an example".

**Steps:**
1. Wait until no stage is running, because a restart interrupts running agents.
2. Copy `factory-review` and `factory-build` to the server by hand, as usual, and compare them with the repo.
3. Update the worker and run `systemctl --user restart factory-worker`.
4. Run the sandbox ticket, then remove the temporary rule.

**Acceptance criteria:**
- [ ] The first phase review is flagged, Build fixes it without a click, and the next review passes.
- [ ] One card arrives per phase, showing the verdict and 1 fix. Phase 2 does not start until you approve Phase 1.
- [ ] Rejecting one card with a comment runs the loop again, and your comment is followed.
- [ ] The final Review still checks the whole stack and offers the merge.

**Verification:**
- [ ] PR comments show the right scope for each review, and Jira gets only the final review.
- [ ] The worker log has no errors for the ticket.

**Dependencies:** Checkpoint B
**Files:** None in shipyard
**Scope:** S

### Checkpoint C: live use
- [ ] The repo rules listed under "Outside shipyard" in `plan.md` are fixed, including on PEC-4's branch.
- [ ] Use it for PEC-4 Phases 5 and 6, and keep reviewing each PR yourself.
- [ ] After about 8 PRs, count the blocking bugs you still found by hand. The starting point is about 1 in 3-4 PRs. Use that to decide on the fix limit and on the final Review for single-phase tickets.
