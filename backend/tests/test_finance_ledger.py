"""The books: setup, the posting invariants (seeded property test: balanced posts,
unbalanced never do, rollups always equal the lines), immutability and closed periods in the database itself."""

import random
import sqlite3

import pytest

from backend.modules.finance.finance import actions as FA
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
)
from backend.modules.finance.finance import closing as CL
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.store import banking as SK
from pathlib import Path
from backend.modules.finance.finance.core.errors import CONFLICT
from backend.tests.helpers.finance_fixtures import MERCURY, FakeMercury, connect, sync_once
from backend.tests.helpers.finance_oks import give


def _rollups_match_lines(c: sqlite3.Connection) -> None:
    from_lines: dict[tuple[str, str, str, str, str], int] = {}
    tags: dict[str, dict[str, str]] = {}
    for line_id, kind, value in c.execute("SELECT line_id, kind, value FROM fin_line_tags"):
        tags.setdefault(line_id, {})[kind] = value
    for lid, day, acct, vendor, amount in c.execute(
        "SELECT id, entry_date, account_id, contact_id, amount FROM fin_lines"
    ):
        t = tags.get(lid, {})
        key = (day, acct, t.get("team", ""), t.get("teammate", ""), vendor)
        from_lines[key] = from_lines.get(key, 0) + amount
    rolled: dict[tuple[str, str, str, str, str], int] = {}
    for day, acct, team, mate, vendor, amount in c.execute(
        "SELECT day, account_id, team, teammate, vendor, amount FROM fin_rollups"
    ):
        key = (day, acct, team, mate, vendor)
        rolled[key] = rolled.get(key, 0) + amount
    assert {k: v for k, v in rolled.items() if v} == {k: v for k, v in from_lines.items() if v}


def test_setup_is_idempotent_and_leaves_ai_services_without_an_amount(store):
    from backend import usage_limits
    from backend.modules.finance.finance.store import budgets as SB

    with store.transaction() as c:
        usage_limits.save_pool(
            c, usage_limits.COMPANY, {k: (12.3 if k == "monthly_usd" else None) for k in usage_limits.KEYS}, OWNER
        )
        first = FA.setup(c, OWNER, AT)
        again = FA.setup(c, OWNER, AT)
        assert first.created and not again.created and first.accounts == again.accounts
        assert first.budgets == again.budgets and set(first.budgets) == {
            "AI services",
            "CI",
            "Video production",
            "Other expenses",
        }
        assert c.execute("SELECT count(*) FROM fin_periods").fetchone()[0] == 12
        ai = first.budgets["AI services"]
        assert FA.budget_state(c, ai, AT).amount is None
        # An earlier setup's copy of the usage cap (its only version, written with the budget) goes, with its events.
        SB.insert_version(c, ai, "2026-10-01", 1230, "USD", OWNER, AT)
        SB.event(c, "finance.budget.cutoff", ai, "2026-10-01/v1", {}, OWNER, AT)
        FA.setup(c, OWNER, "2026-10-16T09:00:00.000000Z")
        FA.setup(c, OWNER, "2026-10-16T09:00:00.000000Z")
        assert FA.budget_state(c, ai, AT).amount is None
        assert c.execute("SELECT count(*) FROM fin_events WHERE subject=?", (ai,)).fetchone()[0] == 0
        # An amount a person set stays.
        later = "2026-10-16T10:00:00.000000Z"
        assert act(c, OWNER, "budget_update", {"budget_id": ai, "amount": 5_000}, at=later).status == "committed"
        FA.setup(c, OWNER, "2026-10-16T11:00:00.000000Z")
        assert FA.budget_state(c, ai, later).amount == 5_000


def test_setup_keeps_the_amount_of_a_replacement_ai_budget_a_person_made(books):
    with books.transaction() as c:
        ai, later = budget(c, "AI services"), "2026-10-16T10:00:00.000000Z"
        assert act(c, OWNER, "budget_update", {"budget_id": ai, "active": False}, at=later).status == "committed"
        made = act(
            c,
            OWNER,
            "budget_create",
            {"name": "AI spend", "account_id": account(c, "5100"), "amount": 7_000, "at_limit": "decline"},
            at=later,
        )
        assert made.status == "committed", made
        FA.setup(c, OWNER, "2026-10-16T11:00:00.000000Z")
        assert FA.budget_state(c, str(made.result["budget_id"]), later).amount == 7_000  # type: ignore[index]


def test_setup_drops_a_seeded_amount_on_an_ai_budget_switched_off_and_on_again(books):
    from backend.modules.finance.finance.store import budgets as SB

    with books.transaction() as c:
        b1, later = budget(c, "AI services"), "2026-10-16T10:00:00.000000Z"
        SB.insert_version(c, b1, "2026-10-01", 1230, "USD", OWNER, AT)  # an earlier setup's copy of the cap
        assert act(c, OWNER, "budget_update", {"budget_id": b1, "active": False}, at=later).status == "committed"
        made = act(
            c,
            OWNER,
            "budget_create",
            {"name": "AI spend", "account_id": account(c, "5100"), "amount": 7_000, "at_limit": "decline"},
            at=later,
        )
        b2 = str(made.result["budget_id"])  # type: ignore[index]
        assert act(c, OWNER, "budget_update", {"budget_id": b2, "active": False}, at=later).status == "committed"
        assert act(c, OWNER, "budget_update", {"budget_id": b1, "active": True}, at=later).status == "committed"
        FA.setup(c, OWNER, "2026-10-16T11:00:00.000000Z")
        assert FA.budget_state(c, b1, later).amount is None
        assert FA.budget_state(c, b2, later).amount == 7_000


def test_random_entries_post_only_when_balanced_and_rollups_follow(books):
    rng = random.Random(64)
    with books.transaction() as c:
        codes = ["1000", "1100", "2000", "5100", "5200", "6100", "6900", "4000"]
        ids = [account(c, x) for x in codes]
        teams = ["", "web", "eng", "sales"]
        posted = refused = 0
        for n in range(120):
            amounts = [rng.randint(-50_000, 50_000) or 1 for _ in range(rng.randint(1, 5))]
            balanced = rng.random() < 0.7
            amounts.append(-sum(amounts) + (0 if balanced else rng.choice([-1, 1, 7])))
            lines = [
                {"account_id": rng.choice(ids), "amount": a, "tags": {"team": rng.choice(teams)}} for a in amounts if a
            ]
            r = act(c, OWNER, "journal", {"date": f"2026-10-{rng.randint(1, 28):02d}", "memo": f"n{n}", "lines": lines})
            ok = balanced and len(lines) >= 2
            assert (r.status == "committed") == ok, (r, lines)
            posted += ok
            refused += not ok
            if rng.random() < 0.2 and r.status == "committed":
                line_id = str(r.result["line_ids"][0])  # type: ignore[index]
                act(
                    c,
                    OWNER,
                    "categorize",
                    {"lines": [{"line_id": line_id, "tags": {"team": rng.choice(teams[1:])}}], "mode": "replace"},
                )
        assert posted > 50 and refused > 10
        total = c.execute("SELECT COALESCE(SUM(amount), 0) FROM fin_lines").fetchone()[0]
        assert total == 0
        _rollups_match_lines(c)


def test_posted_lines_are_immutable_and_closed_periods_refuse_posts(books):
    with books.transaction() as c:
        r = act(
            c,
            OWNER,
            "journal",
            {
                "date": "2026-09-05",
                "memo": "rent",
                "lines": [
                    {"account_id": account(c, "6900"), "amount": 1000},
                    {"account_id": account(c, "1000"), "amount": -1000},
                ],
            },
        )
        assert r.status == "committed"
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE fin_lines SET amount=5")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("DELETE FROM fin_entries")
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
        late = act(
            c,
            OWNER,
            "journal",
            {
                "date": "2026-09-30",
                "lines": [
                    {"account_id": account(c, "6900"), "amount": 5},
                    {"account_id": account(c, "1000"), "amount": -5},
                ],
            },
        )
        assert (late.status, late.code) == ("failed", "period_closed")
        tag = act(c, OWNER, "categorize", {"lines": [{"line_id": r.result["line_ids"][0], "tags": {"team": "web"}}]})
        assert (tag.status, tag.code) == ("failed", "period_closed")
        with pytest.raises(sqlite3.IntegrityError, match="period closed"):
            entry = c.execute("SELECT * FROM fin_entries LIMIT 1").fetchone()
            c.execute(
                "INSERT INTO fin_entries(id, book_id, entry_date, source, created_at, created_by) "
                "VALUES('x', ?, '2026-09-12', 'manual', ?, 'test')",
                (entry["book_id"], AT),
            )
        refused = act(c, OWNER, "journal", {"reverses": r.result["entry_id"]})
        assert refused.code == "period_closed"
        assert act(c, OWNER, "reopen_period", {"month": "2026-09"}).status == "committed"


def test_reversal_works_after_the_account_is_deactivated(books):
    with books.transaction() as c:
        soft = account(c, "6100")
        r = act(
            c,
            OWNER,
            "journal",
            {
                "date": "2026-10-02",
                "lines": [{"account_id": soft, "amount": 2500}, {"account_id": account(c, "1000"), "amount": -2500}],
            },
        )
        assert act(c, OWNER, "account_update", {"account_id": soft, "active": False}).status == "committed"
        again = act(
            c,
            OWNER,
            "journal",
            {
                "date": "2026-10-03",
                "lines": [{"account_id": soft, "amount": 1}, {"account_id": account(c, "1000"), "amount": -1}],
            },
        )
        assert again.code == "invalid"
        back = act(c, OWNER, "journal", {"reverses": r.result["entry_id"]})
        assert back.status == "committed", back
        assert act(c, OWNER, "journal", {"reverses": r.result["entry_id"]}).code == "conflict"
        assert (
            c.execute("SELECT COALESCE(SUM(amount), 0) FROM fin_lines WHERE account_id=?", (soft,)).fetchone()[0] == 0
        )
        _rollups_match_lines(c)


def test_other_currencies_are_refused_until_fx_is_specified(books):
    with books.transaction() as c:
        r = act(
            c,
            OWNER,
            "journal",
            {
                "date": "2026-10-02",
                "lines": [
                    {"account_id": account(c, "6100"), "currency": "EUR", "original_amount": 100, "fx_rate": "1.1"},
                    {"account_id": account(c, "1000"), "amount": -110},
                ],
            },
        )
        assert (r.status, r.code) == ("failed", "invalid") and "EUR" in r.reason


def test_usage_postings_are_posted_once_per_source(books):
    with books.transaction() as c:
        first = spend(c, "5100", 700, source_id="gw-2026-10-10")
        second = spend(c, "5100", 700, source_id="gw-2026-10-10")
        assert first["posted"] and not second["posted"] and first["entry_id"] == second["entry_id"]
        assert c.execute("SELECT count(*) FROM fin_entries").fetchone()[0] == 1


def test_a_lines_role_is_recorded_where_tico_puts_it_kept_by_its_reversal_and_never_taken_from_a_request(books):
    """A feed row's money line is marked on the line (any position), its reversal keeps the mark, and a journal
    request cannot set one (card use is read from it)."""
    from backend.modules.finance.finance import posting
    from backend.modules.finance.finance.core.ledger import MONEY_ROLE

    with books.transaction() as c:
        lines = [{"account_id": account(c, "1000"), "amount": -700}, {"account_id": account(c, "6100"), "amount": 700}]
        done = posting.post_entry(
            c,
            {"date": "2026-10-03", "source": "card", "source_id": "row-1", "lines": lines},
            at=AT,
            roles={0: MONEY_ROLE},
        )
        back = act(c, OWNER, "journal", {"reverses": done["entry_id"]})
        assert back.status == "committed", back

        def roles(entry_id):
            return [
                tuple(r)
                for r in c.execute("SELECT line_no, role FROM fin_lines WHERE entry_id=? ORDER BY line_no", (entry_id,))
            ]

        assert roles(done["entry_id"]) == roles(back.result["entry_id"]) == [(0, "money"), (1, "")]
        forged = act(c, OWNER, "journal", {"date": "2026-10-04", "lines": [{**lines[0], "role": "money"}, lines[1]]})
        assert forged.status != "committed" and forged.code == "invalid"


SEP = ("2026-09-01", "2026-09-30")


OCT = ("2026-10-01", "2026-10-31")


def _acme(c):
    """September's books, closed, then the Seats account moved from under software to other expenses."""
    act(
        c,
        OWNER,
        "journal",
        {
            "date": "2026-08-31",
            "lines": [
                {"account_id": account(c, "1000"), "amount": 100_000},
                {"account_id": account(c, "3000"), "amount": -100_000},
            ],
        },
    )
    assert (
        act(
            c,
            OWNER,
            "account_create",
            {"code": "6110", "name": "Seats", "type": "expense", "parent_id": account(c, "6100")},
        ).status
        == "committed"
    )
    spend(c, "6100", 800, day="2026-09-05")
    spend(c, "6110", 300, day="2026-09-12")
    spend(c, "5100", 2_000, day="2026-09-20")
    assert (
        act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 1_000, "effective_from": "2026-09-01"},
            at="2026-08-15T12:00:00.000000Z",
        ).status
        == "committed"
    )
    assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"


def _by_code(rows):
    return {str(r["code"]): r for r in rows}


def _book(c) -> str:
    return str(c.execute("SELECT id FROM fin_books").fetchone()[0])


def test_a_closed_month_reads_its_own_tree_after_accounts_move(books):  # noqa: F811
    with books.transaction() as c:
        _acme(c)
        assert (
            act(c, OWNER, "account_update", {"account_id": account(c, "6110"), "parent_id": account(c, "6900")}).status
            == "committed"
        )
        sep = FR.pnl(c, OWNER, *SEP, "month", "accrual", AT)
        rows = _by_code(sep["rows"])
        assert (rows["6100"]["total"], rows["6110"]["total"], rows["5100"]["total"]) == (800, 300, 2_000)
        assert rows["6110"]["parent_id"] == account(c, "6100")  # the tree it closed with, not where it sits now
        assert sep["expense"] == [3_100] and sep["snapshot"] == {"month": "2026-09", "restatements": 0}
        assert FR.pnl(c, OWNER, *SEP, "month", "cash", AT)["expense"] == [3_100]
        software = next(
            r for r in FR.budget_vs_actual(c, OWNER, *SEP, "month", at=AT)["budgets"] if r["name"] == "Software"
        )
        assert (software["budget"], software["actual"]) == ([1_000], [1_100])  # live, seats would be 800
        sheet = FR.balance_sheet(c, OWNER, "2026-09-30", AT)
        assert sheet["totals"] == {"asset": 96_900, "liability": 0, "equity": 96_900}
        assert sheet["snapshot"] == {"month": "2026-09", "restatements": 0}
        assert [r["balance"] for r in sheet["equity"] if r["name"] == "Net income to date"] == [-3_100]
        # October is open: it reads the live tree and its own entries.
        bill = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": str(
                    act(c, OWNER, "contact_create", {"name": "Acme Tools", "kind": "vendor"}).result["contact_id"]
                ),
                "bill_date": "2026-10-03",
                "lines": [{"account_id": account(c, "6100"), "amount": 7_000}],
            },
        )
        assert bill.status == "committed", bill
        assert act(c, OWNER, "bill_approve", {"bill_id": str(bill.result["bill_id"])}).status == "committed"
        spend(c, "5100", 3_100, day="2026-10-10")
        spend(c, "6900", 500, day="2026-10-12")
        octo = FR.pnl(c, OWNER, *OCT, "month", "accrual", AT)
        assert octo["expense"] == [10_600] and octo["net"] == [-10_600] and octo["snapshot"] is None
        assert FR.balance_sheet(c, OWNER, "2026-10-31", AT)["totals"] == {
            "asset": 93_300,
            "liability": 7_000,
            "equity": 86_300,
        }


def test_cash_and_accrual_part_ways_until_the_bill_is_paid(books):  # noqa: F811
    with books.transaction() as c:
        _acme(c)
        vendor = str(act(c, OWNER, "contact_create", {"name": "Acme Tools", "kind": "vendor"}).result["contact_id"])
        bill = str(
            act(
                c,
                OWNER,
                "bill_create",
                {
                    "vendor_id": vendor,
                    "bill_date": "2026-10-03",
                    "lines": [{"account_id": account(c, "6110"), "amount": 7_000}],
                },
            ).result["bill_id"]
        )
        assert act(c, OWNER, "bill_approve", {"bill_id": bill}).status == "committed"
        spend(c, "5100", 3_100, day="2026-10-10")
        spend(c, "6900", 500, day="2026-10-12")
        assert FR.pnl(c, OWNER, *OCT, "month", "accrual", AT)["expense"] == [10_600]
        assert FR.pnl(c, OWNER, *OCT, "month", "cash", AT)["expense"] == [3_600]  # the bill is not paid yet
        done = act(
            c, OWNER, "bill_mark_paid", {"bill_id": bill, "account_id": account(c, "1000"), "date": "2026-10-14"}
        )
        assert done.status == "committed", done
        assert FR.pnl(c, OWNER, *OCT, "month", "cash", AT)["expense"] == [10_600]
        assert FR.balance_sheet(c, OWNER, "2026-10-31", AT)["totals"] == {
            "asset": 86_300,
            "liability": 0,
            "equity": 86_300,
        }


def test_a_restatement_of_a_closed_month_is_flagged_on_its_snapshot(books):  # noqa: F811
    with books.transaction() as c:
        _acme(c)
        assert CL.restate(c, _book(c), "2026-09") == 0  # a month that still matches moved nothing
        c.execute(
            "UPDATE fin_rollups SET amount = amount + 50 WHERE account_id=? AND day=?",
            (account(c, "6100"), "2026-09-05"),
        )
        assert CL.restate(c, _book(c), "2026-09") == 1  # reports the account that moved; writes no flag
        assert FR.pnl(c, OWNER, *SEP, "month", "accrual", AT)["snapshot"] == {"month": "2026-09", "restatements": 0}
        CL.flag(c, _book(c), "2026-09", OWNER, AT, "added")  # the edit that moved it flags the snapshot, once
        sep = FR.pnl(c, OWNER, *SEP, "month", "accrual", AT)
        assert _by_code(sep["rows"])["6100"]["total"] == 850
        assert sep["snapshot"] == {"month": "2026-09", "restatements": 1}


def test_a_window_across_a_closed_month_hides_private_spend_as_that_month_does(books):  # noqa: F811
    # Payroll sits under Other expenses when September closes and moves out of it after. Dan sees the budget but not
    # the payroll detail, so September's payroll stays hidden in the single-month report and in a window over it.
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "account_create",
            {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6900")},
        )
        assert made.status == "committed", made
        assert (
            act(c, OWNER, "private_lines_set", {"account_id": account(c, "6200"), "others_see": "totals"}).status
            == "committed"
        )
        spend(c, "6200", 3_000, day="2026-09-15")
        assert (
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Other", "account_id": account(c, "6900"), "amount": 5_000, "effective_from": "2026-09-01"},
                at="2026-08-15T12:00:00.000000Z",
            ).status
            == "committed"
        )
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
        assert act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "everything"}).status == "committed"
        assert (
            act(c, OWNER, "account_update", {"account_id": account(c, "6200"), "parent_id": account(c, "6000")}).status
            == "committed"
        )

        def other(a, z):
            return next(
                r for r in FR.budget_vs_actual(c, "human:dan", a, z, "month", at=AT)["budgets"] if r["name"] == "Other"
            )["actual"]

        assert other(*SEP) is None
        assert other("2026-09-01", "2026-10-31") is None


def test_a_drill_down_lists_no_entry_its_month_hides_from_the_viewer(books):  # noqa: F811
    # A $123.45 sale sat on seats under other expenses when September closed. Seats then moved under software, where
    # Cara's company-wide grant reaches it. September hides the sale from her, so the drill-down lists nothing.
    both = ("2026-09-01", "2026-10-31")
    with books.transaction() as c:
        assert (
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6110", "name": "Seats", "type": "expense", "parent_id": account(c, "6900")},
            ).status
            == "committed"
        )
        spend(c, "6110", 12_345, day="2026-09-12")
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
        assert (
            act(c, OWNER, "account_update", {"account_id": account(c, "6110"), "parent_id": account(c, "6100")}).status
            == "committed"
        )
        assert (
            act(
                c,
                OWNER,
                "view_grant",
                {
                    "subject_kind": "teammate",
                    "subject": "human:cara",
                    "what": "pnl_lines",
                    "account_ids": [account(c, "6100")],
                    "whose": "company",
                },
            ).status
            == "committed"
        )
        drill = FR.line_detail(c, "human:cara", account(c, "6000"), *both, at=AT)
        assert drill["total"] == 0
        assert drill["entries"] == []


LATER = "2026-10-15T12:30:00.000000Z"


CSV = (Path(__file__).parent / "fixtures" / "finance" / "raw_totals.csv").read_text()


MAPPING = {"Software subscriptions": "6100", "Office rent": "6900", "Sales revenue": "4000", "Cash at bank": "1000"}


def _txn(raw_id: str, amount: float, day: str, counterparty: str):
    return {
        **MERCURY["txn_bank_fee"],
        "id": raw_id,
        "accountId": "acct-chk",
        "amount": amount,
        "kind": "externalTransfer",
        "createdAt": f"{day}T10:00:00Z",
        "postedAt": f"{day}T10:00:00Z",
        "counterpartyName": counterparty,
    }


def _arrives(fake, raw_id: str, amount: float, day: str, counterparty: str = "Globex") -> None:
    fake.txns[raw_id] = _txn(raw_id, amount, day, counterparty)
    fake.events_list.append(
        {
            "id": f"evt-{raw_id}",
            "resourceType": "transaction",
            "resourceId": raw_id,
            "operationType": "create",
            "resourceVersion": 1,
        }
    )


def _reconciled_through_september(c) -> None:
    """The checking account reconciled through 2026-09-30 at its book balance (no feed rows cleared)."""
    bank = str(
        c.execute(
            "SELECT m.id FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id WHERE a.code='1000'"
        ).fetchone()[0]
    )
    balance = int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id "
            "JOIN fin_entries e ON e.id=l.entry_id WHERE a.code='1000' AND e.status='posted' AND "
            "e.entry_date<='2026-09-30'"
        ).fetchone()[0]
    )
    done = act(
        c, OWNER, "reconcile", {"money_account_id": bank, "statement_end": "2026-09-30", "statement_balance": balance}
    )
    assert done.status == "committed" and done.result["status"] == "done", (balance, done.result)


def test_a_month_holding_raw_totals_closes_with_nothing_of_its_own_to_review(books):
    with books.transaction() as c:
        imported = act(
            c,
            OWNER,
            "import_raw_totals",
            {"csv": CSV, "basis": "cash", "mapping": MAPPING, "source_name": "Acme history"},
        )
        assert imported.status == "committed", imported
        assert act(c, OWNER, "close_period", {"month": "2026-01"}).status == "committed"


def test_a_book_with_no_connected_money_account_closes_and_lines_on_other_expenses_do_not_block(books):
    with books.transaction() as c:
        spend(c, "6900", 5_000, day="2026-09-10")  # on Other expenses: shown by the checklist, not blocking
        made = act(c, OWNER, "close_period", {"month": "2026-09"})
        assert made.status == "committed", made


def test_a_settled_row_waiting_for_a_category_blocks_the_close_until_it_is_categorized(books):
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        _reconciled_through_september(c)
    _arrives(fake, "txn-in", 40.0, "2026-09-10")  # money in from a name with no rule: stays new
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-in'").fetchone()[0])
        refused = act(c, OWNER, "close_period", {"month": "2026-09"})
        assert refused.status != "committed" and refused.code == CONFLICT, refused
        assert "waiting for a category" in refused.reason, refused.reason
        assert act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "4000")}).status == "committed"
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"


def test_only_a_reconciled_month_has_its_rows_read_to_see_if_it_is_ready(books, monkeypatch):
    """A reconciled month is ready once none of its rows waits for a category. With an account behind it is not ready
    whatever its rows say, so they are not read."""
    read = []
    suspense = FR._uncategorized

    def noted(s, first, last, *rest):
        read.append(first.isoformat()[:7])
        return suspense(s, first, last, *rest)

    def ready(c):
        read.clear()
        months = FR.ready_months(c, LATER)
        assert [i["id"] for i in FR.inbox(c, OWNER, kind="period_ready", at=LATER)["items"]] == months
        return months

    monkeypatch.setattr(FR, "_uncategorized", noted)
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        _reconciled_through_september(c)
    _arrives(fake, "txn-one", 40.0, "2026-09-05")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        assert "2026-09" not in ready(c) and "2026-09" in read
        fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-one'").fetchone()[0])
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "4000")})
        assert done.status == "committed", done
        assert "2026-09" in ready(c)
        asked: list[object] = []
        reconciling = FR._reconciling
        with monkeypatch.context() as m:
            m.setattr(FR, "_reconciling", lambda s, last: asked.append(last) or reconciling(s, last))
            FR.ready_months(c, LATER)
        assert asked and len(asked) == len(set(asked))  # each month's accounts are worked out once
        c.execute("UPDATE fin_reconciliations SET undone_at=?", (LATER,))
        assert ready(c) == [] and read == []


def test_feed_rows_are_counted_from_indexes_with_every_status_in_place(books):
    """Sources counts the feed without reading a row's provider body, and says what counting every row says."""
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    _arrives(fake, "txn-one", 40.0, "2026-09-05")
    _arrives(fake, "txn-two", 60.0, "2026-09-10")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        ids = [str(r[0]) for r in c.execute("SELECT id FROM fin_feed_txns ORDER BY id")]
        assert len(ids) == 2
        for status in ("matched", "ignored", "covered", "posted", "new"):
            c.execute("UPDATE fin_feed_txns SET status=? WHERE id=?", (status, ids[0]))
            whole: dict[str, dict[str, int]] = {}
            for account_id, state, n in c.execute(
                "SELECT money_account_id, status, count(*) FROM fin_feed_txns GROUP BY 1, 2"
            ):
                whole.setdefault(account_id, {})[state] = n
            asked: list[str] = []
            c.set_trace_callback(asked.append)
            found = SK.feed_counts(c)
            c.set_trace_callback(None)
            assert found == whole, status
            assert len(asked) == 1  # one statement, one snapshot: its counts and totals cannot disagree
        plans = [r[3] for sql in asked for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
        assert not [p for p in plans if p.startswith("SCAN fin_feed_txns") and "COVERING" not in p], plans


def test_a_suspense_row_past_the_first_page_still_blocks_the_close(books, monkeypatch):
    """§11: suspense is every settled row of the month still waiting for a category, not the first page the checklist
    lists. With a page of three, the three newest rows fill it on Other expenses (shown, not blocking) and the oldest row
    still waits: the close is refused, and the checklist counts it."""
    monkeypatch.setattr(FR, "INBOX_EACH", 3)
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        _reconciled_through_september(c)
    for raw_id, day in (
        ("txn-oldest", "2026-09-05"),
        ("txn-a", "2026-09-10"),
        ("txn-b", "2026-09-15"),
        ("txn-c", "2026-09-20"),
    ):
        _arrives(fake, raw_id, 40.0, day)
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        for raw_id in ("txn-a", "txn-b", "txn-c"):
            fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id=?", (raw_id,)).fetchone()[0])
            assert act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6900")}).status == "committed"
        refused = act(c, OWNER, "close_period", {"month": "2026-09"})
        assert refused.status != "committed" and refused.code == CONFLICT, refused
        assert "waiting for a category" in refused.reason, refused.reason
        row = FR.close_checklist(c, OWNER, "2026-09", LATER)
        suspense = next(check for check in row["checks"] if check["key"] == "suspense")
        assert (suspense["count"], suspense["other"], row["closable"]) == (1, 3, False), suspense


def test_an_approved_close_is_checked_again_when_it_commits(books):
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        _reconciled_through_september(c)
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.book"})
        asked = act(c, "human:ben", "close_period", {"month": "2026-09"})
        assert (asked.status, asked.approver) == ("needs_approval", OWNER), asked
    _arrives(fake, "txn-late-in", 40.0, "2026-09-12")  # a row arrives while the close waits for approval
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        give(c, OWNER, asked.approval_id)
        decided = FA.approval_decided(c, asked.approval_id, AT)
        assert decided.code == CONFLICT and "waiting for a category" in decided.reason, decided
        assert (
            c.execute("SELECT COUNT(*) FROM fin_periods WHERE start_date='2026-09-01' AND status='closed'").fetchone()[
                0
            ]
            == 0
        )  # the month stays open


def test_a_drill_down_entry_follows_the_view_of_the_month_it_is_in(books):  # noqa: F811
    # Seats' $3.00 was unattributed under software in September, then moved under other expenses, where Dan's grant
    # reaches it. September's view never showed Dan that line, so the entries must not show it to him either.
    both = ("2026-09-01", "2026-10-31")
    with books.transaction() as c:
        assert (
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6110", "name": "Seats", "type": "expense", "parent_id": account(c, "6100")},
            ).status
            == "committed"
        )
        spend(c, "6110", 300, day="2026-09-05")
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
        assert (
            act(c, OWNER, "account_update", {"account_id": account(c, "6110"), "parent_id": account(c, "6900")}).status
            == "committed"
        )
        assert (
            act(
                c,
                OWNER,
                "view_grant",
                {
                    "subject_kind": "teammate",
                    "subject": "human:dan",
                    "what": "pnl_lines",
                    "account_ids": [account(c, "6900")],
                    "whose": "company",
                },
            ).status
            == "committed"
        )
        drill = FR.line_detail(c, "human:dan", account(c, "6110"), *both, at=AT)
        assert drill["total"] == 0
        assert drill["entries"] == []
