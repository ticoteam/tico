"""Finance phase 2: bills, invoices, contacts, settlements and the cash view, posting rules, the remaining defaults,
the new events, the close, and the reads that show them (search, report, metric, inbox) cut to each viewer."""

import json
import random
import time

import pytest

from backend import hubdb as H
from backend.credentials import Vault
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import documents as FD
from backend.modules.finance.finance import payments as FP
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import sync
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core import feeds as F
from backend.modules.finance.finance.core.errors import CONFLICT, DENIED, NOT_FOUND
from backend.modules.finance.finance.store import ap as SAP
from backend.modules.finance.finance.store import banking as SK
from backend.modules.finance.finance.store import ledger as SL
from backend.tests.helpers.finance_ap import LATER, _balance, _bill, _events, _ingest, _pnl, _txn, _vendor
from backend.tests.helpers.finance_ap_review import _approved, _mark
from backend.tests.helpers.finance_fixtures import (
    ACME_ADDRESS,
    AT,
    MERCURY,
    OWNER,
    FakeMercury,
    account,
    act,
    books,
    connect,
    finance_template,
    store,
    sync_once,
)
from backend.tests.helpers.finance_oks import give, send_back, withdraw
from backend.tests.helpers.finance_payments import HOURS, _checking, _payee
from backend.tests.helpers.wait import wait_for

PLAIN = "human:eve"  # a web teammate with no grants or rights


def test_every_new_read_answers_on_empty_books_and_refuses_what_the_viewer_cannot_see(books):  # noqa: F811
    with books.read() as c:
        assert FR.bills(c, OWNER)["bills"] == [] and FR.invoices(c, OWNER)["open"]["remaining"] == 0
        assert FR.bills(c, OWNER)["bills_email"] is None
        assert FR.contacts(c, OWNER)["contacts"] == []
        assert FR.search(c, OWNER, kind=None, q="acme")["results"] == []
        assert FR.inbox(c, OWNER)["items"] == []
        for kind in FR.REPORTS:
            assert FR.report(c, OWNER, kind, start="2026-10-01", end="2026-10-31", compare="prior")["kind"] == kind
        for name in FR.METRICS:
            if not name.startswith("budget_"):
                assert FR.metric(c, OWNER, name, at=AT)["as_of"] == AT
        assert FR.close_checklist(c, OWNER, "2026-09")["month"] == "2026-09"
        for read in (FR.bills, FR.invoices, FR.contacts, FR.chart, FR.pay_from):
            with pytest.raises(FA.FinanceError):
                read(c, PLAIN)
        with pytest.raises(FA.FinanceError):
            FR.metric(c, PLAIN, "cash")
        assert FR.search(c, PLAIN, kind=None)["results"] == []
        assert FA.help("bill_create")["fields"][0]["name"] == "vendor_id"
        codes = {a["number"] for a in FR.chart(c, OWNER, for_="bill")["accounts"]}
        assert "6100" in codes and "2000" not in codes and "4000" not in codes
        # A bill line never posts to a bank account, Gateway credit or a group of lines; other assets it may.
        assert not {"1000", "1100", "5000", "6000"} & codes
        act(c, OWNER, "account_create", {"code": "1500", "name": "Equipment", "type": "asset"})
        codes = {a["number"] for a in FR.chart(c, OWNER, for_="bill")["accounts"]}
        assert "1500" in codes
        assert "1000" in {a["number"] for a in FR.chart(c, OWNER, for_="journal")["accounts"]}
    with books.transaction() as c:
        FA.set_bills_email(c, "bills@acme.example")
        assert FR.bills(c, OWNER)["bills_email"] == "bills@acme.example"


def test_a_bill_holds_budget_posts_ap_once_and_its_scheduled_payment_clears_ap_without_a_second_expense(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        vendor = _vendor(c, recipient_id=rid)
        bid = _bill(
            c,
            vendor,
            [
                {"account_id": account(c, "6100"), "amount": 40_000, "tags": {"team": "eng"}},
                {"account_id": account(c, "6100"), "amount": 10_000},
            ],
            due_date="2026-10-15",
        )
        assert [tuple(r) for r in c.execute("SELECT amount, status FROM fin_holds WHERE source='bill'")] == [
            (40_000, "held"),
            (10_000, "held"),
        ]
        assert _events(c, "finance.bill.received") == [(bid, "")]
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).code == "conflict"  # entered once
        assert {tuple(r) for r in c.execute("SELECT status FROM fin_holds WHERE source='bill'")} == {("settled",)}
        assert (_balance(c, "6100"), _balance(c, "2000")) == (50_000, -50_000)
        assert (
            act(
                c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": "2026-10-15", "money_account_id": _checking(c)}
            ).status
            == "committed"
        )
        assert FA.watch_documents(c, AT) >= 1
        pay = c.execute("SELECT id, amount, obligation, status FROM fin_payments").fetchone()
        assert (pay[1], pay[2]) == (50_000, f"bill:{bid}")
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000")}).code == "conflict"
    sync_once(books, fake, HOURS[1])
    fake.txns["txn-pay"] = _txn(
        "txn-pay", -500.0, requestId="req-1", postedAt="2026-10-16T10:00:00Z", createdAt="2026-10-16T10:00:00Z"
    )
    fake.events_list.append(
        {
            "id": "evt-pay",
            "resourceType": "transaction",
            "resourceId": "txn-pay",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments").fetchone()[0] == "settled"
        bill = FR.bill(c, OWNER, bid)
        assert (bill["status"], bill["remaining"]) == ("paid", 0)
        assert (_balance(c, "6100"), _balance(c, "2000"), _balance(c, "6900")) == (50_000, 0, 0)
        assert _pnl(c, "cash").get("6100") == _pnl(c, "accrual").get("6100") == 50_000


def _scheduled_today(c, ask=False) -> str:
    """Acme Supplies by ACH (not at Mercury yet), a 500.00 bill from them entered and scheduled for today. With `ask`,
    paying a new recipient asks the finance approver, dan (the default rule)."""
    if ask:
        FA.setup(c, OWNER, AT, finance_approver="human:dan")
    else:
        assert act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"}).status == "committed"
    added = act(
        c,
        OWNER,
        "recipient_add",
        {
            "name": "Acme Supplies",
            "method": "ach",
            "account_number": "000099998888",
            "routing_number": "000000000",
            "address": ACME_ADDRESS,
        },
    )
    assert added.status == "committed", added
    bid = _bill(
        c,
        _vendor(c, recipient_id=str(added.result["recipient_id"])),
        [{"account_id": account(c, "6100"), "amount": 50_000}],
        due_date="2026-10-20",
    )
    assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
    done = act(c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": AT[:10], "money_account_id": _checking(c)})
    assert done.status == "committed", done
    return bid


def test_a_scheduled_bills_payment_reaches_mercury_on_commit_without_waiting_for_a_sweep(books):
    """B: the hourly job's payment and its new recipient ring the bank worker after the commit (never before: the
    worker would find nothing and sleep until its sweep), and the payment waiting on its recipient goes out in the pass
    that creates the recipient at Mercury."""
    fake = FakeMercury()
    connect(books, fake)
    sync.start(books, Vault(books), make=lambda _token: fake)
    try:
        assert sync.FIRST_PASS.wait(10), "the bank worker never finished its first pass"  # then its doorbell
        rung = sync.BELL.rung
        with books.transaction() as c:
            bid = _scheduled_today(c)
            FA.watch_documents(c, AT)
            assert sync.BELL.rung == rung  # not before the commit
        assert sync.BELL.rung > rung
        wait_for(lambda: fake.sent("request_send_money"), "Mercury got request_send_money", seconds=15)
        assert len(fake.sent("create_recipient")) == 1 and len(fake.sent("request_send_money")) == 1

        def awaiting():
            with books.read() as c:
                bill = FR.bill(c, OWNER, bid)
            return bill if bill["payment"]["status"] == "awaiting_bank_approval" else None

        bill = wait_for(awaiting, "the bill shows its payment awaiting bank approval", seconds=5)
        assert (bill["status"], bill["pay_on"], bill["payment"]["status"]) == (
            "scheduled",
            AT[:10],
            "awaiting_bank_approval",
        )
    finally:
        sync.stop()


def test_a_payment_rejected_in_mercury_leaves_the_bill_unpaid_and_says_so(books):
    """The bill shows its payment's state at each step and keeps its pay day; rejected in Mercury, the bill is open
    and owes it all, shows the rejection, and can be scheduled again."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        bid = _scheduled_today(c)
        FA.watch_documents(c, AT)
        FA.watch_documents(c, AT)
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 1  # asked once per schedule
        bill = FR.bill(c, OWNER, bid)
        assert (bill["status"], bill["pay_on"], bill["payment"]["status"]) == ("scheduled", AT[:10], "queued")
        listed = FR.bills(c, OWNER)["bills"][0]
        assert (listed["pay_on"], listed["payment"]["status"]) == (AT[:10], "queued")
    sync_once(books, fake, HOURS[1])  # recipient, then its payment, in one pass
    assert len(fake.sent("create_recipient")) == 1 and len(fake.sent("request_send_money")) == 1
    with books.read() as c:
        assert FR.bill(c, OWNER, bid)["payment"]["status"] == "awaiting_bank_approval"
    fake.requests["req-1"]["status"] = "rejected"
    sync_once(books, fake, HOURS[2])
    with books.transaction() as c:
        bill = FR.bill(c, OWNER, bid)
        assert (bill["status"], bill["remaining"], bill["pay_on"]) == ("open", 50_000, None)
        assert (bill["payment"]["status"], bill["payment"]["error"]) == ("canceled", "rejected in Mercury")
        assert _balance(c, "2000") == -50_000
        assert c.execute("SELECT status FROM fin_holds WHERE source='payment'").fetchall() == []
        again = act(
            c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": "2026-10-16", "money_account_id": _checking(c)}
        )
        assert again.status == "committed", again


def test_a_scheduled_payment_sent_back_or_withdrawn_reopens_the_bill_and_says_so(books):
    """A payment a scheduled bill asked for that waits on an OK and never runs leaves no "Scheduled" bill behind:
    the bill is open with no schedule, its row says how the ask ended, and a new schedule asks again (fresh key)."""

    def asked(c, bid):
        FA.watch_documents(c, AT)
        bill = FR.bill(c, OWNER, bid)
        assert (bill["status"], bill["pay_on"], bill["payment"]) == ("scheduled", AT[:10], None)
        waiting = FA.action(c, str(bill["schedule"]["action_id"]))
        assert waiting.status == "needs_approval", waiting
        return waiting

    def reopened(c, bid, status):
        bill = FR.bill(c, OWNER, bid)
        assert (bill["status"], bill["pay_on"], bill["remaining"]) == ("open", None, 50_000)
        assert (bill["payment"]["id"], bill["payment"]["status"], bill["payment"]["amount"]) == (None, status, 50_000)
        assert bill["payment"]["error"]
        assert FR.bills(c, OWNER)["bills"][0]["payment"]["status"] == status
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM fin_holds WHERE status='held'").fetchone()[0] == 0

    def reschedule(c, bid):
        assert (
            act(c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": AT[:10], "money_account_id": _checking(c)}).status
            == "committed"
        )

    connect(books, FakeMercury())
    with books.transaction() as c:
        bid = _scheduled_today(c, ask=True)
        first = asked(c, bid)
        send_back(c, str(first.approver), str(first.approval_id))
        assert FA.approval_decided(c, str(first.approval_id), AT).status == "denied"
        reopened(c, bid, "denied")
        reschedule(c, bid)
        assert FR.bill(c, OWNER, bid)["payment"] is None  # a new schedule clears how the last one ended
        second = asked(c, bid)
        assert second.action_id != first.action_id
        withdraw(c, second.approval_id)
        assert [r.status for r in FA.ok_sweep(c, AT)] == ["withdrawn"]
        reopened(c, bid, "withdrawn")


def test_vendor_labels_are_contact_names_and_never_ids(books):
    """F: lines a bill, an invoice write-off or any document posts carry the contact's id as their vendor key; the
    drill-down, spend-by and transactions show the contact's name, a plain vendor name as the text it was posted under, and an id with no
    contact behind it as nothing."""
    from backend.tests.helpers.finance_fixtures import spend

    stray = "0b6a4a52-5d0e-4c1a-9a43-2f2f3f6d1e10"
    with books.transaction() as c:
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        iid = str(
            act(
                c,
                OWNER,
                "invoice_create",
                {
                    "customer_id": customer,
                    "invoice_date": "2026-10-01",
                    "lines": [{"account_id": account(c, "4000"), "amount": 30_000}],
                },
            ).result["invoice_id"]
        )
        assert act(c, OWNER, "invoice_send", {"invoice_id": iid}).status == "committed"
        assert act(c, OWNER, "invoice_write_off", {"invoice_id": iid, "amount": 10_000}).status == "committed"
        bid = _bill(c, _vendor(c), [{"account_id": account(c, "6900"), "amount": 20_000}])
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        spend(c, "6900", 5_000, vendor="Northwind")
        spend(c, "6900", 1_000, vendor=stray)
        detail = FR.line_detail(c, OWNER, account(c, "6900"), "2026-10-01", "2026-10-31")
        want = {"Acme Retail": 10_000, "Acme Supplies": 20_000, "Northwind": 5_000, "": 1_000}
        assert {r["label"]: r["amount"] for r in detail["by_vendor"]} == want
        assert {e["vendor_name"] for e in detail["entries"]} == set(want)
        by = FR.spend_by(c, OWNER, "vendor", "2026-10-01", "2026-10-31")
        assert {r["label"] for r in by["rows"]} >= {"Acme Retail", "Acme Supplies", "Northwind", ""}
        rows = FR.transactions(c, OWNER, start="2026-10-01", end="2026-10-31")["rows"]
        assert not any(customer in str(r.get("vendor_name")) or stray in str(r.get("vendor_name")) for r in rows)
        assert "Acme Retail" in {r.get("vendor_name") for r in rows}


def test_a_feed_row_pays_bills_in_parts_and_together_and_never_posts_expense_twice(books):
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        vendor = _vendor(c)
        one = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 30_000}], number="B-1")
        two = _bill(c, vendor, [{"account_id": account(c, "6900"), "amount": 20_000}], number="B-2")
        three = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 12_345}], number="B-3")
        for b in (one, two, three):
            assert act(c, OWNER, "bill_approve", {"bill_id": b}).status == "committed"
        # The one open bill owing exactly 123.45 from the named vendor: matched, settled, posted to AP only.
        fid = _ingest(c, _txn("txn-b3", -123.45))
        assert FR.bill(c, OWNER, three)["status"] == "paid"
        # One row paying two bills (combined), the second only in part; then the row has nothing left.
        both = _ingest(c, _txn("txn-both", -400.0, who="Acme Supplies Ltd"))
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": one, "feed_id": both}).status == "committed"
        part = act(c, OWNER, "bill_mark_paid", {"bill_id": two, "feed_id": both, "amount": 10_000})
        assert part.status == "committed" and part.result["remaining"] == 10_000, part
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": two, "feed_id": both}).code == "invalid"
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": two, "feed_id": fid}).code == "invalid"  # used up
        assert (
            act(c, OWNER, "bill_mark_paid", {"bill_id": two, "account_id": account(c, "1000"), "amount": 10_001}).code
            == "invalid"
        )  # overpaid
        assert (_balance(c, "6100"), _balance(c, "6900")) == (42_345, 20_000)
        assert _balance(c, "2000") == -10_000  # bill two's unpaid half
        assert _pnl(c, "cash") == {"6100": 42_345, "6900": 10_000}
        # The bank cancels the combined row: what it paid is owed again, in the books and the cash view.
        _ingest(c, {**_txn("txn-both", -400.0, who="Acme Supplies Ltd"), "status": "cancelled"}, LATER)
        assert FR.bill(c, OWNER, one)["status"] == "open" and FR.bill(c, OWNER, two)["remaining"] == 20_000
        assert _pnl(c, "cash", end="2026-10-31") == {"6100": 12_345}
        assert _balance(c, "2000") == -50_000


def test_a_feed_row_that_could_pay_two_open_bills_never_posts_and_names_both_for_review(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        vendor = _vendor(c)
        one = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 12_345}], number="B-1")
        two = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 12_345}], number="B-2")
        for b in (one, two):
            assert act(c, OWNER, "bill_approve", {"bill_id": b}).status == "committed"
        fid = _ingest(c, _txn("txn-twin", -123.45))
        # Either bill may be the one this row pays: nothing posts, so no second expense, and both bills stay open.
        assert _balance(c, "6900") == 0
        assert _balance(c, "6100") == 24_690
        assert FR.bill(c, OWNER, one)["status"] == "open" and FR.bill(c, OWNER, two)["status"] == "open"
        assert tuple(c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()) == (
            "new",
            None,
        )
        [(raw,)] = c.execute(
            "SELECT payload FROM fin_events WHERE name='finance.feed.needs_category' AND subject=?", (fid,)
        ).fetchall()
        assert sorted(json.loads(raw)["candidates"]) == sorted([one, two])
        [listed] = [x for x in FR.inbox(c, OWNER, kind="uncategorized")["items"] if x["feed_id"] == fid]
        assert sorted(x["id"] for x in listed["candidates"]) == sorted([one, two])
        # Categorizing it by hand would expense it a second time, so it is refused until a bill takes it.
        refused = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100")})
        assert refused.code == "conflict", refused
        assert _balance(c, "6900") == 0


def test_cash_and_accrual_agree_exactly_once_documents_are_paid_and_partials_recognize_what_was_paid(books):
    rng = random.Random(7)
    with books.transaction() as c:
        vendor = _vendor(c)
        lines = [account(c, code) for code in ("6900", "6100")]
        paid_total = 0
        for n in range(12):
            parts = [
                {"account_id": rng.choice(lines), "amount": rng.randint(1, 99_999)} for _ in range(rng.randint(1, 4))
            ]
            bid = _bill(c, vendor, parts, day=f"2026-10-{rng.randint(1, 14):02d}")
            assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
            total = sum(int(p["amount"]) for p in parts)
            left = total if n % 3 else rng.randint(1, total)  # every third paid only in part
            while left:
                amount = min(left, rng.randint(1, total))
                done = act(
                    c,
                    OWNER,
                    "bill_mark_paid",
                    {
                        "bill_id": bid,
                        "account_id": account(c, "1000"),
                        "amount": amount,
                        "date": f"2026-11-{rng.randint(1, 28):02d}",
                    },
                )
                assert done.status == "committed", done
                left -= amount
                paid_total += amount
            if n % 3 == 0:
                cash, accrual = _pnl(c, "cash"), _pnl(c, "accrual")
                assert sum(cash.values()) == paid_total
                assert sum(accrual.values()) - sum(cash.values()) == _balance(c, "2000") * -1
        unpaid = [str(r[0]) for r in c.execute("SELECT id FROM fin_bills WHERE status='open'")]
        for bid in unpaid:
            assert (
                act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000")}).status
                == "committed"
            )
        assert _pnl(c, "cash") == _pnl(c, "accrual") and _balance(c, "2000") == 0
        # A hand reversal of one payment entry puts that bill back to owing, in AP and the cash view alike.
        entry = c.execute("SELECT entry_id FROM fin_settlements WHERE voided_at IS NULL LIMIT 1").fetchone()[0]
        assert act(c, OWNER, "journal", {"reverses": entry, "date": "2026-11-30"}).status == "committed"
        assert sum(_pnl(c, "accrual").values()) - sum(_pnl(c, "cash").values()) == -_balance(c, "2000") > 0
        bill_entry = c.execute("SELECT entry_id FROM fin_bills LIMIT 1").fetchone()[0]
        assert act(c, OWNER, "journal", {"reverses": bill_entry}).code == "conflict"  # void the bill instead


def test_an_invoice_paid_in_part_and_written_off_leaves_ar_at_zero_and_cash_income_at_what_came_in(books):
    with books.transaction() as c:
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        made = act(
            c,
            OWNER,
            "invoice_create",
            {
                "customer_id": customer,
                "invoice_date": "2026-10-01",
                "terms_days": 10,
                "lines": [{"account_id": account(c, "4000"), "amount": 100_000}],
            },
        )
        iid = str(made.result["invoice_id"])
        assert made.result["number"] == "INV-0001"
        sent = act(c, OWNER, "invoice_send", {"invoice_id": iid})
        assert sent.status == "committed" and sent.result["document"]["total"] == 100_000
        got = act(
            c,
            OWNER,
            "invoice_record_payment",
            {"invoice_id": iid, "amount": 60_000, "account_id": account(c, "1000"), "date": "2026-10-12"},
        )
        assert got.result["status"] == "partial" and got.result["remaining"] == 40_000
        off = act(c, OWNER, "invoice_write_off", {"invoice_id": iid})
        assert off.result["status"] == "paid" and off.result["written_off"] == 40_000
        assert act(c, OWNER, "invoice_void", {"invoice_id": iid}).code == "conflict"
        assert _balance(c, "1200") == 0
        assert _pnl(c, "accrual") == {"4000": 100_000, "6900": 40_000}
        assert _pnl(c, "cash") == {"4000": 60_000}
        # Overdue reminders: once per stage, however often the job looks.
        for at in ("2026-10-12T12:00:00.000000Z", "2026-10-13T12:00:00.000000Z", "2026-10-19T12:00:00.000000Z"):
            other = (
                act(
                    c,
                    OWNER,
                    "invoice_create",
                    {
                        "customer_id": customer,
                        "invoice_date": "2026-09-01",
                        "due_date": "2026-10-11",
                        "lines": [{"account_id": account(c, "4000"), "amount": 5_000}],
                    },
                    key=f"inv-late",
                )
                if at.startswith("2026-10-12")
                else None
            )
            if other is not None:
                assert act(c, OWNER, "invoice_send", {"invoice_id": other.result["invoice_id"]}).status == "committed"
            FA.watch_documents(c, at)
            FA.watch_documents(c, at)
        assert [k for _, k in _events(c, "finance.invoice.overdue")] == ["overdue_1", "overdue_7"]


def test_posting_rules_need_passing_examples_run_by_priority_and_ask_raises_needs_category(books):
    fake = FakeMercury()
    connect(books, fake)
    when = {"counterparty": {"matches": "OPENROUTER|ANTHROPIC"}}
    rule = {
        "kind": "posting",
        "name": "AI",
        "when": when,
        "outcome": {"outcome": "post", "account_id": "", "tags": {"team": "eng"}},
        "examples": [
            {"input": {"counterparty": "OPENROUTER INC"}, "expect": "post"},
            {"input": {"counterparty": "Acme Cafe"}, "expect": "none"},
        ],
    }
    with books.transaction() as c:
        rule["outcome"]["account_id"] = account(c, "6100")
        bad = {**rule, "examples": [{"input": {"counterparty": "Acme Cafe"}, "expect": "post"}]}
        assert act(c, OWNER, "rule_create", bad).code == "invalid"
        assert (
            act(
                c, OWNER, "rule_create", {**rule, "outcome": {"outcome": "post", "account_id": account(c, "2000")}}
            ).code
            == "not_found"
        )  # never straight to payables
        assert act(c, OWNER, "rule_create", {**rule, "priority": 50}).status == "committed"
        split = {
            **rule,
            "name": "AI split",
            "priority": 10,
            "outcome": {
                "outcome": "post",
                "split": [
                    {"account_id": account(c, "6100"), "share": 7_500},
                    {"account_id": account(c, "6000"), "share": 2_500},
                ],
            },
        }
        assert act(c, OWNER, "rule_create", split).status == "committed"
        ask = {
            "kind": "posting",
            "name": "Cafe asks",
            "when": {"counterparty": "Acme Cafe"},
            "outcome": {"outcome": "ask"},
            "examples": [{"input": {"counterparty": "Acme Cafe"}, "expect": "ask"}],
        }
        assert act(c, OWNER, "rule_create", ask).status == "committed"
        tested = act(c, OWNER, "rule_test", {"kind": "posting", "when": when, "outcome": rule["outcome"]})
        assert tested.status == "committed"
        _ingest(c, _txn("txn-ai", -100.01, who="ANTHROPIC PBC", kind="debitCardTransaction"))
        _ingest(c, _txn("txn-cafe", -12.0, who="Acme Cafe", kind="debitCardTransaction"))
        assert (_balance(c, "6100"), _balance(c, "6000")) == (7_500, 2_501)  # the split, rounding to the last
        assert _balance(c, "6900") == 1_200
        cafe = c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-cafe'").fetchone()[0]
        assert (cafe, "") in _events(c, "finance.feed.needs_category")
        ai = c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-ai'").fetchone()[0]
        assert (ai, "") not in _events(c, "finance.feed.needs_category")
        # A bot's rule waits for a finance admin, even with finance.rules.
        assert act(c, OWNER, "right_grant", {"teammate": "bot:coder", "right": "finance.rules"}).status == "committed"
        web = {**rule, "name": "Bot AI", "outcome": {**rule["outcome"], "tags": {"team": "web"}}}
        act(c, OWNER, "view_grant", {"subject": "bot:coder", "what": "expenses", "whose": "team", "whose_team": "web"})
        assert act(c, "bot:coder", "rule_create", web).status == "needs_approval"


def test_a_bill_line_naming_an_item_keeps_the_item_when_a_posting_rule_supplies_its_account(books):
    with books.transaction() as c:
        vendor = str(act(c, OWNER, "contact_create", {"name": "ACME PARTS", "kind": "vendor"}).result["contact_id"])
        item = str(
            act(
                c,
                OWNER,
                "item_create",
                {"name": "Field visit", "kind": "service", "income_account_id": account(c, "4000")},
            ).result["item_id"]
        )
        rule = {
            "kind": "posting",
            "name": "Parts",
            "when": {"counterparty": {"matches": "ACME PARTS"}},
            "outcome": {"outcome": "post", "account_id": account(c, "6100")},
            "examples": [
                {"input": {"counterparty": "ACME PARTS"}, "expect": "post"},
                {"input": {"counterparty": "Other"}, "expect": "none"},
            ],
        }
        assert act(c, OWNER, "rule_create", rule).status == "committed"
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": vendor,
                "number": "B-9",
                "bill_date": "2026-10-05",
                "due_date": "2026-11-05",
                "lines": [{"item_id": item, "amount": 5000, "description": "visit"}],
            },
        )
        assert made.status == "committed", made
        lines = c.execute(
            "SELECT account_id, item_id, amount FROM fin_bill_lines WHERE bill_id=?", (made.result["bill_id"],)
        ).fetchall()
        assert [(str(r[0]), str(r[1]), int(r[2])) for r in lines] == [(account(c, "6100"), item, 5000)]


def test_defaults_are_seeded_once_stay_as_edited_and_guard_bots(books):
    with books.transaction() as c:
        ids = [str(r[0]) for r in c.execute("SELECT id FROM fin_rules WHERE id LIKE 'rule:bot-%' ORDER BY id")]
        assert ids == [
            "rule:bot-books-over-5000",
            "rule:bot-card-single-use-over-200",
            "rule:bot-card-standing",
            "rule:bot-new-account",
        ]
        assert (
            act(
                c,
                OWNER,
                "rule_update",
                {
                    "rule_id": "rule:bot-books-over-5000",
                    "when": {"kind": ["categorize", "journal"], "actor.kind": "bot", "amount": {"gt": 1_000_000}},
                    "examples": [
                        {
                            "input": {"kind": "journal", "actor.kind": "bot", "amount": 1_000_001},
                            "expect": "needs_approval",
                        }
                    ],
                },
            ).status
            == "committed"
        )
        FA.setup(c, OWNER, LATER)
        assert c.execute("SELECT count(*) FROM fin_rules WHERE id LIKE 'rule:bot-%'").fetchone()[0] == 4
        assert (
            "1000000" in c.execute("SELECT condition FROM fin_rules WHERE id='rule:bot-books-over-5000'").fetchone()[0]
        )
        assert FA.grant_defaults(c, "bot:coder", at=AT) == [
            "finance.book",
            "finance.ap",
            "finance.ar",
            "finance.pay",
            "finance.cards",
            "finance.rules",
        ]
        assert FA.grant_defaults(c, "bot:coder", at=AT) == []
        entry = {
            "date": "2026-10-10",
            "lines": [
                {"account_id": account(c, "6100"), "amount": 900_000, "tags": {"team": "web"}},
                {"account_id": account(c, "1000"), "amount": -900_000},
            ],
        }
        act(c, OWNER, "view_grant", {"subject": "bot:coder", "what": "expenses", "whose": "team", "whose_team": "web"})
        act(c, OWNER, "view_grant", {"subject": "bot:coder", "what": "bs_lines", "account_ids": [account(c, "1000")]})
        assert act(c, "bot:coder", "journal", entry).status == "committed"  # under the edited limit
        big = {
            **entry,
            "lines": [{**entry["lines"][0], "amount": 1_000_001}, {**entry["lines"][1], "amount": -1_000_001}],
        }
        result = act(c, "bot:coder", "journal", big)
        assert result.status == "needs_approval", result
        assert (
            act(c, "bot:coder", "account_create", {"code": "6160", "name": "Tools", "type": "expense"}).status
            == "needs_approval"
        )


def test_rights_and_views_cut_every_new_kind_and_read(books):
    with books.transaction() as c:
        assert act(c, PLAIN, "contact_create", {"name": "Acme Parts", "kind": "vendor"}).code == "denied"
        assert act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.ar"}).status == "committed"
        assert act(c, "human:dan", "contact_create", {"name": "Acme Parts", "kind": "vendor"}).code == "denied"
        customer = act(
            c, "human:dan", "contact_create", {"name": "Acme Shop", "kind": "customer", "tax_id": "12-3456789"}
        )
        assert customer.status == "committed", customer
        vendor = _vendor(c, tax_id="98-7654321")
        assert (
            act(
                c,
                PLAIN,
                "bill_create",
                {
                    "vendor_id": vendor,
                    "bill_date": "2026-10-10",
                    "lines": [{"account_id": account(c, "6100"), "amount": 100}],
                },
            ).code
            == "denied"
        )
        for n in range(3):
            _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 1_000 + n}], number=f"A-{n}")
        assert "98-7654321" not in str(c.execute("SELECT * FROM fin_actions").fetchall())  # sealed, never stored
        FA.grant_defaults(c, "bot:seller", at=AT)
    with books.read() as c:  # a right is an action only: seeing is the view (§7.4, §7.5)
        for read in (FR.bills, FR.contacts):
            with pytest.raises(FA.FinanceError):
                read(c, "bot:seller")
        with pytest.raises(FA.FinanceError):
            FR.invoices(c, "human:dan")
        assert FR.search(c, "bot:seller", kind="bill", q="A-")["results"] == []
    with books.transaction() as c:
        for who, what in (("bot:seller", "payables"), ("human:dan", "receivables")):
            assert act(c, OWNER, "view_grant", {"subject": who, "what": what}).status == "committed"
    with books.read() as c:
        assert FR.contacts(c, "human:dan")["contacts"][0]["tax_id_last4"] is None  # last 4 for admins only
        assert {x["tax_id_last4"] for x in FR.contacts(c, OWNER)["contacts"]} == {"6789", "4321"}
        page = FR.bills(c, OWNER, limit=2)
        assert len(page["bills"]) == 2 and page["next_cursor"]
        assert len(FR.bills(c, OWNER, cursor=page["next_cursor"])["bills"]) == 1
        for who in ("human:ben", "bot:coder", "human:dan"):  # manager, plain bot, AR only
            with pytest.raises(FA.FinanceError):
                FR.bills(c, who)
        assert len(FR.bills(c, "bot:seller")["bills"]) == 3  # a bot with the grants
        assert FR.invoices(c, "human:dan")["invoices"] == []
        assert FR.pay_from(c, "bot:seller")["accounts"] == []  # nothing connected
        assert FR.search(c, "human:ben", kind="bill", q="A-")["results"] == []
        assert len(FR.search(c, "bot:seller", kind="bill", q="A-")["results"]) == 3


def test_due_soon_cash_below_and_period_ready_fire_once_per_stage_crossing_and_month(books, monkeypatch):
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        bid = _bill(c, _vendor(c), [{"account_id": account(c, "6100"), "amount": 5_000}], due_date="2026-10-20")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert act(c, OWNER, "payment_settings", {"cash_below": 999_999_999}).status == "committed"
        assert act(c, "human:ben", "payment_settings", {"cash_below": 1}).code == "denied"
        monkeypatch.setattr(FR, "ready_months", lambda c, at=None: ["2026-09"])
        for at in (AT, AT, "2026-10-19T12:00:00.000000Z", "2026-10-19T13:00:00.000000Z"):
            FA.watch_documents(c, at)
        assert [k for _, k in _events(c, "finance.bill.due_soon")] == ["due_in_7", "due_in_1"]
        assert _events(c, "finance.cash.below") == [("company", "n1")]
        assert _events(c, "finance.period.ready") == [("2026-09", "")]
        checklist = FR.close_checklist(c, OWNER, "2026-09")
        assert not checklist["ready"] and {x["key"] for x in checklist["checks"]} >= {"reconciled", "draft_bills"}
        FA.drain_events(c, LATER)
        assert c.execute("SELECT count(*) FROM fin_events WHERE drained_at IS NULL").fetchone()[0] == 0


def test_marked_paid_from_checking_then_its_bank_row_arrives_posts_cash_once_and_clears_ap_once(books):
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        vendor = _vendor(c)
        bank = _balance(c, "1000")
        # A row the bank showed before anyone marked the bill paid: Other expenses, until the mark-paid links it.
        early = _ingest(c, _txn("txn-m0", -99.0, day="2026-10-12"))
        one, two, early_bill, outside = (
            _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": n}], number=f"M-{n}")
            for n in (25_000, 7_000, 9_900, 1_000)
        )
        for b in (one, two, early_bill, outside):
            assert act(c, OWNER, "bill_approve", {"bill_id": b}).status == "committed"
        paid = act(c, OWNER, "bill_mark_paid", {"bill_id": one, "money_account_id": _checking(c), "date": "2026-10-13"})
        assert paid.status == "committed", paid
        assert (paid.result["from"], paid.result["status"]) == ("expected", "paid")
        named = act(
            c, OWNER, "bill_mark_paid", {"bill_id": two, "account_id": account(c, "1000"), "date": "2026-10-13"}
        )
        assert named.result["from"] == "expected"  # the account's own line names the account
        assert _balance(c, "1000") - bank == -32_000 - 9_900
        rows = [
            _ingest(c, _txn("txn-m1", -250.0, day="2026-10-14")),
            _ingest(c, _txn("txn-m2", -70.0, day="2026-10-15")),
        ]
        linked = [c.execute("SELECT entry_id, status FROM fin_feed_txns WHERE id=?", (r,)).fetchone() for r in rows]
        assert [tuple(x) for x in linked] == [(paid.result["entry_id"], "posted"), (named.result["entry_id"], "posted")]
        late = act(c, OWNER, "bill_mark_paid", {"bill_id": early_bill, "money_account_id": _checking(c)})
        assert (late.result["from"], late.result["feed_id"]) == ("feed", early)
        assert _balance(c, "1000") - bank == -32_000 - 9_900  # every bank row posted once
        assert (_balance(c, "2000"), _balance(c, "6900"), _balance(c, "6100")) == (-1_000, 0, 42_900)
        assert not {r for r, _ in _events(c, "finance.feed.needs_category")} & set(rows)
        # Paid outside every connected account: a clearing line the feed never touches.
        away = act(c, OWNER, "bill_mark_paid", {"bill_id": outside})
        assert away.result["from"] == "account" and _balance(c, "1050") == -1_000 and _balance(c, "2000") == 0
        # The bank cancels a linked row: the bill owes it again and its bank line is given back.
        _ingest(c, {**_txn("txn-m1", -250.0, day="2026-10-14"), "status": "cancelled"}, LATER)
        assert FR.bill(c, OWNER, one)["status"] == "open"
        assert (_balance(c, "2000"), _balance(c, "1000") - bank) == (-25_000, -7_000 - 9_900)


def test_a_posting_rule_categorizes_a_tico_card_charge_and_keeps_the_holder_card_use_and_liability(books):
    from backend.tests.helpers.finance_banking import _arrives, _card_for_eve, _card_holds, _card_use

    fake = FakeMercury()
    fake.balances["credit-io"] = 0
    connect(books, fake)
    _, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        rule = {
            "kind": "posting",
            "name": "Hosting",
            "when": {"counterparty": {"matches": "Cloud"}},
            "outcome": {
                "outcome": "post",
                "account_id": account(c, "5100"),
                "tags": {"teammate": "human:gus", "project": "site"},
            },
            "examples": [{"input": {"counterparty": "Acme Cloud"}, "expect": "post"}],
        }
        assert act(c, OWNER, "rule_create", rule).status == "committed"
    _arrives(fake, MERCURY["txn_card_pending"], 1, "evt-0001")
    sync_once(books, fake, HOURS[1])
    _arrives(fake, MERCURY["txn_card_posted"], 2, "evt-0002")
    sync_once(books, fake, HOURS[2])
    with books.read() as c:
        entry = c.execute("SELECT entry_id FROM fin_feed_txns WHERE card_id=?", (card_id,)).fetchone()[0]
        codes = {str(r[0]): str(r[1]) for r in c.execute("SELECT id, code FROM fin_accounts")}
        lines = [(codes[x.account_id], dict(x.tags), x.amount) for _, x in SL.entry_lines(c, entry)]
        assert ("5100", {"teammate": "human:eve", "team": "web", "project": "site"}, 4_500) in lines
        assert [a for code, _, a in lines if code == "2101"] == [-4_500]  # still on the card liability
        assert _card_use(c, card_id, "2026-10") == 4_500 and _card_holds(c) == [(4_250, "settled")]
        assert not _events(c, "finance.feed.needs_category")


def test_a_vendor_has_one_key_across_its_bills_and_card_rows(books):
    """Spec §3, §4.4: a card row whose merchant is a vendor contact's name (any case) posts under the contact's id, so
    one vendor budget counts the vendor's bill line and card row once each, and spend-by vendor shows one row. The
    budget was made on the plain name before the contact existed; it matches once the contact does."""
    from backend.modules.finance.finance import budgeting
    from backend.tests.helpers.finance_banking import _arrives, _card_for_eve

    fake = FakeMercury()
    fake.balances["credit-io"] = 0
    connect(books, fake)
    cloud, _ = _card_for_eve(books, fake)  # a Cloud budget on 6100, eve's card on it
    sync_once(books, fake)
    with books.transaction() as c:
        line = account(c, "6100")
        by_name = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Acme Cloud", "account_id": line, "vendor": "acme cloud", "parent_id": cloud, "amount": 50_000},
        )
        assert by_name.status == "committed", by_name
        vendor = _vendor(c, "Acme Cloud")
        rule = {
            "kind": "posting",
            "name": "Hosting",
            "when": {"counterparty": {"matches": "CLOUD"}},
            "outcome": {"outcome": "post", "account_id": line},
            "examples": [{"input": {"counterparty": "ACME CLOUD"}, "expect": "post"}],
        }
        assert act(c, OWNER, "rule_create", rule).status == "committed"
        bid = _bill(c, vendor, [{"account_id": line, "amount": 20_000}])
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
    shouted = {"counterpartyNickname": "ACME CLOUD"}  # the contact's name in another case
    _arrives(fake, {**MERCURY["txn_card_pending"], **shouted}, 1, "evt-0001")
    sync_once(books, fake, HOURS[1])
    _arrives(fake, {**MERCURY["txn_card_posted"], **shouted}, 2, "evt-0002")
    sync_once(books, fake, HOURS[2])
    with books.read() as c:
        assert (
            c.execute("SELECT counterparty FROM fin_feed_txns WHERE card_id IS NOT NULL").fetchone()[0] == "ACME CLOUD"
        )
        keys = [
            str(r[0])
            for r in c.execute(
                "SELECT l.contact_id FROM fin_lines l JOIN fin_accounts a ON "
                "a.id=l.account_id WHERE a.code='6100' ORDER BY l.amount"
            )
        ]
        assert keys == [vendor, vendor]  # the card row and the bill line, one key
        assert budgeting.budget_state(c, str(by_name.result["budget_id"]), AT).actual == 24_500
        rows = FR.spend_by(c, OWNER, "vendor", "2026-10-01", "2026-10-31", account_id=line)["rows"]
        assert [(r["key"], r["label"], r["amount"]) for r in rows] == [(vendor, "Acme Cloud", 24_500)]


def test_vendor_keys_fold_names_aliases_keep_history_and_inactive_contacts_capture_nothing_new(books):
    """Spec §3, §4.4 through fin_vendor_aliases: a plain name is keyed folded (ÉCOLE is école); a budget on a name keeps
    its actual as a contact takes the name and is renamed (the old name stays an alias); a budget on a contact's name
    stores its id; siblings on one vendor are refused, and so is a rename that would make two count the same spend;
    an inactive contact's name captures no new bank row; a merchant with no contact reads as its newest row's text."""
    from backend.modules.finance.finance import budgeting
    from backend.tests.helpers.finance_fixtures import spend

    connect(books, FakeMercury())

    def stored(c, bid):
        return c.execute("SELECT vendor FROM fin_budgets WHERE id=?", (bid,)).fetchone()[0]

    def actual(c, bid):
        return budgeting.budget_state(c, bid, AT).actual

    with books.transaction() as c:
        line = account(c, "6100")
        root = str(
            act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": line, "amount": 100_000}).result["budget_id"]
        )

        def budget(name, vendor):
            return act(
                c,
                OWNER,
                "budget_create",
                {"name": name, "account_id": line, "vendor": vendor, "parent_id": root, "amount": 10_000},
            )

        ecole = str(budget("Ecole", "école").result["budget_id"])
        spend(c, "6100", 3_000, vendor="ÉCOLE ")
        assert (stored(c, ecole), actual(c, ecole)) == ("école", 3_000)
        acme = budget("Acme", "acme cloud")
        assert acme.status == "committed", acme
        twin = budget("Twin", "Acme Cloud")
        assert (twin.status, twin.reason) == ("failed", "it overlaps budget Acme")
        bid = str(acme.result["budget_id"])
        spend(c, "6100", 10_000, vendor="ACME CLOUD")
        assert actual(c, bid) == 10_000
        vendor = _vendor(c, "Acme Cloud")
        assert actual(c, bid) == 10_000  # the contact takes the name, and its history
        assert act(c, OWNER, "contact_update", {"contact_id": vendor, "name": "Acme Hosting"}).status == "committed"
        assert actual(c, bid) == 10_000  # renamed: the old name still maps
        assert act(c, OWNER, "contact_create", {"name": "acme cloud", "kind": "vendor"}).code == "conflict"
        north = _vendor(c, "Northwind")
        on_north = budget("North", "NORTHWIND")
        assert on_north.status == "committed" and stored(c, on_north.result["budget_id"]) == north
        clash = act(c, OWNER, "contact_update", {"contact_id": north, "name": "École"})
        assert (clash.status, clash.code) == ("failed", "conflict") and "Ecole and North" in clash.reason
        gone = _vendor(c, "Globex")
        assert act(c, OWNER, "contact_update", {"contact_id": gone, "active": False}).status == "committed"
        for who in ("GLOBEX", "northwind", "github"):
            rule = {
                "kind": "posting",
                "name": who,
                "when": {"counterparty": {"matches": who}},
                "outcome": {"outcome": "post", "account_id": line},
                "examples": [{"input": {"counterparty": who}, "expect": "post"}],
            }
            assert act(c, OWNER, "rule_create", rule).status == "committed"
        _ingest(c, _txn("txn-globex", -20.0, who="GLOBEX", kind="debitCardTransaction"))
        _ingest(c, _txn("txn-north", -30.0, who="northwind ", kind="debitCardTransaction"))
        _ingest(c, _txn("txn-gh-new", -4.0, who="GitHub", kind="debitCardTransaction"))
        _ingest(c, _txn("txn-gh-old", -4.0, who="GITHUB", day="2026-10-13", kind="debitCardTransaction"))
        keys = {
            str(r[0])
            for r in c.execute(
                "SELECT l.contact_id FROM fin_lines l JOIN fin_entries e ON "
                "e.id=l.entry_id WHERE e.source IN ('bank', 'card') AND l.contact_id<>''"
            )
        }
        assert keys == {"globex", north, "github"}  # inactive: its name only; active: its id
        rows = FR.spend_by(c, OWNER, "vendor", "2026-10-01", "2026-10-31", account_id=line)["rows"]
        labels = {r["label"]: r["amount"] for r in rows}
        assert labels["GitHub"] == 800 and labels["Globex"] == 2_000  # the newest row's text; the alias's contact


def test_a_budget_vendor_name_is_keyed_and_never_takes_a_contact_id(books):
    """A budget counts lines under its vendor's key. A key is folded whole (two long names never meet by truncation) and
    folding it again changes nothing. A contact's id is never another vendor's name, and a stored contact id never goes
    by an alias."""
    from backend.modules.finance.finance import budgeting
    from backend.modules.finance.finance.core.ledger import name_key
    from backend.modules.finance.finance.store import budgets as SB
    from backend.tests.helpers.finance_fixtures import spend

    assert name_key("A" * 79 + "ß") != name_key("A" * 79 + "s")
    assert all(name_key(name_key(x)) == name_key(x) for x in (" ÉCOLE ", "A" * 79 + "ß", "ﬃ STRASSE "))
    with books.transaction() as c:
        line, misc = account(c, "6100"), account(c, "6900")

        def budget(name, on, vendor=""):
            root = act(c, OWNER, "budget_create", {"name": f"{name} line", "account_id": on, "amount": 90_000})
            return str(
                act(
                    c,
                    OWNER,
                    "budget_create",
                    {
                        "name": name,
                        "account_id": on,
                        "vendor": vendor,
                        "amount": 5_000,
                        "parent_id": root.result["budget_id"],
                    },
                ).result["budget_id"]
            )

        bid = budget("Acme", line, "acme cloud")
        spend(c, "6100", 10_000, vendor="acme cloud")
        assert c.execute("SELECT vendor FROM fin_budgets WHERE id=?", (bid,)).fetchone()[0] == "acme cloud"
        assert budgeting.budget_state(c, bid, AT).actual == 10_000
        vendor = _vendor(c, "Acme Cloud")
        assert budgeting.budget_state(c, bid, AT).actual == 10_000  # through the contact's alias too
        held = budget("Acme Co", misc, vendor)
        took = act(c, OWNER, "contact_create", {"name": vendor.upper(), "kind": "vendor"})
        assert (took.status, took.code) == ("failed", "invalid")
        book = str(c.execute("SELECT id FROM fin_books").fetchone()[0])
        other = _vendor(c, "Globex")
        SAP.alias_add(c, book, vendor, other, AT)  # as if it got in
        assert SB.budgets(c, book)[held].vendor == vendor


def test_vendor_keys_follow_aliases(books):
    """A vendor's keys come from its contact's id and its names, aliases included."""
    from backend.modules.finance.finance.store import ap as SAP

    with books.transaction() as c:
        book = str(c.execute("SELECT id FROM fin_books").fetchone()[0])
        vendor = _vendor(c, "Acme Supplies")
        SAP.alias_add(c, book, "acme supplies co", vendor, AT)
    with books.read() as c:
        keys = SAP.vendor_keys(c, book, vendor)
        assert keys[0] == vendor and "acme supplies co" in keys and "ACME SUPPLIES CO" not in keys


def test_a_long_vendor_name_whose_key_folds_longer_still_reclassifies_and_settles(books):
    """Codex fix check: 79 A's and ß fold to an 81-character key (names are capped at 80 before folding, keys never
    after). A reconciled debit under that name, found as a lost payment, moves to the payment's line and settles:
    lines take back the stored folded key."""
    from backend.modules.finance.finance.core import ledger as L
    from backend.modules.finance.finance.core.errors import FinanceError
    from backend.modules.finance.finance.core.ledger import name_key
    from backend.tests.helpers.finance_payments import _debit, _lost_send, _reconcile

    long = "A" * 79 + "ß"
    assert len(name_key(long)) == 81
    assert L.line({"account_id": "a", "amount": 1, "contact_id": name_key(long)}, "USD").contact_id == name_key(long)
    with pytest.raises(FinanceError, match="longer than 80"):
        L.line({"account_id": "a", "amount": 1, "contact_id": "A" * 81}, "USD")  # a name as typed stays capped
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _lost_send(books, fake)
    _debit(fake, "txn-lost", "req-9", "evt-lost", counterpartyName=long)
    sync_once(books, fake, HOURS[2])
    with books.transaction() as c:
        fid = _reconcile(c, "txn-lost")
    fake.land({"recipientId": "rcp-1", "amount": 500.0, "externalMemo": f"tico:{key} Acme"}, "req-9", "approved")
    sync_once(books, fake, "2026-11-02T13:30:00.000000Z")
    with books.read() as c:
        assert tuple(c.execute("SELECT status, provider_txn_id FROM fin_payments WHERE id=?", (pid,)).fetchone()) == (
            "settled",
            fid,
        )
        assert (
            c.execute(
                "SELECT count(*) FROM fin_entries WHERE source='bank' AND source_id=?", (f"{fid}:reclass",)
            ).fetchone()[0]
            == 1
        )
        keys = {str(r[0]) for r in c.execute("SELECT contact_id FROM fin_lines WHERE contact_id<>''")}
        assert name_key(long) in keys and "acme supplies" in keys
        assert (
            c.execute("SELECT label FROM fin_vendor_labels WHERE name_key=?", (name_key(long),)).fetchone()[0] == long
        )


def test_a_bill_paid_by_a_bank_row_already_on_other_expenses_counts_once_on_its_own_line_in_both_bases(books):
    """E2E re-test: a 30.00 Software bill, approved, marked paid from checking after its bank row posted to Other
    expenses. The row's "Pays bill" entry moves the 30.00 off Other expenses into AP, so the P&L counts the bill once,
    on Software, accrual or cash; Other expenses nets to nothing."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        vendor = _vendor(c, "Acme Cloud")
        fid = _ingest(c, _txn("txn-ac105", -30.0, who="ACME CLOUD", day="2026-10-14"))
        assert _balance(c, "6900") == 3_000  # the automatic default, until linked
        bid = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 3_000}], number="AC-105")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        paid = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c)})
        assert (paid.result["from"], paid.result["feed_id"], paid.result["status"]) == ("feed", fid, "paid"), paid
        for basis in ("accrual", "cash"):
            got = _pnl(c, basis)
            assert (got.get("6100"), got.get("6900")) == (3_000, None), (basis, got)
        assert (_balance(c, "2000"), _balance(c, "6900"), _balance(c, "1000")) == (0, 0, -3_000)
        rows = FR.transactions(c, OWNER, start="2026-10-01", end="2026-10-31", source="entry")["rows"]
        moved = [(r["account"], r["amount"]) for r in rows if r["memo"] == "Pays bill AC-105"]
        assert moved == [("Bill AC-105", -3_000)]  # labelled with the bill it pays


def _no_number(rows, number):
    return [r for r in rows if number in f"{r.get('account')} {r.get('description')} {r.get('memo')}"]


def test_a_pays_bill_line_never_names_the_bill_to_a_teammate_without_payables(books):
    """Grok fix check: gus sees the P&L but not payables. The row's "Pays bill" line still shows, on its own line,
    with no bill number in its line, description or memo; in Transactions and in the line's detail."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        _ingest(c, _txn("txn-ac105", -30.0, who="ACME CLOUD", day="2026-10-14"))
        bid = _bill(c, _vendor(c, "Acme Cloud"), [{"account_id": account(c, "6100"), "amount": 3_000}], number="AC-105")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c)}).status == "committed"
        assert act(c, OWNER, "view_grant", {"subject": "human:gus", "what": "pnl"}).status == "committed"
    with books.read() as c:
        rows = FR.transactions(c, "human:gus", start="2026-10-01", end="2026-10-31", source="entry")["rows"]
        moved = [(r["account"], r["amount"]) for r in rows if r["entry_id"] and r["amount"] == -3_000]
        assert moved == [("Other expenses", -3_000)], rows
        assert _no_number(rows, "AC-105") == [], _no_number(rows, "AC-105")
        detail = FR.line_detail(c, "human:gus", account(c, "6900"), "2026-10-01", "2026-10-31", at=AT)
        assert len(detail["entries"]) == 2 and _no_number(detail["entries"], "AC-105") == []
        mine = FR.line_detail(c, OWNER, account(c, "6900"), "2026-10-01", "2026-10-31", at=AT)
        assert "Pays bill AC-105" in {e["memo"] for e in mine["entries"]}


def test_a_reversed_pays_bill_entry_still_never_names_the_bill_and_search_cannot_find_it(books):
    """Fix check: the "Pays bill AC-105" entry is reversed, which voids its settlement. To gus (P&L, no payables) the
    entry and its reversal still show no bill number, and searching for it finds nothing; the owner still finds it."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        _ingest(c, _txn("txn-ac105", -30.0, who="ACME CLOUD", day="2026-10-14"))
        bid = _bill(c, _vendor(c, "Acme Cloud"), [{"account_id": account(c, "6100"), "amount": 3_000}], number="AC-105")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c)}).status == "committed"
        pays = str(c.execute("SELECT id FROM fin_entries WHERE memo='Pays bill AC-105'").fetchone()[0])
        back = act(c, OWNER, "journal", {"reverses": pays})
        assert back.status == "committed", back
        assert (
            c.execute(
                "SELECT count(*) FROM fin_settlements WHERE entry_id=? AND voided_at IS NULL", (pays,)
            ).fetchone()[0]
            == 0
        )
        assert act(c, OWNER, "view_grant", {"subject": "human:gus", "what": "pnl"}).status == "committed"
    with books.read() as c:
        rows = FR.transactions(c, "human:gus", start="2026-10-01", end="2026-10-31", source="entry")["rows"]
        assert sorted(r["amount"] for r in rows if r["account_id"] == account(c, "6900")) == [-3_000, 3_000, 3_000]
        assert _no_number(rows, "AC-105") == [], _no_number(rows, "AC-105")
        detail = FR.line_detail(c, "human:gus", account(c, "6900"), "2026-10-01", "2026-10-31", at=AT)
        assert len(detail["entries"]) == 3 and _no_number(detail["entries"], "AC-105") == []
        assert FR.transactions(c, "human:gus", start="2026-10-01", end="2026-10-31", q="AC-105")["rows"] == []
        found = FR.transactions(c, OWNER, start="2026-10-01", end="2026-10-31", source="entry", q="AC-105")["rows"]
        assert {r["memo"] for r in found} >= {"Pays bill AC-105"}


def test_line_detail_hides_a_pays_bill_line_for_a_private_bill_amount_and_all(books):
    """Fix check: a payroll bill (private line) marked paid from a bank row already on Other expenses. Its "Pays
    bill" line moves the spend off Other expenses; to gus (P&L totals, no payroll detail) neither that line nor the
    row's own line shows in Other expenses' detail, as in Transactions. The owner sees both."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "account_create",
            {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
        )
        payroll = str(made.result["account_id"])
        act(c, OWNER, "private_lines_set", {"account_id": payroll, "others_see": "totals"})
        _ingest(c, _txn("txn-pay", -40.0, who="ACME PAYROLL", day="2026-10-14"))
        bid = _bill(c, _vendor(c, "Acme Payroll"), [{"account_id": payroll, "amount": 4_000}], number="PR-7")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        paid = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c)})
        assert paid.result["from"] == "feed", paid
        assert act(c, OWNER, "view_grant", {"subject": "human:gus", "what": "pnl"}).status == "committed"
    with books.read() as c:
        mine = FR.line_detail(c, OWNER, account(c, "6900"), "2026-10-01", "2026-10-31", at=AT)
        assert sorted(e["amount"] for e in mine["entries"]) == [-4_000, 4_000]
        gus = FR.line_detail(c, "human:gus", account(c, "6900"), "2026-10-01", "2026-10-31", at=AT)
        assert gus["entries"] == [], gus["entries"]
        rows = FR.transactions(c, "human:gus", start="2026-10-01", end="2026-10-31", source="entry")["rows"]
        assert [r for r in rows if abs(r["amount"]) == 4_000] == []


def test_a_pays_invoice_line_never_names_an_invoice_with_a_private_line(books):
    """Grok fix check: an invoice with a line on a private account is cut from dan's receivables (keep_docs), so its
    "Pays invoice" line shows the line it moved off, with no invoice number, to dan; the owner sees the invoice.
    Private lines are expense lines today, so the income line is made private in the store, as a later rule might."""
    from backend.modules.finance.finance.store import access as SA

    connect(books, FakeMercury())
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "account_create",
            {"code": "4100", "name": "Advisory", "type": "income", "parent_id": account(c, "4000")},
        )
        private = str(made.result["account_id"])
        SA.set_private(c, private, "totals", [], OWNER, AT)
        SA.bump_view(c, f"private {private}", AT)
        row = _ingest(c, _txn("txn-inv", 500.0, who="ACME RETAIL", day="2026-10-14", kind="incomingDomesticWire"))
        assert act(c, OWNER, "categorize", {"feed_id": row, "account_id": account(c, "4000")}).status == "committed"
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        made = act(
            c,
            OWNER,
            "invoice_create",
            {
                "customer_id": customer,
                "invoice_date": "2026-10-01",
                "terms_days": 30,
                "lines": [{"account_id": private, "amount": 50_000}],
            },
        )
        assert made.status == "committed", made
        iid = str(made.result["invoice_id"])
        assert act(c, OWNER, "invoice_send", {"invoice_id": iid}).status == "committed"
        got = act(
            c, OWNER, "invoice_record_payment", {"invoice_id": iid, "amount": 50_000, "account_id": account(c, "1000")}
        )
        assert (got.result["from"], got.result["status"]) == ("feed", "paid"), got
        for what in ("pnl", "receivables"):
            assert act(c, OWNER, "view_grant", {"subject": "human:dan", "what": what}).status == "committed"
    with books.read() as c:
        assert FR.invoices(c, "human:dan")["invoices"] == []  # cut from dan's receivables
        mine = FR.transactions(c, OWNER, start="2026-10-01", end="2026-10-31", source="entry")["rows"]
        assert [r["account"] for r in mine if r["memo"] == "Pays invoice INV-0001"] == ["Invoice INV-0001"]
        rows = FR.transactions(c, "human:dan", start="2026-10-01", end="2026-10-31", source="entry")["rows"]
        assert [r for r in rows if r["entry_id"] and r["amount"] == 50_000], rows
        assert _no_number(rows, "INV-0001") == [], rows


def test_sync_now_polls_payments_waiting_on_the_bank_so_a_rejection_lands_at_once(books):
    """E2E re-test: Sync now on a connection also makes its payments waiting in Mercury's approval queue due for a
    poll, so a rejection there cancels the payment on that sync, not on the poll cadence."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "payment_create",
            {"recipient_id": rid, "amount": 7_000, "account_id": account(c, "6100"), "money_account_id": _checking(c)},
        )
        pid = str(made.result["payment_id"])
    sync_once(books, fake, HOURS[1])

    def status(c):
        return str(c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0])

    with books.read() as c:
        assert status(c) == "awaiting_bank_approval"
        request = str(c.execute("SELECT provider_request_id FROM fin_payments WHERE id=?", (pid,)).fetchone()[0])
    fake.requests[request] = {**fake.requests[request], "status": "rejected"}
    soon = "2026-10-15T14:31:00.000000Z"
    sync_once(books, fake, soon)
    with books.transaction() as c:
        assert status(c) == "awaiting_bank_approval"  # not yet due on its own cadence
        cid = str(c.execute("SELECT id FROM fin_connections").fetchone()[0])
        assert act(c, OWNER, "connection_sync", {"connection_id": cid}, at=soon).status == "committed"
    sync_once(books, fake, soon)
    with books.read() as c:
        assert status(c) == "canceled"


def test_padded_ids_are_stored_trimmed_so_a_reschedule_still_withdraws_the_ask(books):
    """Codex fix check: a payment_create for " bill:<id> " waits on dan; a reschedule sent with " <id> " withdraws it,
    and both payloads are stored with the trimmed ids the planners read."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        bid = _scheduled_today(c, ask=True)
        rid = str(c.execute("SELECT id FROM fin_recipients").fetchone()[0])
        ask = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": f" {rid} ",
                "amount": 50_000,
                "obligation": f" bill:{bid} ",
                "account_id": account(c, "2000"),
                "money_account_id": _checking(c),
            },
        )
        assert ask.status == "needs_approval", ask
        moved = act(
            c,
            OWNER,
            "bill_schedule",
            {"bill_id": f"  {bid} ", "pay_on": "2026-11-15", "money_account_id": f"{_checking(c)} "},
        )
        assert moved.status == "committed", moved
        assert FA.action(c, ask.action_id).status == "withdrawn"

        def stored(aid):
            return json.loads(c.execute("SELECT payload FROM fin_actions WHERE id=?", (aid,)).fetchone()[0])

        assert (stored(ask.action_id)["obligation"], stored(ask.action_id)["recipient_id"]) == (f"bill:{bid}", rid)
        assert stored(moved.action_id)["bill_id"] == bid
        assert FR.bill(c, OWNER, bid)["status"] == "scheduled"


def test_a_request_stored_with_padded_ids_before_trimming_still_replays(books):
    """Fix check: an action stored before ids were trimmed (its payload holds " <id> ") replays for the same key,
    padded or not, rather than answering that the key was used for a different request."""
    with books.transaction() as c:
        vendor = _vendor(c)
        first = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": vendor,
                "bill_date": "2026-10-10",
                "lines": [{"account_id": account(c, "6100"), "amount": 1_000}],
            },
            key="old",
        )
        assert first.status == "committed", first
        row = json.loads(c.execute("SELECT payload FROM fin_actions WHERE id=?", (first.action_id,)).fetchone()[0])
        c.execute(
            "UPDATE fin_actions SET payload=? WHERE id=?",
            (json.dumps({**row, "vendor_id": f" {vendor} "}, sort_keys=True), first.action_id),
        )
        for sent in (f" {vendor} ", vendor):
            again = act(
                c,
                OWNER,
                "bill_create",
                {
                    "vendor_id": sent,
                    "bill_date": "2026-10-10",
                    "lines": [{"account_id": account(c, "6100"), "amount": 1_000}],
                },
                key="old",
            )
            assert (again.replayed, again.action_id) == (True, first.action_id), again


def test_rescheduling_a_bill_withdraws_its_waiting_pay_approval_so_the_old_day_never_pays(books):
    """Codex fix check: a scheduled bill's payment waits on dan's approval; the bill is rescheduled to Nov 15. The
    waiting payment_create is withdrawn with its approval, so approving it later runs nothing, the bill stays
    scheduled for its new day, and that day asks afresh. A live payment still refuses a reschedule."""
    from backend import hubdb as H
    from backend import task_asks

    connect(books, FakeMercury())
    with books.transaction() as c:
        bid = _scheduled_today(c, ask=True)
        FA.watch_documents(c, AT)
        old = FA.action(c, str(FR.bill(c, OWNER, bid)["schedule"]["action_id"]))
        assert old.status == "needs_approval", old
        moved = act(
            c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": "2026-11-15", "money_account_id": _checking(c)}
        )
        assert moved.status == "committed", moved
        assert FA.action(c, old.action_id).status == "withdrawn"
        assert task_asks.standing(c, str(old.approval_id)) == task_asks.WITHDRAWN
        with pytest.raises(H.Refused):  # an OK that was withdrawn cannot be given
            give(c, str(old.approver), str(old.approval_id))
        assert FA.approval_decided(c, str(old.approval_id), AT).status == "withdrawn"
        bill = FR.bill(c, OWNER, bid)
        assert (bill["status"], bill["pay_on"], bill["payment"]) == ("scheduled", "2026-11-15", None)
        FA.watch_documents(c, AT)
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        FA.watch_documents(c, "2026-11-15T12:00:00.000000Z")
        again = FA.action(c, str(FR.bill(c, OWNER, bid)["schedule"]["action_id"]))
        assert again.action_id != old.action_id and again.status == "needs_approval"
        give(c, str(again.approver), str(again.approval_id))
        assert FA.approval_decided(c, str(again.approval_id), "2026-11-15T12:00:00.000000Z").status == "committed"
        refused = act(
            c,
            OWNER,
            "bill_schedule",
            {"bill_id": bid, "pay_on": "2026-11-20", "money_account_id": _checking(c)},
            at="2026-11-15T12:00:00.000000Z",
        )
        assert (refused.status, refused.code) == ("failed", "conflict"), refused


def _settled(c, table: str, row_id: str) -> tuple[dict[str, object], int]:
    """A document's whole row and the number of journal entries: what a refused settlement must leave as it was."""
    row = dict(c.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
    return row, int(c.execute("SELECT COUNT(*) FROM fin_entries").fetchone()[0])


def test_an_explicit_zero_settles_nothing_on_an_invoice_write_off_or_payment(books):
    """An amount of 0 (or less) is refused, never read as the whole balance left: the write-off and the payment fail
    before anything posts, and the invoice and the journal stay exactly as they were."""
    with books.transaction() as c:
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        iid = str(
            act(
                c,
                OWNER,
                "invoice_create",
                {
                    "customer_id": customer,
                    "invoice_date": "2026-10-01",
                    "lines": [{"account_id": account(c, "4000"), "amount": 30_000}],
                },
            ).result["invoice_id"]
        )
        assert act(c, OWNER, "invoice_send", {"invoice_id": iid}).status == "committed"
        before = _settled(c, "fin_invoices", iid)
        for amount in (0, -1):
            off = act(c, OWNER, "invoice_write_off", {"invoice_id": iid, "amount": amount})
            paid = act(
                c,
                OWNER,
                "invoice_record_payment",
                {"invoice_id": iid, "amount": amount, "account_id": account(c, "1000")},
            )
            assert (off.status, off.code) == ("failed", "invalid"), off
            assert (paid.status, paid.code) == ("failed", "invalid"), paid
        assert _settled(c, "fin_invoices", iid) == before


def test_an_explicit_zero_pays_nothing_of_a_bill(books):
    """bill_mark_paid with an amount of 0 (or less) is refused before anything posts: the bill stays open with its
    whole balance, and the journal is unchanged."""
    with books.transaction() as c:
        bid = _bill(c, _vendor(c), [{"account_id": account(c, "6100"), "amount": 20_000}])
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        before = _settled(c, "fin_bills", bid)
        for amount in (0, -1):
            got = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000"), "amount": amount})
            assert (got.status, got.code) == ("failed", "invalid"), got
        assert _settled(c, "fin_bills", bid) == before


def test_a_voided_document_reverses_on_its_own_date_and_a_closed_date_rolls_to_the_open_period(books):
    """§4.1: a void reverses on the document's own date. Only a date in a closed period moves to the current open one
    (AT is 2026-10-15), so a September bill's and invoice's reversals stay in September and an August bill's rolls."""
    with books.transaction() as c:
        vendor = _vendor(c)
        bill = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 5_000}], day="2026-09-10")
        assert act(c, OWNER, "bill_approve", {"bill_id": bill}).status == "committed"
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        inv = str(
            act(
                c,
                OWNER,
                "invoice_create",
                {
                    "customer_id": customer,
                    "invoice_date": "2026-09-12",
                    "lines": [{"account_id": account(c, "4000"), "amount": 7_000}],
                },
            ).result["invoice_id"]
        )
        assert act(c, OWNER, "invoice_send", {"invoice_id": inv}).status == "committed"
        assert act(c, OWNER, "bill_void", {"bill_id": bill}).status == "committed"
        assert act(c, OWNER, "invoice_void", {"invoice_id": inv}).status == "committed"
        assert [
            r[0]
            for r in c.execute(
                "SELECT entry_date FROM fin_entries WHERE memo LIKE 'Void %' ORDER BY entry_date"
            ).fetchall()
        ] == ["2026-09-10", "2026-09-12"]
        august = _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 3_000}], day="2026-08-10")
        assert act(c, OWNER, "bill_approve", {"bill_id": august}).status == "committed"
        assert act(c, OWNER, "close_period", {"month": "2026-08"}).status == "committed"
        assert act(c, OWNER, "bill_void", {"bill_id": august}).status == "committed"
        assert [
            r[0]
            for r in c.execute(
                "SELECT entry_date FROM fin_entries WHERE memo LIKE 'Void bill %' AND "
                "entry_date>'2026-09-30' ORDER BY entry_date"
            ).fetchall()
        ] == ["2026-10-15"]


DEC_15 = "2026-12-15T12:00:00.000000Z"  # November and December have come
YEAR_END = "2027-10-15T12:00:00.000000Z"  # a twelve-month prepaid starting in November 2026 has all come


def test_a_prepaid_line_expenses_a_month_at_a_time_and_each_month_posts_once(books):
    """A $1,800 prepaid over twelve months from November counts $150 of expense a month. It sits in prepaid expenses
    until its months come due; each month posts once in its own month; cash waits for the bill's payment."""
    with books.transaction() as c:
        bid = _bill(
            c,
            _vendor(c),
            [{"account_id": account(c, "6100"), "amount": 180_000, "prepaid": {"start": "2026-11", "months": 12}}],
        )
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert (_balance(c, "1150"), _balance(c, "6100"), _balance(c, "2000")) == (180_000, 0, -180_000)
        assert FA.amortize_prepaids(c, DEC_15) == 2
        assert FA.amortize_prepaids(c, DEC_15) == 0
        assert _pnl(c, "accrual", "2026-11-01", "2026-11-30") == {"6100": 15_000}
        assert _pnl(c, "cash", "2026-11-01", "2026-11-30") == {}
        assert (_balance(c, "1150"), _balance(c, "6100")) == (150_000, 30_000)
        assert FA.amortize_prepaids(c, YEAR_END) == 10
        assert (_balance(c, "1150"), _balance(c, "6100")) == (0, 180_000)
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000")}).status == "committed"
        assert _pnl(c, "cash", "2026-10-01", "2026-10-31") == {"6100": 180_000}  # the whole bill, as paid


def test_a_month_not_run_is_expensed_later_in_its_own_month(books):
    with books.transaction() as c:
        bid = _bill(
            c,
            _vendor(c),
            [{"account_id": account(c, "6100"), "amount": 30_000, "prepaid": {"start": "2026-10", "months": 3}}],
        )
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert FA.amortize_prepaids(c, AT) == 1
        assert FA.amortize_prepaids(c, DEC_15) == 2
        assert _pnl(c, "accrual", "2026-11-01", "2026-11-30") == {"6100": 10_000}
        assert _pnl(c, "accrual", "2026-12-01", "2026-12-31") == {"6100": 10_000}
        assert _balance(c, "1150") == 0


def test_voiding_a_prepaid_bill_reverses_the_months_it_expensed(books):
    with books.transaction() as c:
        bid = _bill(
            c,
            _vendor(c),
            [{"account_id": account(c, "6100"), "amount": 180_000, "prepaid": {"start": "2026-10", "months": 12}}],
        )
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        assert FA.amortize_prepaids(c, DEC_15) == 3
        assert act(c, OWNER, "bill_void", {"bill_id": bid, "reason": "entered twice"}).status == "committed"
        assert (_balance(c, "6100"), _balance(c, "1150"), _balance(c, "2000")) == (0, 0, 0)
        assert FA.amortize_prepaids(c, YEAR_END) == 0


def test_a_prepaid_line_is_an_expense_with_a_cent_a_month(books):
    with books.transaction() as c:
        vendor = _vendor(c)
        _bill(
            c,
            vendor,
            [{"account_id": account(c, "6100"), "amount": 1_200, "prepaid": {"start": "2026-10", "months": 12}}],
        )
        for line in (
            {"account_id": account(c, "1000"), "amount": 1_200, "prepaid": {"start": "2026-10", "months": 12}},
            {"account_id": account(c, "6100"), "amount": 5, "prepaid": {"start": "2026-10", "months": 12}},
        ):
            got = act(c, OWNER, "bill_create", {"vendor_id": vendor, "bill_date": "2026-10-10", "lines": [line]})
            assert (got.status, got.code) == ("failed", "invalid"), got


def test_a_bill_or_invoice_dated_in_a_closed_month_names_its_own_date_in_the_memo(books):
    """Spec §4.1: a late document posts in the open period, and its entry names the document's own date, as a late
    bank row does."""
    with books.transaction() as c:
        assert act(c, OWNER, "close_period", {"month": "2026-09"}).status == "committed"
    with books.transaction() as c:
        bid = _bill(c, _vendor(c), [{"account_id": account(c, "6100"), "amount": 5_000}], day="2026-09-20")
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        customer = str(act(c, OWNER, "contact_create", {"name": "Globex", "kind": "customer"}).result["contact_id"])
        made = act(
            c,
            OWNER,
            "invoice_create",
            {
                "customer_id": customer,
                "invoice_date": "2026-09-21",
                "lines": [{"account_id": account(c, "4000"), "amount": 7_000}],
            },
        )
        assert made.status == "committed", made
        iid = str(made.result["invoice_id"])
        assert act(c, OWNER, "invoice_send", {"invoice_id": iid}).status == "committed"
        rows = {
            str(r[0]): (str(r[1]), str(r[2]))
            for r in c.execute(
                "SELECT source_id, entry_date, memo FROM fin_entries WHERE source_id IN (?, ?)", (bid, iid)
            )
        }
        assert rows[bid][0] == AT[:10] and rows[bid][1].endswith("(dated 2026-09-20)"), rows
        assert rows[iid][0] == AT[:10] and rows[iid][1].endswith("(dated 2026-09-21)"), rows


def test_a_bill_line_cannot_post_to_a_bank_a_receivable_a_prepaid_balance_or_a_group_account(books):
    """A bill's lines are expenses: a bank, receivable, prepaid or group account is refused, with the reason."""
    with books.transaction() as c:
        vendor = _vendor(c)
        for code in ("1000", "1100", "1200", "6000"):
            got = act(
                c,
                OWNER,
                "bill_create",
                {
                    "vendor_id": vendor,
                    "bill_date": "2026-10-10",
                    "lines": [{"account_id": account(c, code), "amount": 5_000}],
                },
            )
            assert (got.status, got.code) == ("failed", "invalid"), (code, got)
        _bill(c, vendor, [{"account_id": account(c, "6100"), "amount": 5_000}])


def test_marked_paid_from_a_disconnected_checking_account_goes_through_clearing_and_waits_for_no_bank_row(books):
    """Spec §4.2: marked paid with no connected account, a document goes through the clearing account the feed never
    touches. A disconnected account keeps its connection id, so it must not wait for a bank row that will not come."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        cid = str(c.execute("SELECT id FROM fin_connections").fetchone()[0])
        assert act(c, OWNER, "connection_disconnect", {"connection_id": cid}).status == "committed"
        bid = _bill(c, _vendor(c), [{"account_id": account(c, "6100"), "amount": 5_000}])
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        done = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c)})
        assert done.status == "committed" and done.result["from"] == "account", done
        assert _balance(c, "1050") == -5_000


def test_marked_paid_from_a_checking_account_never_connected_goes_through_clearing(books):
    """Spec §4.3: marked paid with no connected account, a payment goes through clearing, as it does for a disconnected
    one. A never-connected account has no bank row coming either, so its own line is not credited."""
    with books.transaction() as c:
        money = SL.new_id()
        c.execute(
            "INSERT INTO fin_money_accounts(id, book_id, kind, name, provider, account_id, created_at, created_by) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                money,
                SL.book(c).id,
                "bank",
                "Checking",
                "mercury",  # type: ignore[union-attr]
                account(c, "1000"),
                AT,
                OWNER,
            ),
        )
        bid = _bill(c, _vendor(c), [{"account_id": account(c, "6100"), "amount": 5_000}])
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        cash = _balance(c, "1000")
        done = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": money})
        assert done.status == "committed" and done.result["from"] == "account", done
        assert (_balance(c, "1050"), _balance(c, "1000") - cash) == (-5_000, 0)


def test_the_open_totals_read_no_lines_unless_the_viewer_has_accounts_cut(books, monkeypatch):  # noqa: F811
    from backend.modules.finance.finance import tab_ap
    from backend.modules.finance.finance.context import load

    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "account_create",
            {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
        )
        payroll = str(made.result["account_id"])
        vendor = _vendor(c)
        plain = _bill(c, vendor, [{"account_id": account(c, "6900"), "amount": 3_000}], number="A-1")
        private = _bill(
            c, vendor, [{"account_id": payroll, "amount": 4_000}], number="A-2", day="2026-09-01", due_date="2026-09-01"
        )
        for bid in (plain, private):
            assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        read: list[int] = []
        real = SAP.lines

        def counted(c, kind, doc_ids):  # noqa: ANN001, ANN202 - a spy on the store read
            read.append(len(doc_ids))
            return real(c, kind, doc_ids)

        monkeypatch.setattr(SAP, "lines", counted)
        ctx = load(c, AT)
        whole = tab_ap.aging_summary(c, ctx, "bill", set())
        assert (whole["count"], whole["remaining"], whole["more"]) == (2, 7_000, False)
        assert sum(whole["aging"].values()) == 7_000 and whole["aging"]["current"] == 3_000
        assert read == []
        cut = tab_ap.aging_summary(c, ctx, "bill", {payroll})
        assert (cut["count"], cut["remaining"]) == (1, 3_000) and read == [2]


# Finance phase 2 review fixes: one regression per finding. Bills paid by Finance payments are checked against the
# bill and its budgets; payments marked paid meet their bank rows once (combined, ambiguous or renamed); card charges
# and receipts settle documents without a second expense; revised rows, closed months and retags keep the cash view
# right; and the reads cut nested lists, private amounts and unseen accounts. Synthetic fixtures (Acme).
NOV = "2026-11-05T12:00:00.000000Z"


def test_a_bill_payment_must_pay_the_bill_to_ap_and_asks_when_its_budget_is_spent(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        vendor = _vendor(c, recipient_id=rid)
        bid = _approved(c, vendor, 10_000)
        pay = {
            "recipient_id": rid,
            "money_account_id": _checking(c),
            "obligation": f"bill:{bid}",
            "account_id": account(c, "2000"),
            "amount": 10_000,
        }
        # Codex 5: the expense again, more than it owes, or a bill outside these books are refused.
        assert act(c, OWNER, "payment_create", {**pay, "account_id": account(c, "6100")}).code == "invalid"
        assert act(c, OWNER, "payment_create", {**pay, "amount": 10_001}).code == "invalid"
        assert act(c, OWNER, "payment_create", {**pay, "obligation": "bill:nope"}).code == "not_found"
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        before = act(c, "bot:seller", "payment_create", pay, dry_run=True)
        # Codex 6: a hold_payment budget already past its amount sends the bill's payment to a finance admin.
        assert (
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": "hold_payment"},
            ).status
            == "committed"
        )
        asked = act(c, "bot:seller", "payment_create", pay)
        assert (before.status, before.rule, asked.status, asked.rule[:7]) == (
            "committed",
            "",
            "needs_approval",
            "budget:",
        ), asked
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM fin_holds WHERE source='payment'").fetchone()[0] == 0


def test_payments_marked_paid_meet_one_combined_row_and_an_unclear_row_waits_instead_of_posting(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        vendor = _vendor(c)
        bank = _balance(c, "1000")
        one, two = _approved(c, vendor, 10_000, number="C-1"), _approved(c, vendor, 20_000, number="C-2")
        _mark(c, one, date="2026-10-13")
        _mark(c, two, date="2026-10-13")
        # Codex 3: one 300.00 debit named for the rail, not the vendor, pays both marked payments: the bank moves once.
        row = _ingest(c, _txn("txn-c", -300.0, who="MERCURY ACH"))
        assert _balance(c, "1000") - bank == -30_000
        assert (_balance(c, "2000"), _balance(c, "6900"), _balance(c, "6100")) == (0, 0, 30_000)
        assert {str(r[0]) for r in c.execute("SELECT from_id FROM fin_settlements WHERE voided_at IS NULL")} == {row}
        # Two equal payments and an unnamed match: the row waits for a person and posts nothing.
        three, four = _approved(c, vendor, 5_000, number="C-3"), _approved(c, vendor, 5_000, number="C-4")
        _mark(c, three, date="2026-10-14")
        _mark(c, four, date="2026-10-14")
        waits = _ingest(c, _txn("txn-d", -50.0, who="MERCURY ACH"))
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (waits,)).fetchone()[:] == (
            "new",
            None,
        )
        assert waits in {s for s, _ in _events(c, "finance.feed.needs_category")}
        assert _balance(c, "1000") - bank == -40_000 and _balance(c, "6900") == 0
        # A person picks: the row's expected list names both, and feed_match links it like the automatic match.
        listed = FR.feed_expected(c, OWNER, waits, at=AT)["expected"]
        assert sorted(x["number"] for x in listed) == ["C-3", "C-4"]
        pick = {"feed_id": waits, "settlement_ids": [listed[0]["settlement_id"]]}
        assert (
            act(c, OWNER, "feed_match", {**pick, "settlement_ids": [x["settlement_id"] for x in listed]}).code
            == "invalid"
        )  # 100.00 is not the row's 50.00
        assert act(c, "human:eve", "feed_match", pick).code in ("denied", "not_found")
        assert act(c, OWNER, "feed_match", pick, dry_run=True).status == "committed"
        linked = act(c, OWNER, "feed_match", pick)
        assert linked.status == "committed", linked
        assert c.execute("SELECT status FROM fin_feed_txns WHERE id=?", (waits,)).fetchone()[0] == "posted"
        assert _balance(c, "1000") - bank == -40_000 and FR.feed_expected(c, OWNER, waits, at=AT)["expected"] == []


def _unclear_row(c, who: str) -> tuple[str, str]:
    """Two equal payments marked paid from checking wait for a 50.00 debit that `who` names: no name picks one of them,
    so the row stays new. Returns the row and a third open bill owing the same amount to another vendor."""
    vendor = _vendor(c)
    one, two = _approved(c, vendor, 5_000, number="W-1"), _approved(c, vendor, 5_000, number="W-2")
    _mark(c, one, date="2026-10-13")
    _mark(c, two, date="2026-10-13")
    row = _ingest(c, _txn("txn-w", -50.0, who=who))
    assert _unbooked(c, row)
    return row, _approved(c, _vendor(c, "Northwind"), 5_000, number="W-3")


def _unbooked(c, row) -> bool:
    return tuple(c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()) == ("new", None)


def _money(c) -> tuple[int, int, int]:
    return (_balance(c, "1000"), _balance(c, "2000"), _balance(c, "6900"))


def test_an_unbooked_row_that_marked_payments_wait_for_cannot_pay_another_bill(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        row, other = _unclear_row(c, "MERCURY ACH")
        before = _money(c)
        refused = act(c, OWNER, "bill_mark_paid", {"bill_id": other, "feed_id": row})
        dry = act(c, OWNER, "bill_mark_paid", {"bill_id": other, "feed_id": row}, dry_run=True)
        assert (refused.code, dry.code) == ("conflict", "conflict"), (refused, dry)
        assert "feed_match" in refused.reason
        assert FR.bill(c, OWNER, other)["status"] == "open" and _unbooked(c, row)
        assert _money(c) == before


def test_categorizing_an_unclear_row_is_refused_while_marked_payments_wait_for_it(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        # A posting rule for the counterparty does not post the row at ingest: the payments it may settle come first.
        assert (
            act(
                c,
                OWNER,
                "rule_create",
                {
                    "kind": "posting",
                    "name": "Mercury",
                    "when": {"counterparty": {"matches": "MERCURY"}},
                    "outcome": {"outcome": "post", "account_id": account(c, "6100")},
                    "examples": [{"input": {"counterparty": "MERCURY ACH"}, "expect": "post"}],
                },
            ).status
            == "committed"
        )
        row, _ = _unclear_row(c, "MERCURY ACH")
        before = _money(c)
        for dry in (True, False):
            tagged = act(c, OWNER, "categorize", {"feed_id": row, "account_id": account(c, "6900")}, dry_run=dry)
            assert (tagged.status, tagged.code) == ("failed", "conflict"), tagged
            assert "feed_match" in tagged.reason
        assert _unbooked(c, row) and _money(c) == before


def test_a_transfer_row_of_that_amount_is_still_categorized_while_payments_wait(books):  # noqa: F811
    connect(books, FakeMercury())
    with books.transaction() as c:
        _unclear_row(c, "MERCURY ACH")
        # A move between our own accounts is never matched to payments at ingest, so it is not held back either.
        move = _ingest(c, _txn("txn-move", -50.0, who="Savings", kind="internalTransfer"))
        assert _unbooked(c, move)
        tagged = act(c, OWNER, "categorize", {"feed_id": move, "account_id": account(c, "6900")})
        assert tagged.status == "committed", tagged


def test_a_payment_from_the_account_never_takes_a_transfer_row(books):  # noqa: F811
    connect(books, FakeMercury())
    with books.transaction() as c:
        bill = _approved(c, _vendor(c), 5_000, number="T-1")
        # One side of a move between our accounts, with no name: it waits for its other side, never pays a bill.
        move = _ingest(c, _txn("txn-move", -50.0, who="", kind="internalTransfer"))
        _mark(c, bill, date="2026-10-14")
        assert _unbooked(c, move)


def _paid_from_the_account_while_its_row_is_unclear(c, payment: dict[str, object]) -> None:
    """A bill paid from the account waits as an outstanding payment instead of taking the unclear row: the bank moves
    once for the payment, the row stays new, and a person links it (feed_match) to the payment it is."""
    row, other = _unclear_row(c, "Northwind")
    before = _money(c)
    payload = {"bill_id": other, "date": "2026-10-14", **payment}
    dry = act(c, OWNER, "bill_mark_paid", payload, dry_run=True)
    assert dry.status == "committed" and _money(c) == before, dry
    done = act(c, OWNER, "bill_mark_paid", payload)
    assert done.status == "committed", done
    assert (done.result["from"], done.result["feed_id"]) == ("expected", None), done
    assert _unbooked(c, row) and _balance(c, "1000") - before[0] == -5_000
    listed = FR.feed_expected(c, OWNER, row, at=AT)["expected"]
    assert sorted(x["number"] for x in listed) == ["W-1", "W-2", "W-3"]
    pick = next(x["settlement_id"] for x in listed if x["number"] == "W-3")
    assert act(c, OWNER, "feed_match", {"feed_id": row, "settlement_ids": [pick]}).status == "committed"
    assert _balance(c, "1000") - before[0] == -5_000 and FR.bill(c, OWNER, other)["status"] == "paid"


def test_a_bill_paid_by_money_account_waits_instead_of_taking_an_unclear_row(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        _paid_from_the_account_while_its_row_is_unclear(c, {"money_account_id": _checking(c)})


def test_a_bill_paid_on_the_accounts_line_waits_instead_of_taking_an_unclear_row(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        _paid_from_the_account_while_its_row_is_unclear(c, {"account_id": account(c, "1000")})


def test_a_payment_still_takes_its_unbooked_row_when_no_other_payment_waits_for_it(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        row = _ingest(c, _txn("txn-r", 300.0, who="Northwind", kind="externalTransfer"))
        assert _unbooked(c, row)
        customer = str(act(c, OWNER, "contact_create", {"name": "Northwind", "kind": "customer"}).result["contact_id"])
        inv = str(
            act(
                c,
                OWNER,
                "invoice_create",
                {
                    "customer_id": customer,
                    "invoice_date": "2026-10-01",
                    "lines": [{"account_id": account(c, "4000"), "amount": 30_000}],
                },
            ).result["invoice_id"]
        )
        assert act(c, OWNER, "invoice_send", {"invoice_id": inv}).status == "committed"
        done = act(
            c,
            OWNER,
            "invoice_record_payment",
            {"invoice_id": inv, "money_account_id": _checking(c), "date": "2026-10-14"},
        )
        assert (done.status, done.result["from"], done.result["feed_id"], done.result["status"]) == (
            "committed",
            "feed",
            row,
            "paid",
        ), done


def test_a_tico_card_charge_paying_an_entered_bill_clears_ap_instead_of_a_second_expense(books):  # noqa: F811
    from backend.tests.helpers.finance_banking import _arrives, _card_for_eve, _card_holds, _card_use

    fake = FakeMercury()
    fake.balances["credit-io"] = 0
    connect(books, fake)
    _, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        bid = _approved(c, _vendor(c, "Acme Cloud"), 4_500)
    _arrives(fake, MERCURY["txn_card_pending"], 1, "evt-0001")
    sync_once(books, fake, HOURS[1])
    _arrives(fake, MERCURY["txn_card_posted"], 2, "evt-0002")
    fake.balances["credit-io"] = -45.0  # the owed balance moves with the spend (owed negative)
    sync_once(books, fake, HOURS[2])
    with books.read() as c:
        assert FR.bill(c, OWNER, bid)["status"] == "paid"
        assert (_balance(c, "6100"), _balance(c, "2000"), _balance(c, "2101")) == (4_500, 0, -4_500)  # Codex 4
        assert _card_use(c, card_id, "2026-10") == 4_500 and _card_holds(c) == [(4_250, "settled")]


def test_one_receipt_settles_two_invoices_and_a_posted_rows_excess_moves_to_ap_unapplied(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        invoices = []
        for amount in (10_000, 20_000):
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
            invoices.append(str(made.result["invoice_id"]))
        # Codex 8: an uncategorized 300.00 receipt applied to both (the first puts it all in AR).
        got = _ingest(c, _txn("txn-in", 300.0, who="Someone", kind="externalTransfer"))
        for iid in invoices:
            done = act(c, OWNER, "invoice_record_payment", {"invoice_id": iid, "feed_id": got})
            assert done.status == "committed" and done.result["status"] == "paid", done
        assert _balance(c, "1200") == 0
        # Grok 2: a 500.00 debit ingest left in Other expenses pays a 300.00 bill; the other 200.00 waits in AP for the
        # next bill. A row a person or a posting rule categorized keeps the rest where they put it.
        vendor = _vendor(c)
        first, second = _approved(c, vendor, 30_000, number="G-1"), _approved(c, vendor, 20_000, number="G-2")
        out = _ingest(c, _txn("txn-out", -500.0, who="Someone Else"))
        assert _balance(c, "6900") == 50_000
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": first, "feed_id": out}).status == "committed"
        assert (_balance(c, "6900"), _balance(c, "2000")) == (0, 20_000 - 20_000)
        assert act(c, OWNER, "bill_mark_paid", {"bill_id": second, "feed_id": out}).status == "committed"
        assert (_balance(c, "6900"), _balance(c, "2000"), _balance(c, "6100")) == (0, 0, 50_000)
        assert FR.bill(c, OWNER, second)["status"] == "paid"
        by_hand = _ingest(c, _txn("txn-hand", -500.0, who="Someone Else"))
        assert act(c, OWNER, "categorize", {"feed_id": by_hand, "account_id": account(c, "6000")}).status == "committed"
        assert (
            act(
                c,
                OWNER,
                "rule_create",
                {
                    "kind": "posting",
                    "name": "Tools",
                    "when": {"counterparty": {"matches": "Toolshop"}},
                    "outcome": {"outcome": "post", "account_id": account(c, "5000")},
                    "examples": [{"input": {"counterparty": "Acme Toolshop"}, "expect": "post"}],
                },
            ).status
            == "committed"
        )
        by_rule = _ingest(c, _txn("txn-rule", -500.0, who="Acme Toolshop"))
        before = (_balance(c, "6000"), _balance(c, "5000"))
        for row in (by_hand, by_rule):
            bid = _approved(c, vendor, 30_000, number=f"H-{row[:4]}")
            assert act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "feed_id": row}).status == "committed"
        assert (_balance(c, "6000"), _balance(c, "5000")) == (before[0] - 30_000, before[1] - 30_000)
        assert _balance(c, "2000") == 0 and _balance(c, "6900") == 0


def test_a_scheduled_bill_is_matched_by_an_early_vendor_pull_and_pay_due_skips_it(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bid = _approved(c, _vendor(c, recipient_id=rid), 12_000)
        assert (
            act(
                c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": "2026-10-20", "money_account_id": _checking(c)}
            ).status
            == "committed"
        )
        _ingest(c, _txn("txn-pull", -120.0))  # Grok 1
        assert FR.bill(c, OWNER, bid)["status"] == "paid" and _balance(c, "6900") == 0
        FA.watch_documents(c, LATER)
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0


def test_a_revised_payment_row_settles_its_new_amount(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        bid = _approved(c, _vendor(c, recipient_id=rid), 50_000)
        assert (
            act(
                c, OWNER, "bill_schedule", {"bill_id": bid, "pay_on": "2026-10-15", "money_account_id": _checking(c)}
            ).status
            == "committed"
        )
        FA.watch_documents(c, AT)
    sync_once(books, fake, HOURS[1])
    paid = _txn("txn-pay", -500.0, requestId="req-1", day="2026-10-16")
    with books.transaction() as c:
        _ingest(c, paid)
        assert FR.bill(c, OWNER, bid)["status"] == "paid"
        _ingest(c, {**paid, "amount": -400.0}, LATER)  # Codex 9
        bill = FR.bill(c, OWNER, bid)
        assert bill["remaining"] == 10_000 and bill["status"] != "paid"
        assert (_balance(c, "2000"), _balance(c, "6100")) == (-10_000, 50_000)
        assert _pnl(c, "cash").get("6100") == 40_000


def test_a_late_payment_for_a_closed_month_recognizes_cash_in_the_open_one(books):  # noqa: F811
    with books.transaction() as c:
        bid = _approved(c, _vendor(c), 7_000)
        assert act(c, OWNER, "close_period", {"month": "2026-10"}, at=NOV).status == "committed"
        done = act(
            c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000"), "date": "2026-10-20"}, at=NOV
        )
        assert done.status == "committed", done
        assert _pnl(c, "cash", end="2026-10-31") == {}  # Codex 10
        assert _pnl(c, "cash", start="2026-11-01") == {"6100": 7_000}


def test_retagging_a_bill_line_moves_its_cash_attribution(books):  # noqa: F811
    def cash_by_mate(c):
        out: dict[str, int] = {}
        for table in ("fin_rollups", "fin_cash_rollups"):
            for mate, amount in c.execute(
                f"SELECT teammate, SUM(amount) FROM {table} WHERE account_id=? GROUP BY teammate", (account(c, "6100"),)
            ):
                out[mate] = out.get(mate, 0) + int(amount)
        return {k: v for k, v in out.items() if v}

    with books.transaction() as c:
        bid = _approved(c, _vendor(c), 10_000, line={"tags": {"teammate": "human:eve"}})
        act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000"), "amount": 4_000})
        entry = c.execute("SELECT entry_id FROM fin_bills WHERE id=?", (bid,)).fetchone()[0]
        line = next(r for r, x in SL.entry_lines(c, entry) if x.account_id == account(c, "6100"))
        done = act(
            c,
            OWNER,
            "categorize",
            {"mode": "replace", "lines": [{"line_id": str(line["id"]), "tags": {"teammate": "human:gus"}}]},
        )
        assert done.status == "committed", done
        assert cash_by_mate(c) == {"human:gus": 4_000}  # Codex 11
        assert FR.bill(c, OWNER, bid)["lines"][0]["tags"]["teammate"] == "human:gus"
        act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "account_id": account(c, "1000")})
        assert cash_by_mate(c) == {"human:gus": 10_000}


def test_reads_cut_private_amounts_unseen_accounts_and_nested_lists(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        pay = str(
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
            ).result["account_id"]
        )
        act(c, OWNER, "private_lines_set", {"account_id": pay, "others_see": "totals"})
        vendor = _vendor(c, "Acme Payroll")
        _approved(c, vendor, 10_000, code="6200")
        shown = _approved(c, vendor, 2_500, code="6100")
        for who, what in (("human:dan", "payables"), ("human:dan", "receivables")):
            act(c, OWNER, "view_grant", {"subject": who, "what": what})
        act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.ap"})
        act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.book"})
        act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.pay"})
        act(c, OWNER, "view_grant", {"subject": "bot:coder", "what": "expenses", "whose": "team", "whose_team": "web"})
        act(c, OWNER, "right_grant", {"teammate": "bot:coder", "right": "finance.book"})
        for n in range(2):
            act(
                c,
                OWNER,
                "attach",
                {"subject_kind": "bill", "subject_id": shown, "file_ids": [f"file-{n}-{i}" for i in range(30)]},
            )
        act(c, OWNER, "attach", {"subject_kind": "unmatched", "file_ids": ["file-loose"]})
        rule = act(
            c,
            OWNER,
            "rule_create",
            {
                "kind": "posting",
                "name": "Hosting",
                "priority": 0,
                "when": {"counterparty": {"matches": "Cloud"}},
                "outcome": {"outcome": "post", "account_id": account(c, "6100")},
                "examples": [{"input": {"counterparty": "Acme Cloud"}, "expect": "post"}],
            },
        )
        assert act(c, OWNER, "rule_update", {"rule_id": rule.result["rule_id"], "name": "Cloud"}).status == "committed"
        assert c.execute("SELECT priority FROM fin_rules WHERE id=?", (rule.result["rule_id"],)).fetchone()[0] == 0
        act(c, OWNER, "payment_settings", {"cash_below": 999_999_999})
        FA.watch_documents(c, AT)
    with books.read() as c:
        owed = {x["name"]: x["owed"]["bills"] for x in FR.contacts(c, "human:dan")["contacts"]}
        assert owed["Acme Payroll"] == 2_500  # Codex 2
        assert {x["name"]: x["owed"]["bills"] for x in FR.contacts(c, OWNER)["contacts"]}["Acme Payroll"] == 12_500
        bill = FR.bill(c, OWNER, shown)  # Codex 14
        assert (len(bill["attachments"]), bill["attachment_count"], bill["attachments_more"]) == (50, 60, True)
        checklist = FR.close_checklist(c, "human:cara", "2026-09")  # Codex 12
        keys = {x["key"] for x in checklist["checks"]}
        assert "unmatched_receipts" not in keys and "draft_bills" not in keys
        assert next(x for x in checklist["checks"] if x["key"] == "reconciled")["accounts"] == []
        assert not [i for i in FR.inbox(c, "human:cara")["items"] if i.get("file_id") == "file-loose"]

        assert FR.pay_from(c, "human:cara")["accounts"] == []  # Grok 3
        assert len(FR.pay_from(c, OWNER)["accounts"]) == 2
        data = c.execute("SELECT payload FROM fin_events WHERE name='finance.cash.below'").fetchall()
        assert all("cash" not in json.loads(r[0]) for r in data)  # Codex 7
        line = next(x for x in FR.chart(c, "bot:coder", for_="bill")["accounts"] if x["number"] == "6100")
        assert not line["company_wide"] and {"team": "web"} in line["attributable"]
        mine = [x for x in line["attributable"] if x == {"teammate": "bot:coder"}]
        assert mine and line["attributable"][0] == mine[0]  # their own tag first
        assert all(x.get("attributable") is None for x in FR.chart(c, OWNER)["accounts"])
        report = FR.report(c, OWNER, "pnl", start="2026-10-01", end="2026-10-31", top_n=1)
        assert len([r for r in report["rows"] if r.get("key") != FR.OTHER]) == 1
        assert report["rows_total"] > 1 and any(str(r.get("label", "")).startswith("Other · ") for r in report["rows"])


def test_a_viewer_cannot_attach_to_a_bill_hidden_from_them_though_they_see_the_bills_side(books):  # noqa: F811
    """Attaching checks the document the viewer sees, not only that they see bills: a bill on an account hidden from
    them is not theirs to file receipts to."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        pay = str(
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
            ).result["account_id"]
        )
        act(c, OWNER, "private_lines_set", {"account_id": pay, "others_see": "hidden"})
        hidden = _approved(c, _vendor(c, "Acme Payroll"), 10_000, code="6200")
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "payables"})
        act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.ap"})
        got = act(c, "human:dan", "attach", {"subject_kind": "bill", "subject_id": hidden, "file_ids": ["file-x"]})
        assert (got.status, got.code) == ("failed", "not_found"), got


# Codex review findings (combined fix B): one regression per finding. A teammate expenses a prepaid month only on a
# bill they see and on lines they may write; a bill emailed to the bookkeeper is in an inbox only for a viewer who
# sees bills; a card retried with its idempotency key replays once the Mercury user for it was found from the holder's
# email. Synthetic fixtures (Acme), a fake Mercury.
def _entered_prepaid(c, tags: dict[str, str] | None = None) -> tuple[str, str]:
    """An approved bill of one 1,800 prepaid line over November to January, tagged as given; (bill id, line id)."""
    line: dict[str, object] = {
        "account_id": account(c, "6100"),
        "amount": 1_800,
        "prepaid": {"start": "2026-11", "months": 3},
    }
    if tags is not None:
        line["tags"] = tags
    bid = _bill(c, _vendor(c), [line])
    assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
    return bid, str(c.execute("SELECT id FROM fin_bill_lines WHERE bill_id=?", (bid,)).fetchone()[0])


def _balance_of(c, code: str) -> int:
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id "
            "JOIN fin_entries e ON e.id=l.entry_id WHERE a.code=? AND e.status='posted'",
            (code,),
        ).fetchone()[0]
    )


def test_a_teammate_who_cannot_see_the_bill_cannot_expense_its_prepaid_month(books):
    """The month is a bill action: the asker must see the bill (its payables view), not only hold finance.book. A line
    tagged to someone else is hidden from a teammate with the default own view, so the month is not found to them."""
    with books.transaction() as c:
        _bid, line = _entered_prepaid(c, {"teammate": "human:ben"})
        assert act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.book"}).status == "committed"
        got = act(c, "human:cara", "prepaid_amortize", {"bill_line_id": line, "month": "2026-11"}, at=DEC_15)
        assert (got.status, got.code) == ("failed", NOT_FOUND), got
        assert c.execute("SELECT count(*) FROM fin_prepaid_postings").fetchone()[0] == 0
        assert _balance_of(c, "1150") == 1_800


def test_a_teammate_who_sees_the_bill_but_not_its_line_tags_cannot_expense_a_month_of_it(books):
    """A payables view shows the bill, but the month posts Dr the line's expense account with its tags, so the asker must
    also be able to write that account and those tags (may_write). Refused as denied; the owner can expense the month."""
    with books.transaction() as c:
        _bid, line = _entered_prepaid(c, {"teammate": "human:ben"})
        assert act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "payables"}).status == "committed"
        assert act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.book"}).status == "committed"
        got = act(c, "human:cara", "prepaid_amortize", {"bill_line_id": line, "month": "2026-11"}, at=DEC_15)
        assert (got.status, got.code) == ("denied", DENIED), got
        assert _balance_of(c, "1150") == 1_800
        owner = act(c, OWNER, "prepaid_amortize", {"bill_line_id": line, "month": "2026-11"}, at=DEC_15)
        assert owner.status == "committed", owner
        assert _balance_of(c, "1150") == 1_200


def test_a_bill_emailed_to_the_bookkeeper_is_in_an_inbox_only_for_a_viewer_who_sees_bills(books):
    """A finance.ap right alone shows nothing of the bills side (the bill_to_enter rule); the emailed bills, which are
    not yet bills, follow it too. The owner sees the one emailed bill."""
    with books.transaction() as c:
        c.execute(
            "INSERT INTO bills_inbound(id,delivery,received_at,sender,subject,name,mime,sha256,state,file_id,"
            "updated_at) VALUES('bil_1','dlv_1','2026-10-30T10:00:00Z','ap@acme.example','Invoice 1042',"
            "'invoice.pdf','application/pdf',?,'needs_entry','fil_1',?)",
            ("a" * 64, AT),
        )
        assert act(c, OWNER, "right_grant", {"teammate": "human:fay", "right": "finance.ap"}).status == "committed"
    with books.read() as c:
        assert [x["id"] for x in FR.inbox(c, OWNER, kind="bill_email", at=AT)["items"]] == ["bil_1"]
        assert FR.inbox(c, "human:fay", kind="bill_email", at=AT)["items"] == []
        assert "bill_email" not in FR.inbox(c, "human:fay", at=AT)["counts"]


def _budget(c, amount: int = 50_000) -> str:
    made = act(
        c,
        OWNER,
        "budget_create",
        {"name": "Tools", "account_id": account(c, "6100"), "amount": amount, "at_limit": "decline"},
    )
    assert made.status == "committed", (made.code, made.reason)
    return str(made.result["budget_id"])


def test_a_card_retried_with_its_key_replays_though_its_mercury_user_was_found_not_named(books):
    """A card for a teammate is issued to the Mercury user with the holder's email. That user is resolved by the planner
    and stored with the request, so a retry with the same key that names no user is the same request: it replays the
    committed card. A retry naming a different user is a different request and is refused as a conflict."""
    fake = FakeMercury()
    connect(books, fake)
    fake.queue["create_card"] = [{**MERCURY["card_created"], "id": "card-ben", "lastFour": "3333"}]
    with books.transaction() as c:
        request = {"holder": "human:ben", "budget_id": _budget(c), "amount": 20_000}
        first = act(c, OWNER, "card_create", dict(request), key="card-ben-1")
        assert first.status == "committed", (first.code, first.reason)
        again = act(c, OWNER, "card_create", dict(request), key="card-ben-1")
        assert (again.status, again.replayed, again.action_id) == ("committed", True, first.action_id), again
        other = act(c, OWNER, "card_create", {**request, "provider_user_id": "user-dan"}, key="card-ben-1")
        assert (other.status, other.code) == ("failed", CONFLICT), other
        assert c.execute("SELECT count(*) FROM fin_cards").fetchone()[0] == 1
    sync_once(books, fake)
    assert fake.sent("create_card") == [("user-ben", 20_000)]


# Finance phase 2 fix-check: one regression per finding. A combined row past the search cap waits for a person (and
# feed_match links the whole set); a bill's payment and its bank row hide a private bill from a balance-sheet viewer;
# a queued bill payment meets its budgets again before it goes; a combined row arriving after a close moves the bank
# once in every period. Synthetic fixtures (Acme).
DEC = "2026-12-03T12:00:00.000000Z"


def _mark_on(c, bid, day, at=AT):
    done = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "money_account_id": _checking(c), "date": day}, at=at)
    assert done.status == "committed", done


def _bank_on(c, day) -> int:
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id "
            "JOIN fin_accounts a ON a.id=l.account_id WHERE a.code='1000' AND e.entry_date<=?",
            (day,),
        ).fetchone()[0]
    )


def test_a_combined_row_past_the_search_cap_waits_and_feed_match_links_the_whole_set(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        vendor = _vendor(c)
        bank = _balance(c, "1000")
        for i in range(13):
            _mark_on(c, _approved(c, vendor, 1_000, number=f"D-{i}"), "2026-10-13")
        row = _ingest(c, _txn("txn-13", -130.0, who="MERCURY ACH"))
        # Fix-check 1: 13 candidates are more than the search checks, so nothing posts a second 130.00.
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[:] == ("new", None)
        assert row in {s for s, _ in _events(c, "finance.feed.needs_category")}
        assert _balance(c, "1000") - bank == -13_000 and _balance(c, "6900") == 0
        listed = FR.feed_expected(c, OWNER, row, at=AT)["expected"]
        assert len(listed) == 13
        done = act(c, OWNER, "feed_match", {"feed_id": row, "settlement_ids": [x["settlement_id"] for x in listed]})
        assert done.status == "committed", done
        assert _balance(c, "1000") - bank == -13_000 and (_balance(c, "2000"), _balance(c, "6100")) == (0, 13_000)


def test_a_private_bills_payment_and_bank_row_stay_hidden_from_a_balance_sheet_viewer(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        payroll = str(
            act(
                c,
                OWNER,
                "account_create",
                {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
            ).result["account_id"]
        )
        act(c, OWNER, "private_lines_set", {"account_id": payroll, "others_see": "totals"})
        vendor = _vendor(c, recipient_id=rid)
        hidden, shown = _approved(c, vendor, 10_000, code="6200"), _approved(c, vendor, 2_500)
        for bid in (hidden, shown):
            made = act(
                c,
                OWNER,
                "payment_create",
                {
                    "recipient_id": rid,
                    "money_account_id": _checking(c),
                    "obligation": f"bill:{bid}",
                    "account_id": account(c, "2000"),
                    "amount": 10_000 if bid == hidden else 2_500,
                },
            )
            assert made.status == "committed", made
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "balance_sheet"})
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "payables"})
        act(c, OWNER, "view_grant", {"subject": "human:gus", "what": "balance_sheet"})
        # The bank side of a private bill marked paid (no Finance payment) is cut too.
        late = _approved(c, _vendor(c, "Acme Payroll"), 4_000, code="6200")
        _mark_on(c, late, "2026-10-13")
        row = _ingest(c, _txn("txn-pay", -40.0, who="Acme Payroll"))
        assert c.execute("SELECT status FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[0] == "posted"
    with books.read() as c:
        amounts = {p["obligation"]: p["amount"] for p in FR.payments(c, OWNER)["payments"]}
        assert amounts == {f"bill:{hidden}": 10_000, f"bill:{shown}": 2_500}
        dan = [p["amount"] for p in FR.payments(c, "human:dan")["payments"]]
        assert dan == [2_500]  # fix-check 2
        assert [p["amount"] for p in FR.payments(c, "human:gus")["payments"]] == []  # no payables view
        due = [s["due_out"]["amount"] for a in FR.balance_sheet(c, "human:dan")["assets"] for s in a["sources"]]
        assert sum(due) == 2_500  # due-out totals too
        assert row in {x["id"] for x in FR.transactions(c, OWNER)["rows"]}
        assert row not in {x["id"] for x in FR.transactions(c, "human:dan")["rows"]}


def test_a_queued_bill_payment_asks_when_its_budget_is_lowered_past_actuals(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        budget = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 50_000, "at_limit": "hold_payment"},
        )
        bid = _approved(c, _vendor(c, recipient_id=rid), 10_000)
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        made = act(
            c,
            "bot:seller",
            "payment_create",
            {
                "recipient_id": rid,
                "money_account_id": _checking(c),
                "obligation": f"bill:{bid}",
                "account_id": account(c, "2000"),
                "amount": 10_000,
            },
        )
        assert made.status == "committed", made
        pid = str(made.result["payment_id"])
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == ""
        assert (
            act(c, OWNER, "budget_update", {"budget_id": budget.result["budget_id"], "amount": 5_000}).status
            == "committed"
        )
        # Fix-check 3: the bill's budget is past its amount now, so the queued payment waits for a person.
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == "wait"
        pay = SK.get(c, "fin_payments", pid)
        assert (pay["status"], pay["last_error"]) == ("queued", "the Software budget is over")


def test_a_combined_row_after_a_close_moves_the_bank_once_in_every_period(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        vendor = _vendor(c)
        start = _bank_on(c, "2026-12-31")
        _mark_on(c, _approved(c, vendor, 1_000, number="E-1"), "2026-10-30")
        _mark_on(c, _approved(c, vendor, 2_000, number="E-2"), "2026-10-30")
        assert act(c, OWNER, "close_period", {"month": "2026-10"}, at=NOV).status == "committed"
        raw = _txn("txn-e", -30.0, who="MERCURY ACH", day="2026-11-01")
        row = _ingest(c, raw, at=DEC)
        entry = c.execute("SELECT entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[0]
        assert (
            entry and c.execute("SELECT entry_date FROM fin_entries WHERE id=?", (entry,)).fetchone()[0] == "2026-12-03"
        )
        # Fix-check 4: November never shows the bank moving twice; the reversals and the row share December.
        for day in ("2026-10-31", "2026-11-30", "2026-12-31"):
            assert _bank_on(c, day) - start == -3_000, day
        _ingest(c, raw, at=DEC)  # the same row again changes nothing
        assert c.execute("SELECT entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[0] == entry
        assert _bank_on(c, "2026-11-30") - start == -3_000


def test_a_row_owing_the_same_as_more_bills_than_are_looked_at_waits_for_a_person(books, monkeypatch):  # noqa: F811
    monkeypatch.setattr(FD, "OWING_MOST", 3)
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        acme = _vendor(c)
        for i in range(3):
            _approved(c, acme, 50_000, number=f"F-{i}")
        north = _approved(c, _vendor(c, "Northwind"), 50_000, number="N-1")
        before = (_balance(c, "1000"), _balance(c, "2000"))
        row = _ingest(c, _txn("txn-n", -500.0, who="Northwind"))
        # Grok 1: four bills owe 500.00, more than the search reads: no new expense, the row waits and asks.
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[:] == ("new", None)
        assert row in {s for s, _ in _events(c, "finance.feed.needs_category")}
        assert (_balance(c, "1000"), _balance(c, "2000"), _balance(c, "6900")) == (*before, 0)
        done = act(c, OWNER, "bill_mark_paid", {"bill_id": north, "feed_id": row})  # a person links it
        assert done.status == "committed", done
        assert FR.bill(c, OWNER, north)["status"] == "paid"
        assert (_balance(c, "1000") - before[0], _balance(c, "2000") - before[1]) == (-50_000, 50_000)


def test_a_combined_search_that_stops_early_is_unclear(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        acme, freight, north = _vendor(c), _vendor(c, "Northwind Freight"), _vendor(c, "Northwind")
        bank = _balance(c, "1000")
        n = 0
        for vendor, amounts in (
            (acme, (3_000, 7_000, 3_000, 2_000, 8_000)),
            (freight, (5_000, 5_000)),
            (north, (6_000, 4_000)),
        ):
            for amount in amounts:
                n += 1
                _mark_on(c, _approved(c, vendor, amount, number=f"G-{n}"), "2026-10-13")
        row = _ingest(c, _txn("txn-g", -100.0, who="Northwind"))
        # Grok 2: the search found four sets (one Northwind Freight's) and stopped before Northwind's own: unclear.
        assert c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[:] == ("new", None)
        assert row in {s for s, _ in _events(c, "finance.feed.needs_category")}
        assert _balance(c, "1000") - bank == -43_000 and _balance(c, "6900") == 0


def test_the_inbox_pages_each_kind_past_its_cap(books, monkeypatch):  # noqa: F811
    import backend.modules.finance.finance.reads as reads

    monkeypatch.setattr(reads, "INBOX_EACH", 3)
    with books.transaction() as c:
        acme = _vendor(c)
        made = [
            _bill(c, acme, [{"account_id": account(c, "6100"), "amount": 1_000 + i}], number=f"H-{i}") for i in range(8)
        ]
    with books.read() as c:
        whole = FR.inbox(c, OWNER, at=AT)
        assert whole["counts"]["bill_to_enter"] == 3 and "bill_to_enter" in whole["more"]
        # Grok 3: the kind pages from its own query, so following next_cursor reaches every draft.
        seen, cursor = [], None
        while True:
            page = FR.inbox(c, OWNER, kind="bill_to_enter", limit=3, cursor=cursor, at=AT)
            seen += [x["bill_id"] for x in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert len(seen) == 8 and sorted(seen) == sorted(made) and page["more"] == []


def test_a_card_charge_past_the_bill_search_waits_then_settles_its_hold_when_linked(books, monkeypatch):  # noqa: F811
    from backend.tests.helpers.finance_banking import _arrives, _card_for_eve, _card_holds, _card_use
    from backend.tests.helpers.finance_fixtures import MERCURY, sync_once
    from backend.tests.helpers.finance_payments import HOURS

    monkeypatch.setattr(FD, "OWING_MOST", 0)
    fake = FakeMercury()
    fake.balances["credit-io"] = 0
    connect(books, fake)
    _, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        bid = _approved(c, _vendor(c, "Acme Cloud"), 4_500)
    _arrives(fake, MERCURY["txn_card_pending"], 1, "evt-0001")
    sync_once(books, fake, HOURS[1])
    _arrives(fake, MERCURY["txn_card_posted"], 2, "evt-0002")
    fake.balances["credit-io"] = -45.0  # the owed balance moves with the spend (owed negative)
    sync_once(books, fake, HOURS[2])
    with books.transaction() as c:
        row = c.execute("SELECT id, status, entry_id FROM fin_feed_txns WHERE card_id IS NOT NULL").fetchone()
        assert (row["status"], row["entry_id"]) == ("new", None)  # Grok 1, card side
        assert (_balance(c, "2101"), _balance(c, "6100")) == (0, 4_500)
        done = act(c, OWNER, "bill_mark_paid", {"bill_id": bid, "feed_id": str(row["id"])})
        assert done.status == "committed", done
        assert (_balance(c, "6100"), _balance(c, "2000"), _balance(c, "2101")) == (4_500, 0, -4_500)
        assert _card_use(c, card_id, "2026-10") == 4_500 and _card_holds(c) == [(4_250, "settled")]


def _payroll(c) -> str:
    made = act(
        c,
        OWNER,
        "account_create",
        {"code": "6200", "name": "Payroll", "type": "expense", "parent_id": account(c, "6000")},
    )
    act(c, OWNER, "private_lines_set", {"account_id": made.result["account_id"], "others_see": "totals"})
    return str(made.result["account_id"])


def test_a_private_bills_lost_send_debit_matched_by_its_note_stays_hidden(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        _payroll(c)
        bid = _approved(c, _vendor(c, recipient_id=rid), 10_000, code="6200")
        made = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "money_account_id": _checking(c),
                "obligation": f"bill:{bid}",
                "account_id": account(c, "2000"),
                "amount": 10_000,
            },
        )
        pid = str(made.result["payment_id"])
        c.execute("UPDATE fin_payments SET status='unknown', provider_request_id=NULL WHERE id=?", (pid,))
        key = c.execute("SELECT idempotency_key FROM fin_payments WHERE id=?", (pid,)).fetchone()[0]
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "balance_sheet"})
        row = _ingest(c, {**_txn("txn-lost", -100.0, who="Acme Supplies"), "requestId": None, "note": f"tico:{key}"})
        assert c.execute("SELECT request_id FROM fin_feed_txns WHERE id=?", (row,)).fetchone()[0] in (None, "")
        assert FR.bill(c, OWNER, bid)["status"] == "paid"
    with books.read() as c:
        assert row in {x["id"] for x in FR.transactions(c, OWNER)["rows"]}
        assert row not in {x["id"] for x in FR.transactions(c, "human:dan")["rows"]}  # Codex r3 1


def test_per_kind_inbox_pages_never_skip_an_item_after_a_hidden_one(books):  # noqa: F811
    days = [
        "2026-10-01T09:00:00.000000Z",
        "2026-10-02T09:00:00.000000Z",
        "2026-10-03T09:00:00.000000Z",
        "2026-10-04T09:00:00.000000Z",
    ]
    with books.transaction() as c:
        payroll = _payroll(c)
        acme = _vendor(c)
        made = []
        for n, at in enumerate(days):
            code = payroll if n == 0 else account(c, "6100")
            done = act(
                c,
                OWNER,
                "bill_create",
                {
                    "vendor_id": acme,
                    "bill_date": "2026-10-01",
                    "number": f"K-{n}",
                    "lines": [{"account_id": code, "amount": 1_000 + n}],
                },
                at=at,
            )
            made.append(str(done.result["bill_id"]))
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "payables"})
    with books.read() as c:
        seen, cursor = [], None
        for _ in range(10):
            page = FR.inbox(c, "human:dan", kind="bill_to_enter", limit=2, cursor=cursor, at=AT)
            seen += [x["bill_id"] for x in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert seen == made[1:]  # Codex r3 2


def test_an_approved_over_budget_bill_payment_sends_and_a_later_drop_does_not_hold_it(books):  # noqa: F811
    from backend import hubdb as H

    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        budget = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": "hold_payment"},
        )
        bid = _approved(c, _vendor(c, recipient_id=rid), 15_000)
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        asked = act(
            c,
            "bot:seller",
            "payment_create",
            {
                "recipient_id": rid,
                "money_account_id": _checking(c),
                "obligation": f"bill:{bid}",
                "amount": 15_000,
                "account_id": account(c, "2000"),
            },
        )
        assert (asked.status, asked.rule) == ("needs_approval", f"budget:{budget.result['budget_id']}"), asked
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        pid = str(done.result["payment_id"])
        # Grok r3: approved for that budget, so every recheck lets it send (it is not held again and again).
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == ""
        assert (
            act(c, OWNER, "budget_update", {"budget_id": budget.result["budget_id"], "amount": 1_000}).status
            == "committed"
        )
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == ""  # the approval covers it
        assert SK.get(c, "fin_payments", pid)["status"] == "queued"


def test_an_approval_for_one_budget_never_covers_another_now_over(books):  # noqa: F811
    from backend import hubdb as H

    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        a = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": "hold_payment"},
        ).result["budget_id"]
        made = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Freight", "account_id": account(c, "6900"), "amount": 50_000, "at_limit": "hold_payment"},
        )
        assert made.status == "committed", made
        b = made.result["budget_id"]
        bid = _bill(
            c,
            _vendor(c, recipient_id=rid),
            [{"account_id": account(c, "6100"), "amount": 10_000}, {"account_id": account(c, "6900"), "amount": 5_000}],
        )
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        asked = act(
            c,
            "bot:seller",
            "payment_create",
            {
                "recipient_id": rid,
                "money_account_id": _checking(c),
                "obligation": f"bill:{bid}",
                "amount": 15_000,
                "account_id": account(c, "2000"),
            },
        )
        assert (asked.status, asked.rule) == ("needs_approval", f"budget:{a}"), asked
        give(c, OWNER, asked.approval_id)
        pid = str(FA.approval_decided(c, asked.approval_id, AT).result["payment_id"])
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == ""
        act(c, OWNER, "budget_update", {"budget_id": a, "amount": 100_000})  # A recovers
        act(c, OWNER, "budget_update", {"budget_id": b, "amount": 1_000})  # B is over now
        # Codex r4: the approval was for budget A; B asks a person again (the bot may not approve it itself).
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == "wait"
        assert SK.get(c, "fin_payments", pid)["last_error"] == "the Freight budget is over"


def test_a_bot_marking_a_bill_paid_past_a_budget_waits_for_a_person_as_its_payment_does(books):  # noqa: F811
    from backend import hubdb as H

    connect(books, FakeMercury())
    with books.transaction() as c:
        budget = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": "ask"},
        )
        assert budget.status == "committed", budget
        bid = _approved(c, _vendor(c), 15_000)
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        want = ("needs_approval", f"budget:{budget.result['budget_id']}")
        dry = act(c, "bot:seller", "bill_mark_paid", {"bill_id": bid}, dry_run=True)
        assert (dry.status, dry.rule) == want, dry
        asked = act(c, "bot:seller", "bill_mark_paid", {"bill_id": bid})
        assert (asked.status, asked.rule) == want, asked
        assert FR.bill(c, OWNER, bid)["status"] == "open"
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        assert FR.bill(c, OWNER, bid)["status"] == "paid"


def test_a_bill_waiting_for_a_payment_is_not_asked_again_by_a_mark_paid_or_a_payment(books):  # noqa: F811
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        budget = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": "ask"},
        )
        assert budget.status == "committed", budget
        vendor = _vendor(c, recipient_id=rid)
        paid_first = _approved(c, vendor, 15_000, number="B-1")
        marked_first = _approved(c, vendor, 15_000, number="B-2")
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        pay = {
            "recipient_id": rid,
            "money_account_id": _checking(c),
            "amount": 15_000,
            "account_id": account(c, "2000"),
        }
        asked = act(c, "bot:seller", "payment_create", {**pay, "obligation": f"bill:{paid_first}"})
        assert asked.status == "needs_approval", asked
        before = c.execute("SELECT COUNT(*) FROM fin_actions WHERE status='needs_approval'").fetchone()[0]
        # One ask per bill: a mark-paid waits behind the payment asked for its bill, and the reverse too.
        mark = act(c, "bot:seller", "bill_mark_paid", {"bill_id": paid_first})
        assert (mark.status, mark.code) == ("failed", CONFLICT), mark
        assert "waiting for approval" in mark.reason
        mark_asked = act(c, "bot:seller", "bill_mark_paid", {"bill_id": marked_first})
        assert mark_asked.status == "needs_approval", mark_asked
        again = act(c, "bot:seller", "payment_create", {**pay, "obligation": f"bill:{marked_first}"})
        assert (again.status, again.code) == ("failed", CONFLICT), again
        assert c.execute("SELECT COUNT(*) FROM fin_actions WHERE status='needs_approval'").fetchone()[0] == before + 1
        assert FR.bill(c, OWNER, paid_first)["status"] == "open"


def _pay_bill(c, rid, bid, who="bot:seller"):
    return act(
        c,
        who,
        "payment_create",
        {
            "recipient_id": rid,
            "money_account_id": _checking(c),
            "amount": 15_000,
            "account_id": account(c, "2000"),
            "obligation": f"bill:{bid}",
        },
    )


def test_a_bill_pays_once_across_a_declined_ask_a_second_ask_and_its_approval(books):  # noqa: F811
    """Item 3: a declined ask ends its wait, so the bill may be asked again; while that second one waits no third ask is
    taken, and approving it pays the bill once. Nothing pays it a second time (the live payment refuses another)."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        assert (
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": "ask"},
            ).status
            == "committed"
        )
        bid = _approved(c, _vendor(c, recipient_id=rid), 15_000)
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        first = _pay_bill(c, rid, bid)
        assert first.status == "needs_approval", first
        send_back(c, OWNER, first.approval_id)
        assert FA.approval_decided(c, first.approval_id, AT).status != "committed"
        assert FR.bill(c, OWNER, bid)["status"] == "open"
        second = _pay_bill(c, rid, bid)
        assert second.status == "needs_approval", second
        third = _pay_bill(c, rid, bid)
        assert (third.status, third.code) == ("failed", CONFLICT), third
        assert "waiting for approval" in third.reason
        give(c, OWNER, second.approval_id)
        done = FA.approval_decided(c, second.approval_id, AT)
        assert done.status == "committed", done
        again = _pay_bill(c, rid, bid)
        assert (again.status, again.code) == ("failed", CONFLICT), again
        assert "live" in again.reason
        assert c.execute("SELECT COUNT(*) FROM fin_payments WHERE obligation=?", (f"bill:{bid}",)).fetchone()[0] == 1
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]


@pytest.mark.parametrize("first", ["payment", "scheduled"])
def test_a_bill_with_a_scheduled_pay_and_a_payment_both_waiting_is_paid_once_whichever_is_approved(books, first):
    """Item 3: two asks for one bill can both wait when one is a scheduled pay (bill_schedule) and the other a payment
    (the one-ask guard covers payments and mark-paid asks). Approving both, in either order, pays the bill once: the
    payment is live, or it is withdrawn by the schedule, and the scheduled day never pays it a second time."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bid = _approved(c, _vendor(c, recipient_id=rid), 15_000)
        obligation = f"bill:{bid}"
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        # A bot's scheduling is allowed by default: a finance rule makes it wait for a finance admin (a waiting ask).
        assert (
            act(
                c,
                OWNER,
                "rule_create",
                {
                    "kind": "gate",
                    "name": "Bill schedules",
                    "when": {"kind": "bill_schedule"},
                    "outcome": {"outcome": "needs_approval", "who": "finance_admin"},
                    "examples": [{"input": {"kind": "bill_schedule"}, "expect": "needs_approval"}],
                },
                at=AT,
            ).status
            == "committed"
        )
        sched = act(
            c, "bot:seller", "bill_schedule", {"bill_id": bid, "pay_on": "2026-11-05", "money_account_id": _checking(c)}
        )
        assert sched.status == "needs_approval", sched
        pay = _pay_bill(c, rid, bid)
        assert pay.status == "needs_approval", pay
        for ask in (pay, sched) if first == "payment" else (sched, pay):
            status = c.execute("SELECT status FROM fin_actions WHERE id=?", (ask.action_id,)).fetchone()[0]
            if status != "needs_approval":
                continue  # the schedule withdrew the payment's ask: its approval is gone
            give(c, OWNER, ask.approval_id)
            FA.approval_decided(c, ask.approval_id, AT)
        assert c.execute("SELECT status FROM fin_actions WHERE id=?", (pay.action_id,)).fetchone()[0] == (
            "committed" if first == "payment" else "withdrawn"
        )
        assert c.execute("SELECT COUNT(*) FROM fin_payments WHERE obligation=?", (obligation,)).fetchone()[0] == (
            1 if first == "payment" else 0
        )
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == ([150] if first == "payment" else [])
    # The scheduled day: a live payment stops it; without one it asks again, once (a waiting ask, never a second pay).
    with books.transaction() as c:
        FA.watch_documents(c, "2026-11-05T13:00:00.000000Z")  # the hourly look: pay_due on the scheduled day
    with books.transaction() as c:
        asks = c.execute(
            "SELECT id, approval_id FROM fin_actions WHERE status='needs_approval' "
            "AND kind='payment_create' AND payload LIKE ?",
            (f"%{obligation}%",),
        ).fetchall()
        paid = c.execute("SELECT COUNT(*) FROM fin_payments WHERE obligation=?", (obligation,)).fetchone()[0]
        assert paid + len(asks) == 1, (paid, asks)
        for _, approval in asks:
            give(c, OWNER, approval)
            assert FA.approval_decided(c, approval, AT).status == "committed"
    sync_once(books, fake, "2026-11-05T14:00:00.000000Z")
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]
