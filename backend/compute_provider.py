"""Compute provider contract. Times are Unix seconds, amounts are integer micro-USD.

Each adapter is scoped to one configured account and market. Only the compute service
calls it. No provider credentials travel in a reservation or an entry.
"""

from collections.abc import Sequence
from typing import Annotated, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

ID = Annotated[str, Field(min_length=1, max_length=512)]
Positive = Annotated[int, Field(gt=0, le=2**63 - 1)]
Amount = Annotated[int, Field(ge=0, le=2**63 - 1)]


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Resources(Contract):
    cpu_millis: Positive
    memory_bytes: Positive
    disk_bytes: Positive


class Quote(Contract):
    """Maximum charge covers the profile's bounded lifetime, including startup and teardown."""

    hourly_microusd: Amount
    max_charge_microusd: Positive
    expires_at: Positive


class Started(Contract):
    status: Literal["started"] = "started"
    machine_id: ID


class Refused(Contract):
    """Definitive rejection. No machine was or will be created for this request."""

    status: Literal["refused"] = "refused"
    reason: ID


class Unknown(Contract):
    status: Literal["unknown"] = "unknown"


class Instance(Contract):
    request_id: ID
    machine_id: ID | None = None
    state: Literal["starting", "running", "stopping", "stopped", "refused"]
    market: Literal["spot", "on-demand"]
    started_at: Amount | None = None
    interruption_at: Amount | None = None
    charge_microusd: Amount | None = None

    @model_validator(mode="after")
    def terminal(self) -> Self:
        if self.state != "refused" and not self.machine_id:
            raise ValueError("A provisioned machine needs an ID")
        return self


class Provider(Protocol):
    """Bound each operation including retries well below the 60 seconds of renewal slack.
    The host can call start and stop concurrently with each other and reads. Report transport errors as
    OSError, and an uncertain start as Unknown so the host can reconcile it.
    """

    # Inventory must be complete. Raise OSError on partial reads or failure.
    settle_seconds: int

    def price(self, profile: str, resources: Resources) -> Quote | None:
        """Provide an upper bound backed by the profile's enforced lifetime."""
        ...

    def start(self, request_id: str, profile: str, resources: Resources, boot: str) -> Started | Refused | Unknown:
        """Use request_id for idempotency. Never log or persist the opaque boot script (up to 16 KiB UTF-8).
        Return a fixed refusal code if provider framing exceeds a smaller user-data budget.
        """
        ...

    def machines(self) -> Sequence[Instance]:
        """Return a complete account inventory tagged by request_id, including any interruption notice."""
        ...

    def stop(self, machine_id: str, request_id: str) -> int | None:
        """Repeat safely with the start request_id. Return final micro-USD only after teardown, else None."""
        ...
