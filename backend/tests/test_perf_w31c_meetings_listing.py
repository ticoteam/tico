"""Wave 31C: the meetings list reads what all its meetings need together, in as many statements for six as for two, and
gives each exactly as its own page does; a meeting's page reads its control row once."""

import json
import sqlite3
from collections import Counter
from types import SimpleNamespace

import pytest

from backend import media, visibility
from backend import note_outcomes as N
from backend.auth import Identity
from backend.modules.channels.calls import meetings
from backend.store import H, encode
from backend.tests.helpers.api import headers
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN = "human:ana", "human:ben"
AT = "2026-01-10T10:00:00.000Z"


def saved(c, rid, at=AT, state="live", owner="ben@acme.example", **meta):
    meta = {"id": rid, "kind": "meeting", "title": "Sync " + rid, "owner": owner, "private": False, **meta}
    meetings.snapshot({**meta, "review_state": state}, transcript="Dana: We ship on Friday.", notes="Ship.", conn=c)
    c.execute("UPDATE meetings SET created_at=? WHERE id=?", (at, rid))


def full(c, n):
    """Ben's live meeting `m<n>` with everything the list shows of one: a task with a note, an OK asked of Ana, a
    follow-up Ben reads and one he does not; an outbox; the live meeting it came from."""
    rid = f"m{n}"
    saved(c, rid, at=f"2026-01-{20 - n // 2:02}T10:00:00.000Z")  # two meetings a day: a tie is read by id
    c.execute("INSERT INTO media_control(meeting_id,version) VALUES(?,3)", (rid,))
    parent = H.task_create(c, BEN, f"Review {rid}", "Details.", BEN, lint=False)["id"]
    H.task_ask(c, BEN, parent, ANA, "OK the plan?", kind="ok", seen_version=H.task(c, parent)["version"])
    c.execute("UPDATE tasks SET note='Read it;\n two questions.' WHERE id=?", (parent,))
    child = H.task_create(c, BEN, f"Follow up {rid}", "Details.", BEN, parent_id=parent, lint=False)["id"]
    hidden = H.task_create(c, ANA, f"Ana's own {rid}", "Details.", ANA, lint=False)["id"]
    c.execute(
        "INSERT INTO links(id,from_task_id,to_task_id,kind,created_at) VALUES(?,?,?,'handoff',?)",
        ("link-" + rid, parent, hidden, AT),
    )
    c.execute(
        "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,attachments,"
        "status,task_id,requested_at) VALUES(?,?,'Ben','ops','Look',?,'delivered',?,?)",
        (rid, BEN, json.dumps([{"name": "plan.pdf"}]), parent, AT),
    )
    c.executemany(
        "INSERT INTO meeting_items(id,meeting_id,section,text,status,created_by,proposed_task_id,result_ref,created_at,"
        "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [
            (f"{rid}-{key}", rid, section, key, status, BEN, proposed, ref, at, AT)
            for key, section, status, proposed, ref, at in (
                ("later", "task", "proposed", parent, None, "2026-01-02"),
                ("first", "task", "pushed", None, "no-such-task", "2026-01-01"),
                ("doc", "doc", "proposed", None, None, "2026-01-01"),
                ("dropped", "task", "dismissed", None, None, "2026-01-01"),
                ("old-kind", "question", "proposed", None, None, "2026-01-01"),
            )
        ],
    )
    c.executemany(
        "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,created_at,updated_at,started_at,"
        "imported_meeting_id,discarded_at) VALUES(?,?,'Sync','ended',15000,?,?,?,?,?)",
        [
            (f"{key}-{rid}", BEN, AT, AT, AT, rid, gone)
            for key, gone in (("binned", AT), ("live", None), ("next", None))
        ],
    )
    return parent, child


def others(c):
    """The meetings Ben's list of live ones leaves out."""
    saved(c, "skip-deleted")
    c.execute("INSERT INTO media_control(meeting_id,deleted_at) VALUES('skip-deleted',?)", (AT,))
    saved(c, "skip-pending", state="pending")
    saved(c, "skip-dismissed", state="dismissed")
    saved(c, "skip-pending-cara", state="pending", owner="cara@acme.example")
    saved(c, "skip-private-cara", owner="cara@acme.example", private=True)


def listed(api, token="ben-test", **query):
    r = api.get("/api/meetings", params=query, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def ids(rows):
    return [row["id"] for row in rows]


def test_the_list_gives_each_meeting_as_its_page_does_in_a_fixed_number_of_statements(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        others(c)
        parent, child = [full(c, n) for n in range(2)][0]
    listed(api)  # what the server keeps between requests is read now
    two, few = traced(api, lambda: listed(api))
    assert ids(two) == ["m0", "m1"]
    with store.transaction() as c:
        for n in range(2, 6):
            full(c, n)
    listed(api)
    six, many = traced(api, lambda: listed(api))
    assert ids(six) == ["m0", "m1", "m2", "m3", "m4", "m5"]

    kinds = [Counter(sql.partition(" IN (")[0][:120] for sql in seen) for seen in (few, many)]
    assert len(many) == len(few), kinds[1] - kinds[0]
    for read in (
        "FROM meetings ",
        "media_control",
        "FROM meeting_deliveries",
        "FROM meeting_items",
        "imported_meeting_id IN",
        "SELECT * FROM tasks WHERE id IN",
        "FROM links WHERE from_task_id IN",
    ):
        assert sum(read in sql for sql in many) == 1, read
    assert not [sql for sql in many if "skip-" in sql], "a meeting the list leaves out is read no further"

    who = store.settings.test_identities["ben-test"]
    with store.read_transaction() as c:
        assert six == json.loads(encode([media.view(c, who, f"m{n}", auth=auth) for n in range(6)]))
    first = six[0]
    assert (first["version"], first["live_meeting_id"], first["can_edit"]) == (3, "live-m0", True)
    assert first["delivery"]["attachments"] == [{"name": "plan.pdf"}]
    assert first["sent"] == {"task": parent, "bot": "ops", "sent_by": BEN}
    assert first["outbox"] == {
        "doc": [{"id": "m0-doc", "text": "doc", "status": "proposed", "result_ref": None, "proposed_task_id": None}],
        "task": [
            {"id": "m0-first", "text": "first", "status": "pushed", "result_ref": None, "proposed_task_id": None},
            {"id": "m0-later", "text": "later", "status": "proposed", "result_ref": None, "proposed_task_id": parent},
        ],
        "feature": [],
    }
    assert first["outcome"]["summary"] == "Read it; two questions."
    assert [t["id"] for t in first["outcome"]["tasks"]] == [child]


def test_each_state_and_search_lists_the_meetings_it_did(api):
    with api.app.state.store.transaction() as c:
        others(c)
        saved(c, "zebra", title="Zebra crossing")
        saved(c, "plain")
    assert ids(listed(api)) == ["plain", "zebra"]
    assert ids(listed(api, q="ZEBRA c")) == ["zebra"]
    assert listed(api, q="nothing says this") == []
    # Pending and dismissed ones are their filer's alone, the company's owner included.
    assert ids(listed(api, review="pending")) == ["skip-pending"]
    assert ids(listed(api, review="dismissed")) == ["skip-dismissed"]
    assert ids(listed(api, "cara-test", review="pending")) == ["skip-pending-cara"]
    assert listed(api, "ana-test", review="pending") == listed(api, "ana-test", review="dismissed") == []
    # A private one is its filer's and the company owner's.
    assert ids(listed(api, "cara-test")) == ids(listed(api, "ana-test")) == ["plain", "skip-private-cara", "zebra"]


def test_a_meetings_page_reads_its_control_row_once(api):
    with api.app.state.store.transaction() as c:
        full(c, 0)
        others(c)
    response, seen = traced(api, lambda: api.get("/api/meetings/m0", headers=headers("ben-test")))
    page = response.json()
    assert page.pop("transcript_sources") == [] and page == listed(api)[0]
    assert sum("FROM media_control" in sql for sql in seen) == 1
    for rid, status in (("skip-deleted", 404), ("skip-pending-cara", 404), ("skip-private-cara", 403), ("none", 404)):
        assert api.get("/api/meetings/" + rid, headers=headers("ben-test")).status_code == status, rid


def test_an_assistant_turn_that_lists_granola_meetings_is_marked_once(api, monkeypatch):
    """Each mark takes the write lock, and the list's snapshot would not see the one before it."""
    store, auth = api.app.state.store, api.app.state.auth
    marked = []
    monkeypatch.setattr(visibility, "taint_assistant_turn", lambda c, who, *, source: marked.append(source))

    def listing(attempt):
        who = Identity(BEN, "human", "ben@acme.example", attempt_id=attempt)
        request = SimpleNamespace(state=SimpleNamespace(identity=who))
        return ids(media.listing(request, SimpleNamespace(store=store, auth=auth), "", "live"))

    with store.transaction() as c:
        saved(c, "zoom", source="zoom")
    assert listing("run") == ["zoom"] and marked == []
    with store.transaction() as c:
        saved(c, "granola-1", source="granola")
        saved(c, "granola-2", source="granola")
    assert listing("") == ["granola-1", "granola-2", "zoom"] and marked == []
    assert listing("run") == ["granola-1", "granola-2", "zoom"] and marked == ["granola"]


@pytest.fixture
def notes(monkeypatch):
    """Tasks notes were sent to, and what `outcomes` asked `task_waits` for."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id,title,status,owner_id,requester_id,note,updated_at,created_at)")
    conn.execute("CREATE TABLE links (from_task_id,to_task_id)")
    conn.executemany(
        "INSERT INTO tasks VALUES (?,?,?,?,?,?,'today',?)",
        [
            ("asked", "Asked", "open", "bot:ops", BEN, "Never shown.", "1"),
            ("plain", "Plain", "open", "bot:ops", BEN, "See [the  plan](https://acme.example)\nnow.\n\nMore.", "1"),
            ("long", "Long", "open", "bot:ops", BEN, "word " * 100, "1"),
            ("empty", "Empty", "open", "bot:ops", BEN, None, "1"),
            ("done", "Done", "done", "bot:ops", BEN, "", "1"),
            ("closed", "Closed", "closed", "bot:ops", BEN, "", "1"),
            ("anas", "Ana's", "open", ANA, ANA, "Ana's words.", "1"),
            ("child-done", "Second", "done", BEN, ANA, "", "3"),
            ("child-open", "First", "open", ANA, BEN, "", "2"),
        ],
    )
    conn.executemany(
        "INSERT INTO links VALUES (?,?)",
        [("done", child) for child in ("child-done", "child-done", "child-open", "anas")] + [("closed", "child-done")],
    )
    asked = []

    def task_waits(_conn, task_ids):
        asked.append(sorted(task_ids))
        waits = {
            "asked": [SimpleNamespace(ask=True, line="Ana's OK of [the plan](#/p)")],
            "plain": [SimpleNamespace(ask=False, line="Its own work")],
        }
        return {tid: waits.get(tid, []) for tid in task_ids}

    monkeypatch.setattr(N.H, "task_waits", task_waits)
    yield conn, asked
    conn.close()


def test_outcomes_of_many_notes_are_each_ones_own(notes):
    conn, asked = notes
    unsent = [
        {},
        {"delivery": {"status": "pending", "destination": "ops"}},
        {"delivery": {"status": "error", "destination": "ops"}},
        {"sent": {"slug": "ops"}},
    ]
    names = ["no-such-task", "anas", "asked", "plain", "long", "empty", "done", "closed"]
    records = [*unsent, *({"delivery": {"task_id": name, "destination": "ops"}} for name in names)]
    found = N.outcomes(conn, records, BEN)
    assert asked == [["asked", "empty", "long", "plain"]], "one read of every open task's waits, readable ones only"
    assert [(o["status"], o["summary"], o["bot"]) for o in found] == [
        ("not_sent", "Not sent to a bot yet.", None),
        ("pending", "Processing and delivery are pending.", "ops"),
        ("error", "Delivery failed. Retry sending this note.", "ops"),
        ("sent", "Sent; no linked task outcome is available.", "ops"),
        ("sent", "Sent; the task outcome is unavailable to this account.", "ops"),
        ("sent", "Sent; the task outcome is unavailable to this account.", "ops"),
        ("open", "Ana's OK of the plan", "ops"),
        ("open", "See the plan now.", "ops"),
        ("open", " ".join(["word"] * 59) + "…", "ops"),
        ("open", "Delivered; awaiting review.", "ops"),
        ("done", "Review completed; no outcome summary was recorded.", "ops"),
        ("closed", "Review closed; no outcome summary was recorded.", "ops"),
    ]
    done, closed = found[-2:]
    assert done["tasks"] == [
        {"id": "child-open", "title": "First", "status": "open"},
        {"id": "child-done", "title": "Second", "status": "done"},
    ], "oldest first, linked twice but listed once, Ana's own left out"
    assert (done["followups"], done["completed_followups"], done["open_followups"]) == (2, 1, 1)
    assert [t["id"] for t in closed["tasks"]] == ["child-done"]
    assert "tasks" not in found[5] and N.outcomes(conn, [records[5]], "", owner=True)[0]["summary"] == "Ana's words."
    assert [N.outcome(conn, record, BEN) for record in records] == found
    assert N.outcomes(conn, [], BEN) == []
