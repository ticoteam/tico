# Contributing to Tico

Thanks for helping. Tico is released under the [Apache License, Version 2.0](LICENSE);
your contribution is under that same license. There is no separate contributor license
agreement (CLA): outside contributors sign off each commit instead (see below). Please
follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Outside contributors

1. Fork [ticoteam/tico](https://github.com/ticoteam/tico) and branch from `main`. For anything bigger than a small fix,
   open an issue first so we can agree on the outcome before you build it.
2. Run `scripts/dev_setup.sh` once, then the tests your change touches ([Running the tests](#running-the-tests)).
3. Sign off every commit with `git commit -s` ([Developer Certificate of Origin](#developer-certificate-of-origin)).
4. Open a pull request against `main` and fill in the template. A fork's pull request runs the cheap checks
   (lint, generated types, the API spec) only, so say in it which tests you ran.
5. A maintainer reviews it and, once it is approved, puts it in the merge queue, which runs the tests on the merged
   result before it lands. You never need write access, a merge command or a release step.

The sections below give the details. [How the core team works](#how-the-core-team-works) is the team's own branch,
review and merge process; you can skip it.

## Before you start

- Open an issue on [ticoteam/tico](https://github.com/ticoteam/tico/issues) that states the
  current behavior, the wanted outcome and how you will check it. Small fixes can go straight
  to a pull request.
- Report security problems privately, as described in `SECURITY.md`.

## Run from source

```bash
scripts/dev_setup.sh                           # once per clone; needs Python 3.15 or uv, and Node 24.15 or later
.venv/bin/python -m backend.demo               # the server with demo data, on port 8765
(cd web && npm run dev)                        # in a second terminal: the web app with live reload, on port 5173
```

Open <http://127.0.0.1:8765> once: it signs you in as the demo's owner, and says "Not found" until you build the web app.
Then work at <http://127.0.0.1:5173>, at that same address, since the sign-in belongs to `127.0.0.1`. The first demo start
compiles the screen relay, which needs Rust 1.92 or later on your PATH. [docs/demo.md](docs/demo.md) says what the demo
does and does not do.

## Running the tests

```bash
scripts/dev_setup.sh                           # .venv, node_modules, web/node_modules and the pre-push hook; quick when done
.venv/bin/python -m pytest -q                  # the default Python suite, in parallel (about a minute)
(cd web && npx vitest run)                     # the web app's tests (npm run typecheck and npm run lint beside them)
```

`scripts/dev_setup.sh` does only what is missing or stale, so run it again after a pull; `--rust` adds the Rust toolchain
(it does that by itself when your branch touches a Rust crate).

Run both locally before you open a pull request. GitHub Actions lints the pull request again and, once it is ready, runs its selected tests (the PR checks workflow);
the merge queue runs them again on the merged result before a change lands. The default run leaves out
tests marked `@pytest.mark.slow` (real git, Docker, servers, long timers); `python -m pytest -q -m slow` runs them,
and the release check does. Run them too when you change what they cover. To run less while you work:
`python -m pytest -q backend/tests/test_x.py` for one file. If you touch `runner-rs/`, also run `cargo check`
there. `python3 scripts/remote.py -- <command>` runs a command on a fresh VM instead: it exits 75 when it never dispatched
the run and 76 when the run ended without a result; any other code is the command's own (`--help` lists them).

## Before you push

`scripts/check.sh` is the local gate, and the pre-push hook runs it. The hook is expected in every clone, bots' included.
Turn it on once (every worktree of the clone shares the setting):

```bash
git config core.hooksPath .githooks
```

To keep heavy checks off this computer, set `git config tico.prePushRepo OWNER/REPO` for the
GitHub destination. Sign in with `gh` and enable the Remote run workflow on its main branch.
This sends committed Git objects to that repository as Actions inputs **before** the push.
Inputs, logs and artifacts can be public, even for a failed push. Each outgoing branch tip
runs on a GitHub-hosted runner (RunsOn when `TICO_CI_HOSTED=false`) using dependencies installed from
the merge base. Uncommitted files stay local. A failed or missing result, mismatched destination,
or pack larger than 64,000 base64 characters stops the push without local fallback.
`git config --unset tico.prePushRepo` restores the local gate.

Each `git push` then runs, in order: a quiet `git fetch origin main` (20 seconds at most; an offline push goes on with the
main fetched last time), `scripts/check.sh`, and `scripts/check_conflicts.sh`. A failure stops the push and prints what to
do. `check.sh` prints one line per check with its time; a check whose inputs did not change prints SKIP.

`check.sh` runs the checks CI's static job runs, on what you changed: the Python lint baseline and ruff format, shellcheck,
actionlint, the migration order, node types (the scripts/ TypeScript), the
OpenAPI spec (generated, never committed), the runner wire contract, and ty on the Python code against its baseline. It also runs cargo fmt on the Rust crates. `scripts/check.sh --all` runs every check on every tracked
file, which is what CI's static job runs on each pull request.

`scripts/check_conflicts.sh` asks git whether the pushed commit merges into origin/main. When it would not, the push stops,
the conflicting files are listed, and the fix is to rebase onto origin/main, resolve, continue and push again. It needs git
2.40 or later; an older git, or a missing origin/main, is reported as skipped and does not fail.

To push past the hook once, use `git push --no-verify`. The pull request's static checks still run on the commit.

Where the local gate differs from CI:

- Uncommitted and untracked files are checked locally; CI checks only the pushed commit. The hook says so when the tree is dirty.
- The baselines (ruff) compare with origin/main as the hook last fetched it. CI compares with the pull request's base at the time of its run, so a base that moved since the fetch can differ.
- `check.sh` uses `.venv/bin` first when there is one (`scripts/dev_setup.sh` makes it), then the Python and Node on your
  PATH. CI uses a pinned Python 3.15 venv and Node 24 with `npm ci`.
- `check.sh` runs cargo fmt on the Rust crates; CI's static job does not (the merge queue's rust lint does).
- `check.sh` collects every test file (`pytest --collect-only`, nothing run), so a test that imports a removed module fails before the push; CI finds it only in the test job.
- Tests, clippy, the desktop app and the Caddy checks are not in `check.sh`. The merge queue runs the tests a change reaches; run the ones you touched with `scripts/remote.py`.
- Diff-aware skips: a check is skipped only when no file it reads changed. A skip that should have run is a bug in its trigger.

The lint and type baselines need no merge driver: each source file's
findings are one file under `baselines/ruff/` and `baselines/ty/`, so two branches that fix different files change
different files and merge as text. (GitHub's "Update branch" button and the merge queue merge as text too; the merge
queue runs no drivers at all, which is why the baselines are split.) `ruff-baseline.toml` and `.ty/baseline.json`
are generated from those files and git-ignored: `scripts/lint.sh` and `scripts/check_types.sh` write them. The gate runs
ruff against `ruff-baseline.toml`, which extends `ruff.toml`; `ruff.toml` never refers to it. A bare
`uvx ruff@0.15.9 check` (an editor, or a plain run) reads `ruff.toml` alone and reports every finding, baselined or not,
and `uvx ruff@0.15.9 format` needs no generated file. A bare `uvx ty@1.0.0 check` similarly reads `ty.toml` alone without
the generated baseline. The generated `web/src/api/schema.d.ts` and the API spec are not committed: `npm run gen:api` in
web/ writes the first, and `python3 -m backend.openapi_v2` prints the second.
shellcheck and actionlint are pinned versions downloaded on first use and checked against their SHA-256 (see
`scripts/pinned_tool.sh`); they are cached under `~/.cache/tico/tools`.

The TypeScript that Node runs directly outside the apps (the `.cts` and `.mts` scripts under `scripts/`)
has a strict check with no baseline, `python3 scripts/check_node_types.py`: each folder's `tsconfig.json` extends
`tsconfig.node.json`, and every such TypeScript file must be in one. The web app (`web/`) and the desktop app
(`desktop/`) check their own TypeScript with `npm run typecheck`.

## API test setup

Each API test creates a fresh app, store, authentication state, registry and database. The database is a copy of a
worker-local schema snapshot (`--api-database-snapshots`, on by default in `pytest.ini`), restored with SQLite's
backup API before normal lifespan initialization: on a whole suite that halves the time of a migration per test.
`--fresh-api-databases` forces empty database paths, and direct Store/migration fixtures always initialize from
empty paths.

## Updating dependency locks

Resolve runtime packages first, then development packages against those pins. This keeps tests on the
same shared dependencies as installations. Use the supported Python version for both commands:

```bash
uv pip compile backend/requirements.in --python-version 3.15 -o backend/requirements.txt
uv pip compile backend/requirements-dev.in --python-version 3.15 -o backend/requirements-dev.txt
```

Upgrade a small compatible group with `--upgrade-package NAME` on the first command, then regenerate
the development lock. Keep major migrations separate.

### Advisory scan

`scripts/osv_gate.py` runs the pinned OSV-Scanner (`scripts/pinned_tool.sh`) over every `requirements*.txt`,
`package-lock.json` and `Cargo.lock`, the libraries in `templates/employee-repo/ui/vendor/`, and the uv
versions scripts pin. PR checks run it when one of those inputs changes, and the daily full release validation runs it
too, so an advisory published against untouched inputs shows there as a red `advisories` job. It fails only on a known
advisory, never on an older version, and prints RustSec maintenance notices without failing. It never changes a version.

- Vendoring or updating a library: set its package, version and `sha256` in `scripts/advisories/vendored.json`.
- Pinning uv in a script: list the file in `scripts/advisories/tools.json`.
- An advisory you accept rather than fix: add an entry to `scripts/advisories/allowlist.json` with the advisory id, the
  package, the lockfile or vendored file it was found in, a reason and an `expires` date no more than a year out.

The drift gate (`scripts/gates/advisory_inputs.py`) fails a pull request whose vendored files or uv pins no longer match
those two inventories. Run `python3 scripts/osv_gate.py scan` to check locally.

## Developer Certificate of Origin

Every commit in an outside contributor's pull request must be signed off, which says you wrote it or have the right to
submit it under the project's license, as set out in the
[Developer Certificate of Origin](https://developercertificate.org/). Add the sign-off with `-s`:

```bash
git commit -s -m "Fix the thing"
```

That appends `Signed-off-by: Your Name <you@example.com>`, using your git `user.name` and
`user.email`, which must be your real name and an address you use. To add it to commits you
have already made: `git rebase --signoff main` (then `git push --force-with-lease`). A pull request
with unsigned commits will be asked to sign them before it is merged.

This applies to outside contributors. Tico team members and the company's own bots commit work the
company already owns, so their commits need no sign-off, and their pull requests are never held for one.

## Pull requests

- Make the smallest change that fixes the problem, against `main`.
- High-value tests, as many as the change needs. Each one guards a real failure: a security or privacy boundary,
  data safety (migrations, backup, restore), a core contract (the updater and release path, job claim and lease,
  task writes, the API schema), a regression or an edge case that would lose or duplicate work. No tests of
  wording or docs prose, trivial getters or exhaustive parametrizations of one path. Mark a test
  `@pytest.mark.slow` if it needs real git, Docker or a server.
- The web app is TypeScript in `web/` (strict types, no `any`). `npm run build` there builds it into `build/web/`, which
  is what the server serves at `/` (`npm run dev` while editing).
- Keep the tests green, and do not add a dependency, a network call in the UI or a build step
  without saying why.
- Comments explain why, in the present tense. They do not name who asked or when.
- Keep real team names, human names, domains and credentials out of the repository. Examples use
  the fictional team Acme (`acme.example`).
- Describe the behavior change and how you checked it in the pull request.
- Fill in the template's Spec, Demo steps and Risk sections. The release notes that approvers read are built from them:
  the Spec link, the steps to see the change work in the Acme Lights demo company, and the risk level with what could go
  wrong.

## How the core team works

- Trunk-based: everything lands on `main` through short-lived branches named `<who>/<topic>`, one ticket per PR.
- Open the PR as a draft (`gh pr create --draft`). Draft PRs run no CI, so push as often as you like.
- When it is done, mark it ready with `gh pr ready`. Marking it ready starts its checks (lint and the selected tests;
  a fork's pull request runs lint and the other cheap checks only, so a green `checks` there does not mean the tests
  ran); each later push runs them again, so batch your fixes. `python3 scripts/pr_checks.py local --ready` applies the
  same selection rules on your computer first and prints a receipt line naming the head commit; when the time cap
  applies, the files it keeps can differ from CI's. It is optional, for when a heavy slot is free, and never waited for.
- Once the PR is reviewed and its `checks` pass, enqueue it with `gh pr merge <N> --merge`. The merge queue tests the PR merged onto current main before the change lands.
- After a queue failure, fix it and get green PR checks before you enqueue again.
- Enqueue once. Don't rebase or merge main just to be current; rebase only when GitHub reports a conflict.
- If the queue removes the PR, read why before you push again. Never use `--admin` or the REST merge endpoint:
  both skip the queue.
- If a release candidate goes red because of your merge, fixing it comes before anything else.

## Releases

Release notes are on each release's approval issue (label release-approval).

A release is a version tag, and contributors do not tag. Tico releases on its own, at any hour: whenever main has
merged work past the newest release and no candidate is in flight, GitHub Actions validates main's head and ships the
first green candidate to Tico Team's install (the canary). Stable (TIDY) takes it once it is approved: automatically
when its notes list no High risk item and `RELEASE_NEEDS_PERSON` is off (the default), otherwise by a person with write
access on that release's `release-approval` issue (the `approved` label, or a `/approve` comment). A hotfix is for major
production issues only. The Release Owner bot no longer tags or rolls out Tico releases; it only monitors them. The
details are in [docs/releasing.md](docs/releasing.md#the-release-train), and the approval steps are in
[docs/releasing.md](docs/releasing.md#approval).
