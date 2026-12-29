"""A run's reply is written once, under the single write lock: with the run that wrote it and the messages it answers
already on it, and with no search of its chat for an Assistant's watch that is not there. The marks the server puts on
the reply change nothing about whom it wakes."""

import json

import pytest

from backend import execution, task_effects, threads
from backend.store import H
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner, setup_attempt
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.org_rule_check import sql
from backend.tests.helpers.threads_delivery import bot_post, delivery, new_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - each bot's id is its slug

PLAIN = "The page is ready."
WATCHES = "json_extract(m.refs,'$.watch')=1"  # how relay_assistant_reply's search of stored watches begins
STAMP = {"turn_id": "a1", "run": {"job_id": "j1", "attempt_id": "a1"}, "answers": ["m1"]}


def begin(api, machine, attempt):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"][:8]}, machine["token"])
    return attempt


def complete(api, machine, attempt, text=PLAIN):
    body = {"outcome": "completed", "text": text, "last_seq": 0}
    answer = api.post(
        f"/api/v2/attempts/{attempt['id']}/complete", json=body, headers=headers(machine["token"], "complete")
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


def alone(seen):
    """Each statement once: SQLite's trace names a statement again, or as a `--` line, for each trigger it fires."""
    own = [s for s in seen if not s.startswith("--")]
    return [s for n, s in enumerate(own) if n == 0 or s != own[n - 1]]


def replies(api):
    return sql(api, "SELECT * FROM messages WHERE sender_id='bot:ops' ORDER BY rowid")


# The reply's one write.


def test_a_reply_is_inserted_with_its_run_and_answers_and_never_rewritten(api):
    machine, first, attempt = setup_attempt(api)
    begin(api, machine, attempt)
    folded = post(api, "chat/ops", {"text": "Include the archive"})
    post(api, f"attempts/{attempt['id']}/inputs", {}, machine["token"])
    post(api, f"attempts/{attempt['id']}/inputs/{folded['id']}/ack", {}, machine["token"])
    room = first["conversation_id"]
    with api.app.state.store.transaction() as c:
        # Four triggers follow a change of `refs`: the search index, the message's links, its `messages/update` event and
        # its room's read index. None may run for a new reply.
        c.execute("CREATE TABLE refs_rewritten(id TEXT)")
        c.execute(
            "CREATE TRIGGER refs_rewritten AFTER UPDATE OF refs ON messages "
            "BEGIN INSERT INTO refs_rewritten VALUES(NEW.id); END"
        )
        c.execute("INSERT INTO read_index VALUES('kept')")
        c.execute("INSERT INTO read_deps VALUES(?,'kept')", ("c:" + room,))
    complete(api, machine, attempt)
    (reply,) = replies(api)
    refs = json.loads(reply["refs"])
    assert refs["run"] == {"job_id": attempt["job_id"], "attempt_id": attempt["id"]}
    assert refs["answers"] == [first["id"], folded["id"]] and refs["turn_id"] == attempt["id"]
    assert sql(api, "SELECT id FROM refs_rewritten") == []
    told = sql(api, "SELECT kind FROM changes WHERE topic='messages' AND subject_id=?", (reply["id"],))
    assert [row["kind"] for row in told] == ["insert"]
    assert sql(api, "SELECT key FROM read_index WHERE key='kept'")
    assert sql(api, "SELECT writes FROM attempts WHERE id=?", (attempt["id"],))[0]["writes"] == 1


def test_a_run_that_posts_no_reply_counts_no_write(api):
    machine, _, attempt = setup_attempt(api)
    begin(api, machine, attempt)
    complete(api, machine, attempt, "")
    assert replies(api) == []
    assert not sql(api, "SELECT writes FROM attempts WHERE id=?", (attempt["id"],))[0]["writes"]


def test_a_completion_stays_within_its_statements(api, monkeypatch):
    """The ceilings leave room for three statements more, and none for a reply written in two steps again."""
    machine, _, attempt = setup_attempt(api)
    begin(api, machine, attempt)
    ran, whole_write = [], execution.Execution.complete
    with traced(api) as seen:

        def cut(self, *args, **kwargs):
            first = len(seen)
            done = whole_write(self, *args, **kwargs)
            ran.extend(seen[first:])
            return done

        monkeypatch.setattr(execution.Execution, "complete", cut)
        complete(api, machine, attempt)
    inside, whole = alone(ran), alone(seen)
    counts = {
        "complete": len(inside),
        "request": len(whole),
        "attempt_updates": len([s for s in whole if s.startswith("UPDATE attempts")]),
        "reply_rewrites": len([s for s in inside if s.startswith("UPDATE messages SET refs")]),
        "watch_searches": len([s for s in inside if WATCHES in s]),
        "delivery_readbacks": len([s for s in inside if "FROM message_deliveries WHERE message_id=" in s]),
        "trigger_steps": len(ran) - len(inside),
    }
    assert counts["attempt_updates"] <= 2 and counts["complete"] <= 102 and counts["request"] <= 139, counts
    assert (counts["reply_rewrites"], counts["watch_searches"], counts["delivery_readbacks"]) == (0, 0, 0), counts


# Whom a stamped reply wakes.


def test_a_stamped_reply_about_an_incident_waits_for_a_following_bot_as_a_plain_post_does(api):
    thread = new_thread(api, members=("human:ben", "bot:ops", "bot:cpo"))
    with api.app.state.store.transaction() as c:
        incident = H.task_create(c, "human:ben", "Restore sign-in", "Repair the outage", "bot:ops", labels=["incident"])
        threads.follow(c, threads.actor_viewer(c, "bot:cpo"), thread["id"], notify="live")
    # News of an incident wakes a bot, words from another bot wait: a stamp taken for more than words starts a run.
    for refs in ({"turn_id": "a1"}, STAMP):
        reply = bot_post(api, "bot:ops", thread["id"], PLAIN, refs={"task": incident["id"], **refs})
        row = delivery(api, reply["id"], "bot:cpo")
        assert (row["reason"], row["mode"], row["carrier_id"]) == ("follower", "defer", None), refs


def test_only_the_servers_own_stamp_is_no_news_to_the_wake_rules(api):
    with api.app.state.store.transaction() as c:
        stamped = H.say(c, "bot:ops", "bot:cpo", "The page is ready.", refs=STAMP)
        assert stamped["refs"]["can_wait"] == "bot_to_bot"
        assert {k: stamped["refs"][k] for k in STAMP} == STAMP  # judged without it, stored with it
        for other in (
            {"run": STAMP["run"], "answers": ["m1"]},
            {**STAMP, "turn_id": "a2"},
            {"turn_id": "a1", "run": 1},
        ):
            sent = H.say(c, "bot:ops", "bot:cpo", "The page is ready.", refs=other)
            assert "can_wait" not in sent["refs"], other


# The search for a watch.


def watched(c, room, *, sender="human:ben", **refs):
    """A message the Assistant sent ops for ben and watches."""
    said = {"via": "assistant", "assistant_thread": "side", "watch": True, "quiet": True, **refs}
    return H._write_message(c, sender, "bot:ops", "When is it?", room, "say", said, None, None)


@pytest.fixture
def relayed(api, monkeypatch):
    """What each reply would tell which Assistant thread, instead of the telling."""
    told = []
    monkeypatch.setattr(
        task_effects,
        "_deliver_reply",
        lambda conn, person, thread, reply, watched: told.append((person, thread, reply["id"], watched)),
    )
    return told


def test_an_open_watch_hears_the_reply_under_it_with_no_search(api, relayed):
    room_id = post(api, "chat/ops", {"text": "Hello"}, token="ben-test")["conversation_id"]
    with traced(api) as seen, api.app.state.store.transaction() as c:
        room = H.conversation(c, room_id)
        watch = watched(c, room)
        plain = H.say(c, "human:ben", "bot:ops", "And this?", conversation_id=room_id)
        answered = watched(c, room, watch_answered="m0")
        for parent, heard in ((watch, True), (plain, False), (answered, False)):
            relayed.clear()
            seen.clear()
            reply = H.say(c, "bot:ops", "human:ben", "Monday.", conversation_id=room_id, in_reply_to=parent["id"])
            assert relayed == ([("human:ben", "side", reply["id"], [watch["id"]])] if heard else [])
            assert not [s for s in seen if WATCHES in s]
        # A reply to a message this one cannot place answers no watch, so nothing is searched either.
        relayed.clear()
        seen.clear()
        task_effects.relay_assistant_reply(c, {**reply, "in_reply_to": "gone"}, room)
        assert relayed == [] and not [s for s in seen if WATCHES in s]


VARIANTS = {
    "open": ({}, {}),
    "one": ({"watch": 1}, {}),
    "text": ({"watch": "1"}, {}),
    "off": ({"watch": False}, {}),
    "two": ({"watch": 2}, {}),
    "by hand": ({"via": "token"}, {}),
    "no thread": ({"assistant_thread": None}, {}),
    "answered": ({"watch_answered": "m0"}, {}),
    "deleted": ({}, {"deleted_at": "2026-12-01"}),
    "hidden": ({}, {"hidden_at": "2026-12-01"}),
    "superseded": ({}, {"superseded_at": "2026-12-01"}),
    "its own": ({}, {"sender_id": "bot:ops"}),
}


def test_a_watch_read_as_a_message_is_open_exactly_when_the_stored_row_is(api):
    """The two copies of the conditions: `_open_watch`, and the index's, which the search repeats."""
    room_id = post(api, "chat/ops", {"text": "Hello"}, token="ben-test")["conversation_id"]
    found = {}
    with api.app.state.store.transaction() as c:
        for name, (refs, columns) in VARIANTS.items():
            made = watched(c, H.conversation(c, room_id), **refs)["id"]
            for column, value in columns.items():
                c.execute(f"UPDATE messages SET {column}=? WHERE id=?", (value, made))
            row = H.message(c, made, include_deleted=True)
            where = c.execute("SELECT sql FROM sqlite_master WHERE name='messages_assistant_watch'").fetchone()[0]
            stored = c.execute(
                f"SELECT 1 FROM messages WHERE id=? AND sender_id<>'bot:ops' AND {where.split('WHERE', 1)[1]}", (made,)
            ).fetchone()
            found[name] = task_effects._open_watch(row, "bot:ops")
            assert found[name] is bool(stored), name
    assert [name for name, is_open in found.items() if is_open] == ["open", "one"]


def test_the_search_for_a_task_or_chat_watch_finds_it_through_its_index_with_and_without_statistics(api, relayed):
    task = post(api, "tasks", {"owner": "ops", "title": "Set the date"}, token="ben-test")
    room_id = post(api, "chat/ops", {"text": "Hello"}, token="ben-test")["conversation_id"]

    def searches(c, seen):
        """The two searches a reply makes, each checked to find its watch, as the statements SQLite ran."""
        made = []
        room, of_task = H.conversation(c, room_id), H.conversation(c, H.task(c, task["id"])["conversation_id"])
        for conv, refs in ((room, {}), (of_task, {"task": task["id"], "comment": 1})):
            watch = watched(c, conv, **refs)
            relayed.clear()
            seen.clear()
            reply = H._write_message(c, "bot:ops", "human:ben", "Monday.", conv, "say", refs, None, None)
            assert [(r[0], r[2]) for r in relayed] == [("human:ben", reply["id"])] and watch["id"] in relayed[0][3]
            found = [s for s in seen if WATCHES in s and not s.startswith("--")]
            assert len(found) == 1
            made += found
        return made

    def plans(c, statements):
        return [[row[3] for row in c.execute("EXPLAIN QUERY PLAN " + s)][0] for s in statements]

    chat = "SEARCH m USING INDEX messages_assistant_watch (conversation_id=? AND sender_id=?)"
    with traced(api) as seen, api.app.state.store.transaction() as c:
        found = searches(c, seen)
        assert plans(c, found) == [chat, "SCAN m USING INDEX messages_assistant_watch"]
        for n in range(300):  # a long chat and a long task, with a few watches among them
            conv = room_id if n % 2 else H.task(c, task["id"])["conversation_id"]
            refs = {"task": task["id"], "comment": 1}
            if n % 50 == 0:
                refs |= {"via": "assistant", "watch": True, "assistant_thread": "side"}
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
                "VALUES(?,?,'human:ben','bot:ops','say','More.',?,?)",
                (f"more-{n}", conv, json.dumps(refs), H.now()),
            )
        c.execute("ANALYZE")
        assert c.execute("SELECT 1 FROM sqlite_stat1 WHERE idx='messages_assistant_watch'").fetchone()
        assert plans(c, searches(c, seen)) == [chat, "SCAN m USING INDEX messages_assistant_watch"]


# What a write no longer reads back.


def test_a_delivery_is_made_once_and_a_repeat_names_the_first(api):
    thread = new_thread(api, audience="company")
    message = bot_post(api, "bot:ops", thread["id"], "One for @ben")
    first = delivery(api, message["id"], "human:ben")["id"]
    with api.app.state.store.transaction() as c:
        row, root = threads.thread_row(c, thread["id"]), threads.root_of(c, thread["id"])
        assert threads._insert_delivery(c, message, "human:ben", row, root, "queue", "mention") == first
        made = threads._insert_delivery(c, message, "human:cara", row, root, "queue", "mention")
    assert delivery(api, message["id"], "human:cara")["id"] == made != first


def test_a_dms_owner_is_known_from_the_row_the_caller_holds_or_from_the_store(api):
    dm = api.post("/api/v2/threads/dm", json={"members": ["bot:ops"], "text": "Hello"}, headers=headers("ben-test"))
    with api.app.state.store.transaction() as c:
        whole = threads.thread_row(c, dm.json()["id"])
        c.execute("DELETE FROM messages WHERE conversation_id=?", (whole["id"],))  # only its owner says who opened it
        partial = {k: v for k, v in whole.items() if k != "owner_id"}
        for held in (whole, partial):
            answers = [
                threads.solicited(c, held, "bot:ops", who, addressed=False) for who in (whole["owner_id"], "human:x")
            ]
            assert answers == [bool(whole["owner_id"]), False]


def test_the_install_id_is_the_one_stored_now(api):
    with api.app.state.store.transaction() as c:
        for install in ("one", "two"):  # changed inside one transaction: a kept answer would be the old one
            c.execute(
                "INSERT INTO registry_metadata VALUES('usage-count',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({"install_id": install}),),
            )
            assert threads.install_id(c) == install and threads.install_id(c) == install
