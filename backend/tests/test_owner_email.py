"""The owner changes their own sign-in email in place: the same person, every copy at once, audited."""

import json
import shutil
import threading
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from backend import access as Access
from backend import manage
from backend import routines
from backend import views
from backend.app import create_app
from backend.auth import Identity
from backend.config import Settings
from backend.store import H, encode
from backend.tests.helpers.onboarding import (
    ASSISTANT_AGENT,
    ASSISTANT_CARD,
    AGENT_OPS_CARD,
    COMPANY,
    OWNER_EMAIL,
    PEOPLE,
    SALES_CARD,
    SEED,
    SUPPORT_AGENT,
    SUPPORT_CARD,
    TOKEN,
    environment,
    signed_in,
    write_catalog,
)
from backend.tests.helpers.people_access import HeaderProxy, call, person_headers, view
from backend import bot_settings as BS

NEW = "morgan@new.example"

CARDS = [(ASSISTANT_CARD, ASSISTANT_AGENT), (AGENT_OPS_CARD, ""), (SUPPORT_CARD, SUPPORT_AGENT), (SALES_CARD, "")]


def _settings(root: Path) -> Settings:
    return Settings(
        db_path=root / "hub.db",
        registry_dir=root / "registry",
        catalog_dir=root / "catalog",
        local_owner_token_file=root / "token",
        **{"owner_email": OWNER_EMAIL, "enabled_providers": ("openai",), **COMPANY},
    )


def _seed(client):
    """The same seeding test_onboarding.environment does for a default environment, written once into the boot."""
    with client.app.state.store.transaction() as c:
        H.sync_registry(c, SEED, PEOPLE)
        c.execute("INSERT INTO registry_metadata VALUES('people',?)", (encode(PEOPLE),))
        for slug, config in SEED.items():
            c.execute("INSERT INTO bot_config(bot,owner_id,repo) VALUES(?,?,?)", (slug, "morgan", "emp-" + slug))
            BS.write(c, slug, config)


@pytest.fixture(scope="module")
def booted(tmp_path_factory) -> Path:
    """One initialized, seeded hub for the module: each test copies this directory (the boot is the slow part)."""
    root = tmp_path_factory.mktemp("owner-email")
    (root / "registry").mkdir()
    (root / "registry" / "hub-access.yaml").write_text(yaml.safe_dump({"bot_admins": ["riley@acme.example"]}))
    (root / "token").write_text(TOKEN)
    (root / "token").chmod(0o600)
    write_catalog(root / "catalog", CARDS)
    with TestClient(create_app(_settings(root))) as client:
        _seed(client)
    return root


@pytest.fixture
def environment(tmp_path, booted):
    """A signed-in loopback environment seeded like test_onboarding.environment's default, from a copy of the boot."""
    clients = []

    def build():
        root = tmp_path / ("env-%d" % len(clients))
        shutil.copytree(booted, root)
        client = TestClient(create_app(_settings(root)))
        client.__enter__()
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.__exit__(None, None, None)


def change(api, email, headers=None, expected=200, again=None, revision=None):
    body = {
        "email": email,
        "confirm_email": email if again is None else again,
        "confirm": True,
        "expected_revision": view(api)["owner"]["revision"] if revision is None else revision,
    }
    return call(api, "POST", "/owner/email", body, headers, expected)


def state(api):
    """Every place the owner's address lives, plus what the change must not touch."""
    with api.app.state.store.read() as c:
        return {
            "humans": {r["id"]: r["email"] for r in c.execute("SELECT id,email FROM humans")},
            "roster": {p["id"]: p["email"] for p in Access._load_json(c, "people")["people"]},
            "owner": Access._load_json(c, Access.OWNER),
            "access": Access._load_json(c, Access.ACCESS),
            "events": [
                dict(r)
                for r in c.execute(
                    "SELECT created_at,actor,target,detail FROM events WHERE action='owner.email_changed'"
                )
            ],
            "joined": c.execute("SELECT count(*) FROM events WHERE action='person.joined'").fetchone()[0],
        }


def owner_on_the_lists(api):
    """Put the owner's address on the allow list and the Admins too, so the test sees both move."""
    with api.app.state.store.transaction() as c:
        stored = Access._load_json(c, Access.ACCESS)
        Access._store(
            c,
            Access.ACCESS,
            {
                **stored,
                "allowed": [OWNER_EMAIL, "sam@partner.example"],
                "allowed_domains": ["acme.example"],
                "admins": ["riley@acme.example", OWNER_EMAIL],
            },
        )


def test_the_owner_changes_their_email_in_place_and_every_copy_moves_at_once(environment):
    api = environment()
    owner_on_the_lists(api)
    with api.app.state.store.transaction() as c:  # meetings and a Granola link filed under the old address
        for mid, owner, review in (
            ("m-mine", "Morgan@acme.example", "pending"),
            ("m-riley", "riley@acme.example", "live"),
        ):
            c.execute(
                "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at,review_state) VALUES(?,?,?,?,?,?,?)",
                (mid, "Sync", owner, json.dumps({"owner": owner, "title": "Sync"}), H.now(), H.now(), review),
            )
        c.execute(
            "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,requested_at) "
            "VALUES('m-mine',?,'Morgan','bot:support','',?)",
            (OWNER_EMAIL, H.now()),
        )
        c.execute(
            "INSERT INTO granola_connections VALUES('human:morgan','granola:x',?,X'00',X'00','{}')", (OWNER_EMAIL,)
        )
    before = state(api)
    result = change(api, " Morgan@New.example ")
    after = state(api)
    assert result == {"owner": NEW, "revision": before["owner"]["revision"] + 1, "person": "morgan"}
    assert after["humans"] == {**before["humans"], "morgan": NEW}  # same id, no second human
    assert after["roster"] == {**before["roster"], "morgan": NEW}
    assert after["owner"]["email"] == NEW and after["owner"]["revision"] == before["owner"]["revision"] + 1
    assert after["owner"]["history"][-1]["email"] == OWNER_EMAIL and after["owner"]["retired"] == [OWNER_EMAIL]
    assert after["access"]["allowed"] == [NEW, "sam@partner.example"]
    assert after["access"]["admins"] == after["access"]["bot_admins"] == ["riley@acme.example", NEW]
    assert after["access"]["revision"] == before["access"]["revision"] + 1
    [event] = after["events"]
    assert event["actor"] == "human:morgan" and event["target"] == "morgan" and event["created_at"]
    assert json.loads(event["detail"]) == {"from": OWNER_EMAIL, "to": NEW, "revision": result["revision"], "via": "app"}
    assert view(api)["owner"]["email"] == NEW and api.app.state.auth.owner_email == NEW
    # Meetings and a Granola link filed under the old address follow the owner.
    with api.app.state.store.read() as c:
        rows = {
            r["id"]: (r["owner"], json.loads(r["metadata"])["owner"])
            for r in c.execute("SELECT id,owner,metadata FROM meetings")
        }
        assert rows == {"m-mine": (NEW, NEW), "m-riley": ("riley@acme.example", "riley@acme.example")}
        assert c.execute("SELECT requested_by FROM meeting_deliveries").fetchone()[0] == NEW
        assert c.execute("SELECT email FROM granola_connections").fetchone()[0] == NEW
    # A transfer keeps the owner history and the retired addresses.
    call(
        api, "POST", "/owner", {"person": "riley", "confirm": True, "expected_revision": view(api)["owner"]["revision"]}
    )
    owner = state(api)["owner"]
    assert owner["email"] == "riley@acme.example" and owner["retired"] == [OWNER_EMAIL]
    assert [h["email"] for h in owner["history"]][-2:] == [OWNER_EMAIL, NEW]


def test_the_new_address_signs_in_as_the_same_owner_and_the_old_one_joins_no_one(environment):
    api = environment()
    owner_on_the_lists(api)  # acme.example is an allowed domain
    task = api.post(
        "/api/v2/tasks", json={"title": "Morgan's task", "body": "Kept", "owner": "human:morgan"}, headers=signed_in()
    )
    assert task.status_code == 200, task.text
    api.app.state.auth.proxy = HeaderProxy()
    old, new = {"x-test-email": OWNER_EMAIL}, {"x-test-email": NEW}
    assert api.get("/api/v2/me", headers=new).status_code == 403  # not yet: not on the roster
    assert api.get("/api/v2/me", headers=old).json()["role"] == "owner"  # still works until the change
    change(api, NEW)
    me = api.get("/api/v2/me", headers=new).json()
    assert me["actor"] == "human:morgan" and me["role"] == "owner"
    tasks = api.get("/api/v2/tasks", headers=new).json()
    assert task.json()["task"]["id"] in json.dumps(tasks)
    # The old address is at an allowed domain, but joining it would split the owner in two.
    refused = api.get("/api/v2/me", headers=old)
    assert refused.status_code == 403 and "no longer signs in" in refused.text
    after = state(api)
    assert after["joined"] == 0 and len(after["humans"]) == 3
    # The owner can still put the old address on the roster on purpose, as someone else.
    call(api, "POST", "/humans", {"name": "Morgan (old)", "email": OWNER_EMAIL}, headers=signed_in())
    assert api.get("/api/v2/me", headers=old).json()["role"] == "human"


def test_a_failure_part_way_through_changes_nothing(environment, monkeypatch):
    api = environment()
    owner_on_the_lists(api)
    before = state(api)

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(Access.H, "event", broken)  # after the roster, humans, owner and lists are written
    with pytest.raises(RuntimeError):
        change(api, NEW)
    monkeypatch.undo()
    assert state(api) == before
    assert api.app.state.auth.owner_email == OWNER_EMAIL


def test_only_the_signed_in_owner_changes_it_and_only_typed_twice(environment):
    api = environment()
    riley, quinn, morgan_token = (
        person_headers(api, "riley"),
        person_headers(api, "quinn"),
        person_headers(api, "morgan"),
    )
    before = state(api)
    revision = view(api)["owner"]["revision"]
    for who in (riley, quinn):  # an admin, a member
        assert "Only the owner" in change(api, NEW, who, expected=403, revision=revision)["error"]["detail"]
    assert "signed-in browser" in change(api, NEW, morgan_token, expected=403, revision=revision)["error"]["detail"]
    assert "do not match" in change(api, NEW, again="morgan@new.exampel", expected=422)["error"]["detail"]
    change(api, "not-an-address", expected=422)
    change(api, OWNER_EMAIL, expected=409)  # already the owner's
    change(api, NEW, revision=revision + 5, expected=409)  # stale page
    # An address that belongs to someone else is refused and nothing changes.
    r = change(api, "Riley@acme.example", expected=409)
    assert "already belongs to someone else" in r["error"]["detail"]
    # Agent Ops and the Assistant acting as the owner are refused, even after a click.
    for token, via, confirmed in (
        ("as-agent-ops", "botops", False),
        ("as-assistant", "assistant", False),
        ("as-click", "assistant", True),
        ("as-agent-ops-click", "botops", True),
    ):
        api.app.state.store.settings.test_identities[token] = Identity(
            "human:morgan", "owner", email=OWNER_EMAIL, via=via, confirmed=confirmed
        )
        refused = change(api, NEW, signed_in(token), expected=403, revision=revision)
        # Unconfirmed Agent Ops is stopped before the route; a confirmed click reaches it and is refused there.
        assert confirmed is False or "signed-in browser" in refused["error"]["detail"], (token, refused)
    assert state(api) == before


def test_an_owner_role_read_before_a_transfer_cannot_change_the_new_owner_s_email(environment):
    api = environment()
    store = api.app.state.store
    held, go, answer = threading.Event(), threading.Event(), {}
    mutate = store.mutate

    def paused(identity, operation, *args, **kwargs):
        # Signed in as the owner and past the route's checks, but not yet holding the write lock.
        if operation == "/api/v2/access/owner/email" and not held.is_set():
            held.set()
            assert go.wait(10)
        return mutate(identity, operation, *args, **kwargs)

    store.mutate = paused
    revision = view(api)["owner"]["revision"]
    # The held request names the revision the transfer will make, so the revision check alone cannot stop it.
    request = threading.Thread(
        target=lambda: answer.update(
            r=api.post(
                "/api/v2/access/owner/email",
                headers=signed_in(),
                json={"email": NEW, "confirm_email": NEW, "confirm": True, "expected_revision": revision + 1},
            )
        )
    )
    request.start()
    assert held.wait(10)
    call(api, "POST", "/owner", {"person": "riley", "confirm": True, "expected_revision": revision})
    transferred = state(api)
    go.set()
    request.join(10)
    store.mutate = mutate
    refused = answer["r"]
    assert refused.status_code == 403 and "no longer the owner" in refused.text, refused.text
    assert state(api) == transferred and transferred["owner"]["email"] == "riley@acme.example"
    assert transferred["humans"]["riley"] == "riley@acme.example" and transferred["events"] == []


def sign_in_while(api, email, commit):
    """Sign in as `email` through the proxy, with `commit` (fn(c)) committed by another request while this sign-in
    sits between reading the lists and joining."""
    store, auth = api.app.state.store, api.app.state.auth
    sync, armed = auth.sync_access, threading.Event()

    def other():
        with store.transaction() as c:
            commit(c)

    def paused(c):
        sync(c)
        if armed.is_set():
            armed.clear()
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(10)

    auth.sync_access = paused
    armed.set()
    try:
        return api.get("/api/v2/me", headers={"x-test-email": email})
    finally:
        auth.sync_access = sync
        assert not armed.is_set()


@pytest.mark.parametrize("allowed, domains", [([OWNER_EMAIL], []), ([], ["acme.example"])])
def test_a_sign_in_that_read_the_lists_before_the_change_does_not_join_the_old_address(environment, allowed, domains):
    api = environment()
    store = api.app.state.store
    with store.transaction() as c:
        Access._store(
            c, Access.ACCESS, {**Access._load_json(c, Access.ACCESS), "allowed": allowed, "allowed_domains": domains}
        )
    api.app.state.auth.proxy = HeaderProxy()
    assert api.get("/api/v2/me", headers={"x-test-email": OWNER_EMAIL}).json()["actor"] == "human:morgan"
    before = state(api)
    refused = sign_in_while(
        api,
        OWNER_EMAIL,
        lambda c: Access.change_owner_email(
            c,
            "human:morgan",
            views.roster(c),
            Access.load_owner(c, store.settings),
            NEW,
            expected_revision=before["owner"]["revision"],
            now=H.now(),
            settings=store.settings,
        ),
    )
    assert refused.status_code == 403 and "no longer signs in" in refused.text, refused.text
    after = state(api)
    assert set(after["humans"]) == set(before["humans"]) and after["joined"] == 0
    assert after["humans"]["morgan"] == NEW and len(after["events"]) == 1
    me = api.get("/api/v2/me", headers={"x-test-email": NEW}).json()
    assert me["actor"] == "human:morgan" and me["role"] == "owner"


def test_a_sign_in_that_read_the_lists_before_its_address_left_them_joins_no_one(environment):
    api = environment()
    owner_on_the_lists(api)  # sam@partner.example is on the allow list
    api.app.state.auth.proxy = HeaderProxy()
    api.get("/api/v2/me", headers={"x-test-email": OWNER_EMAIL})
    before = state(api)

    def take_sam_off(c):
        Access._store(c, Access.ACCESS, {**Access._load_json(c, Access.ACCESS), "allowed": [OWNER_EMAIL]})

    refused = sign_in_while(api, "sam@partner.example", take_sam_off)
    assert refused.status_code == 403 and "not on the" in refused.text, refused.text
    after = state(api)
    assert after["humans"] == before["humans"] and after["joined"] == 0


def test_a_message_bot_keeps_reading_the_old_mailbox_both_ways(environment):
    api = environment()
    with api.app.state.store.transaction() as c:
        roster = Access._load_json(c, "people")
        roster["people"] = [{**p, "inbox_bot": "assistant"} if p["id"] == "morgan" else p for p in roster["people"]]
        Access._save_roster(c, roster)
        # Set as morgan's message bot (People): its grant on the mailbox it reads (backend/modules/channels/mail/mailbox_access.py).
        from backend.modules.channels.mail import mailbox_access

        mailbox_access.message_bot_changed(
            c, next(p for p in roster["people"] if p["id"] == "morgan"), None, "", "assistant"
        )
        assert routines.token_mailboxes(c, "assistant") == [OWNER_EMAIL]  # no mailbox declared: the sign-in
    api.app.state.auth.proxy = HeaderProxy()
    for email in (NEW, OWNER_EMAIL, NEW):
        change(api, email)
        assert api.get("/api/v2/me", headers={"x-test-email": email}).json()["actor"] == "human:morgan"
        with api.app.state.store.read() as c:
            assert routines.token_mailboxes(c, "assistant") == [OWNER_EMAIL]
            [box] = routines.message_bot_mailboxes(c)
            assert box["address"] == OWNER_EMAIL and box["person_id"] == "morgan"
            assert routines.inbox_of(c, "assistant")["mailboxes"] == [OWNER_EMAIL]


def test_changing_it_back_lets_the_old_address_in_again_as_the_same_person(environment):
    api = environment()
    api.app.state.auth.proxy = HeaderProxy()
    change(api, NEW)
    back = change(api, OWNER_EMAIL)
    assert back["owner"] == OWNER_EMAIL
    me = api.get("/api/v2/me", headers={"x-test-email": OWNER_EMAIL}).json()
    assert me["actor"] == "human:morgan" and me["role"] == "owner"
    assert api.get("/api/v2/me", headers={"x-test-email": NEW}).status_code == 403
    after = state(api)
    assert after["owner"]["retired"] == [NEW] and [h["email"] for h in after["owner"]["history"]][-2:] == [
        OWNER_EMAIL,
        NEW,
    ]
    assert len(after["events"]) == 2 and after["joined"] == 0


def test_the_host_command_shows_the_change_then_applies_it_without_a_sign_in(environment, monkeypatch, capsys):
    api = environment()
    settings = api.app.state.store.settings
    monkeypatch.setenv("TICO_REGISTRY_DIR", str(settings.registry_dir))
    before = state(api)
    manage.main(["owner-email", str(settings.db_path), "--to", NEW])
    shown = json.loads(capsys.readouterr().out)
    assert shown["applied"] is False and shown["owner"] == OWNER_EMAIL and shown["to"] == NEW
    assert state(api) == before
    with pytest.raises(SystemExit, match="already belongs to someone else"):
        manage.main(["owner-email", str(settings.db_path), "--to", "quinn@acme.example", "--apply"])
    assert state(api) == before
    manage.main(["owner-email", str(settings.db_path), "--to", NEW, "--apply"])
    assert json.loads(capsys.readouterr().out)["applied"] is True
    after = state(api)
    assert after["humans"]["morgan"] == NEW and after["owner"]["email"] == NEW
    assert json.loads(after["events"][0]["detail"])["via"] == "host" and after["events"][0]["actor"] == "host"
    # The running server adopts it on its next request, with no restart.
    assert view(api)["owner"]["email"] == NEW


def test_a_directory_sync_never_adds_the_owner_s_old_address_back_as_a_second_person():
    from backend import directory as D

    roster = {
        "people": [
            {
                "id": "morgan",
                "name": "Morgan",
                "email": NEW,
                "title": "",
                "hidden": False,
                "directory": "",
                "directory_left": False,
                "external_id": "",
                "reports_to": "",
            }
        ]
    }
    record = {"email": OWNER_EMAIL, "name": "Morgan", "title": "", "active": True}
    assert D.plan(roster, [record], "google", NEW, True)["adds"]
    found = D.plan(roster, [record], "google", NEW, True, retired=[OWNER_EMAIL])
    assert not found["adds"] and found["skipped"][0]["email"] == OWNER_EMAIL
