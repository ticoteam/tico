#!/usr/bin/env python3
"""The public API contract (docs/api.md, Stable and internal): refuse a change that breaks a client of `/api/v2`.

    python3 scripts/check_api_contract.py                      # this checkout's API against the latest release's
    python3 scripts/check_api_contract.py --base-sha SHA       # and the sunset dates this change adds, against its base
    python3 scripts/check_api_contract.py --baselines-dir DIR  # releases from DIR/VERSION/openapi-v2.json

The API is `backend.openapi_v2.generate()`, compared with the `openapi-v2.json` of the latest release
(scripts/release_baselines.py). Before the first release there is nothing to compare, and the check says so.

What a client relies on may not go: an operation and its successful answers (a 200 that becomes a 410 is gone), a field
of an answer and that it is always there, a value an answer's enum lists, a request that worked. A new field, a new
optional parameter, a new operation and a new value of an answer's enum are additions.

An operation leaves by deprecation, in three steps:

1. A change marks it `deprecated` with `x-tico-sunset: YYYY-MM-DD` at least NOTICE_DAYS from that day. Only the change
   that adds the date is held to that (it is compared with the base commit), so time passing fails nothing.
2. Once released, the date never moves earlier. Cancelling the deprecation and adding it again starts the notice again.
3. After the date, the operation may go or answer 410, listed in contracts/api-v2/retired.json.

Exit status: 0 compatible, 1 with the breaks listed, 2 when a contract cannot be read.
"""

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import release_baselines

RETIRED = ROOT / "contracts" / "api-v2" / "retired.json"
SUNSET = "x-tico-sunset"
NOTICE_DAYS = 60
METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
SHOWN = 60  # lines printed; one changed schema can break a hundred operations


# What _variants combines, what narrows no value, and the limits, by which way is narrower.
COMBINED = ("$ref", "allOf", "anyOf", "oneOf")
NOTES = ("$comment", "default", "deprecated", "description", "example", "examples", "readOnly", "title", "writeOnly")
MOST = ("maxLength", "maxItems", "maximum", "exclusiveMaximum", "maxProperties")
LEAST = ("minLength", "minItems", "minimum", "exclusiveMinimum")

# --- comparing schemas ---------------------------------------------------------------------------------------------


class Schemas:
    """Whether what the new document's server takes (`request`) or sends (`response`) still suits a client of the old
    one. Problems are (path, text) pairs. `$ref`s are resolved in each document's own components."""

    def __init__(self, old, new):
        self.old, self.new = old, new
        self.known, self.split, self.joined = {}, {}, {}

    @staticmethod
    def resolve(schema, document, once=False):
        """What a `$ref` leads to; with `once`, the next schema only, which may hold more beside its own `$ref`."""
        for _ in range(50):
            if not isinstance(schema, dict) or "$ref" not in schema:
                return schema
            node = document
            for part in schema["$ref"].removeprefix("#/").split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
            schema = node
            if once:
                return schema
        raise ValueError("a $ref loop at " + schema["$ref"])

    def variants(self, schema, document):
        """The schemas a value matches one of, each without `$ref`, `allOf`, `anyOf`, `oneOf` or a type list: what stands
        beside one of those holds together with it. Kept by the identity of the schema, whose documents outlive this
        object."""
        if schema is True or schema is None:
            schema = {}
        if not isinstance(schema, dict):
            return []  # `false`: no value
        if id(schema) not in self.split:
            self.split[id(schema)] = (schema, None)
            self.split[id(schema)] = (schema, self._variants(schema, document))
        found = self.split[id(schema)][1]
        if found is None:
            raise ValueError("a schema that is only itself: %s" % json.dumps(schema)[:200])
        return found

    def _variants(self, schema, document):
        groups = []
        if "$ref" in schema:
            target = self.resolve({"$ref": schema["$ref"]}, document, once=True)
            groups.append(self.variants(target, document))
        groups += [self.variants(piece, document) for piece in schema.get("allOf", ())]
        for key in ("anyOf", "oneOf"):
            if key in schema:
                groups.append([found for option in schema[key] for found in self.variants(option, document)])
        own = {key: value for key, value in schema.items() if key not in COMBINED}
        if not groups or any(key not in NOTES and not key.startswith("x-") for key in own):
            kinds = own.get("type")
            each = [{**own, "type": k} for k in kinds] if isinstance(kinds, list) else [own]
            groups.append([schema for schema in map(of_its_type, each) if schema is not None])
        found = groups[0]
        for group in groups[1:]:
            pairs = [self.conjoin(a, b, document) for a in found for b in group]
            found = [schema for schema in pairs if schema is not None]
        return found

    def conjoin(self, a, b, document):
        """The schema of the values that match both variants; None when none can."""
        found = {**a, **b}
        kinds = {schema["type"] for schema in (a, b) if "type" in schema}
        if len(kinds) == 2:
            if kinds != {"integer", "number"}:
                return None
            found["type"] = "integer"
        if values(a) is not None and values(b) is not None:
            found.pop("const", None)
            both = literals(b)
            found["enum"] = [v for v in values(a) if literal(v) in both]
            if not found["enum"]:
                return None
        if "properties" in a or "properties" in b:
            sides = (a, b)
            names = [
                *a.get("properties", {}),
                *(n for n in b.get("properties", {}) if n not in a.get("properties", {})),
            ]
            found["properties"] = {
                name: self.both([s.get("properties", {}).get(name, extra(s)) for s in sides], document)
                for name in names
            }
        for key in ("additionalProperties", "items"):
            if key in a and key in b:
                found[key] = self.both([a[key], b[key]], document)
        if "required" in a and "required" in b:
            found["required"] = list(dict.fromkeys([*a["required"], *b["required"]]))
        for keys, tighter in ((MOST, min), (LEAST, max)):
            for key in keys:
                if key in a and key in b:
                    found[key] = tighter(a[key], b[key])
        for key in ("pattern", "not"):
            if key in a and key in b:
                found[key] = Every([*every(a, key), *every(b, key)])
        return of_its_type(found)

    def both(self, schemas, document):
        """One schema for a value that must match all of `schemas`. The same parts always give the same object, so a
        schema that holds itself is still recognised."""
        parts = {}
        for schema in schemas:
            if schema is False:
                return False
            if schema is True or not schema:
                continue
            for part in schema["allOf"] if set(schema) == {"allOf"} else [schema]:
                parts[json.dumps(part, sort_keys=True)] = part
        if len(parts) < 2:
            return next(iter(parts.values()), {})
        return self.joined.setdefault((id(document), *sorted(parts)), {"allOf": [parts[key] for key in sorted(parts)]})

    def written(self, schema, document, inside=()):
        """`schema` as text with its `$ref`s written out, to tell whether a constraint is the same in both documents."""
        if isinstance(schema, list):
            return [self.written(item, document, inside) for item in schema]
        if not isinstance(schema, dict):
            return schema
        found = {key: self.written(value, document, inside) for key, value in schema.items() if key != "$ref"}
        if "$ref" in schema:
            name = schema["$ref"]
            target = name
            if name not in inside:
                target = self.written(self.resolve({"$ref": name}, document, once=True), document, (*inside, name))
            found["$ref"] = target
        return found

    def compare(self, old, new, side):
        """The problems of `new` for a client that knows `old`."""
        # A request is written by the old client and read by the new server; an answer the other way round.
        writers, readers = self.variants(old, self.old), self.variants(new, self.new)
        if side == "response":
            writers, readers = readers, writers
        found = []
        for writer in writers:
            tries = []
            for reader in readers:
                key = (id(reader), id(writer), side)
                if key not in self.known:
                    self.known[key] = []  # a schema that holds itself: assumed to fit while it is compared
                    pair = (writer, reader) if side == "request" else (reader, writer)
                    self.known[key] = self.pair(*pair, side)
                tries.append(self.known[key])
            if side == "response":
                tries = [
                    [p for p in problems if not (isinstance(p[1], Lost) and self.answered(p[0], reader, writers))]
                    for reader, problems in zip(readers, tries, strict=True)
                ]
            if not tries:
                found.append(("", "no value is allowed any more"))
            elif all(tries):
                found += min(tries, key=len)
            elif side == "response":
                found += self.misread(writer, readers, tries)
        if side == "response":
            found += self.renamed(writers, readers)
        return list(dict.fromkeys(found))

    def answered(self, name, reader, writers):
        """Whether the variants still sent for `reader` have, between them, every value it lists: of its property `name`,
        or its own when `name` is empty. One may have some and another the rest, and a new variant beside them all adds
        its own."""

        def listed(schema, document):
            return self.tags(schema, document).get(name) if name else literals(schema)

        left, tags = listed(reader, self.old), self.tags(reader, self.old)
        if left is None:
            return False  # a problem further down, already settled where it was found
        for writer in writers:
            if may_be(writer, reader, self.tags(writer, self.new), tags):
                sent = listed(writer, self.new)
                left = set() if sent is None else left - sent
        return not left

    def tags(self, schema, document):
        """{property: the values it can have, as JSON} for the properties that list them (`redacted: false`): what a
        client tells the variants of an answer apart by."""
        found = {}
        for name, value in schema.get("properties", {}).items():
            known = set()
            for option in self.variants(value, document):
                listed = literals(option)
                if listed is None:
                    listed = {"boolean": {"false", "true"}, "null": {"null"}}.get(kind(option))
                if listed is None:
                    break
                known |= listed
            else:
                found[name] = known
        return found

    def misread(self, writer, readers, tries):
        """What is wrong with an answer that fits a variant a client knows, but not the one its tags name. A value of a
        tag no known variant has is an addition."""
        tags = self.tags(writer, self.new)
        known = [self.tags(reader, self.old) for reader in readers]
        for reader, problems, mine in zip(readers, tries, known, strict=True):
            if not problems or not may_be(writer, reader, tags, mine):
                continue
            for name, listed in mine.items():
                left = listed & tags.get(name, listed)
                for other, wrong, theirs in zip(readers, tries, known, strict=True):
                    if not wrong and kind(other) == kind(reader):
                        left = left - theirs.get(name, left)
                if left:
                    return problems
        return []

    def renamed(self, writers, readers):
        """The variants of an answer whose tag no longer has any value a client knows while another took their place. A
        variant that only stops being sent is no problem."""
        if len(readers) < 2 and len(writers) < 2:
            return []  # pair() has compared the two
        known = [(reader, self.tags(reader, self.old)) for reader in readers]
        sent = [(writer, self.tags(writer, self.new)) for writer in writers]
        if all(any(may_be(w, r, new, old) for r, old in known) for w, new in sent):
            return []
        return [
            (name, "no longer answers %s" % ", ".join(sorted(old[name])))
            for r, old in known
            if not any(may_be(w, r, new, old) for w, new in sent)
            for name in old
            if any(name in new and not new[name] & old[name] for _, new in sent)
        ]

    def pair(self, old, new, side):
        """compare() for two schemas without options."""
        was, now = kind(old), kind(new)
        writer, reader = (was, now) if side == "request" else (now, was)
        if reader is not None and writer != reader and not (writer == "integer" and reader == "number"):
            return [("", "was %s, is %s" % (was or "any value", now or "any value"))]
        found: list[tuple[str, str]] = []
        if side == "request":
            found += narrower(old, new)
            for key in ("pattern", "not"):
                had, has = (
                    {json.dumps(self.written(part, document), sort_keys=True) for part in every(schema, key)}
                    for schema, document in ((old, self.old), (new, self.new))
                )
                # Whether another pattern or `not` still takes every value the old one took is not worked out.
                for part in sorted(has - had):
                    was = " and ".join(sorted(had)) or "none"
                    found.append(("", "%s is %s, was %s" % (key, part, was)))
        elif values(old) is not None and values(new) is not None:
            gone = sorted(literals(old) - literals(new))
            if gone:
                found.append(("", Lost("no longer answers %s" % ", ".join(gone))))
        if "properties" in old or "properties" in new or "object" in (was, now):
            found += self.objects(old, new, side)
        if "array" in (was, now):
            found += under("[]", self.compare(old.get("items", {}), new.get("items", {}), side))
        return found

    def objects(self, old, new, side):
        found = []
        had, has = old.get("properties", {}), new.get("properties", {})
        needed, needs = set(old.get("required", ())), set(new.get("required", ()))
        for name in had:
            if name not in has:
                found.append((name, "was removed"))
                continue
            found += under(name, self.compare(had[name], has[name], side))
            if side == "response" and name in needed - needs:
                found.append((name, "is no longer always there"))
        if side == "request":
            found += [(name, "is newly required") for name in sorted(needs - needed)]
        # Fields the schema does not name. Open (absent or true) and a schema for them are both dictionaries here.
        rest, rests = (extra(schema) for schema in (old, new))
        if side == "request" and rest is not False and rests is False:
            found.append(("*", "fields it does not name are now refused"))
        elif rest is not False and rests is not False:
            found += under("*", self.compare(rest, rests, side))
        return found


class Every(list):
    """The values of a keyword (`pattern`, `not`) that hold together, where JSON Schema has room for one."""


def every(schema, key):
    value = schema.get(key)
    return value if isinstance(value, Every) else [value] if key in schema else []


def values(schema):
    """The values a schema lists, or None when it lists none."""
    return [schema["const"]] if "const" in schema else schema.get("enum")


class Lost(str):
    """The problem of an answer that no longer has a value its schema listed. compare() drops it when another variant
    still has the value."""


def literal(value):
    """A JSON value as text, equal when JSON Schema has the values equal: `true` is not 1, and 1.0 is 1."""
    if isinstance(value, list):
        return "[%s]" % ", ".join(map(literal, value))
    if isinstance(value, dict):
        return "{%s}" % ", ".join("%s: %s" % (json.dumps(key), literal(value[key])) for key in sorted(value))
    return json.dumps(int(value) if isinstance(value, float) and value.is_integer() else value)


def literals(schema):
    """values() as literal() writes them."""
    listed = values(schema)
    return None if listed is None else {literal(value) for value in listed}


def of_its_type(schema):
    """`schema` with only the listed values its type allows (`null` is none of a string's); None when that leaves none."""
    if "type" not in schema or values(schema) is None:
        return schema
    found = {key: value for key, value in schema.items() if key != "const"}
    kinds = ("integer", "number") if schema["type"] in ("integer", "number") else (schema["type"],)
    found["enum"] = [value for value in values(schema) if kind({"const": value}) in kinds]
    return found if found["enum"] else None


def may_be(writer, reader, tags, known):
    """Whether an answer of the variant `writer` can be one of `reader`, by their types and tags."""
    return kind(writer) == kind(reader) and all(tags[name] & known[name] for name in tags.keys() & known.keys())


def extra(schema):
    value = schema.get("additionalProperties", True)
    return {} if value is True else value


def kind(schema):
    """The one type a schema without options allows, or None for any."""
    if "type" in schema:
        return schema["type"]
    names = {bool: "boolean", int: "integer", float: "number", str: "string", type(None): "null", list: "array"}
    kinds = {
        "integer" if isinstance(v, float) and v.is_integer() else names.get(type(v), "object")
        for v in values(schema) or ()
    }
    return kinds.pop() if len(kinds) == 1 else None


def narrower(old, new):
    """What a request value may no longer be."""
    found = []
    was, now = values(old), values(new)
    if now is not None:
        gone = None if was is None else [v for v in was if literal(v) not in literals(new)]
        if gone is None or gone:
            found.append(("", "takes only %s" % json.dumps(now) if gone is None else "no longer takes %s" % gone))
    if was is None and now is None:
        for key in MOST:
            if key in new and (key not in old or new[key] < old[key]):
                found.append(("", "%s is %s, was %s" % (key, new[key], old.get(key, "none"))))
        for key, least in (("minLength", 0), ("minItems", 0), ("minimum", None), ("exclusiveMinimum", None)):
            least = old.get(key, least)
            if key in new and (least is None or new[key] > least):
                found.append(("", "%s is %s, was %s" % (key, new[key], old.get(key, "none"))))
    return found


def under(name, problems):
    return [(name + ("." if path and not path.startswith("[") else "") + path, text) for path, text in problems]


# --- comparing operations ------------------------------------------------------------------------------------------


def shape(path):
    """A path by its places, so renaming `{bot}` to `{name}` is not another path."""
    return re.sub(r"\{[^}]*\}", "{}", path)


def operations(document):
    """{"GET /api/v2/bots/{}": (the operation, its path as written)}"""
    return {
        "%s %s" % (method.upper(), shape(path)): (item[method], path)
        for path, item in document["paths"].items()
        for method in METHODS
        if method in item
    }


def successes(operation):
    """The codes of the answers that are not errors."""
    return {code for code in operation.get("responses", {}) if str(code)[:1] in ("2", "3")}


def parameters(operation, path, document):
    """{(where, name): parameter}; a path parameter's name is its place in the path."""
    places = {name: str(n) for n, name in enumerate(re.findall(r"\{([^}]*)\}", path))}
    found = {}
    for parameter in operation.get("parameters", ()):
        parameter = Schemas.resolve(parameter, document)
        where, name = parameter["in"], parameter["name"]
        found[where, places.get(name, name) if where == "path" else name] = parameter
    return found


def operation_breaks(schemas, old, new):
    """Every way operation `new` breaks a client of `old`, each an (operation, path as written) pair."""
    (old, old_path), (new, new_path) = old, new
    found = ["%s answer is gone" % code for code in sorted(successes(old) - successes(new))]

    def add(where, problems):
        found.extend("%s: %s" % (" ".join(filter(None, (where, path))), text) for path, text in problems)

    had, has = parameters(old, old_path, schemas.old), parameters(new, new_path, schemas.new)
    for key, parameter in has.items():
        if key in had:
            if parameter.get("required") and not had[key].get("required"):
                found.append("%s parameter %s: is newly required" % (key[0], parameter["name"]))
            add(
                "%s parameter %s" % (key[0], parameter["name"]),
                schemas.compare(had[key].get("schema", {}), parameter.get("schema", {}), "request"),
            )
        elif parameter.get("required"):
            found.append("%s parameter %s: is newly required" % (key[0], parameter["name"]))
    found += ["%s parameter %s: was removed" % (key[0], had[key]["name"]) for key in had if key not in has]

    body, now = (Schemas.resolve(o.get("requestBody"), d) or {} for o, d in ((old, schemas.old), (new, schemas.new)))
    if now.get("required") and not body.get("required"):
        found.append("request body: is newly required")
    for media, content in body.get("content", {}).items():
        if media not in now.get("content", {}):
            found.append("request body: %s is no longer taken" % media)
        else:
            add("request body", schemas.compare(schema_of(content), schema_of(now["content"][media]), "request"))

    for code in sorted(successes(old) & successes(new)):
        was, now = (
            Schemas.resolve(o["responses"][code], d).get("content", {})
            for o, d in ((old, schemas.old), (new, schemas.new))
        )
        for media, content in was.items():
            if media not in now:
                found.append("%s answer: is no longer %s" % (code, media))
            else:
                add("%s answer" % code, schemas.compare(schema_of(content), schema_of(now[media]), "response"))
    return found


def schema_of(content):
    return content.get("schema", {})


# --- deprecation ---------------------------------------------------------------------------------------------------


def sunset(operation):
    """The operation's sunset as a date; None without a deprecation or a date."""
    value = operation.get(SUNSET) if operation.get("deprecated") else None
    return datetime.date.fromisoformat(value) if value else None


def announced(operation, before):
    """Whether `before`, the same operation in an earlier document (None when it had none), already carried this
    deprecation: the same date or an earlier one, or no date on either."""
    if before is None or not before.get("deprecated"):
        return False
    had, has = sunset(before), sunset(operation)
    return has is None if had is None else has is not None and has >= had


def load_retired(path=RETIRED):
    """The operations listed as gone or answering 410, as `operations` names them."""
    listed = json.loads(Path(path).read_text())["operations"]
    return {"%s %s" % (method, shape(route)) for method, route in (entry.split(" ", 1) for entry in listed)}


def breaks(new, old, retired, today):
    """Every way the document `new` breaks a client of the released document `old`."""
    found, schemas = [], Schemas(old, new)
    old_operations, new_operations = operations(old), operations(new)
    for name, before in old_operations.items():
        after = new_operations.get(name)
        label = "%s %s" % (name.split(" ")[0], before[1])
        if after is None or (successes(before[0]) and not successes(after[0])):
            why = may_go(name, before[0], retired, today)
            if why:
                found.append("%s: %s, but %s" % (label, "answers no success any more" if after else "is gone", why))
            continue
        found += ["%s: %s" % (label, text) for text in operation_breaks(schemas, before, after)]
        date, now = sunset(before[0]), sunset(after[0])
        if date and after[0].get("deprecated") and (now is None or now < date):
            found.append("%s: its sunset was released as %s and may not move earlier (%s)" % (label, date, now))
    return found


def may_go(name, before, retired, today):
    """Why the released operation `before` may not go yet; None when it may."""
    if name not in retired:
        return "contracts/api-v2/retired.json does not list it"
    if not successes(before):
        return None  # released as already gone
    date = sunset(before)
    if date is None:
        return "the latest release does not deprecate it with a %s" % SUNSET
    return None if date < today else "its sunset is %s" % date


def standing(new, retired):
    """What is wrong with the document whatever was released: a retired operation is one that answers no success."""
    found = []
    for name, (operation, path) in operations(new).items():
        label = "%s %s" % (name.split(" ")[0], path)
        if name in retired and successes(operation):
            found.append("%s: is in contracts/api-v2/retired.json, but still works" % label)
        elif name not in retired and not successes(operation):
            found.append("%s: answers no success, and contracts/api-v2/retired.json does not list it" % label)
    return found


def unannounced(new, retired, today):
    """[(name, label, problem)] of the deprecations without a date or enough notice from today. Each is a problem unless
    the change's base already had it. The latest release does not settle that: main may have cancelled a deprecation the
    release still has, and adding it back is new notice."""
    found = []
    for name, (operation, path) in operations(new).items():
        if not operation.get("deprecated") or name in retired:
            continue
        date, earliest = sunset(operation), today + datetime.timedelta(NOTICE_DAYS)
        label = "%s %s" % (name.split(" ")[0], path)
        if date is None:
            found.append((name, label, "is deprecated without a %s" % SUNSET))
        elif date < earliest:
            found.append(
                (name, label, "%s %s is less than %d days away: %s or later" % (SUNSET, date, NOTICE_DAYS, earliest))
            )
    return found


def added(new, base, late):
    """The problems of `unannounced` that this change makes: the document at its base did not have the deprecation."""
    before, now = operations(base), operations(new)
    return [
        "%s: %s" % (label, problem)
        for name, label, problem in late
        if not announced(now[name][0], before.get(name, (None,))[0])
    ]


# --- the command ---------------------------------------------------------------------------------------------------


def generated_at(sha):
    """The API document of commit `sha`, generated by its own code from a copy of its tree."""
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "tree"
        tree.mkdir()
        archive = str(Path(tmp) / "tree.tar")
        for command in (["git", "archive", "-o", archive, sha], ["tar", "-xf", archive, "-C", str(tree)]):
            if subprocess.run(command, cwd=ROOT, check=False).returncode:
                raise release_baselines.BaselineError("the base commit %s cannot be read" % sha)
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "GITHUB_TOKEN", "GH_TOKEN")}
        made = subprocess.run(
            [sys.executable, "-m", "backend.openapi_v2"], cwd=tree, env=env, capture_output=True, text=True, check=False
        )
        if made.returncode:
            raise release_baselines.BaselineError(
                "the base commit %s generates no API document: %s" % (sha, made.stderr[-2000:])
            )
        return json.loads(made.stdout)


def main(argv=None, new=None, today=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--baselines-dir", metavar="DIR", help="read releases from DIR instead of GitHub")
    base = parser.add_mutually_exclusive_group()
    base.add_argument("--base-sha", metavar="SHA", help="the commit this change is made on")
    base.add_argument("--base-spec", metavar="FILE", help="that commit's API document, already generated")
    args = parser.parse_args(argv)
    today = today or datetime.datetime.now(datetime.UTC).date()
    try:
        if new is None:
            from backend import openapi_v2

            new = json.loads(json.dumps(openapi_v2.generate()))
        retired = load_retired()
        released = release_baselines.latest_api(release_baselines.source(args.baselines_dir))
        old = None if released.bootstrap else released.baselines[0].document
        problems = standing(new, retired) + (breaks(new, old, retired, today) if old else [])
        late = unannounced(new, retired, today)
        if late and (args.base_sha or args.base_spec):
            # Generated only when a deprecation needs it: it takes a few seconds.
            at = json.loads(Path(args.base_spec).read_text()) if args.base_spec else generated_at(args.base_sha)
            problems += added(new, at, late)
        elif late:
            print("Not checked without --base-sha, which tells whether this change adds them:")
            for _, label, problem in late:
                print("  %s: %s" % (label, problem))
    except (release_baselines.BaselineError, OSError, ValueError) as e:
        print("The API contract cannot be checked:", e)
        return 2
    if released.bootstrap:
        print("no release to compare with — bootstrap")
    if problems:
        print("The public API breaks its contract (docs/api.md, Stable and internal):")
        for line in problems[:SHOWN]:
            print("  " + line)
        if len(problems) > SHOWN:
            print("  and %d more" % (len(problems) - SHOWN))
        return 1
    if not released.bootstrap:
        print("%s: compatible" % released.baselines[0].name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
