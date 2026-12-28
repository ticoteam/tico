"""History (GET /api/v2/history) and a bot's files read what a page needs, not the company's whole past: the same answer
as the whole-history checks give, for work that does not grow with the runs, rooms and tasks behind the page."""

import json
import random
from dataclasses import replace

import pytest

from backend import history_log, read_cache, threads
from backend.auth import Identity
from backend.config import Settings
from backend.history_log import CHANGES
from backend.privacy_index import ReadIndex
from backend.store import H, Store
from backend.tests.helpers.api import get, setup_attempt
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.statement_scope import measuring, recorder

OTHERS = 1000  # moves, and runs, of teammates a filter does not ask for
STEP = 10  # SQLite calls the progress handler once every this many virtual machine steps
BOB = Identity("human:bob", "human")  # may not read Ana's private task
ANA = Identity("human:ana", "human")
CARA = Identity("human:cara", "human")


def at(minute, micro=0):
    """A stored time, `minute` minutes into the history."""
    days, minute = divmod(minute, 1440)
    return f"2026-{1 + days // 28:02}-{1 + days % 28:02}T{minute // 60:02}:{minute % 60:02}:00.{micro:06}Z"


class WholeHistory(ReadIndex):
    """The same event check over every run ever made: what a page's lookups must agree with."""

    def __init__(self, c, who, **kwargs):
        super().__init__(c, who, **kwargs)
        self.runs = {
            r["id"]: r
            for r in c.execute(
                "SELECT a.id,a.bot_id,a.created_at,a.finished_at,a.lease_until,j.message_id FROM attempts a "
                "JOIN jobs j ON j.id=a.job_id"
            )
        }
        c.execute("SELECT id,task_id FROM attempts WHERE task_id IS NOT NULL").fetchall()

    def is_attempt(self, aid):
        return aid in self.runs

    def is_meeting(self, mid):
        return self.c.execute("SELECT 1 FROM live_meetings WHERE id=?", (mid,)).fetchone() is not None

    def active_at(self, bot, ts):
        return [
            r["id"]
            for r in self.runs.values()
            if r["bot_id"] == bot and r["created_at"] <= ts <= (r["finished_at"] or r["lease_until"])
        ]

    def event(self, target, actor, ts, detail):
        return super().event(target, actor, ts, detail) and self.tag(target, False)


def add_runs(c, runs):
    """(id, bot, start, end or None, lease, task or None) runs, each with its own message and job."""
    runs = list(runs)
    c.executemany(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
        "VALUES('m-'||?,'room','human:ana','bot:'||?,'say','x','{}',?)",
        [(aid, bot, start) for aid, bot, start, *_ in runs],
    )
    c.executemany(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES('j-'||?,'m-'||?,?,'completed',?)",
        [(aid, aid, bot, start) for aid, bot, start, *_ in runs],
    )
    c.executemany(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,created_at,finished_at,"
        "lease_until,task_id,trigger) VALUES(?,'j-'||?,?,'box',1,?,'completed',?,?,?,?,'chat')",
        [(aid, aid, bot, aid, start, end, lease, task) for aid, bot, start, end, lease, task in runs],
    )


def short_runs(first, count, bot="ops"):
    """Public runs of 5 minutes, one every 10."""
    return (
        (f"{bot}-{i:05}", bot, at(i * 10), at(i * 10 + 5), at(i * 10 + 8), None) for i in range(first, first + count)
    )


@pytest.fixture
def store(tmp_path):
    s = Store(Settings(db_path=tmp_path / "hub.sqlite"))
    s.initialize()
    with s.transaction() as c:
        for bot in ("ops", "desk"):
            c.execute("INSERT OR IGNORE INTO bots(id,slug,created_at) VALUES(?,?,?)", (bot, bot, at(0)))
        c.execute("INSERT OR IGNORE INTO humans(id,name) VALUES('ana','Ana')")
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('box','Box','ana','box',?)", (at(0),)
        )
        c.execute(
            "INSERT INTO conversations(id,kind,subject,audience,created_at) VALUES('room','chat','Room','company',?)",
            (at(0),),
        )
        for tid, private in (("secret", 1), ("plain", 0)):
            c.execute(
                "INSERT INTO tasks(id,title,requester_id,owner_id,status,private,created_at,updated_at) "
                "VALUES(?,?,'human:ana','bot:ops','open',?,?,?)",
                (tid, tid, private, at(0), at(0)),
            )
    return s


def snapshot(store, read):
    with store.read() as c:
        c.execute("BEGIN")
        try:
            return read(c)
        finally:
            c.rollback()


def measured(c, work):
    """(what `work` returns, the virtual machine steps it ran)."""
    ticks = [0]

    def tick():
        ticks[0] += 1

    c.set_progress_handler(tick, STEP)
    try:
        return work(), ticks[0] * STEP
    finally:
        c.set_progress_handler(None, 0)


RUNS = 5200
LAST = RUNS * 10  # the minute after the newest short run


@pytest.fixture
def history(store):
    """5,200 short public runs of ops, and among them runs of Ana's private task: one lasting most of the history, one
    in the middle, two with no end (NULL and ''), one with no job. desk has a short history of its own."""
    with store.transaction() as c:
        add_runs(c, short_runs(0, RUNS))
        add_runs(c, short_runs(0, 40, "desk"))
        add_runs(
            c,
            [
                ("long", "ops", at(1001), at(30_000), at(1010), "secret"),
                ("middle", "ops", at(40_002), at(40_003), at(40_100), "secret"),
                ("open", "ops", at(LAST + 10), None, at(LAST + 20), "secret"),
                ("blank", "ops", at(LAST + 30), "", at(LAST + 40), "secret"),
                ("public", "ops", at(LAST + 50), at(LAST + 60), at(LAST + 55), "plain"),
            ],
        )
        c.execute(
            "INSERT INTO attempts(id,bot_id,created_at,finished_at,lease_until,task_id) VALUES('jobless','ops',?,?,?,'secret')",
            (at(LAST + 100), at(LAST + 110), at(LAST + 110)),
        )
    return store


def edges(minute):
    """A run's end as a time just before it, at it and just after it."""
    return at(minute - 1, 999_999), at(minute), at(minute, 1)


def test_a_bot_event_is_hidden_exactly_while_a_run_its_reader_may_not_read_is_under_way(history):
    """Both ends of a run count, an unfinished run lasts to its lease, and the newest runs being short never hides that
    an old one was still going."""
    hidden, shown = [], []
    for start, end in ((1001, 30_000), (40_002, 40_003), (LAST + 10, LAST + 20), (LAST + 30, LAST + 40)):
        before, first, after = edges(start)
        hidden += [first, after]
        shown.append(before)
        before, last, after = edges(end)
        hidden += [before if end - start > 1 else last, last]
        shown.append(after)
    shown += [at(0), at(LAST + 55), at(LAST + 105), at(LAST + 5000)]
    times = [*hidden, *shown]

    def answers(c, who, bot):
        # Newest first as a page reads them, oldest first, and mixed: what is loaded so far never changes an answer.
        orders = [sorted(times, reverse=True), sorted(times), random.Random(9).sample(times, len(times))]
        found = []
        for order in orders:
            index = ReadIndex(c, who)
            by_time = {ts: index.event("nothing", "bot:" + bot, ts, "{}") for ts in order}
            found.append([by_time[ts] for ts in times])
        return found

    for order in snapshot(history, lambda c: answers(c, BOB, "ops")):
        assert order == [False] * len(hidden) + [True] * len(shown)
    for who, bot in ((ANA, "ops"), (BOB, "desk"), (BOB, "never-ran")):
        for order in snapshot(history, lambda c, who=who, bot=bot: answers(c, who, bot)):
            assert all(order)


def test_event_checks_agree_with_the_whole_history(history):
    """Every kind of target an audit row names, by a bot and by a person, at times drawn from the whole history."""
    with history.transaction() as c:
        for tag, tid in (("on-secret", "secret"), ("on-plain", "plain")):
            c.execute(
                "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)", (tag, tag, tag, at(0), at(0))
            )
            c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (tid, tag))
        for mid, owner in (("anas-call", "human:ana"), ("bobs-call", "human:bob")):
            c.execute(
                "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,created_at,updated_at,started_at,"
                "visibility) VALUES(?,?,'Call','live',30000,?,?,?,'private')",
                (mid, owner, at(0), at(0), at(0)),
            )
        for mid, refs, deleted in (("said", "{}", None), ("gone", "{}", at(5)), ("about", '{"task":"secret"}', None)):
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,kind,body,refs,created_at,deleted_at) "
                "VALUES(?,'room','human:ana','say','x',?,?,?)",
                (mid, refs, at(1), deleted),
            )
    denied = {"secret", "on-secret", "anas-call", "gone", "about", "long", "open"}
    read = {"plain", "on-plain", "bobs-call", "said", "ops-00100", "public", "jobless", "no-such-row", "", None}
    pick = random.Random(21)
    times = [at(pick.randrange(LAST + 200), pick.choice((0, 1))) for _ in range(60)]

    def both(c, who):
        page, whole = ReadIndex(c, who, rooms=True), WholeHistory(c, who, rooms=True)
        rows = [
            (t, a, ts, "{}") for t in sorted(denied | read, key=str) for a in ("bot:ops", "human:ana") for ts in times
        ]
        rows += [("x", "human:ana", times[0], json.dumps({"task": tid})) for tid in ("secret", "plain")]
        return rows, [page.event(*row) for row in rows], [whole.event(*row) for row in rows]

    rows, page, whole = snapshot(history, lambda c: both(c, BOB))
    assert page == whole
    by_person = {
        row[0]: answer for row, answer in zip(rows, page, strict=True) if row[1] == "human:ana" and row[0] != "x"
    }
    assert by_person == dict.fromkeys(denied, False) | dict.fromkeys(read, True)
    assert page[-2:] == [False, True]
    rows, page, whole = snapshot(history, lambda c: both(c, ANA))
    assert page == whole
    assert page.count(True) > len(times) * len(read)


def test_nobody_is_denied_a_task_by_a_tag_when_they_are_denied_none(store):
    """The tag history is not read then: every tag's events pass its check, as they do when it is asked."""
    with store.transaction() as c:
        c.execute("DELETE FROM tasks WHERE id='secret'")
        c.execute("INSERT INTO tags(id,key,label,created_at,updated_at) VALUES('t','t','t',?,?)", (at(0), at(0)))
        c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES('plain','t')")

    def answers(c):
        index = ReadIndex(c, BOB)
        assert not index.denied
        return index.event("t", "human:ana", at(1), "{}"), index.tag("t", False)

    assert snapshot(store, answers) == (True, True)


def test_a_page_of_event_checks_does_not_read_the_whole_run_history(history):
    recent = [(f"e{i}", "bot:ops", at(LAST - i * 10 - 3), "{}") for i in range(20)]

    def cost(kind):
        def page(c):
            index = kind(c, BOB)
            return [index.event(*row) for row in recent]

        return snapshot(history, lambda c: measured(c, lambda: page(c)))

    cost(ReadIndex)  # the first read of a connection also fills caches that every later one shares
    page, few = cost(ReadIndex)
    whole, many = cost(WholeHistory)
    assert page == whole and all(page)
    assert few * 8 < many, (few, many)
    with history.transaction() as c:
        add_runs(c, short_runs(RUNS + 100, 2000, "desk"))
        add_runs(c, ((f"old-{i}", "ops", at(i, 1), at(i, 2), at(i, 3), None) for i in range(2000)))
    _, later = cost(ReadIndex)
    assert later <= few * 1.2, (few, later)


# What each room holds: the name of the room, then the message in it. The rooms a meeting put a turn in are the first
# four; the rest look alike and are not.
MEETING_INPUTS = {
    "asked": {"turn": "t-ops"},
    "message-deleted": {"turn": "t-ops", "deleted_at": at(9)},
    "message-hidden": {"turn": "t-ops", "hidden_at": at(9)},
    "turn-skipped": {"turn": "t-desk", "to": "bot:desk"},
    "ordinary-notice": {},
    "turn-deleted": {"turn": "t-gone"},
    "turn-null": {"turn": None},
    "another-meeting": {"turn": "t-ops", "meeting": "other"},
    "another-bot": {"turn": "t-ops", "to": "bot:desk"},
    "said-by-a-person": {"turn": "t-ops", "from": "human:ana"},
}


def test_the_rooms_a_meeting_put_a_turn_in_are_the_same_through_the_meeting_index(store):
    """The messages that name a meeting turn are read through their own index, never every message Tico sent, and the
    rooms found are the ones that whole read found."""
    whole = (
        "SELECT DISTINCT m.conversation_id FROM messages m JOIN live_meeting_turns t "
        "ON t.id=json_extract(m.refs,'$.live_meeting.turn_id') "
        "AND t.meeting_id=json_extract(m.refs,'$.live_meeting.meeting_id') "
        "WHERE m.sender_id=? AND m.recipient_id='bot:'||t.bot"
    )
    with store.transaction() as c:
        for mid in ("call", "other"):
            c.execute(
                "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,created_at,updated_at,started_at,"
                "visibility) VALUES(?,'human:ana','Call','live',30000,?,?,?,'private')",
                (mid, at(0), at(0), at(0)),
            )
        for tid, bot, status in (
            ("t-ops", "ops", "replied"),
            ("t-desk", "desk", "skipped"),
            ("t-gone", "ops", "replied"),
        ):
            c.execute(
                "INSERT INTO live_meeting_turns(id,meeting_id,bot,source_key,status,created_at) VALUES(?,'call',?,?,?,?)",
                (tid, bot, tid, status, at(1)),
            )
        for room in (*MEETING_INPUTS, "bound"):
            c.execute(
                "INSERT INTO conversations(id,kind,subject,audience,room_key,created_at) VALUES(?,'chat','x','company',?,?)",
                (room, "live-meeting:call" if room == "bound" else None, at(0)),
            )
        for room, says in MEETING_INPUTS.items():
            refs = {"live_meeting": {"turn_id": says.get("turn"), "meeting_id": says.get("meeting", "call")}}
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at,deleted_at,"
                "hidden_at) VALUES(?,?,?,?,'say','x',?,?,?,?)",
                (
                    "in-" + room,
                    room,
                    says.get("from", H.TICO_ACTOR),
                    says.get("to", "bot:ops"),
                    json.dumps(refs if "turn" in says else {}),
                    at(2),
                    says.get("deleted_at"),
                    says.get("hidden_at"),
                ),
            )
        c.execute("DELETE FROM live_meeting_turns WHERE id='t-gone'")

    def found(c):
        ran = []
        c.set_trace_callback(ran.append)
        index = ReadIndex(c, BOB, rooms=True)
        c.set_trace_callback(None)
        [statement] = [s for s in ran if "JOIN live_meeting_turns" in s]
        plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + statement)]
        before = {row[0] for row in c.execute(whole, (H.TICO_ACTOR,))}
        return index.bound_rooms, index.meeting_rooms, before, plan

    bound, rooms, before, plan = snapshot(store, found)
    assert bound == {"bound"}
    assert rooms - bound == before == set(list(MEETING_INPUTS)[:4])
    assert [line for line in plan if " m " in line + " "] == ["SCAN m USING INDEX messages_live_meeting_input"], plan


# The Log


@pytest.fixture
def log(api):
    """Every kind of row from three people and two bots, with many rows sharing one time, and Ana's private task among
    the runs' and moves'."""
    setup_attempt(api)
    pick = random.Random(5)
    with api.app.state.store.transaction() as c:
        run = c.execute("SELECT runner_id FROM attempts").fetchone()[0]
        room = threads.create(c, "human:ana", title="Everyone", audience="company")["id"]
        secret = H.task_create(c, "human:ana", "Private launch", "", "human:ben", lint=False, private=True)["id"]
        plain = H.task_create(c, "human:cara", "Pricing page", "", "bot:ops", lint=False, private=False)["id"]
        actions = ("page.edit", "docs.updated", "routine.updated", "bot.owners_changed", "person.access_edited")
        for i in range(90):
            when, bot = at(pick.randrange(30)), pick.choice(("ops", "inbox"))
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
                "VALUES(?,?,'human:ana',?,'say','x','{}',?)",
                (f"m{i}", room, "bot:" + bot, when),
            )
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES(?,?,?,'completed',?)",
                (f"j{i}", f"m{i}", bot, when),
            )
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,created_at,finished_at,"
                "lease_until,task_id,trigger) VALUES(?,?,?,?,1,?,'completed',?,?,?,?,'chat')",
                (f"a{i}", f"j{i}", bot, run, f"h{i}", when, when, when, pick.choice((secret, plain, None))),
            )
            c.execute(
                "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)",
                (
                    f"e{i}",
                    at(pick.randrange(30)),
                    pick.choice(("human:ana", "human:cara", "bot:ops", "bot:inbox")),
                    pick.choice(actions),
                    pick.choice(("ops", "cara", "x")),
                    json.dumps({"task": secret} if i % 9 == 0 else {}),
                ),
            )
    return api


def walk(api, who, query, limit):
    """Every item of the Log for this query, a page of `limit` at a time."""
    items, before = [], ""
    while True:
        page = get(api, f"history?limit={limit}{query}{before}", token=who + "-test")
        items += page["items"]
        assert len(page["items"]) <= limit
        if not page["next"]:
            return items
        before = "&before=" + page["next"]


def test_small_pages_of_the_log_hold_every_row_once_in_order(log):
    """A full page stops the kinds still to read at its oldest row: rows sharing that time are still on it, or on the
    next page. One page big enough for everything never stops early, so it says what the small ones must add up to."""
    for who, query, limit in (("ana", "", 11), ("ana", "&kind=change", 3), ("ben", "", 17), ("cara", "", 13)):
        whole = get(log, "history?limit=200" + query, token=who + "-test")
        assert whole["next"] is None
        assert walk(log, who, query, limit) == whole["items"]
    ana, cara = (get(log, "history?limit=200", token=who + "-test")["items"] for who in ("ana", "cara"))
    assert {i["kind"] for i in ana} >= {"run", "change", "permission.changed"}
    assert len(ana) > len(cara) > 20


def test_one_actors_log_is_that_actors_rows_of_the_whole_log(log):
    """A person or a bot is found through their own rows, and the answer is the whole Log's, narrowed."""
    for who in ("ana", "cara"):
        whole = get(log, "history?limit=200", token=who + "-test")["items"]
        for scope, actor in (("bot=ops", "bot:ops"), ("person=ana", "human:ana"), ("person=cara", "human:cara")):
            theirs = [item for item in whole if actor in (item["actor"], item["about"])]
            assert walk(log, who, "&" + scope, 200) == walk(log, who, "&" + scope, 19) == theirs
            assert theirs


def test_a_full_page_checks_no_older_rows_and_one_actors_page_nobody_elses(log, monkeypatch):
    checked = []
    real = ReadIndex.event

    def event(self, target, actor, ts, detail):
        checked.append((actor, ts))
        return real(self, target, actor, ts, detail)

    monkeypatch.setattr(ReadIndex, "event", event)
    with log.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,'x','{}')",
            [
                (f"old-{action}-{i}", at(0), "bot:ops", action)
                for action in ("page.edit", "docs.updated", "routine.updated")
                for i in range(100)
            ],
        )
    page = get(log, "history?limit=5&kind=run,change")
    assert len(page["items"]) == 5
    assert all(ts >= page["items"][-1]["at"] for _, ts in checked) and len(checked) < 60, len(checked)
    checked.clear()
    page = get(log, "history?limit=200&kind=run,change&person=cara")
    assert page["items"] and {actor for actor, _ in checked} == {"human:cara"}


def test_a_full_page_stops_the_kinds_still_to_read_at_its_own_last_row_not_the_row_after_it(log, monkeypatch):
    first, *_, last = CHANGES
    page, after, between = [at(m) for m in range(100, 105)], at(50), [at(m) for m in range(60, 80)]
    tied = page[0]
    with log.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,'human:cara',?,'x','{}')",
            [(f"first-{when}", when, first) for when in (*page, after)]
            + [(f"last-{when}", when, last) for when in (*between, tied)],
        )
    checked = []
    real = ReadIndex.event

    def event(self, target, actor, ts, detail):
        checked.append(ts)
        return real(self, target, actor, ts, detail)

    monkeypatch.setattr(ReadIndex, "event", event)
    query = "&kind=change&to=" + at(200)  # before the rows the fixture's own setup makes now
    shown = get(log, "history?limit=5" + query)
    assert [item["at"] for item in shown["items"]] == page[::-1] and shown["next"]
    assert after in checked and tied in checked and not set(between) & set(checked)
    assert walk(log, "ana", query, 5) == get(log, "history?limit=200" + query)["items"]


def test_everyones_filtered_log_is_those_rows_of_what_they_may_read(log):
    """A filter only narrows. Whoever reads, and whoever they ask for, the answer is the whole Log they may read, less
    the rows that are neither by nor about one of those asked for: a private task's moves stay with who may read it."""
    store, auth = log.app.state.store, log.app.state.auth
    pick = random.Random(7)
    people = ("human:ana", "human:ben", "human:cara", "bot:ops", "bot:inbox")
    with store.transaction() as c:
        for i in range(12):
            asker, owner = pick.choice(people[:3]), pick.choice(people)
            made = H.task_create(c, asker, f"Task {i}", "", owner, lint=False, private=i % 3 == 0)["id"]
            c.executemany(
                "INSERT INTO history_events(id,subject_type,subject_id,kind,actor_id,data,created_at) "
                "VALUES(?,'task',?,'move',?,'{\"move\":\"forward\"}',?)",
                [(f"move-{i}-{n}", made, pick.choice(people), at(pick.randrange(30))) for n in range(8)],
            )

    def read(who, actors, limit):
        rows, before = [], ""
        while True:
            with store.read() as c:
                page, more = history_log._read(
                    log.app, store, auth, c, who, list(history_log.KINDS), actors, "", "", before, limit
                )
            rows += page
            if not more:
                return rows
            before = f"{page[-1]['at']}|{page[-1]['rid']}"

    sizes = set()
    for who in (ANA, Identity("human:ben", "human"), CARA, Identity("bot:ops", "bot"), Identity("bot:inbox", "bot")):
        whole = read(who, None, 2000)
        sizes.add(len(whole))
        for actors in (
            {"bot:inbox"},
            {"human:ben"},
            {"bot:ops", "human:cara"},
            {"bot:inbox", "human:ana", "human:ben"},
        ):
            theirs = [row for row in whole if {row["actor"], row["about"]} & actors]
            assert theirs, (who, actors)
            assert read(who, actors, 2000) == read(who, actors, 23) == theirs
    assert len(sizes) > 3  # these readers may not all read the same rows


def test_a_teams_log_passes_over_everybody_elses_moves_and_runs_inside_the_index(log, monkeypatch):
    """Whose rows a filter asks for is settled by the index that orders them: nobody else's row is read or checked for
    who may see it, and the page is the whole Log's rows of theirs, a task they own that somebody else moved too."""
    store, auth = log.app.state.store, log.app.state.auth
    with store.transaction() as c:
        task = c.execute("SELECT id FROM tasks WHERE title='Pricing page'").fetchone()[0]
        mine = H.task_create(c, "human:ana", "Inbox rules", "", "bot:inbox", lint=False, private=False)["id"]
        c.executemany(
            "INSERT INTO history_events(id,subject_type,subject_id,kind,actor_id,data,created_at) "
            "VALUES(?,'task',?,'move',?,'{\"move\":\"forward\"}',?)",
            [(f"theirs-{i}", task, "human:ana", at(i)) for i in range(OTHERS)]
            + [("done-by-it", task, "bot:inbox", at(5)), ("of-its-task", mine, "human:ana", at(6))],
        )
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('box','Box','ana','box',?)", (at(0),)
        )
        c.execute(
            "INSERT INTO conversations(id,kind,subject,audience,created_at) VALUES('room','chat','x','company',?)",
            (at(0),),
        )
        add_runs(c, short_runs(0, OTHERS))
    connect, steps, checked = history_log.sql.connect, [0], []

    def tick():
        steps[0] += STEP

    def counted(*args, **kwargs):
        conn = connect(*args, **kwargs)
        limit = conn.set_progress_handler

        def handler(*_):
            del conn.set_progress_handler  # a pooled connection goes back as it came
            limit(tick, STEP)

        conn.set_progress_handler = handler
        return conn

    def content(self, parts, _real=ReadIndex.content):
        checked.append(parts)
        return _real(self, parts)

    monkeypatch.setattr(history_log.sql, "connect", counted)
    monkeypatch.setattr(ReadIndex, "content", content)

    def read(kind, actors):
        steps[0], checked[:] = 0, []
        with store.read() as c:
            rows, more = history_log._read(log.app, store, auth, c, ANA, [kind], actors, "", "", None, 5000)
        assert not more
        return rows, steps[0], len(checked)

    team = {"bot:inbox", "human:ben"}
    for kind in ("task", "run"):
        whole, _, _ = read(kind, None)
        rows, few, checks = read(kind, team)
        assert rows and rows == [row for row in whole if {row["actor"], row["about"]} & team]
        assert len(whole) - len(rows) >= OTHERS
        assert checks <= len(rows)
        # A row passed over in the index alone; reading its task, or its run, to know whose it is takes 30 and more.
        assert few < OTHERS * 27, (kind, few)


# Files


def rooms(c, i):
    """(scope, task) of each kind of place a file can belong to, made new for group `i`."""
    public = H.task_create(c, "human:cara", f"Public {i}", "", "bot:ops", lint=False, private=False)["id"]
    private = H.task_create(c, "human:ben", f"Private {i}", "", "bot:ops", lint=False, private=True)["id"]
    made = [("bot", None), ("bot", private), ("task:" + public, public), ("task:" + private, private)]

    def room(audience, owner, root=None, task=None):
        cid = H.new_id()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,participants,audience,owner_id,created_at,root_id,task_id) "
            "VALUES(?,'chat','Room',?,?,?,?,?,?)",
            (cid, json.dumps([owner, "bot:ops"]), audience, owner, H.now(), root or cid, task),
        )
        made.append(("conversation:" + cid, None))
        return cid

    for audience, members in (("company", []), ("members", []), ("members", ["human:cara"])):
        thread = threads.create(c, "human:ben", title=f"Thread {i}", audience=audience, members=members)
        made.append(("conversation:" + thread["id"], None))
    own = room("personal", "human:ben")
    c.execute(
        "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
        "VALUES(?,?,'human:ben','owner','human:ben',?,?)",
        (H.new_id(), own, H.now(), H.now()),
    )
    home = room("participants", "human:cara")
    room("participants", "human:cara", root=home)
    room("task", "human:cara", task=private)
    moved = room("personal", "human:ben")  # a room of Ben's that went into a chat of Cara's: read as that chat
    c.execute(
        "INSERT INTO home_merges(conversation_id,home_id,bot_id,created_at) VALUES(?,?,'ops',?)", (moved, home, H.now())
    )
    made.append(("conversation:no-such-room", None))
    return made


def add_files(api, first, groups):
    """A file of ops in every place of each group, every other one a page: {file id: (group, number in `rooms`)}."""
    added = {}
    with api.app.state.store.transaction() as c:
        digest = c.execute("SELECT digest FROM bot_file_versions").fetchone()[0]
        for i in range(first, first + groups):
            for k, (scope, task) in enumerate(rooms(c, i)):
                fid, blob, now = f"file-{i:012}{k:012}", H.new_id(), H.now()
                added[fid] = (i, k)
                c.execute(
                    "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,"
                    "task_id,first_activity_at,last_activity_at) "
                    "VALUES(?,'ops',?,?,?,'document','text/markdown','tico_blob',1,'ready',?,?,?)",
                    (fid, scope, "s:" + fid, f"Quarterly report {i}-{k}", task, now, now),
                )
                c.execute(
                    "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
                    "VALUES(?,'ops',?,1,'a.md','text/markdown',?)",
                    (blob, digest, now),
                )
                c.execute(
                    "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
                    "VALUES(?,1,?,?,1,'a.md','text/markdown','bot:ops',?)",
                    (fid, blob, digest, now),
                )
                c.execute("INSERT INTO file_text_state(file_id,version,indexed_at) VALUES(?,1,?)", (fid, now))
                doc = c.execute("SELECT doc FROM file_text_state WHERE file_id=?", (fid,)).fetchone()[0]
                c.execute("INSERT INTO file_text(rowid,title,text) VALUES(?,'Quarterly','quarterly')", (doc,))
                if k % 2:
                    c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,?,?)", (fid, now, now))
    return added


@pytest.fixture
def files(api):
    api.app.state.file_metadata.stop.set()  # previews write in the background: count only the reads
    api.app.state.file_metadata.wake.set()
    _, attempt = turn(api)
    assert publish(api, attempt).status_code == 200
    people = {
        name: api.app.state.store.settings.test_identities[name + "-test"] for name in ("ana", "ben", "cara", "eve")
    }
    api.readers = {
        **people,
        **{name + " in person": replace(who, direct_human=True) for name, who in people.items()},
        "ops": Identity("bot:ops", "bot", attempt_id=attempt["id"]),
        "inbox": Identity("bot:inbox", "bot"),
    }
    return api


def shown(api, who, limit=100):
    """What `who` gets from the bot's files, the Library and Library search."""
    state = api.app.state
    return (
        state.files.listing(who, "ops", limit, ""),
        state.library.listing(who, bot="ops", limit=limit),
        state.library.search(who, "quarterly", limit),
    )


def test_files_show_each_reader_what_a_check_of_one_file_at_a_time_shows(files, monkeypatch):
    added = add_files(files, 0, 2)
    together = {name: shown(files, who) for name, who in files.readers.items()}
    with monkeypatch.context() as alone:
        alone.setattr(read_cache, "cache", lambda c: None)  # every check reads its own rows
        assert {name: shown(files, who) for name, who in files.readers.items()} == together

    def places(name):
        """Which of group 0's places `name` sees a file of, by its number in `rooms`."""
        listed, library, found = together[name]
        ids = {f["id"] for f in listed["files"]}
        assert ids == {f["id"] for f in library["files"]}
        assert ids & added.keys() == {r["id"] for r in found["results"]}  # the fixture's own file is not quarterly
        return {k for fid, (group, k) in added.items() if group == 0 and fid in ids}

    shared, private_task = {0, 2, 4}, {1, 3, 10}
    assert places("eve") == shared
    assert places("ben") == shared | private_task | {5, 6, 7}
    assert places("cara") == shared | {6, 8, 9, 11}
    assert places("inbox") == {2}


def test_file_lists_read_a_fixed_number_of_statements_however_many_rooms_and_tasks_they_come_from(files):
    store = files.app.state.store
    take, give = store._take, store._give

    def count(call):
        """The statements `call` runs, those an index of file words runs for itself (`-- `) left out."""
        statements = []

        def tracing():
            c = take()
            c.set_trace_callback(recorder(statements))
            return c

        def untracing(c):
            c.set_trace_callback(None)
            give(c)

        call()  # what runs and messages carry is kept between requests: count a page read again
        store._take, store._give = tracing, untracing
        try:
            with measuring(statements):
                call()
        finally:
            store._take, store._give = take, give
        return len([s for s in statements if not s.startswith("--")])

    def counts():
        state = files.app.state
        return {
            (name, what): count(call)
            for name in ("ana", "ben", "cara", "ana in person", "ben in person")
            for what, call in (
                ("files", lambda who=files.readers[name]: state.files.listing(who, "ops", 5, "")),
                ("search", lambda who=files.readers[name]: state.library.search(who, "quarterly", 5)),
            )
        }

    add_files(files, 0, 2)
    few = counts()
    add_files(files, 2, 10)
    many = counts()
    assert {key: (few[key], many[key]) for key in few if many[key] > few[key] + 6} == {}
