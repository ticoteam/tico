# pyright: strict
"""Linear's sender for the outbound gate (backend/outbound_actions.py): the two writes two-way issue sync makes
(backend/issue_sync.py), each one GraphQL `issueUpdate` on one issue.

- `set_title` (payload `{"title"}`): `issueUpdate(id, input: {title})`. A title Linear would have to cut short or put on
  one line is never sent: the engine waits on the pair's owner instead.
- `set_status` (payload `{"status_id", "status_name"}`): `issueUpdate(id, input: {stateId})`.

Its destination is the issue (the identifier the pair is keyed on, or a UUID) and its `connection_id` the Linear
connection, which must still be a record integration bound to its workspace (backend/item_sources/linear.py `bound`).
Only Tico's own sync queues these (`actor` Tico), so the only key is the connection's. A record write to a record
integration is bookkeeping, not a message to people: the channel's own default is On its own, as Jira's is.

The gate calls `dispatch`, which hands the row to the engine's `issue_sync.deliver`: it reads the field back first
(`reconcile_field`, which also checks that the key still acts in the bound workspace) and writes only when the issue
does not already show the value. Answers: Linear's refusal, before or at the write, fails the row (`Refused`); a rate
limit, and anything that goes wrong before the write is sent, is a safe rejection tried again; anything else at the write
(no answer, errors Tico cannot classify, an answer that does not show the value) is unknown, and `reconcile` reads the
field back to settle it. Nothing here logs or returns the key.
"""

import json
from typing import TYPE_CHECKING, Any, cast

from .item_sources import linear as LS
from .store import H as _H
from .store import Problem

if TYPE_CHECKING:
    from .outbound_actions import Settled

H: Any = _H
Row = dict[str, Any]
CHANNEL = LS.SOURCE
OPERATIONS = ("set_title", "set_status")
DEFAULTS = {"external": "on_their_own", "internal": "on_their_own"}
BUSY_S = 5.0
MAX_STATUS = 200
UPDATE = (
    "mutation LinearIssueUpdate($id: String!, $input: IssueUpdateInput!) { "
    "issueUpdate(id: $id, input: $input) { success issue { id identifier title state { id } } } }"
)


def _oa() -> Any:
    from . import outbound_actions

    return outbound_actions


def _payload(operation: str, payload: Any) -> Row:
    got = cast("Row", payload) if isinstance(payload, dict) else {}
    if operation == "set_title":
        title = got.get("title")
        if not isinstance(title, str) or not title or len(title) > LS.MAX_TITLE:
            raise Problem("validation", f"A Linear title is 1 to {LS.MAX_TITLE} characters", 422)
        return {"title": title}
    if operation == "set_status":
        status = got.get("status_id")
        if not isinstance(status, str) or not status.strip() or len(status) > MAX_STATUS:
            raise Problem("validation", 'A Linear status write names its workflow state: {"status_id": "<id>"}', 422)
        return {"status_id": status.strip()}
    raise Problem("validation", f"Linear does {' and '.join(OPERATIONS)}, not {operation!r}", 422)


def prepare(
    c: Any,
    settings: Any,
    actor: str,
    destination: str,
    payload: Any,
    *,
    operation: str,
    connection_id: str,
    task_id: str | None = None,
) -> tuple[str, str]:
    """(external, the issue as given), or a Problem: an unknown operation or payload, an actor other than Tico's own
    sync, a destination that is no issue, or a connection that is no longer a bound record integration. Run at enqueue
    and again before each attempt."""
    _payload(operation, payload)
    if actor != H.TICO_ACTOR:
        raise Problem("forbidden", "Only Tico's two-way issue sync writes to Linear", 403)
    issue = LS.id_of(destination)
    if issue is None:
        raise Problem("validation", "A Linear write's destination is the issue: ENG-12, or its id", 422)
    if not connection_id or not LS.integration(c, connection_id):
        raise Problem(
            "validation",
            "Tico writes to Linear only through a record integration bound to one workspace with a shared read and "
            "write key",
            422,
        )
    return "external", destination


# ----------------------------------------------------------------------------- the writes (Linear's SYNC calls these)


def _last_check(conn: Any, ids: list[str]) -> None:
    """The engine's last permit, just before the write goes (issue_sync `Connection.check`): raises issue_sync.Stale,
    with nothing sent, when the write may no longer go."""
    check = getattr(conn, "check", None)
    if check is not None:
        check(ids)


def _update(conn: Any, id: str, field: str, value: str, given: Row, ids: list[str]) -> Row:
    """One `issueUpdate`: a receipt once Linear's answer shows the value. Refusal, Retry and Busy mean nothing was
    done; anything else raised (no answer, errors Tico cannot classify, an answer that does not show it) is unknown.
    The engine's last check runs first, with `ids`."""
    on = LS.open_on(conn.store, conn.connection_id)  # Refusal: no longer bound
    _last_check(conn, ids)
    try:
        data = LS.graphql(on.headers, "LinearIssueUpdate", UPDATE, {"id": id, "input": given}, write=True)
    except (LS.Refusal, LS.Retry, LS.Busy, LS.Unknown):
        raise
    except Exception as exc:  # noqa: BLE001 - it may have landed: unknown, in words that never carry the key
        late = "Timeout" in type(exc).__name__
        raise RuntimeError(f"{LS.NAME} could not be reached" + (" (timed out)" if late else "")) from None
    payload = LS.object_of(data.get("issueUpdate"))
    if payload is None or not isinstance(payload.get("success"), bool):
        raise LS.Unknown(f"{LS.NAME}'s answer to the update could not be read")
    if payload["success"] is not True:
        raise LS.Refusal(f"{LS.NAME} did not apply the update")
    issue = LS.object_of(payload.get("issue"))
    state = LS.object_of(issue.get("state")) if issue else None
    shown = (issue or {}).get("title") if field == "title" else (state or {}).get("id")
    if issue is None or shown != value:
        raise LS.Unknown(f"{LS.NAME}'s answer to the update does not show the new {field}")
    return {"issue": str(issue.get("id") or ""), "identifier": str(issue.get("identifier") or ""), field: value}


def set_title(conn: Any, id: str, title: str) -> Row:
    """`issueUpdate(id, input: {title})`. A title Linear would change (too long, or more than one line) is refused
    before anything is sent: Tico never cuts one short."""
    if not title or len(title) > LS.MAX_TITLE or LS.SYNC.normalize_title(title) != title:
        raise LS.Refusal(
            f"{LS.NAME} takes a title of one line, 1 to {LS.MAX_TITLE} characters, with no spaces at its ends"
        )
    return _update(conn, id, "title", title, {"title": title}, [id])


def set_status(conn: Any, id: str, status_id: str) -> Row:
    """`issueUpdate(id, input: {stateId})`, after reading every id the issue answers to now (its UUID and its current
    identifier, which a team move changes) for the engine's last check: release close-out may claim it under any."""
    issue = LS.SYNC.issue(conn, id)
    if issue is None:
        raise LS.Refusal(f"{LS.NAME} has no such issue for this key")
    return _update(conn, id, "status", status_id, {"stateId": status_id}, [issue.external_id, issue.identifier])


def reconcile_field(conn: Any, id: str, field: str) -> str | None:
    """The field as Linear shows it now: the title (as Linear normalizes it) or the workflow state's id; None when Linear
    has no such issue for the key. Refusal or Retry when it cannot be read: a read changes nothing."""
    issue = LS.SYNC.issue(conn, id)
    if issue is None:
        return None
    return LS.SYNC.normalize_title(issue.title) if field == "title" else issue.status_id


# ----------------------------------------------------------------------------- the gate's adapter


def dispatch(store: Any, row: Any) -> Any:
    """The engine's delivery (read back, then the one write), with Linear's answers in the gate's terms: a receipt,
    a SafeRejection, Refused, or a raise (unknown) when the write may have landed."""
    from . import issue_sync

    OA = _oa()
    try:
        _payload(str(row["operation"]), json.loads(str(row["payload"] or "{}")))
        return issue_sync.deliver(store, dict(row))
    except Problem as exc:  # the payload no longer what a Linear write takes: nothing was sent
        raise OA.Refused(str(exc)) from None
    except LS.Refusal as exc:
        raise OA.Refused(str(exc)) from None
    except LS.Retry as exc:
        return OA.SafeRejection(exc.after, str(exc))
    except LS.Busy:
        return OA.SafeRejection(BUSY_S, f"{LS.NAME} calls are busy")
    except issue_sync.Stale as exc:  # stopped at its last permit: nothing was sent
        with store.transaction() as c:
            saved = OA.settle(c, row, "canceled", error=exc.reason[:300], token=row["claim_token"])
        return OA.DispatchStopped("canceled" if saved else "lost")


def reconcile(store: Any, row: Any) -> "Settled | None":
    """An unknown write settled from Linear's own record: done when the issue shows the value it was for
    (issue_sync.look_up), else None for the owner. A read that fails proves nothing."""
    from . import issue_sync

    try:
        return issue_sync.look_up(store, dict(row))
    except Exception:  # noqa: BLE001 - nothing read, nothing proven
        return None
