"""The claim's work path reads a runner's bots as sets: its statements do not grow with the number of bots it has queued
work for (execution.candidate, claim_loads.read). Measured on the store's connections, as the claim makes them."""

from backend.tests.helpers.api import headers, post, runner
from backend.tests.helpers.claim_statements import seed, traced


def claim(api, machine):
    """POST the claim as the computer: (answer, statements)."""
    with traced(api) as seen:
        response = api.post(
            "/api/v2/jobs/claim", json={"bot": None, "start_places": True}, headers=headers(machine["token"])
        )
    assert response.status_code == 200, response.text
    return response.json(), len(seen)


def handed_run(api, machine, answer):
    """The run the claim handed out completes, and its bot is asked again (so the next claim has work)."""
    attempt = answer.get("attempt") or {}
    assert attempt, answer
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, machine["token"])
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "last_seq": 0, "text": "Done."}, machine["token"])
    bot = attempt.get("bot_id") or attempt.get("bot")
    post(api, "chat/" + bot, {"text": "Next, please."})


def work_claim_statements(api, count, prefix):
    machine = seed(api, prefix, count)
    answer, _ = claim(api, machine)  # the first claim may do the company's first-time reads
    handed_run(api, machine, answer)
    answer, statements = claim(api, machine)
    assert answer.get("attempt"), answer  # the measured claim hands out a run: it took the work path
    return statements


def test_claim_work_path_statements_do_not_grow_with_assigned_bots(api):
    few = work_claim_statements(api, 5, "few")
    many = work_claim_statements(api, 20, "many")
    assert few == many, (few, many)


def at_limit_claim_statements(api, count, prefix):
    """`count` bots, each at its limit of 1 with a person's turn running and a person's next message queued: the claim
    asks each bot's person lane (start_places.bot_full) and starts nothing."""
    from backend.tests.helpers.api import get
    from backend.tests.helpers.claim_statements import CAPABILITIES

    machine = seed(api, prefix, count)
    slugs = [f"{prefix}-{n:02d}" for n in range(count)]
    for slug in slugs:
        revision = get(api, f"bots/{slug}")["revision"]
        post(api, f"bots/{slug}/turns-at-once", {"turns_at_once": 1, "expected_revision": revision})
    with api.app.state.store.read() as c:
        readiness = {c.execute("SELECT id FROM bots WHERE slug=?", (slug,)).fetchone()[0]: True for slug in slugs}
    heartbeat = {"version": "test", "platform": "test", "capacity": count, "readiness": readiness}
    post(api, "runners/heartbeat", heartbeat | {"capabilities": CAPABILITIES}, token=machine["token"])
    for _ in range(count):
        attempt = claim(api, machine)[0]["attempt"]
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"]}, machine["token"])
        post(api, "chat/" + attempt["bot"], {"text": "Next, please."})
    claim(api, machine)  # the first idle claim may do the company's first-time reads
    answer, statements = claim(api, machine)
    assert answer.get("attempt") is None, answer
    return statements


def test_claim_statements_do_not_grow_with_bots_at_their_turn_limit(api):
    few = at_limit_claim_statements(api, 3, "full-few")
    many = at_limit_claim_statements(api, 12, "full-many")
    assert few == many, (few, many)


def test_runs_waiting_out_a_claim_error_add_no_statements_to_an_idle_claim(api):
    """A run a claim error holds waits up to 50 minutes while its computer polls: the claim passes its bot over in the
    query that finds bots with work (execution.CLAIM_WAITING_SQL), so the poll reads no more than with nothing queued."""
    from backend import holds
    from backend.store import H

    machine = seed(api, "held", 5)
    store = api.app.state.store
    with store.transaction() as c:
        for job, bot in c.execute("SELECT id,bot_id FROM jobs WHERE state='queued'").fetchall():
            holds.put(
                c, holds.CLAIM_ERROR, "job", job, actor=H.TICO_ACTOR, bot_id=bot, until_at=H.shift(H.now(), hours=1)
            )
    claim(api, machine)  # the first claim may do the company's first-time reads
    answer, held = claim(api, machine)
    assert answer.get("attempt") is None, answer
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    answer, empty = claim(api, machine)
    assert answer.get("attempt") is None, answer
    assert held == empty, (held, empty)


def test_a_claim_reads_its_candidates_ahead_a_window_at_a_time(api, monkeypatch):
    """The claim read every candidate's continuation and worktree links before trying the first: a deep queue cost a
    read of all of it on every claim (and under the writer on a reselection), though the first job usually goes. The
    jobs behind the first are read only once it is passed over."""
    from backend import execution

    machine = seed(api, "window", 5)
    real, primed = execution.prime_job_continuations, []

    def prime(c, jobs, loads):
        primed.append(len(jobs))
        return real(c, jobs, loads)

    monkeypatch.setattr(execution, "PRIME_QUEUED", 2)
    monkeypatch.setattr(execution, "prime_job_continuations", prime)
    busy = {"bot": None, "start_places": True, "busy_lanes": [f"window-{n:02d}|main" for n in range(4)]}
    passed = api.post("/api/v2/jobs/claim", json=busy, headers=headers(machine["token"])).json()
    assert passed["attempt"]["bot"] == "window-04", passed
    assert primed and max(primed) <= 2, primed
    primed.clear()
    answer, _ = claim(api, machine)
    assert answer["attempt"]["bot"] == "window-00" and not primed, primed


def test_idle_claim_stays_readonly_when_last_seen_is_stale_and_queue_is_empty(api):
    """Right after a server restart, idle runners have last_seen_at > CONTACT_EVERY stale; with 0 queued jobs they
    stay on the read-only fast path instead of piling onto WriterGate simultaneously."""
    from backend import execution
    from backend.store import H

    machine = seed(api, "idle-stale", 2)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-(execution.CONTACT_EVERY + 15)), machine["runner_id"]),
        )
    with traced(api) as seen:
        response = api.post(
            "/api/v2/jobs/claim", json={"bot": None, "start_places": True}, headers=headers(machine["token"])
        )
    assert response.status_code == 200 and response.json()["attempt"] is None
    writes = ("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE", "REPLACE")
    assert seen and not [s for s in seen if s.lstrip().upper().startswith(writes)], seen
