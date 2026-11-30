# pyright: strict
"""The Tasks page's search and filters, answered on the server (perf I16).

A search or a filter on a pipeline or the archive used to read every page of the view into the browser and match
there (ui/app/task-row.ts `taskFilterMatch`). `GET /api/v2/tasks` now takes the same search and filters with the same
meaning, and answers one bounded keyset page of matches (`after`, hubdb.KEYSET_SQL):

- `search`: every word (a leading # dropped) in the title, the task number or a label, case-insensitively; the first
  50 words, a bound the page's search box never reaches in practice. Text is
  lowered in Python, as the browser lowers it (SQLite's lower() knows only ASCII), over the view's narrow columns.
- `owners`, `stages`, `requesters`, `labels`: one or several values each, comma-separated; any of them.
- `turn`: one or several people or bots whose turn it is, the list row's headline wait (`turn.who`, any approver of a
  page several people approve: waiting_on.heads), as Waiting on
  matches on the page. Worked out with the list's own rule (task_reads.brief), for the open tasks the other filters
  leave.
- `due`: overdue, week (due within 7 days, past due included) or any (has a date). `late`: an open task late in its
  stage (`late` on a list row). Pushed past is the existing `pushed_past=true`.

Each filter either adds a WHERE fragment over the task's own columns, under the reader's visibility, or keeps a set of
ids; a task the reader may not read is never a candidate, so it is in no page and no `next_after`.

`rank=search` is the search palette's read (`ranked`): one page, best match first, snoozed tasks included. A full
reader's task also matches when its request (the task's first message, which holds what a description used to) has
every word as a prefix, through the messages' search index (thread_search.requests_matching) and each message's own read
check. A public-only reader matches the public title and summary alone. The board's search and its keyset order are
unchanged.
"""

import json
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from .store import Problem

DUE = ("overdue", "week", "any")
MAX_VALUES = 200


def _values(raw: str | None, name: str) -> list[str] | None:
    if raw is None:
        return None
    out = [v.strip() for v in str(raw).split(",") if v.strip()]
    if len(out) > MAX_VALUES:
        raise Problem(name, f"{name} takes at most {MAX_VALUES} values", 422)
    return out


def words(search: str | None) -> list[str]:
    """The search's words as the page splits and lowers them: a leading # dropped from each."""
    return [w.lower().removeprefix("#") for w in re.split(r"\s+", str(search or "").lower()) if w]


def text_hit(found: Sequence[str], title: str | None, number: int | None, labels: Sequence[str]) -> bool:
    """Whether every word is in the title, the number or a label (task-row.ts `taskFilterMatch`)."""
    # Two spaces: the page's haystack is `${title} ${body} ${number}`, and list rows carry no body.
    hay = f"{title or ''}  {'' if number is None else number} {' '.join(labels)}".lower()
    return all(w in hay for w in found)


# The palette's tiers, best first, within Open tasks and then within Done and Closed ones (`ranked`).
EXACT_NUMBER, EXACT_TITLE, TITLE_PREFIX, WORDS, REQUEST = range(5)


def _phrase(text: str | None) -> str:
    return " ".join(str(text or "").lower().split())


def tier(found: Sequence[str], phrase: str, title: str | None, number: int | None, labels: Sequence[str]) -> int | None:
    """A full reader's tier for this search from the title, number and labels; None when they miss a word. Each better
    tier is a word match too, so the cheap test goes first."""
    if not found or not text_hit(found, title, number, labels):
        return None
    if len(found) == 1 and number is not None and found[0] == str(number):
        return EXACT_NUMBER
    name = _phrase(title)
    if phrase and name == phrase:
        return EXACT_TITLE
    if phrase and name.startswith(phrase):
        return TITLE_PREFIX
    return WORDS


def public_tier(found: Sequence[str], phrase: str, public_title: str | None, public_summary: str | None) -> int | None:
    """A public-only reader's tier: the public title and summary are all it matches."""
    name = _phrase(public_title)
    if phrase and name == phrase:
        return EXACT_TITLE
    if phrase and name.startswith(phrase):
        return TITLE_PREFIX
    hay = f"{public_title or ''} {public_summary or ''}".lower()
    return WORDS if found and all(w in hay for w in found) else None


def ranked(
    c: sqlite3.Connection,
    m: "Match",
    search: str,
    candidates: Sequence[Sequence[Any]],
    limit: int,
    *,
    public_only: bool,
    requests: Callable[[], Mapping[str, Any]],
    readable: Callable[[Any], bool],
) -> list[str]:
    """The palette's page of `candidates` ([(id, title, number, status)] in the list's order, the rows the reader's
    visibility and the other filters leave): up to `limit` ids, Open tasks (snoozed ones too) before Done and Closed,
    within each by tier (exact #number, exact title, title prefix, word match, request only), then the list's order.
    Ranked before the page is cut, so the best match is never on a page not read.

    `requests()` (thread_search.requests_matching) narrows to the tasks whose request matches, read only when the open
    tasks' title, number and label hits leave room on the page; a request-only task counts only once
    `readable(message)` admits its message, decided as the page fills. A public-only reader's match never
    reads the private title, labels or request, so a hit or a miss says nothing about them."""
    found, phrase = m.words, _phrase(search)
    ids = [str(row[0]) for row in candidates]
    status = {str(row[0]): row[3] for row in candidates}
    tiers: dict[str, int | None] = {}
    found_requests: Mapping[str, Any] = {}
    if public_only:
        for part in _chunks(ids):
            for tid, public_title, public_summary in c.execute(
                "SELECT id, public_title, public_summary FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(part),),
            ):
                tiers[str(tid)] = public_tier(found, phrase, public_title, public_summary)
    else:
        labels = _labels_with(c, found)
        for row in candidates:
            tiers[str(row[0])] = tier(found, phrase, row[1], row[2], labels.get(str(row[0]), []))
        if sum(1 for tid, t in tiers.items() if t is not None and status[tid] == "open") < limit:
            found_requests = requests()
            for tid in ids:
                if tiers[tid] is None and tid in found_requests:
                    tiers[tid] = REQUEST
    place = {tid: i for i, tid in enumerate(ids)}
    best: list[tuple[bool, int, int, str]] = sorted(
        (status[tid] != "open", t, place[tid], tid) for tid in ids if (t := tiers.get(tid)) is not None
    )
    out: list[str] = []
    for _, t, _, tid in best:
        if len(out) == limit:
            break
        if t == REQUEST and not readable(found_requests[tid]):
            continue
        out.append(tid)
    return out


def _labels_with(c: sqlite3.Connection, found: Sequence[str]) -> dict[str, list[str]]:
    """Each task's label keys that hold a search word: a word match uses no other label, so no other is read."""
    tag_ids = [str(i) for i, key in c.execute("SELECT id, key FROM tags") if any(w in str(key).lower() for w in found)]
    out: dict[str, list[str]] = {}
    for part in _chunks(tag_ids):
        for tid, key in c.execute(
            "SELECT task_tags.task_id, tags.key FROM task_tags JOIN tags ON tags.id=task_tags.tag_id "
            "WHERE task_tags.tag_id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            out.setdefault(str(tid), []).append(str(key))
    return out


@dataclass
class Match:
    sql: list[tuple[str, list[Any]]] = field(default_factory=lambda: [])  # (fragment, args) over the task's columns
    words: list[str] = field(default_factory=lambda: [])
    turn: list[str] | None = None

    def __bool__(self) -> bool:
        return bool(self.sql or self.words or self.turn is not None)


def parse(
    now: str,
    search: str = "",
    owners: str | None = None,
    stages: str | None = None,
    requesters: str | None = None,
    labels: str | None = None,
    turn: str | None = None,
    due: str | None = None,
    late: bool | None = None,
    hidden: Collection[str] = (),
) -> Match:
    """The page's filters as a Match; empty (falsy) when none is set. `hidden` are the people this reader may not
    see (teammate_access.Known): the page shows their ids as blank, so a filter on one matches nothing there."""
    m = Match(words=words(search)[:50])
    for name, raw, column in (("owners", owners, "owner_id"), ("requesters", requesters, "requester_id")):
        values = _values(raw, name)
        if values is not None:
            values = [v for v in values if v not in hidden]
            m.sql.append((f"{column} IN (SELECT value FROM json_each(?))", [json.dumps(values)]))
    values = _values(stages, "stages")
    if values is not None:
        m.sql.append(("stage_id IN (SELECT value FROM json_each(?))", [json.dumps(values)]))
    values = _values(labels, "labels")
    if values is not None:
        m.sql.append(
            (
                "EXISTS (SELECT 1 FROM task_tags JOIN tags ON tags.id=task_tags.tag_id WHERE task_tags.task_id=tasks.id "
                "AND tags.key IN (SELECT value FROM json_each(?)))",
                [json.dumps(values)],
            )
        )
    if turn is not None:
        m.turn = [v for v in _values(turn, "turn") or [] if v not in hidden]
        m.sql.append(("status='open'", []))
    if due is not None:
        if due not in DUE:
            raise Problem("due", "due is overdue, week or any", 422)
        # A date the browser can read: julianday reads the ISO forms tasks keep, with Z or an offset, as one instant.
        m.sql.append(("julianday(due_at) IS NOT NULL", []))
        if due == "overdue":
            m.sql.append(("julianday(due_at) < julianday(?)", [now]))
        elif due == "week":
            m.sql.append(("julianday(due_at) <= julianday(?) + 7", [now]))
    if late:
        # A stall rule caught it on this visit, and nothing changed since (stage_rule_timers.caught).
        from . import stage_rule_timers

        m.sql.append((f"status='open' AND {stage_rule_timers.CAUGHT_SQL % 'tasks'}", []))
    return m


def kept(c: sqlite3.Connection, m: Match, candidates: Sequence[Sequence[Any]], visible_sql: str) -> list[str]:
    """Of `candidates` ([(id, title, number, status)], the rows the SQL filters leave), the ids the search and Waiting on
    keep."""
    ids: list[str] = [str(row[0]) for row in candidates]
    if m.words:
        labels: dict[str, list[str]] = {tid: [] for tid in ids}
        for part in _chunks(ids):
            for tid, key in c.execute(
                "SELECT task_tags.task_id, tags.key FROM task_tags JOIN tags ON tags.id=task_tags.tag_id "
                "WHERE task_tags.task_id IN (SELECT value FROM json_each(?))",
                (json.dumps(part),),
            ):
                labels[str(tid)].append(str(key))
        ids = [str(tid) for tid, title, number, *_ in candidates if text_hit(m.words, title, number, labels[str(tid)])]
    if m.turn is not None:
        wanted: set[str] = set(m.turn)
        out: list[str] = []
        from . import waiting_on as W
        from .store import H

        for part in _chunks(ids):
            # Each person a page several people approve is asked of has its turn alike (waiting_on.heads); a sub-task
            # or blocker the reader may not open is said without its id, as on the board (waiting_on.unnamed).
            waits = cast(dict[str, list[Any]], H.task_waits(c, part))
            found = {tid: W.heads(waits.get(tid) or []) for tid in part}
            named = sorted({w.about for ws in found.values() for w in ws if w.about})
            shown = {
                str(r[0])
                for r in c.execute(
                    f"SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND ({visible_sql})",
                    (json.dumps(named),),
                )
            }
            out += [tid for tid in part if any(W.unnamed(w, shown.__contains__).who in wanted for w in found[tid])]
        ids = out
    return ids


def _chunks(ids: list[str], size: int = 500) -> Iterator[list[str]]:
    for start in range(0, len(ids), size):
        yield ids[start : start + size]
