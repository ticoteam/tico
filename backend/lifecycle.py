"""Every bot goes Recruiting -> Onboarding -> Active (docs/onboarding.md, "A bot's stages").

- **Recruiting** is a seat: a role on the org chart with its job description and reporting line, and no bot, repository
  or computer slot. It is not an actor, so it holds no work: nothing is assigned to it, nothing wakes it, it has no
  routines, and work for the role stays with its manager.
- **Onboarding** is a bot that learns only: it answers and asks in chat, reads, connects tools and talks with its
  manager. It takes no tasks, runs no routines and sends nothing to anyone else; each attempt is refused with a plain
  reason. It is stored as `bot_config.onboarding_state` `needs_setup` (backend/statuses.py), the value the old "Set up"
  stage used, so an upgrade shows those bots as Onboarding without rewriting a row, and runners of every version keep
  treating them as parked. Any number of bots may be onboarding at once.
- **Active** is everything else, as before (paused, planned and archived keep their meaning).

The bot may say it is ready, with a short summary of what it learned; only a person above it on the org chart (its
manager, their managers, the owner) marks onboarding complete, which makes it Active and starts its routines
(backend/onboarding.py `onboarded`).
"""

import json
import uuid

from . import hubdb as H
from . import statuses
from .store import Problem
from . import bot_settings as BS

RECRUITING, ONBOARDING, ACTIVE = "recruiting", "onboarding", "active"
SEAT_PREFIX = "seat:"
TITLE_MAX, DESCRIPTION_MAX, SUMMARY_MAX = 120, 8000, 2000

# `description_by` for a job description written before authorship was recorded. Only people and Agent Ops acting for them
# wrote seats then, so it reads as a person's words.
EARLIER = "earlier"
FILING_STALE_SECONDS = 120
# A seat's cloud agent request (`request_state`): `filing` while Tico is told, `requested` once its ticket is kept,
# `canceling` while a cancel is told to Tico, and `canceled` once the cancel is finished. A seat with an open request
# changes only once the request is canceled (refuse_if_requested).
FILING, REQUESTED, CANCELING, CANCELED = "filing", "requested", "canceling", "canceled"


# ------------------------------------------------------------------ stages
def stage(onboarding_state):
    """A bot's stage from its stored `onboarding_state`: Onboarding while it is parked, else Active."""
    return ONBOARDING if statuses.is_parked(onboarding_state or "") else ACTIVE


def onboarding_state(c, slug):
    row = c.execute("SELECT onboarding_state FROM bot_config WHERE bot=?", (slug,)).fetchone()
    return (row["onboarding_state"] or "") if row else ""


def is_onboarding(c, slug):
    return stage(onboarding_state(c, slug)) == ONBOARDING


def claim_message_sql(bot="j.bot_id", message="m", *, retry=None):
    """The bot states from which claim takes this message, including onboarding's sender exceptions."""
    from . import task_quarantine

    return (
        f"EXISTS(SELECT 1 FROM bots claim_bot LEFT JOIN bot_config claim_config ON claim_config.bot=claim_bot.id "
        f"WHERE claim_bot.id={bot} AND (claim_bot.state='active' OR (claim_bot.state='quarantined' AND "
        f"{task_quarantine.human_claim_sql(bot, message, retry)})) AND ("
        + H.in_person_name_sql(message)
        + f" OR coalesce(claim_config.onboarding_state,'') NOT IN {statuses.PARKED_SQL} "
        f"OR {message}.sender_id='bot:'||coalesce(claim_config.reports_to,'')))"
    )


def claims_message(c, slug, message):
    """Use claim's state gate before a question has a queue row, and when Health reads an old one."""
    from .read_cache import one

    message = dict(message or {})
    refs = message.get("refs") or {}
    refs = refs if isinstance(refs, str) else H._dump(refs)
    return bool(
        one(
            c,
            "SELECT "
            + claim_message_sql("candidate.bot")
            + " FROM (SELECT ? bot) candidate CROSS JOIN (SELECT ? sender_id,? refs) m",
            (slug, message.get("sender_id") or "", refs),
        )[0]
    )


def _bot_slug(actor):
    actor = str(actor or "")
    return actor[4:] if actor.startswith("bot:") else ""


def _name(c, slug):
    row = H.bot(c, slug) or {}
    return row.get("display_name") or row.get("slug") or slug


def may_talk_to(c, slug, to, conversation=None):
    """Who an onboarding bot may send to: its manager, the people above it on the org chart, and a person it answers in
    a chat that person is in with it."""
    to = str(to or "")
    manager = _manager_actor(c, slug)
    if manager and to == manager:
        return True
    if not to.startswith("human:"):
        return False
    if conversation and conversation.get("kind") == "chat" and to in (conversation.get("participants") or []):
        return True
    return _person_above(c, to[6:], slug)


def refuse_send(c, who, to, conversation=None, what="a message"):
    """An onboarding bot sends nothing to anyone but its manager, the people above it and a person it answers in chat.
    `to` is None for a send with no person or bot on the other end (an email, a post, a channel): always refused."""
    slug = _bot_slug(who.actor) if who.role == "bot" else ""
    if not slug or not is_onboarding(c, slug):
        return
    if to is not None and may_talk_to(c, slug, to, conversation):
        return
    raise Problem(
        "onboarding",
        f"You are still onboarding, so you can't send {what} to anyone but your manager yet. "
        "Answer in chat or ask your manager; a person above you marks onboarding complete when you are ready",
        409,
    )


def _manager_actor(c, slug):
    row = c.execute(
        f"SELECT bc.reports_to,{BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bc.bot=?", (slug,)
    ).fetchone()
    if not row:
        return ""
    reports = str(row["reports_to"] or (json.loads(row["config"] or "{}") or {}).get("reports_to") or "")
    return reports if not reports or reports.startswith("human:") else H.bot_actor(reports)


def _person_above(c, pid, slug):
    from . import people as P, views

    archived = H.archived_bots(c)
    return P.manages(pid, "bot", slug, views.roster(c), views.entries(c), archived, True)


def may_complete(auth, c, who, slug):
    """Whether this caller may mark the bot's onboarding complete: the owner, or a person above it on the org chart.
    Not the bot itself, another bot, a co-owner or an admin who is not above it."""
    return (
        who.role in ("owner", "human")
        and (not who.via or who.confirmed or who.via == "botops")
        and auth.manages(c, who, "bot", slug)
    )


def ready(c, who, slug, summary):
    """The bot's own "I'm ready", with a short summary of what it learned: recorded on the bot and told to its manager.
    It stays Onboarding until a person above it marks onboarding complete."""
    if who.role != "bot" or H.actor_id(who.actor) != slug:
        raise Problem("forbidden", "Only the bot itself says it is ready", 403)
    if not is_onboarding(c, slug):
        raise Problem("onboarding", "This bot is not onboarding", 409)
    summary = str(summary or "").strip()[:SUMMARY_MAX]
    row = BS.one(c, slug)
    declared = json.loads(row["config"] or "{}") if row else {}
    declared["onboarding_ready"] = {"at": H.now(), "summary": summary}
    BS.write(c, slug, declared)
    H.event(c, who.actor, "bot.onboarding_ready", slug, {"summary": summary})
    return {"bot": slug, "stage": ONBOARDING, "ready": declared["onboarding_ready"]}


def ready_of(config_json):
    declared = json.loads(config_json or "{}") if isinstance(config_json, str) else (config_json or {})
    found = declared.get("onboarding_ready")
    return found if isinstance(found, dict) else None


# ------------------------------------------------------------------ seats
def _seat(row):
    return {
        "id": row["id"],
        "kind": "seat",
        "stage": RECRUITING,
        "title": row["title"],
        "description": row["description"],
        "reports_to": row["reports_to"],
        "team": row["team"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "updated_at": row["updated_at"],
        "agent": row["agent"],
        "agent_name": row["agent_name"],
        "request_state": row["request_state"],
    }


def seats(c):
    return [_seat(r) for r in c.execute("SELECT * FROM seats WHERE closed_at IS NULL ORDER BY created_at,id")]


def seat(c, seat_id):
    row = c.execute("SELECT * FROM seats WHERE id=? AND closed_at IS NULL", (seat_id,)).fetchone()
    if not row:
        raise Problem("not_found", "Seat not found", 404)
    return row


def _reports_to(c, value, seat_id=""):
    """A seat reports to a person (`human:<id>`), a bot that is not archived, or another open seat (`seat:<id>`: a chart
    laid out from setup has managers that are still Recruiting); never to nobody, itself or a seat under it."""
    value = str(value or "").strip()
    if value.startswith(SEAT_PREFIX):
        parent = value[len(SEAT_PREFIX) :]
        seat(c, parent)
        if seat_id and seat_id in _seat_chain(c, parent):
            raise Problem("hierarchy", "A seat cannot report to itself or to a seat under it", 422)
        return value
    if value.startswith("human:"):
        if not H.human(c, value[6:]):
            raise Problem("not_found", "Reports-to person was not found", 404)
        return value
    slug = _bot_slug(value) or value
    bot = H.resolve_bot(c, slug) if slug else None
    if not bot or bot.get("state") == "archived":
        raise Problem("not_found", "Reports-to agent was not found", 404)
    from . import bot_access as BA

    parent_access = c.execute("SELECT access FROM bot_config WHERE bot=?", (bot["id"],)).fetchone()
    if parent_access and BA.is_private_raw(parent_access["access"]):
        raise Problem("private_manager", "A private agent cannot have direct reports", 422)
    return bot["id"]


def placement(auth, c, who, reports_to, seat_id=""):
    """The reporting line a seat would take, checked the way create_seat and update_seat check it, so a caller can
    refuse before anything outside the database is done."""
    reports_to = _reports_to(c, reports_to or who.actor, seat_id)
    _may_place(auth, c, who, reports_to)
    return reports_to


def seat_view(c, seat_id):
    """One open seat as the API shows it."""
    return _seat(seat(c, seat_id))


def seat_record(c, seat_id):
    """A seat as the API shows it, open or closed: a request's answer still names its seat after the seat was closed."""
    row = c.execute("SELECT * FROM seats WHERE id=?", (seat_id,)).fetchone()
    if not row:
        raise Problem("not_found", "Seat not found", 404)
    return _seat(row)


def refuse_if_requested(row, c=None):
    """Refuse a change to a seat that has an open cloud agent request. A request being filed or canceled is in flight
    with Tico, so the change waits for it to finish; a requested seat keeps its line, team and title until the request
    is canceled (cancel_request in backend/cloud_agents.py). Filling, closing, renaming, moving and re-teaming a seat all
    call this, so none of them can land while a request is open. Given the transaction, a request a dead process left in
    flight past its window is recovered first, so the change goes ahead; returns the seat as it now is."""
    if c is not None and row["request_state"] in (FILING, CANCELING):
        from .cloud_agents import _recover_stale

        _recover_stale(c, row["id"])
        row = seat(c, row["id"])
    state = row["request_state"]
    if state in (FILING, CANCELING):
        raise Problem(
            state, "This seat's cloud agent request is in progress. Try again in a moment.", 409, retryable=True
        )
    if state and state != CANCELED:
        raise Problem("requested", "This seat has a cloud agent request: cancel the request first", 409)
    return row


def may_place_seat(auth, c, who, row):
    """Whether this person may change the line of a seat row, as update_seat and close_seat check it."""
    _may_place(auth, c, who, row["reports_to"])


def bot_parent(c, reports_to):
    """The bot or person a bot placed on this line reports to. A bot cannot report to a seat, so a seat answers to the
    person or bot above it."""
    value = str(reports_to or "")
    return _anchor(c, value) if value.startswith(SEAT_PREFIX) else value


def _seat_chain(c, seat_id):
    """This seat and the seats above it, nearest first. Closed seats count: the chart hangs a seat under a closed
    seat's own manager (`org_parent`), so a line through one can still close a circle. A missing seat ends it."""
    chain = []
    while seat_id and seat_id not in chain:
        row = c.execute("SELECT reports_to FROM seats WHERE id=?", (seat_id,)).fetchone()
        if not row:
            break
        chain.append(seat_id)
        reports = str(row["reports_to"] or "")
        seat_id = reports[len(SEAT_PREFIX) :] if reports.startswith(SEAT_PREFIX) else ""
    return chain


def _anchor(c, reports_to):
    """The person or bot a seat answers to in the end: up through any seats above it. A line that goes round answers
    to nobody, so only the owner may place under it."""
    seen = set()
    while reports_to.startswith(SEAT_PREFIX) and reports_to not in seen:
        seen.add(reports_to)
        row = c.execute("SELECT reports_to FROM seats WHERE id=?", (reports_to[len(SEAT_PREFIX) :],)).fetchone()
        reports_to = str(row["reports_to"] or "") if row else ""
    return "" if reports_to.startswith(SEAT_PREFIX) else reports_to


def _may_place(auth, c, who, reports_to):
    """The owner places a seat anywhere; a person places one under themselves or anyone below them, a seat under a seat
    counting as under the person or bot that seat answers to."""
    if who.role == "owner":
        return
    reports_to = _anchor(c, reports_to)
    # Agent Ops acting on the person's own request counts as them (its lent identity is never confirmed: only their tap
    # on a card is); the Assistant's own turn does not.
    if who.role == "human" and (not who.via or who.confirmed or who.via == "botops"):
        if reports_to == who.actor:
            return
        if reports_to.startswith("human:") and auth.manages(c, who, "person", reports_to[6:]):
            return
        if not reports_to.startswith("human:") and auth.manages(c, who, "bot", reports_to):
            return
    raise Problem("forbidden", "You may add or change seats only under yourself or someone below you", 403)


def _clean_title(value):
    title = " ".join(str(value or "").split())[:TITLE_MAX]
    if not title:
        raise Problem("title", "A seat needs a role title", 422)
    return title


def create_seat(auth, c, who, title, description="", reports_to="", team="", description_by=None):
    """`description_by` says whose words the job description is: the caller's by default when they wrote one."""
    reports_to = _reports_to(c, reports_to or who.actor)
    _may_place(auth, c, who, reports_to)
    return _seat(seat(c, _insert(c, who.actor, title, description, reports_to, team, description_by)))


def _insert(c, actor, title, description, reports_to, team, description_by=None, template=""):
    now, seat_id = H.now(), uuid.uuid4().hex
    description = str(description or "")[:DESCRIPTION_MAX]
    by = (actor if description.strip() else "") if description_by is None else str(description_by)
    c.execute(
        "INSERT INTO seats(id,title,description,reports_to,team,created_at,created_by,updated_at,updated_by,description_by,"
        "template) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            seat_id,
            _clean_title(title),
            description,
            reports_to,
            str(team or "").strip(),
            now,
            actor,
            now,
            actor,
            by,
            str(template or ""),
        ),
    )
    H.event(c, actor, "seat.created", seat_id, {"reports_to": reports_to})
    return seat_id


def create_seats(auth, c, who, seats):
    """Add one confirmed group of Recruiting seats; the caller's chain rule applies to every seat."""
    if not seats or len(seats) > 50:
        raise Problem("seats", "Add between 1 and 50 seats at a time", 422)
    return {
        "seats": [create_seat(auth, c, who, item.title, item.description, item.reports_to, item.team) for item in seats]
    }


def update_seat(auth, c, who, seat_id, fields):
    row = seat(c, seat_id)
    _may_place(auth, c, who, row["reports_to"])
    values = {}
    if fields.get("title") is not None:
        values["title"] = _clean_title(fields["title"])
        # Another role is another job: the template an older release set the seat up with no longer names it.
        # The same role in other capitals is still the same role.
        if values["title"].strip().casefold() != str(row["title"]).strip().casefold():
            values["template"] = ""
    if fields.get("description") is not None:
        values["description"] = str(fields["description"])[:DESCRIPTION_MAX]
        # a person's words now
        values["description_by"] = who.actor
    if fields.get("team") is not None:
        values["team"] = str(fields["team"]).strip()
    if fields.get("reports_to") is not None:
        values["reports_to"] = _reports_to(c, fields["reports_to"], seat_id)
        _may_place(auth, c, who, values["reports_to"])
    # A title, team or line said again is no change, and a requested seat still takes description edits.
    if any(k in values and values[k] != row[k] for k in ("title", "team", "reports_to")):
        row = refuse_if_requested(row, c)
    if values:
        values.update(updated_at=H.now(), updated_by=who.actor)
        c.execute("UPDATE seats SET " + ",".join(k + "=?" for k in values) + " WHERE id=?", (*values.values(), seat_id))
        if "description" in values:
            from .recruiting import end_draft

            end_draft(c, row, "Someone wrote the job description themselves, so theirs stays")
        H.event(
            c,
            who.actor,
            "seat.updated",
            seat_id,
            {"fields": sorted(k for k in values if k not in ("updated_at", "updated_by", "description_by"))},
        )
    return _seat(seat(c, seat_id))


def close_seat(auth, c, who, seat_id):
    row = seat(c, seat_id)
    _may_place(auth, c, who, row["reports_to"])
    # Closing would leave the ticket open at Tico and the first task waiting; canceling the request does both.
    row = refuse_if_requested(row, c)
    c.execute("UPDATE seats SET closed_at=?,closed_by=? WHERE id=?", (H.now(), who.actor, seat_id))
    from .recruiting import end_draft

    end_draft(c, row, "The seat was taken off the org chart")
    H.event(c, who.actor, "seat.closed", seat_id, {})
    return {"id": seat_id, "closed": True}


def fill_seat(c, who, seat_id, bot):
    """The seat a bot now fills: closed with the bot on it, the seats that reported to it report to the bot, and the bots
    put in seats under it while it was open follow the bot too (`_follow_filled`)."""
    row = seat(c, seat_id)
    row = refuse_if_requested(row, c)
    now = H.now()
    c.execute(
        "UPDATE seats SET closed_at=?,closed_by=?,filled_by=?,updated_at=?,updated_by=? WHERE id=?",
        (now, who.actor, bot, now, who.actor, seat_id),
    )
    c.execute(
        "UPDATE seats SET reports_to=?,updated_at=?,updated_by=? WHERE reports_to=? AND closed_at IS NULL",
        (bot, now, who.actor, SEAT_PREFIX + seat_id),
    )
    _follow_filled(c, who, seat_id, bot, now)
    from .recruiting import end_draft

    end_draft(c, row, "The seat was filled")
    H.event(c, who.actor, "seat.filled", seat_id, {"bot": bot})


def _follow_filled(c, who, seat_id, bot, now):
    """Bots put in seats under this one while it was open report to the bot that fills it: their seats closed at
    `seat:<this>`. One moves only while it still reports where it was placed (`placed_under`, kept when it filled its
    seat), so a line someone changed by hand stays. A move that would close a circle (this seat's manager was moved under
    the bot put in it while it was open) is skipped, and that bot stays where it was placed. `_set_parent` revalidates
    Finance's org."""
    from .settings_admin import SettingsAdmin, _set_parent

    for found_seat in c.execute(
        "SELECT filled_by FROM seats WHERE reports_to=? AND closed_at IS NOT NULL AND filled_by<>''",
        (SEAT_PREFIX + seat_id,),
    ).fetchall():
        found = c.execute("SELECT reports_to FROM bot_config WHERE bot=?", (found_seat["filled_by"],)).fetchone()
        if not found:
            continue
        placed = BS.read(c, found_seat["filled_by"]).get("placed_under")
        if placed is None or (found["reports_to"] or "") != placed:
            continue
        try:
            SettingsAdmin._parent(
                c, found_seat["filled_by"], bot
            )  # the bot hierarchy's own check: no circle, bot exists
        except Problem as err:
            if err.code == "hierarchy":
                continue
            raise
        _set_parent(c, who.actor, found_seat["filled_by"], bot, now)


def org_parent(seat_row, roster, employees, archived=(), all_seats=None, bare_people=False):
    """Where a seat hangs on the chart: under the open seat it reports to (`s:<id>`), else under its bot while that bot
    is on the chart, else under its person, as a bot reporting there would (backend/people.py `org_parent`). A closed
    seat above it is passed over for whatever that seat answered to. `all_seats` is {id: row}, closed seats too."""
    from . import people as P

    all_seats = all_seats or {}
    reports, seen = str(seat_row["reports_to"] or ""), {seat_row["id"]}
    while reports.startswith(SEAT_PREFIX):
        parent = all_seats.get(reports[len(SEAT_PREFIX) :])
        if not parent or parent["id"] in seen:
            reports = ""
            break
        if not parent["closed_at"]:
            return "s:" + parent["id"]
        seen.add(parent["id"])
        reports = str(parent["reports_to"] or "")
    probe = "seat:" + seat_row["id"]
    return P.org_parent(
        "bot",
        probe,
        roster,
        {**(employees or {}), probe: {"reports_to": reports, "team": seat_row["team"] or ""}},
        archived,
        bare_people,
    )


def all_seats(c):
    return {row["id"]: row for row in c.execute("SELECT * FROM seats")}


def chart_seats(c, roster, employees, archived=(), may_see=lambda slug: True):
    """The open seats as the sidebar's team chart draws them (GET /api/humans): each with its title, job description and
    where it hangs. Private bots are leaf-only; unseen bots are still skipped as defense-in-depth."""
    from . import people as P

    every, out, bare = all_seats(c), [], True
    for row in every.values():
        if row["closed_at"]:
            continue
        parent = org_parent(row, roster, employees, archived, every, bare)
        # Defense-in-depth: never hang an open seat beneath a bot the caller cannot see.
        seen: set[str] = set()
        while parent.startswith("b:") and parent not in seen and not may_see(parent[2:]):
            seen.add(parent)
            parent = P.org_parent("bot", parent[2:], roster, employees, archived, bare)
        out.append(
            {
                "id": row["id"],
                "kind": "seat",
                "stage": RECRUITING,
                "title": row["title"],
                "description": row["description"],
                "team": row["team"],
                "reports_to": row["reports_to"],
                "created_at": row["created_at"],
                "org_parent": parent,
            }
        )
    return sorted(out, key=lambda seat: (seat["created_at"], seat["id"]))
