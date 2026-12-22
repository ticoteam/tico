"""Social keeps the install's Gateway key and publishes through the outbound approval gate."""

import io
import json
from email.message import Message
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

import pytest

from backend import outbound_actions as OA
from backend.store import H
from backend.tests.helpers.company import bot
from backend.tests.helpers.mcp import call as mcp_call
from backend.tests.helpers.tasks_board import api, get, headers, post  # noqa: F401 - shared app fixture
from clients import bot_files, cli_spec, gateway, hubcli, hubtools
from clients.tico import APIError

BASE = "https://gateway.acme.example/v1/gateway"
KEY = "gateway-synthetic"
DESTINATION = "twitter:acct-1"
PLATFORMS = [{"platform": "twitter", "account_id": "acct-1"}]
DELIVERED = [
    {
        **PLATFORMS[0],
        "profile_id": "profile-1",
        "status": "published",
        "published_at": "2026-12-07T20:00:00Z",
        "platform_post_url": "https://social.acme.example/posts/123",
        "error_message": None,
        "error_category": None,
    },
]
PUBLISHED = {
    "post": {
        "post_id": "post-1",
        "profile_id": "profile-1",
        "status": "published",
        "platforms": DELIVERED,
        "error_message": None,
        "error_category": None,
    },
}


class Reply(io.BytesIO):
    def __init__(self, body, status):
        super().__init__(json.dumps(body).encode())
        self.status = status


@pytest.fixture
def store(api):
    return api.app.state.store


@pytest.fixture
def network(store, monkeypatch):
    store.settings.gateway_key = KEY
    store.settings.gateway_url = BASE
    seen, answers, timeouts = [], [], []

    def send(request, timeout):
        seen.append(request)
        timeouts.append(timeout)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status = 201 if request.get_method() == "POST" and request.full_url == BASE + "/social/posts" else 200
        return Reply(answer, status)

    monkeypatch.setattr(gateway, "_send", send)
    return seen, answers, timeouts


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
        assert timeout == 30
        return io.BytesIO(b" " * (4 * 1024 * 1024 + 1))

    with pytest.raises(gateway.GatewayError) as large:
        gateway.social(KEY, BASE, "GET", "accounts", opener=too_large)
    assert (large.value.status, large.value.code) == (502, "response_too_large")


def test_gateway_social_preserves_hq_error_codes():
    for status, code in (
        (404, "account_not_found"),
        (404, "post_not_found"),
        (404, "profile_not_found"),
        (409, "in_progress"),
        (409, "idempotency_conflict"),
        (409, "reconciliation_required"),
        (503, "platform_disabled"),
        (503, "provider_unavailable"),
        (429, "provider_rate_limited"),
        (502, "provider_error"),
        (422, "invalid_request"),
        (422, "invalid_idempotency_key"),
        (503, "unconfigured"),
        (403, "install_required"),
        (429, "cap_reached"),
        (429, "out_of_credit"),
        (429, "rate_limited"),
    ):

        def refuse(request, timeout, failure=error(status, code)):
            raise failure

        with pytest.raises(gateway.GatewayError) as refused:
            gateway.social(KEY, BASE, "GET", "status", opener=refuse)
        assert (refused.value.status, refused.value.code) == (status, code)


def test_bot_post_waits_for_approval_and_uses_its_action_id_at_hq(api, store, network, bot_token):
    seen, answers, timeouts = network
    occurrence = "Lancement à Montréal " * 12
    row = queue(api, bot_token, occurrence)["action"]
    assert (row["state"], row["audience"]) == ("waiting_approval", "external")
    assert OA.claim(store) is None and not seen
    path = f"outbound-actions/{row['id']}"
    shown = get(api, path)
    approved = post(api, path + "/approve", {"shown_hash": shown["shown_hash"]})
    assert approved["action"]["state"] == "queued"
    answers.append(PUBLISHED)
    assert attempt(store) == "done"
    assert queue(api, bot_token, occurrence)["action"]["id"] == row["id"]
    (request,) = seen
    assert request.full_url == BASE + "/social/posts" and request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer " + KEY
    assert request.get_header("Idempotency-key") == row["id"]
    assert timeouts == [100] and 100 < OA.STALE
    assert json.loads(request.data) == {"content": "We are live", "platforms": PLATFORMS, "publish_now": True}
    assert get(api, path)["action"]["receipt"] == {
        "post_id": "post-1",
        "status": "published",
        "platforms": DELIVERED,
        "error_message": None,
        "error_category": None,
    }


def test_policy_can_block_a_post_or_send_a_scheduled_thread_directly(api, store, network, bot_token):
    seen, answers, _ = network
    policy(api, "never")
    assert queue(api, bot_token, "blocked")["action"]["state"] == "blocked"
    assert OA.claim(store) is None and not seen
    policy(api, "on_their_own")
    payload = {
        "platforms": PLATFORMS,
        "platform_specific_data": {"twitter": {"threadItems": [{"content": "One"}, {"content": "Two"}]}},
        "scheduled_for": "2027-01-01T09:00:00-08:00",
        "publish_now": False,
        "timezone": "America/Los_Angeles",
        "title": "Launch",
    }
    assert queue(api, bot_token, "thread", payload=payload)["action"]["state"] == "queued"
    answers.append({"post": {**PUBLISHED["post"], "post_id": "post-2", "status": "scheduled"}})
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
        {"content": "x", "publish_now": True, "scheduled_for": "2027-01-01T09:00:00Z"},
        {"content": "x", "publish_now": False},
        {"content": "x", "publish_now": False, "queued": False},
        {"content": "x", "scheduled_at": "2027-01-01T09:00:00Z"},
        {"content": "x", "schedule_for": "2027-01-01T09:00:00Z"},
        {"content": "x", "queued": "yes"},
        {"content": "x", "queued": True, "publish_now": True},
        {"content": "x", "queued": True, "scheduled_for": "2027-01-01T09:00:00Z"},
        {"content": "x", "queue_id": "queue-1"},
        {"content": "x", "queue_id": "queue-1", "queued": False},
        {"content": "x", "queue_id": "../queue-1", "queued": True},
        {"content": "x", "queue_id": "", "queued": True},
        {"content": "x", "media_items": [{"type": "image"}]},
        {"content": "x", "media_items": ["https://media.acme.example/card.png"]},
        {"media_items": [{"type": "gif", "url": "https://media.acme.example/card.gif"}]},
        {"media_items": [{"type": "image", "url": "http://media.acme.example/card.png"}]},
        {"media_items": [{"type": "image", "url": "https:///card.png"}]},
        {"media_items": [{"type": "video", "url": "https://media.acme.example:bad/post.mp4"}]},
        {"media_items": [{"type": "video", "url": "https://media.acme.example/post.mp4", "size": 42}]},
        {"platform_specific_data": {"threadItems": [{}]}},
        {
            "platforms": [{"platform": "x", "account_id": "acct-1"}],
            "platform_specific_data": {"threadItems": [{"content": "First post"}]},
        },
        {
            "platforms": [{"platform": "linkedin", "account_id": "acct-1"}],
            "platform_specific_data": {"threadItems": [1]},
        },
    ):
        assert queue(api, bot_token, payload=payload, expected=422)["error"]["code"] == "validation"


def test_a_post_reaches_hq_with_the_one_publication_mode_it_asked_for(api, store, network, bot_token):
    seen, answers, _ = network
    policy(api, "on_their_own")
    queued = {"queued": True, "queue_id": "queue-1"}
    for index, (asked, sent) in enumerate(
        (
            ({}, {"publish_now": True}),
            ({"queued": False}, {"publish_now": True}),
            (queued, queued),
            ({"queued": True, "publish_now": False}, {"queued": True, "publish_now": False}),
            ({"scheduled_for": "2027-01-01T09:00:00Z", "queued": False}, {"scheduled_for": "2027-01-01T09:00:00Z"}),
        )
    ):
        assert queue(api, bot_token, f"mode-{index}", payload={"content": "x", **asked})["action"]["state"] == "queued"
        answers.append(PUBLISHED)
        assert attempt(store) == "done"
        assert json.loads(seen[-1].data) == {"content": "x", "platforms": PLATFORMS, **sent}


def test_an_x_thread_can_go_out_beside_other_platforms(api, store, network, bot_token):
    seen, answers, _ = network
    policy(api, "on_their_own")
    payload = {
        "platforms": [*PLATFORMS, {"platform": "linkedin", "account_id": "acct-2"}],
        "platform_specific_data": {"threadItems": [{"content": "One"}]},
    }
    queue(api, bot_token, payload=payload)
    answers.append(PUBLISHED)
    assert attempt(store) == "done"
    assert json.loads(seen[0].data)["platforms"] == payload["platforms"]


def test_media_only_posts_reach_hq(api, store, network, bot_token):
    seen, answers, _ = network
    policy(api, "on_their_own")
    media = [
        {"type": "image", "url": "https://media.acme.example/card.png?signature=example"},
        {"type": "video", "url": "https://media.acme.example/launch.mp4"},
    ]
    assert queue(api, bot_token, payload={"media_items": media})["action"]["state"] == "queued"
    answers.append(PUBLISHED)
    assert attempt(store) == "done"
    assert json.loads(seen[0].data) == {
        "content": "",
        "platforms": PLATFORMS,
        "media_items": media,
        "publish_now": True,
    }


@pytest.mark.parametrize(
    ("reply", "outcome", "wait"),
    [
        (lambda: error(422, "invalid_request"), "failed", None),
        (lambda: error(429, "rate_limited", "19"), "requeued", 19),
        (lambda: error(503, "unconfigured"), "requeued", 60),
        (lambda: error(503, "provider_unavailable", "11"), "requeued", 11),
        (lambda: error(503, "platform_disabled"), "requeued", 60),
        (lambda: error(503, "unavailable"), "requeued", 60),
        (lambda: error(503, "future_code", "7"), "requeued", 7),
        (lambda: error(409, "idempotency_conflict"), "failed", None),
        (lambda: error(409, "in_progress"), "unknown", None),
        (lambda: error(409, "reconciliation_required"), "unknown", None),
        (lambda: error(500, "provider_error"), "unknown", None),
        (lambda: TimeoutError(), "unknown", None),
        (lambda: {"post": {}}, "unknown", None),
    ],
)
def test_provider_failures_preserve_whether_the_post_might_have_gone(
    api, store, network, bot_token, reply, outcome, wait
):
    seen, answers, _ = network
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
        assert [request.get_header("Idempotency-key") for request in seen] == [row["id"]] * 2
    else:
        assert after["state"] == outcome and OA.claim(store, H.shift(H.now(), days=2)) is None


def test_hq_failed_post_is_refused_even_after_http_success(api, store, network, bot_token):
    _, answers, _ = network
    policy(api, "on_their_own")
    row = queue(api, bot_token)["action"]
    failure = {"status": "failed", "error_category": "account", "error_message": "Account needs reconnection"}
    answers.append({"post": {**PUBLISHED["post"], **failure, "platforms": [{**DELIVERED[0], **failure}]}})
    assert attempt(store) == "failed"
    settled = get(api, f"outbound-actions/{row['id']}")["action"]
    assert settled["state"] == "failed"
    assert "account" in settled["last_error"] and "Account needs reconnection" in settled["last_error"]
    assert OA.claim(store, H.shift(H.now(), days=2)) is None


def test_hq_partial_post_preserves_platform_results_without_retrying(api, store, network, bot_token):
    seen, answers, _ = network
    policy(api, "on_their_own")
    failed_target = {"platform": "linkedin", "account_id": "acct-2"}
    row = queue(api, bot_token, payload={"content": "Launch", "platforms": [*PLATFORMS, failed_target]})["action"]
    platforms = [
        *DELIVERED,
        {
            **failed_target,
            "status": "failed",
            "error_category": "account",
            "error_message": "Account needs reconnection",
            "url": None,
        },
    ]
    result = {
        "post_id": "post-1",
        "status": "partial",
        "platforms": platforms,
        "error_category": "partial_publish",
        "error_message": "One platform failed",
    }
    answers.append({"post": {**PUBLISHED["post"], **result}})
    assert attempt(store) == "done"
    settled = get(api, f"outbound-actions/{row['id']}")["action"]
    assert settled["state"] == "done" and settled["receipt"] == result
    assert OA.claim(store, H.shift(H.now(), days=2)) is None and len(seen) == 1


def test_social_receipt_accepts_legacy_id_and_prefers_post_id(api, store, network, bot_token):
    _, answers, _ = network
    policy(api, "on_their_own")
    for fields, expected in (({"id": "legacy"}, "legacy"), ({"id": "legacy", "post_id": "current"}, "current")):
        row = queue(api, bot_token, expected)["action"]
        answers.append({"post": {"status": "published", "platforms": DELIVERED, **fields}})
        assert attempt(store) == "done"
        assert get(api, f"outbound-actions/{row['id']}")["action"]["receipt"]["post_id"] == expected


def test_unconnected_gateway_leaves_posts_queued_and_reports_disconnected(api, store, bot_token):
    store.settings.gateway_key = ""
    disconnected = {
        "configured": False,
        "gateway_connected": False,
        "profile": None,
        "accounts_count": 0,
    }
    assert api.get("/api/v2/social/status", headers=headers(bot_token)).json() == disconnected
    assert mcp_call(api, "tico_social_status") == (False, disconnected)
    assert api.get("/api/v2/social/accounts", headers=headers(bot_token)).status_code == 503
    for tool in (
        "accounts",
        "analytics",
        "connect",
        "posts",
        "comments",
        "reviews",
        "conversations",
        "mentions",
        "queue_slots",
        "post_get",
        "post_update",
        "post_delete",
        "queue_set",
    ):
        args = {"platform": "twitter"} if tool == "connect" else {}
        if tool.startswith("post_"):
            args = {"post_id": "post-1", **({"content": "x"} if tool == "post_update" else {})}
        if tool == "queue_set":
            args = {"timezone": "Etc/UTC", "slots": []}
        refused, result = mcp_call(api, "tico_social_" + tool, args)
        assert refused and result["error"] == "gateway_unconfigured"
    policy(api, "on_their_own")
    row = queue(api, bot_token)["action"]
    assert attempt(store) == "requeued"
    assert "Connect the Tico Gateway" in get(api, f"outbound-actions/{row['id']}")["action"]["last_error"]


def test_only_an_owner_or_admin_in_person_manages_social_accounts_and_posts(api, store, network, bot_token):
    seen, answers, timeouts = network
    for token in ("priya-test", bot_token, "ben-via-agent-ops"):
        assert (
            api.post("/api/v2/social/connect", json={"platform": "twitter"}, headers=headers(token)).status_code == 403
        )
        assert api.delete("/api/v2/social/accounts/acct-1", headers=headers(token)).status_code == 403
        assert api.delete("/api/v2/social/posts/post-1", headers=headers(token)).status_code == 403
    forged = {"platform": "twitter", "redirect_url": "https://other.acme.example/settings"}
    assert api.post("/api/v2/social/connect", json=forged, headers=headers()).status_code == 422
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
    assert api.delete("/api/v2/social/accounts/acct-1", headers=headers()).json() == disconnected
    assert api.delete("/api/v2/social/posts/post-1", headers=headers()).json() == deleted
    change = {"platform": "twitter", "redirect_url": store.settings.public_url + "/account"}
    assert api.post("/api/v2/social/connect", json=change, headers=headers()).json() == access
    assert json.loads(seen[-1].data)["redirect_url"] == change["redirect_url"]
    assert [r.get_method() for r in seen] == ["POST", "DELETE", "DELETE", "POST"]
    assert timeouts == [30] * 4


def test_authenticated_routes_pass_through_records_and_bounded_filters(api, network, bot_token):
    seen, answers, timeouts = network
    status = {"configured": True, "accounts_count": 1, "profile": {"profile_id": "profile-1", "name": "Acme"}}
    accounts = {"profile_id": "profile-1", "accounts": [{"account_id": "acct-1", "platform": "twitter"}]}
    posts = {"profile_id": "profile-1", "posts": [PUBLISHED["post"]]}
    analytics = {"views": 124}
    upload = {"upload_url": "https://upload.acme.example", "public_url": "https://media.acme.example", "expires_in": 30}
    page = {**posts, "next_cursor": "page+2"}
    answers.extend([status, accounts, posts, page, PUBLISHED, analytics, upload, error(429, "rate_limited")])
    paths = (
        ("status", {**status, "gateway_connected": True}),
        ("accounts", accounts),
        ("posts?status=scheduled&limit=50", posts),
        (
            "posts?limit=2&status=scheduled&from_date=2026-01-02T00%3A00%3A00-08%3A00&to_date=2026-01-03"
            "&sort=scheduled-asc&cursor=page%2B1",
            {**posts, "next_cursor": "page+2"},
        ),
        ("posts/post-1", PUBLISHED),
        ("analytics?platform=twitter&from_date=2026-01-02&to_date=2026-01-03&limit=100", analytics),
    )
    assert api.get("/api/v2/social/accounts").status_code == 401
    assert api.get("/api/v2/social/posts?limit=51", headers=headers(bot_token)).status_code == 422
    assert api.get("/api/v2/social/posts?sort=platform", headers=headers(bot_token)).status_code == 422
    assert api.get("/api/v2/social/analytics?limit=101", headers=headers(bot_token)).status_code == 422
    for path, expected in paths:
        token = "priya-test" if path == "accounts" else bot_token
        assert api.get("/api/v2/social/" + path, headers=headers(token)).json() == expected
    assert api.post("/api/v2/social/posts", json={"content": "Ready"}, headers=headers(bot_token)).status_code == 405
    payload = {"filename": "card.png", "content_type": "image/png", "size": 200}
    assert post(api, "social/media/presign", payload, bot_token) == upload
    assert json.loads(seen[6].data) == payload
    assert get(api, "social/analytics", bot_token, expected=429)["error"]["code"] == "rate_limited"
    assert all(request.get_header("Authorization") == "Bearer " + KEY for request in seen)
    assert timeouts == [30] * 8
    assert parse_qs(urlsplit(seen[2].full_url).query) == {"status": ["scheduled"], "limit": ["50"]}
    assert parse_qs(urlsplit(seen[3].full_url).query) == {
        "status": ["scheduled"],
        "from_date": ["2026-01-02T00:00:00-08:00"],
        "to_date": ["2026-01-03"],
        "sort": ["scheduled-asc"],
        "cursor": ["page+1"],
        "limit": ["2"],
    }
    assert parse_qs(urlsplit(seen[5].full_url).query) == {
        "platform": ["twitter"],
        "from_date": ["2026-01-02"],
        "to_date": ["2026-01-03"],
        "limit": ["100"],
    }


def test_social_gateway_auth_errors_do_not_request_a_user_sign_in(api, network, bot_token):
    _, answers, _ = network
    answers.append(error(401, "revoked_key"))
    response = get(api, "social/accounts", bot_token, expected=502)
    assert response["error"]["code"] == "revoked_key"


def test_social_presign_respects_company_policy_and_bot_state(api, store, network, bot_token):
    seen, answers, _ = network
    payload = {"filename": "launch.png", "content_type": "image/png"}
    policy(api, "never")
    for token in (bot_token, "ana-test"):
        assert post(api, "social/media/presign", payload, token, expected=403)["error"]["code"] == "forbidden"
    policy(api, "on_their_own")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET onboarding_state='needs_setup' WHERE bot='ops'")
    assert post(api, "social/media/presign", payload, bot_token, expected=409)["error"]["code"] == "onboarding"
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET onboarding_state='onboarded' WHERE bot='ops'")
        c.execute("UPDATE bots SET state='paused' WHERE slug='ops'")
    assert post(api, "social/media/presign", payload, bot_token, expected=409)["error"]["code"] == "paused"
    assert not seen
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug='ops'")
    upload = {"upload_url": "https://upload.acme.example", "public_url": "https://media.acme.example", "expires_in": 30}
    answers.append(upload)
    assert post(api, "social/media/presign", payload, bot_token) == upload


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
    for name, maximum in (("tico_social_posts", 50), ("tico_social_analytics", 100)):
        assert hubtools.BY_NAME[name]["inputSchema"]["properties"]["limit"]["maximum"] == maximum
    post_properties = hubtools.BY_NAME["tico_social_post"]["inputSchema"]["properties"]["payload"]["properties"]
    media = post_properties["media_items"]["items"]
    assert set(media["required"]) == {"type", "url"} and not media["additionalProperties"]
    assert media["properties"]["type"]["enum"] == ["image", "video"]


def test_social_inbox_reads_proxy_the_hq_pages(api, network, bot_token):
    seen, answers, _ = network
    page = {"profile_id": "profile-1", "items": [{"id": "item-1"}], "pagination": {"nextCursor": "next+/="}}
    slots = {"profile_id": "profile-1", "schedule": None, "next_slots": []}
    paths = (
        "comments",
        "comments/post-1?account_id=acct-1",
        "reviews",
        "conversations",
        "conversations/conv-1/messages?account_id=acct-1",
        "mentions",
    )
    for path in paths:
        assert api.get("/api/v2/social/" + path).status_code == 401
        sep = "&" if "?" in path else "?"
        answers.append(page)
        assert get(api, f"social/{path}{sep}limit=2&cursor=next%2B%2F%3D", bot_token) == page
        target = urlsplit(seen[-1].full_url)
        assert target.path == "/v1/gateway/social/" + path.partition("?")[0]
        query = {"limit": ["2"], "cursor": ["next+/="]}
        if "?account_id" in path:
            query["account_id"] = ["acct-1"]
        assert parse_qs(target.query) == query
    answers.append(slots)
    assert get(api, "social/queue/slots", bot_token) == slots
    assert seen[-1].full_url == BASE + "/social/queue/slots"
    assert get(api, "social/comments/post-1", bot_token, expected=422)["error"]["code"] == "validation"
    assert get(api, "social/conversations/conv-1/messages", bot_token, expected=422)["error"]["code"] == "validation"
    assert api.get("/api/v2/social/reviews?limit=51", headers=headers(bot_token)).status_code == 422
    assert len(seen) == len(paths) + 1
    for path, query in (("reviews", {"has_reply": ["false"]}), ("conversations", {"status": ["archived"]})):
        answers.append(page)
        (name, (wanted,)), *_ = query.items()
        assert get(api, f"social/{path}?{name}={wanted}", bot_token) == page
        assert parse_qs(urlsplit(seen[-1].full_url).query) == {"limit": ["50"], **query}
    assert get(api, "social/conversations?status=gone", bot_token, expected=422)["error"]["code"] == "validation"


SLOTS = {"timezone": "Etc/UTC", "slots": [{"day_of_week": 1, "time": "09:30"}]}


def manage(api, token):
    """The status of each change to a post or the schedule, made as `token`."""
    return (
        api.put("/api/v2/social/posts/post-1", json={"content": "Edited"}, headers=headers(token)).status_code,
        api.delete("/api/v2/social/posts/post-1", headers=headers(token)).status_code,
        api.put("/api/v2/social/queue/slots", json=SLOTS, headers=headers(token)).status_code,
    )


def manage_answers():
    return [PUBLISHED, {"deleted": True, "post_id": "post-1"}, {"profile_id": "profile-1", "next_slots": []}]


def test_only_a_bot_that_posts_on_its_own_manages_posts_and_the_schedule(api, store, network, bot_token):
    seen, answers, _ = network
    for choice in ("ask_first", "never"):
        policy(api, choice)
        assert manage(api, bot_token) == (403, 403, 403)
    policy(api, "on_their_own")
    for token in ("priya-test", "ben-via-agent-ops"):
        assert manage(api, token) == (403, 403, 403)
    assert api.delete("/api/v2/social/accounts/acct-1", headers=headers(bot_token)).status_code == 403
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET onboarding_state='needs_setup' WHERE bot='ops'")
    assert manage(api, bot_token) == (409, 409, 409)
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET onboarding_state='onboarded' WHERE bot='ops'")
    assert not seen
    answers.extend(manage_answers())
    assert manage(api, bot_token) == (200, 200, 200)
    assert [request.get_method() for request in seen] == ["PUT", "DELETE", "PUT"]
    with store.read() as c:
        rows = c.execute("SELECT actor, action FROM events WHERE action LIKE 'social.%'").fetchall()
    assert sorted(tuple(row) for row in rows) == [
        ("bot:ops", "social.post_delete"),
        ("bot:ops", "social.post_update"),
        ("bot:ops", "social.queue_slots"),
    ]


def test_an_admin_can_take_back_but_not_edit_a_post_when_the_company_never_posts(api, network):
    seen, answers, _ = network
    policy(api, "never")
    answers.extend(manage_answers()[1:])
    assert manage(api, "ana-test") == (403, 200, 200)
    assert [request.get_method() for request in seen] == ["DELETE", "PUT"]


def test_a_post_edit_sends_only_the_fields_it_names(api, network):
    seen, answers, _ = network
    path = "/api/v2/social/posts/post-1"
    for body in (
        {},
        {"title": None},
        {"publish_now": True},
        {"schedule_for": "2027-01-02T12:00:00Z"},
        {"platforms": []},
    ):
        assert api.put(path, json=body, headers=headers()).status_code == 422, body
    assert not seen
    for body in (
        {"content": "Edited"},
        {"media_items": []},
        {
            "content": "Edited",
            "scheduled_for": "2027-01-02T12:00:00Z",
            "timezone": "Etc/UTC",
            "media_items": [{"type": "image", "url": "https://media.acme.example/card.png"}],
            "platform_specific_data": {"twitter": {"threadItems": [{"content": "One"}]}},
            "platforms": PLATFORMS,
            "title": "Launch",
        },
    ):
        answers.append(PUBLISHED)
        assert api.put(path, json=body, headers=headers()).json() == PUBLISHED
        assert json.loads(seen[-1].data) == body


def test_social_settings_writes_require_an_owner_or_admin_in_person(api, network, bot_token):
    seen, answers, _ = network
    edits = (
        ("posts/post-1", {"scheduled_for": "2027-01-02T12:00:00Z", "timezone": "Etc/UTC"}, PUBLISHED),
        (
            "queue/slots",
            {"timezone": "Etc/UTC", "slots": [{"day_of_week": 1, "time": "09:30"}]},
            {"profile_id": "profile-1", "schedule": {"timezone": "Etc/UTC"}, "next_slots": []},
        ),
    )
    for path, body, answer in edits:
        for token in ("priya-test", bot_token, "ben-via-agent-ops"):
            assert api.put("/api/v2/social/" + path, json=body, headers=headers(token)).status_code == 403
        for token in ("ana-test", "ben-test"):
            answers.append(answer)
            assert (
                api.put(
                    "/api/v2/social/" + path,
                    json=body,
                    headers={**headers(token), "Idempotency-Key": "settings-write"},
                ).json()
                == answer
            )
            request = seen[-1]
            assert request.get_method() == "PUT" and request.full_url == BASE + "/social/" + path
            assert request.get_header("Idempotency-key") == "settings-write"
            assert json.loads(request.data) == body
    assert len(seen) == 4


@pytest.mark.parametrize(
    ("operation", "resource", "path", "expected_body"),
    [
        (
            "reply_comment",
            {"post_id": "post-1", "comment_id": "comment-1"},
            "comments/post-1/reply",
            {"comment_id": "comment-1"},
        ),
        (
            "reply_review",
            {"review_id": "accounts/123/locations/456/reviews/789"},
            "reviews/reply",
            {"review_id": "accounts/123/locations/456/reviews/789"},
        ),
        ("reply_dm", {"conversation_id": "inbox:123"}, "conversations/inbox%3A123/messages", {}),
    ],
)
def test_replies_use_the_outbound_gate(api, store, network, bot_token, operation, resource, path, expected_body):
    seen, answers, _ = network
    payload = {"account_id": "acct-1", "message": "Thanks for writing!", **resource}
    body = {
        "channel": "social",
        "operation": operation,
        "destination": DESTINATION,
        "occurrence_key": "reply",
        "payload": payload,
    }
    waiting = post(api, "outbound-actions", {**body, "occurrence_key": "wait"}, "priya-test")["action"]
    assert waiting["state"] == "waiting_approval" and waiting["approval_task_id"]
    assert waiting["actor"] == "human:priya"
    assert OA.claim(store) is None
    policy(api, "never")
    assert (
        post(api, "outbound-actions", {**body, "occurrence_key": "blocked"}, bot_token)["action"]["state"] == "blocked"
    )
    assert OA.claim(store) is None and not seen
    policy(api, "on_their_own")
    row = post(api, "outbound-actions", body, bot_token)["action"]
    answers.extend([error(503, "provider_unavailable", "0"), {"success": True}])
    assert attempt(store) == "requeued"
    assert attempt(store) == "done"
    assert get(api, "outbound-actions/" + row["id"])["action"]["receipt"] == {"status": "sent"}
    assert all(request.get_header("Idempotency-key") == row["id"] for request in seen)
    assert all(request.full_url == BASE + "/social/" + path and request.get_method() == "POST" for request in seen)
    assert json.loads(seen[-1].data) == {"account_id": "acct-1", "message": payload["message"], **expected_body}


def test_only_social_admits_people_and_replies_validate_before_queueing(api, store, network, bot_token):
    seen, answers, _ = network
    body = {
        "channel": "social",
        "operation": "reply_dm",
        "destination": DESTINATION,
        "occurrence_key": "dm",
        "payload": {"account_id": "acct-1", "conversation_id": "conv-1", "message": "Thank you"},
    }
    assert post(api, "outbound-actions", body, "ben-via-agent-ops", expected=403)["error"]["code"] == "forbidden"
    assert (
        post(api, "outbound-actions", {**body, "channel": "jira"}, "priya-test", expected=403)["error"]["code"]
        == "forbidden"
    )
    for patch in ({"message": " "}, {"account_id": []}, {"conversation_id": "../acct-2"}):
        assert (
            post(
                api,
                "outbound-actions",
                {**body, "payload": {**body["payload"], **patch}},
                bot_token,
                expected=422,
            )["error"]["code"]
            == "validation"
        )
    assert not seen
    policy(api, "on_their_own")
    row = post(api, "outbound-actions", body, "priya-test")["action"]
    answers.append(error(404, "not_found"))
    assert attempt(store) == "failed"
    assert "404, not_found" in get(api, "outbound-actions/" + row["id"])["action"]["last_error"]


def test_person_can_queue_and_approve_the_same_social_post(api, store, network):
    seen, answers, _ = network
    body = {
        "channel": "social",
        "operation": "post",
        "destination": DESTINATION,
        "occurrence_key": "owner-post",
        "payload": {"content": "New lamp"},
    }
    queued = post(api, "outbound-actions", body)["action"]
    assert queued["state"] == "waiting_approval"
    endpoint = "outbound-actions/" + queued["id"]
    assert get(api, endpoint)["action"]["approval_task_id"] == queued["approval_task_id"]
    detail = get(api, endpoint)
    approved = post(api, endpoint + "/approve", {"shown_hash": detail["shown_hash"]})["action"]
    assert approved["state"] == "queued"
    assert post(api, "outbound-actions", body)["action"]["id"] == queued["id"]
    answers.append(PUBLISHED)
    assert attempt(store) == "done"
    assert len(seen) == 1


def test_cli_and_mcp_send_replies_with_a_stable_occurrence_key():
    class Recorder:
        def post(self, path, body=None, key=None):
            return path, body

        def get(self, path, **query):
            return path, query

    args = hubcli.parser().parse_args(
        [
            "social",
            "reply-comment",
            "--account-id",
            "acct-1",
            "--post-id",
            "post-1",
            "--message",
            "Thanks",
            "--key",
            "reply-1",
        ]
    )
    command = cli_spec.of(args)
    assert command is not None
    assert command.call(Recorder(), args) == (
        "outbound-actions",
        {
            "channel": "social",
            "operation": "reply_comment",
            "destination": "acct-1",
            "occurrence_key": "reply-1",
            "payload": {"account_id": "acct-1", "post_id": "post-1", "message": "Thanks"},
        },
    )
    for name, field in (("reply_review", "review_id"), ("reply_dm", "conversation_id")):
        args = {"account_id": "acct-1", "message": "Thanks", "occurrence_key": "rep-1", field: "example"}
        path, body = hubtools.BY_NAME["tico_social_" + name]["fn"](Recorder(), args)
        assert path == "outbound-actions" and body["operation"] == name and body["payload"][field] == "example"
    assert hubtools.BY_NAME["tico_social_conversations"]["fn"](
        Recorder(), {"conversation_id": "thread:4", "account_id": "acct-1", "cursor": "next"}
    ) == ("social/conversations/thread%3A4/messages", {"account_id": "acct-1", "cursor": "next"})


class Calls:
    """The API a command is handed: it answers with the request it was asked to make."""

    def get(self, path, **query):
        return "GET", path, query

    def call(self, method, path, body=None, key=None):
        return method, path, body


def test_cli_and_mcp_manage_posts_and_the_schedule():
    def run(*words):
        args = hubcli.parser().parse_args(["social", *words])
        command = cli_spec.of(args)
        assert command is not None
        return command.call(Calls(), args)

    assert run("post-get", "post-1") == ("GET", "social/posts/post-1", {})
    upcoming = {"status": "scheduled", "sort": "scheduled-asc", "cursor": "page-2"}
    assert run("posts", "--status", "scheduled", "--sort", "scheduled-asc", "--cursor", "page-2") == (
        "GET",
        "social/posts",
        upcoming,
    )
    assert run("post-delete", "post-1") == ("DELETE", "social/posts/post-1", None)
    media = [{"type": "image", "url": "https://media.acme.example/card.png"}]
    assert run("post-update", "post-1", "--content", "Edited", "--media-items", json.dumps(media)) == (
        "PUT",
        "social/posts/post-1",
        {"content": "Edited", "media_items": media},
    )
    slots = ("queue-set", "--timezone", "Etc/UTC", "--slots", json.dumps(SLOTS["slots"]))
    assert run(*slots) == ("PUT", "social/queue/slots", SLOTS)
    assert run(*slots, "--paused") == ("PUT", "social/queue/slots", {**SLOTS, "active": False})
    assert run("reviews", "--has-reply", "false") == ("GET", "social/reviews", {"has_reply": "false"})
    managing = {"tico_social_post_update", "tico_social_post_delete", "tico_social_queue_set"}
    for kind, offered in (("bot", True), ("admin", True), ("member", False)):
        names = {tool["name"] for tool in hubtools.listing(kind=kind)}
        assert "tico_social_post_get" in names and (managing <= names) is offered, kind
    payload = hubtools.BY_NAME["tico_social_post"]["inputSchema"]["properties"]["payload"]
    assert {"queued", "queue_id"} <= payload["properties"].keys() and payload["additionalProperties"] is False


class Stored(addinfourl):
    msg = ""


UPLOAD_URL = "https://upload.acme.example/card?signature=secret"


@pytest.fixture
def storage(monkeypatch):
    """Media storage behind the signed URL: each request as it leaves this computer, and the status it answers."""
    seen, status = [], [200]

    def https_open(self, request):
        seen.append((request.get_method(), request.full_url, dict(request.header_items()), request.data.read()))
        if isinstance(status[0], Exception):
            raise status[0]
        headers = Message()
        headers["Location"] = "https://elsewhere.acme.example/"
        return Stored(io.BytesIO(), headers, request.full_url, status[0])

    monkeypatch.setattr(HTTPSHandler, "https_open", https_open)
    return seen, status


class Presigner:
    """A signed-in client whose Gateway hands out `url`."""

    def __init__(self, url=UPLOAD_URL):
        self.url, self.asked = url, []

    def post(self, path, body=None, key=None):
        self.asked.append((path, body))
        return {"upload_url": self.url, "public_url": "https://media.acme.example/card", "expires_in": 30}


def upload(presigner, path):
    return hubtools.BY_NAME["tico_social_upload"]["fn"](presigner, {"path": path})


def test_upload_streams_the_file_to_the_signed_url_without_tico_credentials(tmp_path, monkeypatch, storage):
    seen, _ = storage
    monkeypatch.setattr(bot_files, "checkout_root", lambda cwd=None: tmp_path)
    monkeypatch.setenv("TICO_TOKEN", "tico-secret")
    (tmp_path / "card.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"pixels" * 9)
    (tmp_path / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"frames" * 9)
    for name, kind, content_type in (("card.png", "image", "image/png"), ("clip.mp4", "video", "video/mp4")):
        data, presigner = (tmp_path / name).read_bytes(), Presigner()
        described = {"filename": name, "content_type": content_type, "size": len(data)}
        assert upload(presigner, name) == {"type": kind, "url": "https://media.acme.example/card", **described}
        assert presigner.asked == [("social/media/presign", described)]
        method, url, sent, body = seen.pop()
        assert (method, url, body) == ("PUT", UPLOAD_URL, data)
        assert sent.keys() == {"Content-type", "Content-length", "Host", "User-agent"}
        assert (sent["Content-type"], sent["Content-length"]) == (content_type, str(len(data)))


def test_upload_refuses_other_files_before_asking_for_a_url(tmp_path, monkeypatch, storage):
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(bot_files, "checkout_root", lambda cwd=None: root)
    (tmp_path / "outside.png").write_bytes(b"\x89PNG")
    (root / "linked.png").symlink_to(tmp_path / "outside.png")
    (root / "notes.md").write_text("Launch notes")
    (root / "fake.mp4").write_bytes(b"not a video at all")
    presigner = Presigner()
    for name in ("missing.png", "../outside.png", "linked.png", "notes.md", "fake.mp4"):
        with pytest.raises(APIError) as refused:
            upload(presigner, name)
        assert refused.value.code == "bad_file", name
    assert not presigner.asked and not storage[0]


def test_a_failed_upload_never_shows_the_signed_url_or_follows_a_redirect(tmp_path, monkeypatch, storage):
    seen, status = storage
    monkeypatch.setattr(bot_files, "checkout_root", lambda cwd=None: tmp_path)
    (tmp_path / "card.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    for outcome in (403, 302, OSError("no route to " + UPLOAD_URL)):
        status[0] = outcome
        with pytest.raises(APIError) as failed:
            upload(Presigner(), "card.png")
        assert failed.value.code == "upload_failed" and "signature" not in str(failed.value)
    assert {url for _, url, _, _ in seen} == {UPLOAD_URL} and len(seen) == 3
    with pytest.raises(APIError) as failed:
        upload(Presigner("http://upload.acme.example/card?signature=secret"), "card.png")
    assert failed.value.code == "upload_failed" and len(seen) == 3
