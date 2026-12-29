"""Mirror mode (spec §10): a provider's records come into the books by ext ref, Tico's writes wait for the provider's
confirmation, bank rows match the provider's entries, and a closed month's change is flagged."""

import sqlite3
from typing import Any


from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import documents, mirror
from backend.modules.finance.finance import budgeting as BG
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.core import mirror as M
from backend.modules.finance.finance.core import qbo as Q
from backend.modules.finance.finance.core.errors import CONFLICT, NOT_AVAILABLE, NOT_FOUND
from backend.modules.finance.finance.core.ledger import Account
from backend.modules.finance.finance.store import access as SA
from backend.modules.finance.finance.store import banking as SK
from backend.modules.finance.finance.store import ledger as SL
from backend.modules.finance.finance.store import mirror as SX
from backend.modules.finance.finance.store import purchasing as SP
from backend.tests.helpers.finance_ap import _bill as _native_bill
from backend.tests.helpers.finance_ap import _ingest, _txn
from backend.tests.helpers.finance_ap import _vendor as _native_vendor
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


def _software_budget(c) -> tuple[int, int, int]:
    """The Software budget's actual, held and remaining (budget_state) at the mirror's clock."""
    bid = str(c.execute("SELECT id FROM fin_budgets WHERE name='Software'").fetchone()[0])
    s = BG.budget_state(c, bid, LATER3)
    return s.actual, s.held, s.remaining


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
