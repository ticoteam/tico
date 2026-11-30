"""threads.py's split: reactions, membership, read state, edits and views (M-3a), then the write path and thread
creation (M-3b), live in sibling modules, and nothing a caller or a test sees has changed. Each moved name is the same
object on `threads`; the new modules read every threads name through `T.<name>` at call time, so a patch of
`threads.<name>` still reaches the moved code (one behaviour test per module); and none of them imports threads at load,
so threads can import them. M-3b's modules type `T` as the threads module itself (no `-> Any` accessor), so basedpyright
checks every call they make into threads."""

import ast
import re
import symtable
import builtins
from pathlib import Path

import pytest

from backend import (
    thread_create,
    thread_edits,
    thread_mutations,
    thread_narrow,
    thread_post,
    thread_reads,
    thread_record,
    thread_views,
    threads,
)
from backend.tests.helpers.api import headers  # noqa: F401
from backend.tests.helpers.thread_api import get_thread, new_thread, say

TYPED = (thread_record, thread_post, thread_create)  # M-3b: `T` is typed as the threads module
MODULES = (thread_mutations, thread_reads, thread_edits, thread_views, *TYPED)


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
    # a module's own helper that threads does not have (M-3b's `_got`) is no patch point of threads
    own = {name for name in vars(module) if not hasattr(threads, name)}
    allowed = _bindings(tree) | set(dir(builtins)) | {"_T"} | own
    bare = _function_globals(symtable.symtable(text, module.__file__, "exec")) - allowed
    assert not bare, f"{module.__name__} reads {sorted(bare)} bare; read them as T.<name>"


def _names_any(node):
    """`Any`, `typing.Any` or the string "Any": a cast to it erases the type whichever way it is written."""
    return ast.unparse(node) in ("Any", "typing.Any") or (isinstance(node, ast.Constant) and node.value == "Any")


def test_the_cast_check_sees_any_however_it_is_written():
    calls = [ast.parse(text, mode="eval").body for text in ('cast(Any, x)', 'cast("Any", x)', 'cast(typing.Any, x)')]
    assert all(_names_any(call.args[0]) for call in calls)
    assert not _names_any(ast.parse("cast(dict[str, Any], x)", mode="eval").body.args[0])


@pytest.mark.parametrize("module", TYPED, ids=lambda m: m.__name__)
def test_a_typed_module_reads_threads_and_hubdb_as_their_own_types(module):
    """`_T()` carries no return annotation (basedpyright infers the threads module), nothing rebinds a module as Any
    (wave 1's `H: Any = _hubdb`), and nothing casts to Any: a diagnostic threads.py had is fixed, not hidden."""
    tree = ast.parse(source(module))
    accessor = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_T")
    assert accessor.returns is None
    rebound = [ast.unparse(n) for n in tree.body if isinstance(n, ast.AnnAssign) and isinstance(n.value, ast.Name)]
    assert rebound == []
    casts = [
        ast.unparse(n)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "cast" and n.args and _names_any(n.args[0])
    ]
    assert casts == []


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


def test_a_patched_delivery_writer_reaches_record(api, monkeypatch):
    thread = new_thread(api, members=("human:ben",))
    real, calls = threads._insert_delivery, []

    def spy(c, message, recipient, thread, root, mode, reason, **kw):
        calls.append((recipient, reason))
        return real(c, message, recipient, thread, root, mode, reason, **kw)

    monkeypatch.setattr(threads, "_insert_delivery", spy)
    say(api, thread["id"], "@ben the agenda")
    assert ("human:ben", "mention") in calls


def test_a_patched_write_reaches_the_write_door(api, monkeypatch):
    thread = new_thread(api, members=("human:ben",))
    real, calls = threads._post, []

    def spy(c, principal, thread_id, body, **kw):
        calls.append((thread_id, body))
        return real(c, principal, thread_id, body, **kw)

    monkeypatch.setattr(threads, "_post", spy)
    say(api, thread["id"], "Agenda")
    assert calls == [(thread["id"], "Agenda")]


def test_a_patched_title_length_reaches_sub_thread_titles(monkeypatch):
    first_line = "Shall we move the budget review to Thursday afternoon"
    assert threads.sub_thread_title(first_line) == first_line
    monkeypatch.setattr(threads, "SUB_THREAD_TITLE", 12)
    assert threads.sub_thread_title(first_line) == "Shall we…"


def test_the_none_narrowings_raise_what_the_bare_read_raised():
    row = {"id": "t1"}
    assert thread_narrow.got(row) is row and thread_narrow.has(row, "get") is row
    missing = None
    with pytest.raises(TypeError) as bare:
        missing["id"]  # type: ignore[index]
    with pytest.raises(TypeError) as narrowed:
        thread_narrow.got(missing)
    assert str(narrowed.value) == str(bare.value)
    with pytest.raises(AttributeError) as bare_attr:
        missing.startswith("bot:")  # type: ignore[union-attr]
    with pytest.raises(AttributeError) as narrowed_attr:
        thread_narrow.has(missing, "startswith")
    assert str(narrowed_attr.value) == str(bare_attr.value)
    assert (narrowed_attr.value.name, narrowed_attr.value.obj) == (bare_attr.value.name, bare_attr.value.obj)


def test_a_missing_new_row_fails_where_main_failed_after_minting_the_member_id(monkeypatch):
    # Main's members insert built `(_new_id(), row["id"], ...)`: the id was minted, then the missing row raised.
    # Narrowing the row any earlier would raise before `_new_id` runs and change what a patched `_new_id` sees.
    minted = []
    real = threads._new_id

    def spy():
        minted.append(real())
        return minted[-1]

    monkeypatch.setattr(threads, "_insert_thread", lambda *a, **kw: None)
    monkeypatch.setattr(threads, "_new_id", spy)
    plan = {
        "title": "Budget",
        "audience": "members",
        "audience_group_id": None,
        "members": [],
        "task_id": None,
        "kind": "chat",
        "pin_for_members": False,
    }

    class Unwritten:
        def execute(self, *args):
            raise AssertionError("nothing is written for a thread that has no row")

    with pytest.raises(TypeError, match="'NoneType' object is not subscriptable"):
        threads._create_from(Unwritten(), "human:ann", plan)
    assert len(minted) == 1
