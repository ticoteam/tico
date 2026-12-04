# pyright: strict
"""Monitors: the one evaluation core under the three policy stores (a gate's `org_rules`, a wake rule's `rules`, a
sweep's `stage_rules`). Code checks facts; Decide judges meaning.

A Monitor is the row it lives on plus three things this module reads:

- `questions`: 1 to MOST_QUESTIONS typed questions a person wrote, each built from a template of the `monitor` question
  set (questions/monitor.json): `yes_no`, `pick` (its own `options`, 2 to 10) or `score` (its own `levels`, 2 to 10).
- `then_map`: what each answer does: `{"rules": [{"if": {qid: answer}, "do": action or [actions], ...}], "else":
  action, "at": confidence}`. A rule matches when every answer it names is given with at least `at` confidence (a
  `yes_no` is "yes" at a probability of `at` or more and "no" at `1 - at` or less; a `score` matches `{"gte": n}`). A
  list in `do` escalates: each check of the same snapshot takes the next action after the last one taken.
- the targets, as `Target`s the adapter builds: what is checked (`target`), what plain code found true of it (`facts`)
  and quoted text people and bots wrote (`evidence`).

`ask` sends every target's blob with all of the Monitor's questions in one call: targets that are not private and share
a reader go up to decide_groups.MOST to a call; a private target always goes alone. Only typed answers come back
(`clients/judge.check_answers` rebuilds them), and `decide` maps them to one of the Monitor's own configured action ids:
no model text ever reaches an action, a mention or a hold reason. Each call is charged to the `monitor.call` limit
(`monitor.preview` for a preview) before it is sent, and written as one `judge.call` event carrying `monitor_id`
(backend/decide_readout.py groups by it).
"""

import hashlib
import json
import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from clients import judge as J

from . import decide_groups as DG

if TYPE_CHECKING:
    from .store import Store

Row = dict[str, Any]
Engine = Callable[..., Any]

_J: Any = J  # the client is plain, untyped stdlib code shared with the CLI and the runner
QSET = "monitor"
TYPES = ("yes_no", "pick", "score")
MOST_QUESTIONS = 5
MOST_OPTIONS = 10
ASK_CHARS = 500
QID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
OPTION = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
AT = 0.7  # the confidence a rule's answers need when the Monitor sets none (questions/monitor.json `act`)
QUOTE_CHARS = 2_000  # one quoted evidence text, at most
QUOTES = 20  # quoted texts in one blob, newest kept
CALL = "monitor.call"
# Errors a call ends in before it is sent: over the spend cap or a day's budget, or no provider set up.
UNSENT = ("spend_cap", "budget", "unconfigured")
PREVIEW = "monitor.preview"
LEAVE_ALONE = "leave_alone"


class Target(Protocol):
    """What a Monitor checks, as an adapter builds it."""

    @property
    def id(self) -> str: ...

    @property
    def private(self) -> bool: ...

    @property
    def reader_key(self) -> str: ...

    def blob(self) -> Row: ...

    def evidence_mark(self) -> str: ...


@dataclass(frozen=True)
class Item:
    """One target: `target` and `facts` are what code read (trusted), `evidence` what people and bots wrote, quoted.
    `reader_key` groups targets that the same readers may read; `mark` is the snapshot's evidence mark (a Monitor's own
    notes never change it: the adapter leaves them out)."""

    id: str
    target: Row
    facts: Row = field(default_factory=lambda: {})
    evidence: Sequence[Row] = ()
    private: bool = False
    reader_key: str = "company"
    mark: str = ""
    max_chars: int = QUOTE_CHARS  # a gate quotes up to its own too-large limit: nothing it passes goes unread

    def blob(self) -> Row:
        return {"target": self.target, "facts": self.facts, "evidence": quoted(self.evidence, self.max_chars)}

    def evidence_mark(self) -> str:
        return self.mark


def quoted(evidence: Iterable[Row], max_chars: int = QUOTE_CHARS) -> list[Row]:
    """Each text as quoted evidence: who wrote it (a kind, never a name the model could take for an instruction), when,
    and the text cut to `max_chars`; the newest QUOTES kept."""
    out: list[Row] = []
    for one in evidence:
        text = str(one.get("text") or "")
        cut = text if len(text) <= max_chars else text[: max_chars - 1] + "…"
        out.append({"by": str(one.get("by") or "someone"), "at": str(one.get("at") or ""), "quote": cut})
    return out[-QUOTES:]


# ----------------------------------------------------------------------------- preview receipts
PREVIEWED_S = 3600  # how recent a person's preview of the same Monitor must be to save or accept one that acts
DIGESTED = ("questions", "then_map", "timer", "cond", "every_minutes", "recheck_minutes")


def preview_digest(shape: Row, *, on: str, monitor_id: str = "") -> str:
    """What a preview and a save (or an accept) of the same Monitor share: where it watches, which Monitor it is (none
    for a new one), its questions, what the answers do, and when and how often it checks."""
    bound: Row = {"on": on, "monitor_id": monitor_id or "", **{k: shape.get(k) for k in DIGESTED}}
    return hashlib.sha256(json.dumps(bound, sort_keys=True, default=str).encode()).hexdigest()[:24]


def previewed(conn: Any, actor: str, on: str, digest: str) -> bool:
    """Whether `actor` previewed a Monitor with this digest at `on` within PREVIEWED_S (a `monitor.preview` event; a
    preview whose every answer failed writes none)."""
    from . import hubdb

    H: Any = hubdb
    since = H.shift(H.now(), seconds=-PREVIEWED_S)
    return (
        conn.execute(
            "SELECT 1 FROM events WHERE action='monitor.preview' AND actor=? AND created_at>=? "
            "AND json_extract(detail, '$.digest')=? AND json_extract(detail, '$.on')=? LIMIT 1",
            (actor, since, digest, on),
        ).fetchone()
        is not None
    )


def rule_ons(rule: Row) -> list[str]:
    """The places a saved sweep rule watches, as a preview names them (`<kind>:<id>`): its task, each of its stages,
    its pipeline, or the company."""
    if rule.get("target_id"):
        return [f"task:{rule['target_id']}"]
    stages = cast(list[Any], rule.get("stages") or [])
    if stages:
        return [f"stage:{s}" for s in stages]
    return [f"pipeline:{rule['pipeline_id']}"] if rule.get("pipeline_id") else ["company:"]


# ----------------------------------------------------------------------------- the Monitor's shape
def parse(value: object, default: Any) -> Any:
    """A stored JSON column as a value: a decoded one passes through, an unreadable one is `default`."""
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(str(value)) if value else default
    except ValueError:
        return default


def check_questions(value: object) -> list[Row]:
    """The Monitor's questions, refused with a plain reason (ValueError) when they cannot be asked. `[]` is no
    questions: the row acts on its facts alone, as before Monitors."""
    found = parse(value, None)
    if not isinstance(found, list):
        raise ValueError("Questions are a list")
    listed = cast(list[Any], found)
    if len(listed) > MOST_QUESTIONS:
        raise ValueError(f"A Monitor asks at most {MOST_QUESTIONS} questions")
    out: list[Row] = []
    seen: set[str] = set()
    for raw in listed:
        if not isinstance(raw, dict):
            raise ValueError("Each question is a map with an id, a type and what it asks")
        q = cast(Row, raw)
        qid, kind, ask = str(q.get("id") or ""), q.get("type"), str(q.get("ask") or "").strip()
        if not QID.match(qid) or qid in seen:
            raise ValueError("Each question has its own id: lower-case letters, digits and _")
        seen.add(qid)
        if kind not in TYPES:
            raise ValueError(f"A question's type is one of {', '.join(TYPES)}")
        if not ask or len(ask) > ASK_CHARS:
            raise ValueError(f"A question asks something, in at most {ASK_CHARS} characters")
        one: Row = {"id": qid, "type": kind, "ask": ask}
        if kind == "pick":
            options = q.get("options")
            if not isinstance(options, dict) or not 2 <= len(cast(Row, options)) <= MOST_OPTIONS:
                raise ValueError(f"A pick-one question has 2 to {MOST_OPTIONS} options")
            opts = {str(k): str(v or "") for k, v in cast(Row, options).items()}
            if not all(OPTION.match(k) for k in opts) or "unsure" in opts:
                raise ValueError("An option's name is lower-case letters, digits and _ (and not `unsure`)")
            one["options"] = opts
        if kind == "score":
            levels = q.get("levels")
            if not isinstance(levels, list) or not 2 <= len(cast(list[Any], levels)) <= MOST_OPTIONS:
                raise ValueError(f"A score question has 2 to {MOST_OPTIONS} levels")
            one["levels"] = [str(level) for level in cast(list[Any], levels)]
        out.append(one)
    return out


def check_then_map(value: object, questions: Sequence[Row], actions: Sequence[str]) -> Row:
    """What each answer does, refused (ValueError) when it names a question, an answer or an action that is not the
    Monitor's own. `actions` are the adapter's configured action ids."""
    found = parse(value, None)
    if not isinstance(found, dict):
        raise ValueError("Then is a map of rules")
    then = cast(Row, found)
    by_id = {str(q["id"]): q for q in questions}
    at = then.get("at", AT)
    if not isinstance(at, (int, float)) or not 0.5 <= float(at) <= 1:
        raise ValueError("A Monitor acts at a confidence between 0.5 and 1")
    rules: Any = then.get("rules") or []
    if not isinstance(rules, list):
        raise ValueError("Then's rules are a list")
    out_rules: list[Row] = []
    for raw in cast(list[Any], rules):
        if not isinstance(raw, dict) or not isinstance(cast(Row, raw).get("if"), dict):
            raise ValueError("Each rule has an If (question: answer) and a Do")
        rule = cast(Row, raw)
        cond = cast(Row, rule["if"])
        if not cond:
            raise ValueError("Each rule's If names at least one answer")
        for qid, want in cond.items():
            q = by_id.get(str(qid))
            if not q:
                raise ValueError(f"Rule names no question of this Monitor: {qid}")
            _check_want(q, want)
        do = _do_list(rule.get("do"))
        if not do or any(a not in actions for a in do):
            raise ValueError(f"Do is one of {', '.join(actions)}, or a list of them")
        one: Row = {"if": cond, "do": do if isinstance(rule.get("do"), list) else do[0]}
        _check_params(rule)
        for key in ("recheck_minutes", "days", "tag"):
            if key in rule:
                one[key] = rule[key]
        out_rules.append(one)
    otherwise = str(then.get("else") or LEAVE_ALONE)
    if otherwise not in actions:
        raise ValueError(f"Else is one of {', '.join(actions)}")
    return {"rules": out_rules, "else": otherwise, "at": float(at)}


def _check_params(rule: Row) -> None:
    """A rule's own timing, refused as it is saved rather than when an answer settles it: how long Leave alone waits
    (`recheck_minutes`) and how long a snooze lasts (`days`)."""
    from .monitor_actions import SNOOZE_DAYS
    from .stage_rules import RECHECK_MINUTES

    recheck = rule.get("recheck_minutes")
    if "recheck_minutes" in rule and (
        not isinstance(recheck, int)
        or isinstance(recheck, bool)
        or not RECHECK_MINUTES[0] <= recheck <= RECHECK_MINUTES[1]
    ):
        raise ValueError(f"A Monitor looks again after {RECHECK_MINUTES[0]} to {RECHECK_MINUTES[1]} minutes")
    days = rule.get("days")
    if "days" in rule and (
        not isinstance(days, int) or isinstance(days, bool) or not SNOOZE_DAYS[0] <= days <= SNOOZE_DAYS[1]
    ):
        raise ValueError(f"A Monitor snoozes for {SNOOZE_DAYS[0]} to {SNOOZE_DAYS[1]} days")


def _check_want(q: Row, want: object) -> None:
    kind = q["type"]
    if kind == "yes_no" and want not in ("yes", "no"):
        raise ValueError(f"{q['id']} is answered yes or no")
    if kind == "pick" and want not in q.get("options", {}):
        raise ValueError(f"{q['id']} is answered with one of its options")
    if kind == "score":
        gte: object = cast(Row, want).get("gte") if isinstance(want, dict) else None
        if not isinstance(gte, int) or not 0 <= gte < len(q.get("levels") or []):
            raise ValueError(f"{q['id']} is matched as {{\"gte\": level}}")


def _do_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(a) for a in cast(list[Any], value)]
    return []


# ----------------------------------------------------------------------------- asking
def built(questions: Sequence[Row], qset: Row | None = None) -> Row:
    """The Monitor's questions as one call asks them: each from its template, `{ask}` filled with the person's words (as
    a JSON string, so the words stay words), a pick's options and a score's levels its own."""
    found = qset or _J.load_set(QSET)
    templates = cast(Row, found["questions"])
    out: Row = {}
    for q in questions:
        template = cast(Row, templates[q["type"]])
        instructions = dict(cast(Row, template["instructions"]))
        instructions["question"] = str(instructions["question"]).replace("{ask}", json.dumps(q["ask"]))
        one: Row = {**template, "instructions": instructions}
        if q["type"] == "pick":
            one = cast(Row, _J.with_options(one, q["options"]))
        if q["type"] == "score":
            one = {**one, "criteria": list(q["levels"])}
        out[q["id"]] = one
    return out


@dataclass
class Asked:
    """What `ask` got back: per target (in order) its answers (`{qid: answer}`) or the error it ended in, and the
    calls made."""

    answers: list[Row | BaseException]
    calls: list[DG.Call]
    label: str


class Limited(J.JudgeError):
    """The Monitor's call limit has no room: not sent, as if Decide were unavailable, until `until`."""

    def __init__(self, until: str) -> None:
        super().__init__("unavailable", "limited")
        self.until = until


def ask(
    store: "Store",
    engine: Engine | None,
    monitor: Row,
    targets: Sequence[Target],
    *,
    preview: bool = False,
    scope: str | None = None,
    charge: bool = True,
) -> Asked:
    """Ask Decide the Monitor's questions about every target, with no transaction held. Private targets go alone, the
    rest up to decide_groups.MOST to a call, grouped by reader. Each call is charged first (`monitor.call` on the
    Monitor, `monitor.preview` on `scope` for a preview: a call over the limit is not sent and its targets get
    `Limited`) and audited after (`judge.call`, with `monitor_id`). `charge` False: the caller reserved the calls on its
    own limit already (a bot's enforcing rule check, org_rule_check.reserve_gate). `engine` None is Decide
    unconfigured: every target gets JudgeError("unconfigured")."""
    qset = cast(Row, _J.load_set(QSET))
    label = str(qset["label"])
    questions = built(check_questions(monitor.get("questions")), qset)
    monitor_id = str(monitor.get("id") or "")
    if engine is None:
        return Asked([_J.JudgeError("unconfigured", "no decision model") for _ in targets], [], label)
    action = PREVIEW if preview else CALL
    charge_on = scope or f"monitor:{monitor_id}"
    replies: list[Row | BaseException | None] = [None] * len(targets)
    calls: list[DG.Call] = []

    def charged(state: Any, asked: Row, called: str | None = None) -> Any:
        from . import limits

        if not charge:
            return engine(state, asked, called)
        action_id = f"{action}:{uuid.uuid4().hex}"
        with store.transaction() as c:
            taken = limits.take(c, action_id, {charge_on: action})
        if isinstance(taken, limits.Limited):
            raise Limited(taken.until)
        try:
            return engine(state, asked, called)
        except J.JudgeError as exc:
            if exc.code in UNSENT:
                with store.transaction() as c:
                    limits.release_action(c, action_id)  # never sent, so it takes no room
            raise

    groups: dict[str, list[int]] = {}
    for n, target in enumerate(targets):
        key = f"solo:{n}" if target.private else f"reader:{target.reader_key}"
        groups.setdefault(key, []).append(n)
    for key, members in groups.items():
        items: list[DG.Item] = [(targets[n].blob(), questions) for n in members]
        size = 1 if key.startswith("solo:") else DG.MOST
        for run in DG.packs(items, size):
            for place, reply in zip(
                run, DG.ask_run(charged, [items[p] for p in run], label, calls, [members[p] for p in run]), strict=True
            ):
                replies[members[place]] = reply
    _audit(store, calls, label, monitor_id, preview)
    out: list[Row | BaseException] = []
    for reply in replies:
        if isinstance(reply, BaseException):
            out.append(reply)
        elif reply is None:
            out.append(_J.JudgeError("shape", "no reply"))
        else:
            answers: Any = reply.get("answers")
            out.append(cast(Row, answers) if isinstance(answers, dict) else _J.JudgeError("shape", "no answers"))
    return Asked(out, calls, label)


def _audit(store: "Store", calls: Sequence[DG.Call], label: str, monitor_id: str, preview: bool) -> None:
    """One `judge.call` event per call sent, carrying the Monitor's id. A call the limit stopped was never sent."""
    from . import hubdb as H

    sent = [call for call in calls if call.sent and not isinstance(call.error, Limited)]
    if not sent:
        return
    extra: Row = {"monitor_id": monitor_id, **({"preview": True} if preview else {})}
    with store.transaction() as c:
        for call in sent:
            H.event(c, H.TICO_ACTOR, "judge.call", label, DG.audit_row(call, label, **extra))


# ----------------------------------------------------------------------------- answers to an action
def answer_word(question: Row, answer: Row, at: float) -> object:
    """One typed answer as a rule reads it: "yes"/"no" for a yes_no, the option for a pick, the level for a score;
    "unsure" when its confidence is under `at`."""
    kind = question["type"]
    if kind == "yes_no":
        p = float(answer.get("noul") or 0)
        return "yes" if p >= at else "no" if p <= 1 - at else "unsure"
    if float(answer.get("confidence") or 0) < at:
        return "unsure"
    if kind == "pick":
        return str(answer.get("choice") or "unsure")
    return int(round(float(answer.get("score") or 0)))


def decide(monitor: Row, answers: Row, last_action: str | None = None) -> Row:
    """The verdict: which rule matched (`rule`, its place, or None for Else), the action (`action`, one of the Monitor's
    configured ids) with its configured params, and the answers as words (`words`). An escalating Do takes the action
    after `last_action` (the one taken on this same snapshot), staying on its last."""
    questions = check_questions(monitor.get("questions"))
    then = cast(Row, parse(monitor.get("then_map"), {}))
    at = float(then.get("at") or AT)
    by_id = {str(q["id"]): q for q in questions}
    words: Row = {
        qid: answer_word(by_id[qid], cast(Row, answers[qid]), at) for qid in by_id if isinstance(answers.get(qid), dict)
    }
    for place, rule in enumerate(cast(list[Row], then.get("rules") or [])):
        if all(_matched(by_id.get(str(qid)), words.get(str(qid)), want) for qid, want in cast(Row, rule["if"]).items()):
            do = _do_list(rule.get("do"))
            action = do[0]
            if last_action in do:
                action = do[min(do.index(str(last_action)) + 1, len(do) - 1)]
            params = {k: rule[k] for k in ("recheck_minutes", "days", "tag") if k in rule}
            return {"rule": place, "action": action, "params": params, "words": words}
    return {"rule": None, "action": str(then.get("else") or LEAVE_ALONE), "params": {}, "words": words}


def _matched(question: Row | None, word: object, want: object) -> bool:
    if question is None or word is None or word == "unsure":
        return False
    if question["type"] == "score":
        gte: object = cast(Row, want).get("gte") if isinstance(want, dict) else None
        return isinstance(word, int) and isinstance(gte, int) and word >= gte
    return word == want


def from_stored(
    rule_id: str, name: str, stored: object, actions: Sequence[str], yes_action: str, else_action: str
) -> Row | None:
    """A Monitor kept on a store with no `then_map` column (a gate's `org_rules.questions`, a wake rule's
    `rules.questions`): a list of questions, where every yes/no answered yes takes `yes_action` and anything else
    `else_action`, or {"questions": [...], "then_map": {...}} over `actions`. None when it asks nothing."""
    found = parse(stored, [])
    listed: object = cast(Row, found).get("questions") if isinstance(found, dict) else found
    questions = check_questions(listed or [])
    if not questions:
        return None
    given: object = cast(Row, found).get("then_map") if isinstance(found, dict) else None
    if given:
        then_map = check_then_map(given, questions, actions)
    else:
        yes = {str(q["id"]): "yes" for q in questions if q["type"] == "yes_no"}
        then_map = {"rules": [{"if": yes, "do": yes_action}] if yes else [], "else": else_action, "at": AT}
    return {"id": rule_id, "name": name, "questions": questions, "then_map": then_map}
