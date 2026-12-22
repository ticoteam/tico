"""Read-only replay of a bot's queue on the first warm shared computer.

An operator supplies independently verified QA inputs. Treat the output as a capacity
estimate only. No assignment, lease, token, billing or cloud operation is issued here.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

from . import agent_subscriptions, check_models, model_subscriptions
from . import bot_settings, cloud_machines as CM, compute_pool, execution, org_turns
from . import pool_scheduler, runner_versions, shared_bots, start_places, worktrees
from .models import Claim
from .store import H, bot_readiness

PILOT_LIMIT = 24
WINDOW = 100


def room(c, worker):
    if not worker or not worker["online"]:
        return 0, "offline"
    rid = worker["id"]
    if runner_versions.holding_since(c, rid):
        return 0, "updating"
    if not pool_scheduler.available(c, worker) or (worker["tier"] and worker["cloud"]["state"] != "running"):
        return 0, "unavailable"
    if reason := start_places.computer_hold(c, rid, row=worker):
        return 0, reason[0]
    if start_places.ready_waiting(c, rid):
        return 0, "earlier_start"
    disk = worker["disk"]
    if not disk or CM.low_disk(disk):
        return 0, "disk"
    reserve = max(CM.GROW_FREE_GB * 1024**3, (disk["total_bytes"] * CM.GROW_FREE_PCT + 99) // 100)
    limits = {
        "turn_limit": start_places.turn_limit(worker) - sum(start_places.held(c, rid).values()),
        "live_limit": start_places.live_limit(worker) - sum(start_places.live(c, rid).values()),
        "build_limit": start_places.build_limit(worker) - start_places.builds_held(c, rid),
        "disk": (disk["free_bytes"] - reserve) // start_places.BUILD_DISK_BYTES,
    }
    reason = min(limits, key=limits.__getitem__)
    return max(0, limits[reason]), reason


def affinity(c, job, task, message, conversation, config):
    bot = job["bot_id"]
    if not task or not message or not conversation or not execution.stage_wake(message.get("refs")):
        return "not_task_check"
    if message["sender_id"] != H.TICO_ACTOR or set(compute_pool.CALL_REFS).intersection(message["refs"]):
        return "local_input"
    if config.get("folder") or shared_bots.source_of(config) or conversation.get("live_meeting_id"):
        return "local_input"
    if (
        job["attempt_id"]
        or job["redirect"]
        or compute_pool.fresh_recovery(job)
        or execution.continuation_run(c, job["id"])
    ):
        return "continuation"
    if execution.job_lane(c, bot, config, message, conversation) != "task:" + task:
        return "shared_session"
    if c.execute("SELECT 1 FROM attempts WHERE bot_id=? AND task_id=? LIMIT 1", (bot, task)).fetchone():
        return "existing_session"
    if worktrees.worktree_homes(c, bot, task):
        return "worktree_home"
    if not c.execute(
        "SELECT 1 FROM tasks WHERE id=? AND owner_id=? AND private=0 AND status='open'", (task, "bot:" + bot)
    ).fetchone():
        return "task_scope"
    return ""


def provider(c, settings, target, job, config, msg, cv, task, row, used):
    bot = job["bot_id"]
    model, payment = execution.queued_payer(
        c, settings, target, job, config, msg, cv, task, check_models.of(c, task, bot)
    )
    row["runtime"] = model.get("runtime")
    row["model"] = model.get("model")
    if not pool_scheduler.compatible(target, bot, model):
        return "runtime_unavailable"
    if not compute_pool.allowed_payment(c, payment):
        return "payer_wait"
    if payment:
        plan = payment.subscription
        if not plan or plan["owner_id"] or not agent_subscriptions.portable(c, plan):
            return "local_provider"
        if model_subscriptions.owned(plan["kind"]):
            sid = plan["id"]
            left = plan["max_live_turns"] - plan["live_turns"] - used.get(sid, 0)
            if left <= 0:
                return "provider_limit"
            used[sid] = used.get(sid, 0) + 1
    return ""


def preview(c, executor, bot, approvals=None):
    """One read snapshot. Count each estimated start against every shared limit."""
    settings = executor.store.settings
    config = bot_settings.read(c, bot)
    binding = c.execute(
        """SELECT a.runner_id,a.generation,b.pool_id FROM assignments a
        JOIN bot_pools b ON b.bot=a.bot WHERE a.bot=? AND NOT EXISTS
        (SELECT 1 FROM burst_guests g WHERE g.bot=a.bot)""",
        (bot,),
    ).fetchone()
    if not binding:
        raise ValueError("A settled home in a Pool is required")
    members = pool_scheduler.fleet(c, binding["pool_id"], CM.now())
    home = next((m for m in members.values() if m["id"] == binding["runner_id"]), None)
    if not home:
        raise ValueError("The home is outside the Pool")
    target = members.get(CM.SHARED)
    if target is home:
        target = None
    home_slots, home_hold = room(c, home)
    slots, hold = room(c, target)
    ceiling = min(start_places.bot_limit(config) or PILOT_LIMIT, PILOT_LIMIT)
    bot_slots = max(0, ceiling - start_places.bot_held(c, bot))
    company = org_turns.admission(c)
    org_slots = max(0, company["stop"] - company["in_use"])
    report = bot_readiness(home["doc"], bot)
    head = report.get("repository_revision", "")
    repo = execution.runner_repository(c, settings, bot)
    jobs = c.execute(
        "SELECT * FROM jobs WHERE bot_id=? AND state='queued' ORDER BY created_at,id LIMIT ?", (bot, WINDOW + 1)
    ).fetchall()
    reasons = (
        {
            job["id"]: why
            for job, why in execution.queued_reasons(
                c, settings, home["id"], bot, sample=[j["id"] for j in jobs[:WINDOW]]
            )
        }
        if jobs
        else {}
    )
    rows = []
    result = dict(
        mode="preview",
        home=home["id"],
        target=target and target["id"],
        generation=binding["generation"],
        home_slots=home_slots,
        target_slots=slots,
        bot_slots=bot_slots,
        company_slots=org_slots,
        ceiling=ceiling,
        more=len(jobs) > WINDOW,
        jobs=rows,
    )
    seen = set()
    used = {}
    for job in jobs[:WINDOW]:
        jid = job["id"]
        msg = H.message(c, job["message_id"])
        cv = H.conversation(c, msg["conversation_id"]) if msg else None
        task = execution.work_task_id(msg, cv) if msg else None
        why = "scheduled" if job["held"] else reasons.get(jid, "not_claimable")
        row = dict(
            job=jid,
            task=task,
            queued_at=job["created_at"],
            home_wait=why or (home_hold if not home_slots else ""),
            destination=None,
        )
        rows.append(row)
        reason = affinity(c, job, task, msg, cv, config)
        approval = (approvals or {}).get(jid)
        if reason:
            row["reason"] = reason
        elif (
            not isinstance(approval, dict)
            or approval.get("kind") != "qa_report"
            or approval.get("task") != task
            or type(approval.get("generation")) is not int
            or approval["generation"] != binding["generation"]
        ):
            row["reason"] = "not_allowlisted"
        elif not target or approval.get("runner") != target["id"]:
            row["reason"] = "outside_pilot"
        elif (
            not repo
            or approval.get("repo") != repo
            or not re.fullmatch(r"[a-f0-9]{40}", head or "")
            or head != approval.get("published_commit")
            or report.get("published") is not True
            or report.get("configuration_valid") is not True
            or report.get("repository_present") is not True
            or not home["online"]
        ):
            row["reason"] = "unverified_revision"
        elif why:
            row["reason"] = why
        elif task in seen:
            row["reason"] = "shared_session"
        elif not bot_slots or not org_slots:
            row["reason"] = "bot_limit" if not bot_slots else "company_limit"
        elif not slots:
            row["reason"] = hold
        elif target["doc"].get("isolated") is not True:
            row["reason"] = "runtime_or_isolation"
        elif compute_pool.slot_admission(c, executor, target, burst=True) is not False:
            row["reason"] = "target_held"
        elif not executor._candidate(c, Claim(bot=bot), target, jid, False, None, (), home["id"], preparing=True):
            row["reason"] = "target_claim_refused"
        elif refusal := provider(c, settings, target, job, config, msg, cv, task, row, used):
            row["reason"] = refusal
        else:
            row.update(reason="would_offer", destination=target["id"])
            seen.add(task)
            slots -= 1
            bot_slots -= 1
            org_slots -= 1
    return result


def main():
    from .config import Settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("bot")
    parser.add_argument("--approvals", type=Path)
    args = parser.parse_args()
    approvals = json.loads(args.approvals.read_text()) if args.approvals else {}
    settings = Settings(db_path=args.snapshot)
    executor = execution.Execution(SimpleNamespace(settings=settings), None)
    with closing(sqlite3.connect(args.snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        bot = H.resolve_bot(c, args.bot)
        if not bot:
            parser.error("Unknown bot")
        print(json.dumps(preview(c, executor, bot["id"], approvals), indent=2))


if __name__ == "__main__":
    main()
