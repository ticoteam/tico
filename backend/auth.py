"""No ambient owner identity: all requests carry verified human or machine credentials."""

import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import stat
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import yaml

from . import app_view
from . import bot_access as A
from . import identity_proxy
from . import people as P
from . import personal_tokens
from . import rooms
from . import routine_principal
from . import service_keys
from . import skill_devices
from . import team_rules
from . import read_cache
from . import report_managers
from .harnesses import is_external, resolve_harness
from .store import H, Problem, digest
from . import bot_settings as BS

if TYPE_CHECKING:
    from . import relationship_runs

# Loopback sign-in for an environment with no identity proxy in front of it.
# Cookies are shared across ports on one host, so each install names its own; the bare name is
# the one earlier versions set, still read so a sign-in survives the upgrade.
LOCAL_COOKIE = "tico_local_session"
LOCAL_COOKIE_DAYS = 30
LOCAL_SIGNIN_PATH = "/api/v2/local-signin"
LOGOUT_PATH = "/api/v2/logout"


def cookies(headers):
    """The request's cookies by name. Read leniently, as browsers send them: one cookie Python's strict parser rejects
    (another app on the same host, say localhost) must not hide the rest, the sign-in among them. The first of a name
    wins, as a browser lists the most specific path first."""
    jar = {}
    for part in headers.get("cookie", "").split(";"):
        name, sep, value = part.strip().partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or name in jar:
            continue
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        jar[name] = value
    return jar


TASK_PREFIX_MIN = 8


def _edit_distance(a, b, limit):
    """Levenshtein distance when it is at most `limit`, else None (gives up as soon as it must exceed it).

    Only the band of cells with |i - j| <= limit is computed: a cell outside it is at least |i - j| away, so it stands
    in as limit + 1, a lower bound that keeps every cell exact while it is within `limit` and above `limit` once not."""
    m = len(b)
    if abs(len(a) - m) > limit:
        return None
    over = limit + 1
    previous = [j if j <= limit else over for j in range(m + 1)]
    for i, ca in enumerate(a, 1):
        row = [over] * (m + 1)
        if i <= limit:
            row[0] = i
        for j in range(max(1, i - limit), min(m, i + limit) + 1):
            row[j] = min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (ca != b[j - 1]))
        if min(row) > limit:
            return None
        previous = row
    return previous[m] if previous[m] <= limit else None


def near_task_sql(typed):
    """A filter that keeps every id within edit distance 2 of `typed` (already lowercased) and drops nearly all
    others, with its parameters. Two edits touch at most two of the three pieces typed[:12], typed[12:24] and
    typed[24:] (an insertion before the first or after the last character counts against the end piece), so a match
    holds one of them whole. Each is looked for anywhere in the id with instr, which reads past a NUL where substr
    and length stop; a piece of ten or more characters is rarely anywhere in an unrelated id."""
    pieces = (typed[:12], typed[12:24], typed[24:])
    if not all(pieces):
        return "1", ()  # too short to split in three: every id is a candidate, as before
    return "(instr(id,?)>0 OR instr(id,?)>0 OR instr(id,?)>0)", pieces


OPERATOR_SQL = "SELECT owner_id FROM bot_config WHERE bot=?"


@dataclass(frozen=True)
class Identity:
    actor: str
    # owner, human, bot, runner, or service: another system's key (backend/service_keys.py), actor
    # "service:<key id>", its label in token_label, which reaches one route and nothing else.
    role: str
    email: str = ""
    runner_id: str = ""
    attempt_id: str = ""
    # The harness id when this bot is run by an external agent (a Hermes profile) with its
    # own standing credential rather than a runner's per-turn lease (backend/agents.py).
    agent: str = ""
    # A person acting through a personal API token (backend/personal_tokens.py) rather than a
    # browser sign-in. The same person with the same rights, except that a token cannot make
    # or revoke tokens.
    via_token: bool = False
    # That token's label ("grok-bot", "muse"): which assistant is acting for the person, said
    # where it matters, e.g. on a message it sends a bot.
    token_label: str = ""
    # That token's id, recorded on a service key it makes so the key ends with it (backend/service_keys.py).
    token_id: str = ""
    # A browser session vouched for by the identity proxy in front of the server (Cloudflare Access,
    # the AWS load balancer), the only kind that /api/v2/logout can end; the UI offers "Sign out" for it.
    via_proxy: bool = False
    # "assistant" when the Assistant is acting for this person (backend/assistant.py): either a
    # turn of the assistant bot in the person's own Assistant room, which may only do what a person
    # may do and propose the rest, or (confirmed) the person's own click on a proposal it made.
    via: str = ""
    confirmed: bool = False
    # The Confirm card that click runs (assistant_actions.id), verified with its secret: a route bound to one card
    # (a goal read-back, backend/goal_read_back.py) runs only for that card.
    action_id: str = ""
    # Digest of the live confirm secret & optional batch step index, rechecked under the target write transaction lock.
    confirm_hash: str = ""
    action_step: int | None = None
    # Acting for a human does not grant a bot membership in that human's private tasks.
    task_actor: str = ""
    # A service key's scope (backend/service_keys.py ROUTES): "tasks" or "update"; "skills-device" for a person's skills
    # helper token (backend/skill_devices.py ROUTES), its device id in token_id; empty for everyone else.
    scope: str = ""
    # Tico support in a session a person opened (backend/modules/support/support_access.py): "app" or "full". Its actor is
    # human:tico-support, its session id in token_id, and `support_access.gate` decides what it reaches.
    support: str = ""
    # A bot's read-only view of the app (backend/app_view.py): the view's id. `app_view.gate` lets it read only.
    view: str = ""
    # Guard S4: org-chain visibility for interactive browser sessions and unscoped personal API tokens.
    # Set only at authentication, never on a delegated identity or a reconstructed actor.
    direct_human: bool = False
    # A self-hosted owner bearer, distinct from both the loopback cookie and issued personal API tokens.
    local_bearer: bool = False
    # An external agent's OAuth or setup handoff uses the same bearer format as a person's API token.
    agent_token: bool = False

    def is_person_self(self) -> bool:
        """A person's own credential, with no scope or acting on their behalf."""
        return (
            self.role in ("owner", "human")
            and self.actor.startswith("human:")
            and not (
                self.via
                or self.support
                or self.view
                or self.scope
                or self.task_actor
                or self.agent
                or self.agent_token
                or self.attempt_id
                or self.runner_id
            )
        )


def is_agent_token(c: sqlite3.Connection, token_id: str) -> bool:
    """Check how the credential was issued. An agent's bearer token can have any label."""
    row = c.execute(
        "SELECT EXISTS(SELECT 1 FROM oauth_grants WHERE token_id=?) "
        "OR EXISTS(SELECT 1 FROM setup_handoffs WHERE human_token_id=?)",
        (token_id, token_id),
    ).fetchone()
    return bool(row[0])


# Active confirmed Confirm-card Identity for the current HTTP request (set/reset in backend/request_guard.py).
# Checked inside `Store.transaction()` so EVERY confirmed write — including routes using raw `store.transaction()`
# rather than `Store.mutate()` — is atomically fenced under the SQLite write lock.
CURRENT_CONFIRMED_IDENTITY: ContextVar[Identity | None] = ContextVar("tico_confirmed_identity", default=None)


def delegated_unconfirmed(who: Identity) -> bool:
    """Agent Ops, the Tools Owner, or a bot a person's comment lent their rights (backend/comment_lend.py), acting with
    them before the person's own click on a Confirm card. The
    Assistant's turns are judged at the door (backend/assistant.py `allowed`), delegated ops turns are not, so a route
    that its class keeps from an unconfirmed turn refuses this one itself."""
    return who.via in ("botops", "tools-owner", "comment") and not who.confirmed


def not_in_person(who: Identity, tap: bool = False) -> bool:
    """Someone acting for the person (the Assistant, Agent Ops, a page's chat, a routine) rather than the person signed in,
    unless `tap` admits the person's own tap on a Confirm card. For a guard shared by routes only the person reaches."""
    return bool(who.via) and not (tap and who.confirmed)


_TOUCH_LOCK = threading.Lock()
_TOUCHED: dict[tuple[Any, str, Any], str] = {}
_TOUCH_LIMIT = 4096


def touch(c, sql, args):
    """A last_used hint, written only if the database is free right now and not already touched within 60 s: on a
    pooled read connection (outside the writer gate) the 30 s busy timeout would otherwise hold every sign-in, SSE
    re-auth included, behind a writer, and concurrent requests on one token would stampede the write lock."""
    key = None
    now = args[0] if len(args) >= 2 and isinstance(args[0], str) else None
    if now is not None and (token := getattr(c, "store_token", None)) is not None:
        key = (token, sql, args[1])
        cutoff = H.shift(now, seconds=-60)
        with _TOUCH_LOCK:
            prev = _TOUCHED.get(key)
            if prev is not None and prev >= cutoff:
                return
            if len(_TOUCHED) >= _TOUCH_LIMIT:
                _TOUCHED.clear()
            _TOUCHED[key] = now
    try:
        wait = c.execute("PRAGMA busy_timeout").fetchone()[0]
        c.execute("PRAGMA busy_timeout=0")
        try:
            c.execute(sql, args)
        finally:
            c.execute(f"PRAGMA busy_timeout={int(wait)}")
    except sqlite3.Error:
        if key is not None:
            with _TOUCH_LOCK:
                if _TOUCHED.get(key) == now:
                    _TOUCHED.pop(key, None)


# Whom a read of a gone person's run is checked as (Auth.run_viewer): no actor and no role, so every read check refuses
# it (a file, a page, a task SQL of "0").
NOBODY = Identity("", "none")


def standing(c, pid):
    """ "left" when marked as left on the roster (backend/app.py person_update, which also ended their tokens),
    "off" when an owner or admin turned their sign-in off (Settings > People), else ""."""
    # A page asks for the same few people on every task and message it checks, so the roster is decoded once a snapshot.
    return read_cache.value(c, ("auth.standings",), lambda: _standings(c), shared=True).get(pid, "")


def _standings(c):
    """{person id: `standing`} for everyone the stored roster lists; the first entry of an id counts."""
    row = read_cache.metadata(c, "people")
    if not row:
        return {}
    try:
        people = json.loads(row[0]).get("people") or []
    except (ValueError, AttributeError):
        return {}
    found = {}
    for p in people:
        if isinstance(p, dict) and isinstance(p.get("id"), str):
            found.setdefault(p["id"], "left" if p.get("hidden") else "off" if p.get("sign_in") is False else "")
    return found


def bot_identity(c, actor, *, attempt_id=""):
    """Resolve current bot standing from its registry, without minting a credential or a lease."""
    from . import agents

    bot = H.actor_id(actor) if H.is_bot(actor) else None
    record = H.bot(c, bot) if bot else None
    if not bot or not record or record["state"] != "active":
        raise Problem("identity", "This bot is no longer available", 403)
    # Hit the shared roster cache when warm; when cold, resolve this one principal by key.
    declaration = BS.one(c, bot, populate=False)
    if declaration is None:
        raise Problem("identity", "This bot is no longer available", 403)
    config = H._json(declaration["config"], {}) or {}
    external = resolve_harness(config) if is_external(config) else None
    credential = agents.row(c, bot)
    active_agent = credential is not None and not credential["revoked_at"]
    # Authentication still marks an active agent credential external while its configured harness changes.
    if external or active_agent:
        if not active_agent or not credential["harness"] or (external and credential["harness"] != external):
            raise Problem("identity", "This external bot has no current credential", 403)
        return Identity(actor, "bot", agent=credential["harness"])
    attempt = (
        read_cache.one(c, "SELECT runner_id FROM attempts WHERE id=? AND bot_id=?", (attempt_id, bot))
        if attempt_id
        else None
    )
    if attempt_id and not attempt:
        raise Problem("identity", "This bot's source execution is no longer available", 403)
    return Identity(actor, "bot", attempt_id=attempt_id, runner_id=attempt["runner_id"] if attempt else "")


class _NoSupportSessions:
    """No module has registered Support's sessions: a `tico_sa_` token is no credential and a support identity is never
    live, so nothing signs in through Support until backend/modules/support/registration.py registers it."""

    def identity(self, c, token, settings):
        raise Problem("identity", "Invalid credential", 401)

    def check_live(self, c, who):
        raise Problem("identity", "Invalid credential", 401)

    def gate(self, who, path, method):
        raise Problem("forbidden", "Tico support may not reach this", 403)


# Tico support's time-limited sessions (backend/modules/support/support_access.py): identity(c, token, settings) for a
# `tico_sa_` token, check_live(c, who) under each write's lock, and gate(who, path, method) before any route runs.
_support_sessions = _NoSupportSessions()


def register_support_sessions(sessions):
    global _support_sessions
    _support_sessions = sessions


def _still_owner(c, who):
    """Whether the person is the company owner as stored now, not as the request's role was read: ownership handed on
    since leaves the old role behind. No stored owner: the environment's owner, which only a restart changes."""
    from . import access

    stored = access.owner_email(c)
    if not stored:
        return True
    human = H.human(c, H.actor_id(who.actor)) or {}
    return str(human.get("email") or "").strip().lower() == stored


def validate_identity(c, who):
    if who.view:
        # The view must still be open and the bot still allowed; then the run it came from is checked as any bot's.
        from . import app_view

        app_view.check_live(c, who)
    if who.support:
        # No roster row: the session it came in with must still be live.
        _support_sessions.check_live(c, who)
        return
    if who.task_actor or (who.role != "bot" and who.attempt_id):
        bot_actor = who.task_actor
        if not bot_actor:
            found = c.execute("SELECT bot_id FROM attempts WHERE id=?", (who.attempt_id,)).fetchone()
            if not found:
                raise Problem("stale_lease", "Execution ownership expired; stop work and reconnect", 409)
            bot_actor = "bot:" + found["bot_id"]
        validate_identity(
            c, Identity(bot_actor, 'bot', runner_id=who.runner_id, attempt_id=who.attempt_id, agent=who.agent)
        )
    if who.role == "service":
        # Again under a write's lock: a key revoked since the request began writes nothing.
        row = c.execute(
            "SELECT made_with_token FROM service_keys WHERE id=? AND revoked_at IS NULL", (H.actor_id(who.actor),)
        ).fetchone()
        if not row or service_keys.token_ended(c, row["made_with_token"]):
            raise Problem("identity", "Invalid credential", 401)
        return
    if (
        who.scope == skill_devices.SCOPE
        and not c.execute("SELECT 1 FROM skill_devices WHERE id=? AND revoked_at IS NULL", (who.token_id,)).fetchone()
    ):
        # Again under a write's lock: a device revoked since the request began writes nothing.
        raise Problem("identity", "Invalid credential", 401)
    if who.via_token and who.token_id and who.scope != skill_devices.SCOPE:
        # Again under a write's lock: a personal or OAuth token revoked or expired since the request began writes nothing.
        if not c.execute(
            "SELECT 1 FROM human_tokens WHERE id=? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at='' OR expires_at>?)",
            (who.token_id, H.now()),
        ).fetchone():
            raise Problem("identity", "Invalid credential", 401)
    if who.role in ("owner", "human"):
        if not H.human(c, H.actor_id(who.actor)):
            raise Problem("identity", "Unknown person", 401)
        barred = standing(c, H.actor_id(who.actor))
        # The owner can always sign in: nobody turns the owner's sign-in off (backend/access.py edit_person).
        if barred == "left":
            raise Problem("identity", "This person has left the company", 403)
        if barred == "off" and not (who.role == "owner" and _still_owner(c, who)):
            raise Problem("identity", "Sign-in is off for this account. Ask an admin to turn it on", 403)
        if who.confirmed and who.action_id:
            # Atomic fence under the write lock: a confirmed card that expired, reconciled, or lost ownership
            # can NEVER commit a late in-flight write.
            if who.role == "owner" and not _still_owner(c, who):
                raise Problem("forbidden", "Ownership changed; this confirmed action is no longer valid", 403)
            card = c.execute(
                "SELECT status, confirm_hash, running_since FROM assistant_actions WHERE id=? AND owner=?",
                (who.action_id, who.actor),
            ).fetchone()
            if (
                not card
                or card["status"] != "running"
                or not card["confirm_hash"]
                or (who.confirm_hash and not hmac.compare_digest(card["confirm_hash"], who.confirm_hash))
                or str(card["running_since"] or "") < H.shift(H.now(), seconds=-120)
            ):
                raise Problem("assistant_action", "That confirmed action is no longer running", 409)
        return
    if who.role == "guest":
        from . import visibility

        if not visibility.guest_email(who.actor):
            raise Problem("identity", "Invalid guest principal", 401)
        return
    if who.role == "bot" and who.agent:
        record = c.execute("SELECT revoked_at FROM agents WHERE bot=?", (H.actor_id(who.actor),)).fetchone()
        if not record or record["revoked_at"]:
            raise Problem("revoked", "Agent credential is revoked or unknown", 401)
        state = (H.bot(c, H.actor_id(who.actor)) or {}).get("state")
        if state == "archived":
            # A stable code the connector recognises; `bot` lets Health say the agent is still reporting in.
            raise Problem(
                "bot_archived",
                "This agent is archived. Restore it in Settings > Agents, or revoke its credential",
                409,
                extra={"bot": H.actor_id(who.actor)},
            )
        if state != "active":
            raise Problem(
                "paused",
                "This bot is " + str(state or "unknown") + ", not active; a person changes that in Settings",
                409,
            )
        return
    # The base table only: every runner and bot request asks this, and the view adds the large readiness document.
    runner = read_cache.one(c, "SELECT token_hash FROM runners WHERE id=? AND revoked_at IS NULL", (who.runner_id,))
    from .compute_pool import REVOKING

    if not runner or runner["token_hash"].startswith(REVOKING):
        raise Problem("revoked", "Runner credential is revoked or unknown", 401)
    if who.role == "bot":
        row = c.execute(
            "SELECT a.*, x.runner_id AS assigned_runner, x.generation AS assigned_generation "
            "FROM attempts a JOIN assignments x ON x.bot=a.bot_id WHERE a.id=?",
            (who.attempt_id,),
        ).fetchone()
        if (
            not row
            or row["state"] not in ("leased", "running")
            or row["lease_until"] <= H.now()
            or row["assigned_runner"] != who.runner_id
            or row["assigned_generation"] != row["generation"]
            or H.bot(c, row["bot_id"])["state"] != "active"
        ):
            raise Problem("stale_lease", "Execution ownership expired; stop work and reconnect", 409)


def above(parents, me, slug):
    """Whether the bot `me` is above `slug` in the `reports_to` chain; `parents` is {bot: reports_to}."""
    from . import org_chain

    return org_chain.bot_above(parents, me, slug)


def _own_ask_to_a_person(who, row):
    """A bot's own question to a person: reachable from whichever run it is in.

    A turn is granted the conversations its attempt was handed, which for a scheduled routine is
    that routine's task and nothing else. So a routine had no way to ask a person anything --
    `tico question ask ben` came back "outside the current execution context" -- and the bots that run
    entirely on routines fell back to `tico task create --owner ben`. That put questions on a
    person's task list in a shape nobody wanted, and made them clear the human-item lint first:
    a bot could spend several attempts getting one title past it, to file something
    that was a question the whole time.

    An ask conversation is two participants, one of them human, and no task. Granting a bot its
    own exposes no chat history -- that is the `chat` kind, and it stays scoped to the run.
    """
    if row.get("kind") != "ask" or row.get("task_id"):
        return False
    participants = row.get("participants") or []
    people = [p for p in participants if H.is_human(p)]
    return len(participants) == 2 and len(people) == 1 and who.actor in participants


def reader_sql(c, actor):
    """SQL over a tasks row: `actor` is on its reader list (`readers`), by name or through a group it is in. The twin
    of hubdb.task_reader."""
    names = A.qlist(H.reader_names(c, actor))
    return (
        f"(readers IS NOT NULL AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(readers) THEN readers END) "
        f"WHERE value IN {names}))"
    )


def followed_credential_admins(c, owner_email, admins):
    """The credential administrators when the server names none (TICO_CREDENTIAL_ADMINS unset): the owner and the
    Admins, or the owner alone when the owner's rule "Admins store credentials" is off. `Auth.sync_access` adopts this
    for each request; `credential_admins` gives it to work that runs outside one."""
    admins = sorted(admins) if team_rules.load(c)["admin_credentials"] else []
    return tuple(dict.fromkeys(e for e in (owner_email, *admins) if e))


def credential_admins(c, settings):
    """The credential administrators in force for work outside a request (a worker, a timer with no sign-in): the
    server's own list when it names one, else `followed_credential_admins` of the stored owner and Admins, so a
    transfer counts here as it does in `Auth.sync_access`, never the owner the settings were started with."""
    from . import access

    if not getattr(settings, "credential_admins_follow_owner", False):
        return tuple(settings.credential_admins)
    owner = access.load_owner(c, settings)["email"]
    return followed_credential_admins(c, owner, access.load_access(c, settings)["admins"])


def assignee_sql(actor):
    """The tasks whose assignee is `actor`, as a visibility clause (Auth.task_sql). Their ids are read once per
    statement from tasks_assignee, so a list keeps its covering index (tasks_queue_cover) instead of reading every row
    for the column. `tasks.id`: a caller joins tables of its own that have an `id` too (health._aged_pr_checks). A
    snapshot of a task as it was has no such live row: `as_of_assignee` answers the clause from the snapshot's own."""
    return f"tasks.id IN (SELECT id FROM tasks WHERE assignee_id={A.q(actor)})"


_ASSIGNEE_CLAUSE = re.compile(r"tasks\.id IN \(SELECT id FROM tasks WHERE assignee_id=('(?:[^']|'')*')\)")


def as_of_assignee(visible_sql, assignee):
    """`visible_sql` (Auth.task_sql) for a task whose assignee was `assignee`: each person's assignee clause in it,
    whoever's rule it came from (the reader's own, a person an Assistant lease reads as, a sponsor), becomes true or
    false for that assignee instead of reading the live table (task_reads._could_read)."""
    mine = A.q(assignee) if assignee else None
    return _ASSIGNEE_CLAUSE.sub(lambda found: "1" if found.group(1) == mine else "0", visible_sql)


def no_write(slug):
    """The words for a teammate who may see a bot but not send it requests: the 403 of every send, and the warning on an
    @mention that reaches no agent for it (threads.mentions)."""
    return f"You can see {slug} but not send it requests. Ask the person who runs it for Write access."


class Auth:
    def __init__(self, store):
        self.store = store
        self.settings = store.settings
        acl_path = self.settings.registry_dir / "hub-access.yaml"
        self.acl = yaml.safe_load(acl_path.read_text()) if acl_path.exists() else {}
        self.bot_admins = set()
        self.allowed_emails, self.allowed_domains = set(), set()
        self.retired_emails = set()
        self.owner_email = self.settings.owner_email
        self._owner_id = ""
        self._access_seen = None
        self._access_lock = threading.Lock()
        self._credential_followed = None
        self._local_sessions: dict[str, tuple[str, float]] = {}
        self._local_token_cache: tuple[str, int, int, int, int, int, int, str] | None = None
        self.proxy = identity_proxy.build(self.settings, store)

    @classmethod
    def read_policy(cls, c):
        """The database's read rules for native gates without a web server or sign-in settings."""

        def build():
            from . import access, teammate_access

            policy = cls.__new__(cls)
            policy.bot_admins = set(access.owner_and_admin_emails(c))
            # Native reads use the same stored built-in bot set as teammate access.
            policy.system_bot = lambda slug: slug in teammate_access._system_bots(c)
            return policy

        return read_cache.value(c, ("native_read_policy",), build, shared=True)

    def adopted(self, c):
        """Whether the owner and access list in force are the ones `c` reads: a read snapshot begun after sync_access
        may already see a newer transfer or list (visuals._snapshot)."""
        from . import row_clock

        return row_clock.access_rows(c) == self._access_seen

    def sync_access(self, c):
        """Adopt the stored owner and access list. One indexed read per request keeps a transfer
        or a list change effective at once, with no restart. Serialized and published only after
        all role fields are updated so concurrent threads never observe stale owner/admin roles."""
        from . import access, row_clock

        rows = row_clock.access_rows(c)
        if rows == self._access_seen:
            return
        lock = getattr(self, "_access_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._access_lock = lock
        with lock:
            rows = row_clock.access_rows(c)
            if rows == self._access_seen:
                return
            owner = access.load_owner(c, self.settings)
            lists = access.load_access(c, self.settings)
            self.owner_email = owner["email"]
            self._owner_id = ""
            self.bot_admins = set(lists["admins"])
            self.allowed_emails, self.allowed_domains = set(lists["allowed"]), set(lists["allowed_domains"])
            self.retired_emails = set(access.retired_emails(c))
            # Everything that still reads the settings sees the owner in force.
            previous, self.settings.owner_email = self.settings.owner_email, self.owner_email
            # Unless the server names its own list (TICO_CREDENTIAL_ADMINS), the credential administrators are the owner
            # and the Admins; the owner's rule "Admins store credentials" off leaves the vault to the owner alone.
            if getattr(self.settings, "credential_admins_follow_owner", False):
                expected = (
                    self._credential_followed
                    if self._credential_followed is not None
                    else ((previous,) if previous else ())
                )
                if tuple(self.settings.credential_admins) == expected:
                    self._credential_followed = followed_credential_admins(c, self.owner_email, lists["admins"])
                    self.settings.credential_admins = self._credential_followed
            # Publish the watermark LAST so no concurrent reader skips the refresh before role fields are visible.
            self._access_seen = rows

    def admits(self, email):
        email = str(email or "").strip().lower()
        return bool(
            email and "@" in email and (email in self.allowed_emails or email.rsplit("@", 1)[1] in self.allowed_domains)
        )

    def warm(self):
        """Fetch the proxy's signing keys once at startup, so no person's request waits for them."""
        from . import owner_link

        if owner_link.break_glass(self.settings):
            try:
                # The hosted owner's break-glass link, first: an issuer that is down must not keep it out.
                owner_link.place_first(self.settings, self.store)
            except Exception:
                logging.getLogger("tico.auth").exception("the owner sign-in link could not be put in place")
        if self.settings.setup_handoff_hash:
            from . import setup_handoff

            try:
                setup_handoff.place_first(self.settings, self.store)
            except Exception:
                logging.getLogger("tico.auth").exception("the setup handoff could not be put in place")
        with contextlib.suppress(Exception):  # the first sign-in fetches them instead
            if self.proxy:
                self.proxy.warm()
        from . import people_mirror

        people_mirror.start(self)  # a Tico account sign-in keeps its install's list on the account (no-op otherwise)

    def owner_id(self, c):
        """The roster id of this environment's owner. One process serves one company, so the
        lookup is kept once it succeeds; an empty roster is retried on the next request."""
        if not self._owner_id and self.owner_email:
            row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (self.owner_email,)).fetchone()
            self._owner_id = row["id"] if row else ""
        return self._owner_id

    def sign_in_name(self, headers):
        """The display name the identity proxy vouched for on this request, or "" (a proxy that sends none)."""
        name = getattr(self.proxy, "display_name", None)
        try:
            return name(headers) if name else ""
        except Problem:
            return ""

    def owner_identity(self, c: Any) -> Identity:
        pid = self.owner_id(c)
        if not pid:
            raise Problem(
                "identity",
                "The owner of this environment (" + (self.owner_email or "unset") + ") is not on the people roster",
                403,
            )
        return Identity("human:" + pid, "owner", email=self.owner_email)

    def local_token(self):
        """The loopback session secret, or "" when local sign-in is not configured."""
        path = self.settings.local_owner_token_file
        if not path:
            return ""
        try:
            st = path.stat()
        except OSError:
            self._local_token_cache = None
            raise Problem("identity", "The local sign-in token file is missing or unreadable", 500) from None
        if stat.S_IMODE(st.st_mode) & 0o077:
            self._local_token_cache = None
            raise Problem(
                "identity", "The local sign-in token file must be readable only by its owner (chmod 600)", 500
            )
        key = (str(path), st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode, st.st_ctime_ns, st.st_dev)
        cached = self._local_token_cache
        if cached is not None and cached[:7] == key:
            return cached[7]
        try:
            token = path.read_text().strip()
        except OSError:
            self._local_token_cache = None
            raise Problem("identity", "The local sign-in token file is missing or unreadable", 500) from None
        self._local_token_cache = (*key, token)
        return token

    def local_owner(self, token):
        """Whether `token` matches the loopback owner token file (bearer auth or `/api/v2/local-signin` exchange)."""
        expected = self.local_token()
        return bool(expected and token and hmac.compare_digest(expected, str(token)))

    def local_cookie(self):
        """This install's own session cookie name: the bare name plus a short hash of its environment id,
        public URL and local secret, so two installs on one browser never share or clear each other's."""
        try:
            secret = self.local_token()
        except Problem:
            secret = ""
        seed = "|".join((self.settings.environment_id, self.settings.public_url, secret))
        return LOCAL_COOKIE + "_" + hashlib.sha256(seed.encode()).hexdigest()[:8]

    def mint_local_session(self, token: str) -> str:
        """Mint an independent local browser session cookie value (distinct from the raw bearer secret — Guard S4/B1)."""
        if self.settings.proxy_kind or self.proxy:
            raise Problem("identity", "Local sign-in is disabled when an identity proxy is configured", 403)
        if not self.local_owner(token):
            raise Problem("identity", "This local sign-in link is not valid", 401)
        now = time.time()
        self._local_sessions = {k: v for k, v in self._local_sessions.items() if v[1] > now}
        session = "tico_ls_" + secrets.token_urlsafe(32)
        expires = now + LOCAL_COOKIE_DAYS * 86400
        self._local_sessions[digest(session)] = (digest(str(token)), expires)
        return session

    def revoke_local_session(self, jar) -> None:
        for val in (jar.get(self.local_cookie(), ""), jar.get(LOCAL_COOKIE, "")):
            if val:
                self._local_sessions.pop(digest(val), None)

    def local_session(self, jar):
        """Whether `jar` carries a server-minted local browser session cookie (NEVER accepts the raw bearer secret)."""
        if self.settings.proxy_kind or self.proxy:
            return ""
        expected = self.local_token()
        if not expected:
            return ""
        expected_hash = digest(expected)
        now = time.time()
        for val in (jar.get(self.local_cookie(), ""), jar.get(LOCAL_COOKIE, "")):
            if not val or not str(val).startswith("tico_ls_"):
                continue
            rec = self._local_sessions.get(digest(str(val)))
            if rec and rec[1] > now and hmac.compare_digest(rec[0], expected_hash):
                return str(val)
        return ""

    def identity_from_local_owner_token(self, c, token):
        """Admit a configured local-only bearer when no identity proxy is in use.

        For self-hosted / loopback installs without an identity proxy: set
        TICO_LOCAL_OWNER_EMAIL and TICO_LOCAL_OWNER_TOKEN (at least 32 characters).
        The bearer maps to the roster human with that email; role is owner only when
        the email matches this environment's owner.
        """
        if self.settings.proxy_kind:
            return None
        email = (self.settings.local_owner_email or "").strip().lower()
        expected = self.settings.local_owner_token or ""
        if not email or len(expected) < 32:
            return None
        if not token or len(token) != len(expected) or not hmac.compare_digest(expected, token):
            return None
        row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
        if not row:
            raise Problem("identity", "This account is not on the " + self.settings.app_name + " roster", 403)
        role = "owner" if email and email == self.owner_email else "human"
        return Identity("human:" + row["id"], role, email=email, local_bearer=True)

    def identity_from_personal_token(self, c, token):
        """The person behind a personal API token, or None when no live token has this hash.

        A revoked or expired token is refused exactly like an unknown one. Tokens issued to
        external agents carry the person's identity for MCP, with separate provenance.
        """
        row = c.execute(
            "SELECT t.id,t.label,t.last_used_at,t.expires_at,t.revoked_at,h.id AS human,h.email "
            "FROM human_tokens t JOIN humans h ON h.id=t.human WHERE t.token_hash=?",
            (digest(token),),
        ).fetchone()
        if not row or row["revoked_at"] or (row["expires_at"] and row["expires_at"] <= H.now()):
            return None
        now = H.now()
        # last_used is a hint for the token list, not part of the decision: a script in a loop
        # should not write a row per request, and a locked database must not refuse a read.
        if not row["last_used_at"] or row["last_used_at"] < H.shift(now, seconds=-60):
            touch(c, "UPDATE human_tokens SET last_used_at=? WHERE id=?", (now, row["id"]))
        email = str(row["email"] or "").lower()
        role = "owner" if email and email == self.owner_email else "human"
        agent_token = is_agent_token(c, row["id"])
        return Identity(
            "human:" + row["human"],
            role,
            email=email,
            via_token=True,
            direct_human=not agent_token,
            agent_token=agent_token,
            token_label=str(row["label"] or ""),
            token_id=row["id"],
        )

    def identity_from_service_key(self, c, token, path, method):
        """Another system's service key (backend/service_keys.py), on the routes of its scope.

        It is no person and no bot: anywhere else it is refused here, before any route could take
        its unfamiliar role for one with more reach. A revoked key is refused like an unknown one."""
        row = c.execute(
            "SELECT id,label,last_used_at,revoked_at,scope,made_with_token FROM service_keys WHERE key_hash=?",
            (digest(token),),
        ).fetchone()
        if not row or row["revoked_at"] or service_keys.token_ended(c, row["made_with_token"]):
            raise Problem("identity", "Invalid credential", 401)
        if not service_keys.allowed(row["scope"], method, path):
            raise Problem("forbidden", service_keys.refusal(row["scope"]), 403)
        now = H.now()
        if not row["last_used_at"] or row["last_used_at"] < H.shift(now, seconds=-60):
            touch(c, "UPDATE service_keys SET last_used_at=? WHERE id=?", (now, row["id"]))
        return Identity("service:" + row["id"], "service", token_label=str(row["label"]), scope=row["scope"] or "tasks")

    def identity_from_skills_device(self, c, token, path, method):
        """A person's skills helper (backend/skill_devices.py): that person, on the skills routes it needs and nowhere
        else. A revoked token is refused like an unknown one; so is a person who left or whose sign-in is off."""
        row = c.execute(
            "SELECT d.id,d.label,d.person_id,d.revoked_at,d.last_seen_at,h.email FROM skill_devices d "
            "JOIN humans h ON h.id=d.person_id WHERE d.token_hash=?",
            (digest(token),),
        ).fetchone()
        if not row or row["revoked_at"]:
            raise Problem("identity", "Invalid credential", 401)
        if not skill_devices.allowed(method, path):
            raise Problem("forbidden", skill_devices.REFUSAL, 403)
        email = str(row["email"] or "").lower()
        role = "owner" if email and email == self.owner_email else "human"
        barred = standing(c, row["person_id"])
        if barred == "left" or (barred == "off" and role != "owner"):
            raise Problem("identity", "Invalid credential", 401)
        now = H.now()
        if not row["last_seen_at"] or row["last_seen_at"] < H.shift(now, seconds=-60):
            touch(c, "UPDATE skill_devices SET last_seen_at=? WHERE id=?", (now, row["id"]))
        return Identity(
            "human:" + row["person_id"],
            role,
            email=email,
            via_token=True,
            token_label=str(row["label"] or "Skills helper"),
            token_id=row["id"],
            scope=skill_devices.SCOPE,
        )

    def runner_receipt_principal(self, c, who, aid, *, burst_complete=False):
        """Read a runner's saved receipt as its original principal, even after the lease ends."""
        from . import task_privacy as privacy

        if who.role != "runner" or not aid:
            return who
        attempt = c.execute(
            "SELECT a.* FROM attempts a JOIN assignments x ON x.bot=a.bot_id "
            "JOIN bots b ON b.id=a.bot_id WHERE a.id=? AND a.runner_id=? "
            "AND ((x.runner_id=? AND x.generation=a.generation AND b.state='active') OR "
            "(? AND a.settled_at IS NOT NULL AND b.state<>'archived' AND json_extract(a.wake,'$.burst')=1))",
            (aid, who.runner_id, who.runner_id, burst_complete),
        ).fetchone()
        if not attempt:
            raise Problem("privacy", "This execution is no longer assigned to this computer", 403)
        principal = Identity("bot:" + attempt["bot_id"], "bot", runner_id=who.runner_id, attempt_id=aid)
        if attempt["acting_person"]:
            person = self.chat_person(c, attempt["acting_person"], attempt["bot_id"], aid, who.runner_id)
            if person is None:
                raise Problem("privacy", "The person can no longer run this page request", 403)
            principal = replace(person, task_actor="")
        # As the run reads (task_privacy.actor: a run of the shared Assistant by its scope, rooms.run_scope, so a run
        # whose person may no longer sign in has no receipt either).
        gone = principal.actor == H.assistant_actor(c) and rooms.run_scope(c, aid)[0] == "gone"
        if gone or not privacy.attempt_readable(c, privacy.actor(principal), aid):
            raise Problem("privacy", "This execution is no longer available", 403)
        if attempt["acting_person"]:
            for task_id in privacy.attempt_tasks(c, aid):
                self.task(c, principal, task_id)
        return principal

    def assistant_principal(self, c, attempt):
        """The person an assistant chat turn acts for, as that person and nobody more, or None.

        Only a turn the person started themselves in their own Assistant room counts: the message that queued the job
        came from the room's owner through /api/v2/assistant/messages (the only door that sets the `assistant`
        reference), by hand or with their personal token (rooms.assistant_turn_person), or the Assistant's voice session in a call in that room that is theirs alone. Any other turn of the
        assistant bot (a Slack route, a meeting delivery, a group call, a routine) stays the bot's own.

        Everyone's chat is the Assistant, the owner's too (backend/assistant.py)."""
        # Only a live lease: a token kept from a finished turn means nothing (validate_identity says the
        # same for the plain bot identity; this repeats it where the token turns into a person).
        room_key = rooms.ASSISTANT_ROOM if attempt["bot_id"] == self.settings.assistant_bot else None
        if (
            not room_key
            or attempt["state"] not in ("leased", "running")
            or str(attempt["lease_until"] or "") <= H.now()
        ):
            return None
        row = c.execute(
            "SELECT m.conversation_id,m.sender_id,m.recipient_id,m.refs,m.deleted_at FROM jobs j "
            "JOIN messages m ON m.id=j.message_id WHERE j.id=?",
            (attempt["job_id"],),
        ).fetchone()
        # The person's own message in their room or a sub-thread of it: the one rule (rooms.assistant_turn_person).
        owner = rooms.assistant_turn_person(c, row, "bot:" + attempt["bot_id"]) if row else ""
        if not owner:
            # The Assistant's voice session in a call in the person's own Assistant chat that is theirs alone, pinned
            # to them at its claim (rooms.pin_call_lease): their own chat by voice, while the call still qualifies
            # (rooms.call_person, checked on every request), so nobody else in it is ever heard with their rights.
            person = rooms.pinned_person(c, attempt["id"])
            if not person or rooms.call_person(c, attempt["job_id"]) != person:
                return None
            return self.chat_person(c, person, attempt["bot_id"], attempt["id"], attempt["runner_id"])
        person = self.chat_person(c, owner, attempt["bot_id"], attempt["id"], attempt["runner_id"])
        refs = H._json(row["refs"], {}) or {}
        if person and isinstance(refs.get("make_page"), dict) and not refs.get("via"):
            # The page request acts with the person's full rights; the attempt still identifies its Assistant.
            return replace(person, task_actor="")
        return person

    def routine_person(self, c, attempt):
        """The person a turn of their own message routine acts as on their own mail (backend/routine_principal.py), or
        None. Every condition is checked on each request: the shared Assistant's live lease, its task tied by Tico to
        a routine that person still owns (`binding`), and the person still able to sign in (`chat_person`). Its
        `via` is "assistant_routine", never the chat's "assistant", so nothing a chat turn may do follows from it."""
        return self._routine(c, attempt)[0]

    def _routine(self, c, attempt):
        """(`routine_person`, the routine that started the turn), or (None, "")."""
        if (
            attempt["bot_id"] != self.settings.assistant_bot
            or attempt["state"] not in ("leased", "running")
            or str(attempt["lease_until"] or "") <= H.now()
        ):
            return None, ""
        pid, automation = routine_principal.binding(c, attempt["task_id"])
        if not pid:
            return None, ""
        person = self.chat_person(c, H.human_actor(pid), attempt["bot_id"], attempt["id"], attempt["runner_id"])
        return (replace(person, via=routine_principal.VIA), automation) if person else (None, "")

    def chat_person(self, c, owner_actor, bot, attempt_id="", runner_id=""):
        """The person a turn of their chat bot (`bot`: the Assistant) acts as, with their rights and nobody more, or
        None: a person who is gone or suspended, or a bot that is not the Assistant."""
        if not str(owner_actor or "").startswith("human:") or bot != self.settings.assistant_bot:
            return None
        human = H.human(c, H.actor_id(owner_actor))
        if not human or standing(c, human["id"]):
            return None
        email = str(human.get("email") or "").lower()
        owner = bool(email) and email == self.owner_email
        return Identity(
            owner_actor,
            "owner" if owner else "human",
            email=email,
            via_token=True,
            token_label=self.settings.assistant_name,
            via="assistant",
            task_actor="bot:" + bot,
            attempt_id=attempt_id,
            runner_id=runner_id,
        )

    def _routine_mail(self, c, attempt, path, method):
        """A routine turn's request on the mail family: its person (`routine_person`) on the routes it may use, 403 on
        the rest. Outside it, its person only on its own reads (`routine_principal.reads`: their learned lines and the
        routine that started it). Anywhere else, or for a turn that is not a person's bound routine, None: the bot's
        own identity."""
        mail = routine_principal.in_scope(path)
        if not mail and not routine_principal.may_read(method, path):
            return None
        person, automation = self._routine(c, attempt)
        if person and mail:
            routine_principal.gate(method, path)
            return person
        return person if person and routine_principal.reads(method, path, automation) else None

    def authenticate(self, headers, path="", method=""):
        bearer = headers.get("authorization", "")
        token = bearer[7:] if bearer.startswith("Bearer ") else ""
        action = headers.get("x-tico-assistant-action", "")
        if token.startswith("tico_st_") and getattr(self.proxy, "sessions", False):
            # Guard S4 session policy: `tico_st_` is an interactive OIDC browser session token backed by the
            # `oidc_sessions` cookie table (backend/oidc.py), used by the frontend SPA when cross-origin fetch
            # cannot attach SameSite cookies. It retains interactive browser session rights, unlike personal API
            # tokens (`via_token=True`) and local owner bearer tokens (`local_bearer=True`).
            headers = {"cookie": self.proxy.cookie + "=" + token[len("tico_st_") :]}
            token = ""
        live_runner = False
        with self.store.read() as c:
            self.sync_access(c)
            if token in self.settings.test_identities:
                who = self.settings.test_identities[token]
            elif token and self.local_owner(token):
                who = replace(self.owner_identity(c), local_bearer=True)
            elif token and (who := self.identity_from_local_owner_token(c, token)):
                pass
            elif token.startswith(service_keys.PREFIX):
                who = self.identity_from_service_key(c, token, path, method)
            elif token.startswith(skill_devices.PREFIX):
                who = self.identity_from_skills_device(c, token, path, method)
            elif token.startswith(app_view.TOKEN_PREFIX):
                who = app_view.identity(c, token)
                if path:  # a stream's re-check passes no path; it was gated when it opened
                    app_view.gate(path, method)
            elif token.startswith("tico_sa_"):
                who = _support_sessions.identity(c, token, self.settings)
            elif token.startswith(personal_tokens.PREFIX):
                who = self.identity_from_personal_token(c, token)
                if not who:
                    raise Problem("identity", "Invalid credential", 401)
            elif token:
                row = c.execute(
                    "SELECT id FROM runners WHERE token_hash=? AND revoked_at IS NULL", (digest(token),)
                ).fetchone()
                agent = (
                    None
                    if row
                    else c.execute(
                        "SELECT bot,harness FROM agents WHERE token_hash=? AND revoked_at IS NULL", (digest(token),)
                    ).fetchone()
                )
                if row:
                    who = Identity("runner:" + row["id"], "runner", runner_id=row["id"])
                    live_runner = True
                elif agent:
                    who = Identity("bot:" + agent["bot"], "bot", agent=agent["harness"])
                else:
                    attempt = c.execute("SELECT * FROM attempts WHERE token_hash=?", (digest(token),)).fetchone()
                    if attempt:
                        who = Identity(
                            "bot:" + attempt["bot_id"], "bot", runner_id=attempt["runner_id"], attempt_id=attempt["id"]
                        )
                        # The runner's lease calls and credential fetch stay the bot's; the
                        # assistant's tools otherwise act as the person it works for. Older
                        # runners fetch the bot's credentials before acknowledging start.
                        own_credentials = method == "GET" and path == "/api/v2/credential-runtime"
                        if path and not own_credentials and not path.startswith(("/api/v2/attempts/", "/api/v2/jobs/")):
                            validate_identity(c, who)
                            person = self.assistant_principal(c, attempt)
                            if (
                                not person
                                and attempt["bot_id"] == self.settings.assistant_bot
                                and rooms.run_scope(c, attempt["id"])[0] == "gone"
                            ):
                                # A turn for someone who may no longer sign in acts for nobody, never as the shared
                                # Assistant with its own wider rights.
                                raise Problem("identity", "The person this turn works for may no longer sign in", 403)
                            who = person or self._routine_mail(c, attempt, path, method) or who
                    elif not (who := self.identity_from_personal_token(c, token)):
                        raise Problem("identity", "Invalid credential", 401)
            elif self.local_session(cookies(headers)):
                # Guard S4/B1: local loopback sessions are minted from the same static file secret accepted as a
                # bearer credential (`/api/v2/local-signin?token=<secret>`), so they MUST NOT elevate to
                # `direct_human=True` — only an independent interactive identity-proxy browser session does.
                who = self.owner_identity(c)
            else:
                if self.proxy and getattr(self.proxy, "sessions", False):
                    email = self.proxy.email(headers, c)
                else:
                    email = self.proxy.email(headers) if self.proxy else None
                if email is None:
                    # The UI's fetch layer follows `sign_in` to the built-in login page.
                    extra = (
                        {"sign_in": self.proxy.sign_in_path}
                        if self.proxy and self.proxy.name == "oidc"
                        else {"sign_in": "/auth/owner-link"}
                        if self.proxy and self.proxy.name == "owner-link"
                        else None
                    )
                    raise Problem("identity", "Sign in to " + self.settings.app_name, 401, extra=extra)
                # A signed assertion without an email (a Cloudflare service token) would otherwise
                # match a roster entry that has none, and "" is also an unset owner email.
                if not email:
                    raise Problem("identity", "This sign-in carries no email address", 401)
                row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
                # The owner's old address after an email change joins no one: it would be a second owner-to-be.
                if not row and email in self.retired_emails:
                    raise self.retired()
                if not row and self.admits(email):
                    row = self.join(email)
                # The people roster is the approved internal-user list; the allow list adds to it.
                if not row:
                    raise Problem("identity", "This account is not on the " + self.settings.app_name + " roster", 403)
                who = Identity(
                    "human:" + row["id"],
                    "owner" if email == self.owner_email else "human",
                    email=email,
                    via_proxy=True,
                    direct_human=True,
                )
            # A runner found by its token's hash is not revoked, and a hex hash never carries the REVOKING prefix.
            if not live_runner:
                validate_identity(c, who)
            from . import relationship_runs

            if who.actor == relationship_runs.ACTOR:
                relationship_runs.gate(c, self, who, path, method)
            if who.support:
                _support_sessions.gate(who, path, method)
            if who.role == "guest" and path and not path.startswith(("/api/v2/live-meetings", "/api/v2/meetings")):
                raise Problem("forbidden", "Guest access is scoped strictly to Meetings", 403)
            if action:
                # The person's own confirmation requires its short-lived secret for the exact method and path
                # stored on the card (or a step of a bulk card).
                aid, _, secret = action.partition(".")
                raw_step = headers.get("x-tico-assistant-step", "").strip()
                step_idx: int | None = None
                if raw_step:
                    if not raw_step.isdigit():
                        raise Problem("assistant_action", "That assistant action is not being confirmed", 403)
                    step_idx = int(raw_step)
                from .assistant import covers, own_click, person_tap, signed_in_person as tap_session

                row = c.execute(
                    "SELECT method,path,body,confirm_hash,running_since,proposer,delegation_origin FROM assistant_actions "
                    "WHERE id=? AND owner=? AND status='running'",
                    (aid, who.actor),
                ).fetchone()
                secret_hash = digest(secret) if secret else ""
                if (
                    not who.is_person_self()
                    or not secret
                    or not row
                    or not row["confirm_hash"]
                    or not hmac.compare_digest(row["confirm_hash"], secret_hash)
                    or not covers(row, method, path, step=step_idx)
                    or str(row["running_since"] or "") < H.shift(H.now(), seconds=-120)
                ):
                    raise Problem("assistant_action", "That assistant action is not being confirmed", 403)
                # Live-recheck caller authority right before running the confirmed action (never trust stale session state).
                who = self.fresh_identity(c, who)
                if step_idx is None and own_click(dict(row), path):
                    # A comment's card for what only the person does themselves (backend/comment_cards.py OWN): the
                    # server made it from their own comment, it is theirs alone, and this is their own click on it in
                    # their own session (checked above), so the route sees exactly that and checks it as such. The
                    # Assistant's card for what only they do signed in (assistant.person_tap) runs only from that
                    # signed-in session: never a personal token.
                    if person_tap(dict(row), path) and not tap_session(who):
                        raise Problem("assistant_action", "That assistant action is not being confirmed", 403)
                    return replace(who, confirmed=True, action_id=aid, confirm_hash=secret_hash)
                # Recorded via whoever proposed it (the Assistant, Agent Ops for what a person asked it for, or a page's
                # owner bot for a page chat's card: backend/page_chat_cards.py).
                who = replace(
                    who,
                    via=(
                        row["proposer"]
                        if row["proposer"] in ("assistant", "botops")
                        else "page_chat"
                        if str(row["proposer"] or "").startswith("page:")
                        else "assistant"
                    ),
                    confirmed=True,
                    action_id=aid,
                    direct_human=False,
                    confirm_hash=secret_hash,
                    action_step=step_idx,
                )
            return who

    def join(self, email):
        """The allow list admitted this verified address: add them to the roster as a person. Decided again from the
        stored lists under the write lock, since an owner email change that committed after this request read them
        retires the old address and takes it off the lists. Returns the row, or None when no longer admitted."""
        from . import access

        with self.store.transaction() as c:
            row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
            if row:
                return {"id": row["id"]}
            if email in access.retired_emails(c):
                raise self.retired()
            if not access.admitted(access.load_access(c, self.settings), email):
                return None
            return {"id": access.join_on_sign_in(c, email)}

    def retired(self):
        return Problem(
            "identity",
            "This address no longer signs in to "
            + self.settings.app_name
            + ". Sign in with your new address, or ask the owner to add this one",
            403,
        )

    # ------------------------------------------------------------------ per-bot access
    # See, Read and Write are decided here and nowhere else (backend/bot_access.py has the stored
    # shape, docs/permissions.md the model). Always full, whatever the audiences say: the company
    # owner, the bot itself, a person above the bot on the org chart (`manages`), a bot
    # administrator for the bots run under their own identity (the rule that lets them change
    # the bot's settings, `SettingsAdmin._manager`), and, for a bot caller, a bot above it in
    # the `reports_to` chain. Every other credential (a runner) keeps the reach it always had.
    FULL = {"see": True, "read": True, "write": True}

    def system_bot(self, slug):
        """The built-in bots (the Assistant, Agent Ops, the Librarian, the Health Monitor, the General
        Manager, the Finance Owner, the Rules Owner, the Design Owner, the Updates Owner, the Automations Owner, the Tools Owner, the Loop Agent): they act for the whole company, so only the company owner changes them. Admins
        manage every other bot."""
        return slug in (
            self.settings.assistant_bot,
            "assistant",
            "botops",
            "librarian",
            "health-monitor",
            "general-manager",
            "finance-owner",
            H.RULES_OWNER,
            H.DESIGN_OWNER,
            "updates-owner",
            "automations-owner",
            H.TOOLS_OWNER,
            H.RELATIONSHIP_WORKER,
            H.LOOP_AGENT,
        )

    def bot_manager(self, c, who, slug, operator=None, config: Any = False):
        """Whether this person may manage the bot: the one "can manage this bot" rule (docs/permissions.md).
        The owner, an Admin, one of the bot's owners (its creator and any co-owner, and its operator),
        or a person above it on the org chart. A built-in bot is the owner's alone. `config`: the bot's bot_config
        row (owner_id and bot_owners), or None for none, when the caller read every bot's already."""
        if who.role == "owner":
            return True
        if who.role != "human" or self.system_bot(slug):
            return False
        if self.bot_admin(who):
            return True
        row = (
            read_cache.value(
                c, ("bot_configs_by_bot",), lambda: {r["bot"]: r for r in read_cache.configs(c)}, shared=True
            ).get(slug)
            if config is False
            else config
        )
        pid = H.actor_id(who.actor)
        if row and (row["owner_id"] == pid or pid in A.owner_ids(row["bot_owners"])):
            return True
        return self.manages(c, who, "bot", slug)

    def gives_access(self, c, who, slug):
        """The team rule `bot_owners_give_access`: whether this person may give the bot access, and take it away, because
        they manage it (`bot_manager`). What they may give is the callers' to check: repositories in use
        (repositories.owner_gives), tools they can see (tool_access). Never for a built-in bot, and never for the bot
        itself acting with their rights."""
        from . import tool_access

        return (
            who.role == "human"
            and not who.support
            and not self.system_bot(slug)
            and team_rules.load(c)["bot_owners_give_access"]
            and tool_access.acting_agent(who, c) != "bot:" + slug
            and self.bot_manager(c, who, slug)
        )

    def bot_above(self, c, who, slug):
        """Whether the caller is a bot's own run that sits above this bot in the `reports_to` chain: a manager bot,
        or one above its manager. It already has full access to the bot (`bot_accesses`); this is for the few reads
        that check the caller's kind before access, like a bot's routines. Never true for a run acting for someone."""
        if who.role != "bot" or who.via or not str(who.actor).startswith("bot:"):
            return False
        me = H.actor_id(who.actor)
        parents = {r["bot"]: r["reports_to"] or "" for r in read_cache.configs(c)}
        seen, parent = {slug}, parents.get(slug, "")
        while parent and parent not in seen:
            if parent == me:
                return True
            seen.add(parent)
            parent = parents.get(parent, "")
        return False

    def agent_ops_manages(self, c, who, slug):
        """Agent Ops in its own run (the daily update, or a routine only the owner wrote: `agent_ops_act.own_run`) manages
        every bot that is not built in: its tools, repositories, contact and Instructions, not its people, status,
        credentials or deletion (`SettingsAdmin.update_bot` keeps the definition to its contact). A run a person or
        a bot asked for keeps that requester's rights, so Agent Ops never lends this to anyone. The team rule
        `agent_ops_manages_bots` turns it off."""
        if (
            who.actor != "bot:botops"
            or who.role != "bot"
            or who.via
            or self.system_bot(slug)
            or not team_rules.load(c)["agent_ops_manages_bots"]
        ):
            return False
        from . import agent_ops_act

        return agent_ops_act.own_run(c, self, who.attempt_id)

    def report_manager(self, c, who, slug, scope):
        """Whether this bot's own run manages `slug` for `scope` as its manager: `slug` is a direct report (its raw
        `reports_to` names the caller, so a report's report does not count), the caller is not `slug` itself, and it is
        not a built-in bot. `scope` is one of report_managers.SCOPES. Both switches must be on (report_managers.manages).
        Never true for a person, for Agent Ops acting for one, or for any delegated identity: the change is the bot's own."""
        if (
            scope not in report_managers.SCOPES
            or who.role != "bot"
            or who.via
            or who.via_token
            or who.support
            or not str(who.actor).startswith("bot:")
            or self.system_bot(slug)
        ):
            return False
        me = H.actor_id(who.actor)
        rows = read_cache.configs(c, (slug,))
        row = rows[0] if rows else None
        if not row or me == slug:
            return False
        declared = json.loads(row["config"]) if row["config"] else {}
        parent = row["reports_to"] or (declared or {}).get("reports_to") or ""
        return parent == me and report_managers.manages(c, me)

    def report_lifecycle(self, c, who, slug, op, parent=""):
        """Whether Agent Ops, acting for a manager bot on its own ask, may `op` (create, archive or restore) `slug` as that
        manager's direct report. `who` is that acting identity: the manager's actor with `via` "botops", which only
        Agent Ops' ask makes (app.py `manager_asker`). The manager's own token has no `via` and never passes. For a create,
        `parent` is the new bot's `reports_to`, which must be the manager; for the others, `slug` must report to it now.
        Both switches must be on (report_managers.manages). Never for a person, for a built-in bot, or for a support session."""
        if (
            op not in report_managers.LIFECYCLE_OPS
            or who.role != "bot"
            or who.via != "botops"
            or who.via_token
            or who.support
            or not str(who.actor).startswith("bot:")
            or self.system_bot(slug)
        ):
            return False
        me = H.actor_id(who.actor)
        if op == "create":
            if H.actor_id(parent) != me:
                return False
        else:
            rows = read_cache.configs(c, (slug,))
            row = rows[0] if rows else None
            if not row:
                return False
            declared = json.loads(row["config"]) if row["config"] else {}
            if H.actor_id(row["reports_to"] or declared.get("reports_to") or "") != me:
                return False
        return report_managers.manages(c, me)

    def member_bot(self, c, slug, row=None, creators=None):
        """Whether a member (not an owner or an Admin) created this bot: those go only on computers that
        accept members' bots. A bot with no recorded creator is the company's. `row` is the bot's
        bot_config row when read already; `creators` ({created_by: answer}) keeps the answer per creator
        across many bots in one request."""
        row = row or c.execute("SELECT created_by FROM bot_config WHERE bot=?", (slug,)).fetchone()
        if not row or not row["created_by"] or not str(row["created_by"]).startswith("human:"):
            return False
        if creators is not None and row["created_by"] in creators:
            return creators[row["created_by"]]
        try:
            member = self.company_role(self.identity_for_actor(c, row["created_by"])) == "member"
        except Problem:
            member = True
        if creators is not None:
            creators[row["created_by"]] = member
        return member

    def company_role(self, who):
        """`owner`, `admin` or `member`: what the person is to the company."""
        return "owner" if who.role == "owner" else "admin" if self.bot_admin(who) else "member"

    def bot_accesses(self, c, who, slugs=None):
        """{slug: {see, read, write}} for this caller, for `slugs` (default every bot with a
        configuration). One pass, so a list answers with the same rules as a single check. The rules live in
        backend/teammate_access.py, which decides people and groups the same way."""
        from . import teammate_access

        admin = self.bot_admin(who) if who.role == "human" else None
        return teammate_access.bot_levels(c, who, slugs, admin=admin, auth=self)

    def bot_access(self, c, who, slug):
        """`{see, read, write}` for this caller on one bot. A slug with no configuration is Open."""
        return self.bot_accesses(c, who, [slug])[slug]

    def person_can(self, c, actor, slug, level):
        """Whether the person `human:<id>` holds `level` on the bot: for a room's members, not a request."""
        try:
            who = self.identity_for_actor(c, actor)
        except Problem:
            return False
        return self.bot_access(c, who, slug)[level]

    def visible_bot(self, c, who, slug):
        return self.bot_access(c, who, slug)["see"]

    def require(self, c, who, slug, level, missing="Bot not found"):
        """Refuse unless the caller has `level` on the bot: 404 when they cannot even see it, 403
        `forbidden` naming what is missing when they can. The one gate every route uses."""
        access = self.bot_access(c, who, slug)
        if not access["see"]:
            raise Problem("not_found", missing, 404)
        if not access[level]:
            raise Problem(
                "forbidden",
                {
                    "read": f"You can see {slug} but not read its activity. Ask the person who runs it for Read access.",
                    "write": no_write(slug),
                }[level],
                403,
            )
        return access

    def require_see(self, c, who, slug, missing="Bot not found"):
        return self.require(c, who, slug, "see", missing)

    def require_read(self, c, who, slug, missing="Bot not found"):
        return self.require(c, who, slug, "read", missing)

    def require_write(self, c, who, slug, missing="Bot not found"):
        return self.require(c, who, slug, "write", missing)

    def unreadable_bots(self, c, who):
        """The slugs whose activity this caller may not read: tasks that involve one are hidden
        from them unless they are a party to the task."""
        if who.role == "owner" or who.role not in ("human", "bot"):
            return set()
        return {slug for slug, level in self.bot_accesses(c, who).items() if not level["read"]}

    @staticmethod
    def task_snapshot(c):
        # A detail response must not mix pre-revocation authorization with later private comments/files.
        if not c.in_transaction:
            c.execute('BEGIN')
            return True
        return False

    def task_sql(self, c, who, delegations="task_delegations", unreadable=None):
        """Company tasks respect bot activity controls; private tasks also admit checked meeting participants.

        Type-wide work, task ancestry and delegation never widen private visibility.
        `delegations` stays accepted for compatibility with the guarded SQL caller; the rule reads nothing of it.
        Worked out once a snapshot: one request asks for it many times over. The owner and Admins are in the key, since
        another request's access change replaces them on this same Auth (sync_access).
        """
        self.task_snapshot(c)
        fenced = None if unreadable is None else frozenset(unreadable)
        key = (
            "task_sql",
            self,
            getattr(self, "owner_email", ""),
            frozenset(self.bot_admins),
            who,
            fenced,
        )
        return read_cache.value(c, key, lambda: self._task_sql(c, who, fenced), shared=True)

    def _task_sql(self, c, who, unreadable):
        if who.role not in ("owner", "human", "bot"):
            return "0"
        from . import relationship_runs

        if who.actor == relationship_runs.ACTOR:
            bound = self.relationship_scope(c, who)
            if not bound:
                return "0"
            sponsor = self.task_sql(c, self.identity_for_actor(c, bound.sponsor))
            return f"({sponsor}) AND ({relationship_runs.task_sql(c, bound)})"
        hidden = ["bot:" + slug for slug in sorted(self.unreadable_bots(c, who) if unreadable is None else unreadable)]
        company = "coalesce(private,1)=0"
        if hidden:
            from .task_rights import subjects

            parties, fenced = A.qlist(sorted(subjects(c, who.actor))), A.qlist(hidden)
            # An unassigned company task has no owner to hide.
            company = (
                f"({company} AND (owner_id IN {parties} OR requester_id IN {parties} "
                f"OR NOT (coalesce(owner_id,'') IN {fenced} OR coalesce(requester_id,'') IN {fenced})))"
            )
        # Guard S4: non-direct-human credentials never receive reporting-line chain inheritance on private tasks.
        # Full org-chain access (human & bot reports + Owner/Admin) flows exclusively through `task_chain_sql`.
        me = A.q(who.actor)
        from . import channel_hooks, visibility

        calls = channel_hooks.calls()

        def any_of(*rules):
            return " OR ".join(rule for rule in rules if rule and rule != "0") or "0"

        # A private task's readers (hubdb.task_reader: by name or through a group) read it as its two parties do.
        chain_sql = visibility.task_chain_sql(c, visibility.viewer_for(c, self, who))
        private = "coalesce(private,1)<>0"
        if chain_sql != "1":
            private_reader = any_of(
                reader_sql(c, who.actor),
                calls.participant_access_sql(c, me),
                calls.follow_up_reader_sql(c, who.actor),
                chain_sql,
            )
            private = f"({private} AND ({private_reader}))"
        # A person assignee reads the task as its requester does (hubdb.task_private_readable); an agent assignee gains
        # nothing, and nor does anyone's manager.
        assignee = assignee_sql(who.actor) if H.is_human(who.actor) else ""
        # The company's tasks first: most rows are settled by that one column.
        audience = "(" + any_of(company, assignee, f"owner_id={me}", f"requester_id={me}", private) + ")"
        if who.attempt_id and H.assistant_actor(c) in (who.actor, who.task_actor):
            # One Assistant serves everyone, in either form of its lease (its own run, or a person's own chat as them),
            # by the same rule as hubdb.task_private_readable (rooms.run_scope): in a person's own chat it reads the
            # private tasks they read, by their own rule; a routine turn its own task alone; a run whose person may no
            # longer sign in nothing at all; a run for nobody no private task.
            kind, value = rooms.run_scope(c, who.attempt_id)
            if kind == "gone":
                return "0"
            theirs = "0"
            if kind == "person":
                try:
                    theirs = self.task_sql(c, self.identity_for_actor(c, value))
                except Problem:
                    return "0"  # gone since: nothing
            elif kind == "task":
                theirs = f"id={A.q(value)}"
            audience = (
                f"((coalesce(private,1)=0 AND {audience}) OR (coalesce(private,1)<>0 AND ({theirs})))"
                if who.actor == H.assistant_actor(c)
                # A person's chat form: she and the run both read it (task_privacy.principals_read).
                else f"(({audience}) AND (coalesce(private,1)=0 OR ({theirs})))"
            )
        elif who.actor == H.assistant_actor(c) and not who.agent:
            # The Assistant outside any run and not a signed-in agent (an automation's Only if, a background read) is
            # for nobody in particular: it reads no private task, never everyone's private Assistant tasks at once.
            audience = f"(coalesce(private,1)=0 AND {audience})"
        elif who.task_actor:
            actor = A.q(who.task_actor)
            from .task_asks import FILED_FOR_SQL, assistant_for

            # The person's own Assistant also reads the tasks filed for the OKs asked of her (task_asks.assistant_reads_own_ok).
            own_oks = (
                "id IN (" + FILED_FOR_SQL.replace("?", me) + ")" if assistant_for(c, who.actor, who.task_actor) else ""
            )
            # A person assignee reads it as its requester does, whichever of the two they are here.
            carried_assignee = assignee_sql(who.task_actor) if H.is_human(who.task_actor) else ""
            carried = any_of(
                "coalesce(private,1)=0",
                carried_assignee,
                f"owner_id={actor}",
                f"requester_id={actor}",
                reader_sql(c, who.task_actor),
                calls.participant_access_sql(c, actor),
                calls.follow_up_reader_sql(c, who.task_actor),
                own_oks,
            )
            audience += f" AND ({carried})"
        from . import counsel

        denied = counsel.denied_page_copies(c, self.run_viewer(c, who), self)
        if denied:
            audience += " AND id NOT IN " + A.qlist(sorted(denied))
        return audience

    def operator(self, c, who, bot):
        row = read_cache.one(c, OPERATOR_SQL, (bot,))
        return bool(
            row
            and (
                who.role == "owner"
                or who.role == "human"
                and not self.system_bot(bot)
                and who.actor == "human:" + row["owner_id"]
            )
        )

    def manages(self, c, who, kind, ident):
        """The owner, or a person above this person or bot on the org chart (backend/people.py
        `manages`). The one rule behind editing a profile, a bot, or a place in the chart."""
        if who.role == "owner":
            return True
        if who.role != "human":
            return False
        from . import views

        # Pages ask this once per bot, so it reads the snapshot's roster, entries and archived bots as they are (people
        # `manages` only reads them): copying them per call was most of a non-admin's time on the people pages.
        archived = H.archived_bots(c)
        roster, entries = views.roster(c, shared=True), views.entries(c, shared=True)
        return P.manages(H.actor_id(who.actor), kind, ident, roster, entries, archived, True)

    def people_above(self, c, slug):
        """The people above this bot on the org chart, nearest first, as actors: whom `manages` says yes to."""
        from . import org_chain, views

        above = org_chain.ancestors(
            "bot:" + slug,
            views.roster(c, shared=True),
            views.entries(c, shared=True),
            H.archived_bots(c),
            bare_people=True,
        )
        return [actor for actor in above if actor.startswith("human:")]

    def bot_admin(self, who):
        """Whether a person may administer bots assigned to their own operator identity. Tico support with app access
        reads as an admin does (backend/modules/support/support_access.py limits what it writes)."""
        return who.role == "owner" or (
            who.role == "human" and (who.support == "app" or who.email.lower() in self.bot_admins)
        )

    def identity_for_actor(self, c: Any, actor: str) -> Identity:
        """Rebuild a human identity for deferred work without elevating its permissions."""
        human = H.human(c, H.actor_id(actor)) if str(actor).startswith("human:") else None
        if not human or standing(c, human["id"]):
            raise Problem("identity", "The person who requested this change is no longer on the roster", 403)
        email = str(human.get("email") or "").lower()
        role = "owner" if email and email == self.owner_email else "human"
        return Identity(actor, role, email=email)

    def fresh_identity(self, c: Any, who: Identity) -> Identity:
        """`who` with its owner role read directly from the active transaction `c`, for an owner or admin check
        under a write's lock: a transfer or a demotion committed since the request authenticated takes effect at once
        (bot_admin reads the lists this synced). A person who left is refused, and one whose sign-in is off unless they
        are the owner now: the same rule as validate_identity."""
        from . import access

        self.sync_access(c)
        if who.role not in ("owner", "human") or who.support:
            return who
        human = H.human(c, H.actor_id(who.actor)) if str(who.actor).startswith("human:") else None
        barred = standing(c, human["id"]) if human else "left"
        email = str((human or {}).get("email") or "").lower()
        live_owner = access.load_owner(c, self.settings)["email"]
        if not live_owner:
            # No owner is known here, so none was handed on: the role stays as signed in (validate_identity's rule).
            role = who.role
        else:
            role = "owner" if email and email == live_owner else "human"
        if barred == "left" or (barred and role != "owner"):
            raise Problem("identity", "The person who requested this change is no longer on the roster", 403)
        return replace(who, role=role, email=email)

    def domain(self, who):
        if who.role == "runner":
            raise Problem("identity", "Runner credentials cannot act as a human or bot", 403)

    def target(self, c, who, target, need="see"):
        """The actor a request names. `need` is the level the caller must hold on it when it is a
        bot: `see` to name it at all, `write` to send it something, `read` to look at its work."""
        self.domain(who)
        actor = H.resolve_actor(c, target)
        if not actor and (why := H.recruiting(c, target)):
            raise Problem("recruiting", why, 409)
        if not actor or actor == H.TICO_ACTOR:
            raise Problem("not_found", "Unknown recipient", 404)
        if actor.startswith("bot:"):
            self.require(c, who, H.actor_id(actor), need, missing="Unknown recipient")
        return actor

    def run_conversation(self, c, who, bot, message):
        """The conversation check for reading one of `bot`'s runs, started by `message`. A bot above `bot` in the
        `reports_to` chain also reads its reports' work: a run on a task or a routine, or one a bot asked for. A run
        a person started by chatting stays theirs, and peers and the bots above `bot` keep the conversation rule.
        The task fence (backend/task_privacy.py) still applies on top."""
        from .live_privacy import sources
        from .task_privacy import actor

        if not sources(c).message_readable(actor(who), message):
            raise Problem("not_found", "Turn not found", 404)
        if (
            who.role == "bot"
            and H.actor_id(who.actor) != bot
            and above({r["bot"]: r["reports_to"] or "" for r in read_cache.configs(c)}, H.actor_id(who.actor), bot)
        ):
            from . import task_privacy
            from . import threads

            thread = threads.thread_row(c, message["conversation_id"])
            root = threads.root_of(c, thread)
            if root and threads.audience_of(root) == "entity":
                self.conversation(c, who, message["conversation_id"])
                return

            try:
                if not str(message.get("sender_id") or "").startswith("human:") or task_privacy.message_tasks(
                    c, message, include_run=False
                ):
                    return
            except Problem:
                pass
        self.conversation(c, who, message["conversation_id"])

    def conversation(self, c: Any, who: Identity, conversation_id: str, *, write: bool = False) -> dict[str, Any]:
        """The conversation (thread) row, when `who` reads it; else 404, since an unreadable thread is never
        confirmed to exist. Who reads is C1 in backend/threads.py."""
        self.domain(who)
        row = H.conversation(c, conversation_id)
        if not row:
            raise Problem("not_found", "Conversation not found", 404)
        from . import threads, visibility
        from .live_privacy import sources

        tv = threads.Viewer(self, who)
        if threads.denial(c, tv, row) is not None:
            raise Problem("not_found", "Conversation not found", 404)
        index = sources(c)
        if write and (index.bound_conversation(conversation_id) or index.conversation(conversation_id)):
            raise Problem("forbidden", "Use live meeting chat for scoped meeting replies", 403)
        if threads.chain_only(c, tv, row):
            if write:
                raise Problem("forbidden", "You can read this conversation but not post in it", 403)
            root = threads.root_of(c, row) or row
            visibility.record_chain_read(
                getattr(self, "store", None),
                c,
                tv.vis(c),
                "thread:" + row["id"],
                target_owner=root.get("owner_id"),
            )
        return row

    def tico_principal(self, c, who):
        """The signed-in person represented by a private assistant execution."""
        name = self.settings.assistant_name
        if who.role in ("owner", "human"):
            return who
        if who.role != "bot" or who.actor != "bot:" + self.settings.assistant_bot:
            raise Problem("forbidden", "This endpoint is available only to people and " + name, 403)
        row = c.execute(
            "SELECT v.scope,v.owner_id,m.sender_id FROM attempts a "
            "JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
            "JOIN conversations v ON v.id=m.conversation_id WHERE a.id=?",
            (who.attempt_id,),
        ).fetchone()
        if not row or row["scope"] != rooms.PERSONAL:
            raise Problem("forbidden", "Fleet access requires a private " + name + " conversation", 403)
        actor = row["owner_id"]
        if not actor or not str(actor).startswith("human:"):
            raise Problem("forbidden", "This " + name + " turn is not acting for a signed-in person", 403)
        human = H.human(c, H.actor_id(actor))
        # Left or with sign-in off (standing): the turn acts for nobody.
        if not human or standing(c, human["id"]):
            raise Problem("forbidden", "The initiating person is no longer on the roster", 403)
        email = str(human.get("email") or "").lower()
        role = "owner" if email and email == self.owner_email else "human"
        return Identity(
            actor,
            role,
            email=email,
            task_actor=who.task_actor or who.actor,
            runner_id=who.runner_id,
            attempt_id=who.attempt_id,
            agent=who.agent,
            via=who.via,
        )

    def relationship_scope(self, c: Any, who: Identity) -> "relationship_runs.Scope | None":
        from . import relationship_runs

        if who.actor != relationship_runs.ACTOR or not who.attempt_id:
            return None
        self.task_snapshot(c)

        def checked():
            bound = relationship_runs.scope(c, who.attempt_id)
            return bound if relationship_runs.claimable(c, self, bound) else None

        return read_cache.value(c, ("relationship_read_scope", who.attempt_id), checked, shared=True)

    def run_viewer(self, c: Any, who: "Identity") -> "Identity":
        """Whom a lease of the shared Assistant reads as, in either form (its own run, or a person's own chat as them):
        the person whose own chat it is (rooms.run_scope), by their own rights; nobody (NOBODY: reads nothing, never the
        Assistant itself) when that person is gone. Anyone else reads as themselves."""
        from . import relationship_runs

        if who.actor == relationship_runs.ACTOR:
            return who if self.relationship_scope(c, who) else NOBODY
        if not (who.attempt_id and H.assistant_actor(c) in (who.actor, who.task_actor)):
            return who
        kind, person = rooms.run_scope(c, who.attempt_id)
        if kind == "gone":
            return NOBODY
        if kind != "person":
            return who
        try:
            return self.identity_for_actor(c, person)
        except Problem:
            return NOBODY

    def task_row(self, c, who, row, *, fresh=True, audit=True):
        if fresh and self.task_snapshot(c) and row:
            row = H.task(c, row["id"])
        self.domain(who)
        if not row:
            raise Problem("not_found", "Task not found", 404)
        from . import counsel, relationship_runs, task_privacy, visibility

        if who.actor == relationship_runs.ACTOR:
            bound = self.relationship_scope(c, who)
            if not bound or not relationship_runs.task_matches(c, bound, row):
                raise Problem("not_found", "Task not found", 404)
            return self.task_row(c, self.identity_for_actor(c, bound.sponsor), row, audit=audit)

        copied = counsel.page_copies(c).get(row["id"])
        if (
            copied
            and (not copied["removed"] or copied["page"]["state"] == "deleted")
            and not counsel.page_copy_readable(c, copied, self.run_viewer(c, who), self)
        ):
            raise Problem("not_found", "Task not found", 404)
        # As the request reads (task_privacy.actor): a lease of the shared Assistant, in either form, as its run's person.
        principals = task_privacy.actor(who)
        if who.role not in ("owner", "human", "bot") or not task_privacy.principals_read(c, principals, row):
            raise Problem("not_found", "Task not found", 404)
        me = principals[0] if isinstance(principals, tuple) else principals
        participants = (row["owner_id"], row["requester_id"])
        # A person assignee, like a party, sees it whoever holds it (task_sql). A partial row (resolve_task's by number,
        # label or prefix) is checked against their assigned tasks.
        assigned = H.is_human(who.actor) and (
            who.actor == row["assignee_id"] if "assignee_id" in row else row["id"] in H.assigned_tasks(c, who.actor)
        )
        private = H.task_private(c, row)
        if (
            not assigned
            and not H.task_participant(c, who.actor, row)
            and not (private and H.task_private_readable(c, me, row))
        ):
            # A party to a task, or a private task's reader, always sees it; anyone else needs Read on every bot it
            # involves.
            bots = [H.actor_id(a) for a in participants if str(a).startswith("bot:")]
            for slug, level in self.bot_accesses(c, who, bots).items() if bots else ():
                if not level["see"]:
                    raise Problem("not_found", "Task not found", 404)
                if not level["read"]:
                    raise Problem("forbidden", f"This task involves {slug}, whose activity you cannot read", 403)
        if audit and private and visibility.is_direct_human(who) and not H.task_private_readable(c, who.actor, row):
            visibility.record_chain_read(
                getattr(self, "store", None),
                c,
                visibility.viewer_for(c, self, who),
                "task:" + row["id"],
                target_owner=row.get("owner_id") or row.get("requester_id"),
            )
        return row

    def task(self, c, who, task_id, *, tags=True):
        """The task row when `who` reads it, else a refusal. `tags=False`: an access check that reads no tags."""
        self.task_snapshot(c)
        return self.task_row(c, who, H.task(c, task_id) if tags else H.task_untagged(c, task_id))

    def resolve_task(self, c, who, ident, visible=None, *, suggest=True):
        """The full task id for what a caller typed: the id itself, a unique prefix of at least
        TASK_PREFIX_MIN characters, a task's number (`#18945`, or `18945`: a shell drops a word that
        starts with `#`, and digits too few to be a prefix can only be a number), or a refusal. Models
        copy a long UUID imperfectly, so an ambiguous prefix lists its candidates and a near miss is
        only suggested, never used. Only tasks `visible` (default: what this caller may read) are
        matched, so a refusal never names a task the caller cannot see."""
        self.task_snapshot(c)
        if not isinstance(ident, str) or not ident.strip():
            return ident
        ident = ident.strip()
        if H.task_untagged(c, ident):
            return ident  # the caller's permission is auth.task's to decide, as before
        self.domain(who)
        visible = visible or self.task_sql(c, who)

        def readable(rows):
            found = []
            for row in rows:
                try:
                    self.task_row(c, who, row, audit=False)
                except Problem:
                    continue
                found.append(row)
            return found

        number = re.fullmatch(r"#?(\d{1,18})", ident)
        if number and (ident[0] == "#" or len(ident) < TASK_PREFIX_MIN):
            rows = readable(
                H._rows(
                    c.execute(
                        "SELECT id,title,owner_id,requester_id,assignee_id,live_meeting_id FROM tasks "
                        "WHERE number=? AND (" + visible + ")",
                        (int(number.group(1)),),
                    )
                )
            )
            if rows:
                return rows[0]["id"]
            raise Problem("not_found", "No task %s" % ident, 404)

        # A task's label (`D18450`, or `D-18450`): the prefix it was made with and its number, wherever it is now.
        label = re.fullmatch(r"([A-Za-z]{1,2})-?(\d{1,18})", ident)
        if label:
            rows = readable(
                H._rows(
                    c.execute(
                        "SELECT id,title,owner_id,requester_id,assignee_id,live_meeting_id FROM tasks "
                        "WHERE number=? AND upper(COALESCE(prefix, "
                        "(SELECT p.prefix FROM pipelines p WHERE p.id = tasks.pipeline_id), ''))=? AND ("
                        + visible
                        + ")",
                        (int(label.group(2)), label.group(1).upper()),
                    )
                )
            )
            if rows:
                return rows[0]["id"]

        def _audit_disclosed(disclosed_rows):
            if not (who.direct_human and disclosed_rows):
                return
            from . import visibility

            entries = [
                ("task:" + r["id"], r.get("owner_id") or r.get("requester_id"))
                for r in disclosed_rows
                if visibility.task_chain_only(c, self, who, r)
            ]
            if entries:
                visibility.record_chain_reads(self.store, c, visibility.viewer_for(c, self, who), entries)

        if TASK_PREFIX_MIN <= len(ident) < 36 and "\x00" not in ident:
            # A literal GLOB prefix lets SQLite seek the binary id index. Ordering by
            # +created_at keeps it from walking the creation index until 50 matches.
            prefix = ident.lower().translate(str.maketrans({"*": "[*]", "?": "[?]", "[": "[[]"}))
            rows = readable(
                H._rows(
                    c.execute(
                        "SELECT id,title,owner_id,requester_id,assignee_id,live_meeting_id FROM tasks "
                        "WHERE id GLOB ? AND (" + visible + ") "
                        "ORDER BY +created_at LIMIT 50",
                        (prefix + "*",),
                    )
                )
            )
            if len(rows) == 1:
                return rows[0]["id"]
            if rows:
                shown = rows[:10]
                _audit_disclosed(shown)
                raise Problem(
                    "ambiguous_id",
                    "Task id %s matches %d tasks: %s. Use more characters of the id."
                    % (
                        ident,
                        len(rows),
                        "; ".join("%s (%s)" % (r["id"][:TASK_PREFIX_MIN], r["title"]) for r in shown),
                    ),
                    409,
                )
        if suggest and len(ident) >= 34:
            from . import row_clock

            typed = ident.lower()
            lo, hi = len(typed) - 2, len(typed) + 2
            p0, p1, p2 = typed[:12], typed[12:24], typed[24:]
            split = bool(p0 and p1 and p2)
            task_ids, _ = row_clock.refs(c)
            matched = {}
            for tid in task_ids:
                if not (lo <= len(tid) <= hi):
                    continue
                if split and p0 not in tid and p1 not in tid and p2 not in tid:
                    continue
                distance = _edit_distance(typed, tid, 2)
                if distance is not None:
                    matched[tid] = distance
            near = []
            if matched:
                fetched = []
                for part in H.chunks(sorted(matched)):
                    marks = ",".join("?" * len(part))
                    for row in H._rows(
                        c.execute(
                            # In table order, as the scan of every task gave them: the first three of a tie are named.
                            "SELECT rowid AS _rowid,id,title,owner_id,requester_id,assignee_id,live_meeting_id "
                            f"FROM tasks WHERE id IN ({marks}) AND ({visible}) ORDER BY rowid",
                            part,
                        )
                    ):
                        fetched.append(row)
                if len(matched) > 500:
                    fetched.sort(key=lambda r: r["_rowid"])
                for row in fetched:
                    row.pop("_rowid", None)
                    near.append((matched[row["id"]], row))
            if near:
                closest = min(d for d, _ in near)
                best = readable([row for d, row in near if d == closest])[:3]
                if best:
                    _audit_disclosed(best)
                    raise Problem(
                        "not_found",
                        "No task %s. Did you mean %s?"
                        % (ident, " or ".join("%s (%s)" % (r["id"], r["title"]) for r in best)),
                        404,
                    )
        raise Problem("not_found", "Task not found", 404)

    def fleet_task_sql(self, c, who):
        """Every task except those that involve a bot this caller may not read."""
        hidden = ["bot:" + slug for slug in sorted(self.unreadable_bots(c, who))]
        return ("NOT (owner_id IN %s OR requester_id IN %s)" % ((A.qlist(hidden),) * 2)) if hidden else "1"


def actor_reads_task(c, actor, row):
    """Whether an actor may read this task under every rule in Auth.task_row, using the stored read policy.
    With no transaction open, the read runs in a savepoint released at the end, so task_row's snapshot never leaves
    a BEGIN open on an autocommit connection."""
    from . import teammate_access

    opened = not c.in_transaction
    if opened:
        c.execute("SAVEPOINT actor_reads_task")
    try:
        policy = Auth.read_policy(c)
        if opened and row:
            row = H.task_untagged(c, row["id"])
        who = read_cache.value(c, ("task_read_identity", actor), lambda: teammate_access._viewer_for(c, actor))
        if who is None:
            return False
        policy.task_row(c, who, row)
    except Problem:
        return False
    finally:
        if opened:
            c.execute("RELEASE actor_reads_task")
    return True


def bot_reads_task(c, bot, row):
    return actor_reads_task(c, bot, row)
