"""Formal-verification regression tests for execution restore and late steered-input settlement."""

import sqlite3
from types import SimpleNamespace

import pytest

from backend import auth as auth_mod
from backend import channel_hooks as CH
from backend import execution, model_subscriptions
from backend.modules.finance.finance import actions as FA
from backend.models import Completion
from backend.run_diagnostics import HANDED_BACK
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, get, post, put, ready, runner, setup_attempt
from backend.tests.helpers.credentials import setup as setup_creds
from backend.tests.helpers.make_page import start as start_make_page
from backend.tests.helpers.meeting_task_links import task as make_task
from backend.tests.helpers.model_subscriptions import add as add_sub
from backend.tests.helpers.model_subscriptions import company as company_subs
from backend.tests.helpers.model_subscriptions import machine as sub_machine
from backend.tests.helpers.model_subscriptions import on as bot_on


def test_restore_also_restores_steered_input_jobs(api):
    r, _, a1 = setup_attempt(api, bot="ops")
    store = api.app.state.store
    execution = api.app.state.execution

    post(api, f"attempts/{a1['id']}/started", {"thread_id": "th-1"}, token=r["token"])

    m2 = post(api, "chat/ops", {"text": "Steered follow-up J2"})
    with store.read() as c:
        j2_id = c.execute("SELECT id FROM jobs WHERE message_id=?", (m2["id"],)).fetchone()["id"]
    post(api, f"attempts/{a1['id']}/inputs", {}, token=r["token"])

    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-120), a1["id"]))
        execution.expire(c, attempt_ids=[a1["id"]])

    post(api, f"attempts/{a1['id']}/renew", {}, token=r["token"])

    with store.read() as c:
        attempt = c.execute("SELECT state FROM attempts WHERE id=?", (a1["id"],)).fetchone()
        j1 = c.execute("SELECT state FROM jobs WHERE id=?", (a1["job_id"],)).fetchone()
        j2 = c.execute("SELECT state, attempt_id FROM jobs WHERE id=?", (j2_id,)).fetchone()
    assert attempt["state"] == "running"
    assert j1["state"] == "running"
    assert j2["state"] == "input"
    assert j2["attempt_id"] == a1["id"]


def test_late_complete_never_clobbers_steered_job_now_running_on_another_attempt(api):
    r, _, a1 = setup_attempt(api, bot="ops")
    store = api.app.state.store
    execution = api.app.state.execution

    post(api, f"attempts/{a1['id']}/started", {"thread_id": "th-1"}, token=r["token"])

    m2 = post(api, "chat/ops", {"text": "Steered follow-up J2"})
    with store.read() as c:
        j2_id = c.execute("SELECT id FROM jobs WHERE message_id=?", (m2["id"],)).fetchone()["id"]
    post(api, f"attempts/{a1['id']}/inputs", {}, token=r["token"])

    # A1 lapses; both J1 and steered J2 become uncertain.
    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-120), a1["id"]))
        execution.expire(c, attempt_ids=[a1["id"]])

    # J2 is retried and actively claimed/started by A2; J1 is canceled while still pointing to A1.
    post(api, f"jobs/{j2_id}/retry", {"acknowledge_uncertain_effects": True})
    a2 = claim(api, r, bot="ops")
    assert a2 and a2["job_id"] == j2_id
    post(api, f"attempts/{a2['id']}/started", {"thread_id": "th-2"}, token=r["token"])
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (a1["job_id"],))

    # A1 reports a late completion (settles_late admits it for J1). It must not overwrite A2's live J2.
    post(
        api,
        f"attempts/{a1['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Late answer for J1"},
        token=r["token"],
    )

    with store.read() as c:
        a2_row = c.execute("SELECT state FROM attempts WHERE id=?", (a2["id"],)).fetchone()
        j2_row = c.execute("SELECT state, attempt_id FROM jobs WHERE id=?", (j2_id,)).fetchone()
    assert a2_row["state"] == "running"
    assert j2_row["state"] == "running"
    assert j2_row["attempt_id"] == a2["id"]


# Regression tests for execution lifecycle, finance run holds, and auth write-lock validation.
def _enable_ai_budget(api, amount=1000, at_limit="decline"):
    """Set up Finance with an active AI services budget so finance_run_hold() places real fin_holds."""
    with api.app.state.store.transaction() as c:
        now = H.now()
        FA.setup(c, "human:ana", now)
        ai = str(c.execute("SELECT id FROM fin_budgets WHERE name='AI services'").fetchone()[0])
        res = FA.act(
            c,
            "human:ana",
            "budget_update",
            {"budget_id": ai, "amount": amount, "at_limit": at_limit},
            H.new_id(),
            at=now,
        )
        assert res.status == "committed", res
        return ai


def _open_run_holds(api, job_id=None):
    with api.app.state.store.read() as c:
        if job_id is None:
            return c.execute(
                "SELECT id, source_id, status FROM fin_holds WHERE source='run' AND status='held'"
            ).fetchall()
        return c.execute(
            "SELECT id, source_id, status FROM fin_holds WHERE source='run' AND source_id=? AND status='held'",
            ("job:" + job_id,),
        ).fetchall()


# ---- Bug 1: late complete() must not post phantom "computer dropped mid-reply", voice_restart, or crashed status


def test_late_complete_skips_phantom_drop_notice_voice_restart_and_crashed_status(api, monkeypatch):
    machine, message, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-late"}, machine["token"])
    # Mark the attempt as having acted (writes=1) and let its lease lapse without running a sweep first.
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE attempts SET writes=1, lease_until=? WHERE id=?",
            (H.shift(H.now(), seconds=-30), attempt["id"]),
        )
    recover_calls = []
    calls_hook = CH.calls()
    monkeypatch.setattr(calls_hook, "recover", lambda c, row: recover_calls.append(row["id"]) or False)

    done = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Here is the finished answer."},
        machine["token"],
    )
    assert done["outcome"] == "completed"
    assert recover_calls == []

    messages = get(api, f"conversations/{message['conversation_id']}/messages")
    bot_bodies = [m["body"] for m in messages if m["sender_id"] == "bot:ops"]
    assert bot_bodies == ["Here is the finished answer."]
    assert not any("computer dropped mid-reply" in b for b in bot_bodies)

    with api.app.state.store.read() as c:
        assert H.status(c, "ops")["state"] == "idle"
        assert c.execute("SELECT state FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == "completed"
        assert (
            c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (execution.LAST_STOP + "ops",)).fetchone() is None
        )


# ---- Bug 2: bot pause bypasses still_calling/stall_recovery, is scoped, skips tell_held, and calling() cleans up


def test_bot_pause_expires_only_paused_bot_bypasses_grace_and_skips_drop_notice(api, monkeypatch):
    machine, message, ops_attempt = setup_attempt(api)
    post(api, f"attempts/{ops_attempt['id']}/started", {"thread_id": "ops-live"}, machine["token"])
    # Create a second bot with an overdue lease that must NOT be expired when pausing ops.
    assign(api, machine, "cpo")
    ready(api, machine, ["ops", "cpo"])
    post(api, "chat/cpo", {"text": "CPO work"})
    cpo_attempt = claim(api, machine)
    assert cpo_attempt and cpo_attempt["bot"] == "cpo"
    post(api, f"attempts/{cpo_attempt['id']}/started", {"thread_id": "cpo-live"}, machine["token"])

    ex = api.app.state.execution
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET writes=1 WHERE id=?", (ops_attempt["id"],))
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(now, seconds=-120), cpo_attempt["id"]))

    # Simulate both an active still_calling entry for ops AND an active stall_recovery grace window.
    with ex.stall_lock:
        ex.calls.setdefault(ops_attempt["id"], {})[object()] = (machine["runner_id"], now)
    far = H.shift(now, seconds=600)
    monkeypatch.setattr(ex, "stall_recovery", lambda _now: ((now, far, far),))

    rev = get(api, "bots/ops")["revision"]
    post(api, "bots/ops/control", {"action": "pause", "expected_revision": rev})

    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (ops_attempt["id"],)).fetchone()[0] == "expired"
        assert c.execute("SELECT state FROM attempts WHERE id=?", (cpo_attempt["id"],)).fetchone()[0] == "running"
        assert H.status(c, "ops")["state"] == "paused"

    messages = get(api, f"conversations/{message['conversation_id']}/messages")
    assert not any("computer dropped mid-reply" in m["body"] for m in messages)


def test_calling_cleans_up_on_unexpected_exceptions_and_keeps_retryable_busy_errors(api):
    ex = api.app.state.execution
    who = SimpleNamespace(role="runner", runner_id="runner-1")

    # Non-Problem unexpected exception must remove the call entry.
    with pytest.raises(RuntimeError):
        with ex.calling(who, "att-unexpected"):
            assert "att-unexpected" in ex.calls
            raise RuntimeError("boom")
    assert "att-unexpected" not in ex.calls

    # Non-retryable Problem must remove the call entry.
    with pytest.raises(Problem):
        with ex.calling(who, "att-refused"):
            raise Problem("stale_lease", "lost", 409)
    assert "att-refused" not in ex.calls

    # Retryable Problem keeps the call entry.
    with pytest.raises(Problem):
        with ex.calling(who, "att-busy-problem"):
            raise Problem("unavailable", "busy", 503, retryable=True)
    assert "att-busy-problem" in ex.calls

    # Busy sqlite3.OperationalError keeps the call entry.
    with pytest.raises(sqlite3.OperationalError):
        with ex.calling(who, "att-busy-sqlite"):
            raise sqlite3.OperationalError("database is locked")
    assert "att-busy-sqlite" in ex.calls


# ---- Bug 3: two-tx claim + return_payer_claim handles concurrent stop, avoids HANDED_BACK, updates idempotency


def _payer_world(api):
    setup_creds(api)
    company_subs(api)
    sid = add_sub(api)["id"]
    bot_on(api, "ops", "claude", "claude-sonnet-5-5")
    box = sub_machine(api, signed_in=True)
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["attempt_credentials_v1", "model_subscriptions_v1", "claude_login_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"claude": {"installed": True, "authenticated": "ready"}},
                "bots": {"ops": {"runtime": "claude", "ready": True, "sign_in": "ready"}},
            },
        },
        box["token"],
    )
    put(api, "bots/ops/subscriptions", {"subscriptions": {"claude": {"kind": "plan", "subscription_id": sid}}})
    post(api, "chat/ops", {"text": "Run payer check"})
    return box, sid


def test_claim_payer_failure_with_concurrent_stop_cancels_attempt_and_updates_idempotency(api, monkeypatch):
    box, _ = _payer_world(api)
    store = api.app.state.store
    real_claim_credential = model_subscriptions.claim_credential
    captured_aid = []

    def stop_before_credential(c, vault, runner_id, attempt_id, delivery="claim"):
        captured_aid.append(attempt_id)
        with store.transaction() as w:
            w.execute("UPDATE attempts SET stop_requested_at='human:ana' WHERE id=?", (attempt_id,))
        return real_claim_credential(c, vault, runner_id, attempt_id, delivery)

    monkeypatch.setattr(model_subscriptions, "claim_credential", stop_before_credential)

    key = "claim-stop-race-key"
    first = post(api, "jobs/claim", {}, box["token"], key=key)
    assert first == {"attempt": None, "waiting": model_subscriptions.PAYER_UNAVAILABLE}
    assert len(captured_aid) == 1
    aid = captured_aid[0]

    with store.read() as c:
        row = c.execute("SELECT state, job_id FROM attempts WHERE id=?", (aid,)).fetchone()
        assert row["state"] == "expired"
        assert c.execute("SELECT state FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0] == "canceled"

    # Retrying with the same Idempotency-Key replays the waiting response (never the stale tx1 attempt).
    monkeypatch.setattr(model_subscriptions, "claim_credential", real_claim_credential)
    replay = post(api, "jobs/claim", {}, box["token"], key=key)
    assert replay == {"attempt": None, "waiting": model_subscriptions.PAYER_UNAVAILABLE}


def test_claim_payer_unavailable_records_payer_reason_not_handed_back_and_updates_idempotency(api, monkeypatch):
    box, _ = _payer_world(api)
    store = api.app.state.store
    captured_aid = []

    def fail_credential(c, vault, runner_id, attempt_id, delivery="claim"):
        captured_aid.append(attempt_id)
        return None

    monkeypatch.setattr(model_subscriptions, "claim_credential", fail_credential)

    key = "claim-payer-unavail-key"
    first = post(api, "jobs/claim", {}, box["token"], key=key)
    assert first == {"attempt": None, "waiting": model_subscriptions.PAYER_UNAVAILABLE}
    aid = captured_aid[0]

    with store.read() as c:
        row = c.execute("SELECT state, final_text, job_id FROM attempts WHERE id=?", (aid,)).fetchone()
        assert row["state"] == "expired"
        assert row["final_text"] == model_subscriptions.PAYER_UNAVAILABLE
        assert not (row["final_text"] or "").startswith(HANDED_BACK)
        assert c.execute("SELECT state FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0] == "queued"

    replay = post(api, "jobs/claim", {}, box["token"], key=key)
    assert replay == {"attempt": None, "waiting": model_subscriptions.PAYER_UNAVAILABLE}


# ---- Bug 4: Finance AI-services budget holds do not leak on dropped claims or non-normal exits


def test_finance_run_holds_do_not_leak_on_start_claimed_drop_or_cutoff_refusal(api, monkeypatch):
    _enable_ai_budget(api, amount=1000)
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Will be dropped unreadable"})

    # Drop path: refuse_unreadable returns True in start_claimed -> job fails/drops, ZERO fin_holds leaked.
    monkeypatch.setattr(execution.Execution, "refuse_unreadable", staticmethod(lambda c, row, msg, aid: True))
    assert claim(api, machine) is None
    assert _open_run_holds(api) == []

    # Budget at cutoff (amount=0, decline): claim returns None, claim_start is rolled back (no orphan attempt),
    # job stays queued, and no hold is leaked.
    monkeypatch.undo()
    with api.app.state.store.transaction() as c:
        ai = str(c.execute("SELECT id FROM fin_budgets WHERE name='AI services'").fetchone()[0])
        res = FA.act(
            c,
            "human:ana",
            "budget_update",
            {"budget_id": ai, "amount": 0, "at_limit": "decline"},
            H.new_id(),
            at=H.now(),
        )
        assert res.status == "committed", res
    post(api, "chat/ops", {"text": "Over budget"})
    with api.app.state.store.read() as c:
        attempts_before = c.execute("SELECT count(*) FROM attempts").fetchone()[0]
    assert claim(api, machine) is None
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM attempts").fetchone()[0] == attempts_before
    assert _open_run_holds(api) == []


def test_finance_run_holds_released_on_expire_hand_back_and_file_result(api):
    _enable_ai_budget(api, amount=1000)

    # 1. expire() releases run hold.
    machine, _, a_exp = setup_attempt(api)
    assert len(_open_run_holds(api, a_exp["job_id"])) == 1
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-30), a_exp["id"]))
        api.app.state.execution.expire(c, attempt_ids=[a_exp["id"]])
    assert _open_run_holds(api, a_exp["job_id"]) == []

    # 2. hand_back() releases run hold (pre-start interrupted completion).
    post(api, "chat/ops", {"text": "Hand back turn"})
    ready(api, machine, ["ops"])
    a_hb = claim(api, machine)
    assert a_hb and len(_open_run_holds(api, a_hb["job_id"])) == 1
    post(api, f"attempts/{a_hb['id']}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    assert _open_run_holds(api, a_hb["job_id"]) == []

    # 3. file_result() releases/settles run hold when called directly on a late unowned attempt.
    post(api, "chat/ops", {"text": "Late filed turn"})
    ready(api, machine, ["ops"])
    a_file = claim(api, machine)
    assert a_file and len(_open_run_holds(api, a_file["job_id"])) == 1
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT * FROM attempts WHERE id=?", (a_file["id"],)).fetchone()
        api.app.state.execution.file_result(c, row, Completion(outcome="completed", last_seq=0, text="Filed."))
    assert _open_run_holds(api, a_file["job_id"]) == []


def test_late_result_of_an_old_attempt_keeps_the_newer_attempts_finance_hold(api):
    """A run hold is keyed by job and a retried claim reuses it: attempt A's late end must not settle or release the
    hold attempt B, which now runs the same job, holds."""
    _enable_ai_budget(api, amount=1000)
    machine, _, a = setup_attempt(api)
    job = a["job_id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-30), a["id"]))
        api.app.state.execution.expire(c, attempt_ids=[a["id"]])
        # A silent lapse makes the job wait 15 s before its next start (wait_unstarted): let that pass.
        c.execute("UPDATE holds SET until_at=? WHERE holdable_id=?", (H.shift(H.now(), seconds=-1), job))
    ready(api, machine, ["ops"])
    b = claim(api, machine)
    assert b and b["job_id"] == job and b["id"] != a["id"]
    held = _open_run_holds(api, job)
    assert len(held) == 1

    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT * FROM attempts WHERE id=?", (a["id"],)).fetchone()
        api.app.state.execution.file_result(c, row, Completion(outcome="completed", last_seq=0, text="Late."))
    assert [h["id"] for h in _open_run_holds(api, job)] == [held[0]["id"]]

    post(api, f"attempts/{a['id']}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    assert [h["id"] for h in _open_run_holds(api, job)] == [held[0]["id"]]

    # B's own end still settles it.
    post(api, f"attempts/{b['id']}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    assert _open_run_holds(api, job) == []


def test_a_lapsed_run_its_computer_brings_back_is_held_on_the_budget_again(api):
    """expire() releases a lapsed run's hold; when its runner reports in and restore() brings the turn back, the run
    is held again, so other claims cannot spend the budget it is still using."""
    _enable_ai_budget(api, amount=1000)
    machine, _, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "th-1"}, token=machine["token"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-120), a["id"]))
        api.app.state.execution.expire(c, attempt_ids=[a["id"]])
    assert _open_run_holds(api, a["job_id"]) == []
    post(api, f"attempts/{a['id']}/renew", {}, token=machine["token"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (a["id"],)).fetchone()[0] == "running"
    assert len(_open_run_holds(api, a["job_id"])) == 1


# ---- Bug 5: validate_identity() re-validates revoked/expired human_tokens and make_page Assistant attempt leases


def test_validate_identity_revalidates_revoked_and_expired_personal_tokens_under_write_lock(api):
    store = api.app.state.store
    auth = api.app.state.auth

    revoked = post(api, "me/tokens", {"label": "will-revoke"}, token="ana-test")
    expired = post(api, "me/tokens", {"label": "will-expire"}, token="ana-test")

    # Simulate preflight authentication before revocation/expiry.
    with store.read() as c:
        revoked_who = auth.identity_from_personal_token(c, revoked["token"])
        expired_who = auth.identity_from_personal_token(c, expired["token"])
    assert revoked_who and revoked_who.token_id == revoked["id"]
    assert expired_who and expired_who.token_id == expired["id"]

    # Revoke first token and expire second token after preflight.
    post(api, f"me/tokens/{revoked['id']}/revoke", {}, token="ana-test")
    with store.transaction() as c:
        c.execute("UPDATE human_tokens SET expires_at=? WHERE id=?", (H.shift(H.now(), seconds=-5), expired["id"]))

    ran = []
    for who in (revoked_who, expired_who):
        with pytest.raises(Problem) as exc:
            store.mutate(who, "/api/v2/test-token-lock", f"k-{who.token_id}", {}, lambda c: ran.append(who.token_id))
        assert exc.value.status == 401 and exc.value.code == "identity"
    assert ran == []


def test_validate_identity_revalidates_make_page_assistant_attempt_lease_under_write_lock(api):
    store = api.app.state.store
    auth = api.app.state.auth

    t = make_task(api, private=False)
    machine, attempt, _ = start_make_page(api, t["id"])

    # Simulate preflight resolution of the make_page Assistant principal (note task_actor == "").
    with store.read() as c:
        attempt_row = c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
        who = auth.assistant_principal(c, attempt_row)
    assert who is not None and who.task_actor == "" and who.attempt_id == attempt["id"]

    # Live lease passes validate_identity under the write lock.
    with store.read() as c:
        auth_mod.validate_identity(c, who)

    # Expire the attempt lease -> write-lock validation refuses with 409 stale_lease.
    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-10), attempt["id"]))
    ran = []
    with pytest.raises(Problem) as exc:
        store.mutate(who, "/api/v2/pages", "make-page-expired-lease", {}, lambda c: ran.append("wrote"))
    assert exc.value.status == 409 and exc.value.code == "stale_lease"
    assert ran == []

    # Restore lease, then revoke the runner -> write-lock validation refuses with 401 revoked.
    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=300), attempt["id"]))
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), machine["runner_id"]))
    with pytest.raises(Problem) as exc:
        store.mutate(who, "/api/v2/pages", "make-page-revoked-runner", {}, lambda c: ran.append("wrote"))
    assert exc.value.status == 401 and exc.value.code == "revoked"
    assert ran == []


def test_a_run_put_back_for_its_payer_frees_the_login_and_failed_runs_tries_it_took(api, monkeypatch):
    """A claim whose plan credential is not there puts its run back in the queue (return_payer_claim). The run took
    the ended login hold's one probe and the held bot's one try; nothing ran, so both are free again at once: the
    login's probe no longer holds other jobs for 15 minutes, and the bot's try is due now, not an hour later."""
    from backend import holds, login_holds, run_failures

    box, sid = _payer_world(api)
    store = api.app.state.store
    login = login_holds.subscription_login(sid)
    now = H.now()
    with store.transaction() as c:
        login_holds._save(
            c, {"runner_id": "", "profile": login, "runtime": "claude", "until": H.shift(now, minutes=-1), "streak": 1}
        )
        holds.put(
            c,
            holds.FAILING,
            "bot",
            "ops",
            actor=H.TICO_ACTOR,
            reason="Tico stopped ops: its last 5 runs failed within a minute.",
            details={"held_at": H.shift(now, hours=-2), "last_failed_at": H.shift(now, hours=-2)},
            streak=5,
            until_at=None,
            probe_at=H.shift(now, minutes=-1),
        )
    monkeypatch.setattr(
        model_subscriptions, "claim_credential", lambda c, vault, runner_id, attempt_id, delivery="claim": None
    )
    assert post(api, "jobs/claim", {}, box["token"]) == {
        "attempt": None,
        "waiting": model_subscriptions.PAYER_UNAVAILABLE,
    }
    with store.read() as c:
        job = c.execute("SELECT id,state FROM jobs WHERE bot_id='ops'").fetchone()
        assert job["state"] == "queued"
        hold = login_holds.get(c, "", login, "claude")
        assert (hold.get("probe_job"), hold.get("probe_at")) == (None, None)
        assert login_holds.holding(c, "", login, "claude", job_id="another-job") is None
        failing = run_failures.get(c, "ops")
        assert failing["probe_job_id"] is None
        assert failing["probe_at"] <= H.now()
        assert not run_failures.refuses(c, "ops")
