"""Spend limits (backend/usage_limits.py, docs/usage.md): a bot over a limit takes no new job and a run already going
finishes, the 80% notice comes once, raising the limit resumes the bot, and who may set one."""

import pytest

from backend import usage_limits
from backend.tests.helpers.api import as_member, assign, claim, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.usage_limits import finish, fleet, groups, paused, put, start

pytestmark = pytest.mark.usefixtures("inside_one_half_hour")


def test_a_bot_over_its_limit_takes_no_new_job_a_running_turn_finishes_and_raising_it_resumes(api):
    r = fleet(api)
    put(api, "usage/limits/ops", {"daily_usd": 1})
    first = start(api, r)
    post(api, "chat/ops", {"text": "And this one after."})  # waits while the first runs
    put(api, "usage/limits/ops", {"daily_usd": 0.5})  # tightened mid-run: the run is not touched
    finish(api, r, first, 500_000)  # $5 against a $0.50 limit
    assert claim(api, r) is None  # over the limit: nothing new starts
    assert paused(api)["state"] == "paused" and paused(api)["focus"] == "Paused: over its daily limit"
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT count(*) FROM jobs WHERE bot_id='ops' AND state='queued'").fetchone()[0] == 1
        )  # parked, not lost
    put(api, "usage/limits/ops", {"daily_usd": 50})
    assert claim(api, r) is not None  # raising the limit resumes it
    assert paused(api)["state"] != "paused"


def test_the_monthly_limit_and_the_company_default_block_too(api):
    r = fleet(api)
    put(api, "usage/limits", {"monthly_usd": 4})  # ops has no limit of its own
    first = start(api, r)
    finish(api, r, first, 500_000)
    post(api, "chat/ops", {"text": "More."})
    assert claim(api, r) is None
    shown = get(api, "usage/limits")["bots"]["ops"]
    assert shown["blocked"] == "monthly" and shown["source"]["monthly"] == "company" and shown["month_spent"] == 5
    put(api, "usage/limits/ops", {"monthly_usd": 100})  # its own limit wins over the default
    assert claim(api, r) is not None


def test_who_may_set_a_limit_and_what_the_default_keeps(api):
    # Subscription runs count unless the team turns that off.
    assert get(api, "usage/limits")["default"]["count_subscription"] is True  # never chosen
    assert (
        put(api, "usage/limits", {"daily_usd": 20, "count_subscription": False})["default"]["count_subscription"]
        is False
    )
    assert get(api, "usage/limits")["default"]["count_subscription"] is False  # a saved choice stays
    assert put(api, "usage/limits", {"daily_usd": 20})["default"]["count_subscription"] is False  # left out keeps it
    assert put(api, "usage/limits", {"count_subscription": True})["default"]["count_subscription"] is True
    # A computer cannot set or read limits.
    r = runner(api)
    assert api.get("/api/v2/usage/limits", headers=headers(r["token"])).status_code in (401, 403)
    assert api.put("/api/v2/usage/limits/ops", json={"daily_usd": 1}, headers=headers(r["token"])).status_code in (
        401,
        403,
    )
    put(api, "usage/limits", {"daily_usd": 3})
    put(api, "usage/pools/company", {"per_30m_usd": 10}, "ben-test")  # Ben is an administrator
    put(api, "usage/pools/groups/nope", {"per_30m_usd": 10}, expected=404)
    # Ben is an administrator: any bot, and the default.
    put(api, "usage/limits/ops", {"daily_usd": 30}, "ben-test")
    put(api, "usage/limits", {"daily_usd": 3}, "ben-test")
    as_member(api, "ben@acme.example")
    mine = get(api, "usage/limits", "ben-test")
    assert sorted(mine["bots"]) == ["cpo", "product-design"] and mine["may_edit_default"] is False
    assert mine["default"]["daily_usd"] == 3
    put(api, "usage/limits", {"daily_usd": 300}, "ben-test", expected=403)  # not the company's
    put(api, "usage/limits/ops", {"daily_usd": 1}, "ben-test", expected=403)  # not his bot
    put(api, "usage/limits/cpo", {"daily_usd": 5}, "ben-test", expected=403)  # above the company default
    put(api, "usage/limits/cpo", {"daily_usd": 2, "monthly_usd": 40}, "ben-test")  # below it; no default for monthly
    put(api, "usage/limits/cpo", {}, "ben-test")  # empty changes nothing
    assert get(api, "usage/limits", "ben-test")["bots"]["cpo"]["daily_usd"] == 2
    put(api, "usage/limits/cpo", {"daily_usd": None}, "ben-test")  # cleared, it follows the default
    assert get(api, "usage/limits", "ben-test")["bots"]["cpo"]["daily_usd"] == 3
    put(api, "usage/limits/cpo", {"daily_usd": 2}, "cara-test", expected=403)  # she sees it, does not run it
    put(api, "usage/limits/inbox", {"daily_usd": 2}, "cara-test", expected=404)  # Ana's private bot is not even there
    assert get(api, "usage/limits", "cara-test")["bots"] == {}
    for bad in ({"daily_usd": 0}, {"daily_usd": -1}, {"monthly_usd": 1e12}):
        put(api, "usage/limits/ops", bad, "ana-test", expected=422)
    # Only the owner and administrators set team and group limits.
    groups(api, "eng")
    put(api, "usage/pools/company", {"per_30m_usd": 100}, "ben-test", expected=403)
    put(api, "usage/pools/groups/eng", {"per_30m_usd": 1}, "ben-test", expected=403)
    assert get(api, "usage/limits", "ben-test")["pools"] is None
    assert get(api, "usage/limits")["pools"]["company"]["per_30m_usd"] == 10


def test_a_message_or_task_for_a_bot_over_its_limit_is_saved_and_the_sender_is_told_why_it_waits(api):
    from backend.tests.helpers.mcp import call

    r = fleet(api)
    put(api, "usage/limits/ops", {"daily_usd": 1})
    finish(api, r, start(api, r), 500_000)  # $5 against a $1 limit
    err, sent = call(api, "tico_message_send", {"to": "ops", "text": "Check the Acme invoice."})
    assert not err and sent["id"]  # saved: it runs once the limit allows
    assert sent["warning"] == (
        "ops is over its daily limit ($5.00 of $1.00); it starts again at 00:00 UTC or when a person raises the limit."
    )
    err, made = call(
        api, "tico_task_create", {"owner": "ops", "title": "Review the Acme invoice", "message": "Please."}
    )
    assert not err and made["task"]["id"] and "over its daily limit" in made["warning"]
    assert paused(api)["limit"] == {**paused(api)["limit"], "period": "daily", "spent": 5, "limit": 1}
    put(api, "usage/limits/ops", {"daily_usd": 50})
    err, sent = call(api, "tico_message_send", {"to": "ops", "text": "And this."})
    assert not err and "warning" not in sent


def test_a_group_or_team_limit_holds_every_bot_it_covers_and_an_hourly_limit_set_before_counts_the_hour(api):
    from datetime import datetime
    from backend import usage_limits
    from backend.tests.helpers.mcp import call

    r = fleet(api)
    groups(api, "product")  # ops is in Product, under Engineering
    put(api, "usage/pools/groups/eng", {"daily_usd": 1})
    finish(api, r, start(api, r), 500_000)  # $5 against the group's $1
    post(api, "chat/ops", {"text": "More."})
    assert claim(api, r) is None  # the parent group's limit holds it
    assert paused(api)["focus"] == "Paused: the Engineering group is over its daily limit"
    assert "spent" not in paused(api)["limit"]  # the group's total is not every reader's
    err, sent = call(api, "tico_message_send", {"to": "ops", "text": "Check the Acme invoice."})
    assert not err and "the Engineering group is over its daily limit" in sent["warning"]
    pools = get(api, "usage/limits")["pools"]
    assert pools["groups"]["eng"]["day_spent"] == 5 and pools["groups"]["eng"]["blocked"] == "daily"
    put(api, "usage/pools/groups/eng", {"daily_usd": None})  # nothing left removes it
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM budget_nodes WHERE team_id='eng'").fetchone()[0] == 0
    put(api, "usage/pools/company", {"weekly_usd": 4})
    assert claim(api, r) is None  # the whole team's week is spent too
    assert paused(api)["focus"] == "Paused: the team is over its weekly limit"
    put(api, "usage/pools/company", {"weekly_usd": 400})
    assert claim(api, r) is not None
    with api.app.state.store.transaction() as c:  # an hour limit set before the half hour
        usage_limits.save_own(c, "ops", {**usage_limits.own(c, "ops"), "hourly_usd": 1}, None)
    with api.app.state.store.read() as c:
        started = c.execute("SELECT min(created_at) FROM attempts WHERE bot_id='ops'").fetchone()[0]
        at = datetime.fromisoformat(started[:19]).replace(tzinfo=usage_limits.timezone.utc)
        assert usage_limits.blocked(c, "ops", at=at) == "hourly"  # the run's own hour
        assert usage_limits.blocked(c, "ops", at=at + usage_limits.timedelta(hours=1)) is None


def _jobs(api, bot="ops"):
    with api.app.state.store.read() as c:
        return [
            dict(row)
            for row in c.execute(
                """SELECT j.id, j.message_id, j.state, j.held, m.sender_id, m.refs,
                      json_extract(m.refs,'$.caused_by') AS caused_by
               FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id=?""",
                (bot,),
            )
        ]


def turn_wake(c, task_id):
    """The message of the queued run a new task's turn woke its owner bot with."""
    return c.execute(
        "SELECT j.message_id FROM jobs j JOIN messages m ON m.id=j.message_id "
        "WHERE j.state='queued' AND m.wake_key LIKE ? || ':%'",
        (task_id,),
    ).fetchone()[0]


def test_clearing_the_automatic_queue_keeps_people_running_work_and_tasks(api):
    from backend.store import H
    from backend.tests.helpers.threads_runner import make_thread, say

    r = fleet(api)
    groups(api, "product")  # ops is in Product, under Engineering
    running = start(api, r)
    post(api, "chat/ops", {"text": "Please keep this."})
    thread = make_thread(api, title="Review notes", members=["bot:ops"])
    carried = say(api, thread, "@ops please check this too")
    post(api, "tasks", {"title": "Review the patch", "body": "Look at the patch.", "owner": "bot:ops"})  # Ana's turn
    with api.app.state.store.transaction() as c:
        # A task Tico made on its own: its turn is the automatic wake.
        task = H.task_create(c, H.TICO_ACTOR, "Refresh the export", "Refresh it.", H.bot_actor("ops"), lint=False)
        row = H.task(c, task["id"])
        before = (row["status"], row["stage_id"], row["owner_id"])
        automatic = {"id": turn_wake(c, task["id"])}
    post(api, "usage/queues/purge", {"scope": "group:missing"}, expected=404)
    result = post(api, "usage/queues/purge", {"scope": "group:eng"})
    jobs = _jobs(api)
    assert result["scope"] == "group:eng" and result["cancelled"] >= 1
    assert result["kept_people"] >= 1 and result["still_running"] >= 1
    assert any(j["state"] == "queued" and str(j["sender_id"]).startswith("human:") for j in jobs)
    assert any(j["state"] == "queued" and j["caused_by"] == "human:ana" for j in jobs)
    assert any(j["state"] == "queued" and H._json(j["refs"], {}).get("carries") == carried["id"] for j in jobs)
    assert next(j for j in jobs if j["message_id"] == automatic["id"])["state"] == "canceled"
    assert all(j["state"] != "queued" or H.in_person_name(j) or j["caused_by"] == "human:ana" for j in jobs)
    with api.app.state.store.read() as c:
        row = H.task(c, task["id"])
        assert (row["status"], row["stage_id"], row["owner_id"]) == before
        assert c.execute("SELECT state FROM attempts WHERE id=?", (running["id"],)).fetchone()[0] in (
            "leased",
            "running",
        )
    again = post(api, "usage/queues/purge", {"scope": "company"}, "ben-test")  # administrators may clear too
    assert again["cancelled"] == 0
    post(api, "usage/queues/purge", {}, r["token"], expected=403)
    post(api, "usage/queues/purge", {}, running["token"], expected=403)
    as_member(api, "ben@acme.example")
    post(api, "usage/queues/purge", {"scope": "company"}, "ben-test", expected=403)


def test_clearing_a_group_leaves_other_groups_and_clears_held_jobs(api):
    from backend.store import H

    r = fleet(api)
    assign(api, r, "finance")
    ready(api, r, ["ops", "finance"])
    groups(api, "product")
    messages = {}
    for bot in ("ops", "finance"):
        with api.app.state.store.transaction() as c:
            task = H.task_create(c, H.TICO_ACTOR, "Review for " + bot, "Check it.", H.bot_actor(bot), lint=False)
            messages[bot] = turn_wake(c, task["id"])
            c.execute("UPDATE jobs SET held=1 WHERE message_id=?", (messages[bot],))
    result = post(api, "usage/queues/purge", {"scope": "group:eng"})
    assert result["cancelled"] == 1
    ours = next(j for j in _jobs(api) if j["message_id"] == messages["ops"])
    theirs = next(j for j in _jobs(api, "finance") if j["message_id"] == messages["finance"])
    assert (ours["state"], ours["held"]) == ("canceled", 0)
    assert (theirs["state"], theirs["held"]) == ("queued", 1)
    result = post(api, "usage/queues/purge", {})  # the default covers the whole team
    assert result["scope"] == "company" and result["cancelled"] == 1
    assert next(j for j in _jobs(api, "finance") if j["message_id"] == messages["finance"])["state"] == "canceled"
    assert post(api, "usage/queues/purge", {})["cancelled"] == 0


def test_a_hold_counts_live_runs_once_even_when_claims_repeat(api, monkeypatch, caplog):
    from backend import usage_limits

    r = fleet(api)
    finish(api, r, start(api, r), 500_000)
    put(api, "usage/limits/ops", {"daily_usd": 1})
    monkeypatch.setattr(usage_limits, "LOGGED", set())
    caplog.clear()
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO attempts(id, bot_id, created_at, state) VALUES(?, ?, ?, ?)",
            [
                ("live-lease", "cpo", "2026-10-15T12:00:00Z", "leased"),
                ("live-run", "product-design", "2026-10-15T12:00:00Z", "running"),
            ],
        )
        mine = usage_limits.own(c, "ops")
        queries = []
        c.set_trace_callback(queries.append)
        try:
            assert usage_limits.blocked(c, "ops", mine=mine) == "daily"
            assert usage_limits.blocked(c, "ops", mine=mine) == "daily"
        finally:
            c.set_trace_callback(None)
    logs = [r for r in caplog.records if r.name == "backend.usage_limits"]
    assert len(logs) == 1 and logs[0].args[-3:] == (5, 1, 2)
    assert len([q for q in queries if "SELECT count(*) FROM attempts WHERE state" in q]) == 1


def test_one_read_of_every_window_reads_what_each_window_reads_alone(api):
    """usage_limits.prime_spent fills the windows' spend from one scan; each must equal by_bot's own read of it: runs on
    a window's edges, an unpriced run record from before usage facts, and subscription runs counted or not."""
    from datetime import datetime, timezone

    from backend import usage_limits as U

    at = datetime(2026, 11, 18, 15, 10, tzinfo=timezone.utc)
    facts = [  # (bot, started_at, nanodollars, billing)
        ("ops", "2026-11-18T15:00:00", 1_000_000_000, "api"),  # the half hour's first instant
        ("ops", "2026-11-18T14:59:59.999999", 2_000_000_000, "api"),  # the hour before it, same day
        ("ops", "2026-11-18T00:00:00", 3_000_000_000, "subscription"),  # the day's start
        ("ops", "2026-11-16T00:00:00", 4_000_000_000, "api"),  # Monday: this week
        ("ops", "2026-11-15T23:59:59", 5_000_000_000, "api"),  # Sunday: last week, this month
        ("ops", "2026-10-31T23:59:59", 6_000_000_000, "api"),  # last month
        ("qa", "2026-10-31T23:59:59", 7_000_000_000, "api"),  # last month only: in no window
        ("dev", "2026-11-01T00:00:00", None, "api"),  # unpriced, on the month's first instant
    ]
    with api.app.state.store.transaction() as c:
        for k, (bot, started, cost, billing) in enumerate(facts):
            c.execute(
                "INSERT INTO usage_facts(source,run_id,bot_id,billing,cost_nano,started_at,metered_at,created_at) "
                "VALUES('estimate',?,?,?,?,?,?,?)",
                (f"parity-{k}", bot, billing, cost, started, started, started),
            )
        c.execute(  # a run record with no usage facts, as runs before them have
            "INSERT INTO attempts(id,bot_id,created_at,settled_at,state,lane,est_cost_usd,billing) "
            "VALUES('parity-old','dev','2026-11-18T15:20:00','2026-11-18T15:25:00','completed','main',0.5,'api')"
        )
    windows = [U.bounds(at)[name][1:] for name, _ in U.PERIODS]
    with api.app.state.store.read_transaction() as c:
        for subscription in (True, False):
            primed = U.Default(U.company(c))
            U.prime_spent(c, windows, subscription, primed)
            for start, end in windows:
                assert U.by_bot(c, start, end, subscription, primed) == U.by_bot(c, start, end, subscription), (
                    start,
                    end,
                    subscription,
                )
            assert U.by_bot(c, *windows[0], subscription, primed) == {"ops": 1.0, "dev": 0.5}
            month = U.by_bot(c, *windows[4], subscription, primed)
            assert month == {"ops": 15.0 if subscription else 12.0, "dev": 0.5}  # qa ran in no window


def test_a_finished_run_reads_every_bots_spend_once_and_each_limit_still_warns(api):
    """after_run, under a completion's write lock: one read of every bot's runs for all the windows a pool caps, one of
    this bot's own for the others, and the bot's, the default's, a group's and the team's limits each tell once."""
    from datetime import datetime, timezone

    from backend import usage_limits as U

    at = datetime(2026, 11, 18, 15, 10, tzinfo=timezone.utc)
    groups(api, "product")
    put(api, "usage/limits/ops", {"per_30m_usd": 2, "weekly_usd": 5})
    put(api, "usage/limits", {"monthly_usd": 10})  # ops has none of its own
    put(api, "usage/pools/company", {"per_30m_usd": 4, "daily_usd": 1000})
    put(api, "usage/pools/groups/eng", {"daily_usd": 5, "weekly_usd": 1000})
    facts = [
        ("ops", "2026-11-18T15:00:00", 2),  # this half hour, its first instant
        ("finance", "2026-11-18T15:05:00", 1.5),  # another bot, in the team's sum only
        ("ops", "2026-11-18T00:00:00", 2),  # this day
        ("ops", "2026-11-16T00:00:00", 0.5),  # this week
        ("ops", "2026-11-02T00:00:00", 6),  # this month
        ("ops", "2026-10-31T23:59:59", 500),  # in no window
    ]
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM usage_alerts")
        for k, (bot, started, usd) in enumerate(facts):
            c.execute(
                "INSERT INTO usage_facts(source,run_id,bot_id,billing,cost_nano,started_at,metered_at,created_at) "
                "VALUES('estimate',?,?,'api',?,?,?,?)",
                (f"after-{k}", bot, int(usd * 1_000_000_000), started, started, started),
            )
        seen = []
        c.set_trace_callback(recorder(seen))
        try:
            with measuring(seen):
                U.after_run(c, "ops", at=at)
        finally:
            c.set_trace_callback(None)
        scans = [sql for sql in seen if "FROM usage_facts f WHERE f.source='estimate'" in sql and "GROUP BY bot" in sql]
        assert len(scans) == 2 and len([sql for sql in scans if "WHERE bot IN (" in sql]) == 1, scans
        when = U.bounds(at)
        told = {tuple(row) for row in c.execute("SELECT bot,period,level FROM usage_alerts")}
        assert told == {
            ("ops", when["per_30m"][0] + ":2", 80),
            ("ops", when["per_30m"][0] + ":2", 100),
            ("ops", when["weekly"][0] + ":5", 80),  # $4.50 of $5
            ("ops", when["monthly"][0] + ":10", 80),  # the company default: $10.50 of $10
            ("ops", when["monthly"][0] + ":10", 100),
            ("@company", when["per_30m"][0] + ":4", 80),  # $3.50 of $4, with finance's
            ("@group:eng", when["daily"][0] + ":5", 80),  # $4 of $5, from the group nested in it
        }
        notices = c.execute("SELECT count(*) FROM messages").fetchone()[0]
        U.after_run(c, "ops", at=at)
        assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == notices


@pytest.mark.parametrize(
    "ask",
    [
        lambda api: get(api, "usage/limits")["pools"]["groups"]["product"]["parent"] == "eng",
        lambda api: get(api, "limits?scope=team:product")["scope"]["label"] == "Product",
        lambda api: (
            api.patch(
                "/api/v2/limits",
                json={"target": "decide_monthly", "amount_usd": 90, "scope": "team:product"},
                headers=headers(),
            ).json()["scope"]["label"]
            == "Product"
        ),
        lambda api: (
            put(api, "usage/pools/groups/product", {"daily_usd": 9}, expected=422)["error"]["detail"]
            == "Over the Engineering group: its limit is $5, so a group's limit can be lower, not higher"
        ),
        lambda api: post(api, "usage/queues/purge", {"scope": "group:eng"})["scope"] == "group:eng",
    ],
    ids=["usage page", "limits page", "change a team's limit", "set a group's limit", "clear a group's queue"],
)
def test_a_request_that_only_reads_the_groups_does_not_copy_them(api, monkeypatch, ask):
    groups(api, "product")
    put(api, "usage/pools/groups/eng", {"daily_usd": 5})
    copies = []
    monkeypatch.setattr(usage_limits, "deepcopy", lambda value: copies.append(value) or dict(value))
    assert ask(api)
    assert copies == []
