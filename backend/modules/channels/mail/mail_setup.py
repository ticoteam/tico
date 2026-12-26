"""One owner-confirmed setup of a bot's mailbox access and sending policy (Product task "Owner-confirmed mailbox and
sending setup for one bot", spec of 21 Dec 2026, with the Security Owner's authorization review of the same day).

Agent Ops, asked by a person (or the person themselves), prepares one setup for one bot and one mailbox: the bot's
access level on that mailbox and values for the bot's own sending policy layer (`bot:<id>`), with an optional end
date. Preparing changes nothing but this: in the same write, Tico itself posts the setup's Confirm card to each person
who must confirm a part (`post_cards`), and with nobody to ask nothing is prepared. The setup is applied only when
every part of it has been confirmed by a person who holds that right today, themselves: signed in to Tico, or with their
own API token while the company's Personal API approvals rule is on (`task_asks.own_click`):

- the access part: the mailbox's own person for a personal mailbox, an admin for a shared inbox
  (`mailbox_access._manager`, the right a grant by hand needs);
- the policy part: a manager of the bot when nothing loosens, an admin who manages the bot when anything does
  (`mail_settings.update` and `email_sending.write_bot`, the rights a change by hand needs).

One person holding both rights confirms once. A confirm binds the content hash (every before and after value, the
scope, who prepared it), is used once, and a proposal lapses after PROPOSAL_DAYS. When the last part is confirmed the
server re-checks every confirmer's right and every before value, then writes the access row and the bot's policy layer
in one transaction: all or nothing. Nothing else is written: never the company or inbox layer, never a waiting send,
hold, blocked recipient or Never.

Revoke (any confirmer, the mailbox's person, a bot manager, an admin, or Agent Ops for one of them) never leaves a
value looser than it is at revoke time: each value it still holds goes back to the last value that no ended setup set
(an active setup's, one set by hand, or the one from before the first; `mail_values.held`) unless that is looser; a value
changed by hand since is kept and named. A passed end date revokes the same way (`expired`).
A setup also ends by itself when what it was given for goes away (`end_for`): the bot is archived, the mailbox is
stopped, or a personal mailbox's person leaves. Each revokes an active setup the same way and voids a proposal. A
confirmer who no longer holds the right they used is said once to the admins (`sweep`); the setup stays until one acts.

Every event is one append-only `audit_log` row on `mail_setup:<id>` (backend/audit_log.py), no mail content.
"""

import copy
import hashlib
import json

from fastapi import Request
from pydantic import Field

from backend import api_routing
from backend import audit_log
from backend import connect_cards
from backend import task_asks
from backend import threads
from backend.deps import Injected
from backend.models import Contract, Empty
from backend.store import H, Problem

from . import email_sending as S
from . import mail_values as V
from . import mailbox_access as MA

AGENT_OPS = H.FLEET_MAINTAINER
PROPOSAL_DAYS = 7
OPEN = ("proposed",)
LIVE = ("active",)
ENDED = ("declined", "voided", "failed", "revoked", "expired")
# Bot-layer keys a setup may set: every policy key but the caps counted at company or inbox scope.
KEYS = tuple(key for key in S.DEFAULTS if key not in S.CAP_SCOPES)
ORDER = {
    "mode": ("never", "ask_first", "on_their_own"),
    "what": ("replies_only", "replies_and_new"),
    "to": ("internal", "known_addresses", "anyone"),
}
HIGHER_LOOSER = ("daily_cap", "max_outside_recipients")
LOWER_LOOSER = ("pacing_seconds", "undo_seconds")
# Who may approve, and who handles a recipient themselves, have no order: any change counts as loosening.
UNORDERED = ("who_can_ok", "approvers", "owner_handles")
REFUSED = "refused"


class Refusal(Problem):
    """A confirm or decline refused: kept on the setup's record by the route once the write is undone. `lapse`: the
    proposal no longer stands, and is voided then too."""

    def __init__(self, problem, sid, actor="", via=None, lapse=False):
        super().__init__(problem.code, problem.detail, problem.status, extra=problem.extra)
        self.sid, self.actor, self.via, self.lapse = sid, actor, via, lapse


class PartFailed(Exception):
    """One part of a setup could not be written: `part` names it."""

    def __init__(self, part, problem):
        super().__init__(problem.detail)
        self.part, self.problem = part, problem


# ------------------------------------------------------------------------------------------- what counts as looser
def looser(key, before, after):
    """Whether `after` lets the bot do more than `before`, for one effective policy key or `access`."""
    if before == after:
        return False
    if key == "access":
        return MA.RANK[after] > MA.RANK[before]
    if key in ORDER:
        return ORDER[key].index(after) > ORDER[key].index(before)
    if key in HIGHER_LOOSER:
        return after > before
    if key in LOWER_LOOSER:
        return after < before
    if key.startswith("ask_") or key == "second_review":
        return bool(before) and not after
    if key == "blocked_recipients":
        return bool(set(before) - set(after))
    return key in UNORDERED


# --------------------------------------------------------------------------------------------------- reading
def _row(c, sid):
    found = c.execute("SELECT * FROM mail_setups WHERE id=?", (str(sid or ""),)).fetchone()
    if not found:
        raise Problem("not_found", "Setup not found", 404)
    return dict(found)


def _content(row):
    return json.loads(row["content"])


def _hash(content):
    return hashlib.sha256(S.dump(content).encode()).hexdigest()


def _bot_id(c, bot):
    row = H.resolve_bot(c, str(bot or ""))
    if not row or row.get("state") == "archived":
        raise Problem("not_found", "Bot not found", 404)
    return row["id"]


def _mailbox(c, address):
    row = MA._row(c, address)
    if not row:
        raise Problem("not_found", "Mailbox not found", 404)
    if row["status"] != "active":
        raise Problem("stopped", f"{row['address']} is not used in Tico", 409)
    return row


def _access_level(c, mailbox_id, bot):
    found = c.execute(
        "SELECT level FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type='bot' AND grantee_id=?",
        (mailbox_id, bot),
    ).fetchone()
    return found["level"] if found else "none"


def _layer(c, bot):
    return {k: v for k, v in S.saved(c, "bot:" + bot).items() if k in S.DEFAULTS}


def _effective(c, address, bot, layer=None):
    """The bot's effective policy on this mailbox, with `layer` in place of its saved bot layer when given."""
    if layer is None:
        return S.effective(c, address, bot)
    return S.effective(c, address, bot, read=lambda scope: layer if scope == "bot:" + bot else S.saved(c, scope))


def _scope(c, bot, address):
    """Every mailbox the bot's own policy layer reaches: the ones it uses now and the setup's own. The bot layer is
    one for all of them (email_sending.effective), so a setup is judged on each, and on sends from no inbox."""
    boxes = {box["address"] for box in MA.mailboxes_for(c, "bot:" + bot)}
    return sorted(boxes | {address})


def _looser_anywhere(c, bot, scope, key, before_layer, after_layer):
    """Whether `after_layer` lets the bot do more for `key` than `before_layer` on any mailbox in `scope`."""
    return any(
        looser(key, _effective(c, box, bot, before_layer)[key], _effective(c, box, bot, after_layer)[key])
        for box in (*scope, "")
    )


def _assess(c, bot, address, values, layer):
    """What `values` on the bot layer do from `layer`: the mailboxes they reach, the named mailbox's effective values
    before and after, and the keys they loosen anywhere in that reach. Prepared once, checked again at apply."""
    after_layer = {**layer, **values}
    scope = _scope(c, bot, address)
    eff_before = _effective(c, address, bot, layer)
    eff_after = _effective(c, address, bot, after_layer)
    return {
        "scope": scope,
        "effective": {key: {"before": eff_before[key], "after": eff_after[key]} for key in sorted({*values, "mode"})},
        "loosens": sorted(key for key in values if _looser_anywhere(c, bot, scope, key, layer, after_layer)),
    }


def _now_values(c, content):
    """What the setup's before values are now: the bot's access level and its bot-layer values (None: not set)."""
    bot, box = content["bot"], content["mailbox"]
    layer = _layer(c, bot)
    return {
        "access": _access_level(c, box["id"], bot),
        "policy": {key: layer.get(key) for key in content["policy"]},
    }


def _stale(c, content):
    """The first value that no longer matches what was prepared, or ''."""
    now = _now_values(c, content)
    if content["access"] and now["access"] != content["access"]["before"]:
        return "access"
    for key, change in content["policy"].items():
        if now["policy"][key] != change["before"]:
            return key
    if content["policy"]:
        # The company and inbox layers under it, and the mailboxes it reaches, are what the confirm was shown too.
        values = {key: change["after"] for key, change in content["policy"].items()}
        found = _assess(c, content["bot"], content["mailbox"]["address"], values, _layer(c, content["bot"]))
        if found["scope"] != content["scope"]:
            return "the mailboxes the agent uses"
        if found["effective"] != content["effective"] or found["loosens"] != _policy_loosens(content):
            return "the company or inbox policy under it"
    return ""


# ------------------------------------------------------------------------------------------------- who may do it
def _who_prepares(who):
    """(preparer, requester) for a prepare: a person signed in, or Agent Ops acting for one. Nobody else."""
    if who.support or getattr(who, "view", ""):
        raise Problem("forbidden", "Tico support does not prepare a mail setup", 403)
    if who.role in ("owner", "human") and str(who.actor).startswith("human:"):
        if who.via == "botops":
            return "bot:" + AGENT_OPS, who.actor
        if not who.via and not who.task_actor:
            return who.actor, who.actor
    raise Problem("forbidden", "Only a person, or Agent Ops asked by a person, prepares a mail setup", 403)


def _person(auth, c, actor):
    try:
        return auth.identity_for_actor(c, actor)
    except Problem:
        return None


def holds(auth, c, content, part, actor):
    """Whether the person `actor` holds the right `part` of this setup needs, today."""
    who = _person(auth, c, actor)
    if who is None:
        return False
    if part == "access":
        try:
            MA._manager(c, actor, MA._require_row(c, content["mailbox"]["id"]), "confirm this access")
        except Problem:
            return False
        return True
    bot = content["bot"]
    if not auth.bot_manager(c, who, bot):
        return False
    return not _policy_loosens(content) or auth.bot_admin(who)


def _policy_loosens(content):
    return [key for key in content["loosens"] if key != "access"]


def who_can(c, content, part):
    """Who may confirm a part, in words."""
    box = content["mailbox"]
    if part == "access":
        if box["kind"] == "shared":
            return "an admin"
        person = MA._Facts(c).person(box.get("person_id")) or {}
        return person.get("name") or box["address"] + "'s own person"
    if _policy_loosens(content):
        return "an admin who manages " + content["bot"]
    return "a person who manages " + content["bot"]


def _readers(auth, c, who, row):
    """Who reads a setup and its history: anyone who may confirm or revoke it, and each confirmer."""
    if who.role not in ("owner", "human") or not str(who.actor).startswith("human:"):
        return False
    content = _content(row)
    confirms = json.loads(row["confirms"] or "{}")
    if who.actor in (row["requested_by"], *(v["by"] for v in confirms.values())):
        return True
    return _may_revoke(auth, c, who, content, row)


def _may_revoke(auth, c, who, content, row=None):
    """A confirmer still on the team, the mailbox's person, a manager of the bot or an admin, as themselves or
    through Agent Ops."""
    if who.role not in ("owner", "human") or not str(who.actor).startswith("human:"):
        return False
    if who.support or getattr(who, "view", "") or who.via not in ("", "botops"):
        return False
    confirms = json.loads(row["confirms"] or "{}") if row else {}
    if who.actor in {v["by"] for v in confirms.values()} and _person(auth, c, who.actor):
        return True
    if auth.bot_admin(who) or auth.bot_manager(c, who, content["bot"]):
        return True
    box = content["mailbox"]
    return box["kind"] == "personal" and box.get("person_id") == H.actor_id(who.actor)


# ------------------------------------------------------------------------------------------------------ audit
def _audit(c, row, event, actor, extra=None, via=None):
    content = _content(row)
    after = {
        "event": event,
        "setup": row["id"],
        "content_sha256": row["content_hash"],
        "state": row["state"],
        "bot": content["bot"],
        "mailbox": content["mailbox"]["address"],
        "mailbox_kind": content["mailbox"]["kind"],
        "prepared_by": row["prepared_by"],
        "requested_by": row["requested_by"],
        "access": content["access"],
        "policy": content["policy"],
        "ends_at": content["ends_at"],
        **(extra or {}),
    }
    audit_log.write(c, actor, "mail_setup:" + row["id"], None, after, via=via)


def _token(who):
    """The person's API token a confirm or decline came through, for its audit row; None for a signed-in click."""
    return "token:" + who.token_label if who.via_token else None


def _set(c, sid, **values):
    values["updated_at"] = H.now()
    sets = ",".join(f"{key}=?" for key in values)
    c.execute(f"UPDATE mail_setups SET {sets} WHERE id=?", (*values.values(), sid))
    return _row(c, sid)


def refuse(c, row, who, why):
    """A refused confirm or decline: the route records it (who tried, which rule) once the write is rolled back."""
    del c
    return Refusal(why, row["id"], who.actor, who.via or None)


def _audited(deps, call):
    """Run a confirm or decline; a refusal it marked gets its own audit row, kept although the write was undone."""
    try:
        return call()
    except Refusal as e:
        with deps.store.transaction() as c:
            if e.lapse:
                _lapse(c, _row(c, e.sid))
            else:
                _audit(c, _row(c, e.sid), REFUSED, e.actor, {"why": e.detail, "rule": e.code}, via=e.via)
        raise


# ---------------------------------------------------------------------------------------------------- prepare
class SetupRequest(Contract):
    mailbox: str = Field(min_length=3, max_length=320)
    access: str | None = None
    policy: S.PolicyUpdate = Field(default_factory=S.PolicyUpdate)
    ends_at: str | None = Field(default=None, max_length=40)


def _normal_policy(c, bot, address, body):
    """The bot-layer values and the requested list entries. The write merges the lists into what is in force."""
    values = body.model_dump(exclude_none=True)
    values.pop("inherit", None)
    if body.inherit:
        raise Problem("policy", "A setup sets values; it does not clear the agent's layer", 422)
    for key in values:
        if key not in KEYS:
            raise Problem("policy", "Set " + key + " at its company or inbox scope", 422)
    for key, allowed in (
        ("mode", S.MODES),
        ("what", ORDER["what"]),
        ("to", ORDER["to"]),
        ("who_can_ok", ("bot_managers", "inbox_admins", "named_people")),
    ):
        if key in values and values[key] not in allowed:
            raise Problem("policy", "Invalid " + key, 422)
    if values.get("approvers") and any(not MA._Facts(c).person(pid) for pid in values["approvers"]):
        raise Problem("policy", "Approvers must be people on the team", 422)
    requested_lists = {key: S.entries(values[key]) for key in S.LISTS if key in values}
    current = _effective(c, address, bot)
    for key, entries in requested_lists.items():
        values[key] = S.entries([*current[key], *entries])
    return values, requested_lists


def prepare(c, auth, who, bot, body):
    """Prepare one setup: nothing changes. Returns its view."""
    preparer, requester = _who_prepares(who)
    bot = _bot_id(c, bot)
    if preparer == "bot:" + bot or requester == "bot:" + bot:
        raise Problem("self_grant", "An agent never prepares a setup for itself", 403)
    requester_who = _person(auth, c, requester)
    if requester_who is None:
        raise Problem("forbidden", "Only a person on the team asks for a mail setup", 403)
    auth.require_read(c, requester_who, bot)
    box = _mailbox(c, body.mailbox)
    if body.access is not None and body.access not in MA.GRANT_LEVELS:
        raise Problem("invalid", "access is read or read_write", 422)
    values, requested_lists = _normal_policy(c, bot, box["address"], body.policy)
    if body.access is None and not values:
        raise Problem("invalid", "A setup names an access level or at least one sending policy value", 422)
    ends_at = None
    if body.ends_at:
        parsed = H.parse_ts(body.ends_at)
        if parsed is None or parsed.tzinfo is None:
            raise Problem("invalid", "ends_at is a date and time with its zone, e.g. 2027-01-31T00:00:00Z", 422)
        ends_at = H.shift(body.ends_at)
        if ends_at <= H.now():
            raise Problem("invalid", "The end date has passed", 422)
    layer = _layer(c, bot)
    before_level = _access_level(c, box["id"], bot)
    assessed = _assess(c, bot, box["address"], values, layer)
    loosens = list(assessed["loosens"])
    access = None
    if body.access is not None and body.access != before_level:
        access = {"before": before_level, "after": body.access}
        if looser("access", before_level, body.access):
            loosens.append("access")
    content = {
        "bot": bot,
        "mailbox": {
            "id": box["id"],
            "address": box["address"],
            "kind": box["kind"],
            "person_id": box.get("person_id"),
        },
        "access": access,
        "policy": {key: {"before": layer.get(key), "after": values[key]} for key in sorted(values)},
        "effective": assessed["effective"],
        "scope": assessed["scope"],
        "ends_at": ends_at,
        "prepared_by": preparer,
        "requested_by": requester,
        "loosens": loosens,
        "parts": [part for part, needed in (("access", access), ("policy", values)) if needed],
    }
    if requested_lists:
        content["requested_lists"] = requested_lists
    now = H.now()
    waiting = c.execute(
        "SELECT * FROM mail_setups WHERE bot_id=? AND mailbox_id=? AND state='proposed'", (bot, box["id"])
    ).fetchall()
    for old in waiting:
        # The same call again (a retry): the setup that waits, with what is confirmed of it, asked of whoever holds a
        # part still open today.
        if old["content_hash"] == _hash(content) and not _lapsed(c, dict(old)):
            _reconcile_cards(auth, c, dict(old), content)
            return view(c, auth, dict(old), who=requester_who)
    asked = _to_ask(auth, c, content, content["parts"])
    # A new proposal for the same bot and mailbox replaces one still waiting.
    for old in waiting:
        _audit(c, _set(c, old["id"], state="voided", result=S.dump({"why": "replaced"})), "voided", preparer)
        for card in _cards(c, old["id"]):
            threads.take_back(c, card["id"])  # the new card replaces it, so nobody is asked twice
    sid = H.new_id()
    c.execute(
        "INSERT INTO mail_setups(id, bot_id, mailbox_id, state, content, content_hash, prepared_by, requested_by, "
        "confirms, expires_at, ends_at, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sid,
            bot,
            box["id"],
            "proposed",
            S.dump(content),
            _hash(content),
            preparer,
            requester,
            "{}",
            H.shift(now, days=PROPOSAL_DAYS),
            ends_at,
            now,
            now,
        ),
    )
    row = _row(c, sid)
    _audit(c, row, "proposed", preparer, via="botops" if preparer != requester else None)
    post_cards(c, row, asked)
    return view(c, auth, row, who=requester_who)


# --------------------------------------------------------------------------------------------- the Confirm card
# The words of the message that carries the card: they reach notifications and search as text, so they name nothing of
# the setup. The card says it all, read with its reader's own rights.
CARD_WORDS = "A mail setup is waiting for you to confirm. Nothing changes until it is confirmed."


def _to_ask(auth, c, content, parts):
    """Who gets the Confirm card: for each of `parts`, the person who asked for the setup when they hold it, else everyone
    who holds it today (`holds`). A part nobody can confirm refuses the setup."""
    requester = content["requested_by"]
    asked = []
    for part in parts:
        found = [requester] if holds(auth, c, content, part, requester) else []
        if not found:
            people = (H.human_actor(pid) for pid in sorted(MA._Facts(c).people))
            found = [actor for actor in people if holds(auth, c, content, part, actor)]
        if not found:
            raise Problem(
                "nobody_to_confirm",
                "Nobody can confirm this setup: it needs " + who_can(c, content, part) + ", signed in to Tico",
                409,
            )
        asked += [actor for actor in found if actor not in asked]
    return asked


def post_cards(c, row, people):
    """Tico's message with the setup's Confirm card, one to each of `people`, in the caller's transaction: a card that
    cannot be posted undoes the setup too. It goes in their private chat with Agent Ops, read by them alone (never a
    bot's shared Home); without an Agent Ops bot, in Tico's own notices to them."""
    refs = {"shows": [connect_cards.MAIL_SETUP + row["id"]]}
    agent_ops = H.bot(c, AGENT_OPS)
    for actor in people:
        room = None
        if agent_ops and agent_ops.get("state") != "archived":
            room = threads.dm(c, actor, [H.bot_actor(AGENT_OPS)], private=True)["id"]
        H.say(c, H.TICO_ACTOR, actor, CARD_WORDS, conversation_id=room, kind="notice", refs=refs)


def _reconcile_cards(auth, c, row, content):
    """The waiting setup's cards, as rights stand today: one for each person a part still open asks, and none for a
    person who holds no part of it any more."""
    confirms = json.loads(row["confirms"] or "{}")
    asked = _to_ask(auth, c, content, [part for part in content["parts"] if part not in confirms])
    have = set()
    for card in _cards(c, row["id"]):
        actor = card["recipient_id"]
        if any(holds(auth, c, content, part, actor) for part in content["parts"]):
            have.add(actor)
        else:
            threads.take_back(c, card["id"])
    post_cards(c, row, [actor for actor in asked if actor not in have])


def _cards(c, sid):
    """Tico's messages that carry this setup's card and still stand in a chat."""
    return c.execute(
        "SELECT id, recipient_id FROM messages m WHERE m.sender_id=? AND m.kind='notice' AND m.created_at>=? "
        "AND m.deleted_at IS NULL AND EXISTS (SELECT 1 FROM json_each(m.refs,'$.shows') WHERE value=?)",
        (H.TICO_ACTOR, _row(c, sid)["created_at"], connect_cards.MAIL_SETUP + sid),
    ).fetchall()


def has_card(c, sid, actor):
    """Whether `actor` already has this setup's card from Tico, so a message to them that shows it again (Agent Ops's,
    say) carries none (thread_api's send)."""
    return any(card["recipient_id"] == actor for card in _cards(c, sid))


# ---------------------------------------------------------------------------------------------------- confirm
class Confirm(Contract):
    content_sha256: str = Field(min_length=64, max_length=64)


def _lapsed(c, row):
    """Why a proposal no longer stands (past its expiry, or a before value changed underneath), or ''."""
    if row["state"] != "proposed":
        return ""
    if row["expires_at"] <= H.now():
        return "expired"
    if row["ends_at"] and row["ends_at"] <= H.now():
        return "its end date passed"
    stale = _stale(c, _content(row))
    return "changed since it was prepared: " + stale if stale else ""


def _lapse(c, row):
    """Void a proposal that no longer stands. Returns the row."""
    why = _lapsed(c, row)
    if not why:
        return row
    row = _set(c, row["id"], state="voided", result=S.dump({"why": why}))
    _audit(c, row, "voided", "system", {"why": why})
    return row


def _standing(c, row, who):
    """Refuse a confirm or decline of a proposal that lapsed; the route voids it once this write is undone."""
    why = _lapsed(c, row)
    if why:
        raise Refusal(
            Problem("voided", "This setup was voided (" + why + "); Agent Ops prepares it again", 409),
            row["id"],
            lapse=True,
        )
    if row["state"] != "proposed":
        raise Refusal(
            Problem("not_open", "This setup is " + row["state"] + "; Agent Ops prepares it again", 409),
            row["id"],
            who.actor,
            who.via or None,
        )


def confirm(c, auth, who, sid, body):
    """The person's own click confirms every part of the setup they hold the right for. The last part applies it."""
    row = _row(c, sid)
    if not task_asks.own_click(who, c):
        raise refuse(
            c,
            row,
            who,
            Problem(
                "own_click",
                "Only the person confirms a mail setup, signed in to Tico or with their own API token where the company "
                "allows it: not an agent, Agent Ops, the Assistant or Tico support",
                403,
            ),
        )
    content = _content(row)
    held = _held_parts(auth, c, who, content)
    if not _may_read_full(auth, c, who, content, row, held):
        raise refuse(c, row, who, Problem("forbidden", "You do not have permission to confirm this mail setup", 403))
    _standing(c, row, who)
    confirms = json.loads(row["confirms"] or "{}")
    mine = [p for p in held if p not in confirms]
    if not mine:
        left = [p for p in content["parts"] if p not in confirms]
        names = " and ".join(who_can(c, content, p) for p in left)
        raise refuse(c, row, who, Problem("forbidden", "Only " + names + " may confirm this setup", 403))
    if body.content_sha256 != row["content_hash"]:
        raise refuse(c, row, who, Problem("changed", "This setup is not the one you were shown", 409))
    now = H.now()
    for part in mine:
        confirms[part] = {"by": who.actor, "at": now}
    row = _set(c, sid, confirms=S.dump(confirms))
    _audit(c, row, "confirmed", who.actor, {"parts": mine}, via=_token(who))
    if all(p in confirms for p in content["parts"]):
        row = _apply(c, auth, row)
    return view(c, auth, row, who=who)


def _apply(c, auth, row):
    """Re-check every confirmer's right and every before value, then write it all, or record which one failed."""
    content = _content(row)
    confirms = json.loads(row["confirms"])
    failed = _stale(c, content)
    failed = failed and {"value": failed, "why": "changed since it was prepared"}
    for part in content["parts"]:
        if failed:
            break
        if not holds(auth, c, content, part, confirms[part]["by"]):
            failed = {"value": part, "why": "the person who confirmed it no longer holds that right"}
    if not failed:
        c.execute("SAVEPOINT mail_setup_apply")
        try:
            _write(c, row["id"], content, confirms)
        except PartFailed as e:
            c.execute("ROLLBACK TO mail_setup_apply")
            failed = {"value": e.part, "why": e.problem.detail}
        finally:
            c.execute("RELEASE mail_setup_apply")
    if failed:
        row = _set(c, row["id"], state="failed", result=S.dump(failed))
        _audit(c, row, "failed", "system", failed)
        return row
    kept = _keep_waiting(c, row, content)
    row = _set(c, row["id"], state="active", applied_at=H.now())
    _audit(c, row, "applied", "system", {"confirms": confirms, "kept_sends": len(kept)})
    return row


def _keep_waiting(c, row, content):
    """The bot's sends waiting for an OK now: a setup, applied or revoked, never decides them again. The queue leaves
    each as it is until a person answers its OK (email_sending._lease, `kept_by_setup`); the rules then in force
    decide it from there, and at dispatch."""
    ids = [
        r["id"]
        for r in c.execute(
            "SELECT id FROM outbound_email WHERE bot=? AND queue_state='waiting_approval'", (content["bot"],)
        )
    ]
    c.executemany(
        "INSERT OR IGNORE INTO mail_setup_kept_sends(send_id, setup_id) VALUES(?,?)", [(i, row["id"]) for i in ids]
    )
    return ids


class _Who:
    """The actor a write is recorded under: the person who confirmed that part."""

    def __init__(self, actor):
        self.actor = actor
        self.via = ""


def _write(c, sid, content, confirms):
    """The bot's policy layer, then its access row: a failure in either undoes both (the caller's savepoint)."""
    bot, box = content["bot"], content["mailbox"]
    if content["policy"]:
        values = {key: change["after"] for key, change in content["policy"].items()}
        try:
            S.update_policy(c, _Who(confirms["policy"]["by"]), "bot:" + bot, S.PolicyUpdate(**values), setup=sid)
        except Problem as e:
            raise PartFailed("policy", e) from e
    if content["access"]:
        try:
            MA.grant(c, confirms["access"]["by"], box["id"], "bot", bot, content["access"]["after"], setup=sid)
        except Problem as e:
            raise PartFailed("access", e) from e


def decline(c, auth, who, sid):
    row = _row(c, sid)
    if not task_asks.own_click(who, c):
        raise refuse(
            c,
            row,
            who,
            Problem(
                "own_click",
                "Only the person declines a setup, signed in to Tico or with their own API token where the company allows it",
                403,
            ),
        )
    _standing(c, row, who)
    content = _content(row)
    if not any(holds(auth, c, content, p, who.actor) for p in content["parts"]):
        raise refuse(c, row, who, Problem("forbidden", "Only a person who may confirm it declines it", 403))
    row = _set(c, sid, state="declined", ended_at=H.now(), ended_by=who.actor)
    _audit(c, row, "declined", who.actor, via=_token(who))
    return view(c, auth, row, who=who)


# ----------------------------------------------------------------------------------------------------- revoke
def _undo(c, row, actor):
    """Put back what the setup changed and still holds, never looser than now. Returns {restored, kept_looser,
    changed_since}; the last names what a newer setup or a hand holds."""
    content = _content(row)
    bot, box = content["bot"], content["mailbox"]
    now = _now_values(c, content)
    out = {"restored": [], "kept_looser": [], "changed_since": []}
    if content["access"]:
        held, level = V.held(c, row["id"], bot, V.ACCESS, now["access"], box["id"])
        if not held:
            out["changed_since"].append("access")
        elif looser("access", now["access"], level):
            out["kept_looser"].append("access")
        else:
            if level == "none":
                c.execute(
                    "DELETE FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type='bot' AND grantee_id=?",
                    (box["id"], bot),
                )
            else:
                c.execute(
                    "UPDATE mailbox_accesses SET level=?, updated_at=? WHERE mailbox_id=? AND grantee_type='bot' "
                    "AND grantee_id=?",
                    (level, H.now(), box["id"], bot),
                )
            MA.sync_directory_visibility(c, box["id"])
            out["restored"].append("access")
    layer = _layer(c, bot)
    scope = _scope(c, bot, box["address"])
    restore = {}
    for key in content["policy"]:
        held, value = V.held(c, row["id"], bot, key, now["policy"][key])
        if not held:
            out["changed_since"].append(key)
            continue
        candidate = {**layer, **restore}
        if value is None:
            candidate.pop(key, None)
        else:
            candidate[key] = value
        if _looser_anywhere(c, bot, scope, key, layer, candidate):
            out["kept_looser"].append(key)
            continue
        restore[key] = value
    if restore:
        current = {**layer}
        for key, value in restore.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        c.execute(
            "INSERT INTO email_sending_policies VALUES(?,?,?,?) ON CONFLICT(scope) DO UPDATE SET "
            "settings=excluded.settings,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
            ("bot:" + bot, S.dump(current), H.now(), "mail_setup"),
        )
        out["restored"] += sorted(restore)
    after = _now_values(c, content)
    ended = {key: (now["policy"][key], after["policy"][key]) for key in content["policy"]}
    if content["access"]:
        ended[V.ACCESS] = (now["access"], after["access"])
    for key, (found, value) in ended.items():
        V.record(c, actor, bot, key, found, value, mailbox_id=box["id"], setup=row["id"], event=V.ENDED)
    return out


EXPIRED = "expired"
BOT_ARCHIVED = "the agent was archived"
MAILBOX_STOPPED = "the mailbox was stopped"
PERSON_LEFT = "the mailbox's person left"
LOST_RIGHT = "confirmer_lost_right"
# Setups that end together end as they were stacked, so the outcome never depends on the order rows are read in.
NEWEST_FIRST = f"ORDER BY {V.APPLIED_ORDER} DESC"


def revoke(c, auth, who, sid, *, why=""):
    """Revoke an active setup: a person's (`who`), or Tico's own when `why` names what ended it (EXPIRED, or what
    `end_for` was told)."""
    row = _row(c, sid)
    content = _content(row)
    expired = why == EXPIRED
    if not why and not _may_revoke(auth, c, who, content, row):
        raise Problem(
            "forbidden",
            "Only a person who confirmed it, the mailbox's person, a manager of the agent or an admin revokes it",
            403,
        )
    if row["state"] != "active":
        raise Problem("not_active", "This setup is " + row["state"], 409)
    kept = _keep_waiting(c, row, content)
    actor = "system" if why else who.actor
    result = _undo(c, row, actor)
    if why and not expired:
        result["why"] = why
    row = _set(
        c,
        sid,
        state="expired" if expired else "revoked",
        ended_at=H.now(),
        ended_by=actor,
        result=S.dump(result),
    )
    event = "expired" if expired else "revoked"
    _audit(c, row, event, actor, {**result, "kept_sends": len(kept)}, via=None if why else (who.via or None))
    return view(c, auth, row, who=who) if auth else None


def end_for(c, why, *, bot="", mailbox_id="", person_id=""):
    """What a setup was given for went away: revoke each active setup of `bot`, on `mailbox_id`, or on `person_id`'s
    personal mailboxes, and void each proposal there. In the caller's transaction; returns how many ended."""
    if bot:
        sql, args = "bot_id=?", (bot,)
    elif mailbox_id:
        sql, args = "mailbox_id=?", (mailbox_id,)
    elif person_id:
        sql = "mailbox_id IN (SELECT id FROM mailboxes WHERE kind='personal' AND person_id=?)"
        args = (person_id,)
    else:
        return 0
    rows = c.execute(
        f"SELECT * FROM mail_setups WHERE state IN ('active','proposed') AND {sql} {NEWEST_FIRST}", args
    ).fetchall()
    for found in rows:
        if found["state"] == "active":
            revoke(c, None, None, found["id"], why=why)
        else:
            _audit(
                c, _set(c, found["id"], state="voided", result=S.dump({"why": why})), "voided", "system", {"why": why}
            )
    return len(rows)


def _flagged(c, sid, part, actor):
    """Whether admins were already told that `actor` lost the right `part` of this setup needs."""
    return bool(
        c.execute(
            "SELECT 1 FROM audit_log WHERE object=? AND json_extract(after,'$.event')=? "
            "AND json_extract(after,'$.part')=? AND json_extract(after,'$.by')=? LIMIT 1",
            ("mail_setup:" + sid, LOST_RIGHT, part, actor),
        ).fetchone()
    )


def _flag_lost_rights(c, auth):
    """Each confirmer of an active setup who no longer holds the right their part needs is said once to the admins.
    Nothing is revoked: an admin, the mailbox's person or a bot manager decides."""
    facts = MA._Facts(c)
    admins = [pid for pid in facts.people if facts.is_admin(pid)]
    for found in c.execute("SELECT * FROM mail_setups WHERE state='active'").fetchall():
        row = dict(found)
        content = _content(row)
        for part, confirm in json.loads(row["confirms"] or "{}").items():
            actor = confirm["by"]
            if holds(auth, c, content, part, actor) or _flagged(c, row["id"], part, actor):
                continue
            name = (facts.people.get(H.actor_id(actor)) or {}).get("name") or actor
            text = (
                f"{name} confirmed {content['bot']}'s mail setup on {content['mailbox']['address']} and no longer "
                f"holds the right that part needed ({who_can(c, content, part)}). It is still in force: revoke it "
                "or keep it."
            )
            for pid in admins:
                refs = {"notice": "mail_setup", "setup": row["id"]}
                H.say(c, H.TICO_ACTOR, H.human_actor(pid), text, kind="notice", refs=refs)
            _audit(c, row, LOST_RIGHT, "system", {"part": part, "by": actor})


def sweep(store, at=None):
    """Hourly: an active setup whose end date passed is revoked as expired, a proposal past its expiry voided, and a
    confirmer who lost their right said to the admins."""
    del at
    from backend.auth import Auth

    with store.transaction() as c:
        now = H.now()
        for row in c.execute(
            f"SELECT * FROM mail_setups WHERE state='active' AND ends_at IS NOT NULL AND ends_at<=? {NEWEST_FIRST}",
            (now,),
        ).fetchall():
            revoke(c, None, None, row["id"], why=EXPIRED)
        for row in c.execute("SELECT * FROM mail_setups WHERE state='proposed' AND expires_at<=?", (now,)).fetchall():
            _lapse(c, dict(row))
        auth = Auth(store)
        # Its own copy of the settings: adopting the owner and admins stored now must not move the server's credential
        # administrators ahead of the request Auth that owns them (Auth.sync_access writes the settings it holds).
        auth.settings = copy.copy(store.settings)
        auth.sync_access(c)
        _flag_lost_rights(c, auth)


# ------------------------------------------------------------------------------------------------------- view
def _held_parts(auth, c, who, content):
    return [p for p in content["parts"] if holds(auth, c, content, p, who.actor)]


def _may_read_full(auth, c, who, content, row, held=None):
    return _may_revoke(auth, c, who, content, row) or bool(_held_parts(auth, c, who, content) if held is None else held)


def _list_change(content, key):
    # Entries come from the request, independent of membership in the saved lists. Older setups have no such record.
    return {"before_hidden": True, "after": content.get("requested_lists", {}).get(key, [])}


def _policy_view(policy, content):
    return {key: _list_change(content, key) if key in S.LISTS else change for key, change in policy.items()}


def _limited_outcome(fields):
    return {
        key: [setting for setting in value if setting not in S.LISTS]
        if key in ("restored", "kept_looser", "changed_since")
        else value
        for key, value in fields.items()
    }


def _limit_view(out, content):
    out.pop("content_sha256", None)
    out["kept"].pop("waiting_sends", None)
    out["may_confirm"] = out["may_decline"] = False
    out["policy"] = _policy_view(out["policy"], content)
    out["lines"] = [
        {"setting": line["setting"], **_list_change(content, line["setting"])} if line["setting"] in S.LISTS else line
        for line in out["lines"]
    ]
    out["loosens"] = [key for key in out["loosens"] if key not in S.LISTS]
    if out.get("result") is not None:
        out["result"] = _limited_outcome(out["result"])
    if "owner_handles" in content["policy"] and not any(key != "access" for key in out["loosens"]):
        for part in out["parts"]:
            if part["part"] == "policy":
                part["who_can"] = "a person who manages " + content["bot"] + " (an admin may be needed)"
    return out


def _event_view(event, content):
    after = _limited_outcome(event["after"] or {})
    after.pop("content_sha256", None)
    after.pop("kept_sends", None)
    after["policy"] = _policy_view(after.get("policy", {}), content)
    if after.get("rule") == "forbidden":
        after["why"] = "This action requires permission on the mail setup"
    return {**event, "after": after}


def _shown_event(c, auth, who, setup, event):
    content = _content(setup)
    return event if _may_read_full(auth, c, who, content, setup) else _event_view(event, content)


def audit_event(c, auth, who, event):
    """Apply the setup's current reader rights to an event in the team audit."""
    try:
        setup = _row(c, event["object"].removeprefix("mail_setup:"))
    except Problem:
        return {**event, "after": None}
    if not _readers(auth, c, who, setup):
        return {**event, "after": None}
    return _shown_event(c, auth, who, setup, event)


def view(c, auth, row, *, who, history=False):
    """The record as `who` reads it: `may_confirm` and `may_decline` say which of the card's buttons are theirs
    (a part they hold that still waits; any part they hold)."""
    content = _content(row)
    confirms = json.loads(row["confirms"] or "{}")
    lines = []
    if content["access"]:
        lines.append({"setting": "access", **content["access"]})
    for key in content["policy"]:
        change = content["effective"].get(key) or {}
        lines.append({"setting": key, "before": change.get("before"), "after": change.get("after")})
    eff_mode = content["effective"]["mode"]
    held = _held_parts(auth, c, who, content)
    full = _may_read_full(auth, c, who, content, row, held)
    waits = row["state"] == "proposed"
    kept = _kept(c, content)
    out = {
        "id": row["id"],
        "state": row["state"],
        "bot": content["bot"],
        "mailbox": content["mailbox"]["address"],
        "mailbox_kind": content["mailbox"]["kind"],
        "content_sha256": row["content_hash"],
        "lines": lines,
        "policy": content["policy"],
        "access": content["access"],
        "loosens": content["loosens"],
        "scope": content.get("scope", [content["mailbox"]["address"]]),
        "never_stays": eff_mode["after"] == "never"
        and "mode" in content["policy"]
        and content["policy"]["mode"]["after"] != "never",
        "ends_at": content["ends_at"],
        "prepared_by": row["prepared_by"],
        "requested_by": row["requested_by"],
        "parts": [
            {"part": p, "who_can": who_can(c, content, p), "confirmed_by": (confirms.get(p) or {}).get("by")}
            for p in content["parts"]
        ],
        "may_confirm": waits and any(p not in confirms for p in held),
        "may_decline": waits and bool(held),
        "kept": kept,
        "expires_at": row["expires_at"],
        "applied_at": row["applied_at"],
        "ended_at": row["ended_at"],
        "ended_by": row["ended_by"],
        "result": json.loads(row["result"]) if row["result"] else None,
        "created_at": row["created_at"],
    }
    if not full:
        _limit_view(out, content)
    if history:
        present = None if full else lambda event: _event_view(event, content)
        events = audit_log.rows(c, obj="mail_setup:" + row["id"], limit=200, present=present)["rows"]
        out["history"] = list(reversed(events))
    return out


def _kept(c, content):
    """What a setup never touches, said on its card: waiting sends, blocked recipients, a Never above the bot."""
    box = content["mailbox"]["address"]
    waiting = c.execute(
        "SELECT count(*) FROM outbound_email WHERE mailbox=? AND state IN ('waiting_approval','pending')", (box,)
    ).fetchone()[0]
    eff = S.effective(c, box)
    return {
        "waiting_sends": waiting,
        "blocked_recipients": len(eff["blocked_recipients"]),
        "never": eff["sources"]["mode"] if eff["mode"] == "never" else None,
    }


def _bot_view(row):
    """What the bot itself reads of a setup: the settings it results in, never who prepared, asked or confirmed it."""
    content = _content(row)
    return {
        "id": row["id"],
        "state": row["state"],
        "bot": content["bot"],
        "mailbox": content["mailbox"]["address"],
        "access": (content["access"] or {}).get("after"),
        "policy": {key: change["after"] for key, change in content["policy"].items()},
        "ends_at": content["ends_at"],
    }


def _the_bot(who, row):
    return who.role == "bot" and who.actor == "bot:" + row["bot_id"] and not who.via


def shown(c, auth, who, row, *, history=False):
    """A person's view with its history when asked, the bot's own resulting settings, or None."""
    if _readers(auth, c, who, row):
        return view(c, auth, row, who=who, history=history)
    if _the_bot(who, row):
        return _bot_view(row)
    return None


def audit_page(c, auth, who, mailbox, before="", limit=audit_log.LIMIT):
    """One mailbox's setup events, newest first, for the setups `who` may read; paged and capped as
    audit_log.rows."""
    box = MA._row(c, mailbox)
    if not box:
        raise Problem("not_found", "Mailbox not found", 404)
    objects = {
        "mail_setup:" + row["id"]: row
        for row in c.execute("SELECT * FROM mail_setups WHERE mailbox_id=?", (box["id"],))
        if _readers(auth, c, who, row)
    }

    def present(event):
        return _shown_event(c, auth, who, objects[event["object"]], event)

    sql = "SELECT * FROM audit_log WHERE object IN (SELECT value FROM json_each(?))"
    args = [json.dumps(list(objects))]
    if before:
        at, _, row_id = before.partition("|")
        sql += " AND (created_at<? OR (created_at=? AND id<?))"
        args += [at, at, row_id]
    limit = max(1, min(int(limit or audit_log.LIMIT), 200))
    found = c.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    return audit_log.page(found, limit, present=present)


def may_show(c, auth, who, sid):
    """Whether `who` may put this setup's Confirm card in a message (refs.shows, backend/connect_cards.py): the setup
    exists and they read it in full (a person who may confirm or revoke it), or they are a bot that reads it (Agent Ops
    in its turn for that person). A person who only reads the bot does not hand a setup to someone else. Each reader's
    card then reads it with their own rights."""
    try:
        row = _row(c, sid)
        if _readers(auth, c, who, row):
            return True
        if who.role != "bot":
            return False
        auth.require_read(c, who, row["bot_id"])
    except Problem:
        return False
    return True


# ----------------------------------------------------------------------------------------------------- routes
router = api_routing.router()


def _receipt(deps, who, out):
    """A saved mutation answer can predate the reader's current rights."""
    if out.get("dry_run"):
        return out
    with deps.store.read() as c:
        who = deps.auth.fresh_identity(c, who)
        row = _row(c, out["id"])
        if not _readers(deps.auth, c, who, row):
            raise Problem("not_found", "Setup not found", 404)
        content = _content(row)
        if not _may_read_full(deps.auth, c, who, content, row):
            return _limit_view(out, content)
    return out


@router.post("/api/v2/bots/{bot}/mail-setups")
def prepare_route(request: Request, bot: str, body: SetupRequest, deps: Injected):
    """Prepare one setup of a bot's access to a mailbox and its sending policy: a person, or Agent Ops for one.
    Nothing changes until each part is confirmed by its person's own click."""
    who = request.state.identity
    _who_prepares(who)
    return _receipt(deps, who, deps.mutate(request, body, lambda c: prepare(c, deps.auth, who, bot, body)))


@router.get("/api/v2/bots/{bot}/mail-setups")
def list_route(request: Request, bot: str, deps: Injected, state: str = ""):
    """A bot's setups, newest first: active and proposed ones, or `state`."""
    who = request.state.identity
    with deps.store.read() as c:
        bot = _bot_id(c, bot)
        if not (who.role == "bot" and who.actor == "bot:" + bot and not who.via):
            deps.auth.require_read(c, who, bot)
        states = (state,) if state else ("active", "proposed")
        rows = c.execute(
            f"SELECT * FROM mail_setups WHERE bot_id=? AND state IN ({','.join('?' * len(states))}) "
            "ORDER BY created_at DESC LIMIT 50",
            (bot, *states),
        ).fetchall()
        setups = (shown(c, deps.auth, who, found) for found in rows)
        return {"setups": [setup for setup in setups if setup is not None]}


@router.get("/api/v2/mailboxes/{mid}/mail-setups")
def mailbox_list_route(request: Request, mid: str, deps: Injected):
    """A mailbox's active and proposed setups the reader may read, newest first: what its page shows with
    History and Revoke, a setup that only sets a bot's sending policy (no access, so no agent of the mailbox)
    included."""
    who = request.state.identity
    with deps.store.read() as c:
        box = MA.row_by_id(c, mid)
        if not box:
            raise Problem("not_found", "Mailbox not found", 404)
        rows = c.execute(
            "SELECT * FROM mail_setups WHERE mailbox_id=? AND state IN ('active','proposed') "
            "ORDER BY created_at DESC LIMIT 50",
            (box["id"],),
        ).fetchall()
        return {"setups": [view(c, deps.auth, dict(r), who=who) for r in rows if _readers(deps.auth, c, who, dict(r))]}


@router.get("/api/v2/mail-setups/{sid}")
def read_route(request: Request, sid: str, deps: Injected):
    """One setup with its history, for the people who may confirm, revoke or asked for it; its resulting settings for
    the bot itself."""
    who = request.state.identity
    with deps.store.read() as c:
        found = shown(c, deps.auth, who, _row(c, sid), history=True)
        if found is None:
            raise Problem("not_found", "Setup not found", 404)
        return found


@router.get("/api/v2/email/inboxes/{mailbox}/setup-audit")
def audit_route(request: Request, mailbox: str, deps: Injected, before: str = "", limit: int = audit_log.LIMIT):
    """One mailbox's setup events, newest first, for the setups you may read."""
    with deps.store.read() as c:
        return audit_page(c, deps.auth, request.state.identity, mailbox, before, limit)


@router.post("/api/v2/mail-setups/{sid}/confirm")
def confirm_route(request: Request, sid: str, body: Confirm, deps: Injected):
    """Confirm the parts of a setup you hold the right for, by your own click; the last confirm applies it."""
    who = request.state.identity
    out = _audited(deps, lambda: deps.mutate(request, body, lambda c: confirm(c, deps.auth, who, sid, body)))
    return _receipt(deps, who, out)


@router.post("/api/v2/mail-setups/{sid}/decline")
def decline_route(request: Request, sid: str, deps: Injected):
    who = request.state.identity
    out = _audited(deps, lambda: deps.mutate(request, Empty(), lambda c: decline(c, deps.auth, who, sid)))
    return _receipt(deps, who, out)


@router.post("/api/v2/mail-setups/{sid}/revoke")
def revoke_route(request: Request, sid: str, deps: Injected):
    """Revoke a setup as one step: what it set goes back, never looser than now; values changed since are named."""
    who = request.state.identity
    return _receipt(deps, who, deps.mutate(request, Empty(), lambda c: revoke(c, deps.auth, who, sid)))
