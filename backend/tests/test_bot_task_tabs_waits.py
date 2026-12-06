"""A bot's fixed task tabs read what a task waits on from the engine (backend/bot_task_tabs.py `waits_ids`, `tab_sql`):
Needs you, Open, Waiting and Assigned to others over the bot's own tasks."""

import json

import pytest

from backend import bot_task_tabs as T
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.tasks_board import api, get, headers, post  # noqa: F401 - api is a fixture

ANA = "human:ana"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "ops")
        yield conn


def _shown(c, key, viewer=ANA):
    where, args = T.tab_sql(c, key, "ops", viewer)
    return {r[0] for r in c.execute(f"SELECT id FROM tasks WHERE {where}", args)}


def test_needs_you_and_waiting_read_the_engine_and_open_holds_the_bots_work(c):
    working = H.task_create(c, ANA, "Draft the plan", "Draft it.", "bot:ops", lint=False)
    asking = H.task_create(c, ANA, "Pick a venue", "Pick one.", "bot:ops", lint=False)
    version = H.task(c, asking["id"])["version"]
    shows = X.shown(c, bot="ops")
    H.task_ask(c, "bot:ops", asking["id"], ANA, "OK Lisbon?", kind="ok", shows=shows, seen_version=version)
    for_ana = H.task_create(c, "bot:ops", "Sign the venue contract", "Sign it.", ANA, lint=False)
    assert _shown(c, "needs") == {asking["id"], for_ana["id"]}
    assert _shown(c, "needs", viewer="human:ben") == set()
    assert _shown(c, "active") == {working["id"], asking["id"]}
    assert _shown(c, "blocked") == set()  # what waits on Ana is in her Needs you, not in Waiting
    assert _shown(c, "blocked", viewer="human:ben") == {asking["id"]}
    # What the bot asked of someone other than the viewer; what it asked of the viewer is theirs, in Needs you.
    assert _shown(c, "others") == set()
    assert _shown(c, "others", viewer="human:ben") == {for_ana["id"]}


def test_the_tabs_route_lists_the_bots_tasks_the_caller_may_read(api):
    """GET /bots/{bot}/task-tabs/tasks filters by the caller's own task access (auth.task_sql) alone."""
    task = post(api, "tasks", {"owner": "ops", "title": "Draft the plan", "body": "Draft it."})
    out = get(api, "bots/ops/task-tabs/tasks")
    assert any(task["id"] in tab["ids"] for tab in out["tabs"])


def test_a_layout_saved_with_custom_lists_reads_as_the_fixed_tabs(api):
    """A row saved when tabs were editable filters (its `tabs` JSON, no widgets) is no saved layout: GET reads the
    defaults, the tasks route counts only the fixed tabs, and a widget save keeps working over it."""
    old = [
        {"name": "Launch", "conditions": [{"field": "step", "value": ["general-todo"]}]},
        {"name": "Old", "types": ["general"], "states": ["open"]},
        {"builtin": "needs", "name": "Mine", "conditions": [{"field": "label", "value": "x"}]},
    ]
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bot_task_tabs(bot,viewer,tabs,widgets,updated_at,updated_by) VALUES('ops','',?,NULL,?,?)",
            (json.dumps(old), "2025-01-01T00:00:00Z", "human:ana"),
        )
    keys = [k for k in T.TABS]
    sidebar = get(api, "bots/ops/task-tabs")
    assert ([t["key"] for t in sidebar["tabs"]], sidebar["saved"]) == (keys, False)
    # The stable v2 answer keeps the fields a tab had when tabs were editable.
    assert [(t.get("builtin"), t["show_count"], bool(t["conditions"])) for t in sidebar["tabs"]] == [
        ("needs", True, True),
        ("active", True, True),
        ("blocked", True, True),
        (None, True, True),
    ]
    assert [t["key"] for t in get(api, "bots/ops/task-tabs/tasks")["tabs"]] == keys
    assert get(api, "bots/ops/task-tabs/tasks?tab=c0")["tabs"] == []
    r = api.put("/api/v2/bots/ops/task-tabs", json={"widgets": [{"id": "files"}]}, headers=headers())
    assert r.status_code == 200, r.text
    assert [w["id"] for w in r.json()["widgets"]] == ["files", "updates", "tasks", "tools"]
    assert r.json()["tabs"] == sidebar["tabs"]
    refused = api.put("/api/v2/bots/ops/task-tabs", json={"tabs": old, "widgets": None}, headers=headers())
    assert refused.status_code == 422
