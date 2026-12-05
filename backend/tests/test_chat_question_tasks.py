"""A bot's ❓ in its direct chat with a person waits on a private task of the two of them (question_marks.dm_task), so
Needs you lists every new ❓ with a task; a ❓ from before that has none is still listed and cleared by a reply.
Synthetic rows only: the fictional company's people and bots."""

from backend import hubdb as H
from backend import question_marks as Q
from backend.tests.helpers.api import as_member, get, headers, restrict
from backend.tests.helpers.org_rule_check import ruled, sql  # noqa: F401 - fixtures

ASKED = "Should the launch note go out on Friday?"


def ask(api, key=None, text=ASKED):
    r = api.post("/api/v2/questions", json={"to": "ana", "text": text}, headers=headers("ops-test", key=key))
    assert r.status_code == 200, r.text
    return r.json()


def needs(api, token):
    return get(api, "needs-you", token=token)["items"]


def test_a_question_in_a_direct_chat_waits_on_a_private_task_only_the_two_of_them_read(ruled):
    api, _ = ruled
    queued = "SELECT id FROM jobs WHERE bot_id='ops' AND state='queued'"
    before = sql(api, queued)
    said = ask(api)
    task_id, mark = said["task_id"], said["question"]
    assert sql(api, queued) == before  # the task waits on Ana: its filing wakes no run of the bot
    [row] = sql(api, "SELECT task_id, conversation_id FROM question_marks WHERE id=?", (mark["id"],))
    assert row == {"task_id": task_id, "conversation_id": said["conversation_id"]}  # asked in the chat, on the task
    assert not sql(api, "SELECT id FROM question_marks WHERE coalesce(task_id,'')=''")  # no taskless row
    [task] = sql(api, "SELECT private, owner_id FROM tasks WHERE id=?", (task_id,))
    assert task["private"] and task["owner_id"] == "bot:ops"  # Ana reads the bot's work: the bot holds it
    with api.app.state.store.read() as c:
        assert H.refs_task_id(H._json(H.message(c, said["id"])["refs"], {})) == task_id

    [item] = [it for it in needs(api, "ana-test") if it["kind"] == "question"]
    assert item["task_id"] == task_id and item["id"] == "qmark:" + mark["id"]
    assert api.get(f"/api/v2/tasks/{task_id}", headers=headers()).status_code == 200
    # Ben reads neither the task nor the question
    assert api.get(f"/api/v2/tasks/{task_id}", headers=headers("ben-test")).status_code == 404
    assert task_id not in str(needs(api, "ben-test")) and ASKED not in str(needs(api, "ben-test"))

    r = api.post(f"/api/v2/threads/{said['conversation_id']}/messages", json={"text": "Yes"}, headers=headers())
    assert r.status_code == 200, r.text
    assert sql(api, "SELECT cleared_reason FROM question_marks WHERE id=?", (mark["id"],))[0]["cleared_reason"] == (
        "replied"
    )


def test_a_retry_files_no_second_task(ruled):
    api, _ = ruled
    first = ask(api, key="ask-once")
    again = ask(api, key="ask-once")
    assert again["task_id"] == first["task_id"] and again["id"] == first["id"]
    with api.app.state.store.transaction() as c:
        message = H.message(c, first["id"])
        assert Q.dm_task(c, "bot:ops", "human:ana", message)["id"] == first["task_id"]
    assert len(sql(api, "SELECT id FROM events WHERE action=?", (Q.QUESTION_TASK,))) == 1
    # the same words asked again later are a new question, on a task of its own
    assert ask(api)["task_id"] != first["task_id"]


def test_a_question_from_before_with_no_task_is_still_listed_and_a_reply_clears_it(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:
        said = H.say(c, "bot:ops", "human:ana", "Which venue should the dinner use?")
        mark = Q.mark(c, "bot:ops", said["id"], "human:ana")
    assert not mark["task_id"]
    [item] = [it for it in needs(api, "ana-test") if it["kind"] == "question"]
    assert item["id"] == "qmark:" + mark["id"] and not item.get("task_id")
    r = api.post(f"/api/v2/threads/{mark['conversation_id']}/messages", json={"text": "The harbor"}, headers=headers())
    assert r.status_code == 200, r.text
    assert sql(api, "SELECT cleared_reason FROM question_marks WHERE id=?", (mark["id"],))[0]["cleared_reason"] == (
        "replied"
    )
    assert not [it for it in needs(api, "ana-test") if it["kind"] == "question"]


def test_a_person_who_may_not_read_the_bot_holds_the_task_themselves(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"people": ["cara"]}, read={"people": ["ana"]}, write={"people": ["ana"]})
    r = api.post("/api/v2/questions", json={"to": "cara", "text": ASKED}, headers=headers("ops-test"))
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    [task] = sql(api, "SELECT private, owner_id FROM tasks WHERE id=?", (task_id,))
    assert task == {"private": 1, "owner_id": "human:cara"}
    [item] = [it for it in needs(api, "cara-test") if it["kind"] == "question"]
    assert item["task_id"] == task_id


def status(api, task_id):
    return sql(api, "SELECT status FROM tasks WHERE id=?", (task_id,))[0]["status"]


def settled(api, task_id):
    return [
        r["detail"]
        for r in sql(api, "SELECT detail FROM events WHERE action='question.task.settled' AND target=?", (task_id,))
    ]


def test_a_manager_who_may_not_read_the_chat_reads_no_word_of_the_question_on_its_task(ruled):
    """When the bot's manager cannot read the direct chat (e.g. Guard S1 personal-tainted), they still read the bot's
    private task (via a live browser session under Guard S4), and the task names the person, never the question —
    its wait, chat and context carry none of the words."""
    from backend.auth import Identity

    api, _ = ruled
    as_member(api, "ben@acme.example")
    api.app.state.store.settings.test_identities["ben-browser"] = Identity(
        "human:ben", "human", "ben@acme.example", via_proxy=True, direct_human=True
    )
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='ops'")
    r = api.post("/api/v2/questions", json={"to": "cara", "text": ASKED}, headers=headers("ops-test"))
    assert r.status_code == 200, r.text
    said = r.json()
    task_id = said["task_id"]
    # Guard S4: non-browser API token never gets manager chain read on the chat or the private task.
    assert api.get(f"/api/v2/threads/{said['conversation_id']}", headers=headers("ben-test")).status_code == 404
    assert api.get(f"/api/v2/tasks/{task_id}", headers=headers("ben-test")).status_code == 404
    # Wave 1a-3: untainted bot DM is readable by the bot's manager in a live browser session;
    # tainting the chat (Guard S1) closes the chat to Ben while keeping his manager read on the bot's task.
    assert api.get(f"/api/v2/threads/{said['conversation_id']}", headers=headers("ben-browser")).status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET personal_tainted=1 WHERE id=?", (said["conversation_id"],))
    assert api.get(f"/api/v2/threads/{said['conversation_id']}", headers=headers("ben-browser")).status_code == 404
    seen = api.get(f"/api/v2/tasks/{task_id}", headers=headers("ben-browser"))
    assert seen.status_code == 200, "the manager reads the bot's task"
    for path in ("", "/comments", "/asks", "/context", "/questions"):
        r = api.get(f"/api/v2/tasks/{task_id}{path}", headers=headers("ben-browser"))
        assert "launch note" not in r.text.lower(), path
    assert "launch note" not in str(needs(api, "ben-browser")).lower()
    assert sql(api, "SELECT title, body FROM tasks WHERE id=?", (task_id,)) == [
        {"title": "A question for Cara", "body": ""}
    ]
    # Cara reads the chat: her task shows the question, and so does her Needs you
    [wait] = get(api, f"tasks/{task_id}", token="cara-test")["task"]["waits"]
    assert wait["line"] == ASKED
    assert [it["line"] for it in needs(api, "cara-test") if it["kind"] == "question"] == [ASKED]


def test_a_three_way_dm_is_no_private_task_of_two(ruled):
    api, _ = ruled
    group = api.post(
        "/api/v2/threads/dm", json={"members": ["human:ben", "bot:ops"], "title": "Launch trio"}, headers=headers()
    ).json()
    r = api.post(
        "/api/v2/questions",
        json={"to": "ana", "text": ASKED, "conversation_id": group["id"]},
        headers=headers("ops-test"),
    )
    assert r.status_code == 200, r.text
    assert "task_id" not in r.json()
    assert not sql(api, "SELECT id FROM events WHERE action=?", (Q.QUESTION_TASK,))
    assert sql(api, "SELECT task_id FROM question_marks WHERE id=?", (r.json()["question"]["id"],)) == [{"task_id": ""}]


def test_a_migrated_personal_chat_of_the_two_is_a_private_task_of_two(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:
        room = H.open_conversation(
            c, "human:ana", ["human:ana", "bot:ops"], scope="personal", owner_actor="human:ana", room_key="ops"
        )
        c.execute("UPDATE conversations SET audience=NULL WHERE id=?", (room["id"],))
        said = H.say(c, "bot:ops", "human:ana", ASKED, conversation_id=room["id"])
        mark, task = Q.mark_dm(c, "bot:ops", said, "human:ana")
    assert task and mark["task_id"] == task["id"] and mark["conversation_id"] == room["id"]


def test_a_reply_in_the_chat_ends_the_question_task_and_names_the_reply(ruled):
    api, _ = ruled
    said = ask(api)
    r = api.post(f"/api/v2/threads/{said['conversation_id']}/messages", json={"text": "Yes"}, headers=headers())
    assert r.status_code == 200, r.text
    assert status(api, said["task_id"]) == "done"
    assert [H._json(d, {}) for d in settled(api, said["task_id"])] == [{"reason": "replied", "reply": r.json()["id"]}]


def test_a_newer_question_or_a_take_back_closes_the_task_it_leaves(ruled):
    api, _ = ruled
    first = ask(api)
    second = ask(api, text="And should it name the venue?")
    assert second["task_id"] != first["task_id"]
    assert (status(api, first["task_id"]), status(api, second["task_id"])) == ("closed", "open")
    assert [H._json(d, {})["reason"] for d in settled(api, first["task_id"])] == ["replaced"]
    r = api.delete(f"/api/v2/questions/{second['question']['id']}", headers=headers("ops-test"))
    assert r.status_code == 200, r.text
    assert status(api, second["task_id"]) == "closed"
    assert [H._json(d, {})["reason"] for d in settled(api, second["task_id"])] == ["taken_back"]
    assert not [it for it in needs(api, "ana-test") if it.get("task_id") in (first["task_id"], second["task_id"])]
