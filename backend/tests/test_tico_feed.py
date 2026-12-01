"""Tico's chat feed (GET /api/v2/assistant/feed, backend/tico_feed.py): housekeeping a person never asked for stays
silent, a day's first three finished tasks keep their own line while the rest are counted in one group, notices with no
chat of their own reach only their person, and a spending hold they can lift is a blocker while it holds, its notice
then folding in with the day's others."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import personal_tokens, tico_feed, usage_limits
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


@pytest.mark.usefixtures("inside_one_half_hour")  # a day ends on a half hour: read the notices on the day they came
def test_notices_reach_only_their_person_and_count_by_day(api):
    with api.app.state.store.transaction() as c:
        for i in range(3):
            H.notice(c, H.TICO_ACTOR, ANA, f"GitHub disconnected {i}")
    [day] = get(api, "assistant/feed", "ana-test")["days"]
    assert day["notices"]["count"] == 3 and [n["line"] for n in day["notices"]["items"]][-1] == "GitHub disconnected 2"
    assert day["notices"]["at"] == day["notices"]["items"][-1]["at"]
    assert get(api, "assistant/feed", "cara-test")["days"] == [], "a notice is its person's alone"
    assert needs_rows(api, ANA) == 3, "each notice tells its person's open chat to read its feed again"


def test_only_the_person_signed_in_reads_the_feed_never_their_assistant_or_a_personal_token(api):
    api.app.state.store.settings.test_identities["ana-via-test"] = Identity(ANA, "owner", via="assistant")
    assert get(api, "assistant/feed", "ana-via-test", expected=403)["error"]["code"] == "forbidden"
    with api.app.state.store.transaction() as c:
        token = personal_tokens.mint(c, "ana", "Laptop", 30, ANA)["token"]
    assert get(api, "needs-you", token)["items"] is not None, "the token is Ana on another route"
    assert get(api, "assistant/feed", token, expected=403)["error"]["code"] == "forbidden"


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


def test_each_days_reads_seek_their_partial_index_without_a_sort(api):
    with api.app.state.store.read() as c:
        done = c.execute(
            f"EXPLAIN QUERY PLAN SELECT id FROM tasks WHERE {tico_feed._DONE} ORDER BY done_at, id LIMIT 3",
            (ANA, ANA, "dream", "a", "b"),
        ).fetchall()
        notices = c.execute(
            f"EXPLAIN QUERY PLAN SELECT m.id {tico_feed._NOTICES} ORDER BY m.created_at DESC, m.id DESC LIMIT 9",
            (ANA, "a", "b"),
        ).fetchall()
    plan = lambda rows: " | ".join(str(r["detail"]) for r in rows)  # noqa: E731
    assert "tasks_requested_done" in plan(done) and "TEMP B-TREE" not in plan(done), plan(done)
    assert "messages_live_notices" in plan(notices) and "TEMP B-TREE" not in plan(notices), plan(notices)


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
