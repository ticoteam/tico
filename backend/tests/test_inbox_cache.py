"""Stage 2 of the Inbox (backend/inbox_cache.py): Decide's answers about each item against the person's Inbox Rules.

Guards: no rules asks nothing; rules without Decide hide nothing; a read never waits on Decide past its moment and an
answer that lands later moves the item and tells the person's open Inbox; a pin keeps a hidden item in main; a failed
item stays in main and is not asked again at once; mail goes one per call, tasks and threads share one, and every
provider attempt is reserved on the person's own `decide.rank` scope; one ask per key at a time, and an answer for an
item that moved on is dropped; mail's input is its stored metadata alone. Fictional people only: ana, ben."""

import json
import threading

import pytest

from clients import judge as J

from backend import decide_groups as DG
from backend import hubdb as H
from backend import inbox as I
from backend import inbox_cache as C
from backend import judge
from backend.tests.helpers.api import get, put

ANA, BEN = "human:ana", "human:ben"


class FakeDecide:
    """Answers each item as the Gateway would: `hide` for an item whose title or subject is in `hidden`. `gate`, when
    set, holds every call until it opens; `fail` raises instead. `calls` has the items of each call."""

    model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

    def __init__(self):
        self.calls, self.hidden, self.fail, self.gate = [], set(), None, None

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
        self.calls.append([one["item"] for one, _ in items])
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.fail:
            raise self.fail
        answers = {}
        for one, mine in items:
            hide = bool({one["item"].get("title"), one["item"].get("subject")} & self.hidden)
            answers[mine["priority"]] = {"score": 0.0 if hide else 3.0, "confidence": 0.9}
            answers[mine["needs_me"]] = {"noul": 0.1 if hide else 0.9}
            answers[mine["hide"]] = {"noul": 0.95 if hide else 0.05}
        return {
            "model": self.model,
            "provider": self.provider,
            "usage": {"input_tokens": 300},
            "ms": 5,
            "answers": answers,
        }


@pytest.fixture
def decide(monkeypatch):
    C.CACHE.clear()
    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    yield fake
    if fake.gate is not None:
        fake.gate.set()
    assert C.idle(10)
    C.CACHE.clear()


def inbox(api, token="ben-test", **query):
    path = "inbox" + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
    return get(api, path, token=token)


def ask_ben(api, title):
    """Ana asks Ben for an OK on a new task: the ask's requirement id."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, title, "Details.", ANA, lint=False)
        version = H.task(c, task["id"])["version"]
        return H.task_ask(c, ANA, task["id"], BEN, "OK this?", kind="ok", seen_version=version)["requirement_id"]


def ref_of(api, requirement_id):
    [found] = [i for i in inbox(api)["items"] if i.get("requirement_id") == requirement_id]
    return found


def test_no_rules_asks_nothing_and_rules_without_decide_hide_nothing(api, decide, monkeypatch):
    news = ask_ben(api, "Weekly newsletter")
    first = inbox(api)
    assert (first["ranked_by"], first["scoring"]) == ("default", False)
    assert decide.calls == [], "no rules: no model asked, nothing spent"
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden = {"Weekly newsletter"}
    monkeypatch.setattr(C, "engine_for", lambda store, c, person: None)  # Decide off, a demo or at its cap
    off = inbox(api)
    assert (off["ranked_by"], off["scoring"]) == ("rules_off", False)
    assert ref_of(api, news)["section"] == "main" and off["counts"]["hidden"] == 0
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0
    assert decide.calls == []


def test_a_read_answers_at_once_then_the_rules_hide_what_decide_says_and_a_pin_keeps_it(api, decide):
    news = ask_ben(api, "Weekly newsletter")
    launch = ask_ben(api, "Launch plan")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden, decide.gate = {"Weekly newsletter"}, threading.Event()
    # Decide holds every call: the read answers anyway, everything in main, and says it is still scoring.
    waiting = inbox(api)
    assert (waiting["ranked_by"], waiting["scoring"]) == ("rules", True)
    assert {i["requirement_id"] for i in waiting["items"] if i.get("requirement_id")} >= {news, launch}
    assert len(decide.calls) == 1 and len(decide.calls[0]) == 2, "tasks share one call"
    decide.gate.set()
    assert C.idle(10)
    with api.app.state.store.read() as c:
        told = c.execute("SELECT subject_id FROM changes WHERE topic='setup' AND kind='inbox_ranked'").fetchall()
    assert [r[0] for r in told] == [BEN], "the person's open Inbox reads again, theirs alone"
    after = inbox(api)
    assert (after["ranked_by"], after["scoring"]) == ("rules", False)
    shown = {i.get("requirement_id") for i in after["items"]}
    assert launch in shown and news not in shown
    hidden = inbox(api, section="hidden")["items"]
    assert [i["requirement_id"] for i in hidden] == [news]
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1
    assert len(decide.calls) == 1, "kept: the reads after it ask nothing"
    put(api, "inbox/marks", {"item_ref": hidden[0]["item_ref"], "pinned": True}, token="ben-test")
    assert ref_of(api, news)["section"] == "main"
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0


def test_a_failed_item_stays_in_main_and_is_not_asked_again_at_once(api, decide):
    news = ask_ben(api, "Weekly newsletter")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden, decide.fail = {"Weekly newsletter"}, J.JudgeError("unavailable", "down", 503)
    inbox(api)
    assert C.idle(10)
    again = inbox(api)
    assert (again["ranked_by"], again["scoring"]) == ("rules", False)
    assert ref_of(api, news)["section"] == "main"
    assert len(decide.calls) == 1


def test_mail_goes_alone_tasks_share_and_each_provider_attempt_is_reserved_for_the_person(api, decide, monkeypatch):
    store = api.app.state.store
    down = FakeDecide()
    down.fail = J.JudgeError("unavailable", "down", 503)
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: judge.ordered([down, decide]))
    reserved = []
    real = judge.reserve_call

    def reserve(store, scope, action=judge.DECIDE_CALL, **kw):
        reserved.append((scope, action))
        return real(store, scope, action, **kw)

    monkeypatch.setattr(judge, "reserve_call", reserve)
    monkeypatch.setattr(C, "TOP", 5)
    tasks = [C.Wanted(f"ask:v:{n}", False, {"lane": "tasks", "title": f"Task {n}"}) for n in range(3)]
    mail = [C.Wanted(f"mail:box:{n}", True, {"lane": "mail", "subject": f"Mail {n}"}) for n in range(3)]
    with store.read() as c:
        engine = C.engine_for(store, c, BEN)
    found = C.rank(store, BEN, "Hide newsletters.", tasks + mail, engine, wait=10)
    assert C.idle(10)
    assert sorted(found.verdicts) == sorted([w.item_ref for w in tasks] + ["mail:box:0", "mail:box:1"])
    assert sorted(len(call) for call in decide.calls) == [1, 1, 3], "each mail alone; the tasks in one call"
    assert "Mail 2" not in json.dumps(decide.calls), "past TOP: never asked"
    assert reserved == [(f"inbox:{BEN}", judge.DECIDE_RANK)] * 6, "the Gateway try and the TypeSafe try, each call"


def test_one_ask_per_key_and_an_answer_for_an_item_that_moved_on_is_dropped():
    now = [0.0]
    cache = C.Cache(size=2, clock=lambda: now[0])
    old, new = (BEN, "r", C.LABEL, "ask:1", "v1"), (BEN, "r", C.LABEL, "ask:1", "v2")
    flight, mine = cache.want(old)
    assert mine and cache.want(old) == (flight, False)
    cache.want(new)
    assert cache.land(old, C.Verdict(3.0, 1.0, 0.0)) is False and flight.is_set() and cache.get(old) is None
    assert cache.land(new, C.Verdict(0.0, 0.0, 1.0)) and cache.get(new) == C.Verdict(0.0, 0.0, 1.0)
    failed = (BEN, "r", C.LABEL, "ask:2", "v1")
    cache.want(failed)
    cache.land(failed, None)
    assert cache.failed(failed) and cache.get(failed) is None
    now[0] += C.NEGATIVE_SECONDS + 1
    assert not cache.failed(failed), "asked again after the negative window"
    for n in range(3):
        key = (BEN, "r", C.LABEL, f"ask:{n + 3}", "v")
        cache.want(key)
        cache.land(key, C.Verdict(1.0, 0.5, 0.0))
    assert cache.get(new) is None, "the least recently used answer leaves past SIZE"
    now[0] += C.TTL_SECONDS + 1
    assert cache.get((BEN, "r", C.LABEL, "ask:5", "v")) is None, "and every answer after TTL"


def test_mail_input_is_its_stored_metadata_alone_and_task_text_is_clipped():
    card = {
        "lane": "mail",
        "kind": "mail",
        "sender": "Ana Example <ANA@acme.example>",
        "subject": "Lunch on Friday",
        "title": "Lunch on Friday",
        "list_id": "news.acme.example",
        "needs_owner": True,
        "_labels": ["CATEGORY_PROMOTIONS"],
        "snippet": "secret snippet",
        "body": "secret body",
        "created_at": "2026-12-01T00:00:00.000000Z",
        "msg_ids": ["m1"],
    }
    assert I.score_input(card, {"ana@acme.example"}) == {
        "lane": "mail",
        "from_name": "Ana Example",
        "from_addr": "ana@acme.example",
        "subject": "Lunch on Friday",
        "labels": ["CATEGORY_PROMOTIONS", "needs-owner"],
        "list_id": "news.acme.example",
        "known_sender": True,
    }
    task = {"lane": "tasks", "kind": "ask", "sender": ANA, "title": "Plan", "line": "x" * 1000, "due_at": "soon"}
    got = I.score_input(task, set())
    assert len(got["text"]) <= C.TEXT_CHARS and "due_at" not in json.dumps(got)
