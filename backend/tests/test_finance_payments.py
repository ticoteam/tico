"""Cards, payments and finance gate rules against a fake Mercury: a card's provider limit is its allocation and cards
racing for a budget never pass it; a decline budget at cutoff freezes its cards (and the watch-rule actions do it as
the rule's maker); a payment that times out is `unknown`, keeps its hold, blocks a second payment for the same bill
and is found again by its one key; rejected in Mercury releases the hold; settled posts once. Gate rules: strictest
wins, examples must pass, a bot's rule needs a finance admin, limit counters hold under concurrency, stale data asks.
The new reads, as a manager, a plain bot and a bot with grants."""

import json
import sqlite3
import threading

import pytest

from backend import hubdb as H
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance.actions import FinanceError
from backend.modules.finance.finance.mercury import Answer
from backend.tests.helpers.finance_fixtures import (
    open_views,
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
    spend,
    store,
    sync_once,
)
from backend.tests.helpers.api import get, post
from backend.tests.helpers.finance_payments import HOURS, _checking, _debit, _lost_send, _payee
from backend.tests.helpers.finance_oks import click, give, send_back, the_ok
import random
from collections.abc import Generator
from contextlib import contextmanager
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.finance_fixtures import budget
from backend.modules.finance.finance import context as FC
from backend.modules.finance.finance.store import ledger as SL


def _budget_and_card(store, amount=30_000, card=20_000, holder="human:eve"):
    with store.transaction() as c:
        b = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Cloud", "account_id": account(c, "6100"), "amount": amount, "at_limit": "decline"},
        )
        made = act(
            c,
            OWNER,
            "card_create",
            {"holder": holder, "budget_id": b.result["budget_id"], "amount": card, "provider_user_id": "user-eve"},
        )
        assert made.status == "committed", made
    return str(b.result["budget_id"]), str(made.result["card_id"])


def _card(c, card_id):
    return c.execute(
        "SELECT status, limit_amount, provider_limit, sync_status FROM fin_cards WHERE id=?", (card_id,)
    ).fetchone()


def _race(store, n, work):
    """Run `work(c, i)` in n threads at once, each in its own write transaction; the results."""
    barrier, out = threading.Barrier(n), []

    def one(i):
        barrier.wait()
        with store.transaction() as c:
            out.append(work(c, i))

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_a_cards_limit_is_its_allocation_and_racing_cards_never_pass_the_budget(books):
    fake = FakeMercury()
    connect(books, fake)
    budget_id, eve = _budget_and_card(books)
    sync_once(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "card_update_limit", {"card_id": eve, "amount": 22_000}).status == "committed"
        assert act(c, OWNER, "card_update_limit", {"card_id": eve, "amount": 30_001}).code == "invalid"
    sync_once(books, fake, HOURS[0])
    assert fake.sent("card_limit") == [("card-eve", 22_000)]
    with books.read() as c:
        assert tuple(_card(c, eve)) == ("active", 22_000, 22_000, "ok")
    done = _race(
        books,
        2,
        lambda c, i: act(
            c,
            OWNER,
            "card_create",
            {"holder": ("human:fay", "human:gus")[i], "budget_id": budget_id, "amount": 6_000, "provider_user_id": "u"},
        ),
    )
    assert sorted(r.status for r in done) == ["committed", "failed"]
    with books.read() as c:
        total = c.execute("SELECT sum(amount) FROM fin_allocations WHERE budget_id=?", (budget_id,)).fetchone()[0]
        assert total == 28_000 <= 30_000


def test_a_decline_budget_at_cutoff_freezes_its_cards_and_unfreezing_waits_for_room(books):
    fake = FakeMercury()
    connect(books, fake)
    budget_id, eve = _budget_and_card(books)
    sync_once(books, fake)
    with books.transaction() as c:
        spend(c, "6100", 30_000)
        FA.drain_events(c, AT)
        assert _card(c, eve)["status"] == "frozen"
        assert act(c, OWNER, "card_unfreeze", {"card_id": eve}).code == "denied"
        frozen_by = c.execute("SELECT actor FROM fin_actions WHERE kind='card_freeze'").fetchone()[0]
        assert frozen_by == "system:finance"
    sync_once(books, fake, HOURS[0])
    assert fake.sent("card_state") == [("card-eve", "freeze")]
    with books.transaction() as c:
        # 60.00 leaves room (30.00 spent, 20.00 reserved), so the cutoff freeze lifts with the raise (§8.2).
        assert act(c, OWNER, "budget_update", {"budget_id": budget_id, "amount": 60_000}).status == "committed"
        assert _card(c, eve)["status"] == "active"
        assert act(c, OWNER, "card_unfreeze", {"card_id": eve}).code == "conflict"
    sync_once(books, fake, HOURS[1])
    assert ("card-eve", "unfreeze") in fake.sent("card_state")


def _holds(c, source="payment"):
    return [tuple(r) for r in c.execute("SELECT amount, status FROM fin_holds WHERE source=?", (source,))]


def _hold_of(c, payment_id):
    """The payment's own hold (holds list in no fixed order: fin_holds_source sorts by the payment id)."""
    return tuple(
        c.execute(
            "SELECT amount, status FROM fin_holds WHERE source='payment' AND source_id=?", (payment_id,)
        ).fetchone()
    )


def _asks(c, title):
    return c.execute("SELECT count(*) FROM tasks WHERE title LIKE ?", (f"{title}%",)).fetchone()[0]


def test_an_unknown_payment_is_never_sent_again_and_is_found_by_memo_recipient_and_amount(books):
    """B: a timed-out request is never re-POSTed. It is found in Mercury's paged list only by its key in the memo with
    the same recipient and amount; missing for 30 minutes it asks a finance admin once, who may then cancel it."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    body = {"recipient_id": rid, "amount": 50_000, "account_id": None, "obligation": "bill-7", "tags": {"team": "eng"}}
    with books.transaction() as c:
        body["account_id"], body["money_account_id"] = account(c, "6100"), _checking(c)
        made = act(c, OWNER, "payment_create", body)
        assert made.status == "committed" and made.result["status"] == "queued", made
        pid = str(made.result["payment_id"])
        assert _holds(c) == [(50_000, "held")]
    fake.queue["request_send_money"] = [Answer(None, {})]  # sent, but no answer came back
    sync_once(books, fake, HOURS[1])
    with books.transaction() as c:
        status, key = c.execute("SELECT status, idempotency_key FROM fin_payments WHERE id=?", (pid,)).fetchone()
        assert status == "unknown" and _holds(c) == [(50_000, "held")]
        assert act(c, OWNER, "payment_create", body).code == "conflict"  # one live payment per bill
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}).code == "conflict"  # not looked for long yet
    sent = {"recipientId": "rcp-1", "amount": 500.0, "note": f"tico:{key}", "externalMemo": f"tico:{key} Acme"}
    fake.land({**sent, "amount": 499.0}, "req-other-amount")  # its key, another amount
    fake.land({**sent, "recipientId": "rcp-9"}, "req-other-payee")  # its key, another payee
    fake.page_size = 1
    sync_once(books, fake, HOURS[2])  # an hour on: not there
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "unknown"
        assert _asks(c, "Check Mercury") == 1  # asked once, not every pass
    assert len(fake.sent("request_send_money")) == 1  # never sent again
    fake.land(sent, "req-9")  # it was there after all, page 3
    sync_once(books, fake, HOURS[4])
    assert len(fake.sent("request_send_money")) == 1
    assert any(after for _, after, _ in fake.sent("send_requests"))  # it read past the first page
    with books.read() as c:
        assert c.execute("SELECT status, provider_request_id FROM fin_payments WHERE id=?", (pid,)).fetchone()[:] == (
            "awaiting_bank_approval",
            "req-9",
        )
    assert all(str(b["externalMemo"]).startswith("tico:pay-") for b in fake.sent("request_send_money"))
    fake.requests["req-9"] = {**fake.requests["req-9"], "status": "rejected"}
    sync_once(books, fake, HOURS[6])
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _holds(c) == [(50_000, "released")]
        again = act(c, OWNER, "payment_create", body)  # the bill may be paid again
        assert again.status == "committed"
    fake.queue["request_send_money"] = [Answer(502, {})]
    sync_once(books, fake, HOURS[7])
    sync_once(books, fake, HOURS[9])  # not found after two hours
    with books.transaction() as c:
        assert act(c, "human:ben", "payment_cancel", {"payment_id": again.result["payment_id"]}).status != "committed"
        done = act(c, OWNER, "payment_cancel", {"payment_id": again.result["payment_id"]})
        assert done.status == "committed", done  # a finance admin, once asked
        assert _hold_of(c, again.result["payment_id"]) == (50_000, "held")  # ...and Mercury's lookup decides
    sync_once(books, fake, HOURS[10])
    with books.transaction() as c:
        assert (
            c.execute("SELECT status FROM fin_payments WHERE id=?", (again.result["payment_id"],)).fetchone()[0]
            == "canceled"
        )
        assert _hold_of(c, again.result["payment_id"]) == (50_000, "released")
    assert len(fake.sent("request_send_money")) == 2


def test_a_queued_payment_is_canceled_here_and_one_in_mercury_ends_canceled_when_rejected_there(books):
    """Item 2 (spec §9): payment_cancel works while a payment is queued, and ends it at once with its hold released. Once
    it is in Mercury's approval queue there is no cancel API: the cancel is refused, and a rejection in Mercury ends it
    canceled on the poll, releasing its hold."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)

    def body(c, obligation):
        return {
            "recipient_id": rid,
            "amount": 20_000,
            "obligation": obligation,
            "tags": {"team": "eng"},
            "account_id": account(c, "6100"),
            "money_account_id": _checking(c),
        }

    with books.transaction() as c:
        queued = act(c, OWNER, "payment_create", body(c, "bill-20"))
        assert queued.status == "committed" and queued.result["status"] == "queued", queued
        assert act(c, OWNER, "payment_cancel", {"payment_id": queued.result["payment_id"]}).status == "committed"
        assert _hold_of(c, queued.result["payment_id"]) == (20_000, "released")
    with books.transaction() as c:
        sent = act(c, OWNER, "payment_create", body(c, "bill-21"))
        assert sent.status == "committed", sent
        pid = str(sent.result["payment_id"])
    sync_once(books, fake, HOURS[1])
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "awaiting_bank_approval"
        refused = act(c, OWNER, "payment_cancel", {"payment_id": pid})
        assert refused.code == "conflict" and "reject it in Mercury" in refused.reason, refused
        assert _hold_of(c, pid) == (20_000, "held")
    fake.requests[next(iter(fake.requests))]["status"] = "rejected"  # rejected in Mercury's queue
    sync_once(books, fake, HOURS[2])
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _hold_of(c, pid) == (20_000, "released")


def _replace_payee(c, rid):
    """The payee's bank details change: a new recipient version replaces the old one (recipient_add with `replaces`)."""
    made = act(
        c,
        OWNER,
        "recipient_add",
        {
            "replaces": rid,
            "name": "Acme Supplies",
            "method": "ach",
            "account_number": "000011112222",
            "routing_number": "000000000",
            "address": ACME_ADDRESS,
        },
    )
    assert made.status == "committed", made
    return str(made.result["recipient_id"])


def test_a_pending_approval_is_void_once_its_recipient_details_change(books):
    """Item 4 (spec §5): an approval's payload hash includes the recipient-details version. Changed details between the
    ask and the decision void it: the payment is asked again for the new details, and is not paid on the old approval."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        _rule(
            c,
            OWNER,
            "Payments ask",
            {"kind": "payment_create"},
            {"outcome": "needs_approval", "who": "owner"},
            [{"input": {"kind": "payment_create"}, "expect": "needs_approval"}],
        )
        asked = act(
            c,
            "human:ben",
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 20_000,
                "obligation": "bill-41",
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert asked.status == "needs_approval" and asked.approval_id, asked
        first = str(asked.approval_id)
        _replace_payee(c, rid)
        give(c, OWNER, first)
        again = FA.approval_decided(c, first, AT)
        assert again.status == "needs_approval" and again.approval_id and again.approval_id != first, again
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0


def test_a_bank_debit_carrying_a_canceled_payments_key_asks_once_and_pays_nothing_it_owes(books):
    """Item 2: a payment a finance admin canceled (nothing found) may still have been sent, and its debit can post
    later carrying its key. That debit asks a person once; it does not pay the bill the payment was for (reopened when
    the payment ended), and the payment stays canceled."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        vendor = str(
            act(c, OWNER, "contact_create", {"name": "Acme Supplies", "kind": "vendor", "recipient_id": rid}).result[
                "contact_id"
            ]
        )
        made = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": vendor,
                "bill_date": "2026-10-10",
                "number": "LATE-1",
                "lines": [{"account_id": account(c, "6100"), "amount": 50_000}],
            },
        )
        assert made.status == "committed", made
        bid = str(made.result["bill_id"])
        assert act(c, OWNER, "bill_approve", {"bill_id": bid}).status == "committed"
        paid = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 50_000,
                "obligation": f"bill:{bid}",
                "account_id": account(c, "2000"),
                "money_account_id": _checking(c),
            },
        )
        assert paid.status == "committed", paid
        pid = str(paid.result["payment_id"])
    fake.queue["request_send_money"] = [Answer(None, {})]
    sync_once(books, fake, HOURS[1])
    sync_once(books, fake, HOURS[2])
    with books.read() as c:
        key, flagged = c.execute("SELECT idempotency_key, flagged_at FROM fin_payments WHERE id=?", (pid,)).fetchone()
    assert flagged
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}, at=HOURS[2]).status == "committed"
    sync_once(books, fake, HOURS[3])
    fake.txns["txn-late"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-late",
        "accountId": "acct-chk",
        "amount": -500.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "requestId": None,
        "note": f"tico:{key}",
        "externalMemo": f"tico:{key} Acme",
        "createdAt": "2026-10-15T14:00:00Z",
        "postedAt": "2026-10-15T14:00:00Z",
    }
    fake.events_list.append(
        {
            "id": "evt-late",
            "resourceType": "transaction",
            "resourceId": "txn-late",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, HOURS[4])
    sync_once(books, fake, HOURS[5])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert FR.bill(c, OWNER, bid)["status"] == "open"
        assert c.execute("SELECT entry_id FROM fin_feed_txns WHERE provider_id='txn-late'").fetchone()[0] is None
        assert _asks(c, "Check a bank debit for canceled payment") == 1
    assert len(fake.sent("request_send_money")) == 1


def test_a_409_with_the_request_is_accepted_and_a_cut_off_send_is_unknown(books):
    """B: a 409 that carries the request stores its id and status. A: a payment claimed and never recorded (the
    worker stopped mid-call) becomes unknown, never sent again; a cancel can't take a claimed payment back."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(
            c,
            OWNER,
            "payment_create",
            {"recipient_id": rid, "amount": 10_000, "account_id": account(c, "6100"), "money_account_id": _checking(c)},
        )
        two = act(
            c,
            OWNER,
            "payment_create",
            {"recipient_id": rid, "amount": 20_000, "account_id": account(c, "6100"), "money_account_id": _checking(c)},
        )
    fake.queue["request_send_money"] = [
        Answer(409, {"requestId": "req-dup", "status": "pendingApproval"}),
        Answer(None, {}),
    ]
    with books.transaction() as c:
        # The second is claimed by a worker that then stops before recording anything.
        from backend.modules.finance.finance.store import banking as SK

        assert SK.payment_claim(c, str(two.result["payment_id"]), HOURS[0], HOURS[0])
        assert act(c, OWNER, "payment_cancel", {"payment_id": two.result["payment_id"]}).code == "conflict"
    sync_once(books, fake, HOURS[1])
    with books.read() as c:
        rows = dict(c.execute("SELECT amount, status || ':' || coalesce(provider_request_id, '') FROM fin_payments"))
    assert rows == {10_000: "awaiting_bank_approval:req-dup", 20_000: "unknown:"}
    assert [b["amount"] for b in fake.sent("request_send_money")] == [100]  # the cut-off one is not resent


def test_a_payment_settles_once_when_its_bank_transaction_posts_and_direct_send_is_refused_while_off(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 50_000,
                "account_id": account(c, "6100"),
                "tags": {"team": "eng"},
                "money_account_id": _checking(c),
            },
        )
        pid = str(made.result["payment_id"])
        direct = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 1,
                "account_id": account(c, "6100"),
                "mode": "direct",
                "money_account_id": _checking(c),
            },
        )
        assert direct.code == "not_available" and "off" in direct.reason
        assert act(c, "human:ben", "payment_settings", {"direct_send": True}).code == "denied"
        assert act(c, OWNER, "payment_settings", {"direct_send": True}).status == "committed"
        direct = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 1,
                "account_id": account(c, "6100"),
                "mode": "direct",
                "money_account_id": _checking(c),
            },
        )
        assert direct.code == "denied" and "paid before" in direct.reason  # on, but this payee is not known yet
        assert act(c, "human:ben", "payment_settings", {"direct_send": False}).code == "denied"
    sync_once(books, fake, HOURS[1])
    paid = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-pay",
        "amount": -500.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "requestId": "req-1",
        "postedAt": "2026-10-16T10:00:00Z",
    }
    fake.txns["txn-pay"] = paid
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
    sync_once(books, fake, HOURS[6])
    with books.read() as c:
        assert tuple(c.execute("SELECT status, last_error FROM fin_payments WHERE id=?", (pid,)).fetchone()) == (
            "settled",
            None,
        )
        assert _holds(c) == [(50_000, "settled")]
        lines = sorted(
            tuple(r)
            for r in c.execute(
                "SELECT a.code, l.amount FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id JOIN fin_entries e "
                "ON e.id=l.entry_id WHERE e.source='bank'"
            )
        )
        assert lines == [("1000", -50_000), ("6100", 50_000)]
        assert FR.recipients(c, OWNER, at=AT)["recipients"][0]["known"] is True


def _rule(c, who, name, when, outcome, examples, key=None):
    return act(c, who, "rule_create", {"name": name, "when": when, "outcome": outcome, "examples": examples}, key)


def test_rules_strictest_wins_examples_must_pass_and_a_bots_rule_needs_a_finance_admin(books):
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        bad = _rule(
            c,
            OWNER,
            "Big cards",
            {"kind": "card_create", "amount": {"gt": 5_000}},
            {"outcome": "deny"},
            [{"input": {"kind": "card_create", "amount": 6_000}, "expect": "allow"}],
        )
        assert bad.code == "invalid" and "examples" in bad.reason
        ask = _rule(
            c,
            OWNER,
            "Cards ask",
            {"kind": "card_create"},
            {"outcome": "needs_approval", "who": "manager"},
            [{"input": {"kind": "card_create"}, "expect": "needs_approval"}],
        )
        deny = _rule(
            c,
            OWNER,
            "No gus cards",
            {"kind": "card_create", "holder": "human:gus"},
            {"outcome": "deny", "reason": "gus has no cards"},
            [
                {"input": {"kind": "card_create", "holder": "human:gus"}, "expect": "deny"},
                {"input": {"kind": "card_create", "holder": "human:eve"}, "expect": "allow"},
            ],
        )
        assert ask.status == deny.status == "committed"
        b = act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": account(c, "6100"), "amount": 50_000})
        refused = act(
            c,
            OWNER,
            "card_create",
            {"holder": "human:gus", "budget_id": b.result["budget_id"], "amount": 1_000, "provider_user_id": "u"},
        )
        assert refused.status == "denied" and refused.reason == "gus has no cards"  # deny beats needs_approval
        runs = c.execute(
            "SELECT json_extract(outcome,'$.outcome') FROM fin_rule_runs WHERE rule_id=?", (deny.result["rule_id"],)
        ).fetchall()
        assert [r[0] for r in runs] == ["deny"]
        tested = act(c, OWNER, "rule_test", {"rule_id": deny.result["rule_id"]})
        # the refused card is already denied, and the deny outcome still gives that: nothing would change
        assert tested.result["changed_count"] == 0
        assert FR.rules(c, OWNER, at=AT)["rules"]
        with pytest.raises(FinanceError):
            FR.rules(c, "bot:coder", at=AT)
        act(c, OWNER, "right_grant", {"teammate": "bot:coder", "right": "finance.rules"})
        act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.rules"})
        by_bot = _rule(
            c,
            "bot:coder",
            "Coder rule",
            {"kind": "journal"},
            {"outcome": "allow"},
            [{"input": {"kind": "journal"}, "expect": "allow"}],
        )
        assert by_bot.status == "needs_approval" and by_bot.approver == OWNER
        by_cara = _rule(
            c,
            "human:cara",
            "Cara rule",
            {"kind": "journal"},
            {"outcome": "allow"},
            [{"input": {"kind": "journal"}, "expect": "allow"}],
        )
        assert by_cara.status == "committed"


def test_a_daily_limit_holds_under_concurrency(books):
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        made = _rule(
            c,
            OWNER,
            "Card money a day",
            {"kind": "card_create"},
            {"outcome": "limit", "limit": 10_000, "per": "day"},
            [
                {"input": {"kind": "card_create", "amount": 10_001}, "expect": "deny"},
                {"input": {"kind": "card_create", "amount": 10_000}, "expect": "limit"},
            ],
        )
        assert made.status == "committed", made
        b = act(c, OWNER, "budget_create", {"name": "Cloud", "account_id": account(c, "6100"), "amount": 90_000})
    done = _race(
        books,
        3,
        lambda c, i: act(
            c,
            OWNER,
            "card_create",
            {
                "holder": ("human:eve", "human:fay", "human:gus")[i],
                "budget_id": b.result["budget_id"],
                "amount": 4_000,
                "provider_user_id": "u",
            },
        ),
    )
    assert sorted(r.status for r in done) == ["committed", "committed", "denied"]
    with books.read() as c:
        assert (
            c.execute(
                "SELECT sum(amount) FROM fin_rule_counters WHERE rule_id=?", (made.result["rule_id"],)
            ).fetchone()[0]
            == 8_000
        )


def test_stale_bank_data_asks_instead_of_allowing(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        made = _rule(
            c,
            OWNER,
            "Keep a cushion",
            {"kind": "payment_create", "balance": {"gte": 0}},
            {"outcome": "limit", "limit": 1_000_000},
            [{"input": {"kind": "payment_create", "balance": 5, "amount": 10}, "expect": "limit"}],
        )
        assert made.status == "committed", made
        body = {
            "recipient_id": rid,
            "amount": 10_000,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
        }
        fresh = act(c, "human:ben", "payment_create", body, dry_run=True, at="2026-10-15T12:10:00.000000Z")
        assert fresh.status == "committed", fresh
        stale = act(c, "human:ben", "payment_create", body, dry_run=True, at="2026-10-15T13:00:00.000000Z")
        assert stale.status == "needs_approval" and stale.approver == OWNER


def test_money_reads_cut_to_the_viewer_and_a_revoked_grant_is_gone(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 5_000,
                "account_id": account(c, "6100"),
                "tags": {"team": "web"},
                "money_account_id": _checking(c),
            },
        )
        act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 7_000,
                "account_id": account(c, "6100"),
                "tags": {"team": "sales"},
                "money_account_id": _checking(c),
            },
        )

        def amounts(who):
            return sorted(p["amount"] for p in FR.payments(c, who, at=AT)["payments"])

        assert amounts(OWNER) == [5_000, 7_000]
        assert amounts("human:cara") == [5_000] and amounts("human:ben") == [5_000]  # managers: their teams
        assert amounts("human:dan") == [7_000]
        assert amounts("bot:coder") == []  # a plain bot
        grant = act(
            c, OWNER, "view_grant", {"subject": "bot:coder", "what": "expenses", "whose": "team", "whose_team": "sales"}
        )
        assert amounts("bot:coder") == [7_000]
        assert all(p["error"] is None for p in FR.payments(c, "bot:coder", at=AT)["payments"])
        act(c, OWNER, "view_revoke", {"grant_id": grant.result["grant_id"]})
        assert amounts("bot:coder") == []
        with pytest.raises(FinanceError):
            FR.recipients(c, "bot:coder", at=AT)
        assert FR.recipients(c, OWNER, at=AT)["recipients"][0]["last4"] == "8888"
        assert FR.reconciliations(c, "human:cara", at=AT)["reconciliations"] == []
        assert FR.may_connect(c, OWNER, at=AT) and not FR.may_connect(c, "human:cara", at=AT)


def test_every_send_is_judged_again_with_its_counters_once_and_a_new_deny_cancels_it(books):
    """C: right before the send, the action's rights, view, rules (counters less its own) and budget run again: a
    payment that used its own limit still goes; one a rule now denies, or whose payer lost the right, is canceled."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        cap = _rule(
            c,
            OWNER,
            "Monthly cap",
            {"kind": "payment_create"},
            {"outcome": "limit", "limit": 60_000, "per": "month"},
            [{"input": {"kind": "payment_create", "amount": 10}, "expect": "limit"}],
        )
        assert cap.status == "committed", cap
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
        }
        fits = act(c, "human:ben", "payment_create", {**body, "amount": 50_000})
        assert fits.status == "committed", fits
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [500]  # its own 500.00 not counted twice
    with books.transaction() as c:
        later = act(c, OWNER, "payment_create", {**body, "amount": 5_000})
        lost = act(c, "human:ben", "payment_create", {**body, "amount": 4_000, "tags": {"team": "web"}})
        assert later.status == lost.status == "committed"
        _rule(
            c,
            OWNER,
            "No more Acme",
            {"kind": "payment_create", "counterparty": "Acme Supplies", "amount": {"lt": 6_000}},
            {"outcome": "deny"},
            [{"input": {"kind": "payment_create", "counterparty": "Acme Supplies", "amount": 1}, "expect": "deny"}],
        )
        act(c, OWNER, "right_revoke", {"teammate": "human:ben", "right": "finance.pay"})
    sync_once(books, fake, HOURS[3])
    assert len(fake.sent("request_send_money")) == 1
    with books.read() as c:
        rows = dict(c.execute("SELECT amount, status || ':' || last_error FROM fin_payments WHERE amount<50000"))
        assert rows[5_000].startswith("canceled:No more Acme")  # a rule added after it was queued
        assert rows[4_000] == "canceled:whoever asked for it no longer has the right to pay"
        assert sorted(_holds(c)) == [
            (4_000, "released"),
            (5_000, "released"),
            (50_000, "held"),
        ]  # the sent one keeps its


ACCOUNT, ROUTING = "000077776666", "987654329"  # fictional (the routing number fails the ABA checksum)
PAYEE = {
    "name": "Acme Parts",
    "method": "ach",
    "account_number": ACCOUNT,
    "routing_number": ROUTING,
    "address": ACME_ADDRESS,
}


def _plaintext_anywhere(c) -> list[str]:
    """Every table and column holding the full account or routing number as text (encrypted blobs excluded)."""
    found = []
    for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        try:
            rows = c.execute(f'SELECT * FROM "{table}"').fetchall()
        except sqlite3.OperationalError:
            continue
        for row in rows:
            for col, value in zip(row.keys(), tuple(row)):
                if isinstance(value, str) and (ACCOUNT in value or ROUTING in value):
                    found.append(f"{table}.{col}")
    return found


def _sealed_rows(c) -> int:
    return c.execute("SELECT count(*) FROM credentials WHERE source='finance' AND ciphertext IS NOT NULL").fetchone()[0]


def test_bank_numbers_live_only_in_the_vault_through_create_approve_send(api):
    store = api.app.state.store
    FA.banking_stop()  # this test drives the worker itself, with a fake Mercury
    fake = FakeMercury()
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        open_views(c)
    connect(store, fake)
    with store.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        assert (
            _rule(
                c,
                OWNER,
                "Payees ask",
                {"kind": "recipient_add"},
                {"outcome": "needs_approval", "who": "owner"},
                [{"input": {"kind": "recipient_add"}, "expect": "needs_approval"}],
            ).status
            == "committed"
        )
    answers = []
    dry = post(api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE, "dry_run": True}, token="ben-test")
    asked = post(api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE}, token="ben-test", key="payee-1")
    again = post(api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE}, token="ben-test", key="payee-1")
    answers += [dry, asked, again]
    assert dry["status"] == asked["status"] == "needs_approval" and again["action_id"] == asked["action_id"]
    with store.transaction() as c:
        assert _sealed_rows(c) == 1
        give(c, OWNER, asked["approval_id"])
        assert FA.approval_decided(c, asked["approval_id"], AT).status == "committed"
    sync_once(store, fake)
    sent = fake.sent("create_recipient")[0]["electronicRoutingInfo"]
    assert (sent["accountNumber"], sent["routingNumber"]) == (ACCOUNT, ROUTING)  # read from the vault at send time
    answers += [
        get(api, f"finance/actions/{asked['action_id']}", token="ben-test"),
        the_ok(api, asked["approval_id"]),
    ]
    with store.read() as c:
        assert _plaintext_anywhere(c) == [] and _sealed_rows(c) == 1
        recipient = c.execute("SELECT last4, details_ref FROM fin_recipients").fetchone()
        assert recipient["last4"] == "6666" and recipient["details_ref"]
    assert ACCOUNT not in json.dumps(answers) and ROUTING not in json.dumps(answers)


def test_a_denied_or_declined_payee_leaves_no_bank_numbers_and_no_vault_row(api):
    store = api.app.state.store
    FA.banking_stop()
    fake = FakeMercury()
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        open_views(c)
    connect(store, fake)
    denied = post(api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE}, token="cara-test")
    assert denied["status"] == "denied"
    forged = post(
        api, "finance/actions", {"kind": "recipient_add", "payload": {**PAYEE, "details_ref": "cred-mercury"}}
    )
    assert forged["status"] == "failed"  # a caller never names a vault row
    with store.transaction() as c:
        assert _plaintext_anywhere(c) == [] and _sealed_rows(c) == 0
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        _rule(
            c,
            OWNER,
            "Payees ask",
            {"kind": "recipient_add"},
            {"outcome": "needs_approval", "who": "owner"},
            [{"input": {"kind": "recipient_add"}, "expect": "needs_approval"}],
        )
    asked = post(api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE}, token="ben-test")
    with store.transaction() as c:
        assert _sealed_rows(c) == 1
        send_back(c, OWNER, asked["approval_id"])
        assert FA.approval_decided(c, asked["approval_id"], AT).status == "denied"
        assert _sealed_rows(c) == 0 and _plaintext_anywhere(c) == []
    assert fake.sent("create_recipient") == []


def test_a_limit_reserved_at_send_is_given_back_once_when_the_payment_fails_or_is_canceled(books):
    """Round 3 #4: what a payment reserved at its send claim comes off the counter when Mercury refuses it or a person
    cancels it after a retry, once (its record empties)."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        body = {"recipient_id": rid, "account_id": account(c, "6100"), "money_account_id": _checking(c)}
        assert act(c, OWNER, "payment_create", {**body, "amount": 10_000, "memo": "retried"}).status == "committed"
        assert act(c, OWNER, "payment_create", {**body, "amount": 20_000, "memo": "refused"}).status == "committed"
        rule_id = str(
            _rule(
                c,
                OWNER,
                "Monthly cap",
                {"kind": "payment_create"},
                {"outcome": "limit", "limit": 50_000, "per": "month"},
                [{"input": {"kind": "payment_create", "amount": 10}, "expect": "limit"}],
            ).result["rule_id"]
        )

    def counted(c):
        return tuple(
            c.execute(
                "SELECT coalesce(sum(amount), 0), coalesce(sum(count), 0) FROM fin_rule_counters WHERE rule_id=?",
                (rule_id,),
            ).fetchone()
        )

    fake.queue["request_send_money"] = [Answer(429, {}), Answer(400, {"errors": {"message": "account closed"}})]
    sync_once(books, fake, HOURS[1])
    with books.transaction() as c:
        state = {m: (st, cj) for m, st, cj in c.execute("SELECT memo, status, counted FROM fin_payments")}
        assert state["refused"] == ("failed", "[]")  # refused: its reservation came back
        assert state["retried"][0] == "queued" and state["retried"][1] != "[]"
        assert counted(c) == (10_000, 1)  # only the retried one's
        pid = str(c.execute("SELECT id FROM fin_payments WHERE memo='retried'").fetchone()[0])
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}).status == "committed"
        assert counted(c) == (0, 0)
        assert c.execute("SELECT counted FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "[]"


def _lines(c, source="bank"):
    return sorted(
        tuple(r)
        for r in c.execute(
            "SELECT a.code, l.amount FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id JOIN fin_entries e "
            "ON e.id=l.entry_id WHERE e.source=?",
            (source,),
        )
    )


def test_a_lost_send_whose_debit_posts_before_it_is_found_settles_on_its_line_once(books):
    """PR review P1-a: an accepted send whose answer was lost, its request approved and its debit posted before the
    recovery found it. The debit first posts as an unknown spend (6900); once found, it posts again as the payment
    (6100, Acme Supplies), the payment settles and its hold is taken in, once."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _lost_send(books, fake)
    fake.land({"recipientId": "rcp-1", "amount": 500.0, "externalMemo": f"tico:{key} Acme"}, "req-9", "approved")
    _debit(fake, "txn-lost", "req-9", "evt-lost")  # no note: only its request id
    for at in HOURS[2:5]:
        sync_once(books, fake, at)
    with books.read() as c:
        assert tuple(
            c.execute("SELECT status, provider_request_id FROM fin_payments WHERE id=?", (pid,)).fetchone()
        ) == ("settled", "req-9")
        assert _holds(c) == [(50_000, "settled")]
        # The 6900 posting is reversed; net, the debit sits on the payment's line.
        net: dict[str, int] = {}
        for code, amount in _lines(c):
            net[code] = net.get(code, 0) + amount
        assert {k: v for k, v in net.items() if v} == {"1000": -50_000, "6100": 50_000}
        tagged = c.execute(
            "SELECT t.value FROM fin_line_tags t JOIN fin_lines l ON l.id=t.line_id JOIN fin_accounts a "
            "ON a.id=l.account_id WHERE a.code='6100' AND t.kind='team'"
        ).fetchall()
        assert [r[0] for r in tagged] == ["eng"]


def _paid_acme(books, fake, allow=True):
    """Direct send on, and one payment to Acme Supplies paid through Mercury: the payee is known and paid. `allow` adds
    the finance rule that lets direct sends through (§9), up to 500.00."""
    rid = _payee(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_settings", {"direct_send": True}).status == "committed"
        if allow:
            _allow_direct(c)
        made = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 50_000,
                "account_id": account(c, "6100"),
                "tags": {"team": "eng"},
                "money_account_id": _checking(c),
            },
        )
        assert made.status == "committed", made
    sync_once(books, fake, HOURS[1])
    fake.txns["txn-pay"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-pay",
        "amount": -500.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "requestId": "req-1",
        "postedAt": "2026-10-16T10:00:00Z",
    }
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
    sync_once(books, fake, HOURS[6])
    return rid


def _allow_direct(c, limit=50_000):
    """A finance rule that allows direct sends up to `limit` minor units (§9): the rule a direct send needs."""
    made = _rule(
        c,
        OWNER,
        f"Direct sends up to {limit / 100:,.0f}",
        {"kind": "payment_create", "mode": "direct", "amount": {"lte": limit}},
        {"outcome": "allow"},
        [{"input": {"kind": "payment_create", "mode": "direct", "amount": limit}, "expect": "allow"}],
    )
    assert made.status == "committed", made
    return str(made.result["rule_id"])


def test_a_direct_send_is_refused_without_a_finance_rule_that_allows_it(books):
    """§9: the owner's switch and a known payee are not enough. With no rule that allows a direct send, the payment is
    refused and nothing is recorded as direct."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake, allow=False)
    with books.transaction() as c:
        refused = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 10_000,
                "account_id": account(c, "6100"),
                "mode": "direct",
                "money_account_id": _checking(c),
            },
            at=HOURS[7],
        )
        assert refused.code == "denied" and "finance rule" in refused.reason, (refused.code, refused.reason)
        assert c.execute("SELECT count(*) FROM fin_payments WHERE mode='direct'").fetchone()[0] == 0
    sync_once(books, fake, HOURS[8])
    assert fake.sent("create_transaction") == []


def test_a_finance_action_whose_wal_sync_fails_is_not_answered_as_done(api, monkeypatch):
    """The WAL sync is a barrier: when it fails the transaction's caller gets the error, not a success it cannot
    keep. The commit itself stands, so a retry with the same key replays the stored result."""
    store = api.app.state.store
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        open_views(c)
    monkeypatch.setenv("TICO_SQLITE_SYNC", "normal")

    def broken(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(H.os, "fsync", broken)
    with pytest.raises(OSError):
        with store.transaction() as c:
            act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
    with pytest.raises(OSError):  # still owed: the next write waits on it too
        with store.transaction() as c:
            c.execute("SELECT 1")
    synced = []
    monkeypatch.setattr(H.os, "fsync", lambda fd: synced.append(fd))
    with store.transaction() as c:
        c.execute("SELECT 1")
    assert len(synced) == 1 and not H._OWED  # paid once the disk answers
    with store.transaction() as c:
        c.execute("SELECT 1")
    assert len(synced) == 1


def _finance_owner_pays(c):
    """The built-in Finance Owner as an install gives it: its default rights, an Everything view and the seeded
    "a bot pays on its own up to $1,000" rule (bookkeeper.ensure)."""
    from backend.modules.finance import bookkeeper as BK

    FA.grant_defaults(c, BK.ACTOR, at=AT)
    assert act(c, OWNER, "view_grant", {"subject": BK.ACTOR, "what": "everything"}).status == "committed"
    assert BK.seed_bot_payment_rule(c, AT) is True
    return BK.ACTOR


def test_a_payment_on_a_private_payroll_line_the_payer_cannot_see_in_full_is_refused(books):
    """An Everything view gives no full detail on a private line: paying against one is refused, as reading it is.
    The owner, who sees private detail, still pays it."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bot = _finance_owner_pays(c)
        payroll = account(c, "6100")
        made = act(c, OWNER, "private_lines_set", {"account_id": payroll, "private": True, "others_see": "hidden"})
        assert made.status == "committed", made
        body = {"recipient_id": rid, "account_id": payroll, "money_account_id": _checking(c), "amount": 5_000}
        refused = act(c, bot, "payment_create", body)
        assert (refused.status, refused.code, refused.reason) == ("failed", "not_found", "no such account"), refused
        assert c.execute("SELECT count(*) FROM fin_payments WHERE created_by=?", (bot,)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM fin_actions WHERE status='needs_approval'").fetchone()[0] == 0
        assert act(c, OWNER, "payment_create", body).status == "committed"


def test_a_bot_payment_whose_line_turns_private_is_canceled_at_send_not_sent(books):
    """The send is judged again: a payment made on an open line that is made private before it goes out, so the
    payer no longer has full detail on it, is canceled at the send and never reaches the bank."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bot = _finance_owner_pays(c)
        line = account(c, "6100")
        body = {"recipient_id": rid, "account_id": line, "money_account_id": _checking(c), "amount": 5_000}
        first = act(c, OWNER, "payment_create", body)  # paid before: the bot's payment needs no OK under the limit
        c.execute("UPDATE fin_payments SET status='settled' WHERE id=?", (first.result["payment_id"],))
        done = act(c, bot, "payment_create", body)
        assert done.status == "committed", done
        made = act(c, OWNER, "private_lines_set", {"account_id": line, "private": True, "others_see": "hidden"})
        assert made.status == "committed", made
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []
    with books.read() as c:
        row = c.execute(
            "SELECT status, last_error FROM fin_payments WHERE id=?", (done.result["payment_id"],)
        ).fetchone()
        assert tuple(row) == ("canceled", "its line is no longer in the payer's view")


__all__ = ["books", "finance_template", "store"]  # pytest fixtures


@contextmanager
def statements(c: sqlite3.Connection) -> Generator[list[str]]:
    seen: list[str] = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _reserved_ai_budget(c: sqlite3.Connection, amount: int, at_limit: str = "warn") -> str:
    """AI services at `amount`, half of it set aside for a Gateway key nobody used: a reserve a claim fits past."""
    ai = budget(c, "AI services")
    act(c, OWNER, "budget_update", {"budget_id": ai, "amount": amount, "at_limit": at_limit})
    made = act(
        c,
        OWNER,
        "allocation_set",
        {"budget_id": ai, "target_kind": "gateway_key", "target_id": "gw-1", "amount": amount // 2},
    )
    assert made.status == "committed"
    return ai


def _events(c: sqlite3.Connection, ai: str) -> list[tuple[str, dict[str, object]]]:
    rows = c.execute("SELECT name, payload FROM fin_events WHERE subject=? ORDER BY created_at, id", (ai,)).fetchall()
    return [(str(r[0]), json.loads(r[1])) for r in rows]


def test_a_funded_claim_under_its_warn_level_reads_no_allocations(books):
    """A claim fits against spend, which unused allocations never change: placing its hold, checking for a crossing and
    answering the claim must not read the book's allocations inside the claim's write."""
    with books.transaction() as c:
        ai = _reserved_ai_budget(c, 1_000)
        with statements(c) as seen:
            held = FA.run_hold(c, "coder", "job-1", at=AT)
        assert held.hold_id and not held.refused
        assert not [s for s in seen if "fin_allocations" in s]
        assert FA.budget_state(c, ai, AT).spent == 5
        assert _events(c, ai) == []


def test_a_claim_that_crosses_warn_sends_one_event_with_the_reserved_remaining(books):
    """The crossing event still carries the full figures (remaining and pct count the reserve), once per period and
    version: the next claim past warn neither sends it again nor reads the allocations to find that out."""
    with books.transaction() as c:
        ai = _reserved_ai_budget(c, 100)
        spend(c, "5100", 76, teammate="bot:coder")
        held = FA.run_hold(c, "coder", "job-1", at=AT)
        assert held.hold_id and not held.refused
        full = FA.budget_state(c, ai, AT)
        assert (full.spent, full.remaining) == (81, -31)
        [(name, facts)] = _events(c, ai)
        assert name == "finance.budget.warn"
        assert (facts["used"], facts["remaining"], facts["pct"]) == (81, -31, str(full.pct))
        with statements(c) as seen:
            again = FA.run_hold(c, "coder", "job-2", at=AT)
        assert again.hold_id and not again.refused
        assert not [s for s in seen if "fin_allocations" in s]
        assert len(_events(c, ai)) == 1


def test_a_decline_claim_takes_the_spend_room_left_past_the_reserve(books):
    """A decline budget with less spend room than the run's size holds the room instead, sized on spend alone: the
    reserve that leaves it no remaining refuses nothing. At its cutoff the claim is refused."""
    with books.transaction() as c:
        ai = _reserved_ai_budget(c, 100, at_limit="decline")
        spend(c, "5100", 97, teammate="bot:coder")
        held = FA.run_hold(c, "coder", "job-1", at=AT)
        assert held.hold_id and not held.refused
        assert int(c.execute("SELECT amount FROM fin_holds WHERE id=?", (held.hold_id,)).fetchone()[0]) == 3
        assert FA.budget_state(c, ai, AT).spent == 100
        refused = FA.run_hold(c, "coder", "job-2", at=AT)
        assert refused.refused and refused.budget == "AI services"


# What row_effects asked before it found each row's entries by key: one ledger walk per uncleared row. Kept as the
# oracle the keyed reads must agree with.
_WALKED = (
    "SELECT f.id, (CASE WHEN json_extract(f.raw, '$.summary')=1 THEN CASE WHEN EXISTS (SELECT 1 FROM fin_entries e "
    "WHERE e.id=f.entry_id AND e.status='posted' AND e.entry_date<=:through) THEN f.amount ELSE 0 END ELSE "
    "COALESCE((SELECT SUM(l.amount) FROM fin_entries e JOIN fin_lines l ON l.entry_id=e.id AND l.account_id=:gl "
    "WHERE e.book_id=:book AND e.entry_date<=:through AND (e.id=f.entry_id OR e.reverses_id=f.entry_id OR "
    "(e.source IN ('bank','card') AND (e.source_id=f.id OR substr(e.source_id, 1, length(f.id) + 1)=f.id || ':' OR "
    "(e.source_id LIKE 'transfer:%' AND instr(e.source_id, f.id)>0))))), 0) END) + CASE WHEN "
    "json_extract(f.raw, '$.summary_entry') IS NOT NULL AND EXISTS (SELECT 1 FROM fin_entries e WHERE "
    "e.id=json_extract(f.raw, '$.summary_entry') AND e.entry_date<=:through) AND NOT EXISTS (SELECT 1 FROM fin_entries r "
    "WHERE r.reverses_id=json_extract(f.raw, '$.summary_entry') AND r.status='posted' AND r.entry_date<=:through) "
    "THEN f.amount ELSE 0 END AS through_amount, CASE WHEN json_extract(f.raw, '$.summary')=1 THEN CASE WHEN EXISTS "
    "(SELECT 1 FROM fin_entries e WHERE e.id=f.entry_id AND e.status='posted') THEN f.amount ELSE 0 END ELSE "
    "COALESCE((SELECT SUM(l.amount) FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id AND e.status='posted' "
    "WHERE l.entry_id=f.entry_id AND l.account_id=:gl), 0) END AS live_amount FROM fin_feed_txns f WHERE "
    "f.money_account_id=:money AND f.reconciliation_id IS NULL"
)


class _Ledger:
    """Raw feed rows and entries on two money accounts, in every shape a row's entries take."""

    def __init__(self, c: sqlite3.Connection) -> None:
        self.c, self.rng, self.n = c, random.Random(4), 0
        self.book = str(c.execute("SELECT id FROM fin_books").fetchone()[0])
        gls = [str(r[0]) for r in c.execute("SELECT id FROM fin_accounts WHERE type='asset' ORDER BY code LIMIT 3")]
        self.gl, self.gl2, self.other = gls
        self.money = self._money(self.gl)
        self.money2 = self._money(self.gl2)

    def _id(self) -> str:
        self.n += 1
        return f"{self.rng.getrandbits(128):032x}"

    def day(self) -> str:
        return f"2026-{self.rng.choice((9, 10, 11)):02d}-{self.rng.randint(1, 28):02d}"

    def _money(self, gl: str) -> str:
        mid = self._id()
        self.c.execute(
            "INSERT INTO fin_money_accounts(id, book_id, kind, name, account_id, created_at, created_by) "
            "VALUES(?,?,'bank',?,?,?,?)",
            (mid, self.book, mid[:6], gl, AT, OWNER),
        )
        return mid

    def entry(
        self, source: str, source_id: str, lines: dict[str, int], *, status: str = "posted", reverses: str = ""
    ) -> str:
        eid, day = self._id(), self.day()
        self.c.execute(
            "INSERT INTO fin_entries(id, book_id, entry_date, source, source_id, status, reverses_id, created_at, "
            "created_by) VALUES(?,?,?,?,?,?,?,?,?)",
            (eid, self.book, day, source, source_id, status, reverses or None, AT, OWNER),
        )
        for no, (account, amount) in enumerate(lines.items()):
            self.c.execute(
                "INSERT INTO fin_lines(id, entry_id, book_id, line_no, entry_date, account_id, amount, currency, "
                "original_amount, created_at, created_by) VALUES(?,?,?,?,?,?,?,'USD',?,?,?)",
                (self._id(), eid, self.book, no, day, account, amount, amount, AT, OWNER),
            )
        return eid

    def row(self, money: str = "", *, fid: str = "", entry: str = "", raw: object = None, done: bool = False) -> str:
        fid = fid or self._id()
        self.c.execute(
            "INSERT INTO fin_feed_txns(id, money_account_id, provider_id, txn_date, amount, currency, status, entry_id, "
            "created_at, created_by, raw, reconciliation_id) VALUES(?,?,?,?,?,'USD',?,?,?,?,?,?)",
            (
                fid,
                money or self.money,
                fid,
                self.day(),
                self.rng.randint(-50_000, 50_000),
                "posted" if entry else "new",
                entry or None,
                AT,
                OWNER,
                json.dumps(raw or {}),
                "rec-1" if done else None,
            ),
        )
        return fid

    def pair(self, amount: int) -> dict[str, int]:
        return {self.gl: amount, self.other: -amount}


def _shapes(led: _Ledger) -> None:
    for _ in range(6):
        fid = led._id()  # posted from the row, then corrected: reversed and reposted under <row id>:<when>
        first = led.entry("bank", fid, led.pair(1_000))
        led.c.execute("UPDATE fin_entries SET status='reversed' WHERE id=?", (first,))
        led.entry("bank", f"{fid}:2026-10-02", led.pair(-1_000), reverses=first)
        again = led.entry("bank", f"{fid}:2026-10-03T00:00:00Z", led.pair(1_200))
        led.row(fid=fid, entry=again)
        fid = led._id()  # a card payment: transfer:<row id>, reposted once
        pay = led.entry("bank", f"transfer:{fid}", led.pair(-700))
        led.entry("bank", f"transfer:{fid}:2026-10-04T00:00:00Z", led.pair(-30))
        led.row(fid=fid, entry=pay)
        a, b = led._id(), led._id()  # a transfer between the two accounts: one entry, both rows
        both = led.entry("bank", f"transfer:{min(a, b)}:{max(a, b)}", {led.gl: 400, led.gl2: -400})
        led.row(fid=a, entry=both)
        led.row(led.money2, fid=b, entry=both)
        fid = led._id()  # names a source the keys must not take: another source, a lookalike, a letter's case
        led.entry("manual", fid, led.pair(11))
        led.entry("bank", f"{fid}x", led.pair(13))
        led.entry("bank", f"{fid};1", led.pair(17))
        led.entry("card", f"TRANSFER:{fid}", led.pair(19))
        led.row(fid=fid, entry=led.entry("card", fid, led.pair(23)))
        summary = led.entry("bank", "stripe:summary", led.pair(5_000))  # a day's Stripe summary and a row that left it
        led.row(entry=summary, raw={"summary": 1})
        gone = led.entry("bank", "stripe:old-summary", led.pair(900))
        led.entry("bank", "stripe:old-summary:undo", led.pair(-900), reverses=gone)
        led.row(raw={"summary_entry": gone})
        led.row()  # waiting: no entry
        led.row(entry=led.entry("bank", led._id(), led.pair(31)), done=True)  # cleared by a done reconciliation
    led.row(fid="short1", entry=led.entry("bank", "transfer:short1:x", led.pair(37)))  # a row id of another length


def test_a_reconciliations_row_effects_agree_with_the_ledger_walk_they_replace(books):
    """Every row's through and live amounts, for each statement end, match the one-walk-per-row query: originals,
    reversals and reposts, both transfer shapes, a Stripe summary and a row that left one, each entry counted once."""
    with books.transaction() as c:
        led = _Ledger(c)
        _shapes(led)
        for through in ("2026-09-15", "2026-10-10", "2026-10-31", "2026-12-31"):
            for money, gl in ((led.money, led.gl), (led.money2, led.gl2)):
                walked = c.execute(_WALKED, {"gl": gl, "book": led.book, "through": through, "money": money})
                want = sorted((str(r[0]), int(r[1]), int(r[2])) for r in walked)
                got = sorted(
                    (r["id"], r["through_amount"], r["live_amount"])
                    for r in SK.row_effects(c, led.book, money, gl, through)
                )
                assert got == want
                assert any(t for _, t, _ in got)


def _plans(c: sqlite3.Connection, sql: list[str]) -> list[str]:
    return [str(p[3]) for s in sql for p in c.execute("EXPLAIN QUERY PLAN " + s)]


def test_row_effects_seeks_each_rows_entries_instead_of_walking_the_ledger(books):
    with books.transaction() as c:
        led = _Ledger(c)
        _shapes(led)
        with statements(c) as seen:
            SK.row_effects(c, led.book, led.money, led.gl, "2026-10-31")
        plans = _plans(c, [s for s in seen if "fin_entries" in s])
        assert not [p for p in plans if "fin_entries_date" in p], plans
        assert not [p for p in plans if p.startswith("SCAN") and ("fin_entries" in p or "fin_lines" in p)], plans
        assert any("fin_entries_source" in p for p in plans) and any("fin_entries_reverses" in p for p in plans)


def test_payment_lookups_by_request_and_bank_row_seek_an_index(books):
    """A sync asks these for each bank row it takes in, and a restricted read for each page of rows."""
    with books.transaction() as c:
        with statements(c) as seen:
            SK.payment_by_request(c, "r")
            SK.direct_payment(c, "r")
            SK.payments_by_txn(c, ["a", "b"])
            SK.payments_by_requests(c, ["a", "b"])
        assert len(seen) == 4
        for s in seen:
            plan = _plans(c, [s])
            assert any("fin_payments_request" in p or "fin_payments_txn" in p for p in plan), (s, plan)
            assert not [p for p in plan if p.startswith("SCAN")], (s, plan)


def test_a_queued_payment_whose_recipient_changes_is_asked_again_not_canceled_quietly(books):
    """Item 3 (spec §5, §6.4 rule 1): a payment approved and queued whose recipient's details change before the send is
    not canceled quietly. It ends canceled (its hold released), and the same action is asked again for the new details
    of a finance admin who did not make the payment (the owner paid, so ben decides). Nothing reaches Mercury meanwhile.
    The approved new version is what the payment is then for."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        queued = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 50_000,
                "obligation": "bill-40",
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert queued.status == "committed" and queued.result["status"] == "queued", queued
        pid = str(queued.result["payment_id"])
        # after it is queued (the owner paid): ben, not the owner, decides the re-ask
        SL.set_setting(c, FC.APPROVER_KEY, "human:ben", by=OWNER, at=AT)
        _replace_payee(c, rid)
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []  # never sent at the old details
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _hold_of(c, pid) == (50_000, "released")
        waiting = c.execute(
            "SELECT approval_id FROM fin_actions WHERE status='needs_approval' AND kind='payment_create'"
        ).fetchall()
        assert len(waiting) == 1 and waiting[0][0], "asked again for the new details, not left canceled"
        approval = str(waiting[0][0])
        give(c, "human:ben", approval)
        decided = FA.approval_decided(c, approval, AT)
        assert decided.status == "committed", decided
        new_pid = str(decided.result["payment_id"])
        new_rid = c.execute("SELECT recipient_id FROM fin_payments WHERE id=?", (new_pid,)).fetchone()[0]
        assert new_rid != rid and _hold_of(c, new_pid) == (50_000, "held")


def test_a_finance_admin_whose_payment_changes_is_not_asked_to_approve_their_own_request(books):
    """Spec §6.3: an approver is never the requester. The owner, who is the finance admin, paid a vendor and then the
    vendor's details changed. The new details go to a finance admin, and the only one is the owner who asked, so nobody
    else decides: the ask fails, as a re-ask nobody else can decide does. Nothing reaches Mercury, the payment is
    canceled with its hold released, and no approval waits for the owner."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        queued = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 50_000,
                "obligation": "bill-40",
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert queued.status == "committed" and queued.result["status"] == "queued", queued
        pid = str(queued.result["payment_id"])
        _replace_payee(c, rid)
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _hold_of(c, pid) == (50_000, "released")
        assert c.execute("SELECT count(*) FROM fin_actions WHERE status='needs_approval'").fetchone()[0] == 0
        reasons = [
            r[0]
            for r in c.execute(
                "SELECT reason FROM fin_actions WHERE kind='payment_create' AND status='failed'"
            ).fetchall()
        ]
        assert reasons == ["nobody else decides this now; ask again"]


def test_approving_a_finance_action_commits_synced(api, monkeypatch):
    """Approving a pending finance action applies it in the decision's transaction, so that commit is synchronous=FULL
    too: a power cut after the 200 cannot lose the approved payee or payment."""
    store = api.app.state.store
    FA.banking_stop()
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        open_views(c)
    connect(store, FakeMercury())
    with store.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        _rule(
            c,
            OWNER,
            "Payees ask",
            {"kind": "recipient_add"},
            {"outcome": "needs_approval", "who": "owner"},
            [{"input": {"kind": "recipient_add"}, "expect": "needs_approval"}],
        )
    asked = post(
        api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE}, token="ben-test", key="payee-sync"
    )
    seen = []
    real = FA.approval_decided

    def watched(c, *args, **kwargs):
        seen.append(c.execute("PRAGMA synchronous").fetchone()[0])  # 2 = FULL
        return real(c, *args, **kwargs)

    monkeypatch.setattr(FA, "approval_decided", watched)
    click(api, asked["approval_id"], key="approve-sync")
    assert seen == [2], seen
