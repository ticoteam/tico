"""Computer performance diagnostics: on by default with an off switch for the operator or an admin alone; a bot the
reader may not see goes unnamed, Health's load names bots and never their ids, and a support attachment relabels
computers and bots; steering polls and output batches store no retry receipts and replay the same, and a steering poll
answers an empty queue and redelivers a queued message without the writer."""

import time

from backend import performance as P
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, headers, post, runner, setup_attempt  # noqa: F401  (the api fixture)
from backend.tests.helpers.bot_access import world  # noqa: F401  (a Legal bot and who may see it)
from backend.tests.helpers.performance import sample


def beat(api, r):
    return post(api, "runners/heartbeat", {"version": "test", "platform": "test", "readiness": {}}, token=r["token"])


def test_on_by_default_everyone_reads_it_and_only_the_operator_or_an_admin_switches_it_off(api):
    r, _, attempt = setup_attempt(api)
    rid = r["runner_id"]
    assert beat(api, r)["performance"] is True
    now = time.time()
    # A container with no memory limit: its own CPU, the host's memory.
    docker = sample(now) | {"scope": "container", "memory_scope": "host"}
    assert post(api, "runners/performance", {"samples": [sample(now - 30), docker]}, token=r["token"]) == {"kept": 2}
    api.app.state.store.settings.test_identities["ops-bot"] = Identity(
        "bot:ops", "bot", runner_id=rid, attempt_id=attempt["id"]
    )
    for token in ("cara-test", "ops-bot"):  # a member and a bot both read it
        seen = get(api, f"computers/{rid}/performance?hours=1", token=token)
        assert seen["performance"] == "on" and seen["points"] and seen["points"][0][1] == 20.0
        assert seen["scope"] == "container_cpu"
        assert [x["id"] for x in seen["runs"]] == [attempt["id"]]  # the server's own record of what ran
    post(api, f"computers/{rid}/performance", {"mode": "off"}, token="cara-test", expected=403)
    post(api, f"computers/{rid}/performance", {"mode": "off"}, token="ops-bot", expected=403)
    assert post(api, f"computers/{rid}/performance", {"mode": "off"}) == {"performance": "off"}
    assert beat(api, r)["performance"] is False
    refused = post(api, "runners/performance", {"samples": [sample(now)]}, token=r["token"], expected=409)
    assert refused["error"]["code"] == "performance_off"
    assert next(m for m in get(api, "operations")["computers"] if m["id"] == rid)["performance"] == "off"
    # A process name is the executable's, never its arguments.
    post(api, f"computers/{rid}/performance", {"mode": "on"})
    bad = sample(now)
    bad["procs"] = [{"name": "node --token=abc", "cpu": 1, "mem": 1}]
    post(api, "runners/performance", {"samples": [bad]}, token=r["token"], expected=422)
    assert api.delete(f"/api/v2/computers/{rid}/performance", headers=headers("cara-test")).status_code == 403
    assert api.delete(f"/api/v2/computers/{rid}/performance", headers=headers()).json() == {"erased": True}
    assert get(api, f"computers/{rid}/performance?hours=1")["points"] == []


def P_sample(at, cpu=20.0):
    from backend.models import PerformanceSample

    return PerformanceSample(**sample(at, cpu=cpu, procs=[("git", 5.0)]))


def test_a_support_attachment_carries_the_window_with_computers_and_bots_relabelled(api):
    from backend import diagnostics as D

    r, _, attempt = setup_attempt(api)
    now = int(time.time())
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET created_at=? WHERE id=?", (P._iso(now - 3600), attempt["id"]))
        P.ingest(c, r["runner_id"], [P_sample(now - 60), P_sample(now)], now=now)
    with api.app.state.store.read() as c:
        section = D._performance(c, 24)
    redactor = D.Redactor(bots=[("ops", ["Ops"])])
    bundle = redactor.clean(D.allowed({"format": D.FORMAT, "performance": section}))
    (computer,) = bundle["performance"]["computers"]
    assert (
        computer["label"] == "runner-1"
        and computer["points"]
        and computer["bots"] == [{"bot": "bot-1", "model": "", "runs": 1}]
    )
    assert r["runner_id"] not in D.canonical(bundle) and "ops" not in D.canonical(bundle)


def test_a_bot_that_overloads_a_computer_is_sent_to_the_pool_and_given_a_machine_only_outside_one(world):
    api, _, _ = world
    r, _, _ = setup_attempt(api)  # ops ran here too
    rid, now = r["runner_id"], int(time.time())
    with api.app.state.store.transaction() as c:
        ran = f'[{{"bot": "{H.resolve_bot(c, "counsel")["id"]}", "runs": 1}}]'
        for at in (now - 1800, now - 900):
            c.execute(
                "INSERT INTO perf_overloads(runner_id,started_at,last_seen_at,ended_at,reasons,cpu_max,mem_max,runs_max,"
                "bots) VALUES(?,?,?,?,'[\"cpu\"]',99,50,1,?)",
                (rid, at, at + 60, at + 60, ran),
            )
    said = lambda: get(api, f"computers/{rid}/performance?hours=1", token="cara-test")["advice"]
    assert said() == {"text": "Give counsel its own Large machine.", "bots": ["counsel"]}
    post(api, "pools", {"name": "Default"})
    post(api, "pools/default/members", {"runner_id": rid})
    assert said()["text"] == "Have counsel run its heavy commands on the Pool: `tico compute run`."


def test_a_bot_the_reader_may_not_see_is_unnamed_in_turns_overloads_and_the_summary(world):
    from backend.tests.helpers.bot_access import set_access

    api, tokens, _ = world
    r, _, attempt = setup_attempt(api)
    rid = r["runner_id"]
    set_access(api, see={"teams": ["legal", "sales"]}, read={"teams": ["legal"]}, write={"teams": ["legal"]})
    start = (int(time.time()) // 60 - 12) * 60
    with api.app.state.store.transaction() as c:  # the Legal bot's turn ran on this computer
        counsel = H.resolve_bot(c, "counsel")["id"]
        c.execute(
            "UPDATE attempts SET bot_id=?,created_at=?,usage_model='legal-model-x' WHERE id=?",
            (counsel, P._iso(start - 60), attempt["id"]),
        )
    post(
        api, "runners/performance", {"samples": [sample(start + 60 * i, cpu=97.0) for i in range(10)]}, token=r["token"]
    )
    cara = get(api, f"computers/{rid}/performance?hours=1", token="cara-test")
    assert cara["runs"][0]["bot"] == "counsel" and cara["runs"][0]["id"] == attempt["id"]
    assert cara["overloads"][0]["bots"][0]["bot"] == "counsel" and "counsel" in cara["summary"]
    dee = get(api, f"computers/{rid}/performance?hours=1", token=tokens["dee"])  # Sales sees the bot, cannot read it
    assert dee["runs"][0] == dee["runs"][0] | {"bot": "counsel", "model": "legal-model-x", "id": None}
    seen = get(api, f"computers/{rid}/performance?hours=1", token=tokens["stranger"])
    assert seen["runs"][0] == seen["runs"][0] | {"bot": "", "model": "", "id": None}
    assert seen["busiest"]["bots"] == [{"bot": "", "model": "", "runs": 1}]
    assert seen["overloads"][0]["bots"] == [{"bot": "", "model": "", "runs": 1}]
    assert "counsel" not in str(seen) and "legal-model-x" not in str(seen) and "another bot" in seen["summary"]
    # A long list of bots the reader sees is cut, never the row for those it does not.
    many = [{"bot": f"b{i:02}", "model": "", "runs": 2} for i in range(25)] + [
        {"bot": "counsel", "model": "", "runs": 1}
    ]
    shown = P._shown(many, {f"b{i:02}": {"see": True} for i in range(25)}, 20)
    assert len(shown) == 21 and shown[-1] == {"bot": "", "model": "", "runs": 1}


def test_steering_polls_and_output_batches_store_no_retry_receipts_and_replay_the_same(api):
    r, _, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t"}, token=r["token"])

    def receipts():
        with api.app.state.store.read() as c:
            return c.execute(
                "SELECT count(*) FROM idempotency WHERE operation LIKE ?", (f"/api/v2/attempts/{aid}/%",)
            ).fetchone()[0]

    before = receipts()
    for _ in range(3):
        assert post(api, f"attempts/{aid}/inputs", {}, token=r["token"])["messages"] == []
    batch = {
        "events": [
            {"seq": 1, "kind": "delta", "payload": {"text": "Hel"}},
            {"seq": 2, "kind": "delta", "payload": {"text": "lo"}},
        ]
    }
    first = post(api, f"attempts/{aid}/events", batch, token=r["token"], key="batch-1")
    # A lost reply retried with the same key answers the same, from the sequence numbers already stored.
    assert post(api, f"attempts/{aid}/events", batch, token=r["token"], key="batch-1") == first
    assert first["ack_seq"] == 2
    assert receipts() == before, "an empty poll or an output batch needs no stored receipt"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM attempt_events WHERE attempt_id=?", (aid,)).fetchone()[0] == 2


def test_a_steering_poll_with_nothing_queued_answers_without_the_writer(api, monkeypatch):
    r, origin, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t"}, token=r["token"])
    store = api.app.state.store
    write = store.transaction

    def no_writer(*a, **k):
        raise AssertionError("an idle steering poll took the writer gate")

    monkeypatch.setattr(store, "transaction", no_writer)
    for _ in range(3):
        assert post(api, f"attempts/{aid}/inputs", {}, token=r["token"]) == {"attempt_id": aid, "messages": []}
    monkeypatch.setattr(store, "transaction", write)
    # A follow-up in the turn's chat is queued work: the poll takes it as the write, and redelivers it from a
    # read until the runtime acknowledges it.
    follow = post(api, "chat/ops", {"text": "Include the archive"})
    assert [m["id"] for m in post(api, f"attempts/{aid}/inputs", {}, token=r["token"])["messages"]] == [follow["id"]]
    monkeypatch.setattr(store, "transaction", no_writer)
    assert [m["id"] for m in post(api, f"attempts/{aid}/inputs", {}, token=r["token"])["messages"]] == [follow["id"]]
    monkeypatch.setattr(store, "transaction", write)
    # A stale lease is refused from the read as it was from the write.
    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until='2000-01-01T00:00:00Z' WHERE id=?", (aid,))
    assert api.post(f"/api/v2/attempts/{aid}/inputs", json={}, headers=headers(r["token"])).status_code == 409


def test_health_load_names_the_bots_that_ran_never_their_ids(api):
    """The Load row says who ran by name, and "Deleted agent" for one removed since, never the bot's id."""
    r, _, attempt = setup_attempt(api)
    rid = r["runner_id"]
    start = (int(time.time()) // 60 - 12) * 60
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET created_at=? WHERE id=?", (P._iso(start - 60), attempt["id"]))
        c.execute("UPDATE bots SET display_name='Operations Lead' WHERE id='ops'")
    busy = [sample(start + 60 * i, cpu=97.0, procs=[("cargo", 400.0)]) for i in range(10)]
    post(api, "runners/performance", {"samples": busy}, token=r["token"])

    def load():
        return next(x for x in get(api, "health")["checks"] if x["id"] == "performance:" + rid)["summary"]

    assert "running: Operations Lead" in load()
    gone = "01a1cdda-6f96-7593-be09-719b45a9df76"  # a bot removed since: its runs keep its id, the roster has no row
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE perf_overloads SET bots=? WHERE runner_id=?", (f'[{{"bot": "{gone}", "runs": 1}}]', rid))
    assert "running: Deleted agent" in load() and gone not in load()


def test_rolling_and_reading_weight_each_point_by_how_many_samples_it_holds():
    """Minute points fold into their ten minutes weighted by `n`, onto what an earlier sweep rolled, and a read folds
    both resolutions the same way; a missing value takes the other side's."""
    import sqlite3

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE perf_points(runner_id TEXT, span INTEGER, created_at INTEGER, n INTEGER, scope TEXT, cpu REAL, "
        "cpu_max REAL, load1 REAL, mem_used INTEGER, mem_max INTEGER, mem_total INTEGER, swap_used INTEGER, "
        "swap_total INTEGER, disk_free INTEGER, disk_total INTEGER, active INTEGER, "
        "PRIMARY KEY(runner_id, span, created_at))"
    )
    c.execute(
        "CREATE TABLE perf_usage(runner_id TEXT, span INTEGER, created_at INTEGER, kind TEXT, key TEXT, bot TEXT, "
        "harness TEXT, n INTEGER, cpu REAL, cpu_max REAL, mem INTEGER, mem_max INTEGER)"
    )
    point = "INSERT INTO perf_points VALUES('r1',?,?,?,'host',?,?,?,1000,1000,4000,0,0,500,900,?)"
    c.execute(point, (P.TEN, 600, 2, 50.0, 60.0, None, 1))  # rolled by an earlier sweep
    c.execute(point, (P.MINUTE, 600, 1, 10.0, 15.0, 1.0, 0))
    c.execute(point, (P.MINUTE, 660, 1, 30.0, 35.0, 3.0, 2))
    P._roll(c, "r1", 600, 1200)
    rolled = c.execute("SELECT * FROM perf_points WHERE span=?", (P.TEN,)).fetchone()
    assert (rolled["n"], rolled["cpu"], rolled["cpu_max"], rolled["load1"], rolled["active"]) == (4, 35.0, 60.0, 2.0, 2)
    [read] = P._window(c, "r1", 0, P.TEN)
    assert read["n"] == 6 and read["cpu"] == (35.0 * 4 + 10.0 + 30.0) / 6


def test_performance_sweep_batches_retention_and_revoked_runner_deletes(api, monkeypatch):
    store = api.app.state.store
    live_runner = runner(api, label="Live")
    gone_runner = runner(api, label="Gone")
    live_id, gone_id = live_runner["runner_id"], gone_runner["runner_id"]
    now = 1_800_000_000
    old = now - (P.KEEP_DAYS + 2) * 86400
    stale_load = now - (P.MINUTE_HOURS + 2) * 3600
    recent = now - 600
    with store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (P._iso(now), gone_id))
        for i in range(7):
            c.execute(
                "INSERT INTO runner_load_samples VALUES(?,?,?,10.0,100,400,0,0,0)",
                (live_id, stale_load - i * 60, stale_load - i * 60),
            )
            c.execute(
                "INSERT INTO perf_points VALUES(?,?,?,1,'host',10.0,10.0,1.0,100,100,400,0,0,100,200,0)",
                (live_id, P.TEN, old - i * 600),
            )
            c.execute(
                "INSERT INTO perf_usage VALUES(?,?,?,'proc',?,'','',1,5.0,5.0,50,50)",
                (live_id, P.TEN, old - i * 600, f"p{i}"),
            )
            c.execute(
                "INSERT INTO perf_overloads(runner_id, started_at, last_seen_at, ended_at, reasons, cpu_max, mem_max, runs_max) "
                "VALUES(?,?,?,?,'[\"cpu\"]',95.0,50.0,1)",
                (live_id, old - i * 600 - 60, old - i * 600, old - i * 600),
            )
        # Recent live rows and a stale open overload on the live runner must stay (the open overload gets ended_at).
        c.execute("INSERT INTO runner_load_samples VALUES(?,?,?,10.0,100,400,0,0,0)", (live_id, recent, recent))
        c.execute(
            "INSERT INTO perf_points VALUES(?,?,?,1,'host',10.0,10.0,1.0,100,100,400,0,0,100,200,0)",
            (live_id, P.MINUTE, recent),
        )
        c.execute(
            "INSERT INTO perf_usage VALUES(?,?,?,'proc','keep','','',1,5.0,5.0,50,50)",
            (live_id, P.MINUTE, recent),
        )
        c.execute(
            "INSERT INTO perf_overloads(runner_id, started_at, last_seen_at, ended_at, reasons, cpu_max, mem_max, runs_max) "
            "VALUES(?,?,?,NULL,'[\"cpu\"]',95.0,50.0,1)",
            (live_id, now - P.STALE_S - 120, now - P.STALE_S - 60),
        )
        # Revoked runner rows across all four tables must be cleaned in batches too.
        for i in range(5):
            c.execute(
                "INSERT INTO runner_load_samples VALUES(?,?,?,10.0,100,400,0,0,0)",
                (gone_id, recent - i * 60, recent - i * 60),
            )
            c.execute(
                "INSERT INTO perf_points VALUES(?,?,?,1,'host',10.0,10.0,1.0,100,100,400,0,0,100,200,0)",
                (gone_id, P.MINUTE, recent - i * 60),
            )
            c.execute(
                "INSERT INTO perf_usage VALUES(?,?,?,'proc',?,'','',1,5.0,5.0,50,50)",
                (gone_id, P.MINUTE, recent - i * 60, f"g{i}"),
            )
            c.execute(
                "INSERT INTO perf_overloads(runner_id, started_at, last_seen_at, ended_at, reasons, cpu_max, mem_max, runs_max) "
                "VALUES(?,?,?,?,'[\"cpu\"]',95.0,50.0,1)",
                (gone_id, recent - i * 60, recent - i * 60, recent - i * 60),
            )
    real_tx = store.transaction
    tx_count = 0

    def counting_tx(*a, **kw):
        nonlocal tx_count
        tx_count += 1
        return real_tx(*a, **kw)

    monkeypatch.setattr(store, "transaction", counting_tx)
    P.sweep(store, now=now, batch=3)
    assert tx_count >= 14
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM runner_load_samples WHERE runner_id=?", (live_id,)).fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM perf_points WHERE runner_id=?", (live_id,)).fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM perf_usage WHERE runner_id=?", (live_id,)).fetchone()[0] == 1
        overloads = c.execute("SELECT ended_at FROM perf_overloads WHERE runner_id=?", (live_id,)).fetchall()
        assert len(overloads) == 1 and overloads[0]["ended_at"] == now - P.STALE_S - 60 + P.MINUTE
        for tbl in ("runner_load_samples", "perf_points", "perf_usage", "perf_overloads"):
            assert c.execute(f"SELECT count(*) FROM {tbl} WHERE runner_id=?", (gone_id,)).fetchone()[0] == 0


def test_critical_memory_deadman_switch_restarts_wedged_linux_runner_with_circuit_breaker(api):
    from backend.models import PerformanceSample

    r, _, attempt = setup_attempt(api)
    rid = r["runner_id"]
    now = int(H.parse_ts(H.now()).timestamp())
    base = (now // P.MINUTE) * P.MINUTE

    def mem_samples(start_ts, count, mem_used, mem_total=1000):
        return [
            PerformanceSample(**(sample(start_ts + i * P.MINUTE) | {"mem_used": mem_used, "mem_total": mem_total}))
            for i in range(count)
        ]

    # Non-linux runner (macOS) never triggers the Linux critical-memory deadman switch.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET platform='darwin' WHERE id=?", (rid,))
        P.ingest(c, rid, mem_samples(base - 9 * P.MINUTE, 10, 990), now=base)
        assert c.execute("SELECT restart_requested_at FROM runners WHERE id=?", (rid,)).fetchone()[0] is None

    # Switch to linux: 9 consecutive minutes at 99% is not enough; the 10th triggers restart + interrupts live attempt.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM perf_points WHERE runner_id=?", (rid,))
        c.execute("DELETE FROM runner_load_samples WHERE runner_id=?", (rid,))
        c.execute("UPDATE runners SET platform='linux' WHERE id=?", (rid,))
        P.ingest(c, rid, mem_samples(base - 8 * P.MINUTE, 9, 990), now=base)
        assert c.execute("SELECT restart_requested_at FROM runners WHERE id=?", (rid,)).fetchone()[0] is None
        P.ingest(c, rid, mem_samples(base + P.MINUTE, 1, 990), now=base + P.MINUTE)
        assert c.execute("SELECT restart_requested_at FROM runners WHERE id=?", (rid,)).fetchone()[0] is not None
        assert (
            c.execute("SELECT stop_requested_at FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
            == H.TICO_ACTOR
        )
        events = c.execute(
            "SELECT detail FROM events WHERE action='runner.auto_restart' AND target=?", (rid,)
        ).fetchall()
        assert len(events) == 1

        # Cooldown blocks an immediate second auto-restart even if restart_requested_at was cleared.
        c.execute("UPDATE runners SET restart_requested_at=NULL WHERE id=?", (rid,))
        P.ingest(c, rid, mem_samples(base + 2 * P.MINUTE, 1, 990), now=base + 2 * P.MINUTE)
        assert c.execute("SELECT restart_requested_at FROM runners WHERE id=?", (rid,)).fetchone()[0] is None

        # 3 auto-restarts in the 3-hour window opens the circuit breaker even after cooldown.
        for offset in (40 * P.MINUTE, 80 * P.MINUTE):
            c.execute(
                "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)",
                (f"evt-{offset}", P._iso(base + P.MINUTE - offset), "system", "runner.auto_restart", rid, "{}"),
            )
        # Move the original event outside cooldown so only the 3-in-3h cap applies.
        c.execute(
            "UPDATE events SET created_at=? WHERE action='runner.auto_restart' AND target=? AND id NOT LIKE 'evt-%'",
            (P._iso(base - 35 * P.MINUTE), rid),
        )
        P.ingest(c, rid, mem_samples(base + 3 * P.MINUTE, 1, 990), now=base + 3 * P.MINUTE)
        assert c.execute("SELECT restart_requested_at FROM runners WHERE id=?", (rid,)).fetchone()[0] is None
