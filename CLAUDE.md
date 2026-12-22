# Tico

Tico is an open-source operating system for a team of humans and bots (Apache-2.0): a FastAPI
server in `backend/`, the web app in `web/` (React, built by Vite into build/web and served at `/`), the runner in `runner-rs/` (Python helpers in `runner_support/`), the `tico`
CLI and MCP tool table in `clients/`, and the Electron desktop shell in `desktop/`. `README.md` says how to
run it and `docs/how-it-works.md` describes the system.

## Work queue
Engineering work on Tico is GitHub issues on ticoteam/tico, worked from a Claude Code session until
none are left: read `skills/tico-tickets/SKILL.md` before filing, picking or merging anything. A
Tico bot's work is its task, never issues (next section).

## A Tico bot on a Tico task
A Tico bot working a task on this repository follows these where the rest of this file differs:
- The task is the work queue. Never file, pick or close GitHub issues, and never use the tico-tickets skill.
- Run `scripts/dev_setup.sh` once in each clone or worktree, and again after a pull that changes a lock file.
- While you work, test only what the change can break, one file at a time: `.venv/bin/python -m pytest -q -n 2 <file>`.
  Never the whole suite by hand.
- PR checks run in CI; never wait for a local test slot. Push the finished draft (a draft runs no CI) and mark it ready
  with `gh pr ready`: the ready PR's checks run the light plan's tests for the diff. `python3 scripts/pr_checks.py local`
  applies the same narrowing rules, but CI caps with recent queue timings and diffs from the PR's merge base, so the
  files each keeps can differ when the time cap applies. That local run (in the computer's shared slots, `scripts/heavy.sh`) is optional: run it only when it starts at
  once, and never hold the PR back for it. When `checks` is green at the head, put
  `CI checks passed at head <full sha> (<run link>)` in your reply on the task. A red run is fixed before review; a
  check that did not run is "not checked", with the reason.
- Never skip the pre-push hook. If it cannot run, say on the task what is missing.
- Never enqueue or merge: Tico queues the PR when the task reaches Merge. Never tag, and never cut or change a release.
- Never edit `.github/workflows/`: the push is refused. Say so on the task; a person lands that part.
- Branches are `tico/<first 8 of the task id>-<slug>`, as Tico's task worktrees name them.
- Tico opens the branch's draft PR at its first push and links it: edit it with `gh pr edit`, never `gh pr create`.

## Tests
`python3 -m pytest -q` (parallel by default) runs the default Python suite, which leaves out tests marked
`@pytest.mark.slow`; the web app's tests are `npx vitest run` in `web/` (`npm run typecheck` and `npm run lint` beside
them). In a fresh clone or worktree, a bot's runner included, run `scripts/dev_setup.sh` first: runner images ship no
dev tools. On a small computer (two CPUs) run the tests you changed one at a time; the parallel suite is the release
check's job on a full-size machine. The PR checks
workflow runs the cheap checks (lint, generated types, the OpenAPI document, the wire contract, workflows, shell scripts) on each push to a
pull request, on free GitHub-hosted runners. A ready pull request from this repository also runs a light set of tests (`plan --light`: the tests its change reaches directly, the smoke set, at most twenty VMs; the Caddy image only when it touches its own inputs; `scripts/pr_checks.py` NARROW; the web app's tests related to the web files it changed), and every other job the queue runs (the Caddy image, the Rust and desktop checks, the web jobs and the formal gate) when its change reaches it, on GitHub-hosted runners, so `checks` (the one required check) passes only when they pass; a draft runs nothing, and a fork's pull request runs the cheap
checks only. A flaky test is never quarantined, skipped or retried away: a test that failed and passed on one commit is fixed at its root cause the same day, or deleted (`scripts/flake_detect.py` lists them daily in `.github/workflows/flaky-tests.yml`, which goes red on one). The merge queue runs the tests again, once per queue group on the merged result, on 4-vCPU GitHub-hosted runners: the tests a measured static
dependency map (imports, plus files run or read by path) says use the change within two levels. The queue stops at hubs such as `backend/app.py` and follows the input–hub pairs in `QUEUE_HUB_INPUTS` to their direct tests up to level three. The plan is capped at thirty-eight VMs and includes the smoke set when it drops tests. Release validation's incremental runs and its daily full run cover the rest, the Caddy image job when the change reaches
it, the Rust and desktop checks when they changed. A docs page or GitHub file runs the tests that read it. Dependency pins, conftest, pytest.ini, deleted or unparsable files
run the tests that name or read them and the smoke set (`scripts/queue-smoke.json`, checked by
the static job), never the full default suite; release validation runs it. Draft pull requests run no checks until marked ready for
review; a skipped run is not a pass. Main has no check run of its own: the queue tests each change before it lands, and
Release validation tests each candidate. Agents run the tests they touched locally before marking a PR
ready. The PR checks and the queue fail a change when fewer than 80% of the Python statements it adds to backend/ and
clients/ run under its selected tests (`scripts/diff_coverage.py`); a line opts out only with `# pragma: no cover - <reason>`
on that line. A run of up to about 100 Python tests may run locally under `nice -n 19`
with `-n 2` at most and never `-m slow`; anything bigger goes to RunsOn (`scripts/remote.py`) or PR checks. A newer push cancels a pull request's superseded run. A failed test leg cancels a queue group's whole run, so a failing group
stops at once; `checks` still runs and reports it. A pull request's legs all finish, so one run reports every failure. PR and queue runs restore GitHub's own caches, which `pr-cache.yml` fills from main. Python groups are sized from the latest successful Release validation
run's per-file timings (collected counts until timings exist) so each VM finishes in about 150 s
(`TICO_CI_JOB_SECONDS`, 150), and an interrupted Spot job is rerun automatically. Browser and system-package caches avoid apt
downloads on warm queue runs; each Install attempt is limited to five minutes, with one retry. The PR job timings check
on a queue run links the per-job timing receipt. Runner/harness changes also run conformance, including slow tests. The manually dispatched Release validation workflow runs the full release gate across isolated
RunsOn Linux VMs for an explicit immutable candidate SHA. It never runs on a schedule; the release train dispatches it (docs/releasing.md#the-release-train). The default Python suite runs in parallel in about a minute; `python scripts/release_checks.py` runs it and records
time and load. On a computer several bots share, start a full suite or a cargo build through
`scripts/heavy.sh` (`scripts/full-suite.sh` for the Python suite; `release_checks.py` and pytest in a
bot's turn do it themselves): at most `TICO_HEAVY_SLOTS` (2) such runs at once per box, at low priority, the rest waiting with
"waiting for heavy-job slot (n holders)", so start them detached. Hosted CI skips it. Release checks run off the
shared computer: `python3 scripts/remote.py -- <command>` (or `TICO_HEAVY_REMOTE=1` for anything that goes through
`heavy.sh`) runs it on a fresh RunsOn VM against the pushed HEAD, then prints its last lines and exits with its code: 75 when it never dispatched the run, 76 when the run ended without a result, and 2 for a bad command line (`--help` lists them). At most 8 remote runs of the repository go at once (`TICO_REMOTE_MAX` changes that, 0 for none); a run past the cap waits up to 20 minutes for a slot. A command that names web/ (`bash -c 'cd web && npx vitest run'`) gets web/'s packages installed first.
It needs `gh` signed in with permission to dispatch workflows; a test file or two you changed still runs locally (in a bot's
turn with `TICO_HEAVY_REMOTE=1`, a pytest run naming up to three test files stays local and a whole suite goes remote).
The never-stuck fault rig (`python -m evals.never_stuck.run`, evals/never_stuck/README.md) runs the task engine on a
fake clock and breaks things on purpose; `backend/tests/test_never_stuck_rig.py` runs its scenarios. Locally, a PR runs only the tests for what it changed; for each release, run the full suite once on its frozen candidate. `--release` runs every test (slow included, `ui-tests.cts --all`) and the Docker
whole-product checks before a tag (docs/releasing.md). There is no budget on how many tests the suite has: write as many as a change needs, as long as each one
guards a real failure (a privacy or permission boundary, migrations and data safety, a core task/run flow, a
regression, an edge case that would lose or duplicate work). No tests of wording, copy or docs, trivial getters or
exhaustive parametrizations of one path. Real git, Docker, servers or long timers go behind `@pytest.mark.slow`. `evals/agent_ops/run.py` scores a real Agent Ops
against a dev install with a real model, on demand only; `backend/tests/test_agent_ops_evals.py` is its scripted layer.
`evals/replay/run.py` replays signed real tasks on a candidate at release preparation (docs/releasing.md); its cases
hold customer text and never enter this repository.

Tests stay at zero failures. An intermittent test is fixed quickly or deleted; never rerun it until it passes, and
never ship around a known failure. If a test may fail, it shouldn't exist. A test that passes only on a rerun is flaky,
not green. Fewer strong tests beat many weak ones: a low-value test is deleted, with its reason in the commit body.
`skills/honest-code/SKILL.md` has the steps; `scripts/landmines.py` (run by `scripts/lint.sh`) holds fixed sleeps and
waits, retries, raised timeouts and `unittest.mock` to counts that only go down.

## Before you push
Turn on the pre-push hook once per clone: `git config core.hooksPath .githooks`. It is expected in every clone, bots' included.
Set `git config tico.prePushRepo OWNER/REPO` to run the heavy checks in Actions (see CONTRIBUTING.md).
Each push runs `scripts/check.sh` (the checks for what you changed) and `scripts/check_conflicts.sh`, which stops the push
when the branch would not merge into origin/main and names the files. A person may skip it once with `git push --no-verify`
(a bot never does); the PR checks run the same static checks, so a skipped failure still shows there. CONTRIBUTING.md lists where the local gate differs from CI.

## How we work
Trunk-based: branches are `<who>/<topic>` (a Tico bot's: `tico/...`), one ticket per PR. Draft PRs run no CI. The flow: open the PR as a draft
(`gh pr create --draft`) and push freely; when done, mark it ready with `gh pr ready`: its checks run the tests the PR
checks select for your diff (a fork's pull request runs the cheap checks only). `python3 scripts/pr_checks.py local --ready`
applies the same selection rules on this computer first and prints a receipt line with the head sha; when the time cap
applies, the files it keeps can differ from CI's. It is optional, for when a heavy slot is free, and never waited for. Mark ready once: each push to a ready PR runs CI again, so batch later fixes. Wait for
green `checks` on that run (not skipped), and once it is reviewed, enqueue it with
`gh pr merge <N> --merge`: the merge queue tests the PR merged onto current main before it lands. Enqueue once. No bot
enqueues: Tico queues a bot's PR at the checked head when its task reaches Merge, and a queue removal goes to the
Release Owner (docs/dev/pipelines-v3.md).
After a queue failure, fix it and get green PR checks before enqueuing again.
Don't rebase or merge main to be current; rebase only when GitHub reports a conflict. If the queue removes the PR,
read why before you push again. Never use `--admin` or the REST merge endpoint: both skip the queue.
PR checks on each push run lint, and a ready PR's selected tests. A red release candidate caused by your merge is your top priority. Releases ship on their
own, at any hour, whenever main has merged work past the newest release (docs/releasing.md#the-release-train); never
tag. Stable takes a release automatically when its notes list no High risk item; one with a High risk item, or every
one while the repository variable `RELEASE_NEEDS_PERSON` is `on`, waits for a person's `approved` label or `/approve`
(docs/releasing.md#approval). Hotfixes (`hotfix.yml`) are for
major production issues only. No bot tags or rolls out Tico releases; the Engineering pipeline's Release Owner sees
reviewed work through the merge queue.

## Hit every surface
The commonest defect in Tico is a change that works where it was tested and is missing everywhere else. Before
calling a change done, walk this list and say in the PR which entries applied:
- **Clients**: the web app at desktop and phone widths, the Electron desktop app, Slack, the `tico` CLI and the MCP tool table
  (`clients/hubtools.py`), API v2 and its spec (`backend/openapi_v2.py`).
- **Runners**: the Rust runner, on a Mac and in the Docker image.
- **Harnesses**: every harness, through the capabilities in its `runner-rs/harnesses/*.toml`, never by comparing names.
  A capability is on only when the harness really does it; unknown is reported as unknown.
- **Who acts**: a human, a bot, Agent Ops acting for a human, and an external agent over MCP.
- **Reverse states**: a way in needs a way out and a way to see it. Snooze needs unsnooze, close needs reopen,
  grant needs revoke.
- **Docs**: change the page the change makes wrong; do not add a page per feature.
- **Demo mode**: a feature with a page adds or updates its `backend/modules/demo/demo_sections/` module, and `test_demo_coverage.py` maps the page.

## Ways to hurt yourself
1. **Killing by pattern.** Never `pkill -f` or kill a PID found by matching a name or path: bot runs, runners and
   other worktrees' servers share this computer. Kill only a PID you started.
2. **Writing to a live install.** Never start a server against a live install's database or open it read-write,
   and never work in a bot's live checkout the runner uses. For real data, make a copy with `python -m backend.devcopy`;
   it starts in rehearsal mode, which sends nothing and refuses runners.
3. **Unbounded lists.** A list endpoint is paged and byte-capped, and tool output never goes in a list or an event.
   `backend/tests/test_payload_budgets.py` holds the limits.

When the server is slow or stuck, read `python -m backend.flight summary --since 30m` before guessing: it reads the
flight file, not the database.

## Refactor rules
- `desktop/` (Electron) is the single desktop shell.
- New routes use `api_routing.router()` with `deps.Injected` services and `api_routing.include(app, router)`; no new
  `install(app, ...)` closures, and no `APIRouter(` or `include_router` outside `backend/api_routing.py`.
- New background work registers in the lifespan workers (`backend/lifespan_workers.py`); no `asyncio.create_task` in
  `backend/app.py`.
- `runner_support/` is frozen: no new file in it outside its tests, and no new import of it from `backend/` or
  `clients/`. Prefer `runner-rs`.
- Core never imports a Non-Core module (Finance, Growth, Market, Calendar, Calls, Meetings, Mail, Letters, Slack,
  Granola), `finance.actions` included. Finance, the Finance Owner and Market, still at
  the top of `backend/`, register what Core calls of them in `backend/area_hooks.py`; only `backend/app.py` and
  `backend/store.py`, which build and start the app, still import them.
- New and moved Non-Core modules live in `backend/modules/<area>/` (Support, Feedback, Demo, Growth, Market and the
  external channels so far: `channels/` holds Mail, Calls and Meetings, Slack and the Calendar). Core imports none
  of them: a module registers in `backend/app.py` or `backend/api_routing.py`. Every module now registers, so a Core
  import of one anywhere else is a landmines ban, `core-imports-module` (`backend/demo/__main__.py`, the demo
  command, may import the modules it registers: all but Growth).
- Never add `flight_*` tables to `hub.db`.

`scripts/landmines.py` enforces the `runner_support/`, Core, `flight_*` and desktop rules (`skills/honest-code/LESSONS.md`
L35 to L39), the lifespan, install-closure and router rules (L40 to L42), and the `backend/hubdb.py` function
ratchet (L43: a new database helper goes in a `backend/hubdb_<domain>.py` module). The new-file rule needs a base: run
`python3 scripts/landmines.py --check --base origin/main` (`scripts/lint.sh` passes `LINT_BASE_REF`, as CI does).

## Conventions
- Create persistent schema changes with `python3 scripts/new_migration.py name` (`--py` for `up(conn)`):
  `YYYYMMDDHHMMSS_name.sql|py`, UTC. Keep applied files and checksums unchanged; never edit `baseline.sql`. Each migration
  stands alone and must not depend on another unmerged migration's schema; pending files run even below applied ones.
- Format the Python files you change with `uvx ruff@0.15.9 format <files>` before committing; `scripts/lint.sh` fails on unformatted code. Branches older than the format commit: `scripts/format_rebase.sh`.
- The Python lint and type baselines are per source file: `baselines/ruff/<path>.json` and `baselines/ty/<path>.json`. After fixing findings, run `python3 scripts/lint_baseline.py --write` (types: `scripts/check_types.sh --writebaseline`). Never commit `ruff-baseline.toml` or `.ty/baseline.json`: they are generated and git-ignored. A bare `uvx ruff@0.15.9 check` reads `ruff.toml` alone and reports every finding, baselined or not; `scripts/lint.sh` is the gate that counts them against the baseline (`ruff-baseline.toml` extends `ruff.toml`, never the other way round). A bare `uvx ty@1.0.0 check` similarly reports every finding; `scripts/check_types.sh` checks against `.ty/baseline.json`.
- Keep real team names, human names, domains, buckets and credentials out of the repository (except the approved
  public customer list in `README.md`). Examples use the fictional team Acme (`acme.example`).
- The web app (`web/`) builds into `build/web/` (`npm ci && npm run build` in web/; `npm run dev` serves it at
  127.0.0.1:5173 against a server on 8765). The server serves that build at `/` (backend/web_routes.py), and `/` is a
  404 until it is built. The icons the server's own pages use live in `backend/assets/`.
- Generated files: `web/src/api/schema.d.ts` is written by `npm run gen:api` in web/, and the API spec is generated by
  `python3 -m backend.openapi_v2` (served at `GET /api/v2/openapi.json`). Neither is committed, so never edit or hand-merge
  them: their source is `backend/openapi_v2.py`, where a rebase conflict is resolved. A route joins the stable API on its
  own decorator, `@app.get(path, **api_v2(tag, operationId, summary, answer))` (backend/api_contract.py), which also
  takes what FastAPI cannot see in the handler (a body read by hand, extra errors, no sign-in, an optional key).
- Web calls to a route in that spec use `operation('METHOD /path', { path, query, body }, opts)` from
  `web/src/api/client.ts`: schema.d.ts's ApiOperations types it from the spec, so a wrong path, parameter, body or
  answer field fails `npm run typecheck`. Use it for new calls and move a feature's calls to it when you next touch them.
- Comments say why in the present tense; they do not name who asked or when. No divider lines, no narration of the
  change, no commented-out code. A suppression (`noqa`, `type: ignore`, `#[allow]`) says why on the same line.
