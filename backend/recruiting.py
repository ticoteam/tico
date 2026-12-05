"""A Recruiting seat as the org chart shows it (docs/onboarding.md, "Recruiting a seat"; bot-lifecycle-spec.md section 2).

A Recruiting seat (backend/lifecycle.py) holds a role's place on the org chart, with a job description and a reporting
line, and no bot. Nobody drafts its description from a template catalog and nothing picks a template to fill it: a
person writes the description, and a seat is filled by a bot made from scratch (a cloud agent's add,
backend/cloud_agents.py) or closed. `view` is the seat with whose words its description is and whether the caller may
edit it."""

from . import hubdb as H
from . import lifecycle
from .store import Problem


def _may_edit(auth, c, who, row):
    try:
        lifecycle._may_place(auth, c, who, row["reports_to"])
        return True
    except Problem:
        return False


def view(auth, c, who, row):
    seat = lifecycle._seat(row)
    by = str(row["description_by"] or "")
    seat.update(
        description_by="person" if by.startswith("human:") or by == lifecycle.EARLIER else "chart",
        can_edit=_may_edit(auth, c, who, row),
    )
    if str(row["reports_to"] or "").startswith(lifecycle.SEAT_PREFIX):
        seat["reports_now"] = _reports_now(auth, c, who, row)
    return seat


def _reports_now(auth, c, who, row):
    """Who a bot hired into this seat reports to until its manager seat is hired (`lifecycle.bot_parent`), and that
    seat's title: the Hire page says both in one line. The name is "" when the caller may not see that person or bot."""
    manager = c.execute(
        "SELECT title FROM seats WHERE id=? AND closed_at IS NULL", (row["reports_to"][len(lifecycle.SEAT_PREFIX) :],)
    ).fetchone()
    return {
        "name": boss_name(auth, c, who, lifecycle.bot_parent(c, row["reports_to"])),
        "until": manager["title"] if manager else "",
    }


def show(auth, c, who, seat_id):
    return view(auth, c, who, lifecycle.seat(c, seat_id))


def end_draft(c, row, why):
    """Close a draft task an earlier release asked the Strategy Owner for, once the seat is filled, closed or written by a
    person: nothing drafts a seat's description in the background any more."""
    task = H.task(c, row["draft_task"]) if row["draft_task"] else None
    if task and task["status"] in H.ACTIVE_STATUSES:
        H.attempt(c, H.task_close, task["owner_id"], task["id"], why[:500], task["version"])


def boss_name(auth, c, who, reports_to):
    """Who a draft's seat would report to, by name: a person's, a bot's or another seat's title, but only one the caller
    could post under and, for a bot, may see. Anyone else is left out (""), so a draft never carries a name the caller
    may not read."""
    reports = str(reports_to or "").strip()
    if not reports:
        return ""
    try:
        reports = lifecycle._reports_to(c, reports)
        lifecycle._may_place(auth, c, who, reports)
    except Problem:
        return ""
    if reports.startswith("human:"):
        return (H.human(c, reports[6:]) or {}).get("name") or ""
    if reports.startswith(lifecycle.SEAT_PREFIX):
        row = c.execute("SELECT title FROM seats WHERE id=?", (reports[len(lifecycle.SEAT_PREFIX) :],)).fetchone()
        return row["title"] if row else ""
    if not auth.bot_accesses(c, who, [reports]).get(reports, {}).get("see"):
        return ""
    return (H.bot(c, reports) or {}).get("display_name") or ""
