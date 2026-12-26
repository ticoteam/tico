"""Who may use which mailbox: the one check every mail call goes through.

A mailbox (`mailboxes`, migration 0092) is one of:
- personal: linked to a person by their verified primary email (`person_id`), never by name;
- shared: no person; an admin made it shared;
- awaiting person: a personal row whose person has not joined (`person_id` NULL). It is private: nobody has access, and
  no grant on it counts, until its person joins (`link_person`) or an admin makes it shared.

A level is `read` or `read_write` (write = organize, draft, send). What a principal may do on a mailbox is the level it
holds, capped by the company's What Tico may do switches (backend/google_workspace.py `permissions`), and read only for
an address outside the company's domains.

Implicit levels, with no row:
- a person on their own personal mailbox (their own email, or the row linked to them): read_write;
- an admin (the owner included) on a shared inbox: read_write;
- a person's Assistant: exactly that person's access (backend/auth.py `assistant_principal` makes its turns that person);
- a turn of a person's own message routine (`via` "assistant_routine", backend/routine_principal.py): their own
  personal mailbox only, never a shared inbox or a grant, and never a send.
Everyone else needs an explicit `mailbox_accesses` row. Managers and admins get nothing automatic on a personal mailbox,
and the owner holds no bypass. Nobody reshares: only a personal mailbox's person, or an admin for a shared inbox, may
grant or revoke on it. A computer is nobody here: the server reads and acts on mail itself.
"""

import json
import sqlite3
from dataclasses import dataclass

from backend import channel_hooks, read_cache
from backend.routine_principal import VIA as ROUTINE_VIA
from backend.store import H, Problem

from . import mail_values

LEVELS = ("none", "read", "read_write")
GRANT_LEVELS = ("read", "read_write")
RANK = {level: n for n, level in enumerate(LEVELS)}
KINDS = ("personal", "shared")
CONNECTIONS = ("workspace", "personal")
STATUSES = ("active", "stopped")
GRANTEES = ("person", "bot")
PROVIDER = channel_hooks.MAILBOX_PROVIDER
MIGRATION = "migration"
# The person's Assistant, in their chat or on their routine's turn: it never changes who uses a mailbox.
ASSISTANT_VIAS = ("assistant", ROUTINE_VIA)


@dataclass(frozen=True)
class Principal:
    """Who is asking: a person (`id` their person id), a bot (`id` its bot id) or nobody. `own_only`: a person's
    routine turn, which holds their own personal mailbox and nothing else (backend/routine_principal.py)."""

    kind: str
    id: str = ""
    own_only: bool = False

    @property
    def ref(self):
        return f"{self.kind}:{self.id}" if self.id else self.kind


NOBODY = Principal("none")


def _addr(value):
    return str(value or "").strip().lower()


def principal(c, who):
    """The principal behind an auth Identity, an actor string (`person:<id>`, `human:<id>`, `bot:<id or slug>`) or a
    Principal. A person's Assistant arrives as that person already (backend/auth.py `assistant_principal`). A runner
    or a service key is nobody here."""
    if isinstance(who, Principal):
        return who
    if who is None:
        return NOBODY
    if isinstance(who, str):
        kind, _, ident = who.strip().partition(":")
        ident = ident.strip()
        if kind in ("person", "human") and ident:
            return Principal("person", ident)
        if kind == "bot" and ident:
            row = H.resolve_bot(c, ident)
            return Principal("bot", row["id"]) if row else NOBODY
        return NOBODY
    role = getattr(who, "role", "")
    actor = str(getattr(who, "actor", "") or "")
    if role in ("owner", "human") and actor.startswith("human:"):
        return Principal("person", H.actor_id(actor), own_only=getattr(who, "via", "") == ROUTINE_VIA)
    if role == "bot" and actor.startswith("bot:"):
        row = H.resolve_bot(c, H.actor_id(actor))
        return Principal("bot", row["id"]) if row else NOBODY
    return NOBODY


# ------------------------------------------------------------------------------------------------- what is known
class _Facts:
    """What one answer reads once: the roster, the admins, the company's domains and switches."""

    def __init__(self, c):
        from backend import access as A
        from backend import routines

        self.c = c
        # A page asks for every bot's mailboxes: the roster is normalised once a snapshot and only read here.
        self.roster = read_cache.value(c, ("mail_roster",), lambda: routines._roster(c), shared=True)
        self.people = {p["id"]: p for p in self.roster.get("people") or []}
        self.by_email = {}
        for person in self.roster.get("people") or []:
            email = _addr(person.get("email"))
            if email:
                self.by_email.setdefault(email, person)
        self.admins = set(A.owner_and_admin_emails(c))
        self.grants = None  # {(mailbox id, grantee type, grantee id): level}, set by a page that read every grant
        self._domains = None
        self._perms = None

    def person(self, pid):
        """A person on the team now: on the roster and not marked as left."""
        found = self.people.get(str(pid or ""))
        return found if found and not found.get("hidden") else None

    def is_admin(self, pid):
        person = self.person(pid)
        return bool(person) and _addr(person.get("email")) in self.admins

    @property
    def domains(self):
        if self._domains is None:
            self._domains = company_domains(self.c)
        return self._domains

    @property
    def perms(self):
        if self._perms is None:
            from backend import google_workspace

            self._perms = google_workspace.permissions(self.c)
        return self._perms


def company_domains(c):
    """The company's email domains: the ones allowed to sign in, else the owner's own company domain, else the domain
    named at first run plus the roster's company domains; the connected Google Workspace's domain always."""
    from backend import access as A

    stored = A._load_json(c, A.ACCESS) or {}
    out = list(A.domains(stored.get("allowed_domains")))
    if not out:
        domain = A.domain_of((A._load_json(c, A.OWNER) or {}).get("email"))
        if domain and domain not in A.PUBLIC_MAIL:
            out = [domain]
        else:
            named = _addr(((A._load_json(c, "onboarding") or {}).get("names") or {}).get("team_domain"))
            out = list(dict.fromkeys([*([named] if named else []), *A.roster_domains(c)]))
    try:
        from backend import google_workspace

        row = google_workspace.active(c)
    except sqlite3.OperationalError:
        row = None
    if row and row.get("domain"):
        out.append(_addr(row["domain"]))
    return list(dict.fromkeys(d for d in out if d))


def inside(address, domains):
    """Whether `address` is at one of the company's domains. With none known, every address counts as inside."""
    if not domains:
        return True
    return _addr(address).rpartition("@")[2] in set(domains)


def _row(c, address):
    try:
        found = c.execute("SELECT * FROM mailboxes WHERE address=?", (_addr(address),)).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(found) if found else None


def row_by_id(c, mailbox_id):
    try:
        found = c.execute("SELECT * FROM mailboxes WHERE id=?", (str(mailbox_id or ""),)).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(found) if found else None


def row_by_address(c, address):
    """The mailbox row for an address, or None. Reads only: nothing is made."""
    return _row(c, address)


def feeds_directory(c, row):
    """Whether this mailbox's mail feeds the Directory (backend/entities/ingest.py). It does unless its owner turned it
    off. A bot's inbox, a mailbox no person owns that a bot is granted on, always does."""
    if not row:
        return False
    if row.get("feeds_directory", 1):
        return True
    if row.get("person_id"):
        return False
    return (
        c.execute(
            "SELECT 1 FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type='bot' LIMIT 1", (row["id"],)
        ).fetchone()
        is not None
    )


def stopped(c):
    """The addresses an admin or their person stopped using in Tico: no computer syncs or acts for them."""
    try:
        return {row[0] for row in c.execute("SELECT address FROM mailboxes WHERE status='stopped'")}
    except sqlite3.OperationalError:
        return set()


def awaiting(row):
    """A personal mailbox whose person has not joined: private, nobody has access."""
    return bool(row) and row["kind"] == "personal" and not row.get("person_id")


def _granted(facts, row, kind, ident):
    if not row or awaiting(row):
        return "none"
    if facts.grants is not None:
        level = facts.grants.get((row["id"], kind, ident))
        return level if level in GRANT_LEVELS else "none"
    found = facts.c.execute(
        "SELECT level FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type=? AND grantee_id=?",
        (row["id"], kind, ident),
    ).fetchone()
    return found["level"] if found and found["level"] in GRANT_LEVELS else "none"


def _owns(row, address, pid, email):
    """Whether person `pid` (whose email is `email`) is the person of this mailbox."""
    if row is None:
        return bool(email) and _addr(address) == email
    if row["kind"] != "personal":
        return False
    return row.get("person_id") == pid


def _live_bot(c, bot_id):
    found = read_cache.one(c, "SELECT state FROM bots WHERE id=?", (bot_id,))  # asked for each of its mailboxes
    return bool(found) and found["state"] != "archived"


def _best(*levels):
    return max(levels, key=lambda level: RANK.get(level, 0))


def _level(facts, p, address, row):
    c = facts.c
    address = _addr(address)
    if not address or "@" not in address:
        return "none"
    if row and row["status"] != "active":
        return "none"
    if p.kind == "person":
        person = facts.person(p.id)
        if not person:
            return "none"
        email = _addr(person.get("email"))
        level = "none"
        if _owns(row, address, p.id, email):
            level = "read_write"
        elif p.own_only:
            return "none"  # a routine turn: no shared inbox and no grant counts
        elif row and row["kind"] == "shared" and email in facts.admins:
            level = "read_write"
        level = _best(level, _granted(facts, row, "person", p.id))
    elif p.kind == "bot":
        if not _live_bot(c, p.id):
            return "none"
        level = _granted(facts, row, "bot", p.id)
    else:
        return "none"
    if level == "read_write" and not inside(address, facts.domains):
        return "read"
    return level


# ---------------------------------------------------------------------------------------------------- contract
def level(c, who, mailbox_address):
    """ "none", "read" or "read_write": what `who` holds on this mailbox now."""
    p = principal(c, who)
    if p.kind == "none":
        return "none"
    return _level(_Facts(c), p, mailbox_address, _row(c, mailbox_address))


def _may(lvl, perms, own_only=False):
    rw = lvl == "read_write"
    return {
        "read": lvl != "none",
        "organize": rw and perms["organize_mail"],
        # A routine turn never sends: the routine's own Reply step does, through the send gate.
        "send": rw and perms["send_mail"] and not own_only,
        "change_calendar": rw and perms["change_calendar"] and not own_only,
        # A draft is written with the mail write scope, which Organize or Send turns on.
        "draft": rw and bool(perms["organize_mail"] or perms["send_mail"]),
    }


def may(c, who, mailbox_address):
    """{read, organize, send, change_calendar, draft}: the level capped by the company's What Tico may do."""
    p = principal(c, who)
    facts = _Facts(c)
    lvl = "none" if p.kind == "none" else _level(facts, p, mailbox_address, _row(c, mailbox_address))
    return _may(lvl, facts.perms, p.own_only)


def mailboxes_for(c, who, min_level="read"):
    """The mailboxes `who` holds at least `min_level` on: [{id, address, kind, person_id, level, may}], their own
    first, then by address. A person's own email counts as their personal mailbox before it has a row."""
    p = principal(c, who)
    if p.kind == "none":
        return []
    facts = _Facts(c)
    need = RANK.get(min_level, 1)
    candidates = {}

    def add(address, row=None):
        address = _addr(address)
        if address and "@" in address and address not in candidates:
            candidates[address] = row if row is not None else _row(c, address)

    try:
        if p.kind == "person":
            person = facts.person(p.id)
            if person:
                add(person.get("email"))
                for row in c.execute(
                    "SELECT * FROM mailboxes WHERE kind='personal' AND person_id=? ORDER BY address", (p.id,)
                ):
                    add(row["address"], dict(row))
                if _addr(person.get("email")) in facts.admins:
                    for row in c.execute("SELECT * FROM mailboxes WHERE kind='shared' ORDER BY address"):
                        add(row["address"], dict(row))
        if p.kind in ("person", "bot"):
            granted = c.execute(
                "SELECT a.level AS grant_level, m.* FROM mailbox_accesses a JOIN mailboxes m ON m.id=a.mailbox_id "
                "WHERE a.grantee_type=? AND a.grantee_id=? ORDER BY m.address",
                (p.kind, p.id),
            ).fetchall()
            facts.grants = {(row["id"], p.kind, p.id): row["grant_level"] for row in granted}
            for row in granted:
                add(row["address"], {key: row[key] for key in row.keys() if key != "grant_level"})
    except sqlite3.OperationalError:
        pass  # a database without the tables yet: only a person's own email
    own = _addr((facts.person(p.id) or {}).get("email")) if p.kind == "person" else ""
    out = []
    for address, row in candidates.items():
        lvl = _level(facts, p, address, row)
        if RANK[lvl] < need or lvl == "none":
            continue
        out.append(
            {
                "id": (row or {}).get("id"),
                "address": address,
                "kind": (row or {}).get("kind") or "personal",
                "person_id": (row or {}).get("person_id") if row else (p.id if address == own else None),
                "level": lvl,
                "may": _may(lvl, facts.perms, p.own_only),
            }
        )
    out.sort(key=lambda box: (box["address"] != own, box["address"]))
    return out


def bot_mailboxes(c):
    """{bot id: [address]}: the addresses `mailboxes_for(c, "bot:<id>")` lists, for every bot at once (a page that
    shows each bot's mailboxes asked it once a bot, five statements each). The same rules in the same order: a bot's
    grants by address, the first row of each address only, then a live bot, an active mailbox that is not awaiting its
    person, and a grant level."""
    try:
        live = {row["id"] for row in c.execute("SELECT id, state FROM bots") if row["state"] != "archived"}
        grants = c.execute(
            "SELECT a.grantee_id AS grant_bot, a.level AS grant_level, m.* FROM mailbox_accesses a "
            "JOIN mailboxes m ON m.id=a.mailbox_id WHERE a.grantee_type='bot' ORDER BY m.address"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}  # a database without the tables yet, as mailboxes_for
    candidates = {}
    for grant in grants:
        row = dict(grant)
        bot, level = row.pop("grant_bot"), row.pop("grant_level")
        address = _addr(row["address"])
        if address and "@" in address:
            candidates.setdefault(bot, {}).setdefault(address, (row, level))
    found = {}
    for bot, rows in candidates.items():
        listed = [
            address
            for address, (row, level) in rows.items()
            if bot in live and row["status"] == "active" and not awaiting(row) and level in GRANT_LEVELS
        ]  # read_write outside the company's domains reads as read: listed either way
        if listed:
            found[bot] = sorted(listed)
    return found


def best_level(c, principals, mailbox_address):
    """The most any of `principals` holds on one mailbox (a computer's turns asking for one token)."""
    facts, row, best = _Facts(c), _row(c, mailbox_address), "none"
    for who in principals:
        p = principal(c, who)
        if p.kind != "none":
            best = _best(best, _level(facts, p, mailbox_address, row))
    return best


def levels_for(c, who, min_level="read"):
    """{address: level} for `mailboxes_for`."""
    return {box["address"]: box["level"] for box in mailboxes_for(c, who, min_level)}


def intake_readers(who):
    """Saved intake requires inbox access for the person and any delegated actor."""
    if who.role not in ("owner", "human"):
        return ()
    delegate = getattr(who, "task_actor", "")
    return (who.actor, delegate) if delegate else (who.actor,)


def readable_intake_inboxes(c, who):
    inboxes = [{box["id"] for box in mailboxes_for(c, reader) if box["id"]} for reader in intake_readers(who)]
    return set.intersection(*inboxes) if inboxes else set()


# What each mail action an automation queues needs of its owner (backend/automation_actions.py MAIL_ACTIONS).
ACTION_NEEDS = {
    "archive": "organize",
    "label": "organize",
    "leave": "organize",
    "unsubscribe": "organize",
    "draft": "draft",
    "send": "send",
    "forward": "send",
}


def action_refusal(c, owner, mailbox, action, args=None, *, queued=False):
    """Why an automation of `owner` may not have Tico carry out `action` on `mailbox`, or None when it may.
    `queued`: asked when the action is queued, when a send or forward still becomes a draft if sending is off at the
    claim, so a draft is enough then. An action this does not know needs what a send needs."""
    need = ACTION_NEEDS.get(action, "send")
    if action == "forward" and (args or {}).get("draft_only"):
        need = "draft"
    allowed = may(c, owner, mailbox)
    if allowed.get(need) or (queued and need == "send" and allowed.get("draft")):
        return None
    words = {"organize": "organize", "draft": "write drafts in", "send": "send from"}
    address = str(mailbox or "").strip().lower()
    if level(c, owner, mailbox) == "read_write":
        return f"Tico may not {words[need]} {address}: it is off in Library > Apps > More > Email settings"
    return f"the automation's owner may not {words[need]} {address} (Library > Apps > {address} > Who may use it)"


# ---------------------------------------------------------------------------------------------------- changes
def _actor_ref(actor):
    if isinstance(actor, Principal):
        return actor.ref
    if isinstance(actor, str):
        return actor
    return str(getattr(actor, "actor", "") or "")


def _manager(c, actor, row, what):
    """Refuse unless `actor` may change who uses this mailbox: its person for a personal one, an admin for a shared
    one. A person's Assistant may not (it proposes; the person decides), nor their routine's turn, nor a bot."""
    if getattr(actor, "via", "") in ASSISTANT_VIAS:
        raise Problem("forbidden", f"The Assistant may not {what}; the mailbox's person does that", 403)
    p = principal(c, actor)
    if p.kind != "person":
        raise Problem("forbidden", f"Only a person may {what}", 403)
    facts = _Facts(c)
    if not facts.person(p.id):
        raise Problem("forbidden", f"Only a person on the team may {what}", 403)
    if row["kind"] == "shared":
        if not facts.is_admin(p.id):
            raise Problem("forbidden", f"Only an admin may {what} on a shared inbox", 403)
    elif awaiting(row):
        raise Problem(
            "awaiting_person",
            f"{row['address']} is awaiting its person: nobody may {what} until they "
            "join, or an admin makes it a shared inbox",
            409,
        )
    elif row.get("person_id") != p.id:
        raise Problem("forbidden", f"Only {row['address']}'s own person may {what}", 403)
    return p, facts


def _require_row(c, mailbox_id):
    row = row_by_id(c, mailbox_id)
    if not row:
        raise Problem("not_found", "Mailbox not found", 404)
    return row


def _written(c, by, row, bot, before, level, setup=""):
    """Record a write of a bot's access (mail_values), whoever made it."""
    event = mail_values.APPLIED if setup else mail_values.CHANGED
    mail_values.record(
        c, by, bot, mail_values.ACCESS, before or "none", level, mailbox_id=row["id"], setup=setup, event=event
    )


def grant(c, actor, mailbox_id, grantee_type, grantee_id, level, setup="", mandate=None):
    """Give a person or a bot `level` on a mailbox (or change the level it has). Only the mailbox's person, or an
    admin for a shared inbox. `setup` is the mail setup being applied, when one gives it; `mandate` the owner's mandate
    it is applied under (mail_mandate.under): `actor`, its signer, holds the right, and every record names its agent.
    Returns the access row."""
    row = _require_row(c, mailbox_id)
    p, facts = _manager(c, actor, row, "share this mailbox")
    if row["status"] != "active":
        raise Problem("stopped", f"{row['address']} is not used in Tico", 409)
    if grantee_type not in GRANTEES:
        raise Problem("invalid", "grantee_type is person or bot", 422)
    if level not in GRANT_LEVELS:
        raise Problem("invalid", "level is read or read_write", 422)
    ident = str(grantee_id or "").strip()
    if grantee_type == "person":
        ident = H.actor_id(ident)
        if not facts.person(ident):
            raise Problem("not_found", "That person is not on the team", 404)
        if row["kind"] == "personal" and row.get("person_id") == ident:
            raise Problem("invalid", "This is their own mailbox", 422)
    else:
        bot = H.resolve_bot(c, ident)
        if not bot or bot["state"] == "archived":
            raise Problem("not_found", "That bot is not on the team", 404)
        ident = bot["id"]
    now = H.now()
    found = c.execute(
        "SELECT * FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type=? AND grantee_id=?",
        (row["id"], grantee_type, ident),
    ).fetchone()
    by = "bot:" + mandate["agent"] if mandate else _actor_ref(actor)
    if found:
        c.execute(
            "UPDATE mailbox_accesses SET level=?, granted_by=?, updated_at=? WHERE id=?", (level, by, now, found["id"])
        )
        access_id, before = found["id"], found["level"]
    else:
        access_id, before = H.new_id(), None
        c.execute(
            "INSERT INTO mailbox_accesses(id, mailbox_id, grantee_type, grantee_id, level, granted_by, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (access_id, row["id"], grantee_type, ident, level, by, now, now),
        )
    H.event(
        c,
        by,
        "mailbox.access_granted",
        row["id"],
        {
            "address": row["address"],
            "grantee": f"{grantee_type}:{ident}",
            "level": level,
            "before": before,
            **({"mandate": mandate} if mandate else {}),
        },
    )
    if grantee_type == "bot":
        _written(c, by, row, ident, before, level, setup)
        sync_directory_visibility(c, row["id"])
    return dict(c.execute("SELECT * FROM mailbox_accesses WHERE id=?", (access_id,)).fetchone())


def revoke(c, actor, mailbox_id, access_id):
    """Take one access row away. Only the mailbox's person, or an admin for a shared inbox."""
    row = _require_row(c, mailbox_id)
    _manager(c, actor, row, "change who uses this mailbox")
    found = c.execute(
        "SELECT * FROM mailbox_accesses WHERE id=? AND mailbox_id=?", (str(access_id or ""), row["id"])
    ).fetchone()
    if not found:
        raise Problem("not_found", "Access not found", 404)
    c.execute("DELETE FROM mailbox_accesses WHERE id=?", (found["id"],))
    if found["grantee_type"] == "bot":
        _written(c, _actor_ref(actor), row, found["grantee_id"], found["level"], "none")
        sync_directory_visibility(c, row["id"])
    H.event(
        c,
        _actor_ref(actor),
        "mailbox.access_revoked",
        row["id"],
        {
            "address": row["address"],
            "grantee": f"{found['grantee_type']}:{found['grantee_id']}",
            "level": found["level"],
        },
    )
    return dict(found)


def link_person(c, person_id, email):
    """A person joined with verified primary `email`: a personal mailbox awaiting them at that address becomes theirs.
    Joining never makes a mailbox: with no row, nothing is written. Returns the linked row or None."""
    address, pid = _addr(email), H.actor_id(person_id)
    if not address or not pid:
        return None
    row = _row(c, address)
    if not row or row["kind"] != "personal" or row.get("person_id"):
        return None
    now = H.now()
    c.execute("UPDATE mailboxes SET person_id=?, updated_at=? WHERE id=? AND person_id IS NULL", (pid, now, row["id"]))
    sync_directory_visibility(c, row["id"])
    H.event(c, H.human_actor(pid), "mailbox.linked", row["id"], {"address": address})
    return _row(c, address)


def make_shared(c, actor, mailbox_id):
    """An admin makes a mailbox no person holds a shared inbox. A mailbox linked to a person stays theirs."""
    row = _require_row(c, mailbox_id)
    if getattr(actor, "via", "") in ASSISTANT_VIAS:
        raise Problem("forbidden", "The Assistant may not make a shared inbox", 403)
    p = principal(c, actor)
    facts = _Facts(c)
    if p.kind != "person" or not facts.is_admin(p.id):
        raise Problem("forbidden", "Only an admin may make a shared inbox", 403)
    if row["kind"] == "shared":
        return row
    if row.get("person_id"):
        raise Problem("linked", f"{row['address']} is its person's own mailbox", 409)
    now = H.now()
    c.execute(
        "UPDATE mailboxes SET kind='shared', shared_by=?, shared_at=?, updated_at=? WHERE id=?",
        (_actor_ref(actor), now, now, row["id"]),
    )
    sync_directory_visibility(c, row["id"])
    H.event(c, _actor_ref(actor), "mailbox.shared", row["id"], {"address": row["address"]})
    return row_by_id(c, row["id"])


def sync_directory_visibility(c, mailbox_id):
    """Sync existing mailbox entity_sources visibility with this mailbox's effective Directory feed state
    (`status == 'active' and feeds_directory(c, row)`). Turning the feed off (or stopping the mailbox) hides contacts
    known only from that mailbox; turning it back on republishes them without exposing entities that carried a
    non-mailbox restricted source (e.g. finance_book, note_me) at or before that mailbox source was recorded."""
    row = row_by_id(c, mailbox_id)
    active_feed = bool(row and row.get("status") == "active" and feeds_directory(c, row))
    if active_feed:
        c.execute(
            "UPDATE entity_sources SET visibility='company' "
            "WHERE source_type='mailbox' AND source_id=? AND visibility='restricted' "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM entity_sources other "
            "  WHERE other.entity_id = entity_sources.entity_id "
            "    AND other.visibility = 'restricted' "
            "    AND other.source_type != 'mailbox' "
            "    AND other.created_at <= ("
            "      SELECT MIN(first_mb.created_at) FROM entity_sources first_mb "
            "      WHERE first_mb.entity_id = entity_sources.entity_id "
            "        AND first_mb.source_type = 'mailbox'"
            "    )"
            ")",
            (mailbox_id,),
        )
    else:
        c.execute(
            "UPDATE entity_sources SET visibility='restricted' "
            "WHERE source_type='mailbox' AND source_id=? AND visibility='company'",
            (mailbox_id,),
        )


def stop(c, actor, mailbox_id):
    """Stop using a mailbox in Tico: nobody may use it (its grants are kept for a restart). Its person, or an admin."""
    row = _require_row(c, mailbox_id)
    if getattr(actor, "via", "") in ASSISTANT_VIAS:
        raise Problem("forbidden", "The Assistant may not stop a mailbox", 403)
    p = principal(c, actor)
    facts = _Facts(c)
    own = p.kind == "person" and row["kind"] == "personal" and row.get("person_id") == p.id and facts.person(p.id)
    if not own and not (p.kind == "person" and facts.is_admin(p.id)):
        raise Problem("forbidden", "Only its person or an admin may stop using this mailbox", 403)
    if row["status"] == "stopped":
        return row
    c.execute("UPDATE mailboxes SET status='stopped', updated_at=? WHERE id=?", (H.now(), row["id"]))
    sync_directory_visibility(c, row["id"])
    from . import inbox_mail, mail_setup  # they read this module

    inbox_mail.invalidate(row["address"], drop_stale=True)
    mail_setup.end_for(c, mail_setup.MAILBOX_STOPPED, mailbox_id=row["id"])  # its setups end with it
    H.event(c, _actor_ref(actor), "mailbox.stopped", row["id"], {"address": row["address"]})
    return row_by_id(c, row["id"])


def set_feeds_directory(c, actor, mailbox_id, on):
    """Turn a mailbox's feed into the Directory on or off. Its person (or an admin, for a shared inbox) decides. Turning it
    off stops new ingest and hides contacts known only from that mailbox; turning it back on republishes them when the
    mailbox effectively feeds the Directory (without exposing entities created under a non-mailbox restricted source)."""
    row = _require_row(c, mailbox_id)
    _manager(c, actor, row, "switch its feed into Contacts")
    if bool(row.get("feeds_directory", 1)) == bool(on):
        return row
    c.execute("UPDATE mailboxes SET feeds_directory=?, updated_at=? WHERE id=?", (1 if on else 0, H.now(), row["id"]))
    sync_directory_visibility(c, row["id"])
    H.event(c, _actor_ref(actor), "mailbox.directory_feed", row["id"], {"address": row["address"], "on": bool(on)})
    return row_by_id(c, row["id"])


def ensure_mailbox(
    c, address, *, person_id=None, kind=None, connection="workspace", provider=PROVIDER, created_by="system"
):
    """The row for `address`, made when missing: a personal one, linked to `person_id` or else to the team member whose
    verified email it is, and awaiting its person when there is none; a shared one when `kind` says so. An existing
    row is returned as it is."""
    address = _addr(address)
    if "@" not in address:
        raise Problem("mailbox", "That is not an email address", 422)
    kind = kind or "personal"
    if kind not in KINDS or connection not in CONNECTIONS:
        raise Problem("invalid", "Unknown mailbox kind or connection", 422)
    if kind == "personal" and not person_id:
        person_id = (_Facts(c).by_email.get(address) or {}).get("id")
    now = H.now()
    c.execute(
        "INSERT OR IGNORE INTO mailboxes(id, address, provider, person_id, kind, connection, status, shared_by, "
        "shared_at, created_by, created_at, updated_at) VALUES(?,?,?,?,?,?,'active',?,?,?,?,?)",
        (
            H.new_id(),
            address,
            provider,
            person_id if kind == "personal" else None,
            kind,
            connection,
            created_by if kind == "shared" else None,
            now if kind == "shared" else None,
            created_by,
            now,
            now,
        ),
    )
    return _row(c, address)


def ensure_own_mailboxes(c, wanted, *, connection="workspace", created_by="system"):
    """Each (person id, address) pair's own mailbox row, made active and linked to that person when missing: a Connect
    Google grant or the Workspace key covers the address, so the server watches it (backend/gmail_watch.py `due`) with
    no message bot. Only a person on the team, and only their own email: another address is a message bot's to declare
    (`message_bot_changed`). An existing row is left as it is: a stopped one stays stopped, and one awaiting its person
    waits for `link_person`. A legacy shared row with no person at an active person's own email is repaired to personal.
    Returns the rows."""
    facts, out = _Facts(c), []
    for person_id, address in wanted:
        person = facts.person(H.actor_id(person_id))
        address = _addr(address)
        if not person or "@" not in address or _addr(person.get("email")) != address:
            continue
        row = ensure_mailbox(c, address, person_id=person["id"], connection=connection, created_by=created_by)
        if row and row["kind"] == "shared" and not row.get("person_id"):
            now = H.now()
            c.execute(
                "UPDATE mailboxes SET kind='personal', person_id=?, shared_by=NULL, shared_at=NULL, updated_at=? "
                "WHERE id=? AND kind='shared' AND person_id IS NULL",
                (person["id"], now, row["id"]),
            )
            sync_directory_visibility(c, row["id"])
            H.event(c, H.human_actor(person["id"]), "mailbox.claimed", row["id"], {"address": address})
            row = _row(c, address)
        out.append(row)
    return out


def person_mailboxes(c, roster=None):
    """The mailboxes that stand for people: [{"address", "person_id", "bot", "declared"}]. Each person's message bot's
    mailbox comes first (backend/routines.py `message_bot_mailboxes`, read while a person may still have one), then each
    active personal mailbox linked to someone on the team, their own email before any other (`bot` empty). People who
    left (hidden, or gone from the directory) are skipped, and each address is listed once."""
    from backend import routines

    roster = roster if roster is not None else routines._roster(c)
    out = list(routines.message_bot_mailboxes(c, roster))
    seen = {box["address"] for box in out}
    people = {p["id"]: p for p in roster.get("people") or [] if not p.get("hidden") and not p.get("directory_left")}
    try:
        rows = c.execute(
            "SELECT address, person_id FROM mailboxes WHERE status='active' AND kind='personal' "
            "AND person_id IS NOT NULL ORDER BY address"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []  # a database without the table yet: the message bots' mailboxes alone
    own = [
        (row["address"] != _addr(people[row["person_id"]].get("email")), row["address"], row["person_id"])
        for row in rows
        if row["person_id"] in people
    ]
    for _, address, pid in sorted(own):
        if address not in seen:
            seen.add(address)
            out.append({"address": address, "person_id": pid, "bot": "", "declared": False})
    return out


def give(c, mailbox, grantee_type, grantee_id, level, granted_by):
    """Record an access the system itself decides (a message bot assigned to its person's mailbox, the migration),
    never lowering a level already held. No check: callers are the code that already decided."""
    if level not in GRANT_LEVELS or grantee_type not in GRANTEES:
        raise ValueError("bad level or grantee")
    row = mailbox if isinstance(mailbox, dict) else _row(c, mailbox)
    if not row:
        return None
    now = H.now()
    found = c.execute(
        "SELECT id, level FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type=? AND grantee_id=?",
        (row["id"], grantee_type, grantee_id),
    ).fetchone()
    if found:
        if RANK[level] > RANK.get(found["level"], 0):
            c.execute(
                "UPDATE mailbox_accesses SET level=?, granted_by=?, updated_at=? WHERE id=?",
                (level, granted_by, now, found["id"]),
            )
            if grantee_type == "bot":
                _written(c, granted_by, row, grantee_id, found["level"], level)
        if grantee_type == "bot":
            sync_directory_visibility(c, row["id"])
        return found["id"]
    access_id = H.new_id()
    c.execute(
        "INSERT INTO mailbox_accesses(id, mailbox_id, grantee_type, grantee_id, level, granted_by, created_at, "
        "updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (access_id, row["id"], grantee_type, grantee_id, level, granted_by, now, now),
    )
    if grantee_type == "bot":
        _written(c, granted_by, row, grantee_id, "none", level)
        sync_directory_visibility(c, row["id"])
    return access_id


def _bot_config(c, bot):
    from backend import bot_settings as BS

    found = BS.one(c, bot)
    try:
        return json.loads(found["config"] or "{}") if found else {}
    except ValueError:
        return {}


def message_bot_mailbox(c, person, bot):
    """The address `bot` reads for `person` as their message bot: the mailbox it declares, else their email."""
    from backend import routines

    return routines.message_bot_mailbox(c, person, bot)


def message_bot_changed(c, person, old_bot, old_address, bot):
    """People > a person's message bot was set (backend/access.py assign_message_bot): the new bot gets its grant on
    the mailbox it reads for them (Read and write when its gmail entry may draft or send, else Read), and a bot that
    stopped being their message bot, or now reads another address, loses the grant it had on `old_address`. A mailbox that is not the person's own address is a
    shared inbox the person keeps Read and write on."""
    address = message_bot_mailbox(c, person, bot) if bot else ""
    if old_bot and (old_bot, _addr(old_address)) != (bot, address):
        old = _row(c, old_address)
        if old:
            gone = c.execute(
                "DELETE FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type='bot' AND grantee_id=? RETURNING level",
                (old["id"], old_bot),
            ).fetchone()
            _written(c, "message_bot", old, old_bot, gone and gone[0], "none")
            sync_directory_visibility(c, old["id"])
    if not bot:
        return None
    from backend import routines

    if not routines.MAILBOX.fullmatch(address):
        return None
    own = address == _addr((person or {}).get("email"))
    kind, pid = ("personal", person["id"]) if own else kind_for(address, _Facts(c).by_email)
    row = ensure_mailbox(c, address, person_id=pid, kind=kind, created_by="message_bot")
    entry = next((e for e in _gmail_entries(_bot_config(c, bot)) if _addr(e.get("identity")) == address), None)
    give(c, row, "bot", bot, manifest_level(entry), "message_bot")
    if row["kind"] == "shared":
        give(c, row, "person", person["id"], "read_write", "message_bot")
    return row


def kind_for(address, by_email):
    """(kind, person_id) a new row at `address` gets: personal for a roster person's own email, else shared."""
    person = by_email.get(_addr(address))
    return ("personal", person["id"]) if person else ("shared", None)


def _gmail_entries(config):
    from clients.manifest import tools_of

    tools = tools_of(config) if isinstance(config, dict) else []
    return [e for e in tools or [] if isinstance(e, dict) and str(e.get("service", "")).lower() == "gmail"]


def manifest_level(entry):
    """What a bot.yaml `gmail` entry asked for: read_write when it may draft or send, read otherwise (and always
    for `read_only: true`)."""
    if not entry or entry.get("read_only") is True:
        return "read"
    can = {str(v).strip().lower() for v in (entry.get("can") or [])}
    return "read_write" if can & {"draft", "send"} else "read"
