"""Credentials asked for in chat, and set for a bot (docs/credential-vault.md).

A bot that needs a secret opens a card in the conversation where it asked (`POST /api/v2/credential-requests`): what it is
for, the format it takes and where to get one. Agent Ops and the Tools page's owner (the Tools Owner) may open one for
another bot (`for_bot`); the Tools owner never for itself. The person types the value into the card. It goes from their browser to
`POST /api/v2/credential-requests/{id}/save`, is checked here, stored in the vault under the variable's name and
granted to that one bot. The bot is told it is saved; the value never enters a message, an event, a log or the model.

`tico credential set` takes a value a person gave Agent Ops in chat instead: the same store, as the person, and the
words they pasted are taken out of the conversation (`redact_value`). What the vault allows is unchanged: only a
credential administrator, or (team rule "Members store credentials") a person who manages the bot, stores a credential, and
only for a bot they may manage.

`tico credential import` moves a secret a bot already has in its own file on its computer (`secrets/<bot>.env`) into the vault,
granted to that bot (`POST /api/v2/credential-imports`): the computer reads the one variable and hands it over its own
authenticated channel (`runner-credential-imports`). Only a credential administrator asks, and the value is in no request
the person or Agent Ops makes, no message, event, receipt or log.
"""

import json
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from pydantic import Field, SecretStr

from .auth import actor_reads_task, validate_identity
from . import api_routing
from .credentials import CredentialWrite, Vault, administrator, admin_names as _admin_names, ask_admin_detail, owned
from .deps import Injected, of
from .models import Contract, ID
from . import events, reconnect_tasks, reconnects, runner_online
from .message_via import is_delegated
from .store import H, Problem

ENV = r"^[A-Z_][A-Z0-9_]{0,99}$"
MASK = "••••"
MAX_VALUE = 4096
REMEMBER_S = 3600
KINDS = ("api_key", "password", "token", "connection")

# A variable the run never takes from the vault, or takes from the computer itself (runner-rs/src/env.rs).
# The one reserved list (clients/access_entry.py), plus two an import never moves: the computer's OpenRouter sign-in
# and its 1Password token, which a bot's secrets file may echo but which belong to the computer.
from clients.access_entry import RESERVED_PREFIXES as RESERVED_ENV_PREFIXES, RESERVED_ENV as _RESERVED

RESERVED_ENV = _RESERVED | {"OPENROUTER_API_KEY", "OP_SERVICE_ACCOUNT_TOKEN"}
IMPORT_EXPIRES_S = 600


class CredentialRequest(Contract):
    env: str = Field(pattern=ENV)
    for_bot: ID | None = None
    label: str = Field(default="", max_length=120)
    format: str = Field(default="", max_length=120)
    help_url: str = Field(default="", max_length=300)
    kind: Literal["api_key", "password", "token", "connection"] = "api_key"
    on_behalf_of: ID | None = None


class CredentialSave(Contract):
    value: SecretStr = Field(max_length=MAX_VALUE)


class CredentialSet(Contract):
    env: str = Field(pattern=ENV)
    for_bot: ID
    value: SecretStr = Field(max_length=MAX_VALUE)
    name: str = Field(default="", max_length=150)
    kind: Literal["api_key", "password", "token", "connection"] = "api_key"
    username: str = Field(default="", max_length=250)
    redact: bool = True
    on_behalf_of: ID | None = None
    # A bot's own key (`for_bot` itself, no `on_behalf_of`): the tool whose vendor it goes under, and its level.
    tool: ID | None = None
    level: Literal["read", "read_write"] = "read_write"


class CredentialImport(Contract):
    env: str = Field(pattern=ENV)
    bot: ID
    name: str = Field(default="", max_length=150)
    kind: Literal["api_key", "password", "token", "connection"] = "api_key"
    on_behalf_of: ID | None = None


class CredentialImportReport(Contract):
    value: SecretStr | None = Field(default=None, max_length=MAX_VALUE)
    error: str = Field(default="", max_length=200)


class MessageRedact(Contract):
    span: SecretStr = Field(max_length=MAX_VALUE)
    label: str = Field(default="", max_length=100)
    on_behalf_of: ID | None = None


# ------------------------------------------------------------------ what a value looks like, and where it may still be
_recent = {}  # attempt id -> (until, [values]): memory only, so what comes in late is scrubbed too


def remember(attempt_id, value):
    """Keep a value in memory for an hour so an event or the final reply that arrives after it was set is scrubbed."""
    now = time.monotonic()
    for key in [k for k, (until, _) in _recent.items() if until < now]:
        _recent.pop(key, None)
    if attempt_id:
        _recent.setdefault(attempt_id, (now + REMEMBER_S, []))[1].append(value)


def scrub(text, values, label=MASK):
    for value in sorted(values or (), key=len, reverse=True):
        for form in {value, json.dumps(value)[1:-1]}:
            text = text.replace(form, label)
    return text


def scrub_attempt(attempt_id, body):
    """`body` (an events batch or a completion) with any value set in this attempt taken out; the same object when none."""
    entry = _recent.get(attempt_id)
    if not entry or entry[0] < time.monotonic():
        return body
    return type(body).model_validate(json.loads(scrub(json.dumps(body.model_dump(mode="json")), entry[1])))


def scrub_answer(attempt_id, answer):
    """`answer`, about to be kept for retries, with any value set in this attempt taken out of its text; the same object
    when none. Text by text, never the JSON as a whole: a short value could be part of a field's name."""
    entry = _recent.get(attempt_id)
    if not entry or entry[0] < time.monotonic():
        return answer

    def clean(value):
        if isinstance(value, str):
            return scrub(value, entry[1])
        if isinstance(value, dict):
            return {name: clean(item) for name, item in value.items()}
        return [clean(item) for item in value] if isinstance(value, (list, tuple)) else value

    return clean(answer)


# Where a run writes words people read, and the fields that hold them. An id, a tool call's arguments and a file never
# change: a short value could be part of one, and a tool may need the value itself.
_WORDS_AT = ("/api/v2/tasks", "/api/v2/threads", "/api/v2/messages", "/api/v2/conversations")
_WORDS = ("title", "subject", "body", "text", "note", "why", "public_title", "public_summary", "acceptance_criteria")


def scrub_words(attempt_id, path, body):
    """A message, comment or task (`body`, a write to `path`) from a run that saved a key: the key is taken out of its
    words before they are stored, in place, so the route's own `body` holds none."""
    entry = _recent.get(attempt_id) if attempt_id else None
    if not entry or entry[0] < time.monotonic() or not path.startswith(_WORDS_AT):
        return
    for name in _WORDS:
        said = getattr(body, name, None)
        if isinstance(said, str):
            setattr(body, name, scrub(said, entry[1]))
        elif isinstance(said, list):
            setattr(body, name, [scrub(line, entry[1]) if isinstance(line, str) else line for line in said])


def check_format(hint, value):
    """The value as it will be stored, or a refusal that says what it should look like and never repeats it."""
    value = str(value or "").strip()
    shape = ("It should look like " + hint) if hint else "Check it and paste it again"
    if not value or re.search(r"[\x00-\x1f\x7f]", value) or len(value) > MAX_VALUE:
        raise Problem("format", "That is empty or has a line break in it. " + shape, 422)
    if ":" in hint:
        left, _, right = value.partition(":")
        if not left.strip() or not right.strip():
            raise Problem("format", "That is missing the part before or after the colon. " + shape, 422)
    return value


def clean_help_url(url):
    url = str(url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or len(url) > 300:
        raise Problem("help_url", "A help link is an https address", 422)
    return url


# ------------------------------------------------------------------ the store
def admin_names(c, vault):
    return _admin_names(c, vault.admins)


def store_for_bot(c, vault, who, env, bot, value, name="", kind="api_key", username="", tool=None, level="read_write"):
    """The credential for `env` on `bot`, created or replaced, and granted to that bot alone. `who` is the person, or
    the bot itself for its own key (backend/tool_access.py `_itself`): that one goes on a tool of its own under the
    vendor of `tool` (backend/api_tools.py `own_tool`) at `level`."""
    validate_identity(c, who)
    row = H.bot(c, bot)
    from . import tool_access as TA

    TA.require(c, who, TA.key(), "bot:" + bot, TA.STORE, admins=vault.admins, auth=vault.auth)
    admin = TA.admin(c, who, vault.admins)
    if not row:
        raise Problem("not_found", "Bot not found", 404)
    subject = "bot:" + bot
    grants = {}
    for g in c.execute("SELECT credential_id,subject FROM credential_grants WHERE revoked_at IS NULL"):
        grants.setdefault(g["credential_id"], set()).add(g["subject"])
    # A member replaces only a credential they stored themselves; anyone else's stays, and theirs is a new one.
    mine = set() if admin else owned(c, who)
    # A key of a tool this person may not see (backend/api_tools.py `visible`) is never replaced or taken over here.
    from .api_tools import hidden_keys

    hidden = hidden_keys(c, who, vault.admins)
    rows = [
        r
        for r in c.execute("SELECT * FROM credentials WHERE env=? ORDER BY created_at", (env,))
        if (admin or r["id"] in mine) and r["id"] not in hidden
    ]
    own = next((r for r in rows if grants.get(r["id"], set()) <= {subject} and r["id"] in grants), None)
    unused = next((r for r in rows if not grants.get(r["id"])), None)
    existing = own or unused
    label = (name or "").strip() or env
    # Only a name this person can see counts as taken (names need not be unique): a hidden key's never shows here.
    if not existing and any(
        r["id"] not in hidden for r in c.execute("SELECT id FROM credentials WHERE name=?", (label,))
    ):
        label = f"{env} ({row['display_name'] or row['slug']})"
    write = CredentialWrite(
        name=existing["name"] if existing else label,
        username=username or (existing["username"] if existing else ""),
        kind=kind,
        env=env,
        secret=SecretStr(value),
        source="",
        expected_revision=existing["revision"] if existing else None,
    )
    saved = vault.write(c, who, write, existing["id"] if existing else None, for_bot=bot)
    vault.grant(c, who, saved["id"], subject)
    # A shared credential that already carried this variable to the bot is replaced by its own.
    for r in rows:
        if r["id"] != saved["id"] and subject in grants.get(r["id"], set()):
            c.execute(
                "UPDATE credential_grants SET revoked_at=?,revoked_by=? WHERE credential_id=? AND subject=? AND revoked_at IS NULL",
                (H.now(), who.actor, r["id"], subject),
            )
    if who.role == "bot":
        from .api_tools import own_tool

        own_tool(c, who, saved["id"], tool or "", level)
    H.event(c, who.actor, "credential.set_for_bot", saved["id"], {"env": env, "bot": bot, "replaced": bool(existing)})
    # A replaced value keeps its grant, so the grant's own hook did not run: the waiting tasks go on here.
    from . import reconnects

    reconnects.secret_stored(c, bot, env)
    return {"id": saved["id"], "name": saved["name"], "env": env, "bot": bot, "replaced": bool(existing)}


def redact_value(c, person, value, env, conversation_id="", attempt_id="", message_id=""):
    """Take a pasted secret out of what was stored: the person's own messages that hold it (in this conversation, or the one
    named), and what the current run recorded. Later events of the run are scrubbed as they arrive."""
    from .turns import forget_step_counts

    label = f"{MASK} saved as {env}"
    forms = {value, json.dumps(value)[1:-1]}
    count = 0
    ids = set()
    if message_id:
        ids.add(message_id)
    if conversation_id:
        ids.update(
            r["id"]
            for r in c.execute(
                "SELECT id FROM messages WHERE conversation_id=? AND sender_id=?", (conversation_id, person.actor)
            )
        )
    for mid in ids:
        row = c.execute("SELECT body,sender_id FROM messages WHERE id=?", (mid,)).fetchone()
        if row and row["sender_id"] == person.actor and value in (row["body"] or ""):
            c.execute("UPDATE messages SET body=? WHERE id=?", ((row["body"] or "").replace(value, label), mid))
            H._withdraw_queued_comment_copies(c, mid)
            # Its revision history (backend/threads.py) keeps each body too.
            c.execute("UPDATE message_revisions SET body=replace(body, ?, ?) WHERE message_id=?", (value, label, mid))
            count += 1
    if attempt_id:
        for row in c.execute("SELECT id,payload FROM attempt_events WHERE attempt_id=?", (attempt_id,)).fetchall():
            if any(f in row["payload"] for f in forms):
                c.execute(
                    "UPDATE attempt_events SET payload=? WHERE id=?", (scrub(row["payload"], [value], label), row["id"])
                )
                forget_step_counts(c)
        row = c.execute("SELECT final_text FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if row and row["final_text"] and value in row["final_text"]:
            c.execute(
                "UPDATE attempts SET final_text=? WHERE id=?", (row["final_text"].replace(value, label), attempt_id)
            )
        remember(attempt_id, value)
    from .stream_capture import scrub_value

    scrub_value(c, value, label, attempt_id, conversation_id)
    # The answers kept for retries (the chat send that carried it, the claim that delivered it to the run).
    for form in forms:
        for row in c.execute(
            "SELECT actor,operation,key,response FROM idempotency WHERE binding IS NULL AND instr(response, ?) > 0",
            (form,),
        ).fetchall():
            c.execute(
                "UPDATE idempotency SET response=? WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
                (row["response"].replace(form, label), row["actor"], row["operation"], row["key"]),
            )
    if count:
        H.event(c, person.actor, "message.redacted", conversation_id or message_id, {"messages": count, "env": env})
    return count


# ------------------------------------------------------------------ routes
def card_view(c, vault, row, viewer):
    """A key card as `viewer` sees it: whether they may type the value (`can_save`), else whom to ask."""
    from . import tool_access as TA

    bot = H.bot(c, row["bot"]) or {}
    name = bot.get("display_name") or bot.get("slug") or row["bot"]
    # A Reconnect card (backend/reconnect_tasks.py) replaces a tool's key: whoever may change that tool saves it.
    replacing = reconnect_tasks.card_tool(c, row)
    allowed = (
        reconnect_tasks.may_replace(c, viewer, replacing)
        if replacing is not None
        else TA.may_change_access(
            c, viewer, TA.key(), "bot:" + row["bot"], TA.STORE, admins=vault.admins, auth=vault.auth
        )
    )
    note = None
    if replacing is not None and not allowed:
        names = admin_names(c, vault)
        note = "Only a credential admin can replace this key" + (". Ask " + ", ".join(names[:3]) if names else "") + "."
    elif row["status"] == "pending" and not allowed:
        names = admin_names(c, vault)
        note = (
            "Only a credential admin, or someone who manages this bot, can store this"
            + (". Ask " + ", ".join(names[:3]) if names else "")
            + "."
        )
    return {
        "id": row["id"],
        "status": row["status"],
        "env": row["env"],
        "bot": row["bot"],
        "bot_name": name,
        "label": row["label"],
        "title": f"{name} needs {row['label'] or row['env']}",
        "format": row["format"],
        "help_url": row["help_url"],
        "kind": row["kind"],
        "can_save": allowed and row["status"] == "pending",
        "note": note,
        "credential_id": row["credential_id"],
    }


def task_card(c, row):
    """The task a pending plain key card stands in, by its thread, or None: a card in a private chat, a settled one, or
    a Reconnect card, which names the key it replaces from the start (its tool's own rule, reconnect_tasks.may_replace,
    decides who saves that one)."""
    if row["status"] != "pending" or row["credential_id"]:
        return None
    return (H.conversation(c, row["conversation_id"]) or {}).get("task_id") or None


def card_row(c, vault, rid, viewer):
    """The card `rid` for `viewer`, while they can read its task; else 404. Its requester or a credential administrator
    opens it; a plain card in a task's thread also anyone who manages its agent, so the task waits on no one person."""
    row = c.execute("SELECT * FROM credential_requests WHERE id=?", (rid,)).fetchone()
    if not row or (
        row["requester"] != viewer.actor
        and not administrator(c, viewer, vault.admins)
        and not (task_card(c, row) and vault.auth.bot_manager(c, viewer, row["bot"]))
    ):
        raise Problem("not_found", "No such request", 404)
    # A card in a task's thread is for someone who can read the task now, by every read rule (private, its pipeline,
    # its agents): one they lost asks them nothing.
    task_id = (H.conversation(c, row["conversation_id"]) or {}).get("task_id")
    if task_id and not actor_reads_task(c, viewer.actor, H.task(c, task_id)):
        raise Problem("not_found", "No such request", 404)
    return row


def card_people(c, row):
    """Whose Needs you the card may stand in (`pending_for`), so a change to it reaches each one's list."""
    return reconnects.key_people(c, row["requester"], task_card(c, row))


def requester_manages(c, auth, row):
    """Whether the card's requester still manages its bot (SettingsAdmin._manager's rule: the owner, an Admin, one of
    its owners, or a person it reports up to): a plain key card is stored for them, so Save and Needs you both ask it. A
    Reconnect card replaces a tool's key, which the tool's own rule decides."""
    if reconnect_tasks.card_tool(c, row) is not None:
        return True
    try:
        person = auth.identity_for_actor(c, row["requester"])
    except Problem:
        return False
    return person.role == "owner" or bool(auth.bot_manager(c, person, row["bot"]))


def pending_for(c, vault, viewer):
    """The key cards that wait on `viewer`, oldest first, as `card_view` draws them: each pending card that `card_row`
    still opens for them and that they may save, either one they were asked to fill or a plain card in a task's thread
    whose agent they manage. Their key cards in Needs you (views.needs_items)."""
    out = []
    for found in c.execute(
        "SELECT r.id FROM credential_requests r JOIN conversations v ON v.id=r.conversation_id "
        "WHERE r.status='pending' AND (r.requester=? OR (v.task_id IS NOT NULL AND r.credential_id IS NULL)) "
        "ORDER BY r.created_at, r.id",
        (viewer.actor,),
    ).fetchall():
        try:
            row = card_row(c, vault, found["id"], viewer)
        except Problem:
            continue
        shown = card_view(c, vault, row, viewer)
        mine = row["requester"] == viewer.actor
        if shown["can_save"] and (
            requester_manages(c, vault.auth, row)
            if mine
            else task_card(c, row) and vault.auth.bot_manager(c, viewer, row["bot"])
        ):
            out.append(shown | {"created_at": row["created_at"]})
    return out


@dataclass(frozen=True)
class Services:
    """What the card routes keep from where their old install stood. `vault` is the app's Vault as it was then,
    `agent_ops` the built-in bot's id, `delegate(c, who, ref)` Agent Ops' acting-as-the-requester check, and
    `manager(c, person, bot)` the rule for who may manage a bot."""

    vault: Vault
    agent_ops: str
    delegate: Callable[..., Any]
    manager: Callable[..., Any]


def wire(app: FastAPI, vault: Vault, agent_ops: str, delegate: Callable[..., Any], manager: Callable[..., Any]) -> None:
    app.state.credential_cards_services = Services(vault=vault, agent_ops=agent_ops, delegate=delegate, manager=manager)


def _services(request: Request) -> Services:
    services: Services = request.app.state.credential_cards_services
    return services


router = api_routing.router()


def _view(request: Request, c, row, viewer):
    return card_view(c, _services(request).vault, row, viewer)


def _tools_page_owner(c):
    """The Tools page's own owner (never the General Manager standing in): it asks for any bot's credential, as Agent Ops
    does, and holds none itself. The person still types the value, and saving it checks they manage that bot."""
    from . import page_owners

    return page_owners.owner(c, "tools", fallback=False)


def _turn_of(c, who):
    row = (
        c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (who.attempt_id,)
        ).fetchone()
        if who.attempt_id
        else None
    )
    return H.message(c, row["message_id"]) if row else None


def _requester(request: Request, c, who, ref="turn"):
    """(the person a bot's turn is for, the message whose conversation the card goes in, the task or None): the
    one whose own chat message started it, or on a task the person who fixes the bot's accounts."""
    store, auth = of(request).store, of(request).auth
    agent_ops, delegate = _services(request).agent_ops, _services(request).delegate
    if (who.role != "bot" and who.via not in ("botops", "assistant")) or not who.attempt_id:
        raise Problem(
            "forbidden",
            "A credential card is opened by a bot in a turn: ask the Tools Owner or your Assistant in chat, or add the "
            "key yourself in Tools",
            403,
        )
    turn = _turn_of(c, who)
    if who.via == "assistant":
        # The person's own Assistant, in their chat: the card is for them, in that chat, as the message that started
        # this turn asked (backend/assistant.py checks the turn is theirs before any write).
        if not turn or turn["sender_id"] != who.actor:
            raise Problem("no_person", "A credential card needs the person's own chat message to answer", 409)
        return who, turn, None
    if who.actor == "bot:" + agent_ops or who.via == "botops":
        person = delegate(c, who, ref or "turn")
        if person.role not in ("owner", "human"):
            raise Problem("no_person", "A credential card needs a human requester", 409)
        msg = H.message(c, ref) if ref and ref not in ("turn", "default") else turn
        # On a task Agent Ops works, the card goes in that task's thread and the task waits on it, as any bot's does;
        # a person who cannot read the task gets it where they asked, as before.
        task = _task_of(c, "bot:" + agent_ops, turn, strict=False)
        if task and msg and H.task_private_readable(c, person.actor, task):
            return person, {**msg, "conversation_id": task["conversation_id"]}, task
        return person, msg, None
    msg = turn
    refs = (msg or {}).get("refs") or {}
    plain = bool(
        msg
        and str(msg["sender_id"]).startswith("human:")
        and msg["recipient_id"] == who.actor
        and not (is_delegated(refs) or refs.get("assistant") or refs.get("slack"))
    )
    task = _task_of(c, who.actor, msg)
    if task:
        # A turn on a task: the card goes in the task's thread, for the person who wrote to the bot there, else
        # whoever fixes the bot's accounts and can read the task (backend/reconnects.py), and the task waits on it.
        person = msg["sender_id"] if plain else reconnects.person_for(c, store.settings, H.actor_id(who.actor), task)
        if not person:
            raise Problem(
                "no_person",
                "Nobody can store a credential for this bot on this task: neither its operator "
                "nor the company owner can read it",
                409,
            )
        return auth.identity_for_actor(c, person), {**msg, "conversation_id": task["conversation_id"]}, task
    if not plain:
        raise Problem("no_person", "A credential card needs a person's own chat message to answer", 409)
    return auth.identity_for_actor(c, msg["sender_id"]), msg, None


def _task_of(c, owner, msg, strict=True):
    """The live task `owner` (the bot in the turn) works on, from the turn's message (its thread, or its `task`
    reference). `strict` refuses a turn on a task it cannot card."""
    if not msg:
        return None
    conversation = H.conversation(c, msg["conversation_id"]) or {}
    task_id = conversation.get("task_id") or (
        H._task_ref((msg.get("refs") or {}).get("task")) if msg["recipient_id"] == owner else None
    )
    task = H.task(c, task_id) if task_id else None
    if task and task["owner_id"] == owner and task["status"] in H.ACTIVE_STATUSES:
        return task
    if strict and (
        conversation.get("task_id") or conversation.get("scope") == "task" or (msg.get("refs") or {}).get("task")
    ):
        raise Problem("no_person", "A credential card in a task needs a live task the bot owns", 409)
    return None


def _person_only(request: Request, turn=False):
    """The person signed in; with `turn`, also their own Assistant's turn on their cited words (app.py checked the
    citation): a key they gave in chat is saved, never shown back."""
    who = request.state.identity
    own_turn = turn and who.via == "assistant"
    if who.role not in ("owner", "human") or (not own_turn and not who.is_person_self()):
        raise Problem("forbidden", "Enter it in Tico yourself, signed in", 403)
    return who


def _load(request: Request, c, rid, viewer):
    return card_row(c, _services(request).vault, rid, viewer)


@router.post("/api/v2/credential-requests")
def open_card(request: Request, body: CredentialRequest, deps: Injected):
    store = deps.store
    agent_ops = _services(request).agent_ops
    manager = _services(request).manager
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, who)
        person, msg, task = _requester(request, c, who, body.on_behalf_of or "turn")
        asker = (
            agent_ops
            if who.via == "botops" and who.role in ("owner", "human")
            else H.actor_id(who.task_actor)
            if who.via == "assistant"
            else H.actor_id(who.actor)
        )
        target = (H.resolve_bot(c, body.for_bot) or {}).get("id", body.for_bot) if body.for_bot else asker
        # Agent Ops, the Tools page's owner and a person's own Assistant ask for any bot's key; a bot for its own.
        for_anyone = asker == agent_ops or who.via == "assistant" or _tools_page_owner(c) == "bot:" + asker
        if target != asker and not for_anyone:
            raise Problem(
                "forbidden",
                "A bot asks for its own credential; Agent Ops, the Tools Owner and your Assistant ask for any bot's. "
                "Ask the Tools Owner to open the card for that bot",
                403,
            )
        if for_anyone and asker != agent_ops and target == asker:
            raise Problem(
                "forbidden",
                "Name the bot that needs the key (`--for-bot`): the Tools Owner and the Assistant hold none themselves",
                403,
            )
        if not H.bot(c, target):
            raise Problem("not_found", "Bot not found", 404)
        manager(c, person, target)
        url = clean_help_url(body.help_url)
        key = reconnects.secret_key(target, body.env)
        again = reconnects.request_of(c, task["id"], key) if task else None
        if again and again["requester"] != person.actor:
            # Someone else is to save it now: their card replaces the old one (reconnects.open retires it).
            c.execute(
                "UPDATE credential_requests SET status='canceled',updated_at=? WHERE id=?", (H.now(), again["id"])
            )
            events.needs_moved(c, card_people(c, again), "key")  # it leaves each Needs you it stood in
            again = None
        if again:
            # Asked again on the same task: its card is still open, so that card is the answer, not a second one.
            shown = _view(request, c, again, person)
            return {
                "id": again["id"],
                "status": "pending",
                "message_id": again["message_id"],
                "title": shown["title"],
                "detail": "The card is still open in the task. You are told when it is saved: do not ask for the value in words.",
            }
        # A newer card replaces the person's older one for the same variable, except one another task waits on.
        waited = reconnects.waited_requests(c, target, body.env)
        for (old,) in c.execute(
            "SELECT id FROM credential_requests WHERE requester=? AND bot=? AND env=? AND status='pending'",
            (person.actor, target, body.env),
        ).fetchall():
            if old not in waited:
                c.execute("UPDATE credential_requests SET status='canceled',updated_at=? WHERE id=?", (H.now(), old))
        rid = H.new_id()
        row = {
            "id": rid,
            "requester": person.actor,
            "conversation_id": msg["conversation_id"],
            "bot": target,
            "asker": asker,
            "env": body.env,
            "label": body.label.strip(),
            "format": body.format.strip(),
            "help_url": url,
            "kind": body.kind,
            "status": "pending",
            "created_at": H.now(),
            "updated_at": H.now(),
            "credential_id": None,
            "message_id": None,
        }
        c.execute(
            "INSERT INTO credential_requests VALUES(:id,:requester,:conversation_id,:bot,:asker,:env,:label,:format,:help_url,"
            ":kind,:status,:created_at,:updated_at,:credential_id,:message_id)",
            row,
        )
        events.needs_moved(c, reconnects.key_people(c, person.actor, task and task["id"]), "key")
        shown = _view(request, c, row, person)
        card = H._write_message(
            c,
            "bot:" + asker,
            person.actor,
            shown["title"],
            H.conversation(c, msg["conversation_id"]),
            "say",
            {"credential_request": rid, **({"task": task["id"]} if task else {})},
            None,
            None,
            delivered_at=H.now(),
        )
        c.execute("UPDATE credential_requests SET message_id=? WHERE id=?", (card["id"], rid))
        if task and not reconnects.open(
            c,
            task["id"],
            target,
            key,
            "secret",
            body.label.strip() or body.env,
            person.actor,
            {"kind": "secret", "request": rid},
            message_id=card["id"],
            owner=task["owner_id"],
        ):
            # The task could not wait on it: no card is better than one nobody is told was not made.
            raise Problem("no_card", "This task cannot wait on a credential card now", 409)
        H.event(c, who.actor, "credential.requested", rid, {"env": body.env, "bot": target, "for": person.actor})
        return {
            "id": rid,
            "status": "pending",
            "message_id": card["id"],
            "title": shown["title"],
            "detail": "A card is open in the chat. You are told when it is saved: do not ask for the value in words.",
        }


@router.get("/api/v2/credential-requests/{rid}")
def show_card(request: Request, rid: str, deps: Injected):
    store = deps.store
    who = _person_only(request)
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        return _view(request, c, _load(request, c, rid, who), who)


@router.post("/api/v2/credential-requests/{rid}/cancel")
def cancel_card(request: Request, rid: str, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    who = _person_only(request, turn=True)
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        row = _load(request, c, rid, who)
        if row["requester"] != who.actor and not administrator(c, who, vault.admins):
            # The waiting task is told its requester canceled it (reconnects._said): a manager saves it, or lets it be.
            raise Problem("forbidden", "Only the person asked, or a credential admin, cancels this card", 403)
        if row["status"] == "pending":
            c.execute("UPDATE credential_requests SET status='canceled',updated_at=? WHERE id=?", (H.now(), rid))
            events.needs_moved(c, card_people(c, row), "key")
            row = c.execute("SELECT * FROM credential_requests WHERE id=?", (rid,)).fetchone()
            reconnects.dropped(c, rid)  # a task waiting on this card goes on without it
        return _view(request, c, row, who)


@router.post("/api/v2/credential-requests/{rid}/save")
def save_card(request: Request, rid: str, body: CredentialSave):
    _person_only(request, turn=True)  # its own words: they name nobody
    try:
        return _save_key(request, rid, body)
    except Problem as refused:
        if refused.status == 403:  # a refusal names nobody: who could save it is the card's own
            raise Problem("forbidden", "You can't save this key", 403) from None
        raise


def _save_key(request: Request, rid, body):
    store, auth, vault = of(request).store, of(request).auth, _services(request).vault
    who = _person_only(request, turn=True)
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, who)
        row = _load(request, c, rid, who)
        if row["status"] != "pending":
            raise Problem("state", "This card is already " + row["status"], 409)
        value = check_format(row["format"], body.value.get_secret_value())
        if reconnect_tasks.card_tool(c, row) is not None:
            # A Reconnect card: the value replaces the tool's key in place, every grant kept, and its task ends.
            reconnect_tasks.save(c, vault, who, row, value)
            return _view(request, c, c.execute("SELECT * FROM credential_requests WHERE id=?", (rid,)).fetchone(), who)
        # Saved while its requester still manages the agent, or, on a card in a task's thread, by anyone who
        # manages it (store_for_bot checks they may store it): a credential admin who does neither is refused.
        if not requester_manages(c, auth, row) and not (task_card(c, row) and auth.bot_manager(c, who, row["bot"])):
            raise Problem("forbidden", "You can't save this key", 403)
        stored = store_for_bot(c, vault, who, row["env"], row["bot"], value, kind=row["kind"])
        c.execute(
            "UPDATE credential_requests SET status='saved',updated_at=?,credential_id=? WHERE id=?",
            (H.now(), stored["id"], rid),
        )
        events.needs_moved(c, card_people(c, row), "key")  # it leaves every Needs you, whoever saved it
        # The asking bot hears it as the person's own next message: saved, go on. The value is not in it. It stays
        # the requester's even when an admin saved it, since its turn acts for whoever sent it (agent_ops_act). A
        # card in a task's thread already woke the task once (backend/reconnects.py).
        conversation = H.conversation(c, row["conversation_id"])
        if conversation and H.bot(c, row["asker"]) and not reconnects.card_of(c, row["message_id"]):
            H._write_message(
                c,
                row["requester"],
                "bot:" + row["asker"],
                f"Saved {row['label'] or row['env']}. Test the connection now.",
                conversation,
                "say",
                {"credential_saved": rid},
                None,
                None,
            )
        return _view(request, c, c.execute("SELECT * FROM credential_requests WHERE id=?", (rid,)).fetchone(), who)


def _acting(request: Request, c, who, ref, metadata_only=False):
    """The person: the caller, or the one Agent Ops works for."""
    delegate = _services(request).delegate
    if ref:
        return delegate(c, who, ref)
    if who.role not in ("owner", "human") or who.via not in ("", "botops", "tools-owner", "assistant"):
        raise Problem(
            "forbidden",
            "A person stores a credential, or Agent Ops, the Tools Owner or their Assistant for the person who asked",
            403,
        )
    return who


@router.post("/api/v2/credential-set")
def set_credential(request: Request, body: CredentialSet, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    manager = _services(request).manager
    caller = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, caller)
        bot = (H.resolve_bot(c, body.for_bot) or {}).get("id", body.for_bot)
        # A bot storing a value it already holds for itself, as itself: its own key (backend/tool_access.py
        # `_itself` decides); for anyone else a bot acts only with a person's rights.
        own = not body.on_behalf_of and caller.role == "bot" and not caller.via and caller.actor == "bot:" + bot
        person = caller if own else _acting(request, c, caller, body.on_behalf_of)
        if not own:
            manager(c, person, bot)
        value = check_format("", body.value.get_secret_value())
        stored = store_for_bot(
            c, vault, person, body.env, bot, value, body.name, body.kind, body.username, body.tool, body.level
        )
        # The value is taken back out of the chat it was pasted in, and out of the run that stored it.
        if (
            own
            or (body.on_behalf_of and caller.role == "bot")
            or (caller.via in ("botops", "tools-owner", "assistant") and caller.attempt_id)
        ):
            turn = _turn_of(c, caller)
            stored["redacted"] = (
                redact_value(
                    c,
                    person,
                    value,
                    body.env,
                    (turn or {}).get("conversation_id", ""),
                    caller.attempt_id,
                    (turn or {}).get("id", ""),
                )
                if body.redact
                else 0
            )
        return {**stored, "granted": True}


@router.post("/api/v2/messages/{mid}/redact")
def redact_message(request: Request, mid: str, body: MessageRedact, deps: Injected):
    store = deps.store
    auth = deps.auth
    vault = _services(request).vault
    caller = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, caller)
        person = _acting(request, c, caller, body.on_behalf_of)
        msg = H.message(c, mid)
        if not msg:
            raise Problem("not_found", "Message not found", 404)
        auth.conversation(c, person, msg["conversation_id"])
        if msg["sender_id"] != person.actor and not administrator(c, person, vault.admins):
            raise Problem(
                "forbidden",
                "Only the person who wrote it, or a credential admin, takes a secret out of a message",
                403,
            )
        span, label = body.span.get_secret_value(), body.label.strip() or "saved"
        if not span or span not in (msg["body"] or ""):
            return {"redacted": 0}
        c.execute("UPDATE messages SET body=? WHERE id=?", ((msg["body"] or "").replace(span, f"{MASK} {label}"), mid))
        c.execute(
            "UPDATE message_revisions SET body=replace(body, ?, ?) WHERE message_id=?",
            (span, f"{MASK} {label}", mid),
        )
        H._withdraw_queued_comment_copies(c, mid)
        from .stream_capture import scrub_value

        scrub_value(c, span, f"{MASK} {label}", conversation_id=msg["conversation_id"])
        H.event(c, person.actor, "message.redacted", mid, {"messages": 1, "label": label})
        return {"redacted": 1}


# ------------------------------------------------------------ a secret a bot already keeps in its own file
def _import_view(row):
    return {
        "id": row["id"],
        "bot": row["bot"],
        "env": row["env"],
        "state": row["state"],
        "message": row["message"],
        "credential_id": row["credential_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _imports_due(c):
    now = H.now()
    return c.execute(
        "SELECT 1 FROM credential_imports WHERE (state='requested' AND created_at<?) OR created_at<? LIMIT 1",
        (H.shift(now, seconds=-IMPORT_EXPIRES_S), H.shift(now, days=-2)),
    ).fetchone()


def _sweep_imports(c):
    now = H.now()
    c.execute(
        "UPDATE credential_imports SET state='failed',message='The computer did not answer in time',updated_at=? "
        "WHERE state='requested' AND created_at<?",
        (now, H.shift(now, seconds=-IMPORT_EXPIRES_S)),
    )
    c.execute("DELETE FROM credential_imports WHERE created_at<?", (H.shift(now, days=-2),))


@router.post("/api/v2/credential-imports")
def request_import(request: Request, body: CredentialImport, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    manager = _services(request).manager
    caller = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, caller)
        person = _acting(request, c, caller, body.on_behalf_of, metadata_only=True)
        if not administrator(c, person, vault.admins):
            raise Problem("forbidden", ask_admin_detail(c, vault.admins, "move a bot's secret into Credentials"), 403)
        bot = (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)
        manager(c, person, bot)
        if body.env in RESERVED_ENV or body.env.startswith(RESERVED_ENV_PREFIXES):
            raise Problem(
                "env",
                f"{body.env} is a setting of the computer or of Tico, not a credential a bot can be given",
                422,
            )
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        place = c.execute(
            "SELECT r.last_seen_at,r.label FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
            "WHERE a.bot=? AND r.revoked_at IS NULL",
            (bot,),
        ).fetchone()
        if not place:
            raise Problem("no_computer", "That bot is not on a computer, so there is no secrets file to read", 409)
        if not runner_online.is_online(place["last_seen_at"]):
            raise Problem(
                "offline", f"{place['label']}, where that bot runs, is offline; try again when it is back", 409
            )
        _sweep_imports(c)
        same = c.execute(
            "SELECT * FROM credential_imports WHERE bot=? AND env=? AND state='requested'", (bot, body.env)
        ).fetchone()
        if same:
            return _import_view(same)
        iid, now = H.new_id(), H.now()
        c.execute(
            "INSERT INTO credential_imports(id,requester,bot,env,name,kind,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (iid, person.actor, bot, body.env, body.name.strip(), body.kind, "requested", now, now),
        )
        H.event(c, person.actor, "credential.import_requested", iid, {"env": body.env, "bot": bot})
        return _import_view(c.execute("SELECT * FROM credential_imports WHERE id=?", (iid,)).fetchone())


@router.get("/api/v2/credential-imports/{iid}")
def show_import(request: Request, iid: str, deps: Injected, on_behalf_of: str = ""):
    store = deps.store
    vault = _services(request).vault
    caller = request.state.identity
    # Read first so status polls take the write lock only when an import is due to sweep.
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        validate_identity(c, caller)
        person = _acting(request, c, caller, on_behalf_of, metadata_only=True)
        if not _imports_due(c):
            row = c.execute("SELECT * FROM credential_imports WHERE id=?", (iid,)).fetchone()
            if not row or (row["requester"] != person.actor and not administrator(c, person, vault.admins)):
                raise Problem("not_found", "No such import", 404)
            return _import_view(row)
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, caller)
        person = _acting(request, c, caller, on_behalf_of, metadata_only=True)
        _sweep_imports(c)
        row = c.execute("SELECT * FROM credential_imports WHERE id=?", (iid,)).fetchone()
        if not row or (row["requester"] != person.actor and not administrator(c, person, vault.admins)):
            raise Problem("not_found", "No such import", 404)
        return _import_view(row)


@router.get("/api/v2/runner-credential-imports")
def runner_imports(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity
    # A computer's poll: the write lock only when an import has run out.
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        due = _imports_due(c)
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction() if due else store.read()) as c:
        if (
            who.role != "runner"
            or not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (who.runner_id,)).fetchone()
        ):
            raise Problem("forbidden", "Only a registered computer may ask for this", 403)
        if due:
            _sweep_imports(c)
        rows = c.execute(
            "SELECT i.id,i.bot,i.env FROM credential_imports i JOIN assignments a ON a.bot=i.bot "
            "WHERE a.runner_id=? AND i.state='requested' ORDER BY i.created_at",
            (who.runner_id,),
        ).fetchall()
        return {"imports": [dict(r) for r in rows]}


@router.post("/api/v2/runner-credential-imports/{iid}/report")
def report_import(request: Request, iid: str, body: CredentialImportReport, deps: Injected):
    """The computer's answer: the one variable from that bot's own file, or why there is none. Only the computer the bot
    is on may answer, and the person who asked must still be a credential administrator."""
    store = deps.store
    auth = deps.auth
    vault = _services(request).vault
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        if (
            who.role != "runner"
            or not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (who.runner_id,)).fetchone()
        ):
            raise Problem("forbidden", "Only a registered computer may answer this", 403)
        row = c.execute(
            "SELECT i.* FROM credential_imports i JOIN assignments a ON a.bot=i.bot WHERE i.id=? AND a.runner_id=?",
            (iid, who.runner_id),
        ).fetchone()
        if not row:
            raise Problem("not_found", "No such import", 404)
        if row["state"] != "requested":
            return _import_view(row)

        def finish(state, message="", credential_id=None):
            c.execute(
                "UPDATE credential_imports SET state=?,message=?,credential_id=?,updated_at=? WHERE id=?",
                (state, message, credential_id, H.now(), iid),
            )
            return _import_view(c.execute("SELECT * FROM credential_imports WHERE id=?", (iid,)).fetchone())

        value = body.value.get_secret_value() if body.value is not None else ""
        if not value:
            return finish("failed", (body.error or f"{row['env']} is not in that bot's secrets file").strip()[:200])
        try:
            person = auth.identity_for_actor(c, row["requester"])
        except Problem:
            return finish("failed", "The person who asked is no longer on the team")
        if not administrator(c, person, vault.admins):
            return finish("failed", "The person who asked is no longer a credential administrator")
        try:
            value = check_format("", value)
        except Problem:
            return finish("failed", f"{row['env']} in that bot's secrets file is empty or has a line break in it")
        stored = store_for_bot(c, vault, person, row["env"], row["bot"], value, row["name"], row["kind"])
        H.event(
            c,
            who.actor,
            "credential.imported",
            stored["id"],
            {"env": row["env"], "bot": row["bot"], "by": person.actor},
        )
        return finish("done", "", stored["id"])
