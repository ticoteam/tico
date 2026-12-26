"""Finance wired into Tico (phase 0, part B): setup on an existing install, the daily Gateway usage posting, run holds
from claim to run end, a budget cutoff as a usage limit, warn and cutoff events, and the Gateway cap worker."""

import io
import json
import urllib.error
from datetime import datetime, timezone
from decimal import Decimal

from backend import hubdb as H
from backend import usage_limits
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import gateway_sync
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.store import tico as finance_tico
from backend.tests.helpers.api import get, headers  # noqa: F401
from backend.tests.helpers.finance_fixtures import (
    AT,
    OWNER,
    account,
    act,
    books,
    budget,
    finance_template,
    spend,
    store,
)  # noqa: F401
from backend.tests.helpers.finance_oks import give
from backend.modules.finance.finance.store import ledger as SL
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.finance_fixtures import MERCURY, FakeMercury, connect, sync_once
from backend.tests.helpers.finance_payments import _checking
import pytest
from backend import gateway_connection as GC
from backend.auth import Identity
from backend.credentials import Vault
from backend.modules.finance.finance import gateway_sync as GS
from backend.modules.finance.finance import jobs
from backend import ci_runs
from backend.modules.finance.finance import ci as FC
from backend.modules.finance.finance.store import budgets as SB
from backend.store import Problem

NOON = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)


def _turn(c, bot, finished, cost, model="tico-medium", billing="api", tid=None):
    tid = tid or f"t{bot}{finished}{model}"
    if c.execute("SELECT 1 FROM attempts WHERE id=?", (tid,)).fetchone():
        # A claimed run already has its attempts row: its run record is written onto that row.
        c.execute(
            "UPDATE attempts SET settled_at=?, usage_model=?, est_cost_usd=?, billing=?, trigger='message' WHERE id=?",
            (finished, model, cost, billing, tid),
        )
        return tid
    c.execute(
        "INSERT INTO attempts(id, bot_id, created_at, settled_at, trigger, usage_model, est_cost_usd, billing) "
        "VALUES(?,?,?,?,'message',?,?,?)",
        (tid, bot, finished, finished, model, cost, billing),
    )
    return tid


def _meter(as_of, **prices):
    rows = [
        {
            "model": model,
            "category": "image" if model.endswith("image") else "text",
            "charged": True,
            "calls": 1,
            "price_usd": Decimal(price),
        }
        for model, price in prices.items()
    ]
    rows.append({"model": "tico-free", "category": "text", "charged": False, "calls": 9, "price_usd": Decimal("9")})
    return {"month": "2026-10", "rows": rows, "as_of": as_of}


def _usage_lines(c):
    """{(teammate or "", account code): cents} over every usage entry."""
    out = {}
    for code, amount, mate in c.execute(
        "SELECT a.code, l.amount, coalesce(t.value, '') FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id "
        "JOIN fin_accounts a ON a.id=l.account_id LEFT JOIN fin_line_tags t ON t.line_id=l.id AND t.kind='teammate' "
        "WHERE e.source='usage'"
    ):
        out[(mate, code)] = out.get((mate, code), 0) + amount
    return out


def test_usage_posting_matches_gateway_billed_runs_once(books):
    with books.transaction() as c:
        _turn(c, "coder", "2026-10-15T13:00:00.000000Z", 0.30)
        _turn(c, "coder", "2026-10-15T14:00:00.000000Z", 0.20)
        _turn(c, "seller", "2026-10-15T14:30:00.000000Z", 0.10, model="tico-fast")
        _turn(c, "seller", "2026-10-15T14:40:00.000000Z", 5.00, model="claude-sonnet-4-5")  # own key
        _turn(c, "seller", "2026-10-15T14:50:00.000000Z", 1.00, billing="subscription")  # a sign-in
        meter = _meter("2026-10-15T16:00:00Z", **{"tico-medium": "0.50", "tico-fast": "0.10", "tico-image": "0.07"})
        assert FA.usage_snapshot(c, meter, fetched_at="2026-10-15T16:01:00.000000Z")
        posted = FA.post_usage(c, "2026-10-15T16:05:00.000000Z")
        assert sorted((p["line"], p["amount"]) for p in posted) == [("ai", 60), ("video", 7)]
        assert _usage_lines(c) == {
            ("bot:coder", "5100"): 50,
            ("bot:seller", "5100"): 10,
            ("", "5200"): 7,
            ("", "1100"): -67,
        }
        assert FA.usage_snapshot(c, meter, fetched_at="2026-10-15T17:00:00.000000Z") is None
        assert FA.post_usage(c, "2026-10-15T17:05:00.000000Z") == []
        # The next day's meter carries a sub-cent remainder until it rounds up.
        FA.usage_snapshot(
            c,
            _meter("2026-10-16T16:00:00Z", **{"tico-medium": "0.504", "tico-fast": "0.10", "tico-image": "0.07"}),
            fetched_at=AT,
        )
        assert FA.post_usage(c, "2026-10-16T16:05:00.000000Z") == []
        FA.usage_snapshot(
            c,
            _meter("2026-10-17T16:00:00Z", **{"tico-medium": "0.516", "tico-fast": "0.10", "tico-image": "0.07"}),
            fetched_at=AT,
        )
        assert [(p["line"], p["amount"]) for p in FA.post_usage(c, "2026-10-17T16:05:00.000000Z")] == [("ai", 2)]
        assert sum(v for (_, code), v in _usage_lines(c).items() if code == "5100") == 62


def test_a_run_hold_settles_once_and_the_posting_takes_it_in(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
        _turn(c, "coder", "2026-10-14T10:00:00.000000Z", 0.40)  # recent history: hold 40 cents
        held = FA.run_hold(c, "coder", "job1", at=AT)
        assert held.hold_id and not held.refused
        assert FA.budget_state(c, ai, AT).held == 40
        run = _turn(c, "coder", "2026-10-15T13:00:00.000000Z", 0.25)
        assert FA.run_ended(c, "job1", run, "2026-10-15T13:00:01.000000Z") == "settled"
        assert FA.run_ended(c, "job1", run, "2026-10-15T13:00:02.000000Z") == "none"
        assert FA.budget_state(c, ai, AT).held == 25
        own = FA.run_hold(c, "coder", "job2", at=AT)
        assert own.hold_id
        mine = _turn(c, "coder", "2026-10-15T13:30:00.000000Z", 3.00, model="claude-sonnet-4-5")
        assert FA.run_ended(c, "job2", mine, "2026-10-15T13:30:01.000000Z") == "released"
        FA.usage_snapshot(c, _meter("2026-10-15T16:00:00Z", **{"tico-medium": "0.65"}), fetched_at=AT)
        FA.post_usage(c, "2026-10-15T16:05:00.000000Z")
        state = FA.budget_state(c, ai, "2026-10-15T16:05:00.000000Z")
        assert (state.actual, state.held) == (65, 0)


def test_a_decline_budget_at_its_cutoff_pauses_the_bots_it_covers(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        assert usage_limits.blocked(c, "coder", at=NOON) is None
        spend(c, "5100", 100, teammate="bot:coder")
        met = usage_limits.over(c, "seller", at=NOON)
        assert met["scope"] == "budget" and met["name"] == "AI services" and "spent" not in met
        assert usage_limits.blocked(c, "coder", at=NOON)
        assert FA.run_hold(c, "coder", "job3", at=AT).refused
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
        assert usage_limits.blocked(c, "coder", at=NOON) is None


def test_warn_and_cutoff_fire_once_per_period_and_tell_the_owner(books):
    def notices(c):
        return c.execute("SELECT count(*) FROM messages WHERE recipient_id=? AND kind='notice'", (OWNER,)).fetchone()[0]

    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        before = notices(c)
        spend(c, "5100", 85)
        assert FA.drain_events(c, AT) == 1
        spend(c, "5100", 5)
        assert FA.drain_events(c, AT) == 0
        spend(c, "5100", 20)
        spend(c, "5100", 20)
        assert FA.drain_events(c, AT) == 1
        assert notices(c) - before == 2
        names = [r[0] for r in c.execute("SELECT name FROM fin_events WHERE subject=? ORDER BY name", (ai,))]
        assert names == ["finance.budget.cutoff", "finance.budget.warn"]


class _Gateway:
    """A fake Gateway: answers from a list, records what was sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def __call__(self, request, timeout):
        self.sent.append((request.get_method(), request.full_url, request.data))
        status, body = self.answers.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "no", {}, io.BytesIO(json.dumps(body).encode()))
        response = io.BytesIO(json.dumps(body).encode())
        response.status = status
        return response


def test_the_cap_worker_withholds_in_rehearsal_and_waits_out_a_404(books, monkeypatch):
    monkeypatch.setattr(finance_tico, "gateway_connected", lambda c, settings: True)
    monkeypatch.setattr(
        finance_tico, "gateway_target", lambda c, vault, settings: ("gk_test", "http://127.0.0.1:9", "settings:1")
    )
    monkeypatch.setattr(finance_tico, "gateway_fingerprint", lambda c, settings: "settings:1")
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        spend(c, "5100", 100)
    settings = books.settings

    def step(gateway, now, rehearsal=False):
        return gateway_sync.cap_step(books, None, settings, rehearsal=rehearsal, opener=gateway, now=now)

    quiet = _Gateway()
    assert step(quiet, "2026-10-15T12:00:00.000000Z", rehearsal=True) == "withheld" and quiet.sent == []
    missing = _Gateway((404, {"error": "not_found"}))
    assert step(missing, "2026-10-15T14:00:00.000000Z") == "not_deployed"
    assert step(missing, "2026-10-15T14:10:00.000000Z") == "waiting" and len(missing.sent) == 1
    live = _Gateway(
        (200, {"spent_usd": 12.5, "cap_usd": 100}),
        (200, {"spent_usd": 12.5, "cap_usd": 100, "self_cap_usd": 12.5, "effective_cap_usd": 12.5}),
    )
    assert step(live, "2026-10-15T15:10:00.000000Z") == "pushed"
    assert json.loads(live.sent[1][2]) == {"self_cap_usd": 12.5} and live.sent[1][1].endswith("/key/cap")
    assert step(live, "2026-10-15T15:20:00.000000Z") == "steady"
    with books.transaction() as c:
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
    cleared = _Gateway((200, {"spent_usd": 12.5, "cap_usd": 100, "self_cap_usd": None}))
    assert step(cleared, "2026-10-15T15:30:00.000000Z") == "pushed"
    assert json.loads(cleared.sent[0][2]) == {"self_cap_usd": None}
    assert (
        gateway_sync.usage_step(books, None, settings, opener=_Gateway((404, {})), now="2026-10-15T15:40:00.000000Z")
        == "not_deployed"
    )


def test_routes_read_in_the_callers_view_and_a_retry_replays_only_the_status(api):
    store = api.app.state.store
    with store.transaction() as c:
        assert FA.ensure_setup(c, store.settings.owner_email)
    ai = next(b for b in get(api, "finance/budgets")["budgets"] if b["name"] == "AI services")
    assert get(api, "finance/budgets", token="ben-test")["budgets"] == []  # a manager of nothing sees none
    body = {"kind": "budget_update", "payload": {"budget_id": ai["id"], "amount": 5_000}}
    dry = api.post("/api/v2/finance/actions", json={**body, "dry_run": True}, headers=headers()).json()
    assert dry["dry_run"] and dry["status"] == "committed"
    key = headers()
    first = api.post("/api/v2/finance/actions", json=body, headers=key).json()
    assert first["status"] == "committed" and "result" in first
    again = api.post("/api/v2/finance/actions", json=body, headers=key).json()
    assert again["action_id"] == first["action_id"] and "result" not in again
    assert get(api, "finance/actions/" + first["action_id"])["status"] == "committed"
    get(api, "finance/actions/" + first["action_id"], token="ben-test", expected=404)
    amount = next(b for b in get(api, "finance/budgets")["budgets"] if b["id"] == ai["id"])["state"]["amount"]
    assert amount == 5_000
    assert "view_version" in get(api, "finance/pnl")


def _events(c, bid, name=None):
    sql = "SELECT name FROM fin_events WHERE subject=?" + (" AND name=?" if name else "")
    return [r[0] for r in c.execute(sql, (bid, name) if name else (bid,))]


def _job(c, jid, state):
    c.execute("INSERT INTO messages(id) VALUES(?)", ("m" + jid,))
    c.execute(
        "INSERT INTO jobs(id, message_id, bot_id, state, created_at) VALUES(?,?,?,?,?)",
        (jid, "m" + jid, "coder", state, AT),
    )


def test_bots_get_only_their_own_recorded_cost_and_image_runs_land_on_video(books):
    with books.transaction() as c:
        _turn(c, "coder", "2026-10-15T13:00:00.000000Z", 0.10)
        _turn(c, "seller", "2026-10-15T13:10:00.000000Z", 0.07, model="tico-image")
        FA.usage_snapshot(
            c, _meter("2026-10-15T16:00:00Z", **{"tico-medium": "1.00", "tico-image": "0.07"}), fetched_at=AT
        )
        FA.post_usage(c, "2026-10-15T16:05:00.000000Z")
        assert _usage_lines(c) == {
            ("bot:coder", "5100"): 10,
            ("", "5100"): 90,
            ("bot:seller", "5200"): 7,
            ("", "1100"): -107,
        }


def test_octobers_posting_never_takes_in_a_november_run(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
        held = FA.run_hold(c, "coder", "jobnov", at="2026-11-01T01:00:00.000000Z")
        run = _turn(c, "coder", "2026-11-01T01:30:00.000000Z", 0.30)
        FA.run_ended(c, "jobnov", run, "2026-11-01T01:30:01.000000Z")
        FA.usage_snapshot(
            c,
            {**_meter("2026-11-02T00:00:00Z", **{"tico-medium": "0.50"}), "month": "2026-10"},
            fetched_at="2026-11-02T00:00:00.000000Z",
        )
        assert FA.post_usage(c, "2026-11-02T00:05:00.000000Z")
        assert c.execute("SELECT entry_id FROM fin_holds WHERE id=?", (held.hold_id,)).fetchone()[0] is None


def test_a_repeated_late_report_after_a_restored_run_settles_one_hold(books):
    """A run that lapsed (its hold released), was brought back by its computer (held again) and finished (that hold
    settled) can report its end again: the released older hold stays released, so the run's cost counts once."""
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
        lapsed = FA.run_hold(c, "coder", "job1", at=AT).hold_id
        assert FA.expire_holds(c, "2026-10-16T01:00:00.000000Z") == 1
        restored = FA.run_hold(c, "coder", "job1", at="2026-10-16T01:30:00.000000Z").hold_id
        assert restored and restored != lapsed
        run = _turn(c, "coder", "2026-10-16T02:00:00.000000Z", 0.30)
        assert FA.run_ended(c, "job1", run, "2026-10-16T02:00:01.000000Z") == "settled"
        assert FA.run_ended(c, "job1", run, "2026-10-16T02:00:02.000000Z") == "none"
        assert [_hold(c, h)[0] for h in (lapsed, restored)] == ["released", "settled"]
        assert FA.budget_state(c, ai, "2026-10-16T02:00:02.000000Z").held == 30


def test_a_bots_own_allocation_is_its_to_spend(books):
    from backend.modules.finance.finance import jobs

    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        assert (
            act(
                c,
                OWNER,
                "allocation_set",
                {"budget_id": ai, "target_kind": "teammate", "target_id": "bot:coder", "amount": 100},
            ).status
            == "committed"
        )
        assert usage_limits.blocked(c, "coder", at=NOON) is None
        assert not FA.run_hold(c, "coder", "job-coder", at=AT).refused  # coder spends what was set aside for it
        # Nothing is spent, so no budget is at its cutoff and the reserve pauses no bot on its own (spec 4.4). A run claim
        # is work, not a request for budget: the reserve does not refuse the seller's run either, it is held against the
        # spend room that is left (only a budget at its cutoff refuses a run).
        assert usage_limits.blocked(c, "seller", at=NOON) is None
        assert not FA.run_hold(c, "seller", "job-seller", at=AT).refused
        assert jobs.cap_wanted(c, AT)[0] == "clear"


def _shown(body):
    """What a response shows without its action id: ids are random hex and can contain "1000" by chance."""
    return json.dumps({k: v for k, v in body.items() if k != "action_id"})


def test_a_retry_after_a_revoked_grant_shows_no_amount(api):
    store = api.app.state.store
    with store.transaction() as c:
        FA.ensure_setup(c, store.settings.owner_email)
        ai = budget(c, "AI services")
        FA.act(c, "human:ana", "budget_update", {"budget_id": ai, "amount": 1_000}, "raise")
        grant = FA.act(c, "human:ana", "view_grant", {"subject": "human:ben", "what": "expenses"}, "grant")
    body = {
        "kind": "allocation_set",
        "payload": {"budget_id": ai, "target_kind": "teammate", "target_id": "human:ben", "amount": 5_000},
    }
    key = headers("ben-test")
    first = api.post("/api/v2/finance/actions", json=body, headers=key).json()
    assert "1000" in first["reason"]
    with store.transaction() as c:
        FA.act(c, "human:ana", "view_revoke", {"grant_id": grant.result["grant_id"]}, "revoke")
    again = api.post("/api/v2/finance/actions", json=body, headers=key).json()
    assert again["action_id"] == first["action_id"] and "1000" not in _shown(again)
    seen = get(api, "finance/actions/" + first["action_id"], token="ben-test")
    assert seen["status"] == first["status"] and "1000" not in _shown(seen)
    with store.transaction() as c:  # the receipt lapses: Finance replays the action itself
        c.execute("DELETE FROM idempotency WHERE actor='human:ben'")
    lapsed = api.post("/api/v2/finance/actions", json=body, headers=key).json()
    assert lapsed["action_id"] == first["action_id"] and "1000" not in _shown(lapsed)
    get(api, "finance/actions/" + first["action_id"], token="cara-test", expected=404)
    with store.transaction() as c:  # cara is named to decide it: she reads what she decides
        c.execute("UPDATE fin_actions SET approval_to='human:cara' WHERE id=?", (first["action_id"],))
    assert "1000" in get(api, "finance/actions/" + first["action_id"], token="cara-test")["reason"]


def _attempt(c, jid, aid, state="running"):
    _job(c, jid, state)
    c.execute(
        "INSERT OR IGNORE INTO runners(id, label, owner_id, token_hash, created_at) VALUES('r1', 'r1', 'ana', 'h', ?)",
        (AT,),
    )
    c.execute(
        "INSERT INTO attempts(id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (aid, jid, "coder", "r1", 1, "h" + aid, "running", AT, AT),
    )


def _hold(c, hid):
    return tuple(c.execute("SELECT status, entry_id FROM fin_holds WHERE id=?", (hid,)).fetchone())


def test_a_reason_naming_a_budget_above_hides_once_that_budget_is_out_of_view(books):
    with books.transaction() as c:
        soft = account(c, "6100")
        root = act(
            c, OWNER, "budget_create", {"name": "Software", "account_id": soft, "amount": 1_000, "at_limit": "decline"}
        ).result["budget_id"]
        web = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software web",
                "account_id": soft,
                "team": "web",
                "parent_id": root,
                "amount": 500,
                "at_limit": "decline",
            },
        ).result["budget_id"]
        spend(c, "6100", 600)
        grant = act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "expenses"})
        made = act(
            c,
            "human:cara",
            "allocation_set",
            {"budget_id": web, "target_kind": "teammate", "target_id": "human:eve", "amount": 450},
        )
        assert "400" in made.reason
        act(c, OWNER, "view_revoke", {"grant_id": grant.result["grant_id"]})
        assert FR.action_for(c, "human:cara", made.action_id)["reason"] == ""
        assert "400" in FR.action_for(c, OWNER, made.action_id)["reason"]


def test_an_image_hold_does_not_count_beside_the_ai_posting(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        _attempt(c, "jimg", "aimg")
        FA.run_hold(c, "coder", "jimg", at=AT)
        _turn(c, "coder", "2026-10-15T13:00:00.000000Z", 0.60, model="tico-image", tid="aimg")
        assert FA.run_ended(c, "jimg", "aimg", "2026-10-15T13:00:01.000000Z") == "settled"
        FA.usage_snapshot(
            c, _meter("2026-10-15T16:00:00Z", **{"tico-medium": "0.50", "tico-image": "0.60"}), fetched_at=AT
        )
        FA.post_usage(c, "2026-10-15T16:05:00.000000Z")
        assert _events(c, ai) == []


def test_expiry_never_releases_a_live_runs_hold_past_its_page(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 1_000})
        _job(c, "live1", "running")
        _job(c, "live2", "leased")
        first = FA.run_hold(c, "coder", "live1", at="2026-10-15T10:00:00.000000Z").hold_id
        second = FA.run_hold(c, "coder", "live2", at="2026-10-15T11:00:00.000000Z").hold_id
        dead = FA.run_hold(c, "coder", "dead", at=AT).hold_id
        at = "2026-10-16T01:00:00.000000Z"
        assert FA.expire_holds(c, at, most=1) == 1
        assert [_hold(c, h)[0] for h in (first, second, dead)] == ["held", "held", "released"]


def test_the_requester_of_an_approved_action_needs_the_view_to_read_its_reason(books):
    with books.transaction() as c:
        soft = account(c, "6100")
        root = act(
            c, OWNER, "budget_create", {"name": "Software", "account_id": soft, "amount": 1_000, "at_limit": "decline"}
        ).result["budget_id"]
        web = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software web",
                "account_id": soft,
                "team": "web",
                "parent_id": root,
                "amount": 500,
                "at_limit": "decline",
            },
        ).result["budget_id"]
        grant = act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "expenses"})
        asked = act(
            c,
            "human:cara",
            "allocation_set",
            {"budget_id": web, "target_kind": "teammate", "target_id": "human:eve", "amount": 300},
        )
        assert (asked.status, asked.approver) == ("needs_approval", "human:ben")
        spend(c, "6100", 900)
        give(c, "human:ben", asked.approval_id)
        failed = FA.approval_decided(c, asked.approval_id, AT)
        assert failed.status == "failed" and "100" in failed.reason
        act(c, OWNER, "view_revoke", {"grant_id": grant.result["grant_id"]})
        assert FR.action_for(c, "human:cara", asked.action_id)["reason"] == ""
        assert "100" in FR.action_for(c, "human:ben", asked.action_id)["reason"]


def test_a_claim_fits_what_is_left_along_the_whole_budget_path(books):
    with books.transaction() as c:
        ai = budget(c, "AI services")
        act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100})
        act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "AI web",
                "account_id": account(c, "5100"),
                "team": "web",
                "parent_id": ai,
                "amount": 50,
                "at_limit": "decline",
            },
        )
        spend(c, "5100", 47, team="web")
        spend(c, "5100", 51, team="sales")
        held = FA.run_hold(c, "coder", "job1", at=AT)  # web has 3 left, AI services 2
        assert not held.refused and held.hold_id
        assert c.execute("SELECT amount FROM fin_holds WHERE id=?", (held.hold_id,)).fetchone()[0] == 2


def _balance(c, code) -> int:
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id "
            "WHERE a.code=?",
            (code,),
        ).fetchone()[0]
    )


def _pnl(c, basis, start="2026-10-01", end="2026-10-31") -> dict[str, int]:
    found = FR.pnl(c, OWNER, start, end, "year", basis, AT)
    return {str(r["code"]): int(r["total"]) for r in found["rows"] if r["total"]}


def _bank_code(c, money_id: str) -> str:
    return str(
        c.execute(
            "SELECT a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id WHERE m.id=?", (money_id,)
        ).fetchone()[0]
    )


def _entries(c) -> int:
    return int(c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0])


def test_a_top_up_posts_gateway_credit_against_the_bank_account(books):
    connect(books, FakeMercury())
    with books.transaction() as c:
        money = _checking(c)
        bank = _bank_code(c, money)
        before = _balance(c, bank)
        made = act(
            c,
            OWNER,
            "gateway_topup",
            {"money_account_id": money, "amount": 10_000, "date": "2026-10-20", "memo": "October top-up"},
        )
        assert made.status == "committed", made
        assert _balance(c, "1100") == 10_000
        assert _balance(c, bank) == before - 10_000
        entry = str(made.result["entry_id"])
        assert [
            (str(r[0]), int(r[1]))
            for r in c.execute(
                "SELECT a.code, l.amount FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE l.entry_id=? "
                "ORDER BY l.amount DESC",
                (entry,),
            )
        ] == [("1100", 10_000), (bank, -10_000)]
        assert tuple(c.execute("SELECT entry_date, memo, source FROM fin_entries WHERE id=?", (entry,)).fetchone()) == (
            "2026-10-20",
            "October top-up",
            "bank",
        )
        # No date given: the day the action runs.
        made = act(c, OWNER, "gateway_topup", {"money_account_id": money, "amount": 2_500})
        assert made.status == "committed", made
        assert (
            c.execute("SELECT entry_date FROM fin_entries WHERE id=?", (made.result["entry_id"],)).fetchone()[0]
            == "2026-10-15"
        )
        assert _balance(c, "1100") == 12_500


def test_a_top_up_changes_neither_the_cash_nor_the_accrual_pnl(books):
    connect(books, FakeMercury())
    with books.transaction() as c:
        spend(c, "6100", 5_000)  # some expense this month, so the check is not on zeros
        cash, accrual = _pnl(c, "cash"), _pnl(c, "accrual")
        assert cash == accrual == {"6100": 5_000}
        made = act(
            c, OWNER, "gateway_topup", {"money_account_id": _checking(c), "amount": 10_000, "date": "2026-10-20"}
        )
        assert made.status == "committed", made
        assert (_pnl(c, "cash"), _pnl(c, "accrual")) == (cash, accrual)


def _txn(raw_id: str, amount: float, day: str = "2026-10-15", account_id: str = "acct-chk", **extra):
    """A Mercury outgoing transfer on the checking account (what the bank brings in as a feed row)."""
    return {
        **MERCURY["txn_bank_fee"],
        "id": raw_id,
        "accountId": account_id,
        "amount": amount,
        "kind": "externalTransfer",
        "createdAt": f"{day}T10:00:00Z",
        "postedAt": f"{day}T10:00:00Z",
        "counterpartyName": "Gateway",
        **extra,
    }


def _moves(c, bank: str) -> tuple[int, int, int]:
    """The bank line, Other expenses (6900) and Gateway credit (1100), as they stand."""
    return (_balance(c, bank), _balance(c, "6900"), _balance(c, "1100"))


def test_a_top_up_then_its_bank_row_posts_the_cash_once(books):
    """A top-up from a connected account posts at once; the bank row that shows the same payment takes its entry, so
    the row posts nothing of its own."""
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)  # the account's opening is posted before anyone tops up from it
    with books.transaction() as c:
        money = _checking(c)
        bank = _bank_code(c, money)
        made = act(c, OWNER, "gateway_topup", {"money_account_id": money, "amount": 10_000, "date": "2026-10-15"})
        assert made.status == "committed", made
        entry = str(made.result["entry_id"])
        before = _moves(c, bank)
    assert before[1:] == (0, 10_000)
    fake.txns["txn-topup"] = _txn("txn-topup", -100.0, day="2026-10-16")
    fake.events_list.append(
        {
            "id": "evt-topup",
            "resourceType": "transaction",
            "resourceId": "txn-topup",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, "2026-10-15T12:30:00.000000Z")
    with books.read() as c:
        assert _moves(c, bank) == before
        assert (
            c.execute("SELECT COUNT(*) FROM fin_entries WHERE source_id IN (SELECT id FROM fin_feed_txns)").fetchone()[
                0
            ]
            == 0
        )  # the row posted no entry of its own
        assert tuple(
            c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE provider_id='txn-topup'").fetchone()
        ) == ("posted", entry)


def test_a_top_up_is_refused_while_an_unposted_bank_row_of_its_amount_is_in_the_feed(books):
    """A settled row of this amount that no entry has taken yet may be this payment: the top-up names it instead of
    posting a second cash line beside it."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        money = _checking(c)
        SK.insert(
            c,
            "fin_feed_txns",
            {
                "money_account_id": money,
                "provider_id": "txn-waiting",
                "txn_date": "2026-10-15",
                "amount": -10_000,
                "counterparty": "Gateway",
                "currency": "USD",
                "status": "new",
                "created_at": AT,
                "created_by": OWNER,
            },
        )
        entries = _entries(c)
        got = act(c, OWNER, "gateway_topup", {"money_account_id": money, "amount": 10_000, "date": "2026-10-15"})
        assert (got.status, got.code) == ("failed", "conflict"), got
        assert _entries(c) == entries
        assert _balance(c, "1100") == 0


KEY_A, KEY_B = "synthetic-gateway-key-A", "synthetic-gateway-key-B"


WHO = Identity(OWNER, "owner")


T1, T2, T3, T4, T5 = (f"2026-10-15T1{h}:00:00.000000Z" for h in range(3, 8))


class Gateway:
    """Keeps a self cap per (address, key). Every key has spent 2 dollars of a 100 dollar cap."""

    def __init__(self):
        self.caps, self.sent, self.fail, self.during = {}, [], set(), None

    def __call__(self, request, timeout):
        key = request.headers.get("Authorization", "").removeprefix("Bearer ")
        where = (request.full_url.split("/key")[0], key)
        self.sent.append((request.get_method(), where, request.full_url))
        if self.during:
            hook, self.during = self.during, None
            hook()
        if key in self.fail:
            response = io.BytesIO(b"{}")
            response.status = 503
            return response
        if request.get_method() == "POST" and request.full_url.endswith("/key/cap"):
            self.caps[where] = json.loads(request.data)["self_cap_usd"]
        if "/key/usage" in request.full_url:
            body = {"month": "2026-10", "rows": [], "as_of": "2026-10-15T00:00:00Z"}
        else:
            body = {"spent_usd": 2, "cap_usd": 100, "self_cap_usd": self.caps.get(where)}
        response = io.BytesIO(json.dumps(body).encode())
        response.status = 200
        return response

    def to(self, key):
        return [s for s in self.sent if s[1][1] == key]

    def cap(self, key, base="https://gateway.tico.team"):
        return self.caps.get((base, key))


@pytest.fixture
def gw(books, monkeypatch):  # noqa: F811
    monkeypatch.delenv(GC.ENV_KEY, raising=False)
    monkeypatch.delenv(GC.ENV_URL, raising=False)
    monkeypatch.setattr(books.settings, "gateway_key", "", raising=False)
    monkeypatch.setattr(books.settings, "gateway_url", "", raising=False)
    vault = Vault(books)
    with books.transaction() as c:
        ai = budget(c, "AI services")
        assert act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 100}).status == "committed"
    fake = Gateway()

    class Run:
        gateway, budget_id = fake, ai

        def save(self, **body):
            with books.transaction() as c:
                GC.save(c, vault, WHO, {**body, "expected_revision": GC.revision(c)}, T1, books.settings)

        def cap(self, now):
            return GS.cap_step(books, vault, books.settings, opener=fake, now=now)

        def usage(self, now):
            return GS.usage_step(books, vault, books.settings, opener=fake, now=now)

        def budget(self, amount):
            with books.transaction() as c:
                assert act(c, OWNER, "budget_update", {"budget_id": ai, "amount": amount}).status == "committed"

        def cutoff(self):
            with books.transaction() as c:
                spend(c, "5100", 100)
                assert jobs.cap_wanted(c, T1)[0] == "cut"

    run = Run()
    run.vault, run.books = vault, books
    return run


def _cap_state(gw):
    with gw.books.read() as c:
        return jobs.cap_state(c)


def _base():
    return GS._gateway().base_url("")


def test_a_key_saved_after_the_cutoff_is_capped_too(gw):
    gw.save(key=KEY_A)
    gw.cutoff()
    assert gw.cap(T1) == "pushed" and gw.gateway.cap(KEY_A, _base()) == 2
    gw.save(key=KEY_B)
    assert gw.cap(T2) == "pushed"
    assert gw.gateway.cap(KEY_B, _base()) == 2
    assert gw.cap(T3) == "steady"


def test_an_automatic_rotation_caps_the_new_key(gw, books, monkeypatch):  # noqa: F811
    monkeypatch.setattr(GC, "check_later", lambda *a, **k: None)
    gw.save(key=KEY_A)
    gw.cutoff()
    assert gw.cap(T1) == "pushed"
    with books.read() as c:
        record = GC._row(c)
    now = datetime(2026, 10, 15, 13, tzinfo=timezone.utc)
    assert GC._keep(books, gw.vault, record, {"key": KEY_B, "key_id": "gk_b"}, now, "gi_x", "gis_x", "rotated")
    assert gw.cap(T2) == "pushed"
    assert gw.gateway.cap(KEY_B, _base()) == 2


def test_a_reply_for_a_key_replaced_meanwhile_does_not_satisfy_the_new_key(gw):
    gw.save(key=KEY_A)
    gw.cutoff()
    gw.gateway.during = lambda: gw.save(key=KEY_B)  # B is saved while A's cap is on the wire
    assert gw.cap(T1) == "pushed" and gw.gateway.cap(KEY_A, _base()) == 2
    assert gw.cap(T2) == "pushed"
    assert gw.gateway.cap(KEY_B, _base()) == 2


def test_an_old_claims_late_reply_does_not_overwrite_a_newer_claims_result(gw):
    gw.save(key=KEY_A)
    gw.cutoff()

    def newer():  # A's claim goes stale; B is saved and capped before A's reply lands
        gw.save(key=KEY_B)
        assert gw.cap(T3) == "pushed"

    gw.gateway.during = newer
    assert gw.cap(T1) != "pushed"
    state = _cap_state(gw)
    assert state["pushed"] == "cut" and state["for"] == "settings:2@" + _base()  # B's result, not A's
    before = len(gw.gateway.sent)
    assert gw.cap(T4) == "steady" and len(gw.gateway.sent) == before


RUN = "a1b2c3d4e5f6"


CI_BOT = "bot:coder"


class Response:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


class FakeGitHub:
    """The two GitHub reads the sweep makes: the repository's runs and each run's jobs."""

    def __init__(self, runs, jobs):
        self.runs, self.jobs = runs, jobs

    def mint(self, repos, permissions):
        return "token", 0

    def _call(self, method, path, headers=None, params=None):
        if path.endswith("/actions/runs"):
            return Response(200, {"workflow_runs": self.runs})
        return Response(200, {"jobs": self.jobs[int(path.split("/")[-2])]})


def job(start, end, labels):
    return {"started_at": start, "completed_at": end, "labels": labels}


def ticket(c, title="Build the thing"):
    return H.task_create(c, OWNER, title, "Scenario task.", CI_BOT, deduplicate=False, lint=False)["id"]


def permit(c, task_id, remote_id=RUN, minutes=50, cpus=4, at=AT):
    body = ci_runs.Permit(task_id=task_id, remote_id=remote_id, cpus=cpus, minutes=minutes)
    return ci_runs.permit(c, CI_BOT, body, 0.0016, 120, at)


def set_ci_amount(c, cents):
    act(c, OWNER, "budget_update", {"budget_id": budget(c, "CI"), "amount": cents})


def test_only_a_manager_above_the_builder_grants_the_extension_and_once(books):
    with books.transaction() as c:
        task_id = ticket(c)
        permit(c, task_id)
        with pytest.raises(Problem) as stranger:
            ci_runs.extend(c, "human:dan", task_id, 120, AT)
        assert stranger.value.status == 403
        ci_runs.extend(c, "human:cara", task_id, 120, AT)
        with pytest.raises(Problem) as again:
            ci_runs.extend(c, "human:cara", task_id, 120, AT)
        assert again.value.status == 409


def test_the_daily_share_refuses_a_run_that_no_longer_fits_and_no_amount_means_no_gate(books):
    with books.transaction() as c:
        task = ticket(c)
        assert FC.day_share(c, AT)[1] is None  # the CI budget starts with no amount
        assert permit(c, task, remote_id="555555555551")["allowed"] is True  # no gate, no hold
        set_ci_amount(c, 3_100)  # $31 in October: $1.00 a day
        share = FC.day_share(c, AT)[1]
        assert share == 100
        # 50 minutes on 8 vCPUs is 16 cents: six fit in $1.00, the seventh does not.
        for n in range(6):
            assert permit(c, ticket(c, f"Share run {n}"), remote_id=f"66666666666{n}", cpus=8)["allowed"] is True
        full = permit(c, ticket(c, "Share run full"), remote_id="777777777777", cpus=8)
        assert full["allowed"] is False and "today's CI share" in full["message"]
        held = c.execute("SELECT count(*), sum(amount) FROM fin_holds WHERE source='ci'").fetchone()
        assert held[0] == 6 and held[1] == 96


def test_the_sweep_prices_a_finished_run_and_posts_it_to_ci_against_accrued_expenses(books):
    runs = [
        {"id": 1001, "status": "completed", "path": ".github/workflows/ci.yml", "event": "push", "display_title": "CI"},
        {
            "id": 1002,
            "status": "in_progress",
            "path": ".github/workflows/ci.yml",
            "event": "push",
            "display_title": "CI",
        },
    ]
    jobs = {1001: [job("2026-10-15T11:00:00Z", "2026-10-15T11:50:00Z", ["runs-on=1/runner=4cpu-linux-x64"])]}
    github = FakeGitHub(runs, jobs)
    words, quiet = ci_runs.sweep(books, github, "ticoteam/tico", 0.0016, AT)
    assert (words, quiet) == ("1 recorded, 1 posted", False)
    with books.read() as c:
        row = c.execute("SELECT * FROM ci_runs WHERE github_run_id='1001'").fetchone()
        assert (row["kind"], row["status"], row["minutes"], row["cost_cents"]) == ("ci", "recorded", 50, 8)
        assert c.execute("SELECT 1 FROM ci_runs WHERE github_run_id='1002'").fetchone() is None
        book = SL.book(c)
        assert SL.rollup_sum(c, book.id, "2026-10-15", "2026-10-15", [account(c, "6150")]) == 8
        assert SL.rollup_sum(c, book.id, "2026-10-15", "2026-10-15", [account(c, "2100")]) == -8
    again = ci_runs.sweep(books, github, "ticoteam/tico", 0.0016, AT)
    assert again[1] is True  # nothing new: the run is priced once and posts once


def test_a_run_github_will_not_answer_for_does_not_cost_the_others_their_price(books, monkeypatch):
    """One run's jobs that time out on every pass must not throw away what the pass read of the others."""

    class OneRunTimesOut(FakeGitHub):
        def _call(self, method, path, headers=None, params=None):
            if path.endswith("/runs/3001/jobs"):
                raise Problem("github_unreachable", "GitHub could not be reached; try again shortly", 502)
            return super()._call(method, path, headers, params)

    done = {"status": "completed", "path": ".github/workflows/ci.yml", "event": "push", "display_title": "CI"}
    jobs = [job("2026-10-15T11:00:00Z", "2026-10-15T11:50:00Z", ["runs-on=1/runner=4cpu-linux-x64"])]
    github = OneRunTimesOut([{"id": n, **done} for n in (3002, 3001, 3000)], {3000: jobs, 3002: jobs})
    words, quiet = ci_runs.sweep(books, github, "ticoteam/tico", 0.0016, AT)
    assert (words, quiet) == ("2 recorded, 2 posted, 1 could not be read", False)
    with pytest.raises(Problem):  # only the bad run is left: the pass says it failed
        ci_runs.sweep(books, github, "ticoteam/tico", 0.0016, AT)
    github.runs = [run for run in github.runs if run["id"] != 3001]
    monkeypatch.setattr(books, "transaction", lambda *a, **k: pytest.fail("a pass with nothing to write took the lock"))
    assert ci_runs.sweep(books, github, "ticoteam/tico", 0.0016, AT) == ("Nothing new", True)


def test_a_sweep_stops_reading_jobs_when_its_time_is_up_and_keeps_what_it_read(books):
    done = {"status": "completed", "path": ".github/workflows/ci.yml", "event": "push", "display_title": "CI"}
    github = FakeGitHub([{"id": n, **done} for n in range(4000, 4010)], {n: [] for n in range(4000, 4010)})
    times = iter([0.0, 10.0, 20.0, ci_runs.SWEEP_SECONDS + 1])
    read, failed = ci_runs.sweep_fetch(github, "ticoteam/tico", AT, set(), clock=lambda: next(times))
    assert [run["id"] for run, _ in read] == [4000, 4001] and not failed


def test_a_builder_run_absorbs_its_permit_hold_when_it_posts(books):
    with books.transaction() as c:
        set_ci_amount(c, 3_100)
        task_id = ticket(c)
        assert permit(c, task_id, remote_id=RUN, cpus=8)["allowed"] is True
    runs = [
        {
            "id": 2001,
            "status": "completed",
            "path": ".github/workflows/remote-run.yml",
            "event": "workflow_dispatch",
            "display_title": f"Remote run {RUN}",
        }
    ]
    jobs = {2001: [job("2026-10-15T11:00:00Z", "2026-10-15T11:50:00Z", ["runs-on=1/runner=8cpu-linux-x64"])]}
    ci_runs.sweep(books, FakeGitHub(runs, jobs), "ticoteam/tico", 0.0016, AT)
    with books.read() as c:
        row = c.execute("SELECT * FROM ci_runs WHERE remote_id=?", (RUN,)).fetchone()
        assert (row["kind"], row["status"], row["cost_cents"]) == ("builder", "permitted", 16)
        hold = c.execute("SELECT status, entry_id FROM fin_holds WHERE source='ci'").fetchone()
        assert hold["status"] == "settled" and hold["entry_id"] is not None  # the hold no longer reserves anything
        assert FC.day_spent(c, SL.book(c), _budget_of(c), AT) == 16  # posted, and nothing held


class RemoteRuns(FakeGitHub):
    """The ticket's remote runs, whose list still says `queued` just after they ended; `state` is each run's own page.
    `newer` runs of other tickets come before them in the list."""

    def __init__(self, state, jobs, newer=0):
        runs = [
            {
                "id": n,
                "path": ".github/workflows/remote-run.yml",
                "event": "workflow_dispatch",
                "display_title": f"Remote run {n:012x}",
            }
            for n in state
        ]
        others = [{**runs[0], "id": n, "display_title": f"Remote run {n:012x}"} for n in range(9000, 9000 + newer)]
        super().__init__(others + runs, jobs)
        self.state = state

    def _call(self, method, path, headers=None, params=None):
        if path.endswith("/workflows/remote-run.yml/runs"):
            end = params["page"] * params["per_page"]
            listed = self.runs[end - params["per_page"] : end]
            return Response(200, {"workflow_runs": [{**run, "status": "queued"} for run in listed]})
        if path.endswith("/jobs"):
            return super()._call(method, path, headers, params)
        run = next(run for run in self.runs if str(run["id"]) == path.rsplit("/", 1)[-1])
        return Response(200, {**run, "status": self.state[run["id"]]})


def never_ran():
    return {**job("2026-10-15T11:00:00Z", "2026-10-15T11:05:00Z", ["tico-public-8cpu-x64"]), "runner_id": 0}


@pytest.mark.parametrize("share", [None, 3_100])
def test_a_permit_counts_the_tickets_cancelled_runs_at_what_they_used(books, share):
    """Two runs cancelled in the queue hold all 120 of the ticket's minutes until the next sweep."""
    with books.transaction() as c:
        if share:
            set_ci_amount(c, share)
        task_id = ticket(c)
        for n, cpus in ((7001, 4), (7002, 8)):
            assert permit(c, task_id, remote_id=f"{n:012x}", minutes=60, cpus=cpus)["allowed"] is True
    ask = ci_runs.Permit(task_id=task_id, remote_id="0000000000ff", cpus=4, minutes=60)

    def settle(github):
        ci_runs.settle_ticket(books, github, "ticoteam/tico", ask, 0.0016, 120, AT)
        with books.read() as c:
            return ci_runs.ticket_used(c, task_id)

    jobs = {7001: [never_ran()], 7002: [never_ran()]}
    assert settle(None) == 120  # GitHub cannot be asked: the estimates stand
    assert settle(RemoteRuns({7001: "in_progress", 7002: "queued"}, jobs)) == 120  # they may still use their minutes
    assert settle(RemoteRuns({7001: "completed", 7002: "completed"}, jobs)) == 0
    with books.transaction() as c:
        assert not c.execute("SELECT 1 FROM fin_holds WHERE source='ci' AND status='held'").fetchone()
        assert ci_runs.permit(c, CI_BOT, ask, 0.0016, 120, AT)["allowed"] is True


def test_a_cancelled_run_behind_other_tickets_runs_in_the_list_still_frees_its_minutes(books):
    with books.transaction() as c:
        task_id = ticket(c)
        for n in (7001, 7002):
            permit(c, task_id, remote_id=f"{n:012x}", minutes=60)
    jobs = {7001: [never_ran()], 7002: [never_ran()]}
    # 199 newer runs: one of the ticket's is the last on page two, the other the first on page three.
    github = RemoteRuns({7001: "completed", 7002: "completed"}, jobs, newer=199)
    ask = ci_runs.Permit(task_id=task_id, remote_id="0000000000ff", cpus=4, minutes=60)
    ci_runs.settle_ticket(books, github, "ticoteam/tico", ask, 0.0016, 120, AT)
    with books.transaction() as c:
        assert ci_runs.permit(c, CI_BOT, ask, 0.0016, 120, AT)["allowed"] is True


def test_a_ticket_that_really_used_its_minutes_is_still_refused(books):
    with books.transaction() as c:
        task_id = ticket(c)
        for n in (7001, 7002):
            permit(c, task_id, remote_id=f"{n:012x}", minutes=60)
    ran = [{**job("2026-10-15T10:00:00Z", "2026-10-15T11:00:00Z", ["ubuntu-24.04"]), "runner_id": 9}]
    github = RemoteRuns({7001: "completed", 7002: "completed"}, {7001: ran, 7002: ran})
    ask = ci_runs.Permit(task_id=task_id, remote_id="0000000000ff", cpus=4, minutes=60)
    ci_runs.settle_ticket(books, github, "ticoteam/tico", ask, 0.0016, 120, AT)
    with books.transaction() as c:
        assert ci_runs.permit(c, CI_BOT, ask, 0.0016, 120, AT)["allowed"] is False


def _budget_of(c):
    book = SL.book(c)
    return next(b for b in SB.budgets(c, book.id).values() if b.name == "CI")
