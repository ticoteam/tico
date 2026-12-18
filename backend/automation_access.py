# pyright: strict
"""Who may change, pause, see, reference, delete or tell an automation (CONTRACT §2), by the org chart, and what its owner may read (mailboxes, channels) for a trigger or a find.

automations.py re-exports every name here, and the code reaches automations' own helpers and imports through `_AU()` at call time, so a test that patches `automations.<name>` still reaches it.
"""

from typing import Any, cast

from . import providers


# What automations re-exports: the private ones too, which automations itself and its callers use.
__all__ = [
    "_key",
    "Chart",
    "_managers_down",
    "may_change",
    "may_pause",
    "_intake_inbox",
    "_may_end_intake_hold",
    "readable_intake_ids",
    "may_see",
    "may_see_run_details",
    "readable_owners",
    "may_reference",
    "_seen_if_builtin",
    "deletable",
    "_require",
    "_approved",
    "_stamp_blocked",
    "_by_agent_ops",
    "_bot_draft",
    "_owner_known",
    "_checked",
    "BOT_ARGS",
    "_bot_ids",
    "_actions",
    "_step_actions",
    "RUN_MODEL_KEYS",
    "_run_model_steps",
    "_stamp",
    "_stamps",
    "_checked_run_models",
    "_finds",
    "may_tell",
    "_chooser_fits",
    "_assistants",
    "owner_person",
    "owner_mailboxes",
    "_channel_readable",
    "may_read_inbox",
]


def _AU() -> Any:
    from . import automations

    return cast(Any, automations)


def _key(ref: Any):
    """A person, bot or group ref as the org chart keys it (`p:`, `b:`, `g:`)."""
    AU = _AU()
    kind, _, ident = AU.F.owner_ref(ref).partition(":")
    return {"person": "p:", "bot": "b:", "group": "g:"}.get(kind, "?:") + ident


class Chart:
    """The org chart as the permission rule reads it: who is above whom, and who leads a group."""

    def __init__(self: Any, c: Any):
        AU = _AU()
        from . import views

        self.c = c
        self.roster, self.employees = cast(Any, views).roster(c), cast(Any, views).entries(c)
        self.archived = AU.H.archived_bots(c)
        self.groups = self.roster.get("org_groups") or cast("dict[Any, Any]", {})
        self.bare = True  # a bare person id in reports_to (backend/people.py org_parent)

    def manages(self: Any, slug: Any):
        """Whether the bot manages its direct reports now: the team rule and its own switch (report_managers.manages)."""
        AU = _AU()
        return AU.report_managers.manages(self.c, slug)

    def up(self: Any, key: Any) -> Any:
        AU = _AU()
        head, _, rest = key.partition(":")
        if head == "g":
            group = self.groups.get(rest) or cast("dict[Any, Any]", {})
            lead = self.lead(rest)
            return lead or ("p:" + group["reports_to"] if group.get("reports_to") else "")
        kind = {"p": "person", "b": "bot"}.get(head)
        return AU.people.org_parent(kind, rest, self.roster, self.employees, self.archived, self.bare) if kind else ""

    def above(self: Any, key: Any) -> Any:
        """Every key above this one, nearest first."""
        from . import org_chain

        return org_chain.walk(key, self.up)

    def lead(self: Any, gid: Any) -> Any:
        """The group's lead (CONTRACT §3 `lead`), else the person it reports to."""
        AU = _AU()
        from . import groups as G

        group = self.groups.get(gid) or cast("dict[Any, Any]", {})
        lead = cast(Any, G).lead_of(gid, self.roster, self.employees) if group else ""  # a lead who left leads nothing
        if lead:
            lead = AU.F.owner_ref(lead)
            return AU._key(lead if ":" in lead else "person:" + lead)
        return "p:" + group["reports_to"] if group.get("reports_to") else ""

    def leads(self: Any, gid: Any) -> Any:
        AU = _AU()
        return [lead for g in AU.people.group_chain(gid, self.roster) for lead in [self.lead(g)] if lead]


def _managers_down(chart: Any, me: Any, head: Any):
    """Whether bot `me` reaches `head` while every bot from the one above `head` up to `me`, `me` included, manages its
    reports (report_managers.manages). People and groups on the way are passed over, as they were before the switch."""
    path = chart.above(head)
    return all(chart.manages(key[2:]) for key in path[: path.index(me) + 1] if key.startswith("b:"))


def may_change(c: Any, who: Any, flow: Any, chart: Any = None):
    """The one rule for the UI, the CLI and MCP: the top of the org; the owner; anyone above the owner; the lead of the
    automation's group (or of a group it is in) and anyone above that lead. A peer is refused.
    A bot above it changes it only while the bots between manage their reports (_managers_down).
    A `readonly` built-in (one the migration shows for work Tico still runs elsewhere) is changed by nobody."""
    AU = _AU()
    if flow.get("readonly"):
        return False
    if who.role == "owner":
        return True
    if who.role not in ("human", "bot"):
        return False
    me = AU._key("person:" + AU.H.actor_id(who.actor) if who.role == "human" else who.actor)
    chart, owner = chart or AU.Chart(c), AU._key(flow["owner"])
    gid = (flow.get("group") or "").partition(":")[2] or (owner[2:] if owner.startswith("g:") else "")
    heads = ([] if owner.startswith("g:") else [owner]) + (chart.leads(gid) if gid else [])
    return any(
        me == head or (me in chart.above(head) and (who.role != "bot" or AU._managers_down(chart, me, head)))
        for head in heads
    )


def may_pause(c: Any, who: Any, flow: Any, can_edit: Any = None):
    """Who may switch it on or off: a built-in (read-only or not) only the top of the org, anything else whoever may
    change it. The page shows the switch on this, so a read-only built-in still shows it to the top."""
    AU = _AU()
    if flow.get("builtin") or flow.get("readonly"):
        return who.role == "owner"
    return AU.may_change(c, who, flow) if can_edit is None else can_edit


def _intake_inbox(c: Any, who: Any, aid: Any):
    AU = _AU()
    from . import channel_hooks

    readers = channel_hooks.mail().intake_readers(who)
    if not readers:
        return None
    box = channel_hooks.mail().row_by_id(c, aid.removeprefix(AU.INTAKE_AUTOMATION))
    if not box or any(channel_hooks.mail().level(c, reader, box["address"]) == "none" for reader in readers):
        return None
    return box


def _may_end_intake_hold(c: Any, who: Any, aid: Any):
    AU = _AU()
    box = AU._intake_inbox(c, who, aid)
    return bool(box and box["person_id"] == AU.H.actor_id(who.actor))


def readable_intake_ids(c: Any, who: Any, *, inboxes: Any = None):
    """The inbox gate for audit readers that filter runs or hold changes by automation id."""
    AU = _AU()
    from . import channel_hooks

    if inboxes is None:
        inboxes = channel_hooks.mail().readable_intake_inboxes(c, who)
    return {
        aid
        for (aid,) in c.execute("SELECT id FROM automations WHERE id GLOB ?", (AU.INTAKE_AUTOMATION + "*",))
        if aid.removeprefix(AU.INTAKE_AUTOMATION) in inboxes
    }


def _ops_reader(who: Any) -> bool:
    AU = _AU()
    return who.role == "bot" and who.actor in (AU.AGENT_OPS, AU.H.bot_actor(AU.H.HEALTH_MONITOR))


def readable_owners(c: Any, who: Any, owners: Any) -> frozenset[str]:
    """Resolve the teammate Read grants for an automation list in one pass. A bot's Read on a person, bot or group
    shows what they own; a person's Read on a bot shows that bot's (docs/permissions.md: Read covers its routines)."""
    if who.role not in ("bot", "human") or _ops_reader(who):
        return frozenset()
    from . import rooms, teammate_access

    # A private routine turn can read its originating automation through the bound person in auth.
    if who.attempt_id and who.actor == _AU().H.assistant_actor(c) and rooms.run_scope(c, who.attempt_id)[0] == "task":
        return frozenset()

    kinds = ("p:", "b:", "g:") if who.role == "bot" else ("b:",)
    targets = {owner for owner in owners if _key(owner).startswith(kinds)}
    if not targets:
        return frozenset()
    levels = teammate_access.levels_many(c, who, targets)
    return frozenset(owner for owner, access in levels.items() if access["read"])


def may_see(c: Any, who: Any, flow: Any, chart: Any = None, *, aid: Any = "", readable: Any = None):
    """People see what they oversee and the automations of the bots they may read. Bots can also see automations
    owned by teammates they may read."""
    AU = _AU()
    if aid.startswith(AU.INTAKE_AUTOMATION):
        return AU._intake_inbox(c, who, aid) is not None
    if _ops_reader(who):
        return True
    if who.role in ("bot", "human"):
        owner = flow["owner"]
        if owner in (readable_owners(c, who, (owner,)) if readable is None else readable):
            return True
    return AU.may_change(c, who, {**flow, "readonly": False}, chart)


def may_see_run_details(c: Any, who: Any, flow: Any, *, aid: Any, chart: Any = None):
    """Run inputs and outputs can carry private mail, messages and task data. Keep detailed history
    under its original access rule, including the inbox grant for intake runs.
    """
    AU = _AU()
    if aid.startswith(AU.INTAKE_AUTOMATION):
        return AU._intake_inbox(c, who, aid) is not None
    return AU.may_change(c, who, {**flow, "readonly": False}, chart)


def may_reference(c: Any, who: Any, aid: Any):
    """A chat message may name automation `aid` (refs.automation) when it exists and `who` may see it: the same rule as
    GET /api/v2/automations/{aid}."""
    AU = _AU()
    row = AU._row(c, aid) if isinstance(aid, str) else None
    return bool(row) and AU.may_see(c, who, AU.flow_of(row), aid=aid)


def _seen_if_builtin(c: Any, who: Any, flow: Any):
    """A built-in one is refused for what it is (409) to anyone who sees it; any other needs the change rule."""
    AU = _AU()
    return AU.may_see(c, who, flow) if flow.get("builtin") else AU.may_change(c, who, flow)


def deletable(c: Any, who: Any, aid: Any):
    """The row `who` may delete, else the refusal the delete route answers (404, 403, a built-in 409). Agent Ops checks
    it before it hands a person a Confirm card for a delete, so no card fails on the tap."""
    AU = _AU()
    row = AU._row(c, aid)
    if not row:
        raise AU.Problem("not_found", "No such automation", 404)
    if aid.startswith(AU.INTAKE_AUTOMATION) and AU._intake_inbox(c, who, aid) is None:
        raise AU.Problem("not_found", "No such automation", 404)
    if not AU._seen_if_builtin(c, who, AU.flow_of(row)):
        raise AU.Problem(
            "forbidden",
            "Only its owner, the people above its owner or its group's lead may delete this automation",
            403,
        )
    if row["builtin"]:
        raise AU.Problem("builtin", "A built-in automation cannot be deleted; the top of the org may pause it", 409)
    return row


def _require(c: Any, who: Any, flow: Any, what: Any = "change this automation"):
    AU = _AU()
    if not AU.may_change(c, who, flow):
        raise AU.Problem("forbidden", f"Only its owner, the people above its owner or its group's lead may {what}", 403)


def _approved(c: Any, row: Any):
    """Whether the version the automation runs is approved (active). A draft's only version stays pending until someone
    who may set its steps' models turns it on or restores it, and a proposal waits the same way."""
    found = c.execute(
        "SELECT status FROM automation_versions WHERE automation_id=? AND n=?", (row["id"], row["version"])
    ).fetchone()
    return bool(found) and found[0] == "active"


def _stamp_blocked(c: Any, auth: Any, who: Any, flow: Any, before: Any = None) -> Any:
    """The bot whose model a step of `flow` sets on its task, when `who` may not set that model
    (task_run_models.may_set: whoever may change the bot's model, and never a bot), else None. Only what a save adds
    or alters counts: a rename keeps the stamp it has. `before` is the approved flow whose stamps stand; None when
    nothing is approved, as for a draft, so every stamp counts."""
    AU = _AU()
    kept = AU._stamps(before) if before else cast("set[Any]", set())
    for _, bot, *_ in sorted(AU._stamps(flow) - kept, key=str):
        ident = AU.H.actor_id(bot or "")
        if not AU.task_run_models.may_set(c, auth, who, ident):
            return (AU.H.bot(c, ident) or cast("dict[Any, Any]", {})).get("slug") or ident  # the name the refusal shows
    return None


def _by_agent_ops(who: Any):
    """Whether Agent Ops makes this call: for a person or a bot it acts for (the dispatcher lends their identity, via
    `botops`), or with its own rights."""
    AU = _AU()
    return who.via == "botops" or who.actor == AU.AGENT_OPS


def _bot_draft(c: Any, who: Any, flow: Any):
    """A new automation saved off, with version 1 pending, for a person with the change rule to turn on: what Agent Ops
    makes for a bot that may not make it, and what a caller who may change the owner's automations makes when it sets a
    model its tasks run on that they may not set. Like a bot's other proposals it writes no audit row until then."""
    AU = _AU()
    aid = "auto_" + AU.H.new_id()
    row = AU._save(c, who.actor, aid, {**flow, "enabled": False}, None, audit=False)
    c.execute("UPDATE automation_versions SET status='pending' WHERE automation_id=? AND n=?", (aid, row["version"]))
    return {"id": aid, "pending": row["version"], "can_edit": False}


def _owner_known(c: Any, owner: Any):
    AU = _AU()
    kind, _, ident = owner.partition(":")
    if kind == "person":
        from . import views

        return AU.people.person(ident, cast(Any, views).roster(c)) is not None
    if kind == "bot":
        return AU.H.bot(c, ident) is not None
    from . import views

    return ident in (cast(Any, views).roster(c).get("org_groups") or cast("dict[Any, Any]", {}))


def _checked(
    c: Any,
    flow: Any,
    settings: Any = None,
    access: Any = True,
    saved: Any = None,
    aid: Any = None,
    wake_steps: Any = True,
):
    """The flow as saved: its shape, its owner and group on the team, and (with `access`) what it reads is its
    owner's: the inbox it hears and the Assistant it runs on. `saved` is the flow a change is made to: its steps' models
    are checked only where the change adds or alters them. `aid` is the automation it is saved as, and `wake_steps`
    False leaves a converted wake rule's step names unchecked (the redesign's own writes move rules as they were)."""
    AU = _AU()
    try:
        flow = AU.F.check(flow)
    except AU.F.Invalid as exc:
        raise AU.Problem("invalid", str(exc), 422) from exc
    flow = AU._bot_ids(c, flow)
    AU._chooser_fits(flow)
    if end := flow.get("ends_at"):
        if flow["builtin"] or flow.get("readonly") or flow.get("wakes"):
            raise AU.Problem("invalid", "ends_at: a built-in or What wakes automation has no end date", 422)
        if end != (saved or cast("dict[Any, Any]", {})).get("ends_at") and end <= AU.H.now():
            raise AU.Problem("invalid", "ends_at: is a time in the future", 422)
    if flow["trigger"]["type"] == "due":
        # Stored on the flow, so a later change to the company's zone does not move the routine.
        flow["trigger"] = {"open_days": AU.D.DEFAULT_OPEN_DAYS, "tz": AU.D.zone_of({}), **flow["trigger"]}
    if flow.get("wakes"):  # a converted "What wakes" automation: only edits its wake rules can carry out
        from .redesign_migration import check_wakes  # pyright: ignore[reportUnknownVariableType] - untyped module

        cast(Any, check_wakes)(flow, c if wake_steps else None, saved, aid)
    AU._checked_run_models(flow, AU._stamps(saved) if saved else frozenset(), providers.accepted(c))
    for ref in (flow["owner"], flow.get("group")):
        if ref and not AU._owner_known(c, ref):
            raise AU.Problem("invalid", f"{ref} is not on the team", 422)
    if access:
        trigger = flow["trigger"]
        if trigger["type"] == "message" and not AU.may_read_inbox(
            c, flow["owner"], trigger["inbox"], settings=settings
        ):
            raise AU.Problem(
                "forbidden",
                f"{flow['owner']} may not read {trigger['inbox']}: a message automation hears "
                "only its owner's own mail, Slack direct messages or a channel the owner reads",
                403,
            )
        sweep_steps = (flow.get("sweep") or cast("dict[Any, Any]", {})).get("steps")
        for person in (*AU._assistants(flow["steps"]), *AU._assistants(sweep_steps)):
            if flow["owner"] != "person:" + person:
                raise AU.Problem("forbidden", f"Only {person}'s own automation runs a turn on their Assistant", 403)
        assistant_bot = getattr(settings, "assistant_bot", None)
        for do, args in AU._actions(flow):
            if do == "notify_person" and not str(flow["owner"]).startswith("person:"):
                raise AU.Problem(
                    "forbidden",
                    "notify_person is for a person-owned automation only",
                    403,
                )
            bot = str((args or cast("dict[Any, Any]", {})).get("bot") or "")
            if (
                do in ("wake_bot", "note")
                and bot
                and "{{" not in bot
                and not AU.may_tell(c, flow["owner"], bot, assistant_bot)
            ):
                raise AU.Problem(
                    "forbidden",
                    f"{flow['owner']} may not {do.replace('_', ' ')} {bot}: an automation "
                    "tells only its owner's own bots, bots in a group its owner leads, or the owner's "
                    "own Assistant",
                    403,
                )
    return flow


BOT_ARGS = ("bot", "owner")  # action args that may name a bot (a person id or a template is kept as written)


def _bot_ids(c: Any, flow: Any):
    """The flow with every bot it names stored by id: its owner, a task_received trigger's `to`, bot_turn steps' bot,
    an llm step's `as` and the actions' bot/owner args. A person may write a bot's slug; a rename never breaks it."""
    AU = _AU()

    def bot_ref(value: Any, bare: Any = False) -> Any:
        text = str(value or "")
        if "{{" in text or not text:
            return value
        if text.startswith("bot:"):
            found = AU.H.resolve_bot(c, text)
            return "bot:" + found["id"] if found else value
        if bare:
            found = AU.H.resolve_bot(c, text)
            if found and not (found["id"] != text and AU.H.human(c, text)):
                return found["id"]
        return value

    def steps_of(steps: Any) -> Any:
        out: list[Any] = []
        for step in steps or cast("list[Any]", []):
            step = dict(step)
            if step.get("type") == "bot_turn" and step.get("bot"):
                bot = str(step["bot"])
                if not bot.startswith("assistant:"):
                    step["bot"] = bot_ref(bot) if bot.startswith("bot:") else bot_ref(bot, bare=True)
            if step.get("type") == "llm" and str(step.get("as") or "").startswith("bot:"):
                step["as"] = bot_ref(step["as"])
            if step.get("type") == "action":
                step["args"] = args_of(step.get("args"))
            if step.get("rules"):
                step["rules"] = [
                    {
                        **rule,
                        "then": [
                            {**a, "args": args_of(a.get("args"))} if a.get("args") else a
                            for a in rule.get("then") or cast("list[Any]", [])
                        ],
                    }
                    for rule in step["rules"]
                ]
            if step.get("paths"):
                step["paths"] = [{**path, "steps": steps_of(path.get("steps"))} for path in step["paths"]]
            if (step.get("otherwise") or cast("dict[Any, Any]", {})).get("steps"):
                step["otherwise"] = {**step["otherwise"], "steps": steps_of(step["otherwise"]["steps"])}
            out.append(step)
        return out

    def args_of(args: Any) -> Any:
        if not isinstance(args, dict):
            return args
        return {
            k: (bot_ref(v, bare=True) if k in AU.BOT_ARGS and isinstance(v, str) else v)
            for k, v in cast("dict[Any, Any]", args).items()
        }

    flow = {**flow, "owner": bot_ref(flow["owner"]), "steps": steps_of(flow.get("steps"))}
    if isinstance(flow.get("sweep"), dict):
        flow["sweep"] = {**flow["sweep"], "steps": steps_of(flow["sweep"].get("steps"))}
    if flow.get("destinations"):
        flow["destinations"] = [
            {
                **dest,
                "then": [
                    {**a, "args": args_of(a.get("args"))} if a.get("args") else a
                    for a in dest.get("then") or cast("list[Any]", [])
                ],
            }
            for dest in flow["destinations"]
        ]
    trigger = flow.get("trigger") or cast("dict[Any, Any]", {})
    if trigger.get("type") == "task_received" and isinstance(trigger.get("to"), str):
        to = trigger["to"]
        if to.startswith("bot:"):
            flow["trigger"] = {**trigger, "to": bot_ref(to)}
        elif ":" not in to and not AU.H.human(c, to) and AU.H.resolve_bot(c, to):
            flow["trigger"] = {**trigger, "to": "bot:" + AU.H.resolve_bot(c, to)["id"]}
    return flow


def _actions(flow: Any) -> Any:
    """(do, args) of every action the flow runs: its steps' (action steps and filter rules', nested paths included),
    its sweep's steps, and its destinations' chains."""
    AU = _AU()
    yield from AU._step_actions(flow.get("steps"))
    if isinstance(flow.get("sweep"), dict):
        yield from AU._step_actions(flow["sweep"].get("steps"))
    for dest in flow.get("destinations") or cast("list[Any]", []):
        for action in dest.get("then") or cast("list[Any]", []):
            yield action.get("do"), action.get("args") or cast("dict[Any, Any]", {})


def _step_actions(steps: Any) -> Any:
    AU = _AU()
    for step in steps or cast("list[Any]", []):
        if step.get("type") == "action":
            yield step.get("do"), step.get("args") or cast("dict[Any, Any]", {})
        for rule in step.get("rules") or cast("list[Any]", []):
            for action in rule.get("then") or cast("list[Any]", []):
                yield action.get("do"), action.get("args") or cast("dict[Any, Any]", {})
        for path in step.get("paths") or cast("list[Any]", []):
            yield from AU._step_actions(path.get("steps"))
        yield from AU._step_actions((step.get("otherwise") or cast("dict[Any, Any]", {})).get("steps"))


RUN_MODEL_KEYS = ("model", "effort", "harness", "compact_at")


def _run_model_steps(steps: Any) -> Any:
    """The bot_turn steps that stamp a model on the task they open (`model`, `effort`, `harness`, `compact_at`), nested
    steps included."""
    AU = _AU()
    for step in steps or cast("list[Any]", []):
        if step.get("type") == "bot_turn" and any(step.get(key) for key in AU.RUN_MODEL_KEYS):
            yield step
        for path in step.get("paths") or cast("list[Any]", []):
            yield from AU._run_model_steps(path.get("steps"))
        yield from AU._run_model_steps((step.get("otherwise") or cast("dict[Any, Any]", {})).get("steps"))


def _stamp(step: Any):
    """What one stamping step sets on its task: (step id, bot, model, effort, harness, compact_at)."""
    return (
        step.get("id"),
        step.get("bot"),
        step.get("model"),
        step.get("effort"),
        step.get("harness"),
        step.get("compact_at"),
    )


def _stamps(flow: Any):
    """What each stamping step sets on its task. A change to one is a change to the model its task runs on, so the
    rights are checked on the ones a save adds or alters."""
    AU = _AU()
    sweep_steps = (flow.get("sweep") or cast("dict[Any, Any]", {})).get("steps")
    return {AU._stamp(step) for step in (*AU._run_model_steps(flow.get("steps")), *AU._run_model_steps(sweep_steps))}


def _checked_run_models(flow: Any, kept: Any = frozenset(), models: Any = None):
    """Each step's model, effort and harness are checked the way a bot's task model is (task_models.choice_of): a model
    the catalog has and that is not retired, a harness that runs it, an effort it takes. An effort or harness needs a
    model to be picked for. A stamp the saved flow already has (`kept`) is not checked again: its model may have been
    retired or taken off the catalog since, and the routine still pauses, renames and saves its other changes."""
    AU = _AU()
    sweep_steps = (flow.get("sweep") or cast("dict[Any, Any]", {})).get("steps")
    for step in (*AU._run_model_steps(flow.get("steps")), *AU._run_model_steps(sweep_steps)):
        if AU._stamp(step) in kept:
            continue
        where = f"Step {step.get('id')}"
        if not step.get("model"):
            if step.get("effort") or step.get("harness"):
                raise AU.Problem("invalid", f"{where} needs a model to pick an effort or harness for it", 422)
            continue  # a window alone: its task keeps the bot's model
        try:
            AU.task_models.choice_of(step["model"], step.get("effort"), step.get("harness"), models=models)
        except AU.Problem as exc:
            raise AU.Problem("invalid", f"{where}: {exc.detail}", 422) from exc


def _finds(steps: Any):
    """Whether the steps hold a `find` anywhere."""
    AU = _AU()
    return any(
        step.get("type") == "find"
        or any(AU._finds(p.get("steps")) for p in step.get("paths") or cast("list[Any]", []))
        or AU._finds((step.get("otherwise") or cast("dict[Any, Any]", {})).get("steps"))
        for step in steps or cast("list[Any]", [])
    )


def may_tell(c: Any, owner: Any, bot: Any, assistant_bot: Any = None):
    """Whether an automation of `owner` may wake or leave a note for `bot`: a bot its owner's person operates (and the
    owner itself), a bot in a group the owner leads or one nested under it, or (a person's own) the Assistant."""
    AU = _AU()
    from . import automation_actions as AA

    bot = cast(Any, AA).R._slug(bot)
    bot = (AU.H.resolve_bot(c, bot) or cast("dict[Any, Any]", {})).get("id", bot)
    found = AU.H.bot(c, bot) if bot else None
    if not found:
        return False
    kind, _, ident = AU.F.owner_ref(owner).partition(":")
    if kind == "bot" and ident == bot:
        return True
    if bot == assistant_bot and kind == "person":
        return bool(AU.H.human(c, ident))
    person = AU.owner_person(c, owner)
    row = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()
    if person and row and row["owner_id"] == person:
        return True
    chart, key = AU.Chart(c), AU._key(AU.F.owner_ref(owner))
    led = [gid for gid in chart.groups if chart.lead(gid) == key]
    if not led:
        return False
    team = AU.people.team_of(bot, chart.employees, chart.roster)
    return any(team in AU.people.group_and_below(gid, chart.roster) for gid in led)


def _chooser_fits(flow: Any):
    """A choose step's turn runs as its owner: a person's flow on the person's own Assistant, a bot's flow as the bot
    (F.check refuses a group's flow). `flow` is as `_bot_ids` stored it, so both names are ids."""
    AU = _AU()
    kind, _, ident = str(flow["owner"]).partition(":")
    want = f"assistant:{ident}" if kind == "person" else f"bot:{ident}"
    sweep_steps = (flow.get("sweep") or cast("dict[Any, Any]", {})).get("steps")
    for step in (*AU.F.choosing(flow.get("steps")), *AU.F.choosing(sweep_steps)):
        if step["as"] != want:
            raise AU.Problem(
                "forbidden", f"{step['id']} runs its turn as {want}: a choose step's turn is its owner's own", 403
            )


def _assistants(steps: Any) -> Any:
    """The people whose Assistant an llm or bot_turn step names, nested paths included."""
    AU = _AU()
    for step in steps or cast("list[Any]", []):
        if step.get("type") == "llm" and str(step.get("as", "")).startswith("assistant:"):
            yield step["as"].partition(":")[2]
        if step.get("type") == "bot_turn" and str(step.get("bot", "")).startswith("assistant:"):
            yield step["bot"].partition(":")[2]
        for path in step.get("paths") or cast("list[Any]", []):
            yield from AU._assistants(path.get("steps"))
        yield from AU._assistants((step.get("otherwise") or cast("dict[Any, Any]", {})).get("steps"))


def owner_person(c: Any, owner: Any):
    """The person an owner stands for: a person, or a bot's operator. A group stands for no one."""
    AU = _AU()
    kind, _, ident = AU.F.owner_ref(owner).partition(":")
    if kind == "bot":
        row = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (ident,)).fetchone()
        ident = row["owner_id"] if row and row["owner_id"] else ""
    elif kind != "person":
        return None
    return ident if ident and AU.H.human(c, ident) else None


def owner_mailboxes(c: Any, owner: Any):
    """The mailboxes the owner holds a level on (backend/modules/channels/mail/mailbox_access.py): a person's, or a bot's own grants. A
    group owns none."""
    AU = _AU()
    from . import channel_hooks

    return [box["address"] for box in channel_hooks.mail().mailboxes_for(c, AU.F.owner_ref(owner))]


def _channel_readable(c: Any, owner: Any, name: Any, settings: Any):
    """A Slack channel on the team's list (Settings > Tools > Slack); a bot owner must also be one of its readers."""
    AU = _AU()
    from . import channel_hooks

    rows = channel_hooks.slack().listing(c)
    entry = next((r for r in rows if str(r.get("name") or "").lstrip("#").lower() == name), None)
    if not entry:
        return False
    kind, _, ident = AU.F.owner_ref(owner).partition(":")
    return kind != "bot" or ident in (entry.get("readers") or cast("list[Any]", []))


def may_read_inbox(c: Any, owner: Any, inbox: Any, *, sender: Any = None, settings: Any = None):
    """Whether an automation of `owner` may hear `inbox`: an email address the owner holds a level on
    (backend/modules/channels/mail/mailbox_access.py: a person's own mailbox, a shared inbox they hold, a grant; a bot only by its grant), `slack:dm` only the owner's own direct messages (`sender`, when a message
    is in hand), `slack:#<channel>` a channel the owner reads."""
    AU = _AU()
    inbox = str(inbox or "").strip().lower()
    if "@" in inbox:
        from . import channel_hooks

        return channel_hooks.mail().level(c, AU.F.owner_ref(owner), inbox) != "none"
    if inbox == "slack:dm":
        person = AU.owner_person(c, owner)
        return bool(person) and (sender is None or AU.F.owner_ref(sender) == "person:" + person)
    if inbox.startswith("slack:#"):
        return AU._channel_readable(c, owner, inbox[len("slack:#") :], settings)
    return False
