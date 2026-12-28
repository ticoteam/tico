"""Wave 11A: four slow reads (a company's unused rules, every bot's spend, feed rows with no category, checks owed),
each held to the answer it gave before and to work that no longer grows with the rows that cannot matter."""

import json
import random

from backend import improve
from backend import task_engine as E
from backend import task_verdicts as TV
from backend import usage_limits as U
from backend import usage_records as UR
from backend.modules.finance.finance.store import ap as SAP
from backend.modules.finance.finance.store import ledger as SL
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.finance_fixtures import AT, OWNER, account, books, finance_template, store  # noqa: F401 - fixtures


def _insert(c, table, **row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def _steps(c, read):
    """What `read()` gives, and how many steps SQLite took for it: work that does not depend on the computer."""
    taken = [0]
    c.set_progress_handler(lambda: taken.__setitem__(0, taken[0] + 1), 1)
    try:
        return read(), taken[0]
    finally:
        c.set_progress_handler(None, 0)


def _statements(c, read):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return read(), seen
    finally:
        c.set_trace_callback(None)


def _org_rule(c, rid, at, file_id=None):
    cite = json.dumps({"file_id": file_id}) if file_id else None
    _insert(c, "org_rules", id=rid, kind="internal", text=rid, who='{"everyone":true}', status="active", cite=cite,
            suggested_by="human:ana", created_at=at, updated_at=at)  # fmt: skip


def _stage_rule(c, rid, at):
    _insert(c, "stage_rules", id=rid, name=rid, event="bot_snoozes", then_do="block", created_by="human:ana",
            created_at=at, updated_at=at, on_kind="pipeline")  # fmt: skip


def _event(c, eid, at, action, target, detail):
    _insert(c, "events", id=eid, created_at=at, actor=H.TICO_ACTOR, action=action, target=target, detail=detail)


def _reads_events(statements):
    return [s for s in statements if "FROM events" in s]


def test_unused_rules_reads_no_audit_without_a_rule_old_enough(company):
    now = H.now()
    with company.transaction() as c:
        c.execute("DELETE FROM org_rules")
        c.execute("DELETE FROM stage_rules")
        _org_rule(c, "r-new", now)
        _stage_rule(c, "s-new", now)
        found, ran = _statements(c, lambda: improve.unused_rules(c, now))
    assert found == [] and not _reads_events(ran)


def test_unused_rules_counts_each_way_a_rule_is_used(company):
    now = H.now()
    recent, stale = H.shift(now, days=-2), H.shift(now, days=-improve.UNUSED_DAYS - 1)
    made = H.shift(now, days=-improve.UNUSED_DAYS - 10)
    with company.transaction() as c:
        c.execute("DELETE FROM org_rules")
        c.execute("DELETE FROM stage_rules")
        for rid in ("r-asked", "r-asked-v9", "r-broken", "r-idle", "r-long-ago", "r-other-label"):
            _org_rule(c, rid, made)
        _org_rule(c, "r-read", made, "file-read")
        _org_rule(c, "r-unread", made, "file-unread")
        for rid in ("s-acted", "s-fired", "s-idle"):
            _stage_rule(c, rid, made)
        _event(c, "e1", recent, "judge.call", "rule-check@1", json.dumps({"rules": ["r-asked", "r-gone"]}))
        _event(c, "e2", recent, "judge.call", "rule-check@9", json.dumps({"rules": ["r-asked-v9"]}))
        _event(c, "e3", stale, "judge.call", "rule-check@9", json.dumps({"rules": ["r-long-ago"]}))
        _event(c, "e4", recent, "judge.call", "other@1", json.dumps({"rules": ["r-other-label"]}))
        _event(c, "e5", recent, "judge.call", "rule-check@9", json.dumps({"error": "no rules kept"}))
        _event(c, "e6", recent, "stage_rule.fired", "t1", json.dumps({"rule": "s-fired"}))
        _event(c, "e7", recent, "monitor.acted", "t1", json.dumps({"monitor": "s-acted"}))
        _insert(c, "org_rule_verdicts", digest="d1", broken='["r-broken"]', created_at=recent)
        _insert(c, "rule_reads", task_id="t1", file_id="file-read", version=1, requested_by="ops", created_at=recent)
        found = improve.unused_rules(c, now)
    assert [r["id"] for r in found] == ["r-idle", "r-long-ago", "r-other-label", "r-unread", "s-idle"]
    assert found[3] == {"object": "org_rule", "id": "r-unread", "title": "r-unread", "version": 1, "pipeline_id": "",
                        "file_id": "file-unread"}  # fmt: skip


def test_unused_rules_stops_at_the_check_that_used_the_last_rule(company):
    now = H.now()
    with company.transaction() as c:
        c.execute("DELETE FROM org_rules")
        c.execute("DELETE FROM stage_rules")
        _org_rule(c, "r-used", H.shift(now, days=-improve.UNUSED_DAYS - 10))
        detail = json.dumps({"rules": ["r-used"]})
        _event(c, "newest", H.shift(now, minutes=-1), "judge.call", "rule-check@3", detail)
        found, one = _steps(c, lambda: improve.unused_rules(c, now))
        assert found == []
        for n in range(100):
            _event(c, f"older-{n}", H.shift(now, minutes=-2 - n), "judge.call", "rule-check@3", detail)
        found, many = _steps(c, lambda: improve.unused_rules(c, now))
    assert found == [] and many < one + 20, (one, many)


def test_run_costs_are_the_same_runs_and_costs_as_runs(company):
    day = "2026-11-18T"
    with company.transaction() as c:
        for n, (bot, source, run, cost, billing) in enumerate(
            (
                ("ops", "estimate", "a-facts", 1_500_000_000, "api"),
                ("ops", "estimate", "a-facts", 250_000_000, "subscription"),  # a second segment, the fallback's
                ("dev", "estimate", "gone", None, None),  # unpriced, its attempt deleted
                ("ops", "meter", None, 9_000_000_000, "api"),  # the Gateway's own meter: never a run's estimate
                ("ops", "meter", "a-metered", 9_000_000_000, "api"),
            )
        ):
            _insert(c, "usage_facts", source=source, run_id=run, position=n, bot_id=bot, cost_nano=cost,
                    billing=billing, meter_key=f"m{n}" if source == "meter" else None, started_at=f"{day}10:0{n}:00",
                    metered_at=day, created_at=day)  # fmt: skip
        _insert(c, "runners", id="rn", label="Mac", owner_id="ana", token_hash="th", created_at=day)
        for aid, job, trigger, cost, billing in (
            ("a-facts", None, None, 7.0, "api"),  # it has facts: read from those
            ("a-metered", None, None, 0.5, "api"),  # metered only: read from its own row
            ("a-legacy", None, None, 0.25, None),
            ("a-flat", None, "task", 0.75, "subscription"),
            ("a-triggered", "j1", "task", 0.125, "api"),
            ("a-job-only", "j2", None, 4.0, "api"),  # no run record
        ):
            if job:
                _insert(c, "messages", id=job, created_at=day)
                _insert(c, "jobs", id=job, message_id=job, bot_id="ops", state="completed", created_at=day)
            _insert(c, "attempts", id=aid, job_id=job, bot_id="ops", runner_id="rn", generation=0, token_hash=aid,
                    state="completed", lease_until=day, created_at=f"{day}11:00:00", trigger=trigger,
                    est_cost_usd=cost, billing=billing)  # fmt: skip
        columns = "bot, started_at, est_cost_usd, billing"
        rows = {
            name: sorted(map(tuple, c.execute(f"SELECT {columns} FROM {source}")), key=repr)
            for name, source in (("costs", UR.RUN_COSTS), ("runs", UR.RUNS))
        }
        assert rows["costs"] == rows["runs"] and len(rows["costs"]) == 7
        window = (f"{day}00:00:00", f"{day}23:59:59")
        for subscription, ops in ((True, 3.375), (False, 2.375)):
            assert U.by_bot(c, *window, subscription) == {"ops": ops, "dev": 0.0}
            assert U.bots_spent(c, ["ops"], [window], subscription) == {window: {"ops": ops}}


def _uncategorized_before(c, money, cards, other, start, end, most):
    """The same rows as one OR over every posted row in the window: what `uncategorized` must still answer."""

    def marks(ids):
        return ",".join("?" * len(ids))

    return c.execute(
        f"SELECT f.id FROM fin_feed_txns f WHERE (f.money_account_id IN ({marks(money)}) OR f.card_id IN "
        f"({marks(cards)})) AND f.pending=0 AND f.txn_date>=? AND f.txn_date<=? AND (f.status='new' OR "
        "(f.status='posted' AND EXISTS (SELECT 1 FROM fin_lines l JOIN fin_entries e ON e.id=l.entry_id WHERE "
        f"l.entry_id=f.entry_id AND l.account_id IN ({marks(other)}) AND e.status='posted'))) "
        "ORDER BY f.txn_date DESC, f.id DESC LIMIT ?",
        (*money, *cards, start, end, *other, most),
    ).fetchall()


def _money(c, name):
    mid = SL.new_id()
    _insert(c, "fin_money_accounts", id=mid, book_id=SL.book(c).id, kind="bank", name=name, provider="mercury",
            account_id=account(c, "1000"), created_at=AT, created_by=OWNER)  # fmt: skip
    return mid


def _entry(c, eid, day, accounts, status="posted"):
    book = SL.book(c)
    _insert(c, "fin_entries", id=eid, book_id=book.id, entry_date=day, source="bank", status=status, created_at=AT,
            created_by=OWNER)  # fmt: skip
    for n, account_id in enumerate(accounts):
        _insert(c, "fin_lines", id=f"{eid}-{n}", entry_id=eid, book_id=book.id, line_no=n, entry_date=day,
                account_id=account_id, amount=1, currency=book.base_currency, original_amount=1, created_at=AT,
                created_by=OWNER)  # fmt: skip


def _feed(c, fid, money, day, status, entry=None, card=None, pending=0):
    _insert(c, "fin_feed_txns", id=fid, money_account_id=money, provider_id=fid, txn_date=day, amount=-1,
            currency="USD", status=status, entry_id=entry, card_id=card, pending=pending, created_at=AT,
            created_by=OWNER)  # fmt: skip


def test_uncategorized_answers_as_before_and_leaves_categorized_rows_unread(books):  # noqa: F811
    rnd = random.Random(11)
    with books.transaction() as c:
        cash, *other = (account(c, code) for code in ("1000", "6900", "6000"))
        mine, theirs = _money(c, "Mine"), _money(c, "Theirs")
        for n in range(80):
            day = f"2026-10-{rnd.randint(1, 28):02d}"
            status = rnd.choice(["new", "posted", "posted", "posted", "ignored"])
            entry = f"e{n}" if status != "new" else None
            if entry:  # none, one or several of its lines are on an Other expenses account
                lines = rnd.choice([[cash], [cash, other[0]], [other[0], other[0], other[1]]])
                _entry(c, entry, day, lines, rnd.choice(["posted", "posted", "reversed"]))
            _feed(c, f"f{n:02d}", rnd.choice([mine, theirs]), day, status, entry, rnd.choice([None, "k1", "k2"]),
                  int(rnd.random() < 0.1))  # fmt: skip
        window = ("2026-10-05", "2026-10-25")
        for scope in (([mine], []), ([], ["k1"]), ([mine], ["k1", "k2"])):
            for ids in ([], other[:1], other):
                for most in (3, 100):
                    got = [r["id"] for r in SAP.uncategorized(c, *scope, ids, *window, most)]
                    assert got == [r["id"] for r in _uncategorized_before(c, *scope, ids, *window, most)]
        assert len(got) == len(set(got)) > 10
        assert SAP.uncategorized(c, [], [], other, *window, 100) == []

        def read():
            return [r["id"] for r in SAP.uncategorized(c, [mine], [], other, *window, 100)]

        before, few = _steps(c, read)
        for n in range(100):
            _entry(c, f"done{n}", "2026-10-10", [cash])
            _feed(c, f"done{n}", mine, "2026-10-10", "posted", f"done{n}")
        after, many = _steps(c, read)
    assert after == before and many < few + 100, (few, many)


def test_waiting_walks_open_visits_only_while_a_check_is_live(company):
    stages = ({"name": "Spec", "owner": "bot:builder", "requirements": [
        {"kind": "owner_done"}, {"kind": "check", "settings": {"rubric": "It says who it is for."}}]},)  # fmt: skip
    with company.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", stages)
        row = X.new_task(c, "bot:builder", "Importer", pipeline_id="flow")
        X.say_done(c, row)
        visit = E.task(c, row["id"])["visit"]
        live = [r[0] for r in c.execute("SELECT id FROM requirements WHERE kind='check' AND withdrawn_at IS NULL")]
        assert TV.waiting(c)[0].tasks == [row["id"]]

        c.execute("UPDATE requirements SET withdrawn_at=? WHERE kind='check'", (H.now(),))
        TV.keep_place(c, "checks", TV.Owing([], (visit["entered_at"], visit["id"])))
        (checks, _skips), ran = _statements(c, lambda: TV.waiting(c))
        assert (checks.tasks, checks.place) == ([], None)
        assert not [s for s in ran if "FROM visits" in s]

        # The place kept from the last walk is past the task: a check live again still finds it, going round.
        c.execute(f"UPDATE requirements SET withdrawn_at=NULL WHERE id IN ({','.join('?' * len(live))})", live)
        assert TV.waiting(c)[0].tasks == [row["id"]]
