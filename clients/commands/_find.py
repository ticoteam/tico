"""Keyword search over callable Tico tools and stable OpenAPI v2 routes (`tico_find`)."""

import re
import threading
from clients.tico import APIError

from clients.commands._access import MODULE_TOOLS, UNLISTED, may_call_route, module_of, offered_to
from clients.commands._registry import TOOLS
from clients.commands._requester import kind_of

DEFAULT_LIMIT = 5
MAX_LIMIT = 20
_DESC_CAP = 200
_PARAM_DESC_CAP = 80
_SKIP_TOOLS = frozenset({"tico_call", "tico_find"})
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "of",
        "for",
        "in",
        "on",
        "with",
        "by",
        "and",
        "or",
        "is",
        "are",
        "it",
        "my",
        "this",
        "that",
        "from",
        "into",
    }
)
_WORD_RE = re.compile(r"[a-z0-9]+")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")

_CACHE_LOCK = threading.Lock()
_OPENAPI_CACHE = {}


def forget_openapi_cache():
    """Clear the process OpenAPI cache (for tests)."""
    with _CACHE_LOCK:
        _OPENAPI_CACHE.clear()


def _tokens(text):
    expanded = _CAMEL_RE.sub(r"\1 \2", str(text or ""))
    return _WORD_RE.findall(expanded.lower())


def _query_tokens(query):
    raw = _tokens(query)
    filtered = [t for t in raw if t not in _STOP_WORDS]
    return list(dict.fromkeys(filtered or raw))


def _score(query_lower, qtokens, name_tokens, desc_tokens, exact_targets):
    if not qtokens:
        return 0
    score = 100 if any(query_lower == target for target in exact_targets) else 0
    name_set = set(name_tokens)
    desc_set = set(desc_tokens)
    matched = 0
    for q in qtokens:
        hit = False
        if q in name_set:
            score += 10
            hit = True
        elif len(q) >= 3 and any(t.startswith(q) or (len(t) >= 3 and q.startswith(t)) for t in name_set):
            score += 6
            hit = True
        if q in desc_set:
            score += 3
            hit = True
        elif len(q) >= 3 and any(t.startswith(q) for t in desc_set):
            score += 1
            hit = True
        if hit:
            matched += 1
    if matched == len(qtokens):
        score += 8
    return score


def _trim(text, cap):
    value = str(text or "")
    return value if len(value) <= cap else value[: cap - 3].rstrip() + "..."


def _compact_schema(schema):
    """Drop `additionalProperties: false` and cap verbose field descriptions to keep search answers small."""
    if isinstance(schema, dict):
        out = {}
        for k, v in schema.items():
            if k == "additionalProperties" and v is False:
                continue
            out[k] = _trim(v, _PARAM_DESC_CAP) if k == "description" and isinstance(v, str) else _compact_schema(v)
        return out
    if isinstance(schema, list):
        return [_compact_schema(v) for v in schema]
    return schema


def _cache_key(api):
    if hasattr(api, "app"):
        return ("app", id(api.app))
    url = getattr(api, "url", None)
    if isinstance(url, str) and url:
        return ("url", url)
    return ("api", id(api))


def _openapi_operations(api, api_error):
    """Stable contract operations from `GET /api/v2/openapi.json`, cached once per server/client for the process."""
    key = _cache_key(api)
    with _CACHE_LOCK:
        cached = _OPENAPI_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        doc = api.get("openapi.json")
    except (api_error, APIError, OSError, ValueError):
        return ()
    paths = doc.get("paths") if isinstance(doc, dict) else None
    if not isinstance(paths, dict):
        return ()
    ops = []
    for path, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            upper = str(method).upper()
            if upper not in _HTTP_METHODS or not isinstance(op, dict):
                continue
            params = [
                {
                    "name": p["name"],
                    "in": p["in"],
                    **({"required": True} if p.get("required") else {}),
                    **({"description": _trim(p["description"], _PARAM_DESC_CAP)} if p.get("description") else {}),
                }
                for p in (op.get("parameters") or [])
                if isinstance(p, dict) and p.get("in") in ("path", "query") and p.get("name")
            ]
            ops.append(
                {
                    "method": upper,
                    "path": path,
                    "summary": str(op.get("summary") or ""),
                    "operation_id": str(op.get("operationId") or ""),
                    "tags": tuple(str(t).lower() for t in (op.get("tags") or []) if isinstance(t, str)),
                    "parameters": params,
                }
            )
    frozen = tuple(ops)
    with _CACHE_LOCK:
        _OPENAPI_CACHE[key] = frozen
    return frozen


def _resolve_off(api, api_error):
    try:
        features = (api.get("config") or {}).get("features") or {}
    except (api_error, APIError, OSError, ValueError):
        features = {}
    return frozenset(m for m in MODULE_TOOLS if isinstance(features, dict) and features.get(m) is False)


def _resolve_kind(api, api_error):
    try:
        return kind_of(api.get("me") or {}) or None
    except (api_error, APIError, OSError, ValueError):
        return None


def find_operations(api, args, *, local=True, kind=None, off=None, api_error=APIError, resolve_context=False):
    """Best matching callable tools and (for callers with route access) v2 contract operations."""
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("Give a query describing what you want to do")
    limit = args.get("limit")
    if limit is None:
        limit = DEFAULT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}")
    if resolve_context:
        if kind is None:
            kind = _resolve_kind(api, api_error)
        if off is None:
            off = _resolve_off(api, api_error)
    else:
        off = off or frozenset()

    query_lower = query.lower()
    qtokens = _query_tokens(query)
    ranked = []

    for entry in TOOLS:
        name = entry["name"]
        if name in UNLISTED or name in _SKIP_TOOLS:
            continue
        if module_of(entry) in off:
            continue
        if not local and entry.get("local"):
            continue
        if kind is not None and kind not in offered_to(entry):
            continue
        short = name.removeprefix("tico_").replace("_", " ")
        name_tokens = _tokens(short)
        desc_tokens = _tokens(entry["description"])
        score = _score(query_lower, qtokens, name_tokens, desc_tokens, (name.lower(), short.lower()))
        if score > 0:
            ranked.append(
                (
                    -score,
                    0,
                    name,
                    {
                        "name": name,
                        "description": _trim(entry["description"], _DESC_CAP),
                        "inputSchema": _compact_schema(entry["inputSchema"]),
                    },
                )
            )

    if may_call_route(kind):
        for op in _openapi_operations(api, api_error):
            if off and any(tag in off for tag in op["tags"]):
                continue
            rel = op["path"].removeprefix("/api/v2/")
            name_tokens = _tokens(rel) + _tokens(op["operation_id"]) + [op["method"].lower()]
            desc_tokens = _tokens(op["summary"]) + list(op["tags"])
            exact = (op["path"].lower(), rel.lower(), f"{op['method'].lower()} {op['path'].lower()}")
            score = _score(query_lower, qtokens, name_tokens, desc_tokens, exact)
            if score > 0:
                ranked.append(
                    (
                        -score,
                        1,
                        f"{op['path']} {op['method']}",
                        {
                            "method": op["method"],
                            "path": op["path"],
                            "summary": _trim(op["summary"], _DESC_CAP),
                            "parameters": op["parameters"],
                        },
                    )
                )

    ranked.sort(key=lambda row: (row[0], row[1], row[2]))
    chosen = ranked[:limit]
    return {
        "tools": [item for _s, is_route, _k, item in chosen if is_route == 0],
        "routes": [item for _s, is_route, _k, item in chosen if is_route == 1],
    }
