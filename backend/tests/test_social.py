"""Social keeps the install's Gateway key and publishes through the outbound approval gate."""

import io
import json
from email.message import Message
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from backend import outbound_actions as OA
from backend.store import H
from backend.tests.helpers.company import bot
from backend.tests.helpers.mcp import call as mcp_call
from backend.tests.helpers.tasks_board import api, get, headers, post  # noqa: F401 - shared app fixture
from clients import cli_spec, gateway, hubcli, hubtools

BASE = "https://gateway.acme.example/v1/gateway"
KEY = "gateway-synthetic"
DESTINATION = "twitter:acct-1"
PLATFORMS = [{"platform": "twitter", "account_id": "acct-1"}]
PUBLISHED = {"post": {"id": "post-1", "status": "published"}}


class Reply(io.BytesIO):
    def __init__(self, body):
        super().__init__(json.dumps(body).encode())


@pytest.fixture
def store(api):
    return api.app.state.store


@pytest.fixture
def network(store, monkeypatch):
    store.settings.gateway_key = KEY
    store.settings.gateway_url = BASE
    seen, answers = [], []

    def send(request, timeout):
        seen.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Reply(answer)

    monkeypatch.setattr(gateway, "_send", send)
    return seen, answers


@pytest.fixture
def bot_token(api):
    return bot(api, "ops")


def error(status, code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    body = io.BytesIO(json.dumps({"error": {"code": code}}).encode())
    return HTTPError(BASE + "/social/posts", status, "", headers, body)


def queue(api, bot_token, occurrence="launch:announcement", *, payload=None, expected=200):
    return post(
        api,
        "outbound-actions",
        {
            "channel": "social",
            "destination": DESTINATION,
            "occurrence_key": occurrence,
            "payload": {"content": "We are live"} if payload is None else payload,
        },
        bot_token,
        expected=expected,
    )


def policy(api, choice):
    response = api.put(
        "/api/v2/outbound-actions/policy", json={"settings": {"social:external": choice}}, headers=headers()
    )
    assert response.status_code == 200, response.text


def attempt(store):
    claim = OA.claim(store)
    assert claim is not None
    return OA.attempt(store, claim)


def test_gateway_social_bounds_and_sanitizes_error_responses():
    def refused(request, timeout):
        assert request.get_method() == "DELETE" and request.full_url == BASE + "/social/accounts/acct-1"
        assert request.get_header("Authorization") == "Bearer " + KEY
        assert request.data is None and timeout == 3
        raise error(403, "private provider answer")

    with pytest.raises(gateway.GatewayError) as denied:
        gateway.social(KEY, BASE + "/", "DELETE", "/accounts/acct-1", timeout=3, opener=refused)
    assert (denied.value.status, denied.value.code) == (403, "gateway_error")

    def too_large(request, timeout):
        return io.BytesIO(b" " * (4 * 1024 * 1024 + 1))

    with pytest.raises(gateway.GatewayError) as large:
        gateway.social(KEY, BASE, "GET", "accounts", opener=too_large)
    assert (large.value.status, large.value.code) == (502, "response_too_large")


def test_bot_post_waits_for_approval_and_reuses_its_occurrence_key(api, store, network, bot_token):
    seen, answers = network
    row = queue(api, bot_token)["action"]
    assert (row["state"], row["audience"]) == ("waiting_approval", "external")
    assert OA.claim(store) is None and not seen
    path = f"outbound-actions/{row['id']}"
    shown = get(api, path)
    approved = post(api, path + "/approve", {"shown_hash": shown["shown_hash"]})
    assert approved["action"]["state"] == "queued"
    answers.append(PUBLISHED)
    assert attempt(store) == "done"
    assert queue(api, bot_token)["action"]["id"] == row["id"]
    (request,) = seen
    assert request.full_url == BASE + "/social/posts" and request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer " + KEY
    assert request.get_header("Idempotency-key") == "launch:announcement"
    assert json.loads(request.data) == {"content": "We are live", "platforms": PLATFORMS, "publish_now": True}
    assert get(api, path)["action"]["receipt"] == {
        "post_id": "post-1",
        "status": "published",
        "platforms": PLATFORMS,
    }


def test_policy_can_block_a_post_or_send_a_scheduled_thread_directly(api, store, network, bot_token):
    seen, answers = network
    policy(api, "never")
    assert queue(api, bot_token, "blocked")["action"]["state"] == "blocked"
    assert OA.claim(store) is None and not seen
    policy(api, "on_their_own")
    payload = {
        "platforms": PLATFORMS,
        "platform_specific_data": {"twitter": {"threadItems": [{"content": "One"}, {"content": "Two"}]}},
        "scheduled_for": "2027-01-01T09:00:00-08:00",
        "timezone": "America/Los_Angeles",
        "media_items": [{"url": "https://media.acme.example/card.png"}],
        "title": "Launch",
    }
    assert queue(api, bot_token, "thread", payload=payload)["action"]["state"] == "queued"
    answers.append({"post": {"id": "post-2", "status": "scheduled"}})
    assert attempt(store) == "done"
    assert json.loads(seen[0].data) == {"content": "", **payload}


def test_malformed_payloads_fail_before_queueing(api, bot_token):
    for payload in (
        {"content": " "},
        {"content": "x", "platforms": []},
        {"content": "x", "platforms": None},
        {"content": "x", "platforms": [{"platform": "twitter", "account_id": 7}]},
        {"content": "x", "publish_now": "yes"},
        {"content": "x", "scheduled_for": "tomorrow"},
        {"content": "x", "scheduled_for": "2027-01-01"},
        {
            "platforms": [{"platform": "linkedin", "account_id": "acct-1"}],
            "platform_specific_data": {"threadItems": [1]},
        },
    ):
        assert queue(api, bot_token, payload=payload, expected=422)["error"]["code"] == "validation"


@pytest.mark.parametrize(
    ("reply", "outcome", "wait"),
    [
        (lambda: error(422, "invalid"), "failed", None),
        (lambda: error(429, "rate_limited", "19"), "requeued", 19),
        (lambda: error(503, "unconfigured"), "requeued", 60),
        (lambda: error(500, "provider_error"), "unknown", None),
        (lambda: TimeoutError(), "unknown", None),
        (lambda: {"post": {}}, "unknown", None),
    ],
)
def test_provider_failures_preserve_whether_the_post_might_have_gone(
    api, store, network, bot_token, reply, outcome, wait
):
    seen, answers = network
    policy(api, "on_their_own")
    row = queue(api, bot_token)["action"]
    answers.append(reply())
    before = H.now()
    assert attempt(store) == outcome and len(seen) == 1
    after = get(api, f"outbound-actions/{row['id']}")["action"]
    if wait is not None:
        assert after["state"] == "queued" and after["provider_attempted_at"] is None
        assert H.shift(before, seconds=wait) <= after["next_attempt_at"] <= H.shift(H.now(), seconds=wait)
        answers.append(PUBLISHED)
        claim = OA.claim(store, after["next_attempt_at"])
        assert claim is not None and OA.attempt(store, claim) == "done"
        assert [request.get_header("Idempotency-key") for request in seen] == ["launch:announcement"] * 2
    else:
        assert after["state"] == outcome and OA.claim(store, H.shift(H.now(), days=2)) is None


def test_unconnected_gateway_leaves_posts_queued_and_reports_disconnected(api, store, bot_token):
    store.settings.gateway_key = ""
    disconnected = {
        "configured": False,
        "gateway_connected": False,
        "profile": None,
        "accounts_count": 0,
    }
    assert api.get("/api/social/status", headers=headers(bot_token)).json() == disconnected
    assert mcp_call(api, "tico_social_status") == (False, disconnected)
    assert api.get("/api/social/accounts", headers=headers(bot_token)).status_code == 503
    for tool in ("accounts", "analytics", "connect", "posts"):
        args = {"platform": "twitter"} if tool == "connect" else {}
        refused, result = mcp_call(api, "tico_social_" + tool, args)
        assert refused and result["error"] == "gateway_unconfigured"
    policy(api, "on_their_own")
    row = queue(api, bot_token)["action"]
    assert attempt(store) == "requeued"
    assert "Connect the Tico Gateway" in get(api, f"outbound-actions/{row['id']}")["action"]["last_error"]


def test_only_an_owner_or_admin_in_person_manages_social_accounts_and_posts(api, store, network, bot_token):
    seen, answers = network
    for token in ("priya-test", bot_token, "ben-via-agent-ops"):
        assert api.post("/api/social/connect", json={"platform": "twitter"}, headers=headers(token)).status_code == 403
        assert api.delete("/api/social/accounts/acct-1", headers=headers(token)).status_code == 403
        assert api.delete("/api/social/posts/post-1", headers=headers(token)).status_code == 403
    forged = {"platform": "twitter", "redirect_url": "https://other.acme.example/settings"}
    assert api.post("/api/social/connect", json=forged, headers=headers()).status_code == 422
    assert not seen

    access = {"profile_id": "profile-1", "platform": "twitter", "auth_url": "https://auth.acme.example", "state": "s"}
    disconnected = {"disconnected": True, "account_id": "acct-1"}
    deleted = {"deleted": True, "post_id": "post-1"}
    answers.extend([access, disconnected, deleted, access])
    assert post(api, "social/connect", {"platform": "twitter"}, "ben-test") == access
    assert json.loads(seen[0].data) == {
        "platform": "twitter",
        "redirect_url": store.settings.public_url + "/settings",
        "welcome": True,
        "brand_name": "Tico",
    }
    assert api.delete("/api/social/accounts/acct-1", headers=headers()).json() == disconnected
    assert api.delete("/api/social/posts/post-1", headers=headers()).json() == deleted
    change = {"platform": "twitter", "redirect_url": store.settings.public_url + "/account"}
    assert api.post("/api/social/connect", json=change, headers=headers()).json() == access
    assert json.loads(seen[-1].data)["redirect_url"] == change["redirect_url"]
    assert [r.get_method() for r in seen] == ["POST", "DELETE", "DELETE", "POST"]


def test_authenticated_routes_pass_through_records_and_bounded_filters(api, network, bot_token):
    seen, answers = network
    status = {"configured": True, "accounts_count": 1, "profile": {"profile_id": "profile-1", "name": "Acme"}}
    accounts = {"profile_id": "profile-1", "accounts": [{"account_id": "acct-1", "platform": "twitter"}]}
    posts = {"profile_id": "profile-1", "posts": [PUBLISHED["post"]]}
    analytics = {"views": 124}
    upload = {"upload_url": "https://upload.acme.example", "public_url": "https://media.acme.example", "expires_in": 30}
    answers.extend([status, accounts, posts, PUBLISHED, analytics, upload, error(429, "rate_limited")])
    paths = (
        ("status", {**status, "gateway_connected": True}),
        ("accounts", accounts),
        ("posts?status=scheduled&limit=3", posts),
        ("posts/post-1", PUBLISHED),
        ("analytics?platform=twitter&from_date=2026-01-02&to_date=2026-01-03&limit=4", analytics),
    )
    assert api.get("/api/social/accounts").status_code == 401
    assert api.get("/api/social/posts?limit=9999", headers=headers(bot_token)).status_code == 422
    for path, expected in paths:
        token = "priya-test" if path == "accounts" else bot_token
        assert api.get("/api/social/" + path, headers=headers(token)).json() == expected
    assert api.post("/api/v2/social/posts", json={"content": "Ready"}, headers=headers(bot_token)).status_code == 405
    payload = {"filename": "card.png", "content_type": "image/png", "size": 200}
    assert post(api, "social/media/presign", payload, bot_token) == upload
    assert json.loads(seen[5].data) == payload
    assert get(api, "social/analytics", bot_token, expected=429)["error"]["code"] == "rate_limited"
    assert all(request.get_header("Authorization") == "Bearer " + KEY for request in seen)
    assert parse_qs(urlsplit(seen[2].full_url).query) == {"status": ["scheduled"], "limit": ["3"]}
    assert parse_qs(urlsplit(seen[4].full_url).query) == {
        "platform": ["twitter"],
        "from_date": ["2026-01-02"],
        "to_date": ["2026-01-03"],
        "limit": ["4"],
    }


def test_cli_and_mcp_queue_through_the_same_gate():
    class Recorder:
        def post(self, path, body=None, key=None):
            return path, body, key

    args = hubcli.parser().parse_args(
        ["social", "post", "--to", DESTINATION, "--key", "launch", "--payload", '{"content":"Ready"}']
    )
    command = cli_spec.of(args)
    assert command is not None
    assert command.call(Recorder(), args)[:2] == (
        "outbound-actions",
        {
            "channel": "social",
            "operation": "post",
            "destination": DESTINATION,
            "occurrence_key": "launch",
            "payload": {"content": "Ready"},
        },
    )
    assert (
        hubtools.BY_NAME["tico_social_post"]["fn"](
            Recorder(),
            {"destination": DESTINATION, "occurrence_key": "launch", "payload": {"content": "Ready"}, "task": "task-1"},
        )[1]["task_id"]
        == "task-1"
    )
    bot_tools = {tool["name"] for tool in hubtools.listing(kind="bot")}
    assert "tico_social_post" in bot_tools and "tico_social_connect" not in bot_tools
