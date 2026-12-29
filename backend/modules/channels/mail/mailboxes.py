"""Tools, Google mailboxes: which mailboxes Tico uses and who may use each (ui/app/inboxes-email.ts).

GET /api/v2/mailboxes is the page: for an admin every mailbox with its person, status and routines; for everyone their
own mailbox and the ones shared with them. Each row also says who uses it (`used_by`: people, bots, the first names)
and how its last sync went (`synced_at`, `sync`: '' or why it is failing, `sync_error`). One mailbox's page lists who can use it (Read / Read and write) and its
routines (message automations whose trigger inbox is this address; they are switched on and off with the automation
routes). Who holds what, and who may grant, revoke, share and stop, is backend/modules/channels/mail/mailbox_access.py's rule, which also
writes those changes' events; this module reads it and calls it. Every write is a person acting as themselves: never a
bot, Agent Ops or the Assistant (backend/assistant.py NEVER)."""

import json
import re
from typing import Any

from fastapi import Request

from backend import channel_hooks
from backend import api_routing
from backend.deps import Injected
from backend import hubdb as H
from . import mailbox_access as MA
from backend import people as P
from backend.models import MailboxAccessCreate, MailboxAccessUpdate, MailboxCreate, MailboxContactsUpdate
from backend.store import Problem
from backend.api_contract import api_v2

PATH = "/api/v2/mailboxes"
PROVIDER = channel_hooks.MAILBOX_PROVIDER
ADDRESS = re.compile(r"^[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)+$")
USED_BY_NAMES = 3


def _person(who):
    """A person acting as themselves, in Tico or with their own token."""
    if who.role not in ("owner", "human") or who.via or who.task_actor:
        raise Problem("forbidden", "Only a person signed in to Tico themselves changes who can use a mailbox", 403)


def _admin(c, who):
    from backend.teammate_access import is_admin

    return who.role in ("owner", "human") and is_admin(c, who)


def _me(who):
    return H.actor_id(who.actor) if who.role in ("owner", "human") else ""


def _box(c, mid):
    row = c.execute("SELECT * FROM mailboxes WHERE id=?", (str(mid or ""),)).fetchone()
    if not row:
        raise Problem("not_found", "No such mailbox", 404)
    return dict(row)


def _manages(c, who, box):
    """Whether `who` may change who uses `box`: MA's own check (its person for a personal mailbox, an admin for a shared
    inbox; nobody while it awaits its person or once it is stopped), asked without raising."""
    if box["status"] != "active":
        return False
    try:
        MA._manager(c, who, box, "change who uses this mailbox")
    except Problem:
        return False
    return True


def _routines(c):
    """{address: [{id, name, enabled, flow}]}: the live message automations, by the inbox their trigger hears."""
    out = {}
    for row in c.execute(
        "SELECT id, name, enabled, flow FROM automations WHERE trigger_type='message' AND "
        "deleted_at IS NULL ORDER BY name"
    ):
        try:
            flow = json.loads(row["flow"])
        except ValueError:
            continue
        inbox = str(((flow or {}).get("trigger") or {}).get("inbox") or "").strip().lower()
        if inbox:
            out.setdefault(inbox, []).append(
                {"id": row["id"], "name": row["name"], "enabled": bool(row["enabled"]), "flow": flow}
            )
    return out


def _table(c, name):
    return H._has_table(c, name)


def _failing(c):
    """{address: {reason, error}} for each mailbox whose last Gmail check failed (backend/gmail_watch.py): `signin`
    while Google refuses its sign-in (reconnects keeps that refusal), else `failed`."""
    refused = (
        {r[0] for r in c.execute("SELECT lower(account) FROM google_signin_refusals WHERE service='mail'")}
        if _table(c, "google_signin_refusals")
        else set()
    )
    return {
        row["address"]: {
            "reason": "signin" if row["address"] in refused else "failed",
            "error": row["check_error"][:300],
        }
        for row in c.execute("SELECT address, check_error FROM mailboxes WHERE coalesce(check_error,'')<>''")
    }


def _state(box, live, key):
    if box["status"] != "active":
        return "stopped"
    if box["kind"] == "personal" and not box["person_id"]:
        return "awaiting_person"
    covered = bool(key) and key["status"] == "connected" and box["address"].split("@")[-1] == key["domain"]
    return "connected" if covered or box["address"] in live else "not_connected"


class _Reader:
    """What a page read needs once: the roster, the Workspace key, the live Connect Google grants, who holds each
    mailbox and the routines."""

    def __init__(self, c, who):
        from backend.google_workspace import _live_mailboxes, active
        from backend.views import roster

        self.c, self.who, self.roster = c, who, roster(c, shared=True)
        self.workspace_key = active(c)
        self.live, self.routines = _live_mailboxes(c), _routines(c)
        self.facts, self.principal = MA._Facts(c), MA.principal(c, who)
        self.failing = _failing(c)
        self.grants, self.facts.grants = {}, {}
        for mid, kind, gid, level in c.execute(
            "SELECT mailbox_id, grantee_type, grantee_id, level FROM mailbox_accesses ORDER BY created_at"
        ):
            self.grants.setdefault(mid, []).append((kind, gid))
            self.facts.grants[mid, kind, gid] = level
        self._bot_names = None

    def bot_name(self, bid):
        if self._bot_names is None:
            self._bot_names = {b["id"]: b.get("display_name") or b["slug"] for b in H.bot_roster(self.c)}
        return self._bot_names.get(bid, bid)

    def used_by(self, box):
        """Who may use `box` beside admins: its person and every grant, counted, with the first few names."""
        people, bots = [], []
        if box["kind"] == "personal" and box["person_id"]:
            people.append(self.person_name(box["person_id"]))
        for kind, gid in self.grants.get(box["id"], []):
            (people if kind == "person" else bots).append(
                self.person_name(gid) if kind == "person" else self.bot_name(gid)
            )
        return {"people": len(people), "bots": len(bots), "names": (people + bots)[:USED_BY_NAMES]}

    def sync(self, box):
        """The server's last good read of `box` from Gmail (backend/gmail_watch.py) and, while it fails, why: `signin`
        when Google refused the sign-in (only a person signing in again fixes it), else `failed`."""
        failing = self.failing.get(box["address"])
        return {
            "synced_at": box.get("checked_at"),
            "newest_epoch": None,
            "sync": (failing or {}).get("reason") or "",
            "sync_error": (failing or {}).get("error") or "",
        }

    def level(self, box):
        """What the viewer holds on `box` (MA.level, with the roster and admins read once for the page)."""
        if self.principal.kind == "none":
            return "none"
        return MA._level(self.facts, self.principal, box["address"], box)

    def person_name(self, pid):
        found = P.person(pid, self.roster) if pid else None
        return (found or {}).get("name") or pid or ""

    def feeds_directory(self, box):
        """MA.feeds_directory, a bot's grant found in the page's grants."""
        if box["feeds_directory"]:
            return True
        return not box["person_id"] and any(kind == "bot" for kind, _ in self.grants.get(box["id"], []))

    def row(self, box):
        from backend.google_workspace import _domain

        key = self.workspace_key
        return {
            "id": box["id"],
            "address": box["address"],
            "provider": box["provider"],
            "kind": box["kind"],
            "person_id": box["person_id"],
            "person_name": self.person_name(box["person_id"]),
            "connection": "workspace" if key and _domain(box["address"]) == key["domain"] else "personal",
            "status": box["status"],
            "state": _state(box, self.live, key),
            "level": self.level(box),
            "routines": [{"id": r["id"], "name": r["name"]} for r in self.routines.get(box["address"], [])],
            "used_by": self.used_by(box),
            "feeds_directory": self.feeds_directory(box),
            **self.sync(box),
        }


def _company(c, key):
    """The Workspace's domain, from its active `key` or else the pending one, and what Tico may do."""
    from backend.google_workspace import pending, permissions

    key = key or pending(c)
    on = permissions(c)
    # What Tico may do in a mailbox someone has Read and write on: reading always, the rest the company's switches.
    may = {
        "read": True,
        "organize": bool(on.get("organize_mail")),
        "send": bool(on.get("send_mail")),
        "change_calendar": bool(on.get("change_calendar")),
    }
    return {"domain": (key or {}).get("domain") or "", "may": may}


def listing(c, who):
    """The page: an admin's table of every mailbox, else this person's own mailbox and what is shared with them."""
    read = _Reader(c, who)
    admin = _admin(c, who)
    boxes = [dict(r) for r in c.execute("SELECT * FROM mailboxes ORDER BY address")]
    me = _me(who)
    out = {"admin": admin, **_company(c, read.workspace_key)}
    mine = next(
        (b for b in boxes if me and b["kind"] == "personal" and b["person_id"] == me and b["status"] == "active"), None
    )
    shared = [b for b in boxes if b is not mine and b["status"] == "active" and read.level(b) != "none"]
    shown = boxes if admin else [*([mine] if mine else []), *shared]
    rows = {b["id"]: read.row(b) for b in shown}  # an admin's own and shared mailboxes are in the table too
    out["mine"] = rows[mine["id"]] if mine else None
    out["shared"] = [rows[b["id"]] for b in shared]
    out["mailboxes"] = list(rows.values()) if admin else []
    return out


def _candidates(read, box, taken):
    """Who may be given access: people on the roster and active bots, less the owner and anyone with a row."""
    people = [
        {"type": "person", "id": p["id"], "name": p.get("name") or p["id"]}
        for p in (read.roster or {}).get("people") or []
        if not p.get("hidden")
    ]
    bots = [
        {"type": "bot", "id": b["id"], "name": b.get("display_name") or b["slug"]}
        for b in H.bot_roster(read.c)
        if b["state"] == "active"
    ]
    return [
        x
        for x in people + bots
        if (x["type"], x["id"]) not in taken and not (x["type"] == "person" and x["id"] == box["person_id"])
    ]


def detail(c, who, mid):
    box = _box(c, mid)
    read = _Reader(c, who)
    lvl = read.level(box)
    manages, admin = _manages(c, who, box), _admin(c, who)
    if lvl == "none" and not manages and not admin:
        raise Problem("not_found", "No such mailbox", 404)
    acting_for = bool(who.via or who.task_actor)  # the Assistant reads it as the person, with no controls
    can_manage = manages and not acting_for
    accesses = []
    if box["kind"] == "personal" and box["person_id"]:
        accesses.append(
            {
                "id": None,
                "grantee_type": "person",
                "grantee_id": box["person_id"],
                "name": read.person_name(box["person_id"]),
                "level": "read_write",
                "implicit": True,
            }
        )
    elif box["kind"] == "shared":
        accesses.append(
            {
                "id": None,
                "grantee_type": "admins",
                "grantee_id": "",
                "name": "Admins",
                "level": "read_write",
                "implicit": True,
            }
        )
    taken = set()
    for row in c.execute("SELECT * FROM mailbox_accesses WHERE mailbox_id=? ORDER BY created_at", (box["id"],)):
        taken.add((row["grantee_type"], row["grantee_id"]))
        name = (
            read.person_name(row["grantee_id"]) if row["grantee_type"] == "person" else read.bot_name(row["grantee_id"])
        )
        accesses.append(
            {
                "id": row["id"],
                "grantee_type": row["grantee_type"],
                "grantee_id": row["grantee_id"],
                "name": name,
                "level": row["level"],
                "implicit": False,
            }
        )
    from backend.automations import may_pause

    routines = [
        {
            "id": r["id"],
            "name": r["name"],
            "enabled": r["enabled"],
            "can_edit": bool(who.role in ("owner", "human", "bot") and may_pause(c, who, r["flow"])),
        }
        for r in read.routines.get(box["address"], [])
    ]
    own = box["kind"] == "personal" and bool(box["person_id"]) and box["person_id"] == _me(who)
    return {
        "mailbox": read.row(box),
        "can_manage": can_manage,
        "can_stop": box["status"] == "active" and (own or admin) and not acting_for,
        "accesses": accesses,
        "routines": routines,
        "may": _company(c, read.workspace_key)["may"],
        "candidates": _candidates(read, box, taken) if can_manage else [],
    }


# The Mailboxes routes. Each read is one snapshot (store.read_transaction()); writes check their own rights in one
# transaction.
router = api_routing.router()


@router.get(
    PATH,
    **api_v2(
        "Mailboxes",
        "listMailboxes",
        "An admin's every mailbox (person, status, routines); for everyone their own mailbox and the ones shared with them",
        "MailboxList",
    ),
)
def list_mailboxes(request: Request, deps: Injected):
    """Tools for whoever is signed in: the admin's table, or your own mailbox and what is shared
    with you."""
    store: Any = deps.store
    with store.read_transaction() as c:
        return listing(c, request.state.identity)


@router.post(
    PATH,
    **api_v2(
        "Mailboxes",
        "connectMailbox",
        "An admin connects a mailbox: a person's own by verified email, else a shared inbox when `shared`, else it waits for its person",
        "MailboxResult",
    ),
)
def connect_mailbox(request: Request, body: MailboxCreate, deps: Injected):
    """An admin adds a mailbox for Tico to use. The address of a person on the roster is that person's own; any
    other is a shared inbox when `shared`, else it waits for its person (private, nobody has access)."""
    store: Any = deps.store
    from backend.google_workspace import covers
    from backend.views import roster

    who = request.state.identity
    _person(who)
    address = body.address.strip().lower()
    if not ADDRESS.match(address):
        raise Problem("invalid", "Enter an email address", 422)
    with store.transaction() as c:
        if not _admin(c, who):
            raise Problem("forbidden", "Only an admin connects a mailbox", 403)
        person = P.person_by_email(address, roster(c))
        found = c.execute("SELECT * FROM mailboxes WHERE address=?", (address,)).fetchone()
        stamp = H.now()
        if found and found["status"] == "active":
            raise Problem("conflict", f"{address} is already in Tico", 409)
        kind = "personal" if person or not body.shared else "shared"
        shared_by, shared_at = (who.actor, stamp) if kind == "shared" else (None, None)
        connection = "workspace" if covers(c, address) else "personal"
        pid = person["id"] if person else None
        if found:
            mid = found["id"]
            c.execute(
                "UPDATE mailboxes SET status='active', person_id=?, kind=?, connection=?, shared_by=?, "
                "shared_at=?, updated_at=? WHERE id=?",
                (pid, kind, connection, shared_by, shared_at, stamp, mid),
            )
            MA.sync_directory_visibility(c, mid)
        else:
            mid = H.new_id()
            c.execute(
                "INSERT INTO mailboxes(id, address, provider, person_id, kind, connection, status, shared_by, "
                "shared_at, created_by, created_at, updated_at) VALUES(?,?,?,?,?,?,'active',?,?,?,?,?)",
                (mid, address, PROVIDER, pid, kind, connection, shared_by, shared_at, who.actor, stamp, stamp),
            )
        H.event(c, who.actor, "mailbox.connect", mid, {"address": address, "kind": kind, "person_id": pid})
    with store.read_transaction() as c:
        return {"mailbox": _Reader(c, who).row(_box(c, mid))}


@router.get(
    PATH + "/{mid}",
    **api_v2(
        "Mailboxes",
        "getMailbox",
        "One mailbox: who can use it, its routines, and who could be added (for whoever manages it)",
        "MailboxDetail",
    ),
)
def get_mailbox(request: Request, mid: str, deps: Injected):
    """One mailbox: who can use it, its routines, and (for whoever manages it) who could be added."""
    store: Any = deps.store
    with store.read_transaction() as c:
        return detail(c, request.state.identity, mid)


@router.post(
    PATH + "/{mid}/share",
    **api_v2(
        "Mailboxes", "shareMailbox", "An admin makes a mailbox that has no person a shared inbox", "MailboxDetail"
    ),
)
def share_mailbox(request: Request, mid: str, deps: Injected):
    """An admin makes a mailbox that has no person a shared inbox: admins get Read and write on it."""
    store: Any = deps.store
    who = request.state.identity
    _person(who)
    with store.transaction() as c:
        MA.make_shared(c, who, mid)  # writes mailbox.shared
    with store.read_transaction() as c:
        return detail(c, who, mid)


@router.post(
    PATH + "/{mid}/accesses",
    **api_v2(
        "Mailboxes",
        "addMailboxAccess",
        "Give a person or a bot Read, or Read and write (the mailbox's owner, or an admin for a shared inbox)",
        "MailboxDetail",
    ),
)
def add_mailbox_access(request: Request, mid: str, body: MailboxAccessCreate, deps: Injected):
    """Give a person or a bot Read, or Read and write, on this mailbox."""
    store: Any = deps.store
    from backend.views import roster

    who = request.state.identity
    _person(who)
    with store.transaction() as c:
        box = _box(c, mid)
        MA._manager(c, who, box, "change who uses this mailbox")  # refused before anything is looked up
        grantee = body.grantee_id.strip()
        if body.grantee_type == "person":
            grantee = H.actor_id(grantee)
            if not P.person(grantee, roster(c)):
                raise Problem("not_found", "No such person", 404)
            if grantee == box["person_id"]:
                raise Problem("conflict", "That person's own mailbox: they already have Read and write", 409)
        else:
            bot = H.resolve_bot(c, grantee)
            if not bot or bot["state"] == "archived":
                raise Problem("not_found", "No such bot", 404)
            grantee = bot["id"]
        if c.execute(
            "SELECT 1 FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type=? AND grantee_id=?",
            (box["id"], body.grantee_type, grantee),
        ).fetchone():
            raise Problem("conflict", "They already have access: change their level instead", 409)
        MA.grant(c, who, box["id"], body.grantee_type, grantee, body.level)  # writes mailbox.access_granted
    with store.read_transaction() as c:
        return detail(c, who, mid)


@router.patch(
    PATH + "/{mid}/accesses/{access_id}",
    **api_v2("Mailboxes", "changeMailboxAccess", "Change one access between Read and Read and write", "MailboxDetail"),
)
def change_mailbox_access(request: Request, mid: str, access_id: str, body: MailboxAccessUpdate, deps: Injected):
    """Change one access between Read and Read and write."""
    store: Any = deps.store
    who = request.state.identity
    _person(who)
    with store.transaction() as c:
        box = _box(c, mid)
        row = c.execute("SELECT * FROM mailbox_accesses WHERE id=? AND mailbox_id=?", (access_id, box["id"])).fetchone()
        if not row:
            raise Problem("not_found", "No such access", 404)
        MA.grant(c, who, box["id"], row["grantee_type"], row["grantee_id"], body.level)  # mailbox.access_granted
    with store.read_transaction() as c:
        return detail(c, who, mid)


@router.delete(
    PATH + "/{mid}/accesses/{access_id}",
    **api_v2("Mailboxes", "removeMailboxAccess", "Take one person's or bot's access away", "MailboxDetail"),
)
def remove_mailbox_access(request: Request, mid: str, access_id: str, deps: Injected):
    """Take one person's or bot's access away."""
    store: Any = deps.store
    who = request.state.identity
    _person(who)
    with store.transaction() as c:
        box = _box(c, mid)
        MA.revoke(c, who, box["id"], access_id)  # writes mailbox.access_revoked
    with store.read_transaction() as c:
        return detail(c, who, mid)


@router.patch(PATH + "/{mid}/contacts")
def set_mailbox_contacts(request: Request, mid: str, body: MailboxContactsUpdate, deps: Injected):
    """Switch whether this inbox's mail feeds Contacts. Its person decides (an admin, for a shared inbox). A bot's
    inbox always feeds it, whatever this says."""
    store: Any = deps.store
    who = request.state.identity
    _person(who)
    with store.transaction() as c:
        MA.set_feeds_directory(c, who, mid, body.on)  # writes mailbox.directory_feed
    with store.read_transaction() as c:
        found = detail(c, who, mid)
        return {**found, "feeds_directory": found["mailbox"]["feeds_directory"]}


@router.delete(
    PATH + "/{mid}",
    **api_v2(
        "Mailboxes",
        "stopMailbox",
        "Stop using this mailbox in Tico (an admin, or the person whose mailbox it is)",
        "MailboxResult",
    ),
)
def stop_mailbox(request: Request, mid: str, deps: Injected):
    """Stop using this mailbox in Tico: an admin, or the person whose mailbox it is."""
    store: Any = deps.store
    who = request.state.identity
    _person(who)
    with store.transaction() as c:
        MA.stop(c, who, mid)  # writes mailbox.stopped
    with store.read_transaction() as c:
        return {"mailbox": _Reader(c, who).row(_box(c, mid))}
