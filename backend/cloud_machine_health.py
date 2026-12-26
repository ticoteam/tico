# pyright: strict
"""Agent Ops's task when an automatic restart of a cloud machine is refused, or does not get its work going again:
machine upkeep is Agent Ops's, and Agent Ops decides whether to ask a person."""

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, cast

from . import cloud_machines, hubdb

CM: Any = cloud_machines
H: Any = hubdb

log = logging.getLogger(__name__)


def file_card(c: sqlite3.Connection, key: str, tried: str | None, at: float) -> str | None:
    """One open Agent Ops task per machine, by its key (the held-runs review's way, execution._hand_to_maintainer): the
    new task's id, or None when one is still open, or the company has no Agent Ops. `tried` is HQ's refusal of the
    start, why the machine still starts nothing though it came back (`cloud_machines.restart_reason`), or None when it
    started but its runner never checked in."""
    maintainer = cast(str, H.FLEET_MAINTAINER)
    if key == maintainer or not H.bot(c, maintainer):
        log.warning("No Agent Ops to tell that %s's cloud machine restart failed (%s)", key, tried or "no check-in")
        return None
    shared = bool(CM.shared_key(key))
    info = cast(dict[str, Any], H.bot(c, key) or {})
    name = "the team" if shared else str(info.get("slug") or key)
    title = str(H.CLOUD_MACHINE_TITLE.format(bot=name))[:200]
    owner = cast(str, H.bot_actor(maintainer))
    if H.bot_review_tasks(c, key, owner, H.CLOUD_MACHINE_TITLE, name):
        return None
    when = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    machine = CM.base_label(key) if shared else f"{name}'s own cloud machine"
    if tried in (CM.WEDGED_REASON, CM.OFFLINE_REASON):
        again, check = (
            ("its memory or load held every start again", "what uses its memory or CPU")
            if tried == CM.WEDGED_REASON
            else ("its runner had stopped checking in again", "why its runner stops")
        )
        body = (
            f"{machine} was restarted and came back, but at {when} {again}, with work waiting and no turn started since "
            "the restart. Tico will not restart it again until a turn starts there, and will not replace the machine.\n"
            f"Check {check}, move its bots to another computer, or replace the machine.\n\n"
        )
    else:
        outcome = (
            f"HQ refused the start ({tried})" if tried else "it did not come back: its runner has not checked in since"
        )
        body = (
            f"{machine} could not take its work at {when}. Tico stopped it to restart it, and {outcome}. Tico will "
            "not replace the machine.\n"
            "Replace the machine, or check it.\n\n"
        )
    body += str(H.BOT_REVIEW_ID.format(id=key))
    try:
        made = cast(dict[str, Any], H.task_create(c, H.TICO_ACTOR, title, body, owner, lint=False, deduplicate=False))
        return str(made["id"])
    except H.Refused:
        log.warning("Could not file the cloud-machine task for %s", key)
        return None
