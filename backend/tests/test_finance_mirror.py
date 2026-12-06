"""Mirror mode (spec §10): a provider's records come into the books by ext ref, Tico's writes wait for the provider's
confirmation, bank rows match the provider's entries, and a closed month's change is flagged."""

import json
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from backend import hook_relay
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import books_link, books_sync, documents, mirror
from backend.modules.finance.finance import budgeting as BG
from backend.modules.finance.finance import qbo as QC
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core import mirror as M
from backend.modules.finance.finance.core import qbo as Q
from backend.modules.finance.finance.core import xero as X
from backend.modules.finance.finance.core.errors import CONFLICT, NOT_AVAILABLE, NOT_FOUND, FinanceError
from backend.modules.finance.finance.core.ledger import Account
from backend.modules.finance.finance.setup import CHART as DEFAULT_CHART
from backend.modules.finance.finance.store import access as SA
from backend.modules.finance.finance.store import ap as SAP
from backend.modules.finance.finance.store import banking as SK
from backend.modules.finance.finance.store import ledger as SL
from backend.modules.finance.finance.store import mirror as SX
from backend.modules.finance.finance.store import purchasing as SP
from backend.modules.finance.finance.store import tico as T
from backend.records import reads as RR
from backend.records import store as RS
from backend.tests.helpers.finance_ap import _bill as _native_bill
from backend.tests.helpers.finance_ap import _ingest, _txn
from backend.tests.helpers.finance_ap import _vendor as _native_vendor
from backend.tests.helpers.finance_books_link import COMPANY, HQ, LINK, tokens
from backend.tests.helpers.finance_fixtures import (
    AT,
    OWNER,
    FakeMercury,
    account,
    act,
    books,
    budget,
    connect,
    finance_template,
    store,
)
from backend.tests.helpers.finance_mirror import (
    LATER,
    FakeBooks,
    _bank_row,
    _connection,
    _drain,
    _entry_of,
    _local,
    _mirror,
    _sent,
    acct,
)
from backend.tests.helpers.finance_payments import _checking


def journal(n: int, rev: int, day: str, amount: int, debit: str = "Account:2", credit: str = "Account:1") -> M.Journal:
    return M.Journal(
        M.Ext("JournalEntry", str(n), str(rev)),
        day,
        "Acme Software",
        "sync",
        (M.EntryLine(debit, amount), M.EntryLine(credit, -amount)),
    )


def _line_tags(c: sqlite3.Connection, entry: str, account: str) -> list[str]:
    """The team tags on an entry's lines on one account."""
    return [
        str(r[0])
        for r in c.execute(
            "SELECT t.value FROM fin_line_tags t JOIN fin_lines l ON l.id=t.line_id "
            "WHERE l.entry_id=? AND l.account_id=? AND t.kind='team'",
            (entry, account),
        )
    ]


def _chart(fake: FakeBooks) -> None:
    fake.records["accounts"] = [acct(1, "1000", "Bank", "asset"), acct(2, "6100", "Software")]


def test_a_failed_backfill_page_resumes_where_it_stopped_without_duplicates(books):
    fake = FakeBooks()
    fake.records["accounts"] = [acct(n, f"91{n:02d}", f"Account {n}") for n in range(1, 6)]
    fake.fail.add(("accounts", 3))
    cid = _connection(books)
    assert mirror.sync_once(books, fake, cid, AT, size=2) == []  # accounts 1-2
    problems = mirror.sync_once(books, fake, cid, AT, size=2)  # the page from 3 fails
    assert problems == ["backfill accounts from 3: the provider is down"]
    _drain(books, fake, cid, passes=3)  # 3-4, then 5, then the rest
    with books.read() as c:
        codes = [r[0] for r in c.execute("SELECT code FROM fin_accounts WHERE code LIKE '91%' ORDER BY code")]
        refs = c.execute("SELECT COUNT(*) FROM fin_external_refs WHERE connection_id=?", (cid,)).fetchone()[0]
    assert codes == ["9101", "9102", "9103", "9104", "9105"]
    assert refs == 5
    assert mirror.sync_once(books, fake, cid, AT, size=2) == []  # nothing left to read


def test_a_backfill_page_is_applied_in_chunks_so_a_failure_keeps_the_chunks_already_in(books, monkeypatch):
    fake = FakeBooks()
    fake.records["accounts"] = [acct(n, f"92{n:03d}", f"Account {n}") for n in range(1, 251)]
    cid = _connection(books)
    real, calls = mirror.apply, []

    def second_chunk_fails(c, connection, records, at):
        calls.append(len(records))
        if len(calls) == 2:
            raise RuntimeError("the store is locked")
        return real(c, connection, records, at)

    monkeypatch.setattr(mirror, "apply", second_chunk_fails)
    with pytest.raises(RuntimeError):
        mirror.sync_once(books, fake, cid, AT, size=250)  # one page of 250 accounts
    assert calls == [100, 100]  # applied 100 at a time, each its own write
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_accounts WHERE code LIKE '92%'").fetchone()[0] == 100
    monkeypatch.setattr(mirror, "apply", real)
    assert mirror.sync_once(books, fake, cid, AT, size=250) == []  # the page is read again from 1
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_accounts WHERE code LIKE '92%'").fetchone()[0] == 250
        assert c.execute("SELECT COUNT(*) FROM fin_external_refs WHERE connection_id=?", (cid,)).fetchone()[0] == 250


def test_a_newer_revision_reverses_and_replaces_the_entry_and_keeps_the_books_balanced(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["entries"] = [journal(55, 1, "2026-10-05", 1500)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        old = _entry_of(c, "JournalEntry:55")
        original = c.execute(
            "SELECT id, account_id, amount FROM fin_lines WHERE entry_id=? ORDER BY id", (old,)
        ).fetchall()
    fake.changes = [journal(55, 2, "2026-10-05", 2000)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        new = _entry_of(c, "JournalEntry:55")
        assert new != old
        assert c.execute("SELECT status FROM fin_entries WHERE id=?", (old,)).fetchone()[0] == "reversed"
        assert c.execute("SELECT COUNT(*) FROM fin_entries WHERE reverses_id=?", (old,)).fetchone()[0] == 1
        assert (
            c.execute("SELECT id, account_id, amount FROM fin_lines WHERE entry_id=? ORDER BY id", (old,)).fetchall()
            == original
        )
        assert c.execute("SELECT SUM(amount) FROM fin_lines WHERE entry_id=?", (new,)).fetchone()[0] == 0
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0
        assert c.execute(
            "SELECT revision, status FROM fin_external_refs WHERE external_id='JournalEntry:55'"
        ).fetchone()[:] == ("2", "active")


def test_an_edit_to_a_closed_month_posts_in_the_open_period_and_is_flagged(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["entries"] = [journal(56, 1, "2026-09-10", 1500)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
    fake.changes = [journal(56, 2, "2026-09-10", 2000)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        rows = c.execute(
            "SELECT r.change, r.day, p.start_date, e.entry_date FROM fin_restatements r "
            "JOIN fin_periods p ON p.id=r.period_id JOIN fin_entries e ON e.id=r.reversal_id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("replaced", "2026-09-10", "2026-09-01", "2026-10-15")]
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0


def test_a_bank_row_is_written_out_only_until_the_provider_confirms_it(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        money, fid = _bank_row(c, -1500, "2026-10-05")
        before = c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0]
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
        assert done.status == "committed", done
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == before
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()[:] == ("new", None)
        assert c.execute("SELECT op, status FROM fin_outbox").fetchone()[:] == ("journal.create", "pending")
    assert _drain(books, fake, cid, now=LATER) == []
    op, body, _ = fake.sent[0]
    assert op == "journal.create"
    assert sorted(line["account"] for line in body["lines"]) == ["Account:1", "Account:2"]
    with books.read() as c:
        status, entry = c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()
        assert status == "posted" and entry
        assert (
            c.execute(
                "SELECT amount FROM fin_lines WHERE entry_id=? AND account_id=?", (entry, account(c, "1000"))
            ).fetchone()[0]
            == -1500
        )
        assert c.execute("SELECT status FROM fin_outbox").fetchone()[0] == "sent"
        assert (
            c.execute("SELECT external_id FROM fin_external_refs WHERE local_id=?", (entry,)).fetchone()[0]
            == "JournalEntry:901"
        )


def test_a_bank_row_takes_the_provider_entry_it_matches_instead_of_a_duplicate(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["entries"] = [journal(60, 1, "2026-10-05", 1500, debit="Account:2", credit="Account:1")]
    cid = _connection(books)
    with books.transaction() as c:
        _bank_row(c, -1500, "2026-10-05")
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        entry = _entry_of(c, "JournalEntry:60")
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns").fetchone()[:] == ("matched", entry)
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0] == 0
    with books.transaction() as c:
        fid = str(c.execute("SELECT id FROM fin_feed_txns").fetchone()[0])
        refused = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
        assert (refused.status, refused.code) == ("failed", CONFLICT)


def test_a_bank_row_written_out_is_not_sent_when_the_provider_entry_came_after_the_last_change_read(books):
    """Their own bank feed made the entry after the books were last read, and no change read is due: the write out waits
    for the books to be read up to now, so the row takes that entry and the provider is not sent a second one."""
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        _bank_row(c, -1500, "2026-10-05")
        fid = str(c.execute("SELECT id FROM fin_feed_txns").fetchone()[0])
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
        assert done.status == "committed", done
    fake.changes = [journal(60, 1, "2026-10-05", 1500, debit="Account:2", credit="Account:1")]
    assert mirror.sync_once(books, fake, cid, AT) == []
    assert fake.sent == []
    with books.read() as c:
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns").fetchone()[:] == (
            "matched",
            _entry_of(c, "JournalEntry:60"),
        )
        assert c.execute("SELECT status FROM fin_outbox").fetchone()[0] == "failed"
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == 1


def test_a_bank_row_write_out_waits_when_the_provider_books_cannot_be_read_first(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        _bank_row(c, -1500, "2026-10-05")
        fid = str(c.execute("SELECT id FROM fin_feed_txns").fetchone()[0])
        assert (
            act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}}).status
            == "committed"
        )
    fake.changed = lambda since: mirror.Read(False, error="the provider is down")
    assert mirror.sync_once(books, fake, cid, AT) == ["changes: the provider is down"]
    assert fake.sent == []
    with books.read() as c:
        assert c.execute("SELECT status, next_try_at IS NOT NULL FROM fin_outbox").fetchone()[:] == ("pending", 1)
        assert c.execute("SELECT status FROM fin_feed_txns").fetchone()[0] == "new"


def test_switching_previews_first_and_a_mirrored_book_refuses_what_the_provider_holds(books):
    cid = _connection(books)
    with books.transaction() as c:
        preview = act(c, OWNER, "mirror_start", {"connection_id": cid}, dry_run=True)
        assert preview.status == "committed" and "accounts" not in preview.impact  # no count implies new accounts
        assert SL.book(c).mode == "native"  # a preview changes nothing
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
        assert SL.book(c).mode == "mirror"
        refused = act(c, OWNER, "contact_create", {"name": "Acme Vendor", "kind": "vendor"})
        assert (refused.status, refused.code) == ("denied", NOT_AVAILABLE)


def test_a_spreadsheet_of_raw_totals_is_refused_on_a_mirrored_book_dry_run_and_real(books):
    cid = _connection(books)
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
    body = {
        "csv": "month,line,amount,team\n2026-03,Software subscriptions,1000,web\n",
        "basis": "cash",
        "mapping": {"Software subscriptions": "6100"},
    }
    with books.transaction() as c:
        before = c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0]
        for dry in (True, False):
            refused = act(c, OWNER, "import_raw_totals", body, dry_run=dry)
            assert (refused.status, refused.code) == ("denied", NOT_AVAILABLE), refused
            assert "mirror mode" in refused.reason, refused.reason
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == before


def _their_chart() -> FakeBooks:
    """Their chart: payables and receivables with no numbers, and a software account with another number."""
    fake = FakeBooks()
    fake.records["accounts"] = [
        M.ChartAccount(M.Ext("Account", "13", "1"), "", "Accounts Payable", "liability", "payable"),
        M.ChartAccount(M.Ext("Account", "12", "1"), "1210", "Accounts Receivable", "asset", "receivable"),
        acct(2, "6120", "Software"),
    ]
    return fake


def test_a_switch_binds_tico_accounts_to_their_matching_accounts_and_creates_no_twin_beside_them(books):
    fake = _their_chart()
    cid = _connection(books)
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_accounts").fetchone()[0] == len(DEFAULT_CHART)  # no twins
        assert _local(c, "Account:13", "fin_accounts") == account(c, "2000")  # payable by subtype
        assert _local(c, "Account:12", "fin_accounts") == account(c, "1200")  # receivable by subtype
        assert _local(c, "Account:2", "fin_accounts") == account(c, "6100")  # software by name and type
        assert c.execute("SELECT code FROM fin_accounts WHERE id=?", (account(c, "6100"),)).fetchone()[0] == "6100"
        bank = c.execute("SELECT active FROM fin_accounts WHERE code='1000'").fetchone()[0]
    created = [body["name"] for op, body, _ in fake.sent if op == "account.create"]
    assert not set(created) & {"Accounts Payable", "Accounts Receivable", "Software"}  # nothing beside theirs
    assert "Gateway credit" in created  # Tico posts to it itself
    assert "Bank" not in created and bank == 0  # no history: inactive, not sent


def test_no_account_goes_to_the_provider_before_their_chart_is_read(books):
    fake = _their_chart()
    fake.fail.add(("accounts", 1))  # the chart's first page fails
    cid = _connection(books)
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
    _drain(books, fake, cid, passes=1)
    assert [op for op, _, _ in fake.sent if op == "account.create"] == []
    assert _drain(books, fake, cid) == []
    assert "Gateway credit" in [body["name"] for op, body, _ in fake.sent if op == "account.create"]


def test_a_bill_is_payable_on_the_provider_account_bound_to_tico_payable(books):
    fake = _their_chart()
    fake.records["accounts"].append(
        M.ChartAccount(M.Ext("Account", "33", "1"), "", "Accounts Payable - Old", "liability", "payable")
    )
    cid = _connection(books)
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        ctx = load(c, AT)
        assert documents.control(ctx, "bill").id == _local(c, "Account:13", "fin_accounts")


def test_a_bill_is_payable_on_the_payable_bound_to_the_provider_before_the_one_with_the_default_code(books):
    cid = _connection(books)
    _mirror(books, cid)
    with books.transaction() as c:
        bound = Account(
            id=SL.new_id(),
            book_id=SL.book(c).id,
            code="2010",
            name="Accounts Payable (QB)",
            type="liability",
            subtype="payable",
            active=True,
        )
        SL.insert_account(c, bound, OWNER, AT)
        SX.ref_insert(
            c,
            cid=cid,
            local_table="fin_accounts",
            local_id=bound.id,
            kind="Account",
            external_id="13",
            revision="1",
            status="active",
            at=AT,
            by=OWNER,
        )
    with books.read() as c:
        assert documents.control(load(c, AT), "bill").id == bound.id  # not the default chart's 2000, unbound


def test_a_mode_switch_keeps_an_unclear_row_from_paying_a_provider_bill(books):
    bank = FakeMercury()
    connect(books, bank)
    with books.transaction() as c:
        vendor = _native_vendor(c)
        for n in (1, 2):
            bid = _native_bill(
                c, vendor, [{"account_id": account(c, "6100"), "amount": 5_000}], day="2026-10-01", number=f"O-{n}"
            )
            assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
            # Marked five days before the row: the payment search reads that far, the bank matcher only three.
            paid = act(
                c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c), "date": "2026-10-09"}
            )
            assert paid.status == "committed", paid
        # Two equal payments still wait for this 50.00 debit, which names no one: it stays new for a person to link.
        row = _ingest(c, _txn("txn-o", -50.0, who="MERCURY ACH"))
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[:] == ("new", None)
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 5_000)]
    cid = _connection(books)
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        provider_bill = _local(c, "Bill:12", "fin_bills")
        assert len(FR.feed_expected(c, OWNER, row, at=AT)["expected"]) == 2  # the payments still wait for the row
        for dry in (True, False):
            refused = act(c, OWNER, "bill_mark_paid", {"bill_id": provider_bill, "feed_id": row}, dry_run=dry)
            assert (refused.status, refused.code) == ("failed", CONFLICT), refused
            assert "feed_match" in refused.reason
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op LIKE 'payment.%'").fetchone()[0] == 0
        # Categorizing the row would queue a journal for it at the provider: a second bank line beside the payments'.
        queued = c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0]
        for dry in (True, False):
            tagged = act(c, OWNER, "categorize", {"feed_id": row, "account_id": account(c, "6100")}, dry_run=dry)
            assert (tagged.status, tagged.code) == ("failed", CONFLICT), tagged
        assert c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0] == queued


def test_a_bot_marking_a_provider_bill_paid_past_a_budget_waits_for_a_person_as_its_payment_does(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 5_000)]
    cid = _connection(books)
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_start", {"connection_id": cid}).status == "committed"
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        budget = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 1_000, "at_limit": "ask"},
        )
        assert budget.status == "committed", budget
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        provider_bill = _local(c, "Bill:12", "fin_bills")
        payload = {"bill_id": provider_bill, "account_id": account(c, "1000")}
        want = ("needs_approval", f"budget:{budget.result['budget_id']}")
        dry = act(c, "bot:seller", "bill_mark_paid", payload, dry_run=True)
        assert (dry.status, dry.rule) == want, dry
        asked = act(c, "bot:seller", "bill_mark_paid", payload)
        assert (asked.status, asked.rule) == want, asked
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op LIKE 'payment.%'").fetchone()[0] == 0


def _bill(n: int, rev: int, total: int) -> M.Document:
    return M.Document(
        M.Ext("Bill", str(n), str(rev)),
        party="Vendor:9",
        number=f"B-{n}",
        day="2026-10-05",
        due="2026-11-05",
        total=total,
        lines=(M.EntryLine("Account:2", total, description="seats"),),
    )


def _vendor(fake: FakeBooks) -> None:
    fake.records["parties"] = [M.Party(M.Ext("Vendor", "9", "1"), "Acme Software", "vendor")]


def _customer(fake: FakeBooks) -> None:
    fake.records["parties"] = [
        M.Party(M.Ext("Vendor", "9", "1"), "Acme Software", "vendor"),
        M.Party(M.Ext("Customer", "4", "1"), "Beta Client", "customer"),
    ]
    fake.records["accounts"].append(acct(3, "4000", "Consulting", "income"))


def _invoice(n: int, rev: int, total: int) -> M.Document:
    return M.Document(
        M.Ext("Invoice", str(n), str(rev)),
        party="Customer:4",
        number=f"I-{n}",
        day="2026-10-05",
        due="2026-11-05",
        total=total,
        lines=(M.EntryLine("Account:3", total, description="consulting"),),
    )


def test_a_bill_posts_its_accrual_and_a_newer_revision_replaces_it_and_stays_balanced(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 1500)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        bill = _local(c, "Bill:12", "fin_bills")
        old = str(c.execute("SELECT entry_id FROM fin_bills WHERE id=?", (bill,)).fetchone()[0])
        assert c.execute("SELECT source FROM fin_entries WHERE id=?", (old,)).fetchone()[0] == "bill"
        original = c.execute(
            "SELECT id, account_id, amount FROM fin_lines WHERE entry_id=? ORDER BY id", (old,)
        ).fetchall()
    fake.changes = [_bill(12, 2, 2000)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        total, status, new = c.execute("SELECT total, status, entry_id FROM fin_bills WHERE id=?", (bill,)).fetchone()
        assert (total, status) == (2000, "open") and new != old
        assert c.execute("SELECT status FROM fin_entries WHERE id=?", (old,)).fetchone()[0] == "reversed"
        assert (
            c.execute("SELECT id, account_id, amount FROM fin_lines WHERE entry_id=? ORDER BY id", (old,)).fetchall()
            == original
        )
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0
        assert c.execute("SELECT revision FROM fin_external_refs WHERE external_id='Bill:12'").fetchone()[0] == "2"


def test_a_bill_payment_settles_the_bill_and_deleting_it_puts_the_bill_back_owing(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 1500)]
    fake.records["payments"] = [
        M.Settlement(
            M.Ext("BillPayment", "30", "1"),
            day="2026-10-12",
            memo="Acme payment",
            party="Vendor:9",
            bank="Account:1",
            total=1500,
            links=(("Bill:12", 1500),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        bill = _local(c, "Bill:12", "fin_bills")
        pay = _local(c, "BillPayment:30", "fin_entries")
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_bills WHERE id=?", (bill,)).fetchone()) == (
            "paid",
            1500,
        )
        settled = c.execute(
            "SELECT from_kind, to_kind, amount, entry_id FROM fin_settlements WHERE to_id=? AND voided_at IS NULL",
            (bill,),
        ).fetchall()
        assert [tuple(row) for row in settled] == [("account", "bill", 1500, pay)]
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "2000"),)).fetchone()[0] == 0
        )
    fake.changes = [M.Ext("BillPayment", "30", "2", True)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_bills WHERE id=?", (bill,)).fetchone()) == (
            "open",
            0,
        )
        assert (
            c.execute("SELECT COUNT(*) FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (bill,)).fetchone()[0]
            == 0
        )
        assert c.execute("SELECT status FROM fin_entries WHERE id=?", (pay,)).fetchone()[0] == "reversed"
        # The bill is owed again: its accrual is the credit left on payables.
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "2000"),)).fetchone()[0]
            == -1500
        )


def test_a_document_whose_lines_do_not_add_up_to_its_total_is_not_posted(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    short = M.Document(
        M.Ext("Bill", "13", "1"),
        party="Vendor:9",
        number="B-13",
        day="2026-10-05",
        due="",
        total=1600,
        lines=(M.EntryLine("Account:2", 1500),),
    )
    fake.records["documents"] = [short]
    cid = _connection(books)
    _mirror(books, cid)
    _drain(books, fake, cid)
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_external_refs WHERE external_id='Bill:13'").fetchone()[0] == "unmapped"
        assert c.execute("SELECT COUNT(*) FROM fin_bills WHERE number='B-13'").fetchone()[0] == 0


LATER_TWICE = "2026-10-15T15:00:00.000000Z"


def test_a_bill_made_here_goes_to_the_provider_and_is_booked_once_the_provider_confirms(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-77",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [{"account_id": account(c, "6100"), "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
        assert c.execute("SELECT COUNT(*) FROM fin_bills").fetchone()[0] == 0
    assert _drain(books, fake, cid, now=LATER) == []
    assert _sent(fake, "bill.create") == {
        "party": "Vendor:9",
        "number": "B-77",
        "day": "2026-10-05",
        "due": "2026-11-05",
        "memo": "",
        "lines": [
            {
                "account": "Account:2",
                "amount": 1500,
                "description": "seats",
                "item": "",
                "item_code": "",
                "location": "",
                "class": "",
                "project": "",
            }
        ],
    }
    with books.read() as c:
        bill = _local(c, "Bill:901", "fin_bills")
        assert tuple(c.execute("SELECT status, total, number FROM fin_bills WHERE id=?", (bill,)).fetchone()) == (
            "open",
            1500,
            "B-77",
        )
        assert (
            c.execute(
                "SELECT source FROM fin_entries WHERE id=(SELECT entry_id FROM fin_bills WHERE id=?)", (bill,)
            ).fetchone()[0]
            == "bill"
        )
        assert c.execute("SELECT status FROM fin_outbox WHERE op='bill.create'").fetchone()[0] == "sent"


def test_an_invoice_voided_here_is_voided_at_the_provider_and_its_echo_adds_nothing(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "invoice_create",
            {
                "customer_id": _local(c, "Customer:4", "fin_contacts"),
                "number": "I-5",
                "invoice_date": "2026-10-05",
                "lines": [{"account_id": account(c, "4000"), "amount": 2000, "description": "consulting"}],
            },
        )
        assert made.status == "committed", made
    assert _drain(books, fake, cid, now=LATER) == []
    with books.transaction() as c:
        inv = _local(c, "Invoice:901", "fin_invoices")
        assert act(c, OWNER, "invoice_void", {"invoice_id": inv}).status == "committed"
    fake.replies.append(mirror.Sent(True, kind="Invoice", external_id="901", revision="2"))
    assert _drain(books, fake, cid, now=LATER_TWICE) == []
    assert _sent(fake, "invoice.void") == {"ext": "Invoice:901", "revision": "1"}
    # The provider's echo of its own void: zeroed, at the revision the void left.
    fake.changes = [
        M.Document(
            M.Ext("Invoice", "901", "2"),
            party="Customer:4",
            number="I-5",
            day="2026-10-05",
            due="",
            total=0,
            lines=(M.EntryLine("Account:3", 0),),
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z") == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, total FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "void",
            2000,
        )
        assert (
            c.execute(
                "SELECT COUNT(*) FROM fin_entries WHERE source='invoice' AND status='posted' AND reverses_id IS NULL"
            ).fetchone()[0]
            == 0
        )
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0
        assert (
            c.execute("SELECT status FROM fin_external_refs WHERE external_id='Invoice:901'").fetchone()[0] == "deleted"
        )


def test_a_payment_received_here_settles_the_invoice_once_the_provider_confirms(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [_invoice(12, 1, 2000)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert (
            act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")}).status
            == "committed"
        )
    assert _drain(books, fake, cid, now=LATER) == []
    body = _sent(fake, "payment.invoice")
    assert (body["party"], body["bank"], body["total"], body["links"]) == (
        "Customer:4",
        "Account:1",
        2000,
        [["Invoice:12", 2000]],
    )
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )
        settled = c.execute(
            "SELECT from_kind, to_kind, amount FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)
        ).fetchall()
        assert [tuple(row) for row in settled] == [("account", "invoice", 2000)]


def test_a_credit_applied_by_a_payment_of_nothing_settles_the_invoice_and_deleting_it_puts_the_invoice_back_owing(
    books,
):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    credit = M.Document(
        M.Ext("CreditMemo", "20", "1"),
        party="Customer:4",
        number="CM-20",
        day="2026-10-10",
        due="",
        total=500,
        lines=(M.EntryLine("Account:3", 500),),
    )
    applied = M.Settlement(
        M.Ext("Payment", "30", "1"),
        day="2026-10-11",
        memo="credit applied",
        party="Customer:4",
        bank="",
        total=0,
        links=(("Invoice:12", 500),),
        credits=(("CreditMemo:20", 500),),
    )
    fake.records["documents"] = [_invoice(12, 1, 2000), credit]
    fake.records["payments"] = [applied]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "partial",
            500,
        )
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT from_kind FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)
            ).fetchall()
        ] == [("credit",)]
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0
    fake.changes = [M.Ext("Payment", "30", "2", True)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "sent",
            0,
        )
        assert (
            c.execute("SELECT COUNT(*) FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)).fetchone()[0]
            == 0
        )


def test_a_bill_waiting_on_its_vendor_is_booked_on_the_next_change_feed_read_after_the_vendor_arrives(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["documents"] = [_bill(12, 1, 1500)]  # its vendor is not in the provider's parties yet
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_bills").fetchone()[0] == 0
        assert c.execute("SELECT status FROM fin_external_refs WHERE external_id='Bill:12'").fetchone()[0] == "unmapped"
    fake.changes = [M.Party(M.Ext("Vendor", "9", "1"), "Acme Software", "vendor")]  # the bill itself is unchanged
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_bills WHERE total=1500").fetchone()[0] == 1
        assert c.execute("SELECT status FROM fin_external_refs WHERE external_id='Bill:12'").fetchone()[0] == "active"
        assert SX.mirror_state(c, cid).get("pending") in (None, {})


def test_a_record_held_for_later_reads_back_as_the_record_it_was():
    held: list[M.Record] = [
        M.Document(
            M.Ext("Bill", "12", "3"),
            "Vendor:9",
            "B-12",
            "2026-10-05",
            "2026-11-05",
            1500,
            (M.EntryLine("Account:2", 1500, "Vendor:9", "seats"),),
            "memo",
            (("Bill:1", 5),),
        ),
        M.Settlement(
            M.Ext("BillPayment", "30", "2"), "2026-10-12", "Acme", "Vendor:9", "Account:1", 1500, (("Bill:12", 1500),)
        ),
        M.Party(M.Ext("Vendor", "9", "1"), "Acme Software", "vendor", True, ("ap@acme.example",)),
        M.ChartAccount(M.Ext("Account", "2", "1"), "6100", "Software", "expense"),
        M.ChartAccount(M.Ext("Account", "7", "1"), "6200", "Payroll expenses", "expense", payroll=True),
        M.Journal(M.Ext("JournalEntry", "7", "1"), "2026-10-05", "memo", "sync", (M.EntryLine("Account:2", 10),)),
        M.Ext("Bill", "12", "4", True),
    ]
    for r in held:
        assert M.decode(json.loads(json.dumps(M.encode(r)))) == r
    assert M.decide(("2", "deleted"), M.Ext("Invoice", "901", "2")) == M.SAME  # our own void, echoed back
    # A deleted record stays deleted under a later revision: QuickBooks does not bring back an Id it deleted.
    assert M.decide(("2", "deleted"), M.Ext("Invoice", "901", "3")) == M.SAME


def test_a_write_off_is_a_credit_memo_then_a_payment_of_nothing_that_applies_it_to_the_invoice(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [_invoice(12, 1, 2000)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        made = act(
            c,
            OWNER,
            "invoice_write_off",
            {"invoice_id": inv, "account_id": account(c, "6100"), "date": "2026-10-12", "memo": "Uncollectible"},
        )
        assert made.status == "committed", made
    fake.replies += [
        mirror.Sent(True, kind="CreditMemo", external_id="901", revision="1"),
        mirror.Sent(True, kind="Payment", external_id="902", revision="1"),
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    assert _sent(fake, "writeoff.create") == {
        "party": "Customer:4",
        "account": "Account:2",
        "day": "2026-10-12",
        "memo": "Uncollectible",
        "total": 2000,
        "invoice": "Invoice:12",
    }
    assert _sent(fake, "credit.apply") == {
        "invoice": "Invoice:12",
        "credit": "CreditMemo:901",
        "party": "Customer:4",
        "invoice_id": inv,
        "amount": 2000,
        "day": "2026-10-12",
        "memo": "Uncollectible",
    }
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )
        settled = c.execute(
            "SELECT from_kind, to_kind, amount FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)
        ).fetchall()
        assert [tuple(row) for row in settled] == [("credit", "invoice", 2000)]
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "6100"),)).fetchone()[0]
            == 2000
        )
        assert (
            c.execute("SELECT status FROM fin_external_refs WHERE external_id='CreditMemo:901'").fetchone()[0]
            == "active"
        )
    # The echoes carry the revisions the writes were sent with, so nothing is booked or settled again.
    fake.changes = [
        M.Document(
            M.Ext("CreditMemo", "901", "1"),
            party="Customer:4",
            number="",
            day="2026-10-12",
            due="",
            total=2000,
            lines=(M.EntryLine("Account:2", 2000),),
            memo="Uncollectible",
        ),
        M.Settlement(
            M.Ext("Payment", "902", "1"),
            day="2026-10-12",
            memo="Uncollectible",
            party="Customer:4",
            bank="",
            total=0,
            links=(("Invoice:12", 2000),),
            credits=(("CreditMemo:901", 2000),),
        ),
    ]
    assert _drain(books, fake, cid, now="2026-10-15T17:00:00.000000Z") == []
    with books.read() as c:
        assert (
            c.execute("SELECT COUNT(*) FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)).fetchone()[0]
            == 1
        )
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )


def _bill_key(books, fake: FakeBooks, cid: str) -> str:
    """A bill made here, not yet sent: its outbox key."""
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-77",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [{"account_id": account(c, "6100"), "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
    with books.read() as c:
        return str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='bill.create'").fetchone()[0])


def _queued_bill_on_software(books, fake: FakeBooks) -> str:
    """A 1500 bill on Software made here, budget set first, and its connection mirrored. Returns the connection id."""
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        assert (
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "effective_from": "2026-10-01"},
            ).status
            == "committed"
        )
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-78",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [{"account_id": account(c, "6100"), "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
    return cid


def _software_held_and_actual(books) -> tuple[int, int]:
    with books.read() as c:
        state = FA.budget_state(c, budget(c, "Software"), AT)
    return state.held, state.actual


def test_a_mirrored_bill_holds_its_budget_while_queued_and_becomes_actual_when_the_provider_confirms(books):
    """§4.4: a bill queued for the provider holds its expense lines on their budget, as a native draft does, so the room
    is taken while the write is on its way. The hold becomes the bill's actual when the provider confirms it."""
    fake = FakeBooks()
    cid = _queued_bill_on_software(books, fake)
    assert _software_held_and_actual(books) == (1500, 0)
    assert _drain(books, fake, cid, now=LATER) == []
    assert _software_held_and_actual(books) == (0, 1500)


def test_a_mirrored_bill_the_provider_refuses_for_good_gives_its_budget_back(books):
    """§4.4: a queued bill that is refused for good releases the hold it placed, and the books never took the bill."""
    fake = FakeBooks()
    cid = _queued_bill_on_software(books, fake)
    assert _software_held_and_actual(books) == (1500, 0)
    fake.replies.append(mirror.Sent(False, error="Bad request: the vendor is inactive", final=True))
    assert _drain(books, fake, cid, now=LATER) == ["bill.create: Bad request: the vendor is inactive"]
    assert _software_held_and_actual(books) == (0, 0)


def test_a_mirror_book_refuses_a_recipient_before_anything_reads_its_bank_numbers(books):
    """§4.1 and §10: a recipient is not made in a mirrored book, and the mirror refusal comes before the sealed-payload
    checks. A request with bank numbers gets the refusal and no number in its reason; a request that sends the sealed
    fields itself gets the same refusal rather than a sealed-payload error."""
    cid = _connection(books)
    _mirror(books, cid)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "recipient_add",
            {"name": "Acme", "method": "ach", "account_number": "1234567890", "routing_number": "123456789"},
        )
        assert (made.status, made.code) == ("denied", NOT_AVAILABLE)
        assert "mirror mode" in made.reason and "1234567890" not in made.reason and "123456789" not in made.reason
        sealed = act(
            c,
            OWNER,
            "recipient_add",
            {"name": "Acme", "method": "ach", "details_ref": "vault-1", "details_fp": "fp", "last4": "7890"},
        )
        assert (sealed.status, sealed.code) == ("denied", NOT_AVAILABLE)
        assert "mirror mode" in sealed.reason
        assert c.execute("SELECT COUNT(*) FROM fin_recipients").fetchone()[0] == 0


def test_a_create_cut_off_after_the_provider_took_it_is_found_and_not_sent_again(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    key = _bill_key(books, fake, cid)
    fake.replies.append(mirror.Sent(False, error="QuickBooks did not answer"))  # the write landed; no answer came
    _drain(books, fake, cid, now=LATER)
    fake.found[key] = mirror.Sent(True, kind="Bill", external_id="901", revision="0")
    assert _drain(books, fake, cid, now="2026-10-15T14:00:00.000000Z") == []
    assert [op for op, _, _ in fake.sent if op == "bill.create"] == ["bill.create"]
    assert fake.lookups == [key]
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_bills WHERE total=1500").fetchone()[0] == 1
        assert c.execute("SELECT status FROM fin_external_refs WHERE external_id='Bill:901'").fetchone()[0] == "active"
        assert c.execute("SELECT status FROM fin_outbox WHERE op='bill.create'").fetchone()[0] == "sent"


def test_a_retry_the_provider_cannot_rule_out_is_marked_unknown_and_never_sent_again(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    key = _bill_key(books, fake, cid)
    fake.replies.append(mirror.Sent(False, error="QuickBooks did not answer"))
    _drain(books, fake, cid, now=LATER)
    fake.found[key] = mirror.Sent(False, error="UNKNOWN: too many writes that day to tell", final=True)
    assert _drain(books, fake, cid, now="2026-10-15T14:00:00.000000Z") == [
        "bill.create: UNKNOWN: too many writes that day to tell"
    ]
    assert [op for op, _, _ in fake.sent if op == "bill.create"] == ["bill.create"]
    with books.read() as c:
        row = c.execute("SELECT status, last_error FROM fin_outbox WHERE op='bill.create'").fetchone()
        assert row[0] == "failed" and row[1].startswith("UNKNOWN")
        assert c.execute("SELECT COUNT(*) FROM fin_bills").fetchone()[0] == 0


def test_a_write_left_claimed_by_a_cut_off_call_is_looked_up_before_it_is_sent_again(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    key = _bill_key(books, fake, cid)
    with books.transaction() as c:
        c.execute("UPDATE fin_outbox SET claimed_at=? WHERE op='bill.create'", ("2026-10-01T00:00:00.000000Z",))
    fake.found[key] = mirror.Sent(True, kind="Bill", external_id="901", revision="0")
    assert _drain(books, fake, cid, now=LATER) == []
    assert [op for op, _, _ in fake.sent if op == "bill.create"] == []
    assert fake.lookups == [key]
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_external_refs WHERE external_id='Bill:901'").fetchone()[0] == "active"


def test_a_void_of_a_closed_month_bill_at_the_provider_is_flagged_as_a_restatement(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "12", "1"),
            party="Vendor:9",
            number="B-12",
            day="2026-09-10",
            due="2026-10-10",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
    fake.changes = [M.Ext("Bill", "12", "2", True)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert [tuple(r) for r in c.execute("SELECT change, day FROM fin_restatements").fetchall()] == [
            ("deleted", "2026-09-10")
        ]
        assert c.execute("SELECT status FROM fin_bills WHERE number='B-12'").fetchone()[0] == "void"
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0
        # the change posted in the open period, so September's totals did not move, but its close snapshot flags it
        assert FR.pnl(c, OWNER, "2026-09-01", "2026-09-30", "month", "accrual", AT)["snapshot"] == {
            "month": "2026-09",
            "restatements": 1,
        }


def _bank_to(c: sqlite3.Connection, day: str) -> int:
    """The chart's bank line (1000) as the books hold it through `day`."""
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id "
            "WHERE l.account_id=? AND e.entry_date<=?",
            (account(c, "1000"), day),
        ).fetchone()[0]
    )


def test_a_settled_bill_in_a_closed_month_is_revised_in_the_open_period_and_its_payment_stays(books):
    """§4.1 and §10: a provider edit to a settled bill in a closed month posts in the open period, with the month flagged
    as restated. The closed month reads as it closed, the bill owes what its payment did not cover, and the payment that
    settled it stays settled and in the month it was paid."""
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "12", "1"),
            party="Vendor:9",
            number="B-12",
            day="2026-09-10",
            due="2026-10-10",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500),),
        )
    ]
    fake.records["payments"] = [
        M.Settlement(
            M.Ext("BillPayment", "30", "1"),
            day="2026-09-18",
            memo="Acme payment",
            party="Vendor:9",
            bank="Account:1",
            total=1500,
            links=(("Bill:12", 1500),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
    with books.read() as c:
        sept = FR.pnl(c, OWNER, "2026-09-01", "2026-09-30", "month", "accrual", AT)
        bank = _bank_to(c, "2026-09-30")
    fake.changes = [
        M.Document(
            M.Ext("Bill", "12", "2"),
            party="Vendor:9",
            number="B-12",
            day="2026-09-10",
            due="2026-10-10",
            total=2000,
            lines=(M.EntryLine("Account:2", 2000),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        bill = _local(c, "Bill:12", "fin_bills")
        assert tuple(c.execute("SELECT status, amount_paid, total FROM fin_bills WHERE id=?", (bill,)).fetchone()) == (
            "open",
            1500,
            2000,
        )
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT from_kind, amount FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (bill,)
            ).fetchall()
        ] == [("account", 1500)]
        # The figures read as they closed; the snapshot alone carries the one restatement flag (spec 10).
        sept_now = FR.pnl(c, OWNER, "2026-09-01", "2026-09-30", "month", "accrual", AT)
        assert sept_now["snapshot"] == {"month": "2026-09", "restatements": 1}
        assert {k: v for k, v in sept_now.items() if k != "snapshot"} == {
            k: v for k, v in sept.items() if k != "snapshot"
        }
        assert _bank_to(c, "2026-09-30") == bank
        # The change lands in October (the open period): reversal and new entry, so October's expense moves by 500.
        assert FR.pnl(c, OWNER, "2026-10-01", "2026-10-31", "month", "accrual", AT)["expense"] == [500]
        assert [tuple(r) for r in c.execute("SELECT change, day FROM fin_restatements").fetchall()] == [
            ("replaced", "2026-09-10")
        ]
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0


def test_a_bill_zeroed_at_the_provider_in_a_closed_month_lands_as_void_and_is_flagged(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "12", "1"),
            party="Vendor:9",
            number="B-12",
            day="2026-09-10",
            due="2026-10-10",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
    # QuickBooks zeroes the voided bill and keeps its line at zero.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "12", "2"),
            party="Vendor:9",
            number="B-12",
            day="2026-09-10",
            due="2026-10-10",
            total=0,
            lines=(M.EntryLine("Account:2", 0),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_bills WHERE number='B-12'").fetchone()[0] == "void"
        assert [tuple(r) for r in c.execute("SELECT change, day FROM fin_restatements").fetchall()] == [
            ("deleted", "2026-09-10")
        ]
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "2000"),)).fetchone()[0] == 0
        )
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0


def test_a_voided_bill_first_read_with_no_lines_is_taken_in_as_void_and_adds_nothing(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "13", "1"),
            party="Vendor:9",
            number="B-13",
            day="2026-10-05",
            due="2026-11-05",
            total=0,
            lines=(),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        assert c.execute("SELECT status, total FROM fin_bills WHERE number='B-13'").fetchone()[:] == ("void", 0)
        assert not c.execute("SELECT entry_id FROM fin_bills WHERE number='B-13'").fetchone()[0]
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == 0


def test_a_bill_the_provider_took_before_its_answer_was_kept_is_adopted_from_the_change_feed_and_not_sent_again(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    key = "bill.create:adopt-1"
    with books.transaction() as c:
        body = {
            "party": _local(c, "Vendor:9", "fin_contacts"),
            "number": "B-77",
            "day": "2026-10-05",
            "due": "2026-11-05",
            "memo": "",
            "lines": [
                {
                    "account_id": _local(c, "Account:2", "fin_accounts"),
                    "amount": 1500,
                    "description": "seats",
                    "tags": {},
                }
            ],
        }
        SK.outbox_add(c, connection_id=cid, action_id="", op="bill.create", payload=body, key=key, by=OWNER, at=AT)
    # The provider took the bill, but the answer was cut off: its note carries the reference, and the feed brings it.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "0", reference=M.reference(key)),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="2026-11-05",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500, description="seats"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    assert not [op for op, _, _ in fake.sent if op == "bill.create"]
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_bills WHERE number='B-77'").fetchone()[0] == 1
        assert c.execute("SELECT status FROM fin_outbox WHERE idempotency_key=?", (key,)).fetchone()[0] == "sent"


def test_a_taxed_invoice_posts_its_tax_to_the_sales_tax_account_and_balances(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["accounts"].append(
        M.ChartAccount(M.Ext("Account", "9", "1"), "2300", "Sales tax payable", "liability", subtype=M.SALES_TAX)
    )
    fake.records["documents"] = [
        M.Document(
            M.Ext("Invoice", "12", "1"),
            party="Customer:4",
            number="I-12",
            day="2026-10-05",
            due="2026-11-05",
            total=2100,
            lines=(M.EntryLine("Account:3", 2000, description="consulting"),),
            tax=100,
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        tax = c.execute("SELECT id FROM fin_accounts WHERE subtype=?", (M.SALES_TAX,)).fetchone()[0]
        assert c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (tax,)).fetchone()[0] == -100
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0


def test_a_bill_made_here_keeps_its_line_tags_and_a_newer_revision_carries_them(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-77",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [
                    {"account_id": account(c, "6100"), "amount": 1500, "description": "seats", "tags": {"team": "eng"}}
                ],
            },
        )
        assert made.status == "committed", made
    assert _drain(books, fake, cid, now=LATER) == []
    fake.changes = [
        M.Document(
            M.Ext("Bill", "901", "2"),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="2026-11-05",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500, description="seats"),),
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T14:00:00.000000Z") == []
    with books.read() as c:
        bill = _local(c, "Bill:901", "fin_bills")
        assert c.execute("SELECT revision FROM fin_external_refs WHERE external_id='Bill:901'").fetchone()[0] == "2"
        tags = [json.loads(row[0]) for row in c.execute("SELECT tags FROM fin_bill_lines WHERE bill_id=?", (bill,))]
        assert tags == [{"team": "eng"}]


def test_a_bank_row_written_out_waits_until_the_provider_books_are_read_in_full(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    with books.transaction() as c:
        _, fid = _bank_row(c, -1500, "2026-10-05")
        assert (
            act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}}).status
            == "committed"
        )
    mirror.sync_once(books, fake, cid, AT)  # one page of one entity: the books are still being read
    assert fake.sent == []
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_outbox WHERE op='journal.create'").fetchone()[0] == "pending"
    assert _drain(books, fake, cid, now=LATER) == []  # the books finish reading; the write waits its retry
    assert fake.sent == []
    assert _drain(books, fake, cid, now="2026-10-15T13:02:00.000000Z") == []
    assert [op for op, _, _ in fake.sent] == ["journal.create"]


def test_a_payment_of_part_of_a_bank_row_leaves_the_row_open_until_the_rest_is_paid(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 1500)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        _, fid = _bank_row(c, -1500, "2026-10-05")
        ctx = load(c, AT)
        part = M.Settlement(
            M.Ext("BillPayment", "31", "1"),
            day="2026-10-12",
            memo="Acme part",
            party="Vendor:9",
            bank="Account:1",
            total=1000,
            links=(("Bill:12", 1000),),
        )
        mirror._settlement(c, ctx, cid, part, AT, feed=fid)  # the bank row's own payment, as the write-out takes it
        assert c.execute("SELECT status FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()[0] == "new"
        assert SAP.settled_from(c, "feed", fid) == 1000
        rest = M.Settlement(
            M.Ext("BillPayment", "32", "1"),
            day="2026-10-12",
            memo="Acme rest",
            party="Vendor:9",
            bank="Account:1",
            total=500,
            links=(("Bill:12", 500),),
        )
        mirror._settlement(c, ctx, cid, rest, AT, feed=fid)
        assert c.execute("SELECT status FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()[0] == "posted"


def test_a_change_read_the_provider_cut_short_resumes_from_where_it_is_complete(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    fake.through = (("Invoice", "2026-10-15T13:30:00.000000Z"),)
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        cursors = SX.mirror_state(c, cid)["cursors"]
        assert cursors["Invoice"] == "2026-10-15T13:30:00.000000Z"
        assert cursors["Bill"] == LATER
        assert SX.mirror_state(c, cid)["changed_at"] == LATER  # the earliest stamp: complete to there


def _status(c: sqlite3.Connection, external: str) -> str:
    return str(
        c.execute(
            "SELECT status FROM fin_external_refs WHERE external_id=? AND local_table='fin_accounts'", (external,)
        ).fetchone()[0]
    )


def _old_cursors(books: Any, cid: str, when: str = "2026-09-01T12:00:00.000000Z") -> None:
    """The change feed last read on `when`: more than QuickBooks' 30 days before the passes that follow."""
    with books.transaction() as c:
        SX.set_mirror_state(
            c,
            cid,
            {"cursors": {feed: when for feed in FakeBooks.__dataclass_fields__["feeds"].default}, "changed_at": when},
        )


def test_a_change_feed_read_from_past_quickbooks_thirty_days_reads_the_books_in_full_so_a_gap_change_is_not_lost(books):
    fake = FakeBooks(full_reread=True)
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _old_cursors(books, cid)  # offline for weeks: the feed no longer reaches back
    fake.records["accounts"] = [
        acct(1, "1000", "Bank", "asset"),
        acct(3, "6200", "Travel"),
    ]  # 2 deleted, 3 new: no feed
    assert _drain(books, fake, cid, now=LATER, passes=30) == []
    with books.read() as c:
        assert _status(c, "Account:2") == "deleted"
        assert _status(c, "Account:3") == "active"


def test_an_answer_at_the_change_feed_cap_reads_the_books_in_full_so_a_change_past_the_cap_is_not_lost(books):
    fake = FakeBooks(full_reread=True)
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    fake.records["accounts"] = [
        acct(1, "1000", "Bank", "asset"),
        acct(2, "6100", "Software"),
        acct(3, "6200", "Travel"),
    ]  # 3 is past the cap: the answer does not hold it
    fake.changes = [acct(2, "6100", "Software")]
    fake.through = (("Account", "2026-10-15T13:30:00.000000Z"),)
    assert mirror.sync_once(books, fake, cid, LATER) == []  # the capped answer
    fake.through = ()
    assert _drain(books, fake, cid, now=LATER, passes=30) == []
    with books.read() as c:
        assert _status(c, "Account:3") == "active"


def test_a_full_re_read_that_fails_part_way_deletes_nothing_until_it_is_complete(books):
    fake = FakeBooks(full_reread=True)
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _old_cursors(books, cid)
    fake.records["accounts"] = [acct(1, "1000", "Bank", "asset")]  # 2 deleted at the provider
    assert mirror.sync_once(books, fake, cid, LATER) == []  # the window: read in full from the start
    fake.fail.add(("accounts", 1))
    assert mirror.sync_once(books, fake, cid, LATER) == ["backfill accounts from 1: the provider is down"]
    with books.read() as c:
        assert _status(c, "Account:2") == "active"  # an incomplete read decides nothing
    assert _drain(books, fake, cid, now=LATER, passes=30) == []
    with books.read() as c:
        assert _status(c, "Account:2") == "deleted"


def test_a_bank_row_matched_while_its_entry_was_out_withdraws_the_entry_at_the_provider(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    with books.transaction() as c:
        _, fid = _bank_row(c, -1500, "2026-10-05")
        assert (
            act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}}).status
            == "committed"
        )
        c.execute("UPDATE fin_feed_txns SET status='ignored' WHERE id=?", (fid,))
        local = SK.loads(c.execute("SELECT payload FROM fin_outbox WHERE op='journal.create'").fetchone()[0])
        mirror._confirm_entry(c, cid, local, M.Ext("JournalEntry", "77", "1"), AT)
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == 0
        assert (
            c.execute("SELECT status FROM fin_external_refs WHERE external_id='JournalEntry:77'").fetchone()[0]
            == "deleted"
        )
        payload = SK.loads(c.execute("SELECT payload FROM fin_outbox WHERE op='journal.delete'").fetchone()[0])
        assert (payload["ext"], payload["revision"]) == ("JournalEntry:77", "1")


def test_a_bank_row_part_paid_by_a_payment_is_written_out_for_the_rest_only(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 1500)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        _, fid = _bank_row(c, -1500, "2026-10-05")
        part = M.Settlement(
            M.Ext("BillPayment", "31", "1"),
            day="2026-10-12",
            memo="Acme part",
            party="Vendor:9",
            bank="Account:1",
            total=1000,
            links=(("Bill:12", 1000),),
        )
        mirror._settlement(c, load(c, AT), cid, part, AT, feed=fid)
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
        assert done.status == "committed", done
    assert _drain(books, fake, cid, now=LATER) == []
    op, body, _ = fake.sent[-1]
    assert op == "journal.create"
    assert sorted((line["account"], line["amount"]) for line in body["lines"]) == [
        ("Account:1", -500),
        ("Account:2", 500),
    ]
    with books.read() as c:
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "1000"),)).fetchone()[0]
            == -1500
        )
        assert c.execute("SELECT status FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()[0] == "posted"


def test_a_bill_the_provider_revised_before_recovery_is_imported_as_the_provider_holds_it(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    key = "bill.create:adopt-2"
    with books.transaction() as c:
        body = {
            "party": _local(c, "Vendor:9", "fin_contacts"),
            "number": "B-78",
            "day": "2026-10-05",
            "due": "2026-11-05",
            "memo": "",
            "lines": [
                {
                    "account_id": _local(c, "Account:2", "fin_accounts"),
                    "amount": 1500,
                    "description": "seats",
                    "tags": {},
                }
            ],
        }
        SK.outbox_add(c, connection_id=cid, action_id="", op="bill.create", payload=body, key=key, by=OWNER, at=AT)
    # The write landed, then an accountant changed it before the books recovered it: its newer record is imported.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "78", "2", reference=M.reference(key)),
            party="Vendor:9",
            number="B-78",
            day="2026-10-05",
            due="2026-11-05",
            total=2000,
            lines=(M.EntryLine("Account:2", 2000, description="seats"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    assert not [op for op, _, _ in fake.sent if op == "bill.create"]
    with books.read() as c:
        bill = _local(c, "Bill:78", "fin_bills")
        assert c.execute("SELECT total FROM fin_bills WHERE id=?", (bill,)).fetchone()[0] == 2000
        assert c.execute("SELECT COUNT(*) FROM fin_bills WHERE number='B-78'").fetchone()[0] == 1
        assert c.execute("SELECT SUM(amount) FROM fin_lines").fetchone()[0] == 0


def test_a_write_off_moves_no_cash_so_it_recognizes_no_cash_income(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [_invoice(12, 1, 2000)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        income = account(c, "4000")
        before = c.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM fin_cash_rollups WHERE account_id=?", (income,)
        ).fetchone()[0]
    with books.transaction() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        made = act(
            c,
            OWNER,
            "invoice_write_off",
            {"invoice_id": inv, "account_id": account(c, "6100"), "date": "2026-10-12", "memo": "Uncollectible"},
        )
        assert made.status == "committed", made
    fake.replies += [
        mirror.Sent(True, kind="CreditMemo", external_id="901", revision="1"),
        mirror.Sent(True, kind="Payment", external_id="902", revision="1"),
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )
        # No money moved, so the application adds no cash income: the income's cash view is what it was.
        assert (
            c.execute("SELECT COALESCE(SUM(amount), 0) FROM fin_cash_rollups WHERE account_id=?", (income,)).fetchone()[
                0
            ]
            == before
        )


def test_a_zero_payment_revised_into_a_cash_payment_keeps_one_settlement_set_and_its_deletion_clears_the_invoice(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    credit = M.Document(
        M.Ext("CreditMemo", "20", "1"),
        party="Customer:4",
        number="CM-20",
        day="2026-10-10",
        due="",
        total=500,
        lines=(M.EntryLine("Account:3", 500),),
    )
    applied = M.Settlement(
        M.Ext("Payment", "30", "1"),
        day="2026-10-11",
        memo="credit applied",
        party="Customer:4",
        bank="",
        total=0,
        links=(("Invoice:12", 500),),
        credits=(("CreditMemo:20", 500),),
    )
    fake.records["documents"] = [_invoice(12, 1, 2000), credit]
    fake.records["payments"] = [applied]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    fake.changes = [
        M.Settlement(
            M.Ext("Payment", "30", "2"),
            day="2026-10-11",
            memo="now cash",
            party="Customer:4",
            bank="Account:1",
            total=500,
            links=(("Invoice:12", 500),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "partial",
            500,
        )
        assert (
            c.execute("SELECT COUNT(*) FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)).fetchone()[0]
            == 1
        )
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "1000"),)).fetchone()[0]
            == 500
        )
    fake.changes = [M.Ext("Payment", "30", "3", True)]
    assert _drain(books, fake, cid, now="2026-10-15T14:00:00.000000Z") == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "sent",
            0,
        )
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "1000"),)).fetchone()[0] == 0
        )


def test_an_invoice_revised_here_keeps_the_credit_applied_to_it_and_deleting_the_application_clears_it(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    credit = M.Document(
        M.Ext("CreditMemo", "20", "1"),
        party="Customer:4",
        number="CM-20",
        day="2026-10-10",
        due="",
        total=500,
        lines=(M.EntryLine("Account:3", 500),),
    )
    applied = M.Settlement(
        M.Ext("Payment", "30", "1"),
        day="2026-10-11",
        memo="credit applied",
        party="Customer:4",
        bank="",
        total=0,
        links=(("Invoice:12", 500),),
        credits=(("CreditMemo:20", 500),),
    )
    fake.records["documents"] = [_invoice(12, 1, 2000), credit]
    fake.records["payments"] = [applied]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        app = c.execute(
            "SELECT local_id FROM fin_external_refs WHERE external_id='Payment:30' AND local_table='fin_settlements'"
        ).fetchone()[0]
    fake.changes = [
        M.Document(
            M.Ext("Invoice", "12", "2"),
            party="Customer:4",
            number="I-12",
            day="2026-10-05",
            due="2026-11-05",
            total=2000,
            lines=(M.EntryLine("Account:3", 2000),),
            memo="revised",
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert (
            c.execute(
                "SELECT local_id FROM fin_external_refs WHERE external_id='Payment:30' "
                "AND local_table='fin_settlements'"
            ).fetchone()[0]
            == app
        )
        assert c.execute("SELECT amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()[0] == 500
    fake.changes = [M.Ext("Payment", "30", "2", True)]
    assert _drain(books, fake, cid, now="2026-10-15T14:00:00.000000Z") == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "sent",
            0,
        )


def test_a_credit_memo_revised_here_keeps_the_credit_applied_to_its_invoice(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    credit = M.Document(
        M.Ext("CreditMemo", "20", "1"),
        party="Customer:4",
        number="CM-20",
        day="2026-10-10",
        due="",
        total=500,
        lines=(M.EntryLine("Account:3", 500),),
    )
    applied = M.Settlement(
        M.Ext("Payment", "30", "1"),
        day="2026-10-11",
        memo="credit applied",
        party="Customer:4",
        bank="",
        total=0,
        links=(("Invoice:12", 500),),
        credits=(("CreditMemo:20", 500),),
    )
    fake.records["documents"] = [_invoice(12, 1, 2000), credit]
    fake.records["payments"] = [applied]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    fake.changes = [
        M.Document(
            M.Ext("CreditMemo", "20", "2"),
            party="Customer:4",
            number="CM-20",
            day="2026-10-10",
            due="",
            total=500,
            lines=(M.EntryLine("Account:3", 500),),
            memo="revised",
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "partial",
            500,
        )
        assert (
            c.execute("SELECT COUNT(*) FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)).fetchone()[0]
            == 1
        )
        # Invoice -2000 and credit memo +500: a reversal left undone would show -2000 or -1000 instead.
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "4000"),)).fetchone()[0]
            == -1500
        )


def test_a_write_the_provider_could_not_rule_out_still_blocks_its_bank_row_from_being_written_again(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        _, fid = _bank_row(c, -1500, "2026-10-05")
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
        assert done.status == "committed", done
    fake.replies = [mirror.Sent(False, error="UNKNOWN: the entry may have landed", final=True, unknown=True)]
    assert _drain(books, fake, cid, now=LATER) == ["journal.create: UNKNOWN: the entry may have landed"]
    with books.transaction() as c:
        again = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
    assert again.status != "committed"
    assert _drain(books, fake, cid, now="2026-10-15T14:00:00.000000Z") == []
    assert [op for op, _, _ in fake.sent].count("journal.create") == 1


def test_a_payment_of_cash_and_credit_posts_the_cash_to_the_bank_and_settles_both_parts(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [
        _invoice(12, 1, 10000),
        M.Document(
            M.Ext("CreditMemo", "20", "1"),
            party="Customer:4",
            number="CM-20",
            day="2026-10-10",
            due="",
            total=2000,
            lines=(M.EntryLine("Account:3", 2000),),
        ),
    ]
    fake.records["payments"] = [
        M.Settlement(
            M.Ext("Payment", "40", "1"),
            day="2026-10-12",
            memo="mixed",
            party="Customer:4",
            bank="Account:1",
            total=8000,
            links=(("Invoice:12", 10000),),
            credits=(("CreditMemo:20", 2000),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            10000,
        )
        assert (
            c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (account(c, "1000"),)).fetchone()[0]
            == 8000
        )
        assert (
            c.execute("SELECT COUNT(*) FROM fin_settlements WHERE to_id=? AND voided_at IS NULL", (inv,)).fetchone()[0]
            == 2
        )


def test_a_bank_row_re_dated_while_its_entry_is_out_is_confirmed_on_its_current_date(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        _, fid = _bank_row(c, -1500, "2026-10-05")
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {}})
        assert done.status == "committed", done
        c.execute("UPDATE fin_feed_txns SET txn_date='2026-11-05' WHERE id=?", (fid,))
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert (
            c.execute(
                "SELECT e.entry_date FROM fin_entries e JOIN fin_feed_txns f ON f.entry_id=e.id WHERE f.id=?", (fid,)
            ).fetchone()[0]
            == "2026-11-05"
        )


def test_a_tag_on_a_bill_line_survives_an_amount_edit_to_the_same_provider_line(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "77", "1"),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="2026-11-05",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500, description="seats", key="7"),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        bill = _local(c, "Bill:77", "fin_bills")
        line = c.execute("SELECT id FROM fin_bill_lines WHERE bill_id=?", (bill,)).fetchone()[0]
        SAP.set_line_tags(c, "bill", line, {"team": "eng"})
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "2"),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="2026-11-05",
            total=1600,
            lines=(M.EntryLine("Account:2", 1600, description="seats", key="7"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        tags = [json.loads(row[0]) for row in c.execute("SELECT tags FROM fin_bill_lines WHERE bill_id=?", (bill,))]
        assert tags == [{"team": "eng"}]


def test_a_tag_on_a_credit_memo_line_survives_an_amount_edit_to_the_same_provider_line(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("CreditMemo", "20", "1"),
            party="Customer:4",
            number="CM-20",
            day="2026-10-10",
            due="",
            total=500,
            lines=(M.EntryLine("Account:3", 500, description="consulting", key="7"),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        line = c.execute(
            "SELECT id FROM fin_lines WHERE entry_id=? AND account_id=?",
            (_entry_of(c, "CreditMemo:20"), account(c, "4000")),
        ).fetchone()[0]
        done = act(c, OWNER, "categorize", {"lines": [{"line_id": line, "tags": {"team": "web"}}]})
        assert done.status == "committed", done
    fake.changes = [
        M.Document(
            M.Ext("CreditMemo", "20", "2"),
            party="Customer:4",
            number="CM-20",
            day="2026-10-10",
            due="",
            total=600,
            lines=(M.EntryLine("Account:3", 600, description="consulting", key="7"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert _line_tags(c, _entry_of(c, "CreditMemo:20"), account(c, "4000")) == ["web"]


def test_a_tag_on_a_journal_line_survives_an_amount_edit_to_the_same_provider_line(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["entries"] = [
        M.Journal(
            M.Ext("JournalEntry", "50", "1"),
            "2026-10-05",
            "Acme Software",
            "sync",
            (M.EntryLine("Account:2", 100, key="71"), M.EntryLine("Account:1", -100, key="72")),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        line = c.execute(
            "SELECT id FROM fin_lines WHERE entry_id=? AND account_id=?",
            (_entry_of(c, "JournalEntry:50"), _local(c, "Account:2", "fin_accounts")),
        ).fetchone()[0]
        done = act(c, OWNER, "categorize", {"lines": [{"line_id": line, "tags": {"team": "web"}}]})
        assert done.status == "committed", done
    fake.changes = [
        M.Journal(
            M.Ext("JournalEntry", "50", "2"),
            "2026-10-05",
            "Acme Software",
            "sync",
            (M.EntryLine("Account:2", 150, key="71"), M.EntryLine("Account:1", -150, key="72")),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert _line_tags(c, _entry_of(c, "JournalEntry:50"), _local(c, "Account:2", "fin_accounts")) == ["web"]


def _deposit(total: str, token: str) -> dict[str, Any]:
    """A QuickBooks deposit of one line on account 2 into account 1, the line keeping its provider id 7."""
    return {
        "Id": "70",
        "SyncToken": token,
        "TxnDate": "2026-10-05",
        "TotalAmt": total,
        "DepositToAccountRef": {"value": "1"},
        "Line": [
            {
                "Id": "7",
                "Amount": total,
                "DetailType": "DepositLineDetail",
                "DepositLineDetail": {"AccountRef": {"value": "2"}},
            }
        ],
    }


def test_a_tag_on_a_deposit_line_survives_an_amount_edit_to_the_same_provider_line(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["entries"] = [Q.records("Deposit", [_deposit("15.00", "0")], {})[0]]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        line = c.execute(
            "SELECT id FROM fin_lines WHERE entry_id=? AND account_id=?",
            (_entry_of(c, "Deposit:70"), _local(c, "Account:2", "fin_accounts")),
        ).fetchone()[0]
        done = act(c, OWNER, "categorize", {"lines": [{"line_id": line, "tags": {"team": "web"}}]})
        assert done.status == "committed", done
    fake.changes = [Q.records("Deposit", [_deposit("20.00", "1")], {})[0]]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert _line_tags(c, _entry_of(c, "Deposit:70"), _local(c, "Account:2", "fin_accounts")) == ["web"]


def test_a_bill_posts_to_the_payable_account_the_provider_names(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["accounts"].append(
        M.ChartAccount(M.Ext("Account", "33", "1"), "QB33", "Accounts Payable", "liability", "payable")
    )
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "77", "1"),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="2026-11-05",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500, description="seats"),),
            control="Account:33",
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        payable = _local(c, "Account:33", "fin_accounts")
        assert c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (payable,)).fetchone()[0] == -1500


def test_an_inactive_account_takes_in_the_entries_it_made_before_it_was_retired(books):
    fake = FakeBooks()
    fake.records["accounts"] = [
        acct(1, "1000", "Bank", "asset"),
        M.ChartAccount(M.Ext("Account", "2", "1"), "6100", "Software", "expense", "", active=False),
    ]
    fake.records["entries"] = [journal(50, 1, "2026-10-05", 100)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        assert (
            c.execute("SELECT status FROM fin_external_refs WHERE external_id='JournalEntry:50'").fetchone()[0]
            == "active"
        )
        assert c.execute("SELECT COUNT(*) FROM fin_external_refs WHERE status='unmapped'").fetchone()[0] == 0


def test_a_record_in_another_currency_is_not_taken_in_and_waits_as_unmapped(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Invoice", "12", "1", currency="EUR"),
            party="Customer:4",
            number="I-12",
            day="2026-10-05",
            due="2026-11-05",
            total=2000,
            lines=(M.EntryLine("Account:3", 2000),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_invoices").fetchone()[0] == 0
        assert (
            c.execute("SELECT status FROM fin_external_refs WHERE external_id='Invoice:12'").fetchone()[0] == "unmapped"
        )


def test_the_outbox_counts_pending_failed_unknown_and_withheld_apart(books):
    fake = FakeBooks()
    _chart(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        for n, status, unknown in (("a", "pending", 0), ("b", "failed", 1), ("c", "failed", 0), ("d", "withheld", 0)):
            key = f"bill.create:count-{n}"
            SK.outbox_add(c, connection_id=cid, action_id="", op="bill.create", payload={}, key=key, by=OWNER, at=AT)
            c.execute("UPDATE fin_outbox SET status=?, unknown=? WHERE idempotency_key=?", (status, unknown, key))
    with books.read() as c:
        assert SX.outbox_counts(c, cid) == {"pending": 1, "failed": 1, "unknown": 1, "withheld": 1}


def test_deleting_a_credit_application_leaves_the_cash_view_as_it_was(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    credit = M.Document(
        M.Ext("CreditMemo", "20", "1"),
        party="Customer:4",
        number="CM-20",
        day="2026-10-10",
        due="",
        total=500,
        lines=(M.EntryLine("Account:3", 500),),
    )
    applied = M.Settlement(
        M.Ext("Payment", "30", "1"),
        day="2026-10-11",
        memo="credit applied",
        party="Customer:4",
        bank="",
        total=0,
        links=(("Invoice:12", 500),),
        credits=(("CreditMemo:20", 500),),
    )
    fake.records["documents"] = [_invoice(12, 1, 2000), credit]
    fake.records["payments"] = [applied]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        cash_applied = [tuple(r) for r in c.execute("SELECT * FROM fin_cash_rollups ORDER BY 1, 2, 3, 4")]
    # The credit memo is unchanged; only its application goes, which moves no money and so no cash.
    fake.changes = [M.Ext("Payment", "30", "2", True)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "sent",
            0,
        )
        assert [tuple(r) for r in c.execute("SELECT * FROM fin_cash_rollups ORDER BY 1, 2, 3, 4")] == cash_applied


def test_a_parked_refund_keeps_the_credit_it_refunds_when_it_is_decoded_again():
    refund = M.Journal(
        M.Ext("Payment", "ARCREDITPAYMENT:pay-1", "1"),
        "2026-10-12",
        "refund",
        "sync",
        (M.EntryLine("Account:1", 4000), M.EntryLine("Account:9", -4000)),
        refund_of="CreditNote:cn-1",
    )
    assert M.decode(M.encode(refund)).refund_of == "CreditNote:cn-1"


def test_a_payment_clears_the_payable_account_its_bill_posted_against(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["accounts"].append(
        M.ChartAccount(M.Ext("Account", "33", "1"), "QB33", "Accounts Payable", "liability", "payable")
    )
    fake.records["documents"] = [
        M.Document(
            M.Ext("Bill", "12", "1"),
            party="Vendor:9",
            number="B-12",
            day="2026-10-05",
            due="2026-11-05",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500, description="seats"),),
            control="Account:33",
        )
    ]
    fake.records["payments"] = [
        M.Settlement(
            M.Ext("BillPayment", "30", "1"),
            day="2026-10-12",
            memo="Acme payment",
            party="Vendor:9",
            bank="Account:1",
            total=1500,
            links=(("Bill:12", 1500),),
        )
    ]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        payable = _local(c, "Account:33", "fin_accounts")
        assert c.execute("SELECT status FROM fin_bills WHERE number='B-12'").fetchone()[0] == "paid"
        # The bill credited its own payable account, so the payment debits that one; the default is left alone.
        assert c.execute("SELECT SUM(amount) FROM fin_lines WHERE account_id=?", (payable,)).fetchone()[0] == 0
        assert (
            c.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM fin_lines WHERE account_id=?", (account(c, "2000"),)
            ).fetchone()[0]
            == 0
        )


def test_a_bill_recovered_from_its_lost_answer_keeps_the_tags_its_local_write_carried(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    key = "bill.create:adopt-tags"
    with books.transaction() as c:
        body = {
            "party": _local(c, "Vendor:9", "fin_contacts"),
            "number": "B-77",
            "day": "2026-10-05",
            "due": "2026-11-05",
            "memo": "",
            "lines": [
                {
                    "account_id": _local(c, "Account:2", "fin_accounts"),
                    "amount": 1500,
                    "description": "seats",
                    "tags": {"team": "eng"},
                }
            ],
        }
        SK.outbox_add(c, connection_id=cid, action_id="", op="bill.create", payload=body, key=key, by=OWNER, at=AT)
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "0", reference=M.reference(key)),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="2026-11-05",
            total=1500,
            lines=(M.EntryLine("Account:2", 1500, description="seats"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        entry = c.execute("SELECT entry_id FROM fin_bills WHERE number='B-77'").fetchone()[0]
        # The provider's record carries no tags; the tags the local write named stay on its line.
        assert _line_tags(c, entry, _local(c, "Account:2", "fin_accounts")) == ["eng"]


def _bank_rows(c: sqlite3.Connection, code: str, name: str, rows: list[tuple[int, str]]) -> None:
    """One bank account on the chart line `code`, and a new bank row on it for each (amount, day): what the bank feed
    brings in."""
    money = SL.new_id()
    book = SL.book(c)
    c.execute(
        "INSERT INTO fin_money_accounts(id, book_id, kind, name, provider, account_id, created_at, created_by) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (money, book.id, "bank", name, "mercury", account(c, code), AT, OWNER),
    )  # type: ignore[union-attr]
    for amount, day in rows:
        fid = SL.new_id()
        c.execute(
            "INSERT INTO fin_feed_txns(id, money_account_id, provider_id, txn_date, amount, currency, counterparty, "
            "status, created_at, created_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (fid, money, f"txn-{fid[:8]}", day, amount, book.base_currency, name, "new", AT, OWNER),
        )  # type: ignore[union-attr]


def _bank_on(c: sqlite3.Connection, code: str, amount: int, day: str, name: str) -> None:
    """A bank account on the chart line `code`, and one new bank row on it (what the bank feed brings in)."""
    _bank_rows(c, code, name, [(amount, day)])


def test_a_payroll_expense_account_is_private_when_it_is_imported_and_so_is_its_salary_line(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["accounts"].append(
        M.ChartAccount(M.Ext("Account", "7", "1"), "6200", "Payroll expenses", "expense", payroll=True)
    )
    fake.records["entries"] = [journal(71, 1, "2026-10-05", 123456, debit="Account:7", credit="Account:1")]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        payroll = _local(c, "Account:7", "fin_accounts")
        private = SA.private_lines(c)
        assert payroll in private and private[payroll].others_see == "totals"
        entry = _entry_of(c, "JournalEntry:71")
        assert (
            c.execute("SELECT amount FROM fin_lines WHERE entry_id=? AND account_id=?", (entry, payroll)).fetchone()[0]
            == 123456
        )


def test_a_teammate_who_cannot_see_a_bill_is_refused_as_for_a_missing_bill_and_learns_nothing_of_it(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    fake.records["documents"] = [_bill(12, 1, 1500)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        bill = _local(c, "Bill:12", "fin_bills")
        bank = account(c, "1000")
        assert act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.ap"}).status == "committed"
        assert (
            act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "bs_lines", "account_ids": [bank]}).status
            == "committed"
        )
        hidden = act(c, "human:dan", "bill_mark_paid", {"bill_id": bill, "account_id": bank})
        missing = act(c, "human:dan", "bill_mark_paid", {"bill_id": "no-such-bill", "account_id": bank})
        assert (hidden.status, hidden.code, hidden.reason) == (missing.status, missing.code, missing.reason)
        assert (hidden.status, hidden.code) == ("failed", "not_found")
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op='payment.bill'").fetchone()[0] == 0


def test_a_zero_amount_is_refused_for_a_mirrored_payment_and_write_off_and_never_means_the_balance(books):
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [_bill(12, 1, 1500), _invoice(13, 1, 10000)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        bill, inv, bank = _local(c, "Bill:12", "fin_bills"), _local(c, "Invoice:13", "fin_invoices"), account(c, "1000")
        for kind, payload in (
            ("bill_mark_paid", {"bill_id": bill, "amount": 0, "account_id": bank}),
            ("bill_mark_paid", {"bill_id": bill, "amount": -500, "account_id": bank}),
            ("invoice_record_payment", {"invoice_id": inv, "amount": 0, "account_id": bank}),
            ("invoice_write_off", {"invoice_id": inv, "amount": 0, "account_id": account(c, "6100")}),
        ):
            refused = act(c, OWNER, kind, payload)
            assert (refused.status, refused.code) == ("failed", "invalid"), (kind, refused)
        assert (
            c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op LIKE 'payment.%' OR op LIKE 'writeoff.%'").fetchone()[0]
            == 0
        )
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": bill, "account_id": bank}).status == "committed"


def test_a_deny_rule_on_a_team_tag_stops_a_bill_made_here_in_mirror_mode_as_it_does_natively(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        rule = act(
            c,
            OWNER,
            "rule_create",
            {
                "name": "No eng bills",
                "when": {"kind": "bill_create", "tags.team": "eng"},
                "outcome": {"outcome": "deny", "reason": "eng bills wait"},
                "examples": [
                    {"input": {"kind": "bill_create", "tags.team": "eng"}, "expect": "deny"},
                    {"input": {"kind": "bill_create", "tags.team": "web"}, "expect": "allow"},
                ],
            },
        )
        assert rule.status == "committed", rule
        refused = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-78",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [
                    {"account_id": account(c, "6100"), "amount": 1500, "description": "seats", "tags": {"team": "eng"}}
                ],
            },
        )
        assert (refused.status, refused.reason) == ("denied", "eng bills wait")
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op='bill.create'").fetchone()[0] == 0


def test_both_legs_of_an_imported_transfer_match_the_one_entry_and_neither_blocks_the_other(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["accounts"].append(acct(4, "1150", "Savings", "asset"))
    fake.records["entries"] = [journal(70, 1, "2026-10-05", 2500, debit="Account:4", credit="Account:1")]
    cid = _connection(books)
    with books.transaction() as c:
        assert (
            act(c, OWNER, "account_create", {"code": "1150", "name": "Savings", "type": "asset"}).status == "committed"
        )
        _bank_on(c, "1000", -2500, "2026-10-05", "Checking")
        _bank_on(c, "1150", 2500, "2026-10-05", "Savings")
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        entry = _entry_of(c, "JournalEntry:70")
        rows = c.execute("SELECT status, entry_id FROM fin_feed_txns ORDER BY amount").fetchall()
        assert [tuple(r) for r in rows] == [("matched", entry), ("matched", entry)]
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0] == 0


def test_wages_paid_through_a_quickbooks_payroll_liability_hide_their_bank_row_from_a_bank_line_viewer(books):
    fake = FakeBooks()
    _chart(fake)
    base = {"SyncToken": "1", "Active": True}
    fake.records["accounts"] += [
        Q.account_record(
            {
                **base,
                "Id": "7",
                "Name": "Wages",
                "AcctNum": "6200",
                "AccountType": "Expense",
                "AccountSubType": "PayrollExpenses",
            }
        ),
        Q.account_record(
            {
                **base,
                "Id": "8",
                "Name": "Wages payable",
                "AcctNum": "2150",
                "AccountType": "Other Current Liability",
                "AccountSubType": "PayrollClearing",
            }
        ),
    ]
    fake.records["entries"] = [
        journal(71, 1, "2026-10-05", 123456, debit="Account:7", credit="Account:8"),
        journal(72, 1, "2026-10-12", 123456, debit="Account:8", credit="Account:1"),
    ]
    cid = _connection(books)
    with books.transaction() as c:
        _bank_on(c, "1000", -123456, "2026-10-12", "Gusto")
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        bank = account(c, "1000")
        assert (
            act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "bs_lines", "account_ids": [bank]}).status
            == "committed"
        )
    with books.read() as c:

        def amounts(who: str) -> list[int]:
            return [int(r["amount"]) for r in FR.transactions(c, who, at=AT)["rows"] if r["kind"] == "feed"]

        assert -123456 in amounts(OWNER)
        assert -123456 not in amounts("human:cara")
        assert c.execute("SELECT status FROM fin_feed_txns").fetchone()[0] == "matched"


def _pay_run(books: Any) -> str:
    """Wages (6200) accrue to payroll clearing (2150) and clear to the bank (1000) through a QuickBooks import."""
    fake = FakeBooks()
    _chart(fake)
    base = {"SyncToken": "1", "Active": True}
    fake.records["accounts"] += [
        Q.account_record(
            {
                **base,
                "Id": "7",
                "Name": "Wages",
                "AcctNum": "6200",
                "AccountType": "Expense",
                "AccountSubType": "PayrollExpenses",
            }
        ),
        Q.account_record(
            {
                **base,
                "Id": "8",
                "Name": "Wages payable",
                "AcctNum": "2150",
                "AccountType": "Other Current Liability",
                "AccountSubType": "PayrollClearing",
            }
        ),
    ]
    fake.records["entries"] = [
        journal(71, 1, "2026-10-05", 123456, debit="Account:7", credit="Account:8"),
        journal(72, 1, "2026-10-12", 123456, debit="Account:8", credit="Account:1"),
    ]
    cid = _connection(books)
    with books.transaction() as c:
        _bank_on(c, "1000", -123456, "2026-10-12", "Gusto")
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    return cid


def test_a_payroll_liability_balance_shows_on_the_sheet_but_its_entries_do_not_without_detail(books):
    _pay_run(books)
    with books.transaction() as c:
        assert act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "balance_sheet"}).status == "committed"
    with books.read() as c:

        def line(who: str) -> dict[str, Any]:
            sheet = FR.balance_sheet(c, who, as_of="2026-10-06", at=AT)
            return next(r for kind in ("assets", "liabilities", "equity") for r in sheet[kind] if r["code"] == "2150")

        owner, cara = line(OWNER), line("human:cara")
        assert owner["balance"] == cara["balance"] == 123456  # a balance sheet grant sees whole balances (§7.5)
        assert owner["entry_sources"] and cara["entry_sources"] == [] and cara["sources"] == []  # no line detail


def test_an_accountant_granted_full_detail_on_wages_and_clearing_sees_the_clearing_entries(books):
    _pay_run(books)
    with books.transaction() as c:
        assert act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "balance_sheet"}).status == "committed"
        bank = act(c, OWNER, "private_lines_set", {"account_id": account(c, "1000"), "private": True})
        assert (bank.status, bank.code) == ("failed", "invalid")  # bank accounts keep their fixed rules
    with books.read() as c:
        assert FR.line_detail(c, "human:dan", account(c, "2150"), "2026-10-01", "2026-10-31", at=AT)["entries"] == []
    with books.transaction() as c:
        for code in ("6200", "2150"):
            granted = act(
                c,
                OWNER,
                "private_lines_set",
                {"account_id": account(c, code), "private": True, "others_see": "totals", "full_detail": ["human:dan"]},
            )
            assert granted.status == "committed", granted.reason
    with books.read() as c:
        entries = FR.line_detail(c, "human:dan", account(c, "2150"), "2026-10-01", "2026-10-31", at=AT)["entries"]
        assert sorted(int(e["amount"]) for e in entries) == [-123456, 123456]


def test_a_card_account_stays_refused_as_private_even_on_a_liability_line(books):
    _pay_run(books)
    with books.transaction() as c:
        book_id = SL.book(c).id  # type: ignore[union-attr]
        c.execute(
            "INSERT INTO fin_money_accounts(id, book_id, kind, name, provider, account_id, created_at, "
            "created_by) VALUES(?,?,?,?,?,?,?,?)",
            (SL.new_id(), book_id, "card_program", "Card", "mercury", account(c, "2150"), AT, OWNER),
        )
        refused = act(c, OWNER, "private_lines_set", {"account_id": account(c, "2150"), "private": True})
        assert (refused.status, refused.code) == ("failed", "invalid")  # a card's line follows its fixed rules


_TEAM_RULE = {
    "name": "No eng bills",
    "when": {"kind": "bill_create", "tags.team": "eng"},
    "outcome": {"outcome": "deny", "reason": "eng bills wait"},
    "examples": [
        {"input": {"kind": "bill_create", "tags.team": "eng"}, "expect": "deny"},
        {"input": {"kind": "bill_create", "tags.team": "web"}, "expect": "allow"},
    ],
}


def _two_team_lines(c: sqlite3.Connection) -> list[dict[str, Any]]:
    """A bill whose first line is web and whose second is eng: a rule on eng must see the second line too."""
    return [
        {"account_id": account(c, "6100"), "amount": 1000, "description": "web seats", "tags": {"team": "web"}},
        {"account_id": account(c, "6100"), "amount": 500, "description": "eng seats", "tags": {"team": "eng"}},
    ]


def test_a_deny_rule_on_a_team_tag_stops_a_bill_with_any_line_on_that_team_in_mirror_mode(books):
    fake = FakeBooks()
    _chart(fake)
    _vendor(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        assert act(c, OWNER, "rule_create", _TEAM_RULE).status == "committed"
        refused = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-79",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": _two_team_lines(c),
            },
        )
        assert (refused.status, refused.reason) == ("denied", "eng bills wait")
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op='bill.create'").fetchone()[0] == 0


def test_a_deny_rule_on_a_team_tag_stops_a_native_bill_with_any_line_on_that_team(books):
    with books.transaction() as c:
        vendor = str(act(c, OWNER, "contact_create", {"name": "Acme Parts", "kind": "vendor"}).result["contact_id"])
        assert act(c, OWNER, "rule_create", _TEAM_RULE).status == "committed"
        refused = act(
            c,
            OWNER,
            "bill_create",
            {"vendor_id": vendor, "bill_date": "2026-10-05", "due_date": "2026-11-05", "lines": _two_team_lines(c)},
        )
        assert (refused.status, refused.reason) == ("denied", "eng bills wait")


def test_a_reimport_does_not_make_an_account_private_again_once_the_owner_has_made_it_public(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["accounts"].append(
        M.ChartAccount(M.Ext("Account", "7", "1"), "6200", "Wages", "expense", payroll=True)
    )
    fake.records["entries"] = [journal(71, 1, "2026-10-05", 123456, debit="Account:7", credit="Account:1")]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        wages = _local(c, "Account:7", "fin_accounts")
        assert act(c, OWNER, "private_lines_set", {"account_id": wages, "private": False}).status == "committed"
    fake.changes = [M.ChartAccount(M.Ext("Account", "7", "2"), "6200", "Wages and salaries", "expense", payroll=True)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert c.execute("SELECT name FROM fin_accounts WHERE id=?", (wages,)).fetchone()[0] == "Wages and salaries"
        assert wages not in SA.private_lines(c)


def test_two_transfers_on_one_account_in_one_journal_each_match_their_own_leg_and_a_second_pass_keeps_them(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["accounts"].append(acct(4, "1150", "Savings", "asset"))
    fake.records["entries"] = [
        M.Journal(
            M.Ext("JournalEntry", "80", "1"),
            "2026-10-05",
            "Acme Software",
            "sync",
            (
                M.EntryLine("Account:4", 2500),
                M.EntryLine("Account:1", -2500),
                M.EntryLine("Account:4", 3000),
                M.EntryLine("Account:1", -3000),
            ),
        )
    ]
    cid = _connection(books)
    with books.transaction() as c:
        assert (
            act(c, OWNER, "account_create", {"code": "1150", "name": "Savings", "type": "asset"}).status == "committed"
        )
        _bank_rows(c, "1000", "Checking", [(-2500, "2026-10-05"), (-3000, "2026-10-05")])
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        entry = _entry_of(c, "JournalEntry:80")
        rows = c.execute("SELECT amount, status, entry_id FROM fin_feed_txns ORDER BY amount").fetchall()
        assert [tuple(r) for r in rows] == [(-3000, "matched", entry), (-2500, "matched", entry)]
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0] == 0


def test_a_revised_transfer_keeps_each_bank_row_on_its_own_leg_of_the_new_entry(books):
    fake = FakeBooks()
    _chart(fake)
    fake.records["accounts"].append(acct(4, "1150", "Savings", "asset"))

    def transfers(rev: int) -> M.Journal:
        return M.Journal(
            M.Ext("JournalEntry", "80", str(rev)),
            "2026-10-05",
            "Acme Software",
            "sync",
            (
                M.EntryLine("Account:4", 2500),
                M.EntryLine("Account:1", -2500),
                M.EntryLine("Account:4", 3000),
                M.EntryLine("Account:1", -3000),
            ),
        )

    fake.records["entries"] = [transfers(1)]
    cid = _connection(books)
    with books.transaction() as c:
        made = act(c, OWNER, "account_create", {"code": "1150", "name": "Savings", "type": "asset"})
        assert made.status == "committed"
        _bank_rows(c, "1000", "Checking", [(-2500, "2026-10-05"), (-3000, "2026-10-05")])
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    fake.changes = [transfers(2)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        new = _entry_of(c, "JournalEntry:80")
        checking = _local(c, "Account:1", "fin_accounts")
        leg = {
            int(r[1]): str(r[0])
            for r in c.execute("SELECT id, amount FROM fin_lines WHERE entry_id=? AND account_id=?", (new, checking))
        }
        rows = [
            tuple(r)
            for r in c.execute(
                "SELECT amount, status, entry_id, entry_line_id FROM fin_feed_txns ORDER BY amount"
            ).fetchall()
        ]
        assert rows == [(-3000, "matched", new, leg[-3000]), (-2500, "matched", new, leg[-2500])]
        assert c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0] == 0


def test_a_revised_journal_with_two_equal_legs_gives_each_bank_row_its_own_replacement_leg(books):
    fake = FakeBooks()
    _chart(fake)

    def pair(rev: int) -> M.Journal:
        return M.Journal(
            M.Ext("JournalEntry", "81", str(rev)),
            "2026-10-05",
            "Acme Software",
            "sync",
            (
                M.EntryLine("Account:2", 2500),
                M.EntryLine("Account:1", -2500),
                M.EntryLine("Account:2", 2500),
                M.EntryLine("Account:1", -2500),
            ),
        )

    fake.records["entries"] = [pair(1)]
    cid = _connection(books)
    with books.transaction() as c:
        _bank_rows(c, "1000", "Checking", [(-2500, "2026-10-05"), (-2500, "2026-10-05"), (-2500, "2026-10-05")])
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    fake.changes = [pair(2)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        new = _entry_of(c, "JournalEntry:81")
        checking = _local(c, "Account:1", "fin_accounts")
        legs = sorted(
            str(r[0])
            for r in c.execute("SELECT id FROM fin_lines WHERE entry_id=? AND account_id=?", (new, checking)).fetchall()
        )
        matched = sorted(
            str(r[0]) for r in c.execute("SELECT entry_line_id FROM fin_feed_txns WHERE status='matched'").fetchall()
        )
        assert len(legs) == 2 and matched == legs  # each row on its own leg, none shared
        assert [str(r[0]) for r in c.execute("SELECT status FROM fin_feed_txns WHERE status='new'").fetchall()] == [
            "new"
        ]


def _invoice_mirror(books: Any, total: int) -> tuple[FakeBooks, str, str]:
    """A mirrored book holding one invoice to Customer:4, sent to the provider; its connection and local id."""
    fake = FakeBooks()
    _chart(fake)
    _customer(fake)
    fake.records["documents"] = [_invoice(12, 1, total)]
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        inv = _local(c, "Invoice:12", "fin_invoices")
    return fake, cid, inv


def test_two_payment_requests_before_a_sync_cannot_both_take_the_same_invoice_balance(books):
    fake, cid, inv = _invoice_mirror(books, 2000)
    with books.transaction() as c:
        first = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")})
        second = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")})
    assert first.status == "committed"
    assert (second.status, second.code) == ("failed", "invalid")
    assert _drain(books, fake, cid, now=LATER) == []
    assert [body["total"] for name, body, _ in fake.sent if name == "payment.invoice"] == [2000]
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )


def test_two_partial_payments_before_a_sync_cannot_take_more_than_the_invoice_owes(books):
    fake, cid, inv = _invoice_mirror(books, 2000)
    with books.transaction() as c:
        bank = account(c, "1000")
        first = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": bank, "amount": 1200})
        over = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": bank, "amount": 1200})
        rest = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": bank, "amount": 800})
    assert [first.status, over.status, rest.status] == ["committed", "failed", "committed"]
    assert over.code == "invalid"
    assert _drain(books, fake, cid, now=LATER) == []
    assert sorted(body["total"] for name, body, _ in fake.sent if name == "payment.invoice") == [800, 1200]
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )


def test_a_write_off_holds_its_amount_against_a_payment_requested_before_it_is_sent(books):
    fake, cid, inv = _invoice_mirror(books, 2000)
    with books.transaction() as c:
        off = act(c, OWNER, "invoice_write_off", {"invoice_id": inv, "amount": 1200, "account_id": account(c, "6100")})
        over = act(
            c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000"), "amount": 1000}
        )
        rest = act(
            c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000"), "amount": 800}
        )
    assert [off.status, over.status, rest.status] == ["committed", "failed", "committed"]
    assert over.code == "invalid"


def test_a_queued_payment_the_balance_no_longer_covers_when_it_goes_out_is_refused_and_never_sent(books):
    fake, cid, inv = _invoice_mirror(books, 2000)
    with books.transaction() as c:
        assert (
            act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")}).status
            == "committed"
        )
    with books.transaction() as c:  # a sync takes the balance meanwhile
        SAP.update(c, "fin_invoices", inv, {"amount_paid": 2000, "status": "paid"})
    assert _drain(books, fake, cid, now=LATER) == []
    assert [name for name, _, _ in fake.sent if name == "payment.invoice"] == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, unknown FROM fin_outbox WHERE op='payment.invoice'").fetchone()) == (
            "failed",
            0,
        )


def test_a_payment_the_provider_refused_gives_its_amount_back(books):
    fake, cid, inv = _invoice_mirror(books, 2000)
    with books.transaction() as c:
        assert (
            act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")}).status
            == "committed"
        )
    fake.replies.append(mirror.Sent(False, final=True, error="the provider refused the payment"))
    assert _drain(books, fake, cid, now=LATER) == ["payment.invoice: the provider refused the payment"]
    with books.transaction() as c:
        again = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")})
    assert again.status == "committed"
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, amount_paid FROM fin_invoices WHERE id=?", (inv,)).fetchone()) == (
            "paid",
            2000,
        )


def test_a_payment_the_provider_could_not_rule_out_keeps_its_amount_held(books):
    fake, cid, inv = _invoice_mirror(books, 2000)
    with books.transaction() as c:
        assert (
            act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")}).status
            == "committed"
        )
    fake.replies.append(mirror.Sent(False, final=True, unknown=True, error="the provider did not answer"))
    assert _drain(books, fake, cid, now=LATER) == ["payment.invoice: the provider did not answer"]
    with books.transaction() as c:
        again = act(c, OWNER, "invoice_record_payment", {"invoice_id": inv, "account_id": account(c, "1000")})
    assert (again.status, again.code) == ("failed", "invalid")
    with books.read() as c:
        assert tuple(c.execute("SELECT status, unknown FROM fin_outbox WHERE op='payment.invoice'").fetchone()) == (
            "failed",
            1,
        )


def _granted_then_stopped(books: Any, monkeypatch: Any, disconnect: list[Any]) -> tuple[str, HQ]:
    """A QuickBooks books connection that holds a grant, mirrored and read through, then switched back to native."""
    hq = HQ(claim=[tokens("acc-1", "ref-1")], disconnect=disconnect)
    monkeypatch.setattr(books_link, "_call", hq)
    cid = books_link.connect_claim(
        books,
        books.credential_vault,
        LINK,
        provider="quickbooks",
        company_id=COMPANY,
        claim_id="clm-s",
        name="Acme books",
        by=OWNER,
        now=AT,
    )
    with books.transaction() as c:
        SL.set_book_mode(c, SL.book(c).id, "mirror", cid)  # type: ignore[union-attr]
        SX.set_mirror_state(c, cid, {"backfill": {entity: {"done": True} for entity in M.BOOK_ENTITIES["quickbooks"]}})
        c.execute("UPDATE fin_connections SET last_ok_at=? WHERE id=?", (AT, cid))
    with books.transaction() as c:
        assert act(c, OWNER, "mirror_stop", {}).status == "committed"
    monkeypatch.setattr(hook_relay, "link_of", lambda c, vault, settings: LINK)
    return cid, hq


def test_a_stopped_book_loses_its_trigger_and_the_next_pass_takes_its_grant_off(books, monkeypatch):
    cid, hq = _granted_then_stopped(books, monkeypatch, disconnect=[{"ok": True}])
    with books.read() as c:
        assert c.execute("SELECT deleted_at IS NOT NULL FROM triggers WHERE id=?", (cid,)).fetchone()[0] == 1
        assert SX.books_settings(c, cid)["refresh"]  # the grant is still held until the pass
        assert [row[0] for row in SX.books_connections(c)] == []
    assert books_sync.pass_once(books, books.credential_vault, None, now=AT) == []
    assert hq.calls[-1] == ("oauth/quickbooks/disconnect", {"company_id": COMPANY, "refresh_token": "ref-1"})
    with books.read() as c:
        assert not SX.books_settings(c, cid).get("refresh") and not SX.books_settings(c, cid).get("access")
        assert SX.stopped_books_grants(c) == []


def test_a_grant_HQ_does_not_take_off_is_tried_again_on_the_next_pass(books, monkeypatch):
    cid, hq = _granted_then_stopped(
        books, monkeypatch, disconnect=[books_link.BrokerFailed("revoke_failed"), {"ok": True}]
    )
    problems = books_sync.pass_once(books, books.credential_vault, None, now=AT)
    assert len(problems) == 1 and "revoke_failed" in problems[0]
    with books.read() as c:
        assert SX.books_settings(c, cid).get("refresh")  # kept while HQ has not taken it off
    assert books_sync.pass_once(books, books.credential_vault, None, now=AT) == []
    with books.read() as c:
        assert not SX.books_settings(c, cid).get("refresh")
    assert [path for path, _ in hq.calls].count("oauth/quickbooks/disconnect") == 2


# Shared records in a mirrored book (spec §4.4 and §10): QuickBooks items, departments, classes and jobs come in once,
# transactions carry their location, class, job and item, renames and deletions change the records without reversing
# an entry, and what the books send carries the same references back to the provider.
def _records(fake: FakeBooks) -> None:
    """Accounts, a vendor and a customer, and a QuickBooks item, department, class and job (a job of customer 4)."""
    fake.records["accounts"] = [
        acct(1, "1000", "Bank", "asset"),
        acct(2, "6100", "Software"),
        acct(3, "4000", "Consulting", "income"),
    ]
    fake.records["parties"] = [
        M.Party(M.Ext("Vendor", "9", "1"), "Acme Software", "vendor"),
        M.Party(M.Ext("Customer", "4", "1"), "Beta Client", "customer"),
    ]
    fake.records["records"] = [
        M.Item(
            M.Ext("Item", "5", "1"), "Consulting", kind="service", price=15000, income="Account:3", expense="Account:2"
        ),
        M.Location(M.Ext("Department", "3", "1"), "Austin"),
        M.Dimension(M.Ext("Class", "7", "1"), "Field"),
        M.Project(M.Ext("Project", "12", "1"), "Kitchen remodel", customer="Customer:4"),
    ]


def _bill_records(total: int = 1500, rev: str = "1") -> M.Document:
    """A bill from Acme whose one line is for the item, in the department, class and job."""
    tags = (("location", "Department:3"), ("class", "Class:7"), ("project", "Customer:12"))
    return M.Document(
        M.Ext("Bill", "77", rev),
        party="Vendor:9",
        number="B-77",
        day="2026-10-05",
        due="2026-11-05",
        total=total,
        lines=(M.EntryLine("Account:2", total, description="seats", key="7", tags=tags, item="Item:5"),),
    )


def _counts(store: Any) -> tuple[int, int, int, int, int]:
    """Rows in the item, department, class and job records, and external refs."""
    with store.read() as c:

        def n(sql: str) -> int:
            return int(c.execute(sql).fetchone()[0])

        return (
            n("SELECT COUNT(*) FROM items"),
            n("SELECT COUNT(*) FROM locations"),
            n("SELECT COUNT(*) FROM fin_dimensions WHERE kind='class'"),
            n("SELECT COUNT(*) FROM projects"),
            n("SELECT COUNT(*) FROM fin_external_refs"),
        )


def test_a_failed_read_of_the_records_resumes_where_it_stopped_and_a_rerun_makes_no_duplicates(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    fake.fail.add(("records", 3))
    problems = [p for _ in range(12) for p in mirror.sync_once(books, fake, cid, AT, size=2)]
    assert problems == ["backfill records from 3: the provider is down"]
    assert _counts(books) == (1, 1, 1, 1, 9)
    assert _drain(books, fake, cid) == []
    assert _counts(books) == (1, 1, 1, 1, 9)


def test_an_imported_bill_carries_its_location_class_job_and_item_and_its_books_balance(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["documents"] = [_bill_records()]
    cid = _connection(books)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        bill = _local(c, "Bill:77", "fin_bills")
        location, cls = _local(c, "Department:3", "locations"), _local(c, "Class:7", "fin_dimensions")
        job, item = _local(c, "Project:12", "projects"), _local(c, "Item:5", "items")
        row = c.execute("SELECT item_id, tags FROM fin_bill_lines WHERE bill_id=?", (bill,)).fetchone()
        assert row[0] == item
        assert json.loads(row[1]) == {"location": location, "class": cls, "project": job}
        entry = str(c.execute("SELECT entry_id FROM fin_bills WHERE id=?", (bill,)).fetchone()[0])
        tags = {
            str(k): str(v)
            for k, v in c.execute(
                "SELECT t.kind, t.value FROM fin_line_tags t JOIN fin_lines l ON l.id=t.line_id "
                "WHERE l.entry_id=? AND l.account_id=? AND t.kind!='team'",
                (entry, _local(c, "Account:2", "fin_accounts")),
            )
        }
        assert tags == {"location": location, "class": cls, "project": job}
        assert c.execute("SELECT SUM(amount) FROM fin_lines WHERE entry_id=?", (entry,)).fetchone()[0] == 0


def test_an_invoice_to_a_job_is_to_its_parent_customer_and_its_lines_are_tagged_with_the_job(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Invoice", "30", "1"),
            party="Customer:12",
            number="I-30",
            day="2026-10-06",
            due="2026-11-06",
            total=1500,
            lines=(M.EntryLine("Account:3", 1500, description="work", key="8", item="Item:5"),),
        )
    ]
    cid = _connection(books)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        invoice = _local(c, "Invoice:30", "fin_invoices")
        assert c.execute("SELECT customer_id FROM fin_invoices WHERE id=?", (invoice,)).fetchone()[0] == _local(
            c, "Customer:4", "fin_contacts"
        )
        tags = json.loads(c.execute("SELECT tags FROM fin_invoice_lines WHERE invoice_id=?", (invoice,)).fetchone()[0])
        assert tags == {"project": _local(c, "Project:12", "projects")}


def test_an_invoice_or_estimate_line_on_another_customers_job_is_refused_and_one_on_its_own_customers_job_is_taken(
    books,
):
    fake = FakeBooks()
    _records(fake)
    fake.records["parties"].append(M.Party(M.Ext("Customer", "8", "1"), "Gamma Client", "customer"))
    fake.records["records"].append(M.Project(M.Ext("Project", "13", "1"), "Warehouse", customer="Customer:8"))
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        beta = _local(c, "Customer:4", "fin_contacts")
        kitchen, warehouse = _local(c, "Project:12", "projects"), _local(c, "Project:13", "projects")
        outbox = c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0]

        def line(job: str) -> list[dict[str, Any]]:
            return [{"account_id": account(c, "4000"), "amount": 1500, "description": "work", "tags": {"project": job}}]

        refused = act(
            c, OWNER, "invoice_create", {"customer_id": beta, "invoice_date": "2026-10-06", "lines": line(warehouse)}
        )
        assert (refused.status, refused.code) == ("failed", "invalid"), refused
        assert "belongs to another customer" in refused.reason
        refused = act(
            c, OWNER, "estimate_create", {"customer_id": beta, "estimate_date": "2026-10-06", "lines": line(warehouse)}
        )
        assert (refused.status, refused.code) == ("failed", "invalid"), refused
        assert c.execute("SELECT COUNT(*) FROM fin_outbox").fetchone()[0] == outbox
        assert (
            act(
                c, OWNER, "invoice_create", {"customer_id": beta, "invoice_date": "2026-10-06", "lines": line(kitchen)}
            ).status
            == "committed"
        )


def test_a_renamed_or_deactivated_record_updates_in_location_and_reverses_nothing(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["documents"] = [_bill_records()]
    cid = _connection(books)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        entries = c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0]
        item = _local(c, "Item:5", "items")
    fake.changes = [
        M.Item(
            M.Ext("Item", "5", "2"),
            "Advisory",
            kind="service",
            price=20000,
            income="Account:3",
            expense="Account:2",
            active=False,
        ),
        M.Location(M.Ext("Department", "3", "2"), "Austin HQ"),
        M.Dimension(M.Ext("Class", "7", "2"), "Field", active=False),
        M.Ext("Customer", "12", "2", True),  # the job is deleted at the provider
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        row = c.execute("SELECT name, price, archived_at IS NULL FROM items WHERE id=?", (item,)).fetchone()
        assert tuple(row) == ("Advisory", 20000, 0)
        assert (
            c.execute("SELECT name FROM locations WHERE id=?", (_local(c, "Department:3", "locations"),)).fetchone()[0]
            == "Austin HQ"
        )
        assert (
            c.execute(
                "SELECT active FROM fin_dimensions WHERE id=?", (_local(c, "Class:7", "fin_dimensions"),)
            ).fetchone()[0]
            == 0
        )
        assert (
            c.execute(
                "SELECT archived_at IS NULL FROM projects WHERE id=?", (_local(c, "Project:12", "projects"),)
            ).fetchone()[0]
            == 0
        )
        assert c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0] == entries
        assert (
            c.execute(
                "SELECT status FROM fin_entries WHERE id=(SELECT entry_id FROM fin_bills WHERE number='B-77')"
            ).fetchone()[0]
            == "posted"
        )


def test_a_bill_made_here_is_sent_with_its_location_class_job_and_item_and_booked_once_the_provider_confirms(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        tags = {
            "location": _local(c, "Department:3", "locations"),
            "class": _local(c, "Class:7", "fin_dimensions"),
            "project": _local(c, "Project:12", "projects"),
        }
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-78",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [
                    {"item_id": _local(c, "Item:5", "items"), "amount": 1500, "description": "seats", "tags": tags}
                ],
            },
        )
        assert made.status == "committed", made
        assert c.execute("SELECT COUNT(*) FROM fin_bills").fetchone()[0] == 0
    assert _drain(books, fake, cid, now=LATER) == []
    body = _sent(fake, "bill.create")
    assert body["lines"] == [
        {
            "account": "Account:2",
            "amount": 1500,
            "description": "seats",
            "item": "Item:5",
            "item_code": "Consulting",
            "location": "Department:3",
            "class": "7",
            "project": "Customer:12",
        }
    ]
    out = Q.bill_body(body)
    assert out["DepartmentRef"] == {"value": "3"}
    assert out["Line"][0]["ItemBasedExpenseLineDetail"] == {
        "ItemRef": {"value": "5"},
        "Qty": 1,
        "UnitPrice": "15.00",
        "ClassRef": {"value": "7"},
        "CustomerRef": {"value": "12"},
    }
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_bills WHERE number='B-78'").fetchone()[0] == 1


def test_a_quickbooks_revision_gives_a_bill_line_the_item_it_names_and_no_other(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-79",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [{"item_id": item, "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="77", revision="1", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER) == []

    def line_item() -> str | None:
        with books.read() as c:
            return c.execute(
                "SELECT l.item_id FROM fin_bill_lines l JOIN fin_bills b ON b.id = l.bill_id WHERE b.number='B-79'"
            ).fetchone()[0]

    assert line_item() == item
    # QuickBooks revises the bill and its line still names the item: the line keeps it
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "2"),
            party="Vendor:9",
            number="B-79",
            day="2026-10-05",
            due="2026-11-05",
            total=1600,
            lines=(M.EntryLine("Account:2", 1600, description="seats", key="L1", item="Item:5"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.read() as c:
        assert c.execute("SELECT total FROM fin_bills WHERE number='B-79'").fetchone()[0] == 1600
    assert line_item() == item
    # a revision whose line names no item leaves the line with none: QuickBooks states the item of each line
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "3"),
            party="Vendor:9",
            number="B-79",
            day="2026-10-05",
            due="2026-11-05",
            total=1600,
            lines=(M.EntryLine("Account:2", 1600, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    assert line_item() is None


def test_a_mirrored_sale_of_an_inventory_item_posts_its_income_and_no_cost_of_goods_sold(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["accounts"] += [acct(4, "9300", "Inventory", "asset"), acct(5, "9500", "Cost of goods sold")]
    fake.records["records"] = [
        M.Item(
            M.Ext("Item", "6", "1"),
            "Widget",
            kind="inventory",
            income="Account:3",
            expense="Account:5",
            asset="Account:4",
        )
    ]
    fake.records["documents"] = [
        M.Document(
            M.Ext("Invoice", "31", "1"),
            party="Customer:4",
            number="I-31",
            day="2026-10-06",
            due="2026-11-06",
            total=2000,
            lines=(M.EntryLine("Account:3", 2000, description="widget", key="9", item="Item:6"),),
        )
    ]
    cid = _connection(books)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_invoices WHERE number='I-31'").fetchone()[0] == 1
        cogs = c.execute(
            "SELECT COUNT(*) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE a.code='9500'"
        ).fetchone()[0]
        assert cogs == 0


def test_a_lines_own_class_is_sent_ahead_of_a_class_its_team_maps_to():
    assert M.class_refs({"team": "eng"}, {"team": {"eng": "99"}}) == {"team": "99"}
    assert M.class_refs({"team": "eng"}, {"team": {"eng": "99"}}, own="7") == {"class": "7"}


def test_quickbooks_items_departments_classes_and_jobs_map_to_their_records_and_a_plain_customer_stays_a_party():
    item = {
        "Id": "5",
        "SyncToken": "2",
        "Name": "Consulting",
        "Type": "Service",
        "UnitPrice": 150,
        "IncomeAccountRef": {"value": "33"},
        "ExpenseAccountRef": {"value": "44"},
        "Active": False,
    }
    assert Q.records("Item", [item]) == [
        M.Item(
            M.Ext("Item", "5", "2"),
            "Consulting",
            kind="service",
            price=15000,
            income="Account:33",
            expense="Account:44",
            active=False,
        )
    ]
    assert Q.records("Department", [{"Id": "3", "SyncToken": "1", "Name": "Austin"}]) == [
        M.Location(M.Ext("Department", "3", "1"), "Austin")
    ]
    job = {"Id": "12", "SyncToken": "1", "DisplayName": "Kitchen remodel", "Job": True, "ParentRef": {"value": "4"}}
    customer = {"Id": "4", "SyncToken": "3", "DisplayName": "Beta Client", "Job": False}
    website = {"Id": "30", "SyncToken": "0", "DisplayName": "Website", "IsProject": True}
    assert Q.records("Customer", [job, customer, website]) == [
        M.Project(M.Ext("Project", "12", "1"), "Kitchen remodel", customer="Customer:4"),
        M.Party(M.Ext("Customer", "4", "3"), "Beta Client", "customer"),
        M.Project(M.Ext("Project", "30", "0"), "Website", customer=""),
    ]


def test_a_bill_names_its_item_class_job_and_one_location_and_refuses_two_locations():
    line = {
        "item": "Item:5",
        "amount": 1500,
        "description": "seats",
        "class": "7",
        "project": "Customer:12",
        "location": "Department:3",
    }
    body = {"day": "2026-10-05", "memo": "", "party": "Vendor:9", "number": "B-1", "due": "", "lines": [line]}
    out = Q.bill_body(body)
    assert out["DepartmentRef"] == {"value": "3"}
    assert out["Line"][0]["ItemBasedExpenseLineDetail"] == {
        "ItemRef": {"value": "5"},
        "Qty": 1,
        "UnitPrice": "15.00",
        "ClassRef": {"value": "7"},
        "CustomerRef": {"value": "12"},
    }
    with pytest.raises(ValueError):
        Q.bill_body({**body, "lines": [line, {**line, "location": "Department:4"}]})


def test_an_invoice_for_a_job_is_to_the_job_and_a_journal_line_names_its_location_and_class():
    invoice = Q.invoice_body(
        {
            "day": "2026-10-06",
            "memo": "",
            "party": "Customer:4",
            "number": "",
            "due": "",
            "lines": [{"item": "Item:5", "amount": 1500, "description": "work", "project": "Customer:12"}],
        },
        {},
    )
    assert invoice["CustomerRef"] == {"value": "12"}
    assert invoice["Line"][0]["SalesItemLineDetail"]["ItemRef"] == {"value": "5"}
    entry = Q.journal_body(
        {
            "date": "2026-10-06",
            "memo": "",
            "source": "sync",
            "lines": [
                {
                    "account": "Account:2",
                    "party": "",
                    "amount": 1500,
                    "description": "",
                    "role": "",
                    "classes": {"class": "7"},
                    "location": "Department:3",
                    "project": "Customer:12",
                }
            ],
        }
    )
    detail = entry["Line"][0]["JournalEntryLineDetail"]
    assert detail["DepartmentRef"] == {"value": "3"}
    assert detail["ClassRef"] == {"value": "7"}
    assert detail["Entity"] == {"Type": "Customer", "EntityRef": {"type": "Customer", "value": "12"}}


def test_a_record_made_here_waits_for_the_provider_and_its_row_takes_the_id_it_was_sent_under(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        customer = _local(c, "Customer:4", "fin_contacts")
        made = act(c, OWNER, "item_create", {"name": "Design", "kind": "service", "price": 9000})
        located = act(c, OWNER, "location_create", {"name": "Dallas"})
        job = act(c, OWNER, "project_create", {"name": "Deck build", "customer_id": customer})
        assert [made.status, located.status, job.status] == ["committed"] * 3, (made, located, job)
        assert c.execute("SELECT COUNT(*) FROM items WHERE name='Design'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM locations WHERE name='Dallas'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM projects WHERE name='Deck build'").fetchone()[0] == 0
    assert _drain(books, fake, cid, now=LATER) == []
    assert _sent(fake, "item.create")["price"] == 9000
    with books.read() as c:
        assert c.execute("SELECT price FROM items WHERE id=?", (made.result["item_id"],)).fetchone()[0] == 9000
        located_id = located.result["location_id"]
        assert c.execute("SELECT name FROM locations WHERE id=?", (located_id,)).fetchone()[0] == "Dallas"
        assert (
            c.execute("SELECT name FROM projects WHERE id=?", (job.result["project_id"],)).fetchone()[0] == "Deck build"
        )


def test_a_job_made_here_is_sent_to_quickbooks_as_a_job_under_its_customer(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c, OWNER, "project_create", {"name": "Deck build", "customer_id": _local(c, "Customer:4", "fin_contacts")}
        )
        assert made.status == "committed", made
    assert _drain(books, fake, cid, now=LATER) == []
    kind, path, out, _ = QC._write_of("project.create", _sent(fake, "project.create"), {})
    assert (kind, path) == ("Customer", "customer")
    assert out["Job"] is True and out["DisplayName"] == "Deck build"
    assert out["ParentRef"] == {"value": "4"}


def test_an_item_change_in_a_mirrored_book_leaves_the_row_as_it_was_until_the_provider_confirms_or_refuses(
    books, monkeypatch
):
    asks: list[tuple[str, str]] = []
    monkeypatch.setattr(mirror.tico, "needs_you", lambda c, person, title, body: asks.append((person, title)))
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        assert act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.book"}).status == "committed"
        # Dan sees the item's accounts, so a price change of his is asked of an admin rather than found missing.
        assert (
            act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "everything", "whose": "company"}).status
            == "committed"
        )
        assert act(c, "human:dan", "item_update", {"item_id": item, "price": 20_000}).status == "needs_approval"
        assert act(c, OWNER, "item_update", {"item_id": item, "price": 20_000}).status == "committed"
        assert c.execute("SELECT price FROM items WHERE id=?", (item,)).fetchone()[0] == 15_000
    fake.replies.append(mirror.Sent(False, error="Price is not allowed on this item", final=True))
    problems = _drain(books, fake, cid, now=LATER)
    assert any("Price is not allowed on this item" in p for p in problems), problems
    with books.read() as c:
        assert c.execute("SELECT price FROM items WHERE id=?", (item,)).fetchone()[0] == 15_000
        status, error = c.execute("SELECT status, last_error FROM fin_outbox WHERE op='item.update'").fetchone()
        assert (status, error) == ("failed", "Price is not allowed on this item")
    assert len(asks) == 1, asks
    with books.transaction() as c:
        assert act(c, OWNER, "item_update", {"item_id": item, "price": 21_000}).status == "committed"
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert c.execute("SELECT price FROM items WHERE id=?", (item,)).fetchone()[0] == 21_000


def test_two_changes_to_an_item_before_the_provider_confirms_both_reach_the_provider_and_the_row(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        assert act(c, OWNER, "item_update", {"item_id": item, "name": "Consulting Pro"}).status == "committed"
        assert act(c, OWNER, "item_update", {"item_id": item, "price": 20_000}).status == "committed"
    assert _drain(books, fake, cid, now=LATER) == []
    # The second write carries the first one's rename: the provider is never sent the old name after it.
    sent = [(body["name"], body["price"]) for op, body, _ in fake.sent if op == "item.update"]
    assert sent[-1] == ("Consulting Pro", 20_000), sent
    with books.read() as c:
        assert tuple(c.execute("SELECT name, price FROM items WHERE id=?", (item,)).fetchone()) == (
            "Consulting Pro",
            20_000,
        )


def test_two_changes_to_a_location_before_the_provider_confirms_both_reach_the_row(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        location = _local(c, "Department:3", "locations")
        assert act(c, OWNER, "location_update", {"location_id": location, "name": "Austin HQ"}).status == "committed"
        assert (
            act(c, OWNER, "location_update", {"location_id": location, "address": {"line1": "1 Main St"}}).status
            == "committed"
        )
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        name, address = c.execute("SELECT name, address FROM locations WHERE id=?", (location,)).fetchone()
    assert (name, json.loads(address)) == ("Austin HQ", {"line1": "1 Main St"})


def _item_sends(fake: FakeBooks) -> list[tuple[str, int]]:
    return [(body["name"], body["price"]) for op, body, _ in fake.sent if op == "item.update"]


def test_a_change_made_after_a_write_is_read_and_before_it_is_claimed_is_sent_with_that_write(books, monkeypatch):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        assert act(c, OWNER, "item_update", {"item_id": item, "name": "Consulting Pro"}).status == "committed"
    real_claim = SK.outbox_claim
    added: list[str] = []

    def claim_after_a_change(c: Any, outbox_id: str, at: str) -> bool:
        # The worker read this write from the queue; a price change lands before the worker takes its claim.
        if not added:
            added.append(outbox_id)
            assert act(c, OWNER, "item_update", {"item_id": item, "price": 20_000}).status == "committed"
        return real_claim(c, outbox_id, at)

    monkeypatch.setattr(SK, "outbox_claim", claim_after_a_change)
    assert _drain(books, fake, cid, now=LATER) == []
    assert added, "the price change was never made between the read and the claim"
    assert _item_sends(fake)[-1] == ("Consulting Pro", 20_000), _item_sends(fake)
    with books.read() as c:
        assert tuple(c.execute("SELECT name, price FROM items WHERE id=?", (item,)).fetchone()) == (
            "Consulting Pro",
            20_000,
        )


def test_a_price_change_made_while_a_rename_waits_to_retry_is_sent_after_the_rename_and_never_reverts_it(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        assert act(c, OWNER, "item_update", {"item_id": item, "name": "Consulting Pro"}).status == "committed"
    fake.replies.append(mirror.Sent(False, error="the provider is busy"))
    assert _drain(books, fake, cid) == ["item.update: the provider is busy"]
    with books.transaction() as c:
        assert act(c, OWNER, "item_update", {"item_id": item, "price": 20_000}).status == "committed"
        pending = c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op='item.update' AND status='pending'").fetchone()
        # The rename was attempted, so the price change is a write of its own behind it, not a change to the rename.
        assert pending[0] == 2
    # The rename is still backing off: the price change must not go out ahead of it and then be undone by its retry.
    assert _drain(books, fake, cid) == []
    assert _drain(books, fake, cid, now=LATER) == []
    assert _item_sends(fake)[-1] == ("Consulting Pro", 20_000), _item_sends(fake)
    with books.read() as c:
        assert tuple(c.execute("SELECT name, price FROM items WHERE id=?", (item,)).fetchone()) == (
            "Consulting Pro",
            20_000,
        )


def test_a_change_made_after_a_rename_reached_the_provider_with_its_answer_lost_is_not_sent_under_the_renames_key(
    books, monkeypatch
):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    # The provider keeps what it was sent under each idempotency key: the same key with another body is refused.
    held: dict[str, dict[str, Any]] = {}
    send = fake.send

    def keyed(op: str, body: Any, key: str) -> mirror.Sent:
        if held.setdefault(key, dict(body)) != body:
            fake.sent.append((op, dict(body), key))
            return mirror.Sent(False, error="the provider holds another request under this key", final=True)
        return send(op, body, key)

    monkeypatch.setattr(fake, "send", keyed)
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        assert act(c, OWNER, "item_update", {"item_id": item, "name": "Consulting Pro"}).status == "committed"
    fake.replies.append(mirror.Sent(False, error="the answer was lost"))
    assert _drain(books, fake, cid) == ["item.update: the answer was lost"]
    with books.transaction() as c:
        assert act(c, OWNER, "item_update", {"item_id": item, "price": 20_000}).status == "committed"
    assert _drain(books, fake, cid) == []
    assert _drain(books, fake, cid, now=LATER) == []
    assert _item_sends(fake) == [("Consulting Pro", 15_000), ("Consulting Pro", 15_000), ("Consulting Pro", 20_000)], (
        _item_sends(fake)
    )
    with books.read() as c:
        assert tuple(c.execute("SELECT name, price FROM items WHERE id=?", (item,)).fetchone()) == (
            "Consulting Pro",
            20_000,
        )


def test_a_change_made_while_a_write_is_in_flight_waits_behind_it_and_is_sent_after_it(books, monkeypatch):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        assert act(c, OWNER, "item_update", {"item_id": item, "name": "Consulting Pro"}).status == "committed"
    fake.replies.append(mirror.Sent(False, error="the provider is busy"))
    real_send = mirror._send
    changed: list[str] = []

    def send_while_a_price_change_is_made(books_: Any, o: Any, provider: Any) -> Any:
        # The rename is out at the provider; a price change is made before its answer comes back.
        if not changed and str(o["op"]) == "item.update":
            changed.append(str(o["id"]))
            with books.transaction() as c:
                assert act(c, OWNER, "item_update", {"item_id": item, "price": 20_000}).status == "committed"
        return real_send(books_, o, provider)

    monkeypatch.setattr(mirror, "_send", send_while_a_price_change_is_made)
    assert _drain(books, fake, cid) == ["item.update: the provider is busy"]
    assert changed, "the price change was never made while the rename was in flight"
    assert _drain(books, fake, cid, now=LATER) == []
    # The rename goes first, carrying only its own change; the price change follows it and carries both.
    assert _item_sends(fake) == [("Consulting Pro", 15_000), ("Consulting Pro", 15_000), ("Consulting Pro", 20_000)]
    with books.read() as c:
        assert tuple(c.execute("SELECT name, price FROM items WHERE id=?", (item,)).fetchone()) == (
            "Consulting Pro",
            20_000,
        )


def test_a_teammate_without_the_estimate_lines_is_denied_converting_it_and_not_told_it_is_invoiced(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "estimate_create",
            {
                "customer_id": _local(c, "Customer:4", "fin_contacts"),
                "estimate_date": "2026-10-05",
                "number": "EST-9",
                "lines": [{"item_id": _local(c, "Item:5", "items"), "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
    estimate = str(made.result["estimate_id"])
    assert _drain(books, fake, cid, now=LATER) == []
    with books.transaction() as c:
        assert act(c, OWNER, "estimate_send", {"estimate_id": estimate}).status == "committed"
        assert act(c, OWNER, "estimate_accept", {"estimate_id": estimate}).status == "committed"
        assert act(c, OWNER, "estimate_convert", {"estimate_id": estimate}).status == "committed"
    assert _drain(books, fake, cid, now=LATER) == []
    with books.transaction() as c:
        assert act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.ar"}).status == "committed"
        refused = act(c, "human:dan", "estimate_convert", {"estimate_id": estimate})
        assert (refused.status, refused.result) == ("denied", {}), refused


def test_a_teammate_without_the_detail_of_a_private_account_cannot_order_on_it_in_a_mirrored_book(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["accounts"].append(acct(4, "6200", "Payroll", "expense"))
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        payroll = _local(c, "Account:4", "fin_accounts")
        assert act(c, OWNER, "private_lines_set", {"account_id": payroll, "others_see": "totals"}).status == "committed"
        assert act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.ap"}).status == "committed"
        assert (
            act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "expenses", "whose": "company"}).status
            == "committed"
        )
        made = act(
            c,
            "human:dan",
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "lines": [{"account_id": payroll, "amount": 4_000}],
            },
            dry_run=True,
        )
        assert (made.status, made.code, made.result) == ("failed", NOT_FOUND, {}), made


def test_a_purchase_order_made_here_is_written_to_quickbooks_and_its_row_comes_in_once_the_provider_confirms(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        tags = {"location": _local(c, "Department:3", "locations"), "class": _local(c, "Class:7", "fin_dimensions")}
        made = act(
            c,
            OWNER,
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "number": "PO-78",
                "lines": [
                    {"item_id": _local(c, "Item:5", "items"), "amount": 1500, "description": "seats", "tags": tags}
                ],
            },
        )
        assert made.status == "committed", made
        assert c.execute("SELECT COUNT(*) FROM fin_purchase_orders").fetchone()[0] == 0
    assert _drain(books, fake, cid, now=LATER) == []
    assert _sent(fake, "purchaseorder.create")["lines"] == [
        {
            "account": "Account:2",
            "amount": 1500,
            "description": "seats",
            "item": "Item:5",
            "item_code": "Consulting",
            "location": "Department:3",
            "class": "7",
            "project": "",
        }
    ]
    with books.read() as c:
        assert tuple(c.execute("SELECT number, status, total FROM fin_purchase_orders").fetchone()) == (
            "PO-78",
            "draft",
            1500,
        )
        assert c.execute("SELECT COUNT(*) FROM fin_po_lines").fetchone()[0] == 1
        ext = c.execute("SELECT external_id FROM fin_external_refs WHERE local_table='fin_purchase_orders'").fetchone()[
            0
        ]
        assert str(ext).startswith("PurchaseOrder:")


def test_an_estimate_converted_here_links_its_invoice_and_is_invoiced_once_the_provider_confirms(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "estimate_create",
            {
                "customer_id": _local(c, "Customer:4", "fin_contacts"),
                "estimate_date": "2026-10-05",
                "number": "EST-7",
                "lines": [{"item_id": _local(c, "Item:5", "items"), "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
    assert _drain(books, fake, cid, now=LATER) == []
    estimate = str(made.result["estimate_id"])
    with books.transaction() as c:
        assert act(c, OWNER, "estimate_send", {"estimate_id": estimate}).status == "committed"
        assert act(c, OWNER, "estimate_accept", {"estimate_id": estimate}).status == "committed"
        converted = act(c, OWNER, "estimate_convert", {"estimate_id": estimate})
        assert converted.status == "committed", converted
        again = act(c, OWNER, "estimate_convert", {"estimate_id": estimate})
        assert again.status != "committed", again
        assert c.execute("SELECT status FROM fin_estimates WHERE id=?", (estimate,)).fetchone()[0] == "accepted"
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        ext = c.execute("SELECT external_id FROM fin_external_refs WHERE local_table='fin_estimates'").fetchone()[0]
        assert _sent(fake, "invoice.create")["linked_estimate"] == str(ext).partition(":")[2]
        status, invoice = c.execute("SELECT status, invoice_id FROM fin_estimates WHERE id=?", (estimate,)).fetchone()
        assert status == "accepted" and invoice is not None
        assert c.execute("SELECT COUNT(*) FROM fin_invoices WHERE id=?", (invoice,)).fetchone()[0] == 1


def test_a_purchase_order_the_provider_refuses_is_not_booked_here_and_the_reason_is_kept(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "lines": [{"account_id": _local(c, "Account:2", "fin_accounts"), "amount": 900, "description": "pens"}],
            },
        )
        assert made.status == "committed", made
    fake.replies.append(mirror.Sent(False, error="Vendor is inactive", final=True))
    problems = _drain(books, fake, cid, now=LATER)
    assert any("Vendor is inactive" in p for p in problems), problems
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_purchase_orders").fetchone()[0] == 0
        row = c.execute("SELECT status, last_error FROM fin_outbox WHERE op='purchaseorder.create'").fetchone()
        assert tuple(row) == ("failed", "Vendor is inactive")


def test_a_mirrored_item_needs_a_price_and_keeps_the_price_the_provider_holds(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        unpriced = act(c, OWNER, "item_create", {"name": "Design", "kind": "service"})
        cleared = act(c, OWNER, "item_update", {"item_id": item, "price": None})
        assert (unpriced.status, unpriced.code) == ("failed", "invalid"), unpriced
        assert (cleared.status, cleared.code) == ("failed", "invalid"), cleared
    assert _drain(books, fake, cid, now=LATER) == []
    assert [op for op, _, _ in fake.sent if op in ("item.create", "item.update")] == []
    with books.read() as c:
        assert c.execute("SELECT price FROM items WHERE id=?", (item,)).fetchone()[0] == 15_000


def test_a_mirrored_item_keeps_the_accounts_the_provider_holds(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["accounts"].append(acct(4, "6200", "Travel"))
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        travel = _local(c, "Account:4", "fin_accounts")
        moved = act(c, OWNER, "item_update", {"item_id": item, "expense_account_id": travel})
        cleared = act(c, OWNER, "item_update", {"item_id": item, "expense_account_id": None})
        income_cleared = act(c, OWNER, "item_update", {"item_id": item, "income_account_id": None})
        assert [(r.status, r.code) for r in (moved, cleared, income_cleared)] == [("failed", "invalid")] * 3, moved
        assert "change them in the books" in moved.reason, moved
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op='item.update'").fetchone()[0] == 0
    assert _drain(books, fake, cid, now=LATER) == []
    assert [op for op, _, _ in fake.sent if op == "item.update"] == []
    with books.read() as c:
        accounts = c.execute("SELECT income_account_id, expense_account_id FROM items WHERE id=?", (item,)).fetchone()
        assert tuple(accounts) == (_local(c, "Account:3", "fin_accounts"), _local(c, "Account:2", "fin_accounts"))
    # the provider's own change to the item's accounts still reaches the row
    fake.changes = [
        M.Item(
            M.Ext("Item", "5", "2"), "Consulting", kind="service", price=15000, income="Account:3", expense="Account:4"
        )
    ]
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.read() as c:
        assert c.execute("SELECT expense_account_id FROM items WHERE id=?", (item,)).fetchone()[0] == _local(
            c, "Account:4", "fin_accounts"
        )


def test_a_mirrored_item_keeps_the_sku_the_provider_holds_and_takes_another(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["records"][0] = M.Item(
        M.Ext("Item", "5", "1"),
        "Consulting",
        sku="CONS-1",
        kind="service",
        price=15000,
        income="Account:3",
        expense="Account:2",
    )
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        item = _local(c, "Item:5", "items")
        cleared = act(c, OWNER, "item_update", {"item_id": item, "sku": ""})
        assert (cleared.status, cleared.code) == ("failed", "invalid"), cleared
        assert c.execute("SELECT sku FROM items WHERE id=?", (item,)).fetchone()[0] == "CONS-1"
    assert _drain(books, fake, cid, now=LATER) == []
    assert [op for op, _, _ in fake.sent if op == "item.update"] == []
    with books.transaction() as c:
        changed = act(c, OWNER, "item_update", {"item_id": item, "sku": "CONS-2"})
        assert changed.status == "committed", changed
    assert _drain(books, fake, cid, now=LATER) == []
    assert _sent(fake, "item.update")["sku"] == "CONS-2"


def test_renaming_an_imported_job_in_a_mirrored_book_is_refused_and_queues_nothing(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        job = _local(c, "Project:12", "projects")
        renamed = act(c, OWNER, "project_update", {"project_id": job, "name": "Kitchen remodel 2"})
        assert renamed.status == "denied" and "mirror mode" in renamed.reason, renamed
        assert c.execute("SELECT COUNT(*) FROM fin_outbox WHERE op='project.update'").fetchone()[0] == 0
    assert _drain(books, fake, cid, now=LATER) == []
    assert [op for op, _, _ in fake.sent if op == "project.update"] == []
    with books.read() as c:
        assert c.execute("SELECT name FROM projects WHERE id=?", (job,)).fetchone()[0] == "Kitchen remodel"


def test_a_kind_change_across_the_item_type_the_books_hold_is_refused_and_one_inside_it_stays_here(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        stock = act(c, OWNER, "item_create", {"name": "Widget", "kind": "inventory", "price": 500})
        rod = act(c, OWNER, "item_create", {"name": "Steel rod", "kind": "non_inventory", "price": 500})
        assert (stock.status, rod.status) == ("committed", "committed"), (stock, rod)
    fake.replies = [
        mirror.Sent(True, kind="Item", external_id="6", revision="0"),
        mirror.Sent(True, kind="Item", external_id="7", revision="0"),
    ]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.transaction() as c:
        widget, steel = _local(c, "Item:6", "items"), _local(c, "Item:7", "items")
        refused = [
            act(c, OWNER, "item_update", {"item_id": widget, "kind": "service"}),
            act(c, OWNER, "item_update", {"item_id": _local(c, "Item:5", "items"), "kind": "non_inventory"}),
            act(c, OWNER, "item_update", {"item_id": steel, "kind": "inventory"}),
        ]
        inside = act(c, OWNER, "item_update", {"item_id": steel, "kind": "raw_material"})
    assert [(r.status, r.code) for r in refused] == [("failed", "invalid")] * 3, refused
    assert "books hold as Inventory" in refused[0].reason and "books hold as Service" in refused[1].reason, refused
    assert inside.status == "committed", inside
    assert _drain(books, fake, cid, now=LATER2) == []
    assert [body["kind"] for op, body, _ in fake.sent if op == "item.update"] == ["raw_material"]
    with books.read() as c:
        kinds = dict(c.execute("SELECT name, kind FROM items WHERE name IN ('Widget', 'Consulting', 'Steel rod')"))
    assert kinds == {"Widget": "inventory", "Consulting": "service", "Steel rod": "raw_material"}, kinds


def test_a_record_brought_in_first_keeps_its_row_and_its_write_resolves_to_it(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(c, OWNER, "item_create", {"name": "Design", "kind": "service", "price": 9000})
        assert made.status == "committed", made
        held = RS.insert(
            c,
            "items",
            {
                "name": "Design",
                "kind": "service",
                "price": 9000,
                "created_at": AT,
                "created_by_id": OWNER,
                "updated_at": AT,
                "updated_by_id": OWNER,
            },
        )
        SX.ref_insert(
            c,
            cid=cid,
            local_table="items",
            local_id=held,
            kind="Item",
            external_id="Item:99",
            revision="1",
            status="active",
            at=AT,
            by=OWNER,
        )
    fake.replies.append(mirror.Sent(True, kind="Item", external_id="99", revision="1"))
    assert _drain(books, fake, cid, now=LATER) == []
    kept = str(made.result["item_id"])
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM items WHERE name='Design'").fetchone()[0] == 1
        assert c.execute("SELECT price FROM items WHERE id=?", (held,)).fetchone()[0] == 9000
        assert c.execute("SELECT record_id FROM record_aliases WHERE alias_id=?", (kept,)).fetchone()[0] == held
        assert RR.get(c, "items", kept)["id"] == held
        ref = SX.ref(c, cid, "items", "Item:99")
        assert (ref["local_id"], ref["status"]) == (held, "active")


def test_a_location_the_feed_brought_in_first_is_not_deleted_when_its_write_is_confirmed(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        held = _local(c, "Department:3", "locations")
        made = act(c, OWNER, "location_create", {"name": "Dallas"})
        assert made.status == "committed", made
    fake.replies.append(mirror.Sent(True, kind="Department", external_id="3", revision="2"))
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM locations WHERE id=?", (held,)).fetchone()[0] == 1
        assert (
            c.execute(
                "SELECT record_id FROM record_aliases WHERE alias_id=?", (str(made.result["location_id"]),)
            ).fetchone()[0]
            == held
        )
        ref = SX.ref(c, cid, "locations", "Department:3")
        assert (ref["local_id"], ref["status"]) == (held, "active")


def test_a_bill_queued_on_an_item_the_feed_brought_in_still_sends_after_the_items_write_is_confirmed(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        held = _local(c, "Item:5", "items")
        made = act(c, OWNER, "item_create", {"name": "Consulting", "kind": "service", "price": 15000})
        assert made.status == "committed", made
        billed = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-90",
                "lines": [{"item_id": held, "amount": 1500}],
            },
        )
        assert billed.status == "committed", billed
    fake.replies.append(mirror.Sent(True, kind="Item", external_id="5", revision="2"))
    assert _drain(books, fake, cid, now=LATER) == []
    assert _sent(fake, "bill.create")["lines"][0]["item"] == "Item:5"
    with books.read() as c:
        assert c.execute("SELECT id FROM items WHERE id=?", (held,)).fetchone() is not None
        assert c.execute("SELECT status FROM fin_outbox WHERE op='bill.create'").fetchone()[0] == "sent"


def test_a_journal_line_for_a_job_is_to_the_jobs_customer_and_tagged_with_the_job(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["entries"] = [
        M.Journal(
            M.Ext("JournalEntry", "81", "1"),
            "2026-10-05",
            "Deck labor",
            "sync",
            (
                M.EntryLine("Account:2", 1500, party="Customer:12", description="labor", key="1"),
                M.EntryLine("Account:1", -1500, key="2"),
            ),
        )
    ]
    cid = _connection(books)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        entry = _entry_of(c, "JournalEntry:81")
        line_id, contact = c.execute(
            "SELECT id, contact_id FROM fin_lines WHERE entry_id=? AND account_id=?",
            (entry, _local(c, "Account:2", "fin_accounts")),
        ).fetchone()
        assert contact == _local(c, "Customer:4", "fin_contacts")
        tags = {
            (str(k), str(v)) for k, v in c.execute("SELECT kind, value FROM fin_line_tags WHERE line_id=?", (line_id,))
        }
        assert tags == {("project", _local(c, "Project:12", "projects"))}


def test_a_payment_for_a_job_is_booked_to_the_jobs_customer(books):
    fake = FakeBooks()
    _records(fake)
    fake.records["documents"] = [
        M.Document(
            M.Ext("Invoice", "31", "1"),
            party="Customer:4",
            number="I-31",
            day="2026-10-06",
            due="2026-11-06",
            total=1500,
            lines=(M.EntryLine("Account:3", 1500, description="work", key="8", item="Item:5"),),
        )
    ]
    fake.records["payments"] = [
        M.Settlement(
            M.Ext("Payment", "40", "1"),
            day="2026-10-12",
            memo="Deck payment",
            party="Customer:12",
            bank="Account:1",
            total=1500,
            links=(("Invoice:31", 1500),),
        )
    ]
    cid = _connection(books)
    assert _drain(books, fake, cid) == []
    with books.read() as c:
        pay = _entry_of(c, "Payment:40")
        contacts = {
            str(r[0])
            for r in c.execute("SELECT contact_id FROM fin_lines WHERE entry_id=? AND contact_id <> ''", (pay,))
        }
        assert contacts == {_local(c, "Customer:4", "fin_contacts")}


def test_a_bill_made_here_against_a_purchase_order_line_bills_it_and_closes_the_order_once_confirmed(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        tags = {"location": _local(c, "Department:3", "locations"), "class": _local(c, "Class:7", "fin_dimensions")}
        made = act(
            c,
            OWNER,
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "number": "PO-79",
                "lines": [
                    {"item_id": _local(c, "Item:5", "items"), "amount": 1500, "description": "seats", "tags": tags}
                ],
            },
        )
        assert made.status == "committed", made
    assert _drain(books, fake, cid, now=LATER) == []
    po = str(made.result["po_id"])
    with books.transaction() as c:
        assert act(c, OWNER, "po_send", {"po_id": po}).status == "committed"
        assert act(c, OWNER, "po_approve", {"po_id": po}).status == "committed"
        line = str(c.execute("SELECT id FROM fin_po_lines WHERE po_id=?", (po,)).fetchone()[0])
        billed = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-79",
                "lines": [{"po_line_id": line, "amount": 1500}],
            },
        )
        assert billed.status == "committed", billed
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert (
            c.execute(
                "SELECT l.po_line_id FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id WHERE b.number='B-79'"
            ).fetchone()[0]
            == line
        )
        assert c.execute("SELECT status FROM fin_purchase_orders WHERE id=?", (po,)).fetchone()[0] == "closed"


LATER2 = "2026-10-15T14:00:00.000000Z"


LATER3 = "2026-10-15T15:00:00.000000Z"


def _approved_order(books, fake: FakeBooks, cid: str, amount: int) -> tuple[str, str]:
    """A purchase order made here, confirmed by the provider and approved: (order id, its one line id)."""
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "lines": [{"item_id": _local(c, "Item:5", "items"), "amount": amount, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
    assert _drain(books, fake, cid, now=LATER) == []
    po = str(made.result["po_id"])
    with books.transaction() as c:
        assert act(c, OWNER, "po_send", {"po_id": po}).status == "committed"
        assert act(c, OWNER, "po_approve", {"po_id": po}).status == "committed"
        line = str(c.execute("SELECT id FROM fin_po_lines WHERE po_id=?", (po,)).fetchone()[0])
    return po, line


def _bill_body(c, po_line: str, amount: int, number: str) -> dict[str, Any]:
    """A queued bill's payload (local ids), billing an order line."""
    return {
        "party": _local(c, "Vendor:9", "fin_contacts"),
        "number": number,
        "day": "2026-10-05",
        "due": "",
        "memo": "",
        "lines": [
            {
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": amount,
                "description": "seats",
                "item_id": None,
                "tags": {},
                "po_line_id": po_line,
            }
        ],
    }


def test_two_bills_made_here_against_one_order_line_cannot_bill_more_than_it_has_left(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        first = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-81",
                "lines": [{"po_line_id": line, "amount": 6_000}],
            },
        )
        assert first.status == "committed", first
        second = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-82",
                "lines": [{"po_line_id": line, "amount": 6_000}],
            },
        )
        assert second.code == "invalid" and "40.00" in str(second.reason), second


def test_a_write_sent_after_another_took_the_same_order_line_room_is_refused_when_its_turn_comes(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-81"),
            key="bill.create:race-1",
            by=OWNER,
            at=AT,
        )
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-82"),
            key="bill.create:race-2",
            by=OWNER,
            at=AT,
        )
    assert _drain(books, fake, cid, now=LATER2) == []
    assert [body["number"] for op, body, _ in fake.sent if op == "bill.create"] == ["B-81"]
    with books.read() as c:
        assert (
            c.execute("SELECT status FROM fin_outbox WHERE idempotency_key='bill.create:race-2'").fetchone()[0]
            == "failed"
        )
        assert (
            c.execute("SELECT COALESCE(SUM(amount), 0) FROM fin_bill_lines WHERE po_line_id=?", (line,)).fetchone()[0]
            == 6_000
        )


def test_a_write_that_may_have_landed_keeps_its_order_line_room_from_the_write_waiting_behind_it(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-91"),
            key="bill.create:unknown-1",
            by=OWNER,
            at=AT,
        )
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-92"),
            key="bill.create:unknown-2",
            by=OWNER,
            at=AT,
        )
    # The provider did not answer for the first write, so it may have billed the line.
    fake.replies = [mirror.Sent(False, final=True, unknown=True, error="the provider did not answer")]
    _drain(books, fake, cid)
    assert [body["number"] for op, body, _ in fake.sent if op == "bill.create"] == ["B-91"]
    with books.read() as c:
        assert tuple(
            c.execute("SELECT status, unknown FROM fin_outbox WHERE idempotency_key='bill.create:unknown-1'").fetchone()
        ) == ("failed", 1)
        row = c.execute("SELECT status FROM fin_outbox WHERE idempotency_key='bill.create:unknown-2'").fetchone()
        assert row[0] == "failed"


def test_a_new_bill_cannot_take_order_line_room_an_unknown_write_may_have_billed(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-93"),
            key="bill.create:unknown-3",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(False, final=True, unknown=True, error="the provider did not answer")]
    _drain(books, fake, cid)
    with books.transaction() as c:
        second = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-94",
                "lines": [{"po_line_id": line, "amount": 6_000}],
            },
        )
        assert second.code == "invalid" and "40.00" in str(second.reason), second


def test_a_bill_found_at_a_newer_revision_on_retry_takes_its_order_line_room_when_it_is_recorded(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-95"),
            key="bill.create:found-1",
            by=OWNER,
            at=AT,
        )
    # The first call was cut off after the provider took the bill, and the bill was changed there before the retry.
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER2)
    fake.found["bill.create:found-1"] = mirror.Sent(True, kind="Bill", external_id="79", revision="2", lines=("L1",))
    assert _drain(books, fake, cid, now=LATER3) == []
    assert [op for op, _, _ in fake.sent if op == "bill.create"] == ["bill.create"]
    with books.read() as c:
        assert (
            c.execute("SELECT status FROM fin_outbox WHERE idempotency_key='bill.create:found-1'").fetchone()[0]
            == "sent"
        )
        assert (
            c.execute(
                "SELECT COALESCE(SUM(l.amount), 0) FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id "
                "WHERE b.number='B-95' AND l.po_line_id=?",
                (line,),
            ).fetchone()[0]
            == 6_000
        )
    with books.transaction() as c:
        second = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-96",
                "lines": [{"po_line_id": line, "amount": 6_000}],
            },
        )
        assert second.code == "invalid" and "40.00" in str(second.reason), second
    # The change feed then reads the newer record in: it replaces the bill and keeps the order line it was made against.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "79", "2"),
            party="Vendor:9",
            number="B-95",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=(M.EntryLine("Account:2", 6_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        assert (
            c.execute("SELECT COALESCE(SUM(amount), 0) FROM fin_bill_lines WHERE po_line_id=?", (line,)).fetchone()[0]
            == 6_000
        )


def test_a_bill_the_provider_bills_for_less_keeps_its_order_line_billed_until_the_bill_is_deleted(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    po, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-88"),
            key="bill.create:less-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="88", revision="1", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.read() as c:
        assert (
            c.execute(
                "SELECT amount FROM fin_holds WHERE source='purchase_order' AND status='held' AND source_id LIKE ?",
                (f"{po}:%",),
            ).fetchone()[0]
            == 6_000
        )
    # The provider now holds the bill at 2,000, but a revision never gives room back: the line still holds 6,000 of
    # its 10,000 until the bill is deleted.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "88", "2"),
            party="Vendor:9",
            number="B-88",
            day="2026-10-05",
            due="",
            total=2_000,
            lines=(M.EntryLine("Account:2", 2_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        assert (
            c.execute(
                "SELECT amount FROM fin_holds WHERE source='purchase_order' AND status='held' AND source_id LIKE ?",
                (f"{po}:%",),
            ).fetchone()[0]
            == 6_000
        )
        assert SP.billed(c, line) == 4_000
        assert (
            c.execute(
                "SELECT COALESCE(SUM(l.amount), 0) FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id "
                "WHERE b.number='B-88'"
            ).fetchone()[0]
            == 2_000
        )
    fake.changes = [M.Ext("Bill", "88", "3", True)]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z", passes=1) == []
    with books.read() as c:
        assert SP.line_room(c, line) == 10_000


def _software_budget(c) -> tuple[int, int, int]:
    """The Software budget's actual, held and remaining (budget_state) at the mirror's clock."""
    bid = str(c.execute("SELECT id FROM fin_budgets WHERE name='Software'").fetchone()[0])
    s = BG.budget_state(c, bid, LATER3)
    return s.actual, s.held, s.remaining


def test_a_bill_the_provider_bills_for_less_keeps_the_budget_committed_until_the_bill_is_deleted(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-111"),
            key="bill.create:budget-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="1", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.read() as c:
        assert _software_budget(c) == (4_000, 6_000, 0)  # the bill's 4,000 posted, the order's 6,000 held
    # The provider now bills 2,000. The order line keeps the 4,000 it billed, so the 2,000 it no longer bills stays
    # committed: the budget still holds the whole 10,000 until the bill is deleted.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "111", "2"),
            party="Vendor:9",
            number="B-111",
            day="2026-10-05",
            due="",
            total=2_000,
            lines=(M.EntryLine("Account:2", 2_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        assert SP.billed(c, line) == 4_000
        assert _software_budget(c) == (2_000, 8_000, 0)  # actual 2,000 + held 8,000 = 10,000, none spendable
    # Deleting the bill releases what it kept, once: the order line has its whole 10,000 back, held and no more.
    fake.changes = [M.Ext("Bill", "111", "3", True)]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z", passes=1) == []
    with books.read() as c:
        assert SP.line_room(c, line) == 10_000
        assert _software_budget(c) == (0, 10_000, 0)


def test_voiding_in_tico_a_bill_the_provider_bills_for_less_releases_what_it_kept_committed_once(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-111"),
            key="bill.create:budget-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="1", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2) == []
    fake.changes = [
        M.Document(
            M.Ext("Bill", "111", "2"),
            party="Vendor:9",
            number="B-111",
            day="2026-10-05",
            due="",
            total=2_000,
            lines=(M.EntryLine("Account:2", 2_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        assert _software_budget(c) == (2_000, 8_000, 0)
    with books.transaction() as c:
        bill = str(c.execute("SELECT id FROM fin_bills WHERE number='B-111'").fetchone()[0])
        assert act(c, OWNER, "bill_void", {"bill_id": bill}).status == "committed"
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="3")]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z") == []
    with books.read() as c:
        assert SP.line_room(c, line) == 10_000
        assert _software_budget(c) == (0, 10_000, 0)  # the void gives the kept 2,000 back to the order's hold


def test_a_provider_revision_that_bills_the_kept_amount_again_moves_its_hold_back_to_the_order(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-111"),
            key="bill.create:budget-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="1", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2) == []
    fake.changes = [
        M.Document(
            M.Ext("Bill", "111", "2"),
            party="Vendor:9",
            number="B-111",
            day="2026-10-05",
            due="",
            total=2_000,
            lines=(M.EntryLine("Account:2", 2_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        assert _software_budget(c) == (2_000, 8_000, 0)
    # The provider bills the 4,000 again: the kept amount's hold goes back to the order, and nothing is held twice.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "111", "3"),
            party="Vendor:9",
            number="B-111",
            day="2026-10-05",
            due="",
            total=4_000,
            lines=(M.EntryLine("Account:2", 4_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z") == []
    with books.read() as c:
        assert SP.billed(c, line) == 4_000
        assert _software_budget(c) == (4_000, 6_000, 0)
        assert c.execute("SELECT COUNT(*) FROM fin_holds WHERE source='bill' AND status='held'").fetchone()[0] == 0


def test_a_line_tagged_to_a_site_kept_in_tico_keeps_the_site_when_the_provider_revises_the_bill(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(c, OWNER, "location_create", {"name": "Acme Site", "kind": "customer_site"})
        assert made.status == "committed", made
        site = str(made.result["location_id"])
        billed = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-90",
                "lines": [
                    {"account_id": _local(c, "Account:2", "fin_accounts"), "amount": 4_000, "tags": {"location": site}}
                ],
            },
        )
        assert billed.status == "committed", billed
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="90", revision="0", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2) == []
    # The provider's memo edit comes in as a newer revision. It names no location, and the site is not in the books.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "90", "1"),
            party="Vendor:9",
            number="B-90",
            day="2026-10-05",
            due="",
            total=4_000,
            memo="edited in the provider",
            lines=(M.EntryLine("Account:2", 4_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        bill = _local(c, "Bill:90", "fin_bills")
        assert c.execute("SELECT revision FROM fin_external_refs WHERE external_id='Bill:90'").fetchone()[0] == "1"
        assert [json.loads(r[0]) for r in c.execute("SELECT tags FROM fin_bill_lines WHERE bill_id=?", (bill,))] == [
            {"location": site}
        ]
        assert (
            c.execute(
                "SELECT SUM(l.amount) FROM fin_lines l JOIN fin_line_tags t ON t.line_id=l.id "
                "WHERE t.kind='location' AND t.value=?",
                (site,),
            ).fetchone()[0]
            == 4_000
        )


def test_a_location_made_here_keeps_its_kind_and_address_when_the_sync_imported_it_first(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c, OWNER, "location_create", {"name": "Acme Depot", "kind": "warehouse", "address": {"city": "Denver"}}
        )
        assert made.status == "committed", made
        site = str(made.result["location_id"])
        key = str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='location.create'").fetchone()[0])
    # The call was cut off after the provider made the department.
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER2)
    # The change feed brings the department in first, with the books' defaults: no kind and no address.
    fake.changes = [M.Location(M.Ext("Department", "3", "0"), name="Acme Depot")]
    assert _drain(books, fake, cid, now=LATER2) == []
    fake.found[key] = mirror.Sent(True, kind="Department", external_id="3", revision="0")
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        row = c.execute(
            "SELECT kind, address FROM locations WHERE id=?", (_local(c, "Department:3", "locations"),)
        ).fetchone()
        assert (row[0], json.loads(row[1])) == ("warehouse", {"city": "Denver"})
        assert RS.resolve(c, "locations", site) == _local(c, "Department:3", "locations")


def test_a_location_made_here_keeps_its_id_alias_and_fields_when_it_is_recovered_at_a_newer_revision(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c, OWNER, "location_create", {"name": "Acme Depot", "kind": "warehouse", "address": {"city": "Denver"}}
        )
        assert made.status == "committed", made
        site = str(made.result["location_id"])
        key = str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='location.create'").fetchone()[0])
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER2)
    # The feed brings the department in first, under its own id, and the provider has changed it since the write.
    fake.changes = [M.Location(M.Ext("Department", "3", "0"), name="Acme Depot")]
    assert _drain(books, fake, cid, now=LATER2) == []
    fake.found[key] = mirror.Sent(True, kind="Department", external_id="3", revision="1")
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        held = _local(c, "Department:3", "locations")
        row = c.execute("SELECT kind, address FROM locations WHERE id=?", (held,)).fetchone()
        assert (row[0], json.loads(row[1])) == ("warehouse", {"city": "Denver"})
        assert RS.resolve(c, "locations", site) == held


def test_an_import_after_a_local_kind_change_keeps_the_location_kind(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        changed = act(
            c, OWNER, "location_update", {"location_id": _local(c, "Department:3", "locations"), "kind": "warehouse"}
        )
        assert changed.status == "committed", changed
    assert _drain(books, fake, cid, now=LATER) == []
    fake.changes = [M.Location(M.Ext("Department", "3", "2"), "Austin HQ")]
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.read() as c:
        row = c.execute(
            "SELECT name, kind FROM locations WHERE id=?", (_local(c, "Department:3", "locations"),)
        ).fetchone()
        assert tuple(row) == ("Austin HQ", "warehouse")


def test_a_customer_site_made_in_a_mirrored_book_is_sent_nowhere_and_a_bill_line_naming_it_sends_no_department(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        site = act(c, OWNER, "location_create", {"name": "Dallas site", "kind": "customer_site"})
        assert site.status == "committed", site
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "number": "B-79",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [
                    {
                        "item_id": _local(c, "Item:5", "items"),
                        "amount": 1500,
                        "description": "site visit",
                        "tags": {"location": site.result["location_id"]},
                    }
                ],
            },
        )
        assert made.status == "committed", made
        renamed = act(c, OWNER, "location_update", {"location_id": site.result["location_id"], "name": "Depot"})
        assert renamed.status == "committed", renamed
        found = c.execute("SELECT name FROM locations WHERE id=?", (site.result["location_id"],)).fetchone()
        assert found[0] == "Depot"
    assert _drain(books, fake, cid, now=LATER) == []
    assert [op for op, _, _ in fake.sent if op.startswith("location.")] == []
    body = _sent(fake, "bill.create")
    assert body["lines"][0]["location"] == ""
    assert "DepartmentRef" not in repr(Q.bill_body(body))


def test_a_raw_material_item_goes_to_the_books_as_a_plain_item_and_keeps_its_label(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(c, OWNER, "item_create", {"name": "Steel rod", "kind": "raw_material", "price": 500})
        assert made.status == "committed", made
    fake.replies = [mirror.Sent(True, kind="Item", external_id="6", revision="0")]
    assert _drain(books, fake, cid) == []
    body = _sent(fake, "item.create")
    assert Q.item_write(body)["Type"] == "NonInventory"
    assert X.item_body(body)["Name"] == "Steel rod"
    with books.read() as c:
        row = c.execute("SELECT name, kind FROM items WHERE id=?", (_local(c, "Item:6", "items"),)).fetchone()
        assert tuple(row) == ("Steel rod", "raw_material")


def test_a_raw_material_item_keeps_its_label_when_the_books_later_hold_it_as_a_plain_item(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(c, OWNER, "item_create", {"name": "Steel rod", "kind": "raw_material", "price": 500})
        assert made.status == "committed", made
    fake.replies = [mirror.Sent(True, kind="Item", external_id="6", revision="0")]
    assert _drain(books, fake, cid) == []
    # The books hold a raw material as a non-inventory item, and a later provider revision renames it there.
    fake.changes = [M.Item(M.Ext("Item", "6", "1"), "Steel rod, cut", kind="non_inventory", price=500)]
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        row = c.execute("SELECT name, kind FROM items WHERE id=?", (_local(c, "Item:6", "items"),)).fetchone()
        assert tuple(row) == ("Steel rod, cut", "raw_material")


def test_a_raw_material_item_keeps_its_label_when_the_sync_imports_it_before_the_write_is_recovered(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(c, OWNER, "item_create", {"name": "Steel rod", "kind": "raw_material", "price": 500})
        assert made.status == "committed", made
        key = str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='item.create'").fetchone()[0])
    # The call was cut off after the provider made the item.
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER2)
    # The change feed brings the item in first, as the books hold a raw material: a plain non-inventory item.
    fake.changes = [M.Item(M.Ext("Item", "6", "0"), "Steel rod", kind="non_inventory", price=500)]
    assert _drain(books, fake, cid, now=LATER2) == []
    fake.found[key] = mirror.Sent(True, kind="Item", external_id="6", revision="0")
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        row = c.execute("SELECT name, kind FROM items WHERE id=?", (_local(c, "Item:6", "items"),)).fetchone()
        assert tuple(row) == ("Steel rod", "raw_material")


def test_a_bill_the_feed_brought_in_before_its_write_was_confirmed_takes_the_order_line_it_was_sent_with(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-77"),
            key="bill.create:link-1",
            by=OWNER,
            at=AT,
        )
    # The provider took the bill and the change feed reads it in before the answer to the write is recorded.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "0"),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="",
            total=4_000,
            lines=(M.EntryLine("Account:2", 4_000, description="seats", key="L1"),),
        )
    ]
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="77", revision="0", lines=("L1",))]
    assert mirror.sync_once(books, fake, cid, LATER2) == []
    with books.read() as c:
        assert (
            c.execute(
                "SELECT l.po_line_id FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id WHERE b.number='B-77'"
            ).fetchone()[0]
            == line
        )
        assert (
            c.execute("SELECT status FROM fin_outbox WHERE idempotency_key='bill.create:link-1'").fetchone()[0]
            == "sent"
        )


def test_a_provider_edit_keeps_the_order_line_a_confirmed_bill_was_made_against(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    po, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-77"),
            key="bill.create:edit-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="77", revision="0", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    fake.changes = [
        M.Document(
            M.Ext("Bill", "77", "1"),
            party="Vendor:9",
            number="B-77",
            day="2026-10-05",
            due="",
            total=4_000,
            memo="edited in the provider",
            lines=(M.EntryLine("Account:2", 4_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    with books.read() as c:
        assert (
            c.execute(
                "SELECT l.po_line_id FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id WHERE b.number='B-77'"
            ).fetchone()[0]
            == line
        )
        assert (
            c.execute("SELECT COALESCE(SUM(amount), 0) FROM fin_bill_lines WHERE po_line_id=?", (line,)).fetchone()[0]
            == 4_000
        )
        assert c.execute("SELECT status FROM fin_purchase_orders WHERE id=?", (po,)).fetchone()[0] == "approved"


def test_a_revision_that_changes_an_unkeyed_bill_line_keeps_its_order_line_and_bills_the_new_amount(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 4_000, "B-103"),
            key="bill.create:unkeyed-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="103", revision="0")]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    # The provider changes the amount and sends the same one line without an id: it is still that line.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "103", "1"),
            party="Vendor:9",
            number="B-103",
            day="2026-10-05",
            due="",
            total=3_000,
            lines=(M.EntryLine("Account:2", 3_000, description="seats"),),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    with books.read() as c:
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT l.po_line_id, l.amount FROM fin_bill_lines l JOIN fin_bills b "
                "ON b.id=l.bill_id WHERE b.number='B-103'"
            )
        ] == [(line, 3_000)]
        assert (
            c.execute("SELECT COUNT(*) FROM events WHERE action='finance.mirror.order_link_unmatched'").fetchone()[0]
            == 0
        )


def test_a_revision_that_splits_a_bill_line_it_cannot_match_keeps_the_order_line_billed_and_audits_the_link(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-104"),
            key="bill.create:split-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="104", revision="0", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    # The provider splits the line into two under new ids: neither is the line it had, so the order line keeps the
    # 6,000 the bill billed on it.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "104", "1"),
            party="Vendor:9",
            number="B-104",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=(
                M.EntryLine("Account:2", 3_000, description="seats", key="A"),
                M.EntryLine("Account:2", 3_000, description="seats", key="B"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    with books.transaction() as c:
        assert SP.billed(c, line) == 6_000
        second = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-105",
                "lines": [{"po_line_id": line, "amount": 6_000}],
            },
        )
        assert second.code == "invalid" and "40.00" in str(second.reason), second
    with books.read() as c:
        assert (
            c.execute("SELECT COUNT(*) FROM events WHERE action='finance.mirror.order_link_unmatched'").fetchone()[0]
            == 1
        )


def test_a_bill_the_provider_deletes_after_a_split_gives_back_all_the_order_line_it_kept(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-107"),
            key="bill.create:gone-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="107", revision="0", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    fake.changes = [
        M.Document(
            M.Ext("Bill", "107", "1"),
            party="Vendor:9",
            number="B-107",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=(
                M.EntryLine("Account:2", 3_000, description="seats", key="A"),
                M.EntryLine("Account:2", 3_000, description="seats", key="B"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    fake.changes = [M.Ext("Bill", "107", "2", True)]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z", passes=1) == []
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_bills WHERE number='B-107'").fetchone()[0] == "void"
        assert SP.billed(c, line) == 0
        assert SP.line_room(c, line) == 10_000


def test_a_bill_recovered_from_the_feed_keeps_each_line_by_its_provider_id_when_the_lines_are_reordered(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, first = _approved_order(books, fake, cid, 10_000)
    _, second = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        payload = _bill_body(c, first, 6_000, "B-106")
        payload["lines"].append(
            {
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 4_000,
                "description": "seats",
                "item_id": None,
                "tags": {},
                "po_line_id": second,
            }
        )
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=payload,
            key="bill.create:recover-2",
            by=OWNER,
            at=AT,
        )
        ref = M.reference("bill.create:recover-2")
    # The provider took the bill, and the change feed reads it in before the answer to the write is recorded.
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="106", revision="0", lines=("L1", "L2"))]
    fake.changes = [
        M.Document(
            M.Ext("Bill", "106", "0", reference=ref),
            party="Vendor:9",
            number="B-106",
            day="2026-10-05",
            due="",
            total=10_000,
            lines=(
                M.EntryLine("Account:2", 6_000, description="seats", key="L1"),
                M.EntryLine("Account:2", 4_000, description="seats", key="L2"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    # The provider then lists the same two lines the other way round.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "106", "1"),
            party="Vendor:9",
            number="B-106",
            day="2026-10-05",
            due="",
            total=10_000,
            lines=(
                M.EntryLine("Account:2", 4_000, description="seats", key="L2"),
                M.EntryLine("Account:2", 6_000, description="seats", key="L1"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    with books.read() as c:
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT l.po_line_id, l.external_line, l.amount FROM fin_bill_lines l "
                "JOIN fin_bills b ON b.id=l.bill_id WHERE b.number='B-106' "
                "ORDER BY l.amount"
            )
        ] == [(second, "L2", 4_000), (first, "L1", 6_000)]


def test_a_matched_revision_after_a_split_keeps_the_order_line_billed_that_the_split_kept(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-108"),
            key="bill.create:kept-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="108", revision="0", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    split = (
        M.EntryLine("Account:2", 3_000, description="seats", key="A"),
        M.EntryLine("Account:2", 3_000, description="seats", key="B"),
    )
    fake.changes = [
        M.Document(
            M.Ext("Bill", "108", "1"),
            party="Vendor:9",
            number="B-108",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=split,
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    # The next revision names the same two lines and changes nothing: the order line keeps the 6,000 it billed.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "108", "2"),
            party="Vendor:9",
            number="B-108",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=split,
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z", passes=1) == []
    with books.read() as c:
        assert SP.billed(c, line) == 6_000
        assert SP.line_room(c, line) == 4_000


def test_a_later_revision_that_bills_the_order_line_again_carries_what_the_bill_kept_into_the_new_link(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, 6_000, "B-109"),
            key="bill.create:carry-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="109", revision="0", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    split = (
        M.EntryLine("Account:2", 3_000, description="seats", key="A"),
        M.EntryLine("Account:2", 3_000, description="seats", key="B"),
    )
    fake.changes = [
        M.Document(
            M.Ext("Bill", "109", "1"),
            party="Vendor:9",
            number="B-109",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=split,
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    # The provider drops the first half, so the bill no longer names the order line, which keeps all 6,000 it billed.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "109", "2"),
            party="Vendor:9",
            number="B-109",
            day="2026-10-05",
            due="",
            total=3_000,
            lines=(M.EntryLine("Account:2", 3_000, description="seats", key="B"),),
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z", passes=1) == []
    with books.read() as c:
        assert SP.billed(c, line) == 6_000
    # The provider adds a line, so the bill names the order line again: the 3,000 it kept there stays with that link.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "109", "3"),
            party="Vendor:9",
            number="B-109",
            day="2026-10-05",
            due="",
            total=6_000,
            lines=(
                M.EntryLine("Account:2", 3_000, description="seats", key="B"),
                M.EntryLine("Account:2", 3_000, description="seats", key="C"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T17:00:00.000000Z", passes=1) == []
    with books.read() as c:
        assert SP.billed(c, line) == 6_000
        assert (
            c.execute(
                "SELECT l.amount FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id "
                "WHERE b.number='B-109' AND l.po_line_id=?",
                (line,),
            ).fetchone()[0]
            == 3_000
        )


def test_a_bill_recovered_at_a_newer_revision_matches_provider_line_ids_by_content(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, first = _approved_order(books, fake, cid, 10_000)
    _, second = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        site = _local(c, "Department:3", "locations")
        account = _local(c, "Account:2", "fin_accounts")
        payload = {
            "party": _local(c, "Vendor:9", "fin_contacts"),
            "number": "B-110",
            "day": "2026-10-05",
            "due": "",
            "memo": "",
            "lines": [
                {
                    "account_id": account,
                    "amount": 6_000,
                    "description": "seats",
                    "item_id": None,
                    "tags": {"location": site},
                    "po_line_id": first,
                },
                {
                    "account_id": account,
                    "amount": 4_000,
                    "description": "seats",
                    "item_id": None,
                    "tags": {},
                    "po_line_id": second,
                },
            ],
        }
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=payload,
            key="bill.create:newer-1",
            by=OWNER,
            at=AT,
        )
        ref = M.reference("bill.create:newer-1")
    # The provider changed the bill before its answer was recorded, and it lists the two lines the other way round.
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="110", revision="0", lines=("L1", "L2"))]
    fake.changes = [
        M.Document(
            M.Ext("Bill", "110", "1", reference=ref),
            party="Vendor:9",
            number="B-110",
            day="2026-10-05",
            due="",
            total=10_000,
            lines=(
                M.EntryLine("Account:2", 4_000, description="seats", key="L2"),
                M.EntryLine("Account:2", 6_000, description="seats", key="L1", tags=(("location", "Department:3"),)),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    with books.read() as c:
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT l.po_line_id, l.external_line, l.amount FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id "
                "WHERE b.number='B-110' ORDER BY l.amount"
            )
        ] == [(second, "L2", 4_000), (first, "L1", 6_000)]


def test_a_bill_recovered_at_a_newer_revision_keeps_a_line_it_cannot_match_billed_until_the_next_revision(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    _, first = _approved_order(books, fake, cid, 10_000)
    _, second = _approved_order(books, fake, cid, 10_000)
    with books.transaction() as c:
        account = _local(c, "Account:2", "fin_accounts")
        payload = {
            "party": _local(c, "Vendor:9", "fin_contacts"),
            "number": "B-111",
            "day": "2026-10-05",
            "due": "",
            "memo": "",
            "lines": [
                {
                    "account_id": account,
                    "amount": 6_000,
                    "description": "seats",
                    "item_id": None,
                    "tags": {},
                    "po_line_id": first,
                },
                {
                    "account_id": account,
                    "amount": 4_000,
                    "description": "seats",
                    "item_id": None,
                    "tags": {},
                    "po_line_id": second,
                },
            ],
        }
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=payload,
            key="bill.create:newer-2",
            by=OWNER,
            at=AT,
        )
        ref = M.reference("bill.create:newer-2")
    # The provider changed the second line's amount and lists the two lines the other way round.
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="0", lines=("L1", "L2"))]
    fake.changes = [
        M.Document(
            M.Ext("Bill", "111", "1", reference=ref),
            party="Vendor:9",
            number="B-111",
            day="2026-10-05",
            due="",
            total=9_500,
            lines=(
                M.EntryLine("Account:2", 3_500, description="seats", key="L2"),
                M.EntryLine("Account:2", 6_000, description="seats", key="L1"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER2, passes=1) == []
    with books.read() as c:
        assert SP.billed(c, first) == 6_000
        assert SP.billed(c, second) == 4_000
    # The next revision lists them in order: the second line keeps the 4,000 the bill billed on it.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "111", "2"),
            party="Vendor:9",
            number="B-111",
            day="2026-10-05",
            due="",
            total=9_500,
            lines=(
                M.EntryLine("Account:2", 6_000, description="seats", key="L1"),
                M.EntryLine("Account:2", 3_500, description="seats", key="L2"),
            ),
        )
    ]
    assert _drain(books, fake, cid, now=LATER3, passes=1) == []
    with books.read() as c:
        assert SP.billed(c, first) == 6_000
        assert SP.billed(c, second) == 4_000
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT l.external_line, l.amount FROM fin_bill_lines l JOIN fin_bills b ON b.id=l.bill_id "
                "WHERE b.number='B-111' ORDER BY l.amount"
            )
        ] == [("L2", 3_500), ("L1", 6_000)]


def test_a_recovered_bill_create_keeps_its_line_ids_when_the_next_revision_changes_the_line(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        payload = {
            "party": _local(c, "Vendor:9", "fin_contacts"),
            "number": "B-112",
            "day": "2026-10-05",
            "due": "",
            "memo": "",
            "lines": [
                {
                    "account_id": _local(c, "Account:2", "fin_accounts"),
                    "amount": 1_000,
                    "description": "seats",
                    "item_id": None,
                    "tags": {"teammate": OWNER},
                }
            ],
        }
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=payload,
            key="bill.create:found-2",
            by=OWNER,
            at=AT,
        )
    # The first call was cut off after the provider took the bill. The retry finds it at its first revision, whose line
    # id comes with the find answer and no record.
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER2)
    fake.found["bill.create:found-2"] = mirror.Sent(True, kind="Bill", external_id="112", revision="1", lines=("L1",))
    assert _drain(books, fake, cid, now=LATER3) == []
    # The provider then changes the line's amount before the change feed reads the bill in. The line keeps its id, so
    # its tag carries over. A teammate tag is not a provider dimension, so the next revision naming no location keeps it.
    fake.changes = [
        M.Document(
            M.Ext("Bill", "112", "2"),
            party="Vendor:9",
            number="B-112",
            day="2026-10-05",
            due="",
            total=2_000,
            lines=(M.EntryLine("Account:2", 2_000, description="seats", key="L1"),),
        )
    ]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z", passes=1) == []
    with books.read() as c:
        bill = _local(c, "Bill:112", "fin_bills")
        assert [
            (r[0], r[1], json.loads(r[2]))
            for r in c.execute("SELECT external_line, amount, tags FROM fin_bill_lines WHERE bill_id=?", (bill,))
        ] == [("L1", 2_000, {"teammate": OWNER})]


def test_voiding_a_bill_made_here_gives_the_order_its_hold_and_its_status_back(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 100_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    po, line = _approved_order(books, fake, cid, 10_000)
    with books.read() as c:
        assert [
            r[0]
            for r in c.execute(
                "SELECT amount FROM fin_holds WHERE source='purchase_order' AND status='held' AND source_id LIKE ?",
                (f"{po}:%",),
            ).fetchall()
        ] == [10_000]
    with books.transaction() as c:
        billed = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "bill_date": "2026-10-05",
                "number": "B-83",
                "lines": [{"po_line_id": line, "amount": 10_000}],
            },
        )
        assert billed.status == "committed", billed
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_purchase_orders WHERE id=?", (po,)).fetchone()[0] == "closed"
        bill = str(c.execute("SELECT id FROM fin_bills WHERE number='B-83'").fetchone()[0])
        assert act(c, OWNER, "bill_void", {"bill_id": bill}).status == "committed"
    assert _drain(books, fake, cid, now=LATER3) == []
    with books.read() as c:
        assert tuple(c.execute("SELECT status, closed_by FROM fin_purchase_orders WHERE id=?", (po,)).fetchone()) == (
            "approved",
            "",
        )
        assert [
            r[0]
            for r in c.execute(
                "SELECT amount FROM fin_holds WHERE source='purchase_order' AND status='held' AND source_id LIKE ?",
                (f"{po}:%",),
            ).fetchall()
        ] == [10_000]


def test_an_update_made_under_the_id_a_record_was_brought_in_under_reaches_the_row_kept(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        held = _local(c, "Department:3", "locations")
        made = act(c, OWNER, "location_create", {"name": "Dallas"})
        assert made.status == "committed", made
    kept = str(made.result["location_id"])
    fake.replies.append(mirror.Sent(True, kind="Department", external_id="3", revision="2"))
    assert _drain(books, fake, cid, now=LATER) == []
    with books.read() as c:
        assert RR.get(c, "locations", kept)["id"] == held
    with books.transaction() as c:
        assert act(c, OWNER, "location_update", {"location_id": kept, "name": "Dallas Two"}).status == "committed"
    assert _drain(books, fake, cid, now=LATER2) == []
    assert _sent(fake, "location.update")["ext"] == "Department:3"
    with books.read() as c:
        assert c.execute("SELECT name FROM locations WHERE id=?", (held,)).fetchone()[0] == "Dallas Two"


def test_a_write_queued_under_an_id_is_repointed_to_the_row_kept_when_the_feed_brings_the_record_in_first(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        held = _local(c, "Department:3", "locations")
        made = act(c, OWNER, "location_create", {"name": "Dallas"})
        assert made.status == "committed", made
        kept = str(made.result["location_id"])
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="location.update",
            payload={"local_id": kept, "name": "Dallas Two", "archived_at": None, "day": "2026-10-05"},
            key="location.update:queued-under-the-id",
            by=OWNER,
            at=LATER,
        )
    fake.replies.extend(
        [
            mirror.Sent(True, kind="Department", external_id="3", revision="2"),
            mirror.Sent(True, kind="Department", external_id="3", revision="3"),
        ]
    )
    assert _drain(books, fake, cid, now=LATER2) == []
    with books.read() as c:
        assert c.execute("SELECT name FROM locations WHERE id=?", (held,)).fetchone()[0] == "Dallas Two"
        payload = SK.loads(c.execute("SELECT payload FROM fin_outbox WHERE op='location.update'").fetchone()[0])
        assert payload["local_id"] == held
    assert _sent(fake, "location.update")["ext"] == "Department:3"


def test_a_purchase_order_found_edited_on_retry_is_linked_here_and_confirmed(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "number": "PO-79",
                "lines": [
                    {"account_id": _local(c, "Account:2", "fin_accounts"), "amount": 1500, "description": "seats"}
                ],
            },
        )
        assert made.status == "committed", made
        key = str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='purchaseorder.create'").fetchone()[0])
    # The first call was cut off after QuickBooks took the order, and someone edited it there before the retry.
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER)
    fake.found[key] = mirror.Sent(True, kind="PurchaseOrder", external_id="80", revision="1")
    assert _drain(books, fake, cid, now=LATER2) == []
    assert [op for op, _, _ in fake.sent if op == "purchaseorder.create"] == ["purchaseorder.create"]
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_outbox WHERE idempotency_key=?", (key,)).fetchone()[0] == "sent"
        assert tuple(c.execute("SELECT number, status, total FROM fin_purchase_orders").fetchone()) == (
            "PO-79",
            "draft",
            1500,
        )
        assert (
            c.execute("SELECT external_id FROM fin_external_refs WHERE local_table='fin_purchase_orders'").fetchone()[0]
            == "PurchaseOrder:80"
        )


def test_an_estimate_found_edited_on_retry_is_linked_here_and_confirmed(books):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "estimate_create",
            {
                "customer_id": _local(c, "Customer:4", "fin_contacts"),
                "estimate_date": "2026-10-05",
                "number": "EST-7",
                "lines": [{"item_id": _local(c, "Item:5", "items"), "amount": 1500, "description": "seats"}],
            },
        )
        assert made.status == "committed", made
        key = str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='estimate.create'").fetchone()[0])
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER)
    fake.found[key] = mirror.Sent(True, kind="Estimate", external_id="81", revision="1")
    assert _drain(books, fake, cid, now=LATER2) == []
    assert [op for op, _, _ in fake.sent if op == "estimate.create"] == ["estimate.create"]
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_outbox WHERE idempotency_key=?", (key,)).fetchone()[0] == "sent"
        assert tuple(c.execute("SELECT number, status, total FROM fin_estimates").fetchone()) == (
            "EST-7",
            "draft",
            1500,
        )
        assert (
            c.execute("SELECT external_id FROM fin_external_refs WHERE local_table='fin_estimates'").fetchone()[0]
            == "Estimate:81"
        )


def test_an_order_the_provider_holds_that_cannot_be_linked_here_stays_failed_and_visible(books, monkeypatch):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "po_create",
            {
                "vendor_id": _local(c, "Vendor:9", "fin_contacts"),
                "po_date": "2026-10-05",
                "number": "PO-80",
                "lines": [
                    {"account_id": _local(c, "Account:2", "fin_accounts"), "amount": 1500, "description": "pens"}
                ],
            },
        )
        assert made.status == "committed", made
        key = str(c.execute("SELECT idempotency_key FROM fin_outbox WHERE op='purchaseorder.create'").fetchone()[0])

    def refuse(*args: object, **kwargs: object) -> None:
        raise FinanceError(CONFLICT, "the order's vendor is not in the books")

    monkeypatch.setattr(mirror, "_confirm_order", refuse)
    fake.replies = [mirror.Sent(False, error="QuickBooks did not answer")]
    _drain(books, fake, cid, now=LATER)
    fake.found[key] = mirror.Sent(True, kind="PurchaseOrder", external_id="82", revision="1")
    _drain(books, fake, cid, now=LATER2)
    with books.read() as c:
        status, last_error = c.execute(
            "SELECT status, last_error FROM fin_outbox WHERE idempotency_key=?", (key,)
        ).fetchone()
        assert status == "failed" and "could not be linked here" in last_error, (status, last_error)
        assert c.execute("SELECT COUNT(*) FROM fin_purchase_orders").fetchone()[0] == 0


def _order_line_state(books, line: str) -> tuple[int, int, list[tuple[str, str, int]], tuple[int, int, int]]:
    """An order line's room and billed, every live hold (source, source id, amount) and the Software budget's actual,
    held and remaining. A void must leave these the same whether its give-back lands once or twice."""
    with books.read() as c:
        holds = [
            (str(r[0]), str(r[1]), int(r[2]))
            for r in c.execute(
                "SELECT source, source_id, amount FROM fin_holds WHERE status='held' ORDER BY source, source_id"
            )
        ]
        return SP.line_room(c, line), SP.billed(c, line), holds, _software_budget(c)


def _post_bill_on_order(books, fake: FakeBooks, cid: str, line: str, amount: int) -> None:
    """A bill for `amount` on an order line, confirmed by the provider at revision 1 as bill 111."""
    with books.transaction() as c:
        SK.outbox_add(
            c,
            connection_id=cid,
            action_id="",
            op="bill.create",
            payload=_bill_body(c, line, amount, "B-111"),
            key="bill.create:voided-1",
            by=OWNER,
            at=AT,
        )
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="1", lines=("L1",))]
    assert _drain(books, fake, cid, now=LATER2) == []


def _zero_bill(revision: str) -> M.Document:
    """The provider's bill 111 after it was voided there: a zero total at this revision."""
    return M.Document(
        M.Ext("Bill", "111", revision), party="Vendor:9", number="B-111", day="2026-10-05", due="", total=0, lines=()
    )


def _count_give_backs(monkeypatch) -> list[int]:
    """Counts the order-line give-backs (the purchase order holds a bill's voiding moves back): one entry per restore."""
    restores: list[int] = []
    orig = BG.transfer

    def counted(*args, **kwargs):
        if kwargs.get("source") == "purchase_order":
            restores.append(int(kwargs["amount"]))
        return orig(*args, **kwargs)

    monkeypatch.setattr(BG, "transfer", counted)
    return restores


def test_a_provider_echo_of_a_tico_void_that_lands_while_the_void_is_in_flight_gives_the_order_line_back_once(
    books, monkeypatch
):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    _post_bill_on_order(books, fake, cid, line, 4_000)
    with books.transaction() as c:
        bill = str(c.execute("SELECT id FROM fin_bills WHERE number='B-111'").fetchone()[0])
        assert act(c, OWNER, "bill_void", {"bill_id": bill}).status == "committed"
    restores = _count_give_backs(monkeypatch)
    orig_send = fake.send
    seen: dict[str, Any] = {}

    def send(op: str, body: Any, key: str) -> mirror.Sent:
        # The provider's change feed reads the void while Tico's send of it is still in flight: the feed brings the void
        # in first, and the answer to the send then confirms the same void.
        sent = orig_send(op, body, key)
        if op == "bill.void" and not seen:
            fake.changes = [_zero_bill("2")]
            seen["problems"] = _drain(books, fake, cid, now="2026-10-15T16:30:00.000000Z")
            seen["first"], seen["first_restores"] = _order_line_state(books, line), len(restores)
        return sent

    fake.send = send
    fake.replies = [mirror.Sent(True, kind="Bill", external_id="111", revision="2")]
    assert _drain(books, fake, cid, now=LATER3) == []
    assert seen["problems"] == []
    assert seen["first_restores"] == 1  # the feed's read of the void gives the line back once
    assert _order_line_state(books, line) == seen["first"]  # the answer to the send changes nothing
    assert len(restores) == seen["first_restores"]  # and gives nothing back a second time
    assert seen["first"][0] == 10_000 and seen["first"][3] == (0, 10_000, 0)
    # The bill's ref is still bound as void: a later read of the same zero bill is the same record.
    fake.changes = [_zero_bill("3")]
    assert _drain(books, fake, cid, now="2026-10-15T17:00:00.000000Z") == []
    assert _order_line_state(books, line) == seen["first"]
    assert len(restores) == seen["first_restores"]


def test_a_zero_total_void_read_twice_gives_the_order_line_back_once(books, monkeypatch):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    _post_bill_on_order(books, fake, cid, line, 4_000)
    restores = _count_give_backs(monkeypatch)
    fake.changes = [_zero_bill("2")]
    assert _drain(books, fake, cid, now=LATER3) == []
    first = _order_line_state(books, line)
    assert first[0] == 10_000 and first[3] == (0, 10_000, 0)
    assert len(restores) == 1
    fake.changes = [_zero_bill("3")]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z") == []
    assert _order_line_state(books, line) == first
    assert len(restores) == 1


def test_a_provider_deletion_of_a_bill_whose_entry_is_already_reversed_gives_the_order_line_nothing_back(
    books, monkeypatch
):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    _post_bill_on_order(books, fake, cid, line, 4_000)
    with books.transaction() as c:
        # The bill's spend is already out of the books (its entry reversed) while the bill itself still stands.
        c.execute(
            "UPDATE fin_entries SET status='reversed' WHERE id=(SELECT entry_id FROM fin_bills WHERE number='B-111')"
        )
    restores = _count_give_backs(monkeypatch)
    fake.changes = [M.Ext("Bill", "111", "2", True)]
    assert _drain(books, fake, cid, now=LATER3) == []
    assert restores == []  # its spend is not in the books: no room back
    assert _order_line_state(books, line)[0] == 10_000  # the order's room is its whole amount, held


def test_a_provider_deletion_of_a_posted_bill_gives_its_order_line_back_once(books, monkeypatch):
    fake = FakeBooks()
    _records(fake)
    cid = _connection(books)
    _mirror(books, cid)
    assert _drain(books, fake, cid) == []
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": _local(c, "Account:2", "fin_accounts"),
                "amount": 10_000,
                "at_limit": "decline",
                "parent_id": None,
            },
        )
        assert made.status == "committed", made
    _, line = _approved_order(books, fake, cid, 10_000)
    _post_bill_on_order(books, fake, cid, line, 4_000)
    restores = _count_give_backs(monkeypatch)
    fake.changes = [M.Ext("Bill", "111", "2", True)]
    assert _drain(books, fake, cid, now=LATER3) == []
    assert restores == [4_000]
    assert _order_line_state(books, line)[0] == 10_000
    fake.changes = [M.Ext("Bill", "111", "3", True)]
    assert _drain(books, fake, cid, now="2026-10-15T16:00:00.000000Z") == []
    assert restores == [4_000]
