"""Bot-first view of scheduled email and Slack work.

The source of truth stays with Gmail, the Slack gateway, and automations. This read model joins their records for
people reviewing what a bot covers and what it saw. Mail is read from Gmail when the page asks (Tico keeps no copy):
a mailbox's review count is Gmail's own count of its review labels, kept REVIEW_SECONDS.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import Request

from . import outbound_slack as OS
from .modules.channels.mail import mailbox_access
from .api_contract import api_v2, error
from .modules.channels.mail.mail import live_message_public, visible_addresses
from . import channel_hooks
from .outbound_slack import permalink
from .store import H, P, Problem
from .views import human_only, roster
from . import bot_settings as BS


def _json(value, fallback):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


REVIEW_SECONDS = 60
MAIL_SHOWN = 40  # the newest messages a bot's page shows, across its mailboxes
REVIEW_LABELS = ("hub/needs-", "hub/drafted")  # a prefix, and the drafted label itself
_REVIEW = {}  # mailbox -> (count, monotonic expiry)
_REVIEW_LOCK = threading.Lock()


def needs_review(c, address):
    """How many messages in the mailbox carry a review label now (Gmail's count per label, added up). A mailbox Gmail
    cannot answer for counts 0; its check error says why."""
    return review_counts(c, [address])[address]


def _review_count(address, token):
    """(count, when it was asked): the window it is kept for starts when its own Gmail calls do."""
    from . import gmail_live

    asked = time.monotonic()
    try:
        return sum(
            gmail_live.label_total(None, address, row["id"], token=token)
            for row in gmail_live.labels(None, address, token=token)
            if row["type"] == "user" and (row["name"].startswith(REVIEW_LABELS[0]) or row["name"] == REVIEW_LABELS[1])
        ), asked
    except Problem:
        return 0, asked


def review_counts(c, addresses):
    """{address: needs_review} for these mailboxes, each kept REVIEW_SECONDS. The tokens are read here, in turn (they
    read the database); the mailboxes not counted lately are then asked of Gmail at once, not one after another: a
    page of 17 mailboxes waited on some 50 calls in a row."""
    from . import gmail_live

    out, todo = {}, {}
    for address in dict.fromkeys(addresses):
        now = time.monotonic()
        with _REVIEW_LOCK:
            hit = _REVIEW.get(address)
        if hit and hit[1] > now:
            out[address] = hit[0]
            continue
        try:
            todo[address] = gmail_live._token(c, address)
        except Problem:
            out[address] = 0
            with _REVIEW_LOCK:
                _REVIEW[address] = (0, now + REVIEW_SECONDS)
    if todo:
        with ThreadPoolExecutor(max_workers=min(gmail_live.WORKERS, len(todo))) as pool:
            counted = dict(zip(todo, pool.map(lambda a: _review_count(a, todo[a]), todo), strict=True))
        with _REVIEW_LOCK:
            for address, (count, asked) in counted.items():
                _REVIEW[address] = (count, asked + REVIEW_SECONDS)
        out.update((address, count) for address, (count, _) in counted.items())
    return out


def rule_hits(c, mailbox, ids):
    """{message id: [automation names]}: the automations each message started a run of."""
    from .automations import _stored_ref

    refs = {_stored_ref(f"mail:{mailbox}:{mid}"): mid for mid in ids}
    out = {}
    if refs:
        marks = ",".join("?" * len(refs))
        for row in c.execute(
            "SELECT r.trigger_ref, a.name FROM automation_runs r JOIN automations a ON a.id=r.automation_id "
            f"WHERE r.trigger_ref IN ({marks}) ORDER BY r.started_at",
            tuple(refs),
        ):
            out.setdefault(refs[row["trigger_ref"]], []).append(row["name"])
    return out


def _sources(c, who, settings, bot, config, people, allowed, channels, mailboxes, addresses):
    """The bot's sources. `addresses`: the mailboxes it works on (routines.inbox_of). An email source's `needs_review`
    is None until `_catalog` counts every bot's mailboxes at once."""
    sources = []
    for address in addresses:
        if address not in allowed:
            continue
        row = mailboxes.get(address) or {}
        sources.append(
            {
                "id": "email:" + address,
                "kind": "email",
                "name": address,
                "synced_at": row.get("synced_at"),
                "error": row.get("error"),
                "message_count": 0,
                "needs_review": None,
            }
        )
    if who.role == "owner":
        for cid, channel in channels.items():
            if bot not in channel["readers"]:
                continue
            sources.append(
                {
                    "id": "slack:" + cid,
                    "kind": "slack",
                    "name": "#" + (channel["name"] or cid),
                    "purpose": channel["purpose"],
                    "post": channel["post"],
                }
            )
    return sources


def _catalog(c, who, auth, settings):
    draft = _draft(c, who, auth, settings)
    return _finish(draft, review_counts(c, _review_addresses(draft)))


def _review_addresses(draft):
    return [s["name"] for entry, _ in draft["bots"] for s in entry["sources"] if s["kind"] == "email"]


def _draft(c, who, auth, settings):
    """The catalog from the database: every shown bot with its sources, their review counts not asked of Gmail yet
    (`_finish` fills them), so the snapshot need not stay open while Gmail answers."""
    allowed = set(visible_addresses(c, who))
    people = roster(c)
    channels = channel_hooks.slack().channel_map(c, settings) if who.role == "owner" else {}
    mailboxes = {
        row["address"]: {"synced_at": row["checked_at"], "error": row["check_error"]}
        for row in c.execute("SELECT address,checked_at,check_error FROM mailboxes")
        if row["address"] in allowed
    }
    # Each bot's own automations (a mail bot's checks and schedules): when one last ran and when the next is due.
    schedules = {}
    for row in c.execute(
        "SELECT a.id, a.owner_id, a.enabled, a.next_due_at, (SELECT max(started_at) FROM automation_runs r "
        "WHERE r.automation_id=a.id) AS last_fired_at FROM automations a "
        "WHERE a.deleted_at IS NULL AND a.owner_id LIKE 'bot:%'"
    ):
        schedules.setdefault(row["owner_id"][4:], []).append(dict(row))
    # Every bot's configuration, status and mailboxes in one read each, not several a bot.
    configs = {}
    for row in c.execute(
        f"SELECT bc.bot AS bot,{BS.CONFIG} AS config,bc.description,bc.owner_id,bc.revision FROM bot_config bc {BS.JOIN}"
    ):
        configs.setdefault(row["bot"], row)
    statuses = {row["bot"]: dict(row) for row in c.execute("SELECT * FROM bot_status")}
    inboxes = mailbox_access.bot_mailboxes(c)
    shown = []
    covered_mail, covered_slack = set(), set()
    readable = auth.bot_accesses(c, who)
    for row in H.bots(c):
        bot = row["id"]
        if row["state"] == "archived" or not readable.get(bot, auth.FULL)["read"]:
            continue
        config_row = configs.get(bot)
        config = _json(config_row["config"], {}) if config_row else {}
        sources = _sources(c, who, settings, bot, config, people, allowed, channels, mailboxes, inboxes.get(bot, []))
        if not sources:
            continue
        covered_mail.update(s["name"] for s in sources if s["kind"] == "email")
        covered_slack.update(s["id"][6:] for s in sources if s["kind"] == "slack")
        shown.append((row, config_row, config, sources))
    # The shown bots' last turns, one read for them all.
    turns = {}
    for part in H.chunks([row["id"] for row, *_ in shown]):
        turns.update(
            c.execute(
                "SELECT bot_id, max(coalesce(settled_at,created_at)) FROM attempts WHERE bot_id IN (%s) "
                "AND (job_id IS NULL OR trigger IS NOT NULL) GROUP BY bot_id" % ",".join("?" * len(part)),
                part,
            ).fetchall()
        )
    bots = []
    for row, config_row, config, sources in shown:
        bot = row["id"]
        jobs = schedules.get(bot, [])
        fired = [r["last_fired_at"] for r in jobs if r["last_fired_at"]]
        due = [r["next_due_at"] for r in jobs if r["enabled"] and r["next_due_at"]]
        turn = turns.get(bot)
        last = max(fired + ([turn] if turn else []), default=None)
        status = statuses.get(bot) or {}
        entry = {
            "bot": bot,
            "name": row["display_name"] or row["slug"],
            "description": (config_row["description"] if config_row else "") or config.get("role") or "",
            "state": row["state"],
            "focus": status.get("focus") or "",
            "last_result": status.get("last_result") or "",
            "sources": sources,
            "automation_count": len(jobs),
            "last_run": last,
            "next_run": min(due, default=None),
            "needs_review": None,  # _finish
            "can_manage": auth.operator(c, who, bot) or auth.manages(c, who, "bot", bot),
            "revision": config_row["revision"] if config_row else None,
        }
        # Mailbox review labels belong to its primary inbox bot. Other bots
        # may read the same mailbox without owning that review queue.
        bots.append((entry, bool(P.inbox_person(bot, people))))
    unassigned = []
    if who.role == "owner":
        for address in sorted(allowed - covered_mail):
            if address in mailboxes:
                unassigned.append({"id": "email:" + address, "kind": "email", "name": address})
        for cid, entry in channels.items():
            if cid not in covered_slack:
                unassigned.append({"id": "slack:" + cid, "kind": "slack", "name": "#" + (entry["name"] or cid)})
    return {"bots": bots, "unassigned": unassigned}


def _finish(draft, counts):
    """The catalog with each mailbox's review count (`review_counts`), each inbox bot's total, in page order."""
    bots = []
    for entry, inbox in draft["bots"]:
        for s in entry["sources"]:
            if s["kind"] == "email":
                s["needs_review"] = counts[s["name"]]
        entry["needs_review"] = sum(s["needs_review"] for s in entry["sources"] if s["kind"] == "email") if inbox else 0
        bots.append(entry)
    bots.sort(key=lambda b: (b["state"] != "active", -b["needs_review"], b["name"].lower()))
    return {"bots": bots, "unassigned": draft["unassigned"]}


def _workspace_url(c):
    row = c.execute("SELECT value FROM registry_metadata WHERE key='slack_workspace_url'").fetchone()
    return _json(row["value"], "") if row else ""


def _slack_link(team_url, channel, ts, thread_ts=None):
    return (
        permalink(team_url, channel, ts, thread_ts) if team_url else "https://slack.com/app_redirect?channel=" + channel
    )


def _slack_message(row, team_url=""):
    return {
        "event_id": row["event_id"],
        "channel": row["channel"],
        "thread_ts": row["thread_ts"],
        "ts": row["ts"],
        "author": row["author_name"] or row["user_id"] or row["author"],
        "text": row["text"] if not row["deleted_at"] else "",
        "deleted": bool(row["deleted_at"]),
        "edited": bool(row["edited_at"]),
        "state": row["state"],
        "reason": row["reason"],
        "url": _slack_link(team_url, row["channel"], row["ts"], row["thread_ts"]),
    }


def install_messaging(app, store, auth):
    @app.get("/api/v2/messaging/bots")
    def messaging_bots(request: Request):
        who = request.state.identity
        human_only(who)
        # One snapshot, so the per-bot checks share its rows (read_cache keeps them only inside a transaction); closed
        # before Gmail is asked for the review counts.
        with store.read_transaction() as c:
            draft = _draft(c, who, auth, store.settings)
        with store.read() as c:
            counts = review_counts(c, _review_addresses(draft))
        return _finish(draft, counts)

    @app.get("/api/v2/messaging/bots/{bot}")
    def messaging_bot(request: Request, bot: str, source: str = ""):
        who = request.state.identity
        human_only(who)
        with store.read() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            catalog = _catalog(c, who, auth, store.settings)
            found = next((row for row in catalog["bots"] if row["bot"] == bot), None)
            if not found:
                raise Problem("not_found", "Messaging bot not found", 404)
            sources = found["sources"]
            if source and source not in {item["id"] for item in sources}:
                raise Problem("forbidden", "This source is not assigned to this bot", 403)
            chosen = [item for item in sources if not source or item["id"] == source]
            mailboxes = [item["name"] for item in chosen if item["kind"] == "email"]
            slack_ids = [item["id"][6:] for item in chosen if item["kind"] == "slack"]
            instruction = c.execute(
                "SELECT content,updated_at FROM bot_agent_instructions WHERE bot=?", (bot,)
            ).fetchone()
            if not instruction:
                instruction = c.execute(
                    "SELECT content,updated_at FROM mail_agent_instructions WHERE bot=?", (bot,)
                ).fetchone()
            instructions = (
                {"content": instruction["content"], "updated_at": instruction["updated_at"], "published": True}
                if instruction and instruction["content"].strip()
                else {"content": found["description"], "updated_at": None, "published": False}
            )
            jobs = [
                dict(r)
                for r in c.execute(
                    "SELECT id, name, enabled, trigger_type, next_due_at FROM automations WHERE owner_id=? AND deleted_at IS NULL "
                    "ORDER BY name, id LIMIT 50",
                    ("bot:" + bot,),
                )
            ]
            mail = []
            if mailboxes:
                from . import gmail_live
                from .modules.channels.mail import mailbox_access

                domains = mailbox_access.company_domains(c)
                for address in mailboxes:
                    try:
                        page = gmail_live.list(c, address, limit=MAIL_SHOWN)["messages"]
                    except Problem:
                        continue  # the source's check error says why
                    hits = rule_hits(c, address, [item["id"] for item in page])
                    for item in page:
                        shown = live_message_public(address, item, domains)
                        shown["rule_hits"] = hits.get(item["id"], [])
                        mail.append(shown)
                mail = sorted(mail, key=lambda item: (item["epoch"], item["msg_id"]), reverse=True)[:MAIL_SHOWN]
            slack = []
            posts = []
            if slack_ids and who.role == "owner":
                team_url = _workspace_url(c)
                marks = ",".join("?" * len(slack_ids))
                slack = [
                    _slack_message(row, team_url)
                    for row in c.execute(
                        f"SELECT * FROM slack_events WHERE channel IN ({marks}) AND deleted_at IS NULL "
                        "ORDER BY ts DESC LIMIT 40",
                        tuple(slack_ids),
                    )
                ]
                from .thread_api import require_message_read

                for row in c.execute(
                    f"SELECT * FROM ({OS.POSTS}) WHERE bot=? AND channel IN ({marks}) "
                    "ORDER BY created_at DESC LIMIT 20",
                    (bot, *slack_ids),
                ):
                    message = H.message(c, row["message_id"])
                    if not message:
                        continue
                    try:
                        require_message_read(c, auth, who, message)
                    except Problem:
                        continue
                    posts.append(
                        {
                            "channel": row["channel"],
                            "thread_ts": row["thread_ts"],
                            "text": row["text"],
                            "state": OS.status(row),
                            "created_at": row["created_at"],
                            "error": row["error"],
                            "url": _slack_link(team_url, row["channel"], row["slack_ts"] or row["thread_ts"]),
                        }
                    )
            return {
                "bot": found,
                "source": source,
                "instructions": instructions,
                "automations": jobs,
                "slack_posts": posts,
                "mail": mail,
                "slack": slack,
            }

    @app.get(
        "/api/v2/messaging/bots/{bot}/slack-thread",
        **api_v2(
            "Bots",
            "getBotSlackThread",
            "The owner only: one Slack thread in a channel the agent reads, oldest first, up to 100 messages",
            "SlackThread",
            parameters={"channel": "The Slack channel id", "thread_ts": "The thread's first message ts"},
            responses={
                "403": error("forbidden: not the owner, or the agent does not read this channel"),
                "404": error("not_found: no such agent, or no such thread"),
            },
        ),
    )
    def messaging_slack_thread(request: Request, bot: str, channel: str = "", thread_ts: str = ""):
        who = request.state.identity
        human_only(who)
        if who.role != "owner":
            raise Problem("forbidden", "Slack channel history is available only to the owner", 403)
        with store.read() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            channels = channel_hooks.slack().channel_map(c, store.settings)
        if not channel or bot not in (channels.get(channel) or {}).get("readers", []):
            raise Problem("forbidden", "This bot does not read this channel", 403)
        if not thread_ts:
            raise Problem("thread", "thread_ts is required", 422)
        with store.read() as c:
            if not H.bot(c, bot):
                raise Problem("not_found", "Messaging bot not found", 404)
            auth.require_read(c, who, bot, "Messaging bot not found")
            rows = c.execute(
                "SELECT * FROM slack_events WHERE channel=? AND thread_ts=? ORDER BY ts LIMIT 100", (channel, thread_ts)
            ).fetchall()
            if not rows:
                raise Problem("not_found", "Slack thread not found", 404)
            team_url = _workspace_url(c)
            return {
                "channel": channel,
                "thread_ts": thread_ts,
                "messages": [_slack_message(row, team_url) for row in rows],
            }

    @app.get(
        "/api/v2/messaging/bots/{bot}/slack-digests/{digest_id}",
        **api_v2(
            "Bots",
            "getBotSlackPass",
            "The owner only: a Slack pass the agent was given before it read channels through its threads, kept read-only",
            "SlackPass",
            responses={
                "403": error("forbidden: not the owner"),
                "404": error("not_found: no such agent, or no such pass"),
            },
        ),
    )
    def messaging_slack_digest(request: Request, bot: str, digest_id: str):
        """A Slack pass the gateway wrote before bots read channels through their threads (D9-5): kept, read-only."""
        who = request.state.identity
        human_only(who)
        if who.role != "owner":
            raise Problem("forbidden", "Slack channel history is available only to the owner", 403)
        with store.read() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            channels = channel_hooks.slack().channel_map(c, store.settings)
        covered = {cid for cid, entry in channels.items() if bot in entry["readers"]}
        with store.read() as c:
            if not H.bot(c, bot):
                raise Problem("not_found", "Messaging bot not found", 404)
            auth.require_read(c, who, bot, "Messaging bot not found")
            digest = c.execute("SELECT * FROM slack_digests WHERE id=? AND reader=?", (digest_id, bot)).fetchone()
            if not digest:
                raise Problem("not_found", "Slack pass not found", 404)
            ids = _json(digest["event_ids"], [])[:500]
            messages = []
            if ids:
                marks = ",".join("?" * len(ids))
                team_url = _workspace_url(c)
                messages = [
                    _slack_message(row, team_url)
                    for row in c.execute(
                        f"SELECT * FROM slack_events WHERE event_id IN ({marks}) ORDER BY ts", tuple(ids)
                    )
                    if row["channel"] in covered
                ]
            return {
                "id": digest_id,
                "created_at": digest["created_at"],
                "count": digest["count"],
                "skipped": digest["skipped"],
                "messages": messages,
            }
