"""Where a company runs Finance Off (its store bound Finance's runtime hooks off), Core still answers for what Finance
registered (backend/webhook_hooks.py, backend/rules.py `register_event_action`), and Finance's custody
(backend/custody_hooks.py) still keeps its records:
- a call to a Finance trigger is acked and recorded as "Finance is off" (outcome `module_off`, which the trigger's
  received counts leave out), and neither its body nor its id is kept; a replay of a call kept before does nothing;
- HQ's envelope on the `_finance` relay is acked, recorded and not handed to the books;
- a Finance rule action, on a webhook or on a message, fails with "Finance is off" and does nothing;
- a key a Finance source reads is still refused deletion.
A process that registered no Finance never acks a Finance call in silence: not a direct call, not HQ's envelope (the
relay keeps it and tries again, never skipping it as poison), and not a rule's Finance action (nothing is marked seen)."""

import json
import time

import pytest

from backend import hook_relay, hubdb as H, rules, triggers, webhook_hooks
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance.core import feeds as F
from backend.store_hooks import StoreHooks
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.finance_fixtures import AT, MERCURY, OWNER
from backend.tests.helpers.hook_relay import hq, service  # noqa: F401
from backend.tests.helpers.tool_visibility import bank, finance_source
from backend.tests.helpers.triggers import hook, rule_row

SECRET = "whsec_acme_0123456789abcdef"
FIN = "hr_00000000000000f1"  # HQ's system relay for `_finance`, as HQ lists it
OFF = "Finance is off"


@pytest.fixture
def finance_off(api, monkeypatch):
    """Finance's webhooks and rule actions bound off for the app's store alone (fresh registries: nothing leaks)."""
    monkeypatch.setattr(webhook_hooks, "_stores", StoreHooks())
    monkeypatch.setattr(rules, "_ACTION_STORES", StoreHooks())

    def off():
        store = api.app.state.store
        webhook_hooks.bind(store, "finance", None)
        for action in FA.WATCH_ACTIONS:
            rules.register_event_action(action, None, label="Finance", store=store)

    return off


def _mercury_trigger(api):
    FA.banking_stop()
    with api.app.state.store.transaction() as c:
        FA.setup(c, OWNER, AT)
    made = post(api, "triggers", {"name": "Mercury"})["trigger"]
    post(api, "triggers/mercury/signing", {"preset": "mercury", "secret": SECRET})
    return made["url"]


def _count(api, sql, *args):
    with api.app.state.store.read() as c:
        return c.execute(sql, args).fetchone()[0]


def test_a_call_to_a_finance_trigger_where_finance_is_off_is_acked_and_nothing_of_it_is_kept(
    api, finance_off, monkeypatch
):
    url = _mercury_trigger(api)
    finance_off()
    monkeypatch.setattr(FA, "receive", lambda *a, **k: pytest.fail("Finance read a call while it is off"))
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    signed = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    unsigned = hook(api, url, b'{"id": "evt-forged"}', {"Mercury-Signature": "t=1,v1=00"})
    assert (signed.status_code, unsigned.status_code) == (202, 202), (signed.text, unsigned.text)
    with api.app.state.store.read() as c:
        logged = c.execute(
            "SELECT outcome, reason, rule_results FROM trigger_deliveries WHERE trigger_id='mercury' ORDER BY delivery"
        ).fetchall()
    assert [(r["outcome"], r["reason"]) for r in logged] == [("module_off", OFF), ("module_off", OFF)]
    assert [json.loads(r["rule_results"])[0]["detail"] for r in logged] == [OFF, OFF]
    # Unchecked calls are not "received": the trigger's counts leave them out.
    shown = get(api, "triggers/mercury")["trigger"]
    assert (shown["received_24h"], shown["last_received"]) == (0, None)
    # Neither body, headers nor the id in the dedupe ledger stays, and Finance kept nothing.
    assert _count(api, "SELECT count(*) FROM trigger_bodies WHERE trigger_id='mercury'") == 0
    assert _count(api, "SELECT count(*) FROM trigger_seen WHERE trigger_id='mercury'") == 0
    assert _count(api, "SELECT count(*) FROM fin_inbox") == 0


def test_a_relayed_books_call_where_finance_is_off_is_acked_and_recorded_not_handed_to_the_books(
    api, hq, finance_off, monkeypatch
):
    finance_off()
    monkeypatch.setattr(FA, "books_relayed", lambda *a, **k: pytest.fail("the books read a call while Finance is off"))
    hq.relays[FIN] = {"id": FIN, "trigger_id": "_finance", "key": "hq", "system": True}
    hq.deliver(FIN, "d-fin-1", body=b'{"type": "tico.finance.webhook", "provider": "quickbooks"}')
    service(api).tick()
    assert hq.acks == [1]
    with api.app.state.store.read() as c:
        noted = [
            json.loads(r[0])
            for r in c.execute("SELECT detail FROM events WHERE action='trigger.module_off' AND target='_finance'")
        ]
    assert noted == [{"module": "finance", "delivery": "d-fin-1", "detail": OFF}]


def test_a_finance_rule_action_where_finance_is_off_fails_visibly_and_does_nothing(api, finance_off, monkeypatch):
    finance_off()
    monkeypatch.setattr(FA, "watch", lambda *a, **k: pytest.fail("Finance acted while it is off"))
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    rule_row(api, {"action": "finance_freeze_cards", "budget_id": "b1"}, event="webhook.received")
    assert hook(api, made["url"]).status_code == 202
    with api.app.state.store.read() as c:
        results = json.loads(
            c.execute("SELECT rule_results FROM trigger_deliveries WHERE trigger_id=?", (made["id"],)).fetchone()[0]
        )
    assert [(r["outcome"], r["ok"], r["detail"]) for r in results] == [("finance_freeze_cards", False, OFF)]


def test_finance_custody_still_refuses_deleting_a_key_its_source_reads_where_finance_is_off(api, finance_off):
    tid, _rw, ro = bank(api, None)
    finance_source(api, ro, "Acme checking")
    finance_off()
    gone = api.delete(f"/api/v2/api-tools/{tid}/keys/{ro}", headers=headers())
    assert gone.status_code == 409 and gone.json()["error"]["code"] == "key_in_use", gone.text


def test_a_process_with_no_finance_registered_never_acks_a_finance_call_in_silence(api, monkeypatch):
    _mercury_trigger(api)
    monkeypatch.setattr(webhook_hooks, "_handlers", {})
    with api.app.state.store.transaction() as c, pytest.raises(LookupError, match="register_modules"):
        triggers.receive(c, "mercury", b"{}", {}, secret=None, via="gateway", vault=None)


def test_a_replay_of_a_kept_finance_call_where_finance_is_off_does_nothing(api, finance_off, monkeypatch):
    url = _mercury_trigger(api)
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    took = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    assert took.status_code == 202, took.text
    kept = took.json()["delivery"]
    finance_off()
    monkeypatch.setattr(FA, "receive", lambda *a, **k: pytest.fail("Finance read a call while it is off"))
    again = post(api, f"triggers/mercury/deliveries/{kept}/replay", {})["replay"]
    with api.app.state.store.read() as c:
        logged = c.execute(
            "SELECT outcome, rule_results FROM trigger_deliveries WHERE trigger_id='mercury' AND delivery=?",
            (again["delivery"],),
        ).fetchone()
    assert logged["outcome"] == "replayed"
    assert [(r["ok"], r["detail"]) for r in json.loads(logged["rule_results"])] == [(False, OFF)]


def test_a_finance_rule_action_on_a_message_where_finance_is_off_fails_visibly_and_does_nothing(
    api, finance_off, monkeypatch
):
    finance_off()
    monkeypatch.setattr(FA, "watch", lambda *a, **k: pytest.fail("Finance acted while it is off"))
    with api.app.state.store.transaction() as c:
        row = H.task_create(c, "human:ana", "Plan the launch", "Plan it", "bot:cpo", lint=False, deduplicate=False)
        decision = rules.Decision(rules.ACTION, "rule_x", None, {"action": "finance_freeze_cards"}, "human:ana")
        rules.carry_out(c, decision, H.TICO_ACTOR, "bot:cpo", "notice", {"task": row["id"]}, "Step news", None)
        acted = [
            json.loads(r[0])
            for r in c.execute("SELECT detail FROM events WHERE action='rule.action' AND target=?", (row["id"],))
        ]
    assert [(a["action"], a["ok"], a["detail"]) for a in acted] == [("finance_freeze_cards", False, OFF)]


def _no_finance_rule_actions(monkeypatch):
    """The process registered no module's rule actions (register_modules never ran for Finance)."""
    monkeypatch.setattr(rules, "_ACTION_STORES", StoreHooks())
    monkeypatch.setattr(rules, "_MODULE_ACTIONS", {})
    monkeypatch.setattr(
        rules, "EVENT_RUNNERS", {k: v for k, v in rules.EVENT_RUNNERS.items() if k not in FA.WATCH_ACTIONS}
    )


def test_a_process_with_no_finance_registered_never_records_a_finance_rule_as_done_or_seen(api, monkeypatch):
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    rule_row(api, {"action": "finance_freeze_cards", "budget_id": "b1"}, event="webhook.received")
    _no_finance_rule_actions(monkeypatch)
    with api.app.state.store.transaction() as c, pytest.raises(LookupError, match="register_modules"):
        triggers.receive(c, made["id"], b'{"order": 42}', {}, secret=None, via="gateway", vault=None)
    assert _count(api, "SELECT count(*) FROM rule_events_seen") == 0
    assert _count(api, "SELECT count(*) FROM trigger_deliveries WHERE trigger_id=?", made["id"]) == 0


def test_a_rule_with_an_action_nobody_registered_still_says_so_where_modules_are_registered(api):
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    rule_row(api, {"action": "no_such_action"}, event="webhook.received")
    assert hook(api, made["url"]).status_code == 202
    with api.app.state.store.read() as c:
        results = json.loads(
            c.execute("SELECT rule_results FROM trigger_deliveries WHERE trigger_id=?", (made["id"],)).fetchone()[0]
        )
    assert [(r["ok"], r["detail"]) for r in results] == [(False, "this rule needs a task")]


def test_a_relayed_books_call_in_a_process_with_no_finance_registered_is_kept_and_never_skipped(api, hq, monkeypatch):
    monkeypatch.setattr(webhook_hooks, "_handlers", {})
    hq.relays[FIN] = {"id": FIN, "trigger_id": "_finance", "key": "hq", "system": True}
    hq.deliver(FIN, "d-fin-1", body=b'{"type": "tico.finance.webhook", "provider": "quickbooks"}')
    svc = service(api)
    for _ in range(hook_relay.POISON + 1):
        svc.next_try = 0
        svc.tick()
    assert hq.acks == []
    relay = get(api, "relay")["relay"]
    assert (relay["cursor"], relay["last_error"]) == (0, "not_registered")
    assert _count(api, "SELECT count(*) FROM events WHERE action='trigger.relay_skipped'") == 0


def test_a_resent_call_where_finance_is_off_keeps_the_accepted_call_of_that_id(api, finance_off, monkeypatch):
    url = _mercury_trigger(api)
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    took = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    assert took.status_code == 202, took.text
    kept = took.json()["delivery"]
    with api.app.state.store.transaction() as c:  # a sender's own id that is the off key of `kept`
        c.execute(
            "INSERT INTO trigger_deliveries(trigger_id,delivery,received_at,outcome) VALUES('mercury',?,?,'accepted')",
            (kept + triggers.OFF_SUFFIX, H.now()),
        )
    before = get(api, "triggers/mercury")["trigger"]
    finance_off()
    monkeypatch.setattr(FA, "receive", lambda *a, **k: pytest.fail("Finance read a call while it is off"))
    again = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    assert again.status_code == 202, again.text
    with api.app.state.store.read() as c:
        logged = {
            r["delivery"]: r["outcome"]
            for r in c.execute("SELECT delivery, outcome FROM trigger_deliveries WHERE trigger_id='mercury'")
        }
    assert (logged[kept], logged[kept + triggers.OFF_SUFFIX]) == ("accepted", "accepted")
    assert sorted(logged.values()) == ["accepted", "accepted", "module_off"]
    shown = get(api, "triggers/mercury")["trigger"]
    assert (shown["received_24h"], shown["last_received"]) == (2, before["last_received"])


@pytest.mark.parametrize("seen_before", [False, True])
def test_a_finance_rule_that_would_not_run_never_holds_a_call_in_a_process_with_no_finance(
    api, monkeypatch, seen_before
):
    """Only a rule that would act needs its runner: one scoped to another webhook, or an event already judged, passes."""
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    other = post(api, "triggers", {"name": "Refunds"})["trigger"]
    when = None if seen_before else {"trigger": other["id"]}
    rule_row(api, {"action": "finance_freeze_cards", "budget_id": "b1"}, event="webhook.received", when=when)
    _no_finance_rule_actions(monkeypatch)
    ctx = {"trigger": made["id"], "delivery": "d-1"}
    with api.app.state.store.transaction() as c:
        if seen_before:
            c.execute(
                "INSERT INTO rule_events_seen(event,trigger,delivery,seen_at) VALUES(?,?,?,?)",
                ("webhook.received", made["id"], "d-1", H.now()),
            )
        assert rules.judge_event(c, "webhook.received", ctx) == []
