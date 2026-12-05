# pyright: strict
"""How Decide judges a piece of evidence against a requirement: one attachment, one rubric, one model.

`judge_once` is the seam. Every rubric, a preset's line or a team's own, is asked the same way: the question set's one
`met` question (QUESTION_SET) about the requirement, the work and the attachment, read on one bar (MET_AT, NOT_MET_AT)
as met, not met or unsure. Beside it the same call asks which line of the page the answer rests on (READ), so a verdict
that is not met says what the model read, in one line, never a probability. A call that did not give an answer (an
error, a timeout, an answer that cannot be read, no model, the team's Decide cap) is not a verdict: it is `failed`, with
what went wrong as its reason, and the caller retries it (page_verdicts). Nothing unsure or failed passes work.

Pipeline judges use Decide Low (`tico-decide-low`) through judge.server_engine, so their spend counts against the team's
Decide cap. The model is never asked while a write transaction is open.

`judge_many` asks about several (requirement, attachment) pairs at once: up to GROUP pages share one call
(backend/decide_groups.py), and each pair gets back only its own answer, read exactly as `judge_once` reads one.
"""

import hashlib
import html
import json
import logging
import math
import re
import sqlite3
from typing import Any, TYPE_CHECKING, cast

from clients import judge as clients_judge

from . import decide_groups as DG
from . import file_library
from . import hubdb
from . import judge as server_judge

# These modules are untyped: through Any, their calls are Any here, not partially unknown (as in stranded_resume.py).
H: Any = hubdb
J: Any = clients_judge
judge: Any = server_judge
files: Any = file_library
JudgeError = clients_judge.JudgeError

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

    from .auth import Auth
    from .config import Settings
    from .store import Store

LOG = logging.getLogger("tico.pipeline_judges")

# The pipeline's historical judge identifier maps to the Gateway's Decide Low tier.
MODELS: dict[str, str] = {"jev": "tico-decide-low"}
DEFAULT_MODEL = "jev"
QUESTION_SET = "pipeline-requirement"
# The bar: met at 0.75 or more, not met at 0.2 or less. It lives here and nowhere else (the eval imports it), and no
# company or pipeline stores its own.
MET_AT, NOT_MET_AT = 0.75, 0.2
REASON_BYTES = 500
# The page line the model's answer rests on: asked in the same call as the verdict, as a choice of the page's first
# LINES_OFFERED lines (`page_lines`), each offered up to LINE_CHARS, or NO_LINE.
READ = "read"
NO_LINE = "none"
LINES_OFFERED = 80
LINE_CHARS = 140
# How much of the evidence's text and the task's spec the model is sent: together under half of its state limit
# (clients/judge.py MAX_STATE_CHARS), so a page a bot writes is read whole. A longer text is cut and flagged truncated.
TEXT_CHARS = 40_000
SPEC_CHARS = 12_000
STATE_CHARS = clients_judge.MAX_STATE_CHARS * 3 // 4  # the most JSON `_fit` lets through: a quarter of the limit spare
NO_EVIDENCE = "No evidence is attached."
CANNOT_SEE = "Tico could not read all of this evidence, so a person decides."
TOO_LONG = "This {what} is too long for the Decision model to read: keep it under {chars:,} characters."
SPEC_CUT = "The judge saw only the start of this work's spec, so a person decides."
# The engine a test or a harness may set: (model, state, questions, label) -> {p, reason, provider, model, cost_usd,
# latency_ms}. None, with no installed store, asks no one, so every call fails until a caller sets one.
ENGINE: "Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]] | None" = None
# The raw engine a test may set for `judge_many`: (state, questions, label) -> the decision answer ({answers, cost_usd,
# provider, model, ms}), as judge.server_engine gives it. None asks the installed store's model.
ASK: "Callable[[dict[str, Any], dict[str, Any], str], dict[str, Any]] | None" = None
# Pages asked about in one call (backend/decide_groups.py). One until a replay shows grouped verdicts match the ones
# given alone; then DG.MOST.
GROUP = 1
# A page attached to several requirements read once, with one question per requirement. Off until the same replay shows
# the merged call gives each requirement the verdict it gets alone.
SAME_PAGE = False
# The store the server installed (install): judge_once asks the production engine on it when no engine is given.
_installed_store: Any = None


def _words(text: object) -> str:
    return " ".join(str(text or "").split())


def judge_model_of(conn: sqlite3.Connection, pipeline_id: str | None) -> str:
    """The pipeline judge's identifier. The Gateway chooses the underlying Decide Low model."""
    return DEFAULT_MODEL


def verdict_of(p: float) -> str:
    """met at MET_AT or more, not_met at NOT_MET_AT or less, unsure between."""
    if p >= MET_AT:
        return "met"
    if p <= NOT_MET_AT:
        return "not_met"
    return "unsure"


def reason_for(verdict: str, name: str) -> str:
    """One line naming the requirement (its short name, never its full rubric) and no probability. Never empty."""
    what = f'"{_words(name)}"' if _words(name) else "the check"
    if verdict == "met":
        return f"Meets {what}."
    if verdict == "not_met":
        return f"Doesn't meet {what}."
    return f"Can't tell if it meets {what}."


def _probability(value: object) -> float | None:
    """A probability from a model's answer, clamped to 0..1; None when it is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        score = float(value)
    except ValueError:
        return None
    return min(1.0, max(0.0, score)) if math.isfinite(score) else None


def page_lines(text: object) -> list[str]:
    """The lines of a page's text the model may pick as what its answer rests on: an HTML page's text without its tags,
    one line per block of eight characters or more, the first LINES_OFFERED, each cut to LINE_CHARS."""
    if not isinstance(text, str) or not text.strip():
        return []
    if "<" in text and ">" in text:
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "\n", text))
    out: list[str] = []
    for raw in text.splitlines():
        line = _words(raw)
        if len(line) < 8:
            continue
        out.append(line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1].rstrip() + "…")
        if len(out) == LINES_OFFERED:
            break
    return out


def _read_question(lines: list[str]) -> dict[str, Any]:
    """Which one line of the page the model's answer rests on (L1 the first of `page_lines`), or NO_LINE."""
    return {
        "type": "choice",
        "instructions": (
            "Pick the one line of `attachment.text` your answer on whether the `attachment` meets "
            "`requirement.rubric` rests on most. When it does not meet the rubric, or you can't tell, pick the line "
            "where the part of the rubric least met falls short, or should be and isn't clear; when it meets it, the "
            f"line that shows that best. Each option quotes one line of the attachment. Pick `{NO_LINE}` when no line "
            "bears on it."
        ),
        "criteria": {
            **{f"L{n}": line for n, line in enumerate(lines, start=1)},
            NO_LINE: "No line of the attachment bears on it.",
        },
    }


def _seen(pick: object, text: object) -> str:
    """The page line the model picked, quoted, or that it found none bearing on it; empty with no valid pick."""
    if pick == NO_LINE:
        return "Read: no line of the page bears on it."
    lines = page_lines(text)
    if isinstance(pick, str) and re.fullmatch(r"L[1-9][0-9]*", pick) and int(pick[1:]) <= len(lines):
        return f"Read: {json.dumps(lines[int(pick[1:]) - 1], ensure_ascii=False)}"
    return ""


def excerpt(text: str | None) -> tuple[str | None, bool]:
    """The first TEXT_CHARS characters of an attachment's text, and whether that cut any. None (no text) stays None."""
    if text is None:
        return None, False
    return text[:TEXT_CHARS], len(text) > TEXT_CHARS


def _reads_text(mime: str) -> bool:
    """Whether Tico reads text from this type: a text, a table or an HTML page (a Tico page). Other bytes are not loaded."""
    return mime in file_library.TEXT_TYPES or mime in file_library.TABLE_TYPES or mime == "text/html"


def pr_work(link: dict[str, Any] | None) -> dict[str, Any]:
    """The work's repo, PR and author from the PR link it is judged against, as task_repo, task_pr and task_author. The
    author is the GitHub login that opened the PR (`detail.author_login`), or None when Tico does not know it; never the
    task's owner, who may be its reviewer."""
    link = link or {}
    raw: object = link.get("detail")
    detail: object = raw
    if isinstance(raw, (str, bytes)):
        try:
            detail = json.loads(raw)
        except ValueError:
            detail = None
    found = cast("dict[str, Any]", detail).get("author_login") if isinstance(detail, dict) else None
    author = str(found or "").strip()
    return {"task_repo": link.get("repo"), "task_pr": link.get("number"), "task_author": author or None}


def _state(requirement: dict[str, Any], attachment: dict[str, Any]) -> dict[str, Any]:
    """What the judge is told: the requirement and its rubric, the work as it is now (its version, title, spec cut to
    SPEC_CHARS, repo, PR, author and any `context` such as the commits or release it is judged against), and the
    evidence with its text cut to TEXT_CHARS. `text` is null when Tico holds no text for it."""
    text, cut = excerpt(attachment.get("text"))
    spec = str(attachment.get("task_spec") or "")
    work: dict[str, Any] = {
        "work_version": int(attachment.get("task_work_version") or 0),
        "title": str(attachment.get("task_title") or ""),
        "spec": spec[:SPEC_CHARS],
    }
    if len(spec) > SPEC_CHARS:
        work["spec_truncated"] = True
    for key in ("repo", "pr", "author"):
        value = attachment.get("task_" + key)
        if value not in (None, ""):
            work[key] = value
    if attachment.get("context"):
        work["context"] = attachment["context"]
    return _fit(
        {
            "requirement": {
                "name": requirement.get("name") or "",
                "rubric": requirement.get("rubric") or "",
                "goal": requirement.get("goal") or "",
                **({"older_evidence_ok": True} if attachment.get("older_evidence_ok") else {}),
            },
            "work": work,
            "attachment": {
                "work_version": int(attachment.get("work_version") or 0),
                "source": attachment.get("source") or "",
                "digest": attachment.get("digest") or "",
                "url": attachment.get("url") or "",
                "file_version": attachment.get("file_version") or 0,
                "text": text,
                "truncated": cut or bool(attachment.get("truncated")),
            },
        }
    )


def _fit(state: dict[str, Any]) -> dict[str, Any]:
    """`state`, cut to STATE_CHARS of JSON: text that escapes long in JSON can pass it under TEXT_CHARS. The evidence's
    text is cut first, then the spec, each to the longest start that fits, and flagged."""

    def size() -> int:
        return len(json.dumps(state, default=str))

    for part, key, flag in (("attachment", "text", "truncated"), ("work", "spec", "spec_truncated")):
        whole = state[part].get(key)
        if size() <= STATE_CHARS:
            break
        if not whole:
            continue
        low, high = 0, len(whole)  # the longest start of `whole` that fits: low fits (or is 0), high + 1 does not
        while low < high:
            mid = (low + high + 1) // 2
            state[part][key] = whole[:mid]
            low, high = (mid, high) if size() <= STATE_CHARS else (low, mid - 1)
        state[part][key] = whole[:low]
        state[part][flag] = True
    return state


def _shared() -> dict[str, Any]:
    """The question set (QUESTION_SET), read now: the shipped copy or a company's registry override. Raises JudgeError
    when it has no `met` question with instructions: a caller fails the call (retried), never the attach or the read."""
    found: Any = J.load_set(QUESTION_SET)
    questions: Any = found.get("questions") if isinstance(found, dict) else None
    met: Any = questions.get("met") if isinstance(questions, dict) else None
    if not isinstance(met, dict) or not isinstance(cast("dict[str, Any]", met).get("instructions"), str):
        raise JudgeError("invalid", f"the {QUESTION_SET} question set has no met question")
    return cast("dict[str, Any]", found)


def _questions(lines: list[str] | None = None, shared: dict[str, Any] | None = None) -> dict[str, Any]:
    """The question set's questions, and on a page with text also which line the answer rests on (READ)."""
    asked: dict[str, Any] = (shared if shared is not None else _shared())["questions"]
    return {**asked, **({READ: _read_question(lines)} if lines else {})}


def _asked(rubric: object, text: object = None, shared: dict[str, Any] | None = None) -> dict[str, Any]:
    """The questions any requirement is asked about a page with this text. `rubric` is in the state, not the questions."""
    return _questions(page_lines(text), shared)


_ANY_LINE = ["(a line of the page)"]  # `fingerprint`'s stand-in for the page's own lines, already in the verdict's key
UNREADABLE = "unreadable"  # `fingerprint` of a question set that cannot be read
MOVED = "The decision model's questions changed after this verdict was owed"


def _moved(base: dict[str, Any], requirement: dict[str, Any], shared: dict[str, Any] | None) -> dict[str, Any] | None:
    """A result that records nothing when the requirement was owed under another `fingerprint` than this call would ask
    (`requirement["fingerprint"]`; `shared` None is UNREADABLE); None when it matches or none was given. So a verdict is
    never stored under questions it was not asked."""
    owed = requirement.get("fingerprint")
    now = UNREADABLE if shared is None else fingerprint(requirement.get("rubric"), shared)
    if owed is None or now == owed:
        return None
    return {**base, "verdict": None, "p": None, "moved": True, "reason": MOVED}


def fingerprint(rubric: object, shared: dict[str, Any] | None = None) -> str:
    """A digest of how a page is judged under a requirement: the questions asked, the question set they come from and
    the bar. page_verdicts keys each verdict with it (with the rubric's own hash), so a change to any of these is another
    verdict. A question set that cannot be read is its own digest: every call fails too, and is retried."""
    try:
        shared = shared if shared is not None else _shared()
        asked = _questions(_ANY_LINE, shared)
    except (JudgeError, OSError, ValueError):
        return UNREADABLE
    held = {
        "set": {k: v for k, v in shared.items() if k != "questions"},
        "questions": asked,
        "scoring": {"bar": [MET_AT, NOT_MET_AT]},
    }
    return hashlib.sha256(json.dumps(held, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _default_engine() -> "Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]] | None":
    """ENGINE when a test or harness set it, else the production engine on the installed store, else None."""
    if ENGINE is not None:
        return ENGINE
    return live_engine(_installed_store) if _installed_store is not None else None


def raw_engine(store: "Store") -> "Callable[[dict[str, Any], dict[str, Any], str], dict[str, Any]]":
    """The decision model through judge.server_engine, answering the decision as it comes (`answers` by question id)."""

    db: Any = store

    def ask(state: dict[str, Any], questions: dict[str, Any], label: str) -> dict[str, Any]:
        with db.read() as c:
            asks = judge.server_engine(store, c, judge.primary_engine(store.settings, store))
        if asks is None:
            raise JudgeError("unconfigured", "no decision model is configured on this server")
        return cast("dict[str, Any]", asks(state, questions, label))

    return ask


def _read(result: dict[str, Any], qid: str | list[str], model: str, cost: object = None) -> dict[str, Any]:
    """The engine's answer as judge_once's engines give it: {p, read?, reason, provider, model, cost_usd, latency_ms}.
    Raises JudgeError("shape") when an asked question has no probability."""
    answers: Any = result.get("answers")
    found: dict[str, Any] = cast("dict[str, Any]", answers) if isinstance(answers, dict) else {}
    asked = [one for one in ([qid] if isinstance(qid, str) else qid) if one != READ]
    got = [
        _probability((found.get(one) or {}).get("noul") if isinstance(found.get(one), dict) else None) for one in asked
    ]
    if not got or any(p is None for p in got):
        raise JudgeError("shape", "the decision model's answer has no probability")
    pick: Any = (found.get(READ) or {}).get("choice") if isinstance(found.get(READ), dict) else None
    return {
        "p": min(cast("list[float]", got)),
        **({"read": pick} if isinstance(pick, str) and pick else {}),
        "reason": "",
        "provider": result.get("provider") or "",
        "model": result.get("model") or MODELS[model],
        "cost_usd": (result.get("cost_usd") if cost is None else cost) or 0.0,
        "latency_ms": result.get("ms") or 0,
    }


def live_engine(store: "Store") -> "Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]]":
    """The decision engine the server asks through judge.server_engine."""

    ask = raw_engine(store)

    def engine(model: str, state: dict[str, Any], questions: dict[str, Any], label: str) -> dict[str, Any]:
        return _read(ask(state, questions, label), list(questions), model)

    return engine


def _base(requirement: dict[str, Any], attachment: dict[str, Any], chosen: str) -> dict[str, Any]:
    return {
        "requirement_id": requirement.get("id") or requirement.get("stage_requirement_id") or "",
        "attachment_id": attachment.get("id") or "",
        "model": chosen,
        "provider": "",
        "cost_usd": 0.0,
        "latency_ms": 0,
        "reason": "",
    }


def judge_once(
    c: sqlite3.Connection,
    requirement: dict[str, Any],
    attachment: dict[str, Any],
    *,
    settings: "Settings | None" = None,
    engine: "Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]] | None" = None,
) -> dict[str, Any]:
    """Judge one attachment against one requirement's rubric with one model.

    Returns {"verdict": "met" | "not_met" | "unsure" | "failed", "p", "model", "cost_usd", "latency_ms", "provider",
    "reason", "requirement_id", "attachment_id", "failed_parts"}; the reason is never empty. An attachment with no id is
    not met with p 0 and no model is asked. A failed call, an unreadable answer, or a call over the team's Decide cap
    (checked when `settings` is given) is `failed`, p None, never a pass. `c` is a read; no write is held."""
    base = _base(requirement, attachment, judge_model_of(c, requirement.get("pipeline_id")))
    if not attachment.get("id"):
        return _ask(base, requirement, attachment, None)
    if settings is not None and judge.over_spend_cap(c, settings) is not None:
        return _capped(base)
    return _ask(base, requirement, attachment, engine or _default_engine())


CAPPED = "Decide has reached the team's monthly spend cap"


def _capped(base: dict[str, Any]) -> dict[str, Any]:
    """A call not made because the month's decision spend is at the cap, marked `spend_cap` (the stage preview's 429)."""
    return {**_failed(base, CAPPED), "spend_cap": True}


def _failed(base: dict[str, Any], why: str) -> dict[str, Any]:
    """The call itself failed: never a verdict and never a pass, retried by page_verdicts."""
    return {**base, "verdict": "failed", "p": None, "reason": why or "The judge call failed", "failed": True}


def judge_outside(
    store: Any,
    requirement: dict[str, Any],
    attachment: dict[str, Any],
    *,
    engine: "Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]] | None" = None,
) -> dict[str, Any]:
    """`judge_once` with no snapshot held during the model call: the model and the cap are read in a short read."""
    with store.read() as c:
        chosen = judge_model_of(c, requirement.get("pipeline_id"))
        capped = judge.over_spend_cap(c, store.settings) is not None
    base = _base(requirement, attachment, chosen)
    if capped and attachment.get("id"):
        return _capped(base)
    return _ask(base, requirement, attachment, engine or _default_engine())


def _ask(
    base: dict[str, Any],
    requirement: dict[str, Any],
    attachment: dict[str, Any],
    engine: "Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]] | None",
) -> dict[str, Any]:
    """The model call and its answer, with no connection held."""
    if not attachment.get("id"):
        return {**base, "verdict": "not_met", "p": 0.0, "reason": NO_EVIDENCE}
    if engine is None:
        return _failed(base, "No judge is configured on this server")
    try:
        shared = _shared()
    except (JudgeError, OSError, ValueError) as exc:
        return _moved(base, requirement, None) or _call_failed(base, exc)
    moved = _moved(base, requirement, shared)
    if moved is not None:
        return moved
    state = _state(requirement, attachment)
    try:
        result = engine(base["model"], state, _asked(None, state["attachment"].get("text"), shared), QUESTION_SET)
    except Exception as exc:  # noqa: BLE001 - any error in the call is a judge failure, retried, never a verdict
        return _call_failed(base, exc)
    return _finish(base, requirement, attachment, state, result)


def _call_failed(base: dict[str, Any], exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, JudgeError):
        failed: Any = exc
        return _failed(base, judge.FAILED.get(J.error_code(exc), failed.detail))
    LOG.warning("The judge call failed: %s", type(exc).__name__)
    return _failed(base, "The judge call failed")


def _finish(
    base: dict[str, Any],
    requirement: dict[str, Any],
    attachment: dict[str, Any],
    state: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    """The verdict from the engine's answer about one pair, `state` being what the call was shown."""
    p = _probability(result.get("p"))
    if p is None:
        return _failed(base, "The judge's answer could not be read")
    verdict = verdict_of(p)
    said = _words(result.get("reason"))
    reason = said or reason_for(verdict, str(requirement.get("name") or ""))
    if verdict != "met" and not said:
        seen = _seen(result.get("read"), state["attachment"].get("text"))
        reason = f"{reason} {seen}" if seen else reason
    reason = reason[:REASON_BYTES]
    if _cannot_see(attachment, state):
        # Enforced here, not only in the prompt: a model that says met on text it was not all shown is still unsure.
        verdict, p, reason = "unsure", 0.5, _cannot_see_why(attachment, state)
    elif verdict == "met" and state["work"].get("spec_truncated"):
        # The rubric may need the whole spec, and the judge saw only its start: its met is not trusted.
        verdict, p, reason = "unsure", 0.5, SPEC_CUT
    return {
        **base,
        "verdict": verdict,
        "p": p,
        "model": str(result.get("model") or base["model"]),
        "provider": str(result.get("provider") or ""),
        "cost_usd": float(result.get("cost_usd") or 0.0),
        "latency_ms": int(result.get("latency_ms") or 0),
        "reason": reason,
        "failed_parts": failed_parts(verdict),
    }


WHOLE = "whole"  # the one part a rubric fails as (`failed_parts`)


def failed_parts(verdict: str) -> list[str]:
    """[WHOLE] for a verdict that is not met, [] on met. task_verdicts keys one wake per visit and set of them."""
    return [] if verdict == "met" else [WHOLE]


NAME = "requirement{}"
ONE_OF = (
    "Here `requirement` means `requirements.{name}`: this question is about that one requirement alone, and the other "
    "requirements are not part of it."
)


def _page_item(
    states: "list[dict[str, Any]]", shared: dict[str, Any] | None = None
) -> "tuple[dict[str, Any], dict[str, Any], list[str]] | None":
    """One call about one page and several requirements: (state, questions, each requirement's question id), or None
    when it does not fit one call."""
    met = _questions(shared=shared)["met"]
    held: dict[str, Any] = {}
    questions: dict[str, Any] = {}
    qids: list[str] = []
    for n, one in enumerate(states, start=1):
        name = NAME.format(n)
        held[name] = one["requirement"]
        questions[f"met{n}"] = {**met, "instructions": ONE_OF.format(name=name) + " " + str(met["instructions"])}
        qids.append(f"met{n}")
    state = {"requirements": held, "work": states[0]["work"], "attachment": states[0]["attachment"]}
    return (state, questions, qids) if J.fits(state, questions) else None


def judge_many(store: Any, pairs: "list[tuple[dict[str, Any], dict[str, Any]]]") -> list[dict[str, Any]]:
    """`judge_outside` for each (requirement, attachment) pair, in order, in as few calls as fit (GROUP, SAME_PAGE).
    Each pair's result is read from its own answer only; a failed call fails each pair in it (retried by page_verdicts).
    With ENGINE set (a test or harness) each pair is asked on its own."""
    if ENGINE is not None or (ASK is None and _installed_store is None):
        return [judge_outside(store, requirement, attachment) for requirement, attachment in pairs]
    ask = ASK or raw_engine(_installed_store if _installed_store is not None else store)
    with store.read() as c:
        capped = judge.over_spend_cap(c, store.settings) is not None
        bases = [_base(r, a, judge_model_of(c, r.get("pipeline_id"))) for r, a in pairs]
    out: list[dict[str, Any] | None] = [None] * len(pairs)
    # The question set is read once for the batch, so each pair is checked against the key it was owed under (`_moved`)
    # and asked from this same read.
    shared: dict[str, Any] | None = None
    unreadable: BaseException | None = None
    try:
        shared = _shared()
    except (JudgeError, OSError, ValueError) as exc:
        unreadable = exc
    states: dict[int, dict[str, Any]] = {}
    pages: dict[str, list[int]] = {}
    for n, (requirement, attachment) in enumerate(pairs):
        if not attachment.get("id"):
            out[n] = _ask(bases[n], requirement, attachment, None)
        elif capped:
            out[n] = _capped(bases[n])
        elif (moved := _moved(bases[n], requirement, shared)) is not None:
            out[n] = moved
        elif shared is None:
            out[n] = _call_failed(bases[n], unreadable or JudgeError("invalid", "no question set"))
        else:
            states[n] = _state(requirement, attachment)
            seen = json.dumps([states[n]["work"], states[n]["attachment"]], sort_keys=True, default=str)
            pages.setdefault(seen, []).append(n)
    items: list[DG.Item] = []
    holds: list[list[tuple[int, str | list[str]]]] = []  # for each item, each pair's place and question ids
    for members in pages.values():
        merged = _page_item([states[n] for n in members], shared) if SAME_PAGE and len(members) > 1 else None
        if merged is not None:
            items.append((merged[0], merged[1]))
            holds.append([(n, qid) for n, qid in zip(members, merged[2], strict=True)])
            continue
        for n in members:
            asked = _asked(None, states[n]["attachment"].get("text"), shared)
            items.append((states[n], asked))
            holds.append([(n, list(asked))])
    for k, run in enumerate(DG.packs(items, GROUP)):
        if k:  # the cap is read again before every call after the first
            with store.read() as c:
                capped = judge.over_spend_cap(c, store.settings) is not None
        if capped:
            for i in run:
                for n, _qid in holds[i]:
                    out[n] = _capped(bases[n])
            continue
        replies = DG.ask_run(ask, [items[i] for i in run], QUESTION_SET, None, run)
        for i, reply in zip(run, replies, strict=True):
            share = round(float(reply.get("cost_usd") or 0) / len(holds[i]), 6) if isinstance(reply, dict) else None
            for n, qid in holds[i]:
                requirement, attachment = pairs[n]
                if not isinstance(reply, dict):
                    out[n] = _call_failed(bases[n], reply)
                    continue
                try:
                    result = _read(reply, qid, bases[n]["model"], share)
                except JudgeError as exc:
                    out[n] = _call_failed(bases[n], exc)
                    continue
                out[n] = _finish(bases[n], requirement, attachment, states[n], result)
    return [r if r is not None else _failed(bases[n], "The judge call failed") for n, r in enumerate(out)]


def _cannot_see_why(attachment: dict[str, Any], state: dict[str, Any]) -> str:
    """Too long (with the most it may be, in thousands of characters), or no text Tico can read."""
    evidence = state["attachment"]
    if evidence["text"] is None:
        return CANNOT_SEE
    what = "page" if str(attachment.get("source") or "").startswith("page:") else "evidence"
    return TOO_LONG.format(what=what, chars=max(1000, len(evidence["text"]) // 1000 * 1000))


def _cannot_see(attachment: dict[str, Any], state: dict[str, Any]) -> bool:
    """Whether the judge was not shown all of the evidence (no text, or text cut): such evidence never passes on the
    model's word. An attachment with no id is no evidence row, not unreadable evidence."""
    if not attachment.get("id"):
        return False
    evidence = state["attachment"]
    return evidence["text"] is None or bool(evidence["truncated"])


def read_prefix(blobs: Any, digest: str) -> bytes:
    """The first READ_MAX + 1 bytes of a blob, by a range read; the extra byte says the bytes go on."""
    return b"".join(blobs.open_range(digest, 0, files.READ_MAX))


def text_of_bytes(mime: str, data: bytes, size: int) -> tuple[str | None, bool]:
    """The text the judge is sent for evidence of this type, from its bytes, and whether the bytes were cut. (None,
    False) for a type Tico reads no text from. The server's read and the eval adapter both use this."""
    if not _reads_text(mime):
        return None, False
    cut = size > files.READ_MAX or len(data) > files.READ_MAX
    return files.extract(mime, data[: files.READ_MAX], full=True), cut


def _intact(data: bytes, digest: str, size: int) -> bool:
    """Whether a range read gave the blob's bytes: whole with its digest within the cap, else exactly READ_MAX + 1."""
    if size > files.READ_MAX:
        return len(data) == files.READ_MAX + 1
    if len(data) != size:
        return False
    return hashlib.sha256(data).hexdigest() == digest


def text_of(c: sqlite3.Connection, job: dict[str, Any]) -> tuple[str | None, bool]:
    """The text Tico holds for a piece of evidence, read up to file_library.READ_MAX bytes, and whether it was cut.
    (None, False) when Tico holds none or the bytes cannot be read: the judge then answers unreadable."""
    blobs = getattr(c, "blobs", None)
    mime = str(job.get("mime") or "").split(";", 1)[0].strip().lower()
    digest = job.get("blob_digest")
    if blobs is None or not digest or not _reads_text(mime):
        return None, False
    size = int(job.get("blob_size") or 0)
    try:
        data = read_prefix(blobs, digest)
    except Exception as exc:  # noqa: BLE001 - an unreadable file is judged as unreadable; one bad blob never stops the pass
        LOG.warning("An attachment's bytes could not be read for the judge: %s", type(exc).__name__)
        return None, False
    if not _intact(data, str(digest), size):
        LOG.warning("An attachment's bytes came back short or altered for the judge; it is judged as unreadable")
        return None, False
    return text_of_bytes(mime, data, size)


def install(app: "FastAPI", store: "Store", mutate: "Callable[..., Any]", auth: "Auth") -> None:
    """Judges have no routes. The installed store is what judge_once asks the production engine on."""
    global _installed_store
    _installed_store = store
