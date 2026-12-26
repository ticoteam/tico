"""Commands an agent runs on its Pool: it says what the command needs, and the server gives it a computer.

- A job is one shell command with the memory, disk and hours it asks for, and whether it needs Docker. It goes to the
  least busy computer of the Pool with room, so machines already paid for are used first. With no room it waits,
  `reason` says why, and the loop (`Upkeep`) looks again every LOOK seconds, as does the end of another job.
- One paused Tico machine with the room is woken for it (`woke`). With no room for STUCK_SECONDS (`short_at`), it is a
  reason to add one machine, where the Pool is on Automatic (`wants_machine`).
- The computer hears its jobs' ids in the heartbeat answer (`for_runner`), reads each one, runs it as the bot user with
  no Tico token and no granted credential (runner-rs/src/jobs.rs), and reports its log and its end.
- A job is no way around access: an agent uses only its own Pool, and one whose turns run as a user of their own (or on
  the Tico Gateway) is refused, since a job as the shared bot user would reach more than its turns do.
- A computer that restarts runs the command again in the same folder; one gone for GONE_SECONDS, or whose disk fills
  up, gives the job back to the queue. MAX_STARTS starts in all.
- The agent that asked is woken, on the task or in the chat it asked from, when its job ends and once when it has
  waited STUCK_SECONDS, so it can ask for less or say what it needs.
- An agent whose own turns need more room asks to move (`moves`): the same queue finds the computer, the move happens once
  no turn of its runs (`shift`), and it is woken there to go on.
"""

import base64
import binascii
import json
import logging
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

from fastapi import Query, Request
from pydantic import Field

from . import api_routing, blobs as B, bot_settings, cloud_machines as CM, cloud_machines_bases as bases
from . import cloud_machines_cluster as cluster
from . import compute_pool, hubdb_pools as pools, performance, pool_scheduler
from . import runner_online, start_places
from . import task_privacy as privacy
from .api_answers.compute_jobs import ComputeJob, ComputeJobList, ComputeOutput
from .api_contract import api_v2
from .deps import Injected
from .models import Contract, Empty
from .store import H, Problem

CAPABILITY = "compute_jobs_v1"
FILES_MAX = 10_000_000  # one tar.gz in or out; larger data moves by the command's own links
BODY = api_routing.BodyLimit(14_000_000, roles=("bot", "human", "owner"))
REPORT = api_routing.BodyLimit(14_000_000, roles=("runner",))
OPEN_PER_ACTOR = 20
DISK_MAX = 2000
AFTER_TURN = "It moves when none of your turns is running"
QUEUE_HOURS = 24
STUCK_SECONDS = 15 * 60
BOOT_SECONDS = 10 * 60  # a machine woken less than this ago and not heard from yet is on its way
SEEN_MEMORY = 0.9  # of a size's memory; its computer reports a little less than the size says
FRESH_DISK = 0.7  # of a new Tico machine's disk; the rest is its system, checkouts and what must stay free
# How a runner says it ended a job because the disk was nearly full (`over` in runner-rs/src/jobs.rs).
DISK_FILLED = "ran short of disk space"
# Longer than a runner goes on with a job while it cannot reach the server (CUT_OFF in runner-rs/src/jobs.rs), so one job
# never runs on two computers.
GONE_SECONDS = 30 * 60
LOOK = 30
MAX_STARTS = 5
KEEP_DAYS = 7
SPARE_MEMORY = 1024**3
BUSY_CPU = 85
GB = 1024**3

log = logging.getLogger("hub")
router = api_routing.router()


class ComputeRun(Contract):
    command: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    about: str = Field("", max_length=500)
    name: str = Field("", max_length=80)
    memory_gb: float = Field(2, ge=0.25, le=512)
    disk_gb: float = Field(5, ge=0, le=DISK_MAX)
    hours: float = Field(1, gt=0, le=24)
    docker: bool = False
    pool: str | None = Field(None, max_length=100)
    files_base64: str = Field("", max_length=13_400_000)


class ComputeMove(Contract):
    about: str = Field("", max_length=500)
    memory_gb: float = Field(2, ge=0.25, le=512)
    disk_gb: float = Field(5, ge=0, le=DISK_MAX)
    docker: bool = False


class ComputeReport(Contract):
    state: str = Field(pattern="^(running|done|failed|stopped)$")
    starting: bool = False
    exit_code: int | None = None
    reason: str = Field("", max_length=300)
    log: str = Field("", max_length=16_384)
    output_base64: str = Field("", max_length=13_400_000)


def view(row, *, log=True):
    out = {k: row[k] for k in ("id", "name", "about", "command", "state", "reason", "memory_gb", "disk_gb", "hours")}
    out |= {k: row[k] for k in ("starts", "exit_code", "created_at", "started_at", "ended_at")}
    return {
        **out,
        "docker": bool(row["docker"]),
        "moves": bool(row["moves"]),
        "computer": row["label"],
        "log": row["log"] if log else "",
        "has_output": bool(row["output_blob"]),
    }


SELECT = "SELECT j.*,r.label FROM compute_jobs j LEFT JOIN runners r ON r.id=j.runner_id"


def mine(deps, who):
    if who.role == "bot" or deps.auth.bot_admin(who):
        return
    raise Problem("forbidden", "Only agents, owners and admins can run commands on a Pool", 403)


def readable(c, deps, who, row):
    """Its maker, or an admin; and only while they may read the run that asked, whose words the command can carry
    (the rules of a run's steps, backend/turns.py)."""
    if row["actor"] != who.actor and not deps.auth.bot_admin(who):
        return False
    if not row["attempt_id"]:
        return True
    ran = c.execute(
        "SELECT a.bot_id,j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (row["attempt_id"],)
    ).fetchone()
    message = ran and H.message(c, ran["message_id"])
    if not message:
        return False
    try:
        deps.auth.run_conversation(c, who, ran["bot_id"], message)
        privacy.require_attempt(c, who, row["attempt_id"])
    except Problem:
        return False
    return True


def find(c, deps, who, job_id):
    row = c.execute(SELECT + " WHERE j.id=?", (job_id,)).fetchone()
    if not row or not readable(c, deps, who, row):
        raise Problem("not_found", "No such job", 404)
    return row


def unpacked(text):
    try:
        data = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise Problem("validation", "Files are not valid base64", 422) from exc
    if len(data) > FILES_MAX:
        raise Problem("too_large", "Files are at most 10 MB; move larger data with the command's own links", 413)
    return data


def pool_for(c, deps, who, asked):
    """The Pool a job may use: an agent's own, or for an admin the one they name."""
    if who.role != "bot":
        return pools.find(c, asked or "default")
    from clients import harness_manifests

    from . import gateway_connection

    bot = who.actor.removeprefix("bot:")
    config = bot_settings.read(c, bot)
    if harness_manifests.of(config).get("isolated_user") or gateway_connection.is_tico(config.get("model")):
        raise Problem("forbidden", "This agent's runs are kept apart from the others, so it cannot run jobs", 403)
    own = c.execute("SELECT pool_id FROM bot_pools WHERE bot=?", (bot,)).fetchone()
    if not own:
        raise Problem("conflict", "This agent is not in a Pool; an admin can place it in one", 409)
    found = pools.find(c, own["pool_id"])
    if asked and asked not in (found["id"], found["slug"]):
        raise Problem("forbidden", "An agent runs jobs only on its own Pool", 403)
    return found


def room(c, pid, at):
    """The Pool's computers in use, each with what is left of it, how busy it is and whether it runs jobs. A paused Tico
    machine, or one `starting`, is `asleep`, with the room it has once up beside the jobs it was woken for. One just told
    to stop still looks online, and is neither."""
    members: list[Any] = []
    for m in pool_scheduler.fleet(c, pid, at).values():
        cloud = m["cloud"]
        going = m["tier"] and (cloud["state"] in CM.GOING or (cloud["stop_until"] or 0) > at)
        starting = bool(
            m["tier"]
            and not going
            and not m["online"]
            and cloud["state"] in CM.ON
            and at - (cloud["woke_at"] or 0) < BOOT_SECONDS
        )
        if starting:  # as available as it was before its start
            m = {**m, "cloud": {**cloud, "state": "stopped"}}
        if (
            m["id"]
            and pool_scheduler.available(c, m)
            and (m["online"] and not going or m["cloud"].get("state") == "stopped")
        ):
            members.append({**m, "asleep": going or starting, "starting": starting})
    load = performance.load_statuses(c, [m["id"] for m in members], at)
    held = {
        r["runner_id"]: r
        for r in c.execute(
            """SELECT runner_id,sum(memory_gb) AS memory,sum(disk_gb) AS disk FROM compute_jobs
            WHERE pool_id=? AND state='running' GROUP BY runner_id""",
            (pid,),
        )
    }
    promised = {
        r["woke"]: r
        for r in c.execute(
            """SELECT woke,sum(memory_gb) AS memory,sum(disk_gb) AS disk FROM compute_jobs
            WHERE pool_id=? AND state='queued' AND woke IS NOT NULL GROUP BY woke""",
            (pid,),
        )
    }
    out = []
    for m in members:
        sample = load[m["id"]]["latest_sample"] or {}
        # A busy computer reports late, so a reading counts for as long as one of its disk does.
        if sample and at - sample["at"] > performance.DISK_FRESH_S:
            sample = {}
        if m["asleep"]:
            sample = {"mem_total": memory_of(size_of(CM.machine_sizes(c, m["cloud"]), m["cloud"]["size"]))}
        jobs = promised.get(m["key"]) if m["asleep"] else held.get(m["id"])
        out.append(
            {
                "id": m["id"],
                "label": m["label"],
                "member": m,
                "asleep": m["asleep"],
                "starting": m["starting"],
                "runs_jobs": CAPABILITY in json.loads(m["capabilities"] or "[]"),
                "disk": m["disk"],
                "disk_busy": start_places.disk_busy(m),
                "docker": pool_scheduler.docker(m),
                "cpu": sample.get("cpu_pct") or 0,
                "turns": sample.get("running_turns") or 0,
                "total": sample.get("mem_total") or 0,
                "free": (sample.get("mem_total") or 0) - (sample.get("mem_used") or 0),
                "jobs_memory": (jobs["memory"] if jobs else 0) * GB,
                "jobs_disk": (jobs["disk"] if jobs else 0) * GB,
            }
        )
    return out


def refusal(m, memory, disk, docker=False):
    """Why this computer cannot take a job now, or "". Half its memory at most goes to jobs: the rest is for turns."""
    if docker and not m["docker"]:
        return "Docker"
    if not m["disk"] or not m["total"]:
        return "Performance readings"
    if CM.low_disk(m["disk"]) or m["disk"]["free_bytes"] - m["jobs_disk"] < disk:
        return "disk space"
    if m["jobs_memory"] + memory > m["total"] / 2 or m["free"] < memory + SPARE_MEMORY:
        return "memory"
    return "CPU" if m["cpu"] >= BUSY_CPU else ""


def woken_for(c, key):
    """The jobs still waiting for machine `key`, each with its want (`cloud_machines.facts`)."""
    rows = c.execute(
        "SELECT id,queued_at FROM compute_jobs WHERE state='queued' AND woke=? ORDER BY created_at", (key,)
    )
    return [(want_key(row), row["queued_at"]) for row in rows]


def want_key(job):
    """A job queued again, because its computer let it down, is a new want."""
    return f"{CM.COMPUTE_WANT}{job['id']}@{job['queued_at']}"


def wants_machine(c, pool):
    """The job that has had no room for STUCK_SECONDS and would on one more Tico machine of the Pool's size, or None.
    One machine is all a job adds: a second would have no more room for it than the first."""
    long_ago = H.shift(H.now(), seconds=-STUCK_SECONDS)
    jobs = c.execute(
        """SELECT id,memory_gb,disk_gb,docker FROM compute_jobs WHERE pool_id=? AND state='queued' AND short_at<?
        AND added=0 ORDER BY created_at""",
        (pool["id"], long_ago),
    ).fetchall()
    if not jobs:
        return None
    provider = cluster.wanted(c, CM.SHARED)[0]
    name = pool["tico_machines_size"] if provider == cluster.BOAT else cluster.size_for(c, provider)
    size = size_of(CM.sizes(c, provider), name)
    memory, disk = memory_of(size) / 2, (size.get("disk_gb") or 0) * GB * FRESH_DISK
    # HQ says which sizes run Docker, so a Pool with no Base yet can have its first. One already up shows it too.
    docker = size.get("docker") is True or (
        any(j["docker"] for j in jobs)
        and any(m["tier"] and pool_scheduler.docker(m) for m in pool_scheduler.fleet(c, pool["id"], CM.now()).values())
    )
    fit = (
        j for j in jobs if j["memory_gb"] * GB <= memory and j["disk_gb"] * GB <= disk and (docker or not j["docker"])
    )
    return next((j["id"] for j in fit), None)


def added(c, job_id, made=True):
    """Whether a machine was added for this job: it asks for one once, and again if that one could not be made."""
    c.execute("UPDATE compute_jobs SET added=? WHERE id=?", (int(made), job_id))


def size_of(sizes, name):
    return next((s for s in sizes if s["name"] == name), {})


def memory_of(size):
    return (size.get("memory_gb") or 0) * GB * SEEN_MEMORY


def end(c, row, state, reason, **more):
    """End a job and tell the agent that asked for it, unless it stopped the job itself."""
    values = {"state": state, "reason": reason, "ended_at": H.now(), **more}
    c.execute(f"UPDATE compute_jobs SET {','.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), row["id"]))
    if state != "stopped" or row["stopped_by"] != row["actor"]:
        tell(c, row, f"ended: {state}." + (f" {reason}." if reason else ""))


def again(c, row, reason, **more):
    """Queue a job again after its computer let it down, where it may start `MAX_STARTS` times in all."""
    values = {"state": "queued", "runner_id": None, "assigned_at": None, "queued_at": H.now(), "reason": reason}
    values |= {"stuck_at": None, "filled": None, "short_at": None, "woke": None, **more}
    c.execute(f"UPDATE compute_jobs SET {','.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), row["id"]))


def give_back(c):
    """Queue again the jobs of every computer that is gone, or that no longer runs jobs."""
    now = H.now()
    for row in c.execute(
        """SELECT * FROM compute_jobs WHERE state='running' AND runner_id NOT IN
        (SELECT id FROM runners_with_state WHERE last_seen_at>=? AND instr(capabilities,?))""",
        (H.shift(now, seconds=-GONE_SECONDS), f'"{CAPABILITY}"'),
    ).fetchall():
        if row["stopped_by"]:
            end(c, row, "stopped", "Stopped")
        elif row["starts"] >= MAX_STARTS:
            end(c, row, "failed", "Its computer went away")
        else:
            again(c, row, "Its computer went away")


def waits(c, job, why, computers, leaving=False):
    """Keep why a job still waits. Its agent is told once, with the most disk any computer has, so it can ask for less."""
    if (why, leaving) != (job["reason"], bool(job["leaving"])):
        c.execute("UPDATE compute_jobs SET reason=?,leaving=? WHERE id=?", (why, leaving, job["id"]))
    if job["stuck_at"] or job["queued_at"] > H.shift(H.now(), seconds=-STUCK_SECONDS):
        return
    c.execute("UPDATE compute_jobs SET stuck_at=? WHERE id=?", (H.now(), job["id"]))
    most = max((((m["disk"] or {}).get("free_bytes", 0) - m["jobs_disk"], m["label"]) for m in computers), default=None)
    tell(
        c,
        job,
        f"is still waiting. {why}. It asked for {job['memory_gb']:g} GB of memory and "
        f"{job['disk_gb']:g} GB of disk."
        + (f" The most free disk now is {max(most[0], 0) // GB} GB, on {most[1]}." if most else "")
        + " It starts by itself once there is room, within a day. If less will do, stop it and run it again asking for "
        "less; if not, tell the person you work for what it needs.",
    )


def kept(c, bot, pid):
    """Why this agent may not move itself about this Pool, or ""."""
    if (
        not c.execute("SELECT 1 FROM bot_pools WHERE bot=? AND pool_id=?", (bot, pid)).fetchone()
        or c.execute("SELECT 1 FROM assignment_pins WHERE bot=?", (bot,)).fetchone()
    ):
        return "This agent is kept on its computer; an admin can place it in a Pool"
    if c.execute("SELECT 1 FROM cloud_machines WHERE bot=? AND mode='cloud' AND placement='own'", (bot,)).fetchone():
        return "This agent has a cloud machine of its own; an admin can place it in a Pool"
    return ""


def shift(c, execution, job, fits):
    """Move the agent to the best computer that has the room it asked for, and wake it there. Returns why it stays for
    now, and whether only its running turns hold it up: it then gets no new one, or a busy agent would never move."""
    bot, at = job["bot"], CM.now()
    if no := kept(c, bot, job["pool_id"]):
        end(c, job, "failed", no)
        return "", False
    held = c.execute("SELECT runner_id,generation FROM assignments WHERE bot=?", (bot,)).fetchone()
    if here := next((m for m in fits if held and m["id"] == held["runner_id"]), None):
        end(c, job, "done", f"{here['label']}, where you already are, has the room now", runner_id=here["id"])
        return "", False
    config = bot_settings.read(c, bot)
    able = [m for m in fits if pool_scheduler.compatible(m["member"], bot, config)]
    if not able:
        return "Waiting for a computer that can run this agent's model", False
    free = c.execute(
        f"""SELECT 1 FROM assignments a WHERE a.bot=? AND {compute_pool.stays_put(False)}
        AND NOT EXISTS (SELECT 1 FROM jobs q WHERE q.bot_id=a.bot AND q.state='queued' AND q.attempt_id IS NOT NULL)""",
        (bot,),
    ).fetchone()
    if held and not free:
        return AFTER_TURN, only_turns(c, bot)
    why = ""
    for m in able:
        c.execute("SAVEPOINT compute_move")
        try:
            asked = SimpleNamespace(runner_id=m["id"], expected_generation=held["generation"] if held else 0)
            execution.assign(c, execution.auth.owner_identity(c), bot, asked, automatic=True)
        except (Problem, H.Refused) as refused:
            c.execute("ROLLBACK TO compute_move")
            why = AFTER_TURN if getattr(refused, "code", "") == "busy" else refused.detail[:300]
            continue
        finally:
            c.execute("RELEASE compute_move")
        bases.settle(c, bot, at)
        now_on = f"You are on {m['label']} now, with {m['disk']['free_bytes'] // GB} GB of disk free. Go on there"
        end(c, job, "done", now_on, runner_id=m["id"])
        take(m, job)
        return "", False
    return why, False


def only_turns(c, bot):
    """Whether running turns are all that keeps the agent where it is, so that holding back new ones lets it move: a
    call's turns go on until the call ends, a run of uncertain effect waits for a person, and a turn waiting to continue
    has to run first."""
    return bool(
        c.execute(
            """SELECT 1 FROM attempts r WHERE r.bot_id=? AND r.state IN ('leased','running')
            AND NOT EXISTS (SELECT 1 FROM burst_guests g WHERE g.bot=r.bot_id)
            AND NOT EXISTS (SELECT 1 FROM jobs q WHERE q.bot_id=r.bot_id
                AND (q.state='uncertain' OR q.state='queued' AND q.attempt_id IS NOT NULL))
            AND NOT EXISTS (SELECT 1 FROM live_meeting_bots x JOIN jobs v ON v.id=x.voice_job
                WHERE x.bot=r.bot_id AND v.state IN ('queued','leased','running','input','uncertain'))""",
            (bot,),
        ).fetchone()
    )


def refused(m, job, left):
    """`refusal` for this job, whose files filled the disk of computer `left`."""
    if m["id"] == left:
        return "disk space"
    return refusal(m, job["memory_gb"] * GB, job["disk_gb"] * GB, job["docker"])


def rested(job, asleep, left):
    """The paused or starting machine this job waits for, and whether it was already chosen. One woken for it before
    without taking it is not tried again."""
    tried = lambda m: CM.covers(m["member"]["cloud"]["wake_key"], want_key(job))
    if chosen := next(
        (m for m in asleep if m["member"]["key"] == job["woke"] and (m["starting"] or not tried(m))), None
    ):
        return chosen, True
    able = (m for m in asleep if (job["moves"] or m["runs_jobs"]) and not tried(m) and not refused(m, job, left))
    return next(able, None), False


def take(m, job):
    """Count what a computer was just given against its room, for the jobs looked at after this one."""
    m["jobs_memory"] += job["memory_gb"] * GB
    m["jobs_disk"] += job["disk_gb"] * GB
    m["free"] -= job["memory_gb"] * GB


def place(c, pid, execution=None):
    """Give the Pool's waiting jobs a computer, oldest first; a small one may pass a large one that finds no room. Moves
    are for the loop, which has `execution`: a job asked for or ended in between leaves them as they are."""
    now = H.now()
    for row in c.execute(
        "SELECT * FROM compute_jobs WHERE pool_id=? AND state='queued' AND queued_at<?",
        (pid, H.shift(now, seconds=-QUEUE_HOURS * 3600)),
    ).fetchall():
        end(c, row, "failed", f"It waited a day. {row['reason']}".strip())
    waiting = c.execute(
        "SELECT * FROM compute_jobs WHERE pool_id=? AND state='queued' ORDER BY created_at LIMIT 100", (pid,)
    ).fetchall()
    waiting = [job for job in waiting if execution or not job["moves"]]
    if not waiting:
        return
    from . import events

    found = room(c, pid, CM.now())
    everywhere, asleep = [m for m in found if not m["asleep"]], [m for m in found if m["asleep"]]
    for job in waiting:
        computers = [m for m in everywhere if job["moves"] or m["runs_jobs"]]
        # The computer whose disk just filled still shows the room it had, until its readings from before are too old.
        fresh = job["queued_at"] > H.shift(now, seconds=-performance.DISK_FRESH_S)
        left = job["filled"] if fresh else None
        short = {m["id"]: refused(m, job, left) for m in computers}
        fits = [m for m in computers if not short[m["id"]]]
        # A busy CPU passes, so it is no reason to wake or pay for another computer.
        lacks = not fits and "CPU" not in short.values()
        rest, chosen = rested(job, asleep, left) if lacks else (None, False)
        # An agent moves between turns, so a machine woken during one could have paused again by then.
        turning = bool(
            rest
            and job["moves"]
            and c.execute(
                "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') LIMIT 1", (job["bot"],)
            ).fetchone()
        )
        if rest and not chosen and not turning:
            c.execute("UPDATE compute_jobs SET woke=? WHERE id=?", (rest["member"]["key"], job["id"]))
            take(rest, job)
        since = (job["short_at"] or now) if lacks and (chosen or not rest) else None
        if since != job["short_at"]:
            c.execute("UPDATE compute_jobs SET short_at=? WHERE id=?", (since, job["id"]))
        if turning:
            waits(c, job, AFTER_TURN, computers, only_turns(c, job["bot"]))
            continue
        if not fits:
            lacking = " or ".join(sorted(set(short.values())))
            why = f"Waiting for {lacking} on a computer" if short else "Waiting for a computer that can run jobs"
            waits(c, job, why, computers)
            continue
        fits.sort(key=lambda m: (m["disk_busy"], m["jobs_memory"], m["turns"], m["cpu"], m["id"]))
        if job["moves"]:
            why, leaving = shift(c, execution, job, fits)
            if why:
                waits(c, job, why, computers, leaving)
            continue
        best = fits[0]
        c.execute(
            "UPDATE compute_jobs SET state='running',runner_id=?,assigned_at=?,reason='' WHERE id=?",
            (best["id"], now, job["id"]),
        )
        take(best, job)
        events.tell_runners(c, "capacity", "SELECT ? AS rid", (best["id"],))


class Upkeep:
    """The loop that gives waiting jobs a computer, takes them back from one that is gone, and drops old ones."""

    def __init__(self, store, execution=None):
        self.store, self.execution = store, execution
        self.since = self.last = time.time()

    def periodic(self):
        from . import loops

        return loops.Periodic("compute_jobs", self.one_pass, every=LOOK, on_error=self._failed)

    def _failed(self, exc):
        log.error("Compute jobs look failed", exc_info=exc)

    def one_pass(self, at=None):
        at = time.time() if at is None else at
        if at - self.last > 4 * LOOK:  # this server slept: no computer could check in meanwhile
            self.since = at
        self.last = at
        with self.store.read() as c:
            if not c.execute(
                "SELECT 1 FROM compute_jobs WHERE ended_at IS NULL OR ended_at<? LIMIT 1", (kept_from(),)
            ).fetchone():
                return
        with self.store.transaction() as c:
            # A computer counts as gone only once this server has been there to hear it for as long.
            if at - self.since >= GONE_SECONDS:
                give_back(c)
            for row in c.execute("SELECT DISTINCT pool_id FROM compute_jobs WHERE state='queued'").fetchall():
                place(c, row["pool_id"], self.execution)
            forget(c)


def for_runner(c, runner_id):
    """The heartbeat's part: every job this computer should be running. Placing them is the loop's (`Upkeep`)."""
    return [
        {"id": r["id"], "stop": bool(r["stopped_by"])}
        for r in c.execute("SELECT id,stopped_by FROM compute_jobs WHERE state='running' AND runner_id=?", (runner_id,))
    ]


def busy(c, runner_id):
    """Whether a job is running there, so the computer is not paused, stopped or removed under it."""
    return bool(
        c.execute("SELECT 1 FROM compute_jobs WHERE state='running' AND runner_id=? LIMIT 1", (runner_id,)).fetchone()
    )


def kept_from():
    return H.shift(H.now(), seconds=-KEEP_DAYS * 86400)


def forget(c):
    """Drop jobs that ended KEEP_DAYS ago, with their files."""
    from . import file_library

    old = c.execute(
        "SELECT id,input_blob,output_blob FROM compute_jobs WHERE ended_at<? LIMIT 50",
        (kept_from(),),
    ).fetchall()
    file_library.release_blobs(c, {b for r in old for b in (r["input_blob"], r["output_blob"]) if b}, H.now())
    c.executemany("DELETE FROM compute_jobs WHERE id=?", [(r["id"],) for r in old])


def tell(c, job, news):
    """Wake the agent that asked, on the task its run was for, or else in the chat it was answering. An agent that can
    no longer be told (archived, say) changes nothing about the job, nor about the others looked at with it."""
    if not job["bot"] or not job["attempt_id"]:
        return
    c.execute("SAVEPOINT compute_tell")
    try:
        _tell(c, job, news)
    except (Problem, H.Refused, sqlite3.IntegrityError) as refused:
        c.execute("ROLLBACK TO compute_tell")
        log.warning("Job %s: its agent was not told: %s", job["id"], refused)
    finally:
        c.execute("RELEASE compute_tell")


def _tell(c, job, news):
    from . import watchers
    from .execution import Execution

    read = f" Read it with `tico compute show {job['id']}`."
    words = f"Your {'move' if job['moves'] else 'job'} {job['name']} ({job['id']}) {news}{read}"
    if job["task_id"]:
        task = H.task(c, job["task_id"])
        if watchers.live(task):
            watchers.tell(c, job["bot"], task, words, "watcher")
        return
    row = c.execute("SELECT * FROM attempts WHERE id=?", (job["attempt_id"],)).fetchone()
    if row:
        bare = f"Something changed about your job {job['id']}.{read}"
        Execution._wake_after_turn(c, row, row["id"], words, "background-done", "background_done", bare=bare)


def keep(request, data, name):
    digest = request.app.state.blobs.put(data, "application/gzip")
    return SimpleNamespace(digest=digest, size=len(data), name=name)


def registered(c, actor, kept):
    if not kept:
        return None
    return B.register(c, SimpleNamespace(actor=actor), kept.digest, kept.size, kept.name, "application/gzip")["id"]


@router.post(
    "/api/v2/compute/jobs",
    **api_v2("Computers", "runComputeJob", "Run a command on a computer of the Pool", ComputeJob),
)
@api_routing.guarded(body_limit=BODY)
def run_job(request: Request, body: ComputeRun, deps: Injected):
    who = request.state.identity
    mine(deps, who)
    files = keep(request, unpacked(body.files_base64), "input.tar.gz") if body.files_base64 else None
    # The files' digest stands for them in the retry receipt, so a retry is matched without hashing the bytes again.
    said = body.model_copy(update={"files_base64": files.digest if files else ""})

    def run(c):
        pool = pool_for(c, deps, who, body.pool)
        count = c.execute(
            "SELECT count(*) FROM compute_jobs WHERE actor=? AND ended_at IS NULL", (who.actor,)
        ).fetchone()[0]
        if count >= OPEN_PER_ACTOR:
            raise Problem("conflict", f"{OPEN_PER_ACTOR} of your jobs are still open; wait for one or stop it", 409)
        attempt, now = who.attempt_id or None, H.now()
        task = c.execute("SELECT task_id FROM attempts WHERE id=?", (attempt,)).fetchone() if attempt else None
        row = {
            "id": H.new_id(),
            "pool_id": pool["id"],
            "actor": who.actor,
            "bot": who.actor.removeprefix("bot:") if who.role == "bot" else None,
            "attempt_id": attempt,
            "task_id": task["task_id"] if task else None,
            "name": body.name.strip() or body.command.split()[0].rsplit("/", 1)[-1][:80],
            "about": body.about.strip(),
            "command": body.command,
            "memory_gb": body.memory_gb,
            "disk_gb": body.disk_gb,
            "hours": body.hours,
            "docker": body.docker,
            "state": "queued",
            "input_blob": registered(c, who.actor, files),
            "created_at": now,
            "queued_at": now,
        }
        c.execute(f"INSERT INTO compute_jobs({','.join(row)}) VALUES({','.join('?' * len(row))})", (*row.values(),))
        place(c, pool["id"])
        return view(c.execute(SELECT + " WHERE j.id=?", (row["id"],)).fetchone())

    return deps.mutate(request, said, run)


@router.post(
    "/api/v2/compute/moves",
    **api_v2("Computers", "moveForCompute", "Move the calling agent to a computer of its Pool with room", ComputeJob),
)
def ask_move(request: Request, body: ComputeMove, deps: Injected):
    who = request.state.identity

    def run(c):
        if who.role != "bot":
            raise Problem("forbidden", "Agents ask for this themselves; move one with `tico bot place`", 403)
        bot = who.actor.removeprefix("bot:")
        own = c.execute("SELECT pool_id FROM bot_pools WHERE bot=?", (bot,)).fetchone()
        if no := kept(c, bot, own["pool_id"] if own else None):
            raise Problem("conflict", no, 409)
        if c.execute("SELECT 1 FROM compute_jobs WHERE bot=? AND moves=1 AND state='queued'", (bot,)).fetchone():
            raise Problem("conflict", "You already asked to move; stop that first to ask for something else", 409)
        attempt, now = who.attempt_id or None, H.now()
        task = c.execute("SELECT task_id FROM attempts WHERE id=?", (attempt,)).fetchone() if attempt else None
        here = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
        memory, disk = body.memory_gb * GB, body.disk_gb * GB
        # Answered at once, with no wake, when it needs no move.
        roomy = [m for m in room(c, own["pool_id"], CM.now()) if not refusal(m, memory, disk, body.docker)]
        stays = next((m for m in roomy if here and m["id"] == here["runner_id"]), None)
        row = {
            "id": H.new_id(),
            "pool_id": own["pool_id"],
            "actor": who.actor,
            "bot": bot,
            "attempt_id": attempt,
            "task_id": task["task_id"] if task else None,
            "name": "to more room",
            "about": body.about.strip(),
            "command": "",
            "memory_gb": body.memory_gb,
            "disk_gb": body.disk_gb,
            "docker": body.docker,
            "hours": 0,
            "moves": 1,
            "state": "done" if stays else "queued",
            "runner_id": stays["id"] if stays else None,
            "reason": f"{stays['label']}, where you already are, has the room"
            if stays
            else (AFTER_TURN if roomy else "Waiting for a computer with that much room"),
            "created_at": now,
            "queued_at": now,
            "ended_at": now if stays else None,
        }
        c.execute(f"INSERT INTO compute_jobs({','.join(row)}) VALUES({','.join('?' * len(row))})", (*row.values(),))
        return view(c.execute(SELECT + " WHERE j.id=?", (row["id"],)).fetchone())

    return deps.mutate(request, body, run)


@router.get("/api/v2/compute/jobs", **api_v2("Computers", "listComputeJobs", "List your jobs", ComputeJobList))
def list_jobs(request: Request, deps: Injected, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)):
    who = request.state.identity
    mine(deps, who)
    every = deps.auth.bot_admin(who)
    with deps.store.read_transaction() as c:
        rows = c.execute(
            SELECT + ("" if every else " WHERE j.actor=?") + " ORDER BY j.created_at DESC,j.id LIMIT ? OFFSET ?",
            (*(() if every else (who.actor,)), limit + 1, offset),
        ).fetchall()
        return {
            "jobs": [view(r, log=False) for r in rows[:limit] if readable(c, deps, who, r)],
            "next_offset": offset + limit if len(rows) > limit else None,
        }


@router.get("/api/v2/compute/jobs/{job}", **api_v2("Computers", "showComputeJob", "Show a job and its log", ComputeJob))
def show_job(request: Request, job: str, deps: Injected):
    with deps.store.read_transaction() as c:
        return view(find(c, deps, request.state.identity, job))


def content(request, c, blob):
    row = c.execute("SELECT digest FROM blobs WHERE id=?", (blob,)).fetchone() if blob else None
    return base64.b64encode(request.app.state.blobs.get(row["digest"])).decode() if row else ""


@router.get(
    "/api/v2/compute/jobs/{job}/output",
    **api_v2("Computers", "getComputeOutput", "The files a job left in $OUT, as a tar.gz", ComputeOutput),
)
def job_output(request: Request, job: str, deps: Injected):
    with deps.store.read_transaction() as c:
        row = find(c, deps, request.state.identity, job)
        if not row["output_blob"]:
            raise Problem("not_found", "This job left no files in $OUT", 404)
        return {"id": row["id"], "output_base64": content(request, c, row["output_blob"])}


@router.post("/api/v2/compute/jobs/{job}/stop", **api_v2("Computers", "stopComputeJob", "Stop a job", ComputeJob))
def stop_job(request: Request, job: str, body: Empty, deps: Injected):
    from . import events

    def run(c):
        who = request.state.identity
        row = find(c, deps, who, job)
        if row["ended_at"]:
            return view(row)
        c.execute("UPDATE compute_jobs SET stopped_by=? WHERE id=?", (who.actor, row["id"]))
        row = find(c, deps, who, job)
        seen = c.execute("SELECT last_seen_at FROM runner_states WHERE runner_id=?", (row["runner_id"],)).fetchone()
        if not row["starts"] or not (seen and runner_online.is_online(seen["last_seen_at"])):
            # Nothing runs yet, or its computer cannot be asked. One that has the job finds it gone from its list.
            end(c, row, "stopped", "Stopped")
        else:
            events.tell_runners(c, "capacity", "SELECT ? AS rid", (row["runner_id"],))
        return view(find(c, deps, request.state.identity, job))

    return deps.mutate(request, body, run)


def assigned(c, who, job_id):
    row = c.execute(
        "SELECT * FROM compute_jobs WHERE id=? AND runner_id=? AND state='running'", (job_id, who.runner_id)
    ).fetchone()
    if not row:
        raise Problem("not_found", "This job is not this computer's", 404)
    return row


@router.get("/api/v2/runners/compute/{job}")
def runner_job(request: Request, job: str, deps: Injected):
    with deps.store.read_transaction() as c:
        request.app.state.execution.runner(c, request.state.identity)
        row = assigned(c, request.state.identity, job)
        return {
            **{k: row[k] for k in ("id", "command", "memory_gb", "hours")},
            "files_base64": content(request, c, row["input_blob"]),
        }


@router.post("/api/v2/runners/compute/{job}")
@api_routing.guarded(body_limit=REPORT)
def runner_report(request: Request, job: str, body: ComputeReport, deps: Injected):
    who = request.state.identity
    files = keep(request, unpacked(body.output_base64), "output.tar.gz") if body.output_base64 else None
    said = body.model_copy(update={"output_base64": files.digest if files else ""})

    def run(c):
        request.app.state.execution.runner(c, who)
        row = assigned(c, who, job)
        now, state, reason = H.now(), body.state, body.reason
        starts = row["starts"] + body.starting
        if state == "running" and body.starting and starts > MAX_STARTS:
            state, reason = "failed", "Its computer restarted too many times"
        ended = state != "running"
        # Other work can fill a disk that had room when the job was placed, and a job can need more than it asked for.
        moves = state == "failed" and DISK_FILLED in reason and starts < MAX_STARTS and not row["stopped_by"]
        c.execute(
            "UPDATE compute_jobs SET starts=?,started_at=coalesce(started_at,?),log=? WHERE id=?",
            (starts, now, body.log or row["log"], row["id"]),
        )
        if moves:
            again(c, row, reason, disk_gb=min(max(row["disk_gb"], 5) * 2, DISK_MAX), filled=who.runner_id)
        elif ended:
            end(c, row, state, reason, exit_code=body.exit_code, output_blob=registered(c, row["actor"], files))
        if ended:
            place(c, row["pool_id"])
        return {"stop": ended or bool(row["stopped_by"])}

    return deps.mutate(request, said, run)
