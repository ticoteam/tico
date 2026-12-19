"""Duplicates in the Inbox (backend/inbox_folds.py): a thread or mail about the same matter as a task or thread in the
main list is folded under it into Hidden.

Guards: a same title folds with no model asked; a model answer folds only at the `fold` threshold, never below it and
never for `new`; two outside senders are never compared (mail never wins) and two different pros' payment complaints
never fold; a Tasks item never folds; a thread folds only into an older thread; Pin brings a fold back; the count
agrees with the list; a new message on a folded item asks again; a folded item whose card leaves the main list comes
back; a queued ask is not sent once the person may no longer read an option. Fictional people only: ana, ben, cara."""

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from clients import judge as J

from backend import decide_groups as DG
from backend import hubdb as H
from backend import inbox_cache as C
from backend import inbox_folds as F
from backend import judge
from backend.tests.helpers.api import get, put
from backend.tests.helpers.thread_seed import members_thread, say

# Mail a moment old: older than inbox_rank.MAIL_QUIET_DAYS would go to Hidden by itself.
RECENT_MS = str(int(time.time() * 1000) - 3_600_000)

ANA, BEN = "human:ana", "human:ben"


class FakeDecide:
    """Answers the Inbox Rules' calls with everything in main, and each `covered` call from `same`: the candidate's
    title or subject -> (the title of the option it picks, how sure); anything else is `new`. `covered` has each
    candidate asked about (its title, its option titles); `batches` how many candidates each call held. `gate`, when
    set, holds each `covered` call until it opens."""

    model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

    def __init__(self):
        self.covered, self.batches, self.same, self.gate = [], [], {}, None
        self.hides, self.ranked = {}, 0  # title -> how sure it is to hide; the items the rules were asked about

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
        if any("covered" in mine for _one, mine in items):
            self.batches.append(len(items))
            if self.gate is not None:
                assert self.gate.wait(10)
            answers = {}
            for one, mine in items:
                name = one["candidate"].get("title") or one["candidate"].get("subject")
                titles = {k: v.get("title") for k, v in one["existing"].items()}
                self.covered.append((name, sorted(t for t in titles.values() if t)))
                want, sure = self.same.get(name, (None, 0.95))
                pick = next((k for k, t in titles.items() if want and t == want), "new")
                answers[mine["covered"]] = {"choice": pick, "confidence": sure}
        else:
            answers = {}
            for one, mine in items:
                self.ranked += 1
                answers[mine["priority"]] = {"score": 2.0, "confidence": 0.9}
                answers[mine["needs_me"]] = {"noul": 0.8}
                answers[mine["hide"]] = {"noul": self.hides.get((one.get("item") or one).get("title"), 0.05)}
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
    F.clear()
    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    yield fake
    if fake.gate is not None:
        fake.gate.set()
    assert C.idle(10)
    C.CACHE.clear()
    F.clear()


def inbox(api, **query):
    path = "inbox" + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
    return get(api, path, token="ben-test")


def ask_ben(api, title):
    """Ana asks Ben for an OK on a new task: the ask's card."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, title, "Details.", ANA, lint=False)
        version = H.task(c, task["id"])["version"]
        rid = H.task_ask(c, ANA, task["id"], BEN, "OK this?", kind="ok", seen_version=version)["requirement_id"]
    [card] = [i for i in inbox(api)["items"] if i.get("requirement_id") == rid]
    return card


def thread_for_ben(api, title, text="@ben can you look?", actor="bot:finance"):
    """A thread an agent (by default) raised with an @ of Ben."""
    tid = members_thread(api, members=(ANA, BEN), title=title)
    say(api, tid, text, actor=actor)
    return tid


def read_settled(api):
    """A read that asks, its answers landed, and the read after them."""
    inbox(api)
    assert C.idle(10)
    return inbox(api)


def sections(api):
    main = {i["item_ref"]: i for i in inbox(api)["items"]}
    hidden = {i["item_ref"]: i for i in inbox(api, section="hidden")["items"]}
    return main, hidden


def card(ref, lane, title, created_at="2026-12-10T00:00:00Z"):
    return {"item_ref": ref, "lane": lane, "title": title, "created_at": created_at, "item_version": "v1"}


# ----------------------------------------------------------------------------------------------------- the plan alone
def test_mail_never_wins_so_two_outside_senders_are_never_compared():
    """Two different pros' payment complaints: neither may fold into the other, and nothing is asked."""
    main = [
        card("mail:b:t1", "mail", "Payment missing for my cleaning on Dec 3"),
        card("mail:b:t2", "mail", "Payment missing for my cleaning on Dec 3"),
        card("mail:b:t3", "mail", "Where is my payment for last week?"),
    ]
    assert F.plan(main, set()) == []


def test_a_task_never_folds_and_a_thread_folds_only_into_an_older_thread():
    task = card("ask:v1:r1", "tasks", "Pay AWS past-due invoice", "2026-12-12T00:00:00Z")
    older = card("thread:old", "threads", "Estes AAA filing fee", "2026-12-01T00:00:00Z")
    newer = card("thread:new", "threads", "Estes AAA filing fee", "2026-12-05T00:00:00Z")
    planned = {
        cd["item_ref"]: ([w["item_ref"] for w in ws], same) for cd, ws, same in F.plan([task, older, newer], set())
    }
    assert "ask:v1:r1" not in planned, "an ask is a decision: never a duplicate"
    assert "thread:old" not in planned, "the older thread is never folded into the newer one"
    assert planned["thread:new"] == (["thread:old"], True)


def test_same_title_reads_through_reply_prefixes_and_a_winners_label_and_pins_are_never_candidates():
    task = card("ask:v1:r1", "tasks", "Pay AWS past-due invoice")
    thread = card("thread:t", "threads", "Money: AWS invoice past due", "2026-12-01T00:00:00Z")
    mail = card("mail:b:t1", "mail", "Re: Pay AWS past-due invoice")
    bill = card("mail:b:t2", "mail", "AWS invoice past due")
    planned = {cd["item_ref"]: (ws[0]["item_ref"], same) for cd, ws, same in F.plan([task, thread, mail, bill], set())}
    assert planned["mail:b:t1"] == ("ask:v1:r1", True)
    assert planned["mail:b:t2"] == ("thread:t", True), "the agent's label is read off the winner"
    assert planned["thread:t"][1] is False, "a candidate's own label is kept: asked, not folded on its title"
    assert "mail:b:t1" not in {cd["item_ref"] for cd, _ws, _s in F.plan([task, thread, mail, bill], {"mail:b:t1"})}


def test_a_title_alone_never_folds_two_peoples_matters_or_a_one_word_title():
    """'Maria Lopez: pay missing' and 'Jose Ruiz: pay missing' are two matters: asked, never folded on the title."""
    maria = card("thread:m", "threads", "Maria Lopez: pay missing Dec 3", "2026-12-01T00:00:00Z")
    jose = card("thread:j", "threads", "Jose Ruiz: pay missing Dec 3", "2026-12-02T00:00:00Z")
    task = card("ask:v1:r1", "tasks", "Invoice")
    mail = card("mail:b:t1", "mail", "Invoice")
    planned = {cd["item_ref"]: same for cd, _ws, same in F.plan([maria, jose, task, mail], set())}
    assert planned == {"thread:j": False, "mail:b:t1": False}, "both asked, neither folded on its title alone"


def test_only_a_shared_distinctive_word_is_asked_about_and_common_words_do_not_count():
    main = [card(f"ask:v{n}:r", "tasks", f"Weekly update {n}") for n in range(8)] + [
        card("ask:v9:r", "tasks", "Estes arbitration fee"),
        card("mail:b:t1", "mail", "AAA Consumer Filing: Estes v. Acme"),
        card("mail:b:t2", "mail", "Weekly update from the newsletter"),
    ]
    planned = {cd["item_ref"]: [w["item_ref"] for w in ws] for cd, ws, _same in F.plan(main, set())}
    assert planned == {"mail:b:t1": ["ask:v9:r"]}, "'weekly'/'update' are in most titles: nothing asked for t2"


def test_folds_need_the_threshold_and_both_cards_in_main_and_hand_on_through_a_chain():
    answers = {
        "mail:a": F.Fold("thread:x", 0.9),
        "mail:b": F.Fold("thread:x", 0.84),
        "mail:c": F.Fold("", 0.99),
        "mail:d": F.Fold("thread:gone", 0.99),
        "thread:x": F.Fold("ask:1", 0.9),
    }
    present = {"mail:a", "mail:b", "mail:c", "mail:d", "thread:x", "ask:1"}
    assert F.folds(answers, present, 0.85) == {"mail:a": "ask:1", "thread:x": "ask:1"}
    assert (
        F.folds({"thread:a": F.Fold("thread:b", 1), "thread:b": F.Fold("thread:a", 1)}, {"thread:a", "thread:b"}, 0.85)
        == {}
    )


def test_the_fold_threshold_is_the_covered_sets():
    assert F.threshold() == J.load_set("covered")["thresholds"]["fold"] == 0.85


# ------------------------------------------------------------------------------------------------- through the Inbox
def test_a_same_title_thread_folds_under_its_task_with_no_model_asked_and_a_pin_brings_it_back(api, decide):
    task = ask_ben(api, "Gmail routing for Steven")
    tid = thread_for_ben(api, "Gmail routing for Steven")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    main, hidden = sections(api)
    ref = f"thread:{tid}"
    assert task["item_ref"] in main and ref not in main
    assert hidden[ref]["hidden_by"] == "Same as Gmail routing for Steven"
    assert hidden[ref]["folded_into"] == task["item_ref"]
    assert decide.covered == [], "a same title folds with no model asked"
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1, "the count agrees with the list"
    put(api, "inbox/marks", {"item_ref": ref, "pinned": True}, token="ben-test")
    main, hidden = sections(api)
    assert ref in main and ref not in hidden
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0


def test_a_thread_folds_on_decides_answer_at_the_threshold_and_never_below_it_or_for_new(api, decide):
    ask_ben(api, "Pay Estes arbitration fee")
    sure = thread_for_ben(api, "Legal: Estes AAA case filing")
    unsure = thread_for_ben(api, "Estes cleaning schedule")
    other = thread_for_ben(api, "Estes property photos")
    decide.same = {
        "Legal: Estes AAA case filing": ("Pay Estes arbitration fee", 0.92),
        "Estes cleaning schedule": ("Pay Estes arbitration fee", 0.80),
    }
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    main, hidden = sections(api)
    assert f"thread:{sure}" in hidden and hidden[f"thread:{sure}"]["hidden_by"] == "Same as Pay Estes arbitration fee"
    assert f"thread:{unsure}" in main, "0.80 is below the fold threshold"
    assert f"thread:{other}" in main, "`new`: not a duplicate"
    asked = {name for name, _options in decide.covered}
    assert asked >= {"Legal: Estes AAA case filing", "Estes cleaning schedule", "Estes property photos"}
    assert decide.batches == [len(decide.covered)], "threads share one call (decide_groups)"
    calls = len(decide.covered)
    read_settled(api)
    assert len(decide.covered) == calls, "kept: the reads after it ask nothing"
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1


def test_two_pros_payment_complaints_never_fold_into_each_other_or_into_the_others_thread(api, decide):
    """Maria's complaint is in an agent's thread; Jose's arrives as its own thread with the same words. Decide is asked
    and says `new`: both stay in main."""
    maria = thread_for_ben(api, "Payment missing: Maria Lopez Dec 3 clean", "@ben Maria says her pay is missing")
    jose = thread_for_ben(api, "Payment missing: Jose Ruiz Dec 3 clean", "@ben Jose says his pay is missing")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    main, _hidden = sections(api)
    assert {f"thread:{maria}", f"thread:{jose}"} <= set(main)
    assert [name for name, _ in decide.covered] == ["Payment missing: Jose Ruiz Dec 3 clean"], (
        "only the newer thread is asked, about the older one"
    )


def test_a_new_message_on_a_folded_thread_asks_again_and_a_card_that_leaves_main_brings_its_fold_back(api, decide):
    task = ask_ben(api, "Pay Estes arbitration fee")
    tid = thread_for_ben(api, "Legal: Estes AAA case filing")
    decide.same = {"Legal: Estes AAA case filing": ("Pay Estes arbitration fee", 0.92)}
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    assert f"thread:{tid}" in sections(api)[1]
    decide.same = {}
    say(api, tid, "@ben the hearing moved, this is separate now", actor="bot:finance")
    read_settled(api)
    assert len(decide.covered) == 2, "the new version was asked about again"
    assert f"thread:{tid}" in sections(api)[0], "Decide now says new: back in main"
    decide.same = {"Legal: Estes AAA case filing": ("Pay Estes arbitration fee", 0.92)}
    say(api, tid, "@ben never mind, same fee", actor="bot:finance")
    read_settled(api)
    assert f"thread:{tid}" in sections(api)[1]
    until = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    version = sections(api)[0][task["item_ref"]]["item_version"]
    put(
        api,
        "inbox/marks",
        {"item_ref": task["item_ref"], "state": "snoozed", "until": until, "expected_version": version},
        token="ben-test",
    )
    assert f"thread:{tid}" in sections(api)[0], "its card left the main list: the fold comes back"


def test_a_queued_fold_ask_is_not_sent_once_the_person_may_no_longer_read_an_option(api, decide, monkeypatch):
    from backend import inbox as I

    ask_ben(api, "Pay Estes arbitration fee")
    thread_for_ben(api, "Legal: Estes AAA case filing")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    monkeypatch.setattr(I, "readable", lambda c, auth, who, refs: {r for r in refs if r.startswith("thread:")})
    read_settled(api)
    assert decide.covered == []


def test_a_mail_folds_under_the_agents_thread_alone_in_its_call_and_reads_only_metadata(api, decide, monkeypatch):
    """The AWS past-due notice is both a mail and a Finance thread: the mail folds, asked in a call of its own."""
    from backend import gmail_live, gmail_watch, google_tokens
    from backend.modules.channels.mail import inbox_mail as M, mailbox_access

    M.clear()
    tid = thread_for_ben(api, "Money: AWS invoice past due", "@ben AWS says the December invoice is past due")
    thread_for_ben(api, "Cleaner payout run", "@ben payouts ready")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-ben', 'ben@acme.example', 'ben', 'personal', 'active', ?, ?, ?)",
            (BEN, H.now(), H.now()),
        )
    rows = [
        {
            "id": "m-aws",
            "thread_id": "t-aws",
            "from": "AWS Billing <billing@aws.example>",
            "subject": "Your AWS invoice is past due",
            "list_id": "",
            "internal_date": RECENT_MS,
            "label_ids": ["INBOX", "UNREAD"],
        }
    ]
    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: "token")
    monkeypatch.setattr(gmail_live, "inbox_unread", lambda c, addr, limit, **k: rows)
    monkeypatch.setattr(gmail_live, "labels", lambda c, addr, **k: [])
    monkeypatch.setattr(mailbox_access, "may", lambda *a: {"organize": True})
    monkeypatch.setattr(google_tokens, "covered", lambda *a: True)
    decide.same = {"Your AWS invoice is past due": ("Money: AWS invoice past due", 0.93)}
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    main, hidden = sections(api)
    assert f"thread:{tid}" in main
    assert hidden["mail:box-ben:t-aws"]["folded_into"] == f"thread:{tid}"
    assert hidden["mail:box-ben:t-aws"]["hidden_by"] == "Same as Money: AWS invoice past due"
    assert [name for name, _ in decide.covered] == ["Your AWS invoice is past due"]
    assert decide.batches == [1], "a mail is asked alone"
    M.clear()


def test_the_count_drops_a_fold_the_list_no_longer_asks_about(api, decide):
    """The winner is renamed so the candidate shares no word with it: the list shows it in main, and so does the count."""
    task = ask_ben(api, "Pay Estes arbitration fee")
    tid = thread_for_ben(api, "Legal: Estes AAA case filing")
    decide.same = {"Legal: Estes AAA case filing": ("Pay Estes arbitration fee", 0.92)}
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET title='Quarterly budget review' WHERE id=?", (task["task_id"],))
    main, _hidden = sections(api)
    assert f"thread:{tid}" in main
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 0


def test_a_fold_holds_while_its_new_options_are_asked(api, decide):
    ask_ben(api, "Pay Estes arbitration fee")
    tid = thread_for_ben(api, "Legal: Estes AAA case filing")
    decide.same = {"Legal: Estes AAA case filing": ("Pay Estes arbitration fee", 0.92)}
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    decide.gate = threading.Event()
    ask_ben(api, "Estes filing deadline")  # a new task sharing a word: the thread's options change
    assert f"thread:{tid}" in sections(api)[1], "its last answer holds while the new options are asked"
    assert get(api, "inbox/count", token="ben-test")["hidden"] == 1
    decide.gate.set()


def test_a_queued_fold_ask_is_not_sent_once_the_rules_are_cleared(api, decide, monkeypatch):
    from backend import inbox as I

    ask_ben(api, "Pay Estes arbitration fee")
    thread_for_ben(api, "Legal: Estes AAA case filing")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    real = I.fold_check

    def clear_first(store, auth, who, person):
        check = real(store, auth, who, person)

        def run(asks):
            put(api, "inbox/rules", {"rules": ""}, token="ben-test")
            return check(asks)

        return run

    monkeypatch.setattr(I, "fold_check", clear_first)
    inbox(api)
    assert C.idle(10)
    assert decide.covered == []


def test_a_thread_a_person_mentioned_the_reader_in_never_folds_but_an_agents_does(api, decide):
    """Ben must see a person's @ of him: the same matter raised by Cara stays in main; raised by an agent, it folds."""
    task = ask_ben(api, "Gmail routing for Steven")
    person = thread_for_ben(api, "Gmail routing for Steven", "@ben can you route this?", actor="human:cara")
    agent = thread_for_ben(api, "Gmail routing for Steven")
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    main, hidden = sections(api)
    assert f"thread:{person}" in main, "a person's @ is never folded away"
    assert hidden[f"thread:{agent}"]["folded_into"] == task["item_ref"]
    assert all(name != "Gmail routing for Steven" for name, _ in decide.covered)


def test_a_quick_read_hides_by_the_answers_kept_for_each_item_as_it_is_now_and_asks_nothing(api, decide):
    """The quick first read applies only answers kept for an item's current input (the full read's own key): one kept
    for the item before it changed is not applied, and nothing is asked."""
    kept = ask_ben(api, "Renew the newsletter")
    other = ask_ben(api, "Sign the lease")
    decide.hides = {"Renew the newsletter": 0.99}
    put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
    read_settled(api)
    asked = decide.ranked
    quick = inbox(api, quick="true")
    assert quick["quick"] is True and quick["ranked_by"] == "rules"
    assert [i["item_ref"] for i in quick["items"]] == [other["item_ref"]], "the kept Hide applies"
    assert [i["item_ref"] for i in inbox(api, quick="true", section="hidden")["items"]] == [kept["item_ref"]]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("Sign the venue contract", kept["task_id"]))
    quick = inbox(api, quick="true")
    assert kept["item_ref"] in [i["item_ref"] for i in quick["items"]], (
        "an answer kept before it changed is not applied"
    )
    assert decide.ranked == asked and C.idle(10) and decide.ranked == asked, "a quick read asks nothing"
