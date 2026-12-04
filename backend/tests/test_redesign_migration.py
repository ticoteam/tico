"""Wake rules in "What wakes" automations (backend/redesign_migration.py): a rule decides the same wake there as in
the rules table, an edit it cannot carry out is refused, the hub's own `What wakes bots` is made once, and a routine
made today is an automation of its own."""

import json

from backend import automation_flow as F
from backend import redesign_migration as M
from backend import rules as R
from backend.tests.helpers.api import get, post  # noqa: F401
from backend.tests.helpers.redesign_migration import add_wake_rules, db, wake_rule


def rows(api, sql, args=()):
    with db(api).read() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def decisions(api, events, targets):
    out = {}
    with db(api).read() as c:
        for event in events:
            for target in targets:
                found = R._table_decision(c, event, "human:ana", target, {}, None)
                out[(event, target)] = (found.outcome, found.rule) if found else None
    return out


def test_a_rule_in_what_wakes_decides_as_its_table_row_did(api):
    events, targets = ("comment", "step_entered", "review_requested"), ("bot:assistant", "bot:ops")
    listed = [
        wake_rule("rule_wake", ("bot", "assistant"), "comment", "wake", position=0),
        wake_rule("rule_note", ("bot", "assistant"), "step_entered", "note", position=1),
        wake_rule("rule_team", ("team", ""), "review_requested", "ignore", position=0),
    ]
    columns = list(listed[0])
    with db(api).transaction() as c:
        for row in listed:
            c.execute(
                f"INSERT INTO rules({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
                [row[k] for k in columns],
            )
    from_table = decisions(api, events, targets)
    assert from_table[("comment", "bot:assistant")] == ("wake", "rule_wake")
    with db(api).transaction() as c:
        c.execute("DELETE FROM rules WHERE id IN ('rule_wake','rule_note','rule_team')")
    add_wake_rules(api, ("bot", "assistant"), listed[:2])
    add_wake_rules(api, ("team", ""), listed[2:])
    assert decisions(api, events, targets) == from_table


def test_rules_added_later_join_the_scopes_what_wakes_automation(api):
    first = add_wake_rules(api, ("bot", "assistant"), [wake_rule("rule_a", ("bot", "assistant"))])
    again = add_wake_rules(
        api, ("bot", "assistant"), [wake_rule("rule_b", ("bot", "assistant"), "step_entered", "note", position=2)]
    )
    assert again == first
    flow = json.loads(rows(api, "SELECT flow FROM automations WHERE id=?", (first,))[0]["flow"])
    assert [s["id"] for s in flow["steps"]] == ["r1", "r2"] and flow["owner"] == "bot:assistant"
    with db(api).read() as c:
        assert {r["id"] for r in M.wake_rows(c)} >= {"rule_a", "rule_b"}


def test_a_wake_rule_does_what_its_filter_shows_and_an_edit_it_cannot_do_is_refused(api):
    aid = add_wake_rules(api, ("bot", "assistant"), [wake_rule("rule_wake", ("bot", "assistant"))])
    steps = get(api, f"automations/{aid}")["steps"]
    first = steps[0]["rules"][0]
    first["then"][0]["do"] = "archive"
    first["when"].append({"field": "task.priority", "op": "is", "value": "low"})
    r = api.patch(
        f"/api/v2/automations/{aid}",
        json={"steps": steps},
        headers={"Authorization": "Bearer ana-test", "Idempotency-Key": "edit-wakes"},
    )
    assert r.status_code == 200, r.text
    with db(api).read() as c:
        row = [w for w in M.wake_rows(c, "comment") if w["id"] == "rule_wake"][0]
    assert row["then_outcome"] == "ignore" and json.loads(row["condition"]) == {"priority": "low"}
    bad = steps + [{"id": "x", "type": "action", "do": "note", "args": {"bot": "assistant", "text": "Hi"}}]
    r = api.patch(
        f"/api/v2/automations/{aid}",
        json={"steps": bad},
        headers={"Authorization": "Bearer ana-test", "Idempotency-Key": "edit-wakes-bad"},
    )
    assert r.status_code == 422 and "wake rules" in r.text, r.text


def test_the_hubs_what_wakes_bots_is_made_once(api):
    from backend import automations

    automations.tick(db(api))
    automations.tick(db(api))
    assert rows(api, "SELECT id FROM automations WHERE name='What wakes bots' AND deleted_at IS NULL") == [
        {"id": "auto_builtin_wakes"}
    ]


def test_a_routine_made_today_is_an_automation_with_no_old_row(api):
    from backend import routines

    with db(api).transaction() as c:
        made = routines.create(
            c,
            "human:ana",
            "assistant",
            {"title": "Late routine", "text": "Check in.", "cron": "0 10 * * *", "timezone": "UTC"},
        )
    sid = made["id"]
    assert not rows(api, "SELECT 1 FROM schedules WHERE id=?", (sid,))
    [auto] = rows(api, "SELECT id, flow FROM automations WHERE id=?", (made["automation"],))
    flow = json.loads(auto["flow"])
    assert flow["source"] == {"kind": "routine", "id": sid}
    assert flow["trigger"] == {"type": "schedule", "cron": "0 10 * * *", "tz": "UTC"}
    assert flow["steps"][0]["type"] == "bot_turn" and flow["steps"][0]["prompt"] == "Check in."
    assert rows(api, "SELECT status FROM automation_versions WHERE automation_id=?", (auto["id"],)) == [
        {"status": "active"}
    ]
    assert rows(api, "SELECT via FROM audit_log WHERE object=? AND before IS NULL", ("automation:" + auto["id"],)) == [
        {"via": "routine"}
    ]


def test_a_routine_made_for_a_message_bot_or_with_text_past_the_limit_starts_off(api):
    """A message bot's routine starts off, and text an automation cannot take is cut to fit and starts off for its
    owner to finish, never refused (a seed would stop at it)."""
    from backend import routines

    post(api, "access/humans/ana", {"inbox_bot": "inbox", "mailbox": "ana@acme.example"})
    with db(api).transaction() as c:
        mailbot = routines.create(c, "human:ana", "inbox", {"title": "Morning sort", "cron": "0 8 * * *"}, key="sort")
        long = routines.create(
            c, "human:ana", "assistant", {"title": "Long", "cron": "0 8 * * *", "text": "x" * (F.MAX_PROMPT + 5)}
        )
    assert mailbot["enabled"] == 0
    assert long["enabled"] == 0 and long["playbook"] == "x" * F.MAX_PROMPT


def test_a_librarian_briefing_routine_is_the_market_briefing_builtin(api):
    from backend import routines
    from backend.tests.helpers.market import _librarian

    _librarian(api)
    with db(api).transaction() as c:
        made = routines.create(
            c,
            "human:ana",
            "librarian",
            {"title": "Market briefing", "cron": "0 7 * * 1-5", "timezone": "America/New_York", "text": "Brief us."},
            key="market-briefing",
        )
    assert made["automation"] == "auto_builtin_market_briefing" and made["enabled"] == 1
    flow = json.loads(rows(api, "SELECT flow FROM automations WHERE id=?", (made["automation"],))[0]["flow"])
    assert flow["trigger"] == {"type": "schedule", "cron": "0 7 * * 1-5", "tz": "America/New_York"}
    assert flow["steps"][0]["prompt"] == "Brief us." and flow["steps"][1]["do"] == "post_update"
    assert flow["source"] == {"kind": "routine", "id": "librarian:market-briefing"}
    assert rows(api, "SELECT count(*) AS n FROM automations WHERE name='Market briefing' AND deleted_at IS NULL") == [
        {"n": 1}
    ]


def test_a_turn_prompt_runs_whole_up_to_32000_characters():
    from backend import automation_engine as E
    from backend.tests.automation_fakes import Services

    words = "Acme instructions. " * 1000  # 19,000 characters
    services = Services()
    E.execute(
        {
            "name": "T",
            "owner": "person:ana",
            "trigger": {"type": "event", "name": "x.y"},
            "steps": [{"id": "t", "type": "bot_turn", "bot": "assistant", "prompt": words}],
        },
        {},
        services,
    )
    assert services.turns[0]["prompt"] == words


def test_dropping_a_profiles_rules_keeps_a_persons_rule_in_the_same_step(api):
    profile = {**wake_rule("rule_profile", ("bot", "assistant")), "created_by": "profile"}
    person = wake_rule("rule_person", ("bot", "assistant"), "step_entered", "note", position=2)
    aid = add_wake_rules(api, ("bot", "assistant"), [profile, person])
    with db(api).transaction() as c:
        flow = json.loads(c.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()[0])
        first, second = flow["steps"]
        # A person put their rule in the step the profile's rule is in.
        flow["steps"] = [{**first, "rules": [*first["rules"], *second["rules"]]}]
        c.execute("UPDATE automations SET flow=? WHERE id=?", (json.dumps(flow, sort_keys=True), aid))
        assert M.drop_wake_rules(c, "bot", "assistant", "profile") == 1
        assert [r["id"] for r in M.every_wake_rule(c) if r["scope_id"] == "assistant"] == ["rule_person"]
    only = add_wake_rules(api, ("bot", "ops"), [{**wake_rule("rule_ops", ("bot", "ops")), "created_by": "profile"}])
    with db(api).transaction() as c:
        assert M.drop_wake_rules(c, "bot", "ops", "profile") == 1
    assert rows(api, "SELECT enabled, deleted_at IS NOT NULL AS gone FROM automations WHERE id=?", (only,)) == [
        {"enabled": 0, "gone": 1}
    ]
    assert rows(api, "SELECT via FROM audit_log WHERE object=? AND after IS NULL", ("automation:" + only,)) == [
        {"via": "profile"}
    ]
