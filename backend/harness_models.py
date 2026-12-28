"""The models each harness reports it runs, merged onto the model table (providers.MODEL_CATALOG) in two views.

A ChatGPT plan's Codex lists its models with their efforts on each usage read (claude_login.usage_result,
`codex_models`), a Claude plan's Claude Code its own on the same read (`claude_models`, so a cloud computer with no
Claude login of its own still hears of a new model), and a computer's Antigravity and Claude Code list their own in readiness (`listed_models`, read from
`agy models` and from Claude Code's stream-json `initialize` answer).

`offered(c)`, what the pickers list. Once any report has come for a runtime, that runtime offers what was reported:
- a table row a report lists takes the reported efforts, in the harness's order, and the harness's default;
- a reported model the table has no row for gets a row of its own (no price, so no cost estimate);
- a table row nothing reports is `deprecated`: a bot already on it still shows it, nothing new is offered it;
- so is a model reported only as `legacy` (Claude Code's overflow list of older models), and one with no row is not added.

`accepted(c)`, what every save and run checks a choice against. A report may add to it, never take away: each table row
as it is (its own `deprecated` still applies), its efforts widened by the ones reported for it, and the reported
models the table has no row for. A report that leaves a model out, or a computer that lists less, never makes a save or
a run fail. A `legacy` model counts here like any other, the ones the table has no row for included: it only hides
from what is offered, so a report never refuses a save or a run.

The table keeps what only it knows: labels, prices, `recommended`, `deprecated`, context windows. A runtime nothing has
reported for (no plan, only older computers) keeps the table as it is in both views.
"""

import json
from typing import Any

from clients import harness_manifests as manifests

from . import providers, read_cache
from .harnesses import attach_harnesses
from .store import H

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
    """Fold one report's rows into `listed` (slug -> row): efforts in first-seen order, the first default and name, and
    `legacy` only while every report of the model says so (one computer offering it offers it)."""
    for m in reported:
        if not isinstance(m, dict) or not isinstance(m.get("slug"), str) or not m["slug"]:
            continue
        legacy = m.get("legacy") is True
        seen = listed.setdefault(
            m["slug"], {"efforts": [], "default_effort": None, "display_name": None, "legacy": legacy}
        )
        seen["efforts"] += [e for e in m.get("efforts") or () if isinstance(e, str) and e not in seen["efforts"]]
        seen["default_effort"] = seen["default_effort"] or m.get("default_effort")
        seen["display_name"] = seen["display_name"] or m.get("display_name")
        seen["legacy"] = seen["legacy"] and legacy


# Each computer's runtime rows that carry a non-empty list, from computers not revoked and seen in the last week (the
# bound is the parameter). A list that reads as none is a changed format, not a computer that runs nothing (the runner
# sends none then too). Stored readiness that is not JSON reads as none.
_LISTED_SQL = (
    "SELECT r.key, json_extract(r.value,'$.listed_models') FROM runners_with_state s, "
    "json_each(CASE WHEN json_valid(s.readiness) THEN s.readiness ELSE '{}' END,'$.runtimes') r "
    "WHERE s.revoked_at IS NULL AND s.last_seen_at>=? AND json_type(r.value,'$.listed_models')='array' "
    "AND json_array_length(r.value,'$.listed_models')>0"
)
STALE_DAYS = 7


def _lists_itself(runtime: str) -> bool:
    """Whether `runtime`'s CLI lists its models in readiness (`model_list = "command"`, or `model_report =
    "initialize"`). Codex's list comes from its plan's usage read instead, so a computer's row naming one for any other
    runtime is not read."""
    caps = manifests.caps(runtime)
    return caps.get("model_list") == "command" or caps.get("model_report") == "initialize"


def reports(c: Any) -> dict[str, dict[str, Row]]:
    """{runtime: {slug: {efforts, default_effort, display_name}}} for each runtime a harness has reported a list for:
    the Codex models of every connected ChatGPT plan, the Claude Code models of every connected Claude plan, and each
    recent computer's readiness lists. A runtime with no report is absent; a ChatGPT plan that lists nothing maps Codex
    to {} (a Claude plan's list is never empty)."""
    from . import claude_login

    out: dict[str, dict[str, Row]] = {}
    connected = (
        "SELECT id, kind FROM model_subscriptions WHERE kind IN ('codex_login','claude_login') "
        "AND status<>'needs_reconnect'"
    )
    for sub in c.execute(connected).fetchall():
        key, runtime = ("codex_models", "codex") if sub["kind"] == "codex_login" else ("claude_models", "claude")
        kept = claude_login._usage_meta(c, sub["id"]).get(key)
        if isinstance(kept, list) and (kept or runtime == "codex"):
            _add(out.setdefault(runtime, {}), kept)
    since = H.shift(H.now(), days=-STALE_DAYS)
    for runtime, text in c.execute(_LISTED_SQL, (since,)).fetchall():
        if not _lists_itself(str(runtime)):
            continue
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


def _drivable(efforts: Any) -> tuple[str, ...]:
    return tuple(e for e in efforts or () if e not in UNDRIVABLE_EFFORTS)


def _with_added(out: list[Row], known: set[str], reported: dict[str, dict[str, Row]], offer: bool) -> list[Row]:
    """`out` with a row for each reported model the table has none for, after its runtime's own rows. A `legacy` one is
    left out of what is offered (`offer`) and accepted like any other."""
    for runtime, listed in reported.items():
        provider = providers.runtime_provider(runtime)
        if not provider:
            continue
        added: list[Row] = []
        for slug, plan in listed.items():
            # An id the table or the Gateway's lineup already gives another runtime is never a second row.
            if slug in known or providers.MODEL_BY_ID.exact(slug) is not None or not _offered_on(runtime, slug):
                continue
            if offer and plan.get("legacy"):
                continue
            takes = _drivable(plan["efforts"])
            if plan["efforts"] and not takes:
                continue
            # A harness that names no default (Claude Code) runs the model at high where it can.
            row = {
                "id": slug,
                "label": _label(slug, plan["display_name"]),
                "runtime": runtime,
                "provider": provider,
                "efforts": list(takes),
                "default_effort": _default(plan["default_effort"], "high", takes=takes),
            }
            added.append(attach_harnesses(row))
        # After the runtime's own rows, so a picker lists a provider's models together.
        at = max((i + 1 for i, row in enumerate(out) if row.get("runtime") == runtime), default=len(out))
        out[at:at] = added
    return out


def merge(rows: Any, reported: dict[str, dict[str, Row]]) -> list[Row]:
    """`rows` (the model table) as the pickers offer them once harnesses have reported (module doc, `offered`)."""
    out: list[Row] = []
    known: set[str] = set()
    for row in rows:
        known.add(row["id"])
        listed = reported.get(row.get("runtime") or "")
        if listed is None:
            out.append(row)
            continue
        plan = listed.get(row["id"])
        if plan and plan.get("legacy"):
            plan = None
        named = _drivable(plan["efforts"]) if plan else ()
        # A harness that lists the model with no effort says nothing about them: the table's stand.
        takes = named if plan and plan["efforts"] else tuple(row.get("efforts") or ())
        if plan is None or (plan["efforts"] and not takes):
            out.append({**row, "deprecated": True})
            continue
        default = _default(plan["default_effort"], row.get("default_effort"), takes=takes)
        out.append({**row, "efforts": list(takes), "default_effort": default})
    return _with_added(out, known, reported, offer=True)


def widen(rows: Any, reported: dict[str, dict[str, Row]]) -> list[Row]:
    """`rows` (the model table) as every save and run checks a choice (module doc, `accepted`): each row as it is with
    the efforts reported for it added after its own, and the reported models it has no row for. A row a report lists
    defaults to the effort `merge` offers it at, so a choice that names no effort never runs one the pickers left out."""
    out: list[Row] = []
    known: set[str] = set()
    for row in rows:
        known.add(row["id"])
        plan = (reported.get(row.get("runtime") or "") or {}).get(row["id"])
        if not plan:
            out.append(row)
            continue
        own = tuple(row.get("efforts") or ())
        named = _drivable(plan["efforts"])
        offered = named if plan["efforts"] else own
        default = _default(plan["default_effort"], row.get("default_effort"), takes=offered) if offered else None
        out.append(
            {
                **row,
                "efforts": [*own, *(e for e in named if e not in own)],
                "default_effort": default or row.get("default_effort"),
            }
        )
    return _with_added(out, known, reported, offer=False)


class Catalog:
    """One view of the company's model table (`offered`, `accepted`): its rows in order, and a row by id. An id it does
    not list (a Gateway id the lineup finds, a retired alias) is looked up in providers.MODEL_BY_ID, as before."""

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


def _reports(c: Any) -> dict[str, dict[str, Row]]:
    return read_cache.value(c, ("harness_models", "reports"), lambda: reports(c), shared=True)


def offered(c: Any) -> Catalog:
    """What the model pickers list (module doc), read once per snapshot. Shared: callers never change its rows."""
    return read_cache.value(
        c, ("harness_models", "offered"), lambda: Catalog(merge(providers.MODEL_CATALOG, _reports(c))), shared=True
    )


def accepted(c: Any) -> Catalog:
    """What every save and run checks a model and effort against (module doc), read once per snapshot."""
    return read_cache.value(
        c, ("harness_models", "accepted"), lambda: Catalog(widen(providers.MODEL_CATALOG, _reports(c))), shared=True
    )
