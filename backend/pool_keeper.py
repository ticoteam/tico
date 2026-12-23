"""The Pool keeper: Decide picks which agent, if any, should move to another computer of its Pool.

- A person writes how the Pool should be used in plain English (`compute_pools.guidance`, `tico pool set --guidance`).
  What code can count stays in code (backend/pool_scheduler.py): low disk, offline and drained computers, scaling.
- It asks only while an online computer is full or the Pool has guidance, and only when another computer has room, so
  a quiet Pool costs nothing. Two choices per look: the agent (or `leave`), then the computer (or `stay`).
- Decide only picks from what the scheduler allows: an idle agent, moved at most once per REST, onto an online computer
  with room, disk and the agent's tools. It never wakes or rents a machine. The move is checked again as it is made.
- No answer, or one below the set's threshold, changes nothing.
"""

import logging
import time

from clients import judge as J

from . import cloud_machines as CM, cloud_machines_bases as bases, decide_groups as DG, judge as decide, performance
from . import pool_scheduler as scheduler, start_places
from .store import H

QUESTION_SET = "pool-keeper"
EVERY = 10 * 60
REST = 6 * 3600  # an agent that moved stays this long, so two looks never send it back and forth
AGENTS = 40  # the options of one look: the agents with the most turn time

log = logging.getLogger("hub")


def rested(c, bot, at):
    last = CM.meta_float(c, bases.SETTLED_KEY + bot)
    return last is None or at - last >= REST


def look(c, pool, at):
    """What Decide reads about this Pool, with the agents that may move; None when there is nothing to ask."""
    members = {
        key: m
        for key, m in scheduler.fleet(c, pool["id"], at).items()
        if m["id"] and m["online"] and not m["revoked_at"]
    }
    if len(members) < 2:
        return None
    loads = performance.load_statuses(c, [m["id"] for m in members.values()], int(at))
    room = {
        key
        for key, m in members.items()
        if scheduler.available(c, m) and not CM.low_disk(m["disk"]) and scheduler.has_capacity(c, m, loads[m["id"]])
    }
    full = {key for key, m in members.items() if not scheduler.has_capacity(c, m, loads[m["id"]])}
    guidance = pool["guidance"].strip()
    if not room or not (guidance or full):
        return None
    found = {
        r["bot"]: key
        for key in (members if guidance else full)
        if room - {key}
        for r in scheduler.movable(c, members[key], "guided", at)
        if rested(c, r["bot"], at)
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
                option: computer(c, m, loads[m["id"]]["latest_sample"] or {}, m["key"] in full)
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
    return {
        "name": m["label"],
        "owned": not m["tier"],
        "full": full,
        "cpu_pct": sample.get("cpu_pct"),
        "memory_pct": sample.get("mem_pct"),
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
            primary = self.engine or decide.primary_engine(self.store.settings, self.store)
            engine = decide.server_engine(self.store, c, primary) if looks else None
        if engine:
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
            now = scheduler.fleet(c, found["pool"], at)
            here, there = (now.get(computers[o]["key"]) for o in (on, target))
            if here and there and rested(c, bot, at) and scheduler.has_capacity(c, there):
                scheduler.transfer(c, self.execution, here, [there], "guided", at, bot)
