"""The old routine and rule system is gone: its routes and tools answer nothing, and a routine is an automation that
the tick passes over while its bot is away."""

from datetime import datetime, timezone

from backend.tests.helpers.api import get  # noqa: F401  (api: the fixture)


def read(api, sql, args=()):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


GONE_ROUTES = (
    ("GET", "settings/redesign"),
    ("PUT", "settings/redesign"),
    ("GET", "routines"),
    ("GET", "bots/assistant/routines"),
    ("POST", "bots/assistant/routines"),
    ("POST", "routines/sch_1"),
    ("POST", "routines/sch_1/delete"),
    ("POST", "routines/sch_1/run"),
    ("GET", "routines/sch_1/occurrences"),
    ("POST", "rules/r1/delete"),  # GET/POST rules and rules/{id} are org rules now (backend/org_rules.py)
    ("GET", "rules/suggestions"),
    ("POST", "rules/suggestions/s1/apply"),
    ("POST", "rules/suggestions/s1/dismiss"),
    ("POST", "redesign/migration/dry-run"),
    ("POST", "redesign/migration/resolve"),
    ("POST", "redesign/migration/convert"),
    ("POST", "redesign/migration/restore"),
)
GONE_TOOLS = (
    "tico_routine_list",
    "tico_routine_set",
    "tico_routine_update",
    "tico_routine_delete",
    "tico_routine_run",
    "tico_rule_list",
    "tico_rule_set",
    "tico_rule_update",
    "tico_rule_delete",
    "tico_rule_suggestions",
    "tico_rule_apply",
    "tico_rule_dismiss",
    "tico_redesign",
    "tico_redesign_migrate",
)


def test_the_old_systems_routes_and_tools_are_gone(api):
    from backend.tests.helpers.api import headers
    from clients import hubtools

    for method, path in GONE_ROUTES:
        r = api.request(method, "/api/v2/" + path, json={} if method != "GET" else None, headers=headers())
        assert r.status_code in (404, 405), (method, path, r.status_code)
    assert get(api, "automations")["automations"] is not None  # the one design answers
    names = {t["name"] for t in hubtools.TOOLS}
    assert "tico_automation_list" in names and not names.intersection(GONE_TOOLS)


def test_a_paused_bots_routine_keeps_its_switch_and_runs_again_when_the_bot_is_back(api):
    from backend import automations, routines

    store = api.app.state.store
    with store.transaction() as c:
        made = routines.create(
            c,
            "human:ana",
            "assistant",
            {"title": "Morning notes", "text": "Post yesterday's work.", "cron": "0 9 * * *", "timezone": "UTC"},
            at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        )
        c.execute("UPDATE bots SET state='paused' WHERE slug='assistant'")
    aid = made["automation"]
    assert read(api, "SELECT enabled FROM automations WHERE id=?", (aid,)) == [{"enabled": 1}]
    runs = "SELECT 1 FROM automation_runs WHERE automation_id=?"
    automations.tick(store, at=datetime(2026, 11, 2, 9, 1, tzinfo=timezone.utc))  # due while the bot is paused
    assert not read(api, runs, (aid,))
    assert read(api, "SELECT next_due_at FROM automations WHERE id=?", (aid,))[0]["next_due_at"] > "2026-11-02T09:01"
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug='assistant'")
    automations.tick(store, at=datetime(2026, 11, 3, 9, 1, tzinfo=timezone.utc))  # back: the next one runs
    assert len(read(api, runs, (aid,))) == 1
