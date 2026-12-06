"""The derived Inbox (backend/inbox.py): one list of a person's Tasks, Threads and Mail, read from where each lives.

Guards: a write held for the person's review is one item, in Tasks, never also a Threads item; an open @ on a task's own
thread is in Threads; a snooze made in the Inbox is the Needs-you snooze (one store, either door undoes it); a state is
set only on the version the person saw; Done is refused off Threads; a pin outlives the snooze; counts stop at 99+; the
Inbox Rules keep the text they replaced. Fictional people only: ana, ben, cara."""

import json
from datetime import datetime, timedelta, timezone

from backend import hubdb as H
from backend import inbox as I
from backend import threads
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.thread_attention import members_thread

ANA, BEN = "human:ana", "human:ben"


def at(**shift):
    return (datetime.now(timezone.utc) + timedelta(**shift)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def inbox(api, token="ben-test", **query):
    path = "inbox" + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
    return get(api, path, token=token)


def refs(api, token="ben-test", **query):
    return [i["item_ref"] for i in inbox(api, token, **query)["items"]]


def ask_ben(api, line="OK the launch note?", title="Write the launch note"):
    """Ana asks Ben for an OK; the ask's Inbox item in Ben's list."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, title, "Due Friday.", ANA, lint=False)
        asked = H.task_ask(c, ANA, task["id"], BEN, line, kind="ok", seen_version=H.task(c, task["id"])["version"])
    found = [i for i in inbox(api)["items"] if i.get("requirement_id") == asked["requirement_id"]]
    assert len(found) == 1 and found[0]["lane"] == "tasks" and found[0]["item_ref"].startswith("ask:")
    return found[0]


def held_post(api, thread_id, reviewer=ANA):
    """A native thread post held for `reviewer`'s review, as org_rule_check stores it."""
    with api.app.state.store.transaction() as c:
        hid = H.new_id()
        c.execute(
            "INSERT INTO org_rule_holds(id, operation, payload, author, destinations, rule_ids, verdict, nonce, state, "
            "reviewer, task_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                hid,
                "threads",
                json.dumps({"replay": {"thread_id": thread_id}}),
                "human:cara",
                "[]",
                "[]",
                "{}",
                "nonce",
                "held",
                reviewer,
                None,
                H.now(),
            ),
        )
    return hid


def test_a_held_write_is_one_item_in_tasks_and_a_task_threads_mention_is_in_threads(api):
    held_in = members_thread(api)
    hid = held_post(api, held_in)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, BEN, "Budget review", "Details.", BEN, requester_actor=ANA, lint=False)
        threads.post(c, BEN, task["conversation_id"], "@ana the budget total needs your check.")
    # Catch up itself still lists the held write's thread: only the Inbox moves it to Tasks.
    assert held_in in {i["thread"]["id"] for i in get(api, "threads/catch-up", token="ana-test")["items"]}
    listed = inbox(api, "ana-test")["items"]
    found = [i["item_ref"] for i in listed]
    assert found.count("hold:" + hid) == 1
    assert "thread:" + held_in not in found, "the held write is listed once, in Tasks"
    [mention] = [i for i in listed if i["item_ref"] == "thread:" + task["conversation_id"]]
    assert mention["lane"] == "threads" and mention["mention"] is True
    assert inbox(api, "ana-test", lane="threads")["counts"]["lanes"] == {"tasks": 0, "threads": 1, "mail": 0}


def test_a_snooze_in_the_inbox_is_the_needs_you_snooze_and_either_door_brings_it_back(api):
    item = ask_ben(api)
    ref, needs_id = item["item_ref"], item["needs_id"]
    body = {"item_ref": ref, "state": "snoozed", "until": at(hours=2), "expected_version": item["item_version"] + "x"}
    moved = put(api, "inbox/marks", body, token="ben-test", expected=409)
    assert moved["error"]["code"] == "version"
    put(api, "inbox/marks", {**body, "expected_version": item["item_version"]}, token="ben-test")
    assert ref not in refs(api) and ref in refs(api, section="snoozed")
    assert needs_id not in [i["id"] for i in get(api, "needs-you", token="ben-test")["items"]], "one store"
    assert inbox(api)["counts"]["snoozed"] == 1
    post(api, "needs-you/unsnooze", {"id": needs_id}, token="ben-test")
    assert ref in refs(api) and ref not in refs(api, section="snoozed")
    # Snoozed from Needs you, it is snoozed in the Inbox; brought back from the Inbox, it is back in Needs you.
    post(api, "needs-you/snooze", {"id": needs_id, "until": at(hours=1)}, token="ben-test")
    assert ref in refs(api, section="snoozed")
    put(api, "inbox/marks", {"item_ref": ref, "clear_state": True}, token="ben-test")
    assert needs_id in [i["id"] for i in get(api, "needs-you", token="ben-test")["items"]]


def test_a_pin_outlives_the_snooze_and_done_is_refused_off_threads(api):
    item = ask_ben(api)
    ref = item["item_ref"]
    done = {"item_ref": ref, "state": "done", "expected_version": item["item_version"]}
    assert put(api, "inbox/marks", done, token="ben-test", expected=422)["error"]["code"] == "done"
    put(api, "inbox/marks", {"item_ref": ref, "pinned": True}, token="ben-test")
    snooze = {"item_ref": ref, "state": "snoozed", "until": at(hours=1), "expected_version": item["item_version"]}
    put(api, "inbox/marks", snooze, token="ben-test")
    put(api, "inbox/marks", {"item_ref": ref, "clear_state": True}, token="ben-test")
    [back] = [i for i in inbox(api)["items"] if i["item_ref"] == ref]
    assert back["pinned"] is True and back["section"] == "main"
    with api.app.state.store.read() as c:
        row = c.execute("SELECT state, pinned, by FROM inbox_marks WHERE item_ref=?", (ref,)).fetchone()
    assert tuple(row) == (None, 1, BEN)
    # Mail is read or archived in Gmail, never Done: refused even on the person's own mailbox.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-ben', 'ben@acme.example', 'ben', 'personal', 'active', ?, ?, ?)",
            (BEN, H.now(), H.now()),
        )
    mail = {"item_ref": "mail:box-ben:t1", "state": "done", "expected_version": "m1"}
    assert put(api, "inbox/marks", mail, token="ben-test", expected=422)["error"]["code"] == "done"


def test_nobody_marks_or_reads_another_persons_inbox_item(api):
    item = ask_ben(api)
    snooze = {"item_ref": item["item_ref"], "pinned": True}
    put(api, "inbox/marks", snooze, token="cara-test", expected=404)
    assert item["item_ref"] not in refs(api, "cara-test")
    other = {"item_ref": "mail:box-ana:t1", "pinned": True}
    put(api, "inbox/marks", other, token="ben-test", expected=404)


def test_a_thread_marked_done_leaves_until_its_next_message(api):
    tid = members_thread(api, members=(ANA, BEN))
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", tid, "@ben can you check the lease?")
    [item] = [i for i in inbox(api)["items"] if i["item_ref"] == "thread:" + tid]
    assert item["mention"] is True
    put(
        api,
        "inbox/marks",
        {"item_ref": item["item_ref"], "state": "done", "expected_version": item["item_version"]},
        token="ben-test",
    )
    assert item["item_ref"] not in refs(api)
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", tid, "And the deposit?")
    assert item["item_ref"] in refs(api), "a new message is a new version: it is back"


def test_counts_stop_at_the_badges_cap_and_mail_unset_never_blocks(api, monkeypatch):
    ask_ben(api)
    ask_ben(api, "OK the price?", "Price the launch")
    counted = get(api, "inbox/count", token="ben-test")
    assert (counted["main"], counted["capped"], counted["mail_status"]) == (2, False, "unconfigured")
    monkeypatch.setattr(I, "COUNT_SHOWN", 1)
    counted = get(api, "inbox/count", token="ben-test")
    assert (counted["main"], counted["capped"]) == (1, True)
    page = inbox(api, limit=1)
    assert len(page["items"]) == 1 and page["next_cursor"]
    rest = inbox(api, limit=1, cursor=page["next_cursor"])
    assert len(rest["items"]) == 1 and rest["next_cursor"] is None
    assert rest["items"][0]["item_ref"] != page["items"][0]["item_ref"]


def test_inbox_rules_keep_the_text_they_replaced_for_revert(api):
    first = put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    assert first == {"rules": "Hide newsletters.", "previous_rules": "", "can_revert": True}
    put(api, "inbox/rules", {"rules": "Hide newsletters and receipts."}, token="ben-test")
    shown = inbox(api)
    assert (shown["rules"], shown["previous_rules"]) == ("Hide newsletters and receipts.", "Hide newsletters.")
    reverted = put(api, "inbox/rules", {"rules": shown["previous_rules"]}, token="ben-test")
    assert reverted["rules"] == "Hide newsletters."
    assert inbox(api, "ana-test")["rules"] == "", "each person's own"
    with api.app.state.store.read() as c:
        logged = c.execute("SELECT detail FROM events WHERE action='inbox.rules' ORDER BY created_at").fetchall()
    assert [json.loads(r[0])["previous_rules"] for r in logged] == [
        "",
        "Hide newsletters.",
        "Hide newsletters and receipts.",
    ]
