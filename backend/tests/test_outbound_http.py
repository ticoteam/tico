"""backend/outbound_http.py: the one client for outside services. The network is an httpx.MockTransport; stamina runs in
testing mode (conftest.py), so a retry is counted, never waited out."""

import time

import httpx
import pytest

from backend import outbound_http as H


def _replying(*answers, seen=None):
    """A transport that answers each request with the next (status, headers) or raises the next exception."""
    queue = list(answers)

    def handle(request):
        if seen is not None:
            seen.append(request)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, headers = answer
        return httpx.Response(status, headers=headers, content=b'{"ok": true}')

    return httpx.MockTransport(handle)


def test_a_redirect_comes_back_as_the_answer_and_the_token_stays_home():
    seen = []
    reply = H.send(
        "GET",
        "https://api.example/x",
        headers={"Authorization": "Bearer t"},
        transport=_replying((302, {"Location": "https://elsewhere.example/"}), seen=seen),
    )
    assert reply.status == 302
    assert [str(r.url) for r in seen] == ["https://api.example/x"]
    with pytest.raises(H.Failed) as refused:
        reply.check()
    assert refused.value.status == 302


def test_a_429_is_tried_again_for_a_read_or_a_vouched_write_until_the_tries_run_out():
    for method, vouched in (("GET", None), ("POST", True)):
        seen = []
        transport = _replying((429, {"Retry-After": "3"}), (429, {}), (200, {}), seen=seen)
        reply = H.send(method, "https://api.example/x", retries=3, idempotent=vouched, transport=transport)
        assert reply.json() == {"ok": True} and len(seen) == 3
    seen = []
    last = H.send("GET", "https://api.example/x", retries=1, transport=_replying((429, {}), (429, {}), seen=seen))
    assert (last.status, len(seen)) == (429, 2)


def test_a_write_that_may_have_landed_is_never_sent_twice():
    for status in (429, 503):
        seen = []
        transport = _replying((status, {}), (200, {}), seen=seen)
        reply = H.send("POST", "https://api.example/x", retries=3, retry_on={429, 503}, transport=transport)
        assert (reply.status, len(seen)) == (status, 1)
    seen = []
    dropped = _replying(httpx.ReadTimeout("slow"), (200, {}), seen=seen)
    with pytest.raises(H.Failed):
        H.send("POST", "https://api.example/x", retries=3, retry_errors=True, transport=dropped)
    assert len(seen) == 1


def test_a_read_with_no_answer_is_tried_again_only_when_asked():
    seen = []
    with pytest.raises(H.Failed) as failed:
        H.send("GET", "https://api.example/x", retries=2, transport=_replying(httpx.ConnectError("down"), seen=seen))
    assert failed.value.reply is None and len(seen) == 1
    seen = []
    transport = _replying(httpx.ConnectError("down"), (500, {}), (200, {}), seen=seen)
    reply = H.send("GET", "https://api.example/x", retries=2, retry_on={500}, retry_errors=True, transport=transport)
    assert (reply.status, len(seen)) == (200, 3)


def test_a_wait_past_the_deadline_is_not_taken_and_a_spent_deadline_sends_nothing():
    seen = []
    transport = _replying((429, {"Retry-After": "25"}), (200, {}), seen=seen)
    reply = H.send("GET", "https://api.example/x", retries=3, deadline=time.monotonic() + 10, transport=transport)
    assert (reply.status, len(seen)) == (429, 1)
    seen = []
    with pytest.raises(H.Failed):
        H.send("GET", "https://api.example/x", deadline=time.monotonic() - 1, transport=_replying(seen=seen))
    assert seen == []


def test_the_wait_is_retry_after_capped_else_doubling():
    def reply(retry_after):
        return H.Reply(429, httpx.Headers({"Retry-After": retry_after} if retry_after else {}), b"")

    assert H.wait_for(reply("3"), 0) == 3.0
    assert H.wait_for(reply("600"), 0) == H.MAX_WAIT
    assert H.wait_for(reply("-5"), 0) == 0.0
    assert H.wait_for(reply("Wed, 21 Oct 2015 07:28:00 GMT"), 0) == 0.0  # a date already past
    assert [H.wait_for(reply(None), n) for n in range(3)] == [1.0, 2.0, 4.0]
    assert [H.wait_for(reply(None), n, first_wait=2) for n in range(3)] == [2.0, 4.0, 8.0]
    assert H.wait_for(reply("soon"), 2) == 4.0
    assert H.wait_for(None, 10, max_wait=5) == 5
    assert H.retry_after(httpx.Headers([("Retry-After", "120"), ("Retry-After", "5")])) == 120.0


def test_the_test_transport_seam_and_the_request_shape(monkeypatch):
    seen = []
    monkeypatch.setattr(H, "TRANSPORT", _replying((200, {}), seen=seen))
    H.send("post", "https://api.example/x", params={"a": "b c"}, data={"k": "v"}, timeout=2)
    (request,) = seen
    assert request.method == "POST" and request.url.params["a"] == "b c" and request.content == b"k=v"
    assert request.extensions["timeout"]["read"] == 2


def test_max_bytes_reads_one_byte_past_the_limit_and_no_more():
    big = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 5000))
    assert len(H.send("GET", "https://api.example/x", max_bytes=10, transport=big).content) == 11
    assert len(H.send("GET", "https://api.example/x", transport=big).content) == 5000
    assert H.send("DELETE", "https://api.example/x", max_bytes=0, transport=big).content == b""
    seen = []
    H.send("GET", "https://api.example/x", max_bytes=10, transport=_replying((200, {}), seen=seen))
    assert seen[0].headers["Accept-Encoding"] == "identity"  # the cap counts bytes as they arrive


class _CutShort(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"message": "'
        raise httpx.ReadError("connection dropped")


def test_a_refusal_keeps_its_status_when_its_body_or_location_cannot_be_read():
    cut = httpx.MockTransport(lambda request: httpx.Response(403, stream=_CutShort()))
    refused = H.send("GET", "https://api.example/x", transport=cut)
    assert (refused.status, refused.complete, refused.content) == (403, False, b'{"message": "')
    moved = httpx.MockTransport(lambda request: httpx.Response(302, headers={"Location": "https://h:99999/"}))
    assert H.send("GET", "https://api.example/x", transport=moved).status == 302
    cut_success = httpx.MockTransport(lambda request: httpx.Response(200, stream=_CutShort()))
    with pytest.raises(H.Failed):
        H.send("GET", "https://api.example/x", transport=cut_success)


def test_idempotent_calls_reuse_shared_pool_without_leaking_cookies_or_headers(monkeypatch):
    H.close_pool()
    seen_requests = []
    seen_clients = []

    def fake_handle(request):
        seen_requests.append(request)
        return httpx.Response(200, headers={"Set-Cookie": "sid=secret-token; Path=/"}, content=b'{"ok": true}')

    pool = H._pooled_client()
    monkeypatch.setattr(pool, "_transport", httpx.MockTransport(fake_handle))
    real_send = httpx.Client.send

    def spy_send(self, request, *args, **kwargs):
        seen_clients.append(self)
        if self is not pool:
            return httpx.Response(200, content=b'{"ok": true}', request=request)
        return real_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", spy_send)
    try:
        r1 = H.send("GET", "https://api.example/a", headers={"Authorization": "Bearer alpha"}, timeout=3.0)
        r2 = H.send("GET", "https://api.example/b", headers={"Authorization": "Bearer beta"}, timeout=7.0)
        assert r1.ok and r2.ok
        assert seen_clients == [pool, pool]
        assert seen_requests[0].headers["authorization"] == "Bearer alpha"
        assert seen_requests[1].headers["authorization"] == "Bearer beta"
        assert "cookie" not in {k.lower() for k in seen_requests[1].headers}
        assert len(pool.cookies) == 0
        assert seen_requests[0].extensions["timeout"]["read"] == 3.0
        assert seen_requests[1].extensions["timeout"]["read"] == 7.0
        # Non-idempotent writes still use a fresh client instead of the shared pool.
        r3 = H.send("POST", "https://api.example/write", json={"x": 1})
        assert r3.ok and seen_clients[-1] is not pool
    finally:
        H.close_pool()
        assert H._pool is None


@pytest.mark.parametrize("when", ["sending", "reading"])
def test_a_pooled_read_that_loses_the_race_for_a_connection_is_sent_again_on_its_own(monkeypatch, when):
    H.close_pool()
    pool = H._pooled_client()
    alone = []

    class Lost(httpx.SyncByteStream):
        def __iter__(self):
            yield b"half"
            raise TypeError("'>' not supported between instances of 'float' and 'NoneType'")

    def send(self, request, *args, **kwargs):
        if self is not pool:
            alone.append(request.url.path)
            return httpx.Response(200, content=b"whole", request=request)
        if when == "sending":
            raise TypeError("'>' not supported between instances of 'float' and 'NoneType'")
        return httpx.Response(200, stream=Lost(), request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    try:
        assert H.send("GET", "https://api.example/a").content == b"whole"
        assert alone == ["/a"]
    finally:
        H.close_pool()
