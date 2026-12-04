# pyright: strict
"""Plain Rules evaluation core (backend/monitor_core.py): code checks facts; Decide judges one plain-English `Only if`
condition (`ask`) per Rule against a single `holds` noul question (questions/monitor.json).

A Rule with a blank `ask` is facts-only ($0 free) and never calls `ask()`. A Rule with a non-empty `ask` asks Decide
whether the condition holds on each target (`Target`: trusted `target` + `facts` plus quoted `evidence`). Private
targets always go alone; non-private targets sharing a reader batch up to `decide_groups.MOST` to a call.

Decide answers `yes` (>= 0.8), `no` (<= 0.2), or `unsure` (in between), plus an optional short factual reason sanitized
through `sanitize_reason` (capped at 160 chars, stripped of `@`, URLs, and newlines) and surfaced only quoted via
`quoted_reason()` to woken bots and task history — never in holds, titles, or mentions.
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
HOLD_QID = "holds"
ASK_CHARS = 500
REASON_CHARS = 160
YES_AT = 0.8
NO_AT = 0.2
QUOTE_CHARS = 2_000  # one quoted evidence text, at most
QUOTES = 20  # quoted texts in one blob, newest kept
CALL = "monitor.call"
# Errors a call ends in before it is sent: over the spend cap or a day's budget, or no provider set up.
UNSENT = ("spend_cap", "budget", "unconfigured")
PREVIEW = "monitor.preview"
LEAVE_ALONE = "leave_alone"

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"@\S*")
_SPACE_RE = re.compile(r"\s+")


class Target(Protocol):
    """What a Rule checks, as an adapter builds it."""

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
    `reader_key` groups targets that the same readers may read; `mark` is the snapshot's evidence mark (a Rule's own
    notes never change it: the adapter leaves them out)."""

    id: str
    target: Row
    facts: Row = field(default_factory=lambda: {})
    evidence: Sequence[Row] = ()
    private: bool = False
    reader_key: str = "company"
    mark: str = ""
    max_chars: int = QUOTE_CHARS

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
PREVIEWED_S = 3600  # how recent a person's preview of the same enforcing Rule must be to save it
DIGESTED = ("ask", "then", "do", "timer", "cond")


def preview_digest(shape: Row, *, on: str, monitor_id: str = "", version: int | None = None) -> str:
    """What a preview and a save of the same enforcing Rule share: where it watches, which Rule it is (none for a new
    one), its saved version if given, its plain-English `ask`, action (`then`/`do`), and When (`timer`/`cond`)."""
    bound: Row = {
        "on": on,
        "monitor_id": monitor_id or "",
        **({"version": int(version)} if version is not None else {}),
        **{k: shape.get(k) for k in DIGESTED},
    }
    return hashlib.sha256(json.dumps(bound, sort_keys=True, default=str).encode()).hexdigest()[:24]


def previewed(conn: Any, actor: str, on: str, digest: str) -> bool:
    """Whether `actor` previewed a Rule with this digest at `on` within PREVIEWED_S (a `monitor.preview` event; a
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
    """The places a saved sweep rule watches, as a preview names them (`<kind>:<id>`): system, task, each stage,
    pipeline, or company."""
    if rule.get("on_kind") == "system":
        return [f"system:{rule.get('target_id') or 'health'}"]
    if rule.get("target_id"):
        return [f"task:{rule['target_id']}"]
    stages = cast(list[Any], rule.get("stages") or [])
    if stages:
        return [f"stage:{s}" for s in stages]
    return [f"pipeline:{rule['pipeline_id']}"] if rule.get("pipeline_id") else ["company:"]


# ----------------------------------------------------------------------------- plain Rule condition & reason
def parse(value: object, default: Any) -> Any:
    """A stored JSON column as a value: a decoded one passes through, an unreadable one is `default`."""
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(str(value)) if value else default
    except ValueError:
        return default


def check_ask(value: object) -> str:
    """A Rule's plain-English `Only if` condition (`''` = facts-only, $0 free; at most ASK_CHARS characters)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Only if must be plain text")
    text = value.strip()
    if len(text) > ASK_CHARS:
        raise ValueError(f"Only if must be at most {ASK_CHARS} characters")
    return text


def sanitize_reason(value: object) -> str:
    """Sanitize Decide's short reason before showing it quoted to woken bots or task history: strip URLs, `@` mentions,
    and newlines, collapse spaces, and cap at REASON_CHARS (160). Never used in holds, titles, or mentions."""
    if not isinstance(value, str):
        return ""
    clean = _URL_RE.sub("", value)
    clean = _MENTION_RE.sub("", clean)
    clean = clean.replace("@", "")
    clean = _SPACE_RE.sub(" ", clean).strip()
    if len(clean) > REASON_CHARS:
        clean = clean[: REASON_CHARS - 1].rstrip() + "…"
    return clean


def quoted_reason(value: object) -> str:
    """A Decide reason quoted and labelled for a woken bot or task history, or '' when none is present."""
    clean = sanitize_reason(value)
    return f'Decision model\'s reason (may be wrong): "{clean}"' if clean else ""


# ----------------------------------------------------------------------------- asking
def built(ask_text: str, qset: Row | None = None) -> Row:
    """The single `holds` noul question as one call asks it, `{ask}` filled with the person's plain-English words as a
    JSON string so the words stay words."""
    clean = check_ask(ask_text)
    if not clean:
        raise ValueError("A decision-model check needs a plain-English Only if condition")
    found = qset or _J.load_set(QSET)
    template = cast(Row, cast(Row, found["questions"])[HOLD_QID])
    instructions = dict(cast(Row, template["instructions"]))
    instructions["question"] = str(instructions["question"]).replace("{ask}", json.dumps(clean))
    return {HOLD_QID: {**template, "instructions": instructions}}


@dataclass
class Asked:
    """What `ask` got back: per target (in order) its answers (`{holds: {noul}, ...}`) or the error it ended in, and
    the calls made."""

    answers: list[Row | BaseException]
    calls: list[DG.Call]
    label: str


class Limited(J.JudgeError):
    """The Rule's call limit has no room: not sent, as if Decide were unavailable, until `until`."""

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
    """Ask Decide the Rule's plain-English `ask` condition about every target, with no transaction held. Private
    targets go alone, the rest up to decide_groups.MOST to a call, grouped by reader. Each call is charged first
    (`monitor.call` on the Rule, `monitor.preview` on `scope` for a preview) and audited after (`judge.call`, with
    `monitor_id`). `engine` None is Decide unconfigured: every target gets JudgeError("unconfigured")."""
    qset = cast(Row, _J.load_set(QSET))
    label = str(qset["label"])
    raw_ask = monitor.get("ask") if "ask" in monitor else monitor.get("jev")
    questions = built(check_ask(raw_ask), qset)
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
            if not isinstance(answers, dict):
                out.append(_J.JudgeError("shape", "no answers"))
                continue
            merged: Row = dict(cast(Row, answers))
            evidence = reply.get("evidence")
            if isinstance(evidence, dict) and isinstance(cast(Row, evidence).get("summary"), str):
                merged.setdefault("reason", cast(Row, evidence)["summary"])
            elif isinstance(reply.get("reason"), str):
                merged.setdefault("reason", reply["reason"])
            out.append(merged)
    return Asked(out, calls, label)


def _audit(store: "Store", calls: Sequence[DG.Call], label: str, monitor_id: str, preview: bool) -> None:
    """One `judge.call` event per call sent, carrying the Rule's id. A call the limit stopped was never sent."""
    from . import hubdb as H

    sent = [call for call in calls if call.sent and not isinstance(call.error, Limited)]
    if not sent:
        return
    extra: Row = {"monitor_id": monitor_id, **({"preview": True} if preview else {})}
    with store.transaction() as c:
        for call in sent:
            H.event(c, H.TICO_ACTOR, "judge.call", label, DG.audit_row(call, label, **extra))


# ----------------------------------------------------------------------------- answer -> verdict
def verdict(answer: Row) -> Row:
    """Turn a single `holds` noul answer into {word: 'yes'|'no'|'unsure', noul: float, reason: str}.
    Bands: <= NO_AT (0.2) is 'no', >= YES_AT (0.8) is 'yes', between is 'unsure'."""
    holds = answer.get(HOLD_QID)
    entry: Row = cast(Row, holds) if isinstance(holds, dict) else answer
    raw_p = entry.get("noul")
    if isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool):
        p = float(raw_p)
        word = "yes" if p >= YES_AT else "no" if p <= NO_AT else "unsure"
    else:
        p = 0.5
        word = "unsure"
    raw_reason = entry.get("reason") or answer.get("reason") or ""
    return {"word": word, "noul": p, "reason": sanitize_reason(raw_reason)}
