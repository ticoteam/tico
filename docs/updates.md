# Updates: the server and its computers

A Tico installation is a server plus the computers that run its bots (a Mac, a Linux computer with the
`tico-runner` container, or a Linux computer running from a Tico checkout). The server updates from Settings ("Update now", see [install.md](install.md#one-click-updates))
or by running the target release's installer again (below). Pulling the same pinned tag does not upgrade Tico. **Computers follow the server**: each one asks its server
which release it runs and moves to that release. GitHub is not consulted by a computer, so a server you have not
updated never drags its computers ahead of it.

## What changed since your last look

The sidebar's version row (above Tico Assistant, one row at a time) reads **Updated to v…** while product changes you have not
acknowledged are unread, and **Update to v…** while a newer release is on offer (it then wins the row; its pop-up links
**What's new**). Clicking **Updated to** opens **What's new**, which shows the product changes you have not acknowledged; **Changelog**
in the account menu lists the same changes. **Since last look** includes every unread product change;
choose **All product updates** to browse history or **All activity** to include accessible bot outcomes.
Search changes or expand an entry's remaining bullets. Opening the
page marks the product entries it shows as read, and **Load older changes** does the same for the ones
it adds; they stay listed and marked **New** until you leave the page.
Read status belongs to each person and follows them across sign-ins and devices.
A new company starts caught up: when the owner completes Finish setup, every product update shipped before then is marked
read for them, so a fresh install shows no **Updated to** row. Later updates count as usual, everyone else keeps
their own read status, and completing setup a second time changes nothing.

Product updates are the team announcements the owner publishes and the announcements packaged with the server's
registry. They need no network call.

The same history is available to signed-in users through the stable API and MCP:

- `GET /api/v2/changelog`: `kind=product|activity|all` (default `all`), `unread=true`, `q` search,
  and `limit` (1–250) / `offset` paging.
  Each entry includes its `id`, `title`, `bullets`, `shipped_at` and `kind`; product entries include
  `unread`. The response also gives
  `current_version`, `unread_count` and `next_offset` (`null` at the end). The unread count covers
  all product entries, independently of the current filter.
- `POST /api/v2/changelog/read` with the `id`s of the entries you saw and an `Idempotency-Key`
  acknowledges only those known product entries for the caller. Unknown or future ids are ignored.
- MCP `tico_changelog_list` accepts the same filters and defaults to product changes;
  `tico_changelog_mark_read` accepts `ids` from that result. Listing does not mark anything read.
  For a catch-up request, list unread changes, show the user the summary, and acknowledge the
  entries shown when they ask to mark them read.
- CLI: `tico changelog list --unread` and `tico changelog mark-read <entry-id>`.

## Manual server update

From the install directory, run the installer for the release you want:

```bash
curl -fsSL https://github.com/ticoteam/tico/releases/download/vX.Y.Z/install.sh -o install.sh
sh install.sh --version vX.Y.Z --dir "$PWD"
```

Replace `vX.Y.Z` with the target release (for example `v0.6.535`). Update the server first;
computers follow over the next few minutes. A pinned or offline computer keeps its version until
unpinned or reconnected; existing bot Credential grants remain in place during that mixed-version window.
New one-time Credential migrations wait for a runner version that can perform them.

It verifies and refreshes the release bundle and changes `TICO_TAG`, keeping your other
`.env` settings. For a local install, add `--local --owner-email you@example.com`. Raw `docker compose pull` refreshes the configured
tag only; a raw-compose upgrade also requires changing that tag and refreshing the bundle first. Use **Update now** for the
health check and automatic rollback described below.

## How they relate

- The server knows its release (`GET /api/v2/runners/desired` returns it, except as the next point says, and
  Settings > Computers shows it) and the oldest computer release it accepts (`floor` in `backend/runner_versions.py`):
  `MIN_RUNNER_RELEASE`, which the release that changes the contract between runner and server raises, or the
  standing window's start, `MAX_RUNNER_LAG` (15) patch releases behind the server's release on its minor line,
  whichever is later. A computer on an older minor or major release than the server's is below the window.
- While the server is past `TRANSITIONAL_RUNNER_RELEASE` (0.6.351, beside it), a Mac or Linux checkout below it, or
  one that reported no release, is told that release instead of the server's, by `runners/desired` and the event
  stream's `ready` alike, and the server's once it reports it. A server on 0.6.351 or older names its own release as
  before. A checkout's update runs on its old release's code and its supervisor then starts what its units name, so a
  computer from before v0.6.315 and v0.6.351 moved those units must pass through them before the release that deletes
  the legacy `runner/` package. Computers and Health say "Updating through 0.6.351 first" for it. Docker runners are
  image based and follow the server's release: a runner names its kind (`?kind=`) on both reads, since it asks before
  its first report. GET config's `runner_compat` (what Add computer installs) stays the server's release.
- Computers in a Pool take turns updating. Before granting a compatible update, Tico waits for a busy
  computer to have at most one live turn and no other unheld queued work behind it, or to be idle.
  A quieter computer can update first. The busy computer keeps claiming while it waits. The wait ends
  at the one-hour notice threshold for that server release. A requested restart skips this extra wait
  while it drains, even if another computer had the update slot when the request arrived.
  Required compatibility updates still proceed immediately. An update already underway gives its running turns
  a few minutes to finish ([below](#a-mac-or-linux-checkout)), so one long turn never holds the computer's other work.
- Every heartbeat carries the computer's release, the commit it runs (an image's `release-manifest.json`, else the
  checkout's HEAD), its kind (`mac`, `linux` or `docker`) and how its update stands.
  **Settings > Status > Health > Details** and **Settings > Computers** show one state per computer:

  | State | Meaning |
  |---|---|
  | Up to date | on the server's release, or newer |
  | Updating | switching now; it takes no new work until the update ends |
  | Needs update | older than the server but still accepted. It updates as soon as no run is going ([how it waits](#a-mac-or-linux-checkout)), or it says why it cannot (pinned, local changes, no updater, no supervisor) next to the last update error |
  | Incompatible (agents paused) | older than the minimum, or more than 15 releases behind the server's. It takes no work, and says why, instead of failing runs. Its queued work waits and runs after it updates |
  | Release not reported | a computer that predates this, or a development build. It is never paused |

- A server that is a development build (no release) has nothing to compare, so computers keep following `main` as
  before and Settings > Status > Health > Details shows no version line. A computer talking to a server from before this existed does the same.

A computer behind the server's release, or on no release at all, is **outdated**: its row in Settings > Computers carries
an Outdated badge, and the page opens with a banner naming the online ones and whose they are. When a computer has stayed
outdated for an hour (time for the self-update that normally follows), its owner gets one notice; the next notice comes
only with the next server release.

Health names computers that did not report a version and shows a newer computer's actual release separately.
Computers lists team service status once, alongside the computer reports. Archived bots are left out of readiness.
The MCP `tico_health_check` includes the same checks and fixes as Settings > Status > Health > Details, including watchers and queued work.
Computers report whether a rejected model key came from Credentials or the computer only after the server
advertises support. After a server rollback, they omit that field and keep reporting readiness; a later server
upgrade enables it again.

## Python environments on a Docker runner

The runner image brings its own Python, and a release can move it to a new minor version (3.12 to 3.15 in the
release that moved the images to Debian trixie). The image's own venv (`/opt/tico/.venv`) comes with it. The runner's
home volume (`/home/runner`) is kept across updates, and a Python environment there belongs to the Python that built it:

- **Tico's old mail venv** (`~/tools/mail-venv`) is deleted when the runner starts, since mail runs on the server
  now. Nothing to do.
- **A venv a bot or person made** (a project's `.venv`, say) still points at the old interpreter, which the new image
  does not have, so its `python` fails with "No such file or directory". Delete it and build it again with the image's
  Python, or let the project's own setup do so.
- **`pip install --user` packages** sit under `~/.local/lib/python3.12/` and the new Python does not look there.
  Install them again with the new Python; delete the old folder once nothing needs it.

To list what an update left behind, from the computer that runs the runner (`tico-runner` is the container's name; a
computer added with `--name` has its own):

```bash
docker exec tico-runner sh -c 'v=$(python3 -c "import sys; print(\"%d.%d\" % sys.version_info[:2])");
  find /home/runner -name pyvenv.cfg -not -path "*/node_modules/*" 2>/dev/null \
    | xargs -r grep -LE "^version(_info)? *= *$v\." ; ls -d /home/runner/.local/lib/python3.* 2>/dev/null | grep -v "python$v\$"'
```

Each line is a venv (its `pyvenv.cfg`) or a user-install folder built by another Python.

## Disk space

Health warns when a computer reports that its disk is over 85% full. A computer low on disk first cleans up what is safe
by itself ([Task worktrees](worktrees.md#low-disk)), and the warning names what that freed. Free space on that computer; for a Docker install,
`docker image prune -a` removes unused images. This can remove a cached rollback image, so the previous release may
need to be pulled again if you later roll back. Disk-space update failures say what ran out and retry when free space
increases, including while the server and computers are on different releases. Older computers that do not report disk
space keep working; they show the warning after their runner updates.

New base clones need at least 5 GB free or 10% of the workspace volume's capacity, whichever is
greater. Below that floor the computer reports `disk_low`, with the free space and space needed.
Free space on that volume to retry. Base clones absent from the computer's repository list for
30 days are removed; bot folders are left in place.

## A Mac (or Linux checkout)

The runner is a git checkout. When the server's release is newer, the runner:

1. stops taking new work and immediately returns turns parked in login, turn-share, usage or checkout queues.
   Preparation already in progress (a pull, product-file refresh, sign-in or harness start) finishes before handback;
   the start boundary prevents that turn from starting during the drain. A Git operation keeps its checkout lock
   until it finishes so the next runner does not inherit a lock. The runner resolves any start acknowledgement
   already in flight. An accepted turn gets five minutes to finish. One still running then is paused: its work and
   session are saved, and it is queued to continue once the runner is back. A turn on a fallback model, in a side
   session, in a chat that keeps no session, or beside its conversation's saved session cannot continue that way and is
   held for review, so it gets twenty minutes. While claims are closed, the runner retries any
   unanswered claim and hands back the lease it recovers. The first three planned hand-backs of a job return
   it immediately without counting against retry limits. Further hand-backs follow the usual pre-start retry policy.
   `drain_timeout_seconds` in `runner.json` replaces both limits. A requested Restart waits the same way.
   **Restart** in the app, and `tico computer restart --interrupt`, stop the running turns at once instead: their work
   goes back in the queue, except a run that may already have merged, sent or paid something, which is held for review.
   Each handback appears in run history. The limit does not cancel preparation in progress. Health still warns after 34 minutes without a completed restart;
   choosing a long drain does not extend that warning.
   Queued work says **Waiting for the computer to update: N running, M handed back** in chat and on its task;
   Health shows the same progress. Counts contain no other task's name. Older runners keep their previous
   twenty-minute claim window until they update. A requested Restart uses the same handback. A graceful container stop
   (SIGTERM) has its own fixed five minutes for running turns, whatever `drain_timeout_seconds` says, and no update ends it;
2. starts a separate update process, which fetches the tag `vX.Y.Z` from `origin` (the public repository) and
   checks that it exists and is not a tag that moved, then checks out that commit (detached);
3. re-runs the install step: `pip install -r backend/requirements.txt` when the release changed it, and gets the
   release's runner binary ([The runner](#the-runner)); when that fails it goes back to the old commit;
4. restarts the runner through its supervisor (launchd `KeepAlive` on a Mac; on Linux `systemctl --user restart` on
   the runner's systemd unit, which has `Restart=always`) and waits up to three minutes for the new process to report in;
5. if it does not, checks the old commit out again, restores the old dependencies, restarts and reports
   `rolled_back` (or `failed` if the old code does not start either). It does not retry that release for six hours,
   or until the server's release changes. A disk-space failure retries as soon as free space increases.
6. once the runner is healthy on the new release, restarts the background jobs that are installed on this Mac
   (`close-calls`, `importers`; the same `launchctl kickstart -k` or `systemctl --user restart` as
   `scripts/tico-computer restart`), so none keeps the old release in memory. A job that is not installed is left alone.
   An old `connectors` job left from before mail moved to the server is removed instead. Each job also checks the checkout's
   revision about once a minute and exits when it changes, so its supervisor starts it on the new code even after a
   `scripts/tico-computer update` or a pull by hand. Each restart is a line in the job's log
   (`scripts/tico-computer logs importers`) and in `update.log`. A Docker runner replaces its container, jobs included.

A runner's release is the one it started on, not whatever the checkout names now. The runners of several company
environments (`scripts/tico-computer -e <env> install`) may share one checkout: the first to update moves it, and each other
runner, still on the old release, finds the checkout already there, runs the install step for its own Python and
restarts onto it (with its own jobs). The same happens after a `git checkout` of a release by hand. Their updates take
turns on a lock in the checkout's git directory, so one never moves the checkout while another is mid-update.
If the Git gate stays busy for ten seconds, or Git cannot find that shared update lock, the updater exits with
a reason and lets the runner take new work. The same rule covers a ten-minute wait for another updater's checkout
lock, work still running after the drain wait, work that starts before the final check, and a release whose runner
binary is not published yet. Current Rust runners retry these delays after 2, 5, 15, 30, then 60 minutes,
capped at 60 minutes. The status file saves a `not_before` time, so a restart keeps the wait. Between tries the
runner reports `idle` for the update and takes new work. When updating against an older server, a drain that
exceeds the configured `drain_timeout_seconds` (ten minutes at least) uses the same short wait. The updater's
second check for active work also ends after ten minutes.
Active work and busy locks never count as blocked. Other causes report `blocked` only after the same cause occurs
three times in a row, or after two hours of such delays. Active work or a busy lock resets that cause history.
Blocked deferrals keep the short retry schedule, with the cause in Settings > Computers and Health. Lock waits
preserve the retry history; a new target release or a completed update clears it.
An error before the update starts uses the same wait and releases new work. This includes bad settings,
failed status reads, and locks that cannot be opened or checked. These errors count toward `blocked` and
show the plain cause. A lock that is a link, a special file, or larger than 4 KiB stays refused and untouched.
The Rust runner also saves this wait when its own lock check or updater launch fails. Polls keep the saved
retry time; they do not start a fresh wait on each check.

The updater never installs, restarts or rolls back without the shared update lock.

### Linux from a checkout: run `scripts/tico-computer install` once

A Mac has launchd to start the runner again after an update. A Linux computer running from a Tico checkout has nothing
unless you give it something, and an update that stopped the runner with no supervisor would leave the computer offline.
So a checkout runner that nothing supervises **refuses the update and says so** in Settings > Computers and Health:
"no supervisor would start this runner again after an update: run `scripts/tico-computer install` once".

Run it once on that computer, as the user the runner runs as (enroll first: [install.md](install.md#a-linux-checkout-systemd)):

```
scripts/tico-computer install            # the runner, close-calls and importers
```

It writes three systemd **user** units under `~/.config/systemd/user` (`tico-bot.service`,
`tico-close-calls.service`, `tico-importers.service`; `tico-<env>-...` for a team environment), each with
`Restart=always`, and starts them. Nothing needs root. The units set `TICO_SUPERVISED=1` and `TICO_SYSTEMD_UNIT`, which is how
the runner knows something will start it again and how the update restarts it through `systemctl --user restart`. The update
process itself runs as a transient `tico-update-<pid>-<random>` unit so the restart does not kill it. Each attempt gets
a new name, so a retry cannot collide with a unit left from an earlier attempt. A lock in the runner's state folder
keeps a second updater from running, even when the first is waiting for the checkout lock or its status is old.
The Rust runner releases its registration lock and update-lock probes directly, so a child started by another
thread cannot keep a finished operation's lock held while it waits to run.
The runner fills in missing user-bus settings from `/run/user/<uid>` and passes them to the updater. If only
`DBUS_SESSION_BUS_ADDRESS` is set, it leaves `XDG_RUNTIME_DIR` unset so systemd uses that bus address. If `systemd-run`
fails, its error is saved as one short line in Health, the computer's update status and `update.log`. A detached
process is used only for a missing command or a bus connection failure, including systemd 257's user scope bus
errors, and only if systemd confirms the runner's `KillMode` is `process` or `none`. The installed units use systemd's
default `control-group`; a detached updater would be killed on restart, so a launch failure is reported instead.
An unknown stop policy also refuses that fallback.
Linger is checked at install time; if it is off the command prints `loginctl enable-linger $USER`, because without it the jobs stop when the last session
logs out and do not start at boot. `scripts/tico-computer status`, `restart`, `logs` and `uninstall` work the same as on a Mac.

A checkout with uncommitted changes, or on a person's development branch, is refused: nothing is
stashed, reset or discarded. Settings > Status > Health > Details and Computers name the changed files until someone
commits or stashes them. The runner looks at the checkout again every two minutes and tries the update as soon as
it is clean, so a momentary change (a disk still restoring from a snapshot) costs minutes. A refused update changed
nothing, so every runner start also tries it once more, and any refusal is tried again every ten minutes while
the runner is behind and has no work running (a retry drains claims first, so it never holds new work for it).

If a bot left the install on `tico/<8-character hex id>-<slug>` or `tico-session/<task>`, a release
update can move it back onto a release. After draining work, under `tico-update.lock`, it checks that tracked
files and the index are clean and that no merge, rebase, cherry-pick, revert or bisect is in progress. Local
files that would be overwritten still block the update. It saves the current commit at
`refs/tico/recovered/<UTC timestamp>-<branch>`, keeps the original branch ref, then does the normal detached
release update and health check. Rollback still returns to the previous checkout. The recovery ref stays
after success or rollback; `git show <ref>` reads the saved commit. The update log and `update-status.json`
record “moved the install off bot branch … (kept at …)”. Health and Agent Ops name the branch and say whether
it will be recovered on the next update or what blocks it. An older updater still needs a person to switch
the install to `main` once before it can receive this fix.

`HUB_DIR` names Tico's own install, where its helper scripts live. It must never be used for bot Git work.
Bots use their own repositories and task checkouts, including when working on Tico itself. The repo guard
also refuses outside paths whose resolved Git directory or common directory is shared with the install,
including linked worktrees and `.git` pointers. For paths inside a repo, it finds and trusts only that
repo's root for the Git check. This lets the supervisor check bot-owned folders such as `playbooks/`
and `.state/`. Paths with no Git repo above them, and worktrees whose Git directory is gone, keep
their usual worktree status or Git error. Any other failed check of the install or bot repo, including
bad config, access errors and timeouts, refuses the path and says the repo could not be checked.
Only matching Git metadata is reported as shared with the install. This guard checks destinations
Tico selects; it does not isolate a bot's shell or user account.

There is one repair for Tico's own links: if every tracked change is a link from HEAD replaced by a regular file
with exactly its target's HEAD bytes, the updater restores those links under `tico-update.lock` and continues.
The target must still be unchanged, and nothing may be staged. A different file, different bytes, changed target,
or any staged change blocks the whole repair. The blocked message marks any matching flattened links by name.
A refused repair uses the same blocked-checkout status as other local changes. Busy work and locks still use
the update's usual retry delays.
Health and Agent Ops say when only flattened Tico links remain: they are repaired on the next update and need no
decision about local work. The same check applies on Mac and Linux, including `core.symlinks=false`; the repair
uses real links without changing that Git setting.
Both runners use the same repair: move each original into the checkout's Git directory under
`tico-flattened-links/<UTC timestamp>/<path>`, create the HEAD link, then check the saved bytes and index again.
The originals stay there, so an editor with an open file can still write to them after the checks. The newest
five repair backups are kept; older ones are removed after a successful repair. In a linked worktree the backups
live in its Git directory, not in the worktree's `.git` file.
If an edit or staged change arrives during the swap, restore the saved files and block the update, keeping the
backups too. The repair never writes the index. If an editor also replaces the new link, keep that replacement
in the same backup folder under a `.tico-link-replacement-...` name.

The update process logs to `state-<runner id>/update.log`; the outcome is in `update-status.json` next to it.
A repair records "restored N flattened links; originals kept in ..." with the full backup path in both.
No other local work is stashed, reset or discarded.
Bot repositories and shared or named checkouts must resolve outside the active Tico install, including through
linked parents. Template refresh also refuses file or folder links that lead outside the bot's repo; it writes
through a new file and rename in a checked folder.

The updater also keeps the instruction-link repair for tracked `AGENTS.md` and `CLAUDE.md` files
that contain exactly the committed link text. It does not run a second repair on a refused batch
of flattened target copies. Staged changes and different instruction edits stay intact.
This instruction repair's content reads are limited to 1 MiB and require regular files opened nonblocking without
following the final symlink. FIFOs, devices and oversized files stay untouched; unreadable retained
backups remain for review, without holding up the updater on a file read.
Retained backups are compared with their accepted content hash, so later releases can change or
remove the target without blocking updates. A late write to a backup still blocks the update and
names the saved file in Health. Instruction backups stay in place even when unchanged, so an open
writer can finish safely. The runner and updater register the native install's own Tico checkout,
even when it is outside the projects and state folders, so Git lock reports work during release updates.
For a linked checkout (`.git` is a file), this includes its admin and common Git directories after
checking that the worktree registration points back to the checkout. The runner passes its roots in
`TICO_GIT_OWNED_ROOTS` as a JSON list on both launch paths. Older updaters ignore it, so updates still
start if another environment moved the shared checkout to an older release.
Git lock files also stay in place: once a lock is 30 minutes old, the updater
reports its full path, age and one removal command. Check no Git is running for that repository
before running that command on the Computer.
`scripts/tico-computer update` still works by hand and still follows `main`. It ends with `tico-computer restart
all`; a `scripts/tico` from before `tico-computer` existed ends with `scripts/tico restart all`, which `scripts/tico`
still hands to `tico-computer` from a person's terminal, so that first update lands too. `tico` itself is the teamwork
CLI: `tico update` is the bots' updates, not this computer's.

A launch failure waits six hours before another attempt at the same release. A newly installed runner retries a
launch failure from an older runner build at once; if that attempt fails, the six-hour wait applies again. A dead
updater with an old `updating` status is saved as failed and follows the same wait. A live updater keeps its lock and
is left to finish. A newer server release gets a fresh attempt. Stopped cloud machines wake once per release, after
their usual 0-10 minute spread; a failed attempt at that release does not spend more starts retrying while stopped.
To recover a machine stuck on an old launcher, start it and repair the runner on that machine, or publish a newer
release with the fix so it gets a new update wake. Pushing a fix alone does not replace an already running binary.

## The server's own updater

The server's `updater` service is pinned to the same release as the server (`TICO_UPDATER_TAG`, which defaults to
`TICO_TAG`). "Update now" first downloads that release's `tico-bundle-vX.Y.Z.tar.gz` and `SHA256SUMS` (the files
`install.sh` uses), checks the checksum, and only then replaces the bundle in the install directory (`compose.yaml`,
`.env.example`, `docker/runner.compose.yaml`, `setup/`, and so on) file by file with atomic renames, so new settings and
services that need a compose change reach existing installs. `.env` is never replaced (only its `TICO_TAG` line moves).
The previous files are kept in `.bundle-previous/`. A download or checksum failure refuses the update before anything
changes; a release that does not turn healthy is rolled back, image and bundle together. Slack and the front door are
recreated from the new file when it changes them. While the server restarts, the front door holds requests for up to
30 seconds and then answers them normally ([Update](install.md#update)); with a tunnel that is the `hold` service, which
an update leaves running. The update that adds `hold` also recreates cloudflared once, after `hold` is up and answering,
so it reads its new route (`/tunnel/ingress.yml`); if `hold` cannot be pulled or does not answer, the update rolls back
and cloudflared stays on its old route straight to the server.

A cell company ([cell mode](cell.md#updates)) has no sidecar: the host's cell updater answers the same contract for it,
so it has Update now too. It runs the cell's own `update` (no bundle to replace, since the company's `compose.yaml` is
the core's); a release newer than the host's core runs with that release's own core, which the updater installs.

Before anything changes, the updater also renders the compose files with the target tag (`docker compose config`) and
refuses the update when `server`, or `slack` when it runs, would not get that release's image: an override that sets
`image:` would keep it on the old one. After the switch the server must run the image just pulled and report the target
release on `/healthz`; otherwise the update counts as unhealthy and is rolled back. If the new server container exits while
the update waits for it, or restarts twice since the wait began (a crash loop), the update stops waiting and starts the
rollback at once; the update status says why. The rollback then gives the old server its own full wait, which stops early
the same way if it crashes too. A server that runs but is slow to answer gets the whole wait.

A Docker step that runs over its time limit is named in the update status: which step ran over, and its limit in
seconds. Until the new version has passed its health and version checks, any failure rolls back like any other. After
that, a front door or tunnel that runs over its time limit is kept and named in the status, and so is a later failure
(old images not removed, another service not restarting): nothing is rolled back for it. Any other error starting the
front door or tunnel after that point still rolls back.

`GET /api/v2/system/update` also says which release the server is `running`, the one it ran `previous`ly and a short
`history`. The server writes these itself at startup, so they stay right after an update done outside the updater.

A server update never waits for running bot turns. The turns it cuts are flagged as it starts and resume on their own
after it, with no Needs you item ([how](how-it-works.md)).

Before it switches the server image, the updater takes a consistent SQLite snapshot (`sqlite3` backup API, run in the
server container) into `/data/snapshots/pre-update-<version>-<time>.sqlite` and keeps the last three. A new version can
migrate the database and then fail its health check, and the old image cannot read a newer schema, so a rollback also
stops the server (Litestream runs inside it), puts the snapshot back through a temporary file, clears Litestream's tracking directory so it does not take the restored file for a break (a readable copy of the migrated database stays beside it in a `hub.sqlite.failed-update-*` folder) and starts
the old image. Changes made between the snapshot and the rollback are not in it. Across outbound channels, a send
completed after the snapshot can lose its receipt and be sent again if the restored queue still has it pending.
Email sends share this rollback behavior across the move to the outbound queue.
The update status says which snapshot was taken and whether it was restored (`snapshot`, `restored`, and the message).
If the copy in the running server fails (with a memory limit on the server, it can be OOM-killed), the updater stops
the server and takes it again in a one-off container, so that update has a little more downtime. If the updater itself stops during that copy (the
computer restarts), it starts the previous server when it is back and says `rolled_back`; nothing in the database changed.
If you started another release by hand meanwhile, it leaves that one alone and says `failed`. If
the snapshot runs out of time or disk, fails its integrity check, or cannot be taken either way, the update does not go ahead. The restore runs in a one-off container (`docker compose run`); if it runs over its time limit,
stopping the command does not stop that container, so the updater says `uncertain` and starts the old server only once
no one-off container of the server is still running (one that was created but never started is removed). Until then the
server stays stopped and the status message says it is waiting for the one-off. Any running one-off server container
holds it, a restore you started by hand included. A restore normally takes seconds; if one has run for many minutes,
`docker ps --filter label=com.docker.compose.oneoff=True` shows it, `docker logs <id>` shows where it is, and stopping
it (`docker stop <id>`) lets the updater go on: it asks for the restore again, which changes nothing if it was done.

If the snapshot cannot be put back (a full disk, for example), the updater never starts the old release on the changed
database. The server stays stopped and the status says `failed`, why, and how to go on. The app is down then, so read
it with `docker compose logs updater`. Fix the cause, then run one command in the install folder:

```
docker compose restart updater
```

It puts the snapshot back, then starts the old release (pulling its image again if it was pruned). If the restore fails
again, the server stays stopped and the command can be run again. A restart of the computer does the same. Do not run
`docker compose up -d` before that: `.env` can still name the old release, which would start on the changed database.

The updater leaves the server and its database alone, and says so, if you started, replaced or removed the server
container by hand meanwhile. If Docker could not stop the server, the status says that it may still run the new
release; one that is healthy when the updater starts again is kept. In those cases, or if the snapshot itself is
damaged, put a snapshot back by hand (Rolling back, below).

The restore copies the migrated database into a
`hub.sqlite.failed-update-*` folder before it removes anything and puts the snapshot in place with one rename at the
end. Stopped before that rename, `/data/hub.sqlite` is the migrated database without its newest commits (the `-wal`
file is already removed; those commits are in the folder's `recovery.sqlite`), so check which one it is before the
server is used.

Upgrade the Slack gateway with the server when Slack posts move to the outbound queue. An older gateway can fail to
restart against the upgraded database. While it keeps running, it can ignore the new Slack **Never** policy and
leave new Slack posts queued until the gateway is upgraded.

After a successful update the updater replaces itself, so updater fixes reach existing installs. It pulls the new updater
image and starts a short-lived container (`tico-updater-swap`) from it, which recreates the `updater` service,
checks that the new one stays running, and moves `TICO_UPDATER_TAG` in `.env` if the install pinned it. If the new
updater does not stay up that container puts the old one back, so the install is never left without an updater; its log is
`docker logs tico-updater-swap` (`tico-updater-swap-<project>` for a second computer added with `--name`). `TICO_UPDATER_SELF=never` turns this off. The same applies to the runner computer's updater
sidecar. The last update's outcome is kept in `.updater-status.json` so the new updater still reports it.

Settings still reach the server through the explicit `environment:` list in `compose.yaml`, not `env_file: .env`, which
would also pass credentials that belong to other services (such as `CLOUDFLARE_TUNNEL_TOKEN`) into the server.

### Updating from another install

Besides the owner's **Update now**, an [update key](service-keys.md#update-keys) made by the owner can check for, start and
follow an update through the same routes and the same updater, and do nothing else. A Release Owner on one install uses
one key per install to roll a release out to all of them, canary first ([Releasing](releasing.md#the-release-owners-rollout)).
`GET /api/v2/system/update` answers with `computers`, the online computers counted by state, so the caller can see them
follow the server.

## Moving a hand-managed install onto the updater

An install run with its own `compose.override.yaml` can use **Update now**. The override may keep its environment,
volumes, entrypoint and the `cloudflared` command; it must not set `image:` for `server` or `slack`, or the updater
refuses every update. A `cloudflared` command of its own should read `--config /tunnel/ingress.yml`, the route through
`hold`; the older `/tunnel/cloudflared.yml` goes straight to the server and is no longer rewritten. Then in `.env`:

```
COMPOSE_PROFILES=cloudflared,updater    # your existing profiles, plus updater
TICO_UPDATER_URL=http://updater:8080
TICO_TAG=vX.Y.Z                         # the release running now
# TICO_UPDATER_SNAPSHOT_SECONDS=1800    # optional; a fixed time for the pre-update copy (unset: it scales with hub.sqlite)
```

and run `docker compose up -d`. From then on the updater moves `TICO_TAG`.

Before switching images the updater copies `hub.sqlite` with SQLite's online backup API, and the status shows
`snapshotting, N GB` while it does. The copy must pass `PRAGMA quick_check`, because rollback refuses a snapshot that
fails it. On a multi-gigabyte database that check takes minutes, so the time allowed for the copy is the larger of
20 minutes (1200 seconds) and 5 minutes (300 seconds) per gigabyte of `hub.sqlite`: max(1200 seconds, 300 seconds × N GB).
A 3.6 GB hub gets the 20-minute floor, 1200 seconds, because 5 minutes × 3.6 GB is 1080 seconds. Set
`TICO_UPDATER_SNAPSHOT_SECONDS` in `.env` to use a fixed number of seconds instead; a value that is not a positive whole
number is ignored, with a warning in the updater's log. If the copy and check run past the limit, the update is refused
cleanly; raise the limit for that hub rather than turning the check off.

## The runner

Every computer runs the Rust runner (`tico-runner`, from `runner-rs/`). The launchd job and the systemd unit start
`python -m runner_support run`, which execs the binary; the Docker image runs the binary directly.

- **Docker:** the image ships the binary (`/usr/local/bin/tico-runner`), built from the same tree.
- **Mac or Linux checkout:** a checkout on a release tag downloads that release's `tico-runner-<os>-<arch>.gz` from
  GitHub, checked against the release's `tico-runner-SHA256SUMS`, into `runner-rs/target/dist/`. Any other checkout
  with `cargo` on PATH builds it (`cargo build --release`). `scripts/tico-computer install` and every update get the binary
  before the runner restarts (`python -m runner_support.engine prepare`); an update that cannot get it backs out and the
  runner keeps running the old release.
- **A Mac checkout's wait for its binary:** when a release changed the runner's sources, the Mac binaries are added to
  the release after the other assets. A Mac with no `cargo` on PATH does not try for them until they are listed: its
  update waits and says why. The runner keeps the old release and takes no new work while it waits. After an hour
  without them the update fails with that reason and is tried again later. Mac builds never block the release itself.

A binary is only run when it was built from this checkout's `runner-rs` sources. When there is none and none can be
had, the runner does not start: it logs why and launchd or systemd tries again. A bot on a model CLI the runner does
not drive is not ready, with the reason on that bot; the other bots on the computer run.

The Python runner is gone; an `"engine"` setting in `runner.json` or `TICO_RUNNER_ENGINE` is not read. Python still runs
the side jobs (Close calls, meeting importers), the catalog set-up and the update process, from `runner_support/`.
`python -m runner ...`, the old forwarder that launchd plists and systemd units older installs wrote, is deleted. Since
v0.6.315 each runner start points those at `python -m runner_support`, and the server keeps a Mac or Linux computer on
its release until its runner reports starting through runner_support: Computers says "Held on <release>: its Tico
service may still use an old start command". To clear one, run `scripts/tico-computer install` on it (it rewrites and
reloads the jobs). By hand, make each job start the module `runner_support` where it says `runner` (in a plist, the `<string>runner</string>`
after `<string>-m</string>`; in a unit, `-m runner`), then reload and restart it:

- Mac: in `~/Library/LaunchAgents/team.tico.tico-*.plist`, then for each one
  `launchctl bootout gui/$(id -u)/<label>` and `launchctl bootstrap gui/$(id -u) <plist>`.
- Linux: in `~/.config/systemd/user/tico-*.service`, then `systemctl --user daemon-reload` and
  `systemctl --user restart tico-bot.service` (and any other job you changed).

A cloud machine's boot unit, `/etc/systemd/system/tico-cloud-machine.service`, is not one of those jobs and
`scripts/tico-computer install` does not touch it. It starts `python -m runner_support.cloud_machine boot`. Images
saved before v0.6.315 said `python -m runner.cloud_machine boot`, and that module is deleted with the rest of the
legacy `runner/` package. Such an image's first boot still runs, on the image's own checkout, which has the package;
once that boot moves the checkout to a release without it, any later start of the boot unit fails with "No module
named 'runner'" until the unit is moved: a retry after enrolling fails, or a reboot before the runner's first start.
The runner's start moves the unit, so a machine whose runner has started since keeps booting. The
**Starts** line on the computer's page in **Settings > Computers** says "With an old start command" while the boot unit still names the old module, and also while the last
boot's record says it came through the old package and no runner start has recorded the move since: in that second
case the unit may already be moved, and the next boot or runner start clears it. To recover a machine that does not
boot, as root: change `-m runner.cloud_machine` to `-m runner_support.cloud_machine` in that file, run
`systemctl daemon-reload`, then `systemctl restart tico-cloud-machine.service` or reboot.

Each runner start points any old unit it finds at `python -m runner_support`. On Linux one
`systemctl --user daemon-reload` follows, which each unit's next restart uses. On a Mac each helper job is reloaded
(`launchctl bootout` and `bootstrap`); the runner's own job is never reloaded from inside itself, so its new plist
takes effect at the next login or `scripts/tico-computer install`. A reload that fails puts the old file back, so the
next start tries again. A cloud machine's boot moves its boot unit the same way when it is run by hand.

## A Docker runner

The runner computer's `docker/runner.compose.yaml` has an `updater` sidecar, the same image and code as the server's
updater (`docker/updater.py`) in runner mode (`TICO_UPDATER_MODE=runner`). The runner drains the same way as a
checkout. It returns claims parked in queues, finishes preparation already in progress, and lets active turns finish.
Once all claims settle it asks the sidecar for the release its server names; it pulls `ghcr.io/ticoteam/tico-runner:vX.Y.Z`, replaces `runner.compose.yaml` with the release's copy (same checksum check, rolled back with the image), recreates the runner
container, waits up to three minutes for the container's health check, and puts the old image back if it does not
turn healthy. The runner then reports the outcome (`rolled_back`, `failed`) from the sidecar's `/status`, and does not
ask for that release again unless the failure was disk space and space has since freed. A sidecar that does not answer, or refuses the call, cannot start an update, so the runner reports `failed` ("the updater did not answer", or "the updater answered" and the status code) and keeps taking work; it asks the sidecar again on its next check. While the sidecar says `pulling` or `restarting` the runner takes no work, so the sidecar always finishes: each Docker command it runs has a time limit and is stopped when it runs over, an overrun is rolled back like any failure before the new version is healthy (after that it is kept and named, as on the server), and it says `rolled_back` or `failed` only after its last command. Stopping a command does not cancel what Docker already accepted (a stop it accepted runs to its end), so when a command that changes containers runs over, the outcome is unknown: the sidecar says `uncertain`, and the runner takes no work, whatever its version. The sidecar then recreates the runner on the old version until Docker answers and that recreate's container is the only one (an earlier stop can act only on the containers it was given, which the recreate removed), and only then says `rolled_back`, or `failed` if it is not healthy. It retries every minute, says why in its message, picks this up again after it restarts (it saves `restarting` before the switch, so an updater stopped mid-switch settles it too), and refuses a new update meanwhile. Once the runner sees `restarting` or `uncertain`, it keeps its hold in its state directory until the sidecar reports `rolled_back`, `failed` or `healthy` for that same update: a sidecar that stops answering, answers `idle` (its status lost) or reports an older update does not end it, and neither does a runner restart. The runner also keeps the hold in memory, so one it could not save (a full disk) still holds while it runs, its error says the save failed, and the save is tried again on every check (with or without an answer from the sidecar) until it is on disk; a saved hold that cannot be read holds until someone removes it. A sidecar that lost its status (it answers `idle`, for example an older updater restarted mid-switch) never reports the outcome, so that hold ends only by hand. In the install directory, check that `docker compose -f runner.compose.yaml ps -a runner` shows a single runner container, then run `docker compose -f runner.compose.yaml exec runner sh -c 'rm /home/runner/state-*/docker-update-hold.json' && docker compose -f runner.compose.yaml restart runner` (add `-f runner.override.yaml` after each `-f runner.compose.yaml` when that file is there). The same ends a saved hold that cannot be read. Removing the file alone is not enough, because the running runner saves its hold again. An updater stopped after a switch that went well also settles back to the old version and says `rolled_back`; as after any rollback, the runner does not ask for that release again, and the next release updates it as usual. Only a sidecar that does not answer when no update was changing containers leaves the runner claiming, as above. The sign-in and the bots' repositories are in the `runner-home` volume and are kept.

The Docker socket is mounted into the `updater` service only, never into the runner. The two share a `runner-control`
volume that holds a token the updater writes and the runner reads; the sidecar answers on the compose network and
accepts only `vX.Y.Z` tags of one image. A bot on the runner can therefore ask its own runner for another
release, and nothing else: the token is readable by the runner supervisor only (bots run as another user), and the sidecar refuses a release older than the one running. The Add computer command sets this up: `install.sh --runner` writes the compose file and a
`.env` with the image and updater tags pinned to the server's release ([install](install.md#linux-or-cloud-server-docker)).

A runner started with a plain `docker run` has no sidecar: it says so in Settings > Status > Health > Details, and you update it as before
(`docker pull`, then start it again). To move one onto the compose setup, run the `install.sh --runner` line from Add
computer on the same computer: it reuses the `tico-runner` volume (`TICO_RUNNER_HOME_VOLUME` in `.env`), so the sign-in,
the repositories and the enrollment stay, and the runner then follows the server.

## Pinning

Pinning keeps a computer where it is. When the server moves on it shows **Needs update** with an **Outdated** badge and
"pinned" beside it, and "Last update error: pinned to this release; the server runs X.Y.Z" under it; its owner gets no
reminder to update. Once it falls below the minimum it is paused, so pin only while you plan to update by hand.

- Mac or Linux checkout: `"pinned": true` in the runner's config (`runner.json`), or `TICO_RUNNER_PINNED=1` in its
  environment. `"self_update": false` and `TICO_RUNNER_SELF_UPDATE=0` also stop it.
- Docker runner: `TICO_RUNNER_PINNED=1` in the runner computer's `.env`, then `docker compose -f runner.compose.yaml up -d`.
  To remove the sidecar's socket access altogether, delete the `updater` service.
- The server: leave `updater` out of `COMPOSE_PROFILES`, or set `TICO_TAG` to a tag in `.env`.

## Rolling back

Automatic rollback covers a release that does not come up. To go back by choice:

- **Server:** if the release you are leaving changed the database, the older one cannot read it, so put back a snapshot
  from before that update (`/data/snapshots`, above) with every service stopped (Slack's holds the data too) and Litestream's record of the file cleared,
  or the next start can upload the restored file as if it were newer than the migrated one:

  ```
  docker compose stop
  docker compose run --rm --no-deps --entrypoint sh server -c '
    ls /data/snapshots    # pick one, then:
    cp /data/snapshots/pre-update-....sqlite /data/hub.sqlite.restoring && sync &&
    rm -rf /data/.hub.sqlite-litestream /data/hub.sqlite-wal /data/hub.sqlite-shm &&
    mv /data/hub.sqlite /data/hub.sqlite.failed-update && mv /data/hub.sqlite.restoring /data/hub.sqlite'
  ```

  Then set `TICO_TAG=vX.Y.Z` in `.env`, `docker compose pull` and `docker compose up -d`. Without a database change,
  skip the middle step. Computers newer than the server are left as they are (they still work, as long as they are at or above the minimum).
- **Mac:** `git -C <checkout> checkout vX.Y.Z`, `scripts/tico-computer restart`, and pin it (above) or the next heartbeat moves it
  back to the server's release.
- **Docker runner:** set `TICO_TAG=vX.Y.Z` and `TICO_RUNNER_PINNED=1` in `.env`, then `docker compose -f runner.compose.yaml up -d`.

## Bots follow their template

Every bot made from a template (built-in, starter or one that fills a seat) takes the newer template's files after an
update, before its first run once its computer has the new release (once per start of the runner, never mid-run).
These files are the template's: the ones its card calls Tico's own (`AGENTS.md`, `playbooks/`, `skills/`,
`.claude/skills/`), the permissions file `.claude/settings.json` (no template ships a Codex settings file), and the
template's `knowledge/` pages. A template's files include what it takes from the catalog's base and shared files
(`templates/catalog/_base/` and `_shared/`), so a change there reaches every bot made from a template that takes it. `knowledge/company.md` (written from the onboarding answers), `memory/`, `reports/`, `bot.yaml` and
anything the bot wrote itself are never touched.

A file the bot or a person changed since the bot was given it (when it was made, or by the last refresh) is kept, not
overwritten. A new template file is added. A file the template dropped is removed only if the bot never changed it. A
seat bot's `AGENTS.md` keeps its `## Job description`. The repository's `.tico-template.json` records what the bot was
given; a bot made before that record counts its first commit ("Set up ... from the ... template") as what it was given.

Every built-in bot, the ones Tico sets up itself (a template card with `bootstrap: true`), is the exception for
`AGENTS.md`, `playbooks/` and skills. When a release changes those template files, the release's text wins over
their edits, which stay in the repository's history. Today these are the Assistant, the General Manager, Agent Ops,
the Librarian, the Rules Owner, the Finance Owner, the Loop Agent and the Tools Owner.
A lasting correction to a built-in bot belongs in its template in Tico, or in its own `memory/` and `knowledge/` files.

Each refresh is a `bot.template_refreshed` event naming the bot, the release its files came from and the one they come
from now, and the files added, updated, removed and kept because they were changed. The bot's `template_version` moves
to the release (`tico bot show`, `GET /api/v2/bots/{bot}`). A bot whose template no longer exists (renamed or removed
in a release) is left as it is and reported once, as a `bot.template_missing` event. A refresh that fails for one bot
is a line in the computer's log; its other bots and the run go on (`clients/catalog.py`, `refresh`).

The computer does the refresh, so an existing company gets its first one when both its computer and its server run
the release with this change (on Tico's hosting, the company's computers update with it). An older server keeps the
files refreshed but cannot record them; the version is reported again after the computer's next start.

## Releases before 0.6.450

Tico supports v0.6.450 and later only. A server opens only a database that Tico 0.6.450 or later made or updated (one
that records every migration file `backend/migrations/retired.txt` lists), and refuses any other without changing it: "This database was made by a Tico older than 0.6.450, or not by Tico. Nothing
was changed. A database Tico 0.6.0 or later made updates in two steps: run Tico 0.6.450 on it once, then this release.
Tico 0.5 and older does not carry tasks over: set up a new company on this release."

Every place that takes a release to install or update to accepts only a release at v0.6.450 or later by semver, and
refuses anything else (an older release, a prerelease of v0.6.450 such as v0.6.450-rc.1, a malformed version) with the
reason, before it changes anything. A prerelease above the floor (v0.6.451-rc.1, v0.7.0-rc.1) is accepted. The places:
Update now and the update key (`POST /api/v2/system/update`), a target Tico support sets for a hosted server (stable
releases only), `scripts/install.sh --version` (server and runner), `install-wsl.ps1 -Version`, `setup/cell.py`
add and update, the release train and the release journey (`backend/release_floor.py`). A computer below the runner
floor gets no work, but still reads the release to update to.

## For maintainers

Bump `MIN_RUNNER_RELEASE` in the release that changes the runner/server contract, and say so in the changelog. The
standing window gives work only to computers at most `MAX_RUNNER_LAG` (15) releases behind the server, so a
compatibility path for older runners can be deleted once the server is more than 15 releases (16 or more) past the
last release whose runner needed it.
Ship the server and runner image for that release together, and expect computers to move within a few minutes of
the server's restart.

Computers shows installed and wanted releases, update state and last error. `tico_computer_list` gives each computer's
releases and update state (`current`, `update_available`, `updating`, `failed`, `incompatible` or `unknown`) in one
short row; `tico_computer_list computer=<label or id>` adds the last error.
`tico_health_check` includes that Computer detail and service errors with the next step.
