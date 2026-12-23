"""A chat's Outline and a person's Slack DMs read what their rows need together, in one snapshot. Every row still passes
the checks it passed one at a time, and the answers stay the same."""

import json

from backend import rooms, task_privacy, threads
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, unrelated_task_managers
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

BOT = "bot:ops"
CARA = Identity("human:cara", "human", "cara@acme.example")
AT = "2026-11-18T10:00:00.000000Z"


def chat(c):
    """A new chat of Cara's with the bot."""
    return threads.create(c, CARA, title="Chat", audience="personal", members=[BOT])["id"]


def tagged_task(c, title, requester="human:ana", private=False):
    """A task's id. It carries a tag, so a read of its tags finds one."""
    tid = H.task_create(c, requester, title, "Body", BOT, private=private, lint=False)["id"]
    c.execute(
        "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)", ("tag-" + tid, tid, title, AT, AT)
    )
    c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (tid, "tag-" + tid))
    return tid


def say(c, cid, body, *, sender=CARA.actor, **columns):
    row = {
        "id": H.new_id(),
        "conversation_id": cid,
        "sender_id": sender,
        "kind": "say",
        "body": body,
        "created_at": AT,
        **columns,
    }
    row["refs"] = json.dumps(row.get("refs") or {})
    c.execute(f"INSERT INTO messages({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
    return row["id"]


def outline(api, cid):
    return traced(api, lambda: get(api, f"conversations/{cid}/outline", "cara-test")["prompts"])


def count(statements, text):
    return sum(text in s for s in statements)


def test_the_outline_keeps_its_order_its_excerpts_and_what_its_reader_may_not_see(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        cid = chat(c)
        release, mine = tagged_task(c, "Release"), tagged_task(c, "My review", CARA.actor, private=True)
        hidden = tagged_task(c, "Hidden plan", private=True)
        shown = [
            (say(c, cid, "Check   the\nrelease", refs={"task": release}), "Check the release", (release, "Release")),
            (say(c, cid, "a" * 140, sender="human:ana"), "a" * 140, None),
            (say(c, cid, "b" * 138 + " cc", refs={"task": [mine]}), "b" * 138 + "…", (mine, "My review")),
        ]
        secret = say(c, cid, "Hidden words", sender="human:ana", refs={"task": hidden})
        say(c, cid, "A reply to it", in_reply_to=secret)
        say(c, cid, "Goal", refs={"goal_action": "set"})
        say(c, cid, "Upkeep", refs={"maintenance": True})
        say(c, cid, "Taken back", deleted_at=AT)
        say(c, cid, "An answer", sender=BOT)
        shown += [(say(c, cid, f"Prompt {n}"), f"Prompt {n}", None) for n in range(10)]
    expected = [
        {"id": mid, "created_at": AT, "task": task and {"id": task[0], "title": task[1]}, "text": text}
        for mid, text, task in shown
    ]
    assert outline(api, cid)[0] == expected

    # A task its reader may not open is left out, title and all; the prompt they may read stays.
    allowed = task_privacy.task_readable
    monkeypatch.setattr(task_privacy, "task_readable", lambda c, who, t: t["id"] != mine and allowed(c, who, t))
    assert outline(api, cid)[0] == [{**row, "task": None} if row["text"][0] == "b" else row for row in expected]


def test_the_outline_reads_its_messages_and_tasks_together_however_many_prompts(api):
    sizes = (1, 3, 10)
    with api.app.state.store.transaction() as c:
        chats = {prompts: chat(c) for prompts in sizes}
        for prompts, cid in chats.items():
            for n in range(prompts):
                say(c, cid, f"Prompt {n}", refs={"task": tagged_task(c, f"Task {n} of {prompts}")})
    reads = {}
    for prompts, cid in chats.items():  # the first also reads what every request shares
        found, statements = outline(api, cid)
        assert [p["task"]["title"] for p in found] == [f"Task {n} of {prompts}" for n in range(prompts)]
        assert count(statements, "task_tags") == count(statements, "FROM messages WHERE id=") == 0
        reads[prompts] = count(statements, "FROM tasks"), count(statements, "FROM messages")
    assert reads[3] == reads[10]


def test_the_outline_reads_past_hidden_prompts_to_five_hundred_and_no_further(api):
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        cid, hidden = chat(c), tagged_task(c, "Hidden plan", private=True)
        ids = [say(c, cid, f"Prompt {n}") for n in range(505)]
        for n in range(4):
            say(c, cid, f"Hidden {n}", sender="human:ana", refs={"task": hidden})
    found, statements = outline(api, cid)
    assert [p["id"] for p in found] == ids[-500:]
    assert count(statements, "FROM messages WHERE id=") == 0


def slack_dm(c, bot, cid, hour, routed=True):
    """The Slack DM behind a conversation, last used at `hour`. One nobody wrote in yet sorts by when it was made."""
    at = f"2026-11-18T{hour:02}:00:00Z"
    c.execute(
        "INSERT INTO slack_threads(channel,thread_ts,bot,conversation_id,created_at,last_routed_at) VALUES(?,'',?,?,?,?)",
        ("D" + bot, bot, cid, at if not routed else "2026-01-01T00:00:00Z", at if routed else None),
    )


def test_a_persons_slack_dms_are_checked_together_and_answer_as_one_at_a_time(api):
    with api.app.state.store.transaction() as c:
        room = {
            bot: rooms.personal_room(c, CARA.actor, bot, "Chat")["id"]
            for bot in ("ops", "cpo", "product-design", "finance")
        }
        said = {bot: say(c, cid, f"Hello from {bot}", sender="bot:" + bot) for bot, cid in room.items()}
        c.execute("UPDATE conversations SET last_message_at=NULL WHERE id=?", (room["cpo"],))
        c.execute("UPDATE conversations SET last_message_at=? WHERE id=?", (AT, room["ops"]))
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (AT, room["finance"]))
        c.execute("UPDATE bots SET state='archived' WHERE id='product-design'")
        # Cara is named in it and is no member, so she does not read it.
        c.execute(
            "INSERT INTO conversations(id,kind,audience,participants,created_at) VALUES('left','chat','members',?,?)",
            (json.dumps([CARA.actor, "bot:inbox"]), AT),
        )
        slack_dm(c, "ops", room["ops"], 8)
        slack_dm(c, "cpo", room["cpo"], 12)
        slack_dm(c, "product-design", room["product-design"], 10, routed=False)
        slack_dm(c, "finance", room["finance"], 14)
        slack_dm(c, "inbox", "left", 15)
        slack_dm(c, "gone", room["ops"], 6)  # a bot no longer here goes by its id
        names = {row["id"]: row["display_name"] for row in c.execute("SELECT id,display_name FROM bots")}
        last = {row["id"]: row["last_message_at"] for row in c.execute("SELECT id,last_message_at FROM conversations")}

    def read():
        return traced(api, lambda: get(api, "humans/cara/slack", "cara-test"))

    read()  # every bot's name is shared from here
    found, statements = read()
    assert found["person"] == "cara"
    messages = [[m["id"] for m in t.pop("messages")] for t in found["threads"]]
    assert messages == [[said["cpo"]], [said["product-design"]], [said["ops"]], [said["ops"]]]
    assert found["threads"] == [
        {
            "bot": bot,
            "display_name": names.get(bot) or bot,
            "conversation_id": room[home],
            "channel": "D" + bot,
            "last_message_at": last[room[home]] or routed,
        }
        for bot, home, routed in (
            ("cpo", "cpo", "2026-11-18T12:00:00Z"),
            ("product-design", "product-design", None),
            ("ops", "ops", None),
            ("gone", "ops", None),
        )
    ]
    assert count(statements, "SELECT * FROM bots WHERE id=") == 0
    assert count(statements, "SELECT * FROM conversations WHERE id=") == 0
    assert count(statements, "SELECT * FROM conversations WHERE id IN") == 1
    assert get(api, "humans/ben/slack", "ben-test") == {"person": "ben", "threads": []}
