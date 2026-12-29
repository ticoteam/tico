# pyright: strict
"""The answers of the Bots routes in the stable contract that are declared in code (backend/bot_status_routes.py)."""

from __future__ import annotations

from typing import NotRequired, TypedDict

from ._base import answer
from .tasks import RanOn


@answer
class RunLoad(TypedDict):
    """The load of a run's computer at one moment (backend/performance.py stamp_attempt)."""

    at: float
    """When it was read, in Unix seconds"""
    cpu_pct: float | None
    mem_pct: float | None
    running_turns: int


@answer
class RunTimes(TypedDict):
    """Where a run's time went, as its runner and the server recorded it (backend/models.py RunTimings)."""

    claimed_at: float
    """When the runner claimed the run, in Unix seconds on its own clock"""
    phases: dict[str, int]
    """Each mark's milliseconds since claimed_at"""
    transcript_bytes: NotRequired[int | None]
    model_calls: NotRequired[int | None]
    warm: NotRequired[bool | None]
    """Whether it ran on a harness process an earlier run left running"""
    rule_check_ms: NotRequired[float | None]
    send_to_claim_ms: NotRequired[int]
    received_ms: NotRequired[int]


# One row of GET /api/v2/bots/{bot}/turns: a run's record (backend/hubdb_schedules.py TURN_SELECT) with its attempt's
# details (backend/views.py attempt_details), or a failed attempt that ended before its record was written
# (views.failed_attempts), which has none of the record's own fields.
@answer
class BotTurn(TypedDict):
    id: str
    """The run's id"""
    bot: str
    started_at: str
    finished_at: str | None
    message_id: str
    """The message that started the run"""
    exit: str | None
    """How the run ended; null while it is going. A failed run reads failed or expired"""
    state: str | None
    """docs/status-and-state.md, Runs"""
    didnt_start: bool
    """true: it ended before its computer started it"""
    failure_reason: NotRequired[str]
    """Why it failed, on a failed or expired run only"""
    end_reason: str | None
    ended_at: str | None
    last_event: str | None
    last_event_at: str | None
    last_heartbeat_at: str | None
    stalled: bool
    stalled_at: str | None
    stall_minutes: int
    """Minutes without a sign of life after which a run counts as stalled"""
    load_start: RunLoad | None
    load_end: RunLoad | None
    timings: RunTimes | None
    ran_on: RanOn
    thread_id: NotRequired[str | None]
    """The harness's session. This field and those below are absent on a failed run that ended before its record was
    written"""
    task_id: NotRequired[str | None]
    trigger: NotRequired[str | None]
    trigger_kind: NotRequired[str | None]
    """What woke the bot: comment, person_message, schedule, task_turn…"""
    trigger_source: NotRequired[str | None]
    purpose: NotRequired[str | None]
    """A short label for the work"""
    rule_id: NotRequired[str | None]
    """The wake rule that started it"""
    summary: NotRequired[str | None]
    writes: NotRequired[int | None]
    """How many writes it made in Tico"""
    outcome: NotRequired[str | None]
    """acted, no_change or nothing_to_do"""
    did_nothing: NotRequired[int | None]
    """1 when it made no write Tico counts, else 0; null until it ends"""
    model: NotRequired[str | None]
    provider: NotRequired[str | None]
    billing: NotRequired[str | None]
    input_tokens: NotRequired[int | None]
    """Uncached input tokens"""
    cached_tokens: NotRequired[int | None]
    cache_write_tokens: NotRequired[int | None]
    output_tokens: NotRequired[int | None]
    prompt_tokens: NotRequired[int | None]
    """The newest model request's prompt"""
    est_cost_usd: NotRequired[float | None]
    usage_reason: NotRequired[str | None]
    """Why the usage reads 0 tokens or has no cost"""
    session_kind: NotRequired[str | None]
    """resumed or new"""
    session_why: NotRequired[str | None]
    """Why it started a new session"""
    rotated: NotRequired[str | None]
    notes_offered: NotRequired[str | None]
    """The task's notes lists it was offered, comma-joined"""
    notes_sent: NotRequired[str | None]
    """What its prompt did with each of those lists, as JSON text"""
