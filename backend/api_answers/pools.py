"""Stable answers for named Pools."""

from typing import Literal, NotRequired, TypedDict

from ._base import answer


@answer
class PoolSummary(TypedDict):
    id: str
    slug: str
    name: str
    is_default: bool
    tico_machines_mode: Literal["off", "auto", "fixed"]
    tico_machines_count: int
    tico_machines_min: int
    tico_machines_size: str
    always_on: bool
    pause_minutes: int | None
    grow_storage: bool
    burst_enabled: bool
    guidance: str
    created_at: str
    updated_at: str
    byo_count: int
    tico_count: int
    bot_count: int


@answer
class PoolList(TypedDict):
    pools: list[PoolSummary]
    next_offset: int | None


@answer
class PoolComputer(TypedDict):
    runner_id: str
    tier: int
    label: str
    platform: str | None
    draining: bool
    blocked: str
    online: bool


@answer
class PoolWeek(TypedDict):
    waiting_minutes: int
    overflow_minutes: int
    overflow_busy_minutes: int
    peak_turns: int


@answer
class PoolDetail(PoolSummary):
    members: list[PoolComputer]
    bots: list[str]
    week: PoolWeek


@answer
class PoolMembership(TypedDict):
    runner_id: str
    draining: bool
    tier: NotRequired[int]


@answer
class PoolDeleted(TypedDict):
    deleted: bool
