# pyright: strict
"""The company's overflow computers: ordinary Large cloud machines (`_burst:<n>`) that take bots off a busy Base.

A bot moves only when Base has been unable to take its queued turn for BURST_WAIT seconds in a row (`base_busy`). Its
first turn there is borrowed (`wake.burst`): the computer prepares and publishes its checkout. Once that turn settles
cleanly the bot stays (`STICKY`) and runs ordinary assigned turns on that computer until it has been idle
BURST_BOT_IDLE_S with its checkout published (`return_idle`), a turn only Base can run comes up (`base_only`, then
`send_home`), or its computer drains or turns unhealthy (`recall`). A task's turn is one Base runs: its worktree stays
on Base. Several bots share one computer up to its own turn, live, memory, CPU, build and disk limits
(`slot_admission`)."""

import hashlib
import threading
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any, cast

from fastapi import Request

from clients import harness_manifests

from . import bot_settings as BS
from . import (
    gateway_connection,
    harnesses,
    models_preset,
    plan_exits,
    providers,
    read_cache,
    readiness,
    roster_clock,
    runner_online,
    store,
    task_reads,
)
from . import api_routing
from .api_contract import api_v2, error
from .auth import Identity
from .deps import Injected
from .store import H as _H
from .store import Problem, encode

if TYPE_CHECKING:
    from .agent_subscriptions import Payment
    from .auth import Auth
    from .deps import Deps
    from .config import Settings
    from .execution import Execution
    from .store import Store

Row = dict[str, Any]

# These modules work with dynamically shaped rows and configuration.
H: Any = _H
_gateway: Any = gateway_connection
_manifests: Any = harness_manifests
_presets: Any = models_preset
_provider_settings: Any = providers
_roster: Any = roster_clock
_runner_readiness: Any = readiness
_harnesses: Any = harnesses
_store: Any = store
resolve_harness: Callable[[Row], str] = _harnesses.resolve_harness
bot_readiness: Callable[[Any, str], Row] = _store.bot_readiness
readiness_document: Callable[[Any], Row] = _store.readiness_document

SETTING = "burst_rehome"
AUTOSCALE = "burst_autoscale"
KEY = "_burst:"
PREPARATION = "burst_preparation_v1"
LEASE = "burst_lease_v1"
REVOKING = "burst-return:"
MISMATCH = "burst-mismatch:"
CALL_REFS = ("live_meeting", "call_prep", "voice_call", "voice_reply")  # a call's turns run on Base only
STICKY = "sticky"  # a guest whose borrowed turn settled cleanly: it now lives on the pool computer
BURST_BOT_IDLE_S = 20 * 60  # a sticky guest idle this long, its checkout published, goes back to Base
# Since when Base has been unable to take each queued job, by job id: (first seen busy, last looked). A look that finds
# Base able to take it forgets it, so the wait is Base's busy time, never the job's age. In memory: a restart only
# makes a move wait BURST_WAIT longer.
_BASE_WAITS: dict[str, tuple[float, float]] = {}
_BASE_WAITS_LOCK = threading.Lock()
BASE_WAIT_FORGET = 5 * 60  # longer than a pool computer's claim poll, so its looks add up to one wait
BASE_WAIT_SEEN = 60  # a wait last looked at this recently is still under way (`saturated_jobs`)


def enabled(c: Connection) -> bool:
    return getattr(c, "burst_rehome", False)


def autoscale(c: Connection) -> bool:
    flags = plan_exits.stored_flags(c, SETTING, AUTOSCALE)
    return flags.get(SETTING) == flags.get(AUTOSCALE) == "true"


def burst_key(key: str) -> bool:
    return key.startswith(KEY) and key.removeprefix(KEY).isascii() and key.removeprefix(KEY).isdecimal()


def target(c: Connection, runner: Any) -> bool:
    if not enabled(c) or not runner or runner["revoked_at"]:
        return False
    return any(
        burst_key(row[0])
        for row in c.execute("SELECT bot FROM cloud_machines WHERE runner_id=? AND state='running'", (runner["id"],))
    )


def allowed_payment(c: Connection, payment: "Payment | None") -> bool:
    # Cloud plans currently run directly. A selected personal exit would be bypassed there.
    return payment is None or (
        payment.subscription is not None and not plan_exits.routed(c, payment.subscription, require_ready=False)
    )


def open_slots(c: Connection, executor: "Execution", runner_owner: str) -> Iterable[Any]:
    """Pool computers with room for one more bot, the busiest first (then by `_burst:<n>`): packing onto the computers
    already in use lets the trailing ones empty and be deleted."""
    slots = c.execute(
        "SELECT m.bot AS machine_key,r.*,"
        "(SELECT count(*) FROM burst_guests g WHERE g.runner_id=r.id)"
        "+(SELECT count(*) FROM attempts a WHERE a.runner_id=r.id AND a.state IN ('leased','running')) AS load "
        "FROM cloud_machines m JOIN runners_with_state r ON r.id=m.runner_id "
        "WHERE m.state='running' AND r.revoked_at IS NULL AND r.owner_id=? AND r.last_seen_at>? "
        "AND EXISTS (SELECT 1 FROM json_each(r.capabilities) WHERE value=?) "
        "ORDER BY load DESC,CAST(substr(m.bot,8) AS INTEGER),m.bot",
        (runner_owner, runner_online.cutoff(), PREPARATION),
    ).fetchall()
    for runner in slots:
        if burst_key(runner["machine_key"]) and slot_admission(c, executor, runner, burst=True) is not None:
            yield runner


def slot_admission(c: Connection, executor: "Execution", runner: Any, *, burst: bool = False) -> bool | None:
    from . import start_places

    claim: Any = executor
    places: Any = start_places
    rid = runner["id"]
    at = H.now()
    if (
        not runner_online.is_online(runner["last_seen_at"])
        or claim.claim_runner_status(c, rid)[0]
        or not claim.awake(claim.waking(runner, at), at, runner["platform"])
    ):
        return None
    people_only, refused = claim.held_starts(c, rid)
    disk: Row = readiness_document(runner["readiness"]).get("disk") or {}
    free = disk.get("free_bytes")
    if (
        refused
        or (burst and people_only)
        or sum(places.held(c, rid).values()) >= places.turn_limit(runner)
        or sum(places.live(c, rid).values()) >= places.live_limit(runner)
        # A moved bot clones its checkout and may build: a pool computer short of disk for one more takes no new bot.
        or burst
        and (
            places.builds_held(c, rid) >= places.build_limit(runner)
            or isinstance(free, int)
            and free < places.BUILD_DISK_BYTES
        )
    ):
        return None
    return bool(people_only)


class Demand:
    """One read snapshot. Several workers can offer the same job, so check its home just once."""

    def __init__(self, c: Connection):
        self.homes = bases(c)
        self.free: dict[str, bool] = {}
        self.prewarm: Row | None = None

    def runs_at_home(self, c: Connection, executor: "Execution", base: Row, job: Row) -> bool:
        from . import cloud_machines
        from .cloud_machines_manager import Manager

        key = job["id"]
        if key not in self.free:
            self.free[key] = Manager.base_slot(c, executor, base, job, cast(Any, cloud_machines).now())
        return self.free[key]


def preparation_slot(
    c: Connection, executor: "Execution", owner: str, job: Row | None = None, *, demand: Demand | None = None
) -> tuple[str | None, Row | None]:
    from . import cloud_machines

    machines: Any = cloud_machines
    if machines.cloud_access.frozen(c):
        return None, None
    search = demand or Demand(c)
    for runner in open_slots(c, executor, owner):
        slot = runner["id"]
        if entry := candidate(
            c, executor, runner, job=job, demand=search, company_paid=machines.burst_managed(c, slot), open_slot=True
        ):
            return slot, entry
    if demand is None and search.prewarm:
        return search.prewarm["burst"]["runner_id"], search.prewarm
    return None, None


def offer(
    c: Connection,
    executor: "Execution",
    runner: Any,
    *,
    only: str | None = None,
    job: Row | None = None,
    skip: Iterable[str] = (),
    prepare: bool = False,
) -> Row | None:
    """A Base bot's turn for pool computer `runner` to take, or with `prepare` the checkout it should prepare. `job`:
    only that queued job, checked in full: a claim's recheck of the one its read snapshot chose. A computer already
    running other bots' turns takes more while its own limits leave room (`slot_admission`). Out of credit, no bot
    moves: the turns already out there settle, and its guests go back (`Manager.burst_guests`)."""
    from . import cloud_machines

    machines: Any = cloud_machines
    if (
        machines.cloud_access.frozen(c)
        or (prepare and not target(c, runner))
        or PREPARATION not in _H._json(runner["capabilities"], [])  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - capabilities can already be decoded
        or not runner_online.is_online(runner["last_seen_at"])
        or slot_admission(c, executor, runner, burst=True) is None
    ):
        return None
    rid = runner["id"]
    # Preparing on one slot avoids cloning the same checkout across open computers.
    if prepare:
        slot, entry = preparation_slot(c, executor, runner["owner_id"])
        return entry["burst"] if entry and slot == rid else None
    return candidate(
        c,
        executor,
        runner,
        only=only,
        job=job,
        skip=skip,
        prepare=prepare,
        company_paid=machines.burst_managed(c, rid),
    )


def base_busy(c: Connection, executor: "Execution", base: Any, job: Row) -> bool:
    """Whether Base has been unable to take queued `job` for the last BURST_WAIT seconds, every look in between
    finding it so: only then does a pool computer take its bot. A free Base is never drained. The claim that moves the
    bot asks again under its write lock (`offer` from `Execution.claim`)."""
    from . import cloud_machines
    from .cloud_machines_manager import Manager

    machines: Any = cloud_machines
    at: float = machines.now()
    key = str(job["id"])
    free = Manager.base_slot(c, executor, base, job, at)
    with _BASE_WAITS_LOCK:
        # A job no look has asked about for BASE_WAIT_FORGET left the queue or Base took it: its wait is forgotten.
        for stale in [k for k, (_, seen) in _BASE_WAITS.items() if seen < at - BASE_WAIT_FORGET]:
            del _BASE_WAITS[stale]
        if free:
            _BASE_WAITS.pop(key, None)
            return False
        since = _BASE_WAITS.get(key, (at, at))[0]
        _BASE_WAITS[key] = (since, at)
    return at >= since + machines.BURST_WAIT


def saturated_jobs(at: float) -> set[str]:
    """Jobs that waited BURST_WAIT at their most recent look within BASE_WAIT_SEEN."""
    from . import cloud_machines

    wait: float = cast(Any, cloud_machines).BURST_WAIT
    with _BASE_WAITS_LOCK:
        return {
            job for job, (since, seen) in _BASE_WAITS.items() if seen >= at - BASE_WAIT_SEEN and seen - since >= wait
        }


def stays_put(worktrees: bool = True) -> str:
    """SQL true for assignment `a`'s bot when nothing ties it to the computer it is on: no pin, no stay on an overflow
    computer, no live call's voice turn, no turn out or of uncertain effect, and, with `worktrees`, no task worktree on
    a computer still there. A move to another shared Base asks it with `worktrees` (cloud_machines_bases); an overflow
    computer asks it without, since it runs none of the bot's task turns (`base_only`) and its checkouts stay on the
    computer it left (`worktrees.left_behind`)."""
    from .worktrees import WORKTREE_OWNER

    rule = """NOT EXISTS (SELECT 1 FROM assignment_pins x WHERE x.bot=a.bot)
          AND NOT EXISTS (SELECT 1 FROM burst_guests g WHERE g.bot=a.bot)
          AND NOT EXISTS (SELECT 1 FROM live_meeting_bots x JOIN jobs voice ON voice.id=x.voice_job
                          WHERE x.bot=a.bot AND voice.state IN ('queued','leased','running','input','uncertain'))
          AND NOT EXISTS (SELECT 1 FROM attempts x WHERE x.bot_id=a.bot AND x.state IN ('leased','running'))
          AND NOT EXISTS (SELECT 1 FROM jobs x WHERE x.bot_id=a.bot AND x.state='uncertain')"""
    if not worktrees:
        return rule
    return f"""{rule}
          AND NOT EXISTS (SELECT 1 FROM task_links l JOIN tasks t ON t.id=l.task_id
                          JOIN runners r ON r.id=l.computer_id AND r.revoked_at IS NULL
                          WHERE l.kind='worktree' AND coalesce(l.state,'unknown')<>'removed'
                          AND {WORKTREE_OWNER}='bot:'||a.bot)"""


def bases(c: Connection) -> list[Row]:
    """Enrolled homes with burst enabled, including the shared fleet before a Pool is configured."""
    from .cloud_machines import BASE_ROW

    return c.execute(
        f"""SELECT r.*,p.id AS pool_id,x.tier AS pool_tier FROM runners_with_state r
        LEFT JOIN compute_pool_members x ON x.runner_id=r.id
        LEFT JOIN compute_pools p ON p.id=x.pool_id
        LEFT JOIN cloud_machines m ON m.runner_id=r.id
        WHERE r.revoked_at IS NULL AND (
          (p.burst_enabled=1 AND x.draining=0 AND (m.bot IS NULL OR {BASE_ROW}))
          OR ({BASE_ROW} AND NOT EXISTS (SELECT 1 FROM compute_pools)))
        ORDER BY length(m.bot),m.bot,r.id"""
    ).fetchall()


def job_base(c: Connection, job: Row, homes: list[Row] | None = None) -> Row | None:
    """A queued job can borrow only from its own Pool."""
    home = c.execute(
        """SELECT a.runner_id,b.pool_id FROM assignments a LEFT JOIN bot_pools b ON b.bot=a.bot
        WHERE a.bot=?""",
        (job["bot_id"],),
    ).fetchone()
    if homes is None:
        homes = bases(c)
    return next((r for r in homes if home and r["id"] == home[0] and r["pool_id"] == home[1]), None)


def candidate(
    c: Connection,
    executor: "Execution",
    runner: Any,
    *,
    only: str | None = None,
    job: Row | None = None,
    skip: Iterable[str] = (),
    prepare: bool = True,
    demand: Demand | None = None,
    company_paid: bool = False,
    open_slot: bool = False,
) -> Row | None:
    """Inspect one eligible offer per home. Discovery prefers homes that need help.
    A claim checks the full wait at that home (base_busy) before moving the bot."""
    from . import start_places

    places: Any = start_places
    auth: Any = executor.auth  # pyright: ignore[reportUnknownMemberType] - Execution receives the server's auth service
    homes = demand.homes if demand else bases(c)
    if runner["owner_id"] != auth.owner_id(c) and not (
        demand and company_paid and runner["id"] in {r["id"] for r in homes}
    ):
        return None
    bound = c.execute(
        "SELECT pool_id FROM cloud_machine_pools WHERE bot GLOB '_burst:[0-9]*' AND bot IN (SELECT bot FROM cloud_machines WHERE runner_id=?)",
        (runner["id"],),
    ).fetchone()
    for base in homes:
        if bound and bound[0] != base["pool_id"] and not (company_paid and demand and not open_slot):
            continue
        if base["pool_tier"] == 0 and not runner_online.is_online(base["last_seen_at"]):
            continue
        if places.paused(base):
            continue  # its work waits until a person resumes it: a pause moves nothing
        found = _candidate_on(
            c,
            executor,
            runner,
            base,
            only=only,
            job=job,
            skip=skip,
            prepare=prepare,
            demand=demand is not None,
            company_paid=company_paid,
            open_slot=open_slot,
        )
        if not found:
            continue
        if demand and job is None and demand.runs_at_home(c, executor, base, found):
            # Only an open slot may prewarm. Keep looking for a home that needs help.
            if open_slot and demand.prewarm is None:
                demand.prewarm = found
            continue
        return found
    return None


def _candidate_on(
    c: Connection,
    executor: "Execution",
    runner: Any,
    base: Row,
    *,
    only: str | None,
    job: Row | None,
    skip: Iterable[str],
    prepare: bool,
    demand: bool,
    company_paid: bool,
    open_slot: bool,
) -> Row | None:
    from . import relationship_runs
    from .models import Claim

    # Each bot's declaration comes from the roster's shared map; a connection that cannot share it builds them here.
    configs: dict[str, str] | None = _roster.configs(c)
    config, join = (BS.CONFIG, BS.JOIN) if configs is None else ("NULL", "")
    bots: Row = {
        row["bot"]: row if configs is None else {**dict(row), "config": configs[row["bot"]]}
        for row in c.execute(
            f"""SELECT a.bot,a.runner_id,b.slug,{config} AS config
        FROM assignments a
        LEFT JOIN cloud_machines p ON p.bot=a.bot
        LEFT JOIN bot_pools intent ON intent.bot=a.bot
        JOIN bots b ON b.id=a.bot AND b.state='active'
        JOIN bot_config bc ON bc.bot=a.bot {join}
        WHERE a.runner_id=? AND a.bot<>? AND (? IS NULL OR a.bot=?)
          AND ((? IS NULL AND p.mode='cloud' AND p.placement='shared') OR intent.pool_id=?)
          AND NOT EXISTS (SELECT 1 FROM cloud_machines own WHERE own.bot=a.bot AND own.mode='cloud' AND own.placement='own')
          AND {stays_put(worktrees=False)}""",
            (
                base["id"],
                relationship_runs.BOT,
                job["bot_id"] if job else None,
                job["bot_id"] if job else None,
                base["pool_id"],
                base["pool_id"],
            ),
        )
        if configs is None or row["bot"] in configs  # outside a snapshot the map can be older than this read
    }
    document: Row = _runner_readiness.local_sign_ins(readiness_document(runner["readiness"]))
    prepare_after: str | None = None
    if prepare:
        # An idle slot reports the bot it just tried. Move past a checkout that cannot be claimed.
        reported: Row = document["bots"]
        for bot in reported:
            if bot not in bots:
                continue
            check = bot_readiness(document, bot)
            if (
                not check.get("burst_preparation")
                or check.get("configuration_valid") is not True
                or check.get("repository_present") is not True
            ):
                prepare_after = bot
                break
    elif not prepare:
        bots = {bot: row for bot, row in bots.items() if bot_readiness(document, bot).get("burst_preparation")}
    if not bots:
        return None

    def accept(row: Any) -> Row | None:
        executor_store: Any = executor.store  # pyright: ignore[reportUnknownMemberType] - Execution receives the server's store
        job: Row = dict(row)
        assignment: Row = dict(bots[row["bot_id"]])
        if company_paid and (open_slot or not prepare) and mismatch(c, runner, row["bot_id"]):
            return None
        if not prepare and not demand and not base_busy(c, executor, base, job):
            return None
        entry = _offer(c, executor_store.settings, runner, document, {**job, **assignment}, company_paid=company_paid)
        if entry and (prepare or ready(runner, entry)):
            if demand:
                return {**job, "burst": entry}
            return entry if prepare else {**job, "burst": entry}
        return None

    selector: Any = executor
    candidate: Callable[..., Row | None] = (
        selector._candidate
    )  # the shared selector accepts the Burst eligibility filter
    return candidate(
        c,
        Claim(bot=only),
        runner,
        str(job["id"]) if job else None,
        False,
        None,
        skip,
        base["id"],
        eligible=bots,
        accept=accept,
        preparing=prepare,
        prepare_after=prepare_after,
    )


def _offer(
    c: Connection, settings: "Settings", runner: Any, document: Row, job: Any, *, company_paid: bool = False
) -> Row | None:
    from . import agent_subscriptions, execution, shared_bots

    work: Any = execution
    shares: Any = shared_bots

    rid = runner["id"]
    bot, base = job["bot_id"], job["runner_id"]
    declared: Row = _H._json(job["config"], {}) or {}  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - uses the same stored JSON decoder as Base
    # Cheapest first, as every queued job of a busy Base is asked: what the job itself says, then the two computers'
    # answer (the same for all of them, so kept for the snapshot), then what is read for each job.
    if (
        fresh_recovery(job)
        or shares.source_of(declared)
        or not read_cache.value(c, ("burst_placement", base, rid), lambda: placement_allowed(c, base, rid))
        or not work.source_idle(c, base, bot)
        or work.continuation_run(c, job["id"])
        or H.folder_clash(c, bot, rid)
        or not (repo := work.runner_repository(c, settings, bot))
    ):
        return None
    _, report = work._reported(c, base, bot)
    if report.get("published") is not True or (
        company_paid and (report.get("repository_present") is not True or report.get("configuration_valid") is not True)
    ):
        return None
    message = H.message(c, job["message_id"])
    room = H.conversation(c, message["conversation_id"]) if message else None
    if not room or not work.job_message_readable(c, bot, message):
        return None
    if work.work_task_id(message, room) or set(CALL_REFS) & message["refs"].keys():
        return None  # Task lanes can create a local worktree; a call needs Base's voice capability and meeting.
    followed = shares.follow(c, bot, work.assignment_name(declared, bot, job["slug"]))
    record = _provider_settings.load(c, settings)
    checkout = _provider_settings.fill(record, followed)
    config, payment = work.queued_payer(c, settings, runner, job, followed, message, room, None, None)
    if not allowed_payment(c, payment) or not config.get("runtime"):
        return None
    if payment is None:
        config = _presets.main_config(record, document, config)
    harness = resolve_harness(config)
    runtime = config["runtime"]
    gateway = _gateway.is_tico(config.get("model"))
    if company_paid and not (
        gateway
        or payment is not None
        and payment.subscription is not None
        and not payment.subscription["owner_id"]
        and agent_subscriptions.portable(c, payment.subscription)
    ):
        return None
    state = _runner_readiness.computer_login(document, runtime)
    login_ready = (
        _presets.runs_gateway(document)
        if gateway
        else (payment is not None or state.get("authenticated") in ("ready", True))
    )
    if not tools_ready(document, runtime, harness) or not login_ready:
        return None
    ticket = hashlib.sha256(
        encode([rid, base, job["generation"], bot, repo, checkout, config["runtime"], harness]).encode()
    ).hexdigest()
    return {
        "bot": bot,
        "runner_id": rid,
        "generation": job["generation"],
        "repository": repo,
        "config": checkout,
        "runtime": config["runtime"],
        "harness": harness,
        "computer_logins_v1": True,
        "burst_preparation": ticket,
        "base_runner": base,
    }


def ready(runner: Any, entry: Row, config: Row | None = None) -> bool:
    document = readiness_document(runner["readiness"])
    check = bot_readiness(document, entry["bot"])
    runtime, harness = entry["runtime"], entry["harness"]
    if config is not None and (config.get("runtime"), resolve_harness(config)) != (runtime, harness):
        return False
    if "burst_preparation" not in entry:
        # A new home has no checkout until assignment. Check the tools now and any checkout it already has.
        return tools_ready(document, runtime, harness) and (
            not check.get("repository_present")
            or (
                check.get("configuration_valid") is True
                and (check.get("runtime"), check.get("harness")) == (runtime, harness)
            )
        )
    checkout = entry["config"]
    return (
        check.get("burst_preparation") == entry["burst_preparation"]
        and check.get("repository_present") is True
        and check.get("configuration_valid") is True
        and (check.get("runtime"), check.get("harness")) == (checkout.get("runtime"), resolve_harness(checkout))
        and tools_ready(document, runtime, harness)
    )


def tools_ready(document: Row, runtime: str, harness: str) -> bool:
    empty: Row = {}
    manifest_row: Row = _manifests.get(harness) or empty
    manifest = manifest_row.get("manifest") or harness
    tool: Row = document.get("harnesses", empty).get(manifest) or empty
    return (
        # Whatever its state: an update is staged beside the version in use, which works until the switch, and a daily
        # one can wait days for quiet sessions. While a first install runs, `installed` is false unless PATH has a copy.
        tool.get("installed") is True
        and (document.get("runtimes", empty).get(runtime) or empty).get("installed") is True
    )


def move(c: Connection, entry: Row, generation: int) -> bool:
    from . import inbox_isolation, views

    isolation: Any = inbox_isolation
    people: Any = views
    bot, runner, base = entry["bot"], entry["runner_id"], entry["base_runner"]
    # An install that never stored its inbox-only computers seeds them from who sits where: stored before the move, so
    # Base left holding only inbox bots is not taken for an inbox-only computer its guest may not come back to.
    isolation.inbox_only(c, people.roster(c, shared=True), save=True)
    if not c.execute(
        "UPDATE assignments SET runner_id=?,generation=?,updated_at=?,updated_by=? "
        "WHERE bot=? AND runner_id=? AND generation=?",
        (runner, generation, H.now(), H.TICO_ACTOR, bot, base, generation - 1),
    ).rowcount:
        return False
    c.execute(
        "INSERT INTO burst_guests(bot,runner_id,generation,base_runner) VALUES(?,?,?,?)",
        (bot, runner, generation, base),
    )
    # An existing unbound overflow machine belongs to the first Pool that borrows it.
    c.execute(
        """INSERT OR IGNORE INTO cloud_machine_pools(bot,pool_id)
        SELECT m.bot,p.pool_id FROM cloud_machines m JOIN bot_pools p ON p.bot=?
        WHERE m.runner_id=? AND m.bot GLOB '_burst:[0-9]*'""",
        (bot, runner),
    )
    changed(c, bot, runner, generation)
    return True


def changed(c: Connection, bot: str, runner: str, generation: int) -> None:
    from . import built_on

    built_on.forget(c, bot)  # pyright: ignore[reportUnknownMemberType] - the cache invalidator is untyped
    task_reads.status_moved(c, [bot])
    H.event(c, H.TICO_ACTOR, "bot.assigned", bot, {"runner": runner, "generation": generation})


def borrowed(attempt: Any) -> bool:
    wake: Row = _H._json(attempt["wake"], {}) or {}  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - wake can already be decoded
    return wake.get("burst") is True


def checkout_readiness(readiness: Any, bot: str) -> str:
    check = dict(bot_readiness(readiness_document(readiness), bot))
    # Returning to Base advances the assignment generation and changes its ticket.
    check["burst_preparation"] = bool(check.get("burst_preparation"))
    return hashlib.sha256(encode(check).encode()).hexdigest()


def mismatch(c: Connection, runner: Any, bot: str) -> bool:
    blocked = c.execute(
        "SELECT value FROM registry_metadata WHERE key=?", (f"{MISMATCH}{runner['id']}:{bot}",)
    ).fetchone()
    return bool(blocked and blocked[0] == checkout_readiness(runner["readiness"], bot))


def record_mismatch(c: Connection, attempt: Any, readiness: str) -> None:
    rid, bot = attempt["runner_id"], attempt["bot_id"]
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"{MISMATCH}{rid}:{bot}", readiness),
    )


def hold_for_recovery(
    c: Connection, attempt: Any, *, checkout: str | None = None, session: bool = False, reason: str = ""
) -> bool:
    """`reason`: why it is held, for one that never was on a Burst computer."""
    told = reason
    reason = {
        "mismatch": "The prepared Burst checkout changed before the turn could start.",
        "unpublished": "Burst could not publish all checkout changes. Recover them before retrying.",
        "lost": "Burst was lost before the checkout could be confirmed published.",
    }.get(checkout or "", told)
    if session and not told:
        reason += (" " if reason else "") + (
            "The saved Burst session is unavailable on Base. After reviewing the run, its operator can retry in a fresh session."
        )
    H.event(
        c,
        H.TICO_ACTOR,
        "job.held",
        attempt["id"],
        {
            "job_id": attempt["job_id"],
            "tools": [],
            "reason": reason,
            "burst": "session" if session else "checkout",
        },
    )
    job = c.execute("SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()
    message = H.message(c, job["message_id"]) if job else None
    if message and H.is_human(message["sender_id"]):
        H.attempt(
            c,
            H.say,
            H.TICO_ACTOR,
            message["sender_id"],
            reason,
            kind="notice",
            conversation_id=message["conversation_id"],
            refs={"turn_id": attempt["id"]},
        )
    return True


def recovery_hold(c: Connection, attempt_id: str) -> Any:
    return c.execute(
        "SELECT json_extract(detail,'$.burst') FROM events WHERE target=? AND action='job.held' "
        "AND json_extract(detail,'$.burst') IS NOT NULL LIMIT 1",
        (attempt_id,),
    ).fetchone()


def check_recovery(c: Connection, attempt_id: str, *, fresh_session: bool = False) -> None:
    if c.execute(
        "SELECT 1 FROM attempts a JOIN burst_guests g ON g.bot=a.bot_id AND g.runner_id=a.runner_id "
        "AND g.generation=a.generation AND g.return_pending<>? WHERE a.id=?",
        (STICKY, attempt_id),
    ).fetchone():
        raise Problem("busy", "Wait for the Burst assignment to return to Base before retrying.", 409)
    hold = recovery_hold(c, attempt_id)
    session_held = bool(hold and hold[0] == "session")
    if session_held and not fresh_session:
        raise Problem("continuation_home", "Explicitly request a fresh session to recover this Burst job.", 409)
    if fresh_session and not session_held:
        raise Problem("continuation_home", "This job has no Burst session hold.", 409)


def retire_session(c: Connection, job_id: str) -> None:
    """Let a job stop waiting for the session an earlier run saved. The saved threads stay as evidence."""
    c.execute(
        "UPDATE attempts SET result=json_remove(result,'$.source_continue','$.capacity_continue',"
        "'$.lease_continue','$.quota_continue') WHERE job_id=?",
        (job_id,),
    )


def ask_fresh(c: Connection, job: Any) -> None:
    """Have job `job` start in a session of its own (`fresh_recovery`)."""
    release = _H._json(job["release"], {})  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - release can already be decoded
    release = {**(cast(Row, release) if isinstance(release, dict) else {}), "burst_fresh_session": True}
    c.execute("UPDATE jobs SET release=? WHERE id=?", (encode(release), job["id"]))


def fresh_recovery(job: Any) -> bool:
    release = _H._json(job["release"], {})  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - release can already be decoded
    return isinstance(release, dict) and cast(Row, release).get("burst_fresh_session") is True


def expire_guests(c: Connection, cutoff: str) -> None:
    # Match the borrowed generation and give its runner the full restore window.
    runners = c.execute(
        "UPDATE burst_guests AS g SET return_pending='expired' WHERE return_pending NOT IN (?,'revoke','expired','settled') "
        "AND EXISTS (SELECT 1 FROM attempts a WHERE a.bot_id=g.bot AND a.runner_id=g.runner_id "
        "AND a.generation=g.generation AND a.state IN ('expired','failed') AND a.finished_at<=?) "
        "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.bot_id=g.bot AND a.runner_id=g.runner_id "
        "AND a.state IN ('leased','running')) RETURNING runner_id",
        (STICKY, cutoff),
    ).fetchall()
    for runner in {row[0] for row in runners}:
        return_guests(c, runner)


def settle(c: Connection, attempt: Any, *, stay: bool = False) -> None:
    """A turn ended. A borrowed one that settled cleanly (`stay`: its checkout published, nothing held for recovery)
    keeps its bot on the pool computer for its next turns; any other sends it back to Base. A guest already due back
    (sent home, recalled) goes once this was its last turn out there."""
    key = (attempt["bot_id"], attempt["runner_id"], attempt["generation"])
    if borrowed(attempt):
        if (
            c.execute(
                "UPDATE burst_guests SET return_pending=? WHERE bot=? AND runner_id=? AND generation=? "
                "AND return_pending=''",
                (STICKY if stay else "settled", *key),
            ).rowcount
            and stay
        ):
            from . import events

            # Its runner publishes the bot's checkout in the background again, as for any bot it hosts.
            events.tell_runners(  # pyright: ignore[reportUnknownMemberType] - the runner event dispatcher is untyped
                c, "assignments", "SELECT ? AS rid", (attempt["runner_id"],)
            )
        # Its runner reported the borrowed turn's end: a return already due needs no restore window for it.
        c.execute(
            "UPDATE burst_guests SET return_pending='settled' WHERE bot=? AND runner_id=? AND generation=? "
            "AND return_pending NOT IN ('',?,'revoke','expired','settled')",
            (*key, STICKY),
        )
    if c.execute(
        "SELECT 1 FROM burst_guests WHERE bot=? AND runner_id=? AND return_pending NOT IN ('',?)",
        (attempt["bot_id"], attempt["runner_id"], STICKY),
    ).fetchone():
        return_guests(c, attempt["runner_id"])


def guest_base(c: Connection, runner_id: str, bot: str) -> str | None:
    """The Base computer `bot` came from when it is a guest on pool computer `runner_id` that has not been sent home."""
    found = c.execute(
        "SELECT base_runner FROM burst_guests WHERE bot=? AND runner_id=? AND return_pending IN ('',?)",
        (bot, runner_id, STICKY),
    ).fetchone()
    return found[0] if found else None


def placement_allowed(c: Connection, base: str, runner_id: str) -> bool:
    """Whether a guest may run on pool computer `runner_id` at all: never while either computer is the browser host or
    an inbox-only computer, which take no borrowed bots."""
    from . import browser_commands, inbox_isolation, views

    isolation: Any = inbox_isolation
    people: Any = views
    return browser_commands.host_id(c) not in (base, runner_id) and not (
        {base, runner_id} & isolation.inbox_only(c, people.roster(c, shared=True))
    )


def base_only(c: Connection, settings: "Settings", runner: Any, job: Any) -> bool:
    """Whether queued `job` of a guest on pool computer `runner` is a turn only Base runs: a task's (its worktree stays
    on Base), a call's (Base's voice capability and meeting session), one on a personal plan routed through its exit
    computer, or any turn once either computer is the browser host or kept for inbox bots. Asked before the pool
    computer's own payer and readiness checks, which would otherwise pass it over there for good."""
    from . import execution, shared_bots

    work: Any = execution
    shares: Any = shared_bots
    bot = job["bot_id"]
    base = guest_base(c, runner["id"], bot)
    if base is None:
        return False
    if not placement_allowed(c, base, runner["id"]):
        return True
    message: Row | None = H.message(c, job["message_id"])
    room: Row | None = H.conversation(c, message["conversation_id"]) if message else None
    if not message or not room:
        return False
    refs: Row = message.get("refs") or {}
    if work.work_task_id(message, room) or set(CALL_REFS) & refs.keys() or work.turn_meeting(message, bot):
        return True
    found = BS.one(c, bot)
    declared: Row = (_H._json(found[0], {}) or {}) if found else {}  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - uses the same stored JSON decoder as Base
    followed = shares.follow(c, bot, declared)
    _, payment = work.queued_payer(c, settings, runner, job, followed, message, room, None, None)
    return not allowed_payment(c, payment)


def send_home_base_only(c: Connection, settings: "Settings") -> None:
    """Each look: a sticky guest with a queued turn only Base runs (`base_only`) goes home for it, with nothing
    canceled. The pool computer's claims would pass that turn over for its payer or readiness and never reach it."""
    rows = c.execute(
        "SELECT g.bot,g.runner_id FROM burst_guests g WHERE g.return_pending=? "
        "AND EXISTS (SELECT 1 FROM jobs j WHERE j.bot_id=g.bot AND j.state='queued' AND j.held=0)",
        (STICKY,),
    ).fetchall()
    for bot, runner_id in rows:
        runner = c.execute(
            "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (runner_id,)
        ).fetchone()
        jobs = c.execute(
            "SELECT * FROM jobs WHERE bot_id=? AND state='queued' AND held=0 ORDER BY created_at,id LIMIT 5", (bot,)
        ).fetchall()
        if runner and any(base_only(c, settings, runner, dict(job)) for job in jobs):
            send_home(c, runner_id, bot, "ineligible")


def may_host(c: Connection, bot: str, runner_id: str) -> bool:
    """Whether `bot` may be assigned to `runner_id` under the browser-host and inbox-only rules, as a person's move is
    checked (`Execution.assign`)."""
    from . import browser_commands, inbox_isolation, views

    isolation: Any = inbox_isolation
    people: Any = views
    try:
        isolation.check(c, bot, runner_id, people.roster(c, shared=True))
        browser_commands.check_placement(c, bot, runner_id)
    except Problem:
        return False
    return True


def homed_on(c: Connection, runner_id: str) -> list[str]:
    """The guests on pool computers whose way back leads to `runner_id`: the computer they left, or their shared Base's
    (`return_guests`). A rule about which bots a computer may host counts them as its own."""
    return [
        str(row[0])
        for row in c.execute(
            "SELECT g.bot FROM burst_guests g LEFT JOIN cloud_machines p ON p.bot=g.bot WHERE g.base_runner=? OR (p.mode='cloud' AND p.placement='shared' AND EXISTS "
            "(SELECT 1 FROM cloud_machines m WHERE m.bot=coalesce(p.base,'_shared') AND m.runner_id=?)) ORDER BY g.bot",
            (runner_id, runner_id),
        )
    ]


def send_home(c: Connection, runner_id: str, bot: str, reason: str) -> None:
    """A guest's next turn cannot run on its pool computer (a call, a routed personal plan, a placement rule), or it
    has been idle long enough: the bot goes back to Base, now or once its turns out there end, and its queued work is
    claimed there. Nothing is canceled."""
    if c.execute(
        "UPDATE burst_guests SET return_pending=? WHERE bot=? AND runner_id=? AND return_pending IN ('',?)",
        (reason, bot, runner_id, STICKY),
    ).rowcount:
        return_guests(c, runner_id)


def recall(c: Connection, runner_id: str, reason: str = "drain") -> None:
    """Every guest on pool computer `runner_id` goes back to Base once its turns there end: the computer drains, is
    unhealthy, or the company is out of credit. The computer is stopped or deleted only after (`burst_work`)."""
    if c.execute(
        "UPDATE burst_guests SET return_pending=? WHERE runner_id=? AND return_pending IN ('',?)",
        (reason, runner_id, STICKY),
    ).rowcount:
        return_guests(c, runner_id)


def recall_off_pools(c: Connection) -> None:
    """Every guest whose Pool has Burst overflow off goes back to its home once its turns out there end. Its worker,
    offered nobody new (`bases`), then empties and goes by the usual cooldown."""
    for bot, runner_id in c.execute(
        "SELECT g.bot,g.runner_id FROM burst_guests g JOIN bot_pools b ON b.bot=g.bot "
        "JOIN compute_pools p ON p.id=b.pool_id WHERE p.burst_enabled=0 AND g.return_pending IN ('',?)",
        (STICKY,),
    ).fetchall():
        send_home(c, runner_id, bot, "pool_off")


def worker_off(c: Connection, key: str) -> bool:
    """Whether overflow computer `key` has nobody left to lend it to: overflow is off for the company, for the Pool that
    borrowed it, or for every Pool (the one that borrowed it may be deleted)."""
    return not autoscale(c) or bool(
        c.execute(
            "SELECT 1 FROM cloud_machine_pools b JOIN compute_pools p ON p.id=b.pool_id "
            "WHERE b.bot=? AND p.burst_enabled=0 "
            "UNION ALL SELECT 1 WHERE EXISTS (SELECT 1 FROM compute_pools) "
            "AND NOT EXISTS (SELECT 1 FROM compute_pools WHERE burst_enabled=1) LIMIT 1",
            (key,),
        ).fetchone()
    )


def held_there(c: Connection, runner_id: str | None) -> bool:
    """Whether overflow computer `runner_id` still has a bot placed on it, or a turn, borrowed or not, whose end is still
    uncertain for its own message or one steered into it: that disk may hold the only copy of its changes."""
    return bool(
        c.execute(
            "SELECT 1 FROM assignments WHERE runner_id=? UNION ALL "
            "SELECT 1 FROM attempts a JOIN jobs j ON j.attempt_id=a.id AND j.state='uncertain' "
            "WHERE a.runner_id=? LIMIT 1",
            (runner_id, runner_id),
        ).fetchone()
    )


def pushed(c: Connection, worker: Row) -> bool:
    """Whether everything turns changed on stopped overflow computer `worker` is on GitHub. A borrowed turn publishes
    its checkout before it reports complete. Any other turn is pushed after, so it counts only when the computer then
    stayed up for the whole cooldown, without a stop between."""
    from . import cloud_machines

    machines: Any = cloud_machines
    last = c.execute(
        "SELECT max(coalesce(a.finished_at,a.created_at)) FROM attempts a WHERE a.runner_id=? "
        "AND NOT (a.state='completed' AND coalesce(json_extract(a.wake,'$.burst'),0)=1) "
        "AND (a.started_at IS NOT NULL OR a.writes>0 OR EXISTS "
        "(SELECT 1 FROM attempt_events e WHERE e.attempt_id=a.id AND e.kind='tool'))",
        (worker["runner_id"],),
    ).fetchone()[0]
    if last is None:
        return True
    ended, stopped = machines.epoch(last), machines.epoch(worker["stopped_at"])
    if ended is None or stopped is None:
        return False
    up_since = max(ended, worker["woke_at"] or 0, machines.epoch(worker["started_at"]) or 0)
    return stopped - up_since >= machines.BURST_COOLDOWN_S


def removable(c: Connection, worker: Row, listed: Row | None) -> bool:
    """Whether stopped overflow computer `worker` can be deleted for good: nobody left to lend it to, no guest, placed
    bot or turn, nothing waiting for recovery or not yet on GitHub, no launch under way, and HQ lists this same machine
    stopped with nothing pending."""
    from . import cloud_machines, cloud_machines_bases

    machines: Any = cloud_machines
    checkouts: Any = cloud_machines_bases
    rid = worker["runner_id"]
    return bool(
        worker["burst_managed"]
        and worker["state"] == "stopped"
        and not worker["deleting"]
        and not any(worker[at] is not None for at in ("burst_launch_at", "create_asked_at", "start_asked_at"))
        and listed
        and listed["id"] == worker["machine_id"]
        and listed["state"] == "stopped"
        and not listed.get("pending")
        and worker_off(c, worker["bot"])
        and not machines.burst_work(c, rid, include_settled=True)
        and not held_there(c, rid)
        and pushed(c, worker)
        and not checkouts.unsaved(c, rid)
    )


def return_idle(c: Connection) -> None:
    """Sticky guests idle BURST_BOT_IDLE_S (no turn out, none queued, none finished there since) whose pool computer
    reports their checkout published go back to Base. One with commits only that computer has stays until they are
    published, so moving never strands them."""
    cutoff = H.shift(H.now(), seconds=-BURST_BOT_IDLE_S)
    rows = c.execute(
        "SELECT g.bot,g.runner_id,r.readiness FROM burst_guests g JOIN runners_with_state r ON r.id=g.runner_id "
        "JOIN assignments a ON a.bot=g.bot AND a.runner_id=g.runner_id "
        "WHERE g.return_pending=? AND a.updated_at<=? "
        "AND NOT EXISTS (SELECT 1 FROM attempts x WHERE x.bot_id=g.bot AND x.state IN ('leased','running')) "
        "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.bot_id=g.bot AND j.state='queued' AND j.held=0) "
        "AND NOT EXISTS (SELECT 1 FROM attempts x WHERE x.bot_id=g.bot AND x.runner_id=g.runner_id "
        "AND x.finished_at>?)",
        (STICKY, cutoff, cutoff),
    ).fetchall()
    for row in rows:
        if bot_readiness(readiness_document(row["readiness"]), row["bot"]).get("published") is not True:
            continue
        send_home(c, row["runner_id"], row["bot"], "idle")


def _stall_max() -> int:
    from . import execution

    work: Any = execution
    return work.STALL_MAX


def return_guests(c: Connection, runner: str) -> bool:
    guests = c.execute(
        """SELECT g.bot,coalesce(shared.id,base.id,own.id),g.return_pending,g.generation FROM burst_guests g
        -- Its shared Base (`base`, NULL for Base 1). One being deleted is no home (an HQ refusal can leave the intent
        -- with its computer still enrolled): treat it as no shared machine, so the fallbacks below apply.
        LEFT JOIN cloud_machines p ON p.bot=g.bot
        LEFT JOIN cloud_machines m ON m.bot=coalesce(p.base,'_shared') AND p.mode='cloud' AND p.placement='shared'
                                  AND NOT EXISTS (SELECT 1 FROM cloud_machine_deletions d WHERE d.machine_id=m.machine_id)
        LEFT JOIN runners shared ON shared.id=m.runner_id AND m.state NOT IN ('deleted','failed')
                                AND shared.revoked_at IS NULL AND shared.id<>g.runner_id
        -- No usable shared computer (no shared machine, or its computer is gone): the computer the guest left,
        -- unless its machine is being deleted.
        LEFT JOIN runners base ON base.id=g.base_runner AND base.revoked_at IS NULL AND shared.id IS NULL
                              AND NOT EXISTS (SELECT 1 FROM cloud_machine_deletions d WHERE d.runner_id=base.id)
        -- A base computer revoked since (its own cloud machine's, replaced): the machine's computer now.
        LEFT JOIN cloud_machines o ON o.bot=g.bot AND o.mode='cloud' AND o.placement='own'
                                  AND o.state NOT IN ('deleted','failed') AND shared.id IS NULL
                                  -- Never a machine being deleted: the guest waits on the burst computer until the
                                  -- replacement enrolls, and bind() resumes the return there.
                                  AND NOT EXISTS (SELECT 1 FROM cloud_machine_deletions d WHERE d.machine_id=o.machine_id)
        LEFT JOIN runners own ON own.id=o.runner_id AND own.revoked_at IS NULL AND own.id<>g.runner_id
        WHERE g.runner_id=? AND g.return_pending NOT IN ('',?)
          AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.bot_id=g.bot AND a.runner_id=g.runner_id
                          AND a.state IN ('leased','running'))
          -- A borrowed turn that lapsed lately may still be running and publish its checkout: its runner keeps the
          -- restore window (expire_guests), unless the computer is revoked.
          AND (g.return_pending IN ('revoke','settled') OR NOT EXISTS (
                SELECT 1 FROM attempts a JOIN jobs j ON j.attempt_id=a.id AND j.id=a.job_id
                WHERE a.bot_id=g.bot AND a.runner_id=g.runner_id AND a.generation=g.generation
                  AND a.state='expired' AND json_extract(a.wake,'$.burst')=1
                  AND a.finished_at>?
                  AND j.state IN ('queued','uncertain')))""",
        (runner, STICKY, H.shift(H.now(), seconds=-_stall_max())),
    ).fetchall()
    for bot, home, pending, generation in guests:
        if not home or not may_host(c, bot, home):
            # Nowhere to go, or Base became the browser host or an inbox-only computer meanwhile: the guest waits
            # here, taking no turn (sent home), and its computer is kept (`burst_work`) until a person changes it.
            continue
        if pending != "settled":
            # Whatever sends it back (lost, drained, sent home, idle), every lane's turn that lapsed out there and
            # was never reported ended is held for recovery first: each may have changed the checkout there.
            for lost in c.execute(
                "SELECT a.id,a.job_id,json_extract(a.result,'$.source_continuation') IS NOT NULL "
                "OR json_extract(a.result,'$.source_pending')=1 AS saved "
                "FROM attempts a JOIN jobs j ON j.attempt_id=a.id AND j.id=a.job_id "
                "WHERE a.bot_id=? AND a.runner_id=? AND a.generation=? AND a.state='expired' "
                "AND (a.started_at IS NOT NULL OR a.writes>0 OR EXISTS "
                "(SELECT 1 FROM attempt_events e WHERE e.attempt_id=a.id AND e.kind='tool')) "
                "AND j.state IN ('queued','uncertain')",
                (bot, runner, generation),
            ).fetchall():
                if not recovery_hold(c, lost["id"]):
                    hold_for_recovery(c, lost, checkout="lost", session=bool(lost["saved"]))
                    c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (lost["job_id"],))
        updated = c.execute(
            "UPDATE assignments SET runner_id=?,generation=generation+1,updated_at=?,updated_by=? "
            "WHERE bot=? AND runner_id=? RETURNING generation",
            (home, H.now(), H.TICO_ACTOR, bot, runner),
        ).fetchone()
        if updated:
            changed(c, bot, home, updated[0])
        c.execute("DELETE FROM burst_guests WHERE bot=?", (bot,))
    return not c.execute("SELECT 1 FROM burst_guests WHERE runner_id=?", (runner,)).fetchone()


def resume_return(c: Connection, execution: "Execution | None", runner: str, pending: str) -> None:
    if pending == "revoke":
        from . import computers

        if computers.mark_revoked(c, runner, execution=execution):  # pyright: ignore[reportUnknownMemberType] - revocation is untyped
            H.event(c, H.TICO_ACTOR, "runner.revoked", runner)
    elif pending:
        return_guests(c, runner)


def _check(auth: "Auth", denied: str, c: Connection, who: Identity) -> None:
    from . import model_subscriptions

    auth.sync_access(c)  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
    if not model_subscriptions._may_manage(auth, who):  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - uses the same company settings access rule as plan exits
        raise Problem("forbidden", denied, 403)


def _denied(name: str) -> str:
    return f"Only a company admin may manage {name}"


def _get_setting(request: Request, deps: "Deps", setting: str, name: str) -> dict[str, bool]:
    store = deps.store
    auth = deps.auth
    with cast("AbstractContextManager[Connection]", store.read()) as c:
        _check(auth, _denied(name), c, request.state.identity)
        return {"enabled": plan_exits.stored_flags(c, setting).get(setting) == "true"}


def _write_setting(c: Connection, store: "Store", actor: str, setting: str, enabled: bool) -> None:
    """Save a company setting and carry out what it means for computers. The caller has checked who may."""
    from . import cloud_machines, events

    machines: Any = cloud_machines
    if setting == AUTOSCALE and enabled:
        flags = plan_exits.stored_flags(c, SETTING, AUTOSCALE)
        if flags.get(SETTING) != "true":
            raise Problem("burst_rehome_required", "Enable Burst re-home before autoscaling.", 409)
        if flags.get(AUTOSCALE) != "true":
            c.execute(
                "DELETE FROM registry_metadata WHERE key IN (?,?)",
                (machines.BURST_FAILURES, machines.BURST_NEXT),
            )
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (setting, "true" if enabled else "false"),
    )
    if setting == SETTING:
        pooled: Any = c  # the store adds after-commit hooks to its pooled connections
        after_commit: list[Callable[[], None]] = pooled.after_commit

        def _update_burst_rehome() -> None:
            store.set_burst_rehome(enabled)  # pyright: ignore[reportUnknownMemberType] - Store is untyped

        from .store import hold_writer

        after_commit.append(hold_writer(_update_burst_rehome))
        if not enabled:
            c.execute("UPDATE registry_metadata SET value='false' WHERE key=?", (AUTOSCALE,))
    if not enabled:
        machines.drain_managed_burst(c)
        # Every guest goes back to Base once its turns end, a hand-made pool computer's too.
        for (runner_id,) in c.execute("SELECT DISTINCT runner_id FROM burst_guests").fetchall():
            recall(c, runner_id)
    events.tell_runners(  # pyright: ignore[reportUnknownMemberType] - the runner event dispatcher is untyped
        c, "assignments", "SELECT runner_id AS rid FROM cloud_machines WHERE bot GLOB '_burst:[0-9]*'"
    )
    H.event(c, actor, "settings." + setting, setting, {"enabled": enabled})


def follow_pool(c: Connection, deps: "Deps", who: Identity, on: bool) -> None:
    """A Pool's Burst overflow was just turned `on` or off. On a self-hosted server linked to its company that switch is
    the whole choice: the company settings it needs go on with it, and off with the last Pool that had it, so no paid
    machine outlives it. A hosted company keeps its settings apart from its Pools. Either way a Pool turned off gets its
    own bots back."""
    from . import hybrid_cloud

    if not on:
        recall_off_pools(c)
    if not hybrid_cloud.linked(c, deps.settings):
        return
    if not on and c.execute("SELECT 1 FROM compute_pools WHERE burst_enabled=1").fetchone():
        return
    flags = plan_exits.stored_flags(c, SETTING, AUTOSCALE)
    # Autoscaling needs re-home on first, and goes off with it.
    behind = [s for s in ((SETTING, AUTOSCALE) if on else (SETTING,)) if (flags.get(s) == "true") is not on]
    if behind:
        _check(deps.auth, _denied("Burst overflow"), c, who)
    for setting in behind:
        _write_setting(c, deps.store, who.actor, setting, on)


def stop_borrowing(c: Connection, store: "Store", actor: str) -> None:
    """Turn the company settings overflow needs off when they are on: autoscaling goes with re-home."""
    if "true" in plan_exits.stored_flags(c, SETTING, AUTOSCALE).values():
        _write_setting(c, store, actor, SETTING, False)


def _put_setting(
    request: Request, deps: "Deps", body: plan_exits.ChangeRouting, setting: str, name: str
) -> dict[str, bool]:
    who: Identity = request.state.identity

    def work(c: Connection) -> dict[str, bool]:
        _write_setting(c, deps.store, who.actor, setting, body.enabled)
        return {"enabled": body.enabled}

    check_write: Callable[[Connection], None] = lambda c: _check(deps.auth, _denied(name), c, who)
    return deps.mutate(request, body, work, check=check_write)


def get_burst_rehome(request: Request, deps: Injected) -> dict[str, bool]:
    return _get_setting(request, deps, SETTING, "Burst re-home")


def put_burst_rehome(request: Request, deps: Injected, body: plan_exits.ChangeRouting) -> dict[str, bool]:
    return _put_setting(request, deps, body, SETTING, "Burst re-home")


def get_burst_autoscale(request: Request, deps: Injected) -> dict[str, bool]:
    return _get_setting(request, deps, AUTOSCALE, "Burst autoscaling")


def put_burst_autoscale(request: Request, deps: Injected, body: plan_exits.ChangeRouting) -> dict[str, bool]:
    return _put_setting(request, deps, body, AUTOSCALE, "Burst autoscaling")


router = api_routing.router()


def _register(
    setting: str,
    slug: str,
    name: str,
    operation: str,
    get_setting: Callable[..., dict[str, bool]],
    put_setting: Callable[..., dict[str, bool]],
) -> None:
    """A company setting's read and write, under the route names the install's closures had (get_setting,
    put_setting)."""
    path = "/api/v2/settings/" + slug
    denied = _denied(name)
    forbidden = {"403": error(denied)}
    router.get(
        path,
        **api_v2("Computers", "get" + operation, f"Read company {name}", plan_exits.ChangeRouting, responses=forbidden),
        name="get_setting",
    )(get_setting)
    router.put(
        path,
        **api_v2(
            "Computers",
            "set" + operation,
            f"Set company {name}",
            plan_exits.ChangeRouting,
            responses={
                **forbidden,
                **({"409": error("Burst re-home is off")} if setting == AUTOSCALE else {}),
            },
        ),
        name="put_setting",
    )(put_setting)


_register(SETTING, "burst-rehome", "Burst re-home", "BurstRehome", get_burst_rehome, put_burst_rehome)
_register(AUTOSCALE, "burst-autoscale", "Burst autoscaling", "BurstAutoscale", get_burst_autoscale, put_burst_autoscale)
