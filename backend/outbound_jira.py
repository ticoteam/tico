# pyright: strict
"""Jira's sender for the outbound gate (backend/outbound_actions.py, docs/outbound-actions.md "Jira").

An action is one write to one issue: `transition` (payload `{"to": "<status name>"}`: the issue moved to that status
through the transition Jira offers to it) or `comment` (payload `{"body": "<text>"}`). Its destination is the issue key
(`PROJ-12`; two-way sync's `set_title` and `set_status` may name Jira's numeric issue id instead, which a pair is keyed
on once read, backend/issue_sync.py `_promote`) and its `connection_id` the Jira connection, which must be a record integration with a shared read and write
key (backend/item_sources/jira.py `integration`, `writable`): the same rule, key lookup and deadline-bounded call as the
background reads. Jira is an outside system, so the audience is external; the channel's own default for it is On its own
(record bookkeeping, not a message to people) until the company sets another.

- **Who.** A bot (or a person) queues one only while it holds Read and write on the connection (api_tools
  `subject_level`), checked again before each attempt, so a grant taken back stops it; Tico itself always may.
- **Once.** Before the write, the adapter asks whether its effect is already there: the issue already in the status, or
  a comment whose last paragraph is exactly the action's marker (`marker`, the last paragraph of every comment it
  writes). A lookup answer that is cut off or not the shape asked for is no answer: nothing is written then. Found, it is done with
  no write; `reconcile` uses the same lookup to settle an unknown row done, and nothing else settles one: a row it
  cannot prove stays unknown for the owner (Jira's 404 also means the key cannot see the issue).
- **Release close-out.** An action with `closeout: true` in its payload (backend/release_closeout.py) reads the issue
  right before the write (a transition does anyway, a comment adds one read). While the issue is withdrawn (a To Do
  status other than the payload's `ready`), gone (404) or closed in a Done status other than the payload's `done`, it
  waits PAUSED_S and tries again, not counted as a retry: it resumes by itself once the issue is back.
- **Two-way sync.** `set_title` and `set_status` are Tico's own (backend/issue_sync.py queues them, under keys only
  Tico may use): their dispatch is the engine's `deliver` (the issue already shows the value: done with no write, else
  the one write through item_sources/jira.py `SYNC`, which hands it to `set_title` or `set_status` here) and their
  reconcile its `look_up` (`read_back`). A title is one line of at most 255 characters, never cut short. A status is
  reached through the transition Jira offers to that exact status id, never by its name; with none, or only one whose
  screen asks for a field Tico would have to fill in, nothing is written and the row is blocked with the reason
  (`Blocked`), for the pair's owner. Tico never invents a field's value.
- **Answers.** 429 is a safe rejection (Retry-After, else a minute). Anything that fails before the write (the key, a
  lookup Jira did not answer or answered unreadably) is safe too: nothing was sent. Jira's 400, 401, 403 or 404 to a
  write is a certain refusal; any other answer, or none, is unknown.

`backend/outbound_actions.py` registers the adapter (its end); this module imports it only inside functions, so either
may be imported first.
"""

import hashlib
import json
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from .item_sources import jira as JS
from .store import H as _H
from .store import Problem

if TYPE_CHECKING:
    from .outbound_actions import Settled

H: Any = _H
CHANNEL = "jira"
SYNC_OPERATIONS = ("set_title", "set_status")  # two-way sync's writes, Tico's own (backend/issue_sync.py)
OPERATIONS = ("transition", "comment", *SYNC_OPERATIONS)
# A record write to a record integration is bookkeeping, not a message to people: On its own until the company says.
DEFAULTS = {"external": "on_their_own", "internal": "on_their_own"}
MAX_STATUS = 100
MAX_COMMENT = 30_000  # Jira's own limit is 32,767 characters; the marker goes after it
COMMENTS_LOOKED_AT = 100  # the newest comments searched for the marker
COMMENTS_PAGE = 20  # read a page at a time, halved while a page is cut off
COMMENTS_READ = 2 * 1024 * 1024  # bytes of a comments page read: one long comment, escaped, still fits
RETRY_S = 60.0  # a safe rejection without its own wait
PAUSED_S = 3600.0  # a release close-out write waits this long while its issue is withdrawn, gone or closed otherwise
BUSY_S = 5.0
AGENT = "Tico-outbound"
REFUSALS = (400, 401, 403, 404)


def _oa() -> Any:
    from . import outbound_actions

    return outbound_actions


def marker(occurrence_key: str) -> str:
    """The short mark ending a comment the action writes, as its own last paragraph: how a retry or a reconcile finds
    it."""
    return f"[tico:{hashlib.sha256(occurrence_key.encode()).hexdigest()[:10]}]"


def _payload(operation: str, payload: Any) -> dict[str, str]:
    """The payload checked for its operation: {"to"} for a transition, {"body"} for a comment, {"title"} for a sync's
    title and {"status_id"} for its status. A Problem otherwise."""
    got = cast("dict[str, Any]", payload) if isinstance(payload, dict) else {}
    if operation == "set_title":
        title = got.get("title")
        if not isinstance(title, str) or not title.strip():
            raise Problem("validation", 'A Jira title change says the title: {"title": "..."}', 422)
        return {"title": title}
    if operation == "set_status":
        status_id = got.get("status_id")
        if not isinstance(status_id, str) or not status_id.strip() or len(status_id) > MAX_STATUS:
            raise Problem("validation", 'A Jira status change names the status by its id: {"status_id": "10001"}', 422)
        return {"status_id": status_id.strip()}
    if operation == "transition":
        to = got.get("to")
        if not isinstance(to, str) or not to.strip() or len(to) > MAX_STATUS:
            raise Problem("validation", 'A Jira transition says the status to move to: {"to": "Done"}', 422)
        return {"to": to.strip()}
    if operation == "comment":
        body = got.get("body")
        if not isinstance(body, str) or not body.strip() or len(body) > MAX_COMMENT:
            raise Problem("validation", f"A Jira comment has a body of 1 to {MAX_COMMENT} characters", 422)
        return {"body": body.strip()}
    raise Problem("validation", f"Jira does {' and '.join(OPERATIONS)}, not {operation!r}", 422)


def prepare(
    c: Any,
    settings: Any,
    actor: str,
    destination: str,
    payload: Any,
    *,
    operation: str,
    connection_id: str,
    task_id: str | None = None,
) -> tuple[str, str]:
    """(external, the issue key as Jira spells it, or a sync write's numeric issue id), or a Problem: an unknown
    operation or payload, a destination that is not an issue key (or, for a sync write, an issue id), a connection that is not a record integration with a shared read and write key, or an actor other
    than Tico itself without Read and write on it. Run at enqueue and again before each attempt."""
    _payload(operation, payload)
    if operation in SYNC_OPERATIONS and actor != H.TICO_ACTOR:
        raise Problem("forbidden", "Only two-way sync sets a Jira issue's title or status", 403)
    key = JS.match_key(JS.ISSUE, destination)
    if key is None and operation in SYNC_OPERATIONS and JS.NUMERIC_ID.match(destination.strip()):
        key = destination.strip()  # the immutable id a sync pair is promoted to: it never changes when the issue moves
    if key is None:
        raise Problem("validation", "A Jira action's destination is the issue key, e.g. PROJ-12", 422)
    if not connection_id:
        raise Problem("validation", "Say the Jira connection (connection_id) the issue is on", 422)
    if not JS.writable(c, connection_id):
        raise Problem(
            "validation",
            "Tico writes to Jira only through a record integration on one Jira site with a shared read and write key",
            422,
        )
    site = cast("dict[str, Any]", payload).get("site") if isinstance(payload, dict) else None
    if site is not None and site != JS.integrations(c, connection_id).get(connection_id):
        raise Problem("connection_sites", f"The connection is no longer on {site}, the site this action was for", 409)
    if actor != H.TICO_ACTOR and _level(c, connection_id, actor) != "read_write":
        raise Problem(
            "forbidden", "Writing to Jira through this connection needs Read and write on it: ask for it in Tools", 403
        )
    return "external", key


def _level(c: Any, connection_id: str, actor: str) -> str | None:
    """`actor`'s level on the exact key a write through the connection goes with (JS.key_of, as JS.connect picks it):
    read_write only with a grant at Read and write on that key; read, or None for no grant on it."""
    from . import api_tools as _api_tools
    from . import credentials as _credentials

    tools: Any = _api_tools
    vault: Any = _credentials
    key = JS.key_of(c, connection_id, write=True)
    grant = vault.effective_grant(c, key["id"], tools.subject_of(c, actor)) if key is not None else None
    if grant is None:
        return None
    return "read" if grant["access_level"] == "read" else "read_write"


def freeze(c: Any, connection_id: str, destination: str) -> dict[str, Any]:
    """The Jira site the action is for, frozen into its payload (and so into what an OK of it shows and binds):
    `prepare` holds each attempt to it."""
    return {"site": JS.integrations(c, connection_id).get(connection_id) or ""}


class _Answer(Exception):
    """Jira answered a lookup with something other than 2xx."""

    def __init__(self, reply: JS.Reply):
        super().__init__(f"Jira answered {reply.status}")
        self.reply = reply


class _Unreadable(Exception):
    """A 2xx lookup answer that was cut off or is not the shape asked for: it tells nothing."""


class _Cut(_Unreadable):
    """A 2xx lookup answer longer than JS.MAX_BODY."""


Connection = tuple[str, dict[str, str], dict[str, str]]


def _connect(store: Any, row: Any, *, write: bool = True) -> Connection:
    """(API address, headers, query) through the connection's shared key (its read and write key for a write); Unreadable
    when it no longer has one."""
    vault = _oa().vault()
    if vault is None or getattr(vault, "store", store) is not store:
        from .credentials import Vault

        vault = Vault(store)
    connection_id = str(row["connection_id"])
    with store.transaction() as c:
        # The actor's level on the very key this write goes with, read in the same transaction that picks it: a key
        # deleted since the permit cannot hand the write to another key the actor was never checked on.
        if write and row["actor"] != H.TICO_ACTOR and _level(c, connection_id, str(row["actor"])) != "read_write":
            raise _oa().Refused("The bot no longer holds Read and write on the key this Jira write goes with")
        return JS.connect(c, vault, connection_id, write=write, agent=AGENT)


def _get(on: Connection, path: str, query: dict[str, str] | None = None, most: int | None = None) -> dict[str, object]:
    """One lookup under the issue (at most `most` bytes of answer read, JS.MAX_BODY by default): Jira's JSON object,
    _Answer for anything but 2xx, _Unreadable for an answer cut off or not an object."""
    base, headers, params = on
    reply = JS.call("GET", f"{base}{path}", headers, {**params, **(query or {})}, JS.TIMEOUT_S, most=most)
    if not 200 <= reply.status < 300:
        raise _Answer(reply)
    if reply.cut:
        raise _Cut(f"Jira's answer to {path} was too long to read")
    if not isinstance(reply.body, dict):
        raise _Unreadable(f"Jira's answer to {path} could not be read")
    return cast("dict[str, object]", reply.body)


def _list(answer: dict[str, object], name: str) -> list[dict[str, Any]]:
    """Every entry of the answer's `name` list, each an object; _Unreadable when one is not."""
    got = answer.get(name)
    if not isinstance(got, list) or not all(isinstance(x, dict) for x in cast("list[object]", got)):
        raise _Unreadable(f"Jira's answer has no readable {name}")
    return [cast("dict[str, Any]", x) for x in cast("list[object]", got)]


def _issue(row: Any) -> str:
    return f"/rest/api/3/issue/{quote(str(row['destination']))}"


# Atlassian Document Format's inline nodes: a paragraph holds only these.
INLINE = frozenset(
    {"text", "hardBreak", "mention", "emoji", "date", "status", "inlineCard", "mediaInline", "placeholder"}
)


def _nodes(value: object, *, inline: bool = False) -> list[dict[str, object]]:
    """A node list whose every node is an object with a type, and every text node has its text; `inline`: none holds
    content of its own and each is an inline kind (a paragraph's children). Else _Unreadable."""
    if not isinstance(value, list):
        raise _Unreadable("A comment on the issue has no readable body")
    nodes: list[dict[str, object]] = []
    for node in cast("list[object]", value):
        got = cast("dict[str, object]", node) if isinstance(node, dict) else {}
        kind = got.get("type")
        bad = not isinstance(kind, str) or (inline and (kind not in INLINE or "content" in got))
        if bad or (got.get("type") == "text" and not isinstance(got.get("text"), str)):
            raise _Unreadable("A comment on the issue has a node that cannot be read")
        nodes.append(got)
    return nodes


def _marked(comment: dict[str, Any], mark: str) -> bool:
    """Whether a comment's last paragraph is one text node that is exactly `mark`. _Unreadable when its body, its last
    block or any node of that block cannot be read: that tells nothing either way."""
    body = comment.get("body")
    blocks = _nodes(cast("dict[str, object]", body).get("content") if isinstance(body, dict) else None)
    if not blocks or blocks[-1].get("type") != "paragraph":
        return False
    inner = blocks[-1].get("content", [])
    nodes = _nodes(inner, inline=True)
    return len(nodes) == 1 and nodes[0].get("type") == "text" and nodes[0].get("text") == mark


def _comment(on: Connection, row: Any) -> dict[str, Any] | None:
    """The comment ending in the action's marker among the newest COMMENTS_LOOKED_AT, read COMMENTS_PAGE at a time. A
    page too long to read is asked again from the same place at half the size, down to one comment; one comment still
    too long, like any entry that cannot be read, is _Unreadable."""
    mark = marker(str(row["occurrence_key"]))
    start, size = 0, COMMENTS_PAGE
    while start < COMMENTS_LOOKED_AT:
        size = min(size, COMMENTS_LOOKED_AT - start)
        query = {"orderBy": "-created", "startAt": str(start), "maxResults": str(size)}
        try:
            answer = _get(on, _issue(row) + "/comment", query, COMMENTS_READ)
        except _Cut:
            if size == 1:
                raise
            size //= 2
            continue
        page = _list(answer, "comments")
        for comment in page:
            if _marked(comment, mark):
                return {"comment_id": str(comment.get("id") or "")}
        total = answer.get("total")
        start += len(page)
        if not page or (isinstance(total, int) and start >= total) or (not isinstance(total, int) and len(page) < size):
            break
    return None


def _fields(on: Connection, row: Any) -> dict[str, Any]:
    """The issue's status as one read shows it (item_sources/jira.py `fields_of`); _Unreadable when it has none."""
    fields = JS.fields_of(_get(on, _issue(row), {"fields": JS.FIELDS}), str(row["connection_id"]))
    if fields is None:
        raise _Unreadable("Jira's answer has no status")
    return fields


def paused(fields: dict[str, Any], raw: dict[str, Any]) -> str:
    """Why a release close-out write waits ('' when it may go): the issue withdrawn (backend/release_closeout.py
    `judged`: a To Do status other than the Ready it was filed in, never with none saved), or closed in a Done status
    other than the action's own `done` target."""
    from . import release_closeout

    state = release_closeout.judged(fields, raw.get("ready"))
    if state == "closed" and str(fields.get("status") or "").casefold() != str(raw.get("done") or "").casefold():
        return f"The issue was closed in Jira as {fields.get('status')}: waiting until it is back"
    return "The issue was withdrawn in Jira: waiting until it is back in Ready" if state == "withdrawn" else ""


def closeout_read(store: Any, target: dict[str, Any]) -> Any:
    """The same live status read and withdrawal test used by the Jira sender, using its read connection."""
    OA = _oa()
    try:
        reason = paused(_fields(_connect(store, target, write=False), target), target)
        if not reason:
            return None
    except _Answer as exc:
        wait = PAUSED_S if exc.reply.status == 404 else exc.reply.retry_after or RETRY_S
        return OA.SafeRejection(wait, "Waiting for the release issue in Jira", counted=False)
    except JS.Busy:
        return OA.SafeRejection(BUSY_S, "Waiting for Jira calls to become available", counted=False)
    except Exception:  # noqa: BLE001 - a read that cannot confirm Jira's status must never allow a post
        return OA.SafeRejection(RETRY_S, "Waiting for the release issue in Jira", counted=False)
    return OA.SafeRejection(PAUSED_S, reason, counted=False)


def _found(
    on: Connection, row: Any, payload: dict[str, str], fields: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The action's effect, when Jira already shows it: the issue in the status (`fields`, when already read), or a
    comment ending in the marker among the newest COMMENTS_LOOKED_AT."""
    if row["operation"] == "transition":
        status = str((fields or _fields(on, row))["status"])
        return {"status": status} if status.casefold() == payload["to"].casefold() else None
    return _comment(on, row)


def _transition(on: Connection, row: Any, to: str) -> tuple[str, str]:
    """(id, target status) of the transition Jira offers from the issue's status to the status named `to`; Refused when
    it offers none."""
    choices = _list(_get(on, _issue(row) + "/transitions"), "transitions")

    def target(t: dict[str, Any]) -> str:
        found = t.get("to")
        return str(cast("dict[str, Any]", found).get("name") or "") if isinstance(found, dict) else ""

    for t in choices:
        if target(t) and target(t).casefold() == to.casefold() and t.get("id"):
            return str(t["id"]), target(t)
    names = ", ".join(sorted({target(t) for t in choices} - {""})) or "none"
    raise _oa().Refused(f"Jira offers no transition to {to!r} from the issue's status (it offers: {names})"[:300])


def document(text: str, mark: str) -> dict[str, Any]:
    """A comment as Jira's document format: a paragraph per blank-line-separated block (its lines kept), then the mark
    as a paragraph of its own."""
    paragraphs: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        lines = [line for line in block.split("\n") if line.strip()]
        content: list[dict[str, Any]] = []
        for i, line in enumerate(lines):
            if i:
                content.append({"type": "hardBreak"})
            content.append({"type": "text", "text": line})
        if content:
            paragraphs.append({"type": "paragraph", "content": content})
    paragraphs.append({"type": "paragraph", "content": [{"type": "text", "text": mark}]})
    return {"type": "doc", "version": 1, "content": paragraphs}


def dispatch(store: Any, row: Any) -> Any:
    """The one write, after asking whether its effect is already there: a receipt, a SafeRejection, Refused, or a raise
    (unknown) when the write may have landed."""
    OA = _oa()
    if row["operation"] in SYNC_OPERATIONS:
        return _sync_dispatch(store, row)
    raw = json.loads(row["payload"] or "{}")
    payload = _payload(str(row["operation"]), raw)
    closeout = isinstance(raw, dict) and bool(cast("dict[str, Any]", raw).get("closeout"))
    try:
        on = _connect(store, row)
    except JS.Unreadable as exc:
        raise OA.Refused(str(exc)) from None
    except OA.Refused:
        raise
    except Exception:  # noqa: BLE001 - the key could not be read: nothing was sent
        return OA.SafeRejection(RETRY_S, "The connection's key could not be read")
    try:
        fields = _fields(on, row) if closeout or row["operation"] == "transition" else None
        why = paused(fields, cast("dict[str, Any]", raw)) if closeout and fields else ""
        if why:
            return OA.SafeRejection(PAUSED_S, why, counted=False)
        already = _found(on, row, payload, fields)
        transition = ("", "")
        if not already and row["operation"] == "transition":
            transition = _transition(on, row, payload["to"])
    except _Answer as exc:
        if closeout and exc.reply.status == 404:  # gone, or the key cannot see it now: the close-out waits
            return OA.SafeRejection(PAUSED_S, "Jira no longer shows the issue: waiting until it is back", counted=False)
        if exc.reply.status in REFUSALS:
            raise OA.Refused(f"Jira answered {exc.reply.status} before the write") from None
        return OA.SafeRejection(exc.reply.retry_after or RETRY_S, f"Jira answered {exc.reply.status}")
    except JS.Busy:
        return OA.SafeRejection(BUSY_S, "Jira calls are busy")
    except OA.Refused:
        raise
    except _Unreadable as exc:
        return OA.SafeRejection(RETRY_S, str(exc))
    except Exception:  # noqa: BLE001 - a lookup Jira did not answer: nothing was written
        return OA.SafeRejection(RETRY_S, "Jira could not be reached before the write")
    if already:
        return {**already, "already": True}
    if row["operation"] == "transition":
        path, body = _issue(row) + "/transitions", {"transition": {"id": transition[0]}}
    else:
        path = _issue(row) + "/comment"
        body = {"body": document(payload["body"], marker(str(row["occurrence_key"])))}
    base, headers, params = on
    try:
        reply = JS.call("POST", f"{base}{path}", headers, params, JS.TIMEOUT_S, body)
    except JS.Busy:
        return OA.SafeRejection(BUSY_S, "Jira calls are busy")
    except Exception as exc:  # noqa: BLE001 - it may have landed: unknown, in words that never carry the key
        late = "Timeout" in type(exc).__name__
        raise RuntimeError("Jira could not be reached" + (" (timed out)" if late else "")) from None
    if reply.status == 429:
        return OA.SafeRejection(reply.retry_after or RETRY_S, "Jira answered 429")
    if closeout and reply.status == 404:  # the issue went between the read and the write: nothing written, it waits
        return OA.SafeRejection(PAUSED_S, "Jira no longer shows the issue: waiting until it is back", counted=False)
    if reply.status in REFUSALS:
        raise OA.Refused(f"Jira refused the {row['operation']} ({reply.status})")
    if not 200 <= reply.status < 300:
        raise RuntimeError(f"Jira answered {reply.status}")  # it may have acted: unknown
    if row["operation"] == "transition":
        return {"transition_id": transition[0], "status": transition[1]}
    got = reply.body
    return {"comment_id": str(cast("dict[str, object]", got).get("id") or "") if isinstance(got, dict) else ""}


def reconcile(store: Any, row: Any) -> "Settled | None":
    """An unknown row settled from Jira's own record: done when its effect is there (`_found`), else None. No record of
    it proves nothing (the attempt may still land, and Jira's 404 also means the key cannot see the issue), so it waits
    for the owner's confirm-sent. It only reads: the connection's read key will do. A sync write is settled by the
    engine's `look_up` (the issue shows the value it intended)."""
    if row["operation"] in SYNC_OPERATIONS:
        from . import issue_sync

        try:
            return issue_sync.look_up(store, row)
        except Exception:  # noqa: BLE001 - a read that fails proves nothing either way
            return None
    payload = _payload(str(row["operation"]), json.loads(row["payload"] or "{}"))
    try:
        on = _connect(store, row, write=False)
        found = _found(on, row, payload)
    except (JS.Unreadable, _Answer, _Unreadable):
        return None
    return _oa().Settled("done", {**found, "reconciled": True}) if found else None


# ----------------------------------------------------------------------------- two-way sync's writes


class Blocked(Exception):
    """A sync write Tico will not make as it stands: no transition reaches the status, the one that does asks for a
    field Tico would have to fill in, or the title is too long. Nothing was written; the row is blocked with `reason`,
    for the pair's owner."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Safe(Exception):
    """A sync call that failed before anything was written: tried again after `wait` seconds."""

    def __init__(self, wait: float, error: str):
        super().__init__(error)
        self.wait, self.error = wait, error


def _sync_dispatch(store: Any, row: Any) -> Any:
    """A sync write through the engine's `deliver`: a receipt, a SafeRejection, Refused, the row blocked
    (DispatchStopped) with Jira's reason, or a raise (unknown) when the write may have landed."""
    from . import issue_sync

    OA = _oa()
    try:
        return issue_sync.deliver(store, row)
    except Blocked as exc:
        with store.transaction() as c:
            saved = OA.settle(c, row, "blocked", error=exc.reason[:300], token=row["claim_token"])
        return OA.DispatchStopped("blocked" if saved else "lost")
    except _Safe as exc:
        return OA.SafeRejection(exc.wait, exc.error)
    except issue_sync.Stale as exc:  # stopped at its last permit: nothing was sent
        with store.transaction() as c:
            saved = OA.settle(c, row, "canceled", error=exc.reason[:300], token=row["claim_token"])
        return OA.DispatchStopped("canceled" if saved else "lost")


def _sync_on(conn: Any, *, write: bool) -> Connection:
    """(API address, headers, query) of a sync call (item_sources/jira.py `session`): Refused when the connection no
    longer has the key it needs, safe when the key could not be read."""
    try:
        return JS.session(conn.store, str(conn.connection_id), write=write)
    except JS.Unreadable as exc:
        raise _oa().Refused(str(exc)) from None
    except Exception:  # noqa: BLE001 - the key could not be read: nothing was sent
        raise _Safe(RETRY_S, "The connection's key could not be read") from None


def _sync_get(on: Connection, path: str, query: dict[str, str]) -> dict[str, object]:
    """A lookup before a sync write (or for its read-back): Jira's object; Refused for 400, 401 or 403; _Answer for
    404, which the caller reads; _Safe for anything else (nothing was written)."""
    try:
        return _get(on, path, query)
    except _Answer as exc:
        if exc.reply.status in REFUSALS and exc.reply.status != 404:
            raise _oa().Refused(f"Jira answered {exc.reply.status} before the write") from None
        if exc.reply.status == 404:
            raise
        raise _Safe(exc.reply.retry_after or RETRY_S, f"Jira answered {exc.reply.status}") from None
    except JS.Busy:
        raise _Safe(BUSY_S, "Jira calls are busy") from None
    except _Unreadable as exc:
        raise _Safe(RETRY_S, str(exc)) from None
    except Exception:  # noqa: BLE001 - a lookup Jira did not answer: nothing was written
        raise _Safe(RETRY_S, "Jira could not be reached before the write") from None


def _sync_write(on: Connection, method: str, path: str, body: object, what: str, *, blocked: bool = False) -> JS.Reply:
    """The one sync write: Jira's 2xx answer, _Safe for 429 or busy, Blocked for 400 where `blocked` (Jira refused
    what the write would need), Refused for 400, 401, 403 or 404, and a raise (unknown) for anything else."""
    base, headers, params = on
    try:
        reply = JS.call(method, f"{base}{path}", headers, params, JS.TIMEOUT_S, body)
    except JS.Busy:
        raise _Safe(BUSY_S, "Jira calls are busy") from None
    except Exception as exc:  # noqa: BLE001 - it may have landed: unknown, in words that never carry the key
        late = "Timeout" in type(exc).__name__
        raise RuntimeError("Jira could not be reached" + (" (timed out)" if late else "")) from None
    if reply.status == 429:
        raise _Safe(reply.retry_after or RETRY_S, "Jira answered 429")
    if reply.status == 400 and blocked:
        raise Blocked(f"Jira refused the {what}: {_errors(reply.body)}"[:300])
    if reply.status in REFUSALS:
        raise _oa().Refused(f"Jira refused the {what} ({reply.status})")
    if not 200 <= reply.status < 300:
        raise RuntimeError(f"Jira answered {reply.status}")  # it may have acted: unknown
    return reply


def _errors(body: object) -> str:
    """Jira's own words for a 400: its error messages, and the fields it named."""
    got = cast("dict[str, Any]", body) if isinstance(body, dict) else {}
    messages = [str(m) for m in cast("list[object]", got.get("errorMessages") or []) if isinstance(m, str)]
    fields = cast("dict[str, object]", got.get("errors")) if isinstance(got.get("errors"), dict) else {}
    named = [f"{k}: {v}" for k, v in fields.items() if isinstance(v, str)]
    return "; ".join(messages + named) or "no reason given (400)"


def set_title(conn: Any, id: str, title: str) -> dict[str, Any]:
    """Set the issue's summary (PUT the issue's `fields.summary`) to the title as Jira keeps it (one line). Blocked,
    with nothing written, for an empty title or one longer than JS.MAX_TITLE: it is never cut short."""
    text = JS.SYNC.normalize_title(title)
    if not text:
        raise Blocked("A Jira issue's summary cannot be empty")
    if len(text) > JS.MAX_TITLE:
        raise Blocked(f"Too long for Jira by {len(text) - JS.MAX_TITLE} characters: Tico never cuts a title short")
    on = _sync_on(conn, write=True)
    _last_check(conn, [])
    _sync_write(on, "PUT", f"/rest/api/3/issue/{quote(id)}", {"fields": {"summary": text}}, "title")
    return {"title": text}


def _last_check(conn: Any, ids: list[str]) -> None:
    """The engine's last permit, just before the write goes (issue_sync `Connection.check`): raises issue_sync.Stale
    when the write may no longer go."""
    check = getattr(conn, "check", None)
    if check is not None:
        check(ids)


def _required(transition: dict[str, Any]) -> list[str]:
    """The fields the transition's screen requires that have no default: what moving through it would need Tico to
    fill in."""
    fields = transition.get("fields")
    named = cast("dict[str, object]", fields) if isinstance(fields, dict) else {}
    out: list[str] = []
    for field_id, meta in named.items():
        got = cast("dict[str, Any]", meta) if isinstance(meta, dict) else {}
        if got.get("required") is True and got.get("hasDefaultValue") is not True:
            out.append(str(got.get("name") or field_id))
    return out


def set_status(conn: Any, id: str, status_id: str) -> dict[str, Any]:
    """Move the issue to the status whose immutable id is `status_id`, through a transition Jira offers to exactly that
    status (never matched by name: two workflows may share one). Blocked, with nothing written, when no transition
    reaches it, when each that does needs a field Tico would have to fill in, or when Jira refuses the transition for
    what it needs (400)."""
    on = _sync_on(conn, write=True)
    path = f"/rest/api/3/issue/{quote(id)}/transitions"
    try:
        choices = _list(_sync_get(on, path, {"expand": "transitions.fields"}), "transitions")
    except _Answer:  # 404: the issue is gone or the key cannot see it
        raise _oa().Refused("Jira answered 404 before the write") from None
    except _Unreadable as exc:
        raise _Safe(RETRY_S, str(exc)) from None

    def target(t: dict[str, Any]) -> dict[str, Any]:
        found = t.get("to")
        return cast("dict[str, Any]", found) if isinstance(found, dict) else {}

    reaching = [t for t in choices if str(target(t).get("id") or "") == status_id and t.get("id")]
    if not reaching:
        names = ", ".join(sorted({str(target(t).get("name") or "") for t in choices} - {""})) or "none"
        raise Blocked(f"Jira offers no transition to status {status_id} from the issue's status (it offers: {names})")
    free = [t for t in reaching if not _required(t)]
    if not free:
        asks = ", ".join(sorted({f for t in reaching for f in _required(t)}))
        raise Blocked(
            f"The transition to {target(reaching[0]).get('name') or status_id} needs fields Tico never fills in: {asks}"
        )
    chosen = free[0]
    try:  # the ids Jira answers to now (it moved: a new key), for close-out's claim on any of them
        now = _sync_get(on, f"/rest/api/3/issue/{quote(id)}", {"fields": "status"})
    except _Answer:
        raise _oa().Refused("Jira answered 404 before the write") from None
    except _Unreadable as exc:
        raise _Safe(RETRY_S, str(exc)) from None
    _last_check(conn, [str(now.get(k)) for k in ("id", "key") if now.get(k)])
    _sync_write(on, "POST", path, {"transition": {"id": str(chosen["id"])}}, "transition", blocked=True)
    return {"transition_id": str(chosen["id"]), "status_id": status_id, "status": str(target(chosen).get("name") or "")}


def read_back(conn: Any, id: str, field: str) -> str | None:
    """The field as Jira shows it now, read back for an unknown write and before each one: the summary as a title
    (one line), or the status's id. None when Jira does not show the issue (404) or names no such value."""
    on = _sync_on(conn, write=False)
    try:
        answer = _sync_get(on, f"/rest/api/3/issue/{quote(id)}", {"fields": "summary,status"})
    except _Answer:
        return None
    fields = cast("dict[str, Any]", answer.get("fields")) if isinstance(answer.get("fields"), dict) else {}
    if field == "title":
        summary = fields.get("summary")
        return JS.SYNC.normalize_title(summary) if isinstance(summary, str) else None
    status = cast("dict[str, Any]", fields.get("status")) if isinstance(fields.get("status"), dict) else {}
    found = status.get("id")
    return found if isinstance(found, str) and found else None
