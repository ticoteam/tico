"""Executor tests for Option C engine primitives (backend/automation_engine.py): `gather` barrier, thread collapse,
empty gather, budget overflow watermark invariant, checkpoint/resume across waits, `bot_turn` assistant pass-through,
and `GROUP = 8` batched Decide."""

import json

from backend import automation_engine as E
from backend import automation_flow as F
from backend import automations as AU
from backend.tests.automation_fakes import Services


def mail_item(idx, *, thread=None, sender=None, subject=None, snippet="Short snippet", labels=None, category="primary"):
    return {
        "source": "mail",
        "mailbox": "ana@acme.example",
        "id": f"m{idx:02d}",
        "thread": thread or f"th_{idx:02d}",
        "from": sender or f"sender{idx}@example.com",
        "subject": subject or f"Subject {idx}",
        "snippet": snippet,
        "date": f"2026-11-30T08:{idx:02d}:00Z",
        "labels": labels if labels is not None else ["INBOX"],
        "category": category,
        "at": f"2026-11-30T08:{idx:02d}:00.000000Z",
    }


def sweep_flow(*steps):
    return {
        "name": "Inbox sweep",
        "owner": "person:ana",
        "trigger": {"type": "schedule", "cron": "0 8 * * *", "tz": "UTC"},
        "steps": list(steps),
    }


def test_gather_barrier_filters_collapses_threads_runs_one_bot_turn_and_notifies():
    """10 find items -> 4 filtered/archived -> 6 survive (2 share a thread -> 5 collapsed) -> 1 bot_turn receives
    {items, count} -> trailing notify_person posts {{turn.text}}."""
    items = [
        # 4 newsletters that will be archived and stopped by filter
        mail_item(1, sender="news1@promo.example", category="promotions"),
        mail_item(2, sender="news2@promo.example", category="promotions"),
        mail_item(3, sender="news3@promo.example", category="promotions"),
        mail_item(4, sender="news4@promo.example", category="promotions"),
        # 6 survivors, where items 5 and 6 share thread "th_shared" (item 6 is newer)
        mail_item(5, thread="th_shared", subject="Deal update", snippet="First message"),
        mail_item(6, thread="th_shared", subject="Re: Deal update", snippet="Latest reply"),
        mail_item(7, subject="Board deck"),
        mail_item(8, subject="Hiring sync"),
        mail_item(9, subject="Q4 budget"),
        mail_item(10, subject="Customer call"),
    ]
    services = Services(items=items)
    flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 50},
        {
            "id": "gate",
            "type": "filter",
            "rules": [
                {
                    "when": [{"field": "item.category", "op": "is", "value": "promotions"}],
                    "then": [{"do": "archive", "args": {}}],
                    "stop": True,
                }
            ],
        },
        {"id": "gather", "type": "gather", "out": "digest"},
        {
            "id": "turn",
            "type": "bot_turn",
            "bot": "assistant:ana",
            "prompt": "Digest ({{digest.count}}): {{digest.items}}",
        },
        {"id": "notify", "type": "action", "do": "notify_person", "args": {"text": "{{turn.text}}"}},
    )

    state = E.execute(flow, {}, services)
    # 4 archive actions ran, and 1 bot_turn started targeting assistant:ana and waiting for its answer
    assert [do for do, _ in services.acted] == ["archive"] * 4
    assert state["status"] == "waiting"
    assert len(services.turns) == 1
    assert services.turns[0]["who"] == "assistant:ana"
    assert services.turns[0]["wait"] is True

    # Verify gather record collapsed th_shared (keeping newest m06) and preserved metadata (thread, labels, category)
    gather_rec = next(r for r in state["steps"] if r["id"] == "gather")
    assert gather_rec["status"] == "ok"
    assert gather_rec["outputs"]["count"] == 5
    gathered_ids = [i["id"] for i in gather_rec["outputs"]["items"]]
    assert gathered_ids == ["m06", "m07", "m08", "m09", "m10"]
    assert gather_rec["outputs"]["items"][0]["thread"] == "th_shared"
    assert gather_rec["outputs"]["items"][0]["labels"] == ["INBOX"]
    assert gather_rec["outputs"]["items"][0]["category"] == "primary"

    # Answer the bot_turn and advance: notify_person receives {{turn.text}}
    assert E.answer(state, "msg_1", "Here is your 5-item digest.", cost=0.05)
    state = E.advance(flow, state, services)
    assert state["status"] == "ok"
    assert services.acted[-1] == ("notify_person", {"text": "Here is your 5-item digest."})


def test_gather_empty_when_all_items_filtered_skips_bot_turn_and_notify():
    """0 survivors after filter -> gather never releases a merged thread, skipping bot_turn and notify_person."""
    items = [mail_item(1, category="promotions"), mail_item(2, category="promotions")]
    services = Services(items=items)
    flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 50},
        {
            "id": "gate",
            "type": "filter",
            "rules": [
                {
                    "when": [{"field": "message.category", "op": "is", "value": "promotions"}],
                    "then": [{"do": "archive", "args": {}}],
                    "stop": True,
                }
            ],
        },
        {"id": "gather", "type": "gather", "out": "digest"},
        {"id": "turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": "Digest: {{digest.items}}"},
        {"id": "notify", "type": "action", "do": "notify_person", "args": {"text": "{{turn.text}}"}},
    )
    state = E.execute(flow, {}, services)
    assert state["status"] == "ok"
    assert [do for do, _ in services.acted] == ["archive", "archive"]
    assert services.turns == []
    assert not any(r["id"] in ("turn", "notify") for r in state["steps"])


def test_gather_overflow_does_not_advance_watermark_and_survives_checkpoint_resume(api):
    """Items that overflow the prompt budget stay unsettled so `_found_done` stops the watermark before them,
    while earlier taken items and archived items advance cleanly and overflow items are picked up next run."""
    # Construct 5 items where each item's snippet is 400 chars and a long prompt leaves room for only 2 items
    items = [mail_item(i, snippet="x" * 400) for i in range(1, 6)]
    # Make item 5 archived by filter (after overflow items 3 and 4!) to test watermark stops before m03 while saving m05 in done
    items[4]["category"] = "promotions"
    big_prompt = "P" * (F.MAX_PROMPT - E.FIT_MARGIN - 1600) + "\n{{digest.items}}"
    flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 50},
        {
            "id": "gate",
            "type": "filter",
            "rules": [
                {
                    "when": [{"field": "item.category", "op": "is", "value": "promotions"}],
                    "then": [{"do": "archive", "args": {}}],
                    "stop": True,
                }
            ],
        },
        {"id": "gather", "type": "gather", "out": "digest"},
        {"id": "turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": big_prompt},
        {"id": "notify", "type": "action", "do": "notify_person", "args": {"text": "{{turn.text}}"}},
    )
    services = Services(items=items)
    state = E.execute(flow, {}, services)
    assert state["status"] == "waiting"
    gather_rec = next(r for r in state["steps"] if r["id"] == "gather")
    taken_ids = [i["id"] for i in gather_rec["outputs"]["items"]]
    assert 1 <= len(taken_ids) < 4  # some fit, some overflowed
    assert gather_rec["outputs"]["overflow"] == 4 - len(taken_ids)

    # Simulate checkpoint/resume by round-tripping state through JSON before answering the turn
    resumed = json.loads(json.dumps(state))
    assert E.answer(resumed, "msg_1", "Summary of first batch")
    resumed = E.advance(flow, resumed, services)
    assert resumed["status"] == "ok"

    # Run _found_done on a real automation row and verify watermark stops before the first overflow item
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,builtin,flow,version,created_at,created_by_id,updated_at,found_since) "
            "VALUES('auto_ovf','Ovf','person:ana','schedule',1,0,?,1,'2026-11-30T00:00:00Z','human:ana','2026-11-30T00:00:00Z','')",
            (json.dumps(flow),),
        )
        AU._found_done(c, "auto_ovf", resumed, ended=True)
        raw = c.execute("SELECT found_since FROM automations WHERE id='auto_ovf'").fetchone()[0]
    mark = AU._mark(raw)
    last_taken = items[len(taken_ids) - 1]
    assert (mark["at"], mark["id"]) == (last_taken["at"], last_taken["id"])
    # Overflow items are NOT in done and NOT counted in tried
    overflow_ids = {f"m{i:02d}" for i in range(len(taken_ids) + 1, 5)}
    done_ids = {ident for _, ident in mark["done"]}
    assert not (overflow_ids & done_ids)
    assert not mark["tried"]
    # Archived item m05 past the overflow IS recorded in done so next sweep won't re-archive it
    assert "m05" in done_ids


def test_gather_waits_for_per_item_llm_turn_before_releasing():
    """Checkpoint/resume when a per-item step waits on a turn before gather: gather holds until all siblings finish."""
    items = [mail_item(1), mail_item(2)]
    services = Services(items=items)
    flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 10},
        {"id": "prep", "type": "llm", "as": "assistant:ana", "prompt": "Prep {{item.subject}}", "out": "p"},
        {"id": "gather", "type": "gather", "out": "digest"},
        {"id": "turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": "All: {{digest.items}}"},
    )
    state = E.execute(flow, {}, services)
    assert state["status"] == "waiting"
    assert len(services.turns) == 2
    assert not any(r["id"] == "gather" for r in state["steps"])

    # Answer only the first item: it parks at gather, but gather MUST NOT release while item 2 is still waiting
    state = json.loads(json.dumps(state))
    assert E.answer(state, "msg_1", "Prep 1")
    state = E.advance(flow, state, services)
    assert state["status"] == "waiting"
    assert not any(r["id"] == "gather" for r in state["steps"])

    # Answer the second item: now gather releases and starts the single bot_turn
    state = json.loads(json.dumps(state))
    assert E.answer(state, "msg_2", "Prep 2")
    state = E.advance(flow, state, services)
    assert state["status"] == "ok"
    gather_rec = next(r for r in state["steps"] if r["id"] == "gather")
    assert gather_rec["outputs"]["count"] == 2
    assert len(services.turns) == 3
    assert services.turns[2]["who"] == "assistant:ana"


def test_gather_oversized_oldest_item_retries_and_drops_without_blocking_watermark(api):
    """When even the oldest item exceeds the prompt budget, `_try_gather` gives it the normal FAILED try/drop path so
    `_found_done` drops it after ITEM_TRIES and advances past it, while later items stay untouched."""
    items = [mail_item(1, snippet="A" * 400), mail_item(2, snippet="B" * 50)]
    # Prompt already leaves almost no room under MAX_PROMPT - FIT_MARGIN, so even 1 item overflows
    huge_prompt = "X" * (F.MAX_PROMPT - E.FIT_MARGIN - 5) + "{{digest.items}}"
    flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 10},
        {"id": "gather", "type": "gather", "out": "digest"},
        {"id": "turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": huge_prompt},
    )
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,builtin,flow,version,created_at,created_by_id,updated_at,found_since) "
            "VALUES('auto_big','Big','person:ana','schedule',1,0,?,1,'2026-11-30T00:00:00Z','human:ana','2026-11-30T00:00:00Z','')",
            (json.dumps(flow),),
        )

    # First run: oldest item (m01) fails and increments tried; m02 stays untouched (no try)
    state1 = E.execute(flow, {}, Services(items=items))
    assert state1["status"] == "failed"
    with store.transaction() as c:
        AU._found_done(c, "auto_big", state1, ended=True)
        mark1 = AU._mark(c.execute("SELECT found_since FROM automations WHERE id='auto_big'").fetchone()[0])
    assert mark1["at"] == "" and mark1["tried"] == {"m01": 1}

    # Second run (ITEM_TRIES == 2): m01 is dropped and watermark advances past m01, stopping before m02
    state2 = E.execute(flow, {}, Services(items=items))
    assert state2["status"] == "failed"
    with store.transaction() as c:
        AU._found_done(c, "auto_big", state2, ended=True)
        mark2 = AU._mark(c.execute("SELECT found_since FROM automations WHERE id='auto_big'").fetchone()[0])
    assert (mark2["at"], mark2["id"]) == (items[0]["at"], items[0]["id"])
    assert mark2["tried"] == {}
    assert "m02" not in {ident for _, ident in mark2["done"]}


def test_find_default_limit_is_max_find_when_followed_by_gather():
    """Without an explicit `limit`, a find followed by gather defaults to F.MAX_FIND (50), while a plain find keeps 20."""
    seen_limits = []

    class RecordingServices(Services):
        def find(self, source, query, limit, idle_hours=None):
            seen_limits.append(limit)
            return []

    gather_flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox"},
        {"id": "gather", "type": "gather"},
    )
    plain_flow = sweep_flow(
        {"id": "find", "type": "find", "source": "mail", "query": "in:inbox"},
        {"id": "n", "type": "action", "do": "note", "args": {"text": "hi"}},
    )
    E.execute(gather_flow, {}, RecordingServices())
    E.execute(plain_flow, {}, RecordingServices())
    assert seen_limits == [F.MAX_FIND, 20]
