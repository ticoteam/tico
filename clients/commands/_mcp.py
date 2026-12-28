"""MCP over the table: BY_NAME, the JSON-RPC `Protocol` and the error shapes both clients print.

Moved from clients/hubtools.py; clients/commands/__init__.py says how the table is put together."""

import contextlib
import json
import re
from clients.tico import APIError, tool_mark

from clients.commands._registry import INSTRUCTIONS, PROTOCOL_VERSIONS, SERVER_INFO, TOOLS, release_version
from clients.commands._requester import kind_of
from clients.commands._access import MODULE_TOOLS, listing, module_of, offered_to
from clients.commands._find import find_operations
from clients.commands.admin import api_call


BY_NAME = {t["name"]: t for t in TOOLS}
_TOOL_FORM_KEYS = frozenset({"tool", "arguments"})
_ROUTE_FORM_KEYS = frozenset({"method", "path", "body", "query", "on_behalf_of"})
_NO_RECURSE = frozenset({"tico_call", "tico_find"})


# What a task engine refusal carries beside its rule and detail (docs/dev/pipelines-v3-cutover.md, HTTP): what is
# missing and the commands allowed next, or the version the task has now. A bot reads them to act instead of retrying.
REFUSAL_FIELDS = ("missing", "next", "version")
# Who saved the version a refused doc write did not read (clients/commands/content.py docs_write).
CONFLICT_FIELDS = ("updated_by_name", "updated_at")


def error_payload(exc):
    """The shape the `tico` CLI prints for an API refusal or failure, so both clients read alike."""
    extra = getattr(exc, "extra", None) or {}
    return {
        "error": getattr(exc, "code", type(exc).__name__),
        "detail": getattr(exc, "detail", str(exc)),
        "retryable": bool(getattr(exc, "retryable", False)),
        "operation_id": getattr(exc, "operation_id", None),
        **{k: extra[k] for k in REFUSAL_FIELDS + CONFLICT_FIELDS if extra.get(k) not in (None, [])},
    }


def refusal_text(payload, task_id=None):
    """A refusal as a bot reads it in a terminal: the one line, what is missing, and the commands allowed next."""
    lines = [str(payload.get("detail") or payload.get("error") or "Refused")]
    if payload.get("missing"):
        lines += ["Missing:", *(f"  {m}" for m in payload["missing"])]
    if payload.get("next"):
        lines += ["You can:", *(f"  {n}" for n in payload["next"])]
    if payload.get("error") == "task_changed" and payload.get("version") is not None:
        task = task_id or "<id>"
        lines.append(f"It is version {payload['version']} now: run `tico task show {task}` and decide again.")
    return "\n".join(lines)


def _kinds(schema):
    kind = schema.get("type")
    return [kind] if isinstance(kind, str) else kind or []


def as_json_integers(value, schema):
    """`value` with each integral float that `schema` types as an integer sent as an int: JSON Schema counts 1.0 as an
    integer, and the server's strict integer fields refuse a float."""
    if (
        isinstance(value, float)
        and value.is_integer()
        and "integer" in (kinds := _kinds(schema))
        and "number" not in kinds
    ):
        return int(value)
    if isinstance(value, dict):
        props, extra = schema.get("properties", {}), schema.get("additionalProperties", {})
        return {
            k: as_json_integers(v, props.get(k, extra if isinstance(extra, dict) else {})) for k, v in value.items()
        }
    if isinstance(value, list):
        return [as_json_integers(item, schema.get("items", {})) for item in value]
    return value


def as_lists_and_objects(args, schema):
    """`args` with a list or an object that arrived as text read as what its argument is: assistants often send one as
    JSON text, or a lone word where a list of words goes. Text that is neither is left for `argument_error` to refuse."""
    out = dict(args)
    for key, prop in schema.get("properties", {}).items():
        value, kinds = args.get(key), _kinds(prop)
        if not isinstance(value, str) or not value.strip() or "string" in kinds:
            continue
        try:
            read = json.loads(value)
        except (ValueError, RecursionError):
            read = value
        if (isinstance(read, dict) and "object" in kinds) or (isinstance(read, list) and "array" in kinds):
            out[key] = read
        elif "array" in kinds and "string" in _kinds(prop.get("items", {})):
            out[key] = [value]
    return out


def json_equal(a, b):
    """JSON's equality, which Python's == is not: true is not 1, and 1.0 is 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(json_equal, a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def argument_error(value, schema, path="arguments"):
    """The first way `value` breaks `schema`, read as JSON Schema 2020-12 (MCP's dialect when a schema names none),
    or None. Standard library only, as clients/ is; a test holds it to jsonschema on every schema Tico ships."""
    types = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "null": type(None),
    }
    kinds = _kinds(schema)

    def is_kind(k):  # JSON Schema's numbers: a bool is neither, and 1.0 is an integer
        if isinstance(value, bool):
            return k == "boolean"
        return isinstance(value, types[k]) or k == "integer" and isinstance(value, float) and value.is_integer()

    if "anyOf" in schema:  # the value fits at least one (contracts/screen-actions.json: a string or null)
        misses = [argument_error(value, sub, path) for sub in schema["anyOf"]]
        if misses and all(misses):
            return misses[0]
    if kinds and not any(is_kind(k) for k in kinds):
        return f"{path}: expected {' or '.join(kinds)}"
    if "enum" in schema and not any(json_equal(value, option) for option in schema["enum"]):
        return f"{path}: use one of {', '.join(str(v) for v in schema['enum'])}"
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                return f"{path}.{key}: required"
        for key, item in value.items():
            if key not in props and schema.get("additionalProperties") is False:
                return f"{path}.{key}: unknown argument"
            sub = props.get(key, schema.get("additionalProperties", {}))
            if isinstance(sub, dict) and (error := argument_error(item, sub, f"{path}.{key}")):
                return error
    if isinstance(value, list):
        for key, cmp in (("minItems", lambda n: len(value) < n), ("maxItems", lambda n: len(value) > n)):
            if key in schema and cmp(schema[key]):
                return f"{path}: {key} is {schema[key]}"
        for index, item in enumerate(value):
            if error := argument_error(item, schema.get("items", {}), f"{path}[{index}]"):
                return error
    if isinstance(value, str):
        for key, cmp in (("minLength", lambda n: len(value) < n), ("maxLength", lambda n: len(value) > n)):
            if key in schema and cmp(schema[key]):
                return f"{path}: {key} is {schema[key]}"
        if schema.get("pattern") and not re.search(schema["pattern"], value):
            return f"{path}: expected pattern {schema['pattern']}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, cmp in (("minimum", lambda n: value < n), ("maximum", lambda n: value > n)):
            if key in schema and cmp(schema[key]):
                return f"{path}: {key} is {schema[key]}"
    return None


class Protocol:
    """The MCP JSON-RPC surface over the tool table, transport-agnostic.

    `handle(message) -> response | None` for one JSON-RPC message (None for a notification).
    `api_error` is the exception type the `api` raises for an HTTP-level refusal; anything else
    is a bug and surfaces as a JSON-RPC error.
    """

    def __init__(self, api, api_error=Exception, local=False, kind=None, off=None, packs=None):
        self.api, self.api_error, self.local = api, api_error, local
        self._kind, self._me, self._off = kind, None, off
        self._packs = tuple(packs) if packs is not None else None
        self._packs_loaded = packs is not None or kind is not None

    def off(self):
        """The optional modules this company runs off (MODULE_TOOLS): given by the server that binds this protocol to
        its running app, else read afresh from `GET /config` (`features.<module>` is false only where it is off) at each
        ask, so a session left open across a restart that turns a module off or on lists what the company runs now.
        None are off when it cannot be read; the server still refuses every call to a module that is off."""
        if self._off is not None:
            return self._off
        try:
            features = (self.api.get("config") or {}).get("features") or {}
        except (self.api_error, APIError, OSError, ValueError):
            features = {}
        return frozenset(m for m in MODULE_TOOLS if isinstance(features, dict) and features.get(m) is False)

    def me(self):
        """`GET /me`, cached once read; {} when it cannot be read (retried next time)."""
        if self._me is None:
            try:
                data = self.api.get("me")
            except Exception:
                return {}
            if isinstance(data, dict) and data:
                self._me = data
            else:
                return {}
        return self._me

    def kind(self):
        """Who is calling: given by the server that binds this protocol, else read from `GET /me` until known.
        None (offer everything) when it cannot be told; the server still decides every call."""
        if self._kind is None:
            resolved = kind_of(self.me())
            if resolved:
                self._kind = resolved
            return resolved or None
        return self._kind or None

    def packs(self):
        """Tool packs for this caller (`GET /me` `tool_packs`), or None for the full listing.
        Cached once `/me` succeeds so a session's list stays fixed; not cached on `/me` failure."""
        if not self._packs_loaded:
            data = self.me()
            if not data:
                return None
            raw = data.get("tool_packs")
            self._packs = tuple(raw) if isinstance(raw, list) and all(isinstance(p, str) for p in raw) else None
            self._packs_loaded = True
        return self._packs

    def handle(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._error(None, -32600, "Invalid Request")
        rid, method, params = message.get("id"), message.get("method"), message.get("params", {})
        if method is None:
            return None  # a response to us; we send no requests
        if rid is None:  # a notification
            return None
        if not isinstance(params, dict):
            return self._error(rid, -32602, "params must be an object")
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return self._result(
                rid,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {**SERVER_INFO, "version": release_version()},
                    "instructions": INSTRUCTIONS,
                },
            )
        if method == "ping":
            return self._result(rid, {})
        if method == "tools/list":
            kind = self.kind()
            packs = self.packs()
            if kind is None and self._me is not None:
                kind = self.kind()
            return self._result(rid, {"tools": listing(self.local, kind, self.off(), packs=packs)})
        if method == "tools/call":
            return self._call(rid, params)
        return self._error(rid, -32601, f"Method not found: {method}")

    def _call(self, rid, params):
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str):
            return self._error(rid, -32602, "name must be a string")
        return self._call_tool(rid, name, args)

    def _call_tool(self, rid, name, args):
        entry = BY_NAME.get(name)
        if entry and entry.get("local") and not self.local:
            return self._tool_error(
                rid,
                {
                    "error": "local_only",
                    "detail": f"{name} runs on the Computer holding the bot repository. Run it there, or ask Agent Ops.",
                    "retryable": False,
                },
            )
        if not entry:
            return self._error(rid, -32602, f"Unknown tool: {name}")
        module = module_of(entry)
        module_off = {
            "error": "module_off",
            "detail": f"{(module or '').title()} is off for this company",
            "retryable": False,
        }
        if module is not None and self._off is not None and module in self._off:  # the server knows its own mode
            return self._tool_error(rid, module_off)
        if not isinstance(args, dict):
            return self._error(rid, -32602, "arguments must be an object")
        kind = self.kind()
        if kind and kind not in offered_to(entry):
            return self._tool_error(
                rid, {"error": "forbidden", "detail": f"{name} is not available to you", "retryable": False}
            )
        if kind is None and name in _NO_RECURSE:
            return self._tool_error(
                rid,
                {
                    "error": "unavailable",
                    "detail": f"Could not verify caller identity for {name}; retry in a moment",
                    "retryable": True,
                },
            )
        properties = entry["inputSchema"].get("properties", {})
        args = as_lists_and_objects(args, entry["inputSchema"])
        unknown = [k for k in args if k not in properties]
        missing = [
            k
            for k in entry["inputSchema"].get("required", [])
            if k not in args
            or (args[k] is None and "null" not in _kinds(properties.get(k, {})))
            or (args[k] == "" and properties.get(k, {}).get("minLength") != 0)
        ]
        if missing:
            detail = f"{name} needs {_described(missing, properties)}"
            if unknown:  # `query` sent for `q`: say both, or the next call only drops the wrong name
                detail += f". It has no {', '.join(unknown)}"
            return self._tool_error(rid, {"error": "usage", "detail": detail, "retryable": False})
        if error := argument_error(args, entry["inputSchema"]):
            if unknown:
                error = f"{name} has no {', '.join(unknown)}. It takes {', '.join(properties) or 'no arguments'}"
            return self._tool_error(rid, {"error": "validation", "detail": error, "retryable": False})
        args = as_json_integers(args, entry["inputSchema"])
        if name == "tico_call":
            return self._call_generic(rid, entry, args)
        if name == "tico_find":
            return self._invoke(
                rid,
                name,
                lambda api, a: find_operations(
                    api, a, local=self.local, kind=kind, off=self.off(), api_error=self.api_error
                ),
                args,
                None,
                None,
            )
        return self._invoke(rid, name, entry["fn"], args, module, module_off)

    def _call_generic(self, rid, entry, args):
        """Dispatch `tico_call`: tool form reuses `_call_tool` verbatim; route form runs `api_call`."""
        has_tool = bool(_TOOL_FORM_KEYS & args.keys())
        has_route = bool(_ROUTE_FORM_KEYS & args.keys())
        if has_tool and has_route:
            return self._tool_error(
                rid,
                {
                    "error": "usage",
                    "detail": "Use either the tool form (tool, arguments) or the route form (method, path), not both",
                    "retryable": False,
                },
            )
        if not has_tool and not has_route:
            return self._tool_error(
                rid,
                {
                    "error": "usage",
                    "detail": "Give either tool (with optional arguments) or method and path",
                    "retryable": False,
                },
            )
        properties = entry["inputSchema"].get("properties", {})
        if has_tool:
            target = str(args.get("tool") or "").strip()
            if not target:
                return self._tool_error(
                    rid,
                    {
                        "error": "usage",
                        "detail": f"tico_call needs {_described(['tool'], properties)}",
                        "retryable": False,
                    },
                )
            if target in _NO_RECURSE:
                return self._tool_error(
                    rid, {"error": "usage", "detail": f"tico_call cannot call {target}", "retryable": False}
                )
            target_args = args.get("arguments")
            target_args = {} if target_args is None else target_args
            target_entry = BY_NAME.get(target)
            if (
                args.get("operation_id") is not None
                and target_entry is not None
                and "operation_id" in target_entry["inputSchema"].get("properties", {})
                and "operation_id" not in target_args
            ):
                target_args = {**target_args, "operation_id": args["operation_id"]}
            return self._call_tool(rid, target, target_args)
        missing = [k for k in ("method", "path") if not str(args.get(k) or "").strip()]
        if missing:
            return self._tool_error(
                rid,
                {
                    "error": "usage",
                    "detail": f"tico_call route form needs {_described(missing, properties)}",
                    "retryable": False,
                },
            )
        return self._invoke(rid, "tico_call", api_call, args, None, None)

    def _invoke(self, rid, name, fn, args, module, module_off):
        mark = tool_mark(self.api, name, "local") if self.local else contextlib.nullcontext()
        try:
            with mark:
                result = fn(self.api, args)
        except ValueError as exc:
            return self._tool_error(rid, {"error": "usage", "detail": str(exc), "retryable": False})
        except (self.api_error, APIError) as exc:  # a refusal the tool itself raises reads like the API's
            if module is not None and getattr(exc, "status", 0) == 404 and module in self.off():
                return self._tool_error(rid, module_off)  # its routes are not mounted: asked only after the refusal
            return self._tool_error(rid, error_payload(exc))
        return self._result(
            rid,
            {
                "content": [{"type": "text", "text": json.dumps(result, default=str)}],
                "structuredContent": result if isinstance(result, dict) else {"result": result},
                "isError": False,
            },
        )

    @staticmethod
    def _result(rid, result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    @staticmethod
    def _error(rid, code, message):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    @staticmethod
    def _tool_error(rid, payload):
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "structuredContent": payload,
                "isError": True,
            },
        }


def _described(names, properties):
    """`key (The finding's key: ...)`: each missing argument with its schema description, so the refusal says what to
    give and where it is, not only its name."""
    return ", ".join(f"{k} ({d})" if (d := properties.get(k, {}).get("description")) else k for k in names)
