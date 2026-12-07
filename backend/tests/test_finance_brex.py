"""Brex in the books (spec §9): the card and cash accounts, a card charge, refund, chargeback and reward as card rows, a
card purchase on its card's line and expense line, a card payment paired with the bank's debit whichever arrives first
(or the bank side alone), a cash row's sign checked against the balance (agrees, inverted, fits neither way), a book
transfer between two of the company's accounts as one transfer (or noted while it waits for its other side), a repeated
read that changes nothing, a changed row restated, the backfill across passes with its bracketed opening balance (a row
posted mid-backfill, a bracket read again, a bracket that gives up), the same books whatever order Brex lists rows in,
history_from (the catch-up never reads before it), an unknown card type posted with Brex's sign and noted, a mapped card
that stops being live skipped and noted, a row with no amount skipped and noted, the refusals (a token Brex refuses, a
token that is not an admin, a second live card account, a row in another currency), a Brex card read-only in Finance, the
probe's budget, a 429 waited out, a redirect never followed, and the connections route. Runs on an in-memory fake of
Brex's account and transaction reads; nothing is sent anywhere."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from backend.modules.finance.finance import brex, brex_sync, cards, sync, tab
from backend.modules.finance.finance.core.errors import FinanceError
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.mercury import Answer
from backend.modules.finance.finance.store import banking as store_banking
from backend.tests.helpers.api import headers
from backend.tests.helpers.finance_banking import _txn
from backend.tests.helpers.finance_fixtures import AT, OWNER, FakeMercury, account, act, books, finance_template, store
from backend.tests.helpers.finance_fixtures import connect as connect_mercury

from backend.tests.helpers.finance_brex import (
    CARD,
    CASH,
    CASH_TWO,
    FakeBrex,
    LATER,
    ORDERS,
    brex_pass,
    card_txn,
    cash_account,
    cash_txn,
    connect_brex,
    money,
)


def _add(fake: FakeBrex, side: tuple[str, dict[str, Any]]) -> None:
    kind, row = side
    (fake.card_txns if kind == "card" else fake.cash_txns[CASH]).append(row)


def _feed(c: Any, provider_id: str) -> Any:
    return c.execute("SELECT * FROM fin_feed_txns WHERE provider_id=?", (provider_id,)).fetchone()


def _count(c: Any, sql: str) -> int:
    return int(c.execute(sql).fetchone()[0])


def _sum(c: Any, code: str) -> int:
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount),0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE a.code=?",
            (code,),
        ).fetchone()[0]
    )


def _every_entry_balances(c: Any) -> bool:
    return int(c.execute("SELECT COALESCE(SUM(amount),0) FROM fin_lines").fetchone()[0]) == 0


def _code(c: Any, kind: str) -> str:
    return str(
        c.execute(
            "SELECT a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id "
            "WHERE m.provider='brex' AND m.kind=? ORDER BY m.created_at LIMIT 1",
            (kind,),
        ).fetchone()[0]
    )


def _card_line_is_its_posted_rows(c: Any) -> bool:
    """A money account's GL line carries each posted feed row's amount: the card's line is the sum of its posted rows."""
    money = c.execute("SELECT id FROM fin_money_accounts WHERE provider='brex' AND kind='card_program'").fetchone()
    posted = int(
        c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM fin_feed_txns WHERE money_account_id=? AND entry_id IS NOT NULL",
            (str(money[0]),),
        ).fetchone()[0]
    )
    return _sum(c, _code(c, "card_program")) == posted


def _bank_ties(c: Any) -> bool:
    """The Brex bank line is the balance Brex reports less the rows not yet posted: the opening carries the rest."""
    money = c.execute(
        "SELECT id, balance FROM fin_money_accounts WHERE provider='brex' AND kind='bank' ORDER BY created_at LIMIT 1"
    ).fetchone()
    unposted = int(
        c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM fin_feed_txns WHERE money_account_id=? AND entry_id IS NULL",
            (str(money[0]),),
        ).fetchone()[0]
    )
    return _sum(c, _code(c, "bank")) == int(money[1]) - unposted


def _settings(c: Any) -> dict[str, Any]:
    return json.loads(c.execute("SELECT settings FROM fin_connections WHERE provider='brex'").fetchone()[0])


def _last_error(c: Any) -> tuple[str, str]:
    row = c.execute("SELECT status, last_error FROM fin_connections WHERE provider='brex'").fetchone()
    return str(row[0]), str(row[1] or "")


def test_the_probe_lists_the_live_accounts_and_keeps_only_the_last_four_digits():
    fake = FakeBrex()
    fake.cash.append(cash_account(CASH_TWO, number="987654321098", status="CLOSED"))
    found, why = brex_sync.probe(fake)  # type: ignore[arg-type]
    assert not why, why
    assert [r["id"] for r in found["card"]] == [CARD]
    assert [r["id"] for r in found["cash"]] == [CASH]
    assert found["cash"][0]["last4"] == "9012"
    assert "123456789012" not in json.dumps(found) and "987654321098" not in json.dumps(found)


@pytest.mark.parametrize("sign", [-1, 1])
def test_a_card_purchase_is_a_charge_on_the_card_whichever_sign_brex_sends(books, sign):
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns.append(card_txn("ctx_1", "PURCHASE", sign * 1_200))
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        row = _feed(c, "ctx_1")
        assert (int(row["amount"]), row["kind"], row["counterparty"]) == (-1_200, "PURCHASE", "BLUE BOTTLE")
        assert _card_line_is_its_posted_rows(c)
        assert _every_entry_balances(c)


def test_a_refund_a_chargeback_and_a_reward_are_money_back_on_the_card(books):
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns += [
        card_txn("ctx_refund", "REFUND", -300),
        card_txn("ctx_cb", "CHARGEBACK", 200),
        card_txn("ctx_rew", "REWARDS_CREDIT", 50),
    ]
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        assert [int(_feed(c, p)["amount"]) for p in ("ctx_refund", "ctx_cb", "ctx_rew")] == [300, 200, 50]
        assert _card_line_is_its_posted_rows(c)
        assert _every_entry_balances(c)


@pytest.mark.parametrize("bank_first", [True, False])
def test_a_card_payment_is_one_transfer_from_the_bank_to_the_card_whichever_row_arrives_first(books, bank_first):
    fake = FakeBrex()
    connect_brex(books, fake)
    assert brex_pass(books, fake, AT) == "ok"
    bank = ("cash", cash_txn("cash_pay", "CARD_COLLECTION", -50_000))
    card = ("card", card_txn("ctx_pay", "COLLECTION", 50_000))
    first, second = (bank, card) if bank_first else (card, bank)
    _add(fake, first)
    assert brex_pass(books, fake, LATER[0]) == "ok"
    _add(fake, second)
    assert brex_pass(books, fake, LATER[1]) == "ok"
    with books.read() as c:
        assert _feed(c, "cash_pay")["entry_id"] is not None and _feed(c, "ctx_pay")["entry_id"] is not None
        assert _sum(c, _code(c, "card_program")) == 50_000
        assert _sum(c, _code(c, "bank")) == -50_000
        assert _sum(c, "6900") == 0  # no expense for the payment: it moved money between the two lines
        assert _every_entry_balances(c)


def test_a_repeated_read_changes_nothing_and_a_changed_transaction_restates_its_row(books):
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns.append(card_txn("ctx_1", "PURCHASE", -1_200))
    fake.cash_txns[CASH].append(cash_txn("cash_1", "PAYMENT", -4_000))
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        before = (
            _count(c, "SELECT COUNT(*) FROM fin_feed_txns"),
            _count(c, "SELECT COUNT(*) FROM fin_entries"),
            _sum(c, _code(c, "card_program")),
        )
    for at in LATER[:2]:
        assert brex_pass(books, fake, at) == "ok"
    with books.read() as c:
        after = (
            _count(c, "SELECT COUNT(*) FROM fin_feed_txns"),
            _count(c, "SELECT COUNT(*) FROM fin_entries"),
            _sum(c, _code(c, "card_program")),
        )
    assert after == before
    fake.card_txns[0]["amount"] = money(-1_500)
    assert brex_pass(books, fake, LATER[2]) == "ok"
    with books.read() as c:
        row = _feed(c, "ctx_1")
        assert (int(row["amount"]), int(row["version"])) == (-1_500, 1)
        assert _card_line_is_its_posted_rows(c)
        assert _every_entry_balances(c)


def test_the_backfill_walks_pages_across_passes_and_the_opening_carries_every_row(books, monkeypatch):
    monkeypatch.setattr(brex_sync, "BACKFILL_PAGES", 1)
    fake = FakeBrex(page=2)
    amounts = [-1_000, 2_000, -3_000, 4_000, -5_000]
    waiting = sum(a for a in amounts if a > 0)  # the credits wait for a category, so the bank line is short by them
    fake.cash_txns[CASH] = [cash_txn(f"cash_{i}", "PAYMENT", amt) for i, amt in enumerate(amounts)]
    fake.cash[0]["current_balance"] = money(100_000 + sum(amounts))  # the balance now: the opening plus every row
    fake.cash[0]["available_balance"] = money(100_000 + sum(amounts))
    connect_brex(books, fake)
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        assert _settings(c)["backfilled"] is False  # two of its three pages are still to read
    for at in LATER:
        brex_pass(books, fake, at)
        with books.read() as c:
            if _settings(c)["backfilled"]:
                break
    with books.read() as c:
        settings = _settings(c)
        assert settings["backfilled"] is True and "cursors" not in settings and "walked" not in settings
        assert _count(c, "SELECT COUNT(*) FROM fin_feed_txns") == len(amounts)
        # The opening is the balance less every row the balance holds; the debits post, the credits wait for a category.
        assert _count(c, "SELECT COUNT(*) FROM fin_feed_txns WHERE amount > 0 AND entry_id IS NULL") == 2
        assert _sum(c, _code(c, "bank")) == 100_000 + sum(amounts) - waiting
        money_id = str(
            c.execute("SELECT id FROM fin_money_accounts WHERE provider='brex' AND kind='bank'").fetchone()[0]
        )
        assert store_banking.opening_entry(c, load(c, AT).book.id, money_id) is not None
        assert _every_entry_balances(c)
    assert brex_pass(books, fake, "2026-10-15T16:00:00.000000Z") == "ok"
    with books.read() as c:
        assert _sum(c, _code(c, "bank")) == 100_000 + sum(amounts) - waiting
        assert _count(c, "SELECT COUNT(*) FROM fin_feed_txns") == len(amounts)


def test_a_row_posted_mid_backfill_is_left_out_of_the_opening_and_comes_in_with_the_catch_up(books, monkeypatch):
    monkeypatch.setattr(brex_sync, "BACKFILL_PAGES", 1)
    fake = FakeBrex(page=2)
    amounts = [-1_000, -2_000, -3_000, -4_000, -5_000]
    fake.cash_txns[CASH] = [cash_txn(f"cash_{i}", "PAYMENT", amt) for i, amt in enumerate(amounts)]
    fake.cash[0]["current_balance"] = money(100_000 + sum(amounts))
    fake.cash[0]["available_balance"] = money(100_000 + sum(amounts))
    connect_brex(books, fake)
    assert brex_pass(books, fake) == "ok"  # the bracket: the balance and the newest page, read together
    fake.cash_txns[CASH].append(cash_txn("cash_late", "PAYMENT", -7_000, day="2026-10-14"))  # posted mid-backfill
    fake.cash[0]["current_balance"] = money(100_000 + sum(amounts) - 7_000)
    fake.cash[0]["available_balance"] = money(100_000 + sum(amounts) - 7_000)
    for at in LATER[:2]:
        assert brex_pass(books, fake, at) == "ok"
    with books.read() as c:
        assert _settings(c)["backfilled"] is True
        assert _feed(c, "cash_late") is None  # newer than the bracket: the backfill's pages never reach it
        assert _sum(c, _code(c, "bank")) == 100_000 + sum(
            amounts
        )  # the opening is the bracketed balance, not a later one
    assert brex_pass(books, fake, LATER[2]) == "ok"  # the catch-up takes it in
    with books.read() as c:
        assert _feed(c, "cash_late")["entry_id"] is not None
        assert _sum(c, _code(c, "bank")) == 100_000 + sum(amounts) - 7_000
        assert _every_entry_balances(c)


def test_the_bracket_reads_again_when_a_row_comes_in_between_its_two_reads(books):
    fake = FakeBrex()
    fake.cash_txns[CASH] = [cash_txn("cash_0", "PAYMENT", -1_000)]
    fake.cash[0]["current_balance"] = money(10_000)
    fake.cash[0]["available_balance"] = money(10_000)
    connect_brex(books, fake)

    def move() -> None:
        """A row posted, and the balance moved with it, after the page was read and before the balance was."""
        fake.cash_txns[CASH].append(cash_txn("cash_late", "PAYMENT", -2_000))
        fake.cash[0]["current_balance"] = money(7_000)
        fake.cash[0]["available_balance"] = money(7_000)

    fake.calls = 0
    fake.hook_at = {2: move}  # this pass reads the account list in balances (1), then the bracket's balance (2)
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        assert _settings(c)["backfilled"] is True
        assert _feed(c, "cash_late") is not None and _feed(c, "cash_0") is not None
        assert (
            _sum(c, _code(c, "bank")) == 7_000
        )  # the opening is the second read's balance: 10,000 less the 3,000 rows
        assert _every_entry_balances(c)


def test_a_book_transfer_between_two_brex_cash_accounts_is_one_transfer_not_an_expense(books):
    fake = FakeBrex()
    fake.cash = [cash_account(CASH), cash_account(CASH_TWO, number="210987654321", name="Savings")]
    fake.cash_txns[CASH_TWO] = []
    connect_brex(books, fake)
    assert brex_pass(books, fake) == "ok"
    fake.cash_txns[CASH].append(cash_txn("book_out", "BOOK_TRANSFER", -5_000, day="2026-10-14"))
    fake.cash_txns[CASH_TWO].append(cash_txn("book_in", "BOOK_TRANSFER", 5_000, day="2026-10-14"))
    assert brex_pass(books, fake, LATER[0]) == "ok"
    with books.read() as c:
        assert _feed(c, "book_out")["entry_id"] is not None and _feed(c, "book_in")["entry_id"] is not None
        assert _sum(c, "6900") == 0  # no expense: the transfer moved money between the two accounts
        assert _every_entry_balances(c)


def _net(handle: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handle)


def test_a_429_is_retried_and_a_redirect_is_never_followed():
    calls: list[str] = []

    def throttled(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, content=b'{"items": [{"id": "card_acc_1"}], "next_cursor": null}')

    got = brex.Brex("tok", base="https://api.brex.com", transport=_net(throttled)).card_accounts()
    assert got.status == 200 and brex.listed(got)[0]["id"] == "card_acc_1"
    assert len(calls) == 2

    redirects: list[str] = []

    def redirected(request: httpx.Request) -> httpx.Response:
        redirects.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example/x"})

    got = brex.Brex("tok", base="https://api.brex.com", transport=_net(redirected)).cash_accounts()
    assert got.status == 302 and redirects == ["https://api.brex.com/v2/accounts/cash?limit=100"]
    assert "redirect" in brex.error_text(got)


def test_a_card_purchase_posts_to_the_card_liability_and_its_expense_line(books):
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns.append(card_txn("ctx_buy", "PURCHASE", -1_200))
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        assert tuple(c.execute("SELECT provider, holder, provider_card_id, status FROM fin_cards").fetchone()) == (
            "brex",
            "",
            "card_1",
            "active",
        )
        assert _feed(c, "ctx_buy")["entry_id"] is not None
        assert _sum(c, _code(c, "card_program")) == -1_200
        assert _sum(c, "6900") == 1_200
        assert _every_entry_balances(c)


def test_a_brex_card_is_read_only_in_finance(books):
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns.append(card_txn("ctx_buy", "PURCHASE", -1_200))
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        card_id = str(c.execute("SELECT id FROM fin_cards WHERE provider='brex'").fetchone()[0])
        with pytest.raises(FinanceError, match="read-only"):
            cards._card(load(c, AT), OWNER, card_id)


def test_a_card_payment_seen_only_on_the_bank_side_goes_to_the_card_and_the_card_side_joins_it(books):
    fake = FakeBrex()
    connect_brex(books, fake)
    assert brex_pass(books, fake, AT) == "ok"
    fake.cash_txns[CASH].append(cash_txn("cash_pay", "CARD_COLLECTION", -50_000))
    fake.cash[0]["current_balance"] = money(-50_000)  # the balance Brex now reports
    fake.cash[0]["available_balance"] = money(-50_000)
    assert brex_pass(books, fake, LATER[0]) == "ok"
    with books.read() as c:
        bank_entry = _feed(c, "cash_pay")["entry_id"]
        assert bank_entry is not None
        assert _sum(c, _code(c, "card_program")) == 50_000
        assert _sum(c, _code(c, "bank")) == -50_000
        assert _sum(c, "6900") == 0  # a payment is never an expense, even with its card side unseen
    fake.card_txns.append(card_txn("ctx_pay", "COLLECTION", 50_000))
    assert brex_pass(books, fake, LATER[1]) == "ok"
    with books.read() as c:
        assert _feed(c, "ctx_pay")["entry_id"] == bank_entry  # the card side joins that entry: no second transfer
        assert _sum(c, _code(c, "card_program")) == 50_000
        assert _sum(c, "6900") == 0
        assert _every_entry_balances(c)


@pytest.mark.parametrize("order", sorted(ORDERS))
def test_the_books_are_the_same_whatever_order_brex_lists_the_rows_in(books, monkeypatch, order):
    monkeypatch.setattr(brex_sync, "BACKFILL_PAGES", 1)
    fake = FakeBrex(page=2)
    fake.order = order
    amounts = [-1_000, 2_000, -3_000, 4_000, -5_000]
    fake.cash_txns[CASH] = [cash_txn(f"cash_{i}", "PAYMENT", amt) for i, amt in enumerate(amounts)]
    fake.cash[0]["current_balance"] = money(100_000 + sum(amounts))
    fake.cash[0]["available_balance"] = money(100_000 + sum(amounts))
    connect_brex(books, fake)
    assert brex_pass(books, fake) == "ok"
    for at in LATER:
        brex_pass(books, fake, at)
        with books.read() as c:
            if _settings(c)["backfilled"]:
                break
    waiting = sum(a for a in amounts if a > 0)  # the credits wait for a category, as in the backfill test
    with books.read() as c:
        assert _settings(c)["backfilled"] is True
        assert _count(c, "SELECT COUNT(*) FROM fin_feed_txns") == len(amounts)
        assert _sum(c, _code(c, "bank")) == 100_000 + sum(amounts) - waiting
        assert _every_entry_balances(c)


def test_a_cash_sign_that_agrees_with_the_balance_is_verified_and_the_rows_post(books):
    fake = FakeBrex()
    connect_brex(books, fake, verified=False)
    assert brex_pass(books, fake, AT) == "ok"  # the backfill: no rows, a balance of 0
    assert brex_pass(books, fake, LATER[0]) == "ok"  # a stable read: the balance is the anchor
    fake.cash_txns[CASH] += [cash_txn("c_out", "PAYMENT", -2_500), cash_txn("c_in", "PAYMENT", 7_000)]
    fake.cash[0]["current_balance"] = money(4_500)  # the rows as Brex signs them: 0 - 2,500 + 7,000
    fake.cash[0]["available_balance"] = money(4_500)
    assert brex_pass(books, fake, LATER[1]) == "ok"
    with books.read() as c:
        settings = _settings(c)
        assert (settings["sign"], settings["flipped"]) == ("verified", False)
        assert "sign_anchor" not in settings and "sign_pending" not in settings
        assert int(_feed(c, "c_out")["amount"]) == -2_500 and _feed(c, "c_out")["entry_id"] is not None
        assert int(_feed(c, "c_in")["amount"]) == 7_000  # a credit waits for its category, as any credit does
        assert _bank_ties(c)
        assert _every_entry_balances(c)


def test_a_cash_sign_that_comes_in_inverted_is_flipped_and_noted_and_the_next_row_follows(books):
    fake = FakeBrex()
    connect_brex(books, fake, verified=False)
    assert brex_pass(books, fake, AT) == "ok"
    assert brex_pass(books, fake, LATER[0]) == "ok"
    fake.cash_txns[CASH] += [cash_txn("c_out", "PAYMENT", -2_500), cash_txn("c_in", "PAYMENT", 7_000)]
    fake.cash[0]["current_balance"] = money(-4_500)  # the balance fell by 4,500: the opposite of the rows' signs
    fake.cash[0]["available_balance"] = money(-4_500)
    assert brex_pass(books, fake, LATER[1]) == "ok"
    with books.read() as c:
        settings = _settings(c)
        assert (settings["sign"], settings["flipped"]) == ("verified", True)
        assert int(_feed(c, "c_out")["amount"]) == 2_500 and int(_feed(c, "c_in")["amount"]) == -7_000
        assert _feed(c, "c_in")["entry_id"] is not None and _feed(c, "c_out")["entry_id"] is None
        assert _bank_ties(c)
        status, error = _last_error(c)
    assert status == "active" and "opposite sign" in error
    fake.cash_txns[CASH].append(cash_txn("c_next", "PAYMENT", -1_000))  # read with the same flip: money in
    fake.cash[0]["current_balance"] = money(-3_500)
    fake.cash[0]["available_balance"] = money(-3_500)
    assert brex_pass(books, fake, LATER[2]) == "ok"
    with books.read() as c:
        assert int(_feed(c, "c_next")["amount"]) == 1_000
        assert _bank_ties(c)
        assert _every_entry_balances(c)


def test_a_cash_sign_that_fits_neither_way_stays_unchecked_and_its_rows_wait(books):
    fake = FakeBrex()
    connect_brex(books, fake, verified=False)
    assert brex_pass(books, fake, AT) == "ok"
    assert brex_pass(books, fake, LATER[0]) == "ok"
    fake.cash_txns[CASH].append(cash_txn("c_out", "PAYMENT", -2_500))
    fake.cash[0]["current_balance"] = money(-1_000)  # moved by neither the row (-2,500) nor its opposite (+2,500)
    fake.cash[0]["available_balance"] = money(-1_000)
    assert brex_pass(books, fake, LATER[1]) == "ok"
    with books.read() as c:
        settings = _settings(c)
        assert settings["sign"] == "unverified" and settings["sign_anchor"] == -1_000
        assert settings["sign_pending"] == 0
        assert _feed(c, "c_out")["entry_id"] is None  # stored, not posted
        assert tab._history("brex", settings) == "checking"


def _mercury_pass(store: Any, fake: Any, at: str = AT) -> None:
    """One pass of the bank worker over the Mercury connection alone, with `fake` as Mercury."""
    with store.read() as c:
        [cid] = [str(r[0]) for r in c.execute("SELECT id FROM fin_connections WHERE provider='mercury'")]
    sync.connection(store, None, cid, make=lambda _t: fake, at=at)  # type: ignore[arg-type]


def _paid_from_mercury(books: Any, *days: str, rule: bool = False) -> tuple[Any, FakeBrex]:
    """Brex and Mercury connected to one book; a Mercury debit of $500 to Brex on each of `days`, taken in first.
    `rule`: a posting rule sends those debits to Software."""
    mercury, fake = FakeMercury(), FakeBrex()
    connect_mercury(books, mercury)
    connect_brex(books, fake)
    if rule:
        with books.transaction() as c:
            done = act(
                c,
                OWNER,
                "rule_create",
                {
                    "kind": "posting",
                    "name": "Card bill",
                    "when": {"counterparty": "Example Card Co"},
                    "outcome": {"outcome": "post", "account_id": account(c, "6100")},
                    "examples": [{"input": {"counterparty": "Example Card Co"}, "expect": "post"}],
                },
            )
            assert done.status == "committed", done
    for n, day in enumerate(days):
        mercury.txns[f"mp-{n}"] = _txn(
            f"mp-{n}", "acct-chk", -500.0, "other", day=day, counterpartyName="Example Card Co"
        )
    _mercury_pass(books, mercury)
    return mercury, fake


def _paired(c: Any, card_id: str, bank_id: str) -> bool:
    card, bank = _feed(c, card_id), _feed(c, bank_id)
    return card["entry_id"] is not None and card["entry_id"] == bank["entry_id"]


def _waiting(c: Any, provider_id: str) -> int:
    fid = str(_feed(c, provider_id)["id"])
    return _count(
        c,
        f"SELECT COUNT(*) FROM fin_events WHERE name='finance.feed.needs_category' AND subject='{fid}' "
        "AND drained_at IS NULL",
    )


@pytest.mark.parametrize("mercury_first", [True, False])
def test_a_brex_card_paid_from_a_mercury_bank_pairs_across_connections_within_a_week(books, mercury_first):
    """The Mercury debit posts six days before the Brex COLLECTION: one transfer from the bank to the card, whichever
    side came in first. A Mercury side on the Other expenses default is taken back; no ask stays open."""
    if mercury_first:
        _mercury, fake = _paid_from_mercury(books, "2026-10-04")
        with books.read() as c:
            assert _sum(c, "6900") == 50_000  # the Mercury side sits on Other expenses for now
        fake.card_txns.append(card_txn("ctx_pay", "COLLECTION", 50_000, day="2026-10-10"))
        assert brex_pass(books, fake, LATER[0]) == "ok"  # the card side waits, then pairs at the end of the pass
    else:
        fake = FakeBrex()
        connect_brex(books, fake)
        fake.card_txns.append(card_txn("ctx_pay", "COLLECTION", 50_000, day="2026-10-10"))
        assert brex_pass(books, fake, LATER[0]) == "ok"
        with books.read() as c:
            assert _feed(c, "ctx_pay")["entry_id"] is None  # no bank side anywhere yet
        mercury = FakeMercury()
        connect_mercury(books, mercury)
        mercury.txns["mp-0"] = _txn("mp-0", "acct-chk", -500.0, "other", day="2026-10-04")
        _mercury_pass(books, mercury)  # the bank side comes second: it posts to Other expenses for now
        assert brex_pass(books, fake, LATER[1]) == "ok"  # the waiting card side pairs on its next pass
    with books.read() as c:
        assert _paired(c, "ctx_pay", "mp-0")
        assert _sum(c, "6900") == 0 and _sum(c, _code(c, "card_program")) == 50_000
        assert _waiting(c, "ctx_pay") == 0 and _waiting(c, "mp-0") == 0
        assert _every_entry_balances(c)


def test_two_mercury_debits_that_could_pay_the_brex_card_pair_neither(books):
    _mercury, fake = _paid_from_mercury(books, "2026-10-06", "2026-10-07")
    fake.card_txns.append(card_txn("ctx_pay", "COLLECTION", 50_000, day="2026-10-10"))
    assert brex_pass(books, fake, LATER[0]) == "ok"
    with books.read() as c:
        assert _feed(c, "ctx_pay")["entry_id"] is None and _sum(c, "6900") == 100_000


@pytest.mark.parametrize("fail_read", [False, True])
def test_disconnected_brex_connection_is_not_resurrected_by_inflight_sync_or_failed(books, fail_read):
    """A Brex connection disconnected while a sync pass is in flight stays disconnected with no next_sync_at
    and no spurious sync_failed event, whether the pass finishes cleanly, hits an API error, or calls _failed."""
    fake = FakeBrex()
    cid = connect_brex(books, fake)
    real_cash = fake.cash_accounts
    disconnected = False

    def disconnect_mid_sync(cursor=None):
        nonlocal disconnected
        if not disconnected:
            disconnected = True
            with books.transaction() as c:
                assert act(c, OWNER, "connection_disconnect", {"connection_id": cid}).status == "committed"
        if fail_read:
            return Answer(500, {"message": "brex down"})
        return real_cash(cursor)

    fake.cash_accounts = disconnect_mid_sync  # type: ignore[method-assign]
    assert brex_sync.connection(books, None, cid, make=lambda _t: fake, at=AT) == "gone"
    with books.read() as c:
        row = c.execute("SELECT status, next_sync_at FROM fin_connections WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("disconnected", None)
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name='finance.sync.failed' AND subject=?", (cid,)
            ).fetchone()[0]
            == 0
        )
    brex_sync._failed(books, cid, "late failure", LATER[0], "active")
    with books.read() as c:
        row = c.execute("SELECT status, next_sync_at FROM fin_connections WHERE id=?", (cid,)).fetchone()
        assert tuple(row) == ("disconnected", None)
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name='finance.sync.failed' AND subject=?", (cid,)
            ).fetchone()[0]
            == 0
        )


def test_a_row_in_another_currency_is_not_posted_and_its_balance_is_not_kept(books):
    fake = FakeBrex()
    fake.cash = [cash_account(CASH, balance=5_000, currency="EUR")]
    fake.cash_txns[CASH] = [cash_txn("cash_eur", "PAYMENT", -700, currency="EUR")]
    connect_brex(books, fake)
    assert brex_pass(books, fake) == "ok"
    with books.read() as c:
        assert _feed(c, "cash_eur") is None
        balance = c.execute("SELECT balance FROM fin_money_accounts WHERE provider='brex' AND kind='bank'").fetchone()[
            0
        ]
        assert balance is None
        status, error = _last_error(c)
    assert status == "active" and "EUR" in error
