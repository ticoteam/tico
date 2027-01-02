"""Incremental release validation (docs/releasing.md#incremental-validation).

At most ONE full Release validation (ci.yml's whole gate) is dispatched automatically in any 24 hours, whatever its
outcome (full_within_day). The anchor is the newest full validation of those 24 hours that ran the suite to an answer
whose commit main still contains: a green one, or a red one naming its failures. It is the anchor whichever release it
validated, and the day's other candidates run only what their diff from it selects. A cancelled full run, or a red one
with unnamed failures (a build, a VM, a startup failure), is no anchor, and it allows no second full run: the train
waits, and a person runs Release train by hand to validate again (a manual run dispatches as it does today). Once the
full run is a day old, the train may dispatch one again. A candidate after the anchor runs only what its diff from the
anchor selects (scripts/pr_checks.py selection, the merge queue's rules, never the full suite), the product part (the upgrade journey and the Docker smoke checks) when its previous release differs from the anchor's, the image builds (every candidate: the Dockerfile copies the whole tree), and
the failures carried: a red anchor's, and the newest red validation's since it. A red validation is not run again until
a commit since it selects one of its failures; until then the train waits. A green validation after it (full or
incremental, of a commit main still contains) supersedes it. A red that only its infrastructure failed (a Spot VM taken, a registry pull refused or rate limited, a
runner lost: infrastructure_red) has its failed jobs run again once instead, whatever its diff selects.

The decisions here are pure. The GitHub reads (runs, job logs) come from scripts/release_train.py, and the checkout's
diff and selection from Checkout below, so the unit tests and the replay run the same code.
"""

import argparse
import ast
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_checks  # beside this module; stdlib only

ROOT = Path(__file__).resolve().parents[1]
ANCHOR_AGE = timedelta(hours=24)
PRODUCT = "product"
# What the product part runs besides the images: the Docker isolation suite and its fakes, and the journey. A change to
# one selects the product part, so a fix to a red isolation or journey check wakes the train (v0.6.83 waited on #4413).
PRODUCT_INPUTS = (
    "backend/migrations/",
    "scripts/check_migration_speed.py",
    "scripts/release_checks.py",
    "runner_support/tests/isolation/",
    "runner_support/tests/test_isolation_docker.py",
    "scripts/journey-test.sh",
)
# The web app's journeys (ci.yml web-journeys): every validation runs them, outside the gate's matrix, on three VMs
# (web-journeys-1 to -3; one VM named web-journeys in older runs). What they run is the app's build and the server it
# talks to, so a change to either selects them: a fix to a red journey wakes the train.
WEB = "web-journeys"
WEB_JOB = re.compile(r"web-journeys(-\d+)?")
WEB_INPUTS = (
    "web/",
    "backend/",
    "evals/redesign/",
    "scripts/ci_install.sh",  # its install: the root's npm and Playwright, the browser's system packages
    "scripts/playwright-system-packages.json",
    "package.json",
    "package-lock.json",
)
IGNORED_JOBS = {"release-check", "test-timings", "api-spec"}  # a consequence of a failed part, or optional
# Gate parts no validation runs any more, read only in older runs: the desktop part (cargo test of app/) was retired.
# A commit can no longer fix or select its failure, so it names nothing, and it never hides the other parts' failures.
RETIRED_JOBS = {"desktop"}
# Paths whose changes require a longer canary soak (RISKY_DWELL in release_train.py) before promoting to stable.
RISKY_PATHS = (
    "backend/migrations/",
    "contracts/runner/",
    "backend/runner_wire.py",
    "runner-rs/src/wire.rs",
)


def risky_diff(changed_files):
    """Whether any path in `changed_files` touches a schema migration or runner wire contract."""
    for path in changed_files or ():
        for entry in RISKY_PATHS:
            if entry.endswith("/") and path.startswith(entry):
                return True
            if path == entry:
                return True
    return False


FAILED = {"failure", "cancelled", "timed_out", "startup_failure", "action_required"}
RUNNER = "4cpu-linux-x64"
MATRIX_KEYS = ("name", "part", "shard", "workers", "runner", "binaries")
JOB_NAME = re.compile(r"python-\d+|conformance|contracts(-\d+)?|product")
TOKEN_PYTEST = re.compile(r"\bFAILED (\S+?)::")


def failure_tokens(text):
    """The tests a gate log names as failed: pytest files (`backend/tests/test_x.py`). Empty when the log names none."""
    return {match.group(1) for match in TOKEN_PYTEST.finditer(text or "")}


def failed_tokens(jobs):
    """What a red validation's failed jobs name, from (job name, log text) pairs: a set of tokens, or None when some
    failure cannot be named (a build, a VM, a log with no failing test), so any commit could be the fix."""
    tokens = set()
    for name, log in jobs:
        if name in IGNORED_JOBS or name in RETIRED_JOBS:
            continue
        if name == PRODUCT:
            tokens.add(name)
        elif WEB_JOB.fullmatch(name):
            tokens.add(WEB)
        elif re.fullmatch(r"python-\d+", name):
            found = failure_tokens(log)
            if not found:
                return None
            tokens |= found
        else:
            return None
    return tokens


# What GitHub and RunsOn say when a validation's machine or registry failed it, not its code (in a failed job's
# annotations): a red whose every failed part says one of these, or failed only because an image build did, has its
# failed jobs run again once (release_train.plan_step). The causes are what the train's log and issue count.
INFRASTRUCTURE = (
    ("Spot interrupted", re.compile(r"AWS interrupted the EC2 Spot instance", re.I)),
    ("registry rate limited", re.compile(r"toomanyrequests|reached your (?:unauthenticated )?pull rate limit", re.I)),
    ("registry pull denied", re.compile(r"pull access denied for \S+", re.I)),
    (
        "runner lost",
        re.compile(
            r"runner: .{1,80} lost communication with the server|The runner has received a shutdown signal", re.I
        ),
    ),
)
# A product part that failed only because an image build did: it waits for the images before its gate starts (ci.yml).
CONSEQUENCE = re.compile(r"An image build did not succeed")
# The gate parts whose receipts infrastructure_red reads; desktop stays so an older run's retired part still reads
# as a gate (JOB_NAME, what a new plan may name, leaves it out).
GATE_JOB = re.compile(r"python-\d+|conformance|contracts(-\d+)?|product|desktop")


def infrastructure_cause(messages):
    """(cause, the message that says it) for the first of a job's annotation messages that names an infrastructure
    failure, or None."""
    for message in messages:
        for cause, pattern in INFRASTRUCTURE:
            if pattern.search(message or ""):
                return cause, " ".join((message or "").split())[:200]
    return None


def gate_answered(receipt):
    """Whether a gate part's receipt (hosted_release_check.py's run.json) shows its gate ran to a failing answer, or
    crashed: a real failure, whatever went wrong with the machine afterwards. {} is a report without a receipt (the gate
    never started); None, a report that could not be read."""
    if not receipt:
        return False
    return "error" in receipt or (receipt.get("gate_state") == "finished" and receipt.get("gate_exit") != 0)


def infrastructure_red(parts):
    """Whether a red validation failed on its infrastructure alone, from (job name, annotation messages, receipt) for
    its failed parts (fail fast's cancellations left out, as failed_tokens reads them). The receipt is a gate part's
    run.json from its report: {} when the report has none (the gate never started), None when the report cannot be read.
    Returns [(job, cause, message)] for the parts infrastructure failed, or None when any part failed some other way,
    or none on infrastructure: a test failure is never run again (AGENTS.md). A gate part counts only when its receipt
    shows the gate did not run to a failing answer, because a runner lost after a test failed says "lost" too; with
    no readable receipt it does not count. Product failing because an image build did comes back with it."""
    found, consequences = [], 0
    for name, messages, receipt in parts:
        if name in IGNORED_JOBS:
            continue
        gate = GATE_JOB.fullmatch(name) is not None
        if gate and gate_answered(receipt):
            return None
        cause = infrastructure_cause(messages)
        if cause and (not gate or receipt is not None):
            found.append((name, *cause))
        elif name == PRODUCT and receipt is not None and any(CONSEQUENCE.search(m or "") for m in messages):
            consequences += 1
        else:
            return None
    if not found or (consequences and not any(name.startswith("images") for name, _, _ in found)):
        return None
    return found


def anchor_of(records, now, contained, named, complete=lambda record: True):
    """The anchor: the newest validation, full or incremental, that finished within the last 24 hours (by finish time),
    whose commit main still contains, and that ran the suite to an answer: green, or red naming its failures. A green
    incremental validation covers its own diff from its anchor, so the chain of incrementals anchors the next one.
    `named(record)` gives a red record's failed tokens (a set; None when a failure cannot be named). A cancelled run, and a red one with unnamed
    failures (a build, a VM, a startup failure), is no anchor; full_within_day still counts it, so no second full run is
    dispatched on its account. Returns the record with its "failed" tokens (empty when green), or None. `records` are
    every release's validations (validation_record in release_train): the anchor may have validated an earlier
    release. `complete(record)` is False for a red run that fail fast cut short (ci.yml's gate cancels an incremental
    validation's other parts at its first failure): it ran only part of its suite, so it is no anchor either; the next
    validation selects from the anchor before it, which still covers its diff."""
    candidates = [
        record
        for record in records
        if record["status"] == "completed"
        and record["conclusion"] != "cancelled"
        and record["finished"] is not None
        and now - record["finished"] <= ANCHOR_AGE
    ]
    for record in sorted(candidates, key=lambda item: item["finished"], reverse=True):
        if not contained(record["sha"]):
            continue
        if record["conclusion"] == "success":
            return {**record, "failed": set()}
        if record["conclusion"] in FAILED and complete(record):
            failed = named(record)
            if failed is not None:
                return {**record, "failed": failed}
    return None


def full_within_day(records, now):
    """The newest full validation that finished within the last 24 hours, whatever its outcome (a cancelled one, or a red
    one with unnamed failures, too), or None. While it exists the train dispatches no full validation automatically:
    a person runs Release train by hand to validate again. `records` are every release's validations, as anchor_of
    reads them."""
    finished = [
        record
        for record in records
        if not record["incremental"]
        and record["status"] == "completed"
        and record["finished"] is not None
        and now - record["finished"] <= ANCHOR_AGE
    ]
    return max(finished, key=lambda item: item["finished"], default=None)


def anchor_open(records, anchor, contained):
    """Whether the anchor is a red validation that no later green one supersedes (full or incremental, of a commit main
    still contains): its failures are then carried, and red_rule applies to it. `records` are newest first."""
    if anchor is None or anchor["conclusion"] not in FAILED:
        return False
    for record in records:
        if record["id"] == anchor["id"]:
            return True
        if record["status"] == "completed" and record["conclusion"] == "success" and contained(record["sha"]):
            return False
    return False


def red_since(records, anchor, contained):
    """The newest red validation that no later green one supersedes, or None. Reds count back to the anchor when there is
    one, else back to the newest green validation of any release. A green validation (full or incremental, of a commit
    main still contains) supersedes the reds older than it. Reds carry across releases: a red nothing later passed is
    still main's failure, and dropping it at the next release would leave its failure unrun. `records` are newest first,
    as anchor_of reads them."""
    for record in records:
        if anchor is not None and record["id"] == anchor["id"]:
            return None
        if record["status"] == "completed" and record["conclusion"] == "success" and contained(record["sha"]):
            return None
        if record["status"] == "completed" and record["conclusion"] in FAILED:
            return record
    return None


def names(items):
    items = sorted(items)
    return ", ".join(items[:3]) + (" and %d more" % (len(items) - 3) if len(items) > 3 else "")


def red_rule(red, head, since_red):
    """Whether the train runs head again after a red validation, and the line it logs.

    `red` is the red validation (sha, url, conclusion, failed: a set of tokens, or None when unnamed); `since_red` is the
    tokens the commits since red select (None when their diff could not be read). A red whose head is still main's head
    waits for a push. One with no named failure runs again on the next commit. Otherwise it runs when a commit since red
    selects one of its failures, and waits (saying so) when none does."""
    short = red["sha"][:12]
    if red["sha"] == head:
        return False, "main's head %s ended %s (%s): the next push to main validates it again" % (
            head[:12],
            red["conclusion"],
            red["url"],
        )
    failed = red.get("failed")
    if not failed:
        return True, "main moved on from %s (%s), which names no failure a commit could fix: validating %s" % (
            short,
            red["url"],
            head[:12],
        )
    if since_red is None:
        return True, "main moved on from %s (%s) and its diff could not be read: validating %s" % (
            short,
            red["url"],
            head[:12],
        )
    hits = failed & since_red
    if hits:
        return True, "a commit since %s selects what failed there (%s): validating %s" % (
            short,
            names(hits),
            head[:12],
        )
    return False, "no commit since %s selects what failed there (%s): the train waits for such a commit" % (
        short,
        names(failed),
    )


def selection_tokens(selected, changed):
    """What a selection runs, as the same tokens failure_tokens reads from a log."""
    tokens = set(selected["python"])
    if selected.get("contracts"):
        tokens |= set(pr_checks.CONTRACT_TESTS)
    if selected.get("conformance"):
        tokens.add(pr_checks.CONFORMANCE)
    if selected.get("caddy") or any(name.startswith(PRODUCT_INPUTS) for name in changed):
        tokens.add(PRODUCT)
    if any(name.startswith(WEB_INPUTS) for name in changed):
        tokens.add(WEB)
    return tokens


def load_tables(path, root):
    """The measured seconds the groups balance with (scripts/test-timings.json): `seconds` for python files (the default
    run's and the release gate's), and `slow_only` the python files the release gate collects only because every one of
    their tests is slow. A file the default table lacks is not slow-only by that alone: the default table is recorded
    from older runs."""
    table = json.loads(Path(path).read_text())
    default, release = (dict(table.get(key, {})) for key in ("default", "release"))
    only_release = set(release) - set(default)
    slow_only = {name for name in only_release if slow_marks(Path(root) / name)[1]}
    return {"seconds": {**release, **default}, "slow_only": slow_only}


def _is_slow_mark(node):
    return isinstance(node, ast.Attribute) and node.attr == "slow" and _attr_name(node.value) == "mark"


def _attr_name(node):
    return node.attr if isinstance(node, ast.Attribute) else None


def slow_marks(path):
    """(has_slow, all_slow) for a python test file, read from its AST (a string that mentions a mark does not count):
    has_slow if any `pytest.mark.slow` appears; all_slow if the module's pytestmark is slow or every test function's own
    decorators are. A parametrised test with some slow cases is not all_slow, so it stays in the python lane too."""
    try:
        tree = ast.parse(Path(path).read_text(errors="replace"))
    except (OSError, SyntaxError):
        return False, False
    has = any(_is_slow_mark(node) for node in ast.walk(tree))
    module = [
        statement.value
        for statement in tree.body
        if isinstance(statement, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in statement.targets)
    ]
    if any(_is_slow_mark(node) for value in module for node in ast.walk(value)):
        return True, True
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test")]
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            functions += [
                item for item in node.body if isinstance(item, ast.FunctionDef) and item.name.startswith("test")
            ]
    all_slow = bool(functions) and all(
        any(_is_slow_mark(d) or (isinstance(d, ast.Call) and _is_slow_mark(d.func)) for d in fn.decorator_list)
        for fn in functions
    )
    return has, all_slow


def native_test_files(files, root):
    """The files of `files` that run the release's native binaries, read in `root` (pr_checks holds the rule
    release_checks uses for the full gate's shards, so both pick the same files; CI checks this module out with only
    pr_checks.py beside it)."""
    return pr_checks.native_test_files(files, root)


def has_slow_tests(path):
    """Whether a python test file marks a test slow: its slow tests run in the contracts lane (-m slow)."""
    return slow_marks(path)[0]


def job(name, part, files=(), workers="4", **extra):
    return {
        "name": name,
        "part": part,
        "shard": "",
        "workers": workers,
        "runner": RUNNER,
        "files": list(files),
        **extra,
    }


def plan_for(
    selected,
    changed,
    carried,
    exists,
    tables,
    has_slow=lambda path: False,
    previous_changed=False,
    native=None,
):
    """The incremental plan: what the selection runs and the carried failures (`carried`, a set
    of tokens from the newest red validation since the anchor). `exists(path)` tells whether a path is in the candidate's
    tree (a deleted test is not run). Returns the plan; `jobs` lists the gate's VMs in the shape ci.yml's matrix takes.
    `has_slow(path)` tells whether a test file marks slow tests: a carried file that does runs them in the contracts lane.
    `previous_changed`: the candidate's previous release is not the anchor's, so the product part runs (its upgrade
    journey starts from the previous release). `native(files)` gives the files of `files` that run the release's native
    binaries (release_checks.native_test_files); None: unknown, so every python VM waits for the binaries."""
    carried = set(carried or ())
    slow_only = tables["slow_only"]
    python = set(selected["python"])
    conformance = bool(selected.get("conformance"))
    contracts = bool(selected.get("contracts"))
    dropped = []
    carried_python = set()
    for token in sorted(carried):
        if token in (PRODUCT, WEB):  # its own VM; the web journeys run in every validation
            continue
        if token == pr_checks.CONFORMANCE:
            conformance = True
        elif token.endswith(".py") and exists(token):
            python.add(token)
            carried_python.add(token)
        else:
            dropped.append(token)  # a test file that is gone since, or no Python file: nothing to run
    python = sorted(name for name in python if exists(name))
    # The python lane runs `-m "not slow"`, so every file with a slow test runs those in the contracts lane (-m slow)
    # as well; a file whose tests are all slow runs only there.
    contract_files = sorted(
        ({*pr_checks.CONTRACT_TESTS} if contracts else set())
        | {n for n in python if n in slow_only or has_slow(n)}
        | {n for n in carried_python if has_slow(n)}
    )
    python = [name for name in python if name not in slow_only]
    product = (
        bool(selected.get("caddy"))
        or any(name.startswith(PRODUCT_INPUTS) for name in changed)
        or PRODUCT in carried
        or bool(previous_changed)
    )
    jobs = build_jobs(
        python,
        contract_files,
        conformance,
        selected.get("rust") or [],
        product,
        tables,
        native=native,
    )
    return {
        "python": python,
        "contracts": contract_files,
        "conformance": conformance,
        "product": product,
        # The content sweeps the diff turned on (pr_checks.CONTENT_SWEEPS): the contracts lane runs them as the full
        # gate does (pr_checks.run reads `sweeps` for their environment).
        "sweeps": sorted(selected.get("sweeps") or []),
        "carried": sorted(carried),
        "dropped": dropped,
        "reason": selected.get("reason", ""),
        "uncertain": list(selected.get("uncertain") or [])[:20],
        "jobs": jobs,
        "estimated_seconds": sum(item.get("seconds", 0) for item in jobs),
    }


def warn(lines):
    """Planner annotations go to stderr: stdout carries the matrix JSON."""
    for line in lines:
        print(line, file=sys.stderr)


def build_jobs(python, contract_files, conformance, rust, product, tables, native=None):
    """The gate's VMs for these files, grouped by measured seconds the way pr_checks.prepare groups them.

    Only a VM holding a file that runs the native binaries (`native(files)`, release_checks.native_test_files) waits
    for the native-linux build and places them; the others say binaries "no" and start their tests at once, as the
    full matrix's python shards 3+ do. The python lane packs its native files on their own VMs, so one native file
    does not hold a whole VM of other tests; `native` None (unknown) keeps every python VM waiting."""
    native_files = (set(python) | set(contract_files)) if native is None else set(native([*python, *contract_files]))

    def binaries(files):
        return {} if native_files.intersection(files) else {"binaries": "no"}

    jobs = []
    if python:
        packed = []
        for lane in ([f for f in python if f in native_files], [f for f in python if f not in native_files]):
            if not lane:
                continue
            split, loads = pr_checks.groups(Counter(dict.fromkeys(lane, 1)), tables["seconds"])
            warn(pr_checks.overrun_warnings(loads, pr_checks.SETUP_SECONDS["python"], pr_checks.JOB_SECONDS, "Python"))
            packed += [(files, load) for files, load in zip(split, loads, strict=True) if files]
        jobs += [
            job(f"python-{i}", "python", files, seconds=load, **binaries(files))
            for i, (files, load) in enumerate(packed, 1)
        ]
    if conformance:
        jobs.append(job("conformance", "python", [pr_checks.CONFORMANCE], crates=list(rust)))
    if contract_files:
        # The contracts lane runs these files' slow tests (-m slow), packed into VMs by measured seconds like the python lane.
        split, loads = pr_checks.groups(Counter(dict.fromkeys(contract_files, 1)), tables["seconds"])
        warn(pr_checks.overrun_warnings(loads, pr_checks.SETUP_SECONDS["python"], pr_checks.JOB_SECONDS, "contracts"))
        packed = [(files, load) for files, load in zip(split, loads, strict=True) if files]
        names = ["contracts"] if len(packed) == 1 else [f"contracts-{i}" for i in range(1, len(packed) + 1)]
        jobs += [
            job(name, "python", files, seconds=load, **binaries(files))
            for name, (files, load) in zip(names, packed, strict=True)
        ]
    if product:
        # The product part runs hosted_release_check's native_binaries, so its VM places the release binaries.
        jobs.append(job("product", "product", workers="2"))
    return jobs


def plan_json(plan):
    """The plan as JSON text (one line). Release validation makes the plan itself from its checkout, so its size is no
    limit: only the anchor, the head and the carried names are dispatched."""
    return json.dumps(plan, separators=(",", ":"), sort_keys=True)


# The full validation's python VMs (about 37,700 one-worker seconds of tests on v0.6.460, run 47624597567). With 44
# shards (2 native) the shards' tests took 185-378 s and the slowest VM ended 8 minutes in, 3 after the product part.
# Shards 1-FULL_NATIVE_SHARDS hold the native files (about 480 s each), and the other 61 about 590 s each: about 2.5
# minutes of tests with a minute and a half of setup, so the slowest ends about when the product part does.
FULL_PYTHON_SHARDS = 64
# The python shards that wait for the release's Linux binaries: release_checks.NATIVE_SHARDS, which a test keeps equal
# (CI checks this module out with only pr_checks.py beside it, so it cannot import release_checks).
FULL_NATIVE_SHARDS = 3
# The full validation's product part runs the journey, the Docker smoke checks and the isolation tests side by side,
# and is the validation's longest part: on RunsOn it gets 8 vCPUs (the same two pytest workers).
PRODUCT_RUNNER = "8cpu-linux-x64"


def full_matrix():
    """The full validation's gate VMs: the product part and FULL_PYTHON_SHARDS python shards."""
    jobs = [{"name": "product", "part": "product", "shard": "", "workers": "2", "runner": PRODUCT_RUNNER}]
    jobs += [
        {
            "name": f"python-{k}",
            "part": "python",
            "shard": f"{k}/{FULL_PYTHON_SHARDS}",
            "workers": "4",
            "runner": RUNNER,
            **({} if k <= FULL_NATIVE_SHARDS else {"binaries": "no"}),
        }
        for k in range(1, FULL_PYTHON_SHARDS + 1)
    ]
    return jobs


def matrix_of(plan_text):
    """The gate's matrix: the full one for an empty plan, else the plan's VMs. Refuses a plan that names an unknown VM."""
    if not plan_text.strip():
        return {"include": full_matrix()}
    plan = json.loads(plan_text)
    jobs = plan.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("an incremental plan lists no VMs")
    for entry in jobs:
        if not JOB_NAME.fullmatch(entry.get("name", "")) or entry.get("part") not in ("python", "product"):
            raise ValueError("an incremental plan names an unknown VM: %r" % (entry.get("name"),))
    return {"include": [{key: entry[key] for key in MATRIX_KEYS if key in entry} for entry in jobs]}


class Checkout:
    """What a commit range selects, read from the checkout (the train job's, at main's head)."""

    def __init__(self, root=ROOT):
        self.root = Path(root)
        self._graph = None

    def known(self, sha):
        return (
            subprocess.run(
                ["git", "cat-file", "-e", sha + "^{commit}"], cwd=self.root, capture_output=True, check=False
            ).returncode
            == 0
        )

    def selected(self, base, head):
        """(changed paths, selection) for base..head, selected the way a merge queue group selects."""
        if not (self.known(base) and self.known(head)):
            raise RuntimeError("%s..%s is not in the checkout" % (base[:12], head[:12]))
        changed = pr_checks.changed_files(base, head, root=self.root)
        added = pr_checks.changed_files(base, head, root=self.root, only="A")
        changed = sorted(set(changed) | set(pr_checks.script_changes(base, head, changed, root=self.root)))
        if self._graph is None and any(
            not pr_checks.unread(path) and not pr_checks.owned_data(path) for path in changed
        ):
            self._graph = pr_checks.DependencyMap(self.root)
        selected = pr_checks.selection(
            changed, "merge_group", root=self.root, graph=self._graph, base=base, added=added
        )
        return changed, selected

    def tokens_since(self, base, head):
        """The tokens the commits base..head select, or None when the diff cannot be read."""
        try:
            changed, selected = self.selected(base, head)
        except Exception:  # noqa: BLE001 - an unreadable diff is a fact the train logs, not a crash
            return None
        return selection_tokens(selected, changed)

    def plan(self, base, head, carried, previous_changed=False):
        """The incremental plan for base..head with the carried failures, as JSON text. Raises when it cannot be made (a
        commit missing from the checkout). `previous_changed`: the candidate's previous release is not the anchor's
        (plan_for runs the product part)."""
        changed, selected = self.selected(base, head)
        tables = load_tables(self.root / "scripts" / "test-timings.json", self.root)
        plan = plan_for(
            selected,
            changed,
            carried,
            lambda path: (self.root / path).is_file(),
            tables,
            has_slow=lambda path: has_slow_tests(self.root / path),
            previous_changed=previous_changed,
            native=lambda files: native_test_files(files, self.root),
        )
        return plan_json(plan)


def carried_of(text):
    """The carried failures a dispatch names: a JSON list of tokens (empty text: none)."""
    if not (text or "").strip():
        return set()
    names = json.loads(text)
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError("carried failures are a JSON list of test names")
    return set(names)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    matrix = sub.add_parser("matrix", help="print the gate's matrix for a plan (empty: the full validation's)")
    matrix.add_argument("plan", nargs="?", default="")
    plan = sub.add_parser("plan", help="print the incremental plan for anchor..head, made from a checkout")
    plan.add_argument("--root", required=True, help="the checkout that holds the candidate's tree and history")
    plan.add_argument("--base", required=True, help="the anchor commit")
    plan.add_argument("--head", required=True, help="the candidate commit")
    plan.add_argument("--carried", default="", help="JSON list of the carried failed tests")
    plan.add_argument("--anchor-previous", default="", help="the release the anchor validated against")
    plan.add_argument("--previous", required=True, help="the release this candidate is compared with")
    args = parser.parse_args(argv)
    if args.action == "plan":
        previous_changed = bool(args.anchor_previous) and args.anchor_previous != args.previous
        text = Checkout(args.root).plan(
            args.base, args.head, carried_of(args.carried), previous_changed=previous_changed
        )
        print(text)
        return 0
    print(json.dumps(matrix_of(args.plan), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
