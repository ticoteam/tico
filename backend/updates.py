"""Updates: each bot's static Alignment snapshot, written on its own cadence (`every_hours`, 0 for off, a week by
default).

"All bots report in ... a way to both wake all bots make sure they are unstuck and make sure they make progress."
"We should create a queue and get updates from the bots one at a time. These aren't really time
sensitive so it can take a while."

- Cadence is a per-bot time to live: a bot's latest update is fresh until its last post (or its last request, so a bot
  that never answers is not asked again at once) plus `every_hours`. Then it is due (`is_due`).
- `update_queue`: one row per due bot and day, sent one at a time (the next only once the last has posted or its run
  ended), so updates never crowd out real work on a Mac. A row is put back in place when the bot is due again the same
  day. Among the due bots only, the deepest on the org chart go first and the stalest first among equals, so a
  manager's request usually lands after its due reports have posted. A bot that is paused, busy, or waiting out a usage
  limit or its plan is passed over, never waited for: its manager is asked with what is in. A request is a Tico notice
  to the bot, which queues its run like any message; the facts it needs ride along.
- `updates`: what a bot posted, one per author and day (a second post that day replaces the first). Older rows keep
  `daily` or `weekly` as their kind and are read, never rewritten.
- A manager's request carries each readable direct report's latest update with its date, whatever that report's own
  cadence: an hourly manager never wakes a weekly report, it reads what the report last wrote.
- The update turn is bounded: a short cleanup of the bot's own stale tasks (`quiet_tasks`), a check-in per
  goal, at most one task moved to the top or filed, and the update. The work itself runs later on normal budgets.
- An owner can ask every bot to redo a past day (`redo`), and a redone request is sent like a new one.
- People write no updates: an update is a bot's. Rows people's drafts left behind (`human:<id>`) are no reader's, and
  one flagged `meetings` (its facts held a meeting summary) stays out for anyone who may not read meetings
  (`meeting_reader`), whatever else changes.
- An update takes no replies and no read marks: to talk about one, open the bot's chat.
"""

import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import ci_runs, maintenance_limits, run_triggers, runner_online
from .store import H, Problem

ZONE = ZoneInfo("America/Los_Angeles")
START_HOUR = 5  # the pump queues due bots from 05:00 Pacific
RUN_LIMIT_S = 75 * 60  # a request whose run has not ended in this long is given up on
PICKUP_LIMIT_S = 20 * 60  # ...and one no computer picked up in this long: move on (it may still post later)
KIND = "update"  # the kind every new update and request is written as; older rows keep daily or weekly
ALREADY_POSTED = "it had posted since it was due"
# A queued request's reason while its bot waits out a usage limit or its Paid by plan: it stays queued and is asked once
# the bot can run; the rest of the queue goes on without it.
WAIT_PREFIX = "waiting: "
PAYER_WAITS = ("payer_wait", "cooling_off")
ONBOARDING_WAIT = "it was still onboarding"
BUSY_WAIT = "it was busy with other work"
QUEUED_WORK_WAIT = "it had other work waiting to start"
OFFLINE_WAIT = "its assigned computer was offline"
WAKE_LIMIT_WAIT = "Maintenance reached its wake limit"
QUEUE_EXPIRED = "the update queue did not reach it before the day ended"
CLEANUP_MAX = 8  # stale tasks the update turn's cleanup lists
TEAM_BODY_CHARS = 300  # a report's update as its manager's request quotes it
# An update's shape (three bullets of work, plus any `Blocked:` and `Suggestion:` bullets) is asked for in the request
# the writer reads (`_post_step`), never checked at the door: rewriting for a linter cost bots whole runs. A post is
# refused only when it is empty or past MAX_CHARS. `format_version` records the request a post was written under.
FORMAT_VERSION = 2
BULLETS_MAX = 3
LIMITS = {"words": 90, "bullet": 25}
MAX_CHARS = 8000  # a sanity bound on one post, far past the shape the request asks for
MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def local_now(at=None):
    at = at or H.parse_ts(H.now())
    return at.astimezone(ZONE)


def today(at=None):
    return local_now(at).date().isoformat()


EVERY_HOURS = (0, 720)  # how often a bot writes its update, in hours (update_settings.every_hours); 0 is off
EVERY_HOURS_DEFAULT = 168
# The stored cadence: hours, else a cadence kept in days before hours (the migration copies it; read here too).
HOURS_SQL = "coalesce(s.every_hours, s.every_days * 24, %d)" % EVERY_HOURS_DEFAULT


def settings(c, bot):
    # The Rules Owner speaks only on the private task it was asked to read; it cannot publish an update.
    if bot == H.RULES_OWNER:
        return {"every_hours": 0}
    row = c.execute(f"SELECT {HOURS_SQL} FROM update_settings s WHERE s.bot=?", (bot,)).fetchone()
    return {"every_hours": row[0] if row else EVERY_HOURS_DEFAULT}


def cadences(c, bots):
    """`settings(c, bot)["every_hours"]` for each of `bots`, in one read; the Rules Owner never writes one."""
    bots = sorted(set(bots) - {H.RULES_OWNER})
    if not bots:
        return {}
    held = dict(
        c.execute(
            f"SELECT s.bot, {HOURS_SQL} FROM update_settings s WHERE s.bot IN (" + ",".join("?" * len(bots)) + ")",
            bots,
        ).fetchall()
    )
    return {bot: held.get(bot, EVERY_HOURS_DEFAULT) for bot in bots}


def set_settings(c, bot, every_hours):
    if bot == H.RULES_OWNER and every_hours:
        raise Problem(
            "updates_unavailable", "The Rules Owner speaks only on its own task and cannot publish updates", 422
        )
    if (
        isinstance(every_hours, bool)
        or not isinstance(every_hours, int)
        or not EVERY_HOURS[0] <= every_hours <= EVERY_HOURS[1]
    ):
        raise Problem("every_hours", "every_hours is a whole number of hours from 0 (off) to 720", 422)
    c.execute(
        "INSERT INTO update_settings(bot,every_hours) VALUES(?,?) ON CONFLICT(bot) DO UPDATE SET "
        "every_hours=excluded.every_hours",
        (bot, every_hours),
    )
    return {"every_hours": every_hours}


def _clocks(c, bots=None):
    """{bot: (every_hours, last)} for every active bot that publishes updates (or only `bots`): `last` is its latest
    post or scheduled request, whichever is later, or None. A request counts from when it was asked (`asked_at`, kept
    through a retry or a redo of its row) or sent; a redo's own send is not a scheduled ask."""
    where, args = "b.state='active' AND b.id<>?", [H.RULES_OWNER]
    if bots is not None:
        where += " AND b.id IN (" + ",".join("?" * len(bots)) + ")"
        args += list(bots)
    rows = c.execute(
        f"SELECT b.id, {HOURS_SQL} AS hours, "
        "(SELECT max(coalesce(u.updated_at, u.created_at)) FROM updates u WHERE u.bot=b.id) AS posted, "
        "(SELECT max(max(coalesce(q.asked_at,''), CASE WHEN q.redo=0 THEN coalesce(q.sent_at,'') ELSE '' END)) "
        "FROM update_queue q WHERE q.bot=b.id) AS asked "
        f"FROM bots b LEFT JOIN update_settings s ON s.bot=b.id WHERE {where}",
        args,
    ).fetchall()
    return {r["id"]: (r["hours"], max(r["posted"] or "", r["asked"] or "") or None) for r in rows}


def _expired(hours, last, now):
    return bool(hours) and (last is None or last <= H.shift(now, hours=-hours))


def is_due(c, author, now=None):
    """Whether this bot's latest update has gone stale: its cadence is on and has passed since its last post or
    request."""
    hours, last = _clocks(c, [author]).get(author, (0, None))
    return _expired(hours, last, now or H.now())


def due_bots(c, now=None):
    """Every active bot whose update is stale now, with when it last posted or was asked: {bot: last}."""
    now = now or H.now()
    return {bot: last for bot, (hours, last) in _clocks(c).items() if _expired(hours, last, now)}


# ----------------------------------------------------------------------------- the org chart
def _chart(c):
    from . import views

    archived = {r["id"] for r in H.bot_roster(c) if r["state"] == "archived"}
    return views.roster(c), views.entries(c), archived


def direct_reports(c, author, chart=None):
    """The authors one level below this one on the org chart: bot ids and `human:<id>`. `chart` is
    `_chart(c)` when the caller already read it (the queue reads it once a step, not once a report)."""
    from . import goals as G

    roster, entries, archived = chart or _chart(c)
    return [
        a if H.actor_kind(a) == "human" else H.actor_id(a)
        for a in G.reports_of(author_actor(author), roster, entries, archived, True)
    ]


def depths(c, slugs):
    """Each bot's depth on the org chart, counting the bots above it (the people above do not
    post through the queue), so the deepest are asked first."""
    from . import people as P

    roster, entries, archived = _chart(c)
    out, bare = {}, True
    for slug in slugs:
        n, parent, seen = 0, P.org_parent("bot", slug, roster, entries, archived, bare), set()
        while parent.startswith("b:") and parent not in seen:
            seen.add(parent)
            n += 1
            parent = P.org_parent("bot", parent[2:], roster, entries, archived, bare)
        out[slug] = n
    return out


def visible_authors(c, auth, who, mine=False, scope=None):
    """The bots whose updates `who` may read: the bots they have Read on. With `mine`, only the bots they operate (for
    the owner, also bots with no operator), the Alignment page's My bots filter. With `scope=direct`, only their direct
    reports on the org chart: the one level that alerts. The feed and the Updates chat's turn (backend/updates_chat.py)
    read through this."""
    from . import goals as G
    from . import views

    readable = {slug for slug, level in auth.bot_accesses(c, who).items() if level["read"]}
    if mine:
        pid = H.actor_id(who.actor)
        operators = {r[0]: r[1] for r in c.execute("SELECT bot, owner_id FROM bot_config")}
        readable = {
            slug for slug in readable if operators.get(slug) == pid or (not operators.get(slug) and who.role == "owner")
        }
    if scope == "direct":
        archived = H.archived_bots(c)
        reports = G.reports_of(who.actor, views.roster(c), views.entries(c), archived, True)
        readable &= {H.actor_id(a) for a in reports if H.actor_kind(a) == "bot"}
    return readable


def restricted_bots(c):
    """The bots not every member may read: their tasks stay out of another bot's request (`_hidden_for`)."""
    from . import bot_access as A

    return {
        r["bot"]
        for r in c.execute("SELECT bot, access FROM bot_config WHERE access IS NOT NULL")
        if not A.document(r["access"])["read"]["everyone"]
    }


def readable_reports(c, author, chart=None):
    """The bot reports whose updates go into this bot's request, less the ones it may not read
    (`Auth.unreadable_bots`)."""
    from . import teammate_access
    from .auth import Identity

    bots = [a for a in direct_reports(c, author, chart) if not is_person(a)]
    levels = teammate_access.bot_levels(c, Identity(H.bot_actor(author), "bot"), bots) if bots else {}
    return [a for a in bots if levels.get(a, {}).get("read")]


def _span_hours(c, author, every_hours=None):
    """How far back a request reads: the bot's cadence, or a week while it is off (a redo still asks)."""
    hours = settings(c, author)["every_hours"] if every_hours is None else every_hours
    return hours or EVERY_HOURS_DEFAULT


def window(c, author, every_hours=None):
    """Where a bot's request counts from: its latest post, but never more than its cadence ago."""
    floor = H.shift(H.now(), hours=-_span_hours(c, author, every_hours))
    last = c.execute("SELECT max(coalesce(updated_at, created_at)) FROM updates WHERE bot=?", (author,)).fetchone()[0]
    return max(last or floor, floor)


def request_window(c, author, day, redo=False, every_hours=None):
    """(since, until) a request for `day` reads its facts in: from its `window` with no end, or for a redo the cadence
    up to that day's end (at least the day itself), so nothing posted or run after the day leaks into a historical
    rewrite. Every fact a request reads (finished tasks, run counts, goal signals, reports' updates) keeps both."""
    if not redo:
        return window(c, author, every_hours), "9999"
    end = datetime.combine(datetime.fromisoformat(day).date() + timedelta(days=1), datetime.min.time(), ZONE)
    utc = lambda at: at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return utc(end - timedelta(hours=max(24, _span_hours(c, author, every_hours)))), utc(end)


def team_updates(c, author, reports=None, until="9999"):
    """Each readable direct report's latest update posted before `until`, whatever its age, for a manager's request:
    the manager writes from what its reports last wrote, and never wakes one whose update is still fresh."""
    reports = readable_reports(c, author) if reports is None else reports
    if not reports:
        return []
    latest = {}
    for report in reports:
        row = c.execute(
            "SELECT id, bot, day, body, meetings, coalesce(updated_at, created_at) AS at FROM updates "
            "WHERE bot=? AND coalesce(updated_at, created_at)<? ORDER BY coalesce(updated_at, created_at) DESC, id DESC LIMIT 1",
            (report, until),
        ).fetchone()
        if row:
            latest[report] = dict(row)
    return [latest[a] for a in reports if a in latest]


def steering_lines(c, author, reports, since, until="9999"):
    """One count-only line per readable bot report over the manager's window [`since`, `until`), for it to steer by:
    its latest goal signal, its runs and how many changed nothing, and its open shared tasks linked to no goal (as they
    are now). No spend."""
    shared = shared_tasks_sql(_hidden_for(c, author))
    out = []
    for report in reports:
        actor = H.bot_actor(report)
        signal = c.execute(
            "SELECT k.signal, k.created_at FROM goal_checkins k JOIN goals g ON g.id=k.goal_id "
            "WHERE g.owner_id=? AND k.signal IS NOT NULL AND k.created_at<? ORDER BY k.created_at DESC LIMIT 1",
            (actor, until),
        ).fetchone()
        runs, idle = c.execute(
            "SELECT count(*), coalesce(sum(did_nothing=1),0) FROM attempts WHERE bot_id=? AND created_at>=? "
            "AND created_at<?",
            (report, since, until),
        ).fetchone()
        unlinked = c.execute(
            f"SELECT count(*) FROM tasks WHERE owner_id=? AND status='open' AND coalesce(goal_id,'')='' AND {shared}",
            (actor,),
        ).fetchone()[0]
        said = f"{signal['signal'].replace('_', ' ')} ({signal['created_at'][:10]})" if signal else "no check-in"
        out.append(f"{_label(c, report)} — {said} — {runs} runs / {idle} no-change — {unlinked} unlinked open tasks")
    return out


def _label(c, author):
    bot = H.bot(c, author) or {}
    return bot.get("display_name") or bot.get("slug") or author


# ----------------------------------------------------------------------------- the queue
DEPTH_BAND = 10_000  # more bots than one build ever queues


def build_queue(c, day):
    """Queue every bot that is due now (`due_bots`) and has no request queued or out, as `day`'s request: deepest on
    the org chart first, the stalest first among equals. A bot asked earlier that day has its row put back in place.
    Each build is a wave ranked after every request already in the queue, so a report due again every hour never
    jumps ahead of a manager still waiting from an earlier wave."""
    due = due_bots(c)
    if not due:
        return 0
    open_ = {r[0] for r in c.execute("SELECT DISTINCT bot FROM update_queue WHERE state IN ('queued','sent')")}
    due = {bot: last for bot, last in due.items() if bot not in open_}
    if not due:
        return 0
    depth = depths(c, list(due))
    order = sorted(due, key=lambda bot: (-depth[bot], due[bot] or "", bot))
    deepest = depth[order[0]]
    wave = c.execute("SELECT coalesce(max(rank), 0) + 1 FROM update_queue").fetchone()[0]
    for n, bot in enumerate(order):
        # Deepest first within the wave: its depth's band below the deepest, then its place in this build.
        requeue(c, bot, day, wave + (deepest - depth[bot]) * DEPTH_BAND + n, None, redo=0)
    return len(order)


def cycle_done(c, day):
    """Whether `day` has nothing left to send or settle: no request for it is queued or out. The Update step is pending
    until this is true; Maintenance asks it on each tick and at the end of a run."""
    return (
        c.execute("SELECT 1 FROM update_queue WHERE day=? AND state IN ('queued','sent') LIMIT 1", (day,)).fetchone()
        is None
    )


def _work_wait(c, bot):
    unheld = H.unheld_sql("jobs")
    if c.execute(
        f"SELECT 1 FROM jobs WHERE bot_id=? AND state IN ('leased','running','input') AND {unheld} LIMIT 1",
        (bot,),
    ).fetchone():
        return BUSY_WAIT
    if not c.execute(
        f"SELECT 1 FROM jobs WHERE bot_id=? AND state='queued' AND {unheld} LIMIT 1",
        (bot,),
    ).fetchone():
        return None
    computer = c.execute(
        "SELECT r.last_seen_at FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
        "WHERE a.bot=? AND r.revoked_at IS NULL",
        (bot,),
    ).fetchone()
    if computer and not runner_online.is_online(computer["last_seen_at"]):
        return OFFLINE_WAIT
    return QUEUED_WORK_WAIT


def _would_wait(c, bot):
    """The words for why this bot's next turn would wait now (a usage limit on the login it signs in with), else None.
    Its Paid by plan's wait is per job, so it is judged on the sent job in `settle_sent`."""
    from . import holds

    if kind := holds.why(c, bot, kinds=(holds.USAGE_LIMIT,)):
        return holds.words(c, bot, kind, None)
    return None


def _queue_wait(c, bot, parked):
    if bot in parked:
        return ONBOARDING_WAIT
    if wait := _would_wait(c, bot):
        return WAIT_PREFIX + wait
    if wait := _work_wait(c, bot):
        return wait
    if not maintenance_limits.allow(c, bot):
        return WAKE_LIMIT_WAIT
    return None


def _job_waiting(c, bot, job_id):
    """Whether the claim's last look at this bot's queued work found this very job waiting on its Paid by plan or a
    usage limit (queue_refusals, the observation Health and the chat read). A refusal of another of its jobs says
    nothing of this one."""
    from . import queue_refusals

    seen = queue_refusals.state(c, bot)
    return bool(job_id) and seen.get("job") == job_id and seen.get("reason") in PAYER_WAITS


def meeting_reader(who):
    """Whether `who` may read an update flagged `meetings`: the owner, or a person with an email on file, the
    same callers backend/sql.py lets read meetings. No bot, restricted or not, and no member without an email."""
    return who.role == "owner" or (who.role == "human" and bool((who.email or "").strip()))


def withheld(c, who, uid):
    """Whether this update is kept from `who` because it is flagged `meetings`; the caller answers as not found."""
    return (
        not meeting_reader(who)
        and c.execute("SELECT 1 FROM updates WHERE id=? AND meetings=1", (uid,)).fetchone() is not None
    )


def _kept(meetings, update="u"):
    """The SQL that keeps flagged updates out for a reader who is not a meeting reader."""
    return "1" if meetings else f"coalesce({update}.meetings,0)=0"


def is_person(author):
    """Whether an author key is a person's (`human:<id>`): only rows people's drafts left behind."""
    return str(author or "").startswith("human:")


def author_actor(author):
    """The actor an update's author key stands for."""
    return author if is_person(author) else H.bot_actor(author)


def batch_of(row):
    """The suggestions batch a request delivers (`update_queue.batch_id`): one per cadence occurrence,
    shared by its retries. A row from before batches were kept is its own batch."""
    return (row["batch_id"] if "batch_id" in row.keys() else None) or row["id"]


def _cancel_waiting_job(c, message_id, reason):
    """A request's job that has not started (it waits for a warm session, or for its computer) is called off, so a
    stale wake cannot run after the request settled."""
    if not message_id:
        return
    for job in c.execute("SELECT id FROM jobs WHERE message_id=? AND state='queued'", (message_id,)).fetchall():
        c.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (job["id"],))
        H.event(c, H.TICO_ACTOR, "job.suppress", job["id"], {"reason": reason})
    c.execute("UPDATE messages SET delivered_at=coalesce(delivered_at,?) WHERE id=?", (H.now(), message_id))


def _retry_or_miss(c, row, reason):
    """A run that ended without a post is asked once more, at the end of the day's queue: its
    computer may not have had the posting command yet (the first request can go out a
    minute after a deploy, before the computer's checkout catches up), or the run went sideways."""
    if (row["tries"] if "tries" in row.keys() else 0) < 1:
        last = c.execute("SELECT coalesce(max(rank), 0) FROM update_queue WHERE day=?", (row["day"],)).fetchone()[0]
        c.execute(
            "UPDATE update_queue SET state='queued', rank=?, tries=tries+1, message_id=NULL, "
            "asked_at=CASE WHEN redo=0 THEN coalesce(asked_at, sent_at) ELSE asked_at END, sent_at=NULL, "
            "reason=? WHERE id=?",
            (last + 1, reason, row["id"]),
        )
        return
    _finish(c, row, "missed", reason)


def _finish(c, row, state, reason=None):
    c.execute("UPDATE update_queue SET state=?, done_at=?, reason=? WHERE id=?", (state, H.now(), reason, row["id"]))


def day_update(c, author, day, columns="*", since=None, *, or_later=False):
    """The author's update for `day`: the one lookup of (author, day) that posting, a redo's old words, a request's
    settling and automation pointers share. On a legacy day with both a daily and a weekly the one written last wins;
    `kind` is never read. With `since`, only an update created or rewritten at or after it. Scheduled requests can
    be answered by a newer day's update (`or_later`)."""
    day_op = ">=" if or_later else "="
    where, args = f"bot=? AND day{day_op}?", [author, day]
    if since is not None:
        where, args = where + " AND coalesce(updated_at, created_at)>=?", [*args, since]
    return c.execute(
        f"SELECT {columns} FROM updates WHERE {where} ORDER BY coalesce(updated_at, created_at) DESC, id DESC LIMIT 1",
        args,
    ).fetchone()


def settle_sent(c, row):
    """The request out now: posted, ended without a post, or still going. True while it is going. Only a post written
    since the request went out settles it: one from earlier that day (a legacy daily, the words a redo rewrites) does
    not, so the request's run and its receipts are waited for."""
    # A scheduled ask can run after midnight, and the bot posts for the day it writes.
    posted = day_update(c, row["bot"], row["day"], since=row["sent_at"] or "", or_later=not row["redo"])
    if posted:
        delivery_feedback(c, row, posted)
        _finish(c, row, "posted")
        # Posted on its own while the request still waited to start: that wake has nothing left to ask.
        _cancel_waiting_job(c, row["message_id"], "the update was posted before its request ran")
        return False
    job = c.execute(
        "SELECT j.id, j.state, j.held, j.wake_class, j.released, a.state attempt_state FROM jobs j "
        "LEFT JOIN attempts a ON a.id=j.attempt_id WHERE j.message_id=?",
        (row["message_id"],),
    ).fetchone()
    from . import wake_presets

    if job and job["state"] == "queued" and job["held"] and job["wake_class"] in wake_presets.POLICY_CLASSES:
        # Waiting for a warm session (its release policy): not out yet, so the queue moves on and no limit runs.
        return False
    # The limits run from when the request could start: its send, or the release that let it go.
    released = (H._json(job["released"], {}) or {}) if job and job["released"] else {}
    started = released.get("at") if isinstance(released, dict) and released.get("at") else row["sent_at"]
    now, since = H.parse_ts(H.now()), H.parse_ts(started) or H.parse_ts(row["sent_at"])
    age = (now - since).total_seconds() if now and since else 0.0
    if job and job["state"] == "completed":
        delivery_feedback(c, row)
    if job and job["state"] in ("completed", "canceled", "uncertain", "held"):
        _retry_or_miss(
            c,
            row,
            {
                "completed": "its run ended without posting an update",
                "canceled": "the request was canceled",
                "uncertain": "its run stopped part-way",
                "held": "it could not run",
            }.get(job["state"], job["state"]),
        )
        return False
    # Released but refused for its plan or a usage limit: it starts when that clears, so the queue moves on meanwhile
    # without timing the waiting request out at PICKUP_LIMIT_S.
    if job and job["state"] == "queued" and not job["held"] and _job_waiting(c, row["bot"], job["id"]):
        return False
    if (not job or job["state"] == "queued") and age > PICKUP_LIMIT_S:
        # Its computer is off, or it runs elsewhere (an external agent has no job here). The
        # request stays with the bot, and a late post still lands; the queue moves on.
        _finish(c, row, "missed", "it had not started after 20 minutes" if job else "it did not pick the request up")
        return False
    if age > RUN_LIMIT_S + PICKUP_LIMIT_S:
        _finish(c, row, "missed", "its run did not end")
        return False
    return True


def delivery_feedback(c, row, posted=None):
    """Settle the suggestions this bot's batch delivered, from its post's receipt or its completed turn."""
    from . import suggestions

    batch = batch_of(row)
    if posted is not None and posted["delivery_batch_id"] not in (None, batch):
        return
    seen = posted["suggestions_seen"] if posted is not None else []
    if isinstance(seen, str):
        seen = json.loads(seen)
    if "redo" not in row.keys() or not row["redo"]:
        suggestions.feedback(c, row["bot"], batch, seen or (), settled=posted is not None)
    suggestions.settle_delivery(c, row["bot"], batch)


def settle_suggestions(c):
    """Suggestions bound to a request whose turn completed and never got a post: delivered."""
    from . import suggestions

    for row in c.execute(
        "SELECT DISTINCT s.update_batch_id AS id,s.owner_bot_id AS bot FROM suggestions s "
        "JOIN jobs j ON j.message_id=s.message_id AND j.bot_id=s.owner_bot_id "
        "WHERE j.state='completed' AND s.status='sent' AND s.outcome IS NULL LIMIT 100"
    ).fetchall():
        suggestions.settle_delivery(c, row["bot"], row["id"])


def request_slots(c, bot, suggestion_items=None, since=None):
    """What later steps put in a bot's request, each a list of one-line strings: its stale tasks to clean up
    (`quiet_tasks`, untouched since `since`) and suggestions (Suggest)."""
    from . import suggestions

    return {
        "quiet_tasks": quiet_tasks(c, bot, since or window(c, bot)),
        "suggestions": [
            suggestion_line(i) for i in (suggestions.pending(c, bot) if suggestion_items is None else suggestion_items)
        ],
    }


def quiet_tasks(c, bot, since):
    """The update turn's cleanup list, oldest first, at most CLEANUP_MAX: the bot's own open shared tasks nobody touched
    since `since`, a snoozed one left out. Each is `#<number> <title>`."""
    actor = H.bot_actor(bot)
    shared = shared_tasks_sql(_hidden_for(c, bot), "t.")
    rows = c.execute(
        "SELECT t.number, t.title FROM tasks t WHERE t.owner_id=? "
        f"AND t.status='open' AND {shared} AND t.updated_at<? "
        "AND NOT EXISTS (SELECT 1 FROM snoozes s WHERE s.task_id=t.id AND s.ended_at IS NULL) "
        "ORDER BY t.updated_at LIMIT ?",
        (actor, since, CLEANUP_MAX),
    ).fetchall()
    return [f"#{r['number']} {r['title']}" for r in rows]


def suggestion_line(item):
    return f"{item['id']}: {item['title']} — {item['body']}"


def _hidden_for(c, bot):
    """The restricted bots' actors whose tasks stay out of this bot's request: every restricted bot but the bot itself,
    whose own tasks are what the request is about."""
    return [H.bot_actor(slug) for slug in sorted(restricted_bots(c)) if slug != bot]


def _goal_line(c, goal):
    """A goal as a request lists it: its id and title, and the colour a person set with their note, for the bot to
    answer in its check-in."""
    line = f"{goal['id']} {goal['title']}"
    if goal["status_source"] == "person" and goal["status"]:
        who = H.actor_name(c, goal["status_by_id"]) if goal["status_by_id"] else "a person"
        note = f': "{_clip(goal["status_note"], 200)}"' if (goal["status_note"] or "").strip() else ""
        line += f" [{goal['status']}, set by {who}{note}]"
    return line


RETRY_LEAD = (
    "Time for your update ({day}), again: an earlier try of this request ended without posting it. Only post the "
    "update now. Do not clean up tasks, check in on goals, move or file a task or act on suggestions "
    "again: what the earlier try did stands, and doing it twice writes it twice."
)


def _post_step(post_day):
    return (
        f"Post your update with tico_update_create{post_day} (or `tico update create`): three bullets in plain "
        "English and nothing else, no title, headings, sections, task ids or internal codes. Each bullet is one line: "
        "what you did, what you do next, or what waits on a person (say who). Lead with your worst goal signal. Add a "
        "`Blocked:` bullet for each blocker and a `Suggestion:` bullet for each suggestion you acted on, if any. At "
        f"most {LIMITS['bullet']} words a bullet and {LIMITS['words']} in all, not counting those two. If nothing "
        "happened, post one honest line saying so."
    )


def request_text(c, bot, day, redo=False, batch_id=None, suggestion_items=None, retry=False):
    """What the bot is asked, with its facts: done since its last update (never more than its cadence ago), open
    work, what waits on a person, its goals with their ids, its stale tasks to clean up, suggestions, and for a manager its reports' latest updates and a count-only line each to steer by. It writes from
    these, so the turn is short: a bounded cleanup, a check-in per goal, at most one task moved up or filed, and the
    update. A redo takes that day's window (`request_window`, both ends) and the bot's old update to rewrite. A
    `retry` (an earlier try ended without a post) asks only for the post and the receipts the earlier try owes, never
    the cleanup, check-ins or task filing again. Task facts are the ones every member may read (`shared_tasks_sql`):
    this request is in the bot's main session."""
    actor = H.bot_actor(bot)
    since, until = request_window(c, bot, day, redo)
    slots = request_slots(c, bot, [] if redo else suggestion_items, since)
    if redo:
        slots["suggestions"], slots["quiet_tasks"] = [], []
    batch = str(batch_id or "the request id")
    receipts = []
    if retry and not redo and slots["suggestions"]:
        receipts = [
            "",
            "If the earlier try acted on suggestions, pass suggestions_seen as it would have when posting, with "
            "delivery_batch_id=" + batch + ".",
        ]
    elif slots["suggestions"]:
        slots["suggestions"] = [
            *slots["suggestions"],
            "When posting an update, pass suggestions_seen with only the ids you acted on and "
            "delivery_batch_id=" + batch + ".",
        ]
    line = lambda rows, f: "\n".join("- " + f(r) for r in rows) or "- (none)"
    shared = shared_tasks_sql(_hidden_for(c, bot))
    done = c.execute(
        f"SELECT title FROM tasks WHERE owner_id=? AND {shared} AND status IN ('done','closed') "
        "AND updated_at>=? AND updated_at<? ORDER BY updated_at DESC LIMIT 12",
        (actor, since, until),
    ).fetchall()
    open_ = c.execute(
        f"SELECT title FROM tasks WHERE owner_id=? AND {shared} AND status='open' ORDER BY updated_at DESC LIMIT 12",
        (actor,),
    ).fetchall()
    asked = waiting_on_people(c, actor, shared)
    goals = c.execute(
        "SELECT id, title, status, status_source, status_note, status_by_id, status_at FROM goals WHERE owner_id=? "
        "AND (status IS NULL OR status NOT IN ('done','dropped')) ORDER BY rank LIMIT 5",
        (actor,),
    ).fetchall()
    resolved_bot = H.resolve_bot(c, bot)
    plan_bot_id = resolved_bot["id"] if resolved_bot else bot
    plan_target = "bot:" + plan_bot_id
    has_plan = bool(
        not retry
        and not redo
        and c.execute(
            "SELECT 1 FROM page_links l JOIN bot_files f ON f.id=l.page_id JOIN pages p ON p.file_id=f.id "
            "WHERE l.target=? AND l.role='plan' AND f.state<>'deleted' AND f.archived=0 AND p.archived=0 LIMIT 1",
            (plan_target,),
        ).fetchone()
    )
    post_day = f" with day {day}" if redo else ""
    if retry:
        ask = [RETRY_LEAD.format(day=day), "", _post_step(post_day)]
    else:
        plan_step = (
            [
                "3. Plan: check your plan and the plans above you with `tico page list --linked <target> --role plan` "
                "(company:company, your manager, and "
                + plan_target
                + ") and `tico file read`. Revise your HTML plan (`tico page publish <file> --audience everyone` then "
                "`tico page link <id> --bot "
                + plan_bot_id
                + " --as plan`; omit `--audience everyone` if it holds restricted details or your bot's access is "
                "restricted) only if something materially changed, or draft a concise first plan if you own goals "
                "and have none yet; note any plan change in your update. Never quote restricted plan details into a "
                "wider-audience plan or update."
            ]
            if (not redo and (has_plan or goals))
            else []
        )
        n = 3 + len(plan_step)
        ask = [
            f"Time for your update ({day}). Keep this turn short: do these steps in order, then carry on.",
            "",
            "1. Clean up: for each item under Clean up, take one quick action and no deep research: close it if it is "
            "done or no longer needed, or snooze it if it waits on something. If closing a task is refused, snooze it "
            "instead. Only your own tasks.",
            "2. Check in on each of your goals below, one check-in each with a signal: tico_goal_checkin (or "
            '`tico goal checkin <id> "<one line>" --signal on_track|at_risk|off_track`). You may link up to three of '
            "your open tasks that serve a goal to it (tico_task_update with goal_id).",
            *plan_step,
            f"{n}. You may move at most one open task to the top of your queue, or file at most one task. Do not start "
            "the work in this turn: your normal runs pick it up.",
            f"{n + 1}. " + _post_step(post_day),
        ]
    facts = [
        "",
        f"Finished {'then' if redo else 'since your last update'}:",
        line(done, lambda r: r["title"]),
        "Open:",
        line(open_, lambda r: r["title"]),
        "Waiting on a person:",
        line(asked, lambda r: f"{r['title']} ({H.actor_name(c, r['who'])})"),
        "Your goals:",
        line(goals, lambda r: _goal_line(c, r)),
    ]
    if not redo and not retry:
        facts += ["Clean up (untouched since your last update):", line(slots["quiet_tasks"], str)]
        facts += ["Suggestions:", line(slots["suggestions"], str)]
    facts += receipts
    reports = readable_reports(c, bot)
    team = team_updates(c, bot, reports, until)
    if reports:
        ask.insert(
            1,
            "You manage a team: your update is your own work and what matters from theirs, naming who did it. Sum it "
            "up in your own words; do not copy their bullets."
            + (
                ""
                if retry
                else " Steer from the lines below: for a report off track, stalled or spinning (many runs, little "
                "change), reprioritize or close its off-goal tasks, change its cadence, or raise one clear blocker to "
                "whoever you report to."
            ),
        )
        facts += ["Your team's latest updates (each as of when it was posted):"]
        # A flagged update is never a bot's to read: it learns that the report posted, not what.
        facts += [
            f"{_label(c, u['bot'])} ({u['at'][:16].replace('T', ' ')} UTC):\n{_clip(u['body'], TEAM_BODY_CHARS)}"
            if not u["meetings"]
            else f"{_label(c, u['bot'])}: posted an update (not shown here)"
            for u in team
        ] or ["- (none yet)"]
        if none := [a for a in reports if a not in {u["bot"] for u in team}]:
            facts.append("No update yet from: " + ", ".join(_label(c, a) for a in none))
        if not retry and (lines := steering_lines(c, bot, reports, since, until)):
            facts += ["Your reports (since your last update):", *["- " + x for x in lines]]
        # The company's CI build time today, one line (backend/ci_runs.py digest_line), for the manager to report on.
        if ci_line := ci_runs.digest_line(c):
            facts.append(ci_line)
    if redo:
        old = day_update(c, bot, day, "body, meetings")
        ask.insert(1, f"This redoes your update for {day} in the current shape; write it as of that day.")
        # A flagged update is never a bot's to read, its own included: it held a meeting summary.
        if old and not old["meetings"]:
            facts += ["What you posted then:", old["body"]]
    return "\n".join(ask + facts)


def shared_tasks_sql(hidden, prefix=""):
    """The rule every task fact of a request is held to: a task that is not private and has no restricted bot
    (`hidden`, as actors) as owner or requester, so every member may read it. `private` is NOT NULL, and the plain
    `private=0` lets the open shared task indexes (tasks_open_shared_owner and _requester) serve the request's reads,
    which run inside the update pump's write transaction."""
    rule = f"{prefix}private=0"
    if hidden:
        from . import bot_access as A

        rule += " AND {0}owner_id NOT IN {1} AND {0}requester_id NOT IN {1}".format(prefix, A.qlist(hidden))
    return rule


WAITING_MAX = 8  # tasks a request lists as waiting on a person
WAITING_SCAN = 50  # newest open tasks whose waits are read for that list


def waiting_on_people(c, actor, shared):
    """The shared open tasks `actor` owns or asked for that wait on a person (an ask, a task that fell to one), newest
    first: [{title, who}], `who` being whom the first such wait names (backend/waiting_on.py; one read for all the
    tasks)."""
    rows = c.execute(
        f"SELECT id, title FROM tasks WHERE (owner_id=? OR requester_id=?) AND {shared} AND status='open' "
        "ORDER BY updated_at DESC LIMIT ?",
        (actor, actor, WAITING_SCAN),
    ).fetchall()
    waits = H.task_waits(c, [r["id"] for r in rows])
    out = []
    for row in rows:
        who = next(
            (w.who for w in waits.get(row["id"]) or [] if w.who and w.who != actor and w.state == "person"),
            None,
        )
        if who:
            out.append({"title": row["title"], "who": who})
    return out[:WAITING_MAX]


def _clip(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def writer_for(c, settings, store=None, vault=None, gateway_model=None):
    """The model the server writes short text with (flow opinions, Needs you order, catch-ups): Tico Medium (or
    `gateway_model`) on the Tico AI Gateway under the two Gateway models choices (backend/models_preset.py) while it is
    connected, else the company's own provider, or None. The gateway key is read from `store` at the call, never held
    by the writer."""
    if settings.rehearsal:
        return None
    from clients import gateway as G, judge as J
    from . import gateway_connection, models_preset, providers

    record = providers.load(c, settings)
    if store is not None and models_preset.spends_gateway(record) and gateway_connection.connected(c, settings):
        base = G.chat_base(gateway_connection.url(c, settings))

        def key_of():
            from .credentials import Vault

            keys = vault or Vault(store)
            if not keys.configured and not gateway_connection.env_key(settings):
                return ""
            with store.read() as c:
                secret, now_base, _ = gateway_connection.target(c, keys, settings)
            return secret if G.chat_base(now_base) == base else ""  # moved since: the key is not this address's

        return J.gateway_writer(key_of, base, models_preset.pick(gateway_model))
    found = own_model(record)
    return J.llm_writer(*found) if found else None


def own_model(record, env=None):
    """(transport, key, model) for `writer_for` on the company's own provider, or None when no enabled provider has a server
    key. The default model's provider goes first; the rest follow in the order the owner enabled them. A provider the
    server cannot call (Cursor), or whose key it does not hold, is skipped. Models pi runs through OpenRouter are asked
    through OpenRouter with OpenRouter's id, as the runner does. Writing only: decisions are Jev's (backend/judge.py)."""
    import os

    from clients import judge as J, openrouter
    from . import providers

    env = os.environ if env is None else env
    default = providers.runtime_provider(record["runtime"])
    for provider in dict.fromkeys(([default] if default else []) + record["enabled"]):
        runtime = (providers.PROVIDER_BY_ID.get(provider) or {}).get("runtime")
        via = provider if provider in J.LLM_KEYS else "openrouter" if runtime == providers.CATCH_ALL_RUNTIME else None
        key = (env.get(J.LLM_KEYS[via]) or "").strip() if via else ""
        model = record["model"] if provider == default else (providers.recommended(provider) or {}).get("id")
        if (
            model
            and runtime
            and runtime not in ((providers.MODEL_BY_ID.get(model) or {}).get("harnesses") or (runtime,))
        ):
            model = next(
                (row["id"] for row in providers.provider_models(provider) if runtime in (row.get("harnesses") or ())),
                "",
            )
        if key and model:
            return via, key, openrouter.model_id(model) if via == "openrouter" else model
    return None


# How long a shipped update routine may wait for a warm session: a day, whatever the cadence (spec v4, item 10).
SHIPPED_WAIT = 24 * 3600


def shipped_release():
    """The release policy a shipped update routine's request carries: Prefers warm, up to a day, Run cold, Fresh."""
    from . import wake_presets as W

    return W.policy(wait=SHIPPED_WAIT, warm=True, deadline=W.RUN, session=W.FRESH)


def send_request(c, row, asked=False):
    """Send this queued request to its bot. `asked`: a person pressed Get update, so it starts at once rather than
    waiting for a warm session."""
    redo = bool(row["redo"]) if "redo" in row.keys() else False
    tries = row["tries"] if "tries" in row.keys() else 0
    from . import suggestions

    # A new cadence occurrence is a new batch, even on a row asked before that day; a retry keeps its occurrence's.
    batch = batch_of(row)
    if not redo and not tries and (row["batch_id"] or row["asked_at"]):
        batch = H.new_id()
    suggestion_items = [] if redo else suggestions.pending(c, row["bot"], batch)
    refs = {"update_request": row["id"], "wake": "update"}
    if "tries" in row.keys() and row["tries"]:
        # A retry asks only for the post (request_text's `retry`); its try number keeps it from being dropped as a
        # duplicate wake.
        refs["try"] = row["tries"]
    if not redo and not asked:
        # A shipped routine: it waits for a warm session up to a day, then runs cold, in a fresh session
        # (backend/wake_presets.py). A redo a person asked for starts at once.
        refs["release"] = shipped_release()
    message = H.say(
        c,
        H.TICO_ACTOR,
        H.bot_actor(row["bot"]),
        request_text(
            c,
            row["bot"],
            row["day"],
            redo,
            batch_id=batch,
            suggestion_items=suggestion_items,
            retry=bool(row["tries"]) if "tries" in row.keys() else False,
        ),
        kind="notice",
        refs=run_triggers.stamp(refs, "schedule", row["id"], purpose="write update"),
    )
    now = H.now()
    # A scheduled request's first try is when it was asked (the TTL clock); a retry or a redo keeps that time.
    c.execute(
        "UPDATE update_queue SET state='sent', message_id=?, sent_at=?, batch_id=?, reason=NULL, "
        "asked_at=CASE WHEN redo=0 AND tries=0 THEN ? ELSE asked_at END WHERE id=?",
        (message["id"], now, batch, now, row["id"]),
    )
    if suggestion_items:
        suggestions.mark_sent(c, row["bot"], batch, message["id"], suggestion_items)
    return message


def dispatch(c, at=None, build=True):
    """One step, from the scheduler's tick: settle the request that is out and send the next one. With `build` (from
    START_HOUR), every bot that is due now is queued first (`build_queue`). At most one request is out at a time. A bot
    that cannot be asked now (paused, busy, waiting out a limit) is passed over for the next one, never waited for."""
    settle_suggestions(c)
    from . import suggestions

    suggestions.expire(c)
    local = local_now(at)
    day = local.date().isoformat()
    # Requests people's drafts left in the queue: people write no updates.
    c.execute(
        "UPDATE update_queue SET state='skipped', done_at=?, reason='people write no updates' "
        "WHERE bot LIKE 'human:%' AND state IN ('queued','sent')",
        (H.now(),),
    )
    # A request still going holds dispatch, but other requests can settle and expired rows can close.
    in_flight = False
    for out in c.execute("SELECT * FROM update_queue WHERE state='sent' ORDER BY sent_at").fetchall():
        if settle_sent(c, out):
            in_flight = True
    parked = H.parked_bots(c)
    for row in c.execute("SELECT * FROM update_queue WHERE state='queued' AND day<? AND redo=0", (day,)).fetchall():
        # A retry may already be queued when the original turn's late post is written.
        if (
            row["tries"]
            and row["asked_at"]
            and (posted := day_update(c, row["bot"], row["day"], since=row["asked_at"], or_later=True))
        ):
            delivery_feedback(c, row, posted)
            _finish(c, row, "posted")
        else:
            # Dispatch may have passed over this bot hours ago. Check what is holding it now.
            reason = _queue_wait(c, row["bot"], parked) or QUEUE_EXPIRED
            _finish(c, row, "missed", reason)
    if build and local.hour >= START_HOUR:
        build_queue(c, day)
    if in_flight:
        return None
    # Today's requests first, deepest first, then any redo of a past day an owner asked for.
    for row in c.execute(
        "SELECT q.* FROM update_queue q JOIN bots b ON b.id=q.bot WHERE q.state='queued' "
        "AND (q.day=? OR q.redo=1) ORDER BY q.day=? DESC, q.rank, q.id",
        (day, day),
    ).fetchall():
        bot = H.bot(c, row["bot"]) or {}
        if bot.get("state") != "active":
            _finish(c, row, "skipped", "the bot is " + (bot.get("state") or "gone"))
            continue
        if row["bot"] == H.RULES_OWNER:  # a request queued before it could not publish
            _finish(c, row, "skipped", "the Rules Owner publishes no update")
            continue
        if not row["redo"] and not row["tries"]:
            if not settings(c, row["bot"])["every_hours"]:
                _finish(c, row, "skipped", "its updates are off")
                continue
            if not is_due(c, row["bot"]):
                # It posted since it was queued (its own post, an automation's, a late answer to an earlier request).
                _finish(c, row, "posted", ALREADY_POSTED)
                continue
        reason = _queue_wait(c, row["bot"], parked)
        if reason is None:
            send_request(c, row)
            maintenance_limits.record(c, row["bot"])  # one update request is one Maintenance wake
            return row["bot"]
        if reason != row["reason"]:
            c.execute("UPDATE update_queue SET reason=? WHERE id=?", (reason, row["id"]))
    return None


def queue_row(c, author, day):
    """The author's request for `day`: an open one first, then the lowest rank and id. `kind` is never read."""
    return c.execute(
        "SELECT * FROM update_queue WHERE bot=? AND day=? ORDER BY state IN ('queued','sent') DESC, rank, id LIMIT 1",
        (author, day),
    ).fetchone()


def requeue(c, author, day, rank, reason, redo=None):
    """Ask this author again for `day`: its request for that day, whatever kind it was written as, goes back in the
    queue in place (keeping its redo mark unless `redo` is given); with none, a new one is written. One request per
    author and day, so a legacy day never gets a second card. A scheduled request that was sent keeps when it was
    asked (`asked_at`), so asking again never resets the bot's cadence clock, and its wake that never started is called
    off."""
    row = queue_row(c, author, day)
    if row:
        _cancel_waiting_job(c, row["message_id"], "its update request was asked again")
        c.execute(
            "UPDATE update_queue SET state='queued', rank=?, tries=0, redo=coalesce(?,redo), "
            "asked_at=CASE WHEN redo=0 THEN coalesce(asked_at, sent_at) ELSE asked_at END, "
            "message_id=NULL, sent_at=NULL, done_at=NULL, held_at=NULL, reason=? WHERE id=?",
            (rank, redo, reason, row["id"]),
        )
        return
    c.execute(
        "INSERT INTO update_queue(id,bot,kind,day,rank,state,tries,redo,reason) VALUES(?,?,?,?,?,'queued',0,?,?)",
        (H.new_id(), author, KIND, day, rank, redo or 0, reason),
    )


REQUESTED = "requested by a person"


def request_now(c, bot):
    """Get update: ask this bot for its update now, whatever its cadence (off included) and however fresh its last one.
    It is today's request, written as a scheduled one (the usual request text, its asked time restarting the cadence
    clock as any ask does), and sent at once with no wait for a warm session; a run in progress takes it next. A
    request already out is left to finish."""
    if bot == H.RULES_OWNER or (H.bot(c, bot) or {}).get("state") != "active":
        raise Problem("updates_unavailable", "Only an active bot that publishes updates can be asked for one", 422)
    day = today()
    row = queue_row(c, bot, day)
    if row and row["state"] == "sent":
        return {"bot": bot, "state": "sent", "request": row["id"]}
    last = c.execute("SELECT coalesce(max(rank), 0) FROM update_queue").fetchone()[0]
    requeue(c, bot, day, last + 1, REQUESTED, redo=0)
    row = queue_row(c, bot, day)
    send_request(c, row, asked=True)
    maintenance_limits.record(c, bot)
    return {"bot": bot, "state": "sent", "request": row["id"]}


def redo(c, day, bots=None, managers=False):
    """Ask bots again for a past day's update, in today's shape: every active bot, or only `bots` (with `managers`,
    also the bots above them, so the roll-up is written again). Each goes to the back of the queue, deepest first,
    and is sent like any request."""
    try:
        when = datetime.fromisoformat(day).date()
    except ValueError as exc:
        raise Problem("day", "day is YYYY-MM-DD", 422) from exc
    if when.isoformat() > today():
        raise Problem("day", "A redo is for today or an earlier day", 422)
    rows = c.execute(
        "SELECT b.id FROM bots b WHERE b.state='active' AND b.id<>? ORDER BY b.slug", (H.RULES_OWNER,)
    ).fetchall()
    ids = {b: (H.resolve_bot(c, b) or {}).get("id", b) for b in bots or ()}
    chosen = [r["id"] for r in rows if not bots or r["id"] in ids.values()]
    unknown = sorted(b for b, bid in ids.items() if bid not in chosen)
    if unknown:
        raise Problem("bot", "Not an active bot that publishes updates: " + ", ".join(unknown), 422)
    if bots and managers:
        from . import goals as G

        roster, entries, archived = _chart(c)
        bare = True
        above = {
            H.actor_id(a)
            for slug in chosen
            for a in G.above(H.bot_actor(slug), roster, entries, archived, bare)
            if H.actor_kind(a) == "bot"
        }
        chosen += [r["id"] for r in rows if r["id"] in above and r["id"] not in chosen]
    depth = depths(c, chosen)
    chosen.sort(key=lambda slug: -depth[slug])
    last = c.execute("SELECT coalesce(max(rank), 0) FROM update_queue").fetchone()[0]
    for n, slug in enumerate(chosen, 1):
        requeue(c, slug, when.isoformat(), last + n, "asked again in the current shape", redo=1)
    return chosen


def legacy_slides_body(slides):
    """A legacy week in review's slides as bullets in the one shape: done as said, focus as what comes next, blockers as
    `Blocked:` flags. The goal and KPIs were slide furniture and are left out."""
    one = lambda v: " ".join(re.sub(r"^\s*[-*•]\s+", "", str(v or "")).split())
    items = lambda key: [one(b) for b in (slides.get(key) or []) if one(b)] if isinstance(slides, dict) else []
    lines = ["- " + b for b in items("done")]
    lines += ["- Next, " + b for b in items("focus")]
    lines += ["- Blocked: " + b for b in items("blockers")]
    return "\n".join(lines)


def _decode(row):
    item = dict(row)
    raw = item.pop("slides", None)
    item["slides"] = json.loads(raw) if raw else None
    item.pop("meetings", None)  # read rules use it; it is not part of the card
    item.pop("format_version", None)  # internal: the rules the post was checked by
    if item.get("suggestions_seen"):
        item["suggestions_seen"] = json.loads(item["suggestions_seen"])
    if "inputs" in item:
        inputs = item.pop("inputs")
        item["inputs"] = json.loads(inputs) if inputs else []
    source = item.pop("source", None)
    if source:
        item["source"] = json.loads(source)
    return item


def with_inputs(c, item, readable=None, meetings=False):
    """`inputs` as the reports' updates this reader may read, `[{id, author}]`, so a card links what it
    was written from. An input by an author outside `readable` (None: the author's own view), or one
    flagged `meetings` for a reader who is not a meeting reader, leaves nothing behind, not even its id;
    one since deleted drops out too."""
    ids = [i for i in item.get("inputs") or [] if isinstance(i, str)]
    rows = (
        dict(
            c.execute(
                "SELECT id, bot FROM updates u WHERE id IN (" + ",".join("?" * len(ids)) + ") AND " + _kept(meetings),
                ids,
            ).fetchall()
        )
        if ids
        else {}
    )
    item["inputs"] = [
        {"id": i, "author": rows[i]} for i in ids if i in rows and (readable is None or rows[i] in readable)
    ]
    return item


# ----------------------------------------------------------------------------- posting and reading
def check_day(c, bot, day):
    """A bot posts for today, or for a past day Tico asked it to redo; never a back-dated post of its own."""
    if (
        day
        and day != today()
        and not c.execute("SELECT 1 FROM update_queue WHERE bot=? AND day=? AND redo=1", (bot, day)).fetchone()
    ):
        raise Problem("day", "An update is for today, or for the day Tico asked you to redo", 422)


def post(
    c,
    bot,
    body,
    day=None,
    inputs=None,
    source=None,
    warning="",
    learnings_saved=None,
    suggestions_seen=None,
    delivery_batch_id=None,
):
    """Store a bot's update: its bullets. One per bot and day: a post on a day that already has one, of any kind,
    replaces it in place and keeps its kind, so a legacy day never gets a second card. `headline` keeps one line, for
    places that show one (MCP summaries). `inputs` are the reports' updates it was written from (by default each
    readable report's latest). `source` is the automation run posting it ({automation, run, task}); any other post
    clears it. `warning` is an org rule's warn line (org_rule_check), put before the update. What the turn reports back
    is stored as given: `learnings_saved` (an older runner's count, kept and never read), `suggestions_seen` (the suggestions it acted
    on) and `delivery_batch_id` (the delivery it answers). Every post is written as the current format version. An
    empty post, or one past MAX_CHARS, is refused."""
    day = day or today()
    body = "\n".join(line.rstrip() for line in str(body or "").strip().splitlines() if line.strip())
    if not body:
        raise H.Refused(
            "lint", "Not an update yet: it is empty. Post what you did, what you do next, or what waits.", "normal"
        )
    if len(body) > MAX_CHARS:
        raise H.Refused(
            "lint", f"Not an update yet: it is {len(body)} characters; keep it under {MAX_CHARS}.", "normal"
        )
    if warning:
        body = warning + "\n\n" + body
    first = body.splitlines()[0]
    headline = MD_LINK.sub(r"\1", re.sub(r"^\s*[-*•]\s+", "", first))[:200]
    now = H.now()
    existing = day_update(c, bot, day, "id, kind")
    if inputs is None:
        # A redo's post links the inputs its request was written from: the reports' updates up to that day's end.
        redone = c.execute("SELECT 1 FROM update_queue WHERE bot=? AND day=? AND redo=1", (bot, day)).fetchone()
        until = request_window(c, bot, day, redo=True)[1] if redone else "9999"
        inputs = [u["id"] for u in team_updates(c, bot, until=until)]
    inputs_json = json.dumps(list(inputs)) if inputs else None
    source_json = json.dumps(source, sort_keys=True) if source else None
    seen_json = json.dumps([str(s) for s in suggestions_seen]) if suggestions_seen else None
    if existing:
        kind = existing["kind"]
        # A legacy week in review keeps no slides once it is written over: the bullets are the update.
        c.execute(
            "UPDATE updates SET headline=?, body=?, slides=NULL, updated_at=?, inputs=?, source=?, format_version=?, "
            "learnings_saved=?, suggestions_seen=?, delivery_batch_id=? WHERE id=?",
            (
                headline,
                body,
                now,
                inputs_json,
                source_json,
                FORMAT_VERSION,
                learnings_saved,
                seen_json,
                delivery_batch_id,
                existing["id"],
            ),
        )
        uid = existing["id"]
    else:
        kind, uid = KIND, H.new_id()
        c.execute(
            "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at,inputs,source,format_version,"
            "learnings_saved,suggestions_seen,delivery_batch_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid,
                bot,
                kind,
                day,
                headline,
                body,
                now,
                now,
                inputs_json,
                source_json,
                FORMAT_VERSION,
                learnings_saved,
                seen_json,
                delivery_batch_id,
            ),
        )
        # A new latest logical day supersedes updates this reader previously restored. A backdated
        # redo must not revoke a restore: there is already a newer day, and this post did not
        # supersede it. Removing just restore overrides keeps manual archives intact. Same-day
        # retries and replacements take the existing-row path above and have no archive side effects.
        has_newer = c.execute("SELECT 1 FROM updates WHERE bot=? AND day>? LIMIT 1", (bot, day)).fetchone()
        if not has_newer:
            c.execute(
                "DELETE FROM update_archive_overrides WHERE state='restored' AND update_id IN "
                "(SELECT id FROM updates WHERE bot=? AND day<?)",
                (bot, day),
            )
        # The update's card in its author's Home (backend/thread_cards.py): one per new update; an edit keeps it.
        from . import thread_cards

        thread_cards.post_card(c, uid, bot, day)
    if suggestions_seen is not None:
        batch = c.execute(
            "SELECT * FROM update_queue WHERE bot=? AND "
            + (
                "coalesce(batch_id, id)=? ORDER BY sent_at DESC LIMIT 1"
                if delivery_batch_id
                else "day=? AND state='sent' ORDER BY rank, id LIMIT 1"
            ),
            (bot, delivery_batch_id) if delivery_batch_id else (bot, day),
        ).fetchone()
        if batch:
            delivery_feedback(
                c,
                batch,
                {
                    "delivery_batch_id": delivery_batch_id,
                    "suggestions_seen": suggestions_seen,
                },
            )
    H.event(c, H.bot_actor(bot), "update.post", uid, {"kind": kind, "day": day})
    return with_inputs(c, one(c, uid))


def one(c, uid):
    row = c.execute("SELECT * FROM updates WHERE id=?", (uid,)).fetchone()
    return _decode(row) if row else None


def _newer_sql(meetings, update="u"):
    """A later day from the same author that this reader may see: a flagged update hidden from them supersedes
    nothing they can read."""
    return (
        f"EXISTS (SELECT 1 FROM updates newer WHERE newer.bot={update}.bot AND newer.day>{update}.day "
        f"AND {_kept(meetings, 'newer')})"
    )


def _is_archived_sql(meetings, update="u", override="ao"):
    """Logical-day supersession plus a person's bounded archive/restore choice.

    Existing history needs no content rewrite: any later day from the same author, of any kind, that the reader may
    see hides an older update. A manual archive always hides it; an explicit restore overrides that automatic state
    until another later-day post clears the restore override.
    """
    newer = _newer_sql(meetings, update)
    return f"(coalesce({override}.state='archived',0) OR ({override}.state IS NULL AND {newer}))"


def archived(c, actor, uid, meetings=False):
    row = c.execute(
        "SELECT " + _is_archived_sql(meetings) + " AS archived FROM updates u "
        "LEFT JOIN update_archive_overrides ao ON ao.update_id=u.id AND ao.actor=? WHERE u.id=?",
        (actor, uid),
    ).fetchone()
    return bool(row and row["archived"])


def _only(bots, column="u.bot"):
    """The SQL for "updates of these bots" (`bots` is the ids the caller may read), so pages and
    counts are cut in the query and a hidden bot's updates leave no gap or number behind."""
    return f"{column} IN ({','.join('?' * len(bots))})", list(bots)


def listing(
    c,
    actor,
    readable,
    bot=None,
    before=None,
    limit=40,
    archive=False,
    include_archive=False,
    may_read=None,
    meetings=False,
    brief=False,
):
    """The feed, newest first, with the requests that ended without an update (so a silent bot shows). `readable` is
    the set of bots to show; `may_read`, all the bots they may read, decides a card's links, so My bots or direct
    reports narrow the cards but not what a card was written from. Without `meetings` (`meeting_reader`), an update
    flagged `meetings` is left out, and so is any link to one. `brief`: the updates only, as Home's Updates card shows
    them (no inputs, missed requests or today's queue)."""
    where, args = [_kept(meetings)], []
    if not readable:
        where.append("0")
    else:
        clause, values = _only(sorted(readable))
        where.append(clause)
        args += values
    if bot:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        where.append("u.bot=?")
        args.append(bot)
    is_archived = _is_archived_sql(meetings)
    if not include_archive:
        where.append(is_archived if archive else f"NOT {is_archived}")
    if before:
        where.append("u.created_at<?")
        args.append(before)
    rows = c.execute(
        f"SELECT u.*, CASE WHEN {is_archived} THEN 1 ELSE 0 END AS archived FROM updates u "
        "LEFT JOIN update_archive_overrides ao ON ao.update_id=u.id AND ao.actor=? "
        "WHERE " + " AND ".join(where) + " ORDER BY u.created_at DESC LIMIT ?",
        (actor, *args, limit),
    ).fetchall()
    items = []
    for row in rows:
        item = (
            _decode(row)
            if brief
            else with_inputs(c, _decode(row), readable if may_read is None else may_read, meetings)
        )
        item["archived"] = bool(row["archived"])
        items.append(item)
    if brief:
        return {"updates": items}
    missed = []
    if not before and not archive and not include_archive:
        for row in c.execute(
            "SELECT bot, kind, day, reason, done_at FROM update_queue WHERE state='missed' "
            "AND day>=? ORDER BY done_at DESC",
            (H.shift(H.now(), days=-2)[:10],),
        ).fetchall():
            late = c.execute("SELECT 1 FROM updates WHERE bot=? AND day=?", (row["bot"], row["day"])).fetchone()
            if not late and row["bot"] in readable and (not bot or row["bot"] == bot):
                missed.append(dict(row))
    # Today's queue counts only the bots this reader may read, so a hidden bot's request leaves no number behind.
    queue = []
    if readable:
        clause, values = _only(sorted(readable), "bot")
        queue = c.execute(
            f"SELECT state, count(*) n FROM update_queue WHERE day=? AND {clause} GROUP BY state", (today(), *values)
        ).fetchall()
    return {
        "updates": items,
        "missed": missed,
        "next_before": items[-1]["created_at"] if len(items) >= limit else None,
        "today": {r["state"]: r["n"] for r in queue},
    }


def set_archived(c, actor, ids, archived=True, meetings=False):
    """Set this reader's archive choice. Restoring an update a later one they may see supersedes creates a
    per-reader exception; restoring a current update simply removes the manual archive."""
    now = H.now()
    for uid in ids:
        if archived:
            c.execute(
                "INSERT INTO update_archive_overrides(update_id,actor,state,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(update_id,actor) DO UPDATE SET state='archived',updated_at=excluded.updated_at",
                (uid, actor, "archived", now),
            )
        else:
            newer = c.execute(f"SELECT 1 FROM updates u WHERE u.id=? AND {_newer_sql(meetings)}", (uid,)).fetchone()
            if newer:
                c.execute(
                    "INSERT INTO update_archive_overrides(update_id,actor,state,updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(update_id,actor) DO UPDATE SET state='restored',updated_at=excluded.updated_at",
                    (uid, actor, "restored", now),
                )
            else:
                c.execute("DELETE FROM update_archive_overrides WHERE update_id=? AND actor=?", (uid, actor))
    return len(ids)
