"""A random workspace of threads, for tests that compare a list with the same list read another way."""

import random

from backend import thread_rail, threads
from backend.store import H, Problem
from backend.tests.helpers.thread_rail_batches import seed_finished_task_replies

PEOPLE = ["human:ana", "human:ben", "human:cara"]
WRITERS = [*PEOPLE, "bot:ops", "bot:finance"]


def workspace(api, seed, size=30):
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
