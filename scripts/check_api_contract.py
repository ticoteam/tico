#!/usr/bin/env python3
"""The public API contract (docs/api.md, Stable and internal): refuse a change that breaks a client of `/api/v2`.

    python3 scripts/check_api_contract.py                      # this checkout's API against the latest release's
    python3 scripts/check_api_contract.py --base-sha SHA       # and the sunset dates this change adds, against its base
    python3 scripts/check_api_contract.py --baselines-dir DIR  # releases from DIR/VERSION/openapi-v2.json

The API is `backend.openapi_v2.generate()`, compared with the `openapi-v2.json` of the latest release
(scripts/release_baselines.py). Before the first release there is nothing to compare, and the check says so.

What a client relies on may not go: an operation and its successful answers (a 200 that becomes a 410 is gone), a field
of an answer and that it is always there, a request that worked. A new field, a new optional parameter, a new operation
and a new value of an answer's enum are additions.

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


# --- comparing schemas ---------------------------------------------------------------------------------------------


class Schemas:
    """Whether what the new document's server takes (`request`) or sends (`response`) still suits a client of the old
    one. Problems are (path, text) pairs. `$ref`s are resolved in each document's own components."""

    def __init__(self, old, new):
        self.old, self.new = old, new
        self.known, self.split = {}, {}

    @staticmethod
    def resolve(schema, document):
        for _ in range(50):
            if not isinstance(schema, dict) or "$ref" not in schema:
                return schema
            node = document
            for part in schema["$ref"].removeprefix("#/").split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
            schema = node
        raise ValueError("a $ref loop at " + schema["$ref"])

    def variants(self, schema, document):
        """The schemas a value matches one of: each `anyOf` or `oneOf` option, each type of a type list, `allOf`
        merged. Kept by the identity of the schema, whose documents outlive this object."""
        schema = self.resolve(schema, document)
        if schema is True or schema is None:
            schema = {}
        if not isinstance(schema, dict):
            return []  # `false`: no value
        if id(schema) not in self.split:
            self.split[id(schema)] = (schema, self._variants(schema, document))
        return self.split[id(schema)][1]

    def _variants(self, schema, document):
        if "allOf" in schema:
            own = {k: v for k, v in schema.items() if k != "allOf"}
            for piece in schema["allOf"]:
                piece = self.resolve(piece, document)
                own = {
                    **piece,
                    **own,
                    "properties": {**piece.get("properties", {}), **own.get("properties", {})},
                    "required": [*piece.get("required", []), *own.get("required", [])],
                }
            return self._variants(own, document)
        for key in ("anyOf", "oneOf"):
            if key in schema:
                beside = {k: v for k, v in schema.items() if k != key}
                found = []
                for option in schema[key]:
                    option = self.resolve(option, document)
                    if isinstance(option, dict):
                        found += self._variants({**beside, **option}, document)
                return found
        kinds = schema.get("type")
        if isinstance(kinds, list):
            return [{**schema, "type": kind} for kind in kinds]
        return [schema]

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
                if not tries[-1]:
                    break
            if not tries:
                found.append(("", "no value is allowed any more"))
            elif all(tries):
                found += min(tries, key=len)
        return found

    def pair(self, old, new, side):
        """compare() for two schemas without options."""
        was, now = kind(old), kind(new)
        writer, reader = (was, now) if side == "request" else (now, was)
        if reader is not None and writer != reader and not (writer == "integer" and reader == "number"):
            return [("", "was %s, is %s" % (was or "any value", now or "any value"))]
        found = []
        if side == "request":
            found += narrower(old, new)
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


def extra(schema):
    value = schema.get("additionalProperties", True)
    return {} if value is True else value


def kind(schema):
    """The one type a schema without options allows, or None for any."""
    if "type" in schema:
        return schema["type"]
    values = [schema["const"]] if "const" in schema else schema.get("enum")
    kinds = {
        {bool: "boolean", int: "integer", float: "number", str: "string", type(None): "null"}.get(type(v), "object")
        for v in values or ()
    }
    return kinds.pop() if len(kinds) == 1 else None


def narrower(old, new):
    """What a request value may no longer be."""
    found = []
    was, now = (([s["const"]] if "const" in s else s.get("enum")) for s in (old, new))
    if now is not None:
        gone = None if was is None else [v for v in was if v not in now]
        if gone is None or gone:
            found.append(("", "takes only %s" % json.dumps(now) if gone is None else "no longer takes %s" % gone))
    if was is None and now is None:
        for key in ("maxLength", "maxItems", "maximum", "exclusiveMaximum", "maxProperties"):
            if key in new and (key not in old or new[key] < old[key]):
                found.append(("", "%s is %s, was %s" % (key, new[key], old.get(key, "none"))))
        for key, least in (("minLength", 0), ("minItems", 0), ("minimum", None), ("exclusiveMinimum", None)):
            least = old.get(key, least)
            if key in new and (least is None or new[key] > least):
                found.append(("", "%s is %s, was %s" % (key, new[key], old.get(key, "none"))))
        if "pattern" in new and "pattern" not in old:
            found.append(("", "must now match %s" % new["pattern"]))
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


def unannounced(new, old, retired, today):
    """[(name, label, problem)] of the deprecations neither the release `old` (None: nothing released) nor enough
    notice accounts for. Each is a problem unless the change's base already had it."""
    before = operations(old) if old else {}
    found = []
    for name, (operation, path) in operations(new).items():
        if not operation.get("deprecated") or name in retired:
            continue
        if announced(operation, before.get(name, (None,))[0]):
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
        late = unannounced(new, old, retired, today)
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
