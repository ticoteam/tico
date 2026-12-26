#!/usr/bin/env python3
"""Select PR checks, run measured test groups with bounded retries, and write check receipts."""

import argparse
import ast
from collections import Counter, defaultdict
import fnmatch
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import xml.etree.ElementTree as ET

if __package__:
    from . import flake_detect
else:
    import flake_detect

ROOT = Path(__file__).resolve().parents[1]
# Checks whose inputs arrive through an HTTP request or catalog discovery, or through a facade: the threads split's
# modules reach their tests through backend/threads.py's re-exports (test_gmail_watch.py builds its root with
# threads._insert_thread, now in thread_create.py), and threads.py is a hub the map does not follow.
_THREAD_SQL = ("backend/tests/test_sql_parity.py",)
CHECK_ALSO = {
    "backend/threads.py": _THREAD_SQL,
    "backend/thread_record.py": _THREAD_SQL,
    "backend/thread_post.py": _THREAD_SQL,
    "backend/thread_create.py": (*_THREAD_SQL, "backend/tests/test_gmail_watch.py"),
    "templates/catalog/*/card.yaml": ("clients/tests/test_catalog.py",),
    # operation_issues builds the issues Health lists; test_health.py reads them through the endpoint, two hops away.
    "backend/views_machines.py": ("backend/tests/test_health.py",),
    # A replaced machine's stale enrollment code and its bot's reassignment reach enroll and assign through the API.
    "backend/execution_machines.py": ("backend/tests/test_cloud_machines_replace.py",),
}


def additional_checks(names, root):
    return {
        test
        for pattern, tests in CHECK_ALSO.items()
        if any(fnmatch.fnmatchcase(name, pattern) for name in names)
        for test in tests
        if (root / test).is_file()
    }


CONFORMANCE = "runner_support/tests/test_conformance.py"
RUST_TESTS = "rust-tests"  # the job that runs cargo test alone, no pytest
# Test files that read this checkout's git history (a commit count, origin/main, HEAD~1). The plan marks a test VM
# holding one "history" so the tests job of pr-checks.yml can check out only the commit under test on every other VM
# (fetch-depth from matrix.history), which saves the full-history fetch. scripts/tests/test_pr_checks.py fails when a test file runs such
# a git command in this checkout and is not listed here.
HISTORY_TESTS = frozenset()
# A migration runs the checks that upgrade the floor's database or a fixture through every migration, in light plans
# too. Booting through helpers and subprocesses makes source-only discovery unreliable.
MIGRATIONS = "backend/migrations/"
UPGRADE_TESTS = (
    "backend/tests/test_migrations.py",  # baseline, converge, rerun, roll back, refuse
    "backend/tests/test_schema_baseline.py",  # the upgraded floor matches a new database
    "backend/tests/test_upgrade.py",  # foreign and empty files, and the journey's seeded rows
    "backend/tests/test_upgrade_boot.py",  # the floor through create_app and backend.boot
)
# Guard tests check a repository-wide invariant through a path the map cannot follow, so a change that can break one
# names it directly, and it runs in a light plan too (level 0, like UPGRADE_TESTS). On Nov 13 main went red
# on guards the change's plan never picked:
# - CLI_SPEC parses every CLI command's example through hubcli.parser(): an example that names a file it reads
#   (`--file signups.csv`) fails it when the test writes no stand-in for that kind of file (#3598, fixed by #3684).
#   A change under clients/commands/ picks it.
# - CLI_FIXTURES runs every command line frozen in clients/tests/cli_fixtures/*.json through the helper's run_line, so
#   the map sees no edge from a command module to it: #3798 added `advice` to `tico computer performance` in
#   clients/commands/computers.py without re-recording computer.json, and release validation for v0.6.66 went red
#   (fixed by #4303). A change under clients/commands/ picks it too.
CLI_SPEC = "clients/tests/test_cli_spec.py"
CLI_FIXTURES = "clients/tests/test_cli_fixtures.py"
CLI_COMMANDS = "clients/commands/"
# - WIRE_CONTRACT drives the runner's endpoints and compares each answer's shape with contracts/runner/fixtures/*.json.
#   Almost any backend module can change an answer, and the map has no edge from most of them to it: #5148 took a field
#   out of served messages (backend/hubdb.py message_view, task_privacy.py, events.py), its pull request plan never ran
#   the test, and the queue group's run ejected it. It takes about 10 one-worker seconds (release timings), so any
#   backend Python change runs it. The API goldens (e2e/tests/test_contract.py, e2e/goldens) need no rule here: any
#   backend/ change turns on the contracts job (CONTRACT_INPUTS), which runs them.
WIRE_CONTRACT = "backend/tests/test_runner_wire_contract.py"


def serves(name):
    """True for a backend Python module outside the tests: what the server sends is made in these."""
    return name.startswith("backend/") and name.endswith(".py") and "/tests/" not in name


# These release contracts are marked slow and absent from default collection. Run them together on a separate VM:
# recorded release times are MCP 34s and goldens 3s; four workers keep it below the 180s job target with setup.
CONTRACT_TESTS = ("backend/tests/test_e2e_mcp.py", "e2e/tests/test_contract.py")
CONTRACT_INPUTS = (
    "backend/",
    "clients/",
    "e2e/",
    "templates/",
    "skills/",
    "roles/",
    "company/",
    "companies/",
    "company.yaml",
    "employees.yaml",
    "roles.yaml",
)
# Slow tests that sweep repository content: release-only by their marker, so a change to what one reads turns it on in
# the contracts job (-m slow), on a pull request and in its queue group, with the environment the release gate gives it.
# {test file: (path prefixes that turn it on, environment)}. Recorded release seconds: core templates 7.
CONTENT_SWEEPS = {
    "backend/tests/test_e2e_templates.py": (("templates/", "clients/catalog.py"), {}),
}


# Release-only script tests a change turns on (rules 11 and 12), in the contracts job with -m slow like CONTENT_SWEEPS:
# - #4672's review fix changed .github/workflows/release.yml (all three Electron feeds) and test_release_workflow.py,
#   which reads it, was in its plan; its feed tests are marked slow, so the plan ran none of them and release validation
#   failed three of them (fixed by #4683). A changed or deleted workflow turns on the slow tests of the SCRIPT_TESTS
#   files that name it.
# - d2f26f0d (Remove the old web app) deleted ui/ and 1,271 files; test_pr_checks.py's install test (build:ui) and
#   test_replay_red_main.py's replay (scripts/ui-tests.cts) are slow and failed at release (#4679, 3035ce8b). A deleted
#   top-level folder, or more than LARGE_DELETION gone files, runs every SCRIPT_TESTS file, slow tests included.
SCRIPT_TESTS = "scripts/tests/"
WORKFLOW = re.compile(r"\.github/workflows/[^/]+\.ya?ml")
LARGE_DELETION = 100


def slow_tests(tree):
    """The test functions of a parsed test module that pytest -m slow runs: those marked slow, or every one when the
    module's pytestmark is."""
    module = any(
        isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
        and "pytest.mark.slow" in ast.unparse(node.value)
        for node in tree.body
    )
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
        and (module or any("pytest.mark.slow" in ast.unparse(d) for d in node.decorator_list))
    }


def script_tests(root):
    """The SCRIPT_TESTS files pytest collects."""
    folder = root / SCRIPT_TESTS
    return (
        sorted(p.relative_to(root).as_posix() for p in folder.rglob("*.py") if is_test(p.name))
        if folder.is_dir()
        else []
    )


def large_deletion(changed, root):
    """What makes a change a large deletion (rule 12), or None: a gone top-level folder, or more than LARGE_DELETION
    gone files. It reads every changed path, owned data and unread ones included, before any rule filters them."""
    gone = [n for n in changed if not (root / n).is_file()]
    folders = sorted({n.split("/", 1)[0] for n in gone if "/" in n and not (root / n.split("/", 1)[0]).exists()})
    if folders:
        return f"top-level folder {', '.join(folders)} gone"
    return f"{len(gone)} files gone" if len(gone) > LARGE_DELETION else None


def with_slow(files, root, graph):
    """Those of `files` that hold a slow test."""
    return {f for f in files if (root / f).is_file() and (tree := graph.parse(f)) is not None and slow_tests(tree)}


def content_sweeps(names):
    """The CONTENT_SWEEPS test files the changed (or gone) paths turn on."""
    return sorted(test for test, (paths, _) in CONTENT_SWEEPS.items() if any(n.startswith(paths) for n in names))


def contract_files(sweeps=()):
    """The contracts job's files: CONTRACT_TESTS, then the content sweeps a change turned on."""
    return [*CONTRACT_TESTS, *(s for s in sorted(sweeps) if s not in CONTRACT_TESTS)]


def sweep_env(files, sweeps):
    """The environment the turned-on sweeps among `files` run with (release_checks.py gives the release gate the same)."""
    env = {}
    for name in files:
        if name in sweeps and name in CONTENT_SWEEPS:
            env.update(CONTENT_SWEEPS[name][1])
    return env


# Each crate's `cargo test --locked` runs in the rust-tests job when any of its test inputs change:
# runner-rs tests read runner_support/ and runner/ (the Python helpers they compare against: source_id, the redactor)
# and the backend's gateway enroll contract fixture, which gateway_relay's tests check the runner against, and the runner wire
# contract's recorded answers (runner-rs/src/wire.rs), and the SQLite pin its bundled SQLite must match (state.rs).
RUST_INPUTS = {
    "relay-rs": ("relay-rs/",),
    "runner-rs": (
        "runner-rs/",
        "runner_support/",
        "runner/",
        "backend/tests/fixtures/gateway_enroll_contract.json",
        "contracts/runner/",
        "docker/versions.env",
    ),
}
# Each check VM has 4 vCPUs (the largest size these checks use) and runs 4 test workers. Groups are sized so a VM
# finishes in about TICO_CI_JOB_SECONDS (120 s), setup included, so a pull request's or queue group's tests end about
# two and a half minutes after its plan (hosted runners are free for this public repository). Measured on Dec 6 (pull request run 47683579592, GitHub-hosted): a Python VM reaches its
# tests 38 s after it starts, and pytest's four workers start in about 15 s more (SETUP_SECONDS); its tests ran about
# 1.1x the recorded seconds the plan packs by. (Queue run 42558912296 measured 150 s of setup on Nov 9.)
# GitHub Enterprise allows 500 concurrent hosted jobs for the organisation (it was about 60), so a run spreads its tests
# over more, shorter VMs rather than packing them into a few long ones. MAX_JOBS is a runaway guard, not a capacity limit.
WORKERS = 4
JOB_SECONDS = float(os.environ.get("TICO_CI_JOB_SECONDS", 120))
SETUP_SECONDS = {"python": 60}  # measured boot, checkout, warm install and pytest's start
MAX_JOBS = int(os.environ.get("TICO_CI_MAX_JOBS", 120))
# The planner never stretches a plan past its target: MAX_JOB_SECONDS equals JOB_SECONDS, so every VM is planned at the
# target and CEILING only reports the job count. An unnarrowed plan of the whole recorded suite (about 25,800 one-worker
# seconds) needs about 108 Python VMs at this target; MAX_JOBS leaves room for that.
MAX_JOB_SECONDS = JOB_SECONDS
QUEUE_MAX_JOB_SECONDS = JOB_SECONDS
TARGET_STEP_SECONDS = 30
CEILING = {"pull_request": 45, "merge_group": 60}
# Python jobs pass the release gate's own flags: restore a worker-local schema snapshot instead of migrating a fresh
# database for every API test (about half of each file's time), and hand out at most two tests at a time so expensive
# tests spread across the workers.
PYTEST_FLAGS = ("--api-database-snapshots", "--maxschedchunk=2")


def is_test(name):
    """A file pytest collects by name (pytest's default python_files); prepare() keeps the ones in the default run."""
    base = Path(name).name
    return base.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py"))


def dotted_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return dotted_name(node.value) + "." + node.attr
    if isinstance(node, ast.Call):
        return dotted_name(node.func)
    return ""


def git_files(root):
    try:
        out = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode().split("\0")
        return [p for p in out if p and (root / p).is_file()]
    except (OSError, subprocess.CalledProcessError):
        skip = {".venv", "node_modules", ".git", "build", ".cache", "target", "__pycache__"}
        found = [p.relative_to(root) for p in root.rglob("*") if p.is_file()]
        return [str(p) for p in found if not skip & set(p.parts)]


TOKEN = re.compile(r"[\w.\-/]+")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
CODE = {".py", ".sh", ".bash", ".js", ".cjs", ".mjs", ".ts", ".cts"}
JS_SOURCES = CODE - {".py", ".sh", ".bash"}  # JavaScript and TypeScript: no Python imports by bare name
JS_COMMENTS = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`")


def without_js_comments(text):
    """Keep strings and line breaks while excluding prose from JavaScript dependency scans."""
    return JS_COMMENTS.sub(lambda m: " " + "\n" * m[0].count("\n") if m[0].startswith("/") else m[0], text)


PATHLIKE = {
    "Path",
    "PurePath",
    "PosixPath",
    "open",
    "join",
    "joinpath",
    "with_name",
    "spec_from_file_location",
    "run_path",
    "copy",
    "copy2",
    "copyfile",
    "copytree",
    "exists",
    "isfile",
    "isdir",
    "listdir",
    "scandir",
    "walk",
    "read_text",
    "read_bytes",
    "relpath",
    "realpath",
    "abspath",
    "files",
}
RUNNERS = {
    "run",
    "check_output",
    "check_call",
    "call",
    "Popen",
    "execv",
    "execvp",
    "execvpe",
    "spawn",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "system",
}
GLOBS = {"glob", "rglob", "iglob"}
LISTINGS = {"iterdir", "listdir", "scandir", "walk"}
OS_LISTINGS = {"os.listdir", "os.walk", "os.scandir", "glob.glob", "glob.iglob"}
# Calls that read, copy, run, hash or measure files; a listing in a function without one uses only names.
CONTENT = {
    "read_text",
    "read_bytes",
    "open",
    "load",
    "loads",
    "safe_load",
    "parse",
    "copy",
    "copy2",
    "copyfile",
    "copytree",
    "copyfileobj",
    "exec_module",
    "run",
    "check_output",
    "check_call",
    "Popen",
    "call",
    "stat",
    "lstat",
    "getsize",
    "getmtime",
    "digest",
    "hexdigest",
    "update",
    "compile",
    "import_module",
    "rmtree",
    "unlink",
    "rename",
    "replace",
    "move",
    "write_text",
    "write_bytes",
    "hash_file",
    "file_digest",
}


def imported_roots(tree):
    """Collect absolute import roots, including imports nested in any statement suite."""
    suites = [tree.body]
    roots = set()
    while suites:
        for node in suites.pop():
            if isinstance(node, ast.Import):
                roots.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                roots.add(node.module.partition(".")[0])
            # Imports are statements. Expressions, annotations and patterns cannot contain one.
            for field in ("body", "orelse", "finalbody", "handlers", "cases"):
                children = getattr(node, field, None)
                if isinstance(children, list) and children:
                    suites.append(children)
    return roots


# The plan builds its map in this many forked processes (each scans a share of the files): this checkout's map took 23 s
# in one process and 9 s in four, and on a 4-vCPU hosted runner the map is most of the plan's time. A computer bots
# share builds it in one process.
MAP_WORKERS = int(os.environ.get("TICO_MAP_WORKERS", 4 if os.environ.get("GITHUB_ACTIONS") == "true" else 1))
MAP_CHUNKS = 64
MAP_MIN_FILES = 200  # a smaller tree (a test's) builds faster in one process than a pool starts
_BUILDING = None  # (map, scan) a forked worker scans with; set only while the pool runs


def map_pool(workers, files):
    """A pool of `workers` processes forked from this one, or None to build here (one worker, a small tree, or no
    fork on this platform). Fork, not spawn: each worker starts with the map as built so far."""
    if workers <= 1 or files < MAP_MIN_FILES:
        return None
    import multiprocessing

    if "fork" not in multiprocessing.get_all_start_methods():
        return None
    # The map forks a second pool right after the first one ends. Its joined threads can outlive the join by a moment
    # in the kernel, where Python counts them, and it warns about a fork beside them.
    tasks, deadline = Path("/proc/self/task"), time.monotonic() + 1
    while tasks.is_dir() and len(os.listdir(tasks)) > threading.active_count() and time.monotonic() < deadline:
        time.sleep(0.001)
    return multiprocessing.get_context("fork").Pool(workers)


def _scan_chunk(paths):
    if _BUILDING is None:
        raise RuntimeError("a map worker ran outside DependencyMap.spread")
    graph, scan = _BUILDING
    return scan(graph, paths)


class DependencyMap:
    """What each tracked file runs and reads, measured statically, so a change selects every test that can reach it.

    A file *runs* the Python modules it imports (at module level or in a function, with their packages' __init__
    files), literal importlib/__import__/pytest_plugins and `-m` names, dotted literals naming a tracked module
    (`"backend.app:app"`, monkeypatch targets) and code files it names by path (scripts, shell, JavaScript). It *reads*
    the other tracked files and folders it names: path joins, open(), Path(), subprocess arguments, cwd=, globs. Shell
    and JavaScript files are scanned for the paths and dotted modules they name. A change reaches whoever runs the
    changed file, whoever runs those, and so on; whoever reads it (directly, through a folder that holds it, or through
    a glob on an unknown folder) is reached too, but reading a file whose dependencies changed is not running it. `git
    ls-files` or a computed import makes a file depend on everything. A conftest runs for the tests below it, but a file
    that reaches one only through it does not reach those tests (selection adds the smoke set instead): a changed conftest
    selects them itself (rule 2). A file that only a non-autouse conftest fixture body runs reaches its users through the conftest, so their
    tests are not selected: the smoke set runs instead (rule 2).
    """

    def __init__(self, root, workers=1):
        self.root = root
        self.files = git_files(root)
        self.tracked = set(self.files)
        self.consts = {}  # module-level NAME = "text" of the file being read, which path joins substitute
        modules = {str(Path(p).with_suffix("")).replace("/", "."): p for p in self.files if p.endswith(".py")}
        self.modules = {(m[:-9] if m.endswith(".__init__") else m): p for m, p in modules.items()}
        self.by_base, self.dirs = defaultdict(set), defaultdict(set)
        for path in self.files:
            self.by_base[Path(path).name].add(path)
            for parent in list(Path(path).parents)[:-1]:
                self.dirs[parent.name].add(str(parent))
        self.runs, self.reads = defaultdict(set), defaultdict(set)  # file -> files ("folder/" for a folder)
        self.globs = defaultdict(set)  # file -> basename patterns it lists in folders it does not name
        self.listings = defaultdict(set)  # file -> (folder, pattern, recursive, names only) it lists
        self.everything, self.unparsed = set(), set()
        self.fixtures = defaultdict(dict)  # conftest -> {fixture: (runs, reads)}
        self.names = {}  # Python file -> its identifiers and strings (fixture names it uses)
        self.imports = {}  # Python file -> the dotted names it imports (for a gone file's importers, named_by)
        self.commands = defaultdict(set)  # literal CLI command or MCP tool name -> defining modules
        self.command_sweeps = set()
        self._tokens = None  # built on first use by tokens()
        self._uses = {}  # built on first use by uses()
        self._rebinds = {}  # (hub, module) -> rebinds(), on first use: hub_name_users asks again for every changed name
        self._fixture_tests = None  # fixture name -> the tests that name it, built on first use by fixture_users()
        # Every scan needs `bare` (from all files' imports) first, so the Python files are parsed twice, one tree alive
        # at a time; the build takes no longer. Holding every tree at once peaked near 2.3 GB per map, and the
        # allocator kept it: a full merge queue VM whose four test workers each built one lost its runner (Nov 8).
        python_files = [path for path in self.files if path.endswith(".py")]
        texts = [p for p in self.files if Path(p).suffix in CODE - {".py"} or (not Path(p).suffix and self.shebang(p))]
        parsed, self.bare = [], set()
        for paths, roots, failed in self.spread(workers, type(self).roots_of, python_files):
            parsed += paths
            self.bare |= roots
            self.unparsed |= failed
            self.everything |= failed
        self.bare = {
            name for name in self.bare - set(self.modules) if any(m.endswith("." + name) for m in self.modules)
        }
        # One breadth-first pass per tree (ast.walk's order) feeds every scan: walking each tree once per scan was
        # most of the map's build time, which every PR's plan pays and the selector's tests pay once per worker.
        second = set(parsed) | set(texts)
        for found in self.spread(workers, type(self).scan, [p for p in self.files if p in second]):
            self.merge(found)
        self.command_links()
        self.run_by, self.read_by = defaultdict(set), defaultdict(set)
        for edges, reverse in ((self.runs, self.run_by), (self.reads, self.read_by)):
            for path, targets in edges.items():
                for target in targets - {path}:
                    reverse[target].add(path)

    # What a file's scan (python and text) writes: per-path entries and sets shared by every file, which a parallel
    # build unions. The scan reads only what the constructor built before it (modules, bare, tracked, by_base, dirs).
    SCANNED = ("runs", "reads", "globs", "listings", "fixtures", "names", "imports", "commands")
    SCANNED_SETS = ("everything", "unparsed", "command_sweeps")

    def spread(self, workers, scan, paths):
        """`scan(self, chunk)` over `paths`: here, or in chunks across `workers` processes forked from this map as built
        so far (map_pool). Results come in chunk order."""
        global _BUILDING
        _BUILDING = (self, scan)  # before the fork, which copies it into each worker
        try:
            pool = map_pool(workers, len(paths))
            if pool is None:
                return [scan(self, paths)]
            with pool:
                # Small interleaved chunks balance the workers: one huge file does not hold a whole slice back.
                return pool.map(_scan_chunk, [paths[i::MAP_CHUNKS] for i in range(MAP_CHUNKS)], chunksize=1)
        finally:
            _BUILDING = None

    def roots_of(self, paths):
        """The first pass over `paths`: which parse, the bare module roots they import, and which do not parse."""
        parsed, roots, failed = [], set(), set()
        for path in paths:
            try:
                tree = ast.parse((self.root / path).read_bytes())
            except (OSError, SyntaxError, ValueError):
                failed.add(path)
                continue
            parsed.append(path)
            roots.update(imported_roots(tree))
        return parsed, roots, failed

    def scan(self, paths):
        """The second pass over `paths` (Python files parse again, one tree alive at a time; the rest are read as text),
        as {attribute: what the pass wrote}, written into fresh collections so a worker's share merges by union."""
        kept = {name: getattr(self, name) for name in (*self.SCANNED, *self.SCANNED_SETS)}
        self.runs, self.reads, self.globs = defaultdict(set), defaultdict(set), defaultdict(set)
        self.listings, self.commands, self.fixtures = defaultdict(set), defaultdict(set), defaultdict(dict)
        self.names, self.imports = {}, {}
        self.everything, self.unparsed, self.command_sweeps = set(), set(), set()
        try:
            for path in paths:
                if path.endswith(".py"):
                    if (tree := self.parse(path)) is not None:
                        self.python(path, tree, self.walk(tree))
                else:
                    self.text(path)
            return {name: getattr(self, name) for name in kept}
        finally:
            for name, value in kept.items():
                setattr(self, name, value)

    def merge(self, found):
        """Adds one scan's results to this map."""
        for name in ("runs", "reads", "globs", "listings", "commands"):
            mine = getattr(self, name)
            for key, values in found[name].items():
                mine[key] |= values
        for name in ("fixtures", "names", "imports"):
            getattr(self, name).update(found[name])
        for name in self.SCANNED_SETS:
            getattr(self, name).update(found[name])

    def command_links(self):
        """A test naming a command uses its implementation, even through the CLI parser or MCP registry."""
        for path, names in self.names.items():
            if not is_test(path) or path in self.command_sweeps:
                continue
            for text in names:
                for tool in re.findall(r"\btico_[a-z0-9_]+\b", text):
                    self.runs[path] |= self.commands.get(tool, set())
                words = text.removeprefix("tico ").split()
                for end in range(1, min(5, len(words)) + 1):
                    self.runs[path] |= self.commands.get(" ".join(words[:end]), set())

    def command_sweeps_for(self, name):
        """Direct selection edges for changed or gone command modules, excluded from import traversal and hub counts."""
        return self.command_sweeps if name.startswith(CLI_COMMANDS) and name.endswith(".py") else set()

    def parse(self, path):
        """The file's syntax tree, or None for one that cannot be read or parsed (it then reaches everything)."""
        try:
            return ast.parse((self.root / path).read_bytes())
        except (OSError, SyntaxError, ValueError):
            self.unparsed.add(path)
            self.everything.add(path)
            return None

    @staticmethod
    def walk(tree):
        """Every node, in ast.walk's order, and each node's parent by id."""
        nodes, parents = [tree], {}
        for node in nodes:
            for child in ast.iter_child_nodes(node):
                parents[id(child)] = node
                nodes.append(child)
        return nodes, parents

    def shebang(self, path):
        try:
            with open(self.root / path, "rb") as stream:
                return stream.read(2) == b"#!"
        except OSError:
            return False

    def code(self, path):
        return Path(path).suffix in CODE or (not Path(path).suffix and self.shebang(path))

    def module(self, name, bare=False):
        """The files importing a dotted name runs: the longest tracked prefix and its packages, else a sys.path module.
        A folder with a __main__.py and no __init__.py (backend/demo/, for `python -m backend.demo`) names its
        __main__: nothing else can run under that name."""
        if name not in self.modules and f"{name}.__main__" in self.modules:
            name = f"{name}.__main__"
        parts = name.split(".")
        for end in range(len(parts), 0, -1):
            if ".".join(parts[:end]) in self.modules:
                return {
                    self.modules[".".join(parts[:i])] for i in range(1, end + 1) if ".".join(parts[:i]) in self.modules
                }
        if bare and parts[0] in self.bare:
            for end in range(len(parts), 0, -1):
                found = {p for m, p in self.modules.items() if m.endswith("." + ".".join(parts[:end]))}
                if found:
                    return found
        return set()

    def path(self, token, runs, reads, bare_word=False, module=True):
        """A literal that names tracked files or folders: `a/b.json` by path suffix, `b.json` by name, and with
        bare_word (a path join, open(), subprocess argument) a plain name like `fixtures` or `tico` too."""
        token = token.strip()
        while token.startswith(("./", "../", "/")):
            token = token[3:] if token.startswith("../") else token[2:] if token.startswith("./") else token[1:]
        token = token.rstrip("/")
        if token in ("", ".", ".."):
            return
        name = token.rsplit("/", 1)[-1]
        if token in self.tracked:  # a whole repository path, even with no folder or extension: "LICENSE"
            (runs if self.code(token) else reads).add(token)
        if "/" in token or "." in name.strip(".") or bare_word:
            for found in self.by_base.get(name, ()):
                if found == token or found.endswith("/" + token):
                    (runs if self.code(found) else reads).add(found)
        if bare_word:  # a folder only where a path is built or opened, not in free text or a pattern
            reads.update(d + "/" for d in self.dirs.get(name, ()) if d == token or d.endswith("/" + token))
        if module and IDENTIFIER.match(token) and token.split(".")[0] in self.modules:
            runs.update(self.module(token))  # "backend.app:app", "backend.store.Store.method"

    @staticmethod
    def strings(node):
        """Literal text in an expression: whole constants and the fixed parts of f-strings."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    yield value.value

    def paths_of(self, node):
        """The literal paths an expression names: `ROOT / "docs" / "api.md"` -> docs/api.md, a name bound to one,
        Path("web", "src"); the literal parts up to the first computed one."""
        if isinstance(node, ast.Name):
            return set(self.values.get(node.id, ()))
        if isinstance(node, ast.Call) and dotted_name(node.func).rsplit(".", 1)[-1] in (
            "Path",
            "PurePath",
            "PosixPath",
        ):
            parts = node.args
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = self.chain(node)
        else:
            return set()
        if not parts:
            return set()
        head = parts[0]
        if isinstance(head, ast.Constant) and isinstance(head.value, str):
            prefixes, rest = {head.value.strip("/")}, parts[1:]
        else:
            prefixes, rest = self.paths_of(head) or {""}, parts[1:]
        literal = bool(self.paths_of(head)) or isinstance(head, ast.Constant)
        for part in rest:
            if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                break
            prefixes = {"/".join(x for x in (prefix, part.value.strip("/")) if x) for prefix in prefixes}
            literal = True
        return {p for p in prefixes if p} if literal else set()

    def chain(self, node):
        """Operands of an a / "b" / "c" path expression, in order; a module-level text constant counts as its text."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.chain(node.left) + self.chain(node.right)
        if isinstance(node, ast.Name) and node.id in self.consts:
            return [ast.Constant(self.consts[node.id])]
        return [node]

    def joined(self, parts, runs, reads):
        """Adjacent literal parts of a path join name one path, as `root / "docs" / "api.md"` names docs/api.md."""
        run = []
        for part in [*parts, None]:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                run.append(part.value.strip("/"))
                continue
            if run:
                self.path("/".join(run), runs, reads, bare_word=True)
                run = []
            for text in self.strings(part) if part is not None else ():
                for token in TOKEN.findall(text):
                    self.path(token, runs, reads, bare_word=True)

    def python(self, path, tree, walked):
        runs, reads, names = set(), set(), set()
        package = path.split("/")[:-1]
        nodes, parents = walked
        self.consts = {}
        for statement in tree.body:
            if (
                isinstance(statement, ast.Assign)
                and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            ):
                self.consts[statement.targets[0].id] = statement.value.value
        bodies = [tree.body] + [
            n.body for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        docstrings = {
            id(b[0].value) for b in bodies if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant)
        }
        nested = {id(n.left) for n in nodes if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)}
        scope = {}
        # Module-level names that hold a path found from __file__: ROOT = Path(__file__).parents[2]; DOCS = ROOT / "docs".
        # A name whose path joins a literal ("docs") names that folder, which its definition reads.
        located, named_here = set(), set()
        for statement in tree.body:
            if (
                isinstance(statement, (ast.Assign, ast.AnnAssign))
                and statement.value is not None
                and any(
                    isinstance(n, ast.Name) and (n.id == "__file__" or n.id in located)
                    for n in ast.walk(statement.value)
                )
            ):
                literal = any(isinstance(n, ast.Name) and n.id in named_here for n in ast.walk(statement.value)) or any(
                    isinstance(part, ast.Constant) and isinstance(part.value, str)
                    for n in ast.walk(statement.value)
                    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)
                    for part in self.chain(n)
                )
                for target in statement.targets if isinstance(statement, ast.Assign) else [statement.target]:
                    found = {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
                    located |= found
                    named_here |= found if literal else set()
        # Names bound to a literal path (FIXTURES = Path(__file__).parent / "fixtures"): where such a name is joined
        # further, the joined path is what is read; where it is listed, only the listing.
        self.values, deferred = defaultdict(set), set()
        for _ in range(2):
            for node in nodes:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    found = self.paths_of(node.value)
                    if found:
                        self.values[node.targets[0].id] |= found
                        deferred.add(id(node.value))
        # A listing uses only names when nothing in the file reads file contents: a read elsewhere in the module (at
        # module level, in another function or a helper it calls) may read what was listed, so edits reach it too.
        reads_content = any(
            isinstance(n, ast.Call) and dotted_name(n.func).rsplit(".", 1)[-1] in CONTENT for n in nodes
        )
        listed = set()
        for node in nodes:
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in GLOBS | LISTINGS
            ):
                listed.add(id(node.func.value))
            elif isinstance(node, ast.Call) and dotted_name(node.func) in OS_LISTINGS and node.args:
                listed.add(id(node.args[0]))
        if Path(path).name == "conftest.py":
            for node in nodes:
                for decorator in (
                    getattr(node, "decorator_list", [])
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    else []
                ):
                    call = decorator if isinstance(decorator, ast.Call) else None
                    keywords = {k.arg: k.value for k in call.keywords} if call else {}
                    autouse = keywords.get("autouse")
                    if dotted_name(call.func if call else decorator).split(".")[-1] == "fixture" and (
                        autouse is None or isinstance(autouse, ast.Constant) and autouse.value is False
                    ):
                        name = keywords.get("name")
                        name = name.value if isinstance(name, ast.Constant) else node.name
                        self.fixtures[path][name] = (set(), set())
                        scope.update({id(n): self.fixtures[path][name] for n in ast.walk(node)})
        for node in nodes:
            runs_, reads_ = scope.get(id(node), (runs, reads))
            if isinstance(node, ast.arg):
                names.add(node.arg)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    runs_ |= self.module(alias.name, bare=True)
            elif isinstance(node, ast.ImportFrom):
                prefix = package[: len(package) - node.level + 1] if node.level else []
                module = ".".join([*prefix, *([node.module] if node.module else [])])
                runs_ |= self.module(module, bare=not node.level)
                for alias in node.names:
                    runs_ |= self.module(module + "." + alias.name, bare=not node.level)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in nested:
                parts = self.chain(node)
                if id(node) not in deferred | listed:
                    for found in self.paths_of(node):
                        self.path(found, runs_, reads_, bare_word=True)
                start = next(
                    (i for i, part in enumerate(parts[1:], 1) if not isinstance(part, ast.Constant)), len(parts)
                )
                self.joined(parts if not self.paths_of(node) else parts[start:], runs_, reads_)
            elif (
                isinstance(node, ast.Name)
                and node.id in self.values
                and isinstance(node.ctx, ast.Load)
                and id(node) not in listed
            ):
                parent = parents.get(id(node))
                if not (isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div) and parent.left is node):
                    for found in self.values[node.id]:
                        self.path(found, runs_, reads_, bare_word=True)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in targets):
                    for item in ast.walk(node.value):
                        for text in self.strings(item):
                            runs_ |= self.module(text, bare=True)
            elif isinstance(node, ast.Call):
                function = dotted_name(node.func)
                last = function.rsplit(".", 1)[-1]
                if path.startswith(CLI_COMMANDS) and last in {"tool", "Command"} and node.args:
                    for command in self.strings(node.args[0]):
                        self.commands[command].add(path)
                if is_test(path) and function in {"hubcli.parser", "hubcli.command_paths", "hubtools.listing"}:
                    self.command_sweeps.add(path)
                if last in PATHLIKE:
                    self.joined(node.args, runs_, reads_)
                if last in RUNNERS or any(k.arg == "cwd" for k in node.keywords):
                    previous = None
                    for argument in [*node.args, *(k.value for k in node.keywords)]:
                        for item in argument.elts if isinstance(argument, (ast.List, ast.Tuple)) else [argument]:
                            for text in self.strings(item):
                                if previous == "-m":
                                    runs_ |= self.module(text, bare=True)
                                for token in TOKEN.findall(text):
                                    self.path(token, runs_, reads_, bare_word=True)
                            previous = item.value if isinstance(item, ast.Constant) else None
                if last in ("import_module", "__import__"):
                    first = node.args[0] if node.args else None
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        if first.value.startswith("."):
                            level = len(first.value) - len(first.value.lstrip("."))
                            runs_ |= self.module(
                                ".".join(package[: len(package) - level + 1] + [first.value.lstrip(".")])
                            )
                        else:
                            runs_ |= self.module(first.value, bare=True)
                    elif isinstance(first, (ast.JoinedStr, ast.BinOp)) and isinstance(
                        head := first.values[0] if isinstance(first, ast.JoinedStr) else first.left, ast.Constant
                    ):
                        # f"backend.connectors.{name}", "." + name: every module under the fixed package
                        fixed = str(head.value)
                        if fixed.startswith("."):
                            level = len(fixed) - len(fixed.lstrip("."))
                            fixed = ".".join(package[: len(package) - level + 1] + [fixed.lstrip(".")])
                        fixed = fixed.rstrip(".")
                        runs_ |= {p for m, p in self.modules.items() if m == fixed or m.startswith(fixed + ".")}
                    else:
                        self.everything.add(path)
                if last in GLOBS | LISTINGS and isinstance(node.func, ast.Attribute) or function in OS_LISTINGS:
                    # A listing of a folder this file names (`(ROOT / "docs").glob("*.md")`) reads the files it
                    # matches, or only their names when the file reads no file contents anywhere. A listing of a
                    # folder found from a __file__ alone (Path(module.__file__).parent.glob("*.py"), ROOT.iterdir()) reads
                    # every tracked file its pattern matches; one of a folder found at run time (tmp_path) reads none.
                    os_call = function in OS_LISTINGS
                    receiver = node.args[:1] if os_call else [node.func.value]
                    patterns = [t for a in node.args[(1 if os_call else 0) :] for t in self.strings(a)]
                    if os_call and function.startswith("glob."):
                        patterns, receiver = [t for t in self.strings(node.args[0])] if node.args else [], []
                    if last not in GLOBS or not patterns:
                        patterns = ["*"]
                    recursive = last in ("rglob", "walk") or any("**" in t or "/" in t for t in patterns)
                    folders = {f for r in receiver for f in self.paths_of(r)}
                    names_only = not reads_content
                    if folders:
                        for folder in folders:
                            folder = folder.strip("/")
                            name = folder.rsplit("/", 1)[-1]
                            for found in self.dirs.get(name, ()):
                                if found == folder or found.endswith("/" + folder):
                                    self.listings[path].update(
                                        (found, t.rstrip("/").rsplit("/", 1)[-1] or "*", recursive, names_only)
                                        for t in patterns
                                    )
                    elif any(
                        isinstance(n, ast.Name)
                        and (n.id == "__file__" or n.id in located)
                        or isinstance(n, ast.Attribute)
                        and n.attr == "__file__"
                        for r in receiver
                        for n in ast.walk(r)
                    ) or (os_call and function.startswith("glob.")):
                        self.globs[path].update(t.rstrip("/").rsplit("/", 1)[-1] or "*" for t in patterns)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                names.add(node.value)
                if "ls-files" in node.value and (
                    is_test(path) or "tests" in Path(path).parts or path.startswith("scripts/")
                ):
                    self.everything.add(path)  # lists this repository (elsewhere git ls-files reads a bot's checkout)
                # Free text (a message naming scripts/tico) only reads what it names; a lone dotted name like
                # "backend.app:app" or a monkeypatch target loads that module.
                prose = len(node.value.split()) > 1
                for token in TOKEN.findall(node.value.replace(":", " ")):
                    self.path(token, reads_ if prose else runs_, reads_, module=not prose)
        imported = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                prefix = package[: len(package) - node.level + 1] if node.level else []
                module = ".".join([*prefix, *([node.module] if node.module else [])])
                imported.add(module)
                imported |= {".".join(filter(None, [module, alias.name])) for alias in node.names}
        self.imports[path] = imported
        if is_test(path):
            for node in nodes:
                if isinstance(node, (ast.List, ast.Tuple)) and all(
                    isinstance(n, ast.Constant) and isinstance(n.value, str) for n in node.elts
                ):
                    names.add(" ".join(n.value for n in node.elts))
        self.runs[path] |= runs
        self.reads[path] |= reads
        self.names[path] = names

    def source_text(self, path):
        """Bound source scans by size and skip binary files."""
        try:
            with (self.root / path).open("rb") as stream:
                raw = stream.read(512 * 1024 + 1)
        except OSError:
            return None
        if len(raw) > 512 * 1024 or b"\0" in raw[:4096]:
            return None
        return raw.decode("utf-8", "replace")

    def text(self, path):
        text = self.source_text(path)
        if text is None:
            return
        folder = str(Path(path).parent)
        if Path(path).suffix in JS_SOURCES:
            text = without_js_comments(text)
            # Module specifiers may omit the extension, or name the .js emitted from a TypeScript source.
            for spec in re.findall(r"(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*)['\"]([.][^'\"]+)['\"]", text):
                target = os.path.normpath(folder + "/" + spec)
                candidates = [target, *(target + suffix for suffix in (".ts", ".js", ".cts", ".cjs"))]
                if target.endswith(".js"):
                    candidates.append(target[:-3] + ".ts")
                for candidate in candidates:
                    if candidate in self.tracked:
                        self.runs[path].add(candidate)
                        break
        for token in TOKEN.findall(text):
            self.path(token, self.runs[path], self.reads[path])
            if token.startswith(("./", "../")) and folder != ".":
                self.path(os.path.normpath(folder + "/" + token), self.runs[path], self.reads[path])
            # A sys.path module (`python -m hubcli.x`) is named bare only from a shell script: in JavaScript or
            # TypeScript `run.closest` is a variable, and read as `import run` it ran every run.py (#3335's
            # e2e/website-tools/run.py, since renamed, reached the conftest, so every web file selected the whole suite).
            if IDENTIFIER.match(token) and "." in token:
                self.runs[path] |= self.module(token, bare=Path(path).suffix not in JS_SOURCES)

    def tokens(self):
        """Each text file's path-like tokens, indexed by token (built on first use). A relative token also indexes the
        path it names from its folder, so `../x.py` in scripts/a.py indexes x.py."""
        if self._tokens is None:
            self._tokens = defaultdict(set)
            for path in self.files:
                if Path(path).suffix not in CODE | {".html"}:
                    continue
                try:
                    raw = (self.root / path).read_bytes()
                except OSError:
                    continue
                if len(raw) > 512 * 1024 or b"\0" in raw[:4096]:
                    continue
                folder = str(Path(path).parent)
                for token in set(TOKEN.findall(raw.decode("utf-8", "replace"))):
                    self._tokens[token].add(path)
                    if token.startswith(("./", "../")) and folder != ".":
                        self._tokens[os.path.normpath(folder + "/" + token)].add(path)
        return self._tokens

    def named_by(self, name):
        """The other files that name a file in text (its path, its basename, or a longer suffix of it) or import its
        module. A gone file has no reads to follow, so its users are found this way (rule 1)."""
        parts = name.split("/")
        keys = {name, parts[-1], *("/".join(parts[i:]) for i in range(1, len(parts)))}
        found = set()
        for key in keys:
            found |= self.tokens().get(key, set())
        module = name[:-3].replace("/", ".") if name.endswith(".py") else ""
        if module.endswith(".__init__"):
            module = module[: -len(".__init__")]
        if module:
            found |= {
                p
                for p, imported in self.imports.items()
                if any(i == module or i.startswith(module + ".") for i in imported)
            }
        found.discard(name)
        return found

    def quiet_parse(self, path):
        """The syntax tree of a Python file, or None; unlike parse() a gone or broken file is not marked as reaching
        everything (the name links below only add tests)."""
        try:
            return ast.parse((self.root / path).read_bytes()) if path.endswith(".py") else None
        except (OSError, SyntaxError, ValueError):
            return None

    def uses(self, path):
        """The names a Python file mentions: identifiers, attributes (`api.waking`) and the parts of dotted strings
        (a monkeypatch target such as "backend.execution.waking")."""
        if (found := self._uses.get(path)) is None:
            tree = self.quiet_parse(path)
            found = set()
            for node in ast.walk(tree) if tree is not None else ():
                if isinstance(node, ast.Name):
                    found.add(node.id)
                elif isinstance(node, ast.Attribute):
                    found.add(node.attr)
                elif isinstance(node, ast.alias):  # `from facade import waking as wake` uses waking
                    found.update(node.name.split("."))
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 200:
                    found.update(node.value.split("."))
            self._uses[path] = found
        return found

    def rebinds(self, hub, name):
        """The names `hub` takes from module `name` and binds as its own, at its top level or in a class body:
        `from .part import x`, `x = part.x` / `x = staticmethod(_part.x)` after `from . import part as _part`, or
        `y = staticmethod(_x)` after `from .part import x as _x`. Read once per pair: the files do not change while
        the map lives."""
        if (found := self._rebinds.get((hub, name))) is None:
            found = self._rebinds[hub, name] = frozenset(self._read_rebinds(hub, name))
        return found

    def _read_rebinds(self, hub, name):
        tree, found = self.quiet_parse(hub), set()
        if tree is None:
            return found
        package = str(Path(hub).parent).replace("/", ".").split(".")
        aliases = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                aliases |= {a.asname for a in node.names if a.asname and self.modules.get(a.name) == name}
            elif isinstance(node, ast.ImportFrom):
                base = ".".join([*(package[: len(package) - node.level + 1] if node.level else []), node.module or ""])
                base = base.strip(".")
                for alias in node.names:
                    if self.modules.get(f"{base}.{alias.name}".strip(".")) == name:
                        aliases.add(alias.asname or alias.name)
                    elif self.modules.get(base) == name:
                        found.add(alias.asname or alias.name)
        if not aliases and not found:
            return found
        symbols = set(found)  # names imported from the module itself, as bound here
        bodies = [tree.body, *(n.body for n in tree.body if isinstance(n, ast.ClassDef))]
        for node in (n for body in bodies for n in body):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                taken = {
                    n.attr
                    for n in ast.walk(node.value)
                    if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in aliases
                } | {n.id for n in ast.walk(node.value) if isinstance(n, ast.Name) and n.id in symbols}
                if taken:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    found |= taken | {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}
        return found

    def hub_name_users(self, name):
        """The files that run a hub which re-exports names from `name` (rebinds) and use one of them. A module split
        out of a hub (backend/execution.py's siblings) reaches, as if they ran it directly, the hub's users that call
        its functions through the hub, though the map stops at the hub itself: an edit there then runs what an edit to
        that code ran before the split, restricted to the files that name it."""
        found = set()
        # A hub, a package initializer or a test helper selects its own direct users already; through another hub
        # that re-exports it (app.py's `from .store import H`) it would select most of the suite.
        if not name.endswith(".py") or "/tests/" in name or Path(name).name == "__init__.py":
            return found
        if is_hub(self.run_by.get(name, ())):
            return found
        for hub in self.run_by.get(name, ()):
            users = self.run_by.get(hub, ())
            if is_test(hub) or not is_hub(users) or not (bound := self.rebinds(hub, name)):
                continue
            found |= {user for user in users if user != name and bound & self.uses(user)}
        return found

    def path_readers(self, name):
        """The files that read a changed path or a folder that contains it."""
        users = set(self.read_by.get(name, set()))
        for parent in list(Path(name).parents)[:-1]:
            users |= self.read_by.get(str(parent) + "/", set())
        return users

    def readers(self, name, added):
        """The files that read a changed file: by its path, through a folder that holds it, a glob on an unknown
        folder, or a listing (one that uses only names sees it only when it is new)."""
        users = self.path_readers(name)
        users |= {
            p for p, patterns in self.globs.items() if any(fnmatch.fnmatchcase(Path(name).name, g) for g in patterns)
        }
        users |= self.listed_by(name, added)
        return users

    def listed_by(self, name, added):
        """The files whose listing of a folder holds a changed file: `web/*.ts` lists web/src/x.ts too only when recursive
        (`rglob`, `**`), and a listing that uses only names sees it only when it is new."""
        folder = str(Path(name).parent)
        return {
            p
            for p, listings in self.listings.items()
            if any(
                (folder == d or recursive and folder.startswith(d + "/"))
                and fnmatch.fnmatchcase(Path(name).name, g)
                and (not names_only or name in added)
                for d, g, recursive, names_only in listings
            )
        }

    def fixture_users(self, name, read):
        """Tests that use a non-autouse conftest fixture whose body runs `name` (or reads it, when `read`)."""
        if self._fixture_tests is None:
            # Asked for every file the walk in `affected` meets: the tests naming each fixture, gathered once rather
            # than every test's names scanned again per question.
            wanted = {f for fixtures in self.fixtures.values() for f in fixtures}
            self._fixture_tests = defaultdict(set)
            for p, names in self.names.items():
                if is_test(p):
                    for f in wanted & names:
                        self._fixture_tests[f].add(p)
        users = set()
        for conftest, fixtures in self.fixtures.items():
            used = {
                f
                for f, (runs, reads) in fixtures.items()
                if name in runs or read and (name in reads or any(name.startswith(d) for d in reads if d.endswith("/")))
            }
            if used:
                folder = str(Path(conftest).parent)
                users |= {
                    p
                    for f in used
                    for p in self._fixture_tests.get(f, ())
                    if folder == "." or p.startswith(folder + "/")
                }
        return users

    def below(self, conftest):
        folder = str(Path(conftest).parent)
        return {p for p in self.files if is_test(p) and (folder == "." or p.startswith(folder + "/"))}

    def affected(self, changed, added=None, via=None):
        """Changed files, and every tracked file that runs one of them, directly or through files that run each
        other, or that reads one; files that depend on everything and whatever runs them. A listing that uses only
        names sees added files (None: any changed file may be new). A test that reaches a file only through a conftest
        fixture is not followed (rule 2 runs the smoke set for it); each such file is added to `via`, when given."""
        changed = set(changed)
        added = changed if added is None else set(added)
        seen = changed | self.everything
        pending = list(seen)
        while pending:
            name = pending.pop()
            users = set(self.run_by.get(name, ()))
            if name in changed:
                users |= self.readers(name, added)
            if via is not None and self.fixture_users(name, name in changed):
                via.add(name)
            for user in users - seen:
                seen.add(user)
                pending.append(user)
        return seen

    def read_by_tests(self, changed, added=None, via=None):
        """For data that only code reads (read_only below): the files that read a changed one, and of the checks, the
        tests among those readers and the ones that run a reader directly. Not everything that
        imports a reader: backend/manual.py reads docs/ and backend.app imports it, which would make every page edit
        run the suite. A test that sees such a file only through the app must name its path or folder literally. Files
        that depend on everything (they list the repository) read it too. A reader reached only through a conftest
        fixture is added to `via`, when given (rule 2), and its tests are not selected."""
        changed = set(changed)
        added = changed if added is None else set(added)
        readers, out = set(self.everything), set(changed)
        for name in changed:
            readers |= self.readers(name, added)
            if via is not None and self.fixture_users(name, True):
                via.add(name)
        out |= readers
        for reader in readers:
            if not is_test(reader):
                out |= {user for user in self.run_by.get(reader, ()) if is_test(user)}
                if via is not None and self.fixture_users(reader, False):
                    via.add(reader)
        return out


# Changes that steer every test rather than particular ones: dependency pins and pytest's own configuration (conftest
# hooks and autouse fixtures, pytest.ini).
FULL_SUITE = ("pytest.ini", "package.json", "package-lock.json", ".gitignore")
# How the checks run: the workflow. A change runs the tests that read it (the selector's own tests among them), and a
# workflow change also builds the Caddy image, whose job only it defines. The selector, scripts/pr_checks.py, is code:
# its tests run like any other module's.
PR_WORKFLOW = ".github/workflows/pr-checks.yml"
# The smoke set (scripts/queue-smoke.json, checked by smoke_check): a few Python test files, measured to fit one VM. An
# uncertain pull request or queue group runs it, so nothing widens to the full suite.
SMOKE_FILE = "scripts/queue-smoke.json"
# A changed conftest runs the tests below it while there are at most this many; more, and the smoke set runs instead.
CONFTEST_BELOW_LIMIT = 25
# The Caddy container job builds the server image (Dockerfile, docker/, the screen relay it compiles) and runs its
# entrypoint's caddy-config, backend/caddy_assets.py. The image also compiles and imports the Python source; a plan
# that skips the job runs those checks itself (image_checks).
CADDY_INPUTS = ("Dockerfile", ".dockerignore", "compose.yaml", "compose.screen-relay.yaml", "docker/", "relay-rs/")
CADDY_ROOTS = ("backend/caddy_assets.py", "backend/tests/test_caddy_container.py")


# Data folders that one tool owns. A changed, added or deleted file under one of these folders runs exactly the tests
# listed for it, and no other test. The generic data path would instead run every module that globs *.json on an
# unknown folder, and those reach conftest: one baseline piece selected 930 Python tests. The gates do not depend on
# this table. The static job in .github/workflows/pr-checks.yml runs scripts/lint.sh (ruff against its baseline) and
# scripts/check_types.sh (ty against its baseline) on every pull request that is not a draft, and on every
# merge group. A draft skips the static job until it is marked ready. The table chooses only the tests.
OWNED_DATA = {
    # The advisory gate's inventories and dispositions, and its pre-#4077 fixture (scripts/osv_gate.py).
    "scripts/advisories/": ("scripts/tests/test_osv_gate.py",),
    "scripts/tests/fixtures/advisories/": ("scripts/tests/test_osv_gate.py",),
    "baselines/": (
        "scripts/tests/test_lint_baseline.py",  # scripts/lint_baseline.py: baselines/ruff
        "scripts/tests/test_ty_baseline.py",  # scripts/ty_baseline.py and check_ty_ratchet.py
        "scripts/tests/test_baseline_files.py",  # scripts/baseline_files.py: the folders the two scripts share
    ),
}


def owned_data(name):
    """(folder, owning tests) for a file under an OWNED_DATA folder, else None."""
    for folder, tests in OWNED_DATA.items():
        if name.startswith(folder):
            return folder, tests
    return None


def owned_reason(owned):
    """The reason line for the changed files that OWNED_DATA covers."""
    folders = sorted({owned_data(name)[0] for name in owned})
    return f"owned data: {', '.join(folders)} runs its owners' tests"


def unread(name):
    """No test or script reads screenshots, retired designs or the top-level pages."""
    return name.startswith(("docs/images/", "docs/history/")) or ("/" not in name and name.endswith(".md"))


def read_only(name):
    """Data that code reads but no test imports: docs pages (the manual, the OpenAPI copy, the API guide) and GitHub
    files (release tests parse the workflows). A change runs the tests that read it (DependencyMap.read_by_tests), not
    everything that imports a reader."""
    return name.startswith(("docs/", ".github/"))


def pinned(name):
    """A dependency pin or one of FULL_SUITE: a change runs the tests that read it, and the smoke set (rule 2)."""
    return name in FULL_SUITE or re.fullmatch(r"requirements[\w.-]*\.txt", Path(name).name) is not None


def smoke(root=ROOT):
    """The smoke set's Python test files (SMOKE_FILE): what an uncertain change runs."""
    data = json.loads((root / SMOKE_FILE).read_text())
    return sorted(e["file"] for e in data["python"])


def name_status(text):
    """(status, path, old path or None, similarity) for each record of `git diff --name-status -M -z`."""
    fields = text.split("\0")
    out, i = [], 0
    while i < len(fields) and fields[i]:
        code = fields[i]
        if code[:1] in ("R", "C") and i + 2 < len(fields):
            out.append((code[:1], fields[i + 2], fields[i + 1], int(code[1:] or 0)))
            i += 3
        elif i + 1 < len(fields):
            out.append((code[:1], fields[i + 1], None, 100))
            i += 2
        else:
            break
    return out


SCRIPT_SRC = re.compile(r"""<script\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def script_srcs(path, diff):
    """The files an index.html diff's added lines load with <script src>, as repository paths beside index.html."""
    folder = str(Path(path).parent)
    out = set()
    for line in diff.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for src in SCRIPT_SRC.findall(line):
            src = src.split("?", 1)[0].split("#", 1)[0]
            if src and not src.startswith("//") and not re.match(r"[a-z][a-z0-9+.-]*:", src, re.IGNORECASE):
                out.add(os.path.normpath(os.path.join(folder, src.lstrip("/"))))
    return sorted(out)


def script_changes(base, head, changed, root=ROOT):
    """Rule 5: an index.html that changes <script src> names changes the files those names load, so each counts as
    changed (a renamed script runs as itself, not only by its old name). Git failing adds nothing."""
    found = set()
    for path in changed:
        if Path(path).name != "index.html" or not (root / path).is_file():
            continue
        try:
            ancestor = subprocess.check_output(["git", "merge-base", base, head], cwd=root, text=True).strip()
            diff = subprocess.check_output(
                ["git", "diff", "-U0", "--no-renames", ancestor, head, "--", path], cwd=root, text=True
            )
        except (subprocess.CalledProcessError, OSError):
            continue
        found |= set(script_srcs(path, diff))
    return sorted(found)


def selection(changed, event="pull_request", root=ROOT, graph=None, base=None, added=None, head="HEAD"):
    """The checks a change runs. A pull request or merge queue group never runs the full default suite (release
    validation does). Main and scheduled runs keep the full suite (python None). A rule that departs from the measured
    dependency map says so in `uncertain`, and `reason` names the rules that applied (rules 4 and 6, for the old web
    app's browser scripts, went with it):

    0. A file under an OWNED_DATA folder runs the tests listed for that folder, and no other test.
    1. A file gone from the tree (a deletion, or the old side of a rename) runs the tests that name, import or read it
       directly. Data that code reads (docs, GitHub files) runs the tests that read it.
       A gone file that code other than a test names or reads adds the smoke set.
    2. A pin (FULL_SUITE, requirements*.txt) runs the tests that read it directly, and the smoke set.
       A conftest that changed or was deleted runs the tests below it while there are at most CONFTEST_BELOW_LIMIT (and the
       tests that use its fixtures), else the smoke set. A conftest that a change only reaches, through code it runs or
       reads, adds the smoke set; the tests below it are not reached through it.
    3. A Python file the map cannot parse, or does not know, runs the tests that name its path, else the smoke set.
    5. An index.html that changes <script src> names adds the files it now names (prepare, through script_changes).
    7. A path a CONTENT_SWEEPS test reads turns that slow test on in the contracts job (`sweeps`), with its environment.
    8. A file under MIGRATIONS runs UPGRADE_TESTS, which a light plan keeps (narrow).
    9. Guard tests (`guards`, which a light plan keeps): a file under CLI_COMMANDS runs CLI_SPEC and CLI_FIXTURES.
       A backend module (serves) runs WIRE_CONTRACT.
    10. Inputs in CHECK_ALSO run the tests that exercise them through HTTP or catalog discovery.
    11. A changed or gone workflow (WORKFLOW) runs the SCRIPT_TESTS files that name it as guards, and turns on their
        slow tests in the contracts job (`sweeps`).
    12. A gone top-level folder, or more than LARGE_DELETION gone files, runs every SCRIPT_TESTS file as a guard, and
        turns on the slow tests of those that have them (`sweeps`).

    `added` names the new files (None: any changed file may be new).
    """
    rust = sorted(crate for crate, inputs in RUST_INPUTS.items() if any(p.startswith(inputs) for p in changed))
    runner = bool(rust) or any(
        p.startswith(("runner/", "runner_support/", "runner-rs/", "relay-rs/"))
        or p in ("backend/harness_actions.py", "backend/runner_versions.py")
        for p in changed
    )
    if event not in ("pull_request", "merge_group"):
        return {
            "python": None,
            "caddy": True,
            "contracts": True,
            "sweeps": sorted(CONTENT_SWEEPS),
            "rust": rust,
            "conformance": runner,
            "reason": "main runs the full default suite",
            "uncertain": [],
        }
    notes, uncertain = [], []
    sweeps = content_sweeps(changed)
    guards = set()

    def plan(python=(), caddy=False, contracts=False, reason=None):
        return {
            "python": sorted(p for p in python if is_test(p)),
            "conformance": runner,
            "rust": rust,
            "caddy": caddy,
            "contracts": contracts or bool(sweeps),
            "sweeps": sweeps,
            "guards": sorted(guards),
            "reason": reason or "; ".join(dict.fromkeys(["measured dependency map", *notes])),
            "uncertain": uncertain,
        }

    if not changed:
        uncertain.append("empty diff: nothing to map")
        return plan(smoke(root), reason="empty diff: smoke set")
    large = large_deletion(changed, root)  # rule 12 counts every gone path, owned data and unread ones included
    names = [n for n in changed if not unread(n)]
    owned = [n for n in names if owned_data(n)]  # OWNED_DATA first: these never reach the generic data path
    owned_tests = {test for n in owned for test in owned_data(n)[1]}
    names = [n for n in names if n not in owned]
    if not names and not large:
        if owned:
            return plan(owned_tests, reason=owned_reason(owned))
        return plan(reason="documentation that no test or script reads")
    graph = graph or DependencyMap(root)
    added = set(names) if added is None else set(added)
    live = [n for n in names if (root / n).is_file()]
    gone = [n for n in names if n not in live]
    python, seeds, touched = set(), set(live), set()
    smoke_python = False
    via = set()  # files that reach tests only through a conftest fixture (rule 2)
    for name in gone:  # rule 1
        uncertain.append(f"rule 1: {name} is gone")
        if read_only(name) and not graph.code(name):
            found = graph.read_by_tests([name], added, via)
            touched |= found
        else:
            found = graph.named_by(name) | graph.readers(name, added)
            if any(not is_test(p) for p in found):
                smoke_python = True
                uncertain.append(f"rule 1: {name} is named or read by code that is not a test: smoke set")
        python |= {p for p in found if is_test(p)}
    if gone:
        notes.append("rule 1: gone files")
    data = [n for n in live if read_only(n) and not graph.code(n)]
    seeds -= set(data)
    conftests = [n for n in names if Path(n).name == "conftest.py"]
    seeds -= set(conftests)
    for name in conftests:  # rule 2: a changed or deleted conftest
        below = graph.below(name)
        fixtures = set(graph.fixtures.get(name, {}))
        python |= {p for p in below if fixtures & graph.names.get(p, set())}
        if len(below) <= CONFTEST_BELOW_LIMIT:
            python |= below
            uncertain.append(f"rule 2: conftest {name} runs the {len(below)} tests below it")
        else:
            smoke_python = True
            uncertain.append(f"rule 2: conftest {name} has {len(below)} tests below it: smoke set")
    pins = [n for n in names if pinned(n)]
    seeds -= set(pins)
    for name in pins:  # rule 2: a pin
        direct = graph.readers(name, added)
        python |= {p for p in direct if is_test(p)}
        smoke_python = True
        uncertain.append(f"rule 2: pin {name}: the tests that read it, and the smoke set")
    if conftests or pins:
        notes.append("rule 2: conftest or pin")
    unknown = [n for n in live if n in graph.unparsed or n not in graph.files]
    seeds -= set(unknown)
    for name in unknown:  # rule 3
        direct = {t for t in graph.named_by(name) if is_test(t)}
        python |= direct
        if direct:
            uncertain.append(f"rule 3: unknown {name} names {len(direct)} test(s)")
        else:
            smoke_python = True
            uncertain.append(f"rule 3: unknown {name}: smoke set")
    if unknown:
        notes.append("rule 3: unknown files")
    extra_checks = additional_checks(names, root)
    if extra_checks:
        notes.append("rule 10: HTTP and catalog checks")
        python |= {p for p in extra_checks if is_test(p)}
    touched |= graph.affected(sorted(seeds), added, via)
    if data:
        touched |= graph.read_by_tests(data, added, via)
    if via:
        smoke_python = True
        notes.append("rule 2: conftest fixture")
        uncertain.append(
            f"rule 2: {', '.join(sorted(via)[:3])}{' and more' if len(via) > 3 else ''} reach tests only through a "
            "conftest fixture: the direct readers and the smoke set"
        )
    reached = sorted(c for c in touched if Path(c).name == "conftest.py" and c not in names)
    for conftest in reached:  # rule 2: a conftest reached through code a change runs or reads, not changed itself
        smoke_python = True
        uncertain.append(f"rule 2: {conftest} is reached, not changed: direct readers and smoke set")
    if reached:
        notes.append("rule 2: reached conftest")
    python |= {p for p in touched if is_test(p)}
    if smoke_python:
        python |= set(smoke(root))
    if owned:
        python |= owned_tests
        notes.append(owned_reason(owned))
    if any(n.startswith(MIGRATIONS) for n in names):  # rule 8
        guards |= {t for t in UPGRADE_TESTS if (root / t).is_file()}
        notes.append("rule 8: a migration runs the upgrade tests")
    # Command-table sweeps apply only to changed command modules; they do not alter import traversal or hub counts.
    python |= {test for name in names for test in graph.command_sweeps_for(name)}
    if any(n.startswith(CLI_COMMANDS) for n in names):
        cli_guards = {t for t in (CLI_SPEC, CLI_FIXTURES) if (root / t).is_file()}
        if cli_guards:
            guards |= cli_guards
            notes.append("rule 9: a CLI command change runs the CLI spec and frozen command-line tests")
    if any(serves(n) for n in names) and (root / WIRE_CONTRACT).is_file():
        guards.add(WIRE_CONTRACT)
        notes.append("rule 9: a backend module runs the runner wire contract")
    script_sweeps = set()
    workflows = [n for n in names if WORKFLOW.fullmatch(n)]
    for name in workflows:  # rule 11
        readers = {
            t for t in graph.named_by(name) if t.startswith(SCRIPT_TESTS) and is_test(t) and (root / t).is_file()
        }
        guards |= readers
        script_sweeps |= with_slow(readers, root, graph)
    if workflows:
        notes.append("rule 11: a workflow runs the script tests that name it, slow tests included")
    if large:  # rule 12
        everything = script_tests(root)
        guards |= set(everything)
        script_sweeps |= with_slow(everything, root, graph)
        notes.append(f"rule 12: {large}: every script test, slow tests included")
        uncertain.append(f"rule 12: {large}: every script test runs, slow tests included")
    if script_sweeps:
        sweeps = sorted(set(sweeps) | script_sweeps)
    python |= guards
    caddy = any(n.startswith(CADDY_INPUTS) for n in names) or bool(touched & set(CADDY_ROOTS)) or PR_WORKFLOW in names
    contracts = any(n.startswith(CONTRACT_INPUTS) for n in names) or bool((touched | python) & set(CONTRACT_TESTS))
    return plan(python, caddy=caddy, contracts=contracts)


def changed_files(base, head="HEAD", root=ROOT, only=None):
    """The paths a pull request or queue group changes, from base's merge point to head. Renames are found (-M): a moved
    file lists its new path and its old one, which is gone (rule 1). `only="A"` lists the files it adds: the new paths
    of added and renamed files. Git failing gives an empty list, which selection runs as the smoke set."""
    try:
        ancestor = subprocess.check_output(["git", "merge-base", base, head], cwd=root, text=True).strip()
        raw = subprocess.check_output(["git", "diff", "--name-status", "-M", "-z", ancestor, head], cwd=root)
    except (subprocess.CalledProcessError, OSError):
        return []
    out = set()
    for status, path, old, _similarity in name_status(raw.decode()):
        if only == "A":
            if status in ("A", "R"):
                out.add(path)
            continue
        out.add(path)
        if old is not None:
            out.add(old)
    return sorted(out)


def smoke_check(root=ROOT):
    """Problems with SMOKE_FILE, for the static job: an unreadable file; an entry whose test file is missing; an entry
    with no measured time or no one-line reason; a repeat; or a total that needs more than one VM. An empty list means
    the set is sound."""
    try:
        data = json.loads((root / SMOKE_FILE).read_text())
    except (OSError, ValueError) as error:
        return [f"{SMOKE_FILE}: {error}"]
    if not isinstance(data, dict):
        return [f"{SMOKE_FILE}: not a JSON object"]
    problems = []
    entries = data.get("python")
    if not isinstance(entries, list) or not entries:
        return ["python: no entries"]
    names, total = [], 0.0
    for entry in entries:
        name = entry.get("file") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            problems.append("python: an entry has no file")
            continue
        names.append(name)
        seconds, reason = entry.get("seconds"), entry.get("reason")
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            problems.append(f"python {name}: no measured seconds")
        else:
            total += seconds
        if not isinstance(reason, str) or not reason.strip() or "\n" in reason:
            problems.append(f"python {name}: needs a one-line reason")
        if not is_test(name) or not (root / name).is_file():
            problems.append(f"python {name}: no such test file")
    if len(set(names)) != len(names):
        problems.append("python: an entry is repeated")
    if job_count(total, "python") != 1:
        problems.append(f"python smoke set takes {total:.0f}s: more than one VM")
    return problems


# Test files that run the release's own native binaries (runner-rs, relay-rs), by what their source names: the release
# gate gives them python shards 1-3 (release_checks.NATIVE_SHARDS), and the incremental plan its waiting VMs
# (release_increment.build_jobs); every other python VM starts without the binaries.
NATIVE_TEST = re.compile(
    r'rust_binary|TICO_RUNNER_BIN|TICO_SCREEN_RELAY_BIN|target/release|"target" / "release"|'
    r'engine\.current|screen_binary|from runner(?:_support)? import engine|runner(?:_support)?\.engine|'
    # scripts/tico-computer runs the checkout's runner (install, status: runner_support/engine.py finds
    # the binary).
    r'"scripts" / "tico(?:-computer)?"\)|scripts/tico(?:-computer)?"'
)
# A test module importing another test module (test_screen borrows test_screen_relay_contract's running_service).
TEST_IMPORT = re.compile(
    r'from\s+((?:backend|runner_support|scripts)\.tests(?:\.\w+)*)\s+import\s+([\w, ]+)|'
    r'import\s+((?:backend|runner_support|scripts)\.tests(?:\.\w+)+)'
)


def native_test_files(names, root=ROOT):
    """The files of `names` that run the native binaries: they name them, or import a test module that does. Only the
    named files and the test modules they import are read (no folder listing: PR checks' selector would take one as
    reading every test, and run the whole suite for any test change). `root`: the checkout they are read from (the
    incremental plan reads the candidate's). release_checks.py and release_increment.py both use this rule: keep it
    here, since CI checks the planner out with this file alone beside it (ci.yml `validation-control`)."""
    root = Path(root)
    texts, verdicts = {}, {}

    def text(name):
        if name not in texts:
            try:
                texts[name] = (root / name).read_text(errors='replace')
            except OSError:  # not a file here (a test's stand-in name, a package): nothing to run natively
                texts[name] = ''
        return texts[name]

    def imports(source):
        for package, members, module in TEST_IMPORT.findall(source):
            if module:
                yield module.replace('.', '/') + '.py'
            else:
                yield package.replace('.', '/') + '.py'
                yield from (f"{package.replace('.', '/')}/{m.strip()}.py" for m in members.split(',') if m.strip())

    def native(name, seen=()):
        if name not in verdicts:
            source = text(name)
            verdicts[name] = bool(NATIVE_TEST.search(source)) or any(
                native(path, (*seen, name)) for path in imports(source) if path not in seen and path != name
            )
        return verdicts[name]

    return {name for name in names if native(name)}


def collect(root=ROOT):
    """The whole default suite's tests per file (about a minute on a hosted runner), checked against the release gate's
    filesystem shard list (validate_shard_coverage). The test collection job (pr-checks.yml `collection`) runs it on
    every pull request and queue group beside the tests: a test file that no longer imports fails there even when no
    plan selects it. A plan for main or a schedule (python None) still counts by it."""
    # Direct script execution puts scripts/ on sys.path; package imports (including tests) use the relative form.
    if __package__:
        from .release_checks import validate_shard_coverage
    else:
        from release_checks import validate_shard_coverage
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0"]
    process = subprocess.Popen(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stdout, stderr = process.communicate()
    if process.returncode:
        raise RuntimeError("Default collection failed:\n" + stdout[-4000:] + stderr[-4000:])
    counts = collected_counts(stdout)
    if not counts:
        raise RuntimeError("Default suite collected no tests")
    validate_shard_coverage(counts, selection=(), root=root)
    return counts


def collected_counts(stdout):
    """{test file: default tests} from `pytest --collect-only -q` output."""
    return Counter(line.split("::", 1)[0] for line in stdout.splitlines() if "::" in line and not line.startswith(" "))


def collect_files(files, root=ROOT):
    """Default (not slow) tests per file among `files`, collected the way their legs run them (by path): a pull
    request's or queue group's plan collects only what it selected, in seconds. A file with none drops out (a changed
    test whose tests are all slow). A collection error fails the plan, as it would fail the leg."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", *files],
        cwd=root,
        env={k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 5:  # no test collected: every selected test is slow, which the release gate runs
        return Counter()
    if result.returncode:
        raise RuntimeError("Collection of the selected tests failed:\n" + result.stdout[-4000:] + result.stderr[-4000:])
    return collected_counts(result.stdout)


def weights(counts, timings, fallback=1.0):
    # Use measured per-file wall time, including setup/teardown. Unknown files use
    # the observed seconds/test, so adding files cannot put all unknown work in one VM.
    known = {
        name: float(timings[name])
        for name in counts
        if name in timings
        and isinstance(timings[name], (int, float))
        and math.isfinite(timings[name])
        and 0 < timings[name] < 86400
    }
    seconds_per_test = sum(known.values()) / sum(counts[n] for n in known) if known else fallback
    return {n: known.get(n, counts[n] * seconds_per_test) for n in counts}


def job_count(seconds, kind, target=JOB_SECONDS):
    """VMs for `seconds` of one-worker test time: each holds WORKERS x (target - setup) of it, so no VM is planned past
    `target`, setup included. A selection that fits one VM takes one VM. Never more than MAX_JOBS."""
    per_job = WORKERS * max(target - SETUP_SECONDS[kind], 30)
    return max(1, min(MAX_JOBS, math.ceil(seconds / per_job)))


def overrun_warnings(loads, setup, target, kind):
    """Annotation lines for a plan whose busiest VM runs past `target` (setup included): one file longer than a VM, or
    the MAX_JOBS cap holding the VMs. `loads` are one-worker seconds per VM; each VM runs WORKERS test workers."""
    worst = max(loads, default=0) / WORKERS + setup
    if worst <= target:
        return []
    return [
        f"::warning::A {kind} VM is planned for {worst:.0f}s against the {target:.0f}s target ({len(loads)} VMs, "
        f"cap {MAX_JOBS}): raise TICO_CI_MAX_JOBS or split the file"
    ]


def groups(counts, timings, total=None, kind="python", fallback=1.0, target=JOB_SECONDS):
    seconds = weights(counts, timings, fallback)
    if total is None:
        total = job_count(sum(seconds.values()), kind, target)
    out, loads = [[] for _ in range(total)], [0.0] * total
    for name in sorted(counts, key=lambda n: (-seconds[n], n)):
        i = min(range(total), key=lambda i: (loads[i], i))
        out[i].append(name)
        loads[i] += seconds[name]
    return [sorted(g) for g in out], loads


def size_groups(counts, timings, fixed=0, ceiling=CEILING["pull_request"], cap=MAX_JOB_SECONDS):
    """The Python VM groups of a plan at the smallest target that keeps its test jobs within `ceiling`. `fixed` is the
    jobs that always run (conformance, the Rust tests and contracts). The target starts at JOB_SECONDS and rises by
    TARGET_STEP_SECONDS up to `cap`; past that the plan keeps the cap's VMs, and its count may exceed the ceiling."""
    target = JOB_SECONDS
    while True:
        split, loads = groups(counts, timings, target=target)
        tests = sum(1 for group in split if group) + fixed
        if tests <= ceiling or target >= cap:
            return {"split": split, "loads": loads, "target": target, "tests": tests}
        target = min(cap, target + TARGET_STEP_SECONDS)


def merge_parent(base, head="HEAD", root=None):
    """The base a pull request is checked against. GitHub checks out the PR merged into the current base branch, while
    the event's base sha is the branch tip when the PR was last updated; diffing from that older sha would count
    everything main gained since as the PR's own change."""

    def git(*args):
        return subprocess.run(["git", *args], cwd=root or ROOT, capture_output=True, text=True, check=False)

    parents = git("rev-list", "--parents", "-n", "1", head).stdout.split()[1:]
    if base and len(parents) == 2 and git("merge-base", "--is-ancestor", base, parents[0]).returncode == 0:
        return parents[0]
    return base


def image_checks(changed, root=ROOT):
    """The image build's own Python checks, for a selective plan that skips the Caddy job: compile each changed file
    and run the Dockerfile's import line (backend.app and friends) here."""
    for name in changed:
        if name.endswith(".py") and (root / name).is_file():
            compile((root / name).read_bytes(), name, "exec")
    found = re.search(r"python -c '(import [^']+)'", (root / "Dockerfile").read_text())
    if not found:
        raise RuntimeError("Dockerfile import check not found; keep it in step with image_checks")
    subprocess.run([sys.executable, "-c", found.group(1)], cwd=root, check=True)


# The Rust lint, desktop and advisories jobs check their own folders, so a pull request or merge queue group starts a
# VM only when its change touches one (scripts/rust_checks.sh lists the Rust crates; desktop/ is the Electron shell).
# A diff that could not be read runs every job here.
# The advisories job (scripts/osv_gate.py) scans the dependency inputs: the Python, npm and Cargo locks, both vendor
# folders, the vendor and uv inventories and the dispositions in scripts/advisories/, and the gate, its pinned scanner and
# its fixture. A uv pin a script changes reaches it through scripts/advisories/tools.json, which the drift gate
# (scripts/gates/advisory_inputs.py, every pull request) keeps in step with the scripts.
QUEUE_JOB_PATHS = {
    "rust_lint": re.compile(
        r"(runner-rs|relay-rs|tools/release-command|tools/trust-list-check|contracts/runner)/|scripts/rust_checks\.sh$"
    ),
    "advisories": re.compile(
        r"(.*/)?(requirements[^/]*\.txt|package-lock\.json|Cargo\.lock)$|templates/employee-repo/ui/vendor/"
        r"|scripts/advisories/|scripts/tests/fixtures/advisories/|scripts/osv_gate\.py$|scripts/pinned_tool\.sh$"
    ),
    "desktop": re.compile(r"desktop/"),
}


def queue_jobs(changed):
    """Which of QUEUE_JOB_PATHS' jobs a change runs: those whose folders it touches, or all of them for an empty diff."""
    return {job: not changed or any(paths.match(name) for name in changed) for job, paths in QUEUE_JOB_PATHS.items()}


# The web app's jobs (pr-checks.yml web-build, web-lint and web-tests) start a VM only when a change can break them.
# web-build (its types, with the routes and API types it generates, its build and bundle budget) and web-lint (eslint
# reads the generated types) run for a change under web/, for one to what makes the v2 API document its types come
# from (WEB_API_INPUTS, shapes_the_api, or a backend module that declares a model on either side of the change:
# API_SHAPES), and for a change to the checks themselves. web-tests (vitest) runs for a change under web/ and for a
# file outside it that a web test reads by path (web_test_reads): the tests import no generated file at run time
# (schema.d.ts is types; routeTree.gen.ts is generated in the job). A pull request runs the tests related to the files it
# changed (`vitest related`, which follows imports only) when each is a script under web/src/ outside its test setup,
# plus the tests that read a changed outside file; anything else (a stylesheet or other file a test reads by path, a
# config, a package, the setup, a gone file) and every queue group run the whole suite. Either way the tests split across
# WEB_TEST_SHARDS VMs: how many files a related run starts from says nothing about how many tests import them (one shared
# component took a single VM over seven minutes). A diff that could not be read runs everything.
WEB_API_INPUTS = (
    "backend/api_contract.py",
    "backend/api_routing.py",
    "backend/app.py",
    "backend/openapi_v2.py",
    "backend/requirements.txt",
    "backend/requirements-dev.txt",
    "backend/route_policy.py",
    "scripts/ci_install.sh",
    "scripts/gen_ui_types.py",
)
API_SHAPES = re.compile(r"\*\*api_v2\(|\bBaseModel\b|\bpydantic\b|\bresponse_model\b|\bTypedDict\b")
CHECKS_THEMSELVES = (PR_WORKFLOW, "scripts/pr_checks.py")
WEB_TEST_SHARDS = 6
WEB_SETUP = "web/src/test/"  # vitest's setupFiles: every test runs it
WEB_SCRIPTS = (".ts", ".tsx", ".js", ".jsx")  # what `vitest related` follows; a file a test reads by path is not
# A relative path literal in a web test: every test that reads a file resolves one against its own module
# (`new URL('../../../backend/events.py', here)`); a template literal with a placeholder is not a path.
WEB_RELATIVE = re.compile(r"""['"`](\.\.?/[^'"`\s$]*)['"`]""")


def web_test_reads(root=ROOT):
    """{path outside web/ that a web test reads, ending in / for a folder it lists: the tests that read it}."""
    reads = defaultdict(set)
    for test in sorted((root / "web/src").rglob("*.test.*")):
        name = test.relative_to(root).as_posix()
        for literal in WEB_RELATIVE.findall(test.read_text(errors="replace")):
            path = os.path.normpath(os.path.join(os.path.dirname(name), literal.split("?")[0])).replace(os.sep, "/")
            if not path.startswith(("web/", "../")) and path not in (".", "web"):
                reads[path + "/" if literal.endswith("/") else path].add(name)
    return reads


def text_at(rev, name, root=ROOT):
    """`name`'s text at `rev`: "" when rev has no such file, None when git cannot read it. On a blob-less clone git
    fetches the one blob."""
    try:
        listed = subprocess.run(
            ["git", "ls-tree", "--name-only", rev, "--", name], cwd=root, capture_output=True, check=False
        )
        if listed.returncode:
            return None
        if not listed.stdout.strip():
            return ""
        shown = subprocess.run(["git", "show", f"{rev}:{name}"], cwd=root, capture_output=True, check=False)
    except OSError:
        return None
    return None if shown.returncode else shown.stdout.decode(errors="replace")


def builds_the_web(name, root=ROOT, before=None):
    """True for a file the web app's types, lint or build read: under web/, or one the API document is made from.
    `before`: the revision the change starts from, so a change that removes a file's last declaration counts; "" when
    git could not name it, None when there is no base (the file as it is now decides)."""
    if name.startswith("web/") or name in WEB_API_INPUTS or name in CHECKS_THEMSELVES:
        return True
    if name.startswith(("backend/api_answers/", "backend/api_schemas/")) or shapes_the_api(name, root):
        return True
    if not (name.startswith("backend/") and name.endswith(".py")) or "/tests/" in name:
        return False
    try:
        if API_SHAPES.search((root / name).read_text(errors="replace")):
            return True
    except OSError:
        return True  # gone: what declared a route or model may have gone with it
    if before is None:
        return False
    old = text_at(before, name, root) if before else None
    return old is None or bool(API_SHAPES.search(old))


def web_shards():
    """web-tests' matrix, for the whole suite and a related run alike."""
    return [f"{k}/{WEB_TEST_SHARDS}" for k in range(1, WEB_TEST_SHARDS + 1)]


def web_plan(changed, event, base=None, head="HEAD", root=ROOT):
    """{build: run web-build and web-lint, tests: "none" | "related" | "full", related: the files under web/ a related
    run starts from, shards: web-tests' matrix}. `base` and `head` bound the change, as for changed_files."""
    shards = web_shards()
    if not changed:
        return {"build": True, "tests": "full", "related": [], "shards": shards}
    before = None
    if base:
        found = subprocess.run(["git", "merge-base", base, head], cwd=root, capture_output=True, text=True, check=False)
        before = found.stdout.strip() if found.returncode == 0 else ""

    def build():
        return any(builds_the_web(name, root, before) for name in changed)

    web = [name for name in changed if name.startswith("web/")]
    themselves = bool(set(CHECKS_THEMSELVES) & set(changed))
    reads = web_test_reads(root)
    readers = sorted(
        {
            test
            for name in changed
            if not name.startswith("web/")
            for path, tests in reads.items()
            if name == path or (path.endswith("/") and name.startswith(path))
            for test in tests
        }
    )
    if not web and not themselves and not readers:
        return {"build": build(), "tests": "none", "related": [], "shards": shards}
    scripts = [
        n
        for n in web
        if n.startswith("web/src/") and n.endswith(WEB_SCRIPTS) and not n.startswith(WEB_SETUP) and (root / n).is_file()
    ]
    if event != "pull_request" or themselves or len(scripts) != len(web):
        return {"build": build(), "tests": "full", "related": [], "shards": shards}
    related = [n.removeprefix("web/") for n in sorted({*web, *readers})]
    return {"build": build(), "tests": "related", "related": related, "shards": shards}


# The formal gate (pr-checks.yml formal, scripts/check_formal.py) runs for what the local gate runs it for
# (scripts/check.sh formal_inputs, kept equal to FORMAL_INPUTS by a test), and wider, since it is the only place the
# models run: the folders the traced web modules import from, the runner's source, pytest.ini (check_formal.py's pytest
# runs inherit its options, so it can deselect a trace test), a selection that reaches a traced backend harness
# (FORMAL_TRACE) through any chain, and the checks themselves. A diff that could not be read runs it.
FORMAL_INPUTS = (
    r"^formal/|^scripts/check_formal\.py$|^web/src/(data/held|live/stream|features/calls/session)(\.trace\.test)?\.ts$|"
    r"^web/src/live/fake-stream\.ts$|^backend/tests/(test_formal_[a-z_]+_trace|helpers/formal_trace)\.py$|"
    r"^backend/execution(_[a-z]+)?\.py$|^backend/modules/channels/calls/calls\.py$|"
    r"^runner-rs/src/(fv_trace|follow|keeper|hosts/codex)(\.rs$|/)"
)
FORMAL_WIDER = re.compile(
    r"^web/src/(api|conversation|data|desktop|lib|live|features/calls)/|^web/package(-lock)?\.json$|"
    r"^runner-rs/(src/|Cargo\.(toml|lock)$)|^pytest\.ini$"
)
FORMAL_TRACE = re.compile(r"^backend/tests/test_formal_[a-z_]+_trace\.py$")


def formal_check(changed, selected):
    """Whether a change runs the formal gate. `selected`: the Python tests its whole selection (before a light plan
    narrows it) reaches, or None for the full suite."""
    if not changed or selected is None or set(CHECKS_THEMSELVES) & set(changed):
        return True
    inputs = re.compile(FORMAL_INPUTS)
    if any(inputs.search(name) or FORMAL_WIDER.search(name) for name in changed):
        return True
    return any(FORMAL_TRACE.match(name) for name in selected)


# The formal gate's runner-rs runs (check_formal.py RUST_TRACES) compile the runner's test binary, most of the job's
# time. What they give depends on the crate, the files outside it that its tests read (RUST_INPUTS) or compile in
# (include_str!, held to this list by a test), the models and the checker, so any other change leaves them out.
FORMAL_RUST = (
    *RUST_INPUTS["runner-rs"],
    "formal/",
    "scripts/check_formal.py",
    "backend/browser_commands.py",
    "contracts/website-sites.json",
    "templates/catalog/assistant/AGENTS.md",
)


def formal_rust(changed):
    """Whether the formal gate, when it runs, also runs the runner-rs traces. A diff that could not be read, and a
    change to the checks themselves, runs them."""
    return not changed or any(name.startswith(FORMAL_RUST) or name in CHECKS_THEMSELVES for name in changed)


# Light runs (`plan --light`). Pull request runs spent about 70% of the CI job-minutes (Nov 8: 418 pull request and 168
# queue job-minutes per merged pull request; superseded pull request runs were 57% of theirs); throughput (20+ merged
# pull requests an hour) needs both tiers smaller. A pull request run is an early signal (depth 1, thirty VMs); a merge
# queue group goes one level further (depth 2, fifty-seven VMs). At the 120 s target those caps hold the one-worker
# test seconds the ten and nineteen 330 s VMs held before (7,200 and 13,680): each VM carries less, so the run ends
# sooner.
# For an event in NARROW, the plan keeps the Python tests of the selection above (unchanged, so release validation's
# incremental runs, scripts/release_increment.py, still select with it) that a change reaches within `depth` levels:
#   level 0: a changed test file;
#   level 1: a file that runs (imports, names) or reads a changed file directly, uses a conftest fixture that runs it,
#            reads the whole repository (DependencyMap.everything), or a rule above picks for it directly (owned data, a
#            changed conftest, docs readers, a gone file's namers), or runs a hub that re-exports a name the changed
#            module defines and uses that name (DependencyMap.hub_name_users: a module split out of a hub);
#   level 2: a file that runs a level-1 file (a test helper or a shared test module included), unless that file is a
#            hub (more than HUB_TEST_USERS tests run it directly: backend/app.py, backend/store.py), whose closure is
#            what made every change select hundreds of tests.
# When it drops anything, by depth or by the cap below, it adds the smoke set (scripts/queue-smoke.json). Then it caps the
# Python tests to `shards` VMs of about NARROW_SHARD_SECONDS, by measured seconds (the run's timings over scripts/test-timings.json), keeping changed
# test files first, then the smoke set, then tests linked to a specific changed file (non-hub links first), then the
# nearer level and the shorter file. What it leaves out is listed in the job summary and in the plan
# (narrow.left_transitive, narrow.left_over_budget), and narrow.dropped gives each left file its reason (depth or
# budget), level and seconds. A light pull request also runs the Caddy job only when the change touches its own inputs
# directly; a queue group keeps it, the contracts, the static checks on its merge commit and the Rust job
# as they were.
# What a queue group leaves out still runs before a release: release validation's incremental runs select with the full
# rules above (the whole transitive closure) over every change since the last full validation, which runs once every 24
# hours (scripts/release_increment.py), and a red one holds the release until a fix selects its failure.
NARROW = {"pull_request": {"depth": 1, "shards": 30}, "merge_group": {"depth": 2, "shards": 57}}
NARROW_SHARD_SECONDS = JOB_SECONDS
HUB_TEST_USERS = 40
# The queue follows these hubs to their direct tests for changes to the corresponding inputs, up to three hops. The
# threads split's modules (thread_record, thread_post, thread_create) were threads.py, whose direct tests (delivery
# among them) a change to that code ran before the split; inbox_threads ranks the sidebar's first group (threads.sidebar).
QUEUE_HUB_INPUTS = {
    "backend/threads.py": (
        "backend/inbox_threads.py",
        "backend/thread_record.py",
        "backend/thread_post.py",
        "backend/thread_create.py",
    ),
    "backend/store.py": ("backend/threads.py",),
    "backend/hubdb.py": ("backend/waiting_on.py",),
}
# Modules split out of one that re-exports every name they define, so callers still import them through it. A light plan
# takes an edit to one as an edit to that module. backend/models.py's request models (M-9a): models.py is no hub, and
# through it alone an edit to TaskCreate's new home reached 22 tests on a pull request instead of 49, and 64 in the queue
# instead of 488. backend/views.py's computers, chat runs and Needs you (M-8a): views.py is a hub the map does not
# follow, and an edit to one module reached about half its pull request plan and a quarter of its queue plan.
SPLIT_FROM = {
    "backend/models_base.py": "backend/models.py",
    "backend/models_tasks.py": "backend/models.py",
    "backend/models_goals.py": "backend/models.py",
    "backend/models_team.py": "backend/models.py",
    "backend/views_machines.py": "backend/views.py",
    "backend/views_conversations.py": "backend/views.py",
    "backend/views_needs.py": "backend/views.py",
}
TIMINGS_FILE = "scripts/test-timings.json"


def narrow_budget(shards):
    """One-worker test seconds that fit `shards` VMs of NARROW_SHARD_SECONDS, setup excluded."""
    return shards * WORKERS * (NARROW_SHARD_SECONDS - SETUP_SECONDS["python"])


API_CONTRACT = ("backend/openapi_v2.py", "backend/api_contract.py")


def shapes_the_api(name, root=ROOT):
    """True for a file the v2 API document is made from: the generator, the contract, an answer (backend/api_answers/)
    or a hand-written schema (backend/api_schemas/), a routes module, or any backend module that declares a route
    (`**api_v2(` on its decorator)."""
    if not (name.startswith("backend/") and name.endswith(".py")) or "/tests/" in name:
        return False
    if (
        name in API_CONTRACT
        or name.startswith(("backend/api_answers/", "backend/api_schemas/"))
        or name.endswith("_routes.py")
    ):
        return True
    try:
        return "**api_v2(" in (root / name).read_text()
    except OSError:
        return False


def is_hub(users):
    return sum(is_test(user) for user in users) > HUB_TEST_USERS


def reach_levels(names, depth, added=None, root=ROOT, graph=None):
    """{file: level} for the files a change reaches within `depth` levels (see NARROW): 0 for the changed files, 1 for
    what uses one directly, 2 for what runs a level-1 file that is not a hub. A package initializer also reaches tests
    through one test helper, up to level 3, while its direct test users stay below the hub limit."""
    graph = graph or DependencyMap(root)
    added = set(names) if added is None else set(added)
    level = dict.fromkeys(names, 0)
    first = set()
    for name in names:
        first |= set(graph.run_by.get(name, ())) | graph.readers(name, added) | graph.fixture_users(name, True)
        if owned := owned_data(name):
            first |= set(owned[1])
        if shapes_the_api(name, root):
            # The contract test reads every route through the app's imports (a hub, not followed within a depth) and
            # no longer reads a committed spec file, so a change to a route, its declaration or the generator names it.
            first.add("backend/tests/test_openapi_v2.py")
        first |= graph.hub_name_users(name)  # a module split out of a hub: see hub_name_users
        if Path(name).name == "conftest.py":  # rule 2: the tests below it while they are few, and its fixtures' users
            below = graph.below(name)
            fixtures = set(graph.fixtures.get(name, {}))
            first |= {p for p in below if len(below) <= CONFTEST_BELOW_LIMIT or fixtures & graph.names.get(p, set())}
        if read_only(name) and not graph.code(name):
            first |= graph.read_by_tests([name], added)
        if not (root / name).is_file():
            first |= graph.named_by(name)
        elif name in graph.unparsed or name not in graph.files:
            first |= {t for t in graph.named_by(name) if is_test(t)}
    # A file that lists the repository or imports a computed name (DependencyMap.everything) reads every file directly.
    first |= graph.everything
    frontier = first - set(level)
    for f in frontier:
        level[f] = 1
    for step in range(2, depth + 1):
        found = set()
        for name in frontier:
            users = set(graph.run_by.get(name, ()))
            if is_hub(users):
                continue
            found |= users
        frontier = found - set(level)
        for f in frontier:
            level[f] = step
    # Importing a package member executes its initializer. Tests often import that member through a shared helper;
    # preserve this bounded path without opening the app/store hubs or following arbitrary production modules.
    for module, hop in list(level.items()):
        if hop > 1 or not module.endswith("/__init__.py"):
            continue
        users = graph.run_by.get(module, ())
        if is_hub(users):
            continue
        for helper in users:
            if "/tests/helpers/" in helper:
                for test in graph.run_by.get(helper, ()):
                    if is_test(test):
                        level[test] = min(level.get(test, hop + 2), hop + 2)
    for name in names:
        for test in graph.command_sweeps_for(name):
            level.setdefault(test, 1)
    return level


def narrow(picked, changed, event, added=None, root=ROOT, graph=None):
    """A copy of `picked` (selection's plan for `changed`) narrowed for `event` as NARROW says, with a `narrow` record of
    what it left for later. `tier` ranks the kept Python tests for cap_tests. Main and scheduled plans pass unchanged."""
    if event not in NARROW or picked["python"] is None or not changed:
        return picked
    mode = NARROW[event]
    names = [n for n in changed if not unread(n)]
    names += sorted({SPLIT_FROM[n] for n in names if n in SPLIT_FROM} - set(names))
    level, linked, hub_linked = {}, set(), set()
    if names:
        graph = graph or DependencyMap(root)
        level = reach_levels(names, mode["depth"], added, root, graph)
        if event == "merge_group":
            for hub, sources in QUEUE_HUB_INPUTS.items():
                if any(source in names for source in sources) and (hop := level.get(hub)) in (1, 2):
                    for test in graph.run_by.get(hub, ()):
                        if is_test(test):
                            level[test] = min(level.get(test, hop + 1), hop + 1)
        linked = additional_checks(names, root)
        for test in linked:
            level.setdefault(test, 1)
        for name in names:
            users = graph.run_by.get(name, ())
            (hub_linked if is_hub(users) else linked).update(users)
            linked.update(graph.path_readers(name))
            linked.update(t for t in graph.hub_name_users(name) if is_test(t))
            stem = Path(name).stem
            linked.update(graph.by_base.get(f"test_{stem}.py", ()))
            linked.update(graph.by_base.get(f"{stem}_test.py", ()))
    smoke_tests = smoke(root)
    full = set(picked["python"])
    # Schema and other guard checks run like changed tests; their repository-wide reads exceed the depth limit.
    upgrade = set(picked.get("guards", ())) & full
    level = {**level, **dict.fromkeys(upgrade, 0)}
    python = {p for p in full if p in level}
    left = sorted(full - python)
    # The smoke set runs when the plan drops anything: here by depth, or later by the time budget (prepare removes
    # `smoke_unless_capped` when the cap drops nothing).
    extra = sorted(set(smoke_tests) - python - full) if full and not left else []
    if full:
        python |= set(smoke_tests)
    # Changed tests and guards run first, then smoke. Concrete links outrank broad reads and downstream users.
    tier = {p: 3 + level.get(p, 0) for p in python}
    tier.update(dict.fromkeys(python & hub_linked, 3))
    tier.update(dict.fromkeys(python & linked, 2))
    tier.update(dict.fromkeys(python & set(smoke_tests), 1))
    tier.update(dict.fromkeys((p for p in python if level.get(p) == 0), 0))
    out = {**picked, "python": sorted(python)}
    record = {
        "event": event,
        "depth": mode["depth"],
        "shards": mode["shards"],
        "budget_seconds": narrow_budget(mode["shards"]),
        "smoke": bool(left),
        "smoke_unless_capped": extra,
        "left_transitive": left,
        "tier": tier,
        # How far each kept file is from the change (0 changed or guard, 1 direct, 2 one more), for dropped_reasons:
        # the tier also ranks by link kind, so it does not give the distance.
        "level": {p: level[p] for p in python if p in level},
    }
    if event == "pull_request":
        out["caddy"] = picked["caddy"] and (
            any(n.startswith(CADDY_INPUTS) for n in names)
            or PR_WORKFLOW in names
            or bool(set(level) & set(CADDY_ROOTS))
        )
    out["narrow"] = record
    return out


def cap_tests(files, tier, seconds, budget):
    """(kept, left): `files` in priority order (tier, then measured seconds, then name) while they fit `budget` one-worker
    seconds. A file that does not fit is left and a shorter one after it may still fit. A changed test file (tier 0) and
    the smoke set (tier 1, about two minutes) are always kept: a change's own tests run, and the smoke set runs whenever
    anything is left."""
    kept, left, used = [], [], 0.0
    for name in sorted(files, key=lambda f: (tier.get(f, 1), seconds.get(f, 0.0), f)):
        if tier.get(name, 1) <= 1 or used + seconds.get(name, 0.0) <= budget:
            kept.append(name)
            used += seconds.get(name, 0.0)
        else:
            left.append(name)
    return sorted(kept), left


def dropped_reasons(record, levels, seconds):
    """One entry per Python test file a light plan left out, with why: `depth` (the change reaches it only past
    record["depth"] levels) or `budget` (it was within reach, but did not fit record["budget_seconds"]). `level` is how
    far from the change a budget drop was (`levels`, narrow's record["level"]; None when unknown); `seconds` is the
    estimate the cap used, or the measured or committed time for a depth drop (None when the file has none)."""
    out = [
        {"file": name, "reason": "depth", "level": None, "seconds": seconds.get(name)}
        for name in record["left_transitive"]
    ]
    out += [
        {"file": name, "reason": "budget", "level": levels.get(name), "seconds": seconds.get(name)}
        for name in record.get("left_over_budget", ())
    ]
    for entry in out:
        took = entry["seconds"]
        entry["seconds"] = round(float(took), 1) if isinstance(took, (int, float)) and math.isfinite(took) else None
    # Nearest cut tests first: by reason, then level, then the longer file.
    return sorted(
        out, key=lambda e: (e["reason"], e["level"] if e["level"] is not None else 99, -(e["seconds"] or 0), e["file"])
    )


def dropped_line(entry, depth):
    """A job summary line for one dropped file: its name and why it did not run here."""
    took = "untimed" if entry["seconds"] is None else f"{entry['seconds']:.0f} s"
    if entry["reason"] == "depth":
        return f"- `{entry['file']}`: reached only past level {depth} ({took})"
    where = "level ?" if entry["level"] is None else f"level {entry['level']}"
    return f"- `{entry['file']}`: {where} ({took})"


def cap_light(record, counts, timings=None):
    """A light plan's time cap on the Python tests narrow() kept (`counts`: tests per file), as (kept counts, timings).
    Updates `record` (narrow's) with what the cap left. The pull request plan and `local` both cap through here, so a
    builder's local run picks what its pull request run will. The seconds are the run's measured timings over the
    committed table; the returned timings carry the cap's estimates, untimed files included, for packing."""
    timings = {**committed_timings(), **(timings or {})}
    seconds = weights(counts, timings)
    levels = record.pop("level", {})
    kept, record["left_over_budget"] = cap_tests(counts, record.pop("tier"), seconds, record["budget_seconds"])
    if record["left_over_budget"]:
        record["smoke"] = True
    else:
        kept = [f for f in kept if f not in record["smoke_unless_capped"]]
    del record["smoke_unless_capped"]
    record["selected_seconds"] = round(sum(seconds[f] for f in kept), 1)
    record["left_transitive"] = sorted(set(record["left_transitive"]) - set(kept))
    # Why each file did not run (the plan's `dropped`, and the job summary): depth or budget, its level and time.
    record["dropped"] = dropped_reasons(record, levels, {**timings, **seconds})
    return Counter({f: counts[f] for f in kept}), timings | {f: seconds[f] for f in kept}


def committed_timings(root=ROOT):
    """The default suite's committed per-file seconds (TIMINGS_FILE), or {} when it cannot be read."""
    try:
        table = json.loads((root / TIMINGS_FILE).read_text()).get("default", {})
    except (OSError, ValueError, AttributeError):
        return {}
    return table if isinstance(table, dict) else {}


def narrow_summary(record):
    """Markdown for the job summary: what a narrowed plan left for later and why."""
    event = "pull request" if record["event"] == "pull_request" else "merge queue group"
    later = (
        "its merge queue group"
        if record["event"] == "pull_request"
        else "release validation (incremental and daily full)"
    )
    lines = [
        f"### Light {event} run",
        "",
        f"Python tests within {record['depth']} level(s) of the change"
        + (", and the smoke set" if record["smoke"] else "")
        + f", capped at {record['shards']} VMs ({record['budget_seconds']:.0f} one-worker seconds; "
        f"{record.get('selected_seconds', 0):.0f} selected). Left for {later}:",
        "",
    ]
    over = record.get("left_over_budget", [])
    dropped = record["dropped"]
    lines.append(f"- {len(record['left_transitive'])} test files reached only through more levels")
    lines.append(f"- {len(over)} test files over the time budget" + (":" if over else ""))
    lines += ["  " + dropped_line(entry, record["depth"]) for entry in dropped if entry["reason"] == "budget"]
    if record["left_transitive"]:
        lines += ["", "<details><summary>Reached only through more levels</summary>", ""]
        lines += [dropped_line(entry, record["depth"]) for entry in dropped if entry["reason"] == "depth"]
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def changed_paths(event, base, head):
    """(the base to check against, the paths a change counts as changing): what scope() and prepare() both start from."""
    if event == "pull_request":
        base = merge_parent(base)
    changed = changed_files(base, head) if base else []
    if base:
        changed = sorted(set(changed) | set(script_changes(base, head, changed)))
    return base, changed


def scope(event, base, head="HEAD"):
    """The jobs the diff alone decides: the web app's, and QUEUE_JOB_PATHS'. The plan maps and collects the Python tests
    first, over a minute that these jobs need not wait for (pr-checks.yml `scope`)."""
    base, changed = changed_paths(event, base, head)
    web = web_plan(changed, event, base=base, head=head)
    outputs = {job: str(on).lower() for job, on in queue_jobs(changed).items()}
    outputs |= {"web": str(web["build"]).lower(), "web_tests": web["tests"]}
    outputs |= {"web_shards": json.dumps(web["shards"]), "web_related": json.dumps(web["related"])}
    print(json.dumps(outputs, indent=2))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
            stream.writelines(f"{name}={value}\n" for name, value in outputs.items())
    return outputs


def prepare(event, base, output, timings_path=None, head="HEAD", light=False):
    """`head` is the commit under test: the checkout for a pull request, the queue group's merge commit for a
    merge_group. A group's base is its own base sha, so it needs no merge_parent. `light` narrows the
    plan for an event in NARROW; any other event ignores it. A pull request or queue group collects only the files it
    selected (collect_files): the whole suite's collection, which held every plan back by about a minute, is the
    test collection job's (pr-checks.yml `collection`), beside the tests."""
    base, changed = changed_paths(event, base, head)
    added = changed_files(base, head, only="A") if base else None
    light = light and event in NARROW
    # One map for the selection and the narrowing; selection builds none for a change it answers without one.
    mapped = light and any(not unread(n) for n in changed)
    graph = DependencyMap(ROOT, workers=MAP_WORKERS) if mapped else None
    picked = selection(changed, event, base=base, added=added, graph=graph, head=head)
    # The formal gate reads the whole selection: a change that reaches a traced backend harness through any chain.
    formal = formal_check(changed, picked["python"])
    if light:
        picked = narrow(picked, changed, event, added=added, graph=graph)
    if picked["python"] is not None and not picked["caddy"]:
        image_checks(changed)
    if picked["python"] is None:
        counts = collect()
    elif picked["python"]:
        counts = collect_files(picked["python"])
    else:
        counts = Counter()
    if picked["python"] is not None:
        # A selected file with no default test (a changed test whose tests are all slow, which the release gate runs;
        # a test helper the map follows) has nothing to run here.
        counts = Counter({f: counts[f] for f in picked["python"] if f in counts})
        picked["python"] = sorted(counts)
    timings = {}
    if timings_path:
        source = Path(timings_path)
        paths = sorted(source.rglob("durations.json")) if source.is_dir() else ([source] if source.is_file() else [])
        # Several measured runs (the last green queue groups) average per file: one run's seconds for a file swing by 2x.
        measured = defaultdict(list)
        for path in paths:
            for name, seconds in json.loads(path.read_text()).items():
                if isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 0:
                    measured[name].append(float(seconds))
        timings = {name: sum(values) / len(values) for name, values in measured.items()}
    record = picked.pop("narrow", None)
    if record is not None:
        counts, timings = cap_light(record, counts, timings)
        picked["python"] = sorted(counts)
    fixed = sum(1 for lane in ("conformance", "rust", "contracts") if picked[lane])
    ceiling = CEILING["merge_group" if event == "merge_group" else "pull_request"]
    sized = size_groups(
        counts,
        timings,
        fixed=fixed,
        ceiling=ceiling,
        cap=QUEUE_MAX_JOB_SECONDS if event == "merge_group" else MAX_JOB_SECONDS,
    )
    split, loads, target = sized["split"], sized["loads"], sized["target"]
    if record is not None and sum(1 for group in split if group) > record["shards"]:
        split, loads = groups(counts, timings, total=record["shards"])  # a light plan's VM cap (NARROW)
    # Visible in the plan job's annotations: the cap (TICO_CI_MAX_JOBS) or one huge file holds a VM past the target.
    for line in overrun_warnings(loads, SETUP_SECONDS["python"], target, "Python"):
        print(line)
    jobs = [{"suite": f"python-{i + 1}", "files": files} for i, files in enumerate(split) if files]
    if picked["conformance"]:
        jobs.append({"suite": "conformance", "files": [CONFORMANCE]})
    if picked["rust"]:
        # Its own VM beside conformance: one after the other they took about eight minutes and held the whole run.
        # Always full history: runner-rs's updater test (follow.rs) reads main's parser from origin/main and falls back
        # to the checkout's own copy without it, so a one-commit checkout would quietly stop checking compatibility.
        jobs.append({"suite": RUST_TESTS, "files": [], "crates": picked["rust"], "history": True})
    if picked["contracts"]:
        # The release contracts, and the content sweeps the change turned on, run their slow tests (-m slow); packed by
        # measured seconds like the python VMs. A job holding a sweep names the environment it runs with (sweep_env).
        sweeps = picked.get("sweeps") or []
        files = contract_files(sweeps)
        contract_split, contract_loads = groups(Counter(dict.fromkeys(files, 1)), timings, target=target)
        for line in overrun_warnings(contract_loads, SETUP_SECONDS["python"], target, "contracts"):
            print(line)
        packed = [group for group in contract_split if group]
        named = [("contracts", files)] if len(packed) == 1 else [(f"contracts-{i}", g) for i, g in enumerate(packed, 1)]
        for suite, group in named:
            env = sweep_env(group, sweeps)
            jobs.append({"suite": suite, "files": list(group), **({"env": env} if env else {})})
    # Actions rejects an empty matrix. Keep an explicit successful selection job
    # for documented no-test changes, without invoking bare pytest.
    if not jobs:
        jobs.append({"suite": "selection", "files": []})
    for job in jobs:
        if HISTORY_TESTS.intersection(job["files"]):
            job["history"] = True
    coverage = {"lines": {}}
    if event in ("pull_request", "merge_group") and base:
        # The statements this change adds to backend/ and clients/ (diff_coverage.py): the gate counts which of them run.
        if __package__:
            from .diff_coverage import plan_coverage
        else:
            from diff_coverage import plan_coverage
        try:
            # An empty list may be a git failure (changed_files gives [] then): plan_coverage asks git itself and raises.
            coverage = plan_coverage(base, head, changed=changed or None)
        except (OSError, subprocess.CalledProcessError) as error:
            # The gate fails on a plan that could not read the diff rather than passing with nothing to count.
            coverage = {"lines": {}, "error": f"diff coverage could not read the change's diff: {error}"}
    plan = {
        **picked,
        "changed": changed,
        "coverage": coverage,
        "queue_jobs": queue_jobs(changed),
        "web": web_plan(changed, event, base=base, head=head),
        "formal": formal,
        "formal_rust": formal_rust(changed),
        "matrix": {"include": jobs},
        "estimated_seconds": loads,
        "timed_files": len(set(counts) & timings.keys()),
        # The ceiling's arithmetic for the receipt: matrix jobs against the ceiling.
        "test_jobs": len(jobs),
        "ceiling": ceiling,
        "job_target_seconds": target,
    }
    if record is not None:
        plan["narrow"] = record
    Path(output).write_text(json.dumps(plan, indent=2) + "\n")
    print(json.dumps(plan, indent=2))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
            stream.write("matrix=" + json.dumps(plan["matrix"]) + "\n")
            stream.write("caddy=" + str(plan["caddy"]).lower() + "\n")
            stream.write(f"formal={str(plan['formal']).lower()}\n")
            stream.write(f"formal_rust={str(plan['formal_rust']).lower()}\n")
    if record is not None and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            stream.write(narrow_summary(record))
    return plan


def coverage_config(suite, root=ROOT):
    """The coverage config for a measured job: tests and migrations are left out of the data, the sources come from --cov.
    `patch = subprocess` measures the Python children tests start (the CLI tests run clients/ that way); pytest-cov 7
    no longer does it itself, and it combines their data into the job's file."""
    path = root / "ci-results" / f"coverage-{suite}.ini"
    path.parent.mkdir(exist_ok=True)
    path.write_text("[run]\npatch = subprocess\nomit =\n    */tests/*\n    */migrations/*\n")
    return path


def pytest_command(workers, report):
    return [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-n",
        workers,
        *PYTEST_FLAGS,
        "-o",
        "junit_family=xunit1",
        f"--junitxml={report}",
    ]


def check_base_failures(root, suite, retry_report, remaining):
    """Record failures reproduced on the base and return the head SHA if they explain the failed retry."""
    base = os.environ.get("BASE_SHA", "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        return None
    messages = junit_failure_messages(retry_report)
    # A test that vanished or was skipped on retry cannot be cleared by the base.
    if not messages or messages.keys() != remaining or any("" in lines for lines in messages.values()):
        return None
    base_report = retry_report.with_name(f"{suite}-base.xml").resolve()
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        if base == commit:
            return None
        try:
            subprocess.check_output(["git", "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], cwd=root)
        except subprocess.CalledProcessError:
            # A one-commit checkout (no "history" in the plan) holds only the merge commit: fetch the base alone.
            subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", base], cwd=root, check=True)
        for path in dict.fromkeys(test.split("::", 1)[0] for test in messages):
            subprocess.run(["git", "cat-file", "-e", f"{base}:{path}"], cwd=root, check=True)
        with TemporaryDirectory(prefix="tico-pr-base-") as temp:
            worktree = Path(temp) / "base"
            try:
                subprocess.run(["git", "worktree", "add", "--detach", str(worktree), base], cwd=root, check=True)
                command = [*pytest_command("0", base_report), *messages]
                status = subprocess.run(command, cwd=worktree, check=False, timeout=300).returncode
            finally:
                subprocess.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=root, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if status != 1 or junit_failure_messages(base_report) != messages:
        return None
    tests = list(messages)
    warnings = [
        f"{test} fails the same way on {base[:10]}; this change did not break it. "
        "Release validation and main-red track the fix."
        for test in tests
    ]
    for warning in warnings:
        print(f"::warning title=Already failing underneath this change::{warning}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as stream:
            stream.write("\n".join(warnings) + "\n")
    record = {"suite": suite, "tests": tests, "base": base, "commit": commit}
    base_report.with_name(f"base-broken-{suite}.json").write_text(json.dumps(record) + "\n")
    return commit


def run(plan_path, suite, root=None, retry=False):
    """Runs one suite of a plan from `root`'s checkout: the merge queue's VMs, and the release gate's incremental ones.
    `root` defaults to ROOT as it is when the suite runs (a default argument would freeze the import-time value).
    `retry` (PR checks and the merge queue only, never release validation): Python legs retry up to five failures once
    and record each that then passed as flaky (flaky-<suite>.json, which the queue-flaky artifact carries
    to scripts/flake_detect.py and the Release Owner). A flaky test is fixed at its root cause the same day or deleted;
    nothing quarantines it."""
    root = ROOT if root is None else Path(root)
    plan = json.loads(Path(plan_path).read_text())
    # A merge queue plan lists its VMs as matrix.include (suite); an incremental release plan lists them as jobs (name).
    entries = plan["matrix"]["include"] if "matrix" in plan else plan["jobs"]
    job = next(j for j in entries if j.get("suite", j.get("name")) == suite)
    files = job["files"]
    if __package__:
        from .diff_coverage import extract
    else:
        from diff_coverage import extract
    if suite == "selection":
        if plan["python"] != [] or plan["caddy"] or plan["conformance"] or plan["contracts"]:
            raise RuntimeError("Selection-only job requires an explicitly unaffected plan")
        print("Documentation-only change: no affected tests")
        return 0
    if suite == RUST_TESTS:
        if not job.get("crates"):
            raise RuntimeError("The Rust tests job requires at least one crate")
        return cargo_tests(job["crates"])
    results = root / "ci-results"
    results.mkdir(exist_ok=True)
    report = results / f"{suite}.xml"
    retry_report = results / f"{suite}-retry.xml"
    flaky_report = results / f"flaky-{suite}.json"
    slow = suite == "conformance" or suite.split("-")[0] == "contracts"
    measured = bool(plan.get("coverage", {}).get("lines"))
    data = results / f"coverage-{suite}.data"
    env = None
    if not files or any(not (root / f).is_file() for f in files):
        raise RuntimeError("Python check requires an explicit nonempty existing file list")
    command = pytest_command(os.environ.get("TICO_PYTEST_WORKERS", str(WORKERS)), report.relative_to(root))
    if slow:
        command += ["-m", "slow"]
        # A content sweep runs as the release gate runs it (CONTENT_SWEEPS): the job names its environment, or, in an
        # incremental release plan, the plan's `sweeps` do.
        extra = job.get("env") or sweep_env(files, plan.get("sweeps") or ())
        if extra:
            env = {**os.environ, **extra}
            print("Environment: " + " ".join(f"{k}={v}" for k, v in sorted(extra.items())), flush=True)
    if measured:
        # One data file per job, recording only the plan's statement files; extract() keeps the lines that ran.
        command += [
            "--cov=backend",
            "--cov=clients",
            f"--cov-config={coverage_config(suite, root)}",
            "--cov-report=",
        ]
        # On top of any environment the job already set (a content sweep's, above).
        env = {**(env or os.environ), "COVERAGE_FILE": str(data), "COVERAGE_CORE": "sysmon"}
    command += files
    print("Test files: " + " ".join(files), flush=True)  # flake_detect.test_files: what a rerun ran again
    # An incremental release plan (release_increment.build_jobs) still gives its conformance VM the crates.
    rust = cargo_tests(job.get("crates", [])) if suite == "conformance" else 0
    if retry:
        for path in (
            report,
            retry_report,
            flaky_report,
            results / f"{suite}-base.xml",
            results / f"base-broken-{suite}.json",
        ):
            path.unlink(missing_ok=True)
    status = subprocess.run(command, cwd=root, env=env, check=False).returncode
    if measured:
        extract(plan, data, results / f"coverage-{suite}.json")
        data.unlink(missing_ok=True)
    if status == 0:
        cases = list(ET.parse(report).iter("testcase"))
        # A test that ran: no skipped element, or an xfail (an expected failure ran), which JUnit writes as one.
        ran = [t for t in cases if t.find("skipped") is None or t.find("skipped").get("type") == "pytest.xfail"]
        if not ran:
            raise RuntimeError("A Python job must pass at least one test, not skip every test")
    if not retry or slow or rust or status != 1:
        return status or rust
    failed = list(
        dict.fromkeys(
            flake_detect.nodeid_of(case.get("classname", ""), case.get("name", "")) for case in junit_failures(report)
        )
    )
    # Collection errors can have JUnit cases without a test node id.
    if any("::" not in test for test in failed):
        return status
    if not 0 < len(failed) <= flake_detect.MAX_FAILURES_PER_JOB:
        return status
    commit = None
    again = [*pytest_command("0", retry_report.relative_to(root)), *failed]
    retry_status = subprocess.run(again, cwd=root, env=None, check=False).returncode
    if retry_status not in (0, 1):
        return retry_status
    try:
        passed = flake_detect.passed_tests(retry_report.read_bytes())
    except (ET.ParseError, OSError):
        return retry_status or status
    if retry_status:
        commit = check_base_failures(root, suite, retry_report, set(failed) - passed)
        if commit is None:
            return retry_status
        failed = [test for test in failed if test in passed]
        if not failed:
            return 0
    elif not passed.issuperset(failed):
        return status
    commit = commit or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    flaky_report.write_text(json.dumps({"suite": suite, "tests": failed, "commit": commit}) + "\n")
    for test in failed:
        print(f"Flaky (failed, then passed on retry): {test}", flush=True)
    return 0


def cargo_tests(crates):
    """Run every selected crate's tests; a red crate stops neither the next crate nor the conformance tests."""
    if crates and not shutil.which("cargo"):
        raise RuntimeError("Rust tests were selected but cargo is not installed")
    failed = []
    for crate in crates:
        if crate not in RUST_INPUTS:
            raise RuntimeError(f"Unknown Rust crate selected: {crate}")
        # runner-rs/target is the directory both Rust jobs cache; relay-rs builds in a nested target there.
        target = ROOT / "runner-rs" / "target" / ("" if crate == "runner-rs" else crate)
        print(f"cargo test --locked: {crate}", flush=True)
        if subprocess.run(
            ["cargo", "test", "--locked"],
            cwd=ROOT / crate,
            env={**os.environ, "CARGO_TARGET_DIR": str(target)},
            check=False,
        ).returncode:
            failed.append(crate)
    if failed:
        print(f"cargo test failed: {', '.join(failed)}", flush=True)
    return 1 if failed else 0


def durations(paths):
    measured = Counter()
    for path in paths:
        for test in ET.parse(path).iter("testcase"):
            name = test.get("file", "")
            seconds = float(test.get("time", "0"))
            if name and math.isfinite(seconds) and seconds >= 0:
                measured[name] += seconds
    return dict(measured)


def receipt(jobs):
    from datetime import datetime

    rows = ["| Job | Result | Seconds |", "| --- | --- | ---: |"]
    for job in jobs:
        start, end = job.get("started_at"), job.get("completed_at")
        seconds = (
            (
                datetime.fromisoformat(end.replace("Z", "+00:00"))
                - datetime.fromisoformat(start.replace("Z", "+00:00"))
            ).total_seconds()
            if start and end
            else None
        )
        name = str(job["name"]).replace("|", r"\|").replace("\n", " ")
        rows.append(
            f"| [{name}]({job['html_url']}) | {job.get('conclusion') or job['status']} | "
            + (f"{seconds:.1f}" if seconds is not None else "running")
            + " |"
        )
    return "\n".join(rows) + "\n"


RECEIPT_INCOMPLETE = "The GitHub API returned an error for part of this receipt, so it may be incomplete."
JOB_FIELDS = ("name", "html_url", "status")


def receipt_jobs(text):
    """The jobs on the pages of `gh api --paginate --slurp` output that are jobs pages, and whether any page was not.

    An error object (GitHub's body for a 502), a page without a list of well-formed jobs, a top level that is not a
    list, and empty or invalid JSON are pages that were not read. The receipt is cosmetic: it never fails the gate.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return [], True
    pages = data if isinstance(data, list) else [data]
    jobs, incomplete = [], False
    for page in pages:
        page_jobs = page.get("jobs") if isinstance(page, dict) else None
        if isinstance(page_jobs, list) and all(
            isinstance(j, dict) and all(f in j for f in JOB_FIELDS) for j in page_jobs
        ):
            jobs += page_jobs
        else:
            incomplete = True
    return jobs, incomplete


def superseded_runs(runs, head_ref, run_number):
    """Ids of the older merge queue runs of the same pull request as `head_ref` (refs/heads/gh-readonly-queue/<base>/
    pr-<number>-<sha>). A rebuilt queue entry has a new head, so its older group is superseded. Pull request runs, other
    queue groups and runs numbered `run_number` or later (this run and any newer one) are never returned."""
    found = re.search(r"/pr-(\d+)-", head_ref or "")
    if not found:
        return []
    number = found.group(1)
    ids = []
    for run in runs:
        branch = re.search(r"/pr-(\d+)-", run.get("head_branch") or "")
        if (
            run.get("event") == "merge_group"
            and run.get("run_number", 0) < run_number
            and branch
            and branch.group(1) == number
        ):
            ids.append(run["id"])
    return ids


def queue_ref_dropped(repo, branch, run=subprocess.run):
    """Whether the merge queue has dropped the group on `branch` (gh-readonly-queue/...): GitHub deletes a group's ref
    when it rebuilds or removes the group. Only a 404 counts; any other answer (the ref exists, an API error) keeps the
    run, which then finishes alone at worst."""
    if not branch.startswith("gh-readonly-queue/"):
        return False
    result = run(["gh", "api", f"repos/{repo}/git/ref/heads/{branch}", "--silent"], capture_output=True, text=True)
    return result.returncode != 0 and "HTTP 404" in (result.stderr or "")


def junit_ran(path):
    """Whether a pytest JUnit report holds a test that ran (passed or failed), not only skipped ones."""
    path = Path(path)
    return path.is_file() and any(case.find("skipped") is None for case in ET.parse(path).iter("testcase"))


def junit_failures(path):
    try:
        cases = ET.parse(path).iter("testcase")
    except (ET.ParseError, OSError):
        return
    yield from (case for case in cases if case.find("failure") is not None or case.find("error") is not None)


def junit_failure_messages(path):
    messages = defaultdict(set)
    for case in junit_failures(path):
        test = flake_detect.nodeid_of(case.get("classname", ""), case.get("name", ""))
        for outcome in case:
            if outcome.tag in ("failure", "error"):
                lines = outcome.get("message", "").splitlines()
                first = lines[0] if lines else ""
                messages[test].add(" ".join(re.sub(r"\b0x[0-9a-fA-F]+\b", "", first).split()))
    return messages


def junit_failed(paths, limit=3):
    """The first failing tests in pytest JUnit reports, as "file.py::test", for the error a fail-fast cancel prints."""
    names = []
    for path in paths:
        for case in junit_failures(path):
            module = case.get("classname", "").rsplit(".", 1)[-1]
            names.append(f"{module}.py::{case.get('name', '')}" if module else case.get("name", ""))
    return names[:limit] + ([f"and {len(names) - limit} more"] if len(names) > limit else [])


def pytest_leg(interpreter, jobs, suite, args):
    """pytest, then, where it passed, a check of its JUnit report in the same command (on the VM too): as in CI's
    run(), a leg whose every test skipped is no pass. pytest's 5 (no test collected) passes through: every selected
    file holds only slow tests, which the release gate runs and CI drops. The report path is relative and ignored
    (/ci-results/), so a RunsOn VM can write it."""
    report = f"ci-results/local-{suite}.xml"
    test = [interpreter, "-m", "pytest", "-q", "-n", str(jobs), *PYTEST_FLAGS, f"--junitxml={report}", *args]
    check = [interpreter, "scripts/pr_checks.py", "junit-ran", report]
    return ["bash", "-c", f'{shlex.join(test)}; code=$?; [ "$code" = 0 ] && exec {shlex.join(check)}; exit "$code"']


def collected(files, root=ROOT, execute=subprocess.run):
    """Default (not slow) tests per file among `files`, as the plan's collect() counts them, or None when collection
    fails. A file with none drops out, as it does from the pull request plan. Like the run, collection drops an inherited
    PYTEST_ADDOPTS: a -k or -m in it would leave a selected file uncounted, and so never run."""
    result = execute(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", *files],
        cwd=root,
        env={k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return None
    return Counter(
        line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line and not line.startswith(" ")
    )


LOCAL_BASE = "origin/main"
LOCAL_JOBS = 2  # a builder's computer runs other bots' turns too
HEAVY = Path(__file__).resolve().parent / "heavy.sh"


def local(base=LOCAL_BASE, jobs=LOCAL_JOBS, ready=False, root=ROOT, execute=subprocess.run, full=False):
    """Run, on this computer, the tests a pull request's checks would select for this branch, before marking it ready.

    The selection is the light pull request plan's (`plan --light`: narrow() and cap_light()), so a pass here means the
    pull request run's tests passed at this head. `full` runs the whole pull_request selection instead (what the merge
    queue and release validation reach), which can be hundreds of files.

    A draft pull request runs no CI, so a builder pushes freely, runs this once at the head it wants reviewed and marks
    the pull request ready (`--ready` does that after a pass). The selection is the plan's: the branch's own change
    against `base`, as a pull_request event. The Python files and the contract tests run through scripts/heavy.sh (the computer's shared slots, or a RunsOn VM with TICO_HEAVY_REMOTE=1). What only CI runs (the
    Rust tests and conformance jobs) is named, not run. The last line is a receipt naming the full head
    sha and the result, which the review gate accepts on the ticket (backend/test_receipts.py).

    Exit codes: 0 passed, 1 failed (or the pull request could not be marked ready), 2 nothing to check here.
    """
    root = Path(root)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    def stop(message, code=2):
        print(f"pr_checks local: {message}", file=sys.stderr)
        return code

    def unchanged():
        """The checkout is the commit and nothing else: no edit, and no untracked file a test could pick up."""
        return not git("status", "--porcelain", "--untracked-files=all")

    if not unchanged():
        return stop(
            "commit or set aside your changes and new files first: a receipt names a commit, not a working tree"
        )
    head = git("rev-parse", "HEAD").lower()
    try:
        git("rev-parse", "--verify", "--quiet", base + "^{commit}")
    except subprocess.CalledProcessError:
        return stop(f"no base {base}: fetch it (git fetch origin main) or pass --base")

    def pull_request():
        """This branch's pull request, or a reason it cannot be marked ready at this head."""
        view = execute(
            ["gh", "pr", "view", "--json", "number,headRefOid,isDraft,url"], cwd=root, capture_output=True, text=True
        )
        if view.returncode:
            return None, "no pull request for this branch: open it as a draft (gh pr create --draft) and push"
        found = json.loads(view.stdout)
        if str(found["headRefOid"]).lower() != head:
            return (
                None,
                f"the pull request's head is {found['headRefOid']}, not {head}: push first, then run this again",
            )
        return found, None

    if ready:
        _, problem = pull_request()  # fail before minutes of tests, not after
        if problem:
            return stop(problem, 1)
    changed = changed_files(base, "HEAD", root)
    if not changed:
        return stop(f"this branch changes nothing against {base}")
    changed = sorted(set(changed) | set(script_changes(base, "HEAD", changed, root)))
    added = changed_files(base, "HEAD", root, "A")
    graph = DependencyMap(root) if not full and any(not unread(n) for n in changed) else None
    picked = selection(changed, "pull_request", root=root, base=base, added=added, graph=graph)
    if not full:
        picked = narrow(picked, changed, "pull_request", added=added, root=root, graph=graph)
    record = picked.pop("narrow", None)
    python = [f for f in picked["python"] or () if (root / f).is_file()]
    if record is not None and python:
        counts = collected(python, root)
        if counts is not None:  # a collection that failed caps nothing: when unsure, run more
            python = sorted(cap_light(record, counts)[0])
    # On a RunsOn VM (scripts/heavy.sh with TICO_HEAVY_REMOTE=1) the venv is python3 on its PATH, not this path.
    remote = os.environ.get("TICO_HEAVY_REMOTE") == "1"
    interpreter = "python3" if remote else sys.executable

    legs, leg_env = [], {}
    if python:
        legs.append(
            (f"{len(python)} test file{'s' * (len(python) != 1)}", pytest_leg(interpreter, jobs, "python", python))
        )
    if picked["contracts"]:
        sweeps = picked.get("sweeps") or []
        files = contract_files(sweeps)
        legs.append(("the contract tests", pytest_leg(interpreter, jobs, "contracts", ["-m", "slow", *files])))
        leg_env["the contract tests"] = sweep_env(files, sweeps)
    ci_only = [name for name, on in (("conformance", picked["conformance"]), (RUST_TESTS, picked["rust"])) if on]
    scope = "the whole pull request selection" if full else "the light pull request plan"
    print(f"Selected for {head[:12]} against {base} ({scope}): {picked.get('reason', '')}", flush=True)
    # CI sets no PYTEST_ADDOPTS; one inherited here (a -k, a -m) could deselect the selection.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    failed = None
    for name, command in legs:
        extra = leg_env.get(name) or {}
        print("$ " + "".join(f"{k}={v} " for k, v in sorted(extra.items())) + shlex.join(command), flush=True)
        code = execute(["bash", str(HEAVY), *command], cwd=root, env={**env, **extra}).returncode
        if code in (75, 76):
            # scripts/remote.py (TICO_HEAVY_REMOTE=1) never ran it or lost its result: no result, so no receipt.
            return stop(f"{name} gave no result (exit {code}): a remote run needs this head pushed; run this again")
        if code:  # as in CI's run, 5 (pytest ran no test) is red too
            failed = name
            break
    if not unchanged() or git("rev-parse", "HEAD").lower() != head:
        return stop(f"the checkout changed during the run, so it did not test {head} alone: run this again")
    ran = ", ".join(name for name, _ in legs) or "no tests selected for this change"
    rest = f"; left to CI: {', '.join(ci_only)}" if ci_only else ""
    if failed:
        print(f"Local PR checks failed at head {head}: {failed} failed (scripts/pr_checks.py local)")
        return 1
    print(f"Local PR checks passed at head {head}: {ran}{rest} (scripts/pr_checks.py local)")
    if not ready:
        return 0
    # Read it again: a push during the run moves the head this receipt does not cover.
    pr, problem = pull_request()
    if problem:
        return stop(problem, 1)
    if pr["isDraft"]:
        if execute(["gh", "pr", "ready", str(pr["number"])], cwd=root).returncode:
            return stop(f"could not mark {pr['url']} ready; run gh pr ready {pr['number']}", 1)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan", allow_abbrev=False)
    plan.add_argument("--event", required=True)
    plan.add_argument("--base", default="")
    plan.add_argument("--head", default="HEAD")
    plan.add_argument("--output", default="ci-plan.json")
    plan.add_argument("--timings")
    plan.add_argument(
        "--light", action="store_true", help="narrow the plan for an event in NARROW (a pull request); others ignore it"
    )
    lanes = sub.add_parser("scope", allow_abbrev=False, help="the jobs the diff alone decides, as step outputs")
    lanes.add_argument("--event", required=True)
    lanes.add_argument("--base", default="")
    lanes.add_argument("--head", default="HEAD")
    execute = sub.add_parser("run", allow_abbrev=False)
    execute.add_argument("suite")
    execute.add_argument("--plan", default="ci-plan.json")
    execute.add_argument("--root", default=str(ROOT), help="the checkout the suite runs in")
    execute.add_argument(
        "--retry",
        action="store_true",
        help="retry up to five failed tests once and record each that then passed as flaky (PR checks and the queue)",
    )
    mine = sub.add_parser(
        "local", help="run the tests a pull request's checks would select, here, and print a receipt for its head"
    )
    mine.add_argument("--base", default=LOCAL_BASE)
    mine.add_argument("--jobs", type=int, default=LOCAL_JOBS, help="pytest workers")
    mine.add_argument("--ready", action="store_true", help="after a pass, mark this branch's draft pull request ready")
    mine.add_argument(
        "--full", action="store_true", help="run the whole pull_request selection, not the light plan's narrowed one"
    )
    ran = sub.add_parser(
        "junit-ran", allow_abbrev=False, help="exit 1 unless a pytest JUnit report holds a test that was not skipped"
    )
    ran.add_argument("report")
    failed = sub.add_parser("failed", allow_abbrev=False, help="print the first failing tests reported in a folder")
    failed.add_argument("folder")
    sub.add_parser("durations", allow_abbrev=False)
    sub.add_parser("flaky", allow_abbrev=False, help="combine the legs' successful retries into flaky.json")
    sub.add_parser("receipt", allow_abbrev=False)
    sub.add_parser("smoke-check", allow_abbrev=False)
    sub.add_parser(
        "collection",
        allow_abbrev=False,
        help="collect the whole default suite and check the release shard list covers it",
    )
    cancel = sub.add_parser("cancel-superseded", allow_abbrev=False)
    cancel.add_argument("--head-ref", required=True)
    cancel.add_argument("--run-number", type=int, required=True)
    cancel.add_argument("pages", nargs="+", help="gh api --paginate --slurp output files of the runs to consider")
    args = parser.parse_args()
    heavy = args.action in ("plan", "collection")
    if heavy and not os.environ.get("GITHUB_ACTIONS") and not os.environ.get("TICO_PLAN_LOCAL"):
        # plan collects the tests it selects with pytest, and collection every test: load a shared computer should
        # not take, and on a Mac without the CI packages they fail.
        # To see what a change selects, call selection() with the changed files; it reads files and runs nothing.
        print(
            f"pr_checks.py {args.action} runs in CI only (it collects tests). For a local answer use selection():\n"
            "  python3 -c 'import sys; sys.path.insert(0, \"scripts\"); import pr_checks; "
            "print(pr_checks.selection([\"path/changed.py\"]))'\n"
            "Set TICO_PLAN_LOCAL=1 to run it here anyway.",
            file=sys.stderr,
        )
        return 2
    if args.action == "scope":
        scope(args.event, args.base, args.head)
        return 0
    if args.action == "plan":
        prepare(args.event, args.base, args.output, args.timings, args.head, light=args.light)
    elif args.action == "collection":
        counts = collect()
        print(f"Collected {sum(counts.values())} default tests in {len(counts)} files")
    elif args.action == "run":
        return run(args.plan, args.suite, Path(args.root), retry=args.retry)
    elif args.action == "junit-ran":
        if not junit_ran(args.report):
            print(f"{args.report}: every test skipped or none ran", file=sys.stderr)
            return 1
    elif args.action == "failed":
        folder = Path(args.folder)
        reports = sorted(path for path in folder.glob("*.xml") if not path.stem.endswith("-base"))
        failed = junit_failed(path for path in reports if path.stem.endswith("-retry")) or junit_failed(reports)
        print(", ".join(failed))
    elif args.action == "local":
        return local(base=args.base, jobs=args.jobs, ready=args.ready, full=args.full)
    elif args.action == "durations":
        results = Path("ci-results")
        measured = durations(
            path for path in results.glob("python-*.xml") if not path.stem.endswith(("-retry", "-base"))
        )
        if not measured:
            raise RuntimeError("No Python timings were collected")
        Path("durations.json").write_text(json.dumps(measured, indent=2))
    elif args.action == "flaky":
        records = [json.loads(path.read_text()) for path in sorted(Path("ci-results").glob("flaky-*.json"))]
        output = Path("flaky.json")
        if records:
            output.write_text(json.dumps(records, indent=2) + "\n")
        else:
            output.unlink(missing_ok=True)
    elif args.action == "cancel-superseded":
        # Never this run: it is numbered below its own run number and its id is excluded here as well.
        runs = [
            run
            for path in args.pages
            for page in json.loads(Path(path).read_text())
            for run in page.get("workflow_runs", [])
        ]
        own = os.environ.get("GITHUB_RUN_ID", "")
        repo = os.environ["GITHUB_REPOSITORY"]
        branches = {run["id"]: run.get("head_branch") or "" for run in runs}
        for run_id in superseded_runs(runs, args.head_ref, args.run_number):
            if str(run_id) == own:
                continue
            # A cancelled group that is still the queue's live entry fails `checks` and ejects its pull request, so
            # only a group GitHub has already dropped (its gh-readonly-queue ref deleted) is cancelled.
            if not queue_ref_dropped(repo, branches[run_id]):
                print(f"Keeping merge queue run {run_id}: its group {branches[run_id]} is still live or unknown")
                continue
            print(f"Cancelling superseded merge queue run {run_id}")
            subprocess.run(["gh", "run", "cancel", str(run_id), "--repo", repo], check=False)
    elif args.action == "smoke-check":
        problems = smoke_check()
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    else:
        # gh --paginate --slurp emits one jobs response per page.
        jobs, incomplete = receipt_jobs(sys.stdin.buffer.read())
        print(receipt(jobs))
        if incomplete:
            print(RECEIPT_INCOMPLETE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
