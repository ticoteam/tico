"""Display names in the stable v2 answers.

The store keeps raw actor ids (`human:ana`, `bot:ops`). A frontend should not have to look
every one up, so an answer on a stable route also carries the names, added beside the ids and never
instead of them:

- an object with an `owner_id`, `requester_id`, `sender_id`, `recipient_id` or `actor` id gets `owner_name` and so on;
- a read (GET) answer that is an object gets `actors`: {id: name} for every id it names (and for the `who`, `asked_by`
  and `by` of a task's waits and requirements and a pipeline's `manager_id`, LISTED_KEYS), one lookup for the whole
  page;
- for a person, a notice the hub wrote for bots to read ("New task from bot:x: ...") is shown with names
  (the original is kept in `body_raw`). Bots and other callers get the text as written.

Nothing here reads more than the `humans` and `bots` tables, and a name is only a label.
"""

import asyncio
import sqlite3
from fastapi.responses import JSONResponse
from . import runs
from .openapi_v2 import matches_stable_path

from . import fast_json, read_cache
import re

ACTOR_KEYS = frozenset(
    (
        "owner_id",
        "requester_id",
        "sender_id",
        "recipient_id",
        "actor_id",
        "status_by_id",
        "decided_by_id",
        "owner",
        "requester",
        "actor",
        "author",
        "reports_to",
        "status_by",
        "proposed_by",
    )
)
# Keys whose actor ids go into `actors` only, with no `_name` beside them: a task's waits and requirements name who
# they wait on (`who`), who asked (`asked_by`) and who answered (`by`), and `tico task show` prints those names; a
# pipeline names its manager (`manager_id`), who may hold no stage of it.
LISTED_KEYS = frozenset(("who", "asked_by", "by", "manager_id"))
ALL_ACTOR_KEYS = ACTOR_KEYS | LISTED_KEYS
ID = re.compile(r"\b(human|bot):([A-Za-z0-9._-]*[A-Za-z0-9_])")
# Tico support in a session a person opened (backend/modules/support/support_access.py): no roster row, always this name.
SUPPORT_ACTOR, SUPPORT_NAME = "human:tico-support", "Tico support"
# Tico itself, stored as `keeper` (hubdb_core.TICO_ACTOR; `bot:keeper` on older rows): no roster row, and a person never
# reads the stored id, so every answer that names an actor names it "Tico" (web/src/lib/actors.ts reads the same).
TICO_ACTORS = frozenset(("keeper", "bot:keeper"))
FIXED_NAMES = {SUPPORT_ACTOR: SUPPORT_NAME, "keeper": "Tico", "bot:keeper": "Tico"}
TICO_FROM = re.compile(r"^New task from keeper: ")


def _title(slug):
    return re.sub(r"\b\w", lambda m: m.group(0).upper(), slug.replace("-", " ").replace("_", " "))


def slack_sender(sender, refs):
    """The name of a Slack app or an unlinked Slack teammate whose post is stored under Tico's id (slack_threads._write
    keeps the name Slack showed in `refs.slack`): that name, else "Slack". None for a post Tico itself wrote."""
    if sender not in TICO_ACTORS:
        return None
    if isinstance(refs, str):
        try:
            refs = fast_json.loads(refs)
        except ValueError:
            return None
    slack = refs.get("slack") if isinstance(refs, dict) else None
    if not isinstance(slack, dict) or not (slack.get("app") or slack.get("name")):
        return None
    return str(slack.get("name") or "").strip() or "Slack"


def _is_id(value):
    if not isinstance(value, str):
        return False
    return value in TICO_ACTORS or value.startswith(("human:", "bot:")) and ID.fullmatch(value) is not None


# Values json writes as themselves. Any other (a tuple, a set, a model, a datetime) is written by jsonable_encoder,
# perhaps as an object or list naming someone, so an answer holding one is named from its JSON instead (`encoder`).
LEAVES = (str, int, float, type(None))
LIST_NAMES = {"participants": "participant_names", "participant_ids": "participant_names", "owners": "owner_names"}


def _collect(node, found, notices):
    """Add the actor ids `node` names to `found` and its notices to `notices`. Whether every value in it is one json
    writes as itself, so that what is found here is all its JSON names."""
    if isinstance(node, dict):
        plain = True
        for key, value in node.items():
            if not isinstance(key, str):
                plain = False
            if key in ALL_ACTOR_KEYS and _is_id(value):
                found.add(value)
            elif key in LIST_NAMES and isinstance(value, list):
                found.update(v for v in value if _is_id(v))
                plain = plain and all(isinstance(v, str) or _plain(v) for v in value)
            elif isinstance(value, (dict, list)):
                plain = _collect(value, found, notices) and plain
            elif not isinstance(value, LEAVES):
                plain = False
        if node.get("kind") == "notice" and isinstance(node.get("body"), str) and "sender_id" in node:
            notices.append(node)
            found.update(m.group(0) for m in ID.finditer(node["body"]))
        return plain
    if isinstance(node, list):
        plain = True
        for value in node:
            plain = _collect(value, found, notices) and plain
        return plain
    return isinstance(node, LEAVES)


def _plain(node):
    if isinstance(node, dict):
        return all(_plain(v) for v in node.values())
    if isinstance(node, list):
        return all(_plain(v) for v in node)
    return isinstance(node, LEAVES)


def lookup(conn, ids):
    """{actor id: display name} for the human and bot ids among `ids`; an unknown id is left out. Inside a snapshot each
    actor is read once: a caller that names many threads one at a time (the rail's unread rows) reads the names it
    looked up before, or that it looked up together first, from the snapshot's cache."""
    ids = set(ids)
    out = {actor: name for actor, name in FIXED_NAMES.items() if actor in ids}
    ids -= out.keys()
    known = read_cache.cache(conn)
    known = known.setdefault(("names.lookup",), {}) if known is not None else None
    if known is not None:
        out.update({i: known[i] for i in ids if known.get(i) is not None})
        ids = {i for i in ids if i not in known}
    found = _read_names(conn, ids)
    if known is not None:
        known.update({i: found.get(i) for i in ids if i.startswith(("human:", "bot:"))})
    out.update(found)
    return out


def _bot_names(conn):
    from . import roster_clock

    def load():
        return {
            "bot:" + row[0]: (row[2] or "").strip() or _title(row[1])
            for row in conn.execute("SELECT id,slug,display_name FROM bots")
        }

    return roster_clock.shared(conn, ("names.bots",), load)


def _human_names(conn):
    from . import roster_clock

    def load():
        return {
            "human:" + row[0]: (row[1] or "").strip() or _title(row[0])
            for row in conn.execute("SELECT id,name FROM humans")
        }

    return roster_clock.shared(conn, ("names.humans",), load)


def _read_names(conn, ids):
    out = {}
    for prefix, read in (("human:", _human_names), ("bot:", _bot_names)):
        wanted = [i for i in ids if i.startswith(prefix)]
        if wanted:
            known = read(conn)
            out.update({i: known[i] for i in wanted if i in known})
    return out


def _named(node, names, render_notices):
    """`node` with each name beside its id. `node` itself never changes: what gains a name is a copy, and what gains
    none is `node`'s own, so a handler's cached answer is never written to."""
    if isinstance(node, list):
        out = None
        for i, value in enumerate(node):
            new = _named(value, names, render_notices) if isinstance(value, (dict, list)) else value
            if new is not value:
                out = out if out is not None else list(node)
                out[i] = new
        return node if out is None else out
    if not isinstance(node, dict):
        return node
    out = None
    for key, value in node.items():
        new, added = value, None
        if key in ACTOR_KEYS and _is_id(value):
            if key == "sender_id" and (label := slack_sender(value, node.get("refs"))):
                added = "sender_name", label
            elif value in names:
                added = key.removesuffix("_id") + "_name", names[value]
        elif key in LIST_NAMES and isinstance(value, list):
            if all(isinstance(v, str) for v in value) and any(v in names for v in value):
                added = LIST_NAMES[key], [names.get(v, v) for v in value]
        elif isinstance(value, (dict, list)):
            new = _named(value, names, render_notices)
        if new is not value:
            out = out if out is not None else dict(node)
            out[key] = new
        # The first name for a key stands, and so does one the answer already has.
        if added is not None and added[0] not in (node if out is None else out):
            out = out if out is not None else dict(node)
            out[added[0]] = added[1]
    body = node.get("body")
    if render_notices and node.get("kind") == "notice" and isinstance(body, str) and "sender_id" in node:
        # A task the server filed has no "from" a person reads: "New task: <title>".
        text = ID.sub(lambda m: names.get(m.group(0), m.group(0)), TICO_FROM.sub("New task: ", body))
        if text != body:
            out = out if out is not None else dict(node)
            out.setdefault("body_raw", body)
            out["body"] = text
    return node if out is None else out


def _with_names(names, payload, render_notices, actors):
    out = _named(payload, names, render_notices)
    if actors and isinstance(out, dict) and names and "actors" not in out:
        out = dict(out) if out is payload else out
        out["actors"] = dict(sorted(names.items()))
    return out


def annotate(conn, payload, render_notices=False, actors=True):
    """A JSON-ready answer with its names added; `payload` itself is left as it was (`_named`)."""
    if not isinstance(payload, (dict, list)):
        return payload
    found, notices = set(), []
    _collect(payload, found, notices)
    if not found and not (render_notices and notices):
        return payload
    return _with_names(lookup(conn, found) if found else {}, payload, render_notices, actors)


def annotate_json(conn, raw, render_notices=False, actors=True):
    """The same for a JSON body; returns the new bytes, or None when the body is not an object or list or needs no edit."""
    try:
        payload = fast_json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, (dict, list)):
        return None
    found, notices = set(), []
    _collect(payload, found, notices)
    if not found and not (render_notices and notices):
        return None
    return fast_json.dumps(_with_names(lookup(conn, found) if found else {}, payload, render_notices, actors))


def _may_name(raw, render_notices):
    """Whether a JSON body may name someone, from its bytes alone."""
    return (
        b"human:" in raw
        or b"bot:" in raw
        or b'"keeper"' in raw
        or (render_notices and b"New task from keeper: " in raw)
    )


def _named_json(store, raw, render_notices, actors):
    """`raw` with names read from `store`, or None when it gains none or the read fails."""
    if not _may_name(raw, render_notices):
        return None
    try:
        with store.read() as c:
            return annotate_json(c, raw, render_notices, actors)
    except sqlite3.Error:
        return None


def _takes_names(request):
    """Whether this request's answer may carry display names: the stable v2 routes (backend/openapi_v2.py), but for a
    HEAD and a count."""
    if request.method == "HEAD" or "count" in request.query_params:
        return False
    route = None if request.scope.get("root_path") else request.scope.get("route")
    return matches_stable_path(request.app, request.url.path, route)


def _reader(request):
    """(render_notices, actors) for the caller: a person reads notices with names, and a read gets `actors`."""
    who = getattr(request.state, "identity", None)
    return bool(who and who.role in ("human", "owner")), request.method == "GET"


def encoder(store, request):
    """How a stable v2 answer's dict or list is encoded (fast_json.ENCODE), or None when this request's answer takes no
    names: in the handler's thread, its names are added to the handler's own answer (never changing it), which is then
    encoded once. Names are read from `store`, the request's app's, only when the answer names someone."""
    if not _takes_names(request):
        return None

    def encode(payload, status, headers):
        if status != 200 or "content-disposition" in headers or "x-content-sha256" in headers:
            return fast_json.dumps(payload)
        render_notices, actors = _reader(request)
        found, notices = set(), []
        if not _collect(payload, found, notices):
            raw = fast_json.dumps(payload)
            return _named_json(store, raw, render_notices, actors) or raw
        try:
            if found:
                with store.read() as c:
                    payload = _with_names(lookup(c, found), payload, render_notices, actors)
            elif render_notices and notices:
                payload = _with_names({}, payload, render_notices, actors)
        except sqlite3.Error:
            pass  # a name is only a label: the answer goes out without names
        return fast_json.dumps(payload)

    return encode


async def display_names(store, request, response):
    """Display names for a JSONResponse a stable v2 handler made itself, read from `store`, the request's app's
    (backend/api_routing.py TicoRoute); a handler's dict or list was named before it was encoded (`encoder`)."""
    # Only API JSON is editable. FileResponse, StreamingResponse and raw byte Response
    # objects must keep their bodies, lengths and digests, whatever their content type.
    if (
        not isinstance(response, JSONResponse)
        or getattr(response, "named", False)
        or response.status_code != 200
        or "content-disposition" in response.headers
        or "x-content-sha256" in response.headers
        or "application/json" not in response.headers.get("content-type", "")
        or not _takes_names(request)
    ):
        return response
    raw = response.body
    render_notices, actors = _reader(request)
    if not _may_name(raw, render_notices):
        return response
    body = await asyncio.get_running_loop().run_in_executor(None, _named_json, store, raw, render_notices, actors)
    if body is not None:
        response.body = body
        response.headers["Content-Length"] = str(len(body))
    return response


def run_names(request, response):
    """An answer's `attempt_id` keys read `run_id`: storage's attempt is the contract's run (backend/runs.py).
    File downloads and other raw bytes keep theirs."""
    body = getattr(response, "body", None)
    if (
        not body
        or "content-disposition" in response.headers
        or "x-content-sha256" in response.headers
        or "content-encoding" in response.headers
        or "application/json" not in response.headers.get("content-type", "")
    ):
        return response
    renamed = runs.public_json(body, request.url.path)
    if renamed is not body:
        response.body = renamed
        response.headers["Content-Length"] = str(len(renamed))
    return response
