"""Org rule checks (docs/dev/rules-plan.md §3): a bot's output is checked against the org rules that apply to it before it
is delivered (`questions/rule-check.json`, asked through the server's Decide engine, on Decide's one monthly budget).

One call per output, outside the write's transaction (`preflight`); plain code then applies the verdict inside the
write (`apply`). Nothing here calls an engine under `store.transaction()` or
`mutate`: `apply` only reads the verdict and writes rows.

- Whose writes: every person's and every bot's, however it was sent. `checked_as` gives the principal a write is held
  as (a person, or a bot writing alone), the sender (the person, or the bot acting for them: their Assistant or
  Agent Ops, with `via` saying which) and the route. A person's own writes, their Assistant's and Agent Ops's for them
  included, are checked as that person.
- Which rules: `org_rules.matching(c, author, recipients, place)`, the full audience of the write and its place
  (`place_for`: its conversation, kind, teams and outside members, for `where:`). No matching rule is no call, which is
  most outputs.
- What is judged: the whole output, short or long. An output whose state is over Decide's limit is held, not passed,
  when any rule it meets is Block or Escalate; when all are Warn it is delivered with a line saying it was too long to
  check, and a `rules.unchecked` event (reason `too_large`).
- If broken, per rule, strictest wins: Block holds it (a 200 `held` answer, never a refusal, so no quarantine) and
  the bot is told the rule and whom to appeal to; Escalate also files one review task for the reviewer; Warn
  delivers it with a warning line on the recipient's copy. A repeated block is recorded each time (`rules.blocked`),
  which the refusal quarantine reads.
- Holds: the payload lives only in `org_rule_holds`. Its author reads it (a person by any token; a bot by its own),
  and its reviewer does. For a person's hold, the editors of the rules it broke and the Admins read it too
  (`_person_reviewer`). Send anyway replays the normal write once, as the principal (`replay_identity`: the person,
  rebuilt with their own permissions, or the bot), with a one-shot nonce and no second Decide call. A held write's
  author may withdraw it (Edit and resend: the new send is a new check). A bot's hold is also read by the person the
  bot reports up to (`represented`), who may withdraw it (keep it blocked) but never release it.
- The API, stable for core's `threads.post` (backend/threads.py) and its outside callers:
  `preflight(store, primary, who, operation, output, recipients=(), context=None, obj="", draft=False, skip=(),
  place=None)` checks one write one identity makes; it reads the principal, the authenticated actor and the route from
  `who` (`checked_as`: a person's Assistant or Agent Ops writes are checked as the person, with `via` set).
  `check_as(store, primary, principal, sender, via, operation, output, recipients=(), *, context=None, obj="",
  draft=False, skip=(), place=None, attempt_id="", origin=None)` checks one output held as `principal`, sent by
  `sender` by route `via`. `inbound(store, primary, principal, operation, output, recipients=(), *, source,
  authenticated="", origin="", place=None, context=None, obj="")` checks a message from outside this server (a Slack
  message): `principal` is the teammate it is held for (or None, and then it is held as
  `source:origin`), `source` names the route (`slack`), `authenticated` is the actor the caller proved,
  and `origin` the message's id on its side. `apply(c, verdict, payload=None, replay=None, tell=False, obj_now=None)`
  writes the verdict inside the write and returns None (deliver), `{"warn": line}` (deliver with the line), or
  `{"held": view}` (write nothing); `answer(gate)` is what the write answers with. `changed(...)` answers a write whose
  destination moved. A thread message is checked as operation `threads` (not `message`, the chat's replayer), with
  `payload` the body text (the reviewer reads it) and `replay={"thread_id", "body", "kind", "refs", "parent_message_id",
  "recipient_id", "via", "origin", "attachments"}`: the `threads` replayer posts it again as the person it was held for.
  `place` is a dict, or a function of (c, principal, recipients) that reads it inside the check
  (`place_for`: the thread, its root and audience, kind, teams and outside members).
- Where: a rule's `where:` (`thread:<id>`, `team:<group>`, `kind:dm`, `has_outside_members`) is matched on the place.
  Messages and task comments have a place through their thread (a task comment's is its task's conversation). Mail and
  drafts have none, so a `where` rule never meets them.
- Unchecked: checks Off, no engine, Decide's monthly cap, the day's calls spent, the deadline, an error or a malformed
  answer leave the output unchecked, with a `rules.unchecked` event. A Warn rule and a person's own write then go
  through; a bot's write a Block or Escalate rule covers is held (`_fail_closed`), unless Decide is not configured at
  all. Events never carry the text. Any other failure of the check (a fault here, not the judge) is a 503 and the write
  is not made.
- Calls a day: a bot's enforcing check (`gates`) spends its own `decide.gate` room (`reserve_gate`, backend/limits.py);
  drafts, Warn-only and people's checks spend `decide.rules` (`reserve_rules`, separate scopes for people and bots).
- Bounded: at most `rule_check_concurrency` calls run at once in this process (`decision_slots.Calls`), a bot's
  enforcing checks on slots of their own; with every slot in use the output goes unchecked at once (`busy`), never
  waiting. After BREAKER_FAILURES timeouts or errors in a row no call is made for BREAKER_SECONDS (`breaker`), then one
  call probes. Each level has its own deadline (DEADLINES), and the call itself is cut off then (`J.within`), so an
  abandoned call never runs on to the Gateway's own timeout holding its slot.
- Cache: verdicts are kept by a digest of the check input, the matched rules and versions, the set and the level, so
  `tico rules check` on a draft and then sending it costs one call.
"""

import contextvars
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import weakref
from time import monotonic
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple

from fastapi import Request
from pydantic import Field

from clients import judge as J
from . import judge as B
from . import org_rules as R
from . import read_cache
from . import roster_clock
from . import row_clock
from . import rule_breaks
from . import groups as G
from . import team_rules
from . import threads as T
from .batch_work import isolated
from .decision_slots import NEUTRAL, Calls
from .store import H, Problem
from . import sources as SRC
from .entities import rules as DR
from .api_contract import api_v2
from . import api_routing
from .deps import Injected
from .models import Contract, Text

LOG = logging.getLogger("tico.org_rule_check")
QUESTION_SET = "rule-check"
RULES_TARGET = "rule-check@%"  # the judge.call rows a rule check writes (`rule-check@<version>`)
# The most one check waits for its answer, by Decide level (Low is Jev; Medium and High are language models).
DEADLINES = {"low": 15, "medium": 10, "high": 15}
CONCURRENCY = 24  # calls at once, per process, when the setting names none
# Rule checks ask Jev only, as every decision does (backend/judge.py `server_engine`): the Gateway at Low
# (`tico-decide-low`), or a customer's own TypeSafe key, so a check is always a Jev call or unchecked (`RULE_LEVEL`).
RULE_LEVEL = "low"
STRICT = {"warn": 1, "block": 2, "escalate": 3}
REVIEW_LABEL = "rule-review"
REVIEW_TITLE = "Rule review"  # a review task's title when its rule has no text
# A review task's title: the rule its holds broke. Holds of one rule for one reviewer share one open review.
REVIEW_TITLE_RULE = "Held by: {rule}"
REVIEW_TITLE_MAX = 200
CACHE_DAYS = 7
# A completion's check that found its reply goes to nobody, so no model was asked. Falsy, as no verdict is; the write
# knows it by its being empty, and refuses a reply that has come to be for someone since (`check_again`).
UNADDRESSED: dict[str, Any] = {}
PRUNE_EVERY_S = 3600  # how often one process takes expired verdicts out of the cache, beside one of its writes
PRUNE_ROWS = 1000  # the most one write takes out: with more to go, the next write goes on
HOLD_LIST_MAX = 50
# One hold's text as its readers get it: past this many characters it is cut (`text_cut`); Send anyway sends it whole.
HOLD_TEXT_CHARS = 20_000
HOLD_LIST_BYTES = 100_000  # one page of hold summaries stops here too (a page always holds at least one)
BOTS_BELOW = 500  # bots read as the authors whose holds one person may be shown (`held_for`)
TEAM_RULE = "org_rule_checks"
UNCHECKED_SHARE, UNCHECKED_MIN = 0.2, 10  # a day's unchecked share at or over this, of at least this many checks
ACTIONS = ("rules.blocked", "rules.escalated", "rules.warned", "rules.unchecked")
# What each operation is, in the words the model reads and the hold shows.
OPERATIONS = {
    "message": "a chat message",
    "comment": "a task comment",
    "comment_edit": "an edit to a task comment",
    "task_create": "a new task",
    "task_update": "a change to a task",
    "task_owner": "a task assignment",
    "task_ask": "a question on a task",
    "question": "a question to a person on a task's chat",
    "chat_question": "a question to a person in a chat",
    "bulk": "a change to several tasks",
    "note": "a note to a bot",
    "reply": "a reply in a conversation",
    "automation": "an automation's write",
    "slack": "a Slack reply",
    "slack_post": "a Slack channel post",
    "mail": "an email",
    "letter": "a letter",
    "update": "an update",
    "slack_message": "a Slack message",
    "slack_dm": "a Slack message to a bot",
    "threads": "a thread message",
    "threads_edit": "an edit to a thread message",
    "chat_upload": "a chat message with files",
    "assistant_message": "a message to the Assistant",
}


def written(operation):
    """What a write is, after "Your" or "Held": OPERATIONS' words without their article ("reply in a conversation")."""
    return OPERATIONS.get(operation, operation).removeprefix("an ").removeprefix("a ")


DRAFT_AS = {"message": "message", "comment": "comment", "task": "task_create", "assign": "task_owner"}

# Send anyway's writes, by operation: fn(c, bot identity, hold, replay data, prepared) -> the write's answer. Registered
# by the module that owns the write (backend/app.py, execution, automations), so the replay is the normal write.
REPLAY = {}
# An optional step outside the transaction before a replay (the write's own check, such as the Task Creation Rule's on
# a task create): fn(store, bot identity, replay); what it answers reaches the replay as `prepared`.
PREPARE = {}
# Who a held write would reach now, from its replay data: fn(c, bot identity, replay) -> actors. Send anyway refuses
# when that is not the audience the hold was checked for (`_same_audience`).
AUDIENCE = {}
# The request path of the write being checked (app.mutate sets it): kept on a hold, so Send anyway runs that path's
# privacy guard again as the bot (task_privacy.guard_write).
PATH = contextvars.ContextVar("org_rule_path", default="")
CHECK_FAILED = "The rule check could not run, so nothing was written. Try again in a few minutes."
SUMMARY_RULES, SUMMARY_CHARS, SUMMARY_NAMES = 3, 200, 10  # a hold summary's rule previews, their length, its names


class ReplayPreparation(NamedTuple):
    """The write's own verdict and optional inputs, read before the replay's write transaction."""

    verdict: Any
    inputs: Any


def replayer(operation, prepare=None, audience=None):
    def register(fn):
        REPLAY[operation] = fn
        if prepare:
            PREPARE[operation] = prepare
        if audience:
            AUDIENCE[operation] = audience
        return fn

    return register


# ----------------------------------------------------------------------------- whose writes
def checked_as(who, assistant_bot=""):
    """(principal, sender, via) a write is checked as, or None when nothing is. The principal is the teammate the write
    is held as: a person, or a bot that writes alone. The sender is who made the write: the person themselves, their
    Assistant or Agent Ops acting for them (`via` says which), or the bot that sent it. A person's own write is checked
    as that person, whatever token sent it."""
    if who is None:
        return None
    actor, task = str(who.actor or ""), str(who.task_actor or "")
    if H.is_human(actor):
        if who.via == "assistant":
            sender = task if task.startswith("bot:") else "bot:" + str(assistant_bot or "")
        elif who.via == "botops":
            sender = task if task.startswith("bot:") else "bot:botops"
        else:
            sender = task if task.startswith("bot:") else actor
        return actor, sender, who.via or ""
    if actor.startswith("bot:"):
        return actor, actor, who.via or ""
    if task.startswith("bot:"):
        return task, task, who.via or ""
    return None


def author_of(who, assistant_bot=""):
    """The teammate a write is checked as (`checked_as`), or None when nothing is checked."""
    found = checked_as(who, assistant_bot)
    return found[0] if found else None


def on(c):
    """Whether the team checks outputs at all (Settings: the `org_rule_checks` team rule, on by default)."""
    return bool(team_rules.load(c).get(TEAM_RULE, True))


def in_force(c, ask=False):
    """Whether any output can be checked now: an active rule exists and checks are on. One `SELECT ... LIMIT 1` when
    none is: a caller asks this before it resolves a write's audience (a roster read), so an install with no rules
    reads nothing more. `ask`: the write is a bot's question to a person, which a `kind:ask` rule meets too."""
    return bool(R.any_active(c, ask)) and on(c)


def asking(place, c=None):
    """Whether a write's place (a dict, or the function that reads it) is a bot's question to a person: marked by
    task_rule_gate.TaskRules.place, read before anything else so no other write pays for a `kind:ask` rule. A
    `PersonAsk` is read only when a rule met by asks alone is all that is in force: with another rule in force the check
    goes ahead anyway and its place says whether it asks, and with none nothing more is read."""
    if isinstance(place, dict):
        return bool(place.get("ask"))
    ask = getattr(place, "asks_person", False)
    if callable(ask):
        return c is not None and not R.any_active(c) and R.any_active(c, True) and bool(ask(c))
    return bool(ask)


class PersonAsk:
    """A bot's write that may ask a person, for the check: its place, marked `ask` when `asks(c)` finds a person its
    words @mention (how a bot asks one: person_asks), so a `kind:ask` rule ("Asks to a person") meets it.
    `asks_person(c)` lets `asking` read that before the place, once."""

    def __init__(self, place, asks):
        self.place, self.asks, self.found = place, asks, None

    def asks_person(self, c):
        if self.found is None:
            self.found = bool(self.asks(c))
        return self.found

    def __call__(self, c, author, recipients):
        found = self.place(c, author, recipients) if callable(self.place) else self.place
        out = dict(found or {})
        if self.asks_person(c):
            out["ask"] = True
        return out


def bot_asks(who, place, asks):
    """`place` as a bot's write that may ask a person (`PersonAsk`); anyone else's as it is."""
    return PersonAsk(place, asks) if getattr(who, "role", None) == "bot" and H.is_bot(who.actor) else place


def addresses_person(c, author, thread_id, text):
    """Whether a write in thread `thread_id` (none: a direct message) @mentions a person in its words: a bot's question
    to them. A plain message in their direct chat, or a reply, asks nothing: the built-in Asks-to-a-person rule would
    otherwise judge every message a bot sends a person."""
    if "@" not in str(text or ""):
        return False
    row = T.thread_row(c, thread_id) if thread_id else None
    return any(H.is_human(a) for a, _ in T.mentions(c, row, text, author=author))


def _can_hold_reply(rule):
    """Whether a rule can hold a live reply back: a Block or Escalate rule not met only by a bot's question to a person
    (`kind:ask`) or the server-owned Task Creation Rule (`kind:task_for_person`). A Warn rule never holds one (holds),
    so its bots' replies still stream as they are written."""
    return rule["if_broken"] != "warn" and not R.asks_only(rule["where"]) and not R.task_for_person_only(rule["where"])


def watched(c, bot):
    """Whether a rule that can hold a reply (_can_hold_reply) names this bot in its Who: its live reply text stays
    hidden until delivered."""
    slug = H.actor_id(bot)
    try:
        if not R.any_active(c) or not on(c):
            return False
        key = R.who_key(c, "bot:" + slug)
        return any(R._hits(row["who"], key) for row in R._active(c) if _can_hold_reply(row))
    except Exception:  # noqa: BLE001 - no tables yet (an old copy): nothing to hide
        return False


def watched_bots(c):
    """The ids of the bots `watched` is true for, read once: for a reader that filters many runs together (SQL)."""
    try:
        if not R.any_active(c) or not on(c):
            return []
        rules = [rule for rule in R._active(c) if _can_hold_reply(rule)]
        if not rules:
            return []
        ctx = R._ctx(c)
        return [
            row["id"]
            for row in H.bots(c)
            if any(R._hits(rule["who"], R.who_key(c, "bot:" + row["id"], ctx)) for rule in rules)
        ]
    except sqlite3.OperationalError:  # no tables yet (an old copy): nothing to hide
        return []


# A run in these states has not handed in its reply yet: nothing it said is checked.
UNSETTLED = ("leased", "running", "expired")


def hides_run(c, attempt):
    """Whether a run's said text and raw stream stay hidden: its bot is watched and its reply is not checked yet, or
    its reply was held (`held_reply` on its result). `attempt` is its attempts row."""
    if not attempt:
        return False
    try:
        if json.loads(attempt["result"] or "{}").get("held_reply"):
            return True
    except (TypeError, ValueError):
        pass
    return attempt["state"] in UNSETTLED and watched(c, attempt["bot_id"])


# ----------------------------------------------------------------------------- the check
def _names(c, actors):
    out = []
    for actor in actors:
        if H.is_bot(actor):
            out.append((H.bot(c, H.actor_id(actor)) or {}).get("display_name") or H.actor_id(actor))
        elif H.is_human(actor):
            out.append(H.person_name(c, H.actor_id(actor)) or H.actor_id(actor))
        elif actor:
            out.append(str(actor))
    return out


def meeting(store, author):
    """The rules in force that meet a write by `author` with no audience and no place (a link's write), as `check_as`
    reads them; empty when none is in force or checks are off. Nothing is judged."""
    with store.read() as c:
        if not author or not in_force(c):
            return []
        return _rule_rows(R.matching(c, author, [], None))


def _rule_rows(rules):
    return [
        {
            "id": r["id"],
            "version": r["version"],
            "if_broken": r["if_broken"],
            "reviewer": r.get("reviewer"),
            "suggested_by": r.get("suggested_by") or "",
            "text": r["text"],
            **({"questions": r["questions"]} if r.get("questions") not in (None, "", "[]", []) else {}),
        }
        for r in rules
    ]


GATE_ACTIONS = ("pass", "warn", "hold", "refuse")
# Why a gate is not checked and still delivers (`apply`): Decide is not configured at all. An enforcing gate cannot be
# turned on then (org_rules), and one already on says it could not check. Any other cause holds what a Block or
# Escalate rule covers (fail closed), under the `gate.hold` limit.
UNCONFIGURED = ("no_engine",)
GATE_HOLD = "gate.hold"
# A bot's enforcing check (`gates`) spends its own Decide calls, never the `decide.rules` room that drafts, Warn-only
# checks and people's checks use (`reserve_rules`), nor a Monitor's `monitor.call`: one hit per call on the company's
# `decide.gate` and on its author's `decide.gate_author` (backend/limits.py), reserved before any call is made
# (`reserve_gate`). With no room the check is unchecked (`day_cap`), which holds what a Block or Escalate rule covers.
GATE_CALL = "decide.gate"
GATE_AUTHOR = "decide.gate_author"
GATE_COMPANY = "company"
RULES_CALL = B.DECIDE_RULES
DRAFT_CALL = B.DECIDE_DRAFT
# What a call answers when it asked nothing (`_ask`'s busy and breaker, a spend cap refused before the provider): a
# reserved call it never made goes back (`_settle`).
UNASKED = ("busy", "breaker", "budget", "spend_cap", "unconfigured")
# The longest output a gate reads whole.
MAX_CHARS = J.MAX_STATE_CHARS // 2
TASK_GATE_WARN = {
    "busy": "the rule check was busy",
    "timeout": "the rule check timed out",
    "too_large": "the rule check input was too large",
}


def digest(operation, author, recipients, output, obj, rules, label, level, context=None):
    """The cache key: everything the model is shown (the context too: a mail's outside addresses, an automation's
    step) and everything that decides the verdict (the rules and versions, the set, the level)."""
    raw = json.dumps(
        [
            operation,
            author,
            sorted(set(recipients)),
            output,
            obj or "",
            context or {},
            sorted((r["id"], r["version"]) for r in rules),
            label,
            level,
        ],
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _cached(raw):
    """A cached verdict: (broken ids, ids of the rules it did not check). A complete one is stored as a plain list."""
    data = json.loads(raw or "[]")
    if isinstance(data, dict):
        return list(data.get("broken") or []), list(data.get("unchecked") or [])
    return list(data), []


def gates(rules, draft, is_person, advisory=False):
    """Whether a check is a bot's enforcing check: not a draft, not a person's own write, not advisory (log-only), and
    a Block or Escalate rule among `rules`. Only such a check fails closed, so only it spends the reserved
    `decide.gate` room, reserved monthly spend headroom, and enforcing slots."""
    return (
        not draft and not is_person and not advisory and any(r.get("if_broken") in ("block", "escalate") for r in rules)
    )


def _gate_scope(author):
    return f"bot:{H.actor_id(author)}" if H.is_bot(author) else str(author)


def _rules_scope(is_person):
    return "rules:people" if is_person else "rules:bots"


class _NoRoom(Exception):
    def __init__(self, limited):
        super().__init__("no room")
        self.limited = limited


def _reserve(store, wants, calls, prefix):
    from . import limits

    ids = [f"{prefix}:{H.new_id()}" for _ in range(calls)]
    try:
        with store.transaction() as c:
            for action_id in ids:
                taken = limits.take(c, action_id, wants)
                if isinstance(taken, limits.Limited):
                    raise _NoRoom(taken)  # rolls back the hits this check already took
    except _NoRoom as full:
        return full.limited
    return ids


def reserve_gate(store, author, calls):
    """Reserve `calls` Decide calls for a bot's enforcing check, all or none, in one write transaction: two checks
    racing for the last slot never both get it. Returns the hits' action ids, or the `limits.Limited` that refused."""
    return _reserve(store, {GATE_COMPANY: GATE_CALL, _gate_scope(author): GATE_AUTHOR}, calls, GATE_CALL)


def reserve_rules(store, is_person, calls):
    """Reserve `calls` non-gate Decide calls (`decide.rules`), people and bots on separate scopes, all or none."""
    return _reserve(store, {_rules_scope(is_person): RULES_CALL}, calls, RULES_CALL)


def _questions(qset, rules):
    template = qset["questions"]["rule"]
    out = {}
    for n, rule in enumerate(rules, 1):
        instructions = dict(template["instructions"])
        instructions["question"] = instructions["question"].replace("{rule}", json.dumps(rule["text"]))
        out[f"r{n}"] = {**template, "instructions": instructions}
    return out


def deadline(level):
    """How long a check at `level` waits for its answer, in seconds."""
    return DEADLINES.get(str(level or "").lower(), DEADLINES["medium"])


_CALLS, _GATE_CALLS, _CALLS_LOCK = weakref.WeakKeyDictionary(), weakref.WeakKeyDictionary(), threading.Lock()


def calls_for(store, gate=False):
    """The store's `Calls`, sized by its `rule_check_concurrency` setting (a new size starts a new set of slots). A
    bot's enforcing check (`gate`) has its own set, so drafts, Warn-only and people's checks never take its slots."""
    size = max(1, int(getattr(store.settings, "rule_check_concurrency", 0) or CONCURRENCY))
    pool = _GATE_CALLS if gate else _CALLS
    with _CALLS_LOCK:
        calls = pool.get(store)
        if calls is None or calls.size != size:
            calls = pool[store] = Calls(size, "Enforcing rule checks" if gate else "Rule checks")
        return calls


def _ask(calls, engine, state, questions, label, level, seconds=None):
    """The engine's answer within the level's deadline, or `seconds` when the check has less left (`check_as`'s shared
    one): (result, None) or (None, error code): `timeout`, or `busy` and `breaker` at once, asking nothing. The deadline
    is the call's own too (`J.within`): the Gateway and TypeSafe each stop at it, so the thread and its slot end with
    it."""
    refused, probe = calls.admit()
    if refused:
        return None, refused
    seconds = deadline(level) if seconds is None else seconds
    box = {}

    def work():
        try:
            with J.within(seconds):
                box["result"] = engine(state, questions, label)
        except J.JudgeError as exc:
            box["error"] = exc.code or "error"
        except Exception as exc:  # noqa: BLE001 - a fake, a provider bug: the write never breaks on it
            LOG.warning("Rule check call failed: %s", type(exc).__name__)
            box["error"] = "error"
        finally:
            calls.slots.release()

    worker = threading.Thread(target=work, name="org-rule-check", daemon=True)
    try:
        worker.start()
    except RuntimeError:  # no thread to be had: the slot goes back and the output goes unchecked
        calls.slots.release()
        calls.done(None, probe)
        return None, "busy"
    worker.join(seconds)
    if worker.is_alive():
        calls.done(False, probe)
        return None, "timeout"
    error = box.get("error")
    calls.done(None if error in NEUTRAL else not error, probe)
    # The meter refused the call before asking: the decisions cap had no room for it (other calls spent or hold it).
    return box.get("result"), "budget" if error == "spend_cap" else error


def place_for(c, author, recipients=(), conversation_id=""):
    """Where a write happens, as `where:` reads it. `thread`: the conversation's id, which is the thread's id (core's
    threads are rows of `conversations`). `root` and `audience`: the thread's root and the audience its root names
    (backend/threads.py), so a sub-thread has its root's. `kind`: `dm` for a direct chat, a personal thread (a DM under
    core's audiences) or a write with no conversation, else `thread`. `teams`: the groups the sender and the thread's
    owner are in, and the team an audience names. `outside`: someone in it is outside the roster, or a Slack actor. A write with no conversation (a direct message) has an empty `thread` and `root`."""
    conv = H.conversation(c, conversation_id) if conversation_id else None
    row = T.thread_row(c, conversation_id) if conv is not None else None
    root = T.root_of(c, row) if row is not None else None
    root_id = (root or {}).get("id") or str(conversation_id or "")
    audience = T.audience_of(root) if root is not None else ""
    members = list(recipients or ())
    if conv is not None:
        members += list((conv or {}).get("participants") or [])
        members += [r["actor"] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root_id,))]
    teams = set()
    for actor in (author, (conv or {}).get("owner_id")):
        if actor:
            teams |= set(R.who_key(c, actor)["chain"])
    if root is not None and root.get("audience_group_id"):
        teams.add(root["audience_group_id"])
    # The native audience decides whether it is a DM; the legacy scope only where no audience is stored.
    dm = conv is None or (audience == "personal" if audience else conv.get("scope") == "direct")
    return {
        "thread": str(conversation_id or ""),
        "root": root_id if conv is not None else "",
        "audience": audience,
        "kind": "dm" if dm else "thread",
        "teams": sorted(teams),
        "outside": _outside(c, members),
    }


def _outside(c, people):
    """Whether someone in `people` is outside the roster, or a Slack actor."""
    roster = {p.get("id") for p in (G._roster(c, shared=True).get("people") or []) if p.get("id")}
    return any(
        (H.is_human(a) and H.actor_id(a) not in roster) or (a and not H.is_human(a) and not H.is_bot(a)) for a in people
    )


def place_for_start(c, author, recipients=(), *, audience="members", audience_group_id=None, members=()):
    """The place of a write that makes its thread (core's `post` with `start`). The thread is not there yet, so `thread`
    and `root` are empty and no `thread:` rule can name it; its audience, teams and outside members are the ones it
    will have. `members` are the names the caller gave."""
    named = [H.resolve_actor(c, m) or str(m) for m in members or () if m]
    teams = set(R.who_key(c, author)["chain"]) if author else set()
    if audience_group_id:
        teams.add(audience_group_id)
    return {
        "thread": "",
        "root": "",
        "audience": audience,
        "kind": "dm" if audience == "personal" else "thread",
        "teams": sorted(teams),
        "outside": _outside(c, list(recipients or ()) + named),
    }


def _place_now(c, place, author, recipients):
    """A write's place as the check reads it: a dict as it is, or the answer of a function, which is read only when a
    rule names a place."""
    if callable(place):
        return place(c, author, recipients) if R.any_where(c) else None
    return place or None


def check_again():
    """The refusal of a write whose check no longer covers it: its sender sends it again, and it is checked anew."""
    return Problem("rule_check", CHECK_FAILED, 503, retryable=True)


def _judged(store, engine, qset, level, operation, batch, questions, state, draft, is_person, seconds=None, gate=False):
    """One call of a check, on one batch of its rules: (the ids of the rules it found broken, or None; the error code;
    the `judge.call` event's detail for `_settle` to write, or None when nothing was asked). `seconds`: what is left of
    the check's deadline. `gate`: a bot's enforcing check (`gates`), on its own slots and its own `decide.gate` room."""
    result, error = _ask(calls_for(store, gate), engine, state, questions, qset["label"], level, seconds)
    if error in ("busy", "breaker", "budget"):
        return None, error, None  # nothing was asked: no judge.call row
    if result is not None and not isinstance(result, dict):
        result, error = None, "shape"
    broken = None
    if result is not None and not error:
        try:
            answers = J.check_answers(result.get("answers"), questions)
            cut = float(qset["thresholds"]["broken"])
            broken = [batch[int(qid[1:]) - 1]["id"] for qid in questions if J.noul(answers, qid) >= cut]
        except (J.JudgeError, AttributeError, KeyError, TypeError, ValueError, IndexError):
            error = "shape"
    detail = {
        "label": qset["label"],
        "questions": len(questions),
        "operation": operation,
        "level": level,
        "rules": [r["id"] for r in batch],
        **({"draft": True} if draft else {}),
        **({"people": True} if is_person else {}),
        **({"gate": True} if gate else {}),
    }
    if result is not None:
        detail.update(B.audit_detail(result))
    if error or broken is None:
        detail["error"] = error or "shape"
    else:
        detail["broken"] = len(broken)
    return broken, (None if broken is not None else error or "shape"), detail


_PRUNED = weakref.WeakKeyDictionary()  # store -> when its cache is next due a prune


def _prune(c, store, now):
    """Take verdicts past CACHE_DAYS out of the cache, now and then: no check reads one that old, so when they go
    changes no answer, and most writes pay nothing for it."""
    at = monotonic()
    with _CALLS_LOCK:
        if at < _PRUNED.get(store, at):
            return
        _PRUNED[store] = at + PRUNE_EVERY_S
    gone = c.execute(
        "DELETE FROM org_rule_verdicts WHERE digest IN "
        "(SELECT digest FROM org_rule_verdicts WHERE created_at<? ORDER BY created_at LIMIT ?)",
        (H.shift(now, days=-CACHE_DAYS), PRUNE_ROWS),
    ).rowcount
    if gone >= PRUNE_ROWS:
        with _CALLS_LOCK:
            _PRUNED.pop(store, None)


def _settle(store, asked, unasked, verdict=None):
    """What a check leaves once the judge has answered, in one transaction: a `judge.call` event for each call made
    (`asked`, their details in order), the reserved calls it never made given back (`unasked`) and its complete
    `verdict` cached, as (digest, the rules it broke). Returns the first event's id, or None."""
    if not (asked or unasked or verdict):
        return None
    from . import limits

    with store.transaction() as c:
        calls = [H.event(c, H.TICO_ACTOR, "judge.call", detail["label"], detail)["id"] for detail in asked]
        for action_id in unasked:
            limits.release_action(c, action_id)
        call = calls[0] if calls else None
        if verdict:
            key, broken = verdict
            now = H.now()
            c.execute(
                "INSERT OR REPLACE INTO org_rule_verdicts(digest, broken, call_id, created_at) VALUES(?,?,?,?)",
                (key, json.dumps(broken), call, now),
            )
            _prune(c, store, now)
    return call


def check_as(
    store,
    primary,
    principal,
    sender,
    via,
    operation,
    output,
    recipients=(),
    *,
    context=None,
    obj="",
    draft=False,
    skip=(),
    place=None,
    attempt_id="",
    origin=None,
    most_calls=None,
    first_only=False,
    advisory=False,
    matched_rules: list[tuple[str, int]] | None = None,
    task_gate=False,
):
    """Check one output held as `principal` (a person or a bot). `sender` is who made it and `via` the route
    (`checked_as` reads both from an identity). `place`: the write's place, or a function of (c, principal,
    recipients) that reads it inside the check's read (`place_for`). Returns the verdict `apply` reads, or None when
    nothing is checked (no rule matches, checks are off, no principal). Only the judge being out (a timeout, an error
    or a malformed answer from it, the breaker, no engine, the budget) is a verdict marked unchecked; any other
    failure raises a 503 `Problem` (`CHECK_FAILED`), so the write fails. `skip`: (rule id, version) pairs already
    decided (Send anyway asks only the rules changed or added since its hold); the verdict's `matched` is every pair that
    matched, to check again inside the write. `matched_rules` also receives those pairs when every rule was skipped. `origin`:
    where an outside message came from (`inbound`), kept on the verdict and its hold. A write whose every rule only warns
    is checked here too, before it is saved, within the same deadline: a judge that is busy, out or too slow lets it
    through unchecked, with no warning line and nothing queued for later.
    `most_calls`: the calls this check may make (preflight, recheck and mail_prepare pass it on); needing more is
    unchecked (`too_many_calls`), asking nothing. `first_only`: ask one provider, never a second after it fails (unchecked
    instead): the link checks (backend/rule_links.py); email keeps its fallback. A `task_gate` check trims oversized
    judge input and lets a transient timeout or busy check warn."""
    if not principal:
        return None
    try:
        with store.read() as c:
            finish = prepare_as(
                c,
                store,
                primary,
                principal,
                sender,
                via,
                operation,
                output,
                recipients,
                context=context,
                obj=obj,
                draft=draft,
                skip=skip,
                place=place,
                attempt_id=attempt_id,
                origin=origin,
                most_calls=most_calls,
                first_only=first_only,
                advisory=advisory,
                matched_rules=matched_rules,
                task_gate=task_gate,
            )
    except Problem:
        raise
    except Exception as exc:  # no connection to read on: a fault here too, so the write fails
        LOG.exception("Rule check failed")
        raise Problem("rule_check", CHECK_FAILED, 503, retryable=True) from exc
    return finish()


def _decided(verdict):
    """The second half of a check that needs no call: its verdict, as it is."""
    return lambda: verdict


@SRC.scoped("rule-check")
def prepare_as(
    c,
    store,
    primary,
    principal,
    sender,
    via,
    operation,
    output,
    recipients=(),
    *,
    context=None,
    obj="",
    draft=False,
    skip=(),
    place=None,
    attempt_id="",
    origin=None,
    most_calls=None,
    first_only=False,
    advisory=False,
    matched_rules: list[tuple[str, int]] | None = None,
    task_gate=False,
):
    """`check_as` up to its call: everything it reads, on the caller's connection, so one snapshot serves this check and
    whatever else the write reads first. Returns what takes no argument and gives the verdict; call it once `c` is
    given back, since it asks the judge."""
    author = principal
    if not author:
        return _decided(None)
    try:
        recipients = sorted({r for r in recipients or () if r and r != author})
        is_person = H.is_human(author)
        if not in_force(c, asking(place, c)):
            return _decided(None)  # no rule in force: nothing more is read, and the output is never serialized
        where = _place_now(c, place, author, recipients)
        rules = _rule_rows(R.matching(c, author, recipients, where))
        matched = sorted((r["id"], r["version"]) for r in rules)
        if matched_rules is not None:
            matched_rules.extend(matched)
        skip = {tuple(x) for x in skip or ()}
        rules = [r for r in rules if (r["id"], r["version"]) not in skip]
        if not rules:
            return _decided(None)
        if where is None and callable(place):
            where = place(c, author, recipients)  # a held write keeps its place, whether or not a rule reads it
        output = output if isinstance(output, str) else json.dumps(output, sort_keys=True, default=str)
        level = RULE_LEVEL
        qset = J.load_set(QUESTION_SET)
        ctx = _with_structured_facts(operation, where, context)
        key = digest(operation, author, recipients, output, obj, rules, qset["label"], level, ctx)
        verdict = {
            "author": author,
            "sender": sender or author,
            "via": via or "",
            "operation": operation,
            "recipients": recipients,
            "rules": rules,
            "digest": key,
            "broken": [],
            "outcome": "pass",
            "error": None,
            "call": None,
            "cached": False,
            "draft": draft,
            "matched": matched,
            "place": where,
            "origin": origin,
            "attempt_id": attempt_id or "",
            "context": ctx,
            "obj": obj or "",
            "task_gate": task_gate,
        }
        hit = c.execute(
            "SELECT broken, call_id FROM org_rule_verdicts WHERE digest=? AND created_at>=?",
            (key, H.shift(H.now(), days=-CACHE_DAYS)),
        ).fetchone()
        if hit:
            broken, unchecked = _cached(hit[0])
            return _decided(
                {
                    **verdict,
                    "broken": broken,
                    "outcome": "broken" if broken else "pass",
                    "cached": True,
                    "call": hit[1],
                    **({"unchecked_rules": unchecked} if unchecked else {}),
                }
            )
        # Every matching rule is judged, all in one call: more only when the rules do not fit beside the output in
        # one (`J.pack`), never silently the first ones only.
        sender_name, recipient_names = _names(c, [author])[0], _names(c, recipients)

        def build(batch):
            return (
                _questions(qset, batch),
                {
                    "rules": [{"id": f"r{n}", "text": r["text"]} for n, r in enumerate(batch, 1)],
                    "operation": OPERATIONS.get(operation, operation),
                    "output": output,
                    "from": sender_name,
                    "to": recipient_names,
                    "context": judge_context,
                },
            )

        judge_context = ctx
        batches = J.pack(rules, build)
        truncated = task_gate and batches is None
        if truncated:
            # Trim what is sent to Decide, leaving the full write and each rule intact.
            excerpt = json.dumps({k: v for k, v in ctx.items() if k != "facts"}, default=str)
            while batches is None and (output or excerpt):
                if len(output) >= len(excerpt):
                    output = output[: len(output) // 2]
                else:
                    excerpt = excerpt[: len(excerpt) // 2]
                    judge_context = {"facts": ctx["facts"], "context_excerpt": excerpt}
                batches = J.pack(rules, build)
            if batches is None:
                return _decided({**verdict, "outcome": "unchecked", "error": "too_large"})
        if batches is None:
            return _decided({**verdict, "outcome": "too_large", "broken": [r["id"] for r in rules]})
        if most_calls is not None and len(batches) > most_calls:
            return _decided({**verdict, "outcome": "unchecked", "error": "too_many_calls"})
        gate = gates(rules, draft, is_person, advisory=advisory)
        engine = B.server_engine(store, c, primary, first_only=first_only, gate=gate)
        if engine is None:
            capped = B.over_spend_cap(c, store.settings, gate=gate)
            return _decided({**verdict, "outcome": "unchecked", "error": "budget" if capped else "no_engine"})
    except Exception as exc:  # nothing is reserved yet; the write fails, never goes unchecked
        LOG.exception("Rule check failed")
        raise Problem("rule_check", CHECK_FAILED, 503, retryable=True) from exc

    @SRC.scoped("rule-check")
    def finish():
        return _asked(
            store,
            engine,
            verdict,
            batches,
            qset=qset,
            level=level,
            gate=gate,
            is_person=is_person,
            truncated=truncated,
        )

    return finish


def _asked(store, engine, verdict, batches, *, qset, level, gate, is_person, truncated):
    """`prepare_as`'s verdict once the judge has answered. Holds no connection while it asks."""
    author, operation, draft = verdict["author"], verdict["operation"], verdict["draft"]
    rules, key, task_gate = verdict["rules"], verdict["digest"], verdict["task_gate"]
    pending, unasked = [], []  # reserved calls not yet made, and those a call gave back unasked (`reserve_gate`)
    asked = []  # the `judge.call` details of the calls made, all written once the last has answered (`_settle`)
    try:
        reserved = reserve_gate(store, author, len(batches)) if gate else reserve_rules(store, is_person, len(batches))
        if not isinstance(reserved, list):
            return {**verdict, "outcome": "unchecked", "error": "day_cap"}
        pending = list(reserved)

        def spent(asked):
            """One reserved call used: made (`asked`), or given back."""
            if pending:
                done = pending.pop()
                if not asked:
                    unasked.append(done)

        broken, failed, errors = [], [], []
        # A task check or a Warn-only check has one deadline across all batches. Batches beyond it are unchecked
        # (`timeout`), asking nothing.
        until = monotonic() + deadline(level) if task_gate or all(r["if_broken"] == "warn" for r in rules) else None
        for batch, questions, state in batches:
            left = None if until is None else until - monotonic()
            if left is not None and left <= 0:
                failed += [r["id"] for r in batch]
                errors.append("timeout")
                spent(False)
                continue
            found, error, detail = _judged(
                store, engine, qset, level, operation, batch, questions, state, draft, is_person, left, gate
            )
            spent(error not in UNASKED)
            asked += [detail] if detail else []
            if found is None:
                failed += [r["id"] for r in batch]
                errors.append(error)
            else:
                broken += found
        # A truncated verdict must never be reused as a check of the full text, nor a partial one as a whole check: the
        # next try asks again. A complete verdict is cached as a plain list of the rules it broke.
        complete = None if failed or truncated else (key, broken)
        try:
            call = _settle(store, asked, unasked, complete)
        except sqlite3.Error:
            if complete is None:
                raise
            # The cache only saves a later call: without it the calls are still recorded, and the verdict the judge gave
            # stands, so a refusal or a hold is never lost to it.
            LOG.exception("A rule check's verdict could not be cached")
            call = _settle(store, asked, unasked)
        if failed and task_gate:
            # One transient failure must never downgrade a different failure in another batch.
            errors.sort(key=lambda error: error in TASK_GATE_WARN)
        if failed and len(failed) == len(rules):
            return {**verdict, "outcome": "unchecked", "error": errors[0], "call": call}
        if failed:
            # Some calls answered and some did not (the judge out part-way): what was found holds or warns, and the
            # rules not judged are recorded unchecked.
            return {
                **verdict,
                "broken": broken,
                "outcome": "broken" if broken else "pass",
                "call": call,
                "error": errors[0],
                "unchecked_rules": failed,
            }
        return {**verdict, "broken": broken, "outcome": "broken" if broken else "pass", "call": call}
    except Exception as exc:
        # Only the judge being out fails open (`_ask` turns its failures into error codes: a timeout, an error, a
        # malformed answer, the breaker). Anything else is a fault here: the write fails, never goes unchecked, and
        # the calls it made are recorded and the reserved ones it did not make go back.
        LOG.exception("Rule check failed")
        try:
            _settle(store, asked, [*pending, *unasked])
        except Exception:  # the 503 below is the answer; a hit left over only ages out of its day
            LOG.exception("Recording a failed rule check's calls failed")
        raise Problem("rule_check", CHECK_FAILED, 503, retryable=True) from exc


def structured_check(c, author, operation, *, targets=(), contacts=()):
    """The Directory's structured check (backend/entities/rules.py) of one write, read in the caller's transaction: None
    when no structured rule is in force."""
    if not DR.in_force(c):
        return None
    return DR.check(c, author, list(targets), operation, contacts=list(contacts))


def exact_check(c, author, action, params, recipients=(), place=None):
    """The rules in force for this write whose typed check (org_rules.exact_check) is about `action` and that `params`
    break, strictest first: each {id, version, text, if_broken, reason}. Empty when none is. Stateless and engine-free (it
    reads the rules and the params, nothing else), so it runs inside the write's transaction, under its lock."""
    broken = []
    for row in R.matching(c, author, recipients, place):
        reason = R.exact_broken(row["exact_check"], action, params)
        if reason:
            broken.append(
                {
                    "id": row["id"],
                    "version": row["version"],
                    "text": row["text"],
                    "if_broken": row["if_broken"],
                    "reason": reason,
                }
            )
    return sorted(broken, key=lambda r: -STRICT[r["if_broken"]])


def _emails(c, actors):
    """The addresses of the people among `actors`. A structured rule reads a person's address as its entity (the email
    identifier) and as the organization whose domain it is."""
    out = []
    for actor in actors:
        if H.is_human(actor):
            row = c.execute("SELECT email FROM humans WHERE id=?", (H.actor_id(actor),)).fetchone()
            if row and row[0]:
                out.append(str(row[0]).strip().lower())
    return out


def structured_verdict(
    c,
    author,
    sender,
    via,
    operation,
    recipients,
    *,
    targets=(),
    contacts=(),
    context=None,
    obj="",
    place=None,
    attempt_id="",
    origin=None,
    draft=False,
):
    """One write's structured verdict, shaped as `apply` reads a verdict: check "structured", outcome "held" (a block, an
    escalation, or a check that could not complete, with `error` its class) or "warn". None when no structured rule is in
    force or none applies. `targets` and `contacts` are kept on the verdict and its hold, so a later check reads the same
    input."""
    result = structured_check(c, author, operation, targets=targets, contacts=contacts)
    if result is None or result["outcome"] == "clear":
        return None
    rules = [*result["held"], *result["warned"]]
    return {
        "check": "structured",
        "author": author,
        "sender": sender or author,
        "via": via or "",
        "operation": operation,
        "recipients": list(recipients),
        "targets": sorted(set(targets)),
        "contacts": sorted(set(contacts)),
        "rules": rules,
        "digest": "",
        "broken": [r["id"] for r in result["held"] if r["id"]],
        "outcome": result["outcome"],
        "error": result["error"],
        "held": result["held"],
        "warned": result["warned"],
        "call": None,
        "cached": False,
        "draft": draft,
        "matched": sorted((r["id"], r["version"]) for r in rules if r["id"]),
        "place": place,
        "origin": origin,
        "attempt_id": attempt_id or "",
        "context": context or {},
        "obj": obj or "",
    }


def _structured_hold_verdict(c, hold, people, place):
    """A structured hold's input checked again now, as the hold was checked (its author, input, targets and contacts)."""
    shown, prov = hold_input(hold), hold_provenance(hold)
    return structured_verdict(
        c,
        hold["author"],
        prov.get("authenticated") or hold["author"],
        prov.get("via") or "",
        hold["operation"],
        people,
        targets=shown.get("targets") or [],
        contacts=shown.get("contacts") or [],
        context=shown.get("context") or None,
        obj=shown.get("obj") or "",
        place=place,
        attempt_id=prov.get("attempt_id") or "",
        origin=prov.get("origin"),
    )


def _warn_structured(c, verdict, warned, tell, payload=None):
    """A structured Warn rule's line on the recipient's copy, written, saved and told as a judged warn is."""
    author, operation = verdict["author"], verdict["operation"]
    strictest = max(warned, key=lambda r: STRICT[r["if_broken"]])
    H.event(
        c,
        author,
        "rules.warned",
        "org_rule:" + strictest["id"],
        {"operation": operation, "rules": [r["id"] for r in warned], "cached": False},
    )
    told = f"Your {written(operation)} was delivered with a warning: it may break the rule '{strictest['text']}'."
    saved = rule_breaks.record(c, verdict, warned, payload)
    if tell and not saved:
        _tell_bot(c, author, told)
    return {
        "warned": {"rules": [{"id": r["id"], "text": r["text"]} for r in warned], "text": told},
        **({"breaks": saved} if saved else {}),
    }


def _structured_apply(c, verdict, payload, replay, tell, judged_text=None, private_to=None):
    """A structured verdict inside the write. The Directory's check runs again here on the same input (it calls no engine,
    so it runs under the write's lock), and what it finds now holds the write. A check that cannot complete holds it too
    (fail closed; its class is the reason). A judged block the verdict was checked with (`judged`) holds it with the
    structured rules, so one waiver covers the whole hold. Nothing that holds is ever let through as unchecked."""
    now = DR.check(
        c, verdict["author"], verdict.get("targets") or [], verdict["operation"], contacts=verdict.get("contacts") or []
    )
    judged = verdict.get("judged")
    judged_held = holding_rules(judged) if holds(judged) else []
    if now["outcome"] != "held" and not judged_held:
        return _warn_structured(c, verdict, now["warned"], tell, payload) if now["outcome"] == "warn" else None
    found: dict[str, dict] = {}
    for r in [*now["held"], *judged_held]:
        found.setdefault(
            r["id"],
            {
                "id": r["id"],
                "text": r["text"],
                "if_broken": r.get("if_broken") or "block",
                "reviewer": r.get("reviewer"),
                "suggested_by": r.get("suggested_by") or "",
                "version": r.get("version") or 0,
            },
        )
    broken = list(found.values())
    strictest = max(broken, key=lambda r: STRICT[r["if_broken"]])
    matched = {(r["id"], r["version"]) for r in [*now["held"], *now["warned"]] if r["id"]}
    if judged:
        matched |= {tuple(x) for x in judged.get("matched") or []}
    hold_verdict = {
        **verdict,
        "rules": broken,
        "broken": [r["id"] for r in broken if r["id"]],
        "matched": sorted(matched),
        "digest": judged.get("digest", "") if judged else "",
        "cached": bool(judged and judged.get("cached")),
        "call": judged.get("call") if judged else None,
    }
    return _write_hold(
        c,
        hold_verdict,
        broken,
        strictest,
        strictest["if_broken"],
        False,
        payload,
        replay,
        tell,
        check="structured",
        error=now["error"],
        judged=judged_text,
        private_to=private_to,
    )


def _rule_editor(c, who, hold, auth):
    """Whether `who` may change a rule the hold broke, so may waive a structured hold once: its editor (suggested_by), or
    whoever may manage the rule (`R.may_manage`: a lead of a group in its Who, a bot's manager, the owner and the Admins).
    A hold no rule names (a check that could not complete) is the owner's and the Admins' to waive."""
    rule_ids = json.loads(hold["rule_ids"] or "[]")
    ctx = R._ctx(c)
    if not rule_ids:
        return R.may_manage(c, auth, who, {"everyone": True}, ctx)
    for rid in rule_ids:
        row = c.execute("SELECT * FROM org_rules WHERE id=?", (rid,)).fetchone()
        if not row:
            continue
        if row["suggested_by"] == who.actor or R.may_manage(c, auth, who, R._row(row)["who"], ctx):
            return True
    return False


def mail_unprepared(c, found, to, cc, subject, body, contacts=()):
    """A mail whose judged check could not be prepared (rule_gate's fallback): the Directory's structured rules still decide
    it inside the write, and fail closed. No engine is asked, so there is no judged verdict to apply."""
    author, sender, via = found
    key = mail_digest(to, cc, subject, body)
    output = (f"Subject: {subject}\n\n" if subject else "") + body
    recipients = mail_recipients(c, [*to, *cc])
    verdict = structured_verdict(
        c,
        author,
        sender,
        via,
        "mail",
        _people(recipients, author),
        contacts=sorted(set(contacts)),
        context={"to": [a.lower() for a in [*to, *cc]]},
    )
    return mail_decide(
        c, {"author": author, "key": key, "output": output, "approved": None, "check": None, "verdict": verdict}
    )


def _letter_input(letter):
    """A letter's check input: its text for the reviewer (the addressee and address; the proof is the letter itself),
    the contact its addressee resolves by (`name:`, as backend/entities/store.py reads it) and its context."""
    to = json.loads(letter["recipient"] or "{}")
    lines = [to.get("name") or "", to.get("line1") or "", to.get("line2") or ""]
    lines.append(" ".join(x for x in (to.get("city"), to.get("state"), to.get("postal_code")) if x))
    address = ", ".join(x for x in lines if x)
    proof = f"\nProof: /api/v2/files/{letter['proof_blob_id']}" if letter.get("proof_blob_id") else ""
    output = f"Letter {letter['id']} to {address}{proof}"
    return output, ["name:" + str(to.get("name") or "")], {"to": [address]}


def letter_prepare(store, primary, found, letter):
    """The org rule check of one letter a bot sends, before its write: what `mail_decide` needs. Letters meet the
    Directory's structured rules (channel `letter`), which fail closed; its addressee resolves by name. A letter the
    reviewer chose to send anyway (Send anyway on its hold) passes once, as an approved mail does."""
    author, sender, via = found
    output, contacts, context = _letter_input(letter)
    with store.read() as c:
        approved = mail_approved(c, author, letter["id"], "letter")
        verdict = structured_verdict(c, author, sender, via, "letter", [], contacts=contacts, context=context)
    check = recheck(store, primary, approved) if approved else None
    return {
        "operation": "letter",
        "author": author,
        "key": letter["id"],
        "output": output,
        "approved": approved,
        "check": check,
        "verdict": check[1] if check else verdict,
    }


def letter_unprepared(c, found, letter):
    """A letter whose check could not be prepared: the structured rules still decide it inside the write (fail closed),
    as `mail_unprepared` does for a mail."""
    author, sender, via = found
    output, contacts, context = _letter_input(letter)
    verdict = structured_verdict(c, author, sender, via, "letter", [], contacts=contacts, context=context)
    return mail_decide(
        c,
        {
            "operation": "letter",
            "author": author,
            "key": letter["id"],
            "output": output,
            "approved": None,
            "check": None,
            "verdict": verdict,
        },
    )


def preflight(
    store,
    primary,
    who,
    operation,
    output,
    recipients=(),
    context=None,
    obj="",
    draft=False,
    skip=(),
    place=None,
    *,
    contacts=(),
    targets=(),
    most_calls=None,
    task_gate=False,
):
    """The stable entry for a write one identity makes (core's `threads.post` calls it): `check_as` for the principal,
    sender and route `checked_as` reads from `who`. `place`: the write's place, or a function of (c, principal,
    recipients) (`place_for`). Returns the verdict `apply` reads, or None when nothing is checked. The Directory's
    structured rules run on the same write: a structured hold carries the judged verdict it was checked with (`judged`),
    so a block of either holds it; a structured Warn rides on a judged verdict (`structured_warned`). `contacts` are the
    addresses the write goes to (a mail's), `targets` the entities it is about; a person recipient's address is one too."""
    if not checked_as(who, store.settings.assistant_bot):
        return None
    with store.read() as c:
        finish = prepare(
            c,
            store,
            primary,
            who,
            operation,
            output,
            recipients,
            context,
            obj,
            draft,
            skip,
            place,
            contacts=contacts,
            targets=targets,
            most_calls=most_calls,
            task_gate=task_gate,
        )
    return finish()


def prepare(
    c,
    store,
    primary,
    who,
    operation,
    output,
    recipients=(),
    context=None,
    obj="",
    draft=False,
    skip=(),
    place=None,
    *,
    contacts=(),
    targets=(),
    most_calls=None,
    task_gate=False,
):
    """`preflight` up to its call, on the caller's connection (`prepare_as`): returns what takes no argument and gives
    the verdict, to call once `c` is given back."""
    found = checked_as(who, store.settings.assistant_bot)
    if not found:
        return _decided(None)
    attempt_id = getattr(who, "attempt_id", "") or ""
    people = _people(recipients, found[0])
    structured = None
    if DR.in_force(c):
        where = _place_now(c, place, found[0], people)
        if where is None and callable(place):
            where = place(c, found[0], people)
        structured = structured_verdict(
            c,
            found[0],
            found[1],
            found[2],
            operation,
            people,
            targets=targets,
            contacts=sorted({*contacts, *_emails(c, people)}),
            context=context,
            obj=obj,
            place=where,
            attempt_id=attempt_id,
            draft=draft,
        )
    judged = prepare_as(
        c,
        store,
        primary,
        *found,
        operation,
        output,
        recipients,
        context=context,
        obj=obj,
        draft=draft,
        skip=skip,
        place=place,
        attempt_id=attempt_id,
        most_calls=most_calls,
        task_gate=task_gate,
    )
    if structured is None:
        return judged

    def finish():
        verdict = judged()
        if structured["outcome"] == "held":
            return {**structured, "judged": verdict} if verdict else structured
        return {**verdict, "structured_warned": structured["warned"]} if verdict else structured

    return finish


def inbound(
    store,
    primary,
    principal,
    operation,
    output,
    recipients=(),
    *,
    source,
    authenticated="",
    origin="",
    place=None,
    context=None,
    obj="",
):
    """The check for a message that came in from outside this server: a Slack message. The Slack bridge calls it.
    `principal` is who the message is held as: a roster person or bot, or the outside sender's actor. With no principal
    it is held as `source:origin`, which only Who everyone and With rules name, so no message skips the check.
    `authenticated` is the bridge's own actor (default: the principal), `source` the route ("slack") and `origin` the
    outside id. The verdict and any hold keep all of them. A message
    held here needs its own replayer (`replayer`), registered by the bridge, or Send anyway refuses it."""
    held_as = principal or f"{source}:{origin}"
    return check_as(
        store,
        primary,
        held_as,
        authenticated or held_as,
        source,
        operation,
        output,
        recipients,
        context=context,
        obj=obj,
        place=place,
        origin={"source": str(source), "origin": str(origin or "")},
    )


def refused(problem):
    """The verdict for a write whose audience the caller may not name (`Problem`: an unknown or hidden recipient, a thread
    they cannot read). Nothing can be judged, so nothing may go: `apply` raises it inside the write. There, a saved retry
    has already replayed its answer, so the retry of a write that went still answers as it did."""
    return {"refused": problem}


def _task_gate_warns(verdict):
    return verdict.get("task_gate") and verdict.get("error") in TASK_GATE_WARN


def _with_task_gate_warning(c, verdict, gate=None, *, tell=False):
    """Add the unchecked batch warning to a task write that will go through."""
    if not _task_gate_warns(verdict):
        return gate
    reason = TASK_GATE_WARN[verdict["error"]]
    line = f"Warning: {reason}, so some company rules could not be checked."
    if tell:
        _tell_bot(c, verdict["author"], line)
    ids = set(verdict.get("unchecked_rules") or [r["id"] for r in verdict["rules"]])
    warned_rules = [{"id": r["id"], "text": r["text"]} for r in verdict["rules"] if r["id"] in ids]
    if gate is None:
        return {"warn": line, "warned": {"rules": warned_rules, "text": line}}
    warned = gate["warned"]
    known = {r["id"] for r in warned["rules"]}
    return {
        **gate,
        "warn": line,
        "warned": {
            **warned,
            "rules": [*warned["rules"], *(r for r in warned_rules if r["id"] not in known)],
            "text": f"{warned['text']}\n{line}",
        },
    }


def fails_closed(verdict):
    """The Block or Escalate rules a bot's unchecked verdict left unchecked, which `_fail_closed` holds the write on
    (the day's calls spent, Decide out, a timeout); empty for a person's own write, a draft, Decide not configured or
    rules changed under the check."""
    if not verdict or "refused" in verdict or "applied" in verdict or verdict.get("check") == "structured":
        return []
    if verdict.get("draft") or H.is_human(verdict.get("author")):
        return []
    if verdict.get("outcome") != "unchecked" and not verdict.get("unchecked_rules"):
        return []
    if verdict.get("error") in (*UNCONFIGURED, "rules_changed") or _task_gate_warns(verdict):
        return []
    rules = verdict.get("rules") or []
    unchecked = set(verdict.get("unchecked_rules") or [r["id"] for r in rules])
    return [r for r in rules if r["id"] in unchecked and r.get("if_broken") in ("block", "escalate")]


def holding_rules(verdict):
    """The rules a verdict holds the write on: the Block or Escalate rules found broken, then those `fails_closed`."""
    if not verdict or verdict.get("check") == "structured" or "refused" in verdict:
        return []
    broken = []
    if verdict.get("outcome") in ("broken", "too_large"):
        broken = [r for r in verdict["rules"] if r["id"] in verdict["broken"] and r["if_broken"] != "warn"]
    return broken + [r for r in fails_closed(verdict) if r not in broken]


def holds(verdict):
    """Whether a verdict will hold the write (so a caller skips the write's own later checks: a block skips them, and
    so does a refusal). A bot's unchecked verdict on a Block or Escalate rule holds too (`fails_closed`): Send anyway, a replay
    or an approved mail never takes it for a pass."""
    if verdict and "refused" in verdict:
        return True
    if verdict and verdict.get("check") == "structured":
        return verdict["outcome"] == "held"
    return bool(holding_rules(verdict))


# ----------------------------------------------------------------------------- inside the write
def _day(at=None):
    return (at or H.now())[:10] + "T00:00:00"


def _present(c, actor):
    """A person who can act on a hold now: on the roster, not marked as left, their sign-in not turned off."""
    from .auth import standing

    pid = H.actor_id(actor) if actor else ""
    return bool(pid and H.human(c, pid) and not standing(c, pid))


def owner_or_admin(c):
    """The team owner, else the first Admin, who is on the team: whoever decides a hold nobody nearer the bot can."""
    from . import access

    for email in access.owner_and_admin_emails(c):
        row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
        if row and _present(c, row["id"]):
            return H.human_actor(row["id"])
    return None


def reviewer_for(c, author, rules):
    """Who reviews a hold: a broken rule's named reviewer, else for a person's hold the editor of a rule it broke (still
    on the team), else for a bot's the first person up its chain, its operator, the default person (screening's
    `person_for`), else the team owner, else an Admin; each one still on the team. Never a bot. None only when the team
    has none of them: the hold is then the owner's and Admins' (`_reader`)."""
    for rule in rules:
        pid = rule.get("reviewer")
        if pid and _present(c, pid):
            return H.human_actor(pid)
    if H.is_human(author):
        for rule in rules:
            editor = rule.get("suggested_by") or ""
            if H.is_human(editor) and _present(c, editor):
                return editor
        return owner_or_admin(c)
    from .report_managers import person_above
    from .screening import person_for

    slug = H.actor_id(author)
    above = person_above(c, slug)
    if above and _present(c, above):
        return H.human_actor(H.actor_id(above))
    found = person_for(c, slug)
    if found and _present(c, found):
        return found
    return owner_or_admin(c)


@SRC.scoped("rule-check")
def _tell_bot(c, author, text):
    """A note on the bot's next run, as Tico (a plain row: a paused bot's note waits, nothing is refused)."""
    if not H.is_bot(author):
        return
    row = {
        "id": H.new_id(),
        "from_actor": H.TICO_ACTOR,
        "to_actor": author,
        "body": text[: H.NOTE_MAX],
        "created_at": H.now(),
    }
    c.execute(
        "INSERT INTO notes(id,from_actor,to_actor,body,created_at) VALUES (:id,:from_actor,:to_actor,:body,:created_at)",
        row,
    )
    H.event(c, H.TICO_ACTOR, "note.create", row["id"], {"to": author, "org_rule": True})


def _author_name(c, author):
    """The name a held write's author is called by: a person's, or a bot's display name."""
    if H.is_human(author):
        return H.person_name(c, H.actor_id(author)) or H.actor_id(author)
    return (H.bot(c, H.actor_id(author)) or {}).get("display_name") or H.actor_id(author)


def _strictest_first(broken, strictest):
    """`broken` with the rule the hold is on first, then the others by STRICT, strictest first."""
    rest = [r for r in broken if r["id"] != strictest["id"]]
    rest.sort(key=lambda r: -STRICT.get(r.get("if_broken"), 0))
    return [strictest, *rest] if any(r["id"] == strictest["id"] for r in broken) else rest


def review_title(rule):
    """A review task's title: the rule its holds broke, one line, cut at REVIEW_TITLE_MAX. It names no one; the held
    text is never in it, nor in the body (only the hold's own card shows that, to the people who may read it)."""
    raw = rule.get("text") if isinstance(rule, dict) else rule
    text = " ".join(str(raw or "").split())
    title = REVIEW_TITLE_RULE.format(rule=text) if text else REVIEW_TITLE
    return title if len(title) <= REVIEW_TITLE_MAX else title[: REVIEW_TITLE_MAX - 1].rstrip() + "\u2026"


def open_review(c, rule_id, reviewer):
    """The open review task of `reviewer` for holds of rule `rule_id` still held, oldest first; None when there is none.
    A seek of org_rule_holds_reviewer."""
    if not rule_id or not reviewer:
        return None
    row = c.execute(
        "SELECT h.task_id FROM org_rule_holds h JOIN tasks t ON t.id=h.task_id WHERE h.reviewer=? AND h.state='held' "
        "AND h.task_id IS NOT NULL AND json_extract(h.verdict,'$.rule')=? AND t.status='open' "
        "ORDER BY h.created_at LIMIT 1",
        (reviewer, rule_id),
    ).fetchone()
    return row[0] if row else None


@SRC.scoped("rule-check")
def _review_task(c, hold_id, author, rule, reviewer):
    """The review task for a rule's holds (or an appeal's). Its title names the rule (`review_title`), never who broke
    it or what was held: the held text is on each hold's card, drawn on the task and on its Needs you item for the
    people who may read the hold. Later holds of the rule for this reviewer join it (`open_review`)."""
    body = (
        "Messages or outputs held by this rule wait for your decision. Each one is on this task's card: keep them "
        "blocked, send them anyway, or edit the rule.\n\nHold: " + hold_id
    )
    from . import person_asks

    task = person_asks.task_for(
        c,
        H.TICO_ACTOR,
        review_title(rule),
        body,
        reviewer,
        question="Keep them blocked, send them anyway, or edit the rule?",
        why="A rule held what a bot wrote, and you review what it holds.",
        labels=[REVIEW_LABEL],
        deduplicate=False,
    )
    return task["id"]


def _open_task(c, task_id):
    """`task_id` while that review task is still open, else None. A review task its reviewer (or Tico) closed or marked
    done is never reused: a hold attached to it afterwards would reach nobody, and closing it decided none of its holds."""
    if not task_id:
        return None
    row = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    return task_id if row and row[0] not in ("done", "closed") else None


def appeal_line(c, hold_id, reviewer, author=""):
    """How a bot's held output is appealed (its own `tico rules appeal`). A person's hold has no such line: they ask the
    reviewer themselves."""
    if author and H.is_human(author):
        return ""
    name = H.person_name(c, H.actor_id(reviewer)) if reviewer else ""
    return f"Think it's wrong? Ask {name or 'your manager'}: `tico rules appeal {hold_id}`"


def current_obj(c, obj):
    """What a check's object (`<task id>@<version>`) is now: the task's current version, "" once it is gone. Any other
    object is taken as it is."""
    tid, sep, _ = str(obj or "").rpartition("@")
    if not sep or not tid:
        return obj or ""
    row = c.execute("SELECT version FROM tasks WHERE id=?", (tid,)).fetchone()
    return f"{tid}@{row[0]}" if row else ""


def decided(gate):
    """A verdict already applied (Send anyway's new check of rules changed since the hold): `apply` hands back its gate
    as it is, so the replayed write puts a new Warn's line on the recipient's copy with no second check."""
    return {"applied": gate} if gate else None


def changed(c, verdict, author=None, operation="", recipients=(), place=None):
    """A write whose destination or object moved between its check and its write: delivered unchecked (the engine is
    never called inside the write), with a `rules.unchecked` event, reason `changed`. With no verdict (nothing was
    checked for the old destination), one is made from the rules matching the new one and its place."""
    if verdict:
        return {**verdict, "outcome": "unchecked", "error": "changed", "broken": []}
    if not author or not on(c):
        return None
    recipients = sorted({r for r in recipients if r and r != author})
    rules = _rule_rows(R.matching(c, author, recipients, place))
    if not rules:
        return None
    return {
        "author": author,
        "sender": author,
        "via": "",
        "operation": operation,
        "recipients": recipients,
        "rules": rules,
        "digest": "",
        "broken": [],
        "outcome": "unchecked",
        "error": "changed",
        "call": None,
        "cached": False,
        "draft": False,
        "matched": sorted((r["id"], r["version"]) for r in rules),
        "place": place,
        "origin": None,
        "attempt_id": "",
        "context": {},
        "obj": "",
    }


def _people(recipients, author):
    """The recipients as a check names them: sorted, without blanks and without the author."""
    return sorted({r for r in recipients or () if r and r != author})


def _same_rules(c, verdict):
    """Whether the rules in force now for a judged verdict's write are the ones it checked."""
    now = {
        (r["id"], r["version"]) for r in R.matching(c, verdict["author"], verdict["recipients"], verdict.get("place"))
    }
    checked = verdict.get("matched")
    checked = (
        {tuple(x) for x in checked} if checked is not None else {(r["id"], r["version"]) for r in verdict["rules"]}
    )
    return now == checked


def apply(
    c,
    verdict,
    payload=None,
    replay=None,
    tell=False,
    obj_now=None,
    audience_now=None,
    judged=None,
    private_to=None,
):
    """The verdict inside the write. Returns None to deliver as is; {"warn": line, ...} to deliver with the warning
    line on the recipient's copy; {"held": view} to write nothing and answer with the hold. `payload` is the text the
    reviewer reads, `replay` what Send anyway needs to run the normal write. `tell` also leaves the bot a note (a
    write the bot does not see answered: a completion reply, an automation). `obj_now`: the object as the write reads
    it (`current_obj`). Moved since the check, a verdict that holds still holds (a version bump never releases a
    Block); any other comes back as {"moved": True}, and the caller does not write: its next try checks again.
    `audience_now`: the recipients the write reads now (the route's audience, read inside the write). Every verdict
    belongs to the audience it checked, including a route recorded with `outcome=no_rules` when no rule matched,
    so a different one comes back as {"moved": True}. A refused verdict
    (`refused`) raises its error here, so the write fails with it. `judged`: the whole text the check judged, when the
    reviewer's `payload` leaves some of it out (a private task's words): a hold keeps it where only Send anyway's
    recheck reads it (`hold_input`), never shown. `private_to`: {private task id: the recipients the write reaches only
    through that task}; a hold lists them only to a reader who may read one of those tasks (`_shown_to`)."""
    if verdict and "refused" in verdict:
        raise verdict["refused"]
    if verdict and "applied" in verdict:
        return verdict["applied"]
    if not verdict or verdict.get("draft"):
        return None
    if verdict.get("outcome") == "no_rules":
        # Checked against no rule for one audience: a different audience now, or an enforcing rule that now covers it,
        # is checked before anything is written.
        if (
            audience_now is not None
            and "recipients" in verdict
            and _people(audience_now, verdict.get("author")) != list(verdict["recipients"])
        ):
            return {"moved": True}
        return (
            {"moved": True} if in_force(c, asking(verdict.get("place"))) and _enforcing_now(c, verdict, set()) else None
        )
    if obj_now is not None and verdict.get("obj") and obj_now != verdict["obj"] and not holds(verdict):
        return {"moved": True}
    author, operation = verdict["author"], verdict["operation"]
    if audience_now is not None and _people(audience_now, author) != list(verdict["recipients"]):
        return {"moved": True}
    if verdict.get("check") == "structured":
        return _structured_apply(c, verdict, payload, replay, tell, judged, private_to)
    rules: list[dict[str, Any]] = verdict.get("rules") or []
    if verdict["outcome"] in ("broken", "too_large") and not _same_rules(c, verdict):
        # The rules in force now must be the ones checked: a rule edited, retired or added since is a new check, which
        # cannot run here (no engine under the write lock). A Block or Escalate rule found broken still holds while
        # the version it was checked at is in force (an unrelated rule's edit never releases it); else the output
        # goes through unchecked.
        verdict = _still_broken(c, verdict, rules)
    if verdict["outcome"] in ("pass", "unchecked") and not _same_rules(c, verdict):
        checked = {tuple(x) for x in verdict.get("matched") or [(r["id"], r["version"]) for r in rules]}
        if _enforcing_now(c, verdict, checked):
            # A Block or Escalate rule edited or added since the check: the write goes back to be checked again.
            return {"moved": True}
    if verdict["outcome"] == "unchecked" or verdict.get("unchecked_rules"):
        H.event(
            c,
            author,
            "rules.unchecked",
            operation,
            {
                "operation": operation,
                "reason": verdict.get("error") or "unchecked",
                "rules": verdict.get("unchecked_rules") or [r["id"] for r in verdict["rules"]],
                **({"call": verdict["call"]} if verdict.get("call") else {}),
            },
        )
    verdict = _fail_closed(c, verdict)
    if verdict["outcome"] not in ("broken", "too_large"):
        warned = verdict.get("structured_warned")
        gate = _warn_structured(c, verdict, warned, tell, payload) if warned else None
        return _with_task_gate_warning(c, verdict, gate, tell=tell)
    broken = [r for r in verdict["rules"] if r["id"] in verdict["broken"]]
    if not broken:
        return None
    too_large = verdict["outcome"] == "too_large"
    strictest = max(broken, key=lambda r: STRICT[r["if_broken"]])
    mode = strictest["if_broken"]
    if too_large and mode == "warn":
        # Every rule it meets is Warn: delivered, its line saying it went unchecked. A Block or Escalate rule holds it.
        # `local` is a cause here the caller put on this path (the day's calls spent: backend/task_rule_gate.py).
        cause = verdict.get("local") or "too_large"
        H.event(
            c,
            author,
            "rules.unchecked",
            operation,
            {"operation": operation, "reason": cause, "rules": [r["id"] for r in broken]},
        )
        could_not = "was too long to check" if cause == "too_large" else "could not be checked"
        line = f"Warning: {_author_name(c, author)}'s message {could_not} against the rule '{strictest['text']}'."
        told = (
            f"Your {written(operation)} was delivered with a warning: it "
            + ("is too long to check" if cause == "too_large" else "could not be checked")
            + f" against the rule '{strictest['text']}'."
        )
        if tell:
            _tell_bot(c, author, told)
        return {
            "warn": line,
            "warned": {"rules": [{"id": r["id"], "text": r["text"]} for r in broken], "text": told, "too_large": True},
        }
    if mode == "warn":
        H.event(
            c,
            author,
            "rules.warned",
            "org_rule:" + strictest["id"],
            {"operation": operation, "rules": [r["id"] for r in broken], "cached": verdict["cached"]},
        )
        told = f"Your {written(operation)} was delivered with a warning: it may break the rule '{strictest['text']}'."
        # Each Warn rule broken is saved, for a person to answer "Yes, block" or "Don't block" (backend/rule_breaks.py):
        # that answer is what the bot hears, so no note goes now.
        saved = rule_breaks.record(c, verdict, broken, payload)
        if tell and not saved:
            _tell_bot(c, author, told)
        gate = {
            "warned": {"rules": [{"id": r["id"], "text": r["text"]} for r in broken], "text": told},
            **({"breaks": saved} if saved else {}),
        }
        return _with_task_gate_warning(c, verdict, gate, tell=tell)
    return _write_hold(
        c,
        verdict,
        broken,
        strictest,
        mode,
        too_large,
        payload,
        replay,
        tell,
        judged=judged,
        private_to=private_to,
    )


def _still_broken(c, verdict, rules):
    """A broken or too-large verdict whose rules changed since its check, narrowed to the Block or Escalate rules
    still in force at the version checked (both confirmed breaks and unchecked enforcing rules kept separately); with
    none left, unchecked (`rules_changed`)."""
    now = {
        (r["id"], r["version"]) for r in R.matching(c, verdict["author"], verdict["recipients"], verdict.get("place"))
    }
    broken = set(verdict.get("broken") or [])
    unchecked = set(verdict.get("unchecked_rules") or [])
    kept_broken = [
        r for r in rules if r["id"] in broken and r["if_broken"] != "warn" and (r["id"], r["version"]) in now
    ]
    kept_unchecked = [
        r for r in rules if r["id"] in unchecked and r["if_broken"] != "warn" and (r["id"], r["version"]) in now
    ]
    kept = kept_broken + [r for r in kept_unchecked if r not in kept_broken]
    if not kept:
        return {**verdict, "outcome": "unchecked", "error": "rules_changed"}
    out = {
        **verdict,
        "rules": kept,
        "broken": [r["id"] for r in kept_broken],
        "outcome": verdict["outcome"] if kept_broken else "unchecked",
        "matched": [(r["id"], r["version"]) for r in kept],
    }
    if kept_unchecked:
        out["unchecked_rules"] = [r["id"] for r in kept_unchecked]
    else:
        out.pop("unchecked_rules", None)
    return out


def _enforcing_now(c, verdict, checked):
    """Whether a Block or Escalate rule covers the write now that its check did not judge (`checked`: the (id,
    version) pairs it judged)."""
    return any(
        r["if_broken"] in ("block", "escalate") and (r["id"], r["version"]) not in checked
        for r in R.matching(c, verdict["author"], verdict.get("recipients") or [], verdict.get("place"))
    )


def _fail_closed(c, verdict):
    """An unchecked verdict on a Block or Escalate rule holds the write, as a text too long to check does: Decide out, a
    timeout, the day's or the month's cap. Only Decide not configured at all (`UNCONFIGURED`) lets it through, saying
    it could not check, and so does a check whose rules changed under it (`rules_changed`): the write re-read the rules
    in force and sent back any Block or Escalate rule it was not checked against, so what is left only warns. A Warn
    rule left unchecked is an advisory pass, its `rules.unchecked` event written above. Each such hold is charged to
    `gate.hold` (`_charge_hold`); with no room the write is refused, so an outage never makes holds without end. A
    write held because the day's calls were spent (task_rule_gate.held_locally) is charged the same way. A person's own
    write is never held for a check that failed, the day's calls spent included, and never refused for want of hold
    room: it goes through unchecked, its `rules.unchecked` event written."""
    if H.is_human(verdict.get("author")):
        if verdict["outcome"] == "too_large" and verdict.get("local") == "day_cap":
            # Put on the hold path for its spent calls, not found broken: unchecked, as any failed check of a person's.
            ids = verdict.get("unchecked_rules") or [r["id"] for r in verdict["rules"]]
            operation = verdict.get("operation") or ""
            H.event(
                c,
                verdict["author"],
                "rules.unchecked",
                operation,
                {"operation": operation, "reason": "day_cap", "rules": ids},
            )
            return {**verdict, "outcome": "unchecked", "error": "day_cap", "broken": [], "local": None}
        return verdict
    if verdict["outcome"] == "too_large" and verdict.get("local") == "day_cap":
        held = set(verdict.get("broken") or [])
        _charge_hold(c, verdict, [r["id"] for r in verdict["rules"] if r["id"] in held and r["if_broken"] != "warn"])
        return verdict
    if verdict["outcome"] != "unchecked" and not verdict.get("unchecked_rules"):
        return verdict
    if verdict.get("error") in (*UNCONFIGURED, "rules_changed") or _task_gate_warns(verdict):
        return verdict
    unchecked = set(verdict.get("unchecked_rules") or [r["id"] for r in verdict["rules"]])
    enforcing = [r["id"] for r in verdict["rules"] if r["id"] in unchecked and r["if_broken"] in ("block", "escalate")]
    if not enforcing:
        return verdict
    _charge_hold(c, verdict, enforcing)
    broken = sorted({*(verdict.get("broken") or []), *enforcing})
    return {**verdict, "outcome": "too_large", "local": verdict.get("error") or "unchecked", "broken": broken}


def _charge_hold(c, verdict, enforcing):
    """One hold of a write no check could read, charged to `gate.hold` for each enforcing rule it is held under and
    for the bot that wrote it: one rule or one bot stuck behind an outage never spends every other's room. Refused
    (503, try again) when any has none left."""
    if not enforcing:
        return
    from . import limits

    wants = {f"rule:{rid}": GATE_HOLD for rid in enforcing}
    author = str(verdict.get("author") or "")
    if H.is_bot(author):
        wants[f"bot:{H.actor_id(author)}"] = GATE_HOLD
    taken = limits.take(c, f"gate.hold:{H.new_id()}", wants)
    if isinstance(taken, limits.Limited):
        # The next try asks the check again, so it does not wait for room here: a check that answers needs none.
        raise Problem("rule_check", CHECK_FAILED, 503, retryable=True)


def _write_hold(
    c,
    verdict,
    broken,
    strictest,
    mode,
    too_large,
    payload,
    replay,
    tell,
    *,
    check="judged",
    error=None,
    judged=None,
    private_to=None,
):
    """The hold a write is held in, written and told. `broken` are the rules that hold it, `strictest` the one the hold
    is on and `mode` its outcome (`block` or `escalate`; an escalation with no reviewer is a block). `check` is the check
    that held it: `judged`, or `structured` with `error`, the class of a check that could not complete. Returns apply's
    answer: {"held": view, "rule", "hold_id"}."""
    author, operation = verdict["author"], verdict["operation"]
    target = "org_rule:" + strictest["id"] if strictest["id"] else "org_rule_check"
    reviewer = reviewer_for(c, author, broken)
    if mode == "escalate" and not reviewer:
        mode = "block"  # nobody to file a review task for: a Block the owner or an Admin can still release
    hold_id, nonce = H.new_id(), secrets.token_urlsafe(24)
    task_id = None
    if mode == "escalate" and reviewer:
        # One open review per rule and reviewer: a hold on the same rule joins it, from any author on any day.
        task_id = open_review(c, strictest["id"], reviewer) or _review_task(c, hold_id, author, strictest, reviewer)
    text = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True, default=str)
    # The whole text the check judged, kept only when the reviewer's copy leaves some of it out.
    judged = judged if isinstance(judged, str) or judged is None else json.dumps(judged, sort_keys=True, default=str)
    judged = judged if judged and judged != text else None
    body = (replay or {}).get("body") or {}
    if operation in ("answer", "reply"):
        text, text_refs = H.answer_text(
            H.message(c, replay["message"]), replay.get("text") or body.get("text") or "", text=text
        )
    else:
        text_refs = {}
    from .files import page_references

    text, text_refs = H.sourced_text(text, [{"file": fid} for fid in sorted(page_references(replay, c))], text_refs)
    # The run the output came from: Send anyway writes as the bot with it, so the run's private tasks and meetings are
    # checked against the destination again, as the original write was.
    # The check's own input (`input`) too: a rule changed since is checked on what this check was shown, and Send anyway
    # refuses once the object moved. `path` is the write's route, whose privacy guard Send anyway runs again.
    stored = {
        "text": text,
        **text_refs,
        "replay": replay,
        "provenance": {
            "attempt_id": verdict.get("attempt_id") or "",
            "path": PATH.get(),
            "authenticated": verdict.get("sender") or author,
            "via": verdict.get("via") or "",
            "place": verdict.get("place"),
            "origin": verdict.get("origin"),
            **({"task_gate": True} if verdict.get("task_gate") else {}),
        },
        "input": {
            "context": verdict.get("context") or {},
            "obj": verdict.get("obj") or "",
            # The entities and addresses the Directory walk started from: a structured recheck (Send anyway, an
            # approved mail or letter) walks from the same recipients. Older holds have neither and recheck without.
            **{k: list(verdict[k]) for k in ("targets", "contacts") if verdict.get(k)},
            # What the check read when the reviewer's text leaves some of it out (a private task's words). Only
            # `recheck` reads it: never a hold's view, its list, its events or its answer.
            **({"text": judged} if judged else {}),
        },
        # Recipients reached only through a private task, by task: never shown, read by `_shown_to` alone.
        **({"private_to": {t: sorted(set(a)) for t, a in private_to.items() if a}} if private_to else {}),
    }
    matched = (
        verdict["matched"]
        if verdict.get("matched") is not None
        else sorted((r["id"], r["version"]) for r in verdict["rules"])
    )
    detail = {
        "rule": strictest["id"],
        "outcome": mode,
        "broken": [r["id"] for r in broken],
        "too_large": too_large,
        "cached": verdict["cached"],
        "call": verdict.get("call"),
        "digest": verdict["digest"],
        "versions": {r["id"]: r.get("version") for r in verdict["rules"] if r["id"]},
        "matched": [list(x) for x in matched],
    }
    if check == "structured":
        detail.update({"check": check, "error": error})
    c.execute(
        "INSERT INTO org_rule_holds(id, operation, payload, author, destinations, rule_ids, "
        "verdict, nonce, state, reviewer, task_id, created_at, check_kind, expires_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            hold_id,
            operation,
            json.dumps(stored, default=str),
            author,
            json.dumps(verdict["recipients"]),
            # The rule the hold is on first, then the others strictest first: a card names the first.
            json.dumps([r["id"] for r in _strictest_first(broken, strictest) if r["id"]]),
            json.dumps(detail),
            nonce,
            "held",
            reviewer,
            task_id,
            H.now(),
            check,
            H.shift(H.now(), hours=HELD_HOURS),
        ),
    )
    action = "rules.escalated" if mode == "escalate" else "rules.blocked"
    H.event(
        c,
        author,
        action,
        target,
        {
            "hold": hold_id,
            "operation": operation,
            "rules": [r["id"] for r in broken],
            "cached": verdict["cached"],
            "reviewer": reviewer,
            **({"too_large": True} if too_large else {}),
            **({"task": task_id} if task_id else {}),
        },
    )
    if check == "structured" and error:
        why = f"the Contacts rules could not be checked ({error}), so it is held until a person checks it"
        quoted = ""
    else:
        why = "it broke the rule"
        if too_large:
            local = verdict.get("local")
            why = f"it {'could not be checked' if local else 'is too long to check'} against the rule"
        quoted = f" '{strictest['text']}'"
    told = (
        f"Your {written(operation)} was held: {why}{quoted}. "
        + ("It is waiting for review. " if mode == "escalate" else "")
        + appeal_line(c, hold_id, reviewer, author)
    ).strip()
    if tell:
        _tell_bot(c, author, told)
    view = {
        "id": hold_id,
        "outcome": "escalated" if mode == "escalate" else "blocked",
        "rules": [{"id": r["id"], "text": r["text"]} for r in broken if r["id"]],
        "operation": operation,
        "reviewer": H.person_name(c, H.actor_id(reviewer)) if reviewer else None,
        "text": told,
        **({"too_large": True} if too_large else {}),
    }
    return {"held": view, "rule": strictest, "hold_id": hold_id}


def warned_text(gate, text):
    """The recipient's copy: the warning line, then the text."""
    if gate and gate.get("warn"):
        return gate["warn"] + "\n\n" + (text or "")
    return text


def warn_line(gate):
    """The warning line alone (a mail's top line, an answer the writer builds itself), or ""."""
    return (gate or {}).get("warn") or ""


# A warning line as apply writes it (`warn`), alone in its paragraph at the head of a text warned_note built.
TASK_GATE_WARN_LINE = re.compile(
    r"Warning: (?:"
    + "|".join(re.escape(reason) for reason in TASK_GATE_WARN.values())
    + r"), so some company rules could not be checked\."
)
WARN_LINE = re.compile(
    r"Warning: [^\n]*'s message (?:may break|was too long to check against|could not be checked against) "
    r"the rule '[^\n]*'\."
)


def unwarned(text):
    """`text` without the warning lines a warned write put before it (warned_note's shape), the text kept whole: a
    copy kept and warned again carries one line, the current one."""
    text = text or ""
    while True:
        head, sep, rest = text.partition("\n\n")
        if not (WARN_LINE.fullmatch(head) or TASK_GATE_WARN_LINE.fullmatch(head)):
            return text
        text = rest if sep else ""


def warned_note(gate, note):
    """A note the warning line is put before, the note kept whole (a hand-off's note, a title change's note)."""
    line = warn_line(gate)
    if not line:
        return note
    return line + ("\n\n" + note if note else "")


def answer(gate):
    """What the write's answer carries for the bot: the hold, or the warning it was delivered with."""
    if not gate:
        return {}
    if gate.get("held"):
        return {"held": gate["held"]}
    if gate.get("warned"):
        return {"rule_warning": gate["warned"]}
    return {}


def held_note(c, author, rule):
    """The one line the person waiting on a held completion reply sees, without the text."""
    return f"{_author_name(c, author)}'s reply was held: it broke the rule '{rule['text']}'."


# ----------------------------------------------------------------------------- holds
def _hold(c, hold_id):
    row = c.execute("SELECT * FROM org_rule_holds WHERE id=?", (hold_id,)).fetchone()
    if not row:
        raise Problem("not_found", "There is no hold " + str(hold_id), 404)
    return dict(row)


def _reviewer_gone(c, hold):
    """The hold names no reviewer, or one who has left or whose sign-in is off."""
    return not (hold["reviewer"] and _present(c, hold["reviewer"]))


def _admin_reads_hold(c, who, hold, auth):
    """Whether an Admin (or the owner) reads a hold whose reviewer is missing or gone. App-only Tico support reads as an
    Admin everywhere else, but not here: a held output is the owner's and Admins' to read (PR 2004 follow-up)."""
    return who.support != "app" and auth.bot_admin(who) and _reviewer_gone(c, hold)


def _person_reviewer(c, who, hold, auth):
    """Whether a person may keep or send a person's held write: the reviewer it names, the author of a rule it broke, or
    anyone who may edit one of those rules (`R.may_manage`: a lead of a group in its Who, a bot's manager, the owner and
    the Admins). With the reviewer gone, app-only Tico support is left out of the Admins' part."""
    if hold["reviewer"] == who.actor:
        return True
    app_locked = who.support == "app" and _reviewer_gone(c, hold)
    ctx = None
    for rid in json.loads(hold["rule_ids"] or "[]"):
        row = c.execute("SELECT * FROM org_rules WHERE id=?", (rid,)).fetchone()
        if not row:
            continue
        if row["suggested_by"] == who.actor:
            return True
        ctx = ctx or R._ctx(c)
        if not app_locked and R.may_manage(c, auth, who, R._row(row)["who"], ctx):
            return True
    return False


WITHDRAW_ROLES = ("author", "represented")  # the readers who may take a held write back (it stays blocked)
HELD_HOURS = 24  # a held write nobody decides in this long is kept unsent (`expire_unreviewed`)
HELD_EXPIRE_MAX = 50  # holds expired per hourly sweep, oldest first; the rest follow on later sweeps


def represented(c, author):
    """The person a bot's hold is held for: the person its author bot reports up to, the one a default review goes to.
    Only that first person reads the bot's holds, not the rest of its chain. A person's own hold is theirs (`author`)."""
    if H.is_human(author):
        return author if _present(c, author) else None
    from .report_managers import person_above

    above = person_above(c, H.actor_id(author))
    return above if above and _present(c, above) else None


def _is_author(who, hold):
    """Whether `who` wrote the hold: the bot itself by its token, or the person, whatever token or Assistant carried
    them."""
    actor = who.actor
    if who.role == "bot" and actor == hold["author"] and not who.via:
        return True
    return H.is_human(actor) and actor == hold["author"]


def _is_reviewer(who, hold, c=None, auth=None):
    """Whether `who` reviews the hold: may send it or keep it. Not exclusive of authorship: a rule's author or editor,
    or an Admin, reviews their own hold too. A bot's hold is reviewed by its reviewer, by the owner always (whoever can
    change a block's source can waive it, reviewer named or not), and by an Admin when the reviewer is missing or gone
    (with `c` and `auth`; app-only Tico support is not an Admin here, see `_admin_reads_hold`); a person's hold by the
    reviewer it names and the editors and Admins of its rules (`_person_reviewer`). An Assistant or Agent Ops acting for a
    person releases nothing."""
    actor = who.actor
    if not H.is_human(actor) or who.via in ("botops", "assistant"):
        return False
    if hold.get("check_kind") == "structured":
        return c is not None and auth is not None and _rule_editor(c, who, hold, auth)
    if H.is_human(hold["author"]):
        return c is not None and auth is not None and _person_reviewer(c, who, hold, auth)
    if actor == hold["reviewer"]:
        return True
    if c is None or auth is None:
        return False
    if who.role == "owner":
        return True
    return _admin_reads_hold(c, who, hold, auth)


def _is_represented(who, hold, c=None):
    """Whether `who` is the person a bot's hold is held for (`represented`): they read it and may withdraw it, not
    release it. An Assistant or Agent Ops acting for them does neither."""
    return (
        c is not None
        and H.is_human(who.actor)
        and who.via not in ("botops", "assistant")
        and not H.is_human(hold["author"])
        and who.actor == represented(c, hold["author"])
    )


def _reader(who, hold, c=None, auth=None):
    """Who reads a hold first: "author", else "reviewer", else "represented", else None. A hold's author and its
    reviewer can be the same person, so callers that need one capability ask `_is_author`, `_is_reviewer` or
    `_is_represented`."""
    if _is_author(who, hold):
        return "author"
    if _is_reviewer(who, hold, c, auth):
        return "reviewer"
    return "represented" if _is_represented(who, hold, c) else None


def require_hold_meeting(c, principal, hold, stored=None):
    """A hold's reviewer reads explicit meeting references under the same current membership as the message."""
    operation = hold["operation"]
    if operation not in ("message", "chat_question", "chat_upload", "threads", "threads_edit"):
        return
    from . import live_privacy

    replay = (stored if stored is not None else json.loads(hold["payload"] or "{}")).get("replay") or {}
    if operation == "threads_edit":
        message = H.message(c, replay.get("message_id"), include_deleted=True)
    elif operation == "threads":
        message = {**replay, "conversation_id": replay.get("thread_id")}
    else:
        message = replay.get("body")
    if not live_privacy.sources(c).message_readable(principal, message):
        raise Problem("not_found", "There is no hold " + hold["id"], 404)


def view_hold(c, who, hold, role=None, summary=False, auth=None):
    """One hold as its reader sees it. `summary` leaves out the held text, the appeal and the nonce (a list's row:
    the reader opens each hold for those)."""
    if role:
        author, reviewer, stands_in = role == "author", role == "reviewer", role == "represented"
    else:
        author, reviewer, stands_in = (
            _is_author(who, hold),
            _is_reviewer(who, hold, c, auth),
            _is_represented(who, hold, c),
        )
    if not (author or reviewer or stands_in):
        raise Problem("not_found", "There is no hold " + hold["id"], 404)
    stored = json.loads(hold["payload"] or "{}")
    hidden = _hidden_from(c, who, stored.get("private_to"))
    stored = {} if summary else stored
    if not summary:
        from .files import readable_page_refs
        from .task_privacy import actor

        require_hold_meeting(c, actor(who), hold, stored)
        stored = readable_page_refs(c, auth, who, stored)
    verdict = json.loads(hold["verdict"] or "{}")
    rule_ids = json.loads(hold["rule_ids"] or "[]")
    destinations = [a for a in json.loads(hold["destinations"] or "[]") if a not in hidden]
    to_count = len(destinations)
    if summary:
        # A list row is bounded whatever the hold names: a few short rule previews and names, and the counts.
        rule_ids, destinations = rule_ids[:SUMMARY_RULES], destinations[:SUMMARY_NAMES]
    rules = []
    # The part of the held text that broke each rule, kept on holds written before parts were dropped: shown only with
    # the text itself, and only a part that text holds.
    text_now = "" if summary or not isinstance(stored, dict) else str(stored.get("text") or "")
    parts = {rid: p for rid, p in dict(verdict.get("parts") or {}).items() if p and text_now and p in text_now}
    for rid in rule_ids:
        row = c.execute(
            "SELECT id, kind, text, version, status, if_broken, description FROM org_rules WHERE id=?", (rid,)
        ).fetchone()
        if row:
            # An opened hold carries each rule's Why (`description`), said beside it on the reviewer's decision.
            fields = dict(row)
            why = fields.pop("description") or ""
            rules.append(
                {**fields, "text": row["text"][:SUMMARY_CHARS]}
                if summary
                else {**fields, "description": why or None, "part": parts.get(rid) or None}
            )
    reviewer_name = H.person_name(c, H.actor_id(hold["reviewer"])) if hold["reviewer"] else None
    cut = lambda v: v[:SUMMARY_CHARS] if summary and isinstance(v, str) else v
    out = {
        "id": hold["id"],
        "operation": hold["operation"],
        "author": hold["author"],
        "author_name": cut(_author_name(c, hold["author"])),
        "state": hold["state"],
        "outcome": "escalated" if verdict.get("outcome") == "escalate" else "blocked",
        "rules": rules,
        "to": [cut(n) for n in _names(c, destinations)],
        "reviewer": hold["reviewer"],
        "reviewer_name": cut(reviewer_name),
        "task_id": hold["task_id"],
        "created_at": hold["created_at"],
        "decided_at": hold["decided_at"],
        "decided_by": hold["decided_by"],
        "can_send": reviewer and hold["state"] == "held" and hold["operation"] in REPLAY,
        "can_withdraw": (author or stands_in) and hold["state"] == "held",
    }
    if summary:
        out["appealed"] = bool(hold["why"])
        out["rules_count"] = len(json.loads(hold["rule_ids"] or "[]"))
        out["to_count"] = to_count
        return out
    text = stored.get("text") or ""
    out["text"] = text[:HOLD_TEXT_CHARS]
    edited = (stored.get("replay") or {}).get("message_id") if hold["operation"] == "threads_edit" else None
    if edited:
        out["message_id"] = edited  # the message a held edit would change: it stays under that message
    if len(text) > HOLD_TEXT_CHARS:
        out["text_cut"] = len(text)
    if reviewer:
        out["why"] = hold["why"]
        if hold["state"] == "held":
            out["nonce"] = hold["nonce"]
    return out


def _hidden_from(c, who, private_to):
    """The recipients a hold leaves out for `who`: those it reaches only through private tasks `who` may not read. The
    judge read them all (the hold's `destinations`); a reader who may not read a private task learns nothing of who is
    on it, nor that it exists."""
    if not private_to:
        return set()
    from . import task_privacy

    readable = {}
    for tid in private_to:
        row = H.task(c, tid)
        readable[tid] = bool(row) and task_privacy.task_readable(c, who, row)
    shown = {a for tid, actors in private_to.items() if readable[tid] for a in actors}
    return {a for actors in private_to.values() for a in actors} - shown


def hold_view(c, who, hold_id, auth=None):
    """A held write's hold as `who` reads it: its text and its actions (Edit and resend, Send anyway with its nonce when
    `who` may send it too). The answer of a held write carries this, not apply's bare view of the reason."""
    return view_hold(c, who, _hold(c, hold_id), auth=auth)


def held_answer(c, who, gate, auth=None):
    """A held write's answer as its sender reads it: the hold as `who` reads it (`hold_view`: its text, its actions, the
    nonce when `who` may send it), the reason the sender was told (`reason`), and `too_large` when the check could not
    read the whole text."""
    told = gate["held"]
    return {
        "held": {
            **hold_view(c, who, gate["hold_id"], auth=auth),
            "reason": told["text"],
            **({"too_large": True} if told.get("too_large") else {}),
        }
    }


def _reader_sql(who):
    """`_reader` as SQL, so a page counts only holds this caller may read: a bot's own (author), or, for a person, every
    row, each settled by `_reader` (`fallback`), which needs the database and the caller's permissions."""
    if who.role == "bot" and not who.via:
        return "author=?", (who.actor,), False
    if H.is_human(who.actor):
        return "1", (), True
    return None, (), False


def _reports(c):
    """{who: the bots whose `reports_to` names them, as (place in bot_config, bot)}: the column, or while it is empty the
    declaration's own `reports_to`. Built from the roster's shared rows and kept while they are unchanged."""

    def build():
        found = {}
        for place, row in enumerate(read_cache.configs(c)):
            above = row["reports_to"] or json.loads(row["config"] or "{}").get("reports_to")
            if above and isinstance(above, str):
                found.setdefault(above, []).append((place, row["bot"]))
        return found

    # The snapshot's copy serves a connection that has written, with which the roster shares nothing.
    key = ("org_rule_check.reports",)
    return read_cache.value(c, key, lambda: roster_clock.shared(c, key, build), shared=True)


def _bots_below(c, person):
    """The bots that may report up to `person` first (report_managers.person_above), as actors, at most BOTS_BELOW: the
    authors whose holds can be held for them. More than that is fine; `represented` settles each hold."""
    reports = _reports(c)
    found, frontier, seen = [], [person], {person}
    while frontier and len(found) < BOTS_BELOW:
        rows = sorted(row for above in frontier for row in reports.get(above, ()))
        frontier = [bot for _, bot in rows if bot not in seen]
        seen.update(frontier)
        found += frontier
    return [f"bot:{b}" for b in found[:BOTS_BELOW]]


def _any_held(c):
    """Whether any write is held at all, asked once a snapshot: mostly none is, and then no list of them reads the org
    chart."""
    return read_cache.value(
        c,
        ("org_rule_holds_any",),
        lambda: c.execute("SELECT 1 FROM org_rule_holds WHERE state='held' LIMIT 1").fetchone() is not None,
        shared=True,
    )


def held_for(c, who, operations, limit=None):
    """The held writes of these operations that this person reads as their reviewer, as their author, or as the person
    it is held for, oldest first, each with its `role`, at most `limit`. The owner's and Admins' fallback is not listed:
    a hold with no reviewer is for their review page, not a person's list. Only their own candidates are read: their
    own holds and their bots' (the author index) and the ones they review (org_rule_holds_reviewer)."""
    if not _any_held(c):
        return []
    marks = ",".join("?" * len(operations))
    authors = [who.actor, *(_bots_below(c, who.actor) if H.is_human(who.actor) else [])]
    most = -1 if limit is None else max(0, int(limit))
    pick = f"SELECT id, author, reviewer, created_at FROM org_rule_holds WHERE state='held' AND operation IN ({marks}) "
    rows = c.execute(
        f"SELECT * FROM ({pick}AND author IN (SELECT value FROM json_each(?)) ORDER BY created_at, id "
        f"LIMIT ?) UNION SELECT * FROM ({pick}AND reviewer=? ORDER BY created_at, id LIMIT ?) "
        "ORDER BY created_at, id LIMIT ?",
        (*operations, json.dumps(authors), most, *operations, who.actor, most, most),
    ).fetchall()
    out = []
    for row in rows:
        role = _reader(who, dict(row), c)
        if role is None and row["reviewer"] == who.actor and who.via not in ("botops", "assistant"):
            role = "reviewer"  # a person's hold names its reviewer: no rule rows here
        if role in ("reviewer", "represented", "author"):  # author: a person's own held post
            out.append({**dict(row), "role": role})
    return out


# The held writes that are a message: a chat's and a run's, and a native thread's post and edit.
HELD_OPERATIONS = ("message", "reply", "threads", "threads_edit")


def held_messages(c, viewer, limit=None, operations=HELD_OPERATIONS):
    """held_for for a thread viewer (threads.viewer): the oldest `limit` held writes of `operations` a person reads as
    reviewer, author or the person a bot of theirs is held for; none for anyone but a person. The Inbox's Tasks lane
    lists these, and a held native post or edit flags its thread in Catch up (thread_rail._flags)."""
    return held_for(c, viewer.who, operations, limit) if viewer.is_person else []


def held_thread(c, viewer, hold_id):
    """The thread a held native post or edit would land in, when this person reads it; None for any other hold and for
    a post that would start its thread."""
    row = c.execute(
        "SELECT json_extract(payload,'$.replay.thread_id') AS thread, "
        "json_extract(payload,'$.replay.message_id') AS message FROM org_rule_holds "
        "WHERE id=? AND operation IN ('threads','threads_edit')",
        (hold_id,),
    ).fetchone()
    if row is None:
        return None
    message = H.message(c, row["message"]) if row["message"] and not row["thread"] else None
    place = row["thread"] or (message or {}).get("conversation_id")
    return place if place and T.readable(c, viewer, place) else None


def _page(c, who, where, args, cursor, limit, auth, fallback):
    """One page of the holds `where` selects that the caller may read, oldest first, as summaries: at most `limit`
    and at most HOLD_LIST_BYTES. `next_cursor` continues it."""
    limit = max(1, min(int(limit or HOLD_LIST_MAX), HOLD_LIST_MAX))
    after = ("", "")
    if cursor:
        created, _, hid = str(cursor).partition("|")
        if not created or not hid:
            raise Problem("validation", "That cursor is not valid", 422)
        after = (created, hid)
    query = c.execute(
        f"SELECT * FROM org_rule_holds WHERE {where} AND (created_at>? OR (created_at=? AND id>?)) "
        "ORDER BY created_at, id",
        (*args, after[0], after[0], after[1]),
    )
    rows = []
    for row in query:  # one row past the page says there is more
        role = _reader(who, dict(row), c, auth) if fallback else None
        if fallback and not role:
            continue
        rows.append((dict(row), role))
        if len(rows) > limit:
            break
    # The whole answer counts: its envelope and the longest cursor it can carry, then each row as serialized.
    used = len(json.dumps({"holds": [], "next_cursor": "x" * 120}))
    out = []
    for row, _ in rows[:limit]:
        # Each row says what its reader may do (send and withdraw are separate capabilities), so no role is passed.
        item = view_hold(c, who, row, summary=True, auth=auth)
        size = len(json.dumps(item, default=str)) + 1
        if used + size > HOLD_LIST_BYTES:
            break
        out.append(item)
        used += size
    more = len(out) < len(rows)
    last = out[-1] if out else None
    return out, (f"{last['created_at']}|{last['id']}" if more and last else None)


def holds_listed(c, who, task_id="", thread="", cursor=None, limit=HOLD_LIST_MAX, auth=None):
    """The holds one caller may read, in one of three lists: a review task's (any state), a thread's held writes, or
    every held write the caller may read. Summaries, paged (`_page`)."""
    where, args, fallback = _reader_sql(who)
    if not where:
        return [], None
    if task_id:
        scope, scope_args = "task_id=?", (task_id,)
    elif thread:
        scope = "state='held' AND json_extract(payload,'$.provenance.place.thread')=?"
        scope_args = (thread,)
    else:
        scope, scope_args = "state='held'", ()
    return _page(c, who, f"{scope} AND {where}", (*scope_args, *args), cursor, limit, auth, fallback)


def holds_of_rule(c, who, rule_id, since, cursor=None, limit=HOLD_LIST_MAX, auth=None):
    """One page of the holds of one rule made since `since` that the caller may read, as summaries (`_page`): a rule's
    history (org_rules.history)."""
    where, args, fallback = _reader_sql(who)
    if not where:
        return [], None
    scope = "created_at>=? AND EXISTS (SELECT 1 FROM json_each(rule_ids) WHERE value=?)"
    return _page(c, who, f"{scope} AND {where}", (since, rule_id, *args), cursor, limit, auth, fallback)


def holds_for_task(c, who, task_id, cursor=None, limit=HOLD_LIST_MAX, auth=None):
    """One page of a review task's holds the caller may read (`holds_listed`)."""
    return holds_listed(c, who, task_id=task_id, cursor=cursor, limit=limit, auth=auth)


@SRC.scoped("rule-check")
def _finish_task(c, hold):
    """The review task closes once none of its holds waits."""
    tid = hold["task_id"]
    if not tid:
        return
    left = c.execute("SELECT 1 FROM org_rule_holds WHERE task_id=? AND state='held' LIMIT 1", (tid,)).fetchone()
    task = H.task(c, tid)
    if not left and task and task["status"] == "open":
        H.attempt(c, H.task_close, H.TICO_ACTOR, tid, "Every hold on this task is decided.")


def _decide(c, who, hold, state, event=""):
    H._writer(c, who.actor, task_id=hold["task_id"])
    c.execute(
        "UPDATE org_rule_holds SET state=?, decided_at=?, decided_by=?, nonce=? WHERE id=? AND state='held'",
        (state, H.now(), who.actor, "used:" + secrets.token_hex(8), hold["id"]),
    )
    from . import audit_log

    audit_log.write(
        c,
        who.actor,
        "org_rule_hold:" + hold["id"],
        {"state": "held"},
        {"state": state},
        who.via or H.VIA.get() or "api",
    )
    H.event(
        c,
        who.actor,
        event or "org_rule_hold." + state,
        "org_rule_hold:" + hold["id"],
        {"operation": hold["operation"], "author": hold["author"]},
    )
    _finish_task(c, {**hold, "state": state})


def keep(c, who, hold_id, auth=None):
    """Keep a hold blocked: the reviewer's call. Its author, or the person a bot's hold is held for, keeping it is a
    withdraw."""
    hold = _hold(c, hold_id)
    if not _is_reviewer(who, hold, c, auth):
        if _reader(who, hold, c, auth) in WITHDRAW_ROLES:
            return withdraw(c, who, hold_id, auth)
        raise Problem("not_found", "There is no hold " + hold_id, 404)
    if hold["state"] != "held":
        raise Problem("conflict", "This hold is already decided", 409)
    _decide(c, who, hold, "kept")
    _tell_bot(
        c,
        hold["author"],
        f"Your held {written(hold['operation'])} stays blocked (hold {hold_id}).",
    )
    return view_hold(c, who, _hold(c, hold_id), "reviewer", auth=auth)


def withdraw(c, who, hold_id, auth=None):
    """The author takes back a held write to send it again (Edit and resend, which is a new check), or the person a
    bot's hold is held for withdraws the bot's post: the hold is kept, decided by them, and nothing is delivered."""
    hold = _hold(c, hold_id)
    author = _is_author(who, hold)
    if not (author or _is_represented(who, hold, c)):
        raise Problem("not_found", "There is no hold " + hold_id, 404)
    if hold["state"] != "held":
        raise Problem("conflict", "This hold is already decided", 409)
    _decide(c, who, hold, "kept", "org_rule_hold.withdrawn")
    if not author:
        _tell_bot(
            c,
            hold["author"],
            f"Your held {written(hold['operation'])} was withdrawn and stays blocked (hold {hold_id}).",
        )
    return view_hold(c, who, _hold(c, hold_id), auth=auth)


def expire_unreviewed(c, at, limit=HELD_EXPIRE_MAX):
    """Keep, unsent, each held write nobody decided within HELD_HOURS. Tico decides it as `keep` does, so its
    review task closes, and the bot that wrote it is told it was not sent, so it can write it again within the rules or
    drop it. Nothing here delivers a held payload. Oldest first, at most `limit` per sweep."""
    cutoff = H.shift(at, hours=-HELD_HOURS)
    tico = SimpleNamespace(actor=H.TICO_ACTOR, via="", task_actor="")
    expired = []
    # A hold keeps when it expires (`expires_at`, HELD_HOURS after it was written); one from before it was kept does not.
    rows = c.execute(
        "SELECT * FROM org_rule_holds WHERE state='held' AND "
        "((expires_at IS NOT NULL AND expires_at<=?) OR (expires_at IS NULL AND created_at<?)) "
        "ORDER BY created_at, id LIMIT ?",
        (at, cutoff, max(0, int(limit))),
    ).fetchall()
    for row in rows:
        hold = dict(row)
        with isolated(c, "held_expiry", hold["id"]):
            _expire(c, tico, hold)
            expired.append(hold["id"])
    return expired


EXPIRED = "This hold expired unsent: nobody reviewed it in time. The agent was told to write it again."


def _expired(hold):
    """Whether a held write is past its `expires_at` (a hold from before it was kept has none: the sweep reads its age)."""
    return bool(hold.get("expires_at")) and str(hold["expires_at"]) <= H.now()


def _expire(c, tico, hold):
    _decide(c, tico, hold, "kept", "org_rule_hold.expired")
    _tell_bot(
        c,
        hold["author"],
        f"Your held {written(hold['operation'])} was not sent: nobody reviewed it "
        f"within {HELD_HOURS} hours (hold {hold['id']}). Write it again within the rules, or drop it.",
    )


def hold_provenance(hold):
    """What a hold keeps of its check: the attempt, the route, the actor that sent it (`authenticated`) and its `via`,
    the place, the outside origin, and the write's route (`path`)."""
    return json.loads(hold["payload"] or "{}").get("provenance") or {}


def replay_identity(c, hold, auth):
    """The identity a held write runs as on Send anyway: the person it was held for, rebuilt with their own permissions
    (`auth.identity_for_actor`, refused once they are off the team), or for a bot's hold the bot, with the run it came
    from (its private tasks and meetings)."""
    if H.is_human(hold["author"]):
        return auth.identity_for_actor(c, hold["author"])
    from .auth import Identity

    return Identity(
        hold["author"], "bot", agent="org-rule-hold", attempt_id=hold_provenance(hold).get("attempt_id") or ""
    )


def hold_matched(hold):
    """The (rule id, version) pairs that matched when the output was held."""
    verdict = json.loads(hold["verdict"] or "{}")
    if verdict.get("matched") is not None:
        return {tuple(x) for x in verdict["matched"]}
    return {(rid, v) for rid, v in (verdict.get("versions") or {}).items()}


def _replay(hold):
    return json.loads(hold["payload"] or "{}").get("replay") or {}


def current_people(c, hold, audience=None, auth=None):
    """Who the held write reaches now: its audience as the route counts it, or the destinations it was held for when its
    operation names no way to count them."""
    now = current_audience(c, hold, audience, auth)
    return now if now is not None else json.loads(hold["destinations"] or "[]")


def place_now(c, hold, people, replay=None):
    """The place the held write has now, read again on the people it reaches now (teams, outside members, the thread's
    participants). A write that starts its thread (`start`, with no thread yet) has the place it would start. A bot's
    ask of a person (`ask`) is one still: that is what the write is, not where."""
    stored = hold_provenance(hold).get("place")
    if not stored:
        return None
    replay = replay if replay is not None else _replay(hold)
    if replay.get("start") is not None and not stored.get("thread"):
        start = replay["start"]
        audience = "personal" if "dm" in start else (start.get("audience") or "members")
        found = place_for_start(
            c,
            hold["author"],
            people,
            audience=audience,
            audience_group_id=start.get("audience_group_id"),
            members=start.get("dm") or start.get("members") or (),
        )
    else:
        found = place_for(c, hold["author"], people, stored.get("thread") or "")
    return {**found, "ask": True} if stored.get("ask") else found


def current_matched(c, hold, audience=None, auth=None):
    """The (rule id, version) pairs that match the held write now: its people and place as they are now. A structured
    hold's pairs are the structured rules that hold or warn it now too."""
    people = current_people(c, hold, audience, auth)
    place = place_now(c, hold, people)
    pairs = {(r["id"], r["version"]) for r in R.matching(c, hold["author"], people, place)}
    if hold.get("check_kind") == "structured":
        fresh = _structured_hold_verdict(c, hold, people, place)
        pairs |= {(r["id"], r["version"]) for r in (fresh or {}).get("rules", []) if r["id"]}
    return pairs


def hold_input(hold):
    """What a hold's check was shown besides its text and audience: its context and its object, and for a structured hold
    the `targets` and `contacts` its Directory walk started from (absent on older holds)."""
    stored = json.loads(hold["payload"] or "{}")
    return stored.get("input") or {"context": {}, "obj": ""}


def _unchanged(c, hold):
    """Refuse Send anyway once the object the output was checked against changed (a task edited since): its new
    content was never checked. The bot or a person writes it again, and that write is checked fresh."""
    obj = hold_input(hold).get("obj") or ""
    if obj and current_obj(c, obj) != obj:
        raise Problem(
            "changed", "What this was about changed since it was held; it stays held. Write it again to check it.", 409
        )


def current_audience(c, hold, audience=None, auth=None):
    """Who the held write would reach now, as its check counts them, or None when its operation names no way to tell
    (a mail, addressed by the bot's own tool) or its replay would be refused anyway (the replayer's own checks)."""
    fn = (audience if audience is not None else AUDIENCE).get(hold["operation"])
    if fn is None:
        return None
    stored = json.loads(hold["payload"] or "{}")
    try:
        found = fn(c, replay_identity(c, hold, auth), stored.get("replay") or {})
    except Problem:
        return None
    return sorted({r for r in found or () if r and r != hold["author"]})


def _same_audience(c, hold, audience=None, auth=None):
    """Refuse Send anyway once the held write would reach someone else than its check was for (a task handed to a
    new owner since), or would be somewhere else (a team or an outside member since): a rule's With and Where are
    matched on the actual recipients and place, so that is a new check. Read inside Send anyway's transaction."""
    now = current_audience(c, hold, audience, auth)
    if now is not None and now != sorted(json.loads(hold["destinations"] or "[]")):
        raise Problem(
            "changed", "Who this goes to changed since it was held; it stays held. Write it again to check it.", 409
        )
    stored = hold_provenance(hold).get("place")
    if stored and place_now(c, hold, current_people(c, hold, audience, auth)) != stored:
        raise Problem(
            "changed", "Where this goes changed since it was held; it stays held. Write it again to check it.", 409
        )


def recheck(store, primary, hold, audience=None, auth=None, most_calls=None):
    """Outside the write, before Send anyway or an approved mail: when the rules that match now differ from those at the
    hold (a rule edited or added since), the rules changed or added are a new check, on the same input the first check
    had (text, audience, context, object, place). Returns (the pairs matching now, that verdict or None). The write
    checks the pairs again and refuses on a change in between. A changed audience refuses first (`_same_audience`). A
    structured hold is checked again by the Directory's rules on its input: an error holds it, and a judged block of the
    new check holds it too."""
    structured = hold.get("check_kind") == "structured"
    with store.read() as c:
        _same_audience(c, hold, audience, auth)
        people = current_people(c, hold, audience, auth)
        place = place_now(c, hold, people)
        now = {(r["id"], r["version"]) for r in R.matching(c, hold["author"], people, place)}
        fresh = _structured_hold_verdict(c, hold, people, place) if structured else None
        now |= {(r["id"], r["version"]) for r in (fresh or {}).get("rules", []) if r["id"]}
    if now <= hold_matched(hold) and not (fresh or {}).get("error"):
        return sorted(now), None
    stored = json.loads(hold["payload"] or "{}")
    shown, prov = hold_input(hold), hold_provenance(hold)
    verdict = check_as(
        store,
        primary,
        hold["author"],
        prov.get("authenticated") or hold["author"],
        prov.get("via") or "",
        hold["operation"],
        shown.get("text") or stored.get("text") or "",
        people,
        context=shown.get("context") or None,
        obj=shown.get("obj") or "",
        skip=hold_matched(hold),
        place=place,
        attempt_id=prov.get("attempt_id") or "",
        origin=prov.get("origin"),
        most_calls=most_calls,
        task_gate=bool(prov.get("task_gate")),
    )
    if fresh is None:
        return sorted(now), verdict
    if fresh["outcome"] == "held":
        return sorted(now), fresh
    if holds(verdict):
        return sorted(now), verdict
    if verdict is None:
        return sorted(now), fresh
    return sorted(now), {**verdict, "structured_warned": fresh["warned"]}


def _rechecked(c, hold, check, audience=None, auth=None):
    """Inside the write: the rules matching now are those `recheck` saw, and a new check it made does not hold the
    output. A warn or an unchecked result is recorded and the send goes on (the reviewer chose to send it); the warn's
    gate comes back, for the replayed write to put its line on the recipient's copy."""
    if check is None:
        return None
    expected, verdict = check
    if current_matched(c, hold, audience, auth) != {tuple(x) for x in expected}:
        raise Problem("conflict", "The rules changed while this was being sent; open it again", 409)
    if not verdict:
        return None
    if holds(verdict):
        if verdict.get("error") and verdict.get("check") == "structured":
            raise Problem(
                "unchecked",
                f"The Contacts rules could not be checked ({verdict['error']}), so this stays held until a person "
                "checks it.",
                409,
            )
        if fails_closed(verdict):
            raise Problem(
                "unchecked",
                "A rule added or changed since it was held could not be checked "
                f"({verdict.get('error') or 'unchecked'}), so it stays held. Try again later.",
                409,
                retryable=True,
            )
        broken = [r for r in verdict["rules"] if r["id"] in verdict["broken"]] or verdict["rules"]
        raise Problem(
            "rule_changed",
            f"It now breaks the rule '{broken[0]['text']}', changed since it was held. It "
            "stays held: edit that rule, or keep it blocked.",
            409,
        )
    return apply(c, verdict)


def _hold_nonce_matches(hold, nonce):
    return bool(nonce) and secrets.compare_digest(str(nonce).encode(), hold["nonce"].encode())


def send(c, who, hold_id, nonce, prepared=None, table=None, check=None, auth=None, audience=None):
    """Send anyway: the normal write runs once, as the bot, with the hold's one-shot nonce; no Decide call for the
    rules it was held on. `check` is `recheck`'s answer: rules changed since the hold are checked again first. The
    write's route guard runs again as the bot and its run (`auth` given), and the replayer runs the write's own access
    checks: a refusal keeps the hold, its nonce unspent. A hold that kept no route (written before holds kept one)
    cannot be guarded that way, so it is refused: the bot writes it again."""
    hold = _hold(c, hold_id)
    if not _is_reviewer(who, hold, c, auth):
        raise Problem("not_found", "There is no hold " + hold_id, 404)
    require_hold_meeting(c, who.actor, hold)
    if hold["state"] != "held":
        raise Problem("conflict", "This hold is already decided", 409)
    if _expired(hold):
        raise Problem("expired", EXPIRED, 409)  # past its time, never sent: the route marks it expired first
    if not _hold_nonce_matches(hold, nonce):
        raise Problem("conflict", "This hold changed; open it again", 409)
    fn = (table or REPLAY).get(hold["operation"])
    if fn is None:
        raise Problem("unsupported", "This hold can't be sent from here", 409)
    stored = json.loads(hold["payload"] or "{}")
    if "path" not in (stored.get("provenance") or {}):
        raise Problem(
            "recheck",
            "This hold is from an older version and can't be sent as it is; it stays held. Write it again to check it.",
            409,
        )
    _unchanged(c, hold)
    _same_audience(c, hold, audience, auth)
    gate = _rechecked(c, hold, check, audience, auth)
    bot = replay_identity(c, hold, auth)
    path = stored["provenance"]["path"] or ""
    if auth is not None and path:
        from . import task_privacy

        task_privacy.guard_write(c, bot, path, auth)
    # The nonce is spent first: a retry of this request cannot send twice. A structured hold's Send anyway is a waiver
    # by the rule's editor or an Admin, recorded as one (`org_rule_hold.waived`, with `decided_by`).
    waived = "org_rule_hold.waived" if hold.get("check_kind") == "structured" else ""
    _decide(c, who, hold, "sent", waived)
    replay = stored.get("replay") or {}
    if isinstance(prepared, ReplayPreparation):
        result = fn(c, bot, hold, replay, prepared.verdict, gate, prepared.inputs)
    else:
        result = fn(c, bot, hold, replay, prepared, gate)
    if isinstance(result, dict):
        if result.get("refs"):
            from .files import readable_page_refs

            # The reviewer reads what was sent: each page it names only as they may read it (a thread post or edit).
            result = {**result, "refs": readable_page_refs(c, auth, who, result["refs"])}
    return {"hold": view_hold(c, who, _hold(c, hold_id), "reviewer", auth=auth), "result": result}


def appeal(c, who, hold_id, why):
    """The author bot sends its hold to the reviewer as a review task: the hold's own while it is open, else a new one.
    `why` stays on the hold, for the reviewer."""
    hold = _hold(c, hold_id)
    if not _is_author(who, hold):
        raise Problem("not_found", "There is no hold " + hold_id, 404)
    if hold["state"] != "held":
        raise Problem("conflict", "This hold is already decided", 409)
    H._writer(c, who.actor, task_id=hold["task_id"])
    why = str(why or "").strip()[:2000]
    task_id = _open_task(c, hold["task_id"])  # a closed review task gets a new one: the reviewer must see this hold
    if not hold["reviewer"]:
        raise Problem("no_reviewer", "Nobody on the team can review this hold", 409)
    if not task_id:
        rid = (json.loads(hold["verdict"] or "{}")).get("rule")
        rule = c.execute("SELECT id, text FROM org_rules WHERE id=?", (rid,)).fetchone()
        task_id = open_review(c, rid, hold["reviewer"]) or _review_task(
            c, hold_id, hold["author"], dict(rule) if rule else {"text": "a rule"}, hold["reviewer"]
        )
    c.execute("UPDATE org_rule_holds SET why=?, task_id=? WHERE id=?", (why, task_id, hold_id))
    H.event(c, who.actor, "org_rule_hold.appealed", "org_rule_hold:" + hold_id, {"task": task_id})
    return {"id": hold_id, "task_id": task_id, "reviewer": H.person_name(c, H.actor_id(hold["reviewer"]))}


# ----------------------------------------------------------------------------- mail and letters
# A held send the bot sends again (a mail, a letter) is found by its key in the hold's replay, by operation; NOUNS name it.
SEND_KEYS = {"mail": "mail_digest", "letter": "letter_id"}
NOUNS = {"mail": "email", "letter": "letter"}


def mail_digest(to, cc, subject, body):
    raw = json.dumps(
        [sorted(a.lower() for a in to), sorted(a.lower() for a in cc), subject, body], separators=(",", ":")
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def mail_recipients(c, addresses):
    """The roster people a mail's To and Cc name, as actors: they count for a rule's With. Other addresses match only
    rules whose With is empty."""
    from . import groups as G
    from . import people as P

    roster = G._roster(c)
    out = []
    for address in addresses:
        found = P.person_by_email(address, roster)
        if found:
            out.append(H.human_actor(found["id"]))
    return out


def mail_has_external(c, addresses):
    """Whether any non-empty recipient address (To/Cc/Bcc) is outside the company roster."""
    from . import groups as G
    from . import people as P

    roster = G._roster(c)
    for address in addresses or ():
        addr = str(address or "").strip()
        if addr and not P.person_by_email(addr, roster):
            return True
    return False


def _with_structured_facts(operation, where, context):
    """Attach server-known structured runtime facts (zero extra user/agent fields) to judge context.

    Kept stable between draft `tico rules check` (place=None) and live sends on internal channels
    so draft-then-send preserves its single-call verdict cache hit.
    """
    base = dict(context or {})
    w = where if isinstance(where, dict) else {}
    has_outside = bool(w.get("outside"))
    rec_ext = bool(base["recipient_external"]) if "recipient_external" in base else has_outside
    facts = {
        "channel": operation,
        "recipient_external": rec_ext,
        "has_outside_members": has_outside,
    }
    if has_outside and w.get("kind"):
        facts["kind"] = w["kind"]
    base["facts"] = facts
    return base


FAIL_OPEN_ERRORS = frozenset({"budget", "day_cap", "no_engine"})


def _enforcing_matched(c, author, recipients, where=None):
    """Current active block/escalate (rule_id, version) pairs matching `(author, recipients, where)`."""
    return {
        (r["id"], r["version"])
        for r in _rule_rows(R.matching(c, author, recipients, where))
        if r.get("if_broken") in ("block", "escalate")
    }


def _mail_fail_closed(c, prep, verdict):
    """Fail-closed 503 retryable guard for bot-authored external mail when an enforcing rule cannot be verified."""
    operation = prep.get("operation") or "mail"
    author = prep.get("author") or ""
    if operation != "mail" or not prep.get("external") or not H.is_bot(author):
        return
    recipients = prep.get("recipients") or ()
    now_enforcing = _enforcing_matched(c, author, recipients)
    if not now_enforcing:
        return
    if verdict is None:
        if prep.get("approved"):
            return
        # Mail prepared with no matching rule, but an enforcing rule appeared before commit.
        raise Problem(
            "rules_changed",
            "An enforcing rule for this external email changed while it was checked. Retry after 2 seconds.",
            503,
            retryable=True,
        )
    if verdict.get("outcome") == "unchecked" and verdict.get("error") not in FAIL_OPEN_ERRORS:
        raise Problem(
            "check_unavailable",
            "The rule check for this external email could not complete. Retry after 5 seconds (snooze after 3 refusals).",
            503,
            retryable=True,
        )
    unchecked_ids = set(verdict.get("unchecked_rules") or ())
    if unchecked_ids:
        enforcing_ids = {rid for rid, _ in now_enforcing}
        if unchecked_ids & enforcing_ids:
            raise Problem(
                "check_unavailable",
                "An enforcing rule check for this external email did not complete. Retry after 5 seconds.",
                503,
                retryable=True,
            )
    if verdict.get("outcome") == "pass" and not prep.get("approved"):
        checked_pairs = {tuple(x) for x in (verdict.get("matched") or ())}
        if not now_enforcing.issubset(checked_pairs):
            raise Problem(
                "rules_changed",
                "An enforcing rule for this external email changed while it was checked. Retry after 2 seconds.",
                503,
                retryable=True,
            )


def company(c):
    """Everyone on the roster, as actors: the audience of a write the whole company reads (a public task, a company
    update)."""
    from . import groups as G

    return [H.human_actor(p["id"]) for p in (G._roster(c).get("people") or []) if p.get("id")]


def mail_approved(c, author, key, operation="mail"):
    """A held mail (or letter) the reviewer chose to send anyway, not yet sent: the next identical check passes it,
    once."""
    row = c.execute(
        "SELECT * FROM org_rule_holds WHERE author=? AND operation=? AND state='sent' "
        f"AND json_extract(payload,'$.replay.{SEND_KEYS[operation]}')=? "
        "AND json_extract(verdict,'$.used') IS NULL ORDER BY decided_at LIMIT 1",
        (author, operation, key),
    ).fetchone()
    return dict(row) if row else None


def claim_mail(c, hold_id):
    """Spend a mail approval inside the write: only one request ever changes the row."""
    return (
        c.execute(
            "UPDATE org_rule_holds SET verdict=json_set(verdict,'$.used',1) WHERE id=? "
            "AND json_extract(verdict,'$.used') IS NULL",
            (hold_id,),
        ).rowcount
        == 1
    )


def mail_warning_line(gate):
    """The line a warned mail carries at the top of its body, for the recipient."""
    return warn_line(gate)


def open_mail_hold(c, author, key, operation="mail"):
    """The hold already waiting on this exact mail (or letter), if any: a draft sent again while it waits is that hold,
    not a new one (one review task per mail)."""
    row = c.execute(
        "SELECT * FROM org_rule_holds WHERE author=? AND operation=? AND state='held' "
        f"AND json_extract(payload,'$.replay.{SEND_KEYS[operation]}')=? ORDER BY created_at DESC LIMIT 1",
        (author, operation, key),
    ).fetchone()
    return dict(row) if row else None


def held_again(c, hold, verdict=None):
    """The answer for a mail whose hold already waits: the same hold. `verdict` (this attempt's, which holds): the
    attempt is recorded as one more block of the hold's rule."""
    if verdict is not None:
        hold = _blocked_again(c, hold, verdict)
    verdict = json.loads(hold["verdict"] or "{}")
    rules = []
    for rid in json.loads(hold["rule_ids"] or "[]")[:SUMMARY_RULES]:
        row = c.execute("SELECT id, text FROM org_rules WHERE id=?", (rid,)).fetchone()
        if row:
            rules.append(dict(row))
    return {
        "id": hold["id"],
        "outcome": "escalated" if verdict.get("outcome") == "escalate" else "blocked",
        "rules": rules,
        "operation": hold["operation"],
        "text": f"This {NOUNS[hold['operation']]} is still held. " + appeal_line(c, hold["id"], hold["reviewer"]),
    }


def _blocked_again(c, hold, verdict):
    """One more blocked attempt at a held mail: recorded as a block of its rule (the refusal quarantine reads these).
    The hold row comes back as it is."""
    detail = json.loads(hold["verdict"] or "{}")
    rid, author = detail.get("rule"), hold["author"]
    if detail.get("outcome") != "block" or not rid:
        return hold
    H.event(
        c,
        author,
        "rules.blocked",
        "org_rule:" + rid,
        {
            "hold": hold["id"],
            "operation": hold["operation"],
            "rules": json.loads(hold["rule_ids"] or "[]"),
            "cached": bool(verdict.get("cached")),
            "reviewer": hold["reviewer"],
            "again": True,
        },
    )
    return hold


def supersede_mail(c, hold_id):
    """An approval a newer rule held again is spent: the new hold's Send anyway is the approval that counts."""
    c.execute(
        "UPDATE org_rule_holds SET verdict=json_set(verdict,'$.used','superseded') WHERE id=? "
        "AND json_extract(verdict,'$.used') IS NULL",
        (hold_id,),
    )


@replayer("mail")
def _replay_mail(c, bot, hold, replay, prepared, gate=None):
    """A held mail is never queued: Send anyway lets that exact mail pass its next check in the send queue
    (backend/modules/channels/mail/email_sending.py), once, and tells the bot to send it again."""
    _tell_bot(
        c,
        hold["author"],
        f"The email you were told was held may go now: send that exact draft again (hold {hold['id']}).",
    )
    return {"approved": True}


@replayer("letter")
def _replay_letter(c, bot, hold, replay, prepared, gate=None):
    """A held letter is never sent from here: Send anyway lets that letter pass its next check, once, and tells the bot
    to send it again (as a held mail)."""
    _tell_bot(
        c,
        hold["author"],
        f"The letter you were told was held may go now: send letter {replay.get('letter_id')} again (hold {hold['id']}).",
    )
    return {"approved": True}


THREAD_REPLAY = ("kind", "refs", "parent_message_id", "via", "origin", "attachments", "in_reply_to", "start")


def _audience_people(c, audience, group_id):
    """Everyone a company or team audience names (a thread's members are its own rows)."""
    if audience == "company":
        return set(company(c))
    if audience == "team" and group_id:
        from . import teammate_access

        return set(teammate_access.group_member_actors(c, group_id))
    return set()


def thread_people(c, replay):
    """The people a thread write reaches, as its check counts them: the named recipient, the members of the root of its
    thread and, for a company or team thread, everyone that audience names; or, for a write that starts its thread
    (`start`), the members and the audience it names. The route's preflight and the write inside `threads.post` both read
    this, so `apply` can tell the audience moved between them."""
    to = replay.get("recipient_id") or replay.get("to_actor")  # a hold stored before the rename
    out = {H.resolve_actor(c, to) or str(to)} if to else set()
    start = replay.get("start")
    if start is not None:
        out |= {H.resolve_actor(c, m) or str(m) for m in (start.get("dm") or start.get("members") or ()) if m}
        out |= _audience_people(c, start.get("audience"), start.get("audience_group_id"))
    elif replay.get("thread_id"):
        row = T.thread_row(c, replay["thread_id"])
        if row:
            root = T.thread_row(c, row.get("root_id") or row["id"]) or row
            out |= {r[0] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))}
            out |= _audience_people(c, T.audience_of(root), root.get("audience_group_id"))
    return sorted(a for a in out if a)


def edit_people(c, replay):
    """The people a held edit of a thread message reaches: its thread's, as the check counted them."""
    message = H.message(c, replay.get("message_id") or "") or {}
    return thread_people(c, {"thread_id": message.get("conversation_id")})


@replayer("threads", audience=lambda c, bot, replay: thread_people(c, replay))
def _replay_thread(c, bot, hold, replay, prepared, gate=None):
    """A message held in a thread: Send anyway posts it again through `threads.post`, as the person it was held for
    (`bot` is their replay identity), with the check skipped; the hold's nonce and the reviewer's send are the check.
    `replay` is what core's post passed to `apply`: `thread_id` and `body`, and the post's own arguments
    (`THREAD_REPLAY`). A held post that would have started a thread, sub-thread or DM has no `thread_id` but its
    `start`, so Send anyway makes the thread then."""
    args = {k: replay[k] for k in THREAD_REPLAY if replay.get(k) is not None}
    recipient = replay.get("recipient_id") or replay.get("to_actor")  # a hold stored before the rename says to_actor
    if recipient:
        args["to_actor"] = recipient
    message = T.post(c, bot, replay.get("thread_id"), replay["body"], checked=None, **args)
    return {"id": (message or {}).get("id")}


# ----------------------------------------------------------------------------- stats and health
# What the people's checks have cost per (database file, month): (total, the newest `events` rowid looked at, that row's
# id). A call adds only the rows after that one. A judge.call row is never changed or deleted (store.EVENT_SWEEP_ACTIONS)
# and a new row gets a higher rowid than every row kept, so the total stays exact. When the row looked at last is gone
# or renumbered (retention, a VACUUM), or many rows came since, the month is summed again from the people's own index,
# which holds these rows alone. It is the newest row of any action, not of the people's: theirs are rare, and the rows
# after the last of them would soon be most of the table. Only committed rows are kept: a write transaction may still roll
# back, and a database with no file has no name to keep a total under, so both sum the month.
_PEOPLE_SPEND, _PEOPLE_SPEND_LOCK = {}, threading.Lock()
PEOPLE_SPEND_ROWS = 2000  # rows of any action a call reads by rowid at most
MONTH_PEOPLE_SPEND_SQL = (
    "SELECT coalesce(sum(json_extract(detail,'$.cost_usd')),0) FROM events INDEXED BY events_judge_call_cost_people "
    "WHERE actor=? AND action='judge.call' AND target LIKE ? AND created_at>=? AND json_extract(detail,'$.people')=1 "
    "AND rowid<=?"
)
# CASE, so the detail of no other action is parsed; `+` keeps SQLite on the rowid range.
NEW_PEOPLE_SPEND_SQL = (
    "SELECT coalesce(sum(CASE WHEN action='judge.call' AND json_extract(detail,'$.people')=1 "
    "THEN json_extract(detail,'$.cost_usd') END),0) FROM events "
    "WHERE +actor=? AND +target LIKE ? AND +created_at>=? AND rowid<=? AND rowid>?"
)
NEWEST_EVENT_SQL = "SELECT rowid,id FROM events ORDER BY rowid DESC LIMIT 1"


def _month_people_spend(c, since, top):
    return float(c.execute(MONTH_PEOPLE_SPEND_SQL, (*since, top)).fetchone()[0] or 0)


def people_spend(c, at=None):
    """USD the people's rule checks have cost since the 1st of this UTC month: the sum of their `judge.call` rows."""
    month = (at or H.now())[:7]
    path = next((r[2] for r in c.execute("PRAGMA database_list") if r[1] == "main"), "")
    since = (H.TICO_ACTOR, RULES_TARGET, month + "-01T00:00:00")
    if not path or row_clock._written(c):
        newest = c.execute(NEWEST_EVENT_SQL).fetchone()
        return round(_month_people_spend(c, since, newest[0]), 6) if newest else 0.0
    with _PEOPLE_SPEND_LOCK:
        # Read first, the rowid and its id in one statement: a row written while the sum is read is past `top`, so the
        # next call counts it, and one that takes over a deleted `top` has another id, so the next call sums the month.
        newest = c.execute(NEWEST_EVENT_SQL).fetchone()
        if newest is None:
            _PEOPLE_SPEND.pop((path, month), None)
            return 0.0
        top, top_id = newest
        total, last, last_id = _PEOPLE_SPEND.get((path, month), (0.0, 0, None))
        held = c.execute("SELECT id FROM events WHERE rowid=?", (last,)).fetchone() if last else None
        if held is not None and held[0] == last_id and 0 <= top - last <= PEOPLE_SPEND_ROWS:
            total += float(c.execute(NEW_PEOPLE_SPEND_SQL, (*since, top, last)).fetchone()[0] or 0)
        else:
            total = _month_people_spend(c, since, top)
        # Kept even when `top` is below `last`: that is an older snapshot, whose total is right for the rows up to
        # `top`, or a table whose newest rows went or were renumbered, where the kept row never comes back.
        _PEOPLE_SPEND[path, month] = (total, top, top_id)
    return round(total, 6)


def stats(c, settings):
    day = _day()
    label = J.load_set(QUESTION_SET)["label"]
    checks = c.execute(
        "SELECT count(*) FROM events INDEXED BY events_task_origin WHERE actor=? AND action='judge.call' "
        "AND target=? AND created_at>=?",
        (H.TICO_ACTOR, label, day),
    ).fetchone()[0]

    def count(*actions):
        return c.execute(
            f"SELECT count(*) FROM events WHERE action IN ({','.join('?' * len(actions))}) AND created_at>=?",
            (*actions, day),
        ).fetchone()[0]

    hits = count("rules.blocked", "rules.escalated", "rules.warned")
    cap = float(B.budget_cap(c, settings))
    left = None if cap <= 0 else round(max(0.0, cap - B.spent_this_month(c)), 2)
    return {
        "checks_today": checks,
        "unchecked_today": count("rules.unchecked"),
        "blocked_today": count("rules.blocked", "rules.escalated"),
        "hits_today": hits,
        "usd_left": left,
        "people_usd": round(people_spend(c), 2),  # out of Decide's budget
        "on": on(c),
    }


def health_findings(c, settings):
    """A high share of unchecked outputs in a day: the rules are not being enforced (backend/maintenance_health.py)."""
    try:
        if not on(c):
            return []
        s = stats(c, settings)
    except Exception:  # noqa: BLE001 - a Health check never fails the scan
        return []
    total = s["checks_today"] + s["unchecked_today"]
    if total < UNCHECKED_MIN or s["unchecked_today"] / total < UNCHECKED_SHARE:
        return []
    share = round(100 * s["unchecked_today"] / total)
    return [
        {
            "key": "org_rules_unchecked",
            "check_id": "org_rules_unchecked",
            "title": f"{share}% of rule checks went unchecked today",
            "detail": f"{s['unchecked_today']} of {total} bot outputs that rules apply to went out unchecked today "
            "(no decision model, the decisions monthly cap, the day's call cap, the deadline or an error).",
            "fix": "Check the Tico AI Gateway key and the Monthly cap in Automations > Routines > Maintenance; the Rules page "
            "header shows what is left.",
        }
    ]


# ----------------------------------------------------------------------------- HTTP
def mail_prepare(store, primary, who, author, to, cc, subject, body, contacts=(), most_calls=None):
    """The org rule check of one mail, before its write: None when no rule is in force, else what `mail_decide` needs.
    `author` is the teammate the mail is checked as (a person, when Agent Ops sends it for one): its holds and approvals
    are found under it; `who` stays the caller, for the write's permission and audit. An approved mail (Send anyway) is
    not judged again on the rules it was held on; rules changed or added since are a new check, as for any Send anyway.
    Otherwise the whole mail is checked."""
    key = mail_digest(to, cc, subject, body)
    output = (f"Subject: {subject}\n\n" if subject else "") + body
    with store.read() as c:
        if not in_force(c):
            return None  # no rule in force: no roster read for the recipients, nothing written
        approved = mail_approved(c, author, key)
        all_addrs = [*to, *cc]
        recipients = mail_recipients(c, all_addrs)
        external = mail_has_external(c, all_addrs)
    check = recheck(store, primary, approved, most_calls=most_calls) if approved else None
    verdict = (
        check[1]
        if approved
        else preflight(
            store,
            primary,
            who,
            "mail",
            output,
            recipients,
            context={"to": [a.lower() for a in all_addrs], "recipient_external": external},
            contacts=contacts,
            most_calls=most_calls,
        )
    )
    return {
        "author": author,
        "key": key,
        "output": output,
        "approved": approved,
        "check": check,
        "verdict": verdict,
        "external": external,
        "recipients": recipients,
    }


def mail_decide(c, prep):
    """Inside the mail's (or letter's, `prep["operation"]`) write: {"outcome": "pass" | "unchecked" | "warn" (with
    `warning_line`) | "held" (with `held`, whose `text` says the rule and whom to appeal to), "rules": the rule ids
    this decision used (the hold it wrote or returned, a warning's, a consumed approval's; none for a refusal that
    names no rule)}. A held mail is never sent."""
    if prep is None:
        return {"outcome": "pass"}
    author, key, output, approved, verdict = (prep[k] for k in ("author", "key", "output", "approved", "verdict"))
    _mail_fail_closed(c, prep, verdict)
    operation = prep.get("operation") or "mail"
    noun, replay = NOUNS[operation], {SEND_KEYS[operation]: key}

    def rules_of(hold):
        return sorted(json.loads(hold["rule_ids"] or "[]")) if hold else []

    def used(gate):
        if gate and gate.get("hold_id"):
            return rules_of(_hold(c, gate["hold_id"]))
        return sorted(r["id"] for r in (gate or {}).get("warned", {}).get("rules", []))

    def why():
        """The judged check's unchecked reason, kept beside whatever else the decision used (a Directory warning)."""
        if verdict and (verdict["outcome"] == "unchecked" or verdict.get("unchecked_rules")):
            return {"unchecked": verdict.get("error") or "unchecked"}
        return {}

    def outcome(gate):
        if gate and gate.get("held"):
            return {"outcome": "held", **answer(gate), "rules": used(gate), **why()}
        if gate and gate.get("warned"):
            warned = {"warning_line": mail_warning_line(gate), **answer(gate)}
            return {"outcome": "warn", **warned, "rules": used(gate), **why()}
        if verdict and verdict["outcome"] == "unchecked":
            return {"outcome": "unchecked", "rules": [], **why()}
        return {"outcome": "pass", "rules": [], **why()}

    waiting = open_mail_hold(c, author, key, operation) if holds(verdict) else None
    if approved:
        if current_matched(c, approved) != {tuple(x) for x in prep["check"][0]}:
            return {
                "outcome": "held",
                "held": {
                    "id": approved["id"],
                    "text": f"The rules changed while this {noun} was checked. Send it again to check it.",
                },
                "rules": [],
            }
        if holds(verdict):
            # A newer rule holds an approved mail: the old approval is spent, and the mail has one hold.
            supersede_mail(c, approved["id"])
            if waiting:
                return {"outcome": "held", "held": held_again(c, waiting, verdict), "rules": rules_of(waiting)}
            return outcome(apply(c, verdict, output, replay))
        if not claim_mail(c, approved["id"]):
            # Another send already used this approval: this one stays a draft.
            return {
                "outcome": "held",
                "held": {"id": approved["id"], "text": f"This {noun}'s approval was already used. It stays a draft."},
                "rules": [],
            }
        gate = apply(c, verdict, output, replay) if verdict else None
        if gate and gate.get("held"):
            return outcome(gate)
        return {
            **outcome(gate),
            "outcome": "warn" if gate and gate.get("warned") else "pass",
            "approved": approved["id"],
            "rules": sorted({*rules_of(approved), *used(gate)}),  # the approval it consumed, and any warning
        }
    if waiting:
        return {"outcome": "held", "held": held_again(c, waiting, verdict), "rules": rules_of(waiting)}
    return outcome(apply(c, verdict, output, replay))


def seal(app):
    """Gives a built app every write registered while it was built, whatever order its parts installed in. Send anyway
    finds its replay here: a write missing from these tables is answered "can't be sent from here"."""
    table, prepare, audience = app.state.rule_tables
    table.update(REPLAY)
    prepare.update(PREPARE)
    audience.update(AUDIENCE)


def wire(app, *, store):
    # This app's writes, as registered while it was built (one server builds one app; tests build many). Routes that
    # install after this one register theirs later, so `seal` fills these once the app is whole.
    table, prepare, audience = dict(REPLAY), dict(PREPARE), dict(AUDIENCE)
    app.state.rule_tables = (table, prepare, audience)


class HoldSend(Contract):
    nonce: str = Field(min_length=1, max_length=200)


class HoldEmpty(Contract):
    pass


class HoldAppeal(Contract):
    why: str = Field(default="", max_length=2000)


class DraftCheck(Contract):
    text: Text
    to: str = Field(min_length=1, max_length=200)
    as_: Literal["message", "comment", "task", "assign"] = Field(default="message", alias="as")


class MailCheck(Contract):
    to: list[str] = Field(default_factory=list, max_length=200)
    cc: list[str] = Field(default_factory=list, max_length=200)
    subject: str = Field(default="", max_length=2000)
    body: str = Field(default="", max_length=500_000)


router = api_routing.router()


@router.post("/api/v2/bots/{bot}/mail-check")
def mail_check(request: Request, bot: str, body: MailCheck, deps: Injected):
    """The org rule check of one mail without sending it (a draft read before it goes): the same check the send
    queue runs on every bot's email (backend/modules/channels/mail/email_sending.py `rule_gate`). Only the bot itself asks, and Agent Ops
    asks for a person it acts for, whose mail is checked as that person (`checked_as`). A person's own mail is not
    checked (`not_checked`); another bot's token is refused."""
    store = deps.store
    mutate = deps.mutate
    who = request.state.identity
    found = checked_as(who, store.settings.assistant_bot)
    if not found or not H.is_bot(found[1]):
        return {"outcome": "not_checked"}
    with store.read() as c:
        named = H.resolve_bot(c, bot) or {}
    if found[1] != "bot:" + named.get("id", bot):
        raise Problem("forbidden", "A bot checks only its own mail", 403)
    prep = mail_prepare(
        store,
        request.app.state.judge,
        who,
        found[0],
        body.to,
        body.cc,
        body.subject,
        body.body,
        contacts=[*body.to, *body.cc],
    )
    return mutate(request, body, lambda c: mail_decide(c, prep))


@router.get(
    "/api/v2/rules/stats",
    **api_v2(
        "Rules",
        "getRuleCheckStats",
        "Rule checks today: checks, unchecked, blocked, dollars left under the decisions monthly cap, and whether checks are on",
    ),
)
def rules_stats(request: Request, deps: Injected):
    """The Rules page header: checks today, unchecked, blocked, dollars left under Decide's monthly cap, and on/off."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return stats(c, store.settings)


@router.get(
    "/api/v2/rule-holds",
    **api_v2(
        "Rules",
        "listRuleHolds",
        "The held writes the caller may read, as summaries, a page at a time: a review task's holds (task), a conversation's held writes (thread), or every held write the caller may read",
        "RuleHolds",
    ),
)
def rule_holds(
    request: Request,
    deps: Injected,
    task: str | None = None,
    thread: str | None = None,
    cursor: str | None = None,
    limit: int = HOLD_LIST_MAX,
):
    """The holds the caller may read, as summaries (open one for its text), a page at a time. `task` names a review
    task (its holds in any state), `thread` a conversation (its held writes), and neither lists every held write the
    caller may read. Pass `next_cursor` as `cursor` for the rest."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with store.read() as c:
        items, nxt = holds_listed(c, who, task or "", thread or "", cursor, limit, auth)
    return {"holds": items, "next_cursor": nxt}


@router.get(
    "/api/v2/rule-holds/{hold_id}",
    **api_v2(
        "Rules",
        "getRuleHold",
        "One held output as its reader sees it: the author reads the writes they made, a person or a bot; the reviewer and the person a bot reports to read the rest",
    ),
)
def rule_hold(request: Request, hold_id: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with store.read() as c:
        hold = _hold(c, hold_id)
        return view_hold(c, who, hold, auth=auth)


@router.post("/api/v2/rule-holds/{hold_id}/keep", **api_v2("Rules", "keepRuleHold", "The reviewer keeps it blocked"))
def rule_hold_keep(request: Request, hold_id: str, body: HoldEmpty, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: keep(c, who, hold_id, auth))


@router.post(
    "/api/v2/rule-holds/{hold_id}/withdraw",
    **api_v2(
        "Rules",
        "withdrawRuleHold",
        "The author takes a held write back to edit and resend it, or the person a bot reports to withdraws its post; nothing is sent",
    ),
)
def rule_hold_withdraw(request: Request, hold_id: str, body: HoldEmpty, deps: Injected):
    """The author takes back a held write to send it again (Edit and resend): the hold is kept, nothing is sent."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: withdraw(c, who, hold_id, auth))


@router.post(
    "/api/v2/rule-holds/{hold_id}/send",
    **api_v2(
        "Rules",
        "sendRuleHold",
        "The reviewer sends it anyway, once, with the hold's nonce; for a person's write that is the rule's author, its editors or an admin",
    ),
)
def rule_hold_send(request: Request, hold_id: str, body: HoldSend, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    table, prepare, audience = request.app.state.rule_tables
    who = request.state.identity
    prepared, check, ident = None, None, None
    with store.read() as c:
        hold = _hold(c, hold_id)
        ready = (
            _is_reviewer(who, hold, c, auth)
            and hold["state"] == "held"
            and not store.saved(c, who, request.url.path, request.headers.get("idempotency-key"))
        )
        if ready:
            require_hold_meeting(c, who.actor, hold)
            ready = _hold_nonce_matches(hold, body.nonce)
        if ready and hold["operation"] in prepare:
            ident = replay_identity(c, hold, auth)
    if ready and _expired(hold):
        # Past its time: it is kept unsent now, as the hourly sweep would, and nothing is replayed.
        with store.transaction() as c:
            fresh = _hold(c, hold_id)
            if fresh["state"] == "held":
                _expire(c, SimpleNamespace(actor=H.TICO_ACTOR, via="", task_actor=""), fresh)
        raise Problem("expired", EXPIRED, 409)
    if ready:
        # Both outside the write: rules changed since the hold are a new check, and the write's own check runs as it
        # would have for the original write (the rules it was held on are not asked again).
        check = recheck(store, request.app.state.judge, hold, audience, auth)
        if ident is not None and not holds(check[1]):
            stored = json.loads(hold["payload"] or "{}")
            try:
                prepared = prepare[hold["operation"]](store, ident, stored.get("replay") or {})
            except Exception as exc:  # noqa: BLE001 - the write's own preflight never stops the send
                LOG.warning("Hold replay preflight failed: %s", type(exc).__name__)
    try:
        return mutate(
            request, body, lambda c: send(c, who, hold_id, body.nonce, prepared, table, check, auth, audience)
        )
    finally:
        if hasattr(prepared, "release_uncommitted"):
            prepared.release_uncommitted(store)


@router.post(
    "/api/v2/rule-holds/{hold_id}/appeal",
    **api_v2("Rules", "appealRuleHold", "The author bot asks the reviewer to look, with why"),
)
def rule_hold_appeal(request: Request, hold_id: str, body: HoldAppeal, deps: Injected):
    """The author bot asks the reviewer to look. Never checked by rules: it delivers nothing."""
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: appeal(c, who, hold_id, body.why))


@router.post(
    "/api/v2/rules/check",
    **api_v2(
        "Rules",
        "checkRuleDraft",
        "A bot checks a draft as the write it will be; sending that exact draft then costs no second check",
    ),
)
def rules_check(request: Request, body: DraftCheck, deps: Injected):
    """A bot checks a draft as the write it will be (`tico rules check`): the same input, and the verdict cached, so
    sending that exact draft costs no second call. A person's draft is checked as theirs."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    found = checked_as(who, store.settings.assistant_bot)
    if not found:
        return {"outcome": "not_checked", "rules": [], "reason": "Nothing to check"}
    author = found[0]
    from . import limits

    with store.transaction() as c:
        to = auth.target(c, who, body.to)
        taken = limits.take(c, f"{DRAFT_CALL}:{H.new_id()}", {author: DRAFT_CALL})
    if isinstance(taken, limits.Limited):
        raise Problem("budget", f"{author} is at the draft check limit: {taken.words()}", 429)
    operation = DRAFT_AS[body.as_]
    verdict = preflight(store, request.app.state.judge, who, operation, body.text, [to], draft=True)
    with store.transaction() as c:
        H.event(c, author, "rules.draft", operation, {"operation": operation})
    if not verdict:
        return {"outcome": "pass", "rules": [], "cached": False}
    broken = [
        {"id": r["id"], "text": r["text"], "if_broken": r["if_broken"]}
        for r in verdict["rules"]
        if r["id"] in verdict["broken"]
    ]
    return {
        "outcome": verdict["outcome"],
        "rules": broken,
        "cached": verdict["cached"],
        **({"reason": verdict["error"]} if verdict.get("error") else {}),
    }


__all__ = [
    "ACTIONS",
    "OPERATIONS",
    "REPLAY",
    "answer",
    "apply",
    "author_of",
    "check_as",
    "checked_as",
    "digest",
    "health_findings",
    "held_for",
    "held_note",
    "holds",
    "inbound",
    "on",
    "place_for",
    "preflight",
    "replayer",
    "reviewer_for",
    "seal",
    "stats",
    "warned_text",
    "watched",
]
