"""SQL work and visibility boundaries on a busy Inbox, Catch up, and the Threads sidebar."""

import json
from contextlib import contextmanager

from backend import inbox, inbox_rewrite, inbox_threads, inbox_tidy, thread_rail, threads
from backend.store import H
from backend.tests.helpers.api import get, put
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.thread_seed import hold, members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - fixture for actor ids

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"


@contextmanager
def work(c, label, *, max_steps=None):
    statements, steps = [], 0

    def tick():
        nonlocal steps
        steps += 100

    c.set_trace_callback(recorder(statements))
    c.set_progress_handler(tick, 100)
    try:
        with measuring(statements):
            yield statements
    finally:
        c.set_progress_handler(None, 0)
        c.set_trace_callback(None)
        print(f"{label} SQL={len(statements)} steps~{steps}")
    if max_steps is not None:
        assert steps <= max_steps, (label, steps)


def test_busy_thread_seeks_both_unread_streams_and_refills_after_private_rows(api, monkeypatch):
    store = api.app.state.store
    tid = members_thread(api, (ANA, BEN, "bot:ops"))
    with store.transaction() as c:
        old = threads.post(c, ANA, tid, "Already read")
        c.execute("UPDATE thread_followers SET last_read_seq=? WHERE actor=? AND thread_id=?", (old["seq"], BEN, tid))
        c.executemany(
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,'bot:ops','say','Status',?)",
            [(f"noise-{i}", tid, H.now()) for i in range(3000)],
        )
        for i in range(60):
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,'human:ana','say',?,?)",
                (f"post-{i}", tid, f"Update {i}", H.now()),
            )
            if i == 12:
                bot = threads.post(c, "bot:ops", tid, "@ben please check")
        c.execute("UPDATE message_deliveries SET thread_id=NULL WHERE message_id=?", (bot["id"],))
        c.execute("UPDATE messages SET withdrawn_at=? WHERE id='post-1'", (H.now(),))
        c.execute("UPDATE messages SET refs=? WHERE id='post-2'", (json.dumps({"import": True}),))
        c.execute("UPDATE messages SET deleted_at=? WHERE id='post-3'", (H.now(),))
        c.execute(
            "UPDATE messages SET restricted=1,legacy_audience='shared:nobody' WHERE id IN "
            "(SELECT id FROM messages WHERE id LIKE 'post-%' ORDER BY seq LIMIT 12)"
        )
    real = thread_rail._NewMessages._find_candidates
    sql = []

    def measured(self):
        with work(self.c, "busy candidates", max_steps=15000) as ran:
            real(self)
        sql.extend(ran)

    monkeypatch.setattr(thread_rail._NewMessages, "_find_candidates", measured)
    with store.read_transaction() as c:
        v = threads.actor_viewer(c, BEN)
        oracle = [
            dict(r)
            for r in c.execute(
                f"SELECT m.* FROM messages m WHERE m.conversation_id=? AND m.seq>? AND {threads.unread_message_sql()} ORDER BY m.seq",
                (tid, old["seq"], BEN, BEN),
            )
        ]
        readable = [m["id"] for m in oracle if threads.message_readable(c, v, m, thread_checked=True)]
        assert bot["id"] in readable and "post-0" not in readable
        page = [{"row": {"id": tid}, "attention": [], "unread": len(readable)}]
        batch = thread_rail._NewMessages(c, v, page)
        assert batch.cards[tid].first == [m["id"] for m in oracle[: batch.per]]
        shown, more, _ = batch.of(tid, 500000)
        assert [m["id"] for m in shown] == readable[: thread_rail.CATCH_UP_MESSAGES]
        assert more == len(readable) - len(shown)
        plan = [r[3] for query in sql for r in c.execute("EXPLAIN QUERY PLAN " + query)]
        assert not any("ROW_NUMBER" in q for q in sql)
        for index in ("messages_thread_seq", "messages_thread_human", "message_deliveries_recipient"):
            assert any("SEARCH" in p and index in p for p in plan), plan


def test_sparse_candidates_and_refill_skip_unrelated_delivery_history(api, monkeypatch):
    monkeypatch.setattr(threads, "MANY_DELIVERIES", 0)
    store = api.app.state.store
    other = members_thread(api, (BEN, "bot:ops"))
    tid = members_thread(api, (ANA, BEN, "bot:ops"))
    with store.transaction() as c:
        c.execute(
            "WITH RECURSIVE nums(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM nums WHERE n<25000) "
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) "
            "SELECT 'history-'||n,?,'bot:ops','say','Old news',? FROM nums",
            (other, H.now()),
        )
        c.execute(
            "INSERT INTO message_deliveries(id,message_id,recipient,thread_id,mode,reason,state,created_at,updated_at) "
            "SELECT id,id,?,conversation_id,'none','mention','read',created_at,created_at FROM messages "
            "WHERE conversation_id=?",
            (BEN, other),
        )
        # Each batch starts with a sparse prefix, then one moved bot post and 24 human posts.
        delivered = []
        for i in range(2):
            c.executemany(
                "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,'bot:ops','say','Log',?)",
                [(f"noise-{i}-{j}", tid, H.now()) for j in range(60)],
            )
            mid = threads.post(c, "bot:ops", tid, f"@ben check {i}")["id"]
            delivered.append(mid)
            c.execute("UPDATE message_deliveries SET thread_id=? WHERE message_id=?", (other, mid))
            c.executemany(
                "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,'human:ana','say','News',?)",
                [(f"human-{i}-{j}", tid, H.now()) for j in range(24)],
            )
    with store.read_transaction() as c:
        batch = thread_rail._NewMessages(c, threads.actor_viewer(c, BEN), [])
        oracle = [
            (mid, seq)
            for mid, seq in c.execute(
                f"SELECT m.id, m.seq FROM messages m WHERE m.conversation_id=? AND {threads.unread_message_sql()} ORDER BY m.seq",
                (tid, BEN, BEN),
            )
        ]
        assert [oracle[0][0], oracle[batch.per][0]] == delivered
        with work(c, "sparse candidates and refill with 25000 unrelated deliveries", max_steps=30000):
            first = dict(batch._candidates([tid]))[tid]
            refill = dict(batch._candidates([tid], first[-1][1]))[tid]
        assert [tuple(row) for row in first] == oracle[: batch.per]
        assert [tuple(row) for row in refill] == oracle[batch.per :]


def test_walk_passes_open_batches_and_inbox_keeps_a_finished_pin_once(api, monkeypatch):
    store = api.app.state.store
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 3)
    with store.transaction() as c:
        tasks = [H.task_create(c, ANA, f"Review {i}", "", BEN, lint=False) for i in range(10)]
        for task in tasks:
            threads.post(c, ANA, task["conversation_id"], "@ben please review")
        last = tasks.pop()
        H.task_done(c, ANA, last["id"], "Shipped", seen_version=H.task(c, last["id"])["version"])
    root = last["conversation_id"]
    put(api, "inbox/marks", {"item_ref": "thread:" + root, "pinned": True}, token="ben-test")
    with store.read_transaction() as c:
        v = threads.actor_viewer(c, BEN)
        order = [(task["conversation_id"], i, task["id"]) for i, task in enumerate(tasks)]
        with work(c, "three open batches") as sql:
            assert list(thread_rail._open_tasks(c, v, order)) == order
        walks = [q for q in sql if "nw CROSS JOIN conversations r" in q]
        auth = api.app.state.auth
        who = auth.identity_for_actor(c, BEN)
        roots = {task["conversation_id"] for task in tasks}
        with work(c, "readable task roots") as sql:
            assert inbox_threads.readable_versions(c, auth, who, roots).keys() == roots
        task_reads = [q for q in sql if "SELECT * FROM tasks tasks WHERE id" in q]
        assert len(task_reads) == 1 and "id IN (" in task_reads[0]
    items, ran = traced(api, lambda: get(api, "inbox?lane=threads", token="ben-test"))
    print(f"Inbox walk SQL={len(ran)} extra walks={len(walks)}")
    assert [it["thread_id"] for it in items["items"]].count(root) == 1
    assert not walks
    assert not any("nw CROSS JOIN conversations r" in q and "done_at" in q for q in ran)


def channels(c, count):
    roots = {}
    for i in range(count):
        tid = threads.create(c, ANA, audience="company", title=f"#acme-{i}")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,created_at,updated_at) "
            "VALUES (?,?,?,?,?,'active',?,?,?)",
            (f"link-{i}", tid, f"#acme-{i}", f"C000{i}", f"acme-{i}", ANA, H.now(), H.now()),
        )
        msg = threads.post(c, BEN, tid, "@ana a question")
        threads.post(c, BEN, tid, "Unrelated chatter")
        roots[tid] = str(msg["seq"])
    return roots


def test_readability_and_tidy_batch_versions_and_skip_stale_or_hidden_items(api):
    state = api.app.state
    with state.store.transaction() as c:
        roots = channels(c, 12)
        who = state.auth.identity_for_actor(c, ANA)
        sub = threads.sub_thread(c, BEN, threads.post(c, BEN, next(iter(roots)), "Detail")["id"])["id"]
    refs = {"thread:" + tid: ver for tid, ver in roots.items()}
    with state.store.read_transaction() as c:
        with work(c, "readable twice") as ran:
            for _ in range(2):
                assert inbox.readable(c, state.auth, who, {*refs, "thread:missing", "thread:" + sub}) == refs.keys()
    stale = next(iter(roots))
    say(api, stale, "@ana another question", actor=BEN)
    done, written = traced(api, lambda: inbox_tidy._mark_quiet(state.store, state.auth, who, ANA, refs))
    assert set(done) == refs.keys() - {"thread:" + stale}
    passes = [q for q in written if "FROM inbox_item_threads" in q and "passed_at IS NOT NULL" in q]
    mentions = [q for q in written if "INDEXED BY message_deliveries_thread " in q]
    print(f"tidy SQL={len(written)} passes={len(passes)} versions={len(mentions)}")
    assert len(passes) == len(mentions) == 1
    assert sum("SELECT g.root, s.id AS thread" in q for q in ran) == 1
    assert not any("INDEXED BY message_deliveries_thread " in q for q in ran)


def test_rewrite_page_shares_ask_lane_and_message_checks(api, monkeypatch):
    state = api.app.state
    monkeypatch.setattr(state.store.settings, "gateway_key", "tgw_synthetic_test_key_000000000000")
    monkeypatch.setattr(state.store.settings, "gateway_url", "https://gateway.acme.example/v1/gateway/decisions")
    monkeypatch.setattr(inbox_rewrite, "_submit", lambda *a, **kw: False)
    put(api, "inbox/rules", {"rewrite": {"enabled": True}}, token="ben-test")
    with state.store.transaction() as c:
        for i in range(5):
            task = H.task_create(c, ANA, f"Review note {i}", "Due Friday.", ANA, lint=False)
            H.task_ask(
                c, ANA, task["id"], BEN, "Ready to send?", kind="ok", seen_version=H.task(c, task["id"])["version"]
            )
            tid = threads.create(c, ANA, title=f"Plan {i}", audience="members", members=[BEN])["id"]
            threads.post(c, ANA, tid, "@ben review this plan?")
    real, calls, prepared = inbox.tasks_lane, [], []

    def lane(*args, **kwargs):
        calls.append(kwargs.get("count_only", False))
        return real(*args, **kwargs)

    def load(c, workspace, person, keys):
        prepared.extend(keys)
        return {}

    monkeypatch.setattr(inbox, "tasks_lane", lane)
    monkeypatch.setattr(inbox_rewrite, "_load_rewrites", load)
    page, ran = traced(api, lambda: get(api, "inbox", token="ben-test"))
    asks = {item["item_ref"] for item in page["items"] if item["kind"] == "ask"}
    reads = [q for q in ran if "ORDER BY" in q and "LIMIT 12" in q and "superseded_at" in q]
    print(f"Inbox with rewrites SQL={len(ran)} lanes={len(calls)} message windows={len(reads)}")
    assert len(asks) == 5 and asks <= set(prepared)
    assert len([ref for ref in prepared if ref.startswith("thread:")]) >= 5
    assert len(calls) == len(reads) == 1
    with state.store.read_transaction() as c:
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + reads[0])]
        assert any("SEARCH m " in p and "(id=?)" in p for p in plan), plan
        assert any("messages_thread_seq (conversation_id=?)" in p for p in plan), plan


def test_native_holds_batch_post_and_edit_destinations_and_check_access(api):
    roots = [members_thread(api, (BEN,), title=f"Review {i}") for i in range(4)]
    hidden = members_thread(api, (ANA,), title="Private")
    deleted = members_thread(api, (BEN,), title="Deleted draft")
    for i, tid in enumerate([*roots, hidden, deleted]):
        mid = say(api, tid, "Draft")["id"]
        hid = hold(api, reviewer=BEN, author=CARA, operation="threads_edit" if i % 2 else "threads")
        place = {"message_id": mid} if i % 2 else {"thread_id": tid}
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE org_rule_holds SET payload=? WHERE id=?", (json.dumps({"replay": place}), hid))
            if tid == deleted:
                c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), mid))
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, BEN)
        with work(c, "native holds") as ran:
            _, held = thread_rail._waiting(c, v, {})
        assert held == set(roots)
        assert sum("FROM org_rule_holds" in q and "replay" in q for q in ran) == 1


def test_sidebar_skips_read_rooms_and_uses_covering_indexes(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        roots = []
        for i in range(32):
            tid = threads.create(c, ANA, audience="company", title=f"Plan {i}")["id"]
            msg = threads.post(c, BEN, tid, "An update")
            roots.append(tid)
            if i:
                c.execute(
                    "UPDATE thread_followers SET last_read_seq=? WHERE actor=? AND thread_id=?", (msg["seq"], ANA, tid)
                )
    real, probed = threads.unread_terms, []

    def terms(c, v):
        human, delivered = real(c, v)
        return f"(probe(r.id) AND {human})", delivered

    monkeypatch.setattr(threads, "unread_terms", terms)
    with store.read_transaction() as c:
        v = threads.actor_viewer(c, ANA)
        c.create_function("probe", 1, lambda rid: probed.append(rid) or 1)
        try:
            with work(c, "sidebar") as ran:
                page = threads.sidebar(c, v)
            assert set(roots) <= {r["id"] for r in page["threads"]}
            assert page["threads"][0]["id"] == roots[0]
            print(f"sidebar distinct human probes={len(set(probed))}")
            assert set(probed) & set(roots) == {roots[0]}
            assert sum("INDEXED BY message_deliveries_addressed" in q for q in ran) == 1
            sql = [
                q
                for q in ran
                if "INDEXED BY conversations_unread_threads" in q or "INDEXED BY message_deliveries_addressed" in q
            ]
            plan = [r[3] for q in sql for r in c.execute("EXPLAIN QUERY PLAN " + q)]
            for index in (
                "thread_followers_actor_thread_read",
                "conversations_unread_threads_cover",
                "message_deliveries_addressed_cover",
            ):
                assert any("COVERING INDEX " + index in p for p in plan), plan
        finally:
            c.create_function("probe", 1, None)


def test_sidebar_preserves_json_participants_and_legacy_home_visibility(api):
    """A legacy participant has no follower or member row. Only the Home's old readers may see its history."""
    store = api.app.state.store
    with store.transaction() as c:
        home = threads.home(c, CARA)["id"]
        old = threads.post(c, CARA, home, "Earlier history")
        c.execute("UPDATE messages SET legacy_audience='shared:ops', restricted=1 WHERE id=?", (old["id"],))
        threads.post(c, CARA, home, "Private update")
        c.execute("UPDATE conversations SET participants=? WHERE id=?", (json.dumps([CARA, BEN]), home))
        private = threads.create(c, ANA, title="Private", audience="members", members=[CARA])["id"]
        member = threads.create(c, ANA, title="For Ben", audience="members", members=[BEN])["id"]
        c.execute("UPDATE conversations SET participants=? WHERE id=?", (json.dumps([BEN]), private))
        c.execute(
            "INSERT INTO conversations(id,subject,participants,root_id,audience,created_at) "
            "VALUES ('older','Earlier chat',?,'older','participants',?)",
            (json.dumps([BEN, CARA]), H.now()),
        )
    for old_reader in (False, True):
        with store.read_transaction() as c:
            v = threads.actor_viewer(c, BEN)
            v._hidden = {CARA}
            v._shared = {"ops": old_reader}
            page = threads.sidebar(c, v)
            listed = {row["id"]: row for row in page["threads"]}
            assert member in listed and private not in listed
            assert "older" in {row["id"] for row in page["dms"]}
            assert (home in listed) == old_reader
            if old_reader:
                assert listed[home]["activity_seq"] == old["seq"]
    with store.read_transaction() as c:
        own = threads.sidebar(c, threads.actor_viewer(c, CARA))
        assert {home, private} <= {r["id"] for r in own["threads"]}
