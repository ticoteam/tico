"""Commands agents run on their Pool: who may, which computer gets one, and how each one ends."""

import base64
import time

from backend import bot_settings, performance
from backend import compute_jobs as CJ
from backend.execution import DRAINING_SQL
from backend.store import H
from backend.tests.helpers.api import get, headers, post, runner, setup_attempt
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
    assert beat(api, idle)["compute_jobs"] == [{"id": job["id"], "stop": False}]
    path = "runners/compute/" + job["id"]
    get(api, path, token=busy["token"], expected=404)
    assert get(api, path, token=idle["token"]) == {
        "id": job["id"],
        "command": "python3 count.py",
        "memory_gb": 4.0,
        "hours": 1.0,
        "files_base64": sent,
    }
    assert post(api, path, {"state": "running", "starting": True}, token=idle["token"]) == {"stop": False}
    out = base64.b64encode(b"output").decode()
    end = {"state": "done", "exit_code": 0, "log": "42\n", "output_base64": out}
    assert post(api, path, end, token=idle["token"]) == {"stop": True}
    shown = get(api, "compute/jobs/" + job["id"])
    assert (shown["state"], shown["exit_code"], shown["log"], shown["starts"]) == ("done", 0, "42", 1)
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
        "Waiting for Docker on a computer",
    )
    for r, ok in ((plain, False), (docker, True)):
        exec_ = {"ok": ok, "seconds": 0.1, "error": "", "checked_at": H.now()}
        beat(api, r, readiness={"schema_version": 1, "container_exec": exec_})
    look(api)
    assert get(api, "compute/jobs/" + waiting["id"])["computer"] == "docker"
    assert ask(api)["computer"] == "plain"


def test_a_low_or_old_computer_gets_none(api):
    low, old = pool(api, "low", "old")
    sample(api, low, free_disk=20)
    beat(api, old, capabilities=[])
    assert ask(api)["reason"] == "Waiting for disk space on a computer"


def test_a_lost_computer_gives_its_job_back_and_repeated_restarts_end_it(api):
    lost, other = pool(api, "lost", "other")
    sample(api, other, turns=9)
    job = ask(api)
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
    assert beat(api, only)["compute_jobs"] == [{"id": job["id"], "stop": True}]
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


def test_a_job_whose_computer_fills_up_starts_again_where_there_is_room(api):
    full, other = pool(api, "full", "other")
    sample(api, other, turns=9)
    job = ask(api, disk_gb=30)
    assert job["computer"] == "full"
    path = "runners/compute/" + job["id"]
    filled = {"state": "failed", "reason": "Its computer ran short of disk space"}
    post(api, path, {"state": "running", "starting": True}, token=full["token"])
    change(api, job, stuck_at=H.now())
    # Its newest reading is still from before the job filled it.
    assert post(api, path, filled, token=full["token"]) == {"stop": True}
    moved = get(api, "compute/jobs/" + job["id"])
    assert (moved["state"], moved["computer"], moved["disk_gb"], moved["ended_at"]) == ("running", "other", 60.0, None)
    post(api, f"runners/compute/{job['id']}", filled, token=other["token"])
    # The first computer may have room by now. Only the one it just left is passed over, and only for a while.
    change(api, job, disk_gb=5)
    look(api)
    assert get(api, "compute/jobs/" + job["id"])["computer"] == "full"
    change(api, job, starts=CJ.MAX_STARTS)
    post(api, path, filled, token=full["token"])
    ended = get(api, "compute/jobs/" + job["id"])
    assert (ended["state"], ended["reason"]) == ("failed", "Its computer ran short of disk space")


def test_a_job_stopped_as_its_computer_fills_up_does_not_start_again(api):
    (only,) = pool(api, "only")
    job = ask(api)
    path = "runners/compute/" + job["id"]
    post(api, path, {"state": "running", "starting": True}, token=only["token"])
    post(api, f"compute/jobs/{job['id']}/stop", {})
    post(api, path, {"state": "failed", "reason": "Its computer ran short of disk space"}, token=only["token"])
    assert get(api, "compute/jobs/" + job["id"])["state"] == "failed"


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
