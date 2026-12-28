"""GET /api/v2/health reads each computer, its bots and its failed runs in batches, so the statements it takes grow by a
constant (at most one a computer, for a computer's login hold) rather than by a few a computer or a bot."""

import json
import random
import uuid
from concurrent.futures import ThreadPoolExecutor

from backend import health, performance, queue_refusals as Q
from backend.store import H, encode
from backend.tests.helpers.api import claim, post, ready, runner
from backend.tests.helpers.pools import GB, pool
from backend.tests.helpers.run_failures import at, failing, setup
from backend.tests.helpers.status_reads import busy
from backend.tests.helpers.health_queries import counted
from backend.tests.helpers.statement_scope import measuring, recorder


def test_health_statement_count_excludes_background_media_reads(api, monkeypatch):
    counted(api, monkeypatch, "/api/v2/health")  # warm the token-usage cache and table checks
    _, quiet = counted(api, monkeypatch, "/api/v2/health")
    view = health.view
    with ThreadPoolExecutor(max_workers=1) as worker:

        def with_media_batch(*args, **kwargs):
            # Run the real worker's read during measurement, without waiting for its five-second timer.
            assert worker.submit(api.app.state.file_metadata.batch).result(timeout=5) is False
            return view(*args, **kwargs)

        monkeypatch.setattr(health, "view", with_media_batch)
        _, during = counted(api, monkeypatch, "/api/v2/health")
    assert during == quiet and quiet > 0, (quiet, during)


def add_computers(api, monkeypatch, machines, first, last):
    """Computers first..last-1 of the company, each with one bot that has a failed run and a worktree that failed."""
    at(monkeypatch, api, "2026-10-24T12:00:00.000000Z")
    for k in range(first, last):
        machine = runner(api, "ana", label=f"Mac {k}")
        machines.append(machine)
        slug = f"busy-{k}"
        busy(api, machine, k, 1)  # its one run is running: it is the one that fails
        with api.app.state.store.transaction() as c:
            attempt = c.execute(
                "SELECT id FROM attempts WHERE runner_id=? AND state='running'", (machine["runner_id"],)
            ).fetchone()[0]
        post(
            api,
            f"attempts/{attempt}/events",
            {"events": [{"seq": 1, "kind": "error", "payload": {"error": "Tool crashed"}}]},
            machine["token"],
        )
        post(
            api, f"attempts/{attempt}/complete", {"outcome": "failed", "last_seq": 1, "text": "boom"}, machine["token"]
        )
        with api.app.state.store.transaction() as c:
            task = c.execute(
                "SELECT id FROM tasks WHERE owner_id=? ORDER BY rowid LIMIT 1", ("bot:" + slug,)
            ).fetchone()[0]
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,computer_id,detail) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    H.new_id(),
                    task,
                    "worktree",
                    f"file:///work/{k}",
                    "work",
                    "failed",
                    "human:ana",
                    H.now(),
                    "",
                    '{"error": "disk full", "size_mb": 3}',
                ),
            )
    at(monkeypatch, api, "2026-10-24T12:40:00.000000Z")


def test_health_takes_the_same_statements_however_many_computers_bots_and_failed_runs_it_reads(api, monkeypatch):
    machines = [setup(api, monkeypatch, tasks=2)]
    add_computers(api, monkeypatch, machines, 1, 3)
    counted(api, monkeypatch, "/api/v2/health")  # warm: the table checks each connection keeps
    body, few = counted(api, monkeypatch, "/api/v2/health")
    assert any(row["id"] == "worktrees" for row in body["checks"]) and any(
        row["id"] == "failed" for row in body["checks"]
    )
    add_computers(api, monkeypatch, machines, 3, 15)
    body, many = counted(api, monkeypatch, "/api/v2/health")
    assert "disk full" in next(row for row in body["checks"] if row["id"] == "worktrees")["summary"]
    # 12 more computers, each with a bot, a failed run and a failed worktree: one statement a computer is left, the
    # login hold each computer with queued work reads (login_holds.get); nothing else grows.
    assert many - few <= 12, (
        f"GET /api/v2/health takes {many} statements with 15 computers against {few} with 3: a read runs once per "
        "computer or bot again instead of once for the whole page. Read the rows for all of them at once."
    )


def add_full_computers(api, monkeypatch, pid, machines, first, last):
    """Pool computers first..last-1, each online with 4 of 100 GB free and one agent whose work has waited 40 minutes."""
    at(monkeypatch, api, "2026-10-24T12:00:00.000000Z")
    for k in range(first, last):
        machine = runner(api, "ana", label=f"Mac {k}")
        machines.append((machine, f"busy-{k}"))
        busy(api, machine, k, 1, live=0)
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT INTO compute_pool_members(runner_id,pool_id,tier,added_at) VALUES(?,?,0,'now')",
                (machine["runner_id"], pid),
            )
    at(monkeypatch, api, "2026-10-24T12:40:00.000000Z")
    disk = json.dumps({"free_bytes": 4 * GB, "total_bytes": 100 * GB})
    for machine, slug in machines:
        ready(api, machine, [slug])
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE runner_states SET readiness=json_set(readiness,'$.disk',json(?)) WHERE runner_id=?",
                (disk, machine["runner_id"]),
            )


def test_health_names_the_disk_hold_in_the_same_statements_however_many_computers_are_full(api, monkeypatch):
    assert claim(api, setup(api, monkeypatch, tasks=2))  # a run on record, which `busy` needs
    pid, machines = pool(api), []
    words = "is low on disk space (4.0 GB, 4% free). Free space or add a computer"

    def held(body):
        summary = next(row for row in body["checks"] if row["id"] == "queue")["items"]
        return sum(words in item["text"] for item in summary)

    add_full_computers(api, monkeypatch, pid, machines, 0, 3)
    counted(api, monkeypatch, "/api/v2/health")  # warm: the table checks each connection keeps
    body, few = counted(api, monkeypatch, "/api/v2/health")
    assert held(body) == 3
    add_full_computers(api, monkeypatch, pid, machines, 3, 15)
    body, many = counted(api, monkeypatch, "/api/v2/health")
    assert held(body) == 15
    # 12 more full computers. A few statements of slack, as with roomy ones; one read a computer would be 12.
    assert many - few <= 4, (
        f"GET /api/v2/health takes {many} statements with 15 full computers against {few} with 3: why the claim holds "
        "a full computer is read for each one again instead of once for all of them (start_places.full_disks)."
    )


def test_the_newest_disk_reading_of_every_computer_takes_one_statement(api):
    """However many computers, past any batch size: each one's own newest reading of a real disk that is still fresh."""
    at, put = 1_800_000_000, "INSERT INTO perf_points(runner_id,span,created_at,n,cpu,cpu_max,disk_free,disk_total) "
    ids = [f"c{k:03}" for k in range(1201)]
    with api.app.state.store.transaction() as c:
        c.executemany(
            put + "VALUES(?,?,?,1,0,0,?,?)",
            [
                *((rid, 60, at - age, free, 100) for k, rid in enumerate(ids) for age, free in ((120, 1), (60, k))),
                ("c000", 600, at - 5, 7, 100),  # a ten-minute roll, not a reading
                ("c001", 60, at - 30, 7, 0),  # newer, but of no disk
                ("c002", 60, at - 30, None, 100),  # the newest does not say what is free
                ("old", 60, at - 601, 7, 100),
            ],
        )
        for count in (200, 201, 1201):
            seen = []
            c.set_trace_callback(recorder(seen))
            with measuring(seen):
                found = performance.latest_disks(c, [*ids[:count], "old", "none"], at)
            c.set_trace_callback(None)
            assert len(seen) == 1, (count, len(seen))
            assert {rid: disk["free_bytes"] for rid, disk in found.items()} == {
                rid: k for k, rid in enumerate(ids[:count]) if rid != "c002"
            }
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + performance.LATEST_DISKS_SQL, ("[]", 60, at))]
    assert not [step for step in plan if step.startswith("SCAN") and " k " not in step + " "], plan


def test_health_takes_the_same_statements_however_many_refused_queues_it_shows(api, monkeypatch):
    """Each refused queue's job and message are read together, and its bots' access in one check, so a page that shows
    more refused queues takes no more statements than one that shows fewer."""
    rng = random.Random(7)  # ids decide which queues refuse: the same ones each run
    monkeypatch.setattr(H, "new_id", lambda: str(uuid.UUID(int=rng.getrandbits(128), version=4)))
    monkeypatch.setattr(H, "uuid7", lambda: str(uuid.UUID(int=rng.getrandbits(128), version=4)))
    machine = setup(api, monkeypatch, tasks=2)
    at(monkeypatch, api, "2026-10-24T12:00:00.000000Z")
    busy(api, machine, 0, 40)
    store = api.app.state.store
    with store.transaction() as c:
        # Every bot is held for its failed runs until its next try (backend/run_failures.py), so the claim passes
        # over its queue: a refusal v3 keeps (the claim no longer judges a task's waits; the engine wakes only the
        # bot whose turn it is).
        for k in range(40):
            failing(c, f"busy-{k}", 3, held_at="2026-10-24T12:10:00.000000Z", probe_at="2026-10-26T00:00:00.000000Z")
    at(monkeypatch, api, "2026-10-24T12:40:00.000000Z")
    with store.read() as c:
        values = {f"busy-{k}": Q.current(c, store.settings, f"busy-{k}") for k in range(40)}
    refusable = sorted(slug for slug, value in values.items() if value and value["reason"] != "lane_held")
    assert len(refusable) >= 12, len(refusable)
    from backend import task_privacy

    given, readable = [], task_privacy.readable_messages

    def checked(c, actor, messages):
        given.extend(dict(m) for m in messages)
        return readable(c, actor, messages)

    monkeypatch.setattr(task_privacy, "readable_messages", checked)
    statements, done = {}, 0
    for count in (0, 4, 12):
        with store.transaction() as c:
            for slug in refusable[done:count]:  # refused for over 12 hours, as the sweep leaves them
                c.execute(
                    "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
                    (
                        Q.KEY + slug,
                        encode({**values[slug], "since": "2026-10-23T00:00:00.000000Z", "observed_at": H.now()}),
                    ),
                )
        done = count
        body, statements[count] = counted(api, monkeypatch, "/api/v2/health")
        shown = next((row for row in body["checks"] if row["id"] == "queue_refused"), {}).get("items", [])
        assert len(shown) == count, (count, len(shown))
    # Each refused queue's oldest message is checked by its stored row: the read takes its id, not its text.
    assert given and all("body" not in m for m in given), given[:1]
    assert statements[12] == statements[4], (
        f"GET /api/v2/health takes {statements[12]} statements with 12 refused queues against {statements[4]} with 4: a "
        "refused queue reads its bot's access, job or message on its own again instead of once for the page."
    )
