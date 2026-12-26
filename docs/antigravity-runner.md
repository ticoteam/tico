# Antigravity harness

Choose `runtime: antigravity` for a bot (its harness is `antigravity` too) and select its model, Gemini 4 Neon or
Gemini 4 Hydrogen, and effort in Settings. Antigravity is the one harness for Google's models. See [Harnesses](harnesses.md) for general provider setup.

The runner installs `agy` itself on a computer whose bots use Antigravity, or where the owner turns it on: Google
publishes it only through its own updater, so `runner-rs/harnesses/antigravity-install-v1.sh` (fetched from this
repository at the checksum `antigravity.toml` pins) reads the updater's manifest for the platform (Linux x64 and arm64,
musl included, and Mac arm64 and x64), checks the download's address and sha512, and installs its one executable as
`agy`. An `agy` already on PATH is used as it is. Tico does not change its global settings, and runs it with
`AGY_CLI_DISABLE_AUTO_UPDATE=true` (with `1` the interactive CLI keeps updating itself). Each copy the runner installs is
made read-only once checked, as T3 Code keeps its installed release, so `agy` cannot replace itself with a release Tico
never checked: only the runner's own next install changes what runs. Readiness finds `agy` and checks the
computer's own sign-in with `agy models` before the runner claims work.

Tico runs `agy` the way T3 Code does: `agy acp --gemini-dir <home> --app-data-dir antigravity-cli`, speaking ACP
(JSON-RPC over its input and output). `<home>` is the bot's own `~/.gemini` on the computer's own sign-in, and a plan
turn's own home on a plan; only `agy acp` takes its home from that flag (headless `agy -p` and `agy models` read
`$HOME/.gemini` whatever `GEMINI_HOME` says). It runs with `GEMINI_HOME` set to that home, no `BROWSER`, unbuffered
output and, on Linux, a CA bundle when none is set. It keeps the turn's own `TMPDIR`, as T3 Code's has since 30 Nov
2026: `agy` and every shell command it runs see the same temp folder as the bot's Claude or Codex turns, and what they
leave there outlives the process. A sign-in check's `agy` works in a folder of the runner's own `tico-agy-<uid>` folder
in the system's temp folder, removed once it has exited; its lock beside it is held while it is in use, so the next
runner start clears only what a killed check, or a release that still gave each `agy` its own `TMPDIR` there, left,
never a folder another live runner of the same user holds. A new process says
`initialize`, `authenticate` (a plan turn with the Google account's method; any other with the computer's own: a
`GEMINI_API_KEY` signs in with the Gemini API key, a `GOOGLE_API_KEY` or Application Default Credentials (`AGY_ADC_AUTH`,
`GOOGLE_APPLICATION_CREDENTIALS`) with Google Cloud, else the Google account), resumes the thread's conversation (`session/resume`)
or begins one (`session/new`, given Tico's own tools as a stdio MCP server, as T3 Code passes its own, and the bot's
HTTP MCP servers, which `agy` 1.5.22 and later take though older ones do not advertise them), sets the model
and thinking level as the session's config options when the session offers them (else `agy`'s own stay), and sends `session/prompt`; tool permissions are given as asked.
A sign-in `agy` has not got (`Authentication required`, or "No browser is available here") fails the turn as a
sign-in, and `QUOTA_EXHAUSTED` (or a typed `refusal`) as a usage limit. `agy` streams a failed model call as chat
text and ends the turn as answered, so, as T3 Code does, the turn reads the steps its prompt added to the
conversation's session log (`antigravity-cli/conversations/<id>.db`, read only): an error step fails it. Usage counts
cache reads as input. What `agy` says refusing a request is passed on scrubbed and cut short, never its raw data.

A turn signs in with the computer's own Google account, or with an Antigravity plan. Every `agy` Tico starts for a
Google sign-in forces file-based token storage (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`, required on macOS `agy 1.5.16+`
and `1.5.30+` unified sessions where `SSH_CONNECTION` and `AGY_ACP_FORCE_FILE_STORAGE=1` alone still read the host
Keychain, while keeping `SSH_CONNECTION` and `AGY_ACP_FORCE_FILE_STORAGE=1` for older 1.5 and Linux runtimes;
`antigravity.toml` `[env]`, T3 Code's `antigravityEnvironment`), so the sign-in stays in files of its home
(`antigravity-cli/antigravity-oauth-token-unified` + `antigravity-oauth-token-unified-session` for unified sign-ins, or
`antigravity-cli/antigravity-oauth-token` for legacy sign-ins), never the keychain or keyring that a runner started as a
background service (launchd, systemd) cannot reach or that another app on the machine shares. The computer's own
is in the bot user's `~/.gemini`, signed in from Settings > Computers; a sign-in kept in the keychain before this is
not read, so such a computer asks to be signed in once more. Sign out there starts `agy acp` on that home and sends it
ACP's `logout` (when its `initialize` offers one), then checks the sign-in is gone; Switch account is not offered.
A plan is added in Settings > Providers > Add > Antigravity plan. Connect prefers `agy login --no-browser` (falling back
to `agy acp --login` on older `agy` builds that predate `agy login`) on an idle computer in an isolated home of its own,
so it prints Google's link, reads the code the page shows (or the page's whole address) and writes its sign-in to files
there; it counts once a short `agy acp` there (`initialize`, `authenticate`,
`session/new`) starts a session that offers a model. As in T3 Code, Connect has five minutes in all: an `agy` that has
said nothing after 90 seconds, or shown no Google link 30 seconds after it first did (broken IPv6 is a common cause),
is only said to be slow, and the same goes for the session check. A failed Connect says why: Antigravity did not
respond, could not reach Google, the link expired, Google's page was not approved, the account has no eligible
Antigravity subscription, it could not finish Google sign-in, or it authenticated but could not initialize a session or
load models; the scrubbed last lines it printed go to the runner's log. Only a computer on a Tico release that
reports `antigravity_acp_v1` signs a plan in, installs `agy` for one, or runs its turns, and only with an `agy` at least as new as `antigravity.toml`'s minimum (an older one of the
person's own is named, with the release to update to). With no online computer that has `agy`, the owner's first
Connect turns Antigravity on for their computer (or the company's shared cloud computer) and the page waits while it
installs. A plan is never pasted, and the API takes its sign-in from Connect only. Each turn on a plan gets a
`GEMINI_HOME` of its own holding only that file (mode 600) and links to the bot's own `~/.gemini` rules, skills and
conversations, so a move between plans resumes the same conversation. `agy`'s list of them
(`conversation_summaries.db`) is linked too: at startup it reads the whole file of every conversation the list is
missing. No Gemini or Google key, nor the computer's Application Default Credentials (`AGY_ADC_AUTH`), reaches it; a token it refreshes
during the turn, or while it is kept after it, is masked before anything it says is kept; without the file in place
it is not started. The home is removed once `agy` has exited (a kept one, below, when it is stopped), and any left by a
stopped runner when it starts again. The file holds the plan's refresh token, so, as for a ChatGPT plan, a bot paid by
the plan can read it while its turn runs, and while its `agy` is kept after it: about 2 minutes 15 seconds unused at
most (the idle time and the 15-second check) plus the time to stop it, which is also how long a removed or revoked
plan's sign-in can stay on the computer (SECURITY.md). That is the default idle release: a kept `agy` that replies
after its turn (below) is held, with its plan home and sign-in, up to 30 minutes from its reply's first words, for the
turn that reply wakes. No new turn reaches it.

The `agy` process stays up after a turn that completed cleanly or that a person's Stop or a drain stopped (never after
a timeout, a lost lease or an error), as T3 Code keeps it: one per
thread, holding its conversation open, in the runner's session keeper (`keeper.rs`, modelled on T3 Code's
`ProviderSessionManager`; `agy` is its first harness, Claude and Codex come next; as many as the runner's capacity, at
least 8). The hub still claims, starts and completes each message; only the process is reused, and the turn's timings
say `warm: true`. The thread's next turn goes straight to `session/prompt` there, setting the model and thinking level
on the live session first when they changed. The runner releases a kept process after 2 minutes unused (checked every 15 seconds, so a plan removed meanwhile
can be held up to about 2 minutes 15 seconds plus the process's stop; T3's idle timeout. Its background work keeps it
longer: a command, schedule or child agent still running, below, up to the keeper's 4 hours (checked every 2 minutes) unless a person stops it or its task closes (below),
and a late reply, from its first words or a permission it asks, through its wake, to the turn that wake starts, up to
30 minutes), when the keeper is full (oldest first), when it stops, and when a turn would start `agy`
differently (another home, environment, folder or MCP servers, or another plan or a sign-in the plan was handed again:
a turn no longer handed the plan never goes on in its process): that turn starts a new one. The turn's own token and
its turn-limit scope (`TICO_TURN_SCOPE`) are not compared: on a computer with turn limits the process stays in the
scope of the attempt that started it, and a memory kill there fails the attempt running on it then. Every other input
a turn sets anew forces a cold start, and the runner logs the names (never the values) of the inputs that changed: a
proxied tool's grant (its token is minted for each attempt), a file credential (a new file each turn), the GitHub
token pair once the runner's cached token is renewed (personal chats have none), and `DISPLAY` when the virtual
screen came or went. A person's own Assistant chat keeps its `agy` too: its copy of the checkout stays while the
process is kept, is emptied and cloned afresh in the same folder for the room's next turn (nothing of the last turn's
kept, its `.git` included), and is removed once the process has gone (or at the runner's next start, from the
runner's own record of the copies it made, if it stopped meanwhile). Relationship turns, fresh stateless chats and
one-off threads keep none. While kept, its
`HUB_TOKEN` file is blank (a `tico-file:` reference, rewritten with each turn's token). When `agy` goes on by itself
in the thread's conversation (a command, schedule or child agent it left running finished, as T3 Code's post-settle
continuation), its reply, up to 6,000 characters and ended by its usage update or 20 seconds quiet, goes to the hub
once (`POST attempts/{aid}/late-reply`, scrubbed of the turn's secrets), which wakes the bot in the turn's task
conversation with that text; from the reply's first words the process is kept up to 30 minutes for that turn, which
goes on in the same conversation. A permission `agy` asks for then is held unanswered and named in the same wake (sent
2 seconds after the ask, so a reply that follows goes in it too), and the next turn gives it before anything else;
when the hub wakes no one (the task is done or closed), it is refused. What `agy` says once its wake went starts the
next turn's reply. Anything else it asks is
refused and the rest of what it says is dropped. A plan turn's `agy` keeps its own home and sign-in while it is kept; the next turn on the plan,
though handed a home of its own, goes on there. While a command, schedule or child agent a finished turn left still runs, the agent's DM says "Still running in the
background" to people who manage the agent, with a Stop, and `POST /api/v2/bots/{bot}/stop` takes that run. Stop, or
closing the task whose own session it is, ends the kept process and its process group within seconds, for Codex too
(`backend/kept_sessions.py`, the heartbeat's `kept_sessions` and `end_kept`); the next message resumes the conversation
in a new one. Closing a task leaves alone a session the bot's other work shares. A program that detached itself (a
daemon) is not counted as running, so it shows no Stop and goes at the idle release. Stopping a turn sends
`session/cancel`: when `agy` ends the prompt as cancelled within 15 seconds, its process stays; otherwise it is stopped.
The runner keeps each thread's conversation ID locally (`state/agy/<bot>/`, readable by
the runner only) and a new process resumes it with `session/resume`, so a kept process that exited is replaced by one
that resumes the conversation, and a prompt is never sent twice. Failed or interrupted runs are never replayed
automatically. Changing the effort keeps the
conversation; starting a new chat starts a new one. The prompt goes only once `agy` has resumed the saved
conversation or begun the turn's own. A turn that must continue the saved conversation is never sent into another
one: it stops instead. On any other turn, when `agy` cannot resume it, the same process begins a new conversation,
given the whole prompt and the conversation's recent history when there is one; the saved conversation stays until
the new one has worked, and the next turn is told the history again unless this one was and succeeded. Nothing runs
twice. When `agy` exits, whatever of its process group is left (a tool it started) is stopped too; a tool it left
running when its turn ended keeps running while the process is kept.

A command `agy` leaves running when it answers the prompt (one that is not a daemon), its own `schedule` call, or a
child agent it launched that is still at work keeps the turn open, as T3 Code does: `agy` replies by itself once that
ends, with no prompt open, and that reply is the turn's, in the same thread; the turn ends once nothing is left running
and the reply has ended (its closing `usage_update`), or 10 seconds after the last one ended with no reply begun. Only
the turn's own work holds it: a command an earlier turn left running does not. What it asks meanwhile is answered as
during the prompt. `agy` says nothing over ACP of a child agent's end, so the turn reads `agy`'s own records of it under
the app-data folder Tico starts it with, `antigravity-cli/brain/` (T3 Code's own folder is `antigravity-acp`). As T3
Code does, a child is at work until it reports in its parent's inbox, is killed or is parked; the records are read
every 5 seconds, bounded in size, never through a link. A schedule or child is waited for until it ends, the
turn is stopped or the run's time is up. As `agy` can lose a command's end, a turn waiting only on commands with nothing
heard for 30 minutes ends as completed; the process stays past the idle time while that work runs, and what it says
after the turn ended goes to the thread as a late reply, above. A Stop while the turn waits ends it at once and sends `session/cancel`, which stops
that work in `agy`.

A message a person sends while the prompt runs goes to `agy` 1.5.0 or later (by `initialize`'s version) as another
`session/prompt`, which it takes as a steer: it answers the running prompt and carries the turn on under the new one,
its tools and subagents left alone (T3 Code's; stopping and starting again would stop them). The turn ends with `agy`'s
answer to the last prompt, its usage that of all of them. Once the prompt is answered (a turn waiting on a command
included), or on an older `agy`, the message waits for a turn of its own.

Only the initial run gets the recent conversation bootstrap (up to 30 messages).
Later runs send messages after the last successfully delivered human request,
including relevant intervening bot messages, without repeating the current
request. Bot instructions and current execution restrictions still accompany
each run.

The child process never receives the computer registration credential. Its
`HUB_TOKEN` is a `tico-file:` reference to a mode-600 local lease file. The Tico
Python client reads that file on every request; it is rotated to the current
run credential and cleared when the run ends. Bots must use the Tico client
or `clients/hubcli.py`, rather than treating `$HUB_TOKEN` as a literal bearer
token. The server continues to enforce the current run's permissions.
External service credentials granted to a bot reach only that turn's process.

Runner readiness probes run separately from the 250 ms claim loop. Tico flushes streaming output every 150 ms.

Run the backend and Chromium/WebKit streaming checks before deploying
merged main changes. A runner upgrade must wait for active work to finish before
restarting its launchd service; the server's deployment drain is separate.

Google documentation: [headless CLI](https://www.antigravity.google/docs/cli/headless/),
[authentication settings](https://www.antigravity.google/docs/cli/settings/).
