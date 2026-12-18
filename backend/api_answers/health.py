# pyright: strict
"""The answers of the Health routes (backend/health.py, maintenance.py, system_routines.py, heartbeat.py,
outcome_stats.py)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field
from typing_extensions import TypeAliasType

from ._base import answer


@answer
class StorageCopy(TypedDict):
    done: int
    total: int
    failed: int


@answer
class Storage(TypedDict):
    mode: Literal["local", "s3"]
    bucket: str
    region: str
    files: int
    bytes: int
    copy: StorageCopy


@answer
class TurnCountsWaits(TypedDict):
    reason: str
    count: int
    oldest: str


@answer
class TurnCounts(TypedDict):
    running: int
    starting: int
    waiting: int
    queued: int
    start_seconds: int
    waits: list[TurnCountsWaits]


@answer
class HealthFix(TypedDict):
    label: str
    href: str
    tab: str
    click: str


@answer
class HealthCheck(TypedDict):
    id: str
    label: str
    status: Literal["ok", "info", "warn", "bad", "unknown"]
    summary: str
    fixes: list[HealthFix]
    counts: NotRequired[dict[str, int]]
    items: NotRequired[list[dict[str, Any]]]


@answer
class HealthStuckFix(TypedDict):
    label: str
    href: str
    tab: str
    click: str
    finish: NotRequired[dict[str, Any]]
    move: NotRequired[dict[str, Any]]
    login: NotRequired[dict[str, Any]]


@answer
class HealthStuck(TypedDict):
    bot: str
    slug: NotRequired[str]
    name: str
    reason: str
    why: str
    queued: NotRequired[int]
    oldest: NotRequired[str | None]
    computer: NotRequired[str | None]
    since: NotRequired[str]
    dead: NotRequired[int]
    held: NotRequired[int]
    quarantine_held: NotRequired[int]
    fix: HealthStuckFix | None
    queue_reasons: NotRequired[list[dict[str, Any]]]
    oldest_queued: NotRequired[str | None]


@answer
class HealthSessionWorktrees(TypedDict):
    bot: str
    name: str
    count: int
    bytes: int


@answer
class HealthComputerDiskCleanupClasses(TypedDict):
    kind: str
    count: int
    bytes: int


@answer
class HealthComputerDiskCleanup(TypedDict):
    at: str
    free_before_bytes: int
    free_after_bytes: int
    low_bytes: int
    freed_bytes: int
    classes: list[HealthComputerDiskCleanupClasses]
    still_low: bool


@answer
class HealthComputerDisk(TypedDict):
    total_bytes: NotRequired[int]
    free_bytes: NotRequired[int]
    cleanup: NotRequired[HealthComputerDiskCleanup]
    session_worktrees: NotRequired[list[HealthSessionWorktrees]]


@answer
class HealthComputer(TypedDict):
    id: str
    label: NotRequired[str]
    turn_counts: NotRequired[TurnCounts]
    turn_summary: NotRequired[str]
    disk: NotRequired[HealthComputerDisk | None]
    """Its disk (total_bytes, free_bytes, cleanup) and each bot's session worktrees on it, largest first; a bot reading it gets no session_worktrees"""


@answer
class HealthServices(TypedDict):
    service: str
    scope: str
    name: str
    text: str
    fix: str
    last_succeeded_at: str | None
    last_error: str | None


@answer
class HealthStalledRuns(TypedDict):
    run: str
    bot: str
    stalled: bool
    stalled_at: str
    last_event: str | None
    last_event_at: str | None
    stall_minutes: int


@answer
class HealthUpdateHistory(TypedDict):
    version: str
    since: str
    """When this server first started on it (UTC)"""


@answer
class HealthUpdate(TypedDict):
    history: list[HealthUpdateHistory]


@answer
class Health(TypedDict):
    audience: str
    checks: list[HealthCheck]
    attention: int
    unknown: int
    checked: str
    computers: NotRequired[list[HealthComputer]]
    services: NotRequired[list[HealthServices]]
    stalled_runs: NotRequired[list[HealthStalledRuns]]
    storage: NotRequired[Storage]
    """Read-only file storage usage and copy progress; Team owners only"""
    stuck: NotRequired[list[HealthStuck]]
    """Bots with queued work that is not starting, or left in setup for over a day (the caller may read them): bot, name, queued, oldest, computer, reason (not_ready, computer_offline, no_computer, slow, limit, updating, restarting, setup, or a reason the claim holds the work: draining, maintaining, lane_held, uncertain, scoped, bot_limit, cooling_off, run_hold, budget, backoff, readiness_unknown, sign_in_rejected, not_isolated, isolation_unknown, profile, config, check_model, unreadable), why, drain_progress (counts of running and handed-back turns on update holds), since (setup only: when the bot was added), and fix (label plus href/tab, login, move or finish; null unless the caller administers bots, or for setup may manage the bot: finish is POST /api/v2/bots/{bot}/onboarded)"""
    on_fallback: NotRequired[list[dict[str, Any]]]
    """Bots whose latest run in the last day ran on something other than what they are set to (the caller may read them): bot, harness (what ran it), model (the model that did the work, or null), waiting_for_sign_in (the runtime it is set to, when the Gateway ran it because that runtime is not signed in on its computer, else null), set_to {runtime, model}, line (one plain sentence), changed_at (when the unbroken run of such turns began)"""
    limited: NotRequired[list[dict[str, Any]]]
    """Bots a usage limit holds now (the caller may read them): bot, since"""
    update: NotRequired[HealthUpdate]
    """This server's release and the update notice (current, latest, ...), and history: the releases it ran, oldest first, up to 500, each {version, since}; a restart on the same release adds none and a rollback adds its own (the since query limits it)"""


@answer
class HeartbeatStep(TypedDict):
    key: str
    name: str
    kind: Literal["due", "recovery", "poll"]
    kind_name: str
    every_s: int | None
    every: str
    switch: bool
    on: bool
    can_change: bool
    last_run_at: str | None
    last_ms: int | None
    last_result: str | None
    last_did_at: str | None
    last_did: str | None
    last_error: str | None
    last_error_at: str | None
    failing: bool
    runs_24h: int
    did_24h: int
    failed_24h: int


@answer
class HeartbeatBeatSteps(TypedDict):
    key: str
    name: NotRequired[str]
    text: NotRequired[str | None]
    ms: int
    error: NotRequired[str | None]


# A beat whose failures repeat the newest row's is folded into it: `repeats` beats, the last at `last_repeated_at`.
@answer
class HeartbeatBeat(TypedDict):
    id: str
    started_at: str
    total_ms: int
    did: int
    failed: int
    repeats: int
    last_repeated_at: str | None
    steps: list[HeartbeatBeatSteps]


@answer
class HeartbeatViewKinds(TypedDict):
    key: str
    name: str


@answer
class HeartbeatView(TypedDict):
    interval_s: int
    interval_min: int
    interval_max: int
    last_beat_at: str | None
    beats_24h: int
    quiet_beats: int
    quiet_since_at: str | None
    kinds: list[HeartbeatViewKinds]
    steps: list[HeartbeatStep]
    beats: list[HeartbeatBeat]
    next: str | None
    can_change: bool


@answer
class MaintenanceSettings(TypedDict):
    schedule: str
    paused: bool


@answer
class MaintenanceSteps(TypedDict):
    key: str
    name: str
    enabled: bool
    frequency: NotRequired[str]
    fixed: bool
    last_started_at: NotRequired[str | None]
    last_ran_at: NotRequired[str | None]


@answer
class Maintenance(TypedDict):
    settings: MaintenanceSettings
    steps: list[MaintenanceSteps]
    last_run: MaintenanceRun | None
    live_run_id: str | None
    next_run_at: str | None
    can_change: bool


@answer
class MaintenanceRun(TypedDict):
    id: str
    trigger: NotRequired[str]
    step: NotRequired[str | None]
    started_at: str
    finished_at: str | None
    ok: int | None
    """1 when it went well, 0 when it failed; null while running"""
    result: str
    steps: list[dict[str, Any]]


@answer
class MaintenanceRuns(TypedDict):
    runs: list[MaintenanceRun]
    next: str | None


@answer
class MaintenanceRunStarted(TypedDict):
    """The run now: `started` is false when a live run, or the one this Idempotency-Key made, came back instead"""

    run: MaintenanceRun
    started: bool


@answer
class SystemRoutinesJobsPresets(TypedDict):
    key: str
    label: str


@answer
class SystemRoutinesJobs(TypedDict):
    key: str
    name: str
    what: NotRequired[str]
    schedule: NotRequired[str]
    controllable: NotRequired[bool]
    switch: NotRequired[bool]
    on: bool
    preset: NotRequired[str | None]
    at: NotRequired[str | None]
    presets: NotRequired[list[SystemRoutinesJobsPresets]]
    can_change: NotRequired[bool]
    last: NotRequired[dict[str, Any] | None]
    next: NotRequired[str | None]


@answer
class SystemRoutines(TypedDict):
    jobs: list[SystemRoutinesJobs]
    now: NotRequired[str]


@answer
class SystemRoutineJob(TypedDict):
    job: dict[str, Any]
    running: bool


@answer
class SystemRoutineStepRun(TypedDict):
    run: dict[str, Any] | None
    started: bool


@answer
class SystemRoutineSavedJob(TypedDict):
    key: str
    name: str


@answer
class SystemRoutineSaved(TypedDict):
    job: HeartbeatStep | SystemRoutineSavedJob
    """The saved routine's row: a HeartbeatStep for ask_deadlines, else its GET /system-routines row"""


@answer
class WeeklyStats(TypedDict):
    metric: str
    rows: list[dict[str, Any]]
    truncated: bool
    covered: NotRequired[bool]
    covered_since: NotRequired[str | None]


SystemRoutineRun = TypeAliasType(
    "SystemRoutineRun",
    Annotated[
        SystemRoutineJob | SystemRoutineStepRun,
        Field(
            description="The job's row and whether it is running; the retired jobs that run a Maintenance step answer that run instead"
        ),
    ],
)
