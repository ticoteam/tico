"""FV-17 bug 9: the search backfill indexes the title a file has when it writes, not the one it read before reading the
bytes (backend/file_library.py backfill), and a page's rounds keep a version attached again after another version as
a round of its own (backend/page_rounds.py rounds). Synthetic rows only; Jev is recorded directly, never a model."""

import pytest

from backend import file_library
from backend import page_rounds as PR
from backend import task_pages as P
from backend.blobs import Blobs
from backend.tests.helpers import engine as X
from backend.tests.helpers.page_requirement import _page, _pipeline, _say, _task, _v

WRITER = "bot:writer"


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    return company


def _indexed_title(store, fid):
    with store.read() as c:
        found = c.execute(
            "SELECT t.title FROM file_text t JOIN file_text_state s ON s.doc=t.rowid WHERE s.file_id=?", (fid,)
        ).fetchone()
    return found[0] if found else None


def test_a_file_renamed_while_the_backfill_reads_its_bytes_is_indexed_by_its_new_title(store):
    with store.transaction() as c:
        X.bot(c, "writer")
        fid, _ = _page(c, store)
    real_get = store.blobs.get

    def renamed_meanwhile(digest):
        # A person renames the file after the backfill read its row and before it writes the index: retitle finds no
        # indexed text yet, so only the backfill's own write can carry the new name.
        with store.transaction() as c:
            c.execute("UPDATE bot_files SET title='Importer plan' WHERE id=?", (fid,))
            file_library.retitle(c, fid, "Importer plan")
        return real_get(digest)

    store.blobs.get = renamed_meanwhile
    try:
        assert file_library.backfill(store, store.blobs) >= 1
    finally:
        store.blobs.get = real_get
    assert _indexed_title(store, fid) == "Importer plan"


@pytest.fixture
def c(store):
    with store.transaction() as conn:
        for slug in ("writer", "reviewer", "manager"):
            X.bot(conn, slug)
        yield conn


def _attach(c, row, ref):
    return P.attach(c, row["id"], "Spec page", ref, WRITER, seen_version=_v(c, row))


def test_a_version_attached_again_after_another_is_a_round_of_its_own(c, store):
    """v1, then v2, then v1 again (rolled back): three rounds in that order, each with its own verdict, not v1's first
    round taking the third attach and v2 shown as the newest."""
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    fid, _ = _page(c, store)
    _say(c, _attach(c, row, "page:" + fid), "not_met", "Sources missing")
    _page(c, store, "<h1>Spec</h1><p>Build the importer, with sources.</p>", fid=fid)
    _say(c, _attach(c, row, f"page:{fid}@2"), "met", "Clear")
    _attach(c, row, f"page:{fid}@1")
    rounds = PR.rounds(c, row["id"], rid)
    assert [(r["version"], r["replaced"]) for r in rounds] == [(1, True), (2, True), (1, False)]
    assert [r["jev"]["verdict"] for r in rounds] == ["not_met", "met", "not_met"]


def test_a_version_attached_again_after_another_keeps_each_rounds_own_note(c, store):
    """v1 with its note, v2, then v1 again with a new note: each v1 round shows what was said when it was attached."""
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    fid, _ = _page(c, store)
    P.attach(c, row["id"], "Spec page", "page:" + fid, WRITER, seen_version=_v(c, row), note="First draft")
    _page(c, store, "<h1>Spec</h1><p>Build the importer, with sources.</p>", fid=fid)
    _attach(c, row, f"page:{fid}@2")
    P.attach(c, row["id"], "Spec page", f"page:{fid}@1", WRITER, seen_version=_v(c, row), note="Back to the first")
    rounds = PR.rounds(c, row["id"], rid)
    assert [(r["version"], r["note"]) for r in rounds] == [(1, "First draft"), (2, ""), (1, "Back to the first")]


def test_a_page_attached_again_after_another_page_is_a_round_of_its_own(c, store):
    """A, then page B beside it, then A's same version again (a new commit to judge it against): the second A attach
    comes after another attach, so it is a round of its own, not folded into A's first one."""
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    a, _ = _page(c, store)
    b, _ = _page(c, store, "<h1>Spec</h1><p>Build the exporter.</p>")
    _attach(c, row, "page:" + a)
    P.attach(c, row["id"], "Spec page", "page:" + b, WRITER, seen_version=_v(c, row), add=True)
    P.attach(c, row["id"], "Spec page", f"page:{a}@1", WRITER, seen_version=_v(c, row), add=True)
    assert [(r["file_id"], r["version"]) for r in PR.rounds(c, row["id"], rid)] == [(a, 1), (b, 1), (a, 1)]
