"""Who can see a private task: its reader list (people, bots, groups) through the API, the CLI and MCP, and the one
person a private task with no person on it reaches through its owning bot's hand-off (Dev 172)."""

import json

import pytest

from backend import task_relations as TR
from backend.store import H
from backend.tests.helpers.api import get, headers, post, put
from backend.tests.helpers.tasks_board import bot_token
from backend.tests.helpers.task_readers import carry, dry_run, run_on, subtask, task


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def readers(api, tid):
    return {
        person
        for person, token in (("ana", "ana-test"), ("ben", "ben-test"), ("cara", "cara-test"))
        if api.get("/api/v2/tasks/" + tid, headers=headers(token)).status_code == 200
    }


def asked(api, task, person="human:ben"):
    """The comments on `task` that ask the person and wait for their reply (backend/person_asks.py `mention`)."""
    from backend import person_asks

    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT m.id FROM messages m JOIN tasks t ON t.conversation_id = m.conversation_id WHERE t.id=? "
            "AND json_valid(m.refs) AND json_extract(m.refs, '$.asks')=? ORDER BY m.rowid",
            (task["id"], person),
        ).fetchall()
        return [r[0] for r in rows if person_asks.open_mention(c, r[0])]


def answer_ask(api, task, words, token="ben-test"):
    """Ben answers the question the bot's subtask asks him (backend/person_asks.py): his Reply on the task's chat
    answers it."""
    [said] = asked(api, task)
    post(api, f"tasks/{task['id']}/comments", {"text": words, "in_reply_to": said}, token)
    assert asked(api, task) == []


def question(api, row, to, text):
    """The owning bot asks `to` on the task: its comment there that @mentions them (backend/person_asks.py `mention`).
    The refusal's words, or "" when it is asked."""
    from backend import person_asks

    try:
        with api.app.state.store.transaction() as c:
            person_asks.mention(c, "bot:ops", row["id"], "human:" + to, text)
    except Exception as refused:  # noqa: BLE001 - the refusal is what the test reads
        return str(refused)
    return ""


def sql_sees(api, token, words):
    """Whether `words` reach this person through SQL: a task's title, or its chat, where what it asks is the first
    message."""
    seen = ""
    for sql in ("SELECT id,title FROM tasks", "SELECT body FROM messages"):
        r = api.post("/api/v2/sql", json={"sql": sql}, headers=headers(token))
        assert r.status_code == 200, r.text
        seen += r.text
    return words in seen


@pytest.mark.parametrize("requester", ["bot:cpo", "bot:ops"])  # another bot's task, and a bot's task to itself
def test_private_bot_task_reaches_one_named_person_and_nobody_else(api, requester):
    above = task(api, "bot:cpo", "bot:cpo", "Zip advisory intake")
    row = task(api, requester, "bot:ops", "Zip triage", parent=above["id"])
    sibling = task(api, "bot:ops", "bot:ops", "Zip lockfile scan", parent=row["id"])
    attempt = run_on(api)
    assert readers(api, row["id"]) == set()
    body = subtask(row["id"], "ben")

    # Dry-run says what the create does: no privacy refusal, then the create goes through.
    assert not [p for p in dry_run(api, body, attempt["token"]) if "rivate" in p]
    child = post(api, "tasks", body, attempt["token"])
    # The bot's own subtask, with its question to Ben (backend/person_asks.py).
    assert child["private"] and child["owner_id"] == "bot:ops" and child["requester_id"] == "bot:ops"
    assert asked(api, child)

    # Ben, and only Ben, now reads the task and the subtask; its history says who it reached.
    assigned_readers = ["bot:ops"] if requester != "bot:ops" else []
    assert get(api, "tasks/" + row["id"], "ben-test")["task"]["readers"] == [*assigned_readers, "human:ben"]
    assert readers(api, row["id"]) == {"ben"} and readers(api, child["id"]) == {"ben"}
    assert row["id"] in {t["id"] for t in get(api, "tasks", "ben-test")["tasks"]}
    assert row["id"] not in {t["id"] for t in get(api, "tasks", "cara-test")["tasks"]}
    assert sql_sees(api, "ben-test", "Confidential: Zip triage.")
    assert not sql_sees(api, "cara-test", "Confidential: Zip triage.")
    assert not sql_sees(api, "ana-test", "Confidential: Zip triage.")
    events = get(api, "tasks/" + row["id"], "ben-test")["events"]
    assert any(e["field"] == "reader" and e["new"] == "human:ben" and e["actor"] == "bot:ops" for e in events)

    # Ben reads that one task: not the task above it, nor its other subtasks.
    assert readers(api, above["id"]) == set() and readers(api, sibling["id"]) == set()
    assert not sql_sees(api, "ben-test", "Confidential: Zip advisory intake.")
    assert not sql_sees(api, "ben-test", "Confidential: Zip lockfile scan.")

    # A second, different person gets their own private subtask, and reads that alone: the task stays Ben's.
    other = subtask(row["id"], "cara", title="Approve the zip triage plan again")
    assert not [p for p in dry_run(api, other, attempt["token"]) if "rivate" in p]
    second = post(api, "tasks", other, attempt["token"])
    assert second["private"] and readers(api, second["id"]) == {"cara"}
    assert readers(api, row["id"]) == {"ben"}


def test_the_readers_answer_comes_back_to_the_task_and_nowhere_wider(api):
    row = task(api, "bot:cpo", "bot:ops", "Zip triage")
    attempt = run_on(api)
    child = post(api, "tasks", subtask(row["id"], "ben"), attempt["token"])
    answer_ask(api, child, "Approved: go with the plan.")
    # Ben's answer wakes the bot that owns the subtask, which can act on its task with it: its turn on it again.
    with api.app.state.store.read() as c:
        queued = c.execute(
            "SELECT m.refs FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id='ops' AND j.state='queued'"
        ).fetchall()
    assert any(json.loads(r[0] or "{}").get("task") == child["id"] for r in queued), queued
    answer = attempt  # the run that asked him, still going: its reply at the end is posted on its task
    # ...but not past the task's own readers.
    r = api.post(
        "/api/v2/messages",
        json={"to": "cara", "text": "Ben approved.", "refs": {"task": row["id"]}},
        headers=headers(answer["token"]),
    )
    assert r.status_code == 403, r.text


def test_a_hand_off_under_a_person_s_private_task_files_the_subtask_alone(api):
    # A person's private task above: its work does not widen to someone who cannot read it, but the subtask is filed.
    above = task(api, "human:cara", "bot:cpo", "Cara's vendor dispute")
    row = task(api, "bot:cpo", "bot:ops", "Dispute triage", parent=above["id"])
    attempt = run_on(api)
    body = subtask(row["id"], "ben")
    assert not [p for p in dry_run(api, body, attempt["token"]) if "rivate" in p]
    child = post(api, "tasks", body, attempt["token"])
    assert child["private"] and readers(api, child["id"]) == {"ben"}
    assert readers(api, row["id"]) == set() and readers(api, above["id"]) == {"cara"}


def test_only_the_owning_bot_brings_a_person_in(api):
    row = task(api, "bot:cpo", "bot:ops", "Zip triage")
    child = post(api, "tasks", subtask(row["id"], "ben"), bot_token(api, "cpo"))
    assert child["owner_id"] == "bot:cpo"  # its own subtask, with its question to Ben
    # The requester bot's hand-off goes on as before (the subtask alone), and makes nobody a reader of the task.
    assert readers(api, row["id"]) == set()


def test_an_ask_reaches_only_a_reader_and_reassignment_keeps_the_readers(api):
    """A question (a comment that @mentions them) on a private task makes nobody a reader (task_engine.not_shared): the
    owning bot's sub-task brings the one person in (Dev 172), a question then reaches them, and one to anyone else is refused with the fix."""
    row = task(api, "bot:cpo", "bot:ops", "Zip triage")
    attempt = run_on(api)

    def ask(to):
        return question(api, row, to, "Approve the plan? It decides what ships next.")

    refused = ask("ben")
    assert "Ben can't see" in refused and "Ask " in refused and "Who can see" not in refused, refused
    assert readers(api, row["id"]) == set()
    card = post(api, "tasks", subtask(row["id"], "ben"), attempt["token"])
    assert card["private"] and card["requester_id"] == "bot:ops"
    assert readers(api, row["id"]) == {"ben"} and readers(api, card["id"]) == {"ben"}
    assert ask("ben") == ""
    assert "Cara can't see" in ask("cara")
    assert readers(api, row["id"]) == {"ben"}
    with api.app.state.store.transaction() as c:
        H.task_reassign(c, "bot:cpo", row["id"], "bot:cpo", "Cpo takes it back", H.task(c, row["id"])["version"])
    assert readers(api, row["id"]) == {"ben"}


def test_a_reader_who_cannot_read_the_bots_opens_that_task_and_no_other_work_of_theirs(api):
    for slug in ("cpo", "ops"):
        current = get(api, f"bots/{slug}/access", "ana-test")
        put(
            api,
            f"bots/{slug}/access",
            {
                "see": {"everyone": True},
                "read": {"people": ["ana", "ben"]},
                "write": {"everyone": True},
                "revision": current["revision"],
            },
        )
    other = post(api, "tasks", {"owner": "ops", "title": "Ops weekly sweep", "body": "Routine."})
    row = task(api, "bot:cpo", "bot:ops", "Zip triage")
    attempt = run_on(api)
    post(api, "tasks", subtask(row["id"], "cara"), attempt["token"])
    # Cara opens the task she was brought into, as its list and SQL already show it to her...
    assert readers(api, row["id"]) == {"cara"} and sql_sees(api, "cara-test", "Confidential: Zip triage.")
    assert api.get(f"/api/v2/tasks/{row['id']}/comments", headers=headers("cara-test")).status_code == 200
    # ...and nothing else of the bots she may not read.
    assert api.get("/api/v2/tasks/" + other["id"], headers=headers("cara-test")).status_code == 403


def test_the_readers_answer_clears_the_wait(api):
    row = task(api, "bot:cpo", "bot:ops", "Zip triage")
    attempt = run_on(api)
    card = post(api, "tasks", subtask(row["id"], "ben"), attempt["token"])
    from backend.waiting_on import waiting_on

    with api.app.state.store.read() as c:
        assert [(w.state, w.who) for w in waiting_on(c, row["id"])][:1] == [("tasks", card["id"])]
    answer_ask(api, card, "Approved.")
    with api.app.state.store.read() as c:
        # The subtask is the bot's: Ben's answer reaches it, and the bot closes its subtask, which ends the wait.
        assert [(w.state, w.who) for w in waiting_on(c, card["id"])][:1] == [("bot", "bot:ops")]
    post(
        api,
        "tasks/" + card["id"] + "/done",
        {"version": get(api, "tasks/" + card["id"], attempt["token"])["task"]["version"], "note": "Ben approved."},
        attempt["token"],
    )
    with api.app.state.store.read() as c:
        assert card["id"] not in {w.who for w in waiting_on(c, row["id"])}
        assert H.task(c, row["id"])["status"] == "open"


def test_a_run_carrying_work_the_person_cannot_read_reaches_them_on_its_own_task_only(api):
    own = task(api, "bot:ops", "bot:ops", "Zip triage")
    theirs = task(api, "human:cara", "bot:ops", "Cara's vendor dispute")
    attempt = run_on(api)
    carry(api, attempt, theirs)
    body = subtask(own["id"], "ben", body="Ben, approve the vendor dispute reply? If yes, I will send it.")
    child = post(api, "tasks", body, attempt["token"])
    # Ben reads his subtask and the task it hands off from; the other private work the run carries stays Cara's.
    assert child["private"] and readers(api, child["id"]) == {"ben"}
    assert readers(api, own["id"]) == {"ben"} and readers(api, theirs["id"]) == {"cara"}
    assert not sql_sees(api, "ben-test", "Confidential: Cara's vendor dispute.")
    assert question(api, own, "ben", "Send the reply? It decides what ships next.") == ""


def test_a_question_reaches_one_reader(api):
    """A question is a comment that @mentions the person: it goes only to someone who can read it already, and makes
    nobody a reader."""
    row = task(api, "bot:cpo", "bot:ops", "Zip triage")
    attempt = run_on(api)

    def ask(to):
        return question(api, row, to, "Ship the zip fix in the next release? It decides what ships next.")

    assert "Ben can't see" in ask("ben")
    assert readers(api, row["id"]) == set() and not get(api, "tasks", "ben-test")["tasks"]
    assert change(api, row["id"], {"add": ["ben"]}, attempt["token"]).status_code == 200
    assert ask("ben") == ""
    assert readers(api, row["id"]) == {"ben"}
    assert "Cara can't see" in ask("cara")
    assert readers(api, row["id"]) == {"ben"}


def who_sees(api, tid, token="ana-test"):
    return get(api, f"tasks/{tid}/readers", token)


def change(api, tid, body, token="ana-test", method="post"):
    return getattr(api, method)(f"/api/v2/tasks/{tid}/readers", json=body, headers=headers(token))


def test_who_can_see_add_remove_replace_and_history(api):
    row = task(api, "human:ana", "bot:ops", "Payroll review")
    assert who_sees(api, row["id"]) == {
        "private": True,
        "requester_id": "human:ana",
        "owner_id": "bot:ops",
        "assignee_id": None,  # an agent assignee reads nothing more
        "readers": ["bot:ops"],
        "shared_with": ["bot:ops"],
    }
    assert readers(api, row["id"]) == {"ana"}
    r = change(api, row["id"], {"add": ["ben"]})
    assert r.status_code == 200 and r.json()["readers"] == ["bot:ops", "human:ben"], r.text
    assert readers(api, row["id"]) == {"ana", "ben"} and sql_sees(api, "ben-test", "Confidential: Payroll review.")
    r = change(api, row["id"], {"add": ["cara", "ana"], "remove": ["ben"]})
    assert r.json()["readers"] == ["bot:ops", "human:cara"], r.text  # the requester reads it already
    assert readers(api, row["id"]) == {"ana", "cara"} and not sql_sees(api, "ben-test", "Confidential: Payroll")
    r = change(api, row["id"], {"readers": ["ben", "cara"]}, method="put")
    assert r.json()["readers"] == ["human:ben", "human:cara"], r.text
    assert who_sees(api, row["id"], "cara-test")["readers"] == ["human:ben", "human:cara"]
    events = [
        (e["old"], e["new"], e["actor"]) for e in get(api, "tasks/" + row["id"])["events"] if e["field"] == "reader"
    ]
    assert sorted(events, key=str) == sorted(
        [
            (None, "bot:ops", "human:ana"),
            (None, "human:ben", "human:ana"),
            ("human:ben", None, "human:ana"),
            (None, "human:cara", "human:ana"),
            ("bot:ops", None, "human:ana"),
            (None, "human:ben", "human:ana"),
        ],
        key=str,
    ), events
    # A reader who may not change the task does not change who sees it; nobody adds a name that is not on the team.
    r = change(api, row["id"], {"remove": ["ben"]}, "cara-test")
    assert r.status_code == 403, r.text
    r = change(api, row["id"], {"add": ["nobody-here"]})
    assert r.status_code in (404, 422) and "not a person, bot or group" in r.text, r.text
    assert who_sees(api, row["id"])["readers"] == ["human:ben", "human:cara"]
    # Somebody who cannot see it cannot read or change its list.
    with api.app.state.store.transaction() as c:
        H.set_task_readers(c, "human:ana", row["id"], replace=[])
    assert api.get(f"/api/v2/tasks/{row['id']}/readers", headers=headers("ben-test")).status_code in (403, 404)
    assert change(api, row["id"], {"add": ["ben"]}, "ben-test").status_code in (403, 404)


def test_a_company_task_is_public_and_has_no_reader_list(api):
    open_task = post(api, "tasks", {"owner": "ops", "title": "Ops weekly sweep", "body": "Routine."})
    assert who_sees(api, open_task["id"]) == {
        "private": False,
        "requester_id": "human:ana",
        "owner_id": "bot:ops",
        "assignee_id": None,
        "readers": [],
        "shared_with": [],
    }
    for method, body in (("post", {"add": ["ben"]}), ("put", {"readers": ["ben"]})):
        before = who_sees(api, open_task["id"])
        r = change(api, open_task["id"], body, method=method)
        assert r.status_code == 200 and r.json() == {**before, "note": "company task: visible to all"}, r.text
        assert who_sees(api, open_task["id"]) == before


def test_a_group_reads_through_whoever_is_in_it_now(api):
    gid = post(api, "groups", {"name": "Payroll desk", "add": {"people": ["cara"]}})["id"]
    row = task(api, "human:ana", "bot:ops", "Payroll review")
    assert change(api, row["id"], {"add": ["group:" + gid]}).json()["readers"] == ["bot:ops", "group:" + gid]
    assert readers(api, row["id"]) == {"ana", "cara"} and sql_sees(api, "cara-test", "Confidential: Payroll review.")
    r = api.patch(
        "/api/v2/groups/" + gid, json={"add": {"people": ["ben"]}, "remove": {"people": ["cara"]}}, headers=headers()
    )
    assert r.status_code == 200, r.text
    assert readers(api, row["id"]) == {"ana", "ben"}
    assert not sql_sees(api, "cara-test", "Confidential: Payroll review.")
    assert change(api, row["id"], {"add": ["group:no-such-group"]}).status_code in (404, 422)


def test_create_a_private_task_with_readers(api):
    made = post(
        api,
        "tasks",
        {
            "owner": "ops",
            "title": "Draft the offer letter",
            "body": "For the new hire.",
            "private": True,
            "readers": ["ben"],
        },
    )
    assert made["private"] and made["readers"] == ["human:ben", "bot:ops"]
    assert readers(api, made["id"]) == {"ana", "ben"}
    assert any(e["field"] == "reader" and e["new"] == "human:ben" for e in get(api, "tasks/" + made["id"])["events"])
    company_body = {
        "owner": "ops",
        "title": "Draft the offer letter again",
        "body": "Again.",
        "private": False,
        "readers": ["former-teammate"],
    }
    assert not dry_run(api, company_body, "ana-test")
    assert dry_run(api, {**company_body, "private": True}, "ana-test")
    created = post(api, "tasks", company_body)
    assert created["note"] == "company task: visible to all"
    assert not created["task"]["private"] and not created["task"]["readers"]


def test_create_with_readers_when_the_first_stage_makes_the_task_private(api):
    from backend import bot_settings
    from backend.tests.helpers import engine

    with api.app.state.store.transaction() as c:
        bot_settings.update(c, "ops", {"private_tasks_default": True})
        engine.pipeline(
            c,
            "sensitive",
            "Sensitive",
            (
                {
                    "name": "First check",
                    "owner": "bot:ops",
                    "requirements": [{"kind": "ok", "person": "human:ben", "line": "OK it"}],
                },
            ),
        )

    body = {
        "owner": "ana",
        "title": "Check the payroll draft",
        "body": "Confidential: confirm the figures.",
        "pipeline": "sensitive",
    }
    bad = {**body, "readers": ["unknown-reader"]}
    assert dry_run(api, bad, "ana-test")
    response = api.post("/api/v2/tasks", json=bad, headers=headers())
    assert response.status_code in (404, 422), response.text
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT id FROM tasks WHERE title=?", (body["title"],)).fetchone()

    with_reader = {**body, "readers": ["ben"]}
    preview = post(api, "tasks/dry-run", with_reader)
    assert preview["ok"] and preview["private_readers"]
    created = post(api, "tasks", with_reader)
    assert created["private_readers"] == preview["private_readers"]
    made = created["task"]
    assert made["private"] and made["owner_id"] == "bot:ops"
    assert made["readers"] == ["human:ben"]
    assert readers(api, made["id"]) == {"ana", "ben"}
    assert sql_sees(api, "ben-test", body["body"]) and not sql_sees(api, "cara-test", body["body"])


def test_shared_with_is_the_reader_list_by_its_newer_name(api):
    """`shared_with` sets and reads the same list as `readers` on create, the task read and the /readers routes;
    naming both with different people is refused and changes nothing."""
    body = {"owner": "ops", "title": "Draft the offer letter", "body": "For the new hire.", "private": True}
    made = post(api, "tasks", {**body, "shared_with": ["ben"]})
    assert made["readers"] == made["shared_with"] == ["human:ben", "bot:ops"]
    assert readers(api, made["id"]) == {"ana", "ben"}
    shown = get(api, "tasks/" + made["id"])["task"]
    assert shown["shared_with"] == shown["readers"] == ["human:ben", "bot:ops"]
    # Both names, the same people in any order (spaces stripped), is one list, kept as `readers` sent it: a retry
    # under the same key naming it either way is the same request, never a 409.
    first = {**body, "title": "Draft the offer", "readers": [" ben ", "cara"]}
    both = post(api, "tasks", {**first, "shared_with": ["cara", "ben"]}, key="offer-both-names")
    assert both["shared_with"] == ["human:ben", "human:cara", "bot:ops"]
    for retry in (first, {**body, "title": "Draft the offer", "shared_with": ["ben", "cara"]}):
        assert post(api, "tasks", retry, key="offer-both-names")["id"] == both["id"]
    # Different people, or a bad `readers` beside a good `shared_with`, is refused, never dropped.
    for bad in (["cara"], []):
        r = api.post("/api/v2/tasks", json={**body, "readers": ["ben"], "shared_with": bad}, headers=headers())
        assert r.status_code == 422 and "readers and shared_with are one list" in r.text, r.text
    for wrong in ("bad", None, [123]):
        r = api.post("/api/v2/tasks", json={**body, "readers": wrong, "shared_with": ["ben"]}, headers=headers())
        assert r.status_code == 422, (wrong, r.text)

    r = change(api, made["id"], {"shared_with": ["cara"]}, method="put")
    assert r.status_code == 200 and r.json()["shared_with"] == r.json()["readers"] == ["human:cara"], r.text
    assert readers(api, made["id"]) == {"ana", "cara"}
    # A refused replace changes nothing: different lists, a bad `readers`, or a null, which never clears it.
    for refused in (
        {"readers": ["ben"], "shared_with": ["cara"]},
        {"readers": "bad", "shared_with": []},
        {"shared_with": None},
    ):
        r = change(api, made["id"], refused, method="put")
        assert r.status_code == 422, (refused, r.text)
    assert who_sees(api, made["id"])["shared_with"] == ["human:cara"]
    r = change(api, made["id"], {"shared_with": []}, method="put")
    assert r.status_code == 200 and r.json()["shared_with"] == [], r.text
    # The spec says what is taken: a list, never null.
    spec = get(api, "openapi.json")["components"]["schemas"]["TaskFile"]["properties"]["shared_with"]
    assert spec["type"] == "array" and "anyOf" not in spec, spec


def test_a_bot_adds_anyone_to_a_task_it_owns_others_within_its_reach_and_never_a_group(api):
    gid = post(api, "groups", {"name": "Payroll desk", "add": {"people": ["cara"]}})["id"]
    row = task(api, "human:ana", "bot:ops", "Payroll review")
    token = bot_token(api)
    r = change(api, row["id"], {"add": ["group:" + gid]}, token)
    assert r.status_code == 403 and "Only a person adds a group to Who can see" in r.text, r.text
    r = api.put("/api/v2/reach/settings/bot:ops", json={"mode": "closed"}, headers=headers())
    assert r.status_code == 200, r.text
    theirs = task(api, "bot:ops", "human:ana", "Vendor dispute")  # asked for by ops, owned by Ana
    r = change(api, theirs["id"], {"add": ["cara"]}, token)
    assert r.status_code == 409 and r.json()["error"]["code"] == "reach_closed", r.text
    r = change(api, theirs["id"], {"readers": ["cara"]}, token, method="put")
    assert r.status_code == 409, r.text
    # Its own task: sharing it is never out of reach.
    assert change(api, row["id"], {"add": ["cara"]}, token).status_code == 200
    assert change(api, row["id"], {"remove": ["cara"]}, token).status_code == 200
    # A person adds both; the bot may still take a reader off.
    assert change(api, row["id"], {"add": ["cara", "group:" + gid]}).status_code == 200
    r = change(api, row["id"], {"remove": ["cara"]}, token)
    assert r.status_code == 200 and r.json()["readers"] == ["bot:ops", "group:" + gid], r.text


def test_a_private_run_adds_a_reader_to_its_task_and_nothing_else(api):
    own = task(api, "bot:ops", "bot:ops", "Zip triage")
    theirs = task(api, "human:cara", "bot:ops", "Cara's vendor dispute")
    attempt = run_on(api)
    carry(api, attempt, theirs)
    r = change(api, own["id"], {"add": ["ben"]}, attempt["token"])
    assert r.status_code == 200 and r.json()["readers"] == ["human:ben"], r.text
    # Ben reads the task he was added to; the other private task the run carries stays Cara's.
    assert readers(api, own["id"]) == {"ben"} and readers(api, theirs["id"]) == {"cara"}


def test_a_task_made_public_then_private_again_has_no_readers(api):
    row = task(api, "human:ana", "bot:ops", "Payroll review")
    change(api, row["id"], {"add": ["ben", "cara"]})
    current = get(api, "tasks/" + row["id"])["task"]
    post(api, "tasks/" + row["id"], {"version": current["version"], "private": False})
    assert who_sees(api, row["id"])["readers"] == [] and get(api, "tasks/" + row["id"])["task"]["readers"] == []
    removed = {
        e["old"] for e in get(api, "tasks/" + row["id"])["events"] if e["field"] == "reader" and e["new"] is None
    }
    assert removed == {"bot:ops", "human:ben", "human:cara"}
    current = get(api, "tasks/" + row["id"])["task"]
    post(api, "tasks/" + row["id"], {"version": current["version"], "private": True})
    assert who_sees(api, row["id"])["readers"] == [] and readers(api, row["id"]) == {"ana"}
    # A company task lists nobody, even one with an old reader list.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=0, readers=json_array('human:ben') WHERE id=?", (row["id"],))
    assert get(api, "tasks/" + row["id"])["task"]["readers"] == [] and who_sees(api, row["id"])["readers"] == []


def test_a_reader_who_becomes_owner_stays_listed(api):
    row = task(api, "human:ana", "bot:ops", "Payroll review")
    change(api, row["id"], {"add": ["ben"]})
    post(api, f"tasks/{row['id']}/owner", {"owner": "ben", "why": "Ben does the review"})
    assert change(api, row["id"], {"add": ["cara"]}).json()["readers"] == ["bot:ops", "human:ben", "human:cara"]
    assert change(api, row["id"], {"readers": ["ben"]}, method="put").json()["readers"] == ["human:ben"]
    post(api, f"tasks/{row['id']}/owner", {"owner": "ops", "why": "Ops takes it back"})
    assert readers(api, row["id"]) == {"ana", "ben"}
