"""Canonical viewer snapshot and surgical `acl_epoch` stamp for SQL-first visibility."""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import hubdb_core as H
from .. import org_chain
from .. import people as P
from .. import read_cache
from ..store import Problem

GUEST_PREFIX = "guest:"


class DirectHumanPrincipal(str):
    """A live browser-session human principal carried through `task_privacy.actor(who)`.

    Inherits from `str` so every plain-actor comparison keeps working, while preserving the
    Guard S4 provenance flag (`direct_human=True`) so low-level task/message checks know when
    org-chain / Owner / Admin No-Privacy-Sanctuary reads are allowed.
    """

    direct_human: bool = True
    role: str = "human"
    email: str = ""

    def __repr__(self) -> str:
        return f"DirectHumanPrincipal({str(self)!r}, role={self.role!r})"


def direct_human_principal(actor: str, *, role: str = "human", email: str = "") -> DirectHumanPrincipal:
    p = DirectHumanPrincipal(actor)
    p.direct_human = True
    p.role = role
    p.email = email
    return p


def is_direct_human(who: Any) -> bool:
    """Guard S4: True ONLY for live signed-in human browser sessions.

    Never true for bots, CLI/API personal tokens (`via_token`), service keys, delegated
    turns (`via`), app views (`view`), Tico Support (`support`), `identity_for_actor`,
    `run_viewer`, webhooks, or plain actor strings.
    """
    if isinstance(who, DirectHumanPrincipal):
        return bool(who.direct_human) and str(who).startswith("human:")
    if not getattr(who, "direct_human", False):
        return False
    role = str(getattr(who, "role", "") or "")
    actor = str(getattr(who, "actor", "") or "")
    if role not in ("owner", "human") or not actor.startswith("human:"):
        return False
    if (
        getattr(who, "via", "")
        or getattr(who, "via_token", False)
        or getattr(who, "support", "")
        or getattr(who, "view", "")
        or getattr(who, "scope", "")
        or getattr(who, "task_actor", "")
        or getattr(who, "agent", False)
        or getattr(who, "attempt_id", "")
    ):
        return False
    return True


def is_guest_actor(actor: Any) -> bool:
    """Whether `actor` is an external meeting guest (`guest:<email>`), scoped strictly to Meetings."""
    text = str(actor or "").strip()
    if not text.startswith(GUEST_PREFIX):
        return False
    addr = text[len(GUEST_PREFIX) :].strip()
    return bool(addr and "@" in addr)


def guest_email(actor: Any) -> str:
    """The normalized email of a `guest:<email>` actor, or `""`."""
    if not is_guest_actor(actor):
        return ""
    return str(actor).strip()[len(GUEST_PREFIX) :].strip().lower()


def acl_epoch(c: Any) -> int:
    """Current trigger-bumped ACL epoch counter (0 on databases predating the migration)."""
    try:
        row = c.execute("SELECT value FROM acl_epoch WHERE id=1").fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row[0]) if row else 0


def begin_cache_build(c: Any) -> int:
    """Stamp `acl_epoch` at the start of a cache build (`BeginCacheBuild` in PermissionsCore.tla)."""
    return acl_epoch(c)


class _OwnerOnly:
    """What C1 needs of an Auth when the caller has none: the owner's email, read from the database."""

    def __init__(self, c: Any) -> None:
        from .. import access

        try:
            self.owner_email = str((access._load_json(c, access.OWNER) or {}).get("email") or "").lower()
        except Exception:  # noqa: BLE001 - a bare hub database has no owner record
            self.owner_email = ""

    def identity_for_actor(self, c: Any, actor: Any) -> Any:
        from .. import teammate_access

        found = teammate_access._viewer_for(c, actor)
        if found is None:
            raise Problem("not_found", "Unknown person", 404)
        return found

    def bot_accesses(self, c: Any, who: Any, slugs: Any) -> Any:
        from .. import teammate_access

        return teammate_access.bot_levels(c, who, slugs)


class Viewer:
    """One reader for one request: the identity, its Auth and what deciding many threads (backend/threads.py C1) and
    chain reads (SQL-first visibility) for it reads once. Never kept across requests (a roster or access change must
    count at once). `threads.Viewer(auth, who)` reads through the connection each method is passed; the visibility
    properties read through the bound connection `c` (`viewer_for` / `vis` bind it)."""

    def __init__(self, auth: Any, who: Any, c: Any = None) -> None:
        self.c = c
        self.auth = auth
        self.who = who
        if isinstance(who, DirectHumanPrincipal):
            self.actor = str(who)
            self.role = who.role
            self.email = who.email.lower()
        elif isinstance(who, str):
            self.actor = who
            self.role = "guest" if is_guest_actor(who) else ("bot" if who.startswith("bot:") else "human")
            self.email = guest_email(who)
        else:
            self.actor = str(getattr(who, "actor", "") or "")
            self.role = str(getattr(who, "role", "") or "")
            self.email = str(getattr(who, "email", "") or "").strip().lower()
        self.direct_human: bool = is_direct_human(who)
        self._standing: bool | None = None
        self._admin: Any = None
        self._chain: list[str] | None = None
        self._org_subtree: frozenset[str] | None = None
        # What backend/threads.py works out once a request.
        self._hidden: Any = None
        self._shared: Any = None
        self._tasks: Any = None
        self._known: Any = None
        self._open_groups: Any = None
        self._backfill: Any = None
        self._many_deliveries: Any = None
        self._threads: dict[Any, Any] = {}
        self._legacy: dict[Any, Any] = {}
        # {thread id: whether a member}, while a sidebar page reads (`threads._prefetch_members`)
        self._members: dict[Any, Any] | None = None
        self._member_rows: dict[Any, Any] = {}  # {thread id: its member actors}, read once a request
        self._gone: bool | None = None  # a lease of the shared Assistant whose person may not sign in (`_gone_run`)

    def vis(self, c: Any) -> Viewer:
        """This viewer with its visibility properties reading through `c`."""
        self.c = c
        return self

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    @property
    def is_person(self) -> bool:
        return self.role in ("owner", "human")

    @property
    def is_bot(self) -> bool:
        return self.role == "bot"

    @property
    def is_guest(self) -> bool:
        return self.role == "guest" or is_guest_actor(self.actor)

    @property
    def runner_turn(self) -> bool:
        """A bot that is not an external agent reads by its attempt's grant (none without an attempt)."""
        return self.is_bot and not getattr(self.who, "agent", "")

    def in_good_standing(self, c: Any = None) -> bool:
        """A person who left, or whose sign-in is off (the owner's never is), reads nothing (auth.standing); a viewer
        that is not a person has no standing."""
        if self._standing is None:
            if not self.is_person:
                self._standing = False
            else:
                from ..auth import standing

                conn = c if c is not None else self.c
                barred = standing(conn, H.actor_id(self.actor)) if self.actor.startswith("human:") else ""
                self._standing = not (barred == "left" or (barred == "off" and not self.is_owner))
        return self._standing

    def admin(self, c: Any) -> Any:
        """The company owner or an Admin, as `teammate_access.is_admin` says."""
        if self._admin is None:
            from .. import teammate_access

            self._admin = teammate_access.is_admin(c, self.who, self.auth)
        return self._admin

    @property
    def is_admin(self) -> bool:
        # Note: Support has `support="app"` which `teammate_access.is_admin` treats as admin for support routes,
        # whereas `chain_all` below ALSO requires `self.direct_human` (Guard S4).
        if self.is_owner:
            return True
        return self.is_person and bool(self.admin(self.c))

    @property
    def chain_all(self) -> bool:
        """Guard S2 + S4 + S11: Owner or Admin with live browser session (`direct_human=True`)."""
        return self.direct_human and self.in_good_standing() and (self.is_owner or self.is_admin)

    def chain(self, c: Any) -> list[str]:
        """The groups the viewer is in: its own and every group above it on the org chart."""
        if self._chain is None:
            from .. import views

            roster = views.roster(c, shared=True)
            if self.is_bot:
                own = P.team_of(H.actor_id(self.actor), views.entries(c, shared=True), roster) or ""
            elif self.is_person:
                own = (P.person(H.actor_id(self.actor), roster) or {}).get("team") or ""
            else:
                own = ""
            self._chain = list(P.group_chain(own, roster) or ([own] if own else []))
        return self._chain

    @property
    def groups(self) -> tuple[str, ...]:
        """The viewer's group and every group above it on the org chart."""
        return tuple(self.chain(self.c))

    @property
    def org_subtree(self) -> frozenset[str]:
        """Active humans (`hidden=0`) and active bots below this viewer via `org_chain.subtree`.

        Guard S4: empty unless `self.direct_human` and `self.in_good_standing()`.
        Guard S11: `org_chain.subtree` excludes departed (`hidden=1`) humans, so former managers
        never gain chain reads over departed reports' private items.
        """
        if self._org_subtree is None:
            if not (self.direct_human and self.in_good_standing()):
                self._org_subtree = frozenset()
            else:
                self._org_subtree = read_cache.value(
                    self.c,
                    ("visibility_org_subtree", self.actor),
                    lambda: frozenset(org_chain.subtree(self.c, self.actor)),
                    shared=True,
                )
        return self._org_subtree

    def chain_reason(self) -> str:
        if self.is_owner:
            return "owner"
        if self.is_admin:
            return "admin"
        return "org_chain"

    # --------------------------------------------------------------------------- what backend/threads.py asks
    def auth_or_db(self, c: Any) -> Any:
        return self.auth if self.auth is not None else _OwnerOnly(c)

    def open_groups(self, c: Any) -> Any:
        """Groups whose Read visibility is `Everyone` (aligned with `team` threads)."""
        if self._open_groups is None:
            from .. import teammate_access

            self._open_groups = teammate_access.open_group_ids(c)
        return self._open_groups

    def member_names(self, c: Any) -> list[str]:
        """The `thread_members.actor` values that name this viewer: itself and its groups."""
        return [self.actor] + ["group:" + g for g in self.chain(c)]

    def known(self, c: Any) -> Any:
        """Which people a thread answer may name to this viewer (teammate_access.Known), asked once a request."""
        if self._known is None:
            from .. import teammate_access

            self._known = teammate_access.Known(c, self.who, self.auth)
        return self._known

    def hidden_read(self, c: Any) -> Any:
        """Every teammate whose Home this viewer may not read."""
        if self._hidden is None:
            from .. import teammate_access

            if not (self.is_person or self.is_bot):
                from .. import threads

                return set(teammate_access.all_actors(c)) | {"group:" + g for g in threads._group_ids(c)}
            self._hidden = teammate_access.hidden(c, self.who, "read", auth=self.auth)
        return self._hidden

    def can_read_home(self, c: Any, owner: Any) -> bool:
        if not owner or not (self.is_person or self.is_bot):
            return False
        if self._hidden is not None:
            return owner not in self._hidden
        from .. import teammate_access

        try:
            return teammate_access.can(c, self.who, "read", owner, auth=self.auth)
        except (ValueError, KeyError, Problem):
            return False

    def shared_slugs(self, c: Any, slugs: Any) -> set[Any]:
        """Of these bots, those whose legacy shared-room history this viewer reads (rooms.shared_member_bots)."""
        if not self.actor.startswith("human:"):
            return set()
        if self._shared is None:
            self._shared = {}
        wanted = [s for s in dict.fromkeys(slugs) if s not in self._shared]
        if wanted:
            from .. import rooms

            found = rooms.shared_member_bots(c, self.auth_or_db(c), self.actor, wanted)
            readable = set()
            if found:
                access = (
                    self.auth.bot_accesses(c, self.who, sorted(found))
                    if self.auth is not None
                    else _OwnerOnly(c).bot_accesses(c, self.who, sorted(found))
                )
                readable = {s for s in found if access.get(s, {}).get("read")}
            self._shared.update({s: s in readable for s in wanted})
        return {s for s in slugs if self._shared.get(s)}


def viewer_for(c: Any, auth: Any, who: Any) -> Viewer:
    """Return a canonical `Viewer` for `(c, auth, who)`: a `Viewer` already, bound to `c`."""
    if isinstance(who, Viewer):
        return who.vis(c)
    return Viewer(auth, who, c)
