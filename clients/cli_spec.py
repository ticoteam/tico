"""Typed command specs: a `tico` command declared as data beside the tool it runs (clients/commands/<noun>.py), and
the argparse leaf and the tool's arguments made from it.

A command's flags come from its tool's input schema: a required property is a positional, the others are flags
spelled from their names (`type_from` is `--type-from`); an integer takes `type=int`, an enum its choices, a boolean
is a switch (false when left out), an array repeats. `operation_id` is never a flag: it comes from HUB_OPERATION_ID.
A spec says only what differs:

- `Command.path` is the words typed, `Group.aliases` another spelling of a group; `tool` defaults to `tico_` and the
  path's words.
- `Command.help` is the leaf's one-line summary and `Command.example` one command line, shown under its `--help`.
- An argument's help is its property's description in the schema, the same text an MCP client reads; a help that
  reads badly on a command line is fixed there, never overridden here.
- `Arg` overrides one property: a flag where a positional would be, another spelling, arity, a default. `aliases`
  are more spellings of the one flag (`-m` and `--note`: required together counts once). Several
  `Arg`s of one name are several flags setting it (`--archive` and `--unarchive` each a const of `archived`). An
  object property is given whole by an `Arg` with a `type` (`type=json.loads`), or folded from flags with `into`.
  `choices` are the words a value is typed as when they are not the property's own (`on`/`off` for a boolean, which
  `convert` turns into true or false).
- An `Arg` with `into=` is a flag of the command line alone that `Command.convert` folds into that property (`--who`
  and `--everyone` into the Who scope object); it is not passed on itself. Its help is the description of `part` (its
  name by default) inside that object property.
- `Command.fixed` is what the path itself says: `task accept` is `decision: accept` of its tool. A fixed
  property is always sent and takes no argument. `Command.omit` names properties the command line does not take at
  all: one `convert` fills (an import names the batch after its file), or one only another path of the tool
  uses.
- `Command.exclusive` lists properties at most one of which may be given, `Command.one_of` properties exactly one of
  which must be (`--message` or `--file`, an id or `--all`). A member is a property, with every flag that sets it, or a
  local flag. In a `one_of` no flag is required by itself, and a positional takes `nargs="?"`.
- An `Arg` with `local=True` is a flag of the command line that is not sent: it shapes what is printed or what runs
  on this computer (`--text`, `--list`), read from the parsed line by `render` or by the CLI. Not being in the schema,
  it carries its own `help`; no other `Arg` may.
- A field is omitted when its flag is left out. `default=False` sends false; `NULL` as a flag's const sends null.
- `Command.tool_for(fields)` picks another tool by the arguments (`rules read` without `--from` reads one rule); every
  tool it may pick is in `tools`, whose properties the command takes too.
- `Command.run(client, fields, **local)` is what the command line does where it cannot call the tool: `page publish`
  sends a file's bytes, the tool its text; `email attachment` writes the file its local `--out` names. The flags are
  still the tool's (the local ones arrive as keywords), and so is the help.
- `Command.render(args, result)` prints text in place of JSON; such a command also takes `--json`.
- `Group.default` is the leaf a group runs when no word follows (`tico rules due` lists, as `tico rules due list`).

clients/remotecli.py runs any parsed line that carries a spec through `Command.call`. scripts/hub_paths.py makes the
runner's command lists from the parser: a spec'd leaf is read-only when none of its tools writes.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

# The subparsers' dests by depth, as the hand-written parser names them: `cmd`, then `sub`, then `subsub`.
DESTS = ("cmd", "sub", "subsub")


class _Null:
    def __repr__(self):
        return "NULL"


NULL = _Null()  # a flag that sends an explicit null (`action="store_const", const=NULL`)
_SCHEMA = object()  # "as the schema says"


@dataclass(frozen=True)
class Arg:
    name: str  # the tool's property, or with `into` the command line's own name for the value
    flag: str | None = None  # the spelling, such as "--from"; giving one makes it a flag
    aliases: tuple[str, ...] = ()  # more spellings of the same flag, such as "--note" beside "-m"
    positional: bool | None = None  # None: positional when the schema requires it and no flag is spelled
    required: bool | None = None  # None: as the schema says
    nargs: str | None = None
    default: Any = _SCHEMA
    type: Callable[[str], Any] | None = None
    action: str | type[argparse.Action] | None = None
    const: Any = None
    metavar: str | None = None
    choices: tuple[str, ...] | None = None  # the words it takes when they are not the property's values (on, off)
    into: str | None = None  # the property `convert` folds this flag into
    part: str | None = None  # with `into`: the key inside it whose description is the help; the name by default
    local: bool = False  # a flag of the command line alone: parsed, never sent
    help: str | None = None  # a local flag's help; every other argument's is its schema description


@dataclass(frozen=True)
class Group:
    path: str
    help: str | None = None
    aliases: tuple[str, ...] = ()
    default: str | None = None  # the path of the leaf run when no word follows


@dataclass(frozen=True)
class Command:
    path: str
    help: str | None = None
    tool: str = ""
    example: str = ""  # one command line, `tico ...`, shown under the leaf's `--help`
    tools: tuple[str, ...] = ()  # the other tools `tool_for` may pick; their properties are the command's too
    args: tuple[Arg, ...] = ()
    exclusive: tuple[tuple[str, ...], ...] = ()  # properties no two of which may be given together
    one_of: tuple[tuple[str, ...], ...] = ()  # properties exactly one of which must be given
    fixed: tuple[tuple[str, Any], ...] = ()  # (property, value) pairs the path itself says; they take no argument
    omit: tuple[str, ...] = ()  # properties the command line does not take
    convert: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    tool_for: Callable[[dict[str, Any]], str] | None = None
    run: Callable[[Any, dict[str, Any]], Any] | None = None  # in place of the tool's function, with its arguments
    render: Callable[[argparse.Namespace, Any], str] | None = None

    def __post_init__(self):
        if not self.tool:
            object.__setattr__(self, "tool", "tico_" + self.path.replace(" ", "_").replace("-", "_"))

    @property
    def fn(self):
        """The command's name in `args.fn`, as the rest of the CLI reads it: the path, or for a leaf whose tool is
        named otherwise (`rules due add` runs tico_rules_due_set) the tool's own words."""
        own = "tico_" + self.path.replace(" ", "_").replace("-", "_")
        return self.path if own in (self.tool, *self.tools) else self.tool.removeprefix("tico_").replace("_", " ")

    def properties(self):
        """(properties, required): the tool's, then those only the other `tools` have, which are never required."""
        from clients import hubtools

        schema = hubtools.BY_NAME[self.tool]["inputSchema"]
        props = dict(schema["properties"])
        for other in self.tools:
            for name, prop in hubtools.BY_NAME[other]["inputSchema"]["properties"].items():
                props.setdefault(name, prop)
        return props, set(schema.get("required", ()))

    def arguments(self, suppress=False):
        """(option strings or the positional's name, add_argument keywords) for each argument, in schema order."""
        props, required = self.properties()
        given = {}
        for a in self.args:
            if a.help and not a.local:
                raise ValueError(f"{self.path}: {a.name} is in the schema, so its help is its description there")
            if a.local and (a.into or a.name in props):
                raise ValueError(f"{self.path}: {a.name} is local, so it is neither a property nor folded into one")
            if not a.into and not a.local:
                given.setdefault(a.name, []).append(a)
        no_argument = {name for name, _value in self.fixed} | set(self.omit)
        if unknown := (set(given) | no_argument) - set(props):
            raise ValueError(f"{self.path}: {sorted(unknown)} are not properties of {self.tool}")
        if both := set(given) & no_argument:
            raise ValueError(f"{self.path}: {sorted(both)} are fixed or omitted, so they take no argument")
        folded = {}
        for a in self.args:
            if a.into:
                if a.into not in props:
                    raise ValueError(f"{self.path}: {a.name} folds into {a.into}, not a property of {self.tool}")
                folded.setdefault(a.into, []).append(a)
        out = []
        for name, prop in props.items():
            if name in no_argument:
                continue
            if name in folded:
                parts = prop.get("properties", {})
                out += [_argument(a, parts.get(a.part or a.name, {}), False, suppress) for a in folded[name]]
            elif name != "operation_id" or name in given:
                spelled = given.get(name, [Arg(name)])
                if prop.get("type") == "object" and not all(a.type for a in spelled):
                    raise ValueError(
                        f"{self.path}: {name} is an object; give it flags with into={name!r}, or take it whole with type="
                    )
                out += [_argument(a, prop, name in required, suppress) for a in spelled]
        return out

    def local_arguments(self, suppress=False):
        """(option strings, add_argument keywords) for the flags that are not sent: the local ones, and `--json`."""
        out = [_argument(a, {"description": a.help}, False, suppress) for a in self.args if a.local]
        if self.render:
            out.append((["--json"], {"action": "store_true", "help": "print the answer as JSON"}))
        return out

    def call(self, client, args):
        """Run the tool (or `run`) with the parsed line's arguments; the answer is its answer."""
        from clients import hubtools
        from clients.tico import tool_mark

        tool, fields = self.prepare(args)
        with tool_mark(client, tool, "cli"):
            if self.run:
                # A local flag reaches `run` as a keyword: it shapes what runs on this computer, never what is sent.
                return self.run(client, fields, **{a.name: getattr(args, a.name, None) for a in self.args if a.local})
            return hubtools.BY_NAME[tool]["fn"](client, fields)

    def prepare(self, args):
        """(the tool to run, its arguments) for a parsed line: the flags given, converted, with the tool `tool_for`
        picks."""
        dests = [kw.get("dest", names[0]) for names, kw in self.arguments()]
        fields = {d: getattr(args, d) for d in dests if getattr(args, d, None) is not None}
        fields = {k: None if v is NULL else v for k, v in fields.items()}
        fields["operation_id"] = fields.get("operation_id") or os.environ.get("HUB_OPERATION_ID")
        fields.update(self.fixed)
        if self.convert:
            fields = self.convert(fields)
        for a in self.args:
            if a.into:
                fields.pop(a.name, None)
        tool = self.tool_for(fields) if self.tool_for else self.tool
        if tool not in (self.tool, *self.tools):
            raise ValueError(f"{self.path}: tool_for picked {tool}, which is not in its tools")
        return tool, fields


def _argument(a, prop, schema_required, suppress):
    kind = prop.get("type")
    if isinstance(kind, list):  # ["integer", "null"]: the value's type; null is sent by a NULL const
        kind = next((k for k in kind if k != "null"), None)
    keywords = {}
    if a.metavar:
        keywords["metavar"] = a.metavar
    if a.action or kind in ("boolean", "array"):
        keywords["action"] = a.action or ("store_true" if kind == "boolean" else "append")
    help = prop.get("description") or _range(prop)
    if help and keywords.get("action") == "append":
        help += " (repeatable)"
    if help and keywords.get("action") == "store_const":  # one of several flags setting it: say which value
        help += f" (sends {_word(a.const)})"
    if help and help != a.metavar:
        keywords["help"] = help.replace("%", "%%")
    if a.const is not None:
        keywords["const"] = a.const
    takes_value = keywords.get("action") in (None, "store", "append")
    if takes_value and (a.type or kind in ("integer", "number")):
        keywords["type"] = a.type or (int if kind == "integer" else float)
    if takes_value and (a.choices or "enum" in prop):
        keywords["choices"] = list(a.choices or prop["enum"])
    if a.nargs:
        keywords["nargs"] = a.nargs
    default = a.default
    if default is _SCHEMA and keywords.get("action") == "store_true":
        default = False
    if suppress:
        default = argparse.SUPPRESS  # a group's default leaf: a flag on the group must survive the leaf's parse
    if default is not _SCHEMA:
        keywords["default"] = default
    positional = a.positional if a.positional is not None else (schema_required and a.flag is None)
    if positional:
        return [a.name], keywords
    keywords["dest"] = a.name
    if a.required if a.required is not None else schema_required:
        keywords["required"] = True
    return [a.flag or "--" + a.name.replace("_", "-"), *a.aliases], keywords


def pair(text):
    """`KEY=VALUE` on a command line, split at the first `=`: a match, a value or an option of `tico contacts`."""
    key, sep, value = str(text).partition("=")
    if not sep or not key.strip():
        raise argparse.ArgumentTypeError(f"{text} is not KEY=VALUE")
    return key.strip(), value


def json_value(text):
    """`--content`: any JSON value, read exactly; a plain word that is not JSON is refused."""
    try:
        return json.loads(text)
    except ValueError:
        raise argparse.ArgumentTypeError("--content is JSON, for example '{\"usd\": \"10.00\"}'") from None


def whole(text):
    """A whole number as typed (`14`), on a command line: not `14.0`, `+14` or `1_4`, which `int` would take."""
    if not str(text).isascii() or not str(text).isdigit():
        raise argparse.ArgumentTypeError(f"{text} is not a whole number")
    return int(text)


def _word(value):
    return "null" if value is NULL else str(value).lower() if isinstance(value, bool) else str(value)


def _range(prop):
    low, high = prop.get("minimum"), prop.get("maximum")
    return f"{low}-{high}" if low is not None and high is not None else None


def _fill(parser, command, suppress=False):
    groups = {}
    for members, required in [(m, False) for m in command.exclusive] + [(m, True) for m in command.one_of]:
        groups.update(dict.fromkeys(members, parser.add_mutually_exclusive_group(required=required)))
    arguments = command.arguments(suppress) + command.local_arguments(suppress)
    if unknown := set(groups) - {keywords.get("dest", names[0]) for names, keywords in arguments}:
        raise ValueError(f"{command.path}: {sorted(unknown)} in exclusive or one_of are not its arguments")
    for names, keywords in arguments:
        group = groups.get(keywords.get("dest", names[0]))
        if group is None:
            parser.add_argument(*names, **keywords)
            continue
        keywords.pop("required", None)  # the group says how many; argparse refuses a required member
        if not names[0].startswith("-") and keywords.get("nargs") != "?":
            raise ValueError(f"{command.path}: {names[0]} is a positional in an either-or, so it takes nargs='?'")
        group.add_argument(*names, **keywords)
    parser.set_defaults(fn=command.fn, _spec=command)


def of(args):
    """The Command a parsed line was built from, or None for a command the hand parser still builds. Kept under a
    private dest, so a command's own `--spec` flag (`tico page publish --spec`) cannot shadow it."""
    command = getattr(args, "_spec", None)
    return command if isinstance(command, Command) else None


def add(sub, specs: Iterable[Group | Command], parents=None):
    """Add the groups and commands of `specs`, in their order, under the CLI's top-level subcommands `sub`. `parents`
    maps a group the hand parser still builds (`("tool",)`) to its subcommands, so a spec adds leaves to it."""
    subs, groups, commands = {(): sub, **(parents or {})}, {}, {}
    for spec in specs:
        words = tuple(spec.path.split())
        parent = subs[words[:-1]]
        if isinstance(spec, Group):
            node = parent.add_parser(words[-1], aliases=list(spec.aliases), help=spec.help)
            subs[words] = node.add_subparsers(dest=DESTS[len(words)])
            groups[spec.path] = (spec, node)
        else:
            leaf = parent.add_parser(
                words[-1],
                help=spec.help,
                description=spec.help,
                epilog=f"Example: {spec.example}" if spec.example else None,
                formatter_class=argparse.RawDescriptionHelpFormatter,
            )
            _fill(leaf, spec, suppress=_is_default(spec, specs))
            commands[spec.path] = spec
    for group, node in groups.values():
        if group.default:
            _fill(node, commands[group.default], suppress=True)


def _is_default(command, specs):
    return any(isinstance(s, Group) and s.default == command.path for s in specs)
