"""The Inbox's fixed cleanup rules: what leaves a person's Inbox by itself, with no model asked.

- An agent-raised thread (`_bot`: bots alone raised it, backend/inbox_threads.py `_raisers`) with no new message in its
  open subtree for AGENT_QUIET_DAYS is marked Done at its current version, the same reversible mark the person's Done
  and inbox.auto_clear write: its next message is a new version, so it comes back.
- Mail from the person's own address (their account email, a personal mailbox of theirs, the Gmail account they
  connected) or from a mailbox the company runs and connected (a shared or agent inbox) goes to Hidden, and Decide is
  not asked about it (inbox_rank `own_sender`, backend/modules/channels/mail/inbox_mail.py `own_senders`). A teammate
  writing from their own work address stays: the records decide, never the domain.
- Mail with no new message for inbox_rank.MAIL_QUIET_DAYS goes to Hidden (inbox_rank.quiet_mail).
- A thread whose newest message (in its open subtree) the person wrote goes to Hidden, as sent mail leaves an inbox, and
  Decide is not asked about it (inbox_rank `mine_last`, backend/inbox_threads.py `_mine_last`); the next message from
  anyone else is a new version, and it is back. Never a pinned thread; an @ of the person is no exception, their
  newer message having answered it (or being their own @).
- A thread whose task is Done or closed leaves the Inbox, and so does a root agents alone raised whose newest message
  is about such a task, unless a person has an open @ of the reader made after the task finished
  (backend/inbox_threads.py `items`). The Tasks lane reads open tasks alone (waiting_on.needs).

None of them touches a person's @, a person's DM, or anything pinned, snoozed or passed to others: a root a person
raised is never `_bot`, a pin keeps any item where it is, and a snooze's wake counts as activity (inbox_rank.held, with
AGENT_QUIET_DAYS from the wake), so a snoozed item comes back to the main list when it wakes. Nor do they clear again what the person
brought back (undid) at the same version (inbox_rank.held).
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from . import inbox_marks
from . import inbox_rank as rank_
from .store import H

AGENT_QUIET_DAYS = 10  # an agent-raised thread with no new message this long is marked Done (back on its next message)
RULE_AGENT_QUIET = "agent_quiet"
MARK_MOST = (
    50  # quiet roots marked Done in one read at most; the rest stay out of the list and are marked on later reads
)
LOG = logging.getLogger("tico.inbox_tidy")


def _moment(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        found = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def _held(mark: dict[str, Any] | None, version: str, now: datetime) -> bool:
    """A pin, an undo at this version, or a snooze woken within AGENT_QUIET_DAYS: the quiet window runs from the wake."""
    return rank_.held(rank_.mark_of(mark), version, now, AGENT_QUIET_DAYS)


def quiet_agent_threads(
    c: Any, cards: list[dict[str, Any]], held: dict[str, dict[str, Any]], passed: set[str], now: datetime
) -> dict[str, str]:
    """{item_ref: version} of the Threads cards that bots alone raised and that have had no new message (in the root
    or any open sub-thread) for AGENT_QUIET_DAYS, less any the person passed to others or their mark holds (`_held`)."""
    from . import inbox_threads

    cutoff = now - timedelta(days=AGENT_QUIET_DAYS)
    maybe: list[dict[str, Any]] = []
    for cd in cards:
        ref = str(cd.get("item_ref") or "")
        if cd.get("lane") != "threads" or not cd.get("_bot") or ref in passed:
            continue
        if _held(held.get(ref), str(cd.get("item_version") or ""), now):
            continue
        newest = _moment(cd.get("created_at"))
        if newest is not None and newest < cutoff:
            maybe.append(cd)
    if not maybe:
        return {}
    latest = inbox_threads._activity_times(c, [str(cd["thread_id"]) for cd in maybe])  # pyright: ignore[reportPrivateUsage]
    out: dict[str, str] = {}
    for cd in maybe:
        newest = _moment(latest.get(str(cd["thread_id"])) or cd.get("created_at"))
        if newest is not None and newest < cutoff:
            out[str(cd["item_ref"])] = str(cd.get("item_version") or "")
    return out


def mark_quiet(store: Any, auth: Any, who: Any, person: str, quiet: dict[str, str]) -> list[str]:
    """Mark Done each of `quiet` ({item_ref: version}, quiet_agent_threads) still at the version read, as the person's
    own Done is written, with an `inbox.auto_cleared` event naming the rule. Skips a root that moved on, that the person
    may no longer read, or that they passed or their mark holds since; MARK_MOST at most a read. The refs marked."""
    if not quiet or store.settings.demo or store.settings.rehearsal:
        return []
    try:
        return _mark_quiet(store, auth, who, person, quiet)
    except Exception:  # a read of the Inbox never fails on its cleanup: the next read tries again
        LOG.exception("inbox tidy: marking quiet agent threads Done failed")
        return []


def _mark_quiet(store: Any, auth: Any, who: Any, person: str, quiet: dict[str, str]) -> list[str]:
    from . import inbox_threads

    done: list[str] = []
    now = datetime.now(timezone.utc)
    with store.transaction() as c:
        marks = inbox_marks.marks(c, person)
        pending = {ref: seen for ref, seen in sorted(quiet.items())[:MARK_MOST] if not _held(marks.get(ref), seen, now)}
        if not pending:
            return []
        passed = c.execute(
            "SELECT item_ref FROM inbox_item_threads WHERE owner_actor=? "
            "AND item_ref IN (SELECT value FROM json_each(?)) AND passed_at IS NOT NULL",
            (person, json.dumps(list(pending))),
        )
        for row in passed:
            pending.pop(row[0], None)
        versions = inbox_threads.readable_versions(c, auth, who, [ref.partition(":")[2] for ref in pending])
        for ref, seen in pending.items():
            version = versions.get(ref.partition(":")[2])
            if version is None or version != seen:
                continue
            inbox_marks._write(c, person, ref, person, state="done", version=version)  # pyright: ignore[reportPrivateUsage]
            H.event(
                c,
                person,
                "inbox.auto_cleared",
                ref,
                {"lane": "threads", "version": version, "rule": RULE_AGENT_QUIET, "days": AGENT_QUIET_DAYS},
            )
            done.append(ref)
    return done
