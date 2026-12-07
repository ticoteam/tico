"""Keyword search over callable Tico tools and stable OpenAPI v2 routes (`tico_find`)."""

import ast
import inspect
import re
import threading
from clients.tico import APIError

from clients.commands._access import MODULE_TOOLS, UNLISTED, module_of, offered_to
from clients.commands._registry import TOOLS
from clients.commands._requester import REQUESTER, kind_of

DEFAULT_LIMIT = 5
MAX_LIMIT = 20
_SKIP_TOOLS = frozenset({"tico_call", "tico_find"})
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_API_RECEIVERS = frozenset({"api", "person", "who", "client", "hub"})
_DELEGATE_HELPERS = frozenset({"_as_person", "_asked"})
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
_PARAM_RE = re.compile(r"\{[^}]+\}")

_CACHE_LOCK = threading.Lock()
_OPENAPI_CACHE = {}
_COVERED_ROUTES = None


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
    chosen = filtered or raw
    return list(dict.fromkeys(chosen))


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


def _is_api_receiver(node):
    if isinstance(node, ast.Name):
        return node.id in _API_RECEIVERS
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id in _DELEGATE_HELPERS
    return False


def _path_expr(node, env):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    if isinstance(node, ast.JoinedStr):
        return "".join(_path_expr(v, env) if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _path_expr(node.left, env) + _path_expr(node.right, env)
    return "{}"


def _norm_path(raw):
    path = raw.lstrip("/").split("?", 1)[0]
    if path.startswith("api/v2/"):
        path = path[len("api/v2/") :]
    path = _PARAM_RE.sub("{}", path)
    path = re.sub(r"/+", "/", path).rstrip("/")
    return "/api/v2/" + path if path and path != "{}" else ""


def _covered_routes():
    """(METHOD, normalized_path) pairs already called directly by a registered tool."""
    global _COVERED_ROUTES
    with _CACHE_LOCK:
        if _COVERED_ROUTES is not None:
            return _COVERED_ROUTES
    covered = set()
    for entry in TOOLS:
        try:
            tree = ast.parse(inspect.getsource(entry["fn"]))
        except (OSError, TypeError, SyntaxError):
            continue
        env = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                rendered = _path_expr(node.value, env)
                if rendered and rendered != "{}":
                    env[node.targets[0].id] = rendered
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if not _is_api_receiver(node.func.value):
                continue
            attr = node.func.attr
            if attr in ("get", "post", "patch", "put", "delete") and node.args:
                if path := _norm_path(_path_expr(node.args[0], env)):
                    covered.add((attr.upper(), path))
            elif attr == "call" and len(node.args) >= 2:
                method = node.args[0]
                if isinstance(method, ast.Constant) and isinstance(method.value, str):
                    if path := _norm_path(_path_expr(node.args[1], env)):
                        covered.add((method.value.upper(), path))
    frozen = frozenset(covered)
    with _CACHE_LOCK:
        _COVERED_ROUTES = frozen
    return frozen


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
        norm = _PARAM_RE.sub("{}", path)
        for method, op in methods.items():
            upper = str(method).upper()
            if upper not in _HTTP_METHODS or not isinstance(op, dict):
                continue
            params = [
                {
                    "name": p["name"],
                    "in": p["in"],
                    **({"required": True} if p.get("required") else {}),
                    **({"description": p["description"]} if p.get("description") else {}),
                }
                for p in (op.get("parameters") or [])
                if isinstance(p, dict) and p.get("in") in ("path", "query") and p.get("name")
            ]
            ops.append(
                {
                    "method": upper,
                    "path": path,
                    "norm_path": norm,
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
    """Best matching callable tools and (for callers with route access) tool-less v2 contract operations."""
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
    if kind is not None and kind not in REQUESTER and kind not in ("bot", "agent"):
        raise APIError("forbidden", "tico_find is not available to you", status=403)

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
                        "description": entry["description"],
                        "inputSchema": entry["inputSchema"],
                    },
                )
            )

    if kind is None or kind in REQUESTER:
        covered = _covered_routes()
        for op in _openapi_operations(api, api_error):
            if (op["method"], op["norm_path"]) in covered:
                continue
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
                            "summary": op["summary"],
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
