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
from backend import rules as TR
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import context as FC
from backend.modules.finance.finance.store import ledger as SL
from backend.modules.finance.finance.store import tico as FT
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
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.finance_payments import HOURS, _checking, _debit, _lost_send, _payee, _reconcile
from backend.tests.helpers.finance_oks import click, give, send_back, the_ok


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


def test_a_card_holder_who_cannot_see_the_budget_is_refused_without_its_name(books):
    fake = FakeMercury()
    connect(books, fake)
    _budget_id, eve = _budget_and_card(books)
    sync_once(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "right_grant", {"teammate": "human:eve", "right": "finance.cards"}).status == "committed"
        spend(c, "6100", 30_000)
        FA.drain_events(c, AT)
        refused = act(c, "human:eve", "card_unfreeze", {"card_id": eve})
    assert refused.code == "denied" and "Cloud" not in refused.reason, refused


def test_watch_rule_actions_run_as_the_rules_maker_once_per_event(books, monkeypatch):
    # The rule runner passes no `at`, so the action is planned and stamped on the clock (finance.context.now,
    # store.tico.now). The other fixtures pass AT, so pin both: the pause then lands in the period of AT that is read.
    monkeypatch.setattr(FC, "now", lambda: AT)
    monkeypatch.setattr(FT, "now", lambda: AT)
    fake = FakeMercury()
    connect(books, fake)
    budget_id, eve = _budget_and_card(books)
    freeze, pause, act_ = (TR.EVENT_RUNNERS[k] for k in ("finance_freeze_cards", "finance_pause_budget", "finance_act"))
    values = {"data": {"budget_id": budget_id, "event_id": "e1"}}
    with books.transaction() as c:
        first = freeze(c, "rule-1", OWNER, {}, values, event="finance.budget.warn", subject="e1", revision=None)
        again = freeze(c, "rule-1", OWNER, {}, values, event="finance.budget.warn", subject="e1", revision=None)
        assert first["ok"] and again["ok"] and _card(c, eve)["status"] == "frozen"
        assert c.execute("SELECT count(*) FROM fin_actions WHERE kind='card_freeze'").fetchone()[0] == 1
        by_bot = act_(
            c,
            "rule-2",
            "bot:coder",
            {"kind": "card_unfreeze", "payload": {"card_id": eve}},
            values,
            event="finance.budget.warn",
            subject="e1",
            revision=None,
        )
        assert not by_bot["ok"] and _card(c, eve)["status"] == "frozen"  # a bot's rule has only the bot's rights
        paused = pause(c, "rule-3", OWNER, {}, values, event="finance.budget.warn", subject="e2", revision=None)
        assert paused["ok"]
        assert FA.budget_state(c, budget_id).amount == 0  # the pause runs now, so the budget is read now
        assert _card(c, eve)["status"] == "frozen"  # a pause freezes the budget's cards, keeping allocations
        rule_of = c.execute("SELECT on_behalf_of, actor FROM fin_actions WHERE kind='budget_update'").fetchone()
        assert tuple(rule_of)[1] == OWNER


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


def test_the_payment_help_marks_the_payee_and_the_line_required_as_the_code_does(books):
    """Outside an internal move, a payment names its payee and the line it posts to; the help says so too."""
    fields = {f["name"]: f["required"] for f in FA.help("payment_create")["fields"]}
    assert fields["recipient_id"] is True and fields["account_id"] is True
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        refused = act(
            c, OWNER, "payment_create", {"recipient_id": rid, "amount": 10_000, "money_account_id": _checking(c)}
        )
        assert (refused.status, refused.code) == ("failed", "invalid")
        assert "account_id is required" in refused.reason


def test_a_payee_built_from_the_recipient_help_is_accepted(books):
    """Bots build a payee from the help: its field names are the ones the code reads (bank numbers at the top level)."""
    fields = {f["name"]: f["required"] for f in FA.help("recipient_add")["fields"]}
    assert "details" not in fields and fields["account_number"] is False and fields["routing_number"] is False
    sample = {
        "name": "Acme Supplies",
        "method": "ach",
        "account_number": "000099998888",
        "routing_number": "000000000",
        "address": ACME_ADDRESS,
    }
    payload = {name: sample[name] for name in fields if name in sample}
    assert all(name in payload for name, required in fields.items() if required), fields
    connect(books, FakeMercury())
    with books.transaction() as c:
        made = act(c, OWNER, "recipient_add", payload)
        assert made.status == "committed", made


def test_a_payees_address_takes_mercurys_keys_and_a_missing_or_unknown_field_is_refused_at_planning(books):
    """A payee's address takes Mercury's keys, and every method's routing info needs one: a missing required field is
    refused at planning and named, an unknown key is refused rather than dropped, and a complete address reaches
    Mercury under those keys. Mercury refuses a body with a gap too (the fakes do the same)."""
    fake = FakeMercury()
    connect(books, fake)
    base = {"name": "Acme Supplies", "method": "ach", "account_number": "000099998888", "routing_number": "000000000"}
    short = {k: v for k, v in ACME_ADDRESS.items() if k != "region"}
    with books.transaction() as c:
        refused = act(c, OWNER, "recipient_add", {**base, "address": short})
        assert refused.code == "invalid" and "region" in refused.reason, refused
        odd = act(c, OWNER, "recipient_add", {**base, "address": {**ACME_ADDRESS, "line1": "9 Oak"}})
        assert odd.code == "invalid" and "line1" in odd.reason, odd
        assert c.execute("SELECT count(*) FROM fin_recipients").fetchone()[0] == 0
    _payee(books, fake)
    (sent,) = fake.sent("create_recipient")
    assert sent["electronicRoutingInfo"]["address"] == ACME_ADDRESS
    gap = FakeMercury().create_recipient({"name": "Acme", "emails": [], "checkInfo": {"address": short}})
    assert gap.status == 400 and "region" in str(gap.body), gap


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


def _approved_payment(books, fake, who, obligation):
    """A payment `who` makes under the owner's ask rule, approved by the owner: queued for the next sweep to send."""
    rid = _payee(books, fake)
    with books.transaction() as c:
        if who.startswith("bot:"):
            FA.grant_defaults(c, who, at=AT)
            act(c, OWNER, "view_grant", {"subject": who, "what": "everything"})
        else:
            act(c, OWNER, "right_grant", {"teammate": who, "right": "finance.pay"})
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
            who,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 20_000,
                "obligation": obligation,
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert asked.status == "needs_approval" and asked.approval_id, asked
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        return str(done.result["payment_id"])


def test_a_payment_a_person_made_that_mercury_rejects_asks_that_person_once(books):
    """Item 4: a payment Mercury rejects ends canceled, and one Needs-you goes to the person who made it, naming the
    payment, its amount, its payee and the bill it was paying. The bill is open again."""
    fake = FakeMercury()
    connect(books, fake)
    pid = _approved_payment(books, fake, "human:ben", "bill-60")
    sync_once(books, fake, HOURS[1])
    fake.requests[next(iter(fake.requests))]["status"] = "rejected"  # rejected in Mercury's queue
    sync_once(books, fake, HOURS[2])
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _asks(c, f"Payment {pid} of 200.00 was rejected in Mercury") == 1
        tid, owner = c.execute(
            "SELECT id, owner_id FROM tasks WHERE title=?", (f"Payment {pid} of 200.00 was rejected in Mercury",)
        ).fetchone()
        body = H.task_words(c, tid)  # what Tico told Ben (tasks have no description)
    assert owner == "human:ben" and "Acme Supplies" in body and "bill-60" in body, (owner, body)


def test_a_payment_a_bot_makes_that_mercury_rejects_asks_the_finance_admin_once(books):
    """Item 4: a bot's payment has no person to ask: its Needs-you goes to the finance admin, once."""
    fake = FakeMercury()
    connect(books, fake)
    pid = _approved_payment(books, fake, "bot:seller", "bill-61")
    sync_once(books, fake, HOURS[1])
    fake.requests[next(iter(fake.requests))]["status"] = "rejected"
    sync_once(books, fake, HOURS[2])
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        owners = [
            r[0]
            for r in c.execute(
                "SELECT owner_id FROM tasks WHERE title LIKE ?", (f"Payment {pid} of 200.00 was rejected%",)
            )
        ]
    assert owners == [OWNER], owners


def test_a_payment_a_finance_admin_cancels_in_finance_asks_nobody(books):
    """Item 4: a person's cancel in Finance ends the payment with no Needs-you; only Mercury's rejection or cancel asks.
    A canceled queued payment is never sent."""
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
                "amount": 20_000,
                "obligation": "bill-64",
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert made.status == "committed", made
        pid = str(made.result["payment_id"])
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}).status == "committed"
    sync_once(books, fake, HOURS[1])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert c.execute("SELECT count(*) FROM tasks WHERE title LIKE 'Payment %'").fetchone()[0] == 0
    assert fake.sent("request_send_money") == []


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


def test_an_approval_that_fails_verification_for_another_reason_is_asked_again_not_denied(books, monkeypatch):
    """Item 5 (spec §5): any mismatch voids an approval and asks again. Only a declined approval closes denied. A
    mismatch that is not about the payload (here: decided by someone other than the person it was sent to) asks again
    of the person who decides it now, and the payment is not made on the approval that did not verify."""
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
                "obligation": "bill-50",
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert asked.status == "needs_approval" and asked.approval_id, asked
        first = str(asked.approval_id)
        give(c, OWNER, first)
        monkeypatch.setattr(
            FA, "verify", lambda row, appr: "it was decided by someone other than the person it was sent to"
        )
        again = FA.approval_decided(c, first, AT)
        assert again.status == "needs_approval" and again.approval_id and again.approval_id != first, again
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0


def _unknown_and_flagged(books, fake, obligation):
    """A payment whose send got no answer, looked for by its key for an hour: flagged for a finance admin."""
    rid = _payee(books, fake)
    body = {"recipient_id": rid, "amount": 50_000, "obligation": obligation, "tags": {"team": "eng"}}
    with books.transaction() as c:
        body["account_id"], body["money_account_id"] = account(c, "6100"), _checking(c)
        made = act(c, OWNER, "payment_create", body)
        assert made.status == "committed", made
        pid = str(made.result["payment_id"])
    fake.queue["request_send_money"] = [Answer(None, {})]
    sync_once(books, fake, HOURS[1])
    sync_once(books, fake, HOURS[2])
    with books.read() as c:
        key, flagged = c.execute("SELECT idempotency_key, flagged_at FROM fin_payments WHERE id=?", (pid,)).fetchone()
    assert flagged, "the admin is asked once the key is not found for 30 minutes"
    return pid, key


def test_an_admin_cancel_of_an_unknown_payment_is_not_a_cancel_until_a_fresh_key_lookup_finds_nothing(books):
    """Item 1 (spec §9): an unknown payment is resolved by polling by its idempotency key, never retried under a fresh
    key. A finance admin's cancel of a flagged one asks the worker to look Mercury up by the key now; by itself it does
    not cancel. A request carrying the key that turns up instead keeps the payment going, and it is not sent again."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _unknown_and_flagged(books, fake, "bill-8")
    lookups = len(fake.sent("send_requests"))
    with books.transaction() as c:
        asked = act(c, OWNER, "payment_cancel", {"payment_id": pid})
        assert asked.status == "committed", asked
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "unknown"
        assert _holds(c) == [(50_000, "held")]
    assert len(fake.sent("send_requests")) == lookups  # no lookup happened in the click
    fake.land(
        {"recipientId": "rcp-1", "amount": 500.0, "note": f"tico:{key}", "externalMemo": f"tico:{key} Acme"}, "req-late"
    )
    sync_once(books, fake, HOURS[3])  # the lookup finds it after all
    with books.read() as c:
        assert c.execute("SELECT status, provider_request_id FROM fin_payments WHERE id=?", (pid,)).fetchone()[:] == (
            "awaiting_bank_approval",
            "req-late",
        )
    assert len(fake.sent("request_send_money")) == 1  # never sent again under a fresh key


def test_an_admin_cancel_of_an_unknown_payment_ends_it_when_the_fresh_lookup_finds_no_request_with_its_key(books):
    """Item 1: the cancel goes through once a complete lookup by the key, made after the cancel, finds nothing."""
    fake = FakeMercury()
    connect(books, fake)
    pid, _ = _unknown_and_flagged(books, fake, "bill-9")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}).status == "committed"
    sync_once(books, fake, HOURS[3])
    with books.transaction() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _holds(c) == [(50_000, "released")]
    assert len(fake.sent("request_send_money")) == 1


def test_a_cancel_asked_at_the_same_instant_as_a_lookup_waits_for_the_next_sweep(books):
    """Item 4 (spec §9): a cancel asked at the same instant as a sweep may have come after that sweep's lookup by key
    began, so the lookup finding nothing does not end the payment then. The next sweep, whose complete lookup comes
    after the ask, ends it, with its hold released."""
    fake = FakeMercury()
    connect(books, fake)
    pid, _ = _unknown_and_flagged(books, fake, "bill-11")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}, at=HOURS[3]).status == "committed"
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "unknown"
        assert _holds(c) == [(50_000, "held")]
    sync_once(books, fake, HOURS[4])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _holds(c) == [(50_000, "released")]


def test_an_admin_cancel_of_a_request_sent_and_no_longer_listed_finds_its_transaction_and_is_settled_once(books):
    """Item 2 (spec §9): Mercury may have sent an unknown payment's request and then stop listing it (its lists show
    pending, approved, rejected and canceled only). The admin's cancel is not decided by the lists alone: the account's
    transactions, read back to the payment's creation, carry its key, so the payment goes on as submitted under its
    request, is never sent again, and settles on its bank row."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _unknown_and_flagged(books, fake, "bill-12")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}, at=HOURS[2]).status == "committed"
    fake.land(
        {"recipientId": "rcp-1", "amount": 500.0, "note": f"tico:{key}", "externalMemo": f"tico:{key} Acme"},
        "req-sent",
        "approved",
    )
    fake.unlisted.add("req-sent")  # sent: no longer in any list
    fake.txns["txn-sent"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-sent",
        "accountId": "acct-chk",
        "amount": -500.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "requestId": "req-sent",
        "note": f"tico:{key}",
        "externalMemo": f"tico:{key} Acme",
        "createdAt": "2026-10-15T14:00:00Z",
    }
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute(
            "SELECT status, provider_request_id, cancel_asked_at FROM fin_payments WHERE id=?", (pid,)
        ).fetchone()[:] == ("submitted", "req-sent", None)
        assert _holds(c) == [(50_000, "held")]
    fake.events_list.append(
        {
            "id": "evt-sent",
            "resourceType": "transaction",
            "resourceId": "txn-sent",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, HOURS[4])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "settled"
    assert len(fake.sent("request_send_money")) == 1  # sent once, never again
    assert {status for _, _, status in fake.sent("send_requests")} == {
        "pendingApproval",
        "approved",
        "rejected",
        "cancelled",
    }  # one list call per documented status


def test_an_admin_cancel_waits_while_the_transactions_read_back_is_incomplete(books):
    """Item 2: a read back that did not finish decides nothing: the payment is neither canceled nor found, and the hold
    stays, until a whole read (the next sweep's) finds nothing and ends it."""
    fake = FakeMercury()
    connect(books, fake)
    pid, _ = _unknown_and_flagged(books, fake, "bill-13")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}, at=HOURS[2]).status == "committed"
    fake.queue["account_transactions"] = [Answer(None, {})]  # the first page of the read fails
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "unknown"
        assert _holds(c) == [(50_000, "held")]
    assert len(fake.sent("account_transactions")) == 1
    sync_once(books, fake, HOURS[4])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _holds(c) == [(50_000, "released")]


def test_an_admin_cancel_of_a_direct_send_whose_transaction_landed_finds_it_by_its_key(books):
    """Item 2: a direct send that got no answer may have landed as Mercury's transaction. The admin's cancel is decided
    by the account's transactions read back to the payment's creation: the transaction carries the key, so the send
    goes on as submitted under its own transaction id, is never sent again, and settles on its bank row."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake)
    requests_before = len(fake.sent("request_send_money"))
    fake.queue["create_transaction"] = [Answer(None, {})]
    dpid = _direct(books, rid)
    sync_once(books, fake, HOURS[8])  # no answer: unknown
    sync_once(books, fake, HOURS[9])  # not found for an hour: flagged
    with books.read() as c:
        key, flagged = c.execute("SELECT idempotency_key, flagged_at FROM fin_payments WHERE id=?", (dpid,)).fetchone()
    assert flagged
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": dpid}, at=HOURS[9]).status == "committed"
    fake.txns["txn-direct-1"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-direct-1",
        "accountId": "acct-chk",
        "amount": -100.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "requestId": None,
        "note": f"tico:{key}",
        "externalMemo": f"tico:{key} Acme",
        "createdAt": "2026-10-15T20:00:00Z",
    }
    sync_once(books, fake, HOURS[10])
    with books.read() as c:
        assert c.execute("SELECT status, provider_request_id FROM fin_payments WHERE id=?", (dpid,)).fetchone()[:] == (
            "submitted",
            "txn-direct-1",
        )
    fake.events_list.append(
        {
            "id": "evt-direct-sent",
            "resourceType": "transaction",
            "resourceId": "txn-direct-1",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, "2026-10-16T00:30:00.000000Z")
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (dpid,)).fetchone()[0] == "settled"
    assert len(fake.sent("create_transaction")) == 1  # the lost send, never again
    assert len(fake.sent("request_send_money")) == requests_before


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


def test_a_debit_carrying_a_canceled_payments_key_asks_in_a_mirror_book_too(books):
    """Item 3: a mirror book's Mercury can still pay a canceled payment, so the same Needs-you asks a person once. The
    payment stays canceled and nothing is paid here."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _unknown_and_flagged(books, fake, "bill-63")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_cancel", {"payment_id": pid}, at=HOURS[2]).status == "committed"
    sync_once(books, fake, HOURS[3])
    with books.transaction() as c:
        cid = str(c.execute("SELECT id FROM fin_connections").fetchone()[0])
        SL.set_book_mode(c, SL.book(c).id, "mirror", cid)
    fake.txns["txn-mirror-late"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-mirror-late",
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
            "id": "evt-mirror-late",
            "resourceType": "transaction",
            "resourceId": "txn-mirror-late",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, HOURS[4])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "canceled"
        assert _asks(c, f"Check a bank debit for canceled payment {pid}") == 1
    assert len(fake.sent("request_send_money")) == 1


def test_the_read_back_takes_every_page_by_offset_until_the_total_and_searches_by_the_payments_key(books):
    """Item 1: a payment's read back is the account's transactions from its creation day, taken page by page (offset)
    until Mercury's `total`, and searched by `tico:<key>`. Two rows a page and five matches: all five, in three pages.
    A read that stops at the first page would decide nothing wrongly; it must read the rest."""
    from backend.modules.finance.finance import sync

    fake = FakeMercury()
    connect(books, fake)
    fake.txn_page = 2
    key = "pay-readback1"
    for i in range(5):
        fake.txns[f"txn-rb-{i}"] = {
            **MERCURY["txn_bank_fee"],
            "id": f"txn-rb-{i}",
            "accountId": "acct-chk",
            "amount": -1.0,
            "kind": "outgoingPayment",
            "counterpartyName": "Acme Supplies",
            "requestId": None,
            "note": f"tico:{key}",
            "externalMemo": None,
            "createdAt": "2026-10-15T14:00:00Z",
        }
    pay = {"created_at": AT, "idempotency_key": key, "mode": "request", "provider_request_id": ""}
    rows, whole = sync._read_back(fake, "acct-chk", pay, HOURS[2])
    assert whole and {r["id"] for r in rows} == {f"txn-rb-{i}" for i in range(5)}
    calls = fake.sent("account_transactions")
    assert len(calls) == 3 and {search for _, search, _, _ in calls} == {f"tico:{key}"}


def test_a_request_known_by_its_id_is_read_back_by_that_id_and_not_by_the_key(books):
    """Item 1: once a payment's request id is known, its read back is by that requestId (no key search): a second
    transaction carrying the same key but another request is not this payment's."""
    from backend.modules.finance.finance import sync

    fake = FakeMercury()
    connect(books, fake)
    key = "pay-readback2"
    base = {
        **MERCURY["txn_bank_fee"],
        "accountId": "acct-chk",
        "amount": -500.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "note": f"tico:{key}",
        "externalMemo": None,
        "createdAt": "2026-10-15T14:00:00Z",
    }
    fake.txns["txn-req-7"] = {**base, "id": "txn-req-7", "requestId": "req-7"}
    fake.txns["txn-other"] = {**base, "id": "txn-other", "requestId": None}
    pay = {"created_at": AT, "idempotency_key": key, "mode": "request", "provider_request_id": "req-7"}
    rows, whole = sync._read_back(fake, "acct-chk", pay, HOURS[2])
    assert whole and [r["id"] for r in rows] == ["txn-req-7"]
    assert [search for _, search, _, _ in fake.sent("account_transactions")] == [None]


def test_mercury_users_are_read_by_their_user_id_and_organization_role(books):
    """Mercury's user list carries userId and organizationRole (not id or role): the card holder picker reads them."""
    from backend.modules.finance.finance import sync

    rows = {r["email"]: r for r in sync.user_rows(FakeMercury().users())}
    assert rows["ben@acme.example"] == {
        "id": "user-ben",
        "email": "ben@acme.example",
        "role": "administrator",
        "name": "Ben Acme",
    }
    assert rows["eve@acme.example"]["role"] == "customUser"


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


def test_a_stale_input_never_dismisses_a_rule():
    """L: a deny on a low balance can't be skipped because a stale balance looked high; it asks instead."""
    from datetime import date
    from backend.modules.finance.finance.core import gates as G

    low = G.rule_of("r1", "Low balance", {"kind": "payment_create", "balance": {"lt": 100_000}}, {"outcome": "deny"})
    day = date(2026, 10, 15)
    stale = {"kind": "payment_create", "balance": 900_000, G.AGES: {"balance": 120}}
    assert G.evaluate([low], stale, day).outcome == "needs_approval"
    assert G.evaluate([low], {**stale, "balance": 50, G.AGES: {"balance": 120}}, day).outcome == "deny"
    assert G.evaluate([low], {**stale, G.AGES: {"balance": 1}}, day).outcome == "allow"  # fresh and high
    other = {"kind": "card_create", "balance": 900_000, G.AGES: {"balance": 120}}
    assert G.evaluate([low], other, day).outcome == "allow"  # the fresh part misses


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


def test_a_wire_needs_its_purpose_and_a_refusal_is_never_silent(books):
    """Q: a wire carries purpose.simple; a refusal from Mercury fails it with an event and a Needs-you to its maker."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "recipient_add",
            {
                "name": "Acme Wire",
                "method": "wire",
                "account_number": "000011112222",
                "routing_number": "000000000",
                "address": ACME_ADDRESS,
            },
        )
        assert made.status == "committed", made
    sync_once(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        body = {
            "recipient_id": made.result["recipient_id"],
            "amount": 30_000,
            "account_id": account(c, "6100"),
            "money_account_id": _checking(c),
        }
        bare = act(c, OWNER, "payment_create", body)
        assert bare.code == "invalid" and "purpose" in bare.reason
        # C19: Mercury's categories, with additional_info exactly where the category takes it.
        for purpose in (
            {"category": "nonsense"},
            {"category": "vendor"},
            {"category": "other"},
            {"category": "employee", "additional_info": "Eve"},
        ):
            assert act(c, OWNER, "payment_create", {**body, "purpose": purpose}).code == "invalid", purpose
        assert (
            act(c, OWNER, "payment_create", {**body, "amount": 1_000, "purpose": {"category": "subsidiary"}}).status
            == "committed"
        )
        paid = act(c, OWNER, "payment_create", {**body, "purpose": {"category": "vendor", "additional_info": "Q4"}})
        assert paid.status == "committed", paid
        again = act(c, OWNER, "payment_create", {**body, "amount": 30_001, "purpose": {"category": "travel"}})
        fixable = act(c, OWNER, "payment_create", {**body, "amount": 30_002, "purpose": {"category": "expenses"}})
    fake.queue["request_send_money"] = [
        Answer(200, MERCURY["send_request_created"]),
        Answer(200, MERCURY["send_request_created"]),
        Answer(400, {"message": "amount is over the daily wire limit"}),
        Answer(400, {"message": "purpose.simple.category is invalid"}),
    ]
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money")[1]["purpose"] == {"simple": {"category": "vendor", "additionalInfo": "Q4"}}
    with books.read() as c:

        def status(made):
            return c.execute("SELECT status FROM fin_payments WHERE id=?", (made.result["payment_id"],)).fetchone()[0]

        assert status(again) == "failed"
        assert c.execute("SELECT count(*) FROM fin_events WHERE name='finance.payment.failed'").fetchone()[0] == 1
        assert _asks(c, "Payment of 300.01 failed") == 1
        assert status(fixable) == "queued" and _asks(c, "Payment of 300.02 is waiting") == 1  # a fixable refusal
        # The notices name the amount, so they are private to the one who must act.
        assert c.execute("SELECT private FROM tasks WHERE title LIKE 'Payment of 300.01 failed%'").fetchone()[0] == 1
        waiting = c.execute("SELECT private FROM tasks WHERE title LIKE 'Payment of 300.02 is waiting%'").fetchone()
        assert waiting[0] == 1
        assert (30_002, "held") in _holds(c)


# ------------------------------------------------------------------------------------------------ sealed bank details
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


def _over_budget(c, at_limit, *, new_recipient=False):
    """A 50.00 Software budget on 6100 that a 150.00 payment goes past; unless `new_recipient`, the new-recipient
    rule is off, so only the budget is judged."""
    if not new_recipient:
        assert act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"}).status == "committed"
    budget = act(
        c,
        OWNER,
        "budget_create",
        {"name": "Software", "account_id": account(c, "6100"), "amount": 5_000, "at_limit": at_limit},
    )
    assert budget.status == "committed", budget
    return str(budget.result["budget_id"])


@pytest.mark.parametrize("at_limit", ["ask", "hold_payment"])
def test_a_payment_past_an_ask_or_hold_payment_limit_asks_and_its_approval_pays_past_it(books, at_limit):
    """An ask or hold_payment limit never refuses a payment: a finance admin is asked under the budget's rule (a dry run
    says so and writes nothing), and the approval holds the payment past the limit and sends it once (the send does not
    hold it again for the budget it was approved past)."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bid = _over_budget(c, at_limit)
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        dry = act(c, "human:ben", "payment_create", body, dry_run=True)
        assert (dry.status, dry.rule, dry.approver) == ("needs_approval", f"budget:{bid}", OWNER), dry
        asked = act(c, "human:ben", "payment_create", body)
        assert (asked.status, asked.rule) == ("needs_approval", f"budget:{bid}") and asked.approval_id, asked
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        assert _hold_of(c, done.result["payment_id"]) == (15_000, "held")
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments").fetchone()[0].startswith("awaiting_bank_approval")


def test_a_bots_payment_past_a_warn_budget_asks_a_finance_admin_at_any_amount(books):
    """A bot pays on its own only inside budget: a 150.00 payment, well under the bots' $1,000 limit, past a budget that
    only warns asks a finance admin under that budget, and the approval pays it. The owner's same payment only warns."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bot = _finance_owner_pays(c)
        bid = _over_budget(c, "warn")
        body = {"recipient_id": rid, "account_id": account(c, "6100"), "money_account_id": _checking(c)}
        asked = act(c, bot, "payment_create", {**body, "amount": 15_000})
        assert (asked.status, asked.rule) == ("needs_approval", f"budget:{bid}") and asked.approval_id, asked
        assert c.execute("SELECT count(*) FROM fin_payments WHERE created_by=?", (bot,)).fetchone()[0] == 0
        give(c, OWNER, asked.approval_id)
        assert FA.approval_decided(c, asked.approval_id, AT).status == "committed"
        person = act(c, OWNER, "payment_create", {**body, "amount": 15_000})
        assert person.status == "committed", person


def test_a_payment_past_a_decline_limit_is_refused_by_a_dry_run_and_never_asked(books):
    """A decline limit refuses a payment past it outright, before anyone is asked (a dry run shows the refusal too)."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        _over_budget(c, "decline")
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        dry = act(c, "human:ben", "payment_create", body, dry_run=True)
        assert (dry.status, dry.reason) == ("denied", "it does not fit: over the Software budget"), dry
        refused = act(c, "human:ben", "payment_create", body)
        assert (refused.status, refused.reason) == ("denied", "it does not fit: over the Software budget"), refused
        assert c.execute("SELECT count(*) FROM fin_actions WHERE status='needs_approval'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        assert _holds(c) == []


def test_a_payment_past_an_ask_limit_that_is_denied_is_never_placed_or_sent(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        _over_budget(c, "ask")
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        asked = act(c, "human:ben", "payment_create", body)
        assert asked.status == "needs_approval", asked
        send_back(c, OWNER, asked.approval_id)
        assert FA.approval_decided(c, asked.approval_id, AT).status == "denied"
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        assert _holds(c) == []
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []


def test_a_bot_payment_past_an_ask_limit_asks_a_finance_admin_and_pays_once_approved(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bid = _over_budget(c, "ask")
        FA.grant_defaults(c, "bot:seller", at=AT)
        act(c, OWNER, "view_grant", {"subject": "bot:seller", "what": "everything"})
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        dry = act(c, "bot:seller", "payment_create", body, dry_run=True)
        assert (dry.status, dry.rule, dry.approver) == ("needs_approval", f"budget:{bid}", OWNER), dry
        asked = act(c, "bot:seller", "payment_create", body)
        assert (asked.status, asked.rule) == ("needs_approval", f"budget:{bid}"), asked
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        assert _hold_of(c, done.result["payment_id"]) == (15_000, "held")


def test_the_owner_pays_past_an_ask_limit_without_an_approval_and_it_is_sent_once(books):
    """The owner decides their own payment: a payment past an ask limit commits at once (past the limit) and the send
    does not hold it for that budget."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        _over_budget(c, "ask")
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        paid = act(c, OWNER, "payment_create", body)
        assert paid.status == "committed", paid
        assert _hold_of(c, paid.result["payment_id"]) == (15_000, "held")
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]


def test_an_approval_of_changed_payee_details_covers_the_new_recipient_rule_for_that_payee_by_a_non_owner_admin(books):
    """Item 1: the re-ask for a payee whose details changed is decided by a finance admin who is not the owner. Its
    approval covers the new-recipient rule for that same payee at send, so the payment goes (it is not held as a new
    recipient again). Nothing covers another payee."""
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
                "tags": {"team": "eng"},
                "account_id": account(c, "6100"),
                "money_account_id": _checking(c),
            },
        )
        assert queued.status == "committed" and queued.result["status"] == "queued", queued
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.admin"}).status == "committed"
        SL.set_setting(c, FC.APPROVER_KEY, "human:ben", by=OWNER, at=AT)
        _replace_payee(c, rid)
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []
    with books.transaction() as c:
        approval = str(c.execute("SELECT approval_id FROM fin_actions WHERE status='needs_approval'").fetchone()[0])
        give(c, "human:ben", approval)
        decided = FA.approval_decided(c, approval, AT)
        assert decided.status == "committed", decided
    sync_once(books, fake, HOURS[3])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [500]
    with books.read() as c:
        assert (
            c.execute("SELECT status FROM fin_payments WHERE amount=50000 AND status!='canceled'")
            .fetchone()[0]
            .startswith("awaiting_bank_approval")
        )


def test_a_payment_past_a_budget_that_also_asks_for_its_new_recipient_names_both_and_is_sent_once_approved(books):
    """Item 4 (a, b): a payment over an ask budget whose new recipient also needs a finance admin. The approval names
    both reasons, and covers both: the approved payment is placed past the limit and sent, not held for either."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        _over_budget(c, "ask", new_recipient=True)
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        asked = act(c, "human:ben", "payment_create", body)
        assert asked.status == "needs_approval", asked
        what = json.loads(c.execute("SELECT result FROM fin_actions WHERE id=?", (asked.action_id,)).fetchone()[0])
        assert "over the Software budget" in what["what"] and "New recipient" in what["what"], what
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        assert _hold_of(c, done.result["payment_id"]) == (15_000, "held")
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]


def test_a_payment_that_fits_when_asked_but_not_when_approved_is_asked_again_for_the_budget(books):
    """Item 4 (c): a payment asked for its new recipient alone, whose budget goes over before the approval. The approval
    does not run it on the rule it named: the decision asks again for the budget too, and only that approval pays."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        asked = act(c, "human:ben", "payment_create", body)
        assert (asked.status, asked.rule) == ("needs_approval", "rule:new-recipient"), asked
        bid = _over_budget(c, "ask", new_recipient=True)
        give(c, OWNER, asked.approval_id)
        again = FA.approval_decided(c, asked.approval_id, AT)
        assert again.status == "needs_approval" and again.approval_id != asked.approval_id, again
        rule = c.execute("SELECT rule_id FROM fin_actions WHERE id=?", (asked.action_id,)).fetchone()[0]
        assert rule == f"budget:{bid}"
        assert c.execute("SELECT count(*) FROM fin_payments").fetchone()[0] == 0
        give(c, OWNER, again.approval_id)
        done = FA.approval_decided(c, again.approval_id, AT)
        assert done.status == "committed", done
        assert _hold_of(c, done.result["payment_id"]) == (15_000, "held")
    sync_once(books, fake, HOURS[1])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]


def test_a_payment_approved_for_its_recipient_whose_budget_goes_over_before_the_send_is_held_then_sent(books):
    """Item 4 (b): a payment approved for its new recipient, which fits its budget when it is approved. The budget goes
    over before the send: the send holds it (a person is told) and does not send it past the limit. A finance admin
    releases it by making room (here, raising the budget): the next send goes, with no re-ask and no dead end."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        budget_id = str(
            act(
                c,
                OWNER,
                "budget_create",
                {"name": "Software", "account_id": account(c, "6100"), "amount": 20_000, "at_limit": "ask"},
            ).result["budget_id"]
        )
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
            "amount": 15_000,
        }
        asked = act(c, "human:ben", "payment_create", body)
        assert (asked.status, asked.rule) == ("needs_approval", "rule:new-recipient"), asked
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done.status == "committed", done
        pid = str(done.result["payment_id"])
        spend(c, "6100", 10_000, team="eng")
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []
    with books.read() as c:
        assert c.execute("SELECT status, last_error FROM fin_payments WHERE id=?", (pid,)).fetchone()[0] == "queued"
        assert (
            "the Software budget is over"
            in c.execute("SELECT last_error FROM fin_payments WHERE id=?", (pid,)).fetchone()[0]
        )
    with books.transaction() as c:
        assert act(c, OWNER, "budget_update", {"budget_id": budget_id, "amount": 40_000}).status == "committed"
    sync_once(books, fake, HOURS[3])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [150]


def test_a_limit_added_after_payments_were_queued_is_reserved_at_send_once(books):
    """N6: queued payments a new monthly limit now covers reserve its counter with their send claim, owned by each
    payment: the first fits and counts once (a retried send doesn't count it again); the next is over and canceled."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        body = {"recipient_id": rid, "account_id": account(c, "6100"), "money_account_id": _checking(c)}
        first = act(c, OWNER, "payment_create", {**body, "amount": 10_000})
        second = act(c, OWNER, "payment_create", {**body, "amount": 10_000, "memo": "second"})
        assert first.status == second.status == "committed"
        cap = _rule(
            c,
            OWNER,
            "Monthly cap",
            {"kind": "payment_create"},
            {"outcome": "limit", "limit": 15_000, "per": "month"},
            [{"input": {"kind": "payment_create", "amount": 10}, "expect": "limit"}],
        )
        assert cap.status == "committed", cap
        rule_id = str(cap.result["rule_id"])
    fake.queue["request_send_money"] = [Answer(429, {})]  # the first try is turned back: retried
    sync_once(books, fake, HOURS[1])
    sync_once(books, fake, HOURS[3])
    sync_once(books, fake, HOURS[5])
    assert len(fake.sent("request_send_money")) == 2  # the 429, then the send
    with books.read() as c:
        assert tuple(
            c.execute("SELECT sum(amount), sum(count) FROM fin_rule_counters WHERE rule_id=?", (rule_id,)).fetchone()
        ) == (10_000, 1)
        status = dict(c.execute("SELECT id, status || ':' || coalesce(last_error, '') FROM fin_payments"))
        assert sorted(status.values())[0].startswith("awaiting_bank_approval")
        assert sorted(status.values())[1].startswith("canceled:Monthly cap"), status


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


def _update(fake, txn_id, event_id, version, **changes):
    fake.txns[txn_id] = {**fake.txns[txn_id], **changes}
    fake.events_list.append(
        {
            "id": event_id,
            "resourceType": "transaction",
            "resourceId": txn_id,
            "operationType": "update",
            "resourceVersion": version,
        }
    )


def _net(c):
    net: dict[str, int] = {}
    for code, amount in _lines(c):
        net[code] = net.get(code, 0) + amount
    return {k: v for k, v in net.items() if v}


def test_a_debit_re_dated_in_the_sweep_that_finds_its_payment_settles_on_a_live_entry(books):
    """Codex round 6 #1: the unknown payment's debit posted as an unknown spend; in the sweep that finds the payment,
    Mercury re-dates the debit (its correction reposts the row) and the recovery reposts it again. Each repost has its
    own source id, so the payment never settles on a reversed entry: the debit nets onto the payment's line."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _lost_send(books, fake)
    _debit(fake, "txn-lost", "req-9", "evt-lost")
    sync_once(books, fake, HOURS[2])  # not found yet: posts to 6900
    _update(fake, "txn-lost", "evt-lost-2", 2, postedAt="2026-10-17T10:00:00Z")
    fake.land({"recipientId": "rcp-1", "amount": 500.0, "externalMemo": f"tico:{key} Acme"}, "req-9", "approved")
    sync_once(books, fake, HOURS[3])  # re-dated, then found, one sweep
    with books.read() as c:
        assert str(c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0]) == "settled"
        assert _holds(c) == [(50_000, "settled")]
        entry = c.execute(
            "SELECT e.status, e.reverses_id FROM fin_feed_txns f JOIN fin_entries e ON e.id=f.entry_id "
            "WHERE f.provider_id='txn-lost'"
        ).fetchone()
        assert tuple(entry) == ("posted", None)
        assert _net(c) == {"1000": -50_000, "6100": 50_000}


def test_a_debit_returned_before_its_lost_payment_is_found_ends_the_payment(books):
    """Codex round 6 #4: the debit came back (returned) before the recovery found the payment: once found, the
    payment is returned and its hold released, never left submitted holding budget."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _lost_send(books, fake)
    _debit(fake, "txn-lost", "req-9", "evt-lost")
    sync_once(books, fake, HOURS[2])
    _update(fake, "txn-lost", "evt-lost-2", 2, status="reversed")
    sync_once(books, fake, HOURS[3])
    fake.land({"recipientId": "rcp-1", "amount": 500.0, "externalMemo": f"tico:{key} Acme"}, "req-9", "approved")
    sync_once(books, fake, HOURS[4])
    with books.read() as c:
        assert tuple(
            c.execute("SELECT status, provider_request_id FROM fin_payments WHERE id=?", (pid,)).fetchone()
        ) == ("returned", "req-9")
        assert _holds(c) == [(50_000, "released")]
        assert _net(c) == {}


def test_a_reconciled_debit_on_the_payments_line_under_another_vendor_still_moves_to_its_vendor(books):
    """Codex round 8 #1: the debit was categorized to the payment's line and tags but under the bank's counterparty,
    not the recipient's vendor, then reconciled. Found as the payment, its spend moves to the vendor (the hold on the
    vendor's budget is taken in by that move), so the vendor budget reads (500, 0, 500), never (0, 0, 1,000)."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        line = act(c, OWNER, "budget_create", {"name": "Software", "account_id": account(c, "6100"), "amount": 200_000})
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": "Acme",
                "account_id": account(c, "6100"),
                "vendor": "Acme Supplies",
                "amount": 100_000,
                "parent_id": line.result["budget_id"],
            },
        )
        assert made.status == "committed", made
        budget_id = str(made.result["budget_id"])
    pid, key = _lost_send(books, fake)
    with books.read() as c:
        rec = c.execute(
            "SELECT r.contact_id, r.name FROM fin_payments p JOIN fin_recipients r ON r.id=p.recipient_id WHERE p.id=?",
            (pid,),
        ).fetchone()
        assert str(rec[0] or rec[1]) == "Acme Supplies"
        assert c.execute("SELECT budget_id FROM fin_holds WHERE source='payment'").fetchone()[0] == budget_id

    def acme(c):
        s = FA.budget_state(c, budget_id, "2026-10-20T12:00:00.000000Z")
        return s.actual, s.held, s.remaining

    _debit(fake, "txn-lost", "req-9", "evt-lost", counterpartyName="ACME SUPPLY CO")
    sync_once(books, fake, HOURS[2])
    with books.transaction() as c:
        fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-lost'").fetchone()[0])
        done = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {"team": "eng"}})
        assert done.status == "committed", done
        _reconcile(c, "txn-lost")
        assert acme(c) == (0, 50_000, 50_000)
    fake.land({"recipientId": "rcp-1", "amount": 500.0, "externalMemo": f"tico:{key} Acme"}, "req-9", "approved")
    sync_once(books, fake, HOURS[3])
    with books.read() as c:
        assert str(c.execute("SELECT status FROM fin_payments WHERE id=?", (pid,)).fetchone()[0]) == "settled"
        assert acme(c) == (50_000, 0, 50_000)
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name LIKE 'finance.budget.%' AND subject=?", (budget_id,)
            ).fetchone()[0]
            == 0
        )


def test_a_reconciled_debit_found_as_a_lost_payment_moves_its_spend_to_the_payments_line(books):
    """Codex round 6 #4 and round 7: a 500.00 Software payment holds 500.00 on a 1,000.00 Software budget; its debit
    posted as an unknown spend (Other expenses) and was reconciled before the recovery found the payment. The bank
    line stays as reconciled; the spend moves to the payment's line in an entry that takes in the hold, so Software
    reads (500 spent, 0 held, 500 left), never (0, 0, 1,000). The categorize event stays. Grok round 8: found in
    November with October still open, the move is dated on the debit's own October day; and while the row stays
    reconciled the move can't be reversed by hand (that would free the budget)."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        made = act(c, OWNER, "budget_create", {"name": "Software", "account_id": account(c, "6100"), "amount": 100_000})
        budget_id = str(made.result["budget_id"])

    def software(c, at="2026-10-20T12:00:00.000000Z"):
        s = FA.budget_state(c, budget_id, at)
        return s.actual, s.held, s.remaining

    pid, key = _lost_send(books, fake)
    _debit(fake, "txn-lost", "req-9", "evt-lost")
    sync_once(books, fake, HOURS[2])
    with books.transaction() as c:
        fid = _reconcile(c, "txn-lost")
        bank = [x for x in _lines(c) if x[0] == "1000"]
        assert software(c) == (0, 50_000, 50_000)
    fake.land({"recipientId": "rcp-1", "amount": 500.0, "externalMemo": f"tico:{key} Acme"}, "req-9", "approved")
    sync_once(books, fake, "2026-11-02T13:30:00.000000Z")
    sync_once(books, fake, "2026-11-02T14:30:00.000000Z")
    with books.transaction() as c:
        assert tuple(c.execute("SELECT status, provider_txn_id FROM fin_payments WHERE id=?", (pid,)).fetchone()) == (
            "settled",
            fid,
        )
        assert _holds(c) == [(50_000, "settled")]
        assert software(c) == (50_000, 0, 50_000)
        assert software(c, "2026-11-20T12:00:00.000000Z") == (0, 0, 100_000)
        moved = c.execute(
            "SELECT id, entry_date FROM fin_entries WHERE source='bank' AND source_id=?", (f"{fid}:reclass",)
        ).fetchone()
        assert moved["entry_date"] == "2026-10-16"
        refused = act(c, OWNER, "journal", {"reverses": moved["id"]})
        assert refused.code == "conflict" and "reconciled" in refused.reason
        assert software(c) == (50_000, 0, 50_000)
        # Round 8 #2: the move and the hold never count together, so no warn or cutoff fired on the way.
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name LIKE 'finance.budget.%' AND subject=?", (budget_id,)
            ).fetchone()[0]
            == 0
        )
        assert [x for x in _lines(c) if x[0] == "1000"] == bank  # the reconciled bank line as it was
        assert _net(c) == {"1000": -50_000, "6100": 50_000}
        tagged = c.execute(
            "SELECT t.value FROM fin_line_tags t JOIN fin_lines l ON l.id=t.line_id JOIN fin_accounts a "
            "ON a.id=l.account_id WHERE a.code='6100' AND t.kind='team'"
        ).fetchall()
        assert [r[0] for r in tagged] == ["eng"]
        assert (
            c.execute(
                "SELECT count(*) FROM fin_events WHERE name='finance.feed.needs_category' AND "
                "payload LIKE '%found after it was reconciled%'"
            ).fetchone()[0]
            == 1
        )
    with books.transaction() as c:  # unreconciled and re-categorized: the move goes with the entry
        rec = str(c.execute("SELECT reconciliation_id FROM fin_feed_txns WHERE id=?", (fid,)).fetchone()[0])
        assert act(c, OWNER, "reconcile_undo", {"reconciliation_id": rec}).status == "committed"
        again = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100"), "tags": {"team": "eng"}})
        assert again.status == "committed", again
        assert _net(c) == {"1000": -50_000, "6100": 50_000}


def test_a_debit_carrying_a_lost_sends_key_is_the_payment_when_it_arrives(books):
    """PR review P1-a (the marker): a debit whose note carries the payment's tico:<key> is that payment as it
    arrives, before any request is found: it posts once on the payment's line."""
    fake = FakeMercury()
    connect(books, fake)
    pid, key = _lost_send(books, fake)
    _debit(fake, "txn-marked", "req-10", "evt-marked", note=f"tico:{key}")
    sync_once(books, fake, HOURS[2])
    with books.read() as c:
        assert tuple(
            c.execute("SELECT status, provider_request_id FROM fin_payments WHERE id=?", (pid,)).fetchone()
        ) == ("settled", "req-10")
        assert _holds(c) == [(50_000, "settled")] and _lines(c) == [("1000", -50_000), ("6100", 50_000)]


@pytest.fixture
def stale_vault(tmp_path_factory):
    """Another store in this process (an earlier app, a test) bound to a vault that is not set up."""
    from types import SimpleNamespace

    from backend.store import Store
    from backend.tests.helpers.api import api_settings

    other = Store(api_settings(tmp_path_factory.mktemp("other-app")))
    FA.bind_vault(other, SimpleNamespace(configured=False, cipher=None))
    return other


def test_payee_and_payment_actions_work_on_an_app_with_timers_off(stale_vault, api):  # noqa: F811
    """The app's store is bound to its own vault when the app is built, so an app with the scheduler off (a demo, this
    fixture) never seals bank details with a vault another store in the process was bound to."""
    store = api.app.state.store
    assert not api.app.state.store.settings.scheduler_enabled
    fake = FakeMercury()
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        open_views(c)
    connect(store, fake)
    added = post(api, "finance/actions", {"kind": "recipient_add", "payload": PAYEE})
    assert added["status"] == "committed", added
    with store.transaction() as c:
        assert _sealed_rows(c) == 1 and _plaintext_anywhere(c) == []
    sync_once(store, fake)
    with store.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        pay = {
            "recipient_id": added["result"]["recipient_id"],
            "money_account_id": _checking(c),
            "account_id": account(c, "6100"),
            "amount": 2_500,
        }
    paid = post(api, "finance/actions", {"kind": "payment_create", "payload": pay})
    assert paid["status"] == "committed", paid


def test_direct_send_to_a_paid_recipient_under_a_rule_skips_the_approval_queue(books):
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_settings", {"direct_send": True}).status == "committed"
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
        assert made.status == "committed"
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
    with books.transaction() as c:
        direct = act(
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
        assert direct.status == "committed"
        dpid = str(direct.result["payment_id"])
    sync_once(books, fake, HOURS[8])
    assert len(fake.sent("create_transaction")) == 1 and len(fake.sent("request_send_money")) == 1
    with books.read() as c:
        assert tuple(
            c.execute("SELECT mode, status, provider_request_id FROM fin_payments WHERE id=?", (dpid,)).fetchone()
        ) == ("direct", "submitted", "txn-direct-1")
    fake.txns["txn-direct-1"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-direct-1",
        "amount": -100.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "postedAt": "2026-10-16T12:00:00Z",
    }
    fake.events_list.append(
        {
            "id": "evt-direct",
            "resourceType": "transaction",
            "resourceId": "txn-direct-1",
            "operationType": "create",
            "resourceVersion": 1,
        }
    )
    sync_once(books, fake, HOURS[10])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (dpid,)).fetchone()[0] == "settled"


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


def _direct(books, rid, amount=10_000):
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": amount,
                "account_id": account(c, "6100"),
                "mode": "direct",
                "money_account_id": _checking(c),
            },
            at=HOURS[7],
        )
        assert made.status == "committed", made
        return str(made.result["payment_id"])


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


def test_a_direct_send_over_the_amount_its_rule_allows_is_refused(books):
    """§9: a rule allows direct sends only up to its amount limit. Over it is refused; at the limit it goes."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake, allow=False)
    with books.transaction() as c:
        _allow_direct(c, 50_000)
        over = act(
            c,
            OWNER,
            "payment_create",
            {
                "recipient_id": rid,
                "amount": 50_001,
                "account_id": account(c, "6100"),
                "mode": "direct",
                "money_account_id": _checking(c),
            },
            at=HOURS[7],
        )
        assert over.code == "denied" and "finance rule" in over.reason, (over.code, over.reason)
        assert c.execute("SELECT count(*) FROM fin_payments WHERE mode='direct'").fetchone()[0] == 0
    _direct(books, rid, amount=50_000)
    with books.read() as c:
        assert c.execute("SELECT count(*) FROM fin_payments WHERE mode='direct'").fetchone()[0] == 1


def test_a_queued_direct_send_whose_rule_is_removed_is_held_and_never_sent_direct(books):
    """§9: the rule that allowed a queued direct send is removed before it goes. It is held, not sent as a direct
    transaction and not moved to the approval queue quietly; the finance admin is told."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake, allow=False)
    with books.transaction() as c:
        rule = _allow_direct(c)
    dpid = _direct(books, rid)
    with books.transaction() as c:
        assert act(c, OWNER, "rule_disable", {"rule_id": rule}).status == "committed"
    sync_once(books, fake, HOURS[8])
    assert fake.sent("create_transaction") == []
    assert len(fake.sent("request_send_money")) == 1  # only the approval-queue payment paid before
    with books.read() as c:
        assert tuple(c.execute("SELECT mode, status FROM fin_payments WHERE id=?", (dpid,)).fetchone()) == (
            "direct",
            "queued",
        )


def test_turning_direct_send_off_before_a_queued_direct_payment_goes_sends_it_by_the_approval_queue(books):
    """Item 4: the company switch is read again at send. A direct payment queued while it was on goes to Mercury's
    approval queue once it is off, and is never sent as a direct transaction."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake)
    dpid = _direct(books, rid)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_settings", {"direct_send": False}).status == "committed"
    sync_once(books, fake, HOURS[8])
    assert fake.sent("create_transaction") == []
    assert len(fake.sent("request_send_money")) == 2
    with books.read() as c:
        mode, status = c.execute("SELECT mode, status FROM fin_payments WHERE id=?", (dpid,)).fetchone()
    assert mode == "approval_queue" and status not in ("failed", "canceled"), (mode, status)


def test_a_rule_on_direct_payments_added_after_queueing_cancels_the_send(books):
    """Codex P1: the send-time recheck builds the same facts as the create did, mode included, so a deny on direct
    payments added after the payment was queued cancels it, and no direct transaction is made."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_settings", {"direct_send": True}).status == "committed"
    dpid = _direct(books, rid)
    with books.transaction() as c:
        _rule(
            c,
            OWNER,
            "No direct pays",
            {"kind": "payment_create", "mode": "direct"},
            {"outcome": "deny"},
            [{"input": {"kind": "payment_create", "mode": "direct"}, "expect": "deny"}],
        )
    sync_once(books, fake, HOURS[8])
    assert fake.sent("create_transaction") == []
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (dpid,)).fetchone()[0] == "canceled"


def test_a_direct_payment_the_bank_cancels_with_no_request_id_fails_and_its_hold_is_released(books):
    """Item 8: a direct send has no request id, so its own Mercury transaction id ends it when the bank voids the row."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _paid_acme(books, fake)
    dpid = _direct(books, rid)
    sync_once(books, fake, HOURS[8])
    assert len(fake.sent("create_transaction")) == 1
    fake.txns["txn-direct-1"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-direct-1",
        "amount": -100.0,
        "kind": "outgoingPayment",
        "counterpartyName": "Acme Supplies",
        "status": "cancelled",
        "postedAt": "2026-10-16T12:00:00Z",
    }
    fake.events_list.append(
        {
            "id": "evt-direct-cancel",
            "resourceType": "transaction",
            "resourceId": "txn-direct-1",
            "operationType": "update",
            "resourceVersion": 2,
        }
    )
    sync_once(books, fake, HOURS[10])
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_payments WHERE id=?", (dpid,)).fetchone()[0] == "failed"
        assert (10_000, "released") in _holds(c)


def test_a_send_time_rule_on_who_asks_cancels_a_payment_someone_else_queued(books):
    """Ben queues a payment; the owner then adds a deny for payments by anyone but the owner. The send-time facts carry
    actor.owner as the request did, so the payment is canceled before Mercury sees it."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        body = {
            "recipient_id": rid,
            "account_id": account(c, "6100"),
            "tags": {"team": "eng"},
            "money_account_id": _checking(c),
        }
        queued = act(c, "human:ben", "payment_create", {**body, "amount": 5_000})
        assert queued.status == "committed", queued
        _rule(
            c,
            OWNER,
            "Only the owner pays",
            {"kind": "payment_create", "actor.owner": False},
            {"outcome": "deny"},
            [{"input": {"kind": "payment_create", "actor.owner": False}, "expect": "deny"}],
        )
    sync_once(books, fake, HOURS[1])
    assert fake.sent("request_send_money") == []
    with books.read() as c:
        status = c.execute("SELECT status || ':' || coalesce(last_error, '') FROM fin_payments").fetchone()[0]
        assert status.startswith("canceled:Only the owner pays"), status


def test_a_money_action_commits_synced_and_its_connection_goes_back_at_the_default(api, monkeypatch):
    """A finance action's commit is synchronous=FULL while the action writes (store.mutate durable), and the pooled
    connection it used goes back at the company's default afterwards."""
    store = api.app.state.store
    default = {"OFF": 0, "NORMAL": 1}[H.synchronous("NORMAL")]
    seen = []
    real_act = FA.act

    def watched(c, *args, **kwargs):
        seen.append(c.execute("PRAGMA synchronous").fetchone()[0])  # 0 OFF, 1 NORMAL, 2 FULL
        return real_act(c, *args, **kwargs)

    monkeypatch.setattr(FA, "act", watched)
    r = api.post(
        "/api/v2/finance/actions",
        json={"kind": "recipient_add", "payload": PAYEE},
        headers=headers("ben-test", "money-durable-1"),
    )
    assert r.status_code < 500, r.text
    assert seen == [2], seen  # the action ran fully synced
    with store.read() as c:
        assert c.execute("PRAGMA synchronous").fetchone()[0] == default
    assert store.pool and all(p.execute("PRAGMA synchronous").fetchone()[0] == default for p in store.pool)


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


def test_a_finance_action_in_a_plain_transaction_syncs_the_wal_once_after_commit(api, monkeypatch):
    """A rule, a books disconnect or a bills address change runs a Finance action in a transaction opened at the
    default synchronous; the action makes that commit reach the disk by fsyncing the WAL once, after the commit."""
    store = api.app.state.store
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        open_views(c)
    monkeypatch.setenv("TICO_SQLITE_SYNC", "normal")
    synced = []
    monkeypatch.setattr(H.os, "fsync", lambda fd: synced.append(fd))
    with store.transaction() as c:
        assert act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"}).status == "committed"
        assert act(c, OWNER, "right_grant", {"teammate": "human:cara", "right": "finance.pay"}).status == "committed"
        assert synced == []  # nothing before the commit
    assert len(synced) == 1
    with store.transaction() as c:
        c.execute("SELECT 1")
    assert len(synced) == 1  # a transaction with no Finance action: no sync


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


def test_the_finance_owner_pays_a_known_vendor_up_to_the_limit_on_its_own_and_asks_above_it(books):
    """Bots act by default: a $50 payment to a vendor already paid, inside budget, is made with nobody asked and sent
    once. Above $1,000 the bots' rule asks a finance admin; while the company-wide "Payments over $1,000" rule is on,
    the owner is the one asked (the higher approver wins)."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bot = _finance_owner_pays(c)
        body = {"recipient_id": rid, "account_id": account(c, "6100"), "money_account_id": _checking(c)}
        first = act(c, OWNER, "payment_create", {**body, "amount": 1_000})
        assert first.status == "committed", first
        c.execute("UPDATE fin_payments SET status='settled' WHERE id=?", (first.result["payment_id"],))  # known now
        paid = act(c, bot, "payment_create", {**body, "amount": 5_000})
        assert paid.status == "committed", paid
        at_limit = act(c, bot, "payment_create", {**body, "amount": 100_000}, dry_run=True)
        assert at_limit.status == "committed", at_limit
        over = act(c, bot, "payment_create", {**body, "amount": 100_001}, dry_run=True)
        assert (over.status, over.approver) == ("needs_approval", OWNER), over
        off = act(c, OWNER, "rule_disable", {"rule_id": "rule:payment-over-1000"})
        assert off.status == "committed", off
        over = act(c, bot, "payment_create", {**body, "amount": 100_001}, dry_run=True)
        assert (over.status, over.rule) == ("needs_approval", "rule:bot-payment"), over
    sync_once(books, fake, HOURS[1])
    sync_once(books, fake, HOURS[2])
    assert [b["amount"] for b in fake.sent("request_send_money")] == [50]


def test_the_owner_changes_only_the_bots_payment_limit_and_it_saves(books):
    """The seeded examples ($20 allows, $50,000 asks) sit far from any sensible limit: lowering it to $500 or raising it
    to $5,000 is one change to the amount, and the bots' payments follow it."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bot = _finance_owner_pays(c)
        body = {"recipient_id": rid, "account_id": account(c, "6100"), "money_account_id": _checking(c)}
        first = act(c, OWNER, "payment_create", {**body, "amount": 1_000})
        c.execute("UPDATE fin_payments SET status='settled' WHERE id=?", (first.result["payment_id"],))
        # The company-wide "Payments over $1,000" rule is off, so only the bots' limit is judged.
        assert act(c, OWNER, "rule_disable", {"rule_id": "rule:payment-over-1000"}).status == "committed"
        when = {"kind": "payment_create", "actor.kind": "bot"}
        for limit in (50_000, 500_000):
            done = act(
                c, OWNER, "rule_update", {"rule_id": "rule:bot-payment", "when": {**when, "amount": {"gt": limit}}}
            )
            assert done.status == "committed", (limit, done)
            under = act(c, bot, "payment_create", {**body, "amount": limit}, dry_run=True)
            over = act(c, bot, "payment_create", {**body, "amount": limit + 1}, dry_run=True)
            assert (under.status, over.status, over.rule) == ("committed", "needs_approval", "rule:bot-payment"), (
                limit,
                under,
                over,
            )


def test_a_bots_payment_to_a_new_recipient_still_asks_a_finance_admin(books):
    """The limit never covers a payee never paid before (or changed bank details): rule:new-recipient asks."""
    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        bot = _finance_owner_pays(c)
        body = {"recipient_id": rid, "account_id": account(c, "6100"), "money_account_id": _checking(c)}
        asked = act(c, bot, "payment_create", {**body, "amount": 5_000})
        assert (asked.status, asked.rule) == ("needs_approval", "rule:new-recipient"), asked
        assert c.execute("SELECT count(*) FROM fin_payments WHERE created_by=?", (bot,)).fetchone()[0] == 0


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
