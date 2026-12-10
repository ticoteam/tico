# pyright: strict
"""Identity: who an actor is, whether they may write, and whom they may reach; and the registry sync.

`resolve_actor` and `_writer` check the writer; `_reach`, `held_for` and `task_taking_refusal` decide whether a
message or task may go to a bot that is held, planned, recruiting or onboarding. `sync_registry` writes the
employees and people from the registry files into the hub.

Split out of hubdb.py, which re-exports every name here, so `H.resolve_actor` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.resolve_actor` patches every caller.
"""

from typing import Any, cast

from . import hubdb_core
from .hubdb_core import TICO_ACTOR

_core: Any = hubdb_core  # its actor helpers are untyped: bound as Any, as strict modules read them
actor_id = _core.actor_id
actor_kind = _core.actor_kind
bot_actor = _core.bot_actor
human_actor = _core.human_actor
is_bot = _core.is_bot
is_human = _core.is_human


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "_actor_exists",
    "_writer",
    "_message_writer",
    "resolve_actor",
    "_template_owner",
    "HELD_STATES",
    "INACTIVE_STATES",
    "back_when",
    "target_inactive",
    "held_note",
    "held_for",
    "_reach",
    "task_taking_refusal",
    "_takes_tasks",
    "recruiting",
    "_recruiting",
    "_onboarding",
    "_learning",
    "_learner",
    "HEALTH_MONITOR",
    "_agent_ops_only",
    "default_human",
    "sync_registry",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


def _actor_exists(conn: Any, actor: Any):
    H = _H()
    kind = actor_kind(actor)
    if kind == TICO_ACTOR:
        return True
    if kind == "bot":
        return H.bot(conn, actor_id(actor)) is not None
    if kind == "human":
        return H.human(conn, actor_id(actor)) is not None
    if kind == "integration":
        from . import issue_sync

        return issue_sync.integration_exists(conn, actor)
    return False


def writer_refusal(
    conn: Any, actor: Any, task_id: Any = None, attempt_id: Any = None
) -> tuple[str, str, str | None] | None:
    """Check writer eligibility without recording a refusal or changing a hold."""
    H = _H()
    if not actor_kind(actor):
        return "identity", f"{actor!r} is not an actor", None
    if not H._actor_exists(conn, actor):
        return "identity", f"{actor} is not on the roster", None
    if not is_bot(actor):
        return None
    from . import task_quarantine

    Q: Any = task_quarantine
    attempt_id = H.RUN.get() or attempt_id
    slug = actor_id(actor)
    if cast("dict[str, Any]", H.bot(conn, slug) or {}).get("state") == "quarantined" and not Q.human_turn(
        conn, attempt_id, H.quarantine_hold(conn, slug)
    ):
        timing = H.quarantine_resumes(conn, slug)
        release = "a human clears it"
        if timing["auto"]:
            at = H.parse_ts(timing.get("resumes_at"))
            release = "it resumes " + (at.strftime("%Y-%m-%d %H:%M UTC") if at else "after its cooldown")
        return "quarantined", f"{H.actor_name(conn, actor)} is quarantined; {release}", None
    hold = Q.for_attempt(conn, {"id": attempt_id}) if attempt_id else None
    target_hold = None if hold else Q.for_task(conn, slug, task_id or H.REFUSAL_TASK.get())
    if hold or (target_hold and not Q.human_turn(conn, attempt_id, target_hold)):
        return (
            "quarantined",
            "This task or chat is held after repeated refusals; it resumes after "
            "its cooldown or when a person clears quarantine. Other tasks can continue",
            task_id,
        )
    return None


def _writer(conn: Any, actor: Any, task_id: Any = None, attempt_id: Any = None):
    """Rule 1: the actor must be someone hubdb knows, outside a bot quarantine or a held turn."""
    if refusal := writer_refusal(conn, actor, task_id, attempt_id):
        rule, detail, refused_task = refusal
        _H().refuse(conn, actor if actor_kind(actor) else str(actor), rule, detail, task=refused_task)
    return actor


def _message_writer(conn: Any, actor: Any, msg: Any, conv: Any):
    """A message's task reference cannot mask its thread's own task association."""
    H = _H()
    H._writer(conn, actor, task_id=cast("dict[str, Any]", conv or {}).get("task_id"))
    H._writer(conn, actor, task_id=H.message_task_id(msg, conv))


def resolve_actor(conn: object, value: object) -> "str | None":
    """`cmo`, `bot:cmo`, `ana`, `human:ana`, `keeper` -> the actor string, or None.

    A bare name no bot or person answers to is the one live bot built from that template (`growth-manager`), if there is
    exactly one and no open seat is set up from that template (`_template_owner`).

    None is what rule 2 refuses on: an address that is not a bot, a human or Tico.
    """
    H = _H()
    raw = str(value or "").strip()
    if not raw:
        return None
    if actor_kind(raw) == "bot":
        # `bot:<id>` or `bot:<slug>`: the same bot either way (resolve_bot takes both)
        found = H.resolve_bot(conn, actor_id(raw))
        return bot_actor(found["id"]) if found else None
    if actor_kind(raw):
        return raw if H._actor_exists(conn, raw) else None
    found = H.resolve_bot(conn, raw)
    if found:
        return bot_actor(found["id"])
    if H.human(conn, raw):
        return human_actor(raw)
    return H._template_owner(conn, raw)


def _template_owner(conn: Any, name: Any):
    """The one live bot built from the template `name` (a template's own `--owner growth-manager`), as its actor.
    None when no live bot is, or two are: an ambiguous name is still refused. An archived bot is not live. An open seat
    set up from the template (lifecycle.py: its `template`, closed once a bot fills it) is one more claim on the name."""
    H = _H()
    if not H._has_table(conn, "bot_settings"):
        return None
    found = H._rows(
        conn.execute(
            "SELECT s.bot_id FROM bot_settings s JOIN bots b ON b.id=s.bot_id "
            "WHERE s.template=? AND b.state!='archived' LIMIT 2",
            (name,),
        )
    )
    if (
        H._has_table(conn, "seats")
        and conn.execute("SELECT 1 FROM seats WHERE template=? AND closed_at IS NULL LIMIT 1", (name,)).fetchone()
    ):
        return None
    return bot_actor(found[0]["bot_id"]) if len(found) == 1 else None


HELD_STATES = ("quarantined", "paused")


# A bot that exists but is not running. A write refused only for that says nothing about the sender.
INACTIVE_STATES = HELD_STATES + ("planned",)


def back_when(conn: Any, slug: Any, state: Any):
    """When a held or planned bot runs again, in words the sender can act on."""
    H = _H()
    if state == "planned":
        from .setup_live import being_set_up

        return "is still being set up" if being_set_up(conn, slug) else "has not started yet"
    resumes = H.quarantine_resumes(conn, slug)["resumes_at"] if state == "quarantined" else None
    if resumes:
        return f"is quarantined until about {resumes[11:16]} UTC, when it resumes by itself"
    return f"is {state} until a person resumes it"


def target_inactive(conn: Any, slug: Any, state: Any, sender: Any = None):
    """The refusal text for a write to a bot that is not running: when it is back, so the sender waits instead of
    retrying. A bot sender is also told how little it counts against it; a person is never reviewed for a refusal, so
    a person reads only when the bot is back."""
    H = _H()
    back = f"{H.actor_name(conn, bot_actor(slug))} {H.back_when(conn, slug, state)}."
    if sender is not None and not is_bot(sender):
        return f"{back} Send it again once it is back"
    return (
        f"{back} This refusal is not a repeat and opens no review of you; "
        "only the day's limit of 30 refusals counts it. Send it again once it is back"
    )


def held_note(conn: Any, target: Any, message: Any = None):
    """What the sender of a kept message reads when its bot is paused or quarantined; else None."""
    H = _H()
    if not is_bot(target):
        return None
    slug = actor_id(target)
    state = cast("dict[str, Any]", H.bot(conn, slug) or {}).get("state")
    if state not in H.HELD_STATES:
        return None
    if state == "quarantined" and H.typed_by_person(message):
        from . import holds

        if H.quarantine_hold(conn, slug) and not holds.get(conn, holds.PAUSED, "bot", slug):
            return None
    return f"{H.actor_name(conn, target)} {H.back_when(conn, slug, state)}. Your message is kept for when it is back; no need to resend it."


def held_for(conn: Any, actor: Any, target: Any):
    """Whether a note `actor` leaves a paused or quarantined bot is kept for when it is back, rather than refused
    (rule 2; messages and task comments are always kept, see say): a person's, or, to a quarantined bot, its own manager bot's (bot_config.reports_to, else its declared
    reports_to, as auth.bot_contact reads it), so it can say why it stopped. A paused bot stays a person's."""
    H = _H()
    if is_human(actor):
        return True
    target = H.resolve_actor(conn, target)
    if not (is_bot(actor) and is_bot(target)) or not H._has_table(conn, "bot_config"):
        return False
    if cast("dict[str, Any]", H.bot(conn, actor_id(target)) or {}).get("state") != "quarantined":
        return False
    row: dict[str, Any] = (
        H._one(
            conn,
            f"SELECT bc.reports_to,{H.BS.CONFIG} AS config FROM bot_config bc {H.BS.JOIN} WHERE bc.bot=?",
            (actor_id(target),),
        )
        or {}
    )
    boss = str(
        row.get("reports_to") or cast("dict[str, Any]", H._json(row.get("config"), {}) or {}).get("reports_to") or ""
    )
    return bool(boss) and not boss.startswith("human:") and actor_id(boss) == actor_id(actor)


def _reach(conn: Any, actor: Any, target: Any, allow_planned: Any = False, allow_held: Any = False):
    """Rule 2: an active bot, or any human on the roster. Anything else is out of reach.

    `allow_planned` is onboarding's one exception: a bot that has been defined but has not
    started yet may still be handed the task that brings it up, so the backlog is waiting
    when its machine comes online. Nothing runs until the bot is active either way.

    A bot that exists but is paused, quarantined or planned is refused as `target_inactive`, not
    `reach`: the sender broke no rule, so rule 8 does not count it as a repeat (_escalate).
    """
    H = _H()
    if str(target).startswith("seat:") and H._has_table(conn, "seats"):
        H._recruiting(conn, actor, target)
    resolved = H.resolve_actor(conn, target)
    if not resolved:
        H.refuse(
            conn, actor, "reach", f"{target} is not a bot or a person on the roster", H.classify(str(target), conn=conn)
        )
    if is_bot(resolved):
        slug = actor_id(resolved)
        state = cast("dict[str, Any]", H.bot(conn, slug) or {}).get("state")
        if (
            state != "active"
            and not (allow_planned and state == "planned")
            and not (allow_held and state in H.HELD_STATES)
        ):
            if state in H.INACTIVE_STATES:
                H.refuse(conn, actor, "target_inactive", H.target_inactive(conn, slug, state, actor))
            H.refuse(conn, actor, "reach", f"{H.actor_name(conn, resolved)} is {state}, not active")
    return resolved


def task_taking_refusal(
    conn: Any,
    actor: Any,
    target: Any,
    title: Any = None,
    parent: Any = None,
    routine: Any = False,
    *,
    labels: Any = None,
    task: Any = None,
):
    """A bot a person syncs in from another platform reads only its chat with them, so a task for it would
    sit open with nobody to work it: it is refused with what to do instead. So is a task its profile says it does
    not take (backend/profiles.py): none for a Responder, only review and QA requests for a Reviewer, and the
    selected task types for a Custom profile. Returns (rule, why) or None without recording a refusal, so automatic
    assignment can skip an ineligible bot. `title`, `parent` and `labels` say what is being filed, `task` which
    existing task is being given; `routine` is a routine's own run."""
    H = _H()
    if not is_bot(target) or not H._has_table(conn, "bot_config"):
        return
    from .harnesses import SYNCED_HARNESSES, resolve_harness  # pyright: ignore[reportUnknownVariableType]

    row = H._one(
        conn,
        f"SELECT b.display_name,{H.BS.CONFIG} AS config FROM bots b JOIN bot_config bc ON bc.bot=b.id {H.BS.JOIN} "
        "WHERE b.id=?",
        (actor_id(target),),
    )
    if row and cast(Any, resolve_harness)(H._json(row["config"], {}) or {}) in SYNCED_HARNESSES:
        name = row["display_name"] or actor_id(target)
        return (
            "external-bot",
            f"{name} works on another platform and only syncs its chat here, so it "
            "never sees tasks. Write to it in its chat, or give this task to a bot that runs in Tico.",
        )
    if row:
        from . import profiles

        return cast(Any, profiles).refusal(
            conn,
            row["display_name"] or actor_id(target),
            H._json(row["config"], {}) or {},
            actor,
            title,
            parent,
            routine,
            owner=target,
            labels=labels,
            task=task,
        )


def _takes_tasks(
    conn: Any,
    actor: Any,
    target: Any,
    title: Any = None,
    parent: Any = None,
    routine: Any = False,
    *,
    labels: Any = None,
    task: Any = None,
):
    H = _H()
    if found := H.task_taking_refusal(conn, actor, target, title, parent, routine, labels=labels, task=task):
        H.refuse(conn, actor, *found)


def recruiting(conn: Any, target: Any):
    """Why a Recruiting seat (backend/lifecycle.py) takes no work, when `target` is one; else None. It holds no
    work, which stays with the manager it reports to."""
    H = _H()
    if not str(target or "").startswith("seat:") or not H._has_table(conn, "seats"):
        return None
    seat = H._one(conn, "SELECT title,reports_to FROM seats WHERE id=? AND closed_at IS NULL", (str(target)[5:],))
    if not seat:
        return None
    reports = str(seat["reports_to"] or "")
    manager = (
        cast("dict[str, Any]", H.human(conn, reports[6:]) or {}).get("name") or reports[6:]
        if reports.startswith("human:")
        else cast("dict[str, Any]", H.bot(conn, reports) or {}).get("display_name") or reports
    )
    return f"{seat['title']} is still being recruited, so it can't take work yet" + (
        f". Give it to {manager}, who it reports to." if manager else "."
    )


def _recruiting(conn: Any, actor: Any, target: Any):
    """The sender broke nothing, so a seat's refusal is `target_inactive`."""
    H = _H()
    if why := H.recruiting(conn, target):
        H.refuse(conn, actor, "target_inactive", why)


def _onboarding(conn: Any, slug: Any):
    """Whether this bot is onboarding (backend/lifecycle.py); False on a database with no setup state at all."""
    H = _H()
    if not H._has_table(conn, "bot_config") or "onboarding_state" not in {
        r[1] for r in conn.execute("PRAGMA table_info(bot_config)")
    }:
        return False
    from .statuses import PARKED

    row = H._one(conn, "SELECT onboarding_state FROM bot_config WHERE bot=?", (slug,))
    return bool(row) and row["onboarding_state"] in PARKED


def _learning(conn: Any, actor: Any, target: Any):
    """An onboarding bot learns and takes no task until a person above it marks onboarding complete
    (backend/lifecycle.py). The sender broke nothing, so it is refused as `target_inactive`, like a paused bot."""
    H = _H()
    if is_bot(target) and H._onboarding(conn, actor_id(target)):
        name = cast("dict[str, Any]", H.bot(conn, actor_id(target)) or {}).get("display_name") or actor_id(target)
        H.refuse(
            conn,
            actor,
            "target_inactive",
            f"{name} is still onboarding, so it can't take tasks yet. Someone above "
            "it on the org chart marks onboarding complete when it is ready.",
        )


def _learner(conn: Any, actor: Any):
    """An onboarding bot files no task of its own while it learns: it asks in chat instead."""
    H = _H()
    if is_bot(actor) and H._onboarding(conn, actor_id(actor)):
        H.refuse(
            conn,
            actor,
            "onboarding",
            "You are still onboarding, so you can't create or hand out tasks yet. Ask "
            "your manager in chat; a person above you marks onboarding complete when you are ready.",
        )


# The retired Health Monitor's slug (a migration archived it). Its id is its slug, so its actor is bot:health-monitor.
HEALTH_MONITOR = "health-monitor"


def _agent_ops_only(conn: Any, actor: Any, target: Any):
    """The Health Monitor gives its fixes to Agent Ops and never a person a task or a message nobody asked for
    (docs/health-monitor.md): Agent Ops decides who to ask."""
    H = _H()
    if actor != bot_actor(H.HEALTH_MONITOR) or not is_human(target or ""):
        return
    H.refuse(
        conn,
        actor,
        "agent-ops-only",
        "The Health Monitor gives its fixes to Agent Ops, not to a person: file it with "
        "`tico task create --owner botops` (or hand a task to it with `tico task update <id> --owner botops`), and "
        "Agent Ops decides who to ask",
    )


def default_human(conn: Any):
    """Who an unaddressed human item goes to: the roster's `default_user`, else its first
    person. The environment configures this in registry/people.yaml, never here."""
    H = _H()
    if H._one(conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_metadata'"):
        row = H._one(conn, "SELECT value FROM registry_metadata WHERE key='people'")
        pid = str(cast("dict[str, Any]", H._json(row["value"], {}) if row else {}).get("default_user") or "")
        if pid and H.human(conn, pid):
            return pid
    row = H._one(conn, "SELECT id FROM humans ORDER BY rowid LIMIT 1")
    return row["id"] if row else ""


def sync_registry(conn: Any, employees: Any, people: Any):
    """Bring `bots` and `humans` up to date with the registry. Nothing is ever deleted.

    `employees` is `{slug: entry}` as the registry merge returns it (defaults
    merged); `people` is `registry/people.yaml`
    as a parsed document, or the list of person rows inside it.
    """
    H = _H()
    ts = H.now()
    for slug, e in cast("dict[str, Any]", employees or {}).items():
        e = cast("dict[str, Any]", e or {})
        state = str(e.get("status") or "active").strip() or "active"
        if state not in H.BOT_STATES:
            state = "active"
        # The runtime, model and host are the entry's own, in bot_config (the seed writes the whole entry there).
        row = {
            "slug": str(
                e.get("slug") or slug
            ),  # a registry name is the bot's id, and its slug unless `slug` says otherwise
            "display_name": str(e.get("display_name") or slug),
            "effort": str(e.get("reasoning_effort") or e.get("effort") or ""),
            "state": state,
            "created_at": ts,
        }
        have = H.resolve_bot(conn, slug)
        if have is None:
            # a registry bot's id is its slug: its actor string is the one the code already builds from it
            row["id"] = slug
            conn.execute(
                "INSERT INTO bots (id, slug, display_name, effort, state, created_at) "
                "VALUES (:id, :slug, :display_name, :effort, :state, :created_at)",
                row,
            )
        else:
            # never lower a state a human set
            row["id"] = have["id"]
            row["state"] = "quarantined" if have.get("state") == "quarantined" else state
            conn.execute("UPDATE bots SET display_name=:display_name, effort=:effort, state=:state WHERE id=:id", row)
    doc: dict[str, Any] = cast("dict[str, Any]", people) if isinstance(people, dict) else {"people": people or []}
    for p in cast("list[Any]", doc.get("people") or []):
        p = cast("dict[str, Any]", p if isinstance(p, dict) else {})
        pid = str(p.get("id") or str(p.get("email") or "").split("@")[0]).strip()
        if not pid:
            continue
        teams = sorted(
            {t for t in [str(p.get("team") or "").strip(), *cast("list[Any]", p.get("primary_for") or [])] if t}
        )
        row = {
            "id": pid,
            "name": str(p.get("name") or pid.title()),
            "email": str(p.get("email") or "").lower(),
            "slack_id": str(p.get("slack_id") or "").strip() or None,
            "teams": H._dump(teams),
        }
        if H.human(conn, pid) is None:
            conn.execute(
                "INSERT INTO humans (id, name, email, slack_id, teams) VALUES (:id, :name, :email, :slack_id, :teams)",
                row,
            )
        else:
            conn.execute(
                "UPDATE humans SET name=:name, email=:email, "
                "slack_id=COALESCE(:slack_id, slack_id), teams=:teams "
                "WHERE id=:id",
                row,
            )
    H.event(
        conn,
        TICO_ACTOR,
        "registry.sync",
        "",
        {"bots": len(cast("dict[str, Any]", employees or {})), "humans": len(doc.get("people") or [])},
    )
    return {"bots": H.bots(conn), "humans": H.humans(conn)}
