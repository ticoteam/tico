"""The daily Inbox tidy (backend/inbox_daily_tidy.py): once a company day each person's Assistant asks Decide about the
main list's leftovers and marks Done (a thread) or snoozes (an agent's ask) what is past, resolved or a duplicate, at
the set's `clear` confidence only. It never looks at a person's @ or anything pinned, writes as the Assistant, keeps
its run in the person's own preferences (events carry counts only), lists what it cleared with a reason, and each mark
is undone by clearing it. On by default; the person turns it off. Fictional people only: ana (the reader), ben;
finance (a bot)."""

import json

import pytest

from clients import judge as J

from backend import decide_groups as DG
from backend import hubdb as H
from backend import inbox_cache as C
from backend import inbox_daily_tidy as T
from backend import judge
from backend.tests.helpers.api import get, post, put, setup_attempt
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

ANA = "human:ana"


class FakeDecide:
    """Answers each `verdict` from `says` (title -> (choice, how sure)); `keep` for anything else. `asked` has every
    title asked about, `calls` each call's item count."""

    model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

    def __init__(self):
        self.says, self.asked, self.calls, self.others = {}, [], [], {}

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
        self.calls.append(len(items))
        answers = {}
        for one, mine in items:
            title = one["item"].get("title") or one["item"].get("subject")
            self.asked.append(title)
            self.others[title] = list(one.get("others") or [])
            pick, sure = self.says.get(title, ("keep", 0.9))
            answers[mine["verdict"]] = {"choice": pick, "confidence": sure}
        return {
            "model": self.model,
            "provider": self.provider,
            "usage": {"input_tokens": 200},
            "ms": 5,
            "answers": answers,
        }


@pytest.fixture
def decide(api, monkeypatch):
    """The fake Decide, with everyone's tidy but Ana's turned off, so what it is asked about is hers alone."""
    C.CACHE.clear()
    with api.app.state.store.transaction() as c:
        for (pid,) in c.execute("SELECT id FROM humans").fetchall():
            if "human:" + pid != ANA:
                T.set_on(c, "human:" + pid, False)
    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    return fake


def bot_at(api, title):
    root = members_thread(api, title=title)
    say(api, root, f"@ana {title}.", actor="bot:finance")
    return root


def run(api):
    """One pass for everyone due; how many items Ana's run cleared (0 when she had no run in it)."""
    store = api.app.state.store
    with store.read() as c:
        before = T.last_run(c, ANA)
    T.sweep(store, api.app.state.auth, most=50)
    with store.read() as c:
        after = T.last_run(c, ANA)
    if after == before:
        return 0
    had = {(it["item_ref"], it["version"]) for it in before.get("items") or []}
    return sum(1 for it in after.get("items") or [] if (it["item_ref"], it["version"]) not in had)


def next_day(api, *, kept_on=None):
    """Make Ana's last run yesterday's (and her kept answers `kept_on` that day), so the next pass runs her again."""
    with api.app.state.store.transaction() as c:
        found = T.last_run(c, ANA)
        if kept_on is not None:
            found["kept"] = {ref: [v, kept_on] for ref, (v, _day) in (found.get("kept") or {}).items()}
        T._put(c, ANA, T.RUN_PREF, {**found, "day": "2000-01-01"})


def mark(api, ref):
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT state, until, by FROM inbox_marks WHERE person_id=? AND item_ref=?", (ANA, ref)
        ).fetchone()
    return dict(row) if row else None


def main_threads(api):
    body = get(api, "inbox?lane=threads&section=main", token="ana-test")
    return {i["thread_id"] for i in body["items"]}


def test_on_by_default_and_each_person_turns_it_off_for_themselves(api):
    assert get(api, "me/assistant", token="ana-test")["inbox_tidy"] is True
    assert put(api, "me/assistant", {"inbox_tidy": False}, token="ana-test") == {
        "ask_first": False,
        "inbox_tidy": False,
    }
    assert get(api, "me/assistant", token="ben-test")["inbox_tidy"] is True
    with api.app.state.store.read() as c:
        people = T.due(c, "2026-12-19")
    assert ANA not in people and "human:ben" in people
    put(api, "me/assistant", {}, token="ana-test", expected=422)
    assert put(api, "me/assistant", {"inbox_tidy": True}, token="ana-test")["inbox_tidy"] is True


def test_the_daily_tidy_clears_only_what_decide_is_sure_of_as_the_assistant_and_lists_it_with_undo(api, decide):
    setup_attempt(api, "finance")
    past = bot_at(api, "The deploy finished")
    unsure = bot_at(api, "Maybe old")
    keep = bot_at(api, "Budget numbers")
    pinned = bot_at(api, "Pinned one")
    person = members_thread(api, title="From Ben")
    say(api, person, "@ana a word on the lease?", actor="human:ben")
    put(api, "inbox/marks", {"item_ref": "thread:" + pinned, "pinned": True}, token="ana-test")
    decide.says = {
        "The deploy finished": ("past", 0.95),
        "Maybe old": ("past", 0.6),  # below `clear`: kept
        "Pinned one": ("past", 0.99),
        "From Ben": ("resolved", 0.99),
    }

    assert run(api) == 1
    assert "From Ben" not in decide.asked, "a person's @ is never asked about"
    assert "Pinned one" not in decide.asked, "nor anything pinned"
    assert {"The deploy finished", "Maybe old", "Budget numbers"} <= set(decide.asked)
    done = mark(api, "thread:" + past)
    assert done["state"] == "done" and done["by"] == "assistant:" + ANA
    assert mark(api, "thread:" + unsure) is None and mark(api, "thread:" + keep) is None
    listed = main_threads(api)
    assert past not in listed and {unsure, keep, pinned, person} <= listed

    tidied = get(api, "inbox/tidied", token="ana-test")
    assert [(i["item_ref"], i["title"], i["reason"], i["state"]) for i in tidied["items"]] == [
        ("thread:" + past, "The deploy finished", "Already past", "done")
    ]
    with api.app.state.store.read() as c:
        events = [
            dict(r)
            for r in c.execute("SELECT action, detail FROM events WHERE action IN ('inbox.tidied','judge.call')")
        ]
    assert any(e["action"] == "judge.call" for e in events), "each Decide call is audited"
    [summary] = [json.loads(e["detail"]) for e in events if e["action"] == "inbox.tidied"]
    assert summary == {"cleared": 1, "asked": 3}, "the event carries counts, never a title"

    asked = len(decide.asked)
    assert run(api) == 0 and len(decide.asked) == asked, "once a company day"

    put(api, "inbox/marks", {"item_ref": "thread:" + past, "clear_state": True}, token="ana-test")
    assert get(api, "inbox/tidied", token="ana-test")["items"] == []
    assert past in main_threads(api), "Undo brings it back"

    next_day(api)
    decide.asked.clear()
    run(api)
    assert "The deploy finished" not in decide.asked, "an item the person brought back is not cleared again"
    assert "Budget numbers" not in decide.asked, "a kept item is not asked again at the same version for days"
    assert mark(api, "thread:" + past)["state"] is None, "the undo's mark holds no state"

    next_day(api, kept_on="2000-01-01")  # long after: the kept answers are stale, the undo is not
    decide.asked.clear()
    run(api)
    assert "Budget numbers" in decide.asked, "a kept item is asked again after RECHECK_DAYS"
    assert "The deploy finished" not in decide.asked, "an undo holds until the item moves"
    say(api, past, "@ana the deploy failed after all.", actor="bot:finance")
    next_day(api)
    decide.asked.clear()
    run(api)
    assert "The deploy finished" in decide.asked, "once it moves it is asked again"


def test_the_list_keeps_what_earlier_runs_cleared_while_their_marks_hold(api, decide):
    setup_attempt(api, "finance")
    first = bot_at(api, "First notice")
    decide.says = {"First notice": ("past", 0.95)}
    assert run(api) == 1
    second = bot_at(api, "Second notice")
    decide.says = {"Second notice": ("resolved", 0.95)}
    next_day(api)
    assert run(api) == 1
    items = get(api, "inbox/tidied", token="ana-test")["items"]
    assert [i["item_ref"] for i in items] == ["thread:" + second, "thread:" + first], "newest first, both undoable"


def test_duplicate_is_only_of_an_item_that_stays(api, decide):
    setup_attempt(api, "finance")
    bot_at(api, "Rent is due")
    bot_at(api, "Rent is due today")
    run(api)
    assert "Rent is due today" in decide.others["Rent is due"], "the older is shown the newer"
    assert "Rent is due" not in decide.others["Rent is due today"], "never the older one it could clear too"


def test_a_dm_is_never_looked_at_even_when_an_agent_wrote_last():
    assert not T.eligible({"lane": "threads", "_bot": True, "audience": "personal", "direct": True})
    assert T.eligible({"lane": "threads", "_bot": True, "audience": "members", "mention": True, "direct": True})
    assert not T.eligible({"lane": "threads", "audience": "members", "mention": True, "direct": True})
    assert not T.eligible({"lane": "threads", "audience": "members", "direct": True})


def test_a_new_message_brings_a_tidied_thread_back_and_off_means_never_asked(api, decide):
    setup_attempt(api, "finance")
    root = bot_at(api, "Old notice")
    decide.says = {"Old notice": ("resolved", 0.97)}
    assert run(api) == 1
    assert root not in main_threads(api)
    say(api, root, "@ana it broke again.", actor="bot:finance")
    assert root in main_threads(api), "a new message is a new version: the Done lapses"
    assert get(api, "inbox/tidied", token="ana-test")["items"] == []

    put(api, "me/assistant", {"inbox_tidy": False}, token="ana-test")
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM preferences WHERE actor=? AND key=?", (ANA, T.RUN_PREF))
    decide.asked.clear()
    run(api)
    assert decide.asked == [] and root in main_threads(api)


def test_an_agents_ask_is_snoozed_and_a_persons_ask_is_never_asked_about(api, decide):
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        mine = H.task_create(c, "human:ben", "Vendor contract", "Details.", "bot:finance", lint=False)
        theirs = H.task_create(c, "human:ben", "Launch note", "Details.", "human:ben", lint=False)
        H.task_ask(
            c, "bot:finance", mine["id"], ANA, "OK the vendor contract?", seen_version=H.task(c, mine["id"])["version"]
        )
        H.task_ask(
            c, "human:ben", theirs["id"], ANA, "OK the launch note?", seen_version=H.task(c, theirs["id"])["version"]
        )
    decide.says = {"Vendor contract": ("past", 0.95), "Launch note": ("past", 0.99)}
    assert run(api) == 1
    assert "Launch note" not in decide.asked
    [item] = get(api, "inbox/tidied", token="ana-test")["items"]
    assert item["title"] == "Vendor contract" and item["state"] == "snoozed" and item["until"]
    assert mark(api, item["item_ref"])["by"] == "assistant:" + ANA
    put(api, "inbox/marks", {"item_ref": item["item_ref"], "clear_state": True}, token="ana-test")
    assert mark(api, item["item_ref"])["state"] is None


def test_tidied_mentions_mode_pipeline_thread_keeps_undo_entry_after_non_mention_reply(api, decide):
    """A mentions-mode pipeline task thread cleared by daily tidy is marked Done at its mention version; a later
    non-mention message keeps that Done mark effective, so `GET /api/v2/inbox/tidied` must keep its Undo entry until
    a new @mention brings the thread back."""
    setup_attempt(api, "finance")
    post(api, "pipelines/releases", {"name": "Releases", "prefix": "R", "stages": [{"id": "check", "name": "Check"}]})
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", "Hotfix 1.4", "Details.", "bot:finance", pipeline="releases", lint=False)
    root = made["conversation_id"]
    say(api, root, "@ana approve hotfix 1.4?", actor="bot:finance")
    decide.says = {"Hotfix 1.4": ("resolved", 0.96)}
    assert run(api) == 1
    assert root not in main_threads(api)

    say(api, root, "Post-deploy check passed.", actor="bot:finance")
    assert root not in main_threads(api), "non-mention message does not move mention_versions"
    tidied = get(api, "inbox/tidied", token="ana-test")["items"]
    assert [i["item_ref"] for i in tidied] == ["thread:" + root], "Undo entry stays available while Done holds"

    say(api, root, "@ana rollback needed?", actor="bot:finance")
    assert root in main_threads(api), "a new @mention brings the thread back"
    assert get(api, "inbox/tidied", token="ana-test")["items"] == []
