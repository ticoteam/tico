"""Wave 44E: conflicting PRs are read once in a snapshot, and only for a task on a stage before Merge; and a snapshot
decodes each requirement's JSON once, with every caller given its own copy. What each read answers stays the same.
Synthetic rows only."""

import json
from types import SimpleNamespace

import pytest

from backend import events, read_cache
from backend import pr_conflicts as PC
from backend import task_engine as E
from backend import task_requirements as R
from backend import waiting_on as W
from backend.tests.helpers import engine as X
from backend.tests.helpers import stage_inputs as T

ANA, BEN = X.ANA, "human:ben"
WRITER = "bot:writer"


@pytest.fixture
def store(company):
    return company


def _conflicts_read(seen):
    return [s for s in seen if "FROM task_links" in s and "mergeable='conflict'" in s]


def _conflicting(c):
    """(a Product task in a pipeline with no Merge stage, an Engineering task in Review 2), each with a conflicting PR."""
    product, eng = T._filed_engineering(c)
    T._move(c, eng, "engineering-review-2")
    T._link_pr(c, product, 11, "ccc")
    T._link_pr(c, eng, 12, "aaa")
    c.execute("UPDATE task_links SET mergeable='conflict', state='open' WHERE kind='pr'")
    return product, eng


def _task(c, task_id: str) -> dict:
    row = E.task(c, task_id)
    assert row is not None
    return row


def test_a_task_no_conflict_applies_to_reads_no_links(store):
    with store.transaction() as c:
        product, eng = _conflicting(c)
    seen: list[str] = []
    with store.read_transaction() as c:
        row = _task(c, eng)
        c.set_trace_callback(seen.append)
        assert PC.standing(c, {**row, "status": "done"}) is None
        assert PC.standing(c, {**row, "stage": {**row["stage"], "by_hand": 1}}) is None
        assert PC.standing(c, {**row, "stage": {**row["stage"], "kind": "done"}}) is None
        assert PC.standing(c, _task(c, product)) is None  # its pipeline queues no PRs
        assert not _conflicts_read(seen)
        # None of those answers is kept for the task as it is stored.
        found = PC.standing(c, row)
        c.set_trace_callback(None)
    assert found and found.on == "bot:builder" and f"{T.REPO}#12" in found.line
    assert len(_conflicts_read(seen)) == 1


def test_many_tasks_read_the_conflicts_once_in_a_snapshot(store):
    with store.transaction() as c:
        product, eng = _conflicting(c)
    seen: list[str] = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        PC.prime(c, [])
        assert not _conflicts_read(seen)
        PC.prime(c, [eng, "none-such"])
        PC.prime(c, [product])
        assert [link["number"] for link in PC.links(c, eng)] == [12]
        assert [link["number"] for link in PC.links(c, product)] == [11]
        assert not any(PC.links(c, f"task-{n}") for n in range(50))
        PC.links(c, eng)[0]["number"] = 99  # a caller's own copy
        assert [link["number"] for link in PC.links(c, eng)] == [12]
        events._between_viewers(c)  # the next stream of a round reads them no more either
        assert PC.standing(c, _task(c, eng))
        c.set_trace_callback(None)
    assert len(_conflicts_read(seen)) == 1


def test_a_write_transaction_sees_its_own_changes_to_a_pr(store):
    with store.transaction() as c:
        _product, eng = _conflicting(c)
        T._link_pr(c, eng, 13, "bbb")

        def numbers():
            return sorted(link["number"] for link in PC.links(c, eng))

        assert numbers() == [12]
        c.execute("UPDATE task_links SET mergeable='conflict', state='draft' WHERE number=13")
        assert numbers() == [12, 13]
        c.execute("UPDATE task_links SET mergeable='clean' WHERE number=12")
        assert numbers() == [13]
        assert PC.standing(c, _task(c, eng))
        c.execute("UPDATE task_links SET state='merged' WHERE number=13")
        assert numbers() == []
        assert PC.standing(c, _task(c, eng)) is None


def test_a_blocked_builders_fixer_is_asked_of_every_conflicting_pr_from_the_same_read(store, monkeypatch):
    with store.transaction() as c:
        product, eng = _conflicting(c)
        T._link_pr(c, product, 14, "ddd")  # a second PR, that merges cleanly
    monkeypatch.setattr(W, "_blocked_bots", lambda *_args: {"bot:builder"})
    seen: list[str] = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)  # before the prime: installing one empties the connection's read cache
        PC.prime(c, [eng])
        assert {product, eng} <= set(W.candidates(c, BEN))
        c.set_trace_callback(None)
    assert len(_conflicts_read(seen)) == 1


def _requirements(c):
    """(a task's row, the id of the ask on its visit): its stage needs a page and its visit an OK, both with JSON."""
    X.bot(c, "writer")
    page = {"kind": "page", "line": "QA page", "settings": {"document": "spec", "rubric": "It says why"}}
    X.pipeline(c, "eng", "Engineering", ({"name": "QA", "owner": WRITER, "requirements": [page]},))
    task_id = X.new_task(c, ANA, "Saved carts", "eng", assignee=WRITER)["id"]
    ask = X.ok_ask(c, task_id, WRITER, BEN, "Send it?")["requirement_id"]
    c.execute(
        "UPDATE requirements SET settings=?, shows=? WHERE id=?",
        (json.dumps({"kept": {"at": ["1"]}}), json.dumps(["page:one"]), ask),
    )
    return task_id, ask


@pytest.mark.parametrize("primed", [False, True])
def test_a_snapshot_decodes_each_requirement_once_and_lends_none_out(store, monkeypatch, primed):
    with store.transaction() as c:
        task_id, ask = _requirements(c)
    decoded: list[str] = []

    def loads(text):
        decoded.append(text)
        return json.loads(text)

    with store.read_transaction() as c:
        row = _task(c, task_id)
        visit = row["visit"]
        with monkeypatch.context() as patched:  # as they are with nothing kept
            patched.setattr(read_cache, "cache", lambda c: None)
            stage_alone, visit_alone = R.on_stage(c, visit["stage_id"]), R.on_visit(c, visit["id"])
            standings_alone = R.standings(c, row)
        assert stage_alone[0]["settings"] == {"document": "spec", "rubric": "It says why"}
        assert [(r["id"], r["settings"], r["shows"]) for r in visit_alone] == [
            (ask, {"kept": {"at": ["1"]}}, ["page:one"])
        ]
        monkeypatch.setattr(R, "json", SimpleNamespace(loads=loads, dumps=json.dumps))
        if primed:
            R.prime(c, [row], reviews=True)
        assert (R.on_stage(c, visit["stage_id"]), R.on_visit(c, visit["id"])) == (stage_alone, visit_alone)
        assert len(decoded) == 3  # the page's settings, the ask's settings and what it shows
        for _ in range(5):
            for found in R.for_visit(c, visit):
                found["settings"]["rubric"] = "changed"
                found["settings"].get("kept", {}).get("at", []).append("changed")
                (found["shows"] or []).append("changed")
                found["line"] = found["settings"] = "changed"
        assert (R.on_stage(c, visit["stage_id"]), R.on_visit(c, visit["id"])) == (stage_alone, visit_alone)
        assert R.standings(c, row) == standings_alone
        assert len(decoded) == 3
