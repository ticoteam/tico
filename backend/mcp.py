"""The hub as an MCP server: `POST /api/v2/mcp`, streamable HTTP, JSON replies.

The tool table is `clients/hubtools.py`; this module only binds it to the running app. Each
`tools/call` becomes ordinary requests against this same application, carrying the caller's
own `Authorization` header through the same middleware and routes a `hub` command would hit.
There is no privileged path: whatever a bot may not do over HTTP it may not do here either.

Stateless on purpose: no session id, no server-initiated stream (GET answers 405). A
notification such as `notifications/initialized` is accepted with 202 and no body.
"""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.message import Message
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import StrictStr

from clients import hubtools
from clients.tico import (
    STREAM_WAIT,
    TOOL_HEADER,
    MultipartBody,
    gateway_data_timeout,
    gmail_read_timeout,
    inbound_wait_timeout,
)
from . import api_routing
from .api_contract import api_v2, error
from .deps import Injected
from .models import Contract
from .store import Problem

PATH = "/api/v2/mcp"
TOOL_DOORS = frozenset(("local", "cli"))
LOCAL_TOOL_MAX_LEN = 80
LOCAL_TOOL_HEADER_MAX_LEN = max(len(d) for d in TOOL_DOORS) + 1 + LOCAL_TOOL_MAX_LEN
LOCAL_RECORD_MAX_QUEUED = 200
INTERNAL_TIMEOUT_S = 60
FUTURE_MARGIN_S = 5
MAX_CONTENT_BYTES = 1024 * 1024
RAW_BLOCK_BYTES = 1024 * 1024


def raw_body(raw):
    """(the request's content, its headers) for `raw` as `Client.request` sends it: a file or a MultipartBody streamed a
    block at a time with its size up front, anything else as bytes. A seekable file is rewound first, so it is sent
    whole, as its size says."""
    content_type = getattr(raw, "content_type", "application/octet-stream")
    if isinstance(raw, MultipartBody):
        return raw_blocks(raw), {"Content-Type": content_type, "Content-Length": str(raw.size)}
    if hasattr(raw, "read"):
        if hasattr(raw, "seek"):
            raw.seek(0)
        return raw_blocks(raw), {"Content-Type": content_type, "Content-Length": str(os.fstat(raw.fileno()).st_size)}
    return bytes(raw), {"Content-Type": content_type}


async def raw_blocks(source):
    """`source` read a block at a time, each read off the event loop, so the body is never held whole."""
    blocks = iter(lambda: source.read(RAW_BLOCK_BYTES), b"") if hasattr(source, "read") else iter(source)
    while (block := await asyncio.to_thread(next, blocks, None)) is not None:
        yield block


def response_content(response):
    data = response.content[:MAX_CONTENT_BYTES]
    content_type = response.headers.get("content-type", "application/octet-stream")
    disposition = Message()
    disposition["content-disposition"] = response.headers.get("content-disposition", "")
    if content_type == "application/octet-stream" and (filename := disposition.get_filename()):
        from clients.bot_files import TYPES

        content_type = TYPES.get(PurePosixPath(filename).suffix.lower(), content_type)
    is_text = content_type.startswith("text/") or content_type.split(";", 1)[0] in (
        "application/json",
        "application/xml",
        "application/javascript",
    )
    return {
        "content_type": content_type,
        "bytes": len(data),
        "truncated": len(response.content) > MAX_CONTENT_BYTES,
        **(
            {"text": data.decode(response.encoding or "utf-8", errors="replace")}
            if is_text
            else {"base64": base64.b64encode(data).decode("ascii")}
        ),
    }


class ApiProblem(Exception):
    """What an internal request's error body says, in the shape `hub` prints."""

    def __init__(self, code, detail, status, retryable=False, operation_id=None, extra=None):
        super().__init__(detail)
        self.code, self.detail, self.status = code, detail, status
        self.retryable, self.operation_id = retryable, operation_id
        # What the error put beside code and detail: a task refusal's `missing`, `next` and `version`.
        self.extra = extra or {}


class InProcessApi:
    """`api.get` / `api.post` / `api.patch` / `api.request` for `hubtools`, answered by this application in-process.

    Runs on a worker thread; each call is a coroutine handed to the server's event loop.
    """

    docs_wait_max = 20  # Return recoverable ids well before the HTTP proxy times out.

    def __init__(self, app, loop, authorization, base_url):
        self.app, self.loop, self.base_url = app, loop, base_url
        self.headers = {
            "Authorization": authorization,
            "Accept": "application/json",
            "User-Agent": "Tico-MCP/" + hubtools.SERVER_INFO["version"],
        }

    def _send(self, method, path, body=None, key=None, query=None, delegate=False, raw=None):
        """One request through the app (its middleware and routes, with the caller's own Authorization), as a response.
        `raw` (bytes, a file or a MultipartBody) is the body as it is, never JSON."""
        if raw is not None and body is not None:
            raise ValueError("Send either a JSON body or opaque bytes, not both")
        path = "/api/v2/" + path.replace("#", "%23")
        resolved = httpx.URL(self.base_url).join(path).path
        lower = resolved.lower()
        if (
            not resolved.startswith("/api/v2/")
            or any(seg in (".", "..") for seg in resolved.split("/"))
            or lower == "/api/v2/mcp"
            or lower.startswith("/api/v2/mcp/")
        ):
            raise ValueError("Path must stay inside /api/v2/ and cannot call /api/v2/mcp")
        timeout = inbound_wait_timeout(method, path, body, INTERNAL_TIMEOUT_S, query=query)
        timeout = gmail_read_timeout(method, path, timeout)
        timeout = gateway_data_timeout(method, path, timeout)
        content, raw_headers = raw_body(raw) if raw is not None else (None, {})
        if raw is not None and hasattr(raw, "read"):
            timeout = max(timeout, STREAM_WAIT)  # a file streamed from disk: stored after its last block
        # A no-op when the caller already allocated it (`_run`, `request`, which report it on an error); a direct
        # caller of `_send` still gets one id for the request and the timeout.
        key = operation_key(method, raw, key)

        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=self.base_url, timeout=timeout) as client:
                headers = {**self.headers, **raw_headers}
                if delegate:
                    headers["X-Tico-On-Behalf-Of"] = delegate if isinstance(delegate, str) else "turn"
                if raw is not None or method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
                    headers["Idempotency-Key"] = key
                return await client.request(
                    method, path, json=body, content=content, headers=headers, params=query or None
                )

        future = asyncio.run_coroutine_threadsafe(go(), self.loop)
        try:
            response = future.result(timeout + FUTURE_MARGIN_S)
        except TimeoutError:
            future.cancel()
            raise ApiProblem(
                "unavailable", "Tico did not answer before the request deadline", 504, retryable=True, operation_id=key
            ) from None
        return response

    def _run(self, method, path, body=None, key=None, query=None, delegate=False, raw=None):
        key = operation_key(method, raw, key)
        response = self._send(method, path, body, key, query, delegate, raw)
        if response.headers.get("content-disposition"):
            payload = response_content(response)
        else:
            try:
                payload = response.json()
            except ValueError:
                payload = response_content(response)
        if response.status_code >= 400:
            raise problem(payload, response.status_code, key)
        return payload

    def request(self, method, path, body=None, key=None, binary=False, delegate=False, raw=None):
        """`Client.request` (clients/tico.py) for a tool that needs it: a file's bytes (`binary`, tico_file_read), a JSON
        call on a full /api/v2/ path, or an opaque body (`raw`: bytes, a file or a MultipartBody, sent as it is),
        answered through the same app and middleware as every other call here."""
        if not path.startswith("/api/v2/"):
            raise ValueError("Use a versioned Tico API path")
        path, _, query = path[len("/api/v2/") :].partition("?")
        if not binary:
            return self.call(method, path, body, key, dict(parse_qsl(query)), delegate, raw=raw)
        key = operation_key(method, raw, key)
        response = self._send(method.upper(), path, body, key, dict(parse_qsl(query)) or None, delegate, raw=raw)
        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            raise problem(payload, response.status_code, key)
        if response.status_code != 200:
            # A picture, video or audio file sent on a link to Tico file hosting (file_delivery.serve): not text.
            raise ApiProblem(
                "file_integrity", "This file is a picture, video or audio file: it is not read as text", 415
            )
        data = response.content
        if len(data) > 20_000_000 or hashlib.sha256(data).hexdigest() != response.headers.get("X-Content-SHA256"):
            raise ApiProblem("file_integrity", "Tico file response failed its size or integrity check", 502)
        return data

    def get(self, path, /, **query):
        return self._run("GET", path, query={k: v for k, v in query.items() if v is not None})

    def post(self, path, body=None, key=None):
        return self._run("POST", path, body=body if body is not None else {}, key=key)

    def patch(self, path, body=None, key=None):
        return self._run("PATCH", path, body=body if body is not None else {}, key=key)

    def call(self, method, path, body=None, key=None, query=None, delegate=False, raw=None):
        method = method.upper()
        return self._run(
            method,
            path.lstrip("/"),
            body=body if body is not None or method != "GET" else None,
            key=key,
            query={k: v for k, v in (query or {}).items() if v is not None},
            delegate=delegate,
            raw=raw,
        )


def problem(payload, status, key):
    """An error response's body as an ApiProblem: `{"error": {code, detail, ...}}`, or a flat refusal whose `error` is
    the code and whose other fields (`detail`, a task refusal's `missing`, `next`, `version`) sit beside it, as
    `clients/tico.py` reads them."""
    error = payload.get("error", {}) if isinstance(payload, dict) else {}
    if isinstance(error, str):
        error = {
            "code": error,
            "detail": payload.get("detail") or payload.get("message") or "",
            **{k: v for k, v in payload.items() if k not in ("error", "message", "detail")},
        }
    if not isinstance(error, dict):
        error = {}
    return ApiProblem(
        error.get("code", "http_error"),
        error.get("detail") or f"HTTP {status}",
        status,
        status == 429 or status >= 500,
        key,
        {k: v for k, v in error.items() if k not in ("code", "detail", "retryable")},
    )


def caller_kind(auth, who):
    """What kind of caller this is, for the tools it is offered (`hubtools.KINDS`): a human as owner, admin or member,
    a bot, Agent Ops, an external agent run by a bot (a Hermes profile), or the Assistant working in a human's private room.
    The Rules Owner is `counsel`: its own tool list (`hubtools.COUNSEL_TOOLS`). The checks are the server's own: `auth.bot_admin`,
    `Identity.agent`, `Identity.via`."""
    from . import hubdb as H

    if who.via == "assistant":
        return "assistant"
    if who.role == "owner":
        return "owner"
    if who.role == "human":
        return "admin" if auth.bot_admin(who) else "member"
    if who.role == "bot":
        return (
            "agent"
            if who.agent
            else "botops"
            if who.actor == H.bot_actor(H.FLEET_MAINTAINER)
            else "counsel"
            if who.actor == "bot:" + H.RULES_OWNER
            else "bot"
        )
    return None


# The code bots, offered only the tools a code bot uses (clients/commands/_access.py DEVELOPER_TOOLS): both Reviewers, the
# QA, Release and Code Hygiene Owners, and a Builder a company still has. A bot is one by its template, its slug (a slug is
# its name), or the pipeline seat it fills (backend/pipeline_seats.py). A Feature Owner writes code too, and is offered
# that list plus the product tools its template names (FEATURE_TOOLS), by its template or the Product Owner seat.
# Everyone else is offered the whole list.
DEVELOPER_TEMPLATES = frozenset(("builder", "reviewer", "qa-owner", "release-owner", "code-hygiene-owner"))
DEVELOPER_SLUGS = DEVELOPER_TEMPLATES | {"reviewer-1", "reviewer-2"}
FEATURE_TEMPLATES = frozenset(("feature-owner",))


def tool_profile(c, auth, who):
    """`developer` for a code bot's own turn (DEVELOPER_TEMPLATES), `feature` for a Feature Owner's (FEATURE_TEMPLATES),
    else "": the tool list `tools/list` offers it
    (hubtools.listing). Only the listing is smaller: every call the caller's kind allows still runs, and the `tico` CLI
    still reaches every route."""
    from . import hubdb as H
    from . import pipeline_seats

    if caller_kind(auth, who) != "bot":
        return ""
    bot = H.actor_id(who.actor)
    row = c.execute(
        "SELECT b.slug, s.template FROM bots b LEFT JOIN bot_settings s ON s.bot_id=b.id WHERE b.id=?", (bot,)
    ).fetchone()
    if row and row[1] in FEATURE_TEMPLATES:
        return hubtools.FEATURE
    if row and (row[1] in DEVELOPER_TEMPLATES or row[0] in DEVELOPER_SLUGS):
        return hubtools.DEVELOPER
    seats = pipeline_seats.resolve(c)
    if who.actor == seats.get(pipeline_seats.PRODUCT_OWNER):
        return hubtools.FEATURE
    roles = (
        pipeline_seats.BUILDER,
        pipeline_seats.REVIEWER_1,
        pipeline_seats.REVIEWER_2,
        pipeline_seats.RELEASE_MANAGER,
    )
    return hubtools.DEVELOPER if who.actor in {seats.get(role) for role in roles} else ""


TOOL_LISTING_KEY = "tool_listing"
TOOL_LISTING_CLI_ONLY_KEY = "tool_listing_cli_only"
TOOL_LISTING_CLI_ONLY_MAX = 10
TOOL_LISTING_MODES = ("full", "short")


class ToolListingMode(Contract):
    mode: Literal["full", "short"] | None = None
    cli_only: list[StrictStr] | None = None


class ToolListing(Contract):
    mode: Literal["full", "short"]
    cli_only: list[str]


def tool_listing_mode(c):
    """Company MCP tool listing mode (`full` or `short`) in `registry_metadata`.
    Missing or unknown values read as `full`, and reading never writes."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (TOOL_LISTING_KEY,)).fetchone()
    value = row[0] if row is not None else None
    if value in TOOL_LISTING_MODES:
        return value
    if value is not None:
        logging.getLogger("tico.mcp").warning(
            "registry_metadata %r has invalid value %r; using full", TOOL_LISTING_KEY, value
        )
    return "full"


def _write_tool_listing_meta(c, key, raw, actor, before, after):
    from . import hubdb as H

    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, raw)
    )
    H.event(c, actor, "settings.tool_listing", key, {"before": before, "after": after})
    return after


def set_tool_listing_mode(c, mode, actor):
    """Write the company MCP tool listing mode and record an audit event in the caller's transaction."""
    if mode not in TOOL_LISTING_MODES:
        raise ValueError(f"Unknown tool listing mode {mode!r}")
    return _write_tool_listing_meta(c, TOOL_LISTING_KEY, mode, actor, tool_listing_mode(c), mode)


def tool_listing_cli_only(c):
    """Agent actor ids (`bot:<id>`) shown no MCP tools, or empty when missing or unreadable."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (TOOL_LISTING_CLI_ONLY_KEY,)).fetchone()
    if row is None:
        return []
    with contextlib.suppress(TypeError, ValueError):
        value = json.loads(row[0])
        if isinstance(value, list) and all(isinstance(v, str) and v.startswith("bot:") and len(v) > 4 for v in value):
            return list(dict.fromkeys(value))
    logging.getLogger("tico.mcp").warning(
        "registry_metadata %r has invalid value %r; using []", TOOL_LISTING_CLI_ONLY_KEY, row[0]
    )
    return []


def set_tool_listing_cli_only(c, actors, actor):
    """Write the CLI-only agent list and record an audit event in the caller's transaction."""
    from . import hubdb as H

    if len(actors) > TOOL_LISTING_CLI_ONLY_MAX:
        raise Problem("validation", f"At most {TOOL_LISTING_CLI_ONLY_MAX} agents may be CLI-only", 422)
    cleaned = list(dict.fromkeys(actors))
    protected = {
        H.assistant_actor(c): "The Assistant",
        H.bot_actor(H.RULES_OWNER): "The Rules Owner",
        H.bot_actor(H.FLEET_MAINTAINER): "Agent Ops",
    }
    for item in cleaned:
        if item in protected:
            raise Problem("validation", f"{protected[item]} cannot be CLI-only", 422)
        bot = H.bot(c, item[4:]) if item.startswith("bot:") and len(item) > 4 else None
        if not bot or bot["state"] != "active":
            raise Problem("validation", f"{item} is not an active agent in this company", 422)
    return _write_tool_listing_meta(
        c, TOOL_LISTING_CLI_ONLY_KEY, json.dumps(cleaned), actor, tool_listing_cli_only(c), cleaned
    )


def packs_for_caller(kind, profile=""):
    """Short-mode tool packs for a caller kind and profile, or None for callers that keep their full listing."""
    if kind in (None, "assistant", "counsel"):
        return None
    if kind in ("owner", "admin", "member"):
        return ["core", "people"]
    if kind == "botops":
        return ["core", "ops"]
    if kind == "bot":
        if profile == hubtools.FEATURE:
            return ["core", "code", "feature"]
        if profile == hubtools.DEVELOPER:
            return ["core", "code"]
    return ["core"]


def tool_packs(c, auth, who, *, profile=None):
    """Tool packs for this caller when short listing or CLI-only applies, or None for the full listing."""
    kind = caller_kind(auth, who)
    if kind == "bot" and who.actor in tool_listing_cli_only(c):
        return []
    if kind in (None, "assistant", "counsel") or tool_listing_mode(c) != "short":
        return None
    resolved = (tool_profile(c, auth, who) if profile is None else profile) if kind == "bot" else ""
    return packs_for_caller(kind, resolved)


def _listing_scope(app, who, kind):
    with app.state.store.read() as c:
        profile = tool_profile(c, app.state.auth, who) if kind == "bot" else ""
        packs = tool_packs(c, app.state.auth, who, profile=profile)
        return profile, packs


def _tool_listing_admin(auth, identity, what):
    """Owners and admins directly; a member, an agent or a delegated turn (Agent Ops, Assistant) is refused."""
    auth.domain(identity)
    if identity.via or not auth.bot_admin(identity):
        raise Problem("forbidden", "Only an owner or an admin " + what, 403)


def operation_key(method, raw, key):
    """A write's operation id, allocated once before it is sent: the caller's own, or a new one. The request, a lost
    answer and an error all report this same id, so a retry can reuse it as the CLI's does."""
    if raw is not None or method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        return key or hubtools_key()
    return key


def hubtools_key():
    import uuid

    return str(uuid.uuid4())


@dataclass(frozen=True)
class Services:
    base_url: str


def wire(app: FastAPI) -> None:
    """The address in-process calls are made to, kept on the app where the old install call stood."""
    settings = app.state.deps.settings
    app.state.mcp_services = Services(base_url=settings.public_url or "http://127.0.0.1")


def _services(request: Request) -> Services:
    return request.app.state.mcp_services


router = api_routing.router()


@router.get(PATH)
def mcp_stream(request: Request):
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post(PATH)
async def mcp(request: Request):
    app = request.app
    base_url = _services(request).base_url
    try:
        message = json.loads(await request.body() or b"null")
    except ValueError:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400
        )
    if not isinstance(message, dict):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Send one JSON-RPC message"}},
            status_code=400,
        )
    api = InProcessApi(app, asyncio.get_running_loop(), request.headers.get("authorization", ""), base_url)
    who = getattr(request.state, "identity", None)
    kind = caller_kind(app.state.auth, who) if who else None
    profile = None
    packs = None
    if who and kind not in (None, "assistant", "counsel") and message.get("method") == "tools/list":
        profile, packs = await asyncio.to_thread(_listing_scope, app, who, kind)
    off = frozenset(m for m, mode in (getattr(app.state, "module_boot", None) or {}).items() if mode == "off")
    protocol = hubtools.Protocol(api, api_error=ApiProblem, kind=kind, profile=profile, off=off, packs=packs)
    started = time.monotonic()
    reply = await asyncio.to_thread(protocol.handle, message)
    if reply is None:
        return Response(status_code=202)
    if message.get("method") == "tools/call":
        await asyncio.to_thread(record_call, app, request, message, reply, time.monotonic() - started)
    return JSONResponse(reply)


@router.get(
    "/api/v2/settings/tool-listing",
    **api_v2(
        "Team",
        "getToolListing",
        "Read this company's MCP tool listing mode (`full` or `short`) and CLI-only agent list. Owners and admins.",
        ToolListing,
        responses={"403": error("forbidden: only an owner or an admin reads the tool listing setting.")},
    ),
)
def get_tool_listing(request: Request, deps: Injected):
    _tool_listing_admin(deps.auth, request.state.identity, "reads the tool listing setting")
    with deps.store.read() as c:
        return {"mode": tool_listing_mode(c), "cli_only": tool_listing_cli_only(c)}


@router.put(
    "/api/v2/settings/tool-listing",
    **api_v2(
        "Team",
        "setToolListing",
        "Set this company's MCP tool listing mode (`full` or `short`) or CLI-only agent list. Owners and admins.",
        ToolListing,
        responses={"403": error("forbidden: only an owner or an admin changes the tool listing setting.")},
    ),
)
def put_tool_listing(request: Request, body: ToolListingMode, deps: Injected):
    who = request.state.identity
    auth = deps.auth

    def admin(identity):
        _tool_listing_admin(auth, identity, "changes the tool listing setting")

    admin(who)
    if body.mode is None and body.cli_only is None:
        raise Problem("validation", "Provide mode or cli_only", 422)

    def work(c):
        cli = (
            tool_listing_cli_only(c)
            if body.cli_only is None
            else set_tool_listing_cli_only(c, body.cli_only, who.actor)
        )
        mode = tool_listing_mode(c) if body.mode is None else set_tool_listing_mode(c, body.mode, who.actor)
        return {"mode": mode, "cli_only": cli}

    return deps.mutate(request, body, work, check=lambda c: admin(auth.fresh_identity(c, who)))


def record_call(app, request, message, reply, seconds):
    """One `mcp.call` event per tool call: which tool, whose, how long on the server and how big the
    answer was (timing and stats let a connected assistant keep improving). The
    arguments and the answer are never stored, only their sizes. A failure to record never fails the
    call."""
    from . import hubdb as H

    with contextlib.suppress(Exception):
        who = getattr(request.state, "identity", None)
        if not who:
            return
        params = message.get("params") or {}
        result = reply.get("result") or {}
        error = reply.get("error") or (
            result.get("isError") and (result.get("content") or [{}])[0].get("text", "")[:200]
        )
        detail = {
            "tool": str(params.get("name") or "")[:80],
            "ms": round(seconds * 1000),
            "bytes": len(json.dumps(result)),
            "args_bytes": len(json.dumps(params.get("arguments") or {})),
            "via": getattr(who, "token_label", "") or getattr(who, "agent", "") or "",
            "error": bool(error),
            "error_text": str(error)[:200] if error else "",
        }
        with app.state.store.transaction() as c:
            H.event(c, who.actor, "mcp.call", detail["tool"], detail)


def local_tool_header(request):
    """(tool, door) from `X-Tico-Tool` (`<door>:<name>`), or None when absent, invalid, or on `/api/v2/mcp`."""
    if request.url.path.rstrip("/") == PATH:
        return None
    value = request.headers.get(TOOL_HEADER)
    if not value or len(value) > LOCAL_TOOL_HEADER_MAX_LEN:
        return None
    door, sep, name = value.partition(":")
    if not sep or door not in TOOL_DOORS or len(name) > LOCAL_TOOL_MAX_LEN or name not in hubtools.BY_NAME:
        return None
    return name, door


def record_local_call(store, who, tool, door):
    """One `mcp.call` usage-count event for a tool run through the local MCP server or CLI (`X-Tico-Tool`).

    Holds the writer only for the single event insert; a failure never fails the request.
    """
    from . import hubdb as H

    try:
        detail = {
            "tool": tool,
            "door": door,
            "via": getattr(who, "token_label", "") or getattr(who, "agent", "") or getattr(who, "via", "") or "",
        }
        with store.transaction() as c:
            H.event(c, who.actor, "mcp.call", tool, detail)
    except Exception:  # noqa: BLE001 - recording must never fail the request
        logging.getLogger("tico.mcp").debug("local mcp.call record failed", exc_info=True)


class LocalCallRecorder:
    """Single-thread recorder for `X-Tico-Tool` usage counts, owned by the app's lifespan.

    Submits straight to its own one-thread executor (no shared pool, no asyncio task, no request context)
    and drops new records when `max_queued` are already waiting.
    """

    def __init__(self, max_queued=LOCAL_RECORD_MAX_QUEUED):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tico-mcp-record")
        self.max_queued = max_queued
        self._lock = threading.Lock()
        self._queued = 0
        self._closed = False

    def submit(self, store, who, tool, door):
        with self._lock:
            if self._closed or self._queued >= self.max_queued:
                return None
            self._queued += 1

        def run():
            with self._lock:
                self._queued -= 1
            record_local_call(store, who, tool, door)

        try:
            return self.executor.submit(run)
        except RuntimeError:
            with self._lock:
                self._queued -= 1
            return None

    def close(self):
        with self._lock:
            self._closed = True

    def stop(self):
        self.close()
        self.executor.shutdown(wait=True, cancel_futures=True)


def start_local_recorder(app):
    recorder = LocalCallRecorder()
    app.state.local_tool_recorder = recorder
    return recorder


def close_local_recorder(app, recorder):
    if getattr(app.state, "local_tool_recorder", None) is recorder:
        app.state.local_tool_recorder = None
    recorder.close()


GENERAL = "general"  # the pipeline a task goes to when none is named (backend/pipeline_settings.py PRESETS)


def task_dry_run(c, auth, who, body):
    """The checks `task_create` would refuse on, without writing or counting a refusal."""
    from . import hubdb as H

    from . import pipeline_settings

    problems = []
    if getattr(body, "primary_link", None):
        # Its form only: the create alone reads from a provider to match the entity.
        from . import item_sources as IS

        try:
            item, _ = IS.primary_of(c, body.primary_link)
            if getattr(body, "primary_status", None) and item[0] != "jira":
                problems.append("primary_status is for a Jira primary link")
        except ValueError as error:
            problems.append(str(error))
    if getattr(body, "entity", None):
        # The Contacts entity, resolved as the create does (its effective reader, one visible match).
        from . import page_links
        from .entities import store as ES

        reader = page_links.entity_reader(c, auth, who)
        if reader is None or len(ES.get(c, reader, body.entity)) != 1:
            problems.append(f"No one entity {body.entity} that you can see; name it by id")
    title, text = str(body.title or "").strip(), str(body.body or "")
    routed = bool(getattr(body, "route", False))  # Tico picks the person (backend/routing.py), as the create does
    routed_to = None
    from . import routing

    found = None
    if routed and getattr(body, "primary_link", None):
        # A readable task already holding the item comes back, as the create answers (found), with nothing routed.
        from . import item_sources as IS

        try:
            held_by = IS.lookup(c, body.primary_link)[1]
        except ValueError:
            held_by = None
        if held_by:
            try:
                auth.task(c, who, held_by)
                found = held_by
            except Problem:
                pass
    if found:
        return {"ok": not problems, "found": True, "task": found, "problems": problems}
    if routed:
        probe = H.CLOSE_PROBE.set(True)  # an unknown entity or parent is a problem here, not a recorded refusal
        try:
            from . import page_links
            from .entities import store as ES

            parent_ref = getattr(body, "parent", None)
            parent_id = auth.resolve_task(c, who, parent_ref) if parent_ref else None
            if parent_id:
                auth.task(c, who, parent_id)  # an unreadable parent is its 404, as the create says
            reader = page_links.entity_reader(c, auth, who)
            entity = getattr(body, "entity", None)
            entity_id = ""
            if entity:
                if reader is None:
                    raise Problem("not_found", "Entity not found", 404)
                entity_id = str(ES.target(c, reader, entity))
            actual_bot = who.task_actor or (who.actor if who.role == "bot" else "")
            routed_to = routing.person_for_create(
                c, who, body, parent_id, actual_bot, entity_id, auth.task_sql(c, auth.run_viewer(c, who))
            )
        except (Problem, H.Refused) as refused:
            if refused.detail not in problems:
                problems.append(refused.detail)
        finally:
            H.CLOSE_PROBE.reset(probe)
    pipeline_id = getattr(body, "pipeline", None) or ((routing.support_id(c) or "support") if routed else GENERAL)
    pipeline = pipeline_settings.read(c, pipeline_id)
    general = pipeline_id == GENERAL  # the lints shape asks in General, not another pipeline's tasks
    # The task that files it (`parent`); other relations are notes and never a parent.
    named_parent = getattr(body, "parent", None)
    related_refs = [r.task for r in getattr(body, "relations", None) or [] if r.kind != "parent"]
    # No owner: the pipeline's first stage must pick one, and the filer stands in for the rest of the checks, as the
    # create does (app.task_create).
    unassigned = not body.owner and not routed
    if unassigned:
        from . import stage_pick

        refused = stage_pick.no_owner_refusal(c, pipeline_id)
        if refused:
            problems.append(refused)
    if routed and not routed_to:
        return {"ok": False, "problems": problems}
    target = routed_to or (who.actor if unassigned else H.resolve_actor(c, body.owner))
    if target and H.is_bot(target) and not auth.bot_access(c, who, H.actor_id(target))["see"]:
        target = None  # a bot the caller cannot see is not one they can name
    if not target or target == H.TICO_ACTOR:
        problems.append(f"{body.owner} is not a bot or a person on the roster")
    else:
        from . import reach

        try:
            parent = auth.resolve_task(c, who, named_parent) if named_parent else None
        except Problem:  # an unknown parent is the create's own refusal, not reach's
            parent = None
        parent_id = parent
        try:
            reach.check(c, who, target, "task", task_id=parent)
        except reach.Refused as exc:
            problems.append(exc.detail)
        if H.is_bot(target):
            state = (H.bot(c, H.actor_id(target)) or {}).get("state")
            if state in H.INACTIVE_STATES:
                problems.append(H.target_inactive(c, H.actor_id(target), state, who))
            elif state != "active":
                problems.append(f"{H.actor_name(c, target)} is {state}, not active")
            if not auth.bot_access(c, who, H.actor_id(target))["write"]:
                problems.append(
                    f"you can see {H.actor_name(c, target)} but may not give it work; "
                    "ask the person who runs it for Write access"
                )
        if not title:
            problems.append("give it a title that says what you are asking for")
        elif H.is_bot(who.actor) and H.is_human(target) and general:
            # the ask that opens a person's task carries nothing only the bot can read (paths, ids, hashes)
            problems += list(filter(None, [H.plain_ask_refusal(H.person_ask_of_body(text, title))]))
        from . import task_privacy

        dup = (
            None
            if unassigned or getattr(body, "primary_link", None)  # the item, not the title, makes it one task
            else H._one(
                c,
                "SELECT id FROM tasks WHERE requester_id=? AND owner_id=? AND title=? AND status='open'",
                (who.actor, target, title),
            )
        )
        if dup and task_privacy.principals_read(
            c, task_privacy.actor(who), H.task(c, dup["id"])
        ):  # as the request reads
            problems.append(f"{dup['id']} already asks {H.actor_name(c, target)} for this")
        try:
            # The create's own refusals of a parent it cannot read or a relation it cannot name.
            if named_parent:
                auth.task(c, who, auth.resolve_task(c, who, named_parent))
            for ref in related_refs:
                auth.resolve_task(c, who, ref)
        except Problem as exc:
            problems.append(exc.detail)
        if body.readers:
            # The create's reader refusals (hubdb.new_readers, task_privacy.require_readers), none of them counted.
            from . import task_privacy as privacy

            probe = H.CLOSE_PROBE.set(True)
            try:
                parties = {"owner_id": target, "requester_id": who.actor, "readers": None}
                privacy.require_readers(
                    c, who, None, H.new_readers(c, who.actor, parties, body.readers), parent_id, owner=target
                )
            except (Problem, H.Refused) as exc:
                problems.append(exc.detail)
            finally:
                H.CLOSE_PROBE.reset(probe)
    if body.roles:
        from . import task_roles as TRo

        try:
            for people in (TRo.clean(body.roles) or {}).values():
                problems += [f"{p} is not a bot or a person on the roster" for p in people if not H.resolve_actor(c, p)]
        except ValueError as exc:
            problems.append(str(exc))
    if (not pipeline or pipeline.get("retired_at")) and not (routed and not getattr(body, "pipeline", None)):
        problems.append(f"No pipeline {pipeline_id}")  # routed work's Support pipeline is made by the create
    told = _private_readers_preview(c, auth, who, body, target, pipeline_id) if pipeline and target else None
    return {
        "ok": not problems,
        "owner": None if unassigned else target,
        "problems": problems,
        **({"private_readers": told} if told else {}),
    }


def _private_readers_preview(c, auth, who, body, target, pipeline_id):
    """What the create would tell its filer about who else reads the task (backend/private_readers.py), or None when it
    would not be private or nobody else reads it. A parent the caller cannot read counts as none."""
    from . import hubdb as H, private_readers as PR

    parent = None
    if getattr(body, "parent", None):
        try:
            parent = H.task(c, auth.resolve_task(c, who, body.parent))
        except Problem:
            parent = None
    if not PR.will_be_private(c, who.actor, target, body.private, parent, pipeline_id):
        return None
    named = [H.resolve_actor(c, r) or r for r in body.readers or []]
    found = PR.readers(c, pipeline_id, [who.actor, *named])
    return found["line"] if found else None
