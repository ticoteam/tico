"""GET /api/v2/bots/{bot}/turns reads each run, its message, its conversation's membership and its attempt details in
batches, so the statements it takes do not grow with how many turns the bot has (or how many of them failed). It
answers the shape the v2 contract declares, and only with the runs the caller may read."""

import contextlib
import json

import pytest

from backend import threads
from backend.store import H
from backend.tests.helpers import api as T
from backend.tests.helpers.api_app import api_client
from backend.tests.helpers.api import (  # noqa: F401  (the api fixture)
    as_member,
    assign,
    claim,
    get,
    post,
    ready,
    restrict,
    runner,
)
from backend.tests.helpers.openapi_v2 import conforms, served, undeclared

# Tool calls each run streams, as a runner reports them.
STEPS = 10


def runs(api, count, room=False, failed=False, machine=None):
    """`count` runs of bot `ops`, each answering a message from Ana: a direct chat, or (`room`) a room Ana and Ben share
    with the bot. A `failed` run ends failed instead of completed and keeps no turn row."""
    if machine is None:
        as_member(api, "ben@acme.example")
        machine = runner(api, "ana")
        assign(api, machine, "ops")
        ready(api, machine, ["ops"])
    for k in range(count):
        if room:
            with api.app.state.store.transaction() as c:
                shared = H.open_conversation(c, "human:ana", ["human:ana", "human:ben", "bot:ops"], subject=f"Room {k}")
            post(api, "messages", {"to": "ops", "text": f"Question {k}", "conversation_id": shared["id"]})
        else:
            post(api, "chat/ops", {"text": f"Question {k}"})
        aid = claim(api, machine)["id"]
        post(api, f"attempts/{aid}/started", {"thread_id": f"run {k}"}, machine["token"])
        rows = [{"seq": 1, "kind": "status", "payload": {"state": "active", "tool_events": True}}]
        for j in range(STEPS):
            call = {"tool": "Read", "item_id": f"r{k}-{j}"}
            rows += [
                {"seq": 2 + 2 * j, "kind": "tool", "payload": {**call, "status": "started"}},
                {"seq": 3 + 2 * j, "kind": "tool", "payload": {**call, "status": "completed"}},
            ]
        post(api, f"attempts/{aid}/events", {"events": rows}, machine["token"])
        if failed:
            with api.app.state.store.transaction() as c:
                # The run record goes (no trigger, so the attempt is no run); the failed attempt stays.
                c.execute("UPDATE attempts SET state='failed',finished_at=?,trigger=NULL WHERE id=?", (H.now(), aid))
        else:
            post(
                api,
                f"attempts/{aid}/complete",
                {"outcome": "completed", "text": f"Answer {k}.", "last_seq": len(rows)},
                machine["token"],
            )
    return machine


def turns_statements(api, monkeypatch, path, token="ana-test"):
    """GET `path` as `token`: the body, and the statements it took. Each request starts from cold roster and row
    caches, as a poll from a new process would."""
    from backend.tests.helpers.statement_scope import measuring, recorder

    store, seen = api.app.state.store, []
    store.roster_rows = {}
    store.row_cache = type(store.row_cache)()

    def traced(opened):
        @contextlib.contextmanager
        def borrowed(*args, **kwargs):
            with opened(*args, **kwargs) as c:
                c.set_trace_callback(recorder(seen))
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)

        return borrowed

    with monkeypatch.context() as patched:
        for name in ("read", "read_transaction", "transaction"):
            patched.setattr(store, name, traced(getattr(store, name)))
        with measuring(seen):
            response = api.get(path, headers=T.headers(token))
    assert response.status_code == 200, response.text
    return response.json(), len(seen)


def test_the_turns_list_takes_the_same_statements_however_many_turns_it_reads(tmp_path, monkeypatch):
    """Direct chats, rooms with people in them and failed runs in rooms, read together from one install."""
    counted = {}
    for name, count in (("small", 3), ("big", 20)):
        (tmp_path / name).mkdir()
        install = api_client(tmp_path / name, None)
        api = next(install)
        try:
            machine = None
            for shape in ({}, {"room": True}, {"room": True, "failed": True}):
                machine = runs(api, count, machine=machine, **shape)
            body, counted[name] = turns_statements(api, monkeypatch, "/api/v2/bots/ops/turns")
            assert len(body) == count * 3, len(body)
        finally:
            install.close()
    few, many = counted["small"], counted["big"]
    assert few > 0 and many > 0, (few, many)
    assert many - few <= 4, (
        f"GET /api/v2/bots/ops/turns takes {many} statements with 20 turns of each shape against {few} with 3: a read "
        "runs once per turn again instead of once for the whole list. Batch it (see threads.prime_members)."
    )


def test_priming_the_membership_reads_does_not_change_the_list(api, monkeypatch):
    """The batched membership read only warms what the per-row checks read: the list is the same without it."""
    runs(api, 4, room=True, failed=True)
    batched, _ = turns_statements(api, monkeypatch, "/api/v2/bots/ops/turns")
    with monkeypatch.context() as patched:
        patched.setattr(threads, "prime_members", lambda c, who, ids: None)
        unbatched, _ = turns_statements(api, monkeypatch, "/api/v2/bots/ops/turns")
    assert batched == unbatched
    assert len(batched) == 4


def test_the_turns_answer_matches_the_contract_and_leaves_out_what_the_caller_may_not_read(api):
    """Every shape of row (a finished run, a live one, a failed one with no record) is what listBotTurns declares, and
    a person outside a conversation never gets its runs, whether or not they have a record."""
    path = "/api/v2/bots/{bot}/turns"
    machine = runs(api, 1)
    direct = {row["id"] for row in get(api, "bots/ops/turns")}
    runs(api, 1, machine=machine, failed=True)
    runs(api, 1, machine=machine, room=True)
    runs(api, 1, machine=machine, room=True, failed=True)
    post(api, "chat/ops", {"text": "Still going"})
    live = claim(api, machine)["id"]
    load = {"at": 1.5, "cpu_pct": 12.5, "mem_pct": None, "running_turns": 1}
    timings = {"claimed_at": 1.5, "phases": {"first_text": 20}, "model_calls": None, "rule_check_ms": 3}
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO attempt_load_snapshots(attempt_id,at_start) VALUES(?,?) "
            "ON CONFLICT(attempt_id) DO UPDATE SET at_start=excluded.at_start",
            (live, json.dumps(load)),
        )
        c.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps({"timings": timings}), live))

    document = served(api, T.headers())
    declared = document["paths"][path]["get"]
    assert (declared["operationId"], declared["tags"]) == ("listBotTurns", ["Bots"])
    schema = declared["responses"]["200"]["content"]["application/json"]["schema"]
    everything = get(api, "bots/ops/turns")
    assert conforms(everything, schema, document) is None, conforms(everything, schema, document)
    assert undeclared(everything, schema, document) == []
    assert len(everything) == 5 and {"thread_id" in row for row in everything} == {True, False}
    going = next(row for row in everything if row["id"] == live)
    assert (going["load_start"], going["timings"]) == (load, timings)

    shared = get(api, "bots/ops/turns", token="ben-test")
    assert conforms(shared, schema, document) is None
    assert len(shared) == 2 and {"failure_reason" in row for row in shared} == {True, False}
    assert not {row["id"] for row in shared} & (direct | {live})
    assert get(api, "bots/ops/turns", token="cara-test") == []


def test_the_turns_list_refuses_a_caller_without_read_as_the_contract_says(api):
    as_member(api, "ben@acme.example")
    machine = runner(api, "ana")

    def refused(expected, code, token="ben-test"):
        assert get(api, "bots/ops/turns", token=token, expected=expected)["error"]["code"] == code

    refused(403, "identity", token=machine["token"])
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={}, write={})
    refused(403, "forbidden")
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={}, read={}, write={})
    refused(404, "not_found")
    responses = served(api, T.headers())["paths"]["/api/v2/bots/{bot}/turns"]["get"]["responses"]
    assert {"401", "403", "404", "422"} <= set(responses)


def test_an_unknown_bot_and_a_hidden_one_get_the_same_answer(api):
    """A caller cannot tell a bot hidden from them from a slug nobody uses: status, code and message all match, by slug
    or id, and with a bad `since` too. The owner gets the same 404 for the unknown slug."""
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={}, read={}, write={})
        hidden = H.resolve_bot(c, "ops")["id"]

    def refused(path, token="ben-test"):
        error = get(api, path, token=token, expected=404)["error"]
        assert error["code"] == "not_found"
        return error

    for query in ("", "?since=not-a-window"):
        unknown = refused(f"bots/no-such-bot/turns{query}")
        assert refused(f"bots/ops/turns{query}") == unknown
        assert refused(f"bots/{hidden}/turns{query}") == unknown
    refused("bots/no-such-bot/turns", token="ana-test")
