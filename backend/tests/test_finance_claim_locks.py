"""Finance work inside the shared writer: a funded claim's run hold, a reconciliation's book difference and the payment
lookups each read only what their decision needs, and decide exactly as the full reads did."""

import json
import random
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.finance_fixtures import AT, OWNER, act, books, budget, finance_template, spend, store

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
