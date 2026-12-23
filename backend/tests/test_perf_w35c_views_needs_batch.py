"""Wave 35C: a person's recent bots read every bot's status, tasks and newest messages together, and the spending
notices on their Needs you take the bots they operate from the shared roster. What each answers stays as it is."""

import re
from contextlib import contextmanager

import pytest

from backend import usage_limits, views
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import restrict

ANA, CARA = "human:ana", "human:cara"
WHO = Identity(CARA, "human", "cara@acme.example")
BOTS = ("amber", "birch", "cedar", "dune", "elm")  # most recent first; Cara may see elm, not read it
TOLD, SAID = "you_said", "it_said"


@contextmanager
def statements(c):
    """What `c` runs. Setting a trace starts the read cache again, so only what requests share answers unread."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def reads(seen, table):
    return [s for s in seen if re.search(rf"\bFROM {table}\b", s)]


@pytest.fixture
def store(api):
    return api.app.state.store


def at(bot, minute):
    return f"2026-01-10T{20 - BOTS.index(bot)}:{minute:02}:00.000Z"


def said(c, bot, way, minute, task=None, deleted=False):
    sender, recipient = (CARA, "bot:" + bot) if way == TOLD else ("bot:" + bot, CARA)
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at,deleted_at) "
        "VALUES(?,?,?,?,'chat',?,?,?,?)",
        (
            f"{bot}-{way}-{minute}",
            "dm-" + bot,
            sender,
            recipient,
            f"{bot} {way} {minute}",
            encode({"task": task} if task else {}),
            at(bot, minute),
            at(bot, minute) if deleted else None,
        ),
    )


def filed(c, tid, requester, owner, minute=0, private=0):
    when = f"2026-01-02T00:{minute:02}:00.000Z"
    c.execute(
        "INSERT INTO tasks(id,title,body,requester_id,owner_id,status,created_at,updated_at,private) "
        "VALUES(?,?,'Body',?,?,'open',?,?,?)",
        (tid, "Title " + tid, requester, owner, when, when, private),
    )


@pytest.fixture
def recent(store):
    with store.transaction() as c:
        filed(c, "secret", ANA, ANA, private=1)
        for bot in BOTS:
            c.execute(
                "INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,'active')", (bot, bot + "-slug", bot.title())
            )
            c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
            c.execute("INSERT INTO conversations(id,kind,created_at) VALUES(?,'dm',?)", ("dm-" + bot, at(bot, 0)))
            filed(c, "work-" + bot, ANA, "bot:" + bot)
            said(c, bot, TOLD, 1, "work-" + bot)
            said(c, bot, SAID, 2, "work-" + bot)
            if bot != "dune":  # which has no status row
                focus = {"amber": "work-amber", "birch": "secret", "elm": "work-elm"}.get(bot)
                c.execute(
                    "INSERT INTO bot_status(bot,state,focus,task_id,changed_at,last_turn_at) "
                    "VALUES(?,'running',?,?,?,?)",
                    (bot, "On " + bot, focus, at(bot, 3), at(bot, 4)),
                )
        restrict(c, "elm", see={"everyone": True}, read={"people": ["ana"]}, write={"everyone": True})
        # Amber's newest line each way is not Cara's to read: one is deleted, one is about Ana's private task.
        said(c, "amber", TOLD, 8, deleted=True)
        said(c, "amber", SAID, 9, "secret")
        for n in (3, 6, 1, 7, 2, 5, 4):  # seven open tasks between them, asked for in turn by each
            filed(c, f"amber-{n}", *((CARA, "bot:amber") if n % 2 else ("bot:amber", CARA)), minute=n)
        filed(c, "cedar-1", "bot:cedar", CARA)
    return store


def recent_bots(api, limit, since="2026-01-01T00:00:00Z"):
    with api.app.state.store.read_transaction() as c, statements(c) as seen:
        needs = [{"kind": "notice", "from_id": "bot:birch", "line": "Which one?"}]
        return views.recent_bots(c, api.app.state.auth, WHO, since=since, limit=limit, needs=needs), seen


@pytest.mark.usefixtures("recent")
def test_recent_bots_say_what_each_bots_own_reads_said(api):
    found, _ = recent_bots(api, 5)
    assert [b["bot"] for b in found] == list(BOTS)
    for b in found:
        bot = b["bot"]
        assert b["name"] == bot.title() and b["conversation_id"] == "dm-" + bot
        assert b["last_interaction"] == at(bot, 2)
        assert b[TOLD] == {"text": f"{bot} {TOLD} 1", "at": at(bot, 1)}
        assert b[SAID] == {"text": f"{bot} {SAID} 2", "at": at(bot, 2)}
        assert b["needs_you"] == (["Which one?"] if bot == "birch" else [])

    def status(bot, focus="", working_on=None):
        return {
            "state": "running",
            "focus": focus,
            "changed_at": at(bot, 3),
            "working_on": working_on,
            "last_turn_at": at(bot, 4),
        }

    unknown = {"state": "active", "focus": "", "changed_at": None, "working_on": None, "last_turn_at": None}
    assert {b["bot"]: b["status"] for b in found} == {
        "amber": status("amber", "On amber", "Title work-amber"),
        "birch": status("birch"),  # it works on Ana's private task
        "cedar": status("cedar", "On cedar"),
        "dune": unknown,
        "elm": unknown,
    }

    def card(tid, owner, minute=0):
        when = f"2026-01-02T00:{minute:02}:00.000Z"
        return {"id": tid, "title": "Title " + tid, "status": "open", "owner_id": owner, "updated_at": when}

    assert {b["bot"]: b["open_tasks"] for b in found} == {
        "amber": [card(f"amber-{n}", "bot:amber" if n % 2 else CARA, n) for n in (7, 6, 5, 4, 3)],
        "birch": [],
        "cedar": [card("cedar-1", CARA)],
        "dune": [],
        "elm": [],
    }


@pytest.mark.usefixtures("recent")
def test_more_recent_bots_read_no_more_statements_of_their_status_tasks_or_rows(api):
    whole, _ = recent_bots(api, 5)
    two, few = recent_bots(api, 2)
    five, many = recent_bots(api, 5)
    assert (two, five) == (whole[:2], whole)
    for table in ("bot_status", "tasks", "bots", "conversations", "messages WHERE id"):
        assert len(reads(many, table)) == len(reads(few, table)), (table, reads(many, table))
    assert reads(many, "bot_status") and reads(many, "tasks")
    assert not reads(many, "bots")  # the roster is shared until it changes
    assert recent_bots(api, 5, since="2027-01-01T00:00:00Z")[0] == []


def notices(api):
    with api.app.state.store.read_transaction() as c, statements(c) as seen:
        return views.notice_items(c, api.app.state.auth, WHO), seen


def test_a_person_who_operates_no_bot_has_no_notice_and_reads_nothing_for_it(api):
    assert notices(api)[0] == []
    found, seen = notices(api)
    assert found == [] and not reads(seen, "bot_config") and not reads(seen, "bots")


@pytest.mark.usefixtures("inside_one_half_hour")
def test_the_notices_of_held_bots_come_from_the_shared_roster(api, store):
    now = H.now()
    with store.transaction() as c:
        for bot in ("ops", "cpo", "finance"):
            task = H.task_create(c, ANA, f"Work for {bot}", "Body", "bot:" + bot, lint=False)
            c.execute("UPDATE tasks SET private=0 WHERE id=?", (task["id"],))
            usage_limits.save_own(c, bot, {"daily_usd": 1}, ANA)
            c.execute(
                "INSERT INTO attempts(id,bot_id,created_at,started_at,settled_at,trigger,est_cost_usd,billing) "
                "VALUES(?,?,?,?,?,'task',4.0,'api')",
                ("run-" + bot, bot, now, now, now),
            )
        c.execute("UPDATE bots SET state='archived' WHERE id='finance'")
        c.execute("UPDATE bots SET display_name='Operations' WHERE id='ops'")
        c.execute("UPDATE bots SET display_name=NULL WHERE id='cpo'")
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot IN ('ops','cpo','finance','product-design')")
    first, _ = notices(api)
    found, seen = notices(api)
    _, since, until = usage_limits.bounds()["daily"]
    assert found == first
    assert found == [
        {
            "kind": "notice",
            "id": "notice:usage_limit:" + bot,
            "from_id": "bot:" + bot,
            "line": f"{name}: Paused: over its daily limit",
            "since": since + "Z",
            "until": until + "Z",
            "notice": {
                "cause": "usage_limit",
                "bot": bot,
                "period": "daily",
                "spent": 4.0,
                "limit": 1.0,
                "until": until + "Z",
            },
        }
        for bot, name in (("ops", "Operations"), ("cpo", "cpo"))
    ]
    # waiting_on reads who operates each bot it names itself; the list of the person's own bots is not read again.
    assert not [s for s in reads(seen, "bot_config") if "WHERE owner_id=" in s]
    assert not [s for s in reads(seen, "bots") if s.startswith("SELECT * FROM bots")]
