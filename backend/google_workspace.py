"""Library > Apps > More > Email settings, the Workspace connection: one service-account key for the whole Workspace, kept on this server.

An admin makes the key once (scripts/google-setup.sh, or a key file uploaded in Library > Apps > More > Email settings). The key is sealed
(vault.cipher, context `google-workspace:<id>`) and never leaves the server. For one
mailbox and one service the server signs a JWT with the key, impersonating that mailbox, and gets an access token
(`mint`). The key covers mailboxes on the Workspace's domain (`covers`).

Who may use a mailbox is `authority`: `personal` when the person's own Connect Google grant is live (it always wins),
`workspace` when the active key covers it, otherwise `legacy`, which is what Tico did before. Both credentials stay on
this server (backend/google_tokens.py is the one door to a token), and the server reads, watches and sends the mail
itself: no computer syncs a mailbox.

Nothing here logs a token or a key. Google's refusals reach a caller as a kind, never as Google's text.
"""

import asyncio
import collections
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import cast
import sqlite3
from contextlib import AbstractContextManager

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import Response
from pydantic import Field

from . import api_routing
from . import models as M
from . import outbound_http, routines
from .credentials import administrator, require_admin
from .deps import Injected
from .store import H, Problem

WORKSPACE_SCOPES = {
    "gmail": ["https://www.googleapis.com/auth/gmail.modify"],
    "calendar": ["https://www.googleapis.com/auth/calendar"],
}
# A token minted while What Tico may do turns a service's writes off. Domain-wide delegation takes only scopes the admin
# authorized by name (gmail.modify does not cover gmail.readonly there), so the authorized list carries these too.
READ_ONLY_SCOPES = {
    "gmail": ["https://www.googleapis.com/auth/gmail.readonly"],
    "calendar": ["https://www.googleapis.com/auth/calendar.readonly"],
}
# Google Meet calls in threads (backend/modules/channels/calls/calls.py, docs/meet.md): Tico makes a space as the caller and reads who is in it.
# This scope covers only the spaces Tico made. It is asked for in the setup link and proved by the check, but it is not
# one of What Tico may do: a key without it keeps narrowing as before, and Meet calls stay off for it (`meet_ready`).
MEET_SCOPE = "https://www.googleapis.com/auth/meetings.space.created"
MEET_SCOPES = {"meet": [MEET_SCOPE]}
# A space that cannot exist: Google answering it as missing proves the Meet API took the token (`_probe_meet`).
MEET_PROBE = "https://meet.googleapis.com/v2/spaces/tico-scope-check-0"
# What Tico may do in Google beyond reading (Library > Apps > More > Email settings), one JSON row in registry_metadata. Each is on until an
# admin turns it off. Organize mail and Send mail both need gmail.modify (Google has no narrower scope Tico uses), so
# Send mail is also held in Tico: off, no bot sends (backend/modules/channels/mail/mailbox_access.py, backend/modules/channels/mail/email_sending.py).
PERMISSIONS_KEY = "google_permissions"
PERMISSIONS = ("organize_mail", "send_mail", "change_calendar")
TOKEN_URI = "https://oauth2.googleapis.com/token"
DELEGATION_URL = "https://admin.google.com/ac/owl/domainwidedelegation"
OAUTH_CONTEXT = "google-oauth-client"
GOOGLE_SECONDS = 20
JWT_SECONDS = 3000  # Google takes a JWT for at most an hour
CACHE_MARGIN = 300  # a cached token is used until five minutes before it expires
CACHE_SIZE = 512
FAILING_SECONDS = 900  # token mints refused this long turn a connected key failing
RECHECK_SECONDS = 900  # a pending or failing key is checked again this often ...
RECHECK_WINDOW = 86400  # ... for this long
AUDIT_SECONDS = 3600  # one mint audit row per (mailbox, service, computer) per hour
ACTIVE = ("connected", "failing")
PROBES = (
    ("gmail", "https://gmail.googleapis.com/gmail/v1/users/me/profile"),
    ("calendar", "https://www.googleapis.com/calendar/v3/users/me/calendarList?maxResults=1"),
)
# What Google's token endpoint may answer, as the kind the caller sees (a refusal names no more than this).
TOKEN_KINDS = {"unauthorized_client": "unauthorized_client"}
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
KEY_FIELDS = ("client_email", "client_id", "private_key_id", "private_key")

_VAULT = None
_LOCK = threading.Lock()
_CACHE = collections.OrderedDict()  # (row id, revision, mailbox, service, scopes) -> (answer, expiry in epoch seconds)
_AUDITED = {}  # (mailbox, service, computer) -> epoch seconds of its last audit row


def use_vault(vault):
    """The server's vault (credentials.Vault), which seals the key and the OAuth secret. Set when the routes install."""
    global _VAULT
    _VAULT = vault


def _cipher():
    if _VAULT is None:
        raise Problem("vault_unavailable", "The server's secret store is not ready yet", 503)
    return _VAULT.cipher


def cipher():
    """The vault's cipher, which seals the key, the OAuth secret and people's grants (backend/google_tokens.py)."""
    return _cipher()


def scope_urls():
    """Every scope the Workspace grants, sorted: the link's clientScopeToAdd and the copy text, byte for byte."""
    return sorted(
        {
            scope
            for table in (WORKSPACE_SCOPES, READ_ONLY_SCOPES, MEET_SCOPES)
            for scopes in table.values()
            for scope in scopes
        }
    )


def _narrowing_scopes():
    """The scopes What Tico may do narrows between: Gmail's and Calendar's, never Meet's."""
    return sorted(
        {scope for table in (WORKSPACE_SCOPES, READ_ONLY_SCOPES) for scopes in table.values() for scope in scopes}
    )


def permissions(c):
    """What the company lets Tico do in Google beyond reading: {organize_mail, send_mail, change_calendar}."""
    from .read_cache import metadata

    row = metadata(c, PERMISSIONS_KEY)
    try:
        stored = json.loads(row[0]) if row else {}
    except ValueError:
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    return {name: stored.get(name) is not False for name in PERMISSIONS}


def acts(may=None):
    """Per service, whether its write scope may be used: gmail.modify for Organize or Send, calendar events for
    Change calendar. `may` None is everything (the app's or the key's whole grant)."""
    may = may or dict.fromkeys(PERMISSIONS, True)
    return {"gmail": bool(may["organize_mail"] or may["send_mail"]), "calendar": bool(may["change_calendar"])}


def workspace_scopes(service, may=None):
    """The scopes a Workspace token for `service` is minted with: the write scope, or read only when it is off."""
    return list(WORKSPACE_SCOPES[service] if acts(may)[service] else READ_ONLY_SCOPES[service])


# The scopes a key from before the read-only ones were authorized for (migration 0081): its row's list is null.
LEGACY_SCOPES = sorted(scope for scopes in WORKSPACE_SCOPES.values() for scope in scopes)


def authorized(row):
    """The scopes `row`'s key was authorized for in Google Admin, as its last check proved them or as its upload
    stored them; the first two for a row from before that was kept."""
    try:
        stored = json.loads((row or {}).get("authorized_scopes") or "null")
    except ValueError:
        stored = None
    return sorted(stored) if isinstance(stored, list) and stored else list(LEGACY_SCOPES)


def minting_scopes(service, may, row):
    """What a token for `service` is minted with on `row`: What Tico may do narrows it only to scopes the key was
    authorized for, since Google refuses any other (unauthorized_client). A key authorized for the write scope only
    keeps minting it; the server then holds What Tico may do itself (backend/modules/channels/mail/mailbox_access.py caps each action)."""
    wanted, held = workspace_scopes(service, may), set(authorized(row))
    if set(wanted) <= held or not set(WORKSPACE_SCOPES[service]) <= held:
        return wanted
    return list(WORKSPACE_SCOPES[service])


def narrowable(row):
    """Whether `row`'s key was authorized for every scope What Tico may do narrows, so each of its boxes narrows it.
    Meet's scope is not one of them: a key without it narrows as before."""
    return set(_narrowing_scopes()) <= set(authorized(row))


def meet_ready(c):
    """Whether Google Meet calls can be made: the Workspace key is active and its last check proved the Meet scope."""
    row = active(c)
    return bool(row) and MEET_SCOPE in authorized(row)


def workspace_mailbox(c, actor):
    """The person's own mailbox when the active Workspace key covers it (a Meet space is made as this mailbox), else
    None. Bots and anyone off the roster have none."""
    from .google_connect import mailbox_for

    if not str(actor or "").startswith("human:"):
        return None
    try:
        box = str(mailbox_for(c, H.actor_id(actor))[0] or "").strip().lower()
    except Problem:
        return None
    return box if box and covers(c, box) else None


def google_address(c, actor):
    """The Google account a person opens Google with, for Meet's `authuser`: their Workspace mailbox, else the address of
    their own live Connect Google grant, else None."""
    box = workspace_mailbox(c, actor)
    if box:
        return box
    if not str(actor or "").startswith("human:"):
        return None
    found = c.execute(
        "SELECT mailbox FROM google_connects WHERE person_id=? AND grant_sealed IS NOT NULL LIMIT 1",
        (H.actor_id(actor),),
    ).fetchone()
    return str(found[0]).strip().lower() if found and found[0] else None


def delegation_scopes():
    return ",".join(scope_urls())


def delegation_url(client_id):
    return (
        DELEGATION_URL
        + "?"
        + urllib.parse.urlencode(
            {"clientIdToAdd": client_id, "clientScopeToAdd": delegation_scopes(), "overwriteClientId": "true"}
        )
    )


def clean_domain(value):
    domain = str(value or "").strip().lower()
    if not DOMAIN.fullmatch(domain):
        raise Problem("domain", "Name the Workspace's domain, like acme.example", 422)
    return domain


def _domain(mailbox):
    return str(mailbox or "").strip().lower().rpartition("@")[2]


def _address(mailbox):
    box = str(mailbox or "").strip().lower()
    if "@" not in box:
        raise Problem("mailbox", "Name a mailbox address", 422)
    return box


def _context(row_id):
    return "google-workspace:" + str(row_id)


ACTIVE_SQL = (
    "SELECT * FROM google_workspaces WHERE status IN ('connected','failing') ORDER BY connected_at DESC LIMIT 1"
)


def active(c):
    """The Workspace's active key row (connected or failing), or None. Its one such row is the install's."""
    from . import read_cache

    return read_cache.one_dict(c, ACTIVE_SQL)


def pending(c):
    """The one pending key (a first key, or a replacement while the active one keeps working), or None."""
    found = c.execute(
        "SELECT * FROM google_workspaces WHERE status='pending' ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    return dict(found) if found else None


def connected(c):
    row = active(c)
    return bool(row) and row["status"] == "connected"


def covers(c, mailbox):
    """Whether the active key's Workspace owns this mailbox's domain (a connected or failing key)."""
    row = active(c)
    return bool(row) and _domain(mailbox) == row["domain"]


def _live(c, box):
    return (
        c.execute(
            "SELECT 1 FROM google_connects WHERE lower(mailbox)=? AND grant_sealed IS NOT NULL LIMIT 1", (box,)
        ).fetchone()
        is not None
    )


def _live_mailboxes(c):
    return {row[0] for row in c.execute("SELECT lower(mailbox) FROM google_connects WHERE grant_sealed IS NOT NULL")}


def personal_mailboxes(c):
    """The mailboxes a live Connect Google grant covers, as sync targets: {address, person_id, kind}."""
    return [
        {"address": str(row["mailbox"]).lower(), "person_id": row["person_id"], "kind": "personal"}
        for row in c.execute(
            "SELECT person_id, mailbox FROM google_connects WHERE grant_sealed IS NOT NULL ORDER BY mailbox"
        )
    ]


def _decide(box, row, live):
    if box in live:
        return "personal"
    if row and row["status"] in ACTIVE and _domain(box) == row["domain"]:
        return "workspace"
    return "legacy"


def authority(c, mailbox):
    """Which credential owns this mailbox: 'personal' (a live Connect Google grant, read only or refused included),
    'workspace' (the active key covers its domain, connected or failing), or 'legacy' (today's rules)."""
    box = str(mailbox or "").strip().lower()
    return _decide(box, active(c), {box} if _live(c, box) else set())


def workspace_mailboxes(c):
    """Known active Workspace mailboxes that need a sync even without a message bot. Awaiting people stay private."""
    from . import channel_hooks

    row, live = active(c), _live_mailboxes(c)
    if not row:
        return []
    people = {p["id"] for p in routines._roster(c).get("people", []) if not p.get("hidden")}
    return [
        dict(box)
        for box in c.execute(
            "SELECT address,person_id,kind FROM mailboxes WHERE status='active' AND provider=? "
            "AND (kind='shared' OR person_id IS NOT NULL) ORDER BY address",
            (channel_hooks.MAILBOX_PROVIDER,),
        )
        if (box["kind"] == "shared" or box["person_id"] in people) and _decide(box["address"], row, live) == "workspace"
    ]


def ensure_mailboxes(c, people=None):
    """Each person on the team whose own email the active Workspace key covers gets their own mailbox row, so the server
    watches it (backend/gmail_watch.py `due`) with no message bot. `people` narrows it to those roster people. People
    who left are skipped; a mailbox awaiting its person, or one stopped, is left as it is. Returns the rows."""
    from . import channel_hooks

    row = active(c)
    if not row:
        return []
    listed = people if people is not None else routines._roster(c).get("people") or []
    wanted = [
        (p["id"], str(p.get("email") or "").strip().lower())
        for p in listed
        if not p.get("hidden") and not p.get("directory_left") and _domain(p.get("email")) == row["domain"]
    ]
    return channel_hooks.mail().ensure_own_mailboxes(c, wanted, connection="workspace", created_by="google_workspace")


def backfill_mailboxes(c):
    """Each person a live Connect Google grant or the active Workspace key covers has their own mailbox row: a start job
    for mailboxes connected before connecting made one (backend/start_jobs.py). Idempotent: an existing row is kept."""
    from . import channel_hooks

    granted = [(box["person_id"], box["address"]) for box in personal_mailboxes(c)]
    made = channel_hooks.mail().ensure_own_mailboxes(c, granted, connection="personal", created_by="google_connect")
    return made + ensure_mailboxes(c)


def _fail(status, body):
    """The kind of a token refusal: Google's own words when they name one, else 'other'. Never Google's text."""
    if not status:
        return "other"
    error = str(body.get("error") or "")
    description = str(body.get("error_description") or "").lower()
    if error == "invalid_grant" and ("user" in description or "email" in description):
        return "not_found"
    return TOKEN_KINDS.get(error, "other")


def google_call(url, *, data=None, token=None):
    """(HTTP status, JSON object) from Google: a form POST when `data` is given, else a GET with the bearer `token`.
    A refusal comes back as its status; an unreachable Google as status 0. Tests replace this function."""
    headers = {"Accept": "application/json"}
    body = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        reply = outbound_http.send(
            "POST" if body is not None else "GET", url, headers=headers, content=body, timeout=GOOGLE_SECONDS
        )
    except outbound_http.Failed:
        return 0, {}
    status, raw = reply.status, reply.content
    try:
        parsed = json.loads(raw.decode() or "{}")
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def _exchange(c, row, box, scopes, now):
    """Google's access token for `box` and one service's `scopes`, from a JWT signed with the row's key. Returns
    (answer, epoch)."""
    creds = json.loads(_cipher().unseal(c, _context(row["id"]), row["key_sealed"]))
    assertion = jwt.encode(
        {
            "iss": creds["client_email"],
            "sub": box,
            "scope": " ".join(scopes),
            "aud": TOKEN_URI,
            "iat": int(now),
            "exp": int(now) + JWT_SECONDS,
        },
        creds["private_key"],
        algorithm="RS256",
    )
    status, body = google_call(
        TOKEN_URI, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}
    )
    if status != 200 or not body.get("access_token"):
        raise Problem(
            "not_connected", "Google did not give a token for " + box, 403, extra={"kind": _fail(status, body)}
        )
    lifetime = int(body.get("expires_in") or 3600)
    expires = now + lifetime
    answer = {
        "access_token": body["access_token"],
        "expiry": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)),
        "scopes": list(scopes),
    }
    return answer, expires


def mint(c, mailbox, service, row=None, scopes=None):
    """An access token for `mailbox` and one service ('gmail', 'calendar' or 'meet'), as {access_token, expiry, scopes}.

    `row` is the key row to mint with; None means the active key. A refusal raises Problem 'not_connected' (403)
    with the kind in extra. Callers decide who may ask first (`authority`); this only signs. The answers are cached
    per key revision until five minutes before they expire, so a check that starts on a revision never reads
    another revision's token. Reads only: the caller records the outcome in a write transaction (`record_mint`).
    `scopes` names them outright (a check proving what the key was authorized for); None is `minting_scopes`, and
    Meet's own scope for 'meet' (What Tico may do does not narrow it)."""
    if service not in WORKSPACE_SCOPES and service not in MEET_SCOPES:
        raise Problem("scope", "A token is for gmail, calendar or meet", 422)
    box = _address(mailbox)
    current = dict(row) if row else active(c)
    if not current:
        raise Problem(
            "not_connected", "The Google Workspace connection is not set up", 403, extra={"kind": "not_connected"}
        )
    # Narrowed to What Tico may do. The scopes are in the cache key, so a box turned off takes effect on the next mint.
    if not scopes and service in MEET_SCOPES:
        scopes = MEET_SCOPES[service]
    scopes = list(scopes) if scopes else minting_scopes(service, permissions(c), current)
    key = (current["id"], current["revision"], box, service, tuple(scopes))
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
    if hit and hit[1] > now + CACHE_MARGIN:
        return dict(hit[0])
    answer, expires = _exchange(c, current, box, scopes, now)
    with _LOCK:
        _CACHE[key] = (answer, expires)
        while len(_CACHE) > CACHE_SIZE:
            _CACHE.popitem(last=False)
    return dict(answer)


def forget_tokens():
    """Drop every cached token: the key was replaced or removed, or the Workspace was disconnected."""
    with _LOCK:
        _CACHE.clear()
    from . import google_mcp

    google_mcp.clear_cache()


def oauth_client(c, settings):
    """Tico's Google OAuth client for Connect Google: (client_id, client_secret, 'env' | 'settings'), or None.
    The server's environment wins; otherwise the client an admin pasted into Library > Apps > More > Email settings."""
    if settings.google_oauth_client_id and settings.google_oauth_client_secret:
        return settings.google_oauth_client_id, settings.google_oauth_client_secret, "env"
    found = c.execute("SELECT client_id, secret_sealed FROM google_oauth_clients WHERE singleton=1").fetchone()
    if not found:
        return None
    secret = _cipher().unseal(c, OAUTH_CONTEXT, found["secret_sealed"])
    return found["client_id"], secret, "settings"


def validate_key(key):
    """The fields this server needs from an uploaded service-account key, or a 422 that names only the field.
    The private key is proved by signing a JWT with it, so a key that cannot sign never becomes pending."""
    if not isinstance(key, dict):
        raise Problem("key", "The key is not a JSON object", 422)
    if key.get("type") != "service_account":
        raise Problem("key", "The key is not a service account key", 422)
    for field in KEY_FIELDS:
        if not isinstance(key.get(field), str) or not key[field].strip():
            raise Problem("key", "The key has no " + field, 422)
    if "@" not in key["client_email"]:
        raise Problem("key", "The key's client_email is not an address", 422)
    if key.get("token_uri") != TOKEN_URI:
        raise Problem("key", "The key's token_uri is not Google's token endpoint", 422)
    try:
        signer = serialization.load_pem_private_key(key["private_key"].encode(), password=None)
        if not isinstance(signer, rsa.RSAPrivateKey):  # a public key PEM loads, but cannot sign
            raise ValueError("not an RSA private key")
        jwt.encode({"iss": key["client_email"], "aud": TOKEN_URI}, signer, algorithm="RS256")
    except (TypeError, ValueError, UnsupportedAlgorithm, jwt.PyJWTError):
        raise Problem("key", "The key's private_key is not a usable RSA key", 422) from None
    fields = {field: key[field].strip() for field in KEY_FIELDS}
    fields["project_id"] = str(key.get("project_id") or "").strip()[:200]
    return fields


# ----------------------------------------------------------------------------- setup codes and the upload

CODE_SECONDS = 1800  # a setup command's code lasts thirty minutes
USED_CODE_SECONDS = 600  # key/keep still answers for a code used this recently
BAD_CODES = 20  # this many wrong codes in BAD_WINDOW seconds, server-wide, ...
BAD_WINDOW = 60
LOCKOUT_SECONDS = 60  # ... answer 429 for this long
KEY_BYTES = 16 * 1024  # the largest body a setup upload or key/keep may send (enforced by app.py's guard)
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "google-setup.sh"
GOOGLE_PATH = "/api/v2/google"
SETUP_PATH = "/api/v2/google/setup.sh"
CODE_PATH = "/api/v2/google/workspace/setup-code"
KEY_PATH = "/api/v2/google/workspace/key"
KEEP_PATH = "/api/v2/google/workspace/key/keep"
CHECK_PATH = "/api/v2/google/workspace/check"
WORKSPACE_PATH = "/api/v2/google/workspace"
OAUTH_PATH = "/api/v2/google/oauth-client"
PEOPLE_PATH = "/api/v2/google/people"
PERMISSIONS_PATH = "/api/v2/google/permissions"
PEOPLE_MAX = 500  # the team list's rows a page; `more` says when people were left out
PAGE_BYTES = 256 * 1024  # and its bytes a page, as JSON, so long names cannot make one page huge
CELL_MAX = 200  # the characters of a row's name and of its mailbox; a longer person id is left out
# A page's JSON around its rows, with `next` at its longest (CELL_MAX characters, each escaped as \uXXXX at worst), so
# the whole answer stays inside PAGE_BYTES.
ENVELOPE = len(json.dumps({"people": [], "more": True, "next": "\u0000" * CELL_MAX}).encode())
KEY_KINDS = ("unauthorized_client", "other")  # a refusal about the key itself, not about one mailbox
_BAD = []  # epoch seconds of recent wrong codes
_LOCKOUT = {"until": 0.0}


def code_hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


def setup_code(request):
    """The setup code a request carries as `Authorization: Setup <code>`, or None for any other request."""
    header = request.headers.get("authorization", "")
    return header[len("Setup ") :].strip() if header.startswith("Setup ") else None


def exempt(request):
    """The only requests that pass the sign-in guard without a session: the setup script, and the key upload and its
    keep check when they carry a setup code. Exact method and path, nothing broader (backend/request_guard.py)."""
    path, method = request.url.path, request.method
    if path == SETUP_PATH:
        return method == "GET"
    if path in (KEY_PATH, KEEP_PATH):
        return method == "POST" and setup_code(request) is not None
    return False


def _check_locked(now):
    with _LOCK:
        locked = now < _LOCKOUT["until"]
    if locked:
        raise Problem(
            "slow_down",
            "Too many wrong setup codes. Wait a minute, then run the setup command again.",
            429,
            retryable=True,
        )


def _bad_code(now):
    """Count a wrong code (unknown, used or expired). In memory, so a rolled-back transaction cannot reset it."""
    with _LOCK:
        _BAD.append(now)
        while _BAD and now - _BAD[0] > BAD_WINDOW:
            _BAD.pop(0)
        if len(_BAD) >= BAD_CODES:
            _LOCKOUT["until"] = now + LOCKOUT_SECONDS
            _BAD.clear()


def _newest(c):
    """The newest generation issued, from the counter every setup command and every uploaded key takes its number from
    (`_issue`). Setup codes and uploads share one order, so an older code can never upload over a newer key."""
    return int(c.execute("SELECT issued FROM google_setup_generations WHERE singleton=1").fetchone()[0])


def _issue(c):
    """A new generation, for a setup command or an uploaded key, taken in the caller's transaction. The counter is kept
    apart from the rows it numbers: removing a key or a code does not give its number back, so an older command stays
    superseded after a disconnect."""
    c.execute("UPDATE google_setup_generations SET issued=issued+1 WHERE singleton=1")
    return _newest(c)


def _code_row(c, code):
    """The setup code's row, found by its hash and compared with compare_digest, or None."""
    if not code:
        return None
    digest = code_hash(code)
    found = c.execute("SELECT * FROM google_setup_codes WHERE code_hash=?", (digest,)).fetchone()
    if found is None or not secrets.compare_digest(found["code_hash"], digest):
        return None
    return dict(found)


def _admin_of(c, actor, admins):
    """Whether the person who made a setup command is still a credential administrator."""
    from .credentials import administrator

    return administrator(c, SimpleNamespace(role="human", actor=str(actor or "")), admins)


def _consume_code(c, digest, now):
    """Mark an unused, unexpired code used. True only for the one caller that wins: the update is atomic."""
    cursor = c.execute(
        "UPDATE google_setup_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL AND expires_at>?",
        (now, digest, now),
    )
    return cursor.rowcount == 1


def _epoch(stamp):
    parsed = H.parse_ts(stamp)
    return parsed.timestamp() if parsed else None


def _parse_upload(raw):
    """The upload's JSON object. Never echoes what was sent."""
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise Problem("key", "The upload is not JSON", 422) from None
    if not isinstance(payload, dict):
        raise Problem("key", "The upload is not a JSON object", 422)
    return payload


def command(settings, code):
    return f"curl -fsSL {settings.runner_url}/api/v2/google/setup.sh | bash -s -- {code}"


def _keep_ids(c):
    """The key ids the server still holds: the active key and any pending one. The setup script deletes the service
    account's other keys (scripts/google-setup.sh), so a key Tico was never given does not outlive the upload."""
    ids = [
        row[0]
        for row in c.execute(
            "SELECT key_id FROM google_workspaces WHERE status IN ('connected','failing','pending') ORDER BY created_at"
        )
    ]
    return list(dict.fromkeys(ids))


def _store_pending(c, fields, domain, generation, actor):
    """Make this key the pending one. A pending key it replaces is deleted; the active key keeps working until this
    one's check passes (`_settle` promotes it). Returns what the upload is answered with."""
    now = H.now()
    replaced = pending(c)
    if replaced:
        c.execute("DELETE FROM google_workspaces WHERE id=? AND status='pending'", (replaced["id"],))
    active_row = active(c)
    row_id = H.new_id()
    sealed = _cipher().seal(c, _context(row_id), json.dumps(fields, sort_keys=True))
    c.execute(
        "INSERT INTO google_workspaces(id,domain,project_id,client_email,client_id,key_id,key_sealed,revision,"
        "status,checked_at,connected_at,last_error,probe_mailbox,created_by,created_at,updated_at,replaces_id,"
        "generation,mint_failing_since,authorized_scopes) "
        "VALUES(?,?,?,?,?,?,?,1,'pending',NULL,NULL,NULL,NULL,?,?,?,?,?,NULL,?)",
        (
            row_id,
            domain,
            fields["project_id"],
            fields["client_email"],
            fields["client_id"],
            fields["private_key_id"],
            sealed,
            actor,
            now,
            now,
            active_row["id"] if active_row else None,
            generation,
            json.dumps(scope_urls()),
        ),
    )
    H.event(c, actor, "google.workspace.key", domain, {"generation": generation, "replaced_pending": bool(replaced)})
    return {
        "client_id": fields["client_id"],
        "delegation_url": delegation_url(fields["client_id"]),
        "keep_key_ids": _keep_ids(c),
    }


# ----------------------------------------------------------------------------- checks


def _mailboxes_on(c, domain):
    """The mailboxes on `domain` a check may ask Google about: each active one Tico knows (a team member's own or a
    shared inbox; one awaiting its person stays private), each message bot's, and each team member's own email, since
    the key watches every one of those once it works. A mailbox stopped in Tico is never asked about."""
    from . import channel_hooks

    roster = routines._roster(c)
    found = {str(box["address"]).lower() for box in channel_hooks.mail().person_mailboxes(c, roster)}
    found |= {
        str(box["address"]).lower()
        for box in c.execute(
            "SELECT address FROM mailboxes WHERE status='active' AND (kind='shared' OR person_id IS NOT NULL)"
        )
    }
    found |= {
        str(p.get("email") or "").strip().lower()
        for p in roster.get("people") or []
        if not p.get("hidden") and not p.get("directory_left")
    }
    found -= {str(r[0]).lower() for r in c.execute("SELECT address FROM mailboxes WHERE status='stopped'")}
    return sorted(box for box in found if "@" in box and _domain(box) == domain)


def _probe_mailbox(c, who, row, requested):
    """The mailbox a check asks Google about: the admin's pick (validated: a mailbox on the domain Tico knows), else
    the one the last check used, the admin's own when it is covered, else the first covered one."""
    covered = _mailboxes_on(c, row["domain"])
    if requested:
        box = _address(requested)
        if box not in covered:
            raise Problem("mailbox", "Pick a team mailbox on " + row["domain"], 422)
        return box
    if row.get("probe_mailbox") in covered:
        return row["probe_mailbox"]
    own = ""
    if who is not None:
        from .google_connect import mailbox_for, require_self

        try:
            own = str(mailbox_for(c, require_self(who))[0]).lower()
        except Problem:
            own = ""
    if own in covered:
        return own
    if covered:
        return covered[0]
    raise Problem("mailbox", "No mailbox on " + row["domain"] + " is connected yet", 422)


MESSAGES = {
    "unauthorized_client": "Google has not accepted the authorization yet. Check that it was granted for this "
    "key's client ID and the scopes, then check again. Google can take a few minutes.",
    "not_found": "Google has no such mailbox on this domain.",
    "other": "Google could not finish the check. Try again in a few minutes.",
}


def _probe(store, row, mailbox):
    """Gmail's profile and Calendar's calendar list, read only, with a token minted for `row`. (ok, kind, message,
    scopes): `scopes` is what Google accepted, so the row records what its key was authorized for. Each service asks
    for its write and read-only scope together, then, refused, for the write scope alone, as a key authorized before
    the read-only scopes is."""
    proven = []
    for service, url in PROBES:
        token = None
        for scopes in (WORKSPACE_SCOPES[service] + READ_ONLY_SCOPES[service], WORKSPACE_SCOPES[service]):
            with store.read() as c:
                try:
                    token = mint(c, mailbox, service, row=row, scopes=scopes)["access_token"]
                except Problem as refused:
                    kind = refused.extra.get("kind", "other")
                    if kind == "unauthorized_client" and len(scopes) > len(WORKSPACE_SCOPES[service]):
                        continue
                    return False, kind, MESSAGES.get(kind, MESSAGES["other"]), []
            proven += scopes
            break
        status, _ = google_call(url, token=token)
        if status != 200:
            kind = "not_found" if status == 404 else "other"
            return False, kind, MESSAGES[kind], []
    return True, None, "", sorted(proven + _probe_meet(store, row, mailbox))


def _probe_meet(store, row, mailbox):
    """Meet's scope, when the key was authorized for it: [MEET_SCOPE] or []. A token for it proves the authorization; a
    read of a space that cannot exist, answered as missing, proves the Meet API is on for the key's project. Nothing is
    made. A key without it passes its check as before, with Meet calls off."""
    with store.read() as c:
        try:
            token = mint(c, mailbox, "meet", row=row, scopes=MEET_SCOPES["meet"])["access_token"]
        except Problem:
            return []
    status, _ = google_call(MEET_PROBE, token=token)
    # 404 (or 400 for a name Google will not parse) comes only after the token and the API were accepted; 401 and 403
    # are a scope or API Google refused. 200 cannot happen for this name; a fake that answers it proves it too.
    return [MEET_SCOPE] if status in (200, 400, 404) else []


def _settle(c, row, mailbox, ok, kind, message, actor, scopes=None):
    """Record a check's result for the revision it started on. A result for a revision that has since changed (the key
    was replaced, promoted or removed) is dropped: returns False. A passing pending key becomes the active one, and the
    active key it replaces is deleted first (promotion). A passing check records the scopes it proved."""
    current = c.execute(
        "SELECT * FROM google_workspaces WHERE id=? AND revision=?", (row["id"], row["revision"])
    ).fetchone()
    if current is None:
        return False
    now = H.now()
    was_pending = current["status"] == "pending"
    proven = json.dumps(sorted(scopes)) if ok and scopes else current["authorized_scopes"]
    if ok and was_pending:
        c.execute("DELETE FROM google_workspaces WHERE status IN ('connected','failing') AND id<>?", (row["id"],))
        c.execute(
            "UPDATE google_workspaces SET status='connected',connected_at=?,checked_at=?,last_error=NULL,"
            "probe_mailbox=?,mint_failing_since=NULL,replaces_id=NULL,authorized_scopes=?,revision=revision+1,"
            "updated_at=? WHERE id=? AND revision=?",
            (now, now, mailbox, proven, now, row["id"], row["revision"]),
        )
        forget_tokens()
    elif ok:
        c.execute(
            "UPDATE google_workspaces SET status='connected',checked_at=?,last_error=NULL,probe_mailbox=?,"
            "mint_failing_since=NULL,authorized_scopes=?,revision=revision+1,updated_at=? "
            "WHERE id=? AND revision=?",
            (now, mailbox, proven, now, row["id"], row["revision"]),
        )
    elif was_pending:
        # A pending key that fails its check stays pending: the active key keeps working meanwhile.
        c.execute(
            "UPDATE google_workspaces SET last_error=?,checked_at=?,probe_mailbox=?,revision=revision+1,"
            "updated_at=? WHERE id=? AND revision=?",
            (message, now, mailbox, now, row["id"], row["revision"]),
        )
    elif kind in KEY_KINDS:
        c.execute(
            "UPDATE google_workspaces SET status='failing',last_error=?,checked_at=?,probe_mailbox=?,"
            "mint_failing_since=COALESCE(mint_failing_since,?),revision=revision+1,updated_at=? "
            "WHERE id=? AND revision=?",
            (message, now, mailbox, now, now, row["id"], row["revision"]),
        )
    else:
        # One mailbox missing (not_found), or a refusal that is not about the key, does not turn an active key failing:
        # the reason is recorded and the key keeps working (KEY_KINDS).
        c.execute(
            "UPDATE google_workspaces SET last_error=?,checked_at=?,probe_mailbox=?,revision=revision+1,"
            "updated_at=? WHERE id=? AND revision=?",
            (message, now, mailbox, now, row["id"], row["revision"]),
        )
    H.event(c, actor, "google.workspace.check", mailbox, {"ok": bool(ok), "kind": kind or ""})
    if ok:
        ensure_mailboxes(c)  # the key works: each team member's mailbox it covers is watched from now on
    if ok and was_pending:
        from . import connect_cards

        # The admin who connected it: the bot that showed them a Connect card checks it and confirms.
        connect_cards.connected(c, str(actor), "the " + str(current["domain"]) + " Workspace")
    return True


def run_check(store, row, mailbox, actor):
    """Probe `row` for `mailbox`, then settle the result under the revision it started on. Google is asked outside any
    write transaction. Returns (settled, ok, kind, message)."""
    ok, kind, message, scopes = _probe(store, row, mailbox)
    with store.transaction() as c:
        settled = _settle(c, row, mailbox, ok, kind, message, actor, scopes)
    return settled, ok, kind, message


def tick(store, now=None):
    """Checks a pending key, and a failing one, again every RECHECK_SECONDS for RECHECK_WINDOW after it started (the
    scheduler loop calls this). A key past its window waits for Check."""
    now = time.time() if now is None else now
    plan = []
    with store.read() as c:
        for row in [
            dict(found) for found in c.execute("SELECT * FROM google_workspaces WHERE status IN ('pending','failing')")
        ]:
            started = _epoch(
                row["mint_failing_since"] or row["created_at"] if row["status"] == "failing" else row["created_at"]
            )
            last = _epoch(row["checked_at"])
            if started is None or now - started > RECHECK_WINDOW or (last is not None and now - last < RECHECK_SECONDS):
                continue
            try:
                plan.append((row, _probe_mailbox(c, None, row, None)))
            except Problem:
                continue
    for row, mailbox in plan:
        run_check(store, row, mailbox, "system:google")


# ----------------------------------------------------------------------------- what a computer's token leaves behind


def record_mint(c, row, mailbox, service, runner, ok, kind=""):
    """The outcome of a token a computer asked for (`mint`), recorded in a write transaction for the revision it was
    minted with. A success clears a failure clock; a refusal about the key itself starts one, and FAILING_SECONDS of
    them turn a connected key failing. One audit row per (mailbox, service, computer) per hour."""
    box = _address(mailbox)
    now = H.now()
    current = c.execute(
        "SELECT * FROM google_workspaces WHERE id=? AND revision=?", (row["id"], row["revision"])
    ).fetchone()
    if current is not None and current["status"] in ACTIVE:
        if ok and (current["mint_failing_since"] is not None or current["status"] != "connected"):
            c.execute(
                "UPDATE google_workspaces SET status='connected',mint_failing_since=NULL,last_error=NULL,"
                "updated_at=? WHERE id=? AND revision=?",
                (now, row["id"], row["revision"]),
            )
        elif not ok and kind in KEY_KINDS:
            since = current["mint_failing_since"] or now
            failing = now >= H.shift(since, seconds=FAILING_SECONDS)
            c.execute(
                "UPDATE google_workspaces SET status=?,mint_failing_since=?,last_error=?,updated_at=? "
                "WHERE id=? AND revision=?",
                (
                    "failing" if failing else current["status"],
                    since,
                    MESSAGES.get(kind, MESSAGES["other"]),
                    now,
                    row["id"],
                    row["revision"],
                ),
            )
    actor = "runner:" + runner if runner else "system:google"
    stamp = time.time()
    with _LOCK:
        last = _AUDITED.get((box, service, runner or ""))
        if last is not None and stamp - last < AUDIT_SECONDS:
            return
        _AUDITED[(box, service, runner or "")] = stamp
    H.event(
        c,
        actor,
        "google.workspace.mint",
        box,
        {"service": service, "runner": runner or "", "ok": bool(ok), "kind": kind or ""},
    )


# ----------------------------------------------------------------------------- the routes


class DomainBody(M.Contract):
    domain: str = Field(default="", max_length=253)


class CheckBody(M.Contract):
    mailbox: str = Field(default="", max_length=320)


class PermissionsBody(M.Contract):
    organize_mail: bool
    send_mail: bool
    change_calendar: bool


class OAuthClientBody(M.Contract):
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: str = Field(min_length=1, max_length=300)


def _view(row):
    """A key row as Library > Apps > More > Email settings shows it: never the key, its sealed text or its key id."""
    if row is None:
        return None
    return {
        "status": row["status"],
        "domain": row["domain"],
        "project_id": row["project_id"],
        "client_id": row["client_id"],
        "scopes": scope_urls(),
        "delegation_url": delegation_url(row["client_id"]),
        "connected_at": row["connected_at"],
        "checked_at": row["checked_at"],
        "last_error": row["last_error"],
        "probe": {"mailbox": row["probe_mailbox"]} if row["probe_mailbox"] else None,
        "generation": row["generation"],
        "narrowable": narrowable(row),
    }


def _pair(c):
    """(workspace, pending): the active key, or the pending one when none is active; and the replacement waiting while
    an active key keeps working."""
    row, waiting = active(c), pending(c)
    if row is None:
        return _view(waiting), None
    return _view(row), _view(waiting)


def _oauth_view(c, settings):
    """The OAuth client's state without its secret, and without unsealing it: the server's environment wins."""
    from .google_connect import redirect_uri

    if settings.google_oauth_client_id and settings.google_oauth_client_secret:
        source, client_id = "env", settings.google_oauth_client_id
    else:
        found = c.execute("SELECT client_id FROM google_oauth_clients WHERE singleton=1").fetchone()
        source, client_id = ("settings", found[0]) if found else (None, None)
    return {
        "configured": source is not None,
        "source": source,
        "redirect_uri": redirect_uri(settings),
        "client_id": client_id,
    }


def _reachable(settings):
    from .config import LOOPBACK

    return (urllib.parse.urlsplit(settings.runner_url).hostname or "") not in LOOPBACK


IN_FLIGHT = ("signing_in", "finishing")


def _person_status(mailbox, grants, attempt, row):
    """One person's Google state for the team list, by the rule `authority` picks a credential with: any live personal
    grant for the mailbox first, whoever made it; then the Workspace key's domain; then the person's own Connect
    Google attempt for this mailbox, under way or failed. `grants` are the live grants for the mailbox."""
    if grants:
        statuses = {grant["status"] for grant in grants}
        return "connected" if "connected" in statuses else "failing" if "failed" in statuses else "pending"
    if row and _domain(mailbox) == row["domain"]:
        return "workspace"
    status = attempt["status"] if attempt and str(attempt["mailbox"] or "").lower() == mailbox else None
    if status in IN_FLIGHT:
        return "pending"
    return "failing" if status == "failed" else "none"


def team_statuses(c, after=""):
    """Every person on the roster with a mailbox (people, never bots; nobody hidden or gone from the directory), and
    whether their mailbox is connected. A fixed number of statements however long the roster is (the bots, their
    declarations and google_connects each read once), and nothing asked of Google. Sorted by name, PEOPLE_MAX a page:
    `after` is the last person id of the page before (its `next`), and `more` says another page follows."""
    from .views import roster

    people = roster(c)
    boxes = routines.message_bot_mailboxes(c, people)
    own = {}
    for box in boxes:  # routines.mailbox_of, indexed once: the first bot mailbox a person has
        own.setdefault(box["person_id"], box["address"])
    row = active(c)
    live, attempts = {}, {}
    for grant in c.execute("SELECT person_id,mailbox,status,grant_sealed FROM google_connects"):
        if grant["grant_sealed"]:
            live.setdefault(str(grant["mailbox"] or "").lower(), []).append(grant)
        attempts[grant["person_id"]] = grant
    out, order = [], {}
    for person in people.get("people") or []:
        order[person["id"]] = (str(person.get("name") or person["id"]).lower(), person["id"])
        if person.get("hidden") or person.get("directory_left"):
            continue
        mailbox = own.get(person["id"]) or str(person.get("email") or "").strip().lower()
        if not routines.MAILBOX.fullmatch(mailbox):
            continue
        if len(str(person["id"])) > CELL_MAX:
            # The id is the page cursor and is never cut, so a row with one this long stays off the list.
            logging.getLogger("tico.google").warning(
                "Team list: left out a person whose id is %d characters", len(str(person["id"]))
            )
            continue
        out.append(
            (
                order[person["id"]],
                {
                    "person_id": person["id"],
                    "name": str(person.get("name") or person["id"])[:CELL_MAX],
                    "mailbox": mailbox[:CELL_MAX],
                    "status": _person_status(mailbox, live.get(mailbox), attempts.get(person["id"]), row),
                },
            )
        )
    out.sort(key=lambda pair: pair[0])
    if after:
        # The cursor is a person id, placed by its name in the whole roster: one hidden or gone since keeps its place.
        if after not in order:
            raise Problem("after", "That person is no longer on the roster; load the list again", 422)
        out = [pair for pair in out if pair[0] > order[after]]
    # A page stops at PEOPLE_MAX rows or at PAGE_BYTES for the whole answer, whichever comes first, and `next` is its
    # last row. A row that could never fit a page alone is left out, so every page holds at least one row.
    page, size, more, budget = [], 0, False, PAGE_BYTES - ENVELOPE
    for _, person in out:
        cost = len(json.dumps(person, ensure_ascii=False).encode()) + 1
        if cost > budget:
            logging.getLogger("tico.google").warning("Team list: left out a row of %d bytes", cost)
            continue
        if len(page) == PEOPLE_MAX or size + cost > budget:
            more = True
            break
        page.append(person)
        size += cost
    return {"people": page, "more": more, "next": page[-1]["person_id"] if more else None}


def wire(app: FastAPI) -> None:
    """Library > Apps > More > Email settings' Workspace routes. Installed after credentials.wire, so the vault is there to seal with.
    None of them goes through `mutate`: each one checks its own rights (an admin, or a setup code)."""
    use_vault(app.state.vault)


def _upload(store, settings, raw, code, who):
    """The key upload, from a setup command (`code`) or an admin session (`who`). Synchronous: runs in a thread."""
    if code is None:
        with store.transaction() as c:
            require_admin(c, who, settings.credential_admins)
            payload = _parse_upload(raw)
            domain = clean_domain(payload.get("domain"))
            fields = validate_key(payload.get("key"))
            return _store_pending(c, fields, domain, _issue(c), who.actor)
    now = time.time()
    _check_locked(now)
    with store.transaction() as c:
        row = _code_row(c, code)
        stamp = H.now()
        # The code is read before the body is looked at, so a bad body cannot dodge the bad-code count.
        if row is None or row["used_at"] is not None or row["expires_at"] <= stamp:
            _bad_code(now)
            raise Problem(
                "setup_code",
                "That setup code is not valid. Run the setup command again from Library > Apps > More > Email settings.",
                401,
            )
        payload = _parse_upload(raw)
        fields = validate_key(payload.get("key"))
        if not _admin_of(c, row["created_by"], settings.credential_admins):
            raise Problem(
                "forbidden", "The person who made this setup command is no longer a credential administrator", 403
            )
        if row["generation"] < _newest(c):
            raise Problem(
                "superseded",
                "A newer setup command was made. Run the newest one from Library > Apps > More > Email settings.",
                409,
            )
        if not _consume_code(c, row["code_hash"], stamp):
            _bad_code(now)
            raise Problem("setup_code", "That setup code was just used. Run the setup command again.", 401)
        return _store_pending(c, fields, row["domain"], row["generation"], row["created_by"])


router = api_routing.router()


@router.get(GOOGLE_PATH)
def workspace_status(request: Request, deps: Injected):
    """Library > Apps > More > Email settings for whoever is signed in: the Workspace key, a replacement waiting, the OAuth client, and
    whether this person's own mailbox is covered by the key (`me` is null for anyone who is not a person here)."""
    store = deps.store
    settings = store.settings
    from .google_connect import mailbox_for, require_self

    who = request.state.identity
    with store.read() as c:
        workspace, waiting = _pair(c)
        try:
            mailbox = str(mailbox_for(c, require_self(who))[0]).lower()
            me = {"mailbox": mailbox, "covered_by_workspace": covers(c, mailbox)}
        except Problem:
            me = None
        return {
            "can_admin": administrator(c, who, settings.credential_admins),
            "workspace": workspace,
            "pending": waiting,
            "oauth": _oauth_view(c, settings),
            "me": me,
            "permissions": permissions(c),
            # `newest` lets the page drop a setup command another admin's newer one superseded.
            "setup": {"base": settings.runner_url, "reachable": _reachable(settings), "newest": _newest(c)},
        }


@router.put(PERMISSIONS_PATH)
def set_permissions(request: Request, body: PermissionsBody, deps: Injected):
    """What Tico may do in Google, for the whole company: an admin acting as themselves (Send mail lets bots
    write to outside parties, so no bot, Agent Ops or the Assistant sets it, as with a bot's own Mail sending)."""
    store = deps.store
    settings = store.settings
    from . import channel_hooks

    who = request.state.identity
    channel_hooks.mail().require_person(who)
    chosen = {name: bool(getattr(body, name)) for name in PERMISSIONS}
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        require_admin(c, who, settings.credential_admins)
        c.execute(
            "INSERT INTO registry_metadata(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PERMISSIONS_KEY, json.dumps(chosen)),
        )
        H.event(c, who.actor, "google.permissions.set", "", chosen)
    with store.read() as c:
        return {"permissions": permissions(c)}


def reads_team(c, who, admins):
    """Whether `who` reads the team's Google connections: an admin, and the built-ins that look after them, Agent Ops
    and the Tools page's owner, on their own or acting for a person. Each row is a name, a mailbox and its status:
    never mail, never a token."""
    from . import tools_delegation

    if administrator(c, who, admins) or who.via in tools_delegation.DELEGATE_VIAS:
        return True
    return who.role == "bot" and (
        who.actor == H.bot_actor(H.FLEET_MAINTAINER) or tools_delegation.is_tools_owner(c, who.actor)
    )


@router.get(PEOPLE_PATH)
def team_google(request: Request, deps: Injected, after: str = ""):
    """Library > Apps > More > Email settings' team list, for an admin, Agent Ops and the Tools Owner (`reads_team`): each person
    with a mailbox, and whether it is connected (`connected`, `none`, `pending`, `failing`, or `workspace` when the
    Workspace key covers it). A page at a time: `after` is the `next` of the page before."""
    store = deps.store
    settings = store.settings
    who = request.state.identity
    with store.read() as c:
        if not reads_team(c, who, settings.credential_admins):
            raise Problem("forbidden", "Only an admin sees the team's Google connections", 403)
        return team_statuses(c, after.strip())


@router.post(CODE_PATH)
def make_setup_code(request: Request, body: DomainBody, deps: Injected):
    """A setup command for one Workspace domain: its code lasts thirty minutes and works once."""
    store = deps.store
    settings = store.settings
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        require_admin(c, who, settings.credential_admins)
        domain = clean_domain(body.domain)
        code = secrets.token_urlsafe(32)
        now = H.now()
        expires = H.shift(now, seconds=CODE_SECONDS)
        generation = _issue(c)
        c.execute(
            "INSERT INTO google_setup_codes(code_hash,domain,created_by,created_at,expires_at,used_at,generation) "
            "VALUES(?,?,?,?,?,NULL,?)",
            (code_hash(code), domain, who.actor, now, expires, generation),
        )
        H.event(c, who.actor, "google.workspace.setup_code", domain, {"generation": generation})
    return {"code": code, "command": command(settings, code), "expires_at": expires, "generation": generation}


@router.get(SETUP_PATH, include_in_schema=False)
def setup_script(deps: Injected):
    """scripts/google-setup.sh with this server's address and the install's label filled in. Public: it carries
    nothing secret, and the code is typed in the command, not in the script."""
    store = deps.store
    settings = store.settings
    try:
        text = SCRIPT.read_text()
    except OSError:
        raise Problem("not_built", "The setup script is not built on this server yet", 503) from None
    from . import census

    with store.read() as c:
        install_id = census.install_id_if_set(c)
    if not install_id:  # only the first request of an install writes (census makes the id)
        with store.transaction() as c:
            install_id = census.install_id_in(c)
    label = hashlib.sha256(install_id.encode()).hexdigest()[:12]
    text = text.replace("__TICO_BASE__", settings.runner_url).replace("__TICO_INSTALL__", label)
    return Response(content=text, media_type="text/x-shellscript")


@router.post(KEY_PATH)
async def upload_key(request: Request, deps: Injected):
    """The Workspace's service-account key: from a setup command (`Authorization: Setup <code>`), or an admin's
    session with a `domain`. The key is validated, sealed, and kept pending until its check passes."""
    store = deps.store
    settings = store.settings
    raw = await request.body()
    code = setup_code(request)
    who = getattr(request.state, "identity", None)
    return await asyncio.to_thread(_upload, store, settings, raw, code, who)


@router.post(KEEP_PATH, include_in_schema=False)
def keep_key(request: Request, deps: Injected):
    """After an upload, the setup script asks which key ids to keep. Only for the code that made the upload, within
    USED_CODE_SECONDS of it. `latest` is false once a newer setup command exists: the script then deletes nothing."""
    store = deps.store
    settings = store.settings
    code = setup_code(request)
    now = time.time()
    _check_locked(now)
    with store.read() as c:
        row = _code_row(c, code)
        if row is None:
            _bad_code(now)
            raise Problem(
                "setup_code",
                "That setup code is not valid. Run the setup command again from Library > Apps > More > Email settings.",
                401,
            )
        used = _epoch(row["used_at"]) if row["used_at"] else None
        if used is None or now - used > USED_CODE_SECONDS:
            raise Problem(
                "forbidden", "This setup command has no upload to keep keys for, or its window has passed", 403
            )
        # The same test as the upload: a removed admin's code gets no key ids.
        if not _admin_of(c, row["created_by"], settings.credential_admins):
            raise Problem(
                "forbidden", "The person who made this setup command is no longer a credential administrator", 403
            )
        return {"latest": row["generation"] >= _newest(c), "keep_key_ids": _keep_ids(c)}


@router.post(CHECK_PATH)
def check_key(request: Request, deps: Injected, body: CheckBody | None = None):
    """Asks Google whether the pending key (or the active one) works for one team mailbox: Gmail's profile
    and Calendar's list, read only. A passing pending key becomes the active one."""
    store = deps.store
    settings = store.settings
    who = request.state.identity
    requested = body.mailbox if body and body.mailbox else None
    with store.read() as c:
        require_admin(c, who, settings.credential_admins)
        row = pending(c) or active(c)
        if row is None:
            raise Problem("not_connected", "No Google Workspace key is set up yet", 409)
        mailbox = _probe_mailbox(c, who, row, requested)
    settled, ok, kind, message = run_check(store, row, mailbox, who.actor)
    if not settled:
        raise Problem("changed", "The Workspace key changed while it was checked. Check again.", 409)
    with store.read() as c:
        workspace, _ = _pair(c)
    return {
        "ok": bool(ok),
        "mailbox": mailbox,
        "error_kind": kind or None,
        "message": message or "Google accepts this key for this mailbox.",
        "workspace": workspace,
    }


@router.delete(WORKSPACE_PATH)
def disconnect_workspace(request: Request, deps: Injected):
    """Removes the Workspace key, active and pending. Personal grants (Connect Google) are not touched."""
    store = deps.store
    settings = store.settings
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        require_admin(c, who, settings.credential_admins)
        removed = c.execute("DELETE FROM google_workspaces").rowcount
        H.event(c, who.actor, "google.workspace.disconnect", "", {"rows": removed})
    forget_tokens()
    return {"ok": True}


@router.put(OAUTH_PATH)
def set_oauth_client(request: Request, body: OAuthClientBody, deps: Injected):
    """The OAuth client for Connect Google, when the server's environment has none. A replaced client marks the
    grants made with another client as needing a new sign-in (`reconnect`); rows with no recorded client are left."""
    store = deps.store
    settings = store.settings
    who = request.state.identity
    if settings.google_oauth_client_id and settings.google_oauth_client_secret:
        raise Problem("env_client", "This server's environment sets the Google app, so it cannot be changed here", 409)
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        require_admin(c, who, settings.credential_admins)
        sealed = _cipher().seal(c, OAUTH_CONTEXT, body.client_secret)
        now = H.now()
        c.execute(
            "INSERT INTO google_oauth_clients(singleton,client_id,secret_sealed,revision,updated_by,updated_at) "
            "VALUES(1,?,?,1,?,?) ON CONFLICT(singleton) DO UPDATE SET client_id=excluded.client_id,"
            "secret_sealed=excluded.secret_sealed,revision=google_oauth_clients.revision+1,"
            "updated_by=excluded.updated_by,updated_at=excluded.updated_at",
            (body.client_id, sealed, who.actor, now),
        )
        marked = c.execute(
            "UPDATE google_connects SET status='failed',kind='reconnect',message=NULL,hint=NULL,"
            "updated_at=? WHERE status IN ('connected','failed') AND grant_sealed IS NOT NULL AND "
            "client_id IS NOT NULL AND client_id<>?",
            (now, body.client_id),
        ).rowcount
        H.event(c, who.actor, "google.oauth_client.set", body.client_id, {"reconnect": marked})
    from . import google_mcp

    google_mcp.clear_cache()
    with store.read() as c:
        return {"oauth": _oauth_view(c, settings)}


@router.delete(OAUTH_PATH)
def remove_oauth_client(request: Request, deps: Injected):
    store = deps.store
    settings = store.settings
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        require_admin(c, who, settings.credential_admins)
        c.execute("DELETE FROM google_oauth_clients WHERE singleton=1")
        H.event(c, who.actor, "google.oauth_client.remove", "", {})
    from . import google_mcp

    google_mcp.clear_cache()
    with store.read() as c:
        return {"oauth": _oauth_view(c, settings)}
