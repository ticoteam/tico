# pyright: strict
"""Health's early warnings about the compute fleet: a disk on its way to its low mark, or whose clean-ups free nothing
(`disk_headroom`), and Pool rows that no longer match a computer that can take work (`pool_membership`)."""

import json
import time
from collections.abc import Iterable
from sqlite3 import Connection
from typing import Any, cast

from . import store as _store
from .plain_time import minutes_words

Row = dict[str, Any]

GB = 1024**3
TREND_S = 5 * 3600  # how far back a disk's trend is read
TREND_LEAST_S = 3 * 3600  # a shorter record is a build or a fresh start, not a trend
AHEAD_S = 6 * 3600  # warn this long before the disk is projected to reach its low mark
EMPTY_SWEEPS = 2  # clean-ups in a row that freed nothing before Health says so
EMPTY_BYTES = GB // 10  # a clean-up that freed less than this freed nothing worth naming
SWEEPS_KEY = "disk-sweeps:"  # registry_metadata, per computer: its last clean-up and how many in a row freed nothing


def _HE() -> Any:
    from . import health

    return cast(Any, health)


def _open_computers() -> list[Any]:
    return [_HE()._fix("Open Computers", "#/settings", "devices")]


def low_mark(total: int) -> int:
    """Free bytes under which a computer's clean-up runs, as its runner works it out (runner-rs/src/disk_clean.rs)."""
    return min(max(total // 100 * 15, 10 * GB), total // 4, 40 * GB)


def _count(value: Any) -> int:
    return value if isinstance(value, int) else 0


def note_sweep(c: Connection, runner_id: str, cleanup: Any) -> None:
    """A computer's report names only its last clean-up, so the ones in a row that left it low, freed nothing and kept
    something are counted as each arrives."""
    if not isinstance(cleanup, dict) or not cleanup.get("at"):
        return
    from . import repositories

    metadata: Any = repositories
    sweep = cast(Row, cleanup)
    key = SWEEPS_KEY + runner_id
    before: Row = metadata.metadata(c, key)
    if before.get("at") == sweep["at"]:
        return
    kept: list[Row] = sweep.get("blocked") or []
    empty = (
        sweep.get("still_low") is True
        and _count(sweep.get("freed_bytes")) < EMPTY_BYTES
        and any(_count(row.get("bytes")) for row in kept)
    )
    if empty or before:
        metadata.save_metadata(c, key, {"at": sweep["at"], "empty": _count(before.get("empty")) + 1 if empty else 0})


def empty_sweeps(c: Connection, runner_ids: Iterable[str]) -> dict[str, int]:
    """{runner_id: clean-ups in a row that freed nothing}, for those with any."""
    ids, found = sorted(set(runner_ids)), dict[str, int]()
    for start in range(0, len(ids), 500):
        part = [SWEEPS_KEY + rid for rid in ids[start : start + 500]]
        for key, value in c.execute(
            f"SELECT key,value FROM registry_metadata WHERE key IN ({','.join('?' * len(part))})", part
        ):
            count = _count(json.loads(value).get("empty"))
            if count:
                found[key.removeprefix(SWEEPS_KEY)] = count
    return found


def disk_falls(c: Connection, runner_ids: Iterable[str], now: float | None = None) -> dict[str, Row]:
    """{runner_id: {free, total, was, span_s, rate}} for each computer whose disk has been filling: `rate` in bytes a
    second. The slower of the whole window's fall and its later half's, so one large download, or a fall already over,
    is not carried forward. Three seeks a computer on perf_points' key; a cloud machine's readings from before it last
    started, and a disk that changed size, are not one trend."""
    from .performance import DISK_FRESH_S, MINUTE

    at = int(time.time() if now is None else now)
    ids, points = sorted(set(runner_ids)), dict[str, list[Any]]()
    for start in range(0, len(ids), 100):
        part = ids[start : start + 100]
        woke = {
            row[0]: int(row[1])
            for row in c.execute(
                "SELECT runner_id,woke_at FROM cloud_machines WHERE woke_at IS NOT NULL "
                f"AND runner_id IN ({','.join('?' * len(part))})",
                part,
            )
        }
        seeks: list[tuple[str, int, str]] = []
        for rid in part:
            first = max(at - TREND_S, woke.get(rid, 0))
            seeks += [
                (rid, first, "ASC"),
                (rid, max(first, at - TREND_S // 2), "ASC"),
                (rid, at - DISK_FRESH_S, "DESC"),
            ]
        sql = " UNION ALL ".join(
            "SELECT * FROM (SELECT runner_id,created_at,disk_free,disk_total FROM perf_points WHERE runner_id=? "
            "AND span=? AND created_at>=? AND disk_total>0 AND disk_free IS NOT NULL "
            f"ORDER BY created_at {order} LIMIT 1)"
            for _, _, order in seeks
        )
        for row in c.execute(sql, [value for rid, since, _ in seeks for value in (rid, MINUTE, since)]):
            points.setdefault(row["runner_id"], []).append(row)
    found: dict[str, Row] = {}
    for rid, read in points.items():
        read.sort(key=lambda row: row["created_at"])
        first, middle, last = read[0], read[len(read) // 2], read[-1]
        span = last["created_at"] - first["created_at"]
        if len(read) < 3 or at - last["created_at"] > DISK_FRESH_S or span < TREND_LEAST_S:
            continue
        if last["created_at"] <= middle["created_at"] or not (
            first["disk_total"] == middle["disk_total"] == last["disk_total"]
        ):
            continue
        rate = min(
            (row["disk_free"] - last["disk_free"]) / (last["created_at"] - row["created_at"]) for row in (first, middle)
        )
        if rate > 0:
            found[rid] = {
                "free": last["disk_free"],
                "total": last["disk_total"],
                "was": first["disk_free"],
                "span_s": span,
                "rate": rate,
            }
    return found


def disk_headroom(computer: Row, disk: Row, fall: Row | None, sweeps: int) -> Row | None:
    """The warning for one awake computer, or None. `disk`: its reading and last clean-up, as its Health card has it."""
    cleanup: Row = disk.get("cleanup") or {}
    words: list[str] = []
    if fall:
        low = _count(cleanup.get("low_bytes")) or low_mark(fall["total"])
        # Under the mark already is the disk warning's to say, and the clean-up's to act on.
        if fall["free"] >= low and fall["free"] - fall["rate"] * AHEAD_S < low:
            minutes = max(1, round((fall["free"] - low) / fall["rate"] / 60))
            words.append(
                f"free disk fell from {fall['was'] / GB:.1f} to {fall['free'] / GB:.1f} GB in "
                f"{round(fall['span_s'] / 3600)} h. At this rate it reaches its {low / GB:.1f} GB low mark "
                f"in about {minutes_words(minutes)}."
            )
    free = disk.get("free_bytes")
    kept: list[Row] = cleanup.get("blocked") or []
    # The report outlives the low disk it was about, so the disk must still be low.
    if sweeps >= EMPTY_SWEEPS and kept and isinstance(free, int) and free < _count(cleanup.get("low_bytes")):
        size = sum(_count(row.get("bytes")) for row in kept) / GB
        most = kept[0]
        words.append(
            f"its last {sweeps} low-disk clean-ups freed nothing and kept {size:.1f} GB, most of it "
            f"{str(most['kind']).replace('_', ' ')} ({str(most['cause']).replace('_', ' ')})."
        )
    if not words:
        return None
    said = " ".join(word[0].upper() + word[1:] if n else word for n, word in enumerate(words))
    return _HE()._check(
        "disk_headroom_trajectory:" + computer["id"],
        "Disk trend",
        "warn",
        f"{computer['label']}: {said} Free space there, move an agent off it, or give it a bigger disk.",
        _open_computers(),
    )


def _stranded(c: Connection, runner_id: str, report: Any) -> list[tuple[str, str]]:
    """The bots a removed computer still has that Tico will not move by itself, each with why (`pool_scheduler`)."""
    document: Row = cast(Any, _store).readiness_document(report)
    ready: Any = cast(Any, _store).bot_readiness
    found: list[tuple[str, str]] = []
    for bot, pinned in c.execute(
        "SELECT a.bot,EXISTS (SELECT 1 FROM assignment_pins p WHERE p.bot=a.bot) FROM assignments a "
        "WHERE a.runner_id=? ORDER BY a.bot",
        (runner_id,),
    ).fetchall():
        if pinned:
            found.append((bot, "pinned there"))
        elif ready(document, bot).get("published") is not True:
            found.append((bot, "its work there was never saved to GitHub"))
    return found


def pool_membership(c: Connection) -> Row | None:
    """The Pool rows that no longer match a computer that can take work, or None when every one does."""
    from . import cloud_machines, hubdb_pools

    machines: Any = cloud_machines
    pools: Any = hubdb_pools
    HE = _HE()
    rows = c.execute(
        f"""SELECT x.runner_id,x.tier,x.draining,p.name AS pool,r.label,r.revoked_at,r.device_id,
            m.bot AS machine,{machines.BASE_ROW} AS base FROM compute_pool_members x
            JOIN compute_pools p ON p.id=x.pool_id JOIN runners r ON r.id=x.runner_id
            LEFT JOIN cloud_machines m ON m.runner_id=x.runner_id ORDER BY p.name,r.label,x.added_at,x.runner_id"""
    ).fetchall()
    problems: list[str] = []
    held: list[tuple[str, list[tuple[str, str]]]] = []
    devices: dict[str, str] = {}  # one physical computer belongs to one Pool, once
    for row in rows:
        name = f"{row['label']} in {row['pool']}"
        if row["draining"] and pools.gone(c, row["runner_id"]):
            state = c.execute("SELECT readiness FROM runner_states WHERE runner_id=?", (row["runner_id"],)).fetchone()
            if bots := _stranded(c, row["runner_id"], state[0] if state else None):
                held.append((name, bots))
                continue
        # The scheduler reads only an enrolled computer that is nobody's cloud machine, or a Pool's own Tico machine.
        if row["tier"] == 0 and row["machine"] is not None or row["tier"] == 1 and not row["base"]:
            problems.append(f"{name} is not linked to a computer the Pool can use")
        elif row["revoked_at"] and not row["draining"]:
            problems.append(f"{name} was removed from the company but is not leaving its Pool")
        elif not row["revoked_at"] and row["device_id"]:
            if row["device_id"] in devices:
                problems.append(f"{name} is the same computer as {devices[row['device_id']]}")
            devices.setdefault(row["device_id"], name)
    names = HE._bot_names(c, [bot for _, bots in held for bot, _ in bots])
    for name, bots in held:
        told = ", ".join(f"{names[bot]} ({why})" for bot, why in bots[:5])
        more = f" and {len(bots) - 5} more" if len(bots) > 5 else ""
        problems.insert(0, f"{name} was removed but still has {told}{more}: move each to another computer")
    if not problems:
        return None
    items = [{"bot": "", "name": "", "text": text, "fixes": _open_computers()} for text in problems]
    count = "1 Pool entry needs" if len(problems) == 1 else f"{len(problems)} Pool entries need"
    return HE._check(
        "pool_membership_integrity",
        "Pool computers",
        "warn",
        HE._diagnostic_summary(count + " a look.", items),
        _open_computers(),
        items[: HE.DIAGNOSTIC_LIMIT],
    )
