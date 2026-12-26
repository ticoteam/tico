# pyright: strict
"""The Tools chat's key detector, server side (spec tools-chat-key-drop). The browser runs the same rules
(ui/app/secret-drop.ts) on a paste before it reaches the text box; this one is the backstop on every message a person
puts into the Tools owner's conversation, from any client, before it is stored or reaches a model.

The rules are `secret_rules.json`, beside this file, served at GET /api/v2/secret-rules for a browser paste check.
No browser client is in this repo at this commit; `backend/tests/fixtures/secret_drop_cases.json` is run by this
file's own tests (test_secret_drop.py, test_task_text_keys.py), so those cases pin this detector only.

  RULES                      the rule file, read once
  normalize(text)            NFKC, zero-width characters removed: what both sides scan
  scan(text)                 [Item]: each secret found, in text order
  holds(text)                whether `scan` would find any, stopping at the first
  guarded(c, thread)         whether a thread is a person's conversation with the Tools page's owner
  refuse(c, thread, author, text, via)  raises 422 looks_like_key when the backstop refuses the text

An Item is a dict: tier ('certain'), rule, kind, service, name, type (a credential kind), username,
start, end (offsets in the normalized text) and value. Nothing here logs or returns a value outside an Item.
"""

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

RULES_PATH = Path(__file__).with_name("secret_rules.json")
TOOLS_PAGE = "tools"
COPY_WEB = "This looks like a key. Save it instead?"
COPY_ELSEWHERE = (
    "This looked like a key, so Tico didn't keep it. It is still in {where}: delete it there, then drop it in Tools."
)
WHERE = {"slack": "Slack", "email": "your mail", "mail": "your mail", "sms": "your messages", "phone": "your messages"}

Item = dict[str, Any]


@lru_cache(maxsize=1)
def rules() -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(RULES_PATH.read_text(encoding="utf-8")))


def _flags(letters: str) -> int:
    return (re.I if "i" in letters else 0) | (re.M if "m" in letters else 0)


@lru_cache(maxsize=256)
def _re(pattern: str, flags: str = "") -> "re.Pattern[str]":
    return re.compile(pattern, _flags(flags))


def normalize(text: str) -> str:
    return _re(str(rules()["zero_width"])).sub("", unicodedata.normalize("NFKC", text or ""))


def _service_near(text: str, start: int) -> str:
    """The service named last before `start` on the same line (at most 80 characters back), or ''."""
    window, best, at = text[max(0, start - 80) : start].lower(), "", -1
    window = window[window.rfind("\n") + 1 :]
    for svc in cast("list[dict[str, str]]", rules()["services"]):
        for m in _re("(?<![a-z0-9])(?:" + svc["re"] + ")(?![a-z0-9])").finditer(window):
            if m.start() > at:
                best, at = svc["service"], m.start()
    return best


def _env_name(text: str) -> str:
    return _re("_+").sub("_", _re("[^A-Z0-9_]").sub("_", text.upper())).strip("_")


def _prefixed(service: str, base: str) -> str:
    return (_env_name(service) + "_" + base) if service and not base.startswith(_env_name(service) + "_") else base


def _certain(text: str, rule: dict[str, Any]) -> "Iterator[Item]":
    for m in _re(str(rule["re"]), str(rule.get("flags", ""))).finditer(text):
        group = next((g for g in cast("list[int]", rule["group"]) if m.start(g) >= 0), -1)
        if group < 0 or m.end(group) <= m.start(group):
            continue
        value = m.group(group)
        kind = str(rule["kind"])
        service = str(rule.get("service", "")) or _service_near(text, m.start())
        username = m.group(int(rule["user"])) if rule.get("user") else ""
        if rule["id"] == "url_login":
            scheme = text[m.start() : text.index("://", m.start())]
            if _re(str(rules()["db_schemes"]), "i").match(scheme):
                service = "Database"
        name = rule.get("name") or _prefixed(service, str(rule.get("base", "")))
        if kind == "Login":
            kind = (service + " login") if service else "Login"
        yield {
            "tier": "certain",
            "rule": rule["id"],
            "kind": kind,
            "service": service,
            "name": name,
            "type": rule["type"],
            "username": username,
            "start": m.start(group),
            "end": m.end(group),
            "value": value,
        }


def holds(text: str) -> bool:
    """Whether `scan` would find a secret. It stops at the first, where `scan` compares each match with every one
    before it: for a long text that only has to be refused."""
    t = normalize(text)
    return any(True for rule in cast("list[dict[str, Any]]", rules()["certain"]) for _ in _certain(t, rule))


def scan(text: str) -> list[Item]:
    """Each secret in `text` (normalized first), in text order. Rules run in the file's order and a later rule's match
    that overlaps an earlier one is dropped."""
    t = normalize(text)
    taken: list[Item] = []
    for rule in cast("list[dict[str, Any]]", rules()["certain"]):
        for item in _certain(t, rule):
            if not any(item["start"] < other["end"] and other["start"] < item["end"] for other in taken):
                taken.append(item)
    taken.sort(key=lambda i: i["start"])
    seen: dict[str, int] = {}
    for item in taken:
        n = seen[item["name"]] = seen.get(item["name"], 0) + 1
        if n > 1:
            item["name"] = item["name"] + "_" + str(n)
    return taken


def guarded(c: "sqlite3.Connection", thread: dict[str, Any] | None) -> bool:
    """A person's conversation with the Tools page's owner: a DM root whose one other member is that bot, or its
    Home (page-owner chat: one chat per bot). Sub-threads under it are guarded with it. The page's own owner only: the
    General Manager standing in for a company with no Tools owner keeps its ordinary chat (page_owners fallback)."""
    from . import page_owners, threads

    if not thread:
        return False
    bot = page_owners.owner(c, TOOLS_PAGE, fallback=False)
    if not bot:
        return False
    root = cast("dict[str, Any]", threads.root_of(c, thread))  # pyright: ignore[reportUnknownMemberType]
    audience = threads.audience_of(root)  # pyright: ignore[reportUnknownMemberType]
    if audience in threads.HOME_AUDIENCES:
        return str(threads.home_owner(root) or "") == bot  # pyright: ignore[reportUnknownMemberType]
    if audience in ("personal", "participants"):
        members = cast("list[str]", threads._dm_members(c, root))  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        return bot in members and all(m == bot or not m.startswith("bot:") for m in members)
    return False


def refuse(
    c: "sqlite3.Connection",
    thread: dict[str, Any] | None,
    author: str,
    text: str,
    via: str | None = None,
) -> None:
    """Refuse a key in a person's message to the Tools owner before the message is stored or read."""
    if not str(author).startswith("human:") or not text or not guarded(c, thread):
        return
    refuse_found(scan(text), via)


def refuse_found(found: list[Item], via: str | None = None) -> None:
    from .store import Problem

    if found:
        where = WHERE.get(str(via or "").lower())
        raise Problem("looks_like_key", COPY_ELSEWHERE.format(where=where) if where else COPY_WEB, 422)


def refuse_start(c: "sqlite3.Connection", author: str, members: list[str], text: str) -> None:
    """The backstop for a DM's first message, before the DM exists: a DM with the Tools page's owner alone."""
    from . import page_owners
    from .store import H

    if not str(author).startswith("human:") or not text:
        return
    bot = page_owners.owner(c, TOOLS_PAGE, fallback=False)
    others = {str(H.resolve_actor(c, m) or m) for m in members} - {author}  # pyright: ignore[reportUnknownMemberType]
    if bot and others == {bot}:
        refuse_found(scan(text))
