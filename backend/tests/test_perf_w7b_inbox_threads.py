"""Wave 7B: Catch up, the threads sidebar and the Inbox's thread items read each root's terms once. Every list is compared
with the same list built from the SQL it had before, on random workspaces and for every kind of reader, and the reads are
held to a number of statements and of SQLite steps."""

import itertools
import json
import random

import pytest

from backend import inbox_threads, rooms, thread_rail, threads
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import get
from backend.tests.helpers.thread_rail_batches import runner, seed_finished_task_replies  # noqa: F401 (runner: fixture)

READERS = {"human:ana": "owner", "human:ben": "human", "human:cara": "human", "bot:ops": "bot"}
PEOPLE = ["human:ana", "human:ben", "human:cara"]
WRITERS = [*PEOPLE, "bot:ops", "bot:finance"]


def _workspace(api, seed, size=30):
    """A random workspace: rooms of each audience with sub-threads, DMs, bots' Homes, open and finished tasks (some posted
    in since), mentions, restricted and older messages, pins, mutes, read marks, and closed and archived threads."""
    pick = random.Random(seed)
    seed_finished_task_replies(api, 3, f"s{seed}")
    with api.app.state.store.transaction() as c:

        def say(actor, place, n):
            text = f"Note {n}" + pick.choice(["", "", "", " @ben please look", " @cara and @ana", " @ops"])
            earlier = [r[0] for r in c.execute("SELECT id FROM messages WHERE conversation_id=? LIMIT 9", (place,))]
            reply = {"in_reply_to": pick.choice(earlier)} if earlier and pick.random() < 0.3 else {}
            try:
                return threads.post(c, actor, place, text, **reply)
            except Problem:  # this writer may not write there
                return None

        places = []
        for i in range(size):
            owner, audience = pick.choice(PEOPLE), pick.choice(["company", "members", "members"])
            extra = {"members": pick.sample(PEOPLE, 2)} if audience == "members" else {}
            places.append(threads.create(c, owner, title=f"Room {i}", audience=audience, **extra)["id"])
        for i in range(size // 2):
            root = pick.choice(places[:size])
            opening = say(pick.choice(PEOPLE), root, f"opening {i}")
            if opening:
                places.append(
                    threads.create(c, opening["sender_id"], parent_message_id=opening["id"], title=f"Sub {i}")["id"]
                )
        for group in (
            ["human:ben"],
            ["human:ben", "human:cara"],
            ["human:cara"],
            ["bot:ops"],
            ["bot:ops", "human:ben"],
        ):
            out = threads.post(c, "human:ana", None, "Hello", start={"dm": group, "title": "Trio" if group[1:] else ""})
            places.append(out.get("thread_id") or out["conversation_id"])
        places += [r[0] for r in c.execute("SELECT id FROM conversations WHERE audience='home'")]
        finished = []
        for i in range(size):
            requester, owner = pick.choice(PEOPLE), pick.choice([*PEOPLE, "bot:ops"])
            task = H.task_create(
                c, requester, f"Task {i}", "", owner, private=pick.random() < 0.2 and owner == requester, lint=False
            )
            places.append(c.execute("SELECT id FROM conversations WHERE task_id=?", (task["id"],)).fetchone()[0])
            if pick.random() < 0.6:
                finished.append((requester, task["id"]))
        for n in range(size * 5):
            say(pick.choice(WRITERS), pick.choice(places), n)
        for requester, task in finished:
            H.task_done(c, requester, task, "Done.", seen_version=H.task(c, task)["version"])
        for n in range(size * 3):
            say(pick.choice(WRITERS), pick.choice(places), f"later {n}")
        for (mid,) in c.execute("SELECT id FROM messages WHERE kind<>'notice' ORDER BY seq").fetchall():
            if pick.random() < 0.3:
                c.execute("UPDATE messages SET restricted=1 WHERE id=?", (mid,))
            if pick.random() < 0.04:
                c.execute("UPDATE messages SET legacy_audience='shared:ops' WHERE id=?", (mid,))
            if pick.random() < 0.04:
                c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), mid))
        for actor, place, last in c.execute(
            "SELECT f.actor, f.thread_id, cv.last_seq FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id "
            "ORDER BY 1, 2"
        ).fetchall():
            if pick.random() < 0.3:
                read = pick.choice([last, last, (last or 0) // 2]) or 0
                c.execute(
                    "UPDATE thread_followers SET last_read_seq=? WHERE actor=? AND thread_id=?", (read, actor, place)
                )
            if pick.random() < 0.1:
                c.execute("UPDATE thread_followers SET notify='muted' WHERE actor=? AND thread_id=?", (actor, place))
        for actor in PEOPLE:
            for place in pick.sample(places[:size], 3):
                if threads.readable(c, threads.actor_viewer(c, actor), place):
                    thread_rail.pin(c, actor, place)
        c.execute("UPDATE conversations SET pinned_for_everyone_at=? WHERE id=?", (H.now(), places[0]))
        for column in ("closed_at", "archived_at"):
            for place in pick.sample(places[: size + size // 2], 3):
                c.execute(f"UPDATE conversations SET {column}=? WHERE id=?", (H.now(), place))


# ------------------------------------------------------------------ the reads as they were
def old_maybe_unread_roots(c, v, *, finished=False):
    finish = "CASE WHEN t.status='closed' THEN COALESCE(t.closed_at,'') ELSE COALESCE(t.done_at,'') END"
    pruned = (
        f"AND (s.task_id IS NULL OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=s.task_id AND t.status IN "
        f"({threads.FINISHED_TASKS}) AND {finish}<>'' AND NOT EXISTS (SELECT 1 FROM messages m WHERE "
        f"m.conversation_id=s.id AND m.created_at>{finish} AND m.kind<>'notice' AND m.deleted_at IS NULL)))"
    )
    unread = c.execute(
        "SELECT s.root_id FROM conversations s LEFT JOIN thread_followers f ON f.thread_id=s.id AND f.actor=:me "
        f"WHERE {threads._SUBTREE_OPEN} AND s.last_unread_seq>{threads._subtree_mark(c, v)} AND s.root_id IS NOT NULL "
        f"AND s.last_unread_seq>0 {'' if finished else pruned}",
        {"me": v.actor},
    )
    roots = {row[0] for row in unread}
    roots.update(row[0] for row in c.execute(threads._to_viewer_roots(c, v), {"me": v.actor}) if row[0] is not None)
    return sorted(roots)


def old_passing(real):
    """Catch up's walk with every open root as its candidates, not only the ones that may hold something new."""

    def passing(c, terms, args):
        if len(terms) > 1:  # the walk's first pass: something new, the reader's own, not muted
            roots = [row[0] for row in c.execute(f"SELECT r.id FROM conversations r WHERE {thread_rail.OPEN_ROOT}")]
            args = {**args, "maybe_new": json.dumps(roots)}
        return real(c, terms, args)

    return passing


def old_open_tasks(c, v, order):
    """Every finished task's thread in the company checked before the walk lists its first root."""
    shown = {row[0] for row in c.execute(f"SELECT r.id FROM conversations r WHERE {thread_rail.root_open(c, v)}")}
    return (row for row in order if row[0] in shown)


def _old_named(c, v, reasons, where):
    """The messages past the reader's mark that one kind of delivery names them in, each reader of them asking anew."""
    return [
        dict(r)
        for r in c.execute(
            f"SELECT m.id, m.conversation_id, {thread_rail.PLAIN} AS plain, COALESCE(s.root_id,s.id) AS root "
            "FROM message_deliveries d CROSS JOIN messages m ON m.id=d.message_id CROSS JOIN conversations s "
            "ON s.id=m.conversation_id LEFT JOIN thread_followers f ON f.thread_id=s.id AND f.actor=d.recipient "
            f"WHERE d.recipient=? AND d.reason IN ({reasons}) AND d.state IN ('pending','delivered','read') "
            f"AND m.seq>{threads._subtree_mark(c, v)} AND m.sender_id<>? AND m.deleted_at IS NULL "
            f"AND {threads._SUBTREE_OPEN} AND {where} AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')}",
            (v.actor, v.actor),
        )
    ]


def old_named_past_mark(c, v):
    return (
        _old_named(c, v, "'mention','ask','assign'", "1"),
        _old_named(c, v, "'reply','mention','ask','assign'", thread_rail._bot_home("s")),
    )


def old_revived_roots(c, v, roots, *, per_row=False):
    """Every restricted or older post after each finish, checked: what the rounds stop early on."""
    rows = c.execute(
        f"SELECT r.id AS revived_root, m.* FROM tasks t JOIN conversations r ON r.task_id=t.id AND r.parent_id IS NULL "
        "JOIN conversations s ON s.root_id=r.id JOIN messages m ON m.conversation_id=s.id "
        f"WHERE t.status IN ({threads.FINISHED_TASKS}) AND {threads.readable_sql(c, v, 'r')} AND m.kind<>'notice' "
        "AND m.deleted_at IS NULL AND (m.restricted IS NULL OR m.restricted<>0 OR m.legacy_audience IS NOT NULL) "
        f"AND m.created_at>{threads._finish_sql('t')}"
    ).fetchall()
    found = threads._revival_checked(c, v, rows, set())
    return frozenset(found if roots is None else found.intersection(roots))


def old_unread_terms(real):
    def terms(c, v):
        return real(c, v)[0], f"r.id IN ({threads._to_viewer_roots(c, v)})"

    return terms


def old_hidden_window(real):
    """The first place found as every other place is, by its own read: the places up to 2, less those past 1."""

    def window(c, v, hidden, low, high, most, oldest):
        if (low, high) != (0, 1):
            return real(c, v, hidden, low, high, most, oldest)
        first, seen = [], set()
        for root, row in sorted(
            real(c, v, hidden, 0, 2, 10**6, {}), key=lambda k: (k[0], k[1]["conversation_id"], k[1]["seq"], k[1]["id"])
        ):
            if row["conversation_id"] not in seen:
                seen.add(row["conversation_id"])
                first.append((root, row))
        return sorted(first, key=lambda k: (k[0], k[1]["id"]))[:most]

    return window


def _use_old_reads(patched):
    patched.setattr(threads, "maybe_unread_roots", old_maybe_unread_roots)
    patched.setattr(threads, "unread_terms", old_unread_terms(threads.unread_terms))
    patched.setattr(threads, "_revived_roots", old_revived_roots)
    patched.setattr(thread_rail, "_passing", old_passing(thread_rail._passing))
    patched.setattr(thread_rail, "_open_tasks", old_open_tasks)
    patched.setattr(thread_rail, "_named_past_mark", old_named_past_mark)
    patched.setattr(thread_rail, "_hidden_window", old_hidden_window(thread_rail._hidden_window))


def old_sidebar_order(c, v, sort):
    """{list: [(root id, activity)]}: the sidebar's two lists as one statement a list ranked them, whole."""
    names, needing = v.member_names(c), threads._attention_roots(c, v)
    args = {
        "me": v.actor,
        "needing": json.dumps(sorted(needing)),
        "mentioned": json.dumps(sorted(r for r, extra in needing.items() if extra.get("mentioned"))),
        "history": json.dumps(threads._history_only_roots(c, v)),
        **{f"name{i}": name for i, name in enumerate(names)},
    }
    marks = ",".join(f":name{i}" for i in range(len(names)))
    is_needing, is_history, is_mentioned = (
        f"r.id IN (SELECT value FROM json_each(:{k}))" for k in ("needing", "history", "mentioned")
    )
    by_person, to_viewer = old_unread_terms(threads.unread_terms)(c, v)
    activity = (
        f"COALESCE(CASE WHEN {is_history} THEN (SELECT MAX(h.seq) FROM messages h WHERE h.conversation_id=r.id "
        "AND h.legacy_audience IS NOT NULL) ELSE (SELECT MAX(s.last_seq) FROM conversations s "
        f"WHERE s.root_id=r.id AND {threads._SUBTREE_OPEN}) END,0)"
    )
    unread = f"WHEN NOT {is_history} AND ({by_person} OR {to_viewer}) THEN 1 ELSE 2"
    rank = f"CASE WHEN {is_needing} THEN 0 {'ELSE 1' if sort == 'recent' else unread} END"
    where = (
        f"r.parent_id IS NULL AND r.archived_at IS NULL AND r.closed_at IS NULL "
        f"AND NOT {rooms.side_assistant_sql('r.id')} AND (COALESCE(r.audience,'participants')<>'task' "
        f"OR {by_person} OR {to_viewer} OR {is_mentioned}) AND (r.audience IN ('company','team') OR r.owner_id=:me "
        f"OR {is_needing} OR EXISTS (SELECT 1 FROM thread_members m WHERE m.thread_id=r.id AND m.actor IN ({marks})) "
        "OR r.id IN (SELECT s.root_id FROM thread_followers f JOIN conversations s ON s.id=f.thread_id "
        f"WHERE f.actor=:me AND f.following=1 AND {threads._SUBTREE_OPEN} AND s.root_id IS NOT NULL) "
        f"OR EXISTS (SELECT 1 FROM {threads._PARTICIPANTS.format(r='r')} WHERE value=:me)) "
        f"AND {threads.readable_sql(c, v, 'r')}"
    )
    is_dm = "COALESCE(r.audience,'participants') IN ('personal','participants')"
    out = {}
    for name, test in (("threads", f"NOT {is_dm}"), ("dms", is_dm)):
        found = c.execute(
            f"SELECT r.*, {rank} AS rank, {activity} AS activity FROM conversations r WHERE {where} AND {test} "
            "ORDER BY rank, activity DESC, r.id DESC",
            args,
        ).fetchall()
        out[name] = [r["id"] for r in found if threads.thread_readable(c, v, dict(r))]
    return out


def old_unread_dms(c, v):
    """The reader's followed, unmuted DMs, less those with one bot alone, that hold any message past their read point
    that is unread for them and that they may read."""
    out = set()
    for dm in c.execute(
        "SELECT cv.*, f.last_read_seq AS mark FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id "
        "WHERE f.actor=? AND f.following=1 AND f.notify<>'muted' AND cv.closed_at IS NULL AND cv.archived_at IS NULL "
        "AND (cv.audience='personal' OR (cv.audience='participants' AND cv.parent_id IS NULL))",
        (v.actor,),
    ).fetchall():
        others = [a for a in threads._dm_members(c, dict(dm)) if a != v.actor]
        if (len(others) == 1 and others[0].startswith("bot:")) or not threads.readable(c, v, dict(dm)):
            continue
        waiting = c.execute(
            f"SELECT m.* FROM messages m WHERE m.conversation_id=? AND m.seq>? AND {threads.unread_message_sql()}",
            (dm["id"], dm["mark"], v.actor, v.actor),
        ).fetchall()
        if any(threads.message_readable(c, v, dict(m)) for m in waiting):
            out.add(dm["id"])
    return out


# ------------------------------------------------------------------ the same answers
def _pages(read):
    out, cursor = [], None
    while True:
        page = read(cursor)
        out.append(page)
        cursor = page.get("next_cursor")
        assert len(out) < 60
        if not cursor:
            return out


def _lists(api, actor):
    """Every list the changed reads feed, for one reader, each from its own snapshot."""
    who = Identity(actor, READERS[actor])
    reads = {
        "maybe": lambda c, v: threads.maybe_unread_roots(c, v),
        "maybe, finished too": lambda c, v: threads.maybe_unread_roots(c, v, finished=True),
        "flags": lambda c, v: thread_rail._flags(c, v),
        "mentioned": lambda c, v: thread_rail._mentioned(c, v, {}),
        "walk": lambda c, v: list(thread_rail._walk(c, v, thread_rail._flags(c, v))),
        "count": lambda c, v: thread_rail.catch_up_count(c, v),
        "catch up": lambda c, v: _pages(lambda cursor: thread_rail.catch_up(c, v, cursor=cursor, limit=4)),
        "rail": lambda c, v: _pages(lambda cursor: thread_rail.rail(c, v, cursor=cursor, limit=5)),
        "sidebar": lambda c, v: _pages(lambda cursor: threads.sidebar(c, v, cursor=cursor, limit=4)),
    }
    if actor.startswith("human:"):
        reads["inbox"] = lambda c, v: inbox_threads.items(c, None, who)
        reads["inbox count"] = lambda c, v: inbox_threads.items(c, None, who, count_only=True)
    out = {}
    for name, read in reads.items():
        with api.app.state.store.read_transaction() as c:
            out[name] = read(c, threads.actor_viewer(c, actor))
    return out


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_every_list_answers_as_the_reads_before_it(api, monkeypatch, seed):
    _workspace(api, seed)
    new = {actor: _lists(api, actor) for actor in READERS}
    with monkeypatch.context() as patched:
        _use_old_reads(patched)
        old = {actor: _lists(api, actor) for actor in READERS}
    for actor in READERS:
        for name, answer in old[actor].items():
            assert new[actor][name] == answer, (actor, name)
    walked = [item for actor in PEOPLE for item in new[actor]["walk"]]
    assert {item["mention"] for item in walked} == {True, False}
    assert {item["exact"] for item in walked} == {True, False}  # some counts waited for the per-message check
    assert any(item["row"].get("task_id") for item in walked) and new["bot:ops"]["maybe"]


def test_the_walk_checks_only_the_finished_tasks_it_reaches(api, monkeypatch):
    """Ben has 12 finished tasks whose threads a reply brought back, and the badge stops at 3, read 3 roots a batch: only
    the threads read before it stops have their posts checked. A walk to the end checks each once and lists them all."""
    seed_finished_task_replies(api, 12, "done")
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 3)
    real, checked = threads._revived_roots, []

    def spy(c, v, roots, **kw):
        checked.extend(roots)
        return real(c, v, roots, **kw)

    monkeypatch.setattr(threads, "_revived_roots", spy)
    whole = get(api, "threads/catch-up/count", "ben-test")["ids"]
    assert len(whole) == 12 and sorted(checked) == sorted(whole)
    checked.clear()
    monkeypatch.setattr(thread_rail, "CATCH_UP_SHOWN", 3)
    assert get(api, "threads/catch-up/count", "ben-test")["ids"] == whole[:3]
    assert len(checked) < 12


def test_rooms_without_a_task_skip_the_finished_task_check(api, monkeypatch):
    """Rows whose root has no task pass as they are; only a batch with a task's root asks, and only about that root."""
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 2)
    asked = []

    def passing(c, terms, args):
        asked.append(json.loads(args["maybe_new"]))
        return "[]"

    monkeypatch.setattr(thread_rail, "_passing", passing)
    order = [("a", 5, None), ("b", 4, None), ("c", 3, None), ("d", 2, "TASK-1")]
    with api.app.state.store.read() as c:
        v = threads.viewer(None, api.app.state.store.settings.test_identities["ben-test"])
        assert [row[0] for row in thread_rail._open_tasks(c, v, order)] == ["a", "b", "c"]
    assert asked == [["d"]]


@pytest.mark.parametrize("seed", [4, 5])
def test_the_sidebar_and_unread_dms_list_what_one_read_a_list_did(api, monkeypatch, seed):
    """Some rooms count as ones the reader sees only as an old reader: what is new there ranks and dates nothing."""
    _workspace(api, seed)
    listed, real = 0, threads._history_only_roots

    def history(c, v):
        some = c.execute(
            "SELECT id FROM conversations WHERE audience='company' AND parent_id IS NULL ORDER BY id LIMIT 6"
        )
        return sorted({*real(c, v), *(row[0] for row in some)})

    monkeypatch.setattr(threads, "_history_only_roots", history)
    for actor in READERS:
        for sort in (None, "recent"):
            with api.app.state.store.read_transaction() as c:
                v = threads.actor_viewer(c, actor)
                pages = _pages(
                    lambda cursor, c=c, v=v, sort=sort: threads.sidebar(c, v, cursor=cursor, limit=3, sort=sort)
                )
                got = {name: [r["id"] for page in pages for r in page[name]] for name in ("threads", "dms")}
                # A single bot's DMs fold into one row: compared as the roots the order holds.
                want = old_sidebar_order(c, v, sort)
                assert got["threads"] == want["threads"], (actor, sort)
                assert got["dms"] == [r for r in want["dms"] if r in got["dms"]], (actor, sort)
                listed += len(got["threads"])
        with api.app.state.store.read_transaction() as c:
            v = threads.actor_viewer(c, actor)
            dms = inbox_threads._unread_dms(c, v)
            assert len(dms) == len(set(dms)) and set(dms) == old_unread_dms(c, v), actor
    assert listed > 40


def test_the_first_message_that_can_hide_is_the_one_its_own_read_finds(api):
    _workspace(api, 8)
    compared = 0
    for actor in READERS:
        with api.app.state.store.read_transaction() as c:
            v = threads.actor_viewer(c, actor)
            roots = threads.maybe_unread_roots(c, v)
            _, hidden, oldest = thread_rail._unread_groups(c, v, roots)
            for most in (3, 1000):
                got = [(root, m["id"]) for root, m in thread_rail._hidden_window(c, v, hidden, 0, 1, most, oldest)]
                want = old_hidden_window(thread_rail._hidden_window)(c, v, hidden, 0, 1, most, oldest)
                assert sorted(got) == sorted((root, m["id"]) for root, m in want), (actor, most)
            compared += sum(n > 1 for ts in hidden.values() for n in ts.values())
    assert compared > 5  # threads where the first is one of several


# ------------------------------------------------------------------ the work they take
def _work(api, actor, read):
    """(the statements, the SQLite steps) of `read(c, v)` in a snapshot of its own: neither depends on the computer."""
    ran, steps = [], [0]

    def step():
        steps[0] += 1

    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, actor)
        c.set_trace_callback(ran.append)
        c.set_progress_handler(step, 10)
        try:
            read(c, v)
        finally:
            c.set_progress_handler(None, 0)
            c.set_trace_callback(None)
    return ran, steps[0] * 10


def test_a_snapshot_reads_the_viewers_deliveries_once(api):
    """Catch up's walk, the Inbox's DMs and the sidebar's rank all ask which deliveries wait for the viewer."""
    _workspace(api, 6)

    def everything(c, v):
        list(thread_rail._walk(c, v, thread_rail._flags(c, v)))
        thread_rail._mentioned(c, v, {})
        threads.sidebar(c, v)

    with api.app.state.store.read_transaction() as c:
        waiting = threads._to_viewer_roots(c, threads.actor_viewer(c, "human:ben")).split(":me")[0]
    ran, _ = _work(api, "human:ben", everything)
    assert len([s for s in ran if waiting in s]) == 1
    assert len([s for s in ran if "d.reason<>'addressed'" in s]) == 1


def test_the_sidebar_checks_no_message_the_reader_has_answered(api, monkeypatch):
    """It lists what still waits on them: one they answered is not looked at, though it is past their mark."""
    with api.app.state.store.transaction() as c:
        rooms_ = [threads.create(c, "human:ana", title=f"Room {i}", audience="company")["id"] for i in range(9)]
        sent = [threads.post(c, "human:ana", room, "@ben can you look at this?")["id"] for room in rooms_]
        for room in rooms_[1:]:
            threads.post(c, "human:ben", room, "Done.")
        c.executemany("UPDATE messages SET restricted=1 WHERE id=?", [(mid,) for mid in sent])  # each needs its check
        c.execute("UPDATE thread_followers SET last_read_seq=0 WHERE actor='human:ben'")
    checked = []
    real = threads.message_readable
    monkeypatch.setattr(
        threads, "message_readable", lambda c, v, m, **kw: checked.append(m["id"]) or real(c, v, m, **kw)
    )
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, "human:ben")
        found = inbox_threads.attention(c, v)
        assert found[rooms_[0]]["mentioned"] and not set(rooms_[1:]) & set(found)
        assert set(checked) & set(sent) == {sent[0]}
        # Catch up still asks about them: they are new to him until he reads them.
        assert set(rooms_) <= set(thread_rail._flags(c, v, open_only=True)[0])


def test_a_reader_with_nothing_new_of_theirs_stops_before_the_readable_check(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        for i in range(5):
            H.task_create(c, "human:ana", f"Ana's {i}", "Details.", "human:ana", lint=False)
    built = []
    real = threads.readable_sql
    monkeypatch.setattr(threads, "readable_sql", lambda *a, **kw: built.append(a) or real(*a, **kw))
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, "human:ben")
        assert threads.maybe_unread_roots(c, v)  # Ana's tasks are new to Ben, and not his
        assert list(thread_rail._walk(c, v, ({}, set(), {}))) == [] and built == []


def test_unread_dms_take_as_many_statements_for_many_as_for_two(api):
    with api.app.state.store.read_transaction() as c:
        bots = ["bot:" + b["id"] for b in H.bots(c)][:4]
    groups = [[*some, "human:ben"] for n in (1, 2) for some in itertools.combinations(bots, n)]

    def write(some):
        with api.app.state.store.transaction() as c:
            for i, group in enumerate(some):
                threads.post(c, "human:ana", None, "Hi", start={"dm": group, "title": f"Group {i}"})
        with api.app.state.store.read_transaction() as c:
            found = len(inbox_threads._unread_dms(c, threads.actor_viewer(c, "human:ben")))
        return found, len(_work(api, "human:ben", inbox_threads._unread_dms)[0])

    found, few = write(groups[:2])
    assert found == 2
    found, many = write(groups[2:])
    assert found == len(groups) >= 6 and many == few


def test_quiet_task_threads_cost_the_walk_and_the_sidebar_less_than_testing_every_root(api, monkeypatch):
    """What 150 more finished task threads with nothing new for the reader add to each list: most of a company's."""
    _workspace(api, 7)

    def walk(c, v):
        list(thread_rail._walk(c, v, thread_rail._flags(c, v)))

    def steps():
        with monkeypatch.context() as patched:
            _use_old_reads(patched)
            before = _work(api, "human:ben", walk)[1]
        ranked = _work(api, "human:ben", lambda c, v: old_sidebar_order(c, v, None))[1]
        return _work(api, "human:ben", walk)[1], before, _work(api, "human:ben", threads.sidebar)[1], ranked

    first = steps()
    with api.app.state.store.transaction() as c:
        for i in range(150):
            task = H.task_create(c, "human:ana", f"Old {i}", "", "human:cara", lint=False)["id"]
            H.task_done(c, "human:ana", task, "Done.", seen_version=H.task(c, task)["version"])
    walked, walked_before, listed, ranked = (after - was for after, was in zip(steps(), first, strict=True))
    assert walked * 2 < walked_before
    assert listed * 2 < ranked
