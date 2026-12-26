# pyright: strict
"""An owner's standing mandate for one bot's mailbox setup: signed once, then used by Agent Ops without a click a time.

A mandate names one agent (Agent Ops, the only one it can name), one bot, one mailbox, the loosest value allowed for
each setting it covers, and when it ends (at most MAX_DAYS). Drafting one changes nothing. It is signed as a setup is
confirmed (mail_setup.confirm): by the mailbox's own person (an admin for a shared inbox) and by an admin who manages
the bot, each for themselves while signed in to Tico, on the content hash their card showed. One person holding both
rights signs once. Until both parts are signed it allows nothing.

A person signs with the card's button, or by answering Tico's message that asked them (`mail_mandate_drafts`) with a
reply that is the word yes alone (`is_yes`). No model reads it. It signs in the request that posts it, with that
request's own sign-in (hubdb_messages.typed_by), in the transaction that saves the message (`wrote`): a yes that is
held, sent by a token, a bot, Slack or in the person's name, or edited into a message, signs nothing. It does nothing
else either: it starts no run and never asks for a use. Tico answers each one at once.

`use` applies a setup Agent Ops just prepared under an active mandate, or says why not. The server decides, from what
is stored, never from what the agent says:

- the run was started by a signer's own message, typed to Agent Ops in their own one-to-one chat with it while signed
  in to Tico (`note_ask`), under MESSAGE_HOURS old, unedited, and not used before (`_asked`);
- every setting the setup names is one the mandate limits, and the bot ends no looser than any limit, whether the
  setup names it or not (`_outside_limits`);
- nobody changed the bot's access or a sending rule since it was drafted, and it uses no other mailbox (`_changed`);
- every signer still holds the right they signed with, today.

Outside any of these nothing is applied or trimmed: the proposal stays, and Tico posts its Confirm card. A mandate has
one setup in force at a time: a new use undoes the one before it first, so it starts from the values that one found.

A mandate ends when it expires, a person revokes it or the setup made under it, a signer leaves or loses their right,
the bot is archived or the mailbox stops. Its setup ends with it, as any setup does: never looser than it was. Nothing
here touches a waiting send, a blocked recipient or a company Never (mail_setup keeps those).

Every event is one append-only `audit_log` row on `mail_mandate:<id>`. What is written under a mandate is recorded as
Agent Ops', under the signers' mandate with its id and hash, never as a person's confirm.
"""

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

from fastapi import Request
from pydantic import Field

from backend import api_routing, audit_log, connect_cards, threads
from backend.deps import Injected
from backend.models import Contract, Empty
from backend.store import H, Problem

from . import email_sending, mail_setup, mailbox_access

_S: Any = email_sending  # untyped modules, used with the types they have
_MS: Any = mail_setup
_MA: Any = mailbox_access
_T: Any = threads

AGENT: str = _MS.AGENT_OPS
MAX_DAYS = 90
MESSAGE_HOURS = 24
YES_HOURS = 24  # a draft is answered by a typed yes this long; its button works until it lapses
PARTS = ("access", "policy")
# Sending on its own is signed only together with every limit on how much, what and to whom.
ON_ITS_OWN_NEEDS = ("what", "to", "daily_cap", "max_outside_recipients")
# A message that carries one of these was not typed by the person in their chat with the agent.
NOT_TYPED = (
    "via",
    "assistant",
    "slack",
    "routing",
    "carried",
    "mail",
    "email",
    "request",
    "comment",
    "task",
    "automation",
    "voice",
)
ENDED_WITH_IT = "its mandate ended"
EXPIRED = "expired"
SETUP_REVOKED = "its setup was revoked"
REPLACED = "a newer setup under the same mandate replaced it"
SIGNER_LOST_RIGHT = "a person who signed it no longer holds that right"

CARD: str = connect_cards.MAIL_MANDATE
# What a message that carries a card says. It reaches notifications and search as text, so it names nothing: the card
# says it all, read with its reader's own rights (mail_setup.CARD_WORDS). The draft and the answer to a yes do name the
# bot and the mailbox: a person must know what their yes does. They go to a signer's own chat with Agent Ops only.
GIVEN_WORDS = "A mandate was given to Agent Ops. Its limits and Revoke are on the card."
USED_WORDS = "Agent Ops used a mandate you signed. What changed and Revoke are on the card."

WORDS = {
    "access": "Mailbox access",
    "mode": "Sending",
    "what": "What it may send",
    "to": "To",
    "daily_cap": "Daily cap (agent)",
    "max_outside_recipients": "Outside recipients per email",
    "none": "None",
    "read": "Read",
    "read_write": "Read and write",
    "never": "Never",
    "ask_first": "Ask first",
    "on_their_own": "On its own",
    "replies_only": "Replies only",
    "replies_and_new": "Replies and new",
    "anyone": "Anyone",
    "known_addresses": "Known addresses",
    "internal": "Inside the company",
}


# Tico's own words in a person's chat with the agent start no run of it (threads.quiet_notice).
NO_RUN = {"card": "mail_mandate"}


def _word(value: object) -> str:
    return WORDS.get(str(value), str(value))


# --------------------------------------------------------------------------------------------------- reading
def _row(c: Any, mid: str) -> dict[str, Any]:
    found = c.execute("SELECT * FROM mail_mandates WHERE id=?", (str(mid or ""),)).fetchone()
    if not found:
        raise Problem("not_found", "Mandate not found", 404)
    return dict(found)


def _content(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row["content"])


def _signs(row: dict[str, Any]) -> dict[str, dict[str, str]]:
    return json.loads(row["signs"] or "{}")


def _set(c: Any, mid: str, **values: Any) -> dict[str, Any]:
    values["updated_at"] = H.now()
    sets = ",".join(f"{key}=?" for key in values)
    c.execute(f"UPDATE mail_mandates SET {sets} WHERE id=?", (*values.values(), mid))
    return _row(c, mid)


def _audit(
    c: Any, row: dict[str, Any], event: str, actor: str, extra: dict[str, Any] | None = None, via: str | None = None
) -> None:
    content = _content(row)
    after = {
        "event": event,
        "mandate": row["id"],
        "content_sha256": row["content_hash"],
        "state": row["state"],
        "agent": content["agent"],
        "bot": content["bot"],
        "mailbox": content["mailbox"]["address"],
        "limits": content["limits"],
        "expires_at": content["expires_at"],
        "drafted_by": row["drafted_by"],
        "requested_by": row["requested_by"],
        **(extra or {}),
    }
    audit_log.write(c, actor, "mail_mandate:" + row["id"], None, after, via=via)


def _may_sign(c: Any, auth: Any, content: dict[str, Any], part: str, actor: str) -> bool:
    """Whether `actor` holds today the right a part is signed with: mail_setup's own rule. A mandate always counts as
    loosening, so its policy part is an admin's who manages the bot."""
    return bool(_MS.holds(auth, c, content, part, actor))


def under(c: Any, sid: str) -> dict[str, Any] | None:
    """The mandate a setup was applied under, as every record of it names it, or None for one a person confirmed."""
    found = c.execute(
        "SELECT m.* FROM mail_mandate_uses u JOIN mail_mandates m ON m.id=u.mandate_id WHERE u.setup_id=?", (sid,)
    ).fetchone()
    return _named(dict(found)) if found else None


def lines(c: Any, sid: str) -> list[dict[str, Any]] | None:
    """What a setup changed when it replaced another under its mandate, or None: then its own before values say it."""
    found = c.execute("SELECT lines FROM mail_mandate_uses WHERE setup_id=?", (sid,)).fetchone()
    return json.loads(found["lines"]) if found and found["lines"] else None


def _post(c: Any, card: str, people: list[str], words: str, in_reply_to: str | None = None) -> list[dict[str, Any]]:
    """Tico's message with a mandate's card, to each of `people`: theirs to read, never the agent's to run on."""
    return _MS.post_card(c, card, people, words, in_reply_to=in_reply_to, extra=NO_RUN)


def _agent_there(c: Any) -> bool:
    """Whether the agent a mandate names is still on the team."""
    return (H.bot(c, AGENT) or {}).get("state") not in (None, "archived")


def _own_chat(c: Any, conversation_id: str, person: str) -> bool:
    """Whether this is `person`'s one-to-one chat with the agent: nobody else is in it, and it is no task's."""
    room = _T.thread_row(c, conversation_id)
    if not room or room.get("task_id") or room.get("parent_id"):
        return False
    if _T.audience_of(room) not in ("personal", "participants"):
        return False
    return set(_T._dm_members(c, room)) == {person, "bot:" + AGENT}


def _place(c: Any, content: dict[str, Any]) -> str:
    return f"{H.actor_name(c, 'bot:' + content['bot'])} on {content['mailbox']['address']}"


def _day(ts: str) -> str:
    at: Any = H.parse_ts(ts)
    return f"{at.day} {at:%b %Y}"


def _named(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "content_sha256": row["content_hash"],
        "agent": row["agent"],
        "signers": {part: sign["by"] for part, sign in _signs(row).items()},
        "expires_at": row["expires_at"],
    }


# ----------------------------------------------------------------------------------------------------- draft
class Limits(Contract):
    """The loosest value allowed for each setting. A setting left out is one the mandate does not cover, except
    `mode`, which is Ask first unless signed as On its own. No other setting can be in a mandate."""

    access: str
    mode: str = "ask_first"
    what: str | None = None
    to: str | None = None
    daily_cap: int | None = Field(default=None, ge=0, le=100000)
    max_outside_recipients: int | None = Field(default=None, ge=0, le=100)


class Draft(Contract):
    agent: str = Field(min_length=1, max_length=200)
    mailbox: str = Field(min_length=3, max_length=320)
    limits: Limits
    expires_at: str = Field(min_length=1, max_length=40)


def _limits(body: Limits) -> dict[str, Any]:
    values = body.model_dump(exclude_none=True)
    if values["access"] not in _MA.GRANT_LEVELS:
        raise Problem("invalid", "access is read or read_write", 422)
    for key, allowed in _MS.ORDER.items():
        if key in values and values[key] not in allowed:
            raise Problem("invalid", "Invalid " + key, 422)
    if values["mode"] == "on_their_own" and any(key not in values for key in ON_ITS_OWN_NEEDS):
        raise Problem("invalid", "Sending on its own needs its own limits too: " + ", ".join(ON_ITS_OWN_NEEDS), 422)
    return values


def _expiry(text: str) -> str:
    parsed = H.parse_ts(text)
    if parsed is None or parsed.tzinfo is None:
        raise Problem("invalid", "expires_at is a date and time with its zone, e.g. 2027-01-31T00:00:00Z", 422)
    at = str(H.shift(text))
    if at <= H.now():
        raise Problem("invalid", "The end date has passed", 422)
    if at > H.shift(H.now(), days=MAX_DAYS):
        raise Problem("invalid", f"A mandate lasts at most {MAX_DAYS} days", 422)
    return at


def _active(c: Any, bot: str, mailbox_id: str) -> bool:
    return bool(
        c.execute(
            "SELECT 1 FROM mail_mandates WHERE bot_id=? AND mailbox_id=? AND state='active'", (bot, mailbox_id)
        ).fetchone()
    )


ALREADY = "This agent already has a mandate on this mailbox; a person revokes it first"


def draft(c: Any, auth: Any, who: Any, bot: str, body: Draft) -> dict[str, Any]:
    """Save a mandate for its owner to sign, and post its card to each person who signs it. It allows nothing yet."""
    drafter, requester = _MS._who_prepares(who)
    if not _MS.signed_in(who) and who.via != "botops":
        raise Problem("forbidden", "Only a person signed in to Tico, or Agent Ops asked by one, drafts a mandate", 403)
    if not _agent_there(c):
        raise Problem("no_agent", "Agent Ops is not on this team, so there is nobody to give a mandate to", 409)
    bot = _MS._bot_id(c, bot)
    if (H.resolve_bot(c, body.agent) or {}).get("id") != AGENT:
        raise Problem("agent", "Agent Ops is the only agent a mandate can name", 422)
    if bot == AGENT:
        raise Problem("self_grant", "A mandate never covers the agent it names", 403)
    requester_who = _MS._person(auth, c, requester)
    if requester_who is None:
        raise Problem("forbidden", "Only a person on the team asks for a mandate", 403)
    auth.require_read(c, requester_who, bot)
    box = _MS._mailbox(c, body.mailbox)
    limits, expires_at = _limits(body.limits), _expiry(body.expires_at)
    if _MS._scope(c, bot, box["address"]) != [box["address"]]:
        raise Problem("other_mailbox", "This agent uses another mailbox, so each setup asks its owner", 409)
    if _active(c, bot, box["id"]):
        raise Problem("active", ALREADY, 409)
    content = {
        "agent": AGENT,
        "bot": bot,
        "mailbox": {
            "id": box["id"],
            "address": box["address"],
            "kind": box["kind"],
            "person_id": box.get("person_id"),
        },
        "limits": limits,
        "expires_at": expires_at,
        "drafted_by": drafter,
        "requested_by": requester,
        "loosens": sorted(limits),
        "parts": list(PARTS),
    }
    now = H.now()
    # A new draft for the same bot and mailbox replaces one still waiting.
    for old in c.execute(
        "SELECT * FROM mail_mandates WHERE bot_id=? AND mailbox_id=? AND state='draft'", (bot, box["id"])
    ).fetchall():
        _void(c, dict(old), "replaced", drafter)
    mid = H.new_id()
    text = _S.dump(content)
    c.execute(
        "INSERT INTO mail_mandates(id, agent, bot_id, mailbox_id, state, content, content_hash, drafted_by, "
        "requested_by, baseline, draft_expires_at, expires_at, created_at, updated_at) "
        "VALUES(?,?,?,?,'draft',?,?,?,?,?,?,?,?,?)",
        (
            mid,
            AGENT,
            bot,
            box["id"],
            text,
            _sha(text),
            drafter,
            requester,
            _S.dump(_standing(c, content)),
            H.shift(now, days=_MS.PROPOSAL_DAYS),
            expires_at,
            now,
            now,
        ),
    )
    row = _row(c, mid)
    _audit(c, row, "drafted", drafter, via="botops" if drafter != requester else None)
    words = (
        f"Reply yes to this message to let Agent Ops set up {_place(c, content)} within these limits until "
        f"{_day(expires_at)}.\n\nThe card shows the limits, and its button signs too. It allows nothing until it is signed."
    )
    for asked in _post(c, CARD + mid, _MS._to_ask(auth, c, content, PARTS), words):
        c.execute(
            "INSERT INTO mail_mandate_drafts(message_id, mandate_id, person, content_hash, sent_at) VALUES(?,?,?,?,?)",
            (asked["id"], mid, asked["recipient_id"], row["content_hash"], asked["created_at"]),
        )
    return view(c, auth, row, who)


# ------------------------------------------------------------------------------------------------ sign, decline
class Sign(Contract):
    content_sha256: str = Field(min_length=64, max_length=64)


class Refused(Problem):
    """A refused sign, decline or revoke: the route records it once the write is undone."""

    def __init__(self, row: dict[str, Any], who: Any, code: str, detail: str, status: int = 403):
        super().__init__(code, detail, status)
        self.mid, self.actor, self.via = row["id"], str(who.actor), who.via or None


def _void(c: Any, row: dict[str, Any], why: str, actor: str = "system") -> None:
    row = _set(c, row["id"], state="voided", ended_at=H.now(), ended_by=actor, result=_S.dump({"why": why}))
    _audit(c, row, "voided", actor, {"why": why})


def _deciding(row: dict[str, Any], who: Any, what: str) -> None:
    if not _MS.signed_in(who):
        raise Refused(
            row,
            who,
            "own_click",
            f"Only a person signed in to Tico {what} a mandate, for themselves: not an agent, Agent Ops, the Assistant, "
            "a token or Tico support",
        )


def _drafted(row: dict[str, Any], who: Any) -> None:
    if row["state"] != "draft":
        now = {"active": "already signed", "voided": "replaced or out of date"}.get(row["state"], row["state"])
        raise Refused(row, who, "not_open", "This mandate is " + now, 409)
    if min(row["draft_expires_at"], row["expires_at"]) <= H.now():
        raise Refused(row, who, "voided", "This mandate was not signed in time; Agent Ops drafts it again", 409)


def sign(
    c: Any, auth: Any, who: Any, mid: str, body: Sign, *, how: str = "click", said: dict[str, str] | None = None
) -> dict[str, Any]:
    """The person's own click, or typed yes (`how` "yes", `said` its draft and reply), signs every part they hold the
    right for. The last part makes the mandate active."""
    said = said or {}
    row = _row(c, mid)
    _deciding(row, who, "signs")
    _drafted(row, who)
    if body.content_sha256 != row["content_hash"]:
        raise Refused(row, who, "changed", "This mandate is not the one you were shown", 409)
    who = auth.fresh_identity(c, who)
    if not _agent_there(c):
        raise Refused(row, who, "no_agent", "Agent Ops is no longer on this team", 409)
    changed = _changed(c, row)
    if changed:
        why = f"{changed[0].upper()}{changed[1:]} since it was drafted; Agent Ops drafts it again"
        raise Refused(row, who, "changed", why, 409)
    content, signs = _content(row), _signs(row)
    mine = [part for part in PARTS if part not in signs and _may_sign(c, auth, content, part, who.actor)]
    if not mine:
        left = " and ".join(_MS.who_can(c, content, part) for part in PARTS if part not in signs)
        raise Refused(row, who, "forbidden", "Only " + left + " may sign this mandate")
    off = _checks_off(c, content)
    if off:
        raise Refused(row, who, "checks_off", off[0].upper() + off[1:], 409)
    now = H.now()
    for part in mine:
        signs[part] = {"by": who.actor, "at": now, "how": how, "content_sha256": row["content_hash"], **said}
    row = _set(c, mid, signs=_S.dump(signs))
    _audit(c, row, "signed", who.actor, {"parts": mine, "how": how, **said})
    if len(signs) == len(PARTS):
        if _active(c, content["bot"], content["mailbox"]["id"]):
            raise Refused(row, who, "active", ALREADY, 409)
        if not _signed_by_holders(c, auth, row):
            raise Refused(row, who, "forbidden", SIGNER_LOST_RIGHT[0].upper() + SIGNER_LOST_RIGHT[1:], 409)
        row = _set(c, mid, state="active", signed_at=now)
        _audit(c, row, "active", "system", {"signs": signs})
        _tell(c, row, but=who.actor if said else "")
    return view(c, auth, row, who)


def _signed_by_holders(c: Any, auth: Any, row: dict[str, Any]) -> bool:
    """Whether each part is signed, on this exact content, by a person who holds its right today."""
    content, signs = _content(row), _signs(row)
    sha = _sha(row["content"])
    return sha == row["content_hash"] and all(
        part in signs and signs[part]["content_sha256"] == sha and _may_sign(c, auth, content, part, signs[part]["by"])
        for part in PARTS
    )


def _signers(row: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(sign["by"] for sign in _signs(row).values()))


def _tell(c: Any, row: dict[str, Any], but: str = "") -> None:
    """Every admin and the mailbox's person hear that a mandate is in force, `but` whoever's yes is answered on its own."""
    content = _content(row)
    facts = _MA._Facts(c)
    people = {pid for pid in facts.people if facts.is_admin(pid)} | {content["mailbox"]["person_id"]} - {None}
    told = [str(H.human_actor(pid)) for pid in sorted(people)]
    _post(c, CARD + row["id"], [actor for actor in told if actor != but], GIVEN_WORDS)


def decline(c: Any, auth: Any, who: Any, mid: str) -> dict[str, Any]:
    row = _row(c, mid)
    _deciding(row, who, "declines")
    _drafted(row, who)
    if not any(_may_sign(c, auth, _content(row), part, who.actor) for part in PARTS):
        raise Refused(row, who, "forbidden", "Only a person who may sign it declines it")
    row = _set(c, mid, state="declined", ended_at=H.now(), ended_by=who.actor)
    _audit(c, row, "declined", who.actor)
    return view(c, auth, row, who)


# ------------------------------------------------------------------------------------------------- the typed yes
NOT_TYPED_BY_YOU = "A yes signs only when you send it yourself, signed in to Tico"
LOST = {
    "held": "A company rule held your reply. It signs nothing, now or when it is let through",
    "deleted": "The message you answered was deleted; Agent Ops drafts the mandate again",
    "not_yours": "Tico asked another person with that message",
    "other_chat": "A yes signs only in your own chat with Agent Ops, where Tico asked you",
}


def is_yes(text: object) -> bool:
    """The word yes alone, in any case, with the spaces around it and one full stop after it ignored."""
    return str(text or "").strip().removesuffix(".").casefold() == "yes"


def reply_to(c: Any, message_id: str, text: str) -> dict[str, Any] | None:
    """The draft a message with `text` answers, and whether it says yes; None when it answers no draft Tico recorded."""
    found = c.execute("SELECT * FROM mail_mandate_drafts WHERE message_id=?", (str(message_id or ""),)).fetchone()
    return {"draft": dict(found), "yes": is_yes(text)} if found else None


def wrote(c: Any, typed: dict[str, Any] | None, message: dict[str, Any], answers: dict[str, Any] | None) -> None:
    """A message was just written, in the transaction that saves it. A yes to a draft is signed or refused here; no
    answer to a draft ever asks for a use."""
    if not answers:
        if typed:
            note_ask(c, typed, message)
        return
    draft, actor = answers["draft"], message["sender_id"]
    row = _row(c, draft["mandate_id"])
    if not answers["yes"]:
        # A question to Agent Ops about the draft goes to it as any message does; it signs nothing either way.
        if H.is_human(actor) and row["state"] == "draft":
            _no(c, row, draft, message, _via(typed), "not_yes", "Only a reply that is the word yes alone signs it")
        return
    c.execute("SAVEPOINT mail_mandate_yes")
    try:
        done = _sign_by_reply(c, typed, message, draft, row)
    except Problem as refused:
        c.execute("ROLLBACK TO mail_mandate_yes")
        _no(c, row, draft, message, _via(typed), refused.code, refused.detail)
        return
    finally:
        c.execute("RELEASE mail_mandate_yes")
    content = _content(done)
    left = [_MS.who_can(c, content, part) for part in PARTS if part not in _signs(done)]
    if left:
        words = f"Your part is signed. It allows nothing until {' and '.join(left)} signs too."
    else:
        words = (
            f"Signed. Agent Ops can set up {_place(c, content)} within these limits until {_day(done['expires_at'])}. "
            "The card shows them, with Revoke."
        )
    _post(c, CARD + done["id"], [actor], words, in_reply_to=message["id"])


def _sign_by_reply(
    c: Any, typed: dict[str, Any] | None, message: dict[str, Any], draft: dict[str, Any], row: dict[str, Any]
) -> dict[str, Any]:
    """Sign with this reply, or raise why not. Returns the mandate as it stands after."""
    if not typed or not _MS.signed_in(typed["who"]):
        raise Problem("own_reply", NOT_TYPED_BY_YOU, 403)
    who, refs = typed["who"], message.get("refs") or {}
    if who.actor != draft["person"]:
        raise Problem("not_yours", LOST["not_yours"], 403)
    if typed["attached"] or message["kind"] != "say" or any(refs.get(key) for key in NOT_TYPED):
        raise Problem("not_yes", "Only a typed reply that is the word yes alone, with nothing attached, signs it", 422)
    asked = H.message(c, draft["message_id"]) or {}
    if not asked:
        raise Problem("deleted", LOST["deleted"], 409)
    if message["conversation_id"] != asked["conversation_id"] or not _own_chat(c, asked["conversation_id"], who.actor):
        raise Problem("other_chat", LOST["other_chat"], 409)
    if draft["sent_at"] <= H.shift(H.now(), hours=-YES_HOURS):
        raise Problem(
            "too_old", f"That message is over {YES_HOURS} hours old; use its button, or ask for a new one", 409
        )
    said = {"draft": draft["message_id"], "reply": message["id"]}
    sign(c, typed["auth"], who, row["id"], Sign(content_sha256=draft["content_hash"]), how="yes", said=said)
    return _row(c, row["id"])


def _via(typed: dict[str, Any] | None) -> str | None:
    return (typed["who"].via if typed else None) or H.VIA.get() or ("token" if H.BY_TOKEN.get() else None)


def _no(
    c: Any, row: dict[str, Any], draft: dict[str, Any], message: dict[str, Any], via: str | None, rule: str, why: str
) -> None:
    """A reply to a draft signed nothing: one audit row, and Tico's line to the person it was sent as."""
    actor = message["sender_id"]
    detail = {"why": why, "rule": rule, "how": "yes", "draft": draft["message_id"], "reply": message.get("id")}
    _audit(c, row, "refused", actor, detail, via=via)
    if not H.is_human(actor):
        return
    asked = H.message(c, draft["message_id"]) or {}
    room = asked.get("conversation_id") if actor == draft["person"] else None
    if room and not _own_chat(c, room, actor):
        room = None
    here = message["id"] if room and message.get("conversation_id") == room else None
    H.say(
        c,
        H.TICO_ACTOR,
        actor,
        f"Not signed. {why}.",
        conversation_id=room,
        kind="notice",
        refs=NO_RUN,
        in_reply_to=here,
    )


def yes_lost(c: Any, who: Any, message_id: str, text: str, held: bool) -> None:
    """A yes to a draft whose message was not written: a company rule `held` it, or the route refused the reply."""
    answers = reply_to(c, message_id, text)
    if answers and answers["yes"]:
        draft = answers["draft"]
        here = "other_chat" if H.message(c, draft["message_id"]) else "deleted"
        refused = here if who.actor == draft["person"] else "not_yours"
        why = "held" if held else refused
        _no(c, _row(c, draft["mandate_id"]), draft, {"sender_id": who.actor}, who.via or None, why, LOST[why])


def edited(c: Any, message: dict[str, Any]) -> None:
    """An edit made a message say yes to a draft: it signs nothing. What a yes signed stays signed whatever its edit."""
    answers = reply_to(c, message["in_reply_to"], message["body"])
    if not answers or not answers["yes"]:
        return
    row = _row(c, answers["draft"]["mandate_id"])
    if row["state"] == "draft" and message["id"] not in {sign.get("reply") for sign in _signs(row).values()}:
        _no(
            c, row, answers["draft"], message, _via(None), "edited", "An edited message signs nothing; send a new reply"
        )


# ------------------------------------------------------------------------------------------------------- use
def _standing(c: Any, content: dict[str, Any]) -> dict[str, Any]:
    """What stands at the draft: the last recorded write of the bot's access and own rules (mail_values), and the
    company's and the inbox's rules above them. New blocked recipients and owner handles only tighten, so they are
    left out."""
    seq = c.execute("SELECT coalesce(max(seq),0) FROM mail_value_writes").fetchone()[0]
    return {"seq": seq, "above": _above(c, content)}


def _above(c: Any, content: dict[str, Any]) -> dict[str, dict[str, Any]]:
    keys = [key for key in _S.DEFAULTS if key not in _S.LISTS]
    scopes = {"company": "company", "inbox": "inbox:" + content["mailbox"]["address"]}
    rules = {name: _S.saved(c, scope) for name, scope in scopes.items()}
    return {name: {key: saved[key] for key in keys if key in saved} for name, saved in rules.items()}


def _changed(c: Any, row: dict[str, Any]) -> str:
    """What changed under the mandate since it was drafted, by anything but its own setups, or ''."""
    content, stood = _content(row), json.loads(row["baseline"])
    if _MS._scope(c, content["bot"], content["mailbox"]["address"]) != [content["mailbox"]["address"]]:
        return "the mailboxes the agent uses were changed"
    written = c.execute(
        "SELECT key FROM mail_value_writes WHERE bot_id=? AND seq>? AND key NOT IN (SELECT value FROM json_each(?)) "
        "AND (setup_id IS NULL OR setup_id NOT IN (SELECT setup_id FROM mail_mandate_uses WHERE mandate_id=?)) "
        "ORDER BY seq LIMIT 1",
        (content["bot"], stood["seq"], json.dumps(_S.LISTS), row["id"]),
    ).fetchone()
    if written:
        return f"{_word(written['key'])} was changed"
    if _above(c, content) != stood["above"]:
        return "the company's or the inbox's sending rules were changed"
    return ""


def _sha(text: object) -> str:
    return hashlib.sha256(str(text).encode()).hexdigest()


def note_ask(c: Any, typed: dict[str, Any], message: dict[str, Any]) -> None:
    """A person just typed a message (hubdb_messages.typed_by). Note it when a signer of an active mandate sent it to the
    agent it names, signed in to Tico: the stored message alone does not say whether a session or a token sent it."""
    who = typed["who"]
    if message.get("recipient_id") != "bot:" + AGENT or message.get("sender_id") != who.actor or not _MS.signed_in(who):
        return
    if typed["attached"]:
        return  # the note's hash covers its words only
    refs: dict[str, Any] = message.get("refs") or {}
    if message.get("kind") not in ("say", "answer") or any(refs.get(key) for key in NOT_TYPED):
        return
    if not _own_chat(c, message["conversation_id"], who.actor):
        return
    rows = c.execute("SELECT * FROM mail_mandates WHERE state='active'").fetchall()
    if any(who.actor in _signers(dict(row)) for row in rows):
        c.execute(
            "INSERT OR IGNORE INTO mail_mandate_asks(message_id, person, body_sha256, sent_at) VALUES(?,?,?,?)",
            (message["id"], who.actor, _sha(message["body"]), message["created_at"]),
        )


def _asked(c: Any, who: Any, row: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """(message, why not): the message that started this run, when a signer typed it to the agent (`note_ask`)."""
    signers = {sign["by"] for sign in _signs(row).values()}
    if who.via != "botops" or who.task_actor != "bot:" + row["agent"] or not who.attempt_id:
        return {}, "Agent Ops was not asked by a person who signed the mandate"
    found = c.execute(
        "SELECT k.* FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN mail_mandate_asks k ON k.message_id=j.message_id "
        "WHERE a.id=? AND a.bot_id=?",
        (who.attempt_id, row["agent"]),
    ).fetchone()
    msg: dict[str, Any] = (H.message(c, found["message_id"]) if found else None) or {}
    if not msg or found["person"] not in signers or found["person"] != who.actor or found["sent_at"] < row["signed_at"]:
        return {}, "it was not asked for by a message a signer typed in their own chat with Agent Ops since signing"
    changed = msg.get("edited_at") or msg.get("deleted_at") or msg.get("superseded_at")
    if changed or _sha(msg["body"]) != found["body_sha256"]:
        return {}, "the message that asked for it was edited or deleted"
    if found["sent_at"] <= H.shift(H.now(), hours=-MESSAGE_HOURS):
        return {}, f"the message that asked for it is over {MESSAGE_HOURS} hours old"
    if c.execute("SELECT 1 FROM mail_mandate_uses WHERE message_id=?", (msg["id"],)).fetchone():
        return {}, "the message that asked for it was already used"
    return msg, ""


# As the settings pages call them.
CHECKS = {
    "second_review": "Second review",
    "ask_legal_money": "Ask on legal or money",
    "ask_attachments": "Ask before attachments",
    "ask_lint": "Ask when a check flags it",
}


def _checks_off(c: Any, content: dict[str, Any]) -> str:
    """Sending on its own needs every safety check on, for this agent on this mailbox and on sends from no inbox, which
    its own rule also reaches: why not, naming the ones that are off, or ''."""
    if content["limits"]["mode"] != "on_their_own":
        return ""
    found = [_MS._effective(c, box, content["bot"]) for box in (content["mailbox"]["address"], "")]
    off = [word for key, word in CHECKS.items() if not all(values[key] for values in found)]
    return "sending on its own needs these checks on: " + ", ".join(off) if off else ""


def _outside_limits(c: Any, row: dict[str, Any], setup: dict[str, Any]) -> str:
    """The first way a prepared setup goes past the mandate's limits, or ''."""
    content, limits = _content(row), _content(row)["limits"]
    if setup["ends_at"] and setup["ends_at"] > content["expires_at"]:
        return "it ends after the mandate does"
    off = _checks_off(c, content)
    if off:
        return off
    for key in setup["policy"]:
        if key not in limits:
            return f"the mandate does not cover {_word(key)}"
    bot, address = content["bot"], content["mailbox"]["address"]
    # What the bot ends with: its own layer as saved, then as it applies on the mailbox and on sends from no inbox. The
    # saved value counts too, as a Never above it hides a looser one only until that Never is lifted.
    layer = {**_MS._layer(c, bot), **{key: change["after"] for key, change in setup["policy"].items()}}
    access = (setup["access"] or {}).get("after") or _MS._access_level(c, content["mailbox"]["id"], bot)
    ends = [layer, *(_MS._effective(c, box, bot, layer) for box in (address, ""))]
    for key, limit in limits.items():
        found = [access] if key == "access" else [values[key] for values in ends if key in values]
        if any(_MS.looser(key, limit, value) for value in found):
            return f"{_word(key)} would end looser than {_word(limit)}"
    return ""


def _why_not(c: Any, who: Any, row: dict[str, Any], setup: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """(message, why not) for a prepared setup under this mandate, which `use` ended first if it no longer stands."""
    if row["state"] != "active":
        return {}, "the mandate is " + ("not signed yet" if row["state"] == "draft" else row["state"])
    content = _content(row)
    if setup["bot"] != content["bot"] or setup["mailbox"]["id"] != content["mailbox"]["id"]:
        return {}, "the mandate is for another agent or mailbox"
    msg, why = _asked(c, who, row)
    if not why:
        why = _changed(c, row)
        why = why and why + " since the mandate was drafted"
    return msg, why or _outside_limits(c, row, setup)


def use(c: Any, auth: Any, who: Any, mid: str, bot: str, body: Any) -> dict[str, Any]:
    """Prepare the setup Agent Ops asks for (`body`), apply it under this mandate, and tell its signers. When it is
    outside the mandate nothing is applied and Tico posts its Confirm card. Returns the setup's view, with `mandate_refused`."""
    found = c.execute("SELECT * FROM mail_mandates WHERE id=?", (mid,)).fetchone()
    if found and found["state"] == "active":
        # Ended before anything is prepared: that undoes its own setup, and a card of the values before would be stale.
        lapsed = _lapsed(c, auth, dict(found))
        found = end(c, dict(found), lapsed) if lapsed else found
    sid = str(_MS.prepare(c, auth, who, bot, body, post=False)["id"])
    who = auth.fresh_identity(c, who)
    setup = _MS._row(c, sid)
    prepared = _MS._content(setup)
    msg: dict[str, Any] = {}
    why = "there is no such mandate"
    if found:
        msg, why = _why_not(c, who, dict(found), prepared)
    if not why:
        sid, why = _apply(c, auth, who, _row(c, mid), setup, msg, body)
    if not why:
        return _MS.view(c, auth, _MS._row(c, sid), who=who)
    if found:
        _audit(c, _row(c, mid), "not_used", "bot:" + AGENT, {"setup": sid, "why": why}, via=who.via or None)
    _MS._reconcile_cards(auth, c, setup, prepared)
    return {**_MS.view(c, auth, setup, who=who), "mandate_refused": why}


def _applies(c: Any, content: dict[str, Any]) -> dict[str, Any]:
    """The bot's access to the mailbox and its sending rules there, as they apply now."""
    box = content["mailbox"]
    return {
        **_MS._effective(c, box["address"], content["bot"]),
        "access": _MS._access_level(c, box["id"], content["bot"]),
    }


def _settings(content: dict[str, Any]) -> set[str]:
    return {*content["policy"], *(("access",) if content["access"] else ())}


def _apply(
    c: Any, auth: Any, who: Any, row: dict[str, Any], setup: dict[str, Any], msg: dict[str, Any], body: Any
) -> tuple[str, str]:
    """Write the setup, its use and its notice as one step: any that fails undoes them all. A setup still in force under
    the mandate is undone first, and this one prepared again on the values that one found. Returns (its id, why not)."""
    first = str(setup["id"])
    replaced = _live_setups(c, row)
    before = _applies(c, _content(row))
    was_set = {key for old in replaced for key in _settings(_MS._content(_MS._row(c, old)))}
    c.execute("SAVEPOINT mail_mandate_use")
    try:
        if replaced:
            for old in replaced:
                _MS.revoke(c, None, None, old, why=REPLACED)
            try:
                setup = _MS._row(c, _MS.prepare(c, auth, who, row["bot_id"], body, post=False)["id"])
                why = _outside_limits(c, row, _MS._content(setup))
            except Problem as refused:
                why = refused.detail
            if why:
                c.execute("ROLLBACK TO mail_mandate_use")
                return first, why
        sid = str(setup["id"])
        c.execute(
            "INSERT INTO mail_mandate_uses(setup_id, mandate_id, message_id, message_sha256, asked_by, used_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                sid,
                row["id"],
                msg["id"],
                _sha(msg["body"]),
                msg["sender_id"],
                H.now(),
            ),
        )
        done = _MS._apply(c, auth, setup, under=_named(row))
        if done["state"] != "active":
            c.execute("ROLLBACK TO mail_mandate_use")
            return first, str(json.loads(done["result"])["why"])
        if replaced:
            # Every setting this one sets, and any the one before it set that is another now.
            after, sets = _applies(c, _content(row)), _settings(_MS._content(setup))
            said = [
                {"setting": key, "before": before[key], "after": after[key]}
                for key in sorted(sets | was_set, key=lambda key: (key != "access", key))
                if key in sets or before[key] != after[key]
            ]
            c.execute("UPDATE mail_mandate_uses SET lines=? WHERE setup_id=?", (_S.dump(said), sid))
        used = {"setup": sid, "asked_by": msg["sender_id"], "message": msg["id"]}
        _audit(c, row, "used", "bot:" + row["agent"], {**used, **({"replaced": replaced} if replaced else {})})
        _notice(c, row, done)
    finally:
        c.execute("RELEASE mail_mandate_use")
    return sid, ""


def _notice(c: Any, row: dict[str, Any], setup: dict[str, Any]) -> None:
    """One notice to each signer, whose card shows every setting before and after, with Revoke. Not caught: a setup
    whose signers cannot be told is not made."""
    _MS.post_card(c, connect_cards.MAIL_SETUP + setup["id"], _signers(row), USED_WORDS)


# ------------------------------------------------------------------------------------------------------- end
def _live_setups(c: Any, row: dict[str, Any]) -> list[str]:
    return [
        str(found["id"])
        for found in c.execute(
            "SELECT s.id FROM mail_mandate_uses u JOIN mail_setups s ON s.id=u.setup_id "
            "WHERE u.mandate_id=? AND s.state='active'",
            (row["id"],),
        )
    ]


def _lapsed(c: Any, auth: Any, row: dict[str, Any]) -> str:
    """Why an active mandate no longer stands, or ''."""
    if row["expires_at"] <= H.now():
        return EXPIRED
    if not _agent_there(c):
        return _MS.BOT_ARCHIVED
    return "" if _signed_by_holders(c, auth, row) else SIGNER_LOST_RIGHT


def end(c: Any, row: dict[str, Any], why: str, actor: str = "system", via: str | None = None) -> dict[str, Any]:
    """End an active mandate, then the setup made under it, in the caller's transaction."""
    state = "expired" if why == EXPIRED else "revoked"
    result = _S.dump({"why": why} if why else {})
    row = _set(c, row["id"], state=state, ended_at=H.now(), ended_by=actor, result=result)
    _audit(c, row, state, actor, {"why": why} if why else None, via=via)
    for sid in _live_setups(c, row):
        _MS.revoke(c, None, None, sid, why=ENDED_WITH_IT)
    return row


def _may_revoke(c: Any, auth: Any, who: Any, row: dict[str, Any]) -> bool:
    signer = who.actor in {sign["by"] for sign in _signs(row).values()}
    return signer or bool(_MS._may_revoke(auth, c, who, _content(row)))


def revoke(c: Any, auth: Any, who: Any, mid: str) -> dict[str, Any]:
    """A person's own click ends the mandate and the setup made under it."""
    row = _row(c, mid)
    _deciding(row, who, "revokes")
    if not _may_revoke(c, auth, who, row):
        raise Refused(
            row,
            who,
            "forbidden",
            "Only a person who signed it, the mailbox's person, a manager of the agent or an admin may",
        )
    if row["state"] != "active":
        raise Refused(row, who, "not_active", "This mandate is " + row["state"], 409)
    return view(c, auth, end(c, row, "", who.actor), who)


def setup_ended(c: Any, sid: str, why: str, actor: str, via: str | None = None) -> None:
    """A setup ended (mail_setup.revoke). A mandate outlives only a setup that reached its own end date or that a newer
    use replaced: any other end is a person taking it back, or what it was given for going away."""
    found = c.execute(
        "SELECT m.* FROM mail_mandate_uses u JOIN mail_mandates m ON m.id=u.mandate_id "
        "WHERE u.setup_id=? AND m.state='active'",
        (sid,),
    ).fetchone()
    if found and why not in (_MS.EXPIRED, REPLACED):
        end(c, dict(found), why or SETUP_REVOKED, actor, via)


def end_for(c: Any, why: str, *, bot: str = "", mailbox_id: str = "", person_id: str = "") -> None:
    """What a mandate was given for went away (mail_setup.end_for): the bot or the agent it names was archived, the
    mailbox stopped, or its person or a signer left."""
    actor = str(H.human_actor(person_id)) if person_id else ""
    for found in c.execute("SELECT * FROM mail_mandates WHERE state IN ('draft','active')").fetchall():
        row = dict(found)
        gone = (
            (bot and bot in (row["bot_id"], row["agent"]))
            or (mailbox_id and mailbox_id == row["mailbox_id"])
            or (
                person_id
                and (
                    _content(row)["mailbox"]["person_id"] == person_id
                    or actor in {sign["by"] for sign in _signs(row).values()}
                )
            )
        )
        if gone and row["state"] == "active":
            end(c, row, why)
        elif gone:
            _void(c, row, why)


def sweep(c: Any, auth: Any) -> None:
    """Hourly (mail_setup.sweep): end each mandate that expired or whose signer lost their right, void a draft nobody
    signed in time."""
    for found in c.execute("SELECT * FROM mail_mandates WHERE state='active'").fetchall():
        why = _lapsed(c, auth, dict(found))
        if why:
            end(c, dict(found), why)
    now = H.now()
    for found in c.execute(
        "SELECT * FROM mail_mandates WHERE state='draft' AND min(draft_expires_at, expires_at)<=?", (now,)
    ).fetchall():
        _void(c, dict(found), "not signed in time")
    c.execute("DELETE FROM mail_mandate_asks WHERE sent_at<=?", (H.shift(now, hours=-MESSAGE_HOURS),))


# ------------------------------------------------------------------------------------------------------ view
USES_SHOWN = 20


def view(c: Any, auth: Any, row: dict[str, Any], who: Any, *, history: bool = False) -> dict[str, Any]:
    content, signs = _content(row), _signs(row)
    uses = c.execute(
        "SELECT u.setup_id AS setup, u.used_at AS at, u.asked_by, s.state FROM mail_mandate_uses u "
        "JOIN mail_setups s ON s.id=u.setup_id WHERE u.mandate_id=? ORDER BY u.used_at DESC LIMIT ?",
        (row["id"], USES_SHOWN),
    ).fetchall()
    total = c.execute("SELECT count(*) FROM mail_mandate_uses WHERE mandate_id=?", (row["id"],)).fetchone()[0]
    held = [part for part in PARTS if _may_sign(c, auth, content, part, who.actor)] if row["state"] == "draft" else []
    out: dict[str, Any] = {
        "id": row["id"],
        "state": row["state"],
        "agent": content["agent"],
        "bot": content["bot"],
        "mailbox": content["mailbox"]["address"],
        "content_sha256": row["content_hash"],
        "limits": [{"setting": key, "limit": content["limits"][key]} for key in _ordered(content["limits"])],
        "expires_at": content["expires_at"],
        "draft_expires_at": row["draft_expires_at"],
        "drafted_by": content["drafted_by"],
        "requested_by": content["requested_by"],
        "parts": [
            {
                "part": part,
                "who_can": _MS.who_can(c, content, part),
                "signed_by": (signs.get(part) or {}).get("by"),
                "signed_at": (signs.get(part) or {}).get("at"),
                "how": (signs.get(part) or {}).get("how"),
            }
            for part in PARTS
        ],
        "may_sign": any(part not in signs for part in held),
        "may_decline": bool(held),
        "may_revoke": row["state"] == "active" and _may_revoke(c, auth, who, row),
        "uses": [dict(found) for found in uses],
        "uses_total": total,
        "signed_at": row["signed_at"],
        "ended_at": row["ended_at"],
        "ended_by": row["ended_by"],
        "result": json.loads(row["result"]) if row["result"] else None,
        "created_at": row["created_at"],
    }
    if history:
        out["history"] = list(reversed(audit_log.rows(c, obj="mail_mandate:" + row["id"], limit=200)["rows"]))
    return out


def _ordered(limits: dict[str, Any]) -> list[str]:
    return [key for key in Limits.model_fields if key in limits]


def _reads(c: Any, auth: Any, who: Any, row: dict[str, Any]) -> bool:
    """Who reads a mandate: whoever may sign or revoke it and whoever asked for it, signed in to Tico or through Agent
    Ops, and the agent it names."""
    if who.role == "bot":
        return who.actor == "bot:" + row["agent"]
    if not (_MS.signed_in(who) or (who.via == "botops" and str(who.actor).startswith("human:"))):
        return False
    return who.actor == row["requested_by"] or _may_revoke(c, auth, who, row)


# ----------------------------------------------------------------------------------------------------- routes
router = api_routing.router()


def _recorded(deps: Injected, call: Callable[[], Any]) -> Any:
    """Run a decision; a refused one keeps its own audit row although its write was undone."""
    try:
        return call()
    except Refused as refused:
        with deps.store.transaction() as c:
            why = {"why": refused.detail, "rule": refused.code}
            _audit(c, _row(c, refused.mid), "refused", refused.actor, why, via=refused.via)
        raise


# The routes that decide a mandate, whose refusals are each recorded.
DECIDES = re.compile(r"/api/v2/mail-mandates/([^/]+)/(?:sign|decline|revoke)/?")


def turned_away(store: Any, who: Any, path: str, problem: Problem) -> None:
    """The request guard refused this caller's request before any route ran: a try at a mandate is recorded, as
    `_recorded` does for one that reached its route."""
    asked = DECIDES.fullmatch(path)
    if not asked:
        return
    with store.read() as c:  # an unknown id takes no write lock
        found = c.execute("SELECT 1 FROM mail_mandates WHERE id=?", (asked[1],)).fetchone()
    if found:
        with store.transaction() as c:
            why = {"why": problem.detail, "rule": problem.code}
            _audit(c, _row(c, asked[1]), "refused", str(who.actor), why, via=who.via or None)


def _listed(c: Any, auth: Any, who: Any, column: str, value: str) -> dict[str, Any]:
    rows = c.execute(
        f"SELECT * FROM mail_mandates WHERE {column}=? AND state IN ('draft','active') "
        "ORDER BY created_at DESC LIMIT 50",
        (value,),
    ).fetchall()
    return {"mandates": [view(c, auth, dict(row), who) for row in rows if _reads(c, auth, who, dict(row))]}


@router.post("/api/v2/bots/{bot}/mail-mandates")
def draft_route(request: Request, bot: str, body: Draft, deps: Injected) -> Any:
    """Draft a mandate for one bot on one mailbox: a person, or Agent Ops for one. It allows nothing until signed."""
    who = request.state.identity
    _MS._who_prepares(who)
    return deps.mutate(request, body, lambda c: draft(c, deps.auth, who, bot, body))


@router.get("/api/v2/bots/{bot}/mail-mandates")
def list_route(request: Request, bot: str, deps: Injected) -> dict[str, Any]:
    """A bot's active and drafted mandates that the reader may read, newest first."""
    with deps.store.read() as c:
        return _listed(c, deps.auth, request.state.identity, "bot_id", _MS._bot_id(c, bot))


@router.get("/api/v2/mailboxes/{mid}/mail-mandates")
def mailbox_list_route(request: Request, mid: str, deps: Injected) -> dict[str, Any]:
    """A mailbox's active and drafted mandates that the reader may read, newest first."""
    with deps.store.read() as c:
        box = _MA.row_by_id(c, mid)
        if not box:
            raise Problem("not_found", "Mailbox not found", 404)
        return _listed(c, deps.auth, request.state.identity, "mailbox_id", box["id"])


@router.get("/api/v2/mail-mandates/{mid}")
def read_route(request: Request, mid: str, deps: Injected) -> dict[str, Any]:
    """One mandate with its limits, expiry, uses and history."""
    who = request.state.identity
    with deps.store.read() as c:
        row = _row(c, mid)
        if not _reads(c, deps.auth, who, row):
            raise Problem("not_found", "Mandate not found", 404)
        return view(c, deps.auth, row, who, history=True)


@router.post("/api/v2/mail-mandates/{mid}/sign")
def sign_route(request: Request, mid: str, body: Sign, deps: Injected) -> Any:
    """Sign the parts of a mandate you hold the right for, by your own click; the last one puts it in force."""
    who = request.state.identity
    return _recorded(deps, lambda: deps.mutate(request, body, lambda c: sign(c, deps.auth, who, mid, body)))


@router.post("/api/v2/mail-mandates/{mid}/decline")
def decline_route(request: Request, mid: str, deps: Injected) -> Any:
    """Decline a drafted mandate, by your own click."""
    who = request.state.identity
    return _recorded(deps, lambda: deps.mutate(request, Empty(), lambda c: decline(c, deps.auth, who, mid)))


@router.post("/api/v2/mail-mandates/{mid}/revoke")
def revoke_route(request: Request, mid: str, deps: Injected) -> Any:
    """Revoke a mandate, by your own click: the setup made under it ends with it, never looser than now."""
    who = request.state.identity
    return _recorded(deps, lambda: deps.mutate(request, Empty(), lambda c: revoke(c, deps.auth, who, mid)))
