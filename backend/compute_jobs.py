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
- `assigned_at` names one assignment: a report about another one changes nothing, and `started_at` says the command may
  have begun in this one. A job that has not begun goes back to the queue whatever happens to its computer. One that may
  have begun runs again only when it is `restartable` and nothing of it can still be running: its runner ended it, or
  the provider confirmed the machine is gone. Any other ends `failed` with UNKNOWN. MAX_STARTS starts in all.
- A computer whose disk runs low stops one job. Only the job that used more than it asked for (`disk_quota`) starts again
  asking for more; one stopped to save the computer (`host_disk_pressure`) keeps what it asked for.
- One computer runs JOBS_PER_COMPUTER jobs and one Docker job, one actor RUNNING_PER_ACTOR and DOCKER_PER_ACTOR, and the
  actor with the fewest running is served first. A computer reports its load late, so each job just given to it also
  counts CPU_PER_JOB of its CPU.
- A job without Docker prefers the computers that proved it is kept in their memory slice and out of Docker (PLAIN); a
  Docker job runs only where Docker has a memory limit of its own, or on a Tico machine whose image does not set that
  limit yet (`takes_docker`, runner-rs/src/job_probes.rs).
- A `repo` at a `ref` is one the actor reads by its own grants. The runner fetches it with a token for that alone
  (`repo_token`); the job never sees the token. Nobody starts a job for somebody else (`own_ask`): it would run by the
  other one's grants.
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
from typing import Any, Literal, cast

from fastapi import Query, Request
from pydantic import Field, model_validator

from . import api_routing, blobs as B, bot_settings, cloud_machines as CM, cloud_machines_bases as bases
from . import cloud_machines_cluster as cluster
from . import compute_pool, hubdb_pools as pools, outbound_lane, performance, pool_scheduler
from . import runner_online, start_places
from . import task_privacy as privacy
from .api_answers.compute_jobs import ComputeJob, ComputeJobList, ComputeOutput
from .api_contract import api_v2
from .deps import Injected
from .models import Contract, Empty
from .store import H, Problem, readiness_document

CAPABILITY = "compute_jobs_v1"
PLAIN = "compute_jobs_v2"  # a job without Docker is kept in the computer's memory slice and cannot reach Docker
FILES_MAX = 10_000_000  # one tar.gz in or out; larger data moves by the command's own links
BODY = api_routing.BodyLimit(14_000_000, roles=("bot", "human", "owner"))
REPORT = api_routing.BodyLimit(14_000_000, roles=("runner",))
OPEN_PER_ACTOR = 20
RUNNING_PER_ACTOR = 3
DOCKER_PER_ACTOR = 1
JOBS_PER_COMPUTER = 4
CPU_PER_JOB = 20
CPU_SEEN_SECONDS = 60  # a reading taken sooner after a job came does not show its work yet
DISK_MAX = 2000
AFTER_TURN = "It moves when none of your turns is running"
QUEUE_HOURS = 24
STUCK_SECONDS = 15 * 60
BOOT_SECONDS = 10 * 60  # a machine woken less than this ago and not heard from yet is on its way
SEEN_MEMORY = 0.9  # of a size's memory; its computer reports a little less than the size says
# What Docker's containers may use together on a Tico machine (runner_support/cloud_machine.py DOCKER_SHARE), and what
# that leaves turns and jobs (runner-rs/src/turn_limits.rs `work_slice`).
DOCKER_SHARE = 0.28
WORK_SHARE = 0.9 - DOCKER_SHARE
FRESH_DISK = 0.7  # of a new Tico machine's disk; the rest is its system, checkouts and what must stay free
UNKNOWN = "unknown outcome — inspect before retrying"
OVER_DISK = "used more disk than it asked for; ask for more with --disk"
WENT_AWAY = "Its computer went away"
OWN_TURN = "Waiting for one of your running jobs to end"
NO_DOCKER = "No computer of this Pool runs Docker jobs: none keeps Docker under a memory limit of its own"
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
# When each assignment, (job, assigned_at), was last heard of here, or first looked for. Only this server's memory: after
# a restart each one has GONE_SECONDS again.
heard: dict[tuple[str, str], float] = {}


def _now() -> float:
    return time.time()


class ComputeRun(Contract):
    command: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    about: str = Field("", max_length=500)
    name: str = Field("", max_length=80)
    memory_gb: float = Field(2, ge=0.25, le=512)
    disk_gb: float = Field(5, ge=0, le=DISK_MAX)
    hours: float = Field(1, gt=0, le=24)
    docker: bool = False
    restartable: bool = False
    repo: str | None = Field(None, max_length=200, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    ref: str | None = Field(None, pattern=r"^[0-9a-f]{40}$")
    pool: str | None = Field(None, max_length=100)
    files_base64: str = Field("", max_length=13_400_000)

    @model_validator(mode="after")
    def _repo_at_a_commit(self):
        if bool(self.repo) != bool(self.ref):
            raise ValueError("Give both a repository and the full commit to fetch, or neither")
        return self


class ComputeMove(Contract):
    about: str = Field("", max_length=500)
    memory_gb: float = Field(2, ge=0.25, le=512)
    disk_gb: float = Field(5, ge=0, le=DISK_MAX)
    docker: bool = False


class ComputeReport(Contract):
    state: str = Field(pattern="^(running|done|failed|stopped)$")
    assigned_at: str | None = Field(None, max_length=40)  # None from a runner of before it
    failure_kind: Literal["disk_quota", "host_disk_pressure", "runner_restart"] | None = None
    starting: bool = False
    exit_code: int | None = None
    reason: str = Field("", max_length=300)
    log: str = Field("", max_length=16_384)
    output_base64: str = Field("", max_length=13_400_000)


class ComputeFetch(Contract):
    assigned_at: str = Field(max_length=40)


def view(row, *, log=True):
    out = {k: row[k] for k in ("id", "name", "about", "command", "state", "reason", "memory_gb", "disk_gb", "hours")}
    out |= {k: row[k] for k in ("starts", "exit_code", "created_at", "started_at", "ended_at")}
    return {
        **out,
        "docker": bool(row["docker"]),
        "restartable": bool(row["restartable"]),
        "repo": row["repo"],
        "ref": row["ref"],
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


def own_ask(who):
    """Refuse a call an agent makes in a person's name: the person's Pools and repositories are not the agent's."""
    if (who.task_actor and who.task_actor != who.actor) or (who.role != "bot" and who.attempt_id):
        raise Problem("forbidden", "An agent runs jobs as itself, never for the person it is working for", 403)


def shares_user(c, bot):
    """Refuse an agent whose turns are kept apart from the others: a job as the shared bot user reaches more."""
    from clients import harness_manifests

    from . import gateway_connection

    config = bot_settings.read(c, bot)
    if harness_manifests.of(config).get("isolated_user") or gateway_connection.is_tico(config.get("model")):
        raise Problem("forbidden", "This agent's runs are kept apart from the others, so it cannot run jobs", 403)


def pool_for(c, deps, who, asked):
    """The Pool a job may use: an agent's own, or for an admin the one they name."""
    if who.role != "bot":
        return pools.find(c, asked or "default")
    bot = who.actor.removeprefix("bot:")
    shares_user(c, bot)
    own = c.execute("SELECT pool_id FROM bot_pools WHERE bot=?", (bot,)).fetchone()
    if not own:
        raise Problem("conflict", "This agent is not in a Pool; an admin can place it in one", 409)
    found = pools.find(c, own["pool_id"])
    if asked and asked not in (found["id"], found["slug"]):
        raise Problem("forbidden", "An agent runs jobs only on its own Pool", 403)
    return found


def takes_docker(m):
    """Whether this computer takes Docker jobs: its runner says so. One too old to say is taken at its Docker's word on a
    Tico machine, whose Docker serves this company alone; on any other computer it is not."""
    says = (m.get("doc") or {}).get("compute") or {}
    return pool_scheduler.docker(m) and (says.get("docker") is True if says else bool(m["tier"]))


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
    held, promised = {}, {}
    for r in c.execute("SELECT runner_id,memory_gb,disk_gb,docker,assigned_at FROM compute_jobs WHERE state='running'"):
        held.setdefault(r["runner_id"], []).append(r)
    for r in c.execute(
        """SELECT woke,memory_gb,disk_gb,docker,moves FROM compute_jobs
        WHERE pool_id=? AND state='queued' AND woke IS NOT NULL""",
        (pid,),
    ):
        promised.setdefault(r["woke"], []).append(r)
    out = []
    for m in members:
        sample = load[m["id"]]["latest_sample"] or {}
        # A busy computer reports late, so a reading counts for as long as one of its disk does.
        if sample and at - sample["at"] > performance.DISK_FRESH_S:
            sample = {}
        if m["asleep"]:
            sample = {"mem_total": memory_of(size_of(CM.machine_sizes(c, m["cloud"]), m["cloud"]["size"]))}
        jobs = (promised.get(m["key"]) if m["asleep"] else held.get(m["id"])) or []
        commands = [j for j in jobs if not (m["asleep"] and j["moves"])]
        unseen = (sample.get("at") or 0) - CPU_SEEN_SECONDS
        fresh = commands if m["asleep"] else [j for j in commands if CM.epoch(j["assigned_at"]) > unseen]
        says, speaks = (m.get("doc") or {}).get("compute") or {}, json.loads(m["capabilities"] or "[]")
        out.append(
            {
                "id": m["id"],
                "label": m["label"],
                "member": m,
                "asleep": m["asleep"],
                "starting": m["starting"],
                "runs_jobs": CAPABILITY in speaks,
                "plain": CAPABILITY in speaks and PLAIN in speaks,
                "fetches": bool(says),
                "closing": bool(says.get("closing")),
                "capped_docker": takes_docker(m),
                "docker_bytes": says.get("docker_bytes") or 0,
                "work_bytes": says.get("work_bytes") or 0,
                "jobs": len(commands),
                "docker_jobs": sum(bool(j["docker"]) for j in commands),
                "jobs_cpu": len(fresh) * CPU_PER_JOB,
                "disk": m["disk"],
                "disk_busy": start_places.disk_busy(m),
                "docker": pool_scheduler.docker(m),
                "cpu": sample.get("cpu_pct") or 0,
                "turns": 0
                if m["asleep"]
                else max(sample.get("running_turns") or 0, sum(start_places.held(c, m["id"]).values())),
                "total": sample.get("mem_total") or 0,
                "free": (sample.get("mem_total") or 0) - (sample.get("mem_used") or 0),
                "jobs_memory": sum(j["memory_gb"] for j in jobs) * GB,
                "jobs_disk": sum(j["disk_gb"] for j in jobs) * GB,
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


def unfit(m, job):
    """`refusal` for a command: also what it needs of the computer's runner, and what the jobs just given to it take
    before its next reading shows them."""
    if job["docker"] and not m["capped_docker"]:
        return "Docker"
    if job["repo"] and not m["fetches"]:
        return "a newer Tico version"
    if m["closing"] and not job["restartable"]:
        return "a restart to finish"
    if m["jobs"] >= JOBS_PER_COMPUTER:
        return "a free job place"
    if job["docker"] and m["docker_jobs"]:
        return "Docker"
    memory = job["memory_gb"] * GB
    if why := refusal(m, memory, job["disk_gb"] * GB):
        return why
    if job["docker"] and m["docker_bytes"] and memory > m["docker_bytes"]:
        return "memory"
    if m["work_bytes"] and (
        m["jobs_memory"] + memory > m["work_bytes"] / 2
        or m["jobs_memory"] + memory + m["turns"] * start_places.TURN_MEMORY > m["work_bytes"]
    ):
        return "memory"
    return "CPU" if m["cpu"] + m["jobs_cpu"] >= BUSY_CPU else ""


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
    seen, disk = memory_of(size), (size.get("disk_gb") or 0) * GB * FRESH_DISK
    # HQ says which sizes run Docker, so a Pool with no Base yet can have its first. One already up shows it too.
    docker = size.get("docker") is True or any(
        m["tier"] and takes_docker(m) for m in pool_scheduler.fleet(c, pool["id"], CM.now()).values()
    )
    # The limits `unfit` holds the new machine to once it reports them: a job over them would wait there as it does here.
    plain = seen * WORK_SHARE / 2 if docker else seen / 2
    most = {False: plain, True: min(plain, seen * DOCKER_SHARE) if docker else 0}
    fit = (j for j in jobs if j["memory_gb"] * GB <= most[bool(j["docker"])] and j["disk_gb"] * GB <= disk)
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
    values |= {"stuck_at": None, "filled": None, "short_at": None, "woke": None, "started_at": None, **more}
    c.execute(f"UPDATE compute_jobs SET {','.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), row["id"]))


def give_back(c):
    """Queue again the jobs of every computer that is gone, or that no longer runs jobs."""
    now = H.now()
    for row in c.execute(
        """SELECT * FROM compute_jobs WHERE state='running' AND runner_id NOT IN
        (SELECT id FROM runners_with_state WHERE last_seen_at>=? AND instr(capabilities,?))""",
        (H.shift(now, seconds=-GONE_SECONDS), f'"{CAPABILITY}"'),
    ).fetchall():
        lost(c, row)


def lost(c, row, *, destroyed=False):
    """Settle a job whose computer no longer speaks for it. Silence alone proves nothing about a command that may have
    begun, so only `destroyed`, the provider's word that the machine is gone, lets a restartable one run again."""
    if row["stopped_by"]:
        end(c, row, "stopped", "Stopped")
    elif row["started_at"] and not (destroyed and row["restartable"]):
        end(c, row, "failed", UNKNOWN)
    elif row["starts"] >= MAX_STARTS:
        end(c, row, "failed", WENT_AWAY)
    else:
        again(c, row, WENT_AWAY)


def machine_destroyed(c, runner_id):
    """The provider confirmed this computer's machine is gone, with everything that ran on it."""
    for row in c.execute("SELECT * FROM compute_jobs WHERE state='running' AND runner_id=?", (runner_id,)).fetchall():
        lost(c, row, destroyed=True)


def unreported(c, at):
    """Settle the jobs an online runner has said nothing of for GONE_SECONDS: it dropped them. Only a runner that lists
    what it runs (`readiness.compute`) can be told apart from one that has nothing to say."""
    running = c.execute(
        """SELECT j.*,r.readiness AS says FROM compute_jobs j JOIN runners_with_state r ON r.id=j.runner_id
        WHERE j.state='running'"""
    ).fetchall()
    for gone in set(heard) - {(row["id"], row["assigned_at"]) for row in running}:
        heard.pop(gone, None)
    for row in running:
        if not readiness_document(row["says"]).get("compute"):
            continue
        key = (row["id"], row["assigned_at"])
        if at - heard.setdefault(key, at) >= GONE_SECONDS:
            lost(c, row)
            heard.pop(key, None)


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
    if job["moves"]:
        return refusal(m, job["memory_gb"] * GB, job["disk_gb"] * GB, job["docker"])
    return unfit(m, job)


def runs(m, job, plain):
    """Whether this computer runs such a job at all; `plain`: some computer of the Pool keeps plain jobs apart, so they
    go to no other kind, not even while that one is full."""
    return bool(job["moves"] or (m["plain"] if plain and not job["docker"] else m["runs_jobs"]))


def rested(job, asleep, left, plain):
    """The paused or starting machine this job waits for, and whether it was already chosen. One woken for it before
    without taking it is not tried again."""
    tried = lambda m: CM.covers(m["member"]["cloud"]["wake_key"], want_key(job))
    if chosen := next(
        (m for m in asleep if m["member"]["key"] == job["woke"] and (m["starting"] or not tried(m))), None
    ):
        return chosen, True
    able = (m for m in asleep if runs(m, job, plain) and not tried(m) and not refused(m, job, left))
    return next(able, None), False


def booting(job, found):
    """The machine woken for this job so lately that it may take it yet, or None: it is starting, or it is up and its
    first reading is still due or shows a CPU busy with the start."""
    for m in found:
        cloud = m["member"]["cloud"]
        if m["member"]["key"] == job["woke"] and CM.covers(cloud["wake_key"], want_key(job)):
            return m if CM.now() - (cloud["woke_at"] or 0) < BOOT_SECONDS else None
    return None


def take(m, job):
    """Count what a computer was just given against its room, for the jobs looked at after this one."""
    m["jobs_memory"] += job["memory_gb"] * GB
    m["jobs_disk"] += job["disk_gb"] * GB
    m["free"] -= job["memory_gb"] * GB
    if not job["moves"]:
        m["jobs"] += 1
        m["docker_jobs"] += bool(job["docker"])
        m["jobs_cpu"] += CPU_PER_JOB


class Turns:
    """Whose waiting job is looked at next, and which actors run as many as they may. A job a machine was woken for
    counts as running: its place there is already promised."""

    def __init__(self, c, waiting):
        self.left = {}
        for job in waiting:
            self.left.setdefault(job["actor"], []).append(job)
        self.used = {
            r["actor"]: [r["jobs"], r["docker"]]
            for r in c.execute(
                """SELECT actor,count(*) AS jobs,coalesce(sum(docker),0) AS docker FROM compute_jobs
                WHERE moves=0 AND (state='running' OR state='queued' AND woke IS NOT NULL) GROUP BY actor"""
            )
        }

    def __iter__(self):
        while self.left:
            actor = min(self.left, key=lambda a: (self.running(a)[0], self.left[a][0]["created_at"]))
            job = self.left[actor].pop(0)
            if not self.left[actor]:
                del self.left[actor]
            yield job

    def running(self, actor):
        return self.used.setdefault(actor, [0, 0])

    def count(self, job, by=1):
        if not job["moves"]:
            used = self.running(job["actor"])
            used[0] += by
            used[1] += by * bool(job["docker"])

    def full(self, job):
        jobs, docker = self.running(job["actor"])
        return not job["moves"] and (jobs >= RUNNING_PER_ACTOR or bool(job["docker"]) and docker >= DOCKER_PER_ACTOR)


def place(c, pid, execution=None):
    """Give the Pool's waiting jobs a computer, in the order of `Turns`; a small one may pass a large one that finds no
    room. Moves are for the loop, which has `execution`: a job asked for or ended in between leaves them as they are."""
    now = H.now()
    for row in c.execute(
        "SELECT * FROM compute_jobs WHERE pool_id=? AND state='queued' AND queued_at<?",
        (pid, H.shift(now, seconds=-QUEUE_HOURS * 3600)),
    ).fetchall():
        end(c, row, "failed", f"It waited a day. {row['reason']}".strip())
    waiting = c.execute(
        "SELECT * FROM compute_jobs WHERE pool_id=? AND state='queued' ORDER BY created_at", (pid,)
    ).fetchall()
    waiting = [job for job in waiting if execution or not job["moves"]]
    if not waiting:
        return
    from . import events

    found = room(c, pid, CM.now())
    everywhere, asleep = [m for m in found if not m["asleep"]], [m for m in found if m["asleep"]]
    plain, capped = any(m["plain"] for m in found), any(m["capped_docker"] for m in found)
    turns = Turns(c, waiting)
    for job in turns:
        if job["woke"]:
            turns.count(job, -1)
        if turns.full(job):
            # Its own jobs hold it up, so it keeps no machine awake and is no reason to add one.
            c.execute(
                """UPDATE compute_jobs SET reason=?,woke=NULL,short_at=NULL
                WHERE id=? AND (reason<>? OR woke IS NOT NULL OR short_at IS NOT NULL)""",
                (OWN_TURN, job["id"], OWN_TURN),
            )
            continue
        computers = [m for m in everywhere if runs(m, job, plain)]
        # The computer whose disk just filled still shows the room it had, until its readings from before are too old.
        fresh = job["queued_at"] > H.shift(now, seconds=-performance.DISK_FRESH_S)
        left = job["filled"] if fresh else None
        short = {m["id"]: refused(m, job, left) for m in computers}
        fits = [m for m in computers if not short[m["id"]]]
        # A busy CPU passes, so it is no reason to wake or pay for another computer.
        lacks = not fits and "CPU" not in short.values()
        coming = None if fits else booting(job, found)
        # One that is up already is the machine this job woke: it needs no second one yet.
        rest, chosen = (
            rested(job, asleep, left, plain) if lacks and not (coming and not coming["asleep"]) else (None, False)
        )
        # An agent moves between turns, so a machine woken during one could have paused again by then.
        turning = bool(
            rest
            and job["moves"]
            and c.execute(
                "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') LIMIT 1", (job["bot"],)
            ).fetchone()
        )
        if rest and not turning:
            if not chosen:
                c.execute("UPDATE compute_jobs SET woke=? WHERE id=?", (rest["member"]["key"], job["id"]))
                take(rest, job)
            turns.count(job)
        elif coming:
            # Let go of now, the machine would stop before it can take the job, and is not woken for it again.
            turns.count(job)
        elif job["woke"] and not job["moves"]:
            # No machine holds a place for it any more. A move keeps its machine up until the agent's turn ends.
            c.execute("UPDATE compute_jobs SET woke=NULL WHERE id=?", (job["id"],))
        since = (job["short_at"] or now) if lacks and (chosen or not rest) else None
        if since != job["short_at"]:
            c.execute("UPDATE compute_jobs SET short_at=? WHERE id=?", (since, job["id"]))
        if turning:
            waits(c, job, AFTER_TURN, computers, only_turns(c, job["bot"]))
            continue
        if not fits:
            lacking = " or ".join(sorted(set(short.values())))
            why = f"Waiting for {lacking} on a computer" if short else "Waiting for a computer that can run jobs"
            if job["docker"] and not job["moves"] and not capped:
                why = NO_DOCKER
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
            """UPDATE compute_jobs SET state='running',runner_id=?,assigned_at=?,started_at=NULL,woke=NULL,reason=''
            WHERE id=?""",
            (best["id"], H.now(), job["id"]),
        )
        take(best, job)
        turns.count(job)
        events.tell_runners(c, "capacity", "SELECT ? AS rid", (best["id"],))


class Upkeep:
    """The loop that gives waiting jobs a computer, takes them back from one that is gone, and drops old ones."""

    def __init__(self, store, execution=None):
        self.store, self.execution = store, execution
        self.since = self.last = _now()

    def periodic(self):
        from . import loops

        return loops.Periodic("compute_jobs", self.one_pass, every=LOOK, on_error=self._failed)

    def _failed(self, exc):
        log.error("Compute jobs look failed", exc_info=exc)

    def one_pass(self, at=None):
        at = _now() if at is None else at
        if at - self.last > 4 * LOOK:  # this server slept: no computer could check in meanwhile
            self.since = at
            heard.clear()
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
            unreported(c, at)
            for row in c.execute("SELECT DISTINCT pool_id FROM compute_jobs WHERE state='queued'").fetchall():
                place(c, row["pool_id"], self.execution)
            forget(c)


def for_runner(c, runner_id, says=None, running=None):
    """The heartbeat's part: every job this computer should be running. Placing them is the loop's (`Upkeep`). `says` is
    its `readiness.compute`: a job that has not begun leaves a computer that would not start it now. `running`: the
    assignments it holds."""
    at, says, listed = _now(), says or {}, []
    for held in running or ():
        heard[held.id, held.assigned_at] = at
    held_here = c.execute(
        """SELECT id,stopped_by,started_at,assigned_at,docker,restartable,disk_gb,repo,ref FROM compute_jobs
        WHERE state='running' AND runner_id=?""",
        (runner_id,),
    ).fetchall()
    for r in held_here:
        waits_here = says and not r["started_at"] and not r["stopped_by"]
        if waits_here and says.get("closing") and not r["restartable"]:
            again(c, r, "Its computer is about to restart")
        elif waits_here and r["docker"] and not says.get("docker"):
            again(c, r, "Docker is closed to jobs on its computer")
        else:
            listed.append({"id": r["id"], "stop": bool(r["stopped_by"]), **terms(r)})
    return listed


def terms(row):
    """What a runner needs beside the command: which assignment this is, and what may be done with it."""
    out = {k: row[k] for k in ("assigned_at", "disk_gb", "repo", "ref")}
    return out | {k: bool(row[k]) for k in ("docker", "restartable")}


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
    from . import github_app

    who = request.state.identity
    own_ask(who)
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
        repo = (
            github_app.job_repo(c, request.app.state.github_app, deps, who, attempt, body.repo) if body.repo else None
        )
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
            "restartable": body.restartable,
            "repo": repo,
            "ref": body.ref,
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


def assigned(c, who, job_id, assigned_at=None):
    """The job, while it is this computer's. A runner that says which assignment it means gets no other one."""
    row = c.execute(
        "SELECT * FROM compute_jobs WHERE id=? AND runner_id=? AND state='running' AND assigned_at=coalesce(?,assigned_at)",
        (job_id, who.runner_id, assigned_at),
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
            **terms(row),
            "files_base64": content(request, c, row["input_blob"]),
        }


@router.post("/api/v2/runners/compute/{job}/repo-token")
@outbound_lane.on(outbound_lane.GITHUB)
def repo_token(request: Request, job: str, body: ComputeFetch, deps: Injected):
    """A short-lived token that reads the one repository of a job this computer holds, if the actor still may read it."""
    from . import github_app

    who, service = request.state.identity, request.app.state.github_app
    with deps.store.read_transaction() as c:
        request.app.state.execution.runner(c, who)
        row = assigned(c, who, job, body.assigned_at)
        if not row["repo"]:
            raise Problem("not_found", "This job fetches no repository", 404)
        asked_by = (
            deps.auth.identity_for_actor(c, row["actor"])
            if not row["bot"]
            else SimpleNamespace(role="bot", actor=row["actor"])
        )
        mine(deps, asked_by)
        if row["bot"]:
            if (H.bot(c, row["bot"]) or {}).get("state") != "active":
                raise Problem("forbidden", "The agent that asked for this job is paused or archived", 403)
            shares_user(c, row["bot"])
        repo = github_app.job_repo(c, service, deps, asked_by, row["attempt_id"], row["repo"])
    value, expires, _, cached, _ = cast(
        tuple, service.mint_reachable([repo], github_app.READ_PERMISSIONS, include_cache_status=True)
    )
    if not value:
        raise Problem("github_repo_not_accessible", f"GitHub does not let Tico read {repo}", 409)
    if not cached:
        with deps.store.transaction() as c:
            service.keep_tokens(c, [value])
            H.event(c, who.actor, "github.token", row["actor"], {"repository": repo, "purpose": "compute_job"})
    return {"token": value, "expires_at": expires, "repository": repo, "ref": row["ref"]}


def outcome(row, starts, state, reason, kind, runner_id):
    """How a job ends that its runner says ended: (state, reason, None), or (None, reason, what changes) to run it again.
    The runner has ended all the job left running, so a restartable one is free to start elsewhere."""
    if row["stopped_by"]:
        return "stopped", "Stopped", None  # a late exit 0 included: the person or agent already called it off
    if not kind:
        return state, reason, None
    more = row["restartable"] and starts < MAX_STARTS
    if kind == "disk_quota":
        if more and row["disk_gb"] < DISK_MAX:
            return None, reason, {"disk_gb": min(max(row["disk_gb"], 5) * 2, DISK_MAX), "filled": runner_id}
        return "failed", OVER_DISK, None
    if not row["restartable"]:
        return "failed", UNKNOWN, None
    if not more:
        return "failed", f"It was started {MAX_STARTS} times and never finished", None
    # The computer ran short, not the job, so it is no reason to pay for another machine (`wants_machine`).
    return None, reason, {"filled": runner_id, "added": 1} if kind == "host_disk_pressure" else {}


@router.post("/api/v2/runners/compute/{job}")
@api_routing.guarded(body_limit=REPORT)
def runner_report(request: Request, job: str, body: ComputeReport, deps: Injected):
    who = request.state.identity
    files = keep(request, unpacked(body.output_base64), "output.tar.gz") if body.output_base64 else None
    said = body.model_copy(update={"output_base64": files.digest if files else ""})

    def run(c):
        request.app.state.execution.runner(c, who)
        row = assigned(c, who, job, body.assigned_at)
        now, state, reason = H.now(), body.state, body.reason
        starts = row["starts"] + body.starting
        if state == "running" and body.starting:
            if row["started_at"] and not row["restartable"]:
                state, reason = "failed", UNKNOWN
            elif starts > MAX_STARTS:
                state, reason = "failed", "Its computer restarted too many times"
        heard[row["id"], row["assigned_at"]] = _now()
        c.execute(
            "UPDATE compute_jobs SET starts=?,started_at=coalesce(started_at,?),log=? WHERE id=?",
            (starts, now, body.log or row["log"], row["id"]),
        )
        ended = state != "running"
        if ended:
            state, reason, changed = outcome(row, starts, state, reason, body.failure_kind, who.runner_id)
            if state:
                output = registered(c, row["actor"], files)
                end(c, row, state, reason, exit_code=body.exit_code, output_blob=output)
            else:
                again(c, row, reason, **(changed or {}))
            place(c, row["pool_id"])
        return {"stop": ended or bool(row["stopped_by"])}

    return deps.mutate(request, said, run)
