# pyright: strict
"""The company file's market part, as Market writes it (backend/company_import.py import_strategy reaches it through
backend/area_hooks.py, filled by backend/modules/market/registration.py): the market by spend (definition, segments and
their sizes `proposed`, each size on its evidence), its players as market entities with their sites watched, and the
setup page's posts filed as market insights for the Librarian's next pass. Each part the app refuses is left out and
named in `skipped` (company_import's `_best_effort`), and the rest of the import goes on."""

from typing import Any, cast
from urllib.parse import urlsplit

from backend import company_import

from . import market, market_spend, market_watch

MK: Any = market  # untyped modules, used with the types they have
MS: Any = market_spend
MW: Any = market_watch
CI: Any = company_import


def _safe_url(url: Any) -> Any:
    """The address, or "" for one with a user name or password in it, or one that can't be read. The file's check
    refuses both already; this keeps a credential out of market evidence whatever wrote the plan."""
    try:
        parts = urlsplit(str(url or ""))
        return url if parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc else ""
    except ValueError:
        return ""


def _segment_id(c: Any, key: str) -> str:
    """A free id for a file's segment: `segment/<key>`, or with -2, -3 ... when the market graph has it (the root
    set_definition made from the same words, say)."""
    base = "segment/" + key
    n, found = 1, base
    while MK.entity(c, found):
        n += 1
        found = "%s-%d" % (base, n)
    return found


def _own_company(c: Any, actor: str, name: str, evidence: Any) -> str:
    """`company/self`, the centre of the market graph, made when the graph has none yet."""
    if not MK.entity(c, MK.OWN_COMPANY_ID):
        MK.create_entity(
            c,
            actor,
            type="organization",
            name=name,
            summary=name + ".",
            evidence_ids=[evidence],
            force=True,
            entity_id=MK.OWN_COMPANY_ID,
        )
    return MK.OWN_COMPANY_ID


def import_segments(
    c: Any, actor: str, market: dict[str, Any], company: str, skipped: list[dict[str, Any]]
) -> dict[str, str]:
    """The definition and its segments, each size `proposed` on its own evidence, `ours` as the company's
    `operates_in`, and `next` on the segment's properties. Only on a market not defined yet: a team that defined its
    own keeps it. {file segment key: segment id}."""
    definition: dict[str, Any] = market["definition"]
    segments: list[dict[str, Any]] = market["segments"]
    if cast("dict[str, Any]", MS.definition(c) or {}).get("root") or not (definition["root"] or segments):
        return {}
    MS.set_definition(
        c,
        actor,
        {
            "root_name": definition["root"] or company + " market",
            "description": definition["in"],
            "includes": [definition["in"]] if definition["in"] else None,
            "excludes": [definition["out"]] if definition["out"] else None,
            "year": definition["year"],
        },
    )
    root = MS.definition(c)["root"]
    evidence = MS.definition_evidence(c, actor)
    by_key: dict[str, dict[str, Any]] = {s["key"]: s for s in segments}

    def depth(segment: dict[str, Any]) -> int:
        n, at = 1, segment
        while at["parent"] in by_key:
            n, at = n + 1, by_key[at["parent"]]
        return n

    ids: dict[str, str] = {}
    for segment in sorted(segments, key=depth):  # a parent before its sub-segments
        parent: Any = ids.get(segment["parent"], root) if segment["parent"] else root
        if depth(segment) > MS.MAX_DEPTH or (segment["parent"] and segment["parent"] not in ids):
            skipped.append(
                {
                    "part": "company_file_segment",
                    "reason": "%s is deeper than %d levels or under a segment "
                    "left out" % (segment["name"] or segment["key"], MS.MAX_DEPTH),
                }
            )
            continue

        def made(segment: dict[str, Any] = segment, parent: Any = parent) -> str:
            # Forced past a name the tree already has: a segment named like the root is still the file's own. Its own
            # places (`regions`) are said in its summary, where a bot reads a segment.
            serves: list[str] = segment.get("regions") or []
            properties: dict[str, object] = {"next": True} if segment["next"] else {}
            seg = MS._new_segment(
                c,
                actor,
                segment["name"] or segment["key"],
                summary=("Serves: " + "; ".join(serves) + ".") if serves else "",
                evidence_ids=[evidence],
                parent=parent,
                entity_id=_segment_id(c, segment["key"]),
                properties=properties or None,
                force=True,
            )
            urls = [u for u in map(_safe_url, segment["evidence"]) if u]
            if segment["usd"] is not None and urls:
                MS.create_size(
                    c,
                    actor,
                    {
                        "segment_id": seg["id"],
                        "method": segment["method"],
                        "spend_usd": segment["usd"],
                        "low_usd": segment["usd"],
                        "high_usd": segment["usd"],
                        "arithmetic": segment["arithmetic"],
                        "evidence": [{"source_url": u, "source_kind": "other"} for u in urls],
                        "year": definition["year"],
                        "confidence": "low",
                    },
                )
            if segment["ours"]:
                MK.create_edge(
                    c,
                    actor,
                    src=_own_company(c, actor, company, evidence),
                    rel="operates_in",
                    dst=seg["id"],
                    evidence_ids=[evidence],
                )
            return seg["id"]

        found = CI._best_effort(c, "company_file_segment", made, skipped)
        if found:
            ids[segment["key"]] = found
    return ids


def import_players(
    c: Any,
    actor: str,
    players: list[dict[str, Any]],
    segments: dict[str, str],
    company: str,
    skipped: list[dict[str, Any]],
) -> list[str]:
    """Each player a company on the market graph, in its segments and competing with the company, its site a
    watched page. [entity id]."""
    made: list[str] = []
    for player in players:
        player = {**player, "url": _safe_url(player["url"])}

        def one(player: dict[str, Any] = player) -> str:
            host: str = (
                (urlsplit(cast(str, player["url"])).hostname or "").removeprefix("www.") if player["url"] else ""
            )
            evidence, _ = MK.create_evidence(
                c,
                actor,
                source_url=player["url"],
                source_kind="site" if host else "other",
                our_read="A player in the market, named in the company file from setup.",
            )
            # Forced past a shared domain: two players the page found on one site (a marketplace, say) are still two.
            entity, _ = MK.create_entity(
                c,
                actor,
                type="organization",
                name=player["name"],
                external_ids={"domain": host} if host else None,
                evidence_ids=[evidence["id"]],
                force=True,
            )
            for key in player["segments"]:
                if key in segments:
                    MK.create_edge(
                        c, actor, src=entity["id"], rel="operates_in", dst=segments[key], evidence_ids=[evidence["id"]]
                    )
            MK.create_edge(
                c,
                actor,
                src=entity["id"],
                rel="competes_with",
                dst=_own_company(c, actor, company, evidence["id"]),
                evidence_ids=[evidence["id"]],
            )
            return entity["id"]

        entity_id = CI._best_effort(c, "company_file_player", one, skipped)
        if entity_id:
            made.append(entity_id)
            if player["url"]:
                url: str = player["url"]
                CI._best_effort(
                    c,
                    "company_file_watch",
                    lambda entity_id=entity_id, url=url: MW.add(c, actor, entity_id, url, "home"),
                    skipped,
                )
    return made


def import_posts(c: Any, actor: str, posts: list[dict[str, Any]], skipped: list[dict[str, Any]]) -> list[str]:
    """The posts the setup page found, filed as market insights (`new`) for the Librarian's daily curate."""
    filed: list[str] = []
    for post in posts:
        if not _safe_url(post["url"]):
            skipped.append({"part": "company_file_post", "reason": "an address with a user name or password"})
            continue

        def insight(post: dict[str, Any] = post) -> Any:
            return MK.report(
                c,
                actor,
                kind="other",
                about="Listening: " + post["tag"],
                claim=post["title"] or post["url"],
                source_url=post["url"],
                confidence="low",
                source_ref="company-file:" + post["url"],
            )

        found = CI._best_effort(c, "company_file_post", insight, skipped)
        if found:
            filed.append(found["id"])
    return filed
