# Tico

**The open-source operating system for a team of humans and AI agents.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/ticoteam/tico)](https://github.com/ticoteam/tico/releases/latest)
[![Discussions](https://img.shields.io/github/discussions/ticoteam/tico)](https://github.com/ticoteam/tico/discussions)

[Website](https://tico.dev) · [Download](https://tico.dev/download) · [Docs](docs/README.md) · [Tico Cloud](https://tico.dev) · [Discussions](https://github.com/ticoteam/tico/discussions)

![Tico Company overview in the Acme Lights demo](docs/images/company-overview.png)

*(The app refers to AI teammates as agents; older docs and the [glossary](docs/glossary.md) also call them bots.)*

## What Tico does

- **Shared workspace for humans and agents.** File work, answer questions, review drafts, and approve actions in one web or desktop app.
- **Agents run on your computers.** Each agent runs inside its own git repository (`bot-<slug>`) on your Mac, Linux box, or cloud machine.
- **Bring your own subscriptions or keys.** Agents run on your Claude, ChatGPT, or Codex subscriptions—or your own API keys—without sharing them with a third-party server.
- **One small, self-hosted server.** FastAPI + SQLite + Litestream backups in Docker. The server never runs an agent or a model CLI.

## Quick start

### Tico Cloud

Start at [tico.dev](https://tico.dev) with **$5 free starting credit** and **no monthly subscription**—pure pay-as-you-go credits ($20 top-ups or optional auto-recharge). Connect your own Claude or ChatGPT subscription during setup so model calls run on your plan, or use the Tico AI Gateway.

### Desktop app

Download the signed app for macOS (Apple Silicon), Windows, or Linux at [tico.dev/download](https://tico.dev/download). One app connects to Tico Cloud or any self-hosted server, with native notifications and automatic updates ([docs/desktop.md](docs/desktop.md)).

### Self-host on this computer

On a Mac (with Docker running) or Linux, with no domain and no sign-in setup:

```bash
curl -fsSL https://tico.dev/install.sh -o install.sh && sh install.sh --local --owner-email you@example.com
```

*(Redirects to the latest GitHub release and verifies checksums; pin a version with `https://github.com/ticoteam/tico/releases/download/vX.Y.Z/install.sh`.)*

This starts the server and a computer that runs your bots (`--no-runner` leaves that out). Open the sign-in link the installer prints (`http://127.0.0.1:8765`) and follow the setup chat to connect Claude, ChatGPT, Gemini or an API key; no Tico account is needed. `--offline` turns off Tico Support and the anonymous install count. See [docs/install.md](docs/install.md) for adding a domain, sign-in and more computers later.

### Just looking?

Launch a fictional Acme Lights demo on localhost with no setup (agents do not run and nothing leaves your computer):

```bash
docker run --rm -p 127.0.0.1:8765:8765 ghcr.io/ticoteam/tico:latest demo
```

See [docs/demo.md](docs/demo.md).

## How it works

- **Server (`backend/`):** A single Docker install stores tasks, threads, docs, automations, files, and permissions ([architecture](docs/architecture.md), [how it works](docs/how-it-works.md)). Optional server-side decisions route to your configured decision model (Tico AI Gateway, TypeSafe, or your own OpenAI, Anthropic, Gemini, xAI, or OpenRouter key).
- **Runners (`runner-rs/`):** A native Rust runner on macOS or Linux joins with a one-time code, leases one run at a time over HTTPS, and executes inside each agent's own git repository.
- **Harnesses & auth:** Claude Code, Codex, Antigravity, or a multi-provider harness—each agent picks one ([harnesses](docs/harnesses.md)). Humans sign in with built-in Google/Microsoft OIDC, Cloudflare Access, or AWS ALB ([sign-in options](docs/environments.md#sign-in-options)). GitHub access uses a per-team GitHub App scoped per repository ([github-app](docs/github-app.md)).

## Features

- **Tasks & pipelines** — stages, clear turn ownership, tags, checklists, and requester-closed completion ([docs/tasks.md](docs/tasks.md))
- **Threads, DMs & Slack** — shared conversations, triage, and outbound rules ([docs/threads.md](docs/threads.md), [docs/slack.md](docs/slack.md))
- **Docs & Librarian** — versioned internal docs with optimistic locks, search, and cited answers ([docs/docs.md](docs/docs.md), [docs/librarian.md](docs/librarian.md))
- **Approvals & permissions** — scoped access per agent and explicit approval gates ([docs/permissions.md](docs/permissions.md))
- **Credential vault** — encrypted secrets with optional AWS KMS ([docs/credential-vault.md](docs/credential-vault.md))
- **External agents via MCP** — connect Claude, Cursor, Codex, or any MCP client ([docs/connect-an-agent.md](docs/connect-an-agent.md))
- **CLI & API v2** — scriptable `tico` CLI and REST API ([docs/cli.md](docs/cli.md), [docs/api.md](docs/api.md))
- **Meetings & mail** — call transcripts, shared mailboxes, and calendars ([docs/meetings.md](docs/meetings.md), [docs/mail.md](docs/mail.md))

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

It installs Docker if needed, downloads and verifies the release bundle, and runs the interactive setup wizard (HTTPS via Caddy or Cloudflare Tunnel, plus Google/Microsoft OIDC). See [docs/install.md](docs/install.md), [docs/sizing.md](docs/sizing.md), and [docs/configuration.md](docs/configuration.md).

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

```bash
scripts/dev_setup.sh
.venv/bin/python -m pytest -q
cd web && npx vitest run
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for testing, coding conventions, and the DCO sign-off (`git commit -s`), and [docs/desktop.md](docs/desktop.md#developing-the-desktop-app) for desktop app dev commands. Never commit credentials or real team data—use the fictional team Acme (`acme.example`).

## Community & security

- Questions & ideas: [GitHub Discussions](https://github.com/ticoteam/tico/discussions)
- Bug reports: [GitHub Issues](https://github.com/ticoteam/tico/issues/new/choose)
- Security vulnerabilities: [SECURITY.md](SECURITY.md)
- Code of conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## Privacy

Tico counts installs anonymously (no names, no content) with the update check. Turn it off in **Settings > General > Privacy**, with `TICO_TELEMETRY=off`, or with `DO_NOT_TRACK=1`. Details: [PRIVACY.md](PRIVACY.md).

## License

Apache License, Version 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
