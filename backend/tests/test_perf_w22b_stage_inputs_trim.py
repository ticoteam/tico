"""A task's own read asks only for what it does not already know of the tasks around it (backend/stage_inputs.py,
backend/task_calls.task_view): earlier stages' page requirements come together, and a task nobody filed, or that filed
none, is not looked up again. What each reader is handed stays what `stage_inputs.of` finds with every check of its own.
"""

import json

import pytest

from backend import stage_inputs as SI
from backend import task_calls as TC
from backend import task_engine as E
from backend import task_requirements as R
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers import stage_inputs as T

ANA, CARA = X.ANA, "human:cara"
RULE = "1=1"  # the reader's rule: each point check of one task (`_readable`) is then one statement of its own
GET = "SELECT * FROM requirements WHERE id="


def _ran(seen, sql, *args):
    """How often `sql`, up to its first parameter (and with `args` as its first values), ran."""
    start = sql.split("?")[0] + "".join(f"'{a}'" for a in args)
    return sum(s.startswith(start) for s in seen)


def _view(store, task_id, viewer):
    """(the task's own read for `viewer`, the statements it ran)"""
    seen: list[str] = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        view = TC.task_view(c, task_id, viewer, RULE, inputs=True)
        c.set_trace_callback(None)
    return view, seen


def _direct(store, task_id, viewer):
    """The same parts of the read, each other task checked on its own and nothing said to be known."""
    with store.read_transaction() as c:

        def readable(other):
            return TC._readable(c, viewer, other, RULE)

        above = c.execute("SELECT from_task_id FROM links WHERE to_task_id=?", (task_id,)).fetchall()
        below = c.execute(
            "SELECT l.to_task_id AS id, l.kind, t.status, t.title FROM links l JOIN tasks t ON t.id = l.to_task_id "
            "WHERE l.from_task_id=? ORDER BY l.created_at, l.id",
            (task_id,),
        ).fetchall()
        return {
            "inputs": SI.of(c, E.task(c, task_id), readable, lambda filer: readable(filer["id"])),
            "repositories": SI.repositories(c, task_id, readable),
            "filed_by": next((r[0] for r in above if readable(r[0])), None),
            "filed": [dict(r) for r in below if readable(r["id"])],
        }


def _same(store, task_id, viewer):
    """`_view`, checked against `_direct`."""
    view, seen = _view(store, task_id, viewer)
    direct = _direct(store, task_id, viewer)
    assert {key: view[key] for key in direct} == direct
    return view, seen


def _kinds(view):
    return [(entry["kind"], bool(entry.get("filed"))) for entry in view["inputs"]]


def _private(store, task_id):
    """Ana's private task: she reads it, and Cara does not."""
    with store.transaction() as c:
        c.execute("UPDATE tasks SET private=1, requester_id=? WHERE id=?", (ANA, task_id))


@pytest.fixture
def filed(company):
    """(store, a Product task, the Engineering task it filed, in QA with a PR and a person's send back of its page)"""
    with company.transaction() as c:
        product, eng = T._filed_engineering(c)
        T._move(c, eng, "engineering-build")
        T._link_pr(c, eng, 12, "aaa")
        T._move(c, eng, "engineering-qa")
        T._attach(c, eng, "f-built", "bot:builder")
        row = E.task(c, eng)
        rid = c.execute(
            "SELECT id FROM requirements WHERE stage_id=? AND kind='page' AND withdrawn_at IS NULL", (row["stage_id"],)
        ).fetchone()[0]
        c.execute(
            "INSERT INTO answers (id, visit_id, requirement_id, by_id, answer, notes, page_version, created_at) "
            "VALUES (?,?,?,?,'no','Totals are off',1,?)",
            (H.new_id(), row["visit"]["id"], rid, ANA, H.now()),
        )
    return company, product, eng


def _four_stages(company):
    """A task nobody filed, in the last of four stages, with one of the earlier stages' pages attached."""
    with company.transaction() as c:
        X.bot(c, "maker")

        def pages(*lines):
            return [{"kind": "page", "line": line} for line in lines]

        stages = (
            {"name": "One", "owner": "bot:maker", "requirements": pages("Brief", "Plan")},
            {"name": "Two", "owner": "bot:maker", "requirements": [{"kind": "owner_done"}, *pages("Draft")]},
            {"name": "Three", "owner": "bot:maker", "requirements": pages("Proof")},
            {"name": "Four", "owner": "bot:maker", "requirements": pages("Final")},
        )
        X.pipeline(c, "print", "Print", stages)
        task_id = X.new_task(c, ANA, "Poster", "print", assignee="bot:maker")["id"]
        T._move(c, task_id, "Three")
        T._attach(c, task_id, "f-proof", "bot:maker")
        T._move(c, task_id, "Four")
    return task_id


def test_a_task_with_no_task_around_it_reads_earlier_stages_together_and_no_links_again(company):
    task_id = _four_stages(company)
    view, seen = _same(company, task_id, ANA)
    assert [entry["line"] for entry in view["inputs"]] == [
        "Proof from Three: page:f-proof@1, read it with `tico file read f-proof`",
        "Brief from One: none was attached",
        "Plan from One: none was attached",
        "Draft from Two: none was attached",
    ]
    assert (view["filed_by"], view["filed"]) == (None, [])
    assert not [s for s in seen if s.startswith("SELECT * FROM requirements WHERE stage_id=")]
    (together,) = [s for s in seen if s.startswith(R.STAGE_SQL.split("(")[0]) and "print-one" in s]
    assert "print-two" in together and "print-three" in together
    assert [_ran(seen, sql) for sql in (SI._FILER, SI._SIGNOFFS, SI._FILED)] == [0, 0, 0]


def test_the_filers_pages_are_handed_on_after_one_check_and_a_private_filer_is_not_looked_up(filed):
    store, product, eng = filed
    checks = f"SELECT 1 FROM tasks WHERE id='{product}' AND ("
    for viewer in (ANA, CARA):
        view, seen = _same(store, eng, viewer)
        assert view["filed_by"] == product and view["inputs"][0]["file_id"] == "f-spec"
        assert (_ran(seen, checks), _ran(seen, SI._FILER), _ran(seen, SI._PAGES, product)) == (1, 1, 1)
        assert (_ran(seen, SI._SIGNOFFS), _ran(seen, SI._FILED)) == (0, 0)  # it filed none
    _private(store, product)
    assert _same(store, eng, ANA)[0]["filed_by"] == product
    view, seen = _same(store, eng, CARA)
    assert view["filed_by"] is None and "f-spec" not in json.dumps(view) and product not in json.dumps(view)
    assert (_ran(seen, SI._FILER), _ran(seen, SI._PAGES, product)) == (0, 0)


@pytest.mark.parametrize("moved_on", [False, True], ids=["filed on this visit", "filed on an earlier visit"])
def test_filed_work_is_handed_on_only_to_who_may_read_it(filed, moved_on):
    store, product, eng = filed
    if moved_on:
        with store.transaction() as c:
            T._move(c, product, "product-validate")
    for viewer in (ANA, CARA):
        view, seen = _same(store, product, viewer)
        assert _kinds(view)[-2:] == [("pr", True), ("signoff", True)]
        assert [f["id"] for f in view["filed"]] == [eng] and view["repositories"] == [T.REPO]
        assert (_ran(seen, SI._FILER), _ran(seen, SI._SIGNOFFS), _ran(seen, SI._FILED)) == (0, 1, 1)
    _private(store, eng)
    assert _kinds(_same(store, product, ANA)[0])[-2:] == [("pr", True), ("signoff", True)]
    view, _ = _same(store, product, CARA)
    assert (view["filed"], view["repositories"]) == ([], [])
    assert not [kind for kind, of_filed in _kinds(view) if of_filed]
    assert eng not in json.dumps(view) and "Totals are off" not in json.dumps(view)


def test_a_requirement_is_read_once_in_a_snapshot_and_again_after_a_write_or_a_rollback(company):
    with company.transaction() as c:
        X.bot(c, "maker")
        made = X.pipeline(c, "print", "Print", ({"name": "One", "requirements": [{"kind": "page", "line": "Brief"}]},))
        (rid,) = made["requirements"]["One"]
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        first = R.get(c, rid)
        first["settings"]["document"] = "changed by its caller"
        first["line"] = "changed by its caller"
        assert [(r["line"], r["settings"]) for r in (R.get(c, rid), SI._requirement(c, rid))] == [("Brief", {})] * 2
        assert _ran(seen, GET) == 1
        c.execute("SAVEPOINT try_it")
        c.execute("UPDATE requirements SET line='Outline' WHERE id=?", (rid,))
        assert R.get(c, rid)["line"] == "Outline"
        c.execute("ROLLBACK TO try_it")
        c.execute("RELEASE try_it")
        assert R.get(c, rid)["line"] == "Brief"
        assert R.get(c, "no-such-requirement") is None
        c.set_trace_callback(None)
