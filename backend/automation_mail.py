# pyright: strict
"""Mail actions a run queued (archive, label, leave, draft, send, forward, unsubscribe): how their reported results settle the step and the run, and the server's drain of the Workspace mailbox queue under a lease.

automations.py re-exports every name here, and the code reaches automations' own helpers and imports through `_AU()` at call time, so a test that patches `automations.<name>` still reaches it.
"""

import json
from typing import Any, cast


# What automations re-exports: the private ones too, which automations itself and its callers use.
__all__ = [
    "_entries",
    "settle_mail",
    "_cancel_mail",
    "_chain_end",
    "_requeue",
    "_settle_run",
    "restate",
    "_mail_report",
    "_MAIL_DUE",
    "_send_off",
    "_computer_lease_ran_out",
    "_claim_workspace_mail",
    "_workspace_mail",
    "drain_workspace_mail",
]


def _AU() -> Any:
    from . import automations

    return cast(Any, automations)


def _entries(record: Any) -> Any:
    """The action results in a step record: an action step's own, a filter rule's each, a choose step's reply and chain
    (its outputs carry `actions` once its answer is read). An llm step without choose keeps its outputs as its one entry."""
    outputs = record.get("outputs") or cast("dict[Any, Any]", {})
    listed = record.get("type") == "filter" or (record.get("type") == "llm" and "actions" in outputs)
    acts = outputs.get("actions") if listed else [outputs]
    return [a for a in acts or cast("list[Any]", []) if isinstance(a, dict)]


def settle_mail(c: Any, state: Any):
    """The run's queued mail actions as their executor reported them: a step waits while one of its actions is out
    and is ok or failed by the results, and a run with nothing else to wait for waits while a step does. Returns the
    run's status."""
    AU = _AU()
    pending = failed = False
    for record in state.get("steps") or cast("list[Any]", []):
        acts = AU._entries(record)
        mail = [a for a in acts if a.get("mail_action")]
        if not mail or record.get("status") not in ("ok", "waiting", "failed"):
            continue
        for entry in mail:
            row = c.execute(
                "SELECT state, result FROM automation_mail_actions WHERE id=?", (entry["mail_action"],)
            ).fetchone()
            now = row["state"] if row else "failed"
            entry["queued"] = now in ("queued", "claimed", "waiting_send")
            if entry["queued"]:
                continue
            result = json.loads((row and row["result"]) or "{}")
            entry["ok"] = now == "done"
            entry["detail"] = (
                "send_off"
                if entry["ok"] and result.get("send_off")
                else "canceled: the run failed"
                if now == "canceled"
                else "skipped: an earlier action on this message failed"
                if now == "skipped"
                else str(result.get("detail") or ("done" if entry["ok"] else "no such mail action"))
            )
            entry.update({k: result[k] for k in ("message", "draft", "thread", "send_off") if result.get(k)})
        record["status"] = (
            "waiting" if any(a["queued"] for a in mail) else "failed" if any(not a.get("ok") for a in acts) else "ok"
        )
        pending |= record["status"] == "waiting"
        failed |= record["status"] == "failed"
    if state.get("status") in ("ok", "waiting", "partial") and not any(
        t.get("state") == AU.E.WAITING for t in state.get("threads") or cast("list[Any]", [])
    ):
        state["status"] = "waiting" if pending else AU.E.outcome(state, "failed" if failed else "ok")
        AU.E.conclude(state)
    return state.get("status")


def _cancel_mail(c: Any, run_id: Any, state: Any = None):
    """A run that ended failed (or was dropped) sends no mail later: its actions not yet claimed are canceled, and
    one out on a lease is canceled when the lease runs out or its computer asks to retry."""
    AU = _AU()
    n = c.execute(
        "UPDATE automation_mail_actions SET state='canceled' WHERE run_id=? AND state='queued'", (run_id,)
    ).rowcount
    if n and state is not None:
        AU.settle_mail(c, state)
    return n


def _chain_end(c: Any, mid: Any, state: Any):
    """The queued actions chained after `mid` (the same step's later ones on its message) will not run: they take
    `state`, and so do the ones chained after them. Claimed ones cannot be here: a successor waits for its predecessor.
    Walks the chain with a work list, not recursion: a chain can be longer than Python's recursion limit."""
    todo = [mid]
    while todo:
        parent = todo.pop()
        for row in c.execute(
            "SELECT id FROM automation_mail_actions WHERE \"after\"=? AND state='queued'", (parent,)
        ).fetchall():
            c.execute("UPDATE automation_mail_actions SET state=? WHERE id=?", (state, row["id"]))
            todo.append(row["id"])


def _requeue(c: Any, row: Any):
    """Where a mail action goes when its lease runs out or its executor asks to retry: back in the queue, unless
    its run has ended failed meanwhile."""
    run = (
        c.execute("SELECT status FROM automation_runs WHERE id=?", (row["run_id"],)).fetchone()
        if row["run_id"]
        else None
    )
    return "canceled" if run and run["status"] in ("failed", "skipped") else "queued"


def _settle_run(c: Any, run_id: Any):
    """A mail action's result reached its run. A run being advanced settles as it is saved (Hub.go)."""
    AU = _AU()
    run = c.execute("SELECT status, saved_state, finished_at FROM automation_runs WHERE id=?", (run_id,)).fetchone()
    if not run or not run["saved_state"] or run["status"] in ("queued", "running", "held"):
        return  # a held run settles once it is released and runs
    state = json.loads(run["saved_state"])
    status = AU.settle_mail(c, state)
    if run["status"] == "skipped":
        # Dropped (or turned off) while an action was out: the result is on record, the run stays skipped.
        state["status"] = "skipped"
        c.execute("UPDATE automation_runs SET saved_state=? WHERE id=?", (json.dumps(state, default=str), run_id))
        return
    status = "failed" if run["status"] == "failed" else status  # the tick gave up on it: it stays failed
    if status == "failed":
        AU._cancel_mail(c, run_id, state)
    c.execute(
        "UPDATE automation_runs SET status=?, saved_state=?, finished_at=? WHERE id=?",
        (
            status,
            json.dumps(state, default=str),
            run["finished_at"] or (None if status == "waiting" else AU.H.now()),
            run_id,
        ),
    )
    if status == "failed" and run["status"] != "failed":
        AU._due_failed(c, run_id, AU._run_error(state))
    AU.listening.settle(c, run_id)


def restate(c: Any, run_id: Any, key: Any, value: Any, changes: Any):
    """Amend a step result the run recorded (the one whose `key` is `value`), when what happened changed after
    the step: a Slack reply held by the send switch."""
    AU = _AU()
    run = c.execute("SELECT saved_state FROM automation_runs WHERE id=?", (run_id,)).fetchone() if run_id else None
    if not run or not run["saved_state"]:
        return
    state = json.loads(run["saved_state"])
    for record in state.get("steps") or cast("list[Any]", []):
        for entry in AU._entries(record):
            if entry.get(key) == value:
                entry.update({k: v for k, v in changes.items() if v is not None})
                c.execute(
                    "UPDATE automation_runs SET saved_state=? WHERE id=?", (json.dumps(state, default=str), run_id)
                )
                return


def _mail_report(c: Any, row: Any, state: Any, result: Any):
    AU = _AU()
    c.execute(
        "UPDATE automation_mail_actions SET state=?, result=? WHERE id=?",
        (state, json.dumps(result, default=str), row["id"]),
    )
    if state in ("failed", "canceled"):
        AU._chain_end(c, row["id"], "skipped" if state == "failed" else "canceled")
    if state in ("done", "failed") and row["run_id"]:
        AU._settle_run(c, row["run_id"])
    if state == "done" and row["action"] in AU.REPEATABLE_MAIL:
        # Both executors leave the same ids-only receipt; mail content stays in Gmail.
        auto = c.execute("SELECT flow FROM automations WHERE id=?", (row["automation_id"],)).fetchone()
        via = AU.H.VIA.set("automation:" + row["automation_id"])
        try:
            AU.H.event(
                c,
                AU.A.acts_as(c, {"flow": AU.flow_of(auto)}) if auto else AU.H.TICO_ACTOR,
                "mail.organize",
                row["mailbox"],
                {"mailbox": row["mailbox"], "action": row["action"], "count": 1, "ids": [row["msg_id"]]},
            )
        finally:
            AU.H.VIA.reset(via)


# A retry waits one lease interval, so repeated doorbells cannot exhaust its tries during a Gmail outage.
_MAIL_DUE = (
    "((state='queued' AND (attempts=0 OR claimed_at IS NULL OR claimed_at<=:cutoff)) "
    "OR (state='claimed' AND claimed_at<=:cutoff))"
)


def _send_off(c: Any, row: Any):
    """A send or forward claimed while the inbox's send switch or What Tico may do's Send mail is off: read now, not
    when it was queued. It becomes a draft (a reply a draft reply, a forward a draft to its target) and its step shows
    send_off. Returns the (action, result) to claim it with."""
    AU = _AU()
    from .google_workspace import permissions  # pyright: ignore[reportUnknownVariableType] - untyped module

    result = json.loads(row["result"] or "{}")
    if row["action"] not in ("send", "forward") or result.get("send_off"):
        return row["action"], result  # nothing to send, or already turned into a draft at an earlier claim
    if AU.A.send_on(c, row["mailbox"]) and cast(Any, permissions)(c)["send_mail"]:
        return row["action"], result
    owner = c.execute("SELECT owner_id FROM automations WHERE id=?", (row["automation_id"],)).fetchone()
    AU.H.event(
        c,
        AU.A.actor_of(owner["owner_id"] if owner else ""),
        "automation.send_off",
        row["automation_id"],
        {"run": row["run_id"], "mailbox": row["mailbox"], "msg_id": row["msg_id"]},
    )
    return ("draft" if row["action"] == "send" else "forward"), {**result, "send_off": True}


def _computer_lease_ran_out(c: Any, row: Any):
    """An action a computer of an older release held when its lease ran out: that computer may already have made the
    draft or sent the request, so one that does not repeat safely fails here and is never run again. True when it
    did; a repeatable one (archive, label, leave) is the caller's to queue again."""
    AU = _AU()
    if row["state"] != "claimed" or row["claimed_by"] == AU.SERVER_MAIL or row["action"] in AU.REPEATABLE_MAIL:
        return False
    AU._mail_report(
        c,
        row,
        "failed",
        {
            **json.loads(row["result"] or "{}"),
            "ok": False,
            "detail": "the lease ran out on a computer, which may already have carried it out; not run again",
        },
    )
    return True


def _claim_workspace_mail(store: Any, mid: Any):
    """Lease one action in a short write; another drain cannot also claim it."""
    AU = _AU()
    with store.transaction() as c:
        now = AU.H.now()
        row = c.execute(
            "SELECT * FROM automation_mail_actions WHERE id=:id AND " + AU._MAIL_DUE,
            {"id": mid, "cutoff": AU.H.shift(now, minutes=-AU.MAIL_LEASE_MINUTES)},
        ).fetchone()
        if not row or AU._computer_lease_ran_out(c, row):
            return None
        if AU._requeue(c, row) == "canceled":
            AU._mail_report(c, row, "canceled", {"ok": False, "detail": "canceled: the run failed"})
            return None
        if row["after"]:
            prev = c.execute("SELECT state FROM automation_mail_actions WHERE id=?", (row["after"],)).fetchone()
            if not prev or prev["state"] != "done":
                return None
        if row["attempts"] >= AU.MAIL_TRIES:
            AU._mail_report(c, row, "failed", {"ok": False, "detail": f"no result after {AU.MAIL_TRIES} tries"})
            return None
        action, result = AU._send_off(c, row)
        stored = json.dumps(result) if result else None
        c.execute(
            "UPDATE automation_mail_actions SET state='claimed',claimed_at=?,claimed_by=?,attempts=attempts+1,"
            "action=?,result=? WHERE id=?",
            (now, AU.SERVER_MAIL, action, stored, mid),
        )
        return {
            **dict(row),
            "state": "claimed",
            "claimed_at": now,
            "claimed_by": AU.SERVER_MAIL,
            "attempts": row["attempts"] + 1,
            "action": action,
            "result": stored,
        }


def _workspace_mail(store: Any, row: Any):
    """Recheck the owner's current rights, then change Gmail under a read connection, never a write lock. Archive,
    label and leave are done here; a draft, send, forward or unsubscribe by backend/modules/channels/mail/mail_actions.py."""
    AU = _AU()
    from . import gmail_live
    from . import channel_hooks
    from .channel_hooks import NEEDS_OWNER_LABEL as NEEDS_OWNER, Refused

    with store.read() as c:
        if store.settings.rehearsal or store.settings.demo:
            raise AU.Problem("rehearsal", "This install does not change live email", 403)
        auto = c.execute("SELECT owner_id,flow FROM automations WHERE id=?", (row["automation_id"],)).fetchone()
        args = json.loads(row["args"])
        if row["action"] == "forward" and json.loads(row["result"] or "{}").get("send_off"):
            args = {**args, "draft_only": True}  # sending was off at the claim: a draft to its target is enough
        refused = channel_hooks.mail().action_refusal(
            c, auto["owner_id"] if auto else "", row["mailbox"], row["action"], args
        )
        if refused:
            raise AU.Problem("forbidden", refused, 403)
        if AU._requeue(c, row) == "canceled":
            return None
        if not row["msg_id"]:
            raise Refused(f"the {row['action']} action names no message.")
        actor = AU.A.acts_as(c, {"flow": AU.flow_of(auto)}) if auto else AU.H.TICO_ACTOR
        if row["action"] == "archive":
            cast(Any, gmail_live).organize(c, row["mailbox"], [row["msg_id"]], remove=("INBOX",))
            channel_hooks.mail().inbox_mail_heard(row["mailbox"])
            return {"ok": True, "detail": "archived"}
        if row["action"] in ("label", "leave"):
            name = (
                NEEDS_OWNER
                if row["action"] == "leave"
                else channel_hooks.mail().label_name(args.get("label") or args.get("tag") or args.get("name"))
            )
            label = cast(Any, gmail_live).resolve_label(c, row["mailbox"], name, create=True)
            cast(Any, gmail_live).organize(c, row["mailbox"], [row["msg_id"]], add=(label,))
            channel_hooks.mail().inbox_mail_heard(row["mailbox"])
            return {"ok": True, "detail": "left for you" if row["action"] == "leave" else f"labelled {name}"}
    via = AU.H.VIA.set("automation:" + row["automation_id"])
    try:
        hub = getattr(store, "automations", None)
        return channel_hooks.mail().perform_action(store, row, actor, getattr(hub, "app", None))
    finally:
        AU.H.VIA.reset(via)


def drain_workspace_mail(store: Any, limit: Any = 200, budget: Any = None):
    """A bounded pass after run writes and on scheduler ticks, including retries and recovered leases.

    Each row is tried at most once per pass. Candidates include chained rows; their predecessor is checked at the
    lease, so a successful first action allows the next in this pass, while a retry leaves its successors waiting.
    """
    AU = _AU()
    from .channel_hooks import Refused

    with store.read() as c:
        candidates, picked = cast("list[Any]", []), cast("set[Any]", set())
        for row in c.execute(
            "SELECT id,mailbox,action,\"after\",(SELECT p.state FROM automation_mail_actions p "
            "WHERE p.id=r.\"after\") AS previous_state FROM automation_mail_actions r WHERE "
            + AU._MAIL_DUE
            + " ORDER BY created_at,rowid",
            {"cutoff": AU.H.shift(AU.H.now(), minutes=-AU.MAIL_LEASE_MINUTES)},
        ):
            if row["after"] and row["after"] not in picked and row["previous_state"] != "done":
                continue  # a chain waiting on an earlier action must not crowd out ready work
            candidates.append(row["id"])
            picked.add(row["id"])
            if len(candidates) >= limit:
                break
    from . import drains

    done = 0
    for mid in candidates:
        if not drains.left(budget):
            break  # the rest waits for the next pass
        row = AU._claim_workspace_mail(store, mid)
        if row is None:
            continue
        retry = False
        try:
            result = AU._workspace_mail(store, row)
        except AU.Problem as exc:
            result, retry = {"ok": False, "detail": exc.detail}, exc.retryable
        except Refused as exc:
            result = {"ok": False, "detail": exc.msg}
        with store.transaction() as c:
            current = c.execute("SELECT * FROM automation_mail_actions WHERE id=?", (mid,)).fetchone()
            if (
                not current
                or current["state"] != "claimed"
                or current["claimed_by"] != AU.SERVER_MAIL
                or current["claimed_at"] != row["claimed_at"]
            ):
                continue  # a later lease owns the result now
            state = (
                AU._requeue(c, row)
                if result is None or (retry and row["attempts"] < AU.MAIL_TRIES)
                else "waiting_send"
                if result.get("waiting_send")
                else "done"
                if result["ok"]
                else "failed"
            )
            saved = {k: v for k, v in (result or cast("dict[Any, Any]", {})).items() if k != "waiting_send"}
            AU._mail_report(c, row, state, {**json.loads(row["result"] or "{}"), **saved})
        done += 1
    return done
