"""Wake rules as "What wakes" automations, and the read-only built-ins that show what Tico runs from its own tables.

- A scope's wake rules live in its "What wakes" automations (ids under WAKES_PREFIX), one Filter step per rule;
  rules.py decides wakes from them (`wake_rows`), so an edit there (a rule turned off, deleted, its event or outcome
  changed) is what wakes the bot. A save they cannot carry out is refused (`check_wakes`).
- `What wakes bots` (WAKES_BUILTIN) shows rules.py's built-in rules read-only; system jobs and the Health Monitor show
  as read-only mirrors (`_mirror`), kept in step by automation_builtins.sync_system_mirrors.

The rules table keeps whatever rows an older install still has; rules.py reads them beside these.
"""

import json
import logging

from . import automation_flow as F
from .store import H, Problem

log = logging.getLogger("tico.redesign_migration")
WAKES_PREFIX = "auto_wakes_"  # custom "What wakes" automations: rules.py reads its rows from these
WAKES_BUILTIN = "auto_builtin_wakes"  # the hub's own "What wakes bots" (automations.ensure_builtins)
OUTCOME_DO = {
    "wake": "wake_bot",
    "batch": "wake_bot",
    "action": "wake_bot",
    "note": "note",
    "ignore": "archive",
    "ask": "leave_for_you",
}
DO_OUTCOME = {"wake_bot": "wake", "note": "note", "archive": "ignore", "leave_for_you": "ask"}


def _now():
    return H.now()


def _json(raw, default):
    try:
        value = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _owner_person(who):
    return "person:" + H.actor_id(who.actor) if who.role in ("owner", "human") and H.actor_id(who.actor) else None


def _bot_name(c, slug):
    row = H.bot(c, slug) or {}
    return (row.get("display_name") or "").strip() or slug


def _zone():
    """Company time (system jobs run in it) as a zone name."""
    from . import system_routines as SR

    zone = SR.zone()
    return str(getattr(zone, "key", zone))


def _mirror(name, owner, key, controls, source, words=""):
    """A read-only built-in automation that shows something Tico still runs from its own table."""
    return {
        "name": name[:120],
        "owner": owner,
        "builtin": True,
        "readonly": True,
        "enabled": bool(controls.get("on", True)),
        "trigger": {"type": "event", "name": "tico.builtin." + key},
        "steps": [],
        "controls": controls,
        "source": source,
        **({"description": words[:500]} if words else {}),
    }


class _System:
    """Who Tico's own writes act as: the top of the org (owner rights, so scope rules have a person to own them), or
    the Tico on an install with nobody yet."""

    def __init__(self, actor, role):
        self.actor, self.role = actor, role


def system_who(c):
    from . import automations

    top = automations.top_person(c)
    return _System("human:" + top, "owner") if top else _System(H.TICO_ACTOR, "keeper")


def _save(c, who, flow, via="system"):
    """A new automation Tico makes for itself (a read-only mirror, a What wakes automation). Returns its id."""
    from . import automations

    aid = (WAKES_PREFIX if flow.get("wakes") else "auto_mig_") + H.new_id()
    automations._save(c, who.actor, aid, automations._checked(c, flow, wake_steps=False), None, via=via)
    return aid


def wakes_builtin(owner):
    """`What wakes bots`: the built-in wake rules (rules.py, which keeps deciding by them) shown read-only, a Filter
    step per ten rules. Its `event` trigger is never emitted and `readonly` keeps the engine off it."""
    from . import rules

    listed = rules._builtins()
    steps = []
    for start in range(0, len(listed), F.MAX_RULES):
        chunk = listed[start : start + F.MAX_RULES]
        steps.append(
            {
                "id": f"b{start // F.MAX_RULES + 1}",
                "type": "filter",
                "rules": [
                    {
                        "when": [] if r["event"] == "*" else [{"field": "event", "op": "is", "value": r["event"]}],
                        "then": [
                            {
                                "do": OUTCOME_DO.get(r["then"], "wake_bot"),
                                "args": {"outcome": r["then"], "rule": r["id"], "words": r.get("words", "")[:300]},
                            }
                        ],
                        "stop": True,
                    }
                    for r in chunk
                ],
            }
        )
    return {
        **_mirror("What wakes bots", owner, "wakes", {"on": True}, {"kind": "builtin", "id": "wake-builtins"}),
        "steps": steps,
    }


def _rule_step(n, row):
    """One wake rule as its own Filter step: the event (and the rule's simple conditions) as `when`, its outcome as the
    action, and the whole row in the action's args, which is what rules.py reads back. `row` is a rules-table row (or
    a dict with its columns)."""
    when = _json(row["condition"], {})
    params = _json(row["params"], {})
    conds = [] if row["event"] == "*" else [{"field": "event", "op": "is", "value": row["event"]}]
    for key, value in sorted(when.items()):
        if isinstance(value, (str, int, float, bool)) and F.FIELD.fullmatch(str(key)) and len(conds) < F.MAX_CONDS:
            conds.append({"field": "task." + str(key), "op": "is", "value": value})
    keys = ("id", "scope_kind", "scope_id", "event", "position", "note", "created_by", "revision", "ask", "questions")
    rule = {k: row[k] for k in keys if k in row.keys()}
    # Saved inside the automation's flow under these keys; the columns are created_at and updated_at.
    rule.update(
        {
            saved: row[column]
            for saved, column in (("created", "created_at"), ("updated", "updated_at"))
            if column in row.keys()
        }
    )
    rule["action_by"] = dict(row).get("action_by")
    rule["when"] = when
    do = OUTCOME_DO.get(row["then_outcome"], "wake_bot")
    if row["then_outcome"] == "action" and params.get("action") in F.ACTIONS:
        do = params["action"]
    return {
        "id": f"r{n}",
        "type": "filter",
        "enabled": bool(row["enabled"]),
        "rules": [
            {
                "when": conds,
                "match": "all",
                "stop": True,
                "then": [{"do": do, "args": {"outcome": row["then_outcome"], "params": params, "rule": rule}}],
            }
        ],
    }


def _wakes_name(c, scope, ident, me):
    """A "What wakes" automation's name and owner for one scope."""
    if scope == "bot" and H.bot(c, ident):
        return f"What wakes {_bot_name(c, ident)}", "bot:" + ident
    words = {
        "team": "every bot",
        "department": f"the {ident} bots",
        "pipeline": f"bots on {ident} tasks",
        "task": f"bots on task {ident}",
    }.get(scope, f"{scope} {ident}".strip())
    return f"What wakes {words}", me


def _wakes_of(c, scope_kind, scope_id):
    """The "What wakes" automations of one scope, oldest first."""
    from . import automations

    out = []
    for row in c.execute(
        "SELECT * FROM automations WHERE id>=? AND id<? AND deleted_at IS NULL ORDER BY created_at, id",
        (WAKES_PREFIX, WAKES_PREFIX[:-1] + "`"),
    ).fetchall():
        flow = automations.flow_of(row)
        if (flow.get("wakes") or {}) == {"scope_kind": scope_kind, "scope_id": scope_id}:
            out.append((row, flow))
    return out


def add_wake_rules(c, scope_kind, scope_id, rows, via="wake rules", actor=None):
    """In the caller's write, wake rules (dicts with the rules table's columns) join one scope's "What wakes"
    automation: the newest with room for them, else a new one. Returns the automation ids written. Raises Problem when
    a scope that is not one bot's has no person to own a new one."""
    from . import automations

    who, out = system_who(c), []
    writer = actor or who.actor
    for part in range(0, len(rows), F.MAX_STEPS):
        chunk = rows[part : part + F.MAX_STEPS]
        need_enabled = any(r.get("enabled", 1) for r in chunk)
        found = next(
            (
                (row, flow)
                for row, flow in reversed(_wakes_of(c, scope_kind, scope_id))
                if (not need_enabled or row["enabled"]) and len(flow["steps"]) + len(chunk) <= F.MAX_STEPS
            ),
            None,
        )
        if found:
            aid, before = found[0]["id"], found[1]
            base, had = before, list(before["steps"])
        else:
            name, owner = _wakes_name(c, scope_kind, scope_id, _owner_person(who))
            if not owner:
                raise Problem("conflict", f"Nobody owns {name} yet: add a person first", 409)
            aid, before, had = WAKES_PREFIX + H.new_id(), None, []
            base = {
                "name": name[:120],
                "owner": owner,
                "enabled": True,
                "wakes": {"scope_kind": scope_kind, "scope_id": scope_id},
                "trigger": {"type": "event", "name": "tico.wake"},
            }
        start, taken, steps = len(had), {s["id"] for s in had}, []
        for n, row in enumerate(chunk):
            step = _rule_step(start + n + 1, row)
            while step["id"] in taken:
                step["id"] = f"r{start + n + 1}x{H.new_id()[:4]}"
            taken.add(step["id"])
            steps.append(step)
        after = {**base, "steps": [*had, *steps]}
        automations._save(c, writer, aid, automations._checked(c, after, wake_steps=False), before, via=via)
        out.append(aid)
    return out


def _made_by(rule, created_by):
    """Whether a Filter rule is a wake rule `created_by` made."""
    return any(
        isinstance((t.get("args") or {}).get("rule"), dict) and t["args"]["rule"].get("created_by") == created_by
        for t in rule.get("then") or []
    )


def drop_wake_rules(c, scope_kind, scope_id, created_by):
    """Take out of a scope's "What wakes" automations the rules `created_by` made (a Custom profile's copied rows,
    when the bot changes profile), and nothing else: a step keeps its other rules, and goes only once it holds none.
    An automation left with no step is deleted as any delete is (`automations.remove`). Returns how many went."""
    from . import automations

    who, gone = system_who(c), 0
    for row, flow in _wakes_of(c, scope_kind, scope_id):
        keep, dropped = [], 0
        for step in flow["steps"]:
            rules = [r for r in step.get("rules") or [] if not _made_by(r, created_by)]
            dropped += len(step.get("rules") or []) - len(rules)
            if rules:
                keep.append({**step, "rules": rules})
        if not dropped:
            continue
        gone += dropped
        if keep:
            kept = {**flow, "steps": keep}
            automations._save(
                c, who.actor, row["id"], automations._checked(c, kept, wake_steps=False), flow, via="profile"
            )
        else:
            automations.remove(c, who.actor, row, via="profile")
    return gone


def wake_rules_by(c, scope_kind, scope_id, created_by):
    """How many rules `created_by` made are in a scope's "What wakes" automations."""
    return sum(
        1
        for _, flow in _wakes_of(c, scope_kind, scope_id)
        for s in flow["steps"]
        for r in s.get("rules") or []
        if _made_by(r, created_by)
    )


def _scalar(key, value):
    return isinstance(value, (str, int, float, bool)) and bool(F.FIELD.fullmatch(str(key)))


def wake_rules_of(aid, flow):
    """A "What wakes" automation's rules, read from what it shows: each Filter rule's `event is` condition is the
    event, its `task.<field> is <value>` conditions the rule's conditions, its action the outcome. What a rule
    carries out of sight is only its id, scope and history, and the conditions a filter cannot show (a list, a
    range). Raises ValueError (why) for a flow a wake rule cannot express, which `check_wakes` refuses on save."""
    scope = flow.get("wakes") or {}
    trigger = flow.get("trigger") or {}
    if trigger.get("type") != "event" or trigger.get("name") != "tico.wake":
        raise ValueError("its trigger stays the wake rules' own (event tico.wake)")
    if flow.get("destinations"):  # the wake executor (rules.py) runs one action per rule; it cannot run a destination
        raise ValueError("a wake rule takes no destinations: its one action is its outcome")
    out = []
    for n, step in enumerate(flow.get("steps") or []):
        if step.get("type") != "filter":
            raise ValueError(
                f"step {step.get('id')} is a {step.get('type')}: it holds wake rules, one Filter step each"
            )
        for i, rule in enumerate(step.get("rules") or []):
            where = f"step {step.get('id')} rule {i + 1}"
            then = rule.get("then") or []
            if rule.get("to") is not None or rule.get("next") is not None:
                raise ValueError(f"{where}: a wake rule takes no 'to' or 'next': it does its one action and stops")
            if len(then) != 1:
                raise ValueError(f"{where}: a wake rule does one thing (wake, note, archive or leave for you)")
            if rule.get("stop") is False:
                raise ValueError(f"{where}: a wake rule stops at the first match; keep 'stop' on")
            action = then[0]
            args = action.get("args") or {}
            source = args.get("rule") if isinstance(args.get("rule"), dict) else {}
            event, when = None, {}
            conds = rule.get("when") or []
            if len(conds) > 1 and rule.get("match", "all") != "all":
                raise ValueError(f"{where}: a wake rule matches all of its conditions")
            for cond in conds:
                field, op = str(cond.get("field") or ""), cond.get("op")
                if field == "event" and op == "is" and event is None and isinstance(cond.get("value"), str):
                    event = cond["value"]
                elif field.startswith("task.") and op == "is" and _scalar(field[5:], cond.get("value")):
                    when[field[5:]] = cond["value"]
                else:
                    raise ValueError(f"{where}: a wake rule's conditions are 'event is' and 'task.<field> is'")
            # The conditions it never showed (not a simple value) stay; every one it showed is as the filter says.
            when = {**{k: v for k, v in (source.get("when") or {}).items() if not _scalar(k, v)}, **when}
            do, outcome = action.get("do"), args.get("outcome")
            params = args.get("params") if isinstance(args.get("params"), dict) else {}
            # What `_rule_step` showed for the rule's own outcome: kept, with its params, while shown.
            was = (
                params["action"]
                if outcome == "action" and params.get("action") in F.ACTIONS
                else OUTCOME_DO.get(outcome, "wake_bot")
            )
            if not (outcome and source and do == was):
                if do not in DO_OUTCOME:
                    raise ValueError(f"{where}: a wake rule wakes, notes, archives or leaves for you, not {do}")
                outcome, params = DO_OUTCOME[do], {}
            out.append(
                {
                    "id": source.get("id") or f"{aid}.{step.get('id')}.{i + 1}",
                    "scope_kind": scope.get("scope_kind") or source.get("scope_kind") or "bot",
                    "scope_id": scope.get("scope_id") or source.get("scope_id") or "",
                    "event": event or "*",
                    "condition": json.dumps(when, sort_keys=True),
                    "then_outcome": outcome,
                    "params": json.dumps(params, sort_keys=True),
                    "enabled": 0 if step.get("enabled") is False else 1,
                    "position": source.get("position") if source.get("position") is not None else n + 1,
                    "note": source.get("note") or "",
                    "created_by": source.get("created_by") or "",
                    "created_at": source.get("created") or "",
                    "updated_at": source.get("updated") or "",
                    "revision": source.get("revision") or 1,
                    "action_by": source.get("action_by"),
                    "ask": str((source or {}).get("ask") or "").strip() or _first_ask((source or {}).get("questions")),
                    "questions": _questions((source or {}).get("questions")),
                }
            )
    return out


def _first_ask(saved):
    """Fallback for older What-wakes flows that still carry legacy typed `questions` without `ask`."""
    parsed = _json(saved, []) if isinstance(saved, str) else saved
    listed = parsed.get("questions") if isinstance(parsed, dict) else parsed
    if isinstance(listed, list):
        for one in listed:
            if isinstance(one, dict) and isinstance(one.get("ask"), str) and one["ask"].strip():
                return one["ask"].strip()[:500]
    return ""


def _questions(saved):
    """A rule's Decide questions as the rules table holds them: JSON text, or None for none."""
    if isinstance(saved, str):
        return saved or None
    return json.dumps(saved) if saved else None


def _stages_of(c, pipeline_id):
    """A pipeline's stages in order, as (id, name), retired ones left out."""
    return [
        (r[0], r[1])
        for r in c.execute(
            "SELECT id, name FROM stages WHERE pipeline_id=? AND retired_at IS NULL ORDER BY position, id",
            (pipeline_id,),
        )
    ]


def _named(when):
    """The stage values a rule's `when` names (one name or id, or a list of them), or None when it names no stage."""
    if "stage" not in when:
        return None
    value = when["stage"]
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def _missing_stages(c, scope, when):
    """[(value, stage names)] for each stage a pipeline-scoped rule names that its pipeline does not have. A stage is
    matched as rules.py matches it: by name or by id, ignoring case. A rule scoped to a team, department or bot names
    no one pipeline's stages, so nothing is checked for it."""
    named = _named(when)
    if named is None or scope.get("scope_kind") != "pipeline":
        return []
    stages = _stages_of(c, scope.get("scope_id") or "")
    known = {str(s).lower() for ident, name in stages for s in (ident, name)}
    return [(value, [name for _, name in stages]) for value in named if value.lower() not in known]


def _missing_why(value, names):
    return (
        f'The wake rule names stage "{value}", which its pipeline does not have. Its stages are: '
        f'{", ".join(names) or "none"}. Use one of those names, or its id.'
    )


# A task's own events are an automation's trigger (backend/automation_triggers.py), not a wake rule's: no wake rule
# hears them, so a What wakes rule on one would show as on and never run.
TASK_EVENTS = ("task.created", "task.step_changed", "task.done", "task.closed", "task.reopened", "task.assigned")


def _task_event_why(event):
    return (
        f"A wake rule never hears {event}: it judges messages to bots. "
        f"Make an automation triggered by the event {event} instead."
    )


def wake_problems(c, aid, flow):
    """The wake rules of one "What wakes" automation that cannot run: [{rule, stage, why}] for one naming a stage its
    pipeline does not have, [{rule, event, why}] for one on a task event. Read for every automation payload, so a rule
    that stopped working says so; nothing here raises."""
    try:
        rows = wake_rules_of(aid, flow)
    except ValueError:
        return []
    return [
        {"rule": row["id"], "event": row["event"], "why": _task_event_why(row["event"])}
        for row in rows
        if row["event"] in TASK_EVENTS
    ] + [
        {"rule": row["id"], "stage": value, "why": _missing_why(value, names)}
        for row in rows
        for value, names in _missing_stages(c, flow.get("wakes") or {}, _json(row["condition"], {}))
    ]


def check_wakes(flow, c=None, saved=None, aid=None):
    """On save (automations._checked): a "What wakes" automation is refused (422) when an edit is one its wake rules
    cannot carry out, rather than saved to show one thing and do another. With `c`, a rule on a task event, or one
    that names a stage its pipeline does not have, is refused too; a rule that already did so in `saved` (the version
    it changes) is not, so an unrelated edit does not trip over a rule that is already flagged."""
    if not flow.get("wakes") or flow.get("readonly"):
        return
    try:
        rows = wake_rules_of(aid or "check", flow)
    except ValueError as exc:
        raise Problem("invalid", f"A What wakes automation holds wake rules: {exc}", 422) from exc
    if c is None:
        return
    kept, had = set(), set()
    if saved and aid and saved.get("wakes"):
        try:
            before = wake_rules_of(aid, saved)
        except ValueError:
            before = []
        had = {(row["id"], row["event"]) for row in before}
        kept = {
            (row["id"], value.lower())
            for row in before
            for value, _ in _missing_stages(c, saved["wakes"], _json(row["condition"], {}))
        }
    for row in rows:
        if row["event"] in TASK_EVENTS and (row["id"], row["event"]) not in had:
            raise Problem("invalid", _task_event_why(row["event"]), 422)
        for value, names in _missing_stages(c, flow["wakes"], _json(row["condition"], {})):
            if (row["id"], value.lower()) not in kept:
                raise Problem("invalid", _missing_why(value, names), 422)


def _held(c, live):
    """Every wake rule the "What wakes" automations hold, as rules-table rows; `live` keeps only enabled
    automations."""
    try:
        found = c.execute(
            "SELECT id, flow FROM automations WHERE id>=? AND id<? AND deleted_at IS NULL"
            + (" AND enabled=1" if live else ""),
            (WAKES_PREFIX, WAKES_PREFIX[:-1] + "`"),
        ).fetchall()
    except Exception:  # sqlite3.OperationalError: no automations table yet
        return []
    out = []
    for row in found:
        try:
            out += wake_rules_of(row["id"], _json(row["flow"], {}))
        except ValueError:  # saved before the check (or by hand): nothing it shows can run
            log.warning("redesign migration: %s cannot be read as wake rules", row["id"])
    return out


def wake_rows(c, event=None):
    """The wake rules of the enabled "What wakes" automations, read back as rules-table rows (rules.py adds them to
    its own). `event` keeps rows on that event or `*`; None keeps every row."""
    return [r for r in _held(c, True) if r["enabled"] and (event is None or r["event"] in (event, "*"))]


def every_wake_rule(c):
    """Every wake rule the "What wakes" automations hold, on or off, as rules-table rows (what counts toward the rule
    list's size and a scope's positions)."""
    return _held(c, False)
