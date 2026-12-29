# pyright: strict
"""A bot's wake about a task on the engine (docs/dev/pipelines-v3.md, "Effects travel with the move").

A wake is a row in `messages` with a `wake_key`: `<task id>:<visit id>:<level>:<try>`. The key is unique, so writing the
same wake twice is one wake. It is written in the same transaction as the move that causes it. The body says what is
missing and the six ways a run may end. A bot has at most one wake queued per task: a second one carries the first's
words before its own, and the first is canceled, so one run starts and nothing said is lost. The wake remembers what
was folded into it (`refs.parts`), so taking one of them back (`cancel`) takes out its words alone.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from . import run_triggers
from . import task_requirements as R
from .execution_retry_facts import CREDIT_REFUSAL_SQL

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
_log = logging.getLogger(__name__)
# run_triggers is untyped: its functions are Any here.
RT: Any = run_triggers

ENDINGS = (
    "Leave the task in one of six states before you stop:\n"
    "1. Done with the stage: what is missing is met, or you moved the task.\n"
    "2. Asking a person: a comment on the task that @mentions them.\n"
    "3. Waiting on a task you filed.\n"
    "4. Snoozed, with a reason, to a date where there is one: only to look again on a date.\n"
    "5. Closed, with a reason.\n"
    "6. Blocked: depends_on #N (`tico task relate <id> depends_on <task>`). You are woken when #N ends. "
    "Never snooze for a block.\n"
    "While your own pull request's checks run, the turn is GitHub's: where the stage also waits for them "
    "(Checks pass), say done first; then stop, and their end wakes you.\n"
    "Anything else counts as stopped early and you are woken again."
)


def _h() -> Any:
    from . import hubdb

    return hubdb


def key(task_id: str, visit_id: str, level: str = "owner", try_n: int = 0) -> str:
    return f"{task_id}:{visit_id}:{level}:{try_n}"


def filed_under(wake_key: str, task_id: str) -> bool:
    """Whether `wake_key` starts with `task_id`, the part `message_task` reads as its run's task."""
    return wake_key.split(":", 1)[0] == task_id


# A routine's or a setup's working instructions for the bot that owns a new task (hubdb.task_create `instructions`):
# they reach the bot through its run, in the wake it starts from, under this line, and never the task's chat. The
# wake's refs carry `instructions: true`, so a later run of the task is given them again (`instructions`).
INSTRUCTIONS = "instructions"
INSTRUCTIONS_HEAD = "Your instructions for this task (from its routine or setup, not from a person):"


def split_instructions(refs: Row | None) -> tuple[Row, str]:
    """A new task's wake refs without its instructions, and the instructions ("" when none)."""
    rest: Row = dict(refs or {})
    text = str(rest.pop(INSTRUCTIONS, "") or "").strip()
    return rest, text


def with_instructions(text: str, instructions: str) -> str:
    """A wake's words with the task's instructions after them."""
    return f"{text}\n\n{INSTRUCTIONS_HEAD}\n{instructions}" if instructions else text


def keep_instructions(conn: "sqlite3.Connection", task: Row, instructions: str) -> str | None:
    """Instructions no wake carried (nobody had the turn yet): a quiet note to the owner bot on the task, in its own
    reads of the room only, which starts no run; its runs are given them (`instructions`)."""
    owner = task.get("owner_id")
    visit: Row = task.get("visit") or {}
    if not instructions or not _h().is_bot(owner) or not visit.get("id"):
        return None
    return add(
        conn,
        task,
        str(owner),
        visit,
        with_instructions(f"{task.get('title') or 'A task'} is yours.", instructions),
        wake_key=f"{task['id']}:{visit['id']}:{INSTRUCTIONS}",
        quiet=True,
        refs={INSTRUCTIONS: True},
    )


def tell(conn: "sqlite3.Connection", task: Row, text: str, *, quiet: bool = True) -> str | None:
    """Tico's further instructions for a task it filed (what editing its description used to do): to an owner bot, a
    note on the task its runs are given (`instructions`), quiet unless asked to wake it; to a person, Tico's message on
    the task's chat. Once per text."""
    H = _h()
    text = str(text or "").strip()
    owner = task.get("owner_id")
    if not text:
        return None
    if not H.is_bot(owner):
        return H.task_comment(conn, H.TICO_ACTOR, task["id"], text, extra_refs={INSTRUCTIONS: True})["id"]
    visit: Row = (
        task.get("visit")
        or H._one(conn, "SELECT * FROM visits WHERE task_id=? AND left_at IS NULL", (task["id"],))
        or {}
    )
    if not visit.get("id"):
        return None
    said = hashlib.sha1(text.encode()).hexdigest()[:12]
    return add(
        conn,
        task,
        str(owner),
        visit,
        with_instructions(f"More on {task.get('title') or 'this task'}.", text),
        wake_key=f"{task['id']}:{visit['id']}:{INSTRUCTIONS}:{said}",
        quiet=quiet,
        refs={INSTRUCTIONS: True},
    )


# A wake whose instructions replace all the task had before (refs `instructions: "all"`): a report Tico files again.
REPLACE = "all"


def replace_refs(text: str) -> Row:
    """The wake refs that give a task `text` as its whole instructions (`instructions`), for H._wake."""
    return {INSTRUCTIONS: REPLACE} if str(text or "").strip() else {}


def instructions(conn: "sqlite3.Connection", task_id: str) -> str:
    """The instructions a task was given (`with_instructions`: made with, and any `tell` since, in order, from the
    newest that replaced them all), "" when none: Tico's own words to its bot, found by the index of
    them (messages_task_instructions)."""
    rows = conn.execute(
        "SELECT body, json_extract(refs, '$.instructions') FROM messages WHERE json_extract(refs, '$.task')=? "
        "AND sender_id='keeper' AND json_extract(refs, '$.instructions') IN (1, 'all') ORDER BY created_at, rowid",
        (task_id,),
    ).fetchall()
    out: list[str] = []
    for row in rows:
        # Tico's message on a person's task (`tell`) is all instructions; a bot's wake carries them under the line.
        _, head, rest = str(row[0] or "").partition(INSTRUCTIONS_HEAD + "\n")
        said = (rest if head else str(row[0] or "")).strip()
        if row[1] == REPLACE:
            out = []
        if said and said not in out:
            out.append(said)
    return "\n\n".join(out)


# A person assignee the task falls to (waiting_on.person_for): its questions and OKs go to them (one sentence).
ASSIGNEE_LINE = "{name} is this task's assignee, so ask them the questions and OKs it needs from a person (--to {to})."


def body(
    conn: "sqlite3.Connection",
    task: Row,
    lead: str = "",
    *,
    to: str | None,
    standings: list[R.Standing] | None = None,
) -> str:
    """What a bot reads when it is woken for a task: the stage, the person's notes on the sign-off that let it in
    (stage_effects.notes_on_the_way_in), what earlier stages handed on (stage_inputs), what is missing, whom to ask (a
    person assignee, while the task falls to them), and how its run may end. Said to `to`, whom it wakes, in words kept
    in the task's thread: a task this one filed is named only as `told` allows, and the pages of the task that filed
    this one only when it is not private. `standings`: task_requirements.standings of this task, when the caller read
    them and has written nothing they are read from since."""
    from . import stage_inputs, task_asks
    from . import waiting_on as W

    stage: Row = task.get("stage") or {}
    pipeline: Row = task.get("pipeline") or {}
    from . import stage_effects

    lines = [lead.strip()] if lead.strip() else []
    lines.append(f"{task.get('title') or 'A task'} is in {stage.get('name', '?')} ({pipeline.get('name', '?')}).")
    # What the person said with the sign-off that let the task in here: theirs, for whoever acts on it next.
    lines.extend(stage_effects.notes_on_the_way_in(conn, task, to=to))
    shown = told(conn, task, to)
    # The repository the work is in, so the bot never has to ask a person which one (a filed Engineering task), or
    # that there is none yet, so it never builds in its own.
    lines += stage_inputs.repository_lines(conn, str(task["id"]), shown)
    handed = stage_inputs.of(conn, task, shown, lambda filer: not _h().task_private(conn, filer))
    if handed:
        lines.append("From earlier stages:")
        lines += stage_inputs.lines(conn, handed)
        if any(entry["kind"] == "pr" and entry.get("url") for entry in handed):
            lines.append(stage_inputs.READ_CHECKS)
        if one := stage_inputs.one_pr(handed):
            lines.append(one)
        lines.append(stage_inputs.IF_MISSING)
    if standings is None:
        standings = R.standings(conn, task)
    fresh = _unreviewed(conn, task, standings)
    if fresh:
        lines.append(f"{fresh} Say so on the page the person OKs.")
    missing = [s for s in standings if not s.met]
    if missing:
        lines.append("Missing to leave this stage:")
        for s in (W.unnamed(each, shown) for each in missing):
            waits = f" Waiting on {s.on}." if s.state == R.WAITING and s.on else ""
            if s.requirement.get("kind") == "ok" and task_asks.hidden_from(conn, to, str(s.requirement["id"])):
                # A bound OK's line and notes are its parties' alone (an approval's exact payment, a reference): the
                # bot woken here, a manager the ladder reached, reads only that it waits.
                lines.append(f"- {task_asks.PRIVATE_LINE}.{waits}")
                continue
            said = s.line if s.line and s.line != s.name else ""
            lines.append(f"- {R.sentences(f'{s.name}: {said}' if said else s.name)}{waits}")
            if R.asked_to_decide(s, to):
                lines.append(f"  {R.decide_commands(str(task['id']), str(s.requirement['id']))}")
            elif R.asked_to_review(s, to):
                lines.append(f"  {R.review_commands(str(task['id']), str(s.requirement['id']))}")
    assignee = task.get("assignee_id")
    if _h().is_human(assignee) and W.person_for(conn, task) == assignee:  # while the task falls to them
        lines.append(ASSIGNEE_LINE.format(name=_h().actor_name(conn, assignee), to=assignee))
    if any(_review_page(s.requirement) for s in missing):
        lines.append(FROM_THE_DIFF)
    lines.append(f"Version {task.get('version')}. Send it with every command on this task.")
    lines.append(ENDINGS)
    return "\n".join(lines)


# A review stage starts from what changed, not from a walk through the repository (token plan item 8).
FROM_THE_DIFF = (
    "Start the review from the diff, the spec and the failing checks. Read more of the repository only where the "
    "diff needs it."
)


def _review_page(requirement: Row) -> bool:
    """A page requirement for a review of the PR's newest commit (Review 1 and 2)."""
    settings: Row = requirement.get("settings") or {}
    return requirement.get("kind") == "page" and bool(settings.get("at_head"))


def _unreviewed(conn: "sqlite3.Connection", task: Row, standings: list[R.Standing]) -> str | None:
    """On a stage where a person OKs a page that is not a review (QA's page), the commits no bot reviewed
    (task_requirements.unreviewed), so the page the bot writes says it. Not when the ask already says it, nor once the
    page is OK'd, nor while the bot that wrote the newest review is here to review them before the person is asked
    (task_requirements._new_commits)."""
    page: list[R.Standing] = []
    for s in standings:
        settings: Row = s.requirement.get("settings") or {}
        if s.requirement.get("kind") != "page" or settings.get("at_head") or s.met:
            continue
        if s.requirement.get("person_id") or R.people_only(s.requirement):
            page.append(s)
    if not page or any(R.NOT_REVIEWED in s.line for s in page) or R.delta_reviewer(conn, task):
        return None
    return R.unreviewed(conn, task)


REVIEW_NEW_LEAD = (
    "Commits were pushed after the reviews. Review only those commits before the person is asked to OK the work."
)


def review_new(conn: "sqlite3.Connection", task_id: str) -> str | None:
    """Wake the bot asked to review the commits pushed after the reviews (task_requirements._new_commits), once per
    newest commits: after Jev looked at the page a person OKs, and after a new commit. Not while it has a live run on
    the task: it sees the ask in `tico task show`. The never-stuck ladder wakes it if this wake is lost."""
    from . import task_engine as E

    row: Row | None = E.task(conn, task_id)
    if not row or row["status"] != "open" or row.get("snooze") or not row.get("visit"):
        return None
    for standing in R.unmet(conn, row):
        who = standing.on
        if not who or not R.asked_to_review(standing, who):
            continue
        if live_run(conn, row, who):
            return None
        heads = ",".join(f"{ref}@{sha[:12]}" for ref, sha in sorted(R.heads_now(conn, row).items()))
        visit = row["visit"]
        wake_key = f"{task_id}:{visit['id']}:review_new:{heads}"
        return add(conn, row, who, visit, body(conn, row, REVIEW_NEW_LEAD, to=who), wake_key=wake_key)
    return None


def told(conn: "sqlite3.Connection", task: Row, to: str | None) -> Callable[[str], bool]:
    """Whether a wake or a note to `to` about open task `task` may name another task (waiting_on.unnamed): the words
    are kept in the task's thread for whoever reads it later, so only one that is not private (task_calls.may_name)."""
    from . import task_calls

    return lambda task_id: task_calls.may_name(conn, task_id)


# What a wake's refs hold that is the engine's or the run's own. A caller's refs never set one, and a folded wake never
# carries one into the wake it folds into.
ENGINE_REFS = (
    "task",
    "wake",
    "visit",
    "level",
    "try",
    "version",
    "quiet",
    "job",
    "trigger",
    "trigger_source",
    "source",
    "purpose",
    "parts",
    "by_run",
    "turn_post",
)


def add(
    conn: "sqlite3.Connection",
    task: Row,
    target: str | None,
    visit: Row,
    text: str,
    *,
    level: str = "owner",
    try_n: int = 0,
    wake_key: str | None = None,
    quiet: bool = False,
    refs: Row | None = None,
    trigger: str | None = None,
    source: str | None = None,
) -> str | None:
    """Wake `target` about `task`, once per key. Returns the message id, or None when this wake was already written or
    there is nobody to tell. A wake still queued for `target` about this task is folded into this one: its words come
    first, what its caller attached comes along, and it is canceled once this one has queued its run. A quiet note
    starts no run and folds nothing. `refs` are a caller's own facts for the run it starts (an automation's run and
    step, the other work to reconcile with): any of them that is the engine's (`ENGINE_REFS`) is dropped, so `quiet`
    and `job` come only from the engine's own state. `trigger` and `source` say what the run is for, where the caller
    knows better than "work a task"."""
    H = _h()
    if not target:
        return None
    wake_key = wake_key or key(task["id"], visit["id"], level, try_n)
    if not filed_under(wake_key, task["id"]):
        # The run's task is read from the key's first part (message_task): a key filed under anything else names a
        # task that is not this one, and its run would be refused at every claim (#240, the "room:" keys). Refused
        # here, so nothing is queued.
        _log.warning("wake refused: key %r is not filed under task %s", wake_key, task["id"])
        return None
    if conn.execute("SELECT 1 FROM messages WHERE wake_key=?", (wake_key,)).fetchone():
        return None
    if not H._actor_exists(conn, target):
        return None
    if not H.task_private_readable(conn, target, task):
        return None  # the engine never adds a reader: who can see a private task does not change
    waiting: list[Any] = []
    carried: Row = {}
    parts: list[Row] = []
    if not quiet and H.is_bot(target):
        waiting = conn.execute(
            "SELECT j.id, m.body, m.refs, m.wake_key FROM messages m CROSS JOIN jobs j ON j.message_id = m.id "
            f"WHERE {_KEY} AND NOT ({_KEY}) AND j.bot_id=? AND j.state='queued' ORDER BY m.created_at, m.rowid",
            (*_range(task["id"]), *_range(f"{task['id']}:background-done"), H.actor_id(target)),
        ).fetchall()
        for found in waiting:
            # What the folded wake's caller attached (a new task's automation run, the work to reconcile with) rides
            # on: the run that starts is still that work. The engine's own facts are this wake's.
            was: Row = H._json(found[2], {}) or {}
            trigger = trigger or (was.get("trigger") if was.get("trigger") != "task_turn" else None)
            source = source or was.get("trigger_source")
            carried.update({name: value for name, value in was.items() if name not in ENGINE_REFS})
            parts += _parts(was, found[3], found[1])
        if parts:
            parts.append({"key": _part_key(wake_key), "text": text})
            text = _joined(parts)
    own: Row = {"task": task["id"], "wake": "task_turn", "visit": visit["id"], "level": level, "try": try_n}
    own["version"] = task.get("version")
    if quiet:
        own["quiet"] = True
    if parts:
        own["parts"] = parts  # what was folded into it, each with its key's digest and its words (`cancel`)
    theirs: Row = {name: value for name, value in (refs or {}).items() if name not in ENGINE_REFS}
    if not theirs.get("wake_batch"):
        carried.pop("wake_batch", None)  # a wake that is not batchable is not held for what it folded (wake_presets)
    if not theirs.get("release"):
        # Nor is a task's turn held by a routine run's release policy it folded: a turn in a pipeline is never held.
        carried.pop("release", None)
        carried.pop("release_kind", None)
    stamped: Row = RT.stamp({**carried, **theirs, **own}, trigger or "task_turn", source)
    # A bot's wake is a run notice in its own session on the task (hubdb.session_stamp); a person's is unstamped.
    with H.session_of(target if H.is_bot(target) else None, H.TICO_ACTOR):
        message = H._write_message(
            conn,
            H.TICO_ACTOR,
            target,
            text,
            H.conversation(conn, task["conversation_id"]),
            "notice",
            stamped,
            None,
            None,
        )
    if not message:
        return None
    # `job` marks a wake that queued a run, so a wake whose job later went missing reads as lost (`lost`); one to a bot
    # that reads its own inbox never had a job.
    job = conn.execute("SELECT 1 FROM jobs WHERE message_id=?", (message["id"],)).fetchone() is not None
    if job:
        conn.execute(
            "UPDATE messages SET wake_key=?, refs=json_set(COALESCE(refs, '{}'), '$.job', json('true')) WHERE id=?",
            (wake_key, message["id"]),
        )
        for found in waiting:  # folded into this one
            conn.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (found[0],))
    else:
        # It queued no run (a rule held it): the wakes it would have folded stay queued, so the bot is still woken.
        conn.execute("UPDATE messages SET wake_key=? WHERE id=?", (wake_key, message["id"]))
    return message["id"]


def ask(conn: "sqlite3.Connection", task: Row, requirement: Row | None, who: str | None = None) -> str | None:
    """Wake the bot an ask on this task names (an OK or an answer), once per ask and visit, keyed
    `<task>:<visit>:ask:<requirement>`: an ask added to the visit, or one the task's stage has (it holds for every
    visit of the stage). Only while that bot has a turn on the task (`waiting_on.turns`), so never while a person has
    it or it is snoozed. `who` is the bot the task waits on for it, when the requirement names nobody itself. A task
    entering a stage wakes each bot a stage's ask names beside the bot with the turn (task_engine._wake_turn); the
    never-stuck check calls this again for a bot that has a turn and was never woken for its ask: the ask it got while
    a person had the task reaches it once a person acts."""
    from . import waiting_on as W

    H = _h()
    visit: Row = task.get("visit") or {}
    if not requirement or requirement.get("withdrawn_at"):
        return None
    staged = requirement.get("stage_id")
    if (staged or requirement.get("visit_id")) != (task["stage"]["id"] if staged else visit.get("id")):
        return None
    bot = requirement.get("person_id") or who
    if not H.is_bot(bot) or task.get("status") != "open" or task.get("snooze") or bot not in W.turns(conn, task):
        return None
    line = requirement.get("line") or ""
    lead = (
        f"You are asked: {line}" if staged else f"{H.actor_name(conn, requirement.get('added_by_id'))} asks you: {line}"
    )
    return add(
        conn,
        task,
        bot,
        visit,
        body(conn, task, lead, to=bot),
        wake_key=f"{task['id']}:{visit['id']}:ask:{requirement['id']}",
    )


# Why a bot cannot run, as the rest of a sentence about it: "Builder has no computer". The never-stuck check reads this
# before it wakes anyone, and `waiting_on` shows the task as Paused with the cause. Every cause is a read of saved state:
# nothing here asks a computer. The three in COMPANY_WIDE stop every bot they touch and are whole sentences.
STATE_CAUSES = {"paused": "is paused", "quarantined": "is quarantined", "planned": "has not started yet"}
# A planned bot Agent Ops is still setting up (its setup task is open, or its go-live waits for the repository): its
# tasks start by themselves once it is live (backend/setup_live.py).
BEING_SET_UP = "is still being set up"
# An active bot whose onboarding a person has not marked complete takes no task (backend/lifecycle.py).
ONBOARDING = "is still onboarding: a person above it marks its onboarding complete"
REMOVED = "was removed"
NO_COMPUTER = "has no computer"
# A bot of a Tico Cloud company waits for its cloud machine's computer instead (backend/cloud_machines.py `coming`): on
# its way by itself (nobody is asked), or failed (a person replaces it in Settings > Computers). `cause_line` names the
# machine in place of CLOUD_WORDS.
CLOUD_WORDS = "its cloud computer"
CLOUD_STARTING = "is waiting for its cloud computer to start"
CLOUD_FAILED = "can't run: its cloud computer didn't start"
RUNS_FAILING = "keeps failing its runs"
RUNAWAY = "was stopped for starting too many runs"
USAGE_LIMIT = "is at its usage limit"
LOGIN = "has a login to reconnect"
# One task's turn, held by the plan it is paid by for another reason than a usage limit (`shown_cause`). The plan's name
# is a person's own label, so neither says it.
PAYER_WAIT = "can't use its Paid by plan for this turn now"
PAYER_UPDATE = "can't use its Paid by plan for this turn until its computer is updated"
TURN_CAUSES = {"payer_wait": PAYER_WAIT, "payer_update": PAYER_UPDATE, "sign_in": LOGIN}
COMPANY_PAUSED = "The company is paused"
CLOUD_LOCKED = "Tico Cloud is locked"
OUT_OF_CREDIT = "Tico Cloud is out of credit"
COMPANY_WIDE = (COMPANY_PAUSED, CLOUD_LOCKED, OUT_OF_CREDIT)
# A bot that runs again by itself with nobody asked: its cloud machine is on its way, or its usage limit resets.
STARTS_BY_ITSELF = (CLOUD_STARTING, USAGE_LIMIT)
# Each hold that stops a bot (backend/holds.py STOPS) as its cause.
HOLD_CAUSES = {
    "paused": STATE_CAUSES["paused"],
    "quarantined": STATE_CAUSES["quarantined"],
    "company_paused": COMPANY_PAUSED,
    "cloud_locked": CLOUD_LOCKED,
    "run_hold": RUNS_FAILING,  # held until a try completes or a person releases it (backend/run_failures.py)
    "runaway": RUNAWAY,  # held until a person releases it or raises its runaway limit (backend/turn_budgets.py)
    "cooling_off": USAGE_LIMIT,  # its login is held until its reset, then one probe (backend/login_holds.py)
}


def cause_line(conn: "sqlite3.Connection", actor: str | None, cause: str) -> str:
    """A cause from `cannot_run` as one sentence: "Builder has no computer", "Tico Cloud is locked"."""
    if cause in COMPANY_WIDE:
        return cause
    if cause in (CLOUD_STARTING, CLOUD_FAILED):
        from . import cloud_machines

        machine = cloud_machines.coming(conn, str(_h().actor_id(actor)))
        if machine:
            cause = cause.replace(CLOUD_WORDS, machine["label"])
    return f"{_h().actor_name(conn, actor)} {cause}"


# Where a person sees, or fixes, what keeps a bot from running: a page of the app, for a link beside the line.
COMPUTERS_PAGE = "#/settings/computers"
PROVIDERS_PAGE = "#/settings/providers"
BILLING_PAGE = "#/settings/billing"
CAUSE_PAGES = {
    NO_COMPUTER: COMPUTERS_PAGE,
    CLOUD_STARTING: COMPUTERS_PAGE,
    CLOUD_FAILED: COMPUTERS_PAGE,
    OUT_OF_CREDIT: BILLING_PAGE,
    CLOUD_LOCKED: BILLING_PAGE,
    PAYER_WAIT: PROVIDERS_PAGE,
    PAYER_UPDATE: COMPUTERS_PAGE,
}


def cause_href(cause: str | None) -> str | None:
    """The page for a cause from `cannot_run` or `shown_cause` (CAUSE_PAGES), or None."""
    return CAUSE_PAGES.get(cause or "")


def cannot_run(conn: "sqlite3.Connection", actor: str | None, seen: dict[str, str | None] | None = None) -> str | None:
    """Why this bot cannot run now, in a few words, or None when it can. A paused bot's tasks say Paused and carry on
    by themselves when it can run again; nobody is woken meanwhile. `seen` keeps each bot's answer for one pass."""
    H = _h()
    if not H.is_bot(actor):
        return None
    bot: str = H.actor_id(actor)
    if seen is not None and bot in seen:
        return seen[bot]
    cause = _cause(conn, bot)
    if seen is not None:
        seen[bot] = cause
    return cause


def shown_cause(
    conn: "sqlite3.Connection", task_id: str, actor: str | None, seen: dict[str, str | None] | None = None
) -> str | None:
    """`cannot_run` as this one task shows it. A usage limit is the login's that the agent's next turn would use, and
    the agent's turn on this task can be running already, or be queued on another plan or model (a check): the task then
    shows what else stops the agent or that turn, or None. So too the other way round: an agent with room can have a
    turn queued on a plan that is held. Only for what a reader is shown: whether to wake the agent
    or give it work stays `cannot_run`'s."""
    cause = cannot_run(conn, actor, seen)
    if cause not in (None, USAGE_LIMIT) or not _h().is_bot(actor):
        return cause
    from . import queue_refusals, task_reads

    bot = str(_h().actor_id(actor))
    held: str | None = cast("Any", queue_refusals).task_hold(conn, bot, task_id, limited=cause is not None)
    if held and task_reads.live_runs(conn, {task_id: bot}):
        held = None
    if held == "cooling_off":
        return USAGE_LIMIT
    if cause is None:
        return TURN_CAUSES.get(held or "")
    return _cause(conn, bot, usage_limit=False) or TURN_CAUSES.get(held or "")


def prime_shown(conn: "sqlite3.Connection", tasks: "Mapping[str, Row]") -> None:
    """Read what `shown_cause` asks of these tasks' owners' queued turns there, together: a list asks it of each task."""
    from . import queue_refusals

    H = _h()
    owners = {tid: str(H.actor_id(row["owner_id"])) for tid, row in tasks.items() if H.is_bot(row.get("owner_id"))}
    if owners:
        cast("Any", queue_refusals).prime_task_holds(conn, owners)


def _cause(conn: "sqlite3.Connection", bot: str, usage_limit: bool = True) -> str | None:
    """`cannot_run` for one bot; without `usage_limit`, what else stops it."""
    from . import (
        bot_settings,
        cloud_access,
        gateway_connection,
        harnesses,
        holds,
        reconnects,
        setup_live,
        statuses,
    )

    row = _read(conn, _BOT_STATE, (bot,))
    if not row:
        return REMOVED
    state = row[0] or "active"
    if state == "planned" and cast("Any", setup_live).being_set_up(conn, bot):
        return BEING_SET_UP
    if state not in ("active", "paused", "quarantined"):
        return STATE_CAUSES.get(state, f"is {state}")
    # A hold that stops the bot: its own pause or quarantine, the company's pause, a locked Tico Cloud company, its
    # failed runs, its run budget, or its login's usage limit (backend/holds.py, the claim's own answer).
    stops = holds.STOPS if usage_limit else tuple(kind for kind in holds.STOPS if kind != holds.USAGE_LIMIT)
    if kind := holds.why(conn, bot, kinds=stops):
        return HOLD_CAUSES[kind]
    # These modules are untyped: what they return is Any here.
    cloud: Any = cloud_access
    config: Row = cast("Any", bot_settings).read_in_snapshot(conn, bot) or {}
    if cloud.frozen(conn) and cast("Any", gateway_connection).is_tico(config.get("model")):
        return OUT_OF_CREDIT  # a bot on its own subscription or keys still runs
    kinds: Any = harnesses
    if kinds.resolve_harness(config) not in kinds.EXTERNAL_HARNESSES:
        # A computer that is offline is not a cause: a cloud computer sleeps until work is queued for it.
        placed = _read(conn, _PLACED, (bot,))
        if not placed or placed[0]:
            return _computer_cause(conn, bot) if not placed else NO_COMPUTER
    onboarding = _read(conn, _ONBOARDING, (bot,))
    if onboarding and cast("Any", statuses).is_parked(onboarding[0] or ""):
        return ONBOARDING
    if cast("Any", reconnects).bot_open(conn, bot, "login:"):
        return LOGIN  # its computer's sign-in was refused: a person reconnects it (backend/reconnects.py)
    return None


def _computer_cause(conn: "sqlite3.Connection", bot: str) -> str:
    """A bot on no computer: on a Tico Cloud company, what its cloud machine is doing (`cloud_machines.coming`), else
    NO_COMPUTER. A machine that cannot start while the company is out of credit is the company's cause."""
    from . import cloud_machines

    machine = cast("Any", cloud_machines).coming(conn, bot)
    if not machine:
        return NO_COMPUTER
    if machine["status"] == "out_of_credit":
        return OUT_OF_CREDIT
    return CLOUD_FAILED if machine["status"] == "failed" else CLOUD_STARTING


# `_cause`'s reads of one bot, kept for the snapshot (`_read`); `prime_bots` reads them for many bots at once.
_BOT_STATE = "SELECT state FROM bots WHERE id=?"  # holds.STATE_SQL, so one read serves both
_PLACED = "SELECT r.revoked_at FROM assignments a JOIN runners r ON r.id = a.runner_id WHERE a.bot=?"
_ONBOARDING = "SELECT onboarding_state FROM bot_config WHERE bot=?"


_PRIMED = ("task_wakes.prime_bots",)  # the snapshot's bots primed so far


def prime_bots(conn: "sqlite3.Connection", actors: Collection[str | None]) -> None:
    """Read what `cannot_run` asks of each of these bots (its state, its settings, its computer, its run back-off and
    budget holds, its sign-in cards) in a few statements for all of them, and keep it in the snapshot's read
    cache: a pass over many tasks then asks "can this bot run" for each bot without reading it again. Nothing without a
    read cache."""
    from . import bot_settings, holds, read_cache, reconnects

    RC: Any = read_cache
    H = _h()
    values: Any = RC.cache(conn)
    if values is None:
        return
    # A bot primed already in this snapshot is not read again: a build primes its bots from several places.
    primed: set[str] = values.setdefault(_PRIMED, set())
    bots = sorted({str(H.actor_id(a)) for a in actors if H.is_bot(a)} - primed)
    if not bots:
        return
    primed.update(bots)
    listed = (json.dumps(bots),)
    states = {
        str(r[0]): r
        for r in conn.execute("SELECT id, state FROM bots WHERE id IN (SELECT value FROM json_each(?))", listed)
    }
    RC.prime(conn, _BOT_STATE, {(b,): ((states[b][1],) if b in states else None) for b in bots})
    settings = {
        str(r["bot_id"]): r
        for r in conn.execute("SELECT * FROM bot_settings WHERE bot_id IN (SELECT value FROM json_each(?))", listed)
    }
    RC.prime(conn, cast("Any", bot_settings).ROW_SQL_ONE, {(b,): settings.get(b) for b in bots})
    placed: dict[str, Any] = {}
    for r in conn.execute(
        "SELECT a.bot, r.revoked_at FROM assignments a JOIN runners r ON r.id = a.runner_id "
        "WHERE a.bot IN (SELECT value FROM json_each(?))",
        listed,
    ):
        placed.setdefault(str(r[0]), (r[1],))
    RC.prime(conn, _PLACED, {(b,): placed.get(b) for b in bots})
    onboarding = {
        str(r["bot"]): RC.one_col("onboarding_state", r["onboarding_state"])
        for r in conn.execute(
            "SELECT onboarding_state, bot FROM bot_config WHERE bot IN (SELECT value FROM json_each(?))", listed
        )
    }
    RC.prime(conn, _ONBOARDING, {(b,): onboarding.get(b) for b in bots})
    # Most bots have no failed-runs or budget hold: the miss is kept too, or each would be read again.
    holds.prime(conn, holds.FAILING, "bot", bots)
    holds.prime(conn, holds.RUNAWAY, "bot", bots)
    cast("Any", reconnects).prime_open(conn, bots, "login:")
    # A bot on no computer: the cloud machine it waits for (`_computer_cause`).
    from . import cloud_machines

    cast("Any", cloud_machines).prime_rows(conn, [b for b in bots if placed.get(b) is None])


# A bot that can run may still be held on one task: its turn asked for a worktree it has no room for (D12). The wait
# wakes the task once the worktree is ready (backend/worktree_waits.py), so until then it is Paused, not the bot's turn.
WORKTREE_WAITING = "is waiting for a free worktree"
WORKTREE_RESERVED = "is waiting for its worktree to be set up"
# Or a run of it on the task stopped partway after it may have acted (its job is `uncertain`), and Tico holds the task's
# work until someone runs it again or leaves it (`POST jobs/{id}/reconcile`; execution.auto_reconcile resumes a safe one
# by itself, and hands the rest to Agent Ops with `job.held`). From the moment it stops the bot claims nothing more on the
# task (execution.unfenced_sql), so it is Paused, not the bot's turn: never a silent hold (Nov 12: a Codex reviewer
# stopped partway and its task still said it was the reviewer's turn for the 15 minutes before `job.held`).
RUN_HELD = "stopped partway: waiting on a person to run it again"
# Or its computer handed back its runs on the task before starting them, run_diagnostics.SAME times for the same reason,
# and Agent Ops has a task to find why (bot_stops.cant_start). Paused until Agent Ops closes it: never a silent "Queued" loop.
CANT_START = "can't start its runs here: Agent Ops is checking why"
# Or a refusal-count quarantine holds it on this task alone (backend/task_quarantine.py): it lifts after the cooldown,
# or when a person clears the quarantine.
TASK_QUARANTINED = "is quarantined on this task"
# Or its claim could not start its run on the task and holds that run for a wait (bot_stops.hold_job): Tico tries it
# again by itself, and the operator already has the item about it.
CLAIM_HELD = "couldn't start its run here: Tico tries it again"
# Each hold on the bot's work on one task (backend/holds.py ON_TASK) as its cause. None asks a person: Agent Ops has the
# first, and the others lift by themselves (`ENDS_BY_ITSELF`, which Needs you leaves out).
# Or a rate limit deferred its run on the task (backend/limits.py): it starts by itself when the window has room.
RATE_LIMITED = "is paused by a rate limit: its run starts by itself"
TASK_HOLD_CAUSES = {
    "cant_start": CANT_START,
    "task_quarantine": TASK_QUARANTINED,
    "claim_held": CLAIM_HELD,
    "rate_limited": RATE_LIMITED,
}
ENDS_BY_ITSELF = tuple(TASK_HOLD_CAUSES.values())


def task_cause(
    conn: "sqlite3.Connection", task_id: str, actor: str | None, waits: dict[str, str] | None = None
) -> str | None:
    """Why this bot cannot run on this task though it can run: a run of it on the task held for a check, a hold on its
    work on the task (backend/holds.py ON_TASK), an open worktree wait of this task's, or None. `waits` is
    `worktree_holds` read once for a pass over many tasks."""
    H = _h()
    if not H.is_bot(actor):
        return None
    held = _read(conn, _held_runs_sql(), (task_id,))
    if held and held[0] and str(H.actor_id(actor)) in str(held[0]).split(","):
        return RUN_HELD
    from . import holds

    if kind := holds.why(conn, str(H.actor_id(actor)), kinds=holds.ON_TASK, task_id=task_id):
        return TASK_HOLD_CAUSES[kind]
    if waits is None:
        from . import worktree_waits

        held = _read(conn, _TASK_WAIT, (task_id,)) if cast("Any", worktree_waits)._exists(conn) else None
        state = held[0] if held else None
    else:
        state = waits.get(task_id)
    return None if state is None else WORKTREE_RESERVED if state == "reserved" else WORKTREE_WAITING


def _held_runs_sql(many: bool = False) -> str:
    """The bots (slugs, comma-joined) with a run held on one task (`RUN_HELD`): a job still uncertain that nobody has
    chosen for yet (no `job_recovery` for its try; a saved choice waits only for its lane, and runs by itself). With
    `many`, (task, bots) for every task that has one. Few rows: jobs_uncertain holds only those."""
    task = str(_h().MESSAGE_TASK_SQL).replace("cv.", "uc.")
    return (
        f"SELECT {task + ', ' if many else ''}group_concat(DISTINCT u.bot_id) FROM jobs u "
        "JOIN messages m ON m.id = u.message_id JOIN conversations uc ON uc.id = m.conversation_id "
        "WHERE u.state = 'uncertain' AND NOT EXISTS (SELECT 1 FROM job_recovery r WHERE r.job_id = u.id AND "
        f"r.attempt_id IS u.attempt_id) {'GROUP BY 1' if many else f'AND {task} = ?'}"
    )


# One task's open worktree wait ("waiting" before "reserved"), as `worktree_holds` reads them for many.
_TASK_WAIT = "SELECT max(state) FROM worktree_waits WHERE state IN ('waiting','reserved') AND task_id=?"


def worktree_holds(conn: "sqlite3.Connection", task_ids: Collection[str] | None = None) -> dict[str, str]:
    """Task id -> state of its open worktree wait ("waiting" before "reserved": one still waiting for room says so).
    Every task's with no `task_ids`. One read; none when the table was never made."""
    from . import worktree_waits

    if not cast("Any", worktree_waits)._exists(conn):
        return {}
    sql = "SELECT task_id, max(state) FROM worktree_waits WHERE state IN ('waiting','reserved')"
    if task_ids is None:
        rows = conn.execute(sql + " GROUP BY task_id").fetchall()
    else:
        listed = json.dumps(list(task_ids))
        rows = conn.execute(
            sql + " AND task_id IN (SELECT value FROM json_each(?)) GROUP BY task_id", (listed,)
        ).fetchall()
    return {str(task): str(state) for task, state in rows}


class LiveBots(set[str]):
    """`live_bots`: the bots (slugs) with a live run, and for each the tasks its live runs name (`tasks`)."""

    tasks: dict[str, set[str]]


def live_bots(conn: "sqlite3.Connection", now: str | None = None) -> LiveBots:
    """The bots (slugs) with a live run on any task: one read, on the index of active runs (one_active_attempt_per_lane).
    The same read keeps, for each bot, the tasks its live runs name (`attempts.task_id`), from any conversation: a
    schedule's notice in the bot's own chat is still a run on its task. The never-stuck pass reads it once and hands it
    to `live_run`, which then reads nothing for any other bot. A pass starts no run, so the set holds for the whole
    pass; a run that ends during it only makes `live_run` read again."""
    H = _h()
    live = LiveBots()
    live.tasks = {}
    for bot, task_id in conn.execute(
        "SELECT j.bot_id, a.task_id FROM attempts a JOIN jobs j ON j.id=a.job_id AND j.attempt_id=a.id "
        "WHERE a.state IN ('leased','running') AND j.state=a.state AND a.lease_until > ?",
        (now or H.now(),),
    ).fetchall():
        live.add(str(bot))
        if task_id:
            live.tasks.setdefault(str(bot), set()).add(str(task_id))
    return live


def live_run(
    conn: "sqlite3.Connection",
    task: Row,
    actor: str | None,
    now: str | None = None,
    live: Collection[str] | None = None,
) -> bool:
    """This bot has a run on this task whose computer still checks in. A run is live only while its lease is renewed
    (every 90 seconds at most): one that is held, cut off or lost is over. `live` is `live_bots` read at the same
    `now`: a bot not in it has no live run on any task. A run is on the task as `_ON_TASK` says: a run in the task's
    conversation counts only when it names no task and no other open task has that conversation, so a run on another
    task there never hides this one's lost wake."""
    H = _h()
    if not H.is_bot(actor):
        return False
    if live is not None and H.actor_id(actor) not in live:
        return False
    if task["id"] in getattr(live, "tasks", {}).get(H.actor_id(actor), ()):
        return True  # a live run that names this task, from any conversation
    on_task = _on_task(conn, task)
    return bool(
        conn.execute(
            "SELECT 1 FROM (SELECT m.id FROM messages m WHERE "
            f"{_KEY} UNION SELECT id FROM messages WHERE conversation_id = ? "
            "UNION SELECT r.message_id FROM attempts t JOIN jobs r ON r.id = t.job_id WHERE t.task_id = ? "
            "AND t.state IN ('leased', 'running')) w "
            "CROSS JOIN jobs j ON j.message_id = w.id JOIN attempts a ON a.id = j.attempt_id "
            "JOIN jobs owner ON owner.id=a.job_id AND owner.attempt_id=a.id AND owner.state=a.state "
            "JOIN messages m ON m.id = w.id "
            "WHERE j.bot_id=? AND a.state IN ('leased', 'running') AND a.lease_until > ? "
            "AND (j.id=owner.id OR j.state='input') "
            f"AND {_ON_TASK_ROW} LIMIT 1",
            (
                *_range(task["id"]),
                on_task[-1] if on_task[-2] else "",  # the conversation's messages, only when it is this task's alone
                task["id"],  # and the runs that name this task, from any conversation
                H.actor_id(actor),
                now or H.now(),
                *on_task,
            ),
        ).fetchone()
    )


# The runs (attempts `a`) and the message each ran on (`m`), and which of them are on one task: the attempt or its
# message names the task (the attempt's task, the wake's key, the message's task), or, when neither names any task, the
# message is in the task's conversation and no other open task has that conversation. Bound by `_on_task`.
_RUNS = (
    "FROM attempts a LEFT JOIN jobs j ON j.id = a.job_id LEFT JOIN messages m ON m.id = COALESCE(a.message_id, "
    "j.message_id) "
)


# `_ON_TASK` asked of one run row (`a` and its message `m`): what `live_run` checks of the few live runs it finds.
_ON_TASK_ROW = (
    "(a.task_id = ? OR (m.wake_key >= ? AND m.wake_key < ?) OR json_extract(m.refs, '$.task') = ? OR (? AND a.task_id "
    "IS NULL AND m.wake_key IS NULL AND json_extract(m.refs, '$.task') IS NULL AND m.conversation_id = ?))"
)


def _runs_of(k: str) -> str:
    """The runs on each task of the table `k` (columns t, lo, hi, t2, alone, conv: what `_on_task` gives) as rows
    (t, rid): the attempt's rowid. One indexed lookup for each way a run is on a task (`_RUNS`): the attempt names the
    task (attempts_task), or the message it ran on, its own or its job's, has the task's wake key (messages_wake_key)
    or names the task in its refs (messages_refs_task), or, naming no task, is in the task's conversation while no other
    open task has it (messages_conversation). Each finds the task's own runs, never every run of the bot: asked as one
    condition joined across the three tables (an OR), SQLite read every run of the bot for each task, and a pass over
    10,000 tasks took 148 s."""
    named = "json_extract(y.refs, '$.task')"
    ways = (
        f"y.wake_key >= {k}.lo AND y.wake_key < {k}.hi",
        f"{named} = {k}.t2 AND {named} IS NOT NULL",
        f"{k}.alone AND y.conversation_id = {k}.conv AND y.wake_key IS NULL AND {named} IS NULL",
    )
    # CROSS JOIN keeps this order (task, message, job, run), and `+` keeps a test for "names none" off an index: else
    # SQLite may start from every run with no message or no task.
    alone = " AND +x.task_id IS NULL"
    out = [f"SELECT {k}.t AS t, x.rowid AS rid FROM {k} CROSS JOIN attempts x ON x.task_id = {k}.t"]
    for n, way in enumerate(ways):
        extra = alone if n == 2 else ""
        found = f"SELECT {k}.t, x.rowid FROM {k} CROSS JOIN messages y ON {way} CROSS JOIN "
        out.append(f"{found}attempts x ON x.message_id = y.id{extra}")
        out.append(
            f"{found}jobs z ON z.message_id = y.id CROSS JOIN attempts x ON x.job_id = z.id AND +x.message_id IS NULL{extra}"
        )
    return " UNION ".join(out)


# A run (`a`) is on the task: bound by `_on_task`'s six values.
_ON_TASK = (
    f"a.rowid IN (WITH p(t, lo, hi, t2, alone, conv) AS (SELECT ?, ?, ?, ?, ?, ?) SELECT rid FROM ({_runs_of('p')}))"
)
# How many other open tasks share a task's conversation (`_on_task`).
_SHARING = "SELECT COUNT(*) FROM tasks WHERE conversation_id=? AND status='open' AND id<>?"


def _on_task(conn: "sqlite3.Connection", task: Row) -> tuple[object, ...]:
    """The values `_ON_TASK` takes for this task."""
    conversation = task.get("conversation_id") or ""
    sharing = _read(conn, _SHARING, (conversation, task["id"]))
    alone = bool(conversation) and not (sharing and sharing[0])
    return (task["id"], *_range(task["id"]), task["id"], 1 if alone else 0, conversation)


def last_run(conn: "sqlite3.Connection", task: Row, actor: str | None, *, ended: bool = False) -> Row | None:
    """This bot's newest run on this task that started: its `state` and when it ended (`finished_at`). None when it
    never ran for it. A lease that never started is no run. `ended`: the newest that has also ended, past one still
    going (the run header's "changes since your last run")."""
    H = _h()
    if not H.is_bot(actor):
        return None
    found = _read(conn, _LAST_ENDED if ended else _LAST_RUN, (H.actor_id(actor), *_on_task(conn, task)))
    return {"state": found[0], "finished_at": found[1]} if found else None


_LAST_RUN = (
    f"SELECT a.state, a.finished_at {_RUNS}WHERE +a.bot_id=? AND a.started_at IS NOT NULL AND {_ON_TASK} "
    "ORDER BY a.rowid DESC LIMIT 1"
)
_LAST_ENDED = _LAST_RUN.replace("a.started_at IS NOT NULL", "a.started_at IS NOT NULL AND a.finished_at IS NOT NULL")


def background_pending(conn: "sqlite3.Connection", task: Row, actor: str, at: str) -> bool:
    """The bot's latest task turn left watched commands whose runner has yet to report completion."""
    H = _h()
    return (
        _read(
            conn,
            "SELECT 1 FROM (SELECT id FROM attempts WHERE task_id=? AND bot_id=? AND started_at>=? "
            "ORDER BY rowid DESC LIMIT 1) a JOIN attempt_events e ON e.attempt_id=a.id AND e.kind='diagnostic' "
            "WHERE json_extract(e.payload,'$.background_wait.kept')>0 "
            "AND json_extract(e.payload,'$.background_wait.until')>unixepoch(?) "
            "AND NOT EXISTS (SELECT 1 FROM events WHERE action='attempt.background-done' AND target=a.id) LIMIT 1",
            (task["id"], H.actor_id(actor), task["visit"]["entered_at"], at),
        )
        is not None
    )


def _since(task: Row) -> int:
    """Where the task's visit last changed, by order: the newest messages row there was then
    (`visits.last_change_message`, written by a trigger whenever `last_change_at` is). A wake with a larger rowid came
    after the change, whatever the clock said when it was written."""
    visit: Row = task.get("visit") or {}
    return int(visit.get("last_change_message") or 0)


def started(conn: "sqlite3.Connection", attempt: str) -> None:
    """A run started: it takes the next start in order (`run_starts`), in the transaction that marks it started."""
    conn.execute("INSERT OR IGNORE INTO run_starts (attempt_id) VALUES (?)", (attempt,))


@dataclass(frozen=True)
class Admit:
    """The run may start. `task_id`: the task on the engine it is about (charged `task.auto_run` at the claim), None
    for a run about no such task. `person`: a person typed the message themselves."""

    task_id: str | None = None
    person: bool = False


@dataclass(frozen=True)
class Defer:
    """The run waits for a rate limit (backend/limits.py): its job is held until `until`, never canceled."""

    reason: str
    until: str


@dataclass(frozen=True)
class Refuse:
    """The engine holds the run: its queued job is canceled. `task_id` is the task it was about."""

    reason: str
    task_id: str | None = None


Decision = Admit | Defer | Refuse
ENDED_NOTE = "Arrived after this task ended"


def may_start(conn: "sqlite3.Connection", message: str | Row, attempt: str | None = None) -> bool:
    """Whether a queued run about a task may start now (`may_start_decision` is Admit)."""
    return isinstance(may_start_decision(conn, message, attempt), Admit)


def may_start_decision(conn: "sqlite3.Connection", message: str | Row, attempt: str | None = None) -> Admit | Refuse:
    """Whether a queued run about a task may start now. The claim of a job calls it in its write transaction before it
    leases the run, and the start of that run calls it again (`attempt`: that run's own lease is not counted as one
    about to start). `message` is the job's message, by id (a job's id is its message's) or as a row.

    Every automatic start tied to a task on the engine is held: the engine's wakes, and any other message a person did
    not write (a scheduled occurrence's notice, a CI nudge, a task's news), retries included. Such a run may start only
    while the task is open and not snoozed, and while its bot has a turn on it (`waiting_on.turns`; a stage rule's tell
    to the owner bot, `STAGE_RULE`, a Monitor's wake of it, `MONITOR`, and the owner's wake that what it filed ended,
    `FILED`, need none). How many runs a task gets is the claim's `task.auto_run` limit (backend/limits.py), which
    defers a run, never drops it. An engine wake must also be about the task's open visit. When the claim's run is held its queued job is canceled, here,
    and a message that came after the task ended says so once a day in the task's history (`ended_note`). Admit for a
    person's own message (their words always get an answer) and anything about no task on the engine. A message in a
    person's name they did not type themselves (the Assistant, Agent Ops, a token: hubdb.delegated) gets past a snooze,
    a closed task and the turns, as theirs would; it is still charged to `task.auto_run` and `bot.run`. A quiet message is held like any other once it has a job. The rate limits are the claim's to charge
    (turn_budgets.charge): this answers only whether the engine wants the run."""
    from . import task_engine as E

    H = _h()
    message_id = message if isinstance(message, str) else str(message.get("message_id") or message.get("id") or "")
    found = conn.execute(
        "SELECT m.wake_key, m.recipient_id, m.refs, m.sender_id, c.task_id, m.created_at FROM messages m "
        "LEFT JOIN conversations c ON c.id = m.conversation_id WHERE m.id=?",
        (message_id,),
    ).fetchone()
    if not found:
        return Admit()
    refs: Row = H._json(found[2], {}) or {}
    # Quiet only keeps a message from queueing a run: a job that exists anyway (a deferred delivery's deadline) is held
    # like any other.
    said = {"sender_id": found[3], "refs": refs}
    if H.typed_by_person(said):
        named = message_task(conn, message_id)
        return Admit(named if named and E.task(conn, named) else None, person=True)
    if found[3] == H.TICO_ACTOR and refs.get("command") and refs.get("goal_action") == "clear":
        # The server's "/goal clear" (chat_goals.clear_task_goal) does no work on the task: it stops the harness
        # pursuing a task goal that ended, so it reaches the old owner's session even when the task is no longer
        # theirs. Only the server's own: refs a bot sends are not trusted to skip the hold.
        return Admit()
    parts = str(found[0] or "").split(":")
    task = E.task(conn, parts[0]) if found[0] else None
    if task is None:
        named = message_task(conn, message_id)
        task = E.task(conn, named) if named else None
    if task is None:
        return Admit()  # about no task on the engine: not the engine's to hold
    visit: Row = task.get("visit") or {}
    if refs.get("wake") == "task_turn" and refs.get("visit") != visit.get("id"):
        allowed = False
    else:
        kind = parts[2] if found[0] and task["id"] == parts[0] and len(parts) > 2 else ""
        if found[3] == H.TICO_ACTOR and refs.get("monitor") and refs.get("monitor_action") == "tell_manager":
            kind = MONITOR_MANAGER  # only the server writes as Tico, so the refs are its own
        elif found[3] == H.TICO_ACTOR and kind == "quiet" and refs.get("monitor") == "quiet":
            kind = QUIET_MANAGER  # only the server writes as Tico, so the quiet-floor escalation is its own
        allowed = _may_start(conn, task, str(found[1] or ""), kind, attempt, H.in_person_name(said))
    if allowed:
        return Admit(str(task["id"]))
    ended = task["status"] in ("done", "closed")
    if attempt is None:  # a leased run's job is queued no more, and its computer's renewals ask this from a read
        conn.execute("UPDATE jobs SET state='canceled' WHERE message_id=? AND state='queued'", (message_id,))
        if ended:
            arrived_after_end(conn, task, str(found[5] or ""))
    return Refuse("task_ended" if ended else "no_turn", str(task["id"]))


def may_carry(conn: "sqlite3.Connection", thread: Row, source: Row, bot: str) -> bool:
    """Whether Tico's carrier of `source` (threads._carrier), written now in `thread`, could start `bot`'s run: what the
    claim will ask of it, before it is written. The claim drops one in the conversation of a task that ended
    (execution.obsolete_notices_sql) and one about a task the engine holds it back from (`may_start_decision`)."""
    from . import task_engine as E

    if thread.get("task_id"):
        ended = "SELECT 1 FROM tasks WHERE id=? AND status IN ('done','closed')"
        if conn.execute(ended, (thread["task_id"],)).fetchone():
            return False
    named = message_task(conn, str(source["id"]), carried=False)
    task = E.task(conn, named) if named else None
    return task is None or _may_start(conn, task, bot, "", None, _h().is_human(source.get("sender_id")))


def arrived_after_end(conn: "sqlite3.Connection", task: Row, created_at: str) -> bool:
    """A run about an ended task was dropped: when what asked for it was written after the task ended, say so in the
    task's history (`ended_note`, once a day). The claim's engine check and its obsolete-notice sweep both call it."""
    if task.get("status") not in ("done", "closed"):
        return False
    ended_at = str(task.get("closed_at") or task.get("done_at") or "")
    if not ended_at or not created_at or created_at < ended_at:
        return False
    return ended_note(conn, str(task["id"]))


_ON_ENGINE = "SELECT 1 FROM tasks WHERE id=? AND pipeline_id IS NOT NULL"


def charged_task(conn: "sqlite3.Connection", message_id: str) -> str | None:
    """The engine task a run on this message is charged to (limits `task.auto_run`, turn_budgets.charge): the task its
    wake key names, else the one `message_task` reads, when that task is on the engine; None for a run about no engine
    task, and for the server's "/goal clear", which does no work on one. The same task `may_start_decision` admits."""
    H = _h()
    found = conn.execute("SELECT wake_key, refs, sender_id FROM messages WHERE id=?", (message_id,)).fetchone()
    if not found:
        return None
    refs: Row = H._json(found[1], {}) or {}
    if found[2] == H.TICO_ACTOR and refs.get("command") and refs.get("goal_action") == "clear":
        return None
    for named in (str(found[0]).split(":", 1)[0] if found[0] else None, message_task(conn, message_id)):
        if named and conn.execute(_ON_ENGINE, (named,)).fetchone():
            return str(named)
    return None


def ended_note(conn: "sqlite3.Connection", task_id: str) -> bool:
    """Say in the task's history, at most once a day (limits `task.ended_note`), that work arrived after it ended and
    did not run: never silent, never a chat line. Answers whether it wrote one."""
    from . import limits

    H = _h()
    day = str(H.now())[:10]
    taken = limits.take(conn, f"ended:{task_id}:{day}", {f"task:{task_id}": "task.ended_note"})
    if not isinstance(taken, limits.Admit) or taken.already:
        return False  # said today already: the day's key, or the last day's line, holds it
    H._task_event(conn, task_id, H.TICO_ACTOR, "arrived_after_end", None, None, ENDED_NOTE)
    return True


def message_task(conn: "sqlite3.Connection", message_id: str | None, carried: bool = True) -> str | None:
    """The task a run on this message is about: the task its wake key names, else the one its refs name, else, for the
    Tico's carrier of another message (threads._carrier: `refs.carries`, no task of its own), the task of the message
    it carries, else the task its conversation is. The carried message comes before the conversation: a carrier in task
    A's chat of a post about task B is B's run. The claim (`may_start`, the attempt's `task_id`), the start and the
    count of runs all read the task this way, so a carrier is held and counted as the message it carries."""
    H = _h()
    found = conn.execute(
        "SELECT m.wake_key, m.refs, m.sender_id, c.task_id FROM messages m "
        "LEFT JOIN conversations c ON c.id = m.conversation_id WHERE m.id=?",
        (message_id or "",),
    ).fetchone()
    if not found:
        return None
    if found[0] and not str(found[0]).startswith("report_back:"):
        return str(found[0]).split(":", 1)[0]
    refs: Row = H._json(found[1], {}) or {}
    named = H.message_task_id({"refs": refs})
    if not named and carried and found[2] == H.TICO_ACTOR and refs.get("carries"):
        named = message_task(conn, str(refs["carries"]), carried=False)
    named = named or H.message_task_id({}, {"task_id": found[3]})
    return str(named) if named else None


def _may_start(
    conn: "sqlite3.Connection", task: Row, bot: str, kind: str, attempt: str | None, named: bool = False
) -> bool:
    from . import waiting_on as W

    if named:  # in a person's name: nothing the engine holds stops it (may_start); the limits are the claim's
        return True
    if task["status"] != "open" or task.get("snooze") or not task.get("visit"):
        return False
    waits = None
    ruled = kind in (STAGE_RULE, FILED, MONITOR) and bot == task.get("owner_id")
    # A Monitor's tell to the pipeline's manager bot, or the Quiet floor's escalation to a manager bot:
    # the task stalled, so the manager bot needs no turn of its own.
    ruled = ruled or (kind == MONITOR_MANAGER and bot == (task.get("pipeline") or {}).get("manager_id"))
    ruled = ruled or kind == QUIET_MANAGER
    if ruled and kind in (STAGE_RULE, MONITOR, MONITOR_MANAGER, QUIET_MANAGER):
        # A rule's or a Monitor's tell runs with no turn of its own (a blocked task's waits are its blockers), not
        # while a person holds the turn: a person's OK or answer asked since the wake was written comes first.
        waits = W.of(conn, task)
        ruled = not (waits and waits[0].state == W.PERSON)
        if not ruled:
            return False
    return bool(ruled or _related(conn, task, bot, kind) or bot in W.turns(conn, task, waits))


def _related(conn: "sqlite3.Connection", task: Row, bot: str, kind: str) -> bool:
    """A bot Jev picked for a Related input stage, woken to comment once (related_input): its run needs no turn while
    the visit still waits on its comment."""
    if kind != RELATED:
        return False
    from . import related_input

    return related_input.asked(conn, task, bot)


# The wake key's kind for a bot Jev picked to comment on a Related input stage (backend/related_input.py).
RELATED = "related"
# Server-only internal kind for never_stuck.quiet_floor's manager-bot escalation (trusted via sender_id == keeper).
QUIET_MANAGER = "quiet_manager"
# The wake key's kind for "what this task filed has ended" (task_engine._ended): its owner bot's run may start though
# it has no turn, since the task waits on a person's OK that the filed review was about.
FILED = "filed"
# The wake key's kind for a stage rule's tell to the task's owner bot (stage_rule_timers._tell_owner): the rule judged
# whose turn it is, and a blocked task, whose waits name only its blockers, is still its owner's to chase.
STAGE_RULE = "stage_rule"
# The wake key's kind for a Monitor's wake of the task's owner bot (backend/monitor_actions.py): the Monitor judged the
# task its owner's to move, so its run needs no turn of its own, as a stage rule's does not.
MONITOR = "monitor"
# A Monitor's tell to the task's pipeline manager bot (monitor_actions._tell_manager): no wake key, told by its refs.
MONITOR_MANAGER = "monitor_manager"
# A job in one of these states may still start its run: its wake is not lost.
LIVE_JOBS = ("queued", "leased", "running", "input", "stalled")


def lost(conn: "sqlite3.Connection", task: Row, actor: str | None, *, whole_visit: bool = False) -> Row | None:
    """The wake about this task that `actor` was owed and never got: its newest one in this visit since the visit last
    changed (by order; with `whole_visit`, in the whole visit), when it queued a run and that run never started (its
    job is gone, or ended with no run of it started), and no run of this bot on the task started on a wake written
    after it. `id`, `body`, and `refs`: what woke it, which a wake written again keeps. None when nothing was lost."""
    H = _h()
    if not H.is_bot(actor):
        return None
    visit: Row = task.get("visit") or {}
    found = _read(conn, _LOST, (*_range(f"{task['id']}:{visit.get('id')}"), 0 if whole_visit else _since(task), actor))
    if not found or not found[3] or found[4] in LIVE_JOBS:
        return None
    taken = _read(conn, _TAKEN, (H.actor_id(actor), found[0], *_on_task(conn, task), found[2]))
    if taken:
        return None
    return {"id": str(found[0]), "body": str(found[1] or ""), "refs": H._json(found[5], {}) or {}}


_LOST = (
    "SELECT m.id, m.body, m.rowid, json_extract(m.refs, '$.job'), "
    "(SELECT j.state FROM jobs j WHERE j.id = m.id), m.refs FROM messages m "
    "WHERE m.wake_key >= ? AND m.wake_key < ? AND m.rowid > ? AND +m.recipient_id=? "
    "AND COALESCE(json_extract(m.refs, '$.quiet'), 0) = 0 ORDER BY m.rowid DESC LIMIT 1"
)
# A run of the bot on the task that started on that wake's job, or on a wake written after it.
_TAKEN = (
    f"SELECT 1 {_RUNS}WHERE +a.bot_id=? AND a.started_at IS NOT NULL AND (a.rowid IN (SELECT x.rowid FROM attempts x "
    f"WHERE x.job_id=?) OR ({_ON_TASK} "
    "AND m.rowid > ?)) LIMIT 1"
)


def inbox(conn: "sqlite3.Connection", task: Row, actor: str | None) -> Row | None:
    """The newest wake about this task in this visit since it last changed (by order), when `actor` is a bot that reads
    its own inbox (an outside agent: its wakes queue no job). `id`, `at` (when it was written), and `read_at`: None
    while it has not read it. An intact wake it has not read is on its way, as a queued one is; once read, the bot took
    it. None for a bot whose wakes queue a run, or when nothing was written for it since the change."""
    H = _h()
    if not H.is_bot(actor):
        return None
    visit: Row = task.get("visit") or {}
    found = _read(conn, _inbox_sql(), (*_range(f"{task['id']}:{visit.get('id')}"), _since(task), actor))
    return {"id": str(found[0]), "read_at": found[1], "at": found[2]} if found else None


def _reads_inbox() -> str:
    from . import enqueue

    return str(cast("Any", enqueue).external_bot_sql("m.recipient_id"))


def _inbox_sql() -> str:
    """`inbox`'s read: the newest wake of one visit since a mark to one bot that reads its own inbox."""
    return (
        f"SELECT m.id, m.read_at, m.created_at FROM messages m WHERE {_KEY} AND m.rowid > ? AND +m.recipient_id=? "
        "AND COALESCE(json_extract(m.refs, '$.quiet'), 0) = 0 "
        f"AND json_extract(m.refs, '$.job') IS NULL AND {_reads_inbox()} ORDER BY m.rowid DESC LIMIT 1"
    )


def woken_in_visit(conn: "sqlite3.Connection", task: Row, actor: str | None) -> bool:
    """Whether this bot got any wake about the task's open visit, quiet ones aside: `lost`'s read over the whole
    visit, which a pass reads for every task together (`prime`)."""
    if not _h().is_bot(actor):
        return False
    visit: Row = task.get("visit") or {}
    return bool(_read(conn, _LOST, (*_range(f"{task['id']}:{visit.get('id')}"), 0, actor)))


def told_in_visit(conn: "sqlite3.Connection", task: Row, actor: str | None) -> str | None:
    """Whether this bot was told about the task's open visit: "told" when it got a wake that queued a run or sits in
    its own inbox, "lost" when its newest such wake never ran (the never-stuck check writes it again, once per level,
    try and change), None when it got none at all."""
    H = _h()
    if not H.is_bot(actor):
        return None
    visit: Row = task.get("visit") or {}
    found = conn.execute(
        f"SELECT 1 FROM messages m WHERE {_KEY} AND +m.recipient_id=? "
        "AND COALESCE(json_extract(m.refs, '$.quiet'), 0) = 0 LIMIT 1",
        (*_range(f"{task['id']}:{visit.get('id')}"), actor),
    ).fetchone()
    if not found:
        return None
    return "lost" if lost(conn, task, actor, whole_visit=True) else "told"


def queued(conn: "sqlite3.Connection", task_id: str, actor: str | None) -> bool:
    """A wake for this task is waiting for this bot: queued or just claimed, held ones included."""
    H = _h()
    if not H.is_bot(actor):
        return False
    return bool(_read(conn, _QUEUED, (*_range(task_id), H.actor_id(actor))))


_QUEUED = (
    "SELECT 1 FROM messages m CROSS JOIN jobs j ON j.message_id = m.id "
    "WHERE m.wake_key >= ? AND m.wake_key < ? AND j.bot_id=? AND j.state IN ('queued', 'leased') LIMIT 1"
)


def drop(conn: "sqlite3.Connection", task_id: str, keep: str | Collection[str] | None = None) -> int:
    """Cancel every wake still queued for this task, whoever it is for: the turn they were about is over. With `keep`
    (a bot, or several), those bots' wakes stay queued. A run that already took its wake is left alone. Returns how
    many. A watched command's results still go to the bot that started it, even after a task handoff."""
    H = _h()
    keeping = [keep] if isinstance(keep, str) else list(keep or ())
    kept = sorted({str(H.actor_id(bot)) for bot in keeping if H.is_bot(bot)})
    cursor = conn.execute(
        "UPDATE jobs SET state='canceled' WHERE state='queued' AND message_id IN "
        f"(SELECT id FROM messages m WHERE {_KEY} AND NOT ({_KEY}))"
        + (f" AND bot_id NOT IN ({','.join('?' * len(kept))})" if kept else ""),
        (*_range(task_id), *_range(f"{task_id}:background-done"), *kept),
    )
    return cursor.rowcount


def _parts(refs: Row, wake_key: object, body: object) -> list[Row]:
    """What one queued wake is made of: the wakes folded into it, or itself alone."""
    folded: list[Row] | None = refs.get("parts")
    if folded:  # one folded before keys were kept as digests keeps its key: it is kept as one now
        return [{**part, "key": _part_key(part.get("key"))} if ":" in str(part.get("key")) else part for part in folded]
    return [{"key": _part_key(wake_key), "text": str(body or "")}]


def _part_key(wake_key: object) -> str:
    """A folded wake's key as its message's refs keep it: a digest, since the refs reach whoever reads the thread and
    a key may name a task they may not open (`unblocked:<task id>`). `cancel` finds it by the same digest."""
    return hashlib.sha256(str(wake_key or "").encode()).hexdigest()[:32]


def _joined(parts: list[Row]) -> str:
    return "\n\n".join(str(part.get("text") or "") for part in parts)


def cancel(conn: "sqlite3.Connection", wake_key: str) -> int:
    """Take one wake back by its key, while no run has taken it yet. A wake that was folded into another is taken out
    of it alone: the wake that holds it keeps the rest of its words, and is canceled only when nothing is left. Returns
    how many jobs it canceled."""
    H = _h()
    rows = conn.execute(
        "SELECT j.id, m.id, m.wake_key, m.refs, m.body FROM messages m CROSS JOIN jobs j ON j.message_id = m.id "
        f"WHERE {_KEY} AND j.state='queued'",
        _range(wake_key.split(":", 1)[0]),
    ).fetchall()
    for job_id, message_id, own_key, raw, body in rows:
        refs: Row = H._json(raw, {}) or {}
        parts = _parts(refs, own_key, body)
        rest = [part for part in parts if part.get("key") != _part_key(wake_key)]
        if len(rest) == len(parts):
            continue
        if not rest:
            return conn.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (job_id,)).rowcount
        refs["parts"] = rest
        conn.execute("UPDATE messages SET body=?, refs=? WHERE id=?", (_joined(rest), json.dumps(refs), message_id))
        return 0
    return 0


# A wake key's prefix read as a range on the wake-key index (`messages_wake_key`): every key that starts `<prefix>:`
# sorts at or after it and before `<prefix>;`. A LIKE cannot use the index, so each read scanned every job of the bot.
_KEY = "m.wake_key >= ? AND m.wake_key < ?"


def _range(prefix: str) -> tuple[str, str]:
    return f"{prefix}:", f"{prefix};"


# ----------------------------------------------------------------------------- reads for a pass over many tasks
def _read(conn: "sqlite3.Connection", sql: str, args: tuple[object, ...]) -> Any:
    """One row through the snapshot's read cache (`read_cache.one`): a pass over many tasks fills it first (`prime`),
    and any write empties it, so a row read here is never older than the last write."""
    from . import read_cache

    return cast("Any", read_cache).one(conn, sql, args)


def _listed(*columns: str) -> str:
    """A list sent as one JSON value, as a table `k` of these columns: one read for many tasks."""
    picked = ", ".join(f"json_extract(value, '$[{n}]')" for n in range(len(columns)))
    return f"WITH k({', '.join(columns)}) AS MATERIALIZED (SELECT {picked} FROM json_each(?)) "


_ON_COLUMNS = ("t", "lo", "hi", "t2", "alone", "conv")


def _visit_id(row: Row) -> object:
    visit: Row | None = row.get("visit")
    return visit.get("id") if visit else None


def prime(conn: "sqlite3.Connection", tasks: "Collection[Row]", bots: dict[str, set[str]]) -> None:
    """Read together what `queued`, `inbox`, `lost`, `last_run` and `task_cause` read for each of `tasks`
    (`task_engine.task()` rows) and each of its bots (`bots`: task id -> actors), and keep it in the snapshot's read cache, where those
    functions find it: a pass over every open task reads a fixed number of statements, not a few a task. Each read is
    the one-task read over a list, so the cache holds what each one-task read returns, "nothing" included. A
    connection with no read cache keeps nothing; a write empties it."""
    from . import read_cache

    RC: Any = read_cache
    if not tasks or RC.cache(conn) is None:
        return
    H = _h()
    rows = {str(task["id"]): task for task in tasks}
    asked = {t: sorted(str(bot) for bot in bots.get(t, ()) if H.is_bot(bot)) for t in rows}
    slugs = {actor: str(H.actor_id(actor)) for each in asked.values() for actor in each}
    shares = conn.execute(
        _listed("t", "c") + "SELECT k.t, (SELECT COUNT(*) FROM tasks WHERE conversation_id=k.c AND status='open' "
        "AND id<>k.t) FROM k",
        (json.dumps([[t, row.get("conversation_id") or ""] for t, row in rows.items()]),),
    ).fetchall()
    RC.prime(conn, _SHARING, {(rows[t].get("conversation_id") or "", t): (n,) for t, n in shares})
    on = {t: _on_task(conn, row) for t, row in rows.items()}  # from the counts just kept
    visits = {t: f"{t}:{_visit_id(row)}" for t, row in rows.items()}

    queued = {
        (str(found[0]), str(found[1]))
        for found in conn.execute(
            _listed("t", "lo", "hi") + "SELECT DISTINCT k.t, j.bot_id FROM k JOIN messages m ON m.wake_key >= k.lo "
            "AND m.wake_key < k.hi CROSS JOIN jobs j ON j.message_id = m.id WHERE j.state IN ('queued', 'leased')",
            (json.dumps([[t, *_range(t)] for t in rows]),),
        ).fetchall()
    }
    RC.prime(
        conn,
        _QUEUED,
        {(*_range(t), slugs[a]): (1,) if (t, slugs[a]) in queued else None for t in rows for a in asked[t]},
    )

    def newest(select: str, marks: dict[str, list[int]], where: str) -> dict[tuple[str, int, str], tuple[Any, ...]]:
        """The newest wake since each mark of each task's visit, by recipient: (task, mark, recipient) -> columns."""
        listed = [[t, *_range(visits[t]), mark] for t, each in marks.items() for mark in sorted(set(each))]
        found = conn.execute(
            _listed("t", "lo", "hi", "mark") + f"SELECT * FROM (SELECT k.t, k.mark, m.recipient_id, {select}, "
            "ROW_NUMBER() OVER (PARTITION BY k.t, k.mark, m.recipient_id ORDER BY m.rowid DESC) AS n FROM k "
            f"JOIN messages m ON m.wake_key >= k.lo AND m.wake_key < k.hi WHERE m.rowid > k.mark AND {where}) "
            "WHERE n = 1",
            (json.dumps(listed),),
        ).fetchall()
        return {(str(row[0]), int(row[1]), str(row[2])): tuple(row[3:-1]) for row in found}

    quiet = "COALESCE(json_extract(m.refs, '$.quiet'), 0) = 0"
    mark = {t: _since(row) for t, row in rows.items()}
    unread = newest(
        "m.id, m.read_at, m.created_at",
        {t: [mark[t]] for t in rows},
        f"{quiet} AND json_extract(m.refs, '$.job') IS NULL AND {_reads_inbox()}",
    )
    RC.prime(
        conn,
        _inbox_sql(),
        {(*_range(visits[t]), mark[t], a): unread.get((t, mark[t], a)) for t in rows for a in asked[t]},
    )
    lost = newest(
        "m.id, m.body, m.rowid, json_extract(m.refs, '$.job'), (SELECT j.state FROM jobs j WHERE j.id = m.id), m.refs",
        {t: [mark[t], 0] for t in rows},
        quiet,
    )
    RC.prime(
        conn,
        _LOST,
        {(*_range(visits[t]), m, a): lost.get((t, m, a)) for t in rows for m in {mark[t], 0} for a in asked[t]},
    )
    # Whether a run took each lost wake: only for one whose job ended with no run started (`lost`).
    unsure = [
        (t, slugs[a], found)
        for (t, _, a), found in lost.items()
        if a in asked[t] and found[3] and found[4] not in LIVE_JOBS
    ]
    taken = conn.execute(
        _runs_on("i", "slug", "job", *_ON_COLUMNS, "rid") + "SELECT k.i, EXISTS (SELECT 1 FROM attempts x WHERE "
        "x.job_id = k.job AND +x.bot_id = k.slug AND x.started_at IS NOT NULL) OR EXISTS (SELECT 1 FROM on_k o JOIN r "
        "ON r.rid = o.rid WHERE o.t = k.t AND r.bot_id = k.slug AND r.started_at IS NOT NULL AND r.mrid > k.rid) FROM k",
        (json.dumps([[i, slug, found[0], *on[t], found[2]] for i, (t, slug, found) in enumerate(unsure)]),),
    ).fetchall()
    took = {int(i): bool(yes) for i, yes in taken}
    RC.prime(
        conn,
        _TAKEN,
        {
            (slug, found[0], *on[t], found[2]): (1,) if took.get(i) else None
            for i, (t, slug, found) in enumerate(unsure)
        },
    )

    ran = {
        (str(found[0]), str(found[1])): (found[2], found[3])
        for found in conn.execute(
            _runs_on(*_ON_COLUMNS) + "SELECT t, bot_id, state, finished_at FROM (SELECT o.t, r.bot_id, r.state, "
            "r.finished_at, ROW_NUMBER() OVER (PARTITION BY o.t, r.bot_id ORDER BY r.rid DESC) AS n FROM on_k o "
            "JOIN r ON r.rid = o.rid WHERE r.started_at IS NOT NULL) WHERE n = 1",
            (json.dumps([list(on[t]) for t in rows]),),
        ).fetchall()
    }
    RC.prime(conn, _LAST_RUN, {(slugs[a], *on[t]): ran.get((t, slugs[a])) for t in rows for a in asked[t]})


def _runs_on(*columns: str) -> str:
    """`_listed` with two more tables: `on_k`, each task of `k` with the runs on it (`rid`), as `_ON_TASK` places them
    (`_runs_of`: indexed lookups from each task), and `r`, those runs with the message each ran on (`mrid`). Only the
    listed tasks' runs are read, never every run."""
    return (
        _listed(*columns)[:-1] + f", on_k AS MATERIALIZED ({_runs_of('k')}), r AS MATERIALIZED (SELECT a.rowid AS rid, "
        f"a.id, a.bot_id, a.state, a.finished_at, a.started_at, a.job_id, m.rowid AS mrid, "
        f"({CREDIT_REFUSAL_SQL}) AS credit_refused {_RUNS}WHERE a.rowid IN "
        "(SELECT rid FROM on_k)) "
    )


def prime_holds(conn: "sqlite3.Connection", task_ids: list[str]) -> None:
    """Read the open worktree waits of these tasks in one statement (`worktree_holds`) and keep each task's in the
    snapshot's read cache, where `task_cause` finds it."""
    from . import read_cache, worktree_waits

    RC: Any = read_cache
    if not task_ids or RC.cache(conn) is None:
        return
    held = dict(conn.execute(_held_runs_sql(many=True)).fetchall())
    RC.prime(conn, _held_runs_sql(), {(t,): (held.get(t),) for t in task_ids})
    from . import holds

    holds.on_tasks(conn, task_ids)
    if not cast("Any", worktree_waits)._exists(conn):
        return
    holds = worktree_holds(conn, task_ids)
    RC.prime(conn, _TASK_WAIT, {(t,): (holds.get(t),) for t in task_ids})
