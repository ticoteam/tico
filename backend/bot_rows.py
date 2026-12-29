"""What the bot list and a bot's page read about many bots at once: one query per kind of row for all
of them, then lookups, so a request costs about the same for 7 bots as for 90. Privacy checks that
are per task, job or message stay per row (backend/task_privacy.py); only the reading is shared.

A bot's queue counts live here too (`job_queues`): the one count of a bot's waiting work, on its page and in the bot
list. Health splits the same queue over every job (`health.queue_counts`)."""

import json

from . import task_privacy as privacy
from . import read_cache
from . import providers
from . import task_models
from .harnesses import is_external, resolve_harness
from .shared_bots import _json, follow, source_of
from .store import H

DEAD_IDS = 20  # dead job ids listed per bot


def _by(c, sql, slugs, key="bot"):
    """{row[key]: row} for `sql` with `{}` standing for the `IN (...)` of `slugs`."""
    out = {}
    for part in H.chunks(slugs):
        for row in c.execute(sql.format(",".join("?" * len(part))), part):
            out.setdefault(row[key], row)
    return out


def hours(since, now):
    a, b = H.parse_ts(since), H.parse_ts(now)
    return round((b - a).total_seconds() / 3600, 1) if a and b else None


def job_queues(c, who, bots, now=None):
    """{bot: {queued, held, quarantine_held, dead, uncertain, oldest_queued_hours, dead_ids}} for readable jobs: the one
    count of a bot's waiting work, on its page and in the bot list, so the two never disagree. A job behind a run
    nobody reviewed (`execution.unfenced_sql`) is `dead`, a job its wake preset holds is `held`, and a refusal-count
    hold is `quarantine_held`; only the rest is `queued`."""
    privacy.snapshot(c)
    actor = privacy.actor(who)
    rows = queue_job_rows(c, bots)
    # One privacy prime for every queued/uncertain message (and its attempt), not message_readable per row: the
    # status reads rebuild these counts on every poll.
    shown = {m["id"] for m in privacy.readable_messages(c, actor, [{"id": row["id"]} for row in rows])}
    privacy.prime_attempts(c, [row["job_attempt"] for row in rows if row["id"] in shown and row["job_attempt"]])
    memo = {}

    def keep(row):
        return row["id"] in shown and (
            not row["job_attempt"] or privacy.attempt_readable(c, actor, row["job_attempt"], memo)
        )

    out = tally_queues(bots, rows, now, keep)
    for q in out.values():
        del q["oldest_queued_at"], q["oldest_dead_at"], q["oldest_quarantine_at"]
    return out


def queue_job_rows(c, bots):
    """Every queued or uncertain job of these bots, oldest first, with whether the claim may hand it out (`free`) and
    whether a refusal-count hold keeps it (`quarantine_free`). Of its message, only the id: the privacy check reads
    each stored message by it, and a queue of long requests is not copied out for its counts."""
    from .execution import queued_task_sql, unfenced_sql
    from .task_quarantine import free_sql

    rows = []
    for part in H.chunks(list(bots)):
        marks = ",".join("?" * len(part))
        rows.extend(
            c.execute(
                f"SELECT m.id, j.id AS job_id, j.bot_id AS job_bot, j.state AS job_state, j.created_at AS job_created, "
                f"j.held AS job_held, j.attempt_id AS job_attempt, {unfenced_sql()} AS free, "
                f"{free_sql(queued_task_sql())} AS quarantine_free FROM jobs j "
                "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
                f"WHERE j.state IN ('queued','uncertain') AND j.bot_id IN ({marks}) ORDER BY j.created_at, j.id",
                part,
            )
        )
    return rows


def tally_queues(bots, rows, now, keep):
    """Split `rows` (queue_job_rows) per bot into queued, held, quarantine_held, dead and uncertain, with the oldest
    queued, dead and quarantine-held job's time. `keep(row)` leaves out a row the reader may not see."""
    now = now or H.now()
    out = {
        b: {
            "queued": 0,
            "held": 0,
            "quarantine_held": 0,
            "dead": 0,
            "uncertain": 0,
            "oldest_quarantine_at": None,
            "oldest_queued_hours": None,
            "oldest_queued_at": None,
            "oldest_dead_at": None,
            "dead_ids": [],
        }
        for b in bots
    }
    stopped = {b: set() for b in bots}
    for row in rows:
        if keep and not keep(row):
            continue
        q = out[row["job_bot"]]
        if row["job_state"] == "uncertain":
            # Counted per stopped run: requests folded into one run share its attempt and are one run to a person.
            key = row["job_attempt"] or row["job_id"]
            if key not in stopped[row["job_bot"]]:
                stopped[row["job_bot"]].add(key)
                q["uncertain"] += 1
        elif not row["quarantine_free"]:
            q["quarantine_held"] += 1
            q["oldest_quarantine_at"] = q["oldest_quarantine_at"] or row["job_created"]
        elif not row["free"]:
            q["dead"] += 1
            q["oldest_dead_at"] = q["oldest_dead_at"] or row["job_created"]
            if len(q["dead_ids"]) < DEAD_IDS:
                q["dead_ids"].append(row["job_id"])
        elif row["job_held"]:
            q["held"] += 1
        else:
            q["queued"] += 1
            q["oldest_queued_at"] = q["oldest_queued_at"] or row["job_created"]
    for q in out.values():
        q["oldest_queued_hours"] = hours(q["oldest_queued_at"], now)
    return out


def _live_runs(c, slugs):
    """{bot: (task ids, conversation ids)} that a run of the bot is working now: its lease is still renewed
    (task_wakes.live_run, for many bots in one read)."""
    out = {slug: (set(), set()) for slug in slugs}
    now = H.now()
    for part in H.chunks(slugs):
        for bot, wake_key, conversation in c.execute(
            "SELECT j.bot_id, m.wake_key, m.conversation_id FROM jobs j JOIN attempts a ON a.id = j.attempt_id "
            "JOIN messages m ON m.id = j.message_id WHERE a.state IN ('leased','running') AND a.lease_until > ? "
            f"AND j.bot_id IN ({','.join('?' * len(part))})",
            (now, *part),
        ):
            tasks, conversations = out[bot]
            if wake_key:
                tasks.add(str(wake_key).split(":", 1)[0])
            if conversation:
                conversations.add(conversation)
    return out


def _never_its_turn(c, tasks_by_bot):
    """(task ids, bots) whose tasks cannot be headlined as their owner bot's turn, so what they wait on need not be
    worked out for a count of those turns (waiting_on.of): a snooze comes before every other wait, or the blocker
    that hides it does, and a turn of a bot that cannot run is a Paused wait."""
    from . import task_wakes

    bots = [bot for bot, tasks in tasks_by_bot.items() if any(row.get("pipeline_id") for row in tasks)]
    if not bots:
        return set(), set()
    snoozed = {row[0] for row in c.execute("SELECT task_id FROM snoozes WHERE ended_at IS NULL")}
    task_wakes.prime_bots(c, ["bot:" + bot for bot in bots])
    return snoozed, {bot for bot in bots if task_wakes.cannot_run(c, "bot:" + bot)}


def task_flow(c, tasks_by_bot, who=None):
    """{bot: {"going", "waiting"}} over each bot's open tasks the reader may see: `going` has a live run, `waiting` is
    the bot's turn with nothing running (it is woken by the never-stuck check). A task that waits on a person,
    another task or room counts in neither. What a task waits on is read only for the tasks it decides: the readable
    ones with no live run, on the engine (one off it waits on nothing, waiting_on_many), which a snooze or a bot that
    cannot run does not settle already (`_never_its_turn`), not every open task."""
    from . import counsel

    # A person acting as themselves reads every company task but a copied page's (hubdb.task_private_readable), so only
    # their private tasks and those copies are checked one by one. A run or a bot is checked on every task.
    plain = who is not None and H.is_human(who.actor) and not (who.attempt_id or who.task_actor)
    copies = counsel.page_copies(c) if plain else {}
    live = _live_runs(c, list(tasks_by_bot))
    snoozed, stopped = _never_its_turn(c, tasks_by_bot)
    going, pending = {}, {}
    for bot, tasks in tasks_by_bot.items():
        running, rooms = live.get(bot, (set(), set()))
        going[bot], pending[bot] = 0, []
        for row in tasks:
            company = plain and row["private"] == 0 and row["id"] not in copies
            if who is not None and not company and not privacy.task_readable(c, who, row):
                continue
            if row["id"] in running or (row.get("conversation_id") and row["conversation_id"] in rooms):
                going[bot] += 1
            elif row.get("pipeline_id") and bot not in stopped and row["id"] not in snoozed:
                pending[bot].append(row["id"])
    every = [tid for ids in pending.values() for tid in ids]
    waits = H.task_waits(c, every) if every else {}
    out = {}
    for bot in tasks_by_bot:
        waiting = 0
        for tid in pending[bot]:
            first = (waits.get(tid) or [None])[0]
            if first is not None and first.state == "bot" and first.who == "bot:" + bot:
                waiting += 1
        out[bot] = {"going": going[bot], "waiting": waiting}
    return out


def owned_open_tasks(c, bots, visible_sql=None, asks=False):
    """The open tasks `bots` own, as dicts of waiting_on.SLIM_TASK_COLUMNS, read as one row of JSON (as
    privacy.status_tasks reads its own, for the same reason). `visible_sql` leaves out the private tasks it refuses.
    `asks` adds what a status counts (privacy.STATUS_TASK_COLUMNS) and leaves none out, since a status is hidden for a
    private task its reader may not read: `shown` is then whether `visible_sql` lets the row through."""
    from . import waiting_on as W

    # The rule narrows private tasks alone: it also hides a company task a bot they may not read asked for, which
    # `task_flow` counts. `task_flow` still checks each private task it leaves.
    rule = f"(coalesce(private,1)=0 OR ({visible_sql}))" if visible_sql else "1"
    if asks:
        extra = [name for name in W.SLIM_TASK_COL_NAMES if name not in privacy.STATUS_TASK_COLUMNS.split(",")]
        names = [*privacy.STATUS_TASK_COLUMNS.split(","), *extra, "shown"]
        select, where = ",".join([privacy.STATUS_TASK_SELECT, *extra, f"{rule} AS shown"]), ""
    else:
        names = list(W.SLIM_TASK_COL_NAMES)
        select, where = W.SLIM_TASK_COLUMNS, f" AND {rule}"
    # `||''`: the asks are JSON made in this statement, which json_array would nest as a list, not as their text.
    packed = ",".join("askers||''" if name == "askers" else name for name in names)
    out = []
    for part in H.chunks(bots):
        found = c.execute(
            f"SELECT json_group_array(json_array({packed})) FROM (SELECT {select} FROM tasks WHERE owner_id IN "
            f"({','.join('?' * len(part))}) AND status='open'{where})",
            ["bot:" + bot for bot in part],
        ).fetchone()[0]
        out += [dict(zip(names, values, strict=True)) for values in json.loads(found)]
    return out


def status_inputs(c, bots, owned):
    """privacy.status_inputs for `bots`, given the open tasks they own (`owned_open_tasks` with `asks`), which are not
    read a second time."""
    out = {bot: {"tasks": []} for bot in bots}
    asked, read = {"bot:" + bot for bot in bots}, {task["id"] for task in owned}

    def add(tasks):
        for task in tasks:
            for party in {task["owner_id"], task["requester_id"]} & asked:
                out[H.actor_id(party)]["tasks"].append(task)

    add(owned)
    for part in H.chunks(bots):
        actors = ["bot:" + bot for bot in part]
        # The first list is whose open tasks to read: nobody's, as those are `owned`.
        rest = privacy.status_tasks(c, f" IN ({','.join('?' * len(part))})", [None] * len(part) + actors * 3)
        add(task for task in rest if task["id"] not in read)
        read.update(task["id"] for task in rest)
        if len(part) > 1:  # one bot's status reads its one task itself
            privacy._prime_focus(c, part, out)
    return out


class BotRows:
    def __init__(self, c, who, slugs, readable, activity=True, fields=None, visible_sql=None):
        """`slugs`: the bots shown; `readable`: those the caller may read, whose activity is read too unless
        `activity` is False. `fields`: the activity fields the answer keeps (GET /api/v2/bots?fields=), None for all;
        only what those need is read. `visible_sql`: `who`'s task rule (Auth.task_sql), which leaves the private tasks
        they may not read out of the query for `task_flow`."""
        privacy.snapshot(c)
        self.slugs = slugs = list(dict.fromkeys(slugs))
        read = [slug for slug in slugs if slug in readable]
        wanted = None if fields is None else set(fields)
        self.wants = lambda *names: wanted is None or any(name in wanted for name in names)
        self.configs = {r["bot"]: r for r in read_cache.configs(c, slugs)}
        self._declared = {}  # each config parsed once for the whole answer (`declared`)
        # The originals of shared bots, which a branch follows.
        sources = {source_of(self.declared(slug)) for slug in self.configs} - {""} - set(self.configs)
        self.configs.update({r["bot"]: r for r in read_cache.configs(c, sources)})
        self.humans = {row["id"]: row for row in H.humans(c)}
        # A bot's activity (its computer, status, queue and tasks) is read only for the bots the caller may read, and
        # not at all for an answer that leaves it out (`activity=False`: GET /api/v2/bots?fields= naming none of it).
        self.assignments, self.draining, self.scopes, self.statuses, self.status_inputs = {}, set(), {}, {}, {}
        self.queued, self.notes, self.task_flow = {}, {}, {}
        if read and activity:
            if self.wants("assignment", "online"):
                self.assignments = _by(
                    c,
                    "SELECT a.bot,a.runner_id,a.generation,r.label,r.owner_id,r.last_seen_at,"
                    "r.revoked_at,EXISTS(SELECT 1 FROM assignment_pins p WHERE p.bot=a.bot) AS pinned "
                    "FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
                    "WHERE a.bot IN ({})",
                    read,
                )
            if self.wants("draining", "claim_scoped", "claim_task"):
                controls = _by(
                    c,
                    "SELECT bot,draining,claim_task FROM bot_control "
                    "WHERE (draining=1 OR claim_task IS NOT NULL) AND bot IN ({})",
                    read,
                )
                if self.wants("draining"):
                    self.draining = {bot for bot, row in controls.items() if row["draining"]}
                if self.wants("claim_scoped", "claim_task"):
                    self.scopes = {bot: row["claim_task"] for bot, row in controls.items() if row["claim_task"]}
                    if self.wants("claim_task") and self.scopes:
                        # For the reader's check on each scoped task (H.task_untagged), which reads none of its tags.
                        H.prime_tasks(c, list(self.scopes.values()), with_tags=False)
            if self.wants("status"):
                self.statuses = _by(c, "SELECT * FROM bot_status WHERE bot IN ({})", read)
                # Read with the flow's tasks below when both are asked for.
                if not self.wants("task_flow"):
                    self.status_inputs = privacy.status_inputs(c, list(self.statuses))
            if self.wants("queued"):
                # Work that will run, not work fenced behind a run nobody reviewed.
                self.queued = {slug: q["queued"] for slug, q in job_queues(c, who, read).items()}
            if self.wants("notes"):
                self.notes = H.notes_waiting_counts(c, read, limit=500)
            if self.wants("task_flow"):
                from . import waiting_on as W

                asks = self.wants("status") and bool(self.statuses)
                stored = owned_open_tasks(c, read, visible_sql, asks)
                if asks:
                    self.status_inputs = status_inputs(c, list(self.statuses), stored)
                    stored = [task for task in stored if task["shown"]]
                tasks = {}
                for task in stored:
                    tasks.setdefault(H.actor_id(task["owner_id"]), []).append(task)
                # Prime only the slim wait cache (never SELECT *), so waiting_on_many reuses these rows directly.
                W.prime_slim_tasks(c, stored)
                self.task_flow = task_flow(c, {slug: tasks.get(slug, []) for slug in read}, who)
            if self.wants("agent", "online"):
                external_slugs = [slug for slug in read if self.external_harness(slug)]
                if external_slugs:
                    from . import agents

                    agent_rows = _by(c, "SELECT * FROM agents WHERE bot IN ({})", external_slugs)
                    read_cache.prime(c, agents.ROW_SQL, {(slug,): agent_rows.get(slug) for slug in external_slugs})
        self.goals = {}
        for part in H.chunks(slugs if activity and self.wants("goal_active") else []):
            for row in c.execute(
                "SELECT bot,conversation_id FROM chat_goals WHERE status='active' AND bot IN "
                f"({','.join('?' * len(part))})",
                part,
            ):
                self.goals.setdefault(row["bot"], []).append(row["conversation_id"])

    def config(self, slug):
        """The bot's bot_config row, or None."""
        return self.configs.get(slug)

    def declared(self, slug):
        """shared_bots.declared, from the rows read: parsed once and shared, so a caller must not change it."""
        if slug not in self._declared:
            row = self.configs.get(slug)
            self._declared[slug] = (_json(row["config"]) or {}) if row else {}
        return self._declared[slug]

    def providers(self, c, settings):
        """The company's choice of providers (providers.load), read once for every bot in the answer."""
        if not hasattr(self, "_providers"):
            self._providers = providers.load(c, settings)
        return self._providers

    def ok_askers(self, c):
        """The bots of the answer that have asked a person for an OK (task_models.ok_askers), read once, when first
        asked for."""
        if not hasattr(self, "_ok_askers"):
            self._ok_askers = task_models.ok_askers(c, self.slugs)
        return self._ok_askers

    def tool_reads(self, c, settings):
        """What a warning about a cheaper task model reads of the bots' tools (task_models.tool_reads), read once for
        every bot of the answer whose task model is below its own, when first asked for."""
        if not hasattr(self, "_tool_reads"):
            cheaper = []
            for slug in self.slugs:
                config = follow(c, slug, self.declared(slug), self.config)
                choice = task_models.of(config)
                if choice and task_models.below_minimum(self.model(c, settings, config), choice):
                    cheaper.append(slug)
            self._tool_reads = task_models.tool_reads(c, cheaper)
        return self._tool_reads

    def model(self, c, settings, declared):
        """The model a bot with config `declared` runs on (providers.bot_choice), the company's choice read once."""
        return providers.bot_choice(c, settings, declared, self.providers(c, settings))[1]

    def human(self, pid):
        """H.human, from the rows read."""
        return self.humans.get(H.actor_id(pid))

    def external_harness(self, slug):
        """agents.external_harness, from the rows read."""
        config = self.declared(slug)
        return resolve_harness(config) if is_external(config) else None
