"""Improve (docs/improve.md): once a day, the unused-rule pre-pass, briefs nobody answered expired, one Loop Agent task
per scope with activity, and at most once a week the editor task that turns the pool into briefs, or why it waits.

The pre-pass and expiry are SQL only and always run. The Loop Agent's tasks wait while the month's judge spend is at its
cap, while the Loop Agent is not set up, and for a scope whose last task is still open. The step's own cost is
nothing: the agent's turns are its own, metered like any bot's.
"""

from .. import improve, judge
from ..plain_time import counted
from ..store import H


def _result(status, reason, checked=0, found=0, woke=0, details=None):
    return {
        "status": status,
        "reason": reason,
        "checked": checked,
        "found": found,
        "woke": woke,
        "cost_usd": 0.0,
        "details": details or {},
    }


def _agent_ready(c):
    bot = H.bot(c, H.LOOP_AGENT)
    return bool(bot) and bot["state"] not in ("archived", "planned")


def run(c, ctx):
    """c is read only; each write is its own transaction."""
    store, now = ctx["store"], ctx["now"]
    read_at = H.now()
    unused = improve.unused_rules(c, now)  # read here: a month of the audit took 9 s inside the write lock
    with store.transaction() as tx:
        retired = improve.retire_unused(tx, now, unused, read_at)
        expired = improve.expire_briefs(tx, now)
    scopes = improve.active_scopes(c, ctx["window_start"])
    details = {"retire_proposed": retired, "expired": expired, "scopes": [f"{k}:{i}" for k, i, _ in scopes]}
    found = retired + expired
    if not _agent_ready(c):
        return _result(
            "ran", "The Loop Agent is not set up: only unused rules were proposed", len(scopes), found, details=details
        )
    cap = ctx.get("cap")
    if isinstance(cap, dict):
        cap = cap.get("monthly_cap_usd")
    if cap is not None and float(cap) > 0 and judge.spent_this_month(c, now) >= float(cap):
        return _result(
            "ran", "The month's spend cap is reached: no Loop Agent tasks", len(scopes), found, details=details
        )
    day = now[:10]
    filed = []
    for scope in scopes:
        with store.transaction() as tx:
            text = improve.instructions(tx, scope, ctx["window_start"], retired)
            task_id = improve.file_task(tx, scope, text, day, now)
        if task_id:
            filed.append(task_id)
    with store.transaction() as tx:
        editor = improve.run_editor(tx, now)
    details["tasks"] = filed
    details["editor"] = editor.filed
    details["editor_continued"] = editor.continued
    details["editor_hold"] = editor.held
    woke = len(filed) + (1 if editor.filed or editor.continued else 0)
    if woke:
        reason = f"{counted(len(filed), 'Loop Agent task')} filed"
        if editor.filed:
            reason += ", and this week's editor task"
        elif editor.continued:
            reason += ", and the open editor task continued"
    elif not scopes:
        reason = "No shared activity since the last run"
    else:
        reason = "Each scope already has its task"
    if editor.why:
        reason += ". " + editor.why
    return _result("ran", reason, len(scopes), found + woke, woke=woke, details=details)
