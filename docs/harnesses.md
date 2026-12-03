# Harnesses: the model CLIs a runner uses

A **harness** is the program a runner starts for a bot's run: Codex, Claude Code, Gemini CLI, Grok Build, Cursor Agent, GitHub Copilot, Muse Code, pi, or Antigravity (`agy`).
Tico does not ship them. Model CLIs release every few days and Tico has to work with many providers, so each runner
installs the harnesses its own bots need, keeps them current, and lets the owner pin one when a release misbehaves.

Where bots run: on a Mac (native runner) or on a Linux computer (the `tico-runner` Docker image). The server runs no bots
and holds no harness.

## Supported harnesses

| Harness | Manifest | Providers | Installed with | Signs in with |
|---|---|---|---|---|
| Codex | `runner-rs/harnesses/codex.toml` | OpenAI | npm `@openai/codex` | ChatGPT subscription (device code, from Settings) or `OPENAI_API_KEY` |
| Claude Code | `claude-code.toml` | Anthropic | npm `@anthropic-ai/claude-code` | Claude subscription (link and pasted code, from Settings), `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` |
| Gemini CLI | `gemini-cli.toml` | Google | npm `@google/gemini-cli` | `GEMINI_API_KEY` |
| Antigravity | `antigravity.toml` | Google | Its script from Google's updater manifest (sha512 checked) | The computer's Google account in `agy`, or an Antigravity plan through Connect, signed in per turn ([Antigravity](antigravity-runner.md)). Readiness checks the computer's sign-in with `agy models`; turns and Connect's check run `agy acp`. Tico's own tools as a stdio MCP server; the bot's own MCP servers only in a transport `agy` offers (none so far) |
| Grok Build | `grok.toml` | xAI | npm `@xai-official/grok` (xAI's own package) | Grok subscription (device code, from Settings) or `XAI_API_KEY` |
| Cursor Agent | `cursor-agent.toml` | Cursor | Cursor's install script, run with `HOME` inside the tools directory | Cursor subscription (browser link, from Settings) or `CURSOR_API_KEY` |
| GitHub Copilot | `copilot.toml` | GitHub | npm `@github/copilot` (GitHub's own package) | Each bot's own GitHub token in `COPILOT_GITHUB_TOKEN` |
| Muse Code | `muse-code.toml` | Meta | Meta's install script (`dev.meta.ai/install.sh`), run with `HOME` inside the tools directory | Meta account (device code, from Settings) or `META_API_KEY` |
| pi (catch-all) | `pi.toml` | DeepSeek, Kimi (Moonshot), Mistral, OpenRouter | npm `@earendil-works/pi-coding-agent` | `OPENROUTER_API_KEY` |

xAI has an official CLI (Grok Build, `docs.x.ai/build`; also an install script at `x.ai/cli/install.sh`), so xAI does
not go through the catch-all. Tico uses the npm package because it installs into a directory of our choosing and npm
checks the tarball's integrity hash; the script installs into `~/.grok`.

`runtime: cursor` was retired in v0.1.0. It is back as an
ordinary harness on the generic ACP host: `cursor-agent --model <model> --force --trust acp`, one process per bot, with
each thread an ACP session the next turn loads, so a restart resumes it. Cursor picks the model itself on `auto`
(`cursor-auto` in the model list, mapped by `[acp.models]`); a bot's config may name any other model Cursor offers.
Its ACP answers carry no token usage, so a Cursor turn reports none.
Cursor's installer only ever installs the newest release, so this harness follows `latest` and cannot be pinned to an
older version (Pin to this version pins the one installed).

GitHub Copilot is the first harness taken from the public ACP registry
(`cdn.agentclientprotocol.com/registry/v1/latest/registry.json`, entry `github-copilot-cli`), the list T3 Code drives
through one ACP driver. The registry gives the package and its command line, `copilot --acp`; the manifest adds
`--model` (`copilot-auto` is Copilot's own `auto`, mapped by `[acp.models]`; any other model the account offers passes
through) and `--no-auto-update` with `COPILOT_AUTO_UPDATE=false`, since the runner updates it. It runs on the generic
ACP host, one process per bot, each thread a session the next turn loads. Its ACP answers carry no token usage.
Each bot runs it in a Copilot home of its own (`COPILOT_HOME`, `copilot/<bot>` in the runner's state), so its sessions,
history, settings and MCP config are never another bot's or the operator's `~/.copilot`; `--disable-builtin-mcps` and
`--sync-session=off` keep GitHub's built-in MCP servers and the account's history out, and
`COPILOT_DISABLE_LOGIN_SHELL_ENV=1` keeps the runner user's login-shell exports out of its shell commands. It signs
in only with the bot's own GitHub token, a Credential granted to it as `COPILOT_GITHUB_TOKEN`, which Copilot reads
ahead of the `GH_TOKEN` and `GITHUB_TOKEN` a turn's GitHub grant sets and ahead of any stored login; there is no
shared `copilot login`, and readiness wants each Copilot bot's grant (`bot-key`). Other registry agents (Kimi Code, and the registry's own install of any
entry) are not wired yet.

Grok Build and Cursor Agent sign in from **Settings > Computers**, using **Add connection** for the
computer's login. Both offer **Sign out** and **Switch account**. Grok uses
[`grok login --device-auth`](https://docs.x.ai/build/cli/reference), then reads its scoped `~/.grok/auth.json`
store for sign-in state, including saved API-key logins (an empty store is signed out). A bot granted
`XAI_API_KEY` can run without a subscription store; an inherited operator key cannot sign in a separate default home.
Grok has no status command. Cursor uses
[`cursor-agent login`](https://cursor.com/docs/cli/reference/authentication) with `NO_OPEN_BROWSER=1`, and checks
`cursor-agent status`. Neither flow asks for a code to paste into Tico.

Cursor commands in Tico, its ACP agent included, use `AGENT_CLI_CREDENTIAL_STORE=file`, its supported
[file credential mode](https://cursor.com/docs/release-notes), so the computer's default login home and switches have separate
credentials on macOS too. The CLI stores these in `~/.config/cursor/auth.json` on Linux or `~/.cursor/auth.json`
on macOS. An existing macOS Keychain login needs a fresh sign-in from Tico; its Keychain entry is untouched.
A configured `default_profile` uses its own `HOME` and drops inherited config-path overrides. A computer login using a custom
auth folder can still sign in and out; Switch account refuses that layout before starting, so it cannot overwrite
an account outside the switch's private folder. Sign out and sign in instead, or configure a separate computer login home.

Muse Code is Meta's coding CLI (`muse`). Its runtime is `musecode`, because `muse` already names the Muse app synced
in as an external agent. `runner-rs/src/hosts/musecode.rs` runs `muse exec --json --yolo` once per run with the prompt in a
file (the CLI takes no prompt on stdin) and `--session-id <uuid>`: Tico makes the id, the first run creates the
session and every later run with the same id continues it, so a restart resumes it. The hub and a bot's remote MCP
servers are set for that run only (`-c mcp_servers.<name>=...`), with secrets left as `${VAR}` in the run's
environment. Muse's default for such a server is required: one that cannot start ends the run. So on Muse Code 1.4.25
or later (the version the readiness check last read; a check that reads nothing turns it off again) the hub is `"mode": "optional"`, as T3 Code marks its own server,
and a hub server that cannot start leaves the run without Tico's tools instead of failing it; an older release refuses
the key, so it keeps the default. Every run sets `MUSE_NO_AUTO_UPDATE=1` so the launcher does not update itself; the runner updates it.
Muse also loads every MCP server in its own `settings.json` and refuses to switch those off per run, so bot runs
never use the operator's `~/.config/muse`: they run with `XDG_CONFIG_HOME` set to a Muse folder of Tico's own (a
subscription profile's `musecode/`, else the runner's host state), and any servers in it are removed before each
run. A bot run gets only the hub, its bot.yaml servers and the repository's own MCP config. Its sessions (and each session's
lock and log) go to a data folder of Tico's own as well, `XDG_DATA_HOME` beside that config folder (`musecode/data`
in the runner's host state, or `musecode/profiles/<profile>/data` there for a subscription profile, outside every
folder handed to the bot user), never `~/.local/share/muse`: on a computer that runs
bots as their own user, that folder may belong to another user. If the data folder is there but the bot user can't
write it, readiness shows Muse Code as not ready and names the folder: Settings > Computers marks the Muse Code line
and says which folder, without asking for a sign-in, since signing in again does not fix it.
The download is about 340 MB. The sign-in is `muse/auth.json` in that folder (sign in from Settings; a
profile signs in to its own); `META_API_KEY` wins over it, and a computer-wide key reaches the run. The CLI has no
sign-in status command, so readiness checks for its saved Meta credential: an API key or Meta-account token in
that file. Every Muse process Tico starts sets `TBH_CREDENTIAL_BACKEND=file`, so the login stays in that file on a Mac
too; Muse's default there keeps the token in the login Keychain, outside the config files that Switch account moves
into place and Cancel keeps. A saved login that points at the Keychain (from before this setting) shows as not
ready, asking for a sign-in from Tico; Tico never reads or changes that Keychain item. Sign out runs `muse logout`;
Switch account signs in to a temporary config folder and replaces the saved login only after success,
for the computer's login. Canceling keeps the old login. The runner retains the same protection for
legacy named profiles, which Settings no longer lists.
Version checks and sign-ins also set
`MUSE_NO_AUTO_UPDATE=1` and `TBH_CREDENTIAL_BACKEND=file` (the manifest's `[env]`).
Meta's install script only installs the newest release, so this harness follows `latest` like Cursor's.
Meta's Llama models stay on pi through OpenRouter (`llama-4-maverick`, no longer recommended).

### Why pi is the catch-all

Providers with no CLI of their own (DeepSeek, Kimi, Llama, Mistral, and whatever comes next) share one harness that
takes an API key. Candidates:

- **pi** (already a Tico host, `runner-rs/src/hosts/pi.rs`): a long-lived process driven over JSON on stdin and stdout
  (`pi --mode rpc`), a JSON event stream Tico already parses, resumable sessions, read/bash/edit/write/grep tools, MCP servers (the bot
  reaches Tico through the hub MCP server and the `tico` CLI over bash), no permission prompts, an npm package, and keys
  for many providers by environment variable. Tico reaches every model through OpenRouter, so one key covers all of them.
- **OpenCode**: also capable and widely used, with a large provider list, but it would need a new host adapter and its
  own event format, and ships a per-platform native binary. Nothing in a headless run needs what it adds.
- **aider**: edits a git repository well, but it is a chat-driven editor, not an agent with a shell; a bot's run
  (read the repo, call Tico, run tests, commit) does not fit.

A pi turn gets the same MCP servers as a Claude Code or Codex turn (the hub, the bot's bot.yaml servers and the
repository's `.mcp.json`), in the turn's `mcp.json` under its agent folder (`PI_CODING_AGENT_DIR`: `runtime/pi-agent/<bot>`,
or the turn's own folder for a Tico model). The file is written atomically per turn. pi takes streamable HTTP only, so an
SSE server is named as not passed. Every server is `exposure: deferred` and the turn's `--tools` names `tool_search`
and no `mcp__` entry: pi 1.5 declares an MCP tool only when `--tools` names it, and naming every hub tool would add about
95k tokens to each request. So no MCP tool is declared before the model searches; `tool_search` loads the matches for the
next request and they stay declared while the same pi process serves the conversation. When Tico starts pi again on
that session (after 15 idle minutes, a turn that starts differently, a full pool of kept processes, or a runner restart), pi drops the loaded tools at resume and the
model must search again: a direct call to one of them answers "not found". The hub server carries a one-line `description`, which
lists it in pi's system prompt and ranks its tools in a search. Secrets stay `${VAR}`, and each
stdio server's environment names the Gateway key empty so it never inherits it. Built-in MCP arrived in pi 0.99.0
(2026-09-29); the runner installs the latest pi, but an older pi would ignore `mcp.json` without an error.

**Compact at** applies to Claude Code and Codex turns. Codex gets it as `model_auto_compact_token_limit`. Claude Code gets
it as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, its auto-compact window, which it reads ahead of its own settings
(`hosts/claude.rs` `turn_env`, the 1M models included); Claude compacts a little before that size (the window less its
summary buffer) and keeps it within its own 100k to 1M range and the model's window. A turn that carries no Compact at
leaves Claude Code its own default.

One `claude -p` process serves a conversation's turns (`persistent_session`), as T3 Code keeps its Claude query: the
next message is the next stream-json user message on the same stdin, so the turn skips Claude's start and session load.
After a turn that completed, the runner's session keeper
(`keeper.rs`) holds the process, with stdin open, `HUB_TOKEN` read from a token file of its own (`tico-file:`, blanked
between attempts and before it is stopped), and nothing reading what it says. It stops it after 2 minutes unused, when
the runner stops, or when the thread's next turn would start it differently: another model or effort, a changed
environment or granted secret, a hub token where there was none, MCP servers, folder (a copy made again at the same
path is another), background wait, or plan and the revision of its sign-in, so a reconnected or refreshed login starts
Claude again (`fingerprint` in `hosts/claude.rs`); that one has stopped before the new one starts. This is decided once,
as the turn takes the process and before it is lent a token (`reuse`): a process that has gone, whose login home's
sign-in file is no longer the one Claude started on (read as a plain, bounded file, never through a link or a pipe), or
that runs anything beyond what it ran when it said it was up is stopped then, and the turn starts Claude with
`--resume`. So is one whose session's transcript gained messages after the last one it emitted that it never emitted
(a person's `claude --resume` of the bot's session in a terminal, which the bot's next turn would otherwise fork or
write over), and one whose `claude` now resolves to another program (an update swapped it), as T3 Code's adapter
checks both before it reuses a live process. Unlike T3 Code, a transcript check that cannot tell also stops it: no
transcript found or read, or none of the process's own messages in the transcript's last 32 MiB (a terminal may have
added more than that). Once the message is queued, a kept process that dies is a crash: the
turn fails and nothing is sent again.
A kept Claude that names another session than the thread's before or in its echo of the message fails the turn and is
stopped. A turn routed through a plan exit, one with a credential file, one that leaves any process under Claude beyond
what it ran when it said it was up (or whose process table cannot be read whole), one a person's Stop or a drain
ended, one whose Claude did not echo the prompt by the id it was written with, and one whose Claude said
something before that echo are never kept. The process check is best effort: a job one of Claude's own helpers starts
after it runs as the same bot on the same thread. Nor is a turn with a
granted tool reached through the hub's tool proxy: its token is each attempt's own, so every turn starts Claude cold
until the proxy has a token that can be handed over between attempts. Nor is a turn that ends with background work
running: it ends only once that work has, or on its wait with Claude killed, so the keeper's 4-hour hold for background
work does not apply to Claude. A full Claude login's turn home stays while its process runs and gets each new token, as
every home of that plan does (`model_subscriptions.rs` `keep_home`). Without the keeper a turn's stdin closes once it is over and
Claude exits.

A Stop goes as T3 Code's `interruptTurn`: the interrupt request, then Claude's stdin is closed once it answers, so
nothing the stopped turn left half done, such as queued input or a subagent, reaches the next turn. If the turn has not
ended 10 seconds after the stop (`INTERRUPT_GRACE`), Claude's stdin is closed and its process group gets SIGTERM, then
SIGKILL 10 seconds later (`STOP_TIMEOUT`); at once when its token could not be blanked. Each cold `--resume` of a
thread's own session reads the end of its transcript first (`resume_from`): when it ends on the "[Request interrupted
by user]" rows a stop leaves and the message before them is a finished answer (assistant text, no tool call), Claude
is started with `--resume-session-at` that answer, as T3 Code's `claudeResumeSessionAt`. Otherwise the stop rows stay:
cut back to the stopped prompt, a tool result or a tool call, Claude Code sends that as pending work with the next
message. Unlike T3 Code, a turn never gets `CLAUDE_CODE_RESUME_INTERRUPTED_TURN` or `CLAUDE_CODE_RESUME_REASON` (they
are removed from what it inherits): Claude would re-run the cut-off turn by itself before the new message, and the
runner would take that answer for the new message's.

A Claude turn follows T3 Code's Claude adapter (github.com/pingdotgg/t3code, read at b3b67b31860d on 28 Nov 2026) in
these small things, and differs on purpose in one:
- **Session name.** A new or forked session is started with `--name "Tico <bot>"` on a Claude Code that has the flag
  (2.1.76 and later, read from its own version line), so Claude Code never makes its own request to title the
  session. T3 Code passes the thread's title for the same reason. Tico passes the bot's name, not the task's title,
  because a command line can be read by any user on the computer and a task title can be private. A resumed session
  keeps the name it has. Started the way Tico starts it (`claude -p`, no Agent SDK), Claude Code 2.1.332 made no title
  request either way when checked against a stand-in API; that rests on a switch Anthropic can change, so the name is
  passed anyway. The flags gated by version (`--name`, `--effort`, `--thinking-display`, steering) are read once per
  file: a Claude Code updated or rolled back at the same path is a different file (path, inode, size and times), so
  its version is read again before the next turn rather than taken from the last probe.
- **Version check.** `claude --version` gets 20 seconds to answer, in the readiness probe and at a turn's first start
  (`VERSION_WAIT` in `hosts/claude.rs`), as T3 Code gives it. A slow start read as no version would turn steering,
  `--effort` and `--name` off.
- **MCP tool-call limit.** The `tico` server in `--mcp-config` has a `timeout` of 65 minutes, as T3 Code gives its own
  server. For this stdio server that does two things on Claude Code 2.1.332: a quiet call (no answer, no progress) may
  wait 65 minutes instead of the 30-minute idle limit, and any call is cut at 65 minutes instead of the default
  wall-clock limit of about 28 hours. A bot's declared servers and the repository's `.mcp.json` keep their own.
- **Kept on purpose: another model or effort starts Claude again.** T3 Code changes them on the running query
  (`setModel`, `applyFlagSettings`). Tico stops the kept process and starts Claude with `--resume`, so the
  conversation is kept and only the start is lost. A bot's model and effort rarely change between two turns of one
  thread, and the keeper's one rule (start the same way or start again, `fingerprint`) stays whole; a live change would
  also need the case T3 Code handles where a failed change leaves the process on an unknown model.

**Compact at** applies to a pi turn: the turn's `settings.json` (in the same agent folder) sets pi's
`compaction.reserveTokens` to the model's context window less the bot's Compact at (`reserve_tokens` in `hosts/pi.rs`,
kept between pi's default 16,384 and a compaction point of 100,000). The Tico Gateway's models have a 200,000-token window,
so a Compact at of 250,000 or more compacts at 183,616 tokens there (200,000 less 16,384). No model outside the Gateway has a
window Tico knows yet (OpenRouter's, DeepSeek's, Moonshot's and Mistral's included), so those turns keep pi's own compaction
whatever the Compact at. pi's `compaction_end` with a
result is a compaction: the session's next turn is given the whole prompt. pi can compact between one turn's tool calls,
where Tico cannot put back what the turn left out, so that turn keeps what it was given until the next one.
`compact_first` and `/compact` send pi's RPC `compact`, which ends at its `compaction_end`.

One pi process serves a conversation's turns (`persistent_session`). The session id is the thread id, so a process that
starts again picks up the same session file. A turn is a `prompt` and ends at pi's `agent_settled`. After a turn that
completed, the runner keeps the process (`Pool` in `hosts/pi.rs`, as many as the runner's capacity, at least 8). It
stops it after 15 minutes unused, when the runner stops, or when its turn did not complete. pi reads `HUB_TOKEN` from a
token file of its own (`tico-file:`), which holds the running attempt's token and is blanked between attempts. A turn
that would start pi differently starts it again on the same session: a different model, a changed environment or granted
secret (a new GitHub token too), a different agent folder (MCP servers, Compact at). A new effort is pi's
`set_thinking_level`. A pi that exits fails its turn (`process_exit`); the next turn starts it again on the same
session. A message sent while a turn runs is pi's `steer` (`steer`): pi writes it in after the turn's current tool
calls, before its next model call. One steered in after the turn's last model call is sent as a new prompt within the
same turn. One pi had not yet read when the turn ended is taken back out of its queue and waits for the next turn. A
pi run as a leased turn user (a Tico model's turn on a Docker runner) is kept with that user and its Gateway relay, for
the same bot's next turn in the same conversation, which takes them back before it would lease a user of its own. The
relay keeps its URL and token and gets each attempt's key; between turns it refuses every call, and calls still open
when the turn ends are cut off. The token file and granted credential files are readable by that user only, and the
files sit at the same paths every attempt. A turn that finds every turn user busy stops the longest-idle kept pi and
takes its user. A kept pi's relay is stopped and its user cleaned and returned when the pi goes (idle, eviction, a
crash, a failed turn, the runner stopping); a pi started again for a changed start keeps both. A new GitHub token
(the runner and the server hand out a new one about every 15 minutes) still restarts it.

A Codex thread's `codex app-server` is kept between its turns in the runner's session keeper (`keeper.rs`), one process
per thread: after a turn that completed, or one a Stop or drain interrupted once Codex has ended it, the next message
is the next `turn/start` on the live thread, with no new process and no `thread/resume`. The hub still claims, starts
and completes every message; only the process is reused. The app-server reads `HUB_TOKEN` from a token file of its own
(`tico-file:`), blanked while it is kept and given the next turn's token once the hub has started that turn. It goes
after 2 minutes unused (up to 4 hours while a tool call or subagent a turn started still runs), when it exits, when the
runner stops, or when the next turn would start it differently: another model, environment, folder, MCP servers, config,
plan or sign-in (a new login revision too). Each turn's company skills are given to it as that turn resumes. A kept
process that has exited when the next turn would take it is dropped, and that turn starts cold: a process of its own
resumes the thread. One that dies after the turn took it is that turn's crash, as a turn's own process dying would be;
nothing is sent again. A ChatGPT plan's home made for the turn the process started in stays while the process does and
goes with it; a login Codex refreshes there during a later turn goes back to the hub at that turn's revision. A tool
call or subagent stays background work until it ends itself, and a subagent's calls are the turn's that spawned it. Its
stderr is the process's: a line may land in a later turn's diagnostics, scrubbed of every secret lent to the process
while it lives. Never kept: a fresh
stateless chat, a relationship or one-off thread, a voice call, a Model exit or Gateway relay, a leased turn user, a
fallback's turn, a process on a plan's home its turns share (a legacy `codex_login` file), or one whose MCP server
header names `HUB_TOKEN` (the token would sit in its config).

pi is the one that best fits a headless run in a git repository with the least new code. If it stops being
maintained, replacing the catch-all is a manifest and a host adapter, described below.

## How providers map to harnesses

The owner enables providers in **Settings > Providers** (`backend/providers.py`). Each provider names its runtime
(the host adapter) and its harness (the manifest). Enabling a provider offers its models; it does not install
anything. Each computer installs only:

- the harness of every bot assigned to it, and of each bot's fallback (`fallback.harness`);
- with no bot yet, the harness of the company's default model (`default_runtime` in `GET /api/v2/config`), so the
  first computer can be signed in before its first bot arrives;
- on a computer that isolates bot processes, the Gateway runtime selected by the company's models choice
  (`gateway_runtime` in the runner's `GET /api/v2/config`), so recommended starter turns can run before
  subscription sign-in. This also applies when automatic quota fallback is off. The owner can turn this
  optional install off; an explicit bot primary or fallback still makes its harness required;
- any harness the owner turned on for that computer (see [Choosing what a computer installs](#choosing-what-a-computer-installs)).

A runner whose team has no provider yet installs nothing and still joins and goes online.

A model with no CLI of its own has a row in `MODEL_CATALOG` with `runtime: "pi"` and an entry in
`runner-rs/src/hosts/pi.rs` `MODELS` that gives its OpenRouter id (for example `kimi-k3` is `moonshotai/kimi-k3`). Enabling
the `openrouter` provider offers every such model; enabling one vendor offers that vendor's models only.

### The Tico AI Gateway

The Gateway's picks (`tico-<level>[-fast][-<version>]`, level `xlow`, `low`, `medium`, `high` or `xhigh`, for example
`tico-medium` or `tico-high-fast-1.0`; `backend/gateway_tiers.py`) run on pi through Tico's own Gateway, not OpenRouter. The
catalog lists each tier at its current pinned version; any other id of the lineup (no version, an older version) resolves
on lookup, and pi's `models.json` names the turn's model for the run. An id from before this lineup (one with a
department, or the first lineup's) was rewritten once to its level's id and resolves as that id when it still arrives
(`gateway_tiers.new_id`). In Settings the Gateway is a harness / provider of its own ("Tico AI Gateway") whose Model control is
Level, Fast and Version, and the stored model is the id they make. Their provider, `tico`, is never ticked: it is on
exactly while the **Tico AI Gateway** connection in Settings > Providers has a key (`backend/gateway_connection.py`),
and OpenRouter's catch-all does not offer them. The key is the one Decide uses; the server's `TICO_GATEWAY_KEY` and
`TICO_GATEWAY_URL` win over a saved one and show as connected. A saved key is sealed and never read back, only a
preview of its first and last three characters. What the owner sees and does is in [Tico AI Gateway](ai-gateway.md).

No bot gets the key. For a bot on a Tico model, or whose own fallback is one, the runner fetches it
(`GET /api/v2/runner-gateway-credentials`, runner only) and starts a relay on 127.0.0.1 for that turn
(`runner-rs/src/gateway_relay.rs`); the turn gets the relay's URL and a token good for that turn's model calls only (a
pi kept between turns keeps both, closed between its turns), as
`TICOAI_GATEWAY_URL` and `TICOAI_GATEWAY_KEY`. pi reads them through a `tico` provider in the turn's own `models.json`
(OpenAI chat completions, streamed), in a directory removed when the turn ends. A runner hands out the key only when
it runs bot code as another user (Tico's Docker runner); elsewhere a Tico model's turn is refused once
(`not_isolated`, not retried) and a Tico fallback is left out. The server reads the Gateway's word on the key
(`<gateway>/key`) on save, on **Check now**, hourly, and when an owner opens the page (at most once a minute, since
the Gateway answers that six times a minute per key): the owner sees the 80% warning, **Gateway cap reached** and a
key the Gateway doesn't recognise (revoked or unknown, one plain message) in Settings and Health. A Gateway that
answers 404 (no chat endpoint yet, or a wrong URL) shows as **Not ready**.

The Gateway names every refusal with a code, the same on every endpoint (`error.code`, or a flat `error` from
decisions). pi's own retry is off for Tico models, so the server decides what happens next from the code, for a Tico model the bot runs on or names as its own fallback (an automatic fallback is never a Tico model). pi sends the bot's effort as `reasoning_effort`, its `max` as the Gateway's `xhigh`:

| Code | What the bot says | The run |
|---|---|---|
| `cap_reached` | Gateway cap reached | Waits until the next UTC month, whatever Retry-After says |
| `revoked_key`, `unknown_key` | The Tico AI Gateway key is not working | Waits for a new key |
| `rate_limited` | Tico AI Gateway rate limited | Waits the Gateway's Retry-After (an hour), never sooner |
| `unknown_model` | The Gateway doesn't offer this model, and the three it does | Saved for later, not retried |
| `unsupported_field`, `bad_request`, `upstream_refused` | Refused as sent, with the Gateway's message | Saved for later, not retried |
| `no_route` | No Tico route for this request | Saved for later, not retried |
| 404 | The Gateway doesn't serve Tico models at its URL yet | Saved for later, not retried |
| `upstream_unavailable` | Tico AI Gateway is unavailable, try again | Back in the queue if nothing ran, at most twice, the bot waiting 1 then 2 minutes first; then saved for later |

A reply the Gateway cuts off after it began streaming is posted as far as it got, with a note saying the Gateway cut
it off. Only codes are logged, never the key.

## Choosing a harness, model and effort

Bot settings, new bots, fallbacks and bulk model changes use three separate fields:
**Harness / provider**, then **Model**, then **Effort**. Model choices follow the selected harness
and the team's enabled providers; effort choices follow that model. For an existing bot's primary model, choose
all three and press **Apply** to confirm the change, which applies at once with a fresh session. Changing
a field alone does not switch the running bot. Cancel restores the saved selection. In the bot editor,
**Save bot** with a model picked but not applied opens the same confirmation; press **Change** to
save the bot and start the change, or **Cancel** to keep the editor open with "Model change not applied".
Everything else in the bot editor (fallback, task model, access, owners, computer, profile, run budget) is held until
**Save bot**, which saves it all together; a line above the button lists what is not saved yet. If something can't be
saved, the editor stays open with the reason.

A subscription quota response is a usage limit. The runner uses its configured fallback, or another
signed-in provider when automatic fallback is on. Without a fallback it keeps the work queued; an explicit
usage-window reset holds it until that time. **Try now** still lifts the hold after a person renews the plan.

The current OpenAI and Claude choices, reviewed 2026-11-17, are:

| Harness | Model | Model ID | Released |
|---|---|---|---|
| Claude Code (Anthropic) | Opus 5.5 | `claude-opus-5-5` | 2026-09-22 |
| Claude Code (Anthropic) | Sonnet 5.5 | `claude-sonnet-5-5` | 2026-09-28 |
| Claude Code (Anthropic) | Fable 5.2 | `claude-fable-5-2` | 2026-11-09 |
| Claude Code (Anthropic) | Haiku 5.5 | `claude-haiku-5-5` | 2026-10-07 |
| Codex (OpenAI) | Sol 6.2 | `gpt-6.2-sol` | 2026-11-17 |
| Codex (OpenAI) | Astra 6.2 | `gpt-6.2-astra` | 2026-11-17 |
| Codex (OpenAI) | Luna 6 | `gpt-6-luna` | 2026-09-22 |

Release dates: [Claude release notes](https://platform.claude.com/docs/en/release-notes/overview)
and [OpenAI changelog](https://developers.openai.com/api/docs/changelog).
The offered effort levels are low, medium, high, xhigh and max, supported by the existing runner
adapters and documented for [Claude](https://platform.claude.com/docs/en/build-with-claude/effort),
[Sol 6.2](https://developers.openai.com/api/docs/models/gpt-6.2-sol),
[Astra 6.2](https://developers.openai.com/api/docs/models/gpt-6.2-astra) (Sol 6.2 and Astra 6.2 also take ultra) and
[Luna 6](https://developers.openai.com/api/docs/models/gpt-6-luna).
Astra 6, Sol 6, Sol 6.1, Fable 5.1 and Opus 5 remain readable for existing configurations but cannot be newly selected.
Terra 6.1 (`gpt-6.1-terra`) is offered on Codex with your own ChatGPT plan. The Tico AI Gateway does not offer it.
No existing bot is migrated automatically.

Cursor Agent and Grok Build already have runner adapters (Grok's is the generic ACP host) and appear when their
providers are enabled.
Cursor currently offers Auto; its effort field says **Managed by harness** because the CLI has no
separate effort switch. Before adding named Cursor models, confirm their exact identifiers with
[`cursor-agent --list-models`](https://cursor.com/docs/cli/reference/parameters) on the relevant account.
Muse Code offers Muse Spark 1.3 (`muse-spark-1.3`, effort low to max, medium by default), Muse Wonder
(`muse-wonder-1.0`) and Muse Wonder Full (`muse-wonder-full-1.0`), both high by default. These are the ids Meta's
service accepts (checked with Muse Code 1.4.8 on 2026-10-14); `muse-wonder` and `muse-wonder-full` without the version
are refused.
Grok Build retains its catalog model and supported efforts through the
[existing CLI integration](https://docs.x.ai/build/overview). Selecting a harness does not enable
its provider, grant credentials or guarantee model access on a computer.

### Run a bot's tasks on another model

Use **Task model** for a bot's task sessions. Like every model picker it has **Harness**, **Model**, **Effort** and
**Compact** in one panel, and starts as **Same as bot**. An effort or window works without a task model of its own:
on **Same as bot**, tasks run on the bot's model at that effort, and the picker reads **Same as bot HIGH**. Chat
keeps the bot's own model, effort and **Compact at**.

1. Open **Settings > Bots** and click **Tasks** beside the bot's model.
2. In the row that opens, open **Task model**, choose the harness, model, effort and window, and click **Apply**.
   All of them save together.

**Effort** lists the efforts of the model that runs tasks: the task model, or the bot's own. **Default** comes
first: the model's own default effort or, on **Same as bot**, the bot's effort. **Compact** offers the **Compact at**
sizes. The **Tasks** mark gets an accent dot when any of them is set, and names a task effort or window of their own
(**Tasks · HIGH · 600k**). For example, you can keep a bot on Sonnet 5.5 and choose Haiku 5.5 for its tasks. You can
also set it in the bot editor, then click **Save bot**. Choosing **Same as bot** for the harness keeps the window and
sets the effort back to **Default**, and tasks are back to the bot's own settings only when model, effort and window
are all **Same as bot**. Changing the bot's own model leaves its task settings set; a bulk **Change model** for task
models keeps each bot's task window.

If a choice cannot be saved, the row or editor shows the reason. A saved task model that cannot run falls back
to the bot's own model, with the task context length and any task effort that model takes; the task history records why.
A task's own model ([Choosing the model a task runs on](tasks.md#choosing-the-model-a-task-runs-on)) falls back to the
bot's task model first, then to the bot's own model. A review or check subtask keeps its check model.

A bot whose **Task model** is not offered yet keeps that model, and its tasks still run on it, when you change its
window or save the same model again. Settings offers no other effort for such a model. A save that sends only an effort or a context length keeps the model too.
Choosing such a model for a bot that does not have it saved is refused.

#### A warning about a cheaper task model

A bot that has asked a person to OK something on a task, or holds a tool grant that can write beyond its
own repository, can show a warning under **Task model**. The warning compares models from the same provider
using their listed output prices. Another provider's model, or one without a listed price, is not judged.

For example: "This bot sends messages for you. Haiku 5.5 is a cheaper model than its own Sonnet 5.5, and
may word things badly." The warning names the risk and still lets you save. Tasks still run on that model;
the run note and task history say it ran "below the minimum for this bot". The warning updates when the bot's
own model changes. A requested tool grant that has not been added does not count, nor does access to the bot's own repository.

### Keeping the model list current

Maintain a curated list per harness, reviewing provider release notes at least monthly and when
preparing a release. Prefer models released within the preceding six calendar months; newer replacements
can retire a choice earlier. Verify the actual release date (not its knowledge cutoff), exact CLI model
ID, effort flags and account availability before adding it to `backend/providers.py`.
Record dated sources here for each catalog refresh. Unknown dates need verification, not a guessed expiry.
Older or withdrawn choices use `deprecated: True`, preserving saved bot configurations and history while
preventing new selections. Catalog retirement is a reviewed change, not a clock-driven migration.
Auto and externally managed model choices have no fixed model release date and are explicit exceptions.
The remaining provider catalogs are preserved by this update; their next refresh must apply the same review.

## Where installs go, and what is left alone

Installs go into the runner's **tools directory**, never system-wide: `TICO_TOOLS_DIR`, else `tools_dir` in the
registration, else `tools/` beside `runner.json`. In the Docker image that is `/home/runner/tools`, inside the runner
volume, so harnesses survive a restart or a new image. The directory is put last on `PATH`, except on a cloud machine.

- **Mac**: a harness already on `PATH` (Homebrew, `npm -g`) is used as it is. The runner installs into its tools
  directory only when the harness is missing, and never updates one it did not install. Installing needs `node` and
  `npm` on the Mac.
- **Cloud machine**: Tico owns the disk, so a copy on `PATH` is not left alone. A harness a bot wants gets the runner's
  own install, which then wins and updates as usual; the tools directory goes first on `PATH`. See
  [Cloud machines](cloud-machines.md#whats-on-a-machine).
- **Linux (Docker)**: the image has node, npm, python, pip, git, gh, build tools, ripgrep, jq and curl, and no model
  CLI. It also has the system libraries Chromium needs, so a browser a bot installs (`npx playwright install
  chromium`) starts. When a Playwright Chromium is on a computer, the runner starts it headless every 15 minutes;
  two failures in a row show in Health as "<computer>: browser does not start".
- **Current Docker runner**: the supervisor `ticorun` (UID 10002) owns the tools directory, registration
  and runner state; bot code runs as `bot` (UID 10003) and cannot replace those files. Bots still share
  their bot user, workspace and model logins. Every model host, including Muse Code, Gemini and Antigravity,
  starts its CLI through the same UID/GID and capability-dropping helper. Muse prompts and Gemini's own
  CLI state belong to the bot user. Antigravity's conversation records stay private to the supervisor;
  its bot-readable token file has mode 0600 and is blanked between turns. Start with the release's
  [runner Compose file](../docker/runner.compose.yaml), which supplies the required user and capabilities.
- **Native Mac/Linux and legacy containers without isolation**: bots share the runner's user and can
  replace a CLI or reach that user's runner state. See the isolation notes in
  [Install](install.md#add-computers-to-run-your-bots) and [Security](../SECURITY.md).

## Choosing what a computer installs

**Settings > Computers > Installation and updates** lists every harness on each computer with an **Enabled** switch for
the owner. These controls manage installation; the separate status above says whether each tool is signed in.
A harness a bot on that computer runs on, as its own or its fallback, is always on: the switch is locked and the
server refuses an off for it (409; `bot_runtimes` in `GET /api/v2/operations` lists them). Any other one can be turned on, for
example to sign it in before moving bots there, or off. Turning one off removes the runner's own install (its
`<tools>/<id>` directory and its `bin` link) at a moment no turn uses it; a copy the person installed outside Tico is
never touched. The choice is kept per computer on the server (`runner_harness_choices`,
`POST /api/v2/computers/{id}/harness-choices` with `{harness, enabled}`, audited as `runner.harness.on|off`) and
reaches the runner with its pending actions (`GET /api/v2/runner-harness-actions`, `choices`).

A harness never switched either way is left as it is: an install no bot needs any more stays and is kept current
until the owner turns it off. So a computer that installed every enabled provider's harness before this change keeps
them all working. A runner talking to a server that does not know the setting installs what its bots run on and
keeps what it has.

Moving a bot to a computer, or choosing a model whose harness that computer lacks, is not refused: the computer
installs the harness when the bot is there, and the readiness check says "<harness> is installing on <computer>".
Only an install that failed (no `npm` on a Mac, say) blocks the move, with the reason.

## Updating and pinning

Every day, and at every start on a cloud machine, the runner asks each harness it installed (and has not been turned off) for the newest release. With the default policy (`latest`) it
installs the new version **between runs**: the copy is downloaded and checked beside the old one while runs are in progress,
and switched in only at a moment no run in progress uses that harness (a run on another harness does not hold it
back). A failed install keeps the working version and is retried after 30 minutes.

A daily update also waits until **no turn has used that harness on the computer for 60 minutes**. A new Claude Code
changes its system prompt and tools, so a session still inside its 1-hour prompt cache would write its whole
conversation to the cache again at its next turn; after an hour idle that cache has expired anyway. If that moment does
not come within 48 hours (counted from the first time the update was ready, kept across runner restarts), the update
goes in at the next moment no run uses the harness, as before. The runner's log line says which: `Claude Code updated
to 2.1.316 (no turn on this computer has used it for 64 minutes)` or `(no turn running; sessions stayed warm for 48
hours)`. A first install and the owner's **Update** or pin do not wait, and pinning a harness drops a daily update
still waiting for it.

Each manifest's `[version]` table can name the oldest release Tico supports (`minimum`) and releases known to be
broken (`broken`: a version, `"2.1.301"`, or a range, `">=2.1.300 <2.1.305"`), checked in with the runner and never
fetched (`runner-rs/src/cli_compat.rs`). The daily update skips a broken release and stays on the installed one; the
runner logs why once and the harness's status says it (`Claude Code 2.1.301 is a known-broken release (...); staying on
2.1.299`), with no update offered. An install or **Update** whose newest release is broken takes the newest earlier
one that is not. An installed release below the minimum or on the list, the runner's or a person's own, is named in
the status the same way. Codex also refuses a broken release as each app server opens, read from `initialize`'s user
agent (`tico-keeper/0.172.0 (...)`): the turn fails naming the release and the process goes, so a bad auto-update
stops at its first turn rather than at the next readiness check. A flag or feature only newer releases have is passed or used only with one that has it, read
from the CLI's own version line (`2.1.326 (Claude Code)`), so a wrapper's number never decides: `--effort` needs Claude
Code 2.1.38, steering 2.1.296 and native goals 2.1.212. An unreadable version leaves each one off.

A harness can be **pinned** to a version: the runner keeps that version and only reports that a newer one exists.
The manifest can ship a pin (`[update] policy = "pinned"`, `pin = "1.2.3"`), and the owner can pin or unpin per
computer.

**Settings > Computers > Installation and updates** shows a chip per harness on each computer: name, installed version, `pinned`, `<version> available`,
`installing`, `updating`. The owner (and only the owner) sees the actions, for installs the runner manages:

- **Update**: install the newest release now (waits for an idle moment; moves the pin if the harness is pinned).
- **Pin to this version** / **Resume updates**.

Each request is an audit event (`runner.harness.update|pin|unpin`, then `runner.harness.done|failed`) and travels the
same way as the browser sign-in: the server keeps the request, the runner polls `GET /api/v2/runner-harness-actions`
and reports back. Nothing listens on the runner. A request the computer does not answer within six hours expires.

The readiness heartbeat carries, per harness: `installed`, `version`, `pinned` (and `pin`), `authenticated`,
`update_available` (and `latest`), `managed` (installed by the runner, not by a human), `wanted` (a bot here runs on it,
or the owner turned it on), `state`. A runner
talking to a server from before this change drops the field instead of going offline.

## Contract check with the real CLIs

A computer runs the real `claude`, `codex` and `agy` CLIs, at the newest version unless pinned.
`scripts/cli_contract.sh` runs the real CLIs in an empty home, up to authentication and never through it, and reads
what they print with the runner's own code (`runner-rs/src/cli_contract.rs`):

- each Connect-capable manifest has live sign-in coverage and a readable `--version`;
- the commands and flags the runner passes to Claude Code and Codex still exist;
- signed out, `claude auth status --json`, `codex login status` and `agy models` answer as the status check expects;
- `claude setup-token`, in the terminal the runner opens, shows a link and a prompt for the code; a made-up code is
  never in what the runner reports or logs (masked or drawn) and gives the "OAuth error … Press Enter to retry" screen;
- `claude auth login --claudeai` (a full Claude login's Connect) shows a link back to the manual-code page and a
  prompt; a made-up code is never in what the runner reports or logs, though Claude Code 2.1.327 draws it;
- `codex login --device-auth` shows a link and a one-time code (never entered);
- Antigravity Connect starts in a separate plan home, shows a Google sign-in link and asks for a code;
- a Claude Code or Codex turn with no login ends as a refused sign-in.

```bash
scripts/cli_contract.sh            # the claude, codex and agy on PATH
scripts/cli_contract.sh --latest   # install Claude and Codex from npm and Antigravity via Google's updater
```

It needs network access to Anthropic, OpenAI and Google, takes about two minutes after the build, and never opens a browser.
Release validation runs it with `--latest` on every full validation (job `cli-contract`, Linux), which the release
train starts once a day; the job is not part of the release verdict. Read it before a release: a red `cli-contract`
names what the CLI changed.

## Writing a harness

A harness is a manifest plus a host adapter. A CLI that speaks ACP (Agent Client Protocol: JSON-RPC over its stdin and
stdout) needs no adapter: its manifest says `protocol = "acp"` and how to run it (see **A CLI that speaks ACP** below).
Claude Code, Codex and Antigravity keep hosts of their own; the other harnesses move to ACP as their CLIs gain it. Grok
Build, Gemini CLI (`gemini --acp`), Cursor Agent (`cursor-agent acp`) and GitHub Copilot (`copilot --acp`) run on it; pi and Muse Code still run on their
own hosts until their ACP adapters are turned on.

1. **Host adapter**: `runner-rs/src/hosts/<host>.rs` (`start_thread`, `start_turn`, `interrupt`, and events on the
   host's channel). Add it to the `Host` enum in `runner-rs/src/hosts/mod.rs` and to `make_host` in
   `runner-rs/src/execute.rs`. Skip this step for an ACP CLI.
2. **Manifest**: `runner-rs/harnesses/<id>.toml`. The file name is the id.

   ```toml
   id = "acme-agent"            # lowercase letters, digits, hyphens
   name = "Acme Agent"
   host = "acme"                # runner-rs/src/hosts/acme.rs
   runtime = "acme"             # what bot configs and the server call it (`claude` for claude-code.toml)
   executable = "acme"          # what the host runs, looked up on PATH
   providers = ["acme"]         # provider ids from backend/providers.py; one harness per provider
   # catch_all = true           # at most one harness; it serves providers with no CLI of their own

   [install]
   method = "npm"               # npm | pip | script | binary
   package = "@acme/agent"      # npm and pip
   # script: url (https), prefix_env (variable that tells the script where to install), bin (path inside it)
   # binary: url with {os} and {arch}, and [install.sha256] "linux-arm64" = "<hex>" per platform (required)
   # read_only = true          # optional: each checked copy is made read-only, so a self-updating CLI cannot replace it

   [version]
   args = ["--version"]
   pattern = '(\d+\.\d+\.\d+)'  # one capture group
   minimum = "1.2.0"            # optional: the oldest release Tico supports
   broken = []                  # optional: releases updates skip, "1.2.3" or ">=1.2.3 <1.2.5"

   [update]
   policy = "latest"            # latest | pinned (a pinned manifest also needs pin = "1.2.3")

   [auth]
   methods = ["device-code", "subscription", "api-key"]
   api_key_env = ["ACME_API_KEY"]

   [login]                      # only for device-code / subscription sign-in through the browser relay
   command = ["login", "--device-auth"]
   terminal = false             # true when the CLI insists on a terminal
   paste_code = false           # true when the sign-in page hands back a code to paste
   logout = ["logout"]          # optional: the CLI's sign-out, for Sign out and Switch account in the app (needs files)
   files = ["auth.json"]        # the login's files, relative to its home; a switch moves these in from the side folder
   seed = []                    # of files, those copied into the side folder first (settings the CLI keeps with the login)
   keychain = []                # platforms (as the runner names them, e.g. "darwin") where the CLI keeps the login in
                                # the system keychain instead: no Switch account there (`switch_unavailable_on`)
   connect = ["login", "--device-auth"]  # optional: signs a plan in for a company subscription (Connect in Settings > Providers)
   connect_file = "auth.json"   # its result: this one of files, in a home of its own; or connect_token = "<prefix>",
                                # a token it prints starting with that (and a kind in backend/model_subscriptions.py)

   [capabilities]               # what Tico does differently for this CLI; see Capabilities below
   terminal_login = ["login"]
   mcp_transports = ["http"]
   ```

3. **Provider and models**: add the provider (with `runtime` and `harness`) and its models to `backend/providers.py`.
4. **Check**: `shipped_manifests_parse_and_claim_once` in `runner-rs/src/harness_tools.rs` validates every manifest
   (file name, unique providers, install fields). `backend/tests/test_harness_capabilities.py` fails on a new
   comparison with a CLI name outside the host adapters: add a capability instead.

Loading fails loudly on a bad manifest, naming the file and the field.

### A CLI that speaks ACP

`runner-rs/src/hosts/acp_host.rs` runs any CLI that speaks ACP from its manifest. It starts one process per bot with the
first thread, says `initialize`, opens each thread with `session/new` (or resumes one), sends each turn as
`session/prompt`, streams `session/update` as the turn's text, thoughts and tool calls, answers a tool's
`session/request_permission`, and stops a turn with `session/cancel`. A thread with another command line or
environment restarts the process (never during a turn), and a process that exits fails its running turn; the next
thread starts it again. With `session_model` the model and effort are set on each session instead
(`session/set_model`, effort as `_meta.reasoningEffort`), so changing them restarts nothing.

A prompt fails as a usage limit (the runner holds the bot as limited) when its answer is an error code the manifest
lists in `limit_codes` (Grok lists xAI's -32003; another harness lists its own, or none count), stop reason
`rate_limit`, or an error that reads like one. Each `session/prompt` carries the turn id as `_meta.promptId`; xAI's
`turn_completed` (on `x.ai/session_notification`) or `session/prompt_complete` for that prompt ends the turn too, as
T3 Code does, since Grok's answer can be late or missing. A limit or an error there ends it at once; any other end
waits 2 s for the answer, which decides when it comes.

```toml
host = "acme"                  # any name; the runtime must be the same (runtime defaults to host)
protocol = "acp"               # native (the default: a Rust host) | acp

[acp]
args = ["acp", "-m", "{model}", "--effort", "{effort}"]   # the command line after the executable
label = "acme agent"           # what errors and logs call it; default: the executable
default_model = "acme-1"       # {model} when the bot names none (needed when args use {model})
efforts = ["low", "high"]      # the efforts the CLI takes; another is default_effort. Empty: any the bot names
default_effort = "high"        # needed when args use {effort}
mcp_servers = "acp"            # acp: the bot's servers in ACP's shape | none
usage = "acp"                  # none (the default) | acp: inputTokens leaves out cachedRead/WriteTokens | input_holds_cache
resume = "auto"                # auto: session/load, else session/resume, as initialize says | load | resume
permission = "turn"            # turn: given while a turn runs on that session | allow | refuse. Given is allow once,
                               # never allow always (a consent that outlives the turn): a request without once is refused
request_timeout_s = 90         # one request's answer, and one write to the agent
stop_wait_s = 5                # how long a stop waits for the agent's input
cancel_wait_s = 15             # how long session/cancel may wait (default: the runner's interrupt wait)
limit_codes = [-32003]         # the agent's own JSON-RPC error codes for a usage limit, whatever the message says
session_model = false          # true: model and effort set by session/set_model, never in args (needs default_model)
load_idle_s = 2                # session/load is open once its replay is this quiet, answered or not (default: wait)
load_minimum = "0.68.0"        # session/load only on this release or newer, read with [version] args as the agent
                               # starts; older or unreadable refuses the load before sending it (Gemini CLI: before
                               # 0.68 its unmarked history could arrive after the answer, into the next reply)
auth_method = "cached_token"   # asked with `authenticate` (at most 15 s) when opening a session says -32000, listed
                               # in initialize's authMethods or not (default: never)
api_key_auth_method = "key"    # asked instead when one of auth.api_key_env is set for the turn or in [acp.env]
steer_method = "_x.ai/interject"  # a message mid-turn ({sessionId, text}, answered result.status "queued"); also set
                               # capabilities.steer. Default: none, so the message waits for the next turn
cancel_timeout_s = 15          # how long a cancelled turn waits for the agent to end it

[acp.initialize_meta]          # initialize's _meta (Grok: clientType = "extension")
clientType = "extension"

[acp.models]                   # Tico's model name -> the CLI's, also the models the host offers; another passes through
"acme-auto" = "auto"

[acp.env]                      # set on the agent's process only; [env] is set on it too, and on logins and version probes
ACME_TELEMETRY = "off"
```

`usage` reads the token usage a `session/prompt` answer carries (`inputTokens`, `outputTokens`, `cachedReadTokens`,
`cachedWriteTokens`) into the turn's usage; a CLI whose answer has none says `none`. `input_holds_cache` is for a CLI
whose `inputTokens` already counts its cached tokens, as the Gemini CLI's does.

What stays different per CLI is its sign-in: a login store the runner hands to the bot user, or a `file` sign-in check,
is a few lines in `runner-rs/src/hosts/<host>.rs` reached from `prepare_login_home` and `file_signed_in` in
`runner-rs/src/hosts/mod.rs` (Grok's are in `hosts/grok.rs`). A CLI that needs files of its own before it starts adds
them in `prepare_agent` there: the Gemini CLI's (`hosts/gemini.rs`) gives each bot its own `GEMINI_CLI_HOME` under the
runner's state and a system settings file per model and effort (`settings-<model>-<level>.json`, its thinking level,
API-key sign-in and trust), so a thread with another model or effort restarts the agent without rewriting the file the
running one reads, and it refuses to start one without `GEMINI_API_KEY`.
Everything else is the manifest.

A new built-in ACP harness needs no Rust host module of its own: add its manifest, its entry in `BUILT_IN`
(`runner-rs/src/harness_tools.rs`) and its provider in the backend catalog (`backend/providers.py`). The generic host
assumes sign-in happens outside ACP, through an API key in the environment or the CLI's own login store; it sends
ACP's `authenticate` only when opening a session says authentication is required and the manifest names a method
(whether or not the agent lists it), then tries once more. Its agent runs as the bot user, so an ACP manifest cannot set `capabilities.isolated_user`
yet.

The host keeps a process only once it has answered `initialize`; one that refuses is stopped and reaped, never reused.
A restart waits for the old process to be reaped, not just for its output to close, so two never run side by side.
A session runs one turn at a time: a second `start_turn` on it is refused. Once a turn is cancelled, every permission
it asks for is answered `cancelled`, whatever `permission` says. A cancelled turn the agent has not ended within
`cancel_timeout_s` ends as interrupted and the process is stopped with its process group, so one stuck thread does not
hold the bot's others; the next thread starts it again. The timeouts and the `session/load`-first order follow T3 Code
(`packages/provider-acp/src/server/AcpSessionRuntime.ts`).

## Capabilities

Code never asks which CLI a bot runs; it asks the manifest's `[capabilities]`. The server
(`clients/harness_manifests.py`), the Rust runner (`runner-rs/src/harness_tools.rs`) and the web app (`harnesses[].capabilities`
in `GET /api/v2/models`) read the same files. An absent key means its fallback below; a harness with no manifest (an
external agent) has no capabilities, and the app treats each as unknown. A capability that is on and fails at runtime
is a bug in its host, not a reason to compare names.

Sign-in facts come from the tables that already hold them: `[login]` present means the browser relay (Settings >
Computers), `paste_code` means it takes a pasted code, `logout` means Sign out and Switch account (`sign_out` in
`harnesses[].capabilities`), `connect` means Connect in Settings > Providers (`subscription_connect`), `auth.api_key_env` names the keys. A login's `files` are paths inside its home (the
`profile_home` variable's folder, or `HOME`), never absolute, never with `..` or an empty part; `seed` names only
some of `files`, and `logout` needs `files`. `keychain` lists the platforms where Switch account is not offered
(`switch_unavailable_on` in `harnesses[].capabilities`; Claude Code on a Mac).

Codex bots on the same ChatGPT login run turns at the same time, as Claude bots do. All bots on the computer's
login share its plan's usage allowance. Tico never copies a login into
another bot's home; all turns use the original login in its own home.

| Capability | Means | Absent |
|---|---|---|
| `terminal_login` | What a person runs on the computer to sign in (after the executable) | No interactive sign-in; keys only |
| `sign_in_status` | How readiness checks the sign-in: `check` = `command` (`args`, `ready`, `not_ready` text), `json` (`args`, `field`, `method_field`), `file` (the host's login file), `bot-key` (each bot's key grant) or `none`; `ready_detail`, `missing_detail`, `timeout_s` | `none`: reported as `unknown` |
| `api_keys` | Who holds `auth.api_key_env`: `computer` (one key signs every bot in; the company can give it to every computer) or `bot` (each bot's own Credential, the first name) | Keys are not wired by Tico |
| `api_key_login` | The command that turns a computer's key into a stored login (key on stdin) | The key in the environment is the sign-in |
| `api_key_check` | A command that asks the provider about the key in its environment, run in an empty home so no other login answers; it passes on exit 0 with no `"is_error": true` in its JSON. Switch to API key checks a key with it (or with `api_key_login`) before the subscription is signed out | Switch to API key is offered only with this or `api_key_login` |
| `api_key_in_turn` | The CLI accepts a key in the turn's environment, ahead of a stored login; an explicit bot Credential grant can run without a subscription login. A computer key is passed when supported | No computer key passed per turn |
| `subscription_marker` | Text in the sign-in detail that means a plan, so turns bill as `subscription` | Every turn bills as `api` |
| `subscription_profiles` | Can run on a computer whose login is a profile folder (`default_profile`; `profile_home` is the variable pointed at the profile's folder; `profile_dirs` are made inside it) | Not covered by subscriptions |
| `profile_home_overrides` | Variables the CLI reads ahead of `profile_home`; a profile's sign-in, sign-in check and runs never inherit them | Nothing dropped |
| `own_config_home` | Bot runs use a config folder of Tico's own, never the operator's | The operator's (or the profile's) home |
| `weekly_usage` | `refresh` (turns report it, and it can be refreshed on demand), `turns`, or `manual` (only a person's reading) | No weekly usage |
| `account` | Where the signed-in account (email, plan, organization) is read: `status-json` (the `sign_in_status` JSON's `email`, `subscriptionType`, `orgName`) or `app-server` (Codex app-server `account/read`, never with a token refresh; a sign-in the status check reads as its `ready_detail` is then signed out when `account/read` has no account and needs OpenAI's sign-in, as a ChatGPT login whose refresh token died does). Credential files are never read | Account shown as unavailable |
| `tool_events` | The host emits one `tool` event per tool call, so a run with none provably did nothing | No evidence either way |
| `skill_events` | Every skill the model uses is reported as a `Skill` call with its name, so a bot's install with no use in 30 days can read **Unused** (docs/skills.md) | Its installs read **Unknown**, never Unused |
| `mcp_transports` / `mcp_unsupported` | The MCP transports a run takes; the reason shown when it takes none | No MCP servers, "it has no MCP support in Tico" |
| `resume_after_interrupt` | An interrupted thread can be continued | `true`. No longer read: an interrupted session is always kept and resumed ([sessions](sessions.md#checkpoints-and-resume)) |
| `voice_session` | The harness can answer live call questions in one resident session | `false` |
| `voice_session_runner` | Additional heartbeat capability required to place a resident call session on the runner | `voice_sessions_v1` suffices |
| `steer` | A message sent while a turn runs is written into that turn (Antigravity, Claude Code, Codex, Grok Build and pi; Claude Code also needs a CLI that echoes its input, Antigravity an `agy` 1.5.0 or later; an ACP harness also needs `acp.steer_method`) | The message waits for the next turn; DM says so and offers Stop and redirect |
| `persistent_session` | One process per conversation is kept between turns: pi's own pool (15 minutes), Antigravity, Codex and Claude Code in the runner's session keeper (`keeper.rs`, T3 Code's: 2 minutes unused, checked every 15 seconds, up to 4 hours while background work runs, which a Claude turn never leaves) | One process per turn |
| `goal_runs_across_turns` | A native goal keeps the thread going after a turn completes, and a clear is reconciled | A goal ends with its turn |
| `serial_cold_start` | An expired stored token is refreshed by the first turn; the others wait for it | Turns start together |
| `isolated_user` | The CLI keeps no owner-only sign-in state in the bot's home, so on a Docker runner with a turn-user pool each turn runs as its own leased OS user that cannot enter another bot's checkout. Only pi sets it: Claude Code, Codex, Gemini CLI, Cursor, Grok, Muse Code and Antigravity keep 0600 sign-in files shared across turns | The turn runs as `bot`; readiness reports it as not isolated |
| `compaction` | The bot's Compact at setting applies | Setting hidden |
| `compaction_events` | The harness says in its stream when it compacts a session (Claude Code's `compact_boundary`, pi's `compaction_end` with a result), so a resumed turn whose standing instructions and task are unchanged and still in the session gets one line for each instead; after a compaction the next turn gets them in full | Every turn gets the whole prompt |
| `resume_command` | The local command that resumes a session (the id follows) | `<executable> --resume` |
| `model_list` | `host`: the host adapter lists the models in readiness; `command`: the CLI lists them (`model_list_args`) | No model list |
| `readiness` | The runner reports install and sign-in for it | `true`; `false` reports nothing, so checks say unknown |
| `repo_permission_lint` | Readiness warns about permission rules in the bot's repository | No lint |
| `repo_commands` | The bot's repository skills and commands, and the company skills staged for it, are offered as chat commands | Built-in commands only |

Goals, chat commands and controls stay probed: the runner reports them per installed version in its heartbeat.

### Company skills on a Claude Code or Codex turn

At the start of each Claude Code or Codex turn the runner asks `GET /api/v2/attempts/{aid}/skills` for the skills installed for
the bot (the latest approved version, or the pinned one). It fetches each bundle once by sha
(`GET /api/v2/skills/bundles/{sha256}`) into `<state>/skill-bundles/<sha>.json`, checks the sha on every read, and
writes the files under `<state>/skill-sessions/<bot>-<digest>/.claude/skills/<name>/`, where the digest is of the
skills' names and shas. The path is the same on every turn of the bot while its skills stay the same, so a resumed
session's prompt does not change; its contents are written fresh each turn beside it and the folder is replaced when
anything differs (a skill changed, or a session edited a staged file). That folder is added with
`--add-dir`, so Claude Code loads the skills and its `/` menu lists them; readiness offers the last staged set as chat
commands. The runner then reports what it staged (`POST /api/v2/attempts/{aid}/skills/receipt`). Only the attempt's
runner, or the bot's own run of that attempt, may read its installs or post its receipt.

A bundle that fails its sha, a path that leaves the skill folder, a link in the way, or any server error leaves that
skill (or all of them) out and the turn runs on; the failure is logged without file contents. A server without these
routes answers 404 and the runner stages nothing. Harnesses other than Claude Code and Codex stage none yet.

Codex gets the same staged folder: before the thread starts or resumes, the runner gives the turn's own app server
`<state>/skill-sessions/<bot>-<digest>/.claude/skills` as its only extra skill root (`skills/extraRoots/set`, Codex 0.136
and later), and Codex lists those skills to the model next to its own. Nothing is written under `CODEX_HOME` or the
repository. An app server without the call runs the turn without company skills. Codex counts a use only for an
explicit selection: a `skill` item in the turn's input, which the app server echoes in the turn's user message, is
reported as a `Skill` call. Codex sends no event when it resolves a `$name` typed in the text or when the model reads a
`SKILL.md`, so neither is counted. The runner sends text only, so Codex bots' uses today come from a person's typed
`/name` (below).

Each `Skill` tool call the runner reports carries the skill's name (`skill`) and nothing of its arguments. The server
counts a call to a directory skill once per (attempt, tool id); a person's message to a bot that starts with `/name`
counts as that person's use of the bot's installed skill. Usage rows hold the skill, who, where and when only.

A provider may have more than one CLI, each its own manifest and runtime (Google: the Gemini CLI and Antigravity). A
manifest with no `[install]` names a CLI the operator installs; the runner never installs or updates it.

