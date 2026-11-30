"""Helpers that other tests share, moved out of test_org_rule_check.py so they import no test file."""

import json
import pytest
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.org_rules import org, rule


COLOR = "Never tell anyone Acme's favorite color."


NEEDLE = "favorite color is"


class Judge:
    """Answers rule-check@1: a rule is broken when the output holds that rule's needle. It notes whether the store's
    write lock was held when it was asked, which must never happen. A rule-part@1 call is not noted: it runs on its
    own thread, started from the hold's after-commit hook while the committing thread still holds the gate (released
    after the hooks), so a queued write then is that other thread's, not the part call's."""

    def __init__(self, store, needles=None):
        self.store, self.needles = store, dict(needles or {COLOR: NEEDLE})
        self.calls, self.locked, self.fail, self.hold = [], [], None, None
        # Each rule check held on `hold`: True when the test released it, False when it gave up after `hold_for` s.
        self.released, self.hold_for = [], 5
        self.parts, self.part_fail = [], None  # rule-part@1's calls, kept apart: `calls` are the rule checks
        self.part_gate = None  # a threading.Event the part call waits on, to hold it back (a slow call)

    def part(self, state, questions):
        """Answers rule-part@1: the first part that holds a needle, else `whole`."""
        self.parts.append({"state": state, "questions": questions})
        if self.part_gate is not None:
            self.part_gate.wait(10)
        if self.part_fail:
            raise self.part_fail
        needles = [n.lower() for n in self.needles.values()]
        hit = next((p["id"] for p in state["parts"] if any(n in p["text"].lower() for n in needles)), "whole")
        answers = {qid: {"type": "choice", "choice": hit, "confidence": 0.9} for qid in questions}
        return {"model": "jev-1.14", "usage": {"input_tokens": 120, "output_tokens": 0}, "ms": 30, "answers": answers}

    def __call__(self, state, questions, label=None):
        if str(label or "").startswith("rule-part@"):
            return self.part(state, questions)
        self.locked.append(bool(self.store.writer.queue))
        self.calls.append({"state": state, "questions": questions, "label": label})
        if self.hold:
            self.released.append(self.hold.wait(self.hold_for))
        if self.fail:
            raise self.fail
        text = (state["output"] + " " + json.dumps(state.get("context") or {})).lower()
        answers = {}
        for rule_row in state["rules"]:
            broken = any(key in rule_row["text"] and needle.lower() in text for key, needle in self.needles.items())
            answers[rule_row["id"]] = {"type": "noul", "noul": 0.95 if broken else 0.05}
        return {"model": "jev-1.14", "usage": {"input_tokens": 300, "output_tokens": 0}, "ms": 40, "answers": answers}


@pytest.fixture
def ruled(api):
    org(api)
    judge = Judge(api.app.state.store)
    api.app.state.judge = judge
    yield api, judge
    # A write a rule holds starts its part call on its own thread once the hold commits, and that thread holds a pooled
    # read while it asks. A test ending right after a held write can leave it running past the connection guard's 2 s
    # join on a busy runner (merge queue run 45962302481). Wait for it before the guard checks.
    from backend import org_rule_check

    org_rule_check.settle_parts()


def color_rule(api, if_broken="block", **more):
    return rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": ["ops"]}, "if_broken": if_broken, **more})


def say(api, text, to="ana", token="ops-test", settle=True, **more):
    r = api.post("/api/v2/messages", json={"to": to, "text": text, **more}, headers=headers(token))
    assert r.status_code == 200, r.text
    if settle:
        from backend import org_rule_check

        org_rule_check.settle_parts()  # a held write's part call runs after it: let it finish
    return r.json()


def sql(api, query, args=()):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(query, args)]


def events(api, action):
    return sql(api, "SELECT actor, target, detail FROM events WHERE action=? ORDER BY rowid", (action,))


def bodies(api, text):
    return sql(api, "SELECT id FROM messages WHERE body LIKE ?", (f"%{text}%",))


def hold_row(api, hold_id):
    return sql(api, "SELECT * FROM org_rule_holds WHERE id=?", (hold_id,))[0]


def chat(api, text, to="finance", token="ops-test"):
    r = api.post(f"/api/v2/chat/{to}", json={"text": text}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(autouse=True)
def not_a_friday(monkeypatch):
    """Autouse wherever it is imported. A Friday's update must be a week in review (updates.kind_for); these tests post daily ones, so pin a Tuesday."""
    from backend import updates as _updates

    monkeypatch.setattr(_updates, "today", lambda at=None: "2026-09-29")


def checked_after(api):
    """Run the rule checks left for after their writes (org_rule_check `late`), as the drain thread does: a bot's ❓
    under Warn rules only is checked right after it is saved."""
    from backend import org_rule_check

    org_rule_check.drain_late(api.app.state.store, api.app.state.judge)


def notes_to(api, bot="ops"):
    """Tico's notes for a bot's next run, oldest first."""
    return [n["body"] for n in sql(api, "SELECT body FROM notes WHERE to_actor=? ORDER BY rowid", (f"bot:{bot}",))]


def task_for_ops(api, title="Write the launch note"):
    return post(api, "tasks", {"owner": "ops", "title": title, "body": "Draft it."})


def hand_over(api):
    """An automation of ops that assigns its run's task to Ana."""
    step = {"id": "a", "type": "action", "do": "assign", "args": {"owner": "ana"}}
    return post(
        api,
        "automations",
        {"name": "Hand", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": [step]},
    )["id"]


LAUNCH = "Never share the launch date."
