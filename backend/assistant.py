"""The Assistant: every person's own private chat with the company's assistant bot (docs/assistant.md).

Each person's rooms with it (`rooms.ASSISTANT_ROOM`, scope personal, owner_actor the person): Main, and any other
thread they open beside it (`assistant_threads`, `assistant_thread_new`). Only they read them or post in them, the owner
and administrators included. A message goes one of two ways:

* every message is a turn of the assistant bot on the company's runner, which reads the question and
  answers it from Tico's own data (no canned answers, no keyword routing);
* that turn acts as the person and never more: `Auth.authenticate` maps its token to the person (`assistant_principal`),
  so every hub tool it calls is checked, and audited "via assistant", exactly as if they had made
  the call. Low-risk writes run directly (`write_allowed`); any other write the turn makes runs as the person when the
  turn cites the person's own message that started it (`instruction`), except what `allowed` does not run; a proposal
  the turn makes is a pending action, and only the person's own click (`confirm`) runs it, through the same routes with their own
  credential. The bot itself can never confirm.
"""

import asyncio
import json
import re
import secrets
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import Request

from . import api_routing, live_voice
from . import destinations
from . import page_owners
from . import route_policy
from . import models as M
from . import visuals
from .media import PERSON_ATTACHMENT_UPLOAD, message_rule_text, upload_contract
from . import rooms
from .message_via import is_delegated
from .store import H, Problem, digest
from .auth import validate_identity
from .api_contract import api_v2
from .api_answers.tasks import TaskMakePage
from .deps import Deps, Injected

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .auth import Auth
    from .config import Settings
    from .onboarding import Onboarding
    from .store import Store

RUNNING_TTL_S = 120  # a confirm that has not settled in two minutes failed
CONFIRM_TTL_H = 24  # a proposal nobody confirmed for a day is not run
# A module's check of a card's body, by the route it would call, fn(body), run before the card is made: Support's
# message must be one its ticket takes (backend/modules/support/registration.py). A Problem refuses the card.
CARD_CHECKS = {}


def register_card_check(path, check):
    CARD_CHECKS[path] = check


MAX_BACKGROUND_PER_DAY = 5  # cards the Assistant's own background run may put in one person's chat a day
MORNING_KEY = "morning"  # the message's refs key: the company day it was sent for (one a day per person)
MORNING_LOOKBACK_DAYS = 30  # a morning naming the same items as one older than this goes again
ASK_FIRST_PREF = "assistant.ask_first"  # per-person preference in `preferences`: True makes their Assistant ask first


def ask_first_for(c: Any, actor: str) -> bool:
    """Whether this person turned on Ask before acting for their own Assistant (off by default)."""
    if not actor:
        return False
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, ASK_FIRST_PREF)).fetchone()
    if not row:
        return False
    try:
        return json.loads(row[0]) is True
    except ValueError:
        return False


def set_ask_first(c: Any, actor: str, ask_first: bool) -> dict[str, bool]:
    """Store this person's own Ask before acting preference."""
    value = bool(ask_first)
    c.execute(
        "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (actor, ASK_FIRST_PREF, json.dumps(value), H.now()),
    )
    return {"ask_first": value}


# ------------------------------------------------------------------ what the assistant may write directly
# What an assistant turn may write on its own is what stays inside the team: creating a task (for its person, a bot or
# another person), updating its person's own tasks but not settling them, comments on tasks no other person is on,
# messages to bots, marking the person's inbox items read, quiet notes. Messages for another person, run-now, spend,
# access, archive and the rest are proposals. The owner's rule "Assistant acts without asking" off
# (backend/team_rules.py) narrows it to what only touches the person.
_SETTLES = ("done", "closed")


def _mine(actor, value):
    """The full actor id only (`human:ben`): a bare name could be a bot's slug."""
    return str(value or "").strip() == actor


def relays_calls(method: str, path: str) -> bool:
    """The hub's HTTP MCP envelope (backend/mcp.py PATH): a POST that makes no product change itself, only its usage event
    (`record_call`). Each tool call in it is its own request through the same guard, so the switch "Assistant acts
    without asking" is applied there, call by call."""
    return method == "POST" and path == "/api/v2/mcp"


def cited_inbox_read(method: str, path: str) -> bool:
    """Personal read marks that still require a valid citation when direct actions are off."""
    return (
        method == "POST"
        and re.fullmatch(r"/api/v2/(?:threads/[^/]+/read(?:-all)?|messages/[^/]+/ack)", path) is not None
    )


def write_allowed(method, path, settings=None, body=b"", actor="", owns=None, direct=True, to_bot=None):
    """`owns(task_id, shared)` says the task is the person's alone: they own it, no bot is on it (owner, requester,
    origin) and none is delegated, so a comment or update wakes nobody; `shared` also lets bots be on it, but no other
    person. `to_bot(name)` says a recipient is a bot. `direct` is the team's rule: without it, only the person's own."""
    if method in ("GET", "HEAD", "OPTIONS"):
        return True
    # Changing a Gmail draft delivers nothing, as writing one does; discarding one (Gmail deletes it for good) asks.
    if method == "PATCH" and re.fullmatch(r"/api/v2/mail/drafts/[^/]+", path):
        return True
    if method != "POST":
        return False
    if path == "/api/v2/pages":
        # The page writer authenticates the request and records the person as author.
        return True
    # Saving what the person taught it (backend/learned.py checks the layer: theirs, or the company's for the owner).
    if path in (
        "/api/v2/changelog/read",
        "/api/notes",
        "/api/v2/assistant/actions",
        "/api/v2/assistant/learned",
        "/api/v2/goals/read-back",
        # Moving the person's own open app (backend/screen_actions.py) writes nothing: it only changes what they see.
        "/api/v2/screen-actions",
    ):
        return True
    # Asking the settings catalogue for a change's plan changes no setting: it answers with the request, a refusal or a
    # Confirm card in the person's chat (which `create_proposal` checks as any card), and the change itself meets the
    # checks below.
    if re.fullmatch(r"/api/v2/settings/catalog/[^/]+/plan", path):
        return True
    # Taking back a card the Assistant itself proposed (backend/assistant.py action_withdraw): it only ever stops one.
    if re.fullmatch(r"/api/v2/assistant/actions/[^/]+/withdraw", path):
        return True
    # Queuing mail does not deliver it: the shared send gate owns approval, undo, revocation and dispatch.
    if path == "/api/v2/email/sends" or re.fullmatch(r"/api/v2/email/sends/[^/]+/cancel", path):
        return True
    # Reversible Gmail labels; the route checks the person's mailbox level and the company organize switch.
    if path == "/api/v2/mail/messages/organize":
        return True
    # A Gmail draft delivers nothing: sending it is the send gate's, which the Assistant's queueing already meets.
    if path == "/api/v2/mail/drafts":
        return True
    # An org rule check of a draft changes nothing: a person's own mail is never checked (backend/org_rule_check.py),
    # and the send itself meets every check in the send queue.
    if re.fullmatch(r"/api/v2/bots/[^/]+/mail-check", path):
        return True
    try:
        fields = json.loads(body or b"{}")
    except ValueError:
        return False
    if not isinstance(fields, dict):
        return False
    if path == '/api/v2/inbound/wait':
        return True  # a non-consuming read carried as POST
    if direct and path == '/api/v2/inbound/inboxes' and fields.get('kind', 'email') == 'email':
        return True  # free address allocation; quota and identity still apply in inbound.py
    if direct and to_bot:
        chatting = re.fullmatch(r"/api/v2/chat/([^/]+)", path)
        if (
            chatting and (settings is None or unquote(chatting.group(1)).removeprefix("bot:") != settings.assistant_bot)
        ) or (path == "/api/v2/messages" and to_bot(fields.get("to"))):
            return True
    commenting = re.fullmatch(r"/api/v2/tasks/([^/]+)/comments", path)
    if commenting:
        return bool(owns and owns(commenting.group(1), direct))
    creating = path in ("/api/v2/tasks", "/api/v2/tasks/dry-run")
    updating = re.fullmatch(r"/api/v2/tasks/([^/]+)", path)
    if not (creating or updating) or fields.get("close") or fields.get("status") in _SETTLES:
        return False
    if creating:
        # A new task is reversible and the route still checks the owner and the plain-ask rules, so creating one
        # for another person (named by their full actor id, as in `_mine`) runs directly, like one for a bot.
        owner = str(fields.get("owner") or "").strip()
        return _mine(actor, owner) or bool(direct and (owner.startswith("human:") or (to_bot and to_bot(owner))))
    if "owner" in fields and not _mine(actor, fields["owner"]):
        return False
    return bool(owns and owns(updating.group(1), False))


# ------------------------------------------------------------------ what the person asked for in their own chat
# A write the person's own Assistant run makes runs without a card when the turn cites the message that started it: the
# run cites it itself (`X-Tico-On-Behalf-Of` names another message, or `turn`, the one that started the run). The server
# checks the message, not the words: the person's own (typed, or sent with their personal token), unedited, in their
# own open Assistant room, however long its turn waited in the queue.
# The turn is the person, so their rights stay the ceiling: the route's own checks run as them. Only what `allowed` calls
# a card or person-only (backend/route_policy.py) stays a card or the person's own tap. An OK that lets something go (send,
# spend, publish: backend/task_asks.py) is the person's own click on its preview, never a turn's, a card's or their words
# to the Assistant (its route is person-only).
# When the owner's rule "Assistant acts without asking" is off, all of it is a card again.
# How recent a spoken call turn must be to lend its words (call_turn); a typed message has no age limit.
INSTRUCTION_TTL_S = 30 * 60
# The steps a bulk card (`POST /api/v2/assistant/batch`) may hold: task changes, comments, links and answers to what a
# bot asked the person. A card is still checked against this list, whatever a turn may do on its own.
_INSTRUCTED = [
    re.compile(p)
    for p in (
        r"/api/v2/tasks/[^/]+",
        r"/api/v2/tasks/[^/]+/(comments|links|done|move|owner|snooze|unsnooze)",
        r"/api/v2/tasks/[^/]+/asks/[^/]+/(answer|give)",
    )
]
# An answer to an ask on a task (`POST /api/v2/tasks/{id}/asks/{requirement}/answer`): the person's, never someone else's.
ANSWERING = re.compile(r"/api/v2/tasks/([^/]+)/asks/([^/]+)/answer")
# An automation's change and an org rule's add or retire may sit on a bulk card too (one card holds the closes and the
# rule stop). Each runs as the person through its own route, and must pass `admits_on_turn` like any other write.
_CARD_OTHER = [
    ("PATCH", re.compile(r"/api/v2/automations/[^/]+")),
    ("POST", re.compile(r"/api/v2/rules")),
    ("POST", re.compile(r"/api/v2/rules/[^/]+/retire")),
]


def _fields(body):
    """A request body as a dict, whether it arrives as bytes or already parsed; anything else is empty."""
    if isinstance(body, (bytes, str)):
        try:
            body = json.loads(body or b"{}")
        except ValueError:
            return {}
    return body if isinstance(body, dict) else {}


def catalogue_setting(method, path, body=None):
    """Whether this write is one setting from the catalogue, exactly as `tico settings set` makes it (backend/settings_
    catalog.py). Its class decides it in `require_direct_setting`. Two settings at once, or anything the catalogue does
    not list, is not one."""
    from . import settings_catalog

    path = route_policy.strict_path(path)
    if isinstance(body, (bytes, str)):
        try:
            body = json.loads(body or b"{}")
        except ValueError:
            return False
    if not isinstance(body, dict):
        return False  # a list or a bare value is no catalogue entry's body: never read as an empty one
    return bool(path and settings_catalog.matched(method, path, body))


def require_direct_setting(c, method, path, body, trial=None, base=""):
    """403 when the setting this cited write changes is one only the person may change themselves (class `person`). A
    direct or a confirm setting runs on the person's cited words: the route's own check decides who may change it. The
    class is read against what is stored (a wake-rule update keeps the stored rule's action; a repository change is tried
    as the person's own click, `trial`), with the same full link (`base`, the public URL)."""
    from . import settings_catalog

    p = route_policy.strict_path(path) or ""
    fields = _fields(body)
    found = settings_catalog.stored_class(c, method, p, fields, trial)
    if allowed(method, p, fields) == PERSON_VERDICT:
        e = found[0] if found else None
        card = e.card if e else "#/settings/people"
        link = (base.rstrip("/") + "/" + card) if base else card
        why = (e.why if e and e.why else "") or PERSON_ONLY_HINT
        raise Problem("person_only", why + ": open " + link, 403)
    if found and found[2] != "person":
        return
    e = found[0] if found else None
    if not e:
        raise Problem("confirm_required", "That setting needs the person's own yes", 403)
    link = (base.rstrip("/") + "/" + e.card) if base else e.card
    raise Problem("person_only", (e.why or "That setting needs the person's own yes") + ": open " + link, 403)


# Route policies for Assistant turns (run / card / person, secret storage) live in `backend/route_policy.py`.
RUN, CARD_VERDICT, PERSON_VERDICT = "run", "card", "person"
PERSON_ONLY_HINT = (
    "Only the person does this, signed in to Tico themselves: tell them where (a secret is never read back)"
)


# The automation actions that send something outside the company (backend/automation_actions.py): a webhook, a reply
# sent to mail, a forward. An automation that holds one is never turned on or changed by a turn on the person's words.
OUTSIDE_ACTIONS = ("call_webhook", "send_reply", "forward")


def _replies(node):
    """Whether parsed flow JSON holds a chooser that sends its reply itself, at any depth (a step, a path's or
    otherwise's steps, the sweep): `choose.mode` reply, or anything but draft, which validation refuses anyway."""
    if isinstance(node, dict):
        choose = node.get("choose")
        if isinstance(choose, dict) and choose.get("mode") != "draft":
            return True
        return any(_replies(value) for value in node.values())
    if isinstance(node, list):
        return any(_replies(value) for value in node)
    return False


def _sends(flow):
    """Whether a flow (stored text, or the parsed JSON of a request's `flow` or `steps`) holds an outside action or a
    chooser in Reply mode."""
    text = flow if isinstance(flow, str) else json.dumps(flow or "")
    if any(action in text for action in OUTSIDE_ACTIONS):
        return True
    if not isinstance(flow, str):
        return _replies(flow)
    try:
        return _replies(json.loads(text))
    except ValueError:
        return '"choose"' in text  # unreadable stored text with a chooser is read as one that may send


def _body_sends(fields):
    """Whether a write's body holds an outside action in the fields that become its steps (the steps, the sweep's and
    the destinations' actions). The name, trigger and batch send nothing, and checking the whole body would make a
    rename to "Forward the invoices" a card."""
    return any(_sends(fields.get(key)) for key in ("flow", "steps", "sweep", "destinations"))


def automation_sends_outside(store, method, path, body=None):
    """Whether this write makes or changes an automation that sends something outside (its steps hold one of
    `OUTSIDE_ACTIONS`, or a chooser in Reply mode): a create whose body holds one, a change to a stored one (its stored flow, or the body's steps), a
    run of one, and a restore of a version that holds one. Only the person's own tap does those, so a turn's change is a
    card (`confirm_required`)."""
    p = route_policy.strict_path(path) or ""
    fields = _fields(body)
    if p == "/api/v2/automations":
        return method == "POST" and _body_sends(fields)
    if method not in ("PATCH", "PUT", "DELETE", "POST"):
        return False
    restore = re.fullmatch(r"/api/v2/automations/([^/]+)/versions/(\d+)/restore", p)
    if restore:
        with store.read() as c:
            row = c.execute(
                "SELECT flow FROM automation_versions WHERE automation_id=? AND n=?",
                (restore.group(1), int(restore.group(2))),
            ).fetchone()
        return bool(row) and _sends(row["flow"])
    held = re.fullmatch(r"/api/v2/automations/([^/]+)/held", p)
    if held:
        if method != "POST" or str(fields.get("action") or "").strip() != "release":
            return False
        aid = held.group(1)
        with store.read() as c:
            row = c.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()
            if row and _sends(str(row["flow"] or "")):
                return True
            versions = c.execute(
                "SELECT DISTINCT v.flow FROM automation_runs r "
                "JOIN automation_versions v ON v.automation_id=r.automation_id AND v.n=r.version "
                "WHERE r.automation_id=? AND r.status='held'",
                (aid,),
            ).fetchall()
        return any(_sends(str(v["flow"] or "")) for v in versions)
    m = re.fullmatch(r"/api/v2/automations/([^/]+)(?:/run|/delete)?", p)
    if not m:
        return False
    with store.read() as c:
        row = c.execute("SELECT flow FROM automations WHERE id=?", (m.group(1),)).fetchone()
    stored = str(row["flow"] or "") if row else ""
    return _sends(stored) or _body_sends(fields)


def automation_needs_confirm(store, method, path, body=None):
    return automation_sends_outside(store, method, path, body)


def settings_route_unmatched(method, path, body=None):
    """Whether this write goes to a settings catalogue route but is not exactly one catalogue setting (a list or a bare
    value, two settings at once, or a key the setting does not have). Such a write is a card: the gate cannot tell
    which setting it changes, so it cannot tell whether only the person may change it. A route can also carry writes
    that name none of its catalogue keys (a person's reports_to on the people route, whose catalogue entry is `left`):
    those are no setting's write, so they are admitted on the turn like any other, and the route's own checks decide."""
    from . import settings_catalog

    p = route_policy.strict_path(path)
    if not p or not settings_catalog.routed(method, p):
        return False
    fields = _json(body) if isinstance(body, (bytes, str)) else body
    if settings_catalog.matched(method, p, fields) is not None:
        return False
    if not isinstance(fields, dict):
        return True
    named = set()
    for e, _ in settings_catalog.routed(method, p):
        if not e.field:
            return True  # the whole body is the value, so any object may be one: a card
        named.add(e.field.partition(".")[0])
        named.update(e.extra)
    return bool(named & set(fields))


def allowed(method, path, body=None, store=None):
    """What a person's own Assistant turn does with this write on their cited words (`backend/route_policy.py`)."""
    return route_policy.assistant_verdict(method, path, body=body, store=store)


def admits_on_turn(method, path, body=None):
    """Whether a person's own Assistant turn runs this write as them, on their cited words (`allowed` is "run")."""
    return allowed(method, path, body) == RUN


def _json(body):
    """A request body as JSON, whether it arrives as bytes or already parsed; a body that is not JSON is `{}`."""
    if isinstance(body, (bytes, str)):
        try:
            return json.loads(body or b"{}")
        except ValueError:
            return {}
    return body if body is not None else {}


def instructed_route(method, path, body=None):
    """Whether a bulk card may hold this step: a task change, comment, link, or an answer to what a bot asked the person.
    A card is checked against this whatever a turn may do on its own."""
    path = route_policy.strict_path(path)
    if not path or path == "/api/v2/tasks/dry-run":
        return False
    if any(m == method and p.fullmatch(path) for m, p in _CARD_OTHER):
        return admits_on_turn(method, path, body)
    if method != "POST":
        return False
    return any(p.fullmatch(path) for p in _INSTRUCTED)


def require_addressed(c, who, path, body):
    """403 unless every ask this operation (or bulk card) answers was put to this person: a card never lists, let alone
    answers, someone else's."""
    from . import task_requirements as R

    steps = body.get("actions") if path == BATCH_PATH and isinstance(body, dict) else [{"path": path}]
    for s in steps or []:
        target = str(s.get("path") or "") if isinstance(s, dict) else ""
        m = ANSWERING.fullmatch(route_policy.strict_path(target) or "")
        if not m:
            continue
        requirement = R.get(c, m.group(2))
        visit = requirement.get("visit_id") if requirement else None
        if not requirement or not visit:
            visit = (H._one(c, "SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (m.group(1),)) or {}).get(
                "id"
            )
        if not requirement or not visit or R.person_of(c, requirement, visit) != who.actor:
            raise Problem("forbidden", "That ask is not addressed to you", 403)


# Unicode's Default_Ignorable_Code_Point characters that are not format (Cf) characters: variation selectors, Hangul
# fillers and the like render as nothing.
IGNORABLE = re.compile("[͏ᅟᅠ឴឵᠋-᠏⁥ㅤ︀-️ﾠ￰-￸\U000e0000-\U000e0fff]")


def plain_line(text):
    """One line, shown exactly as written: a bot's words can't add lines, a footer or a question, hide part of the line
    behind markup (an HTML comment opened in one field and closed in another), or reorder it with invisible format
    characters."""
    text = "".join(ch for ch in str(text) if unicodedata.category(ch) != "Cf" and not IGNORABLE.fullmatch(ch))
    return re.sub(r"\s+", " ", text).strip().replace("<", "‹").replace(">", "›")


def edited(c, msg):
    """Whether a message was changed after it was posted: an edit or a delete (`edited_at`, a revision above zero). The
    post itself writes revision 0 into `message_revisions` (backend/threads.py `record`), so only a row above zero counts.
    The person's words are what they posted, so an edited message lends nothing."""
    if msg.get("edited_at") or int(msg.get("revision") or 0) > 0:
        return True
    return bool(
        c.execute("SELECT 1 FROM message_revisions WHERE message_id=? AND revision>0 LIMIT 1", (msg["id"],)).fetchone()
    )


def call_turn(c, who):
    """The delegation record for what the person just said aloud, when this is the Assistant's voice session in a call
    in their own Assistant chat that is theirs alone (rooms.call_person: nobody else has been in it), pinned to them at
    its claim, or its turn's own job on a runner with no resident voice: the question it is answering now (the turn it
    holds, before its recorded voice deadline), within INSTRUCTION_TTL_S. Only a turn the recorder made from the
    person's own voice counts: a 1:1 call's gathered utterance (channel_hooks.GATHERED_SOURCE), never a typed chat line or
    an uploaded transcript line, in a call whose transcript holds nobody's voice but theirs, each line first written by
    the recorder for them, whatever a correction says since. Else None, and `turn` names the run's message as in their
    chat."""
    from . import rooms
    from .channel_hooks import GATHERED_SOURCE

    if rooms.pinned_person(c, who.attempt_id) != who.actor:
        return None
    turn = c.execute(
        "SELECT t.id,t.meeting_id,t.source_key,t.transcript_seq,a.job_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
        "JOIN messages m ON m.id=j.message_id "
        "JOIN live_meeting_turns t ON t.meeting_id=json_extract(m.refs,'$.live_meeting.meeting_id') AND t.bot=a.bot_id "
        "AND t.status='claimed' AND (t.voice_attempt=a.id OR t.voice_input IS NULL AND t.claim_owner='job:'||a.job_id) "
        # A turn past its voice deadline is answered by nobody (call_sessions.inputs, claim_runner_turn), one a restart left;
        # one with none recorded (queued before deadlines were kept for every voice turn) cites nothing either.
        "AND t.voice_expires_at>? "
        "WHERE a.id=? AND t.created_at>=? ORDER BY t.claimed_at DESC LIMIT 1",
        (H.now(), who.attempt_id, H.shift(H.now(), seconds=-INSTRUCTION_TTL_S)),
    ).fetchone()
    if not turn or turn["source_key"] != f"{GATHERED_SOURCE}{turn['transcript_seq']}":
        return None
    # The recorder writes each utterance once, as said by the participant whose audio it was (calls._store_clip): a
    # line written or labelled by anyone else, an upload or a correction included, means this is not their voice alone.
    if c.execute(
        "SELECT 1 FROM live_meeting_chunk_versions WHERE meeting_id=? AND (speaker<>? OR authored_by<>?) LIMIT 1",
        (turn["meeting_id"], H.actor_id(who.actor), who.actor),
    ).fetchone():
        return None
    if rooms.call_person(c, turn["job_id"]) != who.actor:
        return None
    return {"for": who.actor, "cited": turn["id"], "run": "asked"}


def cited_message(c, cited):
    """The person's request a delegation cites (its `cited`; a task's `request_id`), as a message: their chat message
    (H.message), or the call turn they spoke (`call_turn`), read from the records that let it act: the turn, the line
    the recorder first wrote for it (its speaker is `sender_id`), its words as the Assistant was asked them (the
    resident session's input, or the gathered question its own job carries), when it was asked (`created_at`), and the
    chat the call is in (its root, where the Assistant's replies are: `conversation_id`). None for neither. Every reader
    of a citation takes it from here, so a spoken request quotes, lends and agrees as a typed one does."""
    if not cited:
        return None
    message = H.message(c, cited)
    if message:
        return message
    from .channel_hooks import GATHERED_SOURCE

    row = c.execute(
        "SELECT t.id,t.bot,t.created_at,v.authored_by,COALESCE(NULLIF(r.root_id,''),r.id) AS room,t.voice_input,"
        "json_extract(m.refs,'$.live_meeting.question') AS question FROM live_meeting_turns t "
        "JOIN live_meeting_chunk_versions v ON v.meeting_id=t.meeting_id AND v.seq=t.transcript_seq AND v.revision=1 "
        "JOIN calls s ON s.live_meeting_id=t.meeting_id JOIN conversations r ON r.id=s.thread_id "
        "LEFT JOIN jobs j ON j.id=substr(t.claim_owner,5) AND t.claim_owner LIKE 'job:%' "
        "LEFT JOIN messages m ON m.id=j.message_id WHERE t.id=? AND t.source_key=?||t.transcript_seq",
        (cited, GATHERED_SOURCE),
    ).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "body": str(row["voice_input"] or row["question"] or ""),
        "sender_id": row["authored_by"],
        "recipient_id": "bot:" + row["bot"],
        "kind": "say",
        "refs": {"spoken": True},
        "created_at": row["created_at"],
        "conversation_id": row["room"],
        "deleted_at": None,
    }


def instruction(c, who, ref):
    """The delegation record (backend/hubdb.py DELEGATION) for the person's own message that asked for this write, or a
    403 saying why it lends nothing. `ref` is the message's id, or `turn`: the message that started this run."""

    def refuse(detail):
        raise Problem(
            "on_behalf_of", detail + "; if they did not clearly ask, propose it (`tico assistant propose`)", 403
        )

    if who.via != "assistant" or who.confirmed or not who.attempt_id or not H.is_human(who.actor):
        refuse("Only an Assistant run in the person's own chat acts on what they asked")
    message_id = str(ref or "")
    if message_id == "turn" and (spoken := call_turn(c, who)):
        return spoken
    if message_id == "turn":
        row = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (who.attempt_id,)
        ).fetchone()
        message_id = row["message_id"] if row else ""
    msg = H.message(c, message_id) if message_id else None
    if msg and edited(c, msg):
        refuse("That message was edited after it was posted, so it does not say what they asked")
    room = H.conversation(c, msg["conversation_id"]) if msg else None
    refs = (msg or {}).get("refs") or {}
    # Only the person's own Assistant room.
    if (
        not msg
        or msg["sender_id"] != who.actor
        or msg["kind"] != "say"
        or msg.get("deleted_at")
        or not refs.get("assistant")
        or is_delegated(refs)
        or not room
        or room.get("scope") != rooms.PERSONAL
        or room.get("owner_id") != who.actor
        or room.get("room_key") != rooms.ASSISTANT_ROOM
        or room.get("closed_at")
    ):
        refuse("Cite a message the person sent you in their own Assistant chat")
    return {"for": who.actor, "cited": msg["id"], "run": "asked"}


def make_page_task(c, auth, who, task):
    """A live Assistant attempt may publish only for its person's initiating Make page request."""
    attempt = c.execute("SELECT * FROM attempts WHERE id=?", (who.attempt_id,)).fetchone()
    principal = auth.assistant_principal(c, attempt) if attempt else None
    row = c.execute(
        "SELECT m.* FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id WHERE a.id=?",
        (who.attempt_id,),
    ).fetchone()
    message = H.message(c, row["id"]) if row else None
    room = H.conversation(c, message["conversation_id"]) if message else None
    target = (message.get("refs") or {}).get("make_page") if message else None
    if (
        who.via != "assistant"
        or not principal
        or principal.actor != who.actor
        or principal.task_actor != who.task_actor
        or not message
        or message.get("deleted_at")
        or message["kind"] != "say"
        or message["sender_id"] != who.actor
        or message["recipient_id"] != "bot:" + attempt["bot_id"]
        or edited(c, message)
        or (message.get("refs") or {}).get("via")
        or not room
        or room.get("closed_at")
        or not isinstance(target, dict)
        or target.get("task") != task
        or not task
    ):
        raise Problem("forbidden", "Publish from the person's own Make page request", 403)
    auth.task(c, who, task)
    return message


def require_on_task(c, auth, who, path):
    """A task change, comment or link the turn makes must be on a task the person may read: a task they may not read is
    a 404, as the route answers it, and the refusal never says it is there. Being on the task is not a limit: the
    person's own rights are, and the route checks them as the person. The owner's Assistant acts as the owner."""
    m = re.fullmatch(r"/api/v2/tasks/([^/]+)(?:/(?:comments|links))?", route_policy.strict_path(path) or "")
    if not m or who.role == "owner":
        return
    row = H.task(c, m.group(1))
    if not row:
        return  # the route answers for a task that is not there
    auth.task_row(c, who, row)


def catalogue_card(method, path):
    """Whether the Assistant may put this route on a card as a setting: a catalogue entry that is not person-only writes
    it, and Agent Ops may card it (the Assistant changes settings with the same rules as Agent Ops)."""
    from . import settings_catalog

    return any(e.kind != "person" for e, _ in settings_catalog.routed(method, path)) and valid_operation(
        method, path, None, "botops"
    )


def valid_operation(method, path, settings=None, proposer="assistant"):
    return route_policy.is_proposable(method, path, settings=settings, proposer=proposer)


PREVIEW = 160


def preview(text, limit=PREVIEW):
    """The start of a long text, cut at a word and marked with an ellipsis, so a short line never reads as the whole."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    return (text[:limit].rsplit(" ", 1)[0] or text[:limit]).rstrip(" ,;:.") + "…"


def days_old(ts):
    at, now = H.parse_ts(ts), H.parse_ts(H.now())
    return max(0.0, (now - at).total_seconds() / 86400) if at and now else 0.0


def age(ts):
    """How long ago an item was asked, as the card says it."""
    days = days_old(ts)
    return "today" if days < 1 else "1 day old" if days < 2 else f"{int(days)} days old"


def _kind(step):
    """What one step of a card is, for counting and grouping: answers or task actions."""
    path = str(step.get("path") or "")
    return "answer" if ANSWERING.fullmatch(path) else "task"


def batch_line(steps):
    counts = {}
    for s in steps:
        counts[_kind(s)] = counts.get(_kind(s), 0) + 1
    if set(counts) <= {"task"}:
        return f"{len(steps)} task actions, on one Confirm"
    names = {
        "answer": ("answer", "answers"),
        "task": ("task action", "task actions"),
    }
    return f"{len(steps)} actions, on one Confirm: " + ", ".join(f"{n} {names[k][n != 1]}" for k, n in counts.items())


AGE_BANDS = ((7, "under a week old"), (30, "1 to 4 weeks old"), (None, "over a month old"))


def groups(c, steps):
    """Card lines that sum a bulk card up by what it does and how old the items are ("Close 11 tasks, over a month
    old"), with the reason when the whole group shares one, above the line for every item."""
    from . import answers

    out = {}
    for s in steps:
        body, path, created = s.get("body") or {}, str(s.get("path") or ""), None
        if m := ANSWERING.fullmatch(path):
            send_back = answers.normalize_for_requirement(c, m.group(2), body.get("value")) == "no"
            verb, noun = ("Send back" if send_back else "Answer"), "bot ask"
            created = (H.task(c, m.group(1)) or {}).get("created_at")
        else:
            m = re.fullmatch(r"/api/v2/tasks/([^/]+)(?:/(comments|links|done|move))?", path)
            sub = m.group(2) if m else None
            verb = {"comments": "Comment on", "links": "Link", "done": "Mark done"}.get(sub or "") or (
                "Close" if sub == "move" and body.get("to") == "closed" else "Move" if sub == "move" else "Change"
            )
            noun, created = "task", (H.task(c, m.group(1)) or {}).get("created_at") if m else None
        days = days_old(created)
        band = next(label for limit, label in AGE_BANDS if limit is None or days < limit)
        out.setdefault((verb, noun, band), []).append(str(body.get("why") or body.get("note") or "").strip())
    lines = []
    for (verb, noun, band), notes in out.items():
        shared = notes[0] if notes and all(n == notes[0] for n in notes) else ""
        lines.append(
            {
                "field": f"{verb} {len(notes)} {noun}{'s' if len(notes) != 1 else ''}, {band}",
                "new": f"reason: {preview(shared, 160)}" if shared else "each listed below",
                "group": True,
            }
        )
    return lines


def describe(c, method, path, body, viewer=None, admins=()):
    """A one-line, server-derived description of what confirming would do (never the bot's words), and
    for a task update the exact field changes. Given the `viewer`, a key of a tool they may not see is named as one that
    does not exist is: by its id (backend/api_tools.py `visible`)."""

    def credential_name(cid):
        if viewer is not None:
            from .api_tools import key_hidden

            if key_hidden(c, viewer, cid, admins):
                return cid
        return (c.execute("SELECT name FROM credentials WHERE id=?", (cid,)).fetchone() or {"name": cid})["name"]

    def grant_holder(gid):
        row = c.execute("SELECT subject FROM credential_grants WHERE id=?", (gid,)).fetchone()
        subject = row["subject"] if row else ""
        return "every computer" if subject == "computers" else who(subject) if subject else "its holder"

    def bot(slug):
        row = H.bot(c, slug) or {}
        return row.get("display_name") or row.get("slug") or slug

    def provider_name(sid):
        row = c.execute("SELECT name FROM model_subscriptions WHERE id=?", (sid,)).fetchone()
        return plain_line(row["name"] if row else "") or sid

    def webhook_name(hid):
        row = (
            c.execute("SELECT name, created_by FROM webhooks WHERE id=?", (hid,)).fetchone()
            if H._has_table(c, "webhooks")
            else None
        )
        if not row or (viewer is not None and row["created_by"] != viewer.actor):
            return hid
        return row["name"] or hid

    def webhook_update_text(hid):
        name = webhook_name(hid)
        url = body.get("url")
        if isinstance(url, str) and url.strip():
            raw = url.strip()
            host = (destinations.safe(raw) or {}).get("host") or urlsplit(raw).hostname or raw
            return f"Change webhook “{name}” URL to {plain_line(host)}"
        return f"Update webhook “{name}”"

    def finance_action_text():
        kind = str(body.get("kind") or "").strip()
        raw_payload = body.get("payload")
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        if kind == "payment_create":
            rid = str(payload.get("recipient_id") or "")
            rec = (
                c.execute("SELECT name FROM fin_recipients WHERE id=?", (rid,)).fetchone()
                if rid and H._has_table(c, "fin_recipients")
                else None
            )
            payee = plain_line(rec["name"] if rec and rec["name"] else rid or "a recipient")
            amount = payload.get("amount")
            book = (
                c.execute("SELECT base_currency FROM fin_books LIMIT 1").fetchone()
                if H._has_table(c, "fin_books")
                else None
            )
            currency = str(book["base_currency"] if book and book["base_currency"] else "USD").upper()
            if isinstance(amount, int) and not isinstance(amount, bool):
                shown = f"${amount / 100:,.2f}" if currency == "USD" else f"{amount / 100:,.2f} {currency}"
            else:
                shown = "an amount"
            mode = " directly" if payload.get("mode") == "direct" else ""
            return f"Pay {payee} {shown}{mode}"
        return f"Run finance action {spoken(kind)}" if kind else "Run a finance action"

    def who(actor):
        a = str(actor or "")
        if a.startswith("human:"):
            return (H.human(c, a[6:]) or {}).get("name") or a[6:]
        if a.startswith("bot:"):
            return bot(a[4:])
        resolved = H.resolve_actor(c, a)
        return who(resolved) if resolved and resolved != a else a

    def group(gid):
        from . import groups

        name = groups.names(c).get(gid)
        return "“" + plain_line(name) + "”" if name else gid

    body = body if isinstance(body, dict) else {}
    from .repositories import plain_request

    def fields(names):
        return ", ".join(spoken(n) for n in names) or "nothing"

    def values(sent):
        """Field names with their short plain values (`paused: yes`), so a title says which way a change goes. A text
        value is a word only when its field holds a name (`model: …`): any other (`all`, `own`, `chosen`) is a setting
        no title can read as English, so only its field is named and the value stays under the card's Details."""

        def plain(k, v):
            if isinstance(v, bool):
                return "yes" if v else "no"
            if v is None:
                return "cleared"
            if isinstance(v, (int, float)):
                return format(v, "g")
            if isinstance(v, str) and k in NAMED and len(v) <= 40 and "\n" not in v and v.strip():
                return v.strip()
            return ""

        return (
            ", ".join(
                spoken(k) + (f": {plain(k, v)}" if plain(k, v) else "")
                for k, v in sent.items()
                if k not in ("expected_revision", "version")
            )
            or "nothing"
        )

    def computer(request):
        """The computer a placement names and whether it takes members' bots, from the database."""
        row = c.execute(
            "SELECT label,accepts_member_bots FROM runners WHERE id=?", (str(request.get("runner_id") or ""),)
        ).fetchone()
        if not row:
            return "a computer"
        return row["label"] + (
            ", a computer that takes members' bots"
            if row["accepts_member_bots"]
            else ", a computer that does not take members' bots"
        )

    def answer_line(tid, rid):
        from . import answers
        from . import task_requirements as R

        requirement = R.get(c, rid) or {}
        card = H.task(c, tid) or {}
        raw = body.get("value")
        said = answers.normalize_value(str(requirement.get("kind") or ""), raw) if requirement else raw
        verb = "Send back" if said == "no" else "Answer"
        return (
            f"{verb} {who(requirement.get('added_by_id') or card.get('owner_id'))}'s ask "
            f"“{preview(requirement.get('line') or card.get('title'), 80)}”"
            + (f", {age(requirement['created_at'])}" if requirement.get("created_at") else "")
            + f": {preview(body.get('note') if said == 'no' else raw, 120)}"
        )

    diff = []
    m = re.fullmatch(r"/api/v2/tasks/([^/]+)", path)
    if m and (t := H.task(c, m.group(1))):
        for k, v in body.items():
            if k not in ("version",) and str(t.get(k) if t.get(k) is not None else "") != str(
                v if v is not None else ""
            ):
                diff.append({"field": k, "old": t.get(k), "new": v})
        return f"Change task “{t['title']}” ({len(diff)} field{'s' if len(diff) != 1 else ''})", diff
    rules = (
        (r"/api/v2/tasks/([^/]+)/asks/([^/]+)/answer", lambda g: answer_line(g[0], g[1])),
        (r"/api/v2/tasks", lambda g: f"Create task “{body.get('title', '')}” for {who(body.get('owner'))}"),
        (
            r"/api/v2/tasks/([^/]+)/(comments|links|labels|run-now)",
            lambda g: f"{g[1].replace('-', ' ').title()} on task “{(H.task(c, g[0]) or {}).get('title', g[0])}”",
        ),
        (r"/api/v2/messages", lambda g: f"Send a message to {who(body.get('to'))}"),
        (r"/api/v2/chat/([^/]+)", lambda g: f"Send a message to {bot(g[0])}"),
        (r"/api/v2/notes", lambda g: f"Leave a note for {who(body.get('to'))}"),
        (r"/api/v2/assistant/batch", lambda g: batch_line(body.get("actions") or [])),
        (
            INBOX_RULES_PATH,
            lambda g: "Replace your Inbox Rules with these" if inbox_rules_text(body) else "Clear all your Inbox Rules",
        ),
        (r"/api/v2/bots", lambda g: f"Add bot “{body.get('display_name', '')}”"),
        (r"/api/v2/bots/([^/]+)/archive", lambda g: f"Archive bot {bot(g[0])}"),
        (
            r"/api/v2/bots/([^/]+)/definition",
            lambda g: f"Change settings of bot {bot(g[0])}: " + fields(k for k in body if k != "expected_revision"),
        ),
        (
            r"/api/v2/bots/([^/]+)/(owners|co-owners|updates|goals)",
            lambda g: f"Change {g[1]} of bot {bot(g[0])}: " + fields(body),
        ),
        (r"/api/v2/bots/([^/]+)/(assignment|placement)", lambda g: f"Place bot {bot(g[0])} on {computer(body)}"),
        (
            r"/api/v2/credentials/([^/]+)/grants",
            lambda g: (
                "Give "
                + ("every computer" if body.get("subject") == "computers" else who(body.get("subject")))
                + " the stored credential “"
                + credential_name(g[0])
                + "”"
            ),
        ),
        (r"/api/v2/bots/([^/]+)/repositories", lambda g: plain_request(bot(g[0]), body)),
        (
            r"/api/v2/bots/([^/]+)/(restore|go-live|onboarded|quarantine/clear|limit/retry)",
            lambda g: {
                "restore": "Bring back bot {}",
                "go-live": "Put bot {} live",
                "onboarded": "Mark bot {} as set up",
                "quarantine/clear": "Let bot {} run again (clear its quarantine)",
                "limit/retry": "Let bot {} try again after its spending limit",
            }[g[1]].format(bot(g[0])),
        ),
        (
            r"/api/v2/bots/([^/]+)/(model|fallback|tools|routines|access|github-repos|transitions|control)",
            lambda g: f"Change bot {bot(g[0])}'s {spoken(g[1])}" + (": " + values(body) if body else ""),
        ),
        (
            r"/api/v2/bots/([^/]+)/agent-credential(/revoke)?",
            lambda g: ("Revoke" if g[1] else "Make a new") + f" agent credential for bot {bot(g[0])}",
        ),
        (
            r"/api/v2/repositories/settings",
            lambda g: {
                "own": "New bots get only their own repository",
                "read": "New bots read every repository ticked in Settings > General > Repositories",
                "all": "New bots get every repository ticked in Settings > General > Repositories",
            }.get(str(body.get("new_bot_default")), "Change which repositories new bots get"),
        ),
        (r"/api/v2/repositories/refresh", lambda g: "Refresh the repository list from GitHub"),
        (r"/api/v2/repositories/([^/]+)/([^/]+)", lambda g: f"Change repository {g[1]}: " + fields(body)),
        (
            r"/api/v2/credentials/([^/]+)",
            lambda g: (
                ("Delete the stored credential “" if method == "DELETE" else "Change the stored credential “")
                + credential_name(g[0])
                + "”"
                + ("" if method == "DELETE" or not body else ": " + fields(body))
            ),
        ),
        (
            r"/api/v2/model-subscriptions/([^/]+)",
            lambda g: (
                f"Remove the provider “{provider_name(g[0])}” and clear its agents’ Paid by"
                if method == "DELETE"
                else None
            ),
        ),
        (r"/api/v2/automations", lambda g: f"Create the automation “{body.get('name') or 'unnamed'}”"),
        (
            r"/api/v2/automations/([^/]+)",
            lambda g: (
                "Delete " + automation(c, g[0], deleting=True)
                if method == "DELETE"
                else "Change " + automation(c, g[0]) + (": " + values(body) if body else "")
            ),
        ),
        (r"/api/v2/automations/([^/]+)/delete", lambda g: "Delete " + automation(c, g[0], deleting=True)),
        (r"/api/v2/automations/([^/]+)/run", lambda g: "Run " + automation(c, g[0]) + " now"),
        (
            r"/api/v2/automations/([^/]+)/held",
            lambda g: (
                ("Release" if str(body.get("action") or "").strip() == "release" else "Drop")
                + " held runs of "
                + automation(c, g[0])
            ),
        ),
        (
            r"/api/v2/automations/([^/]+)/versions/(\d+)/restore",
            lambda g: f"Bring back version {g[1]} of " + automation(c, g[0]),
        ),
        (r"/api/v2/automations/([^/]+)/versions/(\d+)", lambda g: f"Delete version {g[1]} of " + automation(c, g[0])),
        (
            r"/api/v2/access/owner",
            lambda g: f"Make {who('human:' + str(body.get('person') or ''))} the owner of the company",
        ),
        (r"/api/v2/groups/([^/]+)", lambda g: f"Delete the team {group(g[0])}" if method == "DELETE" else None),
        (
            r"/api/v2/me/tokens",
            lambda g: (
                f"Make a new API token “{plain_line(str(body.get('label') or ''))}”"
                f" for you, good for {body.get('expires_in_days') or 90} days"
            ),
        ),
        (
            r"/api/v2/humans/([^/]+)",
            lambda g: (
                f"Delete {who('human:' + g[0])} from the team for good"
                if method == "DELETE"
                else f"Edit person {who(g[0])}: " + fields(body)
            ),
        ),
        (
            r"/api/v2/access/humans",
            lambda g: (
                f"Add {body.get('name') or body.get('email', '')} ({body.get('email', '')}) "
                "to the roster, and let them sign in"
                + "".join(f"; {k} {body[k]}" for k in ("team", "reports_to", "title") if body.get(k))
            ),
        ),
        (
            r"/api/v2/access/humans/([^/]+)",
            lambda g: (
                "Change " + who("human:" + g[0]) + ": " + ", ".join(f"{spoken(k)} to {v}" for k, v in body.items())
            ),
        ),
        (r"/api/v2/providers", lambda g: "Change the company's AI providers"),
        (r"/api/v2/access/(limits|allow)", lambda g: "Change who may sign in or what members may do: " + fields(body)),
        (
            r"/api/v2/usage/limits(?:/([^/]+))?",
            lambda g: (
                ("Change the spending limit of " + bot(g[0]) if g[0] else "Change the company's spending limit")
                + ": "
                + ", ".join(
                    f"{spoken(k[:-4])} {'none' if v is None else '$' + format(v, 'g')}"
                    for k, v in body.items()
                    if k.endswith("_usd")
                )
            ),
        ),
        (
            r"/api/v2/usage/pools/(?:company|groups/([^/]+))",
            lambda g: (
                ("Change the combined spending limit of the " + (g[0] + " group" if g[0] else "whole team"))
                + ": "
                + ", ".join(
                    f"{spoken(k[:-4])} {'none' if v is None else '$' + format(v, 'g')}"
                    for k, v in body.items()
                    if k.endswith("_usd")
                )
            ),
        ),
        (
            r"/api/v2/(?:runners|computers)/([^/]+)/(member-bots|revoke|restart|browser-host)",
            lambda g: (
                {
                    "member-bots": "Let a computer take members' bots"
                    if body.get("accepts")
                    else "Stop a computer taking members' bots",
                    "revoke": "Remove a computer",
                    "restart": "Restart a computer's runner",
                    "browser-host": "Make a computer the browser host"
                    if body.get("on")
                    else "Stop a computer being the browser host",
                }[g[1]]
                + " ("
                + ((c.execute("SELECT label FROM runners WHERE id=?", (g[0],)).fetchone() or {"label": g[0]})["label"])
                + ")"
            ),
        ),
        (
            r"/api/v2/credentials/([^/]+)/grants/([^/]+)/revoke",
            lambda g: "Take the stored credential “" + credential_name(g[0]) + "” away from " + grant_holder(g[1]),
        ),
        (r"/api/v2/system/update", lambda g: "Update this Tico to the newest version"),
        (
            r"/api/v2/proposals/[^/]+/decide",
            lambda g: str(body.get("decision") or "Decide").title() + " a goal proposal",
        ),
        # A plain title only: the card shows the whole message under it, and what is sent is exactly that. "Tico
        # support", never "the Tico team", which reads as a company's own team (or the company named Tico Team).
        (r"/api/v2/support/tickets", lambda g: "Report a bug to Tico support"),
        (r"/api/v2/directory(/sync|/preview)?", lambda g: "Change the people directory sync"),
        (r"/api/v2/(slack|github/app)/disconnect", lambda g: "Disconnect " + g[0].split("/")[0].title()),
        (r"/api/v2/tasks/([^/]+)/requesters/([^/]+)/delete", lambda g: "Remove a requester from this task"),
        (r"/api/v2/tasks/([^/]+)/requesters/([^/]+)", lambda g: "Change a requester on this task"),
        (
            r"/api/v2/tasks/([^/]+)/links",
            lambda g: "Remove a link from this task" if body.get("remove") else "Add a link to this task",
        ),
        (r"/api/v2/tasks/([^/]+)/links/([^/]+)", lambda g: "Remove a link from this task"),
        (
            r"/api/v2/tasks/([^/]+)/requesters",
            lambda g: (
                "Add "
                + (
                    who(body.get("actor"))
                    if body.get("actor")
                    else (body.get("name") or body.get("email") or "a contact")
                )
                + " as a requester on this task"
            ),
        ),
        (
            r"/api/v2/files/([^/]+)",
            lambda g: "Delete a file for good" if method == "DELETE" else "Change a file's listing",
        ),
        (r"/api/v2/assistant/turn-on", lambda g: "Turn the Assistant on for the team"),
        (r"/api/v2/system/usage-count/reset", lambda g: "Reset this Tico's install ID for the usage count"),
        (
            r"/api/v2/company/server-connection",
            lambda g: "Disconnect this Tico from the Tico company server" + linked_company(c),
        ),
        (
            r"/api/v2/system/storage",
            lambda g: (
                "Stop storing new files in company storage"
                + storage_place(c)
                + " (files already there are still read from it)"
            ),
        ),
        (
            r"/api/v2/system/storage/move",
            lambda g: (
                "Copy every file into company storage"
                + (
                    f", about {format(body['expect_bytes'] / 1e9, '.2g')} GB"
                    if isinstance(body.get("expect_bytes"), int)
                    else ""
                )
                + "; nothing is deleted where it was"
            ),
        ),
        (r"/api/v2/settings/turn-levels", lambda g: "Change the company's turn levels: " + values(body)),
        (
            r"/api/v2/me/tokens/([^/]+)/revoke",
            lambda g: (
                "Revoke the API token “"
                + (
                    (c.execute("SELECT label FROM human_tokens WHERE id=?", (g[0],)).fetchone() or {"label": g[0]})[
                        "label"
                    ]
                )
                + "”"
            ),
        ),
        (r"/api/v2/bots/([^/]+)/cloud-machine", lambda g: f"Change bot {bot(g[0])}'s cloud machine: " + values(body)),
        (
            r"/api/v2/bots/([^/]+)/cloud-machine/wake",
            lambda g: f"Wake bot {bot(g[0])}'s cloud machine again for its waiting work.",
        ),
        (
            r"/api/v2/bots/([^/]+)/cloud-machine/replace",
            lambda g: f"Replace bot {bot(g[0])}'s cloud machine and delete its disk. The next task starts a fresh one.",
        ),
        (
            r"/api/v2/cloud-machines/shared",
            lambda g: (
                "Replace the shared cloud machine and delete its disk. The next task starts a fresh one."
                if method == "DELETE"
                else "Change the shared cloud machine: " + values(body)
            ),
        ),
        (r"/api/v2/cloud-machines/cluster", lambda g: "Change where new cloud machines are made: " + values(body)),
        (r"/api/v2/postal/orders", lambda g: "Order a postal address for the mailbox: " + values(body)),
        (r"/api/v2/bots/([^/]+)/budget", lambda g: f"Change bot {bot(g[0])}'s run budget: " + values(body)),
        (r"/api/v2/limits", lambda g: f"Change limit ({body.get('target', 'limit')}): " + values(body)),
        (
            r"/api/v2/github/product-repos",
            lambda g: f"Create the private, empty GitHub repository {body.get('org', '')}/{body.get('name', '')}",
        ),
        (
            r"/api/v2/inbound/inboxes/([^/]+)/release",
            lambda g: (
                "Release the inbox "
                + (
                    (
                        c.execute("SELECT address FROM inbound_inboxes WHERE inbox_id=?", (g[0],)).fetchone()
                        if c.execute("SELECT 1 FROM sqlite_master WHERE name='inbound_inboxes'").fetchone()
                        else None
                    )
                    or {"address": g[0]}
                )["address"]
            ),
        ),
        (
            r"/api/v2/inbound/phone-requests",
            lambda g: f"Ask for a phone number named “{body.get('name') or 'Mobile number'}”",
        ),
        (
            r"/api/v2/inbound/phone-requests/([^/]+)/accept",
            lambda g: (
                "Accept the phone number's price: "
                + (
                    f"${body['price_micros'] / 1e6:,.2f}"
                    if isinstance(body.get("price_micros"), int)
                    else "the price shown"
                )
            ),
        ),
        (
            r"/api/v2/webhooks/([^/]+)/update",
            lambda g: webhook_update_text(g[0]),
        ),
        (
            r"/api/v2/webhooks/([^/]+)/(send|example|replay|recover|enable|resume)",
            lambda g: {
                "send": f"Send {plain_line(body.get('type') or 'an event')} to webhook “{webhook_name(g[0])}”",
                "example": f"Send an example event to webhook “{webhook_name(g[0])}”",
                "replay": f"Replay events to webhook “{webhook_name(g[0])}”",
                "recover": f"Recover failed sends for webhook “{webhook_name(g[0])}”",
                "enable": f"Enable webhook “{webhook_name(g[0])}”",
                "resume": f"Resume webhook “{webhook_name(g[0])}”",
            }[g[1]],
        ),
        (
            r"/api/v2/webhooks/([^/]+)/sends/([^/]+)/retry",
            lambda g: f"Retry a send to webhook “{webhook_name(g[0])}”",
        ),
        (
            r"/api/v2/finance/actions",
            lambda g: finance_action_text(),
        ),
    )
    rules += (
        # Any other route on one key still names it, last so every sentence above wins.
        (
            r"/api/v2/credentials/([^/]+)/(.+)",
            lambda g: (
                ("Remove something from" if method == "DELETE" else "Make a change to")
                + " the stored credential “"
                + credential_name(g[0])
                + "” ("
                + spoken(g[1].replace("/", " "))
                + ")"
            ),
        ),
    )
    for pattern, fn in rules:
        if (mm := re.fullmatch(pattern, path)) and (said := fn(mm.groups())) is not None:
            return said, diff
    return unnamed(c, method, path, bot) + (": " + values(body) if body else ""), diff


INBOX_RULES_PATH = "/api/v2/inbox/rules"


def inbox_rules_text(body):
    """The text an Inbox Rules save keeps (backend/inbox.py strips it): empty clears them."""
    return str((body or {}).get("rules") or "").strip()


def inbox_rules_revision(c, who):
    """The person's Inbox Rules as the card is written: the save refuses to run over others saved since."""
    from . import inbox

    return inbox.rules_revision(inbox.rules_of(c, who.actor)["rules"])


def own_words_summary(method, path, body):
    """The server's summary for a card whose body is the person's own words, or None. The summary goes into the
    company's audit (events, read whole by its owner), so the proposer's words for it, which may quote the text, are
    never kept: the card shows the text itself, from its body."""
    if str(method or "").upper() == "PUT" and path == INBOX_RULES_PATH:
        return "Save these Inbox Rules" if inbox_rules_text(body) else "Clear your Inbox Rules"
    return None


# Fields whose text is a name a person reads as is (a model, a title): any other text value is a setting word.
NAMED = frozenset(("model", "fallback", "provider", "name", "display_name", "title", "label", "email", "team"))


def spoken(name):
    """A field or route name as words: `thread_mode` and `go-live` read `thread mode` and `go live`."""
    return re.sub(r"[_\-]+", " ", str(name)).strip()


def automation(c, aid, deleting=False):
    """An automation as a person reads it: its name and whose it is, from the database; by its id when it is gone. A
    delete also says when it is already off, since confirming then stops nothing that runs."""
    row = (
        c.execute("SELECT name, owner_id, enabled FROM automations WHERE id=?", (aid,)).fetchone()
        if H._has_table(c, "automations")
        else None
    )
    if not row:
        return f"the automation {aid}"
    kind, _, key = str(row["owner_id"] or "").partition(":")
    owner = (
        H.actor_name(c, "human:" + key)
        if kind in ("person", "human")
        else H.actor_name(c, "bot:" + key)
        if kind == "bot"
        else ""
    )
    return (
        f"the automation “{row['name']}”"
        + (f" of {owner}" if owner else "")
        + (" (already switched off)" if deleting and not row["enabled"] else "")
    )


def unnamed(c, method, path, bot):
    """A plain line for a card whose route has no sentence of its own: what it touches, never the method and path
    (those are under the card's Details)."""
    parts = path[len("/api/v2/") :].split("/") if path.startswith("/api/v2/") else []
    verb = "Remove something from" if method == "DELETE" else "Make a change to"
    if len(parts) > 1 and parts[0] == "bots":
        return f"{verb} bot {bot(parts[1])}" + (f" ({spoken(' '.join(parts[2:]))})" if parts[2:] else "")
    if len(parts) > 1 and parts[0] == "automations":
        return f"{verb} {automation(c, parts[1])}" + (f" ({spoken(' '.join(parts[2:]))})" if parts[2:] else "")
    if len(parts) > 1 and parts[0] == "tasks":
        return f"{verb} task “{(H.task(c, parts[1]) or {}).get('title') or 'a task'}”"
    return (
        ("Remove something" if method == "DELETE" else "Make a change")
        + " in Tico"
        + (f" ({spoken(parts[0])})" if parts else "")
    )


# Body fields a proposal may never carry: each has its own explicit confirm that a card's click does not replace.
PERSON_ONLY_FIELDS = ("replace_lost_key",)

# One card for a group of Needs-you actions ("close these 20 tasks", "send back the old drafts"):
# `{"actions": [{method, path, body}, ...]}`, each a task change, comment or link, or an answer to a bot's ask, never
# anything else. One click runs them in order, each as the person through its own route, and a
# step that fails does not stop the rest.
BATCH_PATH = "/api/v2/assistant/batch"
MAX_BATCH = 100


NEEDS_CARDS = 50  # the most Confirm cards one person's Needs you lists, newest kept
# A step that only settles an ask on a task (an OK, an answer, a give): that ask is in the person's Needs you already.
LINKED_ASK = re.compile(r"/api/v2/tasks/([^/]+)/asks/([^/]+)/(?:answer|ok|give)")


def needs_cards(c, actor):
    """The Confirm cards that wait for `actor`'s own click, as Needs-you rows (kind `tico_ok`, views_needs): pending
    and proposed within CONFIRM_TTL_H, as a card older than that never runs (action_confirm), each with `expires_at`.
    `asks` is the (task, requirement) of every step when each step only settles an ask on a task, else None: such a
    card stands for those asks, and is listed only when they are not. Only the owner's: nobody else's card is read."""
    if not H._has_table(c, "assistant_actions"):
        return []
    rows = c.execute(
        "SELECT id, conversation_id, summary, description, path, body, proposer, created_at FROM assistant_actions "
        "WHERE owner=? AND status='pending' AND created_at>=? ORDER BY created_at DESC LIMIT ?",
        (actor, H.shift(H.now(), hours=-CONFIRM_TTL_H), NEEDS_CARDS),
    ).fetchall()
    shown = _card_messages(c, rows)
    out = []
    for row in rows:
        paths = [row["path"]]
        if row["path"] == BATCH_PATH:
            try:
                paths = [str(s.get("path") or "") for s in json.loads(row["body"] or "{}").get("actions") or ()]
            except (TypeError, ValueError, AttributeError):
                paths = []
        linked = [list(m.groups()[:2]) for p in paths if (m := LINKED_ASK.fullmatch(route_policy.strict_path(p) or ""))]
        out.append(
            {
                "id": row["id"],
                "message_id": shown.get(row["id"]),
                "summary": row["summary"],
                "description": row["description"] or "",
                "proposer": row["proposer"] or "assistant",
                "conversation_id": row["conversation_id"],
                "created_at": row["created_at"],
                "expires_at": H.shift(row["created_at"], hours=CONFIRM_TTL_H),
                "asks": linked if paths and len(linked) == len(paths) else None,
            }
        )
    return out


def _card_messages(c, rows):
    """{card id: its own message in its chat}: the first message of the card's chat, from when it was proposed on, whose
    refs name it (`action`), for every card in one read on the messages' `action` index, not one read a card."""
    wanted = {row["id"]: row for row in rows if row["conversation_id"]}
    out = {}
    for part in H.chunks(list(wanted)):
        for found in c.execute(
            "SELECT id, conversation_id, created_at, json_extract(refs,'$.action') FROM messages "
            f"WHERE json_extract(refs,'$.action') IN ({','.join('?' * len(part))}) ORDER BY created_at, rowid",
            part,
        ):
            card = wanted.get(found[3])
            if card is None or found[3] in out:
                continue
            if found[1] == card["conversation_id"] and found[2] >= card["created_at"]:
                out[found[3]] = found[0]
    return out


def _needs_moved(c, *people):
    """A `needs` row for each card owner: a Confirm card came, or was settled, in their Needs you."""
    from . import events

    events.needs_moved(c, people, "tico_ok")


def batch_steps(body, proposer="assistant"):
    """The steps of a bulk card, checked, or a 422. A page chat's card (`page:<page>`) holds only its page's one route
    (backend/page_chat_cards.py)."""
    steps = body.get("actions") if isinstance(body, dict) and set(body) == {"actions"} else None
    from . import page_chat_cards

    if page_chat_cards.proposer_page(proposer):
        return page_chat_cards.steps_of(page_chat_cards.proposer_page(proposer), steps)
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_BATCH:
        raise Problem(
            "operation", f"A bulk card carries only `actions`: 1 to {MAX_BATCH} task changes, comments or links", 422
        )
    out = []
    for step in steps:
        if not isinstance(step, dict) or set(step) - {"method", "path", "body"}:
            raise Problem("operation", "Each action is {method, path, body}", 422)
        method, path, sent = (
            str(step.get("method") or "POST"),
            route_policy.strict_path(step.get("path")),
            step.get("body") or {},
        )
        if (
            not isinstance(sent, dict)
            or not instructed_route(method, path, sent)
            or any(f in sent for f in PERSON_ONLY_FIELDS)
        ):
            raise Problem(
                "operation",
                "A bulk card holds only task changes, comments and links, "
                "answers to bots' asks, automation changes (PATCH /api/v2/automations/<id>) and org rules "
                "(POST /api/v2/rules, /api/v2/rules/<id>/retire); propose anything else on its own",
                422,
            )
        out.append({"method": method, "path": path, "body": {k: v for k, v in sent.items() if k != "on_behalf_of"}})
    return out


def keep_rows(c, row, drop):
    """The person dropped rows from a page card (`drop`, their indexes) before Confirm: the card keeps only the rest, in
        its steps, its lines and its words ("Add 3 goals"), so a dropped row can never run and the card and its record name only
    what ran. Only a page card's rows are dropped; at least one is kept."""
    from . import page_chat_cards

    steps = (json.loads(row["body"] or "{}") or {}).get("actions") if row["path"] == BATCH_PATH else None
    if not page_chat_cards.proposer_page(row.get("proposer")) or not isinstance(steps, list):
        raise Problem("drop", "Only a page card's rows can be dropped", 422)
    if any(i >= len(steps) for i in drop):
        raise Problem("drop", f"This card has {len(steps)} rows", 422)
    if len(drop) >= len(steps):
        raise Problem("drop", "Keep at least one row, or Cancel the card", 422)
    lines = json.loads(row.get("diff") or "[]")
    kept = [s for i, s in enumerate(steps) if i not in drop]
    row["body"] = json.dumps({"actions": kept})
    row["diff"] = json.dumps([d for i, d in enumerate(lines) if i not in drop] if len(lines) == len(steps) else lines)
    row["summary"], row["description"] = page_chat_cards.words(kept, row["owner"], decided=True)
    c.execute(
        "UPDATE assistant_actions SET body=?, diff=?, summary=?, description=? WHERE id=?",
        (row["body"], row["diff"], row["summary"], row["description"], row["id"]),
    )


def teammate(who):
    """Whether the caller may take a waiting Confirm card back: any signed-in person or bot of the company. Confirming
    stays the card owner's own click (`/confirm`); withdrawing only stops it."""
    return who.role in ("owner", "human", "bot")


def _normalized_confirm_body(method, raw):
    """Canonical JSON body for Confirm-card dispatch binding (strips confirm-stripped fields; empty for DELETE)."""
    if method == "DELETE":
        return {}
    parsed = raw
    if isinstance(raw, (bytes, str)):
        if not raw or (isinstance(raw, bytes) and not raw.strip()) or (isinstance(raw, str) and not raw.strip()):
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
    if parsed is None:
        return {}
    if isinstance(parsed, dict):
        return {k: v for k, v in parsed.items() if k not in PERSON_ONLY_FIELDS and k != "on_behalf_of"}
    return parsed


def _confirmed_target(row, step=None):
    """Resolve the exact (method, path, expected_body) for a running Confirm card (or one indexed batch step)."""
    if row["path"] == BATCH_PATH:
        try:
            steps = (json.loads(row["body"] or "{}") or {}).get("actions") or []
        except ValueError:
            return None
        if step is None or not isinstance(step, int) or step < 0 or step >= len(steps):
            return None
        item = steps[step]
        if not isinstance(item, dict):
            return None
        sm = str(item.get("method") or "POST")
        sp = str(item.get("path") or "")
        sb = _normalized_confirm_body(sm, item.get("body") or {})
        return (sm, sp, sb)
    if step is not None:
        return None
    rm = str(row["method"] or "")
    rp = str(row["path"] or "")
    rb = _normalized_confirm_body(rm, row["body"] or "{}")
    return (rm, rp, rb)


def covers(row, method, path, step=None):
    """Whether a confirmed proposal covers this request: its own operation, or the exact indexed step of a bulk card."""
    target = _confirmed_target(row, step=step)
    if not target:
        return False
    return target[0] == method and target[1] == path


def matches_confirmed_body(c, aid, step, method, path, raw_body):
    """Verify that a confirmed Confirm-card dispatch carries the exact normalized body stored on the card/step."""
    row = c.execute(
        "SELECT method,path,body FROM assistant_actions WHERE id=? AND status='running'",
        (aid,),
    ).fetchone()
    if not row:
        return False
    target = _confirmed_target(dict(row), step=step)
    if not target or target[0] != method or target[1] != path:
        return False
    actual = _normalized_confirm_body(method, raw_body)
    if actual is None or target[2] is None:
        return False
    return actual == target[2]


# Where a task is and who has it are not field edits (models.TaskUpdate): a card that says close, done or a new owner goes
# through the task's own route, /move or /owner, as that route's body.
_MOVES = {"closed": "closed", "done": "done", "open": "reopen", "reopen": "reopen"}


def runnable(c, method, path, body):
    """A task change as the routes take it: `(path, body)`. A close, a done or a new owner on `POST /api/v2/tasks/{id}`
    (`{"close": true}`, `{"status": "closed"}`, `{"owner": ...}`, as cards were written) goes to `/move` or `/owner`;
    a card that also edits fields is refused, one change per card. It carries the version the Assistant saw: one
    without it is refused, never given the task's version now, or a change made from an older read would pass over
    changes made since."""
    m = re.fullmatch(r"/api/v2/tasks/([^/]+)(/move|/owner|/done)?", path or "")
    if method != "POST" or not m or m.group(1) in ("dry-run", "move") or not isinstance(body, dict):
        return path, body
    if body.get("version") is None:
        raise Problem(
            "version", "A task change carries the version you saw: add it (`tico task show <id>` prints it)", 422
        )
    if m.group(2):
        return path, body
    to = "closed" if body.get("close") else _MOVES.get(str(body.get("status") or ""))
    if not to and "owner" not in body:
        return path, body
    rest = {k for k in body if k not in ("close", "status", "owner", "why", "note", "version", "on_behalf_of")}
    if rest or (to and "owner" in body):
        raise Problem(
            "one_change",
            "A card changes one thing on a task: propose the field edits, the move and the new owner as separate steps",
            422,
        )
    why = {"why": body.get("why") or body.get("note")} if body.get("why") or body.get("note") else {}
    task = "/api/v2/tasks/" + m.group(1)
    if to:
        return task + "/move", {"to": to, **why, "version": body["version"]}
    return task + "/owner", {"owner": body["owner"], **why, "version": body["version"]}


# Paths a card stored before the old spellings went may hold, and the route each now answers as.
_SAVED_SPELLINGS = (
    (re.compile(r"/api/v2/access/people/([^/]+)"), r"/api/v2/access/humans/\1"),
    (re.compile(r"/api/v2/goal-proposals/(turned-down|[^/]+/decide)"), r"/api/v2/proposals/\1"),
    (re.compile(r"/api/v2/runners/([^/]+)/inbox-only"), r"/api/v2/computers/\1/inbox-only"),
)


def saved_spelling(path):
    """A stored card's path as its route is spelled now, so a card proposed under an old spelling is checked and sent
    as the route that answers it; any other path is returned as it is."""
    for old, new in _SAVED_SPELLINGS:
        found = old.fullmatch(path) if isinstance(path, str) else None
        if found:
            return found.expand(new)
    return path


def runnable_step(c, step):
    """One step of a bulk card, made runnable (`runnable`): its path may change with its body."""
    path, body = runnable(c, step.get("method") or "POST", step.get("path"), step.get("body") or {})
    return {**step, "path": path, "body": body}


def refuse_unrunnable(routes, method, path, body):
    """Refuse a card's body the route itself would refuse, as a direct call is (422, field names and reasons, never the
    value): a card keeps its body and shows it back, so a field the route has no place for (a key sent with a
    providers change) would otherwise be stored and echoed. An unknown field is refused even where the model ignores
    extras. A route that reads its own body has no model to check here; secret names are still checked by the caller."""
    from fastapi.routing import APIRoute
    from pydantic import BaseModel

    route = next(
        (
            r
            for r in routes or ()
            if isinstance(r, APIRoute) and method in r.methods and r.path_regex.fullmatch(path or "")
        ),
        None,
    )
    field = getattr(route, "body_field", None)
    if field is None:
        return
    _, errors = field.validate(body, {}, loc=("body",))
    model = field.field_info.annotation
    if not errors and isinstance(model, type) and issubclass(model, BaseModel) and isinstance(body, dict):
        known = {n for name, f in model.model_fields.items() for n in (name, f.alias) if n}
        errors = [{"loc": ("body", k), "msg": "Extra inputs are not permitted"} for k in body if k not in known]
    if errors:
        raise Problem(
            "validation", "; ".join(".".join(str(part) for part in e["loc"]) + ": " + e["msg"] for e in errors), 422
        )


def create_proposal(
    c,
    settings,
    who,
    room,
    proposer,
    summary,
    method,
    path,
    body,
    asked=None,
    what=None,
    routes=None,
    shown=None,
    why="",
    read_back=False,
    line=None,
    comment=None,
    own_click=False,
):
    """One pending action for `who` to confirm, and its card in `room`, written by the bot that proposed it.

    The Assistant proposes what its turn may not do on its own; Agent Ops proposes what a person asked it for
    that always needs their own click (adding people, roles, shared credentials, a computer that does not
    take members' bots). Either way only the person's own confirm runs it, as them. `shown`: the card's lines, when the
    route that asks says what changes in safer words than the body (a destination by scheme, host and port only).
    `read_back`: the goal read-back's own card (backend/goal_routes.py), the only card that may name its save.
    `line`: the card's line in a thread others read too (backend/comment_cards.py), instead of "Needs your OK: ...", which
    only its owner can open. `comment`: the person's comment on a task the card was made from (its own card in that
    thread: another comment gets another). `own_click`: a comment card for what only the person does themselves
    (comment_cards.OWN), whose tap is their own click (backend/auth.py)."""
    from . import comment_cards

    own_click = bool(own_click and comment and method == "POST" and comment_cards.OWN.fullmatch(path or ""))
    path = route_policy.strict_path(path)
    # What only the person does, signed in, that their own Assistant may still put on a card for their own tap
    # (route_policy `person_tap`): only on the person's own words, with its warning, and run only by their tap.
    tap = "" if comment else route_policy.person_tap_warning(method, path, body) if proposer == "assistant" else ""
    if tap:
        require_own_words(c, who, asked)
    from . import goal_read_back

    if not read_back and goal_read_back.SAVE_ROUTE.fullmatch(path or ""):
        raise Problem(
            "operation",
            "A goal read-back's save is put on a card only by the read-back itself (`tico goal read-back`)",
            422,
        )
    if not own_click and not valid_operation(method, path, settings, proposer):
        raise Problem(
            "operation",
            "That is not something that can be proposed: it is not on the list of routes a person confirms",
            422,
        )
    if any(field in (body or {}) for field in PERSON_ONLY_FIELDS):
        raise Problem(
            "operation", "Replacing a lost key is confirmed by a person directly, never through a proposal", 422
        )
    if (
        method == "PATCH"
        and path == "/api/v2/limits"
        and isinstance(body, dict)
        and body.get("target") in ("alerts_company", "alerts_me")
    ):
        raise Problem(
            "operation", "Phone alert caps are changed by the person directly in Limits, never through a proposal", 422
        )
    if not own_click and not tap and route_policy.agent_ops_person_only(method, path, body):
        raise Problem(
            "operation",
            "Only the person does this themselves in Tico; it cannot be proposed on a card",
            422,
        )
    if method == "POST" and path == "/api/v2/finance/actions" and route_policy.refine_finance_actions(body) == "person":
        raise Problem(
            "operation",
            "Only the person does this themselves in Tico; it cannot be proposed on a card",
            422,
        )
    if proposer == "assistant" and not tap and not route_policy.is_assistant_direct_proposable(method, path):
        # A setting the Assistant puts on a card is one catalogue entry's body, and never a person-only one.
        from . import settings_catalog

        found = settings_catalog.stored_class(c, method, path, body if isinstance(body, dict) else None)
        if not found or found[2] == "person":
            raise Problem(
                "operation",
                "A setting on a card is one setting from the catalogue (`tico settings find`) "
                "that is not the person's own to change in Settings",
                422,
            )
    if check := CARD_CHECKS.get(path):
        # The person approves the exact text, so it must be one the route will take: no card for a support message
        # that would fail (too long, control characters) only after the click.
        check(body or {})
    body = {k: v for k, v in (body or {}).items() if k != "on_behalf_of"}
    summary = own_words_summary(method, path, body) or summary
    if path == BATCH_PATH:
        body = {"actions": [runnable_step(c, s) for s in batch_steps(body, proposer)]}
    else:
        path, body = runnable(c, method, path, body)
    if str(method or "").upper() == "PUT" and path == INBOX_RULES_PATH and isinstance(body, dict):
        body = {**body, "expected_revision": inbox_rules_revision(c, who)}
    if routes is not None:
        refuse_unrunnable(routes, method, path, body)
        # A bulk card's own model takes any step body: each step is checked against its own route, and one refused
        # step refuses the whole card.
        for s in body["actions"] if path == BATCH_PATH else ():
            refuse_unrunnable(routes, s["method"], s["path"], s["body"])
    require_addressed(c, who, path, body)
    # In an Assistant thread the same card is the same card in that thread: another thread gets its own to click.
    in_thread = (room or {}).get("scope") == rooms.PERSONAL and (room or {}).get("room_key") == rooms.ASSISTANT_ROOM
    # A comment's card is that comment's, in its task's thread: a retry of the same call from it is the same card, and
    # another comment, or another task's, gets its own.
    scoped = " AND conversation_id=?" if in_thread or comment else ""
    scoped += " AND json_extract(delegation_origin, '$.cited')=?" if comment else ""
    same = c.execute(
        "SELECT * FROM assistant_actions WHERE owner=? AND status='pending' AND method=? AND path=? "
        "AND body=? AND proposer=?" + scoped,
        (
            who.actor,
            method,
            path,
            json.dumps(body),
            proposer,
            *((room["id"],) if in_thread or comment else ()),
            *((comment,) if comment else ()),
        ),
    ).fetchone()
    if same:
        # The same card again is the same card: a retried command never leaves two to click.
        return {"action": action_view(dict(same), c), "message_id": None, "repeated": True}
    admins = tuple(
        getattr(settings, "credential_admins", ()) or ()
    )  # who may see a key's name on the card (backend/api_tools.py `visible`)
    said, diff = describe(c, method, path, body, who, admins)
    if not what and (m := re.fullmatch(r"/api/v2/bots/([^/]+)/repositories", path)) and method == "PUT":
        # What confirming does, from the change tried as this person and rolled back, not read off the request.
        from .repositories import preview_change

        what = preview_change(c, settings, who.actor, m.group(1), body)
    what = what or said  # a route that tried the change first says what it does (backend/repositories.py)
    if tap:
        # The card says what it acts on (`describe`) and, in one line, what happens at once or can't be undone.
        what = what.rstrip(". ") + ". " + tap + "."
    if why:
        # Server facts after the title, in view before Confirm: the work the proposer was doing and why it needs this
        # person (backend/agent_ops_act.py card_why).
        what = what.rstrip(". ") + ". " + why
    if path == BATCH_PATH:
        # One line per step: what it does to which task, and the fields it changes.
        diff = groups(c, body["actions"])
        for s in body["actions"]:
            step_line, changes = describe(c, s["method"], s["path"], s["body"], who, admins)
            fields = changes or [{"field": k, "new": v} for k, v in s["body"].items()]
            diff.append(
                {
                    "field": step_line,
                    "new": ", ".join(f"{d['field']}: {d['new']}" for d in fields if d["field"] != "version"),
                }
            )
    elif not re.fullmatch(r"/api/v2/tasks/[^/]+", path):
        # The card lists every field the request carries, so nothing that runs is missing from what is confirmed.
        # (A task update lists what changes: its old and new values; an Inbox Rules card's guard is no change.)
        diff = [{"field": k, "new": v} for k, v in body.items() if (path, k) != (INBOX_RULES_PATH, "expected_revision")]
    if shown is not None:
        diff = shown
    verified_cited = str((H.DELEGATION.get() or {}).get("cited") or "")
    if not verified_cited and asked and getattr(who, "via", "") == "assistant":
        try:
            verified_cited = str((instruction(c, who, asked) or {}).get("cited") or "")
        except Problem:
            verified_cited = ""
    # A comment's card and a person's tap card say so whatever the request carried: their tap reads it (`own_click`).
    origin = (None if comment or tap else H.DELEGATION_ORIGIN.get()) or H.make_delegation_origin(
        principal=who.actor,
        delegate=(
            ("bot:" + proposer) if proposer and not str(proposer).startswith(("bot:", "page:")) else str(proposer or "")
        ),
        via="botops" if proposer == "botops" else "assistant" if proposer == "assistant" else "page_chat",
        # A comment's card says so (its decline, its tap: comment_cards), and cites that comment.
        kind=(comment_cards.OWN_KIND if own_click else comment_cards.KIND)
        if comment
        else TAP_KIND
        if tap
        else "proposed",
        cited=comment or verified_cited,
        attempt_id=str(H.RUN.get() or getattr(who, "attempt_id", "") or ""),
        confirmed=False,
    )
    if tap:
        # What the card acts on as it is now: its tap runs only while it is the same (`stale_tap`).
        origin = {**origin, "target": json.loads(json.dumps(tap_target(c, settings, method, path, body), default=str))}
    row = {
        "id": H.new_id(),
        "owner": who.actor,
        "conversation_id": room["id"],
        "summary": summary,
        "method": method,
        "path": path,
        "body": json.dumps(body),
        "status": "pending",
        "proposed_via": proposer,
        "created_at": H.now(),
        "description": what,
        "diff": json.dumps(diff, default=str),
        "proposer": proposer,
        "delegation_origin": json.dumps(origin),
    }
    c.execute(
        "INSERT INTO assistant_actions(id,owner,conversation_id,summary,method,path,body,status,"
        "proposed_via,created_at,description,diff,proposer,delegation_origin) VALUES(:id,:owner,:conversation_id,"
        ":summary,:method,:path,:body,:status,:proposed_via,:created_at,:description,:diff,:proposer,"
        ":delegation_origin)",
        row,
    )
    _needs_moved(c, who.actor)  # it waits in their Needs you (`tico_ok`) until they click or it expires
    bot = speaker(c, settings, room, proposer)
    card = H._write_message(
        c,
        "bot:" + bot,
        who.actor,
        line or "Needs your OK: " + summary,
        room,
        "say",
        {"assistant": True, "action": row["id"]},
        None,
        None,
        delivered_at=H.now(),
    )
    H.event(
        c,
        who.actor,
        "assistant.action.proposed",
        row["id"],
        {
            "summary": summary[:200],
            "method": method,
            "path": path,
            "proposer": proposer,
            "delegation_origin": origin,
        },
    )
    return {"action": action_view(row, c), "message_id": card["id"]}


# ------------------------------------------------------------------ the room
def speaker(c, settings, room, proposer):
    """The bot that says a card and its result in `room`: the room's bot for the Assistant, the page's owner in the
    person's chat with it for a page card (`page:<page>`), else the proposer itself (Agent Ops)."""
    from . import page_chat_cards

    if not proposer or proposer == "assistant":
        return room_bot(settings, room)
    if page_chat_cards.proposer_page(proposer):
        return page_chat_cards.writer(c, room) or room_bot(settings, room)
    return proposer


def room_bot(settings, room):
    """The bot that talks in this person's own room: the Assistant."""
    return settings.assistant_bot


def find_room(c, actor):
    """The person's Main Assistant thread, or None (rooms.main_assistant_room)."""
    return rooms.main_assistant_room(c, actor)


def find_room_id(c, actor):
    """The id of `find_room`, or None."""
    return rooms.main_assistant_id(c, actor)


def own_room(c, who, conversation_id):
    """Whether this conversation is one of the caller's own Assistant threads (and the caller is a person)."""
    if not conversation_id or who.role not in ("owner", "human") or who.via:
        return False
    room = H.conversation(c, conversation_id)
    return bool(
        room
        and room.get("scope") == rooms.PERSONAL
        and room.get("owner_id") == who.actor
        and room.get("room_key") == rooms.ASSISTANT_ROOM
        and not room.get("closed_at")
        and not room.get("deleted_at")
    )


def open_room(c, actor, bot, subject="Assistant", allow_held=False):
    """A new Assistant room for the person: Main when they have none, else a thread beside it."""
    return H.open_conversation(
        c,
        actor,
        [actor, "bot:" + bot],
        kind="chat",
        subject=subject,
        scope=rooms.PERSONAL,
        owner_actor=actor,
        room_key=rooms.ASSISTANT_ROOM,
        allow_held=allow_held,
    )


def ensure_room(c, actor, bot, allow_held=False):
    """The person's Main Assistant thread, opened if missing. Looked for again inside the caller's write, which is the
    only writer, so two are never opened at once. `allow_held`: open it for a paused Assistant too (a system line that
    must land, backend/task_effects.py report back)."""
    return find_room(c, actor) or open_room(c, actor, bot, allow_held=allow_held)


def thread_room(c, settings, who, thread=None, create=True):
    """The Assistant thread a person's request names: `thread`, which must be one of their own open ones (403
    otherwise), or Main (`chat_room`)."""
    if not thread:
        return chat_room(c, settings, who, create=create)
    if not own_room(c, who, thread):
        raise Problem("forbidden", "Use one of your own Assistant threads", 403)
    return H.conversation(c, thread)


def turn_room(c, settings, who):
    """Where a person's Assistant turn puts what it makes for them (a Confirm card): the Assistant thread the turn runs
    in, or Main for anything else (a background run, a call)."""
    row = (
        c.execute(
            "SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (who.attempt_id,),
        ).fetchone()
        if who.attempt_id
        else None
    )
    root = rooms.assistant_root(c, row["conversation_id"]) if row else None
    if root and root.get("owner_id") == who.actor and not root.get("deleted_at"):
        return root
    return chat_room(c, settings, who)


# ------------------------------------------------------------------ one Assistant for everyone (docs/assistant.md)
# Every person, the owner included, has one chat: their Assistant. The Librarian, Agent Ops, the Rules Owner and the
# Tools Owner are helpers it hands work to (`HELPERS`, backend/app.py task_create).
# The Tools Owner works a Tools change it was handed with the person's rights (backend/tools_delegation.py).
HELPERS = ("botops", "librarian", H.RULES_OWNER, H.TOOLS_OWNER)


def chat_bot(c, settings, who):
    """The bot this person talks to in their own chat: the Assistant, for everyone."""
    return settings.assistant_bot


def chat_name(c, settings, bot):
    return settings.assistant_name


def chat_room(c, settings, who, create=True):
    """This person's own Assistant room, opened with `create`."""
    return ensure_room(c, who.actor, settings.assistant_bot) if create else find_room(c, who.actor)


def morning_items(items):
    """A stable hash of the items (task, file or page ids) a morning message names, deduped and in any order; None
    when it names none: such a message is never held back as a repeat."""
    named = sorted({item.strip() for item in items or ()} - {""})
    return digest("\n".join(named))[:16] if named else None


def last_morning_items(c, actor):
    """The items hash of the last morning message `actor` was sent in the last MORNING_LOOKBACK_DAYS, from its audit row
    (`assistant.morning`), or None. Read newest first on events_actor_action_created, within the window: at most a
    month of this person's rows of that action, and usually the newest few. A row without a hash (no items, or from
    before they were kept) matches nothing."""
    since = H.shift(H.now(), days=-MORNING_LOOKBACK_DAYS)
    row = c.execute(
        "SELECT json_extract(detail,'$.items') FROM events WHERE action='assistant.morning' AND created_at>=? "
        "AND actor=? ORDER BY created_at DESC LIMIT 1",
        (since, actor),
    ).fetchone()
    return row[0] if row else None


def morning_day():
    """The company day a morning message is for: today's date on the company's clock (updates.ZONE, the zone the update
    ladder and the automations read, not UTC), and the UTC instant that day ends, when the next one may go."""
    from .updates import ZONE

    local = H.parse_ts(H.now()).astimezone(ZONE)
    ends = datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=ZONE)
    return local.date().isoformat(), ends.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def availability(c, settings, who):
    slug = chat_bot(c, settings, who)
    bot = H.bot(c, slug)
    state = bot["state"] if bot else "missing"
    return {
        "available": state == "active",
        "state": state,
        "bot": slug,
        "name": chat_name(c, settings, slug),
        **({"live_voice": True} if state == "active" and live_voice.enabled(settings) else {}),
        "can_turn_on": who.role == "owner" and state != "active" and state not in ("quarantined",),
    }


# A repository card stored before its route had a sentence: titled "PUT /api/v2/bots/x/repositories", its summary
# "Set X's repository access to chosen. This stops: …" (backend/repositories.py before the plain wording).
OLD_REPO_SUMMARY = re.compile(r"Set .+'s repository access to (own|all|chosen)\b")


def comment_cards_listed():
    """The diff fields a comment card lists for its owner alone (backend/comment_cards.py LISTED)."""
    from . import comment_cards

    return comment_cards.LISTED


def comment_card(origin):
    """Whether a stored card's origin is a person's comment on a task (backend/comment_cards.py)."""
    from . import comment_cards

    return isinstance(origin, dict) and origin.get("kind") in (comment_cards.KIND, comment_cards.OWN_KIND)


def own_click(row, path=None):
    """Whether a stored card's tap is the person's own click: a comment's card for what only they do themselves
    (comment_cards.OWN), or the Assistant's card for what only they do signed in (`person_tap`), made so by the server
    (create_proposal), never by what a bot sent."""
    from . import comment_cards

    origin = row.get("delegation_origin")
    origin = json.loads(origin) if isinstance(origin, str) and origin else origin
    return person_tap(row, path) or (
        isinstance(origin, dict)
        and origin.get("kind") == comment_cards.OWN_KIND
        and row.get("method") == "POST"
        and bool(comment_cards.OWN.fullmatch(path or row.get("path") or ""))
    )


# A card the Assistant made for what only the person does signed in (route_policy `person_tap`): its tap runs as them,
# from their own signed-in session only (credentials.signed_in_person: never a personal token, support, view-as or a
# bot), through the route's own checks.
TAP_KIND = "person_tap"


TAP_SIGNED_IN = "Only you can do this, signed in to Tico yourself: not with an API token or through someone else"


def signed_in_person(who):
    from .credentials import signed_in_person as signed_in

    # The server's local owner token is a bearer like a personal token (auth.py `local_bearer`), not a session.
    return signed_in(who) and not getattr(who, "view", None) and not getattr(who, "local_bearer", False)


def linked_company(c):
    """`, for <company>`: the company this server is linked to now (backend/company_server.py), or ''."""
    from . import company_server

    company = (company_server.view(c) or {}).get("company") or {}
    return ", for " + plain_line(str(company["name"])) if isinstance(company, dict) and company.get("name") else ""


def storage_place(c):
    """` at <bucket/prefix>`: the company storage new files go to now (backend/company_storage.py), or ''."""
    row = c.execute("SELECT bucket,prefix FROM company_storage WHERE active=1").fetchone()
    return " at " + plain_line(row["bucket"] + ("/" + row["prefix"] if row["prefix"] else "")) if row else ""


def _person_stamp(c, pid):
    """A person as a tap card names them: their address (Admins and the owner are kept by address), and the last
    time someone at this id was removed or changed address, so a person added again at the same id is not the one the
    card named."""
    row = H.human(c, pid) or {}
    last = c.execute(
        "SELECT id FROM events WHERE target=? AND action IN ('person.removed','person.email_changed') "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (pid,),
    ).fetchone()
    return {"id": pid, "email": str(row.get("email") or "").lower(), "since": last["id"] if last else ""}


def tap_target(c, settings, method, path, body):
    """What a person's tap card acts on, as it is when the card is made: its tap runs only while it is still the same
    (Guard C, the Security Owner's 8 Dec decision). A team made again with the same name, an Admin's or new owner's
    address changed, another storage place or another company link each make the card stale."""
    body = body if isinstance(body, dict) else {}
    if method == "DELETE" and (m := re.fullmatch(r"/api/v2/groups/([^/]+)", path or "")):
        from . import groups

        last = c.execute(
            "SELECT id FROM events WHERE target=? AND action IN ('group.created','group.deleted') "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (m.group(1),),
        ).fetchone()
        return {"team": m.group(1), "name": groups.names(c).get(m.group(1)), "since": last["id"] if last else ""}
    if method == "DELETE" and (m := re.fullmatch(r"/api/v2/humans/([^/]+)", path or "")):
        return {"person": _person_stamp(c, m.group(1))}
    if method == "POST" and (m := re.fullmatch(r"/api/v2/access/humans/([^/]+)", path or "")):
        from . import access as Access

        person = _person_stamp(c, m.group(1))
        return {"person": person, "admin": person["email"] in Access.load_access(c, settings)["admins"]}
    if method == "POST" and path == "/api/v2/access/owner":
        from . import access as Access

        owner = Access.load_owner(c, settings)
        to = _person_stamp(c, str(body.get("person") or ""))
        return {"owner": owner["email"], "revision": owner["revision"], "to": to}
    if method == "DELETE" and path == "/api/v2/system/storage":
        row = c.execute("SELECT id,bucket,prefix FROM company_storage WHERE active=1").fetchone()
        return {"storage": dict(row) if row else None}
    if method == "DELETE" and path == "/api/v2/company/server-connection":
        from . import company_server

        view = company_server.view(c) or {}
        return {"company": view.get("company"), "connected_at": view.get("connected_at")}
    return {}


def stale_tap(c, settings, row, path, body):
    """The reason a person's tap card no longer acts on what it named (`tap_target`), or ''."""
    origin = row.get("delegation_origin")
    origin = json.loads(origin) if isinstance(origin, str) and origin else origin
    if not isinstance(origin, dict) or "target" not in origin:
        return "This card was made before it named what it acts on; ask again"
    if origin["target"] != json.loads(json.dumps(tap_target(c, settings, row["method"], path, body), default=str)):
        return "What this card acts on changed since it was proposed; ask again"
    return ""


def person_tap(row, path=None):
    """Whether a stored card is the Assistant's card for what only the person does signed in (`TAP_KIND`), and its
    route is still one (`route_policy.person_tap_warning`)."""
    origin = row.get("delegation_origin")
    origin = json.loads(origin) if isinstance(origin, str) and origin else origin
    if not isinstance(origin, dict) or origin.get("kind") != TAP_KIND or row.get("proposer") != "assistant":
        return False
    try:
        body = json.loads(row.get("body") or "{}")
    except ValueError:
        return False
    return bool(route_policy.person_tap_warning(row.get("method"), path or row.get("path"), body))


def require_own_words(c, who, asked):
    """A card for what only the person does signed in is made on their own words only: their own call, or their
    Assistant's run on the message of theirs it cites (`instruction`), never its background run or another bot."""
    if who.is_person_self() and not who.attempt_id:
        return
    if who.via == "assistant" and (instruction(c, who, asked or "turn") or {}).get("cited"):
        return
    raise Problem("operation", "This goes on a card only when the person asks for it in their own words", 422)


def action_view(row, c=None):
    result = json.loads(row["result"]) if row.get("result") else None
    origin_raw = row.get("delegation_origin")
    origin = json.loads(origin_raw) if isinstance(origin_raw, str) and origin_raw else origin_raw
    view = {
        "id": row["id"],
        "owner": row["owner"],
        "conversation_id": row["conversation_id"],
        "summary": row["summary"],
        "method": row["method"],
        "path": row["path"],
        "body": json.loads(row["body"] or "{}"),
        "status": row["status"],
        "proposed_via": row["proposed_via"],
        "proposer": row.get("proposer") or row["proposed_via"],
        "created_at": row["created_at"],
        "decided_at": row.get("decided_at"),
        "description": row.get("description") or "",
        "diff": json.loads(row.get("diff") or "[]"),
        "result": result,
        # A tap card's `target` (`tap_target`) is the server's own check, not part of what the card shows.
        **(
            {
                "delegation_origin": {k: v for k, v in origin.items() if k != "target"}
                if isinstance(origin, dict)
                else origin
            }
            if origin is not None
            else {}
        ),
    }
    if comment_card(origin):
        # Its own list, for its owner (who alone reads this view): the sub-tasks it closes too, or the file by name.
        view["listed"] = [f"{d['field']}: {d['new']}" for d in view["diff"] if d.get("field") in comment_cards_listed()]
        if "closes_too" in view["body"]:
            view["decline"] = "Keep open"  # turning a comment's close down leaves the task open
    if c is not None and str(view["proposer"] or "").startswith("page:") and view["conversation_id"]:
        # A page card is said by the page's owner in the person's chat with it, by its name.
        from . import page_chat_cards

        bot = page_chat_cards.writer(c, H.conversation(c, view["conversation_id"]))
        if bot:
            view["by_name"] = H.actor_name(c, "bot:" + bot)
    m = re.fullmatch(r"/api/v2/bots/([^/]+)/repositories", view["path"] or "")
    if m and c is not None:
        # Read again from what the stored request sends (never a guess at what it would do today), and its old line,
        # which reads the mode word as English, only under the card's Details.
        if not view["description"] or re.match(r"(GET|POST|PUT|PATCH|DELETE) /", view["description"]):
            from .repositories import plain_request

            view["description"] = plain_request(
                (H.resolve_bot(c, m.group(1)) or {}).get("display_name") or m.group(1), view["body"]
            )
        if OLD_REPO_SUMMARY.match(view["summary"] or ""):
            view["original_summary"], view["summary"] = view["summary"], ""
    return view


def actions_for(c, actor, ids):
    if not ids:
        return {}
    rows = c.execute(
        "SELECT * FROM assistant_actions WHERE owner=? AND id IN (%s)" % ",".join("?" * len(ids)), (actor, *ids)
    ).fetchall()
    return {row["id"]: action_view(dict(row), c) for row in rows}


# ------------------------------------------------------------------ the confirm path's helpers
SHOWN_ONCE = {
    "/api/v2/enrollments": ("code", "expires_at", "operator"),
    "/api/v2/me/tokens": ("token", "id", "label", "expires_at"),
}


def shown_once(response, fields):
    try:
        payload = response.json()
    except ValueError:
        return None
    return {k: payload.get(k) for k in fields} if isinstance(payload, dict) and payload.get(fields[0]) else None


def outcome(response):
    """Only the status and an error's detail are kept: an answer's body may hold a secret."""
    if response.status_code < 400:
        return {"status_code": response.status_code, "error": None}
    detail = None
    try:
        payload = response.json()
        if isinstance(payload, dict):
            # Either {"error": {"code", "detail"}} or a refusal's flat {"error": code, "detail": words}.
            error = payload.get("error")
            detail = error.get("detail") if isinstance(error, dict) else payload.get("detail") or error
    except ValueError:
        pass
    return {"status_code": response.status_code, "error": str(detail or f"HTTP {response.status_code}")[:300]}


class Internal:
    """Reads Tico's own API in-process as the person, with the credential they came in with, so a confirmed
    proposal runs exactly as the page would run it: never more."""

    def __init__(self, request):
        self.app = request.app
        self.base = request.app.state.store.settings.public_url or "http://127.0.0.1"
        self.headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower()
            not in (
                "host",
                "content-length",
                "content-type",
                "idempotency-key",
                "x-tico-assistant-action",
                "x-tico-assistant-step",
                "accept-encoding",
                "if-none-match",
            )
        }

    async def call(self, method, path, body=None, params=None, key=None, step=None):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url=self.base, timeout=60) as client:
            headers = dict(self.headers)
            if body is not None:
                headers["content-type"] = "application/json"
            if method != "GET":
                headers["idempotency-key"] = key or str(uuid.uuid4())
            if step is not None:
                headers["x-tico-assistant-step"] = str(step)
            target = path if path.startswith("/api/v2/") else "/api/v2/" + path.lstrip("/")
            return await client.request(
                method,
                target,
                json=body,
                params={k: v for k, v in (params or {}).items() if v is not None},
                headers=headers,
            )

    async def get(self, path, /, **params):
        try:
            response = await self.call("GET", path, params=params)
            return response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None


# ------------------------------------------------------------------ the routes
@dataclass(frozen=True)
class Services:
    """What the Assistant's routes use that is not in `deps`, kept on the app where the old install call stood."""

    onboarding: "Onboarding"
    settings: "Settings"  # the store's settings when the routes were set up, as the old install read them once


# The Assistant's routes, added by `api_routing.include(app, router)` after `wire(app, onboarding)`.
router = api_routing.router()


def _services(request: Request) -> Services:
    services: Services = request.app.state.assistant_services
    return services


def _settings(request: Request) -> "Settings":
    """The app's settings as the old install read them, once, where its call stood (`store.settings`)."""
    return _services(request).settings


def _person(request: Request, settings: "Settings"):
    who = request.state.identity
    if who.role not in ("owner", "human"):
        raise Problem("identity", "The " + settings.assistant_name + " is for people", 403)
    return who


def _own(request: Request, settings: "Settings"):
    who = _person(request, settings)
    if who.via:
        raise Problem("forbidden", "Only the person can do this, not the " + settings.assistant_name, 403)
    return who


def _view(app: "FastAPI", settings: "Settings", c, who, room):
    from .views import conversation_snapshot

    snap = (
        conversation_snapshot(c, room["id"], settings=settings)
        if room
        else {"messages": [], "execution": None, "has_more": False, "next_before": None}
    )
    snap["messages"] = [m for m in snap["messages"] if not H.run_notice(m.get("sender_id"), m.get("recipient_id"))]
    visuals.for_reader(app, settings, c, who, snap["messages"])
    ids = [m["refs"]["action"] for m in snap["messages"] if isinstance(m.get("refs"), dict) and m["refs"].get("action")]
    # An Assistant thread beside Main shows its own cards; Main shows the rest, as it did before there were threads.
    # Needs you keeps every card the person has to confirm.
    main = not room or room["id"] == find_room_id(c, who.actor)
    pending = [
        action_view(dict(r), c)
        for r in c.execute(
            "SELECT * FROM assistant_actions a WHERE owner=? AND status='pending' AND "
            + (f"NOT {rooms.side_assistant_sql('a.conversation_id')}" if main else "conversation_id=?")
            + " ORDER BY created_at",
            (who.actor,) if main else (who.actor, room["id"]),
        )
    ]
    info = availability(c, settings, who)
    from . import visibility

    return {
        **info,
        "room_id": room["id"] if room else None,
        "personal_tainted": bool(room.get("personal_tainted")) if room else False,
        "visibility_label": visibility.thread_visibility_label(room) if room else None,
        "messages": snap["messages"],
        "has_more": snap["has_more"],
        "next_before": snap["next_before"],
        "execution": snap["execution"],
        "actions": actions_for(c, who.actor, ids),
        "pending": pending,
    }


@router.get(
    "/api/v2/assistant",
    **api_v2(
        "Assistant",
        "getAssistant",
        "The caller's Assistant: their private room id, whether it is on, the recent messages and what waits for their OK",
        "Assistant",
    ),
)
def assistant(request: Request, deps: Injected, thread: str | None = None):
    """The caller's own chat: their Assistant's Main thread, the owner's included, or `thread`, another of their own."""
    store, settings = deps.store, _settings(request)
    who = _own(request, settings)
    # Every chat load: read first, and take the write lock only when a confirm is overdue or the room needs
    # opening.
    with store.read() as c:
        create = availability(c, settings, who)["available"]
        room = thread_room(c, settings, who, thread, create=False)
        ready = bool(room) or not create
        if ready and not _expiring(c):
            return _view(request.app, settings, c, who, room)
    with store.transaction() as c:
        _expire(c)
        room = thread_room(c, settings, who, thread, create=availability(c, settings, who)["available"])
    with store.read() as c:
        return _view(request.app, settings, c, who, room)


@router.post(
    "/api/v2/assistant/live",
    **api_v2(
        "Assistant",
        "startAssistantLive",
        "Start a private voice session and return its short-lived Gemini connection token",
        "AssistantLive",
        idempotency="Each request starts a new interaction. Its token is never saved for replay.",
    ),
)
async def assistant_live(request: Request, deps: Injected):
    settings = _settings(request)
    who = _own(request, settings)

    if not who.is_person_self() or not signed_in_person(who):
        raise Problem("forbidden", TAP_SIGNED_IN, 403)

    def available():
        with deps.store.read() as c:
            return availability(c, settings, who).get("live_voice")

    if not await asyncio.to_thread(available):
        raise Problem("live_voice_off", "Live mode is unavailable", 409)
    return await live_voice.start(settings.live_voice_key)


@router.get(
    "/api/v2/assistant/info",
    **api_v2(
        "Assistant",
        "getAssistantInfo",
        "The caller's Assistant without its chat: whether it is on, its bot, who may turn it on, and their private room id (opened as GET /api/v2/assistant opens it)",
        "AssistantInfo",
    ),
)
def assistant_info(request: Request, deps: Injected):
    """What an app needs to start (its live stream follows the room): GET /api/v2/assistant without the messages,
    run, cards and earlier chat it reads for them. A confirm left running is expired where those cards are read."""
    store, settings = deps.store, _settings(request)
    who = _own(request, settings)
    with store.read() as c:
        info = availability(c, settings, who)
        room = find_room(c, who.actor)
    if not room and info["available"]:
        with store.transaction() as c:
            info = availability(c, settings, who)
            room = chat_room(c, settings, who, create=info["available"])
    from . import visibility

    return {
        **info,
        "room_id": room["id"] if room else None,
        "personal_tainted": bool(room.get("personal_tainted")) if room else False,
        "visibility_label": visibility.thread_visibility_label(room) if room else None,
    }


@router.get(
    "/api/v2/assistant/threads",
    **api_v2(
        "Assistant",
        "listAssistantThreads",
        "The caller's own Assistant threads, open or `archived`, newest activity first, in pages: each a thread view, `main` true on Main (the default thread, which is never archived). Open, rename and archive one with the Threads routes; post in one with `thread` on POST /api/v2/assistant/messages",
        "AssistantThreads",
    ),
)
def assistant_threads(
    request: Request, deps: Injected, archived: bool = False, cursor: str | None = None, limit: int | None = None
):
    from . import thread_rail, threads

    who = _own(request, _settings(request))
    with deps.store.read_transaction() as c:
        return thread_rail.assistant_threads(
            c, threads.viewer(deps.auth, who), archived=archived, cursor=cursor, limit=limit
        )


@router.post(
    "/api/v2/assistant/threads",
    **api_v2(
        "Assistant",
        "createAssistantThread",
        "Open a new Assistant thread beside Main, private to the caller as Main is; Main is opened first when they have none",
        "ThreadView",
    ),
)
def assistant_thread_new(request: Request, body: M.AssistantThreadNew, deps: Injected):
    from . import threads

    settings = _settings(request)
    who = _own(request, settings)

    def work(c):
        bot = _chat_bot_for(deps.auth, settings, c, who)
        chat_room(c, settings, who)  # Main stays the oldest: a new thread never takes its place
        room = open_room(c, who.actor, bot, subject=body.title.strip())
        return threads.get(c, threads.viewer(deps.auth, who), room["id"])

    return deps.mutate(request, body, work)


def _chat_bot_for(auth: "Auth", settings: "Settings", c, who):
    """The bot this person's chat posts to, refusing a chat that is off or is not theirs."""
    info = availability(c, settings, who)
    if not info["available"]:
        raise Problem("assistant_off", "The " + info["name"] + " is off", 409)
    auth.require_write(c, who, info["bot"])
    return info["bot"]


def _assistant_checks(app: "FastAPI", store: "Store", who, bot, text, room_id=None):
    """The org rule check of a person's message to their Assistant, outside the write, as `chat` checks one to a
    bot: the Assistant thread it is written to (`room_id`, which the write then uses; Main when none is named) is its
    place (`where:` rules), the bot its destination. Held, nothing is written (`assistant_say`). None when no rule is in
    force, so nothing is read or called."""
    from . import org_rule_check

    if not text:
        return None
    with store.read() as c:
        if not org_rule_check.in_force(c):
            return None
        room_id = room_id or (find_room(c, who.actor) or {}).get("id") or ""
    judge: Callable[..., Any] | None = app.state.judge
    return org_rule_check.preflight(
        store,
        judge,
        who,
        "assistant_message",
        text,
        ["bot:" + bot],
        place=lambda c, author, recipients: org_rule_check.place_for(c, author, recipients, room_id),
    )


def _assistant_say(
    app: "FastAPI", auth: "Auth", c, who, bot, room, text, refs, rc, uploads=None, titles=(), *, judged=None
):
    """One person's message to their Assistant, as the route and Send anyway write it: the org rule check's verdict
    first (held: nothing is written and the hold is the answer), then the message with its files. `uploads` are the
    files' digests, sizes and names, kept already; a replay carries them, so Send anyway attaches the same files.
    Its bot turn answers it."""
    from . import org_rule_check

    titles = list(titles or [])
    gate = org_rule_check.apply(
        c,
        rc,
        text,
        {"text": text, "to": "bot:" + bot, "refs": refs, "uploads": uploads, "titles": titles, "thread": room["id"]},
        judged=judged,
    )
    if gate and gate.get("moved"):
        raise Problem("moved", "Company message rules changed while the message was checked; send it again", 409)
    if gate and gate.get("held"):
        return org_rule_check.held_answer(c, who, gate, auth=auth)
    message = H.say(
        c,
        who.actor,
        "bot:" + bot,
        org_rule_check.warned_text(gate, text) if gate else text,
        conversation_id=room["id"],
        kind="say",
        refs=refs,
        make_page="make_page" in refs,
    )
    if uploads is not None:
        message = _uploads(app).attach(c, who, bot, message, uploads, titles)
    return {"message": message, **org_rule_check.answer(gate)}


def _uploads(app: "FastAPI") -> SimpleNamespace:
    """The app's chat uploads (backend/media.py `app.state.uploads`)."""
    uploads: SimpleNamespace = app.state.uploads
    return uploads


def _destination(c, settings, who, thread):
    """The id of the Assistant thread a person's message goes to, as its rule check and its write both read it:
    `thread` (one of their own, else 403), or Main; None before they have a Main, which the write opens."""
    return (thread_room(c, settings, who, thread, create=False) or {}).get("id")


def _post_message_sync(request: Request, deps: Deps, body, who, uploads=None, rc=None, thread=None, judged=None):
    """The write of a person's message to their Assistant, in `thread` (`_destination`, the place its rule check read)."""
    settings = _settings(request)
    page_owners.check_from({"from_page": body.from_page})  # a 422 before anything is written

    def work(c):
        bot = _chat_bot_for(deps.auth, settings, c, who)
        room = thread_room(c, settings, who, thread)
        refs = {"assistant": True}
        if getattr(body, "place", None) == "updates":
            refs["updates"] = True  # its turn is handed the updates they may read (backend/updates_chat.py)
        if body.from_page is not None:
            refs["from_page"] = body.from_page  # prompt.rs passes the Assistant a one-line page pointer
        elif (page := body.page) and page.path.startswith("#/"):
            refs["page"] = {"path": page.path, "title": page.title}  # the old app's, read without from_page
        return _assistant_say(
            request.app,
            deps.auth,
            c,
            who,
            bot,
            room,
            body.text,
            refs,
            rc,
            uploads,
            getattr(body, "titles", None) or [],
            judged=judged,
        )

    if uploads is not None:
        return _uploads(request.app).write(request, body, uploads, work)
    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/assistant/messages",
    **api_v2(
        "Assistant",
        "sendAssistantMessage",
        "Say something to the Assistant. It is a turn of the assistant bot, shown as `execution` on GET /api/v2/assistant. `place: updates` is handed the recent updates the caller may read",
        "AssistantSent",
    ),
)
async def assistant_message(request: Request, body: M.AssistantMessage, deps: Injected):
    store, settings = deps.store, _settings(request)
    who = _own(request, settings)

    def read():
        with store.read() as c:
            return availability(c, settings, who), _destination(c, settings, who, body.thread)

    info, thread = await asyncio.to_thread(read)
    if not info["available"]:
        raise Problem("assistant_off", "The " + info["name"] + " is off", 409)
    rc = await asyncio.to_thread(_assistant_checks, request.app, store, who, info["bot"], body.text, thread)
    return await asyncio.to_thread(_post_message_sync, request, deps, body, who, None, rc, thread)


@router.post(
    "/api/v2/tasks/{tid}/make-page",
    **api_v2(
        "Tasks",
        "makeTaskPage",
        "Ask the caller's Assistant to make a page linked to the task, with their normal rights",
        "AssistantSent",
    ),
)
async def make_page(request: Request, tid: str, body: M.MakePage, deps: Injected):
    store, auth, settings = deps.store, deps.auth, _settings(request)
    who = _own(request, settings)
    text = body.text.strip()
    if not text:
        raise Problem("validation", "Say what page to make", 422)

    def admit():
        with store.read() as c:
            task = auth.task(c, who, auth.resolve_task(c, who, tid))
            return task["id"], _chat_bot_for(auth, settings, c, who)

    task, bot = await asyncio.to_thread(admit)
    rc = await asyncio.to_thread(_assistant_checks, request.app, store, who, bot, text)

    def work(c):
        auth.task(c, who, task)
        bot = _chat_bot_for(auth, settings, c, who)
        return _assistant_say(
            request.app,
            auth,
            c,
            who,
            bot,
            chat_room(c, settings, who),
            text,
            {"assistant": True, "make_page": {"task": task}, "delivery": "queue"},
            rc,
        )

    return await asyncio.to_thread(deps.mutate, request, body, work)


@router.get(
    "/api/v2/tasks/{tid}/make-page",
    **api_v2(
        "Tasks",
        "getTaskMakePage",
        "The caller's latest Make page request: making, made, failed or update_required",
        TaskMakePage,
    ),
)
def make_page_status(request: Request, tid: str, deps: Injected):
    """Only the requester's latest Make page request, including after a reconnect or another chat turn."""
    store, auth = deps.store, deps.auth
    who = _own(request, _settings(request))
    with store.read_transaction() as c:
        task = auth.task(c, who, auth.resolve_task(c, who, tid))
        room = find_room(c, who.actor)
        row = c.execute(
            "SELECT m.id,m.conversation_id,j.bot_id,j.state,a.state AS attempt_state,a.lease_until "
            "FROM messages m LEFT JOIN jobs j ON j.message_id=m.id "
            "LEFT JOIN attempts a ON a.id=j.attempt_id WHERE m.conversation_id=? "
            "AND m.sender_id=? AND m.deleted_at IS NULL AND json_extract(m.refs,'$.assistant')=1 "
            "AND json_extract(m.refs,'$.make_page.task')=? ORDER BY m.rowid DESC LIMIT 1",
            ((room or {}).get("id"), who.actor, task["id"]),
        ).fetchone()
        if not row:
            return {"make_page": None}
        # Publish and link commit together. Later unlinking or archiving keeps a successful request successful.
        made = c.execute(
            "SELECT 1 FROM bot_files f JOIN pages p ON p.file_id=f.id "
            "WHERE f.scope=? "
            "AND EXISTS (SELECT 1 FROM bot_file_activity v JOIN attempts a ON a.id=v.attempt_id "
            "JOIN jobs j ON j.id=a.job_id WHERE v.file_id=f.id AND j.message_id=? "
            "AND v.action IN ('created','modified','published')) LIMIT 1",
            ("task:" + task["id"], row["id"]),
        ).fetchone()
        active = (
            row["state"] == "queued"
            or row["state"] in ("leased", "running")
            and row["attempt_state"] in ("leased", "running")
            and str(row["lease_until"] or "") > H.now()
        )
        state = "made" if made else "making" if active else "failed"
        return {"make_page": {"message_id": row["id"], "conversation_id": row["conversation_id"], "state": state}}


# Files and pictures in a person's own Assistant chat (the Ask panel, the Assistant page), stored on the message like
# any bot chat's, in their room's conversation.
@router.post("/api/v2/uploads/assistant/messages", openapi_extra=upload_contract(M.AssistantUpload))
@api_routing.guarded(body_limit=PERSON_ATTACHMENT_UPLOAD)
async def assistant_upload(request: Request, deps: Injected):
    store, auth, settings = deps.store, deps.auth, _settings(request)
    who = _own(request, settings)
    checked = None

    def destination(body):
        with store.read() as c:
            return _chat_bot_for(auth, settings, c, who), _destination(c, settings, who, body.thread)

    def admit(body, files):
        nonlocal checked
        # Before any byte is stored, so a refused send keeps nothing; the write checks again in its transaction.
        page_owners.check_from({"from_page": body.from_page})
        bot, thread = destination(body)
        if not body.text.strip() and not files:
            raise Problem("empty", "A message needs text or a file", 422)
        judged = message_rule_text(body.text, files)
        rc = _assistant_checks(request.app, store, who, bot, judged or body.text, thread)
        checked = rc, thread, judged

    body, uploads = await _uploads(request.app).form(request, M.AssistantUpload, admit)
    if checked is None:
        # A receipt skips admission, but the caller must still have access to the Assistant and thread.
        _, thread = await asyncio.to_thread(destination, body)
        checked = None, thread, None
    rc, thread, judged = checked
    return await asyncio.to_thread(_post_message_sync, request, deps, body, who, uploads, rc, thread, judged)


@router.post(
    "/api/v2/assistant/turn-on",
    **api_v2(
        "Assistant",
        "turnOnAssistant",
        "Owner only: restore the archived assistant, or add it from the catalog, and activate it",
    ),
)
def turn_on(request: Request, body: M.Empty, deps: Injected):
    settings = _settings(request)
    onboarding = _services(request).onboarding
    who = _person(request, settings)
    if who.via and not who.confirmed:  # the owner's own click, or their tap on a Confirm card
        raise Problem("forbidden", "Only the person can do this, not the " + settings.assistant_name, 403)
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner turns the " + settings.assistant_name + " on", 403)
    return deps.mutate(request, body, lambda c: onboarding.turn_on_assistant(c, who))


@router.post(
    "/api/v2/assistant/actions",
    **api_v2(
        "Assistant",
        "proposeAssistantAction",
        "Propose one operation for the caller to confirm (what the assistant's `tico assistant propose` calls)",
        "AssistantActionResult",
    ),
)
def propose(request: Request, body: M.AssistantAction, deps: Injected):
    settings, auth = _settings(request), deps.auth
    caller = request.state.identity
    # The Assistant's own background run (its daily sweep: a routine of the Assistant bot, so `via` is never
    # "assistant") may put a card in one person's own Assistant chat, with `for`: as that person's card, proposed by
    # the Assistant, never approving anything. The person is resolved the way their own chat turn is (`chat_person`):
    # an unknown, gone or suspended person is refused before any room is made, and the role is their real one.
    background = body.for_person is not None and caller.role not in ("owner", "human")
    if background:
        if H.actor_id(caller.actor) != settings.assistant_bot or not H.is_human(body.for_person):
            raise Problem(
                "forbidden",
                "Only the " + settings.assistant_name + " puts a card in a person's chat, and only for that person",
                403,
            )
    else:
        caller_person = _person(request, settings)
        if body.for_person not in (None, caller_person.actor):
            raise Problem(
                "forbidden",
                "Only the " + settings.assistant_name + " puts a card in someone else's chat, "
                "and only from its own background run",
                403,
            )

    def work(c):
        if background:
            from dataclasses import replace

            found = auth.chat_person(c, body.for_person, settings.assistant_bot)
            if not found:
                raise Problem("not_found", "No active person " + body.for_person + " to put a card in the chat of", 404)
            # The card is the person's own; it is not a turn of theirs, so it carries no citation of its own.
            who = replace(found, via="", task_actor="", attempt_id="", runner_id="")
        else:
            who = caller_person
        if route_policy.strict_path(body.path) == "/api/v2/seats/batch" and who.role != "owner":
            raise Problem("forbidden", "Only the owner may confirm a chart-model re-org", 403)
        if route_policy.strict_path(body.path) in ("/api/v2/chat/" + settings.assistant_bot,) or not valid_operation(
            body.method, body.path, settings
        ):
            raise Problem(
                "operation",
                "That is not something the "
                + settings.assistant_name
                + " can propose: it is not on the list of routes a person confirms (never tokens, "
                "sign-in, enrollment or this assistant)",
                422,
            )
        if background and route_policy.person_tap_warning(body.method, body.path, body.body):
            raise Problem(
                "operation",
                "This goes on a card only when the person asks for it in their own words, never from a background run",
                422,
            )
        if background:
            sent = c.execute(
                "SELECT count(*) FROM assistant_actions WHERE owner=? AND proposer='assistant' AND created_at>=?",
                (who.actor, H.shift(H.now(), seconds=-86400)),
            ).fetchone()[0]
            if sent >= MAX_BACKGROUND_PER_DAY:
                raise Problem(
                    "too_many",
                    "The " + settings.assistant_name + " has put enough cards in this person's chat today",
                    429,
                )
        room = turn_room(c, settings, who)
        return create_proposal(
            c,
            settings,
            who,
            room,
            "assistant",
            body.summary,
            body.method,
            body.path,
            body.body,
            request.headers.get("x-tico-on-behalf-of"),
            routes=request.app.routes,
        )

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/assistant/morning",
    **api_v2(
        "Assistant",
        "sendAssistantMorning",
        "The Assistant's background run only: one morning message for a person, in their own Assistant chat, as the Assistant (no card). Once a company day per person: a second is 409 already_sent_today; one naming the same `items` as the last is 409 same_as_last",
    ),
)
def morning(request: Request, body: M.AssistantMorning, deps: Injected):
    """The Assistant's one morning message to a person: what they can do today to move their goals, in their own
    Assistant chat, as the Assistant. No card and nothing to confirm. Only the Assistant bot's background run may
    send it, for an active person, and once a company day per person: a second one that day is refused
    `409 already_sent_today`, whatever the caller sends."""
    settings, auth = _settings(request), deps.auth
    caller = request.state.identity
    assistant_run = H.is_bot(caller.actor) and H.actor_id(caller.actor) == settings.assistant_bot
    if not assistant_run or not H.is_human(body.for_person):
        raise Problem(
            "forbidden",
            "Only the " + settings.assistant_name + " sends a person their morning message, "
            "from its own background run, and only to that person",
            403,
        )

    def work(c):
        found = auth.chat_person(c, body.for_person, settings.assistant_bot)
        if not found:
            raise Problem("not_found", "No active person " + body.for_person + " to send a morning message to", 404)
        day, next_at = morning_day()
        sent = c.execute(
            "SELECT 1 FROM messages WHERE recipient_id=? AND sender_id=? AND kind='say' AND "
            "json_extract(refs,'$." + MORNING_KEY + "')=? LIMIT 1",
            (found.actor, "bot:" + settings.assistant_bot, day),
        ).fetchone()
        if sent:
            raise Problem(
                "already_sent_today",
                "The " + settings.assistant_name + " has already sent this person "
                "their morning message today; the next can go at " + next_at + " (midnight, "
                "company time)",
                409,
                extra={"next_at": next_at},
            )
        items = morning_items(body.items)
        if items and items == last_morning_items(c, found.actor):
            raise Problem(
                "same_as_last",
                "This morning message names the same items as the last one this person was sent; nothing was sent",
                409,
            )
        room = chat_room(c, settings, found)
        message = H._write_message(
            c,
            "bot:" + settings.assistant_bot,
            found.actor,
            body.body,
            room,
            "say",
            {"assistant": True, MORNING_KEY: day},
            None,
            None,
            delivered_at=H.now(),
        )
        H.event(
            c,
            found.actor,
            "assistant.morning",
            message["id"],
            {"day": day, "by": caller.actor, "chars": len(body.body), **({"items": items} if items else {})},
        )
        return {"message_id": message["id"], "conversation_id": room["id"], "day": day, "next_at": next_at}

    return deps.mutate(request, body, work)


def _classify_receipt(rec, path):
    """Classify a single idempotency row as ('done', item), ('failed', item), or ('unknown', None).

    `Store.mutate` stores `{"_refusal": {...}}` after rolling back a domain write; those receipts
    represent a clean refusal/rollback (`failed`), NEVER a committed write (`done`).
    """
    if not rec:
        return "unknown", None
    try:
        payload = json.loads(rec["response"] or "")
    except (TypeError, ValueError):
        return "unknown", None
    if isinstance(payload, dict) and isinstance(payload.get("_refusal"), dict):
        ref = payload["_refusal"]
        status_code = int(ref.get("status") or 409)
        detail = str(ref.get("detail") or ref.get("code") or f"HTTP {status_code}")[:300]
        return "failed", {"path": path, "status_code": status_code, "error": detail, "recovered": True}
    if isinstance(payload, (dict, list)):
        return "done", {"path": path, "status_code": 200, "error": None, "recovered": True}
    return "unknown", None


def _receipt_outcome(c, row, observed_items=None):
    """Inspect durable idempotency receipts for an interrupted Confirm card without guessing.

    Returns ("done", result_dict) if every underlying write committed, ("failed", result_dict) if every
    underlying write cleanly recorded a rolled-back refusal (or failed), or ("outcome_unknown", result_dict)
    so an interrupted card never falsely claims rollback or success.
    """
    if not H._has_table(c, "idempotency"):
        return (
            "outcome_unknown",
            {
                "status_code": 0,
                "error": "The outcome could not be confirmed after an interruption. Check the target before retrying.",
                "outcome_unknown": True,
            },
        )
    aid, owner, path = row["id"], row["owner"], row["path"]
    if path == BATCH_PATH:
        try:
            steps = (json.loads(row["body"] or "{}") or {}).get("actions") or []
        except ValueError:
            steps = []
        if not steps:
            return (
                "outcome_unknown",
                {
                    "status_code": 0,
                    "error": "The outcome could not be confirmed after an interruption. Check the target before retrying.",
                    "outcome_unknown": True,
                },
            )
        prior_items = observed_items
        if prior_items is None:
            try:
                prior_items = (json.loads(row.get("result") or "{}") or {}).get("items") or []
            except ValueError:
                prior_items = []
        items, completed_steps, failed_steps, unknown_steps = [], [], [], []
        for i, step in enumerate(steps):
            step_path = str((step or {}).get("path") or "")
            prior = prior_items[i] if i < len(prior_items) and isinstance(prior_items[i], dict) else None
            rec = c.execute(
                "SELECT response, request_hash, created_at FROM idempotency "
                "WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
                (owner, step_path, f"assistant-{aid}-{i}"),
            ).fetchone()
            rec_state, rec_item = _classify_receipt(rec, step_path)
            if rec_state == "done":
                items.append(rec_item)
                completed_steps.append(i)
            elif rec_state == "failed":
                items.append(rec_item)
                failed_steps.append(i)
            elif prior and not prior.get("outcome_unknown") and int(prior.get("status_code") or 0) > 0:
                items.append(prior)
                if prior.get("error"):
                    failed_steps.append(i)
                else:
                    completed_steps.append(i)
            else:
                unknown_steps.append(i)
                items.append(
                    prior
                    if prior
                    else {"path": step_path, "status_code": 0, "error": "Outcome unknown", "outcome_unknown": True}
                )
        if not unknown_steps:
            failed = [item for item in items if item.get("error")]
            ok = len(completed_steps) > 0
            return (
                "done" if ok else "failed",
                {
                    "status_code": int(failed[0].get("status_code") or 409) if failed and not ok else 200,
                    "error": (
                        f"{len(failed)} of {len(items)} did not go through: "
                        + "; ".join(str(item["error"]) for item in failed)
                    )[:300]
                    if failed
                    else None,
                    "recovered": True,
                    "items": items,
                    "completed_steps": completed_steps,
                    "failed_steps": failed_steps,
                },
            )
        return (
            "outcome_unknown",
            {
                "status_code": 0,
                "error": "Some or all batch steps did not settle cleanly. Check targets before retrying.",
                "outcome_unknown": True,
                "items": items,
                "completed_steps": completed_steps,
                "failed_steps": failed_steps,
                "unknown_steps": unknown_steps,
            },
        )
    rec = c.execute(
        "SELECT response, request_hash, created_at FROM idempotency "
        "WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
        (owner, path, "assistant-" + aid),
    ).fetchone()
    rec_state, rec_item = _classify_receipt(rec, path)
    if rec_state == "done":
        return "done", {"status_code": 200, "error": None, "recovered": True}
    if rec_state == "failed" and rec_item:
        return "failed", {
            "status_code": rec_item["status_code"],
            "error": rec_item["error"],
            "recovered": True,
        }
    return (
        "outcome_unknown",
        {
            "status_code": 0,
            "error": "The outcome could not be confirmed after an interruption. Check the target before retrying.",
            "outcome_unknown": True,
        },
    )


def _check_target_revision(c, settings, method, path, body, owner=None):
    """Verify the target's live revision right before Confirm-card execution when the card carries a revision guard.

    Returns (status_code, detail) on mismatch, else None.
    """
    if not isinstance(body, dict) or not path:
        return None
    if method == "POST" and (m := re.fullmatch(r"/api/v2/tasks/([^/]+)(?:/(?:move|owner|done))?", path)):
        if body.get("version") is not None:
            task = H.task(c, m.group(1))
            if task and int(task["version"]) != int(body["version"]):
                return 409, "That task changed since this card was proposed; ask again"
        return None
    expected = body.get("expected_revision")
    if expected is None:
        return None
    if method == "PUT" and path == INBOX_RULES_PATH:
        from . import inbox

        if owner is None or inbox.rules_revision(inbox.rules_of(c, owner)["rules"]) != expected:
            return 409, "Your Inbox Rules changed since this card was proposed; ask again"
        return None
    try:
        expected_int = int(expected)
    except (TypeError, ValueError):
        return None
    if method == "POST" and path == "/api/v2/access/owner":
        from . import access as Access

        if int(Access.load_owner(c, settings)["revision"]) != expected_int:
            return 409, "Ownership settings changed since this card was proposed; ask again"
    elif method == "PUT" and path == "/api/v2/access/allow":
        from . import access as Access

        if int(Access.load_access(c, settings)["revision"]) != expected_int:
            return 409, "Sign-in allow list changed since this card was proposed; ask again"
    elif method == "PUT" and path == "/api/v2/providers/gateway":
        from . import gateway_connection

        if int(gateway_connection.revision(c)) != expected_int:
            return 409, "Agent Tools settings changed since this card was proposed; ask again"
    elif method == "POST" and (m := re.fullmatch(r"/api/v2/webhooks/([^/]+)/update", path)):
        row = c.execute("SELECT revision FROM webhooks WHERE id=? AND deleted_at IS NULL", (m.group(1),)).fetchone()
        if row and int(row["revision"]) != expected_int:
            return 409, "That webhook changed since this card was proposed; ask again"
    elif method == "PUT" and path == "/api/v2/providers":
        from . import providers as providers_mod

        if int(providers_mod.load(c, settings).get("revision") or 0) != expected_int:
            return 409, "AI provider settings changed since this card was proposed; ask again"
    elif m := re.fullmatch(r"/api/v2/bots/([^/]+)(?:/.*)?", path):
        resolved = H.resolve_bot(c, m.group(1))
        bid = resolved["id"] if resolved else m.group(1)
        row = c.execute("SELECT revision FROM bot_config WHERE bot=?", (bid,)).fetchone()
        if row and int(row["revision"]) != expected_int:
            return 409, "That bot changed since this card was proposed; ask again"
    return None


def _precheck_single(c, auth, settings, live_who, method, path, body):
    from . import agent_ops_act, settings_catalog

    if path == "/api/v2/seats/batch" and live_who.role != "owner":
        return "authority", 403, "Only the owner may confirm a chart-model re-org"
    if agent_ops_act.owner_only(method, path, body) and live_who.role != "owner":
        return "authority", 403, "Only the owner can confirm this change"
    if agent_ops_act.admin_only(method, path) and live_who.role != "owner" and not auth.bot_admin(live_who):
        return "authority", 403, "Only the owner or an admin can confirm this change"
    said = settings_catalog.raw_refusal(c, auth, live_who, method, path, body, settings.public_url)
    if said:
        return "authority", 403, said["fix"]
    rev_err = _check_target_revision(c, settings, method, path, body, live_who.actor)
    if rev_err:
        return "revision", rev_err[0], rev_err[1]
    return None


def _precheck_authority_and_revision(c, auth, settings, who, method, path, body):
    """Atomically recheck live caller authority and target revision under the claim write lock.

    Returns (reason, status_code, detail) if the card must be invalidated, else None.
    """
    try:
        live_who = auth.fresh_identity(c, who)
    except Problem as exc:
        return "authority", exc.status, exc.detail
    if path == BATCH_PATH:
        steps = (body or {}).get("actions") if isinstance(body, dict) else ()
        for step in steps or ():
            if not isinstance(step, dict):
                continue
            sm = str(step.get("method") or "POST")
            sp = route_policy.strict_path(step.get("path"))
            sb = step.get("body") or {}
            if err := _precheck_single(c, auth, settings, live_who, sm, sp, sb):
                return err
        return None
    return _precheck_single(c, auth, settings, live_who, method, path, body)


def _expiring(c):
    return c.execute(
        "SELECT 1 FROM assistant_actions WHERE status='running' AND running_since<? LIMIT 1",
        (H.shift(H.now(), seconds=-RUNNING_TTL_S),),
    ).fetchone()


def _expire(c):
    """A confirm that never settled (a restart, a dropped connection) is never guessed as rolled back:
    check idempotency receipts first (`done`/`failed`), otherwise mark `outcome_unknown`."""
    cutoff = H.shift(H.now(), seconds=-RUNNING_TTL_S)
    rows = c.execute("SELECT * FROM assistant_actions WHERE status='running' AND running_since<?", (cutoff,)).fetchall()
    now = H.now()
    for r in rows:
        row = dict(r)
        resolved_status, result = _receipt_outcome(c, row)
        cur = c.execute(
            "UPDATE assistant_actions SET status=?, decided_at=?, confirm_hash=NULL, result=? "
            "WHERE id=? AND status='running'",
            (resolved_status, now, json.dumps(result), row["id"]),
        )
        if cur.rowcount == 1:
            event_name = (
                "assistant.action.reconciled"
                if resolved_status in ("done", "failed")
                else "assistant.action.outcome_unknown"
            )
            H.event(
                c,
                row["owner"],
                event_name,
                row["id"],
                {"resolved_to": resolved_status, "via": "timeout_reconcile"},
            )


def _load(c, who, aid):
    row = c.execute("SELECT * FROM assistant_actions WHERE id=?", (aid,)).fetchone()
    if not row or row["owner"] != who.actor:
        raise Problem("not_found", "No such proposal", 404)  # nobody else's is visible
    return dict(row)


@router.get(
    "/api/v2/assistant/actions/{aid}",
    **api_v2("Assistant", "getAssistantAction", "One proposal and how it ended", "AssistantActionResult"),
)
def action_show(request: Request, aid: str, deps: Injected):
    who = _person(request, _settings(request))
    with deps.store.read() as c:
        if not _expiring(c):
            return {"action": action_view(_load(c, who, aid), c)}
    with deps.store.transaction() as c:
        _expire(c)
    with deps.store.read() as c:
        return {"action": action_view(_load(c, who, aid), c)}


def _settle(store: "Store", settings: "Settings", aid, who, status, result, note, confirm_hash=None):
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        row = _load(c, who, aid)
        if status == "outcome_unknown":
            observed_items = result.get("items") if isinstance(result, dict) else None
            status, result = _receipt_outcome(c, row, observed_items=observed_items)
            if status == "done":
                note = "Done: " + row["summary"] + (". " + str(result["error"]) if result.get("error") else "")
            elif status == "failed":
                note = "That did not go through: " + str(result.get("error") or "Refused")[:300]
        if confirm_hash is not None:
            cur = c.execute(
                "UPDATE assistant_actions SET status=?, decided_at=?, result=?, confirm_hash=NULL "
                "WHERE id=? AND owner=? AND status='running' AND confirm_hash=?",
                (status, H.now(), json.dumps(result), aid, who.actor, confirm_hash),
            )
            if cur.rowcount != 1:
                return {"action": action_view(_load(c, who, aid), c)}
        else:
            c.execute(
                "UPDATE assistant_actions SET status=?, decided_at=?, result=?, confirm_hash=NULL "
                "WHERE id=? AND owner=? AND status='running'",
                (status, H.now(), json.dumps(result), aid, who.actor),
            )
        if status == "outcome_unknown":
            H.event(c, who.actor, "assistant.action.outcome_unknown", aid, {"via": "interrupted_confirm"})
        row = _load(c, who, aid)
        room = H.conversation(c, row["conversation_id"]) if row["conversation_id"] else None
        if room and note:
            H._write_message(
                c,
                "bot:" + speaker(c, settings, room, row.get("proposer") or "assistant"),
                who.actor,
                note,
                room,
                "say",
                {"assistant": True, "action_result": aid},
                None,
                None,
                delivered_at=H.now(),
            )
        return {"action": action_view(row, c)}


@router.post(
    "/api/v2/assistant/actions/{aid}/cancel",
    **api_v2("Assistant", "cancelAssistantAction", "Drop a proposal; it never runs", "AssistantActionResult"),
)
def action_cancel(request: Request, aid: str, body: M.Empty, deps: Injected):
    who = _own(request, _settings(request))

    def work(c):
        row = _load(c, who, aid)
        if row["status"] != "pending":
            raise Problem("state", "This proposal is already " + row["status"], 409)
        cur = c.execute(
            "UPDATE assistant_actions SET status='canceled', decided_at=? WHERE id=? AND owner=? AND status='pending'",
            (H.now(), aid, who.actor),
        )
        if cur.rowcount != 1:
            latest = _load(c, who, aid)
            raise Problem("state", "This proposal is already " + latest["status"], 409)
        _needs_moved(c, who.actor)
        H.event(c, who.actor, "assistant.action.canceled", aid, {})
        return {"action": action_view(_load(c, who, aid), c)}

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/assistant/actions/{aid}/withdraw",
    **api_v2(
        "Assistant",
        "withdrawAssistantAction",
        "Any teammate (a person or a bot) withdraws a waiting card: it never runs, and the owner's chat says who withdrew it. Only the owner confirms it; the owner cancels it instead. A teammate's answer leaves out what the card would write (`body`, `diff`, `description`, `result`)",
        "AssistantActionResult",
    ),
)
def action_withdraw(request: Request, aid: str, body: M.AssistantWithdraw, deps: Injected):
    """Any signed-in teammate (a person or a bot) takes back a card that is still waiting: it never runs, and the
    card owner's chat says who withdrew it, with the reason if given. Confirming stays the owner's own click."""
    settings = _settings(request)
    who = request.state.identity
    if not teammate(who):
        raise Problem("forbidden", "Only people and bots of the company can withdraw a proposal", 403)

    def work(c):
        row = c.execute("SELECT * FROM assistant_actions WHERE id=?", (aid,)).fetchone()
        if not row:
            raise Problem("not_found", "No such proposal", 404)
        if row["status"] != "pending":
            raise Problem("state", "This proposal is already " + row["status"], 409)
        reason = " ".join(str(body.reason or "").split())[:300]
        who_name = (
            H.actor_name(c, who.actor)
            if who.actor.startswith("human:")
            else (H.resolve_bot(c, who.actor.removeprefix("bot:")) or {}).get("display_name")
            or who.actor.removeprefix("bot:")
        )
        cur = c.execute(
            "UPDATE assistant_actions SET status='withdrawn', decided_at=? WHERE id=? AND status='pending'",
            (H.now(), aid),
        )
        if cur.rowcount != 1:
            latest = c.execute("SELECT status FROM assistant_actions WHERE id=?", (aid,)).fetchone()
            raise Problem("state", "This proposal is already " + (latest["status"] if latest else "gone"), 409)
        _needs_moved(c, row["owner"])
        H.event(
            c,
            who.actor,
            "assistant.action.withdrawn",
            aid,
            {"summary": row["summary"][:200], "reason": reason, "owner": row["owner"]},
        )
        room = H.conversation(c, row["conversation_id"]) if row["conversation_id"] else None
        if room and not room.get("closed_at"):
            # Said by the proposing bot (the Assistant in its own room), to the card's owner.
            said = who_name + " withdrew that card, so nothing will run." + (" " + reason if reason else "")
            H._write_message(
                c,
                "bot:" + speaker(c, settings, room, row["proposer"] or "assistant"),
                row["owner"],
                said,
                room,
                "say",
                {"assistant": True, "action_result": aid},
                None,
                None,
                delivered_at=H.now(),
            )
        view = action_view(dict(c.execute("SELECT * FROM assistant_actions WHERE id=?", (aid,)).fetchone()), c)
        if who.actor != row["owner"]:
            # What the card would have written is its owner's own (their Inbox Rules, a message's text): a teammate who
            # withdraws it learns only that it is withdrawn.
            view = {k: v for k, v in view.items() if k not in WITHDRAWN_HIDDEN}
        return {"action": view}

    return deps.mutate(request, body, work)


# What a teammate's withdraw answer leaves out of a card that is not theirs.
WITHDRAWN_HIDDEN = frozenset(("body", "diff", "description", "result", "delegation_origin", "listed"))


@router.post(
    "/api/v2/assistant/actions/{aid}/reconcile",
    **api_v2(
        "Assistant",
        "reconcileAssistantAction",
        "Reconcile a Confirm card whose execution was interrupted (`outcome_unknown`): checks idempotency receipts without guessing or double-executing",
    ),
)
def action_reconcile(request: Request, aid: str, deps: Injected, body: M.AssistantReconcile | None = None):
    """Explicit recovery path for a Confirm card left in `outcome_unknown` (or stale `running`):
    inspects idempotency receipts first (`done` if committed), never guesses rollback, and only marks `failed`
    when the owner explicitly acknowledges after verifying target state."""
    store, settings = deps.store, _settings(request)
    who = _own(request, settings)
    if not who.is_person_self():
        raise Problem("forbidden", "Only the person can reconcile their own proposal", 403)
    resolution = body.resolution if body else "check"

    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, who)
        who = deps.auth.fresh_identity(c, who)
        _expire(c)
        row = _load(c, who, aid)
        if row["status"] == "running":
            if resolution in ("acknowledge_failed", "acknowledge_done"):
                raise Problem(
                    "state",
                    "This proposal is still running; wait for it to finish or expire before marking its outcome",
                    409,
                )
            return {"action": action_view(row, c), "outcome": "running", "recovered": False}
        if row["status"] == "outcome_unknown":
            resolved_status, result = _receipt_outcome(c, row)
            if resolved_status in ("done", "failed"):
                cur = c.execute(
                    "UPDATE assistant_actions SET status=?, decided_at=?, result=?, confirm_hash=NULL "
                    "WHERE id=? AND owner=? AND status='outcome_unknown'",
                    (resolved_status, H.now(), json.dumps(result), aid, who.actor),
                )
                if cur.rowcount == 1:
                    H.event(
                        c,
                        who.actor,
                        "assistant.action.reconciled",
                        aid,
                        {"resolved_to": resolved_status, "via": "idempotency_receipt"},
                    )
                return {
                    "action": action_view(_load(c, who, aid), c),
                    "outcome": resolved_status,
                    "recovered": True,
                }
            if resolution == "acknowledge_done":
                ack_result = {
                    "status_code": 200,
                    "error": None,
                    "acknowledged_by": who.actor,
                    "acknowledged_done": True,
                    **(
                        {
                            k: result[k]
                            for k in ("items", "completed_steps", "failed_steps", "unknown_steps")
                            if k in result
                        }
                        if isinstance(result, dict)
                        else {}
                    ),
                }
                cur = c.execute(
                    "UPDATE assistant_actions SET status='done', decided_at=?, result=?, confirm_hash=NULL "
                    "WHERE id=? AND owner=? AND status='outcome_unknown'",
                    (H.now(), json.dumps(ack_result), aid, who.actor),
                )
                if cur.rowcount == 1:
                    H.event(
                        c,
                        who.actor,
                        "assistant.action.reconciled",
                        aid,
                        {"resolved_to": "done", "via": "owner_acknowledged"},
                    )
                return {"action": action_view(_load(c, who, aid), c), "outcome": "done", "recovered": False}
            if resolution == "acknowledge_failed":
                ack_result = {
                    "status_code": 0,
                    "error": "Owner acknowledged after outcome_unknown verification",
                    "acknowledged_by": who.actor,
                    **(
                        {
                            k: result[k]
                            for k in ("items", "completed_steps", "failed_steps", "unknown_steps")
                            if k in result
                        }
                        if isinstance(result, dict)
                        else {}
                    ),
                }
                cur = c.execute(
                    "UPDATE assistant_actions SET status='failed', decided_at=?, result=?, confirm_hash=NULL "
                    "WHERE id=? AND owner=? AND status='outcome_unknown'",
                    (H.now(), json.dumps(ack_result), aid, who.actor),
                )
                if cur.rowcount == 1:
                    H.event(
                        c,
                        who.actor,
                        "assistant.action.reconciled",
                        aid,
                        {"resolved_to": "failed", "via": "owner_acknowledged"},
                    )
                return {"action": action_view(_load(c, who, aid), c), "outcome": "failed", "recovered": False}
            c.execute(
                "UPDATE assistant_actions SET result=? WHERE id=? AND owner=? AND status='outcome_unknown'",
                (json.dumps(result), aid, who.actor),
            )
            return {
                "action": action_view(_load(c, who, aid), c),
                "outcome": "outcome_unknown",
                "recovered": False,
                "detail": "No completed receipt was found; verify target state before acknowledging or proposing again.",
            }
        return {"action": action_view(row, c), "outcome": row["status"], "recovered": False}


@router.get(
    "/api/v2/assistant/proposals",
    **api_v2(
        "Assistant",
        "listAssistantProposals",
        "The Confirm cards still waiting for their owner, to find one to withdraw: filter by proposer and/or owner",
    ),
)
def proposals(request: Request, deps: Injected, proposer: str = "", owner: str = ""):
    """The Confirm cards still waiting, newest first, so a teammate can find one to withdraw: summary and what it
    does, with its id, owner and proposer. Filter by `proposer` (`botops`, `assistant`) and/or `owner` (a person's id)."""
    who = request.state.identity
    if not teammate(who):
        raise Problem("forbidden", "Only people and bots of the company can list proposals", 403)
    # A card the Assistant made in someone's private Assistant chat is listed to that person only: its words came
    # from a private conversation. Cards bots propose (Agent Ops) are team work, listed to every teammate.
    sql, args = (
        "SELECT * FROM assistant_actions WHERE status='pending' AND (owner=? OR coalesce(proposer,'assistant')!='assistant')",
        [who.actor],
    )
    if proposer:
        sql += " AND proposer=?"
        args.append(proposer)
    if owner:
        sql += " AND owner=?"
        args.append(owner)
    with deps.store.read() as c:
        rows = c.execute(sql + " ORDER BY created_at DESC LIMIT 100", args).fetchall()
        return {
            "actions": [
                {
                    "id": r["id"],
                    "owner": r["owner"],
                    "proposer": r["proposer"],
                    "summary": r["summary"],
                    "description": r["description"] if _lists_words(c, deps.auth, who, dict(r)) else "",
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        }


def _lists_words(c, auth, who, row):
    """Whether a waiting card's words are listed to `who`: always, but a comment's card (its task's title and the
    person's words, backend/comment_cards.py) only to its owner and to whoever reads that task."""
    origin = row.get("delegation_origin")
    if row["owner"] == who.actor or not comment_card(
        json.loads(origin) if isinstance(origin, str) and origin else origin
    ):
        return True
    task_id = (H.conversation(c, row["conversation_id"]) or {}).get("task_id")
    if not task_id:
        return False
    try:
        auth.task(c, who, task_id)
    except Problem:
        return False
    return True


@router.post(
    "/api/v2/assistant/actions/{aid}/confirm",
    **api_v2(
        "Assistant",
        "confirmAssistantAction",
        "The person's own click: runs the proposal as them, once. Never callable by the assistant or a personal token",
        "AssistantActionResult",
    ),
)
async def action_confirm(request: Request, aid: str, deps: Injected, body: M.AssistantConfirm | None = None):
    store, auth, settings = deps.store, deps.auth, _settings(request)
    who = _own(request, settings)
    if not who.is_person_self():
        raise Problem("forbidden", "Only the person can confirm their own proposal", 403)
    secret = secrets.token_urlsafe(24)
    confirm_hash = digest(secret)
    drop = sorted(set(body.drop)) if body else []
    client_shows = set(body.shown) if body else set()

    def claim():
        with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
            validate_identity(c, who)
            _expire(c)
            row = _load(c, who, aid)
            if row["status"] == "outcome_unknown":
                raise Problem(
                    "outcome_unknown",
                    "This proposal's outcome is unknown after an interruption; reconcile it before trying again",
                    409,
                )
            if row["status"] != "pending":
                raise Problem("state", "This proposal is already " + row["status"], 409)
            tapping = person_tap(row, saved_spelling(row["path"]))
            if tapping and not signed_in_person(who):
                raise Problem("forbidden", TAP_SIGNED_IN, 403)
            if tapping and saved_spelling(row["path"]) in SHOWN_ONCE and "shown_once" not in client_shows:
                # A tab from before tap cards drops the one-time value from the answer: it would be made and never shown.
                raise Problem(
                    "reload", "Reload " + settings.app_name + " to see what this makes before you confirm", 409
                )
            if saved_spelling(row["path"]) == INBOX_RULES_PATH and "inbox_rules" not in client_shows:
                # A client from before rules cards shows no lines: the person would confirm text they never saw.
                raise Problem("reload", "Reload " + settings.app_name + " to see these rules before you confirm", 409)
            now = H.now()
            if row["created_at"] < H.shift(now, hours=-CONFIRM_TTL_H):
                # Recorded here via CAS, raised after the transaction commits (raising inside it rolls it back).
                c.execute(
                    "UPDATE assistant_actions SET status='expired', decided_at=? "
                    "WHERE id=? AND owner=? AND status='pending'",
                    (now, aid, who.actor),
                )
                _needs_moved(c, who.actor)
                return ("expired", 409, "This proposal is more than a day old; ask again")
            if drop or str(row.get("proposer") or "").startswith("page:"):
                # A page card names only the rows it runs, dropped or not, and stops offering drops.
                keep_rows(c, row, drop)
            # A card stored before its task change was made runnable (`runnable`) still runs, read as it is now.
            sent = json.loads(row["body"] or "{}")
            path = saved_spelling(row["path"])
            if path == BATCH_PATH and isinstance(sent, dict) and isinstance(sent.get("actions"), list):
                sent = {
                    "actions": [
                        runnable_step(c, {**s, "path": saved_spelling(s.get("path"))}) if isinstance(s, dict) else s
                        for s in sent["actions"]
                    ]
                }
            else:
                path, sent = runnable(c, row["method"], path, sent)
            # Atomic live caller authority + target revision check right before claiming the card. A person's tap
            # card acts only on what it named when it was made (`stale_tap`).
            stale = stale_tap(c, settings, row, path, sent) if tapping else ""
            invalid = ("revision", 409, stale) if stale else None
            invalid = invalid or _precheck_authority_and_revision(c, auth, settings, who, row["method"], path, sent)
            if invalid:
                reason, status_code, detail = invalid
                inv_result = {"status_code": status_code, "error": detail, "reason": reason}
                cur = c.execute(
                    "UPDATE assistant_actions SET status='invalidated', decided_at=?, result=?, confirm_hash=NULL "
                    "WHERE id=? AND owner=? AND status='pending'",
                    (now, json.dumps(inv_result), aid, who.actor),
                )
                if cur.rowcount != 1:
                    latest = _load(c, who, aid)
                    raise Problem("state", "This proposal is already " + latest["status"], 409)
                _needs_moved(c, who.actor)
                H.event(
                    c,
                    who.actor,
                    "assistant.action.invalidated",
                    aid,
                    {"reason": reason, "status_code": status_code, "detail": detail[:200]},
                )
                return ("invalidated", status_code, detail, reason)
            # Atomic CAS claim (`pending -> running`): at most one tap can win; only the run holding `secret` is confirmed.
            cur = c.execute(
                "UPDATE assistant_actions SET status='running', decided_at=?, running_since=?, "
                "confirm_hash=?, path=?, body=? WHERE id=? AND owner=? AND status='pending'",
                (now, now, confirm_hash, path, json.dumps(sent), aid, who.actor),
            )
            if cur.rowcount != 1:
                latest = _load(c, who, aid)
                raise Problem("state", "This proposal is already " + latest["status"], 409)
            _needs_moved(c, who.actor)
            proposer = row.get("proposer") or "assistant"
            confirm_origin = H.make_delegation_origin(
                principal=who.actor,
                delegate=("bot:" + proposer) if not str(proposer).startswith(("bot:", "page:")) else str(proposer),
                via=proposer if proposer in ("assistant", "botops") else "page_chat",
                kind="confirm_card",
                cited=aid,
                confirmed=True,
            )
            H.event(
                c,
                who.actor,
                "assistant.action.confirmed",
                aid,
                {
                    "summary": row["summary"][:200],
                    "method": row["method"],
                    "path": path,
                    "delegation_origin": confirm_origin,
                },
            )
            return ("claimed", {**row, "path": path, "body": json.dumps(sent)})

    claim_task = asyncio.create_task(asyncio.to_thread(claim))
    try:
        claimed = await asyncio.shield(claim_task)
    except asyncio.CancelledError:
        try:
            done_claim = await asyncio.shield(claim_task)
        except (Problem, sqlite3.Error, OSError, RuntimeError, ValueError, KeyError):
            done_claim = None
        if isinstance(done_claim, tuple) and done_claim[0] == "claimed":
            await asyncio.shield(
                asyncio.to_thread(
                    _settle,
                    store,
                    settings,
                    aid,
                    who,
                    "failed",
                    {"status_code": 0, "error": "Canceled before dispatch"},
                    "Canceled before dispatch.",
                    confirm_hash,
                )
            )
        raise
    if claimed[0] == "expired":
        raise Problem("expired", claimed[2], claimed[1])
    if claimed[0] == "invalidated":
        code = "version_conflict" if claimed[3] == "revision" else "invalidated"
        raise Problem(code, claimed[2], claimed[1])
    row = claimed[1]

    settle_status = "failed"
    result = {"status_code": 0, "error": "It did not finish; ask again"}
    shown = None
    dispatched = False
    settled = False
    out = None
    try:
        path = route_policy.strict_path(row["path"])
        if not own_click(row, path) and not valid_operation(
            row["method"], path, settings, row.get("proposer") or "assistant"
        ):
            raise Problem("operation", "This proposal is not on the list of routes a person confirms", 422)
        api = Internal(request)
        api.headers["x-tico-assistant-action"] = aid + "." + secret
        sent = json.loads(row["body"] or "{}") if row["method"] != "DELETE" else None
        if isinstance(sent, dict):
            sent = {k: v for k, v in sent.items() if k not in PERSON_ONLY_FIELDS}  # a card stored before the check
        if path == BATCH_PATH:
            # Each step through its own route, as the person; one that fails is reported and the rest still run.
            items = []
            ambiguous = False
            for i, step in enumerate(batch_steps(sent, row.get("proposer") or "assistant")):
                dispatched = True
                try:
                    response = await api.call(
                        step["method"], step["path"], body=step["body"], key=f"assistant-{aid}-{i}", step=i
                    )
                    step_out = outcome(response)
                    if response.status_code >= 500:
                        ambiguous = True
                        items.append(
                            {
                                "path": step["path"],
                                "status_code": response.status_code,
                                "error": "Outcome unknown: "
                                + str(step_out["error"] or f"HTTP {response.status_code}")[:200],
                                "outcome_unknown": True,
                            }
                        )
                    else:
                        items.append({"path": step["path"], **step_out})
                except httpx.HTTPError as exc:
                    ambiguous = True
                    items.append(
                        {
                            "path": step["path"],
                            "status_code": 0,
                            "error": "Outcome unknown: " + str(exc)[:200],
                            "outcome_unknown": True,
                        }
                    )
            if ambiguous:
                settle_status = "outcome_unknown"
                result = {
                    "status_code": 0,
                    "error": "One or more batch steps were interrupted before settling; check targets before retrying.",
                    "outcome_unknown": True,
                    "items": items,
                }
            else:
                failed = [item for item in items if item["error"]]
                ok = len(failed) < len(items)
                settle_status = "done" if ok else "failed"
                result = {
                    "status_code": failed[0]["status_code"] if failed and not ok else 200,
                    "error": (
                        f"{len(failed)} of {len(items)} did not go through: "
                        + "; ".join(str(item["error"]) for item in failed)
                    )[:300]
                    if failed
                    else None,
                    "items": items,
                }
        else:
            dispatched = True
            response = await api.call(row["method"], path, body=sent, key="assistant-" + aid)
            result = outcome(response)
            if response.status_code >= 500:
                settle_status = "outcome_unknown"
                result = {**result, "outcome_unknown": True}
            else:
                ok = result["error"] is None
                settle_status = "done" if ok else "failed"
                if ok and path in SHOWN_ONCE:
                    shown = shown_once(response, SHOWN_ONCE[path])
    except Problem as exc:
        settle_status = "outcome_unknown" if dispatched else "failed"
        result = {"status_code": exc.status, "error": exc.detail[:300]}
    except (httpx.HTTPError, asyncio.CancelledError, Exception) as exc:
        if dispatched:
            settle_status = "outcome_unknown"
            result = {
                "status_code": 0,
                "error": "The outcome could not be confirmed after an interruption. Check the target before retrying.",
                "outcome_unknown": True,
            }
        else:
            settle_status = "failed"
            result = {"status_code": 0, "error": "It could not be sent: " + str(exc)[:200]}
        if isinstance(exc, asyncio.CancelledError):
            settled = True
            await asyncio.shield(
                asyncio.to_thread(
                    _settle,
                    store,
                    settings,
                    aid,
                    who,
                    "outcome_unknown" if dispatched else "failed",
                    result,
                    "The outcome could not be confirmed after an interruption. Check the target before retrying.",
                    confirm_hash,
                )
            )
            raise
    finally:
        if not settled:
            if settle_status == "done":
                note = "Done: " + row["summary"] + (". " + str(result["error"]) if result.get("error") else "")
            elif settle_status == "outcome_unknown":
                note = "The outcome could not be confirmed after an interruption. Check the target before retrying."
            else:
                note = "That did not go through: " + str(result["error"])[:300]
            # Off the event loop; the thread finishes the write even if the client went away.
            out = await asyncio.to_thread(_settle, store, settings, aid, who, settle_status, result, note, confirm_hash)
    assert out is not None
    # A one-time value (a computer's code) goes to the person who tapped, in this answer only: never stored on the
    # card, in its result or in the chat, where the bot that proposed it could read it.
    return {**out, "shown_once": shown} if shown else out


def wire(app: "FastAPI", onboarding: "Onboarding") -> None:
    """Where the old install call stood: the Assistant's services on the app, Send anyway's replay of a held message to
    the Assistant, and `app.state.assistant_propose` (a Confirm card for a setting the person asked for)."""
    from . import org_rule_check

    deps: Deps = app.state.deps
    auth, settings = deps.auth, deps.store.settings
    app.state.assistant_services = Services(onboarding=onboarding, settings=settings)

    @org_rule_check.replayer("assistant_message")
    def assistant_replay(c, who, hold, replay, ingest, gate=None):
        """Send anyway's write: the person's message to their Assistant, as the person, with its files (kept already).
        It is posted without a quick answer; its turn answers it."""
        bot = _chat_bot_for(auth, settings, c, who)
        if "bot:" + bot != replay.get("to"):
            raise Problem(
                "changed", "Your " + settings.assistant_name + " changed since the message was held; send it again", 409
            )
        target = (replay.get("refs") or {}).get("make_page")
        if target:
            auth.task(c, who, target["task"])
        return _assistant_say(
            app,
            auth,
            c,
            who,
            bot,
            thread_room(c, settings, who, replay.get("thread")),
            replay["text"],
            replay.get("refs") or {},
            org_rule_check.decided(gate),
            replay.get("uploads"),
            replay.get("titles") or [],
        )

    def propose_setting(c, who, method, path, data, summary, asked=None, what=None):
        """A setting the person asked their Assistant for that needs their own click: a Confirm card in their chat
        (backend/settings_catalog.py plan), and what the Assistant tells them. `what`: the card's title, as Agent Ops'."""
        card = create_proposal(
            c,
            settings,
            who,
            turn_room(c, settings, who),
            "assistant",
            summary[:300],
            method,
            path,
            data,
            asked,
            what=what,
            routes=app.routes,
        )
        return {
            "proposed": True,
            "needs_confirm": True,
            **card,
            "detail": "This needs the person's own OK: a Confirm card is in their chat; nothing has changed yet.",
        }

    app.state.assistant_propose = propose_setting
