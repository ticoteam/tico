"""Helpers that other tests share, moved out of test_openapi_v2.py so they import no test file."""

import copy

from fastapi.routing import APIRoute

from backend.tests.helpers.api import headers

_SERVED = {}


def served(client, signed):
    """GET /api/v2/openapi.json, signed in with the headers `signed`. Building the document takes about a second on each
    new app and follows from its routes alone, so an app with the same routes as one read before gets that answer."""
    key = frozenset(
        (r.path, frozenset(r.methods), r.endpoint.__module__, r.endpoint.__qualname__)
        for r in client.app.routes
        if isinstance(r, APIRoute)
    )
    if key not in _SERVED:
        response = client.get("/api/v2/openapi.json", headers=signed)
        assert response.status_code == 200, response.text
        _SERVED[key] = response.json()
    return copy.deepcopy(_SERVED[key])


def conforms(value, schema, root, where="$"):
    """The subset of JSON Schema the contract uses: type, required, properties, items, oneOf/anyOf (one matching
    option is enough), enum, $ref."""
    if "$ref" in schema:
        return conforms(value, root["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]], root, where)
    for key in ("oneOf", "anyOf"):
        if key in schema:
            errors = [conforms(value, option, root, where) for option in schema[key]]
            return None if any(e is None for e in errors) else "; ".join(e for e in errors if e)
    if "enum" in schema:
        # By type as well as value: in Python True == 1, which JSON tells apart.
        listed = any(value == v and type(value) is type(v) for v in schema["enum"])
        return None if listed else "%s: %r not in %r" % (where, value, schema["enum"])
    kinds = schema.get("type")
    kinds = [kinds] if isinstance(kinds, str) else kinds
    names = {
        dict: "object",
        list: "array",
        str: "string",
        bool: "boolean",
        int: "integer",
        float: "number",
        type(None): "null",
    }
    actual = names[type(value)]
    if kinds and actual not in kinds and not (actual == "integer" and "number" in kinds):
        return "%s: %s is not %s" % (where, actual, kinds)
    if isinstance(value, dict):
        if schema.get("additionalProperties") is False and set(value) - set(schema.get("properties", {})):
            return where + ": unexpected fields " + str(set(value) - set(schema.get("properties", {})))
        for key in schema.get("required", []):
            if key not in value:
                return "%s: missing %s" % (where, key)
        for key, sub in schema.get("properties", {}).items():
            if key in value and (error := conforms(value[key], sub, root, where + "." + key)):
                return error
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            if error := conforms(item, schema["items"], root, "%s[%d]" % (where, i)):
                return error
    return None


def undeclared(value, schema, root, where="$"):
    """Fields a live answer has that its schema never names: conforms() lets them through an open object, so an
    answer can grow past its contract unnoticed. Follows $ref, every oneOf/anyOf option and array items."""
    if "$ref" in schema:
        return undeclared(value, root["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]], root, where)
    options = [schema] + schema.get("oneOf", []) + schema.get("anyOf", [])
    options = [root["components"]["schemas"][o["$ref"].rsplit("/", 1)[1]] if "$ref" in o else o for o in options]
    found = []
    if isinstance(value, dict):
        named = {k: sub for o in options for k, sub in o.get("properties", {}).items()}
        # A map ({id: entry}) declares its entries by additionalProperties: each key is declared, its own fields looked at.
        entry = next(
            (o["additionalProperties"] for o in options if isinstance(o.get("additionalProperties"), dict)), None
        )
        for key, item in value.items():
            if key not in named and entry is not None:
                found += undeclared(item, entry, root, where + "." + key)
            elif key not in named:
                found.append(where + "." + key)
            else:
                found += undeclared(item, named[key], root, where + "." + key)
    if isinstance(value, list):
        typed = next((o["items"] for o in options if "items" in o), None)
        for i, item in enumerate(value):
            if typed is None:
                found.append("%s[%d]" % (where, i))
            else:
                found += undeclared(item, typed, root, "%s[%d]" % (where, i))
    return found


def refused(document, operation, response, status, code):
    """`response` is the refusal `operation` publishes: its status is declared, its body answers that status's schema,
    and its error code is `code`. A refusal the contract leaves out fails here, though the route works."""
    ops = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}
    assert response.status_code == status, (operation, response.status_code, response.text[:400])
    body = response.json()
    assert body["error"]["code"] == code, (operation, body)
    declared = ops[operation]["responses"].get(str(status))
    assert declared is not None, (operation, f"{status} is not declared", sorted(ops[operation]["responses"]))
    schema = declared["content"]["application/json"]["schema"]
    problem = conforms(body, schema, document)
    assert problem is None, (operation, problem, response.text[:400])
    return body["error"]
