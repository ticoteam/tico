"""Warn-only org rules (backend/org_rule_check.py): a comment, a done note or a person's ask whose every rule only warns
is checked inline, before it is saved. A broken rule puts its warning line on the saved words at once; a judge that is
busy or out lets the write through as sent, with no line and nothing queued; a rule that can hold still holds before
anything is saved."""

import json

from backend import org_rule_check as K
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.org_rule_check import (  # noqa: F401 - fixtures
    COLOR,
    color_rule,
    events,
    not_a_friday,
    ruled,
    sql,
    task_for_ops,
)
from backend.tests.helpers.org_rules import rule


EVERYONE = {"everyone": True}
BROKEN = "Fun fact: our favorite color is red."


def everyone_rule(api, if_broken="warn"):
    return rule(api, {"kind": "internal", "text": COLOR, "who": EVERYONE, "if_broken": if_broken})


def comment(api, task, text, token="ops-test"):
    r = api.post(f"/api/v2/tasks/{task['id']}/comments", json={"text": text}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def body_of(api, message_id):
    return sql(api, "SELECT body FROM messages WHERE id=?", (message_id,))[0]["body"]


def detail(rows):
    return [json.loads(r["detail"]) for r in rows]


def test_a_broken_warn_rule_puts_its_line_on_the_comment_as_it_is_saved(ruled):
    """Checked before the save: the comment is saved once, with its line, and the break waits for a person."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    made = comment(api, task, BROKEN)
    assert made["rule_warning"]["rules"][0]["text"] == COLOR
    mid = made["comment"]["id"]
    assert body_of(api, mid).startswith("Warning:") and body_of(api, mid).endswith(BROKEN)
    assert len(sql(api, "SELECT id FROM messages WHERE body LIKE ?", (f"%{BROKEN}%",))) == 1
    assert [b["message_id"] for b in sql(api, "SELECT message_id FROM org_rule_breaks")] == [mid]
    assert "late" not in detail(events(api, "rules.warned"))[-1]
    assert len(judge.calls) == 1 and not any(judge.locked)


def test_a_persons_ask_carries_its_line_before_the_tasks_note(ruled):
    api, _ = ruled
    everyone_rule(api)
    task = task_for_ops(api)
    post(
        api,
        f"tasks/{task['id']}/asks",
        {"to": "ben", "line": "Is our favorite color is red okay?", "kind": "ok", "version": 1},
    )
    assert sql(api, "SELECT note FROM tasks WHERE id=?", (task["id"],))[0]["note"].startswith("Warning:")


def test_a_judge_that_fails_lets_the_write_through_with_no_line_and_nothing_queued(ruled):
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    judge.fail = RuntimeError("down")
    made = comment(api, task, BROKEN)
    assert "rule_warning" not in made
    assert body_of(api, made["comment"]["id"]) == BROKEN
    [unchecked] = detail(events(api, "rules.unchecked"))
    assert unchecked["operation"] == "comment" and unchecked["reason"] == "error" and "late" not in unchecked
    assert events(api, "rules.warned") == []


def test_every_call_slot_busy_lets_a_warn_only_write_through_at_once(ruled, monkeypatch):
    api, _ = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    monkeypatch.setattr(K, "_ask", lambda *a, **k: (None, "busy"))
    made = comment(api, task, BROKEN)
    assert body_of(api, made["comment"]["id"]) == BROKEN
    assert [u["reason"] for u in detail(events(api, "rules.unchecked"))] == ["busy"]


def test_a_block_rule_or_a_mix_with_one_still_holds_before_anything_is_saved(ruled):
    api, _ = ruled
    color_rule(api, if_broken="warn")
    color_rule(api, if_broken="block")
    task = task_for_ops(api)
    held = comment(api, task, BROKEN)
    assert held["held"]
    assert sql(api, "SELECT id FROM messages WHERE body LIKE ?", (f"%{BROKEN}%",)) == []


def test_a_warn_only_check_of_many_calls_waits_one_deadline_for_them_all(ruled, monkeypatch):
    """Three Warn rules that need a call each share the check's one deadline: each call has what is left of it, and
    a call the deadline leaves no time for is not asked; its rule is unchecked and the comment is saved as sent."""
    api, _ = ruled
    for n in range(3):
        rule(api, {"kind": "internal", "text": f"{COLOR} ({n})", "who": EVERYONE, "if_broken": "warn"})
    task = task_for_ops(api)
    clock, waited = [100.0], []

    def one_rule_a_call(items, build):
        return [(batch, *build(batch)) for batch in ([item] for item in items)]

    def slow_ask(calls, engine, state, questions, label, level, seconds=None):
        waited.append(seconds)
        clock[0] += 3
        return engine(state, questions, label), None

    monkeypatch.setattr(K.J, "pack", one_rule_a_call)
    monkeypatch.setattr(K, "_ask", slow_ask)
    monkeypatch.setattr(K, "monotonic", lambda: clock[0])
    made = comment(api, task, "All shipped.")
    assert body_of(api, made["comment"]["id"]) == "All shipped."
    assert waited == [K.deadline(K.RULE_LEVEL), K.deadline(K.RULE_LEVEL) - 3], "one deadline, not one per call"
    [unchecked] = detail(events(api, "rules.unchecked"))
    assert unchecked["reason"] == "timeout"
