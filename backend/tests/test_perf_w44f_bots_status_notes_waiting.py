"""A bot's status rows look up asks on its open tasks alone, and the waiting notes list reads its sources together:
what each reader is shown stays the same. Fictional company only."""

import json

from backend import task_engine as E
from backend import task_privacy as privacy
from backend import threads
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.thread_seed import members_thread


def _leave_ask_open(c, task_id):
    """Puts the closed task's unanswered ask on its current visit, where the asks lookup would still find it."""
    c.execute(
        "UPDATE requirements SET withdrawn_at=NULL, visit_id=(SELECT id FROM visits WHERE task_id=? AND left_at IS NULL) "
        "WHERE person_id='human:ana' AND visit_id IN (SELECT id FROM visits WHERE task_id=?)",
        (task_id, task_id),
    )


def test_a_finished_private_task_hides_the_focus_and_its_old_asks_count_for_nothing(api):
    store = api.app.state.store
    ana, cara = (store.settings.test_identities[f"{who}-test"] for who in ("ana", "cara"))
    with store.transaction() as c:

        def task(title, requester, owner, private=True):
            return H.task_create(c, requester, title, "Do it.", owner, private=private, lint=False)["id"]

        own = task("Own notes", "bot:ops", "bot:ops")  # both parties: once in the rows, not twice
        shared = task("Vendor list", "human:ana", "bot:ops", private=False)
        secret = task("Acme acquisition", "human:ana", "bot:ops")
        asked = task("Look at this", "bot:ops", "human:ana")
        stale = task("Old offer", "human:ana", "bot:ops")
        old_own = task("Old own notes", "bot:ops", "bot:ops")
        old_asked = task("Old look", "bot:ops", "human:ana")
        old_public = task("Old vendor list", "human:ana", "bot:ops", private=False)
        for tid in (shared, secret, stale):
            version, shows = H.task(c, tid)["version"], X.shown(c)
            H.task_ask(c, "bot:ops", tid, "human:ana", "Spend $5?", kind="ok", shows=shows, seen_version=version)
        for tid in (stale, old_own, old_asked, old_public):
            E.move(c, tid, E.CLOSED, H.TICO_ACTOR, "Finished")
        _leave_ask_open(c, stale)
        H.status_set(c, H.TICO_ACTOR, "ops", state="idle", focus="Drafting the offer")

    live, finished = {own, shared, secret, asked}, {stale, old_own, old_asked}
    with store.read_transaction() as c:
        # What the asks lookup would still answer for the finished task: the rows below leave it out.
        assert c.execute(f"SELECT {privacy.STATUS_TASK_SELECT} FROM tasks WHERE id=?", (stale,)).fetchone()[
            "askers"
        ] == json.dumps(["bot:ops"])
        together = privacy.status_inputs(c, ["ops", "finance"])
        alone = privacy.status_tasks(c, "=?", ("bot:ops",) * 4)
        rows = together["ops"]["tasks"]
        assert sorted(row["id"] for row in rows) == sorted(row["id"] for row in alone) == sorted(live | finished)
        assert not {row["id"] for row in together["finance"]["tasks"]} & (live | finished | {old_public})
        askers = {row["id"]: row["askers"] for row in rows}
        assert {tid: askers[tid] for tid in finished} == dict.fromkeys(finished, "[]")
        assert {tid for tid in live if json.loads(askers[tid]) == ["bot:ops"]} == {shared, secret}

        stored = {**H.status(c, "ops"), "task_id": None, "open_tasks": 0, "needs_human": 0}
        for tasks in (rows, alone):
            seen = {who.actor: privacy.status(c, who, stored, tasks=tasks) for who in (ana, cara)}
            # ana: the two asks and the task filed for her. cara reads the shared task alone.
            assert (seen["human:ana"]["open_tasks"], seen["human:ana"]["needs_human"]) == (2, 3)
            assert (seen["human:cara"]["open_tasks"], seen["human:cara"]["needs_human"]) == (1, 1)
            assert seen["human:cara"]["focus"] == ""
        # The finished private tasks alone still keep the focus from who may not read them.
        only_finished = [row for row in rows if row["id"] in finished]
        assert privacy.status(c, cara, stored, tasks=only_finished)["focus"] == ""
        assert privacy.status(c, cara, stored, tasks=[row for row in rows if row["id"] == shared])["focus"]


def _note(c, message_id, body):
    note = H.note_create(c, "human:ana", "bot:ops", body)
    c.execute("UPDATE notes SET message_id=? WHERE id=?", (message_id, note["id"]))
    return note["id"]


def test_waiting_notes_come_newest_first_without_the_settled_and_cancelled_ones(api):
    with api.app.state.store.transaction() as c:
        ids = [
            H.note_create(c, "human:ana", f"bot:{bot}", f"Note {n}")["id"] for n, bot in enumerate(("ops", "cpo") * 4)
        ]
        for n, nid in enumerate(ids):
            # Two share a moment: the id decides between them.
            c.execute("UPDATE notes SET created_at=? WHERE id=?", (f"2026-12-01T10:00:0{n // 2}.000Z", nid))
        c.execute("UPDATE notes SET settled_at=? WHERE id=?", (H.now(), ids[2]))
        H.note_cancel(c, "human:ana", ids[5])
        order = [
            row[0]
            for row in sorted(
                c.execute("SELECT id,created_at FROM notes").fetchall(), key=lambda r: (r[1], r[0]), reverse=True
            )
        ]
    kept = [nid for nid in order if nid not in (ids[2], ids[5])]
    assert [n["id"] for n in get(api, "notes?waiting=true")["notes"]] == kept
    assert [n["id"] for n in get(api, "notes?waiting=true&limit=3")["notes"]] == kept[:3]
    assert [n["id"] for n in get(api, "notes?waiting=true&to=ops")["notes"]] == [n for n in kept if n in ids[::2]]
    assert [n["id"] for n in get(api, "notes")["notes"]] == order


def test_waiting_notes_from_plain_sources_are_read_together_and_restricted_ones_still_checked(api):
    """The recipient bot's check walks a source's refs and parent though the source is not restricted, so plain ones
    are read ahead too: left out, each would cost its own statements."""
    store = api.app.state.store
    thread = members_thread(api, members=("human:ana", "human:cara", "bot:ops"), title="Board prep")

    def plain_notes(count):
        with store.transaction() as c:
            for n in range(count):
                message = threads.post(c, "human:ana", thread, f"Plain {n}")["id"]
                c.execute("UPDATE messages SET refs='{}' WHERE id=?", (message,))
                _note(c, message, "Plain")
                reply = threads.post(c, "human:ana", thread, f"Reply {n}")["id"]
                parent = threads.post(c, "human:ana", thread, f"Parent {n}")["id"]
                c.execute("UPDATE messages SET refs='{}',in_reply_to=? WHERE id=?", (parent, reply))
                by_run = threads.post(c, "human:ana", thread, f"By run {n}")["id"]
                c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps({"by_run": H.new_id()}), by_run))
                for mid in (reply, by_run):
                    _note(c, mid, "Plain")
            marks = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT restricted FROM messages WHERE id IN (SELECT message_id FROM notes)"
                )
            ]
            assert marks == [0]

    plain_notes(1)
    get(api, "notes?waiting=true")  # the shared rows, read once for every snapshot after
    plain_notes(2)
    few, statements = traced(api, lambda: get(api, "notes?waiting=true"))
    assert len(few["notes"]) == 9
    plain_notes(5)
    many, more = traced(api, lambda: get(api, "notes?waiting=true"))
    assert len(many["notes"]) == 24
    assert len(more) <= len(statements), (len(more), len(statements))  # 15 more notes, no more statements

    # Restricted sources: one names a private task its recipient reads and cara does not, one a private task the
    # recipient bot itself does not read.
    with store.transaction() as c:
        ours = H.task_create(c, "human:ana", "Acme offer", "Private.", "bot:ops", private=True, lint=False)["id"]
        theirs = H.task_create(c, "human:ana", "Acme salaries", "Private.", "human:ana", private=True, lint=False)["id"]
        sources = [threads.post(c, "human:ana", thread, f"See {tid}")["id"] for tid in (ours, theirs)]
        for mid, tid in zip(sources, (ours, theirs), strict=True):
            c.execute("UPDATE messages SET refs=?,restricted=1 WHERE id=?", (json.dumps({"task": tid}), mid))
        readable, unreadable = (_note(c, mid, "Restricted") for mid in sources)
    shown = {
        token: {n["id"] for n in get(api, "notes?waiting=true", token)["notes"]} for token in ("ana-test", "cara-test")
    }
    assert readable in shown["ana-test"] and unreadable not in shown["ana-test"]
    assert len(shown["ana-test"]) == 25 and len(shown["cara-test"]) == 24
    assert not {readable, unreadable} & shown["cara-test"]
