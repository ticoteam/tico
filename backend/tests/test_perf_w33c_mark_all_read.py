"""Reading a thread with everything under it checks each sub-thread, then writes them all in one statement for the read
marks and one for the deliveries. What it leaves behind equals reading the sub-threads one by one."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import holds, threads
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import headers
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - fixture

ANA, BEN, CARA, OPS = "human:ana", "human:ben", "human:cara", "bot:ops"
OLD = "2020-01-01T00:00:00.000000Z"


class Undo(Exception):
    """Rolls a measured call back, so the next one starts from the same rows."""


def tree(c, subs, maker=ANA):
    """A thread of `subs` nested sub-threads: every place holds an old and a new message to Ben and one to the bot."""
    places = [threads.create(c, maker, title="Launch", audience="members", members=[BEN, OPS])["id"]]
    for i in range(subs):
        topic = threads.post(c, maker, places[i // 2], f"Topic {i}")["id"]
        places.append(threads.sub_thread(c, maker, topic)["id"])
    for place in places:
        for text in ("@ben an old question", "@ben a new question", "@ops please look"):
            said = threads.post(c, maker, place, text)["id"]
            if "old" in text:
                c.execute("UPDATE messages SET created_at=? WHERE id=?", (OLD, said))
    return places


def one_by_one(c, v, thread_id, ago_ms=None):
    """The answer to match: each sub-thread checked, then its mark and its deliveries written, before the next."""
    row = threads.require(c, v, thread_id)
    by = datetime.now(timezone.utc) - timedelta(milliseconds=ago_ms or 0)
    subs = c.execute("SELECT id, last_seq FROM conversations WHERE instr(path, ?)=1", (row["path"],)).fetchall()
    for sub in subs:
        seq = sub["last_seq"]
        if ago_ms:
            seq = c.execute(
                "SELECT COALESCE(MAX(seq),0) FROM messages WHERE conversation_id=? AND created_at<=?",
                (sub["id"], by.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            ).fetchone()[0]
        threads._require_thread(c, v, sub["id"])
        c.execute(
            "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
            "updated_at) VALUES(?,?,?,0,'live','read',?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET "
            "last_read_seq=MAX(last_read_seq,excluded.last_read_seq)",
            (H.new_id(), sub["id"], v.actor, seq, H.now(), H.now()),
        )
        c.execute(
            "UPDATE message_deliveries SET state='read', read_at=? WHERE recipient=? AND thread_id=? AND state IN "
            "('pending','delivered') AND recipient NOT LIKE 'bot:%' AND message_id IN "
            "(SELECT id FROM messages WHERE conversation_id=? AND seq<=?)",
            (H.now(), v.actor, sub["id"], sub["id"], seq),
        )
    return {"threads": len(subs)}


def marks(c, actor):
    return {
        r["thread_id"]: (r["last_read_seq"], r["following"], r["notify"], r["reason"])
        for r in c.execute("SELECT * FROM thread_followers WHERE actor=?", (actor,))
    }


def deliveries(c, actor=None):
    return {
        (r["message_id"], r["recipient"]): (r["state"], r["read_at"] is not None)
        for r in c.execute("SELECT * FROM message_deliveries WHERE recipient=COALESCE(?,recipient)", (actor,))
    }


def audited(c):
    return sorted(tuple(r) for r in c.execute("SELECT actor, object FROM audit_log"))


def tried(api, who, call):
    """What `call(c, viewer)` answers or refuses, the rows it leaves and the statements it runs; then undone."""
    ran = []

    def record(sql):
        if ran[-1:] != [sql]:  # each trigger a statement fires reports that same statement again
            ran.append(sql)

    with pytest.raises(Undo), api.app.state.store.transaction() as c:
        v = who(c) if callable(who) else threads.actor_viewer(c, who)
        c.set_trace_callback(record)
        try:
            answer = call(c, v)
        except (Problem, H.Refused) as refused:
            answer = (type(refused), str(refused), getattr(refused, "status", None))
        finally:
            c.set_trace_callback(None)
        left = (marks(c, v.actor), deliveries(c), audited(c))
        raise Undo
    return answer, left, ran


@pytest.mark.parametrize("ago_ms", [None, 60_000])
@pytest.mark.parametrize("actor", [BEN, OPS])
def test_the_whole_subtree_is_read_in_a_fixed_number_of_statements(api, actor, ago_ms):
    counts = []
    for subs in (1, 2, 6):  # the first tree only warms what the store shares between snapshots
        with api.app.state.store.transaction() as c:
            places = tree(c, subs)
            c.execute("DELETE FROM thread_followers WHERE thread_id=? AND actor=?", (places[-1], actor))
            c.execute(
                "INSERT INTO thread_followers(id,thread_id,actor,last_read_seq,created_at,updated_at) "
                "VALUES(?,?,?,1000000,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET last_read_seq=1000000",
                (H.new_id(), places[1], actor, OLD, OLD),
            )
            before = deliveries(c)
            waiting = {
                (r["message_id"], BEN)
                for r in c.execute(
                    "SELECT d.* FROM message_deliveries d JOIN messages m ON m.id=d.message_id WHERE d.recipient=? "
                    "AND d.state IN ('pending','delivered') AND m.created_at<=?",
                    (BEN, OLD if ago_ms else "9999"),
                )
                if r["thread_id"] in places
            }
        answer, left, ran = tried(api, actor, lambda c, v, at=places[0]: threads.mark_all_read(c, v, at, ago_ms))
        alone, left_alone, ran_alone = tried(api, actor, lambda c, v, at=places[0]: one_by_one(c, v, at, ago_ms))
        assert (answer, left) == (alone, left_alone) and answer == {"threads": subs + 1}
        read, after, _ = left
        assert set(places) <= set(read) and read[places[1]][0] == 1_000_000  # another device was ahead: never back
        newly = {key for key in after if after[key] != before[key]}
        if actor == OPS:
            assert not newly and any(recipient == OPS for _, recipient in after)
            assert not any(sql.startswith("UPDATE message_deliveries") for sql in ran)
        else:
            # Everything waiting for Ben here, or with `ago_ms` the old message alone: the newer ones still wait.
            assert newly == waiting and {after[key] for key in newly} == {("read", True)}
            assert len(waiting) == len(places) if ago_ms else len(waiting) > len(places)
        # A bot's own turn still asks for its grant of each thread (threads._bot_grant): one probe, and nothing else.
        probes = [sql for sql in ran if "FROM attempt_conversations" in sql]
        assert len(probes) == (len(places) + 1 if actor == OPS else 0)
        counts.append((len(ran) - len(probes), len(ran_alone)))
    _, (few, few_alone), (many, many_alone) = counts
    assert few == many < few_alone < many_alone, (counts, [sql[:120] for sql in ran])


@pytest.mark.parametrize("narrower", ["deleted", "private task", "held task"])
def test_a_sub_thread_the_reader_may_not_read_or_write_refuses_the_whole_read(api, narrower):
    actor = OPS if narrower == "held task" else BEN
    with api.app.state.store.transaction() as c:
        places = tree(c, 3)
        if narrower == "deleted":
            c.execute("UPDATE conversations SET deleted_at=? WHERE id=?", (OLD, places[2]))
        else:
            private = narrower == "private task"
            task = H.task_create(c, ANA, "Terms", "Details.", ANA if private else OPS, private=private, lint=False)[
                "id"
            ]
            c.execute("UPDATE conversations SET task_id=? WHERE id=?", (task, places[2]))
            if not private:
                holds.put(c, holds.QUARANTINE, "task", task, actor=H.TICO_ACTOR, bot_id="ops", reason="Refusals")
        before = (marks(c, actor), deliveries(c))
    answer, left, _ = tried(api, actor, lambda c, v: threads.mark_all_read(c, v, places[0]))
    alone, _, _ = tried(api, actor, lambda c, v: one_by_one(c, v, places[0]))
    assert answer == alone and answer[0] is (H.Refused if actor == OPS else Problem)
    assert left[:2] == before  # refused before the first write


def test_a_read_through_the_org_chain_is_audited_for_every_sub_thread(api):
    with api.app.state.store.transaction() as c:
        places = tree(c, 3, maker=CARA)
    owner = Identity(ANA, "owner", "ana@acme.example", via_proxy=True, direct_human=True)

    def viewer(c):
        return threads.viewer(api.app.state.auth, owner)

    answer, left, _ = tried(api, viewer, lambda c, v: threads.mark_all_read(c, v, places[0]))
    assert (answer, left) == tried(api, viewer, lambda c, v: one_by_one(c, v, places[0]))[:2]
    assert {(ANA, "thread:" + place) for place in places} <= set(left[2])


def test_an_outsider_is_refused_and_a_lone_thread_matches_only_itself(api):
    with api.app.state.store.transaction() as c:
        (lone,), (other,) = tree(c, 0), tree(c, 0)
        c.execute("UPDATE conversations SET path='/a_b%/' WHERE id=?", (lone,))
        c.execute("UPDATE conversations SET path='/aXbYY/' WHERE id=?", (other,))  # what `_` and `%` would match
        ahead = marks(c, BEN).get(other)

    def read_all(token):
        return api.post(f"/api/v2/threads/{lone}/read-all", json={}, headers=headers(token))

    assert read_all("cara-test").status_code == 404
    response = read_all("ben-test")
    assert response.status_code == 200 and response.json()["threads"] == 1
    with api.app.state.store.read() as c:
        last = c.execute("SELECT last_seq FROM conversations WHERE id=?", (lone,)).fetchone()[0]
        assert marks(c, BEN)[lone][0] == last and marks(c, BEN).get(other) == ahead
