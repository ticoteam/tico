"""Goals: what every person and bot on the org chart is for, and how it says it is going.

A goal has an owner (a person, a bot, or `company`; one field), the goal it serves (`parent_id`,
optional: a goal with none is simply not linked), and a colour. What level a goal is at comes from
its owner: `company` is a company goal, `human:x` a person's, `bot:x` a bot's. A company goal is
optional. A bot reads its goals with `tico goal list`, and every run carries them in its standing context
(backend/learned.py `ambient`).

A goal is coloured by its owner's check-ins, then by its tasks (tasks can only warn: finished tasks never make a goal
green, they leave it gray, "No check-in yet"), or by a person's click. A colour a person sets sticks (`status_source` is
`person`) until a newer check-in says otherwise or a person hands it back; the Strategy Owner may only *suggest* a
different one. Every colour is stored with who set it (`status_by`) and how (`status_source`, auto or person), in
`goals` and in its history rows.

Rows are appended, never deleted: `dropped` is a status. Every change leaves a `history_events` row (subject_type
`goal`, `status_by`/`status_source` in its `data`), as a task's changes do. Changes to a goal that the Strategy Owner
wants are proposals (`goal_proposals`) that the goal's owner confirms.
"""

from datetime import timezone

from .batch_work import isolated
from . import strategy_bot
from . import hubdb as H
from . import people as P

COLOURS = ("red", "yellow", "green")
STATUSES = COLOURS + ("done", "dropped")
AUTO_STATUSES = COLOURS + ("gray",)  # what the arithmetic may say; gray is no data
LIVE = ("red", "yellow", "green")  # statuses a goal is still worked under; None is unscored
COMPANY = "company"  # the owner of a company goal
STRATEGY_OWNER = "strategy-owner"  # the built-in bot that sets the automatic colours
AUTO_ACTOR = "bot:" + STRATEGY_OWNER  # who an automatic status says set it
SIGNALS = ("on_track", "at_risk", "off_track")
SIGNAL_COLOUR = {"on_track": "green", "at_risk": "yellow", "off_track": "red"}
CHECKIN_DAYS = 35  # longer than the longest update cadence (30 days), with slack
TASK_DAYS = 14  # no task done for two weeks, on a goal at least that old: yellow
NO_MEASURE = "No check-in yet"  # a goal with work done but no check-in to judge it by
# goal_why: the Strategy Owner's one line tying a goal to the company's vision (backend/company.py).
# strategy_draft: a change to the team's strategy draft and its bets, from any bot, the owner's to confirm.
# strategy_realign: the goals of bets a strategy save retired or rewrote, filed by Tico for the owner (backend/strategy.py).
# brand_draft: sections for the brand draft from any bot, an admin's to confirm (backend/brand.py).
PROPOSALS = (
    "goal_wording",
    "flag",
    "goal_why",
    "strategy_draft",
    "strategy_realign",
    "brand_draft",
)
FLAGS = ("vague", "duplicate")
# Kinds still stored and decided, for the ones already waiting, but no longer proposed: a person writes a goal's Why on
# their own click.
NO_LONGER_PROPOSED = {
    "goal_why": "a goal's Why is a person's to write on Goals; say it in a check-in instead",
}


# ----------------------------------------------------------------------------- reads
def goal(conn, goal_id):
    return H._one(conn, "SELECT * FROM goals WHERE id=?", (goal_id,))


def restricted_owner(conn, owner_id):
    """Whether a goal belongs to a bot not everyone may Read: its goals are its work, shown only to its readers
    (goal_routes.readable_goals). People's and the company's goals are the team's."""
    if not H.is_bot(owner_id):
        return False
    from . import bot_access

    row = conn.execute("SELECT access FROM bot_config WHERE bot=?", (H.actor_id(owner_id),)).fetchone()
    return bool(row) and not bot_access.document(row["access"])["read"]["everyone"]


def goals(conn, owner=None, parent_id=None, status=None, live_only=False):
    """Goals, filtered. `status` is one status or a tuple; `live_only` leaves out done and dropped."""
    where, args = [], []
    if owner:
        where.append("owner_id=?")
        args.append(owner)
    if parent_id is not None:
        where.append("parent_id IS NULL" if parent_id == "" else "parent_id=?")
        if parent_id != "":
            args.append(parent_id)
    if status:
        statuses = (status,) if isinstance(status, str) else tuple(status)
        where.append(f"status IN ({','.join('?' * len(statuses))})")
        args.extend(statuses)
    if live_only:
        where.append("(status IS NULL OR status NOT IN ('done','dropped'))")
    sql = "SELECT * FROM goals" + (" WHERE " + " AND ".join(where) if where else "")
    return H._rows(conn.execute(sql + " ORDER BY owner_id, rank, created_at", args))


def chain(conn, goal_id):
    """The goal's parents, nearest first, up to the top one. Cycles stop at the repeat."""
    out, seen, row = [], {goal_id}, goal(conn, goal_id)
    while row and row.get("parent_id") and row["parent_id"] not in seen:
        seen.add(row["parent_id"])
        row = goal(conn, row["parent_id"])
        if row:
            out.append(row)
    return out


def children(conn, goal_id):
    return H._rows(
        conn.execute("SELECT * FROM goals WHERE parent_id=? ORDER BY owner_id, rank, created_at", (goal_id,))
    )


# A goal's history rows, read the way the old goal_events rows were.
GOAL_EVENT_COLUMNS = (
    "id, subject_id AS goal_id, created_at, actor_id AS actor, kind AS field, old, new, note, "
    "json_extract(data, '$.status_by') AS status_by, json_extract(data, '$.status_source') AS status_source"
)
GOAL_EVENTS = "history_events WHERE subject_type='goal' AND subject_id=?"


def history(conn, goal_id):
    return H._rows(
        conn.execute(f"SELECT {GOAL_EVENT_COLUMNS} FROM {GOAL_EVENTS} ORDER BY created_at, rowid", (goal_id,))
    )


def tasks_of(conn, goal_id, visible="coalesce(private,1)=0"):
    return H._rows(
        conn.execute(
            "SELECT id,title,owner_id,requester_id,status,updated_at FROM tasks WHERE goal_id=? "
            "AND (" + visible + ") ORDER BY status, updated_at DESC",
            (goal_id,),
        )
    )


def checkins(conn, goal_id, limit=50):
    """The owner's own words about how it is going, newest first."""
    return H._rows(
        conn.execute("SELECT * FROM goal_checkins WHERE goal_id=? ORDER BY created_at DESC LIMIT ?", (goal_id, limit))
    )


def proposals(conn, status="pending", goal_id=None):
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(status)
    if goal_id:
        where.append("goal_id=?")
        args.append(goal_id)
    return [
        _proposal_view(r, conn)
        for r in H._rows(
            conn.execute(
                "SELECT * FROM goal_proposals"
                + (" WHERE " + " AND ".join(where) if where else "")
                + " ORDER BY proposed_at",
                args,
            )
        )
    ]


def _proposal_view(row, conn=None):
    if row:
        row["payload"] = H._json(row.pop("payload"), {}) or {}
        row["result"] = H._json(row.pop("result"), None)
        if conn is not None and row["kind"] in ("strategy_draft", "strategy_realign"):
            from . import strategy

            strategy.card_view(conn, row)
    return row


def view(conn, row, visible="coalesce(private,1)=0"):
    """One goal with everything the page and `tico goal show` print."""
    return {
        **row,
        "children": children(conn, row["id"]),
        "chain": chain(conn, row["id"]),
        "tasks": tasks_of(conn, row["id"], visible),
        "events": history(conn, row["id"]),
        "checkins": checkins(conn, row["id"], 10),
        "proposals": proposals(conn, "pending", goal_id=row["id"]),
    }


def for_actor(conn, actor, roster=None, entries=None, archived=()):
    """`tico goal list`: the actor's own goals in rank order, the chain above each, and the goals of
    whoever reports to it. That is the whole of what a bot needs to know what it is for."""
    mine = goals(conn, owner=actor, live_only=True)
    above, seen = [], {g["id"] for g in mine}
    for g in mine:
        for parent in chain(conn, g["id"]):
            if parent["id"] not in seen:
                seen.add(parent["id"])
                above.append(parent)
    below = []
    for report in reports_of(actor, roster, entries, archived, True):
        below.extend(goals(conn, owner=report, live_only=True))
    company = goals(conn, owner=COMPANY, live_only=True) if not mine and not above else []
    return {"owner": actor, "goals": mine, "chain": above, "reports": below, "company": company}


# ----------------------------------------------------------------------------- the org chart
def _key(actor):
    kind = H.actor_kind(actor)
    return ("b:" if kind == "bot" else "p:") + H.actor_id(actor) if kind in ("bot", "human") else ""


def _actor(key):
    head, _, rest = str(key or "").partition(":")
    return H.bot_actor(rest) if head == "b" else H.human_actor(rest) if head == "p" else None


def above(actor, roster, entries, archived=(), bare_people=False):
    """Actors above this one on the org chart, nearest first: the same walk as
    `people.manages`, over people and bots alike. Department groups are stepped through. `bare_people`: the redesign's
    switch (backend/people.py `org_parent`)."""
    from . import org_chain

    return org_chain.ancestors(actor, roster, entries, archived, bare_people=bare_people)


def reports_of(actor, roster, entries, archived=(), bare_people=False):
    """Direct reports on the org chart: people whose boss this is, bots whose `reports_to` this
    is, and, for a person, the bots that hang under them or their department."""
    kind = H.actor_kind(actor)
    if kind not in ("bot", "human") or roster is None:
        return []
    mine = _key(actor)
    keys = {mine}
    if kind == "human":
        for gid, group in (roster.get("org_groups") or {}).items():
            if P._clean(group.get("reports_to")) == H.actor_id(actor):
                keys.add("g:" + gid)
    out = []
    for p in P.visible_people(roster):
        if P.org_parent("person", p["id"], roster, entries, archived, bare_people) in keys:
            out.append(H.human_actor(p["id"]))
    for slug in entries or {}:
        if slug in archived:
            continue
        if P.org_parent("bot", slug, roster, entries, archived, bare_people) in keys:
            out.append(H.bot_actor(slug))
    return out


# ----------------------------------------------------------------------------- writes
def _event(conn, goal_id, actor, field, old, new, note="", status_by=None, status_source=None, ts=None):
    status = {k: v for k, v in (("status_by", status_by), ("status_source", status_source)) if v is not None}
    H.history_event(conn, "goal", goal_id, actor, field, old, new, note or "", status or None, created_at=ts)


def _next_rank(conn, owner, top=False):
    row = conn.execute(
        "SELECT min(rank), max(rank) FROM goals WHERE owner_id=? AND rank IS NOT NULL", (owner,)
    ).fetchone()
    lowest, highest = row[0], row[1]
    if top:
        return (lowest - 1) if lowest is not None else 0
    return (highest + 1) if highest is not None else 0


def _bet(conn, actor, bet_id):
    """The strategy bet a goal serves (backend/strategy.py), checked to exist. A retired bet still counts: the goal
    keeps showing where it came from."""
    from . import strategy

    if not strategy.bet(conn, bet_id):
        H.refuse(conn, actor, "not-found", f"no strategy bet {bet_id}")
    return bet_id


def create(conn, actor, title, owner, parent_id=None, body="", top=False, bet_id=None):
    """A new goal starts uncoloured until its data supplies an automatic colour or a person sets one.
    A parent links it to the goal it supports; with none it is simply unlinked."""
    H._writer(conn, actor)
    title = str(title or "").strip()
    if not title:
        H.refuse(conn, actor, "lint", "give the goal a title that says what you are going for")
    if parent_id and not goal(conn, parent_id):
        H.refuse(conn, actor, "not-found", f"no goal {parent_id}")
    if parent_id and owner == COMPANY:
        H.refuse(conn, actor, "kind", "a company goal does not support another goal")
    bet_id = _bet(conn, actor, bet_id) if bet_id else None
    ts = H.now()
    row = {
        "id": H.new_id(),
        "title": title,
        "owner_id": owner,
        "parent_id": parent_id or None,
        "body": str(body or ""),
        "rank": _next_rank(conn, owner, top),
        "created_at": ts,
        "created_by_id": actor,
        "updated_at": ts,
        "bet_id": bet_id,
    }
    conn.execute(
        "INSERT INTO goals (id, title, owner_id, parent_id, body, status, status_note, rank, created_at, "
        "created_by_id, updated_at, bet_id) VALUES (:id, :title, :owner_id, :parent_id, :body, NULL, '', :rank, "
        ":created_at, :created_by_id, :updated_at, :bet_id)",
        row,
    )
    _event(conn, row["id"], actor, "created", None, title)
    if bet_id:
        _event(conn, row["id"], actor, "bet_id", None, bet_id)
    H.event(conn, actor, "goal.create", row["id"], {"owner": owner, "title": title, "parent_id": parent_id})
    return goal(conn, row["id"])


def set_status(conn, actor, goal_id, status, note=""):
    """A colour set by hand: it sticks (`status_source` person) until somebody hands it back."""
    H._writer(conn, actor)
    row = goal(conn, goal_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no goal {goal_id}")
    if status not in STATUSES:
        H.refuse(conn, actor, "kind", f"a status is {'|'.join(STATUSES)}, not {status}")
    note = str(note or "").strip()  # optional: a tap on a colour says enough on its own
    ts = H.now()
    conn.execute(
        "UPDATE goals SET status=?, status_note=?, status_by_id=?, status_at=?, status_source='person', "
        "suggest_status=NULL, suggest_note=NULL, suggest_at=NULL, updated_at=?, "
        "rank=CASE WHEN ? IN ('done','dropped') THEN NULL WHEN rank IS NULL THEN ? ELSE rank END "
        "WHERE id=?",
        (status, note, actor, ts, ts, status, _next_rank(conn, row["owner_id"]), goal_id),
    )
    # The event's time is the colour's `status_at`, which Undo on "Goal removed" puts back (`_before_drop`).
    _event(conn, goal_id, actor, "status", row["status"], status, note, status_by=actor, status_source="person", ts=ts)
    H.event(conn, actor, "goal.status", goal_id, {"status": status})
    if status == "dropped":
        # Nothing is deleted: the children move up to the goal this one served.
        for child in children(conn, goal_id):
            conn.execute("UPDATE goals SET parent_id=?, updated_at=? WHERE id=?", (row["parent_id"], ts, child["id"]))
            _event(conn, child["id"], actor, "parent_id", goal_id, row["parent_id"], f"{row['title']} was dropped")
    return goal(conn, goal_id)


def _before_finish(conn, goal_id):
    """The status a done or dropped goal had while it was live: its last change from a live status (or none) to done
    or dropped. None when it had no colour yet."""
    row = conn.execute(
        f"SELECT old FROM {GOAL_EVENTS} AND kind='status' AND new IN ('done','dropped') "
        "AND (old IS NULL OR old NOT IN ('done','dropped')) ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (goal_id,),
    ).fetchone()
    return row[0] if row else None


def _before_drop(conn, goal_id):
    """The colour a dropped goal had by hand just before the drop, as (colour, note, setter, time), read from the
    history so Undo puts back what was there, not what a page says was there. A reopen's own `status` event carries
    its reason, so the colour it gave is read from the `status_restore` row it writes beside it. None when the colour
    was automatic or there was none (a proposal)."""
    drop = conn.execute(
        f"SELECT created_at, rowid FROM {GOAL_EVENTS} AND kind='status' AND new='dropped' "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (goal_id,),
    ).fetchone()
    if not drop:
        return None
    prior = conn.execute(
        f"SELECT {GOAL_EVENT_COLUMNS} FROM {GOAL_EVENTS} "
        "AND kind IN ('status','status_source','status_restore') "
        "AND (created_at < ? OR (created_at = ? AND rowid < ?)) ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (goal_id, drop[0], drop[0], drop[1]),
    ).fetchone()
    if (
        not prior
        or prior["field"] == "status_source"
        or prior["status_source"] != "person"
        or prior["new"] not in COLOURS
    ):
        return None
    return (
        prior["new"],
        prior["note"],
        prior["status_by"],
        prior["old"] if prior["field"] == "status_restore" else prior["created_at"],
    )


def reopen(conn, actor, goal_id, status=None, note="", undo=False):
    """A done or dropped goal back in the live list. `status` is a colour, which sticks as one set by hand does, or
    `auto`: the colour it had is put back and the Strategy Owner works it out again (a goal that never had one gets it
    from its data, if any). The goals that moved up when it was dropped stay where they are. The history says it was
    reopened, and why. `undo` is the "Goal removed" toast's Undo: a dropped goal gets back the colour it had, with its
    note, setter and time when a person set it, read from the history; it takes no colour or note."""
    H._writer(conn, actor)
    row = goal(conn, goal_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no goal {goal_id}")
    if row["status"] not in ("done", "dropped"):
        H.refuse(conn, actor, "kind", "only a done or dropped goal is reopened")
    ts, rank = H.now(), _next_rank(conn, row["owner_id"])
    if undo:
        if row["status"] != "dropped":
            H.refuse(conn, actor, "kind", "Undo brings back a removed goal; a done goal is reopened with a reason")
        prior = _before_drop(conn, goal_id)
        if prior:
            (new, said, by, at), source = prior, "person"
        else:
            new, source, said, by, at = _before_finish(conn, goal_id), "auto", "", actor, ts
        why = "Undo remove"
    else:
        if status not in COLOURS + ("auto",):
            H.refuse(conn, actor, "kind", f"a reopened goal is {'|'.join(COLOURS)}|auto, not {status}")
        note = " ".join(str(note or "").split())
        if not note:
            H.refuse(conn, actor, "lint", "say in one line why it is reopened")
        if status == "auto":
            new, source, said = _before_finish(conn, goal_id), "auto", ""
        else:
            new, source, said = status, "person", note
        by, at, why = actor, ts, "Reopened: " + note
    conn.execute(
        "UPDATE goals SET status=?, status_note=?, status_by_id=?, status_at=?, status_source=?, "
        "suggest_status=NULL, suggest_note=NULL, suggest_at=NULL, updated_at=?, rank=? WHERE id=?",
        (new, said, by, at, source, ts, rank, goal_id),
    )
    _event(conn, goal_id, actor, "status", row["status"], new, why, status_by=by, status_source=source, ts=ts)
    _event(conn, goal_id, actor, "status_restore", at, new, said, status_by=by, status_source=source, ts=ts)
    H.event(conn, actor, "goal.reopen", goal_id, {"status": new, "source": source, "undo": bool(undo)})
    if source == "auto":
        apply_auto(conn, goal_id)
    return goal(conn, goal_id)


def update(conn, actor, goal_id, title=None, body=None, parent_id=None, owner=None, rank=None, top=False, bet_id=None):
    """Edit the words, the parent, the owner, the place in the owner's order, or the strategy bet it serves
    ("" unlinks)."""
    H._writer(conn, actor)
    row = goal(conn, goal_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no goal {goal_id}")
    sets, args = [], {}
    if title is not None:
        title = str(title).strip()
        if not title:
            H.refuse(conn, actor, "lint", "give the goal a title that says what you are going for")
        sets.append("title=:title")
        args["title"] = title
        _event(conn, goal_id, actor, "title", row["title"], title)
    if body is not None:
        sets.append("body=:body")
        args["body"] = str(body)
        _event(conn, goal_id, actor, "body", None, None, "body changed")
    if parent_id is not None:
        new_parent = parent_id or None
        if new_parent:
            if new_parent == goal_id:
                H.refuse(conn, actor, "kind", "a goal cannot serve itself")
            if not goal(conn, new_parent):
                H.refuse(conn, actor, "not-found", f"no goal {new_parent}")
            if goal_id in {g["id"] for g in chain(conn, new_parent)}:
                H.refuse(conn, actor, "kind", "a goal cannot serve one of its own children")
        if new_parent and (owner or row["owner_id"]) == COMPANY:
            H.refuse(conn, actor, "kind", "a company goal does not support another goal")
        sets.append("parent_id=:parent_id")
        args["parent_id"] = new_parent
        _event(conn, goal_id, actor, "parent_id", row["parent_id"], new_parent)
    if owner is not None and owner != row["owner_id"]:
        sets.append("owner_id=:owner_id")
        args["owner_id"] = owner
        if owner == COMPANY and (row["parent_id"] or args.get("parent_id")):
            # A company goal supports nothing.
            if "parent_id=:parent_id" not in sets:
                sets.append("parent_id=:parent_id")
                _event(conn, goal_id, actor, "parent_id", row["parent_id"], None)
            args["parent_id"] = None
        sets.append("rank=:rank")
        args["rank"] = _next_rank(conn, owner)
        _event(conn, goal_id, actor, "owner", row["owner_id"], owner)
    if rank is not None or top:
        sets.append("rank=:rank")
        args["rank"] = _next_rank(conn, args.get("owner_id") or row["owner_id"], top=True) if top else int(rank)
        _event(conn, goal_id, actor, "rank", row["rank"], args["rank"])
    if bet_id is not None and (bet_id or None) != row.get("bet_id"):
        sets.append("bet_id=:bet_id")
        args["bet_id"] = _bet(conn, actor, bet_id) if bet_id else None
        _event(conn, goal_id, actor, "bet_id", row.get("bet_id"), args["bet_id"])
    if not sets:
        return row
    args["id"], args["updated_at"] = goal_id, H.now()
    conn.execute(f"UPDATE goals SET {', '.join(sets)}, updated_at=:updated_at WHERE id=:id", args)
    H.event(conn, actor, "goal.update", goal_id, {k: v for k, v in args.items() if k not in ("id", "body")})
    return goal(conn, goal_id)


def reads_due(conn, actor, goal_ids, every=600):
    """The goals `mark_read` would change: read by someone else, or not by `actor` in `every` seconds. A bot reads its
    goals many times an hour; the read path writes only when one is due."""
    since = H.shift(H.now(), seconds=-every)
    return [
        r[0]
        for part in H.chunks(sorted(set(goal_ids)))
        for r in conn.execute(
            "SELECT id FROM goals WHERE id IN (%s) AND (last_read_by_id IS NOT ? OR last_read_at IS NULL OR last_read_at<?)"
            % ",".join("?" * len(part)),
            (*part, actor, since),
        )
    ]


def mark_read(conn, actor, goal_ids):
    """`tico goal list` and `tico goal show` from a bot: the signal that the mandate was read."""
    ts = H.now()
    for gid in goal_ids:
        conn.execute("UPDATE goals SET last_read_at=?, last_read_by_id=? WHERE id=?", (ts, actor, gid))


# ----------------------------------------------------------------------------- the colour, worked out
def _now():
    """The hub's clock (`hubdb.now`) as an aware datetime."""
    return H.parse_ts(H.now()).astimezone(timezone.utc)


def _age(then, at):
    """How long ago, as a person says it: "today" or "3d ago"."""
    days = (at - H.parse_ts(then).astimezone(timezone.utc)).total_seconds() / 86400 if H.parse_ts(then) else 0
    return f"{int(days)}d ago" if days >= 1 else "today"


def _all_done(count):
    """Every task on a goal is done, in words that read right: "1 task done", "both tasks done", "all 3 tasks done"."""
    return {1: "1 task done", 2: "both tasks done"}.get(count, f"all {count} tasks done")


def _speaks_for(conn, row, sender):
    """Whether a check-in from `sender` is the goal owner's word: theirs, or for a company goal the company owner's."""
    if sender == row["owner_id"]:
        return True
    if row["owner_id"] != COMPANY or not H.is_human(sender):
        return False
    from .pipeline_rights import company_owner

    return sender == company_owner(conn)


def _from_owner(conn, row, at):
    """A goal is coloured by its owner's latest check-in (`at` is when it was said), then by its tasks. Only the owner's
    own word counts (a company goal's: the company owner's): a manager's check-in is said, and colours nothing."""
    since = H.shift(H.now(), days=-CHECKIN_DAYS)
    said = next(
        (
            dict(r)
            for r in conn.execute(
                "SELECT * FROM goal_checkins WHERE goal_id=? AND signal IS NOT NULL AND created_at>? "
                "ORDER BY created_at DESC",
                (row["id"], since),
            )
            if _speaks_for(conn, row, r["sender_id"])
        ),
        None,
    )
    if said:
        return {
            "status": SIGNAL_COLOUR[said["signal"]],
            "basis": "checkin",
            "reason": f"Check-in {_age(said['created_at'], at)}: {said['signal'].replace('_', ' ')}",
            "at": said["created_at"],
        }
    # A closed task was dropped, not finished: it earns no credit and is not counted. Done is finished.
    tasks = conn.execute(
        "SELECT status, coalesce(done_at, updated_at) AS done_at, updated_at FROM tasks "
        "WHERE goal_id=? AND coalesce(private,1)=0 AND status!='closed'",
        (row["id"],),
    ).fetchall()
    if not tasks:
        return None
    finished = [t["done_at"] for t in tasks if t["status"] == "done"]
    waiting = [t for t in tasks if t["status"] != "done"]
    # Finished tasks show effort, not that the goal is being met: they never make a goal green. Only an on-track
    # check-in does. Stalled tasks can still warn (yellow, red) below.
    if not waiting:
        return {"status": "gray", "basis": "tasks", "reason": f"{NO_MEASURE}: {_all_done(len(tasks))}"}
    latest = max(finished, default=None)
    if latest and (at - H.parse_ts(latest).astimezone(timezone.utc)).days < TASK_DAYS:
        return {
            "status": "gray",
            "basis": "tasks",
            "reason": f"{NO_MEASURE}: {len(finished)} of {len(tasks)} tasks done, latest {_age(latest, at)}",
        }
    created = H.parse_ts(row["created_at"])
    if created and (at - created.astimezone(timezone.utc)).days >= TASK_DAYS:
        moved = max(t["updated_at"] or "" for t in waiting)
        if moved and (at - H.parse_ts(moved).astimezone(timezone.utc)).days >= 30:
            return {"status": "red", "basis": "tasks", "reason": "Nothing has moved in 30 days"}
        return {
            "status": "yellow",
            "basis": "tasks",
            "reason": f"No task done in {TASK_DAYS} days ({len(waiting)} open)",
        }
    return None


def score(conn, row, at=None):
    """The automatic colour of a goal and the one line that says why: {status, reason, basis}, and `at` for a
    check-in. From its owner's latest check-in, then its tasks; else gray."""
    return _from_owner(conn, row, at or _now()) or {"status": "gray", "basis": "none", "reason": NO_MEASURE}


def apply_auto(conn, goal_id, at=None):
    """Set a goal's automatic colour, unless a person set one. A goal a person set only gets a visible suggestion when
    the arithmetic disagrees, never a change, until a check-in newer than their colour says how it is going: the latest
    word wins. Done and dropped goals are left alone. Returns what happened, or None."""
    row = goal(conn, goal_id)
    if not row or row["status"] in ("done", "dropped"):
        return None
    result = score(conn, row, at)
    ts = H.now()
    if row["status_source"] == "person" and not (
        result["basis"] == "checkin" and (result.get("at") or "") > (row["status_at"] or "")
    ):
        differs = result["status"] in COLOURS and result["status"] != row["status"]
        suggest = (result["status"], result["reason"]) if differs else (None, None)
        if (suggest[0], suggest[1]) != (row["suggest_status"], row["suggest_note"]):
            conn.execute(
                "UPDATE goals SET suggest_status=?, suggest_note=?, suggest_at=? WHERE id=?",
                (suggest[0], suggest[1], ts if suggest[0] else None, goal_id),
            )
            return {"goal": goal_id, "suggested": suggest[0], "reason": suggest[1]} if suggest[0] else None
        return None
    if row["status"] is None and result["status"] == "gray" and result["basis"] != "tasks":
        return None  # nothing to say yet: it stays unscored; finished work is said, as "No check-in yet"
    changed = result["status"] != row["status"]
    if not changed and result["reason"] == row["status_note"] and row["status_by_id"] == AUTO_ACTOR:
        return None
    conn.execute(
        "UPDATE goals SET status=?, status_note=?, status_by_id=?, status_source='auto', "
        "status_at=CASE WHEN ? THEN ? ELSE status_at END, updated_at=CASE WHEN ? THEN ? ELSE updated_at END, "
        "suggest_status=NULL, suggest_note=NULL, suggest_at=NULL, "
        "rank=CASE WHEN rank IS NULL THEN ? ELSE rank END WHERE id=?",
        (
            result["status"],
            result["reason"],
            AUTO_ACTOR,
            changed,
            ts,
            changed,
            ts,
            _next_rank(conn, row["owner_id"]),
            goal_id,
        ),
    )
    if changed:
        _event(
            conn,
            goal_id,
            AUTO_ACTOR,
            "status",
            row["status"],
            result["status"],
            result["reason"],
            status_by=AUTO_ACTOR,
            status_source="auto",
        )
        H.event(conn, AUTO_ACTOR, "goal.status", goal_id, {"status": result["status"], "source": "auto"})
    return {
        "goal": goal_id,
        "status": result["status"],
        "was": row["status"],
        "reason": result["reason"],
        "changed": changed,
    }


def refresh(conn, goal_ids=None, at=None):
    """The Strategy Owner's status pass: every live goal (or the ones named) gets its automatic colour
    worked out again, which is how time passing turns fresh data stale."""
    rows = [goal(conn, g) for g in goal_ids] if goal_ids else goals(conn, live_only=True)
    changed, suggested = [], []
    for row in filter(None, rows):
        with isolated(conn, "goal_refresh", row["id"]):
            out = apply_auto(conn, row["id"], at)
            if out and out.get("suggested"):
                suggested.append(out)
            elif out and out.get("changed"):
                changed.append(out)
    return {"changed": changed, "suggested": suggested, "checked": len([r for r in rows if r])}


def hand_back(conn, actor, goal_id):
    """A person lets the Strategy Owner set the colour again: the override ends and it is worked out now."""
    H._writer(conn, actor)
    row = goal(conn, goal_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no goal {goal_id}")
    if row["status_source"] != "person" or row["status"] not in COLOURS:
        H.refuse(
            conn,
            actor,
            "kind",
            "only a colour a person set can be handed back; this one is already automatic"
            if row["status_source"] != "person"
            else "a done or dropped goal is not handed back: set a colour first",
        )
    conn.execute(
        "UPDATE goals SET status_source='auto', suggest_status=NULL, suggest_note=NULL, suggest_at=NULL, "
        "updated_at=? WHERE id=?",
        (H.now(), goal_id),
    )
    _event(
        conn,
        goal_id,
        actor,
        "status_source",
        "person",
        "auto",
        "Let " + strategy_bot.name(conn) + " set it",
        status_by=actor,
        status_source="auto",
    )
    H.event(conn, actor, "goal.hand_back", goal_id, {})
    apply_auto(conn, goal_id)
    return goal(conn, goal_id)


def checkin_add(conn, actor, goal_id, body, signal=None, sender_id=None):
    """The owner's own answer about how a goal is going, in their words. `sender_id` is whose answer it is when someone
    records it for them."""
    H._writer(conn, actor)
    if not goal(conn, goal_id):
        H.refuse(conn, actor, "not-found", f"no goal {goal_id}")
    body = str(body or "").strip()
    if not body:
        H.refuse(conn, actor, "lint", "a check-in says what is going on, in a sentence")
    if signal and signal not in SIGNALS:
        H.refuse(conn, actor, "kind", f"a signal is {'|'.join(SIGNALS)}, not {signal}")
    row = {
        "id": H.new_id(),
        "goal_id": goal_id,
        "created_at": H.now(),
        "author": actor,
        "sender_id": sender_id or actor,
        "body": body[:4000],
        "signal": signal or None,
    }
    conn.execute(
        "INSERT INTO goal_checkins (id, goal_id, created_at, author, sender_id, body, signal) VALUES "
        "(:id, :goal_id, :created_at, :author, :sender_id, :body, :signal)",
        row,
    )
    _event(conn, goal_id, actor, "checkin", None, signal, body[:300])
    H.event(conn, actor, "goal.checkin", goal_id, {"signal": signal})
    apply_auto(conn, goal_id)
    return row


# ----------------------------------------------------------------------------- proposals
def _payload_error(conn, kind, goal_id, payload):
    """What is wrong with a proposal's payload, in a sentence, or None."""
    if kind in NO_LONGER_PROPOSED:
        return NO_LONGER_PROPOSED[kind]
    if kind in ("goal_wording", "flag", "goal_why") and not goal(conn, goal_id):
        return "name the goal this is about"
    if kind == "brand_draft" and goal_id:
        # A draft page proposal carries unpublished words: never filed under a goal members read.
        return "a brand draft proposal is about the page, not a goal: leave goal_id out"
    try:
        if kind == "goal_wording":
            # A bet alone links the goal to the strategy bet it serves (the Strategy Owner's goals per bet).
            if not (payload.get("title") or payload.get("body") or payload.get("bet_id")):
                return "propose a new title, body or bet_id"
            if payload.get("bet_id"):
                from . import strategy

                found = strategy.bet(conn, str(payload["bet_id"]))
                if not found or found["status"] == "retired":
                    return f"no live strategy bet {payload['bet_id']}"
        elif kind == "flag":
            if payload.get("issue") not in FLAGS:
                return f"a flag says what is wrong: {'|'.join(FLAGS)}"
        elif kind == "goal_why":
            from . import company as C

            return C.why_payload_error(payload)
        elif kind == "strategy_draft":
            from . import strategy

            return strategy.proposal_error(conn, payload)
        elif kind == "strategy_realign":
            from . import strategy

            return strategy.realign_error(conn, payload)
        elif kind == "brand_draft":
            from . import brand

            return brand.proposal_error(conn, payload)
    except ValueError as exc:
        return str(exc)
    return None


def card(conn, p, hidden, editor):
    """What a goal suggestion card says beside the payload: the goal's title, and Now / Proposed for new wording.
    `hidden`: owners whose goals the reader may not read (backend/goal_routes.py hidden_owners); nothing of theirs is
    read in. `editor`: the reader edits the strategy, so reads every bet; anyone else reads the live version's."""
    pl, kind = p.get("payload") or {}, p["kind"]
    seen = lambda record: record if record and record["owner_id"] not in hidden else None
    row = seen(goal(conn, p["goal_id"]) if p.get("goal_id") else None)
    out = {"goal_title": row and row["title"]}
    if kind == "goal_wording" and row:
        # Every field yes writes (update writes any that is not None): an empty body clears the description.
        changes = [
            {"label": label, "now": row.get(k) or "", "proposed": pl[k]}
            for k, label in (("title", "Title"), ("body", "Description"))
            if pl.get(k) is not None
        ]
        if pl.get("bet_id"):
            from . import strategy

            if editor:
                bet = lambda bid: (strategy.bet(conn, str(bid)) or {}).get("statement") if bid else ""
            else:
                published = {b.get("id"): b.get("statement") for b in (strategy.current(conn) or {}).get("bets") or []}
                bet = lambda bid: published.get(bid) if bid else ""
            changes.append(
                {"label": "Serves", "now": bet(row.get("bet_id")) or "", "proposed": bet(pl["bet_id"]) or ""}
            )
        out["changes"] = changes
    return out


WHY_REPLACED = "Replaced by a newer Why"


def propose(conn, actor, kind, goal_id=None, payload=None, reason=""):
    """A change somebody may not make themselves: stored for the goal's owner to confirm. The same proposal twice is
    one."""
    H._writer(conn, actor)
    payload = payload if isinstance(payload, dict) else {}
    if kind not in PROPOSALS:
        H.refuse(conn, actor, "kind", f"a proposal is {'|'.join(PROPOSALS)}, not {kind}")
    error = _payload_error(conn, kind, goal_id, payload)
    if error:
        H.refuse(conn, actor, "lint", error)
    body = H._dump(payload)
    same = H._one(
        conn,
        "SELECT id FROM goal_proposals WHERE status='pending' AND kind=? AND coalesce(goal_id,'')=? AND payload=?",
        (kind, goal_id or "", body),
    )
    if same:
        return proposal(conn, same["id"])
    if kind == "goal_why":
        # One open Why per goal: a new line replaces the one still waiting, so the owner is never asked twice. It is
        # a new proposal, not the old one rewritten, so an Accept clicked on the words a person saw never confirms
        # words they did not (decide refuses the replaced one).
        conn.execute(
            "UPDATE goal_proposals SET status='rejected', decided_by=?, decided_at=?, decision_note=? "
            "WHERE status='pending' AND kind='goal_why' AND goal_id=?",
            (actor, H.now(), WHY_REPLACED, goal_id),
        )
    row = {
        "id": H.new_id(),
        "kind": kind,
        "goal_id": goal_id or None,
        "payload": body,
        "reason": str(reason or "").strip()[:1000],
        "proposed_by": actor,
        "proposed_at": H.now(),
    }
    conn.execute(
        "INSERT INTO goal_proposals (id, kind, goal_id, payload, reason, proposed_by, proposed_at) "
        "VALUES (:id, :kind, :goal_id, :payload, :reason, :proposed_by, :proposed_at)",
        row,
    )
    if goal_id:
        _event(conn, goal_id, actor, "proposal", None, kind, row["reason"])
    H.event(conn, actor, "goal.propose", row["id"], {"kind": kind, "goal_id": goal_id})
    return proposal(conn, row["id"])


def pending_like(conn, kind, goal_id):
    """The pending suggestions of the same kind on the same goal, newest first: the cards a "no" to one refers to."""
    cards = H._rows(
        conn.execute(
            "SELECT * FROM goal_proposals WHERE status='pending' AND kind=? AND coalesce(goal_id,'')=? "
            "ORDER BY proposed_at DESC",
            (kind, goal_id or ""),
        )
    )
    return [_proposal_view(r, conn) for r in cards]


def proposal(conn, proposal_id):
    return _proposal_view(H._one(conn, "SELECT * FROM goal_proposals WHERE id=?", (proposal_id,)), conn)


def decide(conn, actor, proposal_id, decision, note="", why=None, moves=None):
    """The owner confirms (the change is made, as them) or rejects. Only a pending proposal is decided, once. A Why may
    be confirmed as edited: `why` is the line they kept. A strategy realignment is confirmed with `moves`, per goal:
    keep, retire, or a bet id (backend/strategy.py)."""
    H._writer(conn, actor)
    row = proposal(conn, proposal_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no proposal {proposal_id}")
    if row["status"] != "pending":
        if row["kind"] == "goal_why" and row.get("decision_note") == WHY_REPLACED:
            H.refuse(
                conn, actor, "duplicate", "That Why was replaced by a newer one; read the new one before you decide"
            )
        H.refuse(conn, actor, "duplicate", f"{proposal_id} was already {row['status']}")
    if decision not in ("confirm", "reject"):
        H.refuse(conn, actor, "kind", f"a decision is confirm|reject, not {decision}")
    if why is not None and (row["kind"] != "goal_why" or decision != "confirm"):
        H.refuse(conn, actor, "kind", "only a Why proposal is confirmed with an edited line")

    if moves and (row["kind"] != "strategy_realign" or decision != "confirm"):
        H.refuse(conn, actor, "kind", "only a strategy realignment is confirmed with moves")
    result = None
    if decision == "confirm":
        payload, goal_id = row["payload"], row["goal_id"]
        if row["kind"] == "goal_wording":
            update(
                conn,
                actor,
                goal_id,
                title=payload.get("title"),
                body=payload.get("body"),
                bet_id=payload.get("bet_id") or None,
            )
        elif row["kind"] == "goal_why":
            from . import company as C

            proposed = " ".join(str(payload.get("why") or "").split())
            kept = proposed if why is None else " ".join(str(why).split())
            if not kept:
                H.refuse(conn, actor, "lint", "an accepted Why is one line; reject the proposal to leave it out")
            C.set_why(conn, actor, goal_id, kept, settled_by=proposal_id)
            result = {"why": kept, "edited": kept != proposed}
        elif row["kind"] == "strategy_draft":
            # A bot's proposed strategy, written to the strategy and its bets as the owner, live at once.
            from . import strategy

            result = strategy.apply_proposal(conn, actor, payload)
        elif row["kind"] == "strategy_realign":
            from . import strategy

            result = strategy.apply_realign(conn, actor, payload, moves)
        elif row["kind"] == "brand_draft":
            # Merged into the draft as the admin who confirmed it. Never published.
            from . import brand

            result = brand.apply_proposal(conn, actor, payload)
    conn.execute(
        "UPDATE goal_proposals SET status=?, decided_by=?, decided_at=?, decision_note=?, result=? WHERE id=?",
        (
            "confirmed" if decision == "confirm" else "rejected",
            actor,
            H.now(),
            str(note or "").strip()[:1000],
            H._dump(result) if result else None,
            proposal_id,
        ),
    )
    from . import goal_asks

    goal_asks.decided(conn, row)  # its `goal` item leaves the Needs you it stood in
    if row["goal_id"]:
        _event(
            conn,
            row["goal_id"],
            actor,
            "proposal",
            row["kind"],
            "confirmed" if decision == "confirm" else "rejected",
            str(note or ""),
        )
    H.event(conn, actor, "goal.decide", proposal_id, {"decision": decision, "kind": row["kind"]})
    if row["kind"] == "strategy_realign":
        from . import strategy

        # Confirmed with every goal kept (or closed since) changes nothing: it reads as the goals staying.
        changed = decision == "confirm" and any(
            v in ("retired", "moved") for v in (result or {}).get("goals", {}).values()
        )
        strategy.settle_card(
            conn,
            actor,
            proposal_id,
            "Resolved: the goals were realigned with the strategy."
            if changed
            else "Resolved: the goals stay as they are.",
        )
    return proposal(conn, proposal_id)


REASON_MAX = 1000  # one line


def add_reason(conn, actor, proposal_id, note):
    """The reason someone adds after turning a suggestion down ("Tell the Strategy Owner why?"): theirs alone, once, while
    the rejection has none. One line; the Strategy Owner reads it before suggesting again (tico proposal list --status rejected)."""
    H._writer(conn, actor)
    row = proposal(conn, proposal_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no proposal {proposal_id}")
    if row["status"] != "rejected":
        H.refuse(
            conn, actor, "state", f"Only a suggestion that was turned down takes a reason; this one is {row['status']}"
        )
    if row["decided_by"] != actor:
        H.refuse(conn, actor, "identity", "Only the person who turned the suggestion down adds its reason")
    if row["decision_note"]:
        H.refuse(conn, actor, "duplicate", "It already has a reason; a reason is added once")
    text = " ".join(str(note or "").split())
    if not text:
        H.refuse(
            conn, actor, "lint", "The reason is empty; leave the box instead, and the suggestion stays turned down"
        )
    if len(text) > REASON_MAX:
        H.refuse(conn, actor, "lint", f"A reason is one line of at most {REASON_MAX} characters, not {len(text)}")
    # Checked again in the write: two Sends at once save one reason, never the second over the first.
    if (
        conn.execute(
            "UPDATE goal_proposals SET decision_note=? WHERE id=? AND status='rejected' AND decided_by=? "
            "AND decision_note=''",
            (text, proposal_id, actor),
        ).rowcount
        != 1
    ):
        H.refuse(conn, actor, "duplicate", "It already has a reason; a reason is added once")
    H.event(conn, actor, "goal.reason", proposal_id, {"kind": row["kind"]})
    return proposal(conn, proposal_id)


# ----------------------------------------------------------------------------- seed
def seed(conn, document, resolve):
    """Import `registry/goals.yaml` once per goal: a goal whose `id` is already in the table is
    never touched, so the file is a first draft, not a source of truth. `resolve(owner)` maps a
    slug or person id to an actor string, or None when nobody by that name is on the roster;
    such a goal is skipped and tried again at the next start."""
    added = []
    for entry in (document or {}).get("goals") or []:
        gid, owner = str(entry.get("id") or "").strip(), resolve(entry.get("owner"))
        if not gid or not owner or goal(conn, gid):
            continue
        parent = str(entry.get("parent") or "").strip() or None
        if parent and not goal(conn, parent):
            continue
        ts = H.now()
        stated = entry.get("status") if entry.get("status") in STATUSES else None
        conn.execute(
            "INSERT INTO goals (id, title, owner_id, parent_id, body, status, status_note, status_by_id, "
            "status_at, status_source, rank, created_at, created_by_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                gid,
                str(entry.get("title") or gid).strip(),
                owner,
                parent,
                str(entry.get("body") or ""),
                stated,
                str(entry.get("status_note") or ""),
                H.TICO_ACTOR if stated else None,
                ts if stated else None,
                "person" if stated else None,
                _next_rank(conn, owner),
                ts,
                H.TICO_ACTOR,
                ts,
            ),
        )
        _event(conn, gid, H.TICO_ACTOR, "created", None, entry.get("title"), "registry/goals.yaml")
        added.append(gid)
    return added
