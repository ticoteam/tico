"""Wave 42A: eliminate duplicate `messages WHERE id IN` and `tasks WHERE id IN` provenance re-reads."""

import json

from backend import task_privacy as privacy
from backend import thread_views, threads
from backend.store import H
from backend.tests.helpers.read_batches import privacy_parties  # noqa: F401 - fixture
from backend.tests.helpers.thread_api import new_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - fixture

ANA, BEN = "human:ana", "human:ben"


def _trace(c, fn):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return fn(), seen
    finally:
        c.set_trace_callback(None)


def _msg_in_queries(seen):
    return [s for s in seen if "FROM messages WHERE id IN (" in s]


def _task_in_queries(seen):
    return [s for s in seen if "FROM tasks WHERE id IN (" in s]


def test_reference_strings_ignores_prose_and_urls_but_keeps_links_and_ids():
    assert privacy.reference_strings("See /tasks/t-1 and #/task/t_2 for details") == {"t-1", "t_2"}
    assert privacy.reference_strings("https://tidy.tico.team/tasks/t-3") == {"t-3"}
    assert privacy.reference_strings("http://example.com/no-task") == set()
    assert privacy.reference_strings("x" * 257) == set()
    assert privacy.reference_strings("   ") == set()
    assert privacy.reference_strings("review") == {"review"}
    assert privacy.reference_strings("task:t-4") == {"t-4"}


def test_page_does_not_reread_its_own_messages_but_fetches_external_parents(api):
    room_plain = new_thread(api, title="Plain")["id"]
    p1 = say(api, room_plain, "First")["id"]
    p2 = say(api, room_plain, "Second")["id"]
    room = new_thread(api, title="Main")["id"]
    other = new_thread(api, title="Other")["id"]
    m1 = say(api, room, "First")["id"]
    m2 = say(api, room, "Second")["id"]
    ext = say(api, other, "External secret")["id"]
    m3 = say(api, room, "Reply to external")["id"]
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        secret = H.task_create(c, ANA, "Secret deal", "Terms.", ANA, private=True, lint=False)["id"]
        c.execute("UPDATE messages SET in_reply_to=? WHERE id=?", (p1, p2))
        c.execute("UPDATE messages SET in_reply_to=? WHERE id=?", (m1, m2))
        c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": secret}), ext))
        c.execute("UPDATE messages SET in_reply_to=?, restricted=1 WHERE id=?", (ext, m3))

    with store.read_transaction() as c:
        ana = auth.identity_for_actor(c, ANA)
        # Room with internal reply only (p2 -> p1 inside the same window): 0 message IN re-reads.
        res_no_ext, seen_no_ext = _trace(c, lambda: privacy.page(c, ana, room_plain, limit=10, auth=auth))
        assert [r["id"] for r in res_no_ext["messages"]] == [p1, p2]
        assert _msg_in_queries(seen_no_ext) == []

    # Full room including m3 (replies to external secret message): fetches ONLY ext, never re-reads m1/m2/m3.
    for actor_id, expected_ids in ((ANA, [m1, m2, m3]), (BEN, [m1, m2])):
        with store.read_transaction() as c:
            who = auth.identity_for_actor(c, actor_id)
            res, seen = _trace(c, lambda who=who: privacy.page(c, who, room, limit=10, auth=auth))
            assert [r["id"] for r in res["messages"]] == expected_ids
            in_qs = _msg_in_queries(seen)
            assert len(in_qs) == 1
            assert ext in in_qs[0]
            for own_id in (m1, m2, m3):
                assert own_id not in in_qs[0]


def test_prime_queued_and_job_count_skip_rereading_stored_messages(api):
    room = new_thread(api, title="Queue room")["id"]
    m1 = say(api, room, "Public ask")["id"]
    m2 = say(api, room, "Private ask")["id"]
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        pub = H.task_create(c, ANA, "Public task", "Body.", BEN, private=False, lint=False)["id"]
        priv = H.task_create(c, ANA, "Private task", "Body.", ANA, private=True, lint=False)["id"]
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps({"task": pub}), m1))
        c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": priv}), m2))
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES('j-pub',?,'ops','queued',?)",
            (m1, H.now()),
        )
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES('j-priv',?,'ops','queued',?)",
            (m2, H.now()),
        )

    with store.read_transaction() as c:
        queued_rows = c.execute(
            "SELECT j.id AS job_id, m.* FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE j.bot_id='ops' AND j.state='queued'"
        ).fetchall()
        _, seen_q = _trace(c, lambda: privacy.prime_queued(c, queued_rows))
        assert _msg_in_queries(seen_q) == []

    for actor_id, expected_count in ((ANA, 2), (BEN, 1)):
        with store.read_transaction() as c:
            who = auth.identity_for_actor(c, actor_id)
            count, seen_jc = _trace(c, lambda who=who: privacy.job_count(c, who, "ops"))
            assert count == expected_count
            assert _msg_in_queries(seen_jc) == []


def test_reply_quotes_primes_cache_so_restricted_quotes_are_not_reread(api):
    source = new_thread(api, title="Source")["id"]
    room = new_thread(api, title="Replies")["id"]
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        priv = H.task_create(c, ANA, "Private quote task", "Body.", ANA, private=True, lint=False)["id"]
        pub = H.task_create(c, ANA, "Public quote task", "Body.", BEN, private=False, lint=False)["id"]
        q_priv = threads.post(c, ANA, source, "Secret original")["id"]
        q_pub = threads.post(c, ANA, source, "Public original")["id"]
        carrier = threads.post(c, H.TICO_ACTOR, source, "Carried notice")["id"]
        c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": priv}), q_priv))
        c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": pub}), q_pub))
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps({"carries": q_pub}), carrier))
        a1 = threads.post(c, ANA, room, "Answering private")["id"]
        a2 = threads.post(c, ANA, room, "Answering carried")["id"]
        c.execute("UPDATE messages SET in_reply_to=? WHERE id=?", (q_priv, a1))
        c.execute("UPDATE messages SET in_reply_to=? WHERE id=?", (carrier, a2))

    for actor_id, can_see_priv in ((ANA, True), (BEN, False)):
        with store.read_transaction() as c:
            who = auth.identity_for_actor(c, actor_id)
            v = threads.viewer(auth, who)
            items = [
                {"id": a1, "conversation_id": room, "in_reply_to": q_priv, "refs": {}},
                {"id": a2, "conversation_id": room, "in_reply_to": carrier, "refs": {}},
            ]
            quotes, seen = _trace(c, lambda v=v, items=items: thread_views.reply_quotes(c, v, items))
            if can_see_priv:
                assert quotes[a1]["id"] == q_priv and quotes[a1]["excerpt"] == "Secret original"
            else:
                assert quotes[a1] == {"id": q_priv, "hidden": True}
            assert quotes[a2]["id"] == q_pub and quotes[a2]["excerpt"] == "Public original"
            # At most 2 messages IN queries: 1 for wanted targets (q_priv, carrier) + 1 for carried source (q_pub).
            # _prime_restricted -> prime_messages must NOT re-select q_priv or q_pub a second time.
            in_qs = _msg_in_queries(seen)
            assert len(in_qs) == 2, in_qs

    # Raw connection without read_cache still resolves quotes cleanly via fallback (never hides all quotes).
    raw = store.connect()
    try:
        who = auth.identity_for_actor(raw, ANA)
        v = threads.viewer(auth, who)
        items = [
            {"id": a1, "conversation_id": room, "in_reply_to": q_priv, "refs": {}},
            {"id": a2, "conversation_id": room, "in_reply_to": carrier, "refs": {}},
        ]
        raw_quotes = thread_views.reply_quotes(raw, v, items)
        assert raw_quotes[a1]["excerpt"] == "Secret original"
        assert raw_quotes[a2]["excerpt"] == "Public original"
    finally:
        raw.close()


def test_prime_messages_merges_about_and_ref_tasks_into_one_task_batch(api):
    store = api.app.state.store
    with store.transaction() as c:
        t_room = H.task_create(c, ANA, "Room task", "Body.", ANA, private=False, lint=False)
        t_ref = H.task_create(c, ANA, "Referenced task", "Body.", ANA, private=False, lint=False)
        msg_id = threads.post(c, ANA, t_room["conversation_id"], "Mentioning ref")["id"]
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps({"task_ref": t_ref["id"]}), msg_id))

    with store.read_transaction() as c:
        row = c.execute("SELECT * FROM messages WHERE id=?", (msg_id,)).fetchone()
        _, seen = _trace(c, lambda: privacy.prime_messages(c, [row], stored=True))
        assert _msg_in_queries(seen) == []
        task_qs = _task_in_queries(seen)
        assert len(task_qs) == 1, task_qs
        assert t_room["id"] in task_qs[0] and t_ref["id"] in task_qs[0]
