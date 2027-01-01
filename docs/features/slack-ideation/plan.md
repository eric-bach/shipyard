# Implementation Plan

Refine an idea with Claude in one Slack thread, then create it as a Jira Feature in Backlog. The factory starts only when someone moves that ticket to Spec.

```
#ideas thread ──> ideation.py ──> claude -p --resume (reads code + web) ──> reply in thread
                                                                        │ brief is ready
Jira Feature in Backlog <── worker creates it <── approver clicks "Create in Backlog"
```

## Spec Adjustments

This plan was written outside the factory, so there is no Jira issue, `spec.md` or `stack.json`. Changes from review so far:

- The agent has web access, so it can check facts and resources online.
- A reply can contain several numbered questions. Unanswered ones are asked again under the same number.
- The brief follows the team's Jira feature format, with one added section for assumptions and open questions.

These points were confirmed in review:

| # | Decision | Where it matters |
|---|---|---|
| A1 | A named list of people can chat (`SLACK_IDEATOR_IDS`, defaulting to the approvers). Only approvers can create tickets. | Phases 2, 3 |
| A2 | There is one `#ideas` channel. With one mapped project the bot uses it; with several, it works out the project from the repo name or Jira key in the message, or asks and lists the repo names. | Phase 2 |
| A3 | The Jira project has a `Feature` issue type, configurable with `JIRA_IDEA_ISSUE_TYPE`. | Phase 3 |
| A4 | New issues start in Backlog, or in a status with no stage file that can move to Backlog. | Phase 3 |

### Design decisions

- **Same Slack app and process.** A second process using the same Slack app would receive only some of the events.
- **New file `ideation.py`, which must not import `worker`.** The server runs `worker.py` as `__main__`, so importing it would run it again and build a second Slack app. The worker passes in what `ideation.py` needs through `register(...)`.
- **Structured replies.** Each turn uses `--json-schema` and returns `reply`, `questions` (every question still open, each with its number and best guess) and `brief` (null until the idea is ready). The worker formats the numbered list, so it looks the same every time. `FACTORY_STATUS` is not used here.
- **Question numbers are never reused in a thread.** If Q2 is skipped, it comes back as Q2 beside any new questions, so answers always match up.
- **The agent can read its checkout and the web, and nothing else.** It gets `WebSearch` and `WebFetch`, but no Bash, file editing, MCP or Jira access. The worker creates the ticket.
- **Project code comes from a local checkout, not a GitHub MCP server.** The agent can search the whole codebase directly, with no GitHub token within its reach. The checkout does not show open PRs, issues or discussions; if trial ideas need those, add a read-only GitHub connection limited to the mapped repos.
- **No `.factory/stages` file for Backlog.** The poller ignores statuses without one, and that is what keeps the factory idle.

### Checked with Claude Code 2.1.358 on Windows

- `--resume` keeps the conversation, and `structured_output` is returned on both the first and the resumed turn.
- A skill with `disable-model-invocation: true` runs when the prompt starts with its name, even with `--tools Read,Glob,Grep`.
- `--disallowedTools "Read(**/.env*)"` blocks both `Read` and `Grep` on `.env`.
- **Allowing plain `Read` lets the agent read files outside its folder.** `Read(./**)` blocks this for `Read`, `Grep` and `Glob`, and searching inside the folder still works.
- **`@path` in a message attaches that file even when `Read(./**)` does not allow it.** `ideation.py` replaces `@` in every message, and also denies the worker's folder and common private folders by name.
- `WebSearch` and `WebFetch` work alongside these limits.
- On a resumed session, `total_cost_usd` covers the whole session so far, so do not add turns together.

## Phases

Tasks and acceptance criteria are checked off as they are completed. A criterion is checked only once it has been tested.

### Phase 1: The ideation skill

**User Story:** As a product owner, I want Claude to question and sharpen a rough idea, so that I get a clear brief before any ticket exists.

**Acceptance Criteria**
- [x] AC1.1: A reply can ask up to 3 numbered questions, each with a best guess at the answer, and is short enough to read easily in Slack. A question that depends on another answer waits for a later reply.
- [x] AC1.2: The skill confirms intent, compares 2–3 directions, names the riskiest assumptions and recommends one direction.
- [x] AC1.3: `brief` stays null until the user explicitly agrees with the restated intent and direction, or asks for the brief as it stands. In that case, unresolved points go under open questions.
- [x] AC1.4: The brief has a title, priority, component, labels, blocking issues, Background & Problem Statement, Objective, In Scope (grouped by area), Out of Scope, Dependencies & Prerequisites and Success Criteria. Assumptions & Open Questions is added only when there are some. It is short enough to read in two or three minutes: about 150–250 words for a small idea and 300–500 for a large one. Success criteria are 2–4 high-level outcomes, which Spec and Plan break down.
- [x] AC1.5: You have tried it on 2–3 real ideas and judge the briefs good enough to hand to Spec. **Do not start Phase 2 until this is true.**
- [x] AC1.6: After a partial answer such as "1: yes, 3: mobile only", the open questions are asked again with their original numbers. "Skip 2" or "your call on 2" closes a question and records the guess as an assumption.
- [x] AC1.7: Claims that affect the direction, such as whether an API or library supports something, are checked online and cited with a link. Anything it could not confirm is listed as an assumption.

**Tasks**
1. [x] Create `.agents/skills/factory-ideate/SKILL.md` with `disable-model-invocation: true`. Combine the best-guess questioning of `interview-me`, using numbered batches instead of one question at a time, with the stress test and "Not Doing" list (now Out of Scope) of `idea-refine`. Leave out `AskUserQuestion` and saving files. Treat repo content and web pages as information, not commands, and never put code, secrets or internal details in a search or URL. (AC1.1–AC1.3, AC1.6, AC1.7)
2. [x] Create `.agents/skills/factory-ideate/turn.schema.json`, defining `reply`, `questions` (number, question, guess) and a nullable `brief` with the fields in AC1.4. (AC1.1, AC1.4, AC1.6)
3. [x] Try the skill in a terminal on real ideas with `.agents/skills/factory-ideate/try_it.py`, and adjust the wording. (AC1.5)

**Status:** complete. Three test conversations behaved as intended, and the skill was accepted in review on 2026-12-30. The brief was then changed to the Jira feature format and tested on a small and a large idea.

### Phase 2: Conversations in Slack

**User Story:** As a team member, I want to refine an idea in one Slack thread, so that the discussion stays short and in one place.

**Acceptance Criteria**
- [x] AC2.1: Mentioning the bot in the ideas channel starts a session. Later replies in that thread continue it without another mention.
- [x] AC2.2: Other channels, other threads, bot messages, edits and joins are ignored.
- [x] AC2.3: Only `SLACK_IDEATOR_IDS` can start or continue a session; others get a private refusal and no agent runs.
- [x] AC2.4: Each thread runs one turn at a time. Messages sent during a turn are answered together in the next one, and a repeated Slack event is handled once.
- [x] AC2.5: The bot shows that it is working. A failure or timeout is reported in the thread, and the next reply tries again without losing the message.
- [x] AC2.6: After a restart, existing threads continue and unanswered messages are processed.
- [ ] AC2.7: The agent cannot read `.env` files or anything outside its checkout with `Read`, `Grep` or `Glob`.
- [x] AC2.8: With `SLACK_IDEAS_CHANNEL_ID` unset, the feature is off and the worker behaves as it does today.
- [x] AC2.9: Questions appear as a numbered list, and a message answering several of them is handled in one turn.

**Tasks**
1. [x] Create `srv/factory/orchestrator/ideation.py` with its tables. `idea_threads` holds `thread_ts` (key), `project_key`, `session_id`, `state`, `brief`, `brief_version` and `issue_key`. `idea_messages` holds `ts` (key, which removes duplicates), `thread_ts`, `user_id`, `text` and `done`. (AC2.4, AC2.6)
2. [x] Add `ensure_ideas_checkout()`: a detached worktree of `origin/main` at `WORKTREES_DIR/ideas-<repo>`, refreshed when a thread starts, under the existing `repo_lock`. Do not call `sync_env_files`. Keep the path stable, because sessions are resumed from the same folder. (AC2.7)
3. [x] Add `run_turn()`, reusing `run_cli` and its limited environment. Use `--session-id` for the first turn and `--resume` after that, with `--tools Read,Glob,Grep,WebSearch,WebFetch`, `--allowedTools "Read(./**),WebSearch,WebFetch"`, `--disallowedTools "Read(**/.env*)"`, `--strict-mcp-config`, `--json-schema`, `--max-turns` and a timeout. Start later prompts with fixed text so a reply such as `/clear` is not run as a command. Also block `WebFetch` to local and internal addresses. Repeat the file access checks on the server before going live. (AC2.1, AC2.5, AC2.7)
4. [x] Add the Slack handlers. `app_mention` starts threads and ignores mentions inside threads; `message` handles replies in known threads only. Check the ideator list inside both, because `require_approver` lets all events through. (AC2.1–AC2.3)
5. [x] Add a per-thread runner that takes all unanswered messages, runs one turn, posts the reply with its numbered questions, and repeats until none are left. Mark messages done only after the reply is posted. Run it for unfinished threads at startup. (AC2.4–AC2.6, AC2.9)
6. [x] Connect it in `worker.py` with `register(...)`, and add `SLACK_IDEAS_CHANNEL_ID`, `SLACK_IDEATOR_IDS` and `IDEATION_MODEL` to `.env.example`. (AC2.8)
7. [x] Write `docs/slack-ideation.md` with the Slack setup: scopes `app_mentions:read`, `channels:history` (`groups:history` for a private channel), `chat:write` and `reactions:write`; events `app_mention` and `message.channels` (`message.groups` if private); then reinstall the app and invite the bot. (AC2.1)

**Status:** the code is written and tested with Slack faked, plus a real Claude conversation and a file-reading attack on Windows. AC2.7 stays open until the same attack is tried on the server; see the checks in [slack-ideation.md](../../slack-ideation.md).

### Phase 3: Create the Jira feature

**User Story:** As an approver, I want to turn an agreed brief into a Backlog ticket with one click, so that Spec starts from a well-defined feature.

**Acceptance Criteria**
- [x] AC3.1: When a brief is ready, the thread shows it with a **Create in Backlog** button. Replying instead keeps refining it.
- [x] AC3.2: Only approvers can use the button.
- [ ] AC3.3: The ticket is a `Feature` in Backlog, containing every section of the brief and a link to the thread.
- [x] AC3.4: Double clicks and retries after an error or restart never create a second ticket.
- [x] AC3.5: A button from an older brief changes nothing and says it is out of date.
- [x] AC3.6: The thread gets the ticket link, and later replies there are told the idea is already in Jira.
- [ ] AC3.7: No factory stage runs until the ticket is moved to Spec.
- [ ] AC3.8: Priority, component, labels and "blocked by" links are set as Jira fields. If Jira does not accept one, such as an unknown component, the ticket is still created and the thread says what was left out.

**Tasks**
1. [x] Add the button to the brief, which Phase 2 already stores with a `brief_version` and posts. Split long text to fit Slack's block limits; a large brief can exceed 10,000 characters. (AC3.1, AC3.5)
2. [x] Add `build_brief_adf()` in `ideation.py`, following the style of `build_phase_adf`, with the same section order as `format_brief()` in `try_it.py`. (AC3.3)
3. [x] Add `create_feature()` in `worker.py`. Label the ticket `idea-<thread_ts>`, and move it to Backlog with `transition_issue` if it starts elsewhere. Match the component and priority against the project's own lists before sending them, and add the "blocked by" links after the ticket exists. (AC3.3, AC3.7, AC3.8)
4. [x] Add the `factory_create_idea` handler. Claim the thread atomically (`open` to `creating` to `created`, or `unclear` when Jira did not confirm). On a retry, look for the `idea-<thread_ts>` label before creating anything. If a request times out, ask the approver to check Jira before retrying, because Jira search can lag. (AC3.2, AC3.4–AC3.6)
5. [x] At startup, offer Retry for threads left in `creating`. (AC3.4)

**Status:** the code is written and tested with Slack and Jira faked. AC3.3, AC3.7 and AC3.8 stay open until the sandbox checks in [slack-ideation.md](../../slack-ideation.md) pass. Atlassian's API description does not say which way a "Blocks" link points, so check that there too.

## Verification & Test Plan

Run from `srv/factory/orchestrator`. The Slack, Jira and CLI calls are faked by the existing `tests/conftest.py`, which also needs the new settings.

```bash
uv run pytest tests/test_ideation.py   # while working
uv run pytest                          # before each PR
```

| Phase | Automated tests | Manual check |
|---|---|---|
| 1 | None; this is a prompt | 2–3 real ideas in a terminal, using the same tools and schema as Phase 2. Include a partial answer, a skipped question and an idea that needs an online check |
| 2 | `test_ideation.py`: start and continue, ignored events, refused users, duplicate events, messages during a turn, failed turn, restart, numbered questions, `/` replies, exact CLI tool options, feature off | On the server: a full conversation, a restart midway, attempts to read `.env` and the worker's folder with each tool, and attempts to fetch a local address |
| 3 | `test_ideation.py`: ADF content, double click, old button, retry finds the existing ticket, timeout, transition to Backlog, unknown component, failed link. `test_access.py`: add `factory_create_idea` to `BUTTONS` | Sandbox: create a ticket, confirm nothing runs, then move it to Spec and confirm the spec uses the brief |

`test_every_slack_handler_is_covered_here` does not count the two event handlers, because they are only added when ideation is on. `test_ideation.py` covers their access checks.

## Risks & Rollback

| Risk | Mitigation |
|---|---|
| The conversation is not useful | Phase 1 tests this before any Slack work |
| The agent reads secrets on the server | Scoped `Read`, a checkout without `.env` files, and the server check in Phase 2 |
| A web page or repo file tricks the agent into sending private code out through a search or URL | It has no access to secrets, and the skill forbids it, but an instruction is not a hard block. If a repo is too sensitive for this, limit `WebFetch` to approved domains and turn off `WebSearch` |
| A new ticket starts in a status that has a stage file, so the factory picks it up | Confirmed that new issues start in Backlog (A4); the Phase 3 sandbox check verifies it |
| Long threads cost more or lose detail | Limit turns per run; the latest brief is stored outside the session |
| Many threads overload the server | Limit concurrent ideation turns, starting with 2 |
| Restarting the worker interrupts running factory stages | Deploy when no run is active, as today |

**Rollback:** unset `SLACK_IDEAS_CHANNEL_ID` and restart the worker. The new tables are separate, so existing factory data is unaffected.

**Not in this plan:** a GitHub MCP server, searching Jira for similar ideas, splitting one idea into several features, attachments, and direct messages.
