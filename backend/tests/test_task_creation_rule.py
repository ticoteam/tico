"""Server-owned Task Creation Rule (`backend/task_creation_rule.py`) + `task.for_person` limit (`backend/limits.py`):
- Pre-seeded editable/removable Internal Task Creation Rule (`kind:task_for_person`).
- Refuses FYI / bot's-own-work tasks for a person with `422 ask_refused` BEFORE any task, question, or hold card is written.
- Explicit Decide-outage pass-through while still enforcing `task.for_person` sliding-window limit and normal Block rules.
- Covers bot API creates including subtasks; bypasses people, Assistant/Agent Ops for a person, routed work, bot-to-bot.
- Revalidates actor, recipient, and rule version inside commit transaction; replays idempotency answers without charging.
"""

import dataclasses
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from backend import limits
from backend import org_rule_check as ORC
from backend import org_rules as OR
from backend import person_asks, run_asks
from backend import task_creation_rule as TCR
from backend.store import H
from backend.tests.helpers.task_creation_rule import PlainDecide
from backend.tests.helpers.tasks_board import api, bot_token, headers  # noqa: F401
from clients import judge as J


def _snapshot(api):
    with api.app.state.store.read() as c:
        snap = {
            table: [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in (
                "tasks",
                "messages",
                "jobs",
                "visits",
                "refusals",
                "holds",
                "org_rule_holds",
            )
        }
        snap["limit_hits"] = [
            tuple(r)
            for r in c.execute(
                "SELECT * FROM limit_hits WHERE action <> ? ORDER BY rowid",
                (TCR.DECIDE_ACTION,),
            )
        ]
        return snap


@pytest.fixture
def block_task_creation_rule(api):
    with api.app.state.store.transaction() as c:
        rules = OR.task_creation_rules(c, "bot:ops", "human:ben")
        c.execute("UPDATE org_rules SET if_broken='block', version=version+1 WHERE id=?", (rules[0]["id"],))


def test_seed_warns_with_long_context_and_still_creates_the_task(api):
    model = PlainDecide(noul=0.92, reason="Just a status FYI")
    api.app.state.judge = model
    r = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Build succeeded", "body": "FYI " + "x" * 2500 + " end of the context"},
        headers=headers(bot_token(api, "ops")),
    )
    assert r.status_code == 200, r.text
    assert model.calls[0]["state"]["evidence"][0]["quote"].endswith("end of the context")
    with api.app.state.store.read() as c:
        assert c.execute(
            "SELECT 1 FROM events WHERE action='judge.call' AND json_extract(detail, '$.outcome')='warned'"
        ).fetchone()
        assert person_asks.open_on_task(c, r.json()["task"]["id"])


def test_migration_updates_the_original_seed_and_preserves_a_team_override(api):
    sql = (Path(OR.__file__).parent / "migrations" / "20261209060500_task_creation_default_warn.sql").read_text()
    with api.app.state.store.transaction() as c:
        (rule,) = OR.task_creation_rules(c, "bot:ops", "human:ben")
        c.execute("UPDATE org_rules SET if_broken='block' WHERE id=?", (rule["id"],))
        c.execute(sql)
        (updated,) = OR.task_creation_rules(c, "bot:ops", "human:ben")
        assert (updated["if_broken"], updated["version"]) == ("warn", 2)
        c.execute("UPDATE org_rules SET if_broken='block', version=3 WHERE id=?", (rule["id"],))
        c.execute(sql)
        (edited,) = OR.task_creation_rules(c, "bot:ops", "human:ben")
        assert (edited["if_broken"], edited["version"]) == ("block", 3)


def test_task_creation_rule_is_preseeded_editable_removable_and_listed(api):
    with api.app.state.store.read() as c:
        rows = OR.task_creation_rules(c, "bot:ops", "human:ben")
        assert len(rows) == 1
        assert rows[0]["text"] == OR.TASK_FOR_PERSON_TEXT
        assert rows[0]["if_broken"] == "warn"
        # Normal org_rule_check matching never sees task_for_person rules (no hold cards!).
        assert not any(r["id"] == rows[0]["id"] for r in OR.matching(c, "bot:ops", ["human:ben"]))

    # Flat Rules inventory lists it under scope=internal with clear When label.
    inv = api.get("/api/v2/monitors?scope=internal", headers=headers("ben-test")).json()
    found = next(r for r in inv["items"] if r["id"] == rows[0]["id"])
    assert found["when"] == "Before a bot files a task for a person"
    assert found["action"] == "note" and found["do"] == "warn"

    # Retiring it removes it permanently; ensure_builtin never re-adds it.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rules SET status='retired' WHERE id=?", (rows[0]["id"],))
        assert OR.ensure_task_creation_rule(c) is None
        assert OR.task_creation_rules(c, "bot:ops", "human:ben") == []


def test_refused_bot_task_returns_422_ask_refused_with_zero_task_question_or_hold(api, block_task_creation_rule):
    model = PlainDecide(noul=0.92, reason="Just a status FYI")
    api.app.state.judge = model
    token = bot_token(api, "ops")
    before = _snapshot(api)

    r = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Build succeeded", "body": "FYI CI is green."},
        headers=headers(token),
    )
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "ask_refused" and not err["retryable"]
    assert "Just a status FYI" in err["detail"]
    assert "@mention the person with your question" in err["detail"]
    assert _snapshot(api) == before
    assert len(model.calls) == 1
    with api.app.state.store.read() as c:
        assert limits.count(c, "company", TCR.DECIDE_ACTION, 3600) == 1


def test_legitimate_bot_task_commits_question_and_charges_task_for_person_limit(api, time_machine, monkeypatch):
    monkeypatch.setattr(run_asks, "CAP", 100)  # the hourly limit across runs, not one run's (test_run_asks.py)
    time_machine.move_to(datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc), tick=False)
    model = PlainDecide(noul=0.05)
    api.app.state.judge = model
    token = bot_token(api, "ops")

    # 15 tasks in an hour pass, each with the bot's comment asking Ben.
    for i in range(15):
        r = api.post(
            "/api/v2/tasks",
            json={"owner": "ben", "title": f"Approve contract {i}", "body": "Signature required."},
            headers=headers(token),
        )
        assert r.status_code == 200, r.text
        tid = r.json()["task"]["id"]
        with api.app.state.store.read() as c:
            assert person_asks.open_on_task(c, tid)

    # The next task within the hour hits task.for_person -> 422 ask_refused with zero rows written!
    before = _snapshot(api)
    over_limit = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Approve contract 15", "body": "Another signature."},
        headers=headers(token),
    )
    assert over_limit.status_code == 422 and over_limit.json()["error"]["code"] == "ask_refused", over_limit.text
    assert _snapshot(api) == before

    # Once the 1-hour window rolls past, room opens again AND Decide runs again (expired hits never bypass!).
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE limit_hits SET at = at - 3660000 WHERE action=?", (TCR.ACTION,))
    calls_before_rollover = len(model.calls)
    after_rollover = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Approve contract 15", "body": "After window."},
        headers=headers(token),
    )
    assert after_rollover.status_code == 200, after_rollover.text
    assert len(model.calls) == calls_before_rollover + 1


@pytest.mark.parametrize("how", ["unconfigured", "spend_cap", "busy", "error", "unsure"])
def test_decide_outage_passes_through_while_limit_and_normal_block_rules_still_enforce(api, monkeypatch, how):
    token = bot_token(api, "ops")
    if how == "unconfigured":
        api.app.state.judge = None
    elif how == "spend_cap":
        api.app.state.judge = PlainDecide(noul=0.95)
        monkeypatch.setattr(TCR, "over_spend_cap", lambda _c, _s: "monthly cap")
    elif how == "busy":
        api.app.state.judge = PlainDecide(noul=0.95)
        pool = TCR.calls_for(api.app.state.store)
        acquired = [pool.slots.acquire(blocking=False) for _ in range(TCR.CONCURRENCY)]
        assert all(acquired)
    elif how == "error":
        api.app.state.judge = PlainDecide(fail=J.JudgeError("unavailable", "provider down"))
    elif how == "unsure":
        api.app.state.judge = PlainDecide(noul=0.5)

    try:
        r = api.post(
            "/api/v2/tasks",
            json={"owner": "ben", "title": "Sign vendor NDA", "body": "Needs Ben's review."},
            headers=headers(token),
        )
        assert r.status_code == 200, r.text
        tid = r.json()["task"]["id"]
        with api.app.state.store.read() as c:
            assert person_asks.open_on_task(c, tid)
            assert limits.count(c, "person:ben", TCR.ACTION, 3600) == 1
    finally:
        if how == "busy":
            pool = TCR.calls_for(api.app.state.store)
            for _ in range(TCR.CONCURRENCY):
                pool.slots.release()


def test_people_and_bot_to_bot_bypass_gate_while_subtasks_are_covered(api, block_task_creation_rule):
    model = PlainDecide(noul=0.95, reason="Bot own work")
    api.app.state.judge = model
    token = bot_token(api, "ops")

    # Person filing for a person bypasses gate completely.
    r_person = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Person task", "body": "FYI from Ana."},
        headers=headers("ana-test"),
    )
    assert r_person.status_code == 200 and len(model.calls) == 0

    # Bot filing for itself bypasses gate.
    parent = api.post(
        "/api/v2/tasks",
        json={"owner": "ops", "title": "Ops parent task", "body": "Internal work."},
        headers=headers(token),
    )
    assert parent.status_code == 200 and len(model.calls) == 0

    # Bot filing a SUBTASK for a person IS gated and refused cleanly!
    sub = api.post(
        "/api/v2/tasks",
        json={
            "owner": "ben",
            "title": "Status update subtask",
            "body": "FYI progress.",
            "parent": parent.json()["task"]["id"],
        },
        headers=headers(token),
    )
    assert sub.status_code == 422 and sub.json()["error"]["code"] == "ask_refused"
    assert len(model.calls) == 1


def test_rule_change_between_preflight_and_commit_revalidates_and_enforces_new_version(api, block_task_creation_rule):
    token = bot_token(api, "ops")
    calls = 0

    def flip_rule():
        nonlocal calls
        calls += 1
        if calls == 1:
            # Edit the Task Creation Rule after preflight #1 ran, bumping its version!
            with api.app.state.store.transaction() as c:
                c.execute(
                    "UPDATE org_rules SET text=?, version=version+1 WHERE where_terms=?",
                    ("Refuse anything about snacks.", OR.TASK_FOR_PERSON_ONLY),
                )

    # First call passes (0.1); second call (on updated rule version) refuses (0.95)!
    model = PlainDecide(noul=lambda _s, _q: 0.1 if calls == 1 else 0.95, reason="About snacks", before=flip_rule)
    api.app.state.judge = model

    r = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Buy snacks", "body": "Chips and salsa."},
        headers=headers(token),
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "ask_refused", r.text
    assert len(model.calls) == 2


def test_idempotent_retry_replays_without_new_decide_call_or_double_limit_charge(api):
    model = PlainDecide(noul=0.1)
    api.app.state.judge = model
    token = bot_token(api, "ops")
    hdrs = {**headers(token), "Idempotency-Key": "tc-idem-1"}

    r1 = api.post("/api/v2/tasks", json={"owner": "ben", "title": "Approve wire", "body": "Urgent."}, headers=hdrs)
    r2 = api.post("/api/v2/tasks", json={"owner": "ben", "title": "Approve wire", "body": "Urgent."}, headers=hdrs)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["task"]["id"] == r2.json()["task"]["id"]
    assert len(model.calls) == 1
    with api.app.state.store.read() as c:
        assert limits.count(c, "person:ben", TCR.ACTION, 3600) == 1


def test_task_creation_pool_is_isolated_from_org_rule_check_gate_slots(api):
    assert TCR.calls_for(api.app.state.store) is not ORC.calls_for(api.app.state.store, gate=True)
    assert person_asks.gated(type("Id", (), {"role": "bot", "via": None, "actor": "bot:ops"})()) is True
    assert person_asks.gated(type("Id", (), {"role": "person", "via": None, "actor": "human:ben"})()) is False
    assert person_asks.gated(type("Id", (), {"role": "bot", "via": "assistant", "actor": "bot:ops"})()) is False


def test_refusal_can_be_fixed_and_retried_with_same_idempotency_key(api, block_task_creation_rule):
    refuse = True
    model = PlainDecide(noul=lambda _s, _q: 0.95 if refuse else 0.05, reason="Status FYI")
    api.app.state.judge = model
    token = bot_token(api, "ops")
    hdrs = {**headers(token), "Idempotency-Key": "tc-fix-retry"}
    body = {"owner": "ben", "title": "Build status", "body": "FYI green."}

    before = _snapshot(api)
    r1 = api.post("/api/v2/tasks", json=body, headers=hdrs)
    assert r1.status_code == 422 and r1.json()["error"]["code"] == "ask_refused"
    assert _snapshot(api) == before

    refuse = False
    r2 = api.post(
        "/api/v2/tasks",
        json={**body, "title": "Approve prod release", "body": "Sign off before 5pm."},
        headers=hdrs,
    )
    assert r2.status_code == 200, r2.text
    assert len(model.calls) == 2


def test_repeated_task_creation_refusals_never_quarantine_or_hold_bot(api, block_task_creation_rule):
    model = PlainDecide(noul=0.95, reason="Bot own work")
    api.app.state.judge = model
    token = bot_token(api, "ops")
    before = _snapshot(api)
    for i in range(6):
        r = api.post(
            "/api/v2/tasks",
            json={"owner": "ben", "title": f"Verify deploy {i}", "body": "Own work."},
            headers=headers(token),
        )
        assert r.status_code == 422 and r.json()["error"]["code"] == "ask_refused"
    assert _snapshot(api) == before
    with api.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "active"


def test_normal_company_block_rule_still_holds_independently_of_task_creation_rule(api, block_task_creation_rule):
    """Normal company Block org rules still create their hold card independently of the Task Creation Rule."""
    created = api.post(
        "/api/v2/rules",
        json={
            "kind": "internal",
            "text": "Never mention the secret launch codename.",
            "who": {"all_bots": True},
            "if_broken": "block",
        },
        headers=headers("ana-test"),
    )
    assert created.status_code == 200, created.text

    # Normal org_rule_check answers broken for the company Block rule.
    def fake_judge(state, questions, label=None):
        if label and label.startswith("rule-check@"):
            return {
                "model": "jev-1.14",
                "usage": {"input_tokens": 100, "output_tokens": 10},
                "ms": 20,
                "answers": {qid: {"type": "noul", "noul": 0.95} for qid in questions},
            }
        return {
            "model": "jev-1.14",
            "usage": {"input_tokens": 100, "output_tokens": 10},
            "ms": 20,
            "answers": {"holds": {"type": "noul", "noul": 0.05}},
        }

    api.app.state.judge = fake_judge
    token = bot_token(api, "ops")
    r = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Project Falcon launch", "body": "Sign off on Falcon."},
        headers=headers(token),
    )
    assert r.status_code == 200, r.text
    assert r.json().get("held") and r.json()["held"]["outcome"] == "blocked"
    assert [rule["text"] for rule in r.json()["held"]["rules"]] == ["Never mention the secret launch codename."]
    with api.app.state.store.read() as c:
        assert limits.count(c, "person:ben", TCR.ACTION, 3600) == 0  # held create never charges task.for_person!

    # Clicking Send anyway on that hold when the Task Creation Rule refuses returns clean 422 ask_refused (NOT 500!).
    hold_id = r.json()["held"]["id"]
    hold_view = api.get(f"/api/v2/rule-holds/{hold_id}", headers=headers("ana-test")).json()
    api.app.state.judge = PlainDecide(noul=0.95, reason="Still an FYI")
    sent = api.post(
        f"/api/v2/rule-holds/{hold_id}/send",
        json={"nonce": hold_view["nonce"]},
        headers=headers("ana-test"),
    )
    assert sent.status_code == 422 and sent.json()["error"]["code"] == "ask_refused", sent.text


def test_task_creation_rule_validation_and_zero_decide_cost_when_quota_full(api, monkeypatch):
    monkeypatch.setattr(run_asks, "CAP", 100)  # the hourly limit across runs, not one run's (test_run_asks.py)
    # Validation: > 500 chars, mixed where, escalate, and exact_check are refused on kind:task_for_person.
    base = {"kind": "internal", "who": {"all_bots": True}, "where": [OR.TASK_FOR_PERSON], "if_broken": "block"}
    assert api.post("/api/v2/rules", json={**base, "text": "x" * 501}, headers=headers("ana-test")).status_code == 422
    assert (
        api.post(
            "/api/v2/rules",
            json={**base, "text": "No FYIs", "where": [OR.TASK_FOR_PERSON, "kind:dm"]},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )
    assert (
        api.post(
            "/api/v2/rules",
            json={**base, "text": "No FYIs", "if_broken": "escalate"},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )
    assert (
        api.post(
            "/api/v2/rules",
            json={**base, "text": "No FYIs", "toward_scope": ["kind:company"]},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )

    # When Ben's task.for_person hourly quota is already full, preflight spends ZERO Decide calls!
    model = PlainDecide(noul=0.05)
    api.app.state.judge = model
    token = bot_token(api, "ops")
    for i in range(15):
        assert (
            api.post(
                "/api/v2/tasks",
                json={"owner": "ben", "title": f"Work {i}", "body": "Real work."},
                headers=headers(token),
            ).status_code
            == 200
        )
    calls_before = len(model.calls)
    r4 = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Work 15", "body": "Over quota."},
        headers=headers(token),
    )
    assert r4.status_code == 422 and r4.json()["error"]["code"] == "ask_refused"
    assert len(model.calls) == calls_before  # $0 Decide spent when quota already full!


def test_company_block_activated_during_preflight_is_not_skipped(api):
    """If a company Block rule is added while Task Creation Rule preflight is running, commit catches `moved` and
    re-checks company rules instead of letting the task slip through unchecked."""
    token = bot_token(api, "ops")
    added = False

    def activate_block_during_preflight():
        nonlocal added
        if not added:
            added = True
            api.post(
                "/api/v2/rules",
                json={
                    "kind": "internal",
                    "text": "Never mention Project Orion.",
                    "who": {"all_bots": True},
                    "if_broken": "block",
                },
                headers=headers("ana-test"),
            )

    def fake_judge(state, questions, label=None):
        if label and label.startswith("rule-check@"):
            return {
                "model": "jev-1.14",
                "usage": {"input_tokens": 100, "output_tokens": 10},
                "ms": 20,
                "answers": {qid: {"type": "noul", "noul": 0.95} for qid in questions},
            }
        activate_block_during_preflight()
        return {
            "model": "jev-1.14",
            "usage": {"input_tokens": 100, "output_tokens": 10},
            "ms": 20,
            "answers": {"holds": {"type": "noul", "noul": 0.05}},
        }

    api.app.state.judge = fake_judge
    r = api.post(
        "/api/v2/tasks",
        json={"owner": "ben", "title": "Project Orion update", "body": "Needs approval."},
        headers=headers(token),
    )
    assert r.status_code == 200, r.text
    assert r.json().get("held") and r.json()["held"]["outcome"] == "blocked"


def test_task_creation_rule_never_hides_live_replies_or_appears_as_standing_norm(api):
    """The built-in Task Creation Rule must never mark bots watched (hiding live replies) or appear in
    `followed_by` / `applies_to` under 'Rules you always follow:'."""
    warn = api.post(
        "/api/v2/rules",
        json={
            "kind": "internal",
            "text": "Keep status updates brief.",
            "who": {"bots": ["ops"]},
            "if_broken": "warn",
        },
        headers=headers("ana-test"),
    )
    assert warn.status_code == 200, warn.text
    with api.app.state.store.read() as c:
        assert ORC.watched(c, "bot:ops") is False
        active = OR._active(c)
        assert not any(r["text"] == OR.TASK_FOR_PERSON_TEXT for r in OR.followed_by(c, "ops", active))
        assert not any(r["text"] == OR.TASK_FOR_PERSON_TEXT for r in OR.applies_to(c, "ops", active))


def _own_task(api, token, title="Pick the launch date"):
    r = api.post(
        "/api/v2/tasks", json={"owner": "ops", "title": title, "body": "Dates and venue."}, headers=headers(token)
    )
    assert r.status_code == 200, r.text
    return r.json()["task"]


def _hand_to_ben(api, token, task, **more):
    hdrs = {**headers(token), **more.pop("hdrs", {})}
    return api.post(
        f"/api/v2/tasks/{task['id']}/owner",
        json={"version": task["version"], "owner": "ben", "why": "Ben picks the date", **more},
        headers=hdrs,
    )


def test_a_bot_handing_its_own_task_to_a_person_is_refused_by_the_rule_with_nothing_written(
    api, block_task_creation_rule
):
    """A handoff is no way around the rule: the bot's own task handed to a person is checked as a task filed for them."""
    token = bot_token(api, "ops")
    task = _own_task(api, token)
    model = PlainDecide(noul=0.92, reason="It is the bot's own work")
    api.app.state.judge = model
    before = _snapshot(api)

    r = _hand_to_ben(api, token, task)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "ask_refused" and "the bot's own work" in r.json()["error"]["detail"]
    assert _snapshot(api) == before
    assert [call["label"] for call in model.calls] == [TCR.LABEL]
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "bot:ops"


def test_a_bot_handoff_that_passes_charges_the_persons_limit_and_a_persons_own_does_not(api, time_machine):
    time_machine.move_to(datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc), tick=False)
    token = bot_token(api, "ops")
    task = _own_task(api, token)
    api.app.state.judge = PlainDecide(noul=0.05)

    r = _hand_to_ben(api, token, task)
    assert r.status_code == 200, r.text
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "human:ben"
        assert limits.count(c, "person:ben", TCR.ACTION, 0) == 1

    # A person's hand-over is never checked or charged.
    mine = api.post("/api/v2/tasks", json={"owner": "ana", "title": "Book the venue"}, headers=headers("ana-test"))
    assert mine.status_code == 200, mine.text
    mine = mine.json()["task"]
    r = api.post(
        f"/api/v2/tasks/{mine['id']}/owner",
        json={"version": mine["version"], "owner": "ben", "why": "Ben books it"},
        headers=headers("ana-test"),
    )
    assert r.status_code == 200, r.text
    with api.app.state.store.read() as c:
        assert limits.count(c, "person:ben", TCR.ACTION, 0) == 1


def test_a_rule_edited_while_a_bot_hands_over_is_checked_again_at_its_new_version(api, block_task_creation_rule):
    token = bot_token(api, "ops")
    task = _own_task(api, token)
    calls = 0

    def flip_rule():
        nonlocal calls
        calls += 1
        if calls == 1:
            with api.app.state.store.transaction() as c:
                c.execute(
                    "UPDATE org_rules SET text=?, version=version+1 WHERE where_terms=?",
                    ("Refuse anything about launch dates.", OR.TASK_FOR_PERSON_ONLY),
                )

    model = PlainDecide(noul=lambda _s, _q: 0.1 if calls == 1 else 0.95, reason="About dates", before=flip_rule)
    api.app.state.judge = model

    r = _hand_to_ben(api, token, task)
    assert r.status_code == 422 and r.json()["error"]["code"] == "ask_refused", r.text
    assert len(model.calls) == 2
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "bot:ops"


def test_a_second_handoff_of_one_task_to_the_same_person_is_charged_again(api, time_machine):
    """Each hand-over is its own charge: a task handed back and handed over again cannot slip past the limit."""
    time_machine.move_to(datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc), tick=False)
    token = bot_token(api, "ops")
    task = _own_task(api, token)
    api.app.state.judge = PlainDecide(noul=0.05)
    assert _hand_to_ben(api, token, task).status_code == 200

    back = api.post(
        f"/api/v2/tasks/{task['id']}/owner", json={"owner": "ops", "why": "Over to you"}, headers=headers("ben-test")
    )
    assert back.status_code == 200, back.text
    again = _hand_to_ben(api, token, back.json()["task"])
    assert again.status_code == 200, again.text
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "human:ben"
        assert limits.count(c, "person:ben", TCR.ACTION, 0) == 2


def test_a_handoff_whose_request_is_edited_while_decide_reads_it_is_checked_again(api, block_task_creation_rule):
    token = bot_token(api, "ops")
    task = _own_task(api, token)
    with api.app.state.store.read() as c:
        request_id = H.task_request(c, task["id"])["id"]
    calls = 0

    def edit_request():
        nonlocal calls
        calls += 1
        if calls == 1:
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE messages SET body=? WHERE id=?", ("Just so you know, the date is set.", request_id))

    model = PlainDecide(noul=lambda _s, _q: 0.1 if calls == 1 else 0.95, reason="An FYI", before=edit_request)
    api.app.state.judge = model

    r = _hand_to_ben(api, token, task)
    assert r.status_code == 422 and r.json()["error"]["code"] == "ask_refused", r.text
    assert len(model.calls) == 2
    assert "the date is set" in model.calls[1]["state"]["evidence"][0]["quote"]
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "bot:ops"
        assert limits.count(c, "person:ben", TCR.ACTION, 0) == 0


def test_a_saved_handoff_retry_makes_no_decide_call_and_no_second_charge(api):
    token = bot_token(api, "ops")
    task = _own_task(api, token)
    model = PlainDecide(noul=0.05)
    api.app.state.judge = model
    hdrs = {"Idempotency-Key": "tc-handoff-1"}

    first = _hand_to_ben(api, token, task, hdrs=hdrs)
    assert first.status_code == 200, first.text
    # Ben hands it back, so a check made again would find the bot's own task to hand over and ask Decide.
    back = api.post(
        f"/api/v2/tasks/{task['id']}/owner", json={"owner": "ops", "why": "Over to you"}, headers=headers("ben-test")
    )
    assert back.status_code == 200, back.text
    retry = _hand_to_ben(api, token, task, hdrs=hdrs)
    assert retry.status_code == 200 and retry.json() == first.json(), retry.text
    assert len(model.calls) == 1
    with api.app.state.store.read() as c:
        assert limits.count(c, "person:ben", TCR.ACTION, 0) == 1


def test_a_handoff_agent_ops_makes_as_the_bot_itself_is_checked_by_the_rule(api, block_task_creation_rule):
    """`on_behalf_of` that resolves to the gated bot itself (Agent Ops with no requester to lend) is no way around it."""
    from backend.auth import Identity

    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('botops','ana')")
        c.execute(
            "INSERT OR IGNORE INTO agents(bot,harness,token_hash,created_at,created_by) VALUES(?,?,?,?,?)",
            ("botops", "test", "x-botops", H.now(), "human:ana"),
        )
    token = "bot-botops-test"
    api.app.state.auth.settings.test_identities[token] = Identity("bot:botops", "bot", agent="test")
    r = api.post(
        "/api/v2/tasks",
        json={"owner": "botops", "title": "Pick the launch date", "body": "Dates and venue."},
        headers=headers(token),
    )
    assert r.status_code == 200, r.text
    task = r.json()["task"]
    model = PlainDecide(noul=0.92, reason="It is the bot's own work")
    api.app.state.judge = model

    r = _hand_to_ben(api, token, task, on_behalf_of="turn")
    assert r.status_code == 422 and r.json()["error"]["code"] == "ask_refused", r.text
    assert [call["label"] for call in model.calls] == [TCR.LABEL]
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "bot:botops"


def test_send_anyway_on_a_held_bot_handoff_is_checked_by_the_task_creation_rule(api, block_task_creation_rule):
    token = bot_token(api, "ops")
    task = _own_task(api, token, title="Project Falcon launch")
    created = api.post(
        "/api/v2/rules",
        json={
            "kind": "internal",
            "text": "Never mention the secret launch codename.",
            "who": {"all_bots": True},
            "if_broken": "block",
        },
        headers=headers("ana-test"),
    )
    assert created.status_code == 200, created.text

    def rule_check_breaks(state, questions, label=None):
        noul = 0.95 if label and label.startswith("rule-check@") else 0.05
        return {
            "model": "jev-1.14",
            "usage": {"input_tokens": 100, "output_tokens": 10},
            "ms": 20,
            "answers": {qid: {"type": "noul", "noul": noul} for qid in questions},
        }

    api.app.state.judge = rule_check_breaks
    held = _hand_to_ben(api, token, task, why="Ben signs off on Falcon")
    assert held.status_code == 200 and held.json()["held"]["outcome"] == "blocked", held.text

    hold_id = held.json()["held"]["id"]
    nonce = api.get(f"/api/v2/rule-holds/{hold_id}", headers=headers("ana-test")).json()["nonce"]
    model = PlainDecide(noul=0.95, reason="Still the bot's own work")
    api.app.state.judge = model
    sent = api.post(f"/api/v2/rule-holds/{hold_id}/send", json={"nonce": nonce}, headers=headers("ana-test"))
    assert sent.status_code == 422 and sent.json()["error"]["code"] == "ask_refused", sent.text
    assert [call["label"] for call in model.calls] == [TCR.LABEL]
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["owner_id"] == "bot:ops"
        assert limits.count(c, "person:ben", TCR.ACTION, 0) == 0
