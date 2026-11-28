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
import re
import secrets
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from . import people as P
from . import read_cache
from . import secret_drop
from . import task_text_keys
from .store import H, Problem

AUDIENCES = ("company", "team", "members", "task", "home", "personal", "participants", "meeting", "entity")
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

# Set while `post` writes, so `record` knows the message came through the new door: only then do mentions of other
# teammates wake them and the loop guard count it. A legacy writer (hubdb.say from an older route) keeps its own rules.
POSTING = contextvars.ContextVar("threads_posting", default=None)

_MEETING_PREFIX = "live-meeting:"  # live_privacy.ROOM_PREFIX (test_threads_privacy checks they agree)


def _q(value):
    return "'" + str(value).replace("'", "''") + "'"


def _qlist(values):
    return "(" + ",".join(_q(v) for v in values) + ")"


def _now():
    return H.now()


# ----------------------------------------------------------------------------- schema
# The tables, columns, triggers and indexes are migrations: backend/migrations/0047_native_threads_schema.py, and the
# message indexes backend/migrations/20261116172132_threads_legacy_out.py.

# The room a shared conversation belongs to, as SQL over a row named {r}: rooms.room_bot for a shared room.
_ROOM_BOT = "substr({r}.room_key,1,instr({r}.room_key||':',':')-1)"
_FIRST_HUMAN = (
    "(SELECT value FROM json_each(CASE WHEN json_valid({r}.participants) THEN {r}.participants END) "
    "WHERE value LIKE 'human:%' LIMIT 1)"
)
_PARTICIPANTS = "json_each(CASE WHEN json_valid({r}.participants) THEN {r}.participants END)"


# rooms.room_bot as SQL over a row named {r}: a shared room's key names its bot, any other room its first bot.
_LEGACY_ROOM_BOT = (
    "(CASE WHEN {r}.scope='shared' AND COALESCE({r}.room_key,'')<>'' "
    "THEN substr({r}.room_key,1,instr({r}.room_key||':',':')-1) "
    "ELSE (SELECT substr(value,5) FROM json_each(CASE WHEN json_valid({r}.participants) "
    "THEN {r}.participants END) WHERE value LIKE 'bot:%' LIMIT 1) END)"
)


def _derived_audience(r):
    """The audience a conversation written before threads (or by a writer that sets none) has, as SQL."""
    return (
        f"CASE WHEN substr(COALESCE({r}.room_key,''),1,{len(_MEETING_PREFIX)})='{_MEETING_PREFIX}' THEN 'meeting' "
        f"WHEN {r}.scope='personal' THEN 'personal' WHEN {r}.scope='shared' THEN 'home' "
        f"WHEN {r}.kind='task' AND {r}.task_id IS NOT NULL THEN 'task' ELSE 'participants' END"
    )


def _derived_owner(r):
    return (
        f"CASE WHEN {r}.scope='shared' AND COALESCE({r}.room_key,'')<>'' THEN 'bot:'||{_ROOM_BOT.format(r=r)} "
        f"WHEN {r}.scope='personal' THEN {_FIRST_HUMAN.format(r=r)} END"
    )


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


def mint_origin(c):
    return f"{uuid7()}@{install_id(c)}"


def _row(c, value, table="conversations"):
    if value is None:
        return None
    if isinstance(value, str):
        row = read_cache.one(c, f"SELECT * FROM {table} WHERE id=?", (value,))
        return dict(row) if row else None
    return dict(value)


def thread_row(c, thread_or_id):
    row = _row(c, thread_or_id)
    if row is not None and not isinstance(row.get("participants"), list):
        row["participants"] = H._json(row.get("participants"), []) or []
    return row


def audience_of(row):
    """The stored audience, or the one its legacy columns imply (a row read before its trigger ran, a test row)."""
    found = (row or {}).get("audience")
    if found in AUDIENCES:
        return found
    room = str(row.get("room_key") or "")
    if room.startswith(_MEETING_PREFIX):
        return "meeting"
    if row.get("scope") == "personal":
        return "personal"
    if row.get("scope") == "shared":
        return "home"
    if row.get("kind") == "task" and row.get("task_id"):
        return "task"
    return "participants"


def root_of(c, row):
    row = thread_row(c, row)
    if row is None:
        return None
    rid = row.get("root_id") or row["id"]
    return row if rid == row["id"] else (thread_row(c, rid) or row)


def home_owner(row):
    """The actor whose Home this is (a shared room's bot for a row its trigger has not stamped)."""
    owner = row.get("owner_id")
    if owner:
        return owner
    room = str(row.get("room_key") or "")
    return "bot:" + room.split(":", 1)[0] if row.get("scope") == "shared" and room else None


def personal_owner(row):
    return row.get("owner_id") or next(
        (p for p in H._json(row.get("participants"), []) or [] if str(p).startswith("human:")), None
    )


def _event(c, actor, action, target, detail=None):
    H.event(c, actor, action, target, detail or {})


def _audit(c, actor, obj, before, after, via=None):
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

    def member_names(self, c):
        """The `thread_members.actor` values that name this viewer: itself and its groups."""
        return [self.actor] + ["group:" + g for g in self.chain(c)]

    def known(self, c):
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


def _group_ids(c):
    from . import views

    return list((views.roster(c, shared=True).get("org_groups") or {}).keys())


def viewer(auth, who):
    return who if isinstance(who, Viewer) else Viewer(auth, who)


def _as_viewer(principal):
    if isinstance(principal, Viewer):
        return principal
    if hasattr(principal, "actor") and hasattr(principal, "role"):
        return Viewer(None, principal)
    return None


def actor_viewer(c, actor):
    """A viewer for an actor named by a message (a mention, a member), without elevating it."""
    from . import teammate_access

    who = teammate_access._viewer_for(c, actor) if str(actor).startswith(("bot:", "human:")) else None
    return Viewer(None, who) if who is not None else None


# ----------------------------------------------------------------------------- C1 in Python
def _task_readable(c, v, task_id):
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


def _is_member(c, v, thread_id):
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


def denial(c, v, row):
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
    if root.get("audience") not in AUDIENCES:
        return _legacy_denial(c, v, row, root, index, task_id)
    audience = audience_of(root)
    if audience == "task":
        return None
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
        return None if v.role == "owner" or root.get("audience_group_id") in v.chain(c) else _MISSING
    if audience == "members":
        return None if _is_member(c, v, root["id"]) else _MISSING
    if audience == "home":
        if v.can_read_home(c, home_owner(root)):
            return None
        # A migrated Home also opens (its root only) to its shared room's old readers, for that history alone.
        return None if row["id"] == root["id"] and _legacy_reader(c, v, root["id"]) else _MISSING
    if audience == "personal":
        # A DM reads by its membership, so whoever leaves it stops reading, its starter too. A special room (room_key: a
        # bot's personal chat, Strategy) has no member rows and stays its owner's.
        owns = bool(root.get("room_key")) and v.actor == personal_owner(root)
        if not owns and not _is_member(c, v, root["id"]):
            return _MISSING
        return _MISSING if _strategy_refused(v, root) else None
    # participants
    return None if v.role == "owner" or _participates(v.actor, root) else _MISSING


def _legacy_denial(c, v, row, root, index, task_id):
    """C1 for a thread whose root predates threads (or was written by a legacy writer): its audience is not stored, so
    the rules it was read by before threads still decide, exactly (spec section 4: every existing conversation keeps
    its reader set). Shared rooms read their members live (rooms.shared_member_ids). A sub-thread of such a root
    reads as its root, except that a run's grant on any thread of the tree counts. `denial` has already refused a
    task the viewer may not read."""
    from . import rooms

    if task_id and root.get("kind") == "task":
        return None
    if v.is_bot:
        from .auth import _own_ask_to_a_person

        if v.runner_turn:
            grant = _bot_grant(c, v, row)
        else:
            grant = _participates(v.actor, root) or _room_bot_is(root, v.actor)
        return None if grant or _own_ask_to_a_person(v.who, row) else _MISSING
    if not v.is_person:
        return _MISSING
    if index.bound_conversation(root["id"]):
        return None
    scope = root.get("scope") or "direct"
    if scope == rooms.PERSONAL:
        return None if v.actor == personal_owner(root) and not _strategy_refused(v, root) else _MISSING
    if scope == rooms.SHARED:
        bot = rooms.room_bot(root)
        return None if bot and v.shared_slugs(c, [bot]) else _MISSING
    return None if v.role == "owner" or _participates(v.actor, root) else _MISSING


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
    if audience == "company":
        return v.runner_turn or _participates(v.actor, root)
    if audience == "team":
        return (v.runner_turn and root.get("audience_group_id") in v.chain(c)) or _participates(v.actor, root)
    return audience_has(c, root, v.actor, viewer_=v)


def audience_has(c, thread, actor, *, viewer_=None):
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
    if audience in ("members", "personal") and _is_member(c, v, root["id"]):
        return True
    if audience == "personal":
        return _room_bot_is(root, actor)
    if audience == "home":
        owner = home_owner(root)
        return owner == actor or v.can_read_home(c, owner)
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


def thread_readable(c, v, thread):
    """Cached per viewer: a timeline or SSE batch asks about the same thread many times. `thread` is its id, or its row
    when a list already holds the row (no second read of it)."""
    key = thread if isinstance(thread, str) else thread["id"]
    if key not in v._threads:
        v._threads[key] = denial(c, v, thread) is None
    return v._threads[key]


def _legacy_homes(c):
    """{thread id: (root id, owner)} for every thread of a migrated Home that still holds shared-room history: one
    query per snapshot (read_cache), so a page of messages checks each against a dict."""
    from . import read_cache

    def build():
        return {
            r[0]: (r[1], r[2])
            for r in c.execute(
                "SELECT x.id, r.id, r.owner_id FROM conversations r JOIN conversations x ON x.root_id=r.id "
                "WHERE r.audience='home' AND EXISTS (SELECT 1 FROM messages lm WHERE lm.conversation_id=r.id "
                "AND lm.legacy_audience IS NOT NULL)"
            )
        }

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
    if not task_privacy.pages_readable(c, principals, message):
        return False
    try:
        return task_privacy.meeting_sources(c).message_readable(principals, message) and task_privacy.readable(
            c, principals, task_privacy.message_tasks(c, message, current=True)
        )
    except Problem:
        return False


def read_before_deletion(c, v, thread):
    """Whether the viewer read a deleted thread before it went (C1 on its row as it stood): only they are told it
    left, by its id alone."""
    row = thread_row(c, thread)
    return bool(row) and bool(row.get("deleted_at")) and denial(c, v, {**row, "deleted_at": None}) is None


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


def message_readable(c, v, message, *, thread_checked=False):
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


def require(c, v, thread_id, *, write=False):
    """The thread row, or 404: an unreadable thread is never confirmed to exist."""
    v = viewer(None, v)
    row = thread_row(c, thread_id)
    if row is None or denial(c, v, row) is not None:
        raise Problem("not_found", "Thread not found", 404)
    if write and not can_post(c, v, row):
        raise Problem("forbidden", "You can read this thread but not post in it", 403)
    return row


def can_post(c, v, thread):
    v = viewer(None, v)
    row = thread_row(c, thread)
    if row is None or denial(c, v, row) is not None:
        return False
    root = root_of(c, row)
    if row.get("archived_at") or root.get("archived_at") or row.get("closed_at"):
        return False
    if audience_of(root) == "home":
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
    return True


def can_manage(c, v, thread):
    v = viewer(None, v)
    row = thread_row(c, thread)
    if row is None or denial(c, v, row) is not None:
        return False
    root = root_of(c, row) or row  # a thread's root is never None
    if v.is_person and v.admin(c):
        return True
    if root.get("owner_id") == v.actor and audience_of(root) != "home":
        return True
    if audience_of(root) == "home":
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
    ids = [r["id"] for r in roots if audience_of(r) != "home" and r.get("owner_id") != v.actor]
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
    from . import mailbox_access
    from .entities import visible

    if not v.is_person or not v.in_good_standing(c):
        return "0"
    readers = entity_readers(c, v.who, v.auth)
    if not readers:
        return "0"
    terms = [f"{root}.deleted_at IS NULL", f"{root}.entity_id IS NOT NULL"]
    for actor in readers:
        boxes = [box["id"] for box in mailbox_access.mailboxes_for(c, actor) if box["id"]]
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
    c,
    v,
    alias="conversations",
    *,
    inner=None,
    tasks="SELECT id FROM tasks",
    meeting=None,
    conversation=None,
    only=None,
    per_row=False,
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
    # A deleted thread is not found (denial): its row, and so its tree, which a delete marks whole.
    fence = f"{x}deleted_at IS NULL AND ({x}task_id IS NULL OR {x}task_id IN ({tasks}))"
    entity = only is None or "entity" in only
    non_entity = "1"

    def scoped(out):
        # `conversation(id_sql)`: the meeting-provenance check every thread also passes
        return f"({out}) AND {conversation(x + 'id')}" if conversation else out

    if entity and (v.is_bot or meeting):
        non_entity = f"{root_id} NOT IN (SELECT er.id FROM {t('conversations')} er WHERE er.audience='entity')"
        if v.is_bot:  # a bot reads no entity thread; a person's are decided by entity_scope
            fence += f" AND {non_entity}"
    if v.is_bot:
        internal = v.runner_turn
        grant = _grant_sql(v, x + "id", x + "root_id", t) if internal else "0"
        # A task room is the root's: its stored audience 'task', or one from before threads of kind 'task' (denial).
        task_room = (
            f"(r.task_id IS NOT NULL AND r.task_id IN ({tasks}) AND "
            f"(r.audience='task' OR (r.audience IS NULL AND r.kind='task')))"
        )
        slug = _q(H.actor_id(v.actor))
        hidden = v.hidden_read(c)
        home_bot = (
            f"(r.owner_id IS NOT NULL AND r.owner_id NOT IN {_qlist(sorted(hidden))})" if hidden is not None else "0"
        )
        participant = _participant_sql("r", me)
        if internal:
            # An internal bot reads a legacy root (no stored audience) only by its turn's grant (_legacy_denial);
            # beyond that it reads company threads and its own group's team threads, as a person in its seat.
            standing = (
                f"r.audience IS NOT NULL AND ({participant} OR r.audience='company' OR "
                f"(r.audience='team' AND r.audience_group_id IN {_qlist(v.chain(c))}))"
            )
        else:
            # A legacy root reads as _legacy_denial: a participant, or the room's bot.
            standing = f"{participant} OR (r.audience IS NULL AND {_LEGACY_ROOM_BOT.format(r='r')}={slug})"
        terms = (
            f"({grant} OR {root_id} IN (SELECT r.id FROM {t('conversations')} r WHERE "
            f"{task_room} OR {standing} OR (r.audience='home' AND (r.owner_id={me} OR {home_bot})) "
            f"OR (r.audience IN ('members','personal') AND {_member_sql_term(t, 'r', names)})))"
        )
        return scoped(f"({terms}) AND {fence}")
    owner = v.role == "owner"
    person = v.is_person
    homes = only is None or "home" in only
    legacies = only is None or None in only or "home" in only
    chain = _qlist(v.chain(c)) if person else "()"
    hidden = v.hidden_read(c) if (person or v.is_bot) and homes else None
    r = "rd" if per_row else "r"  # the root's alias: one a caller's own row (often `r`) never has, when correlated
    owner_sql = f"COALESCE({r}.owner_id,{_derived_owner(r)})"
    home = f"{owner_sql} IS NOT NULL AND {owner_sql} NOT IN {_qlist(sorted(hidden))}" if hidden is not None else "0"
    member = _member_sql_term(t, r, names)
    meeting_term = meeting(f"{r}.id") if meeting else "0"
    entity_term = entity_scope(c, v, r, t) if entity else "0"
    participant = "1" if owner else _participant_sql(r, me)
    strategy = _strategy_sql(r, owner)
    # A legacy root (no stored audience) reads as _legacy_denial: by scope, with shared rooms' members read live. A task
    # room is read before its scope: in a CASE, so its participants (a JSON array per room) are never parsed for it.
    shared = sorted(v.shared_slugs(c, [b["id"] for b in H.bots(c)])) if person and legacies else []
    first_human = _FIRST_HUMAN.format(r=r)
    legacy = (
        f"(CASE WHEN {r}.kind='task' AND {r}.task_id IS NOT NULL THEN 1 ELSE "
        f"CASE COALESCE({r}.scope,'direct') WHEN 'personal' THEN COALESCE({r}.owner_id,{first_human})={me} "
        f"AND {strategy} "
        f"WHEN 'shared' THEN {_LEGACY_ROOM_BOT.format(r=r)} IN {_qlist(shared)} ELSE {participant} END END)"
    )
    root = (
        f"CASE WHEN {r}.audience IS NULL THEN {legacy} ELSE CASE {r}.audience "
        f"WHEN 'company' THEN {1 if person else 0} "
        f"WHEN 'team' THEN {'1' if owner else (f'{r}.audience_group_id IN ' + chain)} "
        f"WHEN 'members' THEN {member} "
        f"WHEN 'task' THEN {r}.task_id IS NOT NULL "
        f"WHEN 'home' THEN {home} "
        f"WHEN 'personal' THEN ((COALESCE({r}.room_key,'')<>'' AND COALESCE({r}.owner_id,{first_human})={me}) "
        f"OR {member}) "
        f"AND {strategy} "
        f"WHEN 'participants' THEN {participant} "
        f"WHEN 'meeting' THEN {meeting_term} "
        f"WHEN 'entity' THEN ({entity_term}) ELSE 0 END END"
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
            f"AND {x}deleted_at IS NULL "
            f"AND ({x}task_id IS NULL OR EXISTS (SELECT 1 FROM tasks rt WHERE rt.id={x}task_id))"
        )
    return scoped(f"({root_id} IN (SELECT r.id FROM {t('conversations')} r WHERE {root}){bound}) AND {fence}")


def message_sql(c, v, alias="messages", *, legacy_slugs=None, inner=None):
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
            f" AND {x}conversation_id NOT IN (SELECT lx.id FROM conversations lx JOIN conversations lr ON "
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
            f"SELECT x.id, COALESCE(r.audience,{_derived_audience('r')}) AS audience, x.task_id, "
            f"r.audience AS stored, x.audience AS own "
            f"FROM conversations x JOIN conversations r ON r.id=COALESCE(x.root_id,x.id) "
            f"WHERE x.id IN ({marks})",
            part,
        ).fetchall()
        # The terms only these rows can take (an id missing here is decided by nothing below).
        only = {r["stored"] for r in rows} | {"home" for r in rows if r["own"] == "home"} if c.in_transaction else None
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


# ----------------------------------------------------------------------------- writing: stamp and record
# Safe keys whose value may be one level of structure (the rest are plain values): what threads itself writes.
NESTED_REF_KEYS = ("origin", "mentions", "warnings")
_REFERENCE = re.compile(r"^task:|#/task/|/tasks/")


def _ref_strings(refs):
    """Every string under `refs`, or None when its shape is not one threads knows to be harmless: a key outside
    SAFE_REF_KEYS, or structure anywhere but one level under NESTED_REF_KEYS (warnings: a list of flat objects)."""
    if refs in (None, "", {}):
        return []
    if not isinstance(refs, dict):
        return None
    out = []

    def flat(value, depth):
        if isinstance(value, str):
            out.append(value)
            return True
        if value is None or isinstance(value, (bool, int, float)):
            return True
        if depth <= 0:
            return False
        items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else None
        return items is not None and all(flat(v, depth - 1) for v in items)

    for key, value in refs.items():
        if key == "from_page":
            # the page it was written on (backend/page_owners.py check_from): a page key, its name and at most a pointer
            # {kind, id} with no words, which the runner reads under its own rights: nothing here to hide per message
            continue
        if key not in SAFE_REF_KEYS:
            return None
        depth = 2 if key == "warnings" else 1 if key in NESTED_REF_KEYS else 0
        if not flat(value, depth):
            return None
    return out


def restricted_for(conv, refs, in_reply_to, attachments=False, c=None):
    """1 when the message needs the per-message check: a reply to anything but a plain message (`_plain_parent`), files,
    a task or meeting thread, or refs that are not plainly harmless (an unknown key or shape, a string that names a
    task, or with `c`, any task's id), the same nested walk the per-message check makes (task_privacy.message_tasks)."""
    if attachments or (in_reply_to and not _plain_parent(c, in_reply_to)):
        return 1
    if conv and (audience_of(conv) in ("task", "meeting") or conv.get("task_id")):
        return 1
    strings = _ref_strings(refs)
    if strings is None or any(_REFERENCE.search(x) for x in strings):
        return 1
    if c is not None and strings:
        from . import task_privacy

        if task_privacy.references(c, list(strings)):
            return 1
    return 0


def _plain_parent(c, message_id):
    """Whether a reply's parent is a plain message (restricted 0, no shared-room history): the reply's provenance walk
    (task_privacy.message_tasks) finds nothing there, so a reply in its thread is read as any message is."""
    if c is None:
        return False
    row = c.execute("SELECT restricted, legacy_audience, deleted_at FROM messages WHERE id=?", (message_id,)).fetchone()
    return bool(row) and row[0] == 0 and row[1] is None and row[2] is None


def stamp(c, row, conv, refs):
    """Before hubdb._write_message inserts `row`: origin, revision 0 and the restricted flag. The seq and the
    thread's counters come from the insert trigger."""
    origin = (POSTING.get() or {}).get("origin") or {}
    row["origin_id"] = str(origin.get("origin_id") or "") or mint_origin(c)
    row["revision"] = int(origin.get("revision") or 0)
    row["restricted"] = restricted_for(conv, refs, row.get("in_reply_to"), (POSTING.get() or {}).get("attachments"), c)
    if row["restricted"] and row.get("in_reply_to"):
        from .live_privacy import sources

        # A reply can outlive the source's refs after the thread's retention sweep.
        meetings = sources(c)
        try:
            inherited = meetings.message(H.message(c, row["in_reply_to"], include_deleted=True))
        except Problem:
            # The read gate refuses ancestry that exceeds its depth limit or cannot be resolved.
            inherited = set()
        if inherited:
            stored = _refs_of(row)
            stored["live_meetings"] = sorted(inherited | meetings.references(stored))
            row["refs"] = H._dump(stored)
    row["legacy_audience"] = None
    return row


def _refs_of(message):
    """A message's refs as a dict. A row read straight from the table (apply_revision) carries them as JSON text."""
    raw = (message or {}).get("refs")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (TypeError, ValueError):
            raw = {}
    return raw if isinstance(raw, dict) else {}


def record(c, message, conv):
    """After the insert: revision history, mentions, the deliveries beyond the primary one, wakes, follows and the loop
    guard. A carrier records nothing (it is how a delivery starts a run)."""
    return _atomic(c, "threads_record", lambda: _record(c, message, conv))


def _record(c, message, conv):
    refs = _refs_of(message)
    if refs.get("carries"):
        return {}
    posting = POSTING.get()
    c.execute(
        "INSERT OR IGNORE INTO message_revisions(id,message_id,origin_id,revision,body,deleted,actor,created_at) "
        "VALUES(?,?,?,?,?,0,?,?)",
        (
            _new_id(),
            message["id"],
            message.get("origin_id") or message["id"],
            int(message.get("revision") or 0),
            message.get("body") or "",
            message.get("sender_id") or "",
            message.get("created_at") or _now(),
        ),
    )
    if message.get("direction") in ("inbound", "outbound"):
        return {}  # outside mail is history, without mentions, deliveries or outgoing webhooks
    thread = thread_row(c, conv["id"]) if conv else None
    if thread is None:
        return {}
    author = message.get("sender_id") or ""
    # A generated notice (refs.no_mentions, a task roundup) names people in its text as data: it makes no mention.
    named = "@" in str(message.get("body") or "") and not refs.get("no_mentions")
    warnings, in_audience = [], []
    found = mentions(c, thread, message.get("body") or "", author=author, refused=warnings) if named else []
    if not refs.get("no_mentions"):
        found = with_reply_mention(c, thread, author, message.get("in_reply_to"), found)
    now = _now()
    root = root_of(c, thread) if found else None
    for actor, kind in found:
        inside = audience_has(c, thread, actor) or (not _is_backfill(refs) and widen(c, root, author, actor))
        c.execute(
            "INSERT OR IGNORE INTO message_mentions(id,message_id,actor,kind,in_audience,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (_new_id(), message["id"], actor, kind, int(inside), now),
        )
        if inside:
            in_audience.append((actor, kind))
        else:
            warnings.append({"rule": "mention_outside", "actor": actor})
    if in_audience and not message.get("recipient_id") and not _is_backfill(refs):
        c.execute(
            "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,?) WHERE id=?",
            (message.get("seq") or 0, thread["id"]),
        )
    # Every write fans out the same way (contract §4.3), legacy writers (runner replies, old routes) included: its
    # addressed and its followers (`plan`), under the same loop guard. Posting follows nobody (D4).
    woken = deliver(c, thread, message, in_audience, posting, warnings)
    # An agent the post reached all the same (it is written to, or a Reply answers it: the reply-back) was no refused
    # @mention: only one left unreached is told.
    reached = {message.get("recipient_id")} | {d.get("recipient") for d in woken or [] if d.get("state") != "moot"}
    warnings[:] = [w for w in warnings if not (w["rule"] == "mention_no_write" and w["actor"] in reached)]
    if woken and not message.get("recipient_id") and not _is_backfill(refs):
        # Addressed to someone (a group DM's members): the counter says so.
        c.execute(
            "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,?) WHERE id=?",
            (message.get("seq") or 0, thread["id"]),
        )
    _emit_message_created(c, thread, message)
    return {"warnings": warnings, "deliveries": woken}


def widen(c, root, author, actor):
    """D6, D6a: `author`'s @mention of `actor` on a private task's thread adds `actor` to the task's Who can see, as a
    task event anyone on the task can undo (hubdb.set_task_readers). A bot widens it only to a teammate in its reach
    (backend/reach.py), and never to a group; Tico and outside writers never do. True when `actor` reads the
    task now."""
    row = _widens(c, root, author, actor)
    if row:
        H.task_reach(c, author, row, actor)
    return bool(row)


def _widens(c, root, author, actor):
    """The private task `author`'s @mention of `actor` would add `actor` to (`widen`), or None. Writes nothing."""
    if root is None or audience_of(root) != "task" or not str(author).startswith(("human:", "bot:")):
        return None
    if str(actor).startswith("group:"):
        return None
    row = H.task(c, root.get("task_id") or "")
    if (
        not row
        or not H.task_private(c, row)
        or not H.task_private_readable(c, author, row)
        or len(H.task_readers(row)) >= H.MAX_TASK_READERS
    ):
        return None
    if str(author).startswith("bot:"):
        from . import reach, teammate_access

        try:
            reach.check(c, teammate_access._viewer_for(c, author), actor, "task", task_id=row["id"])
        except reach.Refused:
            return None
    return row


def reply_mention(c, thread, author, in_reply_to):
    """The author a person's Reply on a task's thread @mentions (decision 3): on a task's thread a person's reply is
    an explicit @mention of whom it answers, so it reaches them as a mention does (notified, or woken in their session),
    with nothing added to its text. None anywhere else, for a bot's reply, or when its author is no person or bot."""
    if not in_reply_to or not str(author or "").startswith("human:"):
        return None
    root = root_of(c, thread)
    if root is None or audience_of(root) != "task":
        return None
    replied = _replied_author(c, root, in_reply_to)
    return replied if replied and replied != author else None


def with_reply_mention(c, thread, author, in_reply_to, found):
    """`found` (mentions) with the author a person's Reply answers (`reply_mention`) as one more @mention."""
    replied = reply_mention(c, thread, author, in_reply_to)
    if replied and replied not in [a for a, _ in found]:
        return [*found, (replied, "mention")]
    return found


def reaches(c, v, thread_id, text="", *, way=None, defer_for=None, in_reply_to=None):
    """The "Who it reaches" preview: whom the viewer's message `text` in this thread would reach, each with its mode
    (`plan`), and the @mentions it would not reach (`outside`) or would add to a private task's Who can see
    (`adds_reader`). Writes nothing. Someone not in the thread is told only of the teammates they may see."""
    thread = require(c, v, thread_id)
    root = root_of(c, thread)
    refused = []
    found, outside, adds = mentions(c, thread, text, author=v.actor, refused=refused), [r["actor"] for r in refused], []
    found = with_reply_mention(c, thread, v.actor, in_reply_to, found)
    inside = []
    for actor, kind in found:
        if audience_has(c, thread, actor):
            inside.append((actor, kind))
        elif _widens(c, root, v.actor, actor):
            inside.append((actor, kind))
            adds.append(actor)
        else:
            outside.append(actor)
    rows = plan(c, thread, v.actor, found=inside, in_reply_to=in_reply_to, way=way, defer_for=defer_for, root=root)
    # A bot that cannot take a turn (archived, removed) is reached by nothing, so it is not listed (`_deliver_bot`).
    rows = [
        {**r, "adds_reader": r["actor"] in adds}
        for r in rows
        if not r["actor"].startswith("bot:") or _reachable(c, r["actor"])
    ]
    known = v.known(c)
    if not known.member(thread["id"]):
        unseen = known.unseen_of([r["actor"] for r in rows] + outside)
        rows = [r for r in rows if r["actor"] not in unseen]
        outside = [a for a in outside if a not in unseen]
    # A Reply reaches the author it answers (the reply-back, `with_reply_mention`): never listed as outside too.
    reached = {r["actor"] for r in rows}
    outside = [a for a in outside if a not in reached]
    return {"thread_id": thread["id"], "way": way or "steer", "reaches": rows, "outside": outside}


# The reasons whose follow an @mention or a reply makes (D6, D4): kept when the owner changes (task_followers.KEPT).
FOLLOWS = {"mention": "mentioned", "reply": "replied"}


def _follow(c, thread_id, actor, reason, seq=None, root=None):
    """The actor's follower row. An @mention or a reply follows (`FOLLOWS`): it sets following whatever a read, a join
    or an earlier unfollow left, and keeps the read mark and a follower's level. Starting or joining a chat only makes
    the row, so it never undoes an unfollow; on a task's thread neither does anything (backend/task_followers.py).
    Posting follows nobody (D4). A bot follows a chat at `mentions` (D14), anyone else follows at `live`."""
    if not actor or not str(actor).startswith(("human:", "bot:")):
        return
    root = root or root_of(c, thread_id)
    on_task = root is not None and audience_of(root) == "task"
    if on_task and reason in ("starter", "joined"):
        return
    notify = "mentions" if str(actor).startswith("bot:") and not on_task else "live"
    now = _now()
    on_conflict = (
        "ON CONFLICT(thread_id,actor) DO UPDATE SET following=1, reason=excluded.reason, "
        "updated_at=excluded.updated_at WHERE following=0 OR reason IN ('joined','read')"
        if reason in FOLLOWS.values()
        else "ON CONFLICT(thread_id,actor) DO NOTHING"
    )
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,"
        f"created_at,updated_at) VALUES(?,?,?,1,?,?,?,?,?) {on_conflict}",
        (_new_id(), thread_id, actor, notify, reason, max(int(seq or 0), 0), now, now),
    )


def mentions(c, thread, body, *, author=None, refused=None):
    """[(actor, kind)] the text @mentions, in order, never the author: bots by slug or name, people by id, the part of
    their email before the @, their full name, or a first name no one else shares. A person's @mention of an agent
    counts only with Write on it (`_writable`): one left out is added to `refused` as a warning when given."""
    text = str(body or "")
    if "@" not in text:
        return []
    found = []
    for actor, names in mention_names(c):
        spots = [s for s in (_spot(text, n) for n in names) if s is not None]
        if spots:
            found.append((min(spots), actor))
    out = []
    for _, actor in sorted(found):
        if actor != author and actor not in [a for a, _ in out]:
            out.append((actor, "mention"))
    return _writable(c, author, out, refused) if str(author or "").startswith("human:") else out


def mention_names(c, bots=None, people=None):
    """[(actor, [name, ...])]: every name `mentions` reads as each one, agents first. An agent that is not archived by
    slug, name or display name; a person by id, the part of their email before the @, their full name, or a first name
    no one else shares. `bots` and `people` are H.bots and H.humans when the caller has read them already."""
    out = []
    for b in H.bots(c) if bots is None else bots:
        if b.get("state") != "archived":
            names = [b.get("slug"), b.get("name"), b.get("display_name")]
            out.append(("bot:" + b["id"], list(dict.fromkeys(n for n in names if n))))
    people = H.humans(c) if people is None else people
    firsts = {}
    for p in people:
        first = str(p.get("name") or "").split(" ")[0].lower()
        if first:
            firsts[first] = firsts.get(first, 0) + 1
    for p in people:
        name = str(p.get("name") or "").strip()
        names = [p["id"], str(p.get("email") or "").split("@")[0], name]
        if name and firsts.get(name.split(" ")[0].lower()) == 1:
            names.append(name.split(" ")[0])
        out.append(("human:" + p["id"], list(dict.fromkeys(x for x in names if x))))
    return out


def _writable(c, author, found, refused=None):
    """A person's @mentions that may reach the agents they name: an agent only with Write on it, as any message to it
    needs (recipients.require_recipient, task_comments_routes.session_target), so an @mention never wakes an agent its
    writer may not send requests to. One they may see is named in `refused` (rule `mention_no_write`, the 403's words);
    one they may not see is left out unnamed. An agent's @mentions keep their own rules (bot_to_bot)."""
    bots = [a for a, _ in found if a.startswith("bot:")]
    if not bots:
        return found
    from . import teammate_access
    from .auth import no_write

    viewer = teammate_access._viewer_for(c, author)
    if viewer is None:  # no person to check: no agent is woken by their name (fails closed)
        return [(a, k) for a, k in found if not a.startswith("bot:")]
    levels = teammate_access.levels_many(c, viewer, bots)
    kept = []
    for actor, kind in found:
        level = levels.get(actor)
        if level is not None and level["write"]:
            kept.append((actor, kind))
        elif level is None and not actor.startswith("bot:"):
            kept.append((actor, kind))
        elif level is not None and level["see"] and refused is not None:
            refused.append({"rule": "mention_no_write", "actor": actor, "detail": no_write(agent_handle(c, actor))})
    return kept


def _named_recipient(c, v, thread, actor, to_actor):
    """Whom a post names in `to`: 404 `Unknown recipient` for one that does not exist or, unless they are in `thread`
    together, one the poster may not see (addressing is an answer about who exists, so both answer the same)."""
    target = H.resolve_actor(c, to_actor) or (to_actor if str(to_actor).startswith(DELIVERY_PREFIXES) else None)
    if not target:
        raise Problem("not_found", "Unknown recipient", 404)
    together = thread is not None and _in_it_together(c, thread, actor, target)
    if v is not None and not together and not _may_see(c, v, target):
        raise Problem("not_found", "Unknown recipient", 404)
    return target


def _require_agent_write(c, v, actor, target, in_reply_to=None, asker=None):
    """A person's post `to` an agent is a request to it: Write on it, as any message to an agent needs
    (recipients.require_recipient), with the same 403. Solicited ones go: a Reply to that agent's own message (the
    reply-back), and the answer to its ❓ (`asker`, the card's agent). A DM's own agent, inferred rather than named, is
    not checked here."""
    if v is None or not str(actor).startswith("human:") or not str(target).startswith("bot:") or target == asker:
        return
    if in_reply_to and (H.message(c, in_reply_to) or {}).get("sender_id") == target:
        return
    from . import teammate_access
    from .auth import no_write

    if not teammate_access.levels_for(c, v.who, target, auth=v.auth)["write"]:
        raise Problem("forbidden", no_write(agent_handle(c, target)), 403)


def agent_handle(c, actor):
    """An agent as people name it in words: its slug, else its name, else its id."""
    found = H.bot(c, H.actor_id(actor)) or {}
    return found.get("slug") or found.get("name") or H.actor_id(actor)


def mentioned_people(c, body, author=None):
    """The people `body` @mentions (`mentions`), as actors: whom a comment reaches beyond the followers, for the
    org-rule audience."""
    return [a for a, _ in mentions(c, None, body, author=author) if a.startswith("human:")]


def names(c, actor, body):
    """Whether `body` @mentions this one bot or person (as `mentions` reads names)."""
    text = str(body or "")
    if "@" not in text or not str(actor or "").startswith(("bot:", "human:")):
        return False
    return (
        any(a == actor for a, _ in mentions(c, None, text))
        if actor.startswith("human:")
        else any(_spot(text, n) is not None for n in _bot_names(c, actor))
    )


def _bot_names(c, actor):
    b = H.bot(c, H.actor_id(actor)) or {}
    return [n for n in dict.fromkeys([b.get("slug") or H.actor_id(actor), b.get("name"), b.get("display_name")]) if n]


def _spot(text, name):
    import re

    # "@ana." ends a sentence; "@ana.lee" is someone else
    m = re.search(r"(?<![\w@])@" + re.escape(name) + r"(?![\w-]|\.\w)", text, re.IGNORECASE)
    return m.start() if m else None


def _cause(author):
    a = str(author or "")
    if a.startswith("bot:"):
        return "bot"
    if a.startswith("human:"):
        return "human"
    if a.startswith(OUTSIDE_PREFIXES):
        return "outside"
    return "keeper"


def _is_backfill(refs):
    """History written as such (a Slack import): it reaches nobody and is never unread (contract §4.3, C4)."""
    return isinstance(refs, dict) and bool(refs.get("import") or refs.get("replay"))


def never_wakes(refs, bot):
    """The message may not start this bot's run, whoever it is addressed to (contract §4.3): an import or a replay, or
    one whose origin names this same bot, which would be its own message coming back. An origin holds no time, so this
    is not limited to the loop window: a bot's own message never wakes it, however late it returns."""
    if not str(bot or "").startswith("bot:") or not isinstance(refs, dict):
        return False
    origin = refs.get("origin")
    return _is_backfill(refs) or (isinstance(origin, dict) and origin.get("actor") == bot)


def system_line(message, posting=None):
    """Whether a message is a system line (D10): Tico's (task news, notices), a roundup (refs.no_mentions), a
    follow-up nudge or card (quiet_notice), or a legacy writer's notice. It reaches whom it addresses, never the
    followers. Not a system line: another Slack app's post Tico carries in (refs.slack.app), which reads as a
    plain line from that app."""
    refs = _refs_of(message)
    carried = isinstance(refs.get("slack"), dict) and bool(refs["slack"].get("app"))
    if (_cause(message.get("sender_id")) == "keeper" and not carried) or refs.get("no_mentions"):
        return True
    if quiet_notice({"refs": refs}):
        return True
    return posting is None and message.get("kind") == "notice"


def message_way(refs):
    """(way, defer_for) a message goes by: the way it named (refs.send_way: 'queue', or 'defer' with
    refs.send_defer_for), else (None, None), which is Steer (D13)."""
    way = named_way(refs)
    return way, ((refs or {}).get("send_defer_for") or None if way == "defer" else None)


def plan(
    c,
    thread,
    author,
    *,
    found=(),
    in_reply_to=None,
    way=None,
    defer_for=None,
    kind="say",
    primary=None,
    system=False,
    root=None,
    exclude=None,
    people_notified=False,
):
    """Who a message `author` writes in `thread` reaches, and how (docs/dev/threads-contract.md §4.3): a list of
    {actor, reason, mode, defer_for}, the addressed first, then the followers in the order they followed, never the
    author. The same list makes the deliveries (`deliver`) and the "Who it reaches" preview (`reaches`).

    Addressed (reached at any level, on any way): the @mentions in `found`, the author of the message it replies to,
    a DM's members, a Home's owner (a bot or a person), a sub-thread's posters. A task's thread reaches only the
    addressed (its comments are a log): no follower and no sub-thread poster. Followers (reason `follower`): `live` rows of the thread; on
    a chat a person follows by a follow, a mention, a reply or starting it, not by joining (that row is a read mark and a
    sidebar place). `mentions` and `muted` get only what addresses them; a bot on `digest` gets its digest. A system
    line (D10) reaches only the addressed.

    Modes by way (None is Steer): a bot gets `steer`, `queue` or `defer` (until `defer_for`; a task's thread defaults
    to 24h, a chat to never), a person `queue` (notified). Defer never notifies no follower and defers every follower
    bot, but still reaches the addressed, queued (the bot it is written to defers: `deliver`). `people_notified`
    (refs.send_people): the Defer never was the default for a reader who may not wake the task's bots, so it binds the
    bots only and people are notified as their level says. Asks and answers on a task reach no follower (they keep their own routing until question tasks).
    Every recipient but the @mentioned (already checked) must still read the thread, and a private task."""
    root = root or root_of(c, thread)
    audience = audience_of(root)
    on_task = audience == "task"
    if way == "defer" and not defer_for:
        defer_for = "24h" if on_task else "never"
    never = way == "defer" and defer_for == "never"
    wanted = {}  # actor -> reason, first reason wins
    for actor, reason in found:
        wanted.setdefault(actor, reason)
    if audience in ("personal", "participants") and not thread.get("parent_id"):
        for actor in _dm_members(c, root):
            wanted.setdefault(actor, "dm")
    if audience == "home":
        owner = home_owner(root)
        if owner and owner.startswith(("bot:", "human:")):
            wanted.setdefault(owner, "home")
    if thread.get("parent_id") and not on_task:
        for actor in _sub_thread_posters(c, thread["id"], exclude or ""):
            wanted.setdefault(actor, "sub_thread")
    replied = _replied_author(c, root, in_reply_to)
    if replied:
        wanted.setdefault(replied, "reply")
    # A task's comments are a log (decision 1): its followers are reached by nothing, only whom a comment addresses.
    if not system and not on_task:
        for actor, notify, reason in _follower_rows(c, thread["id"]):
            if not on_task and actor.startswith("human:") and reason in ("joined", "read"):
                continue
            if notify == "live":
                wanted.setdefault(actor, "follower")
            elif notify == "digest" and actor.startswith("bot:"):
                wanted.setdefault(actor, "digest")
    wanted.pop(author, None)
    named = {a for a, _ in found}
    task_row = H.task(c, root.get("task_id") or "") if on_task and any(a not in named for a in wanted) else None
    private = bool(task_row) and H.task_private(c, task_row)
    out = []
    for actor, reason in wanted.items():
        if (
            actor not in named
            and reason not in ("dm", "home")
            and (not audience_has(c, thread, actor) or private and not H.task_private_readable(c, actor, task_row))
        ):
            continue  # a past reader keeps a row (a follow, a post), but reads it no more
        if reason == "digest":
            mode = "digest"
        elif not actor.startswith("bot:"):
            mode = None if never and reason == "follower" and not people_notified else "queue"
        elif never and reason not in ("follower", "dm", "home"):
            mode = "queue"  # a DM's or a Home's own bot takes the Defer never as a Defer
        else:
            mode = way or "steer"
        if mode:
            out.append(
                {"actor": actor, "reason": reason, "mode": mode, "defer_for": defer_for if mode == "defer" else None}
            )
    return out


def plan_defer_for(root, defer_for):
    """A Defer's deadline: the one it named, else a task's thread 24h and a chat never (`plan`)."""
    return defer_for or ("24h" if audience_of(root) == "task" else "never")


def _follower_rows(c, thread_id):
    return [
        (r[0], r[1], r[2])
        for r in c.execute(
            "SELECT actor, notify, reason FROM thread_followers WHERE thread_id=? AND following=1 AND "
            "(actor LIKE 'human:%' OR actor LIKE 'bot:%') ORDER BY created_at, actor",
            (thread_id,),
        )
    ]


def deliver(c, thread, message, in_audience, posting, warnings=None):
    """The deliveries for a written message beyond its primary one (`plan`): the addressed and the followers, each at
    its mode, woken bots each through a carrier under the wake rule (rules.thread_wake) and the loop guard. A bot's
    plain post reaches a following bot at its next turn (the bot_to_bot hold); an @mention or needs_action wakes it."""
    root = root_of(c, thread)
    author = message.get("sender_id") or ""
    primary = message.get("recipient_id") or None
    refs = _refs_of(message)
    # An import or replay wakes no bot; nor does a legacy writer's notice (Tico telling a bot something already
    # starts what it should, hubdb.notice).
    replay = _is_backfill(refs) or (posting is None and (message.get("kind") == "notice" or author == H.TICO_ACTOR))
    way, defer_for = message_way(refs)
    system = _is_backfill(refs) or system_line(message, posting)
    reached = plan(
        c,
        thread,
        author,
        found=in_audience,
        in_reply_to=message.get("in_reply_to"),
        way=way,
        defer_for=defer_for,
        kind=message.get("kind"),
        primary=primary,
        system=system,
        root=root,
        exclude=message["id"],
        people_notified=bool(refs.get("send_people")),
    )
    if _cause(author) == "human" and not system:
        # Whatever clears an agent's ❓ reaches it (question_marks.replied), plain comment or not, on a task's thread or
        # in a shared chat: the same marks the write cleared (by this message), so no asker is left waiting on an
        # answer it never got.
        from . import question_marks

        # Each by the message's way, as `plan` builds an addressed bot's entry: a Defer keeps its deadline. An asker the
        # message already addresses (its primary, a mention, a DM's member) keeps that entry; one only following it (a
        # live follower under a Defer, a digest) is addressed instead, so its answer is carried, not left to a digest.
        due = plan_defer_for(root, defer_for) if way == "defer" else None
        mode = "queue" if due == "never" else way or "steer"
        at = {r["actor"]: i for i, r in enumerate(reached)}
        for bot in question_marks.cleared_askers(c, message["id"]):
            if bot == primary or not bot.startswith("bot:"):
                continue
            answer = {"actor": bot, "reason": "reply", "mode": mode, "defer_for": due if mode == "defer" else None}
            if bot not in at:
                at[bot] = len(reached)
                reached.append(answer)
            elif reached[at[bot]]["reason"] in ("follower", "digest"):
                reached[at[bot]] = answer
    seq = (message.get("seq") or 1) - 1
    out = []
    entry = next((r for r in reached if r["actor"] == primary), None) if primary else None
    if entry is None and way == "defer" and primary and primary.startswith("bot:"):
        # Written to a bot that `plan` does not list (a task's owner bot, on a task filed into a shared chat): it still
        # takes the way, and a Defer keeps its deadline (a task's comment defaults to 24h, as on its own thread).
        entry = {
            "actor": primary,
            "reason": "addressed",
            "mode": "defer",
            "defer_for": defer_for or ("24h" if refs.get("task") else "never"),
        }
    elif entry and way == "defer" and primary.startswith("bot:") and entry["mode"] == "queue":
        # The bot it is written to (a DM's, a Home's) takes the Defer, Defer never too: only the others it addresses
        # are queued past a Defer never.
        entry = {**entry, "mode": "defer", "defer_for": entry["defer_for"] or plan_defer_for(root, defer_for)}
    if entry:
        reason = entry["reason"]
        if primary.startswith("human:") and reason in ("follower", "digest"):
            # Written to a person who also follows: it addresses them (Needs you lists it), unless only following
            # lets it reach them (a bot's post in a task's thread, hubdb.delivery_counts_sql).
            if H.counts_for_person(c, message, "addressed", thread["id"]):
                reason = "addressed"
        c.execute(
            "UPDATE message_deliveries SET reason=? WHERE message_id=? AND recipient=?",
            (reason if reason in REASONS else "addressed", message["id"], primary),
        )
        # The trigger wrote no row for a bot's post in a task's thread to a person (hubdb.delivery_counts_sql): one that
        # reaches them for a reason that counts gets it here.
        if (
            primary.startswith("human:")
            and not c.execute(
                "SELECT 1 FROM message_deliveries WHERE message_id=? AND recipient=?", (message["id"], primary)
            ).fetchone()
        ):
            sent = _deliver_person(c, thread, root, message, primary, reason, replay, warnings)
            if sent:
                out.append(sent)
        elif primary.startswith("human:") and not system:
            # A person written to keeps the thread (a bot's DM with them: its read mark and unread); a system line
            # makes no row.
            _follow(c, thread["id"], primary, FOLLOWS.get(reason, "joined"), seq, root)
        elif reason in FOLLOWS:
            _follow(c, thread["id"], primary, FOLLOWS[reason], seq, root)
    if primary and primary.startswith("bot:"):
        if never_wakes(refs, primary):
            c.execute(
                "UPDATE message_deliveries SET mode='none', updated_at=? WHERE message_id=? AND recipient=?",
                (_now(), message["id"], primary),
            )
        else:
            _guard_primary(c, root, message, primary)
            if entry and entry["mode"] == "defer":
                # Quiet (no job): the session's next turn takes it, or its deadline starts one (backend/delivery.py).
                _defer(c, root, primary, message["id"], thread["id"], entry["defer_for"])
                c.execute(
                    "UPDATE message_deliveries SET mode='defer', updated_at=? WHERE message_id=? AND recipient=?",
                    (_now(), message["id"], primary),
                )
    for r in reached:
        actor = r["actor"]
        if actor == primary:
            continue
        if actor.startswith("human:"):
            sent = _deliver_person(c, thread, root, message, actor, r["reason"], replay, warnings)
        elif actor.startswith("bot:"):
            sent = _deliver_bot(c, thread, root, message, actor, r["reason"], replay, entry=r)
        else:
            sent = None
        if sent:
            out.append(sent)
    for actor in _outside(c, thread["id"]):
        _insert_delivery(c, message, actor, thread, root, "none", "outside")
    if _cause(author) == "human" and (
        audience_of(root) != "task"
        or str(primary or "").startswith("bot:")
        or any(r["actor"].startswith("bot:") for r in reached)
    ):
        resume_capped(c, root["id"])  # a person's post lifts the loop guard; on a task, only one that reaches a bot
    return out


def _defer(c, root, bot, item, thread_id, defer_for):
    """A deferred delivery (backend/delivery.py): a comment on a task's thread, a message in a chat."""
    from . import delivery

    on_task = audience_of(root) == "task"
    delivery.defer(
        c,
        bot,
        "comment" if on_task else "message",
        item,
        conversation_id=thread_id,
        task_id=root.get("task_id") if on_task else None,
        defer_for=defer_for,
    )


def _replied_author(c, root, target):
    """The person or bot whose message `target` is (`in_reply_to`, a carrier read as what it carries), when that
    message is in the same root: a reply reaches its author as an @mention does (D4). The author's reply to itself is
    dropped with the author's other deliveries."""
    if not target:
        return None
    row = c.execute(
        "SELECT m.sender_id, m.refs, COALESCE(t.root_id, t.id) FROM messages m JOIN conversations t "
        "ON t.id=m.conversation_id WHERE m.id=?",
        (target,),
    ).fetchone()
    if row and row[0] == H.TICO_ACTOR:
        carried = (H._json(row[1], {}) or {}).get("carries") if row[1] else None
        row = (
            c.execute(
                "SELECT m.sender_id, m.refs, COALESCE(t.root_id, t.id) FROM messages m JOIN conversations t "
                "ON t.id=m.conversation_id WHERE m.id=?",
                (carried,),
            ).fetchone()
            if carried
            else None
        )
    if not row or row[2] != root["id"] or not str(row[0] or "").startswith(("bot:", "human:")):
        return None
    return row[0]


def deliver_to_people(c, thread_id, message, people):
    """One message delivered to each of these people (a Tico line several people are told by, task_effects), each
    checked on its own as any delivery to a person is."""
    thread = thread_row(c, thread_id)
    if thread is None:
        return
    root = root_of(c, thread)
    for person in people:
        _deliver_person(c, thread, root, message, person, "addressed", True, None)


def _deliver_person(c, thread, root, message, person, reason, replay, warnings):
    """One person's delivery. Each is checked on its own: they must still be on the roster (rule 2), and a bot's say or
    notice that does not answer them counts against the unsolicited cap (contract §4.7). Past the cap the message stays
    in the thread but does not reach them, and its author is told. A mention or a reply makes them follow (D6)."""
    if _is_backfill(message.get("refs")) or not _reachable(c, person):
        return None
    author = message.get("sender_id") or ""
    unsolicited = False
    if (
        _cause(author) == "bot"
        and not replay
        and message.get("kind") in ("say", "notice")
        and not solicited(
            c,
            thread,
            author,
            person,
            message.get("refs"),
            message.get("in_reply_to"),
            addressed=False,
            before=message.get("seq"),
        )
    ):
        if unsolicited_today(c, author, person) >= H.UNSOLICITED_PER_DAY:
            if warnings is not None:
                warnings.append({"rule": "unsolicited_cap", "actor": person})
            return None
        unsolicited = True
    did = _insert_delivery(c, message, person, thread, root, "queue", reason if reason in REASONS else "member")
    if unsolicited and did:
        c.execute("UPDATE message_deliveries SET unsolicited=1 WHERE id=?", (did,))
    # A mention or a reply follows; anything else that reaches a person (their DM, a message written to them) gives
    # them the thread's row, a sidebar place and a read mark, as a join does, which follows nothing on a chat.
    _follow(c, thread["id"], person, FOLLOWS.get(reason, "joined"), (message.get("seq") or 1) - 1, root)
    if did is None:
        return None
    return {"recipient": person, "mode": "queue", "reason": reason}


# The marks the thread routes and task_comment write for a post's named way (backend/thread_api.py): route-only,
# refused from a client, so a client's own refs.delivery goes as it always did.
WAY_KEYS = ("send_way", "send_defer_for", "send_people")
# What the primary recipient's own delivery left on the message (its way, a hold): another recipient is judged
# without them.
PRIMARY_MARKS = ("quiet", "delivery", "can_wait", "held_by", *WAY_KEYS)


def named_way(refs):
    """The way a post named for whom it reaches (refs.send_way): 'queue' or 'defer', else None, Steer: into a running
    turn, as always."""
    way = refs.get("send_way") if isinstance(refs, dict) else None
    return way if way in ("queue", "defer") else None


def _judged(message):
    """The message as a recipient other than its primary one is judged: without the marks the primary's way or hold
    left (a bot_to_bot hold, a rule's hold, a named way's quiet). A message quiet by its writer stays quiet."""
    refs = message.get("refs") or {}
    if not any(refs.get(k) for k in ("send_way", "can_wait", "held_by")):
        return message
    return {**message, "refs": {k: v for k, v in refs.items() if k not in PRIMARY_MARKS}}


def _deliver_bot(c, thread, root, message, bot, reason, replay=False, entry=None):
    """One bot's delivery and wake, under the wake rule and the loop guard. None when it gets no delivery. `entry`: its
    line of `plan` (mode `queue`: its run waits for its running turn; `defer`: it starts at the deadline)."""
    entry = entry or {"mode": "steer", "defer_for": None}
    if reason in FOLLOWS:
        _follow(c, thread["id"], bot, FOLLOWS[reason], (message.get("seq") or 1) - 1, root)
    if replay or not _reachable(c, bot):
        return None
    judged = _judged(message)
    author = message.get("sender_id") or ""
    if _cause(author) == "bot" and (reason == "follower" or reason == "reply" and audience_of(root) == "task"):
        # A bot's plain post reaches a following bot at its next turn (bot_to_bot): an @mention or needs_action wakes.
        # On a task's thread a bot's reply to a bot waits the same way unless what it answers asked for an answer
        # (needs-action, wait_s), so two agents' answers never ping-pong; the loop guard stays the backstop.
        from . import rules

        if rules.bot_to_bot_decision(
            c,
            author,
            bot,
            message.get("kind") or "say",
            dict(judged.get("refs") or {}),
            message.get("body") or "",
            thread,
            message.get("in_reply_to"),
        ):
            _insert_delivery(c, message, bot, thread, root, "defer", reason)
            _defer_note(c, message, bot)
            return {"recipient": bot, "mode": "defer", "reason": reason, "state": "pending"}
    mode, rule = wake_mode(c, thread, judged, bot, reason)
    if mode is None:
        return None
    way = entry["mode"] if entry["mode"] in ("queue", "defer") else None
    state = "pending"
    if mode in ("queue", "steer") and _cause(author) == "bot" and _over_guard(c, root["id"]):
        state = "capped"
    did = _insert_delivery(c, message, bot, thread, root, mode, reason, state=state)
    if state == "capped":
        _capped_notice(c, root)
    elif mode in ("queue", "steer"):
        carrier = _carrier(c, thread, message, bot, reason, rule, way=way)
        if carrier is None:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (_now(), did))
            return {"recipient": bot, "mode": mode, "reason": reason, "state": "moot"}
        c.execute("UPDATE message_deliveries SET carrier_id=? WHERE id=?", (carrier, did))
        if way == "defer":
            # The carrier waits, quiet: the bot's next turn here takes it, or its deadline starts its run.
            _defer(c, root, bot, carrier, thread["id"], entry.get("defer_for"))
            c.execute("UPDATE message_deliveries SET mode='defer', updated_at=? WHERE id=?", (_now(), did))
            mode = "defer"
    elif mode == "defer":
        _defer_note(c, message, bot)
    return {"recipient": bot, "mode": mode, "reason": reason, "state": state}


def _reachable(c, actor):
    """Rule 2 for one further delivery (hubdb._reach, without refusing the post): a person on the roster, or a bot that
    runs or is held, whose work waits for it."""
    resolved = H.resolve_actor(c, actor)
    if not resolved:
        return False
    if H.is_bot(resolved):
        return (H.bot(c, H.actor_id(resolved)) or {}).get("state") in ("active",) + H.HELD_STATES
    return True


def solicited(c, thread, bot, person, refs=None, in_reply_to=None, *, addressed=True, before=None):
    """Whether `bot`'s post reaches `person` solicited (contract §4.7), for one delivery: a task or approval ref, an access
    request card the server built for them to decide (hubdb.check_message_refs refuses that ref from anyone else; a key
    grant is proposed with the bot's own note, so it stays under the cap), a reply to them, a DM they opened, or a post that answers them. `addressed`: the post is
    addressed to them, so a thread they opened that is not a Home counts too, as it always did. `before`: the post's own
    seq, once it is written. Having opened a Home never counts: it is the owner's lasting place, so opening it asks for
    nothing."""
    refs = refs or {}
    if refs.get("task") or refs.get("approval") or refs.get("card") == "access_request":
        return True
    row = thread_row(c, thread)
    if row is None:
        return False
    if in_reply_to:
        parent = c.execute("SELECT sender_id, conversation_id FROM messages WHERE id=?", (in_reply_to,)).fetchone()
        if parent and parent["sender_id"] == person and parent["conversation_id"] == row["id"]:
            return True
    root = root_of(c, row)
    audience = audience_of(root)
    direct = audience in ("personal", "participants")
    if direct or (addressed and audience != "home"):
        stored = c.execute("SELECT owner_id FROM conversations WHERE id=?", (root["id"],)).fetchone()
        if (stored and stored[0] == person) or H._opener(c, root["id"]) == person:
            return True
    return _answers(c, row["id"], bot, person, before, direct or home_owner(root) == bot)


def _answers(c, thread_id, bot, person, before, own_place):
    """Whether the person's latest message here spoke to the bot (addressed to it, an @mention, a reply to it, or any
    message in its own DM or Home) and the bot has not posted since. Reads back ANSWER_WINDOW messages at most."""
    below = " AND seq<?" if before else ""
    args = (thread_id, *((int(before),) if before else ()), ANSWER_WINDOW)
    for row in c.execute(
        "SELECT id, sender_id, recipient_id, in_reply_to FROM messages WHERE conversation_id=? "
        f"AND seq IS NOT NULL AND deleted_at IS NULL{below} ORDER BY seq DESC LIMIT ?",
        args,
    ).fetchall():
        if row["sender_id"] == bot:
            return False
        if row["sender_id"] != person:
            continue
        if own_place or row["recipient_id"] == bot:
            return True
        if c.execute(
            "SELECT 1 FROM message_mentions WHERE message_id=? AND actor=? AND in_audience=1", (row["id"], bot)
        ).fetchone():
            return True
        replied = (
            c.execute("SELECT sender_id FROM messages WHERE id=?", (row["in_reply_to"],)).fetchone()
            if row["in_reply_to"]
            else None
        )
        return bool(replied and replied["sender_id"] == bot)
    return False


def unsolicited_today(c, author, person):
    """The unsolicited posts by `author` that reached `person` today, counted per delivery."""
    return c.execute(
        "SELECT COUNT(*) FROM message_deliveries d JOIN messages m ON m.id=d.message_id "
        "WHERE d.recipient=? AND d.created_at>=? AND d.unsolicited=1 AND m.sender_id=?",
        (person, H.now()[:10], author),
    ).fetchone()[0]


def _dm_members(c, root, rows=None):
    members = (
        rows
        if rows is not None
        else [r[0] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))]
    )
    members = list(members)
    audience = audience_of(root)
    # A DM's member rows are all of it. A special room has none: its owner and its bot are its people.
    if audience == "personal" and root.get("room_key"):
        members += [root.get("owner_id")] + list(root.get("participants") or [])
    if audience == "participants":
        members += list(root.get("participants") or [])
    return [a for a in dict.fromkeys(members) if str(a).startswith(("human:", "bot:"))]


def legacy_participants(c, conv):
    """Who a legacy caller (an old client or runner) may address in this conversation. A thread with a stored audience
    also counts its native members (as _dm_members reads them): a native DM lists only its starter in
    participants_json, and the other people are its thread members. A legacy row keeps its participant list."""
    people = list((conv or {}).get("participants") or [])
    root = root_of(c, conv) if conv else None
    if not root or not root.get("audience"):
        return people
    return list(dict.fromkeys(people + _dm_members(c, root)))


def _sub_thread_posters(c, thread_id, exclude):
    """The bots that posted in this sub-thread: a reply in it wakes them (rule 3)."""
    return [
        r[0]
        for r in c.execute(
            "SELECT DISTINCT sender_id FROM messages WHERE conversation_id=? AND id<>? "
            "AND sender_id LIKE 'bot:%' AND deleted_at IS NULL",
            (thread_id, exclude),
        )
    ]


def _outside(c, thread_id):
    try:
        return [
            r[0]
            for r in c.execute(
                "SELECT actor FROM thread_members WHERE thread_id=? AND actor LIKE 'slack:%' AND role='member'",
                (thread_id,),
            )
        ]
    except Exception:  # noqa: BLE001
        return []


def _insert_delivery(c, message, recipient, thread, root, mode, reason, *, state="pending"):
    """One delivery row, or None when a person gets no delivery for it (hubdb.counts_for_person: task news, and a bot's
    post in a task's thread that did not @mention them). It stays in the conversation. Every person's delivery in Python
    passes here (_deliver_person, task_opened)."""
    if recipient.startswith("human:") and not H.counts_for_person(c, message, reason, thread["id"]):
        return None
    did = _new_id()
    now = _now()
    c.execute(
        "INSERT OR IGNORE INTO message_deliveries(id,message_id,recipient,thread_id,root_id,mode,reason,cause,"
        "state,revision,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            did,
            message["id"],
            recipient,
            thread["id"],
            root["id"],
            mode,
            reason,
            _cause(message.get("sender_id")),
            state,
            int(message.get("revision") or 0),
            now if recipient.startswith(DELIVERY_PREFIXES) else None,
            message.get("created_at") or now,
            now,
        ),
    )
    row = c.execute(
        "SELECT id FROM message_deliveries WHERE message_id=? AND recipient=?", (message["id"], recipient)
    ).fetchone()
    return row[0] if row else did


def wake_mode(c, thread, message, bot, reason):
    """The thread wake rule for one bot: (mode, rule id), or (None, None) for no delivery. Whatever addresses it (a DM,
    mention, ask or assign, its Home, a sub-thread it posted in, a reply to its message) and a live follow queue a run;
    a digest follower gets a digest. The existing wake engine still judges each queued delivery and may make it wait."""
    from . import rules

    if quiet_notice(message) or never_wakes(message.get("refs"), bot):
        return None, None
    if reason in (*ADDRESSED, "follower"):
        mode = "queue"
    elif reason == "digest":
        return "digest", rules.THREAD_WAKE
    else:
        return None, None
    return rules.thread_wake(c, message, bot, thread, mode)


NO_WAKE_REF_KEYS = ("follow_up", "card", "earlier_messages")


def quiet_notice(message):
    """A legacy follow-up nudge (refs.follow_up), an update card or a closed-history notice (refs.card, refs.earlier_messages)
    is read,
    never a reason to start a run."""
    refs = (message or {}).get("refs") or {}
    if not isinstance(refs, dict):
        return False
    call = refs.get("call")
    # A call's card and its record after it (transcript, action items: backend/calls.py) are the call's place in the
    # thread, not something said to its bots.
    return any(refs.get(k) for k in NO_WAKE_REF_KEYS) or (
        isinstance(call, dict) and bool(call.get("card") or call.get("record"))
    )


def carrier_current(c, carrier, bot):
    """Whether a carrier may still start `bot`'s run: the message it carries is still there, undeleted, in the same
    thread, the bot is still in that thread's audience, and the per-message check passes for it. Checked when the
    carrier is written and again when its job is claimed (execution.start_claimed)."""
    carrier = dict(carrier or {})
    refs = carrier.get("refs") or H._json(carrier.get("refs"), {}) or {}
    source = H.message(c, refs.get("carries")) if isinstance(refs, dict) and refs.get("carries") else None
    if not source or source.get("conversation_id") != carrier.get("conversation_id"):
        return False
    return source_readable(c, thread_row(c, source["conversation_id"]), source, bot)


def source_readable(c, thread, message, bot):
    """Whether `bot` may receive `message` written in `thread`: it is in the thread's audience and reads the message (the
    check a carrier needs, `_carrier`; question_marks.replied clears only the ❓ of an agent that passes it)."""
    if thread is None or not audience_has(c, thread, bot):
        return False
    from . import task_privacy

    return task_privacy.message_readable(c, bot, message)


def still_addressed(c, message, bot):
    """Whether a queued message may still start `bot`'s run or join one, checked before the run gets any grant: a carrier
    while it passes `carrier_current`, and a message addressed to the bot while the bot is still in its thread's audience,
    so removal from a thread stops what was already queued. A conversation that predates threads and a task's own room
    are left to the per-message check, as they were read before; so is a task's turn outside a members thread, where the
    bot works for the task and may never have been in the chat it started in."""
    message = dict(message or {})
    refs = message.get("refs") or H._json(message.get("refs"), {}) or {}
    if isinstance(refs, dict) and refs.get("carries"):
        return carrier_current(c, message, bot) and (refs.get("wake") != NOTE_WAKE or _notes_wait_in(c, message, bot))
    thread = thread_row(c, message.get("conversation_id"))
    root = root_of(c, thread) if thread is not None else None
    if root is None or root.get("audience") not in AUDIENCES:
        return True
    audience = audience_of(root)
    if audience == "task" or (audience != "members" and H.message_task_id(message, H.conversation(c, thread["id"]))):
        return True
    return audience_has(c, thread, bot)


def note_wake(message):
    """Whether a message is Tico's notice that starts a run for a thread's waiting private notes."""
    message = message or {}
    refs = message.get("refs") or H._json(message.get("refs"), {}) or {}
    return bool(isinstance(refs, dict) and refs.get("wake") == NOTE_WAKE and message.get("sender_id") == H.TICO_ACTOR)


def replace_note_wake(c, message, bot):
    """A wake refused at its claim was one run for all its thread's notes, anchored to one of them. The anchor gone or
    unreadable leaves the others with no run, so this writes another, anchored to one the bot still reads: the claim asks
    what `_carrier` just asked, so it cannot be refused the same way, and each refusal takes back the note it was for.
    A batch with nothing readable is cancelled whole, so the next read moves past it and this ends with the notes."""
    if not note_wake(message):
        return None
    thread = thread_row(c, message.get("conversation_id"))
    root = root_of(c, thread) if thread is not None else None
    if not root:
        return None
    while True:
        rows = c.execute(
            f"SELECT n.* FROM notes n JOIN messages m ON m.id=n.message_id JOIN conversations t ON t.id=m.conversation_id "
            f"WHERE n.to_actor=? AND coalesce(t.root_id,t.id)=? AND {H.NOTE_WAITING_SQL} ORDER BY n.created_at,n.rowid LIMIT ?",
            (bot, root["id"], NOTES_READ),
        ).fetchall()
        if not rows:
            return []
        kept = revalidate_notes(c, bot, [dict(r) for r in rows])
        if kept:
            return wake_note_threads(c, bot, kept)


def _notes_wait_in(c, message, bot):
    """Whether any note still waits in a notice's thread tree: another run there may have carried them first, and a run
    with nothing to carry costs a turn for nothing."""
    thread = thread_row(c, message.get("conversation_id"))
    root = root_of(c, thread) if thread is not None else None
    return (
        bool(root)
        and c.execute(
            "SELECT 1 FROM notes n JOIN messages m ON m.id=n.message_id JOIN conversations t ON t.id=m.conversation_id "
            f"WHERE n.to_actor=? AND coalesce(t.root_id,t.id)=? AND {H.NOTE_WAITING_SQL} LIMIT 1",
            (bot, root["id"]),
        ).fetchone()
        is not None
    )


def moot_delivery(c, message, bot):
    """The delivery of a message whose job was cancelled at its claim: nothing will come of it."""
    refs = (message or {}).get("refs") or {}
    source = (refs.get("carries") if isinstance(refs, dict) else None) or (message or {}).get("id")
    c.execute(
        "UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? AND recipient=? "
        "AND state IN ('pending','capped')",
        (_now(), source, bot),
    )


def note_readable(c, note, bot):
    """Whether a waiting note may still reach `bot`'s run. A deferred thread message (`message_id`) goes only while the
    bot may read its source now: a bot removed from the thread, or one whose access to the message has gone, loses it.
    A note with no source message has nothing to lose."""
    mid = (note or {}).get("message_id")
    if not mid:
        return True
    message = H.message(c, mid)
    if not message:
        return False
    return source_readable(c, thread_row(c, message["conversation_id"]), message, bot)


def revalidate_notes(c, bot, notes):
    """The notes out of `notes` that `bot` may still be told: each one whose source it can no longer read is cancelled
    and its copied words cleared, so no run carries them. Called where a run claims its notes (execution.claim)."""
    kept = []
    for item in notes:
        if note_readable(c, item, bot):
            kept.append(item)
            continue
        c.execute(
            "UPDATE notes SET body='', canceled_at=COALESCE(canceled_at,?), canceled_by=? WHERE id=?",
            (_now(), H.TICO_ACTOR, item["id"]),
        )
        H.event(c, H.TICO_ACTOR, "note.cancel", item["id"], {"reason": "source_unreadable"})
    return kept


def _bots_only_room(root):
    """A direct room with no person in it. A bot's plain message there is told to the other bot's next run whatever
    starts it (backend/bot_to_bot.py): only those two bots and whoever reads both read it."""
    people = root.get("participants") or []
    return (
        audience_of(root) in ("participants", "personal")
        and bool(people)
        and all(str(p).startswith("bot:") or p == H.TICO_ACTOR for p in people)
    )


def _note_source(c, note):
    """(the source message's stored row, its thread, its root) of a note copied from a message, else Nones."""
    mid = (note or {}).get("message_id")
    row = read_cache.one_dict(c, H.MESSAGE_SQL, (mid,)) if mid else None  # a list's page primed (H.prime_messages)
    thread = thread_row(c, row["conversation_id"]) if row else None
    return (row, thread, root_of(c, thread)) if thread is not None else (None, None, None)


def _source_private(c, source, thread, root):
    """Whether a message must stay in its own thread's session: its thread is private, it ties to something narrower than
    its thread (a private task, a meeting, a legacy audience), or its private task's room. A message in a bots' direct
    room with nothing narrower goes as bot_to_bot says."""
    if _narrower_than_thread(c, source):
        return True
    if _bots_only_room(root):
        return False
    return any(private_task_thread(c, row) or audience_class(row) == "private" for row in (thread, root))


def note_fits_run(c, note, conv, run_class):
    """Whether a waiting note may enter this run's prompt. A run's session outlives the run and answers whoever reads its
    thread, so a note copied from a private message goes only into a private session of the same thread tree, whatever
    started the run. A note with no source, or a public source, goes with any run: what a company thread says takes
    nothing from a session that reads less or more."""
    source, thread, root = _note_source(c, note)
    if source is None or not _source_private(c, source, thread, root):
        return True
    return run_class == "private" and root["id"] == (conv.get("root_id") or conv["id"])


def notes_for_run(c, bot, conv, run_class):
    """(the notes this run carries, the notes it leaves for their own threads) of `bot`, oldest first, each one checked
    against its source first (revalidate_notes). Reads past a run's own batch, so private notes that wait for their own
    thread's turn never hide the ones this run may carry."""
    fits, left = [], []
    for item in revalidate_notes(c, bot, H.notes_waiting(c, H.actor_id(bot), limit=NOTES_READ, unheld=True)):
        if not note_fits_run(c, item, conv, run_class):
            left.append(item)
        elif len(fits) < NOTES_PER_RUN:
            fits.append(item)
    return fits, left


def wake_note_threads(c, bot, notes):
    """One run in each thread whose notes a run of `bot` had to leave, in that thread's own session, where they fit. A bot's
    plain mention still waits for the bot's next run: this is called only at one, per thread and not per message, and a
    thread with such a run waiting gets no other. The run it starts carries them, so it writes no further one for them.
    Returns the notices written."""
    written, seen = [], set()
    for item in notes:
        source, thread, root = _note_source(c, item)
        if source is None or root["id"] in seen:
            continue
        seen.add(root["id"])
        if len(seen) > NOTE_WAKE_THREADS:
            break
        if c.execute(
            "SELECT 1 FROM jobs j JOIN message_refs m ON m.id=j.message_id JOIN conversations t ON t.id=m.conversation_id "
            "WHERE j.bot_id=? AND j.state IN ('queued','leased') AND m.ref_wake=? "
            "AND coalesce(t.root_id,t.id)=? LIMIT 1",
            (H.actor_id(bot), NOTE_WAKE, root["id"]),
        ).fetchone():
            continue
        made = _carrier(
            c,
            thread,
            H.message(c, source["id"]),
            bot,
            "mention",
            None,
            wake=NOTE_WAKE,
            body="Messages in this thread waited for your next run; they are in this run's notes.",
        )
        if made:
            written.append(made)
    return written


def note_source_shown(c, auth, who, note):
    """Whether whoever asks may read a note's copied words: the note is the message, so the asker reads the message. A
    person and an external agent by their own rights. A bot's run by what its session holds: the note it carries, a public
    one, or one in the thread tree the run was granted. A bots' direct room stays with reading both bots, as it was."""
    source, thread, root = _note_source(c, note)
    if not (note or {}).get("message_id"):
        return True
    if source is None:
        return False
    private = _source_private(c, source, thread, root)
    if not private and _bots_only_room(root):
        return True
    v = viewer(auth, who)
    run = v.runner_turn and who.attempt_id
    if run and note.get("carried_by") == who.attempt_id:
        return True
    if run and not private:
        return True
    if run:
        return _run_session(c, who.attempt_id) == (root["id"], "private")
    return message_readable(c, v, source)


def _run_session(c, attempt_id):
    """(the root, private or public) a run's session belongs to, as its claim keyed it."""
    from .execution import thread_payload

    row = c.execute(
        "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (attempt_id,)
    ).fetchone()
    message = H.message(c, row["message_id"]) if row else None
    conv = thread_payload(c, H.conversation(c, message["conversation_id"]), message) if message else None
    return (conv["root_id"], conv["audience_class"]) if conv else (None, None)


def _carrier(c, thread, message, bot, reason, rule, wake="thread", body=None, way=None):
    """A Tico notice to `bot` in the same thread whose job starts its run for `message`, or None when the bot may not
    read that message. No seq: no timeline, counter or SSE thread view shows it. It carries the source's provenance
    by reference: the per-message check reads a carrier as the message it carries (task_privacy.message_readable),
    and its legacy audience is copied. In a task's own thread it is stamped as `bot`'s session message. `way` (named_way): a queued carrier stays out of a running turn
    (execution.inputs); a deferred one is quiet, and starts no run until its deadline."""
    if not source_readable(c, thread, message, bot):
        return None
    cid = _new_id()
    refs = {"carries": message["id"], "wake": wake, "reason": reason, "from": message.get("sender_id")}
    source = H._json(message.get("refs"), {}) or {}
    if H.delegated(source):
        refs["via"] = source["via"]  # written in the person's name, not by their hand: neither is its carrier
    if rule:
        refs["rule"] = rule
    if way == "queue":
        refs["delivery"] = "queue"
    elif way == "defer":
        refs["quiet"] = True
    author = message.get("sender_id") or ""
    from .files import page_references

    sources = source.get("body_sources", [])
    body, refs = H.sourced_text(
        body or f"{author} in this thread: {message.get('body') or ''}",
        [*sources, *({"file": fid} for fid in sorted(page_references(message, c)))],
        refs,
    )
    legacy = c.execute("SELECT legacy_audience FROM messages WHERE id=?", (message["id"],)).fetchone()
    dumped, created = H._dump(refs), _now()
    # In a task's own thread a carrier is a message in the session of the agent it was written for: it copies words
    # from another session (or a comment), and no other agent's replay shows it (task_privacy.page `session`).
    own = thread.get("kind") == "task" and thread.get("task_id") and not thread.get("parent_id")
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,in_reply_to,created_at,"
        "origin_id,revision,restricted,legacy_audience,session_agent_id) VALUES(?,?,?,?,'notice',?,?,NULL,?,?,0,1,?,?)",
        (
            cid,
            thread["id"],
            H.TICO_ACTOR,
            bot,
            body,
            dumped,
            created,
            mint_origin(c),
            legacy[0] if legacy else None,
            bot if own else None,
        ),
    )
    from .enqueue import enqueue

    enqueue(c, {"id": cid, "sender_id": H.TICO_ACTOR, "recipient_id": bot, "refs": dumped, "created_at": created})
    return cid


def _defer_note(c, message, bot):
    """A deferred delivery rides to the bot's next run as a quiet note, as bot_to_bot.hold leaves one."""
    try:
        body, refs = H.sourced_text(str(message.get("body") or "")[:2000], refs={"message_id": message["id"]})
        c.execute(
            "INSERT INTO notes(id,from_actor,to_actor,body,created_at,message_id) VALUES(?,?,?,?,?,?)",
            (_new_id(), message.get("sender_id") or H.TICO_ACTOR, bot, body, _now(), refs["message_id"]),
        )
    except Exception:  # noqa: BLE001, S110 - a bare hub database has no notes table
        pass


# ----------------------------------------------------------------------------- the loop guard
def _guard_window():
    return H.shift(_now(), hours=-1)


def _guard_used(c, root_id):
    return c.execute(
        "SELECT COUNT(*) FROM message_deliveries WHERE root_id=? AND created_at>=? AND cause='bot' "
        "AND recipient LIKE 'bot:%' AND mode IN ('steer','queue') AND state<>'capped'",
        (root_id, _guard_window()),
    ).fetchone()[0]


def _over_guard(c, root_id):
    return _guard_used(c, root_id) >= LOOP_GUARD_PER_HOUR


def _guard_primary(c, root, message, bot):
    """A bot's message to a bot through `post`, past the guard: the run it would start waits (`capped`), never lost."""
    if _cause(message.get("sender_id")) != "bot" or (message.get("refs") or {}).get("quiet"):
        return
    n = c.execute(
        "SELECT COUNT(*) FROM message_deliveries WHERE root_id=? AND created_at>=? AND cause='bot' "
        "AND recipient LIKE 'bot:%' AND mode IN ('steer','queue') AND state<>'capped' AND message_id<>?",
        (root["id"], _guard_window(), message["id"]),
    ).fetchone()[0]
    if n < LOOP_GUARD_PER_HOUR:
        return
    c.execute(
        "UPDATE message_deliveries SET state='capped', updated_at=? WHERE message_id=? AND recipient=?",
        (_now(), message["id"], bot),
    )
    if c.execute("SELECT 1 FROM jobs WHERE id=? AND state='queued'", (message["id"],)).fetchone():
        c.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (message["id"],))
    _capped_notice(c, root)


def _capped_notice(c, root):
    """One Needs-you event per root while it has capped deliveries (threads.capped lists them)."""
    if c.execute(
        "SELECT 1 FROM events WHERE action='thread.capped' AND target=? AND created_at>=? LIMIT 1",
        (root["id"], _guard_window()),
    ).fetchone():
        return
    _event(c, H.TICO_ACTOR, "thread.capped", root["id"], {"limit": LOOP_GUARD_PER_HOUR})


def capped(c, v):
    """The roots the viewer reads that hold capped wakes: [{root_id, title, count, oldest}]."""
    v = viewer(None, v)
    rows = c.execute(
        "SELECT root_id, COUNT(*) AS n, MIN(created_at) AS oldest FROM message_deliveries "
        "WHERE state='capped' GROUP BY root_id ORDER BY oldest LIMIT 200"
    ).fetchall()
    out = []
    for r in rows:
        if r["root_id"] and thread_readable(c, v, r["root_id"]):
            t = thread_row(c, r["root_id"]) or {}
            out.append(
                {"root_id": r["root_id"], "title": t.get("subject") or "", "count": r["n"], "oldest": r["oldest"]}
            )
    return out


def _involved(c, v, root):
    """The viewer owns the root, is a member or participant, or follows it: whose Needs attention its holds are."""
    if root.get("owner_id") == v.actor or v.actor in (root.get("participants") or []):
        return True
    if _is_member(c, v, root["id"]):
        return True
    return (
        c.execute(
            "SELECT 1 FROM thread_followers WHERE thread_id=? AND actor=? AND following=1", (root["id"], v.actor)
        ).fetchone()
        is not None
    )


def resume_capped(c, root_id, *, limit=None):
    """Let capped wakes in this root go, oldest first: each starts its run through a carrier. A person posting in the
    root lets them all go; the scheduler (`reopen_windows`) lets go as many as the reopened window allows, and each of
    those counts in the window from now, or the next pass would see room again and the whole backlog would go at once."""
    rows = c.execute(
        "SELECT d.*, m.conversation_id AS cid FROM message_deliveries d JOIN messages m ON m.id=d.message_id "
        "WHERE d.root_id=? AND d.state='capped' ORDER BY d.created_at, d.id"
        + (" LIMIT %d" % int(limit) if limit is not None else ""),
        (root_id,),
    ).fetchall()
    for d in rows:
        message = H.message(c, d["message_id"])
        thread = thread_row(c, d["cid"])
        if not message or not thread:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (_now(), d["id"]))
            continue
        carrier = _carrier(c, thread, message, d["recipient"], d["reason"], None)
        if carrier is None:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (_now(), d["id"]))
            continue
        now = _now()
        c.execute(
            "UPDATE message_deliveries SET state='pending', carrier_id=?, updated_at=?, created_at=? WHERE id=?",
            (carrier, now, now if limit is not None else d["created_at"], d["id"]),
        )
    if rows:
        _event(c, H.TICO_ACTOR, "thread.resumed", root_id, {"deliveries": len(rows)})
    return len(rows)


def _reopened(c):
    """[(root_id, room)]: the roots with capped wakes whose rolling hour has room, those waiting longest first, at most
    REOPEN_ROOTS. A root with no room has had a full hour's wakes, so it soon gives way to the older ones."""
    out = []
    for r in c.execute(
        "SELECT root_id FROM message_deliveries WHERE state='capped' AND root_id IS NOT NULL "
        "GROUP BY root_id ORDER BY MIN(created_at) LIMIT ?",
        (REOPEN_ROOTS,),
    ).fetchall():
        room = LOOP_GUARD_PER_HOUR - _guard_used(c, r[0])
        if room > 0:
            out.append((r[0], room))
    return out


def reopen_windows(c):
    """Let go, in each root with capped wakes, as many as its rolling hour has room for. Returns how many."""
    return sum(resume_capped(c, root_id, limit=room) for root_id, room in _reopened(c))


def reopen_due(store):
    """The scheduler's pass, on every tick and with no model: with nothing capped it reads one index, and it takes the
    write lock only when a window has room."""
    with store.read() as c:
        if not _reopened(c):
            return 0
    with store.transaction() as c:
        return reopen_windows(c)


# ----------------------------------------------------------------------------- the write door
def _actor_of(principal):
    v = _as_viewer(principal)
    return (v.actor if v else str(principal or "")), v


def _held_answer(c, v, gate):
    """A held post's answer as its sender reads it: the authorized hold view (text, can_withdraw, the nonce for a
    reviewer). A caller with no viewer gets the check's own view."""
    from . import org_rule_check

    return org_rule_check.held_answer(c, v.who, gate, auth=v.auth) if v else org_rule_check.answer(gate)


def _post_making(c, principal, thread_id, body, start, parent_message_id, checked, args):
    """The part of a post that makes its thread: everything is checked, then the org-rule verdict is applied, and only
    a message that goes makes the thread (or the sub-thread). Returns {"held": answer} or the thread to post in."""
    actor, v = _actor_of(principal)
    if not str(body or "").strip() and not args.get("attachments"):
        raise Problem("empty", "Write the message", 422)
    plan = None
    if start is not None:
        if thread_id:
            raise Problem("start", "A post that starts a thread names no thread", 422)
        start = dict(start)
        if "dm" in start:
            members = _dm_members_for(c, actor, start.get("dm"))
            existing = _open_dm(c, actor, members, legacy=not start.get("private"))
            plan = (
                None
                if existing
                else _create_plan(c, principal, audience="personal", members=members, title=start.get("title") or "")
            )
            if existing:
                thread_id = existing
        else:
            allowed = ("title", "audience", "audience_group_id", "members", "task_id", "kind", "pin_for_members")
            plan = _create_plan(c, principal, **{k: start[k] for k in allowed if k in start})
    else:
        parent = H.message(c, parent_message_id)
        thread = thread_row(c, thread_id)
        if not parent or thread is None or parent["conversation_id"] != thread["id"]:
            raise Problem("not_found", "Message not found", 404)
        if v is not None and (not message_readable(c, v, parent) or not can_post(c, v, thread)):
            raise Problem("not_found", "Message not found", 404)
    text = str(body or "")
    gate = None
    if checked is not None:
        from . import org_rule_check

        replay = {
            "thread_id": thread_id if start is None else None,
            "body": text,
            "kind": args.get("kind"),
            "refs": args.get("refs") or None,
            "parent_message_id": parent_message_id,
            "recipient_id": args.get("recipient_id"),
            "via": args.get("via"),
            "origin": args.get("origin"),
            "attachments": args.get("attachments"),
            # Every post argument Send anyway replays (THREAD_REPLAY), as an in-thread hold stores them. No caller
            # holds a start or a sub-thread's first message with these today (the routes refuse `in_reply_to` beside
            # `parent_message_id`, and `_post` refuses `ask` with either); stored so a new caller loses none.
            "in_reply_to": args.get("in_reply_to"),
            "ask": args.get("ask"),
            "start": start,
        }
        gate = org_rule_check.apply(c, checked, text, replay, audience_now=org_rule_check.thread_people(c, replay))
        if gate and gate.get("moved"):
            raise Problem(
                "moved", "The thread changed while the message was checked; send it again", 409, retryable=True
            )
        if gate and gate.get("held"):
            _emit_message_held(c, thread_row(c, thread_id) if thread_id else None, actor, gate)
            return {"held": _held_answer(c, v, gate)}
        if gate and gate.get("warn"):
            text = org_rule_check.warned_text(gate, text)
    if plan is not None:
        thread_id = _create_from(c, principal, plan)["id"]
    elif start is None:
        thread_id = sub_thread(c, principal, parent_message_id)["id"]
    return {"thread_id": thread_id, "body": text, "gate": gate}


def post(
    c,
    principal,
    thread_id,
    body,
    *,
    kind="say",
    refs=None,
    parent_message_id=None,
    to_actor=None,
    via=None,
    origin=None,
    checked=None,
    attachments=None,
    start=None,
    in_reply_to=None,
    reach=False,
    unmarked=None,
    ask=None,
):
    """Write a message (contract §3.1). Inside the caller's write transaction; `checked` is the org-rule verdict its
    preflight returned outside it.

    A post that would make a thread (`start`: a new thread's `create` arguments, or `{"dm": [...], "title"}`, with
    `thread_id` None; or a `parent_message_id` with no sub-thread yet) is checked first: a held message makes
    nothing, and its Send anyway replays this same post.

    `reach`: the post is a bot's own write through the API, so whoever it reaches must be in the bot's reach
    (backend/reach.py check_post); a run's reply to what woke it, and a held post a person sends anyway, are not.

    `unmarked`: digests of suspect keys the person un-marked in the Tools chat (backend/secret_drop.py), the only
    suspects its backstop lets through, and only from the web.

    `ask`: the person's answer to a ❓ in this chat by name (`qmark:<id>`, its card): sent only while that ❓ is open,
    and it clears that ❓ alone (question_marks.answer_check), here and in Send anyway's replay."""
    H.check_message_refs(refs)
    thread = thread_row(c, thread_id) if thread_id else start
    on_task = H.message_task_id({"refs": refs}, thread)
    with H.refusal_task(on_task):
        return _atomic(
            c,
            "threads_post",
            lambda: _post(
                c,
                principal,
                thread_id,
                body,
                kind=kind,
                refs=refs,
                parent_message_id=parent_message_id,
                to_actor=to_actor,
                via=via,
                origin=origin,
                checked=checked,
                attachments=attachments,
                start=start,
                in_reply_to=in_reply_to,
                reach=reach,
                unmarked=unmarked,
                ask=ask,
            ),
        )


ANSWER_ELSEWHERE = "A ❓ is answered by name only in your chat with the bot that asked it: reply there in words"


def _atomic(c, name, write):
    """`write()` inside the caller's transaction, or, on a connection with none (a script, a legacy writer on a raw
    connection), inside one of its own that it commits: a read snapshot taken on the way (live_privacy.sources begins
    one when none is open) must never leave the connection in an open transaction that its later writes vanish into."""
    if c.in_transaction:
        return write()
    c.execute(f"SAVEPOINT {name}")
    try:
        out = write()
    except BaseException:
        c.execute(f"ROLLBACK TO {name}")
        c.execute(f"RELEASE {name}")
        raise
    c.execute(f"RELEASE {name}")
    return out


def _post(
    c,
    principal,
    thread_id,
    body,
    *,
    kind,
    refs,
    parent_message_id,
    to_actor,
    via,
    origin,
    checked,
    attachments,
    start,
    in_reply_to,
    reach,
    unmarked=None,
    ask=None,
):
    actor, v = _actor_of(principal)
    made_gate = None
    if origin and origin.get("origin_id") and start is not None:
        raise Problem("start", "A replicated message posts into a linked thread", 422)
    if ask and (start is not None or parent_message_id):
        raise Problem("validation", "An answer to a ❓ posts in the chat it was asked in", 422)
    if thread_id:
        # A person's old chat with a bot is now part of the bot's Home (backend/bot_home_merge.py).
        from . import bot_home_merge

        thread_id = bot_home_merge.home_for(c, thread_id) or thread_id
    if start is not None or (
        parent_message_id
        and not c.execute("SELECT 1 FROM conversations WHERE parent_message_id=?", (parent_message_id,)).fetchone()
    ):
        if to_actor and not ask and not str(to_actor).startswith("ext:"):
            # Before a hold can be made for it, the same checks as any post `to` someone: See (an unknown or unseen
            # recipient is the same 404), then Write on an agent.
            target = _named_recipient(c, v, thread_row(c, thread_id) if thread_id else None, actor, to_actor)
            _require_agent_write(c, v, actor, target, in_reply_to)
        made = _post_making(
            c,
            principal,
            thread_id,
            body,
            start,
            parent_message_id,
            checked,
            dict(
                kind=kind,
                refs=refs,
                recipient_id=to_actor,
                via=via,
                origin=origin,
                attachments=attachments,
                in_reply_to=in_reply_to,
                ask=ask,
            ),
        )
        if made.get("held") is not None:
            return made["held"]
        thread_id, body, parent_message_id, checked = made["thread_id"], made["body"], None, None
        made_gate = made["gate"]  # the verdict was applied as the thread was made: its breaks go on this message
    thread = thread_row(c, thread_id)
    if thread is None:
        raise Problem("not_found", "Thread not found", 404)
    if parent_message_id:
        parent = H.message(c, parent_message_id)
        if not parent or parent["conversation_id"] != thread["id"]:
            raise Problem("not_found", "Message not found", 404)
        if v is not None and not message_readable(c, v, parent):
            raise Problem("not_found", "Message not found", 404)
        thread = sub_thread(c, principal, parent_message_id)
    if v is not None:
        if denial(c, v, thread) is not None:
            raise Problem("not_found", "Thread not found", 404)
        if not can_post(c, v, thread):
            raise Problem("forbidden", "You can read this thread but not post in it", 403)
    H._message_writer(c, actor, {"refs": refs}, thread)
    if origin and origin.get("origin_id"):
        duplicate = _duplicate(c, origin, thread)
        if duplicate is not None:
            return duplicate
    if kind in H.OLD_MESSAGE_KINDS:
        raise Problem("kind", H.ASK_GONE, 422)
    if kind not in ("say", "notice", "steer"):
        raise Problem("kind", "A message is say, notice or steer", 422)
    from . import question_marks

    # A ❓ answered by name is checked before the rule check's verdict: a second tap is refused, never held.
    named, asker = question_marks.answer_check(c, actor, ask, thread or {"id": ""}) if ask else ("", "")
    text = str(body or "")
    if not text.strip() and not attachments:
        raise Problem("empty", "Write the message", 422)
    # A key in a person's message to the Tools owner is refused before it is stored, delivered or mirrored.
    secret_drop.refuse(c, thread, actor, text, via, unmarked)
    # A key in text from Slack or mail on a task is stored as a mark (backend/task_text_keys.py): typed in Tico, the
    # request guard refused it already.
    text = task_text_keys.mask_outside(c, thread, actor, text, via)
    given_refs, refs = refs, dict(refs or {})
    if via:
        refs["via"] = via
    if quiet_notice({"refs": refs}):
        refs["quiet"] = True  # nor does it start the addressed bot's run (enqueue reads quiet)
    if origin:
        refs["origin"] = {k: origin.get(k) for k in ("origin_id", "revision", "install", "actor") if origin.get(k)}
    if attachments:
        refs["attachments"] = list(attachments)
    # Text Tico carries in for a bot (a draft imported from setup, refs.no_mentions) names nobody: its @words reach no one.
    mentioned = [] if refs.get("no_mentions") else mentions(c, thread, text, author=actor)
    found = with_reply_mention(c, thread, actor, in_reply_to, mentioned)
    target = None
    if to_actor:
        if str(to_actor).startswith("ext:"):
            raise Problem("recipient", "An outside author cannot receive a thread post", 422)
        target = _named_recipient(c, v, thread, actor, to_actor)
        if not str(target).startswith(OUTSIDE_PREFIXES) and not audience_has(c, thread, target):
            raise Problem("forbidden", "That teammate cannot read this thread. Add them first.", 403)
        _require_agent_write(c, v, actor, target, in_reply_to, asker)
    elif audience_of(root_of(c, thread)) in ("personal", "participants") and not thread.get("parent_id"):
        others = [a for a in _dm_members(c, root_of(c, thread)) if a != actor]
        target = others[0] if len(others) == 1 else None
    if named:
        # A card answers only in the person's 1:1 chat with the bot that asked, the reply to that bot alone: a shared
        # chat's ❓ (a team's Home, a group DM) is answered with a plain reply there, as any message is.
        root = root_of(c, thread)
        one_to_one = audience_of(root) in ("personal", "participants") and not (thread or {}).get("parent_id")
        peers = [a for a in _dm_members(c, root) if a != actor] if one_to_one else []
        if peers != [asker] or target != asker:
            raise Problem("validation", ANSWER_ELSEWHERE, 422)
    if reach and v is not None:
        from . import reach as R

        R.check_post(
            c,
            v.who,
            thread,
            [a for a, _ in found],
            target if target and not str(target).startswith(OUTSIDE_PREFIXES) else None,
            in_reply_to=in_reply_to,
        )
    if target is None and kind in ("say", "steer"):
        # A post on a task's own thread is written to the first bot it gives a turn (its job, ride-along and
        # delegation key off it); the rest of whom it reaches get theirs from `deliver`.
        target = _task_primary(c, thread, actor, found, in_reply_to, refs)
    gate = None
    if checked is not None:
        # The org-rule verdict its preflight returned, applied inside the write: a hold writes nothing (no message, no
        # delivery) and answers with the hold; a warning goes on the recipients' copy. The payload is the body the
        # reviewer reads; `replay` is what Send anyway runs (org_rule_check's `threads` replayer: this post again as
        # the person it was held for, the check skipped). Callers preflight with operation `threads`.
        from . import org_rule_check

        replay = {
            "thread_id": thread_id,
            "body": text,
            "kind": kind,
            "refs": given_refs or None,
            "parent_message_id": parent_message_id,
            "recipient_id": to_actor,
            "via": via,
            "origin": origin,
            "attachments": attachments,
            "in_reply_to": in_reply_to,
            **({"ask": ask} if ask else {}),  # a hold from before, or of any other post, is as it was
        }
        gate = org_rule_check.apply(c, checked, text, replay, audience_now=org_rule_check.thread_people(c, replay))
        if gate and gate.get("moved"):
            raise Problem(
                "moved", "The thread changed while the message was checked; send it again", 409, retryable=True
            )
        if gate and gate.get("held"):
            _emit_message_held(c, thread, actor, gate)
            return _held_answer(c, v, gate)
        if gate and gate.get("warn"):
            text = org_rule_check.warned_text(gate, text)
    assert thread is not None  # found above, or its sub-thread
    token = POSTING.set({"origin": origin or {}, "attachments": bool(attachments), "via": via})
    try:
        with question_marks.answering(named) if named else nullcontext():
            if target and not str(target).startswith(OUTSIDE_PREFIXES):
                message = H.say(c, actor, target, text, thread["id"], kind, refs, in_reply_to=in_reply_to)
            else:
                message = _write_open(c, actor, text, thread, kind, refs, target, in_reply_to)
    finally:
        POSTING.reset(token)
    if named and not question_marks.cleared_by(c, named, (message or {}).get("id")):
        raise Problem("answered", question_marks.ANSWERED, 409)  # it did not answer that ❓: write nothing
    if message and (gate or made_gate):
        from . import rule_breaks

        rule_breaks.link(c, gate or made_gate, message=message["id"], task=H._task_ref((refs or {}).get("task")) or "")
    # Here and not in the upload route, so a held message released later (the replay of this post) keeps its files.
    # A picture, video or PDF the preview worker can read gets its row here too (never in blobs.register, which every
    # stored byte goes through), so its /thumb is made for the chat to draw.
    from .file_metadata import MAX_BYTES, derives

    for item in attachments or ():
        if item.get("file_id"):
            continue  # a page's version, named and checked per reader (thread_api.shared_files): no blob of its own
        c.execute("INSERT OR IGNORE INTO message_assets VALUES(?,?)", (message["id"], item["id"]))
        if derives(item.get("content_type"), item.get("name")) and (item.get("size") or 0) <= MAX_BYTES:
            c.execute("INSERT OR IGNORE INTO blob_media(blob_id) VALUES(?)", (item["id"],))
    _audit(c, actor, "message:" + message["id"], None, {"thread_id": thread["id"], "kind": kind}, via)
    return message


def _task_primary(c, thread, author, found, in_reply_to, refs):
    """The bot a post on a task's own thread (not a sub-thread) goes to: the first bot `plan` gives a turn (an
    @mention, or the author a person's Reply answers). None when it gives none, or the thread is not a task's. A way that defers but reaches its
    bot queued (Defer never and an @mention) loses its quiet in `refs`, so the bot's job is queued."""
    root = root_of(c, thread)
    if thread.get("parent_id") or audience_of(root) != "task":
        return None
    way, defer_for = message_way(refs)
    system = system_line({"sender_id": author, "refs": refs, "kind": "say"}, posting={})
    for r in plan(
        c,
        thread,
        author,
        found=[(a, k) for a, k in found if audience_has(c, thread, a)],
        in_reply_to=in_reply_to,
        way=way,
        defer_for=defer_for,
        system=system,
        root=root,
    ):
        if r["reason"] == "reply" and _cause(author) == "bot":
            continue  # a bot's reply to a bot waits under bot_to_bot in `deliver`, never promoted to a turn here
        if r["actor"].startswith("bot:") and r["mode"] in ("steer", "queue", "defer") and _reachable(c, r["actor"]):
            if r["mode"] == "queue" and way == "defer":
                refs.pop("quiet", None)
                refs["delivery"] = "queue"
            return r["actor"]
    return None


def _duplicate(c, origin, thread):
    """A repeat of a replicated message (same origin and revision), checked once the writer may post here: the
    existing message, when it is in this thread and came from the same signer; else 409 (an origin is never
    reused across threads or installs)."""
    found = c.execute(
        "SELECT message_id FROM message_revisions WHERE origin_id=? AND revision=?",
        (origin["origin_id"], int(origin.get("revision") or 0)),
    ).fetchone()
    if not found:
        return None
    existing = H.message(c, found[0], include_deleted=True)
    stored = ((existing or {}).get("refs") or {}).get("origin") or {}
    signer = str(stored.get("install") or str(origin["origin_id"]).rpartition("@")[2])
    if (
        existing is None
        or existing.get("conversation_id") != thread["id"]
        or signer != str(origin.get("install") or signer)
    ):
        raise Problem("origin_taken", "That origin belongs to another message", 409)
    return {**existing, "duplicate": True}


# Outgoing thread webhooks (backend/thread_webhooks.py): create, every written message (`record`) and a held post each
# call one. Inside the write transaction, so a rolled-back write queues nothing; they only enqueue and never raise.
def _emit_thread_created(c, thread, actor=None):
    """Every way of making a thread ends here, so a webhook or a rule hears one event of one shape: a thread from a legacy
    writer stores no audience (its columns imply it, and its root decides for a sub-thread), and a shared room no owner."""
    from . import thread_webhooks

    starter = actor or thread.get("owner_id") or (thread.get("participants") or [None])[0]
    facts = {**thread, "audience": audience_of(root_of(c, thread)), "owner_id": home_owner(thread)}
    thread_webhooks.thread_created(c, facts, starter)


def _emit_message_created(c, thread, message):
    from . import thread_webhooks

    thread_webhooks.message_created(c, message, thread, message.get("sender_id"))


def _emit_message_held(c, thread, actor, verdict):
    """A held post writes no message, so the event names the hold. A held first message (no thread yet) has no
    readers to tell, so it sends nothing; the hold reaches its reviewer through Needs you."""
    if thread is None or not (verdict or {}).get("hold_id"):
        return
    from . import thread_webhooks

    hold_id = verdict["hold_id"]
    held = {"id": hold_id, "conversation_id": thread["id"], "sender_id": actor, "kind": "say"}
    thread_webhooks.message_held(c, held, thread, hold_id, (verdict.get("rule") or {}).get("id"), actor)


def _write_open(c, actor, text, thread, kind, refs, target, in_reply_to=None):
    """A message addressed to nobody (or to an outside destination): the guards hubdb.say runs that do not need a
    recipient, then the same insert."""
    on_task = H.message_task_id({"refs": refs}, thread)
    H._writer(c, actor, task_id=on_task)
    H.path_mentioned(c, actor, "task note" if on_task else "message", text, on_task)
    return H._write_message(c, actor, target, text, thread, kind, refs, in_reply_to, None)


def _message_view(c, message, warnings=None):
    out = dict(message)
    if warnings:
        out["warnings"] = list(out.get("warnings") or []) + warnings
    return out


# ----------------------------------------------------------------------------- creating threads
def _insert_thread(
    c,
    actor,
    *,
    title,
    audience,
    audience_group_id=None,
    owner_id=None,
    parent=None,
    parent_message_id=None,
    task_id=None,
    kind="chat",
    participants=(),
    thread_id=None,
    entity_id=None,
    connection_id="",
):
    tid = thread_id or _new_id()
    now = _now()
    if parent is not None:
        root = root_of(c, parent)
        audience, audience_group_id, task_id = root.get("audience"), root.get("audience_group_id"), root.get("task_id")
        path = (parent.get("path") or f"/{parent['id']}/") + tid + "/"
        root_id = root["id"]
    else:
        path, root_id = f"/{tid}/", tid
    people = list(dict.fromkeys([actor] + [p for p in participants if p != actor])) if participants else [actor]
    c.execute(
        "INSERT INTO conversations(id,kind,subject,task_id,participants,created_at,last_message_at,closed_at,"
        "scope,owner_id,room_key,audience,audience_group_id,parent_id,parent_message_id,root_id,path,"
        "last_seq,last_unread_seq,archived_at,updated_at,entity_id,connection_id) VALUES(?,?,?,?,?,?,NULL,NULL,?,?,NULL,"
        "?,?,?,?,?,?,0,0,NULL,?,?,?)",
        # The legacy scope as hubdb writes it (scope is NOT NULL). Who reads a thread is its root's audience.
        (
            tid,
            kind,
            str(title or "")[:MAX_TITLE],
            task_id,
            H._dump(people),
            now,
            "task" if task_id else "direct",
            owner_id,
            audience,
            audience_group_id,
            parent["id"] if parent is not None else None,
            parent_message_id,
            root_id,
            path,
            now,
            entity_id,
            connection_id,
        ),
    )
    return thread_row(c, tid)


def create(
    c,
    principal,
    *,
    title="",
    audience="members",
    audience_group_id=None,
    members=(),
    parent_message_id=None,
    task_id=None,
    kind="chat",
    pin_for_members=False,
):
    """A new root thread (or, with `parent_message_id`, that message's sub-thread). The starter is its owner member.
    A thread made with its first message is `post(..., start={...})`: a held first message makes no thread.
    `pin_for_members` pins the new root for its starter and every person added (`_create_from`)."""
    if parent_message_id:
        return view(c, principal, sub_thread(c, principal, parent_message_id))
    row = _create_from(
        c,
        principal,
        _create_plan(
            c,
            principal,
            title=title,
            audience=audience,
            audience_group_id=audience_group_id,
            members=members,
            task_id=task_id,
            kind=kind,
            pin_for_members=pin_for_members,
        ),
    )
    return view(c, principal, thread_row(c, row["id"]))


NAME_REQUIRED = "Group chats need a name."


def name_problem(actor):
    """The 422 for a new thread with no title that needs one. A bot is told how to pass it."""
    detail = NAME_REQUIRED
    if str(actor or "").startswith("bot:"):
        detail += (
            " Pass a title: `title` in tico_thread_create or tico_thread_dm_group, or --title on tico thread create "
            "and tico thread dm-group. Only a DM with one teammate may be unnamed."
        )
    return Problem("name_required", detail, 422)


def require_name(actor, audience, title, others):
    """Only a DM with one teammate may be unnamed: a group DM (`others` is who else is in it) and every members, team or
    company thread need a title. A task's thread takes its task's."""
    if str(title or "").strip() or audience == "task" or (audience == "personal" and others < 2):
        return
    raise name_problem(actor)


def _create_plan(
    c,
    principal,
    *,
    title="",
    audience="members",
    audience_group_id=None,
    members=(),
    task_id=None,
    kind="chat",
    pin_for_members=False,
):
    """Every check a new root thread needs, writing nothing: what `_create_from` then makes."""
    actor, v = _actor_of(principal)
    if audience not in ("company", "team", "members", "task", "personal"):
        raise Problem("audience", "A new thread is company, team, members, task or personal", 422)
    if audience == "team":
        if not audience_group_id or audience_group_id not in _group_ids(c):
            raise Problem("audience", "A team thread names its group", 422)
    if audience == "task":
        if not task_id or (v is not None and not _task_readable(c, v, task_id)):
            raise Problem("not_found", "Task not found", 404)
    H._writer(c, actor, task_id=task_id)
    if audience in ("company", "team") and v is not None and not v.is_person:
        raise Problem("forbidden", "A bot starts members threads; a person makes them public", 403)
    resolved = []
    for m in members or ():
        target = H.resolve_actor(c, m) if not str(m).startswith("group:") else m
        if not target:
            raise Problem("not_found", "Unknown teammate", 404)
        if target != actor:
            _require_write(c, v, target)
            resolved.append(target)
    require_name(actor, audience, title, len(set(resolved)))
    return {
        "title": title,
        "audience": audience,
        "audience_group_id": audience_group_id,
        "members": resolved,
        "task_id": task_id,
        "kind": kind,
        "pin_for_members": bool(pin_for_members),
    }


def _create_from(c, principal, plan):
    actor, _v = _actor_of(principal)
    audience, resolved = plan["audience"], plan["members"]
    owner = actor if audience != "task" else None
    # On a public thread a bot's participation is its grant (`_bot_standing`); a person already reads it.
    bots = [m for m in resolved if _public_member(c, m)] if audience in PUBLIC_AUDIENCES else ()
    row = _insert_thread(
        c,
        actor,
        title=plan["title"],
        audience=audience,
        audience_group_id=plan["audience_group_id"],
        owner_id=owner,
        task_id=plan["task_id"],
        kind=plan["kind"],
        participants=bots,
    )
    now = _now()
    if audience in ("members", "personal"):
        for who, role in [(actor, "owner")] + [(m, "member") for m in resolved]:
            c.execute(
                "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (_new_id(), row["id"], who, role, actor, now, now),
            )
    for who in [actor] + resolved:
        _follow(c, row["id"], who, "starter" if who == actor else "joined", 0)
    if plan.get("pin_for_members"):
        for who in dict.fromkeys([actor] + [m for m in resolved if m.startswith("human:")]):
            c.execute(
                "INSERT INTO thread_pins(id,thread_id,actor,pinned,created_at,updated_at) VALUES(?,?,?,1,?,?) "
                "ON CONFLICT(thread_id,actor) DO UPDATE SET pinned=1, updated_at=excluded.updated_at",
                (_new_id(), row["id"], who, now, now),
            )
    _event(c, actor, "thread.created", row["id"], {"audience": audience, "members": resolved})
    _emit_thread_created(c, row)
    _audit(
        c,
        actor,
        "thread:" + row["id"],
        None,
        {
            "audience": audience,
            "title_length": len(row["subject"] or ""),
            "members": resolved,
            **({"pinned_for_members": True} if plan.get("pin_for_members") else {}),
        },
    )
    return row


def _require_write(c, v, target):
    """Adding a teammate to a thread needs Write on them, or the reply-back rule."""
    if v is None:
        return
    from . import teammate_access

    if str(target).startswith(DELIVERY_PREFIXES):
        return  # an outside destination: not a teammate here
    try:
        levels = teammate_access.levels_for(c, v.who, target, auth=v.auth)
    except (ValueError, KeyError):
        raise Problem("not_found", "Unknown teammate", 404) from None
    if not levels["see"]:
        raise Problem("not_found", "Unknown teammate", 404)
    if not levels["write"] and not teammate_access.may_reply(c, v.who, target):
        raise Problem("forbidden", f"You can see {target} but not add them. Ask whoever manages them for Write.", 403)


def dm(c, principal, members, *, title="", make=True, private=False):
    """A personal thread with exactly these teammates: the open one, or a new one. With a first message it is
    `post(..., start={"dm": members})`: a held first message makes no DM. `make=False` only looks: with no DM yet it
    answers as starting one would, then a 404, so opening a teammate's DM tab leaves nothing behind."""
    actor, v = _actor_of(principal)
    resolved = _dm_members_for(c, actor, members)
    # Write gates starting a DM (`_create_plan`). Opening one you are already in needs nothing more.
    existing = _open_dm(c, actor, resolved, legacy=not private)
    if existing and (v is None or denial(c, v, thread_row(c, existing)) is None):
        return view(c, principal, thread_row(c, existing))
    if not make:
        for target in resolved:
            _require_write(c, v, target)
        raise Problem("no_dm", "No DM yet", 404)
    return create(c, principal, title=title, audience="personal", members=resolved)


def _dm_members_for(c, actor, members):
    resolved = []
    for m in members or ():
        target = H.resolve_actor(c, m)
        if not target:
            raise Problem("not_found", "Unknown teammate", 404)
        if target != actor and target not in resolved:
            resolved.append(target)
    if not resolved:
        raise Problem("members", "Name who the DM is with", 422)
    return resolved


def _open_dm(c, actor, resolved, legacy=True):
    """The open personal thread with exactly `resolved` and the actor, or None. `legacy` False: only a member-private
    one (audience personal, its members exactly these), never an older chat read by its participant list."""
    want = set(resolved) | {actor}
    for r in c.execute(
        "SELECT c.id FROM conversations c JOIN thread_members m ON m.thread_id=c.id "
        "WHERE c.audience='personal' AND c.parent_id IS NULL AND c.closed_at IS NULL "
        "AND c.archived_at IS NULL AND m.actor=? ORDER BY c.last_seq DESC LIMIT 500",
        (actor,),
    ):
        have = {x[0] for x in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (r[0],))}
        if have == want:
            return r[0]
    if not legacy:
        return None
    # A migrated DM or personal chat has no stored audience: its participant list is who it is with.
    for r in c.execute(
        "SELECT c.id, c.participants, c.scope, c.owner_id FROM conversations c "
        "WHERE c.audience IS NULL AND c.kind='chat' AND c.task_id IS NULL AND c.parent_id IS NULL "
        "AND c.closed_at IS NULL AND c.archived_at IS NULL "
        "AND COALESCE(c.scope,'direct') IN ('direct','personal') "
        f"AND EXISTS (SELECT 1 FROM {_PARTICIPANTS.format(r='c')} WHERE value=?) "
        "ORDER BY COALESCE(c.last_message_at,c.created_at) DESC LIMIT 200",
        (actor,),
    ):
        if set(H._json(r[1], []) or []) == want and (r[2] != "personal" or r[3] == actor):
            return r[0]
    return None


def personal_dm(c, thread_id, actor, people):
    """Make a row a legacy writer just opened a DM as `threads.dm` makes one: `personal`, read by its members only, so
    no owner inspection applies to it. The scope stays as `_insert_thread` writes it."""
    now = _now()
    c.execute(
        "UPDATE conversations SET audience='personal', owner_id=?, updated_at=? WHERE id=?", (actor, now, thread_id)
    )
    for who in people:
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (_new_id(), thread_id, who, "owner" if who == actor else "member", actor, now, now),
        )
        _follow(c, thread_id, who, "starter" if who == actor else "joined", 0)


def in_membership(c, thread, actor):
    """Whether `actor` is one of the thread's own people: on its root's participant list or among its members, directly
    or through a group. Unlike `audience_has`, a company thread's readers are not all in it."""
    root = root_of(c, thread)
    if root is None:
        return False
    if actor in (root.get("participants") or []):
        return True
    v = actor_viewer(c, actor)
    names = v.member_names(c) if v is not None else [actor]
    return (
        c.execute(
            "SELECT 1 FROM thread_members WHERE thread_id=? AND actor IN (%s) LIMIT 1" % ",".join("?" * len(names)),
            (root["id"], *names),
        ).fetchone()
        is not None
    )


def _in_it_together(c, thread, actor, other):
    return in_membership(c, thread, actor) and in_membership(c, thread, other)


def _may_see(c, v, target):
    from . import teammate_access

    if str(target).startswith(OUTSIDE_PREFIXES):
        return True  # not a teammate here: the outside destination's own rules apply
    try:
        return teammate_access.levels_for(c, v.who, target, auth=v.auth)["see"]
    except (ValueError, KeyError):
        return False


def search(c, v, query, *, limit=20, before=None):
    """Message search as this viewer: `thread_search` over C1, each hit decided in full and its author named as `Known`
    says. The SQL only narrows; a hit is shown when `message_readable` says so (a private task, a restricted message)."""
    from . import thread_search

    v = viewer(None, v)
    # A person finds what a timeline shows: Tico's notices to a bot have no seq (H.run_notice).
    shown = "" if v.is_bot else " AND m.seq IS NOT NULL"
    found = thread_search.search(
        c,
        query,
        thread_sql=readable_sql(c, v, "cv"),
        message_sql=f"({message_sql(c, v, 'm')}){shown}",
        readable=lambda m: message_readable(c, v, m),
        limit=limit,
        before=before,
    )
    known = v.known(c)
    refs_of = (
        {
            r[0]: r[1]
            for r in c.execute(
                "SELECT id, refs FROM messages WHERE id IN (%s)" % ",".join("?" * len(found["hits"])),
                [h["message_id"] for h in found["hits"]],
            )
        }
        if found["hits"]
        else {}
    )
    named = shown_names(c, v, [h["thread_id"] for h in found["hits"] if not h["title"]])
    hits = []
    for hit in found["hits"]:  # the sender's `source` needs the message's refs (a Tico line's kind)
        shown = known.message(
            {
                "sender_id": hit["sender_id"],
                "conversation_id": hit["thread_id"],
                "refs": H._json(refs_of.get(hit["message_id"]), {}) or {},
            }
        )
        hits.append({**hit, "sender_id": shown["sender_id"], "source": shown["source"]})
    # A hit in a thread with no title is named as the thread is (`shown_names`).
    hits = [{**h, "title": h["title"] or named.get(h["thread_id"], "")} for h in hits]
    return {**found, "hits": hits}


def home(c, owner_id, *, create=True):
    """The open Home of a bot, person or group, made on first use."""
    owner = str(owner_id or "")
    if not owner.startswith(("bot:", "human:", "group:")):
        raise Problem("not_found", "Unknown teammate", 404)
    if owner.startswith("bot:"):
        owner = H.resolve_actor(c, owner) or owner  # a bot named by its slug: the Home is stored under its id
    row = c.execute(
        "SELECT id FROM conversations WHERE audience='home' AND owner_id=? AND closed_at IS NULL "
        "AND archived_at IS NULL LIMIT 1",
        (owner,),
    ).fetchone()
    if row is None and owner.startswith("bot:"):
        # A bot's shared room is its Home (the migration keeps one open per bot).
        row = c.execute(
            f"SELECT id FROM conversations c WHERE c.scope='shared' AND c.closed_at IS NULL AND "
            f"c.archived_at IS NULL AND COALESCE(c.room_key,'')<>'' AND {_ROOM_BOT.format(r='c')}=? "
            "ORDER BY COALESCE(c.last_message_at,c.created_at) DESC LIMIT 1",
            (owner[4:],),
        ).fetchone()
    if row:
        return thread_row(c, row[0])
    if not create:
        return None
    kind, ident = owner.split(":", 1)
    if kind == "bot" and not H.bot(c, ident):
        raise Problem("not_found", "Unknown teammate", 404)
    if kind == "human" and not H.human(c, ident):
        raise Problem("not_found", "Unknown teammate", 404)
    if kind == "group" and ident not in _group_ids(c):
        raise Problem("not_found", "Unknown teammate", 404)
    name = ident
    if kind == "bot":
        b = H.bot(c, ident) or {}
        name = b.get("display_name") or b.get("name") or ident
    elif kind == "human":
        name = (H.human(c, ident) or {}).get("name") or ident
    row = _insert_thread(
        c,
        H.TICO_ACTOR,
        title=name,
        audience="home",
        owner_id=owner,
        kind="chat",
        participants=[owner] if kind != "group" else (),
    )
    _event(c, H.TICO_ACTOR, "thread.created", row["id"], {"audience": "home", "home": owner})
    _emit_thread_created(c, row)
    return row


SUB_THREAD_TITLE = 60
_MARKDOWN = re.compile(r"(!?\[([^\]]*)\]\([^)]*\))|[*_`~>#]+")
_MENTION = re.compile(r"(?<![\w@])@[\w.\-]+")


def sub_thread_title(body):
    """A sub-thread's stored title: its parent message's first line, without markdown or @mentions, clipped to about
    60 characters at a word, with "…" when clipped. Never stored: a sub-thread's title is derived on read (`_shown_title`)
    for a viewer who reads the parent, so the parent's current first line shows, and no copy outlives a narrowed parent."""
    line = next((part for part in str(body or "").splitlines() if part.strip()), "")
    line = _MARKDOWN.sub(lambda m: m.group(2) if m.group(1) else "", line)
    line = " ".join(_MENTION.sub("", line).split())
    if len(line) <= SUB_THREAD_TITLE:
        return line
    head = line[: SUB_THREAD_TITLE + 1]
    cut = head.rsplit(" ", 1)[0] if " " in head else line[:SUB_THREAD_TITLE]
    return cut.rstrip(" ,.;:-") + "…"


def _derived_title(c, message_id, title):
    """Whether `title` is a sub-thread title its parent message gives: that message's first line, now or in an earlier
    revision of it (a sub-thread keeps the title it was made with after an edit)."""
    lines = {
        sub_thread_title(body)
        for (body,) in c.execute(
            "SELECT substr(body, 1, 2000) FROM messages WHERE id=? UNION ALL SELECT substr(body, 1, 2000) FROM "
            "message_revisions WHERE message_id=? AND body IS NOT NULL",
            (message_id, message_id),
        )
    }
    return title in lines


def _shown_title(c, v, row):
    """A thread's title as the viewer may read it. A title that is its parent message's first line (stored by an
    earlier build, or derived here for a sub-thread with none) shows only to a viewer who reads that parent message; any
    other stored title shows as stored."""
    title = row.get("subject") or ""
    parent_id = row.get("parent_message_id")
    if not parent_id and row.get("kind") == "task" and row.get("task_id"):
        # A task's own room is named by its task as it is now: one made with no title, or before a rename, would
        # otherwise read as its people or "Thread" (the chat's box said "Message Thread").
        task = H.task_untagged(c, row["task_id"])
        return str((task or {}).get("title") or "") or title
    if not parent_id or (title and not _derived_title(c, parent_id, title)):
        return title
    parent = H.message(c, parent_id, include_deleted=True)
    if v is None or not parent or not message_readable(c, v, parent):
        return ""
    return title or sub_thread_title(parent.get("body"))


def sub_thread(c, principal, parent_message_id):
    """The message's sub-thread, made if it has none. Two starts at once make one: the loser reads the winner's row
    (the parent_message_id index is unique)."""
    actor, v = _actor_of(principal)
    parent_message = H.message(c, parent_message_id)
    if not parent_message or _carrier_message(parent_message):
        raise Problem("not_found", "Message not found", 404)
    parent = thread_row(c, parent_message["conversation_id"])
    if v is not None and (not message_readable(c, v, parent_message) or not can_post(c, v, parent)):
        raise Problem("not_found", "Message not found", 404)
    found = c.execute("SELECT id FROM conversations WHERE parent_message_id=?", (parent_message_id,)).fetchone()
    if found:
        return thread_row(c, found[0])
    H._message_writer(c, actor, parent_message, parent)
    import sqlite3

    try:
        c.execute("SAVEPOINT threads_sub_thread")
        # The title is stored empty: the parent's first line is derived on read (`_shown_title`), for a viewer who reads
        # that parent only, so no stored copy reaches SQL, search, events, webhooks or digests.
        row = _insert_thread(
            c,
            actor,
            title="",
            audience=None,
            parent=parent,
            parent_message_id=parent_message_id,
            kind=parent.get("kind") or "chat",
            owner_id=None,
        )
        for outside in _outside(c, root_of(c, parent)["id"]):  # an outside destination follows its root's replies
            add_outside_delivery(c, row["id"], outside, added_by=actor)
        c.execute("RELEASE threads_sub_thread")
    except sqlite3.IntegrityError:
        c.execute("ROLLBACK TO threads_sub_thread")
        c.execute("RELEASE threads_sub_thread")
        found = c.execute("SELECT id FROM conversations WHERE parent_message_id=?", (parent_message_id,)).fetchone()
        return thread_row(c, found[0])
    _event(c, actor, "thread.sub_thread", row["id"], {"parent": parent["id"], "message": parent_message_id})
    _emit_thread_created(c, row)
    return row


def reply_destination(c, principal, thread, parent_message_id):
    """Where a run's reply goes: the sub-thread of `parent_message_id` when that message is in the same thread tree
    as the run's thread (made if it has none), else the run's thread. A parent from another tree never moves a reply
    there: a run answers only inside the tree its attempt was granted."""
    thread = thread_row(c, thread)
    if not parent_message_id or thread is None:
        return thread["id"] if thread else None
    if thread.get("parent_message_id") == parent_message_id:
        return thread["id"]
    parent = H.message(c, parent_message_id)
    home = thread_row(c, parent["conversation_id"]) if parent else None
    if home is None or (home.get("root_id") or home["id"]) != (thread.get("root_id") or thread["id"]):
        return thread["id"]
    return sub_thread(c, principal if isinstance(principal, str) else _actor_of(principal)[0], parent_message_id)["id"]


# ----------------------------------------------------------------------------- reactions (spec section 3.4)
MAX_EMOJI = 32
MAX_REACTIONS_PER_MESSAGE = 50  # distinct emoji a message carries; the rest are refused


def _reactable(c, principal, message_id):
    """The message, when the principal reads it (C1 plus the per-message check); else 404."""
    actor, v = _actor_of(principal)
    message = H.message(c, message_id)
    if not message or _carrier_message(message) or (v is not None and not message_readable(c, v, message)):
        raise Problem("not_found", "Message not found", 404)
    return actor, message


def _carrier_message(message):
    refs = message.get("refs") if isinstance(message.get("refs"), dict) else H._json(message.get("refs"), {})
    return bool((refs or {}).get("carries"))


def react(c, principal, message_id, emoji):
    """Add the principal's reaction. Idempotent: the same emoji twice is one reaction. Returns the message's
    reactions."""
    actor, message = _reactable(c, principal, message_id)
    H._message_writer(c, actor, message, thread_row(c, message["conversation_id"]))
    emoji = str(emoji or "").strip()
    if not emoji or len(emoji) > MAX_EMOJI or any(ch.isspace() for ch in emoji):
        raise Problem("emoji", "A reaction is one emoji or a short :name:", 422)
    distinct = c.execute(
        "SELECT COUNT(DISTINCT emoji) FROM message_reactions WHERE message_id=? AND emoji<>?", (message["id"], emoji)
    ).fetchone()[0]
    if distinct >= MAX_REACTIONS_PER_MESSAGE:
        raise Problem("too_many", "This message has as many different reactions as it can hold", 422)
    added = c.execute(
        "INSERT OR IGNORE INTO message_reactions(id,message_id,actor,emoji,created_at) VALUES(?,?,?,?,?)",
        (_new_id(), message["id"], actor, emoji, _now()),
    ).rowcount
    if added:
        _event(c, actor, "message.reacted", message["id"], {"emoji": emoji, "thread": message["conversation_id"]})
        _audit(c, actor, "message:" + message["id"], None, {"reaction": emoji})
    return reactions(c, [message["id"]]).get(message["id"], [])


def unreact(c, principal, message_id, emoji):
    """Remove the principal's own reaction (a no-op when there is none). Returns the message's reactions."""
    actor, message = _reactable(c, principal, message_id)
    H._message_writer(c, actor, message, thread_row(c, message["conversation_id"]))
    emoji = str(emoji or "").strip()
    gone = c.execute(
        "DELETE FROM message_reactions WHERE message_id=? AND actor=? AND emoji=?", (message["id"], actor, emoji)
    ).rowcount
    if gone:
        _event(c, actor, "message.unreacted", message["id"], {"emoji": emoji, "thread": message["conversation_id"]})
        _audit(c, actor, "message:" + message["id"], {"reaction": emoji}, None)
    return reactions(c, [message["id"]]).get(message["id"], [])


def reactions(c, message_ids):
    """{message id: [{emoji, count, actors}]} for messages the caller already checked, oldest emoji first. `actors`
    keeps the first 20 per emoji."""
    ids = [i for i in dict.fromkeys(message_ids) if i]
    out = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        for row in c.execute(
            "SELECT message_id,emoji,actor FROM message_reactions WHERE message_id IN (%s) "
            "ORDER BY created_at, rowid" % ",".join("?" * len(part)),
            part,
        ):
            bucket = out.setdefault(row[0], {})
            entry = bucket.setdefault(row[1], {"emoji": row[1], "count": 0, "actors": []})
            entry["count"] += 1
            if len(entry["actors"]) < 20:
                entry["actors"].append(row[2])
    return {mid: list(found.values()) for mid, found in out.items()}


# ----------------------------------------------------------------------------- membership and attention
def _require_thread(c, principal, thread_id):
    actor, v = _actor_of(principal)
    row = require(c, v, thread_id) if v is not None else thread_row(c, thread_id)
    if row is None:
        raise Problem("not_found", "Thread not found", 404)
    H._writer(c, actor, task_id=row.get("task_id"))
    return actor, v, row


def _root_for_membership(c, principal, thread_id):
    actor, v, row = _require_thread(c, principal, thread_id)
    root = root_of(c, row)
    if audience_of(root) not in ("members", "personal", "participants") + PUBLIC_AUDIENCES:
        raise Problem("audience", "Only a members or public thread or a DM has members", 422)
    return actor, v, root


def _public_member(c, target):
    return str(target).startswith("bot:")


def _with_participants(c, root, added):
    people = list(root.get("participants") or [])
    fresh = [a for a in added if a not in people]
    if fresh:
        c.execute("UPDATE conversations SET participants=? WHERE id=?", (H._dump(people + fresh), root["id"]))


def refuse_while_private_call(c, root):
    """A call in a person's own Assistant chat is theirs alone (rooms.call_person): nobody is added to the chat, nor
    the chat linked anywhere outside, while one is on or booked there, so who reads it never widens mid-call."""
    from . import rooms

    if not rooms.assistant_room_owner(root):
        return
    if c.execute(
        "SELECT 1 FROM calls WHERE state IN ('live','scheduled') "
        "AND thread_id IN (SELECT id FROM conversations WHERE id=? OR root_id=?) "
        "LIMIT 1",
        (root["id"], root["id"]),
    ).fetchone():
        raise Problem("call_private", "A call is on or booked in this Assistant chat: add people once it ends", 409)


def add_member(c, principal, thread_id, actor, *, role="member"):
    me, v, root = _root_for_membership(c, principal, thread_id)
    refuse_while_private_call(c, root)
    if str(actor).startswith("ext:"):
        raise Problem("not_found", "Unknown teammate", 404)
    target = actor if str(actor).startswith(("group:",) + DELIVERY_PREFIXES) else H.resolve_actor(c, actor)
    if not target:
        raise Problem("not_found", "Unknown teammate", 404)
    if role not in ("owner", "member"):
        raise Problem("role", "A member is owner or member", 422)
    public = audience_of(root) in PUBLIC_AUDIENCES
    if public and (role != "member" or not _public_member(c, target)):
        raise Problem("audience", "A public thread adds only bots: everyone else already reads it", 422)
    if role == "owner" and str(target).startswith(OUTSIDE_PREFIXES):
        raise Problem("role", "An outside member is never an owner", 422)
    if role == "owner" and v is not None and not can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's owner adds an owner", 403)
    if v is not None and not can_post(c, v, root):
        raise Problem("forbidden", "You can read this thread but not add to it", 403)
    _require_write(c, v, target)
    joining = _newly_reading(c, root, target)
    now = _now()
    if not public:  # a public thread's bots are its participants: thread_members grants nothing there
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET role=excluded.role, "
            "updated_at=excluded.updated_at",
            (_new_id(), root["id"], target, role, me, now, now),
        )
    if public or audience_of(root) == "participants":
        _with_participants(c, root, [target])
    for actor_ in joining:
        _joined(c, root["id"], actor_)
    c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, root["id"]))
    _event(c, me, "thread.member_added", root["id"], {"actor": target, "role": role})
    _audit(c, me, "thread:" + root["id"], None, {"member": target, "role": role})
    return {"thread_id": root["id"], "actor": target, "role": role}


def _newly_reading(c, root, target):
    """The people and bots this member brings to the thread, a group's by its people and bots: only those who could not
    read it before. Someone who already reads it keeps what they have not read yet."""
    if str(target).startswith("group:"):
        from . import teammate_access

        actors = sorted(teammate_access.group_member_actors(c, target[6:]))
    else:
        actors = [target]
    return [a for a in actors if str(a).startswith(("human:", "bot:")) and not audience_has(c, root, a)]


def _joined(c, root_id, actor):
    """A join reads up to now across the whole tree: the root (followed, unless it is a task's thread: joining a task
    follows nobody) and each sub-thread (a read mark, not a follow), so nothing written before it counts as unread. One
    statement, however many sub-threads there are. The root's row takes `_new_id()`, so a seeded demo builds the same."""
    now = _now()
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
        "updated_at) SELECT CASE WHEN id=? THEN ? ELSE lower(hex(randomblob(16))) END, id, ?, "
        "CASE WHEN id=? AND task_id IS NULL AND COALESCE(audience,'')<>'task' THEN 1 ELSE 0 END, ?, 'joined', "
        "last_seq, ?, ? FROM conversations WHERE root_id=? ON CONFLICT(thread_id,actor) DO UPDATE SET "
        "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), following=MAX(following,excluded.following), "
        "updated_at=excluded.updated_at",
        # A bot follows a chat at `mentions` (D14): it is reached by what addresses it.
        (
            root_id,
            _new_id(),
            actor,
            root_id,
            "mentions" if str(actor).startswith("bot:") else "live",
            now,
            now,
            root_id,
        ),
    )


def remove_member(c, principal, thread_id, actor):
    me, v, root = _root_for_membership(c, principal, thread_id)
    if v is not None and actor != me and not can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's owner removes a member", 403)
    if audience_of(root) in PUBLIC_AUDIENCES and not _public_member(c, actor):
        raise Problem("audience", "A public thread removes only bots: everyone else reads it anyway", 422)
    gone = c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor=?", (root["id"], actor)).rowcount
    # Whatever the audience: a participant's grant reads as membership does, so leaving takes both.
    people = list(root.get("participants") or [])
    if actor in people:
        gone = 1
        c.execute(
            "UPDATE conversations SET participants=? WHERE id=?",
            (H._dump([p for p in people if p != actor]), root["id"]),
        )
    # Losing access: the follower rows of the subtree go, and undelivered deliveries become moot.
    c.execute(
        "DELETE FROM thread_followers WHERE actor=? AND thread_id IN (SELECT id FROM conversations WHERE root_id=?)",
        (actor, root["id"]),
    )
    c.execute(
        "UPDATE message_deliveries SET state='moot', updated_at=? WHERE recipient=? AND root_id=? "
        "AND state IN ('pending','capped')",
        (_now(), actor, root["id"]),
    )
    c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (_now(), root["id"]))
    _event(c, me, "thread.member_removed", root["id"], {"actor": actor})
    _audit(c, me, "thread:" + root["id"], {"member": actor}, None)
    return {"thread_id": root["id"], "actor": actor, "removed": bool(gone)}


def members(c, v, thread_id, *, cursor=None, limit=100):
    v = viewer(None, v)
    row = require(c, v, thread_id)
    root = root_of(c, row)
    limit = max(1, min(int(limit or 100), MAX_PAGE))
    rows = [
        dict(r)
        for r in c.execute(
            "SELECT actor, role, added_by, created_at FROM thread_members WHERE thread_id=? "
            "AND actor>? ORDER BY actor LIMIT ?",
            (root["id"], cursor or "", limit + 1),
        )
    ]
    participant = lambda a: {"actor": a, "role": "member", "added_by": None, "created_at": root.get("created_at")}
    if audience_of(root) in PUBLIC_AUDIENCES:
        have = {r["actor"] for r in rows}
        rows += [
            participant(a)
            for a in root.get("participants") or []
            if _public_member(c, a) and a > (cursor or "") and a not in have
        ]
        rows = sorted(rows, key=lambda r: r["actor"])[: limit + 1]
    page = rows[:limit]
    if audience_of(root) == "participants" and not page and not cursor:
        page = [participant(a) for a in root.get("participants") or []][:limit]
    # The cursor keeps to the stored rows, so what this viewer may not be told does not move it.
    next_cursor = page[-1]["actor"] if len(rows) > limit else None
    return {"members": v.known(c).members(page, root["id"]), "next_cursor": next_cursor}


def follow(c, v, thread_id, *, notify="live"):
    v = viewer(None, v)
    _, _, row = _require_thread(c, v, thread_id)
    if notify not in NOTIFY:
        raise Problem("notify", "notify is live, mentions, digest or muted", 422)
    now = _now()
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
        "updated_at) VALUES(?,?,?,1,?,'manual',?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET following=1, "
        "notify=excluded.notify, reason='manual', updated_at=excluded.updated_at",
        (_new_id(), row["id"], v.actor, notify, row.get("last_seq") or 0, now, now),
    )
    _event(c, v.actor, "thread.followed", row["id"], {"notify": notify})
    _audit(c, v.actor, "thread:" + row["id"], None, {"following": True, "notify": notify})
    return {"thread_id": row["id"], "following": True, "notify": notify}


def unfollow(c, v, thread_id):
    v = viewer(None, v)
    _, _, row = _require_thread(c, v, thread_id)
    c.execute(
        "UPDATE thread_followers SET following=0, updated_at=? WHERE thread_id=? AND actor=?",
        (_now(), row["id"], v.actor),
    )
    _event(c, v.actor, "thread.unfollowed", row["id"], {})
    _audit(c, v.actor, "thread:" + row["id"], {"following": True}, {"following": False})
    return {"thread_id": row["id"], "following": False}


def set_audience(c, principal, thread_id, audience, *, audience_group_id=None):
    """A root's audience, by its starter or an admin; its sub-threads follow."""
    actor, v, row = _require_thread(c, principal, thread_id)
    root = root_of(c, row)
    if root["id"] != row["id"]:
        raise Problem("audience", "A sub-thread has its root's audience", 422)
    if v is not None and not can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's starter or an admin changes who reads it", 403)
    current = audience_of(root)
    if current not in ("members", "team", "company") or audience not in ("members", "team", "company"):
        raise Problem("audience", "Only a members, team or company thread changes audience", 422)
    if audience == "team" and (not audience_group_id or audience_group_id not in _group_ids(c)):
        raise Problem("audience", "A team thread names its group", 422)
    group = audience_group_id if audience == "team" else None
    c.execute(
        "UPDATE conversations SET audience=?, audience_group_id=?, updated_at=? WHERE root_id=?",
        (audience, group, _now(), root["id"]),
    )
    if audience == "members":
        now = _now()
        owner = root.get("owner_id") or actor
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,'owner',?,?,?)",
            (_new_id(), root["id"], owner, actor, now, now),
        )
        # The bots a public thread had keep their grant, as members now.
        for bot in [a for a in root.get("participants") or [] if _public_member(c, a)]:
            c.execute(
                "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
                "VALUES(?,?,?,'member',?,?,?)",
                (_new_id(), root["id"], bot, actor, now, now),
            )
    else:
        # A member bot keeps its grant on the public thread: an external agent has no standing read there.
        _with_participants(
            c,
            root,
            [
                r[0]
                for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))
                if _public_member(c, r[0])
            ],
        )
    _event(c, actor, "thread.audience", root["id"], {"from": current, "to": audience, "group": group})
    _audit(
        c,
        actor,
        "thread:" + root["id"],
        {"audience": current, "audience_group_id": root.get("audience_group_id")},
        {"audience": audience, "audience_group_id": group},
    )
    return view(c, principal, thread_row(c, root["id"]))


def set_retention(c, principal, thread_id, days):
    """How many days a root keeps its messages and its sub-threads', None to keep them for good. The purge is
    backend/thread_retention.py. A task's or a meeting's messages are kept by their own record."""
    actor, v, row = _require_thread(c, principal, thread_id)
    root = root_of(c, row)
    if root["id"] != row["id"]:
        raise Problem("retention", "A sub-thread keeps its messages as its root does", 422)
    if v is not None and not can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's owner changes how long it keeps messages", 403)
    if audience_of(root) in ("task", "meeting"):
        raise Problem("retention", "A task's or a meeting's messages are kept with it", 422)
    if days is not None and not (
        isinstance(days, int) and not isinstance(days, bool) and 1 <= days <= RETENTION_MAX_DAYS
    ):
        raise Problem("retention", f"Keep messages for 1 to {RETENTION_MAX_DAYS} days, or for good", 422)
    before = c.execute("SELECT retention_days FROM conversations WHERE id=?", (root["id"],)).fetchone()[0]
    c.execute("UPDATE conversations SET retention_days=?, updated_at=? WHERE id=?", (days, _now(), root["id"]))
    _event(c, actor, "thread.retention", root["id"], {"days": days})
    _audit(c, actor, "thread:" + root["id"], {"retention_days": before}, {"retention_days": days})
    return view(c, principal, thread_row(c, root["id"]))


def update(c, principal, thread_id, *, title=None, archived=None):
    actor, v, row = _require_thread(c, principal, thread_id)
    if v is not None and not can_manage(c, v, row):
        raise Problem("forbidden", "Only the thread's owner changes it", 403)
    before = {"title_length": len(row.get("subject") or ""), "archived_at": row.get("archived_at")}
    now = _now()
    if title is not None:
        c.execute(
            "UPDATE conversations SET subject=?, updated_at=? WHERE id=?", (str(title)[:MAX_TITLE], now, row["id"])
        )
    if archived is not None:
        c.execute(
            "UPDATE conversations SET archived_at=?, updated_at=? WHERE id=?",
            (now if archived else None, now, row["id"]),
        )
    after = thread_row(c, row["id"])
    _event(c, actor, "thread.updated", row["id"], {"renamed": title is not None, "archived": archived})
    _audit(
        c,
        actor,
        "thread:" + row["id"],
        before,
        {"title_length": len(after.get("subject") or ""), "archived_at": after.get("archived_at")},
    )
    return view(c, principal, after)


def delete_problem(c, actor, row):
    """Why this thread cannot be deleted, or None. A reply is never deleted on its own; every message in the thread (its
    whole tree) must already be deleted; and nobody but `actor` may be in it, as a member or a follower."""
    if row.get("parent_id"):
        return "Delete the whole thread, not one of its replies"
    if audience_of(root_of(c, row)) == "home":
        return "A Home can't be deleted"
    live = c.execute(
        "SELECT 1 FROM messages m JOIN conversations s ON s.id=m.conversation_id "
        "WHERE (s.id=? OR s.root_id=?) AND m.deleted_at IS NULL LIMIT 1",
        (row["id"], row["id"]),
    ).fetchone()
    if live:
        return "A thread can be deleted only after every message in it is deleted"
    others = c.execute(
        "SELECT 1 FROM (SELECT actor FROM thread_members WHERE thread_id=? UNION "
        "SELECT actor FROM thread_followers WHERE thread_id=? AND following=1) WHERE actor<>? LIMIT 1",
        (row["id"], row["id"], actor),
    ).fetchone()
    if others:
        return "A thread can be deleted only when no one else is in it"
    return None


def delete(c, principal, thread_id):
    """Delete a thread the viewer manages, when delete_problem allows it. It leaves every list at once and reads as not
    found; its title is cleared, and what its messages still hold goes with it (`_clear_tree_words`). Refused with a plain
    reason (409) otherwise, and nothing is removed."""
    actor, v, row = _require_thread(c, principal, thread_id)
    if v is None or not can_manage(c, v, row):
        raise Problem("forbidden", "Only the thread's owner deletes it", 403)
    problem = delete_problem(c, actor, row)
    if problem:
        raise Problem("not_deletable", problem, 409)
    now = _now()
    c.execute(
        "UPDATE conversations SET deleted_at=?, archived_at=COALESCE(archived_at,?), subject='', updated_at=? "
        "WHERE id=? OR root_id=?",
        (now, now, now, row["id"], row["id"]),
    )
    _clear_tree_words(c, row, actor)
    _event(c, actor, "thread.deleted", row["id"], {})
    _audit(c, actor, "thread:" + row["id"], {"deleted": False}, {"deleted": True})
    return {"deleted": row["id"]}


def _clear_tree_words(c, row, actor):
    """A deleted thread keeps no words, attachment references or files. For every message in its tree (the root and its
    sub-threads), every revision body of that message and of its origin's copies (each row that shares the origin, in any
    thread) is blanked, as the contract's "every copy of the words follows" and "its origin's copies" say. Its attachment
    references go and only its origin stays, and its files go by the file delete path (file_library.release_message_files).
    The tombstones and sequence numbers stay, as retention keeps them."""
    from . import file_library  # lazy: the file library reads thread rows too

    ids = [
        r[0]
        for r in c.execute(
            "SELECT m.id FROM messages m JOIN conversations s ON s.id=m.conversation_id WHERE s.id=? OR s.root_id=?",
            (row["id"], row["id"]),
        )
    ]
    for message_id in ids:
        message = H.message(c, message_id, include_deleted=True) or {}
        origin = (message.get("refs") or {}).get("origin")
        c.execute(
            "UPDATE message_revisions SET body=NULL WHERE (message_id=? OR origin_id=?) AND body IS NOT NULL",
            (message_id, message.get("origin_id") or message_id),
        )
        c.execute("UPDATE messages SET refs=? WHERE id=?", (H._dump({"origin": origin} if origin else {}), message_id))
        file_library.release_message_files(c, actor, message_id)
    return len(ids)


# ----------------------------------------------------------------------------- C4: read state
def mark_read(c, v, thread_id, seq):
    """Advance the viewer's read mark in this thread (max wins: another device may be ahead)."""
    v = viewer(None, v)
    _, _, row = _require_thread(c, v, thread_id)
    seq = min(max(int(seq or 0), 0), int(row.get("last_seq") or 0))
    return {"thread_id": row["id"], "last_read_seq": _read_to(c, row, v.actor, seq)}


def _read_to(c, row, actor, seq):
    """Move `actor`'s read mark in a thread up to `seq` (never back), and read the deliveries up to it. Returns the mark."""
    now = _now()
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
        "updated_at) VALUES(?,?,?,0,'live','read',?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET "
        "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), updated_at=excluded.updated_at "
        "WHERE excluded.last_read_seq>last_read_seq",
        (_new_id(), row["id"], actor, seq, now, now),
    )
    c.execute(
        "UPDATE message_deliveries SET state='read', read_at=?, updated_at=? WHERE recipient=? AND thread_id=? "
        "AND state IN ('pending','delivered') AND message_id IN (SELECT id FROM messages WHERE conversation_id=? "
        "AND seq<=?) AND recipient NOT LIKE 'bot:%'",
        (now, now, actor, row["id"], row["id"], seq),
    )
    got = c.execute(
        "SELECT last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?", (row["id"], actor)
    ).fetchone()
    return got[0] if got else seq


def task_opened(c, conversation, actor, requester, notice):
    """A task's own thread, as hubdb.task_create makes it (a thread of its own, not a chat it was filed from). Its maker
    reads the thread up to now, so the notice their own action wrote is not unread for them. The requester gets no
    delivery for the "New task from" notice: it is task news (hubdb.task_news), shown on the task only."""
    row = thread_row(c, conversation["id"])
    if row is None:
        return
    if H.is_human(actor):
        _read_to(c, row, actor, int(row.get("last_seq") or 0))
    message = H.message(c, notice["id"]) if notice and notice.get("id") else None
    if message and H.is_human(requester) and requester != actor:
        _insert_delivery(c, message, requester, row, root_of(c, row), "none", "member")


def mark_all_read(c, v, thread_id, ago_ms=None):
    """Read up to now in the thread and every sub-thread under it; with `ago_ms`, only what was written by then."""
    v = viewer(None, v)
    row = require(c, v, thread_id)
    path = row.get("path") or f"/{row['id']}/"
    by = None
    if ago_ms:
        by = (datetime.now(timezone.utc) - timedelta(milliseconds=ago_ms)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    n = 0
    for sub in c.execute(
        "SELECT id, last_seq FROM conversations WHERE path LIKE ? ESCAPE '\\'",
        (path.replace("%", "\\%").replace("_", "\\_") + "%",),
    ).fetchall():
        seq = sub["last_seq"]
        if by:
            seq = c.execute(
                "SELECT COALESCE(MAX(seq),0) FROM messages WHERE conversation_id=? AND created_at<=?", (sub["id"], by)
            ).fetchone()[0]
        mark_read(c, v, sub["id"], seq)
        n += 1
    return {"threads": n}


def unread_message_sql(m="m", *, me="?", delivery=None):
    """What makes a message unread for a reader once it is past their mark (contract §5), as SQL over a messages row:
    written by a person or delivered to the reader, not their own, and not history written back. Takes the reader's actor twice. Every surface
    that counts unread (the thread, the sidebar, DMs, email digests) reads this one rule. `delivery`, when given, is the
    already joined unique delivery for this message and reader; `me` can name a shared SQL parameter."""
    delivered = (
        H.delivery_counts_sql(m, delivery + '.recipient', delivery + '.reason')
        if delivery
        else f"EXISTS (SELECT 1 FROM message_deliveries unread_d WHERE unread_d.message_id={m}.id "
        f"AND unread_d.recipient={me} AND {H.delivery_counts_sql(m, 'unread_d.recipient', 'unread_d.reason')})"
    )
    return (
        f"{m}.deleted_at IS NULL AND {m}.sender_id<>{me} AND NOT {_backfill_sql(m)} "
        f"AND ({m}.sender_id LIKE 'human:%' OR {delivered})"
    )


def unread(c, v, thread_id, *, follower=None):
    """{unread, activity}: messages after the viewer's mark written by a person or delivered to the viewer (not their
    own) count; other bot posts only make it active."""
    v = viewer(None, v)
    row = thread_row(c, thread_id)
    if row is None:
        return {"unread": 0, "activity": False}
    f = (
        follower
        if follower is not None
        else c.execute(
            "SELECT last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?", (row["id"], v.actor)
        ).fetchone()
    )
    # No follower row: the viewer has read nothing here, so the mark is 0 and the contract's rule counts every human or
    # addressed message (a deliveries-only count missed the humans in a sub-thread the viewer never followed).
    # What the migration carried over is never unread (no read marks came with it), nor is imported history.
    mark = max(0 if f is None else (f[0] if not isinstance(f, int) else f), _backfill_floor(c, v))
    if int(row.get("last_seq") or 0) <= mark:
        return {"unread": 0, "activity": False}
    n = c.execute(
        f"SELECT COUNT(*) FROM messages m WHERE m.conversation_id=? AND m.seq>? AND {unread_message_sql()}",
        (row["id"], mark, v.actor, v.actor),
    ).fetchone()[0]
    return {"unread": n, "activity": True}


# How many of a DM's other people a thread view names; a title shows three and counts the rest.
DM_WITH_SHOWN = 4
# The threads of a root that are not archived or closed, with the viewer's mark in each (`_subtree_mark`): what its row
# in a list sums up.
_SUBTREE = "conversations s LEFT JOIN thread_followers f ON f.thread_id=s.id AND f.actor={me} "
_SUBTREE_OPEN = "s.archived_at IS NULL AND s.closed_at IS NULL"


FINISHED_TASKS = "'done','closed'"


def _finish_sql(t="t"):
    """SQL: when the task `t` last finished: its latest move into a Done or Closed stage, else its timestamps."""
    return (
        f"COALESCE((SELECT MAX(h.created_at) FROM history_events h WHERE h.subject_type='task' "
        f"AND h.subject_id={t}.id AND h.kind='move' "
        f"AND h.new IN (SELECT id FROM stages WHERE kind IN ('done','closed'))),"
        f"{t}.closed_at,{t}.done_at,{t}.updated_at)"
    )


def revived_roots(c, v, roots=None, *, per_row=False):
    """The root ids (of `roots`, else every finished-task thread) that a post the viewer reads brings back. A plain post
    (not restricted, no legacy audience) is counted in SQL by task_open_sql. A restricted or legacy post is read as any
    other message is (message_readable: its thread, task privacy, meetings, legacy readers), so a reader who may not
    read it is not shown that the thread has moved again. The posts are read whole and their checks primed together
    (`prime_checks`), and the answer for every root is kept for the snapshot: the rail and its Catch up walk both ask."""
    v = viewer(None, v)
    if roots is None:
        from . import task_privacy

        # Everything readable_sql and the per-message checks read from the viewer, so a snapshot that ever serves two
        # viewers never hands one the other's answer.
        key = ("revived_roots", repr(task_privacy.actor(v.who)), v.role, v.runner_turn)
        return read_cache.value(c, key, lambda: _revived_roots(c, v, None), shared=True)
    return _revived_roots(c, v, roots, per_row=per_row)


REVIVED_CHUNK = 400  # roots per revival query when a caller names them (revived_within)


def revived_within(c, v, within, args=None, *, source="conversations r"):
    """revived_roots for only the finished-task roots that match `within` (SQL over a conversations row `r`, with
    `args`): the roots a caller's own query could return, so a page that lists no task threads (the rail's lists,
    Browse) checks none, and Catch up checks only the ones its reader is in, not every finished task in the company.
    Each root's answer is kept for the snapshot, so the rail's lists and its Catch up walk check a root once. `source`
    is the FROM naming `r` (an INDEXED BY whose WHERE terms `within` holds)."""
    return revival_scope(c, v, within, args, source=source)[1]


def revival_scope(c, v, within, args=None, *, source="conversations r"):
    """(the finished-task roots that match `within`, those of them a post brings back): revived_within, with the roots
    it checked, so a caller can test every other finished-task root out without reading its posts."""
    v = viewer(None, v)
    roots = [
        row[0]
        for row in c.execute(
            # The task's status by its key, per row: a caller's `within` that names its few roots by id is read from
            # them, never crossed with every finished task's id.
            f"SELECT r.id FROM {source} WHERE r.parent_id IS NULL AND EXISTS (SELECT 1 FROM tasks ft "
            f"WHERE ft.id=r.task_id AND ft.status IN ({FINISHED_TASKS})) AND ({within})",
            args or {},
        )
    ]
    if not roots:
        return frozenset(), frozenset()
    from . import task_privacy

    values = read_cache.cache(c)
    key = ("revived_root", repr(task_privacy.actor(v.who)), v.role, v.runner_turn)
    known = values.setdefault(key, {}) if values is not None else {}
    missing = sorted(set(roots) - known.keys())
    for start in range(0, len(missing), REVIVED_CHUNK):
        part = missing[start : start + REVIVED_CHUNK]
        found = _revived_roots(c, v, part)
        known.update({root: root in found for root in part})
    return frozenset(roots), frozenset(root for root in roots if known[root])


def _revived_roots(c, v, roots, *, per_row=False):
    """`per_row`: the roots are few (one thread's view), so their readable check is readable_sql's per-row form, not
    the list of every readable root it otherwise builds."""
    from . import task_privacy

    scope = f" AND r.id IN {_qlist(sorted(roots))}" if roots is not None else ""
    rows = []
    for m in c.execute(
        "SELECT r.id AS revived_root, m.* FROM tasks t JOIN conversations r ON r.task_id=t.id AND r.parent_id IS NULL "
        "JOIN conversations s ON s.root_id=r.id JOIN messages m ON m.conversation_id=s.id "
        f"WHERE t.status IN ({FINISHED_TASKS}) AND {readable_sql(c, v, 'r', per_row=per_row)}{scope} "
        "AND m.kind<>'notice' AND m.deleted_at IS NULL "
        "AND (m.restricted IS NULL OR m.restricted<>0 OR m.legacy_audience IS NOT NULL) "
        f"AND m.created_at>{_finish_sql('t')}"
    ).fetchall():
        message = dict(m)
        rows.append((message.pop("revived_root"), message))
    prime_checks(c, [message for _, message in rows])
    # Each post's own thread (a sub-thread may be narrower than its root) in one read, then the per-message check.
    places, _ = read_threads(c, v, [message["conversation_id"] for _, message in rows])
    tasks = {p["task_id"] for p in places.values() if p.get("task_id")}
    H.prime_tasks(c, tasks, with_tags=False)  # the thread checks read each task row; the per-message checks its parties
    task_privacy._task_rows(c, tasks)
    found = set()
    for root_id, message in rows:
        place = places.get(message["conversation_id"])
        if (
            root_id not in found
            and place is not None
            and thread_readable(c, v, place)
            and message_readable(c, v, message, thread_checked=True)
        ):
            found.add(root_id)
    return frozenset(found)


def prime_checks(c, rows):
    """Before the per-message check of these stored rows: seed the message lookups with them and the messages they reply
    to, the tasks and pages their refs name, and runs named by either together, so a reader
    with hundreds of bot replies to check costs a fixed number of statements, not several per reply."""
    if not rows:
        return
    from . import provenance_clock, task_privacy

    ancestry = H.prime_message_rows(c, rows) or rows
    runs, every = set(), [H._json(r["refs"], {}) or {} for r in ancestry]
    for refs in every:
        run = refs.get("run") if isinstance(refs, dict) else None
        aid = (refs.get("turn_id") if isinstance(refs, dict) else None) or (
            run.get("attempt_id") if isinstance(run, dict) else None
        )
        if isinstance(aid, str) and aid:
            runs.add(aid)
    task_privacy.prime_references(c, every)  # the tasks and pages their refs could name
    # A run whose tasks were worked out since the last provenance change needs only its messages; the rest (after any
    # new message, so most loads) get their whole provenance read together.
    task_privacy.prime_attempts(c, [aid for aid in runs if not provenance_clock.known(c, ("attempt_tasks", aid))])
    task_privacy.prime_attempt_messages(c, runs)
    task_privacy.prime_reply_chains(c, runs)


def task_open_sql(c, v, r="r", revived=frozenset(), *, per_row=False):
    """SQL: a thread on a task is open unless its task is done or closed and no post the viewer reads has come
    since: a plain post in its subtree (readable_sql on the sub-thread), or a root in `revived` (revived_roots). A notice
    (what the task's own changes write into its thread) is not a post. The finish is the task's latest move to Done or Closed, so
    a later edit to the task neither hides a thread someone posted in nor brings a finished one back. `per_row`: the
    post's readable check is readable_sql's per_row form, for a query that reaches this check for few rows."""
    v = viewer(None, v)
    plain = (
        f"EXISTS (SELECT 1 FROM conversations s JOIN messages m ON m.conversation_id=s.id WHERE s.root_id={r}.id "
        f"AND m.kind<>'notice' AND m.deleted_at IS NULL AND m.restricted=0 AND m.legacy_audience IS NULL "
        f"AND m.created_at>{_finish_sql('t')} AND {readable_sql(c, v, 's', per_row=per_row)})"
    )
    kept = f" OR {r}.id IN {_qlist(sorted(revived))}" if revived else ""
    return (
        f"NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id={r}.task_id AND t.status IN ({FINISHED_TASKS}) "
        f"AND NOT ({plain}{kept}))"
    )


def task_hidden(c, v, root_id):
    """Whether the rail leaves this root out for its task: finished, and no post the viewer reads since. One root, so its
    readable checks are per row: building the list of every readable thread and task cost more than the rest of a
    thread's view (13 ms each at 19k conversations)."""
    v = viewer(None, v)
    revived = revived_roots(c, v, [root_id], per_row=True)
    row = c.execute(
        f"SELECT {task_open_sql(c, v, 'r', revived, per_row=True)} FROM conversations r WHERE r.id=?",
        (root_id,),
    ).fetchone()
    return row is not None and not row[0]


def _subtree_mark(c, v):
    """A viewer's mark in a subtree's row, as SQL: their read point, and at least what the migration carried over, which
    is never unread (`unread`)."""
    return f"MAX(COALESCE(f.last_read_seq,0),{int(_backfill_floor(c, v))})"


# A reader with more deliveries than this has its delivered bot posts found from the roots asked for, not by walking
# every delivery to them (`_subtree_unread_sql`).
MANY_DELIVERIES = 1000


def _many_deliveries(c, v):
    """Whether this reader has more than MANY_DELIVERIES deliveries: read once a Viewer, at most that many index rows."""
    if v._many_deliveries is None:
        v._many_deliveries = (
            c.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM message_deliveries WHERE recipient=? LIMIT ?)",
                (v.actor, MANY_DELIVERIES + 1),
            ).fetchone()[0]
            > MANY_DELIVERIES
        )
    return v._many_deliveries


def _subtree_unread_sql(c, v, root_ids):
    """(SQL, args) for unread candidates in these roots' open subtrees. The human half seeks messages_thread_human from
    each thread's mark. The bot half reaches the reader's delivered bot posts one of two ways. Most readers have a few
    hundred deliveries at most, and it walks them all. A reader with thousands (MANY_DELIVERIES) would pay for all of
    them on every chunk of roots, so for them it seeks each unread thread's messages past its mark (messages_thread_seq)
    and probes each one's delivery to this reader. Either way the thread is the message's own, never the delivery's copy
    of it, and plain bot history is not scanned to discover it is not unread. A delivery is unique per (message,
    recipient), and the halves are disjoint, so UNION ALL counts each once."""
    mark, subtree = _subtree_mark(c, v), _SUBTREE.format(me=":me")
    args = {"me": v.actor, **{f"root{i}": root for i, root in enumerate(root_ids)}}
    marks = ",".join(f":root{i}" for i in range(len(root_ids)))
    columns = (
        "SELECT s.root_id AS root, s.id AS thread, s.last_unread_seq, m.id, m.seq, "
        "(m.restricted=0 AND m.legacy_audience IS NULL) AS plain "
    )
    where = f"s.root_id IN ({marks}) AND {_SUBTREE_OPEN} AND s.last_unread_seq>{mark} AND m.seq>{mark}"
    delivered = f"m.sender_id NOT LIKE 'human:%' AND {where} AND {unread_message_sql(me=':me', delivery='d')}"
    bots = (
        f"FROM {subtree}CROSS JOIN messages m INDEXED BY messages_thread_seq ON m.conversation_id=s.id "
        f"CROSS JOIN message_deliveries d ON d.message_id=m.id AND d.recipient=:me WHERE {delivered}"
        if _many_deliveries(c, v)
        else "FROM message_deliveries d INDEXED BY message_deliveries_recipient CROSS JOIN messages m ON "
        f"m.id=d.message_id CROSS JOIN {subtree}WHERE s.id=m.conversation_id AND d.recipient=:me AND {delivered}"
    )
    return (
        columns + f"FROM {subtree}CROSS JOIN messages m INDEXED BY messages_thread_human ON "
        f"m.conversation_id=s.id WHERE {where} AND m.sender_id LIKE 'human:%' "
        f"AND {unread_message_sql(me=':me')} UNION ALL " + columns + bots,
        args,
    )


def subtree_summaries(c, v, root_ids):
    """Per root, for this viewer, from the counters of its whole subtree (contract §5): {root id: {"unread",
    "activity", "activity_seq", "last_message_at"}}, and `new_at` when what is new starts in a sub-thread: the oldest
    unread message, else the sub-thread with the newest activity. A reply under an old parent may be pages up the root's
    timeline, so a row opens the place itself. Asked of the rows a page lists, so its cost follows the page."""
    v = viewer(None, v)
    out, newest, oldest = {}, {}, {}
    subtree, mark = _SUBTREE.format(me=":me"), _subtree_mark(c, v)
    for part in H.chunks(list(dict.fromkeys(root_ids))):
        unread_sql, args = _subtree_unread_sql(c, v, part)
        marks = ",".join(f":root{i}" for i in range(len(part)))
        # One pass holds both counters and unread, including threads with no unread. Candidates come from the human
        # index and this reader's deliveries, never through the company's plain bot history.
        # With one MIN, SQLite takes m.id from the oldest unread row; the other bare columns belong to this thread.
        for r in c.execute(
            f"WITH unread AS ({unread_sql}) "
            f"SELECT s.root_id AS root, s.id AS thread, s.last_seq AS seq, s.last_message_at AS at, "
            f"s.last_seq>{mark} AS active, COUNT(m.seq) AS n, MIN(m.seq) AS oldest, m.id AS message "
            f"FROM {subtree}LEFT JOIN unread m ON m.thread=s.id "
            f"WHERE s.root_id IN ({marks}) AND {_SUBTREE_OPEN} GROUP BY s.root_id, s.id",
            args,
        ):
            root = r["root"]
            summary = out.setdefault(root, {"unread": 0, "activity": False, "activity_seq": 0, "last_message_at": None})
            summary["activity_seq"] = max(summary["activity_seq"], int(r["seq"] or 0))
            if r["at"] is not None and (summary["last_message_at"] is None or r["at"] > summary["last_message_at"]):
                summary["last_message_at"] = r["at"]
            if r["active"]:
                summary["activity"] = True
                if root not in newest or r["seq"] > newest[root]["seq"]:
                    newest[root] = r
            summary["unread"] += r["n"]
            if r["n"] and (root not in oldest or r["oldest"] < oldest[root]["oldest"]):
                oldest[root] = r
    for root, summary in out.items():
        target = oldest.get(root) or newest.get(root)
        if target and (root in oldest or target["thread"] != root):
            summary["new_at"] = (
                None
                if target["thread"] == root
                else {"thread_id": target["thread"], "message_id": target["message"] if root in oldest else None}
            )
    return out


def _backfill_floor(c, v):
    """The last seq the threads migration carried over, 0 on an install that had nothing to carry. Read once per
    Viewer: a sidebar asks for it per thread."""
    if v._backfill is None:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (MIGRATION_KEY,)).fetchone()
        v._backfill = int((H._json(row[0], {}) or {}).get("seq") or 0) if row else 0
    return v._backfill


def unread_dms(c, v, *, limit=50):
    """The viewer's DMs with unread messages, newest first (Needs attention)."""
    v = viewer(None, v)
    out = []
    for r in c.execute(
        "SELECT c.* FROM conversations c JOIN thread_followers f ON f.thread_id=c.id AND f.actor=? "
        f"WHERE COALESCE(c.audience,{_derived_audience('c')}) IN ('personal','participants') "
        "AND c.parent_id IS NULL AND c.last_unread_seq>f.last_read_seq ORDER BY c.last_unread_seq DESC LIMIT ?",
        (v.actor, max(1, min(int(limit), MAX_PAGE))),
    ).fetchall():
        if thread_readable(c, v, r["id"]):
            u = unread(c, v, r["id"])
            if u["unread"]:
                out.append({"thread_id": r["id"], "title": r["subject"] or "", **u})
    return out


# ----------------------------------------------------------------------------- C5: edit and delete
def _own_say(c, actor, v, message_id, *, check_writer=True):
    message = H.message(c, message_id)
    if not message:
        raise Problem("not_found", "Message not found", 404)
    if v is not None and not message_readable(c, v, message):
        raise Problem("not_found", "Message not found", 404)
    if message.get("sender_id") != actor:
        raise Problem("forbidden", "Only its author changes a message", 403)
    if message.get("kind") not in EDITABLE_KINDS or (message.get("refs") or {}).get("carries"):
        raise Problem("kind", "Asks, answers and notices cannot be changed", 422)
    if check_writer:
        thread = thread_row(c, message["conversation_id"])
        H._message_writer(c, actor, message, thread)
    return message


def _revise(c, message, actor, *, body=None, deleted=False, revision=None, purge=False):
    """Write the new revision: the row, its history line, and what depends on it (mentions, deliveries, runs not started
    yet and every other copy of its words). `purge`: retention removing it here, so an outside destination is not told;
    its copy is that destination's. Returns (revision, reopened asks, warnings for its author)."""
    new = int(revision if revision is not None else int(message.get("revision") or 0) + 1)
    now = _now()
    origin = message.get("origin_id") or message["id"]
    warnings = []
    if deleted:
        c.execute("UPDATE messages SET body='', deleted_at=?, revision=? WHERE id=?", (now, new, message["id"]))
        reopened = [r[0] for r in c.execute("SELECT id FROM messages WHERE answered_by_id=?", (message["id"],))]
        c.execute("UPDATE messages SET answered_by_id=NULL WHERE answered_by_id=?", (message["id"],))
        # Nobody gets a deleted message any more, except an outside destination that already received it: it gets
        # the tombstone below, even while an edit to it was still on its way.
        c.execute(
            "UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? "
            "AND state IN ('pending','capped','held') AND NOT (recipient LIKE 'slack:%' AND delivered_at IS NOT NULL)",
            (now, message["id"]),
        )
        if purge:
            c.execute(
                "UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? AND state='pending'",
                (now, message["id"]),
            )
        if _has_jobs(c):
            c.execute("UPDATE jobs SET state='canceled' WHERE message_id=? AND state='queued'", (message["id"],))
            c.execute(
                "UPDATE jobs SET state='canceled' WHERE state='queued' AND message_id IN (SELECT carrier_id FROM "
                "message_deliveries WHERE message_id=? AND carrier_id IS NOT NULL)",
                (message["id"],),
            )
        H.expire_delegations(c, message["id"], now)  # the task rights it lent end with it
        c.execute("DELETE FROM message_mentions WHERE message_id=?", (message["id"],))
        c.execute("DELETE FROM message_reactions WHERE message_id=?", (message["id"],))
        c.execute("DELETE FROM message_routes WHERE message_id=?", (message["id"],))
        c.execute("UPDATE conversations SET subject='' WHERE parent_message_id=?", (message["id"],))
        H._withdraw_queued_comment_copies(c, message["id"])
        _rewrite_copies(c, message, None)
        if reopened:
            H.recount(c, [message.get("sender_id"), message.get("recipient_id")])
    else:
        c.execute("UPDATE messages SET body=?, edited_at=?, revision=? WHERE id=?", (body, now, new, message["id"]))
        H._withdraw_queued_comment_copies(c, message["id"], redact=False)
        warnings = _remention(c, {**message, "body": body, "revision": new}, now)
        _rewrite_copies(c, message, body)
        reopened = []
    if not purge:
        # Outside destinations get the new revision (an edit, or the tombstone).
        c.execute(
            "UPDATE message_deliveries SET state='pending', revision=?, attempts=0, next_attempt_at=?, error=NULL, "
            "updated_at=? WHERE message_id=? AND recipient LIKE 'slack:%' "
            "AND state IN ('delivered','failed','pending')",
            (new, now, now, message["id"]),
        )
    c.execute(
        "INSERT OR IGNORE INTO message_revisions(id,message_id,origin_id,revision,body,deleted,actor,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (_new_id(), message["id"], origin, new, None if deleted else body, int(bool(deleted)), actor, now),
    )
    # A retry of an earlier post or edit keeps its effect but never replays words that were changed or taken back.
    H._refresh_comment_replies(c, H.message(c, message["id"], include_deleted=True))
    return new, reopened, warnings


def _has_jobs(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone() is not None


def _remention(c, message, now):
    """An edit's mentions, against the ones it had. One taken out no longer reaches anyone who has not had it yet, and
    its run does not start; one added is delivered as a post's mention is, under the same cap, wake rule and loop guard.
    Returns the warnings for the author."""
    thread = thread_row(c, message["conversation_id"])
    root = root_of(c, thread)
    had = {
        r[0]
        for r in c.execute("SELECT actor FROM message_mentions WHERE message_id=? AND in_audience=1", (message["id"],))
    }
    c.execute("DELETE FROM message_mentions WHERE message_id=?", (message["id"],))
    named, added, warnings = set(), [], []
    generated = _refs_of(message).get("no_mentions")  # a generated notice's edit names no one, as its post did not
    found = [] if generated else mentions(c, thread, message["body"], author=message.get("sender_id"), refused=warnings)
    for actor, kind in found:
        inside = audience_has(c, thread, actor)
        named.add(actor)
        c.execute(
            "INSERT OR IGNORE INTO message_mentions(id,message_id,actor,kind,in_audience,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (_new_id(), message["id"], actor, kind, int(inside), now),
        )
        if not inside:
            warnings.append({"rule": "mention_outside", "actor": actor})
        elif actor not in had:
            added.append(actor)
    for d in c.execute(
        "SELECT id, recipient, carrier_id FROM message_deliveries WHERE message_id=? AND reason='mention' "
        "AND state='pending'",
        (message["id"],),
    ).fetchall():
        if d["recipient"] not in named:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (now, d["id"]))
            if d["carrier_id"] and _has_jobs(c):
                c.execute("UPDATE jobs SET state='canceled' WHERE message_id=? AND state='queued'", (d["carrier_id"],))
    if added and not _is_backfill(message.get("refs")):
        c.execute(
            "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,?) WHERE id=?",
            (message.get("seq") or 0, thread["id"]),
        )
    for actor in added:
        # A mention taken out and put back gets a delivery again; anyone who already has one keeps it, and is not woken
        # twice for one message.
        c.execute(
            "DELETE FROM message_deliveries WHERE message_id=? AND recipient=? AND reason='mention' AND state='moot'",
            (message["id"], actor),
        )
        if c.execute(
            "SELECT 1 FROM message_deliveries WHERE message_id=? AND recipient=?", (message["id"], actor)
        ).fetchone():
            continue
        if actor.startswith("human:"):
            _deliver_person(c, thread, root, message, actor, "mention", False, warnings)
        elif actor.startswith("bot:"):
            _deliver_bot(c, thread, root, message, actor, "mention")
    return warnings


def _rewrite_copies(c, message, body):
    """The words a carrier or a deferred note copied from this message follow it: the new text, or none once deleted.
    A note taken back is cancelled, so no later run carries it."""
    carriers = [
        r[0]
        for r in c.execute(
            "SELECT carrier_id FROM message_deliveries WHERE message_id=? AND carrier_id IS NOT NULL", (message["id"],)
        )
    ]
    text = "" if body is None else f"{message.get('sender_id') or ''} in this thread: {body}"
    for carrier in carriers:
        c.execute("UPDATE messages SET body=? WHERE id=? AND sender_id=?", (text, carrier, H.TICO_ACTOR))
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notes'").fetchone():
        if body is None:
            c.execute(
                "UPDATE notes SET body='', canceled_at=COALESCE(canceled_at,?) WHERE message_id=?",
                (_now(), message["id"]),
            )
        else:
            c.execute("UPDATE notes SET body=? WHERE message_id=?", (str(body)[:2000], message["id"]))


def _audited(message_or_text, revision):
    """What an audit row keeps of a message: its revision and length, never its words (the audit log is read by the
    owner, and a DM or a deleted message's text must not reach them through it)."""
    text = message_or_text.get("body") if isinstance(message_or_text, dict) else message_or_text
    return {"revision": int(revision or 0), "length": len(str(text or ""))}


def edit_message(c, principal, message_id, body):
    actor, v = _actor_of(principal)
    message = _own_say(c, actor, v, message_id)
    text = str(body or "")
    if not text.strip():
        raise Problem("empty", "Write the message", 422)
    if text == message.get("body"):
        return message
    thread = thread_row(c, message["conversation_id"])
    if thread is None:
        raise Problem("not_found", "Thread not found", 404)
    if v is not None and not can_post(c, v, thread):
        raise Problem("forbidden", "You can read this thread but not post in it", 403)
    secret_drop.refuse(c, thread, actor, text)  # an edit is checked as a new message is
    H.path_mentioned(c, actor, "message", text, thread.get("task_id"))
    revision, _, warnings = _revise(c, message, actor, body=text)
    from . import rule_breaks

    rule_breaks.retire(c, message_id)  # the old words' questions go; the edit is asked about on its own
    _event(c, actor, "message.edited", message_id, {"thread": thread["id"], "revision": revision})
    _audit(c, actor, "message:" + message_id, _audited(message, message.get("revision")), _audited(text, revision))
    edited = H.message(c, message_id)
    return {**edited, "warnings": warnings} if warnings else edited


def delete_message(c, principal, message_id):
    actor, v = _actor_of(principal)
    message = _own_say(c, actor, v, message_id)
    revision, reopened, _ = _revise(c, message, actor, deleted=True)
    _event(
        c,
        actor,
        "message.deleted",
        message_id,
        {"thread": message["conversation_id"], "revision": revision, "reopened": reopened},
    )
    _audit(
        c,
        actor,
        "message:" + message_id,
        _audited(message, message.get("revision")),
        {"deleted": True, "revision": revision},
    )
    return {"id": message_id, "deleted": True, "revision": revision}


def apply_revision(c, origin, *, body=None, deleted=False):
    """A replicated edit or delete (Slack). Highest revision wins; an older or repeated one, or anything
    after a delete, is ignored. Returns the message, or None when nothing was applied."""
    oid, revision = str(origin.get("origin_id") or ""), int(origin.get("revision") or 0)
    if not oid:
        return None
    row = c.execute("SELECT * FROM messages WHERE origin_id=?", (oid,)).fetchone()
    if row is None:
        return None
    row = dict(row)
    if not deleted:  # a replicated edit is checked as a new message is, before its text is kept anywhere
        thread, author = thread_row(c, row["conversation_id"]), str(origin.get("actor") or row["sender_id"])
        secret_drop.refuse(c, thread, author, str(body or ""), "slack")
        # A key in it on a task is kept as a mark in the message and its revision alike (backend/task_text_keys.py).
        body = task_text_keys.mask_outside(c, thread, author, str(body or ""), "slack")
    row["refs"] = _refs_of(row)  # the table's JSON text, as H.message_view decodes it
    if c.execute("SELECT 1 FROM message_revisions WHERE origin_id=? AND revision=?", (oid, revision)).fetchone():
        return None
    if row.get("deleted_at") or revision <= int(row.get("revision") or 0):
        c.execute(
            "INSERT OR IGNORE INTO message_revisions(id,message_id,origin_id,revision,body,deleted,actor,"
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                _new_id(),
                row["id"],
                oid,
                revision,
                None if deleted or row.get("deleted_at") else body,
                int(bool(deleted)),
                str(origin.get("actor") or row["sender_id"]),
                _now(),
            ),
        )
        return None
    actor = str(origin.get("actor") or row["sender_id"])
    _revise(c, row, actor, body=None if deleted else str(body or ""), deleted=deleted, revision=revision)
    _event(
        c,
        actor,
        "message.deleted" if deleted else "message.edited",
        row["id"],
        {"thread": row["conversation_id"], "revision": revision, "replicated": True},
    )
    return H.message(c, row["id"], include_deleted=True)


# ----------------------------------------------------------------------------- views
def dm_with(c, v, rows):
    """{root id: {"dm_with": [{"actor", "name"}], "dm_with_count"}} for the DMs among `rows`: who else is in each, for its
    title. One read of each table however many DMs a page lists. A reader who is not in a DM is told only of the
    teammates they may see (teammate_access.Known.members); a person in it may name everyone in it, so the name comes
    from here, for someone their people list leaves out."""
    roots = [thread_row(c, r) for r in rows]
    roots = [r for r in roots if audience_of(r) in ("personal", "participants") and not r.get("parent_id")]
    stored = _member_rows(c, v, [r["id"] for r in roots])
    known, mine, others = v.known(c), set(v.member_names(c)), {}
    for root in roots:
        people = _dm_members(c, root, stored[root["id"]])
        if not mine.intersection(stored[root["id"]]) and not mine.intersection(people):
            people = known.seen(people)
        others[root["id"]] = [a for a in people if a != v.actor]
    shown = {a for people in others.values() for a in people[:DM_WITH_SHOWN]}
    names = {}
    for part in H.chunks(sorted(a[6:] for a in shown if a.startswith("human:"))):
        names.update(
            ("human:" + r[0], r[1])
            for r in c.execute("SELECT id, name FROM humans WHERE id IN (%s)" % ",".join("?" * len(part)), part)
        )
    for part in H.chunks(sorted(a[4:] for a in shown if a.startswith("bot:"))):
        names.update(
            ("bot:" + r[0], r[1])
            for r in c.execute("SELECT id, display_name FROM bots WHERE id IN (%s)" % ",".join("?" * len(part)), part)
        )
    return {
        root: {
            "dm_with": [{"actor": a, "name": names.get(a) or ""} for a in people[:DM_WITH_SHOWN]],
            "dm_with_count": len(people),
        }
        for root, people in others.items()
    }


# ----------------------------------------------------------------------------- names
# A thread's name is its title. A thread with none (a group chat, a members thread, a sub-thread, a DM with one other
# person) is named by the people in it: their display names, the viewer left out, at most NAME_SHOWN of them and "+N"
# for the rest; "You" when nobody else is in it. Nothing is stored, so a rename wins and a change of members changes the
# name. Every name a person reads comes from here (the thread view's `name`, a breadcrumb, a search hit, Needs you).
NAME_SHOWN = 3


def _group_names(c):
    from . import views

    groups = views.roster(c, shared=True).get("org_groups") or {}
    return {gid: (g or {}).get("name") or gid for gid, g in groups.items()}


def _name_of_actors(c, actors):
    """{actor: display name} for people, bots and groups; one the store does not know is named by its id."""
    from . import names as display

    found = display.lookup(c, [a for a in actors if a.startswith(("human:", "bot:"))])
    groups = _group_names(c) if any(a.startswith("group:") for a in actors) else {}
    return {a: found.get(a) or groups.get(a[6:]) or a for a in actors}


def _prime_names(c, v, rows):
    """Reads together the names `_name` may give these threads (a home's owner; the people and bots in a root), for a
    list that names many of them: names.lookup keeps each for the snapshot, so naming each row reads none. Outside a
    snapshot nothing would be kept, so nothing is read. A titled thread needs no names and is left out."""
    from . import names as display

    if v is None or read_cache.cache(c) is None:
        return
    # A stored subject is the name, unless it is a parent message's line (_shown_title may hide it from this reader).
    untitled = [r for r in rows if not r.get("subject") or r.get("parent_message_id")]
    roots = list({root["id"]: root for root in (root_of(c, r) for r in untitled) if root}.values())
    actors = {home_owner(root) for root in roots if audience_of(root) == "home"}
    others = [root for root in roots if audience_of(root) != "home"]
    members = _member_rows(c, v, [root["id"] for root in others])
    for root in others:
        # The viewer is never in a name of people they read (_thread_name leaves them out); a Home of theirs is.
        actors.update(a for a in _dm_members(c, root, members[root["id"]]) if a != v.actor)
    display.lookup(c, [a for a in actors if a and str(a).startswith(("human:", "bot:"))])


def _thread_name(c, v, root, stored):
    """The name of a root with no title, from its member rows `stored`: the people and bots in it and its groups, the
    viewer left out. A reader who is not in the thread is told only of the people they may see (`dm_with`'s rule)."""
    member = v is not None and bool(set(v.member_names(c)) & set(stored))
    actors = list(dict.fromkeys(_dm_members(c, root, stored) + [a for a in stored if str(a).startswith("group:")]))
    if v is not None:
        actors = [a for a in actors if a != v.actor]
        if not member and actors:
            actors = v.known(c).seen(actors)
    if not actors:
        return "You" if member else "Thread"
    label = _name_of_actors(c, actors)
    listed = sorted(actors, key=lambda a: label[a].casefold())
    text = ", ".join(label[a] for a in listed[:NAME_SHOWN])
    more = len(listed) - NAME_SHOWN
    return text + (f" +{more}" if more > 0 else "")


def _name(c, v, root, title):
    """A thread's name as `v` (a Viewer, or None for the system) reads it: its `title`, else a home's owner's name, else
    the people in its root (`_thread_name`)."""
    if title:
        return title
    if audience_of(root) == "home":
        owner = home_owner(root)
        return (_name_of_actors(c, [owner]).get(owner) if owner else "") or "Home"
    return _thread_name(c, v, root, _member_rows(c, v, [root["id"]])[root["id"]])


def shown_names(c, v, threads_):
    """{thread id: its name as `v` reads it} for these threads (rows or ids), with one member read for all of them."""
    rows = [r for r in (thread_row(c, t) for t in threads_) if r]
    roots = {r["id"]: root_of(c, r) for r in rows}
    _member_rows(c, v, [root["id"] for root in roots.values() if root and audience_of(root) != "home"])
    return {r["id"]: _name(c, v, roots[r["id"]], _shown_title(c, v, r)) for r in rows}


def shown_name(c, v, thread):
    """One thread's name as `v` reads it (`shown_names`); "" for a thread that is not there."""
    return shown_names(c, v, [thread]).get(thread["id"] if isinstance(thread, dict) else thread, "")


def brief(c, principal, row):
    """What a list needs to add a thread's row it does not hold yet, as `view` gives it: id, title, name, audience,
    root, kind, last message time and, for a DM root, who else is in it (`dm_with`). For a live `activity` event;
    the caller has checked the reader may read the thread. None for a thread that is gone."""
    v = _as_viewer(principal)
    row = thread_row(c, row)
    root = root_of(c, row) if row is not None else None
    if row is None or root is None:
        return None
    out = {
        "id": row["id"],
        "title": _shown_title(c, v, row),
        "audience": audience_of(root),
        "root_id": row.get("root_id") or row["id"],
        "parent_id": row.get("parent_id"),
        "kind": row.get("kind"),
        "last_message_at": row.get("last_message_at"),
    }
    out["name"] = _name(c, v, root, out["title"])
    if out["audience"] == "home":
        out["home"] = {"actor": home_owner(root)}
    if v is not None and out["audience"] in ("personal", "participants") and not row.get("parent_id"):
        out.update(dm_with(c, v, [root]).get(root["id"]) or {})
    return out


def live_calls(c, ids):
    """{thread id: {"id", "live_count"}} for the threads among `ids` with a live call (backend/calls.py), one query a
    chunk. A call whose End was pressed (ending) is not live here: nobody can join it. A Tico Meet call counts the people in it; a Google Meet call, what its status source last said."""
    out = {}
    for part in H.chunks(list(dict.fromkeys(ids))):
        out.update(
            (r[0], {"id": r[1], "live_count": int(r[2] or 0)})
            for r in c.execute(
                "SELECT k.thread_id, k.id, CASE WHEN k.provider='tico' THEN (SELECT COUNT(*) FROM call_participants p "
                "WHERE p.call_id=k.id AND p.left_at IS NULL AND p.removed_at IS NULL) ELSE k.live_count END "
                "FROM calls k WHERE k.state='live' AND k.ending_at IS NULL AND k.thread_id IN (%s)"
                % ",".join("?" * len(part)),
                part,
            )
        )
    return out


def view(c, principal, row, *, follower=None, summary=None, dm=None, pins=None, calls=None):
    """A thread as `principal` reads it. `summary` (subtree_summaries) makes `me.unread` and `me.activity` the whole
    subtree's, as a root row in a list shows them, in place of this thread's own, and adds `new_at`. `dm` is this row's
    entry from `dm_with`, for a list that read them together; `pins` the viewer's pin rows by root (`pin_rows`);
    `calls` the live calls by thread (`live_calls`), so a list reads them once a page.
    `pinned_for_everyone` and `me.pinned` are the root's: a sub-thread shows its root's pin."""
    v = _as_viewer(principal)
    row = thread_row(c, row)
    root = root_of(c, row)
    path = [p for p in str(row.get("path") or f"/{row['id']}/").split("/") if p]
    out = {
        "id": row["id"],
        "title": _shown_title(c, v, row),
        "audience": audience_of(root),
        "audience_group_id": root.get("audience_group_id"),
        "owner_id": root.get("owner_id"),
        "parent_id": row.get("parent_id"),
        "parent_message_id": row.get("parent_message_id"),
        "root_id": row.get("root_id") or row["id"],
        "path": path,
        "kind": row.get("kind"),
        "task_id": row.get("task_id"),
        "created_at": row.get("created_at"),
        "last_message_at": row.get("last_message_at"),
        "archived_at": row.get("archived_at"),
        "last_seq": int(row.get("last_seq") or 0),
        "last_unread_seq": int(row.get("last_unread_seq") or 0),
        "retention_days": root.get("retention_days"),
        "pinned_for_everyone": bool(root.get("pinned_for_everyone_at")),
    }
    # The thread's live call, for its row's mark; the row is only built for a reader of the thread.
    out["live_call"] = (calls if calls is not None else live_calls(c, [out["id"]])).get(out["id"])
    # What the thread is called: its title, or the name its people give it (`_name`). Never stored.
    out["name"] = _name(c, v, root, out["title"])
    if out["audience"] == "home":
        out["home"] = {"actor": home_owner(root)}
    elif v is not None:
        out["owner_id"] = v.known(c).name(out["owner_id"], root["id"])
    only_old = v is not None and legacy_reader_only(c, v, row)
    if only_old:
        last = c.execute(
            "SELECT MAX(seq), MAX(created_at) FROM messages WHERE conversation_id=? AND legacy_audience IS NOT NULL",
            (row["id"],),
        ).fetchone()
        out.update(last_seq=int(last[0] or 0), last_unread_seq=int(last[0] or 0), last_message_at=last[1])
    if v is not None:
        f = (
            follower
            if follower is not None
            else c.execute(
                "SELECT following, notify, last_read_seq, reason FROM thread_followers WHERE thread_id=? AND actor=?",
                (row["id"], v.actor),
            ).fetchone()
        )
        u = (
            {"unread": 0, "activity": False}
            if only_old
            else summary
            if summary is not None
            else unread(c, v, row["id"], follower=(f["last_read_seq"],) if f else None)
        )
        out["me"] = {
            "member": _is_member(c, v, root["id"]) or v.actor in (root.get("participants") or []),
            "following": bool(f and f["following"]),
            "follows": _follows(v.actor, out["audience"], f),
            "notify": f["notify"] if f else "live",
            "last_read_seq": f["last_read_seq"] if f else 0,
            "unread": u["unread"],
            "activity": u["activity"],
            "can_post": can_post(c, v, row),
            "can_manage": can_manage(c, v, row),
            "pinned": pinned(
                out["pinned_for_everyone"],
                (pins if pins is not None else pin_rows(c, v.actor, [root["id"]])).get(root["id"]),
            ),
        }
        if summary and not only_old and summary.get("new_at"):
            out["new_at"] = summary["new_at"]
        if out["audience"] in ("personal", "participants") and not row.get("parent_id"):
            out.update(dm or dm_with(c, v, [root]).get(root["id"]) or {})
        # The rail hides a root its finished task hides; a single view says so, for the live stream to match the list.
        # A list's rows are the rail's own, already filtered, so they are not asked again (summary is set).
        if summary is None and root is not None and root.get("task_id") and task_hidden(c, v, root["id"]):
            out["task_hidden"] = True
    return out


def _follows(actor, audience, f):
    """Whether the thread's messages reach `actor` as a follower (`plan`): a following row that, for a person on a chat,
    a follow, a mention, a reply or starting it made, not joining or reading. The composer offers Follow until then."""
    if not f or not f["following"]:
        return False
    reason = f["reason"] if "reason" in f.keys() else None
    return audience == "task" or not str(actor).startswith("human:") or reason not in ("joined", "read")


def pin_rows(c, actor, root_ids):
    """{root id: the actor's own `thread_pins.pinned`} for the roots it has a row on, one query a chunk."""
    out = {}
    for part in H.chunks(list(dict.fromkeys(root_ids))):
        out.update(
            (r[0], int(r[1]))
            for r in c.execute(
                "SELECT thread_id, pinned FROM thread_pins WHERE actor=? AND thread_id IN (%s)"
                % ",".join("?" * len(part)),
                (actor, *part),
            )
        )
    return out


def pinned(for_everyone, own):
    """Whether a root is pinned for a reader: their own row wins (1 pins, 0 unpins it for them), else the pin for
    everyone."""
    return bool(own) if own is not None else bool(for_everyone)


def breadcrumb(c, v, row):
    """The thread's path from its root, each title as `v` may read it (`_shown_title`), or its name (`shown_names`) when
    it has no title."""
    v = _as_viewer(v)
    ids = [p for p in str(row.get("path") or f"/{row['id']}/").split("/") if p]
    titles = (
        {
            r["id"]: _shown_title(c, v, dict(r))
            for r in c.execute(
                "SELECT id, subject, parent_message_id FROM conversations WHERE id IN (%s)" % ",".join("?" * len(ids)),
                ids,
            )
        }
        if ids
        else {}
    )
    named = shown_names(c, v, [i for i in ids if not titles.get(i)])
    return [{"id": i, "title": titles.get(i) or named.get(i, "")} for i in ids]


def get(c, v, thread_id):
    v = viewer(None, v)
    row = require(c, v, thread_id)
    deletable = can_manage(c, v, row) and delete_problem(c, v.actor, row) is None
    return {**view(c, v, row), "breadcrumb": breadcrumb(c, v, row), "deletable": deletable}


def _message_out(m):
    refs = H._json(m.get("refs"), {}) or m.get("refs") or {}
    out = {
        k: m.get(k)
        for k in (
            "id",
            "conversation_id",
            "sender_id",
            "recipient_id",
            "kind",
            "body",
            "in_reply_to",
            "created_at",
            "edited_at",
            "seq",
            "revision",
            "origin_id",
            "session_agent_id",
        )
    }
    out.update(thread_id=m.get("conversation_id"), refs=refs, deleted=bool(m.get("deleted_at")))
    if out["deleted"]:
        out.update(body=None, refs={}, recipient_id=None, in_reply_to=None)
    return out


REPLY_EXCERPT = 120  # characters of the quoted message a reply shows


def reply_target(c, v, thread_id, message_id):
    """The message a post's `in_reply_to` names, or 422 reply_target_invalid: it must be a message of the same root's
    open subtree (the root or an open sub-thread under it) that the poster reads. The reply itself goes in the thread
    posted to, never into the target's sub-thread."""
    v = viewer(None, v)
    thread = require(c, v, thread_id)
    row = c.execute(
        "SELECT m.*, COALESCE(t.root_id, t.id) AS root, t.archived_at AS thread_archived, "
        "t.closed_at AS thread_closed FROM messages m JOIN conversations t ON t.id=m.conversation_id "
        "WHERE m.id=?",
        (str(message_id or ""),),
    ).fetchone()
    message = dict(row) if row else None
    if (
        message is None
        or message.get("seq") is None
        or message.get("deleted_at")
        or message["root"] != (thread.get("root_id") or thread["id"])
        or message.get("thread_archived")
        or message.get("thread_closed")
        or not message_readable(c, v, message)
    ):
        raise Problem("reply_target_invalid", "Reply to a message in this thread that you can read", 422)
    return message


def reply_excerpt(body):
    """A quoted message as plain text: markdown and line breaks out, clipped at a word to REPLY_EXCERPT characters
    with "…"."""
    text = " ".join(_MARKDOWN.sub(lambda m: m.group(2) if m.group(1) else "", str(body or "")).split())
    if len(text) <= REPLY_EXCERPT:
        return text
    head = text[: REPLY_EXCERPT - 1]
    cut = head.rsplit(" ", 1)[0] if " " in head[REPLY_EXCERPT // 2 :] else head
    return cut.rstrip(" ,.;:-") + "…"


PERSONAL_AUDIENCES = ("personal", "participants", "home")


def reply_quotes(c, v, items):
    """{message id: its `reply_to`} for these shown timeline messages: the message each answers (`in_reply_to`, a
    carrier read as what it carries), else a sub-thread message's parent. `{"id", "author", "author_name", "excerpt"}`
    when the viewer reads it, `{"id", "hidden": true}` when not, None for no quote. A run's reply in a DM or Home quotes
    nothing: it answers the message right above it; nor does a reply to Tico's notice to a bot (H.run_notice). Two
    queries for the targets, one for the threads and one readable check of the targets' threads, whatever the page."""
    v = viewer(None, v)
    items = [i for i in items if i.get("id") and not i.get("hidden") and not i.get("deleted")]
    if not items:
        return {}
    places = {i.get("thread_id") or i.get("conversation_id") for i in items} - {None}
    threads_of = _rows_by_id(
        c,
        "SELECT x.id, x.parent_message_id, COALESCE(r.audience, "
        + _derived_audience("r").replace("%", "%%")
        + ") AS audience FROM conversations x "
        "JOIN conversations r ON r.id=COALESCE(x.root_id, x.id) WHERE x.id IN (%s)",
        places,
    )
    wanted = {}
    for item in items:
        place = threads_of.get(item.get("thread_id") or item.get("conversation_id")) or {}
        refs = item.get("refs") if isinstance(item.get("refs"), dict) else {}
        target = item.get("in_reply_to")
        if target and refs.get("turn_id") and place.get("audience") in PERSONAL_AUDIENCES:
            target = None
        wanted[item["id"]] = target or place.get("parent_message_id")
    found = _rows_by_id(c, "SELECT * FROM messages WHERE id IN (%s)", set(wanted.values()) - {None})
    carried = {}
    for mid, m in found.items():
        refs = H._json(m.get("refs"), {}) or {}
        if m.get("sender_id") == H.TICO_ACTOR and isinstance(refs, dict) and refs.get("carries"):
            carried[mid] = refs["carries"]
    sources = _rows_by_id(c, "SELECT * FROM messages WHERE id IN (%s)", set(carried.values()))
    for mid, source in carried.items():
        if mid in found:
            found[mid] = sources.get(source) or {}
    known = v.known(c)
    # The targets' threads in one check (an old branch each quoted message may sit in), then each message's own.
    open_to = readable_ids(c, v, [m.get("conversation_id") for m in found.values() if m.get("id")])
    shown = {
        mid: m
        for mid, m in found.items()
        if m.get("id")
        and m.get("seq") is not None
        and m.get("conversation_id") in open_to
        and message_readable(c, v, m, thread_checked=True)
    }
    from .names import lookup

    names = lookup(c, {known.name(m.get("sender_id") or "", m["conversation_id"]) for m in shown.values()} - {""})
    out = {}
    for item_id, target in wanted.items():
        told = found.get(target) or {}
        if not target or H.run_notice(told.get("sender_id"), told.get("recipient_id")):
            # Tico's notice to a bot is its run's input, in no timeline: a reply to it answers nothing anyone reads.
            out[item_id] = None
            continue
        m = shown.get(target)
        if m is None:
            out[item_id] = {"id": (found.get(target) or {}).get("id") or target, "hidden": True}
            continue
        author = known.name(m.get("sender_id") or "", m["conversation_id"])
        out[item_id] = {
            "id": m["id"],
            "author": author,
            "author_name": names.get(author, ""),
            "excerpt": reply_excerpt(m.get("body")),
        }
    return out


def routed(c, message_ids):
    """{message id: its `routed`} for those of these messages routing looked at (message_routes): `{"to": [{"actor",
    "name"}]}`, the bots it asked (none: it asked nobody). A message routing never looked at is left out (null)."""
    ids = sorted({i for i in message_ids if i})
    if not ids:
        return {}
    found = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        found.update(
            (r[0], [a for a in (H._json(r[1], []) or []) if isinstance(a, str)])
            for r in c.execute(
                f"SELECT message_id, bot_ids FROM message_routes WHERE message_id IN ({','.join('?' * len(part))})",
                part,
            )
        )
    if not found:
        return {}
    from .names import lookup

    names = lookup(c, {a for actors in found.values() for a in actors})
    return {
        mid: {"to": [{"actor": a, "name": names.get(a) or H.actor_name(c, a)} for a in actors]}
        for mid, actors in found.items()
    }


def _rows_by_id(c, sql, ids):
    """{id: row} for one `IN (%s)` query over these ids, 500 at a time."""
    ids, out = sorted(i for i in ids if i), {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        out.update((r["id"], dict(r)) for r in c.execute(sql % ",".join("?" * len(part)), part))
    return out


def _depth(row):
    """A thread's place in its tree: 0 for a root, 1 for a sub-thread, and so on (`path`)."""
    return max(0, len([p for p in str(row.get("path") or f"/{row['id']}/").split("/") if p]) - 1)


def _timeline_rows(c, v, rows, thread_id, depth):
    """Messages of one thread (`thread_id` None: of each row's own thread), as given, each through the per-message
    check: the message, its tombstone for a viewer who read it before it went, or the quiet hidden row. Consecutive
    hidden rows of one kind collapse into one; a row that stands for shared-room history the viewer's Home Read doesn't
    reach says so (`earlier`), the "Earlier messages" row."""
    known = v.known(c)
    from .files import prime_page_references

    prime_page_references(c, [_message_out(m) for m in rows])  # the pages every row names, in one lookup
    out, hidden_open = [], None
    for m in rows:
        shown = (
            readable_before_deletion(c, v, m) if m.get("deleted_at") else message_readable(c, v, m, thread_checked=True)
        )
        if not shown:
            kind = "earlier" if m.get("legacy_audience") and legacy_hidden(c, v, m) else "plain"
            if hidden_open != kind:
                out.append(
                    {
                        "id": m["id"],
                        "seq": m["seq"],
                        "thread_id": thread_id or m["conversation_id"],
                        "depth": depth,
                        "hidden": True,
                        **({"earlier": True} if kind == "earlier" else {}),
                    }
                )
            hidden_open = kind
            continue
        out.append({**known.message(_message_out(m)), "depth": depth})
        hidden_open = None
    return out


def _branch_tails(c, ids, view=(None, False)):
    """The latest BRANCH_TAIL messages of each of these threads, newest first in each: one query, whatever the count.
    `view` (session, comments): only the messages that view of a task's thread keeps (`session_sql`)."""
    marks = ",".join("?" * len(ids))
    tails = {i: [] for i in ids}
    outer, outer_args = session_sql(ids, *view, m="m")
    inner, inner_args = session_sql(ids, *view, m="x")
    for m in c.execute(
        f"SELECT m.* FROM conversations t JOIN messages m ON m.conversation_id=t.id AND m.seq IS NOT NULL{outer} "
        "AND m.seq>=COALESCE((SELECT x.seq FROM messages x WHERE x.conversation_id=t.id AND x.seq IS NOT NULL"
        f"{inner} ORDER BY x.seq DESC LIMIT 1 OFFSET ?),0) WHERE t.id IN ({marks}) ORDER BY m.conversation_id, m.seq DESC",
        (*outer_args, *inner_args, BRANCH_TAIL - 1, *ids),
    ):
        tails[m["conversation_id"]].append(dict(m))
    return tails


def _branch_stats(c, v, branches, below, view=(None, False)):
    """{thread id: {"count", "older", "unseen", "unread"}} of the messages the viewer reads: how many there are, how many
    sit below the rendered tail (`below`, a seq per thread), how many of those are past the viewer's mark, and the unread
    count (`unread`'s rule). The counts come from one query. Only the rows it can't decide, restricted or from an old
    room, are checked one by one, up to BRANCH_CHECKS, so a count never gives away a message the viewer can't read.
    `view` (session, comments): only the messages that view of a task's thread keeps (`session_sql`)."""
    me = v.actor
    ids = [b["id"] for b in branches]
    kept, kept_args = session_sql(ids, *view, m="m")
    checked, checked_args = session_sql(ids, *view)
    cuts = ",".join(["(?,?,?)"] * len(branches))
    args = [x for b in branches for x in (b["id"], below[b["id"]], b["mark"])]
    stats = {b["id"]: {"count": 0, "older": 0, "unseen": 0, "unread": 0} for b in branches}
    for r in c.execute(
        f"WITH cut(tid,below,mark) AS (VALUES {cuts}) SELECT cut.tid, COUNT(*), SUM(m.seq<cut.below), "
        "SUM(m.seq<cut.below AND m.seq>cut.mark AND m.sender_id<>?), "
        "SUM(m.seq>cut.mark AND m.sender_id<>? AND (m.sender_id LIKE 'human:%' OR EXISTS (SELECT 1 FROM "
        "message_deliveries d WHERE d.message_id=m.id AND d.recipient=? "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')}))) "
        "FROM cut JOIN messages m ON m.conversation_id=cut.tid WHERE m.seq IS NOT NULL AND m.deleted_at IS NULL "
        f"AND m.restricted=0 AND m.legacy_audience IS NULL{kept} GROUP BY cut.tid",
        (*args, me, me, me, *kept_args),
    ):
        stats[r[0]].update(count=r[1], older=r[2] or 0, unseen=r[3] or 0, unread=r[4] or 0)
    marks = {b["id"]: b["mark"] for b in branches}
    for m in c.execute(
        f"SELECT * FROM messages WHERE conversation_id IN ({','.join('?' * len(ids))}) AND seq IS NOT NULL "
        f"AND deleted_at IS NULL AND (restricted<>0 OR legacy_audience IS NOT NULL){checked} ORDER BY seq DESC LIMIT ?",
        (*ids, *checked_args, BRANCH_CHECKS),
    ).fetchall():
        m = dict(m)
        if not message_readable(c, v, m, thread_checked=True):
            continue
        tid, at, past = m["conversation_id"], stats[m["conversation_id"]], m["seq"] > marks[m["conversation_id"]]
        at["count"] += 1
        if m["seq"] < below[tid]:
            at["older"] += 1
            at["unseen"] += int(past and m["sender_id"] != me)
        if past and m["sender_id"] != me and (str(m["sender_id"]).startswith("human:") or m.get("recipient_id") == me):
            at["unread"] += 1
    return stats


def _more_row(thread_id, depth, count, cursor, unseen):
    """The older part of a long branch: `GET /threads/{thread_id}/timeline?cursor=` reads it, to put in this row's place."""
    return {
        "id": f"more:{thread_id}",
        "thread_id": thread_id,
        "depth": depth,
        "collapsed": True,
        "count": count,
        "cursor": cursor,
        "unread": bool(unseen),
    }


def _own_titles(c, found):
    """{branch id: the title someone gave it}, "" while its stored title is only its parent's first line, as the parent
    reads now or read before an edit: a header that repeated the line right above it would say nothing."""
    parents = list({b["parent_message_id"] for b in found})
    marks = ",".join("?" * len(parents))
    lines = {}
    for mid, body in c.execute(
        f"SELECT id, substr(body, 1, 2000) FROM messages WHERE id IN ({marks}) UNION ALL "
        f"SELECT message_id, substr(body, 1, 2000) FROM message_revisions WHERE message_id IN ({marks}) "
        "AND body IS NOT NULL",
        (*parents, *parents),
    ):
        lines.setdefault(mid, set()).add(sub_thread_title(body))
    return {
        b["id"]: "" if (b["subject"] or "") in lines.get(b["parent_message_id"], ()) else b["subject"] or ""
        for b in found
    }


def _branches(c, v, tops, view=(None, False)):
    """{parent message id: {"sub_thread", "more", "rows"}} for these timeline rows and the rows under them. It walks one
    level of the tree at a time, so the queries follow the tree's depth, not its number of branches. Past MAX_INLINE_ROWS
    or MAX_BRANCH_LEVELS a branch comes as its summary and one "N more" row. `view` (session, comments): a view of a
    task's thread keeps the same messages in its branches as at the top (`session_sql`), in their rows and counts."""
    out = {}
    frontier, total, level = [t["id"] for t in tops if not t.get("hidden")], 0, 0
    while frontier:
        found = [
            dict(r)
            for r in c.execute(
                "SELECT id, parent_message_id, path, subject, last_seq FROM conversations WHERE parent_message_id IN "
                f"({','.join('?' * len(frontier))})",
                frontier,
            )
        ]
        allowed = readable_ids(c, v, [b["id"] for b in found])
        found = [b for b in found if b["id"] in allowed]
        if not found:
            break
        ids = [b["id"] for b in found]
        read = {
            r[0]: r[1]
            for r in c.execute(
                f"SELECT thread_id, last_read_seq FROM thread_followers WHERE actor=? AND thread_id IN ({','.join('?' * len(ids))})",
                (v.actor, *ids),
            )
        }
        for b in found:
            b["mark"] = int(read.get(b["id"]) or 0)
        tails = _branch_tails(c, ids, view) if total < MAX_INLINE_ROWS and level < MAX_BRANCH_LEVELS else {}
        from .files import prime_page_references

        prime_page_references(c, [_message_out(m) for tail in tails.values() for m in tail])  # one per level
        below = {
            b["id"]: (tails[b["id"]][-1]["seq"] if tails.get(b["id"]) else int(b["last_seq"] or 0) + 1) for b in found
        }
        stats = _branch_stats(c, v, found, below, view)
        titles = _own_titles(c, found)
        frontier = []
        for b in found:
            at = stats[b["id"]]
            depth = _depth(b)
            rows = _timeline_rows(c, v, tails.get(b["id"], []), b["id"], depth)
            rows.reverse()
            total += len(rows)
            frontier += [r["id"] for r in rows if not r.get("hidden")]
            out[b["parent_message_id"]] = {
                "sub_thread": {
                    "id": b["id"],
                    "title": titles[b["id"]],
                    "count": at["count"],
                    "last_seq": b["last_seq"],
                    "last_read_seq": b["mark"],
                    "unread": at["unread"],
                    "more": at["older"],
                },
                "more": _more_row(b["id"], depth, at["older"], below[b["id"]], at["unseen"]) if at["older"] else None,
                "rows": rows,
            }
        level += 1
    return out


def _open_subtree(c, v, row):
    """The ids of `row` and the open threads under it (not archived, not closed) the viewer reads."""
    path = str(row.get("path") or f"/{row['id']}/")
    ids = [row["id"]] + [
        r[0]
        for r in c.execute(
            "SELECT id FROM conversations WHERE root_id=? AND id<>? AND substr(path, 1, ?)=? AND archived_at IS NULL "
            "AND closed_at IS NULL",
            (row.get("root_id") or row["id"], row["id"], len(path), path),
        )
    ]
    allowed = readable_ids(c, v, ids[1:])
    return [i for i in ids if i == row["id"] or i in allowed]


def session_sql(places, session=None, comments=False, m="messages"):
    """(SQL, args) that keep one view of a task's thread among messages `m` in `places`: `session`, one agent's
    session (its stamped messages and those that @mention it, by the mention's delivery); `comments`, the comments
    (unstamped, with each stamped answer to one). ("", ()) for neither."""
    if session:
        marks = ",".join("?" * len(places))
        return (
            f" AND ({m}.session_agent_id=? OR {m}.id IN (SELECT message_id FROM message_deliveries WHERE "
            f"thread_id IN ({marks}) AND recipient=? AND reason='mention'))",
            (session, *places, session),
        )
    if comments:
        return (
            f" AND ({m}.session_agent_id IS NULL OR EXISTS (SELECT 1 FROM messages p WHERE p.id={m}.in_reply_to "
            "AND p.session_agent_id IS NULL))",
            (),
        )
    return "", ()


def timeline(c, v, thread_id, *, cursor=None, limit=50, max_bytes=None, flat=False, session=None, comments=False):
    """A thread in tree order, newest page first: `cursor` and `limit` page its own messages, and each is followed by its
    sub-thread's messages, recursively, each with its `depth`. A long branch shows its latest messages under a
    `collapsed` row ("N more", with the cursor that reads the rest). Every row passes the per-message check: hidden
    messages are one quiet row, and carriers never show. A page always ends on a whole message and its branch; a first
    message whose branch alone is over the byte cap keeps its summary and an "N more" row in the branch's place.

    `flat`: the thread and its whole readable open subtree in time order, every message at depth 0, paged by the same
    cursor (a seq) and caps, with `read_marks` for the root and each thread a message on the page is in. Each shown
    message has `reply_to` (reply_quotes) in both modes; the first page also has `bot_status` (thread_bot_status).

    On a task's thread, `session` (an agent) pages only that agent's session and `comments` only the comments
    (`session_sql`)."""
    from . import task_privacy

    v = viewer(None, v)
    row = require(c, v, thread_id)
    limit = max(1, min(int(limit or 50), MAX_PAGE))
    max_bytes = min(int(max_bytes or MAX_PAGE_BYTES), MAX_PAGE_BYTES)
    below = int(cursor) if cursor not in (None, "") else (1 << 62)
    bot = task_privacy.chat_peer(c, v, row)
    # An old reader of a migrated Home opens only its root, for the history they read: there is no branch for them.
    old_only = legacy_reader_only(c, v, row)
    only_old = " AND legacy_audience IS NOT NULL" if old_only else ""
    places = _open_subtree(c, v, row) if flat and not old_only else [row["id"]]
    if session:
        session = H.resolve_actor(c, session)
        if not str(session or "").startswith("bot:") or v.known(c).unseen_of([session]):
            raise Problem("validation", "No agent by that name", 422)  # the same answer whether or not it exists
    view_sql, view_args = session_sql(places, session, comments)
    rows = [
        dict(r)
        for r in c.execute(
            f"SELECT * FROM messages WHERE conversation_id IN ({','.join('?' * len(places))}) "
            f"AND seq IS NOT NULL AND seq<?{only_old}{view_sql} ORDER BY seq DESC LIMIT ?",
            (*places, below, *view_args, limit + 1),
        )
    ]
    more = len(rows) > limit
    if flat:
        tops = _timeline_rows(c, v, rows[:limit], None, 0)
        branches = {}
    else:
        tops = _timeline_rows(c, v, rows[:limit], row["id"], _depth(row))
        branches = {} if old_only else _branches(c, v, tops, (session, comments))
    every = tops + [r for b in branches.values() for r in b["rows"]]
    shown = [r["id"] for r in every if not r.get("hidden")]
    marks = reactions(c, shown)
    quotes = reply_quotes(c, v, every)
    routes = routed(c, shown)
    known = v.known(c)
    from . import rule_breaks

    ruled = rule_breaks.for_messages(c, v.auth, v.who, shown)

    def block(item):
        if item["id"] in marks and not item.get("deleted"):
            item["reactions"] = known.reactions(marks[item["id"]], item["thread_id"])
        if not item.get("hidden") and "seq" in item:
            item["reply_to"] = quotes.get(item["id"])
            item["routed"] = routes.get(item["id"])
            if item["id"] in ruled and not item.get("deleted"):
                item["rule_breaks"] = ruled[item["id"]]  # a Warn rule's question on it (backend/rule_breaks.py)
        found = branches.get(item["id"])
        if not found:
            return [item]
        item["sub_thread"] = found["sub_thread"]
        return [
            item,
            *([found["more"]] if found["more"] else []),
            *(r for child in found["rows"] for r in block(child)),
        ]

    pages, size = [], 0
    for item in tops:
        rows_of = block(item)
        bytes_of = sum(len(json.dumps(r, default=str)) for r in rows_of)
        if pages and size + bytes_of > max_bytes:
            more = True
            break
        if bytes_of > max_bytes and len(rows_of) > 1:
            st = item["sub_thread"]
            rows_of = [
                item,
                _more_row(
                    st["id"],
                    rows_of[1]["depth"],
                    st["count"],
                    int(st["last_seq"] or 0) + 1,
                    st["unread"] > 0,  # its unread count, of what this view keeps (`_branch_stats`)
                ),
            ]
            bytes_of = sum(len(json.dumps(r, default=str)) for r in rows_of)
        size += bytes_of
        pages.append(rows_of)
    next_cursor = pages[-1][0]["seq"] if more and pages else None
    activity = []
    if bot:
        activity, cutoff = task_privacy.chat_activity(c, v, bot, next_cursor or 0, below)
        if cutoff is not None:
            pages = [block_rows for block_rows in pages if block_rows[0]["seq"] >= cutoff]
            next_cursor = cutoff
    out = {
        "thread": {**view(c, v, row), **_earlier(c, v, row)},
        "breadcrumb": breadcrumb(c, v, row),
        "messages": [r for rows_of in reversed(pages) for r in rows_of],
        "next_cursor": next_cursor,
    }
    if activity:
        out["task_activity"] = activity
    if flat:
        out["read_marks"] = read_marks(c, v, [row["id"], *(r.get("thread_id") for r in out["messages"])])
    if cursor in (None, ""):
        from . import thread_bot_status

        out["bot_status_version"] = thread_bot_status.version(c, row)
        out["bot_status"] = thread_bot_status.status(c, v, row)
    return out


def read_marks(c, v, thread_ids):
    """{thread id: the viewer's last_read_seq} for each of these threads, 0 where they have read nothing: a flat page
    has no sub_thread summaries, so each message is read against its own thread's mark from here."""
    ids = list(dict.fromkeys(t for t in thread_ids if t))
    if not ids:
        return {}
    got = {
        r[0]: int(r[1] or 0)
        for r in c.execute(
            f"SELECT thread_id, last_read_seq FROM thread_followers WHERE actor=? AND thread_id IN ({','.join('?' * len(ids))})",
            (v.actor, *ids),
        )
    }
    return {t: got.get(t, 0) for t in ids}


def _attention_roots(c, v):
    """{root id: extra row fields}: the roots of what waits on the viewer in Needs attention (thread_attention: open
    mentions and asks, unread DMs, held messages), and every root they are in whose bots' wakes the loop guard holds
    (`capped`): a person's post there lets them go. `new_at` says where the oldest item is, when a sub-thread holds it.
    `mentioned` marks a root with an open @ of the viewer (open_mentions): Needs you lists no @, so a task's thread with
    one is listed in Threads (#4762)."""
    from . import thread_attention

    roots = {}
    items = list(thread_attention.items(c, None, v, with_capped=False))
    capped_rows = list(capped(c, v))
    # Each item's thread and each capped root, read together (one query a chunk), not one read per item.
    found, _ = read_threads(
        c,
        v,
        [item.get("conversation_id") or item.get("thread_id") for item in items]
        + [row["root_id"] for row in capped_rows],
    )
    for item in items:
        place = item.get("conversation_id") or item.get("thread_id")
        thread = found.get(place) if place else None
        if thread is not None:
            root = thread.get("root_id") or thread["id"]
            roots.setdefault(root, {}).setdefault(
                "new_at",
                None if thread["id"] == root else {"thread_id": thread["id"], "message_id": item.get("message_id")},
            )
            if item.get("kind") == "thread_mention":
                roots[root]["mentioned"] = True
    for row in capped_rows:
        root = found.get(row["root_id"])
        if root is not None and _involved(c, v, root):
            roots.setdefault(root["id"], {}).update(capped=row["count"], capped_since=row["oldest"])
    return roots


def _history_only_roots(c, v):
    """The migrated Homes this viewer reads only as an old reader (legacy_reader_only): nothing new in them may rank or
    date a row of theirs."""
    if not v.is_person:
        return []
    return sorted({root for root, _ in _legacy_homes(c).values() if legacy_reader_only(c, v, {"id": root})})


def bot_dm_unread(c, v):
    """{bot actor: unread count}: the viewer's DMs with one bot and no one else that have unread for them. These DMs are
    not Needs attention (thread_attention): the Team chart shows each count on its bot, whose page holds the DM."""
    return {a: n for a, n in one_dm_unread(c, v).items() if a.startswith("bot:")}


def person_dm_unread(c, v):
    """{human actor: unread count}: the viewer's open DMs with one person and no one else that have unread for them."""
    return {a: n for a, n in one_dm_unread(c, v).items() if a.startswith("human:")}


def one_dm_unread(c, v, *, pairs=None, summaries=None):
    """{actor: unread count} over the viewer's open, followed, unmuted DMs with exactly one other teammate (a person or a
    bot), each summed over its subtree. A person's only: a bot has no DM list."""
    v = viewer(None, v)
    if not v.is_person:
        return {}
    pairs = _one_dm_pairs(c, v) if pairs is None else pairs
    summaries = subtree_summaries(c, v, list(pairs)) if summaries is None else summaries
    out = {}
    for thread_id, actor in pairs.items():
        summary = summaries.get(thread_id) or {}
        if summary.get("unread"):
            out[actor] = out.get(actor, 0) + summary["unread"]
    return out


def _one_dm_pairs(c, v):
    """{root id: other actor} for the one-teammate DMs: lists batch their summaries with the roots they show."""
    if not v.is_person:
        return {}
    # The audience `audience_of` gives each row, in SQL: a task's room has none stored, and a person who follows
    # thousands of tasks read every one of their rooms here only to drop it below (6,401 of 6,453 on TIDY, Nov 19).
    ids = [
        r[0]
        for r in c.execute(
            "SELECT cv.id FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id WHERE f.actor=? "
            "AND f.following=1 AND f.notify<>'muted' AND cv.parent_id IS NULL AND cv.closed_at IS NULL "
            f"AND cv.archived_at IS NULL AND (CASE WHEN COALESCE(cv.audience,'')='' THEN {_derived_audience('cv')} "
            "ELSE cv.audience END) IN ('personal','participants')",
            (v.actor,),
        )
    ]
    # Every such DM, read or not: what is unread may be in a sub-thread, which the subtree's summary counts.
    pairs = {}
    rows, members = read_threads(c, v, ids)
    for thread_id in ids:
        root = rows.get(thread_id)
        if root is None or audience_of(root) not in ("personal", "participants") or not thread_readable(c, v, root):
            continue
        others = [a for a in _dm_members(c, root, rows=members[thread_id]) if a != v.actor]
        if len(others) == 1:
            pairs[thread_id] = others[0]
    return pairs


def _dm_counts(c, v, cursor, *, pairs=None, summaries=None):
    """The sidebar's first page counts unread in each one-teammate DM: `bot_dms` by bot, `person_dms` by person."""
    if cursor:
        return {"bot_dms": {}, "person_dms": {}}
    found = one_dm_unread(c, v, pairs=pairs, summaries=summaries)
    return {
        "bot_dms": {a: n for a, n in found.items() if a.startswith("bot:")},
        "person_dms": {a: n for a, n in found.items() if a.startswith("human:")},
    }


# A list the cursor has finished; `next_cursor` is the threads' position, "|", the DMs' position.
_SIDEBAR_DONE = "-"


def _sidebar_positions(cursor):
    """(threads, DMs), each None to start, _SIDEBAR_DONE when finished or (rank, seq, id). A cursor from before the lists
    were paged apart holds one position, and both lists rank by the same order, so it stands for each."""
    if not cursor:
        return None, None
    parts = str(cursor).split("|")
    if len(parts) == 1:
        parts *= 2
    if len(parts) != 2:
        raise Problem("cursor", "Unknown cursor", 422)
    out = []
    for part in parts:
        if part == _SIDEBAR_DONE:
            out.append(part)
            continue
        try:
            at_place, at_seq, at_id = part.split(":", 2)
            out.append((int(at_place), int(at_seq), at_id))
        except ValueError:
            raise Problem("cursor", "Unknown cursor", 422) from None
    return tuple(out)


SIDEBAR_SORTS = ("important", "recent")


def _prefetch_members(c, v, ids):
    """{thread id: whether the viewer is a member} for `ids`, in one query a chunk. A sidebar page reads it here, so each
    of its rows does not ask again (`_is_member`)."""
    ids = list(ids)
    names = v.member_names(c)
    values = read_cache.cache(c)
    memo = values.setdefault(("thread_members", tuple(names)), {}) if values is not None else {}
    missing = [i for i in dict.fromkeys(ids) if i not in memo]
    found = set()
    for part in H.chunks(missing):
        found.update(
            r[0]
            for r in c.execute(
                "SELECT DISTINCT thread_id FROM thread_members WHERE thread_id IN (%s) AND actor IN (%s)"
                % (",".join("?" * len(part)), ",".join("?" * len(names))),
                (*part, *names),
            )
        )
    memo.update({thread_id: thread_id in found for thread_id in missing})
    return {thread_id: memo[thread_id] for thread_id in ids}


def prime_members(c, who, conversation_ids, *, roots=None):
    """Seed `_is_member` for the rooms these conversations sit in (each one's root), in one query a chunk, for the
    checks that follow in this snapshot. A check builds its own Viewer (`conversation`), so the page's rows cannot
    share `_prefetch_members`' dict; the seeded rows are the same rows `_is_member` reads."""
    if read_cache.cache(c) is None:
        return
    v = viewer(None, who)
    ids = list(dict.fromkeys(i for i in conversation_ids if i))
    # A batch that already holds the conversation rows also knows their roots; do not read their ids again.
    if roots is None:
        roots = set()
        for part in H.chunks(ids):
            for r in c.execute(
                "SELECT id,root_id FROM conversations WHERE id IN (%s)" % ",".join("?" * len(part)), part
            ):
                roots.add(r["root_id"] or r["id"])
    names = v.member_names(c)
    member = _prefetch_members(c, v, sorted(roots))
    read_cache.prime(c, _member_sql(names), {(tid, *names): (1,) if yes else None for tid, yes in member.items()})


def _member_rows(c, v, ids):
    """{thread id: its member actors} for `ids`, one query a chunk for those this request has not read yet: the sidebar's
    DM checks (read_threads) and its DM titles (dm_with) share one read. Kept on the Viewer, which lives one request."""
    memo = v._member_rows if isinstance(v, Viewer) else {}
    missing = [i for i in dict.fromkeys(ids) if i not in memo]
    for i in missing:
        memo[i] = []
    for part in H.chunks(missing):
        for r in c.execute(
            "SELECT thread_id, actor FROM thread_members WHERE thread_id IN (%s)" % ",".join("?" * len(part)), part
        ):
            memo[r["thread_id"]].append(r["actor"])
    return {i: list(memo[i]) for i in ids}


def read_threads(c, who, ids):
    """({conversation id: row}, {conversation id: its member actors}) for these conversations, each read in one query a
    chunk: the rows as `thread_row` reads them, and the member rows `_dm_members` takes. A caller that checks each of
    them (readable, _dm_members with `rows=`) reads none of them again in this snapshot; the viewer's membership is
    seeded by prime_members, so the readable checks take no statement either. Only reads: each check still decides."""
    ids = list(dict.fromkeys(i for i in ids if i))
    rows, members = {}, {i: [] for i in ids}
    # The snapshot's conversation rows (H.conversation_rows): Home's Needs you, its unread card and the rail ask for
    # the same rooms, so each is read once a request, not once a caller.
    for cid, r in H.conversation_rows(c, ids).items():
        rows[cid] = thread_row(c, dict(r))
    members.update(_member_rows(c, who, list(rows)))
    prime_members(c, who, list(rows), roots={r.get("root_id") or r["id"] for r in rows.values()})
    return rows, members


def _followers_of(c, v, ids):
    """{thread id: the viewer's follower row} for `ids`, in one query a chunk; a thread the viewer does not follow has
    none. `view` reads a page's rows from here."""
    out = {}
    for part in H.chunks(list(ids)):
        for r in c.execute(
            "SELECT thread_id, following, notify, last_read_seq, reason FROM thread_followers WHERE actor=? "
            "AND thread_id IN (%s)" % ",".join("?" * len(part)),
            (v.actor, *part),
        ):
            out[r["thread_id"]] = dict(r)
    return out


def sidebar(c, v, *, cursor=None, limit=50, sort=None):
    """The roots the viewer follows or belongs to, and the public ones, ranked before they are paged (spec §1): what
    needs their attention first, then what is unread for them, then the rest, each newest activity first. Following a
    sub-thread lists its root. A root row speaks for its whole subtree, for this viewer (`subtree_summaries`), and a
    sub-thread is never a row of its own. `threads` and `dms` are ranked and paged apart, up to `limit` rows each, so
    someone with many threads still gets their DMs: one query each, whatever the page holds. A task's thread is listed
    only while it has unread for the viewer (its parties and posters are no reason), so task threads never crowd out
    the rest. `attention` is the page's rows with an open Needs attention item. `cursor` is the `next_cursor` of the
    page before, read with the same `sort`.

    `sort` picks the order after Needs attention: "recent" is newest activity first; "important" is each root's level
    (backend/thread_rank.py) highest first, then newest first, and leaves out noise (level 1 or lower, or a task's thread
    noise by rule); without it, unread first, then the rest. Every row has its `importance`. The page's per-row reads
    (membership, the viewer's follower row) are read once for all its rows. The first page also has `bot_dms`, the
    unread in each one-bot DM (bot_dm_unread), which is not Needs attention."""
    if sort is not None and sort not in SIDEBAR_SORTS:
        raise Problem("sort", "sort is important or recent", 422)
    v = viewer(None, v)
    v._members = {}
    try:
        return _sidebar_page(c, v, cursor, limit, sort)
    finally:
        v._members = None


def unread_terms(c, v):
    """(by a person, to the viewer): SQL over a root `r`, with the viewer's actor as `:me`, true when its open subtree
    may hold something unread for them. unread_message_sql's two halves, each by its own index: a person's message past
    the mark, or a delivery still open for the viewer. A list leaves out every thread with neither; subtree_summaries
    then counts."""
    subtree, mark = _SUBTREE.format(me=":me"), _subtree_mark(c, v)
    by_person = (
        f"EXISTS (SELECT 1 FROM {subtree}JOIN messages m INDEXED BY messages_thread_human ON "
        f"m.conversation_id=s.id AND m.seq>{mark} WHERE s.root_id=r.id AND {_SUBTREE_OPEN} "
        f"AND s.last_unread_seq>{mark} AND m.sender_id LIKE 'human:%' AND m.sender_id<>:me "
        "AND m.deleted_at IS NULL)"
    )
    return by_person, f"r.id IN ({_to_viewer_roots(c, v)})"


def _to_viewer_roots(c, v):
    """SQL, with the viewer's actor as `:me`: the roots holding a delivery still open for them past their mark
    (unread_terms' second half)."""
    mark = _subtree_mark(c, v)
    # The reader's open deliveries first, whatever the statistics say: their index is a few rows a reader, where
    # starting from the threads would scan every delivery once a thread.
    return (
        "SELECT s.root_id FROM message_deliveries d INDEXED BY message_deliveries_waiting "
        "CROSS JOIN messages m ON m.id=d.message_id "
        "CROSS JOIN conversations s ON s.id=d.thread_id LEFT JOIN thread_followers f ON f.thread_id=s.id "
        "AND f.actor=d.recipient WHERE d.recipient=:me AND d.state IN ('pending','delivered','capped','held') "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} "
        f"AND {_SUBTREE_OPEN} AND m.seq>{mark} AND m.sender_id<>:me AND m.deleted_at IS NULL"
    )


def maybe_unread_roots(c, v):
    """The roots unread_terms can hold true for, and some more: a root with a delivery still open for the viewer
    (its second half, exactly), or with an open thread whose `last_unread_seq` is past the viewer's mark in it (what
    the first half asks of a thread before it seeks a person's message there). A list that names these ids first reads
    a few hundred roots by id, not every root, and loses none unread_terms admits. The threads come from the index of
    those with something unread at all (migration 20261120004800_unread_threads): the mark is never below 0."""
    v = viewer(None, v)
    # Two statements, not a UNION: SQLite plans the UNION's deliveries half worse than the same query alone.
    unread = c.execute(
        f"SELECT s.root_id FROM conversations s INDEXED BY conversations_unread_threads LEFT JOIN thread_followers f "
        f"ON f.thread_id=s.id AND f.actor=:me WHERE {_SUBTREE_OPEN} AND s.last_unread_seq>0 "
        f"AND s.last_unread_seq>{_subtree_mark(c, v)} AND s.root_id IS NOT NULL",
        {"me": v.actor},
    )
    roots = {row[0] for row in unread}
    roots.update(row[0] for row in c.execute(_to_viewer_roots(c, v), {"me": v.actor}) if row[0] is not None)
    return sorted(roots)


def _sidebar_page(c, v, cursor, limit, sort):
    limit = max(1, min(int(limit or 50), MAX_PAGE))
    readable = readable_sql(c, v, "r")
    names = v.member_names(c)
    needing = _attention_roots(c, v)
    history = _history_only_roots(c, v)
    args = {
        "me": v.actor,
        "needing": json.dumps(sorted(needing)),
        "mentioned": json.dumps(sorted(root for root, extra in needing.items() if extra.get("mentioned"))),
        "history": json.dumps(history),
        "fetch": limit * 3,
        **{f"name{i}": name for i, name in enumerate(names)},
    }
    marks = ",".join(f":name{i}" for i in range(len(names)))
    is_needing = "r.id IN (SELECT value FROM json_each(:needing))"
    is_history = "r.id IN (SELECT value FROM json_each(:history))"
    activity = (
        f"COALESCE(CASE WHEN {is_history} THEN (SELECT MAX(h.seq) FROM messages h WHERE h.conversation_id=r.id "
        f"AND h.legacy_audience IS NOT NULL) ELSE (SELECT MAX(s.last_seq) FROM conversations s "
        f"WHERE s.root_id=r.id AND {_SUBTREE_OPEN}) END,0)"
    )
    by_person, to_viewer = unread_terms(c, v)
    place = f"CASE WHEN {is_needing} THEN 0 WHEN NOT {is_history} AND ({by_person} OR {to_viewer}) THEN 1 ELSE 2 END"
    from . import thread_rank

    # Someone who reads only a migrated Home's old history gets the middle level for it: its level comes from all of it.
    importance = f"(CASE WHEN {is_history} THEN {thread_rank.DEFAULT} ELSE {thread_rank.importance_sql('r')} END)"
    # The order a page is ranked and paged by, ascending: Needs attention (0) first, then by `sort`.
    rank = {
        None: "place",
        "recent": f"CASE WHEN {is_needing} THEN 0 ELSE 1 END",
        "important": f"CASE WHEN {is_needing} THEN 0 ELSE {thread_rank.LEVELS + 1}-importance END",
    }[sort]
    # A task's thread lists only while it has unread for the viewer, or an open @ of them (read or not, until they reply:
    # Needs you lists no @, #4762): its parties (maker, requester, owner) and anyone who posted in it are no reason on
    # their own. The full Threads page, the Tasks page and search still show it.
    is_task = f"COALESCE(r.audience,{_derived_audience('r')})='task'"
    is_mentioned = "r.id IN (SELECT value FROM json_each(:mentioned))"
    where = [
        "r.parent_id IS NULL",
        "r.archived_at IS NULL",
        "r.closed_at IS NULL",
        f"(NOT {is_task} OR {by_person} OR {to_viewer} OR {is_mentioned})",
        f"(r.audience IN ('company','team') OR r.owner_id=:me OR {is_needing} OR EXISTS (SELECT 1 FROM "
        f"thread_members m WHERE m.thread_id=r.id AND m.actor IN ({marks})) OR r.id IN (SELECT s.root_id FROM "
        f"thread_followers f JOIN conversations s ON s.id=f.thread_id WHERE f.actor=:me AND f.following=1 "
        f"AND {_SUBTREE_OPEN} AND s.root_id IS NOT NULL) OR EXISTS (SELECT 1 FROM "
        f"{_PARTICIPANTS.format(r='r')} WHERE value=:me))",
        readable,
    ]
    if sort == "important":
        where.append(f"({is_needing} OR {importance}>{thread_rank.NOISE})")
    positions = _sidebar_positions(cursor)
    is_dm = f"COALESCE(r.audience,{_derived_audience('r')}) IN ('personal','participants')"

    def section(test, position):
        """One list's rows, ranked and paged by its own position, and whether more follow."""
        if position == _SIDEBAR_DONE:
            return [], False
        after, at = "", {}
        if position:
            at_place, at_seq, at_id = position
            at = {"at_place": at_place, "at_seq": at_seq, "at_id": at_id}
            after = (
                "WHERE rank>:at_place OR (rank=:at_place AND (activity<:at_seq OR (activity=:at_seq AND id<:at_id))) "
            )
        sql = (
            f"SELECT * FROM (SELECT r.*, {rank} AS rank FROM (SELECT r.*, {activity} AS activity, {place} AS place, "
            f"{importance} AS importance FROM conversations r WHERE "
            + " AND ".join([*where, test])
            + f") r) {after}ORDER BY rank, activity DESC, id DESC LIMIT :fetch"
        )
        found = [dict(r) for r in c.execute(sql, {**args, **at})]
        v._members.update(_prefetch_members(c, v, [r["id"] for r in found]))
        # A task's thread is read only while it has unread for the viewer, and each readable check reads its task
        # (denial -> _task_readable -> the task and its tags): the page's tasks are read together, once.
        H.prime_tasks(c, {r["task_id"] for r in found if r.get("task_id")})
        rows = []
        for r in found:
            if not thread_readable(c, v, r):
                continue
            if len(rows) >= limit:
                return rows, True
            rows.append(r)
        return rows, False

    listed = [section(f"NOT {is_dm}", positions[0]), section(is_dm, positions[1])]
    every = [r for rows, _ in listed for r in rows]
    pairs = _one_dm_pairs(c, v) if not cursor else {}
    summaries = subtree_summaries(c, v, list(dict.fromkeys([r["id"] for r in every] + list(pairs))))
    followers = _followers_of(c, v, [r["id"] for r in every])
    dms = dm_with(c, v, every)
    pins = pin_rows(c, v.actor, [r["id"] for r in every])
    calls = live_calls(c, [r["id"] for r in every])
    _prime_names(c, v, every)  # each row's name (view -> _name) then reads none

    def items_of(rows, more):
        """Each row as its list shows it, up to half a page's bytes, so a long list leaves the other room; and its next
        position."""
        found, budget = [], MAX_PAGE_BYTES // 2
        for r in rows:
            summary = summaries.get(r["id"]) or {"unread": 0, "activity": False}
            item = view(
                c,
                v,
                r,
                summary=summary,
                dm=dms.get(r["id"]),
                follower=followers.get(r["id"], {}),
                pins=pins,
                calls=calls,
            )
            item["activity_seq"] = r["activity"]
            item["importance"] = r["importance"]
            if needing.get(r["id"], {}).get("new_at"):
                item["new_at"] = needing[r["id"]]["new_at"]
            if r["id"] not in history and summary.get("last_message_at"):
                item["last_message_at"] = summary["last_message_at"]
            budget -= len(json.dumps(item, default=str))
            if budget < 0:
                more = True
                break
            found.append((r, item))
        tail = found[-1] if found else None
        return found, f"{tail[0]['rank']}:{tail[1]['activity_seq']}:{tail[1]['id']}" if more and tail else _SIDEBAR_DONE

    (threads_found, threads_next), (dms_found, dms_next) = items_of(*listed[0]), items_of(*listed[1])
    attention = sorted(
        ((r, item) for r, item in threads_found + dms_found if r["place"] == 0),
        key=lambda pair: (pair[1]["activity_seq"], pair[1]["id"]),
        reverse=True,
    )
    return {
        "attention": [{**needing[r["id"]], **item} for r, item in attention],
        "threads": [item for _, item in threads_found],
        "dms": [item for _, item in dms_found],
        **_dm_counts(c, v, cursor, pairs=pairs, summaries=summaries),
        "next_cursor": None if threads_next == dms_next == _SIDEBAR_DONE else f"{threads_next}|{dms_next}",
    }


# ----------------------------------------------------------------------------- outside destinations (other tracks)
def add_outside_delivery(c, thread_id, recipient, *, added_by=H.TICO_ACTOR):
    """Link an outside destination (`slack:<channel>`) to a thread: every later message gets a
    delivery for it."""
    if not str(recipient).startswith("slack:"):
        raise Problem("recipient", "An outside destination is slack:<channel>", 422)
    row = thread_row(c, thread_id)
    if row is None:
        raise Problem("not_found", "Thread not found", 404)
    root = root_of(c, row)
    if audience_of(root) == "entity":
        raise Problem("audience", "An outside inbox thread cannot be bridged to Slack", 422)
    refuse_while_private_call(c, root)
    now = _now()
    c.execute(
        "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
        "VALUES(?,?,?,'member',?,?,?)",
        (_new_id(), row["id"], recipient, added_by, now, now),
    )
    _event(c, added_by, "thread.outside_linked", row["id"], {"recipient": recipient})
    return {"thread_id": row["id"], "recipient": recipient}


def remove_outside_member(c, principal, thread_id, actor):
    """Take an outside destination (`slack:<channel>`) off a thread: its member row goes and its
    unsent deliveries become `moot`. One check: Manage on the thread, or an admin (who runs the bridges); a system
    write (an actor string) is Tico's only. Idempotent: a destination not linked returns removed False."""
    who, v = _actor_of(principal)
    recipient = str(actor or "")
    if not recipient.startswith(DELIVERY_PREFIXES):
        raise Problem("recipient", "An outside destination is slack:<channel>", 422)
    if v is not None:
        row = require(c, v, thread_id)
        if not (can_manage(c, v, row) or (v.is_person and v.admin(c))):
            raise Problem("forbidden", "Only someone who manages this thread, or an admin, can do that", 403)
    else:
        if who != H.TICO_ACTOR:
            raise Problem("forbidden", "Only Tico itself changes a thread's outside links without a viewer", 403)
        row = thread_row(c, thread_id)
        if row is None:
            raise Problem("not_found", "Thread not found", 404)
    gone = c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor=?", (row["id"], recipient)).rowcount
    if gone:
        c.execute(
            "UPDATE message_deliveries SET state='moot', updated_at=? WHERE thread_id=? AND recipient=? "
            "AND state='pending'",
            (_now(), row["id"], recipient),
        )
        _event(c, who, "thread.outside_removed", row["id"], {"recipient": recipient})
        _audit(c, who, "thread:" + row["id"], {"outside_member": recipient}, None)
    return {"thread_id": row["id"], "recipient": recipient, "removed": bool(gone)}


def outside_due(c, prefix, limit=50):
    """Outside deliveries due to send for one destination kind, oldest first."""
    if prefix not in DELIVERY_PREFIXES and prefix + ":" not in DELIVERY_PREFIXES:
        raise Problem("recipient", "slack:", 422)
    prefix = prefix if prefix.endswith(":") else prefix + ":"
    rows = c.execute(
        "SELECT d.*, m.body, m.sender_id, m.origin_id, m.deleted_at, m.conversation_id "
        "FROM message_deliveries d JOIN messages m ON m.id=d.message_id WHERE d.recipient LIKE ? "
        "AND d.state='pending' AND (d.next_attempt_at IS NULL OR d.next_attempt_at<=?) "
        "ORDER BY d.created_at LIMIT ?",
        (prefix + "%", _now(), max(1, min(int(limit), 500))),
    ).fetchall()
    return [dict(r) for r in rows]


def settle_delivery(c, delivery_id, state, error=None):
    if state not in STATES:
        raise Problem("state", "Unknown delivery state", 422)
    now = _now()
    c.execute(
        "UPDATE message_deliveries SET state=?, error=?, attempts=attempts+1, updated_at=?, "
        "delivered_at=CASE WHEN ?='delivered' THEN ? ELSE delivered_at END WHERE id=?",
        (state, error, now, state, now, delivery_id),
    )
    return {"id": delivery_id, "state": state}


# ----------------------------------------------------------------------------- a migrated Home's earlier messages
def _earlier(c, v, row):
    """`{"earlier": {"count": n}}` for a manager of a bot on its Home's root while shared-room history is still closed:
    what the control to open it needs, whether or not this manager already reads that history. Nobody else gets a count."""
    found = legacy_home(c, row["id"]) if row["id"] == (row.get("root_id") or row["id"]) else None
    owner = str((found or {}).get("owner_id") or "")
    if not owner.startswith("bot:") or not v.is_person:
        return {}
    from . import teammate_access

    if not teammate_access.can(c, v.who, "manage", owner, auth=v.auth):
        return {}
    count = c.execute(
        "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND legacy_audience IS NOT NULL", (row["id"],)
    ).fetchone()[0]
    return {"earlier": {"count": count}} if count else {}


def open_earlier_messages(c, principal, slug):
    """A manager of the bot opens its Home's earlier (shared-room) messages to the Home's Read audience."""
    actor, v = _actor_of(principal)
    owner = "bot:" + H.actor_id("bot:" + str(slug))
    if v is not None:
        from . import teammate_access

        if not teammate_access.can(c, v.who, "manage", owner, auth=v.auth):
            raise Problem("forbidden", "Only whoever manages this bot opens its earlier messages", 403)
    n = c.execute("UPDATE messages SET legacy_audience=NULL WHERE legacy_audience=?", ("shared:" + str(slug),)).rowcount
    _event(c, actor, "thread.earlier_opened", owner, {"messages": n})
    _audit(c, actor, "home:" + owner, {"legacy_audience": "shared:" + str(slug)}, {"legacy_audience": None})
    return {"home": owner, "messages": n}


# ----------------------------------------------------------------------------- sessions (contract §8)
def audience_class(conv, message=None):
    """`private` for a members, personal, participants or meeting thread, or a legacy-audience input; else
    `public`. The runner keys a turn's session on it (clients/sessions.py)."""
    if not conv:
        return "public"
    if audience_of(conv) in PRIVATE_AUDIENCES:
        return "private"
    if message and message.get("legacy_audience"):
        return "private"
    return "public"


# A reader with no standing of its own: what it may read, every reader of the thread may.
_NO_STANDING = "bot:~audience"


def _narrower_than_thread(c, message):
    if message.get("legacy_audience"):
        return True
    if not message.get("restricted"):
        return False
    from . import task_privacy

    refs = H._json(message.get("refs"), {}) or {}
    if isinstance(refs, dict) and refs.get("carries"):
        source = c.execute("SELECT * FROM messages WHERE id=?", (refs["carries"],)).fetchone()
        if source and source["legacy_audience"]:
            return True
    return not task_privacy.message_readable(c, _NO_STANDING, message, current=True)


def message_narrower(c, message):
    """Whether some reader of a message's thread may not read it, by its row as stored. A reply is flagged `restricted`
    for its `turn_id` alone; this asks what it draws on, so an ordinary one is not narrower."""
    row = c.execute("SELECT * FROM messages WHERE id=?", ((message or {}).get("id"),)).fetchone()
    return bool(row) and _narrower_than_thread(c, dict(row))


def mark_narrower(c, history):
    """Flag the messages of a public turn's page that some reader of the thread may not read (`audience_limited`): history
    kept for its old readers, or a message tied to a private task or a meeting. A public session is read back into a
    thread everyone there reads, so the runner never gives it these (contract section 8). The page itself stays whole:
    the runner's cursor is a message id on it."""
    if not history:
        return history
    marks = ",".join("?" * len(history))
    rows = {
        r["id"]: dict(r) for r in c.execute(f"SELECT * FROM messages WHERE id IN ({marks})", [m["id"] for m in history])
    }
    for message in history:
        stored = rows.get(message["id"])
        if stored and _narrower_than_thread(c, stored):
            message["audience_limited"] = True
    return history


def private_task_thread(c, conv):
    return bool(conv and conv.get("task_id") and H.task_private(c, H.task(c, conv["task_id"]) or {}))
