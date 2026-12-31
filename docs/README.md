# Tico documentation

[Start here](install.md) · [Use Tico](using-tico.md) · [Navigation](navigation.md) · [Glossary](glossary.md)

Tico coordinates a Team of humans and bots. A small server stores the app and team data; computers run bots with the team's
model subscriptions. The server runs no bots or model CLIs; it may call your configured Decision provider.
[Privacy](../PRIVACY.md) lists what an install sends to Tico and how to turn each part off.

Start with **[About Tico](about.md)** for a high-level overview of the project (a company harness built for go-to-market and company operations, running in production across 8 companies representing over $100M in revenue).

## New owner: get one bot working

Run it on your own computer: a Mac with Docker Desktop running, or Linux. No Tico account or credit card:

```bash
curl -fsSL https://tico.dev/install.sh -o install.sh && sh install.sh --local --owner-email you@example.com
```

[Quick start in 2 minutes](install.md#quick-start-in-2-minutes) is the short version.
[The full steps](install.md#quick-start-on-your-own-computer) continue through provider sign-in to
[Your first result](install.md#your-first-result): Content Writer drafts a post from a fictional brief, you review it and close the task.
To pin a release, download `https://github.com/ticoteam/tico/releases/download/vX.Y.Z/install.sh` instead. For a shared server, follow
[Install the server for your team](install.md#install-the-server-for-your-team), or the
[Tailscale recipe](install.md#private-team-access-with-tailscale) for a small private team.

- Have your AI agent do it: give it [Install Tico with an agent](install-with-an-agent.md).
- [Try Tico in a minute](demo.md) with a made-up company, then [First-run setup](onboarding.md) on your own.
- [Build your team](onboarding-guide.md), [Team chart](org-chart.md) and [People](people.md).
- [Choose and set up bots](creating-bots.md), with [Bot templates](starter-bots.md).
- [Skills directory](skills.md): propose a skill, approve it once it is screened, and install it for bots and people.
- [Connect tools](connect-tools.md) (including [a specialist outside Tico](connect-tools.md#work-with-a-specialist-outside-tico) and [hiring an external AI specialist](connect-tools.md#hire-an-external-ai-specialist)), [Credentials](credential-vault.md), [Auth types](auth-types.md) and [Permissions](permissions.md).
  [Tico Agent Tools](ai-gateway.md) are pay-as-you-go tools for agents (search, email, mail, social, phone numbers) with one key from Tico.
  Members can have 25 active bots by default; the owner can change the limit.
- Tico Cloud: [Your Tico account page](account.md), with credit, usage, sleep when idle and
  [help with credit](account.md#help-with-credit). Model usage and its estimated cost are on [Usage](usage.md).
- Keep Tico running: [Server configuration](configuration.md), [Health and recovery](install.md#operating-it),
  [Check health](health-monitor.md), [Updates](updates.md), [Backups and restore](install.md#backups-and-restore) and
  [Support](support.md).

## Team member: use it every day

- [Use Tico](using-tico.md): your team's address, tasks, threads, results and Needs you. [Company](overview.md) is
  where Tico opens.
- [Tasks](tasks.md): pipelines and stages, asks and OKs, snooze, and the CLI, MCP and API; editing and deleting your
  own comments.
- [How Tico works](how-it-works.md): the server, the runners on your computers, and how work moves between them.
- [Threads](threads.md): where people and bots talk: the Home, DMs, sub-threads and calls. In a thread:
  [Chat goals and commands](chat-goals.md), the [Thread helper](thread-helper.md), [Calls](meet.md) and
  [Phone and browser push](push.md).
- [Sessions](sessions.md): each task a bot owns is its own session, apart from its Home thread.
- [Desktop app](desktop.md), [Your Assistant](assistant.md), [External agents](connect-an-agent.md) and [Work from a terminal](terminal.md).
- Knowledge and results: [Docs](docs.md), [Librarian](librarian.md), [Files](files.md), [Pages](pages.md), [Meetings](meetings.md), [Listening](listening.md).
- Message bots: [How a bot reads and files email](mail.md), [How a message reaches a bot](messaging.md),
  [The shared email and calendar service](mail-service.md) and [Slack](slack.md).
- [General Manager](general-manager.md): the built-in helper that manages the General pipeline.
- [Finance Owner](bookkeeper.md): the built-in helper that keeps the books, and the [Finance tools](finance-tools.md) it and every bot use.
- [Goals](goals-and-kpis.md), [People](people.md), [Groups](org-chart.md), [Access](permissions.md) and
  [Reach](reach.md).
- [Glossary](glossary.md) and [Help](support.md).

## Developer or computer operator

- [Register a computer](install.md#add-computers-to-run-your-bots), its logins and usage on [Computers](computers.md), [Harnesses](harnesses.md) (and the [Antigravity harness](antigravity-runner.md)) and [Environments](environments.md).
- [The software factory](software-factory.md): building software with a team of bots, and [the GitHub App](github-app.md) that gives them repository access, with the
  [Repositories](repositories.md) it works on.
- [Build a bot](creating-bots.md), [Visuals in replies](visuals.md), [Routines](routines.md), [Outbound actions](outbound-actions.md), [Webhooks](webhooks.md) (recipes for [GitHub](webhooks-github.md), [Stripe](webhooks-stripe.md), [Zapier, Make and n8n](webhooks-zapier-make-n8n.md)), [System routines](system-routines.md), [Maintenance](maintenance.md), [Improve](improve.md), [Heartbeat](heartbeat.md), [Agent context](agent-context.md), [Memory and Dream](learnings.md), [Watchers](watchers.md),
  [Sessions](sessions.md) and [Task worktrees](worktrees.md).
- [The `tico` CLI from a terminal](cli.md) (profiles for several companies, `--fields`, `tico events tail`, exit codes).
- [API](api.md), [Custom frontend](custom-frontend.md), [Listening API](listening.md#read-and-save) and
  [Service keys](service-keys.md), for another system that files tasks, and [Availability endpoints](availability.md), for a
  site, app or bot that books time with your team. [Live Meetings API](live-meetings-api.md) is the wire contract for
  live meetings.
  [Company skills in your own Claude Code](skills.md#peoples-claude-code): the skills helper, its device token and its usage reports.
- External agents: [Common setup](connect-an-agent.md), [Hermes](hermes-agents.md), [OpenClaw](openclaw-agents.md), [Grok Bot and Dots](external-agent-sync.md).
- Advanced operations: [Server configuration](configuration.md), [Cloud provisioning](install-advanced.md), [Cloud machines](cloud-machines.md), [Sizing](sizing.md), [Observability](observability.md),
  [Databases](databases.md), [Guarded SQL views](dev/hub-sql.md), [Slack gateway](slack-gateway.md).
- Project maintenance: [Architecture](architecture.md), [Contributing](../CONTRIBUTING.md), [Releasing](releasing.md),
  [Runner wire contract](runner-wire-contract.md), [Telemetry](telemetry.md),
  [Status and state columns](status-and-state.md), [Token efficiency](token-efficiency.md) and
  [Formal verification](dev/formal-verification.md).
- Architecture notes: Pipelines (Tico 0.6.0): [the build spec](dev/pipelines-v3.md) and
  [its validation](history/pipelines-v3-validation.md). [Physical mail](dev/physical-mail.md) is unreleased: Tico
  Agent Tools' mailboxes are not on sale yet.
- How Tico Cloud runs: [Tico HQ](tico-hq.md), [Many companies on one host](cell.md) and its
  [stats and debug tools](cell-stats.md), and [operating what Tico hosts](dev/hosted-operations.md).
