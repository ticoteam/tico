"""The derived Inbox (backend/inbox.py): one list of a person's Tasks, Threads and Mail, read from where each lives.

Guards: a write held for the person's review is one item, in Tasks, never also a Threads item; an open @ on a task's own
thread is in Threads; a snooze made in the Inbox is the Needs-you snooze (one store); a state is
set only on the version the person saw; Done is refused off Threads; a pin outlives the snooze; counts stop at 99+; the
Inbox Rules keep the text they replaced. Fictional people only: ana, ben, cara."""

import base64
import time
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import hubdb as H
from backend import inbox as I
from backend import thread_rail
from backend import threads
from backend.tests.helpers.api import get, headers, post, put
from backend.tests.helpers.asking_bot import asking_bot  # noqa: F401
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.mcp import call, rpc
from backend.tests.helpers.thread_seed import members_thread
from clients import hubtools

# Mail a moment old: older than inbox_rank.MAIL_QUIET_DAYS would go to Hidden by itself.
RECENT_MS = str(int(time.time() * 1000) - 3_600_000)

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
    [hold] = [i for i in listed if i["item_ref"] == "hold:" + hid]
    assert hold["href"] == "/threads/" + held_in, "Review opens the thread the write would land in"
    assert "thread:" + held_in not in found, "the held write is listed once, in Tasks"
    [mention] = [i for i in listed if i["item_ref"] == "thread:" + task["conversation_id"]]
    assert mention["lane"] == "threads" and mention["mention"] is True
    assert inbox(api, "ana-test", lane="threads")["counts"]["lanes"] == {"tasks": 0, "threads": 1, "mail": 0}


def held_reply(api, answered, text, author="human:cara", to=(ANA,)):
    """A run's reply held for Ana's review, as org_rule_check stores it: the message it answers names its conversation."""
    with api.app.state.store.transaction() as c:
        hid = H.new_id()
        payload = {"text": text, "replay": {"attempt": "turn-1", "message": answered, "text": text}}
        c.execute(
            "INSERT INTO org_rule_holds(id, operation, payload, author, destinations, rule_ids, verdict, nonce, state, "
            "reviewer, task_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                hid,
                "reply",
                json.dumps(payload),
                author,
                json.dumps(list(to)),
                "[]",
                "{}",
                "n",
                "held",
                ANA,
                None,
                H.now(),
            ),
        )
    return hid


def test_a_held_reply_says_where_it_was_going_who_wrote_it_and_what_it_says(api):
    """A reply's place is the conversation of the message it answers: its card names that conversation and opens it,
    and its line is its author and the start of its text. One whose conversation the reviewer may not read names who
    it was for instead, and still says what it says (they review it)."""
    seen = members_thread(api, title="Launch")
    unseen = members_thread(api, members=("human:ben",), title="Payroll")
    with api.app.state.store.transaction() as c:
        asked = threads.post(c, "human:cara", seen, "Numbers?")
        asked_away = threads.post(c, "human:cara", unseen, "Payroll?")
    here = held_reply(api, asked["id"], "See [the plan](/doc/1) " + "and more " * 40)
    away = held_reply(api, asked_away["id"], "Paid.", to=(BEN,))
    listed = {i["item_ref"]: i for i in inbox(api, "ana-test")["items"]}
    item = listed["hold:" + here]
    assert item["href"] == "/threads/" + seen
    assert item["title"] == "Held reply · Launch"
    assert item["line"].startswith("Cara") and "See the plan and more" in item["line"] and item["line"].endswith("…")
    other = listed["hold:" + away]
    assert other["title"] == "Held reply to Ben"
    assert other["line"].endswith(": Paid.")


def test_a_snooze_in_the_inbox_is_the_needs_you_snooze_and_clearing_it_brings_it_back(api):
    item = ask_ben(api)
    ref, needs_id = item["item_ref"], item["needs_id"]
    body = {"item_ref": ref, "state": "snoozed", "until": at(hours=2), "expected_version": item["item_version"] + "x"}
    moved = put(api, "inbox/marks", body, token="ben-test", expected=409)
    assert moved["error"]["code"] == "version"
    put(api, "inbox/marks", {**body, "expected_version": item["item_version"]}, token="ben-test")
    assert ref not in refs(api) and ref in refs(api, section="snoozed")
    assert needs_id not in [i["id"] for i in get(api, "needs-you", token="ben-test")["items"]], "one store"
    assert inbox(api)["counts"]["snoozed"] == 1
    put(api, "inbox/marks", {"item_ref": ref, "clear_state": True}, token="ben-test")
    assert ref in refs(api) and ref not in refs(api, section="snoozed")
    assert needs_id in [i["id"] for i in get(api, "needs-you", token="ben-test")["items"]]


def test_a_needs_you_row_carries_the_version_its_snooze_holds(api):
    item = ask_ben(api)
    [row] = [i for i in get(api, "needs-you", token="ben-test")["items"] if i["id"] == item["needs_id"]]
    assert row["item_version"] == item["item_version"], "Snooze from For you sends the version the row was drawn at"
    put(
        api,
        "inbox/marks",
        {
            "item_ref": item["item_ref"],
            "state": "snoozed",
            "until": at(hours=2),
            "expected_version": row["item_version"],
        },
        token="ben-test",
    )
    assert item["item_ref"] in refs(api, section="snoozed")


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
    with monkeypatch.context() as m:
        m.setattr(thread_rail, "CATCH_UP_SCAN", 0)
        I._COUNT_CACHE.clear()
        counted = get(api, "inbox/count", token="ben-test")
        assert (counted["main"], counted["capped"]) == (2, False), "a lane read in part is no 99+: the badge says 2"
        assert inbox(api)["partial_coverage"] is True
    I._COUNT_CACHE.clear()
    monkeypatch.setattr(I, "COUNT_SHOWN", 1)
    counted = get(api, "inbox/count", token="ben-test")
    assert (counted["main"], counted["capped"]) == (1, True)
    page = inbox(api, limit=1)
    assert len(page["items"]) == 1 and page["next_cursor"]
    rest = inbox(api, limit=1, cursor=page["next_cursor"])
    assert len(rest["items"]) == 1 and rest["next_cursor"] is None
    assert rest["items"][0]["item_ref"] != page["items"][0]["item_ref"]


def test_a_threads_walk_stopped_at_the_badges_cap_still_says_99_plus(api, monkeypatch):
    tid = members_thread(api, members=(ANA, BEN))
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", tid, "@ben can you check the lease?")
    monkeypatch.setattr(thread_rail, "CATCH_UP_SHOWN", 1)
    monkeypatch.setattr(I, "COUNT_SHOWN", 1)
    I._COUNT_CACHE.clear()
    counted = get(api, "inbox/count", token="ben-test")
    assert (counted["main"], counted["capped"]) == (1, True), "the walk stopped at its cap: more may wait"


def test_inbox_rules_keep_the_text_they_replaced_for_revert(api):
    first = put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    assert first == {
        "rules": "Hide newsletters.",
        "previous_rules": "",
        "can_revert": True,
        "changed": True,
        "hiding": False,
        "hiding_off": "off",
        "hiding_resumes_at": None,
        "rewrite": {"enabled": False, "model": "tico-low-1.0", "pool": "default"},
        "rewrite_unset": True,
        "rewrite_models": [],
        "rewrite_pools": [],
    }
    put(api, "inbox/rules", {"rules": "Hide newsletters and receipts."}, token="ben-test")
    shown = inbox(api)
    assert (shown["rules"], shown["previous_rules"]) == ("Hide newsletters and receipts.", "Hide newsletters.")
    reverted = put(api, "inbox/rules", {"rules": shown["previous_rules"]}, token="ben-test")
    assert reverted["rules"] == "Hide newsletters."
    assert inbox(api, "ana-test")["rules"] == "", "each person's own"
    # The company's audit says the rules changed, never what they say (an owner reads events whole).
    with api.app.state.store.read() as c:
        logged = [r[0] for r in c.execute("SELECT detail FROM events WHERE action='inbox.rules' ORDER BY created_at")]
    assert [json.loads(d) for d in logged] == [
        {"changed": True, "length": len("Hide newsletters.")},
        {"changed": True, "length": len("Hide newsletters and receipts.")},
        {"changed": True, "length": len("Hide newsletters.")},
    ]
    assert not [d for d in logged if "newsletters" in d]


def test_the_persons_own_assistant_sets_their_rules_only_as_the_switch_allows_and_no_bot_is_offered_it(api):
    rules = "Prioritize:\nCustomers.\n\nHide:\nNewsletters."
    put(api, "inbox/rules", {"rules": "Hide:\nNewsletters."}, token="ana-test")
    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Put customers first in my Inbox.")
    listed = {t["name"] for t in rpc(api, "tools/list", token=attempt["token"])["result"]["tools"]}
    assert "tico_inbox_rules_set" in listed
    err, refused = call(api, "tico_inbox_rules_set", {"rules": rules}, token=attempt["token"])
    assert (err, refused["error"]) == (True, "confirm_required")
    assert inbox(api)["rules"] == ""

    put(api, "access/rules", {"delegated_bots_direct": True})
    err, saved = call(api, "tico_inbox_rules_set", {"rules": rules}, token=attempt["token"])
    assert not err and saved["rules"] == rules and inbox(api)["rules"] == rules, saved
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT actor FROM events WHERE action='inbox.rules' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert row[0] == "assistant:" + BEN
    assert inbox(api, "ana-test")["rules"] == "Hide:\nNewsletters.", "never another person's rules"
    err, refused = call(api, "tico_inbox_rules_set", {}, token="ben-test")
    assert err and refused["error"] == "usage", "the whole text is required"
    assert "bot" not in hubtools.offered_to(hubtools.BY_NAME["tico_inbox_rules_set"])


def test_the_rules_read_alone_say_whether_they_can_hide_anything_now_and_why_not(api, monkeypatch):
    """GET inbox/rules answers with the person's rules, the text Revert puts back and `hiding`, with `hiding_off` the
    known reason nothing new is hidden: no rules, the month's spend cap, the person's own hour or day of Decide calls
    used up (with when it resumes), off (no Decide provider is set up) or unavailable (a demo or rehearsal)."""
    from backend import inbox_cache, judge, limits

    assert get(api, "inbox/rules", token="ben-test") == {
        "rules": "",
        "previous_rules": None,
        "can_revert": False,
        "hiding": False,
        "hiding_off": "no_rules",
        "hiding_resumes_at": None,
        "rewrite": {"enabled": False, "model": "tico-low-1.0", "pool": "default"},
        "rewrite_unset": True,
        "rewrite_models": [],
        "rewrite_pools": [],
    }
    # The test install has no Decide provider at all: Decide is off, read from the real settings, nothing stubbed.
    saved = put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    assert (saved["hiding"], saved["hiding_off"]) == (False, "off")
    # A provider is set up but the install cannot ask it (a demo): unavailable, not off.
    monkeypatch.setattr(judge, "primary_engine", lambda *a, **k: lambda *q: None)
    monkeypatch.setattr(api.app.state.store.settings, "demo", True)
    assert get(api, "inbox/rules", token="ben-test")["hiding_off"] == "unavailable"
    monkeypatch.undo()
    monkeypatch.setattr(inbox_cache, "engine_for", lambda *a, **k: None)
    monkeypatch.setattr(judge, "over_spend_cap", lambda *a, **k: (10.0, 8.0))  # the month's spend at its cap
    assert get(api, "inbox/rules", token="ben-test")["hiding_off"] == "cap"
    monkeypatch.undo()

    monkeypatch.setattr(inbox_cache, "engine_for", lambda *a, **k: object())  # Decide on
    shown = get(api, "inbox/rules", token="ben-test")
    assert (shown["hiding"], shown["hiding_off"], shown["hiding_resumes_at"]) == (True, None, None)
    assert put(api, "inbox/rules", {"rules": "Hide newsletters.\nHide receipts."}, token="ben-test")["hiding"] is True
    # The person's own hour of decide.rank used up: an engine is still built, but every new ask is refused.
    hour = limits.ceilings(judge.DECIDE_RANK)["hr"]
    now = limits.clock_ms()
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO limit_hits(action_id, scope, action, at) VALUES (?,?,?,?)",
            [(f"t{n}", inbox_cache.scope_of(BEN), judge.DECIDE_RANK, now - 1000) for n in range(hour)],
        )
    used = get(api, "inbox/rules", token="ben-test")
    assert (used["hiding"], used["hiding_off"]) == (False, "limit"), used
    assert used["hiding_resumes_at"] and used["hiding_resumes_at"] > H.now()
    assert get(api, "inbox/rules", token="ana-test")["hiding_off"] == "no_rules", "each person's own window"
    cleared = put(api, "inbox/rules", {"rules": ""}, token="ben-test")
    assert (cleared["hiding"], cleared["hiding_off"]) == (False, "no_rules")


def test_saving_the_same_rules_changes_nothing_and_offers_no_undo(api):
    """A save of the text already saved says `changed: false` and keeps the last real change's `previous_rules`, so
    the Assistant never offers an undo that would roll back an edit the person made on the Rules sheet."""
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    sheet = put(api, "inbox/rules", {"rules": "Hide receipts."}, token="ben-test")
    assert sheet["changed"] is True
    same = put(api, "inbox/rules", {"rules": "Hide receipts."}, token="ben-test")
    assert (same["changed"], same["rules"], same["previous_rules"]) == (False, "Hide receipts.", "Hide newsletters.")
    assert get(api, "inbox/rules", token="ben-test")["previous_rules"] == "Hide newsletters.", "Revert's history kept"


def test_the_persons_own_assistant_reads_their_rules_without_their_inbox_and_undoes_its_save(api, monkeypatch):
    from backend import inbox

    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    put(api, "inbox/rules", {"rules": "Hide:\nNewsletters."}, token="ana-test")
    put(api, "access/rules", {"delegated_bots_direct": True})
    _, attempt = assistant_turn(api, "ben-test", "What are my Inbox rules?")
    listed = {t["name"] for t in rpc(api, "tools/list", token=attempt["token"])["result"]["tools"]}
    assert "tico_inbox_rules_show" in listed

    def no_items(*a, **k):
        raise AssertionError("reading the rules builds no Inbox")

    monkeypatch.setattr(inbox, "build", no_items)
    err, shown = call(api, "tico_inbox_rules_show", {}, token=attempt["token"])
    assert not err and shown["rules"] == "Hide newsletters.", shown
    err, saved = call(
        api, "tico_inbox_rules_set", {"rules": "Hide newsletters.\nHide receipts."}, token=attempt["token"]
    )
    assert not err and saved["previous_rules"] == "Hide newsletters.", saved
    # "undo": the Assistant saves the text its save replaced.
    err, undone = call(api, "tico_inbox_rules_set", {"rules": saved["previous_rules"]}, token=attempt["token"])
    assert not err and undone["rules"] == "Hide newsletters."
    assert get(api, "inbox/rules", token="ana-test")["rules"] == "Hide:\nNewsletters.", "never another person's"
    assert "bot" not in hubtools.offered_to(hubtools.BY_NAME["tico_inbox_rules_show"])


def test_with_the_switch_off_the_assistant_puts_a_rules_change_on_the_persons_own_confirm_card(api):
    """With "Assistant acts without asking" off, the save is refused, a card proposing it is made, and only the
    person's own tap saves it, as them; the Assistant's direct save stays refused."""
    rules = "Prioritize:\nCustomers."
    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Put customers first in my Inbox.")
    err, refused = call(api, "tico_inbox_rules_set", {"rules": rules}, token=attempt["token"])
    assert (err, refused["error"]) == (True, "confirm_required")

    operation = {
        "summary": "Put customers first, above the lease from Dr. Ortiz",
        "method": "PUT",
        "path": "/api/v2/inbox/rules",
        "body": {"rules": rules},
    }
    card = post(api, "assistant/actions", operation, token=attempt["token"])["action"]
    assert (card["status"], card["owner"]) == ("pending", BEN)
    # The card's words are the server's: what confirming does, and the whole new text in its lines.
    assert (card["summary"], card["description"]) == ("Save these Inbox Rules", "Replace your Inbox Rules with these")
    assert card["diff"] == [{"field": "rules", "new": rules}]
    assert inbox(api)["rules"] == "", "nothing saved before the tap"
    post(api, f"assistant/actions/{card['id']}/confirm", {}, token=attempt["token"], expected=403)
    post(api, f"assistant/actions/{card['id']}/confirm", {}, token="ana-test", expected=404)
    assert inbox(api)["rules"] == ""

    # A client that never showed the rules (a page opened before this release) cannot confirm them: told to reload.
    old = post(api, f"assistant/actions/{card['id']}/confirm", {}, token="ben-test", expected=409)
    assert old["error"]["code"] == "reload", old
    assert inbox(api)["rules"] == ""
    done = post(api, f"assistant/actions/{card['id']}/confirm", SHOWN, token="ben-test")["action"]
    assert done["status"] == "done" and done["result"]["status_code"] == 200, done["result"]
    assert inbox(api)["rules"] == rules and inbox(api, "ana-test")["rules"] == "", "Ben's own rules only"

    err, refused = call(api, "tico_inbox_rules_set", {"rules": "Hide:\nEverything."}, token=attempt["token"])
    assert (err, refused["error"]) == (True, "confirm_required"), "the card opened no direct write"
    assert inbox(api)["rules"] == rules
    # The company's audit (events, read whole by its owner) never carries the rules or the Assistant's words for them.
    with api.app.state.store.read() as c:
        logged = [
            r[0]
            for r in c.execute(
                "SELECT detail FROM events WHERE action IN ('assistant.action.proposed','assistant.action.confirmed')"
            )
        ]
    assert len(logged) == 2 and not [d for d in logged if "Customers" in d or "Ortiz" in d], logged

    clear = {**operation, "summary": "Drop the Ortiz rule", "body": {"rules": "  "}}
    card = post(api, "assistant/actions", clear, token=attempt["token"])["action"]
    assert (card["summary"], card["description"]) == ("Clear your Inbox Rules", "Clear all your Inbox Rules")

    # Another teammate may withdraw a waiting card, but its answer never carries the person's words.
    pending = post(api, "assistant/actions", operation, token=attempt["token"])["action"]
    gone = post(api, f"assistant/actions/{pending['id']}/withdraw", {}, token="ana-test")["action"]
    assert gone["status"] == "withdrawn" and "Customers" not in json.dumps(gone), gone
    assert inbox(api)["rules"] == rules


SHOWN = {"shown": ["inbox_rules"]}


def test_the_assistants_own_propose_command_puts_the_whole_rules_text_on_a_card(api):
    """The command the playbook gives the Assistant (`tico assistant propose`) makes the card from a JSON body whose
    text has line breaks, quotes and apostrophes, word for word; a body that is not JSON (a raw line break) makes no
    card, so there is no card to say is waiting."""
    from backend.tests.helpers.automation_cli import Client
    from clients import cli_spec, hubcli
    from clients.tico import APIError

    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Put customers first in my Inbox.")
    rules = 'Prioritize:\nCustomers\' mail, "VIP" first.\nHide:\nReceipts \\ invoices.'

    def propose(body):
        argv = ["assistant", "propose", "--summary", "s", "--method", "PUT", "--path", "/api/v2/inbox/rules"]
        args = hubcli.parser().parse_args([*argv, "--body", body])
        return cli_spec.of(args).call(Client(api, attempt["token"]), args)

    try:
        propose('{"rules": "Hide:\nReceipts."}')
        raise AssertionError("a raw line break in --body made a card")
    except APIError as refused:
        assert "must be JSON" in str(refused)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0, "no card"

    card = propose(json.dumps({"rules": rules}))["action"]
    assert card["status"] == "pending" and card["diff"] == [{"field": "rules", "new": rules}], card
    done = post(api, f"assistant/actions/{card['id']}/confirm", SHOWN, token="ben-test")["action"]
    assert done["status"] == "done" and inbox(api)["rules"] == rules


def test_a_rules_card_written_before_the_person_changed_their_rules_never_overwrites_them(api):
    """A card carries the rules it was written against: when the person saved others since, confirming it saves
    nothing and the card ends as out of date, so the newer rules are never lost to an old card."""
    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Put customers first in my Inbox.")
    operation = {"summary": "s", "method": "PUT", "path": "/api/v2/inbox/rules", "body": {"rules": "Customers first."}}
    card = post(api, "assistant/actions", operation, token=attempt["token"])["action"]
    assert [d["field"] for d in card["diff"]] == ["rules"], "the guard is no line on the card"

    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    ended = post(api, f"assistant/actions/{card['id']}/confirm", SHOWN, token="ben-test", expected=409)
    assert ended["error"]["code"] == "version_conflict", ended
    assert inbox(api)["rules"] == "Hide newsletters."
    # The route itself refuses a save written against other rules, for any caller that sends the guard.
    stale = put(api, "inbox/rules", {"rules": "x", "expected_revision": "0" * 64}, token="ben-test", expected=409)
    assert stale["error"]["code"] == "revision" and inbox(api)["rules"] == "Hide newsletters."


def test_threads_marked_done_never_crowd_out_one_that_needs_the_person(api, monkeypatch):
    """The walk stops at the CATCH_UP_SHOWN roots that still need the person, never at the ones they marked Done: here
    the cap is two, both Done, and the third thread is still listed. Each thread item has its newest message's line."""
    from backend import thread_rail

    monkeypatch.setattr(thread_rail, "CATCH_UP_SHOWN", 2)
    made = [members_thread(api, members=(ANA, BEN), title=f"Lease {n}") for n in range(3)]
    for n, tid in enumerate(made):
        with api.app.state.store.transaction() as c:
            threads.post(c, "human:cara", tid, f"@ben the lease, part {n}?\nDetails below.")
    first = [i for i in inbox(api)["items"] if i["lane"] == "threads"]
    assert len(first) == 2
    assert {i["line"] for i in first} <= {f"@ben the lease, part {n}?" for n in range(3)}, (
        "the newest message's first line"
    )
    for item in first:
        done = {"item_ref": item["item_ref"], "state": "done", "expected_version": item["item_version"]}
        put(api, "inbox/marks", done, token="ben-test")
    [left] = set(made) - {i["thread_id"] for i in first}
    shown = [i for i in inbox(api)["items"] if i["lane"] == "threads"]
    assert [i["thread_id"] for i in shown] == [left]
    assert shown[0]["line"].startswith("@ben the lease")


def test_a_page_goes_on_after_its_last_item_whatever_left_before_it(api):
    """The cursor is the last item's place in the order, not a count: an item that leaves page one (snoozed here)
    neither skips nor repeats one on page two. A cursor that is not one of ours, a score past a float included, is 400."""
    first, second = ask_ben(api), ask_ben(api, "OK the price?", "Price the launch")
    page = inbox(api, limit=1)
    assert [i["item_ref"] for i in page["items"]] == [first["item_ref"]]
    snooze = {"item_ref": first["item_ref"], "state": "snoozed", "until": at(hours=1)}
    put(api, "inbox/marks", {**snooze, "expected_version": first["item_version"]}, token="ben-test")
    rest = inbox(api, limit=1, cursor=page["next_cursor"])
    assert [i["item_ref"] for i in rest["items"]] == [second["item_ref"]] and rest["next_cursor"] is None

    def cursor(text):
        return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")

    for bad in (
        '["v1", 1e999, "", ""]',
        '["v1", 1' + "0" * 400 + ', "", ""]',
        '["v1", NaN, "", ""]',
        "[0]",
        "{",
        '["v2", 1, "", ""]',
    ):
        got = api.get(f"/api/v2/inbox?cursor={cursor(bad)}", headers={"Authorization": "Bearer ben-test"})
        assert got.status_code == 400 and got.json()["error"]["code"] == "cursor", bad


def _last_seq(api, tid):
    with api.app.state.store.read() as c:
        return c.execute("SELECT last_seq FROM conversations WHERE id=?", (tid,)).fetchone()[0]


def _read_seq(api, tid, actor=BEN):
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?", (tid, actor)
        ).fetchone()
    return row[0] if row else 0


def test_mark_read_reads_to_what_was_shown_and_is_one_write_with_its_done(api):
    """Mark read sends the seq the person was shown: a reply that came during the Undo window stays unread. With an open
    @ it is one write with the Done: when the thread moved on, the Done is refused (409) and nothing is read either."""
    plain = members_thread(api, members=(ANA, BEN), title="Plain")
    with api.app.state.store.transaction() as c:
        threads.post(c, ANA, plain, "The lease is signed.")
    [item] = [i for i in inbox(api)["items"] if i["item_ref"] == "thread:" + plain]
    shown = _last_seq(api, plain)
    with api.app.state.store.transaction() as c:
        threads.post(c, ANA, plain, "One more thing about the deposit.")  # lands in the Undo window
    put(
        api,
        "inbox/marks",
        {"item_ref": item["item_ref"], "read_marks": [{"thread_id": plain, "seq": shown}]},
        token="ben-test",
    )
    assert _read_seq(api, plain) == shown < _last_seq(api, plain)
    assert item["item_ref"] in refs(api), "the reply is still new"

    asked = members_thread(api, members=(ANA, BEN), title="Asked")
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", asked, "@ben can you check the lease?")
    [item] = [i for i in inbox(api)["items"] if i["item_ref"] == "thread:" + asked]
    shown, before = _last_seq(api, asked), _read_seq(api, asked)
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", asked, "And the deposit?")
    body = {
        "item_ref": item["item_ref"],
        "state": "done",
        "expected_version": item["item_version"],
        "read_marks": [{"thread_id": asked, "seq": shown}],
    }
    assert put(api, "inbox/marks", body, token="ben-test", expected=409)["error"]["code"] == "version"
    assert _read_seq(api, asked) == before, "refused whole: nothing read"
    other = members_thread(api, members=(ANA, BEN), title="Elsewhere")
    stray = {**body, "expected_version": None, "state": None, "read_marks": [{"thread_id": other, "seq": 1}]}
    assert put(api, "inbox/marks", stray, token="ben-test", expected=422)["error"]["code"] == "read_marks"


def test_the_inbox_tools_mark_as_the_person_and_the_switch_holds_back_their_assistants_mark(api):
    """tico_inbox_show and tico_inbox_mark are the Inbox's own routes: Ben reads and marks Ben's own items; Ben's
    Assistant is listed both, and its mark is a write the switch "Assistant acts without asking" holds back; a bot is
    never offered them."""
    item = ask_ben(api)
    ref = item["item_ref"]
    err, shown = call(api, "tico_inbox_show", {"lane": "tasks"}, token="ben-test")
    assert not err and [i["item_version"] for i in shown["items"] if i["item_ref"] == ref] == [item["item_version"]]
    snooze = {"item_ref": ref, "state": "snoozed", "until": at(hours=2), "expected_version": item["item_version"]}

    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Snooze the launch note for two hours.")
    listed = {t["name"] for t in rpc(api, "tools/list", token=attempt["token"])["result"]["tools"]}
    assert {"tico_inbox_show", "tico_inbox_mark"} <= listed
    err, refused = call(api, "tico_inbox_mark", snooze, token=attempt["token"])
    assert (err, refused["error"]) == (True, "confirm_required")
    assert ref in refs(api), "nothing was marked"

    put(api, "access/rules", {"delegated_bots_direct": True})
    err, marked = call(api, "tico_inbox_mark", snooze, token=attempt["token"])
    assert not err and (marked["state"], marked["lane"]) == ("snoozed", "tasks"), marked
    assert ref not in refs(api) and ref in refs(api, section="snoozed")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT by FROM inbox_marks WHERE item_ref=?", (ref,)).fetchone()[0] == "assistant:" + BEN
    err, back = call(api, "tico_inbox_mark", {"item_ref": ref, "clear_state": True}, token="ben-test")
    assert not err and back["state"] is None and ref in refs(api)
    for name in ("tico_inbox_show", "tico_inbox_mark"):
        assert "bot" not in hubtools.offered_to(hubtools.BY_NAME[name]), name


def test_a_plain_unread_thread_marked_done_over_mcp_leaves_until_its_next_message(api):
    """Done is for any thread, not only one with an open @: tico_inbox_mark clears an unread thread that never
    mentioned the person, held at the version they saw."""
    tid = members_thread(api, members=(ANA, BEN))
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", tid, "The lease is signed.")
    [item] = [i for i in inbox(api)["items"] if i["item_ref"] == "thread:" + tid]
    assert not item.get("mention")
    done = {"item_ref": item["item_ref"], "state": "done", "expected_version": item["item_version"]}
    err, marked = call(api, "tico_inbox_mark", done, token="ben-test")
    assert not err and marked["state"] == "done", marked
    assert item["item_ref"] not in refs(api) and item["item_ref"] not in refs(api, section="hidden")
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", tid, "And the deposit is paid.")
    assert item["item_ref"] in refs(api), "a new message is a new version: it is back"


def test_a_state_and_clear_state_together_are_refused_and_change_nothing(api):
    item = ask_ben(api)
    both = {"item_ref": item["item_ref"], "state": "snoozed", "until": at(hours=1), "clear_state": True}
    both["expected_version"] = item["item_version"]
    assert put(api, "inbox/marks", both, token="ben-test", expected=422)["error"]["code"] == "clear_state"
    assert item["item_ref"] in refs(api)
    err, refused = call(api, "tico_inbox_mark", both, token="ben-test")
    assert err and refused["error"] == "clear_state", refused


def test_inbox_sources_roundtrip_controls_external_feeds_and_validates_modes(api, monkeypatch):
    """GET/PUT /api/v2/inbox/sources uses unified `<provider>:<id>` sources, rejects unknown ids or unsupported modes
    (422), prunes stale keys, and applies saved modes across Email and Slack."""
    from backend import gmail_live, gmail_watch
    from backend.modules.channels.mail import inbox_mail

    inbox_mail.clear()
    now = H.now()
    with api.app.state.store.transaction() as c:
        ch_id = threads.create(c, ANA, audience="company", title="#sales")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-sales',?,'#sales','C000999999','sales','active',?,?,?)",
            (ch_id, ANA, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-sales',?,?,1,'live','manual',?,?)",
            (ch_id, BEN, now, now),
        )
        threads.post(c, ANA, ch_id, "General channel chatter")
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-ben', 'ben@acme.example', 'ben', 'personal', 'active', 'human:ben', ?, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-shared', 'team@acme.example', NULL, 'shared', 'active', 'human:ana', ?, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO mailbox_accesses(id, mailbox_id, grantee_type, grantee_id, level, granted_by, created_at, updated_at) "
            "VALUES ('ma-1', 'box-shared', 'person', 'ben', 'read', 'human:ana', ?, ?)",
            (now, now),
        )

    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: "token")
    monkeypatch.setattr(gmail_live, "labels", lambda c, addr, **k: [])
    monkeypatch.setattr(
        gmail_live,
        "inbox_unread",
        lambda c, addr, limit, **k: [
            {
                "id": f"m-{addr}",
                "thread_id": f"t-{addr}",
                "from": f"Sender <s@{addr.split('@')[0]}.example>",
                "subject": f"Mail for {addr}",
                "internal_date": RECENT_MS,
                "label_ids": ["INBOX", "UNREAD"],
            }
        ],
    )

    got = get(api, "inbox/sources", token="ben-test")["sources"]
    by_id = {s["id"]: s for s in got}
    assert by_id["email:box-ben"]["mode"] == "all" and by_id["email:box-ben"]["modes"] == ["all", "off"]
    assert by_id["email:box-shared"]["mode"] == "off" and by_id["email:box-shared"]["detail"] == "Shared inbox"
    assert by_id[f"slack:{ch_id}"]["mode"] == "mentions"
    assert by_id[f"slack:{ch_id}"]["modes"] == ["mentions", "all", "off"]

    # Reject unknown source id and unsupported mode (email does not accept 'mentions').
    assert put(api, "inbox/sources", {"modes": {"slack:does-not-exist": "all"}}, token="ben-test", expected=422)
    assert put(api, "inbox/sources", {"modes": {"email:box-ben": "mentions"}}, token="ben-test", expected=422)

    # Defaults: personal mail included, shared mail off, Slack channel mentions-only (quiet chatter excluded).
    default_refs = refs(api)
    assert "mail:box-ben:t-ben@acme.example" in default_refs
    assert "mail:box-shared:t-team@acme.example" not in default_refs
    assert f"thread:{ch_id}" not in default_refs

    # Enable shared mailbox, disable personal mailbox, set Slack channel to 'all'.
    saved = put(
        api,
        "inbox/sources",
        {"modes": {"email:box-ben": "off", "email:box-shared": "all", f"slack:{ch_id}": "all"}},
        token="ben-test",
    )["sources"]
    saved_modes = {s["id"]: s["mode"] for s in saved}
    assert saved_modes == {"email:box-ben": "off", "email:box-shared": "all", f"slack:{ch_id}": "all"}

    updated_refs = refs(api)
    assert "mail:box-ben:t-ben@acme.example" not in updated_refs
    assert "mail:box-shared:t-team@acme.example" in updated_refs
    assert f"thread:{ch_id}" in updated_refs


def test_setting_unfollowed_slack_channel_to_all_subscribes_for_new_messages_while_mentions_work_by_default(api):
    """A teammate does not need to follow a company Slack channel separately: mentions surface by default, and
    switching the channel to `all` in Inbox Sources follows it at `live` so new non-mention messages land in Inbox."""
    now = H.now()
    with api.app.state.store.transaction() as c:
        dev_id = threads.create(c, ANA, audience="company", title="#developer")["id"]
        other_id = threads.create(c, ANA, audience="company", title="#general")["id"]
        for lid, tid, ref, cid, name in (
            ("lnk-dev", dev_id, "#developer", "C000DEV01", "developer"),
            ("lnk-gen", other_id, "#general", "C000GEN01", "general"),
        ):
            c.execute(
                "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
                "created_at,updated_at) VALUES (?,?,?,?,?,'active',?,?,?)",
                (lid, tid, ref, cid, name, ANA, now, now),
            )
        threads.post(c, ANA, dev_id, "Earlier chatter before Ben subscribed")
        threads.post(c, ANA, other_id, "Hey @ben can you check this?")

    # Default mode is `mentions`: Ben sees the @mention in #general even without following, and not chatter in #developer.
    initial = refs(api)
    assert f"thread:{other_id}" in initial
    assert f"thread:{dev_id}" not in initial

    # Switching #developer to `all` automatically follows it at `live` so new messages land in Inbox.
    put(api, "inbox/sources", {"modes": {f"slack:{dev_id}": "all"}}, token="ben-test")
    with api.app.state.store.transaction() as c:
        threads.post(c, ANA, dev_id, "New deploy alert in developer")
    assert f"thread:{dev_id}" in refs(api)


def test_duplicate_task_thread_dedupes_in_all_lane_only_and_stays_in_threads_lane(api):
    """When a task has both an open ask and an active @mention thread in main, the unified `all` lane shows one row
    (the task ask), while `lane=threads` still shows the thread."""
    asked = ask_ben(api)
    tid = asked["task_id"]
    with api.app.state.store.transaction() as c:
        conv_id = c.execute("SELECT conversation_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
        threads.post(c, ANA, conv_id, "@ben urgent follow-up on the launch note")

    items = inbox(api)["items"]
    matching = [i for i in items if i.get("task_id") == tid]
    assert len(matching) == 1
    assert matching[0]["lane"] == "tasks" and matching[0]["item_ref"] == asked["item_ref"]
    assert f"thread:{conv_id}" not in [i["item_ref"] for i in items]

    thread_items = inbox(api, lane="threads")["items"]
    assert f"thread:{conv_id}" in [i["item_ref"] for i in thread_items]


def test_delegated_personal_mailbox_in_sources_taints_assistant_turn_while_shared_does_not(api, monkeypatch):
    """Guard S1 (fail-closed): enabling another person's delegated personal mailbox in Sources taints personal mail
    reads even when the viewer has no personal mailbox of their own, while a shared mailbox does not."""
    from backend import channel_hooks, gmail_live, gmail_watch
    from backend.modules.channels.mail import inbox_mail

    inbox_mail.clear()
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-exec', 'ana@acme.example', 'ana', 'personal', 'active', 'human:ana', ?, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO mailbox_accesses(id, mailbox_id, grantee_type, grantee_id, level, granted_by, created_at, updated_at) "
            "VALUES ('ma-exec', 'box-exec', 'person', 'ben', 'read', 'human:ana', ?, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-team', 'team@acme.example', NULL, 'shared', 'active', 'human:ana', ?, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO mailbox_accesses(id, mailbox_id, grantee_type, grantee_id, level, granted_by, created_at, updated_at) "
            "VALUES ('ma-team', 'box-team', 'person', 'ben', 'read', 'human:ana', ?, ?)",
            (now, now),
        )

    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: "token")
    monkeypatch.setattr(gmail_live, "labels", lambda c, addr, **k: [])
    monkeypatch.setattr(
        gmail_live,
        "inbox_unread",
        lambda c, addr, limit, **k: [
            {
                "id": f"m-{addr}",
                "thread_id": f"t-{addr}",
                "from": "Board <board@outside.example>",
                "subject": f"Private note for {addr}",
                "internal_date": RECENT_MS,
                "label_ids": ["INBOX", "UNREAD"],
            }
        ],
    )
    tainted = []
    monkeypatch.setattr(channel_hooks.mail(), "taint_personal_read", lambda store, who, addr: tainted.append(addr))

    # Shared mailbox alone does NOT trigger personal-read taint.
    put(api, "inbox/sources", {"modes": {"email:box-team": "all"}}, token="ben-test")
    assert "mail:box-team:t-team@acme.example" in refs(api)
    assert tainted == []

    # Delegated personal mailbox MUST trigger personal-read taint even though Ben has no personal mailbox of his own.
    put(api, "inbox/sources", {"modes": {"email:box-exec": "all", "email:box-team": "off"}}, token="ben-test")
    assert "mail:box-exec:t-ana@acme.example" in refs(api)
    assert tainted == ["ana@acme.example"]


def test_hidden_by_factual_reason_attached_only_on_hidden_items():
    from backend import inbox as inbox_mod
    from backend import inbox_rank as rank_

    assert inbox_mod._hidden_by({"lane": "mail", "list_id": "news.acme.example"}) == "Mailing list · matched Hide rules"
    assert (
        inbox_mod._hidden_by({"lane": "mail", "_labels": ["CATEGORY_PROMOTIONS"]}) == "Promotion · matched Hide rules"
    )
    assert (
        inbox_mod._hidden_by({"lane": "mail", "sender": "Receipts <billing@vendor.example>"})
        == "From vendor.example · matched Hide rules"
    )
    assert inbox_mod._hidden_by({"lane": "threads", "audience": "company"}) == "Company thread · matched Hide rules"
    assert inbox_mod._hidden_by({"lane": "tasks"}) == "Task · matched Hide rules"

    item = rank_.Item("mail:b:t1", "mail", "2026-12-10T00:00:00Z", "v1")
    cd = {"item_ref": "mail:b:t1", "lane": "mail", "sender": "News <a@digest.example>", "list_id": "digest"}
    pub_hidden = inbox_mod._public(None, cd, rank_.Ranked(item, "hidden", 0.2), False)
    pub_main = inbox_mod._public(None, cd, rank_.Ranked(item, "main", 0.6), False)
    assert pub_hidden["hidden_by"] == "Mailing list · matched Hide rules"
    assert "hidden_by" not in pub_main


def test_non_general_pipelines_default_to_pull_only_and_follow_sources_mode(api):
    """Non-General pipelines appear under Inbox Sources defaulting to `mentions` (stage-gate asks stay on the board),
    `all` pushes them into Inbox, and `off` suppresses even direct @mentions on their task threads."""
    from backend.tests.helpers import engine as X

    with api.app.state.store.transaction() as c:
        stage = {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "line": "Ship it?", "person": BEN, "who_oks": "people_only"}]}  # fmt: skip
        X.pipeline(c, "video", "Video Production", (stage,), manager=ANA)
        task = X.new_task(c, ANA, "Launch cut", "video", assignee=ANA)
        threads.post(c, ANA, task["conversation_id"], "Hey @ben quick check on this cut")

    sources = {s["id"]: s for s in get(api, "inbox/sources", token="ben-test")["sources"]}
    assert "pipeline:general" not in sources
    assert sources["pipeline:video"]["mode"] == "mentions"
    assert sources["pipeline:video"]["modes"] == ["mentions", "all", "off"]

    # Default `mentions`: stage-gate ask is excluded from Tasks lane, while explicit @mention surfaces in Threads.
    task_refs = {i["item_ref"] for i in get(api, "inbox?lane=tasks", token="ben-test")["items"]}
    thread_refs = {i["thread_id"] for i in get(api, "inbox?lane=threads", token="ben-test")["items"]}
    assert not any(r.startswith("ask:") for r in task_refs)
    assert task["conversation_id"] in thread_refs

    # `all`: stage-gate ask enters Inbox Tasks lane.
    put(api, "inbox/sources", {"modes": {"pipeline:video": "all"}}, token="ben-test")
    task_refs_all = {i["item_ref"] for i in get(api, "inbox?lane=tasks", token="ben-test")["items"]}
    ask_ref = next(r for r in task_refs_all if r.startswith("ask:"))

    # Pinned ask stays visible even after switching the pipeline back to `mentions` or `off`.
    put(api, "inbox/marks", {"item_ref": ask_ref, "pinned": True}, token="ben-test")
    put(api, "inbox/sources", {"modes": {"pipeline:video": "off"}}, token="ben-test")
    assert ask_ref in {i["item_ref"] for i in get(api, "inbox?lane=tasks", token="ben-test")["items"]}
    assert task["conversation_id"] not in {
        i["thread_id"] for i in get(api, "inbox?lane=threads", token="ben-test")["items"]
    }

    # Unpinned while `off`: ask disappears again.
    put(api, "inbox/marks", {"item_ref": ask_ref, "pinned": False}, token="ben-test")
    assert ask_ref not in {i["item_ref"] for i in get(api, "inbox?lane=tasks", token="ben-test")["items"]}

    # Snoozed unfollowed task thread stays reachable under `off` (S1 — unfollow first so it exercises `extra`).
    with api.app.state.store.transaction() as c:
        c.execute(
            "DELETE FROM thread_followers WHERE thread_id=? AND actor=?",
            (task["conversation_id"], BEN),
        )
    put(api, "inbox/sources", {"modes": {"pipeline:video": "mentions"}}, token="ben-test")
    th_item = next(
        i
        for i in get(api, "inbox?lane=threads", token="ben-test")["items"]
        if i["thread_id"] == task["conversation_id"]
    )
    put(
        api,
        "inbox/marks",
        {
            "item_ref": th_item["item_ref"],
            "state": "snoozed",
            "until": H.shift(H.now(), days=3),
            "expected_version": th_item["item_version"],
        },
        token="ben-test",
    )
    put(api, "inbox/sources", {"modes": {"pipeline:video": "off"}}, token="ben-test")
    assert task["conversation_id"] in {
        i["thread_id"] for i in get(api, "inbox?lane=threads&section=snoozed", token="ben-test")["items"]
    }

    # S6: active passed task wait stays in `passed` when pipeline is off, but drops once side chat is archived.
    with api.app.state.store.transaction() as c:
        side_tid = threads.create(c, BEN, audience="personal", members=[ANA, BEN], title="Side chat")["id"]
        now = H.now()
        c.execute(
            "INSERT INTO inbox_item_threads(id, owner_actor, item_ref, thread_id, passed_at, created_at, updated_at) "
            "VALUES ('link-s6', ?, ?, ?, ?, ?, ?)",
            (BEN, ask_ref, side_tid, now, now, now),
        )
    assert ask_ref in {i["item_ref"] for i in get(api, "inbox?lane=tasks&section=passed", token="ben-test")["items"]}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), side_tid))
    assert ask_ref not in {i["item_ref"] for i in get(api, "inbox?lane=tasks&section=main", token="ben-test")["items"]}

    # Unfollowed task thread in `mentions` mode marked Done does not reopen on an unrelated reply (S5).
    put(api, "inbox/sources", {"modes": {"pipeline:video": "mentions"}}, token="ben-test")
    put(api, "inbox/marks", {"item_ref": th_item["item_ref"], "clear_state": True}, token="ben-test")
    put(
        api,
        "inbox/marks",
        {"item_ref": th_item["item_ref"], "state": "done", "expected_version": th_item["item_version"]},
        token="ben-test",
    )
    with api.app.state.store.transaction() as c:
        threads.post(c, ANA, task["conversation_id"], "Unrelated follow-up without mention")
    assert task["conversation_id"] not in {
        i["thread_id"] for i in get(api, "inbox?lane=threads", token="ben-test")["items"]
    }


def test_tasks_lane_count_only_fallback_and_hold_title_respects_task_sql(api, monkeypatch):
    """`tasks_lane` filters non-General stage waits even when `task` is None (count_only fallback, S4), keeps non-stage
    `paused` waits (S3), and `_holds` omits titles of tasks hidden by `auth.task_sql` (S2)."""
    from backend import inbox as inbox_mod
    from backend.tests.helpers import engine as X

    with api.app.state.store.transaction() as c:
        stage = {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "line": "Go?", "person": BEN, "who_oks": "people_only"}]}  # fmt: skip
        X.pipeline(c, "ops", "Ops", (stage,), manager=ANA)
        ops_task = X.new_task(c, ANA, "Ops task", "ops", assignee=ANA)
        priv_task = H.task_create(c, ANA, "Top secret budget", "Private", ANA, private=True, lint=False)
        pub_task = H.task_create(c, ANA, "Public roadmap", "Public", ANA, lint=False)

    fake_waits = [
        {"kind": "ask", "id": "a1", "task_id": ops_task["id"], "task": None, "line": "Go?"},
        {"kind": "paused", "id": "p1", "task_id": ops_task["id"], "task": {"pipeline_id": "ops"}, "line": "Paused"},
    ]
    monkeypatch.setattr(inbox_mod, "_waits", lambda c, auth, who, co: list(fake_waits))
    monkeypatch.setattr(inbox_mod, "_holds", lambda c, auth, who, count_only=False: [])
    with api.app.state.store.read_transaction() as c:
        who = threads.actor_viewer(c, BEN).who
        got = inbox_mod.tasks_lane(c, api.app.state.auth, who, count_only=True, source_modes={})
    assert [g["kind"] for g in got] == ["paused"]

    # S2: _holds uses auth.task_sql for task title visibility.
    monkeypatch.undo()
    from backend import org_rule_check

    now = H.now()
    with api.app.state.store.transaction() as c:
        for hid, tid in (("h-priv", priv_task["id"]), ("h-pub", pub_task["id"])):
            c.execute(
                "INSERT INTO org_rule_holds(id, state, operation, author, reviewer, task_id, payload, verdict, "
                "rule_ids, destinations, nonce, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (hid, "held", "message", ANA, BEN, tid, "{}", '{"outcome":"blocked"}', "[]", "[]", f"n-{hid}", now),
            )
    monkeypatch.setattr(
        org_rule_check,
        "held_messages",
        lambda c, v, limit=None: [
            {"id": "h-priv", "operation": "message", "author": ANA, "role": "reviewer", "created_at": now},
            {"id": "h-pub", "operation": "message", "author": ANA, "role": "reviewer", "created_at": now},
        ],
    )
    with api.app.state.store.read_transaction() as c:
        who = threads.actor_viewer(c, BEN).who
        holds = {h["id"]: h for h in inbox_mod._holds(c, api.app.state.auth, who, count_only=False)}
    assert holds["h-pub"]["target"] == "Public roadmap"
    assert holds["h-priv"]["target"] == ""


def test_wanted_interleaves_lanes_and_hold_title_is_descriptive(monkeypatch):
    """`wanted()` keeps the highest-ranked overall item first while round-robin interleaving across lanes so threads
    cannot starve mail or tasks; `_hold_title` describes the operation and target without generic boilerplate."""
    from backend import inbox as inbox_mod
    from backend import inbox_cache as cache_mod
    from backend import inbox_rank as rank_

    built = inbox_mod.Built()
    rows = [
        ({"item_ref": "thread:1", "lane": "threads", "kind": "thread", "title": "T1"}, 0.9),
        ({"item_ref": "thread:2", "lane": "threads", "kind": "thread", "title": "T2"}, 0.8),
        ({"item_ref": "thread:3", "lane": "threads", "kind": "thread", "title": "T3"}, 0.7),
        ({"item_ref": "mail:1", "lane": "mail", "kind": "mail", "title": "M1"}, 0.2),
        ({"item_ref": "ask:1", "lane": "tasks", "kind": "ask", "title": "A1"}, 0.1),
    ]
    built.ranked = built.every = [
        (cd, rank_.Ranked(rank_.Item(cd["item_ref"], cd["lane"], "2026-12-17T00:00:00Z", "v1"), "main", sc))
        for cd, sc in rows
    ]
    monkeypatch.setattr(inbox_mod, "_teammates", lambda c: set())
    monkeypatch.setattr(cache_mod, "TOP", 3)
    got = [w.item_ref for w in inbox_mod.wanted(None, built)]
    assert got == ["thread:1", "mail:1", "ask:1"]

    assert inbox_mod._hold_title("threads", "Release 1.0", "reviewer") == "Held thread message · Release 1.0"
    assert inbox_mod._hold_title("mail", "", "reviewer") == "Held email"
    assert inbox_mod._hold_title("unknown_op", "", "reviewer") == "A write is held for your review"


def test_a_confirm_card_names_what_it_acts_on_who_asks_and_why(api):
    """A Confirm card (`tico_ok`) is never a bare "Close": its title is its summary and the task it acts on, its line
    the why its step carries (else what confirming does), its sender the agent whose card it is. A task Ben may not
    read is never named."""
    from backend import assistant
    from backend.auth import Identity

    task = post(api, "tasks", {"owner": "ben", "title": "Weekly review", "body": "Please."}, "ben-test")
    with api.app.state.store.transaction() as c:
        secret = H.task_create(c, ANA, "Top secret budget", "Private", ANA, private=True, lint=False)
    room = get(api, "assistant", "ben-test")["room_id"]
    store = api.app.state.store
    ben = Identity(BEN, "owner", "ben@acme.example")

    def propose(summary, path, body):
        with store.transaction() as c:
            made = assistant.create_proposal(
                c, store.settings, ben, H.conversation(c, room), "assistant", summary, "POST", path, body
            )
        return "tico_ok:" + made["action"]["id"]

    close = propose("Close", f"/api/v2/tasks/{task['id']}/move", {"to": "closed", "version": 1, "why": "Shipped."})
    named = propose(
        "Close Weekly review", f"/api/v2/tasks/{task['id']}/move", {"to": "closed", "version": 1, "why": "Done."}
    )
    other = post(api, "tasks", {"owner": "ben", "title": "Monthly review", "body": "Please."}, "ben-test")

    def stored(path, body, description, proposer="bot:release"):
        """A card as an agent leaves it, with no message in the chat."""
        row = {"id": H.new_id(), "owner": BEN, "room": room, "path": path, "body": json.dumps(body), "at": H.now()}
        with store.transaction() as c:
            c.execute(
                "INSERT INTO assistant_actions(id,owner,conversation_id,summary,method,path,body,status,created_at,"
                "proposer,description) VALUES(:id,:owner,:room,'Close','POST',:path,:body,'pending',:at,:by,:said)",
                {**row, "by": proposer, "said": description},
            )
        return "tico_ok:" + row["id"]

    def step(task_ref, **extra):
        return {"method": "POST", "path": f"/api/v2/tasks/{task_ref}/move", "body": {"to": "closed", **extra}}

    secret_card = stored(f"/api/v2/tasks/{secret['id']}/move", {"to": "closed"}, "Close task “Top secret budget”")
    same_task = stored(
        "/api/v2/assistant/batch",
        {"actions": [step(task["id"], why="Shipped."), step(str(task["number"]))]},  # one task, by id and number
        "Close 1 task",
    )
    two = stored("/api/v2/assistant/batch", {"actions": [step(task["id"]), step(other["id"])]}, "Close 2 tasks")
    answer = stored(
        f"/api/v2/tasks/{task['id']}/asks/r1/answer", {"value": "no", "note": "Not this week"}, "Send back the ask"
    )
    cards = {i["item_ref"]: i for i in inbox(api, lane="tasks")["items"] if i["kind"] == "tico_ok"}
    assert cards[close]["title"] == "Close · Weekly review"
    assert cards[close]["line"] == "Shipped." and cards[close]["sender"] == "bot:" + store.settings.assistant_bot
    assert cards[named]["title"] == "Close Weekly review", "a summary that names it already is left as it is"
    shown = cards[secret_card]
    assert shown["title"] == "Close" and shown["line"] == "" and shown["sender"] == "bot:release"
    assert "Top secret" not in json.dumps(shown), "a task Ben may not read is never named, nor its description said"
    assert cards[same_task]["title"] == "Close · Weekly review" and cards[same_task]["line"] == "Shipped."
    assert cards[two]["title"] == "Close · 2 tasks" and cards[two]["line"] == "Close 2 tasks"
    assert cards[answer]["line"] == "Send back the ask", "an answer's note is the person's words, not a why"


def test_open_assignments_follow_the_assignee_including_subtasks(api):
    parent = post(api, "tasks", {"title": "Plan launch", "owner": "ben"})
    child = post(api, "tasks", {"title": "Choose a date", "parent": parent["id"], "owner": "ben"})
    tid = child["id"]

    def assigned(token="ben-test"):
        return {i["task_id"] for i in inbox(api, token, lane="tasks")["items"] if i["kind"] == "task"}

    assert assigned() == {parent["id"], tid}
    assert get(api, "inbox/count", token="ben-test")["main"] == 2
    assert assigned("cara-test") == set()
    post(api, f"tasks/{tid}/owner", {"owner": "cara", "why": "Cara has the dates"})
    assert assigned() == {parent["id"]}
    assert get(api, "inbox/count", token="ben-test")["main"] == 1
    assert assigned("cara-test") == {tid}
    post(api, f"tasks/{tid}/done", {"note": "Friday"}, token="cara-test")
    assert not assigned("cara-test")
    post(api, f"tasks/{tid}/move", {"to": "reopen", "why": "Friday unavailable"})
    assert assigned("cara-test") == {tid}


def test_assignment_in_a_quiet_pipeline_with_another_stage_owner_and_mention(api):
    from backend.tests.helpers import engine as X

    with api.app.state.store.transaction() as c:
        X.pipeline(c, "ops", "Ops", ({"name": "Review", "owner": ANA},), manager=ANA)
        task = X.new_task(c, ANA, "Check launch", "ops", assignee=BEN)
        assert task["owner_id"] == ANA
        threads.post(c, ANA, task["conversation_id"], "@ben Confirm the date")
    [card] = inbox(api)["items"]
    assert card["task_id"] == task["id"] and card["kind"] == "task"
    assert card["stage_name"] == "Review"
    put(api, "inbox/sources", {"modes": {"pipeline:ops": "off"}}, token="ben-test")
    assert refs(api) == [card["item_ref"]]


def test_assignment_yields_to_a_visible_approval_and_returns_after_withdrawal(api):
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, "Review proposal", "Details.", BEN, lint=False)
        asked = H.task_ask(c, ANA, task["id"], BEN, "OK this?", kind="ok", seen_version=task["version"])
    for lane in ("all", "tasks"):
        [card] = inbox(api, lane=lane)["items"]
        assert card["requirement_id"] == asked["requirement_id"]
    with api.app.state.store.transaction() as c:
        H.task_withdraw_ask(c, ANA, asked["requirement_id"], "No longer needed")
    [assigned] = inbox(api)["items"]
    assert assigned["task_id"] == task["id"] and assigned["kind"] == "task"


def test_an_assigned_task_snoozes_and_archives_until_it_is_given_again(api):
    task = post(api, "tasks", {"title": "Plan launch", "owner": "ben"})
    ref = f"assignment:{task['id']}"

    def section(name="main"):
        return [i["item_ref"] for i in get(api, f"inbox?section={name}", token="ben-test")["items"]]

    def mark(**body):
        [version] = [
            i["item_version"]
            for name in ("main", "snoozed")
            for i in get(api, f"inbox?section={name}", token="ben-test")["items"]
            if i["item_ref"] == ref
        ] or [None]
        return put(api, "inbox/marks", {"item_ref": ref, "expected_version": version, **body}, token="ben-test")

    def say(text):
        with api.app.state.store.transaction() as c:
            threads.post(c, ANA, H.task(c, task["id"])["conversation_id"], text)

    say("@ben Confirm the date")
    assert section() == [ref]
    mark(state="snoozed", until=H.shift(H.now(), days=1))
    assert section() == [] and section("snoozed") == [ref]  # its thread goes with it
    assert get(api, "inbox/count", token="ben-test")["main"] == 0
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_marks SET until=? WHERE item_ref=?", (H.shift(H.now(), days=-1), ref))
    assert section() == [ref] and section("snoozed") == []

    mark(state="done")
    assert section() == [] and section("snoozed") == []
    with api.app.state.store.read() as c:
        row = H.task(c, task["id"])
        assert (row["status"], row["assignee_id"]) == ("open", BEN)
    put(api, "inbox/marks", {"item_ref": ref, "clear_state": True}, token="ben-test")  # Undo
    assert section() == [ref]

    mark(state="done")
    say("@ben The venue changed")
    [found] = section()
    assert found.startswith("thread:")  # the new message, not the task
    post(api, f"tasks/{task['id']}/owner", {"owner": "cara", "why": "Cara has the dates"})
    post(api, f"tasks/{task['id']}/owner", {"owner": "ben", "why": "Ben again"})
    assert section() == [ref]
    mark(state="done")
    post(api, f"tasks/{task['id']}/done", {"note": "Friday"}, token="ben-test")
    post(api, f"tasks/{task['id']}/move", {"to": "reopen", "why": "Friday unavailable"})
    assert section() == [ref]


def test_a_snoozed_approval_keeps_its_assignment_out_too(api):
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, "Review proposal", "Details.", BEN, lint=False)
        H.task_ask(c, ANA, task["id"], BEN, "OK this?", kind="ok", seen_version=task["version"])
    [card] = inbox(api, lane="tasks")["items"]
    until = H.shift(H.now(), days=1)
    body = {"item_ref": card["item_ref"], "state": "snoozed", "until": until, "expected_version": card["item_version"]}
    put(api, "inbox/marks", body, token="ben-test")
    assert inbox(api, lane="tasks")["items"] == []


def test_an_agents_blocking_subtask_is_the_persons_and_a_reply_leaves_it_in_their_inbox(asking_bot):  # noqa: F811
    api, _model, token = asking_bot

    def file(**body):
        r = api.post("/api/v2/tasks", json={"body": "x", **body}, headers=headers(token))
        assert r.status_code == 200, r.text
        return r.json()["task"]["id"]

    def row(tid):
        with api.app.state.store.read() as c:
            return H.task(c, tid)

    def assigned():
        return [i["task_id"] for i in inbox(api)["items"] if i["kind"] == "task"]

    parent = file(owner="bot:ops", title="Plan the launch")
    child = file(owner="ben", title="Pick the launch date", parent=parent)
    task = row(child)
    assert task["owner_id"] == task["assignee_id"] == BEN
    assert assigned() == [child] and len(inbox(api)["items"]) == 1
    post(api, f"threads/{task['conversation_id']}/messages", {"text": "I'll tell you tomorrow"}, token="ben-test")
    with api.app.state.store.read() as c:  # the reply still reaches the agent that asked
        assert c.execute(
            "SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.sender_id=? AND m.recipient_id='bot:ops'",
            (BEN,),
        ).fetchone()
    assert assigned() == [child]
    post(api, f"tasks/{child}/done", {"note": "Friday"}, token="ben-test")
    assert assigned() == []
