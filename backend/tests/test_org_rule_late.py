"""Org rule checks after the write (backend/org_rule_check.py `late`): when every rule a comment, a done note or a
person's ask meets only warns, the write is saved and answered first and its one check runs right after. A broken rule
then puts today's warning line on the saved words and tells the author; a check that cannot run records the same
`rules.unchecked`; a rule that can hold still holds before anything is saved."""

import json
import threading
import time

from backend import org_rule_check as K
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.org_rule_check import (  # noqa: F401 - fixtures
    COLOR,
    checked_after,
    color_rule,
    events,
    not_a_friday,
    notes_to,
    ruled,
    sql,
    task_for_ops,
)
from backend.tests.helpers.org_rules import rule
from backend.tests.helpers.wait import wait_for


EVERYONE = {"everyone": True}
SAFE = "Draft is in progress."
BROKEN = "Fun fact: our favorite color is red."


def settle(api):
    """Every late check queued so far, run now (the drain thread may already have run some)."""
    return K.drain_late(api.app.state.store, api.app.state.judge)


def everyone_rule(api, if_broken="warn"):
    return rule(api, {"kind": "internal", "text": COLOR, "who": EVERYONE, "if_broken": if_broken})


def comment(api, task, text, token="ops-test", key=None):
    r = api.post(f"/api/v2/tasks/{task['id']}/comments", json={"text": text}, headers=headers(token, key))
    assert r.status_code == 200, r.text
    return r.json()


def body_of(api, message_id):
    return sql(api, "SELECT body FROM messages WHERE id=?", (message_id,))[0]["body"]


def detail(rows):
    return [json.loads(r["detail"]) for r in rows]


def test_writes_under_a_warn_rule_answer_without_waiting_for_the_judge(ruled, monkeypatch):
    """AC-1 and AC-6: a comment, a bot's done note and a person's ask each answer while the judge has not answered."""
    api, judge = ruled
    everyone_rule(api)
    task = task_for_ops(api)  # a new task is not left for later yet: checked before it is made
    before = len(judge.calls)
    # The judge answers only once the test releases it, after every write has answered. A write that waited for it
    # would wait out the hold instead (30 s), and that check would say it was never released.
    judge.hold, judge.hold_for = threading.Event(), 30
    asked_on, ask = [], K._ask

    def asking(*args, **kwargs):
        asked_on.append(threading.current_thread().name)  # the thread that waits for the answer
        return ask(*args, **kwargs)

    monkeypatch.setattr(K, "_ask", asking)
    try:
        comment(api, task, SAFE)
        asked = post(
            api, f"tasks/{task['id']}/asks", {"to": "ben", "line": "OK the draft?", "kind": "ok", "version": 1}
        )
        version = sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"]
        done = api.post(
            f"/api/v2/tasks/{task['id']}/done",
            json={"version": version, "note": "Done: the draft is in."},
            headers=headers("ops-test"),
        )
        assert done.status_code == 200, done.text
        assert asked["requirement_id"] and "rule_warning" not in done.json()
    finally:
        judge.hold.set()
    settle(api)
    assert len(judge.calls) - before == 3  # each write checked once, after it was saved
    assert judge.released == [True] * 3, "a write waited for the judge"
    # Waited for on the drain thread (or by `settle` here), never in a request: the write was answered first.
    # `judge.locked` is no guide here: the next request's write may be queued while the drain thread asks.
    assert set(asked_on) <= {"org-rule-late", threading.main_thread().name}, asked_on
    assert sql(api, "SELECT count(*) AS n FROM org_rule_late")[0]["n"] == 0


def test_a_broken_warn_rule_puts_todays_line_on_the_saved_comment_and_saves_the_break_for_a_person(ruled):
    """AC-2: the line lands on the saved words and the comment is saved once. The bot gets no note: the break is saved
    for a person to answer, and their "Yes, block" is what it hears (backend/rule_breaks.py)."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    made = comment(api, task, BROKEN)
    assert "rule_warning" not in made
    settle(api)
    mid = made["comment"]["id"]
    assert body_of(api, mid).startswith("Warning:") and body_of(api, mid).endswith(BROKEN)
    assert len(sql(api, "SELECT id FROM messages WHERE body LIKE ?", (f"%{BROKEN}%",))) == 1
    assert sql(api, "SELECT body FROM notes WHERE to_actor='bot:ops'") == []
    assert [b["message_id"] for b in sql(api, "SELECT message_id FROM org_rule_breaks")] == [mid]
    assert detail(events(api, "rules.warned"))[-1]["late"] is True
    assert len(judge.calls) == 1


def test_a_late_warning_reaches_a_done_note_and_a_persons_ask(ruled):
    """AC-2 for done and asks: the line goes where today's does (the done note; before the task's note for an ask),
    and a person is told with a notice."""
    api, _ = ruled
    everyone_rule(api)
    task = task_for_ops(api)
    post(
        api,
        f"tasks/{task['id']}/asks",
        {"to": "ben", "line": "Is our favorite color is red okay?", "kind": "ok", "version": 1},
    )
    settle(api)
    note = sql(api, "SELECT note FROM tasks WHERE id=?", (task["id"],))[0]["note"]
    assert note.startswith("Warning:")
    told = sql(api, "SELECT body FROM messages WHERE kind='notice' AND body LIKE '%delivered with a warning%'")
    assert told
    version = sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"]
    r = api.post(
        f"/api/v2/tasks/{task['id']}/done",
        json={"version": version, "note": "Done: favorite color is red."},
        headers=headers("ops-test"),
    )
    assert r.status_code == 200 and "rule_warning" not in r.json(), r.text
    settle(api)
    said = sql(api, "SELECT notes FROM answers ORDER BY rowid DESC LIMIT 1")[0]["notes"]
    assert said.startswith("Warning:") and said.endswith("Done: favorite color is red.")


def test_a_block_rule_or_a_mix_with_one_still_holds_before_anything_is_saved(ruled):
    """AC-3: a rule that can hold is checked before the write, alone or beside a warn rule."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    color_rule(api, if_broken="block")
    task = task_for_ops(api)
    held = comment(api, task, BROKEN)
    assert held["held"]
    assert sql(api, "SELECT id FROM messages WHERE body LIKE ?", (f"%{BROKEN}%",)) == []
    assert sql(api, "SELECT count(*) AS n FROM org_rule_late")[0]["n"] == 0
    assert len(judge.calls) == 1


def test_a_bots_ask_under_warn_rules_is_saved_first_and_checked_right_after(ruled):
    """A bot's ask (here an OK of what it shows) that only Warn rules meet is saved without waiting for the judge, and
    the one check left for after it tells the bot on its next run (spec "Bots' questions checked after save"); a Warn
    rule never stops it (task_rule_gate `covering`)."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/asks",
        json={
            "to": "ana",
            "line": "Is our favorite color is red okay?",
            "kind": "ok",
            "show": X.shown_on(api),
            "version": task["version"],
        },
        headers=headers("ops-test"),
    )
    assert r.status_code == 200 and "rule_warning" not in r.json(), r.text
    assert r.json()["requirement_id"]
    checked_after(api)
    assert len(judge.calls) == 1
    assert [n for n in notes_to(api) if COLOR in n], notes_to(api)


def test_a_judge_that_fails_after_the_write_keeps_it_and_records_it_unchecked(ruled):
    """AC-4: the write stays as saved, with the same `rules.unchecked` record as a check before the write makes."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    judge.fail = RuntimeError("down")
    made = comment(api, task, BROKEN)
    settle(api)
    assert body_of(api, made["comment"]["id"]) == BROKEN
    [unchecked] = detail(events(api, "rules.unchecked"))
    assert unchecked["operation"] == "comment" and unchecked["reason"] == "error" and unchecked["late"] is True
    assert events(api, "rules.warned") == []


def test_a_busy_burst_never_uses_up_a_late_check(ruled, monkeypatch):
    """Every call slot busy while other writes keep coming: each write starts a drain pass, but a waiting check is kept
    until a slot frees, then checked, and its warning line lands. Nothing is recorded unchecked meanwhile."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    monkeypatch.setattr(K, "_ask", lambda *a, **k: (None, "busy"))
    made = comment(api, task, BROKEN)
    for n in range(6):
        comment(api, task, f"Safe note {n}.")
        settle(api)
    assert sql(api, "SELECT count(*) AS n FROM org_rule_late")[0]["n"] == 7
    assert events(api, "rules.unchecked") == []
    monkeypatch.undo()
    api.app.state.judge = judge
    settle(api)
    assert body_of(api, made["comment"]["id"]).startswith("Warning:")
    assert events(api, "rules.unchecked") == []


def test_a_late_check_busy_past_a_minute_is_recorded_unchecked(ruled, monkeypatch):
    """A check that found no free slot for LATE_BUSY_SECONDS after its write gives up: the write stays as saved, with
    the same `rules.unchecked` (reason `busy`) a check that cannot run records."""
    api, _ = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    monkeypatch.setattr(K, "_ask", lambda *a, **k: (None, "busy"))
    made = comment(api, task, BROKEN)
    settle(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rule_late SET created_at=?", (K.H.shift(K.H.now(), seconds=-K.LATE_BUSY_SECONDS - 1),))
    settle(api)
    assert sql(api, "SELECT count(*) AS n FROM org_rule_late")[0]["n"] == 0
    assert body_of(api, made["comment"]["id"]) == BROKEN
    [unchecked] = detail(events(api, "rules.unchecked"))
    assert unchecked["reason"] == "busy" and unchecked["late"] is True


def test_a_late_warning_skips_a_task_note_changed_since_the_ask(ruled):
    """An ask's line goes before the task's note it saved; a note changed before the check ends keeps no line."""
    api, judge = ruled
    everyone_rule(api)
    task = task_for_ops(api)
    judge.hold = threading.Event()  # the check answers only once the note has changed
    try:
        post(
            api,
            f"tasks/{task['id']}/asks",
            {"to": "ben", "line": "Is our favorite color is red okay?", "kind": "ok", "version": 1},
        )
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE tasks SET note='Rewritten since.' WHERE id=?", (task["id"],))
    finally:
        judge.hold.set()
    settle(api)
    assert sql(api, "SELECT note FROM tasks WHERE id=?", (task["id"],))[0]["note"] == "Rewritten since."


def test_two_hundred_comments_with_retries_are_saved_once_each_in_order(ruled):
    """AC-5: 200 comments on one task, each sent again with its Idempotency-Key: saved once, in order, each retry
    answered as the first was, and each checked once."""
    api, judge = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    for n in range(200):
        key = f"p01-comment-{n}"
        first = comment(api, task, f"Step {n} is done.", key=key)
        again = comment(api, task, f"Step {n} is done.", key=key)
        assert again["comment"]["id"] == first["comment"]["id"]
    settle(api)
    said = [
        r["body"] for r in sql(api, "SELECT body FROM messages WHERE body LIKE 'Step % is done.' ORDER BY rowid", ())
    ]
    assert said == [f"Step {n} is done." for n in range(200)]
    assert len(judge.calls) == 200


def test_a_late_check_starts_on_its_own_once_the_write_commits(ruled):
    """AC-2's "within 10 s" without the scheduler: the write's commit starts the drain thread, nobody drains by hand."""
    api, _ = ruled
    color_rule(api, if_broken="warn")
    task = task_for_ops(api)
    mid = comment(api, task, BROKEN)["comment"]["id"]
    wait_for(lambda: body_of(api, mid).startswith("Warning:"), "the late check wrote its warning within 10 s")
