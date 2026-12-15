# pyright: strict
"""The answers of the Availability routes (backend/modules/channels/calendar/availability.py)."""

from typing import Any, Literal, NotRequired, TypedDict

from ._base import answer

BookingStatus = Literal[
    "evaluating",
    "held",
    "writing",
    "confirmed",
    "declined",
    "slot_taken",
    "calendar_failed",
    "cancelled",
    "rescheduled",
]


@answer
class AvailabilityHost(TypedDict):
    id: str
    name: str


@answer
class AvailabilityEndpoint(TypedDict):
    slug: str
    title: str
    public: bool
    minutes: int
    questions: list[dict[str, Any]]
    can_manage: bool
    id: NotRequired[str]
    """this and the fields below only for an Admin or the endpoint's owner"""
    owner: NotRequired[str]
    hosts: NotRequired[list[AvailabilityHost]]
    callers: NotRequired[list[str]]
    rules: NotRequired[str]
    policy: NotRequired[dict[str, Any]]
    created_by: NotRequired[str]
    created_at: NotRequired[str]
    updated_at: NotRequired[str]
    archived_at: NotRequired[str | None]


@answer
class AvailabilityEndpointList(TypedDict):
    endpoints: list[AvailabilityEndpoint]
    next: str | None
    """pass it as `after` for the next page"""


@answer
class AvailabilityEndpointResult(TypedDict):
    endpoint: AvailabilityEndpoint


@answer
class AvailabilitySlot(TypedDict):
    start: str
    end: str


@answer
class AvailabilitySlotsEndpoint(TypedDict):
    slug: str
    title: str
    minutes: int
    questions: list[dict[str, Any]]
    hosts: NotRequired[list[str]]
    """the hosts' names, on an endpoint that is not public"""


@answer
class AvailabilitySlots(TypedDict):
    endpoint: AvailabilitySlotsEndpoint
    slots: list[AvailabilitySlot]
    generated_at: str
    partial: bool
    """a host's calendar could not be read, so none of that host's times are listed"""


@answer
class AvailabilityBookingHost(TypedDict):
    name: str


@answer
class AvailabilityBooking(TypedDict):
    id: str
    status: BookingStatus
    start: NotRequired[str]
    end: NotRequired[str]
    host: NotRequired[AvailabilityBookingHost]
    """once confirmed"""
    meet_url: NotRequired[str | None]
    manage_token: NotRequired[str]
    """moves or cancels this booking; only in the answer that made it"""


@answer
class AvailabilityBookingResult(TypedDict):
    booking: AvailabilityBooking
    created: NotRequired[bool]
    replaces: NotRequired[str]


@answer
class AvailabilityBookingRow(TypedDict):
    id: str
    status: BookingStatus
    start: str
    end: str
    host: AvailabilityHost
    booker: dict[str, str]
    answers: dict[str, Any]
    caller: str
    context: dict[str, Any]
    verdict: dict[str, Any]
    meet_url: str | None
    replaces: str | None
    reason: str
    task_id: str | None
    hold_until: str | None
    decided_by: str
    created_at: str
    updated_at: str


@answer
class AvailabilityBookingList(TypedDict):
    bookings: list[AvailabilityBookingRow]
    next: str | None
    """pass it as `before` for the next page"""
