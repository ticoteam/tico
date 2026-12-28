"""clients/tico.py's Client keeps one connection open across its requests (clients/keepalive.py), and never reuses one
it cannot: an answer not read to its end, one the server said it closes, or one it closed while idle."""

import http.client
import json
import select
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from clients import keepalive, tico
from clients.tico import APIError, Client


class _Hub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        hub = self.server
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size) if size else b""
        if hub.drop_next:  # closed with no answer, as a server does an idle connection just as a request comes
            hub.drop_next -= 1
            self.close_connection = True
            return
        hub.seen.append((self.client_address[1], self.command, self.path, self.headers.get("Connection")))
        status, extra = 200, {}
        answer = {"ok": True, "got": len(body)}
        if self.path.endswith("/missing"):
            status, answer = 404, {"error": {"code": "not_found", "detail": "no such thing"}}
        if self.path.endswith("/closing"):
            extra["Connection"] = "close"
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for name, value in extra.items():
            self.send_header(name, value)
        if self.path.endswith("/short"):  # a body cut off before the bytes its Content-Length names
            self.send_header("Content-Length", str(len(data) + 100))
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True
            return
        if self.path.endswith("/bad-chunk"):  # invalid chunk size closes fp in stdlib without finishing the response
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"not-hex\r\n")
            self.close_connection = True
            return
        if self.path.endswith("/chunked"):
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n%s\r\n0\r\n\r\n" % (len(data), data))
        else:
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        if self.path.endswith("/bye"):  # answered in full, then closed with no word: the server's idle timeout
            self.close_connection = True

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def hub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Hub)
    server.daemon_threads = True
    server.seen, server.drop_next = [], 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def pauses(monkeypatch):
    slept = []
    monkeypatch.setattr(tico, "_sleep", slept.append)
    return slept


def _connections(hub):
    return len({port for port, *_ in hub.seen})


def test_a_clients_requests_share_one_connection_and_never_ask_to_close_it(hub, pauses):
    with Client(hub.url, "acme-token", retries=2) as client:
        for _ in range(20):
            assert client.get("me")["ok"]
        assert client.post("tasks", {"title": "x"})["got"] > 0
        assert client.call("PUT", "/tasks/T-1", {"title": "y"})["ok"]
        assert client.get("chunked")["ok"]  # a chunked answer read to its end is reusable too
        with pytest.raises(APIError) as refused:
            client.get("missing")
        assert (refused.value.code, refused.value.status) == ("not_found", 404)
        assert client.get("me")["ok"]  # an error's connection stays usable once its body is read
    assert len(hub.seen) == 25 and _connections(hub) == 1
    assert {connection for *_, connection in hub.seen} == {None}
    assert pauses == []


def test_a_connection_is_not_reused_when_the_server_closes_it_or_its_answer_is_left_unread(hub, pauses):
    with Client(hub.url, "acme-token", retries=2) as client:
        client.get("closing")  # the server said `Connection: close`
        client.get("me")
        assert _connections(hub) == 2
        with client.opener.open(f"{hub.url}/api/v2/me", timeout=5) as response:
            response.read(1)  # closed with most of its answer unread
        client.get("me")
        client.get("me")
    assert len(hub.seen) == 5 and _connections(hub) == 3  # the unread one was closed, the next one reused
    assert pauses == []


def test_an_idle_connection_the_server_closed_or_held_too_long_is_replaced(hub, pauses, monkeypatch):
    with Client(hub.url, "acme-token", retries=2) as client:
        client.get("bye")
        [(conn, _)] = next(iter(client._pool._idle.values()))
        assert select.select([conn.sock], [], [], 5)[0]  # the server's close has reached this side
        assert keepalive._dropped(conn)
        assert client.get("me")["ok"]
        assert _connections(hub) == 2
        later = keepalive._now() + keepalive.IDLE_SECONDS + 1
        monkeypatch.setattr(keepalive, "_now", lambda: later)
        assert client.get("me")["ok"]
    assert _connections(hub) == 3 and pauses == []


def test_a_connection_dropped_as_it_is_reused_is_sent_again_at_once_when_the_caller_would_retry(hub, pauses):
    with Client(hub.url, "acme-token", retries=2) as client:
        client.get("me")
        hub.drop_next = 1
        assert client.post("tasks", {"title": "x"})["got"] > 0
    assert [path for _, _, path, _ in hub.seen] == ["/api/v2/me", "/api/v2/tasks"]
    assert _connections(hub) == 2 and pauses == []  # a new connection, with no retry pause


def test_a_request_its_caller_never_retries_rides_its_own_connection(hub):
    with Client(hub.url, "acme-token", retries=0) as client:
        for _ in range(3):
            client.get("me")
        assert client._pool._idle == {}  # each closed after its answer, none left idle
        hub.drop_next = 1
        with pytest.raises(APIError) as failed:
            client.get("me")
        assert failed.value.code == "unavailable"
    assert _connections(hub) == 3


def test_closing_a_client_closes_its_idle_connections(hub):
    client = Client(hub.url, "acme-token", retries=2)
    client.get("me")
    [(conn, _)] = next(iter(client._pool._idle.values()))
    client.close()
    assert conn.sock is None and client._pool._idle == {}
    client.get("me")  # still usable: a new connection
    client.close()
    assert _connections(hub) == 2


def test_an_answer_cut_short_of_its_content_length_never_returns_its_connection(hub):
    with Client(hub.url, "acme-token", retries=2) as client:
        with client.opener.open(f"{hub.url}/api/v2/short", timeout=5) as response:
            with pytest.raises(http.client.IncompleteRead):
                response.read()
        assert client._pool._idle == {}


def test_a_malformed_chunked_answer_never_returns_its_connection(hub):
    with Client(hub.url, "acme-token", retries=2) as client:
        with client.opener.open(f"{hub.url}/api/v2/bad-chunk", timeout=5) as response:
            with pytest.raises(http.client.IncompleteRead):
                response.read()
        assert client._pool._idle == {}


def test_a_client_dropped_without_close_closes_its_idle_connection_at_once(hub):
    client = Client(hub.url, "acme-token", retries=2)
    client.get("me")
    [(conn, _)] = next(iter(client._pool._idle.values()))
    sock = conn.sock
    del client  # the opener's cycle with its handlers is left for the collector; the sockets are not
    assert conn.sock is None and sock.fileno() == -1


def test_a_reused_connection_takes_the_default_timeout_when_the_caller_names_none(hub):
    with Client(hub.url, "acme-token", retries=2) as client:
        client.get("me")
        with client.opener.open(f"{hub.url}/api/v2/me") as response:  # urllib's default: socket's global timeout
            assert json.load(response)["ok"]
    assert _connections(hub) == 1


def test_a_tls_eof_on_a_reused_connection_is_sent_again_and_otherwise_reported_as_unavailable(hub, pauses):
    """An HTTPS server that closes an idle connection without close_notify fails its reuse with an SSLEOFError, which
    is no ConnectionError: it is a dropped connection all the same."""
    with Client(hub.url, "acme-token", retries=2) as client:
        client.get("me")
        [(conn, _)] = next(iter(client._pool._idle.values()))

        def eof():
            raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")

        conn.getresponse = eof
        assert client.get("me")["ok"]
    assert _connections(hub) == 2 and pauses == []
    with Client(hub.url, "acme-token", retries=0) as client:

        def refused(*args, **kw):
            raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")

        client.opener.open = refused
        with pytest.raises(APIError) as failed:
            client.get("me")
    assert failed.value.code == "unavailable" and failed.value.retryable
