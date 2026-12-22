"""Single canonical org-chart ancestry and subtree walk for Tico permissions and authority.

Replaces duplicate `above` / `manages` chain walkers across auth, people, goals, task_caps, leaving, and
automation_access so every permission check agrees on who sits above whom on the org chart.
"""

from collections.abc import Callable, Iterable, Mapping
from functools import cache
from typing import Any

from . import hubdb_core as H


def walk(start: str, step: Callable[[str], str], *, skip: Iterable[str] = ()) -> list[str]:
    """Cycle-safe chain walk from `start` (excluded) following `step(node) -> parent`, nearest first."""
    seen = set(skip)
    if start:
        seen.add(start)
    out: list[str] = []
    cur = step(start) if start else ""
    while cur and cur not in seen:
        seen.add(cur)
        out.append(cur)
        cur = step(cur)
    return out


def bot_above(parents: Mapping[str, str], me: str, slug: str) -> bool:
    """Whether bot `me` sits above `slug` in a `{bot: reports_to}` mapping."""
    return me in walk(slug, lambda cur: parents.get(cur, ""))


def person_chain(people: list[dict[str, Any]], pid: str) -> set[str]:
    """Everyone above `pid` in a `people` list (left or not), plus the top sentinel `""`."""
    managers = {p["id"]: p.get("reports_to") or "" for p in people}
    return set(walk(pid, lambda cur: managers.get(cur, ""))) | {""}


def _group_parent(
    gid: str,
    roster: dict[str, Any] | None,
    entries: Mapping[str, Any] | None,
    *,
    archived: Iterable[str] = (),
    use_group_lead: bool = False,
    follow_parent: bool | None = None,
) -> str:
    from . import people as P

    group = ((roster or {}).get("org_groups") or {}).get(gid) or {}
    if use_group_lead:
        from . import groups as G

        lead = G.lead_of(gid, roster or {}, entries or {}) if group else ""
        if lead:
            if lead.startswith("bot:"):
                if lead[4:] not in set(archived or ()):
                    return "b:" + lead[4:]
            elif lead.startswith("human:"):
                return "p:" + lead[6:]
            elif lead.startswith("person:"):
                return "p:" + lead[7:]
            else:
                return "p:" + P._clean(lead)
    boss = P._clean(group.get("reports_to"))
    if boss:
        return "p:" + boss
    if (use_group_lead if follow_parent is None else follow_parent) and group.get("parent"):
        return "g:" + P._clean(group.get("parent"))
    return ""


def _above(actor: str, step: Callable[[str], str]) -> list[str]:
    """The people and bots a chart's `step` leads to from `actor`, nearest first, stepping through its groups."""
    kind = H.actor_kind(actor)
    if kind not in ("bot", "human"):
        return []
    out: list[str] = []
    for key in walk(("b:" if kind == "bot" else "p:") + H.actor_id(actor), step):
        head, _, rest = key.partition(":")
        if head == "p":
            out.append(H.human_actor(rest))
        elif head == "b":
            out.append(H.bot_actor(rest))
    return out


def _stepper(
    roster: dict[str, Any] | None,
    entries: Mapping[str, Any] | None,
    archived: Iterable[str],
    *,
    bare_people: bool,
    use_group_lead: bool,
) -> Callable[[str], str]:
    """`step(key) -> parent key` of one chart, for `walk`."""
    from . import people as P

    archived_set = set(archived or ())

    def step(key: str) -> str:
        head, _, rest = key.partition(":")
        if head == "g":
            return _group_parent(rest, roster, entries, archived=archived_set, use_group_lead=use_group_lead)
        if head == "p":
            nxt = P.org_parent("person", rest, roster, entries, archived_set, bare_people)
        elif head == "b":
            nxt = P.org_parent("bot", rest, roster, entries, archived_set, bare_people)
        else:
            return ""
        if use_group_lead and nxt.startswith("g:"):
            gid = nxt[2:]
            if _group_parent(gid, roster, entries, archived=archived_set, use_group_lead=True) == key:
                # A group's own lead sits above its group; don't bounce back into `g:<gid>` and stop early.
                return _group_parent(
                    gid, roster, entries, archived=archived_set, use_group_lead=False, follow_parent=True
                )
        return nxt

    return step


def ancestors(
    actor: str,
    roster: dict[str, Any] | None,
    entries: Mapping[str, Any] | None,
    archived: Iterable[str] = (),
    *,
    bare_people: bool = False,
    use_group_lead: bool = False,
) -> list[str]:
    """Canonical actors (`human:<id>` or `bot:<id>`) above `actor` on the org chart, nearest first.

    Department groups (`g:<id>`) are stepped through so the returned list contains only people and bots.
    """
    return _above(actor, _stepper(roster, entries, archived, bare_people=bare_people, use_group_lead=use_group_lead))


def is_above(
    c: Any,
    actor: str,
    target: str,
    *,
    roster: dict[str, Any] | None = None,
    entries: Mapping[str, Any] | None = None,
    archived: Iterable[str] | None = None,
    bare_people: bool = True,
    use_group_lead: bool = False,
) -> bool:
    """Whether `actor` sits strictly above `target` on the org chart (DB-backed when roster/entries omitted)."""
    if not actor or not target or actor == target:
        return False
    if roster is None or entries is None or archived is None:
        from . import groups as G

        roster = G._roster(c) if roster is None else roster
        entries = G._configs(c) if entries is None else entries
        archived = G._archived(c) if archived is None else archived
    return actor in ancestors(target, roster, entries, archived, bare_people=bare_people, use_group_lead=use_group_lead)


# The snapshot's key for every active person's and bot's chain (subtree): the stored chart, the same for every reader.
CHAINS = ("org_chains",)


def subtree(
    c: Any,
    actor: str,
    *,
    roster: dict[str, Any] | None = None,
    entries: Mapping[str, Any] | None = None,
    archived: Iterable[str] | None = None,
) -> set[str]:
    """Every active human and bot actor that reports up to `actor` on the org chart (excluding `actor`). The whole chart
    is walked once a snapshot, and each actor asked about reads its part of it; a caller's own rows are walked for it."""
    from . import groups as G
    from . import read_cache

    def chains() -> dict[str, frozenset[str]]:
        people = G._roster(c) if roster is None else roster
        configs = G._configs(c) if entries is None else entries
        gone = set(G._archived(c) if archived is None else archived)
        # Each person, bot and group is stepped from once, however many sit below it.
        step = cache(_stepper(people, configs, gone, bare_people=True, use_group_lead=False))
        active = [H.human_actor(p["id"]) for p in people.get("people") or [] if p.get("id") and not p.get("hidden")]
        active += [H.bot_actor(slug) for slug in configs if slug not in gone]
        return {one: frozenset(_above(one, step)) for one in active}

    stored = roster is None and entries is None and archived is None
    found = read_cache.value(c, CHAINS, chains, shared=True) if stored else chains()
    return {one for one, above in found.items() if one != actor and actor in above}
