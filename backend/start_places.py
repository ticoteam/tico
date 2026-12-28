"""Short computer reservations, separate from a worker's renewable delivery lease."""

import json
from types import MappingProxyType
from typing import Any

from .store import H, readiness_document
from . import bot_settings as BS
from .wait_reasons import TURNS_COLON

START_SECONDS = 180


def restore_waits(c):
    """An upgrade gives every leased attempt without one a start place, waiting on nothing."""
    # It runs before the app answers, from a cold disk: both states, so it reads attempts_live_lease and not every run.
    for row in c.execute(
        "SELECT a.id FROM attempts a WHERE a.state IN ('leased','running') AND a.state='leased' "
        "AND NOT EXISTS(SELECT 1 FROM start_places p WHERE p.attempt_id=a.id)"
    ).fetchall():
        c.execute(
            "INSERT INTO start_places(attempt_id,start_until,wait_reason,waiting_since) VALUES(?,?,?,?)",
            (row['id'], None, '', None),
        )


def ready_waiting(c, runner_id):
    """Whether this computer already holds a start waiting on capacity/stop. Cached for the read snapshot:
    claim waiter order and held_starts ask once per computer."""
    from . import read_cache
    from .org_turns import REASON

    values = read_cache.cache(c)
    key = ("start_places.ready_waiting", runner_id)
    if values is not None and key in values:
        return values[key]
    out = bool(
        c.execute(
            "SELECT 1 FROM attempts a JOIN start_places p ON p.attempt_id=a.id "
            "WHERE a.runner_id=? AND a.state='leased' AND a.lease_until>? AND a.stop_requested_at IS NULL "
            "AND (p.wait_reason LIKE 'computer busy%' OR p.wait_reason=?) LIMIT 1",
            (runner_id, H.now(), REASON),
        ).fetchone()
    )
    if values is not None:
        values[key] = out
    return out


MEMORY_HOLD = 'computer busy: memory'
NOT_REPORTING = 'computer not reporting'
# "Turns at once" is 0. Its start waits like one on a busy computer, in claim order, once it is raised again.
PAUSED = 'computer busy: paused'
# Queued work its release policy holds (jobs.held): a notice wait, a digest, a routine run before its Due.
HELD_WAIT = 'a scheduled release'


def hold_rows(c, runner_ids):
    """The runner rows computer_hold reads, for many computers in one read: {runner id: row}."""
    ids = sorted({rid for rid in runner_ids if rid})
    out = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        for row in c.execute(f"SELECT * FROM runners_with_state WHERE id IN ({','.join('?' * len(part))})", part):
            out[row['id']] = row
    return out


def computer_hold(c, runner_id, now=None, status=None, row=None, *, person=False, harness_allocated=False):
    """Why this computer holds a bot's new start, as (wait reason, words for people), or None. Diagnostics on only.

    - Sustained CPU or memory overload (performance.load_status): "computer busy", as before.
    - The latest sample older than two minutes, or none in the retention window after one was ever kept:
      "computer not reporting". A frozen computer stops sampling, so a silent one admits no work. A computer that
      has never sampled is not held: older runners never sent samples.
    - Memory at 85% or more: "computer busy: memory N%". It is admitted again below 80%; between the two it keeps
      the state its newest sample set (performance.ingest), so the queue does not flap.
    - Linux memory pressure (PSI `some avg10`) at 10% or more: "computer busy: memory pressure". Admitted again
      below 5%; recorded as `runner_states.memory_hold = 2` by performance.ingest.
    A person's own message skips CPU overload and stale reports; only Linux memory holds it. macOS Memory Used
    includes reclaimable memory, so people on Macs and computers with an unknown platform pass. `row` is the computer's runner
    row from hold_rows when the caller has it: the same columns, read once for all its computers."""
    from .performance import load_status

    def runner():
        nonlocal row
        if row is None:
            row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
        return row

    def diagnostics_on():
        found = runner()
        return bool(found) and found['revoked_at'] is None and found['performance'] == 'on'

    if person and (not runner() or runner()['platform'] != 'linux'):
        return None
    if status is None:
        if not diagnostics_on():
            return None
        status = load_status(c, runner_id, now, include_memory=not harness_allocated)
    latest = status['latest_sample']
    if latest is None:
        # Samples past retention are gone, but a computer that reported before still reports nothing now.
        if not diagnostics_on():
            return None
        return (NOT_REPORTING, NOT_REPORTING) if not person and runner()['last_sampled_at'] else None
    if latest['stale']:
        return None if person else (NOT_REPORTING, NOT_REPORTING)
    if status['overloaded'] and not person:
        return 'computer busy', 'computer busy'
    if harness_allocated:
        return None
    held = runner()
    hold_state = (held and held['memory_hold']) or 0
    mem = latest['mem_pct']
    if mem is not None and memory_holds(mem, bool(hold_state & 1)):
        return MEMORY_HOLD, f'{MEMORY_HOLD} {round(mem)}%'
    if hold_state & 2:
        return MEMORY_HOLD, f'{MEMORY_HOLD} pressure'
    return None


def disk_busy(row):
    """Whether this computer's work mostly waits for its disk (`memory_hold` bit 4, set by performance.ingest). It holds
    no start, since waiting would not be faster; new agents and jobs go elsewhere while another computer has room."""
    return row["performance"] == "on" and bool((row["memory_hold"] or 0) & 4)


def full_disks(c, runner_ids):
    """The computers among these that take no new turn because their disk is almost full (cloud_machines.
    disk_holds_claims). The claim says so to the computer, not of a bot's job: whatever tells a person why work waits
    asks here. The same few reads however many computers: only one whose own reading is under the floor is asked for
    its whole claim state."""
    from . import performance
    from .cloud_machines import DISK_HELD, claim_status, out_of_disk

    reports = {
        row['id']: readiness_document(row['readiness']).get('disk')
        for row in c.execute(
            "SELECT k.value AS id,s.readiness FROM json_each(?) k LEFT JOIN runner_states s ON s.runner_id=k.value "
            "WHERE k.value IN (SELECT runner_id FROM compute_pool_members) "
            "OR k.value IN (SELECT runner_id FROM cloud_machines)",
            (json.dumps(sorted(runner_ids)),),
        )
    }
    if not reports:
        return set()
    samples = performance.latest_disks(c, reports)

    def low(disk):
        return isinstance(disk, dict) and isinstance(disk.get('free_bytes'), int) and out_of_disk(disk)

    return {
        rid
        for rid, reported in reports.items()
        if (low(samples.get(rid)) or low(reported)) and claim_status(c, rid)[0] == DISK_HELD
    }


def disk_full(c, runner_id):
    """`full_disks` for one computer, or none."""
    return bool(runner_id) and bool(full_disks(c, (runner_id,)))


def memory_holds(mem, was_held):
    """Whether a memory reading (percent) holds new starts: at MEM_HOLD_AT or more, or between the two bars while the
    computer is already held (`runner_states.memory_hold`, set by performance.ingest in reading order)."""
    from .performance import MEM_HOLD_AT, MEM_HOLD_CLEAR

    return mem >= MEM_HOLD_AT or (mem >= MEM_HOLD_CLEAR and bool(was_held))


def held(c, runner_id):
    """Running work and unexpired starts; legacy workers retain their original lease capacity.

    Cached for the read snapshot (a read transaction or a claim's write transaction until its first write): claim
    waiter order and Health capacity fences ask once per computer. Read-only: callers share one map.
    """
    from . import read_cache

    values = read_cache.cache(c)
    key = ("start_places.held", runner_id)
    if values is not None and key in values:
        return values[key]
    now = H.now()
    out = MappingProxyType(
        {
            r[0]: r[1]
            for r in c.execute(
                "SELECT a.bot_id,count(*) FROM attempts a LEFT JOIN start_places p ON p.attempt_id=a.id "
                "WHERE a.runner_id=? AND a.state IN ('leased','running') AND (a.state='running' OR (a.state='leased' AND a.lease_until>? "
                "AND (p.start_until>? OR p.attempt_id IS NULL OR p.managed=0))) GROUP BY a.bot_id",
                (runner_id, now, now),
            )
        }
    )
    if values is not None:
        values[key] = out
    return out


# The explicit state IN is what lets SQLite search attempts_runner_state (runner_id, state); the OR alone does not.
LIVE_SQL = (
    "SELECT a.bot_id,count(*) FROM attempts a WHERE a.runner_id=? AND a.state IN ('leased','running') "
    "AND (a.state='running' OR a.lease_until>?) GROUP BY a.bot_id"
)


def live(c, runner_id):
    """{bot: turns it holds on this computer}: running turns and unexpired leases, whether starting, parked on a wait
    (login, quota, lane, pre-start) or neither. The claim gate counts these against `claim_limit`, so a computer's claimed
    work stays bounded; work past that stays queued on the server, unleased.

    Cached for the read snapshot, like `held`.
    """
    from . import read_cache

    values = read_cache.cache(c)
    key = ("start_places.live", runner_id)
    if values is not None and key in values:
        return values[key]
    now = H.now()
    out = MappingProxyType({r[0]: r[1] for r in c.execute(LIVE_SQL, (runner_id, now))})
    if values is not None:
        values[key] = out
    return out


# Without the hint SQLite walked attempts_runner_finished (every attempt ever run) to skip the GROUP BY sort:
# 48 ms on Tico Team's 37k attempts, 0.1 ms over the live ones.
LIVE_TOTALS_SQL = (
    "SELECT a.runner_id,count(*) FROM attempts a INDEXED BY attempts_live_lease "
    "WHERE a.state IN ('leased','running') AND (a.state='running' OR a.lease_until>?) GROUP BY a.runner_id"
)


def live_totals(c):
    """{runner_id: turns held} for every computer in one pass, counted as `live` counts them. Health's capacity fence
    used to call `live` once per runner while already walking the fleet."""
    return {r[0]: r[1] for r in c.execute(LIVE_TOTALS_SQL, (H.now(),))}


# held() for every computer in one pass: the places in use, which is what start admission and Health's full check count
# against the turn limit. A parked turn with its place given up does not count.
HELD_TOTALS_SQL = (
    "SELECT a.runner_id,count(*) FROM attempts a INDEXED BY attempts_live_lease LEFT JOIN start_places p "
    "ON p.attempt_id=a.id WHERE a.state IN ('leased','running') AND (a.state='running' OR a.lease_until>?) "
    "AND (a.state='running' OR p.start_until>? OR p.attempt_id IS NULL OR p.managed=0) GROUP BY a.runner_id"
)


def held_totals(c):
    """{runner_id: places in use} for every computer in one pass, counted as `held` counts them."""
    now = H.now()
    return {r[0]: r[1] for r in c.execute(HELD_TOTALS_SQL, (now, now))}


# A computer's "Turns at once" (runners.turns_at_once, NULL: automatic, its own capacity; 0: paused).
BOT_KEY = "turns_at_once"
MAX_TURNS = 256
# The wait a parked turn shows when the bot is at its own limit: the same words Health and the task use for it.
BOT_WAIT = "at its turn limit"


def turn_limit(runner):
    """The most turns this computer may hold now: its setting, or its reported capacity when the setting is clear."""
    reported = runner["capacity"] or 1
    setting = runner["turns_at_once"]
    return reported if setting is None else setting


def paused(runner):
    """Whether the owner paused this computer for agents (`Turns at once` 0): it starts no turn, a person's included."""
    return turn_limit(runner) < 1


def routine_limit(runner):
    """The most places work no person asked for may hold here: one under `turn_limit`, kept free for a person's own
    message (`from_person`), when the computer runs two or more turns at once. A computer of one keeps its one place
    for either, and a paused one has none. `turn_limit` stays the hard limit for both."""
    limit = turn_limit(runner)
    return limit - 1 if limit >= 2 else max(limit, 0)


# One build at once per this many bytes of a computer's reported disk. A turn on a task with a worktree on the computer
# adds its own checkout and the setup's node_modules or Cargo target, so a small disk fills after a few of them.
BUILD_DISK_BYTES = 15 * 10**9
# The builds at once when the computer has not reported its disk.
BUILD_UNKNOWN = 4
# Never fewer than this many, however small the disk, so a second repo turn is not held behind the first.
BUILD_FLOOR = 2
# The wait a turn shows when its computer already runs its builds at once. Only a turn on a task with a worktree
# on that computer waits for it; any other turn starts as usual.
BUILD_WAIT = "builds at once"
# The wait a parked turn shows when its bound plan already holds its max_live_turns elsewhere. Neutral and bounded:
# shown on shared computers without naming the plan or its owner.
PLAN_WAIT = "a plan turn limit"


# The memory one more turn is taken to need where turns and Pool jobs share a computer's limit.
TURN_MEMORY = 1024**3


def crowded(c, runner):
    """Whether one more turn beside the Pool jobs on this computer could need more memory than the one limit it holds
    turns and jobs to (runner-rs/src/turn_limits.rs `tico-work.slice`). The jobs' memory is already promised to them. A
    computer without that limit, or without jobs, is held by its measured memory alone; one turn always runs."""
    limit = (readiness_document(runner["readiness"]).get("compute") or {}).get("work_bytes")
    turns = sum(held(c, runner["id"]).values()) if limit else 0
    if not turns:
        return False
    jobs = c.execute(
        "SELECT coalesce(sum(memory_gb),0) FROM compute_jobs WHERE state='running' AND runner_id=?", (runner["id"],)
    ).fetchone()[0]
    return bool(jobs) and jobs * 1024**3 + (turns + 1) * TURN_MEMORY > limit


def build_limit(runner):
    """The most turns this computer may run at once on tasks with a worktree on it: one per BUILD_DISK_BYTES of its
    reported disk, at least BUILD_FLOOR, or BUILD_UNKNOWN without a disk report. Never more than `turn_limit`."""
    total = (readiness_document(runner["readiness"]).get("disk") or {}).get("total_bytes")
    limit = max(BUILD_FLOOR, total // BUILD_DISK_BYTES) if isinstance(total, int) and total > 0 else BUILD_UNKNOWN
    return min(limit, turn_limit(runner))


# A turn works on a repo here when its task has a worktree link for this computer that is not removed: the rule the
# worktree inventory uses for a live tree. attempts.task_id is the task the claim gave the turn, so no other lookup is needed.
BUILD_TASK_SQL = (
    "EXISTS(SELECT 1 FROM task_links l WHERE l.task_id=a.task_id AND l.kind='worktree' "
    "AND l.computer_id=a.runner_id AND coalesce(l.state,'unknown')<>'removed')"
)
BUILDS_HELD_SQL = (
    "SELECT count(*) FROM attempts a LEFT JOIN start_places p ON p.attempt_id=a.id "
    "WHERE a.runner_id=? AND a.id IS NOT ? AND a.task_id IS NOT NULL AND a.state IN ('leased','running') "
    "AND (a.state='running' OR (a.lease_until>? AND (p.start_until>? OR p.attempt_id IS NULL OR p.managed=0))) "
    "AND " + BUILD_TASK_SQL
)


def builds_held(c, runner_id, exclude=None):
    """Turns that hold a place on this computer and work in a worktree here: what `build_limit` is checked against."""
    now = H.now()
    return c.execute(BUILDS_HELD_SQL, (runner_id, exclude, now, now)).fetchone()[0]


def is_build(c, aid):
    """Whether the turn's task has a worktree on the computer it is claimed on (a build turn)."""
    return bool(c.execute("SELECT " + BUILD_TASK_SQL + " FROM attempts a WHERE a.id=?", (aid,)).fetchone()[0])


# Claims stop once a computer holds this many times its turn limit in claimed work, waiting turns included. A parked
# turn has no harness process and takes no start place, so a login or quota wait does not hold the computer's other
# work; the bound only stops the server from leasing without limit.
LIVE_CAP_FACTOR = 2


def live_limit(runner):
    """The most claimed turns (running, starting and parked) this computer may hold: LIVE_CAP_FACTOR x turn_limit."""
    return LIVE_CAP_FACTOR * turn_limit(runner)


def routine_live_limit(runner):
    """The most claimed turns here that may be work no person asked for: one under `live_limit`, so parked routine
    turns never use up the leases a person's message needs to be claimed at all."""
    return max(live_limit(runner) - 1, 0)


def routine_full(c, runner):
    """Whether this computer has no room for work no person asked for, though a person's message may still fit."""
    rid = runner["id"]
    return sum(held(c, rid).values()) >= routine_limit(runner) or sum(live(c, rid).values()) >= routine_live_limit(
        runner
    )


def claim_limit(runner, body=None):
    """The most claimed turns a claim may leave on this computer. A claim that negotiates start places gets `live_limit`:
    a turn past its turn limit is leased and parked, holding no place. Any other claim keeps `turn_limit`, since an older
    runner's leases start unconditionally, so its lease count is its start count. A remote computer's gate passes no body."""
    return live_limit(runner) if getattr(body, 'start_places', False) else turn_limit(runner)


def bot_limit(config):
    """The bot's "Turns at once" from its declared settings, or None for no limit."""
    value = config.get(BOT_KEY) if isinstance(config, dict) else None
    return value if type(value) is int and 1 <= value <= MAX_TURNS else None


# A bot's person lane: one turn that answers a person (from_person) may start past its "Turns at once" while none of
# its live turns answers one, so a person's chat never waits behind the bot's background work (notices, sweeps, task
# turns). Bounded: the bot then holds at most its limit plus PERSON_LANE, and its other work still waits at the limit.
PERSON_LANE = 1

# The bot's live turns that answer a person, as bot_held counts turns; PERSON_TURNS_SQL counts them to 2 at most.
PERSON_TURNS_FROM = (
    "FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
    "WHERE a.state IN ('leased','running') AND (a.state='running' OR (a.state='leased' AND a.lease_until>?)) "
    "AND " + H.in_person_name_sql()
)
PERSON_TURNS_SQL = f"SELECT count(*) FROM (SELECT 1 {PERSON_TURNS_FROM} AND a.bot_id=? AND a.id IS NOT ? LIMIT 2)"


def person_turns(c, bot, exclude=None):
    """How many of the turns the bot holds (`exclude` left out) answer a person, counted to 2: its person lane is open
    at 0, in use at 1, and 2 or more is past what the lane allows at the limit."""
    return c.execute(PERSON_TURNS_SQL, (H.now(), bot, exclude)).fetchone()[0]


def person_counts(c, bots):
    """{bot: person_turns} for every bot in `bots`, in set queries; a bot holding no turn reads 0 with no statement."""
    from .hubdb import chunks

    now = H.now()
    counts = {}
    for part in chunks(bots):
        for bot, count in c.execute(
            f"SELECT a.bot_id,min(count(*),2) {PERSON_TURNS_FROM} AND a.bot_id IN ({','.join('?' * len(part))}) "
            "GROUP BY a.bot_id",
            (now, *part),
        ):
            counts[bot] = count
    return {bot: counts.get(bot, 0) for bot in bots}


def bot_full(c, bot, limit, held, *, person=False, exclude=None, persons=None):
    """Whether the bot, holding `held` turns (`exclude` not among them), may start no further turn under its limit: the
    one rule the claim (claim_refusal), the start place (reserve) and the queued label share. A person's turn may still
    take the person lane while none of the bot's other turns answers a person (`persons`: person_turns, when read)."""
    if limit is None or held < limit:
        return False
    if not person or held >= limit + PERSON_LANE:
        return True
    return (person_turns(c, bot, exclude) if persons is None else persons) > 0


def allowed_turns(limit, persons):
    """The most turns a bot whose live turns include `persons` that answer a person (person_turns) may hold: its limit,
    plus the person lane when exactly one does. The lane admits one, so two or more past the limit is a breach."""
    return limit + (PERSON_LANE if persons == 1 else 0)


def at_turn_limit(c, bot, person=False):
    """Whether the bot's next turn waits for its "Turns at once", on every computer together; `person`: a turn that
    answers a person, which may take the person lane."""
    row = BS.one(c, bot)
    limit = bot_limit(H._json(row[0], {}) if row else {})
    return limit is not None and bot_full(c, bot, limit, bot_held(c, bot), person=person)


def held_counts(c, bots):
    """{bot: the turns it holds on every computer} for every bot in `bots`, in set queries: bot_held's predicate,
    grouped by bot, its redundant IN included."""
    from .hubdb import chunks

    now = H.now()
    counts = {}
    for part in chunks(bots):
        for bot, count in c.execute(
            "SELECT a.bot_id,count(*) FROM attempts a WHERE a.bot_id IN (" + ",".join("?" * len(part)) + ") "
            "AND a.state IN ('leased','running') AND (a.state='running' OR (a.state='leased' AND a.lease_until>?)) "
            "GROUP BY a.bot_id",
            (*part, now),
        ):
            counts[bot] = count
    return {bot: counts.get(bot, 0) for bot in bots}


# bot_held for every bot holding turns, in one pass over the live turns (attempts_live_lease).
BOT_HELD_TOTALS_SQL = (
    "SELECT a.bot_id,count(*) FROM attempts a INDEXED BY attempts_live_lease WHERE a.state IN ('leased','running') "
    "AND (a.state='running' OR a.lease_until>?) GROUP BY a.bot_id HAVING count(*)>1"
)


def over_limits(c):
    """[(bot, turns it holds, its limit)] for each bot holding more turns than its "Turns at once" allows (allowed_turns:
    a person's turn in the person lane is not over it), most over first. The claim and the start place both refuse at
    the limit, so a bot is over it only when its limit was lowered while its turns ran (they end and nothing new
    starts) or a start got past the check: Health's "Turn limit" warning."""
    out = []
    for bot, count in c.execute(BOT_HELD_TOTALS_SQL, (H.now(),)).fetchall():
        row = BS.one(c, bot)
        limit = bot_limit(H._json(row[0], {}) if row else {})
        if limit is not None and count > limit and count > allowed_turns(limit, person_turns(c, bot)):
            out.append((bot, count, limit))
    return sorted(out, key=lambda x: (x[2] - x[1], x[0]))


def bot_held(c, bot, exclude=None):
    """Turns the bot holds on every computer together: what its "Turns at once" is checked against. A turn holds its
    place from its claim until it ends, whether it is starting, parked on a wait or running: a parked turn still
    belongs to the bot, so the bot's next one cannot start beside it. `exclude` leaves out one attempt. The redundant
    IN lets the read seek the bot's live attempts (attempts_bot_state), not walk every attempt it ever ran."""
    return c.execute(
        "SELECT count(*) FROM attempts a WHERE a.bot_id=? AND a.id IS NOT ? AND a.state IN ('leased','running') "
        "AND (a.state='running' OR (a.state='leased' AND a.lease_until>?))",
        (bot, exclude, H.now()),
    ).fetchone()[0]


def claim(c, aid):
    c.execute(
        "INSERT INTO start_places(attempt_id,start_until,managed) VALUES(?,?,1)",
        (aid, H.shift(H.now(), seconds=START_SECONDS)),
    )


def admit(c, aid, runner, settings=None):
    """A claimed turn's start place, decided when its lease is written under the claim's write lock. The row is managed
    from the start, with no start yet, so the new lease does not count as held while it is decided. While the computer
    holds fewer places than this turn's limit (`routine_limit`, or `turn_limit` for a person's message), `reserve` grants
    it one. A routine turn claimed past that limit holds no place and is not yet waiting: it is leased (it counts toward
    `live_limit`), and its start is refused "computer busy" until a place frees, when the runner asks for it (`reserve`,
    from start-place or started). A person's turn past it waits from now, so the first place to free is theirs."""
    c.execute("INSERT INTO start_places(attempt_id,managed) VALUES(?,1)", (aid,))
    attempt = c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
    if sum(held(c, attempt['runner_id']).values()) >= routine_limit(runner) and not from_person(c, attempt['job_id']):
        return {"reserved": False}
    return reserve(c, attempt, settings)


def waiting(c, aid, reason, *, place=None):
    """Only a pre-start wait releases a place; a model already executing keeps its place. A waiting turn asks again
    every few seconds, so a wait already on record writes nothing; `place` is its row when the caller has read it."""
    if place and place['start_until'] is None and place['wait_reason'] == reason and place['waiting_since']:
        return
    if not c.execute(
        "SELECT 1 FROM attempts a LEFT JOIN start_places p ON p.attempt_id=a.id "
        "WHERE a.id=? AND a.state='leased' AND (p.start_until IS NULL OR p.start_until>?)",
        (aid, H.now()),
    ).fetchone():
        return
    c.execute(
        "INSERT INTO start_places(attempt_id,wait_reason,waiting_since) VALUES(?,?,?) "
        "ON CONFLICT(attempt_id) DO UPDATE SET start_until=NULL,wait_reason=excluded.wait_reason,"
        "waiting_since=CASE WHEN start_places.wait_reason=excluded.wait_reason THEN "
        "coalesce(start_places.waiting_since,excluded.waiting_since) ELSE excluded.waiting_since END "
        "WHERE start_places.start_until IS NOT NULL OR start_places.wait_reason<>excluded.wait_reason "
        "OR start_places.waiting_since IS NULL",
        (aid, reason, H.now()),
    )


def managed(c, aid):
    return bool(c.execute("SELECT 1 FROM start_places WHERE attempt_id=? AND managed=1", (aid,)).fetchone())


def is_waiting(c, aid):
    return bool(c.execute("SELECT 1 FROM start_places WHERE attempt_id=? AND wait_reason<>''", (aid,)).fetchone())


def overdue(c):
    # The redundant IN lets the read walk attempts_live_lease, not every attempt ever run.
    return [
        r[0]
        for r in c.execute(
            "SELECT a.id FROM attempts a JOIN start_places p ON p.attempt_id=a.id WHERE a.state='leased' "
            "AND a.state IN ('leased','running') AND p.start_until<=?",
            (H.now(),),
        )
    ]


def from_person(c, job_id):
    """Whether a job answers a person's own message to the bot: a chat, a message in its task, an answer to its ask.
    Such a turn passes CPU overload and runs ahead of the turns waiting there, when memory permits: the load is the bots' own work,
    and holding it left a person's message waiting behind a hundred bot turns. A Tico notice (a routine, a sweep,
    a rule's wake), or a bot's message, is not one, even when a person's act caused it; Tico's carrier of a
    person's message is one (H.in_person_name_sql). Two primary-key reads."""
    return bool(
        c.execute(
            f"SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=? AND {H.in_person_name_sql()}",
            (job_id,),
        ).fetchone()
    )


def person_queued(c, runner_id):
    """Whether a person's message waits in this computer's queue: only then does a held claim look for a job."""
    return bool(
        c.execute(
            "SELECT 1 FROM assignments x JOIN jobs j ON j.bot_id=x.bot AND j.state='queued' AND j.held=0 "
            f"JOIN messages m ON m.id=j.message_id WHERE x.runner_id=? AND {H.in_person_name_sql()} "
            "LIMIT 1",
            (runner_id,),
        ).fetchone()
    )


def stopped(c, aid, settings):
    """Whether the company stop holds this turn. Admission is claim's job: a turn already counted in the company's
    in-use total (waiting with its place kept, or an unmanaged live lease) takes its place without raising the count,
    so waiters cannot freeze a stopped company. Any other turn passes the stop before a wait is recorded for it: a
    wait reason counts the turn, so recording one for a turn that never passed the stop let it past once the wait
    cleared (#5418)."""
    from . import org_turns

    return (
        bool(settings) and not org_turns.counted(c, aid) and org_turns.observe(c, settings, detailed=False)['at_stop']
    )


def reported_wait(c, aid, reason, settings):
    """A wait the runner reports for an unstarted turn (its own memory hold, a login, its preparation). At the company
    stop, a turn not yet counted keeps the stop's reason, as a hold found here does in `reserve`."""
    from . import org_turns

    waiting(c, aid, org_turns.REASON if stopped(c, aid, settings) else reason)


def reserve(c, attempt, settings=None, *, harness_allocated=False):
    """Called inside the API writer transaction; two contenders cannot win the last place."""
    aid, rid = attempt['id'], attempt['runner_id']
    if attempt['stop_requested_at']:
        return {"reserved": False, "stop": True}
    # Admission precedes allocation. A runner with a real process keeps its existing grant: revoking it here
    # leaves that process alive and renewing, and its own memory can prevent the computer from ever recovering.
    place = c.execute("SELECT * FROM start_places WHERE attempt_id=?", (aid,)).fetchone()
    runner = c.execute("SELECT * FROM runners_with_state WHERE id=?", (rid,)).fetchone()
    person = from_person(c, attempt['job_id'])
    from . import org_turns

    if paused(runner) and not (harness_allocated and place and (place['start_until'] or '') > H.now()):
        # Before an earlier grant is honored: one given just before the pause must not start a turn after it.
        if stopped(c, aid, settings):
            waiting(c, aid, org_turns.REASON, place=place)
            return {'reserved': False, 'waiting': org_turns.REASON}
        waiting(c, aid, PAUSED, place=place)
        return {"reserved": False, "waiting": PAUSED}
    hold = computer_hold(c, rid, row=runner, person=person, harness_allocated=harness_allocated)

    if hold:
        if stopped(c, aid, settings):
            waiting(c, aid, org_turns.REASON, place=place)
            return {'reserved': False, 'waiting': org_turns.REASON}
        waiting(c, aid, hold[0], place=place)
        return {"reserved": False, "waiting": hold[1]}
    if place and place['start_until']:
        return {"reserved": place['start_until'] > H.now(), "start_until": place['start_until']}
    if stopped(c, aid, settings):
        waiting(c, aid, org_turns.REASON, place=place)
        return {'reserved': False, 'waiting': org_turns.REASON}
    # The bot's own limit is checked before the computer's: a turn held by its bot waits for the bot's turns, not for
    # a place, so it is not "computer busy" and does not hold the computer's other starts. This turn is already one of
    # the bot's turns (bot_held counts it), so the grant checks the others; a person's turn may take the person lane.
    bot_config = BS.one(c, attempt['bot_id'])
    bot_cap = bot_limit(H._json(bot_config[0], {}) if bot_config else {})
    if bot_cap is not None and bot_full(
        c, attempt['bot_id'], bot_cap, bot_held(c, attempt['bot_id'], exclude=aid), person=person, exclude=aid
    ):
        waiting(c, aid, BOT_WAIT, place=place)
        return {'reserved': False, 'waiting': BOT_WAIT}
    # A build turn waits for a build slot on its computer; a turn with no repo work is not counted and is not held here.
    if is_build(c, aid) and builds_held(c, rid, exclude=aid) >= build_limit(runner):
        waiting(c, aid, BUILD_WAIT, place=place)
        return {'reserved': False, 'waiting': BUILD_WAIT}
    # A parked turn bound to an owned plan checks max_live_turns before taking a start place, so waking parked turns
    # cannot burst past the plan's limit while parked turns themselves do not hold slots.
    from . import agent_subscriptions

    if agent_subscriptions.plan_at_limit(c, aid, attempt['handed_runtime']):
        waiting(c, aid, PLAN_WAIT, place=place)
        return {'reserved': False, 'waiting': PLAN_WAIT}
    if not harness_allocated and crowded(c, runner):
        waiting(c, aid, MEMORY_HOLD, place=place)
        return {'reserved': False, 'waiting': MEMORY_HOLD}
    capacity = turn_limit(runner) if person else routine_limit(runner)
    # Waiters ready to run take their turns by original claim order, a person's before any routine one. Login/lane
    # waiters are not ready yet. The order decides nothing on a full computer or for a person's turn, so it is read
    # only when it can.
    if sum(held(c, rid).values()) >= capacity or (
        not person
        and c.execute(
            "SELECT 1 FROM start_places p JOIN attempts a ON a.id=p.attempt_id "
            "WHERE a.runner_id=? AND a.state='leased' AND a.lease_until>? AND a.stop_requested_at IS NULL "
            "AND (p.wait_reason LIKE 'computer busy%' OR p.wait_reason=?) AND ((a.created_at,a.id)<(?,?) OR EXISTS("
            f"SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=a.job_id AND {H.in_person_name_sql()}"
            ")) LIMIT 1",
            (rid, H.now(), org_turns.REASON, attempt['created_at'], aid),
        ).fetchone()
    ):
        waiting(c, aid, 'computer busy', place=place)
        return {"reserved": False, "waiting": "computer busy"}
    until = H.shift(H.now(), seconds=START_SECONDS)
    c.execute(
        "INSERT INTO start_places(attempt_id,start_until,managed) VALUES(?,?,1) ON CONFLICT(attempt_id) "
        "DO UPDATE SET start_until=excluded.start_until,managed=1,wait_reason='',waiting_since=NULL",
        (aid, until),
    )
    return {"reserved": True, "start_until": until}


def summary(c, runner_id, settings, default=None, *, classify=True):
    """Four numeric counts and bounded, neutral reasons; no task, bot or login identity leaks. Pass one company
    Default across every computer in a listing (Health, Operations, /computers): without it each summary rebuilds
    pools/groups/spend while classifying queued bots.

    `classify=False` skips only claim_refusal for each queued bot (quota, readiness, sign-in, spend): Health below
    its warning level, where its stuck and queue checks already name why a bot is not starting. Paused bots, a busy
    computer and the turns of a late bot with a recorded refusal still read as waits."""
    from .read_cache import value

    return value(
        c,
        ("start_summary", runner_id, bool(classify)),
        lambda: _summaries(c, (runner_id,), settings, default, classify)[runner_id],
    )


def summaries(c, runner_ids, settings, default=None, *, classify=True):
    """`summary` for many computers in two scans. Each computer's counts are the ones `summary` would build
    on its own, including the same claim refusal for each queued bot (unless `classify=False`, as `summary`)."""
    from .read_cache import value

    ids = tuple(sorted({rid for rid in runner_ids if rid}))
    return value(c, ("start_summaries", ids, bool(classify)), lambda: _summaries(c, ids, settings, default, classify))


# A bot's unheld queued work by who it answers: (a person's messages, when the oldest other job was queued, when the
# oldest of a person's was), for the Turns line of a bot whose person lane is open.
PERSONS_QUEUED_SQL = (
    f"SELECT coalesce(sum({H.in_person_name_sql()}),0),min(CASE WHEN {H.in_person_name_sql()} THEN NULL ELSE "
    f"j.created_at END),min(CASE WHEN {H.in_person_name_sql()} THEN j.created_at END) FROM jobs j "
    "JOIN messages m ON m.id=j.message_id WHERE j.bot_id=? AND j.state='queued' AND j.held=0"
)

# The runner's own words for a leased turn's wait (models.py's closed list), as the Turns line says them. Installed
# runners send "pre-start requirements" while a turn's preparation (a fetch, its worktree, a lock) runs past its grace:
# said here as what it is, never as the whole cause (#3967 AC-8). The others already name their cause.
RUNNER_WAITS = {'pre-start requirements': 'its checkout to be prepared'}

# A queued job this old is asked why it waits even below the turns warning level (`classify=False`): Health puts a
# wait this old under Needs a look (health.turns_late), so it must have its real cause, never plain "queued" (#3967).
LATE_MINUTES = 15


def _queue_samples(c, runner_ids):
    """{(computer, bot): queued job ids}: up to PRIME_QUEUED jobs a computer, of its bots with a chosen payer. Each bot
    gets a chance to explain its queue before a single backlog uses the whole sample."""
    from .execution import PRIME_QUEUED

    out = {}
    for row in c.execute(
        "SELECT runner_id,bot_id,id FROM (SELECT *,row_number() OVER ("
        "PARTITION BY runner_id ORDER BY turn,created_at,id) place FROM ("
        "SELECT a.runner_id,j.bot_id,j.id,j.created_at,row_number() OVER ("
        "PARTITION BY a.runner_id,j.bot_id ORDER BY j.created_at,j.id) turn "
        "FROM assignments a JOIN jobs j ON j.bot_id=a.bot JOIN bots b ON b.id=a.bot AND b.state='active' "
        f"WHERE a.runner_id IN ({','.join('?' * len(runner_ids))}) AND j.state='queued' AND j.held=0 "
        "AND EXISTS (SELECT 1 FROM agent_subscriptions p WHERE p.bot=j.bot_id))) WHERE place<=? ORDER BY place",
        (*sorted(runner_ids), PRIME_QUEUED),
    ):
        out.setdefault((row['runner_id'], row['bot_id']), []).append(row['id'])
    return out


def _summaries(c, runner_ids, settings, default=None, classify=True):
    from . import performance
    from .batch_work import report, storage_error
    from .cloud_machines import ASLEEP, STALE, WAKE_SPENT, resting
    from .cloud_machines import waiting as machine_waiting

    out: dict[str, dict[str, Any]] = {
        rid: dict(running=0, starting=0, waiting=0, queued=0, start_seconds=START_SECONDS) for rid in runner_ids
    }
    groups = {rid: {} for rid in runner_ids}
    if not runner_ids:
        return out

    def add(rid, reason, count, since, code='', home=''):
        out[rid]['waiting'] += count
        old = groups[rid].setdefault(reason, {'reason': reason, 'count': 0, 'oldest': since})
        if code:
            old.setdefault('code', code)  # the claim's own code, for an agent reading its status (wait_reasons)
        if home:
            old.setdefault('home', home)  # the one computer holding its checkout or saved session: its fix opens it
        old['count'] += count
        old['oldest'] = min(old['oldest'], since)

    now = H.now()
    late = H.shift(now, minutes=-LATE_MINUTES)
    marks = ",".join("?" * len(runner_ids))
    for row in c.execute(
        "SELECT a.runner_id,a.state,a.created_at,a.lease_until,p.start_until,p.wait_reason,"
        "p.waiting_since,p.managed FROM attempts a JOIN jobs j ON j.id=a.job_id AND j.attempt_id=a.id "
        "LEFT JOIN start_places p ON p.attempt_id=a.id "
        f"WHERE a.runner_id IN ({marks}) AND a.state IN ('leased','running') AND j.state=a.state",
        runner_ids,
    ):
        rid = row['runner_id']
        if row['state'] == 'running':
            out[rid]['running'] += 1
        elif row['wait_reason']:
            reason = RUNNER_WAITS.get(row['wait_reason'], row['wait_reason'])
            add(rid, reason, 1, row['waiting_since'] or row['created_at'])
        elif row['lease_until'] > now and (not row['managed'] or (row['start_until'] or '') > now):
            out[rid]['starting'] += 1
        else:
            out[rid]['queued'] += 1
    from . import read_cache
    from . import roster_clock, runner_versions, wait_reasons
    from .execution import claim_refusal, continuation_run, people_only, prime_samples, queued_reasons

    runners = {
        row['id']: row for row in c.execute(f"SELECT * FROM runners_with_state WHERE id IN ({marks})", runner_ids)
    }
    statuses = performance.load_statuses(c, runner_ids)
    asleep = resting(c)
    holds = {}  # a computer's hold and its code, asked once and only for a computer with queued work
    full = None  # the computers whose disk is almost full, read once and only when work waits with no other reason
    labels = {}  # a computer's label, read once

    def asleep_words(bot):
        """A sleeping machine's words for its bot's work: that a wake for it ran nothing, when one did (#3967 AC-5)."""
        words = machine_waiting(c, bot)
        return words if words.startswith(WAKE_SPENT) else ASLEEP

    def home_of(refused, job_id=None, homes=None):
        """The one computer holding a refused job's checkout or saved session, by id, or ''."""
        if refused == 'continuation_home' and job_id and not homes:
            saved = continuation_run(c, job_id)
            homes = {saved['runner_id']} if saved else None
        return next(iter(homes)) if homes and len(homes) == 1 else ''

    def phrase(refused, job_id=None, homes=None):
        """The Turns line's words for a refusal (backend/wait_reasons.py), naming the computer that holds a task's
        checkout or a turn's saved session."""
        if refused == 'continuation_home' and job_id and not homes:
            saved = continuation_run(c, job_id)
            homes = {saved['runner_id']} if saved else None
        names = []
        for home in sorted(homes or ()):
            if home not in labels:
                found = c.execute("SELECT label FROM runners WHERE id=?", (home,)).fetchone()
                labels[home] = found['label'] if found else ''
            if labels[home]:
                names.append(labels[home])
        return wait_reasons.turns(refused, home=', '.join(names[:3]))

    recorded = None  # {bot: the refusal the scheduler last recorded}, read once on the first late bot

    def recent_refusals(queued):
        """The scheduler's recorded refusals (queue_refusals) still current, for the late bots among these rows."""
        from .queue_refusals import MAX_GAP_SECONDS, states

        fresh = H.shift(now, seconds=-MAX_GAP_SECONDS)
        bots = [row['bot_id'] for row in queued if row['oldest'] < late]
        return {bot: seen for bot, seen in states(c, bots).items() if seen.get('observed_at', '') >= fresh}

    # Each bot's declaration comes from the roster's shared map; a connection that cannot share it builds them here.
    configs = roster_clock.configs(c)
    declared, join = (BS.CONFIG, BS.JOIN) if configs is None else ("NULL", "")
    queued_rows = c.execute(
        f"SELECT a.runner_id,j.bot_id,j.held,count(*) n,min(j.created_at) oldest,{declared} AS config,"
        "b.state bot_state,EXISTS (SELECT 1 FROM agent_subscriptions p WHERE p.bot=j.bot_id) has_payer "
        "FROM jobs j JOIN assignments a ON a.bot=j.bot_id JOIN bots b ON b.id=j.bot_id "
        f"JOIN bot_config bc ON bc.bot=j.bot_id {join} WHERE a.runner_id IN (" + marks + ") AND j.state='queued' "
        "GROUP BY a.runner_id,j.bot_id,j.held",
        runner_ids,
    ).fetchall()
    if configs is not None:
        queued_rows = [{**dict(r), "config": configs[r["bot_id"]]} for r in queued_rows if r["bot_id"] in configs]
    payers = [
        row
        for row in queued_rows
        if row['has_payer']
        and not row['held']
        and row['bot_state'] == 'active'
        and row['runner_id'] in runners
        and row['runner_id'] not in asleep
    ]
    if not classify:
        # The recorded refusal is about a bot's oldest held job only: a late bot that has one is asked job by job, so
        # one turn's plan never counts for the turns behind it.
        if payers := [row for row in payers if row['oldest'] < late]:
            recorded = recent_refusals(queued_rows)
            payers = [row for row in payers if recorded.get(row['bot_id'], {}).get('runner_id') == row['runner_id']]
    asked = {(row['runner_id'], row['bot_id']) for row in payers}
    samples = _queue_samples(c, {rid for rid, _ in asked}) if asked else {}
    loads = None
    try:
        # Every computer's sampled jobs, read together before each is asked for its own reason.
        loads = prime_samples(c, settings, runners, {bot: samples.get((rid, bot), []) for rid, bot in asked})
    except Exception as exc:
        if storage_error(exc):
            raise
        report('computer queue check', None, exc, logger='tico.health')  # each bot below reads its own instead
    for row in queued_rows:
        rid = row['runner_id']
        oldest = row['oldest']
        runner = runners.get(rid)
        ready = read_cache.readiness(c, rid, runner['readiness']) if runner else {}
        why = 'bot paused' if row['bot_state'] != 'active' else ''
        code = 'paused' if why else ''
        home = ''
        if not why and row['held']:
            # A notice batch, digest or routine run its release policy holds (backend/wake_presets.py): no claim takes
            # it before its release, so it is not queued work the computer leaves waiting.
            add(rid, HELD_WAIT, row['n'], row['oldest'])
            continue
        if not why and rid not in asleep and runner_versions.holding_since(c, rid):
            add(rid, phrase("updating"), row['n'], row['oldest'], "updating")
            continue
        if not why and rid not in asleep and runner and paused(runner):
            add(rid, PAUSED, row['n'], row['oldest'])
            continue
        if not why and (rid in asleep or (rid, row['bot_id']) in asked):
            # Paid by follows the job's tool. A sleeping computer's reported readiness may also be stale.
            counted = 0
            sleeping = rid in asleep
            sample = None
            if not sleeping:
                sample = samples.get((rid, row['bot_id']), [])
                # A job can use its own plan or be snoozed independently of its neighbours.
                # Unsampled work stays queued. Only a confirmed refusal counts as a wait.
                out[rid]['queued'] += row['n'] - len(sample)
            if classify or not sleeping:
                try:
                    if sample is None or sample:
                        worktree_waits = {}
                        for job, refused in queued_reasons(
                            c,
                            settings,
                            rid,
                            row['bot_id'],
                            default,
                            ignore_refusals=STALE if sleeping else (),
                            sample=sample,
                            worktree_waits=worktree_waits,
                            loads=loads if (rid, row['bot_id']) in asked else None,
                        ):
                            if refused or sleeping:
                                job_id = job['id'] if 'id' in job.keys() else None
                                homes = worktree_waits.get(job_id)
                                reason = phrase(refused, job_id, homes) if refused else asleep_words(row['bot_id'])
                                home = home_of(refused, job_id, homes) if refused else ''
                                add(rid, reason, 1, job['created_at'], refused or '', home)
                                counted += 1
                except Exception as exc:
                    if storage_error(exc):
                        raise
                    report('computer queue check', row['bot_id'], exc, logger='tico.health')
            if counted == row['n']:
                continue
            if sleeping:
                add(rid, asleep_words(row['bot_id']), row['n'] - counted, row['oldest'])
                continue
            assert sample is not None
            count = len(sample) - counted
        else:
            count = row['n']
            lane = False
            if not why and runner and classify:
                refused, config = claim_refusal(
                    c, settings, runner, row['bot_id'], row['config'], False, ready, default=default
                )
                if people_only(refused, config):
                    # Its person lane is open: a person's message is claimed past the limit, the rest waits at it.
                    lane = True
                    persons, others_since, oldest = c.execute(PERSONS_QUEUED_SQL, (row['bot_id'],)).fetchone()
                    if count > persons:
                        add(rid, phrase(refused), count - persons, others_since, refused)
                    count, refused = persons, None
                why = phrase(refused) if refused else ''
                code = refused or ''
            if count and not why and runner and oldest and oldest < late:
                # The claim's bot-level check above names no job's hold, and below warning it is not asked at all
                # (it costs a claim's reads a bot on each Health poll). Work this old still has its real cause: the
                # refusal the scheduler last recorded for the bot (queue_refusals), read once for every bot here.
                # Only a checkout or saved session held on another computer asks the claim about that one job, to
                # name the computer.
                if recorded is None:
                    recorded = recent_refusals(queued_rows)
                seen = recorded.get(row['bot_id'])
                if (
                    seen
                    and seen.get('runner_id') == rid
                    and seen.get('reason')
                    and not (lane and seen['reason'] == 'bot_limit')
                ):
                    code = seen['reason']
                    homes = None
                    if code in wait_reasons.HOME_CODES and seen.get('job'):
                        try:
                            worktree_waits = {}
                            for job, refused in queued_reasons(
                                c,
                                settings,
                                rid,
                                row['bot_id'],
                                default,
                                sample=[seen['job']],
                                worktree_waits=worktree_waits,
                            ):
                                if refused == code:
                                    homes = worktree_waits.get(job['id'])
                        except Exception as exc:
                            if storage_error(exc):
                                raise
                            report('computer queue check', row['bot_id'], exc, logger='tico.health')
                    why = phrase(code, seen.get('job'), homes)
                    home = home_of(code, seen.get('job'), homes)
        if not count:
            continue
        if not why:
            if rid not in holds:
                hold = computer_hold(c, rid, status=statuses[rid], row=runners.get(rid))
                holds[rid] = (hold[0] if hold else '', '')
                if not hold:
                    if full is None:
                        full = full_disks(c, runner_ids)
                    if rid in full:
                        holds[rid] = (phrase('disk_full'), 'disk_full')
            why, code = holds[rid]
        if why:
            add(rid, why, count, oldest, code, home)
        else:
            out[rid]['queued'] += count
    for rid in out:
        out[rid]['waits'] = sorted(groups[rid].values(), key=lambda g: (g['oldest'], g['reason']))
    return out


def describe(counts):
    from .cloud_machines import WAKE_SPENT

    parts = [f"{counts['running']} running", f"{counts['starting']} starting"]
    now = H.parse_ts(H.now())
    for wait in counts['waits']:
        since = H.parse_ts(wait['oldest'])
        minutes = max(0, int((now - since).total_seconds() / 60)) if now is not None and since is not None else 0
        age = f"{minutes // 60} h" if minutes >= 60 else f"{minutes} min"
        reason = (
            "waiting: " + wait['reason']
            if wait['reason'].startswith(
                ('computer busy', 'computer not reporting', 'at ', 'asleep;', WAKE_SPENT, BUILD_WAIT, *TURNS_COLON)
            )
            else "waiting " + wait['reason']
            if wait['reason'].startswith('(code:')
            else "waiting for " + wait['reason']
        )
        parts.append(f"{wait['count']} {reason} (oldest {age})")
    if not counts['waiting']:
        parts.append('0 waiting')
    parts.append(f"{counts['queued']} queued")
    return ' · '.join(parts)
