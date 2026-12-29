"""Ratchet for the shortcuts that make a check pass without the code being right: fixed sleeps and waits, retries,
raised timeouts, and mocks of our own code in tests. skills/honest-code/SKILL.md says why and what to do instead.

Each rule counts its hits per file. A file's counts live in baselines/landmines/<path>.json, in the layout of
baselines/ruff (scripts/baseline_files.py), and the count of each (file, rule) must equal its baseline:

- above the baseline: every hit in that file is printed with the rule's message, and the check fails;
- below the baseline: the check fails as stale until --write lowers it in the same commit;
- a `ban` rule has no baseline: any hit fails.

    python3 scripts/landmines.py --check                     compare every count with its baseline, and check LESSONS.md
    python3 scripts/landmines.py --check --base origin/main  also fail when a baseline count is higher than on the ref
                                                             (a file git sees as renamed keeps its old path's count,
                                                             and a Core file's imports of a module since moved under
                                                             backend/modules/ leave its core-imports-app count)
    python3 scripts/landmines.py --write                     record today's counts (ban rules are never recorded)
    python3 scripts/landmines.py --lessons                   check skills/honest-code/LESSONS.md alone

Python files are read with tokenize, so a pattern inside a string or a comment is not a hit (rules that need the raw
line say so). There is no inline opt-out: a line a rule should not match is fixed in the rule, with a test case.
A rule the --base ref's copy of this script does not have yet may bring its own baseline: that is how a rule starts.

Four rules hold the architecture rather than the tests (AGENTS.md, "Where new code goes"): Core code in backend/ imports no
Non-Core module, Core imports nothing under backend/modules/ (the Non-Core home; a ban, as every module there registers)
outside backend/app.py, backend/api_routing.py and the demo command (backend/demo/__main__.py), backend/ and clients/
import no more runner_support, and runner_support/ gets no new file. The import rules read import statements token by token (one hit per Non-Core module a
statement imports). The new-file rule compares the tracked paths with the --base ref's tree, so it runs only with
--base, as CI runs it. Two bans keep retired things out: no-flight-in-hub (the flight recorder's tables are made only in
hub.flight.db) and no-tauri (desktop/, Electron, is the one desktop app).

Three more hold the lifespan and the routes, read from the syntax tree with each scope's imports: backend/app.py starts
no raw asyncio task (its loops are lifespan workers), backend/ adds no install(app, ...) / register*(app, ...) closure
that adds routes (a ban: modules build routes on api_routing.router()), and only backend/api_routing.py builds an
APIRouter, subclasses it or calls include_router.

One keeps backend/hubdb.py from growing back: its top-level functions are a ratchet (no-new-hubdb-def), so a new
database helper goes into a domain module (backend/hubdb_<domain>.py) that hubdb re-exports, and each domain moved out
lowers the count. With --base, a function whose name the base's hubdb.py does not have fails too, so deleting one
function cannot pay for a new one.

Three ratchets hold state races a model checker found (docs/dev/formal-verification.md): an UPDATE of jobs keyed by
message_id without attempt_id (read in backend SQL strings and .sql files), HeaderMap .get() of X-Forwarded-For or
Connection in relay-rs/src/ (they may come as several lines: get_all), and a web/src/live/ timer handle assigned again
with no clearTimeout of it just before.

Three hold performance: no eager import.meta.glob over a wildcard in web/src/ (a ban; an exact file list may stay
eager, and web/src/actions/all.ts is tooling), no SELECT * or x.* of a wide table (tasks, messages, bot_files,
fin_feed_txns) in shipped backend SQL strings (a ratchet), and no new useActor/useActors in web/src/features/ and
web/src/conversation/ (a ratchet: they draw again on each agent's turn).

Three hold backend architecture hygiene: no new hand-written CREATE TRIGGER in backend/migrations/ (a ratchet: keep
side effects in Python transactions rather than hidden SQLite triggers), no store.read / read_transaction / transaction
/ mutate called directly inside an async def in shipped backend code (a ratchet: offload SQLite work via
asyncio.to_thread), and no duplicate Viewer / is_admin / is_direct_human helpers outside backend/visibility/ and
backend/auth.py (a ratchet).
"""

import argparse
import ast
import collections
import functools
import io
import json
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

import baseline_files

ROOT = Path(__file__).resolve().parent.parent
LAYOUT = "baselines/landmines"
LESSONS = "skills/honest-code/LESSONS.md"
# This script's own test holds every bad pattern as a fixture.
SELF = {"scripts/landmines.py", "scripts/tests/test_landmines.py"}

# The one deadline poll a test may use when the product exposes no event; its pause is the one allowed sleep.
WAIT_HELPER = "backend/tests/helpers/wait.py"
PY_TEST = re.compile(r"(^|/)(tests/.*\.py|test_[^/]*\.py|conftest\.py)$")
UI_TEST = re.compile(r"^ui/tests/.*\.(cts|ts|cjs|js|mjs)$")


def py_test(path):
    return bool(PY_TEST.search(path))


def py_any(path):
    return path.endswith(".py")


def ui_test(path):
    return bool(UI_TEST.match(path))


def retry_scope(path):
    return (
        py_test(path)
        or ui_test(path)
        or path == "pytest.ini"
        or path.startswith(".github/workflows/")
        or bool(re.match(r"(^|.*/)playwright\.config\.[a-z]+$", path))
    )


def big_t(match):
    return int(match.group(1).replace("_", "")) >= 40_000


# Product areas outside Tico's Core. Core backend code may not import them; they may import Core and each other. Matched
# against the first name under backend/ (a module or a package). Core reaches Finance through backend/area_hooks.py and
# the registries Finance fills (webhook_hooks, rules, custody_hooks). Finance (finance, finance_routes,
# finance_ads_routes, bookkeeper, bills_address; A-4) moved to backend/modules/finance/ and the channel names (calendar_
# to gcal_) to backend/modules/channels/ (C-4c). Their names stay here, so a new file under one of them at the top of
# backend/ is Non-Core too; Core imports of the moved ones are core-imports-module, a ban.
NON_CORE = re.compile(
    r"finance\w*|bookkeeper|bills_address|growth\w*|market\w*|lenses|calendar_\w+|call\w*"
    r"|live_meetings|meeting\w*|mail\w*|email_\w+|letters|postal_mail|slack_\w+|granola_mcp|gcal_\w+"
)


# backend/modules/: the home of Non-Core modules (backend/modules/__init__.py). Every package under it is Non-Core, and
# Core imports none of them: a module registers itself with Core instead. backend/app.py and backend/api_routing.py are
# where that registration happens, and backend/demo/__main__.py is the `python -m backend.demo` command, so those three
# Core files may import from backend/modules/.
MODULES = "modules"
MODULE_REGISTRARS = {"backend/app.py", "backend/api_routing.py", "backend/demo/__main__.py"}
APP_RULE = "core-imports-app"


def py_prod(path):
    """Shipped Python: not under a tests/ folder and not a conftest.py. A module named test_*.py elsewhere ships
    (backend/test_receipts.py)."""
    return path.endswith(".py") and "/tests/" not in f"/{path}" and path.rsplit("/", 1)[-1] != "conftest.py"


def core_backend(path):
    """Core's own backend code: a backend/ Python file, not a test, outside every Non-Core module and package."""
    parts = path.split("/")
    return (
        len(parts) >= 2
        and parts[0] == "backend"
        and py_prod(path)
        and parts[1] != MODULES
        and not NON_CORE.fullmatch(parts[1].removesuffix(".py"))
    )


def core_without_registrars(path):
    return core_backend(path) and path not in MODULE_REGISTRARS


def runner_support_source(path):
    return path.startswith("runner_support/") and "/tests/" not in path and not py_test(path)


@functools.lru_cache(maxsize=1)
def python_tokens(text):
    """`text` as a list of Python tokens, or None when it does not tokenize. The rules run file by file, so the several
    that read a file's tokens share one pass over it."""
    try:
        return list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return None


@functools.lru_cache(maxsize=1)  # the import rules run one after another on a file, so they share one read
def import_statements(text):
    """(statement index, line number, dotted target) for each name a Python file imports, read token by token so a string,
    a comment and a multi-line `from . import (...)` are read as Python reads them. A relative target keeps its leading
    dots ("..mail" from `from .. import mail`); resolve() makes it absolute."""
    out = []
    tokens = [
        t
        for t in python_tokens(text) or ()
        if t.type not in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT)
    ]
    statement, index = [], 0
    for tok in [*tokens, None]:
        if (
            tok is None
            or tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER)
            or (tok.type == tokenize.OP and tok.string in ";:")
        ):
            if statement and statement[0].type == tokenize.NAME and statement[0].string in ("import", "from"):
                out += [(index, statement[0].start[0], target) for target in _targets(statement)]
            statement, index = [], index + 1
            continue
        statement.append(tok)
    return out


def _dotted(words):
    """Split `words` (strings of one import clause) into dotted names separated by commas, dropping `as x` aliases."""
    names, current, skip = [], "", False
    for word in [*words, ","]:
        if word == ",":
            if current:
                names.append(current)
            current, skip = "", False
        elif word == "as":
            skip = True
        elif not skip and word not in "()":
            current += word
    return names


def _targets(statement):
    words = [t.string for t in statement]
    if words[0] == "import":
        return _dotted(words[1:])
    if "import" not in words:
        return []
    split = words.index("import")
    module = "".join(words[1:split])
    names = _dotted(words[split + 1 :])
    if names == ["*"] or not names:
        return [module]
    joiner = "" if module.endswith(".") else "."
    return [f"{module}{joiner}{name}" for name in names]


def resolve(path, target):
    """The absolute dotted name of `target`, imported by the file at `path` (`..mail` in backend/entities/x.py is
    backend.mail)."""
    level = len(target) - len(target.lstrip("."))
    if not level:
        return target
    package = path.split("/")[:-1]
    base = package[: len(package) - (level - 1)] if level > 1 else package
    rest = target[level:]
    return ".".join([*base, rest] if rest else base)


def imports_matching(path, text, wanted):
    """The line numbers of `path`'s import statements, one per distinct module `wanted` maps an absolute target to."""
    lines, seen = [], set()
    for index, number, target in import_statements(text):
        key = wanted(resolve(path, target).split("."))
        if key is not None and (index, key) not in seen:
            seen.add((index, key))
            lines.append(number)
    return lines


def non_core_module(parts):
    if len(parts) < 2 or parts[0] != "backend" or not NON_CORE.fullmatch(parts[1]):
        return None
    return parts[1]


def core_imports_app(path, text):
    return imports_matching(path, text, non_core_module)


def module_package(parts):
    """The package under backend/modules/ an absolute import target names ("support" for backend.modules.support.x),
    or "modules" for backend.modules itself."""
    if len(parts) < 2 or parts[:2] != ["backend", MODULES]:
        return None
    return parts[2] if len(parts) > 2 else MODULES


def core_imports_module(path, text):
    """A registrar (MODULE_REGISTRARS) may import every module it registers. Every other Core file counts them all."""
    if path in MODULE_REGISTRARS:
        return []
    return imports_matching(path, text, module_package)


FINANCE = "finance"


def module_outside_finance(path):
    """Shipped Python under backend/modules/ that is not Finance's own package (backend/modules/finance/)."""
    parts = path.split("/")
    return len(parts) >= 3 and parts[:2] == ["backend", MODULES] and parts[2] != FINANCE and py_prod(path)


def module_imports_finance(path, text):
    """Each import of Finance's package (backend/modules/finance/ or anything in it), eager or inside a function."""
    return imports_matching(path, text, lambda parts: FINANCE if parts[:3] == ["backend", MODULES, FINANCE] else None)


def runner_support_imports(path, text):
    return imports_matching(path, text, lambda parts: parts[0] if parts[0] == "runner_support" else None)


# The flight recorder's tables live in their own file, hub.flight.db (backend/flight.py), not in hub.sqlite. The
# baseline is written from what the migrations made, so it is left to them.
FLIGHT_SCHEMA = "backend/flight.py"
FLIGHT_SHIPPED = {"backend/migrations/baseline.sql"}
_FLIGHT_TABLE = r"""(?:["'`\[]?main["'`\]]?\s*\.\s*)?["'`\[]?flight_\w"""
# Read over the whole file, so a statement split over lines is one statement; a trigger's ON is looked for within its
# statement (no `;`) and its first 300 characters.
FLIGHT_IN_HUB = re.compile(
    rf"\bCREATE\s+(?:(?:TEMP|TEMPORARY|VIRTUAL)\s+)?(?:TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?{_FLIGHT_TABLE}"
    rf"|\bALTER\s+TABLE\s+{_FLIGHT_TABLE}"
    rf"|\bRENAME\s+TO\s+{_FLIGHT_TABLE}"
    rf"""|\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"[^"]*"|'[^']*'|`[^`]*`|\[[^\]]*\]|[\w.])+\s+ON\s+{_FLIGHT_TABLE}"""
    rf"|\bCREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TRIGGER\b[^;]{{0,300}}?\bON\s+{_FLIGHT_TABLE}",
    re.I,
)
SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
# In Python a comment sits inside one string, so it holds no quote: a glob's `/*` in one string and `*/` in a later one
# are not a comment hiding the code between them, and a `--` ends at its string's end or an escaped `\n` too.
PY_SQL_COMMENT = re.compile(r"""--(?:(?!\\n)[^\n"'])*|/\*[^"']*?\*/""")


def hub_schema(path):
    """Where hub.sqlite's tables are made: SQL files and the server's Python, outside tests and the flight file."""
    if "/tests/" in f"/{path}" or path == FLIGHT_SCHEMA or path in FLIGHT_SHIPPED:
        return False
    return path.endswith(".sql") or (path.startswith("backend/") and py_prod(path))


def flight_in_hub(path, text):
    """The line each statement that makes or changes a flight_* table starts on. The whole file is read as written (the
    SQL sits in Python strings, often over several lines), with Python's # comments and SQL's -- and /* */ comments
    blanked in place, so line numbers hold. A DROP is not a hit: it is how the old tables leave hub.sqlite."""
    if path.endswith(".py"):
        lines = text.splitlines(keepends=True)
        tokens = python_tokens(text)
        if tokens is None:
            lines = [line if not line.lstrip().startswith("#") else "\n" for line in lines]
        for tok in tokens or ():
            if tok.type == tokenize.COMMENT:
                (row, start), (_, end) = tok.start, tok.end
                lines[row - 1] = lines[row - 1][:start] + " " * (end - start) + lines[row - 1][end:]
        text = "".join(lines)
    comment = PY_SQL_COMMENT if path.endswith(".py") else SQL_COMMENT
    text = comment.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
    if path.endswith(".py"):
        text = re.sub(r"\\[nrt]", "  ", text)  # a string's escaped newline separates words as the real one does
    return [text.count("\n", 0, m.start()) + 1 for m in FLIGHT_IN_HUB.finditer(text)]


# The Tauri app (app/) is gone; desktop/ (Electron) is the one desktop app. History stays: changelogs and plans here,
# and, outside the scope, the lessons and runner-rs/src/worktrees.rs, whose Tauri line is about customers' repositories.
TAURI_ROOTS = ("app/", "docs/", "scripts/", "backend/", "clients/", "desktop/", "web/", ".github/workflows/")
TAURI_BUILD = re.compile(
    r"tauri[.-](?:conf|override|apps|action|cli|build|plugin|bundler|runtime|utils)|cargo(?:\s+|-)tauri|src-tauri", re.I
)
# In a Cargo.toml: `tauri = ...`, `"tauri" = ...`, a `[...dependencies.tauri]` table (a target's included, however its
# cfg is quoted), or a renamed `x = { package = "tauri" }`.
TAURI_CRATE = re.compile(
    r"""^\s*["']?tauri["']?\s*=|^\s*\[.*\bdependencies\s*\.\s*["']?tauri["']?\s*\]|\bpackage\s*=\s*["']tauri["']"""
)
TAURI_WORD = re.compile(r"(?<![a-z])tauri", re.I)


def tauri_scope(path):
    name = path.rsplit("/", 1)[-1]
    if name.upper().startswith("CHANGELOG") or path.startswith("docs/plans/"):
        return False
    return (
        bool(TAURI_WORD.search(path))
        or path.startswith(TAURI_ROOTS)
        or ("/" not in path and path.endswith(".md"))
        or name in ("Cargo.toml", "package.json")
    )


def tauri_lines(path, text):
    """A file named for Tauri is a hit on its line 1. In any file a Tauri build input (its config, crates, npm packages,
    CLI or action) is a hit on every line; in a Markdown page or a workflow the word itself is, a workflow's comment
    lines aside (desktop.yml's header recalls the Tauri app)."""
    if TAURI_WORD.search(path):
        return [1]
    word = path.endswith(".md") or path.startswith(".github/workflows/")
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        prose = word and not (path.endswith((".yml", ".yaml")) and line.lstrip().startswith("#"))
        crate = path.endswith(".toml") and TAURI_CRATE.search(line)
        if TAURI_BUILD.search(line) or crate or (prose and TAURI_WORD.search(line)):
            found.append(number)
    return found


@functools.lru_cache(maxsize=1)
def parsed(text):
    """`text` as a Python syntax tree, or None when it does not parse. A string or a comment is never code here, a
    one-line suite (`if x: import y; y()`) is read as Python reads it, and the rules that read a file's tree run one
    after another on it, so they share one parse."""
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


class Bindings(ast.NodeVisitor):
    """What each name means in each scope: `wanted[(module, name)]` for a `from <module> import <name> [as x]`, and
    None for any other binding (an assignment, a parameter, a def, another import), so a name bound in one function
    never colours another, and a local name hides a module-level import of the same name. `calls` and `classes` are
    each call and class with the scope it is read in: a def's or a class's body in its own scope, its decorators,
    defaults, annotations and bases in the scope around it."""

    def __init__(self, tree, wanted):
        self.wanted = wanted
        self.scopes = {tree: {}}  # scope node -> {name: meaning}
        self.parent = {tree: None}  # scope node -> enclosing scope node (a class scope is skipped, as Python skips it)
        self.stack = [tree]
        self.calls, self.classes = [], []
        for statement in tree.body:
            self.visit(statement)

    def bind(self, name, meaning=None):
        table = self.scopes[self.stack[-1]]
        if table.get(name) is None:
            table[name] = meaning

    def enter(self, node, outer, inner, args=None):
        for child in outer:
            if child is not None:
                self.visit(child)
        enclosing = [scope for scope in self.stack if not isinstance(scope, ast.ClassDef)]
        self.parent[node] = enclosing[-1]
        self.scopes[node] = {}
        self.stack.append(node)
        if args is not None:
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None:
                    self.bind(arg.arg)
        for child in inner:
            self.visit(child)
        self.stack.pop()

    @staticmethod
    def outside(args):
        every = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        return [*args.defaults, *args.kw_defaults, *(a.annotation for a in every if a is not None)]

    def visit_FunctionDef(self, node):
        self.bind(node.name)
        self.enter(node, [*node.decorator_list, *self.outside(node.args), node.returns], node.body, node.args)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        self.enter(node, self.outside(node.args), [node.body], node.args)

    def visit_ClassDef(self, node):
        self.bind(node.name)
        self.classes.append((node, self.stack[-1]))
        self.enter(node, [*node.decorator_list, *node.bases, *node.keywords], node.body)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            self.bind(
                alias.asname or alias.name, self.wanted.get((node.module if not node.level else None, alias.name))
            )

    def visit_Import(self, node):
        for alias in node.names:
            self.bind(alias.asname or alias.name.split(".")[0])

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Store):
            self.bind(node.id)

    def visit_Call(self, node):
        self.calls.append((node, self.stack[-1]))
        self.generic_visit(node)

    def visit_ListComp(self, node):
        """A comprehension is a scope of its own: its targets never rebind the enclosing scope's names, and only its
        first iterable is read outside it."""
        first, *rest = node.generators
        self.visit(first.iter)
        inner = [first.target, *first.ifs]
        for more in rest:
            inner += [more.target, more.iter, *more.ifs]
        inner += [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        self.enter(node, [], inner)

    visit_SetComp = visit_GeneratorExp = visit_DictComp = visit_ListComp

    def visit_AsyncWith(self, node):
        """`async with asyncio.TaskGroup() as g` (or a TaskGroup imported under any name) binds g, in this scope only,
        to a group that waits for its tasks when it exits."""
        for item in node.items:
            self.visit(item.context_expr)
            func = item.context_expr.func if isinstance(item.context_expr, ast.Call) else None
            group = (isinstance(func, ast.Attribute) and func.attr == "TaskGroup") or (
                isinstance(func, ast.Name) and self.meaning(self.stack[-1], func.id) == "TaskGroup"
            )
            if group and isinstance(item.optional_vars, ast.Name):
                self.scopes[self.stack[-1]][item.optional_vars.id] = "TaskGroup"
            elif item.optional_vars is not None:
                self.visit(item.optional_vars)
        for statement in node.body:
            self.visit(statement)

    def meaning(self, scope, name):
        """What `name` means where `scope` reads it: the innermost scope that binds it decides."""
        while scope is not None:
            if name in self.scopes[scope]:
                return self.scopes[scope][name]
            scope = self.parent[scope]
        return None


ASYNCIO = {
    ("asyncio", "create_task"),
    ("asyncio", "ensure_future"),
    ("asyncio.tasks", "create_task"),
    ("asyncio.tasks", "ensure_future"),
}
TASK_GROUPS = {("asyncio", "TaskGroup"), ("asyncio.taskgroups", "TaskGroup")}


def lifespan_tasks(path, text):
    """Raw tasks: `asyncio.create_task(`, `loop.create_task(`, `asyncio.ensure_future(`, and a call of a name imported
    from asyncio in the scope that calls it. The app's own `create_task(...)` (it creates a Tico task) is not one, nor
    a TaskGroup's `group.create_task(...)`."""
    tree = parsed(text)
    if tree is None:
        return []
    names = Bindings(tree, {**dict.fromkeys(ASYNCIO, "asyncio"), **dict.fromkeys(TASK_GROUPS, "TaskGroup")})
    lines = []
    for node, scope in names.calls:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("create_task", "ensure_future"):
            receiver = func.value.id if isinstance(func.value, ast.Name) else None
            if receiver is None or names.meaning(scope, receiver) != "TaskGroup":
                lines.append(node.lineno)
        elif isinstance(func, ast.Name) and names.meaning(scope, func.id) == "asyncio":
            lines.append(node.lineno)
    return sorted(lines)


INSTALLER = re.compile(r"_?(install|register)\w*")
INSTALLER_DEF = re.compile(r"\bdef\s+_?(install|register)")  # a file without one needs no parse
# What an installer calls on the app to add a route: `@app.get(...)`, `app.add_api_route(...)`, `app.mount(...)`.
ROUTE_CALLS = frozenset(
    "get post put patch delete options head trace api_route route websocket websocket_route add_api_route add_route "
    "add_websocket_route add_api_websocket_route mount include_router".split()
)


def _first_parameter(func, method):
    args = func.args
    positional = [*args.posonlyargs, *args.args]
    static = any(getattr(d, "id", None) == "staticmethod" for d in func.decorator_list)
    if method and not static and positional:
        positional = positional[1:]  # self or cls, however it is named or typed
    if positional:
        return positional[0].arg
    return args.kwonlyargs[0].arg if args.kwonlyargs else None


def _includes_on_app(node):
    """`api_routing.include(app, router)` or an imported `include(app, router)`: the routing helper adding routes."""
    func = node.func
    named = (
        isinstance(func, ast.Attribute) and func.attr == "include" and getattr(func.value, "id", None) == "api_routing"
    ) or (isinstance(func, ast.Name) and func.id == "include")
    return named and bool(node.args) and isinstance(node.args[0], ast.Name) and node.args[0].id == "app"


def _adds_routes(func):
    """Whether `func`'s body (nested defs and their decorators included, its own decorators not) calls a route method on
    `app`, or hands `app` to the routing helper's include."""
    body = (node for statement in func.body for node in ast.walk(statement))  # not its own decorators
    for node in body:
        if isinstance(node, ast.Call) and _includes_on_app(node):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ROUTE_CALLS:
            root = node.func.value
            while isinstance(root, ast.Attribute):
                root = root.value  # app.router.add_api_route
            if isinstance(root, ast.Name) and root.id == "app":
                return True
    return False


def install_closures(path, text):
    """The line of each `def [_]install*(app, ...)` / `def [_]register*(app, ...)` that adds a route to `app`; in a
    method, `app` is first after self or cls, and a keyword-only `app` counts when nothing comes before it. An installer
    that only adds middleware, or a `register(app: str)` that adds no route, is not one."""
    if not INSTALLER_DEF.search(text):
        return []
    tree = parsed(text)
    if tree is None:
        return []
    methods = {
        id(node)
        for owner in ast.walk(tree)
        if isinstance(owner, ast.ClassDef)
        for node in owner.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and INSTALLER.fullmatch(node.name)
        and _first_parameter(node, id(node) in methods) == "app"
        and _adds_routes(node)
    )


ROUTER_IMPORTS = {(module, "APIRouter"): "APIRouter" for module in ("fastapi", "fastapi.routing")}


def _is_router(node, scope, names):
    if isinstance(node, ast.Attribute):
        return node.attr == "APIRouter"
    if isinstance(node, ast.Name):
        meaning = names.meaning(scope, node.id)
        return meaning == "APIRouter" or (node.id == "APIRouter" and meaning is None)
    return False


def bare_routers(path, text):
    """`APIRouter(` however it is reached (`fastapi.APIRouter(`, an alias imported from fastapi or fastapi.routing), a
    class built on APIRouter (its routes are plain APIRoutes too), and `x.include_router(`."""
    if "APIRouter" not in text and "include_router" not in text:
        return []  # neither can be reached without its name in the file
    tree = parsed(text)
    if tree is None:
        return []
    names = Bindings(tree, ROUTER_IMPORTS)
    lines = [
        node.lineno
        for node, scope in names.calls
        if _is_router(node.func, scope, names)
        or (isinstance(node.func, ast.Attribute) and node.func.attr == "include_router")
    ]
    lines += [node.lineno for node, scope in names.classes if any(_is_router(b, scope, names) for b in node.bases)]
    return sorted(lines)


HUBDB = "backend/hubdb.py"
# Module-level statements whose bodies are still module scope: a def under `if`, `try` or `with` at the top is top-level.
MODULE_BLOCKS = (ast.If, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While, ast.Match)


def _hubdb_def_nodes(text):
    """Each module-level `def` / `async def` node in `text`, under a top-level `if`/`try`/`with` too."""
    tree = parsed(text)
    if tree is None:
        return []
    nodes, todo = [], list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nodes.append(node)
        elif isinstance(node, MODULE_BLOCKS):
            for name in ("body", "orelse", "finalbody", "handlers", "cases"):
                todo.extend(getattr(node, name, ()))
        elif isinstance(node, (ast.ExceptHandler, ast.match_case)):
            todo.extend(node.body)
    return sorted(nodes, key=lambda node: node.lineno)


def hubdb_defs(path, text):
    """The def line of each module-level `def` / `async def` in hubdb.py, under a top-level `if`/`try`/`with` too. A
    method, a nested function and a re-exported name (`from .hubdb_x import f`, `f = mod.f`) are not one."""
    return [node.lineno for node in _hubdb_def_nodes(text)]


def new_hubdb_defs(root, base):
    """One problem per module-level function in hubdb.py whose name the tree at the merge base of HEAD and `base` does
    not have (or `base` itself when there is none), so deleting one function cannot pay for a new one under the count.
    A function kept, moved within the file or deleted is not new; nor is one main added after the branch point."""
    file = root / HUBDB
    if not file.is_file():
        return []
    fork = baseline_files.git(root, "merge-base", "HEAD", base)
    tree = fork.stdout.strip() if fork.returncode == 0 and fork.stdout.strip() else base
    before = baseline_files.show_at(root, tree, HUBDB)
    if before is None:
        return []
    old = {node.name for node in _hubdb_def_nodes(before)}
    text = file.read_text(encoding="utf-8")
    raw = text.splitlines()
    rule = BY_ID["no-new-hubdb-def"]
    return [
        f"no-new-hubdb-def: {HUBDB}:{node.lineno}: {raw[node.lineno - 1].strip()} is new (not in {base}). {rule.text()}"
        for node in _hubdb_def_nodes(text)
        if node.name not in old
    ]


# Three state races a model checker found (docs/dev/formal-verification.md, formal/), each a one-line shape a reader misses.
#
# A job row moves from one attempt to the next while the message it answers stays the same, so an UPDATE of jobs keyed
# by message_id alone also rewrites the job a newer attempt now runs: a late completion of attempt 1 marked attempt 2's
# running job completed (ExecutionSteerAndClaim.tla, NoLiveJobClobber). Read in SQL text: a Python string (an f-string's
# holes read as ?) in shipped backend code, or a .sql file under backend/.
JOBS_UPDATE = re.compile(r'\bUPDATE\s+(?:jobs\b|"jobs")', re.I)
JOBS_WHERE = re.compile(r"\bWHERE\b(.*)", re.I | re.S)
# The key, bare or qualified (jobs.message_id, j.message_id); a trigger's NEW.message_id or OLD.message_id is a value.
JOBS_KEY = re.compile(r'(?<![.\w"])(?:"?(\w+)"?\.)?"?message_id\b', re.I)
# What makes the statement safe is a conjunct the whole WHERE requires: the attempt that owns the job, or
# state='queued' (a queued job belongs to no attempt yet: a requeue clears attempt_id). One inside an OR, a
# parenthesised OR, or a comment guards nothing.
JOBS_GUARD = re.compile(
    r"""(?:"?\w+"?\.)?"?attempt_id"?\s*(?:=|\bIS\b(?!\s+NOT\b)|\bIN\b)(?!\s*(?:"?\w+"?\.)?"?attempt_id\b)"""
    r"""|(?:"?\w+"?\.)?"?state"?\s*=\s*'queued'\s*(?:$|\b(?:RETURNING|ORDER|LIMIT)\b)""",
    re.I | re.S,
)


def jobs_sql_scope(path):
    return path.startswith("backend/") and (py_prod(path) or (path.endswith(".sql") and "/tests/" not in path))


def _conjuncts(clause):
    """The parts of a WHERE clause joined by AND at the top level, each with its outer parentheses taken off, or None
    when an OR sits at the top level (then no one part is required)."""
    parts, depth, start, quoted, i = [], 0, 0, False, 0
    while i < len(clause):
        ch = clause[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch in "()":
            depth += 1 if ch == "(" else -1
        elif not quoted and depth == 0:
            word = re.match(r"\b(AND|OR)\b", clause[i:], re.I) if (i == 0 or not clause[i - 1].isalnum()) else None
            if word and word.group(1).upper() == "OR":
                return None
            if word:
                parts.append(clause[start:i])
                start = i = i + 3
                continue
        i += 1
    parts.append(clause[start:])
    out = []
    for part in parts:
        part = part.strip()
        inner = _conjuncts(part[1:-1]) if _wrapped(part) else None
        # A parenthesised AND requires each of its parts; one holding an OR stays whole and guards nothing.
        out.extend(inner if inner is not None else [part])
    return out


def _wrapped(part):
    """Whether one pair of parentheses encloses all of `part`."""
    if not (part.startswith("(") and part.endswith(")")):
        return False
    depth, quoted = 0, False
    for i, ch in enumerate(part):
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch in "()":
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return i == len(part) - 1
    return False


def _statement_end(sql, start):
    """The offset of the `;` that ends the statement at `start`, outside quoted text, or len(sql)."""
    quoted = False
    for i in range(start, len(sql)):
        if sql[i] == "'":
            quoted = not quoted
        elif sql[i] == ";" and not quoted:
            return i
    return len(sql)


def _without_subqueries(clause):
    """`clause` with each parenthesised SELECT blanked: its columns are the subquery's, not the update's."""
    out = list(clause)
    for match in re.finditer(r"\(\s*SELECT\b", clause, re.I):
        depth, i = 0, match.start()
        while i < len(clause):
            depth += {"(": 1, ")": -1}.get(clause[i], 0)
            if depth == 0:
                break
            i += 1
        for j in range(match.start() + 1, i):
            if out[j] != "\n":
                out[j] = " "
    return "".join(out)


def _blank_sql_comments(sql, double_quotes=False):
    """`sql` as code alone, line breaks kept: each comment outside quoted text turned to spaces, and the text of each
    '...' literal too (its quotes kept), so a `--`, `;`, `(` or WHERE in a literal is text. 'queued' stays: the guard
    reads it. With `double_quotes`, double-quoted identifiers (`"..."`) are blanked too."""
    out, i, quote = list(sql), 0, None
    while i < len(sql):
        ch = sql[i]
        if quote:
            if ch == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    if (quote == "'" or double_quotes) and ch != "\n":
                        out[i] = out[i + 1] = " "
                    i += 2
                    continue
                quote = None
            elif (quote == "'" or double_quotes) and ch != "\n":
                out[i] = " "
        elif ch == "'" and sql.startswith("'queued'", i):
            i += len("'queued'")
            continue
        elif ch in "'\"":
            quote = ch
        elif sql.startswith("--", i) or sql.startswith("/*", i):
            end = sql.find("\n", i) if ch == "-" else sql.find("*/", i + 2)
            end = len(sql) if end < 0 else end + (0 if ch == "-" else 2)
            for j in range(i, end):
                if out[j] != "\n":
                    out[j] = " "
            i = end
            continue
        i += 1
    return "".join(out)


def _jobs_offsets(sql):
    """The offset of each `UPDATE jobs` statement in `sql` whose WHERE names message_id and requires neither the
    attempt nor state='queued' (SQL comments read as blanks)."""
    if "UPDATE" not in sql.upper():  # nearly every string: blanking comments never makes the word
        return []
    sql = _blank_sql_comments(sql)
    found = []
    for match in JOBS_UPDATE.finditer(sql):
        where = JOBS_WHERE.search(sql[match.end() : _statement_end(sql, match.end())])
        clause = _without_subqueries(where.group(1) if where else "")
        if not any((key.group(1) or "").upper() not in ("NEW", "OLD") for key in JOBS_KEY.finditer(clause)):
            continue
        parts = _conjuncts(clause) or []
        if not any(JOBS_GUARD.match(part) for part in parts):
            found.append(match.start())
    return found


@functools.lru_cache(maxsize=1)  # the SQL rules run one after another on parsed()'s tree, so they share one walk
def _sql_strings(tree):
    """(line, text) of each string in the tree that is not a docstring; an f-string is one string, its holes as ?."""
    docs, inner, out = set(), set(), []
    nodes = list(ast.walk(tree))
    for node in nodes:
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body:
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
        if isinstance(node, ast.JoinedStr):
            inner.update(id(value) for value in node.values)
    left_out = docs | inner
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in left_out:
            out.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "?" for v in node.values)
            out.append((node.lineno, text))
    return out


def jobs_by_message(path, text):
    """The line each such statement starts on."""
    if path.endswith(".sql"):
        sql = _blank_sql_comments(text)
        return [sql.count("\n", 0, at) + 1 for at in _jobs_offsets(sql)]
    tree = parsed(text)
    if tree is None:
        return []
    return sorted(line + value.count("\n", 0, at) for line, value in _sql_strings(tree) for at in _jobs_offsets(value))


# A proxy may send X-Forwarded-For and Connection as several header lines; HeaderMap::get reads only the first, so a
# client's own first line hides the proxy's address and a second Connection line's hop headers go through. Read every
# line with get_all (FV-3).
RELAY_SINGLE_GET = re.compile(
    r"""\.get\(\s*(?:"(?i:x-forwarded-for|connection)"|(?:\w+::)*(?:X_FORWARDED_FOR|CONNECTION)\b)"""
)


# A JS/TS or Rust block comment: blanked, line breaks kept, before a scan for calls it may hold as text.
JS_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def relay_source(path):
    return path.startswith("relay-rs/src/") and path.endswith(".rs")


def relay_gets(path, text):
    """The line each single-value read starts on, read across line breaks (rustfmt wraps long calls)."""
    joined = "\n".join(script_lines(JS_BLOCK_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)))
    return sorted({joined.count("\n", 0, m.start()) + 1 for m in RELAY_SINGLE_GET.finditer(joined)})


# A timer handle assigned again while the old timer may still be pending leaves the old one running: it fires after
# stopLive() and opens a second stream (LiveStream.tla, AtMostOneRetryTimer). The assignment, which may wrap after its
# `=`, needs a clearTimeout of the same handle that always runs first: a statement of its own at the assignment's
# indent within LIVE_CLEAR_LINES lines above it with no line between at a smaller indent (that would be a block the
# clear sat in), or first on the assignment's own line. `if (x) clearTimeout(t)` may not run. A const or let is a new
# handle, not a hit.
LIVE_TIMER = re.compile(
    r"(?<![\w.])(?<!const )(?<!let )(?<!var )(\w*[Tt]imer)\s*=\s*(?:(?:window|globalThis)\.)?setTimeout\("
)
LIVE_CLEAR_LINES = 3


def live_source(path):
    return path.startswith("web/src/live/") and path.endswith((".ts", ".tsx")) and ".test." not in path


def _indent(line):
    return len(line) - len(line.lstrip())


def live_timers(path, text):
    # A clear inside a block comment never runs: blank whole block comments first, keeping the line count.
    lines = script_lines(JS_BLOCK_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text))
    joined = "\n".join(lines)
    found = set()
    for match in LIVE_TIMER.finditer(joined):
        number = joined.count("\n", 0, match.start()) + 1
        line = lines[number - 1]
        clear = re.compile(rf"^\s*clearTimeout\(\s*{re.escape(match.group(1))}\s*\);?\s*$")
        # An earlier assignment of the same handle in between: the clear above it covered that one, not this.
        reassigned = re.compile(rf"(?<![\w.]){re.escape(match.group(1))}\s*=(?!=)")
        if clear.match(joined[joined.rfind("\n", 0, match.start()) + 1 : match.start()]):
            continue
        own, cleared = _indent(line), False
        for back in range(number - 2, max(-1, number - 2 - LIVE_CLEAR_LINES), -1):
            above = lines[back]
            if clear.match(above) and _indent(above) == own:
                cleared = True
                break
            # An await between them lets another call of the function clear and set the handle in the gap.
            if reassigned.search(above) or re.search(r"\bawait\b", above):
                break
            if above.strip() and _indent(above) < own:
                break
        if not cleared:
            found.add(number)
    return sorted(found)


# Three performance shapes, each one an audit found slowing a live install and fixed site by site.
#
# An eager import.meta.glob over a wildcard puts every file it matches into the bundle the app loads before its first
# paint. An exact list of files is a static import by another name and may stay eager (the actions the app needs in
# the press that asks, the search providers ready the moment search opens). web/src/actions/all.ts is tooling only.
EAGER_GLOB_TOOLING = "web/src/actions/all.ts"
GLOB_CALL = re.compile(r"\bimport\.meta\.glob\b")
JS_STRING = re.compile(r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""")
GLOB_WILDCARD = re.compile(r"[*?{\[]")
EAGER_TRUE = re.compile(r"\beager\s*:\s*true\b")


def eager_glob_scope(path):
    return (
        path.startswith("web/src/")
        and path.endswith((".ts", ".tsx"))
        and ".test." not in path
        and path != EAGER_GLOB_TOOLING
    )


def _call_arguments(text, start):
    """The top-level arguments of the call whose `(` is the first one at or after `start`, as source text, and the
    offset just past its `)`; strings are skipped whole, so a `,` or `)` in a path is text."""
    open_at = text.find("(", start)
    if open_at < 0:
        return [], len(text)
    args, depth, begin, i = [], 0, open_at + 1, open_at
    while i < len(text):
        quoted = JS_STRING.match(text, i) if text[i] in "'\"`" else None
        if quoted:
            i = quoted.end()
            continue
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append(text[begin:i])
                return [arg for arg in args if arg.strip()], i + 1
        elif ch == "," and depth == 1:
            args.append(text[begin:i])
            begin = i + 1
        i += 1
    return [arg for arg in args if arg.strip()], len(text)


# After one of these a `/` starts a regular expression, not a division.
JS_BEFORE_REGEX = frozenset("(,=:[!&|?{};+-*%<>~^")
JS_REGEX_WORDS = frozenset("return typeof case in of delete void throw new yield await else do".split())
JS_WORD = re.compile(r"[\w$]+")


def _blank_js_comments(text, strings=False):
    """`text` with each // and /* */ comment turned to spaces, line breaks kept, and with `strings` the text of each
    string, template literal and regular expression too (quotes and a template's ${...} code kept), so what is left is
    code alone. Read as a small lexer: a glob's own path ('/src/*/x.ts') holds a `/*` that is text, a regular
    expression may hold a quote or a backtick, and a template literal holds code in its holes."""
    out, n = list(text), len(text)

    def blank(a, b):
        for j in range(a, b) if strings else ():
            if out[j] != "\n":
                out[j] = " "

    def template(i):
        """From inside a template literal at `i`: the offset after its closing backtick, or after the `${` of a hole
        (pushed on `holes`)."""
        begin = i
        while i < n:
            if text[i] == "\\":
                i += 2
            elif text[i] == "`":
                blank(begin, i)
                return i + 1
            elif text.startswith("${", i):
                blank(begin, i)
                holes.append(0)
                return i + 2
            else:
                i += 1
        blank(begin, n)
        return n

    holes, last, i = [], "", 0  # holes: brace depth in each open template hole; last: the code token before i
    while i < n:
        ch = text[i]
        if ch in "{}" and holes:
            if ch == "}" and holes[-1] == 0:
                holes.pop()
                i, last = template(i + 1), "a"
                continue
            holes[-1] += 1 if ch == "{" else -1
        if text.startswith("//", i) or text.startswith("/*", i):
            line = text[i + 1] == "/"
            end = text.find("\n", i) if line else text.find("*/", i + 2)
            end = n if end < 0 else end + (0 if line else 2)
            for j in range(i, end):
                if out[j] != "\n":
                    out[j] = " "
            i = end
        elif ch == "`":
            i, last = template(i + 1), "a"
        elif ch in "'\"":
            quoted = JS_STRING.match(text, i)
            if quoted:  # an apostrophe in JSX text closes nothing on its line: it is text
                blank(i + 1, quoted.end() - 1)
                i, last = quoted.end(), "a"
            else:
                i += 1
        elif ch == "/" and (last in JS_BEFORE_REGEX or last in JS_REGEX_WORDS or not last) and text[i - 1] != "<":
            j, in_class = i + 1, False
            while j < n and text[j] != "\n" and (text[j] != "/" or in_class):
                in_class = (in_class or text[j] == "[") and text[j] != "]"
                j += 2 if text[j] == "\\" else 1
            if j < n and text[j] == "/" and text[i + 1] != ">":
                blank(i + 1, j)
                i, last = j + 1, "a"
            else:
                i, last = i + 1, ch
        elif word := JS_WORD.match(text, i):
            i, last = word.end(), word.group()
        else:
            last = last if ch.isspace() else ch
            i += 1
    return "".join(out)


def eager_globs(path, text):
    """The line of each `import.meta.glob(patterns, { eager: true })` whose patterns (a string or an array of them,
    over any number of lines) hold a wildcard; a `!` pattern only takes files away. Comments and strings are not code:
    a call is found in the code alone and its patterns read where only the comments are blanked (same offsets)."""
    if "import.meta.glob" not in text:  # nearly every file
        return []
    joined = _blank_js_comments(text)
    found = set()
    for match in GLOB_CALL.finditer(_blank_js_comments(text, strings=True)):
        args, _ = _call_arguments(joined, match.end())
        if len(args) < 2 or not EAGER_TRUE.search(",".join(args[1:])):
            continue
        patterns = [s.group()[1:-1] for s in JS_STRING.finditer(args[0])]
        if any(GLOB_WILDCARD.search(p) for p in patterns if not p.startswith("!")):
            found.add(joined.count("\n", 0, match.start()) + 1)
    return sorted(found)


# The tables whose rows carry large text and JSON (a message's body and refs, a task's checkpoint, a file's text, a
# bank line's raw payload): `*` on one reads every column of every row the query touches.
WIDE_TABLES = frozenset({"tasks", "messages", "bot_files", "fin_feed_txns"})
SQL_SELECT = re.compile(r"\bSELECT\b", re.I)
SQL_FROM_END = re.compile(r"\b(?:WHERE|GROUP|ORDER|LIMIT|HAVING|WINDOW|UNION|INTERSECT|EXCEPT|RETURNING)\b|;", re.I)
# A word after a table that is the next clause's keyword is not its alias: `FROM jobs JOIN messages` names two tables.
SQL_NOT_ALIAS = (
    "AS|JOIN|LEFT|RIGHT|INNER|OUTER|CROSS|FULL|NATURAL|ON|USING|WHERE|GROUP|ORDER|LIMIT|HAVING|UNION|EXCEPT|INTERSECT"
    "|WINDOW|SET|VALUES|INDEXED"
)
SQL_TABLE = re.compile(
    rf'(?:\bFROM\b|\bJOIN\b|,)\s*"?(\w+|\?)"?(?:\s+(?:AS\s+)?(?!(?:{SQL_NOT_ALIAS})\b)"?(\w+)"?)?', re.I
)
SQL_LEAD = re.compile(r"^\s*(?:DISTINCT|ALL)\b", re.I)
SQL_STAR = re.compile(r'^\s*(?:"?(\w+)"?\s*\.\s*)?\*\s*$')


def wide_select_scope(path):
    return path.startswith("backend/") and py_prod(path) and not path.startswith("backend/migrations/")


def _word(ch):
    return ch.isalnum() or ch == "_"


def _top_level(sql, start, stop):
    """`sql[start:]` up to the first match of `stop` outside parentheses, with each parenthesised part blanked (a
    subquery is read at its own SELECT), and the offset where it ended; it ends too where a `)` closes the
    enclosing subquery."""
    out, depth, i = [], 0, start
    while i < len(sql):
        ch = sql[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and (hit := stop.match(sql, i)) and not (ch.isalnum() and i and _word(sql[i - 1])):
            return "".join(out), hit.start()
        out.append(ch if depth == 0 and ch != ")" else " ")
        i += 1
    return "".join(out), i


def _wide_star_offsets(sql):
    """The offset of each SELECT whose list holds `*` over a wide table in its FROM, or `x.*` where x is a wide table
    or the alias FROM or JOIN gives one. An alias with no table in the string (an f-string's hole reads as ?) is read
    by its own name."""
    if "*" not in sql:  # nearly every string
        return []
    sql = _blank_sql_comments(sql)
    found = []
    for select in SQL_SELECT.finditer(sql):
        items, at = _top_level(sql, select.end(), re.compile(r"FROM\b", re.I))
        if at >= len(sql) or not sql[at:].upper().startswith("FROM"):
            continue
        source, _ = _top_level(sql, at, SQL_FROM_END)
        tables = {}
        for named in SQL_TABLE.finditer(source):
            tables.setdefault(named.group(1).lower(), named.group(1).lower())
            if named.group(2):
                tables.setdefault(named.group(2).lower(), named.group(1).lower())
        for item in SQL_LEAD.sub("", items).split(","):
            star = SQL_STAR.match(item)
            if not star:
                continue
            if star.group(1) is None:
                wide = any(table in WIDE_TABLES for table in tables.values())
            else:
                alias = star.group(1).lower()
                table = tables.get(alias, "?")
                wide = table in WIDE_TABLES or (table == "?" and alias in WIDE_TABLES)
            if wide:
                found.append(select.start())
                break
    return found


def wide_selects(path, text):
    """The line of each such SELECT in a string of shipped backend Python (a docstring is prose, not a query)."""
    tree = parsed(text)
    if tree is None:
        return []
    return sorted(
        {line + value.count("\n", 0, at) for line, value in _sql_strings(tree) for at in _wide_star_offsets(value)}
    )


# useActor and useActors hand back each actor with its status line, so every component reading them draws again on each
# agent's turn. Feature and conversation code that shows names and faces reads identities and the working mark instead.
VOLATILE_ACTOR = re.compile(r"(?<![\w.$])useActors?\(")


def volatile_actors(path, text):
    """The line of each call in code: a call in a comment or a string (`// replaces useActor(id)`) is not one."""
    if "useActor" not in text:  # nearly every file
        return []
    lines = _blank_js_comments(text, strings=True).splitlines()
    return [number for number, line in enumerate(lines, 1) if VOLATILE_ACTOR.search(line)]


def volatile_actor_scope(path):
    return (
        path.startswith(("web/src/features/", "web/src/conversation/"))
        and path.endswith((".ts", ".tsx"))
        and ".test." not in path
    )


# Three backend architecture hygiene ratchets.
#
# Hand-written SQLite triggers hide write side effects from Python transactions, audit trails, and migrations.
DB_TRIGGER = re.compile(r"\bCREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TRIGGER\b", re.I)
# A trigger dropped, or created to stay, with its name. A quoted name is not read, so its CREATE counts.
NAMED_TRIGGER = re.compile(
    r"\b(?:DROP\s+TRIGGER(?:\s+IF\s+EXISTS)?|(CREATE)\s+TRIGGER(?:\s+IF\s+NOT\s+EXISTS)?)\s+(\w+)", re.I
)


def migration_schema(path):
    return path.startswith("backend/migrations/") and "/tests/" not in f"/{path}" and path.endswith((".sql", ".py"))


def _flatten_sql_concat(node):
    """Flatten a `+` chain of string constants / f-strings (with non-string operands as `?`), returning
    `(text, dynamic_nodes)` if the chain contains at least one string literal, else None."""
    parts, dynamic, has_str = [], [], False

    def collect(cur):
        nonlocal has_str
        if isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Add):
            collect(cur.left)
            collect(cur.right)
        elif isinstance(cur, ast.Constant) and isinstance(cur.value, str):
            has_str = True
            parts.append(cur.value)
        elif isinstance(cur, ast.JoinedStr):
            has_str = True
            for value in cur.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                else:
                    parts.append("?")
                    dynamic.append(value)
        else:
            parts.append("?")
            dynamic.append(cur)

    collect(node)
    return ("".join(parts), dynamic) if has_str else None


def _trigger_sql_strings(tree):
    """(line, text) for each non-docstring string, f-string, or `+` string concatenation in `tree`."""
    docs = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body:
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    out = []

    def walk(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            flat = _flatten_sql_concat(node)
            if flat is not None:
                text, dynamic = flat
                out.append((node.lineno, text))
                for child in dynamic:
                    walk(child)
                return
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "?" for v in node.values)
            out.append((node.lineno, text))
            for value in node.values:
                if not isinstance(value, ast.Constant):
                    walk(value)
            return
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docs:
                out.append((node.lineno, node.value))
            return
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return out


@functools.lru_cache(maxsize=1)
def _baseline_triggers():
    """The names of the triggers in baseline.sql, lower case."""
    sql = _blank_sql_comments(
        (ROOT / "backend/migrations/baseline.sql").read_text(encoding="utf-8"), double_quotes=True
    )
    return frozenset(m.group(2).lower() for m in NAMED_TRIGGER.finditer(sql) if m.group(1))


def _replaced_triggers(sql):
    """The offset of each CREATE TRIGGER in `sql` that puts back a trigger of baseline.sql the same file dropped before
    it. SQLite cannot alter a trigger, so this is how one is narrowed. One DROP covers one CREATE."""
    dropped, found = set(), set()
    for match in NAMED_TRIGGER.finditer(sql):
        name = match.group(2).lower()
        if not match.group(1):
            dropped.add(name)
        elif name in dropped:
            dropped.remove(name)
            if name in _baseline_triggers():
                found.add(match.start())
    return found


def db_triggers(path, text):
    """The line each CREATE [TEMP|TEMPORARY] TRIGGER statement starts on, outside comments, string literals, and
    double-quoted SQL identifiers. A .sql migration may replace a trigger of baseline.sql (_replaced_triggers).
    baseline.sql itself may not, or a new trigger there would exempt itself, and neither may a .py migration, whose
    statements need not run in the order they are written."""
    if path.endswith(".sql"):
        sql = _blank_sql_comments(text, double_quotes=True)
        replaced = _replaced_triggers(sql) if path != "backend/migrations/baseline.sql" else ()
        return [sql.count("\n", 0, m.start()) + 1 for m in DB_TRIGGER.finditer(sql) if m.start() not in replaced]
    tree = parsed(text)
    if tree is None:
        return []
    lines = []
    for line, value in _trigger_sql_strings(tree):
        sql = _blank_sql_comments(value, double_quotes=True)
        for match in DB_TRIGGER.finditer(sql):
            lines.append(line + sql.count("\n", 0, match.start()))
    return sorted(lines)


# Blocking SQLite store calls directly inside an async def stall the asyncio event loop. Wrap them in a sync helper
# and run it via asyncio.to_thread(...) or anyio.to_thread.run_sync(...).
SQLITE_STORE_CALLS = frozenset({"read", "read_transaction", "transaction", "mutate"})
ASYNC_DEF = re.compile(r"\basync\s+def\b")


def sqlite_event_loop_scope(path):
    return path.startswith("backend/") and py_prod(path)


def _is_store_call(node):
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    if node.func.attr not in SQLITE_STORE_CALLS:
        return False
    recv = node.func.value
    return (isinstance(recv, ast.Name) and recv.id == "store") or (
        isinstance(recv, ast.Attribute) and recv.attr == "store"
    )


def sqlite_on_event_loop(path, text):
    """The line of each store.read/read_transaction/transaction/mutate call directly inside an async def body
    (including local class bodies, which execute synchronously on the event loop). Calls inside a nested sync def or
    lambda (e.g. passed to asyncio.to_thread) are off-loop and not counted."""
    if not ASYNC_DEF.search(text):
        return []
    tree = parsed(text)
    if tree is None:
        return []
    lines = []

    def walk(node, in_async):
        if isinstance(node, ast.AsyncFunctionDef):
            for part in (*node.decorator_list, *Bindings.outside(node.args), node.returns):
                if part is not None:
                    walk(part, in_async)
            for stmt in node.body:
                walk(stmt, True)
            return
        if isinstance(node, ast.FunctionDef):
            for part in (*node.decorator_list, *Bindings.outside(node.args), node.returns):
                if part is not None:
                    walk(part, in_async)
            for stmt in node.body:
                walk(stmt, False)
            return
        if isinstance(node, ast.Lambda):
            for part in Bindings.outside(node.args):
                if part is not None:
                    walk(part, in_async)
            walk(node.body, False)
            return
        if in_async and _is_store_call(node):
            lines.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, in_async)

    walk(tree, False)
    return sorted(lines)


# Visibility primitives live in backend/visibility/ (and backend/auth.py, backend/teammate_access.py): do not redefine
# Viewer, is_admin, or is_direct_human elsewhere.
DUPLICATE_VISIBILITY_DEFS = frozenset({"is_admin", "is_direct_human"})
VISIBILITY_OWNERS = frozenset({"backend/auth.py", "backend/teammate_access.py"})


def visibility_helper_scope(path):
    return (
        path.startswith("backend/")
        and py_prod(path)
        and not path.startswith("backend/visibility/")
        and path not in VISIBILITY_OWNERS
    )


def duplicate_visibility_helpers(path, text):
    """The line of each `class Viewer`, `def is_admin`, or `def is_direct_human` outside backend/visibility/,
    backend/auth.py, and backend/teammate_access.py."""
    if "Viewer" not in text and "is_admin" not in text and "is_direct_human" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    lines = [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.ClassDef) and node.name == "Viewer")
        or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in DUPLICATE_VISIBILITY_DEFS)
    ]
    return sorted(lines)


# Process-wide time_machine breaks the threaded TestClient event loop (L68: 8+ flaky PRs in Dec 2026).
API_FIXTURE_ARGS = frozenset({"api", "client", "app"})


def _arg_names(args):
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def _uses_test_client(node):
    if _arg_names(node.args) & API_FIXTURE_ARGS:
        return True
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            fn = child.func
            if (isinstance(fn, ast.Name) and fn.id == "TestClient") or (
                isinstance(fn, ast.Attribute) and fn.attr == "TestClient"
            ):
                return True
    return False


def time_machine_with_api(path, text):
    """Lines where a test/fixture mixes process-wide time_machine with an API TestClient fixture (L68)."""
    if "time_machine" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _uses_test_client(node):
            continue
        tm_calls = []
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                recv = child.func.value
                if (
                    isinstance(recv, ast.Name)
                    and recv.id == "time_machine"
                    and child.func.attr
                    in (
                        "travel",
                        "move_to",
                    )
                ):
                    tm_calls.append(child.lineno)
        if tm_calls:
            lines.extend(tm_calls)
        elif "time_machine" in _arg_names(node.args):
            lines.append(node.lineno)
    return sorted(set(lines))


# Rust tests must write executable scripts with crate::util::write_script to avoid ETXTBSY flakes (L30).
RUST_SCRIPT_WRITE = re.compile(r"\b(?:fs::write|File::create|OpenOptions::new)\b")
RUST_SET_PERMS = re.compile(r"\bset_permissions\b")
RUST_TEST_ATTR = re.compile(r"^\s*#\[(?:cfg\(test\)|(?:tokio::)?test\b)")


def rust_test_script_scope(path):
    return path.startswith("runner-rs/src/") and path.endswith(".rs") and path != "runner-rs/src/util.rs"


def rust_test_script_writes(path, text):
    """Lines where runner-rs test code pairs fs::write/File::create with set_permissions instead of write_script."""
    if "set_permissions" not in text:
        return []
    is_test_file = path.endswith("tests.rs") or "/tests/" in path
    in_test = is_test_file
    test_depth = 0
    brace_depth = 0
    saw_test_attr = False
    recent_write_line = -999
    hits = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"//.*", "", raw)
        if RUST_TEST_ATTR.match(line):
            saw_test_attr = True
        opens = line.count("{")
        closes = line.count("}")
        if saw_test_attr and opens > 0:
            if not in_test:
                in_test = True
                test_depth = brace_depth
            saw_test_attr = False
        brace_depth += opens - closes
        if in_test:
            if RUST_SCRIPT_WRITE.search(line) and "write_script" not in line:
                recent_write_line = lineno
            if RUST_SET_PERMS.search(line) and (lineno - recent_write_line) <= 25:
                hits.append(lineno)
            if not is_test_file and brace_depth <= test_depth and closes > 0:
                in_test = False
    return hits


# Multiline regexes with `^\s*` or `^\s+` cross newlines and backtrack quadratically on long input (PR #7242).
RE_CALLS = frozenset({"compile", "search", "match", "sub", "subn", "finditer", "findall", "fullmatch", "split"})
INLINE_MULTILINE = re.compile(r"\(\?[a-zA-Z]*m[a-zA-Z]*[:)]")
BOL_WHITESPACE = re.compile(r"(?:^|[|()])\^\\s[*+]")


def py_shipped_scope(path):
    return path.startswith(("backend/", "clients/", "scripts/", "setup/")) and py_prod(path)


def _const_str(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _const_str(node.left), _const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _has_multiline_flag(node):
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr in ("MULTILINE", "M"):
            return True
    return False


def multiline_bol_whitespace_regexes(path, text):
    """Shipped Python regex calls combining MULTILINE with ^\\s* or ^\\s+ (use ^[^\\S\\n]* instead)."""
    if "\\s" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if not (isinstance(node.func.value, ast.Name) and node.func.value.id == "re" and node.func.attr in RE_CALLS):
            continue
        if not node.args:
            continue
        pat = _const_str(node.args[0])
        if not pat or "^\\s" not in pat:
            continue
        multiline = bool(INLINE_MULTILINE.search(pat))
        if not multiline:
            flag_nodes = [*node.args[1:], *(kw.value for kw in node.keywords if kw.arg == "flags")]
            multiline = any(_has_multiline_flag(fn) for fn in flag_nodes)
        if multiline and BOL_WHITESPACE.search(pat):
            hits.append(node.lineno)
    return sorted(set(hits))


# Top-level `assert A or B` hides which outcome happened (L32).
def or_asserts(path, text):
    if " or " not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.BoolOp) and isinstance(node.test.op, ast.Or)
    )


# Exact count assertions should not use integer tolerances `assert abs(...) <= N` (L27).
def count_tolerances(path, text):
    if "abs(" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        for sub in ast.walk(node.test):
            if (
                isinstance(sub, ast.Compare)
                and len(sub.ops) == 1
                and isinstance(sub.ops[0], (ast.Lt, ast.LtE))
                and isinstance(sub.left, ast.Call)
                and isinstance(sub.left.func, ast.Name)
                and sub.left.func.id == "abs"
                and isinstance(sub.comparators[0], ast.Constant)
                and type(sub.comparators[0].value) is int
                and sub.comparators[0].value >= 1
            ):
                hits.append(node.lineno)
                break
    return sorted(set(hits))


# Every pytest skip/skipif/xfail and Rust #[ignore] must carry a non-empty reason (L34).
SKIP_MARKS = frozenset({"skip", "skipif", "xfail"})
RUST_BARE_IGNORE = re.compile(r"^\s*#\[ignore\]\s*(?://.*)?$")


def unreasoned_skip_scope(path):
    return py_test(path) or (path.startswith(("runner-rs/", "relay-rs/")) and path.endswith(".rs"))


def _has_nonempty_reason(call):
    for kw in call.keywords:
        if kw.arg == "reason":
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                return bool(kw.value.value.strip())
            return True  # dynamic non-empty reason expression
    return False


def _is_pytest_mark_skip(node):
    return (
        isinstance(node, ast.Attribute)
        and node.attr in SKIP_MARKS
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "mark"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "pytest"
    )


def unreasoned_skips(path, text):
    if path.endswith(".rs"):
        if "#[ignore]" not in text:
            return []
        return [i for i, line in enumerate(text.splitlines(), 1) if RUST_BARE_IGNORE.match(line)]
    if "pytest.mark." not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []
    called_marks = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_pytest_mark_skip(node.func):
            called_marks.add(id(node.func))
            if not _has_nonempty_reason(node):
                hits.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _is_pytest_mark_skip(node) and id(node) not in called_marks:
            hits.append(node.lineno)
    return sorted(set(hits))


# Shipped code must not branch on PYTEST_CURRENT_TEST.
def env_sniff_scope(path):
    return path.startswith(("backend/", "clients/", "runner_support/", "setup/", "docker/")) and py_prod(path)


def env_sniffs(path, text):
    if "PYTEST_CURRENT_TEST" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    return sorted(
        {
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "PYTEST_CURRENT_TEST" in node.value
        }
    )


# A deadline poll loop (`while time.monotonic() < deadline:`) must fail loudly if the deadline expires (L02).
def _is_deadline_while(node):
    if not isinstance(node, ast.While) or not isinstance(node.test, ast.Compare):
        return False
    text = ast.unparse(node.test)
    return "deadline" in text and ("monotonic" in text or "perf_counter" in text or "time(" in text)


def _has_failure_or_assert(stmts):
    for stmt in stmts:
        for sub in ast.walk(stmt):
            if isinstance(sub, (ast.Assert, ast.Raise, ast.Return)):
                return True
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "fail":
                return True
    return False


def silent_deadline_polls(path, text):
    if "deadline" not in text or "while " not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []

    def check_block(stmts):
        for idx, stmt in enumerate(stmts):
            if _is_deadline_while(stmt):
                if not _has_failure_or_assert(stmt.orelse) and not _has_failure_or_assert(stmts[idx + 1 : idx + 4]):
                    hits.append(stmt.lineno)
            for field_name in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, field_name, None)
                if isinstance(sub, list):
                    check_block(sub)
            for handler in getattr(stmt, "handlers", ()):
                check_block(handler.body)

    check_block(tree.body)
    return sorted(set(hits))


# Binding port 0 and closing the socket to pick a free port races across parallel pytest workers (#2535, #2856).
def _is_port_zero_bind(node):
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "bind"):
        return False
    if len(node.args) != 1 or not isinstance(node.args[0], ast.Tuple) or len(node.args[0].elts) != 2:
        return False
    port = node.args[0].elts[1]
    return isinstance(port, ast.Constant) and port.value == 0


def _only_reports(call):
    """True for a call that shows its arguments (print, log, logger.info) and so does not keep a socket in use."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in ("print", "log", "str", "repr")
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in ("log", "logger", "logging")
    )


def ephemeral_port_races(path, text):
    if "getsockname" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            sock_vars = [
                item.optional_vars.id
                for item in node.items
                if isinstance(item.optional_vars, ast.Name)
                and isinstance(item.context_expr, ast.Call)
                and (
                    (isinstance(item.context_expr.func, ast.Attribute) and item.context_expr.func.attr == "socket")
                    or (isinstance(item.context_expr.func, ast.Name) and item.context_expr.func.id == "socket")
                )
            ]
            if not sock_vars:
                continue
            bind_lines = [sub.lineno for sub in ast.walk(node) if isinstance(sub, ast.Call) and _is_port_zero_bind(sub)]
            has_getsockname = any(
                isinstance(sub, ast.Attribute) and sub.attr == "getsockname" for sub in ast.walk(node)
            )
            if not (bind_lines and has_getsockname):
                continue
            sock_used_as_server = False
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    if (
                        isinstance(sub.func, ast.Attribute)
                        and isinstance(sub.func.value, ast.Name)
                        and sub.func.value.id in sock_vars
                        and sub.func.attr in ("accept", "recv", "recvfrom", "send", "sendall", "connect")
                    ):
                        sock_used_as_server = True
                        break
                    if _only_reports(sub):
                        continue
                    if any(isinstance(a, ast.Name) and a.id in sock_vars for a in sub.args) or any(
                        isinstance(kw.value, ast.Name) and kw.value.id in sock_vars for kw in sub.keywords
                    ):
                        sock_used_as_server = True
                        break
            if not sock_used_as_server:
                hits.extend(bind_lines)

    def check_block(stmts):
        for idx, stmt in enumerate(stmts):
            names = [
                sub.func.value.id
                for sub in ast.walk(stmt)
                if isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "getsockname"
                and isinstance(sub.func.value, ast.Name)
            ]
            if names:
                for nxt in stmts[idx + 1 : idx + 3]:
                    closed = {
                        sub.func.value.id
                        for sub in ast.walk(nxt)
                        if isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "close"
                        and isinstance(sub.func.value, ast.Name)
                    }
                    if closed & set(names):
                        hits.append(nxt.lineno)
                        break
            for field_name in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, field_name, None)
                if isinstance(sub, list):
                    check_block(sub)
            for handler in getattr(stmt, "handlers", ()):
                check_block(handler.body)

    check_block(tree.body)
    return sorted(set(hits))


# web/e2e/ browser journeys: avoid fixed sleeps, networkidle, force: true, and screenshots without animations disabled (L53).
E2E_BAD = re.compile(r"\bwaitForTimeout\(|\bnetworkidle\b|\bforce\s*:\s*true\b")
E2E_SCREENSHOT = re.compile(r"\.screenshot\s*\(")


def e2e_ts_scope(path):
    return path.startswith("web/e2e/") and path.endswith((".ts", ".js"))


def e2e_landmines(path, text):
    lines = script_lines(text)
    hits = [i for i, line in enumerate(lines, 1) if E2E_BAD.search(line)]
    joined = "\n".join(lines)
    for m in E2E_SCREENSHOT.finditer(joined):
        depth, i, n = 1, m.end(), len(joined)
        while i < n and depth > 0:
            if joined[i] == "(":
                depth += 1
            elif joined[i] == ")":
                depth -= 1
            i += 1
        call_args = joined[m.end() : i]
        if "animations" not in call_args:
            hits.append(joined.count("\n", 0, m.start()) + 1)
    return sorted(set(hits))


# Tests must read time through an application clock seam (H.now, clock fixture, time_machine) rather than
# bare datetime.now()/time.time(), which flakes across midnight, minute, or month boundaries (L04).
CLOCK_SEAM_NAMES = frozenset({"time_machine", "monkeypatch", "clock", "now", "fake_clock"})


def _has_clock_seam(func_node):
    if _arg_names(func_node.args) & CLOCK_SEAM_NAMES:
        return True
    for child in ast.walk(func_node):
        if isinstance(child, ast.Name) and child.id in ("time_machine", "H"):
            return True
        if isinstance(child, ast.Attribute) and child.attr in ("now", "travel", "move_to"):
            if isinstance(child.value, ast.Name) and child.value.id in ("H", "time_machine"):
                return True
    return False


def unseamed_clocks(path, text):
    """Lines where a test_* function calls bare datetime.now/utcnow or time.time without a clock seam (L04)."""
    if "datetime.now" not in text and "datetime.utcnow" not in text and "time.time" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test_"):
            continue
        if _has_clock_seam(node):
            continue
        for child in ast.walk(node):
            if not (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)):
                continue
            recv = child.func.value
            if isinstance(recv, ast.Name) and (
                (recv.id == "datetime" and child.func.attr in ("now", "utcnow"))
                or (recv.id == "time" and child.func.attr == "time")
            ):
                hits.append(child.lineno)
    return sorted(set(hits))


# Harnesses must lead their own session (setsid / new_group), never just a process group via setpgid (L71, #7336).
SETPGID_RE = re.compile(r"\bsetpgid\b")


def runner_hosts_scope(path):
    return path.startswith("runner-rs/src/hosts/") and path.endswith(".rs")


def setpgid_in_hosts(path, text):
    if "setpgid" not in text:
        return []
    hits = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"//.*", "", raw)
        if SETPGID_RE.search(line):
            hits.append(lineno)
    return hits


# Every deleted test function since --base must be named in a branch commit message with why it went (L12).
def _test_def_names(path, source):
    if not source:
        return set()
    if path.endswith(".py") and py_test(path):
        tree = parsed(source)
        if tree is None:
            return set()
        return {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
        }
    return set()


def deleted_test_reasons(root, ref):
    """Fail when a test_* function deleted since merge-base(HEAD, ref) is not named in any commit message (L12)."""
    try:
        fork = subprocess.check_output(
            ["git", "merge-base", "HEAD", ref],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        fork = ref
    try:
        changed = subprocess.check_output(
            ["git", "diff", "--name-only", "--diff-filter=MD", fork, "HEAD", "--", "*.py"],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
        ).splitlines()
    except subprocess.CalledProcessError:
        return []
    deleted = []
    for path in changed:
        if not py_test(path):
            continue
        old_text = baseline_files.show_at(root, fork, path) or ""
        new_file = root / path
        new_text = new_file.read_text(encoding="utf-8", errors="replace") if new_file.is_file() else ""
        old_names = _test_def_names(path, old_text)
        new_names = _test_def_names(path, new_text)
        for name in sorted(old_names - new_names):
            deleted.append((path, name))
    if not deleted:
        return []
    try:
        messages = subprocess.check_output(
            ["git", "log", f"{fork}..HEAD", "--format=%B"],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return []
    problems = []
    for path, name in deleted:
        if name not in messages:
            problems.append(
                f"deleted-test-reason: {path} deleted `{name}` without naming it in a commit message. "
                f"Name each deleted test in the commit body with why it went and what is now unchecked. "
                f"See {LESSONS}#L12."
            )
    return problems


# SQLite trace callbacks in tests must be scoped through statement_scope.recorder(...) so background threads on
# pooled connections cannot pollute statement-count assertions (#3893, #2706, #6445, #4198).
def trace_callback_scope(path):
    return py_test(path) and path != "backend/tests/helpers/statement_scope.py"


def unscoped_trace_callbacks(path, text):
    """Lines where a test passes a bare callback to set_trace_callback(...) instead of statement_scope.recorder(...)."""
    if "set_trace_callback" not in text:
        return []
    tree = parsed(text)
    if tree is None:
        return []
    hits = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "set_trace_callback" or not node.args:
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant) and arg.value is None:
            continue
        if isinstance(arg, ast.Call) and (
            (isinstance(arg.func, ast.Name) and arg.func.id == "recorder")
            or (isinstance(arg.func, ast.Attribute) and arg.func.attr == "recorder")
        ):
            continue
        hits.append(node.lineno)
    return sorted(set(hits))


@dataclass
class Rule:
    id: str
    mode: str  # "ratchet" or "ban"
    scope: object  # path -> bool
    patterns: list
    message: str
    lesson: str = ""
    view: str = "code"  # "code": strings and comments blanked (Python); "raw": the line as written
    keep: object = None  # match -> bool, to drop a match the pattern cannot exclude
    skip: list = field(default_factory=list)  # patterns that make a line not a hit
    find: object = None  # (path, text) -> [line number, ...]: the hits when a pattern per line cannot find them
    new_file: bool = False  # a hit is a file in scope that the --base ref's tree does not have (new_files)

    def text(self):
        see = f" See {LESSONS}#{self.lesson}." if self.lesson else ""
        return f"{self.message}{see}"


RULES = [
    Rule(
        "no-retry",
        "ban",
        retry_scope,
        [
            re.compile(r"pytest\.mark\.flaky"),
            re.compile(r"rerunfailures"),
            re.compile(r"--reruns\b"),
            re.compile(r"\breruns\s*="),
            re.compile(r"^\s*retries\s*:\s*[0-9]"),
        ],
        "Do not retry a test. A test that passes on a rerun is flaky: fix its cause or delete it with its reason "
        "(SKILL.md, 'A test failed, then passed').",
        "L01",
    ),
    Rule(
        "no-fixed-sleep-py",
        "ratchet",
        lambda path: py_test(path) and path != WAIT_HELPER,
        [re.compile(r"\b(time|asyncio)\.sleep\(\s*(?!0\s*\)|0\.0\s*\))")],
        "Fixed sleep in a test. Wait on the event the fake emits (threading.Event, Stream.until), or move the "
        "application clock. Use time_machine.travel(..., tick=False) only in isolated tests without concurrent "
        "clock readers. A sleep guesses how long real work takes and fails on a loaded runner.",
        "L02",
    ),
    Rule(
        "no-fixed-wait-ui",
        "ratchet",
        ui_test,
        [re.compile(r"\bwaitForTimeout\("), re.compile(r"new Promise\b.*\bsetTimeout\(")],
        "Fixed wait in a browser script. Use until(check, what) or drawn(...) from support/e2e.cts, one "
        "page.waitForFunction that returns the value, or page.waitForResponse registered before the action.",
        "L02",
    ),
    Rule(
        "no-raised-timeout",
        "ratchet",
        ui_test,
        [re.compile(r"\btimeout\s*:\s*([0-9][0-9_]{3,})"), re.compile(r"(?<![\w.])t\(\s*([0-9][0-9_]*)\s*\)")],
        "A longer timeout is not a fix. Wait for the event the step depends on. A deadline goes through t() and fails "
        "with a message that names what never arrived.",
        "L26",
        keep=lambda m: not m.re.pattern.startswith("(?<!") or big_t(m),
    ),
    Rule(
        "no-unittest-mock",
        "ratchet",
        py_test,
        [
            re.compile(r"\bunittest\.mock\b"),
            re.compile(r"\bfrom\s+unittest\s+import\b.*\bmock\b"),
            re.compile(r"\b(MagicMock|AsyncMock|NonCallableMock)\b"),
            re.compile(r"\bmock\.patch\b"),
        ],
        "Do not replace our own code in a test. Run the real code. For something outside Tico use a fake "
        "(skills/honest-code/references/examples.md lists them) or pass the dependency in.",
        # environment values are not a double: this is what a unittest.TestCase has for monkeypatch.setenv
        skip=[re.compile(r"^(?!.*mock\.patch(?!\.dict\(\s*os\.environ)).*mock\.patch\.dict\(\s*os\.environ")],
    ),
    Rule(
        "no-global-time-patch",
        "ban",
        py_test,
        [
            re.compile(r"\b(?:setattr|patch\.object)\(\s*[\w.]*\btime\s*,\s*['\"]\w+['\"]"),
            re.compile(r"\b(?:setattr|patch)\(\s*['\"][\w.]*\btime\.\w+['\"]"),
        ],
        "This replaces sleep, time or monotonic on the time module for the whole process, so every thread sees it. "
        "Give the module its own seam (def _sleep(seconds): time.sleep(seconds); def _now(): return time.time()), "
        "as in clients/tico.py and docker/updater.py, and patch that. Use time_machine for the wall clock only "
        "in isolated tests without concurrent clock readers (L68).",
        "L31",
        view="raw",
    ),
    Rule(
        "timing-assert",
        "ban",
        lambda path: py_test(path) or ui_test(path),
        [
            re.compile(r"^\s*assert\b.*(?:monotonic\(\)|perf_counter\(\)|time\.time\(\)|\btook\b|\belapsed\b).*[<>]"),
            re.compile(r"\b(?:assert(?:\.\w+)?|expect)\(.*(?:Date\.now\(\)|performance\.now\(\)).*[<>]"),
        ],
        "An assertion on elapsed time flips on a loaded runner and misses a small regression. Assert the work done, "
        "as a count; prove 'it does not wait on X' by holding X on an Event and getting the answer while X is held.",
        "L03",
        skip=[re.compile(r"^\s*assert\s+time\.monotonic\(\)\s*<\s*deadline\b")],  # a wait's own deadline
    ),
    Rule(
        "no-assigned-clock-seam",
        "ban",
        py_any,
        [re.compile(r"^\w+\s*=\s*time\.(?:sleep|time|monotonic)\s*$")],
        "A module seam assigned at import (_sleep = time.sleep) keeps the real function, so a test that swaps the "
        "module's time for a fake clock never reaches it. Make it a def that calls time at each call: "
        "def _sleep(seconds): time.sleep(seconds).",
        "L31",
    ),
    Rule(
        "no-new-runner-support-module",
        "ban",
        runner_support_source,
        [],
        "runner_support/ is frozen: no new file goes in it (tests excepted). Build the runner side in runner-rs; a "
        "server or CLI helper goes in backend/ or clients/.",
        "L35",
        new_file=True,
    ),
    Rule(
        "no-runner-support-import",
        "ratchet",
        lambda path: path.startswith(("backend/", "clients/")) and py_prod(path),
        [],
        "backend/ and clients/ import runner_support in no new place: it is frozen and its jobs move to runner-rs. Ask "
        "the hub's API for what the runner knows, or move the helper you need into backend/ or clients/.",
        "L36",
        find=runner_support_imports,
    ),
    Rule(
        "core-imports-app",
        "ratchet",
        core_backend,
        [],
        "Core imports a Non-Core module (Finance, Calendar, Calls, Meetings, Mail, Letters, Slack, "
        "Granola, the company page, lenses). Core never imports Non-Core: the module registers itself with Core "
        "(a route, a worker, an event handler, or a hook in backend/area_hooks.py that Core calls).",
        "L37",
        find=core_imports_app,
    ),
    Rule(
        "core-imports-module",
        "ban",
        core_backend,
        [],
        "Core imports a module under backend/modules/ (Support, Feedback, Demo, and the channels: Mail, "
        "Calls, Meetings, Slack, Calendar). Core never imports one: the module "
        "registers itself with Core (a route, a worker, an event handler) in backend/app.py or backend/api_routing.py, "
        "the only Core files that may import from backend/modules/, besides the demo command "
        "(backend/demo/__main__.py).",
        "L37",
        find=core_imports_module,
    ),
    Rule(
        "module-imports-finance",
        "ban",
        module_outside_finance,
        [],
        "A module imports Finance (backend/modules/finance/). Finance can be off for a company, so another module "
        "(Mail, the Demo, ...) never imports it, eagerly or inside a function: it calls the store's Finance "
        "through backend/area_hooks.py `finance()`, which answers as Off where the company runs Finance off.",
        "L37",
        find=module_imports_finance,
    ),
    Rule(
        "no-flight-in-hub",
        "ban",
        hub_schema,
        [],
        "The flight recorder's tables (flight_*) live in hub.flight.db, made by backend/flight.py; hub.sqlite gets no "
        "new or changed flight table. Change the table in backend/flight.py. DROP TABLE IF EXISTS flight_* is allowed: "
        "it takes the old copies out of hub.sqlite.",
        "L38",
        find=flight_in_hub,
    ),
    Rule(
        "no-tauri",
        "ban",
        tauri_scope,
        [],
        "The Tauri app (app/) is retired: desktop/ (Electron) is the one desktop app. No Tauri config, crate, npm "
        "package, CLI, workflow or doc comes back; build and describe the Electron app instead (docs/desktop.md).",
        "L39",
        find=tauri_lines,
    ),
    Rule(
        "no-lifespan-task",
        "ban",
        lambda path: path == "backend/app.py",
        [],
        "A raw asyncio task in the app dies silently and is never awaited at shutdown. Start background work as a "
        "lifespan worker (backend/lifespan_workers.py: Workers.task, Workers.thread or Workers.job): a crash is logged, "
        "recorded and raised on Health (worker_died) while the other workers run on, and shutdown unwinds every one.",
        "L40",
        find=lifespan_tasks,
    ),
    Rule(
        "no-install-closure",
        "ban",
        lambda path: path.startswith("backend/") and py_prod(path),
        [],
        "No new install(app, ...) or register*(app, ...) closure that adds routes to the app. Build the module's routes on api_routing.router(), "
        "take services as a deps.Injected parameter, and add them in create_app with api_routing.include(app, "
        "router), as backend/report_order.py does.",
        "L41",
        find=install_closures,
    ),
    Rule(
        "no-bare-apirouter",
        "ban",
        lambda path: path.startswith("backend/") and py_prod(path) and path != "backend/api_routing.py",
        [],
        "Build routes on api_routing.router() and add them with api_routing.include(app, router). A bare APIRouter's "
        "routes skip TicoRoute (fast JSON answers, display names, run names, shared reads, compression), and app.include_router "
        "adds one lazy entry that hides its routes from app.routes.",
        "L42",
        find=bare_routers,
    ),
    Rule(
        "no-new-hubdb-def",
        "ratchet",
        lambda path: path == HUBDB,
        [],
        "backend/hubdb.py gets no new top-level function: put a new database helper in its domain module "
        "(backend/hubdb_history.py, hubdb_task_rooms.py, hubdb_quiet_notes.py, or a new backend/hubdb_<domain>.py that "
        "imports nothing from hubdb at load and reaches it through _H()), and re-export it from hubdb.py only when "
        "callers read it as H.<name>. Moving a function out lowers the count: run --write in the same commit.",
        "L43",
        find=hubdb_defs,
    ),
    Rule(
        "jobs-update-by-message-without-attempt",
        "ratchet",
        jobs_sql_scope,
        [],
        "An UPDATE of jobs keyed by message_id needs AND attempt_id=? as a condition the whole WHERE requires: a job moves to a newer attempt while its message "
        "stays, so a late write from the old attempt rewrites the job the new one runs (formal/"
        "ExecutionSteerAndClaim.tla, NoLiveJobClobber). Key it by id, or add the attempt that owns it.",
        "L47",
        find=jobs_by_message,
    ),
    Rule(
        "relay-single-header-get",
        "ratchet",
        relay_source,
        [],
        "X-Forwarded-For and Connection may come as several header lines and .get() reads only the first: a client's "
        "own line hides the proxy's address, and a second Connection line's hop headers pass through. Read them all "
        "with headers.get_all(...).",
        "L48",
        find=relay_gets,
    ),
    Rule(
        "live-timer-reassigned-uncleared",
        "ratchet",
        live_source,
        [],
        "A timer handle in web/src/live/ is assigned while the old timer may be pending: the old one still fires, after "
        "stopLive() or beside the new one (formal/LiveStream.tla, AtMostOneRetryTimer). Call clearTimeout(<handle>) "
        "as its own statement in the same block, within 3 lines before the assignment (never under an if).",
        "L49",
        find=live_timers,
    ),
    Rule(
        "no-eager-glob",
        "ban",
        eager_glob_scope,
        [],
        "An eager import.meta.glob over a wildcard pulls every file it matches, each feature's module with all it "
        "imports, into the startup bundle the app loads before its first paint. Glob without eager and load each "
        "area's file the first time it is asked for, as web/src/actions/registry.ts does from web/src/actions/owners.ts; "
        "only an exact list of files the app needs at once may stay eager, and tooling that wants every file goes in "
        f"{EAGER_GLOB_TOOLING}.",
        find=eager_globs,
    ),
    Rule(
        "no-wide-select-star",
        "ratchet",
        wide_select_scope,
        [],
        "SELECT * (or x.*) on tasks, messages, bot_files or fin_feed_txns reads every column of every row it touches, "
        "large text and JSON included (body, raw, text, checkpoint). Select the columns the caller reads: a slim "
        "projection such as FEED_SLIM_COLUMNS (finance/store/banking.py) or SLIM_TASK_COLUMNS (backend/waiting_on.py), "
        "or a slim message column list. Slimming a site lowers the count: run --write in the same commit.",
        find=wide_selects,
    ),
    Rule(
        "no-volatile-use-actor",
        "ratchet",
        volatile_actor_scope,
        [],
        "useActor and useActors return each actor with its live status line, so the component draws again on every "
        "agent's turn. Where the status or focus text is not shown, read useActorIdentity(id) or useIdentities() and "
        "useWorking(id) from @/data/directory: they change only when who someone is, or whether they work, changes.",
        find=volatile_actors,
    ),
    Rule(
        "no-new-db-trigger",
        "ratchet",
        migration_schema,
        [],
        "Do not add a new SQLite CREATE TRIGGER in backend/migrations/. Keep side effects and invariants in Python "
        "transactions (with explicit tests) instead of hidden database triggers. A .sql migration may replace a "
        "trigger of baseline.sql: DROP it, then CREATE it under the same name.",
        find=db_triggers,
    ),
    Rule(
        "no-sqlite-on-event-loop",
        "ratchet",
        sqlite_event_loop_scope,
        [],
        "Do not call store.read(), store.read_transaction(), store.transaction(), or store.mutate() directly inside "
        "an async def: blocking SQLite I/O stalls the event loop. Move the DB work into a sync helper and offload it "
        "with `await asyncio.to_thread(...)` (or `anyio.to_thread.run_sync(...)`).",
        find=sqlite_on_event_loop,
    ),
    Rule(
        "no-duplicate-visibility-helper",
        "ratchet",
        visibility_helper_scope,
        [],
        "Do not redefine `class Viewer`, `def is_admin`, or `def is_direct_human` outside backend/visibility/, "
        "backend/auth.py, and backend/teammate_access.py. Import general visibility/admin checks from "
        "backend/visibility/ or backend/teammate_access.py; give domain-specific permission helpers a "
        "domain-qualified name (e.g. `is_finance_admin`) instead of shadowing `is_admin`.",
        find=duplicate_visibility_helpers,
    ),
    Rule(
        "no-time-machine-with-api",
        "ratchet",
        py_test,
        [],
        "Process-wide time_machine breaks the threaded TestClient event loop. Control the application clock seam "
        "(patch H.now or the module's clock helper) and leave the event loop on real time.",
        "L68",
        find=time_machine_with_api,
    ),
    Rule(
        "rust-test-script-write",
        "ratchet",
        rust_test_script_scope,
        [],
        "Write test scripts with crate::util::write_script instead of fs::write + set_permissions. Holding a script "
        "open for writing while another test forks causes ETXTBSY flakes.",
        "L30",
        find=rust_test_script_writes,
    ),
    Rule(
        "no-multiline-bol-whitespace-regex",
        "ratchet",
        py_shipped_scope,
        [],
        "A multiline regex with ^\\s* or ^\\s+ crosses line breaks and backtracks quadratically on long input "
        "(ReDoS). Match horizontal whitespace with ^[^\\S\\n]* instead.",
        find=multiline_bol_whitespace_regexes,
    ),
    Rule(
        "or-assert",
        "ratchet",
        py_test,
        [],
        "An assertion with top-level 'or' passes on either outcome and hides which one the code took. Assert the "
        "single expected outcome.",
        "L32",
        find=or_asserts,
    ),
    Rule(
        "count-tolerance",
        "ratchet",
        py_test,
        [],
        "A tolerance on an exact count (`assert abs(...) <= N`) hides drift. Pin the test input so the count is exact.",
        "L27",
        find=count_tolerances,
    ),
    Rule(
        "no-unreasoned-skip",
        "ratchet",
        unreasoned_skip_scope,
        [],
        "Every skip, skipif, xfail, or Rust #[ignore] must carry a non-empty reason naming what is missing "
        "(reason='...' or #[ignore = '...']). Never silently skip a test.",
        "L34",
        find=unreasoned_skips,
    ),
    Rule(
        "no-env-sniff",
        "ban",
        env_sniff_scope,
        [],
        "Shipped product code must not check PYTEST_CURRENT_TEST to alter behavior for tests. Pass the dependency "
        "or configuration setting in explicitly.",
        find=env_sniffs,
    ),
    Rule(
        "no-silent-deadline-poll",
        "ban",
        py_test,
        [],
        "A deadline wait loop (`while time.monotonic() < deadline:`) that exits silently masks hangs and flakes. "
        "Assert the awaited condition or call pytest.fail(...) when the deadline expires.",
        "L02",
        find=silent_deadline_polls,
    ),
    Rule(
        "no-ephemeral-port-race",
        "ratchet",
        py_test,
        [],
        "Binding port 0 inside `with socket.socket(...)` and closing it to pick a free port races with parallel "
        "pytest workers (TOCTOU). Pass port 0 directly to the server or keep the bound socket open.",
        find=ephemeral_port_races,
    ),
    Rule(
        "no-e2e-wait-or-animated-screenshot",
        "ratchet",
        e2e_ts_scope,
        [],
        "Avoid waitForTimeout, networkidle, force: true, and screenshots without `animations: 'disabled'` in "
        "web/e2e/. Wait for the UI state and pass `animations: 'disabled'` on settled screenshots.",
        "L53",
        find=e2e_landmines,
    ),
    Rule(
        "unseamed-clock",
        "ratchet",
        py_test,
        [],
        "Control the application clock seam (patch H.now or a module clock helper) instead of reading the real "
        "wall clock (`datetime.now()`, `time.time()`) directly in a test.",
        "L04",
        find=unseamed_clocks,
    ),
    Rule(
        "no-setpgid-in-runner-hosts",
        "ban",
        runner_hosts_scope,
        [],
        "Use `setsid` (via `hosts::new_group`) instead of `setpgid` in runner-rs/src/hosts/: a separate process "
        "group alone leaves the harness in the runner's session so another turn's cleanup can kill it.",
        "L71",
        find=setpgid_in_hosts,
    ),
    Rule(
        "deleted-test-reason",
        "ban",
        lambda _path: False,
        [],
        "Name each deleted test in the commit body with why it went and what is now unchecked.",
        "L12",
    ),
    Rule(
        "no-unscoped-trace-callback",
        "ratchet",
        trace_callback_scope,
        [],
        "Wrap SQLite set_trace_callback(...) callbacks with statement_scope.recorder(...) from "
        "backend/tests/helpers/statement_scope.py so background threads cannot pollute statement-count tests.",
        find=unscoped_trace_callbacks,
    ),
]
BY_ID = {rule.id: rule for rule in RULES}


def code_lines(text):
    """The lines of Python source with every string and comment blanked, so a pattern only matches code. Falls back to
    the raw lines when the file does not tokenize."""
    lines = text.splitlines()
    tokens = python_tokens(text)
    if tokens is None:
        return lines
    out = [list(line) for line in lines]
    blanked = {tokenize.STRING, tokenize.COMMENT, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
    for tok in tokens:
        if tok.type not in blanked:
            continue
        (srow, scol), (erow, ecol) = tok.start, tok.end
        for row in range(srow, erow + 1):
            if row - 1 >= len(out):
                break
            line = out[row - 1]
            start = scol if row == srow else 0
            end = ecol if row == erow else len(line)
            for i in range(start, min(end, len(line))):
                line[i] = " "
    return ["".join(line) for line in out]


def script_lines(text):
    """The lines of a JS or TS file, with whole-line comments blanked."""
    return ["" if line.lstrip().startswith(("//", "*", "/*")) else line for line in text.splitlines()]


def hits_in(path, text, rules):
    """{rule id: [(line number, line), ...]} for the rules whose scope takes `path`."""
    raw = text.splitlines()
    views = {}

    def view(name, build):
        # Built on first use and kept: tokenizing the file once per rule was half of a run.
        if name not in views:
            views[name] = build()
        return views[name]

    found = collections.defaultdict(list)
    for rule in rules:
        if rule.new_file or not rule.scope(path):
            continue
        if rule.find is not None:
            for number in rule.find(path, text):
                found[rule.id].append((number, raw[number - 1].strip() if number <= len(raw) else ""))
            continue
        if rule.view == "raw":
            lines = view("raw", lambda: _no_comment_lines(raw) if path.endswith(".py") else script_lines(text))
        elif path.endswith(".py"):
            lines = view("code", lambda: code_lines(text))
        else:
            lines = view("script", lambda: script_lines(text))
        for number, line in enumerate(lines, 1):
            if any(pattern.search(line) for pattern in rule.skip):
                continue
            for pattern in rule.patterns:
                if any(rule.keep is None or rule.keep(m) for m in pattern.finditer(line)):
                    found[rule.id].append((number, raw[number - 1].strip() if number <= len(raw) else ""))
                    break
    return found


def _no_comment_lines(raw):
    return ["" if line.lstrip().startswith("#") else line for line in raw]


def tracked_files(root=ROOT):
    done = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True)
    return sorted(name for name in done.stdout.decode().split("\0") if name)


def new_files(root, base, rules=RULES):
    """{path: {rule id: [(1, ...)]}} for each tracked file a new-file rule takes that the branch added: one the tree at
    the merge base of HEAD and `base` does not have (or `base` itself when there is none), so a file `base` deleted
    after the branch point is not new."""
    rules = [rule for rule in rules if rule.new_file]
    if not rules:
        return {}
    fork = baseline_files.git(root, "merge-base", "HEAD", base)
    tree = fork.stdout.strip() if fork.returncode == 0 and fork.stdout.strip() else base
    listed = baseline_files.git(root, "ls-tree", "-r", "-z", "--name-only", tree, text=False)
    if listed.returncode != 0:
        raise SystemExit(f"landmines: cannot list the tree at {base}: {listed.stderr.decode().strip()}")
    before = set(listed.stdout.decode().split("\0"))
    found = {}
    for path in tracked_files(root):
        for rule in rules:
            if path not in before and rule.scope(path):
                found.setdefault(path, {})[rule.id] = [(1, f"{path} is new (not in {base})")]
    return found


def scan(rules=RULES):
    """{path: {rule id: [(line number, line), ...]}} over every tracked file some rule takes."""
    result = {}
    for path in tracked_files():
        if path in SELF or not any(rule.scope(path) for rule in rules if not rule.new_file):
            continue
        file = ROOT / path
        if not file.is_file():
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = ""  # a binary file still counts by its path (an icon under src-tauri/)
        except OSError:
            continue
        found = hits_in(path, text, rules)
        if found:
            result[path] = dict(found)
    return result


def counts_of(found):
    return {
        path: {rule: len(lines) for rule, lines in sorted(rules.items()) if BY_ID[rule].mode != "ban"}
        for path, rules in found.items()
    }


def piece_path(path):
    return ROOT / LAYOUT / f"{path}.json"


def render_piece(path, rules):
    return json.dumps({path: dict(sorted(rules.items()))}, indent=2) + "\n"


def load_pieces(texts):
    counts = {}
    for text in texts:
        for path, rules in json.loads(text).items():
            counts[path] = {rule: int(n) for rule, n in rules.items()}
    return counts


def read_baseline():
    return load_pieces(piece.read_text(encoding="utf-8") for piece in baseline_files.pieces(ROOT / LAYOUT))


def baseline_at(ref):
    return load_pieces(baseline_files.pieces_at(ROOT, ref, LAYOUT))


def write():
    counts = {path: rules for path, rules in counts_of(scan()).items() if any(rules.values())}
    baseline_files.write_pieces(
        ROOT / LAYOUT, {piece_path(path): render_piece(path, rules) for path, rules in counts.items()}
    )
    total = sum(sum(rules.values()) for rules in counts.values())
    print(f"landmines: wrote {total} hits in {len(counts)} files to {LAYOUT}/")


def compare(found, baseline):
    """The problems of `found` against `baseline`, one string each."""
    problems = []
    for path in sorted(set(found) | set(baseline)):
        rules = found.get(path, {})
        allowed = baseline.get(path, {})
        for rule_id in sorted(set(rules) | set(allowed)):
            rule = BY_ID.get(rule_id)
            if rule is None:
                problems.append(f"{LAYOUT}/{path}.json: unknown rule {rule_id}; remove it")
                continue
            lines = rules.get(rule_id, [])
            limit = 0 if rule.mode == "ban" else allowed.get(rule_id, 0)
            if rule.mode == "ban" and rule_id in allowed:
                problems.append(f"{LAYOUT}/{path}.json: {rule_id} is a ban and has no baseline; remove the entry")
            if len(lines) > limit:
                head = f"{rule_id}: {path} has {len(lines)}, its baseline allows {limit}. {rule.text()}"
                problems.append("\n".join([head, *(f"  {path}:{n}: {line}" for n, line in lines)]))
            elif len(lines) < limit:
                problems.append(
                    f"{rule_id}: {path} now has {len(lines)}; lower its baseline to {len(lines)} with "
                    "`python3 scripts/landmines.py --write` in this commit"
                )
    return problems


def rules_at(ref):
    """The rule ids the ref's copy of this script defines, or None when the ref has no copy."""
    text = baseline_files.show_at(ROOT, ref, "scripts/landmines.py")
    if text is None:
        return None
    return set(re.findall(r'^\s*Rule\(\s*\n\s*"([a-z0-9-]+)"', text, re.M))


def renames_since(root, ref):
    """{old path: new path} for each file git sees as renamed between `ref` and the working tree, so a moved file keeps
    its base counts (scripts/check_ty_ratchet.py reads renames the same way)."""
    done = baseline_files.git(root, "diff", "--name-status", "-M", ref)
    renames = {}
    for line in done.stdout.splitlines() if done.returncode == 0 else []:
        fields = line.split("\t")
        if len(fields) == 3 and fields[0].startswith("R"):
            renames[fields[1]] = fields[2]
    return renames


def moved_imports(root, ref, renames, paths):
    """How a move under backend/modules/ shifts the core-imports-app allowance of each Core file in `paths`, as
    {path: {rule id: change}}. `renames` maps old paths to new ones since `ref`.

    A Core file's imports of a module that moved (backend/mail.py to backend/modules/channels/mail/mail.py) counted as
    core-imports-app on the base and are core-imports-module now, a ban: nothing carries over, so the move fails until
    Core reaches the module through its registration. The file's core-imports-app allowance loses each base hit that
    only those modules made, so the freed slot takes no new Non-Core import."""
    moved = {}
    for old, new in renames.items():
        if (
            old.startswith("backend/")
            and not old.startswith(f"backend/{MODULES}/")
            and new.startswith(f"backend/{MODULES}/")
        ):
            dotted = [p.removesuffix(".py").removesuffix("/__init__").replace("/", ".") for p in (old, new)]
            moved[dotted[0]] = dotted[1]

    def named(parts, names):
        return next((name for k in range(2, len(parts) + 1) if (name := ".".join(parts[:k])) in names), None)

    before = {new: old for old, new in renames.items()}
    found = {}
    for path in paths if moved else ():
        old = before.get(path, path)
        text = baseline_files.show_at(root, ref, old)
        if not text:
            continue
        if not any(named(resolve(old, target).split("."), moved) for _, _, target in import_statements(text)):
            continue
        kept = imports_matching(old, text, lambda parts: None if named(parts, moved) else non_core_module(parts))
        if change := len(kept) - len(core_imports_app(old, text)):
            found[path] = {APP_RULE: change}
    return found


def growth(baseline, base_baseline, base_rules, renames=None, moved_in=None):
    """A baseline count higher than on the base, for a rule the base already has. A file renamed since the base
    (`renames`, old path to new) is held to its old path's counts. `moved_in` (moved_imports) shifts a Core file's
    allowance when modules it imported moved under backend/modules/."""
    if base_rules is None:
        return []
    carried = {(renames or {}).get(path, path): rules for path, rules in base_baseline.items()}
    problems = []
    for path, rules in sorted(baseline.items()):
        for rule_id, count in sorted(rules.items()):
            if rule_id not in base_rules:
                continue
            before = carried.get(path, {}).get(rule_id, 0)
            # A move never leaves a rule below zero (an import the base's rules did not count is not taken twice).
            before = max(0, before + (moved_in or {}).get(path, {}).get(rule_id, 0))
            if count > before:
                problems.append(
                    f"{rule_id}: the baseline for {path} grew from {before} to {count}. A baseline only goes down. "
                    f"{BY_ID[rule_id].text() if rule_id in BY_ID else ''}".rstrip()
                )
    return problems


# LESSONS.md

INCIDENT = re.compile(r"^\d{4}-\d{2}-\d{2} (#\d+|[0-9a-f]{10})\b")


def split_incidents(cell):
    """The incidents of a row: split on `;` outside brackets, so a note in brackets may hold a `;`."""
    parts, depth, current = [], 0, ""
    for char in cell:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == ";" and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return [part.strip() for part in parts if part.strip()]


def lesson_rows(text):
    rows = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 7 and re.fullmatch(r"L\d+", cells[0]):
            rows.append(
                dict(zip(["id", "lesson", "incidents", "class", "seen", "status", "where"], cells, strict=True))
            )
    return rows


def lesson_problems(text, rule_ids, exists):
    problems = []
    rows = lesson_rows(text)
    ids = {row["id"] for row in rows}
    if not rows:
        return [f"{LESSONS}: no lesson rows found"]
    counts = collections.Counter(row["id"] for row in rows)
    for lesson_id, count in counts.items():
        if count > 1:
            problems.append(f"{LESSONS} {lesson_id} appears {count} times; give each lesson its own id")
    for row in rows:
        where = f"{LESSONS} {row['id']}"
        incidents = split_incidents(row["incidents"])
        for incident in incidents:
            if not INCIDENT.match(incident):
                problems.append(f"{where}: incident {incident!r} needs a date and a PR number or 10-character SHA")
        if not row["seen"].isdigit() or int(row["seen"]) != len(incidents):
            problems.append(f"{where}: seen is {row['seen']} but it lists {len(incidents)} incidents")
        if row["class"] not in ("script", "judgment"):
            problems.append(f"{where}: class must be script or judgment")
        status = row["status"]
        kind = status.split(" ", 1)[0]
        if kind not in ("open", "proposed", "encoded", "example", "retired"):
            problems.append(f"{where}: unknown status {status!r}")
        if row["class"] == "script" and kind == "open" and row["seen"].isdigit() and int(row["seen"]) >= 2:
            problems.append(
                f"{where}: a script lesson seen {row['seen']} times is still open. Add its rule to "
                "scripts/landmines.py (or ruff) and mark it encoded, or mark it proposed with the rule id"
            )
        if kind == "encoded":
            named = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)+", status.split("`")[0]) if "`" not in status else []
            paths = re.findall(r"`([^`]+)`", status)
            for name in named:
                if name not in rule_ids:
                    problems.append(f"{where}: encoded rule {name} is not in scripts/landmines.py")
            for path in paths:
                if not exists(path.split()[0]):
                    problems.append(f"{where}: encoded check {path} does not exist")
            if not named and not paths:
                problems.append(f"{where}: an encoded row names its rule id or `script path`")
        if row["where"] not in ("-", ""):
            path = row["where"].strip("`")
            if not exists(path):
                problems.append(f"{where}: where path {path} does not exist; fix it or retire the row")
    for rule in RULES:
        if rule.lesson and rule.lesson not in ids:
            problems.append(f"scripts/landmines.py {rule.id}: cites {rule.lesson}, which is not in {LESSONS}")
    return problems


def check_lessons():
    file = ROOT / LESSONS
    if not file.is_file():
        return [f"{LESSONS} is missing"]
    text = file.read_text(encoding="utf-8")
    problems = lesson_problems(text, set(BY_ID), lambda path: (ROOT / path).exists())
    proposed = [row["id"] for row in lesson_rows(text) if row["status"].startswith("proposed")]
    if proposed:
        print(f"landmines: {len(proposed)} lessons wait for a rule: {', '.join(proposed)}")
    return problems


def check(base):
    found = scan()
    if base:
        for path, rules in new_files(ROOT, base).items():
            found.setdefault(path, {}).update(rules)
    baseline = read_baseline()
    problems = compare(found, baseline)
    if base:
        renames = renames_since(ROOT, base)
        base_baseline = baseline_at(base)
        importers = {renames.get(path, path) for path, rules in base_baseline.items() if rules.get(APP_RULE)}
        problems += growth(
            baseline, base_baseline, rules_at(base), renames, moved_imports(ROOT, base, renames, sorted(importers))
        )
        problems += new_hubdb_defs(ROOT, base)
        problems += deleted_test_reasons(ROOT, base)
    problems += check_lessons()
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--write", action="store_true")
    action.add_argument("--lessons", action="store_true")
    parser.add_argument("--base", metavar="REF", help="git ref to compare the baseline against (e.g. origin/main)")
    args = parser.parse_args(argv)
    if args.write:
        write()
        return 0
    problems = check_lessons() if args.lessons else check(args.base)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"landmines: {len(problems)} problems; skills/honest-code/SKILL.md says how to fix each", file=sys.stderr)
        return 1
    print("landmines: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
