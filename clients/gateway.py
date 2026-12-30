"""The Tico AI Gateway, as the app sees it: one base URL and one gateway key, for Decide and for the Tico models.

    <base>/decisions          Tico Decide 1.0 (clients/judge.py, the server's decisions)
    <base>/chat/completions   the Tico levels (X-Low to X-High), OpenAI chat shape with streaming (bots, through pi)
    <base>/key                the key's own state this month: active or revoked, and how much of its cap is used

`enroll` and `rotate` are how an install gets and renews its own key (backend/gateway_connection.py `auto_tick`), by the
contract in backend/tests/fixtures/gateway_enroll_contract.json, byte for byte the one Tico HQ is tested against.

`check(key, base)` reads `<base>/key` and says, in words a person reads, whether the connection works. It never
returns or logs the key, and it keeps only the Gateway's code, never its text.

The Gateway's error codes, the same on every endpoint, in `error.code` (nested, chat) or `error` (a flat string,
decisions): 401 `revoked_key` and `unknown_key` (both read "key not recognised"), 429 `cap_reached` (no retry this UTC
month, whatever Retry-After says), 429 `rate_limited` (retry after Retry-After) and 429 `out_of_credit` (the company's
credit is spent; asked again after Retry-After, a minute, since a credit lets the next call through at once). `<base>/key` answers 6 times a
minute per key, so the server asks it gently (backend/gateway_connection.py `check_soon`).
"""

import datetime
import email.utils
import hashlib
import hmac
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE = "https://updates.tico.team/v1/gateway"
DECISIONS = "/decisions"
LABEL = "Tico Agent Tools"
TIMEOUT = 8
# The share of a key's monthly cap from which its holders are warned (Dev 183).
WARN_AT = 0.8
CAP_REACHED, RATE_LIMITED = "cap_reached", "rate_limited"
# Tico HQ pauses a company's Tico models while its credit is at its minimum (Waitlist spec v3 test 12): the company's
# wait, not a login's. The Gateway asks again after a minute (its Retry-After), and HQ sees new credit within one.
OUT_OF_CREDIT, OUT_OF_CREDIT_WAIT = "out_of_credit", 60
# How long a Tico login is held when the Gateway, not the login, refused a turn another model then finished: its
# key's rate window is a minute, and no Retry-After reaches the server from a turn that ended on a fallback.
GATEWAY_WAIT = OUT_OF_CREDIT_WAIT
PAUSED_MESSAGE = "Tico models are paused: this company is out of credit"
REVOKED_KEY, UNKNOWN_KEY = "revoked_key", "unknown_key"
# States that say nothing about the key: the Gateway was down or asked to slow down. They never replace a real answer.
TRANSIENT = ("unreachable", "busy")
# States where the connection is not working: the Gateway refuses the key, or the key may not go to its URL.
REFUSED = ("revoked", "unknown", "bad_url")
CAP_MESSAGE = "Agent Tools cap reached"
IMAGE_MODEL = "tico-images-1.0"
# What each state says to the people who own the connection.
MESSAGES = {
    "connected": "Connected.",
    "warning": "This key has used {percent}% of its monthly Agent Tools cap. Agents on Tico models stop at 100% until next month.",
    "cap_reached": "Agent Tools cap reached: this key has used its monthly cap. Agents on Tico models stop until next "
    "month, or until Tico raises the cap.",
    # One message for a revoked and an unknown key: the Gateway's answer doesn't say which keys ever existed.
    "revoked": "Not working: key not recognised. Check you pasted the whole key, or ask Tico for a new one and save it "
    "here.",
    "unknown": "Not working: key not recognised. Check you pasted the whole key, or ask Tico for a new one and save it "
    "here.",
    "unreachable": "Not checked: Agent Tools did not answer. Agents keep trying; check again later.",
    "busy": "Not checked: Agent Tools asked to slow down. Checking again in a minute.",
    "bad_url": "Not working: the Agent Tools URL must start with https:// (plain http:// only for localhost). Fix it where "
    "it is set; the key is not sent until then.",
    "not_ready": "Not ready: Agent Tools at this URL doesn't serve Tico models yet. Check the Agent Tools URL, or wait "
    "until Tico turns them on.",
}
# What a bot says when the Gateway answered its model call with 404: no chat endpoint there (yet), or a wrong URL.
NOT_SERVED = "Tico models aren't served at this Agent Tools URL yet"
NOT_FOUND = "not_found"
# Conservative wait when a runner cannot report Retry-After; refused keys can extend an address block.
RETRY_AFTER = 3600
UNAVAILABLE = "upstream_unavailable"
# A Tico model on a runner that runs bots as itself (runner-rs/src/gateway_relay.rs NOT_ISOLATED): it never asks.
NOT_ISOLATED = "not_isolated"
# Refusals of the request as it was sent, and a runner that can't run Tico models: asking again gets the same answer,
# so a bot's run is not retried.
FINAL = ("unknown_model", "unsupported_field", "bad_request", "upstream_refused", "no_route", NOT_FOUND, NOT_ISOLATED)
# Every code a bot's model call can end with, as the runner names it at the end of its error
# (runner-rs/src/hosts/pi.rs `plain_error`).
CODES = (
    CAP_REACHED,
    REVOKED_KEY,
    UNKNOWN_KEY,
    RATE_LIMITED,
    OUT_OF_CREDIT,
    "unknown_model",
    "unsupported_field",
    "bad_request",
    "upstream_refused",
    "no_route",
    UNAVAILABLE,
    NOT_ISOLATED,
)
# How an install gets its own key (the contract's "enroll" and "rotate"), and how it names a bot to the Gateway.
ENROLL, ROTATE = "/enroll", "/rotate"
BOT_HEADER = "X-Tico-Bot"
INSTALL_REVOKED = "install_revoked"
# The only hosts the key goes to over plain HTTP: this computer, named exactly (a fake Gateway, a local proxy).
LOOPBACK = ("localhost", "127.0.0.1", "::1")


def base_url(url=""):
    """The Gateway's base URL from a setting: Settings' URL, `TICO_GATEWAY_URL` or Tico HQ's. A decisions URL (how
    TICO_GATEWAY_URL names it for Decide) and a trailing slash are taken back to the base, so one setting serves
    both endpoints."""
    url = str(url or "").strip().rstrip("/")
    if url.endswith(DECISIONS):
        url = url[: -len(DECISIONS)].rstrip("/")
    return url or DEFAULT_BASE


def safe_base(url=""):
    """`base_url(url)` if the key may be sent there, else ValueError: HTTPS, or plain HTTP to an exact loopback host,
    with no user, password, query or fragment. The host is parsed, not prefix-matched: `http://localhost.acme.example`
    is a remote host over plain HTTP."""
    base = base_url(url)
    if any(ch in base for ch in " \t\r\n\0\\?#@"):
        raise ValueError("The Agent Tools URL has spaces, a query or a password")
    try:
        parts = urllib.parse.urlsplit(base)
        host = parts.hostname or ""
        _ = parts.port  # raises on a bad port
    except ValueError:
        raise ValueError("The Agent Tools URL is not a URL") from None
    if parts.scheme == "https" and host or parts.scheme == "http" and host in LOOPBACK:
        return base
    raise ValueError("The Agent Tools URL starts with https://")


def decisions_url(url=""):
    return base_url(url) + DECISIONS


def chat_base(url=""):
    """What an OpenAI-shaped client is given as its base URL; it adds `/chat/completions` itself."""
    return base_url(url)


def _code(body):
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("code") or error.get("type") or "")
    return str(error or "") if isinstance(error, str) else ""


def state_of(payload):
    """(state, used share or None) from a 200 answer of `<base>/key`. A revoked key never gets one: it is a 401
    `revoked_key` (state_of_error)."""
    payload = payload if isinstance(payload, dict) else {}
    try:
        used = float(payload.get("used")) if payload.get("used") is not None else None
    except (TypeError, ValueError):
        used = None
    if used is None:
        try:
            cap, spent = float(payload.get("cap_usd") or 0), float(payload.get("spent_usd") or 0)
            used = spent / cap if cap > 0 else None
        except (TypeError, ValueError):
            used = None
    if payload.get("cap_reached") is True or (used is not None and used >= 1):
        return "cap_reached", used
    if payload.get("warning") is True or (used is not None and used >= WARN_AT):
        return "warning", used
    return "connected", used


class _Unredirected(urllib.request.HTTPRedirectHandler):
    """Never follows a redirect: urllib's would resend the key's Authorization header to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def user_agent():
    """Tico's own user agent, `Tico-Client/<app version>`: Cloudflare in front of Tico HQ answers a library's default
    one (`Python-urllib/3.12`) with 403 before the request reaches the Gateway. A version that could not be a header
    value is sent as `dev`."""
    version = re.sub(r"^v(?=\d)", "", os.environ.get("TICO_VERSION", "").strip())
    return "Tico-Client/" + (version if re.fullmatch(r"[0-9A-Za-z.+-]{1,64}", version) else "dev")


def branded_opener(*handlers):
    """`urllib.request.build_opener(*handlers)` that sends `user_agent()` in place of urllib's default on every
    request it opens. Every request to the Gateway or Tico HQ goes through one (backend/tests/test_gateway_user_agent.py)."""
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [("User-Agent", user_agent())]
    return opener


class LettersError(Exception):
    """A fixed Gateway code, never a provider's text or letter contents."""

    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


LETTER_CODES = frozenset(
    {
        "unconfigured",
        "cannot_cancel",
        "quote_changed",
        "quote_expired",
        "idempotency_conflict",
        "quote_already_used",
        "invalid",
        "provider_rejected",
        "provider_error",
        "address_pending",
        "out_of_credit",
        "cap_reached",
        "billing_required",
        "rate_limited",
        "not_found",
        "revoked_key",
        "unknown_key",
        "idempotency_key_abandoned",
    }
)


def letters(key, base, path="", *, body=None, idempotency_key=None, pdf=False):
    """The install Letters API through the same key, safe URL and branded transport as other Gateway calls (no
    `_send` proxy rule: the Letters calls keep urllib's own proxy handling)."""
    headers = {"Authorization": "Bearer " + key}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    cap = 8 * 1024 * 1024 if pdf else 128 * 1024
    status, answer, code = _exchange(
        "POST" if body is not None else "GET",
        safe_base(base) + "/letters" + path,
        json.dumps(body).encode() if body is not None else None,
        "application/pdf" if pdf else "application/json",
        cap,
        headers=headers,
        timeout=60,
        opener=branded_opener(_Unredirected()).open,
    )
    if code == "too_large":
        raise LettersError(502, "response_too_large")
    if code:
        if not status:
            raise LettersError(502, "gateway_unavailable")
        raise LettersError(status, code if code in LETTER_CODES else "gateway_error")
    if pdf:
        return answer
    try:
        return json.loads(answer)
    except ValueError:
        raise LettersError(502, "gateway_unavailable") from None


class GatewayError(Exception):
    """The Gateway's status and a known error code, without its response text."""

    def __init__(self, status: int, code: str, retry_after: float | None = None):
        self.status, self.code, self.retry_after = status, code, retry_after
        super().__init__(code)


SOCIAL_CODES = frozenset(
    {
        "account_not_found",
        "post_not_found",
        "profile_not_found",
        "profile_conflict",
        "in_progress",
        "idempotency_conflict",
        "reconciliation_required",
        "platform_disabled",
        "provider_unavailable",
        "provider_rate_limited",
        "provider_forbidden",
        "provider_error",
        "invalid_request",
        "invalid_idempotency_key",
        "unconfigured",
        "unavailable",
        "install_required",
        "invalid",
        "not_found",
        RATE_LIMITED,
        CAP_REACHED,
        OUT_OF_CREDIT,
        REVOKED_KEY,
        UNKNOWN_KEY,
    }
)
SOCIAL_TIMEOUT = 30


def _retry_after(value: str) -> float | None:
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        return None


def social(key, base, method, path="", *, body=None, idempotency_key=None, timeout=SOCIAL_TIMEOUT, opener=None):
    """Tico HQ's install-scoped Social API, using the install's Gateway key."""
    headers = {"Authorization": "Bearer " + key}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    error_headers = {}
    status, answer, code = _exchange(
        method,
        safe_base(base) + "/social" + ("/" + path.lstrip("/") if path else ""),
        json.dumps(body).encode() if body is not None else None,
        limit=4 * 1024 * 1024,
        headers=headers,
        timeout=timeout,
        opener=opener,
        error_headers=error_headers,
    )
    if not status:
        raise GatewayError(502, "gateway_unavailable")
    if not 200 <= status < 300:
        code = code or _code(answer)
        raise GatewayError(
            status,
            code if code in SOCIAL_CODES else "gateway_error",
            _retry_after(error_headers.get("Retry-After", "")),
        )
    if code == "too_large":
        raise GatewayError(502, "response_too_large")
    try:
        return json.loads(answer) if status != 204 else {}
    except ValueError:
        raise GatewayError(502, "gateway_unavailable") from None


def _send(request, timeout):
    """`check`'s transport, built for each call so it reads the environment's proxy as it is now. A redirect is
    answered as the HTTP error it is. Plain HTTP (only ever to this computer, `safe_base`) goes straight there: a proxy
    would receive the key in clear. HTTPS may use the environment's proxy, which only tunnels it."""
    handlers = [_Unredirected]
    if urllib.parse.urlsplit(request.full_url).scheme == "http":
        handlers.append(urllib.request.ProxyHandler({}))
    return branded_opener(*handlers).open(request, timeout=timeout)


def state_of_error(status, code):
    """The connection's state from an error answer of `<base>/key`: its HTTP status and the Gateway's code. A
    redirect is a URL that is not the Gateway's."""
    if code == REVOKED_KEY:
        return "revoked"
    if code == UNKNOWN_KEY or status in (401, 403):
        return "unknown"
    if code == CAP_REACHED:
        return "cap_reached"
    if code == RATE_LIMITED or status == 429:
        return "busy"
    return "not_ready" if status == 404 or 300 <= status < 400 else "unreachable"


def describe(state, used=None):
    """What the connection says for `state`, with the used share as a whole percent."""
    percent = int(min(max(used or WARN_AT, 0), 1) * 100)
    return MESSAGES.get(state, MESSAGES["unreachable"]).format(percent=percent)


def check(key, url="", timeout=TIMEOUT, opener=None):
    """{state, working, message, used} for a gateway key. `working` is False only for a key the Gateway refuses or a
    URL the key may not go to (`safe_base`, checked before anything is sent); an unreachable Gateway is not called
    broken. `opener(request, timeout)` is the tests' seam."""
    if not key:
        return {"state": "none", "working": False, "message": "No Agent Tools key saved.", "used": None}
    try:
        base = safe_base(url)
    except ValueError:
        return {"state": "bad_url", "working": False, "message": describe("bad_url"), "used": None}
    status, answer, code = _exchange(
        "GET",
        base + "/key",
        None,
        "application/json",
        headers={"Authorization": "Bearer " + key},
        timeout=timeout,
        opener=opener,
    )
    state, used, amounts = "unreachable", None, {}
    if status and not code:
        try:
            payload = json.loads(answer)
            state, used = state_of(payload)
            amounts = {
                k: round(float(payload[k]), 2)
                for k in ("spent_usd", "cap_usd")
                if isinstance(payload, dict)
                and isinstance(payload.get(k), (int, float))
                and not isinstance(payload.get(k), bool)
                and payload[k] >= 0
            }
        except ValueError:
            state, used, amounts = "unreachable", None, {}
    elif status:
        state = state_of_error(status, code)
    return {
        "state": state,
        "working": state not in REFUSED,
        "message": describe(state, used),
        "used": round(used, 4) if used is not None else None,
        **amounts,
    }


def month_after(moment):
    """The start of the UTC month after `moment` (an aware datetime): when a key's spent cap is lifted."""
    moment = moment.astimezone(datetime.timezone.utc)
    year, month = (moment.year + 1, 1) if moment.month == 12 else (moment.year, moment.month + 1)
    return datetime.datetime(year, month, 1, tzinfo=datetime.timezone.utc)


def cap_reached(text):
    """Whether a model error a bot's turn ended with is the Gateway's cap (`cap_reached`), not a rate limit."""
    return CAP_REACHED in str(text or "")


def out_of_credit(text):
    """Whether a model error is the Gateway pausing the company's Tico models for want of credit (`out_of_credit`), in
    the runner's plain words or, from an older runner, the Gateway's own JSON."""
    return re.search(r'[("]' + OUT_OF_CREDIT + r'[")]', str(text or "")) is not None


# A Cloudflare error page in place of the service's own answer (the Gateway at updates.tico.team, or a provider's API):
# `{"title": "Error 502: Bad gateway", "cloudflare_error": true, "ray_id": ..}`, or its HTML page. Its boilerplate says
# "the origin is overloaded or misconfigured" for every 502, and that word is not a busy model: on Tico Team (Nov 18)
# it read as model capacity, so a check on a Tico model retried every two minutes as "usage_limited".
_EDGE_RE = re.compile(
    r'"cloudflare_error"\s*:\s*true|/cloudflare-5xx-errors/|\berror code 5\d\d\b[\s\S]*\bcloudflare\b', re.I
)
_EDGE_STATUS_RE = re.compile(r'"status"\s*:\s*(5\d\d)\b|\b(5\d\d)\b')
_EDGE_TITLE_RE = re.compile(r'"title"\s*:\s*"(?:Error )?(?:5\d\d:\s*)?([^"]{1,60})"')
_EDGE_RAY_RE = re.compile(r'"ray_id"\s*:\s*"([0-9a-f]{8,32})"|\bray id:?\s*(?:<[^>]*>\s*)*([0-9a-f]{8,32})\b', re.I)
_EDGE_ZONE_RE = re.compile(r'"zone"\s*:\s*"([a-z0-9.-]{1,100})"', re.I)


def edge_outage(text):
    """Whether a model error is a Cloudflare 5xx page: the service behind it is down, not a login's limit."""
    return _EDGE_RE.search(str(text or "")) is not None


def edge_summary(text):
    """A Cloudflare 5xx page in one line for Runs and logs, keeping its status, host and ray id (what Cloudflare and
    Tico support look a failure up by), or '' when `text` is not one."""
    text = str(text or "")
    if not edge_outage(text):
        return ""
    found = _EDGE_STATUS_RE.search(text)
    status = (found[1] or found[2]) if found else ""
    title = _EDGE_TITLE_RE.search(text)
    ray = _EDGE_RAY_RE.search(text)
    zone = _EDGE_ZONE_RE.search(text)
    words = (title[1].strip() if title else "") or "server error"
    out = " ".join(p for p in (status, words) if p) + " from " + (zone[1] if zone else "Cloudflare")
    ray_id = (ray[1] or ray[2]) if ray else ""
    return out + (f" (Cloudflare ray {ray_id})" if ray_id else " (Cloudflare)")


def run_code(text):
    """The Gateway's code a bot's model error ends with, `not_found` for a 404 from it, or ''. Only read for runs on a
    Tico model. A Cloudflare 5xx page (`edge_outage`) is the Gateway unavailable: an older runner sent it as it came."""
    text = str(text or "")
    named = [code for code in CODES if f"({code})" in text or f": {code})" in text]
    if named:
        return named[0]
    bare = [code for code in CODES if code in text]
    if bare:
        return bare[0]
    if edge_outage(text):
        return UNAVAILABLE
    return NOT_FOUND if not_served(text) else ""


def run_status(code, text=""):
    """What a bot's status says about a run the Gateway refused with `code`, before what happens to the run."""
    if code == "unknown_model":
        return "Tico doesn't offer this model. Choose another in the agent's Model controls"
    if code == "no_route":
        return "No Tico route for this request"
    if code == NOT_FOUND:
        return NOT_SERVED + ". Check the Agent Tools address in Settings > Providers"
    if code == UNAVAILABLE:
        return "Tico models are unavailable, try again"
    if code == NOT_ISOLATED:
        return (
            "Tico models need a runner that runs bots as their own user (Tico's Docker runner). This computer "
            "can't, so pick another model or move the bot"
        )
    # unsupported_field, bad_request, upstream_refused: the Gateway's own (fixed) words on what it refused.
    said = re.search(r"refused the request as sent: (.+?) \(" + re.escape(code) + r"\)", str(text or ""))
    return "Tico models refused the request as sent" + (f": {said[1][:200]}" if said else "")


def rate_limited(text):
    """Whether a model error is the Gateway's key or address rate limit."""
    # A runner from before the rename still names it "Tico AI Gateway".
    text = str(text or "")
    return f"({RATE_LIMITED})" in text and ("Tico models" in text or "Tico AI Gateway" in text)


def not_served(text):
    """Whether a model error a bot's turn ended with is a 404 from the Gateway: no chat endpoint there yet, or a wrong
    URL. Only read for runs on a Tico model."""
    text = str(text or "").lower()
    return "model_not_found" in text or re.search(r"\b404\b", text) is not None or "not found" in text


def key_refused(text):
    """Whether a model error a bot's turn ended with is the Gateway refusing the key (revoked or unknown)."""
    text = str(text or "")
    return REVOKED_KEY in text or UNKNOWN_KEY in text


def bot_id(secret, slug):
    """The opaque id the Gateway's ledger keeps for a bot: never its name, and only this install can make it."""
    if not secret or not slug:
        return ""
    return "gb_" + hmac.new(secret.encode(), str(slug).encode(), hashlib.sha256).hexdigest()[:16]


REASON_CHARS = 300


def _refusal(body):
    """{"detail": the Gateway's reason, trimmed to REASON_CHARS} for an error answer that gave one (HQ's `detail` on a
    refused request), else {}."""
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return {}
    detail = payload.get("detail") if isinstance(payload, dict) else None
    detail = detail.strip()[:REASON_CHARS] if isinstance(detail, str) else ""
    return {"detail": detail} if detail else {}


def _post(url, body, headers, timeout, opener, *, reason=False):
    """(status, payload, code) for a POST to the Gateway: payload is the 2xx answer, code the error's. With `reason`, an
    error's payload is its `_refusal`. An unreachable Gateway is status 0."""
    status, answer, code = _exchange(
        "POST", url, json.dumps(body).encode(), "application/json", headers=headers, timeout=timeout, opener=opener
    )
    if code:
        return status, (_refusal(answer) if reason else {}), code
    try:
        payload = json.loads(answer)
    except ValueError:
        return 0, {}, "unreachable"
    return status, payload if isinstance(payload, dict) else {}, ""


def enroll(url, install, secret, invite="", version="", timeout=TIMEOUT, opener=None):
    """Ask the Gateway for this install's key: (status, {key, key_id, rotate_after} or {}, error code). With `invite`
    the first time; without it an install that lost its key gets a new one by its secret."""
    base = safe_base(url)
    body = {
        "install": install,
        "secret": secret,
        **({"invite": invite} if invite else {}),
        **({"version": version} if version else {}),
    }
    return _post(base + ENROLL, body, {}, timeout, opener)


def rotate(url, key, timeout=TIMEOUT, opener=None):
    """Swap `key` for a new one: (status, {key, key_id, rotate_after, old_valid_until} or {}, error code)."""
    return _post(safe_base(url) + ROTATE, {}, {"Authorization": "Bearer " + key}, timeout, opener)


def search(url, key, query, max_results=5, headers=None, timeout=25, opener=None):
    """Tico HQ's web search (`POST <base>/search`, the gateway key): (status, {results: [{title, url, snippet}], answer,
    usage: {cost_usd}} or {}, error code). Only the fields the Gateway documents are kept, each cut to a sensible
    length, because the pages behind them are other people's text."""
    status, payload, code = _post(
        safe_base(url) + "/search",
        {"query": str(query)[:500], "max_results": max(1, min(10, int(max_results)))},
        {"Authorization": "Bearer " + key, **(headers or {})},
        timeout,
        opener,
    )
    if status != 200:
        return status, {}, code
    results = [
        {
            "title": str(r.get("title") or "")[:200],
            "url": str(r.get("url") or "")[:500],
            "snippet": str(r.get("snippet") or "")[:1000],
        }
        for r in payload.get("results") or []
        if isinstance(r, dict)
    ][:20]
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    cost = usage.get("cost_usd")
    return (
        200,
        {
            "results": results,
            "answer": str(payload.get("answer") or "")[:4000],
            "usage": {"cost_usd": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None},
        },
        "",
    )


def image(
    url,
    key,
    prompt,
    category=None,
    images=(),
    size=None,
    count=1,
    headers=None,
    timeout=130,
    opener=None,
    model=IMAGE_MODEL,
    quality=None,
):
    """Tico HQ's image maker (`POST <base>/images`, the gateway key): (status, {model, category or quality, images:
    [{mime, b64}], usage: {cost_usd}} or {}, error code). `model` is HQ's id (tico-images-low, tico-images-high, tico-svg,
    or the alias tico-images-1.0 that takes a `category`); a chat model takes `category`, the SVG model `quality`. The
    references are base64 data URLs the caller has checked; the images come back as the Gateway sent them. A count the
    Gateway gives less than asked for is the answer's own."""
    body = {"model": str(model), "prompt": str(prompt)[:4000], "count": max(1, min(4, int(count)))}
    if category:
        body["category"] = str(category)
    if quality:
        body["quality"] = str(quality)
    if images:
        body["images"] = [str(ref) for ref in images][:4]
    if size:
        body["size"] = str(size)[:20]
    status, payload, code = _post(
        safe_base(url) + "/images", body, {"Authorization": "Bearer " + key, **(headers or {})}, timeout, opener
    )
    if status != 200:
        return status, {}, code
    made = [
        {"mime": str(i.get("mime") or "")[:40], "b64": str(i.get("b64") or "")}
        for i in payload.get("images") or []
        if isinstance(i, dict) and i.get("b64")
    ][:4]
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    cost = usage.get("cost_usd")
    answer = {
        "model": str(payload.get("model") or model)[:60],
        "images": made,
        "usage": {"cost_usd": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None},
    }
    if category:
        answer["category"] = str(payload.get("category") or category)[:20]
    if quality:
        answer["quality"] = str(payload.get("quality") or quality)[:20]
    return 200, answer, ""


# A video job's answer keys the caller may see (HQ's public view: no provider id, no request, no content path).
VIDEO_FIELDS = ("id", "status", "seconds", "resolution", "aspect", "audio", "cost_usd")
VIDEO_MODEL = "tico-video"
# The most one video's MP4 the computer takes from HQ (a 4k, 15-second clip is well under this).
VIDEO_MAX_BYTES = 150 * 1024 * 1024
VIDEO_TIMEOUT = 120
_JOB = re.compile(r"gv_[0-9a-f]{24}")


def job_path(job_id):
    """`/videos/<id>` for a job id HQ made (`gv_` and 24 hex digits); None for anything else."""
    return "/videos/" + job_id if _JOB.fullmatch(str(job_id)) else None


def video_submit(url, key, body, headers=None, timeout=TIMEOUT, opener=None):
    """Tico HQ's video maker (`POST <base>/videos`, the gateway key): (202, {id, status}, "") for a queued job, or
    (status, {}, error code). A refused request says why: (status, {"detail": reason}, code). `body` is the request as
    the door takes it (model, prompt, seconds, resolution, aspect, audio and the frames that are given)."""
    status, payload, code = _post(
        safe_base(url) + "/videos",
        body,
        {"Authorization": "Bearer " + key, **(headers or {})},
        timeout,
        opener,
        reason=True,
    )
    if status != 202:
        return status, (payload if code else {}), code
    if not _JOB.fullmatch(str(payload.get("id") or "")):
        return 502, {}, "unreadable"
    return 202, {"id": str(payload["id"]), "status": str(payload.get("status") or "queued")[:20]}, ""


def video_status(url, key, job_id, headers=None, timeout=TIMEOUT, opener=None):
    """Tico HQ's view of a video job (`GET <base>/videos/<id>`): (200, the VIDEO_FIELDS of the job, ""), or (status, {},
    error code). An id that is not a job id is 404 here, as HQ answers an unknown one."""
    path = job_path(job_id)
    if path is None:
        return 404, {}, NOT_FOUND
    status, payload, code = _get(
        safe_base(url) + path, {"Authorization": "Bearer " + key, **(headers or {})}, timeout, opener
    )
    if status != 200:
        return status, {}, code
    job = {field: payload[field] for field in VIDEO_FIELDS if field in payload}
    if "cost_usd" in job and (isinstance(job["cost_usd"], bool) or not isinstance(job["cost_usd"], (int, float))):
        job["cost_usd"] = None
    return 200, job, ""


def video_content(url, key, job_id, headers=None, timeout=VIDEO_TIMEOUT, opener=None, limit=VIDEO_MAX_BYTES):
    """The MP4 of a done job (`GET <base>/videos/<id>/content`): (200, bytes, ""), or (status, b"", code) -- 409 not_ready
    or failed, 410 expired. A video longer than `limit` is (200, b"", "too_large")."""
    path = job_path(job_id)
    if path is None:
        return 404, b"", NOT_FOUND
    return _get_bytes(
        safe_base(url) + path + "/content",
        {"Authorization": "Bearer " + key, **(headers or {})},
        timeout,
        opener,
        limit,
    )


# HQ hands back a job when the lookup is still running. Email check is synchronous and has no job.
DATA_SERVICES = (
    "seo",
    "competitor-ads",
    "reviews",
    "places",
    "people",
    "companies",
    "social",
    "listings",
    "email-check",
)
DATA_FIELDS = ("id", "service", "op", "status", "results", "count", "truncated", "cost_usd", "subject")
DATA_TIMEOUT = 90
DATA_MAX_BYTES = 2 * 1024 * 1024 + 4096  # HQ caps the rows at 2 MiB, with room for the job envelope
DATA_JOB = re.compile(r"gd_[0-9a-f]{24}")


def _data_reply(status, answer, code, *, needs_job=True):
    if code:
        return (status if status >= 400 else 0), _refusal(answer), code
    try:
        payload = json.loads(answer)
    except ValueError:
        return 0, {}, "unreadable"
    if not isinstance(payload, dict) or status not in (200, 202):
        return 0, {}, "unreadable"
    if needs_job and not DATA_JOB.fullmatch(str(payload.get("id", ""))):
        return 0, {}, "unreadable"
    if not needs_job and (status != 200 or payload.get("status") != "done"):
        return 0, {}, "unreadable"
    kept = {field: payload[field] for field in DATA_FIELDS if field in payload}
    if not needs_job:
        kept.pop("id", None)
    if kept.get("status") == "failed":
        kept["error"] = str(payload.get("error") or "failed")[:40]
    kept["untrusted"] = True
    return status, kept, ""


def data_call(url, key, service, body, headers=None, timeout=DATA_TIMEOUT, opener=None):
    """Start a metered lookup. Return (status, answer, error code), with a job id for async lookups."""
    return _data_reply(
        *_exchange(
            "POST",
            safe_base(url) + "/data/" + service,
            json.dumps(body).encode(),
            "application/json",
            DATA_MAX_BYTES,
            headers={"Authorization": "Bearer " + key, **(headers or {})},
            timeout=timeout,
            opener=opener,
        ),
        needs_job=service != "email-check",
    )


def data_job(url, key, job_id, headers=None, timeout=TIMEOUT, opener=None):
    """Read a job with the key that made it. HQ returns 404 for another key's job and 410 once its results expire."""
    if not DATA_JOB.fullmatch(job_id):
        return 404, {}, NOT_FOUND
    return _data_reply(
        *_exchange(
            "GET",
            safe_base(url) + "/data/jobs/" + job_id,
            None,
            "application/json",
            DATA_MAX_BYTES,
            headers={"Authorization": "Bearer " + key, **(headers or {})},
            timeout=timeout,
            opener=opener,
        )
    )


def _get(url, headers, timeout, opener):
    """(status, payload, code) for a GET to the Gateway, as `_post` answers a POST."""
    status, answer, code = _exchange(
        "GET", url, None, "application/json", headers=headers, timeout=timeout, opener=opener
    )
    if status != 200:
        return status, {}, code
    try:
        payload = json.loads(answer or b"{}")
    except ValueError:
        return 0, {}, "unreadable"
    return 200, payload if isinstance(payload, dict) else {}, ""


def _get_bytes(url, headers, timeout, opener, limit):
    """(status, bytes, code) for a GET of a binary answer, at most `limit` bytes. An error answer keeps no body (the
    transport returns its error body, which is not a video), and a video over `limit` is (200, b"", "too_large")."""
    status, answer, code = _exchange(
        "GET", url, None, "video/mp4", limit, headers=headers, timeout=timeout, opener=opener
    )
    if code == "too_large":
        return 200, b"", code
    if code:
        return status, b"", code
    return status, answer, ""


def _exchange(
    method,
    url,
    body=None,
    accept="application/json",
    limit=None,
    *,
    headers=None,
    timeout=TIMEOUT,
    opener=None,
    error_headers=None,
):
    """(status, body, code): the one transport every Gateway call goes through. A 2xx answer gives its body; over
    `limit` bytes (when given) it gives the first `limit` bytes with code `too_large`. An error answer gives its status
    and the Gateway's code (its status as text when it names none), with its body kept to `limit` bytes (4 KB without
    one). An unreachable Gateway is status 0 and code `unreachable`."""
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            **(headers or {}),
            "Accept": accept,
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with (opener or _send)(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            answer = response.read(limit + 1) if limit else response.read()
    except urllib.error.HTTPError as exc:
        with exc:
            if error_headers is not None and exc.headers is not None:
                error_headers["Retry-After"] = exc.headers.get("Retry-After", "")
            try:
                answer = exc.read(limit or 4096)
            except (OSError, http.client.HTTPException, ValueError, AttributeError):
                answer = b""
            return exc.code, answer, _code(answer) or str(exc.code)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        # IncompleteRead (a connection closed part way through the answer) is an HTTPException, not an OSError.
        return 0, b"", "unreachable"
    if limit and len(answer) > limit:
        return status, answer[:limit], "too_large"
    return status, answer, ""


def fetch(url, key, page, max_tokens=10000, headers=None, timeout=35, opener=None):
    """Tico HQ's page reader (`POST <base>/fetch`, the gateway key): (status, {url, title, content, usage: {cost_usd}} or {},
    error code). Only the fields the Gateway documents are kept; the content is another site's text."""
    status, payload, code = _post(
        safe_base(url) + "/fetch",
        {"url": str(page)[:2000], "max_tokens": max(1000, min(50000, int(max_tokens)))},
        {"Authorization": "Bearer " + key, **(headers or {})},
        timeout,
        opener,
    )
    if status != 200:
        return status, {}, code
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    cost = usage.get("cost_usd")
    return (
        200,
        {
            "url": str(payload.get("url") or page)[:2000],
            "title": str(payload.get("title") or "")[:300],
            "content": str(payload.get("content") or "")[:250000],
            "usage": {"cost_usd": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None},
        },
        "",
    )


def digest(url, key, items, focus=None, style="brief", headers=None, timeout=130, opener=None):
    """Tico HQ's digest (`POST <base>/digest`, the gateway key): (status, {summary, groups: [{title, why, item_ids}],
    dropped, usage: {cost_usd}} or {}, error code). The items are the caller's text, read by the Gateway; the answer keeps
    only the fields the Gateway documents, each cut to a sensible length."""
    body = {"items": list(items)[:300], "style": style if style in ("brief", "full") else "brief"}
    if focus:
        body["focus"] = str(focus)[:500]
    status, payload, code = _post(
        safe_base(url) + "/digest", body, {"Authorization": "Bearer " + key, **(headers or {})}, timeout, opener
    )
    if status != 200:
        return status, {}, code
    groups = [
        {
            "title": str(g.get("title") or "")[:200],
            "why": str(g.get("why") or "")[:600],
            "item_ids": [str(i) for i in g.get("item_ids") or []][:300],
        }
        for g in payload.get("groups") or []
        if isinstance(g, dict)
    ][:100]
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    cost = usage.get("cost_usd")
    return (
        200,
        {
            "summary": str(payload.get("summary") or "")[:12000],
            "groups": groups,
            "dropped": [str(i) for i in payload.get("dropped") or []][:300],
            "usage": {"cost_usd": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None},
        },
        "",
    )


def _call(method, url, body=None, headers=None, timeout=TIMEOUT, opener=None) -> tuple[int, Any, str]:
    """(status, payload, error code) for a call to the Gateway that is not a POST: a GET, or a DELETE that answers no
    body (its payload is {}). An unreachable Gateway is status 0, and an answer too large to keep is `too_large`."""
    status, answer, code = _exchange(
        method,
        url,
        None if body is None else json.dumps(body).encode(),
        "application/json",
        4 * 1024 * 1024,
        headers=headers,
        timeout=timeout,
        opener=opener,
    )
    if code == "too_large":
        return 0, {}, code
    if code:
        return status, {}, code
    try:
        payload = json.loads(answer) if answer else {}
    except ValueError:
        return 0, {}, "unreachable"
    return status, payload if isinstance(payload, dict) else {}, ""


def signals_watches(base, key, timeout=TIMEOUT, opener=None):
    """This install's Signals watches at Tico HQ (`GET <base>/signals/watches`): (status, {watches: [...]}, code)."""
    return _call(
        "GET",
        safe_base(base) + "/signals/watches",
        headers={"Authorization": "Bearer " + key},
        timeout=timeout,
        opener=opener,
    )


def signals_watch(base, key, kind, target, timeout=TIMEOUT, opener=None):
    """Watch `target` (a page's https address, or a release's `github:owner/repo` or feed) at Tico HQ, `kind` page or
    release (`POST <base>/signals/watches`): (status, {id, kind, target, ...}, code). HQ answers the same watch again
    for the same target, so a retry is safe."""
    return _call(
        "POST",
        safe_base(base) + "/signals/watches",
        {"kind": kind, "target": target},
        {"Authorization": "Bearer " + key},
        timeout,
        opener,
    )


def signals_end(base, key, watch_id, timeout=TIMEOUT, opener=None):
    """End one of this install's watches at Tico HQ (`DELETE <base>/signals/watches/<id>`): (status, {}, code); 204 when
    ended, 404 when HQ does not hold it."""
    return _call(
        "DELETE",
        safe_base(base) + "/signals/watches/" + urllib.parse.quote(str(watch_id), safe=""),
        headers={"Authorization": "Bearer " + key},
        timeout=timeout,
        opener=opener,
    )


def signals_changes(base, key, since="", limit=200, timeout=TIMEOUT, opener=None):
    """What Signals found on this install's watches after the cursor `since` (`GET <base>/signals/changes`):
    (status, {changes: [...], next: cursor}, code). Pass `next` back as `since`."""
    query = urllib.parse.urlencode({"since": since, "limit": int(limit)} if since else {"limit": int(limit)})
    return _call(
        "GET",
        safe_base(base) + "/signals/changes?" + query,
        headers={"Authorization": "Bearer " + key},
        timeout=timeout,
        opener=opener,
    )


# The most an answer a speech relay call passes on may be: a transcript of a clip, never a whole file.
RELAY_LIMIT = 30 * 1024 * 1024


def relay(method, url, body=None, headers=None, timeout=TIMEOUT):
    """(status, body bytes) for a speech relay call, the Gateway's answer kept as it is. An
    error answer keeps its status and body; status 0 means the Gateway could not be reached. The key goes only where
    `safe_base` allows it, and never through a redirect."""
    try:
        safe_base(url)
    except ValueError:
        return 0, b""
    status, answer, _code_ = _exchange(
        method, url, body, "application/json", RELAY_LIMIT, headers=headers, timeout=timeout
    )
    return status, answer


SPEECH_RATE = 24000  # the sample rate of the Gateway's speech when it names none
