"""Finance reads that used to repeat or hold the writer, each deciding exactly as before: a Stripe payout's clearing
found by its source id (exact or suffixed) through the source index, the waiting money-in rows through their own index,
a statement's duplicates matched by amount buckets one for one, a statement's review read in a snapshot, a cold brief
on one Ctx and stopping once its lines are full, budgets that share their reads, a Brex replay of rows already in that
takes no writer, and a Mercury page committed in chunks."""

import base64
import json
import random
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any

import pytest

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import brex_sync, budgeting, sync
from backend.modules.finance.finance import brief as BR
from backend.modules.finance.finance import context as FC
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import statement_upload as SU
from backend.modules.finance.finance.core import statement_files as SF
from backend.modules.finance.finance.core.errors import FinanceError
from backend.modules.finance.finance.core.merchant import merchant_key
from backend.modules.finance.finance.store import banking as SK
from backend.modules.finance.finance.store import ledger as SL
from backend.tests.helpers.api import headers
from backend.tests.helpers.finance_brex import CASH, FakeBrex, brex_pass, card_txn, cash_txn, connect_brex
from backend.tests.helpers.finance_fixtures import (
    AT,
    OWNER,
    FakeMercury,
    account,
    act,
    books,
    connect,
    finance_template,
)
from backend.tests.helpers.finance_fixtures import budget, spend, store

__all__ = ["books", "finance_template", "store"]  # pytest fixtures


@contextmanager
def statements(c: sqlite3.Connection) -> Generator[list[str]]:
    seen: list[str] = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _plans(c: sqlite3.Connection, sql: str) -> list[str]:
    return [str(p[3]) for p in c.execute("EXPLAIN QUERY PLAN " + sql)]


def _book(c: sqlite3.Connection) -> str:
    book = SL.book(c)
    assert book is not None
    return book.id


def _money(c: sqlite3.Connection, kind: str, code: str = "1000") -> str:
    mid = SL.new_id()
    c.execute(
        "INSERT INTO fin_money_accounts(id, book_id, kind, name, account_id, created_at, created_by) "
        "VALUES(?,?,?,?,?,?,?)",
        (mid, _book(c), kind, f"{kind} {mid[:4]}", account(c, code), AT, OWNER),
    )
    return mid


def _feed(c: sqlite3.Connection, money: str, **row: object) -> str:
    fid = str(row.pop("id", SL.new_id()))
    values: dict[str, object] = {
        "id": fid,
        "money_account_id": money,
        "provider_id": fid,
        "txn_date": "2026-10-05",
        "amount": 1_000,
        "currency": "USD",
        "status": "new",
        "created_at": AT,
        "created_by": OWNER,
        **row,
    }
    cols = sorted(values)
    c.execute(
        f"INSERT INTO fin_feed_txns({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [values[k] for k in cols]
    )
    return fid


def _entry(c: sqlite3.Connection, source_id: str, *, source: str = "bank", status: str = "posted") -> None:
    c.execute(
        "INSERT INTO fin_entries(id, book_id, entry_date, source, source_id, status, created_at, created_by) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (SL.new_id(), _book(c), "2026-10-06", source, source_id, status, AT, OWNER),
    )


def test_a_stripe_payouts_clearing_is_found_by_exact_or_suffixed_source_id_through_the_source_index(books):
    """A payout clears when a posted bank entry's source id is `stripe:clear:<id>` or that and `:<suffix>`; a reversed
    one, another source, or an id that only starts the same way (a longer row id, `;`) does not. Both reads seek
    fin_entries_source on the source id rather than walking the book's bank entries."""
    with books.transaction() as c:
        stripe = _money(c, "stripe")
        shapes = {
            "none": [],
            "exact": [("bank", "stripe:clear:{f}", "posted")],
            "reposted": [("bank", "stripe:clear:{f}:2026-10-07T00:00:00Z", "posted")],
            "reposted_again": [("bank", "stripe:clear:{f}:2026-10-07T00:00:00Z:2", "posted")],
            "bare_colon": [("bank", "stripe:clear:{f}:", "posted")],
            "reversed": [("bank", "stripe:clear:{f}", "reversed")],
            "other_source": [("card", "stripe:clear:{f}", "posted")],
            "longer_id": [("bank", "stripe:clear:{f}x", "posted"), ("bank", "stripe:clear:{f}x:1", "posted")],
            "semicolon": [("bank", "stripe:clear:{f};1", "posted")],
        }
        rows: dict[str, str] = {}
        for n, (name, made) in enumerate(shapes.items()):
            fid = _feed(c, stripe, id=f"po_{name}", kind="payout", status="posted", txn_date=f"2026-10-{n + 1:02d}")
            rows[name] = fid
            for source, sid, status in made:
                _entry(c, sid.format(f=fid), source=source, status=status)
        cleared = {"exact", "reposted", "reposted_again", "bare_colon"}
        assert {n for n, f in rows.items() if SK.stripe_cleared(c, f)} == cleared
        transit = SK.stripe_transit(c, _book(c), start="2026-10-01", end="2026-10-31", amount=None, most=50)
        assert [str(r["id"]) for r in transit] == [f for n, f in rows.items() if n not in cleared]
        book = _book(c)
        with statements(c) as seen:
            SK.stripe_cleared(c, rows["exact"])
            SK.stripe_transit(c, book, start="2026-10-01", end="2026-10-31", amount=None, most=50)
        for sql in seen:
            plan = _plans(c, sql)
            assert any("fin_entries_source (source=? AND source_id=?)" in p for p in plan), plan
            assert any("fin_entries_source (source=? AND source_id>? AND source_id<?)" in p for p in plan), plan
            assert not [p for p in plan if "fin_entries_date" in p or p.startswith("SCAN e")], plan


def test_the_money_in_rows_waiting_for_a_card_payment_seek_their_own_index(books):
    """Only the settled, unposted money-in rows with no card, request or reconciliation are read, through the partial
    index on them, not by walking the account's whole history."""
    with books.transaction() as c:
        bank = _money(c, "bank")
        waiting = _feed(c, bank, amount=5_000, txn_date="2026-10-03")
        also = _feed(c, bank, amount=7_000, txn_date="2026-10-02", request_id="")
        _feed(c, bank, amount=-5_000)  # money out
        _feed(c, bank, amount=5_000, pending=1)
        _feed(c, bank, amount=5_000, status="posted")
        _feed(c, bank, amount=5_000, request_id="req-1")
        _feed(c, bank, amount=5_000, reconciliation_id="rec-1")
        assert [str(r["id"]) for r in SK.waiting_credits(c, bank)] == [also, waiting]
        with statements(c) as seen:
            SK.waiting_credits(c, bank)
        (sql,) = seen
        assert _plans(c, sql) == ["SEARCH fin_feed_txns USING INDEX fin_feed_txns_waiting_credit (money_account_id=?)"]


def _old_duplicates(c: sqlite3.Connection, money: str, gl: str, parsed: SF.Parsed) -> set[str]:
    """The nested scan `_judge` replaced: each file row against the whole window, first match one for one."""
    rows = parsed.rows
    spans = [parsed.facts.start, parsed.facts.end, *(r.date for r in rows)]
    lo = (date.fromisoformat(min(spans)) - timedelta(days=1)).isoformat()
    hi = (date.fromisoformat(max(spans)) + timedelta(days=1)).isoformat()
    feed = c.execute(
        "SELECT * FROM fin_feed_txns WHERE money_account_id=? AND txn_date BETWEEN ? AND ? ORDER BY txn_date, id",
        (money, lo, hi),
    ).fetchall()
    journal = c.execute(
        "SELECT l.entry_date, l.amount, e.memo FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id WHERE "
        "e.book_id=? AND l.account_id=? AND l.entry_date BETWEEN ? AND ? AND e.status='posted' AND e.reverses_id IS "
        "NULL AND e.source IN ('manual','import') ORDER BY l.entry_date, l.id",
        (_book(c), gl, lo, hi),
    ).fetchall()
    duplicate: set[str] = set()
    taken_feed: set[str] = set()
    taken_lines: set[int] = set()
    for r in rows:
        hit = SK.feed_row(c, money, SU.UPLOAD_PROVIDER + r.external_id)
        if hit is not None:
            duplicate.add(r.external_id)
            taken_feed.add(str(hit["id"]))
    for r in rows:
        key = merchant_key(r.description)
        if r.external_id in duplicate:
            continue
        keys = SU._feed_keys  # noqa: SLF001 - the rule both scans share
        f = next(
            (
                f
                for f in feed
                if str(f["id"]) not in taken_feed
                and int(f["amount"]) == r.amount
                and SU._near(r.date, str(f["txn_date"]))  # noqa: SLF001 - the rule both scans share
                and (key in keys(f) if key else not keys(f))
            ),
            None,
        )
        if f is not None:
            taken_feed.add(str(f["id"]))
            duplicate.add(r.external_id)
            continue
        i = next(
            (
                i
                for i, line in enumerate(journal)
                if i not in taken_lines
                and int(line["amount"]) == r.amount
                and SU._near(r.date, str(line["entry_date"]))  # noqa: SLF001 - the rule both scans share
                and merchant_key(str(line["memo"] or "")) == key
            ),
            None,
        )
        if i is not None:
            taken_lines.add(i)
            duplicate.add(r.external_id)
    return duplicate


def test_a_statements_duplicates_are_the_ones_the_full_scan_found_one_for_one(books):
    """Many rows of few amounts, days a day apart and repeated merchants: the amount buckets pick the same feed row or
    journal line for each file row as the scan over the whole window, in the same order, each used once, and a row an
    upload put in matches by its file id first."""
    rng = random.Random(7)
    merchants = ["ACME CLOUD", "GLOBEX", "INITECH", ""]
    amounts = [-1_200, -3_400, 5_000]
    with books.transaction() as c:
        money = _money(c, "bank")
        gl = account(c, "1000")
        for n in range(60):
            text = rng.choice(merchants)
            _feed(
                c,
                money,
                txn_date=f"2026-10-{rng.randint(1, 9):02d}",
                amount=rng.choice(amounts),
                counterparty=text,
                description=text,
                vendor_key=merchant_key(text) if rng.random() < 0.3 else "",
                provider_id=f"{SU.UPLOAD_PROVIDER}u{n}" if n % 10 == 0 else f"sync-{n}",
            )
        for _ in range(12):
            amount = rng.choice(amounts)
            made = act(
                c,
                OWNER,
                "journal",
                {
                    "date": f"2026-10-{rng.randint(1, 9):02d}",
                    "memo": rng.choice(merchants) or "Cash",
                    "lines": [
                        {"account_id": gl, "amount": amount},
                        {"account_id": account(c, "6100"), "amount": -amount},
                    ],
                },
            )
            assert made.status == "committed", made
        rows = tuple(
            SF.Row(
                date=f"2026-10-{rng.randint(2, 8):02d}",
                amount=rng.choice(amounts),
                description=rng.choice(merchants),
                external_id=f"u{n}",
            )
            for n in range(120)
        )
        facts = SF.Facts("csv", "2026-10-01", "2026-10-09", None, None, False, None, False, "file")
        parsed = SF.Parsed(rows, facts)
        want = _old_duplicates(c, money, gl, parsed)
        ctx = FC.load(c, AT)
        got = {
            j.row.external_id
            for j in SU._judge(ctx, OWNER, SK.get(c, "fin_money_accounts", money), gl, parsed)  # noqa: SLF001 - the matcher itself
            if j.status == SU.DUPLICATE
        }
    assert 20 < len(want) < len(rows), "the file has both new rows and duplicates of each kind"
    assert got == want


def test_a_statement_review_reads_in_a_snapshot_and_its_token_is_checked_again_in_the_write(books):
    """The review (parse, match, tie-out) runs on a read connection; storing its token checks the reviewer again, so a
    reviewer who lost the book right since gets no token."""
    with books.transaction() as c:
        money = _money(c, "bank")
    csv = "Date,Description,Amount\n2026-10-02,ACME CLOUD,-12.00\n2026-10-03,GLOBEX,50.00\n"
    payload = {"money_account_id": money, "file": base64.b64encode(csv.encode()).decode()}
    with books.read_transaction() as c:
        done = SU.review(FC.load(c, AT), OWNER, payload)
    assert done.shown["new"] == 2 and done.money_account_id == money
    with books.transaction() as c:
        kept = SU.keep(FC.load(c, AT), OWNER, done)
        assert kept["token"] and kept["rows"] == done.shown["rows"]
        assert c.execute("SELECT COUNT(*) FROM fin_statement_previews").fetchone()[0] == 1
    with books.transaction() as c, pytest.raises(FinanceError):
        SU.keep(FC.load(c, AT), "human:gus", done)
    with books.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_statement_previews").fetchone()[0] == 1


def _accounts_reads(seen: list[str]) -> int:
    return sum(1 for s in seen if s.startswith("SELECT * FROM fin_accounts WHERE book_id="))


def test_a_cold_brief_loads_the_book_once_and_reads_no_watch_once_its_lines_are_full(books, monkeypatch):
    """Every read the brief makes (budgets, cash, burn, the P&L under them, Watch's spend reports) shares one Ctx at
    the brief's time. With six lines before Watch, Watch is not read at all, and the lines are those it gave before."""
    with books.transaction() as c:
        made = act(c, OWNER, "budget_create", {"name": "Software", "account_id": account(c, "6100"), "amount": 10**6})
        assert made.status == "committed", made
        soft = str(made.result["budget_id"])
        web: dict[str, object] = {
            "name": "Web",
            "account_id": account(c, "6100"),
            "team": "web",
            "parent_id": soft,
            "amount": 10**5,
        }
        assert act(c, OWNER, "budget_create", web).status == "committed"
        assert act(c, OWNER, "budget_update", {"budget_id": budget(c, "CI"), "amount": 10**5}).status == "committed"
        spend(c, "6100", 25_000, day="2026-10-10")
    watched: list[str] = []
    real_watch = FR.watch_findings
    monkeypatch.setattr(FR, "watch_findings", lambda c, who, at: watched.append(who) or real_watch(c, who, at))
    with books.read_transaction() as c, statements(c) as seen:
        lines = BR.compute(c, OWNER, AT)
    assert len(lines) == BR.MAX_LINES and lines[3].startswith("Unattributed") and lines[4].startswith("Cash")
    assert watched == [], "Watch's line would be past the sixth"
    assert _accounts_reads(seen) == 1, "one Ctx for every read at the brief's time"
    with books.read_transaction() as c:
        monkeypatch.setattr(BR, "shared", lambda c, at: _no_scope())
        assert BR.compute(c, OWNER, AT) == lines


@contextmanager
def _no_scope() -> Generator[None]:
    yield


def test_a_shared_ctx_is_only_for_its_own_connection_and_time_and_ends_with_its_scope(books):
    with books.read() as c, books.read() as other:
        with FC.shared(c, AT):
            one = FC.load(c, AT)
            assert FC.load(c, AT) is one
            assert FC.load(c, "2026-10-15T13:00:00.000000Z") is not one
            assert FC.load(c) is not one
            assert FC.load(other, AT) is not one
        assert FC.load(c, AT) is not one


def test_an_on_demand_brief_that_keeps_moving_answers_from_a_snapshot_and_stores_nothing(books, monkeypatch):
    """When the brief moves under both tries, the answer comes from one more snapshot and is not stored: nothing is
    worked out under the write lock."""
    with books.transaction() as c:
        soft = account(c, "6100")
        assert act(c, OWNER, "budget_create", {"name": "Software", "account_id": soft, "amount": 10_000}).status
        spend(c, "6100", 25_000, day="2026-10-10")
    real, writing = BR.compute, []

    def moving(c, reader, at):
        writing.append(bool(getattr(c, "write_transaction", False)))
        lines = real(c, reader, at)
        with books.transaction() as w:  # someone stores a brief while these lines are worked out
            w.execute("DELETE FROM fin_briefs")
            w.execute(
                "INSERT INTO fin_briefs(reader, fingerprint, lines, as_of, changed_since, view_version, created_at, "
                "delivered_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                (OWNER, f"other-{len(writing)}", "[]", "2026-10-14T00:00:00.000000Z", None, 0, AT, ""),
            )
        return lines

    monkeypatch.setattr(BR, "compute", moving)
    got = BR.on_demand(books, OWNER, at=AT)
    assert writing == [False, False, False]
    assert got["lines"] and got["as_of"] == AT and got["changed_since"] == "2026-10-14T00:00:00.000000Z"
    with books.read() as c:
        assert c.execute("SELECT fingerprint FROM fin_briefs").fetchone()[0] == "other-3", "the answer was not stored"


def _payroll_budgets(c: sqlite3.Connection) -> None:
    """Other expenses over a private payroll line with a person's 4,000 on it, budgets of one period over it (the whole
    line, the payroll line, a teammate's, a team's) and one elsewhere; a reader with the P&L but not payroll detail."""
    payroll = str(
        act(
            c,
            OWNER,
            "account_create",
            {"code": "6910", "name": "Payroll", "type": "expense", "parent_id": account(c, "6900")},
        ).result["account_id"]
    )
    assert act(c, OWNER, "private_lines_set", {"account_id": payroll, "others_see": "totals"}).status == "committed"
    made = act(
        c, OWNER, "budget_create", {"name": "Other expenses", "account_id": account(c, "6900"), "amount": 90_000}
    )
    assert made.status == "committed", made
    other = str(made.result["budget_id"])
    made = act(
        c, OWNER, "budget_create", {"name": "Payroll", "account_id": payroll, "amount": 20_000, "parent_id": other}
    )
    assert made.status == "committed", made
    eve: dict[str, object] = {"name": "Eve", "account_id": payroll, "teammate": "human:eve", "amount": 10_000}
    assert act(c, OWNER, "budget_create", {**eve, "parent_id": str(made.result["budget_id"])}).status == "committed"
    cloud: dict[str, object] = {"name": "Cloud", "account_id": account(c, "6100"), "amount": 10_000}
    assert act(c, OWNER, "budget_create", cloud).status == "committed"
    for day, who in (("2026-10-03", "human:eve"), ("2026-08-20", "human:eve"), ("2026-10-05", "")):
        posted = act(
            c,
            OWNER,
            "journal",
            {
                "date": day,
                "memo": "Payroll",
                "lines": [
                    {"account_id": payroll, "amount": 4_000, **({"tags": {"teammate": who}} if who else {})},
                    {"account_id": account(c, "1000"), "amount": -4_000},
                ],
            },
        )
        assert posted.status == "committed", posted
    spend(c, "6900", 2_500, day="2026-10-04")
    assert act(c, OWNER, "view_grant", {"subject": "human:gus", "what": "pnl"}).status == "committed"


def _rollup_reads(seen: list[str]) -> int:
    return sum(1 for s in seen if s.startswith("SELECT day, account_id, tagset, team, teammate, vendor, amount"))


def test_budgets_read_together_match_each_read_alone_and_read_a_private_quarter_once(books, monkeypatch):
    """One memo between a viewer's budgets: the figures, the exclusion of each budget, and the list's are the same as
    each budget read on its own, and the fiscal quarter the private budgets share is read once."""
    connect(books, FakeMercury())
    with books.transaction() as c:
        _payroll_budgets(c)
    together: dict[str, Any] = {}
    with books.read_transaction() as c:
        for who in (OWNER, "human:gus"):
            with statements(c) as seen:
                together[who] = FR.budgets(c, who, at=AT)
            if who == "human:gus":
                assert _rollup_reads(seen) == 1, seen
    monkeypatch.setattr(budgeting, "shared_reads", lambda view: lambda: budgeting.Netted(view))
    with books.read_transaction() as c:
        for who in (OWNER, "human:gus"):
            with statements(c) as seen:
                alone = FR.budgets(c, who, at=AT)
            assert alone == together[who], who
            if who == "human:gus":
                assert _rollup_reads(seen) > 1, "each budget over payroll read the quarter on its own"
    assert {r["name"]: r["state"]["actual"] for r in together[OWNER]["budgets"]}["Payroll"] == 8_000
    monkeypatch.undo()
    with books.read_transaction() as c:  # the netted figures themselves, which the list cuts for this reader
        ctx = FC.load(c, AT)
        view = ctx.view("human:gus")
        shared = budgeting.shared_reads(view)
        on = date(2026, 10, 15)
        for b in ctx.budgets().values():
            one = budgeting.state(ctx, b.id, on, read=shared(), live=True)
            assert one == budgeting.state(ctx, b.id, on, read=budgeting.Netted(view), live=True), b.name
            if b.name in ("Payroll", "Eve"):
                assert one.excluded and one.actual == 0, (b.name, one)


def test_a_brex_replay_of_rows_already_in_takes_no_writer_and_a_changed_row_still_restates(books, monkeypatch):
    """The catch-up re-reads its window every pass. A page whose rows are all in, unchanged, is proved so in a snapshot
    and `_take` never opens a write; a page with one changed row is taken in as before."""
    fake = FakeBrex()
    connect_brex(books, fake)
    fake.card_txns.append(card_txn("ctx_1", "PURCHASE", -1_200))
    fake.cash_txns[CASH].append(cash_txn("cash_1", "PAYMENT", -4_000))
    assert brex_pass(books, fake) == "ok"
    seen: list[bool] = []
    real = brex_sync._unchanged  # noqa: SLF001 - the proof the writer is skipped on

    def proved(*a: Any) -> bool:
        seen.append(real(*a))
        return seen[-1]

    monkeypatch.setattr(brex_sync, "_unchanged", proved)
    taken: list[str] = []
    real_note = brex_sync._note_rows  # noqa: SLF001 - every page _take writes ends with it
    monkeypatch.setattr(brex_sync, "_note_rows", lambda c, cid, *a: taken.append(cid) or real_note(c, cid, *a))
    assert brex_pass(books, fake, "2026-10-15T13:00:00.000000Z") == "ok"
    assert seen and all(seen), seen
    assert taken == [], "no page of the replay opened its write"
    fake.card_txns[0]["amount"] = {"amount": 1_500, "currency": "USD"}
    seen.clear()
    assert brex_pass(books, fake, "2026-10-15T14:00:00.000000Z") == "ok"
    assert False in seen
    with books.read() as c:
        row = SK.feed_row(
            c,
            str(c.execute("SELECT money_account_id FROM fin_feed_txns WHERE provider_id='ctx_1'").fetchone()[0]),
            "ctx_1",
        )
        assert int(row["version"]) == 1 and json.loads(row["raw"])["amount"]["amount"] == 1_500


def test_a_mercury_page_is_taken_in_chunks_of_writes(books, monkeypatch):
    """A 250-row page takes the writer three times, each chunk its rows in order, every row once."""
    took: list[str] = []
    monkeypatch.setattr(sync, "_take", lambda ctx, cid, t: took.append(t.provider_id))
    monkeypatch.setattr(sync.F, "mercury_txn", lambda raw, version: type("T", (), {"provider_id": raw["id"]})())
    writes = 0
    real = books.transaction

    @contextmanager
    def counted() -> Generator[Any]:
        nonlocal writes
        writes += 1
        with real() as c:
            yield c

    monkeypatch.setattr(books, "transaction", counted)
    sync._ingest_all(books, "cid", [{"id": f"t{n}"} for n in range(250)], AT)  # noqa: SLF001 - the page writer
    assert writes == 3 and took == [f"t{n}" for n in range(250)]


def test_the_statement_preview_route_matches_in_a_snapshot_and_answers_with_a_token(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        assert FA.ensure_setup(c, store.settings.owner_email)
        money = _money(c, "bank")
    writing: list[bool] = []
    real = SU.review

    def watched(ctx: Any, who: str, p: Any) -> Any:
        writing.append(bool(getattr(ctx.c, "write_transaction", False)))
        return real(ctx, who, p)

    monkeypatch.setattr(SU, "review", watched)
    csv = "Date,Description,Amount\n2026-10-02,ACME CLOUD,-12.00\n"
    res = api.post(
        "/api/v2/finance/statements/preview",
        json={"money_account_id": money, "file": base64.b64encode(csv.encode()).decode()},
        headers=headers(),
    )
    assert res.status_code == 200, res.text
    assert writing == [False] and res.json()["token"] and res.json()["new"] == 1
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM fin_statement_previews").fetchone()[0] == 1
