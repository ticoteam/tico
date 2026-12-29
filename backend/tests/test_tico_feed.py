"""Tico's chat feed (GET /api/v2/assistant/feed, backend/tico_feed.py): housekeeping a person never asked for stays
silent, a day's first three finished tasks keep their own line while the rest are counted in one group, notices with no
chat of their own reach only their person, and a spending hold they can lift is a blocker while it holds, its notice
then folding in with the day's others."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import events, personal_tokens, tico_feed, usage_limits
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, post
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.usage_limits import finish, fleet, start
from backend.tests.helpers.usage_limits import put as put_limit

ANA, CARA = "human:ana", "human:cara"


def needs_rows(api, person):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT COUNT(*) FROM changes WHERE topic='needs' AND kind='notice' AND subject_id=?", (person,)
        ).fetchone()[0]


def asked(api, title, done_at, owner="ops", token="ana-test", **extra):
    """A task the token's person asked `owner` for, finished at `done_at`: its id."""
    made = post(api, "tasks", {"owner": owner, "title": title, "body": "Please.", **extra}, token=token)
    task = made.get("task", made)  # a person's own task comes back with its first message
    post(api, f"tasks/{task['id']}/done", {"version": task["version"]}, token=token)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET done_at=? WHERE id=?", (done_at, task["id"]))
    return task["id"]


def stamp(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


NOW = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)


def feed_of(api, person, tz="UTC", days=14):
    """The feed as `person` reads it at NOW."""
    with api.app.state.store.read() as c:
        return tico_feed.feed(c, api.app.state.auth, Identity(person, "human"), days, tz, now=NOW)


def test_a_days_first_three_get_lines_the_rest_one_counted_group_and_housekeeping_none(api):
    midnight = datetime(2026, 11, 30, tzinfo=timezone.utc)
    today = [asked(api, f"Report {i}", stamp(midnight + timedelta(minutes=i + 1))) for i in range(6)]
    routine = asked(api, "Nightly sweep", stamp(midnight + timedelta(minutes=10)))
    dream = asked(api, "Tidy the instructions", stamp(midnight + timedelta(minutes=11)), labels=["dream"])
    asked(api, "My own errand", stamp(midnight + timedelta(minutes=12)), owner="ana")
    yesterday = asked(api, "Old report", stamp(midnight - timedelta(hours=2)))
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET routine=1 WHERE id=?", (routine,))
    answer = feed_of(api, ANA)
    assert conforms(answer, {"$ref": "#/components/schemas/TicoFeed"}, get(api, "openapi.json")) is None
    first, second = answer["days"]
    assert first["day"] == "2026-11-30" and second["day"] == "2026-11-29"
    assert [t["id"] for t in first["mine"]] == today[:3], "the day's first three, in the order they finished"
    assert first["done"]["count"] == 3 and [t["id"] for t in first["done"]["tasks"]] == today[3:]
    assert first["done"]["at"] == first["done"]["tasks"][-1]["done_at"]
    assert [t["id"] for t in second["mine"]] == [yesterday] and second["done"] is None
    shown = str(answer)
    assert routine not in shown and dream not in shown, "housekeeping is silent"
    assert "My own errand" not in shown, "what the person did themselves is not news to them"
    # Ben asked for none of it: his chat has none of it.
    assert feed_of(api, "human:ben")["days"] == []


def test_a_day_starts_at_midnight_where_the_person_is(api):
    task = asked(api, "Late report", "2026-11-30T03:00:00.000000Z")  # still the evening before in Los Angeles
    utc, west = feed_of(api, ANA, days=3), feed_of(api, ANA, "America/Los_Angeles", days=3)
    assert [(d["day"], d["mine"][0]["id"]) for d in utc["days"]] == [("2026-11-30", task)]
    assert [(d["day"], d["mine"][0]["id"]) for d in west["days"]] == [("2026-11-29", task)]
    assert get(api, "assistant/feed?tz=Mars/Base", "ana-test", expected=422)["error"]["code"] == "validation"


def notice_rooms(api, person, cursor):
    """The rooms of the `threads` activity events `person`'s stream is sent after `cursor` that are notice rooms."""
    with api.app.state.store.read() as c:
        sent, _, _, _ = events.read(c, api.app.state.auth, Identity(person, "human"), cursor, topics=("threads",))
    return [
        d["thread_id"]
        for _, _, d in sent
        if d.get("kind") == "activity" and (d.get("thread") or {}).get("kind") == "notice"
    ]


@pytest.mark.usefixtures("inside_one_half_hour")  # a day ends on a half hour: read the notices on the day they came
def test_notices_reach_only_their_person_and_count_by_day(api):
    with api.app.state.store.read() as c:
        cursor = events.latest(c)
    with api.app.state.store.transaction() as c:
        for i in range(3):
            H.notice(c, H.TICO_ACTOR, ANA, f"GitHub disconnected {i}")
    [day] = get(api, "assistant/feed", "ana-test")["days"]
    assert day["notices"]["count"] == 3 and [n["line"] for n in day["notices"]["items"]][-1] == "GitHub disconnected 2"
    assert day["notices"]["at"] == day["notices"]["items"][-1]["at"]
    assert get(api, "assistant/feed", "cara-test")["days"] == [], "a notice is its person's alone"
    # Her open chat hears of them on its notice room's `threads` row (web/src/tico/feed.ts), never as a `needs` row:
    # a notice is no Needs-you item, so no list of hers is built again for one.
    assert needs_rows(api, ANA) == 0
    assert len(set(notice_rooms(api, ANA, cursor))) == 1 and notice_rooms(api, CARA, cursor) == []


def test_the_whole_window_is_read_in_the_same_few_statements_however_many_days_have_rows(api):
    """Each day's finished tasks and notices come from one read of the window and their read checks from one batch:
    a busy fortnight costs what a quiet one does, not a few statements a day and a few more a notice."""
    store = api.app.state.store

    def busy(days):
        for back in days:
            at = NOW - timedelta(days=back, hours=1)
            for i in range(5):
                asked(api, f"Report {back}.{i}", stamp(at + timedelta(minutes=i)))
            with store.transaction() as c:
                for i in range(4):
                    note = H.notice(c, H.TICO_ACTOR, ANA, f"GitHub disconnected {back}.{i}")
                    c.execute(
                        "UPDATE messages SET created_at=? WHERE id=?", (stamp(at + timedelta(minutes=i)), note["id"])
                    )

    def statements():
        ran = []
        with store.read_transaction() as c:
            c.set_trace_callback(ran.append)
            try:
                answer = tico_feed.feed(c, api.app.state.auth, Identity(ANA, "human"), 14, "UTC", now=NOW)
            finally:
                c.set_trace_callback(None)
        return answer, len(ran)

    busy([0, 1])
    quiet, few = statements()
    busy(range(2, 12))
    full, many = statements()
    assert len(quiet["days"]) == 2 and len(full["days"]) == 12
    assert all(d["done"]["count"] == 2 and len(d["mine"]) == 3 and d["notices"]["count"] == 4 for d in full["days"])
    assert many <= few, f"{few} statements for two days, {many} for twelve"


def test_a_person_reads_their_own_feed_with_a_session_or_personal_api_token(api):
    api.app.state.store.settings.test_identities["ana-via-test"] = Identity(ANA, "owner", via="assistant")
    assert get(api, "assistant/feed", "ana-via-test", expected=403)["error"]["code"] == "forbidden"
    with api.app.state.store.transaction() as c:
        token = personal_tokens.mint(c, "ana", "Laptop", 30, ANA)["token"]
    assert get(api, "assistant/feed", token) == get(api, "assistant/feed", "ana-test")
    service = post(api, "service-keys", {"label": "Billing job"})["key"]
    for path in ("assistant/feed", "me/assistant"):
        assert get(api, path, service, expected=403)["error"]["code"] == "forbidden"


@pytest.mark.usefixtures("inside_one_half_hour")
def test_a_notice_naming_a_task_the_person_may_not_read_is_neither_shown_nor_counted(api):
    private = post(api, "tasks", {"owner": "ops", "title": "Payroll review", "body": "Please.", "private": True})
    with api.app.state.store.transaction() as c:
        H.notice(c, H.TICO_ACTOR, CARA, "Payroll review is stuck", refs={"task": private["id"]})
        H.notice(c, H.TICO_ACTOR, CARA, "GitHub disconnected")
        assert not H.task_private_readable(c, CARA, H.task(c, private["id"]))
    [day] = get(api, "assistant/feed", "cara-test")["days"]
    assert day["notices"]["count"] == 1 and [n["line"] for n in day["notices"]["items"]] == ["GitHub disconnected"]
    # Ana reads her own task: the notice would be hers to read, were it hers.
    with api.app.state.store.transaction() as c:
        H.notice(c, H.TICO_ACTOR, ANA, "Payroll review is stuck", refs={"task": private["id"]})
    assert get(api, "assistant/feed", "ana-test")["days"][0]["notices"]["count"] == 1


def test_a_busy_day_past_every_cap_keeps_its_first_lines_its_newest_rows_and_counts_only_what_it_scans(
    api, monkeypatch
):
    monkeypatch.setattr(tico_feed, "ITEMS_PER_GROUP", 2)
    monkeypatch.setattr(tico_feed, "NOTICE_SCAN", 3)
    midnight = datetime(2026, 11, 30, tzinfo=timezone.utc)
    done = [asked(api, f"Report {i}", stamp(midnight + timedelta(minutes=i + 1))) for i in range(7)]
    with api.app.state.store.transaction() as c:
        for i in range(5):
            note = H.notice(c, H.TICO_ACTOR, ANA, f"GitHub disconnected {i}")
            c.execute(
                "UPDATE messages SET created_at=? WHERE id=?",
                (stamp(midnight + timedelta(hours=1, minutes=i)), note["id"]),
            )
    [today] = feed_of(api, ANA, days=1)["days"]
    assert [t["id"] for t in today["mine"]] == done[:3], "the day's first three, however many came after"
    assert [t["id"] for t in today["done"]["tasks"]] == done[-2:] and today["done"]["count"] == 4
    assert [n["line"] for n in today["notices"]["items"]] == ["GitHub disconnected 3", "GitHub disconnected 4"]
    assert today["notices"]["count"] == 3, "the readable among the day's newest NOTICE_SCAN"


def test_each_days_read_is_a_bounded_seek_on_its_partial_index_without_a_sort(api):
    """However many tasks finish or notices come on a day, the window's reads go no further than a day draws: every day a
    seek on its partial index, ordered by it and cut by its LIMIT, never the whole window read and sorted."""
    with api.app.state.store.transaction() as c:
        for i in range(3):
            note = H.notice(c, H.TICO_ACTOR, ANA, f"GitHub disconnected {i}")
            c.execute(
                "UPDATE messages SET created_at=? WHERE id=?", (stamp(NOW - timedelta(hours=1, minutes=i)), note["id"])
            )
    for i in range(5):
        asked(api, f"Report {i}", stamp(NOW - timedelta(hours=1, minutes=i)))
    ran: list[str] = []
    with api.app.state.store.read_transaction() as c:
        c.set_trace_callback(ran.append)
        try:
            tico_feed.feed(c, api.app.state.auth, Identity(ANA, "human"), 3, "UTC", now=NOW)
        finally:
            c.set_trace_callback(None)
        windows = [sql for sql in ran if " UNION ALL " in sql or "count(*)" in sql]
        plans = {sql: " | ".join(str(r["detail"]) for r in c.execute("EXPLAIN QUERY PLAN " + sql)) for sql in windows}
    done = {sql: plan for sql, plan in plans.items() if "requester_id=" in sql}
    notices = {sql: plan for sql, plan in plans.items() if "FROM messages m" in sql}
    assert len(done) == 2 and len(notices) == 1, list(plans)
    for sql, plan in done.items():  # each day's subquery, whether it counts or reads rows
        assert plan.count("USING INDEX tasks_requested_done") == sql.count("status='done' AND requester_id=") > 0, plan
        assert "SCAN tasks" not in plan and "TEMP B-TREE" not in plan, plan
    for sql, plan in notices.items():
        assert plan.count("USING INDEX messages_live_notices") == sql.count("LIMIT") == 3, plan
        assert "SCAN m " not in plan and "TEMP B-TREE" not in plan, plan


@pytest.mark.usefixtures("inside_one_half_hour")
def test_a_spending_hold_is_a_blocker_while_it_holds_then_its_notice_is_news(api):
    r = fleet(api)
    put_limit(api, "usage/limits/ops", {"daily_usd": 50})
    finish(api, r, start(api, r), 500_000)  # $5 spent
    with api.app.state.store.transaction() as c:  # Cara, a member, operates ops
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    post(api, "tasks", {"owner": "ops", "title": "Draft the summary", "body": "Please.", "private": False})
    before = needs_rows(api, CARA)
    put_limit(api, "usage/limits/ops", {"daily_usd": 1})  # held at once
    assert needs_rows(api, CARA) > before, "a cap change tells the operator's open chat"
    day = usage_limits.bounds()["daily"][1]
    with api.app.state.store.transaction() as c:
        usage_limits.notify(c, "ops", 100, "daily", 5.0, 1.0, window=day)
        # the same bot's other news: its 80% alert, and yesterday's 100% alert of the same limit
        usage_limits.notify(c, "ops", 80, "daily", 0.8, 1.0, window=day)
        usage_limits.notify(c, "ops", 100, "daily", 5.0, 1.0, window="2000-01-01T00:00:00")
    held = get(api, "assistant/feed", "cara-test")
    assert [(b["id"], b["bot"], b["period"]) for b in held["blockers"]] == [("notice:usage_limit:ops", "ops", "daily")]
    assert held["blockers"][0]["until"]
    [day_held] = [d for d in held["days"] if d["notices"]]
    assert day_held["notices"]["count"] == 2, "only this hold's own alert is drawn as the blocker"
    lines = [n["line"] for n in day_held["notices"]["items"]]
    assert sum("at 80%" in line for line in lines) == 1 and sum("reached" in line for line in lines) == 1
    assert get(api, "assistant/feed", "ana-test")["blockers"] == [], "only the operator lifts it"
    put_limit(api, "usage/limits/ops", {"daily_usd": 50})  # raised: it clears by itself
    after = get(api, "assistant/feed", "cara-test")
    assert after["blockers"] == []
    [news] = [d for d in after["days"] if d["notices"]]
    assert news["notices"]["count"] == 3, "cleared, its alert is news with the others"


def test_overlong_timezone_returns_422(api):
    get(api, "assistant/feed?tz=" + "A" * 3000, expected=422)
