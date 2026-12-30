"""Suggest's privacy boundary, off-transaction HTTP, fresh conditions and Update receipts. No real network."""

from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import sqlite3
import threading

import httpx
import pytest

from backend import bot_settings as BS, agent_ops_act, credentials, gateway_connection, suggestions, updates
from backend import maintenance as M
from backend import usage_facts, usage_limits
from backend.maintenance_steps import suggest as step
from backend.store import H, Problem
from backend.tests.helpers.api import get, put  # noqa: F401
from backend.tests.helpers.maintenance_learn_step import complete, queue, start
from backend.tests.helpers.statement_scope import belongs, measuring


@pytest.fixture(autouse=True)
def _not_a_friday(monkeypatch):
    """Pin the update day, so every test reads the same day's queue whatever today is."""
    from backend import updates as _updates

    monkeypatch.setattr(_updates, "today", lambda at=None: "2026-09-29")


def item(n=1, **changes):
    return {
        "id": f"sg_{n:032x}",
        "fingerprint": f"sha256:{n:064x}",
        "owner_role": "botops",
        "title": "Set up a manager",
        "body": "Give open work a manager.",
        "condition": {"all": [{"field": "bots_total", "op": "gt", "value": 0}]},
        "cooldown_days": 7,
        **changes,
    }


def spend(c, amount, billing="api"):
    now = H.now()
    usage_facts.record_run(
        c,
        {"id": H.new_id(), "bot": "ops", "task_id": None, "started_at": now},
        {"est_cost_usd": amount, "billing": billing},
        now,
    )


def context(store, **changes):
    return {
        "store": store,
        "run_id": H.new_id(),
        "settings": {"key": "suggest", "enabled": 1},
        "now": H.now(),
        **changes,
    }


def run_step(store, **changes):
    with store.read() as c:
        c.execute("PRAGMA query_only=ON")
        try:
            return step.run(c, context(store, **changes))
        finally:
            c.execute("PRAGMA query_only=OFF")


@pytest.fixture
def install(api, monkeypatch):
    store = api.app.state.store
    monkeypatch.setattr(store.settings, "gateway_key", "install-test-key")
    monkeypatch.setattr(store.settings, "gateway_url", "https://gateway.acme.example")
    with store.transaction() as c:
        BS.update(c, "ops", {"template": "agent-ops"})
        suggestions.save_privacy(c, store.settings, "human:ana", {"share_stats_for_suggestions": True})
    return store


@pytest.fixture
def http(install, monkeypatch):
    calls, state = [], {"items": [item()], "status": 200, "reply": None}
    original = install.transaction
    # The threads in a write transaction on this store now. The rule is about the thread that calls HTTP or KMS: it
    # holds no write transaction. Another thread may write meanwhile: the app's inbound-mail loop runs its first tick,
    # a write, on a worker thread when the app starts, and on a slow runner that tick overlapped this test's KMS call.
    writing = []
    state["writing"] = lambda: threading.current_thread() in writing

    @contextmanager
    def transaction(*args, **kwargs):
        with original(*args, **kwargs) as c:
            writing.append(threading.current_thread())
            try:
                yield c
            finally:
                writing.remove(threading.current_thread())

    def handle(request):
        assert not state["writing"](), "HTTP must run outside every write transaction"
        assert request.headers["authorization"] == "Bearer install-test-key"
        assert request.headers["user-agent"].startswith("Tico-Client/")  # the edge refuses a library's default
        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        if state["status"] != 200:
            return httpx.Response(state["status"], text="secret remote error: do not persist")
        if request.url.path.endswith("/outcomes"):
            return httpx.Response(204)
        return httpx.Response(
            200, json=state["reply"] if state["reply"] is not None else {"suggestions": state["items"], "version": 1}
        )

    monkeypatch.setattr(install, "transaction", transaction)
    monkeypatch.setattr(suggestions, "TRANSPORT", httpx.MockTransport(handle))
    return calls, state


def receipt(store, ident=None):
    with store.read() as c:
        row = c.execute("SELECT * FROM suggestions WHERE id=?", (ident or item()["id"],)).fetchone()
        return dict(row) if row else None


def test_consent_off_makes_no_http_call(install, http):
    with install.transaction() as c:
        suggestions.save_privacy(c, install.settings, "human:ana", {"share_stats_for_suggestions": False})
    result = run_step(install)
    assert result["status"] == "skipped" and result["reason"] == "Privacy consent is off"
    assert http[0] == [] and receipt(install) is None


@pytest.mark.parametrize("control", list(suggestions.DEFAULTS))
def test_fetch_rechecks_both_switches_after_resolving_destination(install, http, monkeypatch, control):
    original = suggestions.target

    def target(store):
        destination = original(store)
        with store.transaction() as c:
            suggestions.save_privacy(c, store.settings, "human:ana", {control: False})
        return destination

    monkeypatch.setattr(suggestions, "target", target)
    assert run_step(install)["status"] == "skipped"
    assert http[0] == [] and receipt(install) is None
    with install.read() as c:
        assert c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (suggestions.LAST_FETCH,)).fetchone() is None


@pytest.mark.parametrize("control", list(suggestions.DEFAULTS))
def test_report_rechecks_both_switches_after_resolving_destination(install, http, monkeypatch, control):
    with install.transaction() as c:
        suggestions.store_new(c, [item()])
        c.execute("UPDATE suggestions SET status='dismissed',outcome='dismissed'")
    original = suggestions.target

    def target(store):
        destination = original(store)
        with store.transaction() as c:
            suggestions.save_privacy(c, store.settings, "human:ana", {control: False})
        return destination

    monkeypatch.setattr(suggestions, "target", target)
    assert suggestions.report(install) == 0 and http[0] == []
    assert receipt(install)["outcome_reported_at"] is None


def test_open_source_cannot_enable_or_call_even_with_a_stored_opt_in(install, http, monkeypatch):
    monkeypatch.setattr(install.settings, "hosted", "")
    monkeypatch.setattr(install.settings, "gateway_key", "")
    monkeypatch.delenv("TICO_GATEWAY_KEY", raising=False)
    with install.transaction() as c:
        assert suggestions.privacy(c, install.settings) == {**suggestions.DEFAULTS, "available": False}
        with pytest.raises(Problem, match="Needs Tico Agent Tools"):
            suggestions.save_privacy(c, install.settings, "human:ana", {"share_stats_for_suggestions": True})
    result = run_step(install)
    assert result["status"] == "skipped" and result["reason"] == "Needs Tico Agent Tools"
    assert http[0] == []


def test_privacy_api_enforces_owner_and_open_source_gate(api):
    value = get(api, "system/suggestions")
    assert value["share_stats_for_suggestions"] is False
    put(api, "system/suggestions", {"share_stats_for_suggestions": True}, expected=422)
    get(api, "system/suggestions", token="ben-test", expected=403)
    put(api, "system/suggestions", {"report_suggestion_outcomes": False}, token="ben-test", expected=403)
    assert put(api, "system/suggestions", {"report_suggestion_outcomes": False})["report_suggestion_outcomes"] is False
    assert agent_ops_act.classify("PUT", "system/suggestions", {"share_stats_for_suggestions": True}) is None
    assert agent_ops_act.classify("PUT", "system/suggestions", {"report_suggestion_outcomes": False}) == "do"


def test_demo_and_rehearsal_send_nothing(install, http, monkeypatch):
    # Both take the same `demo or rehearsal` branch (suggestions.py target): one case stands for both.
    monkeypatch.setattr(install.settings, "rehearsal", True)
    assert run_step(install)["status"] == "skipped" and http[0] == []


def test_install_owned_suggestions_are_hidden_from_sql(install, http, api):
    run_step(install)
    from backend.tests.helpers.sql import query

    query(api, "SELECT * FROM suggestions", expected=422)


def test_fetch_is_once_daily_and_snapshot_contains_only_dictionary_counts(install, http):
    result = run_step(install)
    assert (result["status"], result["found"], result["woke"], result["cost_usd"]) == ("ran", 1, 0, 0)
    assert run_step(install)["reason"] == "Already checked today"
    assert len(http[0]) == 1
    path, facts = http[0][0]
    assert path == "/v1/suggestions" and facts["snapshot_version"] == 1
    assert set(facts) == {
        "snapshot_version",
        "bots_total",
        "bots_botops",
        "bots_goal_manager",
        "bots_engineering_lead",
        "bots_finance_bot",
        "tasks_open",
        "automations_count",
    }
    assert set(facts) <= suggestions.FIELDS
    assert all(type(v) is int and v >= 0 for v in facts.values())
    assert facts["bots_botops"] == 1
    assert receipt(install)["owner_bot_id"] is None


def test_post_feedback_is_bound_to_receiving_bot_and_request(install, http, monkeypatch):
    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")  # a Tuesday: a daily, whatever today is
    http[1]["items"] = [item(), item(2)]
    run_step(install)
    with install.transaction() as c:
        row = queue(c)
        updates.send_request(c, row)
        updates.post(c, "ops", "- Finished the work", suggestions_seen=[item()["id"]], delivery_batch_id="other")
        assert c.execute("SELECT count(*) FROM suggestions WHERE outcome IS NOT NULL").fetchone()[0] == 0
        suggestions.feedback(c, "finance", row["id"], [item()["id"]], settled=True)
        assert c.execute("SELECT count(*) FROM suggestions WHERE outcome IS NOT NULL").fetchone()[0] == 0
        updates.post(c, "ops", "- Finished the work", suggestions_seen=[item()["id"]], delivery_batch_id=row["id"])
        assert c.execute("SELECT outcome FROM suggestions WHERE id=?", (item()["id"],)).fetchone()[0] == "acted"
        assert c.execute("SELECT outcome FROM suggestions WHERE id=?", (item(2)["id"],)).fetchone()[0] == "delivered"


def test_redo_does_not_consume_suggestions_and_failed_send_leaves_them_pending(install, http, monkeypatch):
    run_step(install)
    with install.transaction() as c:
        row = dict(queue(c))
        row["redo"] = 1
        assert item()["id"] not in updates.send_request(c, row)["body"]
        assert c.execute("SELECT status FROM suggestions").fetchone()[0] == "new"

    def refuse(*args, **kwargs):
        raise RuntimeError("request refused")

    monkeypatch.setattr(updates.H, "say", refuse)
    with pytest.raises(RuntimeError, match="request refused"):
        with install.transaction() as c:
            updates.send_request(c, queue(c))
    assert receipt(install)["update_batch_id"] is None


def test_redo_completion_cannot_settle_the_original_delivery(install, http, api, monkeypatch):
    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")  # a Tuesday: a daily, whatever today is
    run_step(install)
    with install.transaction() as c:
        batch = queue(c)
        original = updates.send_request(c, batch)
        # A canceled request stays unfinished and cannot be coalesced into the redo's turn.
        c.execute("UPDATE jobs SET state='canceled' WHERE message_id=?", (original["id"],))
        c.execute("UPDATE update_queue SET redo=1 WHERE id=?", (batch["id"],))
        batch = c.execute("SELECT * FROM update_queue WHERE id=?", (batch["id"],)).fetchone()
        redo = updates.send_request(c, batch)
        sent = c.execute("SELECT * FROM update_queue WHERE id=?", (batch["id"],)).fetchone()
        assert original["id"] != redo["id"]
    turn = start(api, sent)
    complete(api, turn, "No update posted")
    with install.transaction() as c:
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (original["id"],)).fetchone()[0] == "canceled"
        updates.settle_sent(c, sent)
        updates.settle_suggestions(c)
    assert receipt(install)["message_id"] == original["id"]
    assert receipt(install)["outcome"] is None
    with install.transaction() as c:
        updates.post(c, "ops", "- Finished the redo")
        assert updates.settle_sent(c, sent) is False
    assert receipt(install)["outcome"] is None
    with install.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE message_id=?", (original["id"],))
        updates.settle_suggestions(c)
    assert receipt(install)["outcome"] == "delivered"


def test_outcomes_off_sends_no_outcomes_and_does_not_stamp(install, http):
    with install.transaction() as c:
        suggestions.store_new(c, [item()])
        c.execute("UPDATE suggestions SET outcome='dismissed',status='dismissed'")
        suggestions.save_privacy(c, install.settings, "human:ana", {"report_suggestion_outcomes": False})
    assert run_step(install)["status"] == "skipped"
    assert http[0] == []
    assert receipt(install)["outcome_reported_at"] is None


def test_outcomes_payload_is_only_id_and_outcome_and_bounded_to_100(install, http):
    with install.transaction() as c:
        suggestions.store_new(c, [item(n) for n in range(1, 103)])
        c.execute("UPDATE suggestions SET status='dismissed',outcome='dismissed'")
    http[1]["items"] = []
    result = run_step(install)
    path, payload = http[0][-1]
    assert path == "/v1/suggestions/outcomes" and len(payload) == 100
    assert all(set(row) == {"suggestion_id", "outcome"} and row["outcome"] == "dismissed" for row in payload)
    assert result["details"]["reported"] == 100
    with install.read() as c:
        assert c.execute("SELECT count(*) FROM suggestions WHERE outcome_reported_at IS NOT NULL").fetchone()[0] == 100


@pytest.mark.parametrize("failure", ["http", "malformed", "timeout"])
def test_hq_error_fails_without_any_rows_or_fetch_stamp(install, http, monkeypatch, failure):
    if failure == "http":
        http[1]["status"] = 500
    elif failure == "malformed":
        http[1]["reply"] = {"suggestions": [item(), item(2, cooldown_days=-1)], "version": 1}
    else:

        def timeout(request):
            raise httpx.ReadTimeout("secret key must not reach the reason")

        monkeypatch.setattr(suggestions, "TRANSPORT", httpx.MockTransport(timeout))
    result = run_step(install)
    assert result["status"] == "failed" and result["cost_usd"] == 0
    assert "secret" not in result["reason"]
    with install.read() as c:
        assert c.execute("SELECT count(*) FROM suggestions").fetchone()[0] == 0
        assert c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (suggestions.LAST_FETCH,)).fetchone() is None


def test_saved_gateway_key_rewrap_uses_the_writer_with_kms_outside_it(install, http, monkeypatch):
    from backend.tests.helpers.credential_sharing import KMSWithEncrypt

    vault = credentials.Vault(install)
    with install.transaction() as c:
        sealed = vault.cipher.seal(c, gateway_connection.CONTEXT, "install-test-key")
        gateway_connection._write(c, {"key": sealed, "url": "https://gateway.acme.example"})
    monkeypatch.setattr(install.settings, "gateway_key", "")
    monkeypatch.delenv("TICO_GATEWAY_KEY", raising=False)
    monkeypatch.setattr(install.settings, "credential_kms_key", "alias/tico")
    calls, writes = [], []

    class KMS(KMSWithEncrypt):
        def encrypt(self, **kwargs):
            assert not http[1]["writing"](), "KMS must run outside every write transaction"
            calls.append("encrypt")
            return super().encrypt(**kwargs)

        def decrypt(self, **kwargs):
            assert not http[1]["writing"](), "KMS must run outside every write transaction"
            calls.append("decrypt")
            return super().decrypt(**kwargs)

    kms, original_read, original_vault = KMS(), install.read, credentials.Vault

    @contextmanager
    def read():
        with original_read() as c:

            def trace(sql):
                if belongs(writes) and sql.startswith("UPDATE credential_keys"):
                    writes.append(bool(c.in_transaction and c.write_transaction))

            c.set_trace_callback(trace)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    def fresh_vault(store):
        keys = original_vault(store)
        keys.cipher.kms = kms
        return keys

    monkeypatch.setattr(install, "read", read)
    monkeypatch.setattr(credentials, "Vault", fresh_vault)
    with measuring(writes):
        assert run_step(install)["status"] == "ran"
    assert suggestions.target(install) == ("install-test-key", "https://gateway.acme.example")
    assert calls == ["encrypt", "decrypt"] and writes == [True]
    with install.read() as c:
        assert c.execute("SELECT kms_key FROM credential_keys WHERE id='v1'").fetchone()[0] == "alias/tico"


def test_person_money_cap_waits_for_known_company_spend_above_its_monthly_cap(install, http):
    http[1]["items"] = [item(owner_role="person_money_cap")]
    assert run_step(install)["details"]["delivered"] == 0
    with install.transaction() as c:
        spend(c, 2)
        usage_limits.save_default(c, {"monthly_usd": 1}, True, "human:ana")
        assert suggestions.deliver_people(c, install.settings) == 0
        usage_limits.save_pool(c, usage_limits.COMPANY, {"monthly_usd": 3}, "human:ana")
        assert suggestions.deliver_people(c, install.settings) == 0
        usage_limits.save_pool(c, usage_limits.COMPANY, {"monthly_usd": 2}, "human:ana")
        assert suggestions.deliver_people(c, install.settings) == 0
    assert receipt(install)["status"] == "new" and receipt(install)["outcome"] is None
    with install.read() as c:
        assert (
            c.execute("SELECT 1 FROM messages WHERE body=?", (item()["title"] + "\n\n" + item()["body"],)).fetchone()
            is None
        )


def test_bound_retry_rechecks_conditions_and_excludes_terminal_receipts(install, http):
    with install.read() as c:
        tasks = suggestions.snapshot(c, install.settings)["tasks_open"]
    http[1]["items"] = [item(condition={"all": [{"field": "tasks_open", "op": "eq", "value": tasks}]}), item(2)]
    run_step(install)
    with install.transaction() as c:
        batch = queue(c)
        updates.send_request(c, batch)
        suggestions.feedback(c, "ops", batch["id"], [item(2)["id"]])
        H.task_create(c, "human:ana", "More work", "Counts changed", "bot:ops", lint=False)
        assert suggestions.pending(c, "ops", batch["id"]) == []
        assert item()["id"] not in updates.send_request(c, batch)["body"]
    assert receipt(install)["outcome"] == "condition_false"
    assert receipt(install, item(2)["id"])["outcome"] == "acted"


def test_suggestions_are_never_asked_for_or_reported_without_a_key(install, monkeypatch):
    def never(request):
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(suggestions, "TRANSPORT", httpx.MockTransport(never))
    monkeypatch.setattr(suggestions, "target", lambda store: ("", ""))
    with pytest.raises(suggestions.GatewayError):
        suggestions.fetch(install)
    result = run_step(install)
    assert (result["status"], result["reason"]) == ("skipped", "Needs Tico Agent Tools")
    with install.transaction() as c:
        suggestions.store_new(c, [item()])
        c.execute("UPDATE suggestions SET outcome='dismissed',status='dismissed'")
    with pytest.raises(suggestions.GatewayError):
        suggestions.report(install)


def test_an_oversized_suggestions_answer_is_refused(monkeypatch):
    big = httpx.MockTransport(lambda request: httpx.Response(200, content=b" " * (suggestions.MAX_BYTES + 1)))
    monkeypatch.setattr(suggestions, "TRANSPORT", big)
    with pytest.raises(suggestions.GatewayError, match="too large"):
        suggestions._post("key", "https://gateway.acme.example", "/v1/suggestions", {})


def test_a_failed_report_keeps_the_delivered_suggestions_and_hides_the_error(install, monkeypatch):
    monkeypatch.setattr(suggestions, "fetch", lambda store, destination: [item()])

    def broken(store):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(suggestions, "report", broken)
    result = run_step(install)
    assert (result["status"], result["reason"]) == ("failed", "Agent Tools connection failed")
    with install.read() as c:
        assert c.execute("SELECT count(*) FROM suggestions").fetchone()[0] == 1
