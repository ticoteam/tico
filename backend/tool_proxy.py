"""The Tools pass-through proxy: `ANY /api/v2/tool-proxy/{tool_id}/{path}` (docs/credential-vault.md#proxied-tools).

A run whose tool is `delivery = 'proxy'` never receives the tool's key. `credential-runtime` hands it a proxy token in
the key's environment variable and the proxy's address in `TICO_TOOL_<ID>_URL`; the run calls the vendor's API through
that address with the token where the key would go. Here the token is checked, the key chosen by the caller's level
(backend/api_tools.py `key_for`), the vendor's auth rewritten per the tool's `auth_scheme`, and the call forwarded to
`base_url + path` with its query string. The answer streams back with the key scrubbed out of it, and one `tool_calls`
row records the call: its path and query keys, never a query value, a body or the key.

The token is the only credential: it carries no Tico identity, so the request guard (backend/app.py) lets this prefix
through to the route, which answers 401 for anything not signed here. A token is HMAC-SHA256 over its claims with a key
derived from the vault's data key, and names the tool, the grant subject and what it was minted for:
- `a`: a bot run's attempt; valid while that attempt is leased or running on its assigned computer (the same check a
  run token gets, `validate_identity`), never after.
- `r`: a watcher on a computer (`runner-watcher-credentials`); valid while that active bot is assigned there, for TTL.
- `g`: an external agent's standing credential (backend/agents.py); valid while it is not revoked, for TTL.
Every call also re-reads the subject's level, so taking a level away stops the next call, not the next run.

At Read with only a Read and write key, the proxy lets through GET, HEAD and OPTIONS, and a POST only as MCP calls that
read (`MCP_READS`, and `tools/call` of a tool the server's own tools/list marked `readOnlyHint` or an administrator marked
Only reads, backend/mcp_connect.py `only_reads`). A bot held at Read on a
tool whose keys go to computers is sent here too, when the tool has an API address (backend/api_tools.py
`computer_way`), and so is a write key of an ads, payments or CRM tool (`proxy_policy`), its writes gated.

An agent's write meets the org rules before the key goes in (backend/rule_links.py): one that breaks a Block or an
Escalate rule is refused, 403 `rule_blocked` naming the rules, and nothing is sent.

Refusals are the app's error envelope with a `detail` that names the one setting that would change it.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qsl, quote, urlsplit

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import api_routing, egress, outbound_tls, rule_links
from . import tool_services as TS
from .auth import Identity, validate_identity
from .store import H, Problem
from .deps import Injected

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .credentials import Vault

LOG = logging.getLogger('tico.tool_proxy')
PREFIX = '/api/v2/tool-proxy/'
TOKEN_PREFIX = 'tpx1.'
TOKEN_RE = re.compile(r'tpx1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')
SAFE = frozenset(('GET', 'HEAD', 'OPTIONS'))
METHODS = ['GET', 'HEAD', 'OPTIONS', 'POST', 'PUT', 'PATCH', 'DELETE']
MAX_BODY = 25 * 1024 * 1024
# MCP over HTTP is JSON-RPC in POST bodies. At Read with only a Read and write key these calls pass, as reads: the
# session's own set-up and listings, and `tools/call` of a tool the server's own tools/list marked readOnlyHint or an
# administrator marked Only reads (read from the tool's row on every call, so it holds across a restart).
MCP_READS = frozenset(
    (
        'initialize',
        'server/discover',  # what the 2026-07-28 protocol asks in place of initialize: versions, capabilities, name
        'ping',
        'tools/list',
        'resources/list',
        'resources/templates/list',
        'resources/read',
        'prompts/list',
        'prompts/get',
        'completion/complete',
        'logging/setLevel',
    )
)
READ_ONLY_TOOLS = {}  # Legacy API tools with no registered MCP address can learn hints only in memory.
MAX_LISTING = 4 * 1024 * 1024
TTL = 12 * 3600  # a watcher's or an agent's token; a run's lasts exactly as long as its attempt
TIMEOUT = httpx.Timeout(300.0, connect=10.0, pool=10.0)
RESOLVE_BUDGET = 10.0
# Never forwarded either way: hop-by-hop headers, the caller's own sign-in, and what a proxy in front of Tico added.
HOP = frozenset(
    (
        'connection',
        'keep-alive',
        'proxy-authenticate',
        'proxy-authorization',
        'te',
        'trailer',
        'trailers',
        'transfer-encoding',
        'upgrade',
        'host',
        'content-length',
    )
)
# The answer is decoded here to scrub it, so only the encodings httpx decodes are asked for.
REQUEST_DROP = frozenset(
    ('authorization', 'cookie', 'forwarded', 'x-real-ip', 'true-client-ip', 'via', 'accept-encoding')
)
REQUEST_DROP_PREFIXES = ('x-forwarded-', 'cf-', 'x-tico-', 'x-amzn-')
# The answer is served from Tico's own origin: nothing in it may set a cookie there, widen CORS or run as a page.
RESPONSE_DROP = frozenset(
    ('set-cookie', 'content-encoding', 'content-security-policy', 'strict-transport-security', 'alt-svc')
)
RESPONSE_DROP_PREFIXES = ('access-control-',)


def url_env(tool_id):
    """The variable a run reads the proxy's address from: `TICO_TOOL_CLOSE_CRM_URL` for `close-crm`."""
    return 'TICO_TOOL_' + re.sub(r'[^A-Z0-9]', '_', str(tool_id).upper()) + '_URL'


def proxy_url(settings, tool_id):
    """The proxy's address for one tool, on the address runs reach this server by."""
    return (settings.runner_url or settings.public_url).rstrip('/') + PREFIX + quote(str(tool_id), safe='')


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _signing_key(c, vault):
    return hmac.new(vault.cipher.key(c), b'tico-tool-proxy:v1', hashlib.sha256).digest()


def mint(c, vault, tool_id, subject, *, attempt='', runner='', agent=False, now=None):
    """A proxy token for `subject` on `tool_id`, bound to a run's attempt, else to a computer's watcher or an agent."""
    claims = {'t': tool_id, 's': subject}
    if attempt:
        claims['a'] = attempt
    else:
        claims['r' if runner else 'g'] = runner or '1'
        claims['e'] = int(now if now is not None else time.time()) + TTL
    body = _b64(json.dumps(claims, separators=(',', ':'), sort_keys=True).encode())
    return TOKEN_PREFIX + body + '.' + _b64(hmac.new(_signing_key(c, vault), body.encode(), hashlib.sha256).digest())


def home_of(row, tool):
    """The tool id a key's proxy address names: the tool it was on before it was grouped onto its vendor account's tool
    (`credentials.former_tool_id`, backend/tool_templates.py), so a run's `TICO_TOOL_<ID>_URL` never changes, else its
    own tool's."""
    try:
        former = row['former_tool_id']
    except (IndexError, KeyError):
        former = None
    return former or tool['id']


def tool_for(c, tool_id):
    """The tools row a proxy address names: the tool, or the tool a grouped tool's key was moved onto from it."""
    tool = c.execute('SELECT * FROM tools WHERE id=?', (tool_id,)).fetchone()
    if tool is not None:
        return tool
    try:
        moved = c.execute(
            'SELECT tool_id FROM credentials WHERE former_tool_id=? AND tool_id IS NOT NULL LIMIT 1', (tool_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None  # a file from before grouping
    return c.execute('SELECT * FROM tools WHERE id=?', (moved[0],)).fetchone() if moved else None


def proxied_tools(c):
    """{tool id: tool row} for every tool whose calls go through the proxy."""
    return {r['id']: r for r in c.execute("SELECT * FROM tools WHERE delivery='proxy'")}


def runtime_item(c, vault, settings, row, tool, subject, *, attempt='', runner='', agent=False):
    """What a run is handed for a held credential of a proxied tool: a proxy token where the key would be, and the
    proxy's address in `url_env`. Never the key."""
    token = mint(c, vault, tool['id'], subject, attempt=attempt, runner=runner, agent=agent)
    home = home_of(row, tool)
    return {
        'id': row['id'],
        'name': row['name'],
        'env': row['env'],
        'kind': row['kind'],
        'value': token,
        'tool': tool['name'] or tool['id'],
        'proxy_url': proxy_url(settings, home),
        'url_env': url_env(home),
        # The vendor address the proxy forwards to: the runner sends a declared MCP server under it through the proxy.
        'base_url': tool['base_url'] or '',
    }


def claims_of(c, vault, token):
    """The claims of a token signed here, or None."""
    if not token or not token.startswith(TOKEN_PREFIX):
        return None
    body, _, mac = token[len(TOKEN_PREFIX) :].partition('.')
    try:
        signing = _signing_key(c, vault)
    except (Problem, sqlite3.Error):
        return None  # no data key yet (nothing was ever stored): nothing was ever signed either
    good = _b64(hmac.new(signing, body.encode(), hashlib.sha256).digest())
    if not body or not hmac.compare_digest(mac.encode(), good.encode()):
        return None
    try:
        claims = json.loads(_unb64(body))
    except ValueError:
        return None
    return claims if isinstance(claims, dict) and claims.get('t') and claims.get('s') else None


def holder_live(c, claims, now=None):
    """Whether what the token was minted for still holds: the attempt live on its computer, the watcher's bot still
    assigned there, the agent not revoked. The subject's level is checked separately, on every call."""
    subject = str(claims['s'])
    if 'a' not in claims and int(claims.get('e') or 0) <= int(now if now is not None else time.time()):
        return False
    try:
        if 'a' in claims:
            row = c.execute('SELECT id,bot_id,runner_id FROM attempts WHERE id=?', (str(claims['a']),)).fetchone()
            if not row or 'bot:' + row['bot_id'] != subject:
                return False
            validate_identity(c, Identity(subject, 'bot', runner_id=row['runner_id'] or '', attempt_id=row['id']))
        elif 'r' in claims:
            if not c.execute(
                "SELECT 1 FROM runners r JOIN assignments a ON a.runner_id=r.id JOIN bots b ON b.id=a.bot "
                "WHERE r.id=? AND r.revoked_at IS NULL AND 'bot:'||a.bot=? AND b.state='active'",
                (str(claims['r']), subject),
            ).fetchone():
                return False
        else:
            validate_identity(c, Identity(subject, 'bot', agent='agent'))
    except Problem:
        return False
    return True


def found_token(request, scheme, names=(), params=()):
    """The proxy token wherever the caller put it: Bearer, either half of Basic, the scheme's header or its query
    parameter, or any header or parameter a template's ways send (`names`, `params`). Returns (token, where), where is
    'header' when it sat in the scheme's own header."""
    auth = request.headers.get('authorization', '')
    places = []
    kind, _, value = auth.partition(' ')
    if kind.lower() == 'basic':
        try:
            places.append((base64.b64decode(value.strip(), validate=True).decode('utf-8', 'replace'), 'auth'))
        except ValueError:
            pass
    elif auth:
        places.append((auth, 'auth'))
    if scheme.startswith('header:'):
        places.append((request.headers.get(scheme[7:], ''), 'header'))
    if scheme.startswith('query:'):
        places.append((request.query_params.get(scheme[6:], ''), 'query'))
    places += [(request.headers.get(n, ''), 'template') for n in names if n != 'authorization']
    places += [(request.query_params.get(p, ''), 'query') for p in params]
    for text, where in places:
        match = TOKEN_RE.search(text or '')
        if match:
            return match.group(0), where
    return '', ''


def rpc_calls(body):
    """Calls as (method or None, params), and the list requests by id (value says whether a cursor was sent)."""
    try:
        data = json.loads(body or b'')
    except (ValueError, RecursionError):
        return None, {}
    items = data if isinstance(data, list) else [data]
    if not items or not all(isinstance(m, dict) and m.get('jsonrpc') == '2.0' for m in items):
        return None, {}
    out = []
    listings = {}
    seen_ids = set()
    for m in items:
        method = m.get('method')
        params = m['params'] if isinstance(m.get('params'), dict) else {}
        if method is None and ('result' in m or 'error' in m):
            out.append((None, {}))
        elif isinstance(method, str):
            out.append((method, params))
            request_id = m.get('id')
            if type(request_id) in (str, int):
                if request_id in seen_ids:
                    listings.pop(request_id, None)
                elif method == 'tools/list':
                    listings[request_id] = bool(params.get('cursor'))
                seen_ids.add(request_id)
        else:
            return None, {}
    return out, listings


def mcp_write(calls, read_only):
    """'' when every call only reads, else the first call that may write, named for the refusal."""
    for method, params in calls:
        if method is None or method in MCP_READS or method.startswith('notifications/'):
            continue
        if method == 'tools/call':
            name = str(params.get('name') or '')
            if name and name in read_only:
                continue
            return f'the MCP tool {name or "(unnamed)"}'
        return f'the MCP call {method}'
    return ''


def listing_replies(data):
    """JSON-RPC responses may arrive as JSON, a batch or server-sent events."""
    try:
        message = json.loads(data)
    except (ValueError, RecursionError):
        for event in data.replace(b'\r\n', b'\n').split(b'\n\n'):
            payload = b'\n'.join(line[5:].lstrip() for line in event.splitlines() if line.startswith(b'data:'))
            if payload:
                try:
                    message = json.loads(payload)
                except (ValueError, RecursionError):
                    continue
                yield from message if isinstance(message, list) else [message]
        return
    yield from message if isinstance(message, list) else [message]


def listing_hints(data, requests, secrets, name_limit):
    """Learn only from matching, successful tools/list replies. A missing hint is false."""
    pages = []
    for reply in listing_replies(data):
        if not isinstance(reply, dict) or reply.get('jsonrpc') != '2.0' or 'error' in reply or 'method' in reply:
            continue
        request_id, result = reply.get('id'), reply.get('result')
        if type(request_id) not in (str, int) or request_id not in requests or not isinstance(result, dict):
            continue
        tools = result.get('tools')
        if not isinstance(tools, list):
            continue
        hints = {}
        for item in tools:
            name = item.get('name') if isinstance(item, dict) else None
            if (
                not isinstance(name, str)
                or not name
                or len(name) > name_limit
                or name.encode('utf-8', 'replace').decode() != name
                or scrub_text(name, secrets) != name
                or TOKEN_RE.search(name)
            ):
                continue
            annotations = item.get('annotations')
            hinted = isinstance(annotations, dict) and annotations.get('readOnlyHint') is True
            hints[name] = hints.get(name, True) and hinted
        continuation = requests.pop(request_id)
        pages.append((not continuation and not result.get('nextCursor'), hints))
    return pages


def logged_path(rest, query):
    """What a tool_calls row keeps of a call's address: the path, and the query's keys with their values dropped. A
    proxy token anywhere in it is cut out (the key is, where the row is written: `scrub_text`)."""
    path = '/' + rest.lstrip('/')
    keys = [k for k, _ in parse_qsl(query, keep_blank_values=True)]
    shown = path + ('?' + '&'.join(quote(k, safe='') + '=' for k in keys) if keys else '')
    return TOKEN_RE.sub('[token]', shown)[:500]


def address_problem(base_url, name):
    """Why a tool's address cannot be called through the proxy, by its spelling alone (no lookup), or ''."""
    if not base_url:
        return f'{name} has no API address. Set its address in Library > Apps > {name}.'
    try:
        egress.check(base_url)
    except egress.Blocked as exc:
        return f'{name}\'s API address is refused: {exc.reason}. Change it in Library > Apps > {name}.'
    return ''


def pinned(url, name):
    """(url to connect to, Host, SNI name) for `url`: the name resolved now, refused (egress.Blocked, its reason naming
    the setting) unless every address it resolves to is public, and pinned to the address checked so a second lookup
    (DNS rebinding) cannot send the call elsewhere. Blocking: run it off the event loop."""
    parts = egress.check(url)
    try:
        address = egress.address_for(parts, budget=RESOLVE_BUDGET)
    except egress.Blocked as exc:
        raise egress.Blocked(
            f'{name}\'s API address is refused: {exc.reason}. Change it in Library > Apps > {name}.'
        ) from None
    host = parts.hostname + (f':{parts.port}' if parts.port else '')
    return httpx.URL(url).copy_with(host=address), host, parts.hostname


def secrets_of(key, username, more=()):
    """Every spelling of the key an answer could echo: itself and each Basic encoding it was sent in."""
    out = {key, *more}
    for pair in (f'{key}:', f'{username}:{key}') if key else ():
        out.add(base64.b64encode(pair.encode()).decode())
    return sorted((s for s in out if s), key=len, reverse=True)


def scrub_text(text, secrets):
    for secret in secrets:
        text = text.replace(secret, '[key]')
    return text


class Scrubber:
    """Replaces the key in a streamed answer, holding back enough of each chunk's tail that a key split across two
    chunks is still caught."""

    def __init__(self, secrets):
        self.secrets = [s.encode() for s in secrets]
        self.keep = max((len(s) for s in self.secrets), default=1) - 1
        self.tail = b''

    def feed(self, chunk):
        data = self.tail + chunk
        for secret in self.secrets:
            data = data.replace(secret, b'[key]')
        if self.keep <= 0 or len(data) <= self.keep:
            self.tail = data if self.keep > 0 else b''
            return b'' if self.keep > 0 else data
        self.tail = data[-self.keep :]
        return data[: -self.keep]

    def end(self):
        data, self.tail = self.tail, b''
        return data


def outgoing_headers(request, tool, credential, key, where, auth=None):
    """The caller's headers minus its sign-in and what proxies added, with the vendor's auth set from the key, or, for
    a tool with a template, the headers its template built from every field (`auth`)."""
    scheme = tool['auth_scheme'] or 'bearer'
    named = scheme[7:].lower() if scheme.startswith('header:') and auth is None else ''
    dropped = {k.lower() for k in auth} if auth is not None else set()
    out = []
    for name, value in request.headers.items():
        low = name.lower()
        if low in HOP or low in REQUEST_DROP or low.startswith(REQUEST_DROP_PREFIXES) or (named and low == named):
            continue
        if low in dropped:
            continue
        out.append((name, value))
    out.append(('Accept-Encoding', 'gzip, deflate'))
    if auth is not None:
        out += list(auth.items())
    elif scheme == 'bearer':
        out.append(('Authorization', 'Bearer ' + key))
    elif scheme == 'basic_user':
        out.append(('Authorization', 'Basic ' + base64.b64encode(f'{key}:'.encode()).decode()))
    elif scheme == 'basic_password':
        user = credential['username'] or ''
        out.append(('Authorization', 'Basic ' + base64.b64encode(f'{user}:{key}'.encode()).decode()))
    elif named:
        # "Token <token>" stays "Token <key>": only the token is replaced, whatever the vendor puts around it.
        sent = request.headers.get(named, '') if where == 'header' else ''
        out.append((scheme[7:], TOKEN_RE.sub(lambda _: key, sent) if TOKEN_RE.search(sent) else key))
    return out


def outgoing_query(query, tool, key, params=None):
    """The caller's query string, with the scheme's parameter (when the scheme is a query parameter) set to the key, or,
    for a tool with a template, each parameter its template built (`params`) set."""
    if params is None:
        scheme = tool['auth_scheme'] or ''
        if not scheme.startswith('query:'):
            return query
        params = {scheme[6:]: key}
    if not params:
        return query
    kept = without_key(query, tool, params)
    return '&'.join(([kept] if kept else []) + [quote(p, safe='') + '=' + quote(v, safe='') for p, v in params.items()])


def without_key(query, tool, params=None):
    """The caller's query string without the parameters the key goes in (`outgoing_query`): the address as the gate
    and the address checks read it, before the key is put in."""
    if params is None:
        scheme = tool['auth_scheme'] or ''
        params = {scheme[6:]: ''} if scheme.startswith('query:') else {}
    names = set(params) | {quote(p, safe='') for p in params}
    return '&'.join(part for part in query.split('&') if part and part.split('=', 1)[0] not in names)


def read_only_detail(who, name, mcp=''):
    if mcp.startswith('the MCP tool '):
        return (
            f"{who}'s level on {name} is Read, and {mcp} is not marked read-only by its server. If it only reads, an "
            f'administrator can mark it Only reads in Library > Apps > {name}; otherwise set Read and write.'
        )
    if mcp:
        return (
            f"{who}'s level on {name} is Read: only reads are allowed, and {mcp} may write. "
            'Add a read key or set Read and write.'
        )
    return f"{who}'s level on {name} is Read: this call may write. Add a read key or set Read and write."


def refused(status, code, detail):
    return JSONResponse(
        {'error': {'code': code, 'detail': detail, 'retryable': False}},
        status_code=status,
        headers={'x-content-type-options': 'nosniff'},
    )


router = api_routing.router()


@dataclass(frozen=True)
class Services:
    vault: "Vault"


def wire(app: "FastAPI") -> None:
    """The proxy's vault: the one the app has where the old install stood, kept for every later call."""
    app.state.tool_proxy_services = Services(vault=app.state.vault)


def _services(request: Request) -> Services:
    return request.app.state.tool_proxy_services


@router.api_route(PREFIX + '{tool_id}/{path:path}', methods=METHODS, include_in_schema=False)
async def tool_proxy(request: Request, tool_id: str, path: str, deps: Injected):
    from . import api_tools, mcp_connect

    app = request.app
    store = deps.store
    vault = _services(request).vault
    loop = asyncio.get_running_loop

    def record(
        tool_id, credential_id, subject, level, method, path, status, result, detail, began, gate=None, can_retest=False
    ):
        retest = False
        with cast('AbstractContextManager[sqlite3.Connection]', store.transaction()) as c:
            c.execute(
                'INSERT INTO tool_calls(id,tool_id,credential_id,actor,bot,access_level,method,path,status_code,'
                'result,detail,duration_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    H.new_id(),
                    tool_id,
                    credential_id,
                    subject,
                    subject[4:] if subject.startswith('bot:') else '',
                    level or '',
                    method,
                    path,
                    status,
                    result,
                    detail[:300],
                    int((time.perf_counter() - began) * 1000),
                    H.now(),
                ),
            )
            if credential_id and result == 'sent':
                from .credentials import record_use
                from . import reconnect_tasks

                record_use(c, subject, 'credential.proxied_call', credential_id, {'tool': tool_id}, windowed=True)
                if can_retest and status == 401 and detail != api_tools.MISSING_SCOPE:
                    retest = api_tools.should_retest(c, tool_id, credential_id)
                if not retest:
                    reconnect_tasks.called(c, tool_id, status)
            rule_links.record(c, gate)  # the write's rule check, in the same transaction as its row (in a savepoint)
        return retest

    def gated(subject, tool_id, name, method, body, calls, key, unread, read_only):
        """The write's rule check. A retry under an Idempotency-Key is checked again, never let through on its first
        try's outcome: its names are a cached verdict (no judge call), and `rule_links.record` logs no second event of
        the same outcome. `unread`: a POST over the gate's 1 MB limit that no parse read, so whether it only reads is
        unknown: never judged, decided by the strictest rule it meets (`rule_links.unread`)."""
        link = rule_links.TOOL + tool_id
        try:
            if unread:
                found = rule_links.unread(store, subject, subject, link, 'tool_call')
            else:
                # Every call that may write is read, however long the batch (`rule_links.proxy_output`).
                output = rule_links.proxy_output(
                    name, method, body, calls, lambda call: bool(mcp_write([call], read_only))
                )
                found = rule_links.check_as(
                    store, getattr(app.state, 'judge', None), subject, subject, '', link, 'tool_call', output
                )
        except Exception:  # a fault of the check is unchecked, as the judge being out is: the write goes on
            LOG.exception('The rule check of a proxied write failed')
            found = rule_links.unchecked(subject, subject, link, 'tool_call', 'check_failed')
        return {**found, 'key': key} if key else found

    def plan(request, tool_id, rest, method):
        """Everything the call needs, read once: (refusal, None) or (None, plan)."""
        with store.read() as c:
            tool = tool_for(c, tool_id)
            if not tool:
                return (401, 'identity', 'Invalid tool token', None), None
            from . import tool_templates

            spec = tool_templates.spec_of(tool)
            names, params = tool_templates.auth_names(spec) if spec else ((), ())
            token, where = found_token(request, tool['auth_scheme'] or 'bearer', names, params)
            claims = claims_of(c, vault, token)
            if not claims or claims['t'] != tool['id']:
                return (401, 'identity', 'Invalid tool token', None), None
            subject = str(claims['s'])
            if not holder_live(c, claims):
                return (
                    401,
                    'token_ended',
                    'This tool token has ended with the run it was made for. A new run gets a new one.',
                    None,
                ), None
            name = tool['name'] or tool_id
            tool_id = tool['id']
            auth = None
            try:
                # No level, or no stored key for it: refused with the setting that would allow it (api_tools).
                if spec and spec.get('ways'):
                    auth = tool_templates.proxy_auth(c, vault, tool, spec, subject)
                    credential, level = auth['credential'], auth['level']
                else:
                    credential, level = api_tools.key_for(c, tool_id, subject)
            except Problem as exc:
                return (exc.status, exc.code, exc.detail, (subject, '', tool_id)), None
            log = (subject, level, tool_id)
            problem = address_problem(tool['base_url'] or '', name)
            if problem:
                return (403, 'tool_address', problem, log), None
            # A sign-in (backend/mcp_connect.py) is a Read and write key too: a Read caller is held to MCP reads.
            reads_only = auth['reads_only'] if auth else level == 'read' and credential['access_level'] != 'read'
            who = api_tools._label(c, subject) if reads_only else ''
            if reads_only and method not in SAFE and method != 'POST':
                return (403, 'forbidden', read_only_detail(who, name), log), None
            # An MCP tool's sign-in has no stored key: its access token is fetched below.
            key = None if credential['kind'] == 'oauth' else vault.cipher.decrypt(c, credential)
            return None, {
                'auth': auth,
                'tool': dict(tool),
                'credential': dict(credential),
                'key': key,
                'where': where,
                'subject': subject,
                'level': level,
                'reads_only': reads_only,
                'marked': mcp_connect.marked(tool),
                'who': who,
                'name': name,
            }

    began = time.perf_counter()
    method = request.method.upper()
    raw = (request.scope.get('raw_path') or request.url.path.encode()).decode('latin-1')
    rest = raw.split('/', 5)[5] if raw.count('/') >= 5 else ''
    query = request.scope.get('query_string', b'').decode('latin-1')
    shown = logged_path(rest, query)
    if any(part.lower() in ('.', '..', '%2e', '%2e%2e', '.%2e', '%2e.') for part in rest.split('/')):
        return refused(404, 'not_found', 'Not found')
    refusal, ready = await loop().run_in_executor(None, plan, request, tool_id, rest, method)
    if refusal:
        status, code, detail, log = refusal
        if log:
            await loop().run_in_executor(
                None, record, log[2], None, log[0], log[1], method, shown, status, 'refused', detail, began
            )
        return refused(status, code, detail)
    assert ready is not None  # plan answers a refusal or a plan
    tool, credential, key = ready['tool'], ready['credential'], ready['key']
    tool_id, auth = tool['id'], ready['auth']
    got = ready or {}  # the plan, typed as never None past the refusal above
    # The key's spellings a refusal or an answer could echo. An MCP sign-in's access token is fetched only after the
    # gate, so a refused write never makes the sign-in server refresh it; it joins these once fetched.
    secrets = secrets_of(key or '', credential.get('username') or '', auth['secrets'] if auth else ())
    checked = {}  # the write's rule check, written once with the row its call leaves (`record`)
    log = lambda status, result, detail: loop().run_in_executor(
        None,
        record,
        tool_id,
        credential['id'],
        ready['subject'],
        ready['level'],
        method,
        scrub_text(shown, secrets),
        status,
        result,
        scrub_text(detail, secrets),
        began,
        checked.pop('found', None),
        credential['kind'] != 'oauth' and api_tools._checked_today(tool, credential),
    )
    size = request.headers.get('content-length', '')
    if size.isdigit() and int(size) > MAX_BODY:
        await log(413, 'refused', 'Request body over 25 MB')
        return refused(413, 'too_large', 'A tool call sends at most 25 MB.')
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY:
            await log(413, 'refused', 'Request body over 25 MB')
            return refused(413, 'too_large', 'A tool call sends at most 25 MB.')
        chunks.append(chunk)
    # Read authorization parses a Read caller's POST whatever its size, as before; other POSTs are parsed up to 1 MB.
    # What the gate takes of that parse is `gate_calls`, below.
    small = total <= rule_links.MAX_JUDGED
    post_body = b''.join(chunks) if method == 'POST' and (small or ready['reads_only']) else None
    calls, listings = rpc_calls(post_body) if post_body is not None else (None, {})
    url = tool['base_url'].rstrip('/') + '/' + rest.lstrip('/')
    # Everything before forwarding reads the address without the key's own query parameters (`without_key`): the key
    # goes in only after the gate. So a tool whose key goes in the query has an exact MCP address too.
    asked = without_key(query, tool, auth['query'] if auth else None)
    seen = url + ('?' + asked if asked else '')
    # The gate's MCP read exemption, and the read-only hints it trusts, need that address to be exactly the tool's
    # MCP address.
    mcp = rule_links.mcp_endpoint(tool, seen)
    # Stored vendor hints and Only reads marks authorize calls only at the registered MCP address.
    read_only = mcp_connect.vendor_read_only(tool) | ready['marked'] if mcp else frozenset()
    legacy = not tool.get('mcp_url')
    if legacy:
        read_only = READ_ONLY_TOOLS.get(tool_id, frozenset())
    path = urlsplit(seen).path
    content_types = request.headers.getlist('content-type')
    graphql_body = (
        post_body
        if path == '/graphql'
        and small
        and len(content_types) == 1
        and content_types[0].lower().split(';', 1)[0].strip() == 'application/json'
        and not request.headers.get('content-encoding')
        else None
    )
    vendor_read = TS.vendor_read(tool.get('service'), method, path, seen, graphql_body=graphql_body)
    if ready['reads_only'] and method == 'POST' and not vendor_read:
        # Other POSTs pass at Read only as MCP calls that only read.
        write = mcp_write(calls, read_only) if calls is not None and (path != '/graphql' or mcp) else 'not MCP'
        if write:
            detail = read_only_detail(ready['who'], ready['name'], '' if calls is None else write)
            await log(403, 'refused', detail)
            return refused(403, 'forbidden', detail)
    if method != 'GET' and tool.get('record_owner'):
        from . import outbound_sms

        if outbound_sms.reserved_for_queue(tool, method):
            detail = outbound_sms.SMS_PROXY_REFUSAL
            await log(403, 'refused', detail)
            return refused(403, 'outbound_required', detail)
    # The gate reads a parse up to 1 MB, and at the tool's MCP address Read authorization's parse whatever its size;
    # a large POST anywhere else keeps the name-only check.
    gate_calls = calls if small or mcp else None
    if urlsplit(seen).hostname != urlsplit(tool['base_url']).hostname:
        await log(None, 'refused', 'Address left the tool host')
        return refused(404, 'not_found', 'Not found')
    try:
        target, host, sni = await loop().run_in_executor(None, pinned, seen, tool['name'] or tool_id)
    except egress.Blocked as exc:
        await log(None, 'refused', exc.reason)
        return refused(403, 'tool_address', exc.reason)
    if (
        method not in SAFE
        and not vendor_read
        and not (mcp and gate_calls is not None and not mcp_write(gate_calls, read_only))
    ):
        # The destination checked and pinned, a write meets the org rules on its names only (the tool, the method,
        # MCP methods and tools, a JSON body's key names: never a value) before it is forwarded with the key
        # (backend/rule_links.py). A Block or an Escalate rule broken refuses it here, before the key goes in: nothing
        # is sent. Its one outcome event goes with the call's own row. Judged with or without an Idempotency-Key, a
        # retry under one included.
        sent = b''.join(chunks) if small and not gate_calls else None
        idem = request.headers.get('idempotency-key', '')
        # Only a large POST to the tool's MCP address could be an MCP read no parse saw: whether it writes is unknown,
        # so the strictest rule it meets decides it (`rule_links.unread`). Any other large POST (an upload) keeps its
        # name-only check.
        unread = method == 'POST' and not small and gate_calls is None and mcp
        checked['found'] = await loop().run_in_executor(
            None,
            gated,
            got['subject'],
            tool_id,
            tool['name'] or tool_id,
            method,
            sent,
            gate_calls,
            idem if 0 < len(idem) <= 200 else '',
            unread,
            read_only if mcp else frozenset(),
        )
        if rule_links.stops(checked['found']):
            detail = rule_links.refusal(checked['found'], tool['name'] or tool_id)
            await log(403, 'refused', detail)
            return refused(403, 'rule_blocked', scrub_text(detail, secrets))
    if key is None:
        try:
            key = await loop().run_in_executor(None, mcp_connect.access_token, store, vault, credential['id'])
        except mcp_connect.Failed as exc:
            name = tool['name'] or tool_id
            again = isinstance(exc, mcp_connect.SignInNeeded)
            detail = (
                f'{name} needs a new sign-in: Library > Apps > {name}.'
                if again
                else f'{name}\'s sign-in server did not answer ({exc.reason}).'
            )
            await log(401 if again else 502, 'refused' if again else 'failed', detail)
            return refused(401 if again else 502, 'tool_sign_in', detail)
        secrets = secrets_of(key, credential.get('username') or '', auth['secrets'] if auth else ())
    # The key goes in now, the gate passed: the same address, pinned as checked.
    query = outgoing_query(query, tool, key, auth['query'] if auth else None)
    url += ('?' + query) if query else ''
    target = httpx.URL(url).copy_with(host=target.host)
    revision = None
    client = httpx.AsyncClient(
        transport=getattr(app.state, 'tool_proxy_transport', None),
        timeout=TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        verify=outbound_tls.context(trust_env=False),
    )

    async def forward(key):
        nonlocal revision
        if listings and mcp:
            revision = None
            try:
                revision = await loop().run_in_executor(None, mcp_connect.start_listing, store, tool)
            except sqlite3.Error:
                LOG.warning('Could not reserve MCP listing order for tool %s', tool_id)
        return await client.send(
            client.build_request(
                method,
                target,
                headers=[
                    ('Host', host),
                    *outgoing_headers(request, tool, credential, key, got['where'], auth['headers'] if auth else None),
                ],
                content=b''.join(chunks),
                extensions={'sni_hostname': sni},
            ),
            stream=True,
        )

    try:
        upstream = await forward(key)
        if upstream.status_code == 401 and credential['kind'] == 'oauth':
            # The server ended the access token before its time: refreshed once, and the call sent again.
            await upstream.aclose()
            try:
                key = await loop().run_in_executor(
                    None, lambda: mcp_connect.access_token(store, vault, credential['id'], force=True)
                )
            except mcp_connect.Failed:
                key = None
            if key is None:
                name = tool['name'] or tool_id
                await client.aclose()
                await log(401, 'refused', f'{name} needs a new sign-in')
                return refused(401, 'tool_sign_in', f'{name} needs a new sign-in: Library > Apps > {name}.')
            secrets = secrets_of(key, '')
            upstream = await forward(key)
        # A 401's first bytes are read before its row is written, so the row can say whether the reply names a missing
        # scope. They are relayed first, exactly as they came; nothing else is read ahead.
        stream = upstream.aiter_bytes()
        ahead, seen = [], 0
        if upstream.status_code == 401:
            async for chunk in stream:
                ahead.append(chunk)
                seen += len(chunk)
                if seen >= api_tools.SCOPE_READ:
                    break
    except httpx.HTTPError as exc:
        await client.aclose()
        detail = scrub_text(f'{type(exc).__name__}: {exc}', secrets)[:200]
        await log(None, 'failed', detail)
        return refused(502, 'tool_unreachable', f"{tool['name'] or tool_id} did not answer: {detail}")
    scoped = upstream.status_code == 401 and api_tools.said_missing_scope(
        upstream.headers.get('www-authenticate', ''), b''.join(ahead)
    )
    retest = await log(upstream.status_code, 'sent', api_tools.MISSING_SCOPE if scoped else '')
    if retest:
        check_auth = (auth['headers'], auth['query']) if auth else None
        await loop().run_in_executor(None, api_tools.retest_key, store, tool, credential, key, check_auth)
    headers = [
        (name, scrub_text(value, secrets))
        for name, value in upstream.headers.multi_items()
        if name.lower() not in HOP
        and name.lower() not in RESPONSE_DROP
        and not name.lower().startswith(RESPONSE_DROP_PREFIXES)
    ]
    scrubber = Scrubber(secrets)

    async def relayed():
        for chunk in ahead:
            yield chunk
        async for chunk in stream:
            yield chunk

    async def body():
        heard = bytearray() if listings and (revision is not None or legacy) and upstream.is_success else None
        try:
            async for chunk in relayed():
                if heard is not None:
                    if len(heard) + len(chunk) <= MAX_LISTING:
                        heard.extend(chunk)
                    else:
                        heard = None
                out = scrubber.feed(chunk)
                if out:
                    yield out
            if heard:
                pages = listing_hints(heard, listings, secrets, mcp_connect.NAME_MAX if mcp else MAX_LISTING)
                if pages and revision is not None:
                    try:
                        await loop().run_in_executor(
                            None, mcp_connect.remember_read_hints, store, tool, revision, pages
                        )
                    except sqlite3.Error:
                        LOG.warning('Could not save MCP read-only hints for tool %s', tool_id)
                elif pages:
                    known = READ_ONLY_TOOLS.setdefault(tool_id, set())
                    for _, hints in pages:
                        known.difference_update(hints)
                        for name, read_only in hints.items():
                            if read_only and len(known) < mcp_connect.PROXY_NAMES_MAX:
                                known.add(name)
            tail = scrubber.end()
            if tail:
                yield tail
        finally:
            await upstream.aclose()
            await client.aclose()

    response = StreamingResponse(body(), status_code=upstream.status_code)
    response.raw_headers = [(k.lower().encode('latin-1'), v.encode('latin-1', 'replace')) for k, v in headers] + [
        (b'x-content-type-options', b'nosniff'),
        (b'content-security-policy', b"sandbox; default-src 'none'"),
    ]
    return response
