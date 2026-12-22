"""Three thread reads answer as the SQL before them did, in a fraction of the SQLite steps, and a GitHub webhook with
nothing to save never waits for the write lock."""

import hashlib
import hmac
import json
import random

import pytest

from backend import github as G
from backend import inbox_threads, thread_rail, thread_views, threads
from backend.store import H
from backend.tests.helpers.github import SECRET
from backend.tests.helpers.github import api as hook_api  # noqa: F401 - a fixture: an app with the webhook secret

ME = "human:ben"
AT = "2026-01-01T00:00:00.000000Z"


def day(n):
    return f"2026-02-{1 + n // 1440 % 28:02d}T{n // 60 % 24:02d}:{n % 60:02d}:00.000000Z"


def insert(c, table, **row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def thread(c, tid, root=None, **row):
    """A company thread; `root` names the thread it is a sub-thread of."""
    row = {"kind": "chat", "participants": "[]", "created_at": AT, "audience": "company", **row}
    insert(c, "conversations", id=tid, root_id=root or tid, parent_id=root, **row)


def message(c, mid, tid, seq, sender="human:ana", to=ME, reason=None, state="delivered", **row):
    """A message, and with `reason` its delivery to `to`. The post's own triggers write no other delivery for it."""
    row = {"kind": "say", "body": "x", "created_at": day(seq), "refs": "{}", **row}
    insert(c, "messages", id=mid, conversation_id=tid, seq=seq, sender_id=sender, recipient_id=None, **row)
    c.execute("UPDATE messages SET seq=? WHERE id=?", (seq, mid))  # a trigger numbers a new message itself
    c.execute("DELETE FROM message_deliveries WHERE message_id=?", (mid,))
    if reason:
        insert(
            c,
            "message_deliveries",
            id="d-" + mid,
            message_id=mid,
            recipient=to,
            thread_id=tid,
            mode="none",
            reason=reason,
            state=state,
            created_at=AT,
            updated_at=AT,
        )


def steps(c, read):
    """(what `read()` answers, the SQLite steps it took)."""
    n = [0]
    c.set_progress_handler(lambda: n.__setitem__(0, n[0] + 1), 1)
    try:
        return read(), n[0]
    finally:
        c.set_progress_handler(None, 0)


# ------------------------------------------------------------------ the reads as they were
newest_roots = thread_rail.newest_roots


def old_newest_roots(found_sql):
    return newest_roots(found_sql).replace("found AS MATERIALIZED (", "found AS (", 1)


def old_mention_after(c, v, thresholds):
    if not thresholds:
        return {}
    rows = [
        dict(r)
        for r in c.execute(
            f"SELECT m.id, m.conversation_id, m.seq, {thread_rail.PLAIN} AS plain, COALESCE(s.root_id, s.id) AS root "
            "FROM message_deliveries d INDEXED BY message_deliveries_addressed "
            "CROSS JOIN messages m ON m.id=d.message_id CROSS JOIN conversations s ON s.id=m.conversation_id "
            f"WHERE d.recipient=? AND {thread_rail.ADDRESSED} AND d.reason IN ('mention', 'reply', 'ask', 'assign') "
            "AND m.seq>? AND m.sender_id<>? AND m.deleted_at IS NULL AND m.superseded_at IS NULL "
            f"AND {threads._SUBTREE_OPEN} AND COALESCE(s.root_id, s.id) IN (SELECT value FROM json_each(?)) "
            f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')}",
            (v.actor, min(thresholds.values()), v.actor, json.dumps(sorted(thresholds))),
        )
    ]
    return thread_rail._by_root(r for r in rows if int(r["seq"] or 0) > thresholds[str(r["root"])])


def old_maybe_unread_roots(c, v):
    """Every unread thread in the company asked whether its finished task came back, the reader's own or not."""
    finish = "CASE WHEN t.status='closed' THEN COALESCE(t.closed_at,'') ELSE COALESCE(t.done_at,'') END"
    revivable = (
        f"AND (s.task_id IS NULL OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=s.task_id AND t.status IN "
        f"({threads.FINISHED_TASKS}) AND {finish}<>'' AND NOT EXISTS (SELECT 1 FROM messages m INDEXED BY "
        f"messages_conversation WHERE m.conversation_id=s.id AND m.created_at>{finish} "
        "AND m.kind<>'notice' AND m.deleted_at IS NULL)))"
    )
    to_viewer = thread_views.to_viewer_ids(c, v)
    unread = c.execute(
        "SELECT s.root_id FROM conversations s INDEXED BY conversations_unread_threads LEFT JOIN thread_followers f "
        f"ON f.thread_id=s.id AND f.actor=:me WHERE {threads._SUBTREE_OPEN} AND s.last_unread_seq>0 "
        "AND s.last_unread_seq>:floor AND s.root_id IS NOT NULL "
        "AND s.root_id NOT IN (SELECT value FROM json_each(:to_viewer)) "
        f"AND s.last_unread_seq>{threads._subtree_mark(c, v)} {revivable}",
        {"me": v.actor, "floor": max(0, threads._backfill_floor(c, v)), "to_viewer": json.dumps(sorted(to_viewer))},
    )
    return sorted(to_viewer.union(row[0] for row in unread))


# ------------------------------------------------------------------ the same answers
def workspace(c, seed):
    """Roots, some without a `root_id`, with sub-threads, closed and archived ones, and tasks' threads open, finished
    and posted in since; messages of every kind of sender, delivery, reason and state; read marks. The ids of the roots."""
    pick = random.Random(seed)
    # The seeds' own delivery and unread rules are not what is compared: each row is exactly what this writes.
    for (name,) in c.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
        "('conversations','messages','message_deliveries','thread_followers','tasks')"
    ).fetchall():
        c.execute(f"DROP TRIGGER {name}")
    roots, places = [], []
    for i in range(60):
        tid, extra = f"r{i:02d}", {}
        if i % 2 == 0:
            status = pick.choice(["open", "done", "closed"])
            end = day(pick.choice([100, 300, 399]))
            at = {"open": {}, "done": {"done_at": end}, "closed": {"closed_at": end}}[status]
            task = H.task_create(c, "human:ana", f"Task {i}", "", "human:ana", lint=False)["id"]
            c.execute("DELETE FROM conversations WHERE task_id=?", (task,))
            c.execute(
                "UPDATE tasks SET status=?, done_at=?, closed_at=?, conversation_id=? WHERE id=?",
                (status, at.get("done_at"), at.get("closed_at"), tid, task),
            )
            extra = {"task_id": task, "audience": "task"}
        thread(c, tid, **extra)
        places.append(tid)
        roots.append(tid)
        for k in range(pick.choice([0, 0, 1, 2])):
            thread(c, f"{tid}-{k}", tid)
            places.append(f"{tid}-{k}")
    for tid in pick.sample(roots, 12):
        c.execute("UPDATE conversations SET root_id=NULL WHERE id=?", (tid,))
    for column in ("closed_at", "archived_at"):
        for tid in pick.sample(places, 4):
            c.execute(f"UPDATE conversations SET {column}=? WHERE id=?", (AT, tid))
    for n in range(1, 400):
        extra: dict = {}
        for column, odds in (("deleted_at", 0.08), ("superseded_at", 0.08), ("withdrawn_at", 0.08)):
            if pick.random() < odds:
                extra[column] = AT
        if pick.random() < 0.15:
            extra["restricted"] = 1
        if pick.random() < 0.1:
            extra["legacy_audience"] = "human:cara"  # hidden from the reader
        message(
            c,
            f"m{n:03d}",
            pick.choice(places),
            n,
            sender=pick.choice(["human:ana", "human:ana", ME, "bot:ops", H.TICO_ACTOR]),
            to=pick.choice([ME, ME, "human:cara"]),
            reason=pick.choice([None, "mention", "reply", "ask", "assign", "addressed", "follower"]),
            state=pick.choice(["pending", "delivered", "read", "read", "moot", "held"]),
            kind=pick.choice(["say", "say", "ask", "notice"]),
            **extra,
        )
    for tid in places:
        last = c.execute("SELECT COALESCE(MAX(seq),0) FROM messages WHERE conversation_id=?", (tid,)).fetchone()[0]
        c.execute("UPDATE conversations SET last_seq=?, last_unread_seq=? WHERE id=?", (last, last, tid))
        if pick.random() < 0.6:
            read = pick.choice([last, last // 2, 0])
            c.execute("DELETE FROM thread_followers WHERE thread_id=? AND actor=?", (tid, ME))
            insert(
                c,
                "thread_followers",
                thread_id=tid,
                actor=ME,
                last_read_seq=read,
                reason="x",
                created_at=AT,
                updated_at=AT,
            )
    return roots


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_three_reads_answer_as_before(api, monkeypatch, seed):
    pick = random.Random(seed)
    hits = {"mention": 0, "none": 0, "flags": 0, "walk": 0}
    with api.app.state.store.transaction() as c:
        roots = workspace(c, seed)

    def both(name, read, module, old):
        """`read(c, viewer)` now and with `module.name` as it was, each in a snapshot of its own."""
        with api.app.state.store.read_transaction() as c:
            new = read(c, threads.actor_viewer(c, ME))
        with monkeypatch.context() as patched, api.app.state.store.read_transaction() as c:
            patched.setattr(module, name, old)
            assert read(c, threads.actor_viewer(c, ME)) == new
        return new

    for size in (0, 1, 3, *[20] * 20):
        asked = {tid: pick.randrange(420) for tid in pick.sample(roots, size)}
        asked |= {"gone": 0} if size == 3 else {}  # a root that no longer exists
        found = both(
            "_mentions_after",
            lambda c, v, asked=asked: set(
                thread_rail._first_readable(c, v, inbox_threads._mentions_after(c, v, asked), {})
            ),
            inbox_threads,
            old_mention_after,
        )
        hits["mention"] += len(found)
        hits["none"] += len(asked) - len(found)
    walked = both(
        "maybe_unread_roots",
        lambda c, v: list(thread_rail._walk(c, v, thread_rail._flags(c, v))),
        threads,
        old_maybe_unread_roots,
    )
    hits["walk"] += len(walked)
    for open_only in (False, True):
        mentions, _, _ = both(
            "newest_roots",
            lambda c, v, o=open_only: thread_rail._flags(c, v, open_only=o),
            thread_rail,
            old_newest_roots,
        )
        hits["flags"] += len(mentions)
    assert all(n > 3 for n in hits.values()), hits


# ------------------------------------------------------------------ the steps they take
def test_the_newest_roots_run_their_read_once(api):
    with api.app.state.store.transaction() as c:
        for i in range(200):
            thread(c, f"t{i}")
            message(c, f"m{i}", f"t{i}", 10_000 + i, reason="mention")
    with api.app.state.store.read_transaction() as c:
        found = (
            "SELECT m.id, cv.id AS root, m.created_at FROM message_deliveries d "
            "INDEXED BY message_deliveries_addressed CROSS JOIN messages m ON m.id=d.message_id "
            f"CROSS JOIN conversations cv ON cv.id=m.conversation_id WHERE d.recipient=? AND {thread_rail.ADDRESSED} "
            f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} AND NOT EXISTS (SELECT 1 FROM messages r "
            "WHERE r.conversation_id=m.conversation_id AND r.sender_id=d.recipient AND r.created_at>m.created_at)"
        )

        def rows(sql):
            return [tuple(r) for r in c.execute(sql, (ME, 20, 5))]

        new, after = steps(c, lambda: rows(thread_rail.newest_roots(found)))
        old, before = steps(c, lambda: rows(old_newest_roots(found)))
        _, once = steps(c, lambda: c.execute(found, (ME,)).fetchall())
    print(f"newest_roots: {before} -> {after} steps, its read alone {once}")
    assert new == old and len(new) == 20
    assert before - after > once * 0.7


def test_a_mention_check_reads_the_roots_asked_for_and_not_every_delivery(api):
    with api.app.state.store.transaction() as c:
        thread(c, "asked")
        thread(c, "asked-sub", "asked")
        message(c, "early", "asked", 10_000, reason="mention")
        message(c, "late", "asked-sub", 20_000, reason="mention")
        for i in range(400):
            thread(c, f"t{i}")
            message(c, f"m{i}", f"t{i}", 10_001 + i, reason="mention")
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, ME)
        for done, want in ((10_000, {"asked"}), (20_000, set())):
            old_mention_after(c, v, {"asked": done})  # the viewer's own reads are done before counting
            old, before = steps(c, lambda d=done: set(old_mention_after(c, v, {"asked": d})))
            new, after = steps(c, lambda d=done: set(inbox_threads._mentions_after(c, v, {"asked": d})))
            print(f"_mentions_after past {done}: {before} -> {after} steps")
            assert new == old == want
            assert after * 5 < before


def test_catch_up_asks_nothing_about_other_peoples_tasks(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        for i in range(150):
            task = H.task_create(c, "human:ana", f"Hers {i}", "", "human:ana", lint=False)
            H.task_done(c, "human:ana", task["id"], "Done.", seen_version=H.task(c, task["id"])["version"])
            threads.post(c, "human:ana", task["conversation_id"], "One more thing")
        mine = H.task_create(c, "human:ana", "For Ben", "", ME, lint=False)["conversation_id"]
        threads.post(c, "human:ana", mine, "Can you start on this?")
    asked = []
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, ME)

        def walk():
            return list(thread_rail._walk(c, v, ({}, set(), {}), settled=lambda ids: asked.append(set(ids)) or set()))

        walk()  # the viewer's own reads are done before counting
        new, after = steps(c, walk)
        monkeypatch.setattr(threads, "maybe_unread_roots", old_maybe_unread_roots)
        old, before = steps(c, walk)
    print(f"_walk: {before} -> {after} steps")
    assert new == old and [item["row"]["id"] for item in new] == [mine]
    assert asked[0] == {mine}  # which of them the Inbox leaves out is worked out for the reader's own roots alone
    assert after * 1.2 < before


# ------------------------------------------------------------------ webhooks with nothing to save
def test_a_webhook_with_nothing_to_save_takes_no_write_lock(hook_api, monkeypatch):  # noqa: F811 - the fixture
    store = hook_api.app.state.store

    def send(event, payload, delivery, secret=SECRET):
        body = json.dumps({"repository": {"full_name": "acme/app"}, **payload}).encode()
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-Hub-Signature-256": sig, "X-GitHub-Event": event, "X-GitHub-Delivery": delivery}
        return hook_api.post(G.PATH, content=body, headers=headers)

    def run(action):
        return {"action": action, "workflow_run": {"id": 5, "head_sha": "a" * 40, "pull_requests": []}}

    taken, real = [], store.transaction
    monkeypatch.setattr(store, "transaction", lambda *a, **kw: taken.append(kw) or real(*a, **kw))
    quiet = [("workflow_run", run("requested")), ("workflow_run", run("in_progress")), ("issues", {"action": "opened"})]
    for n, (event, payload) in enumerate(quiet):
        assert send(event, payload, f"bad-{n}", secret="wrong").status_code == 403  # the signature is still first
        for _ in range(2):
            r = send(event, payload, f"quiet-{n}")
            assert (
                (r.status_code, r.content) == (204, b"") if event == "issues" else r.json() == {"ok": True, "tasks": 0}
            )
    assert taken == []

    assert send("workflow_run", run("completed"), "done-1").json() == {"ok": True, "tasks": 0}
    assert send("workflow_run", run("completed"), "done-1").json() == {"ok": True, "repeat": True}
    # Every event a handler takes still reaches it, once a delivery.
    for event in ("pull_request", "push", "release", *G.PR_SIGNALS):
        payload = run("completed") if event == "workflow_run" else {}
        assert "repeat" not in send(event, payload, "first-" + event).json(), event
        assert send(event, payload, "first-" + event).json() == {"ok": True, "repeat": True}, event
    assert len(taken) == 2 + 2 * (3 + len(G.PR_SIGNALS))
    with store.read_transaction() as c:
        saved = {row[0] for row in c.execute("SELECT id FROM github_deliveries")}
    assert saved == {"done-1", *("first-" + e for e in ("pull_request", "push", "release", *G.PR_SIGNALS))}
