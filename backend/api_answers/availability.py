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
class AvailabilityHours(TypedDict):
    """The week an endpoint is open, inside its hosts' own working hours"""

    days: list[str]
    starts: str
    ends: str
    time_zone: str


@answer
class AvailabilityQuestion(TypedDict):
    id: str
    label: str
    required: bool
    choices: list[str] | None
    max: int


@answer
class AvailabilityTimes(TypedDict):
    minutes: int
    step: int | None
    """minutes between starts; null is 15, or the meeting's own length when that is shorter"""
    hours: AvailabilityHours | None
    """null is each host's own working hours"""
    buffer: int
    """free minutes kept before and after a meeting"""
    min_notice_minutes: int
    days_ahead: int


@answer
class AvailabilityReminders(TypedDict):
    """Minutes before a booking its booker is reminded"""

    email_minutes_before: list[int]
    sms_minutes_before: list[int]


@answer
class AvailabilityPolicy(AvailabilityTimes):
    per_person: int
    """upcoming bookings one email address may hold at a time"""
    add_meet: bool
    questions: list[AvailabilityQuestion]
    reminders: AvailabilityReminders


@answer
class AvailabilityEndpoint(TypedDict):
    slug: str
    title: str
    public: bool
    minutes: int
    questions: list[dict[str, Any]]
    can_manage: bool
    can_edit: bool
    """the caller may change the endpoint itself: the owner and the admins"""
    booking_url: str | None
    """the page where guests book, for who manages the endpoint"""
    times: NotRequired[AvailabilityTimes]
    """for a bot in its callers, which may change them; who manages the endpoint reads them in `policy`"""
    id: NotRequired[str]
    """this and the fields below only for an Admin or the endpoint's owner"""
    owner: NotRequired[str]
    hosts: NotRequired[list[AvailabilityHost]]
    callers: NotRequired[list[str]]
    rules: NotRequired[str]
    policy: NotRequired[AvailabilityPolicy]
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
class AvailabilityLink(TypedDict):
    id: str
    title: str
    url: str | None
    """null only for who manages the endpoint: it has no page yet"""
    hosts: list[AvailabilityHost]
    minutes: int
    step: int | None
    hours: AvailabilityHours | None
    slug: str | None
    """for who manages the endpoint"""
    can_edit: bool


@answer
class AvailabilityLinkList(TypedDict):
    links: list[AvailabilityLink]
    next: str | None
    """pass it as `after` for the next page"""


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
class AvailabilityBookingDetail(TypedDict):
    id: str
    status: BookingStatus
    start: str
    end: str
    host_id: str | None
    """this and `host_name` once it is on the host's calendar"""
    host_name: str | None
    meet_url: str | None
    guests: list[str]
    manage_url: str | None
    replaced_by: str | None
    """the booking this one is now, after every move; null when it never moved"""


@answer
class AvailabilityBookingRead(TypedDict):
    booking: AvailabilityBookingDetail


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
    event_id: str | None
    """the Google event it is on the host's calendar as"""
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
