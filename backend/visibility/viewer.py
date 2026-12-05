"""Canonical viewer snapshot and surgical `acl_epoch` stamp for SQL-first visibility."""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import hubdb_core as H
from .. import org_chain
from .. import people as P
from .. import read_cache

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


class Viewer:
    """Canonical per-request viewer snapshot shared by REST, SQL, SSE, and Needs-you."""

    def __init__(self, c: Any, auth: Any, who: Any) -> None:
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
        self._admin: bool | None = None
        self._groups: tuple[str, ...] | None = None
        self._org_subtree: frozenset[str] | None = None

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
    def in_good_standing(self) -> bool:
        if self._standing is None:
            if not self.is_person:
                self._standing = False
            else:
                from ..auth import standing

                barred = standing(self.c, H.actor_id(self.actor)) if self.actor.startswith("human:") else ""
                self._standing = not (barred == "left" or (barred == "off" and not self.is_owner))
        return self._standing

    @property
    def is_admin(self) -> bool:
        if self._admin is None:
            if self.is_owner:
                self._admin = True
            elif not self.is_person:
                self._admin = False
            else:
                from .. import teammate_access

                # Note: Support has `support="app"` which `teammate_access.is_admin` treats as admin for
                # support routes, whereas `chain_all` below ALSO requires `self.direct_human` (Guard S4).
                self._admin = bool(teammate_access.is_admin(self.c, self.who, self.auth))
        return self._admin

    @property
    def chain_all(self) -> bool:
        """Guard S2 + S4 + S11: Owner or Admin with live browser session (`direct_human=True`)."""
        return self.direct_human and self.in_good_standing and (self.is_owner or self.is_admin)

    @property
    def groups(self) -> tuple[str, ...]:
        """The viewer's group and every group above it on the org chart."""
        if self._groups is None:
            from .. import views

            roster = views.roster(self.c, shared=True)
            if self.is_bot:
                own = P.team_of(H.actor_id(self.actor), views.entries(self.c, shared=True), roster) or ""
            elif self.is_person:
                own = (P.person(H.actor_id(self.actor), roster) or {}).get("team") or ""
            else:
                own = ""
            self._groups = tuple(P.group_chain(own, roster) or ([own] if own else []))
        return self._groups

    @property
    def org_subtree(self) -> frozenset[str]:
        """Active humans (`hidden=0`) and active bots below this viewer via `org_chain.subtree`.

        Guard S4: empty unless `self.direct_human` and `self.in_good_standing`.
        Guard S11: `org_chain.subtree` excludes departed (`hidden=1`) humans, so former managers
        never gain chain reads over departed reports' private items.
        """
        if self._org_subtree is None:
            if not (self.direct_human and self.in_good_standing):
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


def viewer_for(c: Any, auth: Any, who: Any) -> Viewer:
    """Return a canonical `Viewer` for `(c, auth, who)`."""
    if isinstance(who, Viewer) and who.c is c:
        return who
    return Viewer(c, auth, who)
