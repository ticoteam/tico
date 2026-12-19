"""Stage 2 of the Inbox (backend/inbox_cache.py): Decide's answers about each item against the person's Inbox Rules.

Guards: no rules asks nothing; rules without Decide hide nothing; a read never waits on Decide past its moment and an
answer that lands later moves the item and tells the person's open Inbox; a pin keeps a hidden item in main; a failed
item stays in main and is not asked again at once, and a job that breaks still tells the open Inbox; mail goes one per
call, tasks and threads share one, and every provider attempt is reserved on the person's own `decide.rank` scope, an
attempt with no time left reserving nothing and one that never reached the provider giving its reservation back; a
queued ask is not sent once the rules are cleared or the person may no longer read its item; one ask per key at a
time, and an answer for an item that moved on is dropped; a cursor made before answers moved the order starts the list
again; which items are asked about and hidden is the whole Inbox's, whatever lane is read; a page's pin is the one its
section was found with; a thread's input names who wrote it; mail's input is its stored metadata alone. Fictional
people only: ana, ben, cara."""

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
from backend.tests.helpers.thread_seed import members_thread, say

ANA, BEN = "human:ana", "human:ben"


class FakeDecide:
    """Answers each item as the Gateway would: `hide` for an item whose title or subject is in `hidden`, a low priority
    for one in `low`. `gate`, when set, holds every call until it opens; `fail` raises instead. `calls` has the items of
    each call."""

    model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

    def __init__(self):
        self.calls, self.hidden, self.low, self.fail, self.gate = [], set(), set(), None, None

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
            names = {one["item"].get("title"), one["item"].get("subject")}
            hide = bool(names & self.hidden)
            answers[mine["priority"]] = {"score": 0.0 if hide else 1.0 if names & self.low else 3.0, "confidence": 0.9}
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


def test_the_top_of_the_list_is_asked_first_whatever_its_lane_and_a_refusal_for_the_hour_is_audited_as_budget(
    api, decide, monkeypatch
):
    """Calls are queued in Stage-3 order of their first item: a run of mail below the tasks never spends the hour's
    room before them. One worker, so the queue's order is the order the room is spent in."""
    from backend import limits

    store = api.app.state.store
    monkeypatch.setitem(limits.CEILINGS, "decide.rank", {"hr": 1})
    monkeypatch.setattr(C, "WORKERS", 1)
    tasks = [C.Wanted(f"ask:v:{n}", False, {"lane": "tasks", "title": f"Task {n}"}) for n in range(2)]
    mail = [C.Wanted(f"mail:box:{n}", True, {"lane": "mail", "subject": f"Mail {n}"}) for n in range(2)]
    with store.read() as c:
        engine = C.engine_for(store, c, BEN)
    found = C.rank(store, BEN, "Hide newsletters.", [tasks[0], mail[0], tasks[1], mail[1]], engine, wait=10)
    assert C.idle(10)
    assert sorted(found.verdicts) == ["ask:v:0", "ask:v:1"], "the tasks' one call, first in the list, had the room"
    assert decide.calls == [[{"lane": "tasks", "title": "Task 0"}, {"lane": "tasks", "title": "Task 1"}]]
    with store.read() as c:
        rows = [json.loads(r[0]) for r in c.execute("SELECT detail FROM events WHERE action='judge.call'")]
    assert sorted(r.get("error", "") for r in rows) == ["", "budget", "budget"], rows


def test_one_ask_per_key_and_an_answer_for_an_item_that_moved_on_is_dropped():
    now = [0.0]
    cache = C.Cache(size=2, clock=lambda: now[0])
    old, new = (BEN, "r", C.LABEL, "ask:1", "v1"), (BEN, "r", C.LABEL, "ask:1", "v2")
    verdict, flight, mine = cache.lookup(old)
    assert verdict is None and mine and flight is not None and cache.lookup(old) == (None, flight, False)
    cache.lookup(new)
    assert cache.land(old, C.Verdict(3.0, 1.0, 0.0)) is False and flight.is_set() and cache.get(old) is None
    assert cache.land(new, C.Verdict(0.0, 0.0, 1.0)) and cache.get(new) == C.Verdict(0.0, 0.0, 1.0)
    # A kept answer is still the newest the item wants once looked up: an answer for the key it moved off is dropped.
    _, again, _ = cache.lookup(old)
    assert again is not None
    assert cache.lookup(new) == (C.Verdict(0.0, 0.0, 1.0), None, False)
    assert cache.land(old, C.Verdict(3.0, 1.0, 0.0)) is False and again.is_set()
    failed = (BEN, "r", C.LABEL, "ask:2", "v1")
    cache.lookup(failed)
    cache.land(failed, None)
    assert cache.failed(failed) and cache.lookup(failed) == (None, None, False), "a failed key starts no flight"
    now[0] += C.NEGATIVE_SECONDS + 1
    assert not cache.failed(failed), "asked again after the negative window"
    for n in range(3):
        key = (BEN, "r", C.LABEL, f"ask:{n + 3}", "v")
        cache.lookup(key)
        cache.land(key, C.Verdict(1.0, 0.5, 0.0))
    assert cache.get(new) is None, "the least recently used answer leaves past SIZE"
    now[0] += C.TTL_SECONDS + 1
    assert cache.get((BEN, "r", C.LABEL, "ask:5", "v")) is None, "and every answer after TTL"


def test_readers_at_once_start_one_ask_and_none_after_its_answer_landed():
    cache = C.Cache()
    key = (BEN, "r", C.LABEL, "ask:1", "v1")
    start = threading.Barrier(8)
    found = []

    def look():
        start.wait(5)
        found.append(cache.lookup(key))

    readers = [threading.Thread(target=look) for _ in range(8)]
    for t in readers:
        t.start()
    for t in readers:
        t.join(5)
    assert sum(mine for _, _, mine in found) == 1 and len({id(flight) for _, flight, _ in found}) == 1
    cache.land(key, C.Verdict(1.0, 0.5, 0.0))
    assert cache.lookup(key) == (C.Verdict(1.0, 0.5, 0.0), None, False)


def test_no_time_left_reserves_nothing_and_an_attempt_never_sent_gives_its_reservation_back(api, monkeypatch):
    reserved, released, sent = [], [], []
    monkeypatch.setattr(judge, "reserve_call", lambda store, scope, action, **kw: reserved.append(scope) or "taken")
    monkeypatch.setattr(judge, "release_call", lambda store, action_id: released.append(action_id))
    raised = [None]

    def step(state, questions, label=None):
        sent.append(state)
        if raised[0]:
            raise raised[0]
        return {}

    attempt = C._reserving(api.app.state.store, BEN, step)
    now = [100.0]
    monkeypatch.setattr(J, "clock", lambda: now[0])
    with J.within(5):
        now[0] += 4.5
        with pytest.raises(J.JudgeError) as refused:
            attempt({}, {})
    assert refused.value.code == "unavailable" and (reserved, sent) == ([], []), "nothing reserved, nothing sent"
    raised[0] = J.JudgeError("unavailable", "no time was left to ask this provider", sent=False)
    with pytest.raises(J.JudgeError):
        attempt({}, {})
    assert released == ["taken"], "refused before it reached the provider: given back"
    raised[0] = J.JudgeError("unavailable", "down", 503)
    with pytest.raises(J.JudgeError):
        attempt({}, {})
    assert released == ["taken"], "the provider was asked: kept"


def test_a_job_that_breaks_still_tells_the_open_inbox_and_its_items_wait_out_the_failure(api, decide, monkeypatch):
    news = ask_ben(api, "Weekly newsletter")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")

    def broken(name):
        raise RuntimeError("the question set did not load")

    monkeypatch.setattr(J, "load_set", broken)
    inbox(api)
    assert C.idle(10)
    with api.app.state.store.read() as c:
        told = c.execute("SELECT subject_id FROM changes WHERE topic='setup' AND kind='inbox_ranked'").fetchall()
    assert [r[0] for r in told] == [BEN], "the open Inbox reads again, so it stops saying it is sorting"
    again = inbox(api)
    assert again["scoring"] is False and ref_of(api, news)["section"] == "main" and decide.calls == []


def queued(monkeypatch, decide):
    """One item per job and one worker, the first call held: every ask after it waits in the queue."""
    monkeypatch.setattr(DG, "MOST", 1)
    monkeypatch.setattr(C, "WORKERS", 1)
    decide.gate = threading.Event()


def test_a_queued_ask_is_not_sent_once_the_rules_are_cleared(api, decide, monkeypatch):
    ask_ben(api, "Weekly newsletter")
    ask_ben(api, "Launch plan")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    queued(monkeypatch, decide)
    assert inbox(api)["scoring"] is True
    put(api, "inbox/rules", {"rules": ""}, token="ben-test")
    decide.gate.set()
    assert C.idle(10)
    assert len(decide.calls) == 1, "the ask queued behind the first was never sent"


def test_a_queued_ask_is_not_sent_once_the_person_may_no_longer_read_its_item(api, decide, monkeypatch):
    made = [members_thread(api, members=(ANA, BEN), title=f"Lease {n}") for n in range(2)]
    for tid in made:
        say(api, tid, "@ben the lease?")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    queued(monkeypatch, decide)
    assert inbox(api)["scoring"] is True
    with api.app.state.store.transaction() as c:
        c.executemany("DELETE FROM thread_members WHERE thread_id=? AND actor=?", [(tid, BEN) for tid in made])
    decide.gate.set()
    assert C.idle(10)
    assert len(decide.calls) == 1, "the thread Ben lost while its ask waited was never sent"


def test_a_cursor_made_before_answers_moved_the_order_starts_the_list_again(api, decide):
    """Two items tie until Decide answers: page one shows the first, the answers put it below the other, and the old
    cursor would go on after it and never show the other. It starts the list again instead, saying so."""
    ask_ben(api, "Plan A")
    ask_ben(api, "Plan B")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.gate = threading.Event()
    page = inbox(api, limit=1)
    assert page["scoring"] is True and page["reset"] is False
    [top] = page["items"]
    decide.low = {top["title"]}
    decide.gate.set()
    assert C.idle(10)
    shown, cursor, resets = [], page["next_cursor"], []
    while cursor:
        more = inbox(api, limit=1, cursor=cursor)
        resets.append(more["reset"])
        shown += [i["item_ref"] for i in more["items"]]
        cursor = more["next_cursor"]
    assert resets == [True, False], "the old cursor starts the list again once; the new one goes on"
    assert len(set(shown)) == 2 and shown[-1] == top["item_ref"], "both shown, the one answered lower last"


def test_which_items_are_asked_about_and_hidden_is_the_whole_inboxs_whatever_lane_is_read(api, decide, monkeypatch):
    ask_ben(api, "Weekly newsletter")
    tid = members_thread(api, members=(ANA, BEN), title="Lease")
    say(api, tid, "@ben the lease?")
    top = inbox(api)["items"][0]  # no rules yet: nothing asked
    other = "threads" if top["lane"] == "tasks" else "tasks"
    put(api, "inbox/rules", {"rules": "Hide newsletters and leases."}, token="ben-test")
    decide.hidden = {"Weekly newsletter", "Lease"}
    monkeypatch.setattr(C, "TOP", 1)
    inbox(api, lane=other)
    assert C.idle(10)
    assert [[one["title"] for one in call] for call in decide.calls] == [[top["title"]]], "the whole Inbox's top item"
    assert get(api, "inbox/count", token="ben-test")["hidden"] == inbox(api)["counts"]["hidden"] == 1
    assert len(decide.calls) == 1, "the full read asks nothing more"
    assert [i["item_ref"] for i in inbox(api, lane=top["lane"], section="hidden")["items"]] == [top["item_ref"]]
    assert inbox(api, lane=other)["counts"]["hidden"] == 0


def test_a_pages_pin_is_the_one_its_section_was_found_with(api, decide, monkeypatch):
    from backend import inbox_marks

    news = ask_ben(api, "Weekly newsletter")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden = {"Weekly newsletter"}
    inbox(api)
    assert C.idle(10)
    [hidden] = inbox(api, section="hidden")["items"]
    real = C.rank

    def pin_between(*args, **kw):
        # The person pins it after the Inbox was built and before its page is made.
        with api.app.state.store.transaction() as c:
            inbox_marks._write(c, BEN, hidden["item_ref"], BEN, pinned=True)
        return real(*args, **kw)

    monkeypatch.setattr(C, "rank", pin_between)
    [still] = inbox(api, section="hidden")["items"]
    assert (still["requirement_id"], still["section"], still["pinned"]) == (news, "hidden", False)
    monkeypatch.setattr(C, "rank", real)
    assert ref_of(api, news)["pinned"] is True


def test_a_threads_input_names_who_wrote_its_newest_message(api, decide):
    tid = members_thread(api, members=(ANA, BEN), title="Lease")
    say(api, tid, "@ben the lease?", actor="human:cara")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    [item] = [i for i in inbox(api)["items"] if i["item_ref"] == "thread:" + tid]
    assert item["sender"] == "human:cara"
    assert C.idle(10)
    with api.app.state.store.read() as c:
        name = H.actor_name(c, "human:cara")
    [asked] = [one for call in decide.calls for one in call if one.get("title") == "Lease"]
    assert asked["from"] == name and name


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


def test_a_tasks_input_names_who_asked_and_settled_unscored_items_sit_below_scored_ones(api, decide, monkeypatch):
    """Tasks pass the resolved actor name to Decide, and once rules scoring settles, an unscored item past TOP does
    not cut ahead of a scored normal item at 0.50."""
    first = ask_ben(api, "Urgent task")
    second = ask_ben(api, "Tail task")
    put(api, "inbox/rules", {"rules": "Prioritize urgent tasks."}, token="ben-test")
    decide.low = {"Urgent task"}  # priority=1, needs_me=0.9 -> score ~0.6167; still below 0.50 if low enough:
    monkeypatch.setattr(C, "TOP", 1)
    inbox(api)
    assert C.idle(10)
    with api.app.state.store.read() as c:
        ana_name = H.actor_name(c, ANA)
    [asked] = [one for call in decide.calls for one in call]
    assert asked["from"] == ana_name and ana_name != ANA
    settled = inbox(api)
    assert settled["scoring"] is False
    by_req = {i["requirement_id"]: i for i in settled["items"] if i.get("requirement_id")}
    assert by_req[first]["score"] > by_req[second]["score"], "scored item stays ahead of unscored tail"
    assert by_req[second]["score"] <= 0.2001, "unscored tail drops from 0.50 to UNSCORED_SETTLED"


def test_high_confidence_hide_auto_clears_unmentioned_threads_and_mail_but_never_tasks_or_mentions(
    api, decide, monkeypatch
):
    """p_hide >= AUTO_CLEAR_AT (0.90) marks unmentioned threads Done and archives eligible mail in Gmail (reversible),
    while Tasks and @mention threads stay safely in Hidden."""
    from backend import gmail_live, gmail_watch, google_tokens
    from backend.modules.channels.mail import inbox_mail as M, mailbox_access

    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    M.clear()
    # 1) Unmentioned thread (should auto-mark Done) and @mention thread (must stay in Hidden).
    fyi_tid = members_thread(api, members=(ANA, BEN), title="Noisy bot digest")
    say(api, fyi_tid, "Routine status update.")
    at_tid = members_thread(api, members=(ANA, BEN), title="Direct question")
    say(api, at_tid, "@ben please look.")
    # 2) Task ask (must stay in Hidden, never closed).
    task_req = ask_ben(api, "Task newsletter")
    # 3) Personal mail: one plain promo (should auto-archive) and one needs_owner (must stay in Hidden).
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-ben', 'ben@acme.example', 'ben', 'personal', 'active', ?, ?, ?)",
            (BEN, H.now(), H.now()),
        )
    mail_rows = [
        {
            "id": "m-spam",
            "thread_id": "t-spam",
            "from": "Promo <p@ad.example>",
            "subject": "Big Sale",
            "list_id": "",
            "internal_date": "1764900000000",
            "label_ids": ["INBOX", "UNREAD"],
        },
        {
            "id": "m-vip",
            "thread_id": "t-vip",
            "from": "Founder <f@vip.example>",
            "subject": "Owner Mail",
            "list_id": "",
            "internal_date": "1764900100000",
            "label_ids": ["INBOX", "UNREAD", "Label_9"],
        },
    ]
    archived = []
    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: "token")
    monkeypatch.setattr(
        gmail_live, "inbox_unread", lambda c, addr, limit, **k: [m for m in mail_rows if m["id"] not in archived]
    )
    monkeypatch.setattr(
        gmail_live, "labels", lambda c, addr, **k: [{"id": "Label_9", "name": "hub/needs-owner", "type": "user"}]
    )
    monkeypatch.setattr(
        gmail_live,
        "organize",
        lambda c, addr, ids, add=(), remove=(): archived.extend(ids) if "INBOX" in remove else None,
    )
    monkeypatch.setattr(mailbox_access, "may", lambda *a: {"organize": True})
    monkeypatch.setattr(google_tokens, "covered", lambda *a: True)

    put(api, "inbox/rules", {"rules": "Hide noisy digests, promos, and newsletters."}, token="ben-test")
    decide.hidden = {"Noisy bot digest", "Direct question", "Task newsletter", "Big Sale", "Owner Mail"}
    inbox(api)
    assert C.idle(10)

    # Unmentioned thread is marked Done (gone from main and hidden), while @mention thread, task, and needs_owner mail stay in Hidden.
    after_main = {i["item_ref"] for i in inbox(api)["items"]}
    after_hidden = {i["item_ref"] for i in inbox(api, section="hidden")["items"]}
    assert f"thread:{fyi_tid}" not in after_main and f"thread:{fyi_tid}" not in after_hidden
    assert archived == ["m-spam"], "plain high-confidence hidden mail archived; needs_owner mail untouched"
    assert "mail:box-ben:t-spam" not in after_main and "mail:box-ben:t-spam" not in after_hidden
    assert f"thread:{at_tid}" in after_hidden, "@mention thread stays safely in Hidden"
    assert "mail:box-ben:t-vip" in after_hidden, "needs_owner mail stays safely in Hidden"
    assert any(i.get("requirement_id") == task_req for i in inbox(api, section="hidden")["items"]), (
        "task stays in Hidden"
    )

    # A new reply on the auto-cleared thread brings it right back (reversible!).
    decide.hidden.discard("Noisy bot digest")
    say(api, fyi_tid, "@ben actually need you here.")
    inbox(api)
    assert C.idle(10)
    assert f"thread:{fyi_tid}" in {i["item_ref"] for i in inbox(api)["items"]}
    M.clear()


def test_superseded_scoring_job_does_not_poison_failed_cache_and_notifies_bell(api, decide):
    from backend import events

    store = api.app.state.store
    item = C.Wanted("ask:v:1", False, {"lane": "tasks", "title": "Weekly newsletter"})
    key = C.key_of(BEN, "Hide newsletters.", item.item_ref, item.state)
    with store.read() as c:
        engine = C.engine_for(store, c, BEN)
    before_gen = events.bell(store).generation

    # check() rejects the key (simulating rules changed before Decide ran): job must cancel, not poison _failed.
    found = C.rank(store, BEN, "Hide newsletters.", [item], engine, wait=10, check=lambda _keys: set())
    assert C.idle(10)
    assert found.verdicts == {} and decide.calls == []
    assert not C.CACHE.failed(key)
    assert events.bell(store).generation > before_gen

    # Reverting back to the original rules scores the item immediately instead of waiting NEGATIVE_SECONDS.
    decide.hidden = {"Weekly newsletter"}
    reverted = C.rank(store, BEN, "Hide newsletters.", [item], engine, wait=10)
    assert C.idle(10)
    assert item.item_ref in reverted.verdicts and len(decide.calls) == 1


def kept_rows(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT item_ref, rules_digest, label, item_version FROM inbox_answers").fetchall()


def restart():
    """A deploy or a restart: nothing kept in this process's memory."""
    assert C.idle(10)
    C.CACHE.clear()


def test_answers_outlive_a_restart_and_the_count_and_list_hide_at_once_without_asking(api, decide):
    news = ask_ben(api, "Weekly newsletter")
    launch = ask_ben(api, "Launch plan")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden = {"Weekly newsletter"}
    inbox(api)
    assert C.idle(10)
    assert len(decide.calls) == 1
    assert len(kept_rows(api)) == 2, "each answer is written with its key as it lands"
    restart()
    after = inbox(api)
    assert (after["ranked_by"], after["scoring"]) == ("rules", False), "nothing left to score"
    shown = {i.get("requirement_id") for i in after["items"]}
    assert launch in shown and news not in shown
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1
    assert len(decide.calls) == 1, "a restart asks Decide nothing again"


def test_a_count_before_any_read_applies_a_kept_row_only_at_the_items_version(api, decide):
    """A count builds no inputs: after a restart it applies a row only for an item it has a version for, at that
    version (an ask has none, so it waits for the first read)."""
    ask_ben(api, "Weekly newsletter")
    rules = "Hide newsletters."
    put(api, "inbox/rules", {"rules": rules}, token="ben-test")
    decide.hidden = {"Weekly newsletter"}
    inbox(api)
    restart()
    ref = kept_rows(api)[0][0]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_answers SET item_version='v1'")
    with api.app.state.store.read() as c:
        assert C.rank_cached(BEN, rules, {ref: "v1"}, object(), c=c).verdicts[ref].hide > 0.5
        assert C.rank_cached(BEN, rules, {ref: "v2"}, object(), c=c).verdicts == {}, "another version: not applied"
        assert C.rank_cached(BEN, rules, {ref: ""}, object(), c=c).verdicts == {}, "no version: not applied"
        assert C.rank_cached(BEN, "Other rules.", {ref: "v1"}, object(), c=c).verdicts == {}, "other rules: not applied"


def test_a_kept_answer_is_never_read_for_a_changed_item_or_changed_rules_and_old_rows_go(api, decide, monkeypatch):
    news = ask_ben(api, "Weekly newsletter")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden = {"Weekly newsletter"}
    inbox(api)
    restart()
    # The item changed while no one looked: its row's input is not the item's, so it is asked again, not hidden.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET title='Launch plan' WHERE title='Weekly newsletter'")
    decide.gate = threading.Event()
    changed = inbox(api)
    assert changed["scoring"] is True and ref_of(api, news)["section"] == "main"
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0
    assert len(decide.calls) == 2
    decide.gate.set()
    assert C.idle(10)
    # New rules: the rows under the old ones are never read, and go once an answer under the new ones lands.
    put(api, "inbox/rules", {"rules": "Hide launches."}, token="ben-test")
    before = {r[1] for r in kept_rows(api)}
    restart()
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0, "a row under the old rules is not applied"
    decide.hidden = {"Launch plan"}
    inbox(api)
    assert C.idle(10)
    assert len(decide.calls) == 3
    after = {r[1] for r in kept_rows(api)}
    assert after and not (after & before), "only rows under the person's rules now are left"
    # A row past its week is not read, and goes with the next answer that lands.
    restart()
    monkeypatch.setattr(C, "_wall", lambda: __import__("time").time() + C.TTL_SECONDS + 60)
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0
    inbox(api)
    assert C.idle(10)
    assert len(decide.calls) == 4, "asked again, as the week in memory would"
    with api.app.state.store.read() as c:
        ages = [r[0] for r in c.execute("SELECT answered_at FROM inbox_answers")]
    assert ages and min(ages) > __import__("time").time(), "only the fresh answer is left"


def test_an_answer_for_an_item_that_moved_on_is_not_kept(api, decide):
    ask_ben(api, "Weekly newsletter")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    decide.hidden, decide.gate = {"Weekly newsletter"}, threading.Event()
    inbox(api)
    # While it is asked, the item changes and a read wants its new key: the old answer is neither used nor written.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET title='Launch plan' WHERE title='Weekly newsletter'")
    inbox(api)
    decide.gate.set()
    assert C.idle(10)
    with api.app.state.store.read() as c:
        digests = {r[0] for r in c.execute("SELECT input_digest FROM inbox_answers")}
    wanted = {k[4] for k in C.CACHE._wanted.values()}
    assert digests and digests <= wanted, "only the answer for the item as it is now is written"
