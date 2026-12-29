"""Wave 26B: a task list walks only the ancestry it needs, a task's own view reads nothing it was handed, and what a
whole row shows as stored (requesters, roles, files, routine, origin, filer) is read once for a round of streams."""

import json
from contextlib import contextmanager

import pytest

from backend import events as E
from backend import task_engine as T
from backend import task_list_routes, views
from backend.auth import Identity
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import unrelated_task_managers
from backend.tests.helpers.page_requirement import _page

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
STAGES = ({"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},)
AT = "2026-12-01T10:00:00.000Z"
PARENTS = "SELECT from_task,to_task FROM task_relations"
TAGS = "WHERE task_tags.task_id IN"
PARTS = "WITH RECURSIVE edges(parent,child)"  # what is below a task: its summary, and its parts from it
# A part of each shared statement that no other read of a list has.
SHARED = {
    "requesters": "min(nullif(organization",
    "roles": "SELECT task_id, role, actor FROM task_roles",
    "routine": "SELECT task_id,schedule_id FROM schedule_occurrences",
    "files": "SELECT a.task_id,b.id,b.name,b.size,b.content_type FROM task_assets",
    "origin": "SELECT target,detail FROM events WHERE actor=",
    "filer": "SELECT target, actor, detail FROM events WHERE action='task.create'",
}


@contextmanager
def _statements(c):
    """The statements run in the block. Setting the trace starts the read cache again, so it holds a whole round."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _count(seen, part):
    return sum(part in statement for statement in seen)


def _company(c):
    X.bot(c, "writer")
    X.pipeline(c, "eng", "Engineering", STAGES, manager=X.ANA)
    unrelated_task_managers(c)


def _task(c, title, parent=None, asked_by=None, private=False):
    tid = X.new_task(c, X.ANA, title, "eng", assignee="bot:writer", parent=parent)["id"]
    if asked_by:
        c.execute("UPDATE tasks SET requester_id=? WHERE id=?", (asked_by, tid))
    if private:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (tid,))
    return tid


def _rows(c, *ids):
    return [dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()) for tid in ids]


def test_a_list_walks_the_ancestry_only_of_tasks_no_person_asked_for(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        _company(c)
        root = _task(c, "Launch")
        people = [root, _task(c, "Book the room", parent=root)]
        middle = _task(c, "Draft", parent=root, asked_by="bot:writer")
        hidden = _task(c, "Reorganize", private=True)
        bots = [
            _task(c, "Check the draft", parent=middle, asked_by="bot:writer"),
            _task(c, "Check the plan", parent=hidden, asked_by="bot:writer"),
            _task(c, "Tidy up", asked_by="bot:writer"),
        ]

    def origins(who, ids, prime):
        """(each task's person, the statements priming ran, the statements the answers then ran)"""
        with store.read_transaction() as c:
            visible, rows = auth.task_sql(c, who), _rows(c, *ids)
            with _statements(c) as seen:
                if prime:
                    views.prime_list_origins(c, visible, rows)
                primed = list(seen)
                seen.clear()
                return [views.person_origin(c, row, visible, who.actor) for row in rows], primed, list(seen)

    found, primed, after = origins(ANA, people, True)
    assert (found, primed, after) == (["human:ana"] * 2, [], []), "a person asked for each: nothing to walk"

    for who, expected in ((ANA, ["human:ana", "human:ana", None]), (CARA, ["human:ana", None, None])):
        found, primed, after = origins(who, people + bots, True)
        assert found == ["human:ana"] * 2 + expected == origins(who, people + bots, False)[0]
        walks = [statement for statement in primed if PARENTS in statement]
        assert len(walks) == 3, "a query a level: the bots' tasks, those above them, and the top"
        assert people[1] not in "".join(walks), "a task a person asked for is not walked"
        assert after == [], "priming read all the answers need"


def _view_one(api, row, **more):
    """(the task's own view for Ana, the statements it ran), in a snapshot of its own."""
    store, auth = api.app.state.store, api.app.state.auth
    task_view = task_list_routes.readers(auth)[1]
    with store.read_transaction() as c, _statements(c) as seen:
        shown = task_view(row, c, visible_sql=auth.task_sql(c, ANA), who=ANA, **more)
        return json.loads(json.dumps(shown)), list(seen)


def test_a_view_reads_tags_only_for_a_row_without_them(api):
    store = api.app.state.store
    with store.transaction() as c:
        _company(c)
        tid = _task(c, "Plan")
        H._set_task_tags(c, X.ANA, tid, ["urgent"])
    with store.read() as c:
        whole, bare = H.task(c, tid), H.task_untagged(c, tid)
    assert "tags" in whole and "tags" not in bare
    shown, seen = _view_one(api, whole)
    assert _count(seen, TAGS) == 0 and shown["labels"] == ["urgent"]
    again, seen = _view_one(api, bare)
    assert _count(seen, TAGS) == 1 and again == shown


def test_a_view_told_there_are_no_sub_tasks_counts_none(api):
    store = api.app.state.store
    with store.transaction() as c:
        _company(c)
        parent = _task(c, "Launch")
        alone, done = _task(c, "Book the room", parent=parent), _task(c, "Pick a date", parent=parent)
        T.move(c, done, "eng-done", X.ANA, why="Picked")
    with store.read() as c:
        parent, alone = H.task(c, parent), H.task(c, alone)
    for known in (None, True):
        shown, seen = _view_one(api, dict(parent), has_children=known)
        assert _count(seen, PARTS) == 1 and shown["parts"] == {"total": 2, "done": 1}
    asked, seen = _view_one(api, dict(alone))
    assert _count(seen, PARTS) == 0 and asked["parts"] == {"total": 0, "done": 0}  # the view finds it has none
    told, seen = _view_one(api, dict(alone), has_children=False)
    assert _count(seen, PARTS) == 0 and told == asked


@pytest.fixture
def board(api):
    """A task with each stored part a whole row shows, one of its files named for a page only Ana may open; a private
    task only Ana reads, with a role and a file; and a task with none of them."""
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        _company(c)
        ids = {"main": _task(c, "Main"), "secret": _task(c, "Secret", private=True), "plain": _task(c, "Plain")}
        main, secret = ids["main"], ids["secret"]
        page, _version = _page(c, store)
        c.execute(
            "INSERT INTO pages(file_id,audience,created_at,updated_at) VALUES(?,?,?,?)",
            (page, json.dumps({"people": ["ana"]}), AT, AT),
        )
        for n, (tid, name) in enumerate(((main, "brief.pdf"), (main, "/files/" + page), (secret, "salaries.pdf"))):
            c.execute(
                "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,?,?,10,?,?,?)",
                (f"blob-{n}", X.ANA, f"{n}" * 64, name, "application/pdf", AT),
            )
            c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", (tid, f"blob-{n}"))
        for tid, role, actor in ((main, "reviewer", "human:ben"), (main, "qa", "bot:writer"), (secret, "qa", X.ANA)):
            c.execute(
                "INSERT INTO task_roles(task_id,role,actor,added_by,created_at) VALUES(?,?,?,?,?)",
                (tid, role, actor, X.ANA, AT),
            )
        c.execute("INSERT INTO schedules(id,bot,title) VALUES('weekly','writer','Weekly')")
        c.execute(
            "INSERT INTO schedule_occurrences(schedule_id,occurrence,task_id,outcome) VALUES('weekly',?,?,'opened')",
            (AT, main),
        )
        c.execute(
            "INSERT INTO task_requesters(id,task_id,name,organization,source,important,token_hash,created_at) "
            "VALUES('asker',?,'Dana','Acme','form',1,'hash',?)",
            (main, AT),
        )
        H.event(c, H.TICO_ACTOR, "task.origin", main, {"bot": "bot:writer"})
        H.event(c, H.TICO_ACTOR, "task.create", main, {"source": "check-health"})
    return ids


def _whole(api, c, who):
    """{task id: row} of every task `who` may read, as their stream builds a new task's row."""
    auth = api.app.state.auth
    visible = auth.task_sql(c, who)
    rows = [dict(r) for r in c.execute(f"SELECT * FROM tasks WHERE pipeline_id='eng' AND ({visible})")]
    task_views = task_list_routes.readers(auth)[2]
    return {row["id"]: row for row in task_views(rows, c, who, visible, brief=False)}


def _round(api, people, spoil=False):
    """These people's whole rows read in one snapshot, and for each shared read how often each person's turn ran it.
    With `spoil`, each caller then changes what it was given."""
    answers, counts = [], {name: [] for name in SHARED}
    with api.app.state.store.read_transaction() as c, _statements(c) as seen:
        for who in people:
            E._between_viewers(c)
            seen.clear()
            shown = _whole(api, c, who)
            for name, ran in counts.items():
                ran.append(_count(seen, SHARED[name]))
            answers.append(json.dumps(shown))
            for row in shown.values() if spoil else ():
                for part in (*row["attachments"], *row["roles"].values(), row["attachments"], row["roles"]):
                    part.clear()
                row.update(requester_count=99, organization="Changed", filer="changed", routine_id="changed")
    return answers, counts


def test_a_rounds_streams_read_a_whole_rows_stored_parts_once_and_each_is_shown_only_their_own(api, board, monkeypatch):
    people = [ANA, CARA, ANA, BEN]
    alone = [_round(api, [who])[0][0] for who in people]
    shared, counts = _round(api, people, spoil=True)
    assert counts == {name: [1, 0, 0, 0] for name in SHARED}
    assert shared == alone, "the same bytes as each person's own read, whatever the readers before did to theirs"

    ana, cara = json.loads(shared[0]), json.loads(shared[1])
    main = ana[board["main"]]
    assert main["roles"] == {"reviewer": ["human:ben"], "qa": ["bot:writer"]}
    assert (main["routine_id"], main["origin_actor"], main["filer"]) == ("weekly", "bot:writer", "check-health")
    assert (main["requester_count"], main["external_requesters"], main["organization"]) == (1, 1, "Acme")
    assert sorted(file["id"] for file in main["attachments"]) == ["blob-0", "blob-1"]
    plain = ana[board["plain"]]
    assert (plain["roles"], plain["attachments"], plain["origin_actor"], plain["requester_count"]) == ({}, [], None, 0)
    assert "routine_id" not in plain and "filer" not in plain

    # Cara's stream follows Ana's in the same snapshot: neither the private task nor the page's file reaches it.
    assert board["secret"] in ana and board["secret"] not in cara
    assert "salaries.pdf" in shared[0] and "salaries.pdf" not in shared[1]
    files = cara[board["main"]]["attachments"]
    assert [file.get("name") for file in files if not file.get("removed")] == ["brief.pdf"]
    assert len(files) == 2 and "blob-1" not in shared[1]

    # With none of it kept between streams, each person's turn reads each part again.
    monkeypatch.setattr(E, "_NEUTRAL_VALUES", E._NEUTRAL_VALUES - {"task_whole_neutral"})
    again, before = _round(api, people)
    assert before == {name: [1, 1, 1, 1] for name in SHARED} and again == alone


def test_a_reader_who_comes_first_hides_nothing_from_the_next(api, board):
    """Cara's turn first: only the private task's parts are read for Ana, and what Cara was refused is still Ana's."""
    (cara, ana), counts = _round(api, [CARA, ANA], spoil=True)
    assert counts == {name: [1, 1] for name in SHARED}
    assert "blob-1" not in cara and board["secret"] not in cara
    assert ana == _round(api, [ANA])[0][0] and "blob-1" in ana and "salaries.pdf" in ana


def test_a_write_in_the_same_transaction_is_seen(api, board):
    with api.app.state.store.transaction() as c:
        assert _whole(api, c, ANA)[board["plain"]]["roles"] == {}
        c.execute(
            "INSERT INTO task_roles(task_id,role,actor,added_by,created_at) VALUES(?,'qa','human:ben',?,?)",
            (board["plain"], X.ANA, AT),
        )
        assert _whole(api, c, ANA)[board["plain"]]["roles"] == {"qa": ["human:ben"]}
