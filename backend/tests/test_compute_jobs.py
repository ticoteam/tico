"""Commands agents run on their Pool: who may, which computer gets one, and how each one ends."""

import base64
import time

import pytest

from backend import bot_settings, performance
from backend import compute_jobs as CJ
from backend.execution import DRAINING_SQL
from backend.store import H
from backend.tests.helpers.api import get, headers, post, runner, setup_attempt
from backend.tests.helpers.assistant import assistant_turn, turn_message
from backend.tests.helpers.pools import sample

GB = 1024**3


def beat(api, r, **more):
    body = {"version": "2", "platform": "linux", "capabilities": [CJ.CAPABILITY], **more}
    return post(api, "runners/heartbeat", body, token=r["token"])


def pool(api, *labels):
    post(api, "pools", {"name": "Default"})
    made = []
    for label in labels:
        r = runner(api, label=label)
        post(api, "pools/default/members", {"runner_id": r["runner_id"]})
        sample(api, r)
        beat(api, r)
        made.append(r)
    return made


def proved(api, r, *, running=(), **says):
    """A beat of a runner that proved a plain job is kept apart, and that its Docker has a limit of its own."""
    says = {"plain": True, "docker": True, "work_bytes": 14 * GB, "docker_bytes": 6 * GB, **says}
    exec_ = {"ok": True, "seconds": 0.1, "error": "", "checked_at": H.now()}
    return beat(
        api,
        r,
        capabilities=[CJ.CAPABILITY, *([CJ.PLAIN] if says["plain"] else [])],
        readiness={"schema_version": 1, "container_exec": exec_, "compute": says},
        compute_running=[{"id": j["id"], "assigned_at": j["assigned_at"]} for j in running],
    )["compute_jobs"]


def report(api, r, job, expected=200, **said_):
    return post(api, "runners/compute/" + job["id"], {"state": "running", **said_}, token=r["token"], expected=expected)


def ended(api, job):
    row = get(api, "compute/jobs/" + job["id"])
    return row["state"], row["reason"]


def look(api, *, up=True):
    """One pass of the server's loop; `up`: it has been there long enough to know a computer is gone."""
    keeper = CJ.Upkeep(api.app.state.store)
    keeper.since -= CJ.GONE_SECONDS if up else 0
    keeper.one_pass()


def unheard(api, r):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-CJ.GONE_SECONDS - 60), r["runner_id"]),
        )


def change(api, job, **values):
    with api.app.state.store.transaction() as c:
        c.execute(
            f"UPDATE compute_jobs SET {','.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), job["id"])
        )


def ask(api, token="ana-test", expected=200, **fields):
    return post(api, "compute/jobs", {"command": "python3 count.py", **fields}, token=token, expected=expected)


def test_the_least_busy_computer_with_room_runs_it_and_its_files_come_back(api):
    busy, idle = pool(api, "busy", "idle")
    sample(api, busy, turns=12, cpu=60)
    sent = base64.b64encode(b"input").decode()
    job = ask(api, about="Count the listings", files_base64=sent, memory_gb=4)
    assert (job["state"], job["computer"], job["name"]) == ("running", "idle", "python3")
    assert beat(api, busy)["compute_jobs"] == []
    terms = {"docker": False, "disk_gb": 5.0, "restartable": False, "repo": None, "ref": None}
    terms["assigned_at"] = shown(api, job)["assigned_at"]
    assert beat(api, idle)["compute_jobs"] == [{"id": job["id"], "stop": False, **terms}]
    path = "runners/compute/" + job["id"]
    get(api, path, token=busy["token"], expected=404)
    assert get(api, path, token=idle["token"]) == {
        "id": job["id"],
        "command": "python3 count.py",
        "memory_gb": 4.0,
        "hours": 1.0,
        **terms,
        "files_base64": sent,
    }
    assert post(api, path, {"state": "running", "starting": True}, token=idle["token"]) == {"stop": False}
    out = base64.b64encode(b"output").decode()
    end = {"state": "done", "exit_code": 0, "log": "42\n", "output_base64": out}
    assert post(api, path, end, token=idle["token"]) == {"stop": True}
    result = get(api, "compute/jobs/" + job["id"])
    assert (result["state"], result["exit_code"], result["log"], result["starts"]) == ("done", 0, "42", 1)
    assert get(api, f"compute/jobs/{job['id']}/output")["output_base64"] == out
    assert beat(api, idle)["compute_jobs"] == []


def test_a_job_prefers_a_computer_whose_disk_is_not_busy_but_takes_one_that_is(api):
    slow, idle = pool(api, "slow", "idle")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET memory_hold=4 WHERE runner_id=?", (slow["runner_id"],))
    sample(api, slow)
    sample(api, idle, turns=12, cpu=60)
    ask(api)
    assert beat(api, slow)["compute_jobs"] == [] and len(beat(api, idle)["compute_jobs"]) == 1
    sample(api, idle, cpu=99)
    ask(api)
    assert len(beat(api, slow)["compute_jobs"]) == 1


def test_a_job_waits_with_its_reason_until_a_computer_has_room(api):
    (only,) = pool(api, "only")
    first, second = ask(api, memory_gb=6), ask(api, memory_gb=6)
    assert first["state"] == "running"
    assert (second["state"], second["reason"]) == ("queued", "Waiting for memory on a computer")
    assert ask(api, memory_gb=1, disk_gb=500)["reason"] == "Waiting for disk space on a computer"
    post(api, "runners/compute/" + first["id"], {"state": "failed", "exit_code": 1}, token=only["token"])
    assert get(api, "compute/jobs/" + second["id"])["state"] == "running"
    assert [j["state"] for j in get(api, "compute/jobs")["jobs"]] == ["queued", "running", "failed"]


def test_a_job_that_needs_docker_goes_only_where_docker_works(api):
    plain, docker = pool(api, "plain", "docker")
    sample(api, docker, turns=12, cpu=60)
    waiting = ask(api, docker=True)
    assert (waiting["docker"], waiting["state"], waiting["reason"]) == (
        True,
        "queued",
        CJ.NO_DOCKER,
    )
    # Docker answers on both, and only one keeps it under a memory limit.
    proved(api, plain, plain=False, docker=False)
    proved(api, docker, plain=False)
    look(api)
    assert get(api, "compute/jobs/" + waiting["id"])["computer"] == "docker"
    assert ended(api, ask(api, docker=True, token="ben-test")) == ("queued", "Waiting for Docker on a computer")
    assert ask(api)["computer"] == "plain"


@pytest.mark.parametrize(
    "size_docker, needs, adds",
    [
        (True, {"memory_gb": 4.4}, True),
        (True, {"memory_gb": 4.5}, False),  # over half of what Docker leaves turns and jobs
        (True, {"memory_gb": 4, "docker": True}, True),
        (True, {"memory_gb": 4.1, "docker": True}, False),  # over what its containers may use
        (False, {"memory_gb": 7}, True),  # no Docker there to leave memory for
    ],
)
def test_no_machine_is_paid_for_that_would_refuse_the_job(api, monkeypatch, size_docker, needs, adds):
    from runner_support import cloud_machine

    assert f"MemoryMax={CJ.DOCKER_SHARE:.0%}\n" in cloud_machine.DOCKER_SLICE_TEXT
    size = {"name": "large", "memory_gb": 16, "disk_gb": 100, "docker": size_docker}
    monkeypatch.setattr(CJ, "size_of", lambda sizes, name: size)
    pool(api)
    job = ask(api, **needs)
    change(api, job, short_at=H.shift(H.now(), seconds=-CJ.STUCK_SECONDS - 60))
    with api.app.state.store.transaction() as c:
        assert CJ.wants_machine(c, CJ.pools.find(c, "default")) == (job["id"] if adds else None)


def test_a_low_or_old_computer_gets_none(api):
    low, old = pool(api, "low", "old")
    sample(api, low, free_disk=20)
    beat(api, old, capabilities=[])
    assert ask(api)["reason"] == "Waiting for disk space on a computer"


def test_a_lost_computer_gives_its_job_back_and_repeated_restarts_end_it(api):
    lost, other = pool(api, "lost", "other")
    sample(api, other, turns=9)
    job = ask(api, restartable=True)
    assert job["computer"] == "lost"
    unheard(api, lost)
    look(api, up=False)
    assert get(api, "compute/jobs/" + job["id"])["computer"] == "lost", "the server was away as long itself"
    look(api)
    assert [j["id"] for j in beat(api, other)["compute_jobs"]] == [job["id"]]
    path = "runners/compute/" + job["id"]
    for _ in range(CJ.MAX_STARTS):
        assert not post(api, path, {"state": "running", "starting": True}, token=other["token"])["stop"]
    assert post(api, path, {"state": "running", "starting": True}, token=other["token"])["stop"]
    assert get(api, "compute/jobs/" + job["id"])["state"] == "failed"


def test_stop_reaches_the_computer_and_a_waiting_job_stops_at_once(api):
    (only,) = pool(api, "only")
    job, waiting = ask(api, memory_gb=6), ask(api, memory_gb=6)
    assert post(api, f"compute/jobs/{waiting['id']}/stop", {})["state"] == "stopped"
    path = "runners/compute/" + job["id"]
    post(api, path, {"state": "running", "starting": True}, token=only["token"])
    assert post(api, f"compute/jobs/{job['id']}/stop", {})["state"] == "running"
    assert [(j["id"], j["stop"]) for j in beat(api, only)["compute_jobs"]] == [(job["id"], True)]
    post(api, path, {"state": "stopped"}, token=only["token"])
    assert post(api, f"compute/jobs/{job['id']}/stop", {})["state"] == "stopped", "a second stop changes nothing"
    assert get(api, "compute/jobs/" + job["id"])["state"] == "stopped"


def test_a_stop_ends_the_job_of_an_offline_computer_at_once(api):
    (only,) = pool(api, "only")
    job, other = ask(api), ask(api)
    unheard(api, only)
    assert post(api, f"compute/jobs/{job['id']}/stop", {})["state"] == "stopped"
    change(api, other, stopped_by="human:ana")
    look(api)
    assert get(api, "compute/jobs/" + other["id"])["state"] == "stopped"


def test_a_computer_that_no_longer_runs_jobs_gives_them_back_and_one_with_a_job_drains(api):
    (only,) = pool(api, "only")
    job = ask(api)
    assert api.delete(f"/api/v2/pools/default/members/{only['runner_id']}", headers=headers()).json()["draining"]
    change(api, job, starts=CJ.MAX_STARTS)
    again = ask(api)
    assert again["state"] == "queued", "a draining computer takes no more"
    beat(api, only, capabilities=[])
    look(api)
    ended = get(api, "compute/jobs/" + job["id"])
    assert (ended["state"], ended["reason"]) == ("failed", "Its computer went away")
    assert get(api, "compute/jobs/" + again["id"])["reason"] == "Waiting for a computer that can run jobs"


def test_a_job_waits_a_day_from_when_it_was_queued_and_an_ended_one_is_dropped_after_a_week(api):
    (only,) = pool(api, "only")
    sample(api, only, free_disk=20)
    long_ago = H.shift(H.now(), seconds=-CJ.QUEUE_HOURS * 3600 - 60)
    kept, late = ask(api), ask(api)
    change(api, kept, created_at=long_ago)
    change(api, late, queued_at=long_ago)
    look(api)
    assert get(api, "compute/jobs/" + kept["id"])["state"] == "queued"
    ended = get(api, "compute/jobs/" + late["id"])
    assert (ended["state"], ended["reason"]) == (
        "failed",
        "It waited a day. Waiting for disk space on a computer",
    )
    change(api, late, ended_at=H.shift(H.now(), seconds=-CJ.KEEP_DAYS * 86400 - 60))
    look(api)
    get(api, "compute/jobs/" + late["id"], expected=404)


def test_a_look_takes_the_writer_only_when_a_job_moves_on(api, monkeypatch):
    (only,) = pool(api, "only")
    store = api.app.state.store
    keeper = CJ.Upkeep(store, api.app.state.execution)
    keeper.since -= CJ.GONE_SECONDS
    writes, real = [], store.transaction
    monkeypatch.setattr(store, "transaction", lambda *a, **k: writes.append(1) or real(*a, **k))

    def looked():
        writes.clear()
        keeper.one_pass()
        return len(writes)

    assert looked() == 0
    running, waiting = ask(api, memory_gb=6), ask(api, memory_gb=6)
    held = [ask(api, memory_gb=6, token="ben-test") for _ in range(2)]
    assert (running["state"], waiting["state"], {j["state"] for j in held}) == ("running", "queued", {"queued"})
    looked()
    assert looked() == 0 and looked() == 0, "a job that runs well, and others whose reason is said"
    report(api, only, running, 200)
    assert looked() == 0
    change(api, running, state="done", ended_at=H.now())
    assert looked() == 1 and ended(api, waiting)[0] == "running"
    long_ago = H.shift(H.now(), seconds=-CJ.QUEUE_HOURS * 3600 - 60)
    change(api, held[0], queued_at=long_ago)
    assert looked() == 1 and ended(api, held[0])[0] == "failed"
    change(api, held[0], ended_at=H.shift(H.now(), seconds=-CJ.KEEP_DAYS * 86400 - 60))
    assert looked() == 1 and looked() == 0
    get(api, "compute/jobs/" + held[0]["id"], expected=404)
    unheard(api, only)
    assert looked() == 1 and ended(api, waiting)[0] == "queued"
    looked()
    assert looked() == 0


def test_a_late_reading_still_counts_and_none_is_named(api):
    late, silent = pool(api, "late", "silent")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_load_samples SET sampled_at=sampled_at-300 WHERE runner_id=?", (late["runner_id"],))
        c.execute("UPDATE runners SET performance='off' WHERE id=?", (silent["runner_id"],))
    assert ask(api)["computer"] == "late"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET performance='off'")
    assert ask(api)["reason"] == "Waiting for Performance readings on a computer"


def test_who_may_run_and_read_a_job(api):
    pool(api, "only")
    job = ask(api)
    ask(api, token="cara-test", expected=403)
    get(api, "compute/jobs/" + job["id"], token="cara-test", expected=404)
    assert (
        api.post("/api/v2/compute/jobs", json={"command": "x", "files_base64": "!"}, headers=headers()).status_code
        == 422
    )


def test_an_agent_uses_only_its_own_pool_and_is_told_when_its_job_ends(api):
    (only,) = pool(api, "only")
    _, _, attempt = setup_attempt(api)
    token, bot = attempt["token"], attempt["bot"]
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM bot_pools WHERE bot=?", (bot,))
    ask(api, token=token, expected=409)
    post(api, "pools", {"name": "Other"})
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_pools(bot,pool_id,updated_at) VALUES(?,'default',?)", (bot, H.now()))
        task = H.task_create(c, H.TICO_ACTOR, "Count listings", "", "bot:" + bot, deduplicate=False)
        c.execute(
            "UPDATE attempts SET task_id=? WHERE id=?", (task if isinstance(task, str) else task["id"], attempt["id"])
        )
    ask(api, token=token, pool="other", expected=403)
    job = ask(api, token=token)
    path = "compute/jobs/" + job["id"]
    assert get(api, path, token=token)["id"] == job["id"]
    # The run answered a person's own chat, so its command is not for another admin to read.
    get(api, path, token="ben-test", expected=404)
    assert get(api, "compute/jobs", token="ben-test")["jobs"] == []
    post(api, "runners/" + path.replace("/jobs", ""), {"state": "done", "exit_code": 0}, token=only["token"])
    with api.app.state.store.transaction() as c:
        told = c.execute("SELECT count(*) FROM messages WHERE body LIKE ?", (f"%({job['id']}) ended: done%",))
        assert told.fetchone()[0] == 1
    own = ask(api, token=token)
    assert post(api, f"compute/jobs/{own['id']}/stop", {}, token=token)["state"] == "stopped"
    with api.app.state.store.transaction() as c:
        told = c.execute("SELECT count(*) FROM messages WHERE body LIKE ?", (f"%({own['id']}) ended%",))
        assert told.fetchone()[0] == 0, "it knows what it stopped itself"
        bot_settings.update(c, bot, {"harness": "pi"})
    ask(api, token=token, expected=403)


def said(api, job, words):
    with api.app.state.store.read() as c:
        return [
            r["body"]
            for r in c.execute("SELECT body FROM messages WHERE body LIKE ?", (f"%({job['id']})%{words}%",)).fetchall()
        ]


def test_disk_overrun_stops_only_offender_without_inflating_bystanders(api):
    full, other = pool(api, "full", "other")
    for r in (full, other):
        proved(api, r)
    sample(api, other, cpu=99)
    offender = ask(api, disk_gb=30, restartable=True)
    bystander = ask(api, disk_gb=30, restartable=True, token="ben-test")
    # A Docker job's own folder is small: what fills the disk is its images, which nothing measures as its own.
    docker = ask(api, disk_gb=30, docker=True, restartable=True)
    assert {j["computer"] for j in (offender, bystander, docker)} == {"full"}
    sample(api, other)
    for job in (offender, bystander, docker):
        report(api, full, job, starting=True, assigned_at=shown(api, job)["assigned_at"])
    change(api, offender, stuck_at=H.now())
    over = {"state": "failed", "reason": "It used 41 GB of disk", "failure_kind": "disk_quota"}
    assert report(api, full, offender, **over) == {"stop": True}
    row = shown(api, offender)
    # Its newest reading is still from before the job filled it, so the job goes elsewhere all the same.
    assert (row["state"], row["runner_id"], row["disk_gb"], row["ended_at"]) == (
        "running",
        other["runner_id"],
        60.0,
        None,
    )
    pressed = {
        "state": "failed",
        "reason": "Its computer ran short of disk space",
        "failure_kind": "host_disk_pressure",
    }
    report(api, full, docker, **pressed)
    row = shown(api, docker)
    assert (row["state"], row["disk_gb"], row["added"]) == ("running", 30.0, 1)
    change(api, docker, state="queued", short_at=H.shift(H.now(), seconds=-CJ.STUCK_SECONDS - 60))
    with api.app.state.store.transaction() as c:
        assert CJ.wants_machine(c, CJ.pools.find(c, "default")) is None, "pressure on a computer buys no other one"
    change(api, docker, state="stopped", ended_at=H.now())
    row = shown(api, bystander)
    assert (row["state"], row["runner_id"], row["disk_gb"], row["starts"]) == ("running", full["runner_id"], 30.0, 1)
    # The computer it left may have room by now: only the one it just left is passed over, and only for a while.
    report(api, other, offender, starting=True, assigned_at=shown(api, offender)["assigned_at"])
    change(api, offender, disk_gb=5)
    assert report(api, other, offender, **over) == {"stop": True}
    assert shown(api, offender)["runner_id"] == full["runner_id"]
    # Its owner's stop comes first: the same report then ends it.
    report(api, full, offender, starting=True, assigned_at=shown(api, offender)["assigned_at"])
    post(api, f"compute/jobs/{offender['id']}/stop", {})
    report(api, full, offender, **over)
    assert (shown(api, offender)["state"], shown(api, offender)["disk_gb"]) == ("stopped", 10.0)
    change(api, offender, state="running", stopped_by=None, ended_at=None)
    # A runner of before the typed reasons says so in words alone, which prove nothing about whose disk it was.
    words = ask(api, restartable=True)
    holder = {full["runner_id"]: full, other["runner_id"]: other}[shown(api, words)["runner_id"]]
    report(api, holder, words, state="failed", reason="Its computer ran short of disk space")
    assert (ended(api, words)[0], shown(api, words)["disk_gb"]) == ("failed", 5.0)
    change(api, offender, starts=CJ.MAX_STARTS)
    report(api, full, offender, **over)
    assert ended(api, offender) == ("failed", CJ.OVER_DISK)


def test_a_job_that_cannot_run_again_ends_with_what_is_known_of_it(api):
    (only,) = pool(api, "only")
    for kind, reason in (("disk_quota", CJ.OVER_DISK), ("host_disk_pressure", CJ.UNKNOWN)):
        job = ask(api)
        report(api, only, job, starting=True)
        report(api, only, job, state="failed", reason="Its computer ran short of disk space", failure_kind=kind)
        assert ended(api, job) == ("failed", reason)
    late = ask(api)
    report(api, only, late, starting=True)
    post(api, f"compute/jobs/{late['id']}/stop", {})
    report(api, only, late, state="done", exit_code=0)
    assert ended(api, late) == ("stopped", "Stopped"), "it was called off before it said it was done"


def test_only_a_machine_known_to_be_gone_lets_a_begun_job_run_again(api):
    from backend import cloud_machines as CM

    gone, silent, home = pool(api, "gone", "silent", "home")
    sample(api, home, turns=9)
    begun = [ask(api, restartable=again, token=who) for again, who in ((True, "ana-test"), (False, "ben-test"))]
    for job in begun:
        change(api, job, runner_id=gone["runner_id"])
        report(api, gone, job, starting=True)
    quiet = ask(api, restartable=True)
    change(api, quiet, runner_id=silent["runner_id"])
    report(api, silent, quiet, starting=True)
    manager = CM.Manager(api.app.state.store, api.app.state.store.settings, api.app.state.execution)
    intent = {"reason": "", "runner_id": gone["runner_id"], "bot": "none", "machine_id": "m-1"}
    with api.app.state.store.transaction() as c:
        manager.deletion_done(c, intent)
    assert (shown(api, begun[0])["state"], shown(api, begun[0])["started_at"]) == ("queued", None)
    assert ended(api, begun[1]) == ("failed", CJ.UNKNOWN)
    unheard(api, silent)
    look(api)
    assert ended(api, quiet) == ("failed", CJ.UNKNOWN), "a silent computer may still be running it"
    assert get(api, "compute/jobs/" + begun[0]["id"])["computer"] == "home"


def test_runner_job_payload_receipt_replay_and_fencing(api, monkeypatch):
    first, second = pool(api, "first", "second")
    for r in (first, second):
        proved(api, r)
    sample(api, second, cpu=99)
    once, twice = ask(api), ask(api, restartable=True)
    held = {j["id"]: j for j in proved(api, first)}
    assert [held[j["id"]]["restartable"] for j in (once, twice)] == [False, True]
    assert (
        get(api, "runners/compute/" + once["id"], token=first["token"])["assigned_at"]
        == held[once["id"]]["assigned_at"]
    )
    begin = lambda job: {"starting": True, "assigned_at": job["assigned_at"]}
    for job in held.values():
        assert report(api, first, job, **begin(job)) == {"stop": False}

    # The answer to an end was lost: the same receipt is taken again, and nothing runs or is told twice.
    end = {"state": "done", "exit_code": 0, "assigned_at": held[once["id"]]["assigned_at"]}
    for _ in range(2):
        r = api.post(
            "/api/v2/runners/compute/" + once["id"],
            json=end,
            headers={**headers(first["token"]), "Idempotency-Key": "receipt-" + once["id"]},
        )
        assert (r.status_code, r.json()) == (200, {"stop": True})
    report(api, first, once, expected=404, **end)
    assert (shown(api, once)["state"], shown(api, once)["starts"]) == ("done", 1)

    # The runner restarted in the middle, and ended what was left of both kinds of job.
    crashed = ask(api)
    (job,) = [j for j in proved(api, first) if j["id"] == crashed["id"]]
    report(api, first, job, **begin(job))
    restarted = {"state": "failed", "reason": "Its computer restarted", "failure_kind": "runner_restart"}
    report(api, first, job, assigned_at=job["assigned_at"], **restarted)
    assert ended(api, crashed) == ("failed", CJ.UNKNOWN) and shown(api, crashed)["starts"] == 1
    old = held[twice["id"]]
    report(api, first, old, assigned_at=old["assigned_at"], **restarted)
    fresh = shown(api, twice)
    assert fresh["state"] == "running" and fresh["assigned_at"] > old["assigned_at"] and fresh["started_at"] is None
    holder = {r["runner_id"]: r for r in (first, second)}[fresh["runner_id"]]
    # What the assignment before still says changes nothing about this one.
    report(api, holder, twice, expected=404, state="failed", exit_code=1, assigned_at=old["assigned_at"])
    report(api, holder, twice, expected=404, **begin(old))
    assert (shown(api, twice)["state"], shown(api, twice)["starts"]) == ("running", 1)

    # A runner that restarts by itself starts a job again only when it may run again.
    v1 = ask(api)
    report(api, first, v1, starting=True)
    assert report(api, first, v1, starting=True) == {"stop": True}
    assert ended(api, v1) == ("failed", CJ.UNKNOWN)

    # It is about to restart: it keeps the jobs it runs, and one that has not begun goes to another computer.
    sample(api, first, turns=9)
    sample(api, second)
    moving = ask(api, token="ben-test")
    change(api, moving, runner_id=first["runner_id"], assigned_at=H.now())
    assert moving["id"] not in [j["id"] for j in proved(api, first, closing=True)]
    look(api)
    assert shown(api, moving)["runner_id"] == second["runner_id"]

    # A live runner stops listing a job it holds: heard from every pass, and the job settles all the same.
    keeper = CJ.Upkeep(api.app.state.store)
    listed = [shown(api, moving), shown(api, twice)]
    report(api, second, moving, starting=True)
    at = time.time()
    keeper.one_pass(at)
    monkeypatch.setattr(CJ, "_now", lambda: at + CJ.GONE_SECONDS - 5)
    proved(api, holder, running=[listed[1]])
    monkeypatch.undo()
    keeper.last = at + CJ.GONE_SECONDS  # this server looked the whole time
    keeper.one_pass(at + CJ.GONE_SECONDS + 5)
    assert ended(api, moving) == ("failed", CJ.UNKNOWN)
    assert shown(api, twice)["state"] == "running"


def test_a_plain_job_goes_only_where_it_is_kept_apart_once_one_computer_does(api):
    old, apart = pool(api, "old", "apart")
    sample(api, apart, turns=9)
    assert ask(api)["computer"] == "old", "with no such computer it runs as before"
    proved(api, old, plain=False, why="Jobs can reach Docker with sudo", docker=False)
    proved(api, apart, docker=False)
    assert ask(api)["computer"] == "apart"
    sample(api, apart, cpu=99)
    assert ended(api, ask(api)) == ("queued", "Waiting for CPU on a computer")
    proved(api, apart, residue=2, docker=False)
    checks = get(api, "health")["checks"]
    assert any(x["id"] == "compute_residue:" + apart["runner_id"] for x in checks), [x["id"] for x in checks]


def test_fourteen_simultaneous_jobs_respect_slot_cpu_and_actor_caps(api):
    from concurrent.futures import ThreadPoolExecutor

    computers = pool(api, "one", "two", "three")
    for r in computers:
        proved(api, r)
    with ThreadPoolExecutor(max_workers=4) as many:
        jobs = list(many.map(lambda i: ask(api, memory_gb=0.25, disk_gb=1, docker=i < 2), range(14)))
        list(many.map(lambda _: look(api), range(4)))
    rows = [shown(api, j) for j in jobs]
    mine = [r for r in rows if r["state"] == "running"]
    assert len(mine) == CJ.RUNNING_PER_ACTOR and sum(r["docker"] for r in mine) <= CJ.DOCKER_PER_ACTOR
    assert {r["reason"] for r in rows if r["state"] == "queued"} == {CJ.OWN_TURN}
    assert all(r["short_at"] is None for r in rows), "its own limit is no reason to add a machine"

    # A hundred and more jobs wait ahead of an actor's first one, which still is next.
    with api.app.state.store.transaction() as c:
        row = dict(c.execute("SELECT * FROM compute_jobs WHERE id=?", (jobs[-1]["id"],)).fetchone())
        for n in range(120):
            more = {**row, "id": f"job-{n}", "actor": f"human:{n // CJ.OPEN_PER_ACTOR}", "state": "queued"}
            more |= {"created_at": H.shift(row["created_at"], seconds=-n - 1), "docker": 0, "memory_gb": 512}
            c.execute(
                f"INSERT INTO compute_jobs({','.join(more)}) VALUES({','.join('?' * len(more))})", (*more.values(),)
            )
    assert ask(api, token="ben-test", memory_gb=0.25, disk_gb=1)["state"] == "running"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE compute_jobs SET memory_gb=0.25,disk_gb=1 WHERE id LIKE 'job-%'")
    look(api)
    with api.app.state.store.read() as c:
        per_computer = c.execute(
            "SELECT count(*),sum(docker) FROM compute_jobs WHERE state='running' GROUP BY runner_id"
        ).fetchall()
        per_actor = c.execute("SELECT count(*) FROM compute_jobs WHERE state='running' GROUP BY actor").fetchall()
    # Each reading still says 5% of the CPU is busy; the jobs just given take the rest of what a computer may.
    assert [n for n, _ in per_computer] == [CJ.JOBS_PER_COMPUTER] * 3
    assert all(docker <= 1 for _, docker in per_computer)
    assert max(n for (n,) in per_actor) <= CJ.RUNNING_PER_ACTOR and len(per_actor) == 8
    for r in computers:
        sample(api, r, cpu=70)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM compute_jobs WHERE state='running' AND runner_id=?", (computers[0]["runner_id"],))
    look(api)
    with api.app.state.store.read() as c:
        (n,) = c.execute(
            "SELECT count(*) FROM compute_jobs WHERE state='running' AND runner_id=?", (computers[0]["runner_id"],)
        ).fetchone()
    assert n == 1, "one more job would take the CPU past what a computer may have busy"


def test_private_repo_ref_job_fetches_authorized_sha_without_credentials(api, monkeypatch):
    (only,) = pool(api, "only")
    service, sha, minted = api.app.state.github_app, "a" * 40, []

    def mint(names, permissions, **more):
        minted.append((names, permissions))
        return "ghs_synthetic", H.shift(H.now(), seconds=3600), names, False, False

    monkeypatch.setattr(service, "row", lambda c=None: {"slug": "test-app", "org": "Acme"})
    monkeypatch.setattr(service, "mint_reachable", mint)
    _, _, attempt = setup_attempt(api)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO bot_pools(bot,pool_id,updated_at) VALUES('ops','default',?)", (H.now(),))
        for name in ("Acme/product", "Acme/docs"):
            c.execute(
                "INSERT INTO repositories(id,full_name,enabled,updated_at) VALUES(?,?,1,?)", (H.new_id(), name, H.now())
            )
        bot_settings.update(c, "ops", {"repo_access_mode": "chosen"})
        c.execute("UPDATE bot_config SET repo='Acme/bot-ops' WHERE bot='ops'")
        c.execute("INSERT INTO bot_repo_access VALUES('ops','Acme/product','write'),('finance','Acme/docs','read')")
    bot = attempt["token"]
    private = {"repo": "acme/product", "ref": sha}
    ask(api, expected=422, repo="Acme/product")
    ask(api, expected=422, repo="Acme/product", ref="main")
    # Another bot of the same Pool reads docs: neither the Pool nor who asked lends this one that.
    refused = ask(api, token=bot, expected=403, repo="Acme/docs", ref=sha)
    assert "no access to Acme/docs" in str(refused)
    assert ask(api, expected=403, repo="Acme/unticked", ref=sha)
    waiting = ask(api, token=bot, **private)
    assert ended(api, waiting) == ("queued", "Waiting for a newer Tico version on a computer")
    proved(api, only)
    look(api)
    (listed,) = proved(api, only)
    assert (listed["repo"], listed["ref"]) == ("Acme/product", sha)
    assert "ghs_" not in str(get(api, "runners/compute/" + waiting["id"], token=only["token"]))
    path, held = f"runners/compute/{waiting['id']}/repo-token", {"assigned_at": listed["assigned_at"]}
    granted = post(api, path, held, token=only["token"])
    assert (granted["token"], granted["repository"], granted["ref"]) == ("ghs_synthetic", "Acme/product", sha)
    assert minted == [(["Acme/product"], {"contents": "read", "metadata": "read"})]
    post(api, path, {"assigned_at": H.now()}, token=only["token"], expected=404)
    post(api, path, held, token=bot, expected=403)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM bot_repo_access WHERE bot='ops'")
    post(api, path, held, token=only["token"], expected=403)
    assert len(minted) == 1, "an access taken away since stops the fetch"


def connected(api, monkeypatch):
    """GitHub is connected with one ticked repository, which agent ops reads. Returns what tokens were asked for."""
    service, minted = api.app.state.github_app, []

    def mint(names, permissions, **more):
        minted.append(names)
        return "ghs_synthetic", H.shift(H.now(), seconds=3600), names, False, False

    monkeypatch.setattr(service, "row", lambda c=None: {"slug": "test-app", "org": "Acme"})
    monkeypatch.setattr(service, "mint_reachable", mint)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,updated_at) VALUES(?,'Acme/product',1,?)",
            (H.new_id(), H.now()),
        )
        bot_settings.update(c, "ops", {"repo_access_mode": "chosen"})
        c.execute("UPDATE bot_config SET repo='Acme/bot-ops' WHERE bot='ops'")
        c.execute("INSERT INTO bot_repo_access VALUES('ops','Acme/product','write')")
    return minted


def test_nobody_starts_a_job_by_the_grants_of_the_person_an_agent_works_for(api, monkeypatch):
    from backend import github_app, route_policy
    from backend.auth import Identity
    from backend.store import Problem

    pool(api, "only")
    connected(api, monkeypatch)
    private = {"repo": "Acme/product", "ref": "a" * 40}
    assert ask(api, **private)["repo"] == "Acme/product", "the person reads it themself"
    _, turn = assistant_turn(api, "ana-test")
    for cited in ({}, {"X-Tico-On-Behalf-Of": turn_message(api, turn)}):
        for body in ({"command": "true"}, {"command": "true", **private}):
            answer = api.post("/api/v2/compute/jobs", json=body, headers={**headers(turn["token"]), **cited})
            assert answer.status_code == 403, answer.text
    assert route_policy.assistant_verdict("POST", "/api/v2/compute/jobs", {"command": "true"}) == "person"
    # Agent Ops for a person, a person's Assistant, and its page request, which names no agent.
    acts = Identity("human:ana", "owner", via="botops", task_actor="bot:botops", attempt_id=turn["id"])
    assistant = Identity("human:ana", "owner", via="assistant", task_actor="bot:assistant", attempt_id=turn["id"])
    for who in (acts, assistant, Identity("human:ana", "owner", via="assistant", attempt_id=turn["id"])):
        with pytest.raises(Problem) as refused:
            CJ.own_ask(who)
        assert refused.value.status == 403
    CJ.own_ask(Identity("human:ana", "owner"))
    CJ.own_ask(Identity("bot:ops", "bot", task_actor="bot:ops", attempt_id="a1"))
    # The repository check stands on its own: a job kept from such a chat is refused its token as well.
    state = api.app.state
    with state.store.read() as c, pytest.raises(Problem) as refused:
        github_app.job_repo(c, state.github_app, state.deps, assistant, turn["id"], "Acme/product")
    assert "own chat" in str(refused.value)


def test_an_agent_paused_or_kept_apart_since_it_asked_gets_no_repository_token(api, monkeypatch):
    (only,) = pool(api, "only")
    minted = connected(api, monkeypatch)
    proved(api, only)
    _, _, attempt = setup_attempt(api)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO bot_pools(bot,pool_id,updated_at) VALUES('ops','default',?)", (H.now(),))
    job = ask(api, token=attempt["token"], repo="Acme/product", ref="a" * 40)
    path = f"runners/compute/{job['id']}/repo-token"
    held = {"assigned_at": shown(api, job)["assigned_at"]}

    def fetch(expected):
        return post(api, path, held, token=only["token"], expected=expected)

    assert fetch(200)["token"] == "ghs_synthetic"
    for state in ("paused", "archived"):
        with store.transaction() as c:
            c.execute("UPDATE bots SET state=? WHERE id='ops'", (state,))
        fetch(403)
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
        kept = bot_settings.read(c, "ops").get("harness")
        bot_settings.update(c, "ops", {"harness": "pi"})
    fetch(403)
    with store.transaction() as c:
        bot_settings.update(c, "ops", {"harness": kept})
    fetch(200)
    assert len(minted) == 2


def test_a_machine_that_no_longer_waits_for_a_job_takes_none_of_its_actors_turns(api):
    (only,) = pool(api, "only")
    sample(api, only, free_disk=20)
    post(api, "pools", {"name": "Other"})
    jobs = [ask(api) for _ in range(CJ.RUNNING_PER_ACTOR)]
    for job in jobs:
        change(api, job, woke="_shared")
    assert ask(api, pool="other")["reason"] == CJ.OWN_TURN, "a machine was woken for each of the three"
    look(api)
    assert [shown(api, j)["woke"] for j in jobs] == [None] * 3, "no machine keeps a place for them"
    free = ask(api, pool="other")
    assert free["reason"] == "Waiting for a computer that can run jobs", "so they hold up nothing elsewhere"
    change(api, jobs[0], woke="_shared")
    sample(api, only)
    look(api)
    assert [(r["state"], r["woke"]) for r in (shown(api, j) for j in jobs)] == [("running", None)] * 3
    # It already waits for its actor's turn, and still lets go of a machine and of the wait that adds one.
    look(api)
    assert ended(api, free) == ("queued", CJ.OWN_TURN)
    change(api, free, woke="_shared", short_at=H.now())
    look(api)
    row = shown(api, free)
    assert (row["reason"], row["woke"], row["short_at"]) == (CJ.OWN_TURN, None, None)


def test_a_server_that_slept_does_not_end_the_jobs_it_heard_nothing_of(api, monkeypatch):
    (only,) = pool(api, "only")
    proved(api, only)
    job = ask(api)
    report(api, only, job, starting=True, assigned_at=shown(api, job)["assigned_at"])
    at = [CJ._now()]
    monkeypatch.setattr(CJ, "_now", lambda: at[0])
    keeper = CJ.Upkeep(api.app.state.store)
    keeper.one_pass()
    at[0] += CJ.GONE_SECONDS + 1
    keeper.one_pass()
    assert ended(api, job)[0] == "running", "nobody was there to hear its computer"
    for _ in range(CJ.GONE_SECONDS // CJ.LOOK + 1):
        at[0] += CJ.LOOK
        keeper.one_pass()
    assert ended(api, job) == ("failed", CJ.UNKNOWN), "awake that long, silence counts"


def test_an_agent_hears_in_its_chat_once_that_its_job_is_stuck_and_again_when_it_ends(api):
    (only,) = pool(api, "only")
    _, _, attempt = setup_attempt(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO bot_pools(bot,pool_id,updated_at) VALUES(?,'default',?)", (attempt["bot"], H.now())
        )
    job = ask(api, token=attempt["token"], disk_gb=500)
    look(api)
    assert said(api, job, "still waiting") == []
    change(api, job, queued_at=H.shift(H.now(), seconds=-CJ.STUCK_SECONDS - 60))
    look(api)
    look(api)
    (told,) = said(api, job, "still waiting")
    assert "Waiting for disk space on a computer. It asked for 2 GB of memory and 500 GB of disk." in told
    assert "The most free disk now is" in told and "on only." in told
    with api.app.state.store.read() as c:
        first = c.execute("SELECT conversation_id FROM messages WHERE body=?", (told,)).fetchone()[0]
        origin = c.execute(
            "SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
            "WHERE a.id=?",
            (attempt["id"],),
        ).fetchone()[0]
    assert first == origin
    sample(api, only, free_disk=900)
    change(api, job, disk_gb=5)
    look(api)
    post(api, "runners/compute/" + job["id"], {"state": "done", "exit_code": 0}, token=only["token"])
    assert len(said(api, job, "ended: done")) == 1


def test_an_archived_agents_job_still_ends_and_others_still_start(api):
    (only,) = pool(api, "only")
    _, _, attempt = setup_attempt(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO bot_pools(bot,pool_id,updated_at) VALUES(?,'default',?)", (attempt["bot"], H.now())
        )
    ran = ask(api, token=attempt["token"])
    waits = ask(api, token=attempt["token"], disk_gb=500)
    other = ask(api, disk_gb=500)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (attempt["bot"],))
    done = {"state": "done", "exit_code": 0}
    assert post(api, "runners/compute/" + ran["id"], done, token=only["token"]) == {"stop": True}
    change(api, waits, queued_at=H.shift(H.now(), seconds=-CJ.QUEUE_HOURS * 3600 - 60))
    change(api, other, disk_gb=5)
    look(api)
    with api.app.state.store.read() as c:
        states = {r["id"]: r["state"] for r in c.execute("SELECT id,state FROM compute_jobs").fetchall()}
    assert [states[j["id"]] for j in (ran, waits, other)] == ["done", "failed", "running"]


def mover(api, home):
    """A running turn of an agent in the default Pool, on `home`."""
    r, _, attempt = setup_attempt(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO bot_pools(bot,pool_id,updated_at) VALUES(?,'default',?)", (attempt["bot"], H.now())
        )
        c.execute("UPDATE assignments SET runner_id=? WHERE bot=?", (home["runner_id"], attempt["bot"]))
        c.execute("UPDATE attempts SET runner_id=? WHERE id=?", (home["runner_id"], attempt["id"]))
    return r, attempt


def home_of(api, bot):
    with api.app.state.store.read() as c:
        return c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()[0]


def draining(api, bot):
    with api.app.state.store.read() as c:
        return c.execute(f"SELECT {DRAINING_SQL} FROM assignments a WHERE a.bot=?", (bot,)).fetchone()[0]


def shown(api, job):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT * FROM compute_jobs WHERE id=?", (job["id"],)).fetchone())


def roomy(api, monkeypatch):
    """A computer short of room, and one with it that can run the agent's model."""
    small, large = pool(api, "small", "large")
    sample(api, small, free_disk=40)
    sample(api, large, free_disk=150, turns=9)
    monkeypatch.setattr(CJ.pool_scheduler, "compatible", lambda member, bot, config: member["label"] == "large")
    return small, large


def work(api):
    CJ.Upkeep(api.app.state.store, api.app.state.execution).one_pass()


def test_an_agent_that_needs_room_moves_after_its_turn_and_is_woken_there(api, monkeypatch):
    small, large = roomy(api, monkeypatch)
    _, attempt = mover(api, small)
    bot, token = attempt["bot"], attempt["token"]
    asked = post(api, "compute/moves", {"disk_gb": 80, "about": "A big build"}, token=token)
    assert (asked["state"], asked["moves"], asked["reason"]) == ("queued", True, CJ.AFTER_TURN)
    post(api, "compute/moves", {"disk_gb": 90}, token=token, expected=409)
    work(api)
    assert home_of(api, bot) == small["runner_id"], "its turn still runs"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE id=?", (attempt["id"],))
    work(api)
    assert home_of(api, bot) == large["runner_id"]
    (told,) = said(api, asked, "ended: done")
    assert "You are on large now, with 150 GB of disk free" in told
    assert beat(api, large)["compute_jobs"] == [], "a move is no command for the computer"
    work(api)
    assert len(said(api, asked, "ended: done")) == 1


def test_a_move_is_not_needed_where_there_is_room_and_waits_where_there_is_none(api):
    (only,) = pool(api, "only")
    _, attempt = mover(api, only)
    stays = post(api, "compute/moves", {"disk_gb": 50}, token=attempt["token"])
    assert (stays["state"], stays["computer"], stays["reason"]) == (
        "done",
        "only",
        "only, where you already are, has the room",
    )
    assert said(api, stays, "ended") == [], "the answer said it"
    waits = post(api, "compute/moves", {"disk_gb": 500}, token=attempt["token"])
    assert (waits["state"], waits["reason"]) == ("queued", "Waiting for a computer with that much room")
    work(api)
    assert shown(api, waits)["reason"] == "Waiting for disk space on a computer"
    assert post(api, f"compute/jobs/{waits['id']}/stop", {}, token=attempt["token"])["state"] == "stopped"


def test_only_an_agent_no_admin_keeps_in_place_moves_itself(api):
    (only,) = pool(api, "only")
    post(api, "compute/moves", {}, expected=403)
    _, attempt = mover(api, only)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO assignment_pins(bot) VALUES(?)", (attempt["bot"],))
    post(api, "compute/moves", {}, token=attempt["token"], expected=409)


def test_an_agent_kept_in_place_since_it_asked_does_not_move(api, monkeypatch):
    small, _ = roomy(api, monkeypatch)
    _, attempt = mover(api, small)
    asked = post(api, "compute/moves", {"disk_gb": 80}, token=attempt["token"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE id=?", (attempt["id"],))
        c.execute("INSERT INTO assignment_pins(bot) VALUES(?)", (attempt["bot"],))
    work(api)
    assert home_of(api, attempt["bot"]) == small["runner_id"]
    (told,) = said(api, asked, "ended: failed")
    assert "kept on its computer" in told


def test_an_agent_with_a_cloud_machine_of_its_own_stays_on_it(api):
    (only,) = pool(api, "only")
    _, attempt = mover(api, only)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO cloud_machines(bot,mode,placement,updated_at) VALUES(?,'cloud','own',?)",
            (attempt["bot"], H.now()),
        )
    refused = post(api, "compute/moves", {"disk_gb": 80}, token=attempt["token"], expected=409)
    assert "cloud machine of its own" in str(refused)


def test_a_move_held_up_by_turns_lets_no_new_one_start_and_says_so_once(api, monkeypatch):
    small, large = roomy(api, monkeypatch)
    _, attempt = mover(api, small)
    asked = post(api, "compute/moves", {"disk_gb": 80}, token=attempt["token"])
    assert draining(api, attempt["bot"]) == 0
    work(api)
    assert draining(api, attempt["bot"]) == 2
    ask(api)
    assert draining(api, attempt["bot"]) == 2, "someone else's job changes nothing for it"
    with api.app.state.store.transaction() as c:
        run = c.execute("SELECT job_id FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
        c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (run,))
    work(api)
    assert draining(api, attempt["bot"]) == 0, "it cannot go before a person has looked, so it works on"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='running' WHERE id=?", (run,))
    work(api)
    change(api, asked, queued_at=H.shift(H.now(), seconds=-CJ.STUCK_SECONDS - 60))
    work(api)
    work(api)
    (told,) = said(api, asked, "still waiting")
    assert CJ.AFTER_TURN in told
    sample(api, large, free_disk=30)
    work(api)
    assert draining(api, attempt["bot"]) == 0, "with nowhere to go it works on where it is"


def test_the_room_a_move_takes_is_not_given_away_again(api, monkeypatch):
    small, _ = roomy(api, monkeypatch)
    _, attempt = mover(api, small)
    asked = post(api, "compute/moves", {"disk_gb": 90}, token=attempt["token"])
    job = ask(api, disk_gb=500)
    change(api, job, disk_gb=90)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE id=?", (attempt["id"],))
    work(api)
    assert [shown(api, j)["state"] for j in (asked, job)] == ["done", "queued"]


def test_a_computer_that_runs_no_jobs_still_has_room_for_an_agent(api):
    (only,) = pool(api, "only")
    _, attempt = mover(api, only)
    beat(api, only, capabilities=[])
    assert post(api, "compute/moves", {"disk_gb": 50}, token=attempt["token"])["state"] == "done"
    assert ask(api)["reason"] == "Waiting for a computer that can run jobs"
