"""Internal transfers (spec §5, §9): a payment_create with method "internal" moves money between two of the company's own
bank accounts through Mercury's transfer endpoint (backend/modules/finance/finance/transfers.py). Covers the payment gates (over $1,000
asks the owner; the new-recipient rule never applies), approval, posting that nets to zero on P&L and settles the
transfer, a leg that comes back canceled, an unknown or refused result never sent again, replay, and validation. The
fake Mercury stands in for the bank; synthetic fixtures."""

from backend import hubdb as H
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance.mercury import Answer
from backend.tests.helpers.finance_fixtures import (
    AT,
    MERCURY,
    OWNER,
    FakeMercury,
    act,
    books,
    connect,
    finance_template,
    store,
    sync_once,
)
from backend.tests.helpers.finance_oks import give

LATER = "2026-10-15T14:00:00.000000Z"
LATEST = "2026-10-15T20:00:00.000000Z"
POLL = "2026-10-15T20:30:00.000000Z"  # past the 15-minute poll after LATEST


def _accounts(store):
    """(money account id, Mercury account id, name) for each synced bank account, by name."""
    with store.read() as c:
        return [
            tuple(r)
            for r in c.execute(
                "SELECT id, provider_account_id, name FROM fin_money_accounts "
                "WHERE kind='bank' AND provider_account_id IS NOT NULL ORDER BY name"
            )
        ]


def _two(store, fake):
    connect(store, fake)
    sync_once(store, fake)
    found = _accounts(store)
    assert len(found) >= 2, found
    return found[0], found[1]


def _by_provider(store, provider_id):
    """(money account id, Mercury account id, name) for the synced account with this Mercury id."""
    with store.read() as c:
        return tuple(
            c.execute(
                "SELECT id, provider_account_id, name FROM fin_money_accounts WHERE provider_account_id=?",
                (provider_id,),
            ).fetchone()
        )


def _rows(store, sql, args=()):
    with store.read() as c:
        return c.execute(sql, args).fetchall()


def _leg(raw_id, account, amount, day="2026-10-15"):
    """One side of a move between two of the company's accounts, as Mercury's feed shows it."""
    return {
        **MERCURY["txn_bank_fee"],
        "id": raw_id,
        "accountId": account,
        "amount": amount,
        "kind": "internalTransfer",
        "createdAt": f"{day}T10:00:00Z",
        "postedAt": f"{day}T10:00:00Z",
        "counterpartyName": "Acme",
    }


def _arrive(fake, out_account, in_account, amount_dollars, day="2026-10-15"):
    """Both legs reach the feed after the bank worker's first backfill, as transaction events it reads on its next pass."""
    for raw_id, account, value in (("leg-out", out_account, -amount_dollars), ("leg-in", in_account, amount_dollars)):
        fake.txns[raw_id] = _leg(raw_id, account, value, day)
        fake.events_list.append(
            {
                "id": f"evt-{raw_id}",
                "resourceType": "transaction",
                "resourceId": raw_id,
                "operationType": "create",
                "resourceVersion": 1,
            }
        )


def _payload(src, dst, amount=25_000, memo="to savings"):
    return {"method": "internal", "from_account": src[0], "to_account": dst[0], "amount": amount, "memo": memo}


def _view(c, who):
    """Balance-sheet view of the company's bank accounts for `who`: the view a payment's money account line gets."""
    act(
        c,
        OWNER,
        "view_grant",
        {"subject_kind": "teammate", "subject": who, "what": "balance_sheet", "whose": "company"},
    )


def _ledger(store, money_id):
    """(ledger account id, code) that a bank account is mapped to."""
    with store.read() as c:
        return tuple(
            c.execute(
                "SELECT a.id, a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id WHERE m.id=?",
                (money_id,),
            ).fetchone()
        )


def _queued_by_ben(store, src, dst, amount=10_000):
    """Ben (with the pay right and the view) queues a move; returns its transfer id."""
    with store.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        _view(c, "human:ben")
        made = act(c, "human:ben", "payment_create", _payload(src, dst, amount))
        assert made.status == "committed", made
        return str(made.result["transfer_id"])


def _assert_canceled_unsent(store, fake):
    assert fake.sent("create_transfer") == []
    assert _rows(store, "SELECT status FROM fin_transfers")[0][0] == "canceled"
    assert _rows(store, "SELECT status FROM fin_outbox WHERE op='transfer_create'")[0][0] == "failed"
    assert _rows(store, "SELECT count(*) FROM tasks WHERE title LIKE 'Transfer of%was not sent'")[0][0] == 1


def test_an_internal_transfer_over_1000_asks_the_owner_then_goes_to_mercury_once(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        _view(c, "human:ben")
        asked = act(c, "human:ben", "payment_create", _payload(src, dst, amount=250_000))
        assert asked.status == "needs_approval" and asked.approver == OWNER and asked.approval_id, asked
        assert c.execute("SELECT count(*) FROM fin_transfers").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM fin_outbox WHERE op='transfer_create'").fetchone()[0] == 0
        give(c, OWNER, asked.approval_id)
        done = FA.approval_decided(c, asked.approval_id, AT)
        assert done is not None and done.status == "committed", done
    sync_once(books, fake)
    (body,) = fake.sent("create_transfer")
    assert body["sourceAccountId"] == src[1] and body["destinationAccountId"] == dst[1]
    assert body["amount"] == 2500 and str(body["idempotencyKey"]).startswith("transfer-")
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "submitted"


def test_an_internal_transfer_is_never_a_new_recipient_so_no_recipient_rule_asks_about_it(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        # A company rule that asks about every payee not paid before. The own account is known, so it does not match.
        strangers = act(
            c,
            OWNER,
            "rule_create",
            {
                "name": "Strangers ask",
                "when": {"kind": "payment_create", "recipient.known": {"not": True}},
                "outcome": {"outcome": "needs_approval", "who": "owner"},
                "examples": [
                    {"input": {"kind": "payment_create", "recipient.known": False}, "expect": "needs_approval"}
                ],
            },
        )
        assert strangers.status == "committed", strangers
        made = act(c, OWNER, "payment_create", _payload(src, dst, amount=25_000))
        assert made.status == "committed" and made.approval_id is None, made
    sync_once(books, fake)
    assert len(fake.sent("create_transfer")) == 1


def test_both_legs_posting_settle_the_transfer_as_one_entry_that_moves_no_pnl(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, amount=80_000)).status == "committed"
    sync_once(books, fake)  # sent; the legs are not in Mercury yet
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "submitted"
    _arrive(fake, src[1], dst[1], 800.0)
    sync_once(books, fake, LATER)
    legs = _rows(books, "SELECT status FROM fin_feed_txns WHERE provider_id IN ('leg-out', 'leg-in')")
    assert [r[0] for r in legs] == ["posted", "posted"]
    status, out_leg, in_leg, settled = _rows(
        books, "SELECT status, from_feed_id, to_feed_id, settled_at FROM fin_transfers"
    )[0]
    assert status == "posted" and settled is not None
    assert _rows(books, "SELECT provider_id FROM fin_feed_txns WHERE id=?", (out_leg,))[0][0] == "leg-out"
    assert _rows(books, "SELECT provider_id FROM fin_feed_txns WHERE id=?", (in_leg,))[0][0] == "leg-in"
    with books.read() as c:
        (entry_id,) = [r[0] for r in c.execute("SELECT id FROM fin_entries WHERE memo LIKE 'Transfer:%'")]
        lines = c.execute(
            "SELECT a.type, l.amount FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE l.entry_id=?",
            (entry_id,),
        ).fetchall()
        assert sorted(t for t, _ in lines) == ["asset", "asset"] and sum(a for _, a in lines) == 0
        # Nothing of the transfer lands on income or expense, so P&L does not move.
        pnl_moves = c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_accounts a "
            "ON a.id=l.account_id JOIN fin_entries e ON e.id=l.entry_id "
            "WHERE e.memo LIKE 'Transfer:%' AND a.type IN ('income', 'expense')"
        ).fetchone()[0]
        assert pnl_moves == 0


def test_legs_already_posted_when_the_transfer_is_recorded_settle_it_at_once(books):
    fake = FakeMercury()
    connect(books, fake)
    # The backfill reads /transactions once, at the first sync, so these legs are in Mercury before Finance reads.
    fake.txns["leg-out"] = _leg("leg-out", "acct-chk", -800.0)
    fake.txns["leg-in"] = _leg("leg-in", "acct-sav", 800.0)
    sync_once(books, fake)
    src, dst = _by_provider(books, "acct-chk"), _by_provider(books, "acct-sav")
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, amount=80_000)).status == "committed"
    sync_once(books, fake, LATER)
    assert len(fake.sent("create_transfer")) == 1
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "posted"
    assert (
        _rows(books, "SELECT count(*) FROM fin_transfers WHERE from_feed_id IS NOT NULL AND to_feed_id IS NOT NULL")[0][
            0
        ]
        == 1
    )


def test_a_leg_that_comes_back_canceled_sends_its_transfer_back_to_waiting(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, amount=80_000)).status == "committed"
    sync_once(books, fake)
    _arrive(fake, src[1], dst[1], 800.0)
    sync_once(books, fake, LATER)
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "posted"
    fake.txns["leg-out"] = {**fake.txns["leg-out"], "status": "cancelled"}
    fake.events_list.append(
        {
            "id": "evt-leg-out-2",
            "resourceType": "transaction",
            "resourceId": "leg-out",
            "operationType": "update",
            "resourceVersion": 2,
        }
    )
    sync_once(books, fake, LATEST)
    assert tuple(_rows(books, "SELECT status, from_feed_id, to_feed_id FROM fin_transfers")[0]) == (
        "submitted",
        None,
        None,
    )
    assert len(fake.sent("create_transfer")) == 1


def test_an_unknown_result_is_never_sent_again_and_a_person_is_asked_to_check(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    fake.queue["create_transfer"] = [Answer(None, {})]  # sent, but no answer came back
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000)).status == "committed"
    sync_once(books, fake)
    sync_once(books, fake, LATER)
    sync_once(books, fake, LATEST)
    assert len(fake.sent("create_transfer")) == 1
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "unknown"
    assert _rows(books, "SELECT status FROM fin_outbox WHERE op='transfer_create'")[0][0] == "failed"
    assert _rows(books, "SELECT count(*) FROM tasks WHERE title LIKE 'Check Mercury for transfer%'")[0][0] == 1
    # Its legs turn up after all: that settles it, and still nothing is sent again.
    _arrive(fake, src[1], dst[1], 100.0)
    sync_once(books, fake, POLL)
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "posted"
    assert len(fake.sent("create_transfer")) == 1


def test_a_refused_transfer_is_failed_not_sent_again_and_reported(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    fake.queue["create_transfer"] = [Answer(422, {"message": "insufficient funds"})]
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000)).status == "committed"
    sync_once(books, fake)
    sync_once(books, fake, LATER)
    assert len(fake.sent("create_transfer")) == 1
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "failed"
    assert _rows(books, "SELECT count(*) FROM tasks WHERE title LIKE 'Mercury refused transfer%'")[0][0] == 1


def test_a_replayed_transfer_is_the_same_transfer_and_goes_to_mercury_once(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        first = act(c, OWNER, "payment_create", _payload(src, dst, 10_000), key="move-1")
        again = act(c, OWNER, "payment_create", _payload(src, dst, 10_000), key="move-1")
    assert first.status == "committed" and again.action_id == first.action_id and again.replayed
    assert len(_rows(books, "SELECT id FROM fin_transfers")) == 1
    assert len(_rows(books, "SELECT id FROM fin_outbox WHERE op='transfer_create'")) == 1
    sync_once(books, fake)
    sync_once(books, fake, LATER)
    assert len(fake.sent("create_transfer")) == 1


def test_a_transfer_is_claimed_in_a_fully_synced_commit_before_mercury_is_called(books, monkeypatch):
    from backend.modules.finance.finance import sync

    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        made = act(c, OWNER, "payment_create", _payload(src, dst, 10_000), key="move-durable")
    assert made.status == "committed", made
    seen = []
    claim = sync.SK.outbox_claim

    def watched(c, outbox_id, now):
        seen.append(c.execute("PRAGMA synchronous").fetchone()[0])  # inside the claim's own transaction
        return claim(c, outbox_id, now)

    monkeypatch.setattr(sync.SK, "outbox_claim", watched)
    sync_once(books, fake)
    assert seen and set(seen) == {2}  # FULL: the claim is on disk before the call goes out
    assert len(fake.sent("create_transfer")) == 1
    assert books.pool and all(
        p.execute("PRAGMA synchronous").fetchone()[0] != 2 for p in books.pool
    )  # back at the default


# fin_transfers as migration 73 first wrote it: before the columns added since, and the posted and canceled statuses


def _limit_per_month(books, rule_id_out: list[str] | None = None) -> str:
    with books.transaction() as c:
        rule_id = str(
            act(
                c,
                OWNER,
                "rule_create",
                {
                    "name": "Moves per month",
                    "when": {"kind": "payment_create", "method": "internal"},
                    "outcome": {"outcome": "limit", "limit": 50_000, "per": "month"},
                    "examples": [
                        {"input": {"kind": "payment_create", "method": "internal", "amount": 10}, "expect": "limit"}
                    ],
                },
            ).result["rule_id"]
        )
    return rule_id


def _reserved(books, rule_id: str) -> tuple[int, int]:
    with books.read() as c:
        return tuple(
            c.execute(
                "SELECT coalesce(sum(amount),0), coalesce(sum(count),0) FROM fin_rule_counters WHERE rule_id=?",
                (rule_id,),
            ).fetchone()
        )


def test_a_transfer_canceled_after_a_429_gives_back_the_limit_its_claim_reserved(books):
    """Mercury answered 429 after the send claim reserved a monthly limit, so the transfer stays queued to go again.
    Canceling it takes the limit back: the counter holds only what went."""
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000, "held")).status == "committed"
    rule_id = _limit_per_month(books)
    fake.queue["create_transfer"] = [Answer(429, {"message": "slow down"})]
    sync_once(books, fake)
    assert _reserved(books, rule_id) == (10_000, 1)
    with books.transaction() as c:
        tid = str(c.execute("SELECT id FROM fin_transfers").fetchone()[0])
        assert act(c, OWNER, "payment_cancel", {"transfer_id": tid}).status == "committed"
    assert _reserved(books, rule_id) == (0, 0)
    assert tuple(_rows(books, "SELECT status, counted FROM fin_transfers")[0]) == ("canceled", "[]")


def test_a_transfer_needs_both_accounts_in_the_requesters_view_and_names_neither_otherwise(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    src_ledger, _ = _ledger(books, src[0])
    with books.transaction() as c:
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.pay"})
        nothing = act(c, "human:ben", "payment_create", _payload(src, dst, 10_000))
        assert nothing.code == "denied" and nothing.status != "committed", nothing
        # The checking account alone is not enough: both accounts must be in the view, and the refusal names neither.
        act(
            c,
            OWNER,
            "view_grant",
            {
                "subject_kind": "teammate",
                "subject": "human:ben",
                "what": "bs_lines",
                "whose": "company",
                "account_ids": [src_ledger],
            },
        )
        one = act(c, "human:ben", "payment_create", _payload(src, dst, 10_000))
        assert one.code == "denied" and one.status != "committed", one
        for name in (src[2], dst[2]):
            assert name not in nothing.reason and name not in one.reason
        assert c.execute("SELECT count(*) FROM fin_transfers").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM fin_outbox WHERE op='transfer_create'").fetchone()[0] == 0


def test_a_deny_rule_added_after_a_transfer_is_queued_cancels_it_before_it_goes(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    _queued_by_ben(books, src, dst)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "rule_create",
            {
                "name": "No bank moves",
                "when": {"kind": "payment_create", "method": "internal"},
                "outcome": {"outcome": "deny"},
                "examples": [{"input": {"kind": "payment_create", "method": "internal"}, "expect": "deny"}],
            },
        )
        assert made.status == "committed", made
    sync_once(books, fake)
    _assert_canceled_unsent(books, fake)


def test_a_queued_transfer_is_canceled_before_its_call_is_claimed_and_then_cannot_be_canceled_again(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        tid = str(act(c, OWNER, "payment_create", _payload(src, dst, 10_000)).result["transfer_id"])
        cancel = act(c, OWNER, "payment_cancel", {"transfer_id": tid})
        assert cancel.status == "committed", cancel
        again = act(c, OWNER, "payment_cancel", {"transfer_id": tid})
        assert again.code == "conflict", again
    sync_once(books, fake)
    sync_once(books, fake, LATER)
    assert fake.sent("create_transfer") == []
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "canceled"
    assert _rows(books, "SELECT status FROM fin_outbox WHERE op='transfer_create'")[0][0] == "failed"


def test_a_transfer_already_sent_or_whose_call_is_claimed_cannot_be_canceled(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        tid = str(act(c, OWNER, "payment_create", _payload(src, dst, 10_000)).result["transfer_id"])
    sync_once(books, fake)
    with books.transaction() as c:
        sent = act(c, OWNER, "payment_cancel", {"transfer_id": tid})
        assert sent.code == "conflict" and "Mercury" in sent.reason, sent
    with books.transaction() as c:
        claimed_id = str(act(c, OWNER, "payment_create", _payload(src, dst, 20_000)).result["transfer_id"])
        c.execute(
            "UPDATE fin_outbox SET claimed_at=? WHERE op='transfer_create' AND payload LIKE ?", (AT, f"%{claimed_id}%")
        )
        held = act(c, OWNER, "payment_cancel", {"transfer_id": claimed_id})
        assert held.code == "conflict" and "Mercury" in held.reason, held
    assert len(fake.sent("create_transfer")) == 1


def test_when_mercury_returns_a_transfer_id_its_legs_settle_that_transfer_not_an_older_one(books):
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        first = str(act(c, OWNER, "payment_create", _payload(src, dst, 80_000)).result["transfer_id"])
    sync_once(books, fake)  # sent as xfer-1
    with books.transaction() as c:
        second = str(act(c, OWNER, "payment_create", _payload(src, dst, 80_000), at=LATER).result["transfer_id"])
    sync_once(books, fake, LATER)  # sent as xfer-2, the newer one
    # The out leg is Mercury's transaction for the newer transfer, so its id is that transfer's provider id. (A leg
    # carrying a request id is a payment's, and is never paired as a transfer leg.)
    for raw_id, account, value in (("xfer-2", src[1], -800.0), ("leg-in", dst[1], 800.0)):
        fake.txns[raw_id] = _leg(raw_id, account, value)
        fake.events_list.append(
            {
                "id": f"evt-{raw_id}",
                "resourceType": "transaction",
                "resourceId": raw_id,
                "operationType": "create",
                "resourceVersion": 1,
            }
        )
    sync_once(books, fake, POLL)
    rows = dict(_rows(books, "SELECT id, status FROM fin_transfers"))
    assert rows[second] == "posted" and rows[first] == "submitted", rows


def _assert_private_to_owner(store, title):
    """The one Needs-you task with this title is private: the owner (its assignee) reads it, a teammate outside Finance
    does not."""
    with store.read() as c:
        (task_id,) = [r[0] for r in c.execute("SELECT id FROM tasks WHERE title LIKE ?", (title,)).fetchall()]
        row = H.task(c, task_id)
        assert row["private"] == 1, dict(row)
        assert H.task_private_readable(c, OWNER, row)
        assert not H.task_private_readable(c, "human:gus", row)


def test_a_limit_added_after_transfers_were_queued_is_reserved_at_send_once(books):
    """Two $100 moves are queued; a $100 a day limit is added before they go. The first fits and reserves the counter
    at its send claim; the second is over it and is canceled, never sent."""
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000, "first")).status == "committed"
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000, "second")).status == "committed"
        cap = act(
            c,
            OWNER,
            "rule_create",
            {
                "name": "Moves per day",
                "when": {"kind": "payment_create", "method": "internal"},
                "outcome": {"outcome": "limit", "limit": 10_000, "per": "day"},
                "examples": [
                    {"input": {"kind": "payment_create", "method": "internal", "amount": 10}, "expect": "limit"}
                ],
            },
        )
        assert cap.status == "committed", cap
        rule_id = str(cap.result["rule_id"])
    sync_once(books, fake)
    assert len(fake.sent("create_transfer")) == 1
    with books.read() as c:
        assert tuple(
            c.execute("SELECT sum(amount), sum(count) FROM fin_rule_counters WHERE rule_id=?", (rule_id,)).fetchone()
        ) == (10_000, 1)
        assert sorted(r[0] for r in c.execute("SELECT status FROM fin_transfers")) == ["canceled", "submitted"]


def test_a_refused_transfer_gives_back_the_limit_it_reserved(books):
    """A transfer that reserved a monthly limit at its send claim, then was refused by Mercury, takes it back: only the
    transfer that went is counted."""
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000, "refused")).status == "committed"
        assert act(c, OWNER, "payment_create", _payload(src, dst, 20_000, "sent")).status == "committed"
        rule_id = str(
            act(
                c,
                OWNER,
                "rule_create",
                {
                    "name": "Moves per month",
                    "when": {"kind": "payment_create", "method": "internal"},
                    "outcome": {"outcome": "limit", "limit": 50_000, "per": "month"},
                    "examples": [
                        {"input": {"kind": "payment_create", "method": "internal", "amount": 10}, "expect": "limit"}
                    ],
                },
            ).result["rule_id"]
        )
    fake.queue["create_transfer"] = [Answer(422, {"message": "insufficient funds"})]
    sync_once(books, fake)
    with books.read() as c:
        (sent_amount,) = c.execute("SELECT amount FROM fin_transfers WHERE status='submitted'").fetchone()
        assert c.execute("SELECT count(*) FROM fin_transfers WHERE status='failed'").fetchone()[0] == 1
        assert tuple(
            c.execute("SELECT sum(amount), sum(count) FROM fin_rule_counters WHERE rule_id=?", (rule_id,)).fetchone()
        ) == (sent_amount, 1)


def test_a_waiting_transfer_notice_is_private_to_the_one_who_must_act(books):
    """A rule that asks the owner about the checking account, added after Ben queued a $100 move: the waiting Needs-you
    names the amount, so it is private to the owner."""
    fake = FakeMercury()
    src, dst = _two(books, fake)
    _, src_code = _ledger(books, src[0])
    _queued_by_ben(books, src, dst)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "rule_create",
            {
                "name": "Checking asks",
                "when": {"kind": "payment_create", "accounts": src_code},
                "outcome": {"outcome": "needs_approval", "who": "owner"},
                "examples": [{"input": {"kind": "payment_create", "accounts": [src_code]}, "expect": "needs_approval"}],
            },
        )
        assert made.status == "committed", made
    sync_once(books, fake)
    assert fake.sent("create_transfer") == []
    _assert_private_to_owner(books, "Transfer of 100.00 is waiting%")


def test_a_transfer_cut_off_mid_call_is_found_by_its_note_key_and_takes_mercurys_created_time(books):
    """Mercury took the transfer and the answer was lost: it is unknown and never sent again. Its out-leg carries the
    transfer's key in its note, so it is found in Mercury's transactions, and the created time Mercury gave it is the
    submit day the legs post in (the claim time stands only until Mercury returns it)."""
    fake = FakeMercury()
    src, dst = _two(books, fake)
    fake.queue["create_transfer"] = [Answer(None, {})]  # sent, but no answer came back
    with books.transaction() as c:
        assert act(c, OWNER, "payment_create", _payload(src, dst, 80_000)).status == "committed"
    sync_once(books, fake, "2026-10-15T23:58:00.000000Z")
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "unknown"
    (sent,) = fake.sent("create_transfer")
    assert str(sent["note"]).startswith("tico:")  # the key travels in the note, as payments' do
    fake.txns["leg-out"] = {
        **_leg("leg-out", src[1], -800.0, "2026-10-16"),
        "note": sent["note"],
        "createdAt": "2026-10-16T00:04:00Z",
    }  # Mercury's own submit time, after midnight
    sync_once(books, fake, "2026-10-16T09:00:00.000000Z")
    assert tuple(_rows(books, "SELECT status, provider_txn_id, submitted_at FROM fin_transfers")[0]) == (
        "submitted",
        "leg-out",
        "2026-10-16T00:04:00.000000Z",
    )
    _arrive(fake, src[1], dst[1], 800.0, day="2026-10-16")
    sync_once(books, fake, "2026-10-16T09:30:00.000000Z")
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "posted"
    assert len(fake.sent("create_transfer")) == 1


def test_the_transfers_read_lists_moves_between_accounts_the_viewer_sees_both_of_newest_first(books):
    from backend.modules.finance.finance import reads as FR

    fake = FakeMercury()
    src, dst = _two(books, fake)
    tid = _queued_by_ben(books, src, dst)
    src_ledger, _ = _ledger(books, src[0])
    with books.transaction() as c:
        mine = FR.transfers(c, "human:ben")
        (row,) = mine["transfers"]
        assert (
            row["id"] == tid and row["status"] == "queued" and row["amount"] == 10_000 and mine["next_cursor"] is None
        )
        assert (row["from"]["id"], row["to"]["id"]) == (src[0], dst[0]) and row["created_by"] == "human:ben"
        assert FR.transfers(c, OWNER)["transfers"][0]["id"] == tid
        # One of the two accounts is not enough to see the move.
        act(
            c,
            OWNER,
            "view_grant",
            {
                "subject_kind": "teammate",
                "subject": "human:cara",
                "what": "bs_lines",
                "whose": "company",
                "account_ids": [src_ledger],
            },
        )
        assert FR.transfers(c, "human:cara")["transfers"] == []
        act(c, "human:ben", "payment_cancel", {"transfer_id": tid})
        assert FR.transfers(c, "human:ben")["transfers"][0]["status"] == "canceled"


def test_a_409_transfer_response_is_unknown_and_keeps_spend_limit_counters(books):
    """HTTP 409 Conflict on Mercury transfer_create may mean the transfer already landed: mark it unknown,
    preserve spend limit counters, ask a finance admin to check Mercury, and never send it again."""
    fake = FakeMercury()
    src, dst = _two(books, fake)
    with books.transaction() as c:
        rule_id = str(
            act(
                c,
                OWNER,
                "rule_create",
                {
                    "name": "Moves per month",
                    "when": {"kind": "payment_create", "method": "internal"},
                    "outcome": {"outcome": "limit", "limit": 50_000, "per": "month"},
                    "examples": [
                        {"input": {"kind": "payment_create", "method": "internal", "amount": 10}, "expect": "limit"}
                    ],
                },
            ).result["rule_id"]
        )
        assert act(c, OWNER, "payment_create", _payload(src, dst, 10_000)).status == "committed"
    fake.queue["create_transfer"] = [Answer(409, {"message": "duplicate idempotency key"})]
    sync_once(books, fake)
    sync_once(books, fake, LATER)
    assert len(fake.sent("create_transfer")) == 1
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_transfers").fetchone()[0] == "unknown"
        assert c.execute("SELECT status FROM fin_outbox WHERE op='transfer_create'").fetchone()[0] == "failed"
        assert c.execute("SELECT count(*) FROM tasks WHERE title LIKE 'Check Mercury for transfer%'").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM tasks WHERE title LIKE 'Mercury refused transfer%'").fetchone()[0] == 0
        assert tuple(
            c.execute("SELECT sum(amount), sum(count) FROM fin_rule_counters WHERE rule_id=?", (rule_id,)).fetchone()
        ) == (10_000, 1)
    # If its legs arrive later, the unknown transfer settles to posted without resending.
    _arrive(fake, src[1], dst[1], 100.0)
    sync_once(books, fake, POLL)
    assert _rows(books, "SELECT status FROM fin_transfers")[0][0] == "posted"
    assert len(fake.sent("create_transfer")) == 1
