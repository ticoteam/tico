"""The hot reads and writes still seek on a company-sized database: a made-up company at about a large install's size
(thousands of tasks, messages, events, runs and finance rows), built on the real migrations with ANALYZE statistics, so
SQLite plans each statement as it does on an install that has run PRAGMA optimize (backend/planner_stats.py), not as on
an empty test file.

    python3 scripts/check_scale_plans.py            the full-size company (Release validation runs this)
    python3 scripts/check_scale_plans.py --fast     a fifth of the size (backend/tests/test_scale_plans_smoke.py)
    python3 scripts/check_scale_plans.py --db PATH  keep the built database at PATH

Each check calls the production function (or runs the production SQL constant), traces the statements it runs and
reads their EXPLAIN QUERY PLAN. A check fails when a plan scans a table (a virtual table such as json_each, a CTE or a
constant row excepted, and the one index walk a check names), runs a correlated subquery (unless the check names it as
a bounded per-row seek), sorts all or part of its ORDER BY in a temporary B-tree, or does not use the index the check
needs; or when the call runs no matching statement at all (the code moved, so the check must follow it). Writes run
inside a savepoint that is rolled back. Each call's time (best of three) is printed, never checked: a shared runner's
noise would fail a sound plan. Prints a markdown table (and appends it to $GITHUB_STEP_SUMMARY when set); exit status
1 when a plan fails.
"""

import argparse
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FULL = {
    "bots": 180,
    "humans": 25,
    "runners": 12,
    "tasks": 4000,
    "conversations": 500,
    "messages": 12000,
    "attempts": 8000,
    "attempt_events": 25000,
    "events": 25000,
    "changes": 25000,
    "bot_files": 4000,
    "fin_feed_txns": 12000,
    "fin_entries": 6000,
    "fin_receipts": 500,
    "fin_payments": 500,
}
FAST_DIVISOR = 5
SEED = 4
END = datetime(2026, 12, 1, tzinfo=UTC)
LIVE_BOTS = 40  # bots with a turn out now: one leased or running attempt each
HOMES = 25  # one Home per person; the first ten still hold shared-room history (legacy_audience)
LEGACY_HOMES = 10
RUNNER = "r01"
BOOK = "book-a"
BANK = "ma-bank-1"
STRIPE = "ma-stripe"


def stamp(minutes_before_end: float) -> str:
    return (END - timedelta(minutes=minutes_before_end)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def day(days_before_end: int) -> str:
    return (END - timedelta(days=days_before_end)).strftime("%Y-%m-%d")


def sizes(fast: bool) -> dict[str, int]:
    if not fast:
        return dict(FULL)
    # Only the big tables shrink: a small one at a fifth of its size would plan as no install's does.
    return {k: v // FAST_DIVISOR if v >= 4000 else v for k, v in FULL.items()}


def _fill(c: sqlite3.Connection, n: dict[str, int], rng: random.Random) -> None:
    from backend.store import EVENT_NOISE_ACTIONS, EVENT_SWEEP_ACTIONS

    minutes = 120 * 24 * 60  # four months of history
    bots = [f"b{i:03d}" for i in range(n["bots"])]
    humans = [f"h{i:02d}" for i in range(n["humans"])]
    runners = [f"r{i:02d}" for i in range(n["runners"])]

    def actor() -> str:
        return f"bot:{rng.choice(bots)}" if rng.random() < 0.7 else f"human:{rng.choice(humans)}"

    c.executemany(
        "INSERT INTO bots(id,slug,display_name,state,created_at) VALUES(?,?,?,?,?)",
        [
            (b, f"bot-{b}", f"Bot {i}", "paused" if i % 17 == 0 else "active", stamp(minutes))
            for i, b in enumerate(bots)
        ],
    )
    c.executemany("INSERT INTO humans(id,name) VALUES(?,?)", [(h, f"Person {i}") for i, h in enumerate(humans)])
    people = [{"id": h, "hidden": i % 9 == 4, "sign_in": i % 11 != 6} for i, h in enumerate(humans)]
    c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('people',?)", (json.dumps({"people": people}),))
    c.executemany(
        "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES(?,?,?,?,?)",
        [(r, f"Computer {i}", humans[i % len(humans)], f"hash-{r}", stamp(minutes)) for i, r in enumerate(runners)],
    )

    stages = [f"s{i:02d}" for i in range(40)]
    tasks, visits, requirements = [], [], []
    for i in range(n["tasks"]):
        tid = f"t{i:05d}"
        status = rng.choices(["open", "done", "closed"], [25, 60, 15])[0]
        created = stamp(minutes * (1 - i / n["tasks"]))
        tasks.append(
            (tid, f"Task {i}", actor(), f"human:{rng.choice(humans)}", status, created, i + 1, rng.choice(stages))
        )
        for v in range(rng.choice([1, 1, 2, 3])):
            last = v == 0  # the first one written is the task's current visit
            left = None if last and status == "open" else created
            visits.append((f"{tid}-v{v}", tid, rng.choice(stages), created, left, "met" if left else None))
    c.executemany(
        "INSERT INTO tasks(id,title,owner_id,requester_id,status,created_at,number,stage_id) VALUES(?,?,?,?,?,?,?,?)",
        tasks,
    )
    c.executemany(
        "INSERT INTO visits(id,task_id,stage_id,entered_at,entered_how,left_at,how) VALUES(?,?,?,?,'new',?,?)", visits
    )
    # A pipeline's stages carry a few requirements each, most with no person (the owner says it is done); asks on a
    # visit name the person who must answer, and some were withdrawn.
    for i, stage in enumerate(stages):
        requirements.append((f"qs{i}a", stage, None, "owner_done", None, stamp(minutes), None))
        if i % 2:
            requirements.append((f"qs{i}b", stage, None, "ok", f"human:{rng.choice(humans)}", stamp(minutes), None))
    for i in range(n["tasks"] // 2):
        ask = rng.random() < 0.7
        requirements.append(
            (
                f"q{i:05d}",
                None,
                rng.choice(visits)[0],
                "ok" if ask else "owner_done",
                actor() if ask else None,
                stamp(rng.uniform(0, minutes)),
                stamp(1) if rng.random() < 0.3 else None,
            )
        )
    c.executemany(
        "INSERT INTO requirements(id,stage_id,visit_id,kind,person_id,created_at,withdrawn_at) VALUES(?,?,?,?,?,?,?)",
        requirements,
    )

    conversations = [f"c{i:04d}" for i in range(n["conversations"])]
    rows = []
    legacy_rooms = set(conversations[:LEGACY_HOMES])
    for i, cid in enumerate(conversations):
        if i < HOMES:
            rows.append((cid, f"human:{humans[i % len(humans)]}", "home", None, cid))
        elif i < HOMES * 5:
            home = conversations[i % HOMES]
            rows.append((cid, None, "home", home, home))
        else:
            rows.append((cid, None, rng.choice(["company", "participants", "team"]), None, cid))
    c.executemany(
        "INSERT INTO conversations(id,kind,owner_id,audience,parent_id,root_id,created_at) "
        "VALUES(?,'thread',?,?,?,?,'2026-08-01T00:00:00.000Z')",
        rows,
    )
    messages = []
    for i in range(n["messages"]):
        cid = rng.choice(conversations)
        legacy = None
        if cid in legacy_rooms and rng.random() < 0.3:
            legacy = f"shared:bot-{rng.choice(bots)}"
        messages.append(
            (f"m{i:06d}", cid, actor(), "message", f"Note {i}", stamp(minutes * (1 - i / n["messages"])), i + 1, legacy)
        )
    c.executemany(
        "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at,seq,legacy_audience) "
        "VALUES(?,?,?,?,?,?,?,?)",
        messages,
    )

    attempts, diagnostics = [], []
    live = set(rng.sample(bots, min(LIVE_BOTS, len(bots))))
    for i in range(n["attempts"]):
        created = minutes * (1 - i / n["attempts"])
        state = rng.choices(["completed", "failed", "interrupted", "expired"], [85, 9, 4, 2])[0]
        attempts.append(
            (
                f"a{i:05d}",
                rng.choice(bots),
                rng.choice(runners),
                state,
                None,
                stamp(created),
                stamp(created - 1),
                stamp(created - 5),
                rng.choice(tasks)[0] if rng.random() < 0.5 else None,
            )
        )
    for j, bot in enumerate(sorted(live)):
        state = "running" if j % 3 else "leased"
        attempts.append(
            (
                f"live{j:03d}",
                bot,
                rng.choice(runners),
                state,
                stamp(-60),
                stamp(5),
                stamp(4),
                None,
                rng.choice(tasks)[0],
            )
        )
    c.executemany(
        "INSERT INTO attempts(id,bot_id,runner_id,state,lease_until,created_at,started_at,finished_at,task_id) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        attempts,
    )
    for a in attempts:
        failed = rng.random() < 0.1
        failed_at = stamp(rng.uniform(0, minutes)) if failed else None
        stderr_at = stamp(rng.uniform(0, minutes)) if rng.random() < 0.1 else None
        diagnostics.append(
            (a[0], a[6], '["tool"]' if failed else None, failed_at, "tail" if stderr_at else None, stderr_at)
        )
    c.executemany(
        "INSERT INTO attempt_diagnostics(attempt_id,heartbeat_at,failed_tools,failed_tools_at,stderr_tail,stderr_at) "
        "VALUES(?,?,?,?,?,?)",
        diagnostics,
    )
    seqs: dict[str, int] = {}
    events = []
    for _ in range(n["attempt_events"]):
        aid = rng.choice(attempts)[0]
        seqs[aid] = seqs.get(aid, 0) + 1
        events.append(
            (aid, seqs[aid], rng.choice(["tool", "message", "status", "delta"]), "{}", stamp(rng.uniform(0, minutes)))
        )
    c.executemany("INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)", events)

    other = ["task.create", "task.comment", "bot.update", "file.write", "access.grant", "run.start", "page.publish"]
    rows = []
    for i in range(n["events"]):
        pick = rng.random()
        action = rng.choice(EVENT_NOISE_ACTIONS if pick < 0.4 else EVENT_SWEEP_ACTIONS if pick < 0.5 else other)
        rows.append((f"e{i:06d}", stamp(minutes * (1 - i / n["events"])), actor(), action, rng.choice(tasks)[0], "{}"))
    c.executemany("INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)", rows)

    rows = []
    for i in range(n["changes"]):
        topic = rng.choices(["tasks", "runs", "threads", "runner", "needs", "bots"], [30, 25, 15, 15, 10, 5])[0]
        if topic == "runner":
            subject, kind = rng.choice(runners), rng.choice(["work", "assignments", "report"])
        elif topic == "tasks":
            subject, kind = rng.choice(tasks)[0], rng.choice(["update", "visit", "status"])
        else:
            subject, kind = rng.choice(bots), "status"
        rows.append((topic, kind, subject, rng.choice(bots), actor(), stamp(minutes * (1 - i / n["changes"]))))
    c.executemany("INSERT INTO changes(topic,kind,subject_id,bot,actor,created_at) VALUES(?,?,?,?,?,?)", rows)

    files, pages = [], []
    for i in range(n["bot_files"]):
        fid = f"f{i:05d}"
        touched = stamp(rng.uniform(0, minutes))
        archived = int(rng.random() < 0.1)
        state = "deleted" if rng.random() < 0.05 else "ready"
        task = rng.choice(tasks)[0] if rng.random() < 0.3 else None
        files.append((fid, rng.choice(bots), f"i{i}", f"File {i}", task, touched, touched, archived, state))
        if rng.random() < 0.3:
            pages.append((fid, touched, touched))
    c.executemany(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,task_id,first_activity_at,last_activity_at,"
        "archived,state) VALUES(?,?,'bot',?,?,'document','url',?,?,?,?,?)",
        files,
    )
    c.executemany("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,?,?)", pages)

    _fill_finance(c, n, rng)


def _fill_finance(c: sqlite3.Connection, n: dict[str, int], rng: random.Random) -> None:
    c.execute(
        "INSERT INTO fin_books(id,name,base_currency,created_at,created_by) VALUES(?,'Acme','USD',?,'seed')",
        (BOOK, stamp(0)),
    )
    accounts = [(BANK, "bank"), ("ma-bank-2", "bank"), ("ma-card", "card_program"), (STRIPE, "stripe")]
    c.executemany(
        "INSERT INTO fin_money_accounts(id,book_id,kind,name,created_at,created_by) VALUES(?,?,?,?,?,'seed')",
        [(a, BOOK, kind, a, stamp(0)) for a, kind in accounts],
    )
    feed, payouts = [], []
    for i in range(n["fin_feed_txns"]):
        fid = f"ft{i:06d}"
        account = rng.choices([a for a, _ in accounts], [45, 20, 25, 10])[0]
        status = rng.choices(["posted", "new", "matched", "ignored", "covered"], [70, 15, 5, 5, 5])[0]
        amount = rng.randint(100, 500000) * (1 if rng.random() < 0.4 else -1)
        kind, raw = "", "{}"
        if account == STRIPE:
            kind = rng.choice(["payout", "charge", "charge", "charge"])
            raw = json.dumps({"amount": amount, "link": f"po_{i}"})
            if kind == "payout":
                payouts.append(fid)
        feed.append(
            (
                fid,
                account,
                f"p{i}",
                day(rng.randint(0, 365)),
                amount,
                status,
                f"fe{i:06d}" if status == "posted" else None,
                int(rng.random() < 0.03),
                f"card-{rng.randint(1, 30)}" if account == "ma-card" else None,
                f"req-{i}" if rng.random() < 0.05 else None,
                kind,
                raw,
            )
        )
    c.executemany(
        "INSERT INTO fin_feed_txns(id,money_account_id,provider_id,txn_date,amount,currency,status,entry_id,pending,"
        "card_id,request_id,kind,raw,created_at,created_by) VALUES(?,?,?,?,?,'USD',?,?,?,?,?,?,?,'2026-11-01','sync')",
        feed,
    )
    entries = []
    for i in range(n["fin_entries"]):
        source = rng.choices(["bank", "card", "manual", "bill", "payment"], [60, 20, 10, 5, 5])[0]
        if source == "bank" and payouts and rng.random() < 0.1:
            source_id = f"stripe:clear:{rng.choice(payouts)}" + (":later" if rng.random() < 0.3 else "")
        else:
            source_id = f"{source}:{i}"
        entries.append((f"fe{i:06d}", BOOK, day(rng.randint(0, 365)), source, source_id))
    c.executemany(
        "INSERT INTO fin_entries(id,book_id,entry_date,source,source_id,created_at,created_by) "
        "VALUES(?,?,?,?,?,'2026-11-01','sync')",
        entries,
    )
    c.executemany(
        "INSERT INTO fin_payments(id,book_id,action_id,idempotency_key,recipient_id,recipient_version,money_account_id,"
        "amount,currency,method,account_id,mode,status,provider_request_id,provider_txn_id,created_at,created_by) "
        "VALUES(?,?,?,?,'rec-1',1,?,?,'USD','ach','acct-1',?,?,?,?,'2026-11-01','seed')",
        [
            (
                f"pay{i:04d}",
                BOOK,
                f"act{i}",
                f"key{i}",
                BANK,
                rng.randint(100, 900000),
                "direct" if rng.random() < 0.2 else "approval_queue",
                rng.choices(["settled", "submitted", "failed", "canceled"], [80, 10, 5, 5])[0],
                f"mreq-{i}" if rng.random() < 0.85 else None,
                rng.choice(feed)[0] if rng.random() < 0.6 else None,
            )
            for i in range(n["fin_payments"])
        ],
    )
    c.executemany(
        "INSERT INTO fin_receipts(id,book_id,file_id,read_amount,read_date,status,created_by,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,'seed','2026-11-01','2026-11-01')",
        [
            (
                f"rc{i:04d}",
                BOOK,
                f"file-{i}",
                rng.randint(100, 50000),
                day(rng.randint(0, 365)),
                rng.choices(["attached", "unmatched", "suggested", "unread", "rejected"], [50, 25, 10, 10, 5])[0],
            )
            for i in range(n["fin_receipts"])
        ],
    )


def build(path: Path, fast: bool = False, seed: int = SEED) -> dict[str, int]:
    """Build the company at `path` (a new file): Tico's own migrations, the rows, then ANALYZE. Returns the row counts."""
    from backend.config import Settings
    from backend.store import Store

    Store(Settings(db_path=path)).initialize(seed_market=False)
    n = sizes(fast)
    c = sqlite3.connect(path, isolation_level=None)
    try:
        c.execute("PRAGMA foreign_keys=OFF")  # made-up rows: no pipelines, stages, jobs or recipients behind them
        # The rows are written as they stand, not through the app: the triggers that log every write into changes and
        # the guards that make a task move only through move() are taken off for the fill and put back as they were.
        triggers = c.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY rowid").fetchall()
        c.execute("BEGIN")
        for name, _ in triggers:
            c.execute(f'DROP TRIGGER "{name}"')
        _fill(c, n, random.Random(seed))
        for _, sql in triggers:
            c.execute(sql)
        c.execute("COMMIT")
        c.execute("ANALYZE")
        c.execute("PRAGMA journal_mode=DELETE")  # one self-contained file, copied whole by the proof tests
        return {t: c.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in n if _table(c, t)}
    finally:
        c.close()


def _table(c: sqlite3.Connection, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@dataclass
class Check:
    """One hot call. `run(c)` calls the production code; `pick(sql)` chooses which of the statements it ran are audited;
    `need` are the index names their plans must use; `allow` are plan lines (regexes) the generic rules would refuse
    that this call does on purpose; `correlated` says why a correlated subquery is a bounded per-row seek here."""

    name: str
    run: Callable[[sqlite3.Connection], object]
    pick: Callable[[str], bool]
    need: Sequence[str] = ()
    allow: Sequence[str] = ()
    correlated: str = ""
    write: bool = False


@dataclass
class Result:
    name: str
    problems: list[str] = field(default_factory=list)
    plans: list[tuple[str, list[str]]] = field(default_factory=list)
    ms: float | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


_SCAN = re.compile(r"^SCAN (\S+)")
_HARMLESS_SCAN = ("VIRTUAL TABLE", "CONSTANT ROW")
# The whole ORDER BY, or its last terms ("LAST TERM OF ORDER BY", "LAST 2 TERMS OF ORDER BY", "RIGHT PART OF ...").
_SORT = re.compile(r"^USE TEMP B-TREE FOR (?:.+ )?ORDER BY$")


def problems_in(check: Check, plans: list[tuple[str, list[str]]]) -> list[str]:
    """What is wrong with these plans for `check`: each bad step quoted, then each needed index not used."""
    out = []
    allowed = [re.compile(a) for a in check.allow]
    for sql, lines in plans:
        for line in lines:
            if any(a.search(line) for a in allowed):
                continue
            if _SCAN.match(line) and not any(h in line for h in _HARMLESS_SCAN):
                out.append(f"table scan: {line!r} in {_short(sql)}")
            elif "CORRELATED" in line and not check.correlated:
                out.append(f"correlated subquery: {line!r} in {_short(sql)}")
            elif _SORT.match(line):
                out.append(f"sort in a temp B-tree: {line!r} in {_short(sql)}")
    used = " | ".join(line for _, lines in plans for line in lines)
    out += [
        f"index {index} not used (plans: {used})" for index in check.need if not re.search(rf"\b(?:{index})\b", used)
    ]
    return out


def _short(sql: str, most: int = 160) -> str:
    one = " ".join(sql.split())
    return one if len(one) <= most else one[: most - 1] + "…"


def connect(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(path, isolation_level=None)
    c.row_factory = sqlite3.Row
    return c


def _once(c: sqlite3.Connection, check: Check, trace: list[str] | None) -> float:
    if trace is not None:
        c.set_trace_callback(trace.append)
    if check.write:
        c.execute("SAVEPOINT scale_check")
    began = time.perf_counter()
    try:
        check.run(c)
        return (time.perf_counter() - began) * 1000
    finally:
        c.set_trace_callback(None)
        if check.write:
            c.execute("ROLLBACK TO scale_check")
            c.execute("RELEASE scale_check")
        if c.in_transaction:
            c.execute(
                "ROLLBACK"
            )  # a read snapshot the call opened (privacy.snapshot) ends with it, as its request's does


def audit(path: Path, checks: Sequence[Check], repeat: int = 3) -> list[Result]:
    """Run each check against the database at `path`; a check that raises fails with the error."""
    results = []
    c = connect(path)
    try:
        for check in checks:
            result = Result(check.name)
            results.append(result)
            ran: list[str] = []
            try:
                times = [_once(c, check, ran if i == 0 else None) for i in range(repeat)]
            except sqlite3.Error as exc:
                result.problems.append(f"{type(exc).__name__}: {exc}")
                continue
            result.ms = min(times)
            picked = [s for s in dict.fromkeys(ran) if check.pick(s)]
            if not picked:
                result.problems.append("the call ran no statement this check reads: follow the code to its new SQL")
                continue
            for sql in picked:
                # The trace holds each statement with its values bound, so it is explained as it ran.
                result.plans.append((sql, [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]))
            result.problems += problems_in(check, result.plans)
    finally:
        c.close()
    return results


def checks() -> list[Check]:
    """The hot statements Batches 1 to 7 made seek, each through its production entry point."""
    from backend import events, execution_claims, file_library, run_diagnostics, start_places, task_reads, threads
    from backend import task_requirements as R
    from backend.modules.finance.finance.store import banking, receipts
    from backend.store import EVENT_NOISE_ACTIONS, EVENT_SWEEP_ACTIONS, EVENT_TIER_SQL, H

    def active_people(c):
        c.execute(R.ACTIVE_PEOPLE_SQL).fetchall()
        R.active_person(c, "human:h03")

    def files_page(c):
        select = "SELECT f.*,p.archived AS page_archived FROM bot_files f LEFT JOIN pages p ON p.file_id=f.id"
        where = ["f.state<>'deleted'", "f.archived=0 AND COALESCE(p.archived,0)=0"]
        key = b"k" * 32
        _, cursor = file_library.scan(c, select, where, [], 20, "", lambda r: True, cursor_key=key)
        file_library.scan(c, select, where, [], 20, cursor, lambda r: True, cursor_key=key)

    def event_tier(c):
        for action in (*EVENT_NOISE_ACTIONS, *EVENT_SWEEP_ACTIONS):
            c.execute(EVENT_TIER_SQL, (action, "", H.shift(H.now(), days=-7), 500)).fetchall()

    week_ago = END - timedelta(days=7)
    return [
        Check(
            "task_requirements.ACTIVE_PEOPLE_SQL",
            active_people,
            lambda s: "FROM humans h" in s,
            allow=[r"^SCAN h\b"],  # every person once, by design: the roster is small and each is read once
        ),
        Check(
            "task_reads.status_moved",
            lambda c: task_reads.status_moved(c, ["b001", "b002", "b003"]),
            lambda s: "FROM requirements" in s,
            need=["visits_stage_open", "requirements_person"],
            # UNION sorts each branch's found task ids to merge them without repeats: a handful, never the table.
            allow=[r"^USE TEMP B-TREE FOR ORDER BY$"],
            write=True,
        ),
        Check(
            "file_library.scan (company cursor page)",
            files_page,
            lambda s: "FROM bot_files" in s and "(f.last_activity_at, f.id) <" in s,
            need=["bot_files_active_recent"],
        ),
        Check(
            "start_places.held_counts",
            lambda c: start_places.held_counts(c, [f"b{i:03d}" for i in range(180)]),
            lambda s: "FROM attempts a WHERE a.bot_id IN" in s,
            # Either index seeks only the bot's live turns: one_active_attempt_per_lane holds nothing else.
            need=["attempts_bot_state|one_active_attempt_per_lane"],
        ),
        Check(
            "start_places.bot_held",
            lambda c: start_places.bot_held(c, "b001"),
            lambda s: "FROM attempts a WHERE a.bot_id=" in s,
            need=["attempts_bot_state|one_active_attempt_per_lane"],
        ),
        Check(
            "execution_claims.live_tasks / live_lanes",
            lambda c: (execution_claims.live_tasks(c), execution_claims.live_lanes(c)),
            lambda s: "FROM attempts INDEXED BY attempts_live_lease" in s,
            need=["attempts_live_lease"],
            allow=[r"^SCAN attempts USING INDEX attempts_live_lease$"],  # the partial index holds only live turns
        ),
        Check(
            "events.runner_read",
            lambda c: events.runner_read(c, RUNNER, f"runner:{RUNNER}", 0),
            lambda s: "topic='runner'" in s and "FROM changes ch" in s,
            need=["changes_runner"],
            correlated="the voice-hint ownership check runs per row found, each a primary-key seek",
        ),
        Check(
            "run_diagnostics.sweep (failed tools)",
            lambda c: run_diagnostics.sweep(c, H.now(), H.now()),
            lambda s: s.startswith("UPDATE attempt_diagnostics SET failed_tools="),
            need=["attempt_diagnostics_failed_tools"],
            write=True,
        ),
        Check(
            "store._sweep_event_tier (EVENT_TIER_SQL)",
            event_tier,
            lambda s: "FROM events INDEXED BY events_action_ts" in s,
            need=["COVERING INDEX events_action_ts"],
        ),
        Check(
            "threads._legacy_homes",
            lambda c: c.execute(threads.LEGACY_HOMES_SQL).fetchall(),
            lambda s: "WITH RECURSIVE legacy" in s,
            need=["messages_legacy_audience"],
            allow=[r"^SCAN legacy$"],  # the recursive CTE's own rows: one per Home with history
            correlated="each step seeks the next room with history on messages_legacy_audience",
        ),
        Check(
            "finance payment_by_request",
            lambda c: banking.payment_by_request(c, "mreq-3"),
            lambda s: "FROM fin_payments WHERE provider_request_id=" in s,
            need=["fin_payments_request"],
        ),
        Check(
            "finance direct_payment",
            lambda c: banking.direct_payment(c, "mreq-4"),
            lambda s: "FROM fin_payments WHERE mode='direct' AND provider_request_id=" in s,
            need=["fin_payments_request"],
            # SQLite before the images' 3.54 sorts by rowid the payments the one request id found (one, rarely two).
            allow=[r"^USE TEMP B-TREE FOR ORDER BY$"],
        ),
        Check(
            "finance payments_by_requests",
            lambda c: banking.payments_by_requests(c, [f"mreq-{i}" for i in range(40)]),
            lambda s: "FROM fin_payments WHERE provider_request_id IN" in s,
            need=["fin_payments_request"],
            # ORDER BY rowid sorts only the payments the ids found (at most one chunk of 900), never the table.
            allow=[r"^USE TEMP B-TREE FOR ORDER BY$"],
        ),
        Check(
            "finance payments by bank row",
            lambda c: banking.payments_by_txn(c, ["ft000010", "ft000011", "ft000012"]),
            lambda s: "FROM fin_payments WHERE provider_txn_id" in s,
            need=["fin_payments_txn"],
        ),
        Check(
            "finance waiting_credits",
            lambda c: banking.waiting_credits(c, BANK),
            lambda s: "FROM fin_feed_txns" in s and "money_account_id=" in s and "amount>0" in s,
            need=["fin_feed_txns_waiting_credit"],
        ),
        Check(
            "finance stripe_cleared (_CLEARED)",
            lambda c: banking.stripe_cleared(c, _first_payout(c)),
            lambda s: "stripe:clear:" in s,
            need=["fin_entries_source"],
            correlated="each EXISTS seeks fin_entries_source for the one payout row",
        ),
        Check(
            "finance receipts open_near / open_read",
            lambda c: (
                receipts.open_near(c, BOOK, day(40), day(30)),
                receipts.open_read(c, BOOK, week_ago.strftime("%Y-%m-%d")),
            ),
            lambda s: "FROM fin_receipts WHERE book_id=" in s and "read_date" in s,
            need=["fin_receipts_read"],
        ),
    ]


def _first_payout(c: sqlite3.Connection) -> str:
    row = c.execute("SELECT id FROM fin_feed_txns WHERE money_account_id=? AND kind='payout' LIMIT 1", (STRIPE,))
    found = row.fetchone()
    return found[0] if found else ""


def table(results: Sequence[Result]) -> str:
    lines = ["| Check | Plan | ms | Verdict |", "| --- | --- | ---: | --- |"]
    for r in results:
        plan = "; ".join(line for _, steps in r.plans for line in steps) or "-"
        ms = f"{r.ms:.1f}" if r.ms is not None else "-"
        verdict = "ok" if r.ok else "FAIL: " + "; ".join(r.problems)
        lines.append(f"| {r.name} | {_short(plan, 300).replace('|', '/')} | {ms} | {verdict.replace('|', '/')} |")
    return "\n".join(lines)


def failed(results: Sequence[Result]) -> list[Result]:
    """The checks whose plans failed. Times never fail a check."""
    return [r for r in results if not r.ok]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fast", action="store_true", help="a fifth of the size")
    parser.add_argument("--db", type=Path, help="build the database here and keep it")
    args = parser.parse_args(argv)
    # CI's SQLite step (.github/actions/sqlite) names the release it linked; these plans are that planner's.
    want = os.environ.get("TICO_SQLITE_VERSION")
    if want and sqlite3.sqlite_version != want:
        parser.error(f"this Python runs SQLite {sqlite3.sqlite_version}, not {want} (TICO_SQLITE_VERSION)")
    with tempfile.TemporaryDirectory() as tmp:
        path = args.db or Path(tmp) / "scale.sqlite"
        if path.exists():
            parser.error(f"{path} exists; give a new path")
        began = time.perf_counter()
        counts = build(path, fast=args.fast)
        built = time.perf_counter() - began
        results = audit(path, checks())
    report = (
        f"### Scale plans ({'fast' if args.fast else 'full'} size, built in {built:.1f} s)\n\n"
        + ", ".join(f"{k} {v}" for k, v in counts.items())
        + "\n\n"
        + table(results)
        + "\n"
    )
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(report)
    bad = failed(results)
    for r in bad:
        print(f"::error::{r.name}: " + "; ".join(r.problems), file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
