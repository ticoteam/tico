"""The answers the web app's Settings and Usage queries read (web/src/features/settings/queries.ts) declare, checked
against what the routes return (backend/api_schemas/usage.py, health.py, changelog.py; api_answers/tasks.py, tags.py):
each route the typed web client calls answers its declared shape, with a row in every list it holds, and each field the
web reads from it is declared, not let through an open object."""

import json
import re

import pytest

from backend.auth import Identity
from backend.models import StructuredReadiness
from backend.store import H
from backend.tests.helpers.api import headers
from backend.tests.helpers.getting_started import SIGNED_IN, add_bot, enrolled, heartbeat
from backend.tests.helpers.groups import add_bots, send
from backend.tests.helpers.onboarding import environment, signed_in  # noqa: F401 - fixture
from backend.tests.helpers.task_caps import as_bot
from backend.tests.helpers.usage_limits import finish, fleet, groups, put, start
from backend.tests.helpers.openapi_v2 import conforms, undeclared

FIGURES = [
    "runs",
    "input_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "output_tokens",
    "est_cost_usd",
    "subscription_equiv_usd",
    "unpriced_runs",
    "low_estimate_runs",
]


def checker(client, sign_in):
    document = client.get("/api/v2/openapi.json", headers=sign_in()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, who=None, reads=(), **kw):
        """`reads`: the fields the web reads (a path with [] for any item), each declared, not let through an open
        object untyped."""
        response = getattr(client, method)(path, headers=sign_in(who), **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = {re.sub(r"\[\d+\]", "[]", f) for f in undeclared(response.json(), schema, document)}
        loose = {re.sub(r"\.(bots|groups)\.[^.[]+", r".\1.*", f) for f in loose}
        # A field is undeclared with what it holds, or under a parent that is (an untyped array or open object).
        missing = sorted(
            f
            for f in loose
            for r in reads
            if f == r or r.startswith((f + ".", f + "[")) or f.startswith((r + ".", r + "["))
        )
        assert missing == [], (operation, missing)
        return response.json()

    return check


@pytest.fixture
def call(api):
    return checker(api, lambda who=None: headers(who or "ana-test"))


@pytest.mark.usefixtures("inside_one_half_hour")
def test_a_usage_read_its_rows_a_bots_detail_and_the_filters_answer_their_declared_shape(api, call):
    """Every grouping's rows carry the figures and `share`; the filter the web sends by model is a declared one."""
    r = fleet(api)
    groups(api, "product")
    finish(api, r, start(api, r), 500_000)  # $5 on gpt-6-sol
    row_reads = [f"$.rows[].{k}" for k in [*FIGURES, "bot", "name", "day", "value", "share"]]
    choices = ["$.departments", "$.dimensions.model", "$.dimension_labels.subscription"]
    for group in ("bot", "day", "model", "task", "routine", "hour"):
        shown = call("getUsage", "get", "/api/v2/usage", params={"group": group}, reads=[*row_reads, *choices])
        assert shown["rows"] and all("share" in row for row in shown["rows"]), group
    by_bot = call("getUsage", "get", "/api/v2/usage", params={"group": "bot"})
    assert by_bot["rows"][0]["bot"] == "ops" and by_bot["rows"][0]["est_cost_usd"] == 5
    assert by_bot["dimensions"]["model"] == ["gpt-6-sol"]
    narrowed = call("getUsage", "get", "/api/v2/usage", params={"group": "bot", "model": "gpt-5-nope"})
    assert narrowed["rows"] == [] and narrowed["totals"]["runs"] == 0
    detail = call(
        "getUsage",
        "get",
        "/api/v2/usage",
        params={"group": "bot", "bot": "ops", "model": "gpt-6-sol"},
        reads=[
            *(f"$.totals.{k}" for k in FIGURES),
            *(f"$.{part}[].{k}" for part in ("tasks", "models") for k in [*FIGURES, "value", "name", "share"]),
            *(f"$.daily[].{k}" for k in ["day", *FIGURES]),
            *(f"$.routines[].{k}" for k in ["routine", "title", "bot", "name", *FIGURES]),
            "$.tasks_more.count",
            "$.limit.spent.month",
        ],
    )
    assert detail["models"][0]["value"] == "gpt-6-sol" and detail["tasks"] and detail["daily"]


@pytest.mark.usefixtures("inside_one_half_hour")
def test_the_limits_read_its_pools_and_each_limit_write_answer_their_declared_shape(api, call):
    """An administrator sees the company pool and each group's; a lead who is not one sees only what it leads."""
    r = fleet(api)
    groups(api, "product")
    put(api, "usage/pools/groups/eng", {"daily_usd": 1})
    finish(api, r, start(api, r), 500_000)  # $5 against Engineering's $1: ops is held by the group
    pool_reads = [
        f"$.pools.{where}.{k}"
        for where in ("company", "groups.*")
        for k in ("monthly_usd", "month_spent", "spent.month", "percent", "blocked")
    ] + ["$.pools.groups.*.name", "$.pools.groups.*.parent"]
    bot_reads = [
        f"$.bots.*.{k}" for k in ("own_monthly_usd", "monthly_usd", "percent", "spent.month", "month_spent", "blocked")
    ] + ["$.bots.*.blocked_by.scope", "$.bots.*.source.monthly", "$.bots.*.pools"]
    limits = call(
        "getUsageLimits",
        "get",
        "/api/v2/usage/limits",
        reads=[*pool_reads, *bot_reads, "$.default.monthly_usd", "$.default.count_subscription", "$.leads"],
    )
    assert limits["pools"]["company"] is not None and limits["pools"]["groups"]["eng"]["blocked"] == "daily"
    assert limits["bots"]["ops"]["blocked_by"]["scope"] == "group:eng"
    assert limits["bots"]["ops"]["pools"] == ["group:eng"]
    assert "30m_spent" in limits["bots"]["ops"]

    with api.app.state.store.transaction() as c:
        add_bots(c, **{"growth-manager": ({}, "ana")})
    send(
        api,
        "POST",
        "groups",
        {"name": "Sales", "add": {"people": ["cara"], "bots": ["growth-manager"]}, "lead": "person:cara"},
    )
    led = call("getUsageLimits", "get", "/api/v2/usage/limits", who="cara-test", reads=["$.pools.groups.*.may_edit"])
    assert led["pools"]["company"] is None and all(g["may_edit"] for g in led["pools"]["groups"].values())

    body = {"json": {"monthly_usd": 40}}
    call("setUsageDefault", "put", "/api/v2/usage/limits", reads=["$.default.monthly_usd"], **body)
    saved = call("setBotUsageLimit", "put", "/api/v2/usage/limits/ops", reads=["$.limit.own_monthly_usd"], **body)
    assert saved["bot"] == "ops" and saved["limit"]["own_monthly_usd"] == 40
    team = call("setTeamUsageLimit", "put", "/api/v2/usage/pools/company", reads=["$.limit.monthly_usd"], **body)
    group = call("setGroupUsageLimit", "put", "/api/v2/usage/pools/groups/eng", reads=["$.limit.percent"], **body)
    assert team["scope"] == "company" and group["scope"] == "group:eng"
    purged = call(
        "purgeAutomaticQueue",
        "post",
        "/api/v2/usage/queues/purge",
        json={"scope": "company"},
        reads=["$.cancelled", "$.kept_people", "$.still_running"],
    )
    assert purged["scope"] == "company"


def test_task_caps_a_cap_set_a_bots_own_ask_and_a_removal_answer_their_declared_shape(api, call):
    """A cap a person sets is applied; a bot's own is a pending OK with no cap applied; a removal's per_day is null."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ana' WHERE bot='assistant'")
        c.execute("UPDATE bot_config SET reports_to='assistant' WHERE bot='ops'")
    as_bot(api, "ops", "ops-test")
    pair = {"sender": "bot:ops", "receiver": "person:ana"}
    set_ = call("setTaskCap", "put", "/api/v2/task-caps", json={**pair, "per_day": 2}, reads=["$.cap"])
    assert set_ == {"cap": {**pair, "per_day": 2}}
    asked = call("setTaskCap", "put", "/api/v2/task-caps", who="ops-test", json={**pair, "per_day": 1})
    assert asked["status"] == "pending" and asked["approval"]
    removal = call("removeTaskCap", "delete", "/api/v2/task-caps", who="ops-test", params=pair)
    assert removal["cap"]["per_day"] is None and removal["status"] == "pending"
    caps = call(
        "getTaskCaps",
        "get",
        "/api/v2/task-caps",
        reads=[f"$.caps[].{k}" for k in ("sender", "receiver", "per_day", "count", "closed")] + ["$.proposals"],
    )
    assert caps["caps"][0]["per_day"] == 2 and [p["per_day"] for p in caps["proposals"]] == [1, None]
    gone = call("removeTaskCap", "delete", "/api/v2/task-caps", params=pair)
    assert gone == {"cap": {**pair, "per_day": None}}


def test_the_labels_list_and_the_changelog_answer_their_declared_shape(api, call):
    created = api.post("/api/v2/tags", json={"key": "launch", "label": "Launch"}, headers=headers())
    assert created.status_code == 200, created.text
    tags = call(
        "listTags",
        "get",
        "/api/v2/tags",
        params={"is_template": "false"},
        reads=[f"$.tags[].{k}" for k in ("id", "key", "label", "is_template", "kind")],
    )
    assert [(t["key"], t["label"], t["is_template"], t["kind"]) for t in tags["tags"]] == [
        ("launch", "Launch", False, ""),
        ("starred", "Starred", False, "builtin"),
    ]
    added = api.post("/api/changelog", json={"title": "Usage filters", "bullets": ["By model."]}, headers=headers())
    assert added.status_code == 200, added.text
    entry_reads = [f"$.entries[].{k}" for k in ("id", "title", "bullets", "shipped_at", "unread", "kind")]
    listed = call(
        "listChangelog",
        "get",
        "/api/v2/changelog",
        params={"kind": "product", "limit": 60, "offset": 0},
        reads=[*entry_reads, "$.next_offset", "$.unread_count", "$.can_add"],
    )
    first = listed["entries"][0]
    assert first["title"] == "Usage filters" and first["unread"] is True
    read = call("markChangelogRead", "post", "/api/v2/changelog/read", json={"ids": [first["id"]]})
    assert read["unread_count"] == listed["unread_count"] - 1


def test_health_its_checks_a_stuck_agent_and_each_computers_session_worktrees_answer_their_declared_shape(
    environment,
):
    """The checks with their fixes, an agent whose computer went quiet with work queued, and a computer's disk row
    with each bot's session worktrees, as an administrator reads them."""
    from backend.enqueue import enqueue_stored

    api = environment()
    runner = enrolled(api)
    add_bot(api, "helper")
    gb = 1024**3
    report = StructuredReadiness.model_validate(
        {
            "schema_version": 1,
            "runtimes": {},
            "bots": {},
            "disk": {"total_bytes": 157 * gb, "free_bytes": 3 * gb},
            "session_worktrees": {"at": "2026-11-27T06:00:00+00:00", "bots": {"helper": {"count": 4, "bytes": gb}}},
        }
    ).model_dump()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (runner, H.now()),
        )
        c.execute("INSERT INTO conversations(id,kind,participants,created_at) VALUES('cv1','chat','[]',?)", (H.now(),))
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at) "
            "VALUES('m1','cv1','human:ana','bot:helper','chat','hi',?)",
            (H.now(),),
        )
        enqueue_stored(c, "m1")
    # Last heard from 20 minutes ago: the queued request is stuck on a quiet computer.
    heartbeat(api, runner, seconds_ago=1200, runtimes=SIGNED_IN)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(report), runner))
    check = checker(api, lambda who=None: signed_in())
    shown = check(
        "getHealth",
        "get",
        "/api/v2/health",
        reads=[
            *(f"$.checks[].{k}" for k in ("id", "label", "status", "summary")),
            *(f"$.checks[].fixes[].{k}" for k in ("label", "href", "tab", "click")),
            *(f"$.stuck[].{k}" for k in ("bot", "name", "reason", "why", "oldest")),
            "$.computers[].id",
            "$.computers[].label",
            *(f"$.computers[].disk.session_worktrees[].{k}" for k in ("bot", "name", "count", "bytes")),
            "$.checked",
            "$.attention",
        ],
    )
    assert any(check["fixes"] for check in shown["checks"])
    assert shown["stuck"] and shown["stuck"][0]["bot"] == "helper"
    (computer,) = shown["computers"]
    assert computer["disk"]["session_worktrees"][0]["count"] == 4


def test_health_a_disk_without_session_worktrees_and_a_bots_redacted_view_answer_their_declared_shape(environment):
    """A computer whose report has a disk but no session worktrees, read by an administrator, and the same computer
    with worktrees read by a bot, which never gets them: both disks are valid answers, so neither may need the
    worktree list."""
    api = environment()
    runner = enrolled(api)
    add_bot(api, "helper")
    gb = 1024**3
    plain = {"schema_version": 1, "runtimes": {}, "bots": {}, "disk": {"total_bytes": 157 * gb, "free_bytes": 3 * gb}}

    def report(**extra):
        return StructuredReadiness.model_validate({**plain, **extra}).model_dump()

    heartbeat(api, runner, seconds_ago=5, runtimes=SIGNED_IN)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(report()), runner))
    check = checker(api, lambda who=None: signed_in(who) if who else signed_in())
    (computer,) = check("getHealth", "get", "/api/v2/health", reads=["$.computers[].disk"])["computers"]
    assert computer["disk"]["total_bytes"] == 157 * gb and "session_worktrees" not in computer["disk"]

    sessions = {"at": "2026-11-27T06:00:00+00:00", "bots": {"helper": {"count": 4, "bytes": gb}}}
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=? WHERE runner_id=?",
            (json.dumps(report(session_worktrees=sessions)), runner),
        )
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES('helper','hermes','x',?,'human:ana')",
            (H.now(),),
        )
    api.app.state.store.settings.test_identities["helper-bot"] = Identity("bot:helper", "bot", agent="hermes")
    seen = check("getHealth", "get", "/api/v2/health", who="helper-bot", reads=["$.computers[].disk"])
    assert seen["audience"] == "bot"
    (computer,) = seen["computers"]
    assert computer["disk"]["free_bytes"] == 3 * gb and "session_worktrees" not in computer["disk"]


def test_the_usage_read_declares_every_filter_it_reads(api):
    """The Usage page narrows by model (and the API by harness, effort, subscription and bots): the handler reads them,
    so the contract lists them and the typed client may send them."""
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    params = {p["name"] for p in document["paths"]["/api/v2/usage"]["get"]["parameters"] if p["in"] == "query"}
    assert {"group", "department", "bot", "bots", "from", "to", "harness", "model", "effort", "subscription"} <= params
