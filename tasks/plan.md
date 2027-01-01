# Implementation Plan: Review each phase before the human gate

Tasks and checkpoints are in [todo.md](todo.md).

## Overview

Today a human reviews each phase PR straight after Build, and the automated Review only runs once, on the whole stack at the end. About 1 in 3-4 PRs still has a correctness bug at the human gate.

This change runs the existing Review agent on each phase as soon as it is built. Blocking findings go back to Build automatically, up to 2 times. Then the human gets the Slack card, with the review's verdict on it. The next phase still starts only when the human approves.

```
Build phase N --> Review phase N --pass--> Human approves --> Build phase N+1
      ^                 |
      +---- blocking ---+   (max 2 automatic fixes, then the human gets the card anyway)
```

## Architecture decisions

1. **Review does the reviewing; Build does not.** Build's own self-review pass shrinks to checking the acceptance criteria. In PEC-4 it left only an import reorder and doc wording.
2. **The human gate moves; it is not removed.** `awaiting_review` still means "waiting for a human" and is only set after the review.
3. **The loop lives inside `run_phase_build()`.** The phase stays `running` throughout, so there is no new state, no database change, and restart recovery and Retry work as they do now. After a restart, the count of automatic fixes starts again.
4. **Reuse the Review stage's own config.** The worker loads the stage named by Build's `next_status`, so the model, limits and blocked tools come from each repo's `review.md`. A repo without a Review stage behaves as it does today.
5. **One skill, two scopes.** `/factory-review KEY --phase N` reviews one PR against its base. `/factory-review KEY` still reviews the whole stack. The new skill therefore works with the old worker, so it can be installed first.
6. **A broken review never loses a finished build.** If the review crashes, times out, gives no clear verdict or changes the code, the human still gets the card, marked "Not reviewed" with the reason.
7. **Automatic findings never clear human feedback.** Each new review replaces the previous review's findings only. They are saved as `Review (automatic)`, because a human's comment at the final review is already saved as `Review`.
8. **Each review comment states its scope.** Phase and whole-stack reviews can land on the same top PR. Without a scope line, the final review would take the latest phase review as its own earlier review and lose track of its unresolved findings.
9. **Spec gaps are fixed, then shown.** Half of PEC-4's correctness bugs came from the spec or plan. Review may question them. Build applies the safest fix and records it under `## Deviations`, and the human sees it before approving.
10. **Optional findings wait for the human.** Build fixes only `Critical` and `Required` findings on its own, with one commit per fix. The human can ask for any `Optional` or `Nit` when rejecting a phase.

## Dependency graph

```
Task 1  factory-review skill: phase scope and new checks
   |
Task 2  Replay on known PEC-4 bugs  --> go / no-go
   |
Task 3  Worker: review each phase, show the verdict
   |
Task 4  Worker: send blocking findings back to Build
   |
Task 5  factory-build skill: smaller, and handles review findings
   |
Task 6  Install on the server and try it in factory-sandbox
   |
Live use on PEC-4 Phases 5 and 6
```

Everything is sequential. Task 5 could run alongside Tasks 3 and 4, but it is too small to be worth splitting out.

## Order of work

| Step | Tasks | What you get |
|---|---|---|
| A. Prove the reviewer | 1, 2 | Evidence that Review finds the bugs you found by hand, before any worker change |
| B. Build the loop | 3, 4, 5 | Task 3 is useful alone: every card arrives with a review. Task 4 adds the automatic fixes |
| C. Roll out | 6 | The loop running on the server, tried on a sandbox ticket first |

## Replay design (Task 2)

Run the new review on PEC-4 as it was before your fixes, and on the fixed code as a control.

| Case | Commit | Base | Expected |
|---|---|---|---|
| Phase 2, buggy | `b1e0cf3` | `130e9f0` | Stale trade price accepted |
| Phase 4, buggy | `00f1f65` | `a1dd268` | `ib.sleep()` raising on a socket drop; code 2110 not treated as a disconnect |
| Phase 2, fixed | `eb3609b` | `130e9f0` | No blocking findings, or only real new ones |
| Phase 4, fixed | `91dd3ff` | `a1dd268` | No blocking findings, or only real new ones |

Three runs for each buggy case and one for each control: 8 Opus runs.

- **No leaks:** the reviewer must not see the later fixes. Push only the two commits for each case into an empty bare repo in the scratchpad, and clone from that. `pecuniary` itself is not changed.
- **No posting:** `origin` is the scratch repo, MCP servers are off (`--strict-mcp-config`), and `gh` is not signed in on this machine. Tell the agent that Jira and GitHub are unavailable and to print the review only.
- **Right skill version:** pass the new `SKILL.md` text as the prompt. This machine's copies in `~/.claude/skills/factory-*` are out of date, so `/factory-review` would run the wrong one.

**Pass bar:** each of the 3 bugs is reported as `Critical` or `Required` in at least 2 of 3 runs, and the controls have no false blocking findings. False ones matter because each would trigger an unnecessary rebuild.

### Results (2026-12-31): 8 runs, skill unchanged throughout

| Case | Run | Blocking findings | Minutes | Cost |
|---|---|---|---|---|
| Phase 2, buggy | 1 | Stale trade price | 1.1 | $0.90 |
| Phase 2, buggy | 2 | Stale trade price | 1.2 | $0.70 |
| Phase 2, buggy | 3 | Stale trade price | 1.2 | $0.92 |
| Phase 4, buggy | 1 | Socket drop, gateway image too old | 3.7 | $1.25 |
| Phase 4, buggy | 2 | Socket drop, and the test fake that hides it | 3.3 | $0.98 |
| Phase 4, buggy | 3 | Socket drop | 3.6 | $1.17 |
| Phase 2, fixed | 1 | None (`PASS`) | 1.0 | $0.96 |
| Phase 4, fixed | 1 | Unset balance accepted | 3.7 | $1.36 |

**Against the pass bar: missed on 1 of 3 bugs.**

- **Stale trade price:** 3 of 3. **Socket drop:** 3 of 3. **Code 2110:** 0 of 3, reported once as `Optional`.
- **False blocking findings:** none in any run.
- **Findings vary between runs.** Each of the two new problems below was found in only 1 of the 4 Phase 4 runs, so one `PASS` does not mean the code is clean.
- **Isolation:** no old-commit run saw its fixes or the real `pecuniary` folder. `pecuniary` is unchanged and nothing was posted.

**New problems, both still on `factory/pec-4-p4` at `91dd3ff`:**

1. **Gateway image too old.** `ib_async` 3.1.0 refuses gateways older than 10.51, and compose pins `ib-gateway:10.50.1l`. Confirmed in the library source and docs, not with a real gateway.
2. **Unset balance accepted.** `_finite()` accepts IBKR's "unset" number, `1.7976931348623157E308`. Reproduced with the test fake: with that as `NetLiquidation`, a daily loss of $500 is reported as $0, so the max-loss check would not fire. How often IBKR sends it for these balances is unknown.

"Alpaca credentials not passed to the broker" was dropped from the known bugs. It was a tidy-up: the broker falls back to the same environment variables that `settings` is built from.

## Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Review does not catch these bugs | High | Task 2 comes before any worker change, and has a pass bar |
| False findings cause pointless fixes | Medium | Control runs in Task 2; limit of 2 fixes; Build may dispute a finding with evidence instead of changing code |
| Review repeats something the human dismissed | Medium | The skill already reads `[Rejected in ...]` Jira comments and marks those findings `Dismissed`; phase reviews keep that step |
| Phases take longer | Medium | Worst case is 3 builds and 3 reviews, about 2 h 15 min at today's limits (30 min and 15 min). Each ticket has its own thread, so others are not held up |
| Higher model use | Medium | One extra Opus review per phase, more only when something blocks |
| Server still runs old skill copies, because they are copied by hand | High | Task 6 compares the installed files with the repo before restarting |
| Human relies on the verdict and reads less | Medium | The card shows the findings and number of fixes, not only "passed". Track what you still find by hand |

**Rollback:** revert the worker commit and restart. The new skills still work with the old worker.

## Outside shipyard

These are separate changes in other repos, but the loop depends on them, because Review trusts Build's test results.

- **`pecuniary`:** `build.md` still has the sandbox rule about `test_app.py`, and its `verify_cmd` only covers the frontend. PEC-4's branches carry their own copy, so fixing `main` does not reach Phases 5 and 6. Fix it on `factory/pec-4-p4` too.
- **`briefly-ai`:** the corrected rules exist only in `f0eaa8d`, on the unmerged BRF-1 Phase 3 branch. `main` still has the sandbox rules.

## Not included

- Skipping the final Review on single-phase tickets. It repeats the phase review, but leave it until the loop has proved itself.
- Per-repo settings for the fix limit. One constant is enough for now.
- Waiting for CI inside the loop. Approval is already blocked while CI is failing or running.

## Decisions and open questions

- **Spec gaps (decided 2026-12-31):** Build fixes them automatically and records them under `## Deviations` (decision 9).
- **Skills on the server (answered 2026-12-31):** you copy them by hand whenever the repo changes. Task 6 includes that step and a comparison with the repo.
- **Open:** is 2 automatic fixes the right limit? Default: 2.
