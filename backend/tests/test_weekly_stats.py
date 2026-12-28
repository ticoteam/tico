"""POST /api/v2/sql is removed; weekly aggregate metrics come from GET /api/v2/stats/weekly."""

from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, headers, put, restrict, setup_attempt
from backend.tests.helpers.openapi_v2 import conforms


def _schema_check(api, operation, value):
    doc = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in doc["paths"].values() for op in ops.values()}
    schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
    assert conforms(value, schema, doc) is None, conforms(value, schema, doc)


def test_post_sql_is_removed(api):
    for token in ("ana-test", "ben-test", "cara-test"):
        r = api.post("/api/v2/sql", json={"sql": "SELECT 1"}, headers=headers(token))
        assert r.status_code in (404, 405), (token, r.status_code, r.text)


def test_weekly_stats_filters_grants_hidden_bots_and_invalid_params(api):
    # Seed runs across two weeks and two bots (ops + hidden finance), plus an mcp.call event.
    with api.app.state.store.transaction() as c:
        ops_id = str(H.resolve_bot(c, "ops")["id"])
        fin_id = str(H.resolve_bot(c, "finance")["id"])
        restrict(c, "finance", see={"people": ["ana"]}, read={"people": ["ana"]}, write={"people": ["ana"]})
        c.execute(
            "INSERT OR IGNORE INTO runners(id,label,owner_id,token_hash,created_at) VALUES('r-ws','r-ws','ana','th-ws',?)",
            ("2026-11-01T00:00:00Z",),
        )
        pub_task = H.task_create(c, "human:ana", "Public ops task", "", f"bot:{ops_id}", private=False, lint=False)
        fin_task = H.task_create(c, "human:ana", "Finance task", "", f"bot:{fin_id}", private=False, lint=False)
        for idx, (bot_id, conv_id, created) in enumerate(
            (
                (ops_id, pub_task["conversation_id"], "2026-11-03T10:00:00Z"),
                (ops_id, pub_task["conversation_id"], "2026-11-18T10:00:00Z"),
                (fin_id, fin_task["conversation_id"], "2026-11-18T10:00:00Z"),
            ),
            start=1,
        ):
            mid = f"msg-ws-{idx}"
            jid = f"job-ws-{idx}"
            aid = f"att-ws-{idx}"
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at) "
                "VALUES(?,?,?,'bot:'||?,'say','hi',?)",
                (mid, conv_id, "human:ana", bot_id, created),
            )
            c.execute(
                "INSERT INTO jobs(id,bot_id,message_id,state,created_at) VALUES(?,?,?,'completed',?)",
                (jid, bot_id, mid, created),
            )
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,lane,generation,state,lease_until,token_hash,started_at,finished_at,created_at) "
                "VALUES(?,?,?,?,?,1,'completed',?,?,?,?,?)",
                (aid, jid, bot_id, "r-ws", "chat", created, f"th-att-{idx}", created, created, created),
            )
        H.event(
            c,
            f"bot:{ops_id}",
            "mcp.call",
            "tico_task_show",
            {"tool": "tico_task_show", "door": "http", "ms": 42, "bytes": 120, "via": ""},
        )

    # Standard weekly metrics conform to OpenAPI schema and filter accurately by bot, since, and until.
    all_runs = get(api, "stats/weekly?metric=runs")
    _schema_check(api, "getWeeklyStats", all_runs)
    assert all_runs["metric"] == "runs" and all_runs["truncated"] is False
    assert {(r["bot"], r["week"][:10]) for r in all_runs["rows"]} >= {
        (ops_id, "2026-11-02"),
        (ops_id, "2026-11-16"),
        (fin_id, "2026-11-16"),
    }

    ops_only = get(api, "stats/weekly?metric=runs&bot=ops")
    assert ops_only["rows"] and all(r["bot"] == ops_id for r in ops_only["rows"])

    later_only = get(api, "stats/weekly?metric=runs&bot=ops&since=2026-11-10")
    assert [r["week"][:10] for r in later_only["rows"]] == ["2026-11-16"]

    earlier_only = get(api, "stats/weekly?metric=runs&bot=ops&until=2026-11-10")
    assert [r["week"][:10] for r in earlier_only["rows"]] == ["2026-11-02"]

    # Member sees ops's runs, never the hidden finance bot's runs (and bot=finance returns [] just like unknown).
    cara_runs = get(api, "stats/weekly?metric=runs", token="cara-test")["rows"]
    assert any(r["bot"] == ops_id for r in cara_runs)
    assert not any(r["bot"] == fin_id for r in cara_runs)
    assert get(api, "stats/weekly?metric=runs&bot=finance", token="cara-test")["rows"] == []
    assert get(api, "stats/weekly?metric=runs&bot=no-such-bot", token="cara-test")["rows"] == []

    for metric in ("rules", "human_decisions", "first_text", "repeat_asks", "ask_answers"):
        res = get(api, f"stats/weekly?metric={metric}&since=28d")
        _schema_check(api, "getWeeklyStats", res)
        assert res["metric"] == metric

    # Outcome stats metrics require owner or an explicit outcome-stats grant (and refuse via/task_actor).
    assert api.get("/api/v2/stats/weekly?metric=assistant_actions", headers=headers("ben-test")).status_code == 403
    assert api.get("/api/v2/stats/weekly?metric=mcp_calls", headers=headers("ben-test")).status_code == 403
    owner_mcp = get(api, "stats/weekly?metric=mcp_calls")
    _schema_check(api, "getWeeklyStats", owner_mcp)
    assert any(r["tool"] == "tico_task_show" and r["calls"] == 1 for r in owner_mcp["rows"])

    ops_tok = setup_attempt(api, "ops")[2]["token"]
    assert api.get("/api/v2/stats/weekly?metric=mcp_calls", headers=headers(ops_tok)).status_code == 403
    put(api, "outcome-stats/readers/ops", {"read": True})
    bot_mcp = get(api, "stats/weekly?metric=mcp_calls", token=ops_tok)
    assert any(r["tool"] == "tico_task_show" and r["calls"] == 1 for r in bot_mcp["rows"])

    # Acting via Assistant or with task_actor is refused even for the owner or a granted bot.
    from backend import outcome_stats

    api.app.state.auth.settings.test_identities["ana-via"] = Identity(
        "human:ana", "owner", "ana@acme.example", via="assistant"
    )
    assert api.get("/api/v2/stats/weekly?metric=mcp_calls", headers=headers("ana-via")).status_code == 403
    with api.app.state.store.read() as c:
        assert outcome_stats.may_read(c, Identity(f"bot:{ops_id}", "bot", via="assistant")) is False
        assert outcome_stats.may_read(c, Identity(f"bot:{ops_id}", "bot", task_actor="human:ana")) is False

    # Revoking the grant immediately removes access.
    put(api, "outcome-stats/readers/ops", {"read": False})
    assert api.get("/api/v2/stats/weekly?metric=mcp_calls", headers=headers(ops_tok)).status_code == 403

    # Invalid params return 422.
    for query in (
        "metric=nope",
        "metric=runs&limit=0",
        "metric=runs&limit=1001",
        "metric=runs&since=yesterday",
        "metric=runs&until=tomorrow",
        "metric=human_decisions&bot=ops",
    ):
        assert api.get(f"/api/v2/stats/weekly?{query}", headers=headers()).status_code == 422, query


def test_tico_sql_tool_and_cli_command_are_removed_and_stats_and_pipeline_cli_exist():
    from clients import hubcli, hubtools

    assert "tico_sql" not in hubtools.BY_NAME
    assert "tico_weekly_stats" in hubtools.BY_NAME
    assert "tico_pipeline_events" in hubtools.BY_NAME
    assert "tico_pipeline_tasks" not in hubtools.BY_NAME
    parser = hubcli.parser()
    subparsers = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
    top_cmds = subparsers[0].choices
    assert "sql" not in top_cmds
    assert "pipeline" in top_cmds
    assert "stats" in top_cmds
    parsed = parser.parse_args(["stats", "weekly", "runs", "--since", "28d", "--until", "7d"])
    assert parsed.metric == "runs" and parsed.since == "28d" and parsed.until == "7d"


def _refusal(api, actor, rule, at, task="t-elsewhere", private=False):
    """A refusal as `store.refused` keeps it (backend/hubdb_audit.refuse), dated `at`; `private` as a private task's."""
    with api.app.state.store.transaction() as c:
        token = H.PRIVATE_WRITE.set(private)
        try:
            H.refuse(c, actor, rule, "Too far off: say what this waits on", task=task)
        except H.Refused:
            pass
        finally:
            H.PRIVATE_WRITE.reset(token)
        c.execute(
            "UPDATE refusals SET created_at=? WHERE id=(SELECT id FROM refusals ORDER BY rowid DESC LIMIT 1)", (at,)
        )


def _coverage_from(api, applied_at):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE schema_migrations SET applied_at=? WHERE version='20261203210802_retire_while_here'", (applied_at,)
        )


def test_snooze_refusals_count_a_refused_bot_snooze_under_that_bot_within_the_refusal_scope(api):
    """The Rules monitor counts refused snoozes per bot (task_snooze_limit, task_engine._refuse_over) over a range of
    days, with no refusal text: only the refusals the reader may read one by one (the owner's all, a bot's its own),
    so a hidden teammate's and another bot's refusals, private task or not, are not in a bot's count at all."""
    with api.app.state.store.transaction() as c:
        ops_id = str(H.resolve_bot(c, "ops")["id"])
        fin_id = str(H.resolve_bot(c, "finance")["id"])
        restrict(c, "finance", see={"people": ["ana"]}, read={"people": ["ana"]}, write={"people": ["ana"]})
        task = H.task_create(c, "human:ana", "Ops waits on a vendor", "", f"bot:{ops_id}", private=False, lint=False)
        secret = H.task_create(c, "human:ana", "Payroll change", "", f"bot:{fin_id}", private=True, lint=False)
    _refusal(api, f"bot:{fin_id}", "task_snooze_limit", "2026-11-20T09:00:00Z")
    _refusal(api, f"bot:{fin_id}", "task_snooze_limit", "2026-11-20T10:00:00Z", task=secret["id"], private=True)
    _refusal(api, f"bot:{ops_id}", "lint", "2026-11-19T09:00:00Z")  # another rule: recorded, never counted

    # A known refused snooze, through the real route: ops snoozes its task 31 days out.
    ops_tok = setup_attempt(api, "ops")[2]["token"]
    refused = api.post(
        f"/api/v2/tasks/{task['id']}/snooze",
        json={"why": "Vendor", "until": H.shift(H.now(), days=31)},
        headers=headers(ops_tok),
    )
    assert refused.status_code == 409 and refused.json()["error"] == "task_snooze_limit", refused.text
    today = H.now()[:10]

    owner = get(api, "stats/weekly?metric=snooze_refusals&since=2026-11-01")
    _schema_check(api, "getWeeklyStats", owner)
    assert sorted((r["day"], r["bot"], r["refusals"]) for r in owner["rows"]) == [
        ("2026-11-20", fin_id, 2),
        (today, ops_id, 1),
    ]
    assert all(set(r) == {"day", "bot", "refusals"} for r in owner["rows"])  # no refusal text, task or rule
    assert [r["bot"] for r in get(api, "stats/weekly?metric=snooze_refusals&bot=ops")["rows"]] == [ops_id]

    # A bot counts its own refused snoozes and nobody else's: no grant widens that, and nothing of a hidden teammate.
    own = [(today, ops_id, 1)]
    assert [
        (r["day"], r["bot"], r["refusals"])
        for r in get(api, "stats/weekly?metric=snooze_refusals", token=ops_tok)["rows"]
    ] == own
    put(api, "outcome-stats/readers/ops", {"read": True})
    assert [
        (r["day"], r["bot"], r["refusals"])
        for r in get(api, "stats/weekly?metric=snooze_refusals", token=ops_tok)["rows"]
    ] == own
    assert get(api, "stats/weekly?metric=snooze_refusals&bot=finance", token=ops_tok)["rows"] == []
    # A member reads only their own refusals: no bot's.
    assert get(api, "stats/weekly?metric=snooze_refusals", token="cara-test")["rows"] == []


def test_snooze_refusals_say_a_quiet_range_is_a_genuine_zero_only_when_the_record_covers_it(api):
    """`covered` is proven, never guessed from refusals seen: the snooze limits' migration was applied at
    `covered_since`, and every refused bot snooze from then on is on record. A range that starts before it, or with no
    start, is not covered even when other refusals were recorded inside it; a database made with it is covered."""
    _refusal(api, "bot:ops", "lint", "2026-11-05T09:00:00Z")  # an unrelated refusal proves nothing about coverage
    _coverage_from(api, "2026-11-10T15:30:00Z")
    quiet = get(api, "stats/weekly?metric=snooze_refusals&since=2026-11-11&until=2026-11-20")
    _schema_check(api, "getWeeklyStats", quiet)
    assert quiet["rows"] == [] and quiet["covered"] is True and quiet["covered_since"] == "2026-11-10T15:30:00Z"
    for query in ("since=2026-11-10", "since=2026-11-01", "until=2026-11-20"):  # starts before it, or at no date
        answer = get(api, "stats/weekly?metric=snooze_refusals&" + query)
        assert answer["rows"] == [] and answer["covered"] is False, query
    _coverage_from(api, "baseline")
    made = get(api, "stats/weekly?metric=snooze_refusals")
    assert made["covered"] is True and made["covered_since"] is None
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM schema_migrations WHERE version='20261203210802_retire_while_here'")
    assert get(api, "stats/weekly?metric=snooze_refusals&since=2026-11-11")["covered"] is False
