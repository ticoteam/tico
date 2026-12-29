"""Task caps (redesign/CONTRACT.md §1): how many tasks a teammate may send another each day.

A cap row `{sender, receiver, per_day}` limits the tasks `sender` creates for `receiver`, or hands to them, since local
midnight in the team's time zone. The hub checks it first on every task create and owner change, before automations,
wakes and the LLM checks: over the cap the write is refused with a 409 whose body is the flat payload CONTRACT §1 names,
and no task row is written. A task the sender closed before the receiver changed it leaves the count. Own work (the
one making the change is the owner) is never capped; no row means no cap; 0 blocks the pair.

Who sets a cap: the owner and the bot administrators (anyone), a group lead (the teammates in the groups it leads), and a
bot for its own sends, which is a proposal the top of the org OKs from its preview (backend/proposals.py); on that OK
the hub applies it itself (CONTRACT §5). The receiver must be a manager above the sender at any level of the org chart. Every
change is one audit row (backend/audit_log.py) with the cap before and after. Sends are recorded, so a cap set later counts
today's tasks.
"""

from datetime import datetime, timezone

from fastapi import Query, Request
from pydantic import Field

from . import api_routing, audit_log
from .models import ID, Contract
from .store import H, Problem
from .api_contract import api_v2, error
from .api_answers.tasks import TaskCapWrite, TaskCaps
from .deps import Injected

MAX = 100_000


class Capped(Problem):
    """The 409 a task over its cap gets: the flat payload CONTRACT §1 names. Nothing is written."""

    def __init__(self, payload):
        super().__init__("task_cap", payload["message"], 409)
        self.payload = payload


class TaskCap(Contract):
    """A cap on the tasks `sender` sends `receiver` a day. null (or left out) removes it; 0 blocks the pair."""

    sender: ID
    receiver: ID
    per_day: int | None = Field(default=None, ge=0, le=MAX)


class TaskCapPair(Contract):
    """The two teammates a cap is between, for DELETE."""

    sender: ID
    receiver: ID


# ---------------------------------------------------------------------------------------------------- refs and actors
def ref(actor):
    """An actor as CONTRACT §1 writes it: `person:<id>` or `bot:<slug>`."""
    kind, _, ident = str(actor or "").partition(":")
    return ("person:" if kind == "human" else "bot:") + ident


def actor(value):
    """A teammate ref (`person:<id>`, `bot:<slug>`, or an actor) as an actor string, or None when it is none of those."""
    text = str(value or "").strip()
    if text.startswith("person:"):
        text = "human:" + text[len("person:") :]
    return text if text.startswith(("bot:", "human:")) else None


def _person(c, pid):
    from . import groups as G
    from . import people as P

    return P.person(pid, G._roster(c))


def _teammate(c, value):
    """The actor a request names, which must be a bot or a person that exists."""
    found = actor(value) or (H.resolve_actor(c, str(value)) if value else None)
    kind, _, ident = (found or "").partition(":")
    if kind == "bot":
        ident = (H.resolve_bot(c, ident) or {}).get("id", ident)
        found = "bot:" + ident
    exists = (kind == "bot" and H.bot(c, ident)) or (kind == "human" and _person(c, ident))
    if not exists:
        raise Problem("not_found", f"Unknown teammate: {value}", 404)
    return found


def _name(c, who):
    kind, _, ident = who.partition(":")
    if kind == "bot":
        return (H.bot(c, ident) or {}).get("display_name") or ident
    return (_person(c, ident) or {}).get("name") or ident


# ---------------------------------------------------------------------------------------------------- the org chart
def above(c, who):
    """The teammates above `who` (an actor) on the org chart, nearest first, as actors. A manager at any level counts."""
    from . import groups as G
    from . import org_chain

    return org_chain.ancestors(who, G._roster(c), G._configs(c), G._archived(c), bare_people=True, use_group_lead=True)


def _team(c, who, roster, configs):
    from . import people as P

    kind, _, ident = who.partition(":")
    if kind == "bot":
        return P.team_of(ident, configs, roster) or ""
    return (P.person(ident, roster) or {}).get("team") or ""


def led(c, who, teammate):
    """Whether `who` (an actor) leads a group `teammate` is in, or a group nested under one it leads."""
    from . import groups as G
    from . import people as P

    roster, configs = G._roster(c), G._configs(c)
    led_ids = {gid for gid in (roster.get("org_groups") or {}) if actor(G.lead_of(gid, roster, configs)) == who}
    team = _team(c, teammate, roster, configs)
    return bool(led_ids and team) and any(team in P.group_and_below(gid, roster) for gid in led_ids)


# ---------------------------------------------------------------------------------------------------- the count
def _midnight():
    """Local midnight in the team's time zone, in the UTC timestamp format every row uses."""
    from .updates import ZONE

    start = datetime.now(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _acted(c, row, receiver):
    """Whether the receiver changed the task after it arrived and before the sender closed it: an event on the task or a
    message in its conversation from the receiver (a status, a step, a comment, an answer)."""
    window = (row["sent_at"], row["closed_at"])  # both ends inclusive: a comment in the same instant as the send counts
    if c.execute(
        "SELECT 1 FROM events WHERE target=? AND actor=? AND created_at>=? AND created_at<=? LIMIT 1",
        (row["task_id"], receiver, *window),
    ).fetchone():
        return True
    return (
        bool(row["conversation_id"])
        and c.execute(
            "SELECT 1 FROM messages WHERE conversation_id=? AND sender_id=? AND created_at>=? AND created_at<=? LIMIT 1",
            (row["conversation_id"], receiver, *window),
        ).fetchone()
        is not None
    )


def counted(c, sender, receiver):
    """The tasks `sender` sent `receiver` today that still count, oldest first. A task the sender closed before the
    receiver acted on leaves the count."""
    rows = c.execute(
        "SELECT s.task_id, s.sent_at, t.title, t.status, t.closed_at, t.closed_by_id, t.conversation_id "
        "FROM task_cap_log s LEFT JOIN tasks t ON t.id = s.task_id "
        "WHERE s.sender=? AND s.receiver=? AND s.sent_at>=? ORDER BY s.sent_at",
        (sender, receiver, _midnight()),
    ).fetchall()
    return [
        dict(row)
        for row in rows
        if not (row["closed_by_id"] == sender and row["closed_at"] and not _acted(c, row, receiver))
    ]


def record(c, task_id, sender, receiver, at=None):
    """A send: `sender` created the task for `receiver`, or handed it to them. Every send is kept: a later hand-over of
    the same task adds a row and never takes an earlier send out of its sender's count. `at`: when it was sent, now
    unless given. A new task's send is stamped with the task's own `created_at`: one write, one moment, however long
    the rest of the write takes, so the log reads it as made with the task (scripts/reach_dry_run.py)."""
    if not str(sender).startswith(("bot:", "human:")) or not receiver or sender == receiver:
        return
    c.execute(
        "INSERT OR IGNORE INTO task_cap_log(task_id, sender, receiver, sent_at) VALUES(?,?,?,?)",
        (task_id, sender, receiver, at or H.now()),
    )


def _payload(c, sender, receiver, cap, today):
    """CONTRACT §1's 409 body. `via` is the manager to go through, set only for a cap of 0."""
    chain = above(c, sender)
    via = chain[chain.index(receiver) - 1] if receiver in chain and chain.index(receiver) > 0 else None
    if cap == 0:
        message = f"{_name(c, receiver)} takes no tasks from {_name(c, sender)}."
        message += f" Go through {_name(c, via)}." if via else ""
    else:
        open_now = sum(1 for row in today if not row["closed_at"])
        message = f"{_name(c, receiver)} takes {cap} tasks a day from {_name(c, sender)} and {open_now} are open."
    payload = {
        "error": "task_cap",
        "cap": cap,
        "count": len(today),
        "receiver": ref(receiver),
        "today": [{"id": row["task_id"], "title": row["title"] or "", "status": row["status"] or ""} for row in today],
        "message": message + " Nothing was queued.",
    }
    if cap == 0 and via:
        payload["via"] = ref(via)
    return payload


def _blocked_line(c, sender, receiver):
    return c.execute(
        "SELECT id, per_day, blocked, explicit_line, org_rule_id, updated_at, updated_by_id FROM reach_lines "
        "WHERE sender_id=? AND receiver_id=? AND task_blocked=1 LIMIT 1",
        (sender, receiver),
    ).fetchone()


def check(c, sender, owner):
    """Refuse the send `sender` makes `owner` when that pair's cap is used up or blocked: raises Capped (a 409) and
    writes nothing. Own work and a pair with no cap or block pass."""
    if not sender or not owner or sender == owner:
        return
    if _blocked_line(c, sender, owner):
        raise Capped(_payload(c, sender, owner, 0, counted(c, sender, owner)))
    row = c.execute("SELECT per_day FROM task_caps WHERE sender=? AND receiver=?", (sender, owner)).fetchone()
    if not row or row["per_day"] is None:
        return
    today = counted(c, sender, owner)
    if len(today) < row["per_day"]:
        return
    raise Capped(_payload(c, sender, owner, row["per_day"], today))


# ---------------------------------------------------------------------------------------------------- the caps
def current(c, sender, receiver):
    row = c.execute("SELECT per_day FROM task_caps WHERE sender=? AND receiver=?", (sender, receiver)).fetchone()
    if row:
        return row["per_day"]
    return 0 if _blocked_line(c, sender, receiver) else None


def for_sender(c, sender):
    """Active task caps and task blocks for `sender`, sorted as `(receiver, per_day)` (matching `_listing`)."""
    by_receiver = {
        row["receiver"]: int(row["per_day"])
        for row in c.execute("SELECT receiver, per_day FROM task_caps WHERE sender=?", (sender,))
    }
    managers = None
    for row in c.execute("SELECT receiver_id FROM reach_lines WHERE sender_id=? AND task_blocked=1", (sender,)):
        receiver = row["receiver_id"]
        if receiver in by_receiver or not receiver.startswith(("bot:", "human:")):
            continue
        if managers is None:
            managers = set(above(c, sender))
        if receiver in managers:
            by_receiver[receiver] = 0
    return sorted(by_receiver.items())


def _archived_actors(c):
    from . import groups as G

    return {H.bot_actor(slug) for slug in G._archived(c)}


def all_pairs(c):
    """All active task caps and task blocks, sorted as `(sender, receiver, per_day)` (matching `_listing`)."""
    archived = _archived_actors(c)
    by_pair = {
        (row["sender"], row["receiver"]): int(row["per_day"])
        for row in c.execute("SELECT sender, receiver, per_day FROM task_caps")
        if row["sender"] not in archived
    }
    above_cache = {}
    for row in c.execute("SELECT sender_id, receiver_id FROM reach_lines WHERE task_blocked=1"):
        snd, rcv = row["sender_id"], row["receiver_id"]
        if (snd, rcv) in by_pair or not (snd.startswith(("bot:", "human:")) and rcv.startswith(("bot:", "human:"))):
            continue
        if snd not in above_cache:
            above_cache[snd] = set(above(c, snd))
        if rcv in above_cache[snd]:
            by_pair[(snd, rcv)] = 0
    return sorted((snd, rcv, per_day) for (snd, rcv), per_day in by_pair.items())


def _cap(sender, receiver, per_day):
    return {"sender": ref(sender), "receiver": ref(receiver), "per_day": per_day}


def _clear_block(c, actor_, sender, receiver):
    blocked = _blocked_line(c, sender, receiver)
    if not blocked:
        return
    if (
        blocked["explicit_line"]
        or blocked["per_day"] is not None
        or blocked["blocked"]
        or blocked["org_rule_id"] is not None
    ):
        c.execute(
            "UPDATE reach_lines SET task_blocked=0, updated_at=?, updated_by_id=? WHERE id=?",
            (H.now(), actor_, blocked["id"]),
        )
    else:
        c.execute("DELETE FROM reach_lines WHERE id=?", (blocked["id"],))


def apply(c, actor_, sender, receiver, per_day, via=None):
    """Save a cap (or remove it, with None) and audit the change: the whole cap before and after, null where there was none
    or it is removed. `per_day == 0` synchronously sets `reach_lines.task_blocked = 1` (gating tasks only, never touching
    admin `reach_lines.blocked` or independently configured positive `reach_lines.per_day`). `via` names the approval."""
    before = current(c, sender, receiver)
    if per_day == 0:
        if before == 0:
            return
        now = H.now()
        c.execute("DELETE FROM task_caps WHERE sender=? AND receiver=?", (sender, receiver))
        existing = c.execute(
            "SELECT id, per_day, blocked, task_blocked FROM reach_lines WHERE sender_id=? AND receiver_id=?",
            (sender, receiver),
        ).fetchone()
        if existing:
            # Preserve any independently configured reach_lines.blocked, positive per_day (> 0), or org_rule_id.
            c.execute(
                "UPDATE reach_lines SET task_blocked=1, updated_at=?, updated_by_id=? WHERE id=?",
                (now, actor_, existing["id"]),
            )
        else:
            c.execute(
                "INSERT INTO reach_lines(id, sender_id, receiver_id, per_day, blocked, task_blocked, explicit_line, "
                "org_rule_id, created_at, updated_at, created_by_id, updated_by_id) VALUES(?,?,?,NULL,0,1,0,NULL,?,?,?,?)",
                (H.new_id(), sender, receiver, now, now, actor_, actor_),
            )
        audit_log.write(
            c,
            actor_,
            f"task_cap:{ref(sender)}>{ref(receiver)}",
            None if before is None else _cap(sender, receiver, before),
            _cap(sender, receiver, 0),
            via,
        )
        return
    if before == per_day:
        return
    _clear_block(c, actor_, sender, receiver)
    if per_day is None:
        c.execute("DELETE FROM task_caps WHERE sender=? AND receiver=?", (sender, receiver))
    else:
        c.execute(
            "INSERT INTO task_caps(sender, receiver, per_day, updated_at, updated_by) VALUES(?,?,?,?,?) "
            "ON CONFLICT(sender, receiver) DO UPDATE SET per_day=excluded.per_day, updated_at=excluded.updated_at, "
            "updated_by=excluded.updated_by",
            (sender, receiver, per_day, H.now(), actor_),
        )
    audit_log.write(
        c,
        actor_,
        f"task_cap:{ref(sender)}>{ref(receiver)}",
        None if before is None else _cap(sender, receiver, before),
        None if per_day is None else _cap(sender, receiver, per_day),
        via,
    )


def propose(c, who, sender, receiver, per_day):
    """A bot's own cap as a proposal the top of the org OKs (backend/proposals.py). Returns the OK's id."""
    from . import proposals

    asked = proposals.propose(
        c, who, "task_cap", {"sender": ref(sender), "receiver": ref(receiver), "per_day": per_day}
    )
    return asked["requirement_id"]


def apply_approved(c, actor_, rid, change):
    """A person OK'd a bot's cap change: the hub applies it, audited with the OK as `via` (backend/proposals.py uses
    the OK and tells Agent Ops). The receiver must still be a manager above the sender."""
    sender, receiver = _teammate(c, change.sender), _teammate(c, change.receiver)
    if receiver not in above(c, sender):
        raise Problem("validation", "The receiver is no longer a manager above the sender", 422)
    apply(c, actor_, sender, receiver, change.per_day, via=f"approval:{rid}")


def prune_stale(c):
    """Drop caps, task blocks, and pending cap proposals whose receiver is no longer a manager above the sender.

    Archived senders keep their caps and blocks until restored, so archiving and restoring a bot under the same
    manager never silently strips its restrictions; pending cap proposals for archived senders are withdrawn so
    un-approvable cards do not linger.
    """
    from . import proposals, task_asks

    archived = _archived_actors(c)
    above_cache = {}

    def _managers(sender):
        if sender not in above_cache:
            above_cache[sender] = set(above(c, sender))
        return above_cache[sender]

    for row in c.execute("SELECT sender, receiver FROM task_caps").fetchall():
        if row["sender"] not in archived and row["receiver"] not in _managers(row["sender"]):
            apply(c, H.TICO_ACTOR, row["sender"], row["receiver"], None, via="reparent")
    for row in c.execute("SELECT sender_id, receiver_id FROM reach_lines WHERE task_blocked=1").fetchall():
        snd, rcv = row["sender_id"], row["receiver_id"]
        if (
            snd not in archived
            and snd.startswith(("bot:", "human:"))
            and rcv.startswith(("bot:", "human:"))
            and rcv not in _managers(snd)
        ):
            apply(c, H.TICO_ACTOR, snd, rcv, None, via="reparent")
    for found, change in proposals.waiting(c, "task_cap"):
        snd, rcv = actor(change.get("sender")), actor(change.get("receiver"))
        if snd and rcv and rcv not in _managers(snd):
            task_asks.withdraw(c, found["requirement_id"], "A teammate in it moved in the org chart.")


def forget(c, teammate):
    """A teammate moved to another group: the caps that name it go, and so do the cap proposals a person has yet to OK,
    so its new pairs start uncapped. Each removed cap is audited as the hub's own change."""
    from . import proposals, task_asks

    if not teammate:
        return
    for row in c.execute(
        "SELECT sender, receiver FROM task_caps WHERE sender=? OR receiver=?", (teammate, teammate)
    ).fetchall():
        apply(c, H.TICO_ACTOR, row["sender"], row["receiver"], None, via="group move")
    for row in c.execute(
        "SELECT sender_id, receiver_id FROM reach_lines WHERE task_blocked=1 AND (sender_id=? OR receiver_id=?)",
        (teammate, teammate),
    ).fetchall():
        if row["sender_id"].startswith(("bot:", "human:")) and row["receiver_id"].startswith(("bot:", "human:")):
            apply(c, H.TICO_ACTOR, row["sender_id"], row["receiver_id"], None, via="group move")
    named = ref(teammate)
    for found, change in proposals.waiting(c, "task_cap"):
        if named in (change.get("sender"), change.get("receiver")):
            task_asks.withdraw(c, found["requirement_id"], "A teammate in it moved group.")


def may_set(c, auth, who, sender):
    """`direct` for the owner, the bot administrators and a group lead over the sender; `proposal` for the bot itself;
    anything else is refused."""
    if who.role == "owner" or auth.bot_admin(who) or led(c, who.actor, sender):
        return "direct"
    if who.role == "bot" and who.actor == sender:
        return "proposal"
    raise Problem(
        "forbidden", "Only the owner, an admin or the sender's group lead sets a task cap; a bot proposes its own", 403
    )


def _proposals(c):
    """The bots' cap changes a person has yet to OK."""
    from . import proposals

    return [
        {
            "id": found["requirement_id"],
            "sender": change.get("sender"),
            "receiver": change.get("receiver"),
            "per_day": change.get("per_day"),
            "status": "pending",
            "proposed_by": ref(found["asked_by_id"]),
            "created_at": found["created_at"],
        }
        for found, change in proposals.waiting(c, "task_cap")
    ]


def tally(c, sender, receiver):
    """Today's (count, closed) for a pair: the tasks that still count, and the ones the sender closed before the receiver
    acted on (they leave the count)."""
    sent = c.execute(
        "SELECT COUNT(*) FROM task_cap_log WHERE sender=? AND receiver=? AND sent_at>=?",
        (sender, receiver, _midnight()),
    ).fetchone()[0]
    count = len(counted(c, sender, receiver))
    return count, sent - count


def _listing(c, auth, who):
    archived = _archived_actors(c)
    caps = []
    seen = set()
    for r in c.execute("SELECT * FROM task_caps ORDER BY sender, receiver"):
        if r["sender"] in archived:
            continue
        seen.add((r["sender"], r["receiver"]))
        count, closed = tally(c, r["sender"], r["receiver"])
        caps.append(
            {
                "sender": ref(r["sender"]),
                "receiver": ref(r["receiver"]),
                "per_day": r["per_day"],
                "count": count,
                "closed": closed,
                "updated_at": r["updated_at"],
                "updated_by": ref(r["updated_by"]),
            }
        )
    for r in c.execute(
        "SELECT sender_id, receiver_id, updated_at, updated_by_id FROM reach_lines "
        "WHERE task_blocked=1 ORDER BY sender_id, receiver_id"
    ):
        pair = (r["sender_id"], r["receiver_id"])
        if pair in seen or not (pair[0].startswith(("bot:", "human:")) and pair[1].startswith(("bot:", "human:"))):
            continue
        if pair[1] not in above(c, pair[0]):
            continue
        count, closed = tally(c, pair[0], pair[1])
        caps.append(
            {
                "sender": ref(pair[0]),
                "receiver": ref(pair[1]),
                "per_day": 0,
                "count": count,
                "closed": closed,
                "updated_at": r["updated_at"],
                "updated_by": ref(r["updated_by_id"]),
            }
        )
    caps.sort(key=lambda item: (item["sender"], item["receiver"]))
    proposals = _proposals(c) if (who.role == "owner" or auth.bot_admin(who)) else []
    return {"caps": caps, "proposals": proposals}


# ---------------------------------------------------------------------------------------------------- the routes
def _set_cap(c, auth, who, sender_ref, receiver_ref, per_day):
    sender, receiver = _teammate(c, sender_ref), _teammate(c, receiver_ref)
    if sender == receiver:
        raise Problem("validation", "A teammate has no cap on its own work", 422)
    if receiver not in above(c, sender):
        raise Problem("validation", f"{receiver_ref} is not a manager above {sender_ref}", 422)
    if may_set(c, auth, who, sender) == "proposal":
        aid = propose(c, who, sender, receiver, per_day)
        return {
            "approval": aid,
            "status": "pending",
            "cap": {"sender": ref(sender), "receiver": ref(receiver), "per_day": per_day},
        }
    apply(c, who.actor, sender, receiver, per_day)
    return {"cap": {"sender": ref(sender), "receiver": ref(receiver), "per_day": per_day}}


router = api_routing.router()


@router.get(
    "/api/v2/task-caps",
    **api_v2(
        "Tasks",
        "getTaskCaps",
        "Task caps with today's count and the tasks closed before the receiver acted, per pair; for the owner and admins, the changes bots asked for, waiting as approvals",
        TaskCaps,
    ),
)
def caps_list(request: Request, deps: Injected):
    """The task caps, and for the owner and admins the proposals a person has yet to decide."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return _listing(c, auth, who)


@router.put(
    "/api/v2/task-caps",
    **api_v2(
        "Tasks",
        "setTaskCap",
        "Cap the tasks one teammate sends another a day (0 blocks, null removes). The receiver must be a manager above the sender. A bot's own change comes back as a pending approval a person decides",
        TaskCapWrite,
        responses={
            "403": error(
                "forbidden: only the owner, an admin or the sender's group lead sets a task cap; a bot its own"
            ),
            "404": error("not_found: an unknown teammate"),
        },
    ),
)
def caps_put(request: Request, body: TaskCap, deps: Injected):
    """Cap the tasks one teammate sends another a day (0 blocks the pair; null removes the cap). The receiver must be
    a manager above the sender. A bot's own cap comes back as a pending proposal."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)

    def work(c):
        return _set_cap(c, auth, who, body.sender, body.receiver, body.per_day)

    return mutate(request, body, work)


@router.delete(
    "/api/v2/task-caps",
    **api_v2(
        "Tasks",
        "removeTaskCap",
        "Remove the cap between two teammates (?sender=&receiver=); a bot's removal is an approval too",
        TaskCapWrite,
        responses={
            "403": error(
                "forbidden: only the owner, an admin or the sender's group lead sets a task cap; a bot its own"
            ),
            "404": error("not_found: an unknown teammate"),
        },
    ),
)
def caps_delete(
    request: Request,
    deps: Injected,
    sender: str = Query(min_length=1, max_length=200),
    receiver: str = Query(min_length=1, max_length=200),
):
    """Remove the cap between two teammates (`?sender=&receiver=`). The same rules as setting it: a bot's removal is a
    proposal too."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)
    body = TaskCapPair(sender=sender, receiver=receiver)

    def work(c):
        return _set_cap(c, auth, who, body.sender, body.receiver, None)

    return mutate(request, body, work)
