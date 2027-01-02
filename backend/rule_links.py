# pyright: strict
"""Rules › Links (docs/dev/rules-plan.md): the ways an agent's writes leave the company, and the org rule check on each.

A link is one way out: a proxied tool (`tool:<id>`, backend/tool_proxy.py), outgoing webhooks (`webhook`), a release
(`release`), a report to Tico support (`support`, checked at its first delivery to HQ: backend/modules/support/support.py) and email
(`email`). An agent's write on a link is checked the way a task
write is (`org_rule_check.check_as`, outside any transaction, on a budget of one call: needing more is unchecked) and
leaves exactly one outcome event on `link:<id>`: `rules.passed`, `rules.refused` (a Block rule broken), `rules.held`
(an Escalate rule broken) or `rules.unchecked` (not judged, or the judge out: the reason in its detail), with the rules
in its detail. An agent's write is one whose sender is a bot: a bot's own, or
a person's Assistant or Agent Ops acting for them (`org_rule_check.checked_as`). A person's own write is never gated, and
a read is never counted. A caller checks first, reading only, that the write would be made (its rights, not a replay),
so no call is spent on a write that will not happen; the write's own checks still run inside it.

Two links stop a write. Email's own held path (backend/modules/channels/mail/email_sending.py `rule_gate`) holds a mail,
its event the rules the mail's decision applied. A proxied tool's write (`tool:<id>`) that breaks a Block or an Escalate
rule is refused before the key goes in, nothing sent (backend/tool_proxy.py): a proxied call has no hold to wait in, so
an Escalate rule refuses it too, and the refusal names the rules (`refusal`). Not judged (no judge, the judge out, a
body no parse read) goes on unchecked. Every other link only logs: `would` in its event's detail says the outcome was not
carried out, the write went anyway. The event is written in a savepoint: a failure to log never changes the write or
its answer; the proxy writes it with the call's own row.

A link's mode is what its path does (`mode`): Enforced for email and proxied tools, Informed only for the rest. No
setting changes it until a link can switch.

What the check reads is names only, never a value (`proxy_output`): for a proxied write the tool's name, the HTTP
method, an MCP call's method and tool name, and a JSON object body's top-level key names (short plain names: a key that
could be a credential is left out); for a webhook send its event and endpoint names; for Release now nothing more. No
path, query, header or value is read, so no credential can reach the judge. It runs before the proxy puts the key in.
Events never carry the text. A proxied write is judged with or without an Idempotency-Key, a retry under one included
(the same names are a cached verdict, no second call), so a retry never skips the rules; with one, a retry under it
within KEY_DAYS with the same outcome logs no second event.

Not covered: a tool whose key goes to computers (but an ads, payments or CRM tool's write keys, which reach runs only
through the proxy: credentials.writes_by_proxy), a website tool's browser sign-in, and any call a computer makes
straight out. Rules › Links lists them, unmeasured.
"""

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from fastapi import Request

from . import api_routing
from . import org_rule_check as _ORC
from .api_contract import api_v2
from .deps import Injected
from .store import H as _H
from .store import Problem

if TYPE_CHECKING:
    from .credentials import Vault

ORC: Any = _ORC
H: Any = _H
Found = dict[str, Any]  # what `check_as` found and `record` writes
LOG = logging.getLogger("tico.rule_links")
ENFORCED, INFORMED, NOT_COVERED = "enforced", "informed", "not_covered"
ENFORCED_LINKS = frozenset({"email"})  # besides proxied tools (`tool:<id>`), the links whose path really stops a write
TOOL = "tool:"  # a proxied tool's link: its id after this
FIXED = {"email": "Email", "webhook": "Outgoing webhooks", "release": "Releases", "support": "Tico support"}
UNCOVERED = {"computer": "Calls straight from computers"}  # unmeasured paths, besides tools
CALLS_READ = 50  # the MCP calls of one batch the check reads (each one line), however many the batch holds
MAX_JUDGED = 1024 * 1024  # a proxied body over this is not parsed for its key names (the check reads the rest)
OUTCOMES = ("rules.passed", "rules.refused", "rules.held", "rules.unchecked")
KEY_DAYS = 1  # how long a write's Idempotency-Key keeps a retry under it from logging a second event
DAYS = 30
TOOLS_LISTED = 500
CALLS = 1  # the judge calls one link check may make
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,39}")  # a key or MCP tool name the check may read: short and plain
METHOD = re.compile(r"[a-z][a-z/_]{0,39}")  # an MCP method the check may read
# What each link's write is, in the words the check reads (org_rule_check.OPERATIONS).
for _op, _words in (
    ("tool_call", "a call to an outside tool's API"),
    ("webhook", "an outgoing webhook"),
    ("release", "a request for a release"),
    ("support_report", "a report to Tico support"),
):
    ORC.OPERATIONS.setdefault(_op, _words)


# ----------------------------------------------------------------------------- what is judged
def _name(value: Any, pattern: re.Pattern[str] = NAME) -> str | None:
    """`value` when it is a short plain name the check may read, never anything shaped like a proxy token."""
    text = value if isinstance(value, str) else ""
    return text if pattern.fullmatch(text) and not text.lower().startswith("tpx1") else None


def proxy_output(
    tool_name: str, method: str, body: bytes | None, calls: Any = None, writes: Callable[[Any], bool] | None = None
) -> str:
    """What the check reads of a proxied write, names only: the tool's name and the HTTP method; for MCP calls (`calls`,
    tool_proxy.rpc_calls) each call's method and tool name; for a JSON object body its top-level key names. Never a
    value, the path, the query or a header. `body` is None when it is not read (over MAX_JUDGED). `writes(call)`: whether
    a call may write. Without it the check reads a batch's first CALLS_READ calls; with it, every call that may write
    (each line once, however long the batch: none is left out) and then reads up to CALLS_READ lines in all. A batch
    whose writes do not fit beside the rules in one call is too large to check, decided by the strictest rule it meets
    (`outcome`)."""
    lines = [f"{method} to {tool_name}"]
    every: list[tuple[Any, Any]] = calls or []

    def line(call: tuple[Any, Any]) -> str | None:
        called, params = call
        named = _name(called, METHOD)
        if not named:
            return None
        tool = _name(cast("dict[str, Any]", params).get("name")) if called == "tools/call" else None
        return f"MCP {named}" + (f" {tool}" if tool else "")

    if writes and len(every) > CALLS_READ:
        wrote = list(dict.fromkeys(x for x in (line(call) for call in every if writes(call)) if x))
        read = [x for x in (line(call) for call in every if not writes(call)) if x][: max(CALLS_READ - len(wrote), 0)]
        lines.append(f"({len(every)} MCP calls: each kind that may write, then the first {len(read)} that only read)")
        lines += wrote + read
    else:
        if len(every) > CALLS_READ:
            lines.append(f"(the first {CALLS_READ} of {len(every)} MCP calls)")
        lines += [x for x in (line(call) for call in every[:CALLS_READ]) if x]
    if body and not calls:
        try:
            data: Any = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            keys = sorted({k for k in (_name(k) for k in cast("dict[Any, Any]", data)) if k})[:50]
            if keys:
                lines.append("Fields: " + ", ".join(keys))
    return "\n".join(lines)


def mcp_endpoint(tool: Any, address: str) -> bool:
    """Whether the address a proxied call goes to (its query included, without the parameters the key goes in:
    tool_proxy.without_key) is exactly the tool's MCP server, trailing slash included: the one address the gate's MCP
    read exemption and the read-only hints it trusts cover."""
    url = str(tool.get("mcp_url") or "")
    if url and not urlsplit(url).path:
        # A registered bare origin and the HTTP request's root path are the same address.
        url += "/"
    return bool(url) and address == url


# ----------------------------------------------------------------------------- the check and its one event
def outcome(verdict: Any) -> tuple[str, list[str], list[str], str]:
    """(outcome, rules checked, rules broken, why unchecked) of an `org_rule_check.check_as` verdict. No verdict (no
    rule met the write, or checks are off) passes. A Block rule broken refuses, an Escalate rule holds, a Warn passes;
    a write too long to check is decided by the strictest rule it meets."""
    if not verdict:
        return "passed", [], [], ""
    rules: list[Any] = verdict.get("rules") or []
    checked = sorted({str(r["id"]) for r in rules})
    broken = [r for r in rules if r["id"] in (verdict.get("broken") or ())]
    unchecked = str(
        verdict.get("error") or verdict["outcome"]
        if verdict["outcome"] in ("unchecked", "too_large") or verdict.get("unchecked_rules")
        else ""
    )
    found = "passed"
    if verdict["outcome"] in ("broken", "too_large") and broken:
        strictest = max(broken, key=lambda r: ORC.STRICT[r["if_broken"]])["if_broken"]
        found = {"block": "refused", "escalate": "held"}.get(strictest, "passed")
    return found, checked, sorted(str(r["id"]) for r in broken), unchecked


def check_as(
    store: Any, primary: Any, principal: str, sender: str, via: str, link: str, operation: str, output: str
) -> Found:
    """An agent's write on `link`, checked before it is made and never inside a transaction: what `record` writes. One
    call at most (`CALLS`). A fault of the check itself is recorded as unchecked; the write goes on. Every link check
    is advisory for the budget (`decide.rules`, never the gate's reserved room): an Enforced link's write that goes
    unchecked goes on, so it must not spend the room that task writes, which fail closed, are held on. An Enforced
    link's check keeps the broken rules' text for its refusal (`refusal`)."""
    try:
        verdict: Any = ORC.check_as(
            store, primary, principal, sender, via, operation, output, most_calls=CALLS, first_only=True, advisory=True
        )
    except Problem:
        verdict = {"outcome": "unchecked", "error": "check_failed", "rules": []}
    found, checked, broken, unchecked = outcome(verdict)
    raw_rules: Any = verdict.get("rules") if isinstance(verdict, dict) else None
    texts = {str(r["id"]): str(r["text"]) for r in (raw_rules or ()) if str(r["id"]) in broken}
    return {
        "link": link,
        "actor": sender,
        "for": principal,
        "operation": operation,
        "outcome": found,
        "rules": checked,
        "broken": broken,
        "unchecked": unchecked,
        **({"texts": texts} if enforced(link) else {}),
    }


def unread(store: Any, principal: str, sender: str, link: str, operation: str) -> Found:
    """The outcome of an agent's write whose body was not read (an MCP POST over MAX_JUDGED: whether it writes, and
    what, is unknown), decided as a write too large to check is: by the strictest rule it meets. A Block or an Escalate
    rule refuses it on an Enforced link; with none (only Warn rules, or none in force) it goes unchecked."""
    meets: list[Any] = ORC.meeting(store, principal)
    stopping = [r for r in meets if r["if_broken"] in ("block", "escalate")]
    found = unchecked(principal, sender, link, operation, "too_large")
    if not stopping:
        return found
    strictest = max(stopping, key=lambda r: ORC.STRICT[r["if_broken"]])["if_broken"]
    return {
        **found,
        "outcome": "refused" if strictest == "block" else "held",
        "rules": sorted({str(r["id"]) for r in meets}),
        "broken": sorted(str(r["id"]) for r in stopping),
        **({"texts": {str(r["id"]): str(r["text"]) for r in stopping}} if enforced(link) else {}),
    }


def stops(found: Found | None) -> bool:
    """Whether a checked write on an Enforced link is not made: a Block or an Escalate rule broken."""
    return bool(found) and enforced(found["link"]) and found["outcome"] in ("refused", "held")


def refusal(found: Found, name: str) -> str:
    """What a refused proxied write answers its agent: the rules it broke, in their words, and what would let it go. An
    Escalate rule refuses it too: a proxied call has no hold to wait in for review."""
    texts: dict[str, str] = found.get("texts") or {}
    quoted = "; ".join(f"'{texts[r]}'" if texts.get(r) else r for r in found["broken"]) or "an org rule"
    large = found["unchecked"] == "too_large"
    why = "is too large to check against" if large else "breaks"
    rules = "rules" if len(found["broken"]) > 1 else "rule"
    told = f"This write to {name} was refused before it was sent: it {why} the org {rules} {quoted}."
    if large:
        told += " Send it as smaller calls (under 1 MB, fewer MCP calls in one batch) so each can be checked."
    if found["outcome"] == "held":
        told += " The rule asks for review, and a tool call cannot wait for one: ask a person to make it."
    return told + " An owner or an admin can change the rule in Rules."


def agent_of(store: Any, who: Any) -> tuple[str, str, str] | None:
    """(principal, sender, via) of a write made by `who` when it is an agent's (its sender a bot), else None. `who` may
    be any object with an `actor` (Maintenance's Agent Ops is one)."""
    seen = SimpleNamespace(
        actor=str(who.actor), task_actor=str(getattr(who, "task_actor", "") or ""), via=getattr(who, "via", "") or ""
    )
    found: Any = ORC.checked_as(seen, store.settings.assistant_bot)
    if not found or not H.is_bot(found[1]):
        return None
    return str(found[0]), str(found[1]), str(found[2])


def check(store: Any, primary: Any, who: Any, link: str, operation: str, output: str) -> Found | None:
    """`check_as` for a write made by `who`: None when its sender is not a bot (a person's own write is never gated)."""
    found = agent_of(store, who)
    if not found:
        return None
    return check_as(store, primary, found[0], found[1], found[2], link, operation, output)


def would_write(store: Any, who: Any, request: Any, test: Callable[[Any], Any]) -> bool:
    """Read only, before a check: whether the write would be made now, so no call is spent on one that will not. Not
    when its Idempotency-Key is missing or too long, or already has an answer (a replay writes nothing), nor when `test(c)` (the write's own
    checks, read now) is false or refuses. The write runs its checks again inside itself."""
    key = request.headers.get("idempotency-key") or ""
    if not key or len(key) > 200:
        return False  # the write refuses it (Store.mutate)
    try:
        with store.read() as c:
            if store.saved(c, who, request.url.path, key):
                return False
            return bool(test(c))
    except Problem:
        return False


def is_agent(store: Any, who: Any) -> bool:
    """Whether a write by `who` is an agent's, which `check` checks: its sender is a bot."""
    found: Any = ORC.checked_as(who, store.settings.assistant_bot)
    return bool(found) and bool(H.is_bot(found[1]))


def key_digest(key: str) -> str:
    """What an event keeps of a write's Idempotency-Key."""
    return hashlib.sha256(str(key).encode()).hexdigest()[:32]


def logged(
    c: Any, actor: str, link: str, key: str, actions: tuple[str, ...] = OUTCOMES, would: bool | None = None
) -> bool:
    """Whether `actor`'s write on `link` under Idempotency-Key `key` already has an outcome event among `actions`
    (within KEY_DAYS): a retry, which logs no second one. `would`: only an event that was (True) or was not (False) a
    would-be outcome counts, so a logged would-be refusal never hides the first one carried out. One seek on
    events_action_target per action."""
    marked = "" if would is None else " AND ifnull(json_extract(detail, '$.would'), 0)=?"
    return bool(
        c.execute(
            f"SELECT 1 FROM events WHERE action IN ({','.join('?' * len(actions))}) AND target=? AND created_at>=? "
            "AND actor=? AND json_extract(detail, '$.key')=?" + marked + " LIMIT 1",
            (
                *actions,
                "link:" + link,
                H.shift(H.now(), days=-KEY_DAYS),
                actor,
                key_digest(key),
                *(() if would is None else (int(would),)),
            ),
        ).fetchone()
    )


def record(c: Any, found: Found | None, stopped: bool = False) -> Any:
    """The one outcome event of a checked write, in the caller's transaction, inside its own savepoint: a failure is
    logged and leaves the write as it was. `stopped`: the write was not made because of it (email's held path, a
    proxied tool's refusal: every Enforced link's); otherwise a refusal or a hold is what would have happened."""
    if not found:
        return None
    detail: dict[str, Any] = {"operation": found["operation"], "rules": found["rules"]}
    if found["broken"]:
        detail["broken"] = found["broken"]
    if found["unchecked"]:
        detail["unchecked"] = found["unchecked"]
    if found["outcome"] != "passed" and not (stopped or enforced(found["link"])):
        detail["would"] = True
    if found["for"] != found["actor"]:
        detail["for"] = found["for"]
    target = "link:" + found["link"]
    # Not judged (or the judge out) and nothing found: its own outcome, counted apart from a write that passed.
    action = "rules.unchecked" if found["unchecked"] and found["outcome"] == "passed" else "rules." + found["outcome"]
    if found.get("key"):
        # The caller's Idempotency-Key, as a digest: a retry under it within KEY_DAYS with the same outcome, carried out
        # or not alike, logs no second event.
        detail["key"] = key_digest(found["key"])
        if logged(c, found["actor"], found["link"], found["key"], (action,), bool(detail.get("would"))):
            return None
    c.execute("SAVEPOINT rule_link")
    try:
        row = H.event(c, found["actor"], action, target, detail)
    except Exception:
        c.execute("ROLLBACK TO rule_link")
        c.execute("RELEASE rule_link")
        LOG.exception("A link's rule check outcome could not be logged")
        return None
    c.execute("RELEASE rule_link")
    return row


def mailed(found: Any, result: Any) -> Found:
    """The email link's outcome from the decision the mail's own gate applied (email_sending.rule_gate), which holds a
    mail for real: `found` is (principal, sender, via) and `result` what `mail_decide` (or its structured fallback)
    answered, with `rules`, the rule ids that decision used (a hold's, a warning's, a consumed approval's)."""
    used: list[Any] = result.get("rules") or []
    applied = sorted({str(r) for r in used if r})
    return {
        "link": "email",
        "actor": found[1],
        "for": found[0],
        "operation": "mail",
        "outcome": "held" if result.get("outcome") == "held" else "passed",
        "rules": applied,
        "broken": applied,
        # Kept when the decision went on unchecked, an approved mail's over-budget recheck included.
        "unchecked": str(result.get("unchecked") or ("unchecked" if result.get("outcome") == "unchecked" else "")),
    }


def unchecked(principal: str, sender: str, link: str, operation: str, reason: str) -> Found:
    """The outcome of an agent's write that is not judged (eligible only after its check): nothing found, recorded as
    `rules.unchecked` with `reason`."""
    return {
        "link": link,
        "actor": sender,
        "for": principal,
        "operation": operation,
        "outcome": "passed",
        "rules": [],
        "broken": [],
        "unchecked": reason,
    }


def unchecked_for(store: Any, who: Any, link: str, operation: str, reason: str) -> Found | None:
    """`unchecked` for a write made by `who`: None when it is not an agent's (`check`)."""
    found: Any = ORC.checked_as(who, store.settings.assistant_bot)
    if not found or not H.is_bot(found[1]):
        return None
    return unchecked(found[0], found[1], link, operation, reason)


# ----------------------------------------------------------------------------- Rules › Links
def enforced(link: str) -> bool:
    """Whether a link's path stops a write that breaks a rule: email (ENFORCED_LINKS) and every proxied tool."""
    return link in ENFORCED_LINKS or link.startswith(TOOL)


def mode(link: str) -> str:
    """A link's mode, what its path does: Enforced where it stops a write (`enforced`), else Informed only."""
    return ENFORCED if enforced(link) else INFORMED


def counts(c: Any, links: dict[str, str]) -> dict[str, dict[str, int]]:
    """{link id: {passed, refused, held, unchecked}}, each since its own time (`links`: {link id: since}), in one query:
    the (target, since) pairs as a json_each list, each a seek on events_action_target (action, target, created_at).
    CROSS JOIN keeps that order: SQLite can otherwise take every event of the actions and scan the whole list for each."""
    found = {link: {"passed": 0, "refused": 0, "held": 0, "unchecked": 0} for link in links}
    rows: Any = c.execute(
        "WITH want(target, since) AS (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)) "
        "SELECT e.action, e.target, count(*) FROM want w CROSS JOIN events e ON e.action IN (?,?,?,?) AND e.target=w.target "
        "AND e.created_at>=w.since GROUP BY e.action, e.target",
        (json.dumps([["link:" + link, since] for link, since in links.items()]), *OUTCOMES),
    )
    for action, target, n in rows:
        found[str(target)[5:]][str(action)[6:]] = int(n)
    return found


def listing(c: Any, who: Any, admins: Any, auth: Any, now: str | None = None) -> dict[str, Any]:
    """Every link: Enforced or Informed only with its outcomes over the last DAYS, then the Not covered paths. A tool is
    listed only to a reader who may know it exists (api_tools.visible)."""
    from . import api_tools as _api_tools

    api_tools: Any = _api_tools
    rows_read: list[Any] = c.execute("SELECT * FROM tools ORDER BY lower(name), id LIMIT ?", (TOOLS_LISTED,)).fetchall()
    tools = [t for t in rows_read if api_tools.visible(c, who, t, admins, auth)]
    covered = {str(t["id"]): _proxied(t) for t in tools}  # each tool classified once
    links: list[tuple[str, str]] = [
        *FIXED.items(),
        *((TOOL + str(t["id"]), str(t["name"] or t["id"])) for t in tools if covered[str(t["id"])]),
    ]
    since = str(H.shift(now or H.now(), days=-DAYS))
    # A tool's counts start when this tool was made: events of an earlier tool under the same id are not its own.
    made = {"tool:" + str(t["id"]): str(t["created_at"] or "") for t in tools}
    seen = counts(c, {link: max(since, made.get(link, "")) for link, _ in links})
    rows: list[dict[str, Any]] = [
        {"id": link, "name": name, "mode": mode(link), "counts": seen[link]} for link, name in links
    ]
    rows += [
        {"id": "tool:" + str(t["id"]), "name": str(t["name"] or t["id"]), "mode": NOT_COVERED, "counts": None}
        for t in tools
        if not covered[str(t["id"])]
    ]
    rows += [{"id": link, "name": name, "mode": NOT_COVERED, "counts": None} for link, name in UNCOVERED.items()]
    return {"links": rows, "days": DAYS}


def _proxied(tool: Any) -> bool:
    """A tool whose writes go through the proxy, at the tool's level (credentials.writes_by_proxy): an ads, payments or
    CRM tool by its write-key policy (Google Ads and one the proxy cannot call are Not covered, whatever their
    delivery), any other by its own delivery."""
    from . import credentials as _credentials

    credentials: Any = _credentials
    return tool["kind"] == "api" and bool(credentials.writes_by_proxy(tool))


router = api_routing.router()


@router.get(
    "/api/v2/rule-links",
    **api_v2(
        "Rules",
        "listRuleLinks",
        "Rules › Links (owner, Admins): each way out, Enforced or Informed only with 30 days of checked writes, or "
        "Not covered",
        "RuleLinkList",
    ),
)
def rule_links(request: Request, deps: Injected) -> dict[str, Any]:
    """Rules › Links: every way out, its mode and its last 30 days of checked writes. The owner and Admins, in
    person: never a support session."""
    store = deps.store
    auth = deps.auth
    vault: Vault = request.app.state.vault
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
    if who.support or who.role not in ("owner", "human") or not auth.bot_admin(who):  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
        raise Problem("forbidden", "Only an owner or an admin reads Rules › Links", 403)
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:  # its read() is typed loosely
        return listing(c, who, vault.admins, auth)  # pyright: ignore[reportUnknownMemberType] - Vault is untyped
