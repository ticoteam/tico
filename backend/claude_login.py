# pyright: strict
"""A Claude plan signed in with a full login: kind `claude_login` (backend/model_subscriptions.py).

The login is made by `claude auth login --claudeai`, the sign-in command Orca and t3code rely on too; t3code has no
Claude sign-in flow of its own.

Connect runs `claude auth login --claudeai` on a Linux computer through the sign-in relay, in a home of its own, and the
computer sends back the login (`claudeAiOauth` from `.credentials.json`) with the account it is (`oauthAccount` from
`.claude.json`). There is one plan per account (`account`: lower(email)|organization uuid): a
second Connect of the same account is a Reconnect of the first, and a Reconnect of a setup-token plan (`claude_token`)
turns that same plan into a full login, keeping its owner, its computers and its history (its old readings go).

A turn gets only the short-lived access token, in a `.credentials.json` of its own with no refresh token
(runner-rs/src/model_subscriptions.rs, `CLAUDE_CONFIG_DIR`), never `CLAUDE_CODE_OAUTH_TOKEN`: Claude Code reads the file
before each call, so a rewritten file keeps a running turn signed in when the token rotates.

Refresh: the access token lives eight hours, and a refresh rotates both tokens and revokes the old access token at once;
a refresh token works once. So one computer at a time refreshes a plan (a lease, `claude_logins`), from the revision the
server holds: it refreshes a copy (`claude auth status --json` on a file whose expiry is in the past), rewrites its own
running turns' files, keeps the new login on disk until the server acknowledges it (`refresh_result`, idempotent per
lease), and every other computer with turns on the plan gets the new access token on its next poll (told at once) and
rewrites theirs. A lease that ran out without an answer is uncertain: the login may have rotated there, so only that
computer may take it again until the old access token has expired. A refresh starts when less than an hour is left.

A turn refused ("OAuth token revoked") while the plan moved on, or while a refresh is under way, was caught between a
rotation and its file's rewrite: it is not a failure and never asks for a Reconnect; it goes back in the queue and
continues its session on the new token (`gap`, execution.complete). While the refresh is still under way its job waits
(`claude_login_parks`, execution.queued_jobs_sql) until the plan's revision moves past the one it held or the lease
ends, five minutes at most, so a claim does not hand it the revoked token again; a second refusal of the same job is
an ordinary failure.

A refresh's result counts only from the computer its lease was issued to (`claude_login_leases`), late or repeated.

Usage: computers read `GET /api/oauth/usage` with the access token (never the server: calls to Anthropic run from
computers), every 15 minutes with jitter for a plan on a computer, at most every 5 minutes, backing off from 30 s to
15 minutes on failure and honouring Retry-After (24 hours at most). A refused or failed read never asks for a Reconnect.
The week, the 5-hour window and each model's week are kept as the plan's reading (subscription_refresh.plan_key), which
the Subscriptions row and a person's plan order read; a plan at 95% or more of a window comes after the others in that
order until it is back under 90% or that window has reset (`near`). Only a live refusal holds a plan (login_holds),
and a plan near a limit is still used when every plan of the set is.

The login itself lasts about 29 days from the sign-in and a refresh does not extend it: Settings shows "Reconnect by"
a few days before (`login_expires_at`).
"""

import json
import random
import sqlite3
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from fastapi import Request
from pydantic import AfterValidator, Field, SecretStr

from clients import harness_manifests as _manifests

from . import api_routing
from . import hubdb as _hubdb
from . import models as M, plan_exits
from .deps import Injected
from .store import Problem

if TYPE_CHECKING:
    from .credentials import Vault

Row = dict[str, Any]
H: Any = _hubdb  # untyped helpers: their rows are `Row`
manifests: Any = _manifests


def _MS() -> Any:
    from . import model_subscriptions

    return model_subscriptions


def _SR() -> Any:
    from . import subscription_refresh

    return subscription_refresh


def _login() -> Any:
    from . import model_login

    return model_login


def _repos() -> Any:
    from . import repositories

    return repositories


KIND = "claude_login"
CAPABILITY = "claude_login_v1"
REFRESH_BEFORE = timedelta(minutes=60)  # a refresh starts when less than this is left of the access token
LEASE_SECONDS = 120
GAP_SECONDS = 90  # a refusal this soon after a refresh was the rotation's
USAGE_EVERY = 15 * 60
USAGE_JITTER = 60
USAGE_GAP = 5 * 60
BACKOFF = (30, 15 * 60)
RETRY_AFTER_CAP = 24 * 60 * 60
USAGE_LIFETIME = 120
NEAR, CLEAR = 95.0, 90.0
RECONNECT_WARN = timedelta(days=5)
MAX_LIVE = 50
PARK_SECONDS = 5 * 60  # the longest a refused turn waits for its plan's refresh
KEEP_SECONDS = 30 * 24 * 60 * 60  # how long an issued lease and a park are remembered
RECENT_SECONDS = 7 * 24 * 60 * 60  # a computer a plan ran on this recently must take a full login before it becomes one


# ------------------------------------------------------------------------------------------------ values
def _ms(value: object) -> str | None:
    """Milliseconds since the epoch as this database writes a time, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        at = datetime.fromtimestamp(value / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _obj(value: object) -> Row | None:
    return cast(Row, value) if isinstance(value, dict) else None


def parse(text: str) -> Row:
    """A full Claude login as Connect sends it, `{"claudeAiOauth": {...}, "oauthAccount": {...}}`, or a Problem."""
    try:
        value = _obj(json.loads(text))
    except ValueError:
        value = None
    oauth = _obj(value.get("claudeAiOauth")) if value else None
    account = _obj(value.get("oauthAccount")) if value else None
    if not (
        oauth is not None
        and all(isinstance(oauth.get(k), str) and oauth[k] for k in ("accessToken", "refreshToken"))
        and _ms(oauth.get("expiresAt"))
        and account is not None
        and isinstance(account.get("emailAddress"), str)
        and "@" in account["emailAddress"]
        and len(account["emailAddress"]) <= 200
    ):
        raise Problem("secret", "Connect a Claude plan from the page, or paste a setup-token instead", 422)
    return {"claudeAiOauth": oauth, "oauthAccount": account}


def checked(text: str) -> tuple[str, str]:
    """(value to seal, preview: the account's email)."""
    value = parse(text.strip())
    return json.dumps(value, separators=(",", ":")), value["oauthAccount"]["emailAddress"].strip()


def facts(value: Any) -> Row:
    """What is kept of a login beside its plan (`claude_logins`): its account, and when its access token and login end."""
    if isinstance(value, str):
        value = json.loads(value)
    oauth, account = value["claudeAiOauth"], value["oauthAccount"]
    email = account["emailAddress"].strip()
    return {
        "email": email,
        "account": f"{email.lower()}|{account.get('organizationUuid') or ''}",
        "access_expires_at": _ms(oauth.get("expiresAt")),
        "login_expires_at": _ms(oauth.get("refreshTokenExpiresAt")),
    }


def turn_file(text: str) -> str:
    """A turn's `.credentials.json`: the login without its refresh token, so no turn can rotate it."""
    oauth = json.loads(text)["claudeAiOauth"]
    return json.dumps({"claudeAiOauth": {k: v for k, v in oauth.items() if k != "refreshToken"}}, separators=(",", ":"))


def stamp(c: Any, sid: str, value: Any, refreshed: bool = False) -> None:
    """Keep the login's account and times beside the plan (`claude_logins`; model_subscriptions.SUBS reads them)."""
    known = facts(value)
    now = H.now()
    c.execute(
        "INSERT INTO claude_logins(subscription_id,updated_at) VALUES(?,?) ON CONFLICT(subscription_id) DO NOTHING",
        (sid, now),
    )
    c.execute(
        "UPDATE claude_logins SET account=?,access_expires_at=?,login_expires_at=coalesce(?,login_expires_at),"
        "refreshed_at=CASE WHEN ? THEN ? ELSE refreshed_at END,updated_at=? WHERE subscription_id=?",
        (known["account"], known["access_expires_at"], known["login_expires_at"], refreshed, now, now, sid),
    )


def same_account(c: Any, account: str, sid: str | None = None) -> Row | None:
    """The plan already connected as `account` (another than `sid`): its id, name and owner, or None."""
    return H._one(
        c,
        "SELECT s.id,s.name,s.owner_id FROM claude_logins l JOIN model_subscriptions s ON s.id=l.subscription_id "
        "WHERE l.account=? AND s.id<>?",
        (account, sid or ""),
    )


def reconnect_by(sub: Any) -> str | None:
    """When to reconnect a full login, shown a few days before its login runs out; None otherwise."""
    ends = H.parse_ts(sub.get("login_expires_at")) if sub.get("kind") == KIND else None
    if ends and ends - RECONNECT_WARN <= datetime.now(timezone.utc):
        return sub["login_expires_at"]
    return None


def expired(sub: Any, *, codex: bool = False) -> bool:
    """A full login whose access token has run out (its refresh has failed for an hour): passed over until refreshed."""
    if sub.get("kind") not in ((KIND, plan_exits.CODEX_KIND) if codex else (KIND,)) or not sub.get("access_expires_at"):
        return False
    return sub["access_expires_at"] <= H.shift(H.now(), seconds=60)


# ------------------------------------------------------------------------------------------------ computers
def _caps(runner: Any) -> list[str]:
    return H._json(runner["capabilities"], []) or []


def takes_turns(runner: Any) -> bool:
    """A runner that puts a full login's access token in a turn's own file."""
    return bool(runner) and CAPABILITY in _caps(runner)


def platform_can_refresh(runner: Any) -> bool:
    """A copy can be refreshed beside the login turns use when Claude keeps it in a file."""
    keychain = manifests.caps("claude").get("switch_unavailable_on", [])
    return runner["platform"] not in keychain


def can_refresh(runner: Any) -> bool:
    return takes_turns(runner) and platform_can_refresh(runner)


def can_sign_in(runner: Any) -> bool:
    """A computer that can run a full login's Connect or refresh now."""
    return can_refresh(runner) and _online(runner)


def can_refresh_codex(runner: Any) -> bool:
    """A computer that can refresh a ChatGPT plan now (runner-rs claude_login.rs `codex_refresh`)."""
    return bool(runner) and plan_exits.CODEX_CAPABILITY in _caps(runner) and _online(runner)


def _computers(c: Any, sub: Any, route: plan_exits.Route | None) -> list[tuple[Any, bool]]:
    """The computers of a plan, each `(runner row, live)`: those with a turn on it now first, then those given it (on
    its own or in its owner's plans), each by id. A computer using the plan through an exit cannot receive its login
    for refresh or usage."""
    if not sub or (route and route.runner_id is None):
        return []
    live: set[str] = set()
    routed: set[str] = set()
    for rid, model_exit in c.execute(
        "SELECT DISTINCT a.runner_id,s.delivery='model_exit' FROM attempt_subscriptions s "
        "JOIN attempts a ON a.id=s.attempt_id WHERE s.subscription_id=? AND s.delivery<>'' "
        "AND a.state IN ('leased','running') AND a.stop_requested_at IS NULL",
        (sub["id"],),
    ):
        (routed if model_exit else live).add(rid)
    from .agent_subscriptions import provider_runners

    ids = [route.runner_id] if route else sorted(provider_runners(c, sub) - routed)
    if not ids:
        return []
    rows = c.execute(
        f"SELECT id,platform,capabilities,last_seen_at FROM runners_with_state WHERE revoked_at IS NULL "
        f"AND id IN ({','.join('?' * len(ids))})",
        ids,
    ).fetchall()
    return sorted(((r, r["id"] in live) for r in rows), key=lambda x: (not x[1], x[0]["id"]))


def can_convert(c: Any, sid: str) -> None:
    """A setup-token plan becomes a full login only when every computer that runs it can take one: those given it, those
    with a turn on it, and those it ran on in the last week. An older runner would drop the plan (its turns would sign in
    as the computer instead), so the change is refused, naming them, until they are updated."""
    sub = _MS().row(c, sid)
    selected = plan_exits.selected(c, sub)
    if selected and selected["id"] and not platform_can_refresh(selected):
        raise Problem("exit_platform", "The plan's exit platform cannot refresh a full Claude login", 409)
    ids = {r["id"] for r, _ in _computers(c, sub, None)}
    ids |= {
        r[0]
        for r in c.execute(
            "SELECT DISTINCT a.runner_id FROM attempt_subscriptions s JOIN attempts a ON a.id=s.attempt_id "
            "WHERE s.subscription_id=? AND a.created_at>?",
            (sid, H.shift(H.now(), seconds=-RECENT_SECONDS)),
        )
    }
    ids.discard(None)
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    behind = [
        r["label"] or r["id"]
        for r in c.execute(
            f"SELECT id,label,capabilities FROM runners_with_state WHERE revoked_at IS NULL AND id IN ({marks}) "
            "ORDER BY lower(label),id",
            sorted(ids),
        )
        if not takes_turns(r)
    ]
    if behind:
        raise Problem("update_computers", f"Update {', '.join(behind)} first: they cannot run a full Claude login", 409)


def _chosen(computers: list[tuple[Any, bool]], ok: Callable[[Any], bool], turn: int) -> str | None:
    """The computer whose turn it is among those `ok` admits: they take it in rotation by `turn` (failures so far), so
    one that keeps failing does not hold a plan forever."""
    ready = [r for r, _ in computers if ok(r)]
    return ready[turn % len(ready)]["id"] if ready else None


def _tell(c: Any, runner_ids: Iterable[str]) -> None:
    """Each computer polls its full logins at once (runner-rs claude_login.rs, channel `subscription_refresh`)."""
    for rid in sorted(set(runner_ids)):
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('runner','subscription_refresh',?,?)",
            (rid, H.now()),
        )


def read_soon(c: Any, sid: str) -> None:
    """A new login's usage is read now, not on a computer's next 5-minute poll: each computer that can read it is told
    (a plan never read is due at once, `_wanted`)."""
    sub = _MS().row(c, sid)
    route = plan_exits.routed(c, sub)
    codex = sub and sub["kind"] == plan_exits.CODEX_KIND
    if codex and not route:
        return
    _tell(
        c,
        [
            r["id"]
            for r, _ in _computers(c, sub, route)
            if (plan_exits.CODEX_CAPABILITY in _caps(r) if codex else takes_turns(r)) and _online(r)
        ],
    )


def pushed(c: Any, sid: str) -> None:
    """A plan's login changed (a refresh, or a Reconnect of the same account): every computer with a turn on it is told,
    and rewrites its turns' files on its poll; a turn waiting for it goes."""
    _tell(
        c,
        [
            rid
            for (rid,) in c.execute(
                "SELECT DISTINCT a.runner_id FROM attempt_subscriptions s JOIN attempts a ON a.id=s.attempt_id "
                "WHERE s.subscription_id=? AND s.delivery NOT IN ('','model_exit') "
                "AND a.state IN ('leased','running') AND a.stop_requested_at IS NULL",
                (sid,),
            )
        ],
    )
    unpark(c, sid)


def unpark(c: Any, sid: str) -> None:
    """The turns waiting on this plan's refresh (`gap`) go now: their computers claim them at once."""
    now = H.now()
    c.execute(
        "INSERT INTO changes(topic,kind,subject_id,bot,created_at) SELECT DISTINCT 'runner','work',a.runner_id,"
        "a.bot_id,? FROM claude_login_parks p JOIN attempts a ON a.id=p.attempt_id WHERE p.subscription_id=? "
        "AND p.until>?",
        (now, sid, now),
    )
    c.execute("UPDATE claude_login_parks SET until=? WHERE subscription_id=? AND until>?", (now, sid, now))


# ------------------------------------------------------------------------------------------------ refresh
def _lease(c: Any, sid: str) -> Row:
    return (
        H._one(
            c,
            "SELECT l.*,e.exit_generation FROM claude_logins l "
            "LEFT JOIN plan_exit_bindings e ON e.kind='lease' AND e.ref_id=l.lease_id WHERE l.subscription_id=?",
            (sid,),
        )
        or {}
    )


def refresh_pending(c: Any, sid: str) -> bool:
    return bool(_lease(c, sid).get("lease_id"))


def _put_lease(c: Any, sid: str, **fields: Any) -> None:
    now = H.now()
    c.execute(
        "INSERT INTO claude_logins(subscription_id,updated_at) VALUES(?,?) ON CONFLICT(subscription_id) DO NOTHING",
        (sid, now),
    )
    sets = ",".join(f"{k}=?" for k in fields)
    c.execute(
        f"UPDATE claude_logins SET {sets},updated_at=? WHERE subscription_id=?",
        (*fields.values(), now, sid),
    )


def stamp_codex(c: Any, sid: str, value: str, now: str | None = None) -> None:
    _put_lease(c, sid, access_expires_at=_MS().codex_access_expires(value), refreshed_at=now)


def _backoff(failures: int) -> int:
    return min(BACKOFF[0] * 2 ** max(failures - 1, 0), BACKOFF[1])


def forget(c: Any, sid: str) -> None:
    """A plan reconnected: its lease goes, and so does any wait on it; its account and times stay. The leases it
    issued are remembered, so a late result is still known for whose it is."""
    c.execute(
        "UPDATE claude_logins SET lease_id='',lease_runner='',lease_revision=0,lease_until=NULL,failures=0,"
        "retry_at=NULL,done_lease='',done_revision=0,updated_at=? WHERE subscription_id=?",
        (H.now(), sid),
    )
    unpark(c, sid)


def drop(c: Any, sid: str) -> None:
    """A plan removed, or given a new value (another account, or no longer a full login): its row goes with its lease,
    and any wait on it ends."""
    c.execute("DELETE FROM claude_logins WHERE subscription_id=?", (sid,))
    unpark(c, sid)


class _Write(Exception):
    """A poll read on a snapshot (`write=False`) came to something it would write: it is asked again whole under the
    write lock, which decides it as it always has. `key`: only the vault's key is wanted (`_value`)."""

    def __init__(self, key: bool = False) -> None:
        super().__init__()
        self.key = key


def _value(c: Any, vault: Any, sub: Any, write: bool) -> str | None:
    """The plan's value. A read-only poll opens it only with the vault's key already in memory: the key's first use
    may save it (credentials.CredentialCipher.key), so the route loads it first (`prepare`) and reads again."""
    if not write and getattr(vault.cipher, "cached", None) is None:
        raise _Write(key=True)
    return _MS().value_of(c, vault.cipher, sub)


def _upkeep_kinds(claude: bool, codex: bool) -> tuple[str, str]:
    return (KIND if claude else "", plan_exits.CODEX_KIND if codex else "")


def _refreshes(c: Any, vault: Any, runner_id: str, write: bool, exits: Row, kinds: tuple[str, str]) -> list[Row]:
    """The refreshes this computer is to make now, each with the plan's login: a lease it holds, or one it takes."""
    now = H.now()
    due = H.shift(now, seconds=REFRESH_BEFORE.total_seconds())
    out: list[Row] = []
    for sub in H._rows(
        c.execute(
            f"SELECT * FROM {_MS().SUBS} WHERE kind IN (?,?) AND status<>'needs_reconnect' "
            "AND (access_expires_at IS NULL OR access_expires_at<=?)",
            (*kinds, due),
        )
    ):
        route = plan_exits.routed(c, sub, exits)
        codex = sub["kind"] == plan_exits.CODEX_KIND
        if route and route.runner_id != runner_id:
            continue
        lease: Row = _lease(c, sub["id"])
        if codex and not sub["access_expires_at"]:
            value = _value(c, vault, sub, write)
            if not value:
                continue
            expiry = _MS().codex_access_expires(value)
            if expiry:
                if not write:
                    raise _Write
                _put_lease(c, sub["id"], access_expires_at=expiry)
                if expiry > due:
                    continue
        quiet = ""
        computers = _computers(c, sub, route)
        if lease.get("lease_id"):
            destination = lease["lease_runner"]
            if destination and (
                not plan_exits.matches(route, destination, lease["exit_generation"])
                or not any(r["id"] == destination for r, _ in computers)
            ):
                if not write:
                    raise _Write
                # Keep the uncertainty window and the issued receipt in case the runner already rotated the token.
                _put_lease(c, sub["id"], lease_runner="")
                lease = {**lease, "lease_runner": ""}
            mine = lease["lease_runner"] == runner_id
            if (lease["lease_until"] or "") > now:
                if not mine:
                    continue
            elif mine:
                # Uncertain, and back: it may hold the rotated login, so it goes on with the same lease.
                if not write:
                    raise _Write
                _put_lease(c, sub["id"], lease_until=H.shift(now, seconds=LEASE_SECONDS))
            elif (sub["access_expires_at"] or "") > now:
                continue  # uncertain: no other computer refreshes while the old token may still be the one in use
            else:
                # The old token is gone either way: another computer tries, the quiet one only when none other can.
                quiet = lease["lease_runner"]
                lease = {**lease, "lease_id": ""}
        if not lease.get("lease_id"):
            # No turn holds a ChatGPT plan's refresh token (model_subscriptions._lease_value), so the one computer
            # leased here is the only one that can rotate it: its exit, or one of the computers that run it in turn.
            if (lease.get("retry_at") or "") > now:
                continue
            able = can_refresh_codex if codex else can_sign_in
            if not (codex and route):
                others = [x for x in computers if x[0]["id"] != quiet and able(x[0])]
                if _chosen(others or computers, able, lease.get("failures") or 0) != runner_id:
                    continue
            if not write:
                raise _Write
            lease = {"lease_id": H.new_id(), "lease_revision": sub["revision"]}
            c.execute(
                "INSERT INTO claude_login_leases(id,subscription_id,runner_id,revision,issued_at) VALUES(?,?,?,?,?)",
                (lease["lease_id"], sub["id"], runner_id, sub["revision"], now),
            )
            if route:
                c.execute(
                    "INSERT INTO plan_exit_bindings(kind,ref_id,exit_generation) VALUES('lease',?,?)",
                    (lease["lease_id"], route.generation),
                )
            cutoff = H.shift(now, seconds=-KEEP_SECONDS)
            c.execute(
                "DELETE FROM plan_exit_bindings WHERE kind='lease' AND ref_id IN "
                "(SELECT id FROM claude_login_leases WHERE issued_at<?)",
                (cutoff,),
            )
            c.execute("DELETE FROM claude_login_leases WHERE issued_at<?", (cutoff,))
            _put_lease(
                c,
                sub["id"],
                lease_id=lease["lease_id"],
                lease_runner=runner_id,
                lease_revision=sub["revision"],
                lease_until=H.shift(now, seconds=LEASE_SECONDS),
            )
            H.event(c, "runner:" + runner_id, "subscription.refresh_leased", sub["id"], {"revision": sub["revision"]})
        if lease["lease_revision"] != sub["revision"]:
            continue  # the plan moved on under it (a Reconnect): the lease ends with its result
        value = _value(c, vault, sub, write)
        if value is None:
            continue
        out.append(
            {
                "lease": lease["lease_id"],
                "subscription": sub["id"],
                "revision": sub["revision"],
                "value": value,
                **({"provider": "codex"} if codex else {}),
            }
        )
    return out


def refresh_result(c: Any, vault: Any, runner_id: str, sid: str, body: "RefreshResult") -> Row:
    """A computer's answer to its lease. `succeeded`: the refreshed login, kept when the plan is still at the revision
    the refresh began from, whatever became of the lease (the old refresh token is spent, so it is the newest login
    there is); a result already kept for this lease is acknowledged again. `failed`: nothing rotated; tried again after
    a backoff, on the next computer in turn. `rejected`: the login is gone (Claude Code signed it out), so the plan
    needs reconnecting, unless the plan moved on since. Any of them only from the computer the lease was issued to,
    for the plan and the revision it was issued for: anything else is not kept."""
    MS = _MS()

    sub = MS.row(c, sid)
    if not sub or sub["kind"] not in (KIND, plan_exits.CODEX_KIND):
        raise Problem("not_found", "That plan has no managed login", 404)
    codex = sub["kind"] == plan_exits.CODEX_KIND
    issued = H._one(
        c,
        "SELECT l.*,e.exit_generation FROM claude_login_leases l "
        "LEFT JOIN plan_exit_bindings e ON e.kind='lease' AND e.ref_id=l.id WHERE l.id=?",
        (body.lease,),
    )
    if (
        not issued
        or issued["runner_id"] != runner_id
        or issued["subscription_id"] != sid
        or issued["revision"] != body.revision
    ):
        return {"stored": False}
    route = None
    if body.state != "succeeded":
        route = plan_exits.routed(c, sub, require_ready=False)
        if not plan_exits.matches(route, runner_id, issued["exit_generation"]):
            return {"stored": False}
    lease = _lease(c, sid)
    if lease.get("done_lease") == body.lease:
        return {"stored": True, "revision": lease["done_revision"]}
    now = H.now()
    holds = lease.get("lease_id") == body.lease and lease.get("lease_runner") == runner_id
    if body.state == "succeeded":
        if body.value is None:
            raise Problem("value", "A refreshed login carries its value", 422)
        if body.revision != sub["revision"]:
            return {"stored": False}
        value, preview = MS.checked(sub["kind"], body.value.get_secret_value())
        if codex:
            old = MS.value_of(c, vault.cipher, sub)
            before, after = MS.codex_access(old) if old else None, MS.codex_access(value)
            refresh = json.loads(value)["tokens"].get("refresh_token")
            if (
                not before
                or not after
                or before["account_id"] != after["account_id"]
                or not isinstance(refresh, str)
                or not refresh
                or (before == after and refresh == json.loads(old)["tokens"].get("refresh_token"))
            ):
                return {"stored": False}
            stamp_codex(c, sid, value, now)
        elif facts(value)["account"] != sub["account"]:
            return {"stored": False}
        else:
            stamp(c, sid, value, refreshed=True)
        MS.store_refreshed(c, vault, sub, value, preview, "runner:" + runner_id, now)
        if sub["status"] == "needs_reconnect":
            # A late result after a lost lease brings the login back.
            c.execute("UPDATE model_subscriptions SET status='new',status_detail='',status_at=? WHERE id=?", (now, sid))
        _put_lease(
            c,
            sid,
            lease_id="",
            lease_runner="",
            lease_until=None,
            failures=0,
            retry_at=None,
            done_lease=body.lease,
            done_revision=sub["revision"] + 1,
        )
        H.event(c, "runner:" + runner_id, "subscription.refreshed", sid, {"revision": sub["revision"] + 1})
        pushed(c, sid)
        if codex and plan_exits.enabled(c):
            plan_exits.wake_payers(c, [sub["owner_id"].removeprefix("human:")])
        return {"stored": True, "revision": sub["revision"] + 1}
    if not holds or not any(r["id"] == runner_id for r, _ in _computers(c, sub, route)):
        return {"stored": False}
    failures = (lease.get("failures") or 0) + 1
    _put_lease(
        c,
        sid,
        lease_id="",
        lease_runner="",
        lease_until=None,
        failures=failures,
        retry_at=H.shift(now, seconds=_backoff(failures)) if body.state == "failed" else None,
    )
    if body.state == "rejected" and body.revision == sub["revision"]:
        MS._status(c, sid, "needs_reconnect", "Signed out: reconnect this plan")
    H.event(c, "runner:" + runner_id, "subscription.refresh_" + body.state, sid, {"revision": body.revision})
    unpark(c, sid)  # the lease ended without a new login: a waiting turn runs, and fails if it is refused again
    return {"stored": False}


def gap(c: Any, attempt_id: str, runtime: str) -> bool:
    """Whether a turn refused its sign-in on a full login was caught by a rotation: the plan moved on since it was
    handed the turn, a refresh is under way (a lease, held or uncertain), or one was kept moments ago. Once per job: its
    second refusal is the login's own. While the refresh is under way the job waits for it (`PARK_SECONDS` at most),
    so its next claim is handed the new token, not the revoked one again."""
    MS = _MS()

    handed = MS.handed(c, attempt_id, runtime)
    sub = MS.row(c, handed["subscription_id"]) if handed else None
    if not handed or not sub or sub["kind"] not in (KIND, plan_exits.CODEX_KIND):
        return False
    attempt: Row = H._one(c, "SELECT job_id FROM attempts WHERE id=?", (attempt_id,)) or {}
    job: str = attempt.get("job_id") or ""
    if (
        job
        and c.execute("SELECT 1 FROM claude_login_parks WHERE job_id=? AND attempt_id<>?", (job, attempt_id)).fetchone()
    ):
        return False
    now = H.now()
    moved = sub["revision"] > handed["revision"]
    leased = refresh_pending(c, sub["id"])
    recent = bool(sub["refreshed_at"]) and sub["refreshed_at"] > H.shift(now, seconds=-GAP_SECONDS)
    if not (moved or leased or recent):
        return False
    if job:
        c.execute("DELETE FROM claude_login_parks WHERE created_at<?", (H.shift(now, seconds=-KEEP_SECONDS),))
        c.execute(
            "INSERT OR REPLACE INTO claude_login_parks(job_id,attempt_id,subscription_id,revision,until,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                job,
                attempt_id,
                sub["id"],
                handed["revision"],
                H.shift(now, seconds=PARK_SECONDS) if leased and not moved else now,
                now,
            ),
        )
    return True


# A queued job a full login's refresh holds (`gap`): it waits while its plan is still at the revision it was refused on
# and a lease is out, until its time is up. SQL over a queued job `j` (execution.queued_jobs_sql).
PARKED_SQL = (
    "EXISTS(SELECT 1 FROM claude_login_parks p JOIN model_subscriptions ps ON ps.id=p.subscription_id "
    "JOIN claude_logins pl ON pl.subscription_id=p.subscription_id WHERE p.job_id=j.id "
    "AND p.until>strftime('%Y-%m-%dT%H:%M:%fZ','now') AND ps.revision=p.revision AND pl.lease_id<>'' "
    "AND NOT EXISTS (SELECT 1 FROM attempt_subscriptions s WHERE s.attempt_id=p.attempt_id "
    "AND s.subscription_id=p.subscription_id AND s.delivery<>''))"
)


def paid_parks(c: Any, bots: list[str], job: str | None = None) -> set[tuple[str, str]]:
    """Queued jobs whose current plan is still waiting for its login refresh."""
    scope = "j.id=?" if job else f"j.bot_id IN ({','.join('?' * len(bots))})"
    return {
        (r[0], r[1])
        for r in c.execute(
            "SELECT p.job_id,p.subscription_id FROM claude_login_parks p JOIN jobs j ON j.id=p.job_id "
            "JOIN model_subscriptions ps ON ps.id=p.subscription_id "
            "JOIN claude_logins pl ON pl.subscription_id=p.subscription_id "
            f"WHERE {scope} AND j.state='queued' AND p.until>? AND ps.revision=p.revision AND pl.lease_id<>''",
            (*([job] if job else bots), H.now()),
        )
    }


# ------------------------------------------------------------------------------------------------ tokens
def _live_plans(
    c: Any, runner_id: str, live: list["LiveToken"], exits: Row, codex: bool = False
) -> list[tuple["LiveToken", Row, int | None]]:
    """Resolve the poll's reported plans once, for both revision acknowledgments and token delivery. A ChatGPT plan
    counts for a computer that can refresh one (`codex`); its turns hold its access token alone
    (model_subscriptions._lease_value)."""
    plans: list[tuple[LiveToken, Row, int | None]] = []
    for item in live[:MAX_LIVE]:
        sub = H._one(c, "SELECT * FROM model_subscriptions WHERE id=?", (item.subscription,))
        if not sub or sub["kind"] not in ((KIND, plan_exits.CODEX_KIND) if codex else (KIND,)):
            continue
        route = plan_exits.for_turn(c, sub, runner_id, exits)
        if route is None or route.runner_id == runner_id:
            plans.append((item, sub, route.generation if route else None))
    return plans


def _tokens(c: Any, runner_id: str, live: list[tuple["LiveToken", Row, int | None]]) -> list[Row]:
    """The new access token for each plan this computer runs turns on whose revision it has is behind."""
    from .agent_subscriptions import provider_runners

    out: list[Row] = []
    for item, sub, generation in live:
        if sub["status"] == "needs_reconnect" or sub["revision"] <= item.revision:
            continue
        if (generation is None and runner_id not in provider_runners(c, sub)) or not c.execute(
            "SELECT 1 FROM attempt_subscriptions s JOIN attempts a ON a.id=s.attempt_id "
            "LEFT JOIN plan_exit_bindings e ON e.kind='attempt' AND e.ref_id=s.attempt_id "
            "WHERE s.subscription_id=? AND s.delivery NOT IN ('model_exit','shell') AND e.exit_generation IS ? "
            "AND a.runner_id=? "
            "AND a.state IN ('leased','running') "
            "AND a.stop_requested_at IS NULL LIMIT 1",
            (sub["id"], generation, runner_id),
        ).fetchone():
            continue
        out.append(sub)
    return out


# ------------------------------------------------------------------------------------------------ usage
def _usage_meta(c: Any, sid: str) -> Row:
    return _repos().metadata(c, _SR().plan_key(sid)) or {}


def _save_usage_meta(c: Any, sid: str, value: Row) -> None:
    _repos().save_metadata(c, _SR().plan_key(sid), value)


def ask_usage(c: Any, sid: str, actor: str) -> Any:
    """Read the plan's usage now (↻ on its row): as soon as a computer can, and not within five minutes of the last
    read."""
    SR = _SR()

    sub = H._one(c, "SELECT * FROM model_subscriptions WHERE id=?", (sid,))
    if not sub:
        raise Problem("not_found", "Subscription not found", 404)
    route = plan_exits.routed(c, sub)
    ready = (
        ([route.runner_id] if route and route.runner_id and _online(plan_exits.selected(c, sub)) else [])
        if sub["kind"] == plan_exits.CODEX_KIND
        else [r["id"] for r, _ in _computers(c, sub, route) if takes_turns(r) and _online(r)]
    )
    if not ready:
        if route:
            raise Problem("offline", "Waiting for the plan's exit computer", 409)
        raise Problem("offline", "Its computers are offline or not yet updated to read usage", 409)
    value = _usage_meta(c, sid)
    old: Row = value.get("request") or {}
    if old and not plan_exits.matches(route, old.get("runner_id"), old.get("exit_generation")):
        old = {}
    now = H.now()
    # Never two reads of the same plan less than USAGE_GAP apart, whoever asked.
    schedule: Row = value.get("schedule") or {}
    last: str = max(old.get("requested_at", ""), schedule.get("read_at") or "")
    if (old.get("state") == "requested" and old.get("expires_at", "") > now) or last > H.shift(
        now, seconds=-max(SR.COOLDOWN, USAGE_GAP)
    ):
        return SR.plan_view(value)
    runner = ready[0]
    value["request"] = _request(runner, now, route)
    _save_usage_meta(c, sid, value)
    H.event(c, actor, "subscription.usage_requested", sid, {"runner_id": runner, "revision": sub["revision"]})
    return SR.plan_view(value)


def _online(runner: Any) -> bool:
    return bool(_login()._online(runner))


def _request(runner_id: str, now: str, route: plan_exits.Route | None) -> Row:
    return {
        "id": H.new_id(),
        "kind": "oauth_usage",
        "runner_id": runner_id,
        "requested_at": now,
        "updated_at": now,
        "expires_at": H.shift(now, seconds=USAGE_LIFETIME),
        "state": "requested",
        **({"exit_generation": route.generation} if route else {}),
    }


class _Line:
    """The plans a computer signs in with now or next (`_wanted`), read once per poll and only as far as a plan asks:
    first the plans in use (each given a computer on its own, and the one in use of each person's set given one), then
    the first two available of each person's set in pick order (model_subscriptions._ordered), with one reading of the
    plans' usage (`_listing`) for every set. Neither changes while a poll runs: its writes are leases and asked reads,
    which no pick reads."""

    def __init__(self, c: Any, exits: Row) -> None:
        self.c = c
        self.exits = exits
        self.current: set[str] | None = None
        self.following: set[str] | None = None
        self._given: dict[tuple[str, str], Row] | None = None

    def given(self) -> dict[tuple[str, str], Row]:
        given = self._given
        if given is None:
            given = self._given = _MS()._given(self.c) or {}
        return given

    def __contains__(self, sid: str) -> bool:
        if self.current is None:
            self.current = {entry["id"] for entry in self.given().values() if entry.get("id")}
        if sid in self.current:
            return True
        if self.following is None:
            MS = _MS()
            self.following = set()
            ctx: Any = None
            picked: set[tuple[str, str]] = set()  # many computers given one person's set pick from it alike
            for (_, runtime), entry in self.given().items():
                if not entry.get("person") or (entry["person"], runtime) in picked:
                    continue
                picked.add((entry["person"], runtime))
                members: list[Row] = entry.get("members") or []
                ready = [m for m in members if MS.available(self.c, m, runtime)]
                if len(ready) > 1 and ctx is None:
                    ctx = MS._listing(self.c, exits=self.exits)
                self.following.update(m["id"] for m in MS._ordered(self.c, ready, runtime, ctx)[:2])
        return sid in self.following


def _wanted(c: Any, sub: Row, schedule: Row, line: _Line) -> bool:
    """Whether a plan's usage is read on its schedule: never read yet, in use (a turn runs on it, or a computer signs in
    with it now), or next in line in a person's set (`line`, the poll's). Others wait for ↻ or their turn to come up."""
    from .agent_subscriptions import provider_runners

    if not schedule.get("read_at") or provider_runners(c, sub):
        return True
    if c.execute(
        "SELECT 1 FROM attempt_subscriptions s JOIN attempts a ON a.id=s.attempt_id WHERE s.subscription_id=? "
        "AND a.state IN ('leased','running') LIMIT 1",
        (sub["id"],),
    ).fetchone():
        return True
    return sub["id"] in line


def _usage_jobs(c: Any, vault: Any, runner_id: str, write: bool, exits: Row, kinds: tuple[str, str]) -> list[Row]:
    """The usage reads this computer is to make now, each with the plan's access token for this read only: one asked of
    it, or one due on the plan's schedule whose turn is this computer's."""
    now = H.now()
    fresh = H.shift(now, seconds=120)
    out: list[Row] = []
    line = _Line(c, exits)
    for sub in H._rows(
        c.execute(
            f"SELECT * FROM {_MS().SUBS} WHERE kind IN (?,?) AND status<>'needs_reconnect' AND access_expires_at>?",
            (*kinds, fresh),
        )
    ):
        route = plan_exits.routed(c, sub, exits)
        codex = sub["kind"] == plan_exits.CODEX_KIND
        if (codex and not route) or (route and route.runner_id != runner_id):
            continue
        value = _usage_meta(c, sub["id"])
        request: Row = value.get("request") or {}
        live = request.get("state") == "requested" and request.get("expires_at", "") > now
        computers = _computers(c, sub, route)
        if live and (
            not plan_exits.matches(route, request.get("runner_id"), request.get("exit_generation"))
            or not any(r["id"] == request.get("runner_id") for r, _ in computers)
        ):
            if not write:
                raise _Write
            value.pop("request")
            _save_usage_meta(c, sub["id"], value)
            live = False
        lease = _lease(c, sub["id"])
        if lease.get("lease_id") and (lease.get("lease_until") or "") > now:
            continue  # its token is about to change
        if not live:
            schedule: Row = value.get("schedule") or {}
            if (schedule.get("next_at") or "") > now or not _wanted(c, sub, schedule, line):
                continue
            if (
                not codex
                and _chosen(computers, lambda r: takes_turns(r) and _online(r), schedule.get("failures") or 0)
                != runner_id
            ):
                continue
            if not write:
                raise _Write
            request = value["request"] = _request(runner_id, now, route)
            _save_usage_meta(c, sub["id"], value)
        if request.get("kind") != "oauth_usage" or request.get("runner_id") != runner_id:
            continue
        secret = _value(c, vault, sub, write)
        if secret is None:
            continue
        if codex:
            if not (access := _MS().codex_access(secret)):
                continue
            # `models`: the computer also lists the plan's Codex models (model/list), kept by `usage_result`, with each
            # one's name (`display_names`) for a model the table has no row for (harness_models).
            auth = {
                "provider": "codex",
                "token": access["access_token"],
                "account_id": access["account_id"],
                "models": True,
                "display_names": True,
            }
        else:
            # `scoped_model`: the computer also names the first model-scoped limit the read lists, before it drops one
            # that is inactive or has no reset: a turn's model-scoped week is that model's (model_subscriptions._plan_usage).
            # `models`: it also lists the plan's Claude Code models (its `initialize` answer, signed in with this token),
            # kept by `usage_result`, so a computer with no Claude login of its own still learns of a new model
            # (harness_models).
            auth = {"token": json.loads(secret)["claudeAiOauth"]["accessToken"], "scoped_model": True, "models": True}
        out.append(
            {
                "id": request["id"],
                "subscription": sub["id"],
                "revision": sub["revision"],
                **auth,
            }
        )
    return out


def _aware(text: object) -> datetime | None:
    """An ISO instant that carries its offset, in UTC; None for anything else, a time with no zone included."""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return at.astimezone(timezone.utc) if at.tzinfo else None


def _instant(text: object, within: timedelta) -> str | None:
    """An ISO instant with its offset, in UTC, no further off than `within`; None for anything else."""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if not at.tzinfo:
        return None
    now = datetime.now(timezone.utc)
    at = at.astimezone(timezone.utc)
    return at.isoformat() if now < at <= now + within else None


def _window(w: "Window | None", within: timedelta) -> Row | None:
    if w is None:
        return None
    resets = _instant(w.resets_at, within)
    return {"used_percent": w.used_percent, "resets_at": resets} if resets else None


def near(meta: Row) -> bool:
    """Whether the plan's reading (`meta`, as `usage_result` keeps it) still puts it near a limit: it was near when
    read, and a window that has not reset since is still at or over CLEAR. Each window counts only until its own reset,
    so a plan near its 5-hour limit is not ordered last once that window has reset, read again or not."""
    if not meta.get("near"):
        return False
    now = datetime.now(timezone.utc)
    models: list[object] = meta.get("models") or []
    windows: list[object] = [meta.get("reading"), meta.get("five_hour"), *models]
    for w in windows:
        if not isinstance(w, dict):
            continue
        percent = cast(Row, w).get("used_percent")
        resets = H.parse_ts(cast(Row, w).get("resets_at"))
        if isinstance(percent, (int, float)) and percent >= CLEAR and resets and resets > now:
            return True
    return False


def reset_credits(meta: Row, since: datetime) -> Row | None:
    """The plan's reset credits as Settings > Providers shows them, from its last usage read (`usage_result`): each kind
    of reset it can use, with how many and when the soonest of them expires. The read keeps one option per kind and
    expiry, so grants that have expired since the read are dropped one by one and the rest of their kind stays; None
    when the read was taken before `since` or nothing is left. Showing only: nothing redeems one."""
    kept = meta.get("reset_credits")
    if not isinstance(kept, dict):
        return None
    read = cast(Row, kept)
    taken = H.parse_ts(read.get("reported_at"))
    if taken is None or taken < since:
        return None
    now = datetime.now(timezone.utc)

    def live(at: object) -> bool:
        # A stamp with no zone (kept before it was refused) never compares with `now`: it counts as expired.
        when = _aware(at) if isinstance(at, str) else None
        return at is None or (when is not None and when > now)

    kept_options: list[Row] = read.get("options") or []
    kinds: dict[str, Row] = {}
    for o in kept_options:
        ends = o.get("expires_at")
        if not live(ends):
            continue
        kind = kinds.setdefault(o["kind"], {"kind": o["kind"], "count": 0, "expires_at": None})
        kind["count"] += o["count"]
        at = _aware(ends) if isinstance(ends, str) else None
        soonest = _aware(kind["expires_at"]) if kind["expires_at"] else None
        if at and (soonest is None or at < soonest):
            kind["expires_at"] = ends
    if not kinds:
        return None
    nxt = read.get("next_expires_at")
    return {
        "available": sum(k["count"] for k in kinds.values()),
        "next_expires_at": nxt if nxt is not None and live(nxt) else None,
        "options": list(kinds.values()),
    }


def usage_result(c: Any, runner_id: str, sid: str, body: "UsageResult") -> Any:
    """A computer's answer to a usage read. A read kept for its plan replaces the plan's reading (the week, the 5-hour
    window, each model's week, its reset credits), unless the plan's account changed since it was asked; a refused read (429) waits as long
    as it was told; any other failure backs off. Never a Reconnect."""
    sub = H._one(c, "SELECT * FROM model_subscriptions WHERE id=?", (sid,))
    value = _usage_meta(c, sid)
    request: Row = value.get("request") or {}
    route = plan_exits.routed(c, sub)
    if (
        not sub
        or request.get("id") != body.id
        or request.get("runner_id") != runner_id
        or not plan_exits.matches(route, runner_id, request.get("exit_generation"))
        or (request.get("state") == "requested" and not any(r["id"] == runner_id for r, _ in _computers(c, sub, route)))
    ):
        raise Problem("not_found", "Usage request not found", 404)
    now = H.now()
    schedule: Row = dict(value.get("schedule") or {})
    if body.state == "succeeded":
        week = _window(body.seven_day, timedelta(days=8))
        if not week:
            raise Problem("invalid", "Usage has no current valid week", 422)
        superseded = (sub["credential_at"] or "") > request["requested_at"]
        top = None  # the read's most-used window, when this answer is the plan's newest
        if not superseded:
            five = _window(body.five_hour, timedelta(hours=6))
            models = [
                {"model": m.model, **w} for m in body.models[:10] if (w := _window(m, timedelta(days=8))) is not None
            ]
            top = max(
                [week["used_percent"]] + ([five["used_percent"]] if five else []) + [m["used_percent"] for m in models]
            )
            mark = {"reported_at": now, "status": None, "origin": "subscription", "subscription_id": sid}
            # The week as a plan read keeps it (subscription_refresh.plan_report), so `_plan_usage` reads it as before.
            value["reading"] = {**week, **mark}
            value["five_hour"] = {**five, **mark} if five else None
            value["models"] = models
            value["scoped_model"] = body.scoped_model
            credits = body.reset_credits
            value["reset_credits"] = {**credits.model_dump(), "reported_at": now} if credits else None
            if body.codex_models is not None and sub["kind"] == "codex_login":
                value["codex_models"] = [m.model_dump() for m in body.codex_models]
            if body.claude_models and sub["kind"] == "claude_login":
                value["claude_models"] = [m.model_dump() for m in body.claude_models]
            value["near"] = top >= NEAR or (bool(value.get("near")) and top >= CLEAR)
        schedule.update(
            failures=0, read_at=now, next_at=H.shift(now, seconds=USAGE_EVERY + random.randint(0, USAGE_JITTER))
        )
        if top is not None and request.get("state") == "requested":  # a new read, not a replayed answer
            from . import login_holds

            LH: Any = login_holds
            # A plan held on a refusal or its limit that this read shows paid or with room again is tried now, rather
            # than at the hold's end: while held no turn runs on it, so no turn would ever say so.
            LH.after_reading(c, sid, plan_exits.provider(sub), request["requested_at"], top, now=now)
    else:
        failures = (schedule.get("failures") or 0) + 1
        wait = _backoff(failures)
        if body.state == "limited" and body.retry_after:
            wait = min(max(body.retry_after, USAGE_GAP), RETRY_AFTER_CAP)
        schedule.update(failures=failures, next_at=H.shift(now, seconds=wait))
    value["schedule"] = schedule
    value["request"] = {**request, "state": "succeeded" if body.state == "succeeded" else "failed", "updated_at": now}
    _save_usage_meta(c, sid, value)
    SR = _SR()

    return SR.plan_view(value)


def reset_usage(c: Any, sid: str) -> None:
    """A plan whose account may have changed (a conversion): its old readings and asked reads go."""
    SR = _SR()

    c.execute("DELETE FROM registry_metadata WHERE key=?", (SR.plan_key(sid),))


# ------------------------------------------------------------------------------------------------ routes
class LiveToken(M.Contract):
    subscription: M.ID
    revision: int = Field(ge=0)


class Poll(M.Contract):
    """What a computer holds: the revision of each full login its running turns are on."""

    live: list[LiveToken] = Field(default_factory=list, max_length=MAX_LIVE)


class RefreshResult(M.Contract):
    lease: M.ID
    revision: int = Field(ge=1)
    state: Literal["succeeded", "failed", "rejected"]
    value: SecretStr | None = Field(default=None, max_length=64 * 1024)


class Window(M.Contract):
    used_percent: float = Field(ge=0, le=100, allow_inf_nan=False)
    resets_at: str = Field(max_length=40)


class ModelWindow(Window):
    model: str = Field(min_length=1, max_length=80)


def _stamp(text: str) -> str:
    if _aware(text) is None:
        raise ValueError("an ISO instant with its offset")
    return text


# An expiry the runner sends: an ISO instant with its offset, so it always compares with an aware now.
Stamp = Annotated[str, Field(max_length=40), AfterValidator(_stamp)]


class ResetOption(M.Contract):
    """One kind of reset a plan's credits give (runner-rs claude_login.rs `grant_kind`): its 5-hour window, its week,
    a Fable reset (gives back what Fable used of the week) or both windows."""

    kind: Literal["session", "weekly", "fable", "full"]
    # The runner caps a grant at 1,000 resets and reads at most 100 grants; one option adds up a kind's grants that
    # expire together.
    count: int = Field(ge=1, le=100_000)
    expires_at: Stamp | None = None


class ResetCredits(M.Contract):
    available: int = Field(ge=0, le=100_000)
    next_expires_at: Stamp | None = None
    # One per kind and expiry, so at most one per grant the runner reads (runner-rs claude_login.rs MAX_GRANTS).
    options: list[ResetOption] = Field(default_factory=list, max_length=100)


class CodexModel(M.ListedModel):
    """One model a ChatGPT plan's Codex lists. `display_name` comes only from a computer the job asked for it
    (`display_names`)."""


class UsageResult(M.Contract):
    id: M.ID
    state: Literal["succeeded", "failed", "limited"]
    seven_day: Window | None = None
    five_hour: Window | None = None
    models: list[ModelWindow] = Field(default_factory=list, max_length=20)
    reset_credits: ResetCredits | None = None
    # The first model-scoped limit's model, sent only when its job asked (`scoped_model`).
    scoped_model: str | None = Field(default=None, max_length=80)
    # A codex read's model list, sent only when its job asked (`models`); None from a computer that did not list.
    codex_models: list[CodexModel] | None = Field(default=None, max_length=100)
    # A Claude plan's model list, as its Claude Code's `initialize` answers it, sent only when its job asked (`models`)
    # and never empty (the computer sends none then, as readiness does: none would take every model off the pickers).
    claude_models: list[M.ListedModel] | None = Field(default=None, max_length=100)
    retry_after: int | None = Field(default=None, ge=0, le=10 * RETRY_AFTER_CAP)


# The records of this computer's running turns on a plan that its poll moves up to the revision they hold (`poll`).
# Capped at the plan's own revision, as the move is: a computer ahead of its hub (a restored database) is not behind.
# An attempt can also carry a Codex shell payer. Its generation binding belongs to the Claude payer, so a shell payer's
# record never moves here; a ChatGPT plan's own payer on its exit does.
_BEHIND = (
    "FROM attempt_subscriptions s LEFT JOIN plan_exit_bindings e "
    "ON e.kind='attempt' AND e.ref_id=s.attempt_id AND (s.runtime='claude' OR s.delivery<>'shell') "
    "WHERE s.subscription_id=? AND s.delivery<>'model_exit' AND e.exit_generation IS ? "
    "AND s.revision<min(?,(SELECT revision FROM model_subscriptions WHERE id=?)) AND s.attempt_id IN "
    "(SELECT id FROM attempts WHERE runner_id=? AND state IN ('leased','running') AND stop_requested_at IS NULL)"
)


def _turn_value(sub: Row, value: str) -> str | None:
    """What a running turn gets of a plan's login: its access token alone. A ChatGPT plan's is the sign-in Codex is
    handed on the exit (model_subscriptions._lease_value), which the runner answers Codex's token refresh with."""
    if sub["kind"] != plan_exits.CODEX_KIND:
        return turn_file(value)
    try:
        access = _MS().codex_access(value)
    except Problem:
        return None
    return json.dumps({"tokens": access, "auth_mode": "chatgptAuthTokens"}) if access else None


def poll(c: Any, vault: Any, runner_id: str, body: "Poll", write: bool = True) -> Row:
    """A computer's poll: the access tokens its running turns need, the refreshes and usage reads it is to make. With
    `write` False, on a read snapshot: the same answer when it writes nothing, else `_Write` before any change."""
    runner = c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (runner_id,)).fetchone()
    claude = takes_turns(runner)
    codex = bool(runner and plan_exits.CODEX_CAPABILITY in _caps(runner))
    if not (claude or codex):
        return {"tokens": [], "refreshes": [], "usage": []}
    # What the computer's turns hold now: their record moves with it, so a later refusal is judged against the token
    # they really had (`gap`).
    exits = plan_exits.selections(c)
    live = _live_plans(c, runner_id, body.live, exits, codex)
    for item, sub, generation in live:
        args = (sub["id"], generation, item.revision, sub["id"], runner_id)
        if not write:
            if c.execute(
                f"SELECT 1 {_BEHIND} LIMIT 1",
                args,
            ).fetchone():
                raise _Write
            continue
        c.execute(
            "UPDATE attempt_subscriptions SET revision=min(?,(SELECT revision FROM model_subscriptions WHERE id=?)) "
            f"WHERE rowid IN (SELECT s.rowid {_BEHIND})",
            (item.revision, sub["id"], *args),
        )
    tokens: list[Row] = []
    for sub in _tokens(c, runner_id, live):
        value = _value(c, vault, sub, write)
        if value is not None and (turn := _turn_value(sub, value)):
            tokens.append({"subscription": sub["id"], "revision": sub["revision"], "value": turn})
    return {
        "tokens": tokens,
        "refreshes": _refreshes(c, vault, runner_id, write, exits, _upkeep_kinds(can_sign_in(runner), codex))
        if can_sign_in(runner) or codex
        else [],
        "usage": _usage_jobs(c, vault, runner_id, write, exits, _upkeep_kinds(claude, codex)),
    }


def _runner_only(c: Any, who: Any) -> None:
    if (
        who.role != "runner"
        or not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (who.runner_id,)).fetchone()
    ):
        raise Problem("forbidden", "Only a registered computer may send this", 403)


def _vault(request: Request) -> "Vault":
    vault: Vault = request.app.state.vault
    return vault


class InboxRewriteClaim(M.Contract):
    """Empty body sent by a runner claiming one pending personal-plan Inbox rewrite job."""


class InboxRewriteComplete(M.Contract):
    """Raw model-generated JSON text (or null on error) returned by the claiming runner."""

    id: M.ID
    result: str | None = Field(default=None, max_length=4096)


def _with_pool_prompts(store: Any, runner_id: str, result: Row) -> Row:
    from . import pool_prompt

    if pool_prompt.has_pending_for(store, runner_id):
        result["pool_prompts"] = True
        result["inbox_rewrites"] = True  # rolling-upgrade alias for older runners
    return result


# Runner routes. Not through `mutate`: a login or token is kept in no request receipt.
router = api_routing.router()


@router.post("/api/v2/runner-claude-logins")
def runner_poll(request: Request, body: Poll, deps: Injected) -> Row:
    store = deps.store
    who = request.state.identity
    # Every computer polls every few minutes and most polls change nothing: answered from a read snapshot, off the
    # write lock. One that comes to a write (a turn's revision to move, a lease to take or keep, a usage read to
    # ask) is decided again whole under the write lock, as before, so no two computers take the same lease.
    vault = _vault(request)
    ready: Row | None = None
    for first in (True, False):
        with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
            _runner_only(c, who)
            try:
                result = poll(c, vault, who.runner_id, body, write=False)
                if store.plan_exit_current(c):  # pyright: ignore[reportUnknownMemberType] - Store.plan_exit_current is untyped
                    ready = result
                    break
                break  # cutover committed while this read was open; decide again under the writer lock
            except _Write as why:
                key = why.key
        # The vault's key not in memory yet (a restart): loaded here, outside the write lock (KMS), so neither the
        # read again nor the write path below loads it under the lock.
        if not first or getattr(vault.cipher, "cached", True) is not None:  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType] - Vault.cipher is set untyped
            break
        try:
            vault.cipher.prepare(store)  # pyright: ignore[reportUnknownMemberType] - Vault.cipher is set untyped
        except Exception:
            if key:
                raise  # the poll hands a plan's value out: refused as the write path would refuse it, unlocked
            break  # the write path loads it, and refuses as it always has
        if not key:
            break  # a write is due anyway: under the lock, with the key now in memory
    if ready is not None:
        return _with_pool_prompts(store, who.runner_id, ready)
    with store.transaction() as c:
        _runner_only(c, who)
        ready = poll(c, vault, who.runner_id, body)
    return _with_pool_prompts(store, who.runner_id, ready)


@router.post("/api/v2/runner-pool-prompts/claim")
@router.post("/api/v2/runner-inbox-rewrites/claim")
def runner_pool_prompt_claim(request: Request, body: InboxRewriteClaim, deps: Injected) -> Row:
    from . import pool_prompt

    del body
    store = deps.store
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        _runner_only(c, who)
    return pool_prompt.claim(store, _vault(request), who.runner_id)


@router.post("/api/v2/runner-pool-prompts/complete")
@router.post("/api/v2/runner-inbox-rewrites/complete")
def runner_pool_prompt_complete(request: Request, body: InboxRewriteComplete, deps: Injected) -> Row:
    from . import pool_prompt

    store = deps.store
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        _runner_only(c, who)
    return pool_prompt.complete(store, who.runner_id, body.id, body.result)


@router.post("/api/v2/runner-claude-logins/{sid}/refreshed")
def runner_refreshed(request: Request, sid: str, body: RefreshResult, deps: Injected) -> Row:
    store = deps.store
    who = request.state.identity
    with store.transaction() as c:
        _runner_only(c, who)
        return refresh_result(c, _vault(request), who.runner_id, sid, body)


@router.post("/api/v2/runner-claude-logins/{sid}/usage")
def runner_usage(request: Request, sid: str, body: UsageResult, deps: Injected) -> Any:
    store = deps.store
    who = request.state.identity
    with store.transaction() as c:
        _runner_only(c, who)
        return usage_result(c, who.runner_id, sid, body)
