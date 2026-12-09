# pyright: strict
"""The deterministic lint. Every rule has a stable id, a severity, and a one-line fix.

Pure: text in, findings out. No network, no Google, no model. Tico runs it on every bot's queued send
(backend/modules/channels/mail/email_sending.py), where an error asks a person. A rule id never changes meaning, because playbooks and Issues quote them; a retired id is never reused.

    id    severity  what it catches
    L011  error     a presigned S3 URL
    L020  error     a placeholder survived ({{ }}, [NAME], TODO, XXX, lorem ipsum, <insert)
    L030  error     text shaped like a credential or private key
    L040  error     internal leakage (s3://, bot and employee repo paths, AGENTS.md, AGENT.md)
    L041  warn      what looks like a hub Issue reference (#123)
    L066  error     a time offered is not free (--check-calendar, 30-minute buffer)
    L070  warn      a reply without --reply-to
    L071  warn      a recipient is not on the thread being replied to

Retired: L001 (forbidden phrases), L010 (outside URLs), L012 (standing allowance CTA),
L050-L056 (style and recipient count), L060-L065 (scheduling preferences and past dates),
and L067 (confirmation language without an invite).
"""

import re
from collections.abc import Iterable
from datetime import datetime, timedelta, tzinfo
from typing import Any

from . import DEFAULT_TZ, zone

Finding = dict[str, str]
Slot = dict[str, Any]

# ---------------------------------------------------------------- rule inputs

PRESIGNED = re.compile(r"(?:^|&)x-amz-(?:signature|credential)=", re.I)
PLACEHOLDERS = ("{{", "}}", "[NAME]", "[name]", "TODO", "XXX", "lorem ipsum", "<insert")
SECRET_SHAPE = re.compile(
    r"(?<![\w-])(?:xoxb-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{36})(?![\w-])"
    r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
)
INTERNAL_MARKS = ("s3://", "AGENTS.md", "AGENT.md")
# Match bot repo paths and legacy employee repo names.
REPO_REF = re.compile(r"(?<![\w-])(?:bot-[a-z0-9][a-z0-9-]*/|emp-[a-z0-9][a-z0-9-]*(?![\w-])/?)", re.I)
ISSUE_REF = re.compile(r"(?<![\w/])#\d+\b")
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+", re.I)
BUFFER_MINUTES = 30
DEFAULT_MEETING_MINUTES = 20

MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
TZ_RE = re.compile(
    r"(?i)\b(PT|PST|PDT|ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|UTC|GMT|"
    r"Pacific(?:\s+Time)?|Eastern(?:\s+Time)?|America/Los_Angeles)\b"
)

# The zone a recognized token means. A time that names one is that instant, whatever the lint's own zone.
TZ_ZONES = {
    **dict.fromkeys(("pt", "pst", "pdt", "pacific", "pacific time", "america/los_angeles"), "America/Los_Angeles"),
    **dict.fromkeys(("et", "est", "edt", "eastern", "eastern time"), "America/New_York"),
    **dict.fromkeys(("ct", "cst", "cdt"), "America/Chicago"),
    **dict.fromkeys(("mt", "mst", "mdt"), "America/Denver"),
    **dict.fromkeys(("utc", "gmt"), "UTC"),
}

# A time is a date plus a clock reading: minutes ("Sep 8, 13:00") or am/pm ("Sep 8 at 1pm"). A
# bare date ("August 24 notice", "January 19 letter") is a date, not an offered slot; the old regex split "August 24" into the 2nd at 4 o'clock and blocked an approved legal
# email (Tico #155).
TIME_RE = re.compile(r"""(?ix)
    (?:(?P<wd>mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)[a-z]*\.?,?\s+)?
    (?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+
    (?P<day>\d{1,2})(?:st|nd|rd|th)?\b
    (?:\s*,\s*|\s+at\s+|\s+)
    (?P<h>\d{1,2})(?=:\d{2}|\s*[ap]\.?m\.?\b)(?::(?P<min>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)?
    (?:\s*(?:[-–—]|to)\s*
       (?P<h2>\d{1,2})(?::(?P<min2>\d{2}))?\s*(?P<ap2>[ap]\.?m\.?)?)?
    \s*(?P<tz>(?:PT|PST|PDT|ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|UTC|GMT|Pacific(?:\s+Time)?|
        Eastern(?:\s+Time)?|America/Los_Angeles)\b)?
""")


# ---------------------------------------------------------------- findings


def finding(rid: str, severity: str, message: str, fix: str) -> Finding:
    return {"id": rid, "severity": severity, "message": message, "fix": fix}


class Result(dict[str, Any]):
    @property
    def ok(self) -> bool:
        return not self["errors"]


def result(findings: list[Finding]) -> Result:
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warn"]
    return Result(
        {
            "ok": not errors,
            "findings": findings,
            "errors": errors,
            "warnings": warnings,
            "summary": (f"{len(errors)} error(s), {len(warnings)} warning(s)" if findings else "clean"),
        }
    )


# ---------------------------------------------------------------- the scheduling parser


def _hour24(h: str, ampm: str | None, fallback_ampm: str = "") -> int:
    ap = (ampm or fallback_ampm or "").replace(".", "").lower()
    hour = int(h)
    if ap.startswith("p"):
        return hour + 12 if hour < 12 else hour
    if ap.startswith("a"):
        return 0 if hour == 12 else hour
    return hour  # bare "13:00" is 24-hour; "1:00" is 1am


def _year_for(month: int, day: int, hour: int, minute: int, now: datetime, tz: tzinfo) -> datetime | None:
    """The year that puts this date nearest to now: last Dec is not next Dec."""
    best: datetime | None = None
    for y in (now.year - 1, now.year, now.year + 1):
        try:
            dt = datetime(y, month, day, hour, minute, tzinfo=tz)
        except ValueError:
            continue
        if best is None or abs((dt - now).total_seconds()) < abs((best - now).total_seconds()):
            best = dt
    return best


def parse_times(text: str | None, now: datetime | None = None, tz_name: str = DEFAULT_TZ) -> list[Slot]:
    """Every "Tue Sep 8, 1:00-1:20pm PT" in the text, in the order it appears.

    Each entry: {text, start, end, tz_named}. Times with no am/pm are read as 24-hour, which is
    why "1:00" with no marker lands at 01:00 and trips the business-hours rule instead of being
    guessed into the afternoon.
    """
    tz = zone(tz_name)
    now = (now or datetime.now(tz)).astimezone(tz)
    text = text or ""
    out: list[Slot] = []
    for m in TIME_RE.finditer(text):
        mon = MONTHS.get(m.group("mon")[:3].lower())
        if not mon:
            continue  # pragma: no cover - regex guarantees it
        hour = _hour24(m.group("h"), m.group("ap"), m.group("ap2") or "")
        minute = int(m.group("min") or 0)
        if hour > 23 or minute > 59:
            continue
        named_tz = zone(TZ_ZONES[" ".join(m.group("tz").lower().split())]) if m.group("tz") else None
        start = _year_for(mon, int(m.group("day")), hour, minute, now, named_tz or tz)
        if start is None:
            continue
        end: datetime | None = None
        if m.group("h2"):
            h2 = _hour24(m.group("h2"), m.group("ap2") or m.group("ap"))
            min2 = int(m.group("min2") or 0)
            if h2 <= 23 and min2 <= 59:
                end = start.replace(hour=h2, minute=min2)
                if end <= start:
                    end = start + timedelta(minutes=DEFAULT_MEETING_MINUTES)
        start, end = start.astimezone(tz), end and end.astimezone(tz)
        # Search the whole text from the window's start so a window that begins inside "meet" keeps its real word edge.
        nearby = TZ_RE.search(text, max(0, m.start() - 40))
        named = bool(m.group("tz")) or bool(nearby and nearby.start() < m.end() + 40)
        out.append({"text": " ".join(m.group(0).split()), "start": start, "end": end, "tz_named": named})
    return out


def overlaps(
    start: datetime,
    end: datetime,
    busy: Iterable[tuple[datetime, datetime]] | None,
    buffer_minutes: int = BUFFER_MINUTES,
) -> list[tuple[datetime, datetime]]:
    """The busy intervals this slot collides with once the buffer is applied both sides."""
    pad = timedelta(minutes=buffer_minutes)
    lo, hi = start - pad, end + pad
    return [(b0, b1) for b0, b1 in (busy or []) if b0 < hi and lo < b1]


# ---------------------------------------------------------------- the lint


def run(
    body: object,
    subject: str | None = "",
    to: Iterable[object] | None = (),
    cc: Iterable[object] | None = (),
    slug: object = "",
    reply_to: object = "",
    is_reply: bool | None = None,
    thread_participants: Iterable[object] | None = None,
    now: datetime | None = None,
    tz_name: str = DEFAULT_TZ,
    busy: Iterable[tuple[datetime, datetime]] | None = None,
    check_calendar: bool = False,
    slot: object = None,
    minutes: int = DEFAULT_MEETING_MINUTES,
) -> Result:
    """Every rule, in id order. Returns a Result; nothing here raises on a bad draft."""
    body = body if isinstance(body, str) else ""
    subject = subject or ""
    to = [str(a).strip().lower() for a in (to or []) if str(a).strip()]
    cc = [str(a).strip().lower() for a in (cc or []) if str(a).strip()]
    slug = str(slug or "").strip().lower()
    if is_reply is None:
        is_reply = bool(reply_to) or bool(re.match(r"(?i)^\s*re\s*:", subject))
    f: list[Finding] = []

    # -- content ----------------------------------------------------
    if any(PRESIGNED.search(url.split("#", 1)[0].partition("?")[2]) for url in URL_RE.findall(body)):
        f.append(finding("L011", "error", "presigned S3 URL in the text", "Remove presigned links."))

    left = [p for p in PLACEHOLDERS if p in body or p in subject]
    if left:
        f.append(
            finding(
                "L020",
                "error",
                "placeholder left in: " + ", ".join(left),
                "Fill every hole before drafting. Nothing in angle brackets or braces survives into a message.",
            )
        )
    text = body + "\n" + subject
    if SECRET_SHAPE.search(text):
        f.append(
            finding(
                "L030",
                "error",
                "something shaped like a secret is in the text",
                "Remove the credential. Rotate it if it was real.",
            )
        )
    leaks = [p for p in INTERNAL_MARKS if p in text]
    repos = {m.group(0).lower() for m in REPO_REF.finditer(text)}
    if slug:
        for name in re.findall(r"(?<![\w-])bot-" + re.escape(slug) + r"(?![\w-])", text.lower()):
            if name + "/" not in repos:
                repos.add(name)
    leaks += sorted(repos)
    if leaks:
        f.append(
            finding(
                "L040",
                "error",
                "internal-only reference: " + ", ".join(leaks),
                "The reader does not have the hub. Say the thing in plain words "
                "instead of pointing at a path, a bucket or a repo.",
            )
        )
    refs = ISSUE_REF.findall(body)
    if refs:
        f.append(
            finding(
                "L041",
                "warn",
                "looks like a hub Issue reference: " + ", ".join(refs[:3]),
                "If that is an invoice or order number the reader gave you, it is "
                "fine. If it is a hub Issue, take it out.",
            )
        )

    # -- replies ----------------------------------------------------
    if is_reply and not reply_to:
        f.append(
            finding(
                "L070",
                "warn",
                "this reads as a reply but no --reply-to was given",
                "Pass --reply-to <thread-id> so the message lands in the thread with In-Reply-To and References set.",
            )
        )
    if reply_to and thread_participants is not None:
        known = {str(a).strip().lower() for a in thread_participants}
        strangers = sorted(set(to + cc) - known)
        if strangers:
            f.append(
                finding(
                    "L071",
                    "warn",
                    "not on that thread: " + ", ".join(strangers),
                    "A reply goes to the people already on the thread. Writing to "
                    "someone new is a new message, with its own policy check.",
                )
            )

    # -- scheduling -------------------------------------------------
    if check_calendar:
        times = parse_times(body, now=now, tz_name=tz_name)
        clashes = [
            t["text"]
            for t in times
            if overlaps(t["start"], t["end"] or (t["start"] + timedelta(minutes=minutes)), busy)
        ]
        if clashes:
            f.append(
                finding(
                    "L066",
                    "error",
                    "not free with a 30-minute buffer: " + ", ".join(clashes),
                    "Every calendar on that mailbox counts as busy "
                    "(policies/shared-rules.md). Take the times from `mail slots`.",
                )
            )
    return result(f)
