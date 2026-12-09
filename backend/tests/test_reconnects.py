"""A bot's task stops on an account a person must fix: one card in its thread, a wait, one wake when it works again.

Before: a refused sign-in or a missing secret on a task left the task open, so stall checks and retries kept waking its
bot, and the person who could fix it got a standalone hold item that never named the task.
"""

import json

import pytest

from backend import hubdb as H
from backend import reconnects as R
from backend.tests.helpers.api import assign, claim, get, headers, post, runner  # noqa: F401
from backend import bot_settings as BS


def heartbeat(api, machine, signed_in, runtime="codex"):
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {
                "schema_version": 1,
                "runtimes": {runtime: {"installed": True, "authenticated": "ready" if signed_in else "missing"}},
                "bots": {"ops": {"runtime": runtime, "ready": True}},
            },
        },
        machine["token"],
    )


def codex_bot(api):
    from backend.tests.helpers.subscriptions import set_runtime

    machine = runner(api)
    assign(api, machine, "ops")
    set_runtime(api, "codex")
    heartbeat(api, machine, True)
    return machine


def task(api, title="Send the Acme renewal quote"):
    used = api.__dict__.setdefault("_titles", {})  # a folded test asks for one title more than once
    used[title] = used.get(title, 0) + 1
    title = title if used[title] == 1 else f"{title} ({used[title]})"
    return post(api, "tasks", {"owner": "ops", "title": title, "body": "Draft and send it."})


def shown(api, t, token="ana-test"):
    return get(api, "tasks/" + t["id"], token)


def wakes(api, t):
    """The reconnect wakes the task's owner got."""
    with api.app.state.store.read() as c:
        return [
            r["body"]
            for r in c.execute(
                "SELECT m.body FROM messages m JOIN conversations cv ON cv.id=m.conversation_id "
                f"WHERE {H.MESSAGE_TASK_SQL}=? AND m.recipient_id='bot:ops' "
                "AND json_extract(m.refs,'$.reconnected') IS NOT NULL",
                (t["id"],),
            )
        ]


def cards(api, t):
    with api.app.state.store.read() as c:
        return [
            json.loads(r[0])["reconnect"]
            for r in c.execute(
                "SELECT m.refs FROM messages m JOIN conversations cv ON cv.id=m.conversation_id "
                f"WHERE {H.MESSAGE_TASK_SQL}=? AND json_extract(m.refs,'$.reconnect') IS NOT NULL",
                (t["id"],),
            )
        ]


def needs(api, token="ana-test"):
    return get(api, "needs-you", token)["items"]


def paused(api, token="ana-test"):
    """The Paused rows in a person's Needs you: one per cause they can fix, with the tasks it holds up."""
    return [i for i in needs(api, token) if i["kind"] == "paused"]


def open_card(api, t, key="google:ana@acme.example", person="human:ana"):
    with api.app.state.store.transaction() as c:
        return R.open(
            c,
            t["id"],
            "ops",
            key,
            "google",
            f"Google ({key.split(':', 1)[1]})",
            person,
            {"kind": "google", "account": key.split(":", 1)[1]},
        )


def drain(api):
    """Finish the tasks an earlier step left and drop its queued runs, so the next claim is this step's."""
    with api.app.state.store.transaction() as c:
        for row in c.execute("SELECT id FROM tasks WHERE status NOT IN ('done','closed')").fetchall():
            H.task_close(c, H.TICO_ACTOR, row["id"], "Done with this step")
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")  # a failed run's retry is still queued
        c.execute("UPDATE attempts SET state='completed' WHERE state NOT IN ('completed','failed','canceled')")
        c.execute("DELETE FROM holds WHERE kind='failing' AND holdable_id='ops'")


def refused(api, machine, attempt, profile=None):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "reconnect"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 0,
            **({"profile_used": profile} if profile else {}),
            "auth_rejected": {"runtime": "codex", "reason": "OAuth session expired and could not be refreshed"},
        },
        machine["token"],
    )


def next_turn(api, machine):
    """The bot's next claim, past the short retry wait its failed run started (backend/run_failures.py)."""
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM holds WHERE kind='failing' AND holdable_id='ops'")
    return claim(api, machine)


def test_chat_sign_in_failure_is_shown_once_and_the_original_job_retries(api):
    machine = codex_bot(api)
    sent = post(api, "chat/ops", {"text": "Summarize Acme."})
    first = next_turn(api, machine)
    turn = first
    for _ in range(2):
        # A provider refusal can complete before the runner acknowledges starting.
        post(
            api,
            f"attempts/{turn['id']}/complete",
            {
                "outcome": "failed",
                "last_seq": 0,
                "auth_rejected": {"runtime": "codex", "reason": "Private provider detail"},
            },
            machine["token"],
        )
        assert next_turn(api, machine) is None
        heartbeat(api, machine, True)
        turn = next_turn(api, machine)
        assert turn["job_id"] == first["job_id"]

    messages = get(api, f"threads/{sent['conversation_id']}/timeline")["messages"]
    [notice] = [message for message in messages if message["kind"] == "notice"]
    assert notice["in_reply_to"] == sent["id"]
    assert "sign-in" in notice["body"] and "retried automatically" in notice["body"]
    assert "Private provider detail" not in notice["body"]
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "restored"}, machine["token"])
    done = post(
        api,
        f"attempts/{turn['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "The Acme summary."},
        machine["token"],
    )
    assert done["message"]["in_reply_to"] == sent["id"]


@pytest.mark.parametrize("acted", [False, True])
def test_claude_sign_in_notice_is_not_work_but_a_tool_call_is(api, acted):
    from backend.tests.helpers.execution_review import job_state
    from backend.tests.helpers.subscriptions import set_runtime

    machine = runner(api)
    assign(api, machine, "ops")
    set_runtime(api, "claude")
    heartbeat(api, machine, True, runtime="claude")
    sent = post(api, "chat/ops", {"text": "Summarize Acme."})
    turn = next_turn(api, machine)
    aid = turn["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "claude"}, machine["token"])
    refusal = "Your Claude session could not be verified."
    events = [
        {"kind": "status", "payload": {"tool_events": True}},
        *([{"kind": "tool", "payload": {"name": "Bash"}}] if acted else []),
        {"kind": "message", "payload": {"text": refusal, "final": False}},
        {"kind": "error", "payload": {"error": refusal}},
    ]
    post(
        api,
        f"attempts/{aid}/events",
        {"events": [{"seq": seq, **event} for seq, event in enumerate(events, 1)]},
        machine["token"],
    )
    post(
        api,
        f"attempts/{aid}/complete",
        {
            "outcome": "failed",
            "last_seq": len(events),
            "text": refusal,
            "auth_rejected": {"runtime": "claude", "reason": refusal},
        },
        machine["token"],
    )
    assert job_state(api, turn["job_id"]) == ("uncertain" if acted else "queued")
    messages = get(api, f"threads/{sent['conversation_id']}/timeline")["messages"]
    [notice] = [message for message in messages if message["kind"] == "notice"]
    assert notice["in_reply_to"] == sent["id"]
    assert refusal not in notice["body"]
    assert next_turn(api, machine) is None
    heartbeat(api, machine, True, runtime="claude")
    resumed = next_turn(api, machine)
    if acted:
        assert resumed is None
    else:
        assert resumed["job_id"] == turn["job_id"]


def report(api, machine, codex):
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {
                "schema_version": 1,
                "runtimes": {"codex": {"installed": True, **codex}},
                "bots": {"ops": {"runtime": "codex", "ready": True}},
            },
        },
        machine["token"],
    )


def test_which_report_row_is_a_logins_own():
    own = {"authenticated": "ready"}
    profiles = {
        "runtimes": {
            "codex": {
                "authenticated": "rejected",
                "profiles": {
                    "": own,
                    "work": {"authenticated": "rejected"},
                    "lab": {"shared_login": True, "authenticated": "missing"},
                },
            }
        }
    }
    assert R._login_state(profiles, "codex", "") == own
    assert R._login_state(profiles, "codex", "work") == {"authenticated": "rejected"}
    assert R._login_state(profiles, "codex", "lab") == own  # shares the computer's login
    assert R._login_state(profiles, "codex", "gone") == {}  # unreported: not ready
    single = {"computer_profile": "acme", "runtimes": {"codex": own}}
    assert R._login_state(single, "codex", "") == R._login_state(single, "codex", "acme") == own
    assert R._login_state(single, "codex", "work") == {}
    assert R._login_state({}, "codex", "") == {}


def ask_secret(api, attempt, env="ACME_CRM_TOKEN", label="the Acme CRM token", **extra):
    opened = api.post(
        "/api/v2/credential-requests", json={"env": env, "label": label, **extra}, headers=headers(attempt["token"])
    )
    assert opened.status_code == 200, opened.text
    return opened.json()


def request_status(api, rid):
    with api.app.state.store.read() as c:
        return c.execute("SELECT status FROM credential_requests WHERE id=?", (rid,)).fetchone()[0]


def ops_machine(api):
    machine = runner(api)
    assign(api, machine, "ops")
    post(
        api, "runners/heartbeat", {"version": "test", "platform": "test", "readiness": {"ops": True}}, machine["token"]
    )
    return machine


def agent_ops_turn(api, title="Connect the Acme CRM for ops"):
    from backend.store import encode
    from backend.tests.helpers.api import ready

    with api.app.state.store.transaction() as c:
        if not c.execute("SELECT 1 FROM bots WHERE id='botops'").fetchone():
            c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")
            c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('botops','ana')")
            BS.write(c, 'botops', {'name': 'botops', 'runtime': 'fake', 'status': 'active'})
    if "_agent_ops_machine" not in api.__dict__:
        machine = api.__dict__["_agent_ops_machine"] = runner(api)
        assign(api, machine, "botops")
        ready(api, machine, ["botops"])
    machine = api.__dict__["_agent_ops_machine"]
    t = post(api, "tasks", {"owner": "botops", "title": title, "body": "Get it working."})
    return t, claim(api, machine, "botops")


def agent_ops_ask(api, attempt, bot, env="ACME_CRM_TOKEN"):
    opened = api.post(
        "/api/v2/credential-requests",
        json={"env": env, "for_bot": bot, "label": f"{bot}'s Acme CRM token", "on_behalf_of": "turn"},
        headers={**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert opened.status_code == 200, opened.text
    return opened.json()


def agent_ops_wakes(api, t):
    with api.app.state.store.read() as c:
        return [
            r["body"]
            for r in c.execute(
                "SELECT m.body FROM messages m JOIN conversations cv ON cv.id=m.conversation_id "
                f"WHERE {H.MESSAGE_TASK_SQL}=? AND m.recipient_id='bot:botops' AND json_extract(m.refs,'$.reconnected') IS NOT NULL",
                (t["id"],),
            )
        ]


def make_private(api, t):
    with api.app.state.store.transaction() as c:
        H.task_update(c, "human:ben", t["id"], private=True)


def hold_item(api, bot="ops"):
    """Fast sign-in failures in a row hold the bot: its Needs-you item, None when a login card stands for it."""
    from types import SimpleNamespace

    from backend import run_failures

    run = {"bot_id": bot, "started_at": H.now(), "created_at": H.now()}
    with api.app.state.store.transaction() as c:
        for _ in range(run_failures.HOLD_AFTER):
            run_failures.failed(c, api.app.state.store.settings, run, SimpleNamespace(text="401 unauthorized"), "a")
        return run_failures.get(c, bot).get("upkeep_task_id")


def login_card(api, t, runner_id="r1"):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO runners(id,label,token_hash,owner_id,created_at) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
            (runner_id, "Acme Mac", "x-" + runner_id, "ana", H.now()),
        )
        return R.login_refused(c, api.app.state.store.settings, "ops", runner_id, "codex", t["id"])


def test_only_a_standing_login_card_stands_for_the_sign_in_hold_item(api):
    t = task(api)
    open_card(api, t)  # a Google card is another cause
    assert hold_item(api)
    from backend import run_failures

    with api.app.state.store.transaction() as c:
        run_failures.release(c, H.TICO_ACTOR, "ops")
    second = task(api, "Book the Acme call")
    assert login_card(api, second)
    assert hold_item(api) is None  # its card is the item
    with api.app.state.store.transaction() as c:
        H.task_close(c, "human:ana", second["id"], "Not needed")
        assert not R.bot_open(c, "ops", "login:")
        assert run_failures.get(c, "ops").get("upkeep_task_id")  # the card went unfixed: the hold's own item is back
    assert [c["status"] for c in cards(api, second)] == ["retired"]


def test_a_card_retires_when_its_task_changes_hands_or_its_bot_is_archived_and_a_later_fix_wakes_nobody(api):
    moved, kept = task(api, "Reply to Acme"), task(api, "Book the Acme call")
    open_card(api, moved)
    open_card(api, kept)
    with api.app.state.store.transaction() as c:
        H.task_update(c, "human:ana", moved["id"], owner="bot:cpo")
        assert R.pending(c, moved["id"]) is None
        from backend import settings_admin

        settings_admin.archive_bot(c, "human:ana", "ops")
        assert R.pending(c, kept["id"]) is None
        assert R.google_connected(c, "ana@acme.example") == []
    assert [c["status"] for c in cards(api, moved) + cards(api, kept)] == ["retired", "retired"]
    assert wakes(api, moved) == wakes(api, kept) == []


def test_a_refused_login_or_a_google_card_holds_the_task_and_one_wake_follows_the_fix(api, monkeypatch):
    from backend import routines

    machine = codex_bot(api)
    # a refused sign in cards the task which waits and wakes once when signed in
    t = task(api)
    attempt = claim(api, machine)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "reconnect"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 0,
            "auth_rejected": {"runtime": "codex", "reason": "OAuth session expired and could not be refreshed"},
        },
        machine["token"],
    )
    [card] = cards(api, t)
    assert card["key"] == f"login:{machine['runner_id']}:codex:_default" and card["status"] == "open"
    assert card["person"] == "human:ana" and card["fix"]["runner"] == machine["runner_id"]
    assert shown(api, t)["task"]["status"] == "open"
    with api.app.state.store.read() as c:
        assert R.hold(c, t["id"])["why"] == "Codex on Test Mac to be reconnected"
    # The bot is Paused on it: one row for the person who can fix it, naming the task (docs/dev/pipelines-v3.md, Paused).
    [row] = paused(api)
    assert row["line"] == "ops has a login to reconnect" and row["task_ids"] == [t["id"]]
    # The same refusal again (the queued job's retry) changes nothing: one card, one item.
    with api.app.state.store.transaction() as c:
        R.login_refused(c, api.app.state.store.settings, "ops", machine["runner_id"], "codex", t["id"])
    assert len(cards(api, t)) == 1
    heartbeat(api, machine, True)
    assert [c["status"] for c in cards(api, t)] == ["fixed"]
    assert shown(api, t)["task"]["status"] == "open"
    assert wakes(api, t) == [f"Reconnected: {t['title']}\nCodex on Test Mac is reconnected. Continue."]
    # Another healthy report finds nothing open: still one wake.
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test2",
            "platform": "test",
            "readiness": {
                "schema_version": 1,
                "runtimes": {"codex": {"installed": True, "authenticated": "ready"}},
                "bots": {"ops": {"runtime": "codex", "ready": True}},
            },
        },
        machine["token"],
    )
    assert len(wakes(api, t)) == 1
    assert paused(api) == []
    # a refused profile waits for that profile not the computers own login
    drain(api)
    t = task(api)
    refused(api, machine, claim(api, machine), profile="work")
    [card] = cards(api, t)
    assert card["key"] == f"login:{machine['runner_id']}:codex:work" and card["label"] == "Codex on Test Mac (work)"
    # The computer's own login ready, a good run on it, and that login ready beside the still-refused profile: the
    # card stands through all three.
    report(api, machine, {"authenticated": "ready", "detail": "signed in"})
    task(api, "Book the Acme call")
    done = next_turn(api, machine)
    post(api, f"attempts/{done['id']}/started", {"thread_id": "other"}, machine["token"])
    post(api, f"attempts/{done['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])
    report(
        api,
        machine,
        {"authenticated": "failed", "profiles": {"": {"authenticated": "ready"}, "work": {"authenticated": "failed"}}},
    )
    assert [c["status"] for c in cards(api, t)] == ["open"] and wakes(api, t) == []
    # That profile's own row ready: fixed, one wake.
    report(
        api,
        machine,
        {"authenticated": "ready", "profiles": {"": {"authenticated": "ready"}, "work": {"authenticated": "ready"}}},
    )
    assert [c["status"] for c in cards(api, t)] == ["fixed"] and len(wakes(api, t)) == 1
    # a run that completes on the refused profile fixes its card and a fallback run does not
    drain(api)
    t = task(api)
    refused(api, machine, claim(api, machine), profile="work")
    for extra, status in (
        ({"profile_used": "work", "fallback": "claude"}, "open"),
        ({"profile_used": "work"}, "fixed"),
    ):
        task(api, f"Reply to Acme ({status})")
        done = next_turn(api, machine)
        post(api, f"attempts/{done['id']}/started", {"thread_id": status}, machine["token"])
        post(api, f"attempts/{done['id']}/complete", {"outcome": "completed", "last_seq": 0, **extra}, machine["token"])
        assert [c["status"] for c in cards(api, t)] == [status]
    assert len(wakes(api, t)) == 1
    # two tasks on one account are one needs you item and each wakes once
    drain(api)
    first, second = task(api, "Reply to Acme"), task(api, "Book the Acme call")
    open_card(api, first)
    open_card(api, second)
    with api.app.state.store.transaction() as c:
        assert R.google_connected(c, "ana@acme.example") == [first["id"], second["id"]]
        assert R.google_connected(c, "ana@acme.example") == []
    assert len(wakes(api, first)) == len(wakes(api, second)) == 1
    assert {shown(api, t)["task"]["status"] for t in (first, second)} == {"open"}
    # a task paused on its card is parked: news about it waits
    t = task(api)
    open_card(api, t, key="google:stall@acme.example")
    with api.app.state.store.transaction() as c:
        from backend import wake_rules

        assert wake_rules.parked(c, H.task(c, t["id"])) == "reconnect"
        R.google_connected(c, "stall@acme.example")  # settled, so it is not left for the next step
    # only the person who can fix it has the item
    t = task(api)
    open_card(api, t, key="google:cara@acme.example", person="human:cara")
    # Cara's own mailbox: hers to connect, not the owner's or an admin's.
    assert [c["person"] for c in cards(api, t)] == ["human:cara"]
    with api.app.state.store.transaction() as c:
        R.google_connected(c, "cara@acme.example")  # settled, so it is not left for the next step
    # the connector cards the mailbox bots recent task and only every refusing service fixes it
    drain(api)
    t = task(api)
    other = post(api, "tasks", {"owner": "cpo", "title": "Plan Q4", "body": "x"})
    monkeypatch.setattr(
        routines,
        "message_bot_mailboxes",
        lambda c, roster=None: [{"address": "ana@acme.example", "person_id": "ana", "bot": "ops", "declared": False}],
    )
    box = "Ana@acme.example"
    with api.app.state.store.transaction() as c:
        H.turn_start(c, H.TICO_ACTOR, "ops", task_id=t["id"])
        assert R.google_report(c, "mail", [box]) == [t["id"]]
        R.google_report(c, "calendar", [box])
        # Mail works again (a clean report, a synced mailbox) while the calendar has not said so: still open.
        R.google_report(c, "mail", [])
        R.google_good(c, "mail", [box])
        assert R.pending(c, t["id"])
        # The calendar failing for another reason is no news about its sign-in.
        R.google_report(c, "calendar", [], [box])
        assert R.pending(c, t["id"])
        R.google_good(c, "calendar", [box])
        assert not R.pending(c, t["id"])
    assert cards(api, other) == []
    assert len(wakes(api, t)) == 1
    # a service that never refused does not hold the card and one that did must report
    drain(api)
    first, second = task(api, "Reply to Acme"), task(api, "Book the Acme call")
    monkeypatch.setattr(
        routines,
        "message_bot_mailboxes",
        lambda c, roster=None: [{"address": "ana@acme.example", "person_id": "ana", "bot": "ops", "declared": False}],
    )
    with api.app.state.store.transaction() as c:
        H.turn_start(c, H.TICO_ACTOR, "ops", task_id=first["id"])
        R.google_report(c, "mail", ["ana@acme.example"])
        # No calendar report at all: mail working again is enough.
        assert R.google_good(c, "mail", ["ana@acme.example"]) == [first["id"]]
        H.turn_start(c, H.TICO_ACTOR, "ops", task_id=second["id"])
        R.google_report(c, "mail", ["ana@acme.example"])
        R.google_report(c, "calendar", ["ana@acme.example"])
        # A clean mail report while the calendar stays silent: the calendar refused, so it must say so first.
        assert R.google_report(c, "mail", []) == []
        assert R.pending(c, second["id"])


def test_a_credential_card_holds_the_task_and_every_fix_wakes_it_once_and_a_handed_off_card_goes_nowhere(api):
    machine = ops_machine(api)
    # a bot on a task opens a credential card in its thread and saving it wakes the task once
    t = task(api)
    attempt = claim(api, machine)
    opened = api.post(
        "/api/v2/credential-requests",
        json={"env": "ACME_CRM_TOKEN", "label": "the Acme CRM token"},
        headers=headers(attempt["token"]),
    )
    assert opened.status_code == 200, opened.text
    [card] = cards(api, t)
    assert card["key"] == "secret:ops:ACME_CRM_TOKEN" and card["person"] == "human:ana"
    assert shown(api, t)["task"]["status"] == "open"
    post(api, f"credential-requests/{opened.json()['id']}/save", {"value": "crm-token-0123456789"})
    assert [c["status"] for c in cards(api, t)] == ["fixed"]
    assert wakes(api, t) == [f"Reconnected: {t['title']}\nthe Acme CRM token is saved. Continue."]
    with api.app.state.store.read() as c:
        # The wake is the bot's one notice: no second "Saved ..." message from the person.
        assert not c.execute(
            "SELECT 1 FROM messages WHERE json_extract(refs,'$.credential_saved') IS NOT NULL"
        ).fetchone()
    # asking again on one task reuses its card and another task keeps its own
    drain(api)
    first = task(api, "Reply to Acme")
    a1 = claim(api, machine)
    one = ask_secret(api, a1)
    assert ask_secret(api, a1)["id"] == one["id"]  # the same task asks again: the same card
    assert len(cards(api, first)) == 1 and request_status(api, one["id"]) == "pending"
    post(api, f"attempts/{a1['id']}/started", {"thread_id": "x"}, machine["token"])
    post(api, f"attempts/{a1['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])
    second = task(api, "Book the Acme call")
    two = ask_secret(api, claim(api, machine))
    # A second task's card does not cancel the first one's, which its task still waits on.
    assert two["id"] != one["id"] and request_status(api, one["id"]) == request_status(api, two["id"]) == "pending"
    post(api, f"credential-requests/{two['id']}/save", {"value": "crm-token-0123456789"})
    assert [c["status"] for c in cards(api, first) + cards(api, second)] == ["fixed", "fixed"]
    assert request_status(api, one["id"]) == "saved"  # saved once, for every task that asked
    assert len(wakes(api, first)) == len(wakes(api, second)) == 1
    # canceling the card ends the wait with one wake that says so
    drain(api)
    t = task(api)
    opened = ask_secret(api, claim(api, machine))
    post(api, f"credential-requests/{opened['id']}/cancel", {})
    assert [c["status"] for c in cards(api, t)] == ["canceled"]
    assert shown(api, t)["task"]["status"] == "open"
    [woke] = wakes(api, t)
    assert "canceled the card for the Acme CRM token" in woke
    assert not [i for i in needs(api) if i["id"] == t["id"]]
    # a credential card whose task finishes or changes hands can no longer be saved
    drain(api)
    for end in ("close", "reassign"):
        t = task(api, f"Reply to Acme ({end})")
        attempt = claim(api, machine)
        asked = ask_secret(api, attempt)
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": end}, machine["token"])
        post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])
        with api.app.state.store.transaction() as c:
            if end == "close":
                H.task_close(c, "human:ana", t["id"], "Not needed")
            else:
                H.task_update(c, "human:ana", t["id"], owner="bot:cpo")
        assert [c["status"] for c in cards(api, t)] == ["retired"] and request_status(api, asked["id"]) == "canceled"
        saved = api.post(
            f"/api/v2/credential-requests/{asked['id']}/save",
            json={"value": "crm-token-0123456789"},
            headers=headers("ana-test"),
        )
        assert saved.status_code >= 400 and request_status(api, asked["id"]) == "canceled"
    # two cards on one task wake it once when the last is fixed
    drain(api)
    t = task(api)
    open_card(api, t, key="google:ana@acme.example")
    with api.app.state.store.transaction() as c:
        R.open(
            c,
            t["id"],
            "ops",
            "secret:ops:ACME_CRM_TOKEN",
            "secret",
            "the Acme CRM token",
            "human:ana",
            {"kind": "secret"},
        )
        assert R.google_connected(c, "ana@acme.example") == []
        assert H.task(c, t["id"])["status"] == "open" and R.pending(c, t["id"])
    assert wakes(api, t) == []
    with api.app.state.store.transaction() as c:
        assert R.secret_stored(c, "ops", "ACME_CRM_TOKEN") == [t["id"]]
    [woke] = wakes(api, t)
    assert "Google (ana@acme.example) is reconnected." in woke and "the Acme CRM token is saved." in woke


def test_anyone_who_manages_the_agent_saves_a_task_key_card_and_it_leaves_every_needs_you(api):
    # Ana is asked (the company owner: ops has no operator); Cara, a member, manages ops on the org chart.
    machine = ops_machine(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:cara' WHERE bot='ops'")
    t = task(api)
    asked = ask_secret(api, claim(api, machine))
    [card] = cards(api, t)
    assert card["person"] == "human:ana"

    def keys(token):
        return [i["id"] for i in needs(api, token) if i["kind"] == "key"]

    assert keys("ana-test") == keys("cara-test") == ["key:" + asked["id"]]
    assert get(api, f"credential-requests/{asked['id']}", "cara-test")["can_save"]
    post(api, f"credential-requests/{asked['id']}/cancel", {}, "cara-test", expected=403)  # the task hears who asked
    with api.app.state.store.read() as c:
        before = c.execute("SELECT COALESCE(MAX(seq),0) FROM changes").fetchone()[0]
    post(api, f"credential-requests/{asked['id']}/save", {"value": "crm-token-0123456789"}, "cara-test")
    assert [c["status"] for c in cards(api, t)] == ["fixed"] and len(wakes(api, t)) == 1
    assert keys("ana-test") == keys("cara-test") == []
    with api.app.state.store.read() as c:
        moved = c.execute("SELECT subject_id FROM changes WHERE seq>? AND topic='needs' AND kind='key'", (before,))
        assert {"human:ana", "human:cara"} <= {r[0] for r in moved}
    # A card in a private chat stays with the person who asked: another manager neither sees nor saves it.
    drain(api)
    post(api, "chat/ops", {"text": "Connect our analytics"})
    chat = ask_secret(api, claim(api, machine), env="ACME_ANALYTICS_KEY", label="the analytics key")
    assert keys("ana-test") == ["key:" + chat["id"]] and keys("cara-test") == []
    get(api, f"credential-requests/{chat['id']}", "cara-test", expected=404)
    post(api, f"credential-requests/{chat['id']}/save", {"value": "an-0123456789"}, "cara-test", expected=404)
    # A credential admin saves a task card only while they, or the person asked, manage the agent.
    drain(api)
    task(api, "Reply to Acme")
    other = ask_secret(api, claim(api, machine))
    api.app.state.store.settings.credential_admins = ("ana@acme.example", "cara@acme.example")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ana' WHERE bot='ops'")
        c.execute("UPDATE credential_requests SET requester='human:cara' WHERE id=?", (other["id"],))
    post(api, f"credential-requests/{other['id']}/save", {"value": "crm-token-0123456789"}, "cara-test", expected=403)


def test_a_private_task_cards_only_a_fixer_who_can_read_it_and_a_former_reader_loses_the_card(api, monkeypatch):
    machine = codex_bot(api)
    # a task made private retires a card nobody else can fix and stops waiting on it
    t = post(api, "tasks", {"owner": "ops", "title": "Price the Acme deal", "body": "x"}, "ben-test")
    open_card(api, t, "google:cara@acme.example", "human:cara")  # only Cara connects her mailbox
    assert [(c["person"], c["status"]) for c in cards(api, t)] == [("human:cara", "open")]
    make_private(api, t)  # Cara cannot read it now
    assert [c["status"] for c in cards(api, t)] == ["retired"]
    assert shown(api, t, "ben-test")["task"]["status"] == "open"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    # a former reader cannot load or save the credential card by id
    drain(api)
    t = post(api, "tasks", {"owner": "ops", "title": "Price the Acme deal", "body": "x"}, "ben-test")
    asked = ask_secret(api, claim(api, machine))
    get(api, f"credential-requests/{asked['id']}", "cara-test")
    make_private(api, t)
    assert request_status(api, asked["id"]) == "canceled"
    get(api, f"credential-requests/{asked['id']}", "cara-test", expected=404)
    post(api, f"credential-requests/{asked['id']}/save", {"value": "crm-token-0123456789"}, "cara-test", expected=404)
    # a task made private moves a login card to a fixer who can read it (Guard S4: Ana is a direct reader on her task)
    drain(api)
    t = post(api, "tasks", {"owner": "ops", "title": "Price the Acme deal", "body": "x"}, "ana-test")
    refused(api, machine, claim(api, machine))
    [first] = cards(api, t)
    assert first["person"] == "human:cara"
    with api.app.state.store.transaction() as c:
        H.task_update(c, "human:ana", t["id"], private=True)
    assert sorted((c["person"], c["status"]) for c in cards(api, t)) == [
        ("human:ana", "open"),
        ("human:cara", "retired"),
    ]
    assert shown(api, t, "ana-test")["task"]["status"] == "open"
    heartbeat(api, machine, True)  # the fix still reaches the task
    assert len(wakes(api, t)) == 1
    # a private task cards a fixer who can read it and never one who cannot
    drain(api)
    t = post(api, "tasks", {"owner": "ops", "title": "Price the Acme deal", "body": "x", "private": True}, "ana-test")
    attempt = claim(api, machine)
    # Its turn asks for a credential as any turn does: the card goes to someone who reads the task.
    asked = api.post(
        "/api/v2/credential-requests",
        json={"env": "ACME_CRM_TOKEN", "label": "the Acme CRM token"},
        headers=headers(attempt["token"]),
    )
    assert asked.status_code == 200, asked.text
    refused(api, machine, attempt)
    assert {card["person"] for card in cards(api, t)} == {"human:ana"}  # the company owner is a direct reader
    assert shown(api, t, "ana-test")["task"]["status"] == "open"
    # Guard S4: on Ben's private task where Ana is not a reader, neither Cara nor Ana gets a card.
    ben_priv = post(
        api, "tasks", {"owner": "ops", "title": "Ben private deal", "body": "x", "private": True}, "ben-test"
    )
    with api.app.state.store.read() as c:
        assert R.person_for(c, api.app.state.store.settings, "ops", H.task(c, ben_priv["id"])) is None
    monkeypatch.setattr(api.app.state.store.settings, "owner_email", "cara@acme.example")
    with api.app.state.store.transaction() as c:
        row = H.task(c, t["id"])
        assert R.person_for(c, api.app.state.store.settings, "ops", row) is None  # nobody who fixes it reads it
        assert R.person_for(c, api.app.state.store.settings, "ops") == "human:cara"


def test_agent_ops_asking_for_a_credential_cards_the_task_and_waits_on_each_bots_card(api):
    # agent-ops asking on its own task cards that task which waits and wakes once
    t, attempt = agent_ops_turn(api)
    opened = agent_ops_ask(api, attempt, "ops")
    [card] = cards(api, t)
    assert card["key"] == "secret:ops:ACME_CRM_TOKEN" and card["bot"] == "ops" and card["status"] == "open"
    assert shown(api, t)["task"]["status"] == "open"
    with api.app.state.store.read() as c:
        assert H.message(c, opened["message_id"])["conversation_id"] == H.task(c, t["id"])["conversation_id"]
    post(api, f"credential-requests/{opened['id']}/save", {"value": "crm-token-0123456789"})
    assert agent_ops_wakes(api, t) == [f"Reconnected: {t['title']}\nops's Acme CRM token is saved. Continue."]
    assert shown(api, t)["task"]["status"] == "open"
    # agent-ops asking one variable for two bots on one task waits on both cards
    drain(api)
    t, attempt = agent_ops_turn(api, "Connect the Acme CRM for ops and cpo")
    first, second = agent_ops_ask(api, attempt, "ops"), agent_ops_ask(api, attempt, "cpo")
    assert sorted(c["key"] for c in cards(api, t)) == ["secret:cpo:ACME_CRM_TOKEN", "secret:ops:ACME_CRM_TOKEN"]
    post(api, f"credential-requests/{second['id']}/save", {"value": "crm-token-0123456789"})
    assert sorted(c["status"] for c in cards(api, t)) == ["fixed", "open"]  # cpo's saved, ops's still asked
    assert shown(api, t)["task"]["status"] == "open" and agent_ops_wakes(api, t) == []
    post(api, f"credential-requests/{first['id']}/save", {"value": "crm-token-9876543210"})
    [woke] = agent_ops_wakes(api, t)
    assert "ops's Acme CRM token is saved." in woke and "cpo's Acme CRM token is saved." in woke


VERIFY_LINK = (
    "https://accounts.google.com/signin/continue?sarp=1&scc=1&plt=AKgnsbvSyntheticPlt0123456789abcdefghijKLMNOP"
)
VERIFY_TEXT = (
    "Authentication required: verify the Google account Antigravity signs in with, then retry this turn "
    "(VALIDATION_REQUIRED)"
)


def verify_refused(api, machine, attempt, link=VERIFY_LINK, runtime="codex", fallback=None):
    """A turn the model API refused until a person verifies its Google account (runner-rs hosts/antigravity.rs
    `verification`): a sign-in refusal whose error row carries the link, whole. `fallback`: the bot's fallback harness
    ran the turn, and its runtime refused it."""
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "verify"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            "events": [
                {"seq": 1, "kind": "error", "payload": {"error": VERIFY_TEXT, "limit": False, "verify_url": link}}
            ]
        },
        machine["token"],
    )
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 1,
            "auth_rejected": {"runtime": runtime, "reason": VERIFY_TEXT},
            **({"fallback": fallback} if fallback else {}),
        },
        machine["token"],
    )


def card_text(api, t):
    with api.app.state.store.read() as c:
        return [
            r["body"]
            for r in c.execute(
                "SELECT m.body FROM messages m JOIN conversations cv ON cv.id=m.conversation_id "
                f"WHERE {H.MESSAGE_TASK_SQL}=? AND json_extract(m.refs,'$.reconnect') IS NOT NULL",
                (t["id"],),
            )
        ]


def test_an_account_to_verify_asks_a_person_with_its_link_and_its_turn_waits_for_them(api):
    machine = codex_bot(api)
    t = task(api)
    verify_refused(api, machine, claim(api, machine))
    # One card for the person, its own kind, with the link they open: no sign-in card beside it.
    [card] = cards(api, t)
    assert card["key"] == f"verify:{machine['runner_id']}:codex:_default"
    assert (card["service"], card["status"], card["person"]) == ("verify", "open", "human:ana")
    assert card["fix"]["url"] == VERIFY_LINK
    [text] = card_text(api, t)
    assert VERIFY_LINK in text and "reply here" in text
    with api.app.state.store.read() as c:
        assert R.hold(c, t["id"])["why"] == "Codex on Test Mac to be verified"
    # The computer still reports that login signed in: unlike a refused sign-in, its heartbeat does not end the card.
    heartbeat(api, machine, True)
    assert [c["status"] for c in cards(api, t)] == ["open"]
    # The turn is not retried until a person writes on the task.
    assert next_turn(api, machine) is None
    post(api, f"tasks/{t['id']}/comments", {"text": "Verified it, go ahead", "to": "bot:ops"}, token="ana-test")
    again = next_turn(api, machine)
    assert again is not None
    # Still refused: the card stays the one card, and the turn waits for the person again.
    verify_refused(api, machine, again)
    assert [c["status"] for c in cards(api, t)] == ["open"]
    heartbeat(api, machine, True)
    assert next_turn(api, machine) is None
    # A run handed out on another runtime (the bot was moved while it ran) says nothing of this login: the card stands.
    post(api, f"tasks/{t['id']}/comments", {"text": "Verified now", "to": "bot:ops"}, token="ana-test")
    elsewhere = next_turn(api, machine)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET handed_runtime='claude' WHERE id=?", (elsewhere["id"],))
    post(api, f"attempts/{elsewhere['id']}/started", {"thread_id": "verify"}, machine["token"])
    post(api, f"attempts/{elsewhere['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])
    assert [c["status"] for c in cards(api, t)] == ["open"]
    # A turn on that login that works ends it, with one wake.
    post(api, f"tasks/{t['id']}/comments", {"text": "Verified now", "to": "bot:ops"}, token="ana-test")
    done = next_turn(api, machine)
    post(api, f"attempts/{done['id']}/started", {"thread_id": "verify"}, machine["token"])
    post(api, f"attempts/{done['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])
    assert [c["status"] for c in cards(api, t)] == ["fixed"]
    # Tico cannot tell which Google account the turn signed in with, so the wake says only that a turn worked.
    assert wakes(api, t) == [f"Reconnected: {t['title']}\nA turn on Codex on Test Mac worked again. Continue."]
    # A link that is not Google's own is never passed on: the card says where to verify instead.
    drain(api)
    heartbeat(api, machine, True)
    t = task(api)
    verify_refused(api, machine, claim(api, machine), link="https://accounts.google.com.evil.example/verify")
    [card] = cards(api, t)
    assert card["fix"]["url"] == "" and "evil" not in card_text(api, t)[0]
    # A later refusal that carries the link: the person is given it, on the one standing card.
    post(api, f"tasks/{t['id']}/comments", {"text": "Where do I verify it?", "to": "bot:ops"}, token="ana-test")
    heartbeat(api, machine, True)
    verify_refused(api, machine, next_turn(api, machine))
    [card] = [c for c in cards(api, t) if c["status"] == "open"]
    assert card["fix"]["url"] == VERIFY_LINK and VERIFY_LINK in card_text(api, t)[-1]
    with api.app.state.store.read() as c:
        assert R.verify_waits(c, t["id"])


def test_only_a_plain_google_host_is_a_verification_link():
    assert R.google_link(VERIFY_LINK)
    for link in (
        "https://acme.example\\.google.com/verify",
        "https://acme.example%2F.google.com/verify",
        "https://accounts.google.com.acme.example/verify",
        "https://ana@accounts.google.com/verify",
        "https://accounts.google.com:8443/verify",
        "http://accounts.google.com/verify",
        "https://accounts.google.com/a b",
        "https://[google.com/verify",
    ):
        assert not R.google_link(link), link


def test_a_reply_about_another_task_in_the_same_chat_leaves_the_verify_wait(api):
    machine = codex_bot(api)
    t = task(api)
    verify_refused(api, machine, claim(api, machine))
    with api.app.state.store.transaction() as c:
        conv = H.task(c, t["id"])["conversation_id"]
        # A person's message in that conversation that is about another task (assistant tasks share a person's chat).
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at) VALUES(?,?,?,?,?,?)",
            ("m-other", conv, "human:ana", "About the other quote", json.dumps({"task": "t-other"}), H.now()),
        )
        assert R.verify_waits(c, t["id"])
    post(api, f"tasks/{t['id']}/comments", {"text": "Verified it", "to": "bot:ops"}, token="ana-test")
    with api.app.state.store.read() as c:
        assert not R.verify_waits(c, t["id"])


def test_a_fallback_refused_for_verification_ends_its_card_when_that_fallback_works(api):
    machine = codex_bot(api)
    t = task(api)
    verify_refused(api, machine, claim(api, machine), runtime="antigravity", fallback="antigravity")
    [card] = cards(api, t)
    assert card["key"] == f"verify:{machine['runner_id']}:antigravity:_default"
    assert next_turn(api, machine) is None
    post(api, f"tasks/{t['id']}/comments", {"text": "Verified it", "to": "bot:ops"}, token="ana-test")
    done = next_turn(api, machine)
    post(api, f"attempts/{done['id']}/started", {"thread_id": "verify"}, machine["token"])
    post(
        api,
        f"attempts/{done['id']}/complete",
        {
            "outcome": "completed",
            "last_seq": 0,
            "fallback": "antigravity",
            "usage": {
                "runtime": "codex",
                "segments": [{"runtime": "codex"}, {"runtime": "antigravity", "harness": "antigravity"}],
            },
        },
        machine["token"],
    )
    assert [c["status"] for c in cards(api, t)] == ["fixed"]


def test_a_company_subscription_to_verify_asks_its_owner_and_ends_when_a_turn_on_it_works(api):
    from backend.tests.helpers.credentials import setup
    from backend.tests.helpers.model_subscriptions import OTHER, add, company, machine as plan_machine, on, pick

    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api)["id"]
    m = plan_machine(api, signed_in=True)  # its own login could take the work: only the wait holds it
    pick(api, "ops", "claude", sid)
    t = task(api)
    turn = claim(api, m)
    assert turn["attempt_credential"]["id"] == sid
    verify_refused(api, m, turn, runtime="claude")
    [card] = cards(api, t)
    assert card["key"] == f"verify:subscription:{sid}"
    assert (card["service"], card["person"], card["fix"]["url"]) == ("verify", "human:ana", VERIFY_LINK)
    # Its refusal set the subscription to be reconnected: the card says a new sign-in is part of the fix.
    assert VERIFY_LINK in card_text(api, t)[0] and "sign the subscription in again" in card_text(api, t)[0]
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM holds WHERE kind='failing' AND holdable_id='ops'")
        # Still counted as working (another computer refreshed it while the turn ran): only the wait holds the turn.
        c.execute("UPDATE model_subscriptions SET status='working' WHERE id=?", (sid,))
    assert claim(api, m) is None
    # The person verifies, reconnects it and says so: a turn on that subscription that works ends the card.
    post(api, f"model-subscriptions/{sid}", {"secret": OTHER})
    post(api, f"tasks/{t['id']}/comments", {"text": "Verified it", "to": "bot:ops"}, token="ana-test")
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM holds WHERE kind='failing' AND holdable_id='ops'")
    again = claim(api, m)
    assert again["attempt_credential"]["id"] == sid
    post(api, f"attempts/{again['id']}/started", {"thread_id": "verify"}, m["token"])
    post(api, f"attempts/{again['id']}/complete", {"outcome": "completed", "last_seq": 0}, m["token"])
    assert [c["status"] for c in cards(api, t)] == ["fixed"]


def test_a_check_refused_for_verification_ends_its_card_when_a_check_on_that_login_works(api):
    from backend.tests.helpers.check_models import NEON, finish, parent_turn
    from backend.tests.helpers.check_models import heartbeat as check_heartbeat

    machine, parent, turn = parent_turn(api)
    sub = post(
        api,
        "tasks",
        {
            "owner": "ops",
            "title": "Review PR 700 with another model",
            "body": "https://github.com/ticoteam/tico/pull/700",
            "check_model": "antigravity",
            "check_role": "review",
            "parent": parent["id"],
        },
        turn["token"],
    )
    finish(api, machine, turn)
    check = claim(api, machine)
    assert check["task"]["id"] == sub["id"]
    verify_refused(api, machine, check, runtime="antigravity")
    [card] = cards(api, sub)
    assert card["key"] == f"verify:{machine['runner_id']}:antigravity:_default"
    post(api, f"tasks/{sub['id']}/comments", {"text": "Verified it", "to": "bot:ops"}, token="ana-test")
    check_heartbeat(api, machine)  # the refusal marked that login refused until the computer reports it again
    again = next_turn(api, machine)
    assert again["task"]["id"] == sub["id"]
    finish(api, machine, again, NEON)
    assert [c["status"] for c in cards(api, sub)] == ["fixed"]
