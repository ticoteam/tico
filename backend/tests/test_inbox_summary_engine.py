"""Summarize all (`rewrite.summarize_all`) in the Inbox rewrite engine, over HTTP writers.

Guards:
- the flag is kept only when true, and settings without it keep the digest their kept rows were stored under;
- every readable free-text item is summarized (clear asks, updates, requests to someone else) from the summary prompt,
  while unclear-only keeps its own prompt, eligibility and source shape, and no result crosses between the modes;
- items past the per-read cap are reached on later reads, each asked about once, never more than the cap in flight;
- structured approvals, secrets, stale versions and unreadable text stay out;
- a summary names the human who raised the item only by a short display name, never an email, secret or id.
The same modes on personal plan runners are in test_inbox_rewrite_jobs.py.
Fictional people only: ana, ben, cara. Synthetic keys only.
"""

import json
import threading

import pytest

from clients import judge as J

from backend import hubdb as H
from backend import inbox, inbox_threads, task_asks
from backend import inbox_rewrite as RW
from backend import inbox_rewrite_jobs as JOBS
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - autouse pytest fixture

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-api03-synthetic-test-key-000000000000"
UNCLEAR = {"enabled": True, "model": "tico-low-1.0", "pool": "default"}
ALL = {**UNCLEAR, "summarize_all": True}
HANDOFF = "@shipping-owner run status and ship if approved. Next time ping @coordinator instead of @ben."


@pytest.fixture(autouse=True)
def clean(api, monkeypatch):
    RW.CACHE.clear()
    JOBS.clear()
    settings = api.app.state.store.settings
    monkeypatch.setattr(settings, "gateway_key", "tgw_synthetic_test_key_000000000000")
    monkeypatch.setattr(settings, "gateway_url", "https://gateway.acme.example/v1/gateway/decisions")
    yield
    assert RW.idle(10)
    JOBS.clear()
    RW.CACHE.clear()


def _save(api, cfg):
    """Ben's saved rewrite setting, as the rules route stores it."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO preferences(actor, key, value, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(actor, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (BEN, inbox.RULES_PREF, json.dumps({"text": "", "rewrite": cfg}), H.now()),
        )


def _thread(api, title, *texts, focus=0):
    """A thread Ben may read holding `texts` from Ana, as the Inbox's candidate raised by `texts[focus]`."""
    tid = members_thread(api, members=(ANA, BEN), title=title)
    posted = [say(api, tid, text, actor=ANA) for text in texts]
    with api.app.state.store.read() as c:
        version = inbox_threads.readable_version(c, api.app.state.auth, _ben(api, c), tid)
    return RW.Candidate(
        item_ref=f"thread:{tid}",
        lane="threads",
        item_version=str(version),
        title=title,
        focus_message_id=posted[focus]["id"],
    )


def _ben(api, c):
    return api.app.state.auth.identity_for_actor(c, BEN)


def _attach(api, cfg, cands, *, clarity=None, ask=True):
    state = api.app.state
    with state.store.read() as c:
        return RW.attach_and_schedule(
            state.store, c, state.auth, _ben(api, c), BEN, cfg, cands, clarity or {}, ask=ask, vault=state.vault
        )


def _source(api, cand, cfg):
    with api.app.state.store.read() as c:
        found = RW.read_source(c, api.app.state.auth, _ben(api, c), RW._for_mode(cand, cfg))
    return found[0] if found else None


def test_summary_names_only_a_visible_requester_without_exposing_email_or_secrets(api, monkeypatch):
    from backend import teammate_access

    cand = _thread(api, "Budget", "Can you approve my budget by Friday?")

    def rename(name):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE humans SET name=? WHERE id='ana'", (name,))

    rename("Ana Lima")
    assert _source(api, cand, ALL)["messages"][0]["name"] == "Ana Lima"
    assert "name" not in _source(api, cand, UNCLEAR)["messages"][0]
    for private in ("ana@acme.example", "human:ana", SYNTHETIC_ANTHROPIC_KEY, ""):
        rename(private)
        assert "name" not in _source(api, cand, ALL)["messages"][0]

    rename("Ana Lima")
    for visible_as in ("", "human:someone"):
        monkeypatch.setattr(teammate_access.Known, "name", lambda _self, _actor, _root, value=visible_as: value)
        assert "name" not in _source(api, cand, ALL)["messages"][0]


def _writer(monkeypatch, answer):
    """Every HTTP call as (system prompt, title), answered by `answer(title)`."""
    calls = []

    def writer_for_choice(store, c, auth, who, pool, model, **kw):
        def write(system, user):
            title = json.loads(user)["title"]
            calls.append((system, title))
            return J.Written(answer(title), {"input_tokens": 50, "output_tokens": 10})

        setattr(write, "model", model)
        return write

    monkeypatch.setattr(RW, "writer_for_choice", writer_for_choice)
    return calls


def test_summarize_all_is_kept_only_when_true_and_legacy_digest_is_stable():
    assert RW.default_config() == {"enabled": False, "model": "tico-low-1.0", "pool": "default"}
    for absent in ({}, {"summarize_all": False}, {"summarize_all": None}, {"summarize_all": "true"}):
        assert RW.normalize_config({**UNCLEAR, **absent}) == UNCLEAR
    assert RW.normalize_config(ALL) == ALL
    assert RW.normalize_config({**ALL, "enabled": False}) == {**ALL, "enabled": False}

    # Rows kept before the mode existed were stored under exactly this digest.
    assert RW.config_digest(UNCLEAR) == RW._digest(UNCLEAR)
    assert RW.config_digest(ALL) != RW.config_digest(UNCLEAR)
    assert RW.system_prompt(UNCLEAR) == RW.SYSTEM_PROMPT
    assert RW.system_prompt(ALL) == RW.SUMMARY_PROMPT != RW.SYSTEM_PROMPT


def test_all_mode_summarizes_clear_update_and_other_addressed_items_without_crossing_modes(api, monkeypatch):
    clear = _thread(api, "Renewal", "@ben approve the $100 renewal?")
    update = _thread(api, "Deploy", "@ben FYI the deploy finished and all checks passed.")
    handoff = _thread(api, "Freight", HANDOFF)
    cands = [clear, update, handoff]
    calls = _writer(monkeypatch, lambda title: {"ask": f"{title} is settled."})

    _save(api, ALL)
    assert _attach(api, ALL, cands) == {}
    assert RW.idle(10)
    assert sorted(calls) == sorted((RW.SUMMARY_PROMPT, cand.title) for cand in cands)
    summaries = {cand.item_ref: {"ask": f"{cand.title} is settled."} for cand in cands}
    assert _attach(api, ALL, cands, ask=False) == summaries

    # Unclear-only shows none of those summaries, asks only about unclear items, and still skips someone else's ask.
    calls.clear()
    _save(api, UNCLEAR)
    clarity = {clear.item_ref: "buried", update.item_ref: "clear", handoff.item_ref: "buried"}
    assert _attach(api, UNCLEAR, cands, clarity=clarity) == {}
    assert RW.idle(10)
    assert calls == [(RW.SYSTEM_PROMPT, "Renewal")]
    assert set(_attach(api, UNCLEAR, cands, clarity=clarity, ask=False)) == {clear.item_ref}

    # Back in all mode the unclear-only answer is not shown as a summary, and a stale config attaches nothing.
    assert _attach(api, ALL, cands, ask=False) == {}
    _save(api, ALL)
    assert set(_attach(api, ALL, cands, ask=False)) == {update.item_ref, handoff.item_ref}


def test_all_mode_reaches_items_past_the_cap_and_asks_about_each_once(api, monkeypatch):
    cands = [_thread(api, f"Update {i:02d}", f"@ben FYI step {i} finished.") for i in range(45)]
    _save(api, ALL)
    gate = threading.Event()

    def answer(title):
        assert gate.wait(10)
        return {"abstain": True} if title == "Update 00" else {"ask": f"{title} finished."}

    calls = _writer(monkeypatch, answer)
    try:
        # Reads while the first jobs are still in flight never pass the per-person cap or ask twice.
        assert _attach(api, ALL, cands) == {}
        assert _attach(api, ALL, cands) == {}
        assert RW._pending_for(BEN) == RW.MAX_ITEMS_PER_READ
    finally:
        gate.set()
    assert RW.idle(10)
    assert len(calls) == RW.MAX_ITEMS_PER_READ

    # Kept and refused items at the top spend nothing, so each read moves on until the page is covered.
    assert len(_attach(api, ALL, cands)) == RW.MAX_ITEMS_PER_READ - 1
    assert RW.idle(10)
    assert len(calls) == 2 * RW.MAX_ITEMS_PER_READ
    _attach(api, ALL, cands)
    assert RW.idle(10)
    assert sorted(title for _, title in calls) == [cand.title for cand in cands]
    assert set(_attach(api, ALL, cands)) == {cand.item_ref for cand in cands[1:]}
    assert RW.idle(10)
    assert len(calls) == len(cands)


def test_mode_change_in_flight_discards_the_summary(api, monkeypatch):
    cand = _thread(api, "Deploy", "@ben FYI the deploy finished.")
    _save(api, ALL)

    def answer(title):
        _save(api, UNCLEAR)
        return {"ask": "The deploy finished."}

    calls = _writer(monkeypatch, answer)
    _attach(api, ALL, [cand])
    assert RW.idle(10)
    assert len(calls) == 1
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites").fetchall() == []


def test_all_mode_reads_more_text_marks_what_is_missing_and_stays_bounded(api):
    # A fact mid-message is cut from the unclear-only excerpt and kept whole for a summary.
    middle = _thread(api, "Cap", f"@ben {'background ' * 40}the cap is $40k. {'trailing ' * 60}")
    assert "$40k" not in json.dumps(_source(api, middle, UNCLEAR))
    whole = _source(api, middle, ALL)
    assert "$40k" in whole["messages"][0]["text"]
    assert "truncated" not in whole["messages"][0] and "omitted" not in whole

    # More direct follow-ups than fit: unclear-only abstains; a summary keeps the focus and the newest.
    many = _thread(api, "Steps", HANDOFF, *(f"@ben confirm step {i}?" for i in range(9)))
    assert _source(api, many, UNCLEAR) is None
    bounded = _source(api, many, ALL)
    assert bounded["omitted"] is True
    assert len(bounded["messages"]) == RW.SUMMARY_MAX_MESSAGES
    assert bounded["messages"][0]["focus"] is True
    assert "step 8" in bounded["messages"][-1]["text"]

    long = _thread(api, "Long", *(f"@ben {'word ' * 1000}" for _ in range(6)))
    source = _source(api, long, ALL)
    assert all(m["truncated"] for m in source["messages"]) and source["omitted"] is True
    assert sum(len(m["text"]) for m in source["messages"]) <= RW.SUMMARY_MAX_SOURCE_CHARS


def test_all_mode_keeps_structured_secret_and_stale_items_out(api):
    state = api.app.state
    with state.store.transaction() as c:
        bound = H.task_create(c, ANA, "Send client email", "Email body", ANA, lint=False)
        task_asks.ask_ok(
            c,
            ANA,
            BEN,
            "Send this email?",
            shows=["email:send-1"],
            subject="email_send:send-1",
            content={"subject": "Renewal"},
            task_id=bound["id"],
        )
        free = H.task_create(c, ANA, "Pricing memo", "Tier discounts.", ANA, lint=False)
        version = H.task(c, free["id"])["version"]
        H.task_ask(c, ANA, free["id"], BEN, "Keep the legacy discount?", kind="ok", seen_version=version)
    with state.store.read() as c:
        cards = {it["title"]: it for it in inbox.tasks_lane(c, state.auth, _ben(api, c))}
        structured = cards["Send client email"]
        assert inbox._candidate_of(c, structured) is None
        forged = RW.Candidate(
            item_ref=structured["item_ref"],
            lane="tasks",
            item_version=inbox.task_version(c, structured),
            title=structured["title"],
            task_id=bound["id"],
            requirement_id=str(structured["requirement_id"]),
        )
        memo = inbox._candidate_of(c, cards["Pricing memo"])
    assert _source(api, forged, ALL) is None
    assert _source(api, memo, ALL)["ask"] == "Keep the legacy discount?"

    # The wider excerpt is scanned as a whole: a secret the unclear-only window never reached still blocks the item.
    leaked = _thread(api, "Token", f"key {SYNTHETIC_ANTHROPIC_KEY}", *(f"@ben note {i}" for i in range(5)), focus=5)
    assert _source(api, leaked, UNCLEAR) is not None
    assert _source(api, leaked, ALL) is None

    stale = _thread(api, "Moved on", "@ben FYI the deploy finished.")
    say(api, stale.item_ref.partition(":")[2], "@ben it was rolled back.", actor=ANA)
    assert _source(api, stale, ALL) is None
