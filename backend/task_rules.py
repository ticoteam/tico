"""The org chart's fixed departments, and which one a teammate is in.

A department tag is one of these fixed ids, never an arbitrary group name: a group whose id is one of them is that
department, and a group inside it counts as it. The outgoing webhooks, the General Manager and the routines list read
them here.

The task rule that closed a done task after a day went with the old engine: a task that is Done stays Done.
"""

from . import groups, people
from .store import H

DEPARTMENTS = (
    ("sales", "Sales"),
    ("marketing", "Marketing"),
    ("support", "Customer Support"),
    ("finance", "Finance"),
    ("operations", "Operations"),
    ("legal", "Legal"),
    ("hr", "HR"),
    ("product", "Product"),
    ("engineering", "Engineering"),
    ("success", "Success"),
    ("corporate", "Corporate"),
)
DEPARTMENT_IDS = tuple(gid for gid, _ in DEPARTMENTS)


def departments(settings=None):
    """The fixed departments as {id, name}, in order."""
    return [{"id": gid, "name": name} for gid, name in DEPARTMENTS]


def department_of(c, settings, actor):
    roster = groups._roster(c)
    if H.is_human(actor):
        person = people.person(H.actor_id(actor), roster) or {}
        gid = person.get("team") if not person.get("hidden") else None
    elif H.is_bot(actor):
        gid = people.team_of(H.actor_id(actor), groups._configs(c), roster)
    else:
        return None
    allowed = set(DEPARTMENT_IDS)
    # A subgroup inherits its fixed department; a similarly named arbitrary group grants nothing.
    return next((g for g in people.group_chain(gid, roster) if g in allowed), None)
