# Lessons

What Tico learned the hard way about tests and checks. Each row is one lesson with the incidents that taught it. A
lesson seen twice stops being text: it becomes a rule in `scripts/landmines.py` or ruff, and the row records the rule.
`SKILL.md` stays short; the checks get stricter.

## When to write a row

In the same pull request as the fix, when any of these happens:

1. You fixed or deleted a flaky test. The row names the cause.
2. A reviewer or a second model corrected a test, a check or a comment, and no check would have caught it.
3. A check was green while the thing it checks was broken (a false green).

First search this file for the cause. If a row covers it, add your incident to that row and raise `seen` by one. Write a
new row only when none does. A preference with no incident is not a lesson and does not go here.

## Row format

One table, in id order. One line per row.

`| id | lesson | incidents | class | seen | status | where |`

- **id**: `L` and the next free number. Ids are never reused or renumbered. Failure messages cite them.
- **lesson**: one sentence in the present tense that says what to do. No names, no story.
- **incidents**: `YYYY-MM-DD #<PR>` or `YYYY-MM-DD <10-character SHA>`, separated by `; `. Every incident has one of
  the two. A few words in brackets may follow.
- **class**: `script` when a script can decide it from a diff, a file, a log or a count. `judgment` when a reader must.
- **seen**: the number of incidents in the row.
- **status**: one of
  - `open`: text only.
  - `proposed <rule-id>`: the rule is drafted in `references/rules.md` and not built.
  - `encoded <check>`: a check that blocks a merge enforces it. Name the rule id or the script.
  - `example`: a `judgment` lesson whose bad and good pair is in `references/examples.md`.
  - `retired <reason>`: no longer true or no longer needed. The row stays.
- **where**: the path the lesson is about, or the path of the check that encodes it. `-` when there is none.

## Promotion

The pull request that records an incident also does the promotion that incident triggers.

- **A `script` row reaches `seen` 2.** That pull request adds the rule to `scripts/landmines.py` (pattern, message, one
  bad and one good case in the rule's test, today's counts as the baseline) or selects the ruff rule, and sets the
  status to `encoded <rule-id>`. Existing hits go in the baseline, so adding a rule changes no other file. The rule's
  message ends `See LESSONS.md#<id>`.
- **A `judgment` row reaches `seen` 2.** That pull request adds its bad and good pair to `references/examples.md` and
  sets the status to `example`. If a script can list candidates for a reader, it also adds a report-only rule.
- **A `judgment` row reaches `seen` 4.** Text and examples are not working. Either find the part a script can decide
  and encode that, or add one line to `SKILL.md` and remove one, so the file stays under 200 lines.
- **A row is encoded.** Delete any sentence in `SKILL.md`, `AGENTS.md` or a bot template that only repeats it. The
  check carries the rule now.

## Keeping this file true

`scripts/landmines.py --lessons` checks this file on every run of the script. It fails when:

- a row's `seen` differs from its number of incidents, or an incident has no PR number or SHA;
- a `script` row has `seen` 2 or more and its status is `open`;
- an `encoded` row names a rule or script that does not exist, or a rule's message cites an id that is not here;
- a `where` path does not exist. Fix the path, or retire the row with the reason.

It also prints the number of `proposed` rows on every run, so unbuilt rules stay visible. No calendar sweep is needed:
the check runs on every pull request. When the table passes 60 rows that are not `encoded` or `retired`, merge rows
that share a cause before adding another.

## The table

Seeded 2026-11-18 from merged pull requests and commits on `origin/main` at `7e7842e5a2`.

| id | lesson | incidents | class | seen | status | where |
|---|---|---|---|---|---|---|
| L01 | A test that fails and passes on one commit is flaky. Fix its cause or delete it; never rerun or retry it to green. | 2026-11-03 #2294 (merged after rerunning one browser leg); 2026-11-12 e9dece9583 (empty commit "Re-run PR checks"); 2026-11-18 #4124 (CI retries failed tests once and passes) | script | 3 | encoded no-retry | `scripts/pr_checks.py` |
| L02 | No fixed wait in a test. Wait for the event, the drawn state or the write that the assertion needs. | 2026-10-25 #1523; 2026-10-31 #2003; 2026-11-12 #3404; 2026-11-12 #3548; 2026-11-13 #3652; 2026-11-13 #3672; 2026-11-13 #3696; 2026-11-17 #3889; 2026-11-18 #4172 (`test_needs_lane` passed before its requests arrived); 2026-12-02 245e872ec8 (the CDP test polled for its background writer instead of setting up a closed channel); 2026-12-06 82bd237bf3 (queue run 47694398730: Search showed category counts before the Files empty state was ready); 2026-12-22 35edcdb226 (queue run 50950202898: End returned during call finalization; hold transcription, then wait for the call to end) | script | 12 | encoded no-fixed-sleep-py, no-fixed-wait-ui | `backend/tests/test_needs_lane.py` |
| L03 | Assert the work done, as a count. Never assert elapsed time or a ratio of times. | 2026-11-13 #3719 (462 ms against one draw of 187 ms on a shared runner); 2026-11-18 #4189 (4 bounds on "does not wait" claims that a held Event already proved, one a per-worker deadline a fake clock makes exact) | script | 2 | encoded timing-assert | `scripts/landmines.py` |
| L04 | A test controls the application clock it reads, such as `H.now`, and measures from the record's own timestamp. | 2026-10-17 #795; 2026-10-26 #1648; 2026-11-01 #2071; 2026-11-03 #2367; 2026-11-13 #3551; 2026-11-17 #4070; 2026-12-01 9cbafeaf92, fixed in #5754 (the Messaging test’s recent fixtures fell on yesterday after midnight); 2026-12-07 4532663e9a (task list 304 refreshed its ETag across a minute boundary); 2026-12-22 a05ca88171 (queue run 51110861655: the mail burst lost its TestClient portal during process-wide time travel, so drive hold expiry through H.now) | script | 9 | encoded unseamed-clock | `backend/hubdb.py` |
| L05 | A test starts from state it made. Reset process-wide caches in an autouse fixture, and hold or await background work before asserting or closing its store. | 2026-11-29 09dbf66387 (ask-ingest timeout); 2026-10-17 #809; 2026-10-22 #1212; 2026-11-09 #3103; 2026-11-16 #3851; 2026-11-17 #3893; 2026-12-01 ffe109b511 (held email outlives its test); 2026-12-13 c6ae8bc794 (OpenAPI cache reused a fake client ID) | judgment | 8 | example | `conftest.py` |
| L06 | A test never reaches a live service. Refuse the network and use a fake or a recorded fixture. | 2026-11-08 #3044; 2026-11-09 #2859; 2026-11-09 #3060 | judgment | 3 | example | `backend/tests/live.py` |
| L07 | A fake answers the way the real thing does: same shape, same refusals, same order, and no catch-all answer. | 2026-10-18 #849; 2026-11-14 #3741; 2026-11-14 #3744; 2026-11-16 #3841; 2026-11-18 #4189 (the fake judge answered `value` as the email classifier read it; the judge answers `choice`, so every real email was held) | judgment | 5 | example | `backend/tests/helpers/fake_gmail.py` |
| L10 | A test must fail when the line it guards is removed. A bug fix names the SHA where its test fails. | 2026-11-14 #3741; 2026-11-14 #3744; 2026-11-14 #3746; 2026-11-14 #3749 (each had a mutation that survived until review); 2026-11-18 #4296 (the speech prefetch test hushed after the prefetched task finished) | judgment | 5 | example | - |
| L12 | A deleted test is named in the commit body, with why it went and what is now unchecked. | 2026-11-11 #3255 (the loss was not written down); 2026-11-11 c59f968542 (1,919 cases, empty body; one test restored 32 minutes later in 3f7a8ebffc) | script | 2 | encoded deleted-test-reason | `scripts/gates/verifier_count.py` |
| L13 | When code is removed, the tests for the paths that stay are kept and run. | 2026-11-16 #3840 (4 privacy regressions found in review); 2026-11-17 #3832 | judgment | 2 | example | - |
| L15 | A rebase or formatter run keeps every suppression the change added. Compare the counts before and after. | 2026-11-06 #2792 (a `fmt: skip` was dropped) | script | 1 | encoded `scripts/format_rebase.sh` | `scripts/format_rebase.sh` |
| L16 | A run that never ran exits non-zero and says why. | 2026-11-07 #2895 (`remote.py` exited 0 with nothing dispatched) | script | 1 | encoded `scripts/remote.py` exit 75 and 76 | `scripts/remote.py` |
| L18 | An alarm is run once against a known-red input before anyone trusts its silence. | 2026-11-18 #4128 (the main-red alarm had not fired for four red runs) | judgment | 1 | open | - |
| L19 | A guard runs on the tree that will land, not only on the pull request's old head. | 2026-10-18 #849 | script | 1 | encoded `scripts/ci/merge_commit_checks.sh` | `scripts/ci/merge_commit_checks.sh` |
| L20 | A gate whose result changes on the same base is flaky. Run it twice on one base before it blocks anything. | 2026-11-07 #2926 | judgment | 1 | open | - |
| L21 | A shipped migration is never edited. The change goes in a new migration file. | 2026-11-17 #3916 (a release rolled back; fixed by #3939) | script | 1 | encoded `scripts/check_migration_order.py` | `scripts/check_migration_order.py` |
| L22 | Two pull requests never take the same migration version. | 2026-11-04 #2454 (with #2463; main could not start) | script | 1 | encoded `scripts/check_migration_order.py` | `scripts/check_migration_order.py` |
| L25 | Wait for a value and read it in one call. A wait followed by a separate read still races. | 2026-11-17 #4002 (first fix, still raced); 2026-11-18 #4125 | judgment | 2 | example | `backend/tests/test_needs_lane.py` |
| L26 | A longer timeout is not a fix. Remove the wait, or keep the number only as a hang guard that no assertion depends on. | 2026-10-14 #503; 2026-10-20 #1013 | script | 2 | encoded no-raised-timeout | - |
| L27 | A tolerance on an exact count hides drift. Fix the input so the count is exact, or delete the test. | 2026-11-17 #4018 (`abs(more - steps) <= 5`, still on main) | script | 1 | encoded count-tolerance | `backend/tests/test_status_reads.py` |
| L28 | A failure that depends on which batch ran is a selection gap or a product bug until the file alone, with `-n 0`, passes. | 2026-11-17 #3980 | judgment | 1 | open | - |
| L29 | A test that flips can be showing a race in the product. Fix the product, and have the test hold one side until the other lands. | 2026-11-17 #3891; 2026-11-17 #3894 | judgment | 2 | example | `backend/health.py` |
| L30 | A Rust test never holds a script open for writing while another test forks. Write it with `crate::util::write_script`. | 2026-10-15 #609; 2026-11-09 3210df2026; 2026-11-29 ba0940ec7c (Antigravity readiness fixture); 2026-12-02 3abb8a9049 (Chromium launch fixture, queue run 46925943656) | script | 4 | encoded rust-test-script-write | `runner-rs/src/util.rs` |
| L31 | A module's test seam is a `def` that calls the stdlib (`def _sleep(seconds): time.sleep(seconds)`), not an assignment (`_sleep = time.sleep`) that binds the real function at import. | 2026-11-18 #4172 (an assignment seam hung a test that swaps the module's `time` for a fake clock); 2026-11-18 #4189 (4 assignment seams were left after pass 2 turned 7 into defs) | script | 2 | encoded no-assigned-clock-seam | `scripts/landmines.py` |
| L32 | An assertion passes on one outcome. An `or` between two expectations hides which one the code produced, and that one can be wrong. | 2026-11-18 #4172 (`test_stage_rule_timers` expected the wrong text; the `or` passed it) | script | 1 | encoded or-assert | `backend/tests/test_stage_rule_timers.py` |
| L33 | A ban matches every spelling of the call it bans (`setattr`, `patch.object`, `patch("a.b.c")`) and every attribute with the same harm, with a bad case for each in its test. | 2026-11-18 #4179 (`no-global-sleep-patch` was green with 7 `patch.object`/`patch(...)` sleep patches and 14 `time`/`monotonic` patches left) | script | 1 | encoded no-global-time-patch | `scripts/landmines.py` |
| L34 | A skip that fires on every CI run is a deleted test with no record. Make its premise hold in CI, or delete the test and say what is unchecked. | 2026-11-18 #4179 (`test_safe_git` skipped on every run: no git we run refuses the clone it expected refused) | script | 1 | encoded no-unreasoned-skip | `runner_support/tests/test_safe_git.py` |
| L35 | No new file goes in `runner_support/` outside its tests: build the runner side in `runner-rs`, and a server or CLI helper in `backend/` or `clients/`. | 2026-11-19 a00ce94d68 (`base_snapshot.py` added to `runner_support/` after the runner's move to `runner-rs` began) | script | 1 | encoded no-new-runner-support-module | `runner_support` |
| L36 | `backend/` and `clients/` import `runner_support` in no new place; a helper both sides need moves out of it. | 2026-11-03 52e40f3bbb (six hub and CLI files kept importing `runner_support` when `runner/` moved) | script | 1 | encoded no-runner-support-import | `runner_support` |
| L37 | Core never imports a Non-Core module (Finance, Growth, Market, Calendar, Calls, Meetings, Mail, Letters, Slack, Granola, the company page, lenses, and every package under `backend/modules/`); the module registers itself with Core (`finance.actions` was a bridge until A-3b removed it). No other module imports Finance either: Finance can be off for a company, so a module reaches it through `area_hooks.finance()` (A-5). | 2026-11-04 fd9117f952 (`execution.py` began importing `mailbox_access`) | script | 1 | encoded core-imports-app core-imports-module module-imports-finance | `backend` |
| L38 | The flight recorder's tables (`flight_*`) are made and changed only in `backend/flight.py`, in `hub.flight.db`; a migration may only drop the old copies from `hub.sqlite` (`DROP TABLE IF EXISTS`). | 2026-11-26 #5387 (the tables moved out of `hub.sqlite`, whose writers they slowed) | script | 1 | encoded no-flight-in-hub | `backend/flight.py` |
| L39 | `desktop/` (Electron) is the one desktop app: no Tauri config, crate, package, CLI, workflow or doc comes back, and a removed app's docs leave with it. | 2026-11-26 #5374 (`app/` was deleted while the README and docs still told readers to build it) | script | 1 | encoded no-tauri | `desktop` |
| L40 | Background work in the app starts as a lifespan worker (`Workers.task`, `Workers.thread`, `Workers.job`), never a raw `asyncio.create_task`: a raw task's crash is silent and shutdown never awaits it, while a worker's crash is logged, recorded and raised on Health (`worker_died`) as the others run on. | 2026-11-26 #5377 (`backend/app.py` started its lifespan loops with `asyncio.create_task`; a crashed loop died unseen and a failed start left the others running) | script | 1 | encoded no-lifespan-task | `backend/lifespan_workers.py` |
| L41 | A route module builds its routes on `api_routing.router()` with `deps.Injected` services; no new `install(app, ...)` or `register*(app, ...)` closure that adds routes to the app. | 2026-11-26 #5390 (each route module captured the app, store and auth in an `install(app, ...)` closure; `report_order.py` moved first) | script | 1 | encoded no-install-closure | `backend/api_routing.py` |
| L42 | Only `backend/api_routing.py` builds an `APIRouter` or calls `include_router`: every route is a `TicoRoute`, added with `api_routing.include`. | 2026-11-26 #5390 (on FastAPI 0.163 `app.include_router` adds one lazy entry, so the router's routes were missing from `app.routes`, the v2 document and the route lists) | script | 1 | encoded no-bare-apirouter | `backend/api_routing.py` |
| L43 | A new database helper goes in its domain module (`backend/hubdb_<domain>.py`, re-exported from `hubdb.py` when callers read it as `H.<name>`), never as a new top-level function in `backend/hubdb.py`. | 2026-11-06 9b75e18a07 (`hubdb.py` had grown to 13.6k lines and most main commits touched it; the split moved cold helpers out, with nothing to stop new ones landing back) | script | 1 | encoded no-new-hubdb-def | `backend/hubdb.py` |
| L44 | Keep unrelated background work out of tests. Before fixture teardown, run real shutdown and wait for any background work the test started. | 2026-11-28 22fdcb18b4 (a recorder replaced background shutdown and left a Finance worker with a pooled connection open); 2026-12-01 57c0be5f1c (validation 46721061863 caught the voice warmup holding a pooled read); 2026-12-02 910d6c399e (a calendar follower still held a pooled read during teardown in queue run 46794981238); 2026-12-02 e913ddd90b (validation 46880358557 caught a Meet space-lock worker holding a pooled read); 2026-12-07 d3696d7fd5 (queue run 47782939513 caught voice warmup holding a pooled read in the Meet ringing test); 2026-12-22 44d7928bfb (queue run 51116379503: Config started a release check that was still running at usage-count teardown); 2026-12-22 eb81ed7d8a (queue run 51169894185: a live call started alongside a scheduled call warmed voices past teardown) | judgment | 7 | example | `backend/tests/test_scheduled_calls.py` |
| L45 | A throttle test advances its clock across the boundary and settles unanswered commands on their own event loop before that loop closes. | 2026-11-28 79a314dbd4 (a second screenshot leaked into the next test's app startup) | judgment | 1 | example | `backend/tests/test_browser_commands.py` |
| L46 | Before pressing Enter to send in a browser journey, wait for the same composer's Send button to become enabled. | 2026-11-29 373fe0eb26 (the chat draft was editable while sending was disabled) | judgment | 1 | open | `web/e2e/journeys.ts` |
| L47 | An `UPDATE jobs` keyed by `message_id` also names the attempt that owns the job (`AND attempt_id=?`), or keys it by `id`: a job moves to a newer attempt while its message stays the same. | 2026-11-29 #5613 (a late `complete()` of an expired attempt marked the steered job a newer attempt was running as completed; `ExecutionSteerAndClaim.tla` found it at depth 11) | script | 1 | encoded jobs-update-by-message-without-attempt | `formal/ExecutionSteerAndClaim.tla` |
| L48 | A header that may come as several lines (`X-Forwarded-For`, `Connection`) is read with `get_all`, never `get`, which sees only the first line. | 2026-11-29 #5617 (the relay's gateway kept only the client's own first `X-Forwarded-For` line and passed hop headers named on a second `Connection` line) | script | 1 | encoded relay-single-header-get | `relay-rs/src/gateway.rs` |
| L49 | A timer handle is cleared (`clearTimeout`) just before it is assigned again: the old timer still fires otherwise. | 2026-11-29 #5613 (`probe(true)` and `onerror` in the live stream set `retryTimer` over a pending one, which reconnected after `stopLive()`; `LiveStream.tla` found it at depth 6) | script | 1 | encoded live-timer-reassigned-uncleared | `formal/LiveStream.tla` |
| L50 | Read-only checks against one seeded demo share one app lifespan so route registration does not repeat for each subtest. | 2026-11-30 a5787d9c6d (the worker timed out during route construction) | judgment | 1 | open | `backend/tests/test_demo_coverage.py` |
| L51 | When a migration adds a foreign key to tasks, classify its rows in task deletion and run the foreign-key inventory test even if the queue plan omits it. | 2026-11-30 #5689 (selection depth omitted the task deletion inventory) | script | 1 | encoded `scripts/pr_checks.py` | `backend/tests/test_task_delete.py` |
| L52 | Apply a monotonic cooldown only when there is a recorded attempt. Zero is a valid timestamp. | 2026-11-30 d1d26e938f (three mailbox tests ran before the clock reached the cooldown duration) | judgment | 1 | open | `backend/gmail_watch.py` |
| L53 | Capture a settled browser journey screenshot with Playwright's `animations: 'disabled'` option when motion itself is outside the check. | 2026-11-30 26cd9c6e95 (validation 46538923458 timed out after the media viewer assertions while waiting for all page animations) | script | 1 | encoded no-e2e-wait-or-animated-screenshot | `web/e2e/journeys.ts` |
| L54 | In a demo seed, advance the simulated clock between real runner claims at a cadence that maintains contact without replaying every empty poll. | 2026-12-01 13bae427da (demo coverage worker died at the watchdog in validation 46580476064) | judgment | 1 | open | `backend/modules/demo/demo_sections/schedules.py` |
| L55 | Let a tracker snooze's background list refresh settle before replacing the fetch fixture, and drive the Done swipe's animations with the test clock before checking its read budget. | 2026-12-03 a275d7f21c (queue run 47169398917 counted an extra Needs you read) | judgment | 1 | retired tracker removed | - |
| L56 | Scope diagnostic assertions to the request under test. The process-wide warning count includes other components. | 2026-12-04 5ec084d994 (queue run 47425243188 counted a census write-lock warning as a disconnect failure) | judgment | 1 | open | `backend/tests/test_flight.py` |
| L57 | Wait for a detached fake service to signal its listeners are bound before its first client connects. | 2026-12-06 1ad761c594 (release validation 47691334280 cloned before the fake Git server listened) | judgment | 1 | open | `runner_support/tests/test_isolation_docker.py` |
| L58 | Drive the backstop clock while the stream is stopped, then open a fresh source before feeding its ready frame. | 2026-12-07 #6230, 901aeb40d6 (connection timeout and randomized backoff could leave only a closed source at the tick) | judgment | 1 | open | `web/src/live/fault.test.tsx` |
| L59 | Wait for upload metadata to settle before recording attachment storage calls. | 2026-12-09 4bf8e6b70d (validation 48234346729: the media worker read the uploaded PNG while the test measured comment replay) | judgment | 1 | open | `backend/tests/test_visuals_write_lock.py` |
| L60 | Drive the flight recorder directly when asserting records queued for the file writer. | 2026-12-09 0827496202 (validation 48308001013: the lifespan worker drained the queue before the test read it) | judgment | 1 | open | `backend/tests/test_flight.py` |
| L61 | Track WriterGate admission on the thread doing the storage call. | 2026-12-11 71a78d3ecb (queue run 48688018912 saw a shared queue occupied during visual preparation outside the gate) | judgment | 1 | open | `backend/tests/test_visuals_write_lock.py` |
| L62 | Count reads of the endpoint under test and wait for the UI to show the response. | 2026-12-11 915007a39d (queue run 48798021385 counted all fetches while testing Outline recovery) | judgment | 1 | open | `web/src/conversation/Conversation.test.tsx` |
| L63 | Run Python import footprint probes without site startup so coverage cannot preload the modules they check. | 2026-12-14 135ed0d030 (queue run 49397772095 loaded hashlib before CLI startup) | judgment | 1 | open | `clients/tests/test_hubcli_sections.py` |
| L64 | Keep rolling-window inputs steady on both sides of a cooldown assertion when the fake clock crosses a bucket boundary. | 2026-12-15 23265e97b0 (validation 49450819367 crossed an hour and dropped a required saturation sample) | judgment | 1 | open | `backend/tests/test_cloud_machines_autoscale.py` |
| L65 | Give each fake-clock fleet its own Base wait history so a later test starts with its own pressure. | 2026-12-15 481d4de230 (queue 49625342316: a wait from the preceding fleet moved a bot before the autoscale test seeded pressure) | judgment | 1 | open | `backend/tests/test_compute_pool.py` |
| L66 | Check the scheduler's run history when a job shares a configuration lookup with other callers. | 2026-12-18 d8c5c64d5d (queue 50217822710 counted an extra billing key lookup as a billing run) | judgment | 1 | open | `backend/tests/test_scheduler.py` |
| L67 | Keep elapsed-time database maintenance out of a seeded SQL fault schedule. Use SQLite's synchronous checkpointing in the rig. | 2026-12-22 5d3630e388 (queue run 51100814537: a checkpoint thread took the crash armed for a rig statement) | judgment | 1 | open | `backend/tests/test_never_stuck_rig.py` |
| L68 | Threaded API tests control the application clock and leave the event loop on real time. | 2026-12-22 5ee3906640 (queue run 51111408350: the event loop read the patched clock before time-machine installed its coordinates); 2026-12-22 b1c1d42704 (queue run 51118918293: the mail retry and snooze tests lost the TestClient event loop during process-wide time travel); 2026-12-22 6489e105b0 (queue run 51135174406: the storage test lost its TestClient event loop while freezing time for the signed-link expiry check); 2026-12-22 e00ad33905 (queue run 51152604730: Gmail watch lost its TestClient event loop after a process-wide clock freeze); 2026-12-22 0777377d47 (queue run 51157293192: the hold-expiration assertions passed and TestClient teardown lost its event loop); 2026-12-22 695a1e59d8 (queue run 51135841386: Contacts lost its TestClient event loop while checking Finance grant expiry) | script | 6 | encoded no-time-machine-with-api | `backend/tests/test_quarantine_stops.py` |
| L69 | Start the database once, check transport readiness separately and fail on process exit or authentication errors. | 2026-12-22 0777377d47 (run 51158956866 lost the MongoDB startup error while waiting for a ping) | judgment | 1 | open | `backend/tests/test_mongodb.py` |
| L70 | Use a store without app workers for a failed snapshot test that must borrow the same connection again. Refuse BEGIN on that connection through SQLite. | 2026-12-22 eb81ed7d8a (queue run 51169894185: the file metadata worker borrowed from the pool while the test replaced its checkout and return methods) | judgment | 1 | open | `backend/tests/test_visibility_and_org_chain.py` |
| L71 | Check that a harness starts in its own session when turn cleanup follows session membership. A separate process group alone leaves it in the runner's session. | 2026-12-23 21590917e2 (validation 51363596896: Pi failed after restart during another turn's cleanup) | script | 1 | encoded no-setpgid-in-runner-hosts | `runner-rs/src/hosts/isolationtests.rs` |
| L72 | Check whether a stale rewrite was stored before an Inbox read can queue a fresh one. Return different answers for the two inputs and verify which reaches the card. | 2026-12-26 167bb315f2 (validation 51905572446 found a rewrite on a card the test expected to be empty) | judgment | 1 | open | `backend/tests/test_inbox_rewrite.py` |
| L73 | Attach rejection assertions to all pending promises before releasing the work that can reject them. | 2027-01-01 728fcc065e (queue run 53148295699 saw the sign-in callback reject before the test observed it) | judgment | 1 | open | `clients/js/tico-client.test.mjs` |

## Ids not used

These ids came from the research notes and were not kept. The numbers stay unused.

- L08 (no doubles of our own code) and L14 (every suppression says why): owner rulings with no incident. They are
  HC-3 and HC-5 in `SKILL.md`, and rules in `references/rules.md`.
- L09 (a regression test fails on the old code): merged into L10.
- L11 (line coverage is not proof) and L24 (a report says what ran): no incident where it went wrong. Kept as text in
  `SKILL.md`.
- L17 (a cancelled leg is not a pass): no pull request or commit to cite. The `checks` job now names the failed leg.
- L23 (SQL changes show a query plan): not about tests or checks, and no incident.
