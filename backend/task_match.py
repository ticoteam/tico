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
- `due`: overdue, week (due within 7 days, past due included) or any (has a date). Pushed past is the existing
  `pushed_past=true`.

Each filter either adds a WHERE fragment over the task's own columns, under the reader's visibility, or keeps a set of
ids; a task the reader may not read is never a candidate, so it is in no page and no `next_after`.

`rank=search` is the search palette's read (`ranked`): one page, best match first, snoozed tasks included. A full
reader's task also matches when its request (the task's first message, which holds what a description used to) has
every word as a prefix, through the messages' search index (thread_search.Requests) and each message's own read check.
Every reader auth.task_sql admits (the owner, a person or a bot) reads a task's title, so there is no public-text-only
match. The board's search and its keyset order are unchanged.
"""

import heapq
import json
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from . import read_cache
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


# The palette's tiers, best first, within Open tasks and then within Done and Closed ones (`ranked`); a match in the
# request alone comes last in its group.
EXACT_NUMBER, EXACT_TITLE, TITLE_PREFIX, WORDS = range(4)


def _phrase(text: str | None) -> str:
    return " ".join(str(text or "").lower().split())


def tier(found: Sequence[str], phrase: str, title: str | None, number: int | None, labels: Sequence[str]) -> int | None:
    """A task's tier for this search from the title, number and labels; None when they miss a word. Each better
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


class Requests(Protocol):
    def hit_batches(self, task_ids: list[str]) -> Iterator[list[tuple[str, list[str]]]]: ...


Row = Sequence[Any]  # (id, title, number, status), as hubdb_reads.tasks(keys_only=True) answers it


class Candidates(Protocol):
    """A palette's rows, one group at a time (`done`: Done and Closed, else Open), each in the list's order."""

    def texts(self, done: bool) -> Sequence[Row]:
        """The group's rows that may hold every word in the title, number or labels: at least each one `text_hit`
        keeps (`text_sql`)."""
        ...

    def rest(self, done: bool, taken: Collection[str]) -> Sequence[Row]:
        """The group's rows but `taken` (its title, number and label hits) whose request may match: at least each one
        `requests` finds."""
        ...


def ranked(
    c: sqlite3.Connection,
    m: "Match",
    search: str,
    candidates: Candidates,
    limit: int,
    *,
    requests: Requests,
    readable: Callable[[str], bool],
    prime: Callable[[list[str]], None] | None = None,
) -> list[str]:
    """The palette's page of `candidates` (the rows the reader's visibility and the other filters leave, a group at a
    time, as [(id, title, number, status)] in the list's order): up to `limit` ids, Open
    tasks (snoozed ones too) before Done and Closed, within each by tier (exact #number, exact title, title prefix,
    word match, request only), then the list's order. Ranked before the page is cut, so the best match is never on a
    page not read.

    A group's request-only tasks are asked of `requests` (thread_search.Requests) only while the page has room after its
    title, number and label hits, in the list's order, and taken as the page fills: a task counts once
    `readable(message_id)` admits one of its matching requests, oldest first, so a later unreadable request never
    hides a readable one. `prime(message_ids)`, when given, reads each batch of matching requests together
    (thread_search.Requests.hit_batches) before they are checked one by one."""
    found, phrase = m.words, _phrase(search)
    labels = _labels_with(c, found)
    out: list[str] = []
    for done in (False, True):
        # Done and Closed tasks are not read at all once the open ones fill the page.
        hits: list[tuple[int, int, str]] = []
        for place, row in enumerate(candidates.texts(done)):
            if (row[3] != "open") != done:
                continue
            tid = str(row[0])
            t = tier(found, phrase, row[1], row[2], labels.get(tid, []))
            if t is not None:
                hits.append((t, place, tid))
        out += [tid for _, _, tid in heapq.nsmallest(limit - len(out), hits)]
        if len(out) < limit:
            taken = {tid for _, _, tid in hits}
            rest = [
                str(row[0])
                for row in candidates.rest(done, taken)
                if (row[3] != "open") == done and str(row[0]) not in taken
            ]
            for batch in requests.hit_batches(rest) if rest else ():
                if prime is not None:
                    prime([mid for _, message_ids in batch for mid in message_ids])
                for tid, message_ids in batch:
                    if any(readable(mid) for mid in message_ids):
                        out.append(tid)
                        if len(out) == limit:
                            break
                if len(out) == limit:
                    break
        if len(out) == limit:
            break
    return out


def _tags_with(c: sqlite3.Connection, found: Sequence[str]) -> dict[str, list[str]]:
    """{word: the ids of the labels whose key holds it}, for each search word. The labels are read once a snapshot: a
    palette asks for them for its open group, its done group and its ranking."""
    tags = read_cache.value(
        c,
        ("task_match_tags",),
        lambda: tuple((str(i), str(key).lower()) for i, key in c.execute("SELECT id, key FROM tags")),
        shared=True,
    )
    return {w: [i for i, key in tags if w in key] for w in dict.fromkeys(found) if w}


def text_sql(c: sqlite3.Connection, found: Sequence[str]) -> tuple[str, list[Any]]:
    """A WHERE fragment over the task's columns that keeps every task `text_hit` keeps for `found`, and few others: for
    each word, the title holds it (SQLite lowers ASCII alone, so a title with any other character is kept for Python to
    decide), the number does, or a label that holds it is on the task. A word no label holds asks nothing of labels."""
    parts: list[str] = []
    args: list[Any] = []
    for w, tag_ids in _tags_with(c, found).items():
        labelled = ""
        args += [w, w]
        if tag_ids:
            labelled = (
                " OR tasks.id IN (SELECT task_id FROM task_tags WHERE tag_id IN (SELECT value FROM json_each(?)))"
            )
            args.append(json.dumps(tag_ids))
        parts.append(
            "(instr(lower(tasks.title), ?)>0 OR length(CAST(tasks.title AS BLOB))<>length(tasks.title) "
            f"OR instr(CAST(tasks.number AS TEXT), ?)>0{labelled})"
        )
    return " AND ".join(parts) or "1", args


def _labels_with(c: sqlite3.Connection, found: Sequence[str]) -> dict[str, list[str]]:
    """Each task's label keys that hold a search word: a word match uses no other label, so no other is read."""
    tag_ids = list(dict.fromkeys(i for ids in _tags_with(c, found).values() for i in ids))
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
