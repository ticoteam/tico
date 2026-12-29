"""Finance's bank feed against Mercury's recorded answers and a fake Mercury: the adapter (Retry-After, the IP hint,
last 4 only), signatures (a wrong one refused, a replay kept once), connecting (bank assets, IO a liability, payments
only with another approver), a card authorization held and then settled in place and posted once, the IO bill clearing
the card liability, and reconciliation's difference, lock and undo. Migration 65 is in test_finance_ledger."""

import http.client
import http.server
import io
import json
import threading
import time


from backend import trigger_presets as P
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import sync
from backend.modules.finance.finance.core import feeds as F
from backend.modules.finance.finance.mercury import Answer, Mercury, error_text
from backend.tests.helpers.api import post  # noqa: F401
from backend.tests.helpers.triggers import hook
from backend.tests.helpers.finance_fixtures import (
    AT,
    MERCURY,
    OWNER,
    FakeMercury,
    account,
    act,
    books,
    close_month,
    connect,
    finance_template,
    reopen_rows,
    store,
    sync_once,
)
from backend.tests.helpers.finance_banking import LATER, _arrives, _card_for_eve, _card_holds, _card_use, _txn
from backend.tests.helpers.finance_banking import _txn as _card_txn
from backend.tests.helpers.finance_payments import _checking as _pay_checking
from decimal import Decimal
from backend.modules.finance.finance.mercury import dollars
import httpx

NEXT_DAY = "2026-10-16T12:30:00.000000Z"


def test_the_adapter_never_follows_a_redirect_so_the_token_stays_with_its_host():
    """A 302 to another host is the answer: a failure, never followed, so the Authorization header goes nowhere else."""
    elsewhere: list[tuple[str, str | None]] = []

    class Other(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            elsewhere.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

        def log_message(self, *args: object) -> None:
            pass

    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)
    target = f"http://localhost:{other.server_address[1]}/stolen"

    class Moves(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args: object) -> None:
            pass

    moves = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moves)
    for server in (other, moves):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        m = Mercury("tok-acme", base=f"http://127.0.0.1:{moves.server_address[1]}/api/v1")
        read = m.accounts()
        wrote = m.create_recipient({"name": "Acme Supplies"})
        assert (read.status, read.ok, wrote.status, wrote.ok) == (302, False, 302, False)
        assert "redirect" in error_text(wrote, write=True)
        assert elsewhere == []
    finally:
        for server in (other, moves):
            server.shutdown()
            server.server_close()


def test_signatures_amount_signs_and_statement_signs():
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    now = 1_792_000_000
    header = F.sign(body, "whsec-acme", now)
    ok, _ = P.verify("mercury", {"mercury-signature": header}, body, "whsec-acme", now)
    assert ok and P.body_id("mercury", body) == "evt-0002"
    assert not P.verify("mercury", {"mercury-signature": F.sign(body, "whsec-x", now)}, body, "whsec-acme", now)[0]
    assert not P.verify("mercury", {}, body, "whsec-acme", now)[0]
    pending = F.mercury_txn(MERCURY["txn_card_pending"])
    assert pending.amount == -4_250 and pending.pending and pending.txn_date == "2026-10-14"
    assert F.mercury_txn(MERCURY["txn_deposit"]).amount == 50_000
    # Mercury documents both signs for IO statements: either way, what is owed comes out positive.
    assert F.credit_owed(MERCURY["credit_statement_old"]) == (10_000, 125_025)
    assert F.credit_owed(MERCURY["credit_statement_new"]) == (10_000, 125_025)


def test_a_mercury_webhook_reaches_finance_once_and_a_wrong_signature_is_refused(api):
    store = api.app.state.store
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
    made = post(api, "triggers", {"name": "Mercury"})["trigger"]
    secret = "whsec_acme_0123456789abcdef"
    assert (
        post(api, "triggers/mercury/signing", {"preset": "mercury", "secret": secret})["trigger"]["preset"] == "mercury"
    )
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    now = int(time.time())
    assert hook(api, made["url"], body, {"Mercury-Signature": F.sign(body, "whsec_other", now)}).status_code == 401
    assert hook(api, made["url"], body, {}).status_code == 401
    first = hook(api, made["url"], body, {"Mercury-Signature": F.sign(body, secret, now)})
    assert first.status_code == 202 and first.json()["delivery"] == "evt-0002"
    assert hook(api, made["url"], body, {"Mercury-Signature": F.sign(body, secret, now + 1)}).status_code == 200
    with store.read() as c:
        assert [tuple(r) for r in c.execute("SELECT provider_event_id FROM fin_inbox")] == [("evt-0002",)]
        assert c.execute("SELECT count(*) FROM tasks WHERE title LIKE '%Mercury%'").fetchone()[0] == 0


def _entries(c, source):
    return c.execute("SELECT count(*) FROM fin_entries WHERE source=?", (source,)).fetchone()[0]


def test_an_authorization_holds_settles_in_place_posts_once_and_the_io_bill_clears_it(books):
    fake = FakeMercury()
    fake.balances["credit-io"] = 0  # nothing owed before: no opening balance on the IO line
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)
    assert sync_once(books, fake) == "ok"  # first sync: the card is made at Mercury
    assert fake.sent("create_card") == [("user-eve", 20_000)]
    with books.read() as c:
        card = c.execute(
            "SELECT provider_card_id, last4, provider_limit FROM fin_cards WHERE id=?", (card_id,)
        ).fetchone()
        assert tuple(card) == ("card-eve", "4242", 20_000)  # the provider limit is the allocation
    _arrives(fake, MERCURY["txn_card_pending"], 1, "evt-0001")
    sync_once(books, fake, LATER)
    with books.read() as c:
        row = c.execute("SELECT pending, entry_id, card_id FROM fin_feed_txns").fetchone()
        assert tuple(row) == (1, None, card_id)
        assert _card_holds(c) == [(4_250, "held")]  # an authorization is a hold, not spend
    # Mercury posts it for a little more: a webhook delivery (deduped on its event id) brings version 2.
    fake.txns["txn-card-1"] = dict(MERCURY["txn_card_posted"])
    fake.balances["credit-io"] = -45.0  # the owed balance moves with the spend (owed negative)
    with books.transaction() as c:
        assert sync.delivery(c, None, MERCURY["event_txn_updated"], LATER) is True
        assert sync.delivery(c, None, MERCURY["event_txn_updated"], LATER) is False  # a replay is kept once
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        rows = c.execute("SELECT pending, amount, status, entry_id FROM fin_feed_txns").fetchall()
        assert len(rows) == 1 and tuple(rows[0][:3]) == (0, -4_500, "posted")
        assert _entries(c, "card") == 1
        assert _card_holds(c) == [(4_250, "settled")]  # the settlement absorbed the hold
        assert FA.budget_state(c, budget_id, LATER).actual == 4_500
        lines = {
            r[0]: r[1]
            for r in c.execute(
                "SELECT a.code, l.amount FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE l.entry_id=?",
                (rows[0][3],),
            )
        }
        assert lines == {"6100": 4_500, "2101": -4_500}
        sheet = FR.balance_sheet(c, OWNER, at=LATER)
        assert next(r for r in sheet["liabilities"] if r["code"] == "2101")["balance"] == 4_500
    # The same version again, from the Events API catch-up, changes nothing.
    fake.events_list.append(dict(MERCURY["event_txn_updated"]))
    sync_once(books, fake, NEXT_DAY)
    # The IO bill: checking pays the card; both sides become one transfer and the liability is cleared.
    _arrives(fake, MERCURY["txn_card_bill_bank"], 1, "evt-bill-bank")
    _arrives(fake, MERCURY["txn_card_bill_io"], 1, "evt-bill-io")
    fake.balances["acct-chk"] = 125_205.5  # both balances move with the bill: checking pays 45.00, IO clears
    fake.balances["credit-io"] = 0
    sync_once(books, fake, "2026-10-17T12:30:00.000000Z")
    with books.read() as c:
        assert _entries(c, "card") == 1
        sheet = FR.balance_sheet(c, OWNER, at="2026-10-17T12:30:00.000000Z")
        assert next(r for r in sheet["liabilities"] if r["code"] == "2101")["balance"] == 0
        bill = c.execute(
            "SELECT count(DISTINCT entry_id), min(status) FROM fin_feed_txns WHERE provider_id LIKE 'txn-bill-%'"
        ).fetchone()
        assert tuple(bill) == (1, "posted")


def test_a_hold_made_while_pending_is_released_when_its_covered_row_settles(books):
    """A card authorization holds while its row is pending. If the row's month then takes raw totals, the settled row
    is covered history (§4.1) and posts nothing, so its hold is released with it rather than left against the budget."""
    fake = FakeMercury()
    connect(books, fake)
    _card_for_eve(books, fake)
    sync_once(books, fake)
    # Dated in March: an opening balance made today (October) would itself block an October import (source sync).
    pending = {**MERCURY["txn_card_pending"], "createdAt": "2026-03-14T18:01:02Z"}
    settled = {**MERCURY["txn_card_posted"], "createdAt": "2026-03-14T18:01:02Z", "postedAt": "2026-03-15T09:00:00Z"}
    _arrives(fake, pending, 1, "evt-0001")
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert _card_holds(c) == [(4_250, "held")]
    march = "month,line,amount,team\n2026-03,Software subscriptions,1000,web\n"
    with books.transaction() as c:
        imported = act(
            c,
            OWNER,
            "import_raw_totals",
            {"csv": march, "basis": "cash", "mapping": {"Software subscriptions": "6100"}},
        )
        assert imported.status == "committed", imported.reason
    _arrives(fake, settled, 2, "evt-0002")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _card_holds(c) == [(4_250, "released")]
        assert tuple(c.execute("SELECT status, hold_id, entry_id FROM fin_feed_txns").fetchone()) == (
            "covered",
            None,
            None,
        )
        assert _entries(c, "card") == 0


def test_reconciliation_difference_lock_and_undo(books):
    fake = FakeMercury()
    fake.balances["acct-chk"] = 485.0  # the fee and the deposit are all checking ever held
    connect(books, fake)
    for key in ("txn_bank_fee", "txn_deposit"):
        fake.txns[str(MERCURY[key]["id"])] = dict(MERCURY[key])
    sync_once(books, fake)
    with books.transaction() as c:
        bank = str(
            c.execute(
                "SELECT m.id FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id WHERE a.code='1000'"
            ).fetchone()[0]
        )
        fee, dep = (
            str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id=?", (p,)).fetchone()[0])
            for p in ("txn-fee", "txn-dep")
        )
        posted = act(c, OWNER, "categorize", {"feed_id": dep, "account_id": account(c, "4000")})
        assert posted.status == "committed", posted
        off = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": bank, "statement_end": "2026-10-14", "statement_balance": 40_000},
        )
        assert (
            off.status == "committed" and off.result["status"] == "open" and off.result["difference"] == 40_000 - 48_500
        )
        assert c.execute("SELECT count(*) FROM fin_feed_txns WHERE reconciliation_id IS NOT NULL").fetchone()[0] == 0
    with books.transaction() as c:
        c.execute("DELETE FROM fin_reconciliations")
        done = act(
            c,
            OWNER,
            "reconcile",
            {
                "money_account_id": bank,
                "statement_end": "2026-10-14",
                "statement_balance": 48_500,
                "cleared": [fee, dep],
            },
        )
        assert done.result == {**done.result, "status": "done", "difference": 0, "cleared": 2}
        moved = act(
            c,
            OWNER,
            "categorize",
            {
                "feed_id": dep,
                "account_id": account(c, "4900")
                if c.execute("SELECT 1 FROM fin_accounts WHERE code='4900'").fetchone()
                else account(c, "6900"),
            },
        )
        assert moved.code == "conflict" and "reconciled" in moved.reason
        entry = str(c.execute("SELECT entry_id FROM fin_feed_txns WHERE id=?", (fee,)).fetchone()[0])
        assert act(c, OWNER, "journal", {"reverses": entry}).status != "committed"
        again = act(
            c, OWNER, "reconcile", {"money_account_id": bank, "statement_end": "2026-10-13", "statement_balance": 0}
        )
        assert again.code == "conflict"
        listed = FR.reconciliations(c, OWNER, at=AT)
        assert listed["locked_through"][bank] == "2026-10-14"
        assert FR.reconciliations(c, "bot:coder", at=AT)["reconciliations"] == []
        undone = act(c, OWNER, "reconcile_undo", {"reconciliation_id": done.result["reconciliation_id"]})
        assert undone.status == "committed"
        assert act(c, OWNER, "categorize", {"feed_id": dep, "account_id": account(c, "6900")}).status == "committed"


def test_a_rehearsal_copy_calls_nothing(books):
    fake = FakeMercury()
    connect(books, fake)
    assert sync_once(books, fake, rehearsal=True) == "withheld" and fake.calls == [
        ("accounts", None),
        ("credit", None),
        ("users", None),
    ]  # only the probe connect() made
    assert Answer(None, {}).ok is False


def _row(c, provider_id):
    return c.execute("SELECT status, entry_id FROM fin_feed_txns WHERE provider_id=?", (provider_id,)).fetchone()


def _codes(c, entry_id):
    return sorted(
        (str(r[0]), int(r[1]))
        for r in c.execute(
            "SELECT a.code, l.amount FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE l.entry_id=?",
            (entry_id,),
        )
    )


def test_a_bank_payment_to_the_io_card_program_is_a_transfer_whichever_side_comes_first(books):
    """Mercury IO's autopay is a plain row on the bank and on the card program: the pair posts one transfer (Dr the
    card liability, Cr the bank). A bank side that came first and sat in Other expenses is taken back; a card side
    two bank rows could pay is left for a person."""
    fake = FakeMercury()
    connect(books, fake)
    with books.read() as c:
        cards = str(
            c.execute(
                "SELECT a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id "
                "WHERE m.provider_account_id='credit-io'"
            ).fetchone()[0]
        )
    fake.txns["pay-out"] = _txn("pay-out", "acct-chk", -105.5, "other", day="2026-10-01")  # bank side first
    sync_once(books, fake)
    with books.read() as c:
        assert ("6900", 10_550) in _codes(c, _row(c, "pay-out")[1])  # Other, for now
    fake.txns["pay-in"] = _txn("pay-in", "credit-io", 105.5, "other", day="2026-10-01")
    fake.txns["two-out"] = _txn("two-out", "acct-chk", -40.0, "other", day="2026-10-03")
    fake.txns["two-in"] = _txn("two-in", "credit-io", 40.0, "other", day="2026-10-03")  # card side first
    fake.txns["amb-a"] = _txn("amb-a", "acct-chk", -7.0, "other", day="2026-10-05")
    fake.txns["amb-b"] = _txn("amb-b", "acct-chk", -7.0, "other", day="2026-10-05")
    fake.txns["amb-in"] = _txn("amb-in", "credit-io", 7.0, "other", day="2026-10-05")  # two could pay it
    fake.txns = dict(sorted(fake.txns.items(), key=lambda kv: kv[0] != "two-in"))
    with books.transaction() as c:
        c.execute("UPDATE fin_connections SET settings='{}', cursor=NULL")  # backfill again
    sync_once(books, fake, LATER)
    with books.read() as c:
        for out, inn, cents in (("pay-out", "pay-in", 10_550), ("two-out", "two-in", 4_000)):
            entry = _row(c, inn)[1]
            assert entry and tuple(_row(c, out)) == ("posted", entry)
            assert _codes(c, entry) == sorted([("1000", -cents), (cards, cents)])
        assert _row(c, "amb-in")[1] is None and _row(c, "amb-a")[1] != _row(c, "amb-b")[1]


def test_a_payment_settles_on_its_payees_contact_so_the_vendor_hold_and_actual_meet(books):
    """K: the settled line carries the recipient's contact, not the bank's counterparty text."""
    from backend.tests.helpers.finance_payments import _checking, _payee

    fake = FakeMercury()
    connect(books, fake)
    rid = _payee(books, fake)
    with books.transaction() as c:
        act(c, OWNER, "rule_disable", {"rule_id": "rule:new-recipient"})
        made = act(
            c,
            OWNER,
            "payment_create",
            {"recipient_id": rid, "amount": 20_000, "account_id": account(c, "6100"), "money_account_id": _checking(c)},
        )
        assert made.status == "committed", made
    sync_once(books, fake, "2026-10-15T14:00:00.000000Z")
    fake.txns["txn-pay"] = _txn(
        "txn-pay",
        "acct-chk",
        -200.0,
        "outgoingPayment",
        day="2026-10-15",
        counterpartyName="ACME SUPPLIES LLC",
        requestId="req-1",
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
    sync_once(books, fake, "2026-10-15T16:00:00.000000Z")
    with books.read() as c:
        vendor = c.execute(
            "SELECT l.contact_id FROM fin_lines l JOIN fin_feed_txns f ON f.entry_id=l.entry_id "
            "WHERE f.provider_id='txn-pay' AND l.amount>0"
        ).fetchone()[0]
        assert vendor == "acme supplies"  # the payee's name, keyed folded
        assert (
            c.execute("SELECT label FROM fin_vendor_labels WHERE name_key=?", (vendor,)).fetchone()[0]
            == "Acme Supplies"
        )  # and read as written
        assert c.execute("SELECT status FROM fin_holds WHERE source='payment'").fetchone()[0] == "settled"


def test_a_row_the_books_dont_have_is_outstanding_never_cleared(books):
    """O: an uncategorized deposit is not in the books, so a reconciliation can't clear or lock it, and can't be done
    while the books miss it."""
    fake = FakeMercury()
    connect(books, fake)
    for key in ("txn_bank_fee", "txn_deposit"):
        fake.txns[str(MERCURY[key]["id"])] = dict(MERCURY[key])
    sync_once(books, fake)
    with books.transaction() as c:
        bank = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        made = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": bank, "statement_end": "2026-10-14", "statement_balance": 48_500},
        )  # -15 + 500
        assert made.result["status"] == "open" and made.result["outstanding"] == 1, made
        assert made.result["outstanding_total"] == 50_000 and made.result["cleared"] == 1
        dep = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-dep'").fetchone()[0])
        assert (
            act(
                c,
                OWNER,
                "reconcile",
                {
                    "money_account_id": bank,
                    "statement_end": "2026-10-14",
                    "statement_balance": 48_500,
                    "cleared": [dep],
                },
            ).code
            == "invalid"
        )
        assert c.execute("SELECT count(*) FROM fin_feed_txns WHERE reconciliation_id IS NOT NULL").fetchone()[0] == 0


def test_an_adjusted_or_voided_settled_card_charge_keeps_one_use_record(books):
    """N3: a charge first seen settled keeps one use record: an adjustment moves it, a date shift to an open day is no
    change, and a void gives it back."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    raw = _txn("txn-c9", "credit-io", -80.0, "creditCardTransaction", cardId="card-eve")
    _arrives(fake, raw, 1, "evt-c9-1")
    sync_once(books, fake, "2026-10-15T14:00:00.000000Z")
    _arrives(fake, {**raw, "amount": -90.0}, 2, "evt-c9-2")  # the bank adjusts it
    sync_once(books, fake, "2026-10-15T15:00:00.000000Z")

    with books.read() as c:
        assert _card_use(c, card_id, "2026-10") == 9_000
        assert FA.budget_state(c, budget_id, AT).held == 20_000 - 9_000
        assert _entries(c, "card") == 3  # post, reversal, repost
    _arrives(fake, {**raw, "amount": -90.0, "status": "cancelled"}, 3, "evt-c9-3")
    sync_once(books, fake, "2026-10-15T16:00:00.000000Z")
    with books.read() as c:
        assert _card_use(c, card_id, "2026-10") == 0
        assert FA.budget_state(c, budget_id, AT).held == 20_000  # the whole slice is back


def test_a_correction_to_a_charge_in_a_closed_month_reverses_on_an_open_day(books):
    """G-new-2: a posted transaction whose month is now closed is corrected by a reversal and a repost on open days,
    not retried forever; a later version with the same amount and bank date is no change."""
    fake = FakeMercury()
    connect(books, fake)
    raw = _txn("txn-sep", "acct-chk", -15.0, "wireFee", day="2026-09-20")
    _arrives(fake, raw, 1, "evt-sep-1")
    sync_once(books, fake)
    with books.transaction() as c:
        assert close_month(c, "2026-09").status == "committed"
        reopen_rows(c)
    _arrives(fake, {**raw, "amount": -25.0}, 2, "evt-sep-2")
    sync_once(books, fake, "2026-10-15T14:00:00.000000Z")
    with books.read() as c:
        assert c.execute("SELECT status FROM fin_inbox WHERE provider_event_id='evt-sep-2'").fetchone()[0] == "done"
        days = sorted(str(r[0]) for r in c.execute("SELECT entry_date FROM fin_entries WHERE source='bank'"))
        assert days == ["2026-09-20", AT[:10], AT[:10]]  # original, reversal, repost
    _arrives(fake, {**raw, "amount": -25.0, "note": "seen again"}, 3, "evt-sep-3")
    sync_once(books, fake, "2026-10-15T15:00:00.000000Z")
    with books.read() as c:
        assert _entries(c, "bank") == 3  # the open-day shift is no change


def test_a_reconciliation_is_done_only_when_the_whole_gl_line_is_the_statement(books):
    """C17: a journal on the bank's GL line the statement doesn't have keeps the reconciliation open, though the
    statement and its feed rows agree; an outstanding row on the books is adjusted for, not a gap."""
    fake = FakeMercury()
    fake.balances["acct-chk"] = -22.0  # these two rows are the account's whole history
    connect(books, fake)
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])  # -15.00 on Oct 12
    fake.txns["txn-late"] = _txn("txn-late", "acct-chk", -7.0, "wireFee", day="2026-10-20")
    sync_once(books, fake)
    with books.transaction() as c:
        bank = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        stray = act(
            c,
            OWNER,
            "journal",
            {
                "date": "2026-10-13",
                "memo": "stray",
                "lines": [
                    {"account_id": account(c, "6900"), "amount": 10_000},
                    {"account_id": account(c, "1000"), "amount": -10_000},
                ],
            },
        )
        assert stray.status == "committed", stray
        off = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": bank, "statement_end": "2026-10-14", "statement_balance": -1_500},
        )
        assert off.result["status"] == "open" and off.result["difference"] == 0
        assert off.result["book_difference"] == 10_000
        c.execute("DELETE FROM fin_reconciliations")
        assert (
            act(
                c,
                OWNER,
                "journal",
                {
                    "date": "2026-10-13",
                    "memo": "fix",
                    "lines": [
                        {"account_id": account(c, "1000"), "amount": 10_000},
                        {"account_id": account(c, "6900"), "amount": -10_000},
                    ],
                },
            ).status
            == "committed"
        )
        done = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": bank, "statement_end": "2026-10-14", "statement_balance": -1_500},
        )
        assert (done.result["status"], done.result["book_difference"]) == ("done", 0)


def test_a_bank_row_that_took_a_marked_payment_counts_once_in_the_reconciliation(books):
    """A bill paid from checking posts its entry at once and waits for its bank row; the row takes that entry
    (expected_match), so the GL line holds the payment once. The cleared row must count once in the book gap too:
    the reconciliation is done, not open by the payment's amount."""
    fake = FakeMercury()
    fake.balances["acct-chk"] = -265.0  # Mercury already holds the payment the feed has not shown yet
    connect(books, fake)
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])  # -15.00 on Oct 12
    sync_once(books, fake)
    with books.transaction() as c:
        bank = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        vendor = act(c, OWNER, "contact_create", {"name": "Acme Supplies", "kind": "vendor"}).result["contact_id"]
        bill = act(
            c,
            OWNER,
            "bill_create",
            {
                "vendor_id": vendor,
                "bill_date": "2026-10-10",
                "number": "GAP-1",
                "lines": [{"account_id": account(c, "6100"), "amount": 25_000}],
            },
        )
        assert bill.status == "committed", bill
        bill_id = str(bill.result["bill_id"])
        assert act(c, OWNER, "bill_approve", {"bill_id": bill_id}).status == "committed"
        paid = act(c, OWNER, "bill_mark_paid", {"bill_id": bill_id, "money_account_id": bank, "date": "2026-10-13"})
        assert (paid.status, paid.result["from"]) == ("committed", "expected"), paid
    # The bank row arrives after the mark-paid (the Events path, which the fake does not feed here): ingested directly.
    from backend.modules.finance.finance import banking
    from backend.modules.finance.finance.context import load

    with books.transaction() as c:
        cid = str(c.execute("SELECT id FROM fin_connections").fetchone()[0])
        banking.ingest(
            load(c, AT), cid, F.mercury_txn(_txn("txn-pay", "acct-chk", -250.0, "outgoingPayment", day="2026-10-14"), 0)
        )
    with books.transaction() as c:
        linked = c.execute("SELECT entry_id, status FROM fin_feed_txns WHERE provider_id='txn-pay'").fetchone()
        assert (linked[0], linked[1]) == (paid.result["entry_id"], "posted"), tuple(linked)
        done = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": bank, "statement_end": "2026-10-14", "statement_balance": -26_500},
        )
        assert (done.result["status"], done.result["difference"], done.result["book_difference"]) == ("done", 0, 0)


def _opening(c):
    return [
        tuple(r)
        for r in c.execute(
            "SELECT e.entry_date, a.code, l.amount FROM fin_entries e JOIN fin_lines l ON l.entry_id=e.id "
            "JOIN fin_accounts a ON a.id=l.account_id WHERE e.source='sync' AND e.source_id LIKE 'opening:%' AND "
            "e.status='posted' AND e.reverses_id IS NULL AND a.code IN ('1000','3900') AND e.id IN (SELECT l2.entry_id "
            "FROM fin_lines l2 JOIN fin_accounts a2 ON a2.id=l2.account_id WHERE a2.code='1000') ORDER BY a.code"
        )
    ]


def test_a_backfill_posts_the_opening_balance_so_the_first_reconcile_is_done_with_no_journal(books):
    """Connect, backfill, reconcile to Mercury's statement: done, no hand journal. The opening is Mercury's balance
    less the backfilled rows, as of the day before the first; one entry per account, adjusted (on an open day once
    its month is closed) when an older row turns up."""
    fake = FakeMercury()  # checking holds 125,250.50 today
    fake.txns["txn-old"] = _txn("txn-old", "acct-chk", -1000.0, "wireFee", day="2026-09-03")
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])  # -15.00 on Oct 12
    fake.queue["statements"] = [{"statements": [{**MERCURY["bank_statement"], "endingBalance": 125265.5}]}]
    connect(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        assert _opening(c) == [("2026-09-02", "1000", 12_626_550), ("2026-09-02", "3900", -12_626_550)]
        assert c.execute("SELECT type, subtype FROM fin_accounts WHERE code='3900'").fetchone()[:] == (
            "equity",
            "opening",
        )
        bank = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        assert c.execute("SELECT count(*) FROM fin_entries WHERE source='manual'").fetchone()[0] == 0
        done = act(c, OWNER, "reconcile", {"money_account_id": bank, "statement_end": "2026-09-30"})
        assert (done.result["status"], done.result["difference"], done.result["book_difference"]) == ("done", 0, 0)
        sheet = FR.balance_sheet(c, OWNER, at=AT)
        assert next(r for r in sheet["assets"] if r["code"] == "1000")["balance"] == 12_525_050  # Mercury's own
        assert close_month(c, "2026-09").status == "committed"
    sync_once(books, fake, LATER)  # idempotent: still one opening
    with books.transaction() as c:
        assert len(_opening(c)) == 2
        # An older row Mercury's balance already held: the opening gives it back and moves before it; its old
        # month is closed, so the old entry is reversed on an open day.
        raw = _txn("txn-older", "acct-chk", -50.0, "wireFee", day="2026-08-20")
        from backend.modules.finance.finance import banking
        from backend.modules.finance.finance.context import load

        cid = str(c.execute("SELECT id FROM fin_connections").fetchone()[0])
        banking.ingest(load(c, LATER), cid, F.mercury_txn(raw, 0))
        assert _opening(c) == [("2026-08-19", "1000", 12_631_550), ("2026-08-19", "3900", -12_631_550)]
        rev = c.execute(
            "SELECT entry_date FROM fin_entries WHERE source='sync' AND reverses_id IS NOT NULL AND source_id LIKE ?",
            (f"opening:{bank}%",),
        ).fetchall()
        assert [r[0] for r in rev] == ["2026-10-15"]
        sheet = FR.balance_sheet(c, OWNER, at=LATER)
        assert next(r for r in sheet["assets"] if r["code"] == "1000")["balance"] == 12_525_050


def test_a_backfill_cut_off_before_its_cursor_was_kept_goes_on_past_the_page_it_replays(books, monkeypatch):
    """A pass took a short page's rows in but stopped before keeping its cursor: the next pass reads that page
    again (all rows known, a next page named) and goes on to the rows after it before it ends and posts the opening."""
    fake = FakeMercury()
    for i in range(4):
        fake.txns[f"txn-{i}"] = _txn(f"txn-{i}", "acct-chk", -10.0, "wireFee", day=f"2026-09-0{i + 1}")
    paged = fake.transactions
    monkeypatch.setattr(fake, "transactions", lambda start_after, limit=500, start=None: paged(start_after, 2))
    connect(books, fake)
    with books.read() as c:
        cid = str(c.execute("SELECT id FROM fin_connections").fetchone()[0])
    sync._ingest_all(books, cid, list(fake.txns.values())[:2], AT)  # taken in, cursor never kept
    with books.read() as c:
        assert not json.loads(c.execute("SELECT settings FROM fin_connections").fetchone()[0]).get("backfilled")
    sync_once(books, fake)
    with books.read() as c:
        assert json.loads(c.execute("SELECT settings FROM fin_connections").fetchone()[0]).get("backfilled")
        got = c.execute("SELECT provider_id FROM fin_feed_txns WHERE provider_id LIKE 'txn-%' ORDER BY 1").fetchall()
        assert [r[0] for r in got] == ["txn-0", "txn-1", "txn-2", "txn-3"]
        assert len(_opening(c)) == 2


def test_a_closed_month_correction_reconciles_that_month_at_the_new_amount(books):
    """Round 3 #2: Sept posts 100.00, Sept closes, Mercury corrects it to 120.00 (reversal and repost land in
    October): reconciling Sept to 120.00 is done, the original still in Sept's rollup notwithstanding."""
    fake = FakeMercury()
    fake.balances["acct-chk"] = -100.0  # the charge is the account's whole history
    connect(books, fake)
    raw = _txn("txn-sep", "acct-chk", -100.0, "wireFee", day="2026-09-20")
    _arrives(fake, raw, 1, "evt-sep-1")
    sync_once(books, fake)
    with books.transaction() as c:
        assert close_month(c, "2026-09").status == "committed"
        reopen_rows(c)
    fake.balances["acct-chk"] = -120.0  # Mercury's balance moves with the correction
    _arrives(fake, {**raw, "amount": -120.0}, 2, "evt-sep-2")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        bank = str(c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0])
        done = act(
            c,
            OWNER,
            "reconcile",
            {"money_account_id": bank, "statement_end": "2026-09-30", "statement_balance": -12_000},
        )
        assert (done.result["status"], done.result["difference"], done.result["book_difference"]) == ("done", 0, 0)


def _checking(c) -> int:
    return next(r["balance"] for r in FR.balance_sheet(c, OWNER, at=AT)["assets"] if r["code"] == "1000")


def _rule(c, name, counterparty, code, **extra):
    payload = {
        "kind": "posting",
        "name": name,
        "when": {"counterparty": counterparty},
        "outcome": {"outcome": "post", "account_id": account(c, code)},
        "examples": [{"input": {"counterparty": counterparty}, "expect": "post"}],
        **extra,
    }
    done = act(c, OWNER, "rule_create", payload)
    assert done.status == "committed", done
    return done.result


def _feed(c, provider_id):
    return c.execute("SELECT id, status, entry_id FROM fin_feed_txns WHERE provider_id=?", (provider_id,)).fetchone()


def _asks(c, feed_id):
    return c.execute(
        "SELECT count(*) FROM fin_events WHERE name='finance.feed.needs_category' AND subject=? AND drained_at IS NULL",
        (feed_id,),
    ).fetchone()[0]


def _past(books, *rows):
    fake = FakeMercury()
    connect(books, fake)
    for raw in rows:
        fake.txns[raw["id"]] = raw
    sync_once(books, fake)
    return fake


def test_a_new_rule_with_apply_from_posts_a_past_default_debit_and_a_past_waiting_credit(books):
    _past(
        books,
        _txn("cloud-1", "acct-chk", -40.0, "other", day="2026-10-02", counterpartyName="Example Cloud"),
        _txn("client-1", "acct-chk", 250.0, "other", day="2026-10-03", counterpartyName="Example Client"),
        _txn("cloud-0", "acct-chk", -30.0, "other", day="2026-09-20", counterpartyName="Example Cloud"),
    )
    with books.transaction() as c:
        debit, credit, early = _feed(c, "cloud-1"), _feed(c, "client-1"), _feed(c, "cloud-0")
        assert ("6900", 4_000) in _codes(c, debit[2]) and _asks(c, debit[0]) == 1  # the ingest default
        assert tuple(credit[1:]) == ("new", None) and _asks(c, credit[0]) == 1
        done = _rule(c, "Cloud", "Example Cloud", "6100", apply_from="2026-10-01")
        assert {k: done[k] for k in ("kind", "reposted", "skipped_closed", "capped")} == {
            "kind": "posting",
            "reposted": 1,
            "skipped_closed": 0,
            "capped": False,
        }
        assert _rule(c, "Client", "Example Client", "4000", apply_from="2026-10-01")["reposted"] == 1
        now = _feed(c, "cloud-1")
        assert now[1] == "posted" and now[2] != debit[2]
        assert ("6100", 4_000) in _codes(c, now[2]) and "6900" not in dict(_codes(c, now[2]))
        old = c.execute("SELECT status FROM fin_entries WHERE id=?", (debit[2],)).fetchone()[0]
        assert old == "reversed"  # the Other expenses entry is taken back, so the books stay balanced
        assert _asks(c, debit[0]) == 0
        paid = _feed(c, "client-1")
        assert paid[1] == "posted" and ("4000", -25_000) in _codes(c, paid[2]) and _asks(c, credit[0]) == 0
        assert _feed(c, "cloud-0")[2] == early[2]  # dated before apply_from: untouched
        assert c.execute("SELECT coalesce(sum(amount), 0) FROM fin_lines").fetchone()[0] == 0


RF_LATER = "2026-10-15T12:30:00.000000Z"


def _rf_txn(raw_id: str, amount: float, day: str, counterparty: str, kind: str = "externalTransfer"):
    return {
        **MERCURY["txn_bank_fee"],
        "id": raw_id,
        "accountId": "acct-chk",
        "amount": amount,
        "kind": kind,
        "createdAt": f"{day}T10:00:00Z",
        "postedAt": f"{day}T10:00:00Z",
        "counterpartyName": counterparty,
    }


def _rf_arrives(
    fake,
    raw_id: str,
    amount: float,
    day: str,
    counterparty: str = "Acme",
    version: int = 1,
    kind: str = "externalTransfer",
) -> None:
    """Mercury has this transaction at this version, and an event says so."""
    fake.txns[raw_id] = _rf_txn(raw_id, amount, day, counterparty, kind)
    fake.events_list.append(
        {
            "id": f"evt-{raw_id}-{version}",
            "resourceType": "transaction",
            "resourceId": raw_id,
            "operationType": "create" if version == 1 else "update",
            "resourceVersion": version,
        }
    )


def _fid(c, provider_id: str) -> str:
    return str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id=?", (provider_id,)).fetchone()[0])


def _refund_row(c, provider_id: str) -> tuple:
    """The row's status, whether it has an entry, and the money-out row it refunds (by feed id)."""
    status, entry, refund_of = c.execute(
        "SELECT status, entry_id, refund_of FROM fin_feed_txns WHERE provider_id=?", (provider_id,)
    ).fetchone()
    return (status, entry is not None, refund_of)


def _balance(c, code: str) -> int:
    return int(
        c.execute(
            "SELECT COALESCE(SUM(l.amount), 0) FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id "
            "WHERE a.code=?",
            (code,),
        ).fetchone()[0]
    )


def _bank_code(c, money_id: str) -> str:
    return str(
        c.execute(
            "SELECT a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id WHERE m.id=?", (money_id,)
        ).fetchone()[0]
    )


def test_a_refund_reverses_its_outflow_in_full_with_the_outflows_tags(books):
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)  # the account's opening
    with books.read() as c:
        bank = _bank_code(c, _pay_checking(c))
        before = _balance(c, bank)
    _rf_arrives(fake, "txn-buy", -100.0, "2026-10-16")
    sync_once(books, fake, RF_LATER)  # no rule: Other expenses
    with books.transaction() as c:
        buy = _fid(c, "txn-buy")
        tagged = act(
            c,
            OWNER,
            "categorize",
            {"feed_id": buy, "account_id": account(c, "6900"), "tags": {"teammate": "human:ana"}},
        )
        assert tagged.status == "committed", tagged
    _rf_arrives(fake, "txn-back", 100.0, "2026-10-17")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _refund_row(c, "txn-back") == ("posted", True, buy)
        assert _balance(c, "6900") == 0  # the outflow's expense is reversed
        assert _balance(c, bank) == before  # and the money is back on the account
        ana = {
            r["key"]: r["amount"] for r in FR.expenses(c, OWNER, "2026-10-01", "2026-10-31", "teammate", at=AT)["rows"]
        }.get("human:ana", 0)
        assert ana == 0  # the reversal carries Ana's tag


def test_partial_refunds_reverse_their_share_and_the_last_takes_the_rest_after_a_provider_update(books):
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    _rf_arrives(fake, "txn-buy", -100.0, "2026-10-16")
    sync_once(books, fake, RF_LATER)
    with books.read() as c:
        buy = _fid(c, "txn-buy")
    _rf_arrives(fake, "txn-part-1", 30.0, "2026-10-17")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _refund_row(c, "txn-part-1") == ("posted", True, buy)
        assert _balance(c, "6900") == 7_000  # 30.00 of the 100.00 reversed
    # Mercury sends the first refund again at a new version: the link to its outflow must survive the rewrite.
    _rf_arrives(fake, "txn-part-1", 30.0, "2026-10-17", version=2)
    sync_once(books, fake, "2026-10-17T12:30:00.000000Z")
    _rf_arrives(fake, "txn-part-2", 70.0, "2026-10-18")
    sync_once(books, fake, "2026-10-18T12:30:00.000000Z")
    with books.read() as c:
        assert _refund_row(c, "txn-part-2") == ("posted", True, buy)
        assert _balance(c, "6900") == 0  # the rest, and no more
        assert _refund_row(c, "txn-part-1") == ("posted", True, buy)


def _card_arrives(fake, raw_id: str, amount: float, day: str) -> None:
    """A charge or refund on the card Tico issued to eve (Mercury's card-eve), and an event says so."""
    fake.txns[raw_id] = _card_txn(raw_id, "credit-io", amount, "creditCardTransaction", day=day, cardId="card-eve")
    fake.events_list.append(
        {
            "id": f"evt-{raw_id}",
            "resourceType": "transaction",
            "resourceId": raw_id,
            "operationType": "create",
            "resourceVersion": 1,
        }
    )


def test_a_card_refund_reverses_its_charge_on_the_card_budget_and_gives_the_use_back(books):
    fake = FakeMercury()
    connect(books, fake)
    _, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)  # the card is made at Mercury
    _card_arrives(fake, "txn-card-buy", -45.0, "2026-10-16")
    sync_once(books, fake, RF_LATER)
    with books.read() as c:
        buy = _fid(c, "txn-card-buy")
        assert _refund_row(c, "txn-card-buy") == ("posted", True, None)
        assert _balance(c, "6100") == 4_500  # the charge lands on the card's budget line
        assert _card_use(c, card_id, "2026-10") == 4_500
    _card_arrives(fake, "txn-card-back", 45.0, "2026-10-17")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _refund_row(c, "txn-card-back") == ("posted", True, buy)
        assert _balance(c, "6100") == 0  # the budget line is back to nothing
        assert _card_use(c, card_id, "2026-10") == 0  # and the card has its use back


def test_the_client_calls_over_real_http_with_amounts_as_numbers():
    """Regression: Decimal amounts went out as strings. Runs the real client against a local HTTP server, no fake."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self, body: bytes) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen.append((self.command, self.path, self.headers.get("Authorization"), self.rfile.read(length)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._answer(json.dumps({"accounts": [{"id": "acct-chk"}]}).encode())

        def do_POST(self) -> None:
            self._answer(json.dumps({"id": "req-1", "status": "pending"}).encode())

        def log_message(self, *args: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        m = Mercury("tok-acme", base=f"http://127.0.0.1:{server.server_address[1]}/api/v1")
        listed = m.accounts()
        sent = m.request_send_money("acct-chk", {"amount": dollars(1250), "recipientId": "rcp-1"})
    finally:
        server.shutdown()
        server.server_close()
    assert listed.status == 200 and listed.body == {"accounts": [{"id": "acct-chk"}]}
    assert sent.status == 200 and sent.body == {"id": "req-1", "status": "pending"}
    get, post = seen
    assert get[0] == "GET" and get[2] == "Bearer tok-acme"
    assert post[0] == "POST" and post[1] == "/api/v1/account/acct-chk/request-send-money"
    assert post[2] == "Bearer tok-acme"
    assert json.loads(post[3]) == {"amount": 12.5, "recipientId": "rcp-1"}
    assert isinstance(json.loads(post[3])["amount"], float)


def test_a_response_cut_short_and_an_amount_too_big_to_send_exactly_answer_unreachable_and_never_raise():
    class Short(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "100")  # promises 100 bytes...
            self.end_headers()
            self.wfile.write(b'{"accounts": []}')  # ...sends 17, then closes

        def log_message(self, *args: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Short)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert Mercury("tok", base=f"http://127.0.0.1:{server.server_address[1]}/api/v1").accounts() == Answer(None, {})
    finally:
        server.shutdown()
        server.server_close()
    sent = []
    assert (
        Mercury(
            "tok", transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
        ).request_send_money("acct", {"amount": Decimal("1e13")})
        == Answer(None, {})
        and not sent
    )


def test_the_same_mercury_accounts_through_a_new_token_are_the_same_money_accounts(books):
    """J: reconnecting with another credential reuses the money accounts by provider id; nothing is taken in twice."""
    fake = FakeMercury()
    connect(books, fake)
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])
    sync_once(books, fake)
    with books.read() as c:
        before = sorted(str(r[0]) for r in c.execute("SELECT id FROM fin_money_accounts"))
    found, why = sync.probe(fake)
    assert not why
    with books.transaction() as c:
        again = act(
            c,
            OWNER,
            "connection_create",
            {
                "provider": "mercury",
                "credential_id": "cred-mercury-2",
                "probe": found,
                "approver_email": "ben@acme.example",
                "token_creator_email": "ana@acme.example",
            },
        )
        assert again.status == "committed", again
    with books.transaction() as c:
        c.execute("UPDATE fin_connections SET settings='{}', cursor=NULL")
    sync_once(books, fake, "2026-10-15T14:00:00.000000Z")
    with books.read() as c:
        assert sorted(str(r[0]) for r in c.execute("SELECT id FROM fin_money_accounts")) == before
        assert c.execute("SELECT count(*) FROM fin_feed_txns WHERE provider_id='txn-fee'").fetchone()[0] == 1
        assert _entries(c, "bank") == 1
