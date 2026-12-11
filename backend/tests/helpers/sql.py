"""Helpers that other tests share, moved out of test_sql.py so they import no test file.

POST /api/v2/sql has been removed; `query()` exercises `backend.sql.connect` + `run` directly in-process so internal
guarded-view privacy tests (protecting GET /api/v2/history and GET /api/v2/stats/weekly) stay covered without an HTTP
arbitrary-SQL route.
"""

import pytest
from backend import sql as hub_sql
from backend.store import Problem
from backend.tests.helpers.api import assign, claim, post, ready, runner


def query(api, sql, token="ana-test", expected=200, **body):
    store = api.app.state.store
    auth = api.app.state.auth
    try:
        who = auth.authenticate({"authorization": f"Bearer {token}"}, path="/api/v2/history", method="GET")
        if not hub_sql.STATEMENT.match(sql):
            raise Problem("sql", "Send one SELECT, WITH or EXPLAIN QUERY PLAN statement", 422)
        with store.read() as c:
            cap, seconds = hub_sql.LIMITS[who.role if who.role in hub_sql.LIMITS else "human"]
            if body.get("max_rows"):
                cap = min(cap, int(body["max_rows"]))
            conn = hub_sql.connect(
                store.settings.db_path,
                c,
                auth,
                who,
                seconds=seconds,
                statement=sql,
                pool=getattr(api.app.state, "sql_pool", None),
                pool_age=store.pool_age,
                assistant_bot=store.settings.assistant_bot,
            )
            try:
                result = hub_sql.run(conn, sql, body.get("params") or {}, cap, seconds)
            finally:
                conn.close()
        status = 200
        payload = result
    except Problem as exc:
        status = exc.status
        payload = {"error": {"code": exc.code, "detail": exc.detail}}
    assert status == expected, payload
    return payload


def column(api, sql, token="ana-test"):
    return sorted(row[0] for row in query(api, sql, token)["rows"])


@pytest.fixture
def world(api):
    """Two people's private Tico rooms, a private bot's task, and a ops turn granted Ana's room."""
    with api.app.state.store.transaction() as c:
        c.execute("CREATE TABLE IF NOT EXISTS _litestream_seq(id INTEGER PRIMARY KEY, seq INTEGER)")
        c.execute("INSERT INTO _litestream_seq VALUES(1, 1)")
    ana_room = post(api, "chat/ops", {"text": "Ana private context."})["conversation_id"]
    steven_room = post(api, "chat/ops", {"text": "Ben private context."}, token="ben-test")["conversation_id"]
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    attempt = claim(api, machine)
    with api.app.state.store.transaction() as c:  # a person's Mac: its credential reads as them
        c.execute("UPDATE runners SET platform='darwin' WHERE id=?", (machine["runner_id"],))
    private = post(api, "tasks", {"owner": "inbox", "title": "Sort the inbox", "body": "Private to Ana."})
    coo_task = post(api, "tasks", {"owner": "ops", "title": "Summarize the week", "body": "For ops."})
    finance_task = post(api, "tasks", {"owner": "finance", "title": "Close the books", "body": "For finance."})
    return {
        "ana_room": ana_room,
        "steven_room": steven_room,
        "machine": machine,
        "attempt": attempt,
        "private": private,
        "coo_task": coo_task,
        "finance_task": finance_task,
    }
