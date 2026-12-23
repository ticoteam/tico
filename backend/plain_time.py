"""Times, lengths of time and counts as a person reads them, for the words Tico writes itself."""

from datetime import timezone

from . import hubdb as H


def day_time(ts):
    """A stored time as a person reads it: "Nov 22, 14:02 UTC". Text that is not a time comes back as it is."""
    at = H.parse_ts(ts)
    if at is None:
        return str(ts or "")
    at = at.astimezone(timezone.utc)
    return f"{at:%b} {at.day}, {at:%H:%M} UTC"


def day(ts):
    """A stored day as a person reads it: "Nov 22", with its year when that is not this one."""
    at = H.parse_ts(ts)
    if at is None:
        return str(ts or "")
    return f"{at:%b} {at.day}" + ("" if str(at.year) == H.now()[:4] else f", {at.year}")


def counted(n, one, many=None):
    """A count with its noun: "1 job", "3 jobs", never "3 job(s)"."""
    return f"{n} {one if n == 1 else many or one + 's'}"


def minutes_words(minutes):
    """A length of time as a person reads it: "45 min", "5 h", "18 days"."""
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 48 * 60 else f"{minutes // 1440} days"
