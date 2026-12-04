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
from decimal import Decimal

import httpx

from backend import trigger_presets as P
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import sync
from backend.modules.finance.finance.core import feeds as F
from backend.modules.finance.finance.mercury import IP_HINT, Answer, Mercury, dollars, error_text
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

NEXT_DAY = "2026-10-16T12:30:00.000000Z"


def _net(*answers):
    """A transport for the adapter: answers (status, body, headers) in order; the list it returns keeps each request."""
    seen, queue = [], list(answers)

    def handle(request):
        seen.append(request)
        status, body, headers = queue.pop(0)
        return httpx.Response(status, headers=headers, json=body)

    return httpx.MockTransport(handle), seen


def test_a_debit_card_program_holds_cash_and_a_credit_program_is_a_liability_that_holds_none(books):
    """§8.1: a debit card program holds against cash and creates no liability; a credit card program is a liability and
    holds no cash. Each program's money account says which."""
    fake = FakeMercury()
    credit = MERCURY["credit"]["accounts"][0]
    fake.queue["credit"] = [
        Answer(
            200,
            {"accounts": [credit, {**credit, "id": "debit-1", "name": "Acme debit", "last4": "9876", "kind": "debit"}]},
        )
    ]
    connect(books, fake)
    with books.read() as c:
        rows = {
            r[0]: tuple(r[1:])
            for r in c.execute(
                "SELECT m.provider_account_id, m.subtype, m.holds_cash, a.type FROM fin_money_accounts m "
                "JOIN fin_accounts a ON a.id=m.account_id WHERE m.kind='card_program'"
            )
        }
    assert rows == {"credit-io": ("credit", 0, "liability"), "debit-1": ("debit", 1, "asset")}


def test_the_adapter_reads_recorded_answers_waits_out_429_and_names_the_ip_allowlist():
    transport, seen = _net(
        (429, {}, {"Retry-After": "2"}),
        (200, MERCURY["accounts"], {}),
        (200, MERCURY["credit"], {}),
        (200, MERCURY["users"], {}),
        (403, {"message": "ip"}, {}),
    )
    m = Mercury("tok-acme", transport=transport)
    found, why = sync.probe(m)
    assert not why and seen[0].url == seen[1].url  # the 429 was tried again
    assert [a["id"] for a in found["accounts"]] == ["acct-chk", "acct-sav"]  # the external account is not ours
    assert found["accounts"][0]["last4"] == "2222" and found["accounts"][0]["current"] == 12_525_050
    assert "000011112222" not in json.dumps(found)  # never the full number
    assert found["credit"][0]["current"] == -125_025
    assert all(str(r.url).startswith("https://api.mercury.com/") for r in seen)
    assert seen[0].headers["Authorization"] == "Bearer tok-acme"
    refused = m.card_state("card-eve", "freeze")
    assert refused.refused_write and error_text(refused, write=True) == IP_HINT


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
    assert F.verify_signature(header, body, "whsec-acme", now + 60) == (True, "")
    assert not F.verify_signature(header, body, "whsec-other", now)[0]
    assert not F.verify_signature(header, body, "whsec-acme", now + 301)[0]
    assert not F.verify_signature(header, body + b" ", "whsec-acme", now)[0]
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


def test_connecting_maps_bank_assets_and_io_liability_and_payments_need_another_approver(books):
    fake = FakeMercury()
    same = connect(books, fake, approver="ana@acme.example", creator="ana@acme.example")
    assert same["payments_enabled"] is False and "other than" in str(same["approval_note"])
    with books.read() as c:
        kinds = {
            (r[0], r[1], r[2])
            for r in c.execute(
                "SELECT m.kind, a.code, a.type FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id"
            )
        }
        assert kinds == {("bank", "1000", "asset"), ("bank", "1001", "asset"), ("card_program", "2101", "liability")}
        assert c.execute("SELECT count(*) FROM fin_money_accounts WHERE last4='2222'").fetchone()[0] == 1
    with books.transaction() as c:
        again = act(
            c,
            OWNER,
            "connection_create",
            {"provider": "mercury", "credential_id": "cred-mercury", "probe": sync.probe(fake)[0]},
        )
        assert again.code == "conflict"
        bot = act(
            c,
            "bot:coder",
            "connection_create",
            {"provider": "mercury", "credential_id": "cred-2", "probe": sync.probe(fake)[0]},
        )
        assert bot.status in ("denied", "failed") and bot.code == "denied"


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


def test_a_voided_authorization_releases_its_hold(books):
    fake = FakeMercury()
    connect(books, fake)
    _card_for_eve(books, fake)
    sync_once(books, fake)
    _arrives(fake, MERCURY["txn_card_pending"], 1, "evt-0001")
    sync_once(books, fake, LATER)
    _arrives(fake, {**MERCURY["txn_card_pending"], "status": "cancelled"}, 3, "evt-void")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _card_holds(c) == [(4_250, "released")]
        assert c.execute("SELECT status FROM fin_feed_txns").fetchone()[0] == "ignored"
        assert _entries(c, "card") == 0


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


def test_statements_come_from_the_api_with_the_card_sign_normalized(books):
    fake = FakeMercury()
    connect(books, fake)
    sync_once(books, fake)
    with books.read() as c:
        rows = {r["source"] + ":" + str(r["ending_balance"]) for r in FR.statements(c, OWNER, at=AT)["statements"]}
        assert rows == {"api:12000000", "api:125025"}
        assert FR.statements(c, "bot:coder", at=AT)["statements"] == []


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


def test_transfers_pair_only_transfer_kinds_and_io_charges_on_unknown_cards_post(books):
    """I and S: a posted non-transfer row is never unposted to pair a transfer; two possible counterparts wait for a
    person; a charge on a card Tico didn't issue posts to Other expenses against the card liability."""
    fake = FakeMercury()
    connect(books, fake)
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])  # -15.00, posts
    fake.txns["txn-in"] = _txn("txn-in", "acct-sav", 15.0, "internalTransfer", day="2026-10-12")
    fake.txns["txn-in1"] = _txn("txn-in1", "acct-sav", 100.0, "internalTransfer")
    fake.txns["txn-in2"] = _txn("txn-in2", "acct-sav", 100.0, "treasuryTransfer")
    fake.txns["txn-out"] = _txn("txn-out", "acct-chk", -100.0, "internalTransfer")  # two could be its pair
    fake.txns["txn-io"] = _txn("txn-io", "credit-io", -30.0, "creditCardTransaction", cardId="card-unknown")
    sync_once(books, fake)
    with books.read() as c:
        assert _row(c, "txn-fee")[1] is not None  # stays posted
        assert _row(c, "txn-in")[1] is None  # waits, unpaired
        assert all(_row(c, p)[1] is None for p in ("txn-out", "txn-in1", "txn-in2"))  # ambiguous
        io_entry = _row(c, "txn-io")[1]
        codes = sorted(
            str(r[0])
            for r in c.execute(
                "SELECT a.code FROM fin_lines l JOIN fin_accounts a ON a.id=l.account_id WHERE l.entry_id=?",
                (io_entry,),
            )
        )
        assert codes[1] == "6900" and codes[0] != "1000"  # Other vs IO liability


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


def test_a_bank_row_a_posting_rule_covers_never_pairs_with_the_io_card_program(books):
    """A rule that posts a bank debit to an expense line decides it whichever side comes first: a same-amount credit
    on the IO card program never takes it as the card's payment, and stays waiting."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        rule = {
            "kind": "posting",
            "name": "Rent",
            "when": {"counterparty": "Acme Rent"},
            "outcome": {"outcome": "post", "account_id": account(c, "6100")},
            "examples": [{"input": {"counterparty": "Acme Rent"}, "expect": "post"}],
        }
        assert act(c, OWNER, "rule_create", rule).status == "committed"
    fake.txns["rent-1"] = _txn("rent-1", "acct-chk", -60.0, "other", day="2026-10-01", counterpartyName="Acme Rent")
    sync_once(books, fake)  # bank side first
    fake.txns["io-1"] = _txn("io-1", "credit-io", 60.0, "other", day="2026-10-01")
    fake.txns["io-2"] = _txn("io-2", "credit-io", 70.0, "other", day="2026-10-03")  # card side first
    fake.txns["rent-2"] = _txn("rent-2", "acct-chk", -70.0, "other", day="2026-10-03", counterpartyName="Acme Rent")
    with books.transaction() as c:
        c.execute("UPDATE fin_connections SET settings='{}', cursor=NULL")  # backfill again
    sync_once(books, fake, LATER)
    with books.read() as c:
        for rent, io, cents in (("rent-1", "io-1", 6_000), ("rent-2", "io-2", 7_000)):
            assert ("6100", cents) in _codes(c, _row(c, rent)[1])
            assert tuple(_row(c, io)) == ("new", None)


def test_a_settled_card_charge_uses_its_allocation_at_its_actual_amount(books):
    """P: a card charge first seen settled (a backfill, no authorization) still uses the card's allocation, and a
    refund gives it back."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    fake.txns["txn-c1"] = _txn("txn-c1", "credit-io", -45.0, "creditCardTransaction", cardId="card-eve")
    fake.txns["txn-c2"] = _txn("txn-c2", "credit-io", 5.0, "creditCardTransaction", cardId="card-eve")
    with books.transaction() as c:
        c.execute("UPDATE fin_connections SET settings='{}', cursor=NULL")  # backfill again
    sync_once(books, fake, "2026-10-15T14:00:00.000000Z")
    with books.read() as c:
        assert _card_use(c, card_id, "2026-10") == 4_000
        assert FA.budget_state(c, budget_id, AT).held == 20_000 - 4_000  # reserve less the use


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


def test_a_late_row_for_a_closed_month_posts_today_and_names_its_own_date_in_the_memo(books):
    """Spec §4.1: a late item dated in a closed month posts in the open period with its original date in the description."""
    fake = FakeMercury()
    connect(books, fake)
    _arrives(fake, _txn("txn-sep", "acct-chk", -15.0, "wireFee", day="2026-09-20"), 1, "evt-sep-1")
    sync_once(books, fake)
    with books.transaction() as c:
        assert close_month(c, "2026-09").status == "committed"
    _arrives(fake, _txn("txn-late-sep", "acct-chk", -12.0, "wireFee", day="2026-09-25"), 2, "evt-late-sep")
    sync_once(books, fake, "2026-10-15T14:00:00.000000Z")
    with books.read() as c:
        memos = [
            str(r[0])
            for r in c.execute("SELECT memo FROM fin_entries WHERE source='bank' AND entry_date=?", (AT[:10],))
        ]
        [memo] = memos  # the late row's one entry, today
        assert memo.endswith("(dated 2026-09-25)"), memo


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


def test_a_cut_history_reads_from_history_from_and_opens_at_the_balance_less_the_rows_taken_in(books):
    """history_from cuts the backfill (Mercury's `start`): a row before it is never read, the balance holds it. The
    opening is the balance less the rows taken in, dated the day before the first of them (not the day before
    history_from)."""
    fake = FakeMercury()  # checking holds 125,250.50 today
    fake.txns["txn-old"] = _txn("txn-old", "acct-chk", -1000.0, "wireFee", day="2026-09-03")
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])  # -15.00 on Oct 12
    made = connect(books, fake, history_from="2026-09-10")
    sync_once(books, fake)
    with books.transaction() as c:
        settings = json.loads(
            c.execute("SELECT settings FROM fin_connections WHERE id=?", (made["connection_id"],)).fetchone()[0]
        )
        assert settings["history_from"] == "2026-09-10"
        assert c.execute("SELECT count(*) FROM fin_feed_txns WHERE provider_id='txn-old'").fetchone()[0] == 0
        assert _opening(c) == [("2026-10-11", "1000", 12_526_550), ("2026-10-11", "3900", -12_526_550)]


def test_a_cut_history_keeps_mercurys_rows_by_their_posting_day(books, monkeypatch):
    """Mercury's `start` filters the day a row was made, the books date it by its posting day: the backfill reads from
    30 days before history_from and keeps the rows posted from that day on. A row made before it and posted on or
    after it is taken in, one posted before it is not, and the opening (the balance less the rows taken in) uses that
    cut."""
    fake = FakeMercury()  # checking holds 125,250.50 today
    fake.txns["made-before"] = _txn("made-before", "acct-chk", -10.0, "wireFee", day="2026-09-08")
    fake.txns["made-before"]["postedAt"] = "2026-09-11T10:00:00Z"
    fake.txns["posted-before"] = _txn("posted-before", "acct-chk", -20.0, "wireFee", day="2026-09-05")
    fake.txns["posted-before"]["postedAt"] = "2026-09-09T10:00:00Z"
    starts: list[object] = []
    listed = fake.transactions

    def spy(start_after, limit=500, start=None):
        starts.append(start)
        return listed(start_after, limit, start)

    monkeypatch.setattr(fake, "transactions", spy)
    connect(books, fake, history_from="2026-09-10")
    sync_once(books, fake)
    assert starts and set(starts) == {"2026-08-11"}
    with books.read() as c:
        kept = {r[0] for r in c.execute("SELECT provider_id FROM fin_feed_txns WHERE provider_id LIKE '%-before'")}
        assert kept == {"made-before"}
        assert _opening(c) == [("2026-09-10", "1000", 12_526_050), ("2026-09-10", "3900", -12_526_050)]
        assert _bank_line(c) == 12_525_050


def test_a_cut_history_with_no_rows_opens_the_day_before_history_from(books):
    fake = FakeMercury()
    connect(books, fake, history_from="2026-09-10")
    sync_once(books, fake)
    with books.read() as c:
        assert _opening(c) == [("2026-09-09", "1000", 12_525_050), ("2026-09-09", "3900", -12_525_050)]


def test_a_new_mercury_connection_reads_from_jan_1_and_a_company_with_no_io_card_connects(books):
    fake = FakeMercury()
    fake.queue["credit"] = [{"accounts": []}]  # no Mercury IO credit account
    made = connect(books, fake)
    with books.transaction() as c:
        settings = json.loads(
            c.execute("SELECT settings FROM fin_connections WHERE id=?", (made["connection_id"],)).fetchone()[0]
        )
        assert settings["history_from"] == "2026-01-01"
        assert c.execute("SELECT count(*) FROM fin_money_accounts WHERE kind='card'").fetchone()[0] == 0


def test_an_unfinished_backfill_goes_on_at_once_and_then_polls(books, monkeypatch):
    """A first backfill that needs more steps is due again at once and rings the worker, so the books do not sit a
    poll (15 minutes) with part of the history and no opening; once it ends the next pass is a poll away."""
    fake = FakeMercury()
    for i in range(3):
        fake.txns[f"txn-{i}"] = _txn(f"txn-{i}", "acct-chk", -10.0, "wireFee", day=f"2026-09-0{i + 1}")
    paged = fake.transactions
    monkeypatch.setattr(fake, "transactions", lambda start_after, limit=500, start=None: paged(start_after, 1))
    monkeypatch.setattr(sync, "BACKFILL_PAGES", 1)
    connect(books, fake)

    def state():
        with books.read() as c:
            r = c.execute("SELECT settings, next_sync_at FROM fin_connections").fetchone()
            return bool(json.loads(r[0] or "{}").get("backfilled")), str(r[1])

    rung = sync.BELL.rung
    sync_once(books, fake)
    assert state() == (False, AT) and sync.BELL.rung > rung
    for _ in range(4):
        if state()[0]:
            break
        sync_once(books, fake)
    backfilled, due = state()
    assert backfilled and due > AT
    with books.read() as c:
        assert c.execute("SELECT count(*) FROM fin_feed_txns WHERE provider_id LIKE 'txn-%'").fetchone()[0] == 3
        assert len(_opening(c)) == 2


def test_a_backfill_ends_when_mercury_keeps_naming_a_next_page(books):
    """A list whose end still names a next page that starts the list over: the backfill takes every row in, ends on
    the second page in a row of rows it already has, posts the opening, and Sources says done (importing until then)."""
    fake = FakeMercury()
    for i in range(3):
        fake.txns[f"txn-{i}"] = _txn(f"txn-{i}", "acct-chk", -10.0, "wireFee", day=f"2026-09-0{i + 1}")
    rows = list(fake.txns.values())
    asked = []

    def endless(start_after, limit=500, start=None):
        asked.append(start_after)
        ids = [str(t["id"]) for t in rows]
        start = ids.index(start_after) + 1 if start_after in ids else 0
        chunk = rows[start : start + 2] or rows[:2]  # past the end: the list over again, never an empty page
        return fake._answer(
            "transactions", start_after, {"transactions": chunk, "page": {"nextPage": str(chunk[-1]["id"])}}
        )

    fake.transactions = endless
    connect(books, fake)
    with books.read() as c:
        assert FR.sources(c, OWNER)["groups"][0]["rows"][0]["sync"]["history"] == "importing"
    sync_once(books, fake)
    assert asked == [None, "txn-1", "txn-2", "txn-1"]  # the cursor always moved: the known-rows end, not a stall
    with books.read() as c:
        assert json.loads(c.execute("SELECT settings FROM fin_connections").fetchone()[0]).get("backfilled")
        got = c.execute("SELECT provider_id FROM fin_feed_txns WHERE provider_id LIKE 'txn-%' ORDER BY 1").fetchall()
        assert [r[0] for r in got] == ["txn-0", "txn-1", "txn-2"]
        assert len(_opening(c)) == 2
        assert FR.sources(c, OWNER)["groups"][0]["rows"][0]["sync"]["history"] == "done"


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


def test_a_re_dated_settled_card_charge_moves_its_use_to_the_new_month(books):
    """Round 3 #3: a charge first seen settled in October that Mercury re-dates into November counts against the
    card's allocation in November, not October."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    raw = _txn("txn-c7", "credit-io", -80.0, "creditCardTransaction", day="2026-10-31", cardId="card-eve")
    _arrives(fake, raw, 1, "evt-c7-1")
    sync_once(books, fake, LATER)
    _arrives(fake, {**raw, "createdAt": "2026-11-02T10:00:00Z", "postedAt": "2026-11-02T10:00:00Z"}, 2, "evt-c7-2")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert (_card_use(c, card_id, "2026-10"), _card_use(c, card_id, "2026-11")) == (0, 8_000)
        assert FA.budget_state(c, budget_id, "2026-10-20T12:00:00.000000Z").held == 20_000  # October: all free
        assert FA.budget_state(c, budget_id, "2026-11-20T12:00:00.000000Z").held == 20_000 - 8_000


def test_a_closed_month_card_correction_counts_only_the_change_in_the_open_month(books):
    """Round 4 #1: a September card charge corrected, re-dated or canceled after September closes leaves its use in
    September's rollup and counts only the net change in October, so the card's allocation reserve never frees more
    than the books moved (remaining in October stays put)."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)  # budget 1,000.00; card allocation 200.00
    sync_once(books, fake)
    charge = _txn("txn-c10", "credit-io", -100.0, "creditCardTransaction", day="2026-09-20", cardId="card-eve")
    moved = _txn("txn-c11", "credit-io", -50.0, "creditCardTransaction", day="2026-09-21", cardId="card-eve")
    _arrives(fake, charge, 1, "evt-c10-1")
    _arrives(fake, moved, 1, "evt-c11-1")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        assert close_month(c, "2026-09").status == "committed"
        reopen_rows(c)

    def october(c):
        s = FA.budget_state(c, budget_id, "2026-10-20T12:00:00.000000Z")
        return s.actual, s.held, s.remaining

    def uses(c):
        return [_card_use(c, card_id, m) for m in ("2026-09", "2026-10")]

    with books.read() as c:
        assert october(c) == (0, 20_000, 80_000)
    _arrives(fake, {**charge, "amount": -120.0}, 2, "evt-c10-2")  # 100.00 -> 120.00
    _arrives(fake, {**moved, "createdAt": "2026-10-03T10:00:00Z", "postedAt": "2026-10-03T10:00:00Z"}, 2, "evt-c11-2")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        # October nets +20.00 (reversal and repost) and 0 for the re-date; only those count against the allocation.
        assert uses(c) == [15_000, 2_000]
        assert october(c) == (2_000, 18_000, 80_000)
    _arrives(fake, {**charge, "amount": -130.0}, 3, "evt-c10-3")  # again, same month
    sync_once(books, fake, "2026-10-17T12:30:00.000000Z")
    with books.read() as c:
        assert uses(c) == [15_000, 3_000]
        assert october(c) == (3_000, 17_000, 80_000)
    _arrives(fake, {**charge, "amount": -130.0, "status": "cancelled"}, 4, "evt-c10-4")  # the bank cancels it
    sync_once(books, fake, "2026-10-18T12:30:00.000000Z")
    with books.read() as c:
        assert uses(c) == [15_000, -10_000]
        assert october(c) == (-10_000, 30_000, 80_000)
    # Codex round 5 (a): a later update of the canceled charge changes nothing the books did not.
    _arrives(fake, {**charge, "amount": -130.0, "status": "cancelled", "note": "x"}, 5, "evt-c10-5")
    sync_once(books, fake, "2026-10-18T12:30:00.000000Z")
    with books.read() as c:
        assert uses(c) == [15_000, -10_000] and october(c) == (-10_000, 30_000, 80_000)


def test_card_use_follows_each_entrys_posted_card_line_after_the_card_account_is_remapped(books):
    """Codex round 6 #2: a September charge, September closed, the card program remapped to another liability line,
    then the charge corrected in October: card use reads the card line each entry posted on (old line for the
    reversal, new for the repost), never the current mapping, so October counts +20.00, not +120.00."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)  # budget 1,000.00; card allocation 200.00
    sync_once(books, fake)
    charge = _txn("txn-c14", "credit-io", -100.0, "creditCardTransaction", day="2026-09-20", cardId="card-eve")
    _arrives(fake, charge, 1, "evt-c14-1")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        assert close_month(c, "2026-09").status == "committed"
        reopen_rows(c)
        other = act(c, OWNER, "account_create", {"code": "2110", "name": "Acme card program", "type": "liability"})
        program = str(
            c.execute("SELECT id FROM fin_money_accounts WHERE provider_account_id='credit-io'").fetchone()[0]
        )
        moved = act(
            c, OWNER, "connection_map", {"money_account_id": program, "account_id": str(other.result["account_id"])}
        )
        assert moved.status == "committed", moved
    _arrives(fake, {**charge, "amount": -120.0}, 2, "evt-c14-2")
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert [_card_use(c, card_id, m) for m in ("2026-09", "2026-10")] == [10_000, 2_000]
        s = FA.budget_state(c, budget_id, "2026-10-20T12:00:00.000000Z")
        assert (s.actual, s.held, s.remaining) == (2_000, 18_000, 80_000)
        # The card side is recorded on the line itself (kept by the reversal), not found by position or mapping.
        money = sorted(
            tuple(r)
            for r in c.execute(
                "SELECT a.code, l.amount FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id JOIN fin_accounts a "
                "ON a.id=l.account_id WHERE e.source='card' AND l.role='money'"
            )
        )
        assert money == [("2101", -10_000), ("2101", 10_000), ("2110", -12_000)]


def test_a_re_categorized_row_nets_out_its_teammate_tag_in_the_expenses_rollup(books):
    """Categorize a feed row to Ana, then categorize it again untagged: the reversal carries Ana's tags, so the
    expenses by teammate show $0 for her and the full amount as Unattributed."""
    fake = FakeMercury()
    connect(books, fake)
    fake.txns[str(MERCURY["txn_bank_fee"]["id"])] = dict(MERCURY["txn_bank_fee"])
    sync_once(books, fake)
    with books.transaction() as c:
        fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-fee'").fetchone()[0])
        tagged = act(
            c,
            OWNER,
            "categorize",
            {"feed_id": fid, "account_id": account(c, "6900"), "tags": {"teammate": "human:ana"}},
        )
        assert tagged.status == "committed", tagged
        assert {
            r["key"]: r["amount"] for r in FR.expenses(c, OWNER, "2026-10-01", "2026-10-31", "teammate", at=AT)["rows"]
        }["human:ana"] == 1_500
        untagged = act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6900")})
        assert untagged.status == "committed", untagged
        by_mate = FR.expenses(c, OWNER, "2026-10-01", "2026-10-31", "teammate", at=AT)
        assert {r["key"]: r["amount"] for r in by_mate["rows"]}.get("human:ana", 0) == 0
        assert {r["key"]: r["amount"] for r in by_mate["rows"]}[FR.NONE] == 1_500


def test_an_ignored_teammate_tagged_row_nets_out_and_its_drilldown_shows_the_reversed_pair(books):
    """The ignore path: a row tagged to Ana is ignored (its entry reversed under her tags), then categorized untagged.
    Ana nets to $0 and the full amount is Unattributed; her drill-down lists the reversed original and its reversal
    with their status, so nothing reads as a live $42.10 for her."""
    fake = FakeMercury()
    connect(books, fake)
    fake.txns["txn-coffee"] = {
        **MERCURY["txn_bank_fee"],
        "id": "txn-coffee",
        "amount": -42.10,
        "counterpartyName": "Coffee",
        "kind": "wireFee",
    }
    sync_once(books, fake)
    with books.transaction() as c:
        fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-coffee'").fetchone()[0])
        assert (
            act(
                c,
                OWNER,
                "categorize",
                {"feed_id": fid, "account_id": account(c, "6900"), "tags": {"teammate": "human:ana"}},
            ).status
            == "committed"
        )
        assert act(c, OWNER, "categorize", {"feed_id": fid, "ignore": True}).status == "committed"
        assert act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6900")}).status == "committed"
        by_mate = {
            r["key"]: r["amount"] for r in FR.expenses(c, OWNER, "2026-10-01", "2026-10-31", "teammate", at=AT)["rows"]
        }
        assert by_mate["human:ana"] == 0 and by_mate[FR.NONE] == 4_210
        drill = FR.line_detail(
            c, OWNER, account(c, "6900"), "2026-10-01", "2026-10-31", teammates=("human:ana",), at=AT
        )["entries"]
        assert sorted(e["amount"] for e in drill) == [-4_210, 4_210]
        original = next(e for e in drill if e["amount"] == 4_210)
        reversal = next(e for e in drill if e["amount"] == -4_210)
        assert original["status"] == "reversed" and reversal["status"] == "posted"
        assert reversal["reverses"] == original["entry_id"] and original["reverses"] is None


def test_a_re_categorized_card_charge_still_uses_the_cards_allocation(books):
    """Round 4 #1 (same rule): moving a settled card charge to another line reposts it; its use follows the new entry
    instead of lapsing with the reversed one."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)
    sync_once(books, fake)
    _arrives(fake, _txn("txn-c12", "credit-io", -40.0, "creditCardTransaction", cardId="card-eve"), 1, "evt-c12-1")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-c12'").fetchone()[0])
        assert act(c, OWNER, "categorize", {"feed_id": fid, "account_id": account(c, "6100")}).status == "committed"
        assert FA.budget_state(c, budget_id, "2026-10-20T12:00:00.000000Z").held == 20_000 - 4_000


def test_card_use_follows_the_ledger_across_open_months_and_a_reopened_month(books):
    """Codex round 5 (b) and (c): Sept 100.00 closed, corrected to 120.00 in October, then to 130.00 in November with
    October still open: the books hold Sept +100, Oct -100 (+120 -120), Nov +130, and the card's use is exactly that,
    so November has 70.00 reserved, not 0. Reopening September and correcting again counts where the books post."""
    fake = FakeMercury()
    connect(books, fake)
    budget_id, card_id = _card_for_eve(books, fake)  # budget 1,000.00; card allocation 200.00
    sync_once(books, fake)
    charge = _txn("txn-c13", "credit-io", -100.0, "creditCardTransaction", day="2026-09-20", cardId="card-eve")
    _arrives(fake, charge, 1, "evt-c13-1")
    sync_once(books, fake, LATER)
    with books.transaction() as c:
        assert close_month(c, "2026-09").status == "committed"
        reopen_rows(c)
    _arrives(fake, {**charge, "amount": -120.0}, 2, "evt-c13-2")
    sync_once(books, fake, NEXT_DAY)
    _arrives(fake, {**charge, "amount": -130.0}, 3, "evt-c13-3")
    sync_once(books, fake, "2026-11-02T12:30:00.000000Z")

    def months(c):
        return [_card_use(c, card_id, m) for m in ("2026-09", "2026-10", "2026-11")]

    def remaining(c, at):
        s = FA.budget_state(c, budget_id, at)
        return s.actual, s.held, s.remaining

    with books.read() as c:
        assert months(c) == [10_000, -10_000, 13_000]
        assert remaining(c, "2026-11-20T12:00:00.000000Z") == (13_000, 7_000, 80_000)
    with books.transaction() as c:
        assert act(c, OWNER, "reopen_period", {"month": "2026-09"}).status == "committed"
    _arrives(fake, {**charge, "amount": -90.0}, 4, "evt-c13-4")  # September is open again
    sync_once(books, fake, "2026-11-03T12:30:00.000000Z")
    with books.read() as c:
        # The November entry is reversed in November and the charge reposts on its own September day.
        assert months(c) == [19_000, -10_000, 0]
        assert remaining(c, "2026-11-20T12:00:00.000000Z") == (0, 20_000, 80_000)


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


def test_a_person_ignored_row_is_carried_by_the_opening_so_the_bank_line_is_the_balance(books):
    """Phase 2 #4 (§4.1 opening): a settled credit nobody has posted counts toward the opening, since it will post, so the
    bank line is short of the balance by that credit until it does. Ignoring it posts nothing: the books let go of it, the
    opening takes it, the bank line equals the balance, and the opening keeps its day (the first row the balance holds)."""
    fake = FakeMercury()
    fake.txns["txn-x"] = _txn("txn-x", "acct-chk", 1500.0, "wireFee", day="2026-02-10")
    fake.balances["acct-chk"] = -500.0  # the bank holds -500.00 after the +1,500.00 credit
    connect(books, fake)
    sync_once(books, fake)
    with books.transaction() as c:
        fid, status = c.execute("SELECT id, status FROM fin_feed_txns WHERE provider_id='txn-x'").fetchone()
        assert status == "new", status
        assert ("2026-02-09", "1000", -200_000) in _opening(c)
        assert _checking(c) == -200_000  # the credit is not posted yet: the line is short of the balance
        assert act(c, OWNER, "categorize", {"feed_id": fid, "ignore": True}).status == "committed"
        assert ("2026-02-09", "1000", -50_000) in _opening(c)
        assert _checking(c) == -50_000
        held = c.execute("SELECT balance FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()[0]
        assert _checking(c) == held


def _checking(c) -> int:
    return next(r["balance"] for r in FR.balance_sheet(c, OWNER, at=AT)["assets"] if r["code"] == "1000")


# ------------------------------------------------------------------------------------------------ live Mercury fixes
def test_an_account_name_that_ends_in_its_last_four_keeps_them_once(books):
    assert F.bare_name("Acme Checking ••2222", "2222") == "Acme Checking"
    assert F.bare_name("Acme Checking •• 2222", "2222") == "Acme Checking"
    assert F.bare_name("Acme Checking ...2222", "2222") == "Acme Checking"
    assert F.bare_name("Acme Checking (2222)", "2222") == "Acme Checking"
    assert F.bare_name("Acme Checking ••9999", "2222") == "Acme Checking ••9999"  # another number stays
    assert F.bare_name("Acme 12222", "2222") == "Acme 12222"  # part of a longer number
    assert F.bare_name("••2222", "2222") == "••2222" and F.bare_name("Acme", "") == "Acme"
    fake = FakeMercury()
    chk, sav = MERCURY["accounts"]["accounts"][:2]
    fake.queue["accounts"] = [
        {"accounts": [{**chk, "name": "Acme Checking ••2222"}, {**sav, "nickname": "Reserve ••4444"}]}
    ]
    connect(books, fake)
    with books.read() as c:
        names = {
            str(r[0]): (str(r[1]), str(r[2]))
            for r in c.execute(
                "SELECT m.provider_account_id, m.name, a.name FROM fin_money_accounts m "
                "JOIN fin_accounts a ON a.id=m.account_id WHERE m.kind='bank'"
            )
        }
    assert names["acct-chk"][0] == "Acme Checking" and names["acct-sav"] == ("Reserve", "Reserve ••4444")


def test_a_row_the_bank_failed_shows_only_under_failed_and_a_person_ignored_row_stays(books):
    """A declined charge retried is several rows Mercury failed: out of the default transactions list, listed (with
    Mercury's status) under failed. A row a person ignored is still in the default list."""
    fake = FakeMercury()
    connect(books, fake)
    for i, status in enumerate(("failed", "blocked", "cancelled", "reversed")):
        fake.txns[f"txn-x{i}"] = _txn(
            f"txn-x{i}", "acct-chk", -40.0, "debitCardTransaction", status=status, counterpartyName="Acme Ads"
        )
    fake.txns["txn-fee"] = dict(MERCURY["txn_bank_fee"])
    sync_once(books, fake)
    with books.transaction() as c:
        fee = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id='txn-fee'").fetchone()[0])
        assert act(c, OWNER, "categorize", {"feed_id": fee, "ignore": True}).status == "committed"
    with books.read() as c:
        listed = FR.transactions(c, OWNER, source="feed", at=LATER)["rows"]
        assert [(r["counterparty"], r["status"]) for r in listed] == [("Mercury", "ignored")]
        failed = FR.transactions(c, OWNER, status="failed", at=LATER)["rows"]
        assert sorted(r["provider_status"] for r in failed) == ["blocked", "cancelled", "failed", "reversed"]
        assert all(r["status"] == "ignored" for r in failed)
        assert [r["id"] for r in FR.transactions(c, OWNER, status="ignored", at=LATER)["rows"]] == [fee]
        assert FR.transactions(c, OWNER, q="acme ads", at=LATER)["rows"] == []


def _bank_line(c, at=LATER):
    return next(r for r in FR.balance_sheet(c, OWNER, at=at)["assets"] if r["code"] == "1000")["balance"]


def test_history_arriving_late_and_out_of_order_through_events_still_meets_the_balance(books):
    """A backfill that ends early (one short page) and gets the rest of the history through the Events API, newest
    first: every row Mercury had posted when the opening read the balance is given back, whatever its date."""
    fake = FakeMercury()  # checking holds 125,250.50 today
    connect(books, fake)
    fake.queue["events"] = [{"events": []}]  # no newest event: catch-up reads from the start
    sync_once(books, fake)
    with books.read() as c:
        assert _bank_line(c) == 12_525_050
    rows = [_txn(f"old-{i}", "acct-chk", -100.0, "wireFee", day=f"2026-09-0{i}") for i in (3, 1, 2)]
    for i, raw in enumerate(rows):
        fake.txns[str(raw["id"])] = raw
        fake.events_list.append(
            {
                "id": f"evt-{i}",
                "resourceType": "transaction",
                "resourceId": raw["id"],
                "operationType": "create",
                "resourceVersion": 1,
            }
        )
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert c.execute("SELECT count(*) FROM fin_feed_txns WHERE provider_id LIKE 'old-%'").fetchone()[0] == 3
        assert _bank_line(c) == 12_525_050
        assert _opening(c)[0][0] == "2025-12-31"  # an empty history cut at Jan 1 opens the day before it


def test_an_account_with_no_balance_when_the_backfill_ended_gets_its_opening_once_later(books):
    """No balance read at the end of the backfill: the next pass that reads one makes the opening, once; after that
    the opening never reads the balance again (a gap the bank has and the feed lacks stays for reconciliation)."""
    fake = FakeMercury()
    fake.txns["txn-old"] = _txn("txn-old", "acct-chk", -1000.0, "wireFee", day="2026-09-03")
    fake.balances["acct-chk"] = None
    connect(books, fake)
    sync_once(books, fake)
    with books.read() as c:
        assert _opening(c) == []
    del fake.balances["acct-chk"]  # 125,250.50
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert _opening(c) == [("2026-09-02", "1000", 12_625_050), ("2026-09-02", "3900", -12_625_050)]
    fake.balances["acct-chk"] = 1.0  # the bank moves with no row: the opening stays
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _opening(c) == [("2026-09-02", "1000", 12_625_050), ("2026-09-02", "3900", -12_625_050)]
    with books.transaction() as c:  # a connection from before the list: its opening counts
        row = c.execute("SELECT id, settings FROM fin_connections").fetchone()
        conf = {k: v for k, v in json.loads(row[1]).items() if k not in ("opened", "opened_at")}
        c.execute("UPDATE fin_connections SET settings=? WHERE id=?", (json.dumps(conf), row[0]))
    fake.balances["acct-chk"] = 2.0
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _opening(c) == [("2026-09-02", "1000", 12_625_050), ("2026-09-02", "3900", -12_625_050)]


def test_late_history_keeps_moving_an_opening_it_brought_to_zero(books):
    """A $100 opening, then history Mercury already held: +$100 (the opening goes to 0, no entry) and -$50. The opening
    is $50, so with both rows the bank line is Mercury's $100."""
    fake = FakeMercury()
    fake.balances["acct-chk"] = 100.0
    connect(books, fake)
    fake.queue["events"] = [{"events": []}]
    sync_once(books, fake)
    rows = [
        _txn("old-in", "acct-chk", 100.0, "externalTransfer", day="2026-09-02"),
        _txn("old-out", "acct-chk", -50.0, "wireFee", day="2026-09-01"),
    ]
    for i, raw in enumerate(rows):
        fake.txns[str(raw["id"])] = raw
        fake.events_list.append(
            {
                "id": f"evt-{i}",
                "resourceType": "transaction",
                "resourceId": raw["id"],
                "operationType": "create",
                "resourceVersion": 1,
            }
        )
    sync_once(books, fake, LATER)
    with books.read() as c:
        rows = c.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM fin_feed_txns WHERE provider_id LIKE 'old-%'"
        ).fetchone()[0]
        assert rows == 5_000  # both taken in (one may wait for review before it posts)
        # Mercury's balance held both (posted before it read it): both net into the opening, which stays the day before
        # history_from (Jan 1) in either order the rows arrive.
        assert _opening(c) == [("2025-12-31", "1000", 5_000), ("2025-12-31", "3900", -5_000)]


def test_an_older_connection_whose_opening_went_to_zero_gets_it_back_from_the_balance_once(books):
    """A connection from before `opened` was kept, whose opening an older pass brought to 0 (reversed, no live entry):
    the next pass makes it again from the balance, once."""
    fake = FakeMercury()
    fake.txns["txn-old"] = _txn("txn-old", "acct-chk", -1000.0, "wireFee", day="2026-09-03")
    connect(books, fake)
    sync_once(books, fake)
    from backend.modules.finance.finance import banking
    from backend.modules.finance.finance.context import load

    with books.transaction() as c:
        made = _opening(c)
        ctx = load(c, AT)
        money = c.execute("SELECT * FROM fin_money_accounts WHERE provider_account_id='acct-chk'").fetchone()
        banking.set_opening(ctx, money, 0, "2026-09-02")
        row = c.execute("SELECT id, settings FROM fin_connections").fetchone()
        conf = {k: v for k, v in json.loads(row[1]).items() if k not in ("opened", "opened_at")}
        c.execute("UPDATE fin_connections SET settings=? WHERE id=?", (json.dumps(conf), row[0]))
        assert _opening(c) == []
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert _opening(c) == made
    fake.balances["acct-chk"] = 1.0
    sync_once(books, fake, NEXT_DAY)
    with books.read() as c:
        assert _opening(c) == made


def test_card_payments_taken_in_before_they_could_pair_pair_on_a_later_pass(books, monkeypatch):
    """Both sides of an IO autopay taken in by a release that could not pair them (bank side on Other, card side
    waiting): the next due pass pairs them as a transfer. One with two possible bank sides still waits."""
    from backend.modules.finance.finance import banking

    fake = FakeMercury()
    connect(books, fake)
    with books.read() as c:
        cards = str(
            c.execute(
                "SELECT a.code FROM fin_money_accounts m JOIN fin_accounts a ON a.id=m.account_id "
                "WHERE m.provider_account_id='credit-io'"
            ).fetchone()[0]
        )
    fake.txns["old-out"] = _txn("old-out", "acct-chk", -105.5, "other", day="2026-10-01")
    fake.txns["old-in"] = _txn("old-in", "credit-io", 105.5, "other", day="2026-10-01")
    fake.txns["amb-a"] = _txn("amb-a", "acct-chk", -7.0, "other", day="2026-10-05")
    fake.txns["amb-b"] = _txn("amb-b", "acct-chk", -7.0, "other", day="2026-10-05")
    fake.txns["amb-in"] = _txn("amb-in", "credit-io", 7.0, "other", day="2026-10-05")
    with monkeypatch.context() as m:
        m.setattr(banking, "_card_payment", lambda *a: False)  # the release before pairing
        m.setattr(banking, "pair_card_payments", lambda *a: 0)
        sync_once(books, fake)
    with books.read() as c:
        assert _row(c, "old-in")[1] is None and ("6900", 10_550) in _codes(c, _row(c, "old-out")[1])
    sync_once(books, fake, LATER)
    with books.read() as c:
        entry = _row(c, "old-in")[1]
        assert entry and tuple(_row(c, "old-out")) == ("posted", entry)
        assert _codes(c, entry) == sorted([("1000", -10_550), (cards, 10_550)])
        assert _row(c, "amb-in")[1] is None


def test_a_mirror_leaves_both_sides_of_a_card_payment_for_the_provider(books):
    """Mirrored books: an IO autopay's bank and card sides wait for the provider's entries. The later pass pairs
    nothing and writes no local transfer."""
    from backend.modules.finance.finance.store import ledger as SL

    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        c.execute(
            "INSERT INTO fin_connections(id, provider, purpose, created_at, created_by, name) "
            "VALUES('conn-books','quickbooks','books',?,?,'Acme books')",
            (LATER, "human:owner"),
        )
        SL.set_book_mode(c, SL.book(c).id, "mirror", "conn-books")
    fake.txns["pay-out"] = _txn("pay-out", "acct-chk", -105.5, "other", day="2026-10-01")
    fake.txns["pay-in"] = _txn("pay-in", "credit-io", 105.5, "other", day="2026-10-01")
    sync_once(books, fake)
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert _row(c, "pay-out")[1] is None and _row(c, "pay-in")[1] is None
        assert c.execute("SELECT COUNT(*) FROM fin_entries WHERE source='bank'").fetchone()[0] == 0


def test_names_made_before_bare_names_lose_the_doubled_last_four_on_the_next_pass(books):
    """A money account named with its own last four, and the line Finance made from that name, come back bare on the
    next pass; a line a person renamed keeps its name."""
    fake = FakeMercury()
    connect(books, fake)
    with books.transaction() as c:
        rows = c.execute(
            "SELECT m.id, m.name, m.last4, m.account_id, a.code FROM fin_money_accounts m JOIN "
            "fin_accounts a ON a.id=m.account_id WHERE m.kind='bank' AND a.code<>'1000' AND m.last4 "
            "IS NOT NULL ORDER BY m.id"
        ).fetchall()
        assert rows
        mid, name, four, line = str(rows[0][0]), str(rows[0][1]), str(rows[0][2]), str(rows[0][3])
        c.execute("UPDATE fin_money_accounts SET name=? WHERE id=?", (f"{name} ••{four}", mid))
        c.execute("UPDATE fin_accounts SET name=? WHERE id=?", (f"{name} ••{four} ••{four}", line))
    sync_once(books, fake)
    with books.transaction() as c:
        assert c.execute("SELECT name FROM fin_money_accounts WHERE id=?", (mid,)).fetchone()[0] == name
        assert c.execute("SELECT name FROM fin_accounts WHERE id=?", (line,)).fetchone()[0] == f"{name} ••{four}"
        c.execute("UPDATE fin_money_accounts SET name=? WHERE id=?", (f"{name} ••{four}", mid))
        c.execute("UPDATE fin_accounts SET name='Reserve' WHERE id=?", (line,))
    sync_once(books, fake, LATER)
    with books.read() as c:
        assert c.execute("SELECT name FROM fin_money_accounts WHERE id=?", (mid,)).fetchone()[0] == name
        assert c.execute("SELECT name FROM fin_accounts WHERE id=?", (line,)).fetchone()[0] == "Reserve"


def test_a_bank_row_ok_names_its_amount_who_and_day_so_two_read_apart(books):
    """TIDY's walkthrough: five "Bot bookkeeping over $5,000" OKs each read "Post a feed row to 2390 Shareholder loans"
    and "OK this in Finance?". What a row's action does now says its amount, who it was with and its day, and that is
    the ask's own line (finance/store/tico.ok_line), so two rows to the same account read apart."""
    from backend.modules.finance.finance.store import tico

    fake = FakeMercury()
    connect(books, fake)
    for key in ("txn_bank_fee", "txn_deposit"):
        fake.txns[str(MERCURY[key]["id"])] = dict(MERCURY[key])
    sync_once(books, fake)
    said = {}
    with books.transaction() as c:
        for provider in ("txn-dep", "txn-fee"):
            fid = str(c.execute("SELECT id FROM fin_feed_txns WHERE provider_id=?", (provider,)).fetchone()[0])
            for ignore in (False, True):
                body = {"feed_id": fid, "account_id": account(c, "6900"), **({"ignore": True} if ignore else {})}
                tried = act(c, OWNER, "categorize", body, dry_run=True)
                said[provider, ignore] = str(tried.impact["summary"])
    assert said["txn-dep", False].startswith("Post the 500.00 USD bank row from Acme Customer on 2026-10-13 to 6900 ")
    assert said["txn-fee", False].startswith("Post the 15.00 USD bank row to Mercury on 2026-10-12 to 6900 ")
    assert said["txn-dep", True] == "Ignore the 500.00 USD bank row from Acme Customer on 2026-10-13"
    line = tico.ok_line(said["txn-dep", False] + "; Bot bookkeeping over $5,000")
    first, rest = line.split("\n", 1)
    assert first == "OK in Finance: " + said["txn-dep", False] + "; Bot bookkeeping over $5,000?"
    assert rest == "It is done once you OK it."
    # The line is a bounded, safe projection of the plan's words; the bound preview keeps the exact action.
    long = "Post " + "the very long payee name " * 10
    assert tico.ok_line(long).split("\n")[0] == f"OK in Finance: {long.strip()}?"
    longer = tico.ok_line("Post " + "the very long payee name " * 40).split("\n")[0]
    assert len(longer) <= len("OK in Finance: ?") + tico.LINE_WORDS_MAX and longer.endswith("\u2026?")
    assert tico.ok_line("") == tico.OK_LINE


def test_a_recipient_name_with_a_path_or_a_key_never_reaches_the_ok_line_as_written():
    """A caller names the recipient: an s3:// link, a local path or a key in that name is marked on the ask's line
    (finance/store/tico.ok_line), which then passes the shared ask checks a bot's line does (hubdb_text.plain_ask_refusal
    with `plan`). The exact name stays in the OK's bound content."""
    from backend import hubdb_text
    from backend.modules.finance.finance.store import tico

    key = "sk-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9fG1hJ"
    line = tico.ok_line(f"Add recipient s3://books/payees.csv /Users/ana/secrets/vendor.txt {key} for 500.00 USD")
    assert "s3://" not in line and "/Users/ana" not in line and key not in line
    assert line.startswith("OK in Finance: Add recipient \u2026 \u2026 [key removed] for 500.00 USD?")
    assert hubdb_text.plain_ask_refusal(line, plan=True) == ""
    # Without the projection, the same words are refused even as a plan's line: no key, and the shared bound.
    assert hubdb_text.plain_ask_refusal(f"OK in Finance: {key}?", plan=True) != ""
    assert hubdb_text.plain_ask_refusal("x" * (hubdb_text.ASK_MAX_CHARS + 1), plan=True) != ""


def test_feed_reads_of_many_rows_carry_every_column_but_the_providers_raw_record(books):
    """feed_page, unposted_rows, feed_window and open_feed_rows read thousands of rows: each leaves out `raw` (the
    provider's whole record, which none of their callers read) and keeps every other column, so a column added to
    fin_feed_txns later is not silently missing from them."""
    from backend.modules.finance.finance.store import banking as SK
    from backend.modules.finance.finance.store import ledger as SL
    from backend.tests.helpers.finance_watch import _bot_card_charges

    with books.transaction() as c:
        c.execute("INSERT INTO bots(id, slug, state) VALUES('quiet', 'quiet', 'active')")
        _bot_card_charges(c, "quiet", "card_quiet", ("2026-10-01", "2026-10-02"))
        money = str(c.execute("SELECT money_account_id FROM fin_cards WHERE id='card_quiet'").fetchone()[0])
        c.execute("UPDATE fin_feed_txns SET status='covered' WHERE txn_date='2026-10-01'")
        columns = [str(r[1]) for r in c.execute("PRAGMA table_info(fin_feed_txns)")]
        book = SL.book(c)
        assert book is not None
        reads = {
            "feed_page": SK.feed_page(c, before=None, most=10, money_account_ids=[money]),
            "unposted_rows": SK.unposted_rows(c, money),
            "feed_window": SK.feed_window(c, money, "2026-10-31"),
            "open_feed_rows": SK.open_feed_rows(c, book.id),
        }
    assert list(SK.FEED_SLIM_COLUMNS) == [k for k in columns if k != "raw"]
    for name, rows in reads.items():
        assert rows, name
        assert all(list(r.keys()) == list(SK.FEED_SLIM_COLUMNS) for r in rows), name
