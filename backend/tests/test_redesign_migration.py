"""Wake rules in "What wakes" automations (backend/redesign_migration.py): a rule decides the same wake there as in
the rules table, an edit it cannot carry out is refused, and dropping a profile's rules keeps a person's rule in the same
step."""

import json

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
