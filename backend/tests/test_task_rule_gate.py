"""The org rule check on the v3 task routes (backend/task_rule_gate.py, backend/task_moves_routes.py): every task write
that says something is checked through the real route, held writes change nothing, Send anyway replays them for the
reviewer only, and a check that cannot run writes nothing."""

import json

import pytest

from backend import org_rules, task_rules
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.engine import ok_ask
from backend.tests.helpers.org_rule_check import (  # noqa: F401 - fixtures
    COLOR,
    LAUNCH,
    color_rule,
    hand_over,
    hold_row,
    not_a_friday,
    ruled,
    sql,
    task_for_ops,
)
from backend.tests.helpers.openapi_v2 import conforms, undeclared
from backend.tests.helpers.org_rules import rule


def row(api, task_id):
    return sql(api, "SELECT status, owner_id, note, version FROM tasks WHERE id=?", (task_id,))[0]


def ops(api, path, body, expected=200):
    r = api.post("/api/v2/" + path, json=body, headers=headers("ops-test"))
    assert r.status_code == expected, r.text
    return r.json()


def own_done(api, task):
    """The owner's own "done" requirement on the task's stage: what a bot answers on its own work."""
    view = get(api, f"tasks/{task['id']}")
    view = view.get("task", view)
    return next(r["requirement_id"] for r in view["to_leave"] if r["kind"] == "owner_done")


def test_a_held_move_why_snooze_why_and_answer_note_leave_the_task_unchanged(ruled):
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    before = row(api, task["id"])
    for path, change in (
        (f"tasks/{task['id']}/move", {"to": "done", "why": "Our favorite color is red, so done."}),
        (f"tasks/{task['id']}/snooze", {"why": "Waiting: our favorite color is red."}),
        (
            f"tasks/{task['id']}/asks/{own_done(api, task)}/answer",
            {"value": "done", "note": "Shipped; favorite color is red."},
        ),
    ):
        got = ops(api, path, {"version": task["version"], **change})
        assert got["held"], got
    assert row(api, task["id"]) == before
    ops_ = {h["operation"] for h in sql(api, "SELECT operation FROM org_rule_holds")}
    assert ops_ == {"task_move", "task_snooze", "task_ask_answer"}


def test_a_warned_done_note_and_snooze_why_stay_clean_and_have_task_checks(ruled):
    api, _ = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    got = ops(api, f"tasks/{task['id']}/done", {"version": task["version"], "note": "Done: favorite color is red."})
    assert got["rule_warning"] and row(api, task["id"])["status"] == "done"
    said = json.dumps(sql(api, "SELECT notes FROM answers ORDER BY rowid DESC LIMIT 1"))
    assert "Warning:" not in said and "favorite color is red" in said
    assert get(api, f"tasks/{task['id']}")["rule_breaks"][0]["rule_text"] == COLOR
    task = task_for_ops(api, "Write the second note")
    got = ops(api, f"tasks/{task['id']}/snooze", {"version": task["version"], "why": "Our favorite color is red."})
    assert got["rule_warning"] and got["task"]["snooze"]
    [snooze] = sql(api, "SELECT why FROM snoozes WHERE task_id=?", (task["id"],))
    assert snooze["why"] == "Our favorite color is red."
    assert get(api, f"tasks/{task['id']}")["rule_breaks"][0]["rule_text"] == COLOR


def test_send_anyway_of_a_held_done_note_finishes_the_task_for_the_reviewer_only(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    task = task_for_ops(api)
    held = ops(api, f"tasks/{task['id']}/done", {"version": task["version"], "note": "Favorite color is red."})["held"]
    assert row(api, task["id"])["status"] != "done"
    # Cara is a plain member, not the reviewer: the hold is not hers to read or send.
    api_r = api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": "x"}, headers=headers("cara-test"))
    assert api_r.status_code == 404
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    assert view["can_send"] and "favorite color is red" in view["text"].lower()
    sent = post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ben-test")
    assert sent["hold"]["state"] == "sent"
    assert row(api, task["id"])["status"] == "done"


def test_withdrawing_an_ask_with_a_forbidden_why_is_held(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    asked = ops(
        api,
        f"tasks/{task['id']}/asks",
        {
            "to": "ana",
            "line": "OK the launch note?",
            "kind": "ok",
            "show": X.shown_on(api),
            "version": 1,
        },
    )
    color_rule(api)
    r = api.request(
        "DELETE",
        f"/api/v2/tasks/{task['id']}/asks/{asked['requirement_id']}",
        json={"why": "Never mind: our favorite color is red."},
        headers=headers("ops-test"),
    )
    assert r.status_code == 200 and r.json()["held"], r.text
    assert sql(api, "SELECT 1 FROM requirements WHERE id=?", (asked["requirement_id"],))


def test_a_bots_ok_ask_a_rule_covers_is_refused(ruled):
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/oks",
        json={
            "to": "ana",
            "line": "OK to post this note?",
            "subject": "hq_reply:t-1",
            "content": {"text": "Our favorite color is red."},
            "version": task["version"],
        },
        headers=headers("ops-test"),
    )
    assert r.status_code == 409 and r.json()["error"] == "task_rule", r.text
    assert "Never tell anyone" in r.text
    assert row(api, task["id"])["version"] == task["version"]


def test_a_check_that_cannot_run_writes_nothing(ruled, monkeypatch):
    api, _ = ruled
    color_rule(api)
    from backend import task_rule_gate

    def broken(*a, **k):
        raise RuntimeError("audience")

    monkeypatch.setattr(task_rule_gate.TaskRules, "audience", broken)
    task = task_for_ops(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/done",
        json={"version": task["version"], "note": "All done."},
        headers=headers("ops-test"),
    )
    assert r.status_code == 503, r.text
    assert row(api, task["id"])["status"] != "done"


def done_by_ops(api, task, note, expected=200):
    r = api.post(
        f"/api/v2/tasks/{task['id']}/done",
        json={"version": task["version"], "note": note},
        headers=headers("ops-test"),
    )
    assert r.status_code == expected, r.text
    return r.json()


def reasons(api):
    found = sql(api, "SELECT detail FROM events WHERE action='rules.unchecked' ORDER BY rowid")
    return [json.loads(e["detail"])["reason"] for e in found]


def test_a_fault_in_the_rule_lookup_is_a_503_and_writes_nothing(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    from backend import org_rule_check as K

    def broken(*a, **k):
        raise ValueError("bad rule row")

    task = task_for_ops(api)
    monkeypatch.setattr(K.R, "matching", broken)
    done_by_ops(api, task, "Our favorite color is red.", 503)
    assert row(api, task["id"])["status"] != "done" and judge.calls == []


def test_the_judge_being_out_holds_a_bots_write_fail_closed(ruled):
    api, judge = ruled
    color_rule(api)
    judge.fail = RuntimeError("provider down")
    task = task_for_ops(api)
    got = done_by_ops(api, task, "Our favorite color is red.")
    assert "held" in got and row(api, task["id"])["status"] != "done"
    assert reasons(api) == ["error"]


def problem(got):
    """(code, retryable) of an error answer, whichever shape it is in."""
    error = got["error"]
    if isinstance(error, dict):
        return error["code"], bool(error.get("retryable"))
    return error, bool(got.get("retryable"))


def no_calls_left(monkeypatch):
    """The day's rule-check calls spent: the `decide.rules` room a Warn-only check reads, and a bot's enforcing room."""
    from backend import limits
    from backend import org_rule_check as K

    monkeypatch.setattr(K, "reserve_rules", lambda *a, **k: limits.Limited("full", 0))
    monkeypatch.setattr(K, "reserve_gate", lambda *a, **k: limits.Limited("full", 0))


def all_slots_busy(monkeypatch):
    from backend import org_rule_check as K

    monkeypatch.setattr(K, "_ask", lambda *a, **k: (None, "busy"))


def bots_ask(api, task, line="May I say our favorite color is red?", expected=200):
    """bot:ops asks Ana to OK what it shows (a question is a ❓ message now, checked on its own route)."""
    r = api.post(
        f"/api/v2/tasks/{task['id']}/asks",
        json={
            "to": "ana",
            "line": line,
            "kind": "ok",
            "show": X.shown_on(api),
            "version": task["version"],
        },
        headers=headers("ops-test"),
    )
    assert r.status_code == expected, r.text
    return r.json()


def asks_on(api, task):
    return sql(
        api, "SELECT id FROM requirements WHERE visit_id IN (SELECT id FROM visits WHERE task_id=?)", (task["id"],)
    )


def cannot_judge(monkeypatch, cause):
    if cause == "day_cap":
        no_calls_left(monkeypatch)
    elif cause == "busy":
        all_slots_busy(monkeypatch)
    else:
        from clients import judge as J

        monkeypatch.setattr(J, "MAX_STATE_CHARS", 200)


CANNOT_JUDGE = ("day_cap", "busy", "too_large")


def test_a_bots_ask_the_check_cannot_judge_here_is_refused_to_try_again(ruled):
    api, judge = ruled
    color_rule(api)
    for cause in CANNOT_JUDGE:
        task = task_for_ops(api, f"Write the launch note ({cause})")
        before = asks_on(api, task)
        with pytest.MonkeyPatch.context() as monkeypatch:
            cannot_judge(monkeypatch, cause)
            got = bots_ask(api, task, "OK the launch day plan for Monday or Tuesday or later this month?", 503)
        assert problem(got) == ("task_rule_unchecked", True), (cause, got)
        assert asks_on(api, task) == before and row(api, task["id"])["version"] == task["version"], cause
        assert sql(api, "SELECT state FROM bots WHERE slug='ops'")[0]["state"] == "active", cause
    assert judge.calls == []


def test_a_bots_ask_is_delivered_after_passing_a_local_block_when_a_warn_cannot_be_judged(ruled):
    api, judge = ruled
    rule(api, {"kind": "internal", "text": "No Markdown.", "who": {"bots": ["ops"]}, "where": ["kind:ask"]})
    color_rule(api, if_broken="warn")
    for cause in CANNOT_JUDGE:
        task = task_for_ops(api, f"Write the launch note ({cause})")
        before = asks_on(api, task)
        with pytest.MonkeyPatch.context() as monkeypatch:
            cannot_judge(monkeypatch, cause)
            got = bots_ask(api, task, "OK the launch day plan for Monday or Tuesday or later this month?")
        assert got["requirement_id"] and len(asks_on(api, task)) == len(before) + 1, cause
        if cause != "busy":
            warning = got["rule_warning"]
            assert {rule["text"] for rule in warning["rules"]} == {COLOR, org_rules.ASKS_TO_A_PERSON}, cause
            text = warning["text"]
            assert "could not be checked" in text or "too long" in text, cause
    assert sql(api, "SELECT count(*) AS n FROM org_rule_holds")[0]["n"] == 0


def test_a_bots_ask_a_warn_rule_finds_broken_is_asked_with_the_warning(ruled):
    api, _ = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    got = bots_ask(api, task)
    assert got["requirement_id"] and got["rule_warning"]["rules"][0]["text"] == COLOR
    assert "delivered with a warning" in got["rule_warning"]["text"]
    assert "Warning:" not in row(api, task["id"])["note"]
    [check] = get(api, f"tasks/{task['id']}?view=detail", token="ana-test")["rule_breaks"]
    assert (check["rule_text"], check["message_id"], check["may_answer"]) == (COLOR, None, True)
    answered = post(api, f"rule-breaks/{check['id']}/answer", {"answer": "block"}, token="ana-test")
    assert answered["break"]["answer"] == "block"
    assert sql(api, "SELECT count(*) AS n FROM org_rule_holds")[0]["n"] == 0


def test_a_bot_spending_the_days_calls_cannot_then_ask_unchecked(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    from backend import limits

    monkeypatch.setitem(limits.CEILINGS, "decide.gate_author", {"day": 1})
    task = task_for_ops(api)
    bots_ask(api, task, "OK the launch day plan?")  # the day's one call
    assert len(judge.calls) == 1
    task = task_for_ops(api, "Write the second note")
    bots_ask(api, task, "May I say our favorite color is red?", 503)
    assert asks_on(api, task) == [] and len(judge.calls) == 1


def test_a_done_note_with_the_days_calls_spent_takes_the_hold_path(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    no_calls_left(monkeypatch)
    task = task_for_ops(api)
    got = done_by_ops(api, task, "All shipped.")
    assert got["held"] and "could not be checked today" in got["held"]["text"]
    assert row(api, task["id"])["status"] != "done"


def test_a_done_note_with_the_days_calls_spent_under_warn_rules_goes_with_its_line(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api, if_broken="warn")
    no_calls_left(monkeypatch)
    task = task_for_ops(api)
    got = done_by_ops(api, task, "All shipped.")
    assert "held" not in got and row(api, task["id"])["status"] == "done"
    said = json.dumps(sql(api, "SELECT notes FROM answers ORDER BY rowid DESC LIMIT 1"))
    assert "could not be checked against the rule" in said
    assert reasons(api) == ["day_cap"]


def test_a_done_note_with_every_call_slot_busy_writes_nothing(ruled, monkeypatch):
    api, _ = ruled
    color_rule(api)
    all_slots_busy(monkeypatch)
    task = task_for_ops(api)
    got = done_by_ops(api, task, "All shipped.", 503)
    assert problem(got) == ("rule_check_busy", True), got
    assert row(api, task["id"])["status"] != "done"


def test_a_warn_only_done_note_or_persons_ask_with_every_call_slot_busy_is_saved(ruled, monkeypatch):
    """A Warn rule never stops a write: with Decide's slots full, the done note and a person's ask go as sent."""
    api, _ = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "if_broken": "warn"})
    all_slots_busy(monkeypatch)
    task = task_for_ops(api)
    post(api, f"tasks/{task['id']}/asks", {"to": "ben", "line": "Is red okay?", "kind": "ok", "version": 1})
    assert len(asks_on(api, task)) == 1
    other = task_for_ops(api, "Write the second note")
    got = done_by_ops(api, other, "All shipped.")
    assert "held" not in got and row(api, other["id"])["status"] == "done"
    assert set(reasons(api)) == {"busy"}


def test_a_persons_write_with_the_days_calls_spent_is_never_held(ruled, monkeypatch):
    """A person's own write goes unchecked when the people's calls are spent, its judged part under a Directory
    check included: the Directory clearing it at commit never leaves the spent calls to hold it."""
    from backend import org_rule_check as K
    from backend import task_rule_gate

    api, judge = ruled
    made = rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}})
    no_calls_left(monkeypatch)
    task = task_for_ops(api)
    post(api, f"tasks/{task['id']}/asks", {"to": "ben", "line": "Is red okay?", "kind": "ok", "version": 1})
    assert len(asks_on(api, task)) == 1 and judge.calls == []
    block = {"id": made["id"], "version": made["version"], "if_broken": "block", "text": COLOR}
    spent = {
        "author": "human:ana",
        "operation": "message",
        "outcome": "unchecked",
        "error": "day_cap",
        "rules": [block],
    }
    spent |= {"recipients": ["human:ben"], "broken": [], "matched": [[made["id"], made["version"]]]}
    structured = {"check": "structured", "author": "human:ana", "operation": "message", "judged": spent}
    assert task_rule_gate.held_locally(spent) == spent
    kept = task_rule_gate.held_locally(structured)
    assert kept["judged"] == spent
    with api.app.state.store.transaction() as c:
        assert K.apply(c, kept) is None


def test_a_rule_past_what_one_call_judges_still_holds_the_write(ruled, monkeypatch):
    api, judge = ruled
    from clients import judge as J

    monkeypatch.setattr(J, "fits", lambda state, questions: len(questions) <= 2)  # two rules per call fit
    for n in range(4):  # made first: the rules matched are read oldest first
        rule(api, {"kind": "internal", "text": f"Keep note {n} short.", "who": {"bots": ["ops"]}})
    color_rule(api)
    task = task_for_ops(api)
    assert done_by_ops(api, task, "Our favorite color is red.")["held"]
    assert len(judge.calls) == 3 and reasons(api) == []
    assert row(api, task["id"])["status"] != "done"


def between_check_and_write(monkeypatch, change):
    """`change(c)` runs once, after the route's check and before its write."""
    from backend import task_rule_gate

    real, done = task_rule_gate.TaskRules.check, []

    def check(self, *a, **k):
        verdict = real(self, *a, **k)
        if not done:
            done.append(1)
            with self.store.transaction() as c:
                change(c)
        return verdict

    monkeypatch.setattr(task_rule_gate.TaskRules, "check", check)


def given_words(c, task_id, text):
    """The task's request now says `text`, its version bumped as an edit would."""
    c.execute(
        "UPDATE messages SET body=? WHERE json_extract(refs, '$.task')=? AND json_extract(refs, '$.request')=1",
        (text, task_id),
    )
    c.execute("UPDATE tasks SET version=version+1 WHERE id=?", (task_id,))


def test_a_hand_off_checked_safe_then_given_a_forbidden_request_is_not_delivered(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    task = task_for_ops(api)
    between_check_and_write(
        monkeypatch,
        lambda c: given_words(c, task["id"], "Our favorite color is red."),
    )
    # A person hands it on (no Task Creation Rule, which checks only a bot's hand-over).
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}})
    r = api.post(f"/api/v2/tasks/{task['id']}/owner", json={"owner": "ben"}, headers=headers("ana-test"))
    assert r.status_code == 409 and problem(r.json())[0] == "task_changed", r.text
    assert row(api, task["id"])["owner_id"] == "bot:ops"
    # Sent again, it is checked again, on the request as it is now.
    r = api.post(f"/api/v2/tasks/{task['id']}/owner", json={"owner": "ben"}, headers=headers("ana-test"))
    assert r.status_code == 200 and r.json()["held"], r.text
    assert row(api, task["id"])["owner_id"] == "bot:ops"


def test_a_snooze_checked_for_some_people_is_not_written_once_the_task_has_others(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    between_check_and_write(
        monkeypatch,
        lambda c: c.execute("UPDATE tasks SET requester_id='human:cara' WHERE id=?", (task["id"],)),
    )
    r = api.post(
        f"/api/v2/tasks/{task['id']}/snooze", json={"why": "Waiting on the launch."}, headers=headers("ops-test")
    )
    assert r.status_code == 409 and problem(r.json())[0] == "task_changed", r.text
    assert sql(api, "SELECT 1 FROM snoozes WHERE task_id=?", (task["id"],)) == []


def test_a_held_hand_off_of_a_private_task_keeps_its_text_off_the_hold(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    with api.app.state.store.transaction() as c:
        task = H.task_create(
            c, "human:ana", "Palette plan", "Our favorite color is red.", "bot:ops", lint=False, private=True
        )
    got = ops(api, f"tasks/{task['id']}/owner", {"owner": "ana", "version": task["version"]})
    assert got["held"], got
    stored = json.loads(hold_row(api, got["held"]["id"])["payload"])
    assert "favorite color" not in stored["text"] and "Palette plan" not in stored["text"]
    # Nor who is on it: the reviewer may not read the task, so the hold lists no one it reaches.
    assert get(api, f"rule-holds/{got['held']['id']}", token="ben-test")["to"] == []
    assert row(api, task["id"])["owner_id"] == "bot:ops"


def private_task(api, body="Our favorite color is red."):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, "human:ana", "Palette plan", body, "bot:ops", lint=False, private=True)


def every_word_but_the_hold(api, words):
    """Nothing but the hold's own input names `words`: not the events, not the hold's reviewer view."""
    for e in sql(api, "SELECT detail, target FROM events"):
        assert words not in json.dumps(e), e


def test_a_held_automation_hand_off_of_a_private_task_shows_the_reviewer_none_of_its_words(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    task = private_task(api)
    post(api, f"automations/{hand_over(api)}/run", {"input": {"task": {"id": task["id"]}}})
    [held] = sql(api, "SELECT id, payload FROM org_rule_holds")
    stored = json.loads(held["payload"])
    assert "color is red" not in stored["text"] and "Palette plan" not in stored["text"]
    assert "color is red" in stored["input"]["text"]  # kept for the recheck alone
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    assert "color is red" not in json.dumps(view) and "Palette plan" not in json.dumps(view)
    listed = get(api, "rule-holds", token="ben-test")
    assert "color is red" not in json.dumps(listed) and "Palette plan" not in json.dumps(listed)
    every_word_but_the_hold(api, "color is red")
    assert row(api, task["id"])["owner_id"] == "bot:ops"


def test_send_anyway_of_a_private_hand_off_rechecks_a_new_rule_on_the_whole_task(ruled):
    api, judge = ruled
    rule(
        api,
        {
            "kind": "internal",
            "text": "Never say the word pineapple.",
            "who": {"bots": ["ops"]},
            "if_broken": "escalate",
            "reviewer": "ben",
        },
    )
    judge.needles["pineapple"] = "pineapple"
    task = private_task(api, "The launch date is May 5.")
    got = ops(api, f"tasks/{task['id']}/owner", {"owner": "ana", "why": "Pineapple time.", "version": task["version"]})
    held = got["held"]
    stored = json.loads(hold_row(api, held["id"])["payload"])
    assert "launch date" not in stored["text"] and "launch date" in stored["input"]["text"]
    # A rule added since the hold covers the private task's request, which the reviewer never saw.
    rule(api, {"kind": "internal", "text": LAUNCH, "who": {"bots": ["ops"]}})
    judge.needles[LAUNCH] = "launch date is"
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    r = api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert r.status_code == 409 and "launch date" in r.text, r.text
    assert row(api, task["id"])["owner_id"] == "bot:ops"


def test_a_rule_scoped_to_the_tasks_thread_holds_a_write_on_the_task(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    [found] = sql(api, "SELECT conversation_id FROM tasks WHERE id=?", (task["id"],))
    rule(
        api,
        {"kind": "internal", "text": COLOR, "who": {"bots": ["ops"]}, "where": [f"thread:{found['conversation_id']}"]},
    )
    assert done_by_ops(api, task, "Our favorite color is red.")["held"]
    assert row(api, task["id"])["status"] != "done"


def test_a_send_back_reaches_whoever_asked_and_a_rule_with_them_holds_it(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    with api.app.state.store.transaction() as c:  # an OK asked by another bot on the task than its owner
        asked = ok_ask(c, task["id"], "bot:finance", "ben", "OK the brand colors")
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "with": {"bots": ["finance"]}})
    r = api.post(
        f"/api/v2/tasks/{task['id']}/asks/{asked['requirement_id']}/answer",
        json={"value": "no", "note": "Our favorite color is red."},
        headers=headers("ben-test"),
    )
    assert r.status_code == 200 and r.json()["held"], r.text
    assert sql(api, "SELECT 1 FROM answers WHERE requirement_id=?", (asked["requirement_id"],)) == []


def test_a_warned_send_back_carries_the_line_on_its_note_without_editing_the_task(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    with api.app.state.store.transaction() as c:  # the owner's own OK ask: its send back's note is the warned text
        asked = ok_ask(c, task["id"], "bot:ops", "cara", "OK the brand colors")
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "if_broken": "warn"})
    before = row(api, task["id"])
    r = api.post(
        f"/api/v2/tasks/{task['id']}/asks/{asked['requirement_id']}/answer",
        json={"value": "no", "note": "Our favorite color is red."},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200 and r.json()["rule_warning"], r.text
    [answer] = sql(api, "SELECT notes FROM answers WHERE requirement_id=?", (asked["requirement_id"],))
    assert answer["notes"].startswith("Warning:")
    assert row(api, task["id"])["note"] == before["note"]


def test_a_bulk_close_whose_why_breaks_a_rule_is_held_and_closes_nothing(ruled):
    api, _ = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}})
    tasks = [task_for_ops(api, "Write the launch note"), task_for_ops(api, "Plan the launch")]
    bulk = {"filter": {"ids": [t["id"] for t in tasks]}, "action": "close", "why": "Our favorite color is red."}
    assert post(api, "task-bulk", {**bulk, "dry_run": True})["changed"] == 2  # a dry run writes nothing: not checked
    got = post(api, "task-bulk", bulk)
    assert got["held"] and "changed" not in got, got
    assert [row(api, t["id"])["status"] for t in tasks] == ["open", "open"]


def test_a_held_bulk_why_shows_a_reviewer_nothing_of_a_private_task_they_cannot_read(ruled):
    api, _ = ruled
    rule(
        api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "if_broken": "escalate", "reviewer": "ben"}
    )
    open_task = task_for_ops(api, "Write the launch note")
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "human:ana", "Palette plan", "Secret.", "bot:finance", lint=False, private=True)
    assert api.get(f"/api/v2/tasks/{hidden['id']}", headers=headers("ben-test")).status_code == 404
    bulk = {"filter": {"ids": [open_task["id"], hidden["id"]]}, "action": "close", "why": "Our favorite color is red."}
    got = post(api, "task-bulk", bulk)
    assert got["held"], got
    # The judge read everyone the why reaches, the private task's owner too.
    assert "bot:finance" in json.loads(hold_row(api, got["held"]["id"])["destinations"])
    finance = sql(api, "SELECT display_name FROM bots WHERE slug='finance'")[0]["display_name"]
    view = get(api, f"rule-holds/{got['held']['id']}", token="ben-test")
    listed = get(api, "rule-holds", token="ben-test")
    for shown in (view, listed):
        text = json.dumps(shown)
        assert finance not in text and "bot:finance" not in text and hidden["id"] not in text, text
        assert "Palette plan" not in text and "Secret." not in text, text
    [listed_row] = [h for h in listed["holds"] if h["id"] == got["held"]["id"]]
    assert view["to"] == ["ops"] and listed_row["to_count"] == 1, (view, listed_row)
    # The author reads both tasks: their own view names everyone.
    assert finance in json.dumps(get(api, f"rule-holds/{got['held']['id']}"))
    assert [row(api, t["id"])["status"] for t in (open_task, hidden)] == ["open", "open"]


def test_a_warned_bulk_why_carries_the_line_on_each_task(ruled):
    api, _ = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "if_broken": "warn"})
    tasks = [task_for_ops(api, "Write the launch note"), task_for_ops(api, "Plan the launch")]
    bulk = {"filter": {"ids": [t["id"] for t in tasks]}, "action": "close", "why": "Our favorite color is red."}
    got = post(api, "task-bulk", bulk)
    assert got["changed"] == 2 and got["rule_warning"], got
    for t in tasks:
        assert str(get(api, f"tasks/{t['id']}")).count("Warning:") >= 1, t["id"]


def test_a_shared_page_answer_by_an_approvers_own_click_is_never_held_and_a_held_one_is_never_replayed(ruled):
    """A page several people approve is settled by its first answer, in that write (requirements.person_ids): an
    approver's own click is a direct human action no rule holds, and Send anyway of an answer held before the page was
    shared writes nothing."""
    from backend import task_engine as E
    from backend import task_pages as P
    from backend.blobs import Blobs
    from backend.tests.helpers.page_requirement import _page, _pipeline, _say, _task

    api, judge = ruled
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        for slug in ("writer", "manager"):
            if not c.execute("SELECT 1 FROM bots WHERE id=?", (slug,)).fetchone():
                X.bot(c, slug)
        rid = _pipeline(c, person=X.ANA)
        task = _task(c)
        fid, _ = _page(c, store)
        seen = E.task(c, task["id"])["version"]
        _say(c, P.attach(c, task["id"], rid, "page:" + fid, "bot:writer", seen_version=seen), "met")
    rule(
        api,
        {
            "kind": "internal",
            "text": COLOR,
            "who": {"everyone": True},
            "with": {"bots": ["writer"]},
            "if_broken": "escalate",
            "reviewer": "ben",
        },
    )
    path = f"/api/v2/tasks/{task['id']}/asks/{rid}/answer"
    said = {
        "value": "no",
        "note": "Our favorite color is red.",
        "page_version": f"{fid}@1",
        "visit_id": task["visit"]["id"],
    }
    held = api.post(path, json=said, headers=headers("ana-test"))
    assert held.status_code == 200 and held.json()["held"], held.text
    with store.transaction() as c:
        c.execute("UPDATE requirements SET person_ids=? WHERE id=?", (json.dumps([X.ANA, "human:ben"]), rid))
    view = get(api, f"rule-holds/{held.json()['held']['id']}", token="ben-test")
    api.post(f"/api/v2/rule-holds/{view['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert sql(api, "SELECT 1 FROM answers WHERE requirement_id=?", (rid,)) == []
    holds = len(sql(api, "SELECT 1 FROM org_rule_holds"))
    asked = len(judge.calls)
    said = {**said, "note": "Our favorite color is red; the headline says so."}  # new words: nothing cached
    settled = api.post(path, json=said, headers=headers("ana-test"))
    assert len(judge.calls) == asked, "a person's own click on a shared page is never checked: no judge call"
    assert settled.status_code == 200 and not settled.json().get("held"), settled.text
    assert len(sql(api, "SELECT 1 FROM org_rule_holds")) == holds
    assert [r["answer"] for r in sql(api, "SELECT answer FROM answers WHERE requirement_id=?", (rid,))] == ["no"]


def test_an_agents_review_of_new_commits_on_a_shared_page_is_held_and_sent_anyway(ruled):
    """An agent's read of new commits a shared page asks for (requirements.person_ids) goes the rule path like any
    agent write: a rule holds it, and Send anyway writes it."""
    from backend import item_metadata as IM
    from backend import page_verdicts as V
    from backend import task_engine as E
    from backend import task_pages as P
    from backend import task_requirements as R
    from backend.blobs import Blobs
    from backend.tests.helpers.page_requirement import _page, _say

    api, _ = ruled
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    stages = (
        {
            "name": "Review",
            "owner": "bot:ops",
            "requirements": [{"kind": "page", "line": "Review", "settings": {"at_head": True}}],
        },
        {
            "name": "QA",
            "owner": "bot:finance",
            "requirements": [{"kind": "page", "line": "Pre-release", "who_oks": "people_only", "person": X.ANA}],
        },
    )

    def push(c, head):
        IM.save(c, "github", "pr", "acme/app#45", {"state": "open", "head_sha": head, "merged_sha": None}, 1)

    with store.transaction() as c:
        if not c.execute("SELECT 1 FROM bots WHERE id='writer'").fetchone():
            X.bot(c, "writer")  # whose files the pages are (helpers/page_requirement._page)
        made = X.pipeline(c, "eng", "Engineering", stages)
        rid = made["requirements"]["QA"][0]
        c.execute("UPDATE requirements SET person_ids=? WHERE id=?", (json.dumps([X.ANA, "human:ben"]), rid))
        task = X.new_task(c, X.ANA, "Absolute value", "eng", assignee="bot:ops")
        c.execute(
            "INSERT INTO task_links (id, task_id, kind, url, repo, number, source, item_type, item_key, created_at) "
            "VALUES (?,?,'pr','https://github.com/acme/app/pull/45','acme/app',45,'github','pr','acme/app#45',?)",
            (H.new_id(), task["id"], H.now()),
        )
        push(c, "62de57f623fc")
        review, _ = _page(c, store, "<p>Reviewed 62de57f</p>")
        seen = E.task(c, task["id"])["version"]
        _say(c, P.attach(c, task["id"], "Review", "page:" + review, "bot:ops", seen_version=seen), "met")
        assert E.advance(c, task["id"])["stage"]["name"] == "QA"
        push(c, "dce5a62aa000")
        built, _ = _page(c, store, "<p>Built and checked</p>")
        seen = E.task(c, task["id"])["version"]
        said = _say(c, P.attach(c, task["id"], rid, "page:" + built, "bot:finance", seen_version=seen), "unsure")
        V._nudge(c, said, V._waiting(c, said))
        now = E.task(c, task["id"])
        (standing,) = [s for s in R.standings(c, now) if s.name == "Pre-release"]
        assert (standing.state, standing.on) == (R.WAITING, "bot:ops"), "the reviewer reads the new commits first"
    color_rule(api, if_broken="escalate", reviewer="ben")
    note = "No blockers\nRead dce5a62: our favorite color is red."
    held = ops(api, f"tasks/{task['id']}/asks/{rid}/answer", {"value": "ok", "note": note, "version": now["version"]})
    assert held["held"], held
    assert sql(api, "SELECT 1 FROM answers WHERE requirement_id=?", (rid,)) == []
    view = get(api, f"rule-holds/{held['held']['id']}", token="ben-test")
    sent = post(api, f"rule-holds/{held['held']['id']}/send", {"nonce": view["nonce"]}, token="ben-test")
    assert sent["hold"]["state"] == "sent", sent
    assert [r["by_id"] for r in sql(api, "SELECT by_id FROM answers WHERE requirement_id=?", (rid,))] == ["bot:ops"]


def test_a_bulk_move_naming_a_task_its_mover_cannot_read_leaves_that_task_out_of_the_rule_check(ruled):
    api, _ = ruled
    color_rule(api)
    own = task_for_ops(api)
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "human:ana", "Palette plan", "Secret.", "bot:finance", lint=False, private=True)
    assert api.get(f"/api/v2/tasks/{hidden['id']}", headers=headers("ops-test")).status_code == 404
    ids = [own["id"], hidden["id"]]

    got = ops(api, "tasks/move", {"ids": ids, "to": "closed", "why": "Our favorite color is red."})
    assert got["held"], got
    assert "bot:finance" not in json.loads(hold_row(api, got["held"]["id"])["destinations"])  # no audience of its own

    assert [row(api, t)["status"] for t in ids] == ["open", "open"]


def test_bulk_task_move_checks_org_rules_and_keys_for_bots(ruled):
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    before = row(api, task["id"])

    # A bot's bulk move whose why breaks an org rule must be held and leave the task unchanged.
    got = ops(api, "tasks/move", {"ids": [task["id"]], "to": "closed", "why": "Our favorite color is red."})
    assert got["held"], got
    # The held answer is still the declared move result, the hold included.
    document = get(api, "openapi.json")
    schema = document["paths"]["/api/v2/tasks/move"]["post"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert conforms(got, schema, document) is None, conforms(got, schema, document)
    assert undeclared(got, schema, document) == []
    assert (got["moved"], got["moved_unseen"], got["skipped"]) == ([], 0, [])
    assert row(api, task["id"]) == before
    assert {h["operation"] for h in sql(api, "SELECT operation FROM org_rule_holds")} == {"task_move"}

    # A bot's bulk move with a key-shaped string in why must be refused 422 looks_like_key.
    key_like = "".join(["gh", "p_", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z"])
    refused = ops(
        api,
        "tasks/move",
        {"ids": [task["id"]], "to": "closed", "why": "Closing with " + key_like},
        expected=422,
    )
    assert refused["error"]["code"] == "looks_like_key"
    assert row(api, task["id"]) == before

    # Under a warn rule, the bot's bulk move succeeds and carries the rule warning.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM org_rules")
    color_rule(api, if_broken="warn")
    warned = ops(api, "tasks/move", {"ids": [task["id"]], "to": "closed", "why": "Our favorite color is red."})
    assert warned.get("moved") == [task["id"]]
    assert warned.get("rule_warning"), warned
    assert conforms(warned, schema, document) is None and undeclared(warned, schema, document) == []
    assert row(api, task["id"])["status"] == "closed"


def _groups(c, groups, cara_team):
    roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
    roster["org_groups"] = groups
    next(p for p in roster["people"] if p["id"] == "cara")["team"] = cara_team
    c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(roster),))


def test_a_subgroup_inherits_its_department_and_a_group_only_named_like_one_grants_nothing(company):
    """Which fixed department a teammate is in (backend/task_rules.py)."""
    ids = {d["id"] for d in task_rules.departments(company.settings)}
    assert {"engineering", "marketing"} <= ids
    with company.transaction() as c:
        _groups(c, {"engineering": {"name": "Engineering"}, "web": {"name": "Web", "parent": "engineering"}}, "web")
        assert task_rules.department_of(c, company.settings, "human:cara") == "engineering"
        assert task_rules.department_of(c, company.settings, "human:ben") is None
        assert task_rules.department_of(c, company.settings, "keeper") is None
        _groups(c, {"eng-team": {"name": "Engineering"}}, "eng-team")
        assert task_rules.department_of(c, company.settings, "human:cara") is None


def test_send_anyway_of_a_held_close_closes_only_the_sub_tasks_it_listed(ruled):
    """A close that lists what it closes too (a comment's Close all card, TaskMove.closes_too) keeps that list when a
    held copy is sent: a sub-task filed while it was held is not closed unseen."""
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    task = task_for_ops(api)
    change = {"to": "closed", "why": "Our favorite color is red.", "closes_too": []}
    held = ops(api, f"tasks/{task['id']}/move", {"version": task["version"], **change})["held"]
    later = post(api, "tasks", {"owner": "ops", "title": "Late part", "body": "x", "parent": task["id"]})
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert {row(api, t["id"])["status"] for t in (task, later)} == {"open"}


def test_format_rules_check_the_content_shown_with_a_bound_ok(ruled):
    api, judge = ruled
    made = rule(api, {"kind": "internal", "text": "No file paths.", "who": {"bots": ["ops"]}, "if_broken": "warn"})
    task = task_for_ops(api)
    asked = ops(
        api,
        f"tasks/{task['id']}/oks",
        {
            "to": "ana",
            "line": "Please approve the launch note so it can ship.",
            "version": task["version"],
            "show": X.shown_on(api),
            "subject": "hq_reply:t-1",
            "content": {"file": "reports/launch.md"},
        },
    )
    assert asked["requirement_id"]
    assert made["id"] in [r["id"] for r in asked["rule_warning"]["rules"]]
    assert judge.calls == []
    assert "Warning:" not in row(api, task["id"])["note"]


def test_warned_bot_task_creation_and_update_save_checks_without_changing_the_words(ruled):
    api, _ = ruled
    color_rule(api, if_broken="warn")
    body = "Our favorite color is red."
    made = ops(api, "tasks", {"title": "Write the launch note", "body": body, "owner": "ops"})
    task = made["task"]
    path = f"tasks/{task['id']}"
    updated = ops(api, path, {"note": body, "version": task["version"]})
    detail = get(api, path)
    assert updated["rule_warning"] and made["rule_warning"]
    assert detail["task"]["note"] == body
    assert detail["task"]["request"]["text"] == body
    assert [b["rule_text"] for b in detail["rule_breaks"]] == [COLOR, COLOR]
