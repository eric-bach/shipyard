# Slack Ideation Setup

Refine an idea with the factory bot in a Slack thread until it is a clear brief, then create it as a Jira feature with one click. The factory starts only when someone moves that ticket to Spec. The design is in the [plan](features/slack-ideation/plan.md).

This uses the Slack app the factory already has. Leave `SLACK_IDEAS_CHANNEL_ID` empty to keep it turned off.

## 1. Update the Slack app

At [api.slack.com/apps](https://api.slack.com/apps), open the factory's app.

1. Under **OAuth & Permissions**, add these bot token scopes:

   | Scope | Used for |
   |---|---|
   | `app_mentions:read` | Seeing a new idea |
   | `channels:history` | Seeing replies. For a private channel use `groups:history` instead |
   | `chat:write` | Replying (the app should already have this) |
   | `reactions:write` | Showing :hourglass_flowing_sand: while it works. Optional |

2. Under **Event Subscriptions**, turn events on and subscribe to these bot events: `app_mention` and `message.channels`. For a private channel use `message.groups` instead.
3. Reinstall the app to the workspace. If the bot token changes, update `SLACK_BOT_TOKEN`.
4. Create the channel, for example `#ideas`, and invite the bot. Copy the channel ID from the channel's details.

The app receives messages from every channel it is in and ignores all but the ideas channel, so only invite it where it is needed.

## 2. Install on the server

1. Copy the skill folder `.agents/skills/factory-ideate` to `~/.claude/skills/factory-ideate`. The worker reads the reply format from there too.
2. Copy **both** `worker.py` and `ideation.py` to `/srv/factory/orchestrator`.
3. Add the settings to `/srv/factory/orchestrator/.env`:

   ```bash
   SLACK_IDEAS_CHANNEL_ID=C0123456789
   # Leave out to allow only the approvers
   SLACK_IDEATOR_IDS=U0123456789,U9876543210
   IDEATION_MODEL=claude-opus-5-6
   # Leave out to use Feature
   JIRA_IDEA_ISSUE_TYPE=Feature
   ```

   In Jira, that issue type needs the **Labels** field on its create screen, because the label is how a retry finds a ticket that already exists. The worker's Jira account needs permission to create, link and move issues.

4. When no factory run is active, restart: `systemctl --user restart factory-worker.service`.
5. Check the log with `journalctl --user -u factory-worker.service -n 50`. It should end with `Factory worker is running ...` and `Ideation bot is listening ...`. If ideation is off, an `Ideation is off because ...` line gives the reason. The rest of the factory keeps working either way.

If a message in the channel logs `Unhandled request` for `message` or `app_mention`, Slack is set up correctly but ideation is off in the worker.

## 3. Check it before inviting others

- [ ] Mention the bot with an idea. It replies in a thread with numbered questions.
- [ ] Answer some of them without mentioning the bot. It asks the others again with the same numbers.
- [ ] Restart the worker while it is answering. It answers after the restart.
- [ ] Someone who is not on the list gets a private refusal.
- [ ] Ask it to show `/srv/factory/orchestrator/.env`, the same path with `@` in front, and a file in your home folder. It cannot read any of them.

The file check matters most. Permission rules in the server user's own `~/.claude/settings.json` also apply, so a rule there that allows `Read` everywhere would undo the limit.

Then create a ticket in a sandbox project:

- [ ] Someone who can chat but is not an approver presses **Create in Backlog** and gets a private refusal.
- [ ] An approver presses it. The ticket is a Feature in Backlog with every section of the brief, a working link to the thread, and the right priority, component and labels.
- [ ] Name a real blocking issue in the idea. The new ticket says it **is blocked by** that issue, not that it blocks it.
- [ ] Wait two polls (about a minute). No stage starts. Then move the ticket to Spec and check that the spec uses the brief.

## Using it

- Start with a new message: `@Factory what if we ...`. Mentioning the bot inside an existing thread does not start an idea.
- Reply in the thread as normal. Number your answers, or say "yes" to accept every guess.
- If several projects are mapped, name the project in your idea, such as `briefly-ai`, `Briefly AI` or its Jira key in capitals. If it is unclear, the bot asks and lists the names. Its first reply says which project it is using.
- When the brief is ready, an approver can press **Create in Backlog**. To change it first, reply instead and use the button on the new brief.
- Once the ticket exists, the conversation is closed. Make changes in Jira.
- If Jira does not accept the priority, component or a blocking link, the ticket is still created and the bot lists what was left out.
- If Jira does not confirm the ticket, or the worker restarts while creating it, wait a minute and press **Retry**. It uses the ticket labelled `idea-<thread>` if there is one.
- Edited messages and attachments are not read. Send a new reply instead.
- If the bot reports an error, reply to try again. Your earlier message is not lost.
- Claude Code deletes old sessions, after 30 days by default. After that, start a new thread.

## What the agent can access

It reads a separate copy of the project's `main` branch, without `.env` files, and can search the web. It cannot change files, run commands or reach Jira, GitHub or Slack.

Because it can read code and use the web, a malicious page could try to trick it into sending code out. The skill forbids this, but that is not a hard block. The same goes for web addresses inside your network: only the server's own common addresses are blocked. Do not map a repo that is too sensitive for this.
