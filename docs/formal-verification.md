# Formal verification

Tests check the orders of events someone thought to write down. Races in Tico (a late completion, a timer set over
another, a sign-out during a send) come from orders nobody wrote down. For the handful of state machines where such an
order loses work or leaks a process, Tico keeps a small TLA+ model under `formal/` and checks every reachable state of
it with [everystate](https://www.npmjs.com/package/everystate), a TLC-compatible model checker that needs no Java.

Three tiers, cheapest first:

| Tier | What | Where | Runs |
|---|---|---|---|
| 0 | Static landmines: one-line shapes of a bug a model found | `scripts/landmines.py` | lint, every pull request |
| 1 | Models of the crown-jewel state machines | `formal/*.tla` | `scripts/check_formal.py` |
| 2 | Trace conformance: a recorded run of the real code is a behaviour of its model | `everystate conform` | `scripts/check_formal.py` |

## Running it

```sh
npm install -g everystate@0.4.3           # once; or let the script use npx
python3 scripts/check_formal.py           # every model, the trace fixtures, and fresh held.ts runs
python3 scripts/check_formal.py --offline # only an installed everystate (what the pre-push hook runs)
python3 scripts/check_formal.py --lint    # the config rules alone, no everystate needed

cd formal
everystate HeldWrites.tla                              # one model, reads HeldWrites.cfg
everystate -config HeldWrites.broken.cfg HeldWrites.tla # the same model of main before its fix
```

`scripts/check.sh` (the pre-push hook) runs the script when a file under `formal/`, the script itself, or a traced web
module (`held.ts`, `stream.ts`, `session.ts`) or its trace test changes, and only with an everystate already on the
computer: it never downloads one, and says "skipped" otherwise. GitHub CI runs the full `formal` job (all models,
fixtures, and live conform traces) on every ready pull request from this repository and on every merge queue group
(`.github/workflows/pr-checks.yml`).

Each model has two configs, and the script checks both:

- `<Spec>.cfg` sets `ApplyFixes = TRUE`, the design with its fix. It must pass (`status: ok`).
- `<Spec>.broken.cfg` sets `ApplyFixes = FALSE`, the code before the fix. Each of its promises (every invariant but
  `TypeOK`) is checked alone and must break (exit 12): a promise that cannot fail proves nothing, one bug's
  counterexample must not stand in for another's, and each counterexample is that bug's own story. A promise main keeps
  as well is named on a `\* main keeps: <Name>` line of the broken config, and must then hold there
  (`HeldWrites`'s SentInOrder).

Both set `CHECK_DEADLOCK FALSE` (a model may stop when its work is done) and differ in nothing else.

## The models

| Spec | Code | Promises |
|---|---|---|
| `HeldWrites` | `web/src/data/held.ts` | NoSilentDrop, SentInOrder |
| `LiveStream` | `web/src/live/stream.ts` | AtMostOneRetryTimer, NoTimersAfterStop, SignedOutIsQuiet, ConnectingHasOfflineTimer |
| `ExecutionSteerAndClaim` | `backend/execution.py` claim, expire, restore, complete | NoLiveJobClobber, RunningAttemptHasNoUncertainJobs |
| `CodexReleaseHost` | `runner-rs/src/hosts/codex.rs` release, `keeper.rs` | NoKillOfActiveAttempt2, NoEvictForeignSession, NoParkedProcessKilled |
| `AcpHostLifecycle` | `runner-rs/src/hosts/acp_host.rs` configure, end, give_up_on | AtMostOneLiveProcess, NoOrphanProcess, NoLeakedProcessGroup, HealthyProcessNeverDropsTurnB |
| `RunnerUpdateDrain` | `runner-rs/src/follow.rs` decide, blocks_claims | NoDoubleUpdaterLaunch, NoClaimWhileUpdating, FollowerStateConsistent |
| `TicoMeetCallAccess` | `backend/modules/channels/calls/calls.py` | RevokedParticipantIsEjected, NoEjectOfAllowedMember, NoZombieRecorder, AtMostOneRecorder |
| `TicoWebCallLifecycle` | `web/src/features/calls/session.ts` | NoCallAfterSignOut, NoLeakedMicTrack, NoGhostOnServer, NoPoisonedLoader |

Each spec's header names the function every action stands for, and what the model leaves out. The fixes the
`ApplyFixes = TRUE` side describes land in their own pull requests; until one does, that model describes the design the
code is moving to, and its broken config describes main.

Read a failure as a story in the code's words: `Init -> Hold -> StartFlush -> ClearHeld -> Hold -> SendOk` is "a write
is held, the queue starts sending it, the person signs out, a new write is held, the first send answers, and the flush
shifts the new write out of the queue unsent". Then decide against the code which side is wrong: the code, or a model
that allows a step the code cannot take.

## Stopping spec rot: everystate conform

A model that passes says nothing about code that has drifted from it. `everystate conform` closes part of that gap: it
reads a recorded run of the real code (JSON Lines, one observation per step, in the model's action and variable names)
and says whether the run is a behaviour of the model.

`web/src/data/held.trace.test.ts` drives the real `held.ts` through two schedules and, with `VITE_HELD_TRACE=1` set,
prints what it saw; the script records both fresh on every run:

- `queue`: hold two writes, flush, a network failure, flush again, a success, a refusal, then a write held and a
  sign-out. It must conform to the fixed model (exit 0).
- `clear-during-flush`: the race the model found. A write is being sent, the person signs out, a new write is held,
  the old send answers, the queue goes live again and the new write's send answers. With the queue fix the new write
  is kept and delivered, and the run conforms (exit 0). Before that fix, `held.ts` dropped it unsent at the old send's
  answer: the fixed model refuses that step (exit 20) and the model of main allows it and breaks NoSilentDrop (exit
  12), which the recorded fixture `formal/traces/HeldWrites-clear-during-flush.jsonl` still checks.
  `HELD_DROP_FIXED` in `scripts/check_formal.py` says which of the two `held.ts` does (`True` since the queue fix),
  and the check names the change when the code and the pin disagree.

Two more harnesses do the same for the other web models, and every run of each must conform to the fixed model
(exit 0):

- `web/src/live/stream.trace.test.ts` (`VITE_LIVE_STREAM_TRACE=1`, `LIVE_STREAM_TRACE <run> {json}`) drives the real
  `stream.ts` against `LiveStream.tla`. It replaces `setTimeout` with a list it fires by hand, so each step fires one
  timer, and holds the `expired` probes to answer them later. `lifecycle`: connect, an event, failures with backoff,
  offline, expiry and stop. `races`: a stop while a retry or a restart is pending, two connects overlapping, the
  restart timer firing after a failure (its `connect()` is the model's `Wake`), an `expired` probe answering after a
  wake and a failure, and a sign-out with a second probe still out.
- `web/src/features/calls/session.trace.test.ts` (`VITE_CALL_TRACE=1`, `CALL_TRACE <run> {json}`) drives the real
  `session.ts` against `TicoWebCallLifecycle.tla`, with the microphone, the server's join and the room's connect
  each answered by hand. `call`: join, leave, join again and leave while the room connects. `races`: a start overtaken
  at the microphone and a join overtaken at the server. `sign-out`: a sign-out while a call switches to another. `sign-out-live`: a sign-out in a live call, room connected
  and microphone on.
  `load-fail`: a failed LiveKit load, which must not be kept.

A step the model has no action for (a topic event, `restartLive()`, an event from a replaced stream or room) is not
logged; the harness checks that it changed nothing the model sees. What a module keeps to itself (`started`, the retry
handle, the join's step, the held stream) is left to the model.

`formal/traces/LiveStream-races.jsonl` and `formal/traces/TicoWebCallLifecycle-<run>.jsonl` are the same harnesses'
runs recorded on the code before FV-7's fixes (`df2be63930^`). Each must not conform to the fixed model (exit 20) and
must break its own promise under the model of main (exit 12): AtMostOneRetryTimer, NoGhostOnServer (`call`),
NoLeakedMicTrack (`races`), NoCallAfterSignOut (`sign-out`, `sign-out-live`) and NoPoisonedLoader (`load-fail`).

Only these schedules are checked against the code: a change to `held.ts` that alters what happens in either one stops
it conforming, so the model and the test change in the same pull request. A change that shows only in another order
of steps is the model's job, not the trace's.

`formal/traces/HeldWrites-clear-during-flush.jsonl` keeps the `clear-during-flush` run of main's `held.ts`, recorded by
the same test before the fix. It must not conform to the fixed model (exit 20) and must break NoSilentDrop under the
broken one (exit 12), after the fix lands as well: it is the bug's story in the code's own words.

Each fixture that must exit 12 names the invariant its run breaks (the last field of its `FIXTURES` entry in
`scripts/check_formal.py`), and the check reads that name from `everystate conform -json`. A run that breaks some other
promise first fails, so one bug's trace cannot stand in for another's. The layout check refuses an exit-12 fixture with
no name, or with a name its config does not check.

| Exit | `everystate conform` |
|---|---|
| 0 | the run is a behaviour of the model |
| 20 | it is not: the report names the first line that cannot be matched |
| 12 | the model allows the run, and the run breaks an invariant: the model (or the code) is wrong |

Log only what the code really knows (`heldCount()`, which sends were called, how each promise settled) and name the
action. Fix the logging before reaching for `-hidden` or `-stutter`.

## The lead ledger

A model's counterexample, a review comment or an incident is a lead: one bug in a state machine. Before calling it
fixed, check the four things that found every follow-on bug in the first sweep:

1. **Suspension.** Every point where other code runs in the middle of the change: an `await`, a lock dropped around a
   call, a timer, a second request. Re-read the state after each one (`decide()` held no lock across `outcome().await`;
   `flushHeld()` shifted the queue after `await item.send()` without asking whether it was still the same queue).
2. **Sibling.** The same shape elsewhere: the other branch, the other function that writes the same field, the other
   host. `onerror` and `probe(true)` both set `retryTimer`; `restore()` reset the primary job and forgot the steered
   ones; ACP's `end()` repeated the leak Codex's fix had closed.
3. **Exit.** Every way out (error, cancel, timeout, stop, sign-out, a newer generation) gives back what the way in took:
   timers, microphone tracks, recorders, process groups, a server-side join.
4. **State parity.** Fields that move together stay together on every path: `state == "updating"` exactly when
   `running`; `media_removed_at` cleared wherever `removed_at` is; every sign-out path clears the same things.

When a lead's shape fits on one line, it becomes a landmine (Tier 0): `jobs-update-by-message-without-attempt`,
`relay-single-header-get` and `live-timer-reassigned-uncleared` in `scripts/landmines.py`, ratcheted to today's
counts, each with its row in `skills/honest-code/LESSONS.md`.

## Model or test?

Write a model when the question is "can these steps happen in an order that breaks a promise?" and the answer depends on
interleavings: two writers of one row, an `await` between a read and a write, retries, leases, timers, a process
handed between owners. Keep it to the steps that interleave, at small bounds (two attempts, three writes): most such
bugs show at depth 10 or less.

Write a normal test for everything else: one input and its output, a branch, a format, a permission check, an edge case
of one function. And when a model finds a bug, the fix still gets a test that fails on the old code (CLAUDE.md): the
model shows the order, the test pins it in the code.

A model is not a proof of the code: it covers the model, at its bounds, under its assumptions. Say which in the pull
request, and change the model in the same pull request as the code it describes.
