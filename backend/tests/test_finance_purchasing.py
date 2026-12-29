"""Purchase orders and estimates: an approved order holds its unbilled lines, a bill takes over the part it bills,
billing the rest closes the order, closing or voiding releases what is held, a large order asks the owner, and an
accepted estimate becomes one invoice draft once (a declined one never does)."""

import pytest

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import payments as FP
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core.errors import NOT_FOUND, FinanceError
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.finance_fixtures import (
    ACME_ADDRESS,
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
from backend.tests.helpers.finance_oks import give
from backend.modules.finance.finance.core.errors import DENIED
from backend.modules.finance.finance.store import catalog as SC

EVE = "human:eve"
FAY = "human:fay"


def _vendor(c, name="Acme Supplies", **more) -> str:
    made = act(c, OWNER, "contact_create", {"name": name, "kind": "vendor", **more})
    assert made.status == "committed", made
    return str(made.result["contact_id"])


def _software(c, amount=100_000) -> None:
    made = act(
        c,
        OWNER,
        "budget_create",
        {
            "name": "Software",
            "account_id": account(c, "6100"),
            "amount": amount,
            "at_limit": "decline",
            "parent_id": None,
        },
    )
    assert made.status == "committed", made


def _line(c, amount, **more) -> dict[str, object]:
    return {"account_id": account(c, "6100"), "amount": amount, **more}


def _order(c, vendor, lines, who=OWNER, approve=True) -> str:
    made = act(c, who, "po_create", {"vendor_id": vendor, "po_date": "2026-10-10", "lines": lines})
    assert made.status == "committed", made
    po = str(made.result["po_id"])
    if approve:
        assert act(c, who, "po_send", {"po_id": po}).status == "committed"
        assert act(c, OWNER, "po_approve", {"po_id": po}).status == "committed"
    return po


def _po_lines(c, po) -> list[str]:
    return [str(r[0]) for r in c.execute("SELECT id FROM fin_po_lines WHERE po_id=? ORDER BY line_no", (po,))]


def _status(c, po) -> tuple[str, str]:
    row = c.execute("SELECT status, closed_by FROM fin_purchase_orders WHERE id=?", (po,)).fetchone()
    return str(row[0]), str(row[1])


def _holds(c, po) -> list[tuple[str, int]]:
    """The live holds an order's lines hold, by line, as (hold id, amount)."""
    return [
        (str(r[0]), int(r[1]))
        for r in c.execute(
            "SELECT id, amount FROM fin_holds WHERE source='purchase_order' AND status='held' AND source_id LIKE ? "
            "ORDER BY source_id",
            (f"{po}:%",),
        )
    ]


def _expense(c, code: str) -> str:
    made = act(
        c,
        OWNER,
        "account_create",
        {"code": code, "name": f"Expense {code}", "type": "expense", "parent_id": account(c, "6000")},
    )
    assert made.status == "committed", made
    return str(made.result["account_id"])


def _state(c) -> tuple[int, int, int]:
    s = FA.budget_state(c, budget(c, "Software"), AT)
    return s.actual, s.held, s.remaining


def _bill(c, vendor, lines, who=OWNER):
    return act(c, who, "bill_create", {"vendor_id": vendor, "bill_date": "2026-10-10", "lines": lines})


def _bill_id(c) -> str:
    return str(c.execute("SELECT id FROM fin_bills ORDER BY created_at DESC LIMIT 1").fetchone()[0])


def test_an_approved_order_holds_its_lines_and_a_partial_bill_takes_over_its_part(books):
    with books.transaction() as c:
        _software(c)
        vendor = _vendor(c)
        draft = _order(c, vendor, [_line(c, 40_000, tags={"team": "eng"}), _line(c, 30_000)], approve=False)
        assert _state(c) == (0, 0, 100_000)  # a draft holds nothing
        po = _order(c, vendor, [_line(c, 40_000, tags={"team": "eng"}), _line(c, 30_000)])
        assert _state(c) == (0, 70_000, 30_000)
        first, _ = _po_lines(c, po)
        assert _bill(c, vendor, [{"po_line_id": first, "amount": 30_000}]).status == "committed"
        assert _status(c, po) == ("approved", "")  # stored: the bill makes it partial
        assert FR.order(c, OWNER, po)["status"] == "partial"
        assert _state(c) == (0, 70_000, 30_000)  # the bill's 30,000 + the order's 40,000
        assert act(c, OWNER, "bill_approve", {"bill_id": _bill_id(c)}).status == "committed"
        assert _state(c) == (30_000, 40_000, 30_000)
        again = act(c, OWNER, "po_approve", {"po_id": po})  # approving again changes nothing
        assert again.status == "committed" and again.result["status"] == "partial"
        assert _state(c) == (30_000, 40_000, 30_000)
        assert (
            c.execute("SELECT COUNT(*) FROM fin_holds WHERE source='purchase_order' AND status='held'").fetchone()[0]
            == 2
        )
        assert _status(c, draft) == ("draft", "")


def test_billing_the_rest_closes_the_order_and_voiding_the_bill_reopens_it(books):
    with books.transaction() as c:
        _software(c)
        vendor = _vendor(c)
        po = _order(c, vendor, [_line(c, 40_000, tags={"team": "eng"}), _line(c, 30_000)])
        first, second = _po_lines(c, po)
        bill = _bill(c, vendor, [{"po_line_id": first, "amount": 40_000}, {"po_line_id": second, "amount": 30_000}])
        assert bill.status == "committed", bill
        assert _status(c, po) == ("closed", "bills")
        assert _state(c) == (0, 70_000, 30_000)  # only the bill holds now
        assert act(c, OWNER, "bill_void", {"bill_id": str(bill.result["bill_id"])}).status == "committed"
        assert _status(c, po) == ("approved", "")
        assert _state(c) == (0, 70_000, 30_000)  # the order holds again


def test_a_bill_cannot_bill_more_than_is_left_or_another_vendors_or_a_draft_order(books):
    with books.transaction() as c:
        _software(c)
        vendor, other = _vendor(c), _vendor(c, "Other Supplies")
        po = _order(c, vendor, [_line(c, 40_000)])
        line = _po_lines(c, po)[0]
        draft = _order(c, vendor, [_line(c, 5_000)], approve=False)
        draft_line = _po_lines(c, draft)[0]
        over = _bill(c, vendor, [{"po_line_id": line, "amount": 40_001}])
        assert over.code == "invalid", over
        wrong = _bill(c, other, [{"po_line_id": line, "amount": 1_000}])
        assert wrong.code == "invalid", wrong
        assert _bill(c, vendor, [{"po_line_id": draft_line, "amount": 1_000}]).code == "conflict"
        assert _bill(c, vendor, [{"po_line_id": "no-such-line", "amount": 1_000}]).code == "not_found"
        assert c.execute("SELECT COUNT(*) FROM fin_bills").fetchone()[0] == 0
        assert _state(c) == (0, 40_000, 60_000)
        assert _bill(c, vendor, [{"po_line_id": line, "amount": 40_000}]).status == "committed"
        assert _status(c, po) == ("closed", "bills")


def test_closing_or_voiding_an_order_releases_what_it_holds(books):
    with books.transaction() as c:
        _software(c)
        vendor = _vendor(c)
        closed = _order(c, vendor, [_line(c, 40_000)])
        assert act(c, OWNER, "po_close", {"po_id": closed}).status == "committed"
        assert _status(c, closed) == ("closed", "hand")
        assert _state(c) == (0, 0, 100_000)
        assert act(c, OWNER, "po_approve", {"po_id": closed}).status == "committed"  # a closed order stays closed
        assert _status(c, closed) == ("closed", "hand") and _state(c) == (0, 0, 100_000)
        voided = _order(c, vendor, [_line(c, 20_000)])
        assert act(c, OWNER, "po_void", {"po_id": voided}).status == "committed"
        assert _status(c, voided) == ("void", "") and _state(c) == (0, 0, 100_000)
        partly = _order(c, vendor, [_line(c, 20_000), _line(c, 10_000)])
        first, _ = _po_lines(c, partly)
        assert _bill(c, vendor, [{"po_line_id": first, "amount": 10_000}]).status == "committed"
        assert act(c, OWNER, "po_void", {"po_id": partly}).code == "conflict"
        assert act(c, OWNER, "po_close", {"po_id": partly}).status == "committed"
        assert _status(c, partly) == ("closed", "hand")
        assert _state(c) == (0, 10_000, 90_000)  # the bill's part only


def test_a_large_order_asks_the_owner_and_the_owner_approval_runs_it(books):
    with books.transaction() as c:
        _software(c, 500_000)
        vendor = _vendor(c)
        assert act(c, OWNER, "right_grant", {"teammate": EVE, "right": "finance.ap"}).status == "committed"
        assert (
            act(c, OWNER, "view_grant", {"subject": EVE, "what": "everything", "whose": "company"}).status
            == "committed"
        )
        big = _order(c, vendor, [_line(c, 150_000)], who=EVE, approve=False)
        assert act(c, EVE, "po_send", {"po_id": big}).status == "committed"
        asked = act(c, EVE, "po_approve", {"po_id": big})
        assert (asked.status, asked.approver) == ("needs_approval", OWNER), asked
        assert _status(c, big) == ("sent", "") and _state(c) == (0, 0, 500_000)
        give(c, str(asked.approver), str(asked.approval_id))
        done = FA.approval_decided(c, str(asked.approval_id), AT)
        assert done is not None and done.status == "committed", done
        assert _status(c, big) == ("approved", "") and _state(c) == (0, 150_000, 350_000)
        small = _order(c, vendor, [_line(c, 50_000)], who=EVE)
        assert _status(c, small) == ("approved", "") and _state(c) == (0, 200_000, 300_000)


def _budget_at(c, amount, at_limit) -> None:
    made = act(
        c,
        OWNER,
        "budget_create",
        {
            "name": "Software",
            "account_id": account(c, "6100"),
            "amount": amount,
            "at_limit": at_limit,
            "parent_id": None,
        },
    )
    assert made.status == "committed", made


def test_an_order_past_an_ask_budget_asks_a_finance_admin_and_holds_once_approved(books):
    with books.transaction() as c:
        _budget_at(c, 50_000, "ask")
        assert act(c, OWNER, "right_grant", {"teammate": EVE, "right": "finance.ap"}).status == "committed"
        assert (
            act(c, OWNER, "view_grant", {"subject": EVE, "what": "everything", "whose": "company"}).status
            == "committed"
        )
        vendor = _vendor(c)
        po = _order(c, vendor, [_line(c, 80_000)], who=EVE, approve=False)
        assert act(c, EVE, "po_send", {"po_id": po}).status == "committed"
        asked = act(c, EVE, "po_approve", {"po_id": po})
        assert asked.status == "needs_approval", asked
        assert _status(c, po) == ("sent", "") and _state(c) == (0, 0, 50_000)
        give(c, str(asked.approver), str(asked.approval_id))
        done = FA.approval_decided(c, str(asked.approval_id), AT)
        assert done is not None and done.status == "committed", done
        assert _status(c, po) == ("approved", "") and _state(c) == (0, 80_000, -30_000)


def test_an_order_past_a_decline_budget_is_refused_with_the_reason(books):
    with books.transaction() as c:
        _budget_at(c, 50_000, "decline")
        vendor = _vendor(c)
        po = _order(c, vendor, [_line(c, 80_000)], approve=False)
        assert act(c, OWNER, "po_send", {"po_id": po}).status == "committed"
        refused = act(c, OWNER, "po_approve", {"po_id": po})
        assert refused.status == "denied" and "Software" in str(refused.reason), refused
        assert _status(c, po) == ("sent", "") and _state(c) == (0, 0, 50_000)


def test_an_order_past_a_hold_payment_budget_is_held_and_its_bill_waits_to_be_paid(books):
    connect(books, FakeMercury())
    with books.transaction() as c:
        _budget_at(c, 50_000, "hold_payment")
        money = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        rid = str(
            act(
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
            ).result["recipient_id"]
        )
        vendor = _vendor(c, recipient_id=rid)
        po = _order(c, vendor, [_line(c, 80_000)])
        assert _status(c, po) == ("approved", "") and _state(c) == (0, 80_000, -30_000)
        billed = _bill(c, vendor, [{"po_line_id": _po_lines(c, po)[0], "amount": 80_000}])
        assert billed.status == "committed", billed
        assert act(c, OWNER, "bill_approve", {"bill_id": billed.result["bill_id"]}).status == "committed"
        paid = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 80_000,
                "money_account_id": money,
                "obligation": f"bill:{billed.result['bill_id']}",
                "account_id": account(c, "2000"),
            },
        )
        assert paid.status == "denied" and "waits until it fits" in str(paid.reason), paid


def test_a_queued_bill_payment_past_a_hold_payment_budget_waits_and_marking_the_bill_paid_is_refused(books):
    connect(books, FakeMercury())
    with books.transaction() as c:
        budget = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Software",
                "account_id": account(c, "6100"),
                "amount": 100_000,
                "at_limit": "hold_payment",
                "parent_id": None,
            },
        )
        assert budget.status == "committed", budget
        money = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        rid = str(
            act(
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
            ).result["recipient_id"]
        )
        vendor = _vendor(c, recipient_id=rid)
        po = _order(c, vendor, [_line(c, 80_000)])
        bill = str(_bill(c, vendor, [{"po_line_id": _po_lines(c, po)[0], "amount": 80_000}]).result["bill_id"])
        assert act(c, OWNER, "bill_approve", {"bill_id": bill}).status == "committed"
        queued = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 80_000,
                "money_account_id": money,
                "obligation": f"bill:{bill}",
                "account_id": account(c, "2000"),
            },
        )
        assert queued.status == "committed", queued
        pid = str(queued.result["payment_id"])
        assert (
            act(c, OWNER, "budget_update", {"budget_id": budget.result["budget_id"], "amount": 50_000}).status
            == "committed"
        )
        c.execute("UPDATE fin_recipients SET provider_recipient_id='rcp-acme' WHERE id=?", (rid,))
        # Queued at Mercury, the payment waits (no send, no approval asked of a person) until the budget fits.
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == "wait"
        assert SK.get(c, "fin_payments", pid)["status"] == "queued"
        paid = act(c, OWNER, "bill_mark_paid", {"bill_id": bill})
        assert paid.status == "denied" and "waits until it fits" in str(paid.reason), paid
        assert (
            act(c, OWNER, "budget_update", {"budget_id": budget.result["budget_id"], "amount": 100_000}).status
            == "committed"
        )
        assert FP.recheck(load(c, AT), SK.get(c, "fin_payments", pid)) == ""


def test_an_estimate_becomes_one_invoice_draft_once_and_a_declined_one_never_does(books):
    with books.transaction() as c:
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        made = act(
            c,
            OWNER,
            "estimate_create",
            {
                "customer_id": customer,
                "estimate_date": "2026-10-10",
                "lines": [{"account_id": account(c, "4000"), "amount": 90_000, "description": "Design"}],
            },
        )
        assert made.status == "committed", made
        eid = str(made.result["estimate_id"])
        assert act(c, OWNER, "estimate_convert", {"estimate_id": eid}).code == "conflict"  # not accepted yet
        assert act(c, OWNER, "estimate_send", {"estimate_id": eid}).status == "committed"
        assert act(c, OWNER, "estimate_convert", {"estimate_id": eid}).code == "conflict"  # sent, not accepted
        assert act(c, OWNER, "estimate_accept", {"estimate_id": eid}).status == "committed"
        done = act(c, OWNER, "estimate_convert", {"estimate_id": eid})
        assert done.status == "committed", done
        invoice = str(done.result["invoice_id"])
        assert tuple(c.execute("SELECT status, invoice_id FROM fin_estimates WHERE id=?", (eid,)).fetchone()) == (
            "accepted",
            invoice,
        )
        assert FR.estimate(c, OWNER, eid)["status"] == "invoiced"
        assert act(c, OWNER, "estimate_convert", {"estimate_id": eid}).code == "conflict"  # once
        assert c.execute("SELECT COUNT(*) FROM fin_invoices").fetchone()[0] == 1
        assert [int(r[0]) for r in c.execute("SELECT amount FROM fin_invoice_lines")] == [90_000]

        declined = act(
            c,
            OWNER,
            "estimate_create",
            {
                "customer_id": customer,
                "estimate_date": "2026-10-10",
                "lines": [{"account_id": account(c, "4000"), "amount": 5_000}],
            },
        ).result["estimate_id"]
        assert act(c, OWNER, "estimate_send", {"estimate_id": str(declined)}).status == "committed"
        assert act(c, OWNER, "estimate_decline", {"estimate_id": str(declined)}).status == "committed"
        refused = act(c, OWNER, "estimate_convert", {"estimate_id": str(declined)})
        assert refused.code == "conflict" and "declined" in refused.reason, refused
        assert c.execute("SELECT COUNT(*) FROM fin_invoices").fetchone()[0] == 1


def test_orders_and_estimates_read_behind_the_finance_right_and_the_view(books):
    with books.transaction() as c:
        vendor = _vendor(c)
        po = _order(c, vendor, [_line(c, 40_000)])
        customer = str(
            act(c, OWNER, "contact_create", {"name": "Acme Retail", "kind": "customer"}).result["contact_id"]
        )
        eid = str(
            act(
                c,
                OWNER,
                "estimate_create",
                {
                    "customer_id": customer,
                    "estimate_date": "2026-10-10",
                    "lines": [{"account_id": account(c, "4000"), "amount": 9_000, "taxable": False}],
                },
            ).result["estimate_id"]
        )
        with pytest.raises(FinanceError) as refused:
            FR.orders(c, EVE)
        assert refused.value.code == "denied"
        for right in ("finance.ap", "finance.ar"):
            assert act(c, OWNER, "right_grant", {"teammate": EVE, "right": right}).status == "committed"
        assert (
            act(c, OWNER, "view_grant", {"subject": EVE, "what": "everything", "whose": "company"}).status
            == "committed"
        )
        assert [o["id"] for o in FR.orders(c, EVE, status="approved")["orders"]] == [po]
        assert FR.order(c, EVE, po)["lines"][0]["amount"] == 40_000
        assert [e["id"] for e in FR.estimates(c, EVE)["estimates"]] == [eid]
        assert FR.estimate(c, EVE, eid)["lines"][0]["taxable"] is False
        assert [r["id"] for r in FR.search(c, EVE, kind="po")["results"]] == [po]


def test_an_order_whose_lines_pass_a_budget_together_is_refused_at_approval(books):
    with books.transaction() as c:
        _software(c, amount=50_000)
        vendor = _vendor(c)
        po = _order(c, vendor, [_line(c, 40_000), _line(c, 40_000)], approve=False)
        assert act(c, OWNER, "po_send", {"po_id": po}).status == "committed"
        refused = act(c, OWNER, "po_approve", {"po_id": po})
        assert refused.status == "denied" and "Software" in str(refused.reason), refused
        assert _status(c, po) == ("sent", "") and _state(c) == (0, 0, 50_000)


def test_an_order_line_on_a_private_account_hides_the_order_from_a_teammate_who_sees_totals(books):
    with books.transaction() as c:
        payroll = _expense(c, "6200")
        assert act(c, OWNER, "private_lines_set", {"account_id": payroll, "others_see": "totals"}).status == "committed"
        vendor = _vendor(c)
        po = _order(c, vendor, [{"account_id": payroll, "amount": 4_000}])
        assert act(c, OWNER, "right_grant", {"teammate": EVE, "right": "finance.ap"}).status == "committed"
        assert act(c, OWNER, "view_grant", {"subject": EVE, "what": "payables"}).status == "committed"
        assert FR.orders(c, EVE)["orders"] == []
        with pytest.raises(FinanceError) as hidden:
            FR.order(c, EVE, po)
        assert hidden.value.code == NOT_FOUND


def test_order_lines_that_each_fit_a_budget_are_refused_together_whatever_their_teammates(books):
    with books.transaction() as c:
        _software(c, amount=50_000)
        vendor = _vendor(c)
        po = _order(
            c,
            vendor,
            [_line(c, 40_000, tags={"teammate": "ana"}), _line(c, 40_000, tags={"teammate": "ben"})],
            approve=False,
        )
        assert act(c, OWNER, "po_send", {"po_id": po}).status == "committed"
        refused = act(c, OWNER, "po_approve", {"po_id": po})
        assert refused.status == "denied" and "Software" in str(refused.reason), refused
        assert _status(c, po) == ("sent", "") and _state(c) == (0, 0, 50_000)


def test_a_bill_on_an_order_line_takes_over_that_lines_hold_in_one_step(books):
    with books.transaction() as c:
        _budget_at(c, 50_000, "hold_payment")
        vendor = _vendor(c)
        po = _order(c, vendor, [_line(c, 40_000), _line(c, 40_000)])
        assert _state(c) == (0, 80_000, -30_000)
        assert _bill(c, vendor, [{"po_line_id": _po_lines(c, po)[0], "amount": 10_000}]).status == "committed"
        # The order's 30,000 and the bill's 10,000 are the same 40,000 the first line held: nothing is checked again.
        assert _state(c) == (0, 80_000, -30_000)
        assert [a for _, a in _holds(c, po)] == [30_000, 40_000]
        assert (
            c.execute(
                "SELECT COUNT(*) FROM fin_holds WHERE source='bill' AND status='held' AND amount=10000"
            ).fetchone()[0]
            == 1
        )


def test_a_teammate_who_cannot_see_an_order_learns_nothing_from_approving_or_closing_it(books):
    with books.transaction() as c:
        _software(c)
        vendor = _vendor(c)
        approved = _order(c, vendor, [_line(c, 40_000)])
        closed = _order(c, vendor, [_line(c, 20_000)])
        assert act(c, OWNER, "po_close", {"po_id": closed}).status == "committed"
        assert act(c, OWNER, "right_grant", {"teammate": EVE, "right": "finance.ap"}).status == "committed"
        # Eve holds payables but no view of these lines: neither the order's state nor its number comes back.
        for kind, po, dry in (
            ("po_approve", approved, False),
            ("po_approve", approved, True),
            ("po_approve", closed, False),
            ("po_approve", closed, True),
            ("po_send", approved, False),
            ("po_close", closed, False),
            ("po_void", closed, False),
        ):
            made = act(c, EVE, kind, {"po_id": po}, dry_run=dry)
            assert made.status == "denied", (kind, dry, made)
            assert made.result == {}, (kind, made)
        assert _status(c, approved) == ("approved", "") and _status(c, closed) == ("closed", "hand")


def test_a_teammate_without_the_detail_of_a_private_order_gets_not_found_from_every_order_action(books):
    with books.transaction() as c:
        payroll = _expense(c, "6200")
        assert act(c, OWNER, "private_lines_set", {"account_id": payroll, "others_see": "totals"}).status == "committed"
        vendor = _vendor(c)
        draft = _order(c, vendor, [{"account_id": payroll, "amount": 4_000}], approve=False)
        approved = _order(c, vendor, [{"account_id": payroll, "amount": 5_000}])
        assert act(c, OWNER, "right_grant", {"teammate": EVE, "right": "finance.ap"}).status == "committed"
        assert act(c, OWNER, "view_grant", {"subject": EVE, "what": "payables"}).status == "committed"
        # Company expenses are in her view, so the payroll line passes the view check: only its private detail hides it.
        assert (
            act(c, OWNER, "view_grant", {"subject": EVE, "what": "expenses", "whose": "company"}).status == "committed"
        )
        new_po = {"vendor_id": vendor, "po_date": "2026-10-10", "lines": [{"account_id": payroll, "amount": 1}]}
        for kind, payload, dry in (
            ("po_send", {"po_id": draft}, False),
            ("po_approve", {"po_id": draft}, True),
            ("po_approve", {"po_id": approved}, True),
            ("po_close", {"po_id": approved}, True),
            ("po_void", {"po_id": approved}, True),
            ("po_create", new_po, True),
        ):
            made = act(c, EVE, kind, payload, dry_run=dry)
            assert (made.status, made.code, made.result) == ("failed", NOT_FOUND, {}), (kind, dry, made)
        # A bill that bills the hidden order's line is refused the same way, and the order's room is not taken.
        billed = act(
            c,
            EVE,
            "bill_create",
            {
                "vendor_id": vendor,
                "bill_date": "2026-10-10",
                "lines": [{"po_line_id": _po_lines(c, approved)[0], "amount": 1}],
            },
            dry_run=True,
        )
        assert (billed.status, billed.code, billed.result) == ("failed", NOT_FOUND, {}), billed
        assert _status(c, draft) == ("draft", "") and _status(c, approved) == ("approved", "")


def test_a_teammate_past_their_own_set_aside_is_refused_while_another_teammates_set_aside_is_reserved(books):
    with books.transaction() as c:
        _software(c, amount=100_000)
        for teammate in (EVE, FAY):
            assert (
                act(
                    c,
                    OWNER,
                    "allocation_set",
                    {
                        "budget_id": budget(c, "Software"),
                        "target_kind": "teammate",
                        "target_id": teammate,
                        "amount": 50_000,
                    },
                ).status
                == "committed"
            )
        vendor = _vendor(c)
        po = _order(
            c,
            vendor,
            [_line(c, 60_000, tags={"teammate": EVE}), _line(c, 30_000, tags={"teammate": FAY})],
            approve=False,
        )
        assert act(c, OWNER, "po_send", {"po_id": po}).status == "committed"
        refused = act(c, OWNER, "po_approve", {"po_id": po})
        assert refused.status == "denied" and "Software" in str(refused.reason), refused
        assert _status(c, po) == ("sent", "")


DAY = "2026-10-10"


WINDOW = ("2026-10-01", "2026-10-31")


def _records(c) -> dict[str, dict[str, str]]:
    """Two locations, two jobs and a class, made the way the planners make them."""
    out: dict[str, dict[str, str]] = {"location": {}, "job": {}}
    for name in ("Denver", "Office"):
        done = act(c, OWNER, "location_create", {"name": name})
        assert done.status == "committed", done.reason
        out["location"][name] = str(done.result["location_id"])
    for name in ("Job 12", "Job 2"):
        done = act(c, OWNER, "project_create", {"name": name})
        assert done.status == "committed", done.reason
        out["job"][name] = str(done.result["project_id"])
    done = act(c, OWNER, "item_create", {"name": "Widget", "kind": "service"})
    assert done.status == "committed", done.reason
    SC.class_insert(c, dimension_id="cls-web", value="web", name="Web", active=True, at=AT, by=OWNER)
    return out


def _post(c, amount: int, tags: dict[str, str], code: str = "5100", day: str = DAY) -> None:
    done = act(
        c,
        OWNER,
        "journal",
        {
            "date": day,
            "memo": "Spend",
            "lines": [
                {"account_id": account(c, code), "amount": amount, "tags": tags},
                {"account_id": account(c, "1000"), "amount": -amount},
            ],
        },
    )
    assert done.status == "committed", done.reason


def _amounts(got: dict) -> dict[str, int]:
    return {str(r["label"]): int(r["amount"]) for r in got["rows"]}


def test_the_pnl_by_location_adds_up_to_the_pnl(books):
    with books.transaction() as c:
        ids = _records(c)
        denver, office = ids["location"]["Denver"], ids["location"]["Office"]
        _post(c, 1_000, {"location": denver, "project": ids["job"]["Job 12"]})
        _post(c, 2_500, {"location": denver})
        _post(c, 7_000, {"location": office}, "6100")
        _post(c, 300, {})
        sale = act(
            c,
            OWNER,
            "journal",
            {
                "date": DAY,
                "memo": "Sale",
                "lines": [
                    {"account_id": account(c, "4000"), "amount": -9_000, "tags": {"location": denver}},
                    {"account_id": account(c, "1000"), "amount": 9_000},
                ],
            },
        )
        assert sale.status == "committed", sale.reason
        by_location = FR.pnl_by(c, OWNER, "location", *WINDOW, basis="accrual", top_n=50, at=AT)
        plain = FR.pnl(c, OWNER, *WINDOW, basis="accrual", at=AT)
        assert (by_location["income"], by_location["expense"]) == (sum(plain["income"]), sum(plain["expense"]))
        assert sum(int(r["income"]) for r in by_location["rows"]) == by_location["income"]
        assert sum(int(r["expense"]) for r in by_location["rows"]) == by_location["expense"]
        assert {r["label"]: (r["income"], r["expense"]) for r in by_location["rows"]} == {
            "Denver": (9_000, 3_500),
            "Office": (0, 7_000),
            "Unattributed": (0, 300),
        }


def test_a_teammate_sees_only_their_own_lines_however_they_group(books):
    with books.transaction() as c:
        ids = _records(c)
        denver, office = ids["location"]["Denver"], ids["location"]["Office"]
        job12, job2 = ids["job"]["Job 12"], ids["job"]["Job 2"]
        _post(c, 1_000, {"location": denver, "project": job12, "teammate": "human:eve"})
        _post(c, 9_000, {"location": office, "project": job2, "teammate": "human:ben"})
        _post(c, 500, {"project": job12})  # company-wide: not Eve's
        mine = FR.spend_by(c, "human:eve", "location_project", *WINDOW, top_n=50, at=AT)
        assert mine["total"] == 1_000
        assert _amounts(mine) == {"Denver · Job 12": 1_000}
        assert FR.pnl_by(c, "human:eve", "project", *WINDOW, basis="accrual", at=AT)["expense"] == 1_000
        assert FR.spend_by(c, OWNER, "project", *WINDOW, top_n=50, at=AT)["total"] == 10_500


def test_a_viewer_with_no_finance_view_is_refused_the_records_and_their_search(books):
    with books.transaction() as c:
        locations = _records(c)["location"]
        assert act(c, OWNER, "view_defaults_set", {"member": "none"}).status == "committed"
        for call in (
            lambda: FR.records(c, "human:eve", kind="location", at=AT),
            lambda: FR.record(c, "human:eve", kind="location", record_id=locations["Denver"], at=AT),
            lambda: FR.search(c, "human:eve", kind="item", q="wid", at=AT),
        ):
            with pytest.raises(FinanceError) as refused:
                call()
            assert refused.value.code == DENIED
        across = FR.search(c, "human:eve", kind=None, q="den", at=AT)["results"]
        assert all(r["kind"] not in ("location", "item", "project") for r in across)


def test_an_item_with_an_account_a_teammate_cannot_see_is_not_found_to_them_whatever_they_change(books):
    with books.transaction() as c:
        hidden = account(c, "4000")
        assert act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.book"}).status == "committed"
        item = str(
            act(
                c,
                OWNER,
                "item_create",
                {"name": "Desk", "kind": "service", "price": 1_000, "income_account_id": hidden},
            ).result["item_id"]
        )
        changes = ({"price": 1_000}, {"price": 2_000}, {"name": "Desk"}, {"name": "Lamp"})
        answers = [act(c, "human:dan", "item_update", {"item_id": item, **change}) for change in changes]
        missing = act(c, "human:dan", "item_update", {"item_id": "no-such-item", "price": 2_000})
        assert missing.code == "not_found", missing
        assert {(a.status, a.code, a.reason) for a in answers} == {(missing.status, missing.code, missing.reason)}, (
            answers
        )
        assert tuple(c.execute("SELECT price, income_account_id FROM items WHERE id=?", (item,)).fetchone()) == (
            1_000,
            hidden,
        )
