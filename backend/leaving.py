# pyright: strict
"""What taking a person off the team moves, worked out before it happens, kept when it happens, and put back on Restore.

`preview` is the one read behind Settings > People > Remove, `tico human leaving` and
`GET /api/v2/humans/{pid}/leaving`. `access.leave` applies what it lists and stores `record` on a `person.left`
event; `restore` reads that event back: the reports move back to the person (all but those moved by hand since), and
it names the plans that went, which only the person can reconnect."""

import json
from typing import Any, cast

from . import hubdb as H_
from . import people as P_

Row = dict[str, Any]
# Untyped helpers, as Any so this strict module checks its own code.
H: Any = H_
P: Any = P_

LEFT = "person.left"


def plans(c: Any, owner: str) -> list[Row]:
    """The model plans `owner` (an actor) connected that leaving removes, each with the bots that lose their model:
    the plans they own, then their pooled seat. One read for the preview and for the leave itself."""
    if not H._has_table(c, "model_subscriptions"):
        return []
    from .model_subscriptions import KINDS

    out: list[Row] = []
    for s in c.execute(
        "SELECT id,name,kind FROM model_subscriptions WHERE owner_id=? ORDER BY created_at,id", (owner,)
    ).fetchall():
        bots: list[str] = [
            r[0]
            for r in c.execute("SELECT bot FROM agent_subscriptions WHERE subscription_id=? ORDER BY bot", (s["id"],))
        ]
        kind = (KINDS.get(s["kind"]) or {}).get("name") or s["kind"]
        out.append({"id": s["id"], "name": s["name"] or kind, "kind": kind, "bots": bots})
    pooled: list[str] = [
        r[0]
        for r in c.execute(
            "SELECT DISTINCT bot FROM agent_subscriptions WHERE kind='pool' AND person=? ORDER BY bot", (owner,)
        )
    ]
    if pooled:
        out.append({"id": "", "name": "Pooled plans", "kind": "pool", "bots": pooled})
    return out


def reports(people: list[Row], pid: str) -> list[str]:
    """The people who report to `pid` and move up when they leave."""
    return [p["id"] for p in people if p.get("reports_to") == pid and p["id"] != pid]


def record(c: Any, people: list[Row], row: Row) -> Row:
    """What `access.leave` stores on the `person.left` event, read before it changes anything."""
    owner = H.human_actor(row["id"])
    found = plans(c, owner)
    return {
        "reports": reports(people, row["id"]),
        "to": row.get("reports_to") or "",
        "plans": [{"name": p["name"], "kind": p["kind"], "bots": list(p["bots"])} for p in found],
        "bots": sorted({b for p in found for b in p["bots"]}),
    }


def _bot(c: Any, bot: str) -> Row:
    row: Row = H.bot(c, bot) or {}
    return {"id": bot, "slug": row.get("slug") or bot, "name": row.get("display_name") or row.get("slug") or bot}


def _name(roster: Row, pid: str) -> Row:
    person: Row = P.person(pid, roster) or {}
    return {"id": pid, "name": person.get("name") or person.get("email") or pid}


def preview(c: Any, roster: Row, pid: str) -> Row:
    """What removing `pid` would do, changing nothing. Every list is empty when it has nothing to move."""
    person: Row | None = P.person(pid, roster)
    owner = H.human_actor(pid)
    people: list[Row] = roster.get("people") or []
    found = plans(c, owner)
    to: str = (person.get("reports_to") or "") if person else ""
    who = (owner, pid)
    tasks: int = c.execute(
        "SELECT count(*) FROM tasks WHERE owner_id IN (?,?) AND status='open'",
        who,
    ).fetchone()[0]
    # The OKs still asked of them on open tasks.
    asks: int = c.execute(
        "SELECT count(*) FROM requirements r JOIN visits v ON v.id = r.visit_id AND v.left_at IS NULL "
        "JOIN tasks t ON t.id = v.task_id AND t.status = 'open' WHERE r.person_id IN (?,?) AND r.withdrawn_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM answers a WHERE a.requirement_id = r.id AND a.visit_id = v.id "
        "AND a.undone_at IS NULL AND a.answer NOT IN ('give', 'again'))",
        who,
    ).fetchone()[0]
    mailbot: Row | None = None
    if person and person.get("inbox_bot"):
        from . import routines as routines_

        routines: Any = routines_

        mailbot = {
            **_bot(c, person["inbox_bot"]),
            "address": routines.message_bot_mailbox(c, person, person["inbox_bot"]),
        }
    org: dict[str, Row] = roster.get("org_groups") or {}
    groups = [
        {"id": gid, "name": g.get("name") or gid} for gid, g in sorted(org.items()) if g.get("lead") == "person:" + pid
    ]
    return {
        "person": _name(roster, pid),
        "plans": [{**p, "bots": [_bot(c, b) for b in p["bots"]]} for p in found],
        "bots": [_bot(c, b) for b in sorted({b for p in found for b in p["bots"]})],
        "reports": [_name(roster, r) for r in reports(people, pid)],
        "to": _name(roster, to) if to else None,
        "tasks": tasks,
        "asks": asks,
        "message_bot": mailbot,
        "groups": groups,
    }


def last_record(c: Any, pid: str) -> tuple[Row, int] | None:
    """The newest `person.left` record for `pid`, with its event's rowid (what came after it is newer)."""
    row = c.execute(
        "SELECT detail,rowid FROM events WHERE action=? AND target=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (LEFT, pid),
    ).fetchone()
    if not row:
        return None
    try:
        found: Any = json.loads(row[0] or "{}")
    except ValueError:
        return None
    return (cast(Row, found), int(row[1])) if isinstance(found, dict) else None


def moved_by_hand(c: Any, rid: str, after: int) -> bool:
    """Whether someone set `rid`'s manager since the event at rowid `after`: in Settings (or the API), or through a
    directory sync. A move back to the same manager still counts: that person chose where they report."""
    for action, detail in c.execute(
        "SELECT action,detail FROM events WHERE target=? AND rowid>? AND action IN"
        " ('person.updated','directory.person_updated')",
        (rid, after),
    ):
        try:
            seen: Any = json.loads(detail or "{}")
        except ValueError:
            continue
        if not isinstance(seen, dict):
            continue
        said = cast(Row, seen)
        if action == "person.updated" and said.get("reports_to") is not None:
            return True
        if action == "directory.person_updated" and "manager" in (said.get("fields") or []):
            return True
    return False


def above(people: list[Row], pid: str) -> set[str]:
    """Everyone over `pid` on the chart, left or not: their manager, that manager's, and so on, then the top ("")."""
    from . import org_chain

    return org_chain.person_chain(people, pid)


def restore(
    c: Any, people: list[Row], pid: str, *, actor: str | None = None, roster: Row | None = None, via: str | None = None
) -> Row:
    """Move `pid`'s reports back to them, in `people` (the caller's list, mutated), and say what could not come back.
    A report someone gave a manager by hand since the removal stays where they put them, as does one whose manager now
    is not over `pid` (a closer manager of theirs is back first). A report who has left since moves back too, so
    restoring people in any order, after removing them in any order and as often, rebuilds the chart between them."""
    found = last_record(c, pid)
    kept: Row = found[0] if found else {}
    after = found[1] if found else 0
    index = {p["id"]: i for i, p in enumerate(people)}
    over = above(people, pid)
    moved: list[Row] = []
    reassigned: list[tuple[str, str]] = []
    ids: list[str] = kept.get("reports") or []
    for rid in ids:
        i = index.get(rid)
        # Removals since moved them up only, and restores of managers over `pid` brought them back down to those: so
        # one now under someone over `pid` is where those moves left them (Cara leaves, then Ben: Dee goes to Ben, then
        # to Ana, and restoring Cara first brings Dee back from Ana). One under a manager now back below `pid` (Ben
        # restored after Cara found Dee under Cara) stays.
        if i is None or (people[i].get("reports_to") or "") not in over or moved_by_hand(c, rid, after):
            continue
        old_boss = str(people[i].get("reports_to") or "")
        people[i] = {**people[i], "reports_to": pid}
        if old_boss != pid:
            reassigned.append((rid, old_boss))
        if not people[i].get("hidden"):
            moved.append({"id": rid, "name": people[i].get("name") or people[i].get("email") or rid})
    if reassigned:
        from . import access as Access

        snap = {**(roster or {}), "people": people}
        for rid, old_boss in reassigned:
            Access.record_reports_to_change(
                c,
                actor=actor or H.TICO_ACTOR,
                pid=rid,
                old_boss=old_boss,
                new_boss=pid,
                roster=snap,
                via=via or "restore",
            )
    # Each plan with the bots that ran on it. A record from before plans named their bots lists them once, beside.
    plans: list[Row] = [
        {
            "name": p.get("name") or "",
            "kind": p.get("kind") or "",
            **({"bots": [_bot(c, b) for b in p["bots"]]} if "bots" in p else {}),
        }
        for p in cast(list[Row], kept.get("plans") or [])
    ]
    lost: list[str] = kept.get("bots") or []
    me: Row = people[index[pid]] if pid in index else {}
    name = me.get("name") or me.get("email") or pid
    return {"name": name, "reports": moved, "plans": plans, "bots": [_bot(c, b) for b in lost]}
