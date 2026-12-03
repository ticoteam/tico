"""agent_subscriptions.read: each provider read once however many agents pick it, with the candidates the single join
over every (agent, provider) pair gave."""

import sqlite3

import pytest

from backend import agent_subscriptions as paid_by
from backend import read_cache
from backend.config import Settings
from backend.store import H, Store
from backend.subscription_refresh import PLAN_PREFIX

# The read before providers were read once each: every (agent, pool member) pair joined to the wide provider row.
JOINED = (
    "WITH chosen AS MATERIALIZED ("
    "SELECT p.bot,p.runtime,p.parent_grant,p.subscription_id AS provider_id FROM agent_subscriptions p "
    "WHERE p.bot IN ({marks}) AND p.kind<>'pool' UNION ALL "
    "SELECT p.bot,p.runtime,p.parent_grant,s.id FROM agent_subscriptions p "
    "CROSS JOIN model_subscriptions s ON s.owner_id=p.person "
    "WHERE p.bot IN ({marks}) AND p.kind='pool' AND s.kind IN ({pool})), "
    "live AS MATERIALIZED (SELECT s.subscription_id,count(*) AS turns "
    "FROM attempts a CROSS JOIN attempt_subscriptions s ON s.attempt_id=a.id "
    "LEFT JOIN start_places p ON p.attempt_id=a.id "
    "WHERE a.state IN ('leased','running') AND s.delivery<>'shell' "
    "AND (a.state='running' OR (a.lease_until>? AND (p.start_until>? OR p.attempt_id IS NULL OR p.managed=0))) "
    "AND coalesce(a.handed_runtime,s.runtime)=s.runtime GROUP BY s.subscription_id) "
    "SELECT choice.bot,choice.runtime,choice.parent_grant AS payer_parent,s.*,m.value AS payer_usage,"
    "coalesce(live.turns,0) AS live_turns "
    "FROM chosen choice CROSS JOIN {subs} s ON s.id=choice.provider_id "
    "LEFT JOIN live ON live.subscription_id=s.id "
    "LEFT JOIN credentials v ON v.id=s.credential_id "
    "LEFT JOIN registry_metadata m ON m.key=?||s.id "
    "LEFT JOIN credential_grants parent ON parent.id=choice.parent_grant "
    "LEFT JOIN bot_config bc ON bc.bot=choice.bot "
    "WHERE (v.source IS NULL OR v.source NOT LIKE 'computer:%') "
    "AND (choice.parent_grant IS NULL OR (parent.id IS NOT NULL AND parent.revoked_at IS NULL "
    "AND parent.credential_id=s.credential_id AND parent.subject='human:'||bc.owner_id)) "
    "AND ((s.credential_id IS NULL AND s.sealed<>'') OR v.ciphertext IS NOT NULL)"
)


def joined(c, bots):
    marks = ",".join("?" * len(bots))
    now = H.now()
    found = {}
    sql = JOINED.format(marks=marks, pool=paid_by.POOL_KINDS_SQL, subs=paid_by.MS.SUBS)
    for row in c.execute(sql, (*bots, *bots, now, now, PLAN_PREFIX)):
        found.setdefault((row["bot"], row["runtime"]), []).append(dict(row))
    return {key: sorted(rows, key=lambda r: r["id"]) for key, rows in found.items()}


def sub(c, sid, kind, owner, *, sealed="sealed-value", credential=None):
    now = H.now()
    c.execute(
        "INSERT INTO model_subscriptions(id,name,kind,sealed,added_by,created_at,updated_at,owner_id,credential_id) "
        "VALUES(?,?,?,?,'human:ana',?,?,?,?)",
        (sid, sid.title(), kind, sealed, now, now, owner, credential),
    )


def credential(c, cid, *, source="", ciphertext=b"\xff"):
    now = H.now()
    c.execute(
        "INSERT INTO credentials(id,name,kind,source,ciphertext,created_at,updated_at,updated_by) "
        "VALUES(?,?,'api_key',?,?,?,?,'human:ana')",
        (cid, cid, source, ciphertext, now, now),
    )


def grant(c, gid, cid, subject, revoked=None):
    c.execute(
        "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,revoked_at) "
        "VALUES(?,?,?,'human:ana',?,?)",
        (gid, cid, subject, H.now(), revoked),
    )


def pick(c, bot, runtime, kind, *, person="", sid="", parent=None):
    c.execute(
        "INSERT INTO agent_subscriptions(bot,runtime,kind,person,subscription_id,set_by,updated_at,parent_grant) "
        "VALUES(?,?,?,?,?,'human:ana',?,?)",
        (bot, runtime, kind, person, sid, H.now(), parent),
    )


def live(
    c,
    aid,
    bot,
    sid,
    runtime,
    *,
    delivery="claim",
    handed=None,
    state="running",
    lease_until=...,
    managed=None,
    start_until=None,
    wait_reason="",
):
    until = H.shift(H.now(), seconds=300) if lease_until is ... else lease_until
    c.execute(
        "INSERT INTO attempts(id,bot_id,state,lease_until,created_at,handed_runtime) VALUES(?,?,?,?,?,?)",
        (aid, bot, state, until, H.now(), handed),
    )
    c.execute(
        "INSERT INTO attempt_subscriptions(attempt_id,runtime,subscription_id,revision,delivery) VALUES(?,?,?,1,?)",
        (aid, runtime, sid, delivery),
    )
    if managed is not None:
        c.execute(
            "INSERT INTO start_places(attempt_id,start_until,managed,wait_reason) VALUES(?,?,?,?)",
            (aid, start_until, managed, wait_reason),
        )


def seed(c):
    for n in range(12):
        c.execute("INSERT INTO bots(id,slug,created_at) VALUES(?,?,?)", (f"crew-{n}", f"crew-{n}", H.now()))
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (f"crew-{n}",))
    bots = [row["id"] for row in H.bots(c)]
    c.execute("DELETE FROM agent_subscriptions")
    c.execute("UPDATE bot_config SET owner_id='ana'")
    # Ana's pool: plans of every runtime, one with nothing to hand out, one a computer's own key.
    for sid, kind in (("plan-a", "claude_token"), ("plan-b", "claude_token"), ("plan-c", "codex_login")):
        sub(c, sid, kind, "human:ana")
    sub(c, "plan-empty", "claude_token", "human:ana", sealed="")
    credential(c, "local", source="computer:box")
    sub(c, "plan-local", "claude_token", "human:ana", credential="local")
    credential(c, "vaulted")
    sub(c, "plan-vaulted", "claude_login", "human:ana", sealed="", credential="vaulted")
    credential(c, "gone", ciphertext=None)
    sub(c, "plan-gone", "claude_token", "human:ana", sealed="", credential="gone")
    sub(c, "plan-ben", "claude_token", "human:ben")
    sub(c, "key-ana", "openai_key", "human:ana")
    credential(c, "granted")
    sub(c, "key-granted", "openai_key", "human:ben", credential="granted")
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (PLAN_PREFIX + "plan-b", '{"used": 40}'))
    grant(c, "good", "granted", "human:ana")
    grant(c, "revoked", "granted", "human:ana", H.now())
    grant(c, "elsewhere", "granted", "human:ben")
    grant(c, "other-key", "vaulted", "human:ana")
    # Most agents on Ana's pool, as a team's agents are; the rest on a key, Ben's pool, or a delegated key.
    for bot in bots:
        pick(c, bot, "claude", "pool", person="human:ana")
    pick(c, bots[0], "codex", "key", sid="key-ana")
    pick(c, bots[1], "codex", "key", sid="key-granted", parent="good")
    pick(c, bots[2], "codex", "key", sid="key-granted", parent="revoked")
    pick(c, bots[3], "codex", "key", sid="key-granted", parent="elsewhere")
    pick(c, bots[4], "codex", "key", sid="key-granted", parent="other-key")
    pick(c, bots[5], "codex", "key", sid="missing")
    pick(c, bots[6], "codex", "pool", person="human:ben")
    pick(c, bots[7], "antigravity", "pool", person="human:nobody")
    now = H.now()
    future = H.shift(now, seconds=180)
    past = H.shift(now, seconds=-10)
    live(c, "turn-1", bots[0], "plan-a", "claude")  # running: counts
    live(c, "turn-2", bots[1], "plan-a", "claude", state="leased")  # unmanaged unexpired lease: counts
    live(c, "turn-3", bots[2], "plan-a", "claude", delivery="shell")  # shell: excluded
    live(c, "turn-4", bots[3], "plan-b", "claude", handed="codex")  # handed_runtime mismatch: excluded
    live(c, "turn-5", bots[4], "plan-b", "claude", state="completed")  # completed: excluded
    live(c, "turn-6", bots[5], "plan-a", "claude", state="leased", managed=1, start_until=future)  # starting: counts
    live(c, "turn-7", bots[6], "plan-a", "claude", state="leased", managed=0, start_until=None)  # upgraded: counts
    live(
        c, "turn-8", bots[7], "plan-a", "claude", state="leased", managed=1, start_until=None, wait_reason="pre-start"
    )  # parked: excluded
    live(
        c, "turn-9", bots[8], "plan-a", "claude", state="leased", managed=1, start_until=past
    )  # overdue start: excluded
    live(c, "turn-10", bots[9], "plan-a", "claude", state="leased", lease_until=past)  # expired lease: excluded
    live(c, "turn-11", bots[10], "plan-b", "claude", state="running", lease_until=past)  # running past lease: counts
    return bots


def test_each_agent_gets_the_candidates_the_join_over_every_pair_gave(api):
    with api.app.state.store.transaction() as c:
        bots = seed(c)
        read = paid_by.read(c, bots)
        expected = joined(c, bots)
    got = {key: sorted(rows, key=lambda r: r["id"]) for key, rows in read.candidates.items()}
    assert got == expected
    # The cases that make it a real comparison, not two empty answers.
    ids = {key: [r["id"] for r in rows] for key, rows in got.items()}
    assert ids[(bots[0], "claude")] == ["plan-a", "plan-b", "plan-c", "plan-vaulted"]
    assert ids[(bots[0], "codex")] == ["key-ana"] and ids[(bots[1], "codex")] == ["key-granted"]
    assert all((bots[n], "codex") not in got for n in (2, 3, 4, 5)) and (bots[7], "antigravity") not in got
    plans = {r["id"]: r for r in got[(bots[0], "claude")]}
    assert (plans["plan-a"]["live_turns"], plans["plan-b"]["live_turns"]) == (4, 1)
    assert plans["plan-b"]["payer_usage"] == '{"used": 40}' and plans["plan-a"]["sealed"] == "sealed-value"
    # Each candidate is its own: a caller's change to one agent's row is no other agent's.
    plans["plan-a"]["name"] = "Changed"
    assert got[(bots[1], "claude")][0]["name"] == "Plan-A"


def test_the_providers_are_read_once_however_many_agents_pick_them(api):
    with api.app.state.store.transaction() as c:
        bots = seed(c)
        ran = []
        c.set_trace_callback(ran.append)
        paid_by.read(c, bots[:2])
        few = len(ran)
        ran.clear()
        read = paid_by.read(c, bots)
        c.set_trace_callback(None)
    assert len(bots) > 12 and len(ran) == few
    assert sum(1 for sql in ran if "FROM (SELECT s.*" in sql) == 1
    assert sum(len(rows) for rows in read.candidates.values()) > len(bots) * 3


def test_a_resolve_without_a_job_uses_the_inputs_a_page_primed(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        bots = seed(c)
    reads = []
    read = paid_by.read
    monkeypatch.setattr(paid_by, "read", lambda c, bots, job=None: reads.append(job) or read(c, bots, job))
    with store.read() as c:
        c.execute("BEGIN")
        paid_by.prime(c, bots)
        primed = paid_by.resolve(c, bots[0], "claude", "claude-sonnet-5-5")
        assert len(reads) == 1
        # A job's parked sign-ins are its own: it reads its inputs again.
        assert paid_by.resolve(c, bots[0], "claude", "claude-sonnet-5-5", job="job-1") == primed
        assert reads == [None, "job-1"]
        c.commit()


@pytest.mark.parametrize(
    "stats",
    [
        None,
        [
            ("attempts", None, "600000"),
            ("attempts", "attempts_live_lease", "40 1 1"),
            ("attempt_subscriptions", None, "600000"),
        ],
    ],
    ids=["none", "history"],
)
def test_live_turns_uses_attempts_live_lease_index(tmp_path, stats):
    path = tmp_path / "hub.sqlite"
    Store(Settings(db_path=path)).initialize(seed_market=False)
    if stats:
        c = sqlite3.connect(path)
        c.execute("ANALYZE")
        c.execute("DELETE FROM sqlite_stat1")
        c.executemany("INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES (?,?,?)", stats)
        c.commit()
        c.close()
    c = sqlite3.connect(path)
    seen: list[str] = []
    c.set_trace_callback(seen.append)
    try:
        assert paid_by.live_turns(c, ["plan-a", "plan-b"]) == {}
    finally:
        c.set_trace_callback(None)
    [sql] = [s for s in seen if "FROM attempts" in s]
    plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
    assert plan[0] == "SCAN a USING INDEX attempts_live_lease", (sql, plan)
    assert any("SEARCH s USING INDEX" in step for step in plan), (sql, plan)
    assert any("SEARCH p USING INDEX" in step for step in plan), (sql, plan)
