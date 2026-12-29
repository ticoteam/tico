"""Wave 5: the live server's slowest reads and longest write holds, each held to the shape that fixed it."""

import json
import random
import re
from collections import Counter

from backend import usage_records
from backend.modules.finance.finance.store import banking as SK
from backend.modules.finance.finance.store import tico
from backend.store import H
from backend.tests.helpers.finance_fixtures import books, finance_template, store  # noqa: F401 (fixtures)
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.watchers import hosted, report, task

SINCE = "2026-11-21T00:00:00.000Z"


def _shapes(ran):
    return Counter(re.sub(r"'(?:[^']|'')*'", "?", s) for s in ran)


def _steps(c, read):
    """What `read()` gives, and how many steps SQLite took for it: work that does not depend on the computer."""
    taken = [0]

    def step():
        taken[0] += 1

    c.set_progress_handler(step, 1)
    try:
        return read(), taken[0]
    finally:
        c.set_progress_handler(None, 0)


def _page_of_a_run_that_did(api, size):
    """A task whose bot replied from one run that, while it ran, wrote to `size` other threads, filed `size` tasks and
    added `size` links. The last message names a private task of Cara's."""
    store = api.app.state.store
    began, during, ended = (f"2026-12-{size:02d}T10:0{n}:00.000Z" for n in (0, 1, 5))
    with store.transaction() as c:
        hidden = H.task_create(c, "human:cara", f"Private {size}", "Secret", "human:cara", private=True, lint=False)
        c.execute(
            "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)",
            (began,),
        )
        parent = H.task_create(c, "human:ana", f"Release {size}", "Checklist", "bot:ops", lint=False)
        asked = H.task_comment(c, "human:ana", parent["id"], "Please ship it", wake=False)
        aid = f"run-{size}"
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
            ("job-" + aid, asked["id"], began, aid),
        )
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
            "started_at,finished_at,trigger,task_id,exit) "
            "VALUES(?,?,'ops','rn',0,?,'completed',?,?,?,?,'task',?,'ok')",
            (aid, "job-" + aid, aid, ended, began, began, ended, parent["id"]),
        )
        H.task_comment(c, "bot:ops", parent["id"], "Shipped", wake=False, extra_refs={"turn_id": aid})
        for n in range(size):
            side = H.open_conversation(c, "human:ana", ["human:ana", "bot:ops"], subject=f"Side {size}-{n}")
            first = H.say(c, "human:ana", "bot:ops", f"Tell me {n}", conversation_id=side["id"])
            refs = {"see": "task:" + hidden["id"]} if n == size - 1 else None
            told = H.say(
                c,
                "bot:ops",
                "human:ana",
                f"Told {n}",
                conversation_id=side["id"],
                in_reply_to=first["id"],
                refs=refs,
            )
            c.execute("UPDATE messages SET created_at=? WHERE id=?", (during, told["id"]))
            filed = H.task_create(c, "bot:ops", f"Follow up {size}-{n}", "Do it.", "human:ben", lint=False)
            linked = H.task_create(c, "human:ana", f"Linked {size}-{n}", "Do it.", "human:ben", lint=False)
            c.execute("UPDATE tasks SET created_at=? WHERE id=?", (during, filed["id"]))
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,added_by,created_at) "
                "VALUES(?,?,'url',?,'Notes','bot:ops',?)",
                (f"link-{size}-{n}", linked["id"], f"https://acme.example/{size}/{n}", during),
            )
    return parent["id"]


def test_what_a_run_did_elsewhere_is_checked_in_a_fixed_number_of_statements(api):
    from backend.tests.helpers.api import get

    ran = {}
    for size in (3, 24):
        path = "tasks/" + _page_of_a_run_that_did(api, size)
        get(api, path)
        page, ran[size] = traced(api, lambda path=path: get(api, path))
        did = Counter(d["kind"] for m in page["comments"] for d in (m.get("run") or {}).get("did", []))
        # The message that names Cara's private task is left out, as its own thread leaves it out.
        assert did == {"say": size - 1, "task": size, "link": size}
    grew = _shapes(ran[24]) - _shapes(ran[3])
    assert len(ran[24]) <= len(ran[3]) + 5, grew.most_common(20)


def _average_over_the_whole_window(c, bot, since, most):
    """The average as docs/usage.md defines it, straight from every run Tico records."""
    row = c.execute(
        "SELECT count(*), printf('%.9f', avg(cost)) FROM (SELECT id, sum(coalesce(est_cost_usd, 0)) AS cost "
        f"FROM {usage_records.RUNS} WHERE bot=? AND started_at >= ? AND finished_at IS NOT NULL "
        "AND coalesce(billing, 'api') != 'subscription' GROUP BY id ORDER BY max(started_at) DESC LIMIT ?)",
        (bot, since, most),
    ).fetchone()
    return row[1] if row[0] else None


def _run(c, bot, n, *, attempt="api", settled=True, facts=(), cost=None):
    """A run of `bot`, the `n`th to start: its attempt, and a usage fact per (billing, nanodollars) in `facts`."""
    rid, at = f"{bot}-{n:05d}", f"2026-12-{1 + n // 1440:02d}T{n // 60 % 24:02d}:{n % 60:02d}:00.000Z"
    c.execute(
        "INSERT INTO attempts(id,bot_id,created_at,settled_at,trigger,est_cost_usd,billing) VALUES(?,?,?,?,'task',?,?)",
        (rid, bot, at, at if settled else None, cost, attempt),
    )
    for position, (billing, nano) in enumerate(facts):
        c.execute(
            "INSERT INTO usage_facts(source,run_id,position,bot_id,billing,cost_nano,started_at,metered_at,created_at) "
            "VALUES('estimate',?,?,?,?,?,?,?,?)",
            (rid, position, bot, billing, nano, at, at, at),
        )


def test_a_bots_average_run_is_the_whole_windows_without_reading_it(api):
    rnd = random.Random(5)
    with api.app.state.store.transaction() as c:
        for bot in ("mixed", "few", "flat"):
            for n in range(120):
                priced = rnd.choice(("api", None))
                kind = rnd.choice(("facts", "facts", "fallback", "none", "running", "subscription"))
                if bot == "flat" or (bot == "few" and n % 13):
                    kind = "subscription"
                nano = rnd.randrange(10**9)
                if kind == "facts":
                    _run(c, bot, n, facts=[(priced, nano)])
                elif kind == "fallback":  # part on the subscription, then on a key: only the key's part counts
                    _run(c, bot, n, facts=[("subscription", nano), (priced, nano // 2), ("api", None)])
                elif kind == "none":  # it counted nothing, so its attempt alone says it ran
                    _run(c, bot, n, attempt=priced, cost=rnd.choice((None, 0.25)))
                elif kind == "running":
                    _run(c, bot, n, settled=False)
                else:
                    _run(c, bot, n, attempt="subscription", facts=[("subscription", nano)] if n % 2 else ())
        for bot in ("mixed", "few", "flat", "nobody"):
            for since in (SINCE, "2026-12-01T01:30:00.000Z", "2027-01-01T00:00:00.000Z"):
                for most in (1, 5, 20, 500):
                    want = _average_over_the_whole_window(c, bot, since, most)
                    assert tico.bot_average_run(c, bot, since, most) == want, (bot, since, most)
        assert [tico.bot_average_run(c, "mixed", SINCE, most) for most in (0, -1)] == [None, None]


def test_a_bots_average_run_costs_the_same_however_much_it_ran(api):
    steps = {}
    with api.app.state.store.transaction() as c:
        for size in (100, 1500):
            for n in range(size):
                _run(c, f"busy{size}", n, facts=[("api", 10**7)])
                _run(c, f"flat{size}", n, attempt="subscription", facts=[("subscription", 10**7)])
            for bot, average in (("busy", "0.010000000"), ("flat", None)):
                got, steps[bot, size] = _steps(
                    c, lambda bot=bot, size=size: tico.bot_average_run(c, f"{bot}{size}", SINCE, 20)
                )
                assert got == average
    assert steps["busy", 1500] < steps["busy", 100] * 1.2, steps
    assert steps["flat", 1500] < steps["flat", 100] * 1.2, steps


def _feed_row(c, money, key, kind, status, day, amount=100, counterparty="", raw=None):
    c.execute(
        "INSERT INTO fin_feed_txns(id,money_account_id,provider_id,txn_date,amount,currency,counterparty,status,kind,"
        "raw,created_at,created_by) VALUES(?,?,?,?,?,'USD',?,?,?,?,?,'system')",
        (key, money, key, day, amount, counterparty, status, kind, json.dumps(raw or {}), SINCE),
    )


def test_what_a_stripe_sync_waits_on_is_found_without_walking_the_posted_feed(books):  # noqa: F811
    found, steps = {}, {}
    with books.transaction() as c:
        book = c.execute("SELECT id FROM fin_books").fetchone()[0]
        for mid, kind in (("m-stripe", "stripe"), ("m-bank", "bank")):
            c.execute(
                "INSERT INTO fin_money_accounts(id,book_id,kind,name,provider,created_at,created_by) "
                "VALUES(?,?,?,?,?,?,'system')",
                (mid, book, kind, kind, kind, SINCE),
            )
        _feed_row(c, "m-stripe", "sent", "payout", "posted", "2026-10-02", -500, raw={"link": "po_1", "amount": -500})
        _feed_row(
            c, "m-stripe", "sent-later", "payout", "posted", "2026-10-09", -700, raw={"link": "po_2", "amount": -700}
        )
        _feed_row(
            c, "m-stripe", "returned", "payout", "posted", "2026-10-03", -900, raw={"link": "po_3", "amount": -900}
        )
        _feed_row(
            c, "m-stripe", "return", "payout_failure", "new", "2026-10-04", 900, raw={"link": "po_3", "amount": 900}
        )
        _feed_row(c, "m-stripe", "refund", "refund", "new", "2026-10-05", -50, raw={"link": "ch_9"})
        _feed_row(c, "m-stripe", "summed", "charge", "new", "2026-10-05", 60, raw={"summary": 1})
        _feed_row(c, "m-bank", "deposit", "", "new", "2026-10-06", 800, "STRIPE")
        _feed_row(c, "m-bank", "other", "", "new", "2026-10-06", 800, "Acme")
        first, last = "0001-01-01", "2026-10-08"
        kinds = ("refund", "payout_failure")
        reads = {
            "transit": lambda: SK.stripe_transit(c, book, start=first, end=last, amount=None, most=200),
            "deposits": lambda: SK.stripe_deposits(c, book, start=first, end=last, amount=None, most=200),
            "waiting": lambda: SK.stripe_waiting(c, "m-stripe", kinds, 200),
            "unsettled": lambda: SK.stripe_unsettled(c, "m-stripe", ("charge", *kinds), 200),
            "summary": lambda: SK.stripe_summary_rows(c, "m-stripe"),
        }
        for size in (0, 600):
            for n in range(size):
                day = f"2026-09-{1 + n % 28:02d}"
                _feed_row(c, "m-stripe", f"sale-{n}", "charge", "posted", day, raw={"link": f"ch_{n}"})
                _feed_row(c, "m-bank", f"bank-{n}", "", "posted", day, 800, "STRIPE")
            for name, read in reads.items():
                rows, steps[name, size] = _steps(c, read)
                found[name, size] = [r["id"] for r in rows]
        assert SK.stripe_waiting(c, "m-stripe", (), 200) == SK.stripe_unsettled(c, "m-stripe", (), 200) == []
    want = {
        "transit": ["sent"],
        "deposits": ["deposit"],
        "waiting": ["return", "refund"],
        "unsettled": ["return", "refund"],
        "summary": ["summed"],
    }
    for name, ids in want.items():
        assert found[name, 0] == found[name, 600] == ids, name
        assert steps[name, 600] < steps[name, 0] * 1.2 + 50, (name, steps)


def _active_with(c, tid):
    """The other work the wake for task `tid` lists, in order."""
    for row in c.execute(
        "SELECT refs FROM messages WHERE conversation_id=(SELECT conversation_id FROM tasks WHERE id=?)", (tid,)
    ):
        reconcile = json.loads(row["refs"] or "{}").get("reconcile")
        if reconcile:
            return [t["title"] for t in reconcile["active"]]
    return []


def test_a_filed_task_lists_the_pairs_first_open_work_once_in_queue_order(api):
    with api.app.state.store.transaction() as c:

        def filed(title, by="human:ana", to="bot:ops", **more):
            return H.task_create(c, by, title, "Do it.", to, lint=False, deduplicate=False, **more)["id"]

        first = filed("asked 0")
        for n in range(1, 6):
            filed(f"asked {n}")
            c.execute("UPDATE tasks SET rank=? WHERE id=?", (9.0 + n, filed(f"back {n}", "bot:ops", "human:ana")))
        H.task_move(c, "human:ana", first, "closed", "Not needed")
        c.execute("UPDATE tasks SET rank=-5 WHERE id=?", (first,))
        c.execute("UPDATE tasks SET rank=NULL WHERE title='asked 1'")
        c.execute("UPDATE tasks SET rank=0.5 WHERE title='asked 5'")
        filed("someone else's", "human:ben")
        newest = filed("newest")
        assert _active_with(c, newest) == [
            "asked 5",
            "asked 2",
            "asked 3",
            "asked 4",
            *(f"back {n}" for n in range(1, 5)),
        ]
        ranks = dict(c.execute("SELECT title, rank FROM tasks WHERE owner_id='bot:ops' AND status='open'").fetchall())
        assert ranks["newest"] == max(r for r in ranks.values() if r is not None)
        assert ranks["newest"] == ranks["someone else's"] + 1
        # A bot that files for itself has one direction, not the same tasks twice.
        filed("own 1", "bot:ops")
        assert _active_with(c, filed("own 2", "bot:ops")) == ["own 1"]


def test_a_watcher_event_does_not_read_each_open_task_of_its_bot(api):
    """A report applies every event in one transaction, so each task it files is time every other writer waits."""
    runner = hosted(api)
    report(api, runner, task("k:first"))
    with api.app.state.store.transaction() as c:
        requester = c.execute("SELECT requester_id FROM tasks WHERE owner_id='bot:ops'").fetchone()[0]

        def file_one():
            return H.task_create(c, requester, "One more", "Do it.", "bot:ops", lint=False, deduplicate=False)

        file_one()
        _, few = _steps(c, file_one)
        for n in range(400):
            c.execute(
                "INSERT INTO tasks(id,title,body,requester_id,owner_id,status,rank,created_at,updated_at) "
                "VALUES(?,?,'Text',?,'bot:ops','open',?,?,?)",
                (f"open-{n}", f"Open {n}", requester, float(n), SINCE, SINCE),
            )
        _, many = _steps(c, file_one)
    # Its queue's ends come off an index entry per open task (about ten steps); reading and sorting each row takes 36.
    assert many - few < 400 * 20, (few, many)
