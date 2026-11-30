"""FV-17 bug 3: a page verdict put off for a day as an orphan (no open task waited on it) is due again at once when the
page is attached again, and the Jev step re-checks inside its write that nothing waits on a verdict before putting it
off (backend/page_verdicts.py owe, run). Synthetic rows only; Jev is never a model."""

from contextlib import contextmanager

import pytest

from backend import page_verdicts as V
from backend import pipeline_judges as PJ
from backend import task_pages as P
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.page_requirement import _page, _pipeline, _task, _v

WRITER = "bot:writer"


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    with company.transaction() as c:
        for slug in ("writer", "manager"):
            X.bot(c, slug)
    return company


def _attached(store):
    """A page attached to a task's page requirement: its requirement_pages row, with the verdict owed on it."""
    with store.transaction() as c:
        _pipeline(c)
        row = _task(c)
        fid, _ = _page(c, store)
        page = P.attach(c, row["id"], "Spec page", "page:" + fid, WRITER, seen_version=_v(c, row))
    return page


def _verdict(store, page):
    with store.read() as c:
        found = V.get(c, page["file_id"], page["version"], page["rubric_hash"])
    assert found is not None
    return found


def test_owing_again_a_verdict_put_off_as_an_orphan_makes_it_due_now(store):
    page = _attached(store)
    later = H.shift(H.now(), hours=V.ORPHAN_WAIT_H)
    with store.transaction() as c:
        c.execute("UPDATE page_verdicts SET next_try_at=? WHERE id=?", (later, _verdict(store, page)["id"]))
        again = V.owe(c, page["file_id"], page["version"], page["rubric_hash"])
    assert again["next_try_at"] <= H.now(), "re-attached, it is judged now, not after the orphan's day"
    with store.read() as c:
        assert [r["id"] for r in V.owed(c, H.now())] == [again["id"]]


def test_owing_again_keeps_the_backoff_of_a_verdict_whose_call_failed(store):
    page = _attached(store)
    verdict = _verdict(store, page)
    with store.transaction() as c:
        V.record(c, verdict["id"], {"reason": "model down"}, failed=True)
        waited = V.get(c, page["file_id"], page["version"], page["rubric_hash"])
        assert waited["tries"] == 1 and waited["next_try_at"] > H.now()
        again = V.owe(c, page["file_id"], page["version"], page["rubric_hash"])
    assert again["next_try_at"] == waited["next_try_at"], "a failed call's retry wait is not cut short"


def test_owing_again_a_failed_verdict_put_off_as_an_orphan_waits_only_its_retry(store, monkeypatch):
    page = _attached(store)
    verdict = _verdict(store, page)
    frozen = H.now()
    monkeypatch.setattr(H, "now", lambda: frozen)  # owe clamps to now: one instant for record and owe
    with store.transaction() as c:
        V.record(c, verdict["id"], {"reason": "model down"}, failed=True)
        retry = V.get(c, page["file_id"], page["version"], page["rubric_hash"])["next_try_at"]
        later = H.shift(H.now(), hours=V.ORPHAN_WAIT_H)
        c.execute("UPDATE page_verdicts SET next_try_at=? WHERE id=?", (later, verdict["id"]))  # run's deferral
        again = V.owe(c, page["file_id"], page["version"], page["rubric_hash"])
    assert again["next_try_at"] == retry, "re-attached, it waits out its retry, not the orphan's day"


def test_a_page_attached_again_between_the_read_and_the_write_is_not_put_off(store, monkeypatch):
    """The Jev step reads an owed verdict nobody waits on, then a task attaches the page again before its write: the
    verdict stays due, so the task is not stalled for a day."""
    page = _attached(store)
    with store.transaction() as c:
        c.execute("UPDATE requirement_pages SET replaced_at=? WHERE id=?", (H.now(), page["id"]))
    real_read = store.read

    @contextmanager
    def read_then_attach():
        with real_read() as c:
            yield c
        monkeypatch.setattr(store, "read", real_read)  # once: the transaction below reads through it too
        with store.transaction() as c:  # the attach lands after the read, before the orphan write
            c.execute("UPDATE requirement_pages SET replaced_at=NULL WHERE id=?", (page["id"],))

    monkeypatch.setattr(store, "read", read_then_attach)
    monkeypatch.setattr(PJ, "judge_many", lambda _store, jobs: [{} for _ in jobs])
    now = H.now()
    assert V.run(store, now) == 0
    assert _verdict(store, page)["next_try_at"] <= now


def test_a_verdict_nobody_waits_on_is_put_off_for_a_day(store, monkeypatch):
    page = _attached(store)
    with store.transaction() as c:
        c.execute("UPDATE requirement_pages SET replaced_at=? WHERE id=?", (H.now(), page["id"]))
    monkeypatch.setattr(PJ, "judge_many", lambda _store, jobs: [{} for _ in jobs])
    now = H.now()
    assert V.run(store, now) == 0
    assert _verdict(store, page)["next_try_at"] == H.shift(now, hours=V.ORPHAN_WAIT_H)
