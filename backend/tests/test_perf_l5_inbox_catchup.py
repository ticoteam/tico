"""The new messages of Catch up's cards are read once for the page, the deliveries that wait for a reader and the messages
that name them once a snapshot, and an Inbox count reads whole only the threads that moved. Each answer is compared with
the one the read it replaces gives (kept here as the oracle), and the reads are held to a number of statements. Fictional
people only."""

import heapq
import itertools
import json
import random

import pytest

from backend import inbox, inbox_cache, inbox_threads, judge, teammate_access, thread_rail, threads
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import as_member, get, put
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.thread_rail_batches import runner  # noqa: F401 (fixture: the workspace's runs name it)
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.helpers.thread_workspace import PEOPLE, workspace
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 (each bot's id is its slug)

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
READERS = [*PEOPLE, "bot:ops"]
HIDE = "UPDATE messages SET restricted=1, legacy_audience='shared:nobody' WHERE id=?"


# ------------------------------------------------------------------ the reads as they were
def old_new_messages(c, v, root, attention_ids, unread, budget, *, force=False):
    """Each card reading for itself: its threads, their candidates, its messages."""
    mark, subtree, unread_sql = (
        threads._subtree_mark(c, v),
        threads._SUBTREE.format(me="?"),
        threads.unread_message_sql(),
    )
    places = {
        r["id"]: dict(r)
        for r in c.execute(
            f"SELECT s.id, s.path FROM {subtree}WHERE (s.root_id=? OR s.id=?) AND {threads._SUBTREE_OPEN} "
            f"AND s.last_unread_seq>{mark} ORDER BY s.last_unread_seq DESC LIMIT ?",
            (v.actor, root["id"], root["id"], thread_rail.CATCH_UP_THREADS),
        )
    }
    extras, total = [], int(unread or 0)
    att_threads = {}
    if attention_ids:
        H.prime_messages(c, attention_ids)
        att_messages = [(mid, found) for mid in attention_ids if (found := H.message(c, mid))]
        att_cids = list(dict.fromkeys(m["conversation_id"] for _, m in att_messages if m.get("conversation_id")))
        if att_cids:
            att_threads, _ = threads.read_threads(c, v, att_cids)
        matching = []
        for mid, found in att_messages:
            place = att_threads.get(found["conversation_id"])
            if not place or (place.get("root_id") or place["id"]) != root["id"]:
                continue
            matching.append((mid, found, place))
        unread_mids = set()
        if matching:
            for part in H.chunks(list(dict.fromkeys(mid for mid, _, _ in matching))):
                unread_mids.update(
                    r[0]
                    for r in c.execute(
                        f"SELECT m.id FROM {subtree}JOIN messages m ON m.conversation_id=s.id AND m.seq>{mark} "
                        f"WHERE m.id IN ({','.join('?' * len(part))}) AND {unread_sql}",
                        (v.actor, *part, v.actor, v.actor),
                    )
                )
        for mid, found, place in matching:
            new = mid in unread_mids
            total += not new  # an unread one is in `unread` already
            if new and place["id"] in places:
                continue  # its thread's candidates hold it
            places.setdefault(place["id"], {"id": place["id"], "path": place.get("path")})
            extras.append({"id": mid, "conversation_id": place["id"], "seq": int(found.get("seq") or 0)})
    missing_places = [t for t in places if t != root["id"] and t not in att_threads]
    rows = {t: att_threads[t] for t in places if t != root["id"] and t in att_threads}
    if missing_places:
        fetched, _ = threads.read_threads(c, v, missing_places)
        rows.update(fetched)
    places = {
        t: p for t, p in places.items() if t == root["id"] or (rows.get(t) and threads.thread_readable(c, v, rows[t]))
    }
    # A message's place in tree order: the seqs of the messages its thread hangs from, then its own.
    paths = {tid: [p for p in str(t.get("path") or f"/{tid}/").split("/") if p] for tid, t in places.items()}
    anchors = {}
    for part in H.chunks(sorted({p for path in paths.values() for p in path[1:]})):
        for r in c.execute(
            "SELECT s.id, (SELECT seq FROM messages WHERE id=s.parent_message_id) FROM conversations s "
            f"WHERE s.id IN ({','.join('?' * len(part))})",
            part,
        ):
            anchors[r[0]] = int(r[1] or 0)
    keys = {tid: [anchors.get(p, 0) for p in path[1:]] for tid, path in paths.items()}
    per = thread_rail.CATCH_UP_MESSAGES + 5
    heap, left, last, full, extra_ids = [], {}, {}, set(), {m["id"] for m in extras}

    def take(found):
        for m in found:
            tid = m["conversation_id"]
            last[tid] = max(last.get(tid, 0), m["seq"])
            if m["id"] in extra_ids:
                continue  # it goes once, as an open mention's or ask's message
            heapq.heappush(heap, (keys[tid] + [m["seq"]], m["id"], tid))
            left[tid] = left.get(tid, 0) + 1

    light = f"SELECT m.id, m.conversation_id, m.seq FROM {subtree}JOIN messages m ON m.conversation_id=s.id AND m.seq>{mark} "
    for part in H.chunks(list(places)):
        found = [
            dict(r)
            for r in c.execute(
                f"SELECT id, conversation_id, seq FROM (SELECT m.id, m.conversation_id, m.seq, ROW_NUMBER() OVER "
                f"(PARTITION BY m.conversation_id ORDER BY m.seq) AS n FROM {subtree}JOIN messages m ON "
                f"m.conversation_id=s.id AND m.seq>{mark} WHERE s.id IN ({','.join('?' * len(part))}) AND {unread_sql}) "
                "WHERE n<=?",
                (v.actor, *part, v.actor, v.actor, per),
            )
        ]
        counted = {}
        for m in found:
            counted[m["conversation_id"]] = counted.get(m["conversation_id"], 0) + 1
        full.update(t for t, n in counted.items() if n >= per)
        take(found)
    for m in extras:
        if m["conversation_id"] in places:
            heapq.heappush(heap, (keys[m["conversation_id"]] + [m["seq"]], m["id"], ""))

    def pop():
        _, mid, tid = heapq.heappop(heap)
        if tid:
            left[tid] -= 1
            if not left[tid] and tid in full:
                full.discard(tid)
                more = [
                    dict(r)
                    for r in c.execute(
                        f"{light}WHERE s.id=? AND m.seq>? AND {unread_sql} ORDER BY m.seq LIMIT ?",
                        (v.actor, tid, last[tid], v.actor, v.actor, per),
                    )
                ]
                if len(more) >= per:
                    full.add(tid)
                take(more)
        return mid

    known = v.known(c)
    out, used, cut, reads = [], 0, False, 0
    while heap and not cut and len(out) < thread_rail.CATCH_UP_MESSAGES and reads < thread_rail.CATCH_UP_READS:
        reads += 1
        chunk = []
        while heap and len(chunk) < per:
            chunk.append(pop())
        found = {
            r["id"]: dict(r)
            for r in c.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        }
        thread_rail._prime(c, list(found.values()))
        marks = threads.reactions(c, chunk)
        for mid in chunk:
            m = found.get(mid)
            if m is None or not threads.message_readable(c, v, m, thread_checked=True):
                continue
            item = {**known.message(threads._message_out(m)), "depth": len(paths[m["conversation_id"]]) - 1}
            if len(str(item.get("body") or "")) > thread_rail.CATCH_UP_BODY:
                item.update(body=str(item["body"])[: thread_rail.CATCH_UP_BODY].rstrip() + "…", clipped=True)
            if mid in marks:
                item["reactions"] = known.reactions(marks[mid], m["conversation_id"])
            size = len(json.dumps(item, default=str)) + 2
            if size > budget - used:
                size, item = thread_rail._clip(item, budget - used)
                if size > budget - used and (out or not force):
                    cut = True
                    break
            out.append(item)
            used += size
            if len(out) >= thread_rail.CATCH_UP_MESSAGES:
                break
    return out, max(0, total - len(out)), used


class OldNewMessages:
    def __init__(self, c, v, page):
        self.c, self.v, self.items = c, v, {it["row"]["id"]: it for it in page}
        H.prime_messages(c, [mid for it in page for mid in it["attention"]])

    def of(self, root, budget, *, force=False):
        it = self.items[root]
        return old_new_messages(self.c, self.v, it["row"], it["attention"], it["unread"], budget, force=force)


def old_to_viewer_roots(c, v):
    mark = threads._subtree_mark(c, v)
    return (
        "SELECT s.root_id FROM message_deliveries d INDEXED BY message_deliveries_waiting "
        "CROSS JOIN messages m ON m.id=d.message_id "
        "CROSS JOIN conversations s ON s.id=d.thread_id LEFT JOIN thread_followers f ON f.thread_id=s.id "
        "AND f.actor=d.recipient WHERE d.recipient=:me AND d.state IN ('pending','delivered','capped','held') "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} "
        f"AND {threads._SUBTREE_OPEN} AND m.seq>{mark} AND m.sender_id<>:me AND m.deleted_at IS NULL "
        "AND m.withdrawn_at IS NULL"
    )


def old_render_cards(c, auth, who, v, me, entries, channel_mentions, count_only, need_cards, seen):
    """A count with one moved thread reading every card whole."""
    asked = need_cards({"thread:" + e.row["id"]: inbox_threads._rank_version_of(e) for e in entries})
    assert count_only and asked
    return inbox_threads._whole_cards(c, auth, who, v, me, entries, channel_mentions, seen)


# ------------------------------------------------------------------ Catch up's cards
def catch_up(api, actor, limit):
    """Every Catch up page of the reader, one after the other, from one snapshot."""
    out, cursor = [], None
    with api.app.state.store.read_transaction() as c:
        while True:
            page = thread_rail.catch_up(c, threads.actor_viewer(c, actor), cursor=cursor, limit=limit)
            out.append(page)
            cursor = page["next_cursor"]
            assert len(out) < 200
            if not cursor:
                return out


def react(c, message_id, actor, emoji="ok"):
    c.execute(
        "INSERT OR IGNORE INTO message_reactions(id,message_id,actor,emoji,created_at) VALUES(?,?,?,?,?)",
        (H.new_id(), message_id, actor, emoji, H.now()),
    )


def busy_threads(api):
    """Two rooms with more new messages than one read holds, in the root and in nested sub-threads, many of the first
    hidden from everyone, one very long, a mention among those already read."""
    with api.app.state.store.transaction() as c:
        for i in range(2):
            root = threads.create(c, ANA, title=f"Busy {i}", audience="members", members=[BEN, CARA, "bot:ops"])["id"]
            asked = threads.post(c, ANA, root, "@ben @cara please look")
            for reader in (BEN, CARA):
                c.execute(
                    "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
                    "updated_at) VALUES(?,?,?,1,'live','manual',?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET "
                    "last_read_seq=excluded.last_read_seq",
                    (H.new_id(), root, reader, asked["seq"], H.now(), H.now()),
                )
            place = root
            for depth in range(3):
                said = [threads.post(c, ANA, place, f"At {depth}, {n}")["id"] for n in range(22)]
                for mid in said[1:14]:
                    c.execute(HIDE, (mid,))
                c.execute("UPDATE messages SET body=? WHERE id=?", ("long " * 1500, said[15]))
                react(c, said[16], CARA)
                place = threads.sub_thread(c, ANA, said[2 if depth else 18])["id"]
            threads.post(c, ANA, place, "The last word")


@pytest.mark.parametrize("seed", [11, 12])
def test_the_cards_are_those_each_card_read_for_itself(api, monkeypatch, seed):
    """Card and message order, counts, `more`, depth, reactions, clipping, names and paging, for every reader."""
    workspace(api, seed)
    busy_threads(api)
    pick = random.Random(seed)
    with api.app.state.store.transaction() as c:
        for (mid,) in c.execute("SELECT id FROM messages ORDER BY seq").fetchall():
            if pick.random() < 0.3:
                react(c, mid, pick.choice(PEOPLE))
    shown = reacted = clipped = rest = 0
    for messages, size in itertools.product((20, 2), (threads.MAX_PAGE_BYTES, 6000)):
        monkeypatch.setattr(thread_rail, "CATCH_UP_MESSAGES", messages)
        monkeypatch.setattr(threads, "MAX_PAGE_BYTES", size)
        for actor, limit in itertools.product(READERS, (50, 4)):
            new = catch_up(api, actor, limit)
            with monkeypatch.context() as patched:
                patched.setattr(thread_rail, "_NewMessages", OldNewMessages)
                assert new == catch_up(api, actor, limit), (actor, limit, messages, size)
            for item in (item for page in new for item in page["items"]):
                shown += len(item["messages"])
                rest += item["more"] > 0
                reacted += any(m.get("reactions") for m in item["messages"])
                clipped += any(m.get("clipped") for m in item["messages"])
    assert shown > 1000 and min(reacted, clipped, rest) > 20


def test_an_empty_page_reads_no_messages(api):
    with api.app.state.store.read_transaction() as c:
        new = thread_rail._NewMessages(c, threads.actor_viewer(c, BEN), [])
        assert (new.found, new.marks) == ({}, {})


def mentioned_rooms(api, size):
    """`size` rooms that name Ben, a plain member, each with a sub-thread, all of it restricted, and reactions."""
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        for i in range(size):
            root = threads.create(c, ANA, title=f"Room {i}", audience="members", members=[BEN])["id"]
            topic = threads.post(c, ANA, root, "@ben please look")
            side = threads.sub_thread(c, ANA, topic["id"])["id"]
            react(c, topic["id"], ANA)
            react(c, threads.post(c, ANA, side, "More under it")["id"], ANA)
        c.execute("UPDATE messages SET restricted=1")


def statements(api, actor, read):
    ran = []
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, actor)
        c.set_trace_callback(recorder(ran))
        try:
            with measuring(ran):
                return read(c, v), len(ran)
        finally:
            c.set_trace_callback(None)


def test_a_page_of_twenty_cards_takes_the_statements_of_one_of_two(api, monkeypatch, record_property):
    mentioned_rooms(api, 20)
    ran = {}
    statements(api, BEN, thread_rail.catch_up)  # what every snapshot shares (the roster) is read once, here
    for name, reads in (("new", thread_rail._NewMessages), ("old", OldNewMessages)):
        monkeypatch.setattr(thread_rail, "_NewMessages", reads)
        for limit in (2, 20):
            page, ran[name, limit] = statements(
                api, BEN, lambda c, v, limit=limit: thread_rail.catch_up(c, v, limit=limit)
            )
            assert [len(item["messages"]) for item in page["items"]] == [2] * limit
    print(f"catch-up statements: {ran}")
    assert ran["new", 20] <= ran["new", 2] + 2, ran
    assert ran["old", 20] - ran["old", 2] >= 18 * 5, ran


def test_who_is_in_a_conversation_is_the_same_read_together(api):
    workspace(api, 13)
    seen = set()
    for actor in READERS:
        with api.app.state.store.read_transaction() as c:
            who = threads.actor_viewer(c, actor).who
            places = [row[0] for row in c.execute("SELECT id FROM conversations")] + ["gone"]
            one, many = teammate_access.Known(c, who), teammate_access.Known(c, who)
            many._people = {CARA}  # someone this reader may not see, so that being in the conversation matters
            many.prime([{"conversation_id": place} for place in places])
            assert set(many._in) == set(places) - {"gone"}
            assert many._in == {place: one._in_conversation(place) for place in places if place != "gone"}, actor
            assert not many.member("gone")
            seen.update(many._in.values())
    assert seen == {True, False}


# ------------------------------------------------------------------ the deliveries that wait, and those that name you
def shuffle_deliveries(api, seed):
    """Deliveries in every state and for every reason, some without their root, and threads whose newest unread seq lags
    behind them, as an import or a replay leaves it."""
    pick = random.Random(seed)
    with api.app.state.store.transaction() as c:
        reasons = [*inbox_threads.INDEXED_REASONS, "follow", "home"]
        states = ["pending", "delivered", "read", "capped", "held", "failed", "moot"]
        for (did,) in c.execute("SELECT id FROM message_deliveries ORDER BY id").fetchall():
            if pick.random() < 0.6:
                c.execute(
                    "UPDATE message_deliveries SET reason=?, state=? WHERE id=?",
                    (pick.choice(reasons), pick.choice(states), did),
                )
            if pick.random() < 0.1:
                c.execute("UPDATE message_deliveries SET root_id=NULL WHERE id=?", (did,))
        for (mid,) in c.execute("SELECT id FROM messages ORDER BY seq").fetchall():
            if pick.random() < 0.05:
                c.execute("UPDATE messages SET superseded_at=? WHERE id=?", (H.now(), mid))
        for (place,) in c.execute("SELECT id FROM conversations ORDER BY id").fetchall():
            if pick.random() < 0.5:
                c.execute("UPDATE conversations SET last_unread_seq=0 WHERE id=?", (place,))


@pytest.mark.parametrize("seed", [21, 22, 23])
def test_the_roots_with_a_waiting_delivery_are_the_same(api, seed):
    workspace(api, seed)
    shuffle_deliveries(api, seed)
    found = lagging = 0
    for actor in READERS:
        with api.app.state.store.read_transaction() as c:
            v = threads.actor_viewer(c, actor)
            old = {row[0] for row in c.execute(old_to_viewer_roots(c, v), {"me": actor})}
            new = [row[0] for row in c.execute(threads._to_viewer_roots(c, v), {"me": actor})]
            assert len(new) == len(set(new)) and set(new) == old, actor
            found += len(new)
            lagging += sum(
                not c.execute(
                    "SELECT 1 FROM conversations WHERE (id=? OR root_id=?) AND last_unread_seq>0", (root, root)
                ).fetchone()
                for root in new
            )
    assert found > 20 and lagging, "some of them only a delivery shows, their threads' unread seq behind it"


@pytest.mark.parametrize("seed", [21, 22, 23])
def test_the_newest_message_that_names_you_is_the_same(api, seed):
    workspace(api, seed)
    shuffle_deliveries(api, seed)
    pick, found = random.Random(seed), 0
    for actor in READERS:
        with api.app.state.store.read_transaction() as c:
            places = [row[0] for row in c.execute("SELECT id FROM conversations ORDER BY id")]
            subs = [row[0] for row in c.execute("SELECT id FROM conversations WHERE parent_id IS NOT NULL ORDER BY id")]
            for asked in (places, subs, *(pick.sample(places, 7) for _ in range(12)), *([p] for p in places), []):
                want = inbox_threads._mention_versions_of(c, actor, asked)
                assert inbox_threads.mention_versions(c, actor, asked) == want, (actor, asked)
                found += len(want)
    assert found > 100


# ------------------------------------------------------------------ the Inbox count
@pytest.fixture
def decide(monkeypatch):
    inbox_cache.CACHE.clear()
    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    yield fake
    assert inbox_cache.idle(10)
    inbox_cache.CACHE.clear()


def slack_channel(c, i):
    """A channel Ana reads in mentions mode, with a message that names her."""
    channel, now = threads.create(c, ANA, audience="company", title=f"#acme-{i}")["id"], H.now()
    c.execute(
        "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,created_at,"
        "updated_at) VALUES (?,?,?,?,?,'active',?,?,?)",
        (f"lnk-{i}", channel, f"#acme-{i}", f"C00000000{i}", f"acme-{i}", ANA, now, now),
    )
    c.execute(
        "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
        "VALUES (?,?,?,1,'live','manual',?,?)",
        (f"fl-{i}", channel, ANA, now, now),
    )
    threads.post(c, BEN, channel, "@ana a question")
    return channel


def test_a_count_with_one_moved_thread_reads_that_card_alone(api, monkeypatch, decide):
    """Ana's rules answered her whole Inbox, then one thread moved on. The count reads that thread's card whole, the
    messages that name her once for all its batches, and gives the counts it gave with every card whole."""
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 2)
    with api.app.state.store.transaction() as c:
        for i in range(6):
            slack_channel(c, i)
    rooms = [members_thread(api, title=f"Launch {i}") for i in range(8)]
    for i, room in enumerate(rooms):
        say(api, room, f"News {i}")
    decide.hidden = {"Launch 5"}  # hidden with nobody's @ in it, so the list marks it Done
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET restricted=1")  # as production's are: each takes the per-message check
    put(api, "inbox/rules", {"rules": "Hide launch 5."}, token="ana-test")
    get(api, "inbox", token="ana-test")
    assert inbox_cache.idle(10)
    say(api, rooms[3], "More news")

    cache, asked = inbox_cache.CACHE, len(decide.calls)
    kept = cache._wanted.copy(), cache._found.copy()
    real, whole = inbox_threads._whole_cards, []

    def spy(c, auth, who, v, me, entries, *rest):
        whole.append([e.row["id"] for e in entries])
        return real(c, auth, who, v, me, entries, *rest)

    monkeypatch.setattr(inbox_threads, "_whole_cards", spy)

    def count():
        cache._wanted, cache._found = kept[0].copy(), kept[1].copy()
        inbox._COUNT_CACHE.clear()
        whole.clear()
        answer, ran = traced(api, lambda: get(api, "inbox/count", token="ana-test"))
        return answer, ran, list(whole), cache._wanted.copy()

    count()  # what every snapshot shares (the roster) is read once, here
    new, ran, moved, wanted = count()
    assert moved == [[rooms[3]]]
    named = [s for s in ran if s.startswith("SELECT g.root, s.id AS thread")]
    assert len(named) == 1
    assert new["main"] == 6 + 7, new

    with monkeypatch.context() as patched:
        patched.setattr(inbox_threads, "_render_cards", old_render_cards)
        patched.setattr(inbox_threads, "mention_versions", inbox_threads._mention_versions_of)
        old, old_ran, moved, old_wanted = count()
    old_named = [s for s in old_ran if s.startswith("SELECT COALESCE(d.root_id, d.thread_id) AS root, MAX(m.seq)")]
    assert [len(entries) for entries in moved] == [6 + 7] and len(old_named) >= 3
    print(f"inbox/count statements: old {len(old_ran)} ({len(old_named)} mention reads), new {len(ran)} (1)")
    assert new == old and wanted == old_wanted
    assert len(ran) < len(old_ran)
    assert len(decide.calls) == asked, "a count asks nothing"


def test_a_count_gives_the_sections_of_the_whole_cards(api, monkeypatch, decide):
    """Every item's section, version and rank version of a random workspace, whichever cards the count reads whole."""
    workspace(api, 31, size=16)
    who, compared = Identity(ANA, "owner"), 0
    store = api.app.state.store

    def built(need_cards):
        with store.read_transaction() as c:
            return inbox.build(c, api.app.state.auth, who, store, count_only=True, need_cards=need_cards)

    def placed(answer):
        return [
            (
                cd["item_ref"],
                r.section,
                cd.get("item_version"),
                inbox.rank_version(cd),
                cd.get("unread"),
                cd.get("mention"),
            )
            for cd, r in sorted(inbox._visible(answer, "all"), key=lambda row: row[0]["item_ref"])
        ]

    light = built(None)
    threads_lane = [ref for ref in light.by_ref if ref.startswith("thread:")]
    for asked in (set(threads_lane), set(threads_lane[::3]), set(threads_lane[:1])):
        mixed = built(lambda versions, asked=asked: asked & versions.keys())
        assert placed(mixed) == placed(light)
        assert inbox.counts(mixed) == inbox.counts(light)
        compared += len(asked)
    assert compared > 20
