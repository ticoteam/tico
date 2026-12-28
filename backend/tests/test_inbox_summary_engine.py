"""Inbox summary engine over HTTP writers.

Guards:
- every readable free-text item is summarized (clear asks, updates, requests to someone else) from the summary prompt;
- config digest preserves persisted `s3` summary cache keys;
- items past the per-read cap are reached on later reads, each asked about once, never more than the cap in flight;
- structured approvals, secrets, stale versions and unreadable text stay out;
- a summary names the human who raised the item only by a short display name, never an email, secret or id.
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
ON = {"enabled": True, "model": "tico-low-1.0", "pool": "default"}
OFF = {**ON, "enabled": False}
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


def _attach(api, cfg, cands, *, ask=True):
    state = api.app.state
    with state.store.read() as c:
        return RW.attach_and_schedule(
            state.store, c, state.auth, _ben(api, c), BEN, cfg, cands, ask=ask, vault=state.vault
        )


def _source(api, cand):
    with api.app.state.store.read() as c:
        found = RW.read_source(c, api.app.state.auth, _ben(api, c), cand)
    return found[0] if found else None


def test_summary_names_only_a_visible_requester_without_exposing_email_or_secrets(api, monkeypatch):
    from backend import teammate_access

    cand = _thread(api, "Budget", "Can you approve my budget by Friday?")

    def rename(name):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE humans SET name=? WHERE id='ana'", (name,))

    rename("Ana Lima")
    assert _source(api, cand)["messages"][0]["name"] == "Ana Lima"
    for private in ("ana@acme.example", "human:ana", SYNTHETIC_ANTHROPIC_KEY, ""):
        rename(private)
        assert "name" not in _source(api, cand)["messages"][0]

    rename("Ana Lima")
    for visible_as in ("", "human:someone"):
        monkeypatch.setattr(teammate_access.Known, "name", lambda _self, _actor, _root, value=visible_as: value)
        assert "name" not in _source(api, cand)["messages"][0]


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


def test_normalize_config_and_persisted_s3_digest_stability():
    assert RW.default_config() == OFF
    for extra in ({}, {"summarize_all": True}, {"summarize_all": False}, {"summarize_all": None}):
        assert RW.normalize_config({**ON, **extra}) == ON
    assert RW.config_digest(ON) == RW._digest({**ON, "summarize_all": RW.SUMMARY_PROMPT_VERSION})
    assert RW.system_prompt(ON) == RW.SUMMARY_PROMPT


def test_summaries_cover_clear_update_and_other_addressed_items(api, monkeypatch):
    clear = _thread(api, "Renewal", "@ben approve the $100 renewal?")
    update = _thread(api, "Deploy", "@ben FYI the deploy finished and all checks passed.")
    handoff = _thread(api, "Freight", HANDOFF)
    cands = [clear, update, handoff]
    calls = _writer(monkeypatch, lambda title: {"ask": f"{title} is settled."})

    _save(api, ON)
    assert _attach(api, ON, cands) == {}
    assert RW.idle(10)
    assert sorted(calls) == sorted((RW.SUMMARY_PROMPT, cand.title) for cand in cands)
    summaries = {cand.item_ref: {"ask": f"{cand.title} is settled."} for cand in cands}
    assert _attach(api, ON, cands, ask=False) == summaries


def test_summaries_reach_items_past_the_cap_and_ask_about_each_once(api, monkeypatch):
    cands = [_thread(api, f"Update {i:02d}", f"@ben FYI step {i} finished.") for i in range(45)]
    _save(api, ON)
    gate = threading.Event()

    def answer(title):
        assert gate.wait(10)
        return {"abstain": True} if title == "Update 00" else {"ask": f"{title} finished."}

    calls = _writer(monkeypatch, answer)
    try:
        # Reads while the first jobs are still in flight never pass the per-person cap or ask twice.
        assert _attach(api, ON, cands) == {}
        assert _attach(api, ON, cands) == {}
        assert RW._pending_for(BEN) == RW.MAX_ITEMS_PER_READ
    finally:
        gate.set()
    assert RW.idle(10)
    assert len(calls) == RW.MAX_ITEMS_PER_READ

    # Kept and refused items at the top spend nothing, so each read moves on until the page is covered.
    assert len(_attach(api, ON, cands)) == RW.MAX_ITEMS_PER_READ - 1
    assert RW.idle(10)
    assert len(calls) == 2 * RW.MAX_ITEMS_PER_READ
    _attach(api, ON, cands)
    assert RW.idle(10)
    assert sorted(title for _, title in calls) == [cand.title for cand in cands]
    assert set(_attach(api, ON, cands)) == {cand.item_ref for cand in cands[1:]}
    assert RW.idle(10)
    assert len(calls) == len(cands)


def test_disable_in_flight_discards_the_summary(api, monkeypatch):
    cand = _thread(api, "Deploy", "@ben FYI the deploy finished.")
    _save(api, ON)

    def answer(title):
        _save(api, OFF)
        return {"ask": "The deploy finished."}

    calls = _writer(monkeypatch, answer)
    _attach(api, ON, [cand])
    assert RW.idle(10)
    assert len(calls) == 1
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM inbox_rewrites").fetchall() == []


def test_summary_source_stays_bounded_and_marks_omitted_and_truncated(api):
    middle = _thread(api, "Cap", f"@ben {'background ' * 40}the cap is $40k. {'trailing ' * 60}")
    whole = _source(api, middle)
    assert "$40k" in whole["messages"][0]["text"]
    assert "truncated" not in whole["messages"][0] and "omitted" not in whole

    many = _thread(api, "Steps", HANDOFF, *(f"@ben confirm step {i}?" for i in range(9)))
    bounded = _source(api, many)
    assert bounded["omitted"] is True
    assert len(bounded["messages"]) == RW.MAX_MESSAGES
    assert bounded["messages"][0]["focus"] is True
    assert "step 8" in bounded["messages"][-1]["text"]

    long = _thread(api, "Long", *(f"@ben {'word ' * 1000}" for _ in range(6)))
    source = _source(api, long)
    assert all(m["truncated"] for m in source["messages"]) and source["omitted"] is True
    assert sum(len(m["text"]) for m in source["messages"]) <= RW.MAX_SOURCE_CHARS


def test_summaries_keep_structured_secret_and_stale_items_out(api):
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
    assert _source(api, forged) is None
    assert _source(api, memo)["ask"] == "Keep the legacy discount?"

    leaked = _thread(api, "Token", f"key {SYNTHETIC_ANTHROPIC_KEY}", *(f"@ben note {i}" for i in range(5)), focus=5)
    assert _source(api, leaked) is None

    stale = _thread(api, "Moved on", "@ben FYI the deploy finished.")
    say(api, stale.item_ref.partition(":")[2], "@ben it was rolled back.", actor=ANA)
    assert _source(api, stale) is None
