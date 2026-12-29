"""Model keys given to computers, as tests seed them: computers that report which key they sign in with, and keys
kept for computers before they became subscriptions, as every database since holds them: a Settings > Providers
subscription that points at the key's vault row, given to the computers that ran on it."""

import json
import uuid

from backend import model_subscriptions as MS
from backend.tests.helpers.computer_signin import store, vault
from backend.tests.helpers.onboarding import signed_in


CAPABLE = ["model_sign_out_v1", "model_keys_v1"]
SHARED = "sk-team-key-0123456789"
# A key's variable -> (subscription kind, the runtime it signs in).
KINDS = {
    "OPENAI_API_KEY": ("openai_key", "codex"),
    "ANTHROPIC_API_KEY": ("anthropic_key", "claude"),
    "CLAUDE_CODE_OAUTH_TOKEN": ("claude_token", "claude"),
}


def kept(c, cid, runner_ids=(), name=None):
    """Vault credential `cid` as a subscription that points at it, given to `runner_ids`. The subscription's id."""
    cred = c.execute("SELECT name,env,preview,created_by,created_at FROM credentials WHERE id=?", (cid,)).fetchone()
    kind, runtime = KINDS[cred["env"]]
    sid = uuid.uuid4().hex
    c.execute(
        "INSERT INTO model_subscriptions(id,name,kind,sealed,preview,added_by,owner_id,created_at,updated_at,"
        "credential_at,credential_id) VALUES(?,?,?,'',?,?,'',?,?,?,?)",
        (
            sid,
            name or cred["name"],
            kind,
            cred["preview"] or "",
            cred["created_by"],
            cred["created_at"],
            cred["created_at"],
            cred["created_at"],
            cid,
        ),
    )
    for runner_id in runner_ids:
        MS._set(c, runner_id, runtime, sid, cred["created_by"])
    return sid


def _reported_shared(readiness, runtime, env):
    try:
        key = (json.loads(readiness or "{}").get("runtimes") or {}).get(runtime, {}).get("key") or {}
    except (ValueError, AttributeError):
        return False
    return key.get("source") == "shared" and key.get("name") == env


def shared_before(api, *cids):
    """Keys shared with every computer in Credentials before keys became subscriptions (the team OpenAI key SHARED
    when none are named), as they are held since: given to each computer enrolled now that reported signing in with
    it. The first credential's id."""
    cids = cids or (store(api, "OPENAI_API_KEY", SHARED),)
    with api.app.state.store.transaction() as c:
        runners = c.execute("SELECT id,readiness FROM runners_with_state WHERE revoked_at IS NULL").fetchall()
        for cid in cids:
            env = c.execute("SELECT env FROM credentials WHERE id=?", (cid,)).fetchone()[0]
            runtime = KINDS[env][1]
            kept(c, cid, [r["id"] for r in runners if _reported_shared(r["readiness"], runtime, env)])
    return cids[0]


def computer(api, label, operator="morgan", source=None, capabilities=CAPABLE, beat=True, **key):
    """An enrolled computer; `source` is the key it reports signing Codex in with ("shared", "terminal", ...), or
    `runtime` with key `name`."""
    code = api.post("/api/v2/enrollments", json={"operator": operator}, headers=signed_in()).json()["code"]
    made = api.post("/api/v2/runners/enroll", json={"code": code, "label": label, "platform": "linux"}).json()
    if beat:
        heartbeat(api, made["token"], source, capabilities, **key)
    return made


def heartbeat(api, token, source=None, capabilities=CAPABLE, runtime="codex", name="OPENAI_API_KEY"):
    row = {"installed": True, "authenticated": "ready" if source else "missing"}
    if source:
        row["key"] = {"name": name, "source": source}
    r = api.post(
        "/api/v2/runners/heartbeat",
        headers={"Authorization": "Bearer " + token, "Idempotency-Key": uuid.uuid4().hex},
        json={
            "version": "test",
            "platform": "linux",
            "capabilities": capabilities,
            "readiness": {"schema_version": 1, "runtimes": {runtime: row}, "bots": {}},
        },
    )
    assert r.status_code == 200, r.text


def call(api, method, path, body=None, who=None, expected=200):
    r = api.request(method, "/api/v2/" + path, json=body, headers=who or signed_in())
    assert r.status_code == expected, r.text
    return r.json()


def fetch(api, machine, login="", runtime="codex"):
    params = {"runtime": runtime, **({"login": login} if login else {})}
    r = api.get(
        "/api/v2/runner-model-credentials", params=params, headers={"Authorization": "Bearer " + machine["token"]}
    )
    assert r.status_code == 200, r.text
    return r.json()


def listed(api, machine, who=None):
    return next(m for m in call(api, "GET", "operations", who=who)["computers"] if m["id"] == machine["runner_id"])


def setup(environment):
    api = environment()
    vault(api)
    return api
