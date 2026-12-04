"""What an automation's steps do in the hub: its actions, the turns it starts and the items `find` reads.

Each runs inside one short write transaction (backend/automations.py opens it) and reuses what the hub already has:
the rules' task and event runners (backend/rules.py), outgoing webhooks, updates, and tasks. An action never raises
for an ordinary refusal; it answers {"ok": False, "detail": ...} and the run records it.

Mail actions are queued in `automation_mail_actions`, and the server carries each out for any mailbox it holds a
credential for (backend/automations.py `drain_workspace_mail`, backend/modules/channels/mail/mail_actions.py). The step waits until the
result comes back. On a Slack message, send_reply posts in the thread (the outbound queue) and draft_reply
leaves the draft with the owner as a task.

`send_reply` honors the inbox's send switch (`automation_inboxes`, on unless set off): off saves a draft and logs
`automation.send_off`. The switch is read again when the send leaves: a mail send claimed, or a Slack post delivered,
after it went off is a draft too (`slack_held`, `automations._claim_workspace_mail`).

An automation acts as its owner (`acts_as`), never as Tico: the owner's task rights decide what it may change, and
every event its writes leave says `via: automation:<id>` (backend/automations.py sets it). Only a notice to a bot is
Tico's, as a rule's is. What it writes carries its chain (`auto["chain"]`, the automations that led here) so a bot's
turn on it cannot start them again.
"""

from datetime import datetime, timezone
import json
import re

from . import rules as R
from . import task_run_models
from .store import H, Problem

MAIL_ACTIONS = {
    "archive": "archive",
    "label": "label",
    "leave_for_you": "leave",
    "draft_reply": "draft",
    "send_reply": "send",
    "forward": "forward",
    "unsubscribe": "unsubscribe",
}
MAX_TEXT = 8000
MAX_ITEM = 4000


def actor_of(owner):
    """The owner as the hub names an actor: a person as human:<id>, a bot as bot:<slug>; a group has none of its own."""
    kind, _, ident = str(owner).partition(":")
    return {"person": "human:" + ident, "bot": "bot:" + ident}.get(kind, "")


def acts_as(c, auto):
    """Who the automation acts as: its owner, or for a group the group's lead (else the person it reports to)."""
    owner = auto["flow"]["owner"]
    actor = actor_of(owner)
    if actor:
        return actor
    from .automations import Chart

    lead = Chart(c).lead(owner.partition(":")[2])
    return {"p": "human:", "b": "bot:"}.get(lead[:1], "") + lead[2:] if lead else ""


def _routine_person(c, auto, actor):
    """The person a routine works for: its owner when a person, else the person whose inbox starts it."""
    if H.is_human(actor):
        return actor
    inbox = str((auto["flow"].get("trigger") or {}).get("inbox") or "").strip().lower()
    row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (inbox,)).fetchone() if inbox else None
    return H.human_actor(row["id"]) if row else None


def _chain_refs(auto):
    return {"automation_chain": list(auto.get("chain") or [])}


def _text(args, *keys):
    for key in keys:
        if args.get(key):
            return str(args[key])[:MAX_TEXT]
    return ""


def _fail(detail):
    return {"ok": False, "detail": str(detail)[:300]}


def run(c, auto, run_id, do, args, values, step=None):
    """Carry out one action for the automation `auto` ({id, flow}). Wrapped in a savepoint: a refused action writes
    nothing but its refusal. `step` is what the action is keyed by: a create_task's producer (automation_engine._filter
    gives each of a filter's actions its own), one occurrence task per producer; a mail action's is the step's own id,
    which orders the step's mail actions on one message into one chain (`_queue_mail`). A task call that is refused
    is undone with the rest of the action."""
    c.execute("SAVEPOINT automation_action")
    try:
        if do == "create_task":
            result = _create_task(c, auto, run_id, args or {}, values or {}, step=step)
        elif do in MAIL_ACTIONS:
            result = ACTIONS[do](c, auto, run_id, args or {}, values or {}, step=step)
        else:
            result = ACTIONS[do](c, auto, run_id, args or {}, values or {})
        c.execute("RELEASE automation_action")
        return result
    except (H.Refused, Problem, ValueError, KeyError) as exc:
        c.execute("ROLLBACK TO automation_action")
        c.execute("RELEASE automation_action")
        return _fail(getattr(exc, "detail", None) or getattr(exc, "message", None) or exc or type(exc).__name__)


# ---------------------------------------------------------------------------------------------------- messages
def _message(values):
    message = values.get("message")
    if isinstance(message, dict):
        return message
    item = values.get("item")
    if isinstance(item, dict) and (item.get("source") == "mail" or "mailbox" in item):
        return item
    return None


def _queue_mail(c, auto, run_id, action, message, args, result=None, step=None, refused=None):
    """`result` starts the action's result: a send the switch turned into a draft keeps `send_off` once reported.
    A step's mail actions on one message form a chain: this one comes after the one the step queued before it
    (`after`), and is claimed only once that one settled ok (backend/automations.py `claim`). Behind one that already
    failed or was canceled it is queued as skipped or canceled, so it never runs. `refused` is the reason the hub keeps
    this action from running: it is recorded as failed (ok false, nothing for a computer to claim), and a chained
    action after it is skipped the same way."""
    aid = H.new_id()
    mailbox, msg_id = str(message.get("mailbox") or "").strip().lower(), str(message.get("id") or "")
    prev = (
        c.execute(
            "SELECT id, state FROM automation_mail_actions WHERE run_id=? AND \"step\"=? AND mailbox=? "
            "AND msg_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (run_id, step, mailbox, msg_id),
        ).fetchone()
        if step
        else None
    )
    after, state = (prev["id"] if prev else None), "queued"
    if not refused and mailbox:
        # The owner's level on the mailbox now (backend/modules/channels/mail/mailbox_access.py); the server's drain checks it again. A message
        # with no mailbox (a test run's sample) skips this check, and the drain fails it with why: no credential covers it.
        from . import channel_hooks

        refused = channel_hooks.mail().action_refusal(
            c, ((auto.get("flow") or {}).get("owner") or auto.get("owner_id")), mailbox, action, args, queued=True
        )
    if prev and prev["state"] in ("failed", "skipped", "canceled"):
        state = "canceled" if prev["state"] == "canceled" else "skipped"
    elif refused:
        state, result = "failed", {"ok": False, "detail": refused, "retry": False}
    c.execute(
        "INSERT INTO automation_mail_actions(id,automation_id,run_id,mailbox,msg_id,action,args,state,created_at,"
        "result,\"step\",\"after\") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            aid,
            auto["id"],
            run_id,
            mailbox,
            msg_id,
            action,
            json.dumps(args, default=str),
            state,
            H.now(),
            json.dumps(result) if result else None,
            step,
            after,
        ),
    )
    if refused and state == "failed":
        return {"ok": False, "detail": refused, "mail_action": aid, "queued": False}
    if state != "queued":
        return {
            "ok": False,
            "detail": "skipped: an earlier action on this message failed",
            "mail_action": aid,
            "queued": False,
        }
    return {"ok": True, "detail": f"{action} queued", "mail_action": aid, "queued": True}


def send_on(c, inbox):
    """The inbox's send switch: on unless its person (or the top of the org) turned it off."""
    row = c.execute("SELECT send FROM automation_inboxes WHERE inbox=?", (str(inbox or "").strip().lower(),)).fetchone()
    return row is None or bool(row["send"])


def _inbox(message):
    return message.get("inbox") or message.get("mailbox") or ""


def _mail_or_slack(do):
    def act(c, auto, run_id, args, values, step=None):
        message = _message(values)
        if not message:
            return _fail(f"{do} needs a message")
        if message.get("source") == "slack":
            return _slack(c, auto, run_id, do, args, message)
        action = MAIL_ACTIONS[do]
        if do == "send_reply" and not send_on(c, _inbox(message)):
            H.event(
                c,
                acts_as(c, auto) or H.TICO_ACTOR,
                "automation.send_off",
                auto["id"],
                {"run": run_id, "mailbox": message.get("mailbox"), "msg_id": message.get("id")},
            )
            return {
                **_queue_mail(c, auto, run_id, "draft", message, args, {"send_off": True}, step=step),
                "detail": "send_off",
                "send_off": True,
            }
        if do == "forward" and args.get("webhook"):
            return _webhook(c, auto, "custom.forward.automation", args["webhook"], message)
        return _queue_mail(c, auto, run_id, action, message, args, step=step)

    return act


def _unsubscribe(c, auto, run_id, args, values, step=None):
    """A one-click unsubscribe from the message's own link, carried out by its mailbox's computer like an archive. Mail
    only: a Slack message has no unsubscribe link, so it is refused, and so is anything without a mailbox. Mail the
    hub knows the owner keeps (_keep_reason) is never queued: it is recorded as refused, so nothing chained after runs."""
    message = _message(values)
    if not message:
        return _fail("unsubscribe needs a message")
    if message.get("source") == "slack" or not str(message.get("mailbox") or "").strip():
        return _fail("unsubscribe works on mail only, and this message is not mail")
    why = _keep_reason(c, auto, message)
    return _queue_mail(
        c,
        auto,
        run_id,
        MAIL_ACTIONS["unsubscribe"],
        message,
        args,
        step=step,
        refused=f"not unsubscribing: {why}" if why else None,
    )


def _keep_reason(c, auto, message):
    """Why the owner keeps this mail, or '' when it may be unsubscribed from. Judged on the hub from what the hub knows,
    so a flow's args or a computer's answer cannot change it: the company's domains (access.company_domains with the
    settings this run has; the roster's domains when it has none), the people on the roster, and the mailbox itself.
    A message with no sender is kept too: the hub cannot tell whose mail it is."""
    from . import access, views

    sender = str(message.get("from") or "").strip().lower()
    if not sender:
        return "the sender is unknown"
    if sender == str(message.get("mailbox") or "").strip().lower():
        return "the sender is internal"
    settings = auto.get("settings")
    domains = access.company_domains(c, settings) if settings is not None else access.roster_domains(c)
    domain = sender.rsplit("@", 1)[-1]
    if "@" in sender and any(domain == d or domain.endswith("." + d) for d in domains):
        return "the sender is internal"
    if sender in {str(p.get("email") or "").strip().lower() for p in views.roster(c)["people"]}:
        return "the sender is on the people roster"
    return ""


def _slack(c, auto, run_id, do, args, message):
    text = _text(args, "body", "text")
    if do == "send_reply" and send_on(c, _inbox(message)):
        if not text:
            return _fail("send_reply needs a body")
        bot = R._slug(args.get("bot")) or _owner_bot(c, auto)
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not bot:
            return _fail("send_reply in Slack needs a bot to post as")
        conv = R._bot_room(c, bot)
        msg = H._write_message(
            c,
            H.bot_actor(bot),
            conv.get("owner_id") or H.TICO_ACTOR,
            text,
            conv,
            "say",
            {
                "automation": auto["id"],
                "automation_run": run_id,
                "automation_inbox": _inbox(message),
                **_chain_refs(auto),
            },
            None,
            None,
        )
        from . import outbound_slack

        outbound_slack.queue(
            c,
            msg,
            bot,
            message.get("channel"),
            message.get("thread_ts") or message.get("ts"),
            text,
            recipient=msg.get("recipient_id"),
        )
        return {"ok": True, "detail": "posted", "message": msg["id"]}
    if do in ("send_reply", "draft_reply"):
        if do == "send_reply":
            H.event(c, acts_as(c, auto) or H.TICO_ACTOR, "automation.send_off", auto["id"], {"run": run_id})
        title = f"Draft reply: {str(message.get('text') or '')[:80]}".strip()
        return _create_task(c, auto, run_id, {"title": title, "body": text}, {})
    return {"ok": True, "detail": "nothing to do in Slack"}


def slack_held(c, post, message):
    """An automation's Slack reply whose inbox's send switch went off after it was queued (outbound action `post`):
    not posted but canceled, and the owner gets the draft as a task, as with the switch off when it was queued.
    Returns whether it was held."""
    refs = message.get("refs") or {}
    inbox = refs.get("automation_inbox")
    if not inbox or send_on(c, inbox):
        return False
    row = c.execute("SELECT id, flow FROM automations WHERE id=?", (refs.get("automation"),)).fetchone()
    if row:
        auto, run_id = {"id": row["id"], "flow": json.loads(row["flow"])}, refs.get("automation_run")
        H.event(c, actor_of(auto["flow"]["owner"]), "automation.send_off", auto["id"], {"run": run_id})
        made = _create_task(c, auto, run_id, {"title": f"Draft reply: {post['text'][:80]}", "body": post["text"]}, {})
        from . import automations

        automations.restate(
            c, run_id, "message", post["message_id"], {"detail": "send_off", "send_off": True, "task": made.get("task")}
        )
    return True


def _owner_bot(c, auto):
    kind, _, ident = auto["flow"]["owner"].partition(":")
    return ident if kind == "bot" else auto.get("assistant_bot") or ""


# ---------------------------------------------------------------------------------------------------- tasks
def task_of(c, auto, values):
    """The run's task, when its owner may read it; a task it may not read is refused, never acted on."""
    task = values.get("task")
    tid = task.get("id") if isinstance(task, dict) else None
    row = H.task(c, tid) if tid else None
    if row and not H.task_private_readable(c, acts_as(c, auto), row):
        raise ValueError(f"the automation's owner may not read task {tid}")
    return row


def _actor(c, auto):
    actor = acts_as(c, auto)
    if not actor:
        raise ValueError("this group's automation has no lead to act as")
    return actor


def _create_task(c, auto, run_id, args, values, step=None):
    title = " ".join(_text(args, "title").split())[:300]
    if not title:
        return _fail("create_task needs a title")
    actor = _actor(c, auto)
    owner = str(args.get("owner") or "")
    found = H.resolve_bot(c, owner) if owner and ":" not in owner else None
    owner = owner if ":" in owner else (("bot:" + found["id"]) if found else ("human:" + owner) if owner else actor)
    if owner.startswith("person:"):
        owner = "human:" + owner[7:]
    reuse = _reuse(args)
    seen = _took(c, auto, reuse) if reuse else None
    if seen:  # this event again (a replay), whether or not its task has ended since: nothing new
        return {"ok": True, "detail": f"already on task {seen}", "task": seen, "reused": True}
    twin = _twin(c, auto, owner, actor, reuse) if reuse else None
    if twin:
        return _join(c, auto, actor, twin[0], reuse, _text(args, "body") or title, over=twin[1])
    due, marker, refs = _occurrence(c, auto, args, values)
    from . import person_asks

    # A task for a person carries the automation's question to them (person_asks), so it is in their Needs you.
    row = person_asks.task_for(
        c,
        actor,
        title,
        _text(args, "body") or title,
        owner,
        question=title[:200],
        why="An automation filed it for you.",
        due=due,
        lint=False,
        deduplicate=False,
        wake_refs={**refs, **_chain_refs(auto)},
        occurrence=marker,
        occurrence_step=str(step) if marker and step else None,
        rule_due_id=refs.get("rule_due_id"),
    )
    if reuse:
        _keep(c, auto, row["id"], reuse)
    return {"ok": True, "detail": f"task {row['id']}", "task": row["id"]}


# A create_task with `reuse` keeps one task per break (automation_task_keys). The step names the break by keys,
# strongest first ("green:<the last green run's link>", "alarm:5115", "release:ticoteam/tico@refs/heads/main@v0.6.254");
# a key whose value renders empty is left out, and a step whose keys are all empty files a task as any other does. A
# call whose break matches a task this automation filed adds one comment to it (`comment`, else the body) and files
# nothing. Two breaks match on the first kind both name: the same alarm is the same break, two different alarms are two
# breaks whatever their release, and with no alarm on one side the next kind decides. The matched task takes the keys
# it lacked, so the next call can match it by its alarm. A task that is done or closed still matches when the kind that
# decided is one the step lists in `through` (kinds no later break can share, such as the alarm or the green run before
# the break): its owner ended it before the break did, so it is reopened (`_join`). A kind not listed matches open
# tasks only, so a new break at the same release files its own task. `since` is when the break began (the time the
# last green run ended): a task filed before it belongs to an earlier break and never matches, open or ended, and an
# ended task filed after it matches on any kind (the first failure's task, filed before any alarm, when its green run
# could not be read). A `since` that does not read as a time is left out. A task is also over once a task filed after
# it names a different `green` key, so a stale alarm read with no green run cannot reach it. `event` names this call (a run link): an event any task
# of this automation already took, open or ended, files and says nothing, so a re-run of a delivery acts once.
# `title_has` covers the open tasks filed before the step had keys: one this automation's owner filed for the same
# owner, with no keys, whose title holds that text, and not before `since`, is the break's task.
REOPENED = "Another run of this break failed after the task ended: main is still red."
GREEN = "green"  # the kind that names the last green run before a break: a newer one on a later task ends this one
EVENT = "#event"  # automation_task_keys.kind of an event the task already took; a step's own kinds never start with #
REUSE_TEXT = 500


def _reuse(args):
    given = args.get("reuse")
    if not isinstance(given, dict):
        return None
    keys = {}
    for item in given.get("keys") or []:
        kind, sep, value = str(item).partition(":")
        kind, value = kind.strip(), " ".join(value.split())[:REUSE_TEXT]
        if sep and kind and value and not kind.startswith("#"):
            keys.setdefault(kind, value)
    if not keys:
        return None
    through = given.get("through")
    return {
        "keys": keys,
        "through": {str(kind).strip() for kind in through} if isinstance(through, list) else set(),
        "since": _instant(given.get("since")),
        "event": " ".join(str(given.get("event") or "").split())[:REUSE_TEXT],
        "comment": _text(given, "comment"),
        "title_has": str(given.get("title_has") or "")[:REUSE_TEXT],
    }


def _instant(value):
    """A time a template rendered (GitHub's `2026-11-30T22:26:00Z`, Tico's own with microseconds), or None."""
    try:
        at = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _same_break(mine, theirs):
    """The rank and kind that matched (rank 0 the strongest), or None. The first kind both name decides; with none in
    common they are not the same break."""
    for rank, (kind, value) in enumerate(mine.items()):
        if kind in theirs:
            return (rank, kind) if theirs[kind] == value else None
    return None


def _took(c, auto, reuse):
    """The task, open or ended, that already took this call's event."""
    if not reuse["event"]:
        return None
    row = c.execute(
        "SELECT task_id FROM automation_task_keys WHERE automation_id=? AND kind=? AND value=? LIMIT 1",
        (auto["id"], EVENT, reuse["event"]),
    ).fetchone()
    return row["task_id"] if row else None


def _twin(c, auto, owner, actor, reuse):
    """The task this automation filed for the same break, and whether a later break has begun since (`over`), never one
    filed before `since`, nor one a later task's green run ended unless this call names its green run: an open one, or
    an ended one
    matched on a `through` kind or filed after `since`; else an open one filed before the step had keys. A match on a
    stronger kind wins (the same green run over an older task that shares only the release); among equals, the
    oldest."""
    held, ended, earlier = {}, set(), set()
    since = reuse["since"]
    for row in c.execute(
        "SELECT k.task_id, k.kind, k.value, t.status, t.created_at FROM automation_task_keys k "
        "JOIN tasks t ON t.id=k.task_id WHERE k.automation_id=? AND k.kind!=? ORDER BY t.created_at, t.rowid",
        (auto["id"], EVENT),
    ):
        held.setdefault(row["task_id"], {})[row["kind"]] = row["value"]
        if row["status"] != "open":
            ended.add(row["task_id"])
        filed = _instant(row["created_at"])
        if since and (filed is None or filed < since):
            earlier.add(row["task_id"])
    # A task is over once a task filed after it names a different green run: main went green in between.
    later, over = set(), set()
    for task_id in reversed(list(held)):
        green = held[task_id].get(GREEN)
        if green and later - {green}:
            over.add(task_id)
        later |= {green} if green else set()
    best = None
    for task_id, theirs in held.items():
        found = _same_break(reuse["keys"], theirs)
        # An over task still takes a late failure that names its own green run: it is that break's, not a new one.
        if found is None or task_id in earlier or (task_id in over and found[1] != GREEN):
            continue
        if task_id in ended and found[1] not in reuse["through"] and not since:
            continue
        if best is None or found[0] < best[0]:
            best = (found[0], task_id)
    if best:
        return best[1], best[1] in over
    if not reuse["title_has"].strip():
        return None
    for row in c.execute(
        "SELECT id, created_at FROM tasks WHERE status='open' AND owner_id=? AND requester_id=? AND instr(title, ?) > 0 "
        "AND id NOT IN (SELECT task_id FROM automation_task_keys WHERE automation_id=?) ORDER BY created_at, rowid",
        (owner, actor, reuse["title_has"], auto["id"]),
    ):
        filed = _instant(row["created_at"])
        if not since or (filed is not None and filed >= since):
            return row["id"], False
    return None


def _join(c, auto, actor, task_id, reuse, said, over=False):
    """One comment on the break's task for this call (`_took` has ruled out an event it already took). The comment
    wakes nobody: an open task's owner is already at work on it. A task ended before the break did is reopened first,
    which puts it back in front of its owner, unless a person closed it (a bot never reopens that) or the automation's
    owner may not work it; then the comment alone keeps the run link on it. A late failure of a break main has
    recovered from since (`over`) only leaves its link."""
    row = H.task(c, task_id) or {}
    if not over and row.get("status") in ("done", "closed") and _may_reopen(c, actor, row):
        _reopen(c, actor, row)
    H.task_comment(c, actor, task_id, reuse["comment"] or said, wake=False, extra_refs=_chain_refs(auto))
    _keep(c, auto, task_id, reuse)
    return {"ok": True, "detail": f"comment on task {task_id}", "task": task_id, "reused": True}


def _reopen(c, actor, row):
    """Reopen the ended task. A move Tico refuses for a reason checked nowhere before it (the stage it lands in, say)
    leaves the task as it was, with no refusal on record (it is written inside the savepoint), and the comment still
    goes on."""
    c.execute("SAVEPOINT reuse_reopen")
    try:
        H.task_move(c, actor, row["id"], "reopen", REOPENED, row["version"])
    except (H.Refused, Problem):
        c.execute("ROLLBACK TO reuse_reopen")
    finally:
        c.execute("RELEASE reuse_reopen")


def _may_reopen(c, actor, row):
    """Whether the automation's owner may reopen this ended task: it can work it, and no person closed it if it is a bot
    (task_calls.task_move refuses that)."""
    if row.get("status") == "closed" and H.is_bot(actor) and H.is_human(row.get("closed_by_id")):
        return False
    return H.task_can_work(c, actor, row)


def _keep(c, auto, task_id, reuse):
    """The keys the task did not have yet, and this call's event."""
    have = {
        r[0]
        for r in c.execute(
            "SELECT kind FROM automation_task_keys WHERE automation_id=? AND task_id=?", (auto["id"], task_id)
        )
    }
    rows = [(kind, value) for kind, value in reuse["keys"].items() if kind not in have]
    rows += [(EVENT, reuse["event"])] if reuse["event"] else []
    c.executemany(
        "INSERT OR IGNORE INTO automation_task_keys(automation_id, task_id, kind, value) VALUES(?,?,?,?)",
        [(auto["id"], task_id, kind, value) for kind, value in rows],
    )


def _occurrence(c, auto, args, values):
    """A task a run opens: its due, the occurrence marker and the refs that name it. A due-date run's task is due at
    the end of its due day in the trigger's zone unless the step says otherwise (the step's `due` wins), and the
    marker is "<automation_id>:<due_on>" (`tasks.occurrence`), so the task stays that day's deadline. Other runs get
    no marker: (None, None, {automation}).

    The rule due date the task stands for (`rule_due_id`) is never the run's input, a manual run's sample included: it
    is the automation's own trigger's, and only while the automation is that due date's routine (rule_due.links)."""
    occurrence = values.get("due") if isinstance(values.get("due"), dict) else {}
    if not occurrence.get("due_on"):
        return str(args.get("due") or "") or None, None, {"automation": auto["id"]}
    from . import automation_due as D
    from . import rule_due
    from datetime import date

    end = D.due_end(date.fromisoformat(occurrence["due_on"]), occurrence.get("tz") or "UTC")
    trigger = auto["flow"].get("trigger") or {}
    due_id = str(trigger.get("rule_due_id") or "") if trigger.get("type") == "due" else ""
    linked = bool(due_id) and H._has_table(c, "rule_due_dates") and rule_due.links(c, due_id, auto["id"])
    refs = {"automation": auto["id"], "due_on": occurrence["due_on"], **({"rule_due_id": due_id} if linked else {})}
    return (str(args.get("due") or "") or end), f"{auto['id']}:{occurrence['due_on']}", refs


def _on_task(name):
    def act(c, auto, run_id, args, values):
        task = task_of(c, auto, values)
        if not task:
            return _fail(f"{name} needs a task")
        actor = _actor(c, auto)
        # The automation acts as its owner, a bot or a person, on the row it just read: a bot's call carries that
        # version, as any bot's command must.
        seen = task["version"]
        said = _text(args, "text", "note") or f"Automation {auto['flow'].get('name') or auto['id']}"
        if name == "note":
            H.task_update(c, actor, task["id"], note=said, seen_version=seen)
            return {"ok": True, "detail": "noted"}
        if name == "assign":
            owner = str(args.get("owner") or "").replace("person:", "human:")
            if not owner:
                return _fail("assign needs an owner")
            found = H.resolve_bot(c, owner) if ":" not in owner else None
            owner = owner if ":" in owner else ("bot:" + found["id"] if found else "human:" + owner)
            if H.task_private(c, task) and not H.task_private_readable(c, owner, task):
                return _fail("the new owner cannot read this private task")
            H.task_reassign(c, actor, task["id"], owner, said, seen)
            return {"ok": True, "detail": f"assigned to {owner}"}
        tags = args.get("tag") or args.get("name")
        have = H.task_labels(task)
        keys = have + [k for k in (tags if isinstance(tags, list) else [tags]) if k not in have]
        if keys == have:
            return {"ok": True, "detail": "already labelled"}
        H.task_update(c, actor, task["id"], labels=keys, note=said, seen_version=seen)
        return {"ok": True, "detail": "labelled"}

    return act


def _label(c, auto, run_id, args, values, step=None):
    if _message(values) and not values.get("task"):
        return _mail_or_slack("label")(c, auto, run_id, args, values, step=step)
    if not (args.get("tag") or args.get("name")):
        return _fail("label needs a tag")
    return _on_task("label")(c, auto, run_id, args, values)


def _told(c, auto, bot):
    """Where a notice to `bot` goes, when the automation may tell it (backend/automations.py `may_tell`, checked on
    save and again here): the owner's own Assistant room for the Assistant, else the bot's own room (None)."""
    from .automations import may_tell

    owner, assistant_bot = auto["flow"]["owner"], auto.get("assistant_bot")
    if not may_tell(c, owner, bot, assistant_bot):
        raise ValueError(f"{owner} may not tell {bot}: only its own bots, a group it leads or its own Assistant")
    if bot == assistant_bot and owner.startswith("person:"):
        from . import assistant

        return assistant.ensure_room(c, "human:" + owner.partition(":")[2], assistant_bot)
    return None


def _note(c, auto, run_id, args, values):
    """On the run's task, else to `bot`; with neither (a sample task with no id, a mail, a schedule) the note is kept
    in the run log only, as its step's `note`."""
    bot = R._slug(args.get("bot"))
    bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    if task_of(c, auto, values):
        return _on_task("note")(c, auto, run_id, args, values)
    if not bot:
        return {"ok": True, "detail": "noted in the run log", "note": _text(args, "text", "note")}
    room = _told(c, auto, bot)
    ok, detail = R._tell_bot(
        c,
        "automation:" + auto["id"],
        bot,
        _text(args, "text", "note") or "A note.",
        {"automation": auto["id"], "automation_run": run_id, **_chain_refs(auto)},
        wake=False,
        room=room,
    )
    return {"ok": ok, "detail": detail}


def release_of(c, auto, run_id):
    """The release policy a scheduled routine's run carries to its bot (backend/wake_presets.py), from the routine's
    settings (`flow.release`, automation_flow._check_release): Wait for a warm session up to N hours, Run cold or Skip at
    the deadline, a Fresh session or one continuing the bot's latest. A routine without settings starts at its time
    (wait 0) and still keeps the repeat guard. None for a run that is not a schedule's, and for a manual run, which
    starts at once."""
    from . import wake_presets as W

    if (auto["flow"].get("trigger") or {}).get("type") != "schedule":
        return None
    run = c.execute("SELECT trigger_ref FROM automation_runs WHERE id=?", (run_id,)).fetchone() if run_id else None
    if run and run["trigger_ref"] == "manual":
        return None
    given = auto["flow"].get("release") or {}
    hours = given.get("wait_hours", 0)
    return W.policy(
        wait=int(round(float(hours) * 3600)) if isinstance(hours, (int, float)) and not isinstance(hours, bool) else 0,
        warm=given.get("warm") is True,
        deadline=W.SKIP if given.get("deadline") == "skip" else W.RUN,
        session=W.FORK if given.get("session") == "continue" else W.FRESH,
    )


def _wake_bot(c, auto, run_id, args, values):
    bot = R._slug(args.get("bot")) or _owner_bot(c, auto)
    bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    text = _text(args, "text", "prompt") or f"Automation {auto['flow'].get('name')}: take a look."
    task = task_of(c, auto, values)
    room = _told(c, auto, bot)
    release = release_of(c, auto, run_id)
    ok, detail = R._tell_bot(
        c,
        "automation:" + auto["id"],
        bot,
        text,
        {
            "automation": auto["id"],
            "automation_run": run_id,
            **_chain_refs(auto),
            **({"release": release} if release else {}),
        },
        wake=True,
        task=task,
        room=room,
    )
    return {"ok": ok, "detail": detail}


POST_TO = ("updates", "market")
BRIEFING_LINK = "#/strategy/market/briefing"
POINTER_WORDS = 14  # the Updates line for a briefing: its title cut to fit a daily bullet


def _turn_output(values):
    """The newest turn answer in the run's values (a `bot_turn` or `llm` step that waited): {ref, turn, text}."""
    found = [v for v in values.values() if isinstance(v, dict) and "ref" in v and isinstance(v.get("text"), str)]
    return found[-1] if found else {}


def _briefing(text, title):
    """A turn's briefing as Market keeps it: the title given, else its first line without markdown marks; the body
    without that line when it was a heading and more follows."""
    lines = [line for line in text.strip().splitlines()]
    first = re.sub(r"^\s*(?:#+|[-*•])\s*", "", lines[0] if lines else "").strip()
    rest = "\n".join(lines[1:]).strip()
    body = rest if not title and lines and lines[0].lstrip().startswith("#") and rest else text.strip()
    return (str(title or first or "Market briefing").strip()[:200]), body


def _may_write_market(c, author):
    """Market's writers (backend/modules/market/market.py): the Librarian, and the top of the org."""
    from . import area_hooks
    from .automations import top_person

    return author in area_hooks.market().writers() or author == "human:" + str(top_person(c) or "")


def _post_update(c, auto, run_id, args, values):
    """Post the text (else what the turn before wrote) as the owner. `to` is where: `updates` (the default), and
    `market`, the week's briefing on Market. With both, Updates gets one line pointing at the briefing, added to the
    owner's daily update. Each post carries `source: {automation, run, task}`."""
    to = args.get("to", ["updates"])
    to = [to] if isinstance(to, str) else to
    if not isinstance(to, list) or not to or any(t not in POST_TO for t in to):
        return _fail("to lists where to post: updates, market")
    said = _turn_output(values)
    text = _text(args, "text", "body") or str(said.get("text") or "")[:MAX_TEXT]
    if not text.strip():
        return _fail("post_update needs text")
    author = actor_of(auto["flow"]["owner"])
    if not author:
        return _fail("a group's automation has no one to post an update as")
    if "updates" in to and not author.startswith("bot:"):
        return _fail("only a bot's automation posts an update: people write no updates")
    from . import updates

    source = {
        "automation": auto["id"],
        "run": run_id,
        **({"task": said["turn"].get("task")} if isinstance(said.get("turn"), dict) else {}),
    }
    out = {"ok": True, "detail": "posted"}
    poster = H.actor_id(author) if author.startswith("bot:") else author
    if "market" in to:
        if not _may_write_market(c, author):
            return _fail("only the Librarian and the top of the org post to Market")
        from . import area_hooks

        title, body = _briefing(text, args.get("title"))
        out["briefing"] = area_hooks.market().post_briefing(c, author, title, body, source)
        text = _pointer(c, poster, title)
    if "updates" in to:
        # A warned step's text leads with its warn line (_warned_args): it goes on after the writing checks.
        from .org_rule_check import unwarned

        bare = unwarned(text)
        posted = updates.post(c, poster, bare, source=source, warning=text[: len(text) - len(bare)].rstrip("\n"))
        out["update"] = (posted or {}).get("id")
    return out


def _pointer(c, poster, title):
    """The owner's update for today with one more line for the briefing (the same line is not added twice). It always
    fits updates.MAX_CHARS, so the briefing it points at is never rolled back over the update's length: the line is
    room reserved first, then the oldest bullets give way, and a single bullet still too long is cut (`_fitted`)."""
    from . import updates

    words = str(title).split()
    line = (
        f"- Market briefing: {' '.join(words[:POINTER_WORDS])}{'…' if len(words) > POINTER_WORDS else ''} "
        f"([read]({BRIEFING_LINK}))"
    )
    row = updates.day_update(c, poster, updates.today(), "body")
    # A warned daily's warn line stays its own paragraph on top (unwarned), out of the bullets kept.
    from .org_rule_check import unwarned

    body = str(row["body"] if row else "")
    bare = unwarned(body)
    warned = body[: len(body) - len(bare)]
    kept = [x for x in bare.splitlines() if x.strip() and not x.startswith("- Market briefing:")]
    return warned + "\n".join(_fitted(kept[-(updates.BULLETS_MAX - 1) :], line, updates.MAX_CHARS))


def _fitted(kept, line, most):
    """`kept` and then `line`, at most `most` characters joined by newlines: the oldest of `kept` dropped until they
    fit beside `line`, and the last one left cut with an ellipsis when it alone is too long."""
    line = line[:most]
    room = most - len(line) - 1
    kept = list(kept)
    while len(kept) > 1 and len("\n".join(kept)) > room:
        kept.pop(0)
    if kept and len(kept[0]) > room:
        kept = [kept[0][: room - 1].rstrip() + "…"] if room > 1 else []
    return kept + [line]


def _webhook(c, auto, kind, hook, data):
    done = R._send_out(
        c,
        "call_webhook",
        _actor(c, auto),
        str(hook or ""),
        kind,
        auto["id"],
        data if isinstance(data, dict) else {"data": data},
        None,
    )
    return {"ok": done["ok"], "detail": done["detail"]}


def _call_webhook(c, auto, run_id, args, values):
    return _webhook(
        c,
        auto,
        str(args.get("type") or "custom.automation"),
        args.get("webhook"),
        args.get("data") if args.get("data") is not None else {"automation": auto["id"], "run": run_id},
    )


NOTIFY_DAILY_CAP = 10  # default notifications per automation per UTC day
NOTIFY_THREAD_DEDUPE_HOURS = 24  # suppress repeat alerts on the same thread within this rolling window


def _notify_person(c, auto, run_id, args, values):
    """Post a message into the automation owner's Assistant room without waking the Assistant, strictly for
    person-owned automations. Dedupes by message id or (automation, thread) within a 24h rolling window, enforces a
    daily cap per automation, and optionally dispatches Web Push when `push: true`."""
    owner = str((auto.get("flow") or {}).get("owner") or auto.get("owner_id") or "")
    kind, _, person_id = owner.partition(":")
    if kind != "person" or not person_id or not H.human(c, person_id):
        return _fail("notify_person is for a person-owned automation only")
    said = _turn_output(values)
    text = _text(args, "text", "body") or str(said.get("text") or "")[:MAX_TEXT]
    if not text.strip():
        return _fail("notify_person needs text")
    now = H.now()
    message = _message(values)
    msg_id = str(message.get("id") or "").strip() if message else ""
    thread_id = str(message.get("thread") or "").strip() if message else ""
    if msg_id:
        already_msg = c.execute(
            "SELECT 1 FROM events WHERE action='automation.notify_person' AND target=? "
            "AND json_extract(detail, '$.message_id')=? LIMIT 1",
            (auto["id"], msg_id),
        ).fetchone()
        if already_msg:
            return {"ok": True, "detail": "already notified for this message", "deduped": True}
    if thread_id:
        cutoff = H.shift(now, hours=-NOTIFY_THREAD_DEDUPE_HOURS)
        already = c.execute(
            "SELECT 1 FROM events WHERE action='automation.notify_person' AND target=? AND created_at>=? "
            "AND json_extract(detail, '$.thread')=? LIMIT 1",
            (auto["id"], cutoff, thread_id),
        ).fetchone()
        if already:
            return {"ok": True, "detail": "already notified for this thread", "deduped": True}
    day = now[:10]
    day_start = day + "T00:00:00"
    sent_today = c.execute(
        "SELECT count(*) FROM events WHERE action='automation.notify_person' AND target=? "
        "AND created_at>=? AND json_extract(detail, '$.day')=?",
        (auto["id"], day_start, day),
    ).fetchone()[0]
    if sent_today >= NOTIFY_DAILY_CAP:
        return {"ok": True, "detail": f"daily notification cap ({NOTIFY_DAILY_CAP}) reached", "capped": True}
    assistant_bot = auto.get("assistant_bot") or H.actor_id(H.assistant_actor(c))
    from . import assistant

    recipient = "human:" + person_id
    auto_actor = "automation:" + auto["id"]
    room = assistant.ensure_room(c, recipient, assistant_bot)
    refs = {
        "assistant": True,
        "automation": auto["id"],
        "automation_run": run_id,
        "notify_person": True,
        **({"mail_thread": thread_id} if thread_id else {}),
        **_chain_refs(auto),
    }
    H._write_message(c, "bot:" + assistant_bot, recipient, text, room, "say", refs, None, None, delivered_at=H.now())
    push = bool(args.get("push"))
    H.event(
        c,
        auto_actor,
        "automation.notify_person",
        auto["id"],
        {
            "run": run_id,
            "day": day,
            "push": push,
            **({"message_id": msg_id} if msg_id else {}),
            **({"thread": thread_id} if thread_id else {}),
        },
    )
    pushed = False
    if push:
        store = auto.get("store")
        vault = auto.get("vault")
        if store is not None:
            title = str((auto.get("flow") or {}).get("name") or "Notification")[:120]
            payload = {
                "title": title,
                "body": text[:300],
                "url": "#/assistant",
                "tag": f"auto-notify-{auto['id']}" + (f"-{thread_id}" if thread_id else ""),
            }

            def _send_push(st=store, vl=vault, act=recipient, pl=payload):
                from . import web_push

                web_push.send(st, vl, [act], pl)

            if hasattr(c, "after_commit"):
                c.after_commit.append(_send_push)
            else:
                _send_push()
            pushed = True
    return {"ok": True, "detail": "notified", "room": room["id"], "pushed": pushed}


ACTIONS = {
    "archive": _mail_or_slack("archive"),
    "leave_for_you": _mail_or_slack("leave_for_you"),
    "draft_reply": _mail_or_slack("draft_reply"),
    "send_reply": _mail_or_slack("send_reply"),
    "forward": _mail_or_slack("forward"),
    "create_task": _create_task,
    "label": _label,
    "wake_bot": _wake_bot,
    "note": _note,
    "post_update": _post_update,
    "call_webhook": _call_webhook,
    "assign": _on_task("assign"),
    "unsubscribe": _unsubscribe,
    "notify_person": _notify_person,
}


# ---------------------------------------------------------------------------------------------------- turns
def start_turn(
    c,
    auto,
    run_id,
    step_id,
    who,
    prompt,
    assistant_bot,
    key="0",
    label=None,
    run_model=None,
    occurrence=None,
    about=None,
):
    """A turn for this run alone: a new task for the named bot, filed by the automation's owner the way a routine
    files its run (backend/routines.py `open_task`), so it runs in that task's own room and never in a person's chat,
    an Assistant room or another task's session. `assistant:<person>` is the person's Assistant (its room is made on
    first use) and only the person's own automation names it (checked on save). The task's wake carries the run and
    the chain, so the turn's end resumes the run and its writes cannot start this automation again. The title is the
    automation's name, plus the find item's title (`label`, or "item N") for a turn an item started; a mail's turn
    on a task that will be private is titled by the mail instead (`about`: its sender and subject), since only that
    task's readers, who read the bot's run of it, see the title. `key` is the
    record the turn is written to: each item of a find and each repeat of a run starts its turn from the same step,
    so the wake names the run, the step and that record, and the duplicate check compares those (backend/hubdb.py
    `task_create`), not the title, which items may share."""
    kind, _, ident = who.partition(":")
    actor = _actor(c, auto)
    if kind == "assistant":
        from . import assistant

        if auto["flow"]["owner"] != "person:" + ident or not H.human(c, ident):
            raise ValueError(f"only {ident}'s own automation runs a turn on their Assistant")
        bot = assistant_bot
        assistant.ensure_room(c, "human:" + ident, assistant_bot)
    else:
        found = H.resolve_bot(c, ident) or {}
        if not found or found["state"] not in R.BOT_STATES_OK:
            raise ValueError(f"No bot {ident}" if not found else f"{ident} is {found['state']}")
        bot = found["id"]
    name = str(auto["flow"].get("name") or auto["id"])
    title = f"{name} · {label}"[:300] if label else name[:300]
    # A due-date run's turn is that occurrence's task, due and marked the same way as a create_task's (`_occurrence`).
    due, marker, occ_refs = _occurrence(c, auto, {}, {"due": occurrence} if occurrence else {})
    from . import area_hooks, private_readers

    where = area_hooks.finance().filing(c, H.bot_actor(bot))
    # A person's own routine's turn is private to them: it may read their mail (backend/routine_principal.py), which
    # never goes into a task the company reads.
    private = True if kind == "assistant" else None
    # A company-visible task's title is in every teammate's lists, where the mail is not: it keeps the automation's
    # name, and the bot may retitle it in words the company may read.
    if about and private_readers.will_be_private(
        c, actor, H.bot_actor(bot), private, None, where[0] or H.GENERAL_PIPELINE
    ):
        title = str(about)[:300]
    # A scheduled run waits as the routine's settings say (backend/wake_presets.py); its wake names the routine, which
    # the repeat guard reads.
    release = release_of(c, auto, run_id)
    # The step's prompt is the bot's working instructions: they stay the routine's and reach the bot through its run,
    # never the task's chat (a task is a title and a chat, spec change 8).
    task = H.task_create(
        c,
        actor,
        title,
        "",
        H.bot_actor(bot),
        instructions=prompt,
        due=due,
        lint=False,
        deduplicate=False,
        pipeline=where[0],  # the Finance Owner's routines run in Finance, at Review (bookkeeper.filing)
        stage=where[1],
        private=private,
        routine=True,
        # A bot's turn is Tico's upkeep: Tico is its requester and it is routine, while `actor` still files and runs it.
        # A person's own Assistant turn is their work, not housekeeping: they stay its requester and it is not routine.
        housekeeping=kind != "assistant",
        # The person a message routine works for keeps its private turn the Assistant's (hubdb.refuse_shared_assistant).
        routine_for=_routine_person(c, auto, actor) if H.bot_actor(bot) == H.assistant_actor(c) else None,
        trigger="other",
        trigger_source="automation:" + auto["id"],
        occurrence=marker,
        occurrence_step=str(step_id) if marker else None,
        rule_due_id=occ_refs.get("rule_due_id"),
        wake_refs={
            **occ_refs,
            "automation_run": run_id,
            "automation_step": step_id,
            "automation_key": str(key),
            **_chain_refs(auto),
            **({"release": release, "automation": auto["id"]} if release else {}),
        },
    )
    if kind == "assistant":
        # The person's own routine (checked above): its turn reads, organizes and drafts in their own mailbox as them,
        # and nothing more (backend/routine_principal.py).
        from . import routine_principal

        routine_principal.bind(c, task["id"], auto["id"], run_id, ident)
    if run_model:
        # The step's model is the task's own (checked when the automation was saved, so kept as it is here).
        task_run_models.set_choice(
            c,
            actor,
            task["id"],
            task_run_models.stamped(
                run_model.get("model") or "",
                run_model.get("effort"),
                run_model.get("harness"),
                run_model.get("compact_at"),
            ),
            note=f"Set by routine step {step_id}",
        )
    # The wake names its task; the turn's end finds the run by it (backend/automations.py `turn_done`).
    return {"ref": task["id"], "turn": {"bot": bot, "task": task["id"], "session": task.get("conversation_id")}}


# ---------------------------------------------------------------------------------------------------- find
# Each source but mail (`_find_mail`, Gmail): its query ({after} is the cursor test), the time and id columns the cursor reads,
# and how many LIKEs the query takes.
FIND = {
    "tasks": (
        "SELECT id, title, status, owner_id, requester_id, created_at AS at FROM tasks WHERE {after} "
        "AND coalesce(private,0)=0 AND title LIKE ?",
        "created_at",
        "id",
        1,
    ),
    "prs": (
        "SELECT id, task_id AS task, url, title, state, repo, number, created_at AS at FROM task_links "
        "WHERE kind='pr' AND {after} AND (coalesce(title,'') LIKE ? OR url LIKE ?)",
        "created_at",
        "id",
        2,
    ),
    "docs": (
        "SELECT id, path, title, updated_at AS at FROM docs WHERE archived=0 AND {after} "
        "AND (title LIKE ? OR path LIKE ?)",
        "updated_at",
        "id",
        2,
    ),
}


MAIL_FIND_SCAN = 5000  # message ids a mail find lists per mailbox, to start from the oldest past the cursor


def _find_mail(c, query, limit, cursor, mailboxes, skip):
    """Mail from Gmail itself, in the owner's mailboxes: the messages received after the cursor (their time, then their
    id) whose text matches `query` (a Gmail search), oldest first. Headers and snippets only. Messages are read oldest
    first a page at a time, the ones at or before the cursor passed over, until `limit` are past it and a later second
    has begun, so many messages of one second are found in id order and none is passed over."""
    from datetime import datetime, timezone

    from . import automation_flow as F
    from . import automation_triggers as AT
    from . import gmail_live

    since, last = cursor
    since_at = H.parse_ts(since) if since else None
    after = int(since_at.timestamp()) - 1 if since_at else 0
    terms = " ".join(t for t in (str(query or "").strip(), f"after:{after}" if after > 0 else "") if t)
    want, found = int(limit), []
    for box in dict.fromkeys(m.lower() for m in mailboxes):
        ids = [mid for mid in reversed(gmail_live.all_ids(c, box, terms, MAIL_FIND_SCAN)) if mid not in skip]
        mine = []
        for start in range(0, len(ids), gmail_live.LIMIT_MAX):
            page = gmail_live.metadata(c, box, ids[start : start + gmail_live.LIMIT_MAX])
            for item in page:
                at = datetime.fromtimestamp(item["epoch"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
                if (at, item["id"]) <= (since, last):
                    continue
                labels = list(item.get("labels") or [])
                mine.append(
                    {
                        "source": "mail",
                        "mailbox": box,
                        "id": item["id"],
                        "thread": item["thread_id"],
                        "from": item["from"],
                        "subject": item["subject"],
                        "snippet": str(item["snippet"] or "")[: F.SNIPPET_CHARS],
                        "date": item["date"],
                        "labels": labels,
                        "category": AT._mail_category(labels),
                        "at": at,
                    }
                )
            mine.sort(key=lambda row: (row["at"], row["id"]))
            newest = max((item["epoch"] for item in page), default=0)
            if (
                len(mine) >= want
                and datetime.fromtimestamp(newest, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
                > mine[want - 1]["at"]
            ):
                break  # a later second has begun: nothing older than the ones kept is left on later pages
        found += mine[:want]
    return sorted(found, key=lambda row: (row["at"], row["id"]))[:want]


# The stale-PR find: an open or draft PR whose last activity (else its creation) is at or before the idle line. The
# cursor reads that activity, so a PR is found again only once new activity makes it idle again.
PR_IDLE = (
    "SELECT id, task_id AS task, url, title, state, repo, number, coalesce(activity_at, created_at) AS at "
    "FROM task_links WHERE kind='pr' AND coalesce(state,'') IN ('open','draft') AND {after} "
    "AND coalesce(activity_at, created_at)<=? AND (coalesce(title,'') LIKE ? OR url LIKE ?)",
    "coalesce(activity_at, created_at)",
    "id",
    2,
)


def find(c, auto, source, query, limit, cursor, *, mailboxes=(), skip=(), idle_hours=None):
    """Items from `source` after `cursor` ((time, id): items with the same time are told apart by id, so a page that
    ends among them never skips the rest) whose text has `query` (plain words), oldest first. Mail is read from
    `mailboxes` only, the owner's; `skip` holds ids another run of the automation is still working on."""
    if source == "mail":
        return _find_mail(c, query, limit, cursor, mailboxes, skip)
    sql, at, ident, likes = FIND[source]
    idle = []
    if idle_hours and source == "prs":
        sql, at, ident, likes = PR_IDLE
        idle = [H.shift(H.now(), hours=-int(idle_hours))]
    like = "%" + str(query or "").strip().replace("%", "").replace("_", "") + "%"
    since, last = cursor
    sql = sql.format(after=f"({at}>? OR ({at}=? AND {ident}>?))") + f" ORDER BY {at}, {ident} LIMIT ?"
    args = [
        since,
        since,
        last,
        *idle,
        *[like] * likes,
        int(limit) + len(skip),
    ]
    rows = [dict(r) for r in c.execute(sql, args) if str(r["id"]) not in skip][: int(limit)]
    for row in rows:
        for key in ("content", "snippet"):
            if isinstance(row.get(key), str):
                row[key] = row[key][:MAX_ITEM]
    return rows
