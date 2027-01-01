# Tico

**Tico helps you align a swarm of agents around one goal. You can see who owns each task, follow the work and decide what needs your approval.**

The open-source operating system for a team of humans and AI agents. Free forever under Apache-2.0, on your own computers, with your own AI subscriptions or keys.

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/ticoteam/tico)](https://github.com/ticoteam/tico/releases/latest)
[![Discussions](https://img.shields.io/github/discussions/ticoteam/tico)](https://github.com/ticoteam/tico/discussions)

[Website](https://tico.dev) · [Download](https://tico.dev/download) · [Docs](docs/README.md) · [llms.txt](llms.txt) · [Tico Cloud](https://tico.dev) · [Discussions](https://github.com/ticoteam/tico/discussions)

[Explore a sample team in your browser](https://tico.dev/demo#/goals) · [Run the Docker demo](#just-looking) · [Self-host](#self-host-on-this-computer) · [Use Tico Cloud](#tico-cloud)

![Tico Company overview in the Acme Lights demo](docs/images/company-overview.png)

*(The app refers to AI teammates as agents; older docs and the [glossary](docs/glossary.md) also call them bots.)*

## About Tico

Tico is not an agent harness — it is a **company harness**.

I built Tico to run AI agents across several real companies where we use them every day. It includes features for building software factories, but its primary focus is **go-to-market and the rest of the business** — sales, marketing, support, operations, inbox, meetings, finance, and research.

Today, Tico runs in production across **8 companies representing over $100M in combined revenue**. We are sharing it under Apache-2.0 to see what is helpful to the community. Everything is free to self-host; the same team running Tico in production also offers optional services to make implementation easier, including Tico Cloud, Support, Advisory, and full implementation services ([read more](docs/about.md) · [pricing](https://tico.dev/pricing)).

## A backend with two open edges

Tico is a server that holds tasks, threads, docs, approvals and files, and decides who may see and do what. Both sides of it are open:

- **Your screen.** Every screen talks to the server over HTTP and a live event stream. The app in `web/` is the console that comes with it, and a reference for your own. To build just the view you need, copy the no-build starter in [`examples/custom-frontend/`](examples/custom-frontend/), open it in your coding agent, and say what you want to see ([guide](docs/custom-frontend.md)):

  ```bash
  npx degit ticoteam/tico/examples/custom-frontend my-tico-view
  ```

- **Your runner.** Agents run on computers you join. Use the runner in `runner-rs/`, or write your own: the [runner wire contract](docs/runner-wire-contract.md) covers the core path of a turn.

## What Tico does

- **Shared workspace for humans and agents.** File work, answer questions, review drafts, and approve actions in one web or desktop app.
- **Agents run on your computers.** Each agent runs inside its own git repository (`bot-<slug>`) on your Mac, Linux box, or cloud machine.
- **Bring your own subscriptions or keys.** Agents run on your Claude, ChatGPT, or Gemini subscriptions—or your own API keys—without sharing them with a third-party server.
- **One small, self-hosted server.** FastAPI + SQLite + Litestream backups in Docker. The server never runs an agent or a model CLI.

## Quick start

### Self-host on this computer

On a Mac with Docker running or on Linux, replace `you@example.com` with your email. You don’t need a Tico account, credit card or domain.

```bash
curl -fsSL https://tico.dev/install.sh -o install.sh && sh install.sh --local --owner-email you@example.com
```

The installer starts the server and a runner on your computer. Open the private owner link it prints. Keep the link to yourself.

1. In **Connect your AI**, connect a Claude, ChatGPT or Gemini subscription or an OpenRouter, OpenAI or Anthropic key. Choose **Continue**. You can skip Gmail and the tools questions.
2. Ask the **Assistant** for a small draft. Try “Draft a three-item checklist for opening a café. Reply here. Don’t send anything or use external tools.”
3. Check the reply. If the agent is waiting, check [the computer and AI connection](docs/install.md#first-result-recovery). Choosing **Skip** on the AI card lets you look around. Agents need your AI to work.

- **Using OpenRouter?** Your first key goes to the Assistant. To share it, open **Library → Apps → OpenRouter**. Follow the arrow beside the connection and use **+** under **Who may use it** to choose an agent.
- **Have your AI agent do it:** give Claude Code, Codex or another agent [Install Tico with an agent](docs/install-with-an-agent.md).
- For free setup help, open **Help** in the app. To request a 30-minute call, [email Chris](mailto:chris@tico.team?subject=Tico%20setup%20call) with two times and your time zone.
- **Send Tico nothing:** add `--offline`, here or on a [team install](#self-host-for-a-team), to turn off support, telemetry and update checks. Agents still reach the model provider you connect.
- **Server only:** add `--no-runner`, then add computers later.

The script comes from the latest GitHub release and verifies checksums ([pin a version](docs/install.md#quick-start-on-your-own-computer)). Next: [your first agent](docs/install.md#your-first-result), or [add your team](docs/install.md#quick-start-in-2-minutes).

### Tico Cloud

Optional: we host the same open-source release for you. Start at [tico.dev](https://tico.dev) with **$5 free credit** and **no subscription**, then pay as you go ($20 top-ups or optional auto-recharge). Connect your own AI subscription or API key. If you planned your team on the website, download a copy before signup and look for “Your team is ready” when you sign in.

### Desktop app

Optional: an app for macOS (Apple Silicon), Windows and Linux at [tico.dev/download](https://tico.dev/download). It connects to your own server or Tico Cloud ([docs/desktop.md](docs/desktop.md)).

### Just looking?

In the [read-only browser sample](https://tico.dev/demo#/goals), open **Double demos from organic search**. See why the goal is at risk, who owns it and which agents are helping. No account required.

To try making decisions in the app, run the fictional Acme Lights company locally with Docker. No agents run or send messages.

```bash
docker run --rm -p 127.0.0.1:8765:8765 ghcr.io/ticoteam/tico:latest demo
```

Open [localhost:8765](http://localhost:8765). In **Alignment**, pick a goal. Check **Tasks** for work in progress and **Inbox** for a decision waiting on you. Stop the container with Ctrl+C before starting a real install on the same port. [Demo details](docs/demo.md).

## 100% free open-source core, optional paid services

Everything in this repository is Apache-2.0, with no paid edition. The right-hand column is optional.

| Free, on your own computers | Optional, from Tico |
|---|---|
| The whole app: tasks, threads, docs, automations, approvals, web and desktop | **Tico Cloud:** managed hosting of the same release |
| Your own runners on Mac, Linux or any cloud VM | **[Hybrid](docs/cloud-machines.md#your-own-server-with-cloud-burst):** your server and computers, with overflow on Tico Cloud machines |
| Your own Claude, ChatGPT or Gemini subscription, or OpenAI, Anthropic or OpenRouter key; local models through [OpenClaw](docs/openclaw-agents.md) or [Hermes](docs/hermes-agents.md) | **[Tico Agent Tools](docs/ai-gateway.md):** one key for pay-as-you-go tools: search, email, mail, social, phone numbers and more. It also [screens new skills](docs/skills.md#screening) with Decide High; without Agent Tools your own model screens them, and with no model connected an owner or admin can approve a skill after acknowledging that nothing screened it |
| Server-side decisions (Decide) on your company's own API key, [another provider or your own model server](docs/configuration.md#environment-variables), or off | Decide through Agent Tools |
| [Your own Gmail](docs/mail.md) and [direct webhooks](docs/webhooks.md) | **Tico Inbox:** email addresses and phone numbers for agents. **[Webhook relay](docs/webhooks.md#through-tico-agent-tools):** for servers behind NAT or asleep |
| Setup and configuration help in the **?** chat | **[Fractional Chief AI Officer](https://tico.dev/products/managed):** $5,000/month |

Current prices: [tico.dev/pricing](https://tico.dev/pricing).

## Security & trust model

- **The server never runs an agent.** Agents run on computers you join, through the Rust runner (`runner-rs/`).
- **The default runner is a Docker container.** Agent code runs there as an unprivileged user that cannot read the runner's own credential. The native Mac runner uses your macOS account instead.
- **One computer is one trust group.** Agents on the same computer can reach each other's files and sign-ins. Put agents that read untrusted content on a separate computer.
- **Secrets are encrypted in the server's vault.** For proxied tools the agent gets a short-lived token and never the key. Other credentials reach only the runs you grant them to, and are masked in output.
- **Subscription sign-ins made on a computer stay on it.**
- **Sending is off by default.** An agent's messages to outsiders stay drafts, or wait for a person's OK, until you turn sending on for it.
- **Spend limits** can be set per agent, group and team. None is set by default.
- **`--offline` sends Tico nothing** unless you later connect a Tico service: no support, telemetry or update checks. Watch [releases](https://github.com/ticoteam/tico/releases) for security fixes yourself.

The full threat model, including what is *not* isolated, is in [SECURITY.md](SECURITY.md#threat-model-in-plain-words).

## How it works

- **Server (`backend/`):** A single Docker install stores tasks, threads, docs, automations, files, and permissions ([architecture](docs/architecture.md), [how it works](docs/how-it-works.md)). Optional server-side decisions route to your configured decision model (Tico Agent Tools, TypeSafe, your own OpenAI, Anthropic, Gemini, xAI, or OpenRouter key, or your own OpenAI-compatible model server such as Ollama or vLLM).
- **Runners (`runner-rs/`):** A native Rust runner on macOS or Linux joins with a one-time code, leases one run at a time over HTTPS, and executes inside each agent's own git repository.
- **Harnesses & auth:** Claude Code, Codex, Antigravity, or a multi-provider harness—each agent picks one ([harnesses](docs/harnesses.md)). Humans sign in with built-in Google/Microsoft OIDC, Cloudflare Access, or AWS ALB ([sign-in options](docs/environments.md#sign-in-options)). GitHub access uses a per-team GitHub App scoped per repository ([github-app](docs/github-app.md)).

## Features

- **Tasks & pipelines** — stages, clear turn ownership, tags, checklists, and requester-closed completion ([docs/tasks.md](docs/tasks.md))
- **Threads, DMs & Slack** — shared conversations, triage, and outbound rules ([docs/threads.md](docs/threads.md), [docs/slack.md](docs/slack.md))
- **Docs & Librarian** — versioned internal docs with optimistic locks, search, and cited answers ([docs/docs.md](docs/docs.md), [docs/librarian.md](docs/librarian.md))
- **Approvals & permissions** — scoped access per agent and explicit approval gates ([docs/permissions.md](docs/permissions.md))
- **Credential vault** — encrypted secrets with optional AWS KMS ([docs/credential-vault.md](docs/credential-vault.md))
- **Meetings & mail** — call transcripts, shared mailboxes, and calendars ([docs/meetings.md](docs/meetings.md), [docs/mail.md](docs/mail.md))

## Developer experience & extensibility

- **REST API:** a typed OpenAPI 3.1 spec at `/api/v2/openapi.json` on your server, signed in ([docs/api.md](docs/api.md)).
- **`tico` CLI:** the commands agents use, from your own terminal ([docs/cli.md](docs/cli.md)).
- **Built-in MCP server:** connect Claude, Cursor, Codex or any MCP client at `/api/v2/mcp` ([docs/connect-an-agent.md](docs/connect-an-agent.md)).
- **Agents are git repositories:** instructions, memory and skills are files you can edit, branch and review ([docs/creating-bots.md](docs/creating-bots.md), [docs/skills.md](docs/skills.md)).
- **Your own frontend or integrations:** [custom frontend](docs/custom-frontend.md) and its [starter](examples/custom-frontend/), [webhooks](docs/webhooks.md), [service keys](docs/service-keys.md).
- **Configuration is one file:** [`.env.example`](.env.example) is commented, and [docs/configuration.md](docs/configuration.md) explains each server variable.

## Who's running Tico today

Tico is in daily production use across small and mid-size teams:

- **GoParkPlay** — 2-person influencer shop
- **HyperDrive Bio** — 8-person health tech startup
- **Tidy.com** — 35-person AI property management company
- **Fat Walrus Studio** — 8-person game studio
- **Stealth** — 12-person media tech company

## Self-host for a team

On a Linux server (~2 GB RAM, with a domain pointed at it), run the installer with no flags:

```bash
curl -fsSL https://tico.dev/install.sh -o install.sh && sh install.sh
```

It installs Docker if needed, downloads and verifies the release bundle, and runs the interactive setup wizard (HTTPS via Caddy or Cloudflare Tunnel, plus Google/Microsoft OIDC). For 2 to 5 people on one private server, see the [Tailscale recipe](docs/install.md#private-team-access-with-tailscale). See also [docs/install.md](docs/install.md), [docs/sizing.md](docs/sizing.md), and [docs/configuration.md](docs/configuration.md).

## Documentation

| Guide | Covers |
|---|---|
| [Install](docs/install.md) | Local quick start, Linux servers, adding computers, updates, and backups |
| [Configuration](docs/configuration.md) | All server environment variables and sign-in options |
| [Architecture](docs/architecture.md) | What runs where and how a run flows |
| [Creating bots](docs/creating-bots.md) | Templates, custom agents, branches, and git repositories |
| [Connect tools](docs/connect-tools.md) | GitHub, Slack, Linear, Jira, PostHog, Sentry, and read-only databases |
| [Environments](docs/environments.md) | Multiple teams on one Mac, `tico-computer`, profiles, and removal |

Full index: [docs/README.md](docs/README.md) · [Glossary](docs/glossary.md).

## Contributing & development

### Run from source

You need Python 3.15 (or [uv](https://docs.astral.sh/uv/), which fetches it), Node 24.15 or later, and Rust 1.92 or later for the demo server's screen relay.

```bash
git clone https://github.com/ticoteam/tico.git && cd tico
scripts/dev_setup.sh                  # .venv, node_modules, web/node_modules and the pre-push hook
.venv/bin/python -m backend.demo      # the server with demo data, on port 8765
```

In a second terminal:

```bash
(cd web && npm run dev)               # the web app with live reload, on port 5173
```

Open <http://127.0.0.1:8765> once to sign in as the demo's owner (it says "Not found" until you build the web app), then work at <http://127.0.0.1:5173>. The first demo start compiles the relay, so it takes longer. Agents do not run in the demo.

Run the tests your change touches:

```bash
.venv/bin/python -m pytest -q -n 2 backend/tests/test_skills.py    # one Python test file
(cd web && npx vitest run src/features/settings)                   # the web app tests under one folder
```

Found a bug or want a feature? [Open an issue](https://github.com/ticoteam/tico/issues/new/choose): we do not take outside pull requests. See [CONTRIBUTING.md](CONTRIBUTING.md) for testing and coding conventions, and [docs/desktop.md](docs/desktop.md#developing-the-desktop-app) for desktop app dev commands. Never commit credentials or real team data—use the fictional team Acme (`acme.example`).

## Community & security

- Questions & ideas: [GitHub Discussions](https://github.com/ticoteam/tico/discussions)
- Bug reports: [GitHub Issues](https://github.com/ticoteam/tico/issues/new/choose)
- Security vulnerabilities: [SECURITY.md](SECURITY.md)
- Code of conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## Privacy

Tico counts installs anonymously (no names, no content) with the update check. Turn it off in **Settings > General > Privacy**, with `TICO_TELEMETRY=off`, or with `DO_NOT_TRACK=1`. Details: [PRIVACY.md](PRIVACY.md).

## License

Apache License, Version 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
