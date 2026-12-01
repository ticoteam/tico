# pyright: strict
"""Webhook doorbells for two-way issue sync (backend/issue_sync.py): a tracker's own webhook tells Tico at once that a
synced issue changed, so the pair is read now instead of at the next sweep.

An admin sets one up by hand: `POST /api/v2/issue-sync/doorbells` {provider, connection_id, secret} makes a webhook
trigger (backend/triggers.py) bound to that record integration, and its address goes into the tracker's webhook
settings with the same shared secret (Jira Cloud: a system webhook under Jira admin, which signs with the secret typed
there; Linear: a workspace webhook, whose signing secret Linear shows once). Jira's OAuth app webhooks, which expire
after 30 days, are not used.

A call to a doorbell is handled by `ring`, from `triggers.receive` before anything is stored or routed: the trigger's
rules and automations never hear it, and neither its body, its headers nor its delivery id is kept (no
`trigger_bodies`, no `trigger_seen`; its log row says only when, how big, what kind and what came of it). In order:
- its signature under the shared secret: Jira's `X-Hub-Signature`, Linear's `Linear-Signature` and the signed body's
  `webhookTimestamp` within a minute (backend/trigger_presets.py `jira`, `linear`);
- its tenant against the connection's: the Jira site host the issue's `self` link is on; Linear's `organizationId`,
  the organization the connection's key was bound to (item_sources/linear.py `bound`);
- then the active pairs on the issues it names are marked (`issue_sync.mark`) and the engine is rung. The engine reads
  each marked issue through the pair's own connection; nothing the call said is taken as the issue's state.

A refused call (a wrong secret, a stale timestamp, another tenant) is answered 401 or 403 and logged without its
body, so `recover` has nothing to run again: the tracker's retry or the sweep catches up. The doorbell takes no hourly
cap: a call only marks pairs, and the engine reads each marked pair once a turn however often it was marked.
"""

import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import urlsplit

from . import issue_sync as S
from . import issue_sync_providers as P
from . import trigger_presets as _TP
from .store import H as _H
from .store import Problem

H: Any = _H
TP: Any = _TP
Row = dict[str, Any]

MAX_TYPE = 100


@dataclass(frozen=True)
class Heard:
    """What a verified call says, as far as a doorbell reads it: the tenant it comes from ('' when it names no
    issue), the tenant the connection expects ('' when the connection no longer serves one), the ids and keys of
    the issue it names, its event type and its delivery id."""

    sent: str
    expected: str
    ids: tuple[str, ...]
    type: str
    delivery: str


@dataclass(frozen=True)
class Rang:
    """What one call came to. `ok` False: refused with `status`, `code` and `reason`."""

    ok: bool
    status: int = 202
    code: str = ""
    reason: str = ""
    type: str = ""
    delivery: str = ""
    marked: int = 0


Reader = Callable[[Any, str, Row, Mapping[str, str]], Heard]


def _text(value: Any, most: int = 200) -> str:
    return value[:most] if isinstance(value, str) else str(value)[:most] if isinstance(value, int) else ""


def _jira(c: Any, connection_id: str, payload: Row, headers: Mapping[str, str]) -> Heard:
    """A Jira Cloud admin webhook's call: `issue.id` and `issue.key`, the site from `issue.self`."""
    from .item_sources import jira

    site = str(jira.integrations(c, connection_id).get(connection_id) or "")
    issue = payload.get("issue")
    found = cast("Row", issue) if isinstance(issue, dict) else {}
    sent = (urlsplit(_text(found.get("self"), 2000)).hostname or "").lower() if found else ""
    ids = tuple(i for i in (_text(found.get("id")), _text(found.get("key"))) if i)
    delivery = _text(headers.get("x-atlassian-webhook-identifier"))
    return Heard(sent, site, ids, _text(payload.get("webhookEvent"), MAX_TYPE), delivery)


def _linear(c: Any, connection_id: str, payload: Row, headers: Mapping[str, str]) -> Heard:
    """A Linear webhook's call: an Issue's `data.id` and `data.identifier`, the organization from `organizationId`."""
    from .item_sources import linear

    binding = linear.bound(c, connection_id).get(connection_id) or {}
    kind = _text(payload.get("type"), MAX_TYPE)
    data = payload.get("data")
    found = cast("Row", data) if isinstance(data, dict) and kind == "Issue" else {}
    ids = tuple(i for i in (_text(found.get("id")), _text(found.get("identifier"))) if i)
    action = _text(payload.get("action"), 40)
    delivery = _text(headers.get("linear-delivery"))
    return Heard(
        _text(payload.get("organizationId")),
        str(binding.get("organization_id") or ""),
        ids,
        f"{kind}.{action}" if kind and action else kind,
        delivery,
    )


READERS: dict[str, Reader] = {"jira": _jira, "linear": _linear}
PRESET = {
    "jira": "jira",
    "linear": "linear",
}  # the signature check (backend/trigger_presets.py) each provider's calls take


def of(c: Any, trigger_id: str) -> Row | None:
    """The doorbell this trigger is, or None for any other trigger."""
    found = c.execute("SELECT * FROM issue_sync_doorbells WHERE trigger_id=?", (trigger_id,)).fetchone()
    return dict(found) if found else None


def _refused(status: int, code: str, reason: str, heard: Heard | None = None) -> Rang:
    return Rang(False, status, code, reason, heard.type if heard else "", heard.delivery if heard else "")


def ring(
    c: Any, bell: Row, preset: str, headers: Mapping[str, str], body: bytes, secret: str | None, now: float
) -> Rang:
    """One call to a doorbell, in the receiving transaction: checked, then the pairs it names marked. Reads nothing
    from the call but its tenant, the ids of the issue it names, its type and its delivery id."""
    provider = P.get(str(bell["provider"]))
    reader = READERS.get(str(bell["provider"]))
    if provider is None or reader is None:
        return _refused(409, "doorbell", "This doorbell's tracker is not one sync knows")
    label = provider.label
    if preset != PRESET[provider.name] or not secret:
        return _refused(401, "signature", f"This doorbell has no {label} signing secret: set it up again")
    ok, why = TP.verify(preset, headers, body, secret, now)
    if not ok:
        return _refused(401, "signature", str(why))
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return _refused(422, "not_json", f"A {label} call is a JSON object")
    connection_id = str(bell["connection_id"])
    heard = reader(c, connection_id, cast("Row", parsed), headers)
    if not heard.expected:
        return _refused(409, "connection", f"The {label} connection this doorbell rings for no longer syncs", heard)
    if (heard.sent or heard.ids) and heard.sent != heard.expected:
        return _refused(
            403, "tenant", f"This call comes from another {label} site than the doorbell's connection", heard
        )
    if not heard.ids:
        return Rang(True, type=heard.type, delivery=heard.delivery)  # an event about no issue: nothing to read
    tenant = provider.tenant(c, connection_id)
    marked = S.mark(c, S.pairs_named(c, provider, tenant, connection_id, heard.ids)) if tenant else 0
    if marked:
        S.ring()
    return Rang(True, type=heard.type, delivery=heard.delivery, marked=marked)


def result(rang: Rang) -> Row:
    """The call's result row, as the trigger's log keeps it: how many pairs it marked, never which issue."""
    detail = f"{rang.marked} synced {'issue' if rang.marked == 1 else 'issues'} to read again"
    return {"outcome": "issue_sync", "target": "issue_sync", "ok": rang.marked > 0, "detail": detail}


# ----------------------------------------------------------------------------- setting one up


def _triggers() -> Any:
    from . import triggers

    return triggers


def make(c: Any, who: Any, settings: Any, vault: Any, body: Row) -> Row:
    """A doorbell for a record integration sync writes through: a new trigger, its signing secret and its binding.
    The answer carries the address and the secret once (the route hands both to the vault's receipt). A person who
    holds Read and write on the connection's write key, as for consent."""
    actor = S.person(who)
    provider = P.get(str(body["provider"]))
    if provider is None or provider.name not in PRESET:
        raise Problem("provider", f"A doorbell is for one of: {', '.join(sorted(PRESET))}", 422)
    connection_id = str(body["connection_id"])
    if not provider.writable(c, connection_id):
        raise Problem("record_integration", f"A doorbell is for a {provider.label} record integration", 422)
    if not S.writes_through(c, provider, connection_id, actor):
        raise Problem(
            "forbidden", "Only someone who holds Read and write on the connection's key sets up its doorbell", 403
        )
    if vault is None:
        raise Problem("vault_unavailable", "Signing secrets cannot be kept here", 503)
    preset = PRESET[provider.name]
    key = str(body.get("secret") or "") or TP.new_secret(preset)
    if why := TP.secret_problem(preset, key):
        raise Problem("doorbell", why, 422)
    T = _triggers()
    name = str(body.get("name") or "").strip() or f"{provider.label} sync"
    made = cast(
        "Row", T.create(c, who, settings, T.TriggerCreate(name=name, id=f"{provider.name}-sync-{secrets.token_hex(4)}"))
    )
    trigger_id = str(made["id"])
    now = H.now()
    c.execute(
        "UPDATE triggers SET signing_secret=?, preset=?, updated_at=? WHERE id=?",
        (vault.cipher.seal(c, T.sealed_as(trigger_id), key), preset, now, trigger_id),
    )
    c.execute(
        "INSERT INTO issue_sync_doorbells(trigger_id, provider, connection_id, created_by, created_at) VALUES (?,?,?,?,?)",
        (trigger_id, provider.name, connection_id, actor, now),
    )
    H.event(c, actor, "issue_sync.doorbell_made", trigger_id, {"provider": provider.name, "connection": connection_id})
    return {**made, "provider": provider.name, "connection_id": connection_id, "signing_secret": key}


def forget(c: Any, trigger_id: str) -> None:
    """A deleted trigger is no doorbell: a trigger made again under its id is a plain one."""
    c.execute("DELETE FROM issue_sync_doorbells WHERE trigger_id=?", (trigger_id,))
