"""The answers the web app's Settings queries read on the account and security routes declare
(backend/api_schemas/session.py, team_chart.py, screening.py, team.py, computers.py, sleep_when_idle.py, assistant.py),
checked against what the routes return: each route the typed web client calls (web/src/features/settings/queries.ts)
answers its declared shape with data in every list and each conditional part in place, and each field the web reads
from it is declared."""

import json
import re

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from backend import directory_sources, screening, sleep_idle
from backend.store import H, encode
from backend.tests.helpers.api import headers, post, runner
from backend.tests.helpers.onboarding import OWNER_EMAIL, environment, signed_in  # noqa: F401 - fixture
from backend.tests.helpers.openapi_v2 import conforms, refused, undeclared
from backend.tests.helpers.people_access import call as people_call


def checker(api, signed=headers):
    document = api.get("/api/v2/openapi.json", headers=signed()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, sent=None, reads=(), **kw):
        """`reads`: the fields the web reads (a path with [] for any item), each declared, not let through an open
        object untyped."""
        response = getattr(api, method)(path, headers=sent or signed(), **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = {re.sub(r"\[\d+\]", "[]", f) for f in undeclared(response.json(), schema, document)}
        assert loose == set(), (operation, sorted(loose))
        missing = [r for r in reads if not _named(schema, r, document)]
        assert missing == [], (operation, missing)
        return response.json()

    return check


def _named(schema, path, document):
    """Whether the schema names every step of `path` (`$.a[].b`), following $ref, items and oneOf/anyOf."""

    def resolve(s):
        while "$ref" in s:
            s = document["components"]["schemas"][s["$ref"].rsplit("/", 1)[1]]
        return s

    level = [schema]
    for token in re.findall(r"\.(\w+)|\[\]", path):
        nxt = []
        for s in level:
            s = resolve(s)
            for branch in [s] + s.get("oneOf", []) + s.get("anyOf", []):
                branch = resolve(branch)
                if not token and "items" in branch:
                    nxt.append(branch["items"])
                elif token in branch.get("properties", {}):
                    nxt.append(branch["properties"][token])
        if not nxt:
            return False
        level = nxt
    return True


@pytest.fixture
def call(api):
    return checker(api)


def test_personal_tokens_list_mint_and_revoke_answer_their_declared_shape(api, call):
    """A used, a revoked and a live token in the list: each nullable time is null or a time, never missing."""
    api.app.state.auth.bot_admins = {"ben@acme.example"}
    minted = call(
        "createMyToken",
        "post",
        "/api/v2/me/tokens",
        sent=headers("ben-test"),
        json={"label": "laptop script", "expires_in_days": 30},
        reads=["$.id", "$.token", "$.label", "$.expires_at"],
    )
    other = post(api, "me/tokens", {"label": "old"}, token="ben-test")
    assert api.get("/api/v2/me", headers=headers(minted["token"])).status_code == 200  # last_used_at is set
    revoked = call(
        "revokeMyToken", "post", f"/api/v2/me/tokens/{other['id']}/revoke", sent=headers("ben-test"), json={}
    )
    assert revoked == {"id": other["id"], "revoked": True}
    listed = call(
        "listMyTokens",
        "get",
        "/api/v2/me/tokens",
        sent=headers("ben-test"),
        reads=["$.can_create"]
        + [f"$.tokens[].{k}" for k in ("id", "label", "created_at", "last_used_at", "expires_at", "revoked_at")],
    )
    rows = {t["id"]: t for t in listed["tokens"]}
    assert rows[other["id"]]["revoked_at"] and rows[minted["id"]]["revoked_at"] is None
    assert rows[minted["id"]]["last_used_at"] and rows[other["id"]]["last_used_at"] is None


def test_a_person_edit_answers_the_whole_profile(api, call):
    """Every profile field is always sent (backend/people.py profile), so each is required."""
    pid = "ben"
    shown = call(
        "updatePerson",
        "post",
        f"/api/v2/humans/{pid}",
        json={"notify_browser": True, "email_digest": False},
        reads=["$.notify_browser", "$.email_digest"],
    )
    assert shown["notify_browser"] is True and shown["email_digest"] is False and shown["bot"] is None
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    assert sorted(document["components"]["schemas"]["PersonProfile"]["required"]) == sorted(shown)


def test_screening_answers_each_door_and_the_recent_holds(api, call):
    tid = post(api, "tasks", {"owner": "ops", "title": "Webhook item", "body": "x"})["id"]
    with api.app.state.store.transaction() as c:
        held = screening.verdict("hold", 0.97, "instruction_override", [], "model", "orders the reader", label="x")
        warned = screening.verdict("warn", None, None, ["secret_exfiltration"], "patterns", "asks for keys")
        screening.note(c, held, "webhook", tid, bot="ops")
        screening.note(c, warned, "mail", "")
    reads = ["$.modes.webhook", "$.layers.patterns", "$.layers.model", "$.sources[].id", "$.sources[].name"] + [
        f"$.recent[].{k}" for k in ("at", "action", "source", "score", "task")
    ]
    view = call("getScreening", "get", "/api/v2/screening", reads=reads)
    assert {r["action"] for r in view["recent"]} == {"held", "warned"}
    assert {r["task"] for r in view["recent"]} == {tid, None} and None in {r["score"] for r in view["recent"]}
    saved = call("setScreening", "put", "/api/v2/screening", json={"mail": "hold", "model": False}, reads=reads)
    assert saved["modes"]["mail"] == "warn" and saved["layers"]["model"] is False


def test_screening_read_and_saved_by_a_teammate_who_is_not_an_admin_is_a_refusal_the_contract_publishes(api):
    """Screening is for an owner or an admin: anyone else gets 403 on both the read and the save, as declared."""
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    seen = api.get("/api/v2/screening", headers=headers("cara-test"))
    refused(document, "getScreening", seen, 403, "forbidden")
    saved = api.put(
        "/api/v2/screening", json={"mail": "warn"}, headers=headers("cara-test") | {"Idempotency-Key": "s1"}
    )
    refused(document, "setScreening", saved, 403, "forbidden")


def test_assistant_oks_cloud_support_and_a_computer_rename_answer_their_declared_shape(api, call):
    read = ["$.gives_oks", "$.may_change"]
    assert call("getAssistantOkSettings", "get", "/api/v2/assistant/settings", reads=read)["may_change"] is True
    call("setAssistantOkSettings", "post", "/api/v2/assistant/settings", json={"gives_oks": True}, reads=read)
    off = call("getCloudMachineSupport", "get", "/api/v2/cloud-machines/support", reads=["$.on", "$.machines"])
    assert off == {"available": False, "on": None, "machines": []}  # HQ's branch: test_cloud_machine_support
    rid = runner(api, label="Test Mac")["runner_id"]
    renamed = call("renameComputer", "post", f"/api/v2/computers/{rid}/label", json={"label": " Studio "})
    assert renamed == {"label": "Studio"}


def test_sleep_when_idle_answers_its_last_request_and_what_keeps_it_awake(api, call):
    reads = [f"$.sleep.{k}" for k in ("hosted", "managed", "hours", "runners", "blocker", "active")]
    before = call("getSleepWhenIdle", "get", "/api/v2/sleep", reads=reads)["sleep"]
    assert before["last_request"] is None and before["blocker"] == ""
    changed = call("setSleepWhenIdle", "post", "/api/v2/sleep", json={"runners": False}, reads=reads)
    assert changed["sleep"]["runners"] is False  # off: no Gateway needed
    with api.app.state.store.transaction() as c:
        sleep_idle.save(
            c,
            hours=2,
            changed_at=H.now(),
            hosted=1,
            last_request_at=sleep_idle.now() - 60,
            last_result="asleep",
            last_wake_at="2026-11-30T09:00:00Z",
        )
    runner(api)  # an online computer keeps the server awake
    shown = call("getSleepWhenIdle", "get", "/api/v2/sleep", reads=reads + ["$.sleep.last_request.result"])["sleep"]
    assert shown["last_request"]["result"] == "asleep" and shown["blocker"] != ""


# ---------------------------------------------------------------------------- directory sync and removing a person

KEY = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    .decode()
)
ACCOUNT = {
    "client_email": "tico@proj.iam.gserviceaccount.com",
    "private_key": KEY,
    "token_uri": "https://oauth2.googleapis.com/token",
    "type": "service_account",
}


def guser(email, name, **more):
    return {
        "id": "g-" + email.split("@")[0],
        "primaryEmail": email,
        "name": {"fullName": name},
        "orgUnitPath": "/",
    } | more


@pytest.fixture
def google(environment, monkeypatch):
    state = {"users": [], "refuse": False}

    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "g-token"})
        if request.url.path.endswith("/users"):
            if state["refuse"]:
                return httpx.Response(403, json={"error": {"message": "Not authorized"}})
            return httpx.Response(200, json={"users": state["users"]})
        return httpx.Response(404, json={})

    monkeypatch.setattr(directory_sources, "TRANSPORT", httpx.MockTransport(handler))
    return environment(), state


def test_directory_sync_answers_every_kind_of_plan_row_and_each_last_sync(google):
    """One plan with a row of each kind (an add, an update, a restore, a leave, the owner protected, a skipped
    duplicate), and `last` after a held, an applied and a failed sync."""
    api, state = google
    call = checker(api, signed_in)
    plan_reads = [
        f"$.plan.{kind}[].{field}"
        for kind in ("adds", "updates", "restores", "leaves", "protected", "skipped")
        for field in ("email",)
    ] + ["$.plan.hash", "$.plan.leaves[].name", "$.plan.leaves[].reason", "$.plan.skipped[].reason"]
    last_reads = [f"$.last.{k}" for k in ("at", "ok", "error", "held")]
    body = {
        "source": "google",
        "filter": {},
        "expected_revision": 0,
        "credentials": {"service_account_json": json.dumps(ACCOUNT), "admin_email": "admin@acme.example"},
    }
    call("saveDirectorySync", "put", "/api/v2/directory", json=body)
    call("createDirectoryScimToken", "post", "/api/v2/directory/scim-token", json={})
    state["users"] = [guser("ana@acme.example", "Ana Rivera"), guser("dev@acme.example", "Dev Patel")]
    state["users"] += [guser("fay@acme.example", "Fay Moss"), guser(OWNER_EMAIL, "Morgan Reed")]
    first = call("previewDirectorySync", "post", "/api/v2/directory/preview", json={}, reads=plan_reads)
    held = call("runDirectorySync", "post", "/api/v2/directory/sync", json={}, reads=plan_reads)
    assert held["applied"] is False
    view = call("getDirectorySync", "get", "/api/v2/directory", reads=last_reads)
    assert view["last"]["held"] is True
    confirm = {"confirm": True, "plan_hash": first["plan"]["hash"]}
    assert call("runDirectorySync", "post", "/api/v2/directory/sync", json=confirm)["applied"] is True
    state["users"][1] = guser("dev@acme.example", "Dev Patel", suspended=True)
    assert call("runDirectorySync", "post", "/api/v2/directory/sync", json={})["done"]["leaves"] == 1
    assert call("getDirectorySync", "get", "/api/v2/directory", reads=last_reads)["last"]["held"] is False
    with api.app.state.store.transaction() as c:  # the owner as the directory's own, so a sync would mark them left
        from backend.views import roster

        people = roster(c)
        people["people"] = [p | {"directory": "google"} if p["email"] == OWNER_EMAIL else p for p in people["people"]]
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(people),))
    state["users"] = [
        guser("ana@acme.example", "Ana Rivera", organizations=[{"title": "Head of Sales"}]),  # updates
        guser("dev@acme.example", "Dev Patel"),  # restores
        guser("eve@acme.example", "Eve Lind"),  # adds
        guser("eve@acme.example", "Eve Lind"),  # skipped: listed twice
        guser(OWNER_EMAIL, "Morgan Reed", suspended=True),  # protected
    ]  # fay is gone: leaves
    plan = call("previewDirectorySync", "post", "/api/v2/directory/preview", json={}, reads=plan_reads)["plan"]
    assert all(plan[k] for k in ("adds", "updates", "restores", "leaves", "protected", "skipped")), plan
    assert plan["updates"][0]["changes"]["title"] == ["", "Head of Sales"]
    state["refuse"] = True
    assert api.post("/api/v2/directory/sync", json={}, headers=signed_in()).status_code >= 400
    failed = call("getDirectorySync", "get", "/api/v2/directory", reads=last_reads)["last"]
    assert failed["ok"] is False and failed["error"]


def test_removing_a_left_person_answers_its_declared_shape(environment):
    api = environment()
    call = checker(api, signed_in)
    pid = people_call(api, "POST", "/humans", {"name": "E2E Tester", "email": "e2e-tester@acme.example"})["person"]
    left = call("updatePerson", "post", f"/api/v2/humans/{pid}", json={"left": True})
    assert left["id"] == pid
    assert call("removePerson", "delete", f"/api/v2/humans/{pid}") == {"person": pid, "removed": True}


def test_removing_a_person_not_marked_left_is_a_refusal_the_contract_publishes(environment):
    """Someone still active cannot be removed: 409 not_removable, declared beside has_history."""
    api = environment()
    pid = people_call(api, "POST", "/humans", {"name": "E2E Tester", "email": "e2e-tester@acme.example"})["person"]
    document = api.get("/api/v2/openapi.json", headers=signed_in()).json()
    kept = api.delete(f"/api/v2/humans/{pid}", headers=signed_in())
    error = refused(document, "removePerson", kept, 409, "not_removable")
    assert error["detail"] == "Mark them as left first"
