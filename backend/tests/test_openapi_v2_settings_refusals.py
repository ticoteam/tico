"""Every route the web app's Settings queries call (web/src/features/settings/queries.ts) publishes each refusal it
gives: called as a teammate who is not an admin, as a bot, and as the owner on an id that is not there, each answer is
a success or a status the operation declares, with a body that answers that status's schema. A refusal the contract
leaves out fails here, though the route itself works."""

import pytest

from backend.tests.helpers.api import headers
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.task_caps import as_bot

KEY = "sk-ant-api03-" + "k" * 40
ACCESS = {"see": {"everyone": True}, "read": {"everyone": True}, "write": {"everyone": True}, "revision": 1}
# (operation, method, path, body) for each call the Settings queries make; `{x}` is a real id, `{missing}` none.
CALLS = [
    ("removePerson", "delete", "/api/v2/humans/{person}", None),
    ("removeModelSubscription", "delete", "/api/v2/model-subscriptions/{plan}?confirm=true", None),
    ("removeTaskCap", "delete", "/api/v2/task-caps?sender=bot:{bot}&receiver=bot:cpo", None),
    ("getAssistantOkSettings", "get", "/api/v2/assistant/settings", None),
    ("listBots", "get", "/api/v2/bots?include_archived=1", None),
    ("getBotAccess", "get", "/api/v2/bots/{bot}/access", None),
    ("listChangelog", "get", "/api/v2/changelog", None),
    ("getCloudMachineSupport", "get", "/api/v2/cloud-machines/support", None),
    ("getDirectorySync", "get", "/api/v2/directory", None),
    ("previewProductRepository", "get", "/api/v2/github/product-repos/preview?name=web", None),
    ("getHealth", "get", "/api/v2/health", None),
    ("listMyTokens", "get", "/api/v2/me/tokens", None),
    ("listModels", "get", "/api/v2/models", None),
    ("listModelSubscriptions", "get", "/api/v2/model-subscriptions", None),
    ("getPlanExit", "get", "/api/v2/model-subscriptions/plan-exits/{person}", None),
    ("listRepositories", "get", "/api/v2/repositories", None),
    ("getScreening", "get", "/api/v2/screening", None),
    ("getSleepWhenIdle", "get", "/api/v2/sleep", None),
    ("listTags", "get", "/api/v2/tags", None),
    ("getTaskCaps", "get", "/api/v2/task-caps", None),
    ("getUsage", "get", "/api/v2/usage?days=7&bots={bot}", None),
    ("getUsageLimits", "get", "/api/v2/usage/limits", None),
    ("setAssistantOkSettings", "post", "/api/v2/assistant/settings", {"gives_oks": True}),
    ("setBotTaskModel", "post", "/api/v2/bots/{bot}/task-model", {"task_model": None, "expected_revision": 1}),
    ("markChangelogRead", "post", "/api/v2/changelog/read", {"ids": []}),
    ("renameComputer", "post", "/api/v2/computers/{computer}/label", {"label": "Office"}),
    ("previewDirectorySync", "post", "/api/v2/directory/preview", {}),
    ("createDirectoryScimToken", "post", "/api/v2/directory/scim-token", {}),
    ("runDirectorySync", "post", "/api/v2/directory/sync", {}),
    (
        "createProductRepository",
        "post",
        "/api/v2/github/product-repos",
        {"org": "Acme", "name": "web", "visibility": "private", "auto_init": False, "confirmed": True},
    ),
    ("updatePerson", "post", "/api/v2/humans/{person}", {"email_digest": False}),
    ("createMyToken", "post", "/api/v2/me/tokens", {"label": "CI"}),
    ("revokeMyToken", "post", "/api/v2/me/tokens/{token}/revoke", {}),
    (
        "addModelSubscription",
        "post",
        "/api/v2/model-subscriptions",
        {"kind": "anthropic_key", "secret": KEY, "name": "K"},
    ),
    ("changeModelSubscription", "post", "/api/v2/model-subscriptions/{plan}", {"name": "Renamed"}),
    ("refreshRepositories", "post", "/api/v2/repositories/refresh", None),
    ("setSleepWhenIdle", "post", "/api/v2/sleep", {"hours": 2}),
    ("purgeAutomaticQueue", "post", "/api/v2/usage/queues/purge", {"scope": "group:{group}"}),
    ("setBotAccess", "put", "/api/v2/bots/{bot}/access", ACCESS),
    ("setCloudMachineSupport", "put", "/api/v2/cloud-machines/support", {"on": False}),
    ("saveDirectorySync", "put", "/api/v2/directory", {"source": ""}),
    ("setPlanExit", "put", "/api/v2/model-subscriptions/plan-exits/{person}", {"runner_id": "{computer}"}),
    ("updateRepository", "put", "/api/v2/repositories/{repo}", {"enabled": True}),
    ("setRepositoryDefaults", "put", "/api/v2/repositories/settings", {"new_bot_default": "read"}),
    ("setScreening", "put", "/api/v2/screening", {"mail": "warn"}),
    ("setTaskCap", "put", "/api/v2/task-caps", {"sender": "bot:{bot}", "receiver": "bot:cpo", "per_day": 1}),
    ("setUsageDefault", "put", "/api/v2/usage/limits", {"monthly_usd": 100}),
    ("setBotUsageLimit", "put", "/api/v2/usage/limits/{bot}", {"monthly_usd": 10}),
    ("setTeamUsageLimit", "put", "/api/v2/usage/pools/company", {"monthly_usd": 100}),
    ("setGroupUsageLimit", "put", "/api/v2/usage/pools/groups/{group}", {"monthly_usd": 10}),
]
REAL = {
    "person": "ben",
    "plan": "plan",
    "bot": "ops",
    "computer": "box",
    "token": "tok",
    "repo": "Acme/web",
    "group": "desk",
}
MISSING = {k: "nobody" for k in REAL} | {"repo": "Acme/nobody"}


def _fill(value, ids):
    if isinstance(value, str):
        for k, v in ids.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, dict):
        return {k: _fill(v, ids) for k, v in value.items()}
    return value


@pytest.fixture
def answers(api):
    as_bot(api, "ops", "ops-bot")
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}
    sent = iter(range(10000))

    def call(operation, method, path, body, who, ids):
        sent_headers = headers(who) | {"Idempotency-Key": f"sweep-{next(sent)}"}
        kw = {} if body is None else {"json": _fill(body, ids)}
        response = api.request(method.upper(), _fill(path, ids), headers=sent_headers, **kw)
        if response.status_code < 300:
            return None
        declared = by_id[operation]["responses"].get(str(response.status_code))
        code = (
            (response.json().get("error") or {}).get("code")
            if response.headers.get("content-type", "").startswith("application/json")
            else None
        )
        if declared is None:
            return f"{operation} as {who}: {response.status_code} {code} is not declared"
        problem = conforms(response.json(), declared["content"]["application/json"]["schema"], document)
        return f"{operation} as {who}: {response.status_code} {code}: {problem}" if problem else None

    return call


@pytest.mark.parametrize("who,ids", [("cara-test", REAL), ("ops-bot", REAL), ("ana-test", MISSING)])
def test_each_settings_call_publishes_the_refusals_it_gives(api, answers, who, ids):
    found = [answers(op, method, path, body, who, ids) for op, method, path, body in CALLS]
    missing = [f for f in found if f]
    assert missing == [], "\n".join(missing)
