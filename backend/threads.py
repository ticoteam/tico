"""Native threads: who reads a thread, how a message is written and delivered, read state, edits.

The contract every track builds on is docs/dev/threads-contract.md; this module is its implementation. A thread is a
`conversations` row (the table keeps its name), and its id is the conversation id.

Who reads (C1). Every thread has an `audience`, evaluated on its root (a sub-thread inherits the root's):

    company       every company person
    team          the people in `audience_group_id` and the groups under it, and the company owner
    members       the actors in `thread_members` (a `group:<id>` member names everyone in it, live); hidden
    task          whoever may read the task (auth.task)
    home          whoever holds Read on `owner_id` (a bot, a person or a group; backend/teammate_access.py)
    personal      `owner_id` and the members; no owner bypass; the Strategy chat stays with the owner seat
    participants  the actors in `participants`, and the company owner (migrated direct conversations)
    meeting       backend/live_privacy.py, as before (migrated meeting rooms)

Every bot reads what it is a member or participant of, Homes it may read, task threads it may read and its own open
asks to a person. An internal bot (in a turn) also reads, as a person in its seat would, every company thread and its
group's team threads, plus the tree its attempt was handed (`attempt_conversations`); an external agent never gets
company or team standing read. The same rule is said three times: in Python (`readable`, which
`Auth.conversation` calls), as SQL for `tico sql` (`readable_sql`, `message_sql`) and for the SSE stream
(`readable_ids`). backend/tests/test_threads_privacy.py runs one matrix through all three.

Inside a readable thread a message can still be hidden: history migrated from a shared bot room keeps its old
readers (`legacy_audience`, evaluated live by rooms.shared_member_bots), and a message marked `restricted` at write
time (a reply, a reference to a task or meeting, an unknown refs key, a task or meeting thread) passes
task_privacy.message_readable too. An unrestricted message needs nothing more than its thread.

Writes (C2, C3, C5). Every message is written by hubdb._write_message, which calls `stamp` before its insert and
`record` after it; `post` is the new door that REST, the CLI and MCP use, and it ends in hubdb.say (with an
addressee) or the same insert (without one). The primary recipient's delivery row is kept by a trigger on
`messages` (one row per message with a `recipient_id`, its state following `delivered_at`/`read_at`), so every legacy
writer and reader agrees with the inbox. `record` adds the rest: mention rows, the deliveries for everyone the
message is addressed to (its @mentions, the author of the message it replies to, DM members) and for its followers,
each at a mode from the message's way and their level (`plan`), woken bots (each through a carrier: a Tico notice
whose job starts the run, since `jobs.message_id` is unique), and the loop guard, which writes a bot-caused wake past
LOOP_GUARD_PER_HOUR in a root as `capped` and lets it go later (`resume_capped`). An @mention on a private task adds
the person or bot to Who can see (`widen`). Nothing is guessed: a message that addresses nobody reaches only the
thread's followers. What takes longer than a post runs after it: a bot's digest run (backend/thread_bot_digest.py)
and retention (backend/thread_retention.py).

Order (C4). `messages.seq` comes from the `sequences` table, set by a trigger on insert (carriers get none);
`last_seq` and `last_unread_seq` on the thread follow it. Read state is `thread_followers.last_read_seq`.

Every message gets an `origin_id` ('<uuid v7>@<install id>') and a `revision`; `message_revisions` keeps each
(origin_id, revision) seen, so a replicated edit or delete is applied once and an older one never wins.
"""

import contextvars
import json
import os
import secrets
import time
import uuid
from typing import Any, TypedDict

from . import people as P
from . import read_cache
from .store import H, Problem

AUDIENCES = ("company", "team", "members", "task", "home", "shared", "personal", "participants", "meeting", "entity")
HOME_AUDIENCES = ("home", "shared")
PRIVATE_AUDIENCES = ("members", "personal", "participants", "meeting", "entity")
PUBLIC_AUDIENCES = ("company", "team")
# refs keys that cannot name a private task, a meeting or another message: a message carrying only these skips the
# per-message check once its thread is readable. Anything else marks it `restricted`.
SAFE_REF_KEYS = frozenset(
    {
        "via",
        "rule",
        "quiet",
        "unsolicited",
        "depth",
        "wake",
        "reason",
        "origin",
        "import",
        "replay",
        "caused_by",
        "bot_to_bot",
        "wake_rule",
        "mentions",
        "warnings",
        "thread",
        "by_run",  # the run that posted it (hubdb._write_message): an id that grants nothing
    }
)
MODES = ("steer", "queue", "defer", "digest", "none")
RETENTION_MAX_DAYS = 36500
REOPEN_ROOTS = 200  # roots one pass of the loop guard's scheduler looks at
ANSWER_WINDOW = 100  # messages one solicited check reads back (a person's message further back is not being answered)
REASONS = (
    "dm",
    "mention",
    "ask",
    "assign",
    "addressed",
    "home",
    "sub_thread",
    "reply",
    "follower",
    "digest",
    "member",
    "outside",
)
# The reasons a message is addressed to someone: they are reached whatever their level, and on Defer never too.
ADDRESSED = ("dm", "mention", "ask", "assign", "addressed", "home", "sub_thread", "reply")
STATES = ("pending", "delivered", "read", "capped", "held", "failed", "moot")
NOTIFY = ("live", "mentions", "digest", "muted")
DELIVERY_PREFIXES = ("slack:",)
OUTSIDE_PREFIXES = (*DELIVERY_PREFIXES, "ext:")
LOOP_GUARD_PER_HOUR = int(os.environ.get("TICO_THREAD_LOOP_GUARD") or 6)
NOTES_PER_RUN = 50  # the notes one run carries, as H.notes_waiting's default
NOTES_READ = 500  # waiting notes one claim looks through for those
NOTE_WAKE = "thread_notes"  # the notice that starts a run in a thread for the notes waiting there
NOTE_WAKE_THREADS = 20  # threads one claim starts such a run in; the rest at the bot's next run
MIGRATION_KEY = "threads-migration"
STRATEGY_ROOM = "ceo"  # rooms.STRATEGY_ROOM, read here without importing rooms
EDITABLE_KINDS = ("say",)
MAX_TITLE = 200
MAX_PAGE = 200
MAX_PAGE_BYTES = 512 * 1024
BRANCH_TAIL = 20  # a timeline shows this many of a branch's latest messages; the rest is "N more"
MAX_INLINE_ROWS = 1000  # a page opens no deeper branches past this many inline rows
MAX_BRANCH_LEVELS = 16
BRANCH_CHECKS = 200  # restricted rows a branch count checks one by one per level


class Posting(TypedDict):
    """What `post` sets in POSTING while it writes (thread_post._post)."""

    origin: dict[str, Any]
    attachments: bool
    via: Any


# Set while `post` writes, so `record` knows the message came through the new door: only then do mentions of other
# teammates wake them and the loop guard count it. A legacy writer (hubdb.say from an older route) keeps its own rules.
POSTING: contextvars.ContextVar[Posting | None] = contextvars.ContextVar("threads_posting", default=None)

_MEETING_PREFIX = "live-meeting:"  # live_privacy.ROOM_PREFIX (test_threads_privacy checks they agree)


def _q(value):
    return "'" + str(value).replace("'", "''") + "'"


def _qlist(values):
    return "(" + ",".join(_q(v) for v in values) + ")"


def _now():
    return H.now()


# ----------------------------------------------------------------------------- schema
# The tables, columns, triggers and indexes are migrations: backend/migrations/0047_native_threads_schema.py, and the
# message indexes migration 20261116172132_threads_legacy_out, now in backend/migrations/baseline.sql.

# The room a shared conversation belongs to, as SQL over a row named {r}: rooms.room_bot for a shared room.
_ROOM_BOT = "substr({r}.room_key,1,instr({r}.room_key||':',':')-1)"
_FIRST_HUMAN = (
    "(SELECT value FROM json_each(CASE WHEN json_valid({r}.participants) THEN {r}.participants END) "
    "WHERE value LIKE 'human:%' LIMIT 1)"
)
_PARTICIPANTS = "json_each(CASE WHEN json_valid({r}.participants) THEN {r}.participants END)"


def _backfill_sql(r):
    """SQL: a message written as history (`refs.import`, `refs.replay`), or moved into a Home from a room
    (`refs.moved_home`, backend/bot_home_merge.py): never unread."""
    refs = f"CASE WHEN json_valid({r}.refs) THEN {r}.refs END"
    return (
        f"(json_extract({refs},'$.import') IS NOT NULL OR json_extract({refs},'$.replay') IS NOT NULL "
        f"OR json_extract({refs},'$.moved_home') IS NOT NULL)"
    )


# ----------------------------------------------------------------------------- small helpers
def _new_id():
    """A row id for the tables threads keeps. Not hubdb.new_id: the demo seeds that one as a counter
    (backend/modules/demo/demo_seed.py), and rows written beside each message must not move the ids of the demo's own rows."""
    return str(uuid.uuid4())


def uuid7():
    """A UUID version 7: 48 bits of milliseconds, then random bits, so ids sort by time."""
    ms = int(time.time() * 1000)
    raw = bytearray(ms.to_bytes(6, "big") + secrets.token_bytes(10))
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    h = raw.hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def install_id(c):
    try:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='usage-count'").fetchone()
        value = json.loads(row[0]) if row else {}
        found = str((value or {}).get("install_id") or "")
        if found:
            return found
        from . import census

        return census.install_id_in(c)
    except Exception:  # noqa: BLE001 - a bare hub database (tests, tools) has no census record
        return "local"


def mint_origin(c: Any):
    return f"{uuid7()}@{install_id(c)}"


def _row(c, value, table="conversations"):
    if value is None:
        return None
    if isinstance(value, str):
        row = read_cache.one(c, f"SELECT * FROM {table} WHERE id=?", (value,))
        return dict(row) if row else None
    return dict(value)


def thread_row(c: Any, thread_or_id: Any):
    row = _row(c, thread_or_id)
    if row is not None and not isinstance(row.get("participants"), list):
        row["participants"] = H._json(row.get("participants"), []) or []
    return row


def audience_of(row: Any):
    """The thread's stored audience, defaulting fail-closed to narrowest `'participants'`."""
    found = (row or {}).get("audience")
    return found if found in AUDIENCES else "participants"


def root_of(c: Any, row: Any):
    row = thread_row(c, row)
    if row is None:
        return None
    rid = row.get("root_id") or row["id"]
    return row if rid == row["id"] else (thread_row(c, rid) or row)


def home_owner(row: Any):
    """The actor whose Home or shared room this is (`conversations.owner_id`)."""
    return (row or {}).get("owner_id")


def personal_owner(row):
    return row.get("owner_id") or next(
        (p for p in H._json(row.get("participants"), []) or [] if str(p).startswith("human:")), None
    )


def _event(c: Any, actor: Any, action: Any, target: Any, detail: Any = None):
    H.event(c, actor, action, target, detail or {})


def _audit(c: Any, actor: Any, obj: Any, before: Any, after: Any, via: Any = None):
    try:
        from . import audit_log

        audit_log.write(c, actor, obj, before, after, via)
    except Exception:  # noqa: BLE001, S110 - a bare hub database has no audit_log table; the event still records it
        pass


# ----------------------------------------------------------------------------- the viewer
class _OwnerOnly:
    """What C1 needs of an Auth when the caller has none: the owner's email, read from the database."""

    def __init__(self, c):
        from . import access

        try:
            self.owner_email = str((access._load_json(c, access.OWNER) or {}).get("email") or "").lower()
        except Exception:  # noqa: BLE001 - a bare hub database has no owner record
            self.owner_email = ""

    def identity_for_actor(self, c, actor):
        from . import teammate_access

        found = teammate_access._viewer_for(c, actor)
        if found is None:
            raise Problem("not_found", "Unknown person", 404)
        return found

    def bot_accesses(self, c, who, slugs):
        from . import teammate_access

        return teammate_access.bot_levels(c, who, slugs)


class Viewer:
    """One reader for one request: the identity, its Auth and what deciding many threads for it reads once. Never
    kept across requests (a roster or access change must count at once)."""

    def __init__(self, auth, who):
        self.auth, self.who = auth, who
        self.actor = str(getattr(who, "actor", "") or "")
        self.role = str(getattr(who, "role", "") or "")
        self._chain = self._hidden = self._shared = self._admin = self._tasks = self._standing = self._known = None
        self._vis = None
        self._open_groups = None
        self._backfill = self._many_deliveries = None
        self._threads = {}
        self._legacy = {}
        # {thread id: whether a member}, while a sidebar page reads (`_prefetch_members`)
        self._members: dict | None = None
        self._member_rows = {}  # {thread id: its member actors}, read once a request (`_member_rows`)
        self._gone: bool | None = None  # a lease of the shared Assistant whose person may not sign in (`_gone_run`)

    @property
    def is_bot(self):
        return self.role == "bot"

    @property
    def is_person(self):
        return self.role in ("human", "owner")

    @property
    def runner_turn(self):
        """A bot that is not an external agent reads by its attempt's grant (none without an attempt)."""
        return self.is_bot and not getattr(self.who, "agent", "")

    def in_good_standing(self, c):
        """A person who left, or whose sign-in is off (the owner's never is), reads nothing (auth.standing)."""
        if self._standing is None:
            from .auth import standing

            barred = standing(c, H.actor_id(self.actor)) if self.actor.startswith("human:") else ""
            self._standing = not (barred == "left" or (barred == "off" and self.role != "owner"))
        return self._standing

    def auth_or_db(self, c):
        return self.auth if self.auth is not None else _OwnerOnly(c)

    def chain(self, c):
        """The groups the viewer is in: its own and every group above it."""
        if self._chain is None:
            from . import views

            roster = views.roster(c, shared=True)
            if self.is_bot:
                own = P.team_of(H.actor_id(self.actor), views.entries(c, shared=True), roster) or ""
            elif self.is_person:
                own = (P.person(H.actor_id(self.actor), roster) or {}).get("team") or ""
            else:
                own = ""
            self._chain = list(P.group_chain(own, roster) or ([own] if own else []))
        return self._chain

    def open_groups(self, c):
        """Groups whose Read visibility is `Everyone` (aligned with `team` threads)."""
        if self._open_groups is None:
            from . import teammate_access

            self._open_groups = teammate_access.open_group_ids(c)
        return self._open_groups

    def member_names(self, c):
        """The `thread_members.actor` values that name this viewer: itself and its groups."""
        return [self.actor] + ["group:" + g for g in self.chain(c)]

    def known(self, c: Any):
        """Which people a thread answer may name to this viewer (teammate_access.Known), asked once a request."""
        if self._known is None:
            from . import teammate_access

            self._known = teammate_access.Known(c, self.who, self.auth)
        return self._known

    def hidden_read(self, c):
        """Every teammate whose Home this viewer may not read."""
        if self._hidden is None:
            from . import teammate_access

            if not (self.is_person or self.is_bot):
                self._hidden = None
                return set(teammate_access.all_actors(c)) | {"group:" + g for g in _group_ids(c)}
            self._hidden = teammate_access.hidden(c, self.who, "read", auth=self.auth)
        return self._hidden

    def can_read_home(self, c, owner):
        if not owner or not (self.is_person or self.is_bot):
            return False
        if self._hidden is not None:
            return owner not in self._hidden
        from . import teammate_access

        try:
            return teammate_access.can(c, self.who, "read", owner, auth=self.auth)
        except (ValueError, KeyError, Problem):
            return False

    def shared_slugs(self, c, slugs):
        """Of these bots, those whose legacy shared-room history this viewer reads (rooms.shared_member_bots)."""
        if not self.actor.startswith("human:"):
            return set()
        if self._shared is None:
            self._shared = {}
        wanted = [s for s in dict.fromkeys(slugs) if s not in self._shared]
        if wanted:
            from . import rooms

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

    def admin(self, c):
        if self._admin is None:
            from . import teammate_access

            self._admin = teammate_access.is_admin(c, self.who, self.auth)
        return self._admin

    def vis(self, c):
        """Canonical `visibility.Viewer` snapshot for this request."""
        if self._vis is None or self._vis.c is not c:
            from . import visibility

            self._vis = visibility.viewer_for(c, self.auth, self.who)
        return self._vis


def _group_ids(c: Any):
    from . import views

    return list((views.roster(c, shared=True).get("org_groups") or {}).keys())


def viewer(auth: Any, who: Any) -> Viewer:
    return who if isinstance(who, Viewer) else Viewer(auth, who)


def _as_viewer(principal: Any):
    if isinstance(principal, Viewer):
        return principal
    if hasattr(principal, "actor") and hasattr(principal, "role"):
        return Viewer(None, principal)
    return None


def actor_viewer(c: Any, actor: Any):
    """A viewer for an actor named by a message (a mention, a member), without elevating it."""
    from . import teammate_access

    who = teammate_access._viewer_for(c, actor) if str(actor).startswith(("bot:", "human:")) else None
    return Viewer(None, who) if who is not None else None


# ----------------------------------------------------------------------------- C1 in Python
def _task_readable(c: Any, v: Any, task_id: Any):
    if not task_id:
        return True
    # Who reads a task never depends on its tags, so none are read here (task_privacy.prime_rooms primes the rows).
    if v.auth is not None:
        try:
            v.auth.task(c, v.who, task_id, tags=False)
            return True
        except Problem:
            return False
    row = H.task_untagged(c, task_id)
    return bool(row) and H.task_private_readable(c, v.actor, row)


def _member_sql(names):
    return "SELECT 1 FROM thread_members WHERE thread_id=? AND actor IN (%s) LIMIT 1" % ",".join("?" * len(names))


def _is_member(c: Any, v: Any, thread_id: Any):
    if v._members is not None and thread_id in v._members:
        return v._members[thread_id]
    names = v.member_names(c)
    # prime_members seeds these rows for a page's threads, so each check that follows reads none of them again.
    return read_cache.one(c, _member_sql(names), (thread_id, *names)) is not None


def _bot_grant(c, v, row):
    root = row.get("root_id") or row["id"]
    return (
        c.execute(
            "SELECT 1 FROM attempt_conversations ac JOIN conversations g ON g.id=ac.conversation_id "
            "WHERE ac.attempt_id=? AND (g.id=? OR COALESCE(g.root_id,g.id)=?) LIMIT 1",
            (getattr(v.who, "attempt_id", "") or "", row["id"], root),
        ).fetchone()
        is not None
    )


_MISSING = (404, "not_found", "Thread not found")


def _gone_run(c, v):
    """A lease of the shared Assistant whose person may no longer sign in (rooms.run_scope "gone") reads no thread: a
    deny only, never a wider read. Decided from the lease alone, whatever form the caller passes. Asked once a request."""
    if v._gone is None:
        who = v.who
        lease = getattr(who, "attempt_id", "")
        if lease and H.assistant_actor(c) in (v.actor, getattr(who, "task_actor", "")):
            from . import rooms

            v._gone = rooms.run_scope(c, who.attempt_id)[0] == "gone"
        else:
            v._gone = False
    return v._gone


def _participates(actor, root):
    """The actor is named on the root's participants list."""
    return actor in (root.get("participants") or [])


def _room_bot_is(root, actor):
    """The root is this bot's own room (rooms.room_bot: its personal or shared room, or a meeting it is in)."""
    from . import rooms

    return rooms.room_bot(root) == H.actor_id(actor)


def _strategy_refused(v, root):
    """The owner's Strategy chat belongs to the owner seat (backend/assistant.py move_strategy_room)."""
    return root.get("room_key") == STRATEGY_ROOM and v.role != "owner"


def _legacy_reader(c, v, thread_id):
    """The viewer is one of a migrated Home's shared room's old readers, who read that history alone (spec section 4)."""
    found = _legacy_home(c, v, thread_id)
    return bool(found) and bool(v.shared_slugs(c, sorted(found["slugs"])))


def chain_only(c: Any, v: Any, row: Any) -> bool:
    """Whether `v` reads this private Tico-native thread SOLELY via org-chain / Owner / Admin authority (Guard S3)."""
    from . import visibility

    v = viewer(None, v)
    row = thread_row(c, row)
    if row is None or not v.is_person or not v.vis(c).direct_human:
        return False
    root = root_of(c, row) or row
    audience = audience_of(root)
    if audience == "task":
        tid = row.get("task_id") or root.get("task_id")
        if not tid:
            return False
        trow = H.task_untagged(c, tid)
        return bool(trow and visibility.task_chain_only(c, v.auth, v.who, trow))
    if audience not in ("personal", "members", "participants"):
        return False
    if audience == "members":
        normal = _is_member(c, v, root["id"])
    elif audience == "personal":
        key = root.get("room_key") or ""
        normal = (
            (bool(key) and v.actor == personal_owner(root))
            or (key in ("", "assistant") and _is_member(c, v, root["id"]))
        ) and not _strategy_refused(v, root)
    else:
        normal = _participates(v.actor, root)
    return not normal and visibility.thread_chain_readable(c, v.vis(c), root)


def denial(c: Any, v: Any, row: Any):
    """None when the viewer reads this thread, else (status, code, message) for why not: always a 404, since an
    unreadable thread is never confirmed to exist. The one Python rendering of C1; `readable`, `require` and
    Auth.conversation all ask it."""
    v = viewer(None, v)
    row = thread_row(c, row)
    if row is None or row.get("deleted_at"):
        return _MISSING
    if v.is_person and not v.in_good_standing(c):
        return _MISSING
    if _gone_run(c, v):
        return _MISSING
    from .live_privacy import sources
    from .task_privacy import actor as principals

    index = sources(c)
    root = root_of(c, row) or row  # a thread's root is never None
    from . import relationship_runs

    if v.actor == relationship_runs.ACTOR:
        bound = v.auth.relationship_scope(c, v.who) if v.auth else None
        if not bound or not root:
            return _MISSING
        if root["id"] != bound.room:
            task_id = row.get("task_id") or root.get("task_id")
            if task_id and not relationship_runs.task_matches(c, bound, {"id": task_id}):
                return _MISSING
            sponsor = relationship_runs.source_viewer(c, v.auth, bound, root)
            return denial(c, Viewer(v.auth, sponsor), row) if sponsor else _MISSING
    if not index.conversation_readable(principals(v.who), row["id"]):
        return _MISSING
    task_id = row.get("task_id") or root.get("task_id")
    if task_id and not _task_readable(c, v, task_id):
        return _MISSING
    audience = audience_of(root)
    if audience == "task":
        return None if task_id else _MISSING
    if audience == "entity":
        return None if v.is_person and _entity_readable(c, v, root) else _MISSING
    if v.is_bot:
        return _bot_denial(c, v, row, root, audience)
    if not v.is_person:
        return _MISSING
    # A meeting's chat is read by whoever reads the meeting (live_privacy, checked above).
    if audience in ("meeting", "company"):
        return None
    if audience == "team":
        gid = root.get("audience_group_id")
        return None if v.role == "owner" or gid in v.chain(c) or (gid and gid in v.open_groups(c)) else _MISSING
    from . import visibility

    if audience == "members":
        return None if _is_member(c, v, root["id"]) or visibility.thread_chain_readable(c, v.vis(c), root) else _MISSING
    if audience == "home":
        if v.can_read_home(c, home_owner(root)):
            return None
        # A migrated Home also opens (its root only) to its shared room's old readers, for that history alone.
        return None if row["id"] == root["id"] and _legacy_reader(c, v, root["id"]) else _MISSING
    if audience == "shared":
        bot = H.actor_id(home_owner(root) or "")
        return None if bot and v.shared_slugs(c, [bot]) else _MISSING
    if audience == "personal":
        # A keyed personal room (a bot's 1:1 personal chat, Strategy) is strictly its owner's (ignoring stray
        # thread_members rows), except an Assistant room (`room_key='assistant'`) which also honors explicit
        # thread_members (when no private call is active); a DM (no room_key) reads by its membership.
        # Untainted personal rooms & DMs also admit direct-human org-chain managers, Admins, and Owner (Guards S1-S4/S11).
        key = root.get("room_key") or ""
        normal = (bool(key) and v.actor == personal_owner(root)) or (
            key in ("", "assistant") and _is_member(c, v, root["id"])
        )
        if normal and not _strategy_refused(v, root):
            return None
        return None if visibility.thread_chain_readable(c, v.vis(c), root) else _MISSING
    # participants: Guard S4 — never admit bare `role == "owner"` without `direct_human=True`;
    # untainted chain reads (including Owner/Admin browser sessions) go through `thread_chain_readable`.
    if root.get("personal_tainted"):
        return None if _participates(v.actor, root) else _MISSING
    return None if _participates(v.actor, root) or visibility.thread_chain_readable(c, v.vis(c), root) else _MISSING


def _bot_denial(c, v, row, root, audience):
    """C1 for a bot. Every bot reads by membership, participation, its Home or one it reads, or a task it may read.
    An internal bot (an AI employee, in a turn) also reads what a person in its seat reads: every company thread and
    its own group's team threads (nested groups included), and the thread tree its turn was woken for. An external
    agent (agent token) never gets company or team standing read: there only its participation counts."""
    from .auth import _own_ask_to_a_person

    if v.runner_turn and _bot_grant(c, v, row):
        return None
    if _bot_standing(c, v, root, audience) or _own_ask_to_a_person(v.who, row):
        return None
    return _MISSING


def _bot_standing(c, v, root, audience):
    if audience == "shared":
        return (not v.runner_turn) and (_participates(v.actor, root) or home_owner(root) == v.actor)
    if audience == "personal":
        if v.runner_turn:
            return (not root.get("room_key")) and _is_member(c, v, root["id"])
        return (
            (_participates(v.actor, root) or _room_bot_is(root, v.actor))
            if root.get("room_key")
            else (_is_member(c, v, root["id"]) or _participates(v.actor, root))
        )
    if audience == "company":
        return v.runner_turn or _participates(v.actor, root)
    if audience == "team":
        return (v.runner_turn and root.get("audience_group_id") in v.chain(c)) or _participates(v.actor, root)
    return audience_has(c, root, v.actor, viewer_=v)


def audience_has(c: Any, thread: Any, actor: Any, *, viewer_: Any = None):
    """Whether `actor` is in the thread's audience: who a mention reaches, who a wake may start, who an agent reads.
    For a person it is C1; for a bot it is whether it may be granted the thread (its Home, a membership, a public
    thread it may see, a task it may read)."""
    root = root_of(c, thread)
    if root is None:
        return False
    v = viewer_ or actor_viewer(c, actor)
    if v is None:
        return False
    if not v.is_bot:
        return denial(c, v, root) is None
    audience = audience_of(root)
    if audience == "entity":
        return False
    if audience == "task":
        return _task_readable(c, v, root.get("task_id"))
    if _participates(actor, root):
        return True
    # A meeting's chat reaches the bots in it (live_privacy decides who reads the meeting).
    if audience == "meeting":
        return _room_bot_is(root, actor)
    if audience == "members" and _is_member(c, v, root["id"]):
        return True
    if audience == "personal":
        return _room_bot_is(root, actor) if root.get("room_key") else _is_member(c, v, root["id"])
    if audience == "home":
        owner = home_owner(root)
        return owner == actor or v.can_read_home(c, owner)
    if audience == "shared":
        return home_owner(root) == actor
    if audience == "company":
        return True
    if audience == "team":
        from . import teammate_access

        return actor in teammate_access.group_member_actors(c, root.get("audience_group_id") or "")
    return False


def readable(c, v, thread_or_message):
    """Whether the viewer reads this thread (a row, dict or id) or message (a dict with `conversation_id`)."""
    v = viewer(None, v)
    value = thread_or_message
    if isinstance(value, str):
        thread = thread_row(c, value)
        if thread is not None:
            return denial(c, v, thread) is None
        message = H.message(c, value, include_deleted=False)
        return bool(message) and message_readable(c, v, message)
    value = dict(value)
    if "conversation_id" in value and "sender_id" in value:
        return message_readable(c, v, value)
    return denial(c, v, value) is None


def thread_readable(c: Any, v: Any, thread: Any):
    """Cached per viewer: a timeline or SSE batch asks about the same thread many times. `thread` is its id, or its row
    when a list already holds the row (no second read of it)."""
    key = thread if isinstance(thread, str) else thread["id"]
    if key not in v._threads:
        v._threads[key] = denial(c, v, thread) is None
    return v._threads[key]


# The rooms holding shared-room history, one seek each in the partial index of those messages (a loose index scan: the
# next room after the last), never a pass over every conversation or every such message; then the Homes among them,
# by id, and their threads.
_NEXT_LEGACY_ROOM = (
    "SELECT MIN(lm.conversation_id) FROM messages lm WHERE lm.legacy_audience IS NOT NULL AND lm.conversation_id>"
)
LEGACY_HOMES_SQL = (
    f"WITH RECURSIVE legacy(id) AS (SELECT ({_NEXT_LEGACY_ROOM}'') UNION ALL "
    f"SELECT ({_NEXT_LEGACY_ROOM}legacy.id) FROM legacy WHERE legacy.id IS NOT NULL) "
    "SELECT x.id, r.id, r.owner_id FROM legacy CROSS JOIN conversations r ON r.id=legacy.id "
    "CROSS JOIN conversations x ON x.root_id=r.id WHERE r.audience='home'"
)


def _legacy_homes(c):
    """{thread id: (root id, owner)} for every thread of a migrated Home that still holds shared-room history: one
    query per snapshot (read_cache), so a page of messages checks each against a dict."""
    from . import read_cache

    def build():
        return {r[0]: (r[1], r[2]) for r in c.execute(LEGACY_HOMES_SQL)}

    return read_cache.value(c, ("threads_legacy_homes",), build, shared=True)


def legacy_home(c, conversation_id):
    """For a thread of a migrated Home that still holds shared-room history: {"root", "owner", "slugs"} (its root, the
    Home's owner and the bots whose old readers read that history), else None."""
    found = _legacy_homes(c).get(conversation_id)
    if found is None:
        return None
    from . import read_cache

    slugs = read_cache.value(
        c,
        ("threads_legacy_slugs", found[0]),
        lambda: {
            str(r[0])[len("shared:") :]
            for r in c.execute(
                "SELECT DISTINCT legacy_audience FROM messages WHERE conversation_id=? AND legacy_audience LIKE 'shared:%'",
                (found[0],),
            )
        },
    )
    return {"root": found[0], "owner_id": found[1], "slugs": set(slugs)}


def _legacy_home(c, v, conversation_id):
    if conversation_id not in v._legacy:
        v._legacy[conversation_id] = legacy_home(c, conversation_id)
    return v._legacy[conversation_id]


def legacy_reader_only(c, v, thread):
    """A person who opens a migrated Home only as one of its shared room's old readers (no Home Read): they see the
    history they read before and nothing new (spec section 4)."""
    if not v.is_person:
        return False
    found = _legacy_home(c, v, thread["id"])
    return bool(found) and not v.can_read_home(c, found["owner_id"]) and _legacy_reader(c, v, thread["id"])


def legacy_hidden(c, v, message):
    """A message of a migrated Home this viewer may not read: shared-room history is read by exactly its old readers
    (evaluated live: room members for people; participants and the room's bot for an agent, any thread a run is
    granted), and everything new by the Home's Read audience."""
    message = message or {}
    legacy = message.get("legacy_audience")
    if legacy and str(legacy).startswith("shared:"):
        slug = str(legacy)[len("shared:") :]
        if v.is_bot:
            thread = thread_row(c, message.get("conversation_id"))
            if thread is None:
                return True
            if v.runner_turn and _bot_grant(c, v, thread):
                return False
            return not (_participates(v.actor, root_of(c, thread) or {}) or v.actor == "bot:" + slug)
        return slug not in v.shared_slugs(c, [slug])
    if not v.is_person or not message.get("conversation_id"):
        return False
    found = _legacy_home(c, v, message["conversation_id"])
    return bool(found) and not v.can_read_home(c, found["owner_id"])


def legacy_gate(c, principals, message):
    """The migrated-Home rule for the per-message check (task_privacy.message_readable), which the legacy readers
    (/conversations, inboxes, claims) pass: each person principal is checked as `legacy_hidden` does. A bot principal
    there acts in a run, which reads by its grant."""
    message = dict(message or {})
    cid = message.get("conversation_id")
    names = principals if isinstance(principals, tuple) else (principals,)
    people = [a for a in names if str(a).startswith("human:")]
    if not cid or not people or cid not in _legacy_homes(c):
        return True
    if "legacy_audience" not in message:
        row = c.execute("SELECT legacy_audience FROM messages WHERE id=?", (message.get("id"),)).fetchone()
        message["legacy_audience"] = row[0] if row else None
    for actor in people:
        v = actor_viewer(c, actor)
        if v is None or legacy_hidden(c, v, message):
            return False
    return True


def readable_before_deletion(c, v, message):
    """Whether the viewer read a deleted message before it went (its thread already checked): only then is its
    tombstone shown, else the quiet hidden row. The per-message check, run on the row as it stands."""
    message = dict(message)
    v = _message_reader(c, viewer(None, v), message)
    if v is None:
        return False
    if _unrestricted(message):
        return True
    from . import task_privacy

    principals = task_privacy.actor(v.who)
    try:
        return task_privacy.meeting_sources(c).message_readable(principals, message) and task_privacy.readable(
            c, principals, task_privacy.message_tasks(c, message, current=True)
        )
    except Problem:
        return False


def _message_reader(c, v, message):
    """Who a message is checked as (a relationship run as its sponsor), or None when the message's own gates refuse
    it before its restricted check: the run's sponsor or scope, or a migrated Home's history."""
    v = _message_viewer(c, v, message)
    return None if v is None or legacy_hidden(c, v, message) else v


def _unrestricted(message):
    """The row says it names nothing private (restricted=0), so its thread alone decides."""
    return message.get("restricted") == 0 and "restricted" in message


def _message_viewer(c, v, message):
    from . import relationship_runs, task_privacy

    if v.actor != relationship_runs.ACTOR:
        return v
    bound = v.auth.relationship_scope(c, v.who) if v.auth else None
    if not bound or not thread_readable(c, v, message["conversation_id"]):
        return None
    root = root_of(c, message["conversation_id"])
    if not root:
        return None
    if root["id"] == bound.room:
        return v
    sponsor = relationship_runs.source_viewer(c, v.auth, bound, root)
    if not sponsor:
        return None
    reader = Viewer(v.auth, sponsor)
    if message.get("restricted") != 0:
        principal = task_privacy.actor(v.who)
        refs = H._json(message.get("refs"), {}) or {}
        if (
            not task_privacy.page_message_readable(c, principal, refs)
            or not task_privacy.reply_pages_readable(c, principal, message)
            or not task_privacy.run_pages_readable(c, principal, refs)
        ):
            return None
        try:
            for tid in task_privacy.message_tasks(c, message, current=True):
                if not relationship_runs.task_matches(c, bound, {"id": tid}) or not _task_readable(c, reader, tid):
                    return None
        except Problem:
            return None
    return reader


def message_readable(c: Any, v: Any, message: Any, *, thread_checked: Any = False):
    v = viewer(None, v)
    message = dict(message)
    if message.get("deleted_at"):
        return False
    if not thread_checked and not thread_readable(c, v, message["conversation_id"]):
        return False
    v = _message_reader(c, v, message)
    if v is None:
        return False
    if _unrestricted(message):
        return True
    from . import task_privacy

    return task_privacy.message_readable(c, task_privacy.actor(v.who), message)


def require(c: Any, v: Any, thread_id: Any, *, write: Any = False):
    """The thread row, or 404: an unreadable thread is never confirmed to exist."""
    v = viewer(None, v)
    row = thread_row(c, thread_id)
    if row is None or denial(c, v, row) is not None:
        raise Problem("not_found", "Thread not found", 404)
    if write and not can_post(c, v, row):
        raise Problem("forbidden", "You can read this thread but not post in it", 403)
    if chain_only(c, v, row):
        from . import visibility

        root = root_of(c, row) or row
        visibility.record_chain_read(
            getattr(v.auth, "store", None),
            c,
            v.vis(c),
            "thread:" + row["id"],
            target_owner=root.get("owner_id"),
        )
    return row


def can_post(c: Any, v: Any, thread: Any):
    v = viewer(None, v)
    row = thread_row(c, thread)
    if row is None or denial(c, v, row) is not None:
        return False
    root = root_of(c, row)
    if row.get("archived_at") or root.get("archived_at") or row.get("closed_at"):
        return False
    if audience_of(root) in HOME_AUDIENCES:
        from . import teammate_access

        owner = home_owner(root)
        if v.is_bot and (owner == v.actor or (v.runner_turn and _bot_grant(c, v, row))):
            return True  # its own Home, or a reply back into the thread its run was granted
        try:
            return bool(owner) and teammate_access.can(c, v.who, "write", owner, auth=v.auth)
        except (ValueError, KeyError, Problem):
            return False
    if audience_of(root) == "meeting":
        return False
    # Guard S4/S11 + Blocker 2: org-chart / Owner / Admin chain-only access is strictly READ-ONLY (including task threads).
    if chain_only(c, v, row):
        return False
    # Should-fix 6: Group Write policy governs posting for ALL humans (members & non-members alike) on `team` threads.
    if audience_of(root) == "team" and v.is_person:
        gid = root.get("audience_group_id")
        if gid:
            from . import teammate_access

            try:
                if not teammate_access.can(c, v.who, "write", "group:" + gid, auth=v.auth):
                    return False
            except (ValueError, KeyError, Problem):
                return False
    if (
        audience_of(root) == "personal"
        and root.get("room_key")
        and v.is_person
        and v.actor != personal_owner(root)
        and not (root.get("room_key") == "assistant" and _is_member(c, v, root["id"]))
    ):
        return False
    return True


def can_manage(c, v, thread):
    v = viewer(None, v)
    row = thread_row(c, thread)
    if row is None or denial(c, v, row) is not None:
        return False
    root = root_of(c, row) or row  # a thread's root is never None
    # Guard S4/S11: org-chart / Owner / Admin chain-only access is strictly READ-ONLY (never grants manage/audience mutations).
    if chain_only(c, v, row):
        return False
    if v.is_person and v.admin(c):
        return True
    if root.get("owner_id") == v.actor and audience_of(root) not in HOME_AUDIENCES:
        return True
    if audience_of(root) in HOME_AUDIENCES:
        from . import teammate_access

        owner = home_owner(root)
        return bool(owner) and teammate_access.can(c, v.who, "manage", owner, auth=v.auth)
    # prime_owners seeds these rows for a list's roots, so each row's check reads none of them again.
    return read_cache.one(c, _OWNER_SQL, (root["id"], v.actor)) is not None


_OWNER_SQL = "SELECT 1 FROM thread_members WHERE thread_id=? AND actor=? AND role='owner'"


def prime_owners(c, v, roots):
    """Seed `can_manage`'s owner check for these root rows, one query a chunk, for the rows that follow in this snapshot.
    The seeded rows are the ones that check reads: (1,) where the viewer is an owner member, else none. A Home and a
    root the viewer started are decided before that check, so they are not read."""
    if read_cache.cache(c) is None:
        return
    ids = [r["id"] for r in roots if audience_of(r) not in HOME_AUDIENCES and r.get("owner_id") != v.actor]
    found = set()
    for part in H.chunks(list(dict.fromkeys(ids))):
        found.update(
            r[0]
            for r in c.execute(
                "SELECT thread_id FROM thread_members WHERE actor=? AND role='owner' AND thread_id IN (%s)"
                % ",".join("?" * len(part)),
                (v.actor, *part),
            )
        )
    read_cache.prime(c, _OWNER_SQL, {(i, v.actor): (1,) if i in found else None for i in ids})


# ----------------------------------------------------------------------------- C1 as SQL and for SSE
def _grant_sql(v, id_sql, root_sql, t):
    """SQL: the thread is in a tree the bot's turn was granted (_bot_grant)."""
    return (
        f"COALESCE({root_sql},{id_sql}) IN (SELECT COALESCE(g.root_id,g.id) FROM {t('attempt_conversations')} "
        f"ac JOIN {t('conversations')} g ON g.id=ac.conversation_id WHERE ac.attempt_id="
        f"{_q(getattr(v.who, 'attempt_id', '') or '')})"
    )


def _participant_sql(r, me):
    """SQL: the viewer is on root `r`'s participants list (_participates)."""
    return f"EXISTS (SELECT 1 FROM {_PARTICIPANTS.format(r=r)} WHERE value={me})"


def _member_sql_term(t, r, names):
    """SQL: the viewer, or a group it is in, is a member of root `r` (_is_member)."""
    return f"EXISTS (SELECT 1 FROM {t('thread_members')} tm WHERE tm.thread_id={r}.id AND tm.actor IN {names})"


def _strategy_sql(r, owner):
    """SQL: root `r` is not the Strategy chat, or the viewer holds the owner seat (_strategy_refused)."""
    return f"(COALESCE({r}.room_key,'')<>'{STRATEGY_ROOM}' OR {1 if owner else 0})"


def entity_readers(c, who, auth=None):
    if auth is not None:
        who = auth.run_viewer(c, who)
    return tuple(dict.fromkeys(a for a in (who.actor, getattr(who, "task_actor", "")) if a))


def entity_scope(c, v, root, inner=lambda name: name):
    """The common entity and inbox gate for direct, SQL and batched thread reads: worked out once per reader, alias
    and table naming per read snapshot (read_cache), since a page of thread reads asks it once per thread."""
    key = ("entity_scope", v.who, v.is_person, root, inner("entity_sources"))
    return read_cache.value(c, key, lambda: _entity_scope(c, v, root, inner))


def _entity_scope(c, v, root, inner):
    from . import channel_hooks
    from .entities import visible

    if not v.is_person or not v.in_good_standing(c):
        return "0"
    readers = entity_readers(c, v.who, v.auth)
    if not readers:
        return "0"
    terms = [f"{root}.deleted_at IS NULL", f"{root}.entity_id IS NOT NULL"]
    for actor in readers:
        boxes = [box["id"] for box in channel_hooks.mail().mailboxes_for(c, actor) if box["id"]]
        if not boxes:
            return "0"
        terms.append(f"{root}.connection_id IN {_qlist(boxes)}")
        clause, params = visible.clause(
            visible.reader(c, actor), entity_id=f"{root}.entity_id", sources=inner("entity_sources")
        )
        terms.append(clause.replace("?", "{}").format(*map(_q, params)))
    return " AND ".join(terms)


def _entity_readable(c, v, root):
    scope = entity_scope(c, v, "er")
    return c.execute(f"SELECT 1 FROM conversations er WHERE er.id=? AND ({scope})", (root["id"],)).fetchone()


def outside_audit_gate(kind, ident, inboxes, inner=lambda name: name):
    """Thread and message audit entries inherit the source inbox of the root, including after deletion."""
    rooms, messages = inner("conversations"), inner("messages")
    return (
        f"NOT EXISTS (SELECT 1 FROM {rooms} t JOIN {rooms} root ON root.id=coalesce(t.root_id,t.id) "
        f"WHERE t.id=CASE {kind} WHEN 'thread' THEN {ident} WHEN 'message' THEN "
        f"(SELECT conversation_id FROM {messages} WHERE id={ident}) END "
        f"AND root.audience='entity' AND root.connection_id NOT IN {inboxes})"
    )


def readable_sql(
    c: Any,
    v: Any,
    alias: Any = "conversations",
    *,
    inner: Any = None,
    tasks: Any = "SELECT id FROM tasks",
    meeting: Any = None,
    conversation: Any = None,
    only: Any = None,
    per_row: Any = False,
):
    """A SQL boolean over a conversations row named `alias` (bare columns when alias is ''): the thread is readable.

    `inner(table)` names an unfiltered table (tico sql's temp views); `tasks` is a SELECT of the task ids the viewer
    reads (tico sql passes its filtered view); `meeting(id_sql)` renders the meeting-room check (tico sql's function),
    and without it meeting threads are left to Python (`readable_ids`). `conversation(id_sql)`, when given, is the
    meeting-provenance check every thread also passes. `only` (readable_ids) is every stored audience the roots of
    the rows asked about have (None for a root that predates threads), plus "home" when a row is a Home itself: the
    Home and legacy terms no such row can take are rendered false without reading what they need (every teammate's
    access, every bot's shared room), which only ever narrows.

    `per_row` (a person's check, with none of the options above, over alias r or s): the same answer, tested row by row (the row's root
    and task looked up by id) rather than against every readable root and task, built whole for each statement. For a
    statement that tests few rows: building those lists reads every conversation and task."""
    v = viewer(None, v)
    if _gone_run(c, v):
        return "0"
    plain = inner is None and meeting is None and conversation is None and tasks == "SELECT id FROM tasks"
    per_row = per_row and plain and alias in ("r", "s")  # never rd or rt, which its own subqueries name
    t = inner or (lambda name: name)
    x = (alias + ".") if alias else ""
    me = _q(v.actor)
    root_id = f"COALESCE({x}root_id,{x}id)"
    names = _qlist(v.member_names(c))
    fence = f"({x}task_id IS NULL OR {x}task_id IN ({tasks}))"
    entity = only is None or "entity" in only
    non_entity = "1"

    def scoped(out):
        # `conversation(id_sql)`: the meeting-provenance check every thread also passes
        return f"({out}) AND {conversation(x + 'id')}" if conversation else out

    if entity and (v.is_bot or meeting):
        non_entity = f"{root_id} NOT IN (SELECT er.id FROM {t('conversations')} er WHERE er.audience='entity')"
        fence += f" AND {non_entity}" if v.is_bot else f" AND ({non_entity} OR {x}deleted_at IS NULL)"
    if v.is_bot:
        internal = v.runner_turn
        grant = _grant_sql(v, x + "id", x + "root_id", t) if internal else "0"
        part_each = f"json_each(CASE WHEN json_valid({x}participants) THEN {x}participants END)"
        own_ask = (
            f"({x}kind='ask' AND {x}task_id IS NULL AND {x}participants IS NOT NULL AND json_valid({x}participants) "
            f"AND json_array_length({x}participants)=2 AND EXISTS (SELECT 1 FROM {part_each} "
            f"WHERE value={me}) AND (SELECT count(*) FROM {part_each} "
            f"WHERE value LIKE 'human:%')=1)"
        )
        slug = _q(H.actor_id(v.actor))
        room_bot = (
            "(SELECT substr(value,5) FROM json_each("
            "CASE WHEN json_valid(r.participants) AND json_type(r.participants)='array' THEN r.participants END"
            ") WHERE value LIKE 'bot:%' LIMIT 1)"
        )
        hidden = v.hidden_read(c)
        home_bot = (
            f"(r.owner_id IS NOT NULL AND r.owner_id NOT IN {_qlist(sorted(hidden))})" if hidden is not None else "0"
        )
        participant = _participant_sql("r", me)
        if internal:
            # An internal bot reads company threads and its own group's team threads; shared rooms and keyed personal
            # rooms stay turn-grant only, and unkeyed personal DMs require explicit thread_members membership.
            standing = (
                f"(COALESCE(r.audience,'participants') NOT IN ('shared','personal') AND {participant}) "
                f"OR r.audience='company' "
                f"OR (r.audience='team' AND r.audience_group_id IN {_qlist(v.chain(c))})"
            )
            personal_term = (
                f"(r.audience='personal' AND COALESCE(r.room_key,'')='' AND {_member_sql_term(t, 'r', names)})"
            )
        else:
            standing = f"{participant} OR (r.audience='shared' AND r.owner_id={me})"
            personal_term = (
                f"(r.audience='personal' AND ((COALESCE(r.room_key,'')='' AND {_member_sql_term(t, 'r', names)}) "
                f"OR (COALESCE(r.room_key,'')<>'' AND {room_bot}={slug})))"
            )
        terms = (
            f"({grant} OR {own_ask} OR {root_id} IN (SELECT r.id FROM {t('conversations')} r WHERE "
            f"(r.task_id IS NULL OR r.task_id IN ({tasks})) AND (r.audience<>'task' OR r.task_id IS NOT NULL) AND ("
            f"r.audience='task' OR {standing} OR (r.audience='home' AND (r.owner_id={me} OR {home_bot})) "
            f"OR (r.audience='members' AND {_member_sql_term(t, 'r', names)}) "
            f"OR {personal_term})))"
        )
        return scoped(f"({terms}) AND {fence}")
    owner = v.role == "owner"
    person = v.is_person
    homes = only is None or "home" in only
    shared_needed = only is None or "shared" in only or "home" in only
    chain = _qlist(v.chain(c)) if person else "()"
    hidden = v.hidden_read(c) if (person or v.is_bot) and homes else None
    r = "rd" if per_row else "r"  # the root's alias: one a caller's own row (often `r`) never has, when correlated
    home = f"{r}.owner_id IS NOT NULL AND {r}.owner_id NOT IN {_qlist(sorted(hidden))}" if hidden is not None else "0"
    member = _member_sql_term(t, r, names)
    meeting_term = meeting(f"{r}.id") if meeting else "0"
    entity_term = entity_scope(c, v, r, t) if entity else "0"
    strategy = _strategy_sql(r, owner)
    shared = sorted(v.shared_slugs(c, [b["id"] for b in H.bot_roster(c)])) if person and shared_needed else []
    first_human = _FIRST_HUMAN.format(r=r)
    task_root = f"{r}.task_id IS NOT NULL" if per_row else f"({r}.task_id IS NOT NULL AND {r}.task_id IN ({tasks}))"
    from . import visibility

    chain_sql = visibility.thread_chain_sql(c, v.vis(c), r, t)
    direct_participant = _participant_sql(r, me)
    open_groups = _qlist(sorted(v.open_groups(c))) if person else "()"
    team_term = "1" if owner else f"({r}.audience_group_id IN {chain} OR {r}.audience_group_id IN {open_groups})"
    root = (
        f"CASE COALESCE({r}.audience,'participants') "
        f"WHEN 'company' THEN {1 if person else 0} "
        f"WHEN 'team' THEN {team_term} "
        f"WHEN 'members' THEN ({member} OR {chain_sql}) "
        f"WHEN 'task' THEN {task_root} "
        f"WHEN 'home' THEN {home} "
        f"WHEN 'shared' THEN substr(COALESCE({r}.owner_id,''),5) IN {_qlist(shared)} "
        f"WHEN 'personal' THEN ((((COALESCE({r}.room_key,'')<>'' AND COALESCE({r}.owner_id,{first_human})={me}) "
        f"OR (COALESCE({r}.room_key,'') IN ('','assistant') AND {member})) AND {strategy}) OR {chain_sql}) "
        f"WHEN 'participants' THEN (CASE WHEN COALESCE({r}.personal_tainted,0)<>0 THEN {direct_participant} "
        f"ELSE ({direct_participant} OR {chain_sql}) END) "
        f"WHEN 'meeting' THEN {meeting_term} "
        f"WHEN 'entity' THEN ({entity_term}) ELSE 0 END"
    )
    if not person or not v.in_good_standing(c):
        return "0"
    bound = f" OR ({non_entity} AND {meeting(x + 'id')})" if meeting else ""
    # A migrated Home's root also opens to its shared room's old readers (legacy_reader_only).
    if shared:
        bound += (
            f" OR {x}id IN (SELECT lm.conversation_id FROM {t('messages')} lm JOIN {t('conversations')} lr ON "
            f"lr.id=lm.conversation_id WHERE lr.audience='home' AND lm.legacy_audience IN "
            f"{_qlist(['shared:' + s for s in shared])})"
        )
    if per_row:
        return (
            f"(EXISTS (SELECT 1 FROM conversations rd WHERE rd.id={root_id} AND ({root})){bound}) "
            f"AND ({x}task_id IS NULL OR EXISTS (SELECT 1 FROM tasks rt WHERE rt.id={x}task_id))"
        )
    return scoped(f"({root_id} IN (SELECT r.id FROM {t('conversations')} r WHERE {root}){bound}) AND {fence}")


def message_sql(c: Any, v: Any, alias: Any = "messages", *, legacy_slugs: Any = None, inner: Any = None):
    """A SQL boolean over a messages row: its legacy audience admits the viewer. (The thread term and the
    restricted check stay the caller's.) `legacy_slugs` is the viewer's readable shared bots when known."""
    v = viewer(None, v)
    t = inner or (lambda name: name)
    x = (alias + ".") if alias else ""
    if v.is_bot:
        # Shared-room history: the room's bot, a participant, or (an internal bot) any thread its turn is granted.
        granted = ""
        if v.runner_turn:
            granted = (
                f" OR {x}conversation_id IN (SELECT gx.id FROM {t('conversations')} gx WHERE "
                f"{_grant_sql(v, 'gx.id', 'gx.root_id', t)})"
            )
        return (
            f"({x}legacy_audience IS NULL OR substr({x}legacy_audience,8)={_q(H.actor_id(v.actor))} OR EXISTS "
            f"(SELECT 1 FROM {t('conversations')} lr, {_PARTICIPANTS.format(r='lr')} WHERE "
            f"lr.id={x}conversation_id AND value={_q(v.actor)}){granted})"
        )
    slugs = [
        r[0][len("shared:") :]
        for r in c.execute("SELECT DISTINCT legacy_audience FROM messages WHERE legacy_audience LIKE 'shared:%'")
    ]
    if legacy_slugs is None:
        legacy_slugs = v.shared_slugs(c, slugs)
    # Everything new in a migrated Home is read by its Read audience, whoever read the old room.
    blocked = sorted("bot:" + s for s in slugs if not v.can_read_home(c, "bot:" + s))
    new = f"{x}legacy_audience IS NULL"
    if blocked:
        new += (
            f" AND {x}conversation_id NOT IN (SELECT lx.id FROM {t('conversations')} lx JOIN {t('conversations')} lr ON "
            f"lr.id=COALESCE(lx.root_id,lx.id) WHERE lr.audience='home' AND lr.owner_id IN {_qlist(blocked)})"
        )
    return f"(({new}) OR substr({x}legacy_audience,8) IN {_qlist(sorted(legacy_slugs))})"


def readable_ids(c, v, ids):
    """The SSE rendering: of these thread ids, those the viewer reads. One query over the ids, then the per-thread
    meeting and task checks Python owns, for the few that need them."""
    v = viewer(None, v)
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return set()
    from . import relationship_runs
    from .live_privacy import sources
    from .task_privacy import actor as principals

    if v.actor == relationship_runs.ACTOR:
        return {cid for cid in ids if thread_readable(c, v, cid)}
    out = set()
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        marks = ",".join("?" * len(part))
        rows = c.execute(
            f"SELECT x.id, COALESCE(r.audience,'participants') AS audience, x.task_id, "
            f"r.audience AS stored, x.audience AS own "
            f"FROM conversations x JOIN conversations r ON r.id=COALESCE(x.root_id,x.id) "
            f"WHERE x.id IN ({marks})",
            part,
        ).fetchall()
        # The terms only these rows can take (an id missing here is decided by nothing below).
        only = (
            {r["stored"] or "participants" for r in rows} | {"home" for r in rows if r["own"] == "home"}
            if c.in_transaction
            else None
        )
        candidates = {
            r["id"]
            for r in c.execute(
                f"SELECT x.id FROM conversations x WHERE x.id IN ({marks}) AND "
                + readable_sql(c, v, "x", tasks="SELECT id FROM tasks", only=only),
                part,
            )
        }
        for row in rows:
            cid = row["id"]
            if v.is_bot and row["audience"] == "entity":
                v._threads[cid] = False
                continue
            needs_python = row["audience"] in ("entity", "meeting", "task") or row["task_id"] or v.is_bot
            if cid in candidates and not needs_python:
                if sources(c).conversation_readable(principals(v.who), cid):
                    out.add(cid)
                v._threads[cid] = cid in out
            elif cid in candidates or row["audience"] == "meeting":
                if thread_readable(c, v, cid):
                    out.add(cid)
            else:
                v._threads[cid] = False
    return out


# Split out by task 4968 (M-3a). threads re-exports every name, so `threads.view` and `from .threads import
# view` callers are unchanged; the modules read threads' names at call time (`T.<name>`), so a patch of
# `threads.<name>` reaches them too.
from .thread_mutations import (
    MAX_EMOJI as MAX_EMOJI,
    MAX_REACTIONS_PER_MESSAGE as MAX_REACTIONS_PER_MESSAGE,
    _reactable as _reactable,
    _carrier_message as _carrier_message,
    react as react,
    unreact as unreact,
    reactions as reactions,
    _require_thread as _require_thread,
    _root_for_membership as _root_for_membership,
    _public_member as _public_member,
    _with_participants as _with_participants,
    refuse_while_private_call as refuse_while_private_call,
    add_member as add_member,
    _newly_reading as _newly_reading,
    _joined as _joined,
    remove_member as remove_member,
    members as members,
    follow as follow,
    unfollow as unfollow,
    set_audience as set_audience,
    set_retention as set_retention,
    update as update,
    delete_problem as delete_problem,
    delete as delete,
    _clear_tree_words as _clear_tree_words,
)
from .thread_reads import (
    mark_read as mark_read,
    _read_to as _read_to,
    task_opened as task_opened,
    mark_all_read as mark_all_read,
    unread_message_sql as unread_message_sql,
    unread as unread,
    DM_WITH_SHOWN as DM_WITH_SHOWN,
    _SUBTREE as _SUBTREE,
    _SUBTREE_OPEN as _SUBTREE_OPEN,
    FINISHED_TASKS as FINISHED_TASKS,
    _finish_sql as _finish_sql,
    revived_roots as revived_roots,
    REVIVED_CHUNK as REVIVED_CHUNK,
    revived_within as revived_within,
    revival_scope as revival_scope,
    _revived_roots as _revived_roots,
    _revival_checked as _revival_checked,
    prime_checks as prime_checks,
    task_open_sql as task_open_sql,
    task_hidden as task_hidden,
    _subtree_mark as _subtree_mark,
    MANY_DELIVERIES as MANY_DELIVERIES,
    _many_deliveries as _many_deliveries,
    _subtree_unread_sql as _subtree_unread_sql,
    subtree_summaries as subtree_summaries,
    _backfill_floor as _backfill_floor,
    unread_dms as unread_dms,
)
from .thread_edits import (
    _own_say as _own_say,
    _revise as _revise,
    _has_jobs as _has_jobs,
    _remention as _remention,
    _rewrite_copies as _rewrite_copies,
    _audited as _audited,
    edit_message as edit_message,
    delete_message as delete_message,
    apply_revision as apply_revision,
)
from .thread_views import (
    dm_with as dm_with,
    NAME_SHOWN as NAME_SHOWN,
    _group_names as _group_names,
    _name_of_actors as _name_of_actors,
    _prime_names as _prime_names,
    _thread_name as _thread_name,
    _name as _name,
    shown_names as shown_names,
    shown_name as shown_name,
    brief as brief,
    live_calls as live_calls,
    view as view,
    first_bodies as first_bodies,
    _follows as _follows,
    pin_rows as pin_rows,
    pinned as pinned,
    breadcrumb as breadcrumb,
    get as get,
    _message_out as _message_out,
    REPLY_EXCERPT as REPLY_EXCERPT,
    reply_target as reply_target,
    reply_excerpt as reply_excerpt,
    PERSONAL_AUDIENCES as PERSONAL_AUDIENCES,
    reply_quotes as reply_quotes,
    routed as routed,
    _rows_by_id as _rows_by_id,
    _depth as _depth,
    _timeline_rows as _timeline_rows,
    _branch_tails as _branch_tails,
    _branch_stats as _branch_stats,
    _more_row as _more_row,
    _own_titles as _own_titles,
    _branches as _branches,
    _open_subtree as _open_subtree,
    session_sql as session_sql,
    timeline as timeline,
    read_marks as read_marks,
    _attention_roots as _attention_roots,
    _history_only_roots as _history_only_roots,
    bot_dm_unread as bot_dm_unread,
    person_dm_unread as person_dm_unread,
    one_dm_unread as one_dm_unread,
    _one_dm_pairs as _one_dm_pairs,
    _dm_counts as _dm_counts,
    _SIDEBAR_DONE as _SIDEBAR_DONE,
    _sidebar_positions as _sidebar_positions,
    SIDEBAR_SORTS as SIDEBAR_SORTS,
    _prefetch_members as _prefetch_members,
    prime_members as prime_members,
    _member_rows as _member_rows,
    read_threads as read_threads,
    _followers_of as _followers_of,
    sidebar as sidebar,
    unread_terms as unread_terms,
    _to_viewer_roots as _to_viewer_roots,
    maybe_unread_roots as maybe_unread_roots,
    _sidebar_page as _sidebar_page,
    add_outside_delivery as add_outside_delivery,
    remove_outside_member as remove_outside_member,
    outside_due as outside_due,
    settle_delivery as settle_delivery,
    _earlier as _earlier,
    open_earlier_messages as open_earlier_messages,
    audience_class as audience_class,
    _NO_STANDING as _NO_STANDING,
    _narrower_than_thread as _narrower_than_thread,
    message_narrower as message_narrower,
    mark_narrower as mark_narrower,
    private_task_thread as private_task_thread,
)


# Split out by task 5098 (M-3b), the same way. The modules import nothing from threads at load and read its names at
# call time (`T.<name>`, `T` typed as this module), so a patch of `threads.<name>` reaches them too.
from .thread_record import (
    NESTED_REF_KEYS as NESTED_REF_KEYS,
    _REFERENCE as _REFERENCE,
    _ref_strings as _ref_strings,
    restricted_for as restricted_for,
    _plain_parent as _plain_parent,
    stamp as stamp,
    _refs_of as _refs_of,
    record as record,
    _record as _record,
    widen as widen,
    _widens as _widens,
    reply_mention as reply_mention,
    with_reply_mention as with_reply_mention,
    asked_of as asked_of,
    reaches as reaches,
    FOLLOWS as FOLLOWS,
    _follow as _follow,
    mentions as mentions,
    mention_names as mention_names,
    _writable as _writable,
    _named_recipient as _named_recipient,
    _require_agent_write as _require_agent_write,
    agent_handle as agent_handle,
    mentioned_people as mentioned_people,
    names as names,
    _bot_names as _bot_names,
    _spot as _spot,
    _cause as _cause,
    _is_backfill as _is_backfill,
    never_wakes as never_wakes,
    system_line as system_line,
    message_way as message_way,
    plan as plan,
    plan_defer_for as plan_defer_for,
    _follower_rows as _follower_rows,
    deliver as deliver,
    _defer as _defer,
    _replied_author as _replied_author,
    deliver_to_people as deliver_to_people,
    _deliver_person as _deliver_person,
    WAY_KEYS as WAY_KEYS,
    PRIMARY_MARKS as PRIMARY_MARKS,
    named_way as named_way,
    _judged as _judged,
    _deliver_bot as _deliver_bot,
    _reachable as _reachable,
    solicited as solicited,
    _answers as _answers,
    unsolicited_today as unsolicited_today,
    _dm_members as _dm_members,
    legacy_participants as legacy_participants,
    _sub_thread_posters as _sub_thread_posters,
    _outside as _outside,
    _insert_delivery as _insert_delivery,
    wake_mode as wake_mode,
    NO_WAKE_REF_KEYS as NO_WAKE_REF_KEYS,
    quiet_notice as quiet_notice,
    carrier_current as carrier_current,
    source_readable as source_readable,
    still_addressed as still_addressed,
    note_wake as note_wake,
    replace_note_wake as replace_note_wake,
    _notes_wait_in as _notes_wait_in,
    moot_delivery as moot_delivery,
    note_readable as note_readable,
    revalidate_notes as revalidate_notes,
    _bots_only_room as _bots_only_room,
    _note_source as _note_source,
    _source_private as _source_private,
    note_fits_run as note_fits_run,
    notes_for_run as notes_for_run,
    wake_note_threads as wake_note_threads,
    note_source_shown as note_source_shown,
    _run_session as _run_session,
    _carrier as _carrier,
    _defer_note as _defer_note,
)
from .thread_post import (
    _guard_window as _guard_window,
    _guard_used as _guard_used,
    _over_guard as _over_guard,
    _guard_primary as _guard_primary,
    _capped_notice as _capped_notice,
    capped as capped,
    _involved as _involved,
    resume_capped as resume_capped,
    _reopened as _reopened,
    reopen_windows as reopen_windows,
    reopen_due as reopen_due,
    _actor_of as _actor_of,
    _held_answer as _held_answer,
    _post_making as _post_making,
    post as post,
    _atomic as _atomic,
    _post as _post,
    _task_primary as _task_primary,
    _duplicate as _duplicate,
    _emit_thread_created as _emit_thread_created,
    _emit_message_created as _emit_message_created,
    _emit_message_held as _emit_message_held,
    _write_open as _write_open,
    _message_view as _message_view,
)
from .thread_create import (
    _insert_thread as _insert_thread,
    create as create,
    NAME_REQUIRED as NAME_REQUIRED,
    name_problem as name_problem,
    require_name as require_name,
    _create_plan as _create_plan,
    _create_from as _create_from,
    _require_write as _require_write,
    dm as dm,
    _dm_members_for as _dm_members_for,
    _open_dm as _open_dm,
    personal_dm as personal_dm,
    in_membership as in_membership,
    _in_it_together as _in_it_together,
    _may_see as _may_see,
    search as search,
    home as home,
    SUB_THREAD_TITLE as SUB_THREAD_TITLE,
    _MARKDOWN as _MARKDOWN,
    _MENTION as _MENTION,
    sub_thread_title as sub_thread_title,
    _derived_title as _derived_title,
    _shown_title as _shown_title,
    sub_thread as sub_thread,
    reply_destination as reply_destination,
)
