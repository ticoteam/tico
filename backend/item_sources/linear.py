# pyright: strict
"""Linear as a source (backend/item_sources) and a two-way sync provider (backend/issue_sync.py): issue links, the
workspace binding of the connection they come through, and `SYNC`, what the engine reads and writes issues with.

A link to a Linear issue (`https://linear.app/<workspace>/issue/ENG-12[/slug]`) is stored typed (source linear, item
type issue, key `ENG-12`, upper case) with the connection bound to its workspace (`site`, the workspace's `urlKey`).
A link in a workspace no connection is bound to stays a plain link. No requirement asks anything of an issue.

Who Tico reads and writes as. Only a company record integration (`tool_services.RECORD_INTEGRATION`: an administrator
marked it as holding records, nobody keeps it for themselves, no bot made it) on Linear's API host, with a shared read
and write key (`SHARED_KEY`: no holder), and bound to one Linear workspace (`bind`, migration
20261201050000_linear_workspaces). An administrator binds it after Tico asked Linear who the key acts as: a workspace
OAuth app (Linear's `viewer.app`, a token made with `actor=app`, formerly `actor=application`), or a key the administrator designates as a
service account. Anything else is refused: a person's own key (a viewer that is not an app, not designated), a key a
person or bot holds, a tool a bot made. The binding names the exact key and its revision, so a replaced or edited key
unbinds the connection and its pairs end (issue_sync.connection_changed). Every query Tico sends asks Linear for the
viewer again (`VIEWER`) and refuses to go on when its organization, its id or, for an app, its being an app changed.

A pair is consented by the issue's identifier as the link names it (`ENG-12`), and the engine promotes it to the
issue's UUID at its first read (issue_sync.py `_promote`), keeping the identifier beside it as its key: the UUID never
changes, the identifier does when the issue moves to another team. An issue's scope is its team's key (`ENG`): what the
engine compares (`issue_sync_providers.Provider.scope`). `issue(id:)` takes either the identifier or the UUID, while
the batch filter `issues(filter: { id: { in } })` matches UUIDs only, so `read_many` reads an identifier on its own.

GraphQL answers are checked strictly (`classify`): an HTTP 200 with `errors` is not data. A refusal (the key, the
workspace, the input or the issue refused: Linear acted on nothing and will not on a retry), a retryable answer (rate
limited: nothing acted on), and anything else, an answer that cannot be read included, unknown. A read treats unknown as
"not read this time"; a write (backend/outbound_linear.py) leaves it unknown for the outbound gate to reconcile.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import urlsplit

from .. import issue_sync_providers as P
from ..tool_services import RECORD_INTEGRATION, SHARED_KEY
from . import Condition, Item, hosts
from . import http
from .http import MAX_BODY as MAX_BODY
from .http import TIMEOUT_S as TIMEOUT_S
from .http import Busy as Busy
from .http import Reply as Reply
from .http import wait_for as _wait

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

SOURCE, ISSUE = "linear", "issue"
NAME = "Linear"
ITEMS = {ISSUE: Item(ISSUE, "Issue")}
CONDITIONS: dict[str, Condition] = {}
API_HOST = "api.linear.app"
API = f"https://{API_HOST}/graphql"
MAX_IN_FLIGHT = 2
PAGE = 50  # issues asked for in one query
PASS_BUDGET_S = 30.0  # no page of a read starts after the read has spent this long
IDENTIFIER_RESERVE_S = TIMEOUT_S  # of a pass, kept for identifier reads: UUID pages stop this early
MAX_TITLE = 255
RETRY_S = 60.0  # a retryable answer without its own wait
HTTP = http.Pool(NAME)
TRANSPORT: Any = None  # tests: an httpx.MockTransport at the network edge
CLOCK: Callable[[], float] = time.monotonic
_TURN: dict[str, int] = {}  # connection id: where its next pass starts reading identifiers (`read_many`)
AGENT = "Tico-linear"

KEY = re.compile(r"^([A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*)$")
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
ISSUE_URL = re.compile(
    r"^(?i:https://linear\.app)/([A-Za-z0-9][A-Za-z0-9_-]*)/issue/([A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*)"
    r"(?:/[^\s?#]*)?(?:[?#]\S*)?$"
)
LINE_BREAKS = re.compile(r"[\r\n\t\v\f]+")


def match_key(item_type: str, text: str) -> str | None:
    """An issue identifier (`eng-12` or `ENG-12`) as Linear spells it, `ENG-12`; None for anything else."""
    found = KEY.match(text.strip()) if item_type == ISSUE else None
    return found.group(1).upper() if found else None


def match_link(url: str) -> tuple[str, str] | None:
    """(item type, item key) of a Linear issue link, or None."""
    found = ISSUE_URL.match(url.strip())
    return (ISSUE, found.group(2).upper()) if found else None


def site(url: str) -> str | None:
    """The workspace a Linear issue link is in (its `urlKey`, lower case), or None for any other link."""
    found = ISSUE_URL.match(url.strip())
    return found.group(1).lower() if found else None


def ref(key: str, connection_id: str) -> str:
    """An issue as item_sources.parse_ref reads it: `linear:issue:ENG-12@<tool id>`."""
    return f"{SOURCE}:{ISSUE}:{key}@{connection_id}"


def url_of(workspace: str, key: str) -> str:
    return f"https://linear.app/{workspace}/issue/{key}"


# ----------------------------------------------------------------------------- the connection and its binding


def _on_api(tool: Any) -> bool:
    """Whether a tool calls Linear's API: https on api.linear.app and no other host, one key sent as it is."""
    base = str(tool["base_url"] or "")
    parts = urlsplit(base)
    return (
        parts.scheme == "https"
        and parts.netloc.lower() in (API_HOST, f"{API_HOST}:443")
        and parts.path.rstrip("/") in ("", "/graphql")
        and not (parts.query or parts.fragment)
        and hosts(base, tool["sites"]) == {API_HOST}
        and not str(tool["auth_template"] or "")
    )


def key_of(conn: "sqlite3.Connection", connection_id: str) -> Any:
    """The shared read and write key a Linear call through a record integration goes with (the oldest), or None."""
    return conn.execute(
        f"SELECT k.* FROM credentials k JOIN tools tl ON tl.id = k.tool_id WHERE tl.id=? AND {RECORD_INTEGRATION} "
        f"AND {SHARED_KEY} AND k.access_level = 'read_write' ORDER BY k.created_at, k.id LIMIT 1",
        (connection_id,),
    ).fetchone()


def eligible(conn: "sqlite3.Connection", connection_id: str) -> str:
    """Why a tool cannot be bound to a Linear workspace ('' when it can): it must be a company record integration on
    Linear's API with a shared read and write key."""
    tool = conn.execute("SELECT * FROM tools WHERE id=?", (connection_id,)).fetchone()
    if tool is None:
        return "No such connection"
    if not conn.execute(f"SELECT 1 FROM tools tl WHERE tl.id=? AND {RECORD_INTEGRATION}", (connection_id,)).fetchone():
        return f"{tool['name']} is not a company record integration: a person's or a bot's own tool never syncs"
    if not _on_api(tool):
        return f"{tool['name']} does not call Linear's API ({API}) with one key"
    if key_of(conn, connection_id) is None:
        return f"{tool['name']} has no shared read and write key: a key a person or a bot holds never syncs"
    return ""


def bound(conn: "sqlite3.Connection", connection_id: str | None = None) -> dict[str, Row]:
    """{tool id: its binding} of every connection Linear sync goes through, or of the one `connection_id` names: still
    `eligible`, and bound with the very key (and revision) a call would use now."""
    one = "WHERE tool_id=? " if connection_id is not None else ""
    found: dict[str, Row] = {}
    for row in conn.execute(
        f"SELECT * FROM linear_workspaces {one}ORDER BY tool_id",
        (connection_id,) if connection_id is not None else (),
    ).fetchall():
        binding = dict(row)
        tool_id = str(binding["tool_id"])
        if eligible(conn, tool_id):
            continue
        key = key_of(conn, tool_id)
        if str(key["id"]) != binding["credential_id"] or int(key["revision"]) != int(binding["credential_revision"]):
            continue
        found[tool_id] = binding
    return found


def integrations(conn: "sqlite3.Connection", connection_id: str | None = None) -> dict[str, str]:
    """{tool id: workspace} of the connections Linear sync goes through (`bound`)."""
    return {tool_id: str(b["url_key"]) for tool_id, b in bound(conn, connection_id).items()}


def integration(conn: "sqlite3.Connection", connection_id: str) -> bool:
    return bool(bound(conn, connection_id))


def serving(conn: "sqlite3.Connection", workspace: str, *, for_lookup: bool = False) -> list[str]:
    """The ids of the connections bound to a workspace, sorted. `for_lookup` counts a binding whose key has changed
    since, so a link typed before still finds its connection."""
    if for_lookup:
        return [
            str(r[0])
            for r in conn.execute(
                "SELECT tool_id FROM linear_workspaces WHERE url_key=? ORDER BY tool_id", (workspace,)
            )
        ]
    return sorted(tool_id for tool_id, on in integrations(conn).items() if on == workspace)


# ----------------------------------------------------------------------------- answers: strict GraphQL


REFUSAL, RETRYABLE, UNKNOWN = "refusal", "retryable", "unknown"
# Linear's error codes (`extensions.code`, else `extensions.type`, spelled any way) that say it acted on nothing and
# will not on a retry: the key, the workspace's plan, the input or the issue.
REFUSALS = frozenset(
    {
        "AUTHENTICATION_ERROR",
        "AUTHENTICATIONERROR",
        "FORBIDDEN",
        "INVALID_INPUT",
        "INVALIDINPUT",
        "BAD_USER_INPUT",
        "FEATURE_NOT_ACCESSIBLE",
        "FEATURENOTACCESSIBLE",
        "USER_ERROR",
        "USERERROR",
        "GRAPHQL_VALIDATION_FAILED",
        "GRAPHQL_PARSE_FAILED",
        "ENTITY_NOT_FOUND",
        "NOT_FOUND",
        "INVALID_TOKEN",
        "USAGE_LIMIT_EXCEEDED",
    }
)
NOT_FOUND = frozenset({"ENTITY_NOT_FOUND", "NOT_FOUND"})
# refused about the one issue asked for (the key may not see it, or Linear no longer takes its identifier), never about
# the key: `read_many` skips that issue and reads the rest. Any other refusal (the key, its plan or its limits) stops it.
ISSUE_REFUSALS = NOT_FOUND | frozenset(
    {"FORBIDDEN", "INVALID_INPUT", "INVALIDINPUT", "BAD_USER_INPUT", "USER_ERROR", "USERERROR"}
)
RETRYABLES = frozenset({"RATELIMITED", "RATE_LIMITED"})  # refused before anything was done: try again later


class Refusal(Exception):
    """Linear refused: nothing was done, and a retry would be refused too. `codes`: Linear's error codes, if any."""

    def __init__(self, words: str, codes: tuple[str, ...] = ()):
        super().__init__(words)
        self.codes = codes


class Retry(Exception):
    """Nothing was done; try again after `after` seconds."""

    def __init__(self, words: str, after: float = RETRY_S):
        super().__init__(words)
        self.after = after


class Unknown(Exception):
    """An answer that does not say what happened."""


def _code(error: object) -> str:
    extensions = cast("dict[str, object]", error).get("extensions") if isinstance(error, dict) else None
    got = cast("dict[str, object]", extensions) if isinstance(extensions, dict) else {}
    code = got.get("code") or got.get("type") or ""
    return re.sub(r"[\s-]+", "_", str(code).strip()).upper()


def codes_of(body: object) -> tuple[str, ...]:
    """The error codes of a GraphQL answer, in order."""
    errors = cast("dict[str, object]", body).get("errors") if isinstance(body, dict) else None
    return tuple(_code(e) for e in cast("list[object]", errors)) if isinstance(errors, list) else ()


def classify(status: int, body: object, cut: bool = False) -> tuple[str, str] | None:
    """What a GraphQL answer says when it is not plain data: (REFUSAL, RETRYABLE or UNKNOWN, words that never carry a
    key), or None for data to read. `errors` makes even an HTTP 200 one of the three: every error a refusal is a
    refusal, any rate limit with no unknown is retryable, and anything else (no code, a code Tico does not know, an
    internal error) unknown, since part of it may have been done."""
    if cut:
        return UNKNOWN, f"{NAME}'s answer was too long to read"
    errors = cast("dict[str, object]", body).get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors:
        codes = [_code(e) for e in cast("list[object]", errors)]
        said = ", ".join(sorted({c or "no code" for c in codes}))
        if all(c in REFUSALS for c in codes):
            return REFUSAL, f"{NAME} refused ({said})"
        if all(c in REFUSALS or c in RETRYABLES for c in codes):
            return RETRYABLE, f"{NAME} is rate limiting ({said})"
        return UNKNOWN, f"{NAME} answered with errors ({said})"
    if status == 429:
        return RETRYABLE, f"{NAME} answered 429"
    if status in (400, 401, 403):
        return REFUSAL, f"{NAME} answered {status}"
    if not 200 <= status < 300:
        return UNKNOWN, f"{NAME} answered {status}"
    data = cast("dict[str, object]", body).get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return UNKNOWN, f"{NAME}'s answer has no data"
    return None


# ----------------------------------------------------------------------------- calls


@dataclass(frozen=True)
class On:
    """A call's way in: the headers (with the key), and the binding the answer's viewer must still match."""

    headers: dict[str, str]
    binding: Row


VIEWER = "viewer { id app organization { id urlKey } }"


def connect(conn: "sqlite3.Connection", vault: Any, connection_id: str) -> On:
    """The headers of a call through a bound connection's key (`bound`), or Refusal. Runs in a write transaction:
    decrypting may reseal the key in place."""
    from .. import tool_services as _tool_services

    TS: Any = _tool_services
    binding = bound(conn, connection_id).get(connection_id)
    if binding is None:
        raise Refusal(f"The connection is not a {NAME} record integration bound to one workspace")
    tool = conn.execute("SELECT * FROM tools WHERE id=?", (connection_id,)).fetchone()
    key = key_of(conn, connection_id)
    secret = str(vault.cipher.decrypt(conn, key))
    try:
        auth = cast("tuple[dict[str, str], dict[str, str]]", TS.apply_auth(tool["auth_scheme"], secret, ""))
    except ValueError:
        raise Refusal(f"{tool['name']} has an auth scheme Tico does not know") from None
    headers, params = auth
    if params:
        raise Refusal(f"{tool['name']} sends its key in the address: {NAME} takes it in a header")
    return On({**headers, "Accept": "application/json", "User-Agent": AGENT}, binding)


def open_on(store: Any, connection_id: str) -> On:
    """`connect` in its own transaction, with the server's vault."""
    from .. import outbound_actions as _outbound_actions

    OA: Any = _outbound_actions
    vault = OA.vault()
    if vault is None or getattr(vault, "store", store) is not store:
        from ..credentials import Vault

        vault = Vault(store)
    with store.transaction() as conn:
        return connect(conn, vault, connection_id)


def call(headers: dict[str, str], document: object, seconds: float = TIMEOUT_S) -> Reply:
    """One bounded POST of a GraphQL document to Linear's API."""
    return HTTP.call(
        "POST",
        seconds,
        lambda ends: http.request(NAME, "POST", API, headers, {}, ends, document, MAX_BODY, transport=TRANSPORT),
        limit=MAX_IN_FLIGHT,
        wait_for_reply=_wait,
    )


def graphql(
    headers: dict[str, str], name: str, query: str, variables: Row, seconds: float = TIMEOUT_S, *, write: bool = False
) -> dict[str, object]:
    """Linear's `data` for one operation, or Refusal, Retry or Unknown as `classify` says. Busy and a call that fails
    on the way (the address, a timeout) are raised as they are: the caller says what that means for it. For a `write`,
    errors beside data are Unknown whatever their codes: GraphQL answers a field that failed beside one that was done,
    so the write may have landed and only reading it back can say."""
    reply = call(headers, {"operationName": name, "query": query, "variables": variables}, seconds)
    said = classify(reply.status, reply.body, reply.cut)
    if said is not None and write and _has_data(reply.body):
        raise Unknown(f"{said[1]}, beside an answer")
    if said is not None:
        kind, words = said
        if kind == REFUSAL:
            raise Refusal(words, codes_of(reply.body))
        if kind == RETRYABLE:
            raise Retry(words, reply.retry_after if reply.retry_after is not None else RETRY_S)
        raise Unknown(words)
    return cast("dict[str, object]", cast("dict[str, object]", reply.body)["data"])


def read(on: On, name: str, query: str, variables: Row, seconds: float = TIMEOUT_S) -> dict[str, object]:
    """A query whose document asks for the viewer too (`VIEWER`): its data once the viewer is still the one the
    connection was bound to. A failure that is not a refusal is Retry: a read changes nothing."""
    try:
        data = graphql(on.headers, name, query, variables, seconds)
    except (Refusal, Retry, Busy):
        raise
    except Unknown as exc:  # an unreadable answer: a read changed nothing
        raise Retry(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - no answer: a read changed nothing
        late = "Timeout" in type(exc).__name__
        raise Retry(f"{NAME} could not be reached" + (" (timed out)" if late else "")) from None
    check_viewer(data, on.binding)
    return data


def _has_data(body: object) -> bool:
    """Whether a GraphQL answer carries any field's value in `data`."""
    data = cast("dict[str, object]", body).get("data") if isinstance(body, dict) else None
    return isinstance(data, dict) and any(v is not None for v in cast("dict[str, object]", data).values())


def object_of(value: object) -> dict[str, object] | None:
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def check_viewer(data: dict[str, object], binding: Row) -> None:
    """Refusal unless the answer's viewer is the one the connection was bound to: the same organization and id, and
    still an app when it was bound as one. The workspace tenant check of every call."""
    viewer = object_of(data.get("viewer"))
    organization = object_of(viewer.get("organization")) if viewer else None
    if viewer is None or organization is None:
        raise Retry(f"{NAME}'s answer did not say who the key acts as")
    if organization.get("id") != binding["organization_id"]:
        raise Refusal(f"The key now acts for another {NAME} workspace than the one this connection is bound to")
    if viewer.get("id") != binding["viewer_id"]:
        raise Refusal(f"The key now acts as someone else in {NAME} than when it was bound")
    if binding["actor"] == "application" and viewer.get("app") is not True:
        raise Refusal(f"The key no longer acts as a {NAME} workspace app")


# ----------------------------------------------------------------------------- binding a connection to its workspace


def who(headers: dict[str, str]) -> dict[str, object]:
    """Linear's viewer for a key: {id, app, organization: {id, urlKey}}, or Refusal, Retry or Unknown."""
    data = graphql(headers, "LinearViewer", f"query LinearViewer {{ {VIEWER} }}", {})
    viewer = object_of(data.get("viewer"))
    organization = object_of(viewer.get("organization")) if viewer else None
    if (
        viewer is None
        or organization is None
        or not isinstance(viewer.get("id"), str)
        or not isinstance(viewer.get("app"), bool)
        or not isinstance(organization.get("id"), str)
        or not isinstance(organization.get("urlKey"), str)
        or not organization.get("urlKey")
    ):
        raise Unknown(f"{NAME}'s answer did not say who the key acts as")
    return viewer


def bind(store: Any, vault: Any, who_binds: Any, connection_id: str, service_account: bool) -> Row:
    """Bind a connection to the Linear workspace its key acts in: a credential administrator's act. Tico asks Linear
    who the key acts as first; a person's own key is refused unless the administrator designates it as a service
    account (`service_account`). Binding to another workspace than before ends the connection's pairs."""
    from .. import credentials as _credentials
    from .. import issue_sync as _issue_sync
    from .. import tool_services as _tool_services
    from ..store import H as _H
    from ..store import Problem

    C: Any = _credentials
    S: Any = _issue_sync
    TS: Any = _tool_services
    H: Any = _H
    with store.transaction() as conn:
        C.require_admin(conn, who_binds, vault.admins)
        why = eligible(conn, connection_id)
        if why:
            raise Problem("record_integration", why, 404 if why == "No such connection" else 422)
        tool = conn.execute("SELECT * FROM tools WHERE id=?", (connection_id,)).fetchone()
        key = key_of(conn, connection_id)
        sent = (str(key["id"]), int(key["revision"]))
        secret = str(vault.cipher.decrypt(conn, key))
        scheme = str(tool["auth_scheme"] or "")
        try:
            headers, params = cast("tuple[dict[str, str], dict[str, str]]", TS.apply_auth(scheme, secret, ""))
        except ValueError:
            raise Problem("record_integration", f"{tool['name']} has an auth scheme Tico does not know", 422) from None
        if params:
            raise Problem(
                "record_integration", f"{tool['name']} sends its key in the address: {NAME} takes it in a header", 422
            )
    try:
        viewer = who({**headers, "Accept": "application/json", "User-Agent": AGENT})
    except Refusal as exc:
        raise Problem("linear_refused", f"{exc}: check the key", 422) from None
    except Exception:  # noqa: BLE001 - Linear down, rate limiting or unreadable: nothing is bound
        raise Problem("linear_unreachable", f"{NAME} could not say who the key acts as: try again", 502) from None
    app = viewer.get("app") is True
    if not app and not service_account:
        raise Problem(
            "personal_key",
            f"This key acts as a person in {NAME}. Sync takes a workspace OAuth app (a token made with actor=app), or a key "
            "an administrator designates as a service account",
            422,
        )
    organization = cast("dict[str, object]", viewer["organization"])
    with store.transaction() as conn:
        key = key_of(conn, connection_id)
        now_tool = conn.execute("SELECT auth_scheme FROM tools WHERE id=?", (connection_id,)).fetchone()
        same_key = key is not None and (str(key["id"]), int(key["revision"])) == sent
        if (
            not same_key
            or now_tool is None
            or str(now_tool["auth_scheme"] or "") != scheme
            or eligible(conn, connection_id)
        ):
            raise Problem(
                "key_changed",
                "The connection's key, or how it is sent, changed while Tico asked Linear: bind it again",
                409,
            )
        before = conn.execute("SELECT * FROM linear_workspaces WHERE tool_id=?", (connection_id,)).fetchone()
        now = H.now()
        conn.execute(
            "INSERT INTO linear_workspaces(tool_id, credential_id, credential_revision, organization_id, url_key, "
            "viewer_id, actor, bound_by, bound_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(tool_id) DO UPDATE SET "
            "credential_id=excluded.credential_id, credential_revision=excluded.credential_revision, "
            "organization_id=excluded.organization_id, url_key=excluded.url_key, viewer_id=excluded.viewer_id, "
            "actor=excluded.actor, bound_by=excluded.bound_by, bound_at=excluded.bound_at",
            (
                connection_id,
                sent[0],
                sent[1],
                str(organization["id"]),
                str(organization["urlKey"]).lower(),
                str(viewer["id"]),
                "application" if app else "service_account",
                who_binds.actor,
                now,
            ),
        )
        if before is not None and (
            before["organization_id"] != organization["id"] or before["url_key"] != str(organization["urlKey"]).lower()
        ):
            S.detach_connection(conn, connection_id, "workspace_changed", who_binds.actor)
        H.event(
            conn,
            who_binds.actor,
            "linear.bound",
            connection_id,
            {"workspace": str(organization["urlKey"]).lower(), "actor": "application" if app else "service_account"},
        )
        return dict(conn.execute("SELECT * FROM linear_workspaces WHERE tool_id=?", (connection_id,)).fetchone())


# ----------------------------------------------------------------------------- SYNC: what the engine reads and writes

ISSUE_FIELDS = "id identifier url title updatedAt state { id name type } team { id key }"
ISSUES = (
    "query LinearIssues($ids: [ID!]!, $first: Int!, $after: String) { "
    f"{VIEWER} "
    "issues(filter: { id: { in: $ids } }, first: $first, after: $after, includeArchived: true) { "
    f"nodes {{ {ISSUE_FIELDS} }} pageInfo {{ hasNextPage endCursor }} }} }}"
)
ONE = f"query LinearIssue($id: String!) {{ {VIEWER} issue(id: $id) {{ {ISSUE_FIELDS} }} }}"
STATES = (
    "query LinearStates($filter: WorkflowStateFilter, $first: Int!, $after: String) { "
    f"{VIEWER} "
    "workflowStates(filter: $filter, first: $first, after: $after) { "
    "nodes { id name type team { id key } } pageInfo { hasNextPage endCursor } } }"
)
STATE_PAGE = 250
STATE_PAGES = 20  # 5,000 states: past that the list is not answered at all, rather than answered short
TENANT = f"query LinearTenant {{ {VIEWER} }}"
CATEGORIES = ("triage", "backlog", "unstarted", "started", "completed", "canceled", "duplicate")


class Issue(NamedTuple):
    """An issue as Linear answered it: its UUID (`external_id`, never changes), its identifier for people (`ENG-12`,
    changes when it moves team), its URL, title, status, team (key and UUID) and `updatedAt` (the revision)."""

    external_id: str
    identifier: str
    url: str
    title: str
    status_id: str
    status_name: str
    category: str
    scope: str
    team_id: str
    revision: str


def issue_of(node: object) -> Issue | None:
    """An issue node read strictly: None unless every field the sync uses is there and the right type."""
    got = object_of(node)
    state = object_of(got.get("state")) if got else None
    team = object_of(got.get("team")) if got else None
    if got is None or state is None or team is None:
        return None
    texts = (
        got.get("id"),
        got.get("identifier"),
        got.get("url"),
        got.get("title"),
        got.get("updatedAt"),
        state.get("id"),
        state.get("name"),
        state.get("type"),
        team.get("id"),
        team.get("key"),
    )
    if not all(isinstance(t, str) and t for t in texts):
        return None
    return Issue(
        str(got["id"]),
        str(got["identifier"]).upper(),
        str(got["url"]),
        str(got["title"]),
        str(state["id"]),
        str(state["name"]),
        str(state["type"]),
        str(team["key"]).upper(),
        str(team["id"]),
        str(got["updatedAt"]),
    )


def id_of(ref: str) -> str | None:
    """What Linear's `issue(id:)` takes for a reference: a UUID, an identifier, or an issue link's identifier."""
    text = ref.strip()
    if UUID.match(text):
        return text.lower()
    found = match_link(text)
    if found:
        return found[1]
    return match_key(ISSUE, text)


class LinearSync:
    """Linear's `SYNC` (issue_sync.Sync's contract). Each call opens its own way in through the pair's connection
    (`open_on`) and checks the viewer on every query (`read`)."""

    max_title = MAX_TITLE

    def tenant(self, conn: Any) -> str:
        """Linear's `viewer.organization.id` for the connection's key, once it is the bound one."""
        on = open_on(conn.store, conn.connection_id)
        data = read(on, "LinearTenant", TENANT, {})
        return str(cast("dict[str, object]", cast("dict[str, object]", data["viewer"])["organization"])["id"])

    def issue(self, conn: Any, ref: str) -> Issue | None:
        """The issue a UUID, identifier or link names, or None when Linear has none the key can see."""
        wanted = id_of(ref)
        if wanted is None:
            return None
        on = open_on(conn.store, conn.connection_id)
        workspace = site(ref.strip())
        if workspace is not None and workspace != str(on.binding.get("url_key") or ""):
            return None  # a link into another workspace never names this workspace's issue of the same key
        return self._look(on, wanted)[0]

    def resolve(self, conn: Any, ref: str) -> Row | None:
        """The issue a UUID, identifier or link names, read now: its immutable `external_id` (the UUID), its display
        `key` (the identifier, `ENG-12`), `url`, `title`, `status_id`, `status_name`, `category` (the state type),
        `scope` (the team key), `team_id` and `scope_key` (both the team's UUID) and `revision` (`updatedAt`). None when Linear has no such issue."""
        found = self.issue(conn, ref)
        if found is None:
            return None
        row = found._asdict()
        row["key"] = row.pop("identifier")
        row["scope_key"] = row["team_id"]  # the scope's other name (issue_sync.Sync): the team's UUID
        return row

    def normalize_title(self, text: str) -> str:
        """A title as Linear keeps it: one line (each run of line breaks and tabs is one space), its ends trimmed."""
        return LINE_BREAKS.sub(" ", text).strip()

    def read_many(self, conn: Any, ids: list[str]) -> dict[str, Any]:
        """{id: Remote} of the issues Linear answered, each under the id it was asked by, whatever their status (a
        completed or canceled issue is read too, so a reopen is seen) and archived ones included. UUIDs go first, PAGE
        at a time through `issues(filter: { id: { in } })`, which matches UUIDs only, and start no query once only
        IDENTIFIER_RESERVE_S of PASS_BUDGET_S is left. An identifier (`ENG-12`: a pair not promoted to its UUID yet)
        is read on its own through `issue(id:)` in what is left, starting where the connection's last pass stopped,
        so an identifier that never answers holds back neither the UUIDs nor the other identifiers. A call that
        fails is skipped and the rest go on; with nothing read, its error is raised so the engine reads again on its
        next wake. An identifier Linear refuses on its own (ISSUE_REFUSALS) is skipped too, its refusal raised only
        when nothing was read; any other refusal, of the key itself, is raised."""
        wanted = [i for i in dict.fromkeys(ids) if i]
        if not wanted:
            return {}
        on = open_on(conn.store, conn.connection_id)
        deadline, out = CLOCK() + PASS_BUDGET_S, cast("dict[str, Any]", {})
        asked = {id_of(i) or i: i for i in wanted}
        alone = [i for i in asked if not UUID.match(i)]
        batched = [i for i in asked if UUID.match(i)]
        failed: Exception | None = None
        for at in range(0, len(batched), PAGE):
            page = {i: asked[i] for i in batched[at : at + PAGE]}
            found: list[Issue] = []
            try:
                done = self._page(on, list(page), deadline - (IDENTIFIER_RESERVE_S if alone else 0.0), found)
            except (Retry, Busy) as exc:  # no answer, or every slot busy: the rest is read on the next pass
                failed, done = exc, False
            for issue in found:
                key = page.get(issue.external_id.lower())
                if key is not None:
                    out[key] = _remote(issue)
            if not done:
                break
        start = _TURN.get(conn.connection_id, 0) % len(alone) if alone else 0
        looked = 0
        for ident in alone[start:] + alone[:start]:
            try:
                issue, done = self._look(on, ident, deadline)
            except Refusal as exc:
                if not exc.codes or not set(exc.codes) <= ISSUE_REFUSALS:
                    raise
                failed, issue, done = exc, None, True  # this issue only: the others are read; it, on a later pass
            except (Retry, Busy) as exc:  # no answer, or every slot busy: this one is read on a later pass
                failed, issue, done = exc, None, True
            if not done:
                break
            looked += 1
            if issue is not None:
                out[asked[ident]] = _remote(issue)
        if alone:
            _TURN[conn.connection_id] = start + max(looked, 1)
        if failed is not None and not out:
            raise failed
        return out

    def _look(self, on: On, ident: str, deadline: float | None = None) -> tuple[Issue | None, bool]:
        """(the issue a UUID or identifier names through `issue(id:)`, None when Linear has none the key can see; and
        False when a pass's `deadline` came before asking). The call is given only the time left before it."""
        left = TIMEOUT_S if deadline is None else deadline - CLOCK()
        if left <= 0:
            return None, False
        try:
            data = read(on, "LinearIssue", ONE, {"id": ident}, min(left, TIMEOUT_S))
        except Refusal as exc:
            if exc.codes and set(exc.codes) <= NOT_FOUND:
                return None, True
            raise
        if data.get("issue") is None:
            return None, True
        found = issue_of(data.get("issue"))
        if found is None:
            raise Retry(f"{NAME}'s answer about the issue could not be read")
        return found, True

    def _page(self, on: On, ids: list[str], deadline: float, found: list[Issue]) -> bool:
        """One query's issues into `found`, following Linear's own pages (it may answer fewer than asked). No call
        starts at or after `deadline`, and each is given only the time left before it. False when time ran out."""
        after: str | None = None
        cursors: set[str] = set()
        for _ in range(len(ids) + 1):
            left = deadline - CLOCK()
            if left <= 0:
                return False
            data = read(on, "LinearIssues", ISSUES, {"ids": ids, "first": PAGE, "after": after}, min(left, TIMEOUT_S))
            issues = object_of(data.get("issues"))
            nodes = issues.get("nodes") if issues else None
            info = object_of(issues.get("pageInfo")) if issues else None
            if not isinstance(nodes, list) or info is None or not isinstance(info.get("hasNextPage"), bool):
                raise Retry(f"{NAME}'s answer has no readable issues")
            issues_read = [issue_of(node) for node in cast("list[object]", nodes)]
            if any(issue is None for issue in issues_read):
                raise Retry(f"{NAME}'s answer has an issue that could not be read")
            found.extend(cast("list[Issue]", issues_read))
            if not info["hasNextPage"]:
                return True
            cursor = info.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                return False  # Linear says there is more but gives no new way to it: unfinished, read again next pass
            cursors.add(cursor)
            after = cursor
        return False

    def statuses(self, conn: Any, scope: str) -> list[Row]:
        """The workflow states a status map can name: the team's (its key, or its UUID) or, for '', every team's.
        [{id, name, category}], the category Linear's state type."""
        on = open_on(conn.store, conn.connection_id)
        team = scope.strip()
        where: Row | None = None
        if team:
            where = {"team": {"id": {"eq": team}}} if UUID.match(team) else {"team": {"key": {"eq": team.upper()}}}
        out: list[Row] = []
        after: str | None = None
        seen: set[str] = set()
        for _ in range(STATE_PAGES):
            data = read(on, "LinearStates", STATES, {"filter": where, "first": STATE_PAGE, "after": after})
            states = object_of(data.get("workflowStates"))
            nodes = states.get("nodes") if states else None
            info = object_of(states.get("pageInfo")) if states else None
            if not isinstance(nodes, list) or info is None or not isinstance(info.get("hasNextPage"), bool):
                raise Retry(f"{NAME}'s answer has no readable workflow states")
            for node in cast("list[object]", nodes):
                got = object_of(node)
                if got is None or not all(isinstance(got.get(k), str) and got.get(k) for k in ("id", "name", "type")):
                    raise Retry(f"{NAME}'s answer has a workflow state that could not be read")
                out.append({"id": str(got["id"]), "name": str(got["name"]), "category": str(got["type"])})
            cursor = info.get("endCursor")
            if not info["hasNextPage"]:
                return out
            if not isinstance(cursor, str) or not cursor:
                raise Retry(f"{NAME}'s answer says there are more workflow states but gives no way to them")
            if cursor in seen:
                raise Retry(f"{NAME}'s workflow states cursor came back to the same place: the list is unfinished")
            seen.add(cursor)
            after = cursor
        raise Retry(f"{NAME} has more workflow states than Tico reads ({STATE_PAGES * STATE_PAGE}) for this scope")

    def set_title(self, conn: Any, id: str, title: str) -> Row:
        from .. import outbound_linear

        return outbound_linear.set_title(conn, id, title)

    def set_status(self, conn: Any, id: str, status_id: str) -> Row:
        from .. import outbound_linear

        return outbound_linear.set_status(conn, id, status_id)

    def reconcile(self, conn: Any, id: str, field: str) -> str | None:
        from .. import outbound_linear

        return outbound_linear.reconcile_field(conn, id, field)


def _remote(issue: Issue) -> Any:
    """An issue as the engine reads it (issue_sync.Remote): its UUID, the identifier it has now, and every id it
    answers to."""
    from .. import issue_sync as _issue_sync

    S: Any = _issue_sync
    return S.Remote(
        issue.title,
        issue.status_id,
        issue.status_name,
        issue.scope,
        issue.revision,
        scope_key=issue.team_id,  # a status map saved under the team's UUID names the same team
        aliases=(issue.external_id, issue.identifier),  # every id the issue answers to now
        external_id=issue.external_id,  # never changes: what the pair is promoted to
        key=issue.identifier,  # changes when the issue moves to another team
    )


SYNC = LinearSync()


# ----------------------------------------------------------------------------- the provider


def _write_key(conn: Any, connection_id: str) -> Row | None:
    found = key_of(conn, connection_id)
    return dict(found) if found is not None and integration(conn, connection_id) else None


PROVIDER = P.register(
    P.Provider(
        name=SOURCE,
        label=NAME,
        item_type=ISSUE,
        writable=lambda conn, connection_id: integration(conn, connection_id),
        tenant=lambda conn, connection_id: str(integrations(conn, connection_id).get(connection_id) or ""),
        tenant_of=lambda link: str(site(str(link.get("url") or "")) or ""),
        write_key=_write_key,
        scope=lambda key: (
            "" if UUID.match(key.strip()) else key.rpartition("-")[0]
        ),  # ENG-12: team ENG; a UUID names none
        audience="everyone who can see this issue's team in its Linear workspace",
        connections=lambda conn: integrations(conn),
        scope_name=lambda scope: scope.strip().lower() if UUID.match(scope.strip()) else scope.strip().upper(),
    )
)
