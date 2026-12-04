"""Goals agreed on a Confirm card: the goal read-back (docs/goals-and-kpis.md; spec chat-first-goals.md).

In the owner's own chat, their Assistant asks Tico to read back the whole plan: every change to goals and the Strategy
Owner's suggestions (`POST /api/v2/goals/read-back`). Tico writes the message itself, from the changes and what is
stored now, posts it as the Assistant's reply, stores the exact saves it stands for (event `goal.read_back` on the
message: each change is one or more steps, a route, a body), and puts a Confirm card under it. A change the owner
could not make by their own click is refused before anything is posted.

The owner's tap on that card is their agreement (`POST /api/v2/goals/read-back/{mid}/save`, backend/goal_routes.py):
it saves exactly the stored steps, in order, through the checks each step's own route makes, as the owner, in one
write. The read-back is bound to its own card (`action_id`): only that card's verified tap saves it, never a personal
token, the owner's own call, or another card naming the same route. Nothing the Assistant sends is saved: a goal route
any unconfirmed turn of the owner's Assistant calls is `403 not_agreed` (backend/app.py, `saving`), and a colour, done,
dropped or reopened stays the owner's click (`click_only`). The save is refused when a newer read-back replaced this one
(`replaced`), when a goal or measure it changes was changed by anyone since (`changed_since`, 409), or when it was saved
already (409): each step is saved once (`record`)."""

import json
import re

from . import strategy_bot
from . import goals as G
from . import kpis as K
from .store import H, Problem

# A bound against runaway input, not a plan size: a plan is read back whole and never cut short.
MOST = 500
EVENT = "goal.read_back"
SAVED = "goal.read_back_save"
NEW = "{new}"  # a step's goal is the one the change's first step created
CLOSING = "Tap Confirm below to save it; nothing is saved until you do."
CARD_SUMMARY = "Save this goal change"
CARD_SUMMARY_MANY = "Save these goal changes"
SAVE_PATH = "/api/v2/goals/read-back/{mid}/save"
SAVE_ROUTE = re.compile(r"/api/v2/goals/read-back/[^/]+/save")

# The routes a read-back's steps save through. The Assistant's own turn never writes them in the owner's chat.
_SAVING = [
    re.compile(p)
    for p in (
        r"/api/v2/goals",
        r"/api/v2/goals/(?!refresh$|read-back$)[^/]+",
        r"/api/v2/goals/[^/]+/why",
        r"/api/v2/(?:goal-)?proposals/[^/]+/decide",  # a kept old spelling (backend/legacy_spellings.py)
    )
]

# A suggestion the read-back does not take: a strategy draft, a measure, a target.
STAYS_A_CLICK = "Nothing was saved: that suggestion is decided by you on its card."
# Only goals and suggestions are read back: a colour, done or dropped, archiving, a KPI reading, the Vision and strategy
# drafts stay the owner's click (docs/assistant.md "Goals, read back").
NOT_READ_BACK = (
    "Nothing was saved: a colour, done or dropped, archiving, a KPI reading, the Vision and strategy drafts stay "
    "your click, and only goals and suggestions are read back."
)
# Goals take no KPIs (Growth owns measures), so a read-back adds, retargets or removes none.
KINDS = ("goal_create", "goal_update", "suggestion")
GOAL_FIELDS = ("title", "owner", "parent_id", "bet_id", "why")
# A measure's definition as a suggestion's card shows it: stored with the read-back, so a save never writes over a
# definition someone changed since (`changed_since`).
KPI_FIELDS = ("name", "definition", "unit", "direction", "cadence", "source_note", "archived_at")
SUGGESTIONS = ("goal_wording", "kpi_definition", "flag", "goal_why")


def save_path(mid):
    return SAVE_PATH.format(mid=mid)


# A colour, done, dropped or reopened: the owner's own click, never a turn of their Assistant (NOT_READ_BACK).
_CLICK_ONLY = re.compile(r"/api/v2/goals/[^/]+/(?:status|status/auto|reopen)")


def click_only(method, path):
    """Whether this write is one only the owner's own click makes: no turn of their Assistant makes it."""
    return method == "POST" and bool(_CLICK_ONLY.fullmatch(str(path or "")))


def assistant_turn(who):
    """Any unconfirmed turn of a person's Assistant acting as the owner (backend/auth.py assistant_principal): their
    cited chat turn, a Make Page turn (which clears `task_actor`), with or without the team's direct actions. Only the
    owner's tap on a card (`confirmed`) is their own click."""
    return who.via == "assistant" and not who.confirmed and who.role == "owner"


def saving(method, path):
    """Whether this write is one a goal read-back's steps make: the Assistant's turn never makes it in the owner's
    chat; the owner's tap on the read-back's Confirm card does."""
    return method == "POST" and any(p.fullmatch(str(path or "")) for p in _SAVING)


def turns_down(method, path):
    """Whether this write is the owner's "no" to a suggestion (goal_routes.py `turned-down`). It is admitted on the owner's
    cited turn whatever the team's autonomous-action setting says: a rejection they asked for in words, nothing else."""
    return method == "POST" and str(path or "") in (
        "/api/v2/proposals/turned-down",
        "/api/v2/goal-proposals/turned-down",
    )


def strategy_turn(who):
    """The owner's Assistant's turn in their own chat (backend/auth.py assistant_principal, the only identity `via`
    assistant): the owner's rights, via their Assistant, not a click."""
    return bool(
        who.via == "assistant"
        and not who.confirmed
        and who.attempt_id
        and who.role == "owner"
        and str(who.task_actor or "").startswith("bot:")
        and who.task_actor != "bot:" + strategy_bot.SLUG
    )


def not_agreed(detail):
    return Problem(
        "not_agreed",
        detail + "; nothing was saved. Read the plan back (`tico goal read-back`): the owner's tap on its Confirm "
        "card saves it",
        403,
    )


def stored(c, message_id):
    """The read-back stored with this message: {id, created, changes}, or None."""
    row = c.execute(
        "SELECT m.id, m.created_at, m.sender_id, m.conversation_id, e.detail FROM messages m "
        "JOIN events e ON e.target=m.id AND e.action=? WHERE m.id=? AND m.deleted_at IS NULL",
        (EVENT, message_id),
    ).fetchone()
    if not row:
        return None
    changes = (H._json(row["detail"], {}) or {}).get("changes") or []
    # Old drafts cannot prove whose words they named after a parent/owner move.
    # Require a fresh draft rather than show or save an unverifiable read-back.
    if any("read_owners" not in change for change in changes):
        raise not_agreed("This read-back predates its access checks")
    detail = H._json(row["detail"], {}) or {}
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "conversation_id": row["conversation_id"],
        "changes": changes,
        # The Confirm card Tico put under it: only that card's tap saves it.
        "action_id": detail.get("action_id") or "",
    }


def saves(c, back_id):
    """{(change, step): what that save recorded} for one read-back."""
    out = {}
    for r in c.execute("SELECT detail FROM events WHERE target=? AND action=?", (back_id, SAVED)):
        d = H._json(r["detail"], {}) or {}
        out[(d.get("change"), d.get("step"))] = d
    return out


def _newest_read_back(c, room, sender, at, *, after=False):
    return c.execute(
        "SELECT m.id FROM messages m JOIN events e ON e.target=m.id AND e.action=? "
        f"WHERE m.conversation_id=? AND m.sender_id=? AND m.created_at{'>' if after else '<='}? "
        "AND m.deleted_at IS NULL ORDER BY m.created_at DESC, m.rowid DESC LIMIT 1",
        (EVENT, room, sender, at),
    ).fetchone()


def replaced(c, back):
    """Whether a newer read-back in the same chat replaced this one."""
    msg = H.message(c, back["id"]) or {}
    return bool(_newest_read_back(c, back["conversation_id"], msg.get("sender_id"), back["created_at"], after=True))


def tapped(who, back):
    """Whether this request is the verified tap on the read-back's own Confirm card (backend/auth.py checks the card's
    secret and route before it sets `confirmed` and `action_id`): not a personal token, not the owner's own call, not
    another card that names the same save."""
    return bool(who.role == "owner" and who.confirmed and back.get("action_id") and who.action_id == back["action_id"])


def retire_replaced(c, owner, room_id):
    """A new read-back in this chat replaces the older ones: their Confirm cards still waiting are withdrawn in the same
    write, so a card that can only refuse (`replaced`) neither waits in Needs you nor counts toward the pending cap."""
    from . import assistant

    gone = []
    for r in c.execute(
        "SELECT a.id, a.summary FROM assistant_actions a JOIN messages m ON m.id=substr(a.path, ?, length(a.path)-?) "
        "WHERE a.owner=? AND a.status='pending' AND a.method='POST' AND a.path LIKE ? AND m.conversation_id=?",
        (
            len("/api/v2/goals/read-back/") + 1,
            len("/api/v2/goals/read-back/") + len("/save"),
            owner,
            "/api/v2/goals/read-back/%/save",
            room_id,
        ),
    ).fetchall():
        c.execute("UPDATE assistant_actions SET status='withdrawn', decided_at=? WHERE id=?", (H.now(), r["id"]))
        H.event(
            c,
            owner,
            "assistant.action.withdrawn",
            r["id"],
            {"summary": r["summary"][:200], "reason": "A newer read-back replaced it", "owner": owner},
        )
        gone.append(r["id"])
    if gone:
        assistant._needs_moved(c, owner)
    return gone


# The owner's "no" to a suggestion in their chat (`POST /api/v2/proposals/turned-down`): no read-back and no Confirm
# card, since it changes nothing; the Assistant's words for it are the reason.
# A Why is left out: proposing one replaces the Strategy Owner's Why still waiting, which a "no" must not reject.
# A KPI suggestion filed before goals stopped taking them may still be turned down: a no links nothing.
TURN_DOWN_KINDS = ("goal_wording", "goal_kpi", "kpi_definition", "kpi_target", "flag")


def owner_actor(c, value, actor):
    value = str(value or "").strip()
    if value in ("me", "self"):
        return actor
    if value == G.COMPANY:
        return G.COMPANY
    return H.resolve_actor(c, value) or value


def shown(step, path=None):
    """A save as an answer shows it: the body as the exact JSON to send, which the display names added to every stable
    answer (backend/names.py: `owner_name` beside `owner`) cannot change."""
    return {
        "method": step["method"],
        "path": path or step["path"],
        "body": json.dumps(step["body"], ensure_ascii=False, separators=(",", ":")),
    }


def step_path(step, change, done):
    created = (done.get((change["n"], 0)) or {}).get("goal_id")
    return step["path"].replace(NEW, created) if NEW in step["path"] and created else step["path"]


def editor_words(actor):
    # A visible goal may have been edited by a bot the helper cannot read.
    # Naming the editor is unnecessary to explain the conflicting change.
    return "someone" if H.is_bot(actor or "") else H.actor_id(actor or "") or "someone"


def kpi_snapshot(record):
    """The measure as the read-back's card shows it (`KPI_FIELDS`), and its version."""
    return {
        "id": record["id"],
        "fields": {k: record.get(k) for k in KPI_FIELDS},
        "version": record.get("definition_version"),
        "updated_at": record.get("updated_at"),
    }


def changed_since(c, back, change, done):
    """What someone changed on this change's goals since the read-back, other than its own saves, in words."""
    mine = {m for d in done.values() for m in d.get("marks") or []}
    goals = [g for g in change.get("watch") or []] + [
        d["goal_id"] for (n, _), d in done.items() if n == change["n"] and d.get("goal_id")
    ]
    said = []
    # A suggestion settled by someone else since: its decide route would only say it was decided already.
    for step in change["steps"]:
        m = re.fullmatch(r"/api/v2/(?:goal-)?proposals/([^/]+)/decide", step["path"])
        p = m and G.proposal(c, m.group(1))
        if p and p["status"] != "pending":
            did = {"confirmed": "accepted", "rejected": "turned down"}.get(p["status"])
            said.append(
                f"{editor_words(p['decided_by'])} {did} the suggestion" if did else f"the suggestion was {p['status']}"
            )
    # A measure whose definition the card showed, changed by anyone since (linked to a goal or not).
    for seen in change.get("kpis") or []:
        now = K.kpi(c, seen["id"])
        if not now:
            said.append(f"the measure “{seen['fields'].get('name') or 'none'}” was removed")
        elif kpi_snapshot(now) != seen:
            said.append(f"someone changed the measure “{seen['fields'].get('name') or 'none'}”")
    for gid in dict.fromkeys(goals):
        for r in c.execute(
            "SELECT id, actor_id AS actor, kind AS field, old, new, json_extract(data, '$.status_source') AS "
            "status_source FROM history_events WHERE subject_type='goal' AND subject_id=? AND created_at>? "
            "ORDER BY created_at",
            (gid, back["created_at"]),
        ):
            if (
                r["id"] in mine
                or r["field"] in ("rank", "checkin", "status_source")
                or (r["field"] == "status" and r["status_source"] == "auto")
                or r["field"] == "proposal"
            ):
                continue
            who = editor_words(r["actor"])
            if r["field"] in ("title", "why", "owner", "status", "kpi_target"):
                said.append(
                    f"{who} changed the {r['field'].replace('kpi_', '')} from “{r['old'] or 'none'}” to "
                    f"“{r['new'] or 'none'}”"
                )
            else:
                said.append(f"{who} changed its {r['field'].replace('_id', '').replace('_', ' ')}")
    return said[:3]


def read_back_access(c, auth, raw):
    """The owner's rights do not widen the Strategy Owner's read access in a read-back."""
    owners = []

    def goal(gid):
        row = G.goal(c, gid) if gid else None
        if row:
            owners.append(row["owner_id"])
        return row

    def measure(kid):
        row = K.kpi(c, kid) if kid else None
        if row:
            owners.append(row["owner_id"])

    def fields(body):
        if not isinstance(body, dict):
            return
        if body.get("owner"):
            owners.append(owner_actor(c, body["owner"], G.AUTO_ACTOR))
        measure(body.get("kpi_id"))
        goal(body.get("parent_id"))

    row = goal(raw.get("goal_id"))
    if row and "parent_id" in raw:
        goal(row.get("parent_id"))  # the old parent's words are read back too
    fields(raw)
    fields(raw.get("measure"))
    p = G.proposal(c, raw["proposal_id"]) if raw.get("proposal_id") else None
    if p:
        goal(p.get("goal_id"))
        measure(p.get("kpi_id"))
        fields(p.get("payload"))
    read_back_owners(c, auth, owners)
    return sorted(set(owners))


def read_back_owners(c, auth, owners):
    from .auth import Identity

    reader = Identity(G.AUTO_ACTOR, "bot")
    for owner in set(owners):
        if H.is_bot(owner) and not auth.bot_access(c, reader, H.actor_id(owner))["read"]:
            raise Problem("forbidden", "The Strategy Owner can't see that bot's goals.", 403)


def read_back_access_stored(c, auth, changes, done):
    """Recheck stored steps on read and save: access may have changed since the read-back."""
    for saved in done.values():
        if saved.get("goal_id"):
            read_back_access(c, auth, {"goal_id": saved["goal_id"]})
    for ch in changes:
        read_back_owners(c, auth, ch.get("read_owners") or [])
        for st in ch["steps"]:
            raw = dict(st["body"])
            path = st["path"]
            if m := re.fullmatch(r"/api/v2/goals/([^/]+)(?:/.*)?", path):
                if m.group(1) != NEW:
                    raw["goal_id"] = m.group(1)
                if "/kpis/" in path:
                    raw["kpi_id"] = path.split("/kpis/")[1].split("/")[0]
            elif path.endswith("/decide"):
                raw["proposal_id"] = path.split("/")[-2]
            read_back_access(c, auth, raw)


def record(c, actor, back_id, change, step, mark, out):
    """Record one saved step in the write's own transaction: which step of which change, the goal it made or changed
    and the goal history rows it wrote (so they are not read as someone else's change). Returns the goal id."""
    gid = ((out or {}).get("goal") or {}).get("id") if isinstance(out, dict) else None
    marks = [r[0] for r in c.execute("SELECT id FROM history_events WHERE subject_type='goal' AND rowid>?", (mark,))]
    H.event(
        c,
        actor,
        SAVED,
        back_id,
        {"change": change, "step": step, "goal_id": gid, "marks": marks},
    )
    return gid


def text(changes):
    if len(changes) == 1:
        head = "I'll save this goal:" if changes[0]["kind"] == "goal_create" else "I'll save this change:"
        return head + "\n" + changes[0]["text"] + "\n" + CLOSING
    lines = [f"{c['n']}. {c['text']}" for c in changes]
    return f"I'll save these {len(changes)} changes:\n" + "\n".join(lines) + "\n" + CLOSING
