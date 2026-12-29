# pyright: strict
"""Who wrote each value a mail setup can set: a bot's access to a mailbox and its own sending rules.

Every write of one is recorded in `mail_value_writes`, in the same transaction, by the function that makes it
(mailbox_access, email_sending.update_policy and mail_setup). When a setup ends, `held` reads from it whether the value
is still the setup's and what it goes back to: neither is guessed from equal values or from the clock.
"""

import json
from typing import Any, cast

from backend.store import H

ACCESS = "access"
APPLIED, ENDED, CHANGED = "applied", "ended", "changed"
# A setup's place among the bot's: its first write. For an ORDER BY on mail_setups.
APPLIED_ORDER = "(SELECT min(w.seq) FROM mail_value_writes w WHERE w.setup_id=mail_setups.id)"


def _where(bot: str, mailbox_id: str, key: str) -> tuple[str, str, str]:
    """Access is one value per mailbox; a sending rule is one per bot, shared by all its mailboxes."""
    return bot, mailbox_id if key == ACCESS else "", key


def record(
    c: Any,
    by: str,
    bot: str,
    key: str,
    found: Any,
    value: Any,
    *,
    mailbox_id: str = "",
    setup: str = "",
    event: str = CHANGED,
) -> None:
    """One write of a value, by `setup` (as it is applied or ends) or by anyone else. Saving the value already there is
    no edit, so only a setup's is recorded then: a setup holds its value although it found the same one."""
    if not setup and found == value:
        return
    c.execute(
        "INSERT INTO mail_value_writes(bot_id, mailbox_id, key, event, setup_id, found, value, written_by, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (*_where(bot, mailbox_id, key), event, setup or None, json.dumps(found), json.dumps(value), by, H.now()),
    )


def held(c: Any, sid: str, bot: str, key: str, now: Any, mailbox_id: str = "") -> tuple[bool, Any]:
    """(held, value): whether active setup `sid` is what holds this value, which is `now`, and the one it goes back to
    when the setup ends: the last that did not come from an ended setup.

    `stack` is the setups that overlap, [id, value, active] in the order they were applied, and `start` the value under
    them. Anyone else's write takes the value from every setup before it, and so does one that was never recorded (the
    next write, or `now`, finds another value). A setup that met no other active one starts afresh. One that ended can
    leave its value behind, as the one under it was looser, so the newest active setup answers for that value too."""
    stack: list[list[Any]] = []
    start: Any = None
    last: Any = None
    rows = c.execute(
        "SELECT event, setup_id, found, value FROM mail_value_writes WHERE bot_id=? AND mailbox_id=? AND key=? "
        "ORDER BY seq",
        _where(bot, mailbox_id, key),
    ).fetchall()
    for event, setup, was, wrote in cast("list[tuple[str, str | None, str, str]]", [tuple(row) for row in rows]):
        found, value = json.loads(was), json.loads(wrote)
        if found != last or not any(active for _, _, active in stack):
            stack, start = [], found
        if event == APPLIED:
            stack.append([setup, value, True])
        elif event == ENDED:
            for entry in stack:
                entry[2] = entry[2] and entry[0] != setup
        else:
            stack, start = [], value
        last = value
    active = [entry for entry in stack if entry[2]]
    if not active or active[-1][0] != sid or now != last:
        return False, None
    return True, active[-2][1] if len(active) > 1 else start
