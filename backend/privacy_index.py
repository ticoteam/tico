"""Request-local provenance for SQL and fleet reads; no decision is cached across requests.

Unrelated historical blobs are not loaded. Small source maps are loaded only when a
query touches that kind of content, and recursive lookups have bounded LRU caches.
"""

from collections import defaultdict
from functools import cached_property, lru_cache
import re
from types import MappingProxyType

from .store import H, Problem
from . import row_clock
from . import task_privacy as privacy
from .live_privacy import ROOM_PREFIX, Sources as MeetingSources


TASK_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TASK_IDS = re.compile("(?=(" + TASK_ID.pattern + "))")
TAG_KEYED = 256  # distinct tags read by key before one query reads the whole tag history instead (ReadIndex.tag_links)

RUNS_STEP = 256  # ended runs of a bot read at first (BotRuns)


_ROOM_INDEX: list = [None]


def _room_index(task_ids, rooms):
    """(rooms naming a task that does not exist, {task id: its rooms}) for one shared (task ids, room map) pair: the
    request-independent half of `_plain_room`. Kept for the last pair seen, so a request reuses it until a task or a
    room is added or removed (row_clock.refs hands every request the same objects until then)."""
    hit = _ROOM_INDEX[0]
    if hit is not None and hit[0] is task_ids and hit[1] is rooms:
        return hit[2], hit[3]
    unknown, by_task = set(), defaultdict(list)
    for cid, ref in rooms.items():
        tid = H._task_ref(ref)
        if tid:
            if tid in task_ids:
                by_task[tid].append(cid)
            else:
                unknown.add(cid)
    unknown, by_task = frozenset(unknown), MappingProxyType({tid: tuple(cids) for tid, cids in by_task.items()})
    _ROOM_INDEX[0] = (task_ids, rooms, unknown, by_task)
    return unknown, by_task


class BotRuns:
    """One bot's runs by the time they were under way, newest end first and only as far back as a lookup needs.

    A run is under way from `created_at` to `finished_at`, or to `lease_until` while it has no end. The runs with no
    end are read once. Ended runs load in steps down to a floor on `finished_at` (attempts_bot_finished): a run that
    ended before the floor cannot reach a `ts` at or after it, however long it ran. Each step at least doubles what is
    loaded, so all the steps together cost about one read of the bot's history, and a recent page reads a small part."""

    def __init__(self, c, bot):
        self.c, self.bot = c, bot
        # Two reads, not an OR: each is a seek on the index, where the OR reads every run of the bot.
        self.rows = self._read("a.finished_at IS NULL") + self._read("a.finished_at=''")
        self.floor = None  # every ended run is loaded from here on; "" once all are
        self.tree = None

    def _read(self, where, args=()):
        return self.c.execute(
            "SELECT a.id,a.created_at,COALESCE(NULLIF(a.finished_at,''),a.lease_until) AS ended FROM attempts a "
            f"WHERE a.bot_id=? AND {where} AND EXISTS (SELECT 1 FROM jobs j WHERE j.id=a.job_id)",
            (self.bot, *args),
        ).fetchall()

    def _load(self, ts):
        newest = [] if self.floor is None else [self.floor]
        below = " AND a.finished_at<?" if newest else ""
        step = self.c.execute(
            f"SELECT a.finished_at FROM attempts a WHERE a.bot_id=? AND a.finished_at>''{below} "
            "ORDER BY a.finished_at DESC LIMIT 1 OFFSET ?",
            (self.bot, *newest, max(RUNS_STEP, len(self.rows))),
        ).fetchone()
        floor = min(step[0], ts) if step else ""
        # One lower bound: given two, SQLite may seek the lower one and read every older run.
        since, lowest = ("a.finished_at>=?", [floor]) if floor else ("a.finished_at>''", [])
        self.rows += self._read(since + below, (*lowest, *newest))
        self.floor = floor
        self.tree = _run_tree(sorted(self.rows, key=lambda r: r["created_at"]))

    def at(self, ts):
        if self.floor is None or ts < self.floor:
            self._load(ts)
        return _under_way(self.tree, ts)


def _run_tree(rows):
    """An interval tree of `rows`, ordered by start: (run, the latest end below it, earlier starts, later starts)."""
    if not rows:
        return None
    middle = len(rows) // 2
    row = rows[middle]
    left, right = _run_tree(rows[:middle]), _run_tree(rows[middle + 1 :])
    return row, max(row["ended"], left[1] if left else "", right[1] if right else ""), left, right


def _under_way(node, ts):
    if not node or node[1] < ts:
        return
    row, _, left, right = node
    yield from _under_way(left, ts)
    if row["created_at"] <= ts:
        if ts <= row["ended"]:
            yield row["id"]
        yield from _under_way(right, ts)


class ReadIndex:
    def __init__(self, c, who, rooms=False, denials=True):
        """`denials=False` skips working out which private tasks `who` may not read (one check per private task, most
        of the cost here): for a caller that sets `private` and `denied` itself (read_deps.Walk, under the write lock)."""
        privacy.snapshot(c)
        self.c, self.who = c, who
        self.principals = privacy.actor(who)
        self.meetings = MeetingSources(c)
        self.private, self.denied = {}, set()
        if denials:
            # Read private rows by their partial index. Ordinary task identifiers and
            # room references load lazily, without task bodies or room participants.
            self.private = {r["id"]: dict(r) for r in row_clock.parties(c)}
            # Meeting participant grants belong to one task, even when its parties match another task's.
            self.denied = {tid for tid, row in self.private.items() if not privacy.task_readable(c, who, row)}
            from . import counsel

            self.denied.update(counsel.denied_page_copies(c, who))
        self._attachments = self._tags = self._letters = self._meeting_ids = None
        self._trashed_blobs = self._scan_blobs = None
        self._letter_memo = {}
        self._tag_keyed = {}
        self._bot_runs = {}
        # Each instance belongs to one consistent read transaction.
        self.message_sources = lru_cache(maxsize=4096)(self._message_sources)
        self.target_message = lru_cache(maxsize=4096)(lambda mid: H.message(c, mid, include_deleted=True))
        self.attempt_sources = lru_cache(maxsize=4096)(self._attempt_sources)
        self.attempt = lru_cache(maxsize=4096)(self.attempt)
        self.is_attempt = lru_cache(maxsize=16384)(self.is_attempt)
        self.plain_room = lru_cache(maxsize=16384)(self._plain_room)
        # The SQL conversation predicate and message provenance share a decision.
        # Otherwise a count revisits the same room for every row and thrashes the
        # smaller neutral meeting-source cache. This cache dies with the snapshot.
        self.conversation = lru_cache(maxsize=16384)(self.conversation)
        self.direct_message = lru_cache(maxsize=16384)(self._direct_message)
        self.direct_parent = lru_cache(maxsize=4096)(self._direct_parent)
        self.string_sources = lru_cache(maxsize=16384)(self._string_sources)
        # Unescaped JSON cannot name a denied task without its literal id.
        # Noncanonical ids keep the full structured check rather than compiling
        # an alternation that grows with the private-task inventory.
        self.uuid_denied = all(TASK_ID.fullmatch(tid) for tid in self.denied)
        # A caller that checks every room (SQL) finds the few rooms with meeting provenance once. Every other
        # room's meeting set is empty, which reads as allowed, so it needs no lookup per room.
        self.bound_rooms = self.meeting_rooms = None
        if rooms:
            self.bound_rooms = {
                row[0]
                for row in c.execute(
                    "SELECT id FROM conversations WHERE substr(room_key,1,?)=?", (len(ROOM_PREFIX), ROOM_PREFIX)
                )
            }
            self.meeting_rooms = set(self.bound_rooms)
            if c.execute("SELECT 1 FROM live_meeting_turns LIMIT 1").fetchone():
                # The legacy Tico inputs live_privacy.Sources reads room by room, for every room at once. Through the
                # index of the messages that name a meeting turn, as there: the sender index is every Tico message ever.
                self.meeting_rooms.update(
                    row[0]
                    for row in c.execute(
                        "SELECT DISTINCT m.conversation_id FROM messages m INDEXED BY messages_live_meeting_input "
                        "JOIN live_meeting_turns t ON t.id=json_extract(m.refs,'$.live_meeting.turn_id') "
                        "AND t.meeting_id=json_extract(m.refs,'$.live_meeting.meeting_id') "
                        "WHERE json_extract(m.refs,'$.live_meeting.turn_id') IS NOT NULL "
                        "AND m.sender_id=? AND m.recipient_id='bot:'||t.bot",
                        (H.TICO_ACTOR,),
                    )
                )

    def release(self):
        """Drop this snapshot's caches now, once its connection is closed and nothing asks again. Each LRU wraps a bound
        method of this index, a cycle that otherwise holds every cached row and map until the cyclic collector runs."""
        for owner in (self, getattr(self, "meetings", None)):
            if owner is None:
                continue
            for value in list(vars(owner).values()):
                if hasattr(value, "cache_clear"):
                    value.cache_clear()
            vars(owner).clear()

    @cached_property
    def task_ids(self):
        # Provenance validates task existence, even when no private task is denied. Every SQL request and task list
        # used to read the whole tasks table here (SELECT id FROM tasks, 207/h on TIDY). The set is shared between
        # requests until a task is added or removed (backend/row_clock.py).
        return row_clock.refs(self.c)[0]

    @cached_property
    def conversation_tasks(self):
        # Message provenance needs only the task reference, never room content. Shared like task_ids: the whole
        # conversations read (156/h on TIDY, 76-121 ms each) ran once per privacy-checked request.
        return row_clock.refs(self.c)[1]

    def known_task(self, tid):
        return tid in self.task_ids

    def listed_tasks_known(self, refs, *, denied=True):
        """A list-valued `task` or `task_id` is non-empty and every element is text naming an existing task (and, with
        `denied`, not a denied one). Gates.task in backend/sql.py reads a list the same way, so both sides refuse the
        same messages. A scalar is checked by its own path, not here."""
        for key in ("task", "task_id"):
            value = refs.get(key)
            if isinstance(value, list) and not (
                value
                and all(
                    isinstance(tid, str) and self.known_task(tid) and not (denied and tid in self.denied)
                    for tid in value
                )
            ):
                return False
        return True

    def references(self, value):
        ids, pending = set(), [value]
        while pending:
            part = pending.pop()
            if isinstance(part, str):
                ids.update(self.string_sources(part) if len(part) <= 4096 else self._string_sources(part))
            elif isinstance(part, dict):
                pending.extend(part.values())
            elif isinstance(part, (list, tuple)):
                pending.extend(part)
        return ids

    def _string_sources(self, value):
        if value[:1] in ("{", "["):
            parsed = H._json(value, None)
            if isinstance(parsed, (dict, list)):
                return frozenset(self.references(parsed))
        direct = value[5:] if value.startswith("task:") else value
        ids = {direct} if direct in self.private else set()
        # Ordinary strings cannot contain URL task references. Retain both paths
        # without running a regex for every repeated progress label.
        if "#/task/" in value or "/tasks/" in value:
            ids.update(tid for tid in privacy.reference_strings(value) if tid in self.private)
        return frozenset(ids)

    def content(self, value):
        return (
            privacy.page_content_readable(self.c, self.principals, value)
            and (not self.denied or not self.denied.intersection(self.references(value)))
            and self.meetings.readable(self.principals, self.meetings.references(value))
        )

    def conversation(self, cid):
        if self.meeting_rooms is not None and cid not in self.meeting_rooms:
            return True
        return self.meetings.conversation_readable(self.principals, cid)

    def meeting_room(self, cid):
        bound = cid in self.bound_rooms if self.bound_rooms is not None else self.meetings.bound_conversation(cid)
        return bound and self.conversation(cid)

    def unreadable_rooms(self):
        """Rooms whose plain messages a caller may not read: an unreadable meeting room, or a room of a denied or
        unknown task. Small, unlike the rooms themselves. The same answer as `_plain_room` for each room, read from a
        room index shared while the task ids and room map are (row_clock.refs): no Python step per room per request."""
        if self.meeting_rooms is None:
            return {cid for cid in self.conversation_tasks if not self._plain_room(cid)}
        unknown, by_task = _room_index(self.task_ids, self.conversation_tasks)
        out = set(unknown)
        for tid in self.denied:
            out.update(by_task.get(tid, ()))
        out.update(cid for cid in self.meeting_rooms if cid in self.conversation_tasks and not self.conversation(cid))
        return out

    def is_attempt(self, aid):
        """Whether `aid` names a run with a job, by primary key: an event check asks about each event's target, and a
        page of history must not load every run the company ever made to answer it."""
        row = self.c.execute("SELECT 1 FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (aid,)).fetchone()
        return row is not None

    def is_meeting(self, mid):
        """Whether `mid` names a live meeting: the ids are read once, as most companies have few or none."""
        if self._meeting_ids is None:
            self._meeting_ids = {row[0] for row in self.c.execute("SELECT id FROM live_meetings")}
        return mid in self._meeting_ids

    def run_events(self, aid):
        """The (action, detail) of each event that adds to what a run carries."""
        return self.c.execute(
            "SELECT action,detail FROM events WHERE action IN (" + privacy.RUN_TASK_EVENTS_SQL + ") AND target=?",
            (aid,),
        ).fetchall()

    def _attempt_sources(self, aid):
        # A LIMIT or a time window must not load every historical run. Keep the
        # fleet/event interval map separate from these primary-key SQL reads.
        row = self.c.execute(
            "SELECT j.message_id,a.task_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (aid,)
        ).fetchone()
        if not row:
            return set()
        ids = {row["task_id"]} if row["task_id"] is not None and row["task_id"] in self.private else set()
        for _action, detail in self.run_events(aid):
            ids.update(self.references(H._json(detail, {}) or {}))
        mids = [
            row["message_id"],
            *(r[0] for r in self.c.execute("SELECT message_id FROM attempt_inputs WHERE attempt_id=?", (aid,))),
        ]
        for mid in mids:
            ids.update(self.sources(self.target_message(mid), include_run=False))
        return frozenset(ids)

    def active_at(self, bot, ts):
        """The runs of `bot` under way at `ts`, both ends included: logarithmic lookup plus the runs overlapping it."""
        if bot not in self._bot_runs:
            self._bot_runs[bot] = BotRuns(self.c, bot)
        return self._bot_runs[bot].at(ts)

    def attempt(self, aid):
        try:
            direct = self._direct_attempt(aid)
            if direct is not None:
                return direct
            return (
                self.meetings.attempt_readable(self.principals, aid)
                and not self.denied.intersection(self.attempt_sources(aid))
                and self.attempt_pages(aid)
            )
        except ValueError:
            return False

    def _direct_attempt(self, aid):
        # Task and meeting provenance use the same root/input rows. Authorize
        # simple roots together; inherited roots retain the existing traversals.
        rows = self.c.execute(
            "SELECT m.conversation_id,m.refs,m.in_reply_to FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id WHERE a.id=? UNION "
            "SELECT m.conversation_id,m.refs,m.in_reply_to FROM attempt_inputs i "
            "JOIN messages m ON m.id=i.message_id WHERE i.attempt_id=?",
            (aid, aid),
        )
        found = False
        for row in rows:
            found = True
            if row["in_reply_to"]:
                return None
            direct = self._direct_message(row["conversation_id"], row["refs"], include_run=False)
            if direct is None:
                return None
            if not direct:
                return False
        if not found:
            return None
        if any(tid in self.denied for (tid,) in self.c.execute(privacy.RUN_TASK_SQL, (aid,))):
            return False
        for action, detail in self.run_events(aid):
            data = H._json(detail, {}) or {}
            if not isinstance(data, dict):
                return None
            if self.denied.intersection(self.references(data)):
                return False
            if action == privacy.INPUT_MOVED:
                try:
                    meetings = self.meetings.references(data)
                    if data.get("message_id"):
                        meetings.update(
                            self.meetings.message(self.target_message(data["message_id"]), include_run=False)
                        )
                    if not self.meetings.readable(self.principals, meetings):
                        return False
                except Problem:
                    return False
        return True

    def sources(self, msg, *, include_run=True, seen=None):
        if not msg:
            return set()
        msg = dict(msg)
        seen = set() if seen is None else seen
        mid = msg.get("id")
        if mid in seen:
            return set()
        if len(seen) >= 100:
            raise ValueError("Unsupported provenance depth")
        seen.add(mid)
        refs = H._json(msg.get("refs"), {}) or {}
        if not isinstance(refs, dict):
            raise ValueError("Unsupported message provenance")
        ids = self.references(refs)
        # A list naming an unknown task, or none, is unsettled like an unknown scalar; a denied element is in `ids` already.
        if not self.listed_tasks_known(refs, denied=False):
            raise ValueError("Unknown task provenance")
        conv = {"task_id": self.conversation_tasks.get(msg["conversation_id"])} if msg.get("conversation_id") else None
        # Explicit refs can narrow provenance, never override a room's task.
        for tid in (H._task_ref((conv or {}).get("task_id")), H.message_task_id({"refs": refs}, conv)):
            if tid and not self.known_task(tid):
                raise ValueError("Unknown task provenance")
            if tid in self.private:
                ids.add(tid)
        ancestors = [msg.get("in_reply_to")]
        for key in ("answers", "inputs"):
            if isinstance(refs.get(key), list):
                ancestors.extend(v for v in refs[key] if isinstance(v, str))
        for mid in filter(None, ancestors):
            ids.update(self.sources(self.target_message(mid), include_run=False, seen=seen))
        run = refs.get("run")
        run_id = refs.get("turn_id") or (run.get("attempt_id") if isinstance(run, dict) else None)
        if include_run and run_id:
            ids.update(self.attempt_sources(run_id))
        return ids

    def reply_pages(self, msg):
        """A reply inherits the file refusal of each message it replies to, at any depth (task_privacy.reply_pages_readable)."""
        return privacy.reply_pages_readable(self.c, self.principals, msg, self.target_message)

    def attempt_pages(self, aid):
        """Each message a run reads (its message and its inputs) passes its own file refusal and that of the messages it
        replies to. A root's own refs were checked by _direct_attempt already; a reply reaches here without them."""
        mids = [
            row["message_id"]
            for row in self.c.execute(
                "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (aid,)
            )
        ]
        mids.extend(r[0] for r in self.c.execute("SELECT message_id FROM attempt_inputs WHERE attempt_id=?", (aid,)))
        for mid in mids:
            msg = self.target_message(mid)
            if msg and not (
                privacy.page_message_readable(self.c, self.principals, H._json(msg.get("refs"), {}) or {})
                and self.reply_pages(msg)
            ):
                return False
        return True

    def run_pages(self, refs):
        """A message a run wrote inherits that run's file refusal (task_privacy.run_pages_readable)."""
        data = H._json(refs, {}) if isinstance(refs, str) else refs
        if not isinstance(data, dict):
            return True
        run = data.get("run")
        aid = data.get("turn_id") or (run.get("attempt_id") if isinstance(run, dict) else None)
        return not isinstance(aid, str) or not aid or self.attempt_pages(aid)

    def _message_sources(self, mid, cid, refs, reply):
        return self.sources({"id": mid, "conversation_id": cid, "refs": refs, "in_reply_to": reply})

    def message(self, mid, cid, refs, reply):
        if isinstance(refs, (dict, list)):
            refs = H._dump(refs)  # a message view holds refs decoded; the index reads stored text
        try:
            # Most history rows have no inherited provenance. Validate their
            # room once per request, retaining unknown/deleted task denial.
            if refs in (None, "", "{}") and not reply:
                return self.plain_room(cid)
            if reply and not self.reply_pages({"in_reply_to": reply}):
                return False
            # Do not retain large arbitrary reference payloads as cache keys.
            direct = self.direct_message(cid, refs) if len(refs or "") <= 4096 else self._direct_message(cid, refs)
            if direct is not None:
                if not direct or not reply or reply == mid:
                    return direct
                parent = self.direct_parent(reply)
                if parent is not None:
                    return parent
            return (
                self.meetings.message_readable(
                    self.principals, {"id": mid, "conversation_id": cid, "refs": refs, "in_reply_to": reply}
                )
                and not self.denied.intersection(self.message_sources(mid, cid, refs, reply))
                and self.run_pages(refs)
            )
        except ValueError:
            return False

    def possible_content(self, refs):
        if isinstance(refs, (dict, list)):
            refs = H._dump(refs)
        if "\\" in refs or "live_meeting" in refs:
            return True
        if self.uuid_denied:
            # Canonical task ids use a fixed lexer and set lookup, avoiding an
            # alternation whose cost grows with the number of private tasks.
            if len(refs) <= 4096:
                return bool(self.denied.intersection(TASK_IDS.findall(refs)))
            return bool(self.denied) and any(match[1] in self.denied for match in TASK_IDS.finditer(refs))
        return True

    def _direct_message(self, cid, refs, include_run=True):
        """Authorize non-inherited refs without constructing two recursive closures.

        Inputs and answers still take the full existing traversal.
        A run reuses the existing keyed attempt traversal, including retained inputs.
        Direct refs keep both task and meeting checks, including unknown tasks.
        None means the recursive path must decide, rather than an approval.
        """
        data = H._json(refs, {}) or {}
        if not isinstance(data, dict):
            raise ValueError("Unsupported message provenance")
        if not privacy.page_message_readable(self.c, self.principals, data):
            return False
        run = data.get("run")
        aid = data.get("turn_id") or (run.get("attempt_id") if isinstance(run, dict) else None)
        if any(isinstance(data.get(key), list) and data[key] for key in ("answers", "inputs")):
            return None
        tid = H.message_task_id({"refs": data}, {"task_id": self.conversation_tasks.get(cid)})
        return (
            self.plain_room(cid)
            and (not tid or (self.known_task(tid) and tid not in self.denied))
            and self.listed_tasks_known(data)
            and (not self.possible_content(refs or "") or self.content(data))
            and (not include_run or not aid or self.attempt(aid))
        )

    def _direct_parent(self, mid):
        # A single non-inherited parent has at most two visited messages. Longer
        # chains keep the existing cycle/depth-aware traversal. A reply inherits
        # the parent's meeting audience, even when it comes from a run reference.
        msg = self.target_message(mid)
        if not msg:
            return True
        if msg.get("in_reply_to"):
            return None
        direct = self._direct_message(msg.get("conversation_id"), msg.get("refs"), include_run=False)
        return self.meetings.message_readable(self.principals, msg) if direct else direct

    def _plain_room(self, cid):
        tid = H._task_ref(self.conversation_tasks.get(cid))
        return self.conversation(cid) and (not tid or (self.known_task(tid) and tid not in self.denied))

    def _attached(self, detail):
        data = H._json(detail, {}) or {}
        # Tag history contains explicit task references, not arbitrary prose.
        return (
            v for v in privacy.reference_strings(data.get("task_id") or data.get("task") or "") if self.known_task(v)
        )

    def tags(self):
        """{tag id: every task it is or was attached to}, the whole history at once: for a query that asks about many
        tags (`tag_links` switches to it past TAG_KEYED of them)."""
        if self._tags is None:
            rows = defaultdict(set)
            for tag, tid in self.c.execute("SELECT tag_id,task_id FROM task_tags"):
                rows[tag].add(tid)
            for target, detail in self.c.execute(
                "SELECT target,detail FROM events INDEXED BY events_tag_attach WHERE action='tag.attach'"
            ):
                rows[target].update(self._attached(detail))
            self._tags = rows
        return self._tags

    def tag_links(self, tid):
        """The tasks tag `tid` is or was attached to (`tags`' entry), read by key while few tags are asked about: an
        event check asks about every event's target, most of them no tag, and one keyed read each beats the whole
        history for a single-row query."""
        if self._tags is not None:
            return self._tags.get(tid, set())
        if tid in self._tag_keyed:
            return self._tag_keyed[tid]
        if len(self._tag_keyed) >= TAG_KEYED:
            self._tag_keyed.clear()
            return self.tags().get(tid, set())
        linked = {row[0] for row in self.c.execute("SELECT task_id FROM task_tags WHERE tag_id=?", (tid,))}
        for (detail,) in self.c.execute(
            "SELECT detail FROM events INDEXED BY events_tag_attach WHERE target=? AND action='tag.attach'", (tid,)
        ):
            linked.update(self._attached(detail))
        self._tag_keyed[tid] = linked
        return linked

    def tag(self, tid, template):
        linked = self.tag_links(tid)
        return not linked or bool(template) or bool(linked - self.denied)

    def event(self, target, actor, ts, detail):
        if not self.content(H._json(detail, {}) or {}) or not self.content(target):
            return False
        from . import task_asks

        # An event about a bound OK reads only to the OK's parties (task_asks.party), whoever reads its task.
        if task_asks.event_hidden(self.c, self.principals, target):
            return False
        # A tag hides its events only when every task it was attached to is denied.
        if self.denied and not self.tag(target, False):
            return False
        msg = self.target_message(target)
        try:
            if msg and (
                msg.get("deleted_at")
                or msg.get("deleted")
                or self.denied.intersection(self.sources(msg))
                or not self.meetings.message_readable(self.principals, msg)
                or not self.reply_pages(msg)
                or not self.run_pages(msg.get("refs"))
            ):
                return False
        except ValueError:
            return False  # provenance that cannot be read (a list naming a missing task) hides this row, not the query
        if not self.conversation(target):
            return False
        # Guard S1 + Blocker 5: hide events targeting a `personal_tainted` conversation from anyone except its owner.
        if target:
            row = H.conversation(self.c, target)
            if row and row.get("personal_tainted"):
                owner_id = row.get("owner_id")
                principals = self.principals if isinstance(self.principals, tuple) else (self.principals,)
                if not owner_id or owner_id not in principals:
                    return False
        if self.is_meeting(target) and not self.meetings.readable(self.principals, {target}):
            return False
        if self.is_attempt(target) and not self.attempt(target):
            return False
        if H.is_bot(actor):
            for aid in self.active_at(H.actor_id(actor), ts):
                if not self.attempt(aid):
                    return False
        return True

    def attachments(self):
        if self._attachments is None:
            rows = defaultdict(lambda: {"tasks": set(), "messages": set(), "attempts": set(), "parents": set()})
            for bid, tid in self.c.execute("SELECT blob_id,task_id FROM task_assets"):
                rows[bid]["tasks"].add(tid)
            for bid, mid in self.c.execute("SELECT blob_id,message_id FROM message_assets"):
                rows[bid]["messages"].add(mid)
            for r in self.c.execute(
                "SELECT v.blob_id,v.poster_blob_id,v.thumb_blob_id,v.preview_html_blob_id,v.attempt_id,f.task_id,f.scope "
                "FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id"
            ):
                for bid in filter(
                    None, (r["blob_id"], r["poster_blob_id"], r["thumb_blob_id"], r["preview_html_blob_id"])
                ):
                    if r["task_id"]:
                        rows[bid]["tasks"].add(r["task_id"])
                    if r["scope"].startswith("task:"):
                        rows[bid]["tasks"].add(r["scope"][5:])
                    if r["attempt_id"]:
                        rows[bid]["attempts"].add(r["attempt_id"])
            for bid, *children in self.c.execute(
                "SELECT blob_id,poster_blob_id,thumb_blob_id,preview_html_blob_id FROM blob_media"
            ):
                for child in filter(None, children):
                    rows[child]["parents"].add(bid)
            self._attachments = rows
        return self._attachments

    def letter_blobs(self):
        """Lazily indexed map of blob_id -> matching letter rows (source_blob_id or letter_proofs.blob_id)."""
        if self._letters is None:
            rows = defaultdict(list)
            if privacy.has_letters(self.c):
                by_id = {}
                for r in self.c.execute(
                    "SELECT id,source_blob_id,original_blob_id,task_id,attempt_id,thread_id,"
                    "source_provenance,requested_by,acting_bot_id FROM letters"
                ):
                    row = dict(r)
                    by_id[row["id"]] = row
                    if row["source_blob_id"]:
                        rows[row["source_blob_id"]].append(row)
                for lid, bid in self.c.execute("SELECT letter_id,blob_id FROM letter_proofs"):
                    if lid in by_id and bid and by_id[lid] not in rows[bid]:
                        rows[bid].append(by_id[lid])
            self._letters = rows
        return self._letters

    def trashed_blobs(self):
        """Lazily indexed set of blob_ids owned by trashed tasks (one query per ReadIndex)."""
        if self._trashed_blobs is None:
            has_trash = H._has_table(self.c, "task_trash_assets")
            self._trashed_blobs = (
                frozenset(
                    r[0] for r in self.c.execute("SELECT blob_id FROM task_trash_assets WHERE blob_id IS NOT NULL")
                )
                if has_trash
                else frozenset()
            )
        return self._trashed_blobs

    def scan_blobs(self):
        """Lazily indexed set of blob_ids backing postal mail scans (one query per ReadIndex)."""
        if self._scan_blobs is None:
            has_mail = H._has_table(self.c, "mail_items")
            self._scan_blobs = (
                frozenset(r[0] for r in self.c.execute("SELECT blob_id FROM mail_items WHERE blob_id IS NOT NULL"))
                if has_mail
                else frozenset()
            )
        return self._scan_blobs

    def blob(self, bid, seen=None):
        from . import channel_hooks

        principals = self.principals if isinstance(self.principals, tuple) else (self.principals,)
        if bid in self.scan_blobs():
            remaining = tuple(
                person for person in principals if not channel_hooks.mail().scan_granted(self.c, person, bid)
            )
            if not remaining:
                return True
            actor = remaining[0] if len(remaining) == 1 else remaining
        else:
            actor = self.principals
        seen = set() if seen is None else seen
        if bid in seen:
            return True
        if len(seen) >= 100:
            return False
        seen.add(bid)
        for lrow in self.letter_blobs().get(bid, ()):
            if not privacy.letter_blob_readable(self.c, actor, lrow, seen, self._letter_memo):
                return False
        row = self.attachments().get(bid)
        if not row:
            return bid not in self.trashed_blobs()
        if self.denied.intersection(row["tasks"]) or (row["tasks"] - self.task_ids):
            return False
        for mid in row["messages"]:
            msg = self.target_message(mid)
            try:
                if (
                    not msg
                    or msg.get("deleted_at")
                    or msg.get("deleted")
                    or self.denied.intersection(self.sources(msg))
                    or not self.meetings.message_readable(actor, msg)
                    or not self.reply_pages(msg)
                    or not self.run_pages(msg.get("refs"))
                ):
                    return False
            except ValueError:
                return False  # the message's provenance cannot be read (see event): this attachment is hidden
        if not row["tasks"] and not row["messages"] and not row["attempts"] and bid in self.trashed_blobs():
            return False
        return all(self.attempt(aid) for aid in row["attempts"]) and all(
            self.blob(parent, seen) for parent in row["parents"]
        )
