"""Duplicates in the Inbox: an item about the same matter as an agent's task or thread already in the main list leaves
it for Hidden, under that card ("Same as <its title>"). Nothing is closed, archived or deleted: Pin brings the item back,
a survivor that leaves the main list brings back what folded into it, and a new version of an item (a new message, a
new mail) is asked about again.

What may fold into what (`plan`):
- a Tasks item never folds: an ask is a decision, and an ask card and its own task thread are already one card
  (inbox._visible);
- a thread a person @mentioned the reader in never folds: they see that @ (`_person_at`; an agent's @ may fold);
- a thread or a mail folds only into a task or a thread in the main list, never into mail: mail is outside text, so two
  outside senders are never compared, and a mail that talks the model round can at most hide itself;
- a thread folds into a task, or into an older thread.

Two steps, cheapest first (`plan`):
1. Same title: the candidate's title (a mail's subject) less a leading "Re:"/"Fwd:", read by hubdb.title_key, is a
   winner's with or without the agent's "Money: "-style label, and holds SAME_WORDS distinctive words or more. Folded
   at once, no model asked. The candidate's own label is kept: "Maria: pay missing" and "Jose: pay missing" are asked.
2. Decide's `covered` set (questions/covered.json), asked of Tico's decision model through clients/judge.py: a candidate
   that shares a distinctive word with a winner (`_words`, less a word in more than COMMON_LEAST titles and
   COMMON_SHARE of the list's) is asked whether it is the same matter as one of the OPTIONS winners sharing most words
   with it, or `new`. It folds when Decide picks a winner at the set's `fold` threshold or more. What it reads of each
   item is what Inbox Rules read (inbox.score_input): never a body. Threads share calls (decide_groups, MOST a call);
   a mail goes alone, so outside text never shares a call.

Answers are kept like inbox_cache's (its Cache, under FOLD_LABEL), keyed by the candidate's version and what is asked,
so a changed item or a changed set of options is asked again. Calls are reserved on the person's own `decide.rank`
scope and the team's monthly cap (inbox_cache.engine_for), at most ASKS_PER_READ new ones a read. A read never waits for
them: each answer that lands tells the person's open Inbox to read again. A count applies kept answers only."""

import logging
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from clients import judge as J
from . import decide_groups as DG
from . import inbox_cache
from .store import H

LOG = logging.getLogger("tico.inbox_folds")

QUESTION_SET = "covered"
FOLD_LABEL = "inbox-fold@1"
OPTIONS = 5  # winners one candidate is asked about at most
ASKS_PER_READ = 40  # new calls one read starts at most; the rest are asked on the reads after
COMMON_SHARE = 0.25  # a word in more than this share of the list's titles says nothing about which item is which,
COMMON_LEAST = 5  # once it is in more titles than this: a matter's own name is often in three or four
MIN_WORD = 4
SAME_WORDS = 2  # distinctive words a title needs to fold on itself alone ("Invoice" is asked)
DESCRIPTION_CHARS = 300
_PREFIX = re.compile(r"^\s*(?:(?:re|fwd?|fw)\s*:\s*)+", re.I)
_LABEL = re.compile(r"^\s*[A-Za-z][A-Za-z &]{0,30}:\s+")  # an agent's "Money: " or "Pass to Chris: " label
_WORD = re.compile(r"[^\W_]+")


@dataclass(frozen=True)
class Fold:
    """Decide's answer about one candidate: the winner it is the same matter as (`into`, "" for none) and how sure."""

    into: str
    p: float


@dataclass(frozen=True)
class Ask:
    """One candidate: its key, the call's state, the option names mapped to winners' refs and, for a same title, the
    answer already known (no call)."""

    item_ref: str
    key: inbox_cache.Key
    state: dict[str, Any]
    options: dict[str, str]  # option name -> winner's item_ref
    descriptions: dict[str, str]
    item_version: str
    known: Fold | None = None


CACHE: "inbox_cache.Cache[Fold]" = inbox_cache.Cache()
# Each item's newest kept answer at its version: applied while a new set of options for it is still being asked, so a
# new task sharing a word does not bring a fold back to main until Decide answers again.
_LAST: "OrderedDict[tuple[str, str], tuple[str, Fold]]" = OrderedDict()
_LAST_LOCK = threading.Lock()


def _keep(person: str, one: "Ask", found: Fold) -> None:
    with _LAST_LOCK:
        _LAST[(person, one.item_ref)] = (one.item_version, found)
        _LAST.move_to_end((person, one.item_ref))
        while len(_LAST) > inbox_cache.SIZE:
            _LAST.popitem(last=False)


def _last(person: str, ref: str, version: str) -> Fold | None:
    with _LAST_LOCK:
        kept = _LAST.get((person, ref))
    return kept[1] if kept is not None and kept[0] == version else None


def clear() -> None:
    CACHE.clear()
    with _LAST_LOCK:
        _LAST.clear()


def _plain(title: Any) -> str:
    return H.title_key(_PREFIX.sub("", str(title or "")))


def _keys(title: Any) -> set[str]:
    """The ways a winner's title reads as the same: as written, and less an agent's label in front ("Money: ")."""
    plain = _PREFIX.sub("", str(title or ""))
    return {k for k in (H.title_key(plain), H.title_key(_LABEL.sub("", plain, count=1))) if k}


def _words(title: Any) -> set[str]:
    return {w for w in _WORD.findall(_plain(title)) if len(w) >= MIN_WORD or (w.isdigit() and len(w) >= 3)}


def _order(cd: dict[str, Any]) -> tuple[int, str, str]:
    """Tasks first, then the oldest: who wins a tie."""
    return (0 if cd["lane"] == "tasks" else 1, str(cd.get("created_at") or ""), str(cd["item_ref"]))


def _person_at(cd: dict[str, Any]) -> bool:
    """A thread a person (not an agent alone) raised with an @ of the reader: they see that @ itself, never a fold."""
    return cd["lane"] == "threads" and bool(cd.get("mention")) and not cd.get("_bot")


def plan(main: list[dict[str, Any]], pinned: set[str]) -> list[tuple[dict[str, Any], list[dict[str, Any]], bool]]:
    """[(candidate, the winners to ask about, whether its title is the first's)] for the visible main list `main`, in
    its order; a pinned item is never a candidate. Same title: the candidate's own title as written (less "Re:") is a
    winner's, with or without its label, and holds at least SAME_WORDS distinctive words; a shorter one is asked."""
    words = {cd["item_ref"]: _words(cd.get("title")) for cd in main}
    seen: dict[str, int] = {}
    for found in words.values():
        for w in found:
            seen[w] = seen.get(w, 0) + 1
    common = {w for w, n in seen.items() if n > max(COMMON_LEAST, COMMON_SHARE * len(main))}
    order = {cd["item_ref"]: _order(cd) for cd in main}
    winners = sorted((cd for cd in main if cd["lane"] in ("tasks", "threads")), key=lambda cd: order[cd["item_ref"]])
    keys = {cd["item_ref"]: _keys(cd.get("title")) for cd in winners}
    out: list[tuple[dict[str, Any], list[dict[str, Any]], bool]] = []
    for cd in main:
        ref, lane = cd["item_ref"], cd["lane"]
        if ref in pinned or lane not in ("threads", "mail") or _person_at(cd):
            continue
        mine = [
            w
            for w in winners
            if w["item_ref"] != ref
            and not (lane == "threads" and w["lane"] == "threads" and order[w["item_ref"]] >= order[ref])
        ]
        distinct = words[ref] - common
        if len(distinct) >= SAME_WORDS:
            title = _plain(cd.get("title"))
            twin = next((w for w in mine if title in keys[w["item_ref"]]), None)
            if twin is not None:
                out.append((cd, [twin], True))
                continue
        shared = [(len(distinct & words[w["item_ref"]]), w) for w in mine]
        shared = sorted(((n, w) for n, w in shared if n), key=lambda nw: (-nw[0], order[nw[1]["item_ref"]]))
        if shared:
            out.append((cd, [w for _n, w in shared[:OPTIONS]], False))
    return out


def _describe(state: dict[str, Any]) -> str:
    keys = ("lane", "from", "from_name", "from_addr", "title", "subject", "text")
    return " · ".join(str(state[k]) for k in keys if state.get(k))[:DESCRIPTION_CHARS]


def ask_of(
    person: str, cd: dict[str, Any], winners: list[dict[str, Any]], same: bool, read: Callable[[dict[str, Any]], Any]
) -> Ask:
    """The Ask for `cd` against `winners`; `read(card)` is what Decide reads of an item (inbox.score_input)."""
    options: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    existing: dict[str, Any] = {}
    for n, w in enumerate(winners, start=1):
        name = f"item{n}"
        found = read(w)
        options[name], existing[name], descriptions[name] = w["item_ref"], found, _describe(found)
    state = {"candidate": read(cd), "existing": existing}
    winners_named = [(w["item_ref"], str(w.get("title") or "")) for w in winners]
    version = str(cd.get("item_version") or "")
    key = (
        person,
        inbox_cache.digest(""),
        FOLD_LABEL,
        cd["item_ref"],
        # What the answer is about: the candidate at its version, and which winners by name. A winner's newest line is
        # sent but not keyed, so a busy thread does not have every candidate naming it asked again on each reply.
        inbox_cache.digest(
            {"candidate": state["candidate"], "version": version, "options": sorted(winners_named), "same": same}
        ),
    )
    known = Fold(winners[0]["item_ref"], 1.0) if same else None
    return Ask(cd["item_ref"], key, state, options, descriptions, version, known)


FOLD_AT = 0.85  # covered.json's `fold`, for a company's own copy of the set that has none


def threshold() -> float:
    return float(J.load_set(QUESTION_SET)["thresholds"].get("fold", FOLD_AT))


def fold_of(reply: Any, options: dict[str, str]) -> Fold | None:
    """The answer from a reply: the winner picked and how sure, Fold("", p) for `new`; None when it cannot be read."""
    if not isinstance(reply, dict):
        return None
    try:
        picked, confidence = J.choice(reply.get("answers") or {}, "covered")
        p = float(confidence)
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(p):
        return None
    return Fold(options.get(str(picked), ""), max(0.0, min(1.0, p)))


Check = Callable[[list[Ask]], set[str]]  # the asks (by item_ref) that may still be sent


def _job(store: Any, engine: Any, person: str, asks: list[Ask], size: int, check: Check | None) -> Callable[[], None]:
    """One queued run of asks, at most `size` to a call (decide_groups). Right before each call, `check` says which may
    still be asked: the others are never sent, and nothing is reserved for them."""

    def run() -> None:
        done: set[int] = set()
        moved = False
        try:
            qset = J.load_set(QUESTION_SET)
            label, at = qset["label"], float(qset["thresholds"].get("fold", FOLD_AT))
            pairs = [
                (one.state, {"covered": J.with_options(qset["questions"]["covered"], one.descriptions)}) for one in asks
            ]
            for places in DG.packs(pairs, size):
                try:
                    ok = {asks[n].item_ref for n in places} if check is None else check([asks[n] for n in places])
                except Exception as exc:  # noqa: BLE001 - a failed look sends nothing, and the flights still end
                    LOG.warning("Inbox fold check failed: %s", type(exc).__name__)
                    ok = set()
                allowed = [n for n in places if asks[n].item_ref in ok]
                for n in places:
                    if asks[n].item_ref not in ok:
                        done.add(n)
                        CACHE.cancel(asks[n].key)
                if not allowed:
                    continue
                calls: list[DG.Call] = []
                replies = DG.ask_run(engine, [pairs[n] for n in allowed], label, calls, allowed)
                with store.transaction() as c:
                    for call in calls:
                        H.event(c, H.TICO_ACTOR, "judge.call", label, DG.audit_row(call, label, about="inbox"))
                for n, reply in zip(allowed, replies, strict=True):
                    done.add(n)
                    found = fold_of(reply, asks[n].options)
                    if CACHE.land(asks[n].key, found) and found is not None:
                        _keep(person, asks[n], found)
                        moved = moved or bool(found.into and found.p >= at)
        finally:
            for n, one in enumerate(asks):
                if n not in done:
                    CACHE.land(one.key, None)
            # The open Inbox reads again only when an answer moved something.
            if moved:
                inbox_cache._tell(store, person)

    return run


def find(store: Any, person: str, asks: list[Ask], engine: Any, *, check: Check | None = None) -> dict[str, Fold]:
    """The answers kept for `asks` (same titles kept at once), asking Decide about at most ASKS_PER_READ of the rest in
    the background: a mail alone in its call (outside text never shares one), threads up to decide_groups.MOST a call."""
    out: dict[str, Fold] = {}
    mail: list[Ask] = []
    internal: list[Ask] = []
    for one in asks:
        found, _flight, mine = CACHE.lookup(
            one.key, one.known is not None or engine is not None, item_version=one.item_version
        )
        if found is None and mine:
            if one.known is not None:
                CACHE.land(one.key, one.known)
                _keep(person, one, one.known)
                found = one.known
            elif len(mail) + len(internal) < ASKS_PER_READ:
                (mail if one.item_ref.startswith("mail:") else internal).append(one)
            else:
                CACHE.cancel(one.key)
        found = found if found is not None else _last(person, one.item_ref, one.item_version)
        if found is not None:
            out[one.item_ref] = found
    # Behind the Inbox Rules' own asks, one job a call's worth: a fold never holds up ranking a new item for long.
    for one in mail:
        inbox_cache._submit(_job(store, engine, person, [one], 1, check), low=True)
    for start in range(0, len(internal), DG.MOST):
        inbox_cache._submit(_job(store, engine, person, internal[start : start + DG.MOST], DG.MOST, check), low=True)
    return out


def forget(person: str, refs: set[str]) -> None:
    """The items no longer asked about (not candidates now): the count stops applying their old answers too."""
    CACHE.forget(person, refs)
    with _LAST_LOCK:
        for ref in refs:
            _LAST.pop((person, ref), None)


def cached(person: str, versions: dict[str, str]) -> dict[str, Fold]:
    """The answers kept for the person's items at these versions, nothing asked (the count): as `find` reads them."""
    out = CACHE.cached_verdicts(person, "", versions, label=FOLD_LABEL)
    for ref, version in versions.items():
        if ref not in out and (last := _last(person, ref, version)) is not None:
            out[ref] = last
    return out


def folds(answers: dict[str, Fold], present: set[str], at: float) -> dict[str, str]:
    """{candidate ref: the card it folds under} for each answer at `at` or more whose candidate and winner are both in
    the main list (`present`); a winner that itself folds hands on to the card it folds under."""
    raw = {
        ref: f.into
        for ref, f in answers.items()
        if ref in present and f.into in present and f.into != ref and f.p >= at
    }
    out: dict[str, str] = {}
    for ref, into in raw.items():
        seen = {ref}
        while into in raw and into not in seen:
            seen.add(into)
            into = raw[into]
        if into not in seen:
            out[ref] = into
    return out
