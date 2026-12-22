"""Every computer's heartbeat runs under the single write lock, and most repeat the last report: such a beat reads each
table once however many bots and profiles the computer has, and still does each thing a changed report asks for."""

import json

from backend import bot_settings as BS, model_subscriptions
from backend.store import H, encode
from backend.tests.helpers.api import assign, post, runner
from backend.tests.helpers.claim_statements import traced

BOTS = [f"beat-{n}" for n in range(5)]
PROFILES = [f"login-{n}" for n in range(4)]


def computer(api):
    """A computer with five bots, each the inbox bot of a person."""
    people = [{"id": "ana", "email": "ana@acme.example", "primary_for": ["*"]}]
    people += [{"id": f"p{n}", "email": f"p{n}@acme.example", "inbox_bot": bot} for n, bot in enumerate(BOTS)]
    # One more person's inbox bot, which runs on no computer.
    people.append({"id": "away", "email": "away@acme.example", "inbox_bot": "beat-away"})
    bots = {bot: {"name": bot, "runtime": "fake", "status": "active"} for bot in [*BOTS, "beat-away"]}
    with api.app.state.store.transaction() as c:
        H.sync_registry(c, bots, {"people": people})
        for bot, config in bots.items():
            c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
            BS.write(c, bot, config)
    machine = runner(api)
    for bot in BOTS:
        assign(api, machine, bot)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('people',?)", (encode({"people": people}),))
    return machine


def reading(at, used):
    return {"used_percent": used, "resets_at": H.shift(at, days=3), "reported_at": at, "origin": "login"}


def report(at, used=10, **fields):
    runtimes = {"claude": {"installed": True, "authenticated": "ready", "weekly": reading(at, used)}}
    readiness = {"schema_version": 1, "runtimes": runtimes, "bots": {bot: {"ready": True} for bot in BOTS}}
    return {"version": "test", "platform": "test", "readiness": readiness, **fields}


def profile(name, signed_in=True, **windows):
    return {"name": name, "runtimes": {"claude": {"signed_in": signed_in, **windows}}}


def beat(api, machine, body):
    """The answer to one heartbeat, and the statements it ran."""
    with traced(api) as seen:
        answer = post(api, "runners/heartbeat", body, machine["token"])
    return answer, seen


def having(statements, *words):
    return [s for s in statements if all(word in s for word in words)]


def stored_profiles(api, machine):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT profile,runtimes FROM computer_profiles WHERE runner_id=?", (machine["runner_id"],))
        return {name: json.loads(runtimes) for name, runtimes in rows}


def test_a_repeated_beat_reads_each_table_once_and_a_changed_one_still_keeps_its_usage(api, monkeypatch):
    machine, now = computer(api), H.now()
    remembered = []
    monkeypatch.setattr(model_subscriptions, "remember_turn_usage", lambda c, rid, seen: remembered.append((rid, seen)))
    instructions = {bot: f"# {bot}" for bot in [*BOTS, "beat-away"]}
    body = report(
        now,
        profiles=[profile(name, weekly=reading(now, 20)) for name in PROFILES],
        agent_instructions=instructions,
        mail_agent_instructions=instructions,
    )
    beat(api, machine, body)
    assert len(remembered) == 1
    before = stored_profiles(api, machine)
    assert set(before) == set(PROFILES)

    _, seen = beat(api, machine, body)
    assert len(having(seen, "SELECT", "FROM computer_profiles")) == 1, seen
    assert not having(seen, "DELETE FROM computer_profiles") and not having(seen, "INSERT INTO computer_profiles")
    # Two reads of the computer's bots, one for its refusals and one for its instructions; none for a single bot.
    assert len(having(seen, "SELECT bot FROM assignments WHERE runner_id=")) == 2, seen
    assert not having(seen, "SELECT 1 FROM assignments"), seen
    assert not having(seen, "SELECT restart_requested_at"), seen
    assert len(remembered) == 1 and stored_profiles(api, machine) == before
    with api.app.state.store.read() as c:
        for table in ("bot_agent_instructions", "mail_agent_instructions"):
            kept = {row[0]: row[1] for row in c.execute(f"SELECT bot,content FROM {table} WHERE bot LIKE 'beat-%'")}
            assert kept == {bot: f"# {bot}" for bot in BOTS}  # never those of a bot on no computer

    changed = report(H.shift(now, seconds=1), used=30)
    beat(api, machine, changed)
    assert len(remembered) == 2
    runner_id, runtimes = remembered[-1]
    assert runner_id == machine["runner_id"] and runtimes["claude"]["weekly"]["used_percent"] == 30


def test_a_restart_goes_to_the_runner_once_beside_its_owners_settings(api):
    machine, body = computer(api), report(H.now())
    rid = machine["runner_id"]
    first, _ = beat(api, machine, body)
    assert "restart" not in first and (first["performance"], first["turns_at_once"]) == (True, None)
    post(api, f"computers/{rid}/restart", {})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET performance='off',turns_at_once=3 WHERE id=?", (rid,))
    asked, _ = beat(api, machine, body)
    assert (asked["restart"], asked["performance"], asked["turns_at_once"]) == (True, False, 3)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT restart_requested_at FROM runners WHERE id=?", (rid,)).fetchone()[0] is None
    after, _ = beat(api, machine, body)
    assert "restart" not in after and (after["performance"], after["turns_at_once"]) == (False, 3)


def test_a_profile_keeps_its_newest_reading_whatever_order_reports_arrive_in(api):
    machine, now = computer(api), H.now()
    earlier, later = H.shift(now, hours=-2), H.shift(now, hours=-1)

    def send(*profiles):
        beat(api, machine, report(now, profiles=list(profiles)))
        return {
            name: (runtimes["claude"]["weekly"] or {}).get("used_percent")
            for name, runtimes in stored_profiles(api, machine).items()
        }

    assert send(profile("login-0", weekly=reading(later, 40)), profile("login-1")) == {"login-0": 40, "login-1": None}
    assert send(profile("login-0", weekly=reading(earlier, 15)), profile("login-1")) == {"login-0": 40, "login-1": None}
    # A name sent twice: each is compared with what was stored before the beat, and the last one is kept.
    twice = [profile("login-0", weekly=reading(now, 60)), profile("login-0", weekly=reading(earlier, 15))]
    assert send(*twice) == {"login-0": 40}
    assert send(profile("login-0", weekly=reading(now, 60))) == {"login-0": 60}


def test_a_refusal_ends_when_its_profile_is_signed_in_or_ready_and_not_before(api):
    machine, now = computer(api), H.now()
    signed_in, ready, signed_out, unreported = BOTS[:4]
    on = {signed_in: "login-0", ready: "login-1", signed_out: "login-2", unreported: "login-3"}
    with api.app.state.store.transaction() as c:
        for bot, name in on.items():
            blocked = {"runner_id": machine["runner_id"], "profile": name, "runtime": "claude"}
            c.execute("INSERT INTO registry_metadata VALUES(?,?)", (f"subscription-unavailable:{bot}", encode(blocked)))

    def refused(third):
        body = report(now, profiles=[profile("login-0"), profile("login-1", None), profile("login-2", third)])
        ready_here = {name: {"installed": True, "authenticated": "ready"} for name in PROFILES}
        body["readiness"]["runtimes"]["claude"]["profiles"] = ready_here
        beat(api, machine, body)
        prefix = "subscription-unavailable:"
        with api.app.state.store.read() as c:
            rows = c.execute("SELECT key FROM registry_metadata WHERE key LIKE ?", (prefix + "%",))
            return {row[0].removeprefix(prefix) for row in rows}

    # A profile the computer says is signed out keeps its refusal, and so does one it does not report at all.
    assert refused(False) == {signed_out, unreported}
    assert refused(True) == {unreported}
