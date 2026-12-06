# pyright: strict
"""Stage rules: each stage says what it enforces, as When -> If -> Then (the Stage rules spec, step 1).

A rule is one row of `stage_rules`, its own table: the `rules` table's rows are read by the wake engine (its `*`
rows), count toward its row limit and are turned into "What wakes" automations by the redesign migration, none of
which a stage rule is.

- **On**: `pipeline_id` ('' = every pipeline, the company) and `stages` (a JSON list of stage ids; empty = every stage).
  A Rule saved in the editor watches stages (monitors_api refuses a new one on a whole pipeline or the company); the
  rules a company had on a whole pipeline or company became one per stage (the migration
  20261206173930_stall_rules_on_stages), and a default on a whole pipeline is seeded the same way (`ensure_defaults`).
- **When** (`event`): one action, or several comma-separated: `enters` (the task enters the stage, filed into it or
  moved), `owner_changes` (someone gives it another owner), `bot_snoozes` (a bot sets it aside); or `timer` with
  `timer` = {"kind": "in_stage" | "quiet" | "waiting_person", "hours": N} (backend/stage_rule_timers.py).
- **If** (`cond`): fixed conditions, all of which must hold (`CONDITIONS`). No rule asks the decision model inside a
  write, so a rule saved before with a decision model question (`jev`) is listed as not acting and never holds.
  Facts-only timers never ask a model either.
- **Monitor** (`then` = `monitor`): a timer When whose matches are judged by Decide on the Heartbeat, outside any write
  (backend/monitor_core.py): its typed `questions`, what each answer does (`then_map`, one of monitor_actions.SWEEP),
  how often it looks (`every_minutes`) and when it looks again at a task it left alone (`recheck_minutes`). Its state is
  `monitor_checks`, never `stage_rule_marks` (stage_rule_timers.monitor_sweep). The default Stuck check is one.
- **Then** (`then`): `block` (the write is refused with the rule's reason; an owner the rule refuses as a task enters is
  cleared and the task still enters), `tell_manager`, `tell_owner`, `move_back` (`then_params.stage`). Tell and Move
  back need a timer When until action events carry them out (`NEEDS_TIMER`).
- **Skip this stage when** (`then` = `skip`): the one rule that asks the decision model, never inside a write. On one
  stage, When `enters`, its plain-English question in `jev`; `then_params` may name `trusted_reviewers` (GitHub actor
  ids), `protected_paths` and `repos`. The question is asked on the Heartbeat (backend/task_verdicts.py), and the task
  skips the stage only on a pass for what it is now and when no check in code says no (backend/stage_skips.py). Never
  on a pipeline's first stage, a stage that does something on enter, or one with a requirement nobody pushes past or
  only a person OKs (`skip_problem`), and at most one such rule a stage.

Every Block, Tell and Move back is written on the task's history (kind `stage_rule`), naming the rule and the reason,
and published as `stage_rule.refused` / `stage_rule.told` / `stage_rule.moved_back`. A rule's own change sets off no
other rule.

The default rules (`DEFAULTS`) are ordinary rows: read, edit, retire. `ensure_defaults` seeds each once by id, so a
retired one stays retired, and moves a stored default on a pipeline the company retired to the one it has now.
A stage has no expected time of its own: the per-stage Late rules (`sr_late_<stage id>`), Quiet bot tasks and Snooze
only for a real wait were retired (the migration 20261203210802_retire_while_here). How often and how long a bot may
snooze is the engine's (task_engine.snooze: 30 days at most, the `task.snooze` limit), and the never-stuck pass is only
the plumbing that moves tasks on and recovers lost runs.
A bot's new rule or change is `suggested` until a person accepts or skips it.
"""

import json
import uuid
from typing import Any, cast

from . import hubdb_core as _hubdb_core

_core: Any = _hubdb_core  # untyped module, through Any as in pipeline_judges.py


ACTIONS = ("enters", "owner_changes", "bot_snoozes")
EVENTS = (*ACTIONS, "timer")
TIMERS = ("in_stage", "quiet", "waiting_person")
THENS = ("block", "tell_manager", "skip", "monitor")
SKIP = "skip"
MONITOR = "monitor"
ON_KINDS = ("company", "pipeline", "stage", "task", "system")
SYSTEM = "system"  # a system Rule of the install itself (backend/health_monitor.py)
BUILT_IN_SYSTEM = "A system Rule cannot be moved or retired here"
MONITOR_TIMER = "A sweep Rule needs a timer When: N h in the stage, quiet or waiting on a person"
SKIP_PARAMS = ("trusted_reviewers", "protected_paths", "repos")
NEEDS_TIMER = "Tell manager needs a timer When: pick N h in the stage, quiet or waiting on a person"
# The fixed conditions an If may hold. Those this module reads are in `matches`; the rest are read by the module that
# owns their When (stage_rule_timers).
CONDITIONS = (
    "owner_on_team",  # a group id, or '' for the pipeline manager's group
    "owner_not_on_team",
    "owner_kind",  # 'bot' | 'person'
    "snooze_hours_over",
    "label",
    "requester_person",
    "sent_back",  # read by nothing yet (`UNREAD`)
    "turn",  # 'bot' | 'person': read by timers alone (`TIMERS_ONLY`)
)
# A condition nothing reads would count as true, so the rule would act on every task; one only timers read would be
# skipped on an action When. Either is refused when a rule is saved, and a rule saved before with one is listed as not
# acting and never holds (`unread`).
UNREAD = {"sent_back": 'Nothing reads "sent back" yet, so the rule would act on every task: remove that condition'}
TIMERS_ONLY = {"turn": "Whose turn it is is read by timer rules only: pick a timer When, or remove that condition"}
OWNER_ON_TEAM = "sr_owner_on_team"
URGENT_SUPPORT = "sr_urgent_support"
SUPPORT_WAITS = "sr_support_waits"
# The company-wide Stuck check retired into a rule on each stage a bot works (the migration
# 20261206070529_stuck_check_per_stage, `sr_stall_<stage id>`); a new company or pipeline has none.
STUCK_CHECK = "sr_stuck_check"
# A rule that asks the decision model never acts: a write is never held on a model call, and timers read tables only.
NO_MODEL = "A stage rule no longer asks the decision model: remove its question and use fixed conditions"
# Where Owner on the team is made: on the first of these presets the company has live (the pipeline whose `preset` it
# is, whatever its id), the stages there that hold the build. Engineering (pipeline_settings.PAIR) is every new
# company's; Features (pipeline_settings.FEATURES, LEGACY) is a company's set up from 0.6 until the pair came back, and
# comes first so a company that adds the pair beside it keeps the rule where its builds are until it retires Features.
OWNER_ON_TEAM_ON: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("features", ("product-build", "product-fixes-1", "product-fixes-2")),
    ("engineering", ("engineering-on-deck", "engineering-build", "engineering-fixes-1", "engineering-fixes-2")),
)
DEFAULTS: list[dict[str, Any]] = [
    {
        "id": OWNER_ON_TEAM,
        "name": "Owner on the team",
        "on": OWNER_ON_TEAM_ON,  # its pipeline_id and stages (`_on`)
        "event": "enters,owner_changes",
        "timer": {},
        "cond": {"owner_not_on_team": ""},
        "jev": "",
        "then": "block",
        "then_params": {},
        "reason": "The stage has nobody; the pipeline's manager picks an owner. A person may set it anyway.",
        "builtin": OWNER_ON_TEAM,
    },
    {
        # A $0 facts-only sweep on the Support pipeline (backend/routing.py), every stage of it: routed work quiet for a
        # day, whoever holds it (a person's included), goes to its manager.
        "id": SUPPORT_WAITS,
        "name": "Support waits",
        "on": (("support", ()),),
        "event": "timer",
        "timer": {"kind": "quiet", "hours": 24},
        "cond": {},
        "jev": "",
        "then": MONITOR,
        "then_params": {"do": "tell_manager"},
        "reason": "24 h quiet on routed work",
        "builtin": SUPPORT_WAITS,
    },
    {
        # A $0 facts-only sweep on the Support pipeline: a task tagged urgent quiet for an hour. Derived urgency
        # (timer <= 1 h / urgent tag) wakes the manager under manager.tell_urgent and suppresses the routine twin.
        "id": URGENT_SUPPORT,
        "name": "Urgent support waits",
        "on": (("support", ()),),
        "event": "timer",
        "timer": {"kind": "quiet", "hours": 1},
        "cond": {"label": "urgent"},
        "jev": "",
        "then": MONITOR,
        "then_params": {"do": "tell_manager"},
        "reason": "1 h quiet on an urgent task",
        "builtin": URGENT_SUPPORT,
    },
]
# What the engine still does in code, read-only on the Rules page ("in code"). Candidates for later default rules.
BUILT_IN: list[dict[str, str]] = [
    {
        "name": "Snooze limits",
        "what": "A bot's snooze ends within 30 days (7 when it gives no end), and a task is snoozed at most 6 times a "
        "day and 15 a week: past either it is refused, and the bot depends on the task it waits for or asks a person.",
        "where": "backend/task_engine.py snooze (snooze_limit, task.snooze)",
    },
    {
        "name": "No owner: the manager picks",
        "what": "A stage with nobody set wakes the pipeline's manager to pick an owner (C25).",
        "where": "backend/task_engine.py _turn_of",
    },
    {
        "name": "Pushed past tells the manager",
        "what": "A move forward past what is not met tells the pipeline's manager.",
        "where": "backend/task_engine.py move",
    },
    {
        "name": "Private tasks stay where they can be read",
        "what": "A private task never enters a stage whose owner cannot read it.",
        "where": "backend/task_engine.py shut_out",
    },
    {
        "name": "No bot past a person's OK",
        "what": "A bot never starts or moves a task past a stage that needs a person's OK.",
        "where": "backend/task_engine.py enter, move",
    },
]
_JSON = ("stages", "timer", "cond", "then_params", "questions", "then_map", "limits")
_LISTS = ("stages", "questions")  # the JSON columns that hold a list


def _h() -> Any:
    from . import hubdb as _hubdb_mod

    hubdb: Any = _hubdb_mod

    return hubdb


def _problem(code: str, detail: str, status: int = 422) -> Exception:
    from .store import Problem as _Problem

    Problem: Any = _Problem

    return Problem(code, detail, status)


def has_table(conn: Any) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stage_rules'").fetchone())


# ----------------------------------------------------------------------------- reading
def view(row: Any) -> dict[str, Any]:
    """A rule as the API and the page read it: JSON decoded, its scope, its cost."""
    out = dict(row)
    if "then_do" in out:
        out["then"] = out.pop("then_do")
    for key in _JSON:
        empty = "[]" if key in _LISTS else "{}"
        try:
            out[key] = json.loads(out.get(key) or empty)
        except ValueError:
            out[key] = json.loads(empty)
    out["events"] = [e for e in str(out.get("event") or "").split(",") if e]
    out["scope"] = "stage" if out["stages"] else ("pipeline" if out.get("pipeline_id") else "company")
    out["ask"] = str(out.get("jev") or "").strip()
    if out.get("then") == MONITOR:
        default_do = "file" if out.get("on_kind") == SYSTEM else "wake_owner"
        out["do"] = str((out.get("then_params") or {}).get("do") or default_do)
    elif out.get("then") == "tell_manager":
        out["do"] = "tell_manager"
    out["cost"] = cost(out)
    out["not_acting"] = not_acting(out)
    return out


def not_acting(rule: Any) -> str:
    """Why a rule never acts ('' when it does): a decision model question (`NO_MODEL`) on any rule but Skip or a
    sweep Rule (`monitor`), Tell manager on an action When, or a condition nothing reads on its When (`unread`)."""
    if rule.get("then") == SKIP:
        return ""
    if rule.get("then") == MONITOR:
        if rule.get("on_kind") == SYSTEM:
            return ""
        if "timer" not in str(rule.get("event") or "").split(","):
            return MONITOR_TIMER
        return unread(rule)
    if str(rule.get("jev") or "").strip():
        return NO_MODEL
    events = [e for e in str(rule.get("event") or "").split(",") if e]
    if events and "timer" not in events and rule.get("then") != "block":
        return NEEDS_TIMER
    return unread(rule)


def unread(rule: Any) -> str:
    """Why a condition of the rule is read by nothing on its When ('' when every one is read): `UNREAD`, or a
    `TIMERS_ONLY` one on an action When. `cond` is decoded, as `view` and `_check` hold it."""
    cond: Any = rule.get("cond")
    keys = [str(k) for k in cast(dict[str, Any], cond)] if isinstance(cond, dict) else []
    timer = "timer" in str(rule.get("event") or "").split(",")
    for key in keys:
        if key in UNREAD:
            return UNREAD[key]
        if key in TIMERS_ONLY and not timer:
            return TIMERS_ONLY[key]
    return ""


def cost(row: Any) -> str:
    """What the rule costs to run: `decision_model` for Skip or a sweep Rule with a non-empty plain-English `Only if`
    condition (`jev`/`ask`); `free` ($0) for facts-only rules."""
    if row.get("then") == SKIP:
        return "decision_model"
    if row.get("then") == MONITOR:
        return "decision_model" if str(row.get("jev") or "").strip() else "free"
    return "free"


def _scope_rank(rule: Any) -> int:
    return 0 if rule["stages"] else (1 if rule["pipeline_id"] else 2)


def applying(
    conn: Any, pipeline_id: str | None, stage_id: str | None, event: str | None = None
) -> list[dict[str, Any]]:
    """The active, live rules that apply to a task in `stage_id` of `pipeline_id` on `event` (None: every event):
    this stage's first, then the whole pipeline's, then the company's."""
    if not has_table(conn) or not pipeline_id or not stage_id:
        return []
    rows = conn.execute(
        "SELECT * FROM stage_rules WHERE status='active' AND retired_at IS NULL AND pipeline_id IN ('', ?) "
        "ORDER BY created_at, id",
        (pipeline_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        rule = view(row)
        if rule.get("on_kind") == SYSTEM:
            continue  # watches the install (the Health Monitor), never a task
        if rule["stages"] and stage_id not in rule["stages"]:
            continue
        if event is not None and event not in rule["events"]:
            continue
        out.append(rule)
    return sorted(out, key=_scope_rank)


def listed(
    conn: Any,
    pipeline_id: Any = None,
    stage_id: Any = None,
    status: Any = None,
    retired: bool = False,
    system: bool = False,
) -> list[dict[str, Any]]:
    """Every rule, for the Rules page and the stage panel: on `pipeline_id` (and the company's), on `stage_id`. A
    system Monitor (on_kind `system`, the Health Monitor) only with `system`: it watches no task, stage or pipeline."""
    if not has_table(conn):
        return []
    rows = conn.execute("SELECT * FROM stage_rules ORDER BY pipeline_id, created_at, id").fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        rule = view(row)
        if (rule.get("on_kind") == SYSTEM) != system:
            continue
        if not retired and rule.get("retired_at"):
            continue
        if status and rule["status"] != status:
            continue
        if pipeline_id and rule["pipeline_id"] not in ("", pipeline_id):
            continue
        if stage_id and rule["stages"] and stage_id not in rule["stages"]:
            continue
        out.append(rule)
    return out


def get(conn: Any, rule_id: str) -> dict[str, Any] | None:
    if not has_table(conn):
        return None
    row = conn.execute("SELECT * FROM stage_rules WHERE id=?", (rule_id,)).fetchone()
    return view(row) if row else None


# ----------------------------------------------------------------------------- teams
def _manager_group(conn: Any, pipeline_id: str) -> str:
    """The pipeline's team: its manager's group. A manager in the built-in group (the General Manager standing in
    for a pipeline with no manager of its own) names no team, so the group named after the pipeline stands in, and
    without one the rule does not hold."""
    from . import groups as _groups_mod

    groups: Any = _groups_mod
    row = conn.execute("SELECT manager_id FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
    manager = row[0] if row else None
    gid = _group_of(conn, manager)[0] if manager else ""
    if gid and gid != groups.BUILT_IN:
        return gid
    every: Any = groups._roster(conn).get("org_groups") or {}
    return pipeline_id if pipeline_id and pipeline_id in every else ""


def _group_of(conn: Any, actor: str | None) -> tuple[str, list[str]]:
    """The group `actor` is in and every group above it ('' and [] for none)."""
    from . import groups as _groups_mod
    from . import people as _people_mod

    groups: Any = _groups_mod
    people: Any = _people_mod

    if not actor:
        return "", []
    roster = groups._roster(conn)
    kind, _, ident = str(actor).partition(":")
    if kind == "bot":
        gid = people.team_of(ident, groups._configs(conn), roster) or ""
    elif kind in ("human", "person"):
        found: Any = people.person(ident, roster) or {}
        gid = str(found.get("team") or "")
    else:
        return "", []
    gid = str(gid or "")
    chain: list[str] = list(people.group_chain(gid, roster)) if gid else []
    return gid, chain


def team_name(conn: Any, gid: str) -> str:
    from . import groups as _groups_mod

    groups: Any = _groups_mod

    every: Any = groups._roster(conn).get("org_groups") or {}
    group: Any = every.get(gid) or {}
    return str(group.get("name") or gid)


def _team(conn: Any, rule: Any, task_row: Any, key: Any) -> str:
    gid = str(rule["cond"].get(key) or "")
    return gid or _manager_group(conn, task_row.get("pipeline_id") or rule.get("pipeline_id") or "")


# ----------------------------------------------------------------------------- the If
def matches(conn: Any, rule: Any, task_row: Any, *, owner: Any = ..., facts: Any = None) -> tuple[bool, str]:
    """Whether the rule's fixed conditions hold for the task, and the words that say why (for the history). `owner`:
    who would own it (default: its owner now). `facts`: what the event carries (`until`, `why`, `hours`). A condition
    Tico cannot judge (no such group, no manager's group) does not hold: a rule never refuses on a guess. A rule with a
    decision model question never holds (`NO_MODEL`)."""
    cond = rule["cond"] if isinstance(rule.get("cond"), dict) else view(rule)["cond"]
    rule = {**rule, "cond": cond}
    if unread(rule) or (rule.get("then") not in (SKIP, MONITOR) and str(rule.get("jev") or "").strip()):
        return False, ""  # listed as not acting: a condition nothing reads, or a model question, never holds
    facts = facts or {}
    who = task_row.get("owner_id") if owner is ... else owner
    said: list[str] = []
    for key in ("owner_on_team", "owner_not_on_team"):
        if key not in cond:
            continue
        gid = _team(conn, rule, task_row, key)
        if not gid or not who:
            return False, ""
        inside = gid in _group_of(conn, who)[1]
        if inside != (key == "owner_on_team"):
            return False, ""
        name = _h().actor_name(conn, who)
        said.append(f"{name} is {'' if inside else 'not '}on the {team_name(conn, gid)} team")
    kind = cond.get("owner_kind")
    if kind:
        if not who or (kind == "bot") != _core.is_bot(who):
            return False, ""
    hours = cond.get("snooze_hours_over")
    if hours is not None:
        if facts.get("hours") is not None and float(facts["hours"]) <= float(hours):
            return False, ""
        said.append(f"snoozed longer than {hours} h")
    label = cond.get("label")
    if label and not _tagged(conn, task_row, str(label)):
        return False, ""
    if cond.get("requester_person") is not None:
        if bool(cond["requester_person"]) != _core.is_human(task_row.get("requester_id") or ""):
            return False, ""
    return True, "; ".join(said)


def _tagged(conn: Any, task_row: Any, key: str) -> bool:
    """Whether the task carries the tag `key` (case-insensitive): its `task_tags` rows, the one store of a task's
    labels, read by id; a row not yet written (no id) by the `tags` it carries (`key` or `label`)."""
    if task_row.get("id"):
        return (
            conn.execute(
                "SELECT 1 FROM task_tags tt JOIN tags g ON g.id = tt.tag_id WHERE tt.task_id = ? AND lower(g.key) = ?",
                (task_row["id"], key.lower()),
            ).fetchone()
            is not None
        )
    listed: Any = task_row.get("tags") or []
    names: set[str] = set()
    for t in cast(list[Any], listed):
        tag: dict[str, Any] = cast(dict[str, Any], t) if isinstance(t, dict) else {"key": t}
        names.add(str(tag.get("key") or tag.get("label") or "").lower())
    return key.lower() in names


def _line(rule: Any, said: str) -> str:
    """What the history says: "Rule <name>: <why>"."""
    return f"Rule {rule['name']}: {said or rule.get('reason') or 'its condition held'}"


# ----------------------------------------------------------------------------- owner: enters, owner changes
def owner_check(conn: Any, task_row: Any, stage_row: Any, owner: Any, event: str) -> tuple[dict[str, Any], str] | None:
    """The first Block rule on `event` (`enters` or `owner_changes`) that refuses `owner` for the task in `stage_row`,
    with the history line naming it; None when no rule refuses. A rule with a decision model question never holds."""
    if not owner or stage_row.get("kind") != "work" or from_rule():
        return None
    for rule in applying(conn, task_row.get("pipeline_id"), stage_row["id"], event):
        if rule["then"] != "block":
            continue
        held, said = matches(conn, rule, {**task_row, "stage_id": stage_row["id"]}, owner=owner)
        if held:
            return rule, _line(rule, said)
    return None


def from_rule() -> bool:
    """Whether this write is a wake rule's own action (backend/rules.py `from_action`): it sets off no other rule."""
    from . import rules

    return rules.acting()


def _picks_owner(stage_row: Any) -> bool:
    """Whether the stage picks its owner from several and the pick becomes the task's owner (backend/stage_pick.py):
    there, as in a stage owned by the assignee, an owner a rule clears takes the assignee with it."""
    from . import stage_pick

    pick = stage_pick.config(stage_row)
    return bool(pick and pick.owns_task)


def record(conn: Any, task_id: str, rule: Any, line: str, by: str, what: str = "refused", data: Any = None) -> None:
    """A Block, Tell or Move back on the task's history, naming the rule, and its event."""
    H = _h()
    more: Any = data or {}
    detail: dict[str, Any] = {"rule": rule["id"], "name": rule["name"], "reason": line, **more}
    H._task_event(conn, task_id, by, "stage_rule", None, rule["id"], line, data=detail)
    H.event(conn, by, f"stage_rule.{what}", task_id, detail)


# ----------------------------------------------------------------------------- bot snoozes
def _hours(until: str | None) -> float | None:
    if not until:
        return None
    from datetime import datetime, timezone

    try:
        end = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
    except ValueError:
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return (end - datetime.now(timezone.utc)).total_seconds() / 3600


def snooze_block(conn: Any, task_row: Any, by: str, why: str, until: str | None) -> tuple[dict[str, Any], str] | None:
    """The first Block rule on a bot's snooze of `task_row` whose fixed conditions hold, with the history line naming
    it; None when none does. Read inside the write, with no model call. A person's snooze is not judged."""
    if not _core.is_bot(by):
        return None
    facts = {"why": why, "until": until, "hours": _hours(until)}
    for rule in applying(conn, task_row.get("pipeline_id"), task_row.get("stage_id"), "bot_snoozes"):
        if rule["then"] != "block":
            continue
        held, said = matches(conn, rule, task_row, facts=facts)
        if held:
            return rule, _line(rule, said)
    return None


# ----------------------------------------------------------------------------- defaults and the release sweep
def ensure_defaults(conn: Any) -> list[str]:
    """Seed each default rule once, by id (a retired or edited one is left as it is). A default on presets (`on`) goes to the first the company has, on
    the stages it has there, and is not made while it has none. Returns the ids made. The first time Owner on the team
    is made or moves to another pipeline, the release sweep clears the owners it refuses on open tasks
    (`sweep_owners`)."""
    if not has_table(conn):
        return []
    made: list[str] = []
    moved = False
    for rule in DEFAULTS:
        if conn.execute("SELECT 1 FROM stage_rules WHERE id=? OR builtin=?", (rule["id"], rule["builtin"])).fetchone():
            moved = _bring_up_to_date(conn, rule) or moved
            continue
        pipeline_id, stages = "", list(rule.get("stages") or [])
        if rule.get("on"):
            found = _on(conn, rule["on"])
            if not found:
                continue
            pipeline_id, stages = found
        if stages:
            _insert(conn, rule, pipeline_id, stages)
            made.append(rule["id"])
            continue
        # A rule watches a stage: a default on every stage of a pipeline is a copy on each, as the migration
        # 20261206173930_stall_rules_on_stages made of the rules a company had on a whole pipeline.
        for stage_id in _watched(conn, pipeline_id, rule):
            copy = {**rule, "id": f"{rule['id']}_on_{stage_id}"}
            _insert(conn, copy, pipeline_id, [stage_id])
            made.append(copy["id"])
    if OWNER_ON_TEAM in made or moved:
        sweep_owners(conn)
    return made


def _watched(conn: Any, pipeline_id: str, rule: dict[str, Any]) -> list[str]:
    """The live work stages of `pipeline_id` a rule on all of them watches: for a timer rule, those its timer reads
    (stage_rule_timers reads no stage tasks leave by hand)."""
    timer_only = str(rule.get("event") or "") == "timer"
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT id FROM stages WHERE pipeline_id=? AND kind='work' AND retired_at IS NULL"
            + (" AND by_hand=0" if timer_only else "")
            + " ORDER BY position, id",
            (pipeline_id,),
        )
    ]


def _insert(conn: Any, rule: dict[str, Any], pipeline_id: str, stages: list[str]) -> None:
    ts = _h().now()
    conn.execute(
        "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, "
        "reason, status, builtin, created_by, created_at, updated_at, on_kind, questions, then_map, every_minutes, "
        "recheck_minutes) VALUES (?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?,?,?,?,?,?)",
        (
            rule["id"],
            rule["name"],
            pipeline_id,
            json.dumps(stages),
            rule["event"],
            json.dumps(rule["timer"]),
            json.dumps(rule["cond"]),
            rule["jev"],
            rule["then"],
            json.dumps(rule["then_params"]),
            rule["reason"],
            rule["builtin"],
            _core.TICO_ACTOR,
            ts,
            ts,
            on_kind({"pipeline_id": pipeline_id, "stages": stages}),
            json.dumps(rule.get("questions") or []),
            json.dumps(rule.get("then_map") or {}),
            rule.get("every_minutes"),
            rule.get("recheck_minutes"),
        ),
    )


def _on(conn: Any, targets: Any) -> tuple[str, list[str]] | None:
    """The first of `targets` ((preset, stage ids), ...) the company has: its live pipeline made from that preset and
    the listed stages it has. None when it has none of them."""
    for preset, wanted in targets:
        row = conn.execute(
            "SELECT id FROM pipelines WHERE preset=? AND retired_at IS NULL ORDER BY created_at, id LIMIT 1", (preset,)
        ).fetchone()
        if not row:
            continue
        if not wanted:
            return str(row[0]), []  # every stage of it
        have = {r[0] for r in conn.execute("SELECT id FROM stages WHERE pipeline_id=?", (row[0],))}
        stages = [s for s in wanted if s in have]
        if stages:
            return str(row[0]), stages
    return None


def _bring_up_to_date(conn: Any, rule: dict[str, Any]) -> bool:
    """A stored default on presets (`on`) whose pipeline is retired, still on stages a target lists (as
    it was made), moves to the first target the company has live: Owner on the team made on Engineering moves to Product
    once Engineering is retired. A retired rule stays where it is. Returns whether it moved."""
    if not rule.get("on"):
        return False
    stored = get(conn, rule["id"])
    if not stored or stored.get("retired_at"):
        return False
    if conn.execute("SELECT 1 FROM pipelines WHERE id=? AND retired_at IS NULL", (stored["pipeline_id"],)).fetchone():
        return False
    if not stored["stages"] or not any(set(stored["stages"]) <= set(wanted) for _, wanted in rule["on"]):
        return False  # its stages were changed: the company's own
    found = _on(conn, rule["on"])
    if not found:
        return False
    conn.execute(
        "UPDATE stage_rules SET pipeline_id=?, stages=?, updated_at=?, revision=revision+1 WHERE id=?",
        (found[0], json.dumps(found[1]), _h().now(), rule["id"]),
    )
    return True


def sweep_owners(conn: Any) -> list[str]:
    """Owner on the team over the open tasks in its stages, once at release: each refused owner is cleared (the stage
    has nobody, as with no assignee), the history names the rule, and each manager gets ONE wake listing them.
    Returns the task ids changed."""
    from . import question_marks
    from . import task_engine as _E_mod
    from . import task_wakes as _task_wakes_mod

    E: Any = _E_mod
    task_wakes: Any = _task_wakes_mod

    rule = get(conn, OWNER_ON_TEAM)
    if not rule or rule.get("retired_at") or rule["status"] != "active":
        return []
    marks = ",".join("?" * len(rule["stages"])) or "''"
    rows = conn.execute(
        f"SELECT id FROM tasks WHERE status='open' AND pipeline_id=? AND stage_id IN ({marks}) AND owner_id IS NOT NULL",
        (rule["pipeline_id"], *rule["stages"]),
    ).fetchall()
    changed: dict[str, list[dict[str, Any]]] = {}
    for (task_id,) in rows:
        row = E.task(conn, task_id)
        if not row:
            continue
        held, said = matches(conn, rule, row, owner=row.get("owner_id"))
        if not held:
            continue
        line = _line(rule, said)
        fields = {"owner_id": None, "version": int(row.get("version") or 0) + 1, "updated_at": _h().now()}
        if row["stage"].get("owner") == "assignee" or _picks_owner(row["stage"]):
            fields["assignee_id"] = None
        E._write(conn, task_id, **fields)
        # It clears the holder and the assignee without what follows an owner (task_effects._follow_owner).
        question_marks.clear_gone(conn, task_id)
        record(conn, task_id, rule, line, _core.TICO_ACTOR, data={"owner": row.get("owner_id"), "sweep": True})
        pipe: Any = row.get("pipeline") or {}
        manager = pipe.get("manager_id")
        changed.setdefault(manager or "", []).append({**row, "line": line})
    for manager, found in changed.items():
        if not _core.is_bot(manager):
            continue
        lines = "\n".join(f"- {t.get('title') or t['id']}: {t['line']}" for t in found)
        first: Any = E.task(conn, found[0]["id"])
        if not first:
            continue
        task_wakes.add(
            conn,
            first,
            manager,
            first["visit"],
            f"Stage rules: {len(found)} tasks have no owner now. Pick one for each and reassign it.\n{lines}",
            wake_key=f"{first['id']}:stage-rules-sweep:{OWNER_ON_TEAM}:{manager}",
        )
    return [t["id"] for found in changed.values() for t in found]


# ----------------------------------------------------------------------------- writes (the routes are part 3's)
def _check(fields: Any, retiring: bool = False) -> dict[str, Any]:
    """A rule's fields, refused with a plain reason when they cannot be a rule or would never act (`not_acting`). A
    bot's suggestion to retire a rule copies the rule as it is, so a shape saved before such a check is not refused
    there."""
    out = dict(fields)
    events = [e for e in str(out.get("event") or "").split(",") if e]
    if not events or any(e not in EVENTS for e in events) or ("timer" in events and len(events) > 1):
        raise _problem("validation", f"When is one of {', '.join(EVENTS)} (actions may be comma-separated)")
    if "timer" in events and out.get("on_kind") != SYSTEM:
        timer: Any = out.get("timer") or {}
        if timer.get("kind") not in TIMERS or not isinstance(timer.get("hours"), (int, float)) or timer["hours"] <= 0:
            raise _problem("validation", f"A timer is a kind ({', '.join(TIMERS)}) and a number of hours")
    if out.get("then") not in THENS and not retiring:
        raise _problem("validation", f"Then is one of {', '.join(THENS)}")
    if out["then"] == "tell_manager" and "timer" in events:
        # Normalize timer tell_manager rules into the single plain sweep shape (facts-only $0 when ask is blank).
        out["then"] = MONITOR
        out["then_params"] = {**(out.get("then_params") or {}), "do": "tell_manager"}
    if out["then"] == SKIP:
        _skip_shape(out, retiring)
    if out["then"] == MONITOR:
        _monitor_shape(out)
    elif out.get("questions") not in (None, [], "[]"):
        raise _problem("validation", "Typed questions are removed: write a plain-English Only if condition instead")
    if out["then"] == "block" and not set(events) & {"enters", "owner_changes", "bot_snoozes"}:
        raise _problem("validation", "Block needs an action to refuse: enters, owner changes or a bot snoozes")
    unknown = set(out.get("cond") or {}) - set(CONDITIONS)
    if unknown:
        raise _problem("validation", f"Unknown condition: {', '.join(sorted(unknown))}")
    idle = not_acting(out)
    if idle and not retiring:
        raise _problem("validation", idle)
    if not str(out.get("name") or "").strip():
        raise _problem("validation", "A rule has a name")
    return out


def _monitor_shape(out: dict[str, Any]) -> None:
    """A plain sweep Rule's `ask` (blank = $0 facts-only) and fixed `do` (`wake_owner` or `tell_manager`, or `file`
    for system:health), checked and normalized."""
    from . import monitor_actions, monitor_core

    raw_ask = out.get("ask") if "ask" in out else out.get("jev")
    try:
        out["jev"] = monitor_core.check_ask(raw_ask)
    except ValueError as exc:
        raise _problem("validation", str(exc)) from None
    params = dict(out.get("then_params") or {})
    if out.get("on_kind") == SYSTEM:
        do = "file"
    else:
        do = str(out.get("do") or params.get("do") or monitor_actions.WAKE_OWNER)
        if do not in monitor_actions.SWEEP:
            raise _problem("validation", f"Do is one of {', '.join(monitor_actions.SWEEP)}")
    out["then_params"] = {**params, "do": do}
    out["questions"] = []
    out["then_map"] = {}
    out["limits"] = {}
    out["every_minutes"] = None
    out["recheck_minutes"] = None


def _skip_shape(out: dict[str, Any], retiring: bool = False) -> None:
    """A Skip this stage when, as fields alone: When the task enters, on one stage of one pipeline, a plain-English
    question for the decision model, no fixed conditions, and only the settings it reads (SKIP_PARAMS); a bot's
    suggestion to retire one (`retiring`) also carries `retire`."""
    if [e for e in str(out.get("event") or "").split(",") if e] != ["enters"]:
        raise _problem("validation", "Skip this stage when runs as the task enters the stage: When is enters, alone")
    if not str(out.get("jev") or "").strip():
        raise _problem("validation", "Skip this stage when needs its question for the decision model")
    stages: Any = out.get("stages") or []
    if not out.get("pipeline_id") or not isinstance(stages, list) or len(cast(list[Any], stages)) != 1:
        raise _problem("validation", "Skip this stage when is on one stage of one pipeline")
    if out.get("cond"):
        raise _problem("validation", "Skip this stage when asks its question alone: remove the fixed conditions")
    params: Any = out.get("then_params") or {}
    allowed = {*SKIP_PARAMS, *(("retire",) if retiring else ())}
    extra = sorted(set(cast(dict[str, Any], params)) - allowed) if isinstance(params, dict) else ["?"]
    if extra:
        raise _problem("validation", f"Skip this stage when has no setting {', '.join(extra)}")
    for key in SKIP_PARAMS:
        value: Any = cast(dict[str, Any], params).get(key)
        if value is not None and (
            not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in cast(list[Any], value))
        ):
            raise _problem("validation", f"{key} on Skip this stage when is a list of names")


def skip_problem(conn: Any, pipeline_id: str, stage_id: str, rule_id: str | None = None) -> str:
    """Why a stage may not carry a Skip this stage when ('' when it may): the pipeline's first work stage (a new task
    would fly out of it), a stage that does something on enter (it would be left undone), a stage with a requirement
    nobody may push past or only a person OKs (a gate a model never opens), or a stage that has one already."""
    from . import task_engine as _E_mod
    from . import task_requirements as _R_mod

    E: Any = _E_mod
    R: Any = _R_mod
    work: list[dict[str, Any]] = E.main_work(E.stages(conn, pipeline_id))
    stage = next((s for s in work if s["id"] == stage_id), None)
    if stage is None:
        return "Skip this stage when is on a main work stage of the pipeline"
    if stage["id"] == work[0]["id"]:
        return f"{stage['name']} is the pipeline's first stage: a new task would skip it as it is filed"
    if acts_on_enter(stage):
        return f"{stage['name']} does something when a task enters it: a skip would leave that undone"
    for requirement in R.on_stage(conn, stage_id):
        if R.never_pushed_past(requirement):
            return f"{stage['name']} has {R.name_of(requirement)}, which nobody moves a task past"
        if R.people_only(requirement):
            return f"{stage['name']} has {R.name_of(requirement)}, which only a person OKs"
    for rule in applying(conn, pipeline_id, stage_id, "enters"):
        if rule["then"] == SKIP and rule["id"] != rule_id and rule["stages"]:
            return f"{stage['name']} already has a Skip this stage when rule ({rule['name']})"
    return ""


def acts_on_enter(stage: Any) -> bool:
    """Whether a stage does something when a task enters it (`on_enter`: a filing or a source's action)."""
    action: Any = (stage or {}).get("on_enter")
    if isinstance(action, str):
        try:
            action = json.loads(action)
        except ValueError:
            return True  # unreadable: assume it acts
    return bool(action)


def _skip_checked(conn: Any, fields: dict[str, Any], rule_id: str | None = None) -> None:
    """`skip_problem` for a Skip this stage when about to be saved or accepted, as a 422."""
    if fields.get("then") != SKIP:
        return
    problem = skip_problem(conn, str(fields.get("pipeline_id") or ""), str((fields.get("stages") or [""])[0]), rule_id)
    if problem:
        raise _problem("validation", problem)


_KEEP = (
    "name",
    "pipeline_id",
    "stages",
    "event",
    "timer",
    "cond",
    "jev",
    "then",
    "then_params",
    "reason",
    "questions",
    "then_map",
    "every_minutes",
    "recheck_minutes",
    "limits",
    "target_id",
)


def on_kind(fields: Any) -> str:
    """What a rule watches, from its scope: a task, a stage, a pipeline or the company."""
    if fields.get("target_id"):
        return "task"
    return "stage" if fields.get("stages") else ("pipeline" if fields.get("pipeline_id") else "company")


def _columns(fields: Any) -> dict[str, Any]:
    out = {
        ("then_do" if k == "then" else k): (json.dumps(fields[k]) if k in _JSON else fields[k])
        for k in _KEEP
        if k in fields
    }
    out["on_kind"] = on_kind(fields)
    return out


def _fields(rule: Any) -> dict[str, Any]:
    return {k: rule[k] for k in _KEEP if k in rule}


def add(conn: Any, by: str, fields: Any, *, suggests: str = "", retiring: bool = False) -> dict[str, Any]:
    """A new rule; a bot's is Suggested until a person accepts it. Only `retire` passes `retiring`: a bot's suggestion
    to retire copies the rule as it is, even a shape saved before `NEEDS_TIMER`; no request field turns that on."""
    H = _h()
    base: dict[str, Any] = {
        "pipeline_id": "",
        "stages": [],
        "timer": {},
        "cond": {},
        "jev": "",
        "then_params": {},
        "reason": "",
        "questions": [],
        "then_map": {},
        "limits": {},
    }
    data = _check({**base, **fields}, retiring=retiring)
    if not retiring:
        _skip_checked(conn, data, suggests or None)
    ts, rid = H.now(), "sr_" + uuid.uuid4().hex[:12]
    status = "active" if _core.is_human(by) else "suggested"
    cols = _columns(data)
    names = ", ".join(cols)
    conn.execute(
        f"INSERT INTO stage_rules (id, {names}, status, suggests, created_by, created_at, updated_at) "
        f"VALUES (?, {', '.join('?' * len(cols))}, ?, ?, ?, ?, ?)",
        (rid, *cols.values(), status, suggests, by, ts, ts),
    )
    out = get(conn, rid) or {}
    _logged(conn, by, None, out)
    return out


def edit(conn: Any, by: str, rule_id: str, fields: Any, revision: int | None = None) -> dict[str, Any]:
    """Change a rule. A bot's change is a Suggested copy that replaces it once accepted."""
    rule = get(conn, rule_id)
    if not rule or rule.get("retired_at"):
        raise _problem("not_found", "No such rule", 404)
    if rule.get("on_kind") == SYSTEM:
        # System rules (Health) may have their plain-English `ask`/`jev` and `reason` updated by a person, never moved.
        if not _core.is_human(by):
            raise _problem("forbidden", BUILT_IN_SYSTEM, 403)
        disallowed = set(fields) - {"ask", "jev", "reason", "name"}
        if disallowed:
            raise _problem("forbidden", BUILT_IN_SYSTEM, 403)
    if revision is not None and int(revision) != int(rule["revision"]):
        raise _problem("rule_changed", "The rule changed since you read it. Read it again.", 409)
    merged = {**_fields(rule), **fields}
    if fields.get("then") == MONITOR and "then_params" not in fields and "do" not in fields:
        # Caller explicitly switched from `tell_manager` to `monitor` (Wake owner) without passing `do`: reset to
        # wake_owner, while preserving `leave_alone` on unrelated edits (e.g. renames).
        raw_params = merged.get("then_params")
        params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
        if params.get("do") == "tell_manager":
            params.pop("do", None)
        merged["then_params"] = params
    if rule.get("on_kind") == SYSTEM:
        merged["on_kind"] = SYSTEM
    data = _check(merged)
    _skip_checked(conn, data, rule_id)
    if not _core.is_human(by):
        return add(conn, by, data, suggests=rule_id)
    cols = _columns(data)
    if rule.get("on_kind") == SYSTEM:
        cols["on_kind"] = SYSTEM
    conn.execute(
        f"UPDATE stage_rules SET {', '.join(f'{k}=?' for k in cols)}, updated_at=?, revision=revision+1 WHERE id=?",
        (*cols.values(), _h().now(), rule_id),
    )
    out = get(conn, rule_id) or {}
    _logged(conn, by, rule, out)
    return out


def retire(conn: Any, by: str, rule_id: str, why: str = "") -> dict[str, Any]:
    """Retire a rule. A bot only suggests it: a Suggested row with `then_params.retire` set."""
    rule = get(conn, rule_id)
    if not rule or rule.get("retired_at"):
        raise _problem("not_found", "No such rule", 404)
    if rule.get("on_kind") == SYSTEM:
        raise _problem("forbidden", BUILT_IN_SYSTEM, 403)
    if not _core.is_human(by):
        fields = _fields(rule)
        return add(
            conn,
            by,
            {**fields, "then_params": {**rule["then_params"], "retire": why or True}},
            suggests=rule_id,
            retiring=True,
        )
    conn.execute("UPDATE stage_rules SET retired_at=?, updated_at=? WHERE id=?", (_h().now(), _h().now(), rule_id))
    out = get(conn, rule_id) or {}
    _logged(conn, by, rule, out)
    return out


def _logged(conn: Any, by: str, before: dict[str, Any] | None, after: dict[str, Any]) -> None:
    """A change to a rule in force on a pipeline goes in its Log and to its owner and manager
    (pipeline_settings.rule_changed): a stage's rules are part of the board."""
    from . import pipeline_settings as _pipeline_settings

    _pipeline_settings.rule_changed(conn, by, before, after)


def accept(conn: Any, person: str, rule_id: str) -> dict[str, Any]:
    """A person takes a Suggested rule: a new one goes live; a change replaces the rule it suggests."""
    if not _core.is_human(person):
        raise _problem("forbidden", "A person accepts a suggested rule", 403)
    rule = get(conn, rule_id)
    if not rule or rule["status"] != "suggested" or rule.get("retired_at"):
        raise _problem("not_found", "No such suggested rule", 404)
    ts = _h().now()
    if rule["suggests"]:
        params = dict(rule["then_params"])
        if params.pop("retire", None) is not None:
            out = retire(conn, person, rule["suggests"])
        else:
            out = edit(conn, person, rule["suggests"], {**_fields(rule), "then_params": params})
        conn.execute("UPDATE stage_rules SET retired_at=?, updated_at=? WHERE id=?", (ts, ts, rule_id))
        _settled(conn, rule_id, "accept", person)
        return out
    _skip_checked(conn, _check(_fields(rule)), rule_id)  # a suggestion goes live only if it would save today
    conn.execute("UPDATE stage_rules SET status='active', updated_at=? WHERE id=?", (ts, rule_id))
    _settled(conn, rule_id, "accept", person)
    out = get(conn, rule_id) or {}
    _logged(conn, person, rule, out)
    return out


def _settled(conn: Any, rule_id: str, action: str, person: str) -> None:
    """The Improve item that proposed this suggestion stops waiting once a person decides it here."""
    from . import improve

    improve.settle_native(conn, "stage_rule", rule_id, action, person)


def skip(conn: Any, person: str, rule_id: str) -> dict[str, Any]:
    if not _core.is_human(person):
        raise _problem("forbidden", "A person skips a suggested rule", 403)
    rule = get(conn, rule_id)
    if not rule or rule["status"] != "suggested" or rule.get("retired_at"):
        raise _problem("not_found", "No such suggested rule", 404)
    conn.execute("UPDATE stage_rules SET retired_at=?, updated_at=? WHERE id=?", (_h().now(), _h().now(), rule_id))
    _settled(conn, rule_id, "skip", person)
    return get(conn, rule_id) or {}
