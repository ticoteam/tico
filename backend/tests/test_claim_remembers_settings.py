"""What a handout remembers of the agents it passes over is their stored settings alone, until one changes
(execution_picking._remembered): a change to those, or to anything else a check reads, holds or frees an agent on the
very next pick, and the order of the picks is the one a pick with nothing remembered makes."""

import json

import pytest

from backend import bot_settings as BS
from backend import execution_picking, holds, login_holds, usage_limits
from backend.auth import Identity
from backend.models import Claim
from backend.store import H
from backend.tests.helpers.api import post, ready
from backend.tests.helpers.claim_statements import CAPABILITIES, seed

BOTS = ("turn-00", "turn-01", "turn-02")
GATEWAY = {"name": "turn-00", "runtime": "pi", "model": "tico-medium"}  # needs an isolated computer: this one is not


class Desk:
    """The picks of one computer, each in a snapshot of its own as each claim's is."""

    def __init__(self, api, count=3):
        self.api, self.store, self.engine = api, api.app.state.store, api.app.state.execution
        self.machine = seed(api, "turn", count)
        self.who = Identity("runner:" + self.machine["runner_id"], "runner", runner_id=self.machine["runner_id"])

    def look(self, c, skip=(), **busy):
        return self.engine.candidate(c, self.who, Claim(**busy), self.engine.runner(c, self.who), skip=skip)

    def pick(self, skip=(), **busy):
        with self.store.read_transaction() as c:
            row = self.look(c, skip, **busy)
        return row and dict(row)

    def bot(self, **busy):
        row = self.pick(**busy)
        return row and row["bot_id"]

    def order(self):
        """Every job, as the picks hand them out one after another."""
        taken = []
        while row := self.pick(taken):
            taken.append(row["id"])
        return taken

    def write(self, change):
        with self.store.transaction() as c:
            change(c)


def settings(c):
    BS.write(c, BOTS[0], GATEWAY)


def settings_back(c):
    BS.write(c, BOTS[0], {"name": BOTS[0], "runtime": "fake"})


def paused(c):
    c.execute("UPDATE bots SET state='paused' WHERE id=?", (BOTS[0],))


def running(c):
    c.execute("UPDATE bots SET state='active' WHERE id=?", (BOTS[0],))


def draining(c):
    c.execute("INSERT INTO bot_control(bot,draining) VALUES(?,1)", (BOTS[0],))


def not_draining(c):
    c.execute("DELETE FROM bot_control WHERE bot=?", (BOTS[0],))


def held(c):
    until = H.shift(H.now(), hours=1)
    holds.put(c, holds.CLAIM_ERROR, "bot", BOTS[0], actor=H.TICO_ACTOR, bot_id=BOTS[0], until_at=until)


def released(c):
    c.execute("UPDATE holds SET released_at=? WHERE bot_id=?", (H.now(), BOTS[0]))


@pytest.mark.parametrize(
    "stop, free",
    [(settings, settings_back), (paused, running), (draining, not_draining), (held, released)],
    ids=["settings", "paused", "draining", "held"],
)
def test_a_change_holds_or_frees_an_agent_on_the_very_next_pick(api, stop, free):
    desk = Desk(api)
    assert [desk.bot(), desk.bot()] == [BOTS[0]] * 2  # the second pick has the first one's settings in memory
    desk.write(stop)
    assert desk.bot() == BOTS[1]
    desk.write(free)
    assert desk.bot() == BOTS[0]


def test_what_a_computer_reports_counts_on_the_very_next_pick(api):
    desk = Desk(api)
    assert desk.bot() == BOTS[0]
    ready(api, desk.machine, BOTS[1:], CAPABILITIES)
    assert desk.bot() == BOTS[1]
    ready(api, desk.machine, BOTS, CAPABILITIES)
    assert desk.bot() == BOTS[0]
    assert desk.bot(busy_bots=[BOTS[0]]) == BOTS[1]
    assert desk.bot(busy_lanes=[BOTS[0] + "|main"]) == BOTS[1]
    assert desk.bot() == BOTS[0]


def test_a_limit_and_a_login_hold_count_on_the_very_next_pick(api, monkeypatch):
    desk = Desk(api)
    assert desk.bot() == BOTS[0]
    spent = {BOTS[0]: 5.0}
    monkeypatch.setattr(usage_limits, "by_bot", lambda *_: spent)
    desk.write(lambda c: usage_limits.save_own(c, BOTS[0], {"daily_usd": 1}, "human:ana"))
    assert desk.bot() == BOTS[1]
    spent.clear()
    assert desk.bot() == BOTS[0]
    computer = desk.machine["runner_id"]
    desk.write(lambda c: login_holds.record(c, computer, "", "fake", H.now(), error="usage limit reached"))
    with desk.store.read_transaction() as c:
        waits = login_holds.holding(c, computer, "", "fake")
    assert waits == "held"
    # A person has written to none of them since: the login they share holds all three.
    assert desk.bot() is None
    desk.write(lambda c: login_holds.clear(c, computer, "", "fake"))
    assert desk.bot() == BOTS[0]


def test_a_login_hold_stops_only_the_agents_on_that_tool(api):
    """One pass keeps each login it works out by tool too: on a computer with one login per tool, `claude` shares the
    computer's own and `fake` has a home of its own, and a hold on either stops its agents alone."""
    desk = Desk(api)
    other = BOTS[2]
    desk.write(lambda c: BS.write(c, other, {"name": other, "runtime": "claude", "model": "opus"}))
    signed_in = {"installed": True, "authenticated": "ready"}
    tools = {bot: "claude" if bot == other else "fake" for bot in BOTS}
    report = {
        "version": "test",
        "platform": "test",
        "capabilities": [*CAPABILITIES, "computer_logins_v1"],
        "readiness": {
            "schema_version": 1,
            "computer_profile": "work",
            "runtimes": {"fake": signed_in, "claude": {**signed_in, "shared_login": True}},
            "bots": {bot: {"ready": True, "runtime": tool, "sign_in": "ready"} for bot, tool in tools.items()},
        },
    }
    post(api, "runners/heartbeat", report, token=desk.machine["token"])
    computer = desk.machine["runner_id"]
    with desk.store.read() as c:
        owners = {row["id"]: row["bot_id"] for row in c.execute("SELECT id,bot_id FROM jobs")}

    def agents():
        return [owners[job] for job in desk.order()]

    assert agents() == list(BOTS)
    for login, free in ((("work", "fake"), [other]), (("", "claude"), [BOTS[0], BOTS[1]])):
        desk.write(lambda c, at=login: login_holds.record(c, computer, *at, H.now(), error="usage limit reached"))
        assert agents() == free
        desk.write(lambda c, at=login: login_holds.clear(c, computer, *at))
    assert agents() == list(BOTS)


def test_a_branch_follows_its_originals_change_on_the_very_next_pick(api):
    """An agent that shares another's settings (`shared_from`) is remembered with them: the original's own change moves
    the branch's task from the main lane, which is taken, to a lane of its own."""
    desk = Desk(api)
    branch, original = BOTS[0], BOTS[1]
    desk.write(lambda c: BS.write(c, branch, {"name": branch, "runtime": "fake", "shared_from": original}))
    desk.write(lambda c: BS.write(c, original, {"name": original, "runtime": "fake", "session": "bot"}))
    desk.write(lambda c: c.execute("UPDATE jobs SET state='canceled'"))
    post(api, "tasks", {"owner": branch, "title": "Read the notes", "body": "Read them."})
    lanes = {"busy_lanes": [branch + "|main"]}
    assert [desk.bot(), desk.bot(**lanes)] == [branch, None]
    desk.write(lambda c: BS.write(c, original, {"name": original, "runtime": "fake", "session": "task"}))
    assert desk.bot(**lanes) == branch


def test_a_change_that_is_rolled_back_is_never_remembered(api):
    """The write sees its own change, and shares nothing: a later write reuses the counter's value it had reached."""
    desk = Desk(api)
    assert desk.bot() == BOTS[0]

    class Undone(Exception):
        pass

    def undone(c):
        settings(c)
        assert desk.look(c)["bot_id"] == BOTS[1]
        raise Undone

    with pytest.raises(Undone):
        desk.write(undone)
    assert desk.bot() == BOTS[0]
    desk.write(lambda c: BS.write(c, BOTS[2], {"name": BOTS[2], "runtime": "fake", "session": "bot"}))
    assert desk.bot() == BOTS[0]


def test_nobody_can_change_what_is_remembered(api):
    desk = Desk(api)
    desk.write(lambda c: BS.write(c, BOTS[0], {"name": BOTS[0], "runtime": "fake", "fallback": {"off": True}}))
    assert desk.bot() == BOTS[0]
    kept = desk.store.roster_rows[("claim.followed", BOTS[0])][1]
    for change in (lambda: kept.update(runtime="other"), lambda: kept["fallback"].pop("off")):
        with pytest.raises(TypeError):
            change()
    assert json.loads(json.dumps(kept))["fallback"] == {"off": True}


def test_the_order_is_the_one_with_nothing_remembered(api, monkeypatch):
    desk = Desk(api, count=6)
    for n in (4, 1):
        post(api, "tasks", {"owner": f"turn-0{n}", "title": f"Task {n}", "body": "Do it."})
        post(api, f"chat/turn-0{n}", {"text": "And this."})

    def mixed(c):
        ids = [row[0] for row in c.execute("SELECT id FROM jobs WHERE state='queued' ORDER BY created_at,id")]
        c.execute("UPDATE jobs SET redirect=1 WHERE id=?", (ids[3],))
        c.execute("UPDATE jobs SET created_at=? WHERE id=?", (H.shift(H.now(), hours=-2), ids[-1]))

    desk.write(mixed)
    with desk.store.read() as c:
        queued = c.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0]
        redirected = c.execute("SELECT id FROM jobs WHERE redirect=1").fetchone()[0]
    desk.pick()
    warm = desk.order()
    monkeypatch.setattr(execution_picking, "_remembered", lambda _c, _name, _bot, build: build())
    assert warm == desk.order() and len(warm) == queued == 10
    assert warm[0] == redirected
