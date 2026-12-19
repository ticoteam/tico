"""The Inbox lifecycle's promises, each the replay of a path a TLA+ model of it (Lifecycle, Decide, Folds) once found
broken: a person's @ or DM is never hidden, cleared or dropped for age; a snooze wakes into the list; a pin keeps a
root listed; an undo sticks at its version; auto-clear clears only what Decide was asked about, under the rules it was
asked under; the count agrees with the list; the daily tidy leaves one copy of a duplicate. Fictional people only:
ana, ben, cara; finance (a bot)."""

import threading
from datetime import datetime, timedelta, timezone

import pytest

from clients import judge as J

from backend import decide_groups as DG
from backend import inbox_cache as C
from backend import inbox_daily_tidy as DT
from backend import inbox_threads as IT
from backend import inbox_tidy as T
from backend import judge
from backend import threads
from backend.tests.helpers.api import get, post, put, setup_attempt
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401

ANA, BEN = "human:ana", "human:ben"


def stamp(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def age(api, root, days):
    at = stamp(days)
    with api.app.state.store.transaction() as c:
        ids = [root] + [r[0] for r in c.execute("SELECT id FROM conversations WHERE root_id=?", (root,))]
        for cid in ids:
            c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (at, cid))
            c.execute("UPDATE conversations SET last_message_at=?, created_at=? WHERE id=?", (at, at, cid))


def refs(api, token, section="main"):
    body = get(api, f"inbox?section={section}", token=token)
    return {i["item_ref"] for i in body["items"]}


def mark_of(api, person, ref):
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT state, at_version, until, by FROM inbox_marks WHERE person_id=? AND item_ref=?", (person, ref)
        ).fetchone()
    return dict(row) if row else None


def version(api, root):
    with api.app.state.store.read() as c:
        return IT.versions(c, [root])[root]


@pytest.fixture
def decide(api, monkeypatch):
    C.CACHE.clear()
    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    yield fake
    if fake.gate is not None:
        fake.gate.set()
    assert C.idle(10)
    C.CACHE.clear()


# 1. A person's @ stays in main however sure a rules "hide" is.
def test_a_persons_at_is_never_hidden_by_the_rules(api, decide):
    tid = members_thread(api, members=(ANA, BEN), title="Direct question")
    say(api, tid, "@ben please look.")
    put(api, "inbox/rules", {"rules": "Hide questions."}, token="ben-test")
    decide.hidden = {"Direct question"}
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert "thread:" + tid in refs(api, "ben-test")
    assert "thread:" + tid not in refs(api, "ben-test", "hidden")
    assert mark_of(api, BEN, "thread:" + tid) is None


# 2. A person's unread DM is never auto-cleared, nor hidden.
def test_a_persons_dm_is_never_auto_cleared(api, decide):
    with api.app.state.store.transaction() as c:
        tid = threads.dm(c, "human:cara", [BEN], title="Lease")["id"]
    say(api, tid, "Call me when you can.")
    put(api, "inbox/rules", {"rules": "Hide leases."}, token="ben-test")
    decide.hidden = {"Lease"}
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert (mark_of(api, BEN, "thread:" + tid) or {}).get("state") is None
    assert "thread:" + tid in refs(api, "ben-test")


# 3. A person's @ older than 45 days, still unanswered, stays in the Inbox and the count.
def test_an_old_unanswered_at_stays(api):
    tid = members_thread(api, title="From Cara")
    say(api, tid, "@ana a word on the lease?")
    age(api, tid, IT.INBOX_MAX_AGE_DAYS + 1)
    assert "thread:" + tid in refs(api, "ana-test")
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == 1


# 4a. A snooze wakes into the list, though the thread was read while snoozed.
def test_snooze_read_while_snoozed_wakes_into_main(api):
    tid = members_thread(api, title="Plain update")
    say(api, tid, "Here is the update.")
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    put(
        api,
        "inbox/marks",
        {"item_ref": "thread:" + tid, "state": "snoozed", "until": until, "expected_version": version(api, tid)},
        token="ana-test",
    )
    post(api, f"threads/{tid}/read", {"seq": 10**6}, token="ana-test")
    woke = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_marks SET until=? WHERE person_id=? AND item_ref=?", (woke, ANA, "thread:" + tid))
    assert "thread:" + tid in refs(api, "ana-test")


# 4b. An @ snoozed past 45 days wakes into the list.
def test_old_snoozed_at_wakes_into_main(api):
    tid = members_thread(api, title="From Cara")
    say(api, tid, "@ana a word on the lease?")
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    put(
        api,
        "inbox/marks",
        {"item_ref": "thread:" + tid, "state": "snoozed", "until": until, "expected_version": version(api, tid)},
        token="ana-test",
    )
    age(api, tid, IT.INBOX_MAX_AGE_DAYS + 1)
    woke = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_marks SET until=? WHERE person_id=? AND item_ref=?", (woke, ANA, "thread:" + tid))
    assert "thread:" + tid in refs(api, "ana-test")


# 5. A pinned thread stays in main once read.
def test_pinned_thread_stays_once_read(api):
    tid = members_thread(api, title="Pinned talk")
    say(api, tid, "Here is the plan.")
    put(api, "inbox/marks", {"item_ref": "thread:" + tid, "pinned": True}, token="ana-test")
    assert "thread:" + tid in refs(api, "ana-test")
    say(api, tid, "Thanks, on it.", actor=ANA)
    assert "thread:" + tid in refs(api, "ana-test"), "a reply alone keeps it"
    post(api, f"threads/{tid}/read", {"seq": 10**6}, token="ana-test")
    assert "thread:" + tid in refs(api, "ana-test")


# 6a. An undo of the quiet-10-days rule's Done sticks: the next read does not clear it again.
def test_undo_of_quiet_done_sticks(api):
    setup_attempt(api, "finance")
    tid = members_thread(api, title="Quiet notice")
    say(api, tid, "@ana Quiet notice.", actor="bot:finance")
    age(api, tid, T.AGENT_QUIET_DAYS + 1)
    assert "thread:" + tid not in refs(api, "ana-test")
    put(api, "inbox/marks", {"item_ref": "thread:" + tid, "clear_state": True}, token="ana-test")
    assert "thread:" + tid in refs(api, "ana-test")
    assert (mark_of(api, ANA, "thread:" + tid) or {}).get("state") is None


# 6b. An undone auto-clear is not cleared again at the same version when Decide is asked again.
def test_undo_of_auto_clear_sticks(api, decide):
    tid = members_thread(api, members=(ANA, BEN), title="Noisy bot digest")
    say(api, tid, "Routine status update.")
    put(api, "inbox/rules", {"rules": "Hide digests."}, token="ben-test")
    decide.hidden = {"Noisy bot digest"}
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    v = version(api, tid)
    assert mark_of(api, BEN, "thread:" + tid)["state"] == "done"
    put(api, "inbox/marks", {"item_ref": "thread:" + tid, "clear_state": True}, token="ben-test")
    assert mark_of(api, BEN, "thread:" + tid) is None or mark_of(api, BEN, "thread:" + tid).get("state") is None
    # The answer expires (TTL / LRU / rules saved again): forget it and its row.
    C.CACHE.clear()
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM inbox_answers")
    get(api, "inbox", token="ben-test")
    assert C.idle(10)
    assert (mark_of(api, BEN, "thread:" + tid) or {}).get("state") is None
    assert version(api, tid) == v
    assert "thread:" + tid in refs(api, "ben-test")


# 7. A person's @ posted while Decide thinks keeps the thread: auto-clear clears only the version it asked about.
def test_at_posted_during_the_call_is_not_auto_cleared(api, decide):
    tid = members_thread(api, members=(ANA, BEN), title="Noisy bot digest")
    say(api, tid, "Routine status update.")
    put(api, "inbox/rules", {"rules": "Hide digests."}, token="ben-test")
    decide.hidden, decide.gate = {"Noisy bot digest"}, threading.Event()
    get(api, "inbox", token="ben-test")
    say(api, tid, "@ben need you on this now.")
    decide.gate.set()
    assert C.idle(10)
    assert (mark_of(api, BEN, "thread:" + tid) or {}).get("state") is None
    assert "thread:" + tid in refs(api, "ben-test")


# 8. Rules changed during the call: the old rules' answer clears nothing.
def test_rules_changed_during_the_call_clear_nothing(api, decide):
    tid = members_thread(api, members=(ANA, BEN), title="Noisy bot digest")
    say(api, tid, "Routine status update.")
    put(api, "inbox/rules", {"rules": "Hide digests."}, token="ben-test")
    decide.hidden, decide.gate = {"Noisy bot digest"}, threading.Event()
    get(api, "inbox", token="ben-test")
    put(api, "inbox/rules", {"rules": "Show me everything."}, token="ben-test")
    decide.gate.set()
    assert C.idle(10)
    assert (mark_of(api, BEN, "thread:" + tid) or {}).get("state") is None


# 9. A message that leaves Decide's input the same (the card's line stays the @) lands while the answer is in flight:
# the count places the thread where the list does.
def test_count_agrees_with_list_after_a_same_input_message(api, decide):
    setup_attempt(api, "finance")
    tid = members_thread(api, members=(ANA, BEN), title="Noisy bot digest")
    say(api, tid, "@ben routine status update.", actor="bot:finance")
    put(api, "inbox/rules", {"rules": "Hide digests."}, token="ben-test")
    decide.hidden, decide.gate = {"Noisy bot digest"}, threading.Event()
    get(api, "inbox", token="ben-test")
    say(api, tid, "Also, no rush.")
    decide.gate.set()
    assert C.idle(10)
    count = get(api, "inbox/count", token="ben-test")
    assert "thread:" + tid in refs(api, "ben-test", "hidden"), "the answer still places it"
    assert len(decide.calls) == 1, "Decide's input did not change"
    assert count["hidden"] == 1, count
    assert not C.CACHE.moved(BEN, "Hide digests.", {"thread:" + tid: version(api, tid)}), (
        "the count builds in full once, not on every read"
    )


class TidyDecide:
    model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

    def __init__(self):
        self.says = {}

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
        answers = {}
        for one, mine in items:
            title = one["item"].get("title") or one["item"].get("subject")
            pick, sure = self.says.get(title, ("keep", 0.9))
            answers[mine["verdict"]] = {"choice": pick, "confidence": sure}
        return {
            "model": self.model,
            "provider": self.provider,
            "usage": {"input_tokens": 1},
            "ms": 1,
            "answers": answers,
        }


# 10. The daily tidy never clears both copies: a duplicate whose kept copy it clears as past stays.
def test_daily_tidy_leaves_one_copy(api, monkeypatch):
    C.CACHE.clear()
    with api.app.state.store.transaction() as c:
        for (pid,) in c.execute("SELECT id FROM humans").fetchall():
            if "human:" + pid != ANA:
                DT.set_on(c, "human:" + pid, False)
    fake = TidyDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    setup_attempt(api, "finance")
    old = members_thread(api, title="Rent is due")
    say(api, old, "@ana Rent is due.", actor="bot:finance")
    new = members_thread(api, title="Rent is due today")
    say(api, new, "@ana Rent is due today.", actor="bot:finance")
    fake.says = {"Rent is due": ("duplicate", 0.95), "Rent is due today": ("past", 0.95)}
    DT.sweep(api.app.state.store, api.app.state.auth, most=50)
    assert (mark_of(api, ANA, "thread:" + new) or {}).get("state") == "done"
    assert (mark_of(api, ANA, "thread:" + old) or {}).get("state") is None


# 4c. A woken snooze takes a place whatever the cap on roots one bot alone raised.
def test_a_woken_snooze_is_not_cut_by_the_cap_on_a_bots_roots(api):
    setup_attempt(api, "finance")
    tid = members_thread(api, title="Snoozed notice")
    say(api, tid, "@ana snoozed notice.", actor="bot:finance")
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    put(
        api,
        "inbox/marks",
        {"item_ref": "thread:" + tid, "state": "snoozed", "until": until, "expected_version": version(api, tid)},
        token="ana-test",
    )
    for n in range(IT.BOT_ROOTS_EACH + 1):
        say(api, members_thread(api, title=f"Newer {n}"), f"@ana newer {n}.", actor="bot:finance")
    woke = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_marks SET until=? WHERE person_id=? AND item_ref=?", (woke, ANA, "thread:" + tid))
    assert "thread:" + tid in refs(api, "ana-test")
