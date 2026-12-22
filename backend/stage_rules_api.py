# pyright: strict
"""Stage rules over HTTP (Stage rules spec, step 1, part 3): read the rules that apply to a stage, add, edit, retire,
and a person's accept or skip of a bot's suggestion; and the Rules page's groups with a count each.

The rules, their checks and the engine are backend/stage_rules.py's; this module only says who may write and how a
rule reads to its caller.

- Reading: every teammate reads every stage rule. `GET /api/v2/stage-rules?pipeline=&stage=` is the rules that apply
  there (that stage, the whole pipeline, the company) and the built-in behaviours (stage_rules.BUILT_IN, read-only).
- Writing: a person who may change the pipeline (pipeline_settings.may_change: its owner, its manager, the company's
  owner and Admins) adds, edits and retires its rules, and accepts or skips a suggestion on it. A company rule (no
  pipeline) is the company's owner's and Admins'. A bot's add, edit or retire is a suggestion (stage_rules makes it
  one), and a bot never accepts or skips. A new rule names its stages: one on a whole pipeline or the company is a 422
  (`ON_A_STAGE`), as is an edit that takes a rule off its stages; one already there may still be changed.
- Each rule says whether the caller may change it (`can_edit`) and what it costs (`cost`: free, or one Jev call per
  event).
- The Rules page's groups (`GET /api/v2/rule-groups`): Company, Outside, Pipelines and stages, Due, Wakes, Automations
  on tasks, Built in and Suggested, each with a count. Wakes and Automations on tasks are listed with their ids and
  edited on the Automations page, as before.
"""

from collections.abc import Callable, Iterable
from functools import cache
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import hubdb as _hubdb
from . import pipeline_settings as _pipeline_settings
from . import stage_rules as _stage_rules
from .models import Contract
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

if TYPE_CHECKING:
    import sqlite3
    from contextlib import AbstractContextManager

    from .auth import Auth
    from .store import Store

# Modules not yet strict: read through Any, as backend/stage_rules.py does.
H: Any = _hubdb
pipeline_settings: Any = _pipeline_settings
SR: Any = _stage_rules
Row = dict[str, Any]

SCOPES = ("stage", "pipeline", "company")
NAME_MAX = 200
TEXT_MAX = 1000
STAGES_MAX = 50
# A rule watches stages: a new one on a whole pipeline or the company is refused, here and in the monitors API. One
# already there (a Rules-page rule from before) is still read by the engine and may still be changed.
ON_A_STAGE = "A Rule watches a stage: add it on each stage it should watch"
WAKES_PREFIX = "auto_wakes_"  # backend/redesign_migration.py WAKES_PREFIX: the "What wakes" automations


class StageRuleFields(Contract):
    """A stage rule as a caller writes it. On: `pipeline` and its `stages` (a new rule names one or more; a rule from
    before on the whole pipeline, or the company with no `pipeline`, has none). When: `event`, with `timer` for a timer. If: `cond` (fixed keys) and `jev` (one Jev
    question, or empty). Then: `then`, its `then_params` and the `reason` a Block or Tell says."""

    name: str | None = Field(default=None, max_length=NAME_MAX)
    pipeline: str | None = Field(default=None, max_length=100)
    stages: list[str] | None = Field(default=None, max_length=STAGES_MAX)
    event: str | None = Field(
        default=None, max_length=100, description="enters, owner_changes, bot_snoozes (comma-separated), or timer"
    )
    timer: dict[str, Any] | None = None
    cond: dict[str, Any] | None = None
    jev: str | None = Field(default=None, max_length=TEXT_MAX)
    then: Literal["block", "tell_manager", "skip", "monitor"] | None = None
    then_params: dict[str, Any] | None = None
    reason: str | None = Field(default=None, max_length=TEXT_MAX)


class StageRuleEdit(StageRuleFields):
    revision: int = Field(ge=1, description="The rule's revision as you read it; another answers 409")


class StagePreviewSkip(Contract):
    question: str = Field(min_length=1, max_length=TEXT_MAX)


class StagePreviewWatchRule(Contract):
    """A plain sweep Rule (saved or draft) evaluated on the stage's preview sample."""

    # No length of its own: a rule made from one on a whole pipeline is `<rule id>_on_<stage id>`, and a stage id carries
    # its pipeline's id and its name, neither capped. The request's own byte cap bounds it (backend/app.py).
    id: str | None = Field(default=None)
    name: str = Field(default="", max_length=NAME_MAX)
    ask: str = Field(default="", max_length=500)
    do: Literal["wake_owner", "tell_manager", "leave_alone"] = Field(default="wake_owner")
    timer: dict[str, Any] = Field(default_factory=lambda: {"kind": "quiet", "hours": 2})
    cond: dict[str, Any] = Field(default_factory=dict)


class StagePreview(Contract):
    """A draft to try on a stage's recent tasks: Skip, Leave check, and/or watch Rules on the same readable sample."""

    skip_rule: StagePreviewSkip | None = None
    check_rubric: str | None = Field(default=None, max_length=TEXT_MAX)
    watch_rules: list[StagePreviewWatchRule] | None = Field(default=None, max_length=20)
    limit: int = Field(default=5, ge=1, le=5, description="Recent tasks to try it on, at most 5")


class StageRuleDecide(Contract):
    revision: int | None = Field(default=None, ge=1)
    why: str = Field(default="", max_length=TEXT_MAX)


def _pipeline_row(c: Any, pipeline_id: str | None) -> Row | None:
    if not pipeline_id:
        return None
    row: Any = c.execute("SELECT * FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
    if not row:
        raise Problem("not_found", "No such pipeline", 404)
    return dict(row)


def _stage_names(c: Any, pipeline_id: str | None) -> dict[str, str]:
    """{stage id: name} of a pipeline's stages, in order."""
    if not pipeline_id:
        return {}
    rows: Any = c.execute("SELECT id, name FROM stages WHERE pipeline_id=? ORDER BY position, id", (pipeline_id,))
    return {r["id"]: r["name"] for r in rows}


def may_change(c: Any, actor: str, pipeline_id: str | None) -> bool:
    """Whether a person may change the rules on this pipeline ('' is the company: its owner and Admins). A bot never
    does: its writes are suggestions."""
    if not H.is_human(actor):
        return False
    try:
        row = _pipeline_row(c, pipeline_id)
    except Problem:
        return False
    return bool(pipeline_settings.may_change(c, actor, row))


def _refuse_unless(c: Any, actor: str, pipeline_id: str | None) -> None:
    if not may_change(c, actor, pipeline_id):
        if pipeline_id:
            raise Problem("forbidden", "Only the pipeline's Manager and Admins change its rules.", 403)
        raise Problem("forbidden", "Only the company's owner and Admins change company rules.", 403)


def _checked(c: Any, fields: Row) -> Row:
    """The fields as stage_rules takes them: `pipeline` becomes `pipeline_id`, and each stage must be the pipeline's."""
    out = {k: v for k, v in fields.items() if v is not None and k != "revision"}
    if "pipeline" in out:
        out["pipeline_id"] = out.pop("pipeline") or ""
        _pipeline_row(c, out["pipeline_id"])
    if "name" in out and not out["name"]:
        raise Problem("invalid", "A rule needs a name.", 422)
    return out


def _stages_ok(c: Any, pipeline_id: str | None, stages: list[str] | None) -> None:
    if not stages:
        return
    if not pipeline_id:
        raise Problem("invalid", "A company rule applies to every stage; name a pipeline to pick stages.", 422)
    known = _stage_names(c, pipeline_id)
    unknown = [s for s in stages if s not in known]
    if unknown:
        raise Problem("invalid", f"Not a stage of {pipeline_id}: {', '.join(unknown)}", 422)


def _row(c: Any, rule_id: str) -> Row:
    """The rule as stage_rules.view reads it (JSON decoded, `then`, its scope and cost), or 404."""
    rule: Row | None = SR.get(c, rule_id)
    if not rule:
        raise Problem("not_found", "No such stage rule", 404)
    return rule


class _Shared(NamedTuple):
    """What rules are shown with, read once for all of them (`_shared`)."""

    names: dict[str, dict[str, str]]  # {pipeline id: {stage id: name}}
    pipelines: dict[str, Row]
    replaced: dict[str, Row]  # the rules the suggestions among them name, by id
    may: Callable[[str], bool]  # `may_change` for the caller, once a pipeline


def _by_id(c: Any, sql: str, ids: Iterable[str]) -> list[Any]:
    """The rows of `sql` for these ids (its one parameter, a JSON list); no ids, no read."""
    wanted = sorted(set(ids))
    return c.execute(sql, (H._dump(wanted),)).fetchall() if wanted else []


def _shared(
    c: Any,
    actor: str,
    rules: list[Row],
    names: dict[str, dict[str, str]] | None = None,
    pipeline: Row | None = None,
) -> _Shared:
    """What `view` shows these rules with, in one read of each table. `names` and `pipeline` are what the caller has
    read already."""
    names = {} if names is None else names
    suggests = [r["suggests"] for r in rules if r.get("status") == "suggested" and r.get("suggests")]
    found = _by_id(c, "SELECT * FROM stage_rules WHERE id IN (SELECT value FROM json_each(?))", suggests)
    replaced: dict[str, Row] = {r["id"]: SR.view(r) for r in found}
    pids = {str(r["pipeline_id"]) for r in (*rules, *replaced.values()) if r.get("pipeline_id")}
    pipelines: dict[str, Row] = {pipeline["id"]: pipeline} if pipeline else {}
    for p in _by_id(c, "SELECT * FROM pipelines WHERE id IN (SELECT value FROM json_each(?))", pids - set(pipelines)):
        pipelines[p["id"]] = dict(p)
    stages = "SELECT pipeline_id, id, name FROM stages WHERE pipeline_id IN (SELECT value FROM json_each(?))"
    for s in _by_id(c, stages, pids - set(names)):
        names.setdefault(s["pipeline_id"], {})[s["id"]] = s["name"]
    person = bool(H.is_human(actor))
    admin = person and bool(pipeline_settings.company_admin(c, actor))

    @cache
    def may(pid: str) -> bool:
        if not person or (pid and pid not in pipelines):
            return False
        return bool(pipeline_settings.may_change(c, actor, pipelines.get(pid), admin=admin))

    return _Shared(names, pipelines, replaced, may)


def _named(out: Row, shared: _Shared) -> None:
    """Adds `pipeline_name` and `stage_names` to a rule; what is gone goes by its id."""
    pid: str = out.get("pipeline_id") or ""
    stage_names = shared.names.get(pid, {})
    out["pipeline_name"] = shared.pipelines[pid]["name"] if pid in shared.pipelines else pid
    stages: list[str] = out.get("stages") or []
    out["stage_names"] = [stage_names.get(s, s) for s in stages]


def _replaced(c: Any, suggestion: Row) -> Row | None:
    """The rule in force a bot's suggested change or retire names, or None for a new rule (or one gone since)."""
    rid = suggestion.get("suggests") or ""
    return SR.get(c, rid) if rid else None


def view(
    c: Any, actor: str, rule: Row, names: dict[str, dict[str, str]] | None = None, shared: _Shared | None = None
) -> Row:
    """A rule as its caller reads it: stage_rules.view's (from get or listed), with the names of its pipeline and
    stages and `can_edit`. A bot's suggestion that changes or retires a rule also carries `replaces` (that rule, as
    it is now) and `retires` (true for a retire, with the bot's reason in `retire_why`), so a person sees what accepting
    does. Accepting it changes both rules, so `can_edit` asks for both pipelines. A list passes what its rules share
    (`shared`); a rule on its own reads it here."""
    shared = shared or _shared(c, actor, [rule], names)
    out: Row = dict(rule)
    _named(out, shared)
    may = shared.may(out.get("pipeline_id") or "")
    if out.get("status") == "suggested" and out.get("suggests"):
        params: Row = out.get("then_params") or {}
        why = params.get("retire")
        out["retires"] = why is not None
        out["retire_why"] = why if isinstance(why, str) else ""
        old = shared.replaced.get(out["suggests"])
        if old is not None:
            old = dict(old)
            _named(old, shared)
            out["replaces"] = {
                k: old.get(k)
                for k in (
                    "id",
                    "name",
                    "pipeline_id",
                    "pipeline_name",
                    "stages",
                    "stage_names",
                    "event",
                    "timer",
                    "cond",
                    "jev",
                    "then",
                    "reason",
                    "scope",
                    "revision",
                    "retired_at",
                )
            }
            may = may and shared.may(old.get("pipeline_id") or "")
    out["can_edit"] = bool(may and not out.get("retired_at") and out.get("status") in ("active", "suggested"))
    return out


def listing(
    c: Any,
    actor: str,
    pipeline: str | None = None,
    stage: str | None = None,
    status: str = "active",
    mine: bool = False,
    reads: Callable[[str], bool] | None = None,
) -> Row:
    """The rules, optionally only those that apply to a pipeline (and a stage), each as `view` reads it; retired ones
    only with status=retired. With `mine`, only the rules the caller wrote or suggested. With `reads`, a task's own
    rule only when it says the caller reads that task."""
    if stage and not pipeline:
        raise Problem("invalid", "A stage is named with its pipeline.", 422)
    pipeline_row = _pipeline_row(c, pipeline)
    names: dict[str, dict[str, str]] = {}
    if pipeline and stage:
        names[pipeline] = _stage_names(c, pipeline)
        if stage not in names[pipeline]:
            raise Problem("not_found", f"No stage {stage} in {pipeline}", 404)
    if status == "retired":
        every: list[Row] = SR.listed(c, pipeline_id=pipeline, stage_id=stage, retired=True)
        rows = [r for r in every if r.get("retired_at")]
    else:
        wanted = None if status in (None, "", "any") else status
        rows = SR.listed(c, pipeline_id=pipeline, stage_id=stage, status=wanted, retired=status == "any")
    if mine:
        rows = [r for r in rows if r.get("created_by") == actor]
    if reads is not None:
        # A task's own rule shows only to someone who reads that task: its name and questions may say what it is.
        readable = cache(reads)
        rows = [r for r in rows if not r.get("target_id") or readable(str(r["target_id"]))]
    shared = _shared(c, actor, rows, names, pipeline_row)
    items = [view(c, actor, r, shared=shared) for r in rows]
    items.sort(key=lambda r: (SCOPES.index(r.get("scope") or "company"), r.get("created_at") or "", r["id"]))
    return {
        "items": items,
        "built_in": list(SR.BUILT_IN),
        "may_add": bool(pipeline and shared.may(pipeline)),
        "may_suggest": bool(H.is_bot(actor)),
    }


def _automations(c: Any) -> tuple[list[Row], list[Row]]:
    """(wakes, automations on tasks): the "What wakes" automations and the automations a task starts, as id, name and
    whether it is on. Both are edited on the Automations page."""
    if not H._has_table(c, "automations"):
        return [], []
    from . import automations as _automations_mod

    AU: Any = _automations_mod
    wakes: list[Row] = []
    tasks: list[Row] = []
    r: Any
    for r in c.execute("SELECT * FROM automations WHERE deleted_at IS NULL ORDER BY created_at, id").fetchall():
        try:
            flow: Row = AU.flow_of(r)
        except Exception:  # noqa: BLE001 - a flow that cannot be read is not listed
            continue
        if flow.get("builtin"):
            continue
        item = {"id": r["id"], "name": flow.get("name") or r["id"], "enabled": bool(r["enabled"])}
        trigger: Row = flow.get("trigger") or {}
        if str(r["id"]).startswith(WAKES_PREFIX):
            wakes.append(item)
        elif trigger.get("type") == "task_received" or (
            trigger.get("type") == "event" and str(trigger.get("name") or "").startswith("task.")
        ):
            tasks.append(item)
    return wakes, tasks


def groups(c: Any, auth: Any, who: Any) -> Row:
    """The Rules page's groups, in the page's order, each with its count; and the Wakes, Automations on tasks and Built
    in rows the page lists read-only."""
    from . import org_rules as _org_rules

    org_rules: Any = _org_rules
    org: dict[str, int] = org_rules.counts(c, auth, who)
    # SR.listed's rules in force and suggested, counted without reading them.
    counted = "SELECT status, COUNT(*) FROM stage_rules WHERE on_kind != ? AND coalesce(retired_at, '') = '' GROUP BY 1"
    stage: dict[str, int] = dict(c.execute(counted, (SR.SYSTEM,)).fetchall()) if SR.has_table(c) else {}
    wakes, tasks = _automations(c)
    counts: list[tuple[str, str, int]] = [
        ("internal", "Company", org["internal"]),
        ("external", "Outside", org["external"]),
        ("stages", "Pipelines and stages", stage.get("active", 0)),
        ("due", "Due", org["due"]),
        ("wakes", "Wakes", len(wakes)),
        ("automations", "Automations on tasks", len(tasks)),
        ("builtin", "Built in", len(SR.BUILT_IN)),
        ("suggested", "Suggested", org["suggested"] + stage.get("suggested", 0)),
    ]
    return {
        "groups": [{"key": k, "label": label, "count": n} for k, label, n in counts],
        "wakes": wakes,
        "automations": tasks,
        "built_in": list(SR.BUILT_IN),
    }


def _reads_task(c: Any, auth: Any, who: Any, task_id: str) -> bool:
    try:
        auth.task(c, who, task_id, tags=False)
    except (Problem, H.Refused):
        return False
    return True


def _read(store: "Store") -> "AbstractContextManager[sqlite3.Connection]":
    """One snapshot for everything an answer reads, with the connection's read cache."""
    return cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction())


def _fresh(store: "Store", who: Any, rule_id: str) -> Row:
    with _read(store) as c:
        return view(c, who.actor, _row(c, rule_id))


router = api_routing.router()


@router.get(
    "/api/v2/rule-groups",
    **api_v2(
        "Rules",
        "getRuleGroups",
        "The Rules page's groups with a count each (Company, Outside, Pipelines and stages, Due, Wakes, Automations on tasks, Built in, Suggested), and the Wakes, Automations on tasks and Built in rows",
        "RuleGroups",
    ),
)
def rule_groups(request: Request, deps: Injected) -> Row:
    """The Rules page's groups with a count each: Company, Outside, Pipelines and stages, Due, Wakes, Automations
    on tasks, Built in and Suggested; and the Wakes, Automations on tasks and Built in rows."""
    store = deps.store
    auth = deps.auth
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    with _read(store) as c:
        return groups(c, auth, who)


@router.get(
    "/api/v2/stage-rules",
    **api_v2(
        "Rules",
        "listStageRules",
        "Stage rules; with pipeline (and stage) the ones that apply there, most specific first, and the built-in behaviours (read-only). status active, suggested, retired or any; mine: the caller's own",
        "StageRuleList",
    ),
)
def stage_rules_list(
    request: Request,
    deps: Injected,
    pipeline: str | None = None,
    stage: str | None = None,
    status: Literal["active", "suggested", "retired", "any"] = "active",
    mine: bool = False,
) -> Row:
    """The stage rules. With `pipeline` (and `stage`), only those that apply there: that stage's, the whole
    pipeline's and the company's, most specific first. `status` active (default), suggested, retired or any; `mine`
    only those the caller wrote or suggested. `built_in` lists the behaviours in code, read-only."""
    store = deps.store
    auth = deps.auth
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    with _read(store) as c:
        return listing(c, who.actor, pipeline, stage, status, mine, lambda task_id: _reads_task(c, auth, who, task_id))


@router.get("/api/v2/stage-rules/{rule_id}", **api_v2("Rules", "getStageRule", "One stage rule, with its cost"))
def stage_rules_show(request: Request, rule_id: str, deps: Injected) -> Row:
    """One stage rule: On, When, If, Then, what it costs, and whether the caller may change it."""
    store = deps.store
    auth = deps.auth
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    with _read(store) as c:
        row = _row(c, rule_id)
        if row.get("target_id"):
            auth.task(c, who, row["target_id"], tags=False)  # a task's own rule, only to whoever reads the task
        return view(c, who.actor, row)


@router.post(
    "/api/v2/stage-rules",
    **api_v2(
        "Rules",
        "addStageRule",
        "Add a stage rule (On, When, If, Then); a bot's is a suggestion a person accepts or skips",
        "StageRuleView",
    ),
)
def stage_rules_add(request: Request, body: StageRuleFields, deps: Injected) -> Row:
    """Add a stage rule. A person who may change the pipeline adds it in force; a bot's is a suggestion that a
    person accepts or skips."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]

    def work(c: Any) -> Row:
        fields = _checked(c, body.model_dump())
        fields.setdefault("pipeline_id", "")
        _stages_ok(c, fields["pipeline_id"], fields.get("stages"))
        if not fields.get("stages"):
            raise Problem("validation", ON_A_STAGE, 422)
        if not fields.get("name"):
            raise Problem("invalid", "A rule needs a name.", 422)
        if not H.is_bot(who.actor):
            _refuse_unless(c, who.actor, fields["pipeline_id"])
        return {"id": SR.add(c, who.actor, fields)["id"]}

    made: Row = mutate(request, body, work)
    return _fresh(store, who, made["id"])


@router.post(
    "/api/v2/stage-rules/{rule_id}",
    **api_v2(
        "Rules",
        "editStageRule",
        "Change a stage rule against the revision read; a bot's change is a suggestion",
        "StageRuleView",
    ),
)
def stage_rules_edit(request: Request, rule_id: str, body: StageRuleEdit, deps: Injected) -> Row:
    """Change a stage rule: only the fields sent, against the `revision` read. A bot's change is a suggestion that
    replaces the rule once a person accepts it."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]

    def work(c: Any) -> Row:
        row = _row(c, rule_id)
        if row.get("target_id"):
            auth.task(c, who, row["target_id"], tags=False)  # private task-scoped rules require task read access
        if row.get("retired_at"):
            raise Problem("conflict", "This rule is retired.", 409)
        if row["revision"] != body.revision:
            raise Problem("conflict", "The rule changed since you read it. Read it again.", 409)
        fields = _checked(c, body.model_dump())
        pid = fields.get("pipeline_id", row["pipeline_id"])
        stages = fields["stages"] if "stages" in fields else row["stages"]
        _stages_ok(c, pid, stages)
        if row["stages"] and not stages:
            raise Problem("validation", ON_A_STAGE, 422)
        if not H.is_bot(who.actor):
            _refuse_unless(c, who.actor, row["pipeline_id"])
            _refuse_unless(c, who.actor, pid)
        return {"id": SR.edit(c, who.actor, rule_id, fields, body.revision)["id"]}

    made: Row = mutate(request, body, work)
    return _fresh(store, who, made["id"])


def _decide(
    store: "Store",
    auth: "Auth",
    mutate: Callable[..., Any],
    request: Request,
    rule_id: str,
    body: StageRuleDecide,
    action: str,
) -> Row:
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    bot = not H.is_human(who.actor)
    if bot and action != "retire":
        raise Problem("forbidden", "A bot suggests rules; a person accepts or skips them.", 403)

    def work(c: Any) -> Row:
        row = _row(c, rule_id)
        if row.get("target_id"):
            auth.task(c, who, row["target_id"], tags=False)  # private task-scoped rules require task read access
        if body.revision is not None and row["revision"] != body.revision:
            raise Problem("conflict", "The rule changed since you read it. Read it again.", 409)
        if row.get("retired_at"):
            raise Problem("conflict", "This rule is retired.", 409)
        if action == "retire" and row["status"] != "active":
            raise Problem("conflict", "Only a rule in force is retired; skip a suggestion.", 409)
        if action in ("accept", "skip") and row["status"] != "suggested":
            raise Problem("conflict", "This rule is not a suggestion.", 409)
        if not bot:
            _refuse_unless(c, who.actor, row["pipeline_id"])
        old = _replaced(c, row) if action == "accept" else None
        if old is not None:
            if old.get("target_id"):
                auth.task(c, who, old["target_id"], tags=False)
            # Accepting rewrites or retires the rule it names: the person must be one who may change that rule
            # too, or a pipeline's manager could take a company rule (or another pipeline's) for their own.
            _refuse_unless(c, who.actor, old["pipeline_id"])
            if old.get("retired_at"):
                raise Problem("conflict", "The rule this suggestion changes is retired; skip it.", 409)
            if (old.get("updated_at") or "") > (row.get("created_at") or ""):
                raise Problem("conflict", "The rule changed after the bot suggested this; skip it and ask again.", 409)
        if action == "retire":
            # A bot's retire is a suggestion to retire it, a person's takes it out of force.
            return {"id": SR.retire(c, who.actor, rule_id, body.why)["id"]}
        # Accepting a suggested change answers with the rule it changed.
        return {"id": getattr(SR, action)(c, who.actor, rule_id)["id"]}

    done: Row = mutate(request, body, work)
    return _fresh(store, who, done["id"])


@router.post(
    "/api/v2/stage-rules/{rule_id}/retire",
    **api_v2("Rules", "retireStageRule", "Retire a stage rule in force", "StageRuleView"),
)
def stage_rules_retire(request: Request, rule_id: str, body: StageRuleDecide, deps: Injected) -> Row:
    """Retire a stage rule in force: it stops applying, and stays readable with status=retired. A bot's retire is
    a suggestion to retire it, which a person accepts or skips."""
    return _decide(deps.store, deps.auth, deps.mutate, request, rule_id, body, "retire")


@router.post(
    "/api/v2/stage-rules/{rule_id}/accept",
    **api_v2("Rules", "acceptStageRule", "A person accepts a bot's suggested stage rule or change", "StageRuleView"),
)
def stage_rules_accept(request: Request, rule_id: str, body: StageRuleDecide, deps: Injected) -> Row:
    """A person accepts a bot's suggestion: a new rule comes into force, a change replaces the rule it names."""
    return _decide(deps.store, deps.auth, deps.mutate, request, rule_id, body, "accept")


@router.post(
    "/api/v2/stage-rules/{rule_id}/skip",
    **api_v2("Rules", "skipStageRule", "A person skips a suggested stage rule", "StageRuleView"),
)
def stage_rules_skip(request: Request, rule_id: str, body: StageRuleDecide, deps: Injected) -> Row:
    """A person skips a bot's suggestion: it is set aside and nothing changes."""
    return _decide(deps.store, deps.auth, deps.mutate, request, rule_id, body, "skip")


@router.post(
    "/api/v2/pipelines/{pipeline_id}/stages/{stage_id}/preview",
    **api_v2(
        "Rules",
        "previewStageRules",
        "Try a draft Skip this stage when question or decision model check on the stage's recent tasks the caller may read, and count the open tasks a save would move at once. Changes nothing; asks the decision model (429 at the Decide spend cap)",
        "StagePreviewAnswer",
        idempotency="Not needed: a preview changes nothing.",
    ),
)
def stage_preview(request: Request, pipeline_id: str, stage_id: str, body: StagePreview, deps: Injected) -> Row:
    """What a draft rule would do: each recent task's result under the draft and under the stage's saved rule, and
    `open_impact`. A person who may change the pipeline, or a bot, may ask. Nothing is written but the Decide spend;
    the decision model is asked with no transaction held."""
    from . import judge
    from . import pipeline_judges
    from . import stage_preview as preview

    store = deps.store
    auth = deps.auth
    who: Any = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    if body.skip_rule is None and body.check_rubric is None and not body.watch_rules:
        raise Problem("validation", "Send a skip_rule, a check_rubric, watch_rules, or a combination", 422)
    with _read(store) as c:
        _pipeline_row(c, pipeline_id)
        if not H.is_bot(who.actor):
            _refuse_unless(c, who.actor, pipeline_id)
        watch_drafts = [r.model_dump(exclude_unset=True) for r in (body.watch_rules or [])]
        watch_needs_decide = False
        for r in watch_drafts:
            if "ask" in r:
                if str(r.get("ask") or "").strip():
                    watch_needs_decide = True
            elif r.get("id"):
                saved_w = SR.get(c, str(r["id"]))
                if saved_w and str(saved_w.get("ask") or "").strip():
                    watch_needs_decide = True
        needs_decide = body.skip_rule is not None or body.check_rubric is not None or watch_needs_decide
        if needs_decide and judge.over_spend_cap(c, store.settings) is not None:  # pyright: ignore[reportUnknownMemberType]
            raise Problem("spend_cap", judge.FAILED["spend_cap"], 429)
        question = body.skip_rule.question if body.skip_rule else None
        answer, jobs, watch_jobs = preview.preview(
            c, who, auth, pipeline_id, stage_id, question, body.check_rubric, body.limit, watch_rules=watch_drafts
        )
    judged: list[Row] = (
        pipeline_judges.judge_many(store, [(asked, attachment) for _f, _n, _w, asked, attachment in jobs])
        if jobs
        else []
    )
    out = preview.results(answer, jobs, judged)
    if watch_jobs:
        preview.evaluate_watches(store, who, out, watch_jobs)
    return out
