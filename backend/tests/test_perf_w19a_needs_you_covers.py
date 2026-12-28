"""A list of tasks reads what Jev and a person said of their earlier pages together, and gives the standings each task
read on its own gives; a round of streams reads each task's cover once.

Synthetic rows only; Jev is never a model."""

import pytest

from backend import answers as A
from backend import events, read_cache, task_reads
from backend import task_engine as E
from backend import task_pages as P
from backend import task_requirements as R
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.page_requirement import _page, _say

ANA, BEN, WRITER = X.ANA, "human:ben", "bot:writer"

# (stage, its page's settings, who OKs it). A person OKs the first two, so Jev's second send back is theirs; nobody OKs
# the last two, so a person decides one page Jev could not and the next is the owner's.
STAGES = (
    ("Go live", {}, "people_only"),
    ("Brief", {"document": "Brief"}, "people_only"),
    ("Plan", {}, "none"),
    ("Notes", {"document": "Notes"}, "none"),
)
SENT_BACK = [
    # (stage, Jev's verdict on each page, a person answered the first, the second is another file, where it stands)
    ("Go live", ("not_met", "not_met"), False, False, R.WAITING),
    ("Go live", ("not_met", "not_met"), False, True, R.WAITING),
    ("Go live", ("unsure", "not_met"), False, False, R.NOT_MET),
    ("Go live", ("not_met",), False, False, R.NOT_MET),
    ("Brief", ("not_met", "not_met"), False, False, R.WAITING),
    ("Brief", ("not_met", "not_met"), False, True, R.NOT_MET),
    ("Brief", ("not_met",), False, False, R.NOT_MET),
]
UNDECIDED = [
    ("Plan", ("unsure", "unsure"), True, False, R.NOT_MET),
    ("Plan", ("failed", "failed"), True, True, R.NOT_MET),
    ("Plan", ("unsure", "failed"), False, False, R.WAITING),
    ("Notes", ("failed", "unsure"), True, False, R.NOT_MET),
    ("Notes", ("unsure", "unsure"), True, True, R.WAITING),
    ("Notes", ("unsure",), False, False, R.WAITING),
]
PASSED = [
    ("Go live", ("not_met", "met"), False, False, R.WAITING),
    ("Brief", ("not_met", "met"), False, False, R.WAITING),
    ("Plan", ("unsure", "met"), True, False, R.MET),
    ("Notes", ("failed", "met"), True, False, R.MET),
]


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    with company.transaction() as c:
        X.bot(c, "writer")
        X.pipeline(
            c,
            "eng",
            "Engineering",
            tuple(
                {
                    "name": name,
                    "owner": WRITER,
                    "requirements": [{"kind": "page", "line": name + " page", "settings": settings, "who_oks": who}],
                }
                for name, settings, who in STAGES
            ),
        )
    return company


def _task(c, store, stage, verdicts, answered, other_file):
    task_id = X.new_task(c, ANA, f"{stage} {verdicts}", "eng", assignee=WRITER)["id"]
    if stage != STAGES[0][0]:
        E.move(c, task_id, stage, ANA, "for the test")
    fid = None
    for n, verdict in enumerate(verdicts):
        fid, _ = _page(c, store, f"<p>v{n}</p>", fid=None if other_file else fid)
        seen = E.task(c, task_id)["version"]
        made = P.attach(c, task_id, stage + " page", "page:" + fid, WRITER, seen_version=seen)
        _say(c, made, verdict, "why", failed=verdict == "failed")
        if answered and not n:
            A.answer(c, task_id, made["requirement_id"], BEN, "no", "Set the scope")
    return task_id


def _standings(store, task_ids):
    """Each task's standings after one `prime` of them all, and how its reads of earlier pages ran: (Jev's send backs
    together, the undecided ones together, one page's on its own)."""
    seen: list[str] = []
    with store.read_transaction() as c:
        rows = [E.task(c, task_id) for task_id in task_ids]
        c.set_trace_callback(seen.append)
        try:
            R.prime(c, rows)
            found = [R.standings(c, row) for row in rows]
        finally:
            c.set_trace_callback(None)
    earlier = [s for s in seen if "FROM requirement_pages p JOIN page_verdicts v ON" in s]
    alone = [s for s in earlier if s.endswith("LIMIT 1")]
    together = [s for s in earlier if s not in alone]
    decided = [s for s in together if "JOIN answers a ON" in s]
    return found, (len(together) - len(decided), len(decided), len(alone))


@pytest.mark.parametrize(
    ("cases", "counts"),
    [
        (SENT_BACK + UNDECIDED + PASSED, (1, 1, 0)),
        (SENT_BACK, (1, 0, 0)),
        (UNDECIDED, (0, 1, 0)),
        (PASSED, (0, 0, 0)),
    ],
    ids=["every kind", "sent back", "undecided", "passed"],
)
def test_earlier_pages_are_read_together_and_only_when_a_verdict_asks(store, monkeypatch, cases, counts):
    with store.transaction() as c:
        task_ids = [_task(c, store, *case[:4]) for case in cases]
    primed, ran = _standings(store, task_ids)
    with monkeypatch.context() as patched:
        patched.setattr(read_cache, "cache", lambda c: None)  # nothing kept: every page's rows read on their own
        unprimed, _ = _standings(store, task_ids)
    assert primed == unprimed
    assert [standing.state for (standing,) in primed] == [case[4] for case in cases]
    assert ran == counts


def _picture(c, task_id, blob, width):
    c.execute(
        "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,'bot:writer',?,10,?,?,?)",
        (blob, "d-" + blob, blob, "image/png", H.now()),
    )
    c.execute("INSERT INTO blob_media(blob_id,width,height) VALUES(?,?,20)", (blob, width))
    c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", (task_id, blob))
    return {"url": f"/api/v2/files/{blob}?v=1", "width": width, "height": 20}


def test_a_round_of_streams_reads_each_cover_once_and_none_can_change_it(store):
    with store.transaction() as c:
        one, two, bare = (X.new_task(c, ANA, title, "eng", assignee=WRITER)["id"] for title in ("One", "Two", "Bare"))
        want = {one: _picture(c, one, "first", 10), two: _picture(c, two, "second", 30)}
    seen: list[str] = []
    with store.read_transaction() as c:
        c.set_trace_callback(lambda sql: "WITH pictures AS" in sql and seen.append(sql))
        try:
            for ids in ([one, two, bare, one], [bare], [two, one], [one, two, bare]):
                events._between_viewers(c)
                found = task_reads.covers(c, ids)
                assert found == {tid: want[tid] for tid in ids if tid in want}
                for cover in found.values():
                    cover["url"] = "changed by one reader"
        finally:
            c.set_trace_callback(None)
    assert len(seen) == 1


def test_a_cover_attached_in_the_same_transaction_is_seen(store):
    with store.transaction() as c:
        tid = X.new_task(c, ANA, "One", "eng", assignee=WRITER)["id"]
        assert task_reads.covers(c, [tid]) == {}
        want = _picture(c, tid, "first", 10)
        assert task_reads.covers(c, [tid]) == {tid: want}
