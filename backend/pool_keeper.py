"""The Pool keeper: Decide picks which agent, if any, should move to another computer of its Pool.

- A person writes how the Pool should be used in plain English (`compute_pools.guidance`, `tico pool set --guidance`).
  What code can count stays in code (backend/pool_scheduler.py): low disk, offline and drained computers, scaling.
  In a Pool with guidance Decide also replaces the scheduler's reclaim and gentle moves, which would work against it,
  for as long as there is a decision model to ask (GUIDING_KEY).
- It asks only while an online computer is full or the Pool has guidance, and only when another computer has room, so
  a quiet Pool costs nothing. Two choices per look: the agent (or `leave`), then the computer (or `stay`).
- Decide only picks from what the scheduler allows: an idle agent, moved at most once per GUIDED_REST, onto an online
  computer with room, disk and the agent's tools. It never wakes or rents a machine, but may take an agent off one that
  is asleep. A full computer gives one agent an hour, since its running turns stay and an emptied one is no less full.
- The Pool is looked at again as the move is made. No answer, or one below the set's threshold, changes nothing.
"""

import logging
import time

from clients import judge as J

from . import cloud_machines as CM, cloud_machines_bases as bases, decide_groups as DG, judge as decide, performance
from . import pool_scheduler as scheduler, start_places
from .store import H

QUESTION_SET = "pool-keeper"
EVERY = 10 * 60
AGENTS = 200  # the most options of one look (a choice takes 255), the agents with the most turn time first

log = logging.getLogger("hub")


def look(c, pool, at):
    """What Decide reads about this Pool, with the agents that may move; None when there is nothing to ask."""
    members = {
        key: m
        for key, m in scheduler.fleet(c, pool["id"], at).items()
        if m["id"] and not m["revoked_at"] and (m["online"] or m["cloud"].get("state") in ("stopping", "stopped"))
    }
    if len(members) < 2:
        return None
    loads = performance.load_statuses(c, [m["id"] for m in members.values()], int(at))
    room = {
        key
        for key, m in members.items()
        if m["online"]
        and scheduler.available(c, m)
        and not CM.claim_status(c, m["id"])[0]
        and not CM.low_disk(m["disk"])
        and scheduler.has_capacity(c, m, loads[m["id"]])
    }
    # A computer that only stopped sending readings is not known to be full, and a paused one keeps its agents.
    full = {
        key
        for key, m in members.items()
        if m["online"]
        and not start_places.paused(m)
        and not scheduler.has_capacity(c, m, loads[m["id"]])
        and (start_places.computer_hold(c, m["id"], row=m, status=loads[m["id"]]) or ("",))[0]
        != start_places.NOT_REPORTING
    }
    guidance = pool["guidance"]
    if not room or not (guidance or full):
        return None
    found = {
        r["bot"]: key
        for key in (members if guidance else full)
        if not start_places.paused(members[key])
        and room - {key}
        and (key not in full or scheduler.elapsed(c, scheduler.GUIDED_KEY + key, at, bases.BASE_MOVE_GAP))
        for r in scheduler.movable(c, members[key], "guided", at)
    }
    minutes = bases.turn_minutes(c, list(found), at)
    chosen = sorted(found, key=lambda b: (-minutes.get(b, 0), b))[:AGENTS]
    if not chosen:
        return None
    names = {
        r["id"]: r["display_name"] or r["slug"]
        for r in c.execute(f"SELECT id,slug,display_name FROM bots WHERE id IN ({','.join('?' * len(chosen))})", chosen)
    }
    computers = {f"computer{n}": m for n, m in enumerate(members.values(), 1)}
    agents = {f"agent{n}": bot for n, bot in enumerate(chosen, 1)}
    jobs = c.execute(
        "SELECT name,about,state,runner_id FROM compute_jobs WHERE pool_id=? AND ended_at IS NULL LIMIT 20",
        (pool["id"],),
    ).fetchall()
    at_work = {m["id"]: option for option, m in computers.items()}
    return {
        "pool": pool["id"],
        "computers": computers,
        "room": [option for option, m in computers.items() if m["key"] in room],
        "agents": {option: (bot, at_work[members[found[bot]]["id"]]) for option, bot in agents.items()},
        "state": {
            "guidance": guidance,
            "now": time.strftime("%A %H:%M UTC", time.gmtime(at)),
            "computers": {
                option: computer(c, m, loads[m["id"]]["latest_sample"], m["key"] in full)
                for option, m in computers.items()
            },
            "agents": {
                option: {
                    "name": names[bot],
                    "on": at_work[members[found[bot]]["id"]],
                    "minutes_this_week": round(minutes.get(bot, 0)),
                }
                for option, bot in agents.items()
            },
            "jobs": [
                {"what": j["about"][:200] or j["name"], "on": at_work.get(j["runner_id"], "waiting for room")}
                for j in jobs
            ],
        },
    }


def computer(c, m, sample, full):
    sample = sample if sample and not sample["stale"] else {}
    return {
        "name": m["label"],
        "owned": not m["tier"],
        "always_on": bool(m["tier"] and m["cloud"]["always_on"]),
        "asleep": not m["online"],
        "full": full,
        "cpu_pct": sample.get("cpu_pct"),
        "memory_pct": sample.get("mem_pct"),
        "disk_busy": start_places.disk_busy(m) if m["id"] else None,
        "docker": scheduler.docker(m),
        "disk_free_pct": round(bases._pct(m["disk"])) if m["disk"] else None,
        "turns_running": sum(start_places.held(c, m["id"]).values()),
        "turns_at_once": start_places.turn_limit(m),
        "agents": len(scheduler.active(c, m)),
    }


class Keeper:
    def __init__(self, store, execution, engine=None):
        self.store, self.execution, self.engine = store, execution, engine

    def periodic(self):
        from . import loops

        return loops.Periodic("pool_keeper", self.one_pass, every=EVERY, on_error=self._failed)

    def _failed(self, exc):
        log.error("Pool keeper look failed", exc_info=exc)

    def one_pass(self, at=None):
        at = CM.now() if at is None else at
        with self.store.read_transaction() as c:
            pools = c.execute("SELECT * FROM compute_pools ORDER BY id").fetchall()
            looks = [found for pool in pools if (found := look(c, pool, at))]
            guided = [pool["id"] for pool in pools if pool["guidance"]]
            if not looks and not guided:
                return
            primary = self.engine or decide.primary_engine(self.store.settings, self.store)
            engine = decide.server_engine(self.store, c, primary)
        if not engine:
            return
        if guided:
            with self.store.transaction() as c:
                for pid in guided:
                    CM.put_meta(c, scheduler.GUIDING_KEY + pid, str(at))
        for found in looks:
            self.consider(found, engine, at)

    def ask(self, engine, question, state, options):
        """The option picked at or above the set's threshold, else None: `leave`, `stay`, unsure or no answer."""
        qset = J.load_set(QUESTION_SET)
        calls = []
        asked = {question: J.with_options(qset["questions"][question], options)}
        reply = DG.ask_run(engine, [(state, asked)], qset["label"], calls)[0]
        with self.store.transaction() as c:
            for call in calls:
                H.event(c, H.TICO_ACTOR, "judge.call", qset["label"], DG.audit_row(call, qset["label"], about="pool"))
        if not isinstance(reply, dict):
            return None
        try:
            picked, confidence = J.choice(reply.get("answers") or {}, question)
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return picked if picked in options and confidence >= qset["thresholds"][question] else None

    def consider(self, found, engine, at):
        state, computers = found["state"], found["computers"]
        said = {
            option: f"{agent['name']}, on {computers[agent['on']]['label']}"
            for option, agent in state["agents"].items()
        }
        picked = self.ask(engine, "agent", state, said)
        if not picked:
            return
        bot, on = found["agents"][picked]
        with self.store.read_transaction() as c:
            others = {computers[o]["key"]: o for o in found["room"] if o != on}
            fits = scheduler.ranked(c, bot, [computers[o] for o in others.values()], at)
        options = {others[m["key"]]: m["label"] for m in fits}
        if not options:
            return
        target = self.ask(engine, "computer", {**state, "moving": state["agents"][picked]}, options)
        if not target:
            return
        with self.store.transaction() as c:
            pool = c.execute("SELECT * FROM compute_pools WHERE id=?", (found["pool"],)).fetchone()
            now = pool and look(c, pool, at)
            if not now or now["state"]["guidance"] != state["guidance"]:
                return
            sources = {who: now["computers"][o] for who, o in now["agents"].values()}
            room = {now["computers"][o]["key"]: now["computers"][o] for o in now["room"]}
            here, there = sources.get(bot), room.get(computers[target]["key"])
            if here and there and here["key"] == computers[on]["key"]:
                scheduler.transfer(c, self.execution, here, [there], "guided", at, bot)
