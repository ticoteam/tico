"""clients/tico.py's transport: urllib's opener, with connections kept open between requests.

urllib.request opens a connection for every request and sends `Connection: close`, so each call of a CLI line or an MCP
session paid a new TCP and TLS handshake. These are urllib's own HTTP and HTTPS handlers with one change: an answer read
to its end hands its connection back to the opener's pool, and the next request to the same host, through the same
proxy, is sent on it. The rest is urllib's: the proxies it reads (http_proxy, https_proxy, no_proxy and the system's),
TLS with the default context, an HTTPError for every answer that is not 2xx, and no redirect followed (NoRedirect).

A connection goes back to the pool only when its answer was read to its end and the server did not ask to close it. One
idle longer than IDLE_SECONDS, or one the server has closed meanwhile (its socket is readable), is closed, not reused. A
request marked `fresh` (one its caller never retries) opens a connection of its own and closes it after, so a server closing an idle
connection just as it is reused cannot fail it; any other request that meets that close is sent again at once on a new
connection, rather than failing over to its caller's retry and its pause.
"""

import functools
import http.client
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

# Under the idle timeouts of what answers a hub (uvicorn closes an idle connection after 5 s, with a FIN this sees; the
# proxies in front of it after minutes), so a reused connection is one the server still holds.
IDLE_SECONDS = 30
IDLE_PER_HOST = 4  # the most idle connections kept per host; one per thread that calls at once


# How a reused connection the server has closed fails: a reset or EOF, or over TLS an EOF without close_notify (an
# SSLEOFError, which is no ConnectionError). A refused certificate is neither, and fails as it would on a new connection.
DROPPED = (ConnectionError, ssl.SSLEOFError)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A Cloudflare login redirect is an auth failure, not a destination for credentials.
        return None


def _now():  # a seam a test moves alone, not the time module every thread reads
    return time.monotonic()


def _dropped(conn):
    """Whether an idle connection can no longer be used: no socket, or one with something to read (the server's close;
    an idle HTTP/1.1 connection is sent nothing else)."""
    if conn.sock is None:
        return True
    try:
        return bool(select.select([conn.sock], [], [], 0)[0])
    except (OSError, ValueError):
        return True


class Pool:
    """Idle connections by (connection class, host, tunnelled host). A connection is taken by one request at a time, so
    threads calling at once never share one."""

    def __init__(self):
        self._idle = {}
        self._lock = threading.Lock()

    def take(self, key):
        with self._lock:
            idle = self._idle.get(key) or []
            while idle:
                conn, since = idle.pop()
                if _now() - since <= IDLE_SECONDS and not _dropped(conn):
                    return conn
                conn.close()
        return None

    def give(self, key, conn):
        with self._lock:
            idle = self._idle.setdefault(key, [])
            if len(idle) < IDLE_PER_HOST:
                idle.append((conn, _now()))
                return
        conn.close()

    def close(self):
        with self._lock:
            idle, self._idle = self._idle, {}
        for conns in idle.values():
            for conn, _ in conns:
                conn.close()


class _Response(http.client.HTTPResponse):
    """An answer that, when closed, gives its connection back to the pool if it was read to its end."""

    release = None
    _chunked_done = False

    def _read_and_discard_trailer(self):
        super()._read_and_discard_trailer()  # ty: ignore[missing-attribute] - stdlib private chunk-end hook not in typeshed
        self._chunked_done = True

    def close(self):
        # Read to its end: a chunked answer's final trailer read, or every byte its Content-Length named (a body cut
        # short or a malformed chunk size closes fp too, and leaves the connection mid-answer).
        finished = not self.will_close and (
            (self.fp is None and self._chunked_done) if self.chunked else self.length == 0
        )
        super().close()
        release, self.release = self.release, None
        if release is not None:
            release(finished)


class _Pooled:
    def __init__(self, pool):
        super().__init__()
        self.pool = pool

    def do_open(self, http_class, req, **http_conn_args):
        """urllib's AbstractHTTPHandler.do_open on a pooled connection: the same headers but `Connection: close`, the
        same errors. A reused connection the server dropped before answering (it closed it while idle, just as this
        sent) is sent again once on a new one, when the request's caller retries anyway (not `fresh`) and its body can be
        sent twice (not a stream)."""
        host = req.host
        if not host:
            raise urllib.error.URLError("no host given")
        key = (http_class, host, req._tunnel_host)
        headers = dict(req.unredirected_hdrs)
        headers.update({k: v for k, v in req.headers.items() if k not in headers})  # urllib's own precedence
        headers = {name.title(): val for name, val in headers.items()}
        tunnel_headers = {}
        if req._tunnel_host and "Proxy-Authorization" in headers:  # for the proxy alone, never sent on to the server
            tunnel_headers["Proxy-Authorization"] = headers.pop("Proxy-Authorization")
        fresh = getattr(req, "fresh", False)
        conn = None if fresh else self.pool.take(key)
        if conn is not None:
            conn.timeout = req.timeout
            default_timeout = getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None)
            conn.sock.settimeout(socket.getdefaulttimeout() if req.timeout is default_timeout else req.timeout)
            try:
                return self._exchange(key, conn, req, headers)
            except (urllib.error.URLError, *DROPPED) as err:
                dropped = isinstance(err, DROPPED) or isinstance(getattr(err, "reason", None), DROPPED)
                if not dropped or hasattr(req.data, "read"):
                    raise
        conn = http_class(host, timeout=req.timeout, **http_conn_args)
        conn.response_class = _Response
        if req._tunnel_host:
            conn.set_tunnel(req._tunnel_host, headers=tunnel_headers)
        return self._exchange(key, conn, req, headers, keep=not fresh)

    def _exchange(self, key, conn, req, headers, keep=True):
        """One request and its answer's head on `conn`; the answer, once closed, gives `conn` back to the pool when
        `keep`, else closes it."""
        conn.set_debuglevel(getattr(self, "_debuglevel", 0))
        try:
            try:
                conn.request(
                    req.get_method(),
                    req.selector,
                    req.data,
                    headers,
                    encode_chunked=req.has_header("Transfer-encoding"),
                )
            except OSError as err:  # timeout error
                raise urllib.error.URLError(err) from err
            r = conn.getresponse()
        except BaseException:
            conn.close()
            raise
        r.release = functools.partial(self._release, key, conn, keep)
        r.url = req.get_full_url()
        r.msg = r.reason
        return r

    def _release(self, key, conn, keep, finished):
        if keep and finished and conn.sock is not None:
            self.pool.give(key, conn)
        else:
            conn.close()


class PooledHTTPHandler(_Pooled, urllib.request.HTTPHandler):
    pass


class PooledHTTPSHandler(_Pooled, urllib.request.HTTPSHandler):
    pass


def opener(pool):
    """An opener whose HTTP and HTTPS connections are kept in `pool` between requests; it follows no redirect."""
    return urllib.request.build_opener(NoRedirect(), PooledHTTPHandler(pool), PooledHTTPSHandler(pool))
