"""A Claude plan's week read on request: fixture computers and synthetic answers. No provider request, no `claude` run."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import agent_subscriptions, subscription_refresh as SR
from backend.tests.helpers.api import assign, get, headers, post, runner
from backend.tests.helpers.model_subscriptions import TOKEN, add, pick


def computer(api):
    """A computer that names its own login (as `beat({})` does) and can read a plan's week."""
    m = runner(api, label="Plan Mac")
    assign(api, m, "ops")
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": [
                "model_subscriptions_v1",
                "computer_logins_v1",
                SR.PLAN_CAPABILITY,
                agent_subscriptions.CAPABILITY,
            ],
            "readiness": {
                "schema_version": 1,
                "bots": {"ops": {"runtime": "claude", "ready": True}},
                "computer_profile": "own",
                "runtimes": {"claude": {"installed": True, "authenticated": "ready"}},
            },
            "profiles": [],
        },
        token=m["token"],
    )
    return m


def row(api, sid):
    return next(s for s in get(api, "model-subscriptions")["subscriptions"] if s["id"] == sid)


def reset_in(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def test_an_admin_reads_a_claude_plans_week_on_its_computer_and_it_becomes_the_plans_reading(api):
    sid = add(api)["id"]
    assert post(api, f"model-subscriptions/{sid}/usage-refresh", {}, expected=409)["error"]["code"] == "no_computer"
    m = computer(api)
    pick(api, "ops", "claude", person="human:ana")
    asked = post(api, f"model-subscriptions/{sid}/usage-refresh", {})
    assert asked["state"] == "requested"
    # The computer is told at once (a `runner` change), not left to its five-minute backup poll, after the read lapsed.
    with api.app.state.store.read() as c:
        told = c.execute(
            "SELECT subject_id FROM changes WHERE topic='runner' AND kind='subscription_refresh'"
        ).fetchall()
    assert m["runner_id"] in {r[0] for r in told}
    [read] = get(api, "runner-subscription-refreshes", m["token"])["refreshes"]
    assert read["subscription"] == sid and read["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}
    post(
        api,
        f"runner-subscription-refreshes/{read['id']}/report",
        {
            "profile": "",
            "runtime": "claude",
            "state": "succeeded",
            "subscription": sid,
            "plan": {"used_percent": 42, "resets_at": reset_in(3)},
        },
        token=m["token"],
    )
    listed = row(api, sid)
    assert listed["usage"]["window"] == "week" and listed["usage"]["used_pct"] == 42
    assert listed["usage_refresh"]["state"] == "succeeded"
    assert get(api, "runner-subscription-refreshes", m["token"])["refreshes"] == []


@pytest.mark.parametrize(
    ("notice", "used", "lifted"),
    [
        ("You've hit your weekly limit · resets Dec 1, 5am (UTC)", 4, True),
        ("You've hit your weekly limit · resets Dec 1, 5am (UTC)", 100, False),
        ("You've hit your session limit · resets 2:40am (UTC)", 4, False),  # a week says nothing of the 5 hours
    ],
    ids=["week-with-room", "week-still-full", "five-hour-hold"],
)
def test_a_week_read_after_a_weekly_limit_ends_the_hold_for_one_probe(api, notice, used, lifted):
    """TIDY, Nov 27: a plan held until Dec 1 had its week reset early; ↻ read it, and the hold stayed. A week read since
    the limit with room ends a weekly hold as Try now does: one probe turn, its window kept (`cut`)."""
    from backend import login_holds
    from backend.store import H

    sid = add(api)["id"]
    m = computer(api)
    pick(api, "ops", "claude", person="human:ana")
    login = login_holds.subscription_login(sid)
    with api.app.state.store.transaction() as c:
        login_holds.record(c, "", login, "claude", H.shift(H.now(), seconds=-60), error=notice)
        held = login_holds.get(c, "", login, "claude")["until"]
    post(api, f"model-subscriptions/{sid}/usage-refresh", {})
    [read] = get(api, "runner-subscription-refreshes", m["token"])["refreshes"]
    plan = {"used_percent": used, "resets_at": reset_in(6)}
    body = {"profile": "", "runtime": "claude", "state": "succeeded", "subscription": sid, "plan": plan}
    post(api, f"runner-subscription-refreshes/{read['id']}/report", body, token=m["token"])
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, "", login, "claude")
    if lifted:
        assert hold["until"] <= H.now() and hold["cut"] == held
    else:
        assert hold["until"] == held and not hold.get("cut")


def test_only_an_admin_asks_one_read_at_a_time_and_another_request_is_refused(api):
    sid = add(api)["id"]
    m = computer(api)
    pick(api, "ops", "claude", sid)
    refused = api.post(f"/api/v2/model-subscriptions/{sid}/usage-refresh", json={}, headers=headers("cara-test"))
    assert refused.status_code == 403
    first = post(api, f"model-subscriptions/{sid}/usage-refresh", {})
    # Within the cooldown, the same read answers again: no second request is queued.
    assert post(api, f"model-subscriptions/{sid}/usage-refresh", {})["requested_at"] == first["requested_at"]
    # A computer answers only the read it was asked, by its id.
    post(
        api,
        "runner-subscription-refreshes/not-the-request/report",
        {"profile": "", "runtime": "claude", "state": "failed", "subscription": sid},
        token=m["token"],
        expected=404,
    )


def test_a_read_whose_reset_is_not_within_a_week_is_refused(api):
    sid = add(api)["id"]
    m = computer(api)
    pick(api, "ops", "claude", sid)
    post(api, f"model-subscriptions/{sid}/usage-refresh", {})
    [read] = get(api, "runner-subscription-refreshes", m["token"])["refreshes"]
    for at in (reset_in(-1), reset_in(9)):
        post(
            api,
            f"runner-subscription-refreshes/{read['id']}/report",
            {
                "profile": "",
                "runtime": "claude",
                "state": "succeeded",
                "subscription": sid,
                "plan": {"used_percent": 42, "resets_at": at},
            },
            token=m["token"],
            expected=422,
        )


def agy_computer(api, *, label="Agy Mac", operator="ana", usage_cap=True, installed=True):
    """A computer enrolled for Antigravity plans, optionally with `antigravity_usage_v1`."""
    m = runner(api, operator=operator, label=label)
    caps = [
        "model_subscriptions_v1",
        "model_sign_out_v1",
        "model_connect_v1",
        "computer_logins_v1",
        agent_subscriptions.CAPABILITY,
        "antigravity_plan_v1",
        SR.AGY_ACP_CAPABILITY,
        *([SR.AGY_CAPABILITY] if usage_cap else []),
    ]
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": caps,
            "readiness": {
                "schema_version": 1,
                "bots": {},
                "computer_profile": "own",
                "runtimes": {"antigravity": {"installed": installed, "authenticated": "ready"}},
                "harnesses": {
                    "antigravity": {
                        "name": "Antigravity",
                        "runtime": "antigravity",
                        "installed": installed,
                        "version": "1.5.22" if installed else "",
                        "managed": installed,
                        "source": "tools" if installed else "",
                        "pinned": False,
                        "pin": "",
                        "authenticated": "ready",
                        "update_available": False,
                        "latest": "",
                        "wanted": False,
                        "state": "idle",
                        "detail": "",
                    }
                },
            },
            "profiles": [],
        },
        token=m["token"],
    )
    return m


def connect_agy_plan(api, runner_info):
    secret = '{"token":{"access_token":"ya29.synthetic-agy-usage-token","expiry":"2099-01-01T00:00:00Z"}}'
    login = post(api, "model-subscriptions/connect", {"kind": "antigravity_login"})
    done = post(api, f"runner-logins/{login['id']}/subscription", {"value": secret}, runner_info["token"])
    assert done["state"] == "done"
    with api.app.state.store.read() as c:
        found = c.execute(
            "SELECT id FROM model_subscriptions WHERE kind='antigravity_login' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return str(found["id"]), secret


def test_antigravity_refresh_overrides_stale_100_lifts_hold_and_works_without_assigned_bots(api):
    from backend import login_holds
    from backend.repositories import metadata, save_metadata
    from backend.store import H

    # Connect on an older runner without `antigravity_usage_v1`: it cannot read Antigravity usage on demand.
    old = agy_computer(api, label="Old Agy Mac", usage_cap=False)
    sid, secret = connect_agy_plan(api, old)
    assert post(api, f"model-subscriptions/{sid}/usage-refresh", {}, expected=409)["error"]["code"] == "offline"
    assert get(api, "runner-subscription-refreshes", old["token"])["refreshes"] == []

    # Upgrade to a capable owner computer — even with NO bots assigned to Antigravity (e.g. bots switched to ChatGPT),
    # the owner's own online computer can refresh their personal Antigravity plan.
    m = agy_computer(api, label="New Agy Mac", usage_cap=True)
    # Seed a stale 100% turn weekly reading with a future reset and an active weekly login hold.
    earlier = H.shift(H.now(), seconds=-600)
    stale_at = H.shift(H.now(), seconds=-300)
    login = login_holds.subscription_login(sid)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET created_at=?, credential_at=? WHERE id=?", (earlier, earlier, sid))
        save_metadata(
            c,
            SR.plan_key(sid),
            {
                "turn_weekly": {
                    "used_percent": 100.0,
                    "resets_at": reset_in(2),
                    "reported_at": stale_at,
                    "status": "rejected",
                    "origin": "subscription",
                    "subscription_id": sid,
                }
            },
        )
        login_holds.record(
            c,
            "",
            login,
            "antigravity",
            H.shift(H.now(), seconds=-60),
            error="You've hit your weekly limit · resets Dec 1, 5am (UTC)",
        )
        held_until = login_holds.get(c, "", login, "antigravity")["until"]
    assert row(api, sid)["usage"]["used_pct"] == 100.0

    # Ask for a fresh usage read on demand.
    asked = post(api, f"model-subscriptions/{sid}/usage-refresh", {})
    assert asked["state"] == "requested"
    [read] = get(api, "runner-subscription-refreshes", m["token"])["refreshes"]
    assert read["subscription"] == sid and read["runtime"] == "antigravity" and read["value"] == secret

    # Runner reports post-reset 0% weekly (with null resets_at, as `agy usage --json` returns 1970 right after reset)
    # and 5h window at 0%.
    post(
        api,
        f"runner-subscription-refreshes/{read['id']}/report",
        {
            "profile": "",
            "runtime": "antigravity",
            "state": "succeeded",
            "subscription": sid,
            "plan": {"used_percent": 0, "resets_at": None},
            "five_hour": {"used_percent": 0, "resets_at": None},
        },
        token=m["token"],
    )
    listed = row(api, sid)
    assert listed["usage"]["window"] == "week"
    assert listed["usage"]["used_pct"] == 0.0
    assert listed["usage"]["weekly_used_pct"] == 0.0
    assert listed["usage_refresh"]["state"] == "succeeded"

    # Weekly hold was cut short so a probe turn can run immediately, and schedule was updated for 3h normal polling.
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, "", login, "antigravity")
        sched = (metadata(c, SR.plan_key(sid)) or {}).get("schedule") or {}
    assert hold["until"] <= H.now() and hold["cut"] == held_until
    assert sched["failures"] == 0 and sched["read_at"] and sched["next_at"] > H.shift(H.now(), seconds=2 * 3600)

    # Next poll does not immediately enqueue another read.
    assert get(api, "runner-subscription-refreshes", m["token"])["refreshes"] == []


def test_antigravity_periodic_polling_schedule_blocked_reset_and_backoff(api):
    from backend.repositories import metadata, save_metadata
    from backend.store import H

    m = agy_computer(api, label="Poll Mac", usage_cap=True)
    sid, secret = connect_agy_plan(api, m)

    # 1. Never-read Antigravity plan triggers a scheduled read on the runner's poll.
    [first] = get(api, "runner-subscription-refreshes", m["token"])["refreshes"]
    assert first["subscription"] == sid and first["runtime"] == "antigravity" and first["value"] == secret

    # Report 100% used weekly -> schedule should pick the 30-minute blocked interval (not 3 hours).
    post(
        api,
        f"runner-subscription-refreshes/{first['id']}/report",
        {
            "profile": "",
            "runtime": "antigravity",
            "state": "succeeded",
            "subscription": sid,
            "plan": {"used_percent": 100, "resets_at": reset_in(2)},
        },
        token=m["token"],
    )
    with api.app.state.store.read() as c:
        sched = metadata(c, SR.plan_key(sid))["schedule"]
    assert H.shift(H.now(), seconds=20 * 60) < sched["next_at"] < H.shift(H.now(), seconds=40 * 60)
    assert get(api, "runner-subscription-refreshes", m["token"])["refreshes"] == []

    # 2. If resets_at has already passed since read_at (past cooldown), poll immediately schedules a fresh check.
    past_read = H.shift(H.now(), seconds=-600)
    past_reset = H.shift(H.now(), seconds=-120)
    with api.app.state.store.transaction() as c:
        val = metadata(c, SR.plan_key(sid))
        val["reading"]["resets_at"] = past_reset
        val["request"]["requested_at"] = past_read
        val["schedule"] = {"read_at": past_read, "next_at": H.shift(H.now(), seconds=7200), "failures": 0}
        save_metadata(c, SR.plan_key(sid), val)
    [after_reset] = get(api, "runner-subscription-refreshes", m["token"])["refreshes"]
    assert after_reset["subscription"] == sid and after_reset["id"] != first["id"]

    # 3. Failed read records backoff (5 min on first failure) and does not re-dispatch immediately.
    post(
        api,
        f"runner-subscription-refreshes/{after_reset['id']}/report",
        {"profile": "", "runtime": "antigravity", "state": "failed", "subscription": sid},
        token=m["token"],
    )
    with api.app.state.store.read() as c:
        sched = metadata(c, SR.plan_key(sid))["schedule"]
    assert sched["failures"] == 1
    assert H.shift(H.now(), seconds=200) < sched["next_at"] < H.shift(H.now(), seconds=400)
    # Even past cooldown, exponential backoff is honored instead of looping on reset_passed.
    with api.app.state.store.transaction() as c:
        val = metadata(c, SR.plan_key(sid))
        val["request"]["requested_at"] = H.shift(H.now(), seconds=-120)
        save_metadata(c, SR.plan_key(sid), val)
    assert get(api, "runner-subscription-refreshes", m["token"])["refreshes"] == []
