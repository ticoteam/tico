"""Held agent payers expose the reset and the person who can help through Health."""

import pytest

from backend import agent_subscriptions, execution, login_holds, readiness, start_places
from backend import bot_settings as BS
from backend import model_subscriptions as MS
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import claim, get, post, restrict, unrelated_task_managers
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import OTHER, add, company, machine, on, pick
from backend.tests.helpers.task_lanes import RUNNER_CAPABILITIES

UNTIL = "2999-11-22T09:00:00.000000Z"
MODEL = "claude-sonnet-5-5"


def hold(api, sid, until=UNTIL):
    with api.app.state.store.transaction() as c:
        login_holds._save(
            c,
            {
                "runner_id": "",
                "profile": login_holds.subscription_login(sid),
                "runtime": "claude",
                "until": until,
                "since": H.now(),
                "error": "You've hit your weekly limit · resets Nov 22, 9am (UTC)",
            },
        )


def plans(api, *, pool=False, second=False, signed_in=False, other_owner="ana-test", capacity=False):
    setup(api)
    company(api)
    on(api, "ops", "claude", MODEL)
    box = machine(api, signed_in=signed_in)
    first = add(api, name="Primary plan")["id"]
    other = add(api, secret=OTHER, name="Spare plan", token=other_owner)["id"] if second else None
    pick(api, "ops", "claude", None if pool else first, person="ana" if pool else None)
    if capacity:
        with api.app.state.store.transaction() as c:
            login_holds.record(c, "", login_holds.subscription_login(first), "claude", H.now(), error="overloaded")
    else:
        hold(api, first)
    post(api, "chat/ops", {"text": "Check the account."})
    return box, first, other


def checks(api, token="ana-test"):
    return {row["id"]: row for row in get(api, "health", token)["checks"]}


def wait(api, token="ana-test"):
    [item] = checks(api, token)["paid_by_wait"]["items"]
    return item


def test_a_held_exact_pick_names_its_reset_and_links_to_providers(api):
    box, _, _ = plans(api, second=True)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE runner_id=? AND bot<>'ops'", (box["runner_id"],))
    assert claim(api, box) is None
    item = wait(api)
    assert "Primary plan: next reset" in item["text"] and "Ana or an admin" in item["text"]
    assert [fix["href"] for fix in item["fixes"]] == ["#/settings/providers"]
    assert "computer_signin" not in checks(api)
    with api.app.state.store.read() as c:
        verdict = readiness.can_run(c, "ops", "claude")
    assert verdict["can_run"] is False and not verdict.get("sign_in")
    assert verdict["link"] == "#/settings/providers"


@pytest.mark.parametrize("via_assistant", [False, True])
def test_health_issues_lists_payer_waits_and_losses(api, via_assistant):
    plans(api)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bots SET display_name='' WHERE id='ops'")
        c.execute("UPDATE bots SET state='archived' WHERE id='finance'")
        for bot in ("cpo", "finance", "deleted-bot"):
            H.event(c, H.TICO_ACTOR, "agent_subscription.provider_removed", bot, {"runtime": "claude"})
        name = H.resolve_bot(c, "cpo")["display_name"]
    token = "ana-test"
    if via_assistant:
        token = "ana-assistant"
        store.settings.test_identities[token] = Identity("human:ana", "owner", "ana@acme.example", via="assistant")

    body = get(api, "health/issues", token)
    [held] = [row for row in body["issues"] if row["kind"] == "paid_by_wait"]
    [lost] = [row for row in body["issues"] if row["kind"] == "paid_by_unset"]
    assert (held["bot"], held["name"], held["severity"]) == ("ops", "ops", "medium")
    assert "next reset" in held["text"] and held["fix"].endswith("#/settings/providers")
    assert (lost["bot"], lost["name"], lost["severity"]) == ("cpo", name, "medium")
    assert lost["fix"].endswith("#/bot/cpo/settings")
    assert body["counts"]["medium"] == sum(row["severity"] == "medium" for row in body["issues"])
    if via_assistant:
        assert body["actor"] == "human:ana" and isinstance(body["bots"], list)
    else:
        assert isinstance(body["bots"], int)


def test_a_held_plan_stays_queued_until_its_hold_is_cleared(api):
    box, sid, _ = plans(api)
    assert claim(api, box) is None
    with api.app.state.store.transaction() as c:
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops'").fetchone()[0] == "queued"
        login_holds.try_now(c, "", login_holds.subscription_login(sid), "claude")
    assert claim(api, box)["attempt_credential"]["id"] == sid


def test_a_provider_capacity_hold_reports_busy_in_health(api):
    box, _, _ = plans(api, capacity=True)
    assert claim(api, box) is None
    assert "Primary plan: busy until" in wait(api)["text"]


def test_a_pool_does_not_run_on_another_owners_available_plan(api):
    box, _, _ = plans(api, pool=True, second=True, other_owner="ben-test")
    assert claim(api, box) is None
    assert "Ana's pool: next reset" in wait(api)["text"]


def test_a_held_pick_waits_even_with_a_local_login(api):
    box, _, _ = plans(api, signed_in=True)
    assert claim(api, box) is None
    assert "Primary plan: next reset" in wait(api)["text"]


def test_a_held_pool_reports_the_earliest_reset(api):
    box, _, other = plans(api, pool=True, second=True)
    earliest = H.shift(H.now(), seconds=600)
    hold(api, other, earliest)
    assert claim(api, box) is None
    with api.app.state.store.read() as c:
        payer = agent_subscriptions.resolve(c, "ops", "claude", MODEL)
    assert payer and payer.until == H.parse_ts(earliest)
    assert "Ana's pool: next reset" in wait(api)["text"]


def test_a_paid_by_wait_is_explained_as_a_reset(api):
    box, _, _ = plans(api)
    assert claim(api, box) is None
    assert "next reset" in wait(api)["text"]
    assert "sign in" not in wait(api)["text"].lower()


def test_a_pool_uses_a_reconnected_plan_without_waiting_for_the_held_one(api):
    box, _, other = plans(api, pool=True, second=True)
    with api.app.state.store.transaction() as c:
        MS._status(c, other, "needs_reconnect", "Token expired")
    assert claim(api, box) is None
    assert "next reset" in wait(api)["text"]
    post(api, f"model-subscriptions/{other}", {"secret": OTHER, "confirm": True})
    assert claim(api, box)["attempt_credential"]["id"] == other


def test_a_member_cannot_see_paid_by_waits_for_an_agent_they_cannot_read(api):
    plans(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ana' WHERE bot='ops'")
        unrelated_task_managers(c, "ops")
        restrict(c, "ops", people=["ana"])
    assert "paid_by_wait" in checks(api)
    assert "paid_by_wait" not in checks(api, "cara-test")


def test_a_held_plan_holds_a_persons_message_that_the_person_lane_would_start(api):
    """At its turn limit with only a task running, a person's message may take the bot's person lane, but never past
    its Paid by plan: while the plan is held the message stays queued, and it starts once the hold clears."""
    setup(api)
    company(api)
    on(api, "ops", "claude", MODEL)
    with api.app.state.store.transaction() as c:
        BS.write(c, "ops", {**BS.read(c, "ops"), "session": "task", "turns_at_once": 1})
    box = machine(api, caps=("model_subscriptions_v1", agent_subscriptions.CAPABILITY, *RUNNER_CAPABILITIES))
    sid = add(api, name="Primary plan")["id"]
    pick(api, "ops", "claude", sid)
    post(api, "tasks", {"owner": "ops", "title": "Count", "body": "Please count the March numbers."})
    task = claim(api, box)
    post(api, f"attempts/{task['id']}/started", {"thread_id": "t"}, box["token"])
    hold(api, sid)
    chat = post(api, "chat/ops", {"text": "Check the account."})
    assert claim(api, box) is None
    with api.app.state.store.transaction() as c:
        queued = execution.queued_reasons(c, api.app.state.store.settings, box["runner_id"], "ops")
        assert [(job["message_id"], why) for job, why in queued] == [(chat["id"], "payer_wait")]
        assert start_places.at_turn_limit(c, "ops") and not start_places.at_turn_limit(c, "ops", person=True)
        login_holds.try_now(c, "", login_holds.subscription_login(sid), "claude")
    turn = claim(api, box)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT message_id FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0] == chat["id"]
