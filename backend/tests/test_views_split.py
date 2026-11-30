"""views.py's split (M-8a): a bot's computer and what holds its work (views_machines), a chat's live run
(views_conversations) and Needs you (views_needs) live in sibling modules, and nothing a caller or a test sees has
changed. Each moved name is the same object on `views`; the new modules read every views name through `V.<name>` at
call time, typed as the views module itself (no `-> Any` accessor), so a patch of `views.<name>` still reaches the
moved code (one behaviour test per module); none of them imports views at load, so each loads on its own, before or
after views, and reloading views keeps every name the same object."""

import ast
import builtins
import io
import json
import re
import subprocess
import symtable
import sys
import tokenize
from pathlib import Path

import pytest

from backend import views, views_conversations, views_machines, views_needs

ROOT = Path(__file__).resolve().parents[2]
MODULES = (views_machines, views_conversations, views_needs)


def source(module):
    return Path(module.__file__).read_text()


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_every_moved_name_is_the_same_object_on_views(module):
    assert module.__all__, module.__name__
    assert len(module.__all__) == len(set(module.__all__))
    for name in module.__all__:
        assert getattr(views, name) is getattr(module, name), name


def test_no_name_is_defined_in_two_places():
    # A moved name views still defined itself would shadow the re-export (or the other way round) depending on order.
    moved = [name for module in MODULES for name in module.__all__]
    assert len(moved) == len(set(moved))
    defined = set()
    for node in ast.parse(source(views)).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            defined |= {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}
    assert not defined & set(moved)


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_every_views_name_a_moved_module_reads_exists_on_views(module):
    for name in set(re.findall(r"\bV\.(\w+)", source(module))):
        assert hasattr(views, name), f"{module.__name__} reads views.{name}, which views does not have"


def _imported(tree):
    return {
        (a.asname or a.name).split(".")[0]
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for a in node.names
    }


def _function_globals(table):
    out = set()
    for child in table.get_children():
        if child.get_type() == symtable.SymbolTableType.FUNCTION:
            out |= {s.get_name() for s in child.get_symbols() if s.is_global() and s.is_referenced()}
        out |= _function_globals(child)
    return out


MOVED = {name for module in MODULES for name in module.__all__}


def _bare_views_reads(text, filename):
    """Globals the module's functions read that are neither imported, builtins nor `_V`. A moved name imported
    directly (`from .views_machines import queued_label` in a sibling) still counts: the bare call would reach the
    sibling's object and skip a patch of `views.<name>`."""
    allowed = (_imported(ast.parse(text)) - MOVED) | set(dir(builtins)) | {"_V"}
    return _function_globals(symtable.symtable(text, filename, "exec")) - allowed


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_moved_code_reaches_views_names_only_through_V(module):
    """A bare call to a views name (its own moved ones included) would miss a test's patch of `views.<name>`."""
    bare = _bare_views_reads(source(module), module.__file__)
    assert not bare, f"{module.__name__} reads {sorted(bare)} bare; read them as V.<name>"


def test_the_bare_name_scan_sees_a_bare_call_and_a_moved_name_imported_from_a_sibling():
    sample = "from typing import Any\n\ndef _V():\n    return 1\n\ndef f(x: Any):\n    V = _V()\n    return needs_key(x) or V.a\n"
    assert _bare_views_reads(sample, "sample") == {"needs_key"}
    sibling = "from .views_machines import queued_label\n\ndef f(c):\n    return queued_label(c)\n"
    assert _bare_views_reads(sibling, "sample") == {"queued_label"}


def _names_any(node):
    """`Any`, `typing.Any` or the string "Any": a cast to it erases the type whichever way it is written."""
    return ast.unparse(node) in ("Any", "typing.Any") or (isinstance(node, ast.Constant) and node.value == "Any")


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_a_moved_module_reads_views_as_its_own_type(module):
    """`_V()` carries no return annotation (basedpyright infers the views module), nothing rebinds a module as Any, no
    function answers `-> Any`, and nothing casts to Any: a diagnostic views.py had is fixed, not hidden."""
    tree = ast.parse(source(module))
    assert source(module).startswith("# pyright: strict\n")
    accessor = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_V")
    assert accessor.returns is None
    rebound = [ast.unparse(n) for n in tree.body if isinstance(n, ast.AnnAssign) and isinstance(n.value, ast.Name)]
    assert rebound == []
    any_returns = [
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.returns is not None and _names_any(n.returns)
    ]
    assert any_returns == []
    casts = [
        ast.unparse(n)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "cast" and n.args and _names_any(n.args[0])
    ]
    assert casts == []


SKIPPABLE = {
    "reportPrivateUsage",
    "reportUnknownMemberType",
    "reportUnknownVariableType",
    "reportUnknownArgumentType",
}


def _ignores(text):
    """(line, rules, says why) of each `pyright: ignore` in a module's comments, wherever it sits in the comment."""
    out = []
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type != tokenize.COMMENT:
            continue
        assert "type: ignore" not in token.string, token.start
        for m in re.finditer(r"pyright:\s*ignore\s*(\[([\w, ]*)\])?(\s+-\s+\S)?", token.string):
            out.append(
                (token.start[0], [r.strip() for r in (m.group(2) or "").split(",") if r.strip()], bool(m.group(3)))
            )
    return out


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_a_moved_module_skips_only_private_reads_and_unknown_types_and_says_why(module):
    # AGENTS.md: a suppression says why on the same line. The modules are strict; what they skip is a private name
    # (views' own, read through V, or hubdb's _json) or a type an untyped module hands them, never a real finding.
    for line, rules, why in _ignores(source(module)):
        assert rules, f"{module.__name__}:{line}: an ignore must name its rules"
        assert why, f"{module.__name__}:{line}: an ignore must say why after ` - `"
        assert set(rules) <= SKIPPABLE, (line, sorted(set(rules) - SKIPPABLE))


def test_the_ignore_scan_reads_rules_and_reason():
    sample = "x = 1  # pyright: ignore[reportPrivateUsage] - views' own _clip\ny = 2  # pyright: ignore\n"
    assert _ignores(sample) == [(1, ["reportPrivateUsage"], True), (2, [], False)]


def test_the_any_check_sees_any_however_it_is_written():
    calls = [ast.parse(text, mode="eval").body for text in ("cast(Any, x)", 'cast("Any", x)', "cast(typing.Any, x)")]
    assert all(_names_any(call.args[0]) for call in calls)
    assert not _names_any(ast.parse("cast(dict[str, Any], x)", mode="eval").body.args[0])


def _load_time_views_imports(text):
    """The imports of views that run when a module loads: at its top level, under a module-level `if`/`try`/`with` or
    in a class body, in either form. A function's body runs only when it is called, so `_V()`'s import is not one."""
    found, todo = [], list(ast.parse(text).body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Import) and any(a.name in ("views", "backend.views") for a in node.names):
            found.append(ast.unparse(node))
        elif isinstance(node, ast.ImportFrom) and (
            node.module in ("views", "backend.views")
            or (node.module in (None, "backend") and any(a.name == "views" for a in node.names))
        ):
            found.append(ast.unparse(node))
        todo += list(ast.iter_child_nodes(node))
    return found


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_a_moved_module_imports_nothing_from_views_at_load(module):
    assert _load_time_views_imports(source(module)) == []


def test_the_load_time_scan_sees_both_import_forms_and_nested_blocks_but_not_function_bodies():
    sample = (
        "import backend.views\n"
        "if True:\n    from backend import views\n"
        "try:\n    from . import views\nexcept ImportError:\n    pass\n"
        "class C:\n    from .views import machine\n"
        "def _V():\n    from . import views\n\n    return views\n"
    )
    assert set(_load_time_views_imports(sample)) == {
        "import backend.views",
        "from backend import views",
        "from . import views",
        "from .views import machine",
    }


@pytest.mark.parametrize("first", [m.__name__ for m in MODULES] + ["backend.views"])
def test_each_module_loads_first_in_a_fresh_interpreter_without_a_cycle(first):
    # No import cycle: a moved module imported before views, or views before them, loads and ends with the same objects.
    probe = (
        f"import importlib; importlib.import_module({first!r})\n"
        "import backend.views as v, backend.views_machines as m, backend.views_conversations as c, backend.views_needs as n\n"
        "print(all(getattr(v, x) is getattr(mod, x) for mod in (m, c, n) for x in mod.__all__))"
    )
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip().splitlines()[-1] == "True", done.stderr


def test_reloading_views_keeps_every_moved_name_the_same_object():
    # importlib.reload(views) runs its re-export block again against the cached sibling modules: every name is still
    # theirs, and `_V()` answers the reloaded module.
    probe = (
        "import importlib, json, backend.views as v, backend.views_machines as m, backend.views_conversations as c, "
        "backend.views_needs as n\n"
        "held = {x: getattr(v, x) for mod in (m, c, n) for x in mod.__all__}\n"
        "r = importlib.reload(v)\n"
        "print(json.dumps({'same': all(getattr(r, x) is f for x, f in held.items()), 'count': len(held), "
        "'accessor': all(mod._V() is r for mod in (m, c, n))}))"
    )
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    found = json.loads(done.stdout.strip().splitlines()[-1])
    assert found == {"same": True, "count": sum(len(m.__all__) for m in MODULES), "accessor": True}


# One behaviour test per module: a patch of `views.<name>` reaches the moved code that calls it.


def test_a_patched_restart_issue_and_threshold_reach_checkout_issue(monkeypatch):
    row = {"id": "r1", "label": "Mac", "checkout": json.dumps({"behind": 3, "behind_since": "2000-01-01T00:00:00Z"})}
    calls = []
    monkeypatch.setattr(views, "restart_issue", lambda add, row, busy, since=None: calls.append((row["id"], since)))
    views.checkout_issue(lambda *a, **k: None, row)
    assert calls == [("r1", "2000-01-01T00:00:00Z")]
    # Behind for less than the (patched) threshold: nothing is said yet.
    monkeypatch.setattr(views, "CHECKOUT_BEHIND_HOURS", 10**6)
    views.checkout_issue(lambda *a, **k: None, row)
    assert len(calls) == 1


def test_a_patched_deploy_drain_reaches_updating():
    class Held:
        def execute(self, sql, *args):
            assert "bot_control" in sql
            return [("bot:a",), ("bot:b",)]

    drained = {"bot:a": "2026-11-30T10:00:00Z", "bot:b": None}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(views, "deploy_draining", lambda c, bot: drained[bot])
        assert views.updating(Held()) == {"since": "2026-11-30T10:00:00Z", "bots": 1}


def test_patched_live_part_limits_reach_live_parts(monkeypatch):
    parts = [{"kind": "text", "text": "x" * 5} for _ in range(4)]
    assert views.live_parts(parts) == (parts, 0)
    monkeypatch.setattr(views, "LIVE_PARTS_MAX", 2)
    monkeypatch.setattr(views, "LIVE_PART_CHARS", 3)
    kept, omitted = views.live_parts(parts)
    assert omitted == 2
    assert [p["text"] for p in kept] == ["…xxx", "…xxx"]


def test_a_patched_needs_items_reaches_needs_shown(monkeypatch):
    # Tests patch views.needs_items (test_needs_order, test_needs_lane, test_threads_perf): the moved needs_shown
    # must call the patched one.
    from backend import needs_order

    items = [{"id": "a1", "kind": "ask"}]
    monkeypatch.setattr(needs_order, "arrange", lambda c, auth, who, got, order: got)
    monkeypatch.setattr(views, "needs_items", lambda c, auth, who, task_view=None, **how: items)
    monkeypatch.setattr(views, "needs_lines", lambda c, auth, who, got: [dict(x, line="seen") for x in got])
    assert views.needs_shown(None, None, None) == [{"id": "a1", "kind": "ask", "line": "seen"}]


def test_patched_page_sizes_reach_needs_page(monkeypatch):
    items = list(range(10))
    monkeypatch.setattr(views, "NEEDS_PAGE_MAX", 3)
    monkeypatch.setattr(views, "needs_cursor", lambda version, offset: f"cur-{version}-{offset}")
    page, cursor, restarted = views.needs_page(items, "v1", 50, None)
    assert (page, cursor, restarted) == ([0, 1, 2], "cur-v1-3", False)


def test_an_unreadable_stop_time_beside_a_run_with_none_leaves_the_time_out_and_lists_the_issue(api, monkeypatch):
    """operation_issues names one time for stopped runs only when every run has one. Main sorted the parsed stamps
    as they were, so one unreadable stamp next to a run with no stamp sorted alone, gave no time and raised nothing.
    The typed move keeps that: a stamp is narrowed only where sorting compares two of them."""
    from backend import execution
    from backend.tests.helpers.api import assign, claim, post, ready, runner
    from backend.tests.helpers.execution_review import stopped_issue

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Ship the receipts fix", "body": "Push it and open the PR."})
    task_id = task.get("task", task).get("id") or task["refs"]["task"]
    attempt = claim(api, machine)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "drained"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "interrupted", "last_seq": 0, "text": "Runner restarted during execution"},
        machine["token"],
    )
    post(api, f"tasks/{task_id}/comments", {"text": "And tell me when it is up.", "to": "bot:ops"})
    assert stopped_issue(api)["detail"].startswith("Its computer interrupted this run at ")
    real = execution.stopped_rows

    def two_runs(*args, **kwargs):
        rows, _ = real(*args, **kwargs)
        return [{**rows[0], "at": "not a time"}, {**rows[0], "at": ""}], 2

    monkeypatch.setattr(execution, "stopped_rows", two_runs)
    issue = stopped_issue(api)
    assert issue["detail"].startswith("Its computer interrupted these runs, usually for a restart"), issue["detail"]


@pytest.mark.parametrize(
    ("stamps", "error"),
    [
        # One unreadable stamp for one run: main subtracted None from None.
        (["not a time"], "unsupported operand type(s) for -: 'NoneType' and 'NoneType'"),
        # A readable stamp beside an unreadable one: main's sort compared them.
        (
            ["2026-11-30T10:00:00Z", "not a time"],
            "'<' not supported between instances of 'NoneType' and 'datetime.datetime'",
        ),
    ],
)
def test_an_unreadable_stop_time_fails_health_with_the_error_main_raised(api, monkeypatch, stamps, error):
    """Where main's sort or subtraction failed on an unreadable stamp, the typed move fails with that same TypeError,
    not a narrowing's own message: the readable path is narrowed, the unreadable one runs main's operations."""
    from backend import execution
    from backend.tests.helpers.api import assign, claim, post, ready, runner
    from backend.tests.helpers.execution_review import stopped_issue

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Ship the receipts fix", "body": "Push it and open the PR."})
    task_id = task.get("task", task).get("id") or task["refs"]["task"]
    attempt = claim(api, machine)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "drained"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "interrupted", "last_seq": 0, "text": "Runner restarted during execution"},
        machine["token"],
    )
    post(api, f"tasks/{task_id}/comments", {"text": "And tell me when it is up.", "to": "bot:ops"})
    real = execution.stopped_rows

    def runs(*args, **kwargs):
        rows, _ = real(*args, **kwargs)
        return [{**rows[0], "at": at} for at in stamps], len(stamps)

    monkeypatch.setattr(execution, "stopped_rows", runs)
    with pytest.raises(TypeError) as raised:
        stopped_issue(api)
    assert str(raised.value) == error
