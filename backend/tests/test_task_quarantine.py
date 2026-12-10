"""A refusal loop holds its task/chat; unrelated work of the same bot keeps running."""

import pytest

from backend import hubdb as H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import claim, get, headers, post, ready, settled  # noqa: F401 (fixture)
from backend.tests.helpers.execution_review import job_state
from backend.tests.helpers.held_runs import agent_ops
from backend.tests.helpers.task_lanes import new_task, task_bot
from backend.tests.helpers.task_quarantine import OPEN_SQL, refusals, started


def holds(api):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(OPEN_SQL)]


def bot_status(api, token="ana-test"):
    return next(row for row in get(api, "status", token)["bots"] if row["bot"] == "ops")


def test_a_builder_badge_shows_the_shared_timing_and_never_the_refused_private_words(api):
    """Task badges consume the shared status timing, without exposing refused private words, and leave on a lift."""
    for since, deadline, label in (
        ("2030-10-26T12:00:00Z", "2030-10-26T13:00:00.000000Z", "13:00 UTC"),
        ("2030-10-26T23:55:00Z", "2030-10-27T00:55:00.000000Z", "2030-10-27 00:55 UTC"),
    ):
        with api.app.state.store.transaction() as c:
            H.quarantine(
                c, "ops", "10 repeated refusals today", refusal={"rule": "identity", "detail": "Private task words"}
            )
            c.execute(
                "UPDATE holds SET updated_at=?, until_at=? WHERE kind='quarantine' AND holdable_id='ops'",
                (since, deadline),
            )
        manager = bot_status(api)["quarantine"]
        reader = bot_status(api, "cara-test")["quarantine"]
        assert manager["resumes_at"] == reader["resumes_at"] == deadline
        assert manager["builder_notice"] == reader["builder_notice"] == "Builder quarantined: resumes " + label
        assert "Private task words" not in reader["builder_notice"]
        assert deadline[:16].replace("T", " ") + " UTC" in reader["why"]
        with api.app.state.store.transaction() as c:
            H.status_set(c, "human:ana", "ops", state="active", reason="Checked")
        assert "quarantine" not in bot_status(api)
        assert "quarantine" not in bot_status(api, "cara-test")
    # An automatic escape hold has a deadline and keeps its private context out of the badge.
    with api.app.state.store.transaction() as c:
        H.quarantine(
            c,
            "ops",
            "escape: private refusal",
            context={"what": "task note", "found": "secrets/", "preview": "Private task words"},
        )
    for token in ("ana-test", "cara-test"):
        q = bot_status(api, token)["quarantine"]
        assert q["auto"] and q["resumes_at"]
        assert q["builder_notice"].startswith("Builder quarantined: resumes")
        assert "Private task words" not in q["builder_notice"]
    # An unreadable start with a known deadline still reads.
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            H,
            "quarantine_resumes",
            lambda c, slug: {"auto": True, "since": "unreadable", "resumes_at": "2030-10-26T13:00:00Z"},
        )
        q = bot_status(api, "cara-test")["quarantine"]
    assert q["builder_notice"] == "Builder quarantined: resumes 13:00 UTC"
    assert "2030-10-26 13:00 UTC" in q["why"]


@pytest.fixture
def external_work(api):
    from backend.tests.helpers.agents import credential, hermes_bot

    hermes_bot(api)
    token = credential(api)["token"]
    task = new_task(api, "Check the export", owner="scout")
    other = new_task(api, "Check the archive", owner="scout")
    return token, task, other


def hold_external(api, task):
    from backend import task_quarantine as Q

    with api.app.state.store.transaction() as c:
        Q.hold(c, H.actor_id(task["owner_id"]), "task:" + task["id"], "Repeated refusals", {"rule": "identity"})


def test_external_asks_fence_their_task(api, external_work):
    """An OK ask is the bot's write on its task: refused on the held task with nothing written, made on another."""
    token, task, other = external_work
    hold_external(api, task)

    def ask(row, expected=200):
        version = get(api, "tasks/" + row["id"])["task"]["version"]
        body = {
            "to": "ana",
            "line": "OK to merge the export fix?",
            "kind": "ok",
            "show": X.shown_on(api),
            "version": version,
        }
        return post(api, f"tasks/{row['id']}/asks", body, token, expected=expected)

    with api.app.state.store.read() as c:
        before = [dict(r) for r in c.execute("SELECT * FROM requirements ORDER BY id")]
        messages = c.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert ask(task, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert [dict(r) for r in c.execute("SELECT * FROM requirements ORDER BY id")] == before
        assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == messages
        assert H.bot(c, H.actor_id(task["owner_id"]))["state"] == "active"
    ask(other)
    post(api, "bots/scout/quarantine/clear", {})
    ask(task)


@pytest.mark.parametrize("route", ["messages", "conversations", "threads"])
def test_external_message_refs_cannot_mask_the_native_threads_held_task(api, external_work, route):
    token, task, other = external_work
    hold_external(api, task)

    def write(row, expected=200):
        body = {"text": "Checked the report.", "refs": {"task": other["id"]}}
        if route == "messages":
            path = "messages"
            body.update(to="ana", conversation_id=row["conversation_id"])
        else:
            path = f"{route}/{row['conversation_id']}/messages"
        return post(api, path, body, token, expected=expected)

    with api.app.state.store.read() as c:
        before = c.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert write(task, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == before
    write(other)
    # People may still talk on the held task.
    post(api, f"conversations/{task['conversation_id']}/messages", {"text": "I will review the hold."})
    post(api, "bots/scout/quarantine/clear", {})
    write(task)


def _external_message_mutations_check_the_stored_message_and_native_task(api, external_work, mutation):
    token, task, other = external_work
    messages = []
    for row in (task, other):
        sender, target = ("human:ana", task["owner_id"]) if mutation == "ack" else (task["owner_id"], "human:ana")
        with api.app.state.store.transaction() as c:
            messages.append(
                H.say(
                    c,
                    sender,
                    target,
                    "Checking the report.",
                    conversation_id=row["conversation_id"],
                    kind="say",
                    refs={"task": other["id"]},
                )
            )
        if mutation == "unreact":
            assert (
                api.put(f"/api/v2/messages/{messages[-1]['id']}/reactions/check", headers=headers(token)).status_code
                == 200
            )
    hold_external(api, task)

    def write(msg):
        path, body, method = f"/api/v2/messages/{msg['id']}", {}, "post"
        if mutation == "ack":
            path += "/" + mutation
        elif mutation in ("react", "unreact"):
            path += "/reactions/check"
            method = "put" if mutation == "react" else "delete"
        else:
            method = "patch" if mutation == "edit" else "delete"
            body = {"text": "Checked the report."} if mutation == "edit" else {}
        return api.request(method, path, json=body, headers=headers(token))

    with api.app.state.store.read() as c:
        before = dict(c.execute("SELECT * FROM messages WHERE id=?", (messages[0]["id"],)).fetchone())
        reactions = [tuple(r) for r in c.execute("SELECT * FROM message_reactions ORDER BY id")]
    refused = write(messages[0])
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert dict(c.execute("SELECT * FROM messages WHERE id=?", (messages[0]["id"],)).fetchone()) == before
        assert [tuple(r) for r in c.execute("SELECT * FROM message_reactions ORDER BY id")] == reactions
    result = write(messages[1])
    assert result.status_code == 200, result.text
    post(api, "bots/scout/quarantine/clear", {})
    result = write(messages[0])
    assert result.status_code == 200, result.text


def test_a_bot_reads_feedback_on_its_held_task_without_recording_refusals(api, external_work):
    token, task, _ = external_work
    message = post(api, f"tasks/{task['id']}/comments", {"text": "The export is ready."}, token)["comment"]
    rated = post(
        api,
        "feedback",
        {"subject_type": "message", "subject_id": message["id"], "rating": "down", "reason": "Missing totals"},
    )
    hold_external(api, task)
    with api.app.state.store.read() as c:
        before = {table: c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("refusals", "events")}
    markers = get(api, f"feedback?subject_type=message&subject_ids={message['id']}", token)
    assert markers["items"] == []
    assert markers["counts"] == [{"subject_id": message["id"], "up": 0, "down": 1}]
    listed = get(api, "feedback/list", token)
    assert [item["id"] for item in listed["items"]] == [rated["id"]]
    with api.app.state.store.read() as c:
        assert {table: c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in before} == before


def _external_thread_mutations_check_the_stored_thread_task(api, external_work, mutation):
    token, task, other = external_work
    # A bot may manage a thread it started, including one associated with a task.
    rooms = [
        post(api, "threads", {"title": row["title"], "task_id": row["id"], "members": ["ana"]}, token)
        for row in (task, other)
    ]
    task, other = ({**row, "conversation_id": room["id"]} for row, room in zip((task, other), rooms))
    comments = [
        post(api, f"threads/{row['conversation_id']}/messages", {"text": "Review this report."})
        for row in (task, other)
    ]
    for row in (task, other):
        if mutation == "unpin":
            assert api.put(f"/api/v2/threads/{row['conversation_id']}/pin", headers=headers(token)).status_code == 200
    hold_external(api, task)

    def write(row, comment):
        path, body, method = f"/api/v2/threads/{row['conversation_id']}", {}, "post"
        if mutation in ("create", "subthread"):
            path = "/api/v2/threads"
            body = (
                {"audience": "task", "task_id": row["id"]}
                if mutation == "create"
                else {"parent_message_id": comment["id"]}
            )
        elif mutation == "rename":
            method, body = "patch", {"title": "Reviewed report"}
        else:
            path += "/" + mutation
            if mutation == "read":
                body = {"seq": 100}
            elif mutation == "follow":
                method = "put"
            elif mutation in ("unfollow", "unpin"):
                method, path = "delete", path.replace("/unfollow", "/follow").replace("/unpin", "/pin")
            elif mutation == "pin":
                method = "put"
        return api.request(method, path, json=body, headers=headers(token))

    with api.app.state.store.read() as c:
        before = {
            table: [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("conversations", "thread_followers", "thread_pins")
        }
    refused = write(task, comments[0])
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        for table, rows in before.items():
            assert [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY id")] == rows
    result = write(other, comments[1])
    assert result.status_code == 200, result.text
    post(api, "bots/scout/quarantine/clear", {})
    result = write(task, comments[0])
    assert result.status_code == 200, result.text


def test_external_status_fences_the_task_it_keeps_without_blocking_a_switch_to_other_work(api, external_work):
    token, task, other = external_work
    path = "bots/scout/status"
    post(api, path, {"state": "running", "focus": "Checking the export", "task_id": task["id"]}, token)
    hold_external(api, task)
    with api.app.state.store.read() as c:
        before = dict(c.execute("SELECT * FROM bot_status WHERE bot=?", (H.actor_id(task["owner_id"]),)).fetchone())
    for body in ({"focus": "Still trying"}, {"focus": "Still trying", "task_id": task["id"]}):
        assert post(api, path, body, token, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert (
            dict(c.execute("SELECT * FROM bot_status WHERE bot=?", (H.actor_id(task["owner_id"]),)).fetchone())
            == before
        )
    post(api, path, {"state": "running", "task_id": other["id"]}, token)
    post(api, "bots/scout/quarantine/clear", {})
    post(api, path, {"state": "running", "task_id": task["id"]}, token)


def test_external_direct_file_reviews_check_both_the_review_task_and_the_files_stored_task(api, external_work):
    from backend.tests.helpers.agents import credential, hermes_bot

    token, task, other = external_work
    hermes_bot(api, slug="publisher")
    publisher = credential(api, "publisher")["token"]
    files = [
        post(api, "files/uploads", {"task": row["id"], "name": "report.txt", "text": "Checked."}, publisher)["file"]
        for row in (task, other)
    ]
    hold_external(api, task)
    with api.app.state.store.read() as c:
        before = c.execute("SELECT count(*) FROM bot_file_activity WHERE action='reviewed'").fetchone()[0]
    for row, file in ((task, files[1]), (other, files[0])):
        assert (
            post(
                api, "file-reviews", {"task": row["id"], "file": file["id"], "verdict": "approve"}, token, expected=403
            )["error"]["code"]
            == "quarantined"
        )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM bot_file_activity WHERE action='reviewed'").fetchone()[0] == before
    post(api, "file-reviews", {"task": other["id"], "file": files[1]["id"], "verdict": "approve"}, token)
    post(api, "bots/scout/quarantine/clear", {})
    post(api, "file-reviews", {"task": other["id"], "file": files[0]["id"], "verdict": "approve"}, token)


@pytest.mark.parametrize("mutation", ["edit", "replace"])
def test_external_page_changes_check_the_pages_stored_task(api, external_work, mutation):
    token, task, other = external_work
    pages = [
        post(api, "pages", {"name": "report.html", "task": row["id"], "text": "<h1>Report</h1>"}, token)["page"]
        for row in (task, other)
    ]
    hold_external(api, task)

    def write(page, suffix):
        if mutation == "edit":
            return api.patch(f"/api/v2/pages/{page['file_id']}", json={"archived": True}, headers=headers(token))
        return api.post(
            "/api/v2/pages",
            json={
                "name": "replacement-" + suffix + ".html",
                "scope": "bot",
                "replaces": page["file_id"],
                "text": "<h1>Updated report</h1>",
            },
            headers=headers(token),
        )

    with api.app.state.store.read() as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM pages ORDER BY file_id")]
        versions = c.execute("SELECT count(*) FROM bot_file_versions").fetchone()[0]
    result = write(pages[0], "held")
    assert result.status_code == 403, result.text
    assert result.json()["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert [tuple(r) for r in c.execute("SELECT * FROM pages ORDER BY file_id")] == before
        assert c.execute("SELECT count(*) FROM bot_file_versions").fetchone()[0] == versions
    result = write(pages[1], "other")
    assert result.status_code == 200, result.text
    post(api, "bots/scout/quarantine/clear", {})
    result = write(pages[0], "held")
    assert result.status_code == 200, result.text


def test_external_requester_add_and_message_backed_note_cancel_respect_the_task_hold(api, external_work):
    token, task, other = external_work
    notes = []
    for row in (task, other):
        msg = post(api, f"tasks/{row['id']}/comments", {"text": "Review this report."}, token)["comment"]
        with api.app.state.store.transaction() as c:
            note = H.note_create(c, task["owner_id"], "ops", "Review this report.")
            c.execute("UPDATE notes SET message_id=? WHERE id=?", (msg["id"], note["id"]))
            notes.append(note)
    hold_external(api, task)
    assert (
        post(api, f"tasks/{task['id']}/requesters", {"actor": task["owner_id"]}, token, expected=403)["error"]["code"]
        == "quarantined"
    )
    assert post(api, f"notes/{notes[0]['id']}/cancel", {}, token, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert H.note(c, notes[0]["id"])["canceled_at"] is None
        assert not c.execute(
            "SELECT 1 FROM task_requesters WHERE task_id=? AND actor=?", (task["id"], task["owner_id"])
        ).fetchone()
    post(api, f"tasks/{other['id']}/requesters", {"actor": task["owner_id"]}, token)
    post(api, f"notes/{notes[1]['id']}/cancel", {}, token)
    post(api, "bots/scout/quarantine/clear", {})
    post(api, f"tasks/{task['id']}/requesters", {"actor": task["owner_id"]}, token)
    post(api, f"notes/{notes[0]['id']}/cancel", {}, token)


def test_external_page_pins_check_the_files_task_even_at_an_unheld_place(api, external_work):
    """Pinning a held task's page to the bot's own sidebar is a write on that task's file: refused, nothing written."""
    from backend.tests.helpers.cards import page

    token, task, other = external_work
    fid = page(api, H.actor_id(task["owner_id"]), task=task["id"])
    body = {"place": task["owner_id"], "item": "page:" + fid}
    hold_external(api, task)
    with api.app.state.store.read() as c:
        before = c.execute("SELECT count(*) FROM bot_file_activity WHERE file_id=?", (fid,)).fetchone()[0]
    assert post(api, "pins", body, token, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM pins WHERE item=?", ("page:" + fid,)).fetchone()
        assert c.execute("SELECT count(*) FROM bot_file_activity WHERE file_id=?", (fid,)).fetchone()[0] == before
    post(api, "bots/scout/quarantine/clear", {})
    post(api, "pins", body, token)


@pytest.mark.parametrize("mutation", ["keep", "withdraw", "appeal"])
def test_external_rule_hold_mutations_check_the_stored_review_task(api, external_work, mutation):
    token, task, other = external_work
    ids = [H.new_id(), H.new_id()]
    with api.app.state.store.transaction() as c:
        for ident, row in zip(ids, (task, other)):
            c.execute(
                "INSERT INTO org_rule_holds(id,operation,payload,author,destinations,rule_ids,verdict,nonce,"
                "state,reviewer,task_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ident,
                    "message",
                    H._dump({"text": "Review this report.", "replay": {}}),
                    task["owner_id"],
                    "[]",
                    "[]",
                    "{}",
                    H.new_id(),
                    "held",
                    "human:ana",
                    row["id"],
                    H.now(),
                ),
            )
    hold_external(api, task)
    body = {"why": "Please review this report."} if mutation == "appeal" else {}
    with api.app.state.store.read() as c:
        before = dict(c.execute("SELECT * FROM org_rule_holds WHERE id=?", (ids[0],)).fetchone())
        status = H.task(c, task["id"])["status"]
    assert post(api, f"rule-holds/{ids[0]}/{mutation}", body, token, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert dict(c.execute("SELECT * FROM org_rule_holds WHERE id=?", (ids[0],)).fetchone()) == before
        assert H.task(c, task["id"])["status"] == status
    post(api, f"rule-holds/{ids[1]}/{mutation}", body, token)
    post(api, "bots/scout/quarantine/clear", {})
    post(api, f"rule-holds/{ids[0]}/{mutation}", body, token)


def test_external_comment_changes_check_the_stored_native_thread(api, external_work):
    token, task, other = external_work
    # Older tasks can share a room; the message's refs and the room's native task must both be checked.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET conversation_id=? WHERE id=?", (task["conversation_id"], other["id"]))
    msg = post(api, f"tasks/{other['id']}/comments", {"text": "Review this report."})["comment"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET public=1 WHERE id=?", (msg["id"],))
    path, body, method = f"tasks/{other['id']}/comments/{msg['id']}/moderate", {"action": "hide"}, "post"
    hold_external(api, task)
    with api.app.state.store.read() as c:
        before = dict(c.execute("SELECT * FROM messages WHERE id=?", (msg["id"],)).fetchone())
    result = api.request(method, "/api/v2/" + path, json=body, headers=headers(token))
    assert result.status_code == 403, result.text
    assert result.json()["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert dict(c.execute("SELECT * FROM messages WHERE id=?", (msg["id"],)).fetchone()) == before
    post(api, "bots/scout/quarantine/clear", {})
    result = api.request(method, "/api/v2/" + path, json=body, headers=headers(token))
    assert result.status_code == 200, result.text


def test_one_tasks_refusals_stop_only_its_turn_and_other_work_claims_and_runs(api):
    agent_ops(api)
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    bad = started(api, machine)
    other = new_task(api, "Check the archive")
    good = started(api, machine)
    waiting = new_task(api, "Check the summary")
    refusals(api, bad, task)
    [hold] = holds(api)
    assert hold["task_id"] == task["id"] and hold["conversation_id"] is None
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "active"
        assert H.task(c, task["id"])["status"] == bad["task"]["status"]
        assert c.execute("SELECT owner_id FROM tasks WHERE title=?", ("Review ops's refused writes",)).fetchone()[
            0
        ] == H.bot_actor(H.FLEET_MAINTAINER)
    stopped = post(api, f"attempts/{bad['id']}/renew", {}, machine["token"])
    assert stopped["stop"] and stopped["stop_reason"].startswith("Quarantined: 10 repeated refusals today")
    assert not post(api, f"attempts/{good['id']}/renew", {}, machine["token"]).get("stop")
    assert post(api, f"attempts/{bad['id']}/inputs", {}, machine["token"])["messages"] == []
    refused = post(api, "messages", {"to": "finance", "text": "Keep trying."}, bad["token"], expected=403)
    assert refused["error"]["code"] == "quarantined"
    post(api, f"attempts/{bad['id']}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    assert job_state(api, bad["job_id"]) == "queued"
    next_run = started(api, machine)
    assert next_run["task"]["id"] == waiting["id"]
    for attempt in (good, next_run):
        post(
            api,
            f"attempts/{attempt['id']}/complete",
            {"outcome": "completed", "last_seq": 0, "text": "Checked."},
            machine["token"],
        )
    assert claim(api, machine) is None
    # Tico's line to the bot about the hold: the bot reads it with the room; no person's chat shows it.
    with api.app.state.store.read() as c:
        said = [
            r[0]
            for r in c.execute(
                "SELECT body FROM messages WHERE conversation_id=? AND sender_id='keeper'", (task["conversation_id"],)
            )
        ]
    assert any("Held for" in body for body in said)
    assert not any("Held for" in m["body"] for m in get(api, f"conversations/{task['conversation_id']}/messages"))
    assert other["id"] != task["id"]


@pytest.mark.parametrize("lift", ["cooldown", "clear", "person", "botops"])
def test_task_hold_lifts_and_its_count_restarts(api, time_machine, lift):
    time_machine.move_to("2026-11-04T12:00:00Z", tick=False)
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    attempt = started(api, machine)
    refusals(api, attempt, task)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    assert claim(api, machine) is None
    if lift == "cooldown":
        with api.app.state.store.transaction() as c:
            assert H.lift_cooled_quarantines(c) == []
        time_machine.shift(H.QUARANTINE_COOLDOWN_S + 1)
        with api.app.state.store.transaction() as c:
            assert H.lift_cooled_quarantines(c) == ["ops"]
    elif lift == "clear":
        post(api, "bots/ops/quarantine/clear", {}, "cara-test", expected=403)
        assert holds(api)
        time_machine.shift(1)
        post(api, "bots/ops/quarantine/clear", {})
    else:
        time_machine.shift(1)
        agent_ops(api)
        with api.app.state.store.transaction() as c:
            actor = H.bot_actor(H.FLEET_MAINTAINER) if lift == "botops" else "human:ana"
            H.status_set(c, actor, "ops", state="active", reason="Reviewed")
    assert holds(api) == []
    ready(api, machine, ["ops"])
    settled(api, machine)
    resumed = started(api, machine)
    assert resumed["job_id"] == attempt["job_id"]
    assert "by a quarantine" in resumed["message"]["body"]
    refusals(api, resumed, task, count=2)
    assert holds(api) == []


def test_refusals_from_several_tasks_still_stop_every_turn(api):
    machine = task_bot(api, lanes=True)
    first = new_task(api, "Check the export")
    one = started(api, machine)
    second = new_task(api, "Check the archive")
    two = started(api, machine)
    refusals(api, one, first, count=6)
    refusals(api, two, second, count=5)
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "quarantined"
        assert not H.quarantine_is_escape(c, "ops")
    assert holds(api) == []
    for attempt in (one, two):
        assert post(api, f"attempts/{attempt['id']}/renew", {}, machine["token"])["stop"]


def test_a_held_tasks_refusals_do_not_count_toward_another_tasks_hold(api):
    machine = task_bot(api, lanes=True)
    first = new_task(api, "Check the export")
    one = started(api, machine)
    second = new_task(api, "Check the archive")
    two = started(api, machine)
    refusals(api, one, first)
    refusals(api, two, second, count=2)
    assert [row["task_id"] for row in holds(api)] == [first["id"]]
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "active"
    refusals(api, two, second, count=H.QUARANTINE_AT - 1)
    assert {row["task_id"] for row in holds(api)} == {first["id"], second["id"]}
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "active"


@pytest.mark.parametrize("rule", ["reach", "target_inactive"])
def test_held_scopes_are_also_contained_at_the_total_refusal_backstop(api, rule):
    first = new_task(api, "Check the export")
    second = new_task(api, "Check the archive")
    with api.app.state.store.transaction() as c:
        for task in (first, second):
            for i in range(H.QUARANTINE_TOTAL_AT):
                with pytest.raises(H.Refused):
                    H.refuse(c, "bot:ops", rule, f"Refused target {i}", task=task["id"])
                assert H.bot(c, "ops")["state"] == "active"
                held = c.execute(OPEN_SQL).fetchall()
                assert (task["id"] in {row["task_id"] for row in held}) == (i == H.QUARANTINE_TOTAL_AT - 1)
    assert {row["task_id"] for row in holds(api)} == {first["id"], second["id"]}


def test_unattributed_refusals_after_a_task_hold_still_quarantine_the_bot(api):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    refusals(api, started(api, machine), task)
    with api.app.state.store.transaction() as c:
        for i in range(H.QUARANTINE_AT + 1):
            with pytest.raises(H.Refused):
                H.refuse(c, "bot:ops", "reach", "No source for this refused write")
            assert H.bot(c, "ops")["state"] == ("quarantined" if i == H.QUARANTINE_AT else "active")
    assert [row["task_id"] for row in holds(api)] == [task["id"]]


def test_an_external_agent_cannot_write_a_held_task_but_can_write_another_over_mcp(api):
    from backend.tests.helpers.agents import credential, hermes_bot
    from backend.tests.helpers.mcp import call

    hermes_bot(api)
    token = credential(api)["token"]
    first = new_task(api, "Check the export", owner="scout")
    second = new_task(api, "Check the archive", owner="scout")
    for _ in range(H.QUARANTINE_AT + 1):
        row = get(api, "tasks/" + first["id"])["task"]
        result = post(api, "tasks/" + first["id"], {"version": row["version"], "number": 993}, token, expected=403)
        assert result["error"]["code"] == "identity"
    assert [row["task_id"] for row in holds(api)] == [first["id"]]

    def done(row):
        version = get(api, "tasks/" + row["id"])["task"]["version"]
        return call(api, "tico_task_done", {"id": row["id"], "note": "Checked.", "version": version}, token=token)[0]

    assert done(first)
    assert call(api, "tico_task_comment", {"id": first["id"], "text": "Keep trying."}, token=token)[0]
    assert not done(second)
    assert not call(api, "tico_task_comment", {"id": second["id"], "text": "Checked the archive."}, token=token)[0]
    with api.app.state.store.read() as c:
        assert H.task(c, first["id"])["status"] == first["status"]
        assert H.task(c, second["id"])["status"] == "done"
    post(api, "bots/scout/quarantine/clear", {})
    assert not done(first)


@pytest.mark.parametrize(
    "mutation",
    [
        "relations",
    ],
)
def test_external_validation_refusals_keep_the_task_scope_through_rollback(api, mutation):
    from backend.tests.helpers.agents import credential, hermes_bot

    hermes_bot(api)
    token = credential(api)["token"]
    task = new_task(api, "Check the export", owner="scout")
    other = new_task(api, "Check the archive", owner="scout")
    actor = task["owner_id"]
    if mutation == "snooze":
        body, rule = {"until": H.shift(H.now(), days=-1)}, "date"
    else:
        body, rule = {"task": task["id"], "kind": "related"}, "kind"
    for _ in range(H.QUARANTINE_AT + 1):
        result = post(api, f"tasks/{task['id']}/{mutation}", body, token, expected=422)
        assert result["error"]["code"] == rule
    assert [row["task_id"] for row in holds(api)] == [task["id"]]
    with api.app.state.store.read() as c:
        assert H.bot(c, H.actor_id(actor))["state"] == "active"
        rows = c.execute("SELECT detail FROM refusals WHERE actor=? AND rule=?", (actor, rule)).fetchall()
        assert len(rows) == H.QUARANTINE_AT + 1
        assert {H._json(row["detail"], {}).get("scope") for row in rows} == {"task:" + task["id"]}
        assert not c.execute("SELECT 1 FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task["id"],)).fetchone()
    version = get(api, "tasks/" + other["id"])["task"]["version"]
    body = {"until": H.shift(H.now(), days=2), "why": "Back after the export.", "version": version}
    post(api, f"tasks/{other['id']}/snooze", body, token)


@pytest.mark.parametrize("mutation", ["thread", "upload", "import", "link"])
def test_external_native_posts_and_file_publishing_fence_the_resolved_task(api, mutation):
    from backend import task_quarantine as Q
    from backend.tests.helpers.agents import credential, hermes_bot

    hermes_bot(api)
    token = credential(api)["token"]
    task = new_task(api, "Check the export", owner="scout")
    other = new_task(api, "Check the archive", owner="scout")
    bot = H.actor_id(task["owner_id"])

    def write(row, expected=200):
        if mutation == "thread":
            return post(
                api,
                f"threads/{row['conversation_id']}/messages",
                {"text": "Checked the report."},
                token,
                expected=expected,
            )
        if mutation == "link":
            return post(
                api, "files/links", {"task": row["id"], "url": "https://acme.example/report"}, token, expected=expected
            )
        body = {"task": row["id"], "name": "report.txt", "text": "Checked the report."}
        if mutation == "import":
            body.update(source="s3://acme-reports/report.txt", etag="v1")
        return post(api, "files/" + ("imports" if mutation == "import" else "uploads"), body, token, expected=expected)

    with api.app.state.store.transaction() as c:
        Q.hold(c, bot, "task:" + task["id"], "Repeated refusals", {"rule": "identity"})
        before = c.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert write(task, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == before
        assert c.execute("SELECT count(*) FROM bot_files").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM bot_file_versions").fetchone()[0] == 0
        assert H.bot(c, bot)["state"] == "active"
    write(other)
    post(api, "bots/scout/quarantine/clear", {})
    write(task)


@pytest.mark.parametrize("mutation", ["upload", "failed_sync", "link"])
def test_file_publishing_checks_the_stored_task_when_the_request_omits_it(api, mutation):
    from backend import task_quarantine as Q
    from backend.tests.helpers.agents import credential, hermes_bot

    hermes_bot(api)
    token = credential(api)["token"]
    task = new_task(api, "Check the export", owner="scout")
    bot = H.actor_id(task["owner_id"])
    if mutation == "link":
        path, body = "files/links", {"scope": "bot", "url": "https://acme.example/report"}
        other = {**body, "url": "https://acme.example/archive"}
    else:
        path, body = "files/uploads", {"scope": "bot", "name": "report.txt", "text": "Checked the report."}
        other = {**body, "name": "archive.txt"}
    made = post(api, path, {**body, "task": task["id"]}, token)["file"]
    body["title"] = "Rechecked report"
    if mutation == "failed_sync":
        body["sync"] = "failed"
    elif mutation == "upload":
        body["text"] = "Rechecked the report."
    with api.app.state.store.transaction() as c:
        Q.hold(c, bot, "task:" + task["id"], "Repeated refusals", {"rule": "identity"})
        before = dict(c.execute("SELECT * FROM bot_files WHERE id=?", (made["id"],)).fetchone())
        versions = c.execute("SELECT count(*) FROM bot_file_versions").fetchone()[0]
    assert post(api, path, body, token, expected=403)["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert dict(c.execute("SELECT * FROM bot_files WHERE id=?", (made["id"],)).fetchone()) == before
        assert c.execute("SELECT count(*) FROM bot_file_versions").fetchone()[0] == versions
    post(api, path, other, token)
    post(api, "bots/scout/quarantine/clear", {})
    post(api, path, body, token)


@pytest.mark.parametrize("scope", ["task", "chat"])
def test_runner_file_publishing_checks_the_supplied_attempt_hold(api, scope):
    from backend import task_quarantine as Q

    machine = task_bot(api, lanes=True)
    if scope == "task":
        task = new_task(api, "Check the export")
        held_scope = "task:" + task["id"]
    else:
        message = post(api, "chat/ops", {"text": "Check the export."})
        held_scope = "chat:" + message["conversation_id"]
    attempt = started(api, machine)
    body = {"bot": "ops", "attempt": attempt["id"], "scope": "bot", "name": "report.txt", "text": "Checked."}
    with api.app.state.store.transaction() as c:
        Q.hold(c, "ops", held_scope, "Repeated refusals", {"rule": "identity"})
    result = post(api, "files/uploads", body, machine["token"], expected=403)
    assert result["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM bot_files").fetchone()[0] == 0
    post(api, "bots/ops/quarantine/clear", {})
    post(api, "files/uploads", body, machine["token"])


def test_the_running_task_is_held_instead_of_the_target_of_its_refused_write(api):
    machine = task_bot(api, lanes=True)
    source = new_task(api, "Check the export")
    attempt = started(api, machine)
    target = new_task(api, "Check the archive")
    refusals(api, attempt, target)
    [hold] = holds(api)
    assert hold["task_id"] == source["id"]
    assert started(api, machine)["task"]["id"] == target["id"]


def test_an_automatic_escape_hold_stays_bot_wide_and_expires(api, time_machine):
    time_machine.move_to("2026-11-04T12:00:00Z", tick=False)
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    one = started(api, machine)
    new_task(api, "Check the archive")
    two = started(api, machine)
    refusals(api, one, task)
    with api.app.state.store.transaction() as c:
        H.quarantine(
            c,
            "ops",
            "escape: the task note reaches outside the hub: secrets/mail.env",
            context={"what": "task note", "found": "secrets/", "task": task["id"]},
        )
    for attempt in (one, two):
        stop = post(api, f"attempts/{attempt['id']}/renew", {}, machine["token"])
        assert stop["stop"] and "resumes about 13:00 UTC" in stop["stop_reason"]
        assert "secrets/mail.env" not in stop["stop_reason"]
    time_machine.shift(H.QUARANTINE_COOLDOWN_S)
    with api.app.state.store.transaction() as c:
        assert H.lift_cooled_quarantines(c) == ["ops"]
        assert H.bot(c, "ops")["state"] == "active"


@pytest.mark.parametrize("task_ref", [None, " \t\u2003\n\u00a0"])  # a blank ref of any whitespace is none
def test_a_chat_loop_holds_its_chat_while_tasks_still_run(api, task_ref):
    machine = task_bot(api, lanes=True)
    message = post(api, "chat/ops", {"text": "Check the export."})
    if task_ref is not None:
        with api.app.state.store.transaction() as c:
            refs = {**H.message(c, message["id"])["refs"], "task": task_ref}
            c.execute("UPDATE messages SET refs=? WHERE id=?", (H._dump(refs), message["id"]))
    chat = started(api, machine)
    assert not chat.get("task") and chat["lane"] == "main"
    target = new_task(api, "Check the archive")
    refusals(api, chat, target)
    [hold] = holds(api)
    assert hold["task_id"] is None and hold["conversation_id"] == chat["message"]["conversation_id"]
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "active"
    stopped = post(api, f"attempts/{chat['id']}/renew", {}, machine["token"])
    assert stopped["stop"] and stopped["stop_reason"].startswith("Quarantined:")
    refused = post(api, "messages", {"to": "finance", "text": "Keep trying."}, chat["token"], expected=403)
    assert refused["error"]["code"] == "quarantined"
    post(api, f"attempts/{chat['id']}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    assert job_state(api, chat["job_id"]) == "queued"
    reply = post(api, "chat/ops", {"text": "Try again."})
    direct = started(api, machine)
    assert direct["job_id"] == reply["id"]
    assert started(api, machine)["task"]["id"] == target["id"]
    post(
        api,
        f"attempts/{direct['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Checked."},
        machine["token"],
    )
    assert claim(api, machine) is None
    post(api, "bots/ops/quarantine/clear", {})
    assert claim(api, machine)["job_id"] == chat["job_id"]


def test_unattributed_refusals_keep_the_bot_wide_stop(api):
    with api.app.state.store.transaction() as c:
        for _ in range(H.QUARANTINE_AT + 1):
            with pytest.raises(H.Refused):
                H.refuse(c, "bot:ops", "identity", "Only a person may do this")
        assert H.bot(c, "ops")["state"] == "quarantined"
    assert holds(api) == []


def test_one_unattributed_refusal_keeps_a_later_task_loop_bot_wide(api):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    attempt = started(api, machine)
    with api.app.state.store.transaction() as c:
        with pytest.raises(H.Refused):
            H.refuse(c, "bot:ops", "reach", "No source for this refused write")
    refusals(api, attempt, task)
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "quarantined"
    assert holds(api) == []


def test_a_scoped_stop_keeps_the_named_outside_action_for_review_after_clear(api):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    attempt = started(api, machine)
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            "events": [
                {"seq": 1, "kind": "status", "payload": {"state": "active", "tool_events": True}},
                {
                    "seq": 2,
                    "kind": "tool",
                    "payload": {"name": "Bash", "status": "started", "summary": "gh pr merge 42 --squash"},
                },
            ]
        },
        machine["token"],
    )
    refusals(api, attempt, task)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "interrupted", "last_seq": 2}, machine["token"])
    assert job_state(api, attempt["job_id"]) == "uncertain"
    post(api, "bots/ops/quarantine/clear", {})
    assert claim(api, machine) is None
    assert job_state(api, attempt["job_id"]) == "uncertain"


@pytest.mark.parametrize("failure", ["archived", "chat_notice", "task_notice", "release"])
def test_a_bad_release_preserves_other_cooldowns_and_the_rest_of_the_scheduler_tick(
    api, time_machine, monkeypatch, failure
):
    from backend import task_quarantine as Q
    from backend.scheduler import Scheduler

    time_machine.move_to("2026-11-04T12:00:00Z", tick=False)
    chat = post(api, "chat/ops", {"text": "Check the export."})
    bad = new_task(api, "Check the export") if failure == "task_notice" else None
    good = new_task(api, "Check the archive", owner="finance")
    bad_scope = "task:" + bad["id"] if bad else "chat:" + chat["conversation_id"]
    with api.app.state.store.transaction() as c:
        Q.hold(c, "ops", bad_scope, "Repeated refusals", {"rule": "identity"})
        Q.hold(c, "finance", "task:" + good["id"], "Repeated refusals", {"rule": "identity"})
    if failure == "archived":
        revision = next(b for b in get(api, "bots") if b["id"] == "ops")["revision"]
        post(api, "bots/ops/archive", {"expected_revision": revision})
    elif failure in ("chat_notice", "task_notice"):
        original = Q._release_notice

        def broken_notice(c, row):
            original(c, row)
            if row["bot_id"] == "ops":
                raise RuntimeError("Notice delivery failed after writing")

        monkeypatch.setattr(Q, "_release_notice", broken_notice)
    else:
        original = H.event

        def broken_release(c, actor, action, target="", detail=None):
            if action == "quarantine.released" and target == "bot:ops":
                raise RuntimeError("This release cannot be recorded")
            return original(c, actor, action, target, detail)

        monkeypatch.setattr(H, "event", broken_release)
    following = []
    catch_up = H.notes_settle_catch_up

    def after_release(c, limit):
        following.append(True)
        return catch_up(c, limit)

    monkeypatch.setattr(H, "notes_settle_catch_up", after_release)
    time_machine.shift(H.QUARANTINE_COOLDOWN_S + 1)
    Scheduler(api.app.state.store, api.app.state.execution).tick()
    assert following, "the step after cooldowns must run"
    assert [r["bot_id"] for r in holds(api)] == (["ops"] if failure == "release" else [])
    with api.app.state.store.read() as c:
        released = {r[0] for r in c.execute("SELECT target FROM events WHERE action='quarantine.released'")}
        assert released == ({"bot:finance"} if failure == "release" else {"bot:ops", "bot:finance"})
        assert any("has lifted" in m["body"] for m in H.task_comments(c, good["id"]))
        messages = H.task_comments(c, bad["id"]) if bad else H.messages(c, chat["conversation_id"])
        assert not any("has lifted" in m["body"] for m in messages), "failed or skipped notices leave no partial write"


def _task_mutation(api, token, mutation, n):
    from backend import task_quarantine as Q

    tasks = [
        new_task(api, f"{title} {n}", owner="scout")
        for title in ("Check the export", "Check the archive", "Check the summary")
    ]
    other = tasks[2]
    requests = []
    for task in tasks[:2]:
        tid, body, suffix = task["id"], {}, mutation
        version = get(api, "tasks/" + tid)["task"]["version"]
        if mutation == "snooze":
            body = {"until": H.shift(H.now(), days=2), "why": "Back after the export.", "version": version}
        elif mutation == "unsnooze":
            post(api, f"tasks/{tid}/snooze", {"until": H.shift(H.now(), days=2)})
            body = {"why": "The export is back."}
        elif mutation == "done":
            body = {"note": "Checked.", "version": version}
        elif mutation == "move":
            body = {"to": "next", "why": "Checked by hand.", "version": version}
        elif mutation == "owner":
            body = {"owner": "ops", "why": "Ops has the export.", "version": version}
        elif mutation in ("relations", "reverse_relation"):
            suffix, body = "relations", {"task": other["id"], "kind": "related"}
            if mutation == "reverse_relation":
                tid, body["task"] = other["id"], tid
        elif mutation == "links":
            body = {"url": "https://acme.example/export"}
        elif mutation == "unlink":
            link = post(api, f"tasks/{tid}/links", {"url": "https://acme.example/export"})["links"][0]
            suffix, body = "links", {"remove": link["id"]}
        elif mutation == "files":
            body = {"name": "report.txt", "text": "Checked the report."}
        elif mutation in ("edit", "delete_comment"):
            comment = post(api, f"tasks/{tid}/comments", {"text": "Checking the report."}, token)["comment"]
            suffix = "comments/" + comment["id"] + ("/delete" if mutation == "delete_comment" else "")
            body = {} if mutation == "delete_comment" else {"text": "Checked the report."}
        elif mutation == "update":
            suffix = ""
            body = {"version": get(api, "tasks/" + tid)["task"]["version"], "title": task["title"] + " again"}
        requests.append((f"tasks/{tid}" + ("/" + suffix if suffix else ""), body))
    with api.app.state.store.transaction() as c:
        Q.hold(c, H.actor_id(tasks[0]["owner_id"]), "task:" + tasks[0]["id"], "Repeated refusals", {"rule": "identity"})
        before = dict(c.execute("SELECT * FROM tasks WHERE id=?", (tasks[0]["id"],)).fetchone())
    path, body = requests[0]
    result = post(api, path, body, token, expected=403)
    assert result["error"]["code"] == "quarantined"
    with api.app.state.store.read() as c:
        assert dict(c.execute("SELECT * FROM tasks WHERE id=?", (tasks[0]["id"],)).fetchone()) == before
    path, body = requests[1]
    post(api, path, body, token)
    post(api, "bots/scout/quarantine/clear", {})
    path, body = requests[0]
    post(api, path, body, token)


def _held_notes(api, machine, source, n):
    from backend import bot_to_bot as B
    from backend import task_quarantine as Q

    with api.app.state.store.transaction() as c:
        if source.startswith("chat"):
            message = H.say(c, "bot:finance", "bot:ops", "The export is ready to check.")
            scope = "chat:" + message["conversation_id"]
            if source == "chat_blank_task":
                c.execute("UPDATE messages SET refs=? WHERE id=?", (H._dump({"task": " \t\u2003"}), message["id"]))
        else:
            task = H.task_create(c, "bot:finance", f"Check the export {n}", "Check the report.", "bot:ops")
            message = H.task_comment(c, "bot:finance", task["id"], "The export is ready to check.", session="bot:ops")
            scope = "task:" + task["id"]
            if source != "task":
                refs = {k: v for k, v in message["refs"].items() if k != "task"}
                if source == "task_id":
                    refs["task_id"] = task["id"]
                elif source == "task_padded":
                    refs["task"] = " \t\u2003" + task["id"] + "\n\u00a0"
                c.execute("UPDATE messages SET refs=? WHERE id=?", (H._dump(refs), message["id"]))
        Q.hold(c, "ops", scope, "Repeated refusals", {"rule": "identity"})
        pending = H._one(c, "SELECT * FROM notes WHERE message_id=?", (message["id"],))
        free = H.say(c, "bot:cpo", "bot:ops", "The archive is ready to check.")
    other = new_task(api, f"Check the archive {n}")
    attempt = post(api, "jobs/claim", {"next_run": True, "start_places": True}, machine["token"])["attempt"]
    assert attempt["task"]["id"] == other["id"]
    assert [n["message"] for n in attempt["notes"] if n.get("message")] == [free["id"]]
    with api.app.state.store.transaction() as c:
        note = H.note(c, pending["id"])
        assert H.note_waiting(c, note) and H.notes_waiting_counts(c, ["ops"])["ops"] == 1
        assert all(note[key] is None for key in ("carried_by", "settled_at", "canceled_at"))
        assert H.message(c, message["id"])["read_at"] is None
        assert B.continue_backlog(c, "ops") is None, "a held note must not start a backlog loop"
    if not source.startswith("chat"):
        row = get(api, "tasks/" + task["id"])["task"]
        result = post(
            api, "tasks/" + task["id"], {"version": row["version"], "title": "Check it"}, attempt["token"], expected=403
        )
        assert result["error"]["code"] == "quarantined"
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": attempt["lane"]}, machine["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])
    post(api, "bots/ops/quarantine/clear", {})
    if source.startswith("chat"):
        new_task(api, f"Check the summary {n}")
    resumed = post(api, "jobs/claim", {"next_run": True, "start_places": True}, machine["token"])["attempt"]
    assert [n["message"] for n in resumed["notes"] if n.get("message")] == [message["id"]]
    with api.app.state.store.read() as c:
        assert H.note(c, pending["id"])["carried_by"] == resumed["id"]
        assert H.message(c, message["id"])["read_at"] is not None


def fresh_work(api, token, n):
    """Another held-task pair for the same bot: a new task and its sibling, titled apart."""
    return (
        token,
        new_task(api, f"Check the export {n}", owner="scout"),
        new_task(api, f"Check the archive {n}", owner="scout"),
    )


def _named(label, call, *args):
    """Run one loop case; a failed assert names the mutation or source in its message."""
    try:
        call(*args)
    except AssertionError as error:
        raise AssertionError(f"[{label}] {error}") from error


def _every(api, external_work, mutations, case):
    for n, mutation in enumerate(mutations):
        _named(mutation, case, api, external_work if n == 0 else fresh_work(api, external_work[0], n), mutation)


def test_external_message_mutations_check_the_stored_message_and_native_task(api, external_work):
    """Every message mutations route is fenced for a held task, one fresh task and hold per route."""
    _every(
        api,
        external_work,
        ["ack", "edit", "delete", "react", "unreact"],
        _external_message_mutations_check_the_stored_message_and_native_task,
    )


def test_external_thread_mutations_check_the_stored_thread_task(api, external_work):
    """Every thread mutations route is fenced for a held task, one fresh task and hold per route."""
    _every(
        api,
        external_work,
        ["create", "subthread", "rename", "read", "read-all", "follow", "unfollow", "pin", "unpin"],
        _external_thread_mutations_check_the_stored_thread_task,
    )


def test_external_task_mutations_fence_the_explicit_task_and_allow_an_unheld_task(api):
    """Every task route is fenced for a held task, one fresh trio of tasks and one hold per route."""
    from backend.tests.helpers.agents import credential, hermes_bot

    hermes_bot(api)
    token = credential(api)["token"]
    for n, mutation in enumerate(
        [
            "snooze",
            "unsnooze",
            "done",
            "move",
            "owner",
            "relations",
            "reverse_relation",
            "links",
            "unlink",
            "files",
            "edit",
            "delete_comment",
            "update",
        ]
    ):
        _named(mutation, _task_mutation, api, token, mutation, n)


def test_notes_from_held_sources_stay_pending_and_unread_until_release(api, monkeypatch):
    from backend import threads

    monkeypatch.setattr(threads, "NOTES_READ", 1)
    machine = task_bot(api, lanes=True)
    for n, source in enumerate(["task", "task_padded", "task_id", "task_room", "chat", "chat_blank_task"]):
        _named(source, _held_notes, api, machine, source, n)


@pytest.mark.parametrize("scope", ["task", "bot", "manual"])
def test_human_task_reply_runs_during_a_quarantine_and_auto_work_waits(api, time_machine, scope):
    from backend import task_quarantine

    time_machine.move_to("2026-11-04T12:00:00Z", tick=False)
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    with api.app.state.store.transaction() as c:
        if scope == "task":
            task_quarantine.hold(c, "ops", "task:" + task["id"], "10 repeated refusals today", {"rule": "test"})
        elif scope == "bot":
            H.quarantine(c, "ops", "10 repeated refusals today")
        else:
            H.status_set(c, "human:ana", "ops", "quarantined")
    assert claim(api, machine) is None
    time_machine.shift(1)
    post(api, f"tasks/{task['id']}/comments", {"text": "Please check it again.", "to": "bot:ops"})
    attempt = started(api, machine)
    assert attempt["task"]["id"] == task["id"]
    renewed = post(api, f"attempts/{attempt['id']}/renew", {}, machine["token"])
    assert not renewed.get("stop")
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Checked again."},
        machine["token"],
    )
    assert any(m["body"] == "Checked again." for m in get(api, f"conversations/{task['conversation_id']}/messages"))
    assert claim(api, machine) is None
