"""Statement budgets and privacy boundaries for task references and live streams."""

import json

import pytest

from backend import counsel, events, relationship_runs, row_clock, threads, waiting_on
from backend import task_privacy as privacy
from backend.auth import bot_identity
from backend.store import H
from backend.tests.helpers.api import setup_attempt, unrelated_task_managers
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.thread_events import cursor, new_thread, read_as, say, who

ANA, CARA = "human:ana", "human:cara"
TASK_BATCH = "SELECT id,private,owner_id,requester_id,assignee_id,readers,live_meeting_id FROM tasks WHERE id IN ("
MESSAGE_BATCH = "SELECT * FROM messages WHERE id IN ("


@pytest.fixture
def tasks(api):
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        public = H.task_create(c, ANA, "Launch", "Plan", ANA, private=False, lint=False)["id"]
        secret = H.task_create(c, ANA, "Terms", "Budget", ANA, private=True, lint=False)["id"]
    return public, secret


def test_noisy_references_and_privacy_checks_need_no_task_batches(api, tasks):
    public, secret = tasks
    counts = []
    for check in ("references", "private_tasks", "readable"):
        with api.app.state.store.read_transaction() as c, measuring([]) as seen:
            c.set_trace_callback(recorder(seen))
            for i in range(24):
                noise = f"attempt-{i}"
                if check == "references":
                    payload = {"kind": "delta", "payload": json.dumps(["assistant", noise, f"/tasks/{public}"])}
                    assert privacy.references(c, [payload, {"id": "task:" + secret}]) == {public, secret}
                elif check == "private_tasks":
                    assert privacy.private_tasks(c, [noise, public, secret]) == {noise, secret}
                else:
                    assert privacy.readable(c, ANA, [secret, public])
                    assert privacy.readable(c, CARA, [public])
                    assert not privacy.readable(c, CARA, [secret])
                    assert not privacy.readable(c, ANA, [noise])
            counts.append(sum(s.startswith(TASK_BATCH) for s in seen))
    print(f"Task batches for references, private_tasks and readable: {counts}")
    assert counts == [0, 0, 0]


def test_chat_link_to_a_public_task_needs_no_party_lookup(api, tasks):
    public, _ = tasks
    room = new_thread(api)["id"]
    refs = {"link": f"#/task/{public}"}
    message = {"conversation_id": room, "refs": refs}
    with api.app.state.store.read_transaction() as c, measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        row_clock.refs(c)
        row_clock.parties(c)
        seen.clear()
        privacy._prime_message_sources(c, [message], [refs])
        assert privacy.references(c, refs) == {public}
        assert not [sql for sql in seen if "FROM tasks " in sql or sql.endswith("FROM tasks")]


def test_slim_rows_supply_real_public_parties_and_page_copies_still_deny(api, tasks, monkeypatch):
    public, _ = tasks
    with api.app.state.store.read_transaction() as c, measuring([]) as seen:
        c.set_trace_callback(recorder(seen))
        row = c.execute("SELECT * FROM tasks WHERE id=?", (public,)).fetchone()
        waiting_on.prime_slim_tasks(c, [row])
        assert privacy._task_rows(c, [public])[public]["owner_id"] == ANA
        assert not any(s.startswith(TASK_BATCH) for s in seen)
    copied = {"task_id": public, "removed": False, "page": {"state": "deleted"}}
    monkeypatch.setattr(counsel, "page_copies", lambda c: {public: copied})
    with api.app.state.store.read_transaction() as c:
        assert not privacy.readable(c, ANA, [public])


def test_writer_sees_its_changes_and_rollback_cannot_seed_a_later_clock(api, tasks):
    public, secret = tasks
    store = api.app.state.store
    with store.read_transaction() as c:
        assert privacy.references(c, [public, "temporary"]) == {public}
        assert privacy.readable(c, CARA, [public])
    with pytest.raises(RuntimeError, match="discard"), store.transaction() as c:
        assert privacy.readable(c, CARA, [public])
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (public,))
        c.execute("UPDATE tasks SET id='temporary' WHERE id=?", (secret,))
        assert not privacy.readable(c, CARA, [public])
        assert privacy.references(c, [secret, "temporary"]) == {"temporary"}
        assert privacy.private_tasks(c, [public, secret]) == {public, secret}
        raise RuntimeError("discard")
    with store.transaction() as c:
        c.execute("UPDATE tasks SET id='committed' WHERE id=?", (secret,))
        c.execute("UPDATE tasks SET readers=? WHERE id='committed'", (json.dumps([CARA]),))
    with store.read_transaction() as c:
        assert privacy.references(c, [secret, "temporary", "committed"]) == {"committed"}
        assert privacy.readable(c, CARA, [public, "committed"])


def test_relationship_runs_keep_entity_and_sponsor_gates_on_public_and_private_tasks(api, tasks, monkeypatch):
    public, _ = tasks
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE tasks SET entity_id='north' WHERE id IN (?,?)", tasks)
    monkeypatch.setattr(relationship_runs, "claimable", lambda *args: True)
    monkeypatch.setattr(relationship_runs, "scope", lambda c, aid: relationship_runs.Scope(aid, "", "", CARA))
    with store.read_transaction() as c:
        assert privacy.readable(c, ANA, tasks)
        assert not privacy.readable(c, relationship_runs.ACTOR, [public])
        for entity, allowed in (("north", True), ("south", False)):
            actor = H.run_principal(relationship_runs.ACTOR, entity)
            for tid in tasks:
                row = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
                expected = H.task_private_readable(c, actor, row)
                assert expected == (allowed and tid == public)
                assert privacy.readable(c, actor, [tid]) == expected
                assert privacy.readable(c, (ANA, actor), [tid]) == expected


def test_round_reuses_stored_messages_but_each_viewer_gets_only_their_events(api, tasks):
    _, secret = tasks
    store, auth = api.app.state.store, api.app.state.auth
    room = new_thread(api, members=(CARA,))["id"]
    after = cursor(api)
    common = say(api, room, "Shared notes")["id"]
    hidden = say(api, room, "Confidential terms")["id"]
    with store.transaction() as c:
        c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": secret}), hidden))
    people = [who(api, token) for token in ("ana-test", "cara-test", "eve-test")]
    shared, seen = events.Hydrated(), []
    topics = ("messages", "threads")

    def step(person):
        def poll(c, snapshot, at):
            if not seen:
                c.set_trace_callback(recorder(seen))
            return events.read_in(c, snapshot, auth, person, at, topics=topics, shared=shared)[0]

        return poll

    with measuring(seen):
        jobs = [events._Poll(lambda: None, step(person), after, ()) for person in people]
        events.Rounds(store)._round(jobs)
    sent = [job.future.result() for job in jobs]
    assert sent == [read_as(api, person, after, topics) for person in people]
    assert [{d["id"] for _, topic, d in rows if topic == "messages"} for rows in sent] == [
        {common, hidden},
        {common},
        set(),
    ]
    assert all(secret not in str(rows) and "Confidential terms" not in str(rows) for rows in sent[1:])
    assert room not in str(sent[2])
    batches = sum(s.startswith(MESSAGE_BATCH) for s in seen)
    singles = sum(s.startswith("SELECT * FROM messages WHERE id=") for s in seen)
    print(f"Round message batches and single reads: {batches}, {singles}")
    assert (batches, singles) == (1, 0)


def test_messages_only_round_reuses_hydrated_ordinary_messages_without_rereading_them(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.read_transaction() as c:
        bot = bot_identity(c, H.bot_actor(H.resolve_bot(c, "inbox")["id"]))
    room = new_thread(api, members=("human:ben", bot.actor))["id"]
    after = cursor(api)
    mid = say(api, room, "Shared notes")["id"]
    shared = events.Hydrated()

    def read_round(viewer):
        def poll(c, snapshot, at):
            return events.read_in(c, snapshot, auth, viewer, at, topics=("messages",), shared=shared)[0]

        job = events._Poll(lambda: None, poll, after, ())
        events.Rounds(store)._round([job])
        return job.future.result()

    member = who(api, "ben-test")
    first = read_round(member)
    assert [data["id"] for _, _, data in first] == [mid]
    # Human viewers still check for migrated Home history once per snapshot.
    for viewer, expected_reads in ((bot, []), (member, [threads.LEGACY_HOMES_SQL])):
        second, seen = traced(api, lambda viewer=viewer: read_round(viewer))
        assert second == first
        reads = [sql for sql in seen if "FROM messages" in sql or "JOIN messages" in sql]
        assert reads == expected_reads


def test_hydrated_old_change_cannot_overwrite_current_message_privacy(api, tasks):
    _, secret = tasks
    store = api.app.state.store
    room = new_thread(api, members=(CARA,))["id"]
    mid = say(api, room, "Original")["id"]
    shared, changes = events.Hydrated(), [{"subject_id": mid, "seq": cursor(api)}]
    with store.read_transaction() as c:
        events._stored_messages(c, changes, shared)
    with store.transaction() as c:
        c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": secret}), mid))
    with store.read_transaction() as c:
        events._stored_messages(c, changes, shared)
        assert H.message(c, mid, include_deleted=True)["refs"]["task"] == secret
        assert not privacy.message_readable(c, CARA, H.message(c, mid))
    with store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), mid))
    with store.read_transaction() as c:
        events._stored_messages(c, changes, shared)
        events._between_viewers(c)
        assert H.message(c, mid) is None
        assert H.message(c, mid, include_deleted=True)["deleted_at"]


def test_run_outputs_prime_all_decoded_references_together(api, tasks, monkeypatch):
    public, secret = tasks
    _, _, attempt = setup_attempt(api)
    after = cursor(api)
    with api.app.state.store.transaction() as c:
        for i in range(8):
            payload = {"source": secret if i % 2 else public, "text": f"step-{i}"}
            c.execute(
                "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,'delta',?,?)",
                (attempt["id"], 1000 + i, json.dumps(payload), H.now()),
            )
    batches = []
    prime = privacy.prime_references

    def counted(c, values, tasks=()):
        values = list(values)
        batches.append(sum(isinstance(v, dict) and v.get("kind") == "delta" for v in values))
        return prime(c, values, tasks)

    monkeypatch.setattr(privacy, "prime_references", counted)
    rows, seen = traced(api, lambda: read_as(api, who(api, "ana-test"), after, ("runs",)))
    queries = sum(s.startswith(TASK_BATCH) for s in seen)
    print(f"Run output task batches: {queries}")
    assert len([d for _, _, d in rows if "output" in d]) == 8
    assert queries == 0
    assert [n for n in batches if n] == [8]
