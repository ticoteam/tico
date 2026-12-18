"""Improve helpers the Improve tests share (backend/tests/test_improve.py, test_improve_briefs.py), kept out of test
files so neither imports the other. The org (helpers/org_rules.py): Ana owns the company, Ops a bot."""

from backend import improve
from backend.maintenance_steps import improve as step
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import post
from backend.tests.helpers.org_rules import as_bot, org

LOOP = "loop-test"


def setup(api):
    org(api)
    with api.app.state.store.transaction() as c:
        X.bot(c, H.LOOP_AGENT)
        X.bot(c, "botops")
        X.pipeline(c, "sales", "Sales", stages=({"name": "Qualify"},))
        X.pipeline(c, "hr", "People", stages=({"name": "Review"},))
        c.execute("UPDATE pipelines SET private=1 WHERE id='hr'")
        c.execute("UPDATE stages SET owner='bot:ops' WHERE id='sales-qualify'")
    as_bot(api, H.LOOP_AGENT, LOOP)


def task(api, title, pipeline=None, private=False, meeting=None):
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", title, "", "bot:ops", pipeline=pipeline, private=private, lint=False)
        if meeting:
            c.execute("UPDATE tasks SET live_meeting_id=? WHERE id=?", (meeting, made["id"]))
        return made["id"]


def run_step(api):
    store = api.app.state.store
    now = H.now()
    ctx = {"store": store, "auth": api.app.state.auth, "now": now, "window_start": H.shift(now, days=-1), "cap": 0}
    with store.read() as c:
        return step.run(c, ctx)


def scope_task(api, kind, ident=""):
    with api.app.state.store.read() as c:
        return improve.filed(c)[f"{kind}:{ident}"]["task_id"]


def propose(api, task_id, items, token=LOOP, expected=200):
    return post(api, "improve", {"task_id": task_id, "items": items}, token=token, expected=expected)["items"]


def decide(api, item_id, do, token="ana-test", expected=200):
    """Dismiss and undo through the route; accept as approving a brief does it (improve.ok_given), as the token's
    person: the route itself refuses an accept."""
    if do != "accept":
        return post(api, f"improve/items/{item_id}", {"do": do}, token=token, expected=expected)
    state = api.app.state
    who = state.auth.settings.test_identities[token]
    try:
        with state.store.transaction() as c:
            sa = state.improve_services.settings_admin
            out = improve.decide(c, state.auth, who, sa, state.docs, item_id, improve.Decide(do="accept"))
    except improve.Problem as exc:
        assert exc.status == expected, exc.detail
        return None
    assert expected == 200
    return out


def consider(title, refs=()):
    return {
        "object": "consider",
        "op": "add",
        "title": title,
        "source_refs": [f"task:{r}" for r in refs],
        "change": {"kind": "add_bot", "detail": "More hands."},
    }
