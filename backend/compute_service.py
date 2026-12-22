"""Company-scoped compute v1. The wire format is the JSON form of these models.

The trusted listener excludes fork PRs and uses owner/repo:runner-request-id as
the CI work_id. Retry reserve with exactly the same fields, including queued_at.
Only a successful confirm for the same execution_id authorizes that execution.
"""

from typing import Literal, Self

from pydantic import model_validator

from .compute_provider import ID, Amount, Contract, Positive, Resources

RENT_WAIT = 15
HOLD_SECONDS = 180
RENEW_SECONDS = 30
LEASE_SECONDS = 90


class Entry(Contract):
    pool_id: ID
    entry_id: ID
    position: Amount
    runner_id: ID | None = None
    provider_id: ID | None = None
    profile: ID | None = None
    capabilities: tuple[ID, ...] = ()
    idle_only: bool = False
    max_machines: Positive | None = None
    daily_limit_microusd: Amount | None = None

    @model_validator(mode="after")
    def target(self) -> Self:
        if bool(self.runner_id) == bool(self.provider_id) or bool(self.profile) != bool(self.provider_id):
            raise ValueError("Specify one runner or a provider and profile")
        return self


class Machine(Contract):
    """Trusted inventory. Capacity excludes other use, before this ledger's reservations."""

    runner_id: ID
    machine_epoch: ID
    resources: Resources
    capabilities: tuple[ID, ...] = ()
    idle: bool = False
    request_id: ID | None = None


class Reserve(Resources):
    pool_id: ID
    kind: Literal["bot", "ci"]
    work_id: ID
    generation: Amount
    queued_at: Amount
    requires: tuple[ID, ...] = ()
    allowed_runner_ids: tuple[ID, ...] | None = None

    @property
    def required(self) -> set[str]:
        return set(self.requires) | ({"isolation=vm"} if self.kind == "ci" else set())


class Held(Contract):
    status: Literal["held"] = "held"
    reservation_id: ID
    runner_id: ID
    machine_epoch: ID
    expires_at: Positive


class Starting(Contract):
    status: Literal["starting"] = "starting"
    entry_id: ID
    request_id: ID


class Waiting(Contract):
    status: Literal["waiting", "blocked"] = "waiting"
    reason: ID
    retry_at: Amount | None = None


Decision = Held | Starting | Waiting


class Operation(Contract):
    reservation_id: ID
    machine_epoch: ID
    operation_id: ID


class Confirm(Operation):
    execution_id: ID


class Receipt(Contract):
    status: Literal["confirmed", "released"]
    expires_at: Positive | None = None
