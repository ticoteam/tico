# Tico

Tico is an open-source operating system for a team of humans and bots (Apache-2.0). `README.md` says how to run it,
`docs/how-it-works.md` describes the system, and `CONTRIBUTING.md` has the full local setup and what each gate checks.

## Where work comes from
- In a person's session, work is GitHub issues on ticoteam/tico. Read `skills/tico-tickets/SKILL.md` before filing,
  picking or merging anything.
- A Tico bot's work is its task, never an issue. "A Tico bot on a Tico task" below overrides the rest of this file.

## Commands
- Set up a clone or worktree: `scripts/dev_setup.sh`. Run it again after a pull that changes a lock file. It also turns
  on the pre-push hook.
- One Python test file: `.venv/bin/python -m pytest -q -n 2 <file>`
- Web, in `web/`: `npx vitest run <file>`, `npm run typecheck`, `npm run lint`
- Format the Python files you changed: `uvx ruff@0.15.9 format <files>`
- The static checks for what you changed, as the pre-push hook runs them: `scripts/check.sh`
- Anything bigger: `python3 scripts/remote.py -- <command>` runs it on a fresh VM against the pushed HEAD. Exit 3, 75
  or 76 means there was no result, not a pass.
- A slow or stuck server: read `python -m backend.flight summary --since 30m` before guessing.

## Tests
- Run the tests for what you changed before you mark a PR ready: up to about 100 Python tests at once, under
  `nice -n 19`, with `-n 2` at most and never `-m slow`. Release validation runs the full suite.
- On a computer several bots or coding agents share, start a full suite or a cargo build through `scripts/heavy.sh`.
- Write as many tests as the change needs, each guarding a real failure: a privacy or permission boundary, migrations
  and data safety, a core task or run flow, a regression, an edge case that would lose or duplicate work. No tests of
  wording, docs or trivial getters, and no exhaustive parametrizations of one path.
- Mark a test `@pytest.mark.slow` when it needs real git, Docker, a server or a long timer.
- CI fails a change when fewer than 80% of the Python statements it adds to `backend/` and `clients/` run under its
  tests. A line opts out only with `# pragma: no cover - <reason>`.
- A test that failed and then passed on one commit is flaky: fix its cause the same day, or delete it with the reason in
  the commit body. Never rerun it until it passes, skip it, quarantine it or ship around a known failure.
  `skills/honest-code/SKILL.md` has the steps.

## Pull requests
1. Branch as `<who>/<topic>`, one ticket per PR, and open a draft: `gh pr create --draft`. A draft runs no CI.
2. When it is done, mark it ready once with `gh pr ready`. Each later push runs CI again, so batch fixes.
3. Wait for `checks` to pass on that run. A skipped run is not a pass.
4. Once it is reviewed, enqueue it once with `gh pr merge <N> --merge`. The queue tests it merged onto main.

- Never use `--admin` or the REST merge endpoint: both skip the queue.
- Rebase or merge main only when GitHub reports a conflict, never just to be current.
- If the queue removes the PR, read why, fix it and get green checks before you enqueue again.
- A red release candidate caused by your merge comes before anything else.
- Never tag: releases ship on their own (`docs/releasing.md`). `hotfix.yml` is for major production issues only.

## A Tico bot on a Tico task
- Never file, pick or close GitHub issues, and never use the tico-tickets skill.
- Test one file at a time while you work, never the whole suite by hand. Never hold a PR back for a local test slot: CI
  runs its checks.
- Branches are `tico/<first 8 of the task id>-<slug>`, as Tico's task worktrees name them.
- Tico opens the draft PR at the branch's first push and links it. Edit it with `gh pr edit`, never `gh pr create`.
- When `checks` is green at the head, put `CI checks passed at head <full sha> (<run link>)` in your reply on the task.
  Fix a red run before review. A check that did not run is "not checked", with the reason.
- Never skip the pre-push hook. If it cannot run, say on the task what is missing.
- Never enqueue or merge: Tico queues the PR when the task reaches Merge. A queue removal goes to the Release Owner.
- Never tag, and never cut, change or roll out a release.
- Never edit `.github/workflows/`: the push is refused. Say so on the task; a person lands that part.

## Hit every surface
The commonest defect in Tico is a change that works where it was tested and is missing everywhere else. Before
calling a change done, walk this list and say in the PR which entries applied:
- **Clients**: the web app at desktop and phone widths, the Electron desktop app, Slack, the `tico` CLI and the MCP tool
  table (`clients/hubtools.py`), API v2 and its spec (`backend/openapi_v2.py`).
- **Runners**: the Rust runner, on a Mac and in the Docker image.
- **Harnesses**: every harness, through the capabilities in its `runner-rs/harnesses/*.toml`, never by comparing names.
  A capability is on only when the harness really does it; unknown is reported as unknown.
- **Who acts**: a human, a bot, Agent Ops acting for a human, and an external agent over MCP.
- **Reverse states**: a way in needs a way out and a way to see it. Snooze needs unsnooze, close needs reopen,
  grant needs revoke.
- **Docs**: change the page the change makes wrong; do not add a page per feature.
- **Demo mode**: a feature with a page adds or updates its `backend/modules/demo/demo_sections/` module, and
  `test_demo_coverage.py` maps the page.

## Ways to hurt yourself
1. **Killing by pattern.** Never `pkill -f` or kill a PID found by matching a name or path: bot runs, runners and
   other worktrees' servers share this computer. Kill only a PID you started.
2. **Writing to a live install.** Never start a server against a live install's database or open it read-write,
   and never work in a bot's live checkout the runner uses. For real data, make a copy with `python -m backend.devcopy`;
   it starts in rehearsal mode, which sends nothing and refuses runners.
3. **Unbounded lists.** A list endpoint is paged and byte-capped, and tool output never goes in a list or an event.
   `backend/tests/test_payload_budgets.py` holds the limits.
4. **Real names.** Keep real team and human names, domains, buckets, credentials and customer text out of the repository
   (except the approved public customer list in `README.md`). Examples use the fictional team Acme (`acme.example`).

## Where new code goes
`scripts/landmines.py` enforces most of these, and its messages name the replacement.
- Routes: `api_routing.router()` with `deps.Injected` services, added with `api_routing.include(app, router)`.
- Background work: a lifespan worker in `backend/lifespan_workers.py`.
- Database helpers: `backend/hubdb_<domain>.py`, not `backend/hubdb.py`.
- Runner code: `runner-rs/`. `runner_support/` is frozen: no new files and no new imports of it.
- Non-Core features: `backend/modules/<area>/` (Finance, Support, Feedback, Demo), and `backend/modules/channels/` for
  Mail, Calls and Meetings, Slack and the Calendar. Core never imports one: it registers in `backend/app.py` or
  `backend/api_routing.py`, and everything else reaches Finance through `backend/area_hooks.py`.

## Conventions
- Migrations: create one with `python3 scripts/new_migration.py <name>` (`--py` for `up(conn)`). Never change an applied
  file or `baseline.sql`. Each stands alone: it must not need another unmerged migration, and pending files run even
  below applied ones.
- Lint and type baselines are one file per source file, under `baselines/`. After fixing findings, run
  `python3 scripts/lint_baseline.py --write` (types: `scripts/check_types.sh --writebaseline`). A bare `ruff check` or
  `ty check` ignores the baselines and reports every finding.
- `web/src/api/schema.d.ts` (`npm run gen:api` in `web/`) and the API spec (`python3 -m backend.openapi_v2`) are
  generated and never committed. Change the route or `backend/openapi_v2.py` instead.
- A route joins the stable API on its own decorator: `@app.get(path, **api_v2(tag, operationId, summary, answer))`
  (`backend/api_contract.py`). It also takes what FastAPI cannot see: a body read by hand, extra errors, no sign-in.
- New web calls to those routes use `operation('METHOD /path', { path, query, body }, opts)` from
  `web/src/api/client.ts`, which types them from the spec. Move a feature's older calls to it when you next touch them.
- Comments say why, in the present tense. They do not name who asked or when, narrate the change, divide sections or
  keep old code. A suppression (`noqa`, `type: ignore`, `#[allow]`) says why on the same line.
