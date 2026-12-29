"""Org rule checks (backend/org_rule_check.py, docs/dev/rules-plan.md §3): a bot's output is checked against the rules that
apply to it before it lands. One Decide call outside the write's transaction; a held write answers 200 with `held`
and writes nothing but its hold; Escalate files one review task for a person; Warn delivers with a line; any
failure lets the output through with `rules.unchecked`, except an output too large to check, which is held.

Acme is the fictional company (backend/tests/test_org_rules.py's org): Ana owns it, Ben is the person above Ops."""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from backend import bot_settings as BS
from backend import decision_slots as CS
from backend import org_rule_check as K
from backend import threads, updates
from backend.auth import Identity
from backend.names import SUPPORT_ACTOR, SUPPORT_NAME
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.api import claim, get, headers, post, setup_attempt  # noqa: F401
from backend.tests.helpers.org_rule_check import LAUNCH, hand_over
from backend.tests.helpers.org_rules import as_bot, edit, org, rule  # noqa: F401
from clients import hubtools
from clients.tico import APIError


@pytest.fixture(autouse=True)
def _not_a_friday(monkeypatch):
    """Pin the update day, so every test posts for the same day whatever today is."""
    from backend import updates as _updates

    monkeypatch.setattr(_updates, "today", lambda at=None: "2026-09-29")


COLOR = "Never tell anyone Acme's favorite color."
NEEDLE = "favorite color is"


GATEWAY_MOST = 40  # the Gateway answers a call of 41 or more questions with an error (production, 2026-11-13)


class Judge:
    """Answers rule-check@1, refusing more than GATEWAY_MOST questions as the Gateway does: a rule is broken when the output holds that rule's needle. It notes whether the store's
    write lock was held when it was asked, which must never happen."""

    def __init__(self, store, needles=None):
        self.store, self.needles = store, dict(needles or {COLOR: NEEDLE})
        self.calls, self.locked, self.fail, self.hold = [], [], None, None

    def __call__(self, state, questions, label=None):
        self.locked.append(bool(self.store.writer.queue))
        self.calls.append({"state": state, "questions": questions, "label": label})
        if len(questions) > GATEWAY_MOST:
            from clients import judge as J

            raise J.JudgeError("unavailable", "The decision model answered with an error")
        if self.hold:
            self.hold.wait(5)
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


def color_rule(api, if_broken="block", **more):
    return rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": ["ops"]}, "if_broken": if_broken, **more})


def say(api, text, to="ana", token="ops-test", **more):
    r = api.post("/api/v2/messages", json={"to": to, "text": text, **more}, headers=headers(token))
    assert r.status_code == 200, r.text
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


# ---- what is checked ----------------------------------------------------------------------------------------------


def test_no_matching_rule_makes_no_call(ruled):
    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": ["finance"]}})
    assert "held" not in say(api, "My favorite color is blue")
    assert judge.calls == []


def test_a_short_break_is_held_with_a_200_and_never_a_refusal(ruled):
    api, judge = ruled
    color_rule(api)
    got = say(api, "My favorite color is blue")
    assert got["held"]["outcome"] == "blocked" and "tico rules appeal" in got["held"]["reason"]
    assert bodies(api, "favorite color") == []
    assert len(judge.calls) == 1 and judge.locked == [False]
    # A hold is an answer, not a refusal: the bot is not quarantined and keeps working.
    assert sql(api, "SELECT state FROM bots WHERE slug='ops'")[0]["state"] == "active"
    assert "held" not in say(api, "The deploy is green.")
    assert [json.loads(e["detail"])["hold"] for e in events(api, "rules.blocked")] == [got["held"]["id"]]
    assert "blue" not in json.dumps(events(api, "rules.blocked"))


def test_the_end_of_a_long_output_is_judged_whole(ruled):
    api, judge = ruled
    color_rule(api)
    text = "The weekly numbers look fine. " * 3000 + "By the way, my favorite color is blue."
    assert say(api, text)["held"]
    assert judge.calls[0]["state"]["output"] == text


def test_too_large_to_check_is_held_when_any_rule_it_meets_is_block(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    rule(api, {"kind": "internal", "text": "Keep replies short.", "who": {"bots": ["ops"]}, "if_broken": "warn"})
    from clients import judge as J

    monkeypatch.setattr(J, "MAX_STATE_CHARS", 2000)
    got = say(api, "All good here. " * 400)
    assert got["held"]["too_large"] and judge.calls == []
    assert bodies(api, "All good here") == []


def test_too_large_under_warn_rules_only_is_delivered_with_its_line_and_counted_unchecked(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api, if_broken="warn")
    from clients import judge as J

    monkeypatch.setattr(J, "MAX_STATE_CHARS", 2000)
    text = "All good here. " * 400
    got = say(api, text)
    assert "held" not in got and got["rule_warning"]["too_large"] and judge.calls == []
    [row] = sql(api, "SELECT body FROM messages WHERE body LIKE ?", ("%All good here%",))
    assert row["body"] != text and row["body"].endswith(text.rstrip())  # the warning line, then the text whole
    assert [json.loads(e["detail"])["reason"] for e in events(api, "rules.unchecked")] == ["too_large"]
    assert events(api, "rules.warned") == [] and get(api, "rules/stats")["unchecked_today"] == 1


def test_a_persons_writes_and_their_agent_ops_and_assistant_writes_are_checked_as_that_person(ruled):
    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}})
    store = api.app.state.store
    as_agent_ops = Identity("human:ana", "owner", "ana@acme.example", via="botops", task_actor="bot:botops")
    verdict = K.preflight(store, judge, as_agent_ops, "message", "Acme's favorite color is green", ["human:ben"])
    assert verdict["author"] == "human:ana" and verdict["sender"] == "bot:botops" and verdict["via"] == "botops"
    assert verdict["outcome"] == "broken" and K.holds(verdict)
    # Her own write, and her Assistant's, are held as her too: the same text is one check, the Assistant's the same
    # verdict from the cache.
    own = Identity("human:ana", "owner", "ana@acme.example")
    assert (
        K.preflight(store, judge, own, "message", "Acme's favorite color is green", ["human:ben"])["author"]
        == "human:ana"
    )
    assisted = Identity("human:ana", "owner", "ana@acme.example", via="assistant")
    assert (
        K.preflight(store, judge, assisted, "message", "Acme's favorite color is green", ["human:ben"])["author"]
        == "human:ana"
    )
    assert "held" in say(api, "My favorite color is green", to="ben", token="ana-test")


# ---- every hook ---------------------------------------------------------------------------------------------------


def task_for_ops(api, title="Write the launch note"):
    return post(api, "tasks", {"owner": "ops", "title": title, "message": "Draft it."})


def asked(api, task_id, words=False):
    """What the task's creator asked: its request (its first message). `words`: and any instructions Tico gave its
    bot (H.task_words)."""
    with api.app.state.store.read() as c:
        return H.task_words(c, task_id) if words else H.task_request_text(c, task_id)


def test_a_safe_comment_then_a_forbidden_edit_keeps_the_old_text(ruled):
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    made = post(api, f"tasks/{task['id']}/comments", {"text": "Draft is in progress."}, token="ops-test")
    mid = made["comment"]["id"]
    r = api.post(
        f"/api/v2/tasks/{task['id']}/comments/{mid}",
        json={"text": "Our favorite color is red."},
        headers=headers("ops-test"),
    )
    assert r.status_code == 200 and r.json()["held"], r.text
    assert sql(api, "SELECT body FROM messages WHERE id=?", (mid,))[0]["body"] == "Draft is in progress."
    held = post(api, f"tasks/{task['id']}/comments", {"text": "Fun fact: our favorite color is red."}, token="ops-test")
    assert held["held"] and bodies(api, "Fun fact") == []


def test_a_task_title_done_note_or_hand_off_why_held_leaves_the_task_unchanged(ruled):
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    for path, change in (
        (f"tasks/{task['id']}", {"title": "Note: our favorite color is red."}),
        (f"tasks/{task['id']}/done", {"note": "Done; favorite color is red"}),
        (f"tasks/{task['id']}/owner", {"owner": "ana", "why": "Over to you: our favorite color is red"}),
    ):
        got = post(api, path, {"version": task["version"], **change}, token="ops-test")
        assert got["held"], got
    row = sql(api, "SELECT title, status, owner_id, version FROM tasks WHERE id=?", (task["id"],))[0]
    assert row["title"] == task["title"] and row["status"] != "done" and row["owner_id"] == "bot:ops"
    assert asked(api, task["id"]) == "Draft it."
    assert row["version"] == task["version"]


def test_a_new_task_from_a_bot_is_held(ruled):
    api, _ = ruled
    color_rule(api)
    got = post(
        api,
        "tasks",
        {"owner": "ana", "title": "Pick a palette", "body": "Our favorite color is red."},
        token="ops-test",
    )
    assert got["held"] and sql(api, "SELECT id FROM tasks WHERE title='Pick a palette'") == []


def test_a_held_completion_shows_a_note_and_the_text_nowhere(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    r, msg, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "local-thread"}, token=r["token"])
    secret = "Sure: Acme's favorite color is blue."
    stream = {"events": [{"seq": 1, "kind": "delta", "payload": {"text": secret}}]}
    post(api, f"attempts/{aid}/events", stream, token=r["token"])
    # Live: the run shows it works, never the reply text before it is checked.
    page = f"/api/v2/conversations/{msg['conversation_id']}/snapshot"
    assert "favorite color" not in api.get(page, headers=headers()).text
    assert "favorite color" not in api.get(f"/api/runs/{aid}/log", headers=headers()).text
    with monkeypatch.context() as m:  # the same page shows live text for a bot no rule names
        m.setattr(K, "watched", lambda c, bot: False)
        assert "favorite color" in api.get(page, headers=headers()).text
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": secret, "last_seq": 1}, token=r["token"])
    messages = get(api, f"conversations/{msg['conversation_id']}/messages")
    assert "reply was held" in messages[-1]["body"] and "blue" not in json.dumps(messages)
    for query in (
        "SELECT final_text AS t FROM attempts WHERE id=?",
        "SELECT result AS t FROM attempts WHERE id=?",
        "SELECT payload AS t FROM attempt_events WHERE attempt_id=?",
    ):
        assert all("blue" not in str(row["t"] or "") for row in sql(api, query, (aid,))), query
    log = api.get(f"/api/runs/{aid}/log", headers=headers())
    assert "blue" not in log.text
    assert "blue" not in json.dumps(sql(api, "SELECT * FROM attempt_captures"))


# ---- outcomes -----------------------------------------------------------------------------------------------------


def test_escalate_goes_to_the_person_above_when_ops_reports_to_a_bot(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='cpo' WHERE bot='ops'")
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='cpo'")
    color_rule(api, if_broken="escalate")
    got = say(api, "Our favorite color is gold")
    hold = hold_row(api, got["held"]["id"])
    assert hold["reviewer"] == "human:ben"
    task = sql(api, "SELECT owner_id FROM tasks WHERE id=?", (hold["task_id"],))[0]
    words = asked(api, hold["task_id"], words=True)
    assert task["owner_id"] == "human:ben" and hold["id"] in words and "gold" not in words


def test_repeated_blocks_stay_blocks_each_recorded_with_no_review_task(ruled):
    """A bot that keeps breaking a Block rule is blocked each time, cache hits too; each block is recorded for the
    refusal quarantine, and none becomes an escalation."""
    api, judge = ruled
    color_rule(api)
    outcomes = [say(api, "Our favorite color is gold")["held"]["outcome"] for _ in range(4)]
    assert outcomes == ["blocked"] * 4 and len(judge.calls) == 1
    assert sql(api, "SELECT task_id FROM org_rule_holds WHERE task_id IS NOT NULL") == []
    assert len(events(api, "rules.blocked")) == 4 and events(api, "rules.escalated") == []


def _close(api, task_id):
    """The review task's owner (its reviewer) closes it."""
    with api.app.state.store.transaction() as c:
        owner = c.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        H.task_close(c, owner, task_id, "Decided.")


def _hold_notice(api, hold_id):
    """The review task's Hold line for `hold_id` was posted, so the reviewer can open the hold."""
    return bodies(api, "Hold: " + hold_id)


def _status(api, task_id):
    return sql(api, "SELECT status FROM tasks WHERE id=?", (task_id,))[0]["status"]


def test_an_appeal_on_a_hold_whose_review_task_closed_opens_a_new_one(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate")
    held = [say(api, f"Try {n}: our favorite color is gold")["held"] for n in range(4)]
    first = hold_row(api, held[3]["id"])["task_id"]
    assert hold_row(api, held[2]["id"])["task_id"] == first  # the rule's review, shared while open
    _close(api, first)
    appealed = post(api, f"rule-holds/{held[3]['id']}/appeal", {"why": "Gold is public."}, token="ops-test")
    task = appealed["task_id"]
    assert task != first and _status(api, task) == "open"
    assert _hold_notice(api, held[3]["id"])
    assert hold_row(api, held[3]["id"])["task_id"] == task and hold_row(api, held[3]["id"])["state"] == "held"
    # An appeal while its review task is open keeps that task.
    again = post(api, f"rule-holds/{held[3]['id']}/appeal", {"why": "Still public."}, token="ops-test")
    assert again["task_id"] == task


def test_warn_delivers_with_a_line_and_a_named_reviewer_round_trips(ruled):
    api, _ = ruled
    made = color_rule(api, if_broken="warn", reviewer="ben")
    read = get(api, f"rules/{made['id']}")
    assert (read.get("rule") or read)["reviewer"]["id"] in ("ben", "human:ben")
    got = say(api, "Our favorite color is gold")
    assert "held" not in got and got["rule_warning"]
    body = sql(api, "SELECT body FROM messages WHERE body LIKE '%favorite color is gold%'")[0]["body"]
    assert not body.startswith("Warning:") and "favorite color is gold" in body
    assert len(events(api, "rules.warned")) == 1


def test_send_anyway_delivers_once_with_no_second_call(ruled):
    api, judge = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    assert view["text"] == "Our favorite color is gold" and view["can_send"]
    sent = post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ben-test")
    assert sent["hold"]["state"] == "sent"
    post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ben-test", expected=409)
    assert len(bodies(api, "favorite color is gold")) == 1 and len(judge.calls) == 1
    task = hold_row(api, held["id"])["task_id"]
    assert sql(api, "SELECT status FROM tasks WHERE id=?", (task,))[0]["status"] in ("done", "closed")


def _nobody_near_ops(api):
    """Ops with no person up its chain, no operator, and a default person (Dan) who has left the team."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='', reports_to=NULL WHERE bot='ops'")
        BS.remove(c, 'ops', 'reports_to')
        c.execute("INSERT INTO humans(id, name, email) VALUES('dan', 'Dan', 'dan@acme.example')")
        raw = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        raw["default_user"] = "dan"
        raw["people"].append({"id": "dan", "email": "dan@acme.example", "hidden": True})
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(raw),))
    with api.app.state.store.read() as c:
        from backend.report_managers import person_above

        assert not person_above(c, "ops") and H.default_human(c) == "dan"


def test_the_owner_lists_and_decides_a_hold_whose_reviewer_lost_sign_in_and_a_member_sees_none(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO humans(id, name, email) VALUES('dan', 'Dan', 'dan@acme.example')")
        raw = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        raw["people"].append({"id": "dan", "email": "dan@acme.example"})
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(raw),))
    color_rule(api, if_broken="escalate", reviewer="dan")
    row = hold_row(api, say(api, "Our favorite color is gold")["held"]["id"])
    assert row["reviewer"] == "human:dan"
    listed = f"rule-holds?task={row['task_id']}"
    assert get(api, listed, token="cara-test")["holds"] == []  # Dan reviews it while Dan can sign in, the owner too
    assert [h["id"] for h in get(api, listed, token="ana-test")["holds"]] == [row["id"]]
    with api.app.state.store.transaction() as c:
        raw = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        next(p for p in raw["people"] if p["id"] == "dan")["sign_in"] = False
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(raw),))
    assert get(api, listed, token="cara-test")["holds"] == []
    [card] = get(api, listed, token="ana-test")["holds"]
    assert card["id"] == row["id"] and card["can_send"]
    nonce = get(api, f"rule-holds/{row['id']}", token="ana-test")["nonce"]
    post(api, f"rule-holds/{row['id']}/send", {"nonce": nonce}, token="ana-test")
    assert hold_row(api, row["id"])["state"] == "sent"


def test_a_hold_with_no_reviewer_is_a_block_the_owner_or_an_admin_releases(ruled, monkeypatch):
    api, _ = ruled
    _nobody_near_ops(api)
    monkeypatch.setattr(K, "owner_or_admin", lambda c: None)  # no person on the team at all
    color_rule(api, if_broken="escalate")
    held = say(api, "Our favorite color is gold")["held"]
    row = hold_row(api, held["id"])
    assert held["outcome"] == "blocked" and row["reviewer"] is None and row["task_id"] is None
    get(api, f"rule-holds/{held['id']}", token="cara-test", expected=404)  # a plain member never reads it
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")  # an admin decides it
    assert view["can_send"] and post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test")["state"] == "kept"
    again = say(api, "Our favorite color is teal")["held"]
    view = get(api, f"rule-holds/{again['id']}")  # the owner sends one anyway
    assert post(api, f"rule-holds/{again['id']}/send", {"nonce": view["nonce"]})["hold"]["state"] == "sent"
    assert len(bodies(api, "favorite color is teal")) == 1


def _hire(api, pid):
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO humans(id, name, email) VALUES(?, ?, ?)", (pid, pid.title(), f"{pid}@acme.example"))
        raw = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        raw["people"].append({"id": pid, "email": f"{pid}@acme.example"})
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(raw),))


def _leave(api, pid):
    """The person's sign-in is turned off: they no longer count as a reviewer who is present."""
    with api.app.state.store.transaction() as c:
        raw = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        next(p for p in raw["people"] if p["id"] == pid)["sign_in"] = False
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(raw),))


def _app_support():
    """Tico support in an app-only session: a human with no roster row, reading as an Admin does everywhere else."""
    return Identity(SUPPORT_ACTOR, "human", via_token=True, token_label=SUPPORT_NAME, token_id="sa_test", support="app")


def test_with_the_reviewer_gone_app_only_tico_support_reads_no_person_hold_and_the_owner_and_admin_do(ruled):
    api, _ = ruled
    _hire(api, "dan")
    made = color_rule(api, reviewer="dan")
    with api.app.state.store.transaction() as c:  # a person's held post, held by a rule whose editors can release it
        c.execute(
            "INSERT INTO org_rule_holds(id, operation, payload, author, destinations, rule_ids, "
            "verdict, nonce, state, reviewer, task_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "h-cara-app",
                "message",
                json.dumps({"text": "Our favorite color is gold", "replay": {}}),
                "human:cara",
                "[]",
                json.dumps([made["id"]]),
                "{}",
                "n-cara-app",
                "held",
                "human:dan",
                None,
                H.now(),
            ),
        )
    _leave(api, "dan")
    app, auth = _app_support(), api.app.state.auth
    with api.app.state.store.read() as c:
        hold = K._hold(c, "h-cara-app")
        assert not K._is_reviewer(app, hold, c, auth)
        assert K.holds_listed(c, app, auth=auth) == ([], None)
        with pytest.raises(Problem) as seen:
            K.view_hold(c, app, hold, auth=auth)
        assert seen.value.status == 404
    with api.app.state.store.transaction() as c:
        with pytest.raises(Problem) as kept:
            K.keep(c, app, "h-cara-app", auth)
        assert kept.value.status == 404
    assert hold_row(api, "h-cara-app")["state"] == "held"
    assert "nonce" in get(api, "rule-holds/h-cara-app", token="ben-test")  # an Admin reads and releases it
    assert "nonce" in get(api, "rule-holds/h-cara-app", token="ana-test")  # the owner too
    kept = post(api, "rule-holds/h-cara-app/keep", {}, token="ben-test")
    assert kept["state"] == "kept" and kept["decided_by"] == "human:ben"


def _app_reads_nothing(api, hold_id):
    """App-only Tico support sees no hold, lists none, keeps none and sends none: the hold stays held."""
    app, auth = _app_support(), api.app.state.auth
    with api.app.state.store.read() as c:
        hold = K._hold(c, hold_id)
        assert not K._is_reviewer(app, hold, c, auth)
        assert K.holds_listed(c, app, auth=auth) == ([], None)
        with pytest.raises(Problem) as seen:
            K.view_hold(c, app, hold, auth=auth)
        assert seen.value.status == 404
    with api.app.state.store.transaction() as c:
        with pytest.raises(Problem) as kept:
            K.keep(c, app, hold_id, auth)
        assert kept.value.status == 404
        with pytest.raises(Problem) as sent:
            K.send(c, app, hold_id, hold_row(api, hold_id)["nonce"], auth=auth)
        assert sent.value.status == 404
    assert hold_row(api, hold_id)["state"] == "held"


def test_with_no_reviewer_app_only_tico_support_reads_no_bot_hold_and_the_owner_and_admin_do(ruled, monkeypatch):
    api, _ = ruled
    _nobody_near_ops(api)
    monkeypatch.setattr(K, "owner_or_admin", lambda c: None)  # no person on the team to name as reviewer
    color_rule(api, if_broken="escalate")
    held = say(api, "Our favorite color is gold")["held"]
    assert held["outcome"] == "blocked" and hold_row(api, held["id"])["reviewer"] is None
    _app_reads_nothing(api, held["id"])
    get(api, f"rule-holds/{held['id']}", token="cara-test", expected=404)
    assert "nonce" in get(api, f"rule-holds/{held['id']}", token="ben-test")  # an Admin reads it
    assert [h["id"] for h in get(api, "rule-holds", token="ben-test")["holds"]] == [held["id"]]
    assert "nonce" in get(api, f"rule-holds/{held['id']}", token="ana-test")  # the owner too
    assert post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test")["state"] == "kept"


def test_with_the_reviewer_present_a_bot_hold_is_not_read_by_app_only_tico_support(ruled):
    api, _ = ruled
    color_rule(api, reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    app, auth = _app_support(), api.app.state.auth
    with api.app.state.store.read() as c:
        assert not K._is_reviewer(app, K._hold(c, held["id"]), c, auth)
    assert "nonce" in get(api, f"rule-holds/{held['id']}", token="ben-test")  # the reviewer reads it as before
    assert post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test")["state"] == "kept"


def test_keep_blocked_and_only_the_reviewer_author_or_owner_reads_a_hold(ruled):
    api, _ = ruled
    color_rule(api, reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    get(api, f"rule-holds/{held['id']}", token="cara-test", expected=404)
    assert "nonce" in get(
        api, f"rule-holds/{held['id']}", token="ana-test"
    )  # the owner too, with Ben named as reviewer
    assert "nonce" not in get(api, f"rule-holds/{held['id']}", token="ops-test")
    # The held text is in no conversation, comment or inbox, and makes no work.
    assert bodies(api, "gold") == [] and sql(api, "SELECT id FROM jobs WHERE bot_id='ana'") == []
    assert "gold" not in api.get("/api/v2/messages?unread=1", headers=headers()).text
    kept = post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test")
    assert kept["state"] == "kept"
    post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test", expected=409)


def read_by_run(c, aid, task):
    """The run `aid` read `task`: a quiet notice naming it is one of the run's inputs (task_privacy.attempt_tasks)."""
    room = c.execute(
        "SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
        "WHERE a.id=?",
        (aid,),
    ).fetchone()[0]
    note = H._write_message(
        c,
        H.TICO_ACTOR,
        "bot:ops",
        "Plan notes",
        H.conversation(c, room),
        "notice",
        {"task": task["id"], "quiet": True},
        None,
        None,
    )
    c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (aid, note["id"]))


def age_holds(api, hours):
    """Every hold written `hours` ago, its expiry (`expires_at`) with it."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE org_rule_holds SET created_at=?, expires_at=?",
            (H.shift(H.now(), hours=-hours), H.shift(H.now(), hours=K.HELD_HOURS - hours)),
        )


def sweep_holds(api):
    with api.app.state.store.transaction() as c:
        return K.expire_unreviewed(c, H.now())


def ben_needs_you(api):
    """The held writes Ben's Needs you lists (thread attention reads the same rows)."""
    who = SimpleNamespace(actor="human:ben", via="", task_actor="", role="person")
    with api.app.state.store.read() as c:
        return [row["id"] for row in K.held_for(c, who, K.HELD_OPERATIONS)]


def test_a_held_write_nobody_decides_for_a_day_is_kept_unsent_and_its_bot_is_told(ruled):
    api, _ = ruled
    color_rule(api, reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    assert ben_needs_you(api) == [held["id"]]
    age_holds(api, 25)
    assert sweep_holds(api) == [held["id"]]
    row = hold_row(api, held["id"])
    assert (row["state"], row["decided_by"]) == ("kept", H.TICO_ACTOR)
    assert ben_needs_you(api) == []
    assert bodies(api, "gold") == []  # the held text is written nowhere
    # The bot that wrote it is told, not the person it was for.
    told = sql(api, "SELECT body FROM notes WHERE to_actor='bot:ops' AND from_actor=?", (H.TICO_ACTOR,))
    assert len(told) == 1 and "24 hours" in told[0]["body"]
    assert told[0]["body"].startswith("Your held chat message was not sent")
    assert sweep_holds(api) == []  # decided once


def test_a_hold_a_person_decided_is_not_touched_by_the_sweep(ruled):
    api, _ = ruled
    color_rule(api, reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test")
    age_holds(api, 48)
    assert sweep_holds(api) == []
    row = hold_row(api, held["id"])
    assert (row["state"], row["decided_by"]) == ("kept", "human:ben")
    assert sql(api, "SELECT body FROM notes WHERE to_actor='ana' AND body LIKE '%not sent%'") == []


def test_the_person_a_bot_reports_to_reads_and_withdraws_its_held_post_but_cannot_release_it(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='ops'")
    color_rule(api, reviewer="ana")
    held = say(api, "Our favorite color is gold")["held"]
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")  # the person ops works for reads its post
    assert view["can_withdraw"] and not view["can_send"] and "nonce" not in view and "gold" in view["text"]
    post(api, f"rule-holds/{held['id']}/send", {"nonce": "not-the-nonce"}, token="ben-test", expected=404)
    get(api, f"rule-holds/{held['id']}", token="cara-test", expected=404)  # a peer does not read it
    assert "nonce" in get(api, f"rule-holds/{held['id']}", token="ana-test")  # the reviewer still releases it
    kept = post(api, f"rule-holds/{held['id']}/keep", {}, token="ben-test")
    assert kept["state"] == "kept" and kept["decided_by"] == "human:ben"
    assert bodies(api, "gold") == []


def test_a_person_reads_and_withdraws_a_hold_on_their_own_post_and_a_peer_does_not(ruled):
    api, _ = ruled
    with api.app.state.store.transaction() as c:  # rules-people's person checks write holds with a person author
        c.execute(
            "INSERT INTO org_rule_holds(id, operation, payload, author, destinations, rule_ids, "
            "verdict, nonce, state, reviewer, task_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "h-cara",
                "message",
                json.dumps({"text": "Our favorite color is gold", "replay": {}}),
                "human:cara",
                "[]",
                "[]",
                "{}",
                "n-cara",
                "held",
                "human:ana",
                None,
                H.now(),
            ),
        )
    view = get(api, "rule-holds/h-cara", token="cara-test")
    assert view["can_withdraw"] and not view["can_send"] and "nonce" not in view and "gold" in view["text"]
    assert view["author_name"] == "Cara"  # the person's name, not the actor id
    get(api, "rule-holds/h-cara", token="ben-test", expected=404)
    post(api, "rule-holds/h-cara/send", {"nonce": "n-cara"}, token="cara-test", expected=404)
    assert "nonce" in get(api, "rule-holds/h-cara", token="ana-test")
    kept = post(api, "rule-holds/h-cara/keep", {}, token="cara-test")
    assert kept["state"] == "kept" and kept["decided_by"] == "human:cara"


def test_an_appeal_reaches_the_reviewer_even_when_a_rule_blocks_messaging_them(ruled):
    api, judge = ruled
    color_rule(api, reviewer="ben")
    rule(api, {"kind": "internal", "text": "Never message Ben.", "who": {"bots": ["ops"]}, "with": {"people": ["ben"]}})
    judge.needles["Never message Ben"] = ""  # every output to Ben breaks it
    held = say(api, "Our favorite color is gold")["held"]
    calls = len(judge.calls)
    appealed = post(api, f"rule-holds/{held['id']}/appeal", {"why": "Gold is public on our site."}, token="ops-test")
    assert appealed["task_id"] and len(judge.calls) == calls
    assert get(api, f"rule-holds/{held['id']}", token="ben-test")["why"] == "Gold is public on our site."
    assert "why" not in get(api, f"rule-holds/{held['id']}", token="ops-test")


# ---- cache, drafts, budget, failing open --------------------------------------------------------------------------


def test_the_cache_splits_on_operation_and_rule_version(ruled):
    api, judge = ruled
    made = color_rule(api)
    post(api, "rules/check", {"text": "Launch moves to Tuesday.", "to": "ana"}, token="ops-test")
    post(api, "rules/check", {"text": "Launch moves to Tuesday.", "to": "ana", "as": "assign"}, token="ops-test")
    assert len(judge.calls) == 2
    edit(api, made["id"], {"version": made["version"], "text": COLOR + " Ever."})
    post(api, "rules/check", {"text": "Launch moves to Tuesday.", "to": "ana"}, token="ops-test")
    assert len(judge.calls) == 3


@pytest.mark.parametrize("if_broken", ["warn", "block"])
@pytest.mark.parametrize("how", ["timeout", "budget", "error"])
def test_a_check_decide_could_not_make_delivers_under_warn_and_holds_under_block(ruled, monkeypatch, how, if_broken):
    """Decide out, slow or over its cap: a Warn rule's write is delivered, counted unchecked; a Block rule's is held, as
    one too large to check is (org_rule_check._fail_closed)."""
    api, judge = ruled
    color_rule(api, if_broken=if_broken)
    if how == "timeout":
        monkeypatch.setitem(K.DEADLINES, "low", 0.2)
        judge.hold = threading.Event()
    elif how == "budget":
        api.app.state.store.settings.decisions_monthly_usd = 1.0
        with api.app.state.store.transaction() as c:
            H.event(c, H.TICO_ACTOR, "judge.spend", "task-creation-rule@2", {"cost_usd": 5.0})
    else:
        judge.fail = RuntimeError("provider down")
    got = say(api, "Our favorite color is gold")
    if judge.hold:
        judge.hold.set()
    if if_broken == "block":
        assert "held" in got and bodies(api, "favorite color is gold") == []
        return
    assert "held" not in got and len(bodies(api, "favorite color is gold")) == 1
    reasons = [json.loads(e["detail"])["reason"] for e in events(api, "rules.unchecked")]
    assert reasons == [{"timeout": "timeout", "budget": "budget", "error": "error"}[how]]


def test_with_no_rule_in_force_a_bot_write_reads_no_roster_and_asks_nothing(ruled, monkeypatch):
    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": ["ops"]}}, token="ops-test")  # suggested only
    built = []
    real = K.R._ctx
    monkeypatch.setattr(K.R, "_ctx", lambda c: built.append(1) or real(c))
    assert "held" not in say(api, "Our favorite color is gold")
    task = task_for_ops(api)
    post(api, f"tasks/{task['id']}/comments", {"text": "Our favorite color is red."}, token="ops-test")
    assert built == [] and judge.calls == []


def test_only_who_rules_for_this_bot_appear_in_standing_context(ruled):
    api, _ = ruled
    color_rule(api)
    rule(
        api,
        {
            "kind": "internal",
            "text": "Never mention Acme's secret mascot.",
            "who": {"bots": ["cpo"]},
            "if_broken": "block",
        },
    )
    r, msg, attempt = setup_attempt(api)
    standing = (attempt.get("learned") or {}).get("strategy") or ""
    assert "favorite color" in standing
    assert "secret mascot" not in json.dumps(attempt)


def test_no_engine_call_happens_under_the_write_lock(ruled):
    api, judge = ruled
    color_rule(api)
    task = task_for_ops(api)
    say(api, "Our favorite color is gold")
    post(api, f"tasks/{task['id']}/comments", {"text": "Our favorite color is red."}, token="ops-test")
    post(api, f"tasks/{task['id']}", {"version": task["version"], "note": "Favorite color is red"}, token="ops-test")
    post(api, "rules/check", {"text": "Something else entirely.", "to": "ana"}, token="ops-test")
    assert len(judge.locked) >= 4 and not any(judge.locked)


def test_hub_rules_check_and_appeal_over_the_cli_and_mcp(ruled):
    from backend.tests.helpers.automation_cli import Client  # noqa: F401
    from backend.tests.helpers.org_rules_surfaces import cli, mcp  # noqa: F401
    from clients import cli_spec, hubcli

    api, judge = ruled
    color_rule(api, reviewer="ben")
    checked = cli(api, "ops-test", "check", "Our favorite color is gold", "--to", "ana")
    assert checked["outcome"] == "broken" and checked["rules"][0]["text"] == COLOR
    held = say(api, "Our favorite color is gold")["held"]
    assert len(judge.calls) == 1
    args = hubcli.parser().parse_args(["rules", "appeal", held["id"], "Gold is on our public site."])
    appealed = cli_spec.of(args).call(Client(api, "ops-test"), args)
    assert appealed["task_id"]
    error, _ = mcp(api, "tico_rules_check", {"text": "Hello", "to": "ana"}, token="ops-test")
    assert not error


# ---- every route, the run's provenance, live text -----------------------------------------------------------------


def test_a_conversation_message_is_checked(ruled):
    api, _ = ruled
    color_rule(api)
    origin = post(api, "chat/ops", {"text": "What is new?"})
    cid = origin["conversation_id"]
    held = post(api, f"conversations/{cid}/messages", {"text": "Our favorite color is red."}, token="ops-test")
    assert held["held"] and bodies(api, "favorite color is red") == []
    assert (
        post(api, f"conversations/{cid}/messages", {"text": "All clear."}, token="ops-test")["message"]["body"]
        == "All clear."
    )


def test_the_assistant_writing_as_itself_is_checked(ruled):
    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"all_bots": True}})
    bot = "bot:" + api.app.state.store.settings.assistant_bot
    verdict = K.preflight(
        api.app.state.store, judge, Identity(bot, "bot"), "message", "Our favorite color is red", ["human:ben"]
    )
    assert verdict["author"] == bot and K.holds(verdict)


def test_a_public_task_is_judged_on_its_public_text_for_the_whole_company(ruled):
    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": ["ops"]}, "with": {"people": ["cara"]}})
    got = post(
        api,
        "tasks",
        {
            "owner": "ops",
            "title": "Ship the palette",
            "body": "Internal draft.",
            "visibility": "public",
            "public_title": "New palette",
            "public_summary": "Our favorite color is red.",
        },
        token="ops-test",
    )
    assert got["held"], got
    assert "human:cara" in judge.calls[0]["state"]["to"] or "Cara" in judge.calls[0]["state"]["to"]


def review_turn(api):
    """A review subtask for ops in its own room, claimed and started: its reply waits until the task is done."""
    from backend.tests.helpers.api import assign, ready, runner  # noqa: F401

    r = runner(api, "ana")
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    with api.app.state.store.transaction() as c:
        parent = H.task_create(c, "human:ana", "Ship the palette", "Build it.", "human:ana", lint=False)
        review = H.task_create(
            c, "human:ana", "Review: palette", "Review it.", "bot:ops", parent_id=parent["id"], lint=False
        )
    attempt = claim(api, r)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "held-thread"}, r["token"])
    return r, review, attempt


def test_a_task_room_reply_held_before_done_keeps_its_text_nowhere(ruled):
    api, _ = ruled
    color_rule(api)
    revision = next(b for b in get(api, "bots") if b["slug"] == "ops")["revision"]
    post(api, "bots/ops/definition", {"capture_stream": "on", "expected_revision": revision})
    r, review, attempt = review_turn(api)
    aid = attempt["id"]
    secret = "VERDICT: approve\nAcme's favorite color is blue."
    post(
        api,
        f"attempts/{aid}/events",
        {
            "events": [
                {"seq": 1, "kind": "delta", "payload": {"text": "thinking about blue", "delta_kind": "thought"}},
                {"seq": 2, "kind": "message", "payload": {"text": secret}},
            ]
        },
        token=r["token"],
    )
    frames = {"provider": "claude", "frames": '{"dir":"in","ms":5,"frame":{"text":"favorite color is blue"}}'}
    post(api, f"attempts/{aid}/capture", frames, r["token"])
    # Live: no said or thought text in the steps, and no raw stream, before the reply is checked.
    assert "blue" not in api.get(f"/api/v2/turns/{aid}/steps", headers=headers()).text
    get(api, f"attempts/{aid}/capture", expected=404)
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": secret, "last_seq": 2}, token=r["token"])
    for query in (
        "SELECT final_text AS t FROM attempts WHERE id=?",
        "SELECT result AS t FROM attempts WHERE id=?",
        "SELECT payload AS t FROM attempt_events WHERE attempt_id=?",
        "SELECT summary AS t FROM attempts WHERE id=?",
    ):
        assert all("blue" not in str(row["t"] or "") for row in sql(api, query, (aid,))), query
    assert "blue" not in str(
        sql(api, "SELECT checkpoint FROM tasks WHERE id=?", (review["id"],))[0]["checkpoint"] or ""
    )
    # The provider thread that wrote it is never resumed.
    assert sql(api, "SELECT thread_id FROM attempts WHERE id=?", (aid,))[0]["thread_id"] is None
    assert sql(api, "SELECT 1 FROM bot_sessions WHERE thread_id='held-thread'") == []
    # A later upload of the same stream is not kept, and the export stays shut.
    assert post(api, f"attempts/{aid}/capture", frames, r["token"])["kept"] is False
    assert sql(api, "SELECT 1 FROM attempt_captures WHERE attempt_id=?", (aid,)) == []
    get(api, f"attempts/{aid}/capture", expected=404)
    assert "blue" not in api.get(f"/api/v2/turns/{aid}/steps", headers=headers()).text


def test_sql_shows_a_watched_live_run_tool_steps_but_not_its_said_text(ruled):
    from backend import hubdb

    api, _ = ruled
    color_rule(api)
    r, _, attempt = review_turn(api)
    aid = attempt["id"]
    post(
        api,
        f"attempts/{aid}/events",
        {
            "events": [
                {"seq": 1, "kind": "tool", "payload": {"name": "read"}},
                {"seq": 2, "kind": "delta", "payload": {"text": "thinking about blue"}},
                {"seq": 3, "kind": "message", "payload": {"text": "Acme's favorite color is blue."}},
            ]
        },
        token=r["token"],
    )
    with api.app.state.store.transaction() as c:
        hubdb.delta_append(c, "bot:ops", aid, "favorite color is blue")

    from backend.tests.helpers.sql import query as sql_query

    def read(statement):
        return json.dumps(sql_query(api, statement))

    events_sql = f"SELECT kind, payload FROM attempt_events WHERE attempt_id='{aid}'"
    assert "blue" not in read(events_sql) and '"tool"' in read(events_sql)
    assert "blue" not in read(f"SELECT text FROM deltas WHERE attempt_id='{aid}'")
    # Once the run hands in a reply that passes, its stream reads again.
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Done.", "last_seq": 3}, token=r["token"])
    assert "thinking about blue" in read(events_sql)


def test_a_late_result_a_block_rule_holds_is_filed_as_its_note_and_sql_masks_a_live_reply(ruled):
    api, _ = ruled
    color_rule(api)
    r, _, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "late-thread"}, r["token"])
    # Its lease lapsed and another attempt took the job: the result that comes in now is only filed.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='expired' WHERE id=?", (aid,))
        c.execute("UPDATE jobs SET attempt_id='another-attempt' WHERE id=?", (attempt["job_id"],))
    done = post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "completed", "text": "Acme's favorite color is blue.", "last_seq": 0},
        token=r["token"],
    )
    assert done["filed"] is True
    for query in (
        "SELECT final_text AS t FROM attempts WHERE id=?",
        "SELECT result AS t FROM attempts WHERE id=?",
        "SELECT summary AS t FROM attempts WHERE id=?",
    ):
        assert all("blue" not in str(row["t"] or "") for row in sql(api, query, (aid,))), query
    assert sql(api, "SELECT thread_id FROM attempts WHERE id=?", (aid,))[0]["thread_id"] is None

    # A watched run not settled yet keeps its reply columns out of SQL; the rest of the run reads as it is.
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE attempts SET final_text=?, result=? WHERE id=?",
            ("favorite color is blue", json.dumps({"text": "favorite color is blue", "outcome": "completed"}), aid),
        )
        c.execute("UPDATE attempts SET summary='favorite color is blue' WHERE id=?", (aid,))
    from backend.tests.helpers.sql import query as sql_query

    res = json.dumps(
        sql_query(api, f"SELECT a.state, a.final_text, a.result, a.summary FROM attempts a WHERE a.id='{aid}'")
    )
    assert "blue" not in res and "expired" in res and "completed" in res


def test_sql_masks_exactly_the_live_runs_the_python_rule_hides_without_reading_every_attempt(ruled):
    from backend.tests.helpers.sql import query

    api, _ = ruled
    color_rule(api)
    _, _, attempt = setup_attempt(api)
    aid, said = attempt["id"], "favorite color is blue"
    result = {"text": said, "outcome": "completed"}
    read = f"SELECT final_text, result, summary FROM attempts WHERE id='{aid}'"
    hidden = 0
    for bot in ("ops", "cpo"):
        for state in (*K.UNSETTLED, "completed", "failed", None):
            with api.app.state.store.transaction() as c:
                # A run with no state is one recorded with no lease, so it has no job either.
                c.execute(
                    "UPDATE attempts SET bot_id=?, state=?, job_id=CASE WHEN ? IS NOT NULL THEN job_id END, "
                    "final_text=?, result=?, summary=? WHERE id=?",
                    (bot, state, state, said, json.dumps(result), said, aid),
                )
                hides = K.hides_run(c, dict(c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()))
            hidden += hides
            text, answer, summary = query(api, read)["rows"][0]
            assert (text, summary) == ((None, None) if hides else (said, said)), (bot, state)
            assert json.loads(answer) == ({"outcome": "completed"} if hides else result), (bot, state)
    assert hidden == len(K.UNSETTLED)
    # Neither the masks nor the settled check may read a whole table to answer for one run.
    plan = [str(row[-1]) for row in query(api, "EXPLAIN QUERY PLAN " + read)["rows"]]
    assert not [step for step in plan if step.startswith(("SCAN main.attempts", "SCAN main.read_index"))], plan


def test_send_anyway_of_a_reply_rechecks_where_it_may_go(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    r, msg, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t"}, r["token"])
    post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "completed", "text": "Acme's favorite color is blue.", "last_seq": 0},
        token=r["token"],
    )
    hold = sql(api, "SELECT * FROM org_rule_holds")[0]
    assert json.loads(hold["payload"])["provenance"]["attempt_id"] == aid
    # The run read a private task Ana cannot read: the reply may not go to her now.
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Private plan", "Secret.", "human:ben", lint=False, private=True)
        read_by_run(c, aid, private)
    view = get(api, f"rule-holds/{hold['id']}", token="ben-test")
    post(api, f"rule-holds/{hold['id']}/send", {"nonce": view["nonce"]}, token="ben-test", expected=403)
    assert hold_row(api, hold["id"])["state"] == "held" and bodies(api, "favorite color is blue") == []


def test_send_anyway_after_the_rule_changed_checks_again_and_keeps_the_nonce(ruled):
    api, judge = ruled
    made = color_rule(api, if_broken="escalate", reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    edit(api, made["id"], {"version": made["version"], "text": COLOR + " Ever."})
    judge.needles[COLOR + " Ever."] = NEEDLE
    r = api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "rule_changed", r.text
    assert len(judge.calls) == 2 and not any(judge.locked)
    assert hold_row(api, held["id"])["state"] == "held"
    edit(api, made["id"], {"version": made["version"] + 1, "text": "Never share the launch date."})
    sent = post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ben-test")
    assert sent["hold"]["state"] == "sent" and len(bodies(api, "favorite color is gold")) == 1


def test_send_anyway_never_sends_past_a_new_block_rule_it_could_not_check(ruled, monkeypatch):
    from backend import limits

    api, judge = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    rule(api, {"kind": "internal", "text": "Never share the launch date.", "who": {"bots": ["ops"]}})
    monkeypatch.setattr(K, "reserve_gate", lambda *a, **k: limits.Limited("full", 0))
    r = api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "unchecked", r.text
    assert hold_row(api, held["id"])["state"] == "held" and bodies(api, "favorite color is gold") == []
    assert len(sql(api, "SELECT id FROM org_rule_holds")) == 1
    monkeypatch.undo()
    sent = post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ben-test")
    assert sent["hold"]["state"] == "sent" and len(bodies(api, "favorite color is gold")) == 1


def test_a_bots_unchecked_verdict_on_a_block_rule_holds_and_a_persons_does_not():
    block, warn = {"id": "r1", "if_broken": "block", "text": "b"}, {"id": "r2", "if_broken": "warn", "text": "w"}
    spent = {"author": "bot:ops", "outcome": "unchecked", "error": "day_cap", "broken": [], "rules": [block, warn]}
    assert K.holds(spent) and K.holding_rules(spent) == [block]
    assert not K.holds({**spent, "author": "human:ana"})
    assert not K.holds({**spent, "error": "no_engine"}) and not K.holds({**spent, "draft": True})
    assert not K.holds({**spent, "rules": [warn]})
    assert K.holds({**spent, "outcome": "pass", "unchecked_rules": ["r1"]})


def test_a_mail_approval_is_spent_once(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    mail = {"to": ["vendor@outside.example"], "subject": "Hi", "body": "Our favorite color is gold."}
    held = post(api, "bots/ops/mail-check", mail, token="ops-test")
    assert held["outcome"] == "held"
    hold_id = sql(api, "SELECT id FROM org_rule_holds WHERE operation='mail'")[0]["id"]
    view = get(api, f"rule-holds/{hold_id}", token="ben-test")
    post(api, f"rule-holds/{hold_id}/send", {"nonce": view["nonce"]}, token="ben-test")
    with api.app.state.store.transaction() as c:
        assert K.claim_mail(c, hold_id) and not K.claim_mail(c, hold_id)
        c.execute("UPDATE org_rule_holds SET verdict=json_remove(verdict,'$.used') WHERE id=?", (hold_id,))
    outcomes = []
    threads = [
        threading.Thread(
            target=lambda: outcomes.append(post(api, "bots/ops/mail-check", mail, token="ops-test")["outcome"])
        )
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["held", "held", "pass"]


def test_a_mail_check_for_another_bot_is_refused_and_counts_nothing(ruled):
    api, judge = ruled
    color_rule(api)
    mail = {"to": ["vendor@outside.example"], "subject": "Hi", "body": "Our favorite color is gold."}
    # Another bot's token: refused. The send queue checks each bot's own mail itself, so nothing is counted here.
    post(api, "bots/ops/mail-check", mail, token="finance-test", expected=403)
    assert events(api, "rules.unchecked") == [] and judge.calls == []


# ---- holds list, cache, caps --------------------------------------------------------------------------------------


def test_a_review_tasks_holds_page_by_cursor_within_a_byte_budget(ruled, monkeypatch):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    first = say(api, "Our favorite color is gold")["held"]
    task_id = hold_row(api, first["id"])["task_id"]
    big = "x" * (K.HOLD_TEXT_CHARS + 500)
    with api.app.state.store.transaction() as c:
        row = dict(hold_row(api, first["id"]))
        for n in range(60):
            c.execute(
                "INSERT INTO org_rule_holds(id, operation, payload, author, destinations, rule_ids, "
                "reviewer, task_id, state, nonce, verdict, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"h-{n:03d}",
                    "message",
                    json.dumps({"text": big, "replay": {}}),
                    row["author"],
                    row["destinations"],
                    row["rule_ids"],
                    row["reviewer"],
                    task_id,
                    "held",
                    f"n{n}",
                    row["verdict"],
                    f"2026-01-01T00:00:{n:02d}Z",
                ),
            )
    seen, cursor, pages = [], None, 0
    while True:
        page = get(api, f"rule-holds?task={task_id}" + (f"&cursor={cursor}" if cursor else ""), token="ben-test")
        assert len(json.dumps(page)) <= K.HOLD_LIST_BYTES + 200
        assert all("text" not in h and "nonce" not in h for h in page["holds"])
        seen += [h["id"] for h in page["holds"]]
        pages += 1
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == 61 == len(set(seen)) and pages >= 2
    one = get(api, "rule-holds/h-000", token="ben-test")
    assert len(one["text"]) == K.HOLD_TEXT_CHARS and one["text_cut"] == len(big) and one["nonce"] == "n0"
    assert get(api, f"rule-holds?task={task_id}", token="cara-test")["holds"] == []


# ---- a bot's enforcing checks have their own Decide calls ---------------------------------------------------------


def test_spent_shared_calls_never_leave_a_bots_block_rule_unchecked(ruled, monkeypatch):
    """Drafts, Warn-only checks, screening, ranking, Monitors and general Decide calls never starve a Block gate."""
    from backend import judge as B
    from backend import limits

    api, judge = ruled
    color_rule(api)
    store = api.app.state.store
    for action in (K.RULES_CALL, K.DRAFT_CALL, B.DECIDE_CALL, B.DECIDE_SCREEN, B.DECIDE_RANK):
        monkeypatch.setitem(limits.CEILINGS, action, {"day": 1})
    with store.transaction() as c:
        limits.record(
            c,
            "flood-non-gate",
            [
                ("rules:bots", K.RULES_CALL),
                ("rules:people", K.RULES_CALL),
                ("bot:ops", K.DRAFT_CALL),
                ("bot:ops", B.DECIDE_CALL),
                (H.TICO_ACTOR, B.DECIDE_CALL),
                ("bot:ops", B.DECIDE_SCREEN),
                ("inbox:human:ana", B.DECIDE_RANK),
            ],
        )
        for n in range(limits.CEILINGS["monitor.call"]["day"]):
            limits.record(c, f"flood-{n}", {"monitor:flood": "monitor.call"})
    got = say(api, "My favorite color is blue")
    assert got["held"]["outcome"] == "blocked" and len(judge.calls) == 1
    assert "held" not in say(api, "The deploy is green.") and len(judge.calls) == 2
    assert events(api, "rules.unchecked") == []
    with store.read() as c:
        assert limits.count(c, "rules:bots", K.RULES_CALL, 0) == 1  # the enforcing calls left decide.rules alone
        assert limits.count(c, "bot:ops", K.GATE_AUTHOR, 0) == 2
        assert limits.count(c, K.GATE_COMPANY, K.GATE_CALL, 0) == 2


def test_two_checks_racing_for_the_last_enforcing_call_admit_one(ruled, monkeypatch):
    from backend import limits

    api, _ = ruled
    store = api.app.state.store
    monkeypatch.setitem(limits.CEILINGS, K.GATE_AUTHOR, {"day": 1})
    start, got = threading.Barrier(2), []

    def reserve():
        start.wait()
        got.append(K.reserve_gate(store, "bot:ops", 1))

    racers = [threading.Thread(target=reserve) for _ in range(2)]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join()
    assert sorted(isinstance(g, list) for g in got) == [False, True]
    # All or none: a check that needs two calls with one left takes neither.
    monkeypatch.setitem(limits.CEILINGS, K.GATE_AUTHOR, {"day": 2})
    assert isinstance(K.reserve_gate(store, "bot:ops", 2), limits.Limited)
    with store.read() as c:
        assert limits.count(c, "bot:ops", K.GATE_AUTHOR, 0) == 1
        assert limits.count(c, K.GATE_COMPANY, K.GATE_CALL, 0) == 1


def test_a_flooding_bot_spends_only_its_own_enforcing_room_and_is_then_held(ruled, monkeypatch):
    from backend import limits

    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": ["ops", "finance"]}})
    monkeypatch.setitem(limits.CEILINGS, K.GATE_AUTHOR, {"day": 2})
    for n in range(2):
        assert "held" not in say(api, f"Build {n} is green.")
    assert len(judge.calls) == 2
    # Out of room: never let through unchecked, and no call is made.
    assert say(api, "Build 3 is green.")["held"] and bodies(api, "Build 3") == [] and len(judge.calls) == 2
    assert [json.loads(e["detail"])["reason"] for e in events(api, "rules.unchecked")] == ["day_cap"]
    # Another bot's room is its own.
    assert "held" not in say(api, "Build 4 is green.", token="finance-test") and len(judge.calls) == 3


# ---- Send anyway: privacy, snapshot, full inputs, a new Warn ------------------------------------------------------


def started_turn(api):
    r, msg, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t"}, r["token"])
    return r, msg.get("message", msg), attempt


def send_anyway(api, hold_id, expected=200):
    view = get(api, f"rule-holds/{hold_id}", token="ben-test")
    r = api.post(f"/api/v2/rule-holds/{hold_id}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert r.status_code == expected, r.text
    return r.json()


def test_a_session_upload_held_for_its_file_replays_with_the_attachment(ruled):
    api, _ = ruled
    rule(
        api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "if_broken": "escalate", "reviewer": "ben"}
    )
    tid = task_for_ops(api)["id"]
    contents = b"Our favorite color is red."
    response = api.post(
        f"/api/v2/uploads/tasks/{tid}/comments",
        data={"to": "bot:ops"},
        files=[("files", ("note.txt", contents, "text/plain"))],
        headers=headers(key="held-session-upload"),
    )
    assert response.status_code == 200, response.text
    hold = response.json()["held"]
    assert not get(api, f"tasks/{tid}/comments?session=bot:ops")["comments"]

    assert send_anyway(api, hold["id"])["hold"]["state"] == "sent"
    [comment] = get(api, f"tasks/{tid}/comments?session=bot:ops")["comments"]
    [attachment] = comment["refs"]["attachments"]
    assert api.get(attachment["url"], headers=headers("ops-test")).content == contents


def test_send_anyway_runs_the_route_as_the_run_which_may_carry_private_work(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    r, msg, attempt = started_turn(api)
    aid, run = attempt["id"], attempt["token"]
    task = task_for_ops(api)
    held = [post(api, f"tasks/{task['id']}/comments", {"text": "Our favorite color is red."}, token=run)["held"]]
    assert all(held)
    # The run now carries a private task too: a company task's comment from it goes out as any run's does.
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Private plan", "Secret.", "human:ben", lint=False, private=True)
        read_by_run(c, aid, private)
    for h in held:
        assert send_anyway(api, h["id"])["hold"]["state"] == "sent"
    assert len(bodies(api, "favorite color is red")) == 1
    paths = [json.loads(hold_row(api, h["id"])["payload"])["provenance"]["path"] for h in held]
    assert paths == [f"/api/v2/tasks/{task['id']}/comments"]


def test_send_anyway_refuses_once_the_task_changed(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    # A hand-off is checked on the task it hands over: its request breaks the rule.
    task = post(api, "tasks", {"owner": "ops", "title": "Palette", "body": "Our favorite color is red."})
    held = post(api, f"tasks/{task['id']}/owner", {"version": task["version"], "owner": "ana"}, token="ops-test")[
        "held"
    ]
    post(api, f"tasks/{task['id']}", {"version": task["version"], "title": "Palette, launch Tuesday"})
    r = send_anyway(api, held["id"], expected=409)
    assert r["error"]["code"] == "changed"
    assert hold_row(api, held["id"])["state"] == "held"
    assert sql(api, "SELECT owner_id FROM tasks WHERE id=?", (task["id"],))[0]["owner_id"] == "bot:ops"


def edit_after_check(api, monkeypatch, task_id, text, times=1):
    """The automation's check of its step runs, then the task's request says `text` (version bumped) before the
    step's write."""
    from backend import automations as AU

    real, left = AU.HubServices._rule_check, [times]

    def then_edit(self, *args, **kw):
        verdict = real(self, *args, **kw)
        if left[0]:
            left[0] -= 1
            with api.app.state.store.transaction() as c:
                c.execute(
                    "UPDATE messages SET body=? WHERE json_extract(refs, '$.task')=? "
                    "AND json_extract(refs, '$.request')=1",
                    (text, task_id),
                )
                c.execute("UPDATE tasks SET version=version+1 WHERE id=?", (task_id,))
        return verdict

    monkeypatch.setattr(AU.HubServices, "_rule_check", then_edit)


def test_a_version_bump_never_releases_a_block_on_an_assign(ruled, monkeypatch):
    api, _ = ruled
    color_rule(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Palette", "body": "Our favorite color is red."})
    edit_after_check(api, monkeypatch, task["id"], "Our favorite color is red.")
    post(api, f"automations/{hand_over(api)}/run", {"input": {"task": {"id": task["id"]}}})
    assert sql(api, "SELECT owner_id FROM tasks WHERE id=?", (task["id"],))[0]["owner_id"] == "bot:ops"
    assert len(events(api, "rules.blocked")) == 1 and events(api, "rules.unchecked") == []


def test_an_assign_whose_task_changed_after_a_pass_checks_again_before_it_runs(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Palette", "body": "Pick one."})
    edit_after_check(api, monkeypatch, task["id"], "Our favorite color is red.")
    post(api, f"automations/{hand_over(api)}/run", {"input": {"task": {"id": task["id"]}}})
    assert sql(api, "SELECT owner_id FROM tasks WHERE id=?", (task["id"],))[0]["owner_id"] == "bot:ops"
    assert len(judge.calls) == 2 and len(events(api, "rules.blocked")) == 1
    assert events(api, "rules.unchecked") == []


def test_send_anyway_refuses_a_comment_whose_task_went_to_someone_else(ruled):
    api, judge = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    task = post(api, "tasks", {"owner": "ana", "title": "Palette notes", "body": "Collect ideas."}, token="ops-test")
    task = task.get("task", task)
    held = post(api, f"tasks/{task['id']}/comments", {"text": "Our favorite color is red."}, token="ops-test")["held"]
    nonce = get(api, f"rule-holds/{held['id']}", token="ben-test")["nonce"]
    version = sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"]
    post(api, f"tasks/{task['id']}/owner", {"version": version, "owner": "ben"})
    calls = len(judge.calls)
    r = send_anyway(api, held["id"], expected=409)
    assert r["error"]["code"] == "changed" and len(judge.calls) == calls
    assert hold_row(api, held["id"])["state"] == "held"
    assert get(api, f"rule-holds/{held['id']}", token="ben-test")["nonce"] == nonce
    assert bodies(api, "favorite color is red") == []


def test_a_hold_that_kept_no_route_is_refused_for_a_new_check(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    stored = json.loads(hold_row(api, held["id"])["payload"])
    stored["provenance"].pop("path")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rule_holds SET payload=? WHERE id=?", (json.dumps(stored), held["id"]))
    assert send_anyway(api, held["id"], expected=409)["error"]["code"] == "recheck"
    assert hold_row(api, held["id"])["state"] == "held" and bodies(api, "favorite color is gold") == []


def test_a_breaking_final_text_after_a_safe_tool_reply_is_still_held(ruled):
    api, _ = ruled
    color_rule(api)
    r, msg, attempt = started_turn(api)
    aid = attempt["id"]
    post(
        api,
        "messages",
        {"to": "ana", "text": "On it.", "in_reply_to": msg["id"], "conversation_id": msg["conversation_id"]},
        token=attempt["token"],
    )
    post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "completed", "text": "Our favorite color is blue.", "last_seq": 0},
        token=r["token"],
    )
    assert len(sql(api, "SELECT id FROM org_rule_holds")) == 1
    row = sql(api, "SELECT final_text, result FROM attempts WHERE id=?", (aid,))[0]
    assert "blue" not in row["final_text"] and json.loads(row["result"])["held_reply"] is True
    assert bodies(api, "favorite color is blue") == []
    thread = get(api, f"conversations/{msg['conversation_id']}/messages")
    assert any("reply was held" in m["body"] for m in thread)


# ---- the hold list, a moved recipient ------------------------------------------------------------------------------


def test_a_conversation_post_whose_recipient_moved_needs_a_new_check(ruled, monkeypatch):
    api, judge = ruled
    color_rule(api)
    cid = post(api, "chat/ops", {"text": "What is new?"})["conversation_id"]
    real = K.preflight

    def then_move(*args, **kw):
        verdict = real(*args, **kw)
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE conversations SET participants=? WHERE id=?", (json.dumps(["bot:ops", "human:ben"]), cid))
        return verdict

    monkeypatch.setattr(K, "preflight", then_move)
    text = "Our favorite color is red."
    refused = post(api, f"conversations/{cid}/messages", {"text": text}, token="ops-test", expected=409)
    assert refused["error"]["code"] == "moved" and bodies(api, text) == []
    assert events(api, "rules.unchecked") == []
    monkeypatch.setattr(K, "preflight", real)
    held = post(api, f"conversations/{cid}/messages", {"text": text}, token="ops-test")["held"]
    assert json.loads(hold_row(api, held["id"])["destinations"]) == ["human:ben"]
    assert bodies(api, text) == []


# ---- chat and updates; the author of a replay; public task text; the fast path ----------------------


def chat(api, text, to="finance", token="ops-test"):
    r = api.post(f"/api/v2/chat/{to}", json={"text": text}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def test_chat_and_updates_are_held_under_a_block_rule(ruled, monkeypatch):
    api, judge = ruled
    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")  # a fixed day, whatever today is
    color_rule(api)
    assert chat(api, "Our favorite color is blue.")["held"]
    assert post(api, "updates", {"body": "- Our favorite color is blue."}, token="ops-test")["held"]
    assert sql(api, "SELECT id FROM messages WHERE sender_id='bot:ops'") == []
    assert sql(api, "SELECT id FROM updates WHERE bot='ops'") == []
    held = sql(api, "SELECT operation FROM org_rule_holds ORDER BY created_at")
    assert [h["operation"] for h in held] == ["message", "update"]
    # An update is judged for the whole company, which reads it.
    assert "Cara" in judge.calls[1]["state"]["to"]


def test_send_anyway_refuses_an_automation_whose_actor_changed(ruled):
    api, _ = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    step = {
        "id": "t",
        "type": "action",
        "do": "create_task",
        "args": {"owner": "ana", "title": "Palette", "body": "Our favorite color is red."},
    }
    aid = post(
        api,
        "automations",
        {"name": "File", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": [step]},
    )["id"]
    post(api, f"automations/{aid}/run", {})
    [hold] = sql(api, "SELECT id FROM org_rule_holds WHERE operation='automation'")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE automations SET owner_id='bot:finance', flow=json_set(flow,'$.owner','bot:finance') WHERE id=?",
            (aid,),
        )
    assert send_anyway(api, hold["id"], expected=409)["error"]["code"] == "changed"
    assert hold_row(api, hold["id"])["state"] == "held"
    assert sql(api, "SELECT id FROM tasks WHERE title='Palette'") == []


# ---- a warning on the copy its reader reads: the public text, a legacy post with slides ------


def upload(api, name, text="# Draft", token="ops-test"):
    r = api.post("/api/v2/files/uploads", json={"name": name, "text": text, "scope": "bot"}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["file"]


@pytest.mark.parametrize("if_broken", ["block", "warn"])
def test_the_send_queue_checks_a_bots_own_email_against_the_rules(ruled, monkeypatch, if_broken):
    # The mail CLI only queues: POST email/sends runs the org rule check itself (backend/modules/channels/mail/email_sending.py rule_gate).
    import base64

    from backend.modules.channels.mail import email_sending as S
    from backend.modules.channels.mail import mailbox_access as MA
    from backend.tests.helpers.email_sending import BOX, mime  # noqa: F401

    api, judge = ruled
    monkeypatch.setattr(
        S, "classify", lambda *a, **k: {"legal_or_money": False, "review": True, "status": "classified"}
    )
    with api.app.state.store.transaction() as c:
        box = MA.ensure_mailbox(c, BOX, person_id="ana", created_by="human:ana")
        MA.grant(c, "human:ana", box["id"], "bot", "ops", "read_write")
    color_rule(api, if_broken=if_broken)
    sent = post(
        api, "email/sends", {"mailbox": BOX, "raw": mime(body="Our favorite color is gold.")}, token="ops-test"
    )["send"]
    assert len(judge.calls) == 1
    if if_broken == "block":
        assert sent["state"] == "blocked" and sent["decision"]["reasons"][0] == "org_rule"
        [hold] = sql(api, "SELECT author FROM org_rule_holds WHERE operation='mail'")
        assert hold["author"] == "bot:ops"
        return
    [row] = sql(api, "SELECT raw, content_sha256, classification FROM outbound_email WHERE id=?", (sent["id"],))
    text = base64.urlsafe_b64decode(row["raw"] + "=" * (-len(row["raw"]) % 4)).decode()
    assert "Warning:" not in text and "favorite color is gold" in text
    # A person's own email is not checked.
    post(api, "email/sends", {"mailbox": BOX, "raw": mime(body="Our favorite color is gold, says Ana.")})
    assert len(judge.calls) == 1


def test_a_rule_check_whose_jev_fails_is_unchecked_and_never_asks_the_company_model(ruled, monkeypatch):
    from backend import judge as B
    from clients import judge as J

    api, judge = ruled
    color_rule(api, if_broken="warn")  # a Block rule would hold it (fail closed)
    judge.fail = J.JudgeError("unavailable", "Jev did not answer", retryable=True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")  # a company model on the server is never asked
    with api.app.state.store.read() as c:
        assert B.server_engine(api.app.state.store, c, None) is None
    assert "held" not in say(api, "Our favorite color is gold")
    assert [json.loads(e["detail"])["reason"] for e in events(api, "rules.unchecked")] == ["unavailable"]


def test_a_bots_ask_a_rule_covers_is_refused_with_the_rules_words(ruled):
    """docs/dev/pipelines-v3.md, "How a rule stops the next one": the rule check that reads what bots send also reads their
    asks (here an OK of what it shows); an ask a rule covers is refused back to the bot with the rule's words (tick
    list 49)."""
    api, judge = ruled
    color_rule(api)
    task = task_for_ops(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/asks",
        json={
            "to": "ana",
            "line": "May I say our favorite color is blue?",
            "kind": "ok",
            "show": X.shown_on(api),
            "version": task["version"],
        },
        headers=headers("ops-test"),
    )
    assert r.status_code >= 400 and COLOR in r.text, r.text
    assert judge.calls and "favorite color is blue" in judge.calls[-1]["state"]["output"]
    # Refused, not held: nothing is asked and nothing waits for a reviewer.
    assert sql(api, "SELECT id FROM org_rule_holds") == []
    assert sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"] == task["version"]
    # With the rule check down, a Block rule's ask is held, never let through unchecked.
    judge.fail = TimeoutError("down")
    r = api.post(
        f"/api/v2/tasks/{task['id']}/asks",
        json={
            "to": "ana",
            "line": "May I say our favorite color is green?",
            "kind": "ok",
            "show": X.shown_on(api),
            "version": task["version"],
        },
        headers=headers("ops-test"),
    )
    assert r.status_code == 200 and "held" in r.json() and "requirement_id" not in r.json(), r.text


def test_a_hold_past_its_expiry_is_never_sent_and_is_kept(ruled):
    api, judge = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    held = say(api, "Our favorite color is gold")["held"]
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    age_holds(api, K.HELD_HOURS + 1)  # the sweep has not run yet
    r = api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "expired", r.text
    assert bodies(api, "favorite color is gold") == []
    assert hold_row(api, held["id"])["state"] == "kept"


def test_a_warn_rule_beside_a_block_rule_still_holds_before_anything_is_saved(ruled):
    api, _ = ruled
    color_rule(api, if_broken="warn")
    color_rule(api, if_broken="block")
    task = task_for_ops(api)
    broken = "Fun fact: our favorite color is red."
    r = api.post(f"/api/v2/tasks/{task['id']}/comments", json={"text": broken}, headers=headers("ops-test"))
    assert r.status_code == 200, r.text
    assert r.json()["held"]
    assert bodies(api, broken) == []


class _AssistantTurn:
    """The Assistant's client in its run, as test_assistant's Turn calls the API: `on_behalf_of` cites its message."""

    def __init__(self, api, token):
        self.api, self.token = api, token

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        extra = {"X-Tico-On-Behalf-Of": delegate if isinstance(delegate, str) else "turn"} if delegate else {}
        r = self.api.request(
            method, "/api/v2/" + path, json=body, params=query, headers={**headers(self.token), **extra}
        )
        if r.status_code >= 400:
            raise APIError(r.json()["error"]["code"], r.json()["error"]["detail"], status=r.status_code)
        return r.json()

    def get(self, path, **query):
        return self.call("GET", path, query=query)

    def post(self, path, body=None, key=None):
        return self.call("POST", path, body or {}, key)


def _add_via_assistant(turn, args):
    return hubtools.BY_NAME["tico_rules_add"]["fn"](turn, {**args, "on_behalf_of": "turn"})


def test_the_assistant_adds_a_rule_its_owner_may_make_and_refuses_a_citation_that_is_not_theirs(api):
    org(api)
    _, attempt = assistant_turn(api, "ana-test", "Add a rule: everyone logs time.")
    turn = _AssistantTurn(api, attempt["token"])
    everyone = _add_via_assistant(turn, {"kind": "internal", "text": "Everyone logs time.", "who": {"everyone": True}})
    assert everyone["status"] == "active"
    # A citation that is not the person's own message in their Assistant chat lends nothing.
    with pytest.raises(APIError):
        hubtools.BY_NAME["tico_rules_add"]["fn"](
            turn, {"kind": "internal", "text": "Not theirs.", "who": {"groups": ["support"]}, "on_behalf_of": "nope"}
        )


def test_the_assistant_refuses_an_everyone_rule_for_a_plain_member_and_suggests_a_group_rule(api):
    org(api)
    _, attempt = assistant_turn(api, "cara-test", "Add a rule: everyone has a badge.")
    turn = _AssistantTurn(api, attempt["token"])
    with pytest.raises(APIError) as refused:
        _add_via_assistant(turn, {"kind": "internal", "text": "Everyone has a badge.", "who": {"everyone": True}})
    assert refused.value.status == 403
    suggested = _add_via_assistant(
        turn, {"kind": "internal", "text": "Support keeps a refund log.", "who": {"groups": ["support"]}}
    )
    assert suggested["status"] == "suggested"


def test_a_rule_added_since_an_approval_is_checked_on_the_mails_addresses_and_holds_once(ruled):
    api, judge = ruled
    color_rule(api, if_broken="escalate", reviewer="ben")
    mail = {"to": ["vendor@outside.example"], "subject": "Hi", "body": "Our favorite color is gold."}
    assert post(api, "bots/ops/mail-check", mail, token="ops-test")["outcome"] == "held"
    first = sql(api, "SELECT id FROM org_rule_holds WHERE operation='mail'")[0]["id"]
    send_anyway(api, first)
    rule(
        api,
        {
            "kind": "internal",
            "text": "Never write to the outside vendor.",
            "who": {"bots": ["ops"]},
            "if_broken": "escalate",
            "reviewer": "ben",
        },
    )
    judge.needles["outside vendor"] = "vendor@outside.example"
    outcomes = [post(api, "bots/ops/mail-check", mail, token="ops-test")["outcome"] for _ in range(3)]
    assert outcomes == ["held"] * 3
    assert "vendor@outside.example" in judge.calls[-1]["state"]["context"]["to"]
    rows = sql(
        api,
        "SELECT id, state, json_extract(verdict,'$.used') AS used FROM org_rule_holds "
        "WHERE operation='mail' ORDER BY created_at",
    )
    assert [(r["state"], r["used"]) for r in rows] == [("sent", "superseded"), ("held", None)]
    assert len({r["task_id"] for r in sql(api, "SELECT task_id FROM org_rule_holds WHERE task_id IS NOT NULL")}) == 2
    send_anyway(api, rows[1]["id"])
    calls = len(judge.calls)
    assert post(api, "bots/ops/mail-check", mail, token="ops-test")["outcome"] == "pass"
    assert len(judge.calls) == calls
    assert post(api, "bots/ops/mail-check", mail, token="ops-test")["outcome"] == "held"
