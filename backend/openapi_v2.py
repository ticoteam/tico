"""The stable v2 contract for a team's own frontend: `GET /api/v2/openapi.json`.

FastAPI would describe every route, runner and bot endpoint included. A frontend team needs the
resources a person's app is built from, so this module keeps only those, named and grouped by resource where each route
is declared (`**api_v2(...)` on its decorator, backend/api_contract.py), and describes the answers a person gets. A path
lists its methods in the order the app registers them. Handlers return plain dictionaries, which backend/fast_json.py encodes; their
shapes are TypedDicts in backend/api_answers/, one module per tag, whose schemas FastAPI writes. Tags not moved there yet
keep hand-written JSON Schema in backend/api_schemas/. A test (backend/tests/test_openapi_v2.py) checks both against
live responses. The document is generated, not committed:
`python3 -m backend.openapi_v2 > openapi-v2.json` writes it, `--check` confirms it generates the same bytes twice, and
the server serves it at `GET /api/v2/openapi.json`.

Anything not listed is internal and may change in any release. See docs/api.md.
"""

import copy
import datetime
import json
import re
import sys
from pathlib import Path

from . import fast_json
from .api_answers._base import HAND_WRITTEN
from .api_contract import DEPRECATED_AT, MARK, SUNSET, error, ref
from .api_schemas import SCHEMAS

VERSION = "2.0.0"

TAGS = {
    "Session": "Who is calling, and how a frontend signs in (docs/custom-frontend.md).",
    "Team": "This installation's names and settings.",
    "Repositories": "Team repositories, the company's GitHub App connection (the Owner), product-repository creation "
    "(the Owner, or a bot with Create product repositories), and bot repository access.",
    "Subscriptions": "Provider logins and usage for a computer's own sign-in.",
    "Team chart": "Humans and bots, and who reports to whom.",
    "Bots": "The bots a person can see, and their live status.",
    "Computers": "The computers that run bots: what each one runs at once, and the commands agents run on their Pool.",
    "Conversations": "Chats with bots: send, list, and stream replies.",
    "Tasks": "Work assigned to people and bots.",
    "Pipelines": "The stages a task goes through and what it takes to leave each one.",
    "Updates": "The updates bots post on their own cadence: static Alignment snapshots.",
    "Changelog": "Product announcements and the signed-in person's read state (docs/updates.md).",
    "Needs you": "What is waiting on the signed-in person: approvals, tasks and what holds them up.",
    "Inbox": "Everything waiting on the signed-in person in one derived list: their tasks' asks, threads with "
    "something new or an open @ of them, and their own mailbox's unread mail, with their snoozes, pins and Inbox Rules.",
    "Availability": "Availability endpoints (docs/availability.md): pools of hosts whose open slots a site or a bot reads "
    "and books, with plain-English rules a decision model applies.",
    "Meetings": "Recorded meetings.",
    "Calls": "Calls in a thread (docs/meet.md): a Google Meet, or a Tico Meet call with audio and screen share, a live "
    "transcript posted to the thread when it ends, and bots that listen and, in Tico Meet, answer aloud. Joining a Tico Meet call hands back a token for "
    "audio and screen share only, never a camera; joining a Google Meet hands back its link.",
    "Files": "What a bot creates, revises or delivers, listed on its page (docs/files.md).",
    "Pages": "HTML pages bots publish and keep current (docs/pages.md): a file with a cadence, a data date and a status line.",
    "Docs": "The team's docs (docs/docs.md): internal docs written or imported in Tico, with history and locks; external sources, including indexed public GitHub docs; and search across them.",
    "Assistant": "The signed-in person's own private Assistant chat (docs/assistant.md): ask, and confirm what it proposes.",
    "Goals": "What every person and bot is for (docs/goals-and-kpis.md): "
    "goals with a colour Tico works out, unless a person set one; check-ins in the owner's words; "
    "proposals the owner confirms.",
    "Usage": "Estimated model spend per bot (docs/usage.md): tokens counted by each run's computer, priced at list price.",
    "Limits": "Live operational spend caps, rate limits, active blockers, and runaway guard controls filtered to the caller's view.",
    "Health": "Whether the installation is working.",
    "Monitor": "Read-only activity, people, and refusal debugging for owners and admins (backend/debug_monitor.py).",
    "Live events": "One server-sent event stream for a person's pages (docs/custom-frontend.md, Live events): tasks, "
    "messages, runs, bots and Needs you as they change, resumable from a change number.",
    # Tags add rich display data beside the existing task label keys.
    'Tags': "Tags, metadata, markdown checklists and reusable templates.",
    # The named events automations and outgoing webhooks listen for (backend/event_catalog.py).
    'Events': "The catalog of named events (docs/routines.md).",
    'Finance': "Budgets, the P&L, expenses, bills, invoices, contacts, reports and the work inbox, as far as the "
    "caller sees; Finance actions, committed or sent to one person for approval.",
    # Automations (backend/automations.py).
    'Automations': "A trigger and a tree of steps (filter, decide, llm, find, bot_turn, paths, action), saved as versions; "
    "one permission rule for UI, CLI and MCP.",
    'Requesters': "Who asked for a task: teammates and outside contacts, and the moderation of a task's public comments (docs/tasks.md).",
    'Support': 'Reports to Tico support (docs/support.md).',
    'Improve': "Improve (docs/improve.md): the changes the Loop Agent and the daily pre-pass propose for the company and each "
    "shared pipeline, on its org chart, each accepted, dismissed or undone by a person through the object's own path.",
    'Rules': "Org rules: what teammates follow (internal) and what someone outside requires (external), with their "
    "due dates and sources.",
    'Risk': "Risks: tags of kind risk that any task can carry, the matter facts and key dates of each tagged task, and the rules and "
    "documents linked to a risk.",
    # Page history (backend/page_history.py): a person's own, kept 30 days; Tico reads it as the person.
    'Page history': "The pages the signed-in person opened in the app in the last 30 days, newest first, kept so Tico "
    "knows where they have been. Nobody else reads them; clearing removes the list.",
    # Contacts (backend/entities/routes.py).
    'Contacts': "People, organizations and places as the caller sees them, records per connection, and "
    "relationship activity including outside conversations.",
    # Company › Products (backend/products.py): Contacts Product records our company owns.
    'Products': "Our products: kind, status, tax kind, owner, code, the agreement each is sold under and the vendors it "
    "depends on. Each is a Contacts Product record company/self owns.",
    'Inbound': 'Shared company inbound email and SMS for people and agents; reads never consume messages.',
    'Triggers': 'Webhook triggers: an address any sender can post to, how its calls are verified, kept and run again.',
    'Tools': 'Every way the company reaches the outside world in one list, and API tools: their keys per level, who can use each, its checks and calls.',
    'Webhook relay': 'Addresses for triggers through Tico Agent Tools: they keep deliveries while this server is off (backend/hook_relay.py).',
    'Sleep when idle': 'A server Tico hosts stops after quiet hours and starts again on a webhook, a routine or a sign-in (backend/sleep_idle.py).',
    'Screening': 'Prompt-injection screening of outside text at the doors it comes in by (backend/screening.py).',
    'Notices': 'Notices from Tico Team: the ones that came through the Agent Tools relay and the current one from the release check.',
    'Outbound actions': "The outbound gate (docs/outbound-actions.md): one queue for sends and outside writes, each "
    "decided by the company's policy per channel and audience, approved once where it asks first, and settled from the "
    "provider's answer.",
    'Social': 'Connected accounts, posts, media uploads, comments, reviews, direct messages, mentions, analytics and weekly scheduling through Tico Agent Tools (docs/outbound-actions.md).',
    'Webhooks': "Outgoing webhooks: endpoints a person owns, the events Tico sends them, and each send's log (docs/webhooks.md).",
    'Pins': "Library pages pinned to a bot's sidebar (docs/overview.md). A pin widens nobody's read.",
    # Settings > Providers: saved plans, keys and agent payment choices (backend/model_subscriptions.py).
    'Model subscriptions': "Saved plans and keys in people's pools, and each agent's Paid by per runtime. People can "
    "add their own plans and API keys. Owners and admins can add for a teammate. The provider's owner or an admin "
    "can manage it. A value is sent only to add or reconnect a subscription. No answer carries it.",
    'Slack links': "A thread's link to a Slack channel, both ways (docs/slack.md): asked for by an admin, checked by the "
    "gateway, then active, suspended or refused. Admins only.",
    # Threads (docs/dev/threads-contract.md §10): a thread is a conversation read through threads.view, and its messages
    # carry thread_id, root_id-free fields as _message_out writes them.
    'Threads': "Threads: the sidebar, a thread and its timeline, read marks, search, members, follow, and the messages "
    "in a thread. A thread the viewer may not read answers 404, never 403.",
    # Feedback on work (backend/modules/feedback/feedback.py): 👍/👎 with a reason on a message, task or approval a bot or a person made.
    'Feedback': "A person's 👍 or 👎 on a message, task or approval a bot or another person made, with an optional reason: "
    "a 👎 on a bot's work can tell the bot (a note for its next run in that conversation) or become an org rule. "
    "Every answer leaves out feedback on what the caller cannot read.",
    # Tools (backend/modules/channels/mail/mailboxes.py): which inboxes Tico uses and who may use each.
    'Mailboxes': "Which mailboxes Tico uses and who may use each: Read, or Read and write (organize, draft and send, as far as the company allows).",
    'Email': "Live Gmail organizing; Gmail holds the mail and Tico records only action details and ids.",
    'Letters out': "Physical letters sent through Agent Tools; approvals bind the saved proof and price.",
    'Physical mail': "Company letters, explicit Read grants and legal mail routing (docs/dev/physical-mail.md).",
    'Email sending': "One sending policy and durable undo queue for bots, automations and people acting through Tico.",
    'Alerts': "Personal phone verification, consent and opt-in paging, paid by the company at $1 per accepted alert.",
    # The company skills directory (backend/skills.py): the web's reads and proposal answers are declared
    # (backend/api_schemas/skills.py); the install writes and the helper's routes list the route only.
    'Skills': "The company's approved skills: proposals and approval, screening state, and installs for bots and people (docs/skills.md).",
    # Calendar (docs/dev/calendar-contract.md, HTTP): one way in for Google, Tico and derived calendars.
    'Calendar': "Calendars of people, bots, shared calendars and teams: Google read live, Tico events, runs, due dates and time "
    "away merged into one list of occurrences (docs/dev/calendar-contract.md).",
    # Permissions read/explain views (backend/permissions_view.py): S13-scoped subject, resource, explain, requests and rules.
    'Permissions': "Inspect who can see, read, write, and manage actors and resources, explain access decisions, and read company permission rules and access requests.",
}


PROBLEM = {
    "type": "object",
    "required": ["error"],
    "properties": {
        "error": {
            "type": "object",
            "required": ["code", "detail"],
            "additionalProperties": True,
            "properties": {
                "code": {"type": "string"},
                "detail": {"type": "string"},
                "retryable": {"type": "boolean"},
                "sign_in": {"type": "string", "description": "On a 401 with built-in sign-in: the login path"},
                # Any route a person calls answers 402 `locked` while a Tico Cloud company is locked
                # (backend/cloud_access.py gate), so the refusal's access lives on the shared error, optional.
                "cloud": {
                    "allOf": [ref("CloudAccess")],
                    "description": "On a 402 `locked`: the company's Tico Cloud access, with where to pay",
                },
            },
        }
    },
}


# The methods that write. Each /api/v2 write declares the Idempotency-Key header, required unless its route says not
# (api_v2's idempotency).
WRITE_METHODS = ("post", "put", "patch", "delete")

DESCRIPTION = (
    "The stable API for building your own frontend on Tico. Everything here keeps its shape within v2: fields are added, "
    "never removed or renamed. An operation that will go is marked deprecated with its last day in x-tico-sunset, at least 60 "
    "days ahead, and answers with Deprecation and Sunset headers until then. Routes not listed are internal. "
    "Granola connection and sync writes do not require an idempotency key, nor does POST /api/v2/inbound/tasks, whose "
    "own `key` is its idempotency, nor do an availability endpoint's bookings, whose `request_id` is. Inbox company connection actions reconcile the same short-lived code under current grant checks. "
    "Other writes need an `Idempotency-Key` header (1-200 characters; a retry with the same "
    "key and body returns the first answer). Errors are `{\"error\": {code, detail, retryable}}`. See docs/custom-frontend.md."
)


def _refs(node, found):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/schemas/"):
                found.add(value.rsplit("/", 1)[1])
            else:
                _refs(value, found)
    elif isinstance(node, list):
        for value in node:
            _refs(value, found)


def _closure(components, names):
    """The components named and every one they refer to, by name; a name with no component is left out."""
    keep, queue = {}, sorted(names)
    while queue:
        name = queue.pop()
        if name in keep or name not in components:
            continue
        keep[name] = components[name]
        more = set()
        _refs(components[name], more)
        queue.extend(sorted(more))
    return keep


def operations(app):
    """Each stable operation as (path, method, tag, operationId, summary, contract): the routes whose decorator
    carries api_v2(...), in the order the app serves them, with what api_v2 says about each (backend/api_contract.py)."""
    found, seen = [], set()
    for route in app.routes:
        extra = getattr(route, "openapi_extra", None) or {}
        if MARK not in extra:
            continue
        for method in sorted(m.lower() for m in route.methods):
            for key in ((route.path_format, method), extra["operationId"]):
                if key in seen:
                    raise RuntimeError("%s %s: %r is declared twice" % (method.upper(), route.path_format, key))
                seen.add(key)
            if route.tags[0] not in TAGS:
                raise RuntimeError(
                    "%s %s has the tag %r, which is not in TAGS" % (method.upper(), route.path, route.tags[0])
                )
            found.append((route.path_format, method, route.tags[0], extra["operationId"], route.summary, extra[MARK]))
    return found


def _stable_path_entries(app):
    """Per-path regex specs for every stable path except the event stream."""
    path_params = {
        (route.path_format, name)
        for route in app.routes
        if MARK in (getattr(route, "openapi_extra", None) or {})
        for name in re.findall(r"\{([^}:]+):path\}", getattr(route, "path", ""))
    }

    def _pattern_for(path):
        def _repl(match):
            name = match.group(1)
            return ".+" if (path, name) in path_params else "[^/]+"

        return re.sub(r"\\\{([^}]+)\\\}", _repl, re.escape(path))

    seen = set()
    entries = []
    for path, *_ in operations(app):
        if path == "/api/v2/events" or path in seen:
            continue
        seen.add(path)
        has_path = any(p == path for p, _ in path_params)
        entries.append((path, has_path, path.split("/"), _pattern_for(path)))
    return entries


def stable_path(app):
    """The pattern of every stable path but the event stream: the answers that carry display names (app.py). Built once
    per app, on first use."""
    pattern = getattr(app.state, "stable_path", None)
    if pattern is None:
        pattern = app.state.stable_path = re.compile("|".join(pat for _, _, _, pat in _stable_path_entries(app)))
    return pattern


def _plain_param_shape(segments):
    """Normalized segment tuple when every parameterized segment is a whole `{name}`, else None."""
    shape = []
    for seg in segments:
        if "{" in seg or "}" in seg:
            if not (seg.startswith("{") and seg.endswith("}") and seg.count("{") == 1 and seg.count("}") == 1):
                return None
            shape.append("{}")
        else:
            shape.append(seg)
    return tuple(shape)


def _segments_can_overlap(a_segs, a_has_path, b_segs, b_has_path):
    if not a_has_path and not b_has_path and len(a_segs) != len(b_segs):
        return False
    for a, b in zip(a_segs, b_segs, strict=False):
        if "{" in a or "}" in a or "{" in b or "}" in b:
            if a_has_path or b_has_path:
                break
            continue
        if a != b:
            return False
    return True


def _build_stable_route_table(app):
    """Map each route in `app.routes` to True, False, a small compiled regex, or None (fall back to `stable_path`),
    so matching a request's resolved route avoids running the giant alternation regex on every request."""
    from fastapi.routing import APIRoute
    from starlette.convertors import FloatConvertor, IntegerConvertor, StringConvertor, UUIDConvertor
    from starlette.routing import Route as StarletteRoute

    single_seg = (StringConvertor, IntegerConvertor, FloatConvertor, UUIDConvertor)
    std_matches = (StarletteRoute.matches, APIRoute.matches)
    entries = _stable_path_entries(app)
    if not entries:
        return {}
    stable_static = {path for path, _, segs, _ in entries if all("{" not in s and "}" not in s for s in segs)}
    param_entries = [e for e in entries if e[0] not in stable_static]
    stable_shapes = set()
    for _, has_path, segs, _ in entries:
        if not has_path and (shape := _plain_param_shape(segs)) is not None:
            stable_shapes.add(shape)

    table = {}
    for route in app.routes:
        if not (isinstance(route, StarletteRoute) and type(route).matches in std_matches):
            continue
        extra = getattr(route, "openapi_extra", None) or {}
        is_seg = all(isinstance(c, single_seg) for c in route.param_convertors.values())
        if MARK in extra and route.path_format != "/api/v2/events" and is_seg:
            table[id(route)] = (route, True)
            continue
        if not route.param_convertors and route.path_regex.pattern in (
            f"^{re.escape(route.path)}$",
            rf"^{re.escape(route.path)}\Z",
        ):
            if route.path in stable_static:
                table[id(route)] = (route, True)
                continue
            r_segs = route.path.split("/")
            overlapping = [
                pat for _, sp_pc, s_segs, pat in param_entries if _segments_can_overlap(r_segs, False, s_segs, sp_pc)
            ]
            table[id(route)] = (
                route,
                bool(overlapping and re.compile("|".join(overlapping)).fullmatch(route.path) is not None),
            )
            continue
        r_segs = route.path_format.split("/")
        if is_seg and (shape := _plain_param_shape(r_segs)) is not None and shape in stable_shapes:
            table[id(route)] = (route, True)
            continue
        overlapping = [
            pat for _, sp_pc, s_segs, pat in entries if _segments_can_overlap(r_segs, not is_seg, s_segs, sp_pc)
        ]
        if not overlapping:
            table[id(route)] = (route, False)
        elif len(overlapping) <= 32:
            table[id(route)] = (route, re.compile("|".join(overlapping)))
        else:
            table[id(route)] = (route, None)
    return table


def _stable_route_table(app):
    routes = app.routes
    kept = getattr(app.state, "stable_route_match", None)
    if kept is None or kept[0] is not routes or kept[1] != len(routes):
        kept = (routes, len(routes), _build_stable_route_table(app))
        app.state.stable_route_match = kept
    return kept[2]


def matches_stable_path(app, path, route=None):
    """Whether `path` matches `stable_path(app)`, resolved in O(1) from `route` when known."""
    if route is not None and not path.endswith("\n"):
        found = _stable_route_table(app).get(id(route))
        if found is not None and found[0] is route:
            entry = found[1]
            if entry is True:
                return True
            if entry is False:
                return False
            if entry is not None:
                return entry.fullmatch(path) is not None
    return stable_path(app).fullmatch(path) is not None


def spec(app):
    """The v2 document for this app: the stable operations of `app.openapi()`, described."""
    full = copy.deepcopy(app.openapi())
    paths = {}
    for path, method, tag, op_id, summary, contract in operations(app):
        op = (full["paths"].get(path) or {}).get(method)
        if op is None:
            raise RuntimeError("the stable API lists %s %s, which the server does not serve" % (method.upper(), path))
        contract = copy.deepcopy(contract)  # the document is the caller's to change; the routes' declarations are not
        op.pop(MARK, None)
        op.pop("tags", None)  # FastAPI puts a route's own tags first; the document has them after its answers
        op["tags"], op["operationId"], op["summary"] = [tag], op_id, summary
        op.pop("description", None)
        responses = {code: r for code, r in op.get("responses", {}).items() if code != "422"}
        answer = contract.get("answer")
        if isinstance(answer, str):
            answer = {"description": "OK", "content": {"application/json": {"schema": ref(answer)}}}
        if answer:
            responses["200"] = answer
        if "request_body" in contract:
            op["requestBody"] = contract["request_body"]
        if "description" in contract:
            op["description"] = contract["description"]
        for param in op.get("parameters", []):
            if param["name"] in contract.get("parameters", {}):
                param["description"] = contract["parameters"][param["name"]]
        if contract.get("security") != []:
            responses["401"] = error("Not signed in")
            responses["422"] = error("Invalid request or rule: error.code and field-specific error.detail")
        for code, response in contract.get("responses", {}).items():
            if response is None:
                responses.pop(code, None)
            else:
                responses[code] = response
        if "security" in contract:
            op["security"] = contract["security"]
        ok = (responses.get("200") or {}).get("content", {}).get("application/json", {}).get("schema")
        if contract.get("typed") and isinstance(ok, dict):
            ok.pop("title", None)  # FastAPI titles an inline answer ("Response 200 ..."): a list of answers, say
        op["responses"] = dict(sorted(responses.items()))
        if method in WRITE_METHODS and path.startswith("/api/v2/"):
            optional = contract.get("idempotency")
            parameters = op.setdefault("parameters", [])
            parameters[:] = [p for p in parameters if (p.get("name"), p.get("in")) != ("Idempotency-Key", "header")]
            parameters.append(
                {
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": optional is None,
                    "schema": {"type": "string"},
                    "description": optional
                    or "1-200 characters. Reusing a key with the same body replays the first answer.",
                }
            )
        paths.setdefault(path, {})[method] = op
    used = set()
    _refs(paths, used)
    # FastAPI's schemas: the request bodies (backend/models.py) and the answers declared in backend/api_answers/.
    generated = full.get("components", {}).get("schemas", {})
    # An answer that refers to one still written by hand names a stand-in (api_answers._base.hand_written): the
    # hand-written schema of that name takes its place.
    stand_ins = {name for name, schema in generated.items() if schema.get(HAND_WRITTEN)}
    if stand_ins - SCHEMAS.keys():
        raise RuntimeError("No hand-written schema for: " + ", ".join(sorted(stand_ins - SCHEMAS.keys())))
    generated = {name: schema for name, schema in generated.items() if name not in stand_ins}
    collisions = (SCHEMAS.keys() | {"Problem"}) & generated.keys()
    if collisions:
        raise RuntimeError("Generated and hand-written schema names collide: " + ", ".join(sorted(collisions)))
    components = {"Problem": PROBLEM, **SCHEMAS, **generated}
    keep = _closure(components, used | {"Problem"})
    published = set()
    _refs(list(keep.values()), published)
    if (used | published) - keep.keys():
        raise RuntimeError(
            "The document refers to schemas it does not have: " + ", ".join(sorted((used | published) - keep.keys()))
        )
    # Two classes of one name (an answer and a request body) make FastAPI rename both ("Name-Input", "Name-Output", or
    # "backend__module__Name"), which would rename a published answer without a word.
    answers = set()
    _refs([op["responses"].get("200") for ops in paths.values() for op in ops.values()], answers)
    renamed = sorted(name for name in _closure(components, answers) if not re.fullmatch(r"[A-Za-z0-9]+", name))
    if renamed:
        raise RuntimeError(
            "An answer shares its name with another schema, so FastAPI renamed it: " + ", ".join(renamed)
        )
    return {
        "openapi": full["openapi"],
        "info": {"title": "Tico API (v2)", "version": VERSION, "description": DESCRIPTION},
        "tags": [{"name": name, "description": text} for name, text in TAGS.items()],
        "paths": dict(sorted(paths.items())),
        "components": {
            "schemas": dict(sorted(keep.items())),
            "securitySchemes": {
                "bearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "A bearer session from POST /auth/token (browser apps) or a personal API token (servers).",
                },
                "serviceKey": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "A service key, tico_sk_...: a tasks key reaches POST /api/v2/inbound/tasks and nothing else "
                    "(an update key reaches only /api/v2/system/update, an availability key only an availability endpoint's "
                    "slots and book routes and one booking's, a bookings key only its list of bookings, "
                    "docs/service-keys.md).",
                },
                "cookie": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "tico_session",
                    "description": "The browser session of Tico's own page (`__Host-tico_session` over https).",
                },
            },
        },
        "security": [{"bearer": []}, {"cookie": []}],
    }


def served(app):
    """`spec(app)` as the bytes the server answers with, built once an app: its routes are fixed once it serves, and
    every `tico find` asks for them."""
    body = getattr(app.state, "openapi_v2", None)
    if body is None:
        body = app.state.openapi_v2 = fast_json.dumps(spec(app))
    return body


def generate():
    """The document for a default installation: what GET /api/v2/openapi.json serves to a signed-in caller."""
    import tempfile
    from .app import create_app
    from .config import Settings

    with tempfile.TemporaryDirectory() as tmp:
        return spec(create_app(Settings(db_path=Path(tmp) / "hub.db")))


def render(document):
    return json.dumps(document, indent=2, sort_keys=False) + "\n"


# Route families whose every served route must be documented in OpenAPI v2 (no silent undocumented /api/v2 routes;
# PR #6326 caught an undocumented threads dry-run endpoint only at release validation).
DOCUMENTED_AREAS = (
    "/api/v2/threads",
    "/api/v2/calls",
    "/api/v2/slack/links",
    "/api/v2/uploads/threads",
    "/api/v2/messages/{message_id}",
    "/api/v2/rule-holds",
)


# The routes runners call (docs/runner-wire-contract.md). Not in the image: only `--check` reads it.
RUNNER_WIRE = Path(__file__).resolve().parents[1] / "contracts" / "runner" / "wire.json"


def _place(method, path):
    """An operation by its method and path, whatever its path parameters are called."""
    return method.upper(), re.sub(r"\{[^}]*\}", "{}", path)


def bucket_problems(document, wire):
    """A route under /api/v2/ is public (this document), the runner's (`wire`, contracts/runner/wire.json) or internal
    (neither). Never public and the runner's at once: each has its own compatibility rules and its own check."""
    runner = {_place(end["method"], end["path"]) for end in wire["endpoints"].values()}
    return [
        f"{method.upper()} {path} is both public (api_v2) and in the runner wire contract: it can be only one"
        for path, ops in document["paths"].items()
        for method in ops
        if _place(method, path) in runner
    ]


def _is_day(text):
    try:
        return datetime.date.fromisoformat(text).isoformat() == text
    except (TypeError, ValueError):
        return False


def deprecation_problems(document):
    """Every deprecated operation says since when (x-tico-deprecated-at), which its Deprecation header carries, and both
    of its dates are dates in order. How far ahead the sunset is is scripts/check_api_contract.py's."""
    problems = []
    for path, ops in document["paths"].items():
        for method, op in ops.items():
            label = f"{method.upper()} {path}"
            dates = {key: op[key] for key in (DEPRECATED_AT, SUNSET) if key in op}
            if op.get("deprecated") and DEPRECATED_AT not in dates:
                problems.append(f"deprecated without {DEPRECATED_AT}: {label}")
            if not op.get("deprecated"):
                problems += [f"{key} without deprecated: {label}" for key in dates]
            wrong = [f"{key} is not a date (YYYY-MM-DD): {label}" for key, day in dates.items() if not _is_day(day)]
            problems += wrong
            if len(dates) == 2 and not wrong and dates[SUNSET] < dates[DEPRECATED_AT]:
                problems.append(f"{SUNSET} is before {DEPRECATED_AT}: {label}")
    return problems


def contract_problems(app, document):
    """Fast structural contract checks over the built app and OpenAPI v2 document. Runs in `--check` on every PR."""
    problems = []
    ids = [op["operationId"] for ops in document["paths"].values() for op in ops.values()]
    seen_ids = set()
    for op_id in ids:
        if op_id in seen_ids:
            problems.append(f"duplicate operationId: {op_id}")
        seen_ids.add(op_id)
        if not re.fullmatch(r"[a-z][A-Za-z0-9]+", op_id):
            problems.append(f"operationId must be lowerCamelCase: {op_id}")
    for path, ops in document["paths"].items():
        for method, op in ops.items():
            params = [(p["name"], p["in"]) for p in op.get("parameters", [])]
            if len(params) != len(set(params)):
                problems.append(f"duplicate parameter on {method.upper()} {path}")
            if path.startswith("/api/v2/") and method in WRITE_METHODS:
                if "Idempotency-Key" not in [p["name"] for p in op.get("parameters", [])]:
                    problems.append(f"write operation missing Idempotency-Key header: {method.upper()} {path}")
    rendered = render(document)
    if "#/$defs/" in rendered:
        problems.append("rendered OpenAPI document contains raw #/$defs/ reference")
    tagged = {tag for ops in document["paths"].values() for op in ops.values() for tag in op["tags"]}
    if tagged != set(TAGS):
        extra = sorted(tagged - set(TAGS))
        missing = sorted(set(TAGS) - tagged)
        if extra:
            problems.append(f"unknown OpenAPI tag(s): {', '.join(extra)}")
        if missing:
            problems.append(f"unused TAGS entry(s): {', '.join(missing)}")
    schemas = document["components"]["schemas"]
    dangling = sorted(
        {ref_name for ref_name in re.findall(r"#/components/schemas/(\w+)", rendered) if ref_name not in schemas}
    )
    if dangling:
        problems.append(f"dangling schema ref(s): {', '.join(dangling)}")
    stable = {(m, p) for p, m, *_ in operations(app)}
    served_routes = set()
    for route in app.routes:
        rpath = re.sub(r"\{(\w+):path\}", r"{\1}", getattr(route, "path", ""))
        if rpath.startswith(DOCUMENTED_AREAS):
            served_routes |= {
                (m.lower(), rpath) for m in getattr(route, "methods", None) or () if m not in ("HEAD", "OPTIONS")
            }
    documented = {(m, p) for m, p in stable if p.startswith(DOCUMENTED_AREAS)}
    undocumented = sorted(served_routes - documented)
    if undocumented:
        listed = ", ".join(f"{m.upper()} {p}" for m, p in undocumented)
        problems.append(f"served route(s) missing api_v2(...) declaration: {listed}")
    problems += deprecation_problems(document)
    return problems + bucket_problems(document, json.loads(RUNNER_WIRE.read_text()))


def determinism_problem():
    """None when two generations give the same bytes and pass contract checks, else the reason they do not."""
    import tempfile
    from .app import create_app
    from .config import Settings

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Settings(db_path=Path(tmp) / "hub.db"))
        first_doc = spec(app)
        problems = contract_problems(app, first_doc)
        if problems:
            return "; ".join(problems)
        first = render(first_doc)
    if render(generate()) != first:
        return "the API spec differs between two generations of the same code: something in it is not deterministic"
    return None


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(determinism_problem() or 0)  # a message exits non-zero; None exits 0
    sys.stdout.write(render(generate()))
