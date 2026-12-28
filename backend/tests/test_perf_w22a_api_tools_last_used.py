"""Who can use a tool, and when each last did (api_tools.access_rows), seeks one subject's newest call at a time: the
times are those a read of the tool's whole call history gives, and a longer history costs nothing more."""

import contextlib

import pytest

from backend import api_tools
from backend.auth import Identity

ANA = Identity("human:ana", "owner")
ADMINS = frozenset({"human:ana"})
TOOL, OTHER = "t-1", "t-2"


def at(n):
    return f"2026-01-{n // 1440 + 1:02d}T{n // 60 % 24:02d}:{n % 60:02d}:00.000000Z"


def insert(c, table, **row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def calls(c, rows, tool=TOOL):
    """`rows` of (actor, bot, minute) as the proxy logs them."""
    first = c.execute("SELECT count(*) FROM tool_calls").fetchone()[0]
    c.executemany(
        "INSERT INTO tool_calls(id,tool_id,actor,bot,access_level,method,path,status_code,result,created_at) "
        "VALUES(?,?,?,?,'read','GET','/me',200,'sent',?)",
        [(f"c-{first + n}", tool, actor, bot, at(minute)) for n, (actor, bot, minute) in enumerate(rows)],
    )


def use(c, actor, bot, minute):
    insert(c, "credential_uses", credential_id="k-" + TOOL, actor=actor, bot=bot, used_at=at(minute))


@pytest.fixture
def store(company):
    """Two tools with a key each; people and bots hold grants on the first."""
    with company.transaction() as c:
        for tool in (TOOL, OTHER):
            insert(c, "tools", id=tool, name=tool, created_by="human:ana", created_at=at(0), updated_at=at(0))
            insert(
                c,
                "credentials",
                id="k-" + tool,
                tool_id=tool,
                name="Key",
                kind="token",
                ciphertext=b"x",
                nonce=b"n",
                access_level="read_write",
                created_by="human:ana",
                updated_by="human:ana",
                created_at=at(0),
                updated_at=at(0),
            )
        for subject in ("bot:ops", "bot:finance", "human:ana", "human:ben", "human:cara"):
            insert(
                c,
                "credential_grants",
                id="g-" + subject,
                credential_id="k-" + TOOL,
                subject=subject,
                granted_by="human:ana",
                created_at=at(0),
                access_level="read_write",
            )
    return company


def last_used(c):
    return {r["subject"]: r["last_used_at"] for r in api_tools.access_rows(c, ANA, TOOL, ADMINS)}


def whole_history(c, subjects):
    """Each subject's last use, from every use and call of the tool: a row counts for its bot, else for its actor."""
    used = {}
    for sql, arg in (
        ("SELECT actor, bot, used_at FROM credential_uses WHERE credential_id=?", "k-" + TOOL),
        ("SELECT actor, bot, max(created_at) FROM tool_calls WHERE tool_id=? GROUP BY actor, bot", TOOL),
    ):
        for actor, bot, when in c.execute(sql, (arg,)):
            subject = "bot:" + bot if bot else actor
            used[subject] = max(when, used.get(subject, ""))
    return {subject: used.get(subject) for subject in subjects}


@contextlib.contextmanager
def snapshot(store):
    """A read snapshot, the statements it ran and the virtual machine steps they took."""
    sql, steps = [], [0]

    def step():
        steps[0] += 1
        return 0

    with store.read_transaction() as c:
        c.set_trace_callback(sql.append)
        c.set_progress_handler(step, 1)
        try:
            yield c, sql, steps
        finally:
            c.set_progress_handler(None, 0)
            c.set_trace_callback(None)


@pytest.mark.parametrize(
    "logged,uses,expected",
    [
        pytest.param([("bot:ops", "ops", 5), ("runner:x", "ops", 9)], [], {"bot:ops": 9}, id="any-actor-for-the-bot"),
        pytest.param([("bot:ops", "ops", 5), ("bot:ops", "", 8)], [], {"bot:ops": 8}, id="no-bot-column-newer"),
        pytest.param([("bot:ops", "ops", 8), ("bot:ops", "", 5)], [], {"bot:ops": 8}, id="no-bot-column-older"),
        pytest.param([("human:ana", "", 3), ("human:ana", "", 7)], [], {"human:ana": 7}, id="person"),
        pytest.param(
            [("human:ana", "", 3), ("human:ana", "ops", 7)],
            [],
            {"human:ana": 3, "bot:ops": 7},
            id="a-person-through-a-bot-counts-for-the-bot",
        ),
        pytest.param([], [("human:ben", "", 4), ("bot:ops", "ops", 6)], {"human:ben": 4, "bot:ops": 6}, id="uses-only"),
        pytest.param(
            [("human:ben", "", 9), ("bot:ops", "ops", 2)],
            [("human:ben", "", 4), ("runner:x", "ops", 6)],
            {"human:ben": 9, "bot:ops": 6},
            id="the-newer-of-a-use-and-a-call",
        ),
        pytest.param(
            [("bot:cpo", "cpo", n) for n in range(50)] + [("human:eve", "", 60)], [], {}, id="no-grant-no-row"
        ),
    ],
)
def test_last_use_is_what_the_whole_history_says(store, logged, uses, expected):
    with store.transaction() as c:
        calls(c, logged)
        calls(c, [("bot:ops", "ops", 99), ("human:ana", "", 99)], tool=OTHER)
        for row in uses:
            use(c, *row)
    with store.read_transaction() as c:
        found = last_used(c)
        assert found == whole_history(c, found)
    granted = ("bot:ops", "bot:finance", "human:ana", "human:ben", "human:cara")
    assert found == {s: at(expected[s]) if s in expected else None for s in granted}


def test_a_summary_never_reads_the_call_history(store):
    with store.transaction() as c:
        calls(c, [("bot:ops", "ops", 5)])
    with snapshot(store) as (c, sql, _):
        rows = api_tools.access_rows(c, ANA, TOOL, ADMINS, usage=False)
    assert len(rows) == 5 and not any("last_used_at" in r for r in rows)
    assert sql and not any("tool_calls" in s or "credential_uses" in s for s in sql)


def test_a_longer_history_costs_no_more(store):
    """2,000 more calls, by callers with no grant and older ones by those with one: read one by one they would cost
    thousands of steps."""
    with store.transaction() as c:
        calls(c, [("bot:ops", "ops", 5000), ("bot:ops", "", 4999), ("human:ana", "", 5000)])

    def measured():
        with snapshot(store) as (c, _, steps):
            return last_used(c), steps[0]

    found, before = measured()
    callers = [("bot:cpo", "cpo"), ("human:eve", ""), ("bot:ops", "ops"), ("human:ana", "")]
    with store.transaction() as c:
        calls(c, [(*callers[n % 4], n) for n in range(2000)])
    again, after = measured()
    assert again == found and found["bot:ops"] == found["human:ana"] == at(5000)
    assert after < before + 200, (before, after)
