"""Wave 7C: a Stripe pass finds what it waits on before it takes the write lock, and a slow Gateway call never holds a
thread the database routes share."""

import json
import threading
from contextlib import contextmanager
from typing import Any

import anyio
import pytest

from backend.modules.finance.finance import stripe_post, stripe_sync
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core import feeds as F
from backend.modules.finance.finance.mercury import Answer
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.api import headers
from backend.tests.helpers.finance_fixtures import OWNER, act, books, finance_template, store  # noqa: F401 (fixtures)
from clients import gateway as G

ACCOUNT = "acct_test000001"
LATER = "2026-12-20T12:00:00.000000Z"  # weeks past every row below


class QuietStripe:
    """A Stripe account whose balance is `held` and whose list is empty: a pass over it only looks at what waits."""

    held = 0

    def account(self) -> Answer:
        return Answer(200, {"object": "account", "id": ACCOUNT})

    def balance(self) -> Answer:
        return Answer(200, {"available": [{"amount": self.held, "currency": "usd"}], "pending": []})

    def transactions(self, starting_after=None, limit=100, created_gte=None) -> Answer:
        return Answer(200, {"object": "list", "data": [], "has_more": False})


def _connected(books: Any, *, cut: bool = True) -> tuple[str, str, str]:  # noqa: F811
    """A Stripe connection past its backfill, and a bank account beside it: (connection, Stripe account, bank)."""
    found, why = stripe_sync.probe(QuietStripe())  # type: ignore[arg-type]
    assert not why
    with books.transaction() as c:
        done = act(
            c, OWNER, "connection_create", {"provider": "stripe", "credential_id": "cred-stripe", "probe": found}
        )
        assert done.status == "committed", done
        cid = str(done.result["connection_id"])
        conf = json.loads(c.execute("SELECT settings FROM fin_connections WHERE id=?", (cid,)).fetchone()[0])
        conf["backfilled"] = True
        if not cut:
            conf.pop("history_from")
        c.execute("UPDATE fin_connections SET settings=? WHERE id=?", (json.dumps(conf), cid))
        stripe, book = c.execute("SELECT id, book_id FROM fin_money_accounts WHERE kind='stripe'").fetchone()
        c.execute(
            "INSERT INTO fin_money_accounts(id,book_id,kind,name,provider,created_at,created_by) "
            "VALUES('bank',?,'bank','Checking','mercury',?,'system')",
            (book, LATER),
        )
    return cid, str(stripe), "bank"


def _row(c, money, key, kind, status, day, amount, counterparty="", **raw):
    raw = {"amount": amount, "fee": 0, "link": "", "source": key, **raw} if kind else {}
    c.execute(
        "INSERT INTO fin_feed_txns(id,money_account_id,provider_id,txn_date,amount,currency,counterparty,status,kind,"
        "raw,created_at,created_by) VALUES(?,?,?,?,?,'USD',?,?,?,?,?,'system')",
        (key, money, key, day, amount, counterparty, status, kind, json.dumps(raw), LATER),
    )


def _pass(books, cid, at=LATER):  # noqa: F811
    return stripe_sync.connection(books, None, cid, make=lambda _t: QuietStripe(), at=at)


def _asks(c):
    return {
        (r["subject"], json.loads(r["payload"])["why"])
        for r in c.execute("SELECT subject, payload FROM fin_events WHERE name='finance.feed.needs_category'")
    }


def _waiting_on_everything(c, stripe, bank):
    """One of each thing `stale` tells apart: overdue, recent, returned, and held."""
    _row(c, stripe, "sent", "payout", "posted", "2026-10-02", -500, link="po_1")
    _row(c, stripe, "sent-now", "payout", "posted", "2026-12-19", -700, link="po_2")
    _row(c, stripe, "sent-back", "payout", "posted", "2026-10-03", -900, link="po_3")
    _row(c, stripe, "back", "payout_failure", "posted", "2026-10-04", 900, link="po_3")
    _row(c, bank, "deposit", "", "new", "2026-10-06", 800, "Stripe Inc")
    _row(c, bank, "deposit-now", "", "new", "2026-12-19", 800, "STRIPE")
    _row(c, bank, "other", "", "new", "2026-10-06", 800, "Acme")
    _row(c, stripe, "orphan", "refund", "new", "2026-10-05", -50, link="ch_gone")
    _row(c, stripe, "orphan-now", "refund", "new", "2026-12-19", -60, link="ch_gone")
    _row(c, stripe, "sale", "charge", "new", "2026-10-05", 40, link="ch_held")
    _row(c, stripe, "of-held", "refund", "new", "2026-10-06", -40, link="ch_held")
    _row(c, stripe, "back-alone", "payout_cancel", "new", "2026-10-07", 70, link="po_gone")


STALE = {("sent", "its payout has no bank deposit"), ("deposit", "a Stripe deposit has no payout")}
NO_SOURCE = "it has no sale or payout to post against"


def test_a_pass_asks_about_each_overdue_item_once(books):  # noqa: F811
    cid, stripe, bank = _connected(books, cut=False)
    with books.transaction() as c:
        _waiting_on_everything(c, stripe, bank)
    for hour in (12, 13):
        assert _pass(books, cid, f"2026-12-20T{hour}:00:00.000000Z") == "ok"
        with books.read() as c:
            assert _asks(c) == STALE | {(fid, NO_SOURCE) for fid in ("orphan", "of-held", "back-alone")}
            assert c.execute("SELECT count(*) FROM fin_events WHERE period_key='stale'").fetchone()[0] == 5
            assert c.execute("SELECT count(*) FROM fin_entries").fetchone()[0] == 0


def test_a_cut_history_posts_what_its_sale_was_before_and_holds_what_has_one(books):  # noqa: F811
    cid, stripe, bank = _connected(books)
    with books.transaction() as c:
        _waiting_on_everything(c, stripe, bank)
    for hour in (12, 13):
        assert _pass(books, cid, f"2026-12-20T{hour}:00:00.000000Z") == "ok"
        with books.read() as c:
            status = dict(
                c.execute("SELECT id, status FROM fin_feed_txns WHERE money_account_id=?", (stripe,)).fetchall()
            )
            assert {k for k, v in status.items() if v == "new"} == {"orphan-now", "sale", "of-held"}
            lines = {
                (r["entry_date"], r["name"]): r["amount"]
                for r in c.execute("SELECT l.*, a.name FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id")
            }
            balance = c.execute(
                "SELECT a.name FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id WHERE m.id=?",
                (stripe,),
            ).fetchone()[0]
            income = c.execute("SELECT name FROM fin_accounts WHERE code='4000'").fetchone()[0]
            assert lines == {
                ("2026-10-05", income): 50,
                ("2026-10-05", balance): -50,
                ("2026-10-07", "Stripe suspense"): -70,
                ("2026-10-07", balance): 70,
            }
            assert {fid for fid, _ in _asks(c)} == {"sent", "deposit", stripe}


def _steps(c, read):
    """What `read()` gives, and how many steps SQLite took for it: work that does not depend on the computer."""
    taken = [0]

    def step():
        taken[0] += 1

    c.set_progress_handler(step, 1)
    try:
        return read(), taken[0]
    finally:
        c.set_progress_handler(None, 0)


def _held_steps(books, cid, monkeypatch, at):  # noqa: F811
    """The SQLite steps each write transaction of a pass took, in order."""
    held, real = [], books.transaction

    @contextmanager
    def counted(*args, **kwargs):
        with real(*args, **kwargs) as c:
            taken = [0]

            def step():
                taken[0] += 1

            c.set_progress_handler(step, 1)
            try:
                yield c
            finally:
                c.set_progress_handler(None, 0)
                held.append(taken[0])

    with monkeypatch.context() as patch:
        patch.setattr(books, "transaction", counted)
        assert _pass(books, cid, at) == "ok"
    return held


def test_the_last_write_of_a_pass_costs_the_same_however_much_waits(books, monkeypatch):  # noqa: F811
    cid, stripe, bank = _connected(books)
    with books.transaction() as c:
        _waiting_on_everything(c, stripe, bank)
    assert _pass(books, cid) == "ok"
    few = _held_steps(books, cid, monkeypatch, "2026-12-20T13:00:00.000000Z")
    with books.transaction() as c:
        for n in range(600):
            day = f"2026-{1 + n % 9:02d}-{1 + n % 28:02d}"
            _row(c, stripe, f"held-{n}", "charge", "new", day, 60, link=f"ch_{n}")
            _row(c, stripe, f"posted-{n}", "charge", "posted", day, 60, link=f"ch_p{n}")
            _row(c, bank, f"in-{n}", "", "new", day, 800, "Acme")
            if n % 6 == 0:
                _row(c, stripe, f"refund-{n}", "refund", "new", day, -60, link=f"ch_{n}")
    many = _held_steps(books, cid, monkeypatch, "2026-12-20T14:00:00.000000Z")
    assert many[-1] < few[-1] * 1.2 + 50, (few, many)


def test_a_sale_is_found_by_its_link_not_by_walking_the_account(books):  # noqa: F811
    """On a file with no planner statistics, as a new install's is."""
    _, stripe, _ = _connected(books)
    steps = {}
    with books.transaction() as c:
        _row(c, stripe, "again", "charge", "new", "2026-11-02", 60, link="ch_a")
        _row(c, stripe, "first", "payment", "new", "2026-11-01", 60, link="ch_a")
        _row(c, stripe, "its-refund", "refund", "new", "2026-10-01", -60, link="ch_a")
        for size in (0, 800):
            for n in range(size):
                _row(c, stripe, f"s-{n}", "charge", "posted", f"2026-09-{1 + n % 28:02d}", 60, link=f"ch_{n}")
            found, steps[size] = _steps(c, lambda: SK.stripe_source(c, stripe, F.STRIPE_CHARGES, "ch_a"))
            assert found["id"] == "first"
            assert SK.stripe_source(c, stripe, F.STRIPE_CHARGES, "ch_none") is None
    assert steps[800] < steps[0] * 1.2 + 50, steps


def test_what_changed_between_the_search_and_the_write_is_left_alone(books, monkeypatch):  # noqa: F811
    cid, stripe, bank = _connected(books)
    with books.transaction() as c:
        _waiting_on_everything(c, stripe, bank)
        _row(c, stripe, "orphan-2", "refund", "new", "2026-10-05", -30, link="ch_late")
    search = stripe_post.overdue

    def then_changed(ctx):
        found = search(ctx)
        assert found.waiting == {stripe: ["orphan", "orphan-2", "back-alone"]}
        assert ([fid for _, fid in found.payouts], [fid for _, fid in found.deposits]) == (["sent"], ["deposit"])
        with books.transaction() as c:  # a person, a webhook or another connection's sync writes meanwhile
            _row(c, stripe, "returned", "payout_failure", "posted", "2026-10-09", 500, link="po_1")
            c.execute("UPDATE fin_feed_txns SET status='ignored' WHERE id IN ('deposit', 'orphan')")
            _row(c, stripe, "late", "charge", "new", "2026-10-04", 30, link="ch_late")
        return found

    monkeypatch.setattr(stripe_post, "overdue", then_changed)
    assert _pass(books, cid) == "ok"
    with books.read() as c:
        assert {fid for fid, _ in _asks(c)} == {stripe}  # the returned payout's kind alone
        assert [r[0] for r in c.execute("SELECT entry_date FROM fin_entries")] == ["2026-10-07"]
        assert c.execute("SELECT status FROM fin_feed_txns WHERE id='orphan-2'").fetchone()[0] == "new"


def test_a_disconnect_between_the_search_and_the_write_posts_nothing(books, monkeypatch):  # noqa: F811
    cid, stripe, bank = _connected(books)
    with books.transaction() as c:
        _waiting_on_everything(c, stripe, bank)
    search = stripe_post.overdue

    def then_gone(ctx):
        found = search(ctx)
        with books.transaction() as c:
            c.execute("UPDATE fin_connections SET status='disconnected' WHERE id=?", (cid,))
        return found

    monkeypatch.setattr(stripe_post, "overdue", then_gone)
    assert _pass(books, cid) == "gone"
    with books.read() as c:
        assert _asks(c) == set()
        assert c.execute("SELECT count(*) FROM fin_entries").fetchone()[0] == 0


def test_the_search_writes_nothing(books):  # noqa: F811
    cid, stripe, bank = _connected(books)
    with books.transaction() as c:
        _waiting_on_everything(c, stripe, bank)
        before = c.total_changes
        assert stripe_post.overdue(load(c, LATER))
        assert c.total_changes == before


# ------------------------------------------------------------------------------------------------ slow outside calls
DATA = {"op": "meta", "page_url": "https://www.facebook.com/acme", "country": "US"}
VIDEO = {"id": "vid_1", "status": "queued"}
SLOW = {  # the Gateway call a route waits on: its answer, and how the route is asked
    "search": ((200, {"results": []}, ""), "post", "gateway/search", {"query": "crm"}, 200),
    "fetch": ((200, {"text": "Hi"}, ""), "post", "gateway/fetch", {"url": "https://acme.example/a"}, 200),
    "digest": ((200, {"digest": "Hi"}, ""), "post", "gateway/digest", {"items": [{"id": "1", "text": "Hi"}]}, 200),
    "image": (
        (200, {"images": [{"b64": "AAAA"}]}, ""),
        "post",
        "gateway/images",
        {"prompt": "a kettle", "category": "photo"},
        200,
    ),
    "video_submit": ((202, VIDEO, ""), "post", "gateway/videos", {"prompt": "a kettle"}, 202),
    "video_status": ((200, VIDEO, ""), "get", "gateway/videos/vid_1", None, 200),
    "video_content": ((200, b"mp4", ""), "get", "gateway/videos/vid_1/content", None, 200),
    "data_call": ((200, {"id": "gd_1", "status": "done"}, ""), "post", "gateway/data/competitor-ads", DATA, 200),
    "data_job": ((200, {"id": "gd_1", "status": "done"}, ""), "get", "gateway/data/jobs/gd_1", None, 200),
    "social": ({"items": []}, "get", "social/analytics", None, 200),
}


def _gateway(api):
    settings = api.app.state.store.settings
    settings.gateway_key, settings.gateway_url = "gw-synthetic", "https://hq.example/v1/gateway/decisions"


def _ask(api, name):
    _, method, path, body, _ = SLOW[name]
    more = {"json": body} if body is not None else {}
    return getattr(api, method)("/api/v2/" + path, headers=headers("ana-test"), **more)


@contextmanager
def _one_shared_thread(api):
    """The pool every ordinary route shares, down to a single thread."""

    async def resize(tokens):
        shared = anyio.to_thread.current_default_thread_limiter()
        before, shared.total_tokens = shared.total_tokens, tokens
        return before

    before = api.portal.call(resize, 1)
    try:
        yield
    finally:
        api.portal.call(resize, before)


@pytest.mark.parametrize("name", SLOW)
def test_an_outside_call_takes_no_shared_thread(api, monkeypatch, name):
    _gateway(api)
    lanes, ran = api.app.state.outbound_lanes, []

    def answer(*_args, **_kwargs):
        ran.append({lane: limiter.borrowed_tokens for lane, limiter in lanes.items()})
        return SLOW[name][0]

    monkeypatch.setattr(G, name, answer)
    lane = "social" if name == "social" else "gateway"
    response = _ask(api, name)
    assert response.status_code == SLOW[name][4], response.text
    assert ran == [{"gateway": 0, "social": 0, lane: 1}]
    assert all(limiter.borrowed_tokens == 0 for limiter in lanes.values())


@pytest.mark.parametrize("name", ["fetch", "data_call", "social"])
def test_stalled_outside_calls_leave_database_routes_answering(api, monkeypatch, name):
    _gateway(api)
    entered, release, answers = threading.Semaphore(0), threading.Event(), []

    def stall(*_args, **_kwargs):
        entered.release()
        release.wait(10)
        return SLOW[name][0]

    monkeypatch.setattr(G, name, stall)
    with _one_shared_thread(api):
        calls = [threading.Thread(target=lambda: answers.append(_ask(api, name).status_code)) for _ in range(3)]
        for call in calls:
            call.start()
        try:
            for _ in calls:  # all three wait outside at once, with one shared thread in the whole app
                assert entered.acquire(timeout=10)
            assert api.get("/api/v2/providers", headers=headers("ana-test")).status_code == 200
            assert answers == []
        finally:
            release.set()
            for call in calls:
                call.join(10)
    assert answers == [200, 200, 200]


def test_a_refusal_on_a_lane_is_the_routes_own_and_gives_its_thread_back(api, monkeypatch):
    _gateway(api)
    monkeypatch.setattr(G, "fetch", lambda *_a, **_k: (404, {}, "not_found"))
    refused = _ask(api, "fetch")
    assert (refused.status_code, refused.json()["error"]["code"]) == (503, "gateway_fetch_unavailable")

    def broken(*_args, **_kwargs):
        raise G.GatewayError(429, "rate_limited")

    monkeypatch.setattr(G, "social", broken)
    refused = _ask(api, "social")
    assert (refused.status_code, refused.json()["error"]["code"]) == (429, "rate_limited")
    assert all(limiter.borrowed_tokens == 0 for limiter in api.app.state.outbound_lanes.values())
