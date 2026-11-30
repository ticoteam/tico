"""The domains split out of cloud_machines.py: every moved name still reads as `cloud_machines.<name>` and is the moved
module's own object, each domain module loads without cloud_machines (so cloud_machines can import it at its top), and
the moved code reaches cloud_machines' names, its imports included, at call time, so a test that patches
`cloud_machines.<name>` (now, decide, TRANSPORT, compute_pool) patches the moved callers too. Moved code logs as
`backend.cloud_machines`."""

import builtins
import contextlib
import re
import subprocess
import symtable
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import cloud_machines as CM
from backend import cloud_machines_manager, cloud_machines_views

ROOT = Path(__file__).resolve().parents[2]

MOVED = {
    cloud_machines_manager: ("Manager",),
    cloud_machines_views: (
        "ASLEEP",
        "WAKE_SPENT",
        "problem_words",
        "OUT_OF_CREDIT_WAIT",
        "credit_refused",
        "any_credit_stop",
        "out_of_credit",
        "waiting",
        "_wake_spent",
        "COMING_ON_ITS_WAY",
        "COMING_HELD",
        "coming_status",
        "coming_key",
        "coming",
        "coming_rows",
        "homes",
        "view",
        "shown_note",
        "machine_view",
        "shown",
        "change",
        "size_fields",
        "shared_view",
        "change_shared",
        "manage",
        "removable",
        "present",
        "deleted",
        "remove",
        "_remove",
        "machine_name",
        "disk_words",
        "health",
    ),
}
# What the moved modules may read as bare globals: their accessor, its row narrowing and typing. Everything else goes through `CM.`.
BARE = {"_CM", "_got", "Any", "cast"}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_cloud_machines(module, name):
    assert getattr(CM, name) is getattr(module, name)
    if callable(getattr(module, name)):
        assert getattr(module, name).__module__ == module.__name__


def test_each_domain_lists_what_cloud_machines_re_exports():
    for module, names in MOVED.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


@pytest.mark.parametrize("module", sorted(m.__name__ for m in MOVED))
def test_a_domain_module_loads_without_cloud_machines(module):
    probe = f"import sys, {module}; print('backend.cloud_machines' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


def _bare_globals(source, name):
    """Each (scope, name) a function or method of the module reads as a global."""

    def walk(table):
        for child in table.get_children():
            # A class body's own reads count too: a method default (`clock=now`) is read there, once, at class creation.
            if child.get_type() in ("function", "class"):
                for symbol in child.get_symbols():
                    if symbol.is_global() and symbol.is_referenced():
                        yield child.get_name(), symbol.get_name()
            yield from walk(child)

    return set(walk(symtable.symtable(source, name, "exec")))


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_moved_code_reads_no_cloud_machines_name_bare(module):
    # A bare `now()` or `H` in moved code would be the module's own binding (or a NameError): a patch of
    # `cloud_machines.now` would no longer reach it.
    read = _bare_globals(Path(module.__file__).read_text(), module.__file__)
    assert sorted((scope, name) for scope, name in read if name not in BARE and not hasattr(builtins, name)) == []


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_every_cloud_machines_name_a_moved_module_reads_is_on_cloud_machines(module):
    # The moved code reaches cloud_machines' names at call time (`CM.H`, `CM.json`): an import cloud_machines no longer
    # uses itself must stay, or the moved code fails only when it runs.
    read = set(re.findall(r"\bCM\.(\w+)", Path(module.__file__).read_text()))
    assert read
    assert sorted(name for name in read if not hasattr(CM, name)) == []


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_moved_code_logs_as_cloud_machines(module):
    assert not hasattr(module, "log")


def test_a_moved_manager_failure_is_logged_as_cloud_machines(caplog):
    # The record itself, not `CM.log`'s name: a manager that built its own logger would log as cloud_machines_manager.
    class Store:
        def transaction(self):
            raise RuntimeError("the database is gone")

    manager = CM.Manager(Store(), SimpleNamespace(demo=False, rehearsal=False), None)
    with caplog.at_level("ERROR"):
        manager.failed("builder", RuntimeError("a look failed"))
    assert [(record.name, record.getMessage()) for record in caplog.records] == [
        ("backend.cloud_machines", "Naming a cloud machine's failure failed for builder")
    ]


def test_a_patch_of_cloud_machines_problems_reaches_the_moved_problem_words(monkeypatch):
    # PROBLEMS stays in cloud_machines.py (it names OFFLINE_RESTARTING at load); the views read it there.
    assert CM.problem_words("stuck") == CM.PROBLEMS["stuck"]
    monkeypatch.setattr(CM, "PROBLEMS", {"stuck": "patched"})
    assert CM.problem_words("stuck") == "patched"


def test_a_patch_of_an_import_on_cloud_machines_reaches_the_moved_manager(monkeypatch):
    # burst_state reads compute_pool through cloud_machines, as it did when it was cloud_machines' own.
    current = {"start_asked_at": None, "create_asked_at": None, "drain_started_at": None}
    running = {"state": "running", "pending": None}
    monkeypatch.setattr(CM, "compute_pool", SimpleNamespace(autoscale=lambda c: False))
    assert CM.Manager.burst_state(None, current, running, 50, {}) == {"drain_started_at": 50}
    monkeypatch.setattr(CM, "compute_pool", SimpleNamespace(autoscale=lambda c: True))
    assert CM.Manager.burst_state(None, current, running, 50, {}) == {}
    stopping = {"state": "running", "pending": "stop"}
    assert CM.Manager.burst_state(None, current, stopping, 50, {}) == {"state": "stopping"}


def test_a_patch_of_cloud_machines_now_reaches_the_moved_health(monkeypatch):
    # health asks for deletions older than DELETION_WARN by cloud_machines' clock; off a cloud company with none, it
    # says nothing.
    asked = []

    def execute(sql, args=()):
        asked.append(args)
        return SimpleNamespace(fetchall=lambda: [])

    monkeypatch.setattr(CM, "now", lambda: 1_000_000.0)
    monkeypatch.setattr(CM, "offered", lambda c, settings=None: None)
    assert CM.health(SimpleNamespace(execute=execute), skip=frozenset({"r-2", "r-1"})) is None
    assert asked == [(1_000_000.0 - CM.DELETION_WARN, '["r-1", "r-2"]')]


@pytest.mark.parametrize(
    ("unplaced", "drain", "calls"),
    [
        (True, None, ["unplaced", "bind", "row"]),  # unplaced: bound at once, the row not read first
        (False, {"move_drain": 1}, ["unplaced", "row", "bind", "row"]),  # a drain for a move is bound again
        (False, None, ["unplaced", "row", "row"]),
    ],
)
def test_a_bot_row_is_read_for_its_move_drain_only_when_unplaced_says_no(monkeypatch, unplaced, drain, calls):
    # step's look at a bot's own row: unplaced() reads the machine itself, so the row is read again only as the
    # fallback, as before the split. The last read ends the look (no row).
    seen = []
    reads = iter([None] if unplaced else [drain, None])
    monkeypatch.setattr(CM, "burst_key", lambda key: False)
    monkeypatch.setattr(CM, "unplaced", lambda c, key: seen.append("unplaced") or unplaced)
    monkeypatch.setattr(CM, "bind", lambda c, execution, key: seen.append("bind"))
    monkeypatch.setattr(CM, "row", lambda c, key: seen.append("row") or next(reads))

    class Store:
        def read(self):
            return contextlib.nullcontext(None)

        transaction = read

    manager = CM.Manager(Store(), SimpleNamespace(demo=False, rehearsal=False), None)
    assert manager.step(None, "builder", 100.0) is None
    assert seen == calls


def test_health_names_a_deletion_left_over_24_hours(monkeypatch):
    # A views-only change selects this file, not test_cloud_machines.py: the overdue-deletion summary runs here too.
    old = [
        {"machine_id": "m-1", "bot": CM.SHARED, "slug": None, "total": 2},
        {"machine_id": "m-2", "bot": "b-1", "slug": "ada", "total": 2},
    ]

    class Rows(list):
        def fetchall(self):
            return list(self)

    def execute(sql, args=()):
        return Rows(old if "cloud_machine_deletions" in sql else [])

    monkeypatch.setattr(CM, "offered", lambda c, settings=None: None)
    monkeypatch.setattr(CM, "homes", lambda c: {})
    monkeypatch.setattr(CM, "rows", lambda c: {})
    assert CM.health(SimpleNamespace(execute=execute)) == {
        "status": "warn",
        "summary": "2 cloud machine deletions waiting over 24 hours: shared (_shared): m-1; ada: m-2. "
        "Old disks may still cost money.",
    }


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_a_row_read_where_it_may_be_missing_fails_as_before_the_split(module):
    # `_got` types a row `CM.row` may not find; a missing one raises the TypeError subscripting None raised in main.
    missing = None
    with pytest.raises(TypeError) as before:
        missing["enroll_fails"]
    with pytest.raises(TypeError) as now:
        module._got(None)["enroll_fails"]
    assert str(now.value) == str(before.value)
    found = {"enroll_fails": 0}
    assert module._got(found) is found
