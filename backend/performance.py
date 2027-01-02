"""Computer performance diagnostics (docs/computers.md#performance).

On for every computer unless its operator or an admin turns it off (Settings > Computers). While on, the heartbeat
reply says so and the runner posts a sample every 60 s (runner-rs/src/perf.rs): CPU, load, memory, swap, free disk
and the busiest process names. Numbers and process names only: never command lines, prompts or file contents. Which
turns ran at the time comes from this server's own attempts, not from the runner.

Samples land as one-minute points, kept 48 hours, then ten-minute points, kept 14 days. A computer that stays very
loaded for ten minutes (CPU or memory over 90%, swapping, or a nearly full disk) records an overload with what was
running. Health shows it, and starts act on it: a computer that is overloaded, has stopped reporting, or whose
memory is held (`runner_states.memory_hold`, set here) holds new starts (start_places.computer_hold), so the perf_
tables stay in the server's database beside the scheduling that reads them. Every person and bot may read a computer's
performance; the data stays on this server and reaches Tico only when a person attaches a window to a support ticket
(backend/diagnostics.py), redacted like the rest of the bundle.
"""

import json
import time
from typing import TYPE_CHECKING

import anyio.to_thread
from fastapi import Request

from . import api_routing
from . import models as M
from .deps import Injected
from .fast_json import answering_json
from .runs import state as run_state
from .store import H, Problem, SWEEP_BATCH

if TYPE_CHECKING:
    from .execution import Execution

MODES = ("on", "off")
MINUTE, TEN = 60, 600
MINUTE_HOURS = 48  # one-minute points, then ten-minute ones
KEEP_DAYS = 14
SAMPLE_S = 30  # legacy duration unit: a usage row's n covers n * 30 s
SUSTAINED = 10  # loaded minutes in a row that make an overload
CPU_HIGH, MEM_HIGH = 90.0, 90.0
CRITICAL_MEM = 95.0  # server-side deadman switch: 10 consecutive >=95% RAM minutes on Linux triggers auto-restart
CRITICAL_SUSTAINED = 10
AUTO_RESTART_COOLDOWN_S = 30 * 60
AUTO_RESTART_WINDOW_S = 3 * 3600
AUTO_RESTART_MAX = 3
SWAP_HIGH, SWAP_MEM = 50.0, 80.0  # swapping: half the swap in use while memory is already 80% used
DISK_LOW = 5.0  # percent free on the fullest volume
STALE_S = 15 * 60  # an overload whose computer stopped reporting ends where its samples did
RECENT_S = 24 * 3600  # Health shows an overload this long after it ended
MAX_HOURS = KEEP_DAYS * 24
REASON_WORDS = {"cpu": "CPU over 90%", "memory": "memory over 90%", "swap": "swapping", "disk": "disk nearly full"}

OFF = "Performance diagnostics are off for this computer. Turn them back on in Settings > Computers."


def listing(row):
    """The field a computer's row carries in the Operations and Computers listings."""
    keys = row.keys() if hasattr(row, "keys") else row
    mode = row["performance"] if "performance" in keys else "on"
    return {"performance": mode if mode in MODES else "on"}


def on(c, runner_id):
    row = c.execute("SELECT performance FROM runners WHERE id=? AND revoked_at IS NULL", (runner_id,)).fetchone()
    return bool(row) and row["performance"] == "on"


def may_see(who):
    """Every person and bot of the company: performance holds numbers and process names only."""
    return who.role in ("owner", "human", "bot")


def may_switch(auth, who, runner):
    """The off switch: the computer's operator or an admin, the same rule as its screen and restart."""
    from .screen import may_change

    return who.role in ("owner", "human") and may_change(auth, who, runner)


# ------------------------------------------------------------------------------------------------ ingest
def _merge(old_n, old, x):
    """A running mean over `old_n` earlier values plus `x`."""
    return x if old is None or old_n <= 0 else (old * old_n + x) / (old_n + 1)


def _volume(sample):
    """(free, total) of the fullest volume the sample names."""
    disks = [d for d in sample.disk if d.total_bytes > 0]
    if not disks:
        return None, None
    d = min(disks, key=lambda d: d.free_bytes / d.total_bytes)
    return d.free_bytes, d.total_bytes


def backfill_last_sampled(c):
    """A computer that sampled before its last-sample mark existed takes the time of its newest kept sample. Runs at
    every start; a mark already set is left as it is."""
    c.execute(
        "UPDATE runner_states SET last_sampled_at=(SELECT max(sampled_at) FROM runner_load_samples s "
        "WHERE s.runner_id=runner_states.runner_id) WHERE last_sampled_at IS NULL"
    )


def ingest(c, runner_id, samples, now=None):
    """Store a batch of samples; returns the number kept. A sample from more than a day away is dropped, and one
    ahead of the server's clock counts as now, so a computer's fast clock cannot hold back the minutes after it."""
    now = int(now or time.time())
    kept, minutes, readings = 0, [], []
    # A batch that was held back (the sampler keeps failed posts and sends them with the next) may carry readings
    # older than the newest one already stored; those cannot move the memory hold.
    stored = (
        c.execute("SELECT max(sampled_at) FROM runner_load_samples WHERE runner_id=?", (runner_id,)).fetchone()[0] or 0
    )
    replaced = c.execute("SELECT 1 FROM runners WHERE id=? AND replaces IS NOT NULL", (runner_id,)).fetchone()
    for s in sorted(samples, key=lambda s: s.at):
        at = min(int(s.at), now)
        if now - at > 86400:
            continue
        kept += 1
        if at >= stored:
            readings.append((at, _pct(s.mem_used, s.mem_total), s.mem_psi, s.io_psi))
        ts = at // MINUTE * MINUTE
        if not minutes or minutes[-1] != ts:
            minutes.append(ts)
        # The busy reading is CPU time actually used. Load average counts runnable and waiting threads, so a
        # box with many agent turns idling on I/O reads far above its cores while it still has room to start more.
        # A retry replaces its minute, never duplicates it; delayed older samples cannot replace a newer one.
        cpu_pct = round(s.cpu, 1)
        if (
            replaced
            and not c.execute(
                "SELECT 1 FROM runner_load_samples WHERE runner_id=? AND created_at=?", (runner_id, ts)
            ).fetchone()
        ):
            # This computer's first report for the minute: a reading already there was carried over from the computer
            # it replaced (`carry_over`), and its own reading wins, process usage too (raw minutes live 48 hours in
            # both tables, and only this computer's own reports write its load samples).
            for table in ("perf_points", "perf_usage"):
                c.execute(f"DELETE FROM {table} WHERE runner_id=? AND span=? AND created_at=?", (runner_id, MINUTE, ts))
        c.execute(
            "INSERT INTO runner_load_samples VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(runner_id,created_at) DO UPDATE SET "
            "sampled_at=excluded.sampled_at,cpu_pct=excluded.cpu_pct,mem_used=excluded.mem_used,"
            "mem_total=excluded.mem_total,swap_used=excluded.swap_used,swap_total=excluded.swap_total,"
            "running_turns=excluded.running_turns WHERE excluded.sampled_at>=runner_load_samples.sampled_at",
            (
                runner_id,
                ts,
                at,
                cpu_pct,
                s.mem_used,
                s.mem_total,
                s.load_swap_used if s.load_swap_used is not None else s.swap_used,
                s.load_swap_total if s.load_swap_total is not None else s.swap_total,
                s.active,
            ),
        )
        free, total = _volume(s)
        scope = "container_cpu" if s.scope == "container" and s.memory_scope == "host" else s.scope
        used = s.mem_used if s.mem_total else None
        load1 = s.load[0] if s.load else None
        row = c.execute(
            "SELECT * FROM perf_points WHERE runner_id=? AND span=? AND created_at=?", (runner_id, MINUTE, ts)
        ).fetchone()
        if row:
            n = row["n"]
            c.execute(
                "UPDATE perf_points SET n=?,scope=?,cpu=?,cpu_max=?,load1=?,mem_used=?,mem_max=?,mem_total=?,"
                "swap_used=?,swap_total=?,disk_free=?,disk_total=?,active=? WHERE runner_id=? AND span=? AND created_at=?",
                (
                    n + 1,
                    scope,
                    _merge(n, row["cpu"], s.cpu),
                    max(row["cpu_max"], s.cpu),
                    load1
                    if row["load1"] is None
                    else _merge(n, row["load1"], load1)
                    if load1 is not None
                    else row["load1"],
                    None if used is None else int(_merge(n, row["mem_used"], used)),
                    max(row["mem_max"] or 0, used or 0) or None,
                    s.mem_total or row["mem_total"],
                    s.swap_used if s.swap_total else row["swap_used"],
                    s.swap_total or row["swap_total"],
                    free
                    if free is not None and (row["disk_free"] is None or free < row["disk_free"])
                    else row["disk_free"],
                    total or row["disk_total"],
                    max(row["active"], s.active),
                    runner_id,
                    MINUTE,
                    ts,
                ),
            )
        else:
            c.execute(
                "INSERT INTO perf_points VALUES(?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    runner_id,
                    MINUTE,
                    ts,
                    scope,
                    s.cpu,
                    s.cpu,
                    load1,
                    used,
                    used,
                    s.mem_total or None,
                    s.swap_used if s.swap_total else None,
                    s.swap_total or None,
                    free,
                    total,
                    s.active,
                ),
            )
        for p in s.procs:
            _add_usage(
                c, runner_id, MINUTE, ts, "proc", p.name, "", "", s.interval_s // SAMPLE_S, p.cpu, p.cpu, p.mem, p.mem
            )
    if readings:
        # The readings in time order set the computer's memory hold bitmask (start_places.computer_hold):
        # bit 1 = memory at 85% or more (clears below 80%), bit 2 = Linux PSI memory pressure at 10% or more
        # (clears below 5%), bit 4 = a busy disk (start_places.disk_busy), which holds no start. Each latch updates
        # independently so memory and PSI hysteresis never cross-contaminate.
        held = (c.execute("SELECT memory_hold FROM runner_states WHERE runner_id=?", (runner_id,)).fetchone() or [0])[0]
        for _, mem, psi, io in readings:
            busy = io is not None and (io >= IO_BUSY_AT or (bool(held & 4) and io >= IO_BUSY_CLEAR))
            held = (held & 3) | (4 if busy else 0)
            if mem is None and psi is None:
                continue
            mem_held = (
                bool(held & 1) if mem is None else mem >= MEM_HOLD_AT or (bool(held & 1) and mem >= MEM_HOLD_CLEAR)
            )
            psi_held = False if psi is None else psi >= PSI_HOLD_AT or (bool(held & 2) and psi >= PSI_HOLD_CLEAR)
            held = (1 if mem_held else 0) | (2 if psi_held else 0) | (held & 4)
        c.execute(
            "INSERT INTO runner_states(runner_id,memory_hold,last_sampled_at) VALUES(?,?,?) "
            "ON CONFLICT(runner_id) DO UPDATE SET memory_hold=excluded.memory_hold,"
            "last_sampled_at=max(coalesce(runner_states.last_sampled_at,0),excluded.last_sampled_at)",
            (runner_id, held, max(at for at, *_ in readings)),
        )
    for ts in sorted(set(minutes)):  # each minute in turn: a backlog's calm minute ends an overload
        detect(c, runner_id, ts)
    if minutes:
        _check_critical_memory_restart(c, runner_id, max(minutes), now)
    c.execute("DELETE FROM runner_load_samples WHERE runner_id=? AND created_at<?", (runner_id, now - 48 * 3600))
    return kept


def _check_critical_memory_restart(c, runner_id, upto, now):
    """Server-side deadman switch for OOM-wedged Linux runners: if a computer stays at >=95% RAM for
    CRITICAL_SUSTAINED consecutive minutes (well past the runner's own 5m watchdog), interrupt its live attempts
    and request a restart, guarded by a per-computer cooldown and 3-per-3h circuit breaker."""
    runner = c.execute(
        "SELECT r.platform,r.restart_requested_at,r.turns_at_once,s.restart_since "
        "FROM runners r LEFT JOIN runner_states s ON s.runner_id=r.id "
        "WHERE r.id=? AND r.revoked_at IS NULL",
        (runner_id,),
    ).fetchone()
    if (
        not runner
        or runner["platform"] != "linux"
        or runner["restart_requested_at"]
        or runner["restart_since"]
        or runner["turns_at_once"] == 0
    ):
        return False
    points = c.execute(
        "SELECT created_at,mem_used,mem_total FROM perf_points "
        "WHERE runner_id=? AND span=? AND created_at<=? ORDER BY created_at DESC LIMIT ?",
        (runner_id, MINUTE, upto, CRITICAL_SUSTAINED),
    ).fetchall()
    if len(points) < CRITICAL_SUSTAINED:
        return False
    if points[0]["created_at"] - points[-1]["created_at"] > (CRITICAL_SUSTAINED - 1) * MINUTE:
        return False
    pcts = [_pct(p["mem_used"], p["mem_total"]) for p in points]
    if any(p is None or p < CRITICAL_MEM for p in pcts):
        return False
    window_iso = _iso(now - AUTO_RESTART_WINDOW_S)
    cooldown_iso = _iso(now - AUTO_RESTART_COOLDOWN_S)
    recent = c.execute(
        "SELECT created_at FROM events WHERE action='runner.auto_restart' AND target=? AND created_at>=? "
        "ORDER BY created_at DESC",
        (runner_id, window_iso),
    ).fetchall()
    if len(recent) >= AUTO_RESTART_MAX or any(r["created_at"] >= cooldown_iso for r in recent):
        return False
    from . import quarantine_stops

    now_iso = _iso(now)
    c.execute("UPDATE runners SET restart_requested_at=? WHERE id=?", (now_iso, runner_id))
    live = c.execute(
        "SELECT * FROM attempts WHERE runner_id=? AND state IN ('leased','running') AND lease_until>?",
        (runner_id, now_iso),
    ).fetchall()
    reason = "The computer was restarted automatically after sustained critical memory pressure"
    interrupted = sum(quarantine_stops.restart(c, row, reason) for row in live)
    H.event(
        c,
        "system",
        "runner.auto_restart",
        runner_id,
        {"reason": "critical_memory", "mem_pct": round(pcts[0], 1), "interrupted": interrupted},
    )
    return True


def _add_usage(c, runner_id, span, ts, kind, key, bot, harness, n, cpu, cpu_max, mem, mem_max):
    """Fold `n` samples averaging `cpu`/`mem` into a usage row."""
    old = c.execute(
        "SELECT n,cpu,cpu_max,mem,mem_max FROM perf_usage WHERE runner_id=? AND span=? AND created_at=? AND kind=? "
        "AND key=?",
        (runner_id, span, ts, kind, key),
    ).fetchone()
    if old:
        total = old["n"] + n
        c.execute(
            "UPDATE perf_usage SET n=?,cpu=?,cpu_max=?,mem=?,mem_max=?,bot=?,harness=? WHERE runner_id=? AND "
            "span=? AND created_at=? AND kind=? AND key=?",
            (
                total,
                (old["cpu"] * old["n"] + cpu * n) / total,
                max(old["cpu_max"], cpu_max),
                int((old["mem"] * old["n"] + mem * n) / total),
                max(old["mem_max"], mem_max),
                bot,
                harness,
                runner_id,
                span,
                ts,
                kind,
                key,
            ),
        )
    else:
        c.execute(
            "INSERT INTO perf_usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (runner_id, span, ts, kind, key, bot, harness, n, cpu, cpu_max, int(mem), int(mem_max)),
        )


# ------------------------------------------------------------------------------------------------ simple load
LOAD_FRESH_S = 120
MEM_HOLD_AT, MEM_HOLD_CLEAR = 85.0, 80.0  # new starts wait at this memory, and start again below the lower one
PSI_HOLD_AT, PSI_HOLD_CLEAR = 10.0, 5.0  # Linux PSI `some avg10` holds at 10% and clears below 5%
IO_BUSY_AT, IO_BUSY_CLEAR = 50.0, 25.0  # Linux PSI `full avg300`: the disk is what slows this computer


def load_status(c, runner_id, now=None, *, include_memory=True):
    """Numbers only, readable by every company bot. Six consecutive readings span five full minutes.

    A missing minute, a calm reading, a stale sample or diagnostics being off clears the current flag.
    """
    return load_statuses(c, [runner_id], now, include_memory=include_memory)[runner_id]


def load_statuses(c, runner_ids, now=None, *, include_memory=True):
    """`load_status` for many computers: one read of their modes, one of their newest readings."""
    now = int(time.time() if now is None else now)
    ids = sorted(set(runner_ids))
    out = {rid: {"latest_sample": None, "overloaded": False} for rid in ids}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    modes = {
        r["id"]: r["performance"]
        for r in c.execute(f"SELECT id,performance FROM runners WHERE id IN ({marks}) AND revoked_at IS NULL", ids)
    }
    on_ids = [rid for rid in ids if modes.get(rid) == "on"]
    if on_ids:
        points = _newest_samples(c, on_ids, now - 48 * 3600)
        for rid in on_ids:
            out[rid] = _load_from(points[rid], now, include_memory=include_memory)
    return out


DISK_FRESH_S = 10 * 60
LATEST_DISKS_SQL = (
    "SELECT p.runner_id,p.disk_free,p.disk_total,p.created_at FROM json_each(?1) k CROSS JOIN perf_points p "
    "ON p.runner_id=k.value AND p.span=?2 AND p.created_at=(SELECT n.created_at FROM perf_points n "
    "WHERE n.runner_id=k.value AND n.span=?2 AND n.created_at>=?3 AND n.disk_total>0 "
    "ORDER BY n.created_at DESC LIMIT 1)"
)


def latest_disks(c, runner_ids, now=None, within=DISK_FRESH_S):
    """{runner_id: {free_bytes, total_bytes, at}}: each computer's fullest volume in its newest one-minute point of the
    last `within` seconds, for those that have one. The readiness report's disk is sent again only when something
    else in it changes (runner.rs VOLATILE), so it can be hours old; these points come every minute. One statement
    however many computers, with one seek for each on (runner_id, span, created_at)."""
    now = int(time.time() if now is None else now)
    return {
        row["runner_id"]: {
            "free_bytes": row["disk_free"],
            "total_bytes": row["disk_total"],
            "at": row["created_at"],
        }
        for row in c.execute(LATEST_DISKS_SQL, (json.dumps(sorted(set(runner_ids))), MINUTE, now - within))
        if row["disk_free"] is not None
    }


def _newest_samples(c, runner_ids, since):
    """The six newest readings of each computer since `since`, newest first. One statement per 200 computers, each
    part a seek to its own (runner_id, ts) key: a computer's 48 hours of minutes are never read to find its six."""
    out = {rid: [] for rid in runner_ids}
    for start in range(0, len(runner_ids), 200):
        part = runner_ids[start : start + 200]
        sql = " UNION ALL ".join(
            "SELECT * FROM (SELECT * FROM runner_load_samples WHERE runner_id=? AND created_at>=? "
            "ORDER BY created_at DESC LIMIT 6)"
            for _ in part
        )
        for row in c.execute(sql, [v for rid in part for v in (rid, since)]):
            out[row["runner_id"]].append(row)
    return out


def _load_from(points, now, *, include_memory=True):
    if not points:
        return {"latest_sample": None, "overloaded": False}
    p = points[0]
    fresh = now - p["sampled_at"] <= LOAD_FRESH_S
    latest = {
        "at": p["sampled_at"],
        "cpu_pct": p["cpu_pct"],
        "mem_pct": _pct(p["mem_used"], p["mem_total"]),
        "mem_used": p["mem_used"],
        "mem_total": p["mem_total"],
        "swap_used": p["swap_used"],
        "swap_total": p["swap_total"],
        "running_turns": p["running_turns"],
        "stale": not fresh,
    }
    loaded = lambda x: (x["cpu_pct"] or 0) > 90 or (include_memory and (_pct(x["mem_used"], x["mem_total"]) or 0) > 90)
    overloaded = (
        fresh
        and len(points) == 6
        and all(points[i]["created_at"] - points[i + 1]["created_at"] == 60 for i in range(5))
        and points[0]["sampled_at"] - points[-1]["sampled_at"] >= 300
        and all(loaded(x) for x in points)
    )
    return {"latest_sample": latest, "overloaded": bool(overloaded)}


def stamp_attempt(c, attempt_id, runner_id, phase, snapshot=None):
    """Fresh runner readings when available; older runners use the latest sample, with its original timestamp.

    An absent or stale sample stays unknown. Snapshot history outlives the 48-hour rolling sample window.
    """
    if snapshot is not None:
        value = snapshot.model_dump() if on(c, runner_id) else None
    else:
        latest = load_status(c, runner_id)["latest_sample"]
        value = (
            {k: latest[k] for k in ("at", "cpu_pct", "mem_pct", "running_turns")}
            if latest and not latest["stale"]
            else None
        )
    column = {"start": "at_start", "end": "at_end"}[phase]
    if value is None:
        # Only the leased-to-running transition stamps a start. An end can replace an earlier reading.
        if phase == "end":
            c.execute("UPDATE attempt_load_snapshots SET at_end=NULL WHERE attempt_id=?", (attempt_id,))
        return
    c.execute(
        f"INSERT INTO attempt_load_snapshots(attempt_id,{column}) VALUES(?,?) "
        f"ON CONFLICT(attempt_id) DO UPDATE SET {column}=excluded.{column}",
        (attempt_id, json.dumps(value)),
    )


def attempt_snapshots(c, attempt_id):
    from .read_cache import one

    row = one(c, "SELECT at_start,at_end FROM attempt_load_snapshots WHERE attempt_id=?", (attempt_id,))
    return {
        "load_start": json.loads(row["at_start"]) if row and row["at_start"] else None,
        "load_end": json.loads(row["at_end"]) if row and row["at_end"] else None,
    }


class ServerClock:
    """The server's part of one completion's timings: how long its rule check took and when its request arrived (epoch
    seconds). `noted` says the completion wrote them with the run's result, so nothing is left for `note_timings`."""

    __slots__ = ("arrived", "noted", "rule_check_ms")

    def __init__(self, rule_check_ms, arrived):
        self.rule_check_ms, self.arrived, self.noted = rule_check_ms, arrived, False


def server_timings(timings, claimed_at, sent_at, rule_check_ms, arrived):
    """The runner's `timings` (models.RunTimings, a dict) with the server's part added: the person's message to the
    claim (`send_to_claim_ms`, both on this server's clock), the claim to the result's arrival (`received_ms`, the
    runner's clock against this one's) and the completion's org rule check (`rule_check_ms`)."""
    out = {**timings, "rule_check_ms": rule_check_ms}
    claimed, sent = H.parse_ts(claimed_at), H.parse_ts(sent_at)
    if claimed and sent:
        out["send_to_claim_ms"] = max(0, round((claimed - sent).total_seconds() * 1000))
    if isinstance(out.get("claimed_at"), (int, float)):
        out["received_ms"] = round((arrived - out["claimed_at"]) * 1000)
    return out


def completed_timings(c, clock, timings, row, msg):
    """`timings` as a completion stores them with its result, `clock`'s part added (`server_timings`), read from the
    attempt `row` and the message `msg` its job names. An attempt that names another message was sent by that one."""
    sent_at = msg["created_at"]
    if row["message_id"] not in (None, msg["id"]):
        named = c.execute("SELECT created_at FROM messages WHERE id=?", (row["message_id"],)).fetchone()
        sent_at = named["created_at"] if named else None
    clock.noted = True
    return server_timings(timings, row["created_at"], sent_at, clock.rule_check_ms, clock.arrived)


def note_timings(c, attempt_id, rule_check_ms, arrived):
    """Add the server's part (`server_timings`) to the timings a run's stored result already has: for a completion that
    ended without writing them itself (a late result filed on its run)."""
    row = c.execute(
        "SELECT a.result,a.created_at,m.created_at AS sent_at FROM attempts a LEFT JOIN jobs j ON j.id=a.job_id "
        "LEFT JOIN messages m ON m.id=coalesce(a.message_id,j.message_id) WHERE a.id=?",
        (attempt_id,),
    ).fetchone()
    try:
        timings = json.loads(row["result"] or "{}").get("timings") if row else None
    except (ValueError, TypeError, AttributeError):
        timings = None
    if not isinstance(timings, dict):
        return
    timings = server_timings(timings, row["created_at"], row["sent_at"], rule_check_ms, arrived)
    c.execute(
        "UPDATE attempts SET result=json_set(result,'$.timings',json(?)) WHERE id=?", (json.dumps(timings), attempt_id)
    )


def run_timings(result):
    """A run's `timings` from its attempt's result: what the runner and the completion recorded, or None."""
    try:
        timings = json.loads(result or "{}").get("timings")
    except (ValueError, TypeError, AttributeError):
        return None
    return timings if isinstance(timings, dict) else None


# ------------------------------------------------------------------------------------------------ overloads
def reasons(point):
    """What made a point very loaded: any of cpu, memory, swap, disk."""
    out = []
    if point["cpu"] >= CPU_HIGH:
        out.append("cpu")
    mem = _pct(point["mem_used"], point["mem_total"])
    if mem is not None and mem >= MEM_HIGH:
        out.append("memory")
    swap = _pct(point["swap_used"], point["swap_total"])
    if swap is not None and swap >= SWAP_HIGH and (mem or 0) >= SWAP_MEM:
        out.append("swap")
    if (
        point["disk_total"]
        and point["disk_free"] is not None
        and 100 * point["disk_free"] / point["disk_total"] < DISK_LOW
    ):
        out.append("disk")
    return out


def _pct(used, total):
    return 100.0 * used / total if used is not None and total else None


def detect(c, runner_id, upto):
    """Judge the minute at `upto`: open an overload after SUSTAINED loaded minutes in a row; extend it while they
    last; end it on the first minute that is not. The newest minute may still be filling, so it is judged as it stands."""
    points = c.execute(
        "SELECT * FROM perf_points WHERE runner_id=? AND span=? AND created_at<=? ORDER BY created_at DESC LIMIT ?",
        (runner_id, MINUTE, upto, SUSTAINED),
    ).fetchall()
    if not points:
        return
    latest = points[0]
    newest = c.execute(
        "SELECT * FROM perf_overloads WHERE runner_id=? ORDER BY id DESC LIMIT 1", (runner_id,)
    ).fetchone()
    # A late minute from before what the newest overload already covers changes nothing.
    if newest and latest["created_at"] < (newest["last_seen_at"] if newest["ended_at"] is None else newest["ended_at"]):
        return
    loaded = reasons(latest)
    # The minute that ended it can fill in later (its samples split across posts): loaded after all, it carries on.
    # Not one carried over from a computer this one replaced: that one ended where the old computer stopped.
    if newest and latest["created_at"] == newest["ended_at"] and not newest["carried_from"]:
        if not loaded:
            return
        c.execute("UPDATE perf_overloads SET ended_at=NULL WHERE id=?", (newest["id"],))
        newest = dict(newest) | {"ended_at": None}
    open_ = newest if newest and newest["ended_at"] is None else None
    if open_:
        if loaded:
            why = sorted(set(json.loads(open_["reasons"])) | set(loaded))
            _update(c, open_["id"], runner_id, open_["started_at"], latest["created_at"], why)
        elif latest["created_at"] > open_["last_seen_at"]:
            c.execute("UPDATE perf_overloads SET ended_at=? WHERE id=?", (latest["created_at"], open_["id"]))
        return
    if len(points) < SUSTAINED or points[0]["created_at"] - points[-1]["created_at"] > (SUSTAINED - 1) * MINUTE:
        return
    if newest and points[-1]["created_at"] < newest["ended_at"]:
        return  # a new overload starts where the last one ended, never inside it
    all_reasons = [reasons(p) for p in points]
    if all(all_reasons):
        started = points[-1]["created_at"]
        cur = c.execute(
            "INSERT INTO perf_overloads(runner_id,started_at,last_seen_at,reasons,cpu_max,mem_max) VALUES(?,?,?,?,0,0)",
            (runner_id, started, latest["created_at"], "[]"),
        )
        _update(
            c, cur.lastrowid, runner_id, started, latest["created_at"], sorted({r for rs in all_reasons for r in rs})
        )
        H.event(c, "system", "runner.overloaded", runner_id, {"reasons": sorted({r for rs in all_reasons for r in rs})})


def _update(c, oid, runner_id, started, last, why):
    """An overload's peaks and what ran during it."""
    peak = c.execute(
        "SELECT max(cpu_max),max(100.0*mem_max/mem_total),max(active) FROM perf_points WHERE runner_id=? "
        "AND span=? AND created_at>=? AND created_at<=?",
        (runner_id, MINUTE, started, last),
    ).fetchone()
    seen = c.execute("SELECT bots FROM perf_overloads WHERE id=?", (oid,)).fetchone()
    bots = with_limits(c, runner_id, started, last + MINUTE, json.loads(seen[0]) if seen else [])
    procs = c.execute(
        "SELECT key name,sum(cpu*n)/sum(n) cpu,max(mem_max) mem FROM perf_usage WHERE runner_id=? AND "
        "span=? AND created_at>=? AND created_at<=? AND kind='proc' GROUP BY key ORDER BY cpu DESC LIMIT 6",
        (runner_id, MINUTE, started, last),
    ).fetchall()
    c.execute(
        "UPDATE perf_overloads SET last_seen_at=?,reasons=?,cpu_max=?,mem_max=?,runs_max=?,bots=?,procs=? WHERE id=?",
        (
            last,
            json.dumps(why),
            round(peak[0] or 0, 1),
            round(peak[1] or 0, 1),
            peak[2] or 0,
            json.dumps(bots),
            json.dumps([{"name": p["name"], "cpu": round(p["cpu"], 1), "mem": p["mem"]} for p in procs]),
            oid,
        ),
    )


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".000000Z"  # sorts with H.now() stamps


def _runs(c, runner_id, start, end, limit=500, person=False):
    """The turns this computer ran that overlap [start, end), oldest first: this server's own record. A busy window
    keeps its newest `limit`. `runner_id` may be a list: the computer and the ones it replaced (`earlier`). `person`
    adds whether each turn answered a person (start_places.from_person), two primary-key reads a turn."""
    # A leased turn counts from its lease: the runner reports `started_at` once its harness is up. Only the turns still
    # open or finished since `start` are read (attempts_runner_finished, two index ranges): an open overload runs this
    # under the write lock on every post, and visiting each turn the computer ever ran held that lock ~100 s on a slow
    # disk (Dev 249).
    ids = [runner_id] if isinstance(runner_id, str) else list(runner_id)
    marks = ",".join("?" * len(ids))
    return c.execute(
        "SELECT a.id,a.bot_id,coalesce(a.started_at,a.created_at) started_at,a.finished_at,a.state,a.usage_model AS model"
        + (
            ",EXISTS(SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=a.job_id "
            f"AND {H.in_person_name_sql()}) person "
            if person
            else " "
        )
        + f"FROM attempts a WHERE a.rowid IN (SELECT rowid FROM attempts WHERE runner_id IN ({marks}) "
        f"AND finished_at>=? UNION ALL SELECT rowid FROM attempts WHERE runner_id IN ({marks}) AND finished_at IS NULL) "
        "AND coalesce(a.started_at,a.created_at)<? ORDER BY coalesce(a.started_at,a.created_at) DESC LIMIT ?",
        (*ids, _iso(start), *ids, _iso(end), limit),
    ).fetchall()[::-1]


def ran(c, runner_id, start, end):
    """Who ran during [start, end): each bot and model with its number of turns, most turns first."""
    counts = {}
    for r in _runs(c, runner_id, start, end):
        key = (r["bot_id"].removeprefix("bot:"), r["model"] or "")
        counts[key] = counts.get(key, 0) + 1
    return [{"bot": b, "model": m, "runs": n} for (b, m), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def at_once(c, runner_id, start, end, since=None, lane=False):
    """Who ran during [start, end): each bot once, with the most of its turns that ran at the same moment, most first.
    `ran` counts every turn of the window and splits a bot by model (a turn still running has none yet), so a bot
    limited to 3 turns at once read "x4, x4". With `since` ({bot: stamp}), only those bots are read, counting only
    their turns that started at or after their stamp. `lane` counts each moment past the bot's person lane: one turn
    fewer while exactly one of its turns then answers a person (start_places.allowed_turns), what its limit is held to."""
    from .start_places import PERSON_LANE

    edges = {}
    lo = _iso(start)
    for r in _runs(c, runner_id, start, end, person=lane):
        name = r["bot_id"].removeprefix("bot:")
        if since is not None and (name not in since or r["started_at"] < since[name]):
            continue
        # `_runs` reads finished_at>=start: a turn that ended exactly at the start ran before the window, not in it.
        if r["finished_at"] and r["finished_at"] <= lo:
            continue
        bot = edges.setdefault(name, [])
        person = int(bool(lane and r["person"]))
        bot.append((max(r["started_at"], lo), 1, person))
        # A turn with no end runs to the window's end, even a lease that lapsed and is not yet swept, which
        # start_places.bot_held no longer counts: the alert may read one turn high for a sweep interval at most.
        if r["finished_at"]:
            bot.append((r["finished_at"], -1, -person))
    peaks = {}
    for bot, marks in edges.items():
        now = persons = peak = 0
        # An end (-1) sorts before a start at the same instant: never side by side.
        for _, step, person in sorted(marks):
            now += step
            persons += person
            peak = max(peak, now - (PERSON_LANE if persons == 1 else 0))
        peaks[bot] = peak
    return [{"bot": b, "runs": n} for b, n in sorted(peaks.items(), key=lambda kv: (-kv[1], kv[0]))]


def with_limits(c, runner_id, start, end, seen=()):
    """The overload's busiest bots (`at_once`, eight at most), each with its "Turns at once" as `limit` when it has one,
    and `over` when it broke that limit past its person lane. Only the bot's turns that started after its settings last
    changed count towards `over`: a turn started before a limit was set or lowered started under no limit or a higher
    one. The settings' last change stands in for when the limit was set, so a later, unrelated change can hide a
    breach, but none is ever invented. `seen` is the overload's rows so far: a bot once found over keeps that limit and `over`, so
    raising the limit while the overload is open does not erase the breach."""
    from . import bot_settings as BS
    from .start_places import bot_limit

    bots = at_once(c, runner_id, start, end)[:8]
    kept = {b["bot"]: b for b in seen if b.get("over")}
    limits, since = {}, {}
    for b in bots:
        if b["bot"] in kept:
            continue
        row = c.execute(
            f"SELECT {BS.CONFIG} AS config, s.updated_at FROM bot_config bc {BS.JOIN} WHERE bc.bot=?", (b["bot"],)
        ).fetchone()
        limit = bot_limit(H._json(row["config"], {}) if row else {})
        if limit is not None:
            limits[b["bot"]] = limit
            since[b["bot"]] = row["updated_at"] or ""
    under = {r["bot"]: r["runs"] for r in at_once(c, runner_id, start, end, since, lane=True)} if since else {}
    out = []
    for b in bots:
        if b["bot"] in kept:
            out.append(b | {"limit": kept[b["bot"]]["limit"], "over": True})
        elif b["bot"] in limits:
            limit = limits[b["bot"]]
            out.append(b | {"limit": limit, "over": True} if under.get(b["bot"], 0) > limit else b | {"limit": limit})
        else:
            out.append(b)
    return out


# Processes a cloud machine's host runs for itself, never a bot's work: grouped as one "machine services" row after the
# bots' processes, so the alert leads with what the bots ran. ariana-fswatch watches the disk for the host's snapshots
# (root runs it from three system units under the one process name). Another host service is one more entry: its
# executable's name, as a sample carries it (runner-rs/src/perf.rs clean_name), and what it does in a few words.
MACHINE_SERVICES = {"ariana-fswatch": "disk snapshots"}


def grouped_procs(procs):
    """An overload's busiest processes, the bots' work first in CPU order, then the machine's own services as one row."""
    work = [p for p in procs if p["name"] not in MACHINE_SERVICES]
    services = [p for p in procs if p["name"] in MACHINE_SERVICES]
    if not services:
        return work
    what = ", ".join(sorted({MACHINE_SERVICES[p["name"]] for p in services}))
    return work + [
        {
            "name": f"machine services ({what})",
            "cpu": round(sum(p.get("cpu") or 0 for p in services), 1),
            "mem": max(p.get("mem") or 0 for p in services),
            "service": True,
        }
    ]


def proc_names(procs, top=3):
    """The names the alert gives: the busiest `top` of the bots' processes, then the machine services row if any."""
    return [p["name"] for p in procs if not p.get("service")][:top] + [p["name"] for p in procs if p.get("service")]


def overload_view(row):
    return {
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "last_seen_at": row["last_seen_at"],
        "minutes": ((row["ended_at"] or row["last_seen_at"] + MINUTE) - row["started_at"]) // MINUTE,
        "reasons": json.loads(row["reasons"]),
        "cpu_max": row["cpu_max"],
        "mem_max": row["mem_max"],
        "runs_max": row["runs_max"],
        # `over`: the bot ran more turns at once than its limit, counting only turns started under that limit.
        "bots": json.loads(row["bots"]),
        "procs": grouped_procs(json.loads(row["procs"])),
    }


def recent_overload(c, runner_id, within=RECENT_S, now=None):
    """The newest overload still open, or ended within `within` seconds; None otherwise."""
    return recent_overloads(c, [runner_id], within, now)[runner_id]


def recent_overloads(c, runner_ids, within=RECENT_S, now=None):
    """`recent_overload` for many computers, in one statement."""
    now = int(now or time.time())
    ids = sorted(set(runner_ids))
    out = {rid: None for rid in ids}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    for row in c.execute(
        f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY runner_id ORDER BY id DESC) AS n "
        f"FROM perf_overloads WHERE runner_id IN ({marks}) AND (ended_at IS NULL OR ended_at>=?)) WHERE n=1",
        (*ids, now - within),
    ):
        out[row["runner_id"]] = overload_view(row)
    return out


def _over(b):
    return b.get("limit") is not None and bool(b.get("over"))


def _who_ran(bots, label=lambda b: b):
    """ "Reviewer 1 x4 (limit 3, over), Builder x2": each bot's turns at once, beside its own limit when it has one."""
    names = []
    for b in bots[:3]:
        what = label(b["bot"])
        runs, limit = b.get("runs", 1), b.get("limit")
        if runs > 1 or limit is not None:
            what += f" x{runs}"
        if limit is not None:
            what += f" (limit {limit}, over)" if _over(b) else f" (limit {limit})"
        names.append(what)
    return ", ".join(names)


def describe(o, label=lambda b: b):
    """One line: when, why and what ran."""
    why = " and ".join(REASON_WORDS.get(r, r) for r in o["reasons"]) or "very loaded"
    words = f"{why} for {o['minutes']} minutes" + ("" if o["ended_at"] else ", still going")
    ran = _who_ran(o["bots"], label)
    if ran:
        words += f"; running: {ran}"
    if o["procs"]:
        words += "; busiest processes: " + ", ".join(proc_names(o["procs"]))
    return words


def summary(overloads, days, label=lambda b: b):
    """'Overloaded 6 times in the last 7 days (CPU over 90%); each time 3 or more runs were active, ...'."""
    window = f"the last {days} day{'s' if days != 1 else ''}" if days >= 1 else "this window"
    if not overloads:
        return f"No overloads in {window}."
    n = len(overloads)
    counts = {}
    for o in overloads:
        for r in o["reasons"]:
            counts[r] = counts.get(r, 0) + 1
    main = sorted(counts, key=lambda r: (-counts[r], r))[:2]
    text = (
        f"Overloaded {'once' if n == 1 else f'{n} times'} in {window} ("
        + ", ".join(REASON_WORDS.get(r, r) for r in main)
        + ")"
    )
    if n == 1:
        return text + ": " + describe(overloads[0], label) + "."
    common = []
    least = min(o["runs_max"] for o in overloads)
    if least >= 2:
        common.append(f"{least} or more runs were active")
    sets = [{b["bot"] for b in o["bots"]} for o in overloads]
    shared = sorted(set.intersection(*sets)) if sets else []
    if shared:
        common.append(
            ", ".join(label(b) for b in shared[:3]) + " " + ("was" if len(shared[:3]) == 1 else "were") + " running"
        )
    procs = [set(proc_names(o["procs"], top=len(o["procs"]))) for o in overloads]
    busy = sorted(set.intersection(*procs)) if procs else []
    if busy:
        common.append(
            ", ".join(busy[:3]) + " " + ("was" if len(busy[:3]) == 1 else "were") + " among the busiest processes"
        )
    return text + ("; each time " + " and ".join(common) if common else "; no single cause ran every time") + "."


def advice(overloads, bots, pooled=False):
    """What to do about repeated overloads on a computer several bots share: {"text", "bots"} naming the bots (two at
    most, busiest first in the newest, by the names in `overloads`) that ran in every one of 2 or more overloads. In a
    Pool (`pooled`) their heavy commands go to its other computers, which are paid for already; elsewhere they get their
    own Large machine rather than a bigger one. None when there are fewer overloads, no bot in all of them, or no other
    bot ran here in the window (`bots`, Busiest bots), since a machine of its own is what such a bot has already."""
    if len(overloads) < 2:
        return None
    common = set.intersection(*[{b["bot"] for b in o["bots"] if b["bot"]} for o in overloads])
    every = [b["bot"] for b in overloads[-1]["bots"] if b["bot"] in common][:2]  # the newest one's busiest first
    if not every or not {b["bot"] for b in bots if b["bot"]} - set(every):
        return None
    who, whose = " and ".join(every), "its" if len(every) == 1 else "their"
    if pooled:
        return {"text": f"Have {who} run {whose} heavy commands on the Pool: `tico compute run`.", "bots": every}
    return {"text": f"Give {who} {whose} own Large machine.", "bots": every}


# ------------------------------------------------------------------------------------------------ reading
def _weighted(n, m):
    """The mean of two buckets' values, weighted by their point counts `n` and `m`; a missing value takes the other's."""
    return lambda a, x: x if a is None else a if x is None else (a * n + x * m) / (n + m)


def _window(c, runner_id, since, span):
    """Points from both resolutions at `since` or later, folded into `span`-second buckets."""
    buckets = {}
    for p in c.execute(
        "SELECT * FROM perf_points WHERE runner_id=? AND created_at>=? ORDER BY created_at", (runner_id, since)
    ):
        ts = p["created_at"] // span * span
        b = buckets.get(ts)
        if b is None:
            buckets[ts] = dict(p) | {"created_at": ts}
            continue
        n, m = b["n"], p["n"]
        mean = _weighted(n, m)
        b.update(
            cpu=mean(b["cpu"], p["cpu"]),
            cpu_max=max(b["cpu_max"], p["cpu_max"]),
            load1=mean(b["load1"], p["load1"]),
            mem_used=mean(b["mem_used"], p["mem_used"]),
            mem_max=max(b["mem_max"] or 0, p["mem_max"] or 0),
            mem_total=p["mem_total"] or b["mem_total"],
            swap_used=p["swap_used"],
            swap_total=p["swap_total"] or b["swap_total"],
            disk_free=min(x for x in (b["disk_free"], p["disk_free"], 1 << 62) if x is not None),
            disk_total=p["disk_total"] or b["disk_total"],
            active=max(b["active"], p["active"]),
            n=n + m,
        )
    return [buckets[k] for k in sorted(buckets)]


COLUMNS = ["ts", "cpu", "cpu_max", "mem", "mem_max", "load1", "swap", "disk_free", "active"]


def _shown(bots, access, limit=None):
    """`bots` with those the reader may not see folded into one unnamed row ("another bot"), which `limit` (how many
    named bots to keep) never cuts. The row adds up their counts: their turns in all for Busiest bots, and for an
    overload the sum of each bot's own peak, which is at most that many at once since the peaks may not coincide."""
    out, hidden = [], 0
    for b in bots:
        if access is None or (access.get(b["bot"]) or {}).get("see"):
            out.append(b)
        else:
            hidden += b.get("runs", 1)
    return out[:limit] + ([{"bot": "", "model": "", "runs": hidden}] if hidden else [])


def view(c, runner_id, hours, now=None, label=lambda b: b, access=None):
    """What the Performance page and a support attachment show for the last `hours`. With `access` (the reader's
    bot_accesses), a bot the reader may not see is unnamed, and a turn's id shows only to a reader of its bot."""
    now = int(now or time.time())
    hours = max(1, min(int(hours), MAX_HOURS))
    since = now - hours * 3600
    span = MINUTE if hours <= MINUTE_HOURS else TEN
    points = []
    for p in _window(c, runner_id, since, span):
        mem = _pct(p["mem_used"], p["mem_total"])
        mem_max = _pct(p["mem_max"], p["mem_total"])
        swap = _pct(p["swap_used"], p["swap_total"])
        points.append(
            [
                p["created_at"],
                round(p["cpu"], 1),
                round(p["cpu_max"], 1),
                None if mem is None else round(mem, 1),
                None if mem_max is None else round(mem_max, 1),
                None if p["load1"] is None else round(p["load1"], 2),
                None if swap is None else round(swap, 1),
                p["disk_free"],
                p["active"],
            ]
        )
    latest = c.execute(
        "SELECT mem_total,swap_total,disk_total,scope FROM perf_points WHERE runner_id=? ORDER BY created_at DESC "
        "LIMIT 1",
        (runner_id,),
    ).fetchone()
    seen = lambda slug, right="see": access is None or bool((access.get(slug) or {}).get(right))
    ran_on = [runner_id, *earlier(c, runner_id)]  # a cloud machine made again keeps its turns
    runs = []
    for r in _runs(c, ran_on, since, now + 1):
        slug = r["bot_id"].removeprefix("bot:")
        shown = seen(slug)
        runs.append(
            {
                "id": r["id"] if seen(slug, "read") else None,
                "bot": label(slug) if shown else "",
                "model": (r["model"] or "") if shown else "",
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "state": run_state(r["state"]),
            }
        )
    name = lambda b: label(b) if b else ""
    bots = [b | {"bot": name(b["bot"])} for b in _shown(ran(c, ran_on, since, now + 1), access, 20)]
    procs = []
    for r in c.execute(
        "SELECT key,sum(cpu*n) cpu_n,max(cpu_max) cpu_max,max(mem_max) mem_max FROM perf_usage "
        "WHERE runner_id=? AND created_at>=? AND kind='proc' GROUP BY key ORDER BY cpu_n DESC LIMIT 15",
        (runner_id, since),
    ):
        procs.append(
            {
                "name": r["key"],
                "cpu_minutes": round(r["cpu_n"] * SAMPLE_S / 60 / 100, 1),
                "cpu_max": round(r["cpu_max"], 1),
                "mem_max": r["mem_max"],
            }
        )
    overloads = [
        overload_view(o)
        for o in c.execute(
            "SELECT * FROM perf_overloads WHERE runner_id=? AND coalesce(ended_at,last_seen_at)>=? ORDER BY started_at",
            (runner_id, since),
        )
    ]
    for o in overloads:
        o["bots"] = [b | {"bot": name(b["bot"])} for b in _shown(o["bots"], access)]
    return {
        "hours": hours,
        "span": span,
        "since": since,
        "until": now,
        "columns": COLUMNS,
        "points": points,
        "mem_total": latest["mem_total"] if latest else None,
        "swap_total": latest["swap_total"] if latest else None,
        "disk_total": latest["disk_total"] if latest else None,
        "scope": latest["scope"] if latest else None,
        "runs": runs,
        "busiest": {"bots": bots, "processes": procs},
        "overloads": overloads,
        "summary": summary(overloads, hours / 24, lambda b: b or "another bot"),
        "advice": advice(
            overloads,
            bots,
            bool(c.execute("SELECT 1 FROM compute_pool_members WHERE runner_id=?", (runner_id,)).fetchone()),
        ),
    }


# ------------------------------------------------------------------------------------------------ replaced
def carry_over(c, old, new):
    """Cloud machine made again: computer `new` takes over computer `old`'s points, process usage and overloads, so
    Health and Performance keep showing them (Tico Team, 18 Nov: the Shared machine's overnight overload left Health
    seven hours after it ended). A minute both reported keeps `new`'s reading. An overload still open on `old` ends at
    its last loaded minute: `new`'s calm minutes do not stretch it. `new` remembers `old`, whose turns it still lists."""
    if not old or old == new:
        return
    c.execute("UPDATE perf_overloads SET ended_at=last_seen_at+? WHERE runner_id=? AND ended_at IS NULL", (MINUTE, old))
    c.execute(
        "UPDATE perf_overloads SET runner_id=?,carried_from=coalesce(carried_from,runner_id) WHERE runner_id=?",
        (new, old),
    )
    for table in ("perf_points", "perf_usage"):
        c.execute(f"UPDATE OR IGNORE {table} SET runner_id=? WHERE runner_id=?", (new, old))
        c.execute(f"DELETE FROM {table} WHERE runner_id=?", (old,))  # the minutes `new` reported itself
    # One chain per computer: `old` (and the computers it replaced) joins at its end, so a computer that took over
    # two at once lists both ones' turns.
    chain = [new, *earlier(c, new)]
    if old not in chain:
        c.execute("UPDATE runners SET replaces=? WHERE id=? AND replaces IS NULL", (old, chain[-1]))


def earlier(c, runner_id):
    """Every computer `runner_id` replaced, newest first (`carry_over`)."""
    out, seen = [], {runner_id}
    while True:
        row = c.execute("SELECT replaces FROM runners WHERE id=?", (runner_id,)).fetchone()
        runner_id = row["replaces"] if row else None
        if not runner_id or runner_id in seen:
            return out
        seen.add(runner_id)
        out.append(runner_id)


def _drain_pk_batches(store, select_sql, delete_sql, params, batch):
    """Delete WITHOUT ROWID rows by primary-key tuple in short transactions so retention sweeps never hold the writer."""
    while True:
        with store.transaction() as c:
            keys = [tuple(row) for row in c.execute(select_sql, (*params, batch)).fetchall()]
            if keys:
                c.executemany(delete_sql, keys)
        if len(keys) < batch:
            return


def _drain_rowid_batches(store, delete_sql, params, batch):
    """Delete rowid-table rows in short transactions until fewer than `batch` match."""
    while True:
        with store.transaction() as c:
            took = c.execute(delete_sql, (*params, batch)).rowcount
        if took < batch:
            return


# ------------------------------------------------------------------------------------------------ retention
def sweep(store, now=None, batch=SWEEP_BATCH):
    """Minutes older than 48 hours become ten-minute points; everything older than 14 days goes. Each hour of
    minutes and each retention batch is its own short transaction."""
    now = int(now or time.time())
    cutoff = now - MINUTE_HOURS * 3600
    while True:
        with store.transaction() as c:
            row = c.execute(
                "SELECT min(created_at) FROM perf_points WHERE span=? AND created_at<?", (MINUTE, cutoff)
            ).fetchone()
            if row[0] is None:
                break
            hour = row[0] // 3600 * 3600
            end = min(hour + 3600, cutoff)
            for runner_id in [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT runner_id FROM perf_points WHERE span=? AND created_at>=? AND created_at<?",
                    (MINUTE, hour, end),
                )
            ]:
                _roll(c, runner_id, hour, end)
            c.execute("DELETE FROM perf_points WHERE span=? AND created_at>=? AND created_at<?", (MINUTE, hour, end))
            c.execute("DELETE FROM perf_usage WHERE span=? AND created_at>=? AND created_at<?", (MINUTE, hour, end))
    old = now - KEEP_DAYS * 86400
    _drain_pk_batches(
        store,
        "SELECT runner_id, created_at FROM runner_load_samples WHERE created_at<? LIMIT ?",
        "DELETE FROM runner_load_samples WHERE runner_id=? AND created_at=?",
        (cutoff,),
        batch,
    )
    for span in (MINUTE, TEN):
        _drain_pk_batches(
            store,
            "SELECT runner_id, span, created_at FROM perf_points WHERE span=? AND created_at<? LIMIT ?",
            "DELETE FROM perf_points WHERE runner_id=? AND span=? AND created_at=?",
            (span, old),
            batch,
        )
        _drain_pk_batches(
            store,
            "SELECT runner_id, span, created_at, kind, key FROM perf_usage WHERE span=? AND created_at<? LIMIT ?",
            "DELETE FROM perf_usage WHERE runner_id=? AND span=? AND created_at=? AND kind=? AND key=?",
            (span, old),
            batch,
        )
    _drain_rowid_batches(
        store,
        "DELETE FROM perf_overloads WHERE id IN (SELECT id FROM perf_overloads "
        "WHERE coalesce(ended_at,last_seen_at)<? LIMIT ?)",
        (old,),
        batch,
    )
    from .cloud_machines import REPLACES_KEY

    with store.transaction() as c:
        # A computer that stopped reporting mid-overload: it ends where its samples did.
        c.execute(
            "UPDATE perf_overloads SET ended_at=last_seen_at+? WHERE ended_at IS NULL AND last_seen_at<?",
            (MINUTE, now - STALE_S),
        )
        # A cloud machine made again keeps its old computer's history until the new one signs in (`carry_over`).
        # Filter per table so already-cleaned revoked runners open zero write transactions on later hourly sweeps.
        gone_sql = (
            "SELECT r.id FROM runners r WHERE r.revoked_at IS NOT NULL AND r.id NOT IN "
            "(SELECT j.value FROM registry_metadata m, "
            "json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '[]' END) j "
            "WHERE m.key>=? AND m.key<?)"
        )
        gone_args = (REPLACES_KEY, REPLACES_KEY + "\uffff")
        gone_points = [
            r[0]
            for r in c.execute(gone_sql + " AND EXISTS(SELECT 1 FROM perf_points t WHERE t.runner_id=r.id)", gone_args)
        ]
        gone_usage = [
            r[0]
            for r in c.execute(gone_sql + " AND EXISTS(SELECT 1 FROM perf_usage t WHERE t.runner_id=r.id)", gone_args)
        ]
        gone_overloads = [
            r[0]
            for r in c.execute(
                gone_sql + " AND EXISTS(SELECT 1 FROM perf_overloads t WHERE t.runner_id=r.id)", gone_args
            )
        ]
        gone_samples = [
            r[0]
            for r in c.execute(
                gone_sql + " AND EXISTS(SELECT 1 FROM runner_load_samples t WHERE t.runner_id=r.id)", gone_args
            )
        ]
    for runner_id in gone_points:
        _drain_pk_batches(
            store,
            "SELECT runner_id, span, created_at FROM perf_points WHERE runner_id=? LIMIT ?",
            "DELETE FROM perf_points WHERE runner_id=? AND span=? AND created_at=?",
            (runner_id,),
            batch,
        )
    for runner_id in gone_usage:
        _drain_pk_batches(
            store,
            "SELECT runner_id, span, created_at, kind, key FROM perf_usage WHERE runner_id=? LIMIT ?",
            "DELETE FROM perf_usage WHERE runner_id=? AND span=? AND created_at=? AND kind=? AND key=?",
            (runner_id,),
            batch,
        )
    for runner_id in gone_overloads:
        _drain_rowid_batches(
            store,
            "DELETE FROM perf_overloads WHERE id IN (SELECT id FROM perf_overloads WHERE runner_id=? LIMIT ?)",
            (runner_id,),
            batch,
        )
    for runner_id in gone_samples:
        _drain_pk_batches(
            store,
            "SELECT runner_id, created_at FROM runner_load_samples WHERE runner_id=? LIMIT ?",
            "DELETE FROM runner_load_samples WHERE runner_id=? AND created_at=?",
            (runner_id,),
            batch,
        )


def _roll(c, runner_id, start, end):
    for p in _window_between(c, runner_id, start, end):
        old = c.execute(
            "SELECT * FROM perf_points WHERE runner_id=? AND span=? AND created_at=?", (runner_id, TEN, p["created_at"])
        ).fetchone()
        if old:  # the earlier part of the ten minutes, rolled by an earlier sweep
            n, m = old["n"], p["n"]
            mean = _weighted(n, m)
            p.update(
                cpu=mean(old["cpu"], p["cpu"]),
                cpu_max=max(old["cpu_max"], p["cpu_max"]),
                load1=mean(old["load1"], p["load1"]),
                mem_used=mean(old["mem_used"], p["mem_used"]),
                mem_max=max(old["mem_max"] or 0, p["mem_max"] or 0),
                disk_free=min(x for x in (old["disk_free"], p["disk_free"], 1 << 62) if x is not None),
                active=max(old["active"], p["active"]),
                n=n + m,
            )
        c.execute(
            "INSERT OR REPLACE INTO perf_points VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                runner_id,
                TEN,
                p["created_at"],
                p["n"],
                p["scope"],
                p["cpu"],
                p["cpu_max"],
                p["load1"],
                None if p["mem_used"] is None else int(p["mem_used"]),
                p["mem_max"] or None,
                p["mem_total"],
                p["swap_used"],
                p["swap_total"],
                None if p["disk_free"] == 1 << 62 else p["disk_free"],
                p["disk_total"],
                p["active"],
            ),
        )
    for u in c.execute(
        "SELECT created_at/? * ? created_at,kind,key,max(bot) bot,max(harness) harness,sum(n) n,sum(cpu*n)/sum(n) cpu,"
        "max(cpu_max) cpu_max,sum(mem*n)/sum(n) mem,max(mem_max) mem_max FROM perf_usage WHERE runner_id=? "
        "AND span=? AND created_at>=? AND created_at<? GROUP BY created_at/?,kind,key",
        (TEN, TEN, runner_id, MINUTE, start, end, TEN),
    ).fetchall():
        _add_usage(
            c,
            runner_id,
            TEN,
            u["created_at"],
            u["kind"],
            u["key"],
            u["bot"],
            u["harness"],
            u["n"],
            u["cpu"],
            u["cpu_max"],
            u["mem"],
            u["mem_max"],
        )


def _window_between(c, runner_id, start, end):
    rows = c.execute(
        "SELECT * FROM perf_points WHERE runner_id=? AND span=? AND created_at>=? AND created_at<? ORDER BY created_at",
        (runner_id, MINUTE, start, end),
    ).fetchall()
    buckets = {}
    for p in rows:
        ts = p["created_at"] // TEN * TEN
        b = buckets.get(ts)
        if b is None:
            buckets[ts] = dict(p) | {"created_at": ts}
            continue
        n, m = b["n"], p["n"]
        mean = _weighted(n, m)
        b.update(
            cpu=mean(b["cpu"], p["cpu"]),
            cpu_max=max(b["cpu_max"], p["cpu_max"]),
            load1=mean(b["load1"], p["load1"]),
            mem_used=mean(b["mem_used"], p["mem_used"]),
            mem_max=max(b["mem_max"] or 0, p["mem_max"] or 0),
            mem_total=p["mem_total"] or b["mem_total"],
            swap_used=p["swap_used"],
            swap_total=p["swap_total"] or b["swap_total"],
            disk_free=min(x for x in (b["disk_free"], p["disk_free"], 1 << 62) if x is not None),
            disk_total=p["disk_total"] or b["disk_total"],
            active=max(b["active"], p["active"]),
            n=n + m,
        )
    return [buckets[k] for k in sorted(buckets)]


def erase(c, runner_id):
    c.execute(
        "DELETE FROM attempt_load_snapshots WHERE attempt_id IN (SELECT id FROM attempts WHERE runner_id=?)",
        (runner_id,),
    )
    for table in ("perf_points", "perf_usage", "perf_overloads", "runner_load_samples"):
        c.execute(f"DELETE FROM {table} WHERE runner_id=?", (runner_id,))


# ------------------------------------------------------------------------------------------------ routes
def _computer(c, rid):
    return c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()


router = api_routing.router()


@router.post("/api/v2/runners/performance")
async def report(request: Request, body: M.PerformanceBatch, deps: Injected):
    """A runner's performance samples, while its computer has them on (409 when off: the runner drops them)."""
    return await anyio.to_thread.run_sync(
        answering_json(_report), request, body, deps, limiter=request.app.state.runner_threads
    )


def _report(request: Request, body: M.PerformanceBatch, deps: Injected):
    store = deps.store
    execution: Execution = request.app.state.execution
    who = request.state.identity

    def work(c):
        runner = execution.runner(c, who)
        if not runner:
            raise Problem("forbidden", "This computer is no longer registered", 403)
        if runner["performance"] != "on":
            raise Problem("performance_off", OFF, 409)
        return {"kept": ingest(c, runner["id"], body.samples)}

    return store.write(who, work)  # a poll: no idempotency record


@router.post("/api/v2/computers/{rid}/performance")
def performance_mode(request: Request, rid: str, body: M.PerformanceMode, deps: Injected):
    """Turn performance diagnostics off (or back on) for this computer; they are on by default. Its operator or an
    admin. Off stops sampling; what was recorded stays until it ages out (14 days) or is deleted."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        runner = _computer(c, rid)
        if not runner:
            raise Problem("not_found", "Computer not found", 404)
        if not may_switch(auth, who, runner):
            raise Problem("forbidden", "You cannot change this computer", 403)
        c.execute("UPDATE runners SET performance=? WHERE id=?", (body.mode, rid))
        if body.mode == "off":  # no more samples will end it, so Health stops saying "overloaded now"
            c.execute(
                "UPDATE perf_overloads SET ended_at=last_seen_at+? WHERE runner_id=? AND ended_at IS NULL",
                (MINUTE, rid),
            )
        H.event(c, who.actor, "runner.performance", rid, {"mode": body.mode})
        # The heartbeat reply carries the switch: a `performance` event asks the runner for one now.
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('runner','performance',?,?)",
            (rid, H.now()),
        )
        return {"performance": body.mode}

    return mutate(request, body, work)


@router.delete("/api/v2/computers/{rid}/performance")
def performance_erase(request: Request, rid: str, deps: Injected):
    """Delete this computer's recorded performance history now. Its operator or an admin."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity

    def work(c):
        runner = _computer(c, rid)
        if not runner:
            raise Problem("not_found", "Computer not found", 404)
        if not may_switch(auth, who, runner):
            raise Problem("forbidden", "You cannot change this computer", 403)
        erase(c, rid)
        H.event(c, who.actor, "runner.performance_erased", rid, {})
        return {"erased": True}

    return store.write(who, work)


def _named(c, name):
    """A registered computer by id or label (any case). Every reader of this route may read every registered
    computer, so the computer list's narrower scope does not apply. An unknown name and a removed computer's get the
    same answer."""
    runner = _computer(c, name)
    if runner:
        return runner
    hit = c.execute(
        "SELECT * FROM runners_with_state WHERE revoked_at IS NULL AND lower(trim(label))=lower(trim(?))", (name,)
    ).fetchall()
    if len(hit) != 1:
        raise Problem(
            "not_found",
            f"No computer named {name!r}"
            + ("; more than one has that label, use its id" if hit else "; tico computer list names them"),
            404,
        )
    return hit[0]


@router.get("/api/v2/computers/{rid}/performance")
def performance_view(request: Request, rid: str, deps: Injected, hours: int = 24):
    """The computer's performance over the last `hours` (1 to 336): CPU, memory, load, swap and disk points, the
    turns that ran, the bots with the most turns and the busiest processes, overloads and a summary. Every person
    and bot of the company; `rid` is the computer's id or its label."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    if not may_see(who):  # before the lookup, so an outsider learns nothing about which names exist
        raise Problem("forbidden", "A person or bot of this company reads a computer's performance", 403)
    with store.read() as c:
        runner = _named(c, rid)
        return {
            "computer": {"id": runner["id"], "label": runner["label"]},
            **listing(runner),
            "may_switch": may_switch(auth, who, runner),
            **view(
                c,
                runner["id"],
                hours,
                label=lambda b: (H.bot(c, b) or {}).get("slug") or b,
                access=auth.bot_accesses(c, who),
            ),
        }
