"""Runner reports and overflow machines for scheduler tests."""

from backend import cloud_machines, compute_pool, execution, providers
from backend.tests.helpers.api import assign, claim, get, post
from backend.tests.helpers.model_subscriptions import on

PREP = "runners/assignments?burst=true"
SWITCH = "settings/burst-rehome"


def heartbeat(
    api,
    runner,
    entry=None,
    *,
    runtime="codex",
    signed_in=True,
    capable=True,
    worktrees=False,
    bots=None,
    lease=False,
    revision=None,
):
    config = entry["config"] if entry else {}
    runtime = config.get("runtime", runtime)
    harness = config.get("harness", runtime)
    installed = {"installed": True, "authenticated": "ready"}
    manifest = {"claude": "claude-code"}.get(harness, harness)
    runtimes = {"pi": installed, runtime: {**installed, "authenticated": "ready" if signed_in else "missing"}}
    bot = {
        "ready": signed_in,
        "runtime": runtime,
        "harness": harness,
        "published": True,
        "repository_present": True,
        "configuration_valid": True,
    }
    if entry:
        bot["burst_preparation"] = entry["burst_preparation"]
    if revision:
        bot["repository_revision"] = revision
    body = {
        "version": "test",
        "platform": "test",
        "capabilities": ["attempt_credentials_v1", execution.FRESH_SESSION]
        + (["burst_preparation_v1"] if capable else [])
        + ([compute_pool.LEASE] if lease else []),
        "readiness": {
            "schema_version": 1,
            "isolated": True,
            "runtimes": runtimes,
            "harnesses": {"pi": installed, manifest: installed},
            "bots": bots if bots is not None else {entry["bot"] if entry else "ops": bot},
            "worktrees": worktrees,
        },
    }
    post(api, "runners/heartbeat", body, token=runner["token"])
    return body


def machine(api, key):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO cloud_machines(bot,machine_id,state,placement,heartbeat_at,ttl_s) "
            "VALUES(?,?,'running','own',?,300)",
            (key, key, cloud_machines.now()),
        )
        code = cloud_machines.mint(c, key, "ana")
    result = post(api, "runners/enroll", {"code": code, "label": key, "platform": "test"})
    heartbeat(api, result)
    return result


def prepare(api, burst):
    (entry,) = get(api, PREP, token=burst["token"])
    heartbeat(api, burst, entry)
    return entry


def saturate_base(api, store, base):
    on(api, "finance", "codex", providers.recommended("openai", "codex"))
    assign(api, base, "finance")
    report = heartbeat(api, base, runtime="pi")["readiness"]["bots"]["ops"]
    heartbeat(api, base, runtime="pi", bots={"ops": report, "finance": {**report, "runtime": "codex"}})
    with store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=1 WHERE id=?", (base["runner_id"],))
    post(api, "chat/finance", {"text": "Occupy the Base slot"})
    turn = claim(api, base, "finance")
    assert turn
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "base"}, base["token"])
