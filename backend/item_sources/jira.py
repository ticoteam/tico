# pyright: strict
"""Jira as a source (backend/item_sources): issue links, and each linked issue's state read through its connection.

A link to a Jira issue is stored typed (source jira, item type issue, key `PROJ-123`) with the connection it came
through, so a task can be found by its issue. The key is the issue key as Jira shows it (upper case). Jira keys are
unique within one site, so an issue is always one connection's: the tool whose base URL or sites are on the link's host
(`site`, item_sources.outside_item). A link on a site no connection serves stays a plain link. No requirement asks
anything of an issue (CONDITIONS is empty). An issue moved to another project gets a new key; a task linking the old key
keeps it (a second task filed for the new key shows as a duplicate to merge).

Metadata (docs/dev/pipelines-v3.md "Outside items"): one `item_metadata` row per issue and connection. `fields` hold
`state` (open, or closed when Jira's status category is done), `status` (its name), `category` (Jira's status category
key: new, indeterminate or done), `updated` (Jira's own stamp) and `connection_id`, and when Jira names them
`issue_id` (the issue's numeric id, which never changes when it moves to another project and gets a new key),
`scope` (its project's id) and `scope_key` (its project's key): what two-way sync knows one issue by under two keys. The issue's summary is the row's
`title` (`title_of`): what two-way sync (backend/issue_sync.py) compares with the task's title. An issue can always be
reopened, so it is never final.

Background reads go only through a record integration (`integration`): an API tool for everyone that an administrator
marked as holding records (`tools.record_owner`), not one a bot keeps for itself, with a shared company API key (no
sign-in, no holder): its read key when it has one, else its read and write key, sent as a GET. Nothing else is read.
The pass (the heartbeat's `jira_items` step, after the merge queue's, `refresh`) reads issues marked due first, then
those an open task links whose metadata is missing or older than REREAD_S (every 5 minutes), at most PER_CONNECTION per
connection and PASS_BUDGET_S of reading a pass. Each request has one deadline (TIMEOUT_S, or what is left of the pass
when it is sent) over the name's lookup, connecting, TLS and the answer, and at most MAX_IN_FLIGHT are out at once.
A read that saves clears the due mark only when it is the mark the read began under: a mark made while the read was
out survives for the next pass. A read Jira refuses keeps the metadata as it was, with `read_error` and `refused_at`,
and is tried again after RETRY_S. The key never leaves the read: it is not logged, stored or put in an error.
After each read of an issue a task was filed for (saved, or Jira's 404), backend/release_closeout.py `watch` asks the
task's owner once when the issue was withdrawn, closed or deleted outside Tico, and takes the ask back when it is
active again.

Writes (a transition, a comment) go only through the outbound gate's Jira sender (backend/outbound_jira.py), through the
same record integrations with a shared read and write key (`connect` with `write`, `writable`) and the same bounded
`call`.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlsplit

import httpx

from ..tool_services import RECORD_INTEGRATION, SHARED_KEY
from . import Condition, Item, hosts
from . import http
from .http import MAX_BODY as MAX_BODY
from .http import MAX_IN_FLIGHT as MAX_IN_FLIGHT
from .http import TIMEOUT_S as TIMEOUT_S
from .http import Busy as Busy
from .http import Reply as Reply
from .http import wait_for as _wait

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
Send = Callable[[str, dict[str, str], dict[str, str], float], tuple[int, object]]

SOURCE, ISSUE = "jira", "issue"
NAME = "Jira"
ITEMS = {ISSUE: Item(ISSUE, "Issue")}
CONDITIONS: dict[str, Condition] = {}
REREAD_S = 300  # an issue an open task links is read again when its metadata is older than this
RETRY_S = 300  # a read Jira refused, or that could not be made, is tried again after this
PER_CONNECTION = 10  # reads of one connection's issues in one pass
PASS_BUDGET_S = 30.0  # no read starts after a pass has spent this long reading
HTTP = http.Pool(NAME)
FIELDS = "summary,status,updated,project"
CATEGORIES = ("new", "indeterminate", "done")  # Jira's status categories
TRANSPORT: Any = None  # tests: an httpx.MockTransport at the network edge
LOG = logging.getLogger("tico.jira_source")

KEY = re.compile(r"^([A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*)$")
# Jira Cloud's issue page: https://<site>.atlassian.net/browse/PROJ-123, and the board view's ?selectedIssue=PROJ-123.
ISSUE_URL = re.compile(
    r"^(?i:https://[a-z0-9-]+\.atlassian\.net)/(?:browse/([A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*)(?:[/?#]\S*)?$"
    r"|\S*[?&]selectedIssue=([A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*)(?:[&#]\S*)?$)"
)


def _h() -> Any:
    from .. import hubdb

    return hubdb


def match_key(item_type: str, text: str) -> str | None:
    """An issue key (`proj-123` or `PROJ-123`) as Jira spells it, `PROJ-123`; None for anything else."""
    found = KEY.match(text.strip()) if item_type == ISSUE else None
    return found.group(1).upper() if found else None


def match_link(url: str) -> tuple[str, str] | None:
    """(item type, item key) of a Jira Cloud issue link, or None."""
    found = ISSUE_URL.match(url.strip())
    if not found:
        return None
    return ISSUE, (found.group(1) or found.group(2)).upper()


def site(url: str) -> str | None:
    """The Jira site a link is on: its host, lower case."""
    return (urlsplit(url.strip()).hostname or "").lower() or None


SITE = re.compile(r"^[a-z0-9-]+\.atlassian\.net$")  # a Jira Cloud site, as ISSUE_URL reads one


def jira_site(base_url: object, sites: object) -> str | None:
    """The one Jira Cloud site a tool is on: its base URL and every site on one `<site>.atlassian.net` host, else None.
    The one endpoint check behind a primary link (item_sources.primary_of) and the background reads, both through
    `integrations`."""
    on = hosts(base_url, sites)
    host = next(iter(on)) if len(on) == 1 else ""
    return host if SITE.match(host) else None


def ref(key: str, connection_id: str) -> str:
    """An issue as item_sources.parse_ref reads it: `jira:issue:PROJ-12@<tool id>`."""
    return f"{SOURCE}:{ISSUE}:{key}@{connection_id}"


# ----------------------------------------------------------------------------- the pass: reads through the connection

WRITE_KEY = "AND k.access_level = 'read_write'"  # a write goes only with a read and write key


def integrations(conn: "sqlite3.Connection", connection_id: str | None = None) -> dict[str, str]:
    """{tool id: Jira site} of the record integrations on one Jira site (`jira_site`) with a shared key, or of the one
    `connection_id` names: the tools Tico reads issues through, and a primary link may name (item_sources.primary_of)."""
    one = "AND tl.id=? " if connection_id is not None else ""
    found: dict[str, str] = {}
    for tool_id, base_url, sites in conn.execute(
        f"SELECT DISTINCT tl.id, tl.base_url, tl.sites FROM tools tl JOIN credentials k ON k.tool_id = tl.id "
        f"WHERE {RECORD_INTEGRATION} AND {SHARED_KEY} {one}",
        (connection_id,) if connection_id is not None else (),
    ).fetchall():
        host = jira_site(base_url, sites)
        if host:
            found[str(tool_id)] = host
    return found


def integration(conn: "sqlite3.Connection", connection_id: str) -> bool:
    """Whether a tool is one of `integrations` (that one tool read alone)."""
    return bool(integrations(conn, connection_id))


def due_reads(conn: "sqlite3.Connection", now: str, per_connection: int = PER_CONNECTION) -> list[tuple[str, str, str]]:
    """(key, connection, due mark) of each issue to read now, at most `per_connection` of each record integration
    (`integration`): one an open task links (or a Done task whose release close-out is frozen or has an effect still
    in progress, backend/release_closeout.py) whose metadata is missing, never read, marked due or older than REREAD_S,
    unless a read of it failed within RETRY_S. Marked ones first, across connections, then the longest unread. The due
    mark ('' for none) is what the read began under."""
    H = _h()
    cutoff, retry = H.shift(now, seconds=-REREAD_S), H.shift(now, seconds=-RETRY_S)
    found = conn.execute(
        "SELECT key, connection_id, due FROM (SELECT MIN(l.item_key) AS key, l.connection_id, "
        "COALESCE(MAX(m.due_at), '') AS due, ROW_NUMBER() OVER (PARTITION BY l.connection_id "
        "ORDER BY MAX(m.due_at) IS NULL, MIN(COALESCE(m.read_at, '')), MIN(l.item_key)) AS n FROM task_links l "
        "JOIN tasks t ON t.id = l.task_id AND (t.status = 'open' OR t.status = 'done' AND l.is_primary = 1 "
        "AND (json_extract(CASE WHEN json_valid(l.detail) THEN l.detail END, '$.pending') IS NOT NULL "
        "OR EXISTS (SELECT 1 FROM outbound_actions o WHERE o.occurrence_key >= 'closeout:' || t.id || ':' "
        "AND o.occurrence_key < 'closeout:' || t.id || ';' "
        "AND ((o.channel='jira' AND o.state NOT IN ('done', 'failed', 'canceled')) "
        "OR (o.channel='slack' AND o.state IN ('queued', 'attempting')))))) "
        "JOIN json_each(?) i ON i.value = l.connection_id "
        "LEFT JOIN item_metadata m ON m.source = l.source AND m.item_type = l.item_type AND m.item_key = l.item_key "
        "AND m.connection_id = l.connection_id "
        "WHERE l.source=? AND l.item_type=? AND l.connection_id <> '' "
        "AND (m.refused_at IS NULL OR m.refused_at < ?) "
        "AND (m.id IS NULL OR m.read_at IS NULL OR m.read_at < ? OR m.due_at IS NOT NULL) "
        "GROUP BY l.item_key, l.connection_id) WHERE n <= ? ORDER BY due = '', n, connection_id",
        (json.dumps(sorted(integrations(conn))), SOURCE, ISSUE, retry, cutoff, per_connection),
    ).fetchall()
    return [(str(key), str(connection_id), str(due)) for key, connection_id, due in found]


class Unreadable(Exception):
    """A read that cannot be made or that Jira refused; its words go in `read_error`, never a key."""


def connect(
    conn: "sqlite3.Connection", vault: Any, connection_id: str, *, write: bool = False, agent: str = "Tico-item-read"
) -> tuple[str, dict[str, str], dict[str, str]]:
    """(API address, headers, query) of a call through the connection's shared key (`integration`): for a read its read
    key, else its read and write key; for a write (`write`) only a read and write key. Unreadable when the connection is
    gone or no longer a record integration with such a key, has no https API address, or uses a key template. Runs in a
    write transaction: decrypting may reseal the key in place."""
    from .. import tool_services as _tool_services

    TS: Any = _tool_services
    tool = conn.execute("SELECT * FROM tools tl WHERE tl.id=?", (connection_id,)).fetchone()
    if tool is None:
        raise Unreadable("The connection is gone")
    if not integration(conn, connection_id):
        raise Unreadable(f"{tool['name']} is not a record integration on one Jira site with a shared company key")
    base = str(tool["base_url"] or "").rstrip("/")
    if not base.startswith("https://"):
        raise Unreadable(f"{tool['name']} has no https API address")
    if "auth_template" in tool.keys() and tool["auth_template"]:
        raise Unreadable(f"{tool['name']} uses a key template; Tico reads Jira with one key")
    credential = key_of(conn, connection_id, write=write)
    if credential is None:
        kind = "read and write key" if write else "key"
        raise Unreadable(f"{tool['name']} is not a record integration with a shared company {kind}")
    secret = str(vault.cipher.decrypt(conn, credential))
    service = cast("dict[str, Any]", TS.SERVICES.get(tool["service"]) or {})
    username = str(credential["username"] or service.get("username") or "")
    try:
        auth = cast("tuple[dict[str, str], dict[str, str]]", TS.apply_auth(tool["auth_scheme"], secret, username))
    except ValueError:
        raise Unreadable(f"{tool['name']} has an auth scheme Tico does not know") from None
    headers, params = auth
    return base, {**headers, "Accept": "application/json", "User-Agent": agent}, params


def key_of(conn: "sqlite3.Connection", connection_id: str, *, write: bool = False) -> Any:
    """The shared key `connect` uses on a record integration: for a read its read key first, else its read and write
    key; for a write (`write`) only a read and write key, the oldest. None when it has none."""
    return conn.execute(
        f"SELECT k.* FROM credentials k JOIN tools tl ON tl.id = k.tool_id WHERE tl.id=? AND {RECORD_INTEGRATION} "
        f"AND {SHARED_KEY} {WRITE_KEY if write else ''} ORDER BY k.access_level <> 'read', k.created_at, k.id LIMIT 1",
        (connection_id,),
    ).fetchone()


def writable(conn: "sqlite3.Connection", connection_id: str) -> bool:
    """Whether a record integration (`integration`) holds a shared read and write key: what a write needs."""
    return integration(conn, connection_id) and key_of(conn, connection_id, write=True) is not None


def request(
    conn: "sqlite3.Connection", vault: Any, key: str, connection_id: str
) -> tuple[str, dict[str, str], dict[str, str]]:
    """(url, headers, query) of the read of one issue with the connection's shared key (`connect`)."""
    base, headers, params = connect(conn, vault, connection_id)
    return f"{base}/rest/api/3/issue/{quote(key)}", headers, {**params, "fields": FIELDS}


def busy() -> bool:
    return HTTP.busy(MAX_IN_FLIGHT)


def send(url: str, headers: dict[str, str], params: dict[str, str], seconds: float = TIMEOUT_S) -> tuple[int, object]:
    """One GET (`call`): (status, the JSON answer or None)."""
    reply = call("GET", url, headers, params, seconds)
    return reply.status, reply.body


def call(
    method: str,
    url: str,
    headers: dict[str, str],
    params: dict[str, str],
    seconds: float = TIMEOUT_S,
    body: object = None,
    most: int | None = None,
) -> Reply:
    """One bounded Jira call. Writes send JSON and can override the response size cap."""
    return HTTP.call(
        method,
        seconds,
        lambda ends: _call(method, url, headers, params, ends, body, most),
        limit=MAX_IN_FLIGHT,
        wait_for_reply=_wait,
    )


def _call(
    method: str,
    url: str,
    headers: dict[str, str],
    params: dict[str, str],
    ends: float,
    body: object = None,
    most: int | None = None,
) -> Reply:
    return http.request(
        NAME, method, url, headers, params, ends, body, MAX_BODY if most is None else most, transport=TRANSPORT
    )


def fields_of(answer: object, connection_id: str) -> Row | None:
    """The metadata fields of Jira's answer to an issue read, or None when it is not one: `fields.status` an object with
    a name and `statusCategory.key` one of Jira's three, and `fields.updated` text; `status_id`, `issue_id` (Jira's
    numeric id), `scope` (the project's id) and `scope_key` (its key) when Jira names them."""
    got = cast("dict[str, object]", answer).get("fields") if isinstance(answer, dict) else None
    status = cast("dict[str, object]", got).get("status") if isinstance(got, dict) else None
    category = cast("dict[str, object]", status).get("statusCategory") if isinstance(status, dict) else None
    key = cast("dict[str, object]", category).get("key") if isinstance(category, dict) else None
    name = cast("dict[str, object]", status).get("name") if isinstance(status, dict) else None
    updated = cast("dict[str, object]", got).get("updated") if isinstance(got, dict) else None
    status_id = cast("dict[str, object]", status).get("id") if isinstance(status, dict) else None
    issue_id = cast("dict[str, object]", answer).get("id") if isinstance(answer, dict) else None
    project = cast("dict[str, object]", got).get("project") if isinstance(got, dict) else None
    scope = cast("dict[str, object]", project).get("id") if isinstance(project, dict) else None
    scope_key = cast("dict[str, object]", project).get("key") if isinstance(project, dict) else None
    named = {"status_id": status_id, "issue_id": issue_id, "scope": scope, "scope_key": scope_key}
    if key not in CATEGORIES or not isinstance(name, str) or not isinstance(updated, str):
        return None
    return {
        "state": "closed" if key == "done" else "open",
        "status": name,
        "category": key,
        "updated": updated,
        "connection_id": connection_id,
        **{k: v for k, v in named.items() if isinstance(v, str) and v},
    }


def title_of(answer: object) -> str | None:
    """The issue's summary in Jira's answer to a read, or None when it has none."""
    got = cast("dict[str, object]", answer).get("fields") if isinstance(answer, dict) else None
    summary = cast("dict[str, object]", got).get("summary") if isinstance(got, dict) else None
    return summary[:500] if isinstance(summary, str) and summary else None


def save_issue(
    conn: "sqlite3.Connection",
    key: str,
    connection_id: str,
    fields: Row,
    version: int,
    due_seen: str = "",
    title: str | None = None,
) -> bool:
    """Save the issue's read (its summary as `title`, when it had one) and clear the due mark the read began under."""
    from .. import item_metadata as IM

    return IM.save_read(conn, (SOURCE, ISSUE, key, connection_id), fields, version, due_seen, title)


def failed(conn: "sqlite3.Connection", key: str, connection_id: str, why: str, version: int) -> bool:
    """Keep the most recent good read, and wait before trying again."""
    from .. import item_metadata as IM

    saved = IM.failed_read(conn, (SOURCE, ISSUE, key, connection_id), why, version)
    if saved:
        LOG.info("Reading %s failed: %s", ref(key, connection_id), why)
    return saved


def _refused(status: int) -> str:
    if status in (401, 403):
        return f"Jira refused the key ({status})"
    if status == 404:
        return "Jira has no such issue, or the key cannot see it (404)"
    return f"Jira answered {status}"


def refresh(
    store: Any,
    vault: Any,
    now: str | None = None,
    sender: Send | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """The pass: each of `due_reads` read through its connection with no transaction held, then saved with the version
    taken before its read; no read starts once the pass has spent PASS_BUDGET_S. Returns how many issues' metadata
    changed."""
    from .. import release_closeout as RC
    from .github import version_now

    H = _h()
    at: str = now or H.now()
    call = sender or send
    with store.read() as conn:
        due = due_reads(conn, at)
    changed, started = 0, clock()
    for key, connection_id, due_seen in due:
        left = PASS_BUDGET_S - (clock() - started)
        if left <= 0 or busy():  # out of time, or reads still out: the rest wait for the next pass
            break
        version = version_now()
        try:
            with store.transaction() as conn:
                url, headers, params = request(conn, vault, key, connection_id)
        except Exception as exc:  # noqa: BLE001 - one issue that cannot be read leaves the others to their reads
            why = str(exc) if isinstance(exc, Unreadable) else "The connection's key could not be read"
            with store.transaction() as conn:
                failed(conn, key, connection_id, why, version)
            continue
        left = PASS_BUDGET_S - (clock() - started)  # again, just before it is sent: preparing it took time
        if left <= 0:
            break
        try:
            status, answer = call(url, headers, params, left)
        except Busy:
            break
        except Exception as exc:  # noqa: BLE001 - Jira down or the address refused: the metadata waits for a retry
            why = "Jira could not be reached" + (" (timed out)" if "Timeout" in type(exc).__name__ else "")
            with store.transaction() as conn:
                failed(conn, key, connection_id, why, version)
            continue
        fields = fields_of(answer, connection_id) if 200 <= status < 300 else None
        with store.transaction() as conn:
            if fields is None:
                why = "Jira's answer has no status" if 200 <= status < 300 else _refused(status)
                if failed(conn, key, connection_id, why, version) and status == 404:
                    RC.watch(conn, key, connection_id, gone=True)
            elif save_issue(conn, key, connection_id, fields, version, due_seen, title_of(answer)):
                changed += 1
                RC.watch(conn, key, connection_id)
    return changed


# ----------------------------------------------------------------------------- two-way sync (backend/issue_sync.py)

MAX_TITLE = 255  # Jira's longest summary: a longer title is never cut short, it waits on the pair's owner
SEARCH = "/rest/api/3/search/jql"
SEARCH_PAGE = 100  # issue ids in one JQL `id in (...)`, and issues asked of one page
SYNC_FIELDS = FIELDS
SYNC_AGENT = "Tico-sync"
NUMERIC_ID = re.compile(r"^[1-9][0-9]*$")  # Jira's own issue id, which never changes when the issue moves
LINE_BREAKS = re.compile(r"[\r\n\t\v\f\x85  ]+")


class _Stop(Exception):
    """Jira answered a sync read with something other than 2xx (or not at all): nothing more is asked this pass."""


def session(store: Any, connection_id: str, *, write: bool = False) -> tuple[str, dict[str, str], dict[str, str]]:
    """(API address, headers, query) of a sync call through the connection's shared key (`connect`, its read and write
    key for a write), in a transaction of its own and outside every other: Unreadable when it has none now."""
    from .. import outbound_actions as _outbound_actions

    OA: Any = _outbound_actions
    vault = OA.vault()
    if vault is None or getattr(vault, "store", store) is not store:
        from ..credentials import Vault

        vault = Vault(store)
    with store.transaction() as conn:
        return connect(conn, vault, connection_id, write=write, agent=SYNC_AGENT)


def _issue_of(answer: object) -> Row | None:
    """One issue of a sync read (a search page's entry or an issue read): its immutable id, its key, summary, status id
    and name, project key and id, and Jira's `updated` stamp. None when any of them is missing or misshapen."""
    got = cast("Row", answer) if isinstance(answer, dict) else {}
    fields = cast("Row", got.get("fields")) if isinstance(got.get("fields"), dict) else {}
    status = cast("Row", fields.get("status")) if isinstance(fields.get("status"), dict) else {}
    project = cast("Row", fields.get("project")) if isinstance(fields.get("project"), dict) else {}
    found: Row = {
        "external_id": got.get("id"),
        "key": got.get("key"),
        "title": fields.get("summary"),
        "status_id": status.get("id"),
        "status_name": status.get("name"),
        "revision": fields.get("updated"),
    }
    if not all(isinstance(v, str) and v for v in found.values()) or not NUMERIC_ID.match(found["external_id"]):
        return None
    key = match_key(ISSUE, str(found["key"]))
    if key is None:
        return None
    # The scope is the project's immutable id; a status map saved under the project's key still names it (`scope_key`).
    scope_key = project.get("key") if isinstance(project.get("key"), str) else key.rpartition("-")[0]
    return {**found, "key": key, "scope": str(project.get("id") or ""), "scope_key": scope_key}


class JiraSync:
    """Jira's `SYNC`, the contract backend/issue_sync.py `Sync` documents: an issue's summary and status read and written
    through a record integration with a shared key (`session`), and each call bounded like the background reads.

    - Its tenant is the connection's Jira site (`integrations`). An issue is named by its key (`PROJ-12`, what a pair
      and a link keep) or by Jira's numeric id; `resolve` answers both, the id being the one that never changes.
    - A title is one line: line breaks become one space and the ends are trimmed, as Jira keeps a summary. At most
      MAX_TITLE characters, never cut short.
    - `read_many` asks JQL `id in (...)` SEARCH_PAGE ids at a time, with no status in the query: an issue in Done or
      Closed is read like any other, so a reopen outside is seen. No page starts after PASS_BUDGET_S; a page Jira
      refuses as a whole (an id it no longer knows) is read issue by issue, and an issue answered under another key
      (moved to another project) is read on its own, so it is matched to the key it was asked by.
    - The writes and the read-back for an unknown write are the outbound sender's (backend/outbound_jira.py)."""

    max_title = MAX_TITLE

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock

    def tenant(self, conn: Any) -> str:
        with conn.store.read() as c:
            return integrations(c, str(conn.connection_id)).get(str(conn.connection_id)) or ""

    def normalize_title(self, text: str) -> str:
        return LINE_BREAKS.sub(" ", text).strip()

    def resolve(self, conn: Any, ref: str) -> Row | None:
        """The issue a key, an id or a link names, read now: its immutable `external_id`, `key`, `url`, `title`,
        `status_id`, `status_name`, `scope` (the project's id), `scope_key` (its key) and `revision` (Jira's
        `updated`). None for anything else, a link on another site than the connection's, or an issue Jira does not
        show (404). Unreadable when Jira refuses or cannot be read."""
        link = match_link(ref)
        if link and site(ref) != self.tenant(conn):
            return None
        ident = link[1] if link else match_key(ISSUE, ref) or (ref.strip() if NUMERIC_ID.match(ref.strip()) else None)
        if ident is None:
            return None
        on = session(conn.store, str(conn.connection_id))
        try:
            found = self._one(on, ident, TIMEOUT_S)
        except _Stop as exc:
            raise Unreadable(str(exc)) from None
        if found is None:
            return None
        return {**found, "url": f"https://{self.tenant(conn)}/browse/{found['key']}"}

    def read_many(self, conn: Any, ids: list[str]) -> dict[str, Any]:
        """{id or key as asked: issue_sync.Remote} for each issue read this pass; one not read is left out."""
        from .. import issue_sync as _issue_sync

        S: Any = _issue_sync
        started = self.clock()
        asked = [
            i for i in dict.fromkeys(str(x).strip() for x in ids) if match_key(ISSUE, i) == i or NUMERIC_ID.match(i)
        ]
        out: dict[str, Any] = {}
        if not asked:
            return out
        on = session(conn.store, str(conn.connection_id))

        def left() -> float:
            return PASS_BUDGET_S - (self.clock() - started)

        try:
            for start in range(0, len(asked), SEARCH_PAGE):
                chunk = asked[start : start + SEARCH_PAGE]
                if left() <= 0:
                    break
                found, stopped = self._search(on, chunk, left)
                out.update(found or {})
                if stopped:  # Jira stopped answering part way: the pages it answered stand
                    break
                alone = chunk if found is None else [i for i in chunk if i not in found]
                for ident in alone:  # a page Jira refused, or an issue answered under its new key
                    if left() <= 0:
                        break
                    one = self._one(on, ident, left())
                    if one is not None:
                        out[ident] = one
        except (_Stop, Busy, TimeoutError, OSError, httpx.HTTPError):
            pass  # what was read stands, earlier chunks included; the rest is read on the next wake or sweep
        return {
            i: S.Remote(
                str(f["title"]),
                str(f["status_id"]),
                str(f["status_name"]),
                str(f["scope"]),
                str(f["revision"]),
                scope_key=str(f["scope_key"]),
                aliases=(str(f["external_id"]), str(f["key"])),
                external_id=str(f["external_id"]),  # Jira's numeric id: what the pair is promoted to
                key=str(f["key"]),  # the key now, which a move to another project changes
            )
            for i, f in out.items()
        }

    def _search(
        self, on: tuple[str, dict[str, str], dict[str, str]], chunk: list[str], left: Callable[[], float]
    ) -> tuple[dict[str, Row] | None, bool]:
        """({asked id or key: issue} of one JQL `id in (...)`, every page of it, and whether Jira stopped answering
        part way). Pages follow Jira's `nextPageToken` until it says `isLast` (some answers leave it out) or gives no
        token. None when Jira refuses the query as a whole (400: an id or key it no longer knows or the key cannot
        see); _Stop for any other answer to its first page. A later page that fails keeps the pages before it."""
        base, headers, params = on
        body: Row = {"jql": f"id in ({', '.join(chunk)})", "fields": SYNC_FIELDS.split(","), "maxResults": SEARCH_PAGE}
        issues: list[Row] = []
        stopped = False
        while True:
            try:
                reply = call("POST", f"{base}{SEARCH}", headers, params, max(min(left(), TIMEOUT_S), 0.001), body)
                if reply.status == 400 and "nextPageToken" not in body:
                    return None, False
                if not 200 <= reply.status < 300 or reply.cut or not isinstance(reply.body, dict):
                    raise _Stop(f"Jira answered {reply.status} to a search")
                page = cast("Row", reply.body)
                got = page.get("issues")
                if not isinstance(got, list):
                    raise _Stop("Jira's search answer has no issues")
            except Exception:
                if "nextPageToken" not in body:
                    raise
                stopped = True  # a later page Jira did not answer: the pages before it stand
                break
            issues += [x for x in (_issue_of(i) for i in cast("list[object]", got)) if x is not None]
            token = page.get("nextPageToken")
            if page.get("isLast") is True or not isinstance(token, str) or not token or left() <= 0:
                break
            body = {**body, "nextPageToken": token}
        by_id = {str(i["external_id"]): i for i in issues}
        by_key = {str(i["key"]): i for i in issues}
        matched = {a: (by_id if NUMERIC_ID.match(a) else by_key).get(a) for a in chunk}
        return {a: i for a, i in matched.items() if i is not None}, stopped

    def _one(self, on: tuple[str, dict[str, str], dict[str, str]], ident: str, seconds: float) -> Row | None:
        """One issue read by its key or id; None when Jira does not show it (404) or answers misshapen, _Stop else."""
        base, headers, params = on
        url = f"{base}/rest/api/3/issue/{quote(ident)}"
        reply = call("GET", url, headers, {**params, "fields": SYNC_FIELDS}, max(min(seconds, TIMEOUT_S), 0.001))
        if reply.status == 404:
            return None
        if not 200 <= reply.status < 300 or reply.cut:
            raise _Stop(_refused(reply.status) if reply.status >= 300 else "Jira's answer was too long to read")
        return _issue_of(reply.body)

    def statuses(self, conn: Any, scope: str) -> list[Row]:
        """The statuses of the project `scope` names (its key or id), each once: [{id, name, category}] with Jira's own
        immutable status id. Unreadable when Jira refuses or answers misshapen."""
        base, headers, params = session(conn.store, str(conn.connection_id))
        reply = call("GET", f"{base}/rest/api/3/project/{quote(scope)}/statuses", headers, params, TIMEOUT_S)
        if not 200 <= reply.status < 300 or reply.cut or not isinstance(reply.body, list):
            raise Unreadable(_refused(reply.status) if reply.status >= 300 else "Jira's statuses could not be read")
        seen: dict[str, Row] = {}
        for kind in cast("list[object]", reply.body):
            listed = cast("Row", kind).get("statuses") if isinstance(kind, dict) else None
            for s in cast("list[object]", listed) if isinstance(listed, list) else []:
                got = cast("Row", s) if isinstance(s, dict) else {}
                category = got.get("statusCategory")
                key = cast("Row", category).get("key") if isinstance(category, dict) else None
                if isinstance(got.get("id"), str) and isinstance(got.get("name"), str) and key in CATEGORIES:
                    seen.setdefault(str(got["id"]), {"id": got["id"], "name": got["name"], "category": key})
        return list(seen.values())

    def set_title(self, conn: Any, id: str, title: str) -> Row:
        from .. import outbound_jira

        return outbound_jira.set_title(conn, id, title)

    def set_status(self, conn: Any, id: str, status_id: str) -> Row:
        from .. import outbound_jira

        return outbound_jira.set_status(conn, id, status_id)

    def reconcile(self, conn: Any, id: str, field: str) -> str | None:
        from .. import outbound_jira

        return outbound_jira.read_back(conn, id, field)


SYNC = JiraSync()
