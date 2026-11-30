"""threads.py's split (M-3a): reactions, membership, read state, edits and views live in sibling modules, and nothing a
caller or a test sees has changed. Each moved name is the same object on `threads`; the new modules read every threads
name through `T.<name>` at call time, so a patch of `threads.<name>` still reaches the moved code (one behaviour test
per module); and none of them imports threads at load, so threads can import them."""

import ast
import re
import symtable
import builtins
from pathlib import Path

import pytest

from backend import thread_edits, thread_mutations, thread_reads, thread_views, threads
from backend.tests.helpers.api import headers  # noqa: F401
from backend.tests.helpers.thread_api import get_thread, new_thread, say

MODULES = (thread_mutations, thread_reads, thread_edits, thread_views)


def source(module):
    return Path(module.__file__).read_text()


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_every_moved_name_is_the_same_object_on_threads(module):
    assert module.__all__, module.__name__
    assert len(module.__all__) == len(set(module.__all__))
    for name in module.__all__:
        assert getattr(threads, name) is getattr(module, name), name


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_every_threads_name_a_moved_module_reads_exists_on_threads(module):
    for name in set(re.findall(r"\bT\.(\w+)", source(module))):
        assert hasattr(threads, name), f"{module.__name__} reads threads.{name}, which threads does not have"


def _bindings(tree):
    """The names a module binds at its top level by import, and the aliases of those (`H: Any = _hubdb`)."""
    out = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in node.names}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Name) and node.value.id in out:
            out.add(ast.unparse(node.target))
    return out


def _function_globals(table):
    out = set()
    for child in table.get_children():
        if child.get_type() == "function":
            out |= {s.get_name() for s in child.get_symbols() if s.is_global() and s.is_referenced()}
        out |= _function_globals(child)
    return out


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_moved_code_reaches_threads_names_only_through_T(module):
    """A bare call to a threads name (its own moved ones included) would miss a test's patch of `threads.<name>`."""
    text = source(module)
    tree = ast.parse(text)
    allowed = _bindings(tree) | set(dir(builtins)) | {"_T"}
    bare = _function_globals(symtable.symtable(text, module.__file__, "exec")) - allowed
    assert not bare, f"{module.__name__} reads {sorted(bare)} bare; read them as T.<name>"


def _load_time_threads_imports(text):
    """The imports of threads that run when a module loads: at its top level, under a module-level `if`/`try`/`with`
    or in a class body, in either form (`import backend.threads`, `from . import threads`, `from .threads import x`).
    A function's body runs only when it is called, so `_T()`'s import is not one."""
    found, todo = [], list(ast.parse(text).body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Import) and any(a.name in ("threads", "backend.threads") for a in node.names):
            found.append(ast.unparse(node))
        elif isinstance(node, ast.ImportFrom) and (
            node.module in ("threads", "backend.threads")
            or (node.module in (None, "backend") and any(a.name == "threads" for a in node.names))
        ):
            found.append(ast.unparse(node))
        todo += list(ast.iter_child_nodes(node))
    return found


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_a_moved_module_imports_nothing_from_threads_at_load(module):
    assert _load_time_threads_imports(source(module)) == []


def test_the_load_time_scan_sees_both_import_forms_and_nested_blocks_but_not_function_bodies():
    caught = {
        "import backend.threads",
        "from backend import threads",
        "from . import threads",
        "from .threads import view",
    }
    sample = (
        "import backend.threads\n"
        "if True:\n    from backend import threads\n"
        "try:\n    from . import threads\nexcept ImportError:\n    pass\n"
        "class C:\n    from .threads import view\n"
        "def _T():\n    from . import threads\n\n    return threads\n"
    )
    assert set(_load_time_threads_imports(sample)) == caught


def test_a_patched_reaction_limit_reaches_react(api, monkeypatch):
    thread = new_thread(api, members=("human:ben",))
    message = say(api, thread["id"], "Ship it?")
    monkeypatch.setattr(threads, "MAX_REACTIONS_PER_MESSAGE", 1)
    first = api.put(f"/api/v2/messages/{message['id']}/reactions/👍", headers=headers("ben-test"))
    assert first.status_code == 200, first.text
    second = api.put(f"/api/v2/messages/{message['id']}/reactions/🎉", headers=headers("ben-test"))
    assert second.status_code == 422, second.text
    assert "too_many" in second.text


def test_a_patched_read_mark_writer_reaches_mark_read(api, monkeypatch):
    thread = new_thread(api, members=("human:ben",))
    say(api, thread["id"], "Agenda")
    real, calls = threads._read_to, []

    def spy(c, row, actor, seq):
        calls.append((row["id"], actor, seq))
        return real(c, row, actor, seq)

    monkeypatch.setattr(threads, "_read_to", spy)
    response = api.post(f"/api/v2/threads/{thread['id']}/read", json={"seq": 99}, headers=headers("ben-test"))
    assert response.status_code == 200, response.text
    assert [(t, a) for t, a, _ in calls] == [(thread["id"], "human:ben")]


def test_a_patched_reviser_reaches_edit_message(api, monkeypatch):
    thread = new_thread(api, members=("human:ben",))
    message = say(api, thread["id"], "Draft one")
    real, calls = threads._revise, []

    def spy(c, message, actor, **change):
        calls.append((message["id"], change.get("body")))
        return real(c, message, actor, **change)

    monkeypatch.setattr(threads, "_revise", spy)
    response = api.patch(f"/api/v2/messages/{message['id']}", json={"text": "Draft two"}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    assert calls == [(message["id"], "Draft two")]


def test_a_patched_name_count_reaches_the_thread_view(api, monkeypatch):
    thread = new_thread(api, title="Budget", members=("human:ben", "human:cara"))
    renamed = api.patch(f"/api/v2/threads/{thread['id']}", json={"title": ""}, headers=headers("ana-test"))
    assert renamed.status_code == 200, renamed.text
    assert get_thread(api, thread["id"], "ana-test").json()["name"] == "Ben, Cara"
    monkeypatch.setattr(threads, "NAME_SHOWN", 1)
    assert get_thread(api, thread["id"], "ana-test").json()["name"] == "Ben +1"
