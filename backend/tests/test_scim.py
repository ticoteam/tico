"""The SCIM 2.0 endpoint an identity provider pushes people to (Okta, Entra, JumpCloud)."""

import asyncio
from contextlib import contextmanager
import json
import threading
import uuid

import httpx
import pytest

from backend.tests.helpers.directory import events, roster_of
from backend.tests.helpers.onboarding import OWNER_EMAIL, environment, signed_in  # noqa: F401
from backend.tests.helpers.people_access import person_headers

USER = "urn:ietf:params:scim:schemas:core:2.0:User"
ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


@pytest.fixture
def scim(environment):
    api = environment()
    token = api.post("/api/v2/directory/scim-token", json={}, headers=signed_in()).json()["token"]
    r = api.put("/api/v2/directory", json={"source": "scim", "expected_revision": 0}, headers=signed_in())
    assert r.status_code == 200, r.text
    api.scim_headers = {"Authorization": "Bearer " + token, "Content-Type": "application/scim+json"}
    return api


def call(api, method, path, body=None, headers=None, expected=None, **kw):
    r = api.request(
        method,
        "/scim/v2" + path,
        content=None if body is None else json.dumps(body),
        headers=headers if headers is not None else api.scim_headers,
        **kw,
    )
    if expected:
        assert r.status_code == expected, r.text
    return r


def create(api, email="kim@acme.example", **more):
    body = {
        "schemas": [USER],
        "userName": email,
        "name": {"givenName": "Kim", "familyName": "Lee"},
        "title": "Designer",
        "emails": [{"value": email, "type": "work", "primary": True}],
        "active": True,
        "externalId": "ext-" + email,
        "password": "ignored",
        **more,
    }
    return call(api, "POST", "/Users", body)


def test_auth_is_a_bearer_token_and_the_endpoint_is_off_until_scim_is_the_source(environment):
    api = environment()
    assert api.get("/scim/v2/Users").status_code == 401  # no token at all
    token = api.post("/api/v2/directory/scim-token", json={}, headers=signed_in()).json()["token"]
    assert token.startswith("scim_")
    good = {"Authorization": "Bearer " + token}
    assert api.get("/scim/v2/Users", headers=good).status_code == 401  # source is not scim yet
    api.put("/api/v2/directory", json={"source": "scim", "expected_revision": 0}, headers=signed_in())
    assert api.get("/scim/v2/Users", headers=good).status_code == 200
    r = api.get("/scim/v2/Users", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    # A person's API token or the owner's session is not the SCIM token.
    assert api.get("/scim/v2/Users", headers=person_headers(api, "riley")).status_code == 401
    assert api.get("/scim/v2/Users", headers=signed_in()).status_code == 401
    with api.app.state.store.read() as c:
        assert token not in json.dumps([dict(r) for r in c.execute("SELECT * FROM registry_metadata")])  # hash only
    assert api.post("/api/v2/directory/scim-token", json={}, headers=person_headers(api, "riley")).status_code == 403


def _okta_deactivates_with_a_pathless_patch_and_the_user_stays_listed(scim):
    kim = create(scim).json()
    with scim.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO human_tokens(id,human,label,token_hash,created_at,created_by) VALUES(?,?,?,?,?,?)",
            (uuid.uuid4().hex, kim["id"], "t", "h", "2026-01-01T00:00:00+00:00", "test"),
        )
    body = {"schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]}
    r = call(scim, "PATCH", "/Users/" + kim["id"], body)
    assert r.status_code == 200 and r.json()["active"] is False
    assert roster_of(scim)["kim@acme.example"]["hidden"] is True  # left, not deleted
    with scim.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM human_tokens WHERE human=? AND revoked_at IS NULL", (kim["id"],)
            ).fetchone()[0]
            == 0
        )
    assert call(scim, "GET", "/Users/" + kim["id"]).json()["active"] is False
    call(scim, "PATCH", "/Users/" + kim["id"], body, expected=200)  # replayed: same state, one event
    assert len(events(scim, "directory.person_left")) == 1
    back = call(
        scim,
        "PATCH",
        "/Users/" + kim["id"],
        {"schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": True}}]},
    )
    assert back.json()["active"] is True and roster_of(scim)["kim@acme.example"]["hidden"] is False


def _people_added_by_hand_and_the_owner_cannot_be_deactivated_by_scim(scim):
    hand = scim.post(
        "/api/v2/access/humans", json={"name": "Hand Made", "email": "hand@acme.example"}, headers=signed_in()
    )
    assert hand.status_code == 200
    ids = {p["email"]: p["id"] for p in roster_of(scim).values()}
    off = {"schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]}
    for email in ("hand@acme.example", OWNER_EMAIL):
        r = call(scim, "PATCH", "/Users/" + ids[email], off)
        assert r.status_code == 200 and r.json()["active"] is True  # truthful: nothing changed
    assert not roster_of(scim)[OWNER_EMAIL]["hidden"] and not roster_of(scim)["hand@acme.example"]["hidden"]
    assert call(scim, "POST", "/Users", {"schemas": [USER], "userName": "hand@acme.example"}).status_code == 409


def _a_burst_of_deactivations_stops_at_the_mass_leave_limit(scim):
    revision = scim.get("/api/v2/directory", headers=signed_in()).json()["revision"]
    # Okta's deactivation above already counts as one leave
    scim.put(
        "/api/v2/directory",
        json={"source": "scim", "mass_leave_limit": 3, "expected_revision": revision},
        headers=signed_in(),
    )
    ids = [create(scim, f"u{n}@acme.example").json()["id"] for n in range(3)]
    off = {"schemas": [PATCH], "Operations": [{"op": "replace", "path": "active", "value": False}]}
    assert [call(scim, "PATCH", "/Users/" + i, off).status_code for i in ids] == [200, 200, 429]
    assert call(scim, "PATCH", "/Users/" + ids[2], off).headers["retry-after"] == "3600"
    assert events(scim, "directory.scim_guard") and roster_of(scim)["u2@acme.example"]["hidden"] is False


def test_scim_deactivation_keeps_people_listed_protects_the_owner_and_stops_a_burst(scim):
    # The burst runs last: it lowers the mass-leave limit for the install.
    _people_added_by_hand_and_the_owner_cannot_be_deactivated_by_scim(scim)
    _okta_deactivates_with_a_pathless_patch_and_the_user_stays_listed(scim)
    _a_burst_of_deactivations_stops_at_the_mass_leave_limit(scim)


def test_scim_handlers_run_sqlite_reads_and_writes_off_the_event_loop(scim, monkeypatch):
    store = scim.app.state.store
    orig_read = store.read
    orig_transaction = store.transaction
    recorded: list[tuple[str, int | None]] = []

    @contextmanager
    def tracked_read():
        recorded.append(("read", threading.current_thread().ident))
        with orig_read() as c:
            yield c

    @contextmanager
    def tracked_transaction():
        recorded.append(("transaction", threading.current_thread().ident))
        with orig_transaction() as c:
            yield c

    monkeypatch.setattr(store, "read", tracked_read)
    monkeypatch.setattr(store, "transaction", tracked_transaction)

    async def run():
        loop_thread = threading.current_thread().ident
        transport = httpx.ASGITransport(app=scim.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = scim.scim_headers
            assert (await client.get("/scim/v2/ServiceProviderConfig", headers=h)).status_code == 200
            assert (await client.get("/scim/v2/ResourceTypes", headers=h)).status_code == 200
            assert (await client.get("/scim/v2/Schemas", headers=h)).status_code == 200
            assert (await client.get("/scim/v2/Groups", headers=h)).status_code == 200
            assert (await client.get("/scim/v2/Groups/g1", headers=h)).status_code == 404
            assert (await client.post("/scim/v2/Groups", headers=h, content="{}")).status_code == 501
            assert (await client.get("/scim/v2/Users", headers=h)).status_code == 200

            body = {
                "schemas": [USER],
                "userName": "sam@acme.example",
                "name": {"givenName": "Sam", "familyName": "Ng"},
                "title": "Engineer",
                "active": True,
                "externalId": "ext-sam",
            }
            created = await client.post("/scim/v2/Users", headers=h, content=json.dumps(body))
            assert created.status_code == 201, created.text
            uid = created.json()["id"]

            fetched = await client.get(f"/scim/v2/Users/{uid}", headers=h)
            assert fetched.status_code == 200 and fetched.json()["userName"] == "sam@acme.example"

            replaced = await client.put(
                f"/scim/v2/Users/{uid}", headers=h, content=json.dumps({**body, "title": "Staff Engineer"})
            )
            assert replaced.status_code == 200 and replaced.json()["title"] == "Staff Engineer"

            patched = await client.patch(
                f"/scim/v2/Users/{uid}",
                headers=h,
                content=json.dumps(
                    {"schemas": [PATCH], "Operations": [{"op": "replace", "path": "title", "value": "Principal"}]}
                ),
            )
            assert patched.status_code == 200 and patched.json()["title"] == "Principal"

            deleted = await client.delete(f"/scim/v2/Users/{uid}", headers=h)
            assert deleted.status_code == 204
        return loop_thread

    loop_thread = asyncio.run(run())
    ops = {op for op, _ in recorded}
    assert ops == {"read", "transaction"}
    assert all(tid != loop_thread for _, tid in recorded), f"SQLite ran on event loop thread {loop_thread}: {recorded}"


def test_scim_concurrent_title_patch_cannot_reactivate_deactivated_user(scim, monkeypatch):
    pat = create(scim, "pat@acme.example").json()
    store = scim.app.state.store
    orig_transaction = store.transaction
    title_at_tx = threading.Event()
    release_title = threading.Event()
    parked_once = False

    @contextmanager
    def gated_transaction():
        nonlocal parked_once
        if not parked_once:
            parked_once = True
            title_at_tx.set()
            assert release_title.wait(5)
        with orig_transaction() as c:
            yield c

    monkeypatch.setattr(store, "transaction", gated_transaction)

    async def run():
        transport = httpx.ASGITransport(app=scim.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = scim.scim_headers
            title_task = asyncio.create_task(
                client.patch(
                    f"/scim/v2/Users/{pat['id']}",
                    headers=h,
                    content=json.dumps(
                        {"schemas": [PATCH], "Operations": [{"op": "replace", "path": "title", "value": "Staff"}]}
                    ),
                )
            )
            assert await asyncio.to_thread(title_at_tx.wait, 5)

            deactivate = await client.patch(
                f"/scim/v2/Users/{pat['id']}",
                headers=h,
                content=json.dumps(
                    {"schemas": [PATCH], "Operations": [{"op": "replace", "path": "active", "value": False}]}
                ),
            )
            assert deactivate.status_code == 200 and deactivate.json()["active"] is False

            release_title.set()
            title_resp = await title_task
            assert title_resp.status_code == 200
            assert title_resp.json()["active"] is False

    asyncio.run(run())
    person = roster_of(scim)["pat@acme.example"]
    assert person["hidden"] is True


def test_scim_concurrent_create_enforces_uniqueness_atomically(scim, monkeypatch):
    store = scim.app.state.store
    orig_transaction = store.transaction
    first_at_tx = threading.Event()
    release_first = threading.Event()
    parked_once = False

    @contextmanager
    def gated_transaction():
        nonlocal parked_once
        if not parked_once:
            parked_once = True
            first_at_tx.set()
            assert release_first.wait(5)
        with orig_transaction() as c:
            yield c

    monkeypatch.setattr(store, "transaction", gated_transaction)

    body = json.dumps(
        {
            "schemas": [USER],
            "userName": "dup@acme.example",
            "name": {"givenName": "Dup", "familyName": "User"},
            "active": True,
        }
    )

    async def run():
        transport = httpx.ASGITransport(app=scim.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = scim.scim_headers
            first = asyncio.create_task(client.post("/scim/v2/Users", headers=h, content=body))
            assert await asyncio.to_thread(first_at_tx.wait, 5)

            second = await client.post("/scim/v2/Users", headers=h, content=body)
            assert second.status_code == 201, second.text

            release_first.set()
            first_resp = await first
            assert first_resp.status_code == 409
            assert first_resp.json()["scimType"] == "uniqueness"

    asyncio.run(run())
    with store.read() as c:
        matches = [p for p in c.execute("SELECT email FROM humans WHERE email='dup@acme.example'").fetchall()]
        assert len(matches) == 1
