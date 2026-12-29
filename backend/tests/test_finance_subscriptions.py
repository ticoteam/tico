"""Subscriptions (subscriptions.py, step 6): the repeats the daily look finds (pure, then from the books), the Watch findings
on confirmed rows (a cancelled one's charges are checked like any charge, an ignored one's raise nothing), a cancelled
repeat charged again (suggested again when the system cancelled it, left cancelled when a person did), confirm and undo by
the owner and the Bookkeeper, the cancel after missed periods, and the reads (report, metric, search, briefing) with who
sees each subscription, including through the attribution of its latest charge."""

import sqlite3
from datetime import date
from typing import Any

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as RD
from backend.modules.finance.finance import subscriptions as SUB
from backend.modules.finance.finance.core import watch as W
from backend.modules.finance.finance.store import ledger as SL
from backend.modules.finance.finance.store import subscriptions as SS
from backend.store import Store
from backend.tests.helpers.finance_fixtures import AT, OWNER, account, act, books, finance_template, store  # noqa: F401
from backend.tests.helpers.finance_watch import PRIOR_MONTHS, WATCH_AT, _bot_card_charges

TODAY = date(2026, 11, 1)
MONTHLY = ("2026-08-05", "2026-09-05", "2026-10-05")
LAPSED_AT = "2027-01-06T00:00:00.000000Z"  # two monthly periods past the November charge the repeat was due


def charge(i: str, payee: str, amount: int, day: str, card: str = "", shown: str = "") -> W.Charge:
    return W.Charge(id=i, payee=payee, amount=amount, day=date.fromisoformat(day), shown=shown, card=card)


def rows_of(c: sqlite3.Connection) -> list[dict[str, Any]]:
    book = SL.book(c)
    assert book is not None
    return [dict(r) for r in SS.book_rows(c, book.id)]


def only_row(c: sqlite3.Connection) -> dict[str, Any]:
    found = rows_of(c)
    assert len(found) == 1, found
    return found[0]


def _card_charge(c: sqlite3.Connection, card: str, day: str, amount: int) -> str:
    """One more posted charge on a card _bot_card_charges made (a bank feed row for it). Its id: the Watch charge id."""
    book = SL.book(c)
    assert book is not None
    money = str(c.execute("SELECT money_account_id FROM fin_cards WHERE id=?", (card,)).fetchone()[0])
    row_id = SL.new_id()
    c.execute(
        "INSERT INTO fin_feed_txns(id, money_account_id, provider_id, txn_date, amount, currency, counterparty, "
        "status, created_at, created_by, card_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (row_id, money, f"txn-{row_id[:8]}", day, -amount, book.base_currency, "ACME CLOUD", "new", AT, OWNER, card),
    )
    return row_id


def test_three_monthly_charges_on_about_the_same_day_at_similar_amounts_are_one_monthly_repeat():
    found = SUB.find(
        [
            charge("1", "figma", 1_500, "2026-08-05", card="card_a"),
            charge("2", "figma", 1_500, "2026-09-06", card="card_a"),
            charge("3", "figma", 1_650, "2026-10-05", card="card_a"),
        ],
        TODAY,
    )
    assert [(f.vendor, f.cadence) for f in found] == [("figma", "monthly")]
    assert found[0].last.id == "3" and found[0].first_on == date(2026, 8, 5)


def test_two_monthly_charges_are_not_yet_a_repeat_and_amounts_a_quarter_apart_are_not_one_either():
    assert (
        SUB.find(
            [
                charge("1", "figma", 1_500, "2026-09-05", card="card_a"),
                charge("2", "figma", 1_500, "2026-10-05", card="card_a"),
            ],
            TODAY,
        )
        == []
    )
    assert (
        SUB.find(
            [
                charge("1", "figma", 1_500, "2026-08-05", card="card_a"),
                charge("2", "figma", 1_500, "2026-09-05", card="card_a"),
                charge("3", "figma", 2_000, "2026-10-05", card="card_a"),
            ],
            TODAY,
        )
        == []
    )


def test_the_same_vendor_on_two_cards_is_two_repeats_and_similar_names_stay_apart():
    two_cards = [
        charge(f"{card}{i}", "figma", 1_500, day, card=card)
        for card in ("card_a", "card_b")
        for i, day in enumerate(MONTHLY)
    ]
    assert sorted(f.last.card for f in SUB.find(two_cards, TODAY)) == ["card_a", "card_b"]
    similar = [charge(f"a{i}", "figma", 1_500, day, card="card_a") for i, day in enumerate(MONTHLY)]
    similar += [charge(f"b{i}", "figma design", 1_500, day, card="card_a") for i, day in enumerate(MONTHLY[:2])]
    assert [(f.vendor, f.cadence) for f in SUB.find(similar, TODAY)] == [("figma", "monthly")]


def test_two_charges_a_year_apart_are_an_annual_repeat_and_fourteen_months_apart_are_not():
    year = [
        charge("1", "adobe", 12_000, "2024-10-03", card="card_a"),
        charge("2", "adobe", 12_000, "2025-10-04", card="card_a"),
    ]
    assert [f.cadence for f in SUB.find(year, date(2025, 11, 1))] == ["annual"]
    gap = [
        charge("1", "adobe", 12_000, "2024-08-03", card="card_a"),
        charge("2", "adobe", 12_000, "2025-10-04", card="card_a"),
    ]
    assert SUB.find(gap, date(2025, 11, 1)) == []


ACTIVE_FIGMA = [{"vendor_key": "figma", "source_key": "card_a", "status": "active", "amount": 1_500}]


def test_a_cancelled_subscription_is_checked_like_any_charge_and_an_ignored_one_is_not():
    risen = [
        charge("1", "figma", 5_000, "2026-08-05", card="card_a"),
        charge("2", "figma", 5_000, "2026-09-05", card="card_a"),
        charge("3", "figma", 6_000, "2026-10-05", card="card_a"),
    ]
    cancelled = [{**ACTIVE_FIGMA[0], "status": "cancelled"}]
    ignored = [{**ACTIVE_FIGMA[0], "status": "ignored"}]
    assert [f["key"] for f in SUB.price_findings(risen, cancelled)] == ["price_increase:3"]
    assert SUB.price_findings(risen, ignored) == []


def test_an_ignored_subscription_on_an_idle_card_raises_no_unused_finding_but_a_cancelled_one_does():
    def on(i: str, day: str) -> W.Charge:
        return W.Charge(
            id=i, payee="acme cloud", amount=4_900, day=date.fromisoformat(day), shown="ACME CLOUD", card="card_a"
        )

    months = [on("8", "2026-08-05"), on("9", "2026-09-05"), on("10", "2026-10-05")]
    idle = {"card_a": "archived-bot"}
    ignored = [{"vendor_key": "acme cloud", "source_key": "card_a", "status": "ignored", "amount": 4_900}]
    cancelled = [{**ignored[0], "status": "cancelled"}]
    assert SUB.unused_findings(months, ignored, idle, TODAY) == []
    assert [f["key"] for f in SUB.unused_findings(months, cancelled, idle, TODAY)] == [
        "unused_subscription:card_a:acme cloud"
    ]
    assert [f["key"] for f in SUB.unused_findings(months, [], idle, TODAY)] == ["unused_subscription:card_a:acme cloud"]


def test_the_daily_look_suggests_a_monthly_card_repeat_once_and_refreshes_it_without_a_second_row(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        first = SUB.detect(c, WATCH_AT)
        second = SUB.detect(c, WATCH_AT)
        row = only_row(c)
    assert first == {"found": 1, "new": 1, "cancelled": 0}
    assert second == {"found": 1, "new": 0, "cancelled": 0}
    assert (row["vendor_key"], row["source_key"], row["cadence"], row["status"]) == (
        "acme cloud",
        "card_coder",
        "monthly",
        "suggested",
    )
    assert (row["amount"], row["first_charge_on"], row["next_charge_on"]) == (4_900, "2026-08-05", "2026-11-05")


def test_a_bot_without_the_book_right_cannot_confirm_a_suggestion(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        sid = str(only_row(c)["id"])
        res = act(c, "bot:coder", "subscription_confirm", {"subscription_id": sid, "status": "active"}, at=WATCH_AT)
    assert res.status != "committed", res
    with books.read() as c:
        assert only_row(c)["status"] == "suggested"


def test_the_bookkeeper_confirms_with_its_book_right_and_the_owner_can_undo_it(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        sid = str(only_row(c)["id"])
        FA.grant_defaults(c, "bot:finance-owner", at=AT)
        done = act(
            c,
            "bot:finance-owner",
            "subscription_confirm",
            {"subscription_id": sid, "status": "active", "amount": 5_200},
            at=WATCH_AT,
        )
        assert done.status == "committed", done
        active = only_row(c)
        assert (active["status"], active["amount"], active["confirmed_by"]) == ("active", 5_200, "bot:finance-owner")
        undone = act(c, OWNER, "subscription_undo", {"subscription_id": sid}, at=WATCH_AT)
        assert undone.status == "committed", undone
        back = only_row(c)
        assert (back["status"], back["amount"]) == ("suggested", 4_900)
        again = act(c, OWNER, "subscription_undo", {"subscription_id": sid}, at=WATCH_AT)
        assert again.status != "committed", again


def test_a_repeat_with_no_charge_for_two_periods_is_cancelled_by_the_daily_look(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        assert SUB.detect(c, "2027-01-04T00:00:00.000000Z")["cancelled"] == 0
        assert SUB.detect(c, LAPSED_AT) == {"found": 0, "new": 0, "cancelled": 1}
        assert only_row(c)["status"] == "cancelled"


def test_a_bookkeeper_confirmed_repeat_that_lapses_then_charges_again_is_suggested_not_left_cancelled(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        sid = str(only_row(c)["id"])
        FA.grant_defaults(c, "bot:finance-owner", at=AT)
        kept = act(
            c, "bot:finance-owner", "subscription_confirm", {"subscription_id": sid, "status": "active"}, at=WATCH_AT
        )
        assert kept.status == "committed", kept
        assert SUB.detect(c, LAPSED_AT)["cancelled"] == 1
        lapsed = only_row(c)
        assert (lapsed["status"], lapsed["confirmed_by"]) == (
            "cancelled",
            None,
        )  # an automatic cancel clears the confirmation
        _card_charge(c, "card_coder", "2027-01-05", 4_900)
        SUB.detect(c, LAPSED_AT)
        assert only_row(c)["status"] == "suggested"


def test_a_person_cancelled_repeat_that_is_charged_again_stays_cancelled(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        sid = str(only_row(c)["id"])
        ended = act(
            c,
            OWNER,
            "subscription_confirm",
            {"subscription_id": sid, "status": "cancelled"},
            at="2026-10-20T00:00:00.000000Z",
        )
        assert ended.status == "committed", ended
        _card_charge(c, "card_coder", "2026-10-25", 4_900)
        SUB.detect(c, WATCH_AT)
        assert only_row(c)["status"] == "cancelled"


def test_a_cancelled_subscription_charged_thirty_percent_more_is_a_price_increase_on_watch(books: Store):
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        sid = str(only_row(c)["id"])
        ended = act(
            c,
            OWNER,
            "subscription_confirm",
            {"subscription_id": sid, "status": "cancelled"},
            at="2026-10-20T00:00:00.000000Z",
        )
        assert ended.status == "committed", ended
        late = _card_charge(c, "card_coder", "2026-10-25", 6_370)  # 30% above the 49.00 it was
        found = [f for f in RD.watch_findings(c, OWNER, WATCH_AT) if f["kind"] == "price_increase"]
    assert [f["key"] for f in found] == [f"price_increase:{late}"], found
    assert found[0]["label"].endswith(": 63.70 now, 49.00 before"), found


def _two_subscriptions(books: Store) -> None:
    """Coder's card: 49.00 a month, confirmed active. Seller's card: 30.00 a month, cancelled on Oct 20."""
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        _bot_card_charges(c, "seller", "card_seller", PRIOR_MONTHS, amount=3_000)
        SUB.detect(c, WATCH_AT)
        by_card = {str(r["source_key"]): str(r["id"]) for r in rows_of(c)}
        kept = act(
            c,
            OWNER,
            "subscription_confirm",
            {"subscription_id": by_card["card_coder"], "status": "active"},
            at=WATCH_AT,
        )
        ended = act(
            c,
            OWNER,
            "subscription_confirm",
            {"subscription_id": by_card["card_seller"], "status": "cancelled"},
            at="2026-10-20T00:00:00.000000Z",
        )
        assert (kept.status, ended.status) == ("committed", "committed"), (kept, ended)


def test_the_subscriptions_report_counts_the_rows_and_lists_the_renewals_within_thirty_days(books: Store):
    _two_subscriptions(books)
    with books.read() as c:
        report = RD.report(c, OWNER, "subscriptions", at=WATCH_AT)
    assert (report["count"], report["monthly_total"]) == (2, 4_900)
    assert [(r["status"], r["next_charge_on"]) for r in report["renewals_30d"]] == [("active", "2026-11-05")]


def test_the_monthly_subscriptions_metric_is_the_active_total_the_owner_sees(books: Store):
    _two_subscriptions(books)
    with books.read() as c:
        owner = RD.metric(c, OWNER, "subscriptions_monthly", at=WATCH_AT)
    assert (owner["amount"], owner["count"], owner["unit"]) == (4_900, 1, "minor")


def test_the_owner_sees_every_subscription_and_a_coder_bot_with_no_attribution_sees_none(books: Store):
    _two_subscriptions(books)
    with books.read() as c:
        assert len(SUB.read(c, OWNER, at=WATCH_AT)["rows"]) == 2
        assert SUB.read(c, "bot:coder", at=WATCH_AT)["rows"] == []


def _expense_line_of(c: sqlite3.Connection, feed_id: str) -> str:
    """The expense line a posted bank row made."""
    return str(
        c.execute(
            "SELECT l.id FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id "
            "JOIN fin_feed_txns f ON f.entry_id=l.entry_id WHERE f.id=? AND a.type='expense'",
            (feed_id,),
        ).fetchone()[0]
    )


def test_the_attribution_of_the_latest_charge_decides_who_sees_a_subscription(books: Store):
    """The coder bot's card repeat: its latest charge is posted and attributed. Cara, who the bot reports to, sees it
    through the bot's manager; Eve, a member of web (the bot's team), sees it once the charge is attributed to web; the
    seller bot, of sales, never does."""
    with books.transaction() as c:
        _bot_card_charges(c, "coder", "card_coder", PRIOR_MONTHS)
        SUB.detect(c, WATCH_AT)
        latest = str(
            c.execute("SELECT id FROM fin_feed_txns WHERE card_id='card_coder' ORDER BY txn_date DESC").fetchone()[0]
        )
        posted = act(c, OWNER, "categorize", {"feed_id": latest, "account_id": account(c, "6100")}, at=WATCH_AT)
        assert posted.status == "committed", posted.reason
        line = _expense_line_of(c, latest)

        def seen(who: str) -> list[dict[str, Any]]:
            return SUB.read(c, who, at=WATCH_AT)["rows"]

        to_bot = {"teammate": "bot:coder", "share_bps": 10_000}
        assert act(c, OWNER, "attribute", {"line_id": line, "splits": [to_bot]}, at=WATCH_AT).status == "committed"
        assert [r["attribution"] for r in seen("human:cara")] == [[{"to": "bot:coder", "share": 100.0}]]
        assert seen("bot:seller") == []

        to_team = {"team": "web", "share_bps": 10_000}
        assert act(c, OWNER, "attribute", {"line_id": line, "splits": [to_team]}, at=WATCH_AT).status == "committed"
        assert [r["attribution"] for r in seen("human:eve")] == [[{"to": "web", "share": 100.0}]]
        assert seen("bot:seller") == []


def test_a_repeat_charge_within_three_days_is_a_possible_duplicate_and_a_week_apart_is_not():
    found = W.duplicate_charges(
        [
            charge("a", "acme", 1_200, "2026-10-01"),
            charge("b", "acme", 1_200, "2026-10-03"),
            charge("c", "acme", 1_200, "2026-10-20"),
            charge("d", "acme", 900, "2026-10-02"),
        ]
    )
    assert [f["key"] for f in found] == ["duplicate_charge:b"]


def test_a_recurring_charge_that_rises_ten_percent_and_ten_dollars_is_a_price_increase():
    rows = [
        charge("1", "cloudco", 5_000, "2026-08-01"),
        charge("2", "cloudco", 5_000, "2026-09-01"),
        charge("3", "cloudco", 6_000, "2026-10-01"),
    ]
    assert [f["key"] for f in W.price_increases(rows)] == ["price_increase:3"]
    assert W.price_increases(rows[:2]) == []
    # The two charges before the latest must be the same amount: a charge that already moved is not a recurring one.
    assert (
        W.price_increases(
            [
                charge("1", "x", 5_000, "2026-08-01"),
                charge("2", "x", 5_900, "2026-09-01"),
                charge("3", "x", 6_000, "2026-10-01"),
            ]
        )
        == []
    )


def test_a_monthly_charge_on_an_idle_bots_card_for_three_months_is_an_unused_subscription():
    def on(i: str, day: str) -> W.Charge:
        return W.Charge(
            id=i, payee="acme cloud", amount=4_900, day=date.fromisoformat(day), shown="ACME CLOUD", card="card_a"
        )

    months = [on("8", "2026-08-05"), on("9", "2026-09-05"), on("10", "2026-10-05")]
    idle = {"card_a": "archived-bot"}
    found = W.unused_subscriptions(months, idle, date(2026, 11, 1))
    assert [f["key"] for f in found] == ["unused_subscription:card_a:acme cloud"]
    assert found[0]["label"].startswith("ACME CLOUD: 49.00 a month on the card of archived-bot")
    assert W.unused_subscriptions(months[:2], idle, date(2026, 11, 1)) == []  # two months is not three
    assert W.unused_subscriptions([months[0], months[2]], idle, date(2026, 11, 1)) == []  # a gap month
    assert W.unused_subscriptions(months, {}, date(2026, 11, 1)) == []  # the bot is not idle
    assert W.unused_subscriptions(months, idle, date(2026, 10, 15)) == []  # October is still open
