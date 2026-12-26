"""Stable answers for commands run on a Pool."""

from typing import Literal, TypedDict

from ._base import answer


@answer
class ComputeJob(TypedDict):
    id: str
    name: str
    about: str
    command: str
    state: Literal["queued", "running", "done", "failed", "stopped"]
    reason: str
    computer: str | None
    memory_gb: float
    disk_gb: float
    hours: float
    docker: bool
    restartable: bool
    repo: str | None
    ref: str | None
    moves: bool
    starts: int
    exit_code: int | None
    log: str
    has_output: bool
    created_at: str
    started_at: str | None
    ended_at: str | None


@answer
class ComputeJobList(TypedDict):
    jobs: list[ComputeJob]
    next_offset: int | None


@answer
class ComputeOutput(TypedDict):
    id: str
    output_base64: str
