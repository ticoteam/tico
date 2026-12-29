"""Stripe in the books (spec §9): the balance feed, its posting (sales, fees, refunds and disputes in proportion), a payout
in transit until a Stripe deposit clears it, an invoice paid through Stripe, backfill and catch-up that take each balance
transaction once across passes, the opening balance from a read the Stripe balance did not move through, a reconnect that reuses its money account, daily
summaries, and webhook signatures. Runs on an in-memory fake of Stripe's API and the Mercury fixtures the bank tests use."""

import json
import time
from datetime import datetime, timezone
from collections.abc import Callable
from typing import Any

import pytest

from backend import trigger_presets as P
from backend import webhook_hooks
from backend.modules.finance.finance import banking, stripe_sync, sync
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core import feeds as F
from backend.modules.finance.finance.mercury import Answer
from backend.tests.helpers.finance_fixtures import (
    AT,
    OWNER,
    FakeMercury,
    account,
    act,
    books,
    connect,
    finance_template,
    store,
)
from backend.modules.finance.finance.core.errors import FinanceError
from backend.modules.finance.finance import documents

DAY = int(datetime(2026, 10, 10, 12, tzinfo=timezone.utc).timestamp())
WEBHOOK_SECRET = "whsec_test_secret_0123456789abcdef"
ACCOUNT = "acct_test000001"
STALE_AT = "2026-10-20T12:00:00.000000Z"  # seven days past the first charges' day, plus the margin


def _source(kind: str, tid: str, link: str, name: str) -> dict[str, Any]:
    """The object a balance transaction came from, as the expanded list shows it."""
    if kind in ("charge", "payment"):
        return {"id": f"ch_{tid}", "object": "charge", "billing_details": {"name": name}}
    if kind in ("refund", "payment_refund", "payment_failure_refund", "refund_failure"):
        return {"id": f"re_{tid}", "object": "refund", "charge": link}
    if kind == "adjustment":
        return {"id": f"dp_{tid}", "object": "dispute", "charge": link}
    if kind == "payout":
        return {"id": f"po_{tid}", "object": "payout"}
    if kind in ("payout_failure", "payout_cancel"):
        return {"id": link, "object": "payout"}
    return {"id": f"src_{tid}", "object": "other"}


class FakeStripe:
    """Stripe's account and balance API in memory: balance transactions are added oldest first and served newest first,
    `page` at a time, the way the real list pages. `start` is a balance the book never saw (an earlier history)."""

    def __init__(self, page: int = 100, start: int = 0) -> None:
        self.txns: list[dict[str, Any]] = []
        self.page = page
        self.start = start
        self.reads = 0  # balance reads so far
        self.race: Callable[[], None] | None = None  # runs once, on read number `race_on`, before or after the sum
        self.race_on = 0
        self.race_when = "before"

    def add(
        self,
        kind: str,
        amount: int,
        fee: int = 0,
        name: str = "",
        link: str = "",
        created: int | None = None,
        source: str = "",
    ) -> str:
        """`source` is the refund a refund failure undoes. Left empty, a refund failure names the latest refund of its
        charge, as Stripe does."""
        tid = f"txn_{len(self.txns) + 1:04d}"
        if kind == "refund_failure" and not source:
            source = next(
                (
                    str(t["source"]["id"])
                    for t in reversed(self.txns)
                    if t["type"] == "refund" and t["source"]["charge"] == link
                ),
                "",
            )
        src = {"id": source, "object": "refund", "charge": link} if source else _source(kind, tid, link, name)
        self.txns.append(
            {
                "id": tid,
                "object": "balance_transaction",
                "type": kind,
                "amount": amount,
                "fee": fee,
                "net": amount - fee,
                "currency": "usd",
                "status": "available",
                "created": created if created is not None else DAY + 60 * (len(self.txns) + 1),
                "description": kind,
                "source": src,
            }
        )
        return tid

    def account(self) -> Answer:
        return Answer(200, {"object": "account", "id": ACCOUNT})

    def balance(self) -> Answer:
        self.reads += 1
        race = self.race if self.reads == self.race_on else None
        if race is not None and self.race_when == "before":
            race()
        net = self.start + sum(int(t["net"]) for t in self.txns)
        if race is not None and self.race_when == "after":
            race()
        return Answer(200, {"available": [{"amount": net, "currency": "usd"}], "pending": []})

    def transactions(
        self, starting_after: str | None = None, limit: int = 100, created_gte: int | None = None
    ) -> Answer:
        newest = [t for t in reversed(self.txns) if created_gte is None or int(t["created"]) >= created_gte]
        start = [t["id"] for t in newest].index(starting_after) + 1 if starting_after else 0
        page = newest[start : start + min(limit, self.page)]
        return Answer(200, {"object": "list", "data": page, "has_more": start + len(page) < len(newest)})

    def total(self) -> int:
        return self.start + sum(int(t["net"]) for t in self.txns)


def connect_stripe(store: Any, fake: FakeStripe, credential: str = "cred-stripe") -> str:
    found, why = stripe_sync.probe(fake)  # type: ignore[arg-type]
    assert not why, why
    with store.transaction() as c:
        done = act(c, OWNER, "connection_create", {"provider": "stripe", "credential_id": credential, "probe": found})
    assert done.status == "committed", done
    return str(done.result["connection_id"])


def stripe_pass(store: Any, fake: FakeStripe, at: str = AT) -> str:
    """One pass of the bank worker over the Stripe connections, with `fake` as Stripe."""
    with store.read() as c:
        ids = [str(r[0]) for r in c.execute("SELECT id FROM fin_connections WHERE provider='stripe'")]
    out = ""
    for cid in ids:
        out = sync.connection(store, None, cid, make=lambda _t: fake, at=at)  # type: ignore[arg-type]
    return out


def deposit(store: Any, amount: int, pid: str, day: str = "2026-10-12", counterparty: str = "STRIPE") -> str:
    """A Mercury deposit taken in the way the bank worker takes one in (banking.ingest, one transaction)."""
    with store.transaction() as c:
        ctx = load(c, AT)
        cid, acct = c.execute(
            "SELECT connection_id, provider_account_id FROM fin_money_accounts "
            "WHERE provider='mercury' AND kind='bank' ORDER BY created_at LIMIT 1"
        ).fetchone()
        fid = banking.ingest(
            ctx,
            str(cid),
            F.FeedTxn(
                provider_id=pid,
                account_id=str(acct),
                amount=amount,
                txn_date=day,
                status=F.POSTED,
                kind="externalTransfer",
                counterparty=counterparty,
            ),
        )
    return str(fid)


def _sum(c: Any, code: str) -> int:
    """What the entries put on one account, by code. A reversed entry and its reversal both count, so each pair nets
    to nothing; the status filter would keep only the reversal."""
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount),0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE a.code=?",
            (code,),
        ).fetchone()[0]
    )


def _named_sum(c: Any, name: str) -> int:
    """What the entries put on one account, by its name (the transit account is found by name)."""
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount),0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE a.name=?",
            (name,),
        ).fetchone()[0]
    )


def _every_entry_balances(c: Any) -> bool:
    return int(c.execute("SELECT COALESCE(SUM(amount),0) FROM fin_lines").fetchone()[0]) == 0


def _bank_code(c: Any) -> str:
    return str(
        c.execute(
            "SELECT a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id "
            "WHERE m.provider='mercury' AND m.kind='bank' ORDER BY m.created_at LIMIT 1"
        ).fetchone()[0]
    )


def _feed(c: Any, provider_id: str) -> Any:
    return c.execute("SELECT * FROM fin_feed_txns WHERE provider_id=?", (provider_id,)).fetchone()


def _asked(c: Any, provider_id: str, period: str = "") -> int:
    """How many times a person was asked about this Stripe row (for its key, `period`)."""
    row = _feed(c, provider_id)
    return int(
        c.execute(
            "SELECT COUNT(*) FROM fin_events WHERE name='finance.feed.needs_category' AND subject=? AND period_key=?",
            (str(row["id"]), period),
        ).fetchone()[0]
    )


def _kind_asks(c: Any, kind: str) -> int:
    """How many asks a Stripe kind Finance does not map raised on the Stripe money account."""
    return int(
        c.execute(
            "SELECT COUNT(*) FROM fin_events WHERE name='finance.feed.needs_category' AND period_key=? AND subject IN "
            "(SELECT id FROM fin_money_accounts WHERE kind='stripe')",
            (f"kind:{kind}",),
        ).fetchone()[0]
    )


def _entries(c: Any, prefix: str) -> int:
    return int(
        c.execute(
            "SELECT COUNT(*) FROM fin_entries WHERE status='posted' AND source_id LIKE ?", (prefix + "%",)
        ).fetchone()[0]
    )


def _customer(store: Any, name: str) -> str:
    with store.transaction() as c:
        return str(act(c, OWNER, "contact_create", {"name": name, "kind": "customer"}).result["contact_id"])


def _invoice(store: Any, customer: str, amount: int) -> str:
    with store.transaction() as c:
        made = act(
            c,
            OWNER,
            "invoice_create",
            {
                "customer_id": customer,
                "invoice_date": "2026-10-01",
                "lines": [{"account_id": account(c, "4000"), "amount": amount}],
            },
        )
        assert act(c, OWNER, "invoice_send", {"invoice_id": made.result["invoice_id"]}).status == "committed"
    return str(made.result["invoice_id"])


def _stripe_money(store: Any) -> str:
    with store.read() as c:
        return str(c.execute("SELECT id FROM fin_money_accounts WHERE provider='stripe'").fetchone()[0])


def _invoice_row(store: Any, iid: str) -> tuple[int, str]:
    with store.read() as c:
        row = c.execute("SELECT amount_paid, status FROM fin_invoices WHERE id=?", (iid,)).fetchone()
    return int(row[0]), str(row[1])


def test_a_sale_is_income_less_a_fee_and_the_balance_gets_the_net(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    assert stripe_pass(books, stripe) == "ok"
    with books.read() as c:
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (-10_000, 320, 9_680)
        assert _every_entry_balances(c)


def test_a_refund_reverses_its_sale_and_the_fee_stays_spent(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("refund", -10_000, link="ch_txn_0001")
    stripe_pass(books, stripe)
    with books.read() as c:
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (0, 320, -320)
        assert _every_entry_balances(c)


def test_a_partial_refund_reverses_only_its_share_of_the_sale(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("refund", -4_000, link="ch_txn_0001")
    stripe_pass(books, stripe)
    with books.read() as c:
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (-6_000, 320, 5_680)
        assert _every_entry_balances(c)


def test_a_dispute_reverses_its_sale_and_adjustments_naming_no_sale_go_to_suspense_asked_once(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("adjustment", -10_000, link="ch_txn_0001")
    stripe.add("adjustment", -500)
    stripe.add("adjustment", -200)
    stripe_pass(books, stripe)
    with books.read() as c:
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (0, 320, -1_020)
        assert _named_sum(c, "Stripe suspense") == 700  # the balance still ties: the unclear rows wait on suspense
        assert _feed(c, "txn_0003")["entry_id"] is not None and _feed(c, "txn_0004")["entry_id"] is not None
        assert _kind_asks(c, "adjustment") == 1
        assert _asked(c, "txn_0003") == 0 and _asked(c, "txn_0004") == 0
        assert _every_entry_balances(c)


def test_a_second_failure_of_the_same_refund_changes_nothing(books):
    """The refund-failure case above, and then refund A fails a second time. It was undone once already, so the repeat
    posts nothing: the books and the invoice stay where the first failure left them."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    iid = _invoice(books, _customer(books, "Acme Retail"), 5_000)
    stripe.add("charge", 10_000, 0, "Acme Shop")
    stripe_pass(books, stripe)
    refund_a = stripe.add("refund", -5_000, link="ch_txn_0001")
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    with books.transaction() as c:
        sale = str(_feed(c, "txn_0001")["id"])
        made = act(c, OWNER, "invoice_record_payment", {"invoice_id": iid, "feed_id": sale, "amount": 5_000})
        assert made.status == "committed", made
    stripe.add("refund", -5_000, link="ch_txn_0001")
    stripe_pass(books, stripe, "2026-10-15T14:00:00.000000Z")
    stripe.add("refund_failure", 5_000, link="ch_txn_0001", source=f"re_{refund_a}")
    stripe_pass(books, stripe, "2026-10-15T15:00:00.000000Z")
    with books.read() as c:
        before = (_sum(c, "1200"), _sum(c, "4000"), _sum(c, "1050"))
    repeat = stripe.add("refund_failure", 5_000, link="ch_txn_0001", source=f"re_{refund_a}")
    stripe_pass(books, stripe, "2026-10-15T16:00:00.000000Z")
    assert _invoice_row(books, iid) == (0, "sent")
    with books.read() as c:
        assert (_sum(c, "1200"), _sum(c, "4000"), _sum(c, "1050")) == before
        assert _feed(c, repeat)["status"] == "ignored"
        assert _every_entry_balances(c)


@pytest.mark.parametrize("deposit_first", [False, True])
def test_a_payout_clears_its_bank_deposit_once(books, deposit_first):
    """Whichever side arrives second posts the one clearing: the payout is in transit on its day, the deposit moves
    the bank and empties the transit, and income is not counted again on either side."""
    connect(books, FakeMercury())
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("payout", -9_680)
    if deposit_first:
        deposit(books, 9_680, "pay-1")
        stripe_pass(books, stripe)
    else:
        stripe_pass(books, stripe)
        deposit(books, 9_680, "pay-1")
    with books.read() as c:
        assert _named_sum(c, "Stripe payouts in transit") == 0
        assert (_sum(c, "1050"), _sum(c, _bank_code(c)), _sum(c, "4000"), _sum(c, "6200")) == (0, 9_680, -10_000, 320)
        assert _entries(c, "stripe:clear:") == 1
        assert _every_entry_balances(c)


def test_an_unrelated_receipt_of_the_same_amount_never_clears_a_payout(books):
    connect(books, FakeMercury())
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("payout", -9_680)
    stripe_pass(books, stripe)
    deposit(books, 9_680, "pay-1", counterparty="Acme Buyer")
    with books.read() as c:
        assert _named_sum(c, "Stripe payouts in transit") == 9_680
        assert _entries(c, "stripe:clear:") == 0
        assert _every_entry_balances(c)


def test_a_day_of_ordinary_sales_posts_one_summary_and_a_later_row_adjusts_the_day(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("charge", 5_000, 160, "Acme Buyer")
    stripe.add("charge", 2_000, 60, "Acme Buyer")
    stripe.add("stripe_fee", -500)
    stripe_pass(books, stripe)
    with books.read() as c:
        assert _entries(c, "stripe:summary:") == 1
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (-17_000, 1_040, 15_960)
        assert _every_entry_balances(c)
    stripe.add("charge", 1_000, 30, "Acme Buyer", created=DAY + 3_000)
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    stripe_pass(books, stripe, "2026-10-15T14:00:00.000000Z")
    with books.read() as c:
        assert _entries(c, "stripe:adjust:") == 1
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (-18_000, 1_070, 16_930)
        assert _every_entry_balances(c)


@pytest.mark.parametrize("when", ["before", "after"])
def test_the_opening_balance_counts_each_transaction_once_when_a_charge_lands_during_the_cut(books, when):
    """A charge created while the cut's balance is read, before or after the sum: the balance holds it or does not, and
    the opening balance (the balance less every row taken in) counts it once either way."""
    stripe = FakeStripe(start=7_000)
    connect_stripe(books, stripe)
    for i in range(3):
        stripe.add("charge", 1_000, 0, "Acme Buyer", created=DAY + 60 * (i + 1))
    stripe.reads = 0
    stripe.race_on, stripe.race_when = 2, when  # read 1 is the pass's balance, read 2 is the cut's
    stripe.race = lambda: stripe.add("charge", 500, 0, "Acme Late", created=DAY + 2_000)
    stripe_pass(books, stripe)
    with books.read() as c:
        opening = c.execute("SELECT code FROM fin_accounts WHERE subtype='opening'").fetchone()[0]
        assert _sum(c, str(opening)) == -7_000
        assert _sum(c, "1050") == stripe.total() == 10_500
        assert _every_entry_balances(c)


def test_backfill_reads_every_page_once_and_a_repeat_changes_nothing(books):
    stripe = FakeStripe(page=2)
    connect_stripe(books, stripe)
    for i in range(5):
        stripe.add("charge", 1_000 * (i + 1), 30, f"Buyer {i}")
    stripe_pass(books, stripe, AT)
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 5
        settings = json.loads(c.execute("SELECT settings FROM fin_connections WHERE provider='stripe'").fetchone()[0])
        assert settings["backfilled"] is True
        before = (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050"))
        entries = c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0]
    for at in ("2026-10-15T13:00:00.000000Z", "2026-10-15T14:00:00.000000Z"):
        stripe_pass(books, stripe, at)
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 5
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == entries
        assert (_sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == before
        assert _every_entry_balances(c)


def test_catch_up_resumes_across_passes_and_takes_every_new_row_once(books, monkeypatch):
    stripe = FakeStripe(page=2)
    connect_stripe(books, stripe)
    for i in range(9):
        stripe.add("charge", 1_000, 0, f"Buyer {i}")
    stripe_pass(books, stripe, AT)
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    monkeypatch.setattr(stripe_sync, "CATCH_UP_PAGES", 2)
    for i in range(9):
        stripe.add("charge", 1_000, 0, f"New {i}")
    stripe_pass(books, stripe, "2026-10-15T14:00:00.000000Z")
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 13
    stripe_pass(books, stripe, "2026-10-15T15:00:00.000000Z")
    stripe_pass(books, stripe, "2026-10-15T16:00:00.000000Z")
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 18
        assert _sum(c, "1050") == stripe.total() == 18_000
        assert _every_entry_balances(c)
    stripe_pass(books, stripe, "2026-10-15T17:00:00.000000Z")
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 18
        assert _sum(c, "1050") == 18_000


@pytest.mark.parametrize(("failing", "catch_up_pages"), [("txn_0006", 1), ("txn_0008", 2), ("txn_0009", 10)])
def test_a_catch_up_pass_that_fails_mid_walk_takes_every_row_on_the_retry(books, monkeypatch, failing, catch_up_pages):
    """One row of the new batch fails once. The rows older than it, and the rows newer, all come in on the retry."""
    stripe = FakeStripe(page=2)
    connect_stripe(books, stripe)
    for i in range(5):
        stripe.add("charge", 1_000, 0, f"Buyer {i}")
    stripe_pass(books, stripe, AT)
    for i in range(4):
        stripe.add("charge", 1_000, 0, f"New {i}")
    monkeypatch.setattr(stripe_sync, "CATCH_UP_PAGES", catch_up_pages)
    real_ingest = banking.ingest
    failed: list[str] = []

    def flaky(ctx: Any, cid: str, t: F.FeedTxn) -> Any:
        if t.provider_id == failing and not failed:
            failed.append(t.provider_id)
            raise RuntimeError("the write failed once")
        return real_ingest(ctx, cid, t)

    monkeypatch.setattr(banking, "ingest", flaky)
    for at in ("2026-10-15T13:00:00.000000Z", "2026-10-15T14:00:00.000000Z", "2026-10-15T15:00:00.000000Z"):
        stripe_pass(books, stripe, at)
    assert failed == [failing]
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 9
        assert _sum(c, "1050") == stripe.total() == 9_000
        assert _every_entry_balances(c)


def test_a_marked_payment_paid_through_stripe_still_posts_the_fee_so_the_balance_nets(books):
    """An invoice marked paid from the Stripe balance waits for its sale. The sale's fee posts too, so the balance holds
    the net, and the invoice is paid in full."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    iid = _invoice(books, _customer(books, "Acme Retail"), 10_000)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "invoice_record_payment",
            {"invoice_id": iid, "money_account_id": _stripe_money(books), "date": "2026-10-10"},
        )
        assert made.status == "committed", made
    stripe.add("charge", 10_000, 320, "Acme Retail")
    stripe_pass(books, stripe)
    with books.read() as c:
        assert (_sum(c, "1050"), _sum(c, "6200"), _sum(c, "4000"), _sum(c, "1200")) == (9_680, 320, -10_000, 0)
        assert _every_entry_balances(c)
    assert _invoice_row(books, iid) == (10_000, "paid")


def test_a_refund_of_an_invoice_paid_sale_takes_its_share_off_what_the_invoice_has_received(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    iid = _invoice(books, _customer(books, "Acme Retail"), 10_000)
    stripe.add("charge", 10_000, 320, "Acme Retail")
    stripe.add("refund", -4_000, link="ch_txn_0001")
    stripe_pass(books, stripe)
    with books.read() as c:
        assert (_sum(c, "1200"), _sum(c, "4000"), _sum(c, "6200"), _sum(c, "1050")) == (4_000, -10_000, 320, 5_680)
    assert _invoice_row(books, iid) == (6_000, "partial")


def test_a_refund_gives_back_no_more_than_each_settlement_received_and_the_rest_is_a_plain_refund(books):
    """A $100 sale a person applied $50 of to an invoice: the full refund gives the invoice its $50 back, and the rest
    of the refund is paid out of the customer's credit. The invoice never owes a negative amount."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    iid = _invoice(books, _customer(books, "Acme Retail"), 5_000)
    with books.transaction() as c:
        rule = {
            "kind": "posting",
            "name": "Hold",
            "when": {"counterparty": "Acme Hold"},
            "outcome": {"outcome": "ask"},
            "examples": [{"input": {"counterparty": "Acme Hold"}, "expect": "ask"}],
        }
        assert act(c, OWNER, "rule_create", rule).status == "committed"
    stripe.add("charge", 10_000, 0, "Acme Hold")
    stripe_pass(books, stripe)
    with books.transaction() as c:
        held = str(_feed(c, "txn_0001")["id"])
        made = act(c, OWNER, "invoice_record_payment", {"invoice_id": iid, "feed_id": held, "amount": 5_000})
        assert made.status == "committed", made
    stripe.add("refund", -10_000, link="ch_txn_0001")
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    with books.read() as c:
        assert (_sum(c, "1200"), _sum(c, "1050")) == (5_000, 0)
        assert _every_entry_balances(c)
    assert _invoice_row(books, iid) == (0, "sent")


def test_separate_refunds_of_a_sale_that_settled_two_invoices_leave_each_invoice_at_exactly_zero(books):
    """A $101 sale settling invoices of $50 and $51, refunded in two parts: the rounding of the first refund is
    carried into the second, so both invoices end at 0, not at a cent either way."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    customer = _customer(books, "Acme Retail")
    first, second = _invoice(books, customer, 5_000), _invoice(books, customer, 5_100)
    money = _stripe_money(books)
    with books.transaction() as c:
        for iid in (first, second):
            paid = act(
                c, OWNER, "invoice_record_payment", {"invoice_id": iid, "money_account_id": money, "date": "2026-10-10"}
            )
            assert paid.status == "committed", paid
    stripe.add("charge", 10_100, 0, "Acme Retail")
    stripe_pass(books, stripe)
    stripe.add("refund", -5_000, link="ch_txn_0001")
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    stripe.add("refund", -5_100, link="ch_txn_0001")
    stripe_pass(books, stripe, "2026-10-16T13:00:00.000000Z")
    assert _invoice_row(books, first) == (0, "sent")
    assert _invoice_row(books, second) == (0, "sent")
    with books.read() as c:
        assert _every_entry_balances(c)
        assert _sum(c, "1050") == 0


def test_summarized_sales_reconcile_to_the_statement_one_row_at_a_time(books):
    """Three sales in one day's summary: each row clears for its own net, so the statement of their nets reconciles."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe.add("charge", 5_000, 160, "Acme Buyer")
    stripe.add("charge", 2_000, 60, "Acme Buyer")
    stripe_pass(books, stripe)
    with books.transaction() as c:
        mid = _stripe_money(books)
        ids = [
            str(r[0])
            for r in c.execute("SELECT id FROM fin_feed_txns WHERE money_account_id=? ORDER BY provider_id", (mid,))
        ]
        done = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": mid, "statement_end": "2026-10-14", "statement_balance": 16_460, "cleared": ids},
        )
        assert done.status == "committed", done
        assert done.result["status"] == "done" and done.result["difference"] == 0, done.result


def test_a_stripe_charge_with_a_fee_is_linked_to_marked_payments_that_add_up_to_its_gross(books):
    """Four invoices of one customer, $60, $40, $60 and $40, all marked paid through Stripe, and a $100 charge with a $3.20
    fee that names none of them: the match asks. A person links the $60 and $40 marks to it. They add up to the gross, so
    the fee posts, the balance gets the net, and a full refund gives both invoices back."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    money = _stripe_money(books)
    customer = _customer(books, "Acme Retail")
    iids = [_invoice(books, customer, amount) for amount in (6_000, 4_000, 6_000, 4_000)]
    with books.transaction() as c:
        for iid in iids:
            paid = act(
                c, OWNER, "invoice_record_payment", {"invoice_id": iid, "money_account_id": money, "date": "2026-10-10"}
            )
            assert paid.status == "committed", paid
    stripe.add("charge", 10_000, 320, "Unknown Shopper")
    stripe_pass(books, stripe)
    with books.transaction() as c:
        row = str(_feed(c, "txn_0001")["id"])
        assert _feed(c, "txn_0001")["status"] == "new"
        pair = [
            str(r[0])
            for r in c.execute(
                "SELECT id FROM fin_settlements WHERE to_id IN (?, ?) AND from_kind='expected' AND voided_at IS NULL "
                "ORDER BY amount DESC",
                (iids[0], iids[1]),
            ).fetchall()
        ]
        linked = act(c, OWNER, "feed_match", {"feed_id": row, "settlement_ids": pair})
        assert linked.status == "committed", linked
    with books.read() as c:
        assert (_sum(c, "1050"), _sum(c, "6200"), _sum(c, "1200")) == (19_680, 320, 0)
        assert _every_entry_balances(c)
    assert _invoice_row(books, iids[0]) == (6_000, "paid")
    assert _invoice_row(books, iids[1]) == (4_000, "paid")
    stripe.add("refund", -10_000, link="ch_txn_0001")
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    with books.read() as c:
        assert (_sum(c, "1050"), _sum(c, "6200"), _sum(c, "1200")) == (9_680, 320, 10_000)
        assert _every_entry_balances(c)
    assert _invoice_row(books, iids[0]) == (0, "sent")
    assert _invoice_row(books, iids[1]) == (0, "sent")


def test_a_webhook_with_a_bad_or_stale_signature_is_refused():
    body = json.dumps({"id": "evt_1", "type": "payout.paid", "data": {}}).encode()
    now = int(time.time())
    good = {"stripe-signature": F.sign(body, WEBHOOK_SECRET, now)}
    assert P.verify("stripe_finance", good, body, WEBHOOK_SECRET, now) == (True, "")
    assert (
        P.verify(
            "stripe_finance",
            {"stripe-signature": F.sign(body, "whsec_other_0123456789abcdef", now)},
            body,
            WEBHOOK_SECRET,
            now,
        )[0]
        is False
    )
    assert (
        P.verify(
            "stripe_finance", {"stripe-signature": F.sign(body, WEBHOOK_SECRET, now - 3600)}, body, WEBHOOK_SECRET, now
        )[0]
        is False
    )
    assert P.verify("stripe_finance", {}, body, WEBHOOK_SECRET, now)[0] is False
    assert webhook_hooks.owner("stripe_finance") == "finance"  # Finance registered it (backend/webhook_hooks.py)


def test_a_webhook_is_kept_once_for_the_one_stripe_connection_and_then_reads_the_balance(books):
    event = {"id": "evt_stripe_1", "type": "charge.succeeded", "data": {}}
    with books.transaction() as c:
        assert sync.stripe_delivery(c, event, AT) == "no_connection"  # no Stripe connection yet: refused, not seen
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 4_000, 120, "Acme Buyer")
    with books.transaction() as c:
        assert sync.stripe_delivery(c, event, AT) == "kept"
    with books.transaction() as c:
        assert sync.stripe_delivery(c, event, AT) == "seen"  # a replay is not kept again
    stripe_pass(books, stripe)
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_inbox WHERE provider_event_id='evt_stripe_1'").fetchone()[0] == "done"
        assert _sum(c, "1050") == 3_880


def test_an_unknown_kind_posts_to_suspense_asked_once_until_a_rule_on_its_kind_takes_it(books):
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    for _ in range(3):
        stripe.add("some_new_kind", -700)
    stripe_pass(books, stripe)
    with books.read() as c:
        assert _named_sum(c, "Stripe suspense") == 2_100  # what left the balance waits on suspense until decided
        assert _sum(c, "1050") == stripe.total()
        assert _kind_asks(c, "some_new_kind") == 1
        assert all(_asked(c, f"txn_000{i}") == 0 for i in (1, 2, 3))
    with books.transaction() as c:
        rule = {
            "kind": "posting",
            "name": "New kind",
            "when": {"feed.kind": "some_new_kind"},
            "outcome": {"outcome": "post", "account_id": account(c, "6900")},
            "examples": [{"input": {"feed.kind": "some_new_kind"}, "expect": "post"}],
        }
        assert act(c, OWNER, "rule_create", rule).status == "committed"
    stripe.add("some_new_kind", -300, created=DAY + 86_400)
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    with books.read() as c:
        assert (_named_sum(c, "Stripe suspense"), _sum(c, "6900")) == (2_100, 300)
        assert _kind_asks(c, "some_new_kind") == 1
        assert _sum(c, "1050") == stripe.total()
        assert _every_entry_balances(c)


@pytest.mark.parametrize("fail_read", [False, True])
def test_disconnected_stripe_connection_is_not_resurrected_by_inflight_sync_or_failed(books, fail_read):
    """A Stripe connection disconnected while a sync pass is in flight stays disconnected with no next_sync_at
    and no spurious sync_failed event, whether the pass finishes cleanly, hits an API error, or calls _failed."""
    fake = FakeStripe()
    cid = connect_stripe(books, fake)
    real_balance = fake.balance
    disconnected = False

    def disconnect_mid_sync():
        nonlocal disconnected
        if not disconnected:
            disconnected = True
            with books.transaction() as c:
                assert act(c, OWNER, "connection_disconnect", {"connection_id": cid}).status == "committed"
        if fail_read:
            return Answer(500, {"error": {"message": "stripe down"}})
        return real_balance()

    fake.balance = disconnect_mid_sync  # type: ignore[method-assign]
    assert stripe_sync.connection(books, None, cid, make=lambda _t: fake, at=AT) == "gone"
    with books.read() as c:
        row = c.execute("SELECT status, next_sync_at FROM fin_connections WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("disconnected", None)
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name='finance.sync.failed' AND subject=?", (cid,)
            ).fetchone()[0]
            == 0
        )
    stripe_sync._failed(books, cid, "late failure", STALE_AT, "active")
    with books.read() as c:
        row = c.execute("SELECT status, next_sync_at FROM fin_connections WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("disconnected", None)
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name='finance.sync.failed' AND subject=?", (cid,)
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize("deposit_first", [False, True])
def test_an_instant_payout_puts_what_the_bank_gets_in_transit_and_its_fee_to_fees(books, deposit_first):
    """An instant payout's balance transaction moves its gross plus Stripe's fee out of the balance; the bank gets the
    gross. The gross is in transit and clears the smaller deposit; the fee is a payment processing fee."""
    connect(books, FakeMercury())
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 110_000, 0, "Acme Buyer")
    stripe.add("payout", -100_000, 1_500)  # net -101,500: what left the balance
    if deposit_first:
        deposit(books, 100_000, "pay-instant")
        stripe_pass(books, stripe)
    else:
        stripe_pass(books, stripe)
        deposit(books, 100_000, "pay-instant")
    with books.read() as c:
        assert _named_sum(c, "Stripe payouts in transit") == 0
        assert (_sum(c, "1050"), _sum(c, _bank_code(c)), _sum(c, "6200")) == (8_500, 100_000, 1_500)
        assert _entries(c, "stripe:clear:") == 1
        assert _every_entry_balances(c)


def test_a_failed_instant_payout_returns_its_gross_to_transit_and_its_fee_off_fees(books):
    """Stripe returns a failed instant payout's gross and fee in one balance transaction: transit gives back the gross
    it holds and the fee is no longer an expense."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 110_000, 0, "Acme Buyer")
    stripe.add("payout", -100_000, 1_500)
    stripe.add("payout_failure", 101_500, link="po_txn_0002")
    stripe_pass(books, stripe)
    with books.read() as c:
        assert (_sum(c, "1050"), _named_sum(c, "Stripe payouts in transit"), _sum(c, "6200")) == (110_000, 0, 0)
        assert _every_entry_balances(c)


def test_a_stripe_sale_never_settles_an_invoice_at_its_net_because_bank_matching_does_not_see_it(books):
    """A $100 sale with a $3 fee and an open invoice of its net, $97, from the customer the charge names. A Stripe sale
    matches its gross only, so no invoice of the net is paid and the invoice stays owed."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    iid = _invoice(books, _customer(books, "Acme Retail"), 9_700)
    stripe.add("charge", 10_000, 300, "Acme Retail")
    stripe_pass(books, stripe)
    assert _invoice_row(books, iid) == (0, "sent")
    with books.read() as c:
        assert _every_entry_balances(c)


def test_feed_paid_refuses_a_stripe_row_rather_than_settling_it_at_its_net(books):
    """feed_paid is the bank-row path. A Stripe row handed to it is refused before anything settles."""
    stripe = FakeStripe()
    connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 300, "Acme Retail")
    stripe_pass(books, stripe)
    with books.transaction() as c:
        row = _feed(c, "txn_0001")
        with pytest.raises(FinanceError) as refused:
            documents.feed_paid(load(c, AT), row, "invoice", {"id": "inv_none", "customer_id": ""}, "entry_none")
        assert refused.value.code == "invalid"
    with books.read() as c:
        assert _sum(c, "1200") == 0


def test_reconnecting_the_same_stripe_account_reuses_its_money_account(books):
    stripe = FakeStripe()
    cid = connect_stripe(books, stripe)
    stripe.add("charge", 10_000, 320, "Acme Buyer")
    stripe_pass(books, stripe)
    with books.transaction() as c:
        assert act(c, OWNER, "connection_disconnect", {"connection_id": cid}).status == "committed"
    connect_stripe(books, stripe)
    stripe_pass(books, stripe, "2026-10-15T13:00:00.000000Z")
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_money_accounts WHERE provider='stripe'").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM fin_feed_txns").fetchone()[0] == 1
        assert (_sum(c, "4000"), _sum(c, "1050")) == (-10_000, 9_680)
        assert _every_entry_balances(c)
