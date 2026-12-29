"""One store for the model key (backend/model_subscriptions.py): a key kept for computers before keys became
subscriptions is a model_subscriptions row that points at its vault credential, given to computers in
computer_subscriptions, seeded here as installs hold them, and a computer keeps signing in with what it runs on, its own
Claude or ChatGPT login included. The Settings > Computers key store and its jobs are gone; what is left reads the
subscriptions."""

import json
import uuid

import pytest

from backend import agent_subscriptions as paid_by
from backend import model_subscriptions as MS
from backend.store import H
from backend.tests.helpers.model_keys import (
    SHARED,
    call,
    computer,
    fetch,
    kept,
    setup,
    shared_before,
)
from backend.tests.helpers.computer_signin import store
from backend.tests.helpers.getting_started import add_bot
from backend.tests.helpers.model_subscriptions import TOKEN as CLAUDE_TOKEN, pick
from backend.tests.helpers.onboarding import TOKEN, as_person, environment, signed_in  # noqa: F401 - pytest fixture

OWN = "sk-proj-own-key-0123456789"
TEAM = "sk-ant-team-key-0123456789"


def beat(api, machine, runtime, row):
    """A heartbeat reporting `row` for `runtime` (what the computer's tool said)."""
    r = api.post(
        "/api/v2/runners/heartbeat",
        headers={"Authorization": "Bearer " + machine["token"], "Idempotency-Key": uuid.uuid4().hex},
        json={
            "version": "test",
            "platform": "linux",
            "capabilities": ["model_sign_out_v1", "model_keys_v1"],
            "readiness": {"schema_version": 1, "runtimes": {runtime: row}, "bots": {}},
        },
    )
    assert r.status_code == 200, r.text


def own_key(api, machine, runtime, env, value):
    """A computer's own key as Settings > Computers kept it before, held since as a subscription given to it."""
    cid = store(api, env, value, name=f"{env} for {machine['runner_id']}")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credentials SET source=? WHERE id=?", ("computer:" + machine["runner_id"], cid))
        kept(c, cid, [machine["runner_id"]], name=f"{env} · {machine['runner_id']}")
    return cid


def test_an_older_runner_polling_a_retired_runtime_reads_its_pending_clear_key(environment):
    """A 0.6.450 runner still polls the Cursor key it cached. Once that key was removed (clear_key), the poll answers
    with clear_key, not a refusal of the retired runtime, so the runner drops its copy; with nothing pending it gets an
    empty list."""
    from types import SimpleNamespace

    from backend.model_login import mark_key_cleared

    api = setup(environment)
    machine = computer(api, "Alpha", beat=False)
    assert fetch(api, machine, runtime="cursor") == {"credentials": []}
    with api.app.state.store.transaction() as c:
        mark_key_cleared(c, SimpleNamespace(actor="human:ana"), machine["runner_id"], "cursor")
    assert fetch(api, machine, runtime="cursor") == {"credentials": [], "signed_out": True, "clear_key": True}


RETIRED_KINDS = [("meta_key", "musecode"), ("cursor_key", "cursor")]


@pytest.mark.parametrize("kind, runtime", RETIRED_KINDS)
def test_a_key_saved_for_a_retired_tool_reads_as_absent(environment, kind, runtime):
    """Muse Code and Cursor are gone, but an older install may still hold the key saved for one (kind `meta_key` or
    `cursor_key`). It reads as absent: never listed, picked or given to a computer, and a new agent of its owner still
    starts on their pool."""
    api = setup(environment)
    add_bot(api, "mailer")
    assert kind not in {k["kind"] for k in call(api, "GET", "model-subscriptions")["kinds"]}
    current = call(
        api, "POST", "model-subscriptions", {"name": "Codex key", "kind": "openai_key", "secret": "sk-proj-0123456789"}
    )
    retired = call(
        api, "POST", "model-subscriptions", {"name": "Retired", "kind": "openai_key", "secret": "sk-old-01234567"}
    )
    plan = call(api, "POST", "model-subscriptions", {"name": "Max", "kind": "claude_token", "secret": CLAUDE_TOKEN})
    machine = computer(api, "Acme box")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET kind=? WHERE id=?", (kind, retired["id"]))
        MS._set(c, machine["runner_id"], runtime, retired["id"], "human:ana")
        assert MS.row(c, retired["id"]) is None
        assert (machine["runner_id"], runtime) not in MS._given_rows(c)
        owner = MS.row(c, plan["id"])["owner_id"]
        c.execute("UPDATE model_subscriptions SET owner_id=? WHERE id=?", (owner, retired["id"]))
        bot = H.resolve_bot(c, "mailer")["id"]
        c.execute("DELETE FROM agent_subscriptions WHERE bot=?", (bot,))
        paid_by.seed_owner_pool(c, bot, owner, "human:ana", H.now())
    listed_ids = [s["id"] for s in call(api, "GET", "model-subscriptions")["subscriptions"]]
    assert listed_ids == [current["id"], plan["id"]]  # by name
    assert call(api, "GET", "bots/mailer/subscriptions")["subscriptions"]["claude"]["kind"] == "pool"
    pick(api, "mailer", "codex", retired["id"], kind="key", token=TOKEN, expected=404)
    chosen = pick(api, "mailer", "codex", current["id"], kind="key", token=TOKEN)["subscriptions"]["codex"]
    assert chosen["subscription_id"] == current["id"]
    # Its owner or an admin still removes it by its id, though no list shows it.
    call(api, "DELETE", f"model-subscriptions/{retired['id']}?confirm=true")
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM model_subscriptions WHERE id=?", (retired["id"],)).fetchone()


@pytest.mark.parametrize("kind, runtime", RETIRED_KINDS)
def test_a_retired_key_on_a_computer_leaves_its_listings_and_its_credential_deletes(environment, kind, runtime):
    """A Meta or Cursor key moved from a computer before keys became subscriptions and the Paid by pick and grant made for its
    retired tool: no Operations key line, Paid by or computer assignment shows them, the pick clears, and deleting the
    key's credential removes the retired subscription with it instead of failing on its reference."""
    api = setup(environment)
    add_bot(api, "mailer")
    machine = computer(api, "Acme box")
    key = store(api, "RETIRED_API_KEY", "retired-synthetic-key-0123456789")
    retired = call(
        api, "POST", "model-subscriptions", {"name": "Retired", "kind": "openai_key", "secret": "sk-old-01234567"}
    )["id"]
    with api.app.state.store.transaction() as c:
        bot = H.resolve_bot(c, "mailer")["id"]
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'human:ana')",
            (bot, machine["runner_id"], H.now()),
        )
        c.execute("UPDATE model_subscriptions SET kind=?,credential_id=? WHERE id=?", (kind, key, retired))
        c.execute("UPDATE credentials SET source=? WHERE id=?", ("computer:" + machine["runner_id"], key))
        MS._set(c, machine["runner_id"], runtime, retired, "human:ana")
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,subscription_id,set_by,updated_at) "
            "VALUES(?,?,'key',?,'human:ana',?)",
            (bot, runtime, retired, H.now()),
        )
        assert machine["runner_id"] not in MS.key_listing(c)
        given = MS.assignments(c, api.app.state.store.settings)["assignments"]
        assert not [g for g in given if g["runtime"] == runtime]
    assert runtime not in call(api, "GET", "bots/mailer/subscriptions")["subscriptions"]
    call(api, "PUT", "bots/mailer/subscriptions", {"subscriptions": {runtime: None}})
    call(api, "DELETE", f"credentials/{key}")
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM agent_subscriptions WHERE runtime=?", (runtime,)).fetchone()
        assert not c.execute("SELECT 1 FROM model_subscriptions WHERE id=?", (retired,)).fetchone()


def given_to(api, machine, runtime="codex"):
    with api.app.state.store.read() as c:
        found = c.execute(
            "SELECT subscription_id FROM computer_subscriptions WHERE runner_id=? AND runtime=?",
            (machine["runner_id"], runtime),
        ).fetchone()
    return found and found["subscription_id"]


def cleared_here(api, machine, runtime="codex", clear_key=0):
    """A person signed this computer's login out here (or its key was deleted: `clear_key`)."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO model_login_cleared(runner_id,runtime,profile,cleared_at,cleared_by,clear_key) "
            "VALUES(?,?,'',?,'human:ana',?)",
            (machine["runner_id"], runtime, H.now(), clear_key),
        )


def test_a_legacy_request_can_lift_a_signout_without_restoring_the_shared_key(environment):
    api = setup(environment)
    quinn = as_person(api, "quinn")
    mine = computer(api, "Quinn's box", operator="quinn", source="shared")
    shared_before(api)
    laptop = computer(api, "Quinn's laptop", operator="quinn")  # enrolled after the upgrade: no key
    before = given_to(api, mine)
    assert before, "the shared key it ran on is given to it"
    cleared_here(api, mine)
    assert fetch(api, mine) == {"credentials": [], "signed_out": True}
    assert given_to(api, mine) == before, "a sign-out keeps the key given, held back"
    used = call(api, "POST", f"computers/{mine['runner_id']}/shared-key", {"runtime": "codex"}, who=quinn)
    assert used["kind"] == "use_shared_key"
    assert fetch(api, mine) == {"credentials": []}
    for who in (quinn, None):  # the operator, then an administrator
        cleared_here(api, laptop)
        job = call(api, "POST", f"computers/{laptop['runner_id']}/shared-key", {"runtime": "codex"}, who=who)
        assert given_to(api, laptop) is None and fetch(api, laptop) == {"credentials": []}
        call(api, "POST", f"computers/{laptop['runner_id']}/logins/{job['id']}/cancel", {})
    # Not signed out: nothing to lift.
    call(api, "POST", f"computers/{laptop['runner_id']}/shared-key", {"runtime": "codex"}, expected=409)


def test_deleting_a_shared_codex_key_in_credentials_clears_it_on_each_computer(environment):
    """A key deleted while computers run on it tells each to clear its copy (`clear_key`): a
    v0.6.0-rc.1 runner logs Codex out of the login the key made, which it otherwise keeps in auth.json."""
    api = setup(environment)
    one = computer(api, "Alpha", source="shared")
    two = computer(api, "Bravo", source="shared")
    team = shared_before(api)
    r = api.delete(f"/api/v2/credentials/{team}", headers=signed_in())
    assert r.status_code in (200, 204), r.text
    for box in (one, two):
        assert fetch(api, box) == {"credentials": [], "signed_out": True, "clear_key": True}
        assert given_to(api, box) is None


def test_the_computer_key_routes_say_where_keys_are_changed_now(environment):
    """Add, Replace and Clear key, and attaching a shared key, are gone from Settings > Computers (no v0.6.0-rc.1 runner
    or CLI calls them): a page drawn before is told once where keys are changed now, and a pasted key is not kept."""
    api = setup(environment)
    box = computer(api, "Alpha", source="computer")
    team = store(api, "OPENAI_API_KEY", SHARED, name="Team OpenAI")
    with api.app.state.store.read() as c:
        before = c.execute("SELECT count(*) FROM credentials").fetchone()[0]
    rid = box["runner_id"]
    for method, path, body in (
        ("GET", "keys", None),
        ("POST", "keys", {"runtime": "codex", "value": "sk-proj-pasted-0123456789"}),
        ("POST", "keys/clear", {"runtime": "codex"}),
        ("POST", "shared-key", {"runtime": "codex", "credential": team}),
    ):
        refused = call(api, method, f"computers/{rid}/{path}", body, expected=410)
        assert refused["error"]["code"] == "moved" and "Settings > Providers" in refused["error"]["detail"], path
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM credentials").fetchone()[0] == before
    assert given_to(api, box) is None


def test_a_computers_operator_sees_its_local_key_preview_and_no_shared_provider(environment):
    api = setup(environment)
    quinn = as_person(api, "quinn")
    box = computer(api, "Quinn's box", operator="quinn", source="computer")
    laptop = computer(
        api, "Quinn's laptop", operator="quinn", source="shared", runtime="claude", name="ANTHROPIC_API_KEY"
    )
    own_key(api, box, "codex", "OPENAI_API_KEY", OWN)
    shared_before(api, store(api, "ANTHROPIC_API_KEY", TEAM, name="Team Claude key"))
    page = call(api, "GET", "operations", who=quinn)
    hers = next(m for m in page["computers"] if m["id"] == laptop["runner_id"])
    assert hers["may_manage"] is True
    assert hers["shared_with"] == {} and hers["shared_keys"] == {}
    mine = next(m for m in page["computers"] if m["id"] == box["runner_id"])
    assert mine["keys"]["codex"]["env"] == "OPENAI_API_KEY" and mine["keys"]["codex"]["preview"]
    assert OWN not in json.dumps(page) and TEAM not in json.dumps(page)
