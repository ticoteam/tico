"""Wave 33A: the v2 meetings list reads what all its meetings need together, in every `review` mode, and gives each as
its own page does; a meeting's page and its items read one snapshot, an item list reading its tasks together."""

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from backend import media, visibility
from backend.auth import Identity
from backend.modules.channels.calls import meeting_review, meetings
from backend.store import H, encode
from backend.tests.helpers.api import headers
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
BENS, CARAS = "ben@acme.example", "cara@acme.example"
AT = "2026-01-10T10:00:00.000Z"


def saved(c, rid, owner=BENS, state="live", at=AT, **meta):
    meta = {"id": rid, "kind": "meeting", "title": "Sync " + rid, "owner": owner, "private": False, **meta}
    meetings.snapshot({**meta, "review_state": state}, transcript="Dana: We ship on Friday.", notes="Ship.", conn=c)
    c.execute("UPDATE meetings SET created_at=? WHERE id=?", (at, rid))


def tasks(c, rid):
    """A task everyone reads and a private one of Ben's."""
    shared = H.task_create(c, BEN, f"Review {rid}", "Details.", BEN, lint=False)["id"]
    private = H.task_create(c, BEN, f"Ben's own {rid}", "Details.", BEN, lint=False)["id"]
    c.execute("UPDATE tasks SET private=0 WHERE id=?", (shared,))
    c.execute("UPDATE tasks SET private=1 WHERE id=?", (private,))
    return shared, private


def item(c, rid, key, proposed=None, ref=None, section="task", at=AT):
    c.execute(
        "INSERT INTO meeting_items(id,meeting_id,section,text,detail,status,created_by,proposed_task_id,result_ref,"
        "created_at,updated_at) VALUES(?,?,?,?,'{}',?,?,?,?,?,?)",
        (f"{rid}-{key}", rid, section, key, "pushed" if ref else "proposed", BEN, proposed, ref, at, AT),
    )


def full(c, rid, **meta):
    """A meeting with everything the list shows of one: its version, delivery, outbox and the live meeting it was."""
    saved(c, rid, **meta)
    shared, private = tasks(c, rid)
    c.execute("INSERT INTO media_control(meeting_id,version) VALUES(?,3)", (rid,))
    c.execute(
        "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,attachments,"
        "status,task_id,requested_at) VALUES(?,?,'Ben','ops','Look','[]','delivered',?,?)",
        (rid, BEN, shared, AT),
    )
    item(c, rid, "open", proposed=shared)
    item(c, rid, "private", ref=private)
    c.execute(
        "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,created_at,updated_at,started_at,"
        "imported_meeting_id) VALUES(?,?,'Sync','ended',15000,?,?,?,?)",
        ("live-" + rid, BEN, AT, AT, AT, rid),
    )


def batch(c, n):
    """One meeting of each kind the four lists tell apart, Ben's unless it says Cara's."""
    at = f"2026-01-{20 - n:02}T10:00:00.000Z"
    full(c, f"own-{n}", at=at)
    full(c, f"own-private-{n}", at=at, private=True)
    full(c, f"cara-{n}", at=at, owner=CARAS)
    full(c, f"invited-{n}", at=at, owner=CARAS, private=True, participants=[BENS])
    full(c, f"cara-private-{n}", at=at, owner=CARAS, private=True)
    for state in ("pending", "dismissed"):
        full(c, f"{state}-{n}", at=at, state=state)
        full(c, f"cara-{state}-{n}", at=at, state=state, owner=CARAS)
    saved(c, f"deleted-{n}", at=at)
    c.execute("INSERT INTO media_control(meeting_id,deleted_at) VALUES(?,?)", (f"deleted-{n}", AT))


def listed(api, token="ben-test", **query):
    r = api.get("/api/v2/meetings", params=query, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def ids(answer):
    return [row["id"] for row in answer["meetings"]]


# What each reader's list holds of one `batch`, by id within its day. Ana owns the company: she may open every live
# meeting, but the ones nobody shared with her are not in her shared list.
HOLDS = {
    ("ben-test", "live"): ["cara", "invited", "own", "own-private"],
    ("ben-test", "shared"): ["cara", "invited"],
    ("ben-test", "pending"): ["pending"],
    ("ben-test", "dismissed"): ["dismissed"],
    ("cara-test", "live"): ["cara", "cara-private", "invited", "own"],
    ("cara-test", "shared"): ["own"],
    ("cara-test", "pending"): ["cara-pending"],
    ("cara-test", "dismissed"): ["cara-dismissed"],
    ("ana-test", "live"): ["cara", "cara-private", "invited", "own", "own-private"],
    ("ana-test", "shared"): ["cara", "own"],
    ("ana-test", "pending"): [],
    ("ana-test", "dismissed"): [],
}


def test_every_review_list_gives_each_meeting_as_its_page_does(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        for n in range(2):
            batch(c, n)
    for (token, review), kinds in HOLDS.items():
        answer = listed(api, token, review=review)
        want = sorted(f"{kind}-0" for kind in kinds) + sorted(f"{kind}-1" for kind in kinds)
        assert ids(answer) == want, (token, review)
        who = store.settings.test_identities[token]
        with store.read_transaction() as c:
            pages = json.loads(encode([media.view(c, who, rid, auth=auth) for rid in want]))
        assert answer["meetings"] == pages, (token, review)
        assert answer["count"] == len(want)
        assert answer["pending_count"] == (0 if token == "ana-test" else 2)
        # The search keeps the matching ones, whatever their letters' case.
        found = [page for page in pages if "sync invited-1" in encode(page).casefold()]
        assert listed(api, token, review=review, q="SYNC Invited-1")["meetings"] == found, (token, review)
        assert len(found) == ("invited" in kinds)
    outbox = {row["id"]: row["outbox"]["task"] for row in listed(api)["meetings"]}["own-0"]
    assert outbox[0]["proposed_task_id"] and outbox[1]["result_ref"], "Ben reads both of his tasks"
    outbox = {row["id"]: row["outbox"]["task"] for row in listed(api, "cara-test")["meetings"]}["own-0"]
    assert outbox[0]["proposed_task_id"] and outbox[1]["result_ref"] is None, "Cara cannot follow his private one"


@pytest.mark.parametrize("review", ["live", "shared", "pending", "dismissed"])
def test_six_meetings_take_as_many_statements_as_two(api, review):
    # Two and then six of the one kind each list holds.
    owner, state = CARAS if review == "shared" else BENS, "live" if review == "shared" else review
    store = api.app.state.store
    counts = []
    for start, stop in ((0, 2), (2, 6)):
        with store.transaction() as c:
            for n in range(start, stop):
                full(c, f"m{n}", owner=owner, state=state)
        listed(api, review=review)  # what the server keeps between requests is read now
        answer, seen = traced(api, lambda: listed(api, review=review))
        assert ids(answer) == [f"m{n}" for n in range(stop)]
        counts.append(Counter(sql.partition(" IN (")[0][:120] for sql in seen))
    assert counts[1].total() == counts[0].total(), counts[1] - counts[0]


def test_a_shared_list_marks_the_turn_only_for_a_meeting_it_gives(api, monkeypatch):
    """The company owner may open a private Granola meeting, but her shared list says nothing of it."""
    store, auth = api.app.state.store, api.app.state.auth
    marked = []
    monkeypatch.setattr(visibility, "taint_assistant_turn", lambda c, who, *, source: marked.append(source))
    who = Identity(ANA, "owner", "ana@acme.example", attempt_id="run")

    def shared(who=who, review="shared"):
        request = SimpleNamespace(state=SimpleNamespace(identity=who))
        return ids(meeting_review.listing(request, SimpleNamespace(store=store, auth=auth), review, ""))

    with store.transaction() as c:
        saved(c, "private", source="granola", private=True)
        saved(c, "unowned", owner="", state="pending")
    assert shared() == [] and marked == []
    assert shared(review="live") == ["private"] and marked == ["granola"]
    with store.transaction() as c:
        saved(c, "team-1", source="granola")
        saved(c, "team-2", source="granola")
    assert shared() == ["team-1", "team-2"] and marked == ["granola"] * 2, "one mark a list"
    # A person with no email has no queue, not the meetings filed for nobody.
    assert shared(Identity(CARA, "human"), "pending") == []


def test_a_meetings_page_reads_its_control_row_once(api):
    with api.app.state.store.transaction() as c:
        batch(c, 0)

    def page(rid):
        return api.get("/api/v2/meetings/" + rid, headers=headers("ben-test"))

    response, seen = traced(api, lambda: page("own-0"))
    body = response.json()
    assert body.pop("transcript_sources") == []
    assert body == next(row for row in listed(api)["meetings"] if row["id"] == "own-0")
    assert sum("FROM media_control" in sql for sql in seen) == 1
    for rid, status in (("deleted-0", 404), ("cara-pending-0", 404), ("cara-private-0", 403), ("none", 404)):
        assert page(rid).status_code == status, rid


def test_a_meetings_items_read_their_tasks_together_and_keep_each_readers_rules(api):
    store = api.app.state.store

    def items(token):
        r = api.get("/api/v2/meetings/m/items", headers=headers(token))
        assert r.status_code == 200, r.text
        return r.json()

    refs = {}
    counts = []
    for start, stop in ((0, 2), (2, 6)):
        with store.transaction() as c:
            if not start:
                saved(c, "m")
                item(c, "m", "stale", ref="no-such-task", at="2026-01-01")
                item(c, "m", "doc", section="doc")
            for n in range(start, stop):
                refs[f"m-{n}"] = shared, private = tasks(c, f"m-{n}")
                item(c, "m", f"{n}", proposed=shared, ref=private, at=f"2026-01-{11 + n}")
        for token, reads in (("ben-test", True), ("cara-test", False)):
            items(token)
            answer, seen = traced(api, lambda token=token: items(token))
            stale, *rows = answer["sections"]["task"]
            assert (stale["id"], stale["result_ref"]) == ("m-stale", None)
            assert {r["id"]: (r["proposed_task_id"], r["result_ref"]) for r in rows} == {
                key: (shared, private if reads else None) for key, (shared, private) in refs.items()
            }, token
            assert [r["id"] for r in answer["sections"]["doc"]] == ["m-doc"]
            assert answer["counts"] == {"proposed": 1}
            counts.append(
                [
                    sum("FROM tasks " in sql and "WHERE id" in sql for sql in seen),
                    sum("FROM task_tags" in sql for sql in seen),
                ]
            )
    assert counts == [counts[0]] * 4 and counts[0][0] == 1, counts
