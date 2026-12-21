"""What changed: the Finance briefing a reader is handed (plan v2, step 4b).

A few short lines about the money a reader may see: the budgets that are theirs, their team's, the over-pace teammates
on their team, and, where they see the company, cash, burn, Watch findings and unattributed spend. Every line is built
from a read that already cuts to the reader (`reads.budgets`, `reads.metric`, `reads.watch_findings`, and the expense
rollup rows the reader's view covers), so nothing here shows a number the reader's own Finance page would not.

Shape. `compute` reads the lines now: at most MAX_LINES, each cut to LINE_CHARS, none when the reader has nothing there,
and none for a reader with no Finance view at all. `brief` keeps one row per reader in `fin_briefs` (see
backend/migrations/baseline.sql): a fingerprint of the lines. Same fingerprint keeps the stored `as_of`;
when the lines change, `as_of` moves to now and `changed_since` takes the `as_of` the previous lines had. So the people
page and the bots' turn start see the same brief, and a brief is re-issued only when its numbers move.

Who gets it. `turn_start` is the turn-start hand-off (the claim route, backend/fleet_runner_routes.py): the lines a
bot, or a person's Assistant turn, is handed, or None. It hands lines only when they differ from the fingerprint handed
at this reader's last turn start (`delivered_fingerprint`); when they do not, it reads and compares and writes nothing.
The runner renders the lines as standing lines (runner-rs/src/prompt.rs). `tico_finance_brief` and
GET /api/v2/finance/brief return `brief` on demand and never move the delivered fingerprint.

Skipping the work. A turn start that found the reader's lines already handed remembers so in memory (`_seen`, per store
and reader), with the reader's view version, the day and their `fin_briefs` fingerprints. For REFRESH_SECONDS after it,
a turn start with the same view version, day and fingerprints hands nothing without working the lines out: one claim
after another would otherwise read the whole ledger and bank feeds each time. No finance-wide change counter would do,
since every bot claim places a run hold (runs.py) and every run's end settles one. So a ledger, feed or budget change
reaches a reader's turn start within REFRESH_SECONDS; a grant, revoke or privacy change, a new day, or an on-demand brief
that stored new lines, at once. Skipping only ever hands nothing, so it can hold new lines back but never show any.

Later steps hook in at `_later_lines`: subscription lines (step 6, subscriptions.py) and the receipt line (step 7,
receipts.brief_lines) are in.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import weakref
from datetime import date, datetime
from collections.abc import Callable
from typing import Any, cast

from .... import hubdb as H
from . import receipts as RCP
from . import reads as R
from . import subscriptions as SUB
from .context import Ctx, is_set_up, load, shared
from .core import dates
from .core.errors import FinanceError
from .core.view import View
from .store import ledger as SL

MAX_LINES = 6  # a briefing is a few lines, not a report
LINE_CHARS = 100  # one short line each; the page and the prompt never carry a paragraph
Row = dict[str, Any]
log = logging.getLogger(__name__)
PACE = re.compile(r"[Pp]ace \$[\d,.]+k?")  # the pace figure, which moves with the clock (see fingerprint)
REFRESH_SECONDS = 300  # how long a turn start trusts that the lines it found handed still stand (module docstring)
SEEN_MOST = 4096  # readers remembered per store before the memory starts over
# {store: {reader: (key, at)}}: weak, so a store that is gone (a test's) takes its entries with it.
_seen: weakref.WeakKeyDictionary[Any, dict[str, tuple[tuple[object, ...], str]]] = weakref.WeakKeyDictionary()
_seen_lock = threading.Lock()


def _int(value: object) -> int:
    """A figure the reads hand back as an int or None (a line with nothing to say counts as 0)."""
    return int(cast(int, value or 0))


def _money(minor: int) -> str:
    """Whole dollars, with a k past a hundred thousand: $412k, $3,000, $140."""
    dollars = abs(int(minor)) / 100
    if dollars >= 100_000:
        return f"${dollars / 1000:,.0f}k"
    return f"${dollars:,.0f}"


def _short(text: str) -> str:
    return text if len(text) <= LINE_CHARS else text[: LINE_CHARS - 1].rstrip() + "…"


def _who(actor: str) -> str:
    """The name a teammate's id reads as in a line: the slug or person id after the actor's prefix."""
    return str(actor or "").split(":", 1)[-1] or "someone"


def _lines_word(n: int) -> str:
    return f"{n} line" if n == 1 else f"{n} lines"


def _budget_line(row: Row, label: str) -> str:
    st = row["state"]
    amount, actual, pace = int(st["amount"] or 0), st["actual"], st["pace_end"]
    text = f"{label}: {row['name']} · {_money(amount)}"
    if actual is not None:
        pct = st.get("pct")
        text += f". Spent {_money(int(actual))}" + (f" ({float(pct):.0f}%)" if pct not in (None, "") else "")
    if pace is not None:
        text += f". Pace {_money(int(pace))}" + (", over budget." if int(pace) > amount else ".")
    return _short(text)


def _over_pace(row: Row) -> bool:
    """A budget whose pace at its rate so far ends past its amount (a cut or unpaced figure, None, is never over)."""
    st = row["state"]
    return st["pace_end"] is not None and int(st["pace_end"]) > int(st["amount"] or 0)


def _budget_lines(c: sqlite3.Connection, reader: str, at: str) -> list[str]:
    """The reader's own budgets, then their team's, then over-pace teammates (a manager sees them), then the ad total. A
    budget with no amount and no spend (a placeholder nobody set) says nothing."""
    try:
        rows = cast(list[Row], R.budgets(c, reader, limit=500, at=at)["budgets"])
    except FinanceError:
        return []
    # Theirs: a budget on their own name, or a company budget with no team or teammate (what the owner reads as theirs).
    rows = [r for r in rows if int(r["state"]["amount"] or 0) or int(r["state"]["actual"] or 0)]
    own = [r for r in rows if r["teammate"] == reader or (not r["teammate"] and not r["team"])]
    team = [r for r in rows if r["team"] and not r["teammate"]]
    others = [r for r in rows if r["teammate"] and r["teammate"] != reader and _over_pace(r)]
    ads = [r for r in rows if r.get("platform") and r["state"]["amount"]]
    lines = [_budget_line(r, "Budget") for r in own[:2]]
    lines += [_budget_line(r, "Team") for r in team[:1]]
    lines += [
        _short(
            f"Over pace: {_who(r['teammate'])} ({r['name']}: pace {_money(int(r['state']['pace_end']))} "
            f"vs {_money(int(r['state']['amount']))})"
        )
        for r in others
    ]
    if len(ads) >= 2:
        amount = sum(int(r["state"]["amount"] or 0) for r in ads)
        actual = sum(int(r["state"]["actual"] or 0) for r in ads if r["state"]["actual"] is not None)
        pace = sum(int(r["state"]["pace_end"] or 0) for r in ads if r["state"]["pace_end"] is not None)
        lines.append(_short(f"Ad spend {_money(actual)} this month, pace {_money(pace)} vs {_money(amount)} budget."))
    # Budgets take at most three lines, so the company's lines (cash, burn, unattributed) still fit under MAX_LINES.
    return lines[:3]


def _own_lines(c: sqlite3.Connection, reader: str, at: str) -> list[str]:
    """For a reader with no Finance view: only their own budgets, each with its id, so it can be read
    (tico_finance_report kind=budget_vs_actual). The id is kept whole; a long name is cut instead."""
    try:
        rows = cast(list[Row], R.budgets(c, reader, limit=500, at=at)["budgets"])
    except FinanceError:
        return []
    out: list[str] = []
    for r in rows[:MAX_LINES]:  # with no view, the budgets they read are their own (handlers.reads_budget)
        st = r["state"]
        text = f"{_money(int(st['amount'] or 0))}/{r['period']}"
        if st["actual"] is not None:
            pct = st.get("pct")
            text = f"{_money(int(st['actual']))} of {text}" + (f" ({float(pct):.0f}%)" if pct not in (None, "") else "")
        tail = f", {text}, id {r['id']}"
        room = max(8, LINE_CHARS - len("Budget: ") - len(tail))
        name = str(r["name"]) if len(str(r["name"])) <= room else str(r["name"])[: room - 1] + "…"
        out.append(f"Budget: {name}{tail}")
    return out


def _loose(
    c: sqlite3.Connection, ctx: Ctx, view: View, private: dict[str, Any], at: str
) -> tuple[tuple[int, int], tuple[int, int]]:
    """Expense lines this month with no teammate, as (amount, lines) for those with no team either (company-wide) and
    for those on a team (a manager's). Read from the rollup rows the reader's view covers; private accounts never show
    (view.suppress: "Unattributed private lines never show")."""
    a, z = dates.month_bounds(date.fromisoformat(at[:10]))
    ids = [x.id for x in ctx.accounts.values() if x.type == "expense" and x.id not in private]
    company, team = [0, 0], [0, 0]  # [amount, lines]
    for r in SL.rollup_totals(
        c, ctx.book.id, a.isoformat(), z.isoformat(), ids, by=("account_id", "team"), unattributed=True
    ):
        account = ctx.accounts.get(r["account_id"])
        tags = {"team": str(r["team"] or ""), "teammate": ""}
        if account is None or not view.sees(account, tags):
            continue
        bucket = team if tags["team"] else company
        bucket[0] += int(r["amount"] or 0)
        bucket[1] += int(r["line_count"] or 0)
    return (company[0], company[1]), (team[0], team[1])


def _loose_lines(c: sqlite3.Connection, ctx: Ctx, view: View, private: dict[str, Any], at: str) -> list[str]:
    """Unattributed spend: the company's as "Unattributed" (a reader who sees all the expenses), a team's as "in your
    team" (a manager). Each says its amount and its line count."""
    company, team = _loose(c, ctx, view, private, at)
    if view.company_expenses():
        amount, n = company
        return [f"Unattributed: {_money(amount)} ({_lines_word(n)})."] if n else []
    amount, n = team
    return [f"Unattributed in your team: {_money(amount)} ({_lines_word(n)})."] if n else []


def _company_lines(c: sqlite3.Connection, reader: str, at: str, room: int = MAX_LINES) -> list[str]:
    """Cash, burn, Watch findings and the bank sync time. Each is left out when the reader's view does not cover it:
    cash and burn need the balance sheet (the owner's unless granted). With `room` lines left in the brief, Watch (the
    dearest read) is not run once cash and burn fill it: the brief would cut its line."""
    out: list[str] = []
    cash: Row | None = None
    try:
        cash = R.metric(c, reader, "cash", at=at)
        out.append(f"Cash {_money(_int(cash['value']))}.")
        burn = R.metric(c, reader, "burn", at=at)
        out.append(f"Burn {_money(_int(burn['value']))} this month.")
    except FinanceError:
        cash = None
    if cash is not None and len(out) < room:
        try:
            findings = R.watch_findings(c, reader, at)
        except FinanceError:
            findings = []
        if findings:
            out.append(f"Watch: {len(findings)} finding{'' if len(findings) == 1 else 's'}.")
    synced = str((cash or {}).get("data_as_of") or "")  # the bank data's time (reads.metric data_as_of)
    if synced:
        out.append(f"Bank data synced {synced[11:16]} UTC" + (", stale." if cash and cash.get("stale") else "."))
    return out


def _later_lines(c: sqlite3.Connection, reader: str, at: str) -> list[str]:
    """Subscription lines (subscriptions.py), then the receipt line (receipts.py)."""
    return SUB.brief_lines(c, reader, at) + RCP.brief_lines(c, reader, at)


def compute(c: sqlite3.Connection, reader: str, at: str) -> list[str]:
    """The lines this reader may see, read now: [] when Finance is not set up or they have no Finance view at all.
    Reads only."""
    if not is_set_up(c):
        return []
    # Every read below loads its Ctx on this connection at this time: they share one (the book, the chart, the org and
    # the reader's view read once, and cash read once for cash and runway). A line past MAX_LINES is never shown, so
    # once the lines are full nothing after them is read.
    with shared(c, at):
        ctx = load(c, at)
        view = ctx.view(reader)
        if not view.sees_anything():
            return _own_lines(c, reader, at)  # a teammate always reads their own budgets (handlers.reads_budget)
        lines = _budget_lines(c, reader, at)
        lines += _loose_lines(c, ctx, view, ctx.private(), at)
        if len(lines) < MAX_LINES:
            lines += _company_lines(c, reader, at, MAX_LINES - len(lines))
        if len(lines) < MAX_LINES:
            lines += _later_lines(c, reader, at)
    return [_short(line) for line in lines][:MAX_LINES]


def fingerprint(lines: list[str]) -> str:
    """The brief's numbers, as its lines state them. The pace figure is left out: a budget's pace moves with the clock
    every hour the month runs, so a brief is re-issued when a spend, an amount, a team's total or whether a budget is
    over pace changes, and the stored lines keep the pace of that time (their as_of)."""
    normal = [PACE.sub("pace", line) for line in lines]
    return hashlib.sha256(json.dumps(normal, ensure_ascii=False).encode("utf-8")).hexdigest()


def _row(c: sqlite3.Connection, reader: str) -> Row | None:
    got = c.execute("SELECT * FROM fin_briefs WHERE reader=?", (reader,)).fetchone()
    return None if got is None else dict(got)


def _save(
    c: sqlite3.Connection, reader: str, lines: list[str], digest: str, now: str, row: Row | None, *, deliver: bool
) -> Row:
    """Store the brief when its numbers moved (`as_of` moves, `changed_since` keeps the old one). With `deliver`, the
    fingerprint handed at turn start is recorded as well. Writes nothing when nothing moved."""
    version = R.view_version(c)
    got = _answer(row, lines, digest, now, version)
    if row is not None and row["fingerprint"] == digest:
        if deliver and row["delivered_fingerprint"] != digest:
            c.execute("UPDATE fin_briefs SET delivered_fingerprint=? WHERE reader=?", (digest, reader))
    else:
        lines, as_of, changed_since = got["lines"], got["as_of"], got["changed_since"]
        delivered = digest if deliver else (row["delivered_fingerprint"] if row is not None else "")
        c.execute(
            "INSERT INTO fin_briefs(reader, fingerprint, lines, as_of, changed_since, view_version, created_at, "
            "delivered_fingerprint) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(reader) DO UPDATE SET "
            "fingerprint=excluded.fingerprint, lines=excluded.lines, as_of=excluded.as_of, "
            "changed_since=excluded.changed_since, view_version=excluded.view_version, "
            "delivered_fingerprint=excluded.delivered_fingerprint",
            (reader, digest, json.dumps(lines, ensure_ascii=False), as_of, changed_since, version, now, delivered),
        )
    return got


def _answer(row: Row | None, lines: list[str], digest: str, now: str, version: int) -> Row:
    """The brief as `_save` stores it against `row`: the stored lines and their `as_of` when the numbers did not move
    (with the pace of the time they were issued), else these lines as of now, changed since the stored `as_of`."""
    if row is not None and row["fingerprint"] == digest:
        return {
            "lines": json.loads(row["lines"]),
            "as_of": row["as_of"],
            "changed_since": row["changed_since"],
            "version": version,
        }
    return {
        "lines": lines,
        "as_of": now,
        "changed_since": row["as_of"] if row is not None else None,
        "version": version,
    }


def brief(c: sqlite3.Connection, reader: str, at: str | None = None) -> Row:
    """The reader's brief: {lines, as_of, changed_since, version}, for the people page and tico_finance_brief. It keeps
    one `fin_briefs` row per reader and writes only when the lines moved (call it in a write transaction)."""
    now = at or H.now()
    lines = compute(c, reader, now)
    return _save(c, reader, lines, fingerprint(lines), now, _row(c, reader), deliver=False)


def on_demand(store: Any, reader: str, at: str | None = None) -> Row:
    """`brief` for GET /api/v2/finance/brief: the lines are worked out in a read snapshot, and the write transaction
    only compares and stores them. Working them out reads the ledger and bank feeds, seconds on a big company; inside
    the write it held the lock that long, so every other write (an email's preview, an OK) waited and answered `busy`."""
    now = at or H.now()
    for _ in range(2):
        with store.read_transaction() as c:
            lines = compute(c, reader, now)
            seen, version = _row(c, reader), R.view_version(c)
        digest = fingerprint(lines)
        if seen is not None and seen["fingerprint"] == digest:
            return _answer(seen, lines, digest, now, version)
        with store.transaction() as c:
            # Stored only as of the snapshot the lines came from: a grant revoked since (the reader may see less now) or
            # a brief stored since (a turn start's, newer) means they are worked out again.
            row = _row(c, reader)
            if row == seen and R.view_version(c) == version:
                return _save(c, reader, lines, digest, now, row, deliver=False)
    # Moved under it twice: answered from one more snapshot, as that snapshot's view reads it, and stored by the next
    # brief. Working it out under the write lock would hold every other write for as long as the ledger read takes.
    with store.read_transaction() as c:
        lines = compute(c, reader, now)
        return _answer(_row(c, reader), lines, fingerprint(lines), now, R.view_version(c))


def turn_start(
    store: Any, reader: str, at: str | None = None, also: Callable[[Any, Row], None] | None = None
) -> Row | None:
    """The turn-start hand-off, run by the claim route after the claim's write commits (backend/fleet_runner_routes.py):
    the lines this reader is handed now, or None. Lines are handed only when they differ from the fingerprint handed at
    this reader's last turn start. They are worked out in a read snapshot, as `on_demand` does: inside the claim's write
    they held the lock for over a minute on a big company, and runners' heartbeats and renewals answered `busy`.
    The short write compares and stores; `also(c, handed)` runs in that same write when lines are handed (the route
    keeps them in the claim's saved answer, so a retried claim gets them too). A failure, or the brief moving under it
    twice, hands nothing and moves nothing: the next turn start hands the lines."""
    now = at or H.now()
    try:
        for attempt in range(2):
            with store.read_transaction() as c:
                seen, version = _row(c, reader), R.view_version(c)
                if attempt == 0 and _still_handed(store, reader, _seen_key(version, now, seen), now):
                    return None  # handed within REFRESH_SECONDS, nothing it keys on moved: no ledger read at all
                lines = compute(c, reader, now)
            digest = fingerprint(lines)
            if _delivered(seen, digest):
                _remember(store, reader, _seen_key(version, now, seen), now)
                return None  # the turn start of nearly every claim: these lines were handed already, no write at all
            with store.transaction() as c:
                # Stored only as of the snapshot the lines came from: a grant revoked since means the reader may see
                # less now, and a brief stored since (another turn's start) may have handed these lines already.
                row = _row(c, reader)
                if row != seen or R.view_version(c) != version:
                    continue
                got = _handed(c, reader, lines, now, row)
                if got is not None and also is not None:
                    also(c, got)
            # Committed: the row now holds these lines as handed.
            _remember(
                store, reader, _seen_key(version, now, {"fingerprint": digest, "delivered_fingerprint": digest}), now
            )
            return got
    except Exception:
        log.exception("finance brief for %s failed; the turn goes on without it", reader)
        return None
    log.warning("finance brief for %s moved twice while worked out; the next turn start hands it", reader)
    return None


def _seen_key(version: int, now: str, row: Row | None) -> tuple[object, ...]:
    """What a remembered hand-off stands on: the view version, the day, and the reader's stored and handed
    fingerprints (an on-demand brief with new lines moves the first)."""
    marks = None if row is None else (row["fingerprint"], row["delivered_fingerprint"])
    return (version, now[:10], marks)


def _remember(store: Any, reader: str, key: tuple[object, ...], now: str) -> None:
    try:
        with _seen_lock:
            readers = _seen.setdefault(store, {})
            if len(readers) >= SEEN_MOST and reader not in readers:
                readers.clear()
            readers[reader] = (key, now)
    except TypeError:  # a store that takes no weak reference is not remembered
        return


def _still_handed(store: Any, reader: str, key: tuple[object, ...], now: str) -> bool:
    try:
        with _seen_lock:
            got = _seen.get(store, {}).get(reader)
    except TypeError:
        return False
    if got is None or got[0] != key:
        return False
    try:
        elapsed = (_instant(now) - _instant(got[1])).total_seconds()
    except (ValueError, TypeError):  # a time that does not parse, or one with no zone beside one with: work it out
        return False
    return 0 <= elapsed < REFRESH_SECONDS


def _instant(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _handed(c: sqlite3.Connection, reader: str, lines: list[str], now: str, row: Row | None) -> Row | None:
    digest = fingerprint(lines)
    if _delivered(row, digest):
        return None
    got = _save(c, reader, lines, digest, now, row, deliver=True)
    if not got["lines"]:
        return None
    return {"lines": got["lines"], "as_of": got["as_of"], "changed_since": got["changed_since"]}


def _delivered(row: Row | None, digest: str) -> bool:
    return row is not None and row["fingerprint"] == digest and row["delivered_fingerprint"] == digest
