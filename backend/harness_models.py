"""The models each harness reports it runs, merged onto the model table (providers.MODEL_CATALOG).

A ChatGPT plan's Codex lists its models with their efforts on each usage read (claude_login.usage_result,
`codex_models`), and a computer's Antigravity lists its own in readiness (`listed_models`, read from `agy models`).
Once any of them has reported for a runtime, that runtime offers what was reported:

- a table row a report lists takes the reported efforts, in the harness's order, and the harness's default;
- a reported model the table has no row for gets a row of its own (no price, so no cost estimate);
- a table row nothing reports is `deprecated`: a bot already on it still shows it, nothing new picks it.

The table keeps what only it knows: labels, prices, `recommended`, `deprecated`, context windows. A runtime nothing has
reported for (no plan, only older computers) keeps the table as it is. Every picker and every check of a model or effort
choice reads `catalog(c)`, so what a picker offers always saves.
"""

import json
from typing import Any

from . import providers, read_cache
from .harnesses import attach_harnesses

Row = dict[str, Any]

# Efforts a harness lists that a Tico turn cannot run, never offered. Codex's `persistent` (gpt-6.3-astra, Codex 0.177)
# is a mode for work that runs a day or more: the model gets a 24-hour deadline that renews every 12 hours and is told
# to keep going, and the mode stays on the Codex thread, which Tico keeps between turns. A Tico run ends at 24 hours
# (runner-rs/src/execute.rs DEFAULT_RUN_MINUTES, and the Gateway credential's lifetime), and the bot's chat waits on the
# running turn meanwhile.
UNDRIVABLE_EFFORTS = frozenset({"persistent"})


def _offered_on(runtime: str, slug: str) -> bool:
    """Whether a model a harness lists may be offered on `runtime`. Antigravity also lists other makers' models
    (`claude-opus-5-5`, whose id is Claude Code's row) and its orchestrators, which route between models and take no
    thinking level: only its own Gemini models are offered there."""
    if runtime == "antigravity":
        return slug.startswith("gemini-") and "orchestrator" not in slug
    return True


def _add(listed: dict[str, Row], reported: list[Any]) -> None:
    """Fold one report's rows into `listed` (slug -> row): efforts in first-seen order, the first default and name."""
    for m in reported:
        if not isinstance(m, dict) or not isinstance(m.get("slug"), str) or not m["slug"]:
            continue
        seen = listed.setdefault(m["slug"], {"efforts": [], "default_effort": None, "display_name": None})
        seen["efforts"] += [e for e in m.get("efforts") or () if isinstance(e, str) and e not in seen["efforts"]]
        seen["default_effort"] = seen["default_effort"] or m.get("default_effort")
        seen["display_name"] = seen["display_name"] or m.get("display_name")


# Each connected computer's runtime rows that carry a reported list. Stored readiness that is not JSON reads as none.
_LISTED_SQL = (
    "SELECT r.key, json_extract(r.value,'$.listed_models') FROM runners_with_state s, "
    "json_each(CASE WHEN json_valid(s.readiness) THEN s.readiness ELSE '{}' END,'$.runtimes') r "
    "WHERE s.revoked_at IS NULL AND json_type(r.value,'$.listed_models')='array'"
)


def reports(c: Any) -> dict[str, dict[str, Row]]:
    """{runtime: {slug: {efforts, default_effort, display_name}}} for each runtime a harness has reported a list for:
    the Codex models of every connected ChatGPT plan, and each computer's readiness lists. A runtime with no report is
    absent; one whose reports list nothing maps to {}."""
    from . import claude_login

    out: dict[str, dict[str, Row]] = {}
    connected = "SELECT id FROM model_subscriptions WHERE kind='codex_login' AND status<>'needs_reconnect'"
    for sub in c.execute(connected).fetchall():
        kept = claude_login._usage_meta(c, sub["id"]).get("codex_models")
        if isinstance(kept, list):
            _add(out.setdefault("codex", {}), kept)
    for runtime, text in c.execute(_LISTED_SQL).fetchall():
        try:
            listed = json.loads(text)
        except (TypeError, ValueError):
            continue
        _add(out.setdefault(str(runtime), {}), listed)
    return out


def _label(slug: str, name: Any) -> str:
    """A reported model's name as the table writes names: lower case, words apart ("GPT-6.3-Astra" -> "gpt 6.3 astra")."""
    text = name if isinstance(name, str) and name.strip() else slug
    return " ".join(text.replace("-", " ").split()).lower()[:80]


def _default(*choices: Any, takes: tuple[str, ...]) -> str:
    return next((e for e in choices if e in takes), takes[0] if takes else "")


def merge(rows: Any, reported: dict[str, dict[str, Row]]) -> list[Row]:
    """`rows` (the model table) as the harnesses that reported list them (module doc)."""
    out: list[Row] = []
    known: set[str] = set()
    for row in rows:
        known.add(row["id"])
        listed = reported.get(row.get("runtime") or "")
        if listed is None:
            out.append(row)
            continue
        plan = listed.get(row["id"])
        named = tuple(e for e in plan["efforts"] if e not in UNDRIVABLE_EFFORTS) if plan else ()
        # A harness that lists the model with no effort says nothing about them: the table's stand.
        takes = named if plan and plan["efforts"] else tuple(row.get("efforts") or ())
        if plan is None or (plan["efforts"] and not takes):
            out.append({**row, "deprecated": True})
            continue
        default = _default(plan["default_effort"], row.get("default_effort"), takes=takes)
        out.append({**row, "efforts": list(takes), "default_effort": default})
    for runtime, listed in reported.items():
        provider = providers.runtime_provider(runtime)
        if not provider:
            continue
        added: list[Row] = []
        for slug, plan in listed.items():
            # An id the table or the Gateway's lineup already gives another runtime is never a second row.
            if slug in known or providers.MODEL_BY_ID.exact(slug) is not None or not _offered_on(runtime, slug):
                continue
            takes = tuple(e for e in plan["efforts"] if e not in UNDRIVABLE_EFFORTS)
            if plan["efforts"] and not takes:
                continue
            added.append(
                attach_harnesses(
                    {
                        "id": slug,
                        "label": _label(slug, plan["display_name"]),
                        "runtime": runtime,
                        "provider": provider,
                        "efforts": list(takes),
                        "default_effort": _default(plan["default_effort"], takes=takes),
                    }
                )
            )
        # After the runtime's own rows, so a picker lists a provider's models together.
        at = max((i + 1 for i, row in enumerate(out) if row.get("runtime") == runtime), default=len(out))
        out[at:at] = added
    return out


class Catalog:
    """The company's model table (`catalog`): its rows in order, and a row by id. An id it does not list (a Gateway id
    the lineup finds, a retired alias) is looked up in providers.MODEL_BY_ID, as before."""

    def __init__(self, rows: list[Row]):
        self.rows = rows
        self._by_id = {row["id"]: row for row in rows}

    def get(self, key: Any, default: Any = None) -> Any:
        found = self._by_id.get(key) if isinstance(key, str) else None
        return found if found is not None else providers.MODEL_BY_ID.get(key, default)

    def __getitem__(self, key: Any) -> Row:
        found = self.get(key)
        if found is None:
            raise KeyError(key)
        return found

    def __contains__(self, key: Any) -> bool:
        return self.get(key) is not None

    def values(self) -> list[Row]:
        return self.rows


def catalog(c: Any) -> Catalog:
    """The model table as this company's harnesses report it (module doc), read once per snapshot. Shared: callers
    never change its rows."""
    return read_cache.value(
        c, ("harness_models",), lambda: Catalog(merge(providers.MODEL_CATALOG, reports(c))), shared=True
    )
