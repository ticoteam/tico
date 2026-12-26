"""Provider plans, agent Paid by, and the credentials and usage of the resulting turns."""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend import agent_subscriptions, login_holds, queue_refusals
from backend import model_subscriptions as MS
from backend.auth import Identity
from backend.store import H, Problem, encode
from backend.tests.helpers.api import (
    assign,
    claim,
    get,
    headers,
    post,
    restrict,
    runner,
    setup_attempt,
    unrelated_task_managers,
)
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.openapi_v2 import conforms, served
from backend import bot_settings as BS
from backend import subscription_refresh as SR
from backend.repositories import save_metadata
from backend.tests.helpers.model_subscriptions import (
    OTHER,
    TOKEN,
    add,
    codex_file,
    company,
    give,
    machine,
    on,
    pick,
)

CLAUDE_LIMIT = "You've hit your limit · resets 2:40am (UTC)"
NO_COMPUTER = {"window": None, "used_pct": None, "cost_usd_month": None, "reason": "Not on a computer yet"}


def limit_notice_soon():
    # Relative to the clock: a date-less reset more than 20 hours away is not believed (login_holds.reset_from_text).
    soon = datetime.now(timezone.utc) + timedelta(hours=2)
    return f"You've hit your limit · resets {soon:%-I:%M}{soon:%p} (UTC)".replace("AM", "am").replace("PM", "pm")


def listed(api, token="ana-test"):
    return get(api, "model-subscriptions", token)["subscriptions"]


@pytest.mark.parametrize(
    ("kind", "secret", "host", "header", "auth_error"),
    [
        ("anthropic_key", "sk-ant-made-up", "api.anthropic.com", "x-api-key", {"type": "authentication_error"}),
        ("openai_key", "sk-acme-made-up", "api.openai.com", "authorization", {"code": "invalid_api_key"}),
    ],
)
def test_a_refused_key_is_never_saved_or_used_as_a_replacement(api, kind, secret, host, header, auth_error):
    setup(api)
    saved = add(api, kind, secret + "-first")

    def refuse(request):
        assert request.method == "GET" and request.url.host == host and request.url.path == "/v1/models"
        assert request.headers[header].removeprefix("Bearer ") == secret
        # Provider bodies can echo the credential.
        return httpx.Response(401, json={"error": {**auth_error, "message": secret}})

    api.app.state.model_key_check_transport = httpx.MockTransport(refuse)
    error = add(api, kind, secret, expected=422)["error"]
    assert error["code"] == "api_key_refused" and secret not in json.dumps(error)
    error = post(api, f"model-subscriptions/{saved['id']}", {"secret": secret}, expected=422)["error"]
    assert error["code"] == "api_key_refused"
    [original] = listed(api)
    assert original["revision"] == saved["revision"] and original["status"] == "new"


def test_an_unreachable_key_check_saves_the_key_with_an_unchecked_status(api):
    setup(api)

    def unavailable(request):
        raise httpx.ConnectTimeout("provider offline", request=request)

    api.app.state.model_key_check_transport = httpx.MockTransport(unavailable)
    saved = add(api, "openai_key", "sk-acme-made-up")
    [sub] = listed(api)
    assert sub["id"] == saved["id"] and sub["available"] and not sub["problem"]
    assert sub["status_detail"] == MS.model_key_check.UNCHECKED


@pytest.mark.parametrize(("status", "code"), [(401, "missing_scope"), (429, "rate_limit_exceeded")])
def test_an_inconclusive_key_check_saves_the_key_with_an_unchecked_status(api, status, code):
    setup(api)
    api.app.state.model_key_check_transport = httpx.MockTransport(
        lambda _: httpx.Response(status, json={"error": {"code": code}})
    )
    saved = add(api, "openai_key", "sk-acme-made-up")
    assert saved["available"] and saved["status_detail"] == MS.model_key_check.UNCHECKED


@pytest.mark.parametrize(
    ("kind", "expired"), [("anthropic_key", False), ("anthropic_key", True), ("claude_token", False)]
)
def test_legacy_claude_refusal_has_a_replacement_action_only_for_saved_keys(api, kind, expired):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    key = kind == "anthropic_key"
    sid = add(api, kind, "sk-ant-made-up" if key else TOKEN)["id"]
    m = machine(api, signed_in=True)
    pick(api, "ops", "claude", sid, kind="key" if key else "plan")
    chat = post(api, "chat/ops", {"text": "Summarize the Acme account."})
    store = api.app.state.store
    hit = H.shift(H.now(), hours=-1 if expired else 0)
    with store.transaction() as c:
        if expired:
            c.execute("UPDATE model_subscriptions SET credential_at=? WHERE id=?", (H.shift(hit, seconds=-1), sid))
        login_holds.record(
            c,
            "",
            login_holds.subscription_login(sid),
            "claude",
            hit,
            error="Invalid API key · Please run /login",
        )
        queue_refusals.observe(c, store.settings)
    [sub] = listed(api)
    [blocked] = get(api, f"threads/{chat['conversation_id']}/bot-status")["bots"]
    assert claim(api, m) is None
    if key:
        assert sub["problem"] and not sub["available"]
        assert blocked["code"] == "payer_key_refused" and not blocked.get("until")
        assert blocked["fix"] == {"href": "/settings/providers", "label": "Replace API key"}
        renamed = post(api, f"model-subscriptions/{sid}", {"name": "Acme key"})
        assert renamed["problem"] and not renamed["available"]
        replaced = post(api, f"model-subscriptions/{sid}", {"secret": "sk-ant-replacement"})
        assert replaced["available"] and not replaced["problem"]
        if expired:
            # An older server cut the hold short on replacement but left its error behind.
            with store.transaction() as c:
                login_holds.record(
                    c,
                    "",
                    login_holds.subscription_login(sid),
                    "claude",
                    hit,
                    error="Invalid API key · Please run /login",
                )
            assert listed(api)[0]["available"] and not listed(api)[0]["problem"]
        assert claim(api, m)
    else:
        assert not sub["problem"]
        assert blocked["code"] == "payer_wait" and blocked.get("until")
        assert blocked["fix"]["label"] == "Switch model"


@pytest.mark.parametrize(
    ("kind", "secret", "runtime", "model", "failure_code"),
    [
        ("anthropic_key", "sk-ant-made-up", "claude", "claude-sonnet-5-5", "authentication_failed"),
        ("openai_key", "sk-acme-made-up", "codex", "gpt-6.2-sol", "api_error_401"),
    ],
)
def test_a_key_refused_on_a_turn_needs_replacing_and_the_queued_chat_can_resume(
    api, kind, secret, runtime, model, failure_code
):
    setup(api)
    company(api)
    on(api, "ops", runtime, model)
    sid = add(api, kind, secret)["id"]
    m = machine(api, signed_in=True)
    pick(api, "ops", runtime, sid, kind="key")
    chat = post(api, "chat/ops", {"text": "Summarize the Acme account."})
    root = chat["conversation_id"]
    turn = claim(api, m)
    assert turn["attempt_credential"]["id"] == sid
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "refused-key"}, m["token"])
    notice = "Invalid API key · Please run /login" if runtime == "claude" else "Incorrect API key provided"
    post(
        api,
        f"attempts/{turn['id']}/events",
        {"events": [{"seq": 1, "kind": "error", "payload": {"error": notice, "code": failure_code}}]},
        m["token"],
    )
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 1,
            "failure": {"kind": "permission_error", "code": failure_code, "retryable": False},
        },
        m["token"],
    )
    [sub] = listed(api)
    assert sub["status"] == "needs_reconnect" and sub["problem"] and not sub["available"]
    store = api.app.state.store
    with store.transaction() as c:
        assert not login_holds.get(c, "", login_holds.subscription_login(sid), runtime)
        queue_refusals.observe(c, store.settings)
    [blocked] = get(api, f"threads/{root}/bot-status")["bots"]
    assert blocked["code"] == "payer_key_refused" and not blocked.get("until")
    assert blocked["fix"] == {"href": "/settings/providers", "label": "Replace API key"}
    assert claim(api, m) is None
    replaced = post(api, f"model-subscriptions/{sid}", {"secret": secret + "-replacement"})
    assert replaced["available"] and not replaced["problem"]
    assert claim(api, m)["job_id"] == turn["job_id"]


def test_a_key_refused_after_output_is_replaced_without_replaying_the_turn(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api, "anthropic_key", "sk-ant-made-up")["id"]
    m = machine(api, signed_in=True)
    pick(api, "ops", "claude", sid, kind="key")
    chat = post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "partly-answered"}, m["token"])
    post(
        api,
        f"attempts/{turn['id']}/events",
        {
            "events": [
                {"seq": 1, "kind": "delta", "payload": {"text": "I reviewed the account."}},
                {"seq": 2, "kind": "error", "payload": {"error": "Invalid API key · Please run /login"}},
            ]
        },
        m["token"],
    )
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "failed", "last_seq": 2}, m["token"])
    assert listed(api)[0]["status"] == "needs_reconnect"
    messages = get(api, f"threads/{chat['conversation_id']}/timeline?flat=1")["messages"]
    [notice] = [message["body"] for message in messages if "Replace it in Settings" in message["body"]]
    assert "saved for review" in notice
    post(api, f"model-subscriptions/{sid}", {"secret": "sk-ant-replacement"})
    assert claim(api, m) is None


def test_owners_and_admins_save_the_company_subscriptions_and_nobody_reads_a_value(api):
    setup(api)
    company(api, enabled=["openai"])
    saved = add(api)
    assert saved["kind"] == "claude_token" and saved["status"] == "new" and saved["runtime"] == "claude"
    assert saved["added_by"] == "human:ana" and saved["computers"] == [] and saved["usage"] == NO_COMPUTER
    assert TOKEN not in json.dumps(saved) and saved["preview"].endswith(TOKEN[-4:])
    # Saving it turns its provider on, so its models are offered.
    with api.app.state.store.read() as c:
        from backend import providers

        assert "anthropic" in providers.load(c, api.app.state.store.settings)["enabled"]
    assert add(api, "codex_login", codex_file(), name="ChatGPT", token="ben-test")["preview"] == "ana@acme.example"
    body = get(api, "model-subscriptions", "cara-test")  # a member reads, no values
    assert [s["name"] for s in body["subscriptions"]] == ["ChatGPT", "Company Max"]
    assert [k["kind"] for k in body["kinds"]] == [
        "claude_token",
        "codex_login",
        "antigravity_login",
        "anthropic_key",
        "openai_key",
    ]
    assert TOKEN not in json.dumps(body) and "r-1" not in json.dumps(body)
    with api.app.state.store.read() as c:
        sub = MS.row(c, saved["id"])  # the value is the vault's service row, never in the subscription's own row
        assert sub["sealed"] == "" and sub["credential_id"] == MS.CREDENTIAL + saved["id"]
        assert c.execute("SELECT kind FROM credentials WHERE id=?", (sub["credential_id"],)).fetchone()[0] == "service"
        assert not c.execute(
            "SELECT 1 FROM idempotency WHERE response LIKE ? OR request_hash LIKE ?", (f"%{TOKEN}%", f"%{TOKEN}%")
        ).fetchone()
        assert not c.execute("SELECT 1 FROM events WHERE detail LIKE ?", (f"%{TOKEN}%",)).fetchone()
    add(api, "claude_token", "not-a-token", expected=422)
    add(api, "codex_login", "{}", expected=422)
    api.app.state.store.settings.test_identities["assistant"] = Identity(
        "human:ana", "owner", email="ana@acme.example", via="assistant"
    )
    add(api, token="assistant", expected=403)  # a secret is pasted by the person
    support = Identity("human:support", "owner", email="ana@acme.example", support="full")
    with pytest.raises(Problem):  # a support session changes nothing
        MS._admin(api.app.state.auth, support)
    # Rename, and reconnect: a new value counts again from `new`.
    post(api, f"model-subscriptions/{saved['id']}", {"name": "Max"}, "cara-test", expected=403)
    assert post(api, f"model-subscriptions/{saved['id']}", {"name": "Max"})["name"] == "Max"
    with api.app.state.store.transaction() as c:
        MS._status(c, saved["id"], "needs_reconnect", "expired")
    again = post(api, f"model-subscriptions/{saved['id']}", {"secret": OTHER})
    assert again["status"] == "new" and again["revision"] == 2 and again["preview"].endswith(OTHER[-4:])


def test_a_demoted_adder_can_remove_a_model_key_but_other_members_cannot(api):
    setup(api)
    sid = add(api, "openai_key", "sk-acme-synthetic-key-123456789", token="ben-test")["id"]
    post(api, "access/humans/ben", {"role": "member"})
    assert listed(api, "ben-test")[0]["can_remove"]
    assert not listed(api, "cara-test")[0]["can_remove"]
    path = f"/api/v2/model-subscriptions/{sid}"
    assert api.delete(path, headers=headers("cara-test")).status_code == 403
    assert api.delete(path + "?confirm=1", headers=headers("ben-test")).json()["deleted"]
    assert listed(api) == []


def test_a_tap_on_the_assistants_card_removes_a_provider_agents_use(api):
    """The card's words say what is cleared, so the tap is the confirmation the route asks for."""
    setup(api)
    _, attempt = assistant_turn(api, "ana-test", "Remove Company Max")
    company(api)
    sid = add(api)["id"]
    pick(api, "ops", "claude", sid)
    path = f"/api/v2/model-subscriptions/{sid}"
    assert api.delete(path, headers=headers("ana-test")).json()["error"]["code"] == "confirm_restart"
    asked = {"X-Tico-On-Behalf-Of": "turn", **headers(attempt["token"])}
    card = api.post(
        "/api/v2/assistant/actions", json={"method": "DELETE", "path": path, "summary": "Remove it"}, headers=asked
    ).json()["action"]
    assert card["description"] == "Remove the provider “Company Max” and clear its agents’ Paid by"
    assert listed(api) != []  # nothing happens before the tap
    tapped = post(api, f"assistant/actions/{card['id']}/confirm", {})["action"]
    assert tapped["status"] == "done", tapped
    assert listed(api) == []
    with api.app.state.store.read() as c:
        assert not agent_subscriptions.picks(c, "ops")


def test_an_agent_picks_one_compatible_provider_per_runtime(api):
    setup(api)
    company(api)
    first, second = add(api, name="One")["id"], add(api, name="Two")["id"]
    chatgpt = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    pick(api, "ops", "codex", first, expected=422)
    pick(api, "ops", "claude", first)
    pick(api, "ops", "claude", second)
    pick(api, "ops", "codex", chatgpt)
    pick(api, "cpo", "claude", first)
    pick(api, "ops", "claude", first, token="cara-test", expected=403)
    assert {tool: p["subscription_id"] for tool, p in get(api, "bots/ops/subscriptions")["subscriptions"].items()} == {
        "claude": second,
        "codex": chatgpt,
    }
    pick(api, "ops", "claude")
    assert "claude" not in get(api, "bots/ops/subscriptions")["subscriptions"]
    assert get(api, "bots/cpo/subscriptions")["subscriptions"]["claude"]["subscription_id"] == first


def test_auth_rejection_requeues_an_exact_pick_on_another_plan_without_changing_the_pick(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    first = add(api, name="Selected plan")["id"]
    spare = add(api, secret=OTHER, name="Spare plan")["id"]
    m = machine(api)
    pick(api, "ops", "claude", first)
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    assert turn["attempt_credential"]["id"] == first
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-sub"}, m["token"])
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 0,
            "auth_rejected": {"runtime": "claude", "reason": "OAuth token was revoked"},
        },
        m["token"],
    )
    retried = claim(api, m)
    assert retried is not None
    assert retried["job_id"] == turn["job_id"]
    assert retried["attempt_credential"]["id"] == spare
    assert get(api, "bots/ops/subscriptions")["subscriptions"]["claude"]["subscription_id"] == first
    assert {sub["id"]: sub["status"] for sub in listed(api)}[first] == "needs_reconnect"


def test_a_turn_uses_its_exact_pick_and_waits_after_the_provider_refuses_it(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api)["id"]
    m = machine(api, claude="rejected")  # its own Claude login refused: the subscription still runs
    pick(api, "ops", "claude", sid)
    [entry] = [e for e in get(api, "runners/assignments", m["token"]) if e["bot"] == "ops"]
    assert entry["subscriptions"] == {"claude": "claude_token"}  # its readiness needs no Claude sign-in here
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    assert turn and turn["config"]["runtime"] == "claude" and turn["credential_vault"] is True
    handed = turn["attempt_credential"]
    assert handed["id"] == sid and handed["env"] == "CLAUDE_CODE_OAUTH_TOKEN"
    assert (handed["value"], handed["billing"]) == (TOKEN, "subscription")
    assert not get(api, "credential-runtime", turn["token"]).get("subscriptions")
    get(api, "credential-runtime", "ana-test", expected=403)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-sub"}, m["token"])
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 0,
            "auth_rejected": {"runtime": "claude", "reason": "OAuth token has expired"},
        },
        m["token"],
    )
    [mine] = listed(api)
    assert mine["status"] == "needs_reconnect" and mine["status_detail"] == "OAuth token has expired"
    with api.app.state.store.read() as c:
        # Nothing waits on a computer sign-in card: the refusal was the subscription's.
        assert not c.execute("SELECT 1 FROM task_reconnects WHERE key LIKE 'login:%'").fetchone()
    assert get(api, "bots/ops/subscriptions")["subscriptions"]["claude"]["subscription_id"] == sid
    assert claim(api, m) is None  # no sign-in here and no Gateway in this preset: it waits
    # Reconnecting with a new value makes it count again, and a completed turn on that revision marks it working.
    post(api, f"model-subscriptions/{sid}", {"secret": OTHER})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempt_subscriptions SET revision=2 WHERE attempt_id=?", (turn["id"],))
        MS.turn_worked(c, turn["id"], "claude")
    assert listed(api)[0]["status"] == "working"


def test_a_subscription_turn_that_only_reports_a_busy_model_is_retried_not_held(api):
    """Its sign-in was handed, but the run did nothing but say the model was busy: that is no work to hold for review."""
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api)["id"]
    m = machine(api, signed_in=True)
    pick(api, "ops", "claude", sid)
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-busy"}, m["token"])
    get(api, "credential-runtime", turn["token"])
    notice = "Selected model is at capacity. Please try a different model."
    post(
        api,
        f"attempts/{turn['id']}/events",
        {
            "events": [
                {"seq": 1, "kind": "status", "payload": {"state": "active", "tool_events": True}},
                {"seq": 2, "kind": "message", "payload": {"text": notice, "final": False}},
                {"seq": 3, "kind": "error", "payload": {"error": notice, "limit": True, "code": "api_error_429"}},
            ]
        },
        m["token"],
    )
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "failed", "last_seq": 3, "text": notice}, m["token"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0] == "queued"


def test_a_limit_holds_every_agent_selecting_the_plan_without_holding_the_local_login(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    on(api, "cpo", "claude", "claude-sonnet-5-5")
    sid = add(api)["id"]
    m, n = machine(api, signed_in=True), machine(api, signed_in=True, bot="cpo", label="Other Mac")
    pick(api, "ops", "claude", sid)
    pick(api, "cpo", "claude", sid)
    chat = post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "limit"}, m["token"])
    # No reset named: a turn paused at a named reset keeps its saved session for that reset instead (source pause).
    post(
        api,
        f"attempts/{turn['id']}/events",
        {
            "events": [
                {
                    "seq": 1,
                    "kind": "error",
                    "payload": {"error": "You've hit your usage limit.", "limit": True, "code": "api_error_429"},
                }
            ]
        },
        m["token"],
    )
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {"outcome": "failed", "last_seq": 1, "limited": True, "text": ""},
        m["token"],
    )
    sub_login = login_holds.subscription_login(sid)
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, "", sub_login, "claude")
        assert hold and hold["until"] > H.now()
        # Not the computer's own login: that one is not held.
        assert not login_holds.get(c, m["runner_id"], "", "claude")
        assert login_holds.canonical(c, n["runner_id"], "", "claude") == ""
    assert listed(api)[0]["usage"]["used_pct"] == 100
    post(api, "chat/cpo", {"text": "Price the Acme plan."})
    assert claim(api, n) is None
    assert claim(api, m) is None
    with api.app.state.store.transaction() as c:
        queue_refusals.observe(c, api.app.state.store.settings)
    [blocked] = get(api, f"threads/{chat['conversation_id']}/bot-status")["bots"]
    assert blocked["code"] == "payer_wait"
    assert blocked["fix"]["label"] == "Switch model"
    with api.app.state.store.transaction() as c:
        login_holds.try_now(c, "", sub_login, "claude")
    assert signed_with(api, claim(api, n)) == sid


def test_removing_a_pick_confirms_and_unsets_every_agent_selecting_it(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api)["id"]
    m = machine(api, claude="rejected")
    pick(api, "ops", "claude", sid)
    pick(api, "cpo", "claude", sid)
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-one"}, m["token"])
    gone = api.delete(f"/api/v2/model-subscriptions/{sid}", headers=headers())
    assert gone.status_code == 409
    error = gone.json()["error"]
    assert (
        error["code"] == "confirm_restart"
        and error["running"] == 1
        and {"ops", "cpo"} <= {a["bot"] for a in error["agents"]}
    )
    assert api.delete(f"/api/v2/model-subscriptions/{sid}?confirm=1", headers=headers("cara-test")).status_code == 403
    r = api.delete(f"/api/v2/model-subscriptions/{sid}?confirm=1", headers=headers())
    assert r.status_code == 200 and r.json()["stopped"] == 1
    assert listed(api) == []
    assert "claude" not in get(api, "bots/ops/subscriptions")["subscriptions"]
    assert "claude" not in get(api, "bots/cpo/subscriptions")["subscriptions"]
    assert post(api, f"attempts/{turn['id']}/renew", {}, m["token"])["stop"] is True


@pytest.mark.parametrize(("delivery", "status", "revision"), [("model_exit", 403, 1), ("shell", 200, 2)])
def test_chatgpt_login_refresh_writeback_depends_on_delivery(api, delivery, status, revision):
    setup(api)
    m, _, turn = setup_attempt(api)
    sid = add(api, "codex_login", codex_file())["id"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO attempt_subscriptions(attempt_id,runtime,subscription_id,revision,delivery) "
            "VALUES(?,'codex',?,1,?)",
            (turn["id"], sid, delivery),
        )
    answer = post(
        api,
        "runner-model-subscription-refresh",
        {"attempt": turn["id"], "subscription": sid, "revision": 1, "value": codex_file(refresh="r-2")},
        m["token"],
        expected=status,
    )
    if delivery == "shell":
        assert answer == {"stored": True, "revision": 2}
    with api.app.state.store.read() as c:
        sub = MS.row(c, sid)
        assert sub["revision"] == MS.handed(c, turn["id"], "codex")["revision"] == revision
        kept = json.loads(MS.value_of(c, api.app.state.vault.cipher, sub))
        assert kept["tokens"]["refresh_token"] == f"r-{revision}"


def test_a_refreshed_chatgpt_login_comes_back_only_from_the_run_that_had_it(api):
    setup(api)
    company(api)
    on(api, "ops", "codex", "gpt-6.2-sol")
    sid = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    m = machine(api)
    pick(api, "ops", "codex", sid)
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    handed = turn["attempt_credential"]
    assert handed["file"] == "auth.json" and handed["revision"] == 1
    # The access token alone: no turn rotates the plan (claude_login._refreshes leases each refresh to one computer).
    assert json.loads(handed["value"]) == {
        "tokens": {"access_token": "a-r-1", "account_id": "acct-1"},
        "auth_mode": "chatgptAuthTokens",
    }
    body = {"attempt": turn["id"], "subscription": sid, "revision": 1}
    other = runner(api, label="Other Mac")
    post(
        api,
        "runner-model-subscription-refresh",
        {**body, "value": codex_file(refresh="r-2")},
        other["token"],
        expected=403,
    )
    post(
        api, "runner-model-subscription-refresh", {**body, "value": codex_file(refresh="r-2")}, "ana-test", expected=403
    )
    assert (
        post(api, "runner-model-subscription-refresh", {**body, "value": codex_file("acct-2", "r-2")}, m["token"])[
            "stored"
        ]
        is False
    )  # another account's file is never kept
    assert post(api, "runner-model-subscription-refresh", {**body, "value": codex_file(refresh="r-2")}, m["token"]) == {
        "stored": True,
        "revision": 2,
    }
    assert (
        post(api, "runner-model-subscription-refresh", {**body, "value": codex_file(refresh="r-3")}, m["token"])[
            "stored"
        ]
        is False
    )  # stale: the stored one moved on
    with api.app.state.store.read() as c:
        sub = MS.row(c, sid)
        assert json.loads(MS.value_of(c, api.app.state.vault.cipher, sub))["tokens"]["refresh_token"] == "r-2"
        assert MS.handed(c, turn["id"], "codex")["revision"] == 2  # the run's record moved with its file
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-codex"}, m["token"])
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0, "text": "Done."}, m["token"])
    assert listed(api)[0]["status"] == "working"  # it worked on the revision it refreshed to
    # A finished run writes nothing back, though its revision is still the current one.
    late = {"attempt": turn["id"], "subscription": sid, "revision": 2, "value": codex_file(refresh="r-9")}
    post(api, "runner-model-subscription-refresh", late, m["token"], expected=409)
    # An unselected payer can still refresh from a live attempt bound to it.
    post(api, "chat/ops", {"text": "And the Globex account?"})
    second = claim(api, m)
    assert second["attempt_credential"]["revision"] == 2
    post(api, f"attempts/{second['id']}/started", {"thread_id": "t-codex-2"}, m["token"])
    pick(api, "ops", "codex")
    assert post(api, "runner-model-subscription-refresh", {**late, "attempt": second["id"]}, m["token"])["stored"]
    assert "subscriptions" not in get(api, "credential-runtime", second["token"])
    with api.app.state.store.read() as c:
        assert (
            json.loads(MS.value_of(c, api.app.state.vault.cipher, MS.row(c, sid)))["tokens"]["refresh_token"] == "r-9"
        )
    # A live lease recorded under the retired computer-binding delivery never writes a login back.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempt_subscriptions SET delivery='legacy' WHERE attempt_id=?", (second["id"],))
    retired = {**late, "attempt": second["id"], "revision": 3, "value": codex_file(refresh="r-10")}
    post(api, "runner-model-subscription-refresh", retired, m["token"], expected=409)
    with api.app.state.store.read() as c:
        assert (
            json.loads(MS.value_of(c, api.app.state.vault.cipher, MS.row(c, sid)))["tokens"]["refresh_token"] == "r-9"
        )


def test_a_reconnect_confirms_then_restarts_runs_on_the_old_value_and_their_late_refusal_leaves_the_new_one(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api)["id"]
    m = machine(api)  # no Claude login of its own: the subscription is its only one
    pick(api, "ops", "claude", sid)
    pick(api, "cpo", "claude", sid)
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-old"}, m["token"])
    # A run would stop: the reconnect asks first, and nothing is saved without the confirm (not the new name either).
    refusal = post(api, f"model-subscriptions/{sid}", {"secret": OTHER, "name": "Renamed"}, expected=409)
    error = refusal["error"]
    assert error["code"] == "confirm_restart" and error["running"] == 1 and error["computers"] == 1
    # The published contract declares this 409, and the refusal answers its schema.
    document = served(api, headers())
    change = document["paths"]["/api/v2/model-subscriptions/{sid}"]["post"]
    assert change["operationId"] == "changeModelSubscription"
    declared = change["responses"]["409"]["content"]["application/json"]["schema"]
    assert conforms(refusal, declared, document) is None
    [kept] = listed(api)
    assert kept["revision"] == 1 and kept["name"] == "Company Max" and kept["preview"].endswith(TOKEN[-4:])
    assert not post(api, f"attempts/{turn['id']}/renew", {}, m["token"]).get("stop")
    assert post(api, f"model-subscriptions/{sid}", {"name": "Max"})["name"] == "Max"  # a rename never asks
    done = post(api, f"model-subscriptions/{sid}", {"secret": OTHER, "confirm": True})
    assert done["revision"] == 2 and done["preview"].endswith(OTHER[-4:])
    with api.app.state.store.read() as c:
        assert (
            json.loads(
                c.execute(
                    "SELECT detail FROM events WHERE action='subscription.updated' ORDER BY rowid DESC LIMIT 1"
                ).fetchone()[0]
            )["stopped"]
            == 1
        )
    # The run handed revision 1 is stopped and put back in the queue, and never reads the new value.
    renewed = post(api, f"attempts/{turn['id']}/renew", {}, m["token"])
    assert renewed["stop"] is True and "reconnected" in renewed["stop_reason"]
    assert "subscriptions" not in get(api, "credential-runtime", turn["token"])
    # Its refusal of the old value arrives late: the new value stays as it is, and no computer card waits on it.
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {
            "outcome": "failed",
            "last_seq": 0,
            "auth_rejected": {"runtime": "claude", "reason": "OAuth token has expired"},
        },
        m["token"],
    )
    assert listed(api)[0]["status"] == "new"
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM task_reconnects WHERE key LIKE 'login:%'").fetchone()


def test_a_stale_codex_turn_cannot_overwrite_or_reject_the_newer_login(api):
    setup(api)
    company(api)
    on(api, "ops", "codex", "gpt-6.2-sol")
    on(api, "cpo", "codex", "gpt-6.2-sol")
    sid = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    m, n = machine(api), machine(api, bot="cpo", label="Other Mac")
    pick(api, "ops", "codex", sid)
    pick(api, "cpo", "codex", sid)
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    post(api, "chat/cpo", {"text": "Price the Acme plan."})
    first, second = claim(api, m), claim(api, n)
    assert first["attempt_credential"]["revision"] == second["attempt_credential"]["revision"] == 1
    post(api, f"attempts/{second['id']}/started", {"thread_id": "t-second"}, n["token"])
    assert post(
        api,
        "runner-model-subscription-refresh",
        {"attempt": first["id"], "subscription": sid, "revision": 1, "value": codex_file(refresh="r-2")},
        m["token"],
    )["stored"]
    assert not post(
        api,
        "runner-model-subscription-refresh",
        {"attempt": second["id"], "subscription": sid, "revision": 1, "value": codex_file(refresh="r-3")},
        n["token"],
    )["stored"]
    # An already running attempt may report a refusal from before the refresh.

    post(
        api,
        f"attempts/{second['id']}/complete",
        {"outcome": "failed", "last_seq": 0, "auth_rejected": {"runtime": "codex", "reason": "refresh_token_reused"}},
        n["token"],
    )
    assert listed(api)[0]["status"] != "needs_reconnect"


def limited_on(api, m, sid, bot="ops"):
    """A turn of `bot` on computer `m`, signed in with subscription `sid`, meets a usage limit that names its reset: the
    bot is limited and its queued work waits on the login's hold until the reset."""
    pick(api, bot, "claude", sid)
    post(api, f"chat/{bot}", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "limit"}, m["token"])
    post(
        api,
        f"attempts/{turn['id']}/events",
        {
            "events": [
                {
                    "seq": 1,
                    "kind": "error",
                    "payload": {"error": limit_notice_soon(), "limit": True, "code": "api_error_429"},
                }
            ]
        },
        m["token"],
    )
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {"outcome": "failed", "last_seq": 1, "limited": True, "text": ""},
        m["token"],
    )
    return turn


def status(api, bot="ops"):
    with api.app.state.store.read() as c:
        return H.status(c, bot) or {}


def waits(api, bot="ops"):
    """Why the claim passes over each of the bot's queued jobs on its computer (None: it may start)."""
    from backend import execution

    with api.app.state.store.read() as c:
        place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
        settings = api.app.state.store.settings
        return [why for _, why in execution.queued_reasons(c, settings, place["runner_id"], bot)]


def signed_with(api, turn):
    """The subscription a turn was handed (its attempt's record), or None for the computer's own login."""
    with api.app.state.store.read() as c:
        found = c.execute(
            "SELECT subscription_id FROM attempt_subscriptions WHERE attempt_id=?", (turn["id"],)
        ).fetchone()
    return found[0] if found else None


def hold_plan(api, sid, until="2999-01-01T00:00:00.000000Z"):
    """A plan's own usage-limit hold, as a limit met on it elsewhere leaves it."""
    with api.app.state.store.transaction() as c:
        login_holds._save(
            c,
            {
                "runner_id": "",
                "profile": login_holds.subscription_login(sid),
                "runtime": "claude",
                "until": until,
                "since": H.now(),
                "error": CLAUDE_LIMIT,
            },
        )


def limit(api, bot="ops"):
    """The bot is limited, as a limit with a named reset leaves it."""
    with api.app.state.store.transaction() as c:
        H.status_set(c, H.TICO_ACTOR, bot, state="limited", focus="Usage limit", reason="test")


def test_switching_the_agents_pick_frees_queued_work_held_on_the_old_plan(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    plan_a, plan_b = add(api, name="Plan A")["id"], add(api, secret=OTHER, name="Plan B")["id"]
    m = machine(api)  # no login of its own: the held work waits for the reset
    limited_on(api, m, plan_a)
    assert status(api)["state"] == "limited" and claim(api, m) is None
    pick(api, "ops", "claude", plan_b)
    turn = claim(api, m)
    assert turn and turn["bot"] == "ops" and signed_with(api, turn) == plan_b


def test_a_new_secret_on_a_held_plan_ends_its_hold_as_try_now_does_and_a_rename_does_not(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    plan_a = add(api, name="Plan A")["id"]
    m = machine(api)
    limited_on(api, m, plan_a)
    assert status(api)["state"] == "limited"
    post(api, f"model-subscriptions/{plan_a}", {"name": "Plan A renamed"})
    with api.app.state.store.read() as c:
        assert login_holds.get(c, "", login_holds.subscription_login(plan_a), "claude")["until"] > H.now()
    assert status(api)["state"] == "limited"
    post(api, f"model-subscriptions/{plan_a}", {"secret": OTHER})  # a renewed plan, or another account
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, "", login_holds.subscription_login(plan_a), "claude")
    assert hold["until"] <= H.now() and hold["cut"]
    turn = claim(api, m)
    assert turn and signed_with(api, turn) == plan_a
    with api.app.state.store.read() as c:  # the one probe turn tests the new value
        assert login_holds.get(c, "", login_holds.subscription_login(plan_a), "claude")["probe_job"] == turn["job_id"]


def test_removing_the_plan_a_bot_is_limited_on_frees_it_to_the_computers_own_login(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    plan_a = add(api, name="Plan A")["id"]
    m = machine(api, signed_in=True)
    limited_on(api, m, plan_a)
    assert status(api)["state"] == "limited"
    gone = api.delete(f"/api/v2/model-subscriptions/{plan_a}?confirm=1", headers=headers())
    assert gone.status_code == 200
    assert "claude" not in get(api, "bots/ops/subscriptions")["subscriptions"]
    turn = claim(api, m)
    assert turn and turn["bot"] == "ops" and signed_with(api, turn) is None


@pytest.mark.parametrize(
    "mode",
    [
        "automatic",
        "disabled",
        "bot_off",
        "held",
        "rejected",
        "named",
        "same_runtime",
        "absent",
        "uninstalled",
        "incomplete_named",
    ],
)
def test_a_codex_pick_is_never_a_fallback_credential_for_a_claude_turn(api, mode):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    sid = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    m = machine(api, signed_in=True)
    pick(api, "ops", "codex", sid)
    with api.app.state.store.transaction() as c:
        config = BS.read(c, "ops")
        if mode == "disabled":
            record = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='providers'").fetchone()[0])
            c.execute(
                "UPDATE registry_metadata SET value=? WHERE key='providers'",
                (encode({**record, "auto_fallback": False}),),
            )
        if mode == "bot_off":
            config["fallback"] = {"off": True}
        if mode in ("named", "same_runtime", "incomplete_named"):
            config["fallback"] = {"harness": "codex" if mode == "named" else "claude"}
            if mode != "incomplete_named":
                config["fallback"]["model"] = "gpt-6.2-sol" if mode == "named" else "claude-sonnet-5-5"
        BS.write(c, "ops", config)
        if mode in ("absent", "uninstalled"):
            ready = H._json(
                c.execute("SELECT readiness FROM runner_states WHERE runner_id=?", (m["runner_id"],)).fetchone()[0]
            )
            if mode == "absent":
                ready["runtimes"].pop("codex")
            else:
                ready["runtimes"]["codex"]["installed"] = False
            c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (encode(ready), m["runner_id"]))
        if mode == "held":
            login_holds.record(
                c, "", login_holds.subscription_login(sid), "codex", H.now(), reset="2099-01-01T00:00:00Z"
            )
        if mode == "rejected":
            MS._status(c, sid, "needs_reconnect", "Synthetic refusal")
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    handed = turn.get("attempt_credential") or {}
    assert "id" not in handed
    if mode in ("held", "rejected"):
        assert "shell" not in handed and not turn.get("subscriptions")
    else:
        assert handed["shell"]["id"] == sid
        assert [(sub["id"], sub.get("activate")) for sub in turn["subscriptions"]] == [(sid, None)]
    from backend.execution import fallback_choice

    with api.app.state.store.read() as c:
        assert fallback_choice(c, api.app.state.store.settings, m["runner_id"], "ops", turn["config"]) is None
    assert not get(api, "credential-runtime?subscription_runtime=codex", turn["token"]).get("subscriptions")


def test_an_unset_agent_uses_gateway_without_borrowing_a_saved_codex_plan(api, monkeypatch):
    from backend import models_preset
    from backend.tests.helpers.gateway_connection import KEY
    from backend.tests.helpers.models_preset import choose

    setup(api)
    monkeypatch.setenv("TICO_GATEWAY_KEY", KEY)
    choose(api, models_preset.RECOMMENDED)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    m = machine(api)
    add(api, "codex_login", codex_file(), name="ChatGPT")
    with api.app.state.store.transaction() as c:
        ready = H._json(
            c.execute("SELECT readiness FROM runner_states WHERE runner_id=?", (m["runner_id"],)).fetchone()[0]
        )
        ready["isolated"] = True
        ready["bots"]["ops"].update(repository_present=True, configuration_valid=True)
        ready["runtimes"]["pi"] = {"installed": True, "authenticated": "missing"}
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (encode(ready), m["runner_id"]))
    post(api, "chat/ops", {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    assert turn["gateway"] and turn["config"]["waiting_for_sign_in"] == "claude"
    assert not turn.get("attempt_credential") and not turn.get("subscriptions")


@pytest.mark.parametrize("change", ["clear_pick", "reconnect", "remove"])
@pytest.mark.parametrize("using_key", [False, True])
def test_changing_a_codex_key_only_stops_live_turns_using_the_removed_or_replaced_key(api, change, using_key):
    setup(api)
    company(api)
    runtime, model = ("codex", "gpt-6.2-sol") if using_key else ("claude", "claude-sonnet-5-5")
    on(api, "ops", runtime, model)
    m = machine(api, signed_in=True)
    sid = add(api, "openai_key", "sk-" + "c" * 24, name="OpenAI")["id"]
    pick(api, "ops", "codex", sid, kind="key")
    post(api, "chat/ops", {"text": "Summarize the account."})
    turn = claim(api, m)
    assert signed_with(api, turn) == (sid if using_key else None)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-run"}, m["token"])
    needs_confirm = using_key and change != "clear_pick"
    if change == "clear_pick":
        pick(api, "ops", "codex")
    else:

        def update(confirm):
            if change == "remove":
                return api.delete(f"/api/v2/model-subscriptions/{sid}", headers=headers(), params={"confirm": confirm})
            return api.post(
                f"/api/v2/model-subscriptions/{sid}",
                headers=headers(),
                json={"secret": "sk-" + "d" * 24, "confirm": confirm},
            )

        response = update(False)
        if needs_confirm or change == "remove":
            assert response.status_code == 409 and response.json()["error"]["running"] == int(needs_confirm)
            response = update(True)
        assert response.status_code == 200, response.text
    assert bool(post(api, f"attempts/{turn['id']}/renew", {}, m["token"]).get("stop")) is needs_confirm


@pytest.mark.parametrize("blocked", ["held", "rejected"])
def test_a_paid_by_provider_is_rechecked_before_the_turn_starts(api, blocked):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    m = machine(api, signed_in=True)
    sid = add(api)["id"]
    pick(api, "ops", "claude", sid)
    post(api, "chat/ops", {"text": "Summarize the account."})
    turn = claim(api, m)
    if blocked == "held":
        hold_plan(api, sid)
    else:
        with api.app.state.store.transaction() as c:
            MS._status(c, sid, "needs_reconnect", "Synthetic refusal")
    response = api.post(
        f"/api/v2/attempts/{turn['id']}/started", headers=headers(m["token"]), json={"thread_id": "t-acme"}
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "payer_wait"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0] == "queued"


def test_members_manage_only_their_own_plans_and_ownership_cannot_transfer(api):
    setup(api)
    company(api)
    mine = add(api, token="cara-test")
    assert mine["owner_id"] == "human:cara" and mine["owner_name"] == mine["added_by_name"] != ""
    assert add(api, token="cara-test")["id"] != mine["id"]
    plan = f"model-subscriptions/{mine['id']}"
    for owner in ("ana", "human:eve", "bot:ops", "tico-support", "", "service:x"):
        refused = post(
            api,
            "model-subscriptions",
            {"kind": "claude_token", "secret": TOKEN, "owner_id": owner},
            "cara-test",
            expected=422,
        )
        assert refused["error"]["code"] == "owner"
    post(api, plan, {"owner_id": "ben"}, "ben-test", expected=422)
    assert post(api, plan, {"name": "Max"}, "cara-test")["name"] == "Max"
    assert post(api, plan, {"secret": OTHER}, "cara-test")["revision"] == 2
    assert post(api, plan, {"name": "Admin rename"}, "ben-test")["owner_id"] == "human:cara"

    owner_plan = add(api)
    foreign = f"model-subscriptions/{owner_plan['id']}"
    post(api, foreign, {"name": "Rename"}, "cara-test", expected=403)
    post(api, foreign, {"secret": OTHER}, "cara-test", expected=403)
    assert api.delete(f"/api/v2/{foreign}", headers=headers("cara-test")).status_code == 403
    assert api.delete(f"/api/v2/{plan}?confirm=1", headers=headers("cara-test")).json()["deleted"]
    assert api.delete(f"/api/v2/{foreign}?confirm=1", headers=headers("ben-test")).json()["deleted"]


def test_members_save_and_manage_their_own_api_keys(api):
    setup(api)
    company(api, enabled=["openai"])
    keys = [
        add(api, "anthropic_key", "sk-ant-api03-" + str(n) * 20, name=f"Key {n}", token="cara-test") for n in range(3)
    ]
    assert {k["owner_id"] for k in keys} == {"human:cara"}
    assert len({k["id"] for k in keys}) == 3
    with api.app.state.store.read() as c:
        from backend import providers

        assert "anthropic" not in providers.load(c, api.app.state.store.settings)["enabled"]
    refused = post(
        api,
        "model-subscriptions",
        {"kind": "openai_key", "secret": "sk-" + "c" * 24, "name": "OpenAI", "owner_id": "human:ana"},
        "cara-test",
        expected=422,
    )
    assert refused["error"]["code"] == "owner"
    shared = post(
        api,
        "model-subscriptions",
        {"kind": "openai_key", "secret": "sk-" + "d" * 24, "owner_id": "cara"},
        "ben-test",
    )
    assert shared["owner_id"] == "human:cara" and shared["added_by"] == "human:ben"
    key = f"model-subscriptions/{keys[0]['id']}"
    post(api, key, {"owner_id": "human:ana"}, expected=422)
    post(api, key, {"name": "Rotated", "secret": "sk-ant-replacement-0000000000"}, "cara-test")
    post(api, key, {"name": "Admin rename"}, "ben-test")
    api.app.state.store.settings.test_identities["delegated"] = Identity(
        "human:cara", "human", email="cara@acme.example", via="assistant"
    )
    post(api, key, {"secret": "sk-ant-again-0000000000"}, "delegated", expected=403)
    assert api.delete(f"/api/v2/{key}", headers=headers("cara-test")).json()["deleted"]


def test_plan_live_turn_limit_defaults_and_uses_provider_management_rights(api):
    setup(api)
    plan = add(api, token="cara-test")
    assert plan["max_live_turns"] == 20
    sid = plan["id"]
    route = f"model-subscriptions/{sid}"
    catalog = "settings/catalog/models.subscription.change"
    for actor, limit in (("cara-test", 12), ("ben-test", 200)):
        body = {"max_live_turns": limit}
        result = post(api, catalog + "/plan", {"id": sid, "value": body}, actor)
        assert result["run"] == {"method": "POST", "path": route, "body": body}
        assert post(api, route, body, actor)["max_live_turns"] == limit
    other = add(api)["id"]
    body = {"max_live_turns": 5}
    denied = post(api, f"model-subscriptions/{other}", body, "cara-test", expected=403)
    assert denied["error"]["code"] == "forbidden"
    post(api, catalog + "/plan", {"id": other, "value": body}, "cara-test", expected=403)
    for invalid in (0, 201, 12.5, True):
        post(api, route, {"max_live_turns": invalid}, "cara-test", expected=422)
    assert post(api, route, {"name": "Renamed plan"}, "cara-test")["max_live_turns"] == 200
    assert post(api, route, {"secret": OTHER}, "cara-test")["max_live_turns"] == 200
    assert next(s for s in get(api, "model-subscriptions")["subscriptions"] if s["id"] == sid)["max_live_turns"] == 200

    key = add(api, "anthropic_key", "sk-ant-replacement-0000000000")
    assert "max_live_turns" not in key
    post(api, f"model-subscriptions/{key['id']}", body, expected=422)


def usage_of(api, sid):
    return next(s for s in listed(api) if s["id"] == sid)["usage"]


def window_reading(used, resets_in, reported_ago=timedelta(0), origin=None, subscription_id=None):
    """A usage window as a computer reports it: `used` percent (None when the plan sends none), resetting `resets_in`
    after the reading, which was taken `reported_ago` ago, and where it came from: `origin` "subscription" for a turn that
    signed in with plan `subscription_id`, "login" for the computer's own login, None for a runner that sends neither."""
    reported = datetime.now(timezone.utc) - reported_ago
    return {
        "used_percent": used,
        "resets_at": (reported + resets_in).isoformat(),
        "reported_at": reported.isoformat(),
        "origin": origin,
        "subscription_id": subscription_id,
    }


def login_window(used, resets_in, reported_ago=timedelta(0)):
    """A usage window the computer's own login reports: a background read, or a turn that ran on that login."""
    return window_reading(used, resets_in, reported_ago, origin="login")


NOT_SINCE = "No usage reported since this subscription was added"


def runtime_state(account=None, **windows):
    """A runtime as a computer's readiness reports it on its ordinary home: authenticated (as `account`'s email when
    given), with its windows (`weekly`, `five_hour`)."""
    state = {"installed": True, "authenticated": "ready", **windows}
    return {**state, "account": {"email": account}} if account else state


def home_beat(api, m, **runtimes):
    """A heartbeat from a computer on its ordinary home: readiness names no profile ("", so no profile row) and carries
    each runtime's windows itself."""
    return post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["model_subscriptions_v1", "computer_logins_v1", agent_subscriptions.CAPABILITY],
            "readiness": {
                "schema_version": 1,
                "bots": {"ops": {"runtime": next(iter(runtimes), "claude"), "ready": True}},
                "computer_profile": "",
                "runtimes": runtimes,
            },
        },
        token=m["token"],
    )


def turn_on(api, m, sid, runtime="claude", bot="ops"):
    """A turn of `bot` on computer `m` that signs in with plan `sid` (given to `m` for `runtime` first), still running:
    the readings it reports while it runs are this plan's (their origin, model_subscriptions.provenance)."""
    on(api, bot, runtime, "gpt-6.2-sol" if runtime == "codex" else "claude-sonnet-5-5")
    pick(api, bot, runtime, sid)
    post(api, "chat/" + bot, {"text": "Summarize the Acme account."})
    turn = claim(api, m)
    assert turn and signed_with(api, turn) == sid
    return turn


def test_a_chatgpt_login_reading_on_an_ordinary_home_counts_only_for_the_account_the_plan_is_signed_in_as(api):
    setup(api)
    company(api)
    on(api, "ops", "codex", "gpt-6.2-sol")
    sid = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    m = runner(api, label="Plan Mac")
    assign(api, m, "ops")
    home_beat(api, m, codex=runtime_state(account="ana@acme.example"))
    turn_on(api, m, sid, runtime="codex")
    # The computer's own login is the plan's account, so its background read is the plan's usage.
    home_beat(api, m, codex=runtime_state(account="ana@acme.example", weekly=login_window(64, timedelta(days=3))))
    assert usage_of(api, sid)["used_pct"] == 64
    # The same computer signed in as someone else: that account's usage is not this plan's.
    home_beat(api, m, codex=runtime_state(account="someone@else.example", weekly=login_window(99, timedelta(days=3))))
    assert usage_of(api, sid)["reason"] == NOT_SINCE
    # A reading that names no account cannot be attributed to the plan either.
    home_beat(api, m, codex=runtime_state(weekly=login_window(50, timedelta(days=3))))
    assert usage_of(api, sid)["reason"] == NOT_SINCE


WEEKLY_LIMIT = "You've hit your weekly limit · resets Dec 1, 5am (UTC)"


def hold_week(api, sid, since):
    """A plan held on its weekly limit until days away, met at `since` (TIDY's Nov 26 hold)."""
    with api.app.state.store.transaction() as c:
        login_holds._save(
            c,
            {
                "runner_id": "",
                "profile": login_holds.subscription_login(sid),
                "runtime": "claude",
                "until": H.shift(H.now(), seconds=4 * 86400),
                "since": since,
                "streak": 1,
                "error": WEEKLY_LIMIT,
            },
        )


def test_try_now_on_a_held_plan_ends_its_hold_for_one_probe_and_keeps_the_window(api):
    setup(api)
    company(api)
    sid = add(api)["id"]
    hold_week(api, sid, since=H.now())
    post(api, f"model-subscriptions/{sid}/try-now", {}, "cara-test", expected=403)
    with api.app.state.store.read() as c:
        before = login_holds.get(c, "", login_holds.subscription_login(sid), "claude")["until"]
    post(api, f"model-subscriptions/{sid}/try-now", {})
    with api.app.state.store.read() as c:
        hold = login_holds.get(c, "", login_holds.subscription_login(sid), "claude")
    assert hold["until"] <= H.now() and hold["cut"] == before
    assert "quota_hold_until" not in usage_of(api, sid)
    post(api, f"model-subscriptions/{sid}/try-now", {})  # nothing held: left as it is


def test_a_claude_hold_retries_in_30_minutes_and_shows_the_reset_its_notice_named(api):
    # A session limit two hours out: Tico still tries again after 30 minutes (login_holds.MAX_HOLD_SECONDS), and the
    # row shows the plan's own reset, on its 5-hour window as the notice names it.
    setup(api)
    company(api)
    sid = add(api)["id"]
    login = login_holds.subscription_login(sid)
    hit = H.now()
    notice = limit_notice_soon().replace("your limit", "your session limit")
    reset = login_holds.reset_from_text(notice, hit)
    with api.app.state.store.transaction() as c:
        hold = login_holds.record(c, "", login, "claude", hit, reset, error=notice)
    assert hold["until"] == login_holds._iso(H.parse_ts(hit) + timedelta(seconds=login_holds.MAX_HOLD_SECONDS))
    assert hold["reset_at"] == login_holds._iso(reset) and hold["reset"]
    usage = usage_of(api, sid)
    assert usage["window"] == "5h" and usage["used_pct"] == 100
    assert H.parse_ts(usage["resets_at"]) == reset == H.parse_ts(usage["quota_hold_until"])
    # A notice that names no reset is held, and shown, for the 30 minutes as before.
    with api.app.state.store.transaction() as c:
        login_holds.clear(c, "", login, "claude")
        hold = login_holds.record(c, "", login, "claude", hit, None, error="You've hit your usage limit.")
    assert "reset_at" not in hold
    usage = usage_of(api, sid)
    assert usage["resets_at"] == usage["quota_hold_until"] == hold["until"] and usage["window"] is None
    # Past the 30 minutes the probe may go: a plan with no reading still shows its limit until the named reset, and
    # one whose usage is reported shows that reading, as before.
    hit = H.shift(H.now(), seconds=-31 * 60)
    with api.app.state.store.transaction() as c:
        login_holds.clear(c, "", login, "claude")
        login_holds.record(c, "", login, "claude", hit, login_holds.reset_from_text(notice, hit), error=notice)
        assert login_holds.holding(c, "", login, "claude") is None
    usage = usage_of(api, sid)
    assert usage["used_pct"] == 100 and H.parse_ts(usage["resets_at"]) == reset and "quota_hold_until" not in usage
    with api.app.state.store.transaction() as c:
        save_metadata(c, SR.plan_key(sid), {"turn_weekly": window_reading(64, timedelta(days=3))})
    assert usage_of(api, sid)["used_pct"] == 64


def listing_statements(api, monkeypatch):
    """GET /api/v2/model-subscriptions after one warm-up read, and the SQL statements that request ran."""
    import contextlib
    from backend.tests.helpers.statement_scope import measuring, recorder

    store, seen = api.app.state.store, []
    get(api, "model-subscriptions")
    with monkeypatch.context() as patched:
        for name in ("read", "read_transaction"):

            def traced(opened=getattr(store, name)):
                @contextlib.contextmanager
                def borrowed():
                    with opened() as c:
                        c.set_trace_callback(recorder(seen))
                        try:
                            yield c
                        finally:
                            c.set_trace_callback(None)

                return borrowed()

            patched.setattr(store, name, traced)
        with measuring(seen):
            get(api, "model-subscriptions")
    return seen


def join_home(api, label, claude, codex, used):
    m = runner(api, label=label)
    home_beat(
        api,
        m,
        claude=runtime_state(weekly=window_reading(used, timedelta(days=3))),
        codex=runtime_state(account="ana@acme.example"),
    )
    bot = "usage-" + label.lower().replace(" ", "-")
    post(api, "bots", {"slug": bot, "display_name": label, "status": "active", "runner_id": m["runner_id"]})
    pick(api, bot, "claude", claude)
    pick(api, bot, "codex", codex)


def test_the_plan_list_runs_the_same_queries_however_many_computers_it_has(api, monkeypatch):
    setup(api)
    company(api)
    claude = add(api)["id"]
    codex = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    for i in range(3):
        join_home(api, f"Mac {i}", claude, codex, 10 + i)
    few = listing_statements(api, monkeypatch)
    for i in range(3, 12):
        join_home(api, f"Mac {i}", claude, codex, 10 + i)
    many = listing_statements(api, monkeypatch)
    assert any("FROM agent_subscriptions" in sql for sql in many)
    assert len(many) == len(few)
    assert [len(row["computers"]) for row in listed(api)] == [12, 12]


def test_each_subscription_lists_only_visible_agents_that_pick_it_even_when_broken(api):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    on(api, "cpo", "codex", "gpt-6.2-sol")
    m = machine(api)
    assign(api, m, "cpo")
    plan = add(api, name="Plan A", token="cara-test")["id"]
    spare = add(api, secret=OTHER, name="Plan B", token="cara-test")["id"]
    pick(api, "ops", "claude", plan)  # before the ChatGPT plan, which starts only agents nobody picked a payer for
    chatgpt = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
    pick(api, "cpo", "codex", chatgpt)
    with api.app.state.store.read() as c:
        ops, cpo = H.resolve_bot(c, "ops")["id"], H.resolve_bot(c, "cpo")["id"]

    def agents():  # the company's other bots share the computer; these two stand for them
        return {s["id"]: {a["id"]: a["fallback"] for a in s["agents"] if a["id"] in (ops, cpo)} for s in listed(api)}

    assert agents() == {plan: {ops: False}, spare: {}, chatgpt: {cpo: False}}
    with api.app.state.store.transaction() as c:
        config = BS.read(c, "cpo")
        config["fallback"] = {"harness": "claude", "model": "claude-sonnet-5-5"}
        BS.write(c, "cpo", config)
        MS._status(c, plan, "needs_reconnect", "expired")
        unrelated_task_managers(c, cpo)
        restrict(c, cpo, see={"everyone": True}, read={"people": ["ana"]})
    assert agents()[plan] == {ops: False}
    pick(api, "cpo", "claude", plan)
    assert agents()[plan] == {ops: False, cpo: False}
    member_rows = {s["id"]: s for s in listed(api, "cara-test")}
    assert ops in {a["id"] for a in member_rows[plan]["agents"]}
    assert all(a["id"] != cpo for s in member_rows.values() for a in s["agents"])
    assert member_rows[plan]["removal_agents"] == 1
    pick(api, "ops", "claude", person="cara")
    member_rows = {s["id"]: s for s in listed(api, "cara-test")}
    assert member_rows[plan]["removal_agents"] == member_rows[spare]["removal_agents"] == 0
    assert api.delete(f"/api/v2/model-subscriptions/{spare}", headers=headers("cara-test")).status_code == 200
    assert next(s for s in listed(api, "cara-test") if s["id"] == plan)["removal_agents"] == 1


def test_only_provider_owners_and_admins_see_previews_and_refusal_details(api):
    setup(api)
    company(api)
    email = "cara@acme.example"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE humans SET name='Casey' WHERE id='cara'")
    plan = post(api, "model-subscriptions", {"kind": "codex_login", "secret": codex_file(email=email)}, "cara-test")
    # Older rows may name someone other than the person who added the plan.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET added_by='human:ben' WHERE id=?", (plan["id"],))
    assert plan["name"] == "Casey's ChatGPT plan" and plan["expired"] is False
    refusal = f"The provider refused the sign-in for {email}"
    with api.app.state.store.transaction() as c:
        MS._status(c, plan["id"], "needs_reconnect", refusal)
    [admin] = listed(api, "ben-test")
    assert admin["preview"] == email and admin["status_detail"] == refusal
    post(api, "access/humans/ben", {"role": "member"})
    [member] = listed(api, "ben-test")
    assert member["preview"] == "" and member["usage"] == plan["usage"] and not member["can_remove"]
    assert member["status"] == "needs_reconnect" and member["status_detail"] == "The provider refused it"
    for token in ("cara-test", "ana-test"):
        [owner] = listed(api, token)
        assert owner["preview"] == email and owner["status_detail"] == refusal
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE humans SET name='' WHERE id='cara'")
        c.execute("UPDATE humans SET name=email WHERE id='ben'")
        c.execute("UPDATE humans SET name=email WHERE id='ana'")
    assert add(api, name=None)["name"] == "Claude plan"
    key = add(api, "anthropic_key", secret="sk-ant-api-" + "c" * 24, name="Company API")
    personal_key = add(api, "anthropic_key", secret="sk-ant-api-" + "d" * 24, token="cara-test")
    with api.app.state.store.transaction() as c:
        MS._status(c, personal_key["id"], "needs_reconnect", refusal)
    for token in ("cara-test", "ana-test"):
        row = next(s for s in listed(api, token) if s["id"] == personal_key["id"])
        assert row["preview"] == personal_key["preview"] and row["status_detail"] == refusal
    for token in ("ben-test", "ana-test"):
        rows = {s["id"]: s for s in listed(api, token)}
        assert rows[plan["id"]]["owner_name"] == rows[plan["id"]]["added_by_name"] == "A teammate"
        assert rows[key["id"]]["preview"] == (key["preview"] if token == "ana-test" else "")
        if token == "ben-test":
            assert email not in json.dumps(rows[plan["id"]])
            assert rows[personal_key["id"]]["preview"] == ""
            assert rows[personal_key["id"]]["status_detail"] == "The provider refused it"


@pytest.mark.parametrize("provider", ["codex_login", "openai_key"])
def test_only_the_agents_chatgpt_pick_can_supply_a_codex_shell_login(api, provider):
    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    m = machine(api, signed_in=True)
    plan = provider == "codex_login"
    sid = add(api, provider, codex_file() if plan else "sk-" + "c" * 24)["id"]
    pick(api, "ops", "codex", sid, kind="plan" if plan else "key")
    post(api, "chat/ops", {"text": "Summarize the account."})
    turn = claim(api, m)
    handed = turn.get("attempt_credential") or {}
    assert (handed.get("shell") or {}).get("id") == (sid if plan else None)
    assert not get(api, "credential-runtime?subscription_runtime=codex", turn["token"]).get("subscriptions")
