"""The health checks read the company's settings once a page, and each bot's own rows once for all the bots."""

from backend.tests.helpers.api import headers, ready  # noqa: F401
from backend.tests.helpers.health_reads import counted
from backend.tests.helpers.run_failures import setup as bare_setup
from backend.tests.helpers.status_reads import busy
from backend.tests.helpers.task_lanes import RUNNER_CAPABILITIES


def setup(api, monkeypatch, tasks=8):
    """A computer that reports the capabilities of the oldest supported release (0.6.0): its claims take the
    session root and lane rules every computer runs, so the query counts below measure those."""
    machine = bare_setup(api, monkeypatch, tasks=tasks)
    ready(api, machine, ["ops"], capabilities=RUNNER_CAPABILITIES)
    return machine


def stuck_company(api, monkeypatch, count):
    """Production's shape on Tico Team: `count` bots with old queues whose tasks wait on another bot's subtask or
    on a blocker, a few running, and a refusal Health has watched for over 12 hours on each."""
    from backend import health
    from backend.store import H, encode
    from backend.tests.helpers.run_failures import at

    monkeypatch.setattr(
        health,
        "quiet_minutes",
        lambda ts: int((H.parse_ts(H.now()) - H.parse_ts(ts)).total_seconds() // 60) if H.parse_ts(ts) else 0,
    )
    machine = setup(api, monkeypatch, tasks=2)
    at(monkeypatch, api, "2026-10-24T12:00:00.000000Z")
    busy(api, machine, 0, count)
    with api.app.state.store.transaction() as c:
        for k in range(count):
            slug, other = f"busy-{k}", f"busy-{(k + 1) % count}"
            tasks = [r[0] for r in c.execute("SELECT id FROM tasks WHERE owner_id=? ORDER BY rowid", ("bot:" + slug,))]
            # A task that waits on the one it filed, and one filed for another bot by a person.
            H.task_create(c, "bot:" + slug, f"Part of {slug}", "Part.", "bot:" + other, parent_id=tasks[0])
            H.task_create(c, "human:ana", f"First for {slug}", "First.", "bot:" + other)
    at(monkeypatch, api, "2026-10-24T12:40:00.000000Z")
    with api.app.state.store.transaction() as c:
        for k in range(count):
            c.execute(
                "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
                (
                    f"queue-refusal:busy-{k}",
                    encode({"since": "2026-10-23T00:00:00.000000Z", "observed_at": H.now(), "job": "j", "reason": "r"}),
                ),
            )


def test_health_claim_checks_read_every_queued_job_together_and_say_the_same(api, monkeypatch):
    # Tico Team (Oct 30): GET /api/v2/health ran about 1,600 statements a poll, 1.1 s of SQL. Every queued job of
    # every bot with old work was checked by the claim's rules one at a time, twice (bot_claimable, then
    # queued_reasons), plus each 12-hour refusal (queue_refusals.current): its task's queue return, step, check model,
    # fallback continuation and every wait. Those
    # reads are made once a table for all the jobs now, and the page says exactly what it said.
    from backend import execution

    stuck_company(api, monkeypatch, 30)
    counted(api, monkeypatch, "/api/v2/health")
    body, total = counted(api, monkeypatch, "/api/v2/health")
    primed = api.get("/api/v2/health", headers=headers("ana-test")).content
    assert any(row["id"] == "waiting" for row in body["checks"])
    # About 200 on v3: the checks read every open task's waits together (waiting_on.prime), with each bot's
    # "can it run" (task_wakes.prime_bots) and each queued job's snooze (execution.prime_job_checks) read once for
    # all. 2,360 before the batching; a return to per-job reads is far above this bound.
    assert total < 320, total
    with monkeypatch.context() as unprimed:
        # Each job read on its own: what the checks read before.
        unprimed.setattr(execution, "prime_job_checks", lambda c, jobs, loads: None)
        alone, slow = counted(api, monkeypatch, "/api/v2/health")
        # The control reads several times the batched total (about 560 against 200).
        assert slow > 2 * total, (total, slow)
        assert api.get("/api/v2/health", headers=headers("ana-test")).content == primed


def test_health_reads_the_whole_queue_only_of_bots_it_asks_about_and_says_the_same(api, monkeypatch):
    # Tico Team's hub (Nov 18): Health read every queued message of every bot with queued work, though it asks the
    # claim only about a bot whose oldest job (or a person's message) has waited: most of a poll's time went to young
    # queues' messages. It reads those bots' queues now, and the page says what reading everyone's said.
    from backend import execution
    from backend.tests.helpers.run_failures import at

    stuck_company(api, monkeypatch, 8)
    real, primed = execution.prime_claimables, []

    def recorded(c, bots, first=3, *, loads=None):
        if first is None:
            primed.append(sorted(bots))
        return real(c, bots, first=first, loads=loads)

    def everyone(c, bots, first=3, *, loads=None):
        every = [r[0] for r in c.execute("SELECT slug FROM bots")] if first is None else bots
        return real(c, every, first=first, loads=loads)

    def page(prime):
        with monkeypatch.context() as patched:
            patched.setattr(execution, "prime_claimables", prime)
            return api.get("/api/v2/health", headers=headers("ana-test")).content

    # 40 minutes on: every busy bot's queue is old, and Health reads each of them.
    old = page(recorded)
    assert {f"busy-{k}" for k in range(8)} <= set(primed[-1]), primed[-1]
    assert old == page(everyone)
    # A minute on: no queue is old, so none is read, and the page is the one reading them all gives.
    at(monkeypatch, api, "2026-10-24T12:01:00.000000Z")
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key LIKE 'queue-refusal:busy-%'")
    young = page(recorded)
    assert not any(slug.startswith("busy-") for slug in primed[-1]), primed[-1]
    assert young == page(everyone)
