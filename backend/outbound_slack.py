# pyright: strict
"""Message-backed Slack actions, sent only by the Socket Mode gateway."""

import json
import logging
import re
import socket
from contextlib import ExitStack, contextmanager
from pathlib import Path
from collections.abc import Generator
from typing import TYPE_CHECKING, Any, NoReturn

from . import hubdb as _H
from .store import Problem

if TYPE_CHECKING:
    from .outbound_actions import SafeRejection

H: Any = _H
LOG = logging.getLogger(__name__)

CHANNEL = "slack"
PREFIX = "slack:"
POST_PREFIX = PREFIX + "post:"
TS_RE = r"^[0-9]{6,12}\.[0-9]{1,6}$"
DEFAULTS = {"internal": "on_their_own", "external": "never"}
POLICY_CHOICES = {"internal": ("on_their_own", "never"), "external": ("never",)}
# Slack's errors and its message links live here in Core, where the send reads them; Slack's own code
# (backend/modules/channels/slack/) imports them from here, so a Slack error is one class on both sides.
RATE_LIMIT_DEFAULT = 30  # seconds, when Slack's Retry-After is unreadable


class SlackError(Exception):
    """Slack answered with an error code, which may leave the effect unknown."""

    def __init__(self, method: str, code: str, retry_after: float | None = None):
        super().__init__(f"Slack {method}: {code}")
        self.method, self.code, self.retry_after = method, code, retry_after


class SlackUnreachable(Exception):
    """No conclusive answer: after a post this is uncertain."""


def permalink(team_url: str | None, channel: str, ts: str, thread_ts: str | None = None) -> str:
    """A Slack message's link: in its thread when it is a reply."""
    base = (team_url or "https://slack.com/").rstrip("/")
    link = f"{base}/archives/{channel}/p{str(ts).replace('.', '')}"
    if thread_ts and thread_ts != ts:
        link += f"?thread_ts={thread_ts}&cid={channel}"
    return link


# Treat unrecognized Slack errors as ambiguous. These codes describe a rejected post.
REFUSALS = frozenset(
    {
        "access_denied",
        "account_inactive",
        "cannot_reply_to_message",
        "channel_not_found",
        "invalid_arguments",
        "invalid_auth",
        "invalid_blocks",
        "invalid_blocks_format",
        "is_archived",
        "missing_scope",
        "msg_blocks_too_long",
        "msg_too_long",
        "no_permission",
        "no_text",
        "not_allowed_token_type",
        "not_authed",
        "not_in_channel",
        "restricted_action",
        "restricted_action_non_threadable_channel",
        "restricted_action_read_only_channel",
        "restricted_action_thread_locked",
        "restricted_action_thread_only_channel",
        "token_expired",
        "token_revoked",
    }
)
# Keep the existing Slack status response while the shared queue uses its own state names.
STATES = {"queued": "ready", "attempting": "sending", "done": "sent", "unknown": "uncertain"}
POSTS = """
    SELECT a.id AS message_id, a.destination AS channel,
           CASE WHEN a.actor LIKE 'bot:%' THEN substr(a.actor,5) ELSE '' END AS bot,
           coalesce(json_extract(a.metadata,'$.thread_ts'),'') AS thread_ts,
           json_extract(a.metadata,'$.recipient_actor') AS recipient_actor,
           CASE WHEN json_extract(a.metadata,'$.redacted') THEN ''
                WHEN a.state='done' THEN coalesce(json_extract(a.metadata,'$._tico.sent_text'),'')
                WHEN a.payload<>'' THEN coalesce(json_extract(a.payload,'$.text'),'')
                ELSE '' END AS text,
           a.state, a.attempts, a.next_attempt_at, a.created_at, a.updated_at,
           json_extract(a.receipt,'$.ts') AS slack_ts, nullif(a.last_error,'') AS error
    FROM outbound_actions a WHERE a.channel='slack'
"""


def status(row: Any) -> str:
    state = str(row["state"])
    if state == "queued" and row["error"] == "ratelimited":
        return "rate_limited"
    return STATES.get(state, state)


def _socket_path(db_path: str | Path) -> str:
    path = Path(db_path).resolve()
    return str(path.with_name(path.name + ".slack.sock"))


def ring(db_path: str | Path | None) -> None:
    """Best effort across the API and gateway processes. The gateway's normal tick catches a missed ring."""
    if not db_path or not hasattr(socket, "AF_UNIX"):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as bell:
            bell.setblocking(False)
            bell.sendto(b"1", _socket_path(db_path))
    except OSError:
        pass


@contextmanager
def listener(db_path: str | Path) -> Generator[socket.socket | None]:
    """A gateway already owns the workspace connection. A second listener falls back to its normal tick."""
    if not hasattr(socket, "AF_UNIX"):
        yield None
        return
    import fcntl

    path = _socket_path(db_path)
    with ExitStack() as stack:
        try:
            lock = stack.enter_context(open(path + ".lock", "a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            Path(path).unlink(missing_ok=True)
            bell = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            bell.bind(path)
        except OSError:
            yield None
            return
        try:
            yield bell
        finally:
            Path(path).unlink(missing_ok=True)


def conflict(message_id: str) -> NoReturn:
    LOG.error("Slack outbound action conflicts for message %s", message_id)
    raise Problem("conflict", "This Slack outbound action conflicts with an existing action", 409)


def _post_key(c: Any, message_id: str) -> str:
    base = POST_PREFIX + message_id
    key, suffix = base, 0
    # Before the namespace was reserved, other actions could use these keys.
    while c.execute("SELECT 1 FROM outbound_actions WHERE occurrence_key=?", (key,)).fetchone():
        suffix += 1
        key = f"{base}:{suffix}"
    return key


def _insert(c: Any, row: dict[str, Any]) -> None:
    if not c.execute(
        f"INSERT INTO outbound_actions({','.join(row)}) VALUES({','.join('?' * len(row))}) ON CONFLICT DO NOTHING",
        tuple(row.values()),
    ).rowcount:
        conflict(row["id"])


def queue(
    c: Any,
    message: dict[str, Any],
    bot: str,
    channel: str,
    thread_ts: str,
    text: str,
    *,
    recipient: str | None = None,
    key: str | None = None,
    error: str = "",
    now: str | None = None,
) -> str:
    """Queue the exact message and its Slack destination in the producer's own write."""
    from . import outbound_actions as OA

    conv = H.conversation(c, message["conversation_id"]) if message.get("conversation_id") else None
    mid, at = str(message["id"]), now or H.now()
    row: dict[str, Any] = {
        "id": mid,
        "channel": CHANNEL,
        "audience": "external",  # only the gateway can classify the live destination
        "operation": "post",
        "destination": channel,
        "occurrence_key": key if key is not None else _post_key(c, mid),
        "actor": H.bot_actor(bot) if bot else H.TICO_ACTOR,
        "payload": json.dumps({"text": text, "source_revision": int(message.get("revision") or 0)})
        if text and not error
        else "",
        "metadata": json.dumps({"thread_ts": thread_ts, "recipient_actor": recipient}),
        "state": "canceled" if error else "queued",
        "send_after": at,
        "next_attempt_at": at,
        "created_at": at,
        "updated_at": at,
        "task_id": H.message_task_id(message, conv),
        "last_error": error,
    }
    _insert(c, row)
    if not error:
        db_path = c.execute("PRAGMA database_list").fetchone()[2]
        OA.after_commit(c, lambda: ring(db_path))
    return mid


def withdraw(c: Any, message_id: str, *, redact: bool = True) -> None:
    """Cancel an unsent copy. Deletion also wipes the local snapshot of what Slack already had."""
    from . import outbound_actions as OA

    if redact:
        # Rows from before outbound actions still hold the text Slack was sent.
        c.execute("UPDATE slack_posts SET text='' WHERE message_id=? AND text<>''", (message_id,))
    row = OA.get(c, message_id)
    if not row or row["channel"] != CHANNEL:
        return
    if row["state"] in OA.OPEN or (row["state"] == "attempting" and not row["provider_attempted_at"]):
        OA.settle(c, row, "canceled", error="The message was withdrawn")
    if redact:
        c.execute(
            "UPDATE outbound_actions SET payload='', "
            "metadata=json_set(json_remove(metadata,'$._tico.sent_text'),'$.redacted',1), updated_at=? WHERE id=?",
            (H.now(), message_id),
        )
    elif row["state"] == "attempting" and row["provider_attempted_at"]:
        # Keep the permitted text for a receipt, but a definite rejection must not retry the old edit.
        c.execute(
            "UPDATE outbound_actions SET payload=json_set(json_remove(payload,'$.text'),'$.sent_text',"
            "coalesce(json_extract(payload,'$.sent_text'),json_extract(payload,'$.text'))), updated_at=? "
            "WHERE id=? AND payload<>''",
            (H.now(), message_id),
        )


def dispatch(gateway: Any, row: dict[str, Any]) -> "dict[str, str] | SafeRejection":
    """The provider call that follows the gateway's durable permit."""
    from . import outbound_actions as OA

    try:
        answer = gateway.slack.post_message(row["destination"], row["_slack_thread"] or None, **row["_slack_body"])
    except SlackError as exc:
        if exc.code in ("ratelimited", "rate_limited"):
            return OA.SafeRejection(exc.retry_after or RATE_LIMIT_DEFAULT, "ratelimited")
        if exc.code in REFUSALS:
            raise OA.Refused(exc.code) from None
        raise SlackUnreachable("Slack may have posted the message") from None
    ts = str(answer.get("ts") or "")
    if not re.fullmatch(TS_RE, ts):
        raise SlackUnreachable("Slack returned no valid message timestamp")
    return {"ts": ts}
