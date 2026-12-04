"""Routines are automations (backend/automations.py). What is left here:

- `create`, `row`, `update` and `remove` for the routines Tico seeds (a template's first routines, the Librarian's
  market routines, the Strategy Owner's passes): each is an automation whose flow names the routine as its source
  (`{"kind": "routine", "id": "<bot>:<key>"}`), made, read, switched and deleted as that automation. `had` says whether
  a bot ever had a keyed routine, so a seed never brings back one a person deleted.
- `no_input`: why a built-in routine's occurrence has nothing to work on; the routine's automation skips it.
- The message bots' mailboxes (`message_bot_mailboxes` and friends), which mail and the converter read."""

import json
import re

from clients.manifest import tools_of
from clients.routines import DEFAULT_ZONE, validate_schedules
from . import area_hooks
from . import people as P
from .store import H, Problem
from . import bot_settings as BS

DEFAULT_TEXT = "Run this scheduled routine."
OPEN_TASKS_TEXT = (
    "Daily open-tasks check. List the tasks you own that are still open (`tico task list`). "
    "Move the top one forward: finish it, take its next step, or say in one line with "
    "`tico task update <id> --note` what it is waiting on. If a person asked for something that "
    "is not a task yet, file it now. Nothing open: finish this task with one line."
)


def validate(fields):
    """One routine's fields, checked the way a manifest entry is (clients/routines.py)."""
    entry = {
        "title": fields.get("title"),
        "cron": fields.get("cron") or "",
        "on": fields.get("on") or "",
        "timezone": fields.get("timezone") or DEFAULT_ZONE,
        "instructions": fields.get("text") or "",
    }
    return validate_schedules([entry])[0]


def require_trigger(c, event):
    """A routine may listen for a webhook only while its trigger exists (backend/triggers.py)."""
    from . import triggers

    if event and event.startswith(triggers.EVENT) and not triggers.exists(c, event):
        raise ValueError(f"No trigger {event[len(triggers.EVENT) :]}; add it in Automations › Incoming webhooks first")


ROUTINE = "json_extract(flow, '$.source.kind')='routine' AND json_extract(flow, '$.source.id')=?"


def automation_of(c, sid):
    """The automation routine `sid` is, deleted or not, or None: the one whose flow names the routine as its source
    (made by `create`, or moved there by the cutover), else the one the cutover's record names."""
    found = c.execute(
        f"SELECT * FROM automations WHERE {ROUTINE} ORDER BY deleted_at IS NOT NULL, created_at DESC LIMIT 1", (sid,)
    ).fetchone()
    return (
        found
        or c.execute(
            "SELECT a.* FROM redesign_migrated m JOIN automations a ON a.id=m.automation WHERE m.kind='routine' AND m.id=?",
            (sid,),
        ).fetchone()
    )


def had(c, bot, key):
    """Whether `bot` has ever had the routine `key`: as an automation (on, off, changed or deleted), as a routine the
    cutover took or kept back, or as a routine row an upgraded install still has (deleted ones included)."""
    sid = f"{bot}:{key}"
    return bool(
        c.execute(f"SELECT 1 FROM automations WHERE {ROUTINE} LIMIT 1", (sid,)).fetchone()
        or c.execute("SELECT 1 FROM redesign_migrated WHERE kind='routine' AND id=?", (sid,)).fetchone()
        or c.execute("SELECT 1 FROM schedules WHERE bot=? AND routine_key=?", (bot, key)).fetchone()
    )


def _view(sid, auto):
    """A routine as its readers see it: its automation's name, trigger, words and switch, under the routine's id."""
    flow = json.loads(auto["flow"])
    trigger = flow.get("trigger") or {}
    on = {"event": trigger.get("name"), "webhook": "webhook." + str(trigger.get("id") or "")}.get(trigger.get("type"))
    turn = next((s for s in flow.get("steps") or [] if s.get("type") == "bot_turn"), {})
    owner = auto["owner_id"] or ""
    return {
        "id": sid,
        "automation": auto["id"],
        "bot": owner[4:] if owner.startswith("bot:") else sid.split(":", 1)[0],
        "title": auto["name"],
        "name": auto["name"],
        "cron": trigger.get("cron") or "",
        "on": on or "",
        "event_name": on or None,
        "timezone": trigger.get("tz") or DEFAULT_ZONE,
        "playbook": turn.get("prompt") or "",
        "enabled": int(auto["enabled"]),
        "deleted_at": auto["deleted_at"],
        "next_due_at": auto["next_due_at"],
        "created_at": auto["created_at"],
        "updated_at": auto["updated_at"],
    }


def row(c, sid):
    """One routine, read as its automation (deleted with it), or None when it has none (one the cutover kept back:
    nothing runs it)."""
    auto = automation_of(c, sid)
    return _view(sid, auto) if auto else None


def _trigger(entry):
    """A routine's trigger as an automation's: its webhook, its event, or its time."""
    on = entry["on"] or ""
    if on.startswith("webhook."):
        return {"type": "webhook", "id": on[len("webhook.") :]}
    if on:
        return {"type": "event", "name": on}
    return {"type": "schedule", "cron": entry["cron"], "tz": entry["timezone"]}


def _switch(c, actor, auto, enabled, via):
    from . import automations

    before = automations.flow_of(auto)
    automations._save(c, actor, auto["id"], {**before, "enabled": bool(enabled)}, before, via=via)


def create(c, actor, bot, fields, *, key=None, at=None):
    """A new routine for `bot`: an automation of its own, one turn of the bot on the routine's time, event or webhook,
    whose flow names the routine as its source. With `key`, a routine the bot has ever had under that key is never made
    again, so one a person deleted or changed stays so: its `row` is returned. `at` (a demo build's clock) is the time
    its first run is due after. As the cutover moved them (backend/redesign_migration.py `_routines`): a message bot's
    routine starts off (the bot retires with its inbox), text past an automation's limit is cut to fit and starts off
    for its owner to finish, and the Librarian's briefing becomes the hub's Market briefing built-in, so the two never
    both run."""
    bot = (H.resolve_bot(c, bot) or {}).get("id", H.actor_id(bot))  # a routine names its bot by id
    entry = validate(fields)
    from . import automation_flow as F, automations, person_only

    # more runs cost more: the owner's
    person_only.gate(c, actor, "cost", f"add a routine for {bot}: {entry['title']}")
    require_trigger(c, entry["on"])
    H._takes_tasks(c, actor, "bot:" + bot, routine=True)  # every run of a routine is a task
    sid = bot + ":" + (key or H.new_id()[:12])
    if key is not None and had(c, bot, key):
        return row(c, sid)
    text = entry["instructions"] or DEFAULT_TEXT
    inbox_bots = {
        p["inbox_bot"] for p in (_roster(c).get("people") or []) if p.get("inbox_bot") and not p.get("hidden")
    }
    enabled = bool(fields.get("enabled", True)) and bot not in inbox_bots
    if len(text) > F.MAX_PROMPT:
        text, enabled = text[: F.MAX_PROMPT], False
    trigger = _trigger(entry)
    source = {"kind": "routine", "id": sid}
    briefing = {"bot": bot, "title": entry["title"], "routine_key": key, "event_name": entry["on"] or None}
    if trigger["type"] == "schedule" and automations.is_briefing_routine(briefing):
        aid = "auto_builtin_" + automations.BRIEFING_KEY
        found = c.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
        if found and found["deleted_at"]:
            c.execute("UPDATE automations SET deleted_at=NULL WHERE id=?", (aid,))
        flow = {
            **automations.briefing_flow(trigger["cron"], trigger["tz"], text),
            "builtin": True,
            "enabled": enabled,
            "source": source,
        }
        before = automations.flow_of(found) if found else None
    else:
        aid, before = "auto_" + H.new_id(), None
        flow = {
            "name": entry["title"][:120],
            "owner": "bot:" + bot,
            "enabled": enabled,
            "trigger": trigger,
            "steps": [{"id": "turn", "type": "bot_turn", "bot": "bot:" + bot, "prompt": text}],
            "source": source,
        }
    automations._save(c, actor, aid, automations._checked(c, flow, wake_steps=False), before, via="routine")
    if at is not None and trigger["type"] == "schedule":
        due = automations._iso(automations._due(trigger, at))
        c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (due, aid))
    H.event(c, actor, "routine.created", sid, {"bot": bot, "cron": entry["cron"], "on": entry["on"], "automation": aid})
    return row(c, sid)


def update(c, actor, sid, changes):
    """Turn a routine on or off (`changes["enabled"]`): its automation's switch. Its words and time are edited as the
    automation's."""
    auto = automation_of(c, sid)
    if not auto or auto["deleted_at"]:
        raise Problem("not_found", "Routine not found", 404)
    if changes.get("enabled") is not None and bool(changes["enabled"]) != bool(auto["enabled"]):
        if changes["enabled"]:
            from . import person_only

            person_only.gate(c, actor, "cost", f"start the automation \"{auto['name']}\"")
        _switch(c, actor, auto, changes["enabled"], via="routine")  # its `routine.updated` event comes with it
    return row(c, sid)


def remove(c, actor, sid):
    """Delete a routine: its automation. Its history stays."""
    auto = automation_of(c, sid)
    if not auto:
        return None
    if not auto["deleted_at"]:
        from . import automations

        automations.remove(c, actor, dict(auto), via="routine")
        c.execute("UPDATE automations SET next_due_at=NULL WHERE id=?", (auto["id"],))
        H.event(c, actor, "routine.deleted", sid, {"bot": _view(sid, auto)["bot"], "automation": auto["id"]})
    return row(c, sid)


def seeded(c, bot, entry):
    """Where one routine of the bot's template (`entry`, as clients/routines.py validates it) is now: (its routine id or
    None, its row as `row` reads it), or None when the bot does not have it. A built-in's or a starter's was made here
    (`create`); a bot `tico bot create` built got it straight as an automation owned by the bot, with the routine's
    title and time, made by Agent Ops."""
    if had(c, bot, entry["id"]):
        sid = f"{bot}:{entry['id']}"
        found = row(c, sid)
        return (sid, found) if found and not found["deleted_at"] else None
    from . import automations

    want = _trigger(entry)
    want = (want["type"], want.get("cron") or want.get("name") or want.get("id") or "")
    for auto in c.execute(
        "SELECT * FROM automations WHERE owner_id=? AND name=? AND deleted_at IS NULL AND builtin=0 ORDER BY created_at",
        ("bot:" + bot, entry["title"][:120]),
    ).fetchall():
        trigger = automations.flow_of(auto)["trigger"]
        value = trigger.get({"schedule": "cron", "event": "name", "webhook": "id"}.get(trigger["type"], "")) or ""
        made = c.execute(
            "SELECT 1 FROM audit_log WHERE object=? AND before IS NULL AND (via='botops' OR actor=?)",
            ("automation:" + auto["id"], automations.AGENT_OPS),
        ).fetchone()
        if (trigger["type"], value) == want and made:
            return None, {**dict(auto), "automation": auto["id"]}
    return None


def untouched(c, sid, found):
    """Whether nobody has changed a seeded routine since it was made: never switched on or off, never edited, not a
    draft waiting for a person's OK. Every change to an automation is on its audit trail (backend/audit_log.py) and every
    change to a routine before the cutover moved it is a `routine.updated` event, so one of either means a person (or
    Agent Ops or a bot for one) decided about it, and that decision stands."""
    if sid and c.execute("SELECT 1 FROM events WHERE action='routine.updated' AND target=? LIMIT 1", (sid,)).fetchone():
        return False
    aid = found["automation"]
    version = c.execute(
        "SELECT v.status FROM automations a JOIN automation_versions v ON v.automation_id=a.id AND v.n=a.version "
        "WHERE a.id=?",
        (aid,),
    ).fetchone()
    if not version or version["status"] != "active":
        return False
    return not c.execute(
        "SELECT 1 FROM audit_log WHERE object=? AND before IS NOT NULL LIMIT 1", ("automation:" + aid,)
    ).fetchone()


def switch_on(c, actor, found):
    """Turn a seeded routine (`found`, as `seeded` returns it) on, as `actor`: its automation's switch."""
    from . import automations, person_only

    auto = automations._row(c, found["automation"])
    if not auto:
        return
    person_only.gate(c, actor, "cost", f"start the automation \"{auto['name']}\"")
    _switch(c, actor, auto, True, via="setup")


SHOWN = 20  # a bot's routines in its answers: a template has a few; a bot with more is told to list them


def of_bot(c, bot):
    """The bot's routines as its own answers show them (go-live, `tico bot show`): every automation it owns that is not
    deleted, with its name and whether it is on now, the first SHOWN of them."""
    return [
        {"id": r["id"], "name": r["name"], "on": bool(r["enabled"])}
        for r in c.execute(
            "SELECT id, name, enabled FROM automations WHERE owner_id=? AND deleted_at IS NULL ORDER BY created_at, id "
            "LIMIT ?",
            ("bot:" + bot, SHOWN),
        )
    ]


def no_input(c, settings, schedule, local):
    """Why a built-in routine's run would have nothing to work on, or None: such a run is skipped rather than
    opening a task its bot can only close."""
    return area_hooks.market().routine_skip(c, settings, schedule, local)  # Market's daily curate, as shipped


def _roster(c):
    from . import read_cache

    found = read_cache.metadata(c, "people")  # once a snapshot: a page asks it for every bot
    if found:
        return P.load(json.loads(found[0]))
    return P.load({"people": H.humans(c)})


MAILBOX = re.compile(r"^[^\s@{}<>]+@[^\s@{}<>]+\.[^\s@{}<>]+$")


def declared_mailbox(config):
    """The address a bot declares: the identity of its `gmail` tool in bot.yaml (Agent Ops fills it from the
    `Mailbox:` line in the instructions). Empty when there is none, or when `{{mailbox}}` was never filled."""
    for entry in tools_of(config) or []:
        if isinstance(entry, dict) and str(entry.get("service", "")).lower() == "gmail":
            addr = str(entry.get("identity") or "").strip().lower()
            if MAILBOX.fullmatch(addr):
                return addr
    return ""


def message_bot_mailbox(c, person, bot):
    """The address `bot` reads for `person` as their message bot: the mailbox it declares, else their email. Core's
    own reader (backend/leaving.py), so Core never imports the Mail modules for it; mailbox_access uses it too."""
    found = BS.one(c, bot)
    try:
        config = json.loads(found["config"] or "{}") if found else {}
    except ValueError:
        config = {}
    return declared_mailbox(config) or str((person or {}).get("email") or "").strip().lower()


def set_declared_mailbox(c, bot, address):
    """Record the address `bot` reads, as the identity of its `gmail` tool in the bot's stored config (the owner's
    word, not the bot's repository: a bot cannot widen what its runs may open). Other tools are kept."""
    address = str(address or "").strip().lower()
    if not MAILBOX.fullmatch(address):
        raise Problem("mailbox", "That is not an email address", 422)
    found = BS.one(c, bot)
    if not found:
        raise Problem("not_found", "Bot not found", 404)
    config = json.loads(found["config"] or "{}")
    tools = [dict(t) if isinstance(t, dict) else t for t in (config.get("tools") or config.get("access") or [])]
    gmail = next((t for t in tools if isinstance(t, dict) and str(t.get("service", "")).lower() == "gmail"), None)
    if gmail is None:
        tools.append({"service": "gmail", "identity": address, "can": ["read", "draft"]})
    else:
        gmail["identity"] = address
    config.pop("access", None)
    config["tools"] = tools
    BS.write(c, bot, config)
    c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))


def message_bot_mailboxes(c, roster=None):
    """The mailboxes the message bots manage, one per person who has an `inbox_bot`:
    [{"address", "person_id", "bot", "declared"}]. The address is the bot's declared mailbox, and the
    person's own email only when the bot declares none. People who left (hidden) and archived bots are
    skipped, and so is a mailbox that two bots share (listed once)."""
    roster = roster if roster is not None else _roster(c)
    people = [p for p in (roster or {}).get("people") or [] if p.get("inbox_bot") and not p.get("hidden")]
    # The bots and their declarations are read together, a fixed number of statements however long the roster is.
    named = sorted({p["inbox_bot"] for p in people})
    states, configs = {}, {}
    for start in range(0, len(named), 500):
        part = named[start : start + 500]
        ids = sorted({H.actor_id(bot) for bot in part})
        marks = ",".join("?" * len(ids))
        states.update((r["id"], r["state"]) for r in c.execute(f"SELECT id,state FROM bots WHERE id IN ({marks})", ids))
        marks = ",".join("?" * len(part))
        configs.update(
            (r["bot"], r["config"])
            for r in c.execute(
                f"SELECT bc.bot AS bot, {BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bc.bot IN ({marks})",
                part,
            )
        )
    out, seen = [], set()
    for person in people:
        bot = person["inbox_bot"]
        state = states.get(H.actor_id(bot))
        if state is None or state == "archived":
            continue
        try:
            config = json.loads(configs.get(bot) or "{}")
        except ValueError:
            config = {}
        declared = declared_mailbox(config)
        address = declared or str(person.get("email") or "").strip().lower()
        if not MAILBOX.fullmatch(address) or address in seen:
            continue
        seen.add(address)
        out.append({"address": address, "person_id": person["id"], "bot": bot, "declared": bool(declared)})
    return out


def mailbox_of(person, boxes):
    """The address that stands for this person: their message bot's mailbox, else their own email."""
    found = next((b["address"] for b in boxes if b["person_id"] == person.get("id")), "")
    return found or str(person.get("email") or "").strip().lower()


def person_for_mailbox(address, boxes, roster):
    """The roster person a mailbox belongs to: by a bot's declared mailbox first, then by email."""
    wanted = str(address or "").strip().lower()
    found = next((b for b in boxes if b["address"] == wanted), None)
    return (P.person(found["person_id"], roster) if found else None) or P.person_by_email(wanted, roster)


def token_mailboxes(c, bot, roster=None):
    """The mailboxes a bot's turn may ask its runner for a token for: every mailbox it holds a level on
    (backend/modules/channels/mail/mailbox_access.py), a person's message bot included only through its grant. `roster` is unused (kept
    for callers that pass it)."""
    from . import channel_hooks

    return [box["address"] for box in channel_hooks.mail().mailboxes_for(c, "bot:" + str(bot))]


def inbox_of(c, bot):
    """The mailboxes a bot works on, as {"mailboxes": [address]}: the ones it holds a level on."""
    return {"mailboxes": token_mailboxes(c, bot)}
