"""A batch (backend/batch.py): Needs you, frozen, walked one item at a time, applied on commit with the person's own
identity through the task calls. OK and Send back on a bot's ask, Done or Close on a task it filed for the person. An OK bound to what it lets go is never given on a walk. On a store with no app."""

import pytest

from backend import batch as B
from backend import task_asks
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers import engine as X

ANA = Identity("human:ana", "human")
FINANCE = "bot:finance"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "finance")
        yield conn


def _work(c, title="Run the LinkedIn ads"):
    return H.task_create(c, "human:ana", title, "Q4 campaign.", FINANCE, lint=False)


def _sent(log):
    def send(c, who, text, refs, to):
        log.append((to, text, refs))
        return {"id": H.new_id()}

    return send


def _ask_id(c, task, asked):
    """An ask's batch key past "ask:": the task's visit and the requirement (waiting_on.ask_id)."""
    visit = c.execute("SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (task["id"],)).fetchone()[0]
    return f"{visit}:{asked['requirement_id']}"


def _start(c):
    return B.start(c, ANA.actor, [], reader=ANA.actor)


def test_a_batch_holds_what_bots_ask_and_commit_applies_it_through_the_task_calls(c):
    ads = _work(c)
    ok = H.task_ask(
        c,
        FINANCE,
        ads["id"],
        "human:ana",
        "Spend the Q4 ads budget?",
        kind="ok",
        shows=X.shown(c),
        seen_version=ads["version"],
    )
    other = _work(c, "Pick the launch day")
    launch = X.ok_ask(c, other["id"], FINANCE, "ana", "Launch on Monday?", shows=["https://example.com/launch-plan"])
    # A task handed to her with nothing asked is in her Tasks, not Needs you: the batch leaves it out.
    chore = H.task_create(c, FINANCE, "Sign the lease", "Sign it today.", "human:ana", lint=False)
    batch = _start(c)
    keys = [B._items(c.execute("SELECT * FROM batches WHERE id=?", (batch["id"],)).fetchone())]
    assert batch["total"] == 2 and batch["item"]["key"] == "ask:" + _ask_id(c, ads, ok)
    assert {i["key"] for i in keys[0]} == {"ask:" + _ask_id(c, ads, ok), "ask:" + _ask_id(c, other, launch)}
    B.respond(c, ANA.actor, batch["id"], "decide", "Go ahead.", n=1, decision="ok")
    B.respond(c, ANA.actor, batch["id"], "decide", "Friday instead", n=2, decision="send_back")
    held = H.task_view(c, ads["id"], "human:ana")["to_leave"]
    assert not next(r for r in held if r["requirement_id"] == ok["requirement_id"])["met"]  # nothing applied yet
    log = []
    out = B.commit(c, ANA, batch["id"], _sent(log))
    assert out["errors"] == []
    view = H.task_view(c, ads["id"], "human:ana")
    assert next(r for r in view["to_leave"] if r["requirement_id"] == ok["requirement_id"])["met"]
    asked = H.task_view(c, other["id"], "human:ana")["to_leave"]
    sent_back = next(r for r in asked if r["requirement_id"] == launch["requirement_id"])["answer"]
    assert (sent_back["value"], sent_back["note"]) == ("no", "Friday instead")
    assert H.task(c, chore["id"])["status"] == "open"
    assert [to for to, _, _ in log] == [FINANCE]


def test_send_back_needs_notes_and_an_ok_or_a_close_only_fits_its_kind(c):
    ads = _work(c)
    ok = H.task_ask(
        c,
        FINANCE,
        ads["id"],
        "human:ana",
        "Spend the Q4 ads budget?",
        kind="ok",
        shows=X.shown(c),
        seen_version=ads["version"],
    )
    batch = _start(c)
    with pytest.raises(Problem, match="what to change"):
        B.respond(c, ANA.actor, batch["id"], "decide", "", decision="send_back")
    with pytest.raises(Problem, match="ok or send_back"):
        B.respond(c, ANA.actor, batch["id"], "decide", "", decision="close")
    B.respond(c, ANA.actor, batch["id"], "decide", "Halve it.", decision="send_back")
    B.commit(c, ANA, batch["id"], _sent([]))
    found = next(
        r for r in H.task_view(c, ads["id"], "human:ana")["to_leave"] if r["requirement_id"] == ok["requirement_id"]
    )
    assert (found["met"], found["answer"]["value"], found["answer"]["note"]) == (False, "no", "Halve it.")


def test_a_stage_ok_on_two_tasks_is_two_items_each_answered_on_its_own_task(c):
    """A stage's OK is one requirement on every task in the stage, each task's own ask through its visit: two tasks
    there are two items, and each decision answers its own task."""
    stage_ok = X.requirement(c, "general-todo", "ok", person="human:ana", line="OK the spend")
    ads, launch = _work(c), _work(c, "Run the launch ads")
    batch = _start(c)
    rows = B._items(c.execute("SELECT * FROM batches WHERE id=?", (batch["id"],)).fetchone())
    asks = [r for r in rows if r["key"].startswith("ask:")]
    assert sorted(r["task"] for r in asks) == sorted([ads["id"], launch["id"]]) and len({r["key"] for r in asks}) == 2
    for n, row in enumerate(rows, 1):
        if row["task"] == ads["id"] and row["key"].startswith("ask:"):
            B.respond(c, ANA.actor, batch["id"], "decide", "", n=n, decision="ok")
        elif row["key"].startswith("ask:"):
            B.respond(c, ANA.actor, batch["id"], "decide", "Halve it.", n=n, decision="send_back")
    out = B.commit(c, ANA, batch["id"], _sent([]))
    assert out["errors"] == []

    def mine(task):
        return next(r for r in H.task_view(c, task["id"], "human:ana")["to_leave"] if r["requirement_id"] == stage_ok)

    assert mine(ads)["met"] and mine(ads)["answer"]["value"] == "ok"
    assert (mine(launch)["met"], mine(launch)["answer"]["value"]) == (False, "no")


def test_a_bound_ok_is_never_given_on_a_walk(c):
    asked = task_asks.ask_ok(
        c, FINANCE, "human:ana", "Send this email?", shows=["email:e1"], subject="email_send:e1", content={"to": "x"}
    )
    batch = _start(c)
    assert batch["item"]["preview_only"]
    with pytest.raises(Problem, match="preview"):
        B.respond(c, ANA.actor, batch["id"], "decide", "", decision="ok")
    assert task_asks.standing(c, asked["requirement_id"]) == task_asks.WAITING


def test_an_assistant_walking_the_list_may_send_back_but_never_ok(c):
    ads = _work(c)
    ok = H.task_ask(
        c,
        FINANCE,
        ads["id"],
        "human:ana",
        "Spend the Q4 ads budget?",
        kind="ok",
        shows=X.shown(c),
        seen_version=ads["version"],
    )
    batch = _start(c)
    B.respond(c, ANA.actor, batch["id"], "decide", "", decision="ok")
    out = B.commit(c, Identity("human:ana", "human", via="assistant", confirmed=True), batch["id"], _sent([]))
    assert out["errors"] and "own" in out["errors"][0]
    found = next(
        r for r in H.task_view(c, ads["id"], "human:ana")["to_leave"] if r["requirement_id"] == ok["requirement_id"]
    )
    assert not found["met"] and found["answer"] is None


def test_a_batch_belongs_to_a_person_and_later_keeps_an_item_out_for_a_day(c):
    ads = _work(c)
    H.task_ask(
        c,
        FINANCE,
        ads["id"],
        "human:ana",
        "Spend the Q4 ads budget?",
        kind="ok",
        shows=X.shown(c),
        seen_version=ads["version"],
    )
    batch = _start(c)
    with pytest.raises(Problem, match="not found"):
        B.respond(c, "human:ben", batch["id"], "skip")
    B.respond(c, ANA.actor, batch["id"], "later")
    B.commit(c, ANA, batch["id"], _sent([]))
    assert _start(c)["total"] == 0


def test_a_comment_that_fails_halfway_leaves_nothing_of_itself_and_the_batch_goes_on(c, monkeypatch):
    """A bot the person may not message gets its lines as task comments; one that writes and then fails is rolled back to
    before it, so the batch's commit never carries half a comment."""
    task = _work(c)
    before = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def half(conn, actor, task_id, text):
        H.event(conn, actor, "comment.half", task_id, {})
        raise RuntimeError("the comment failed after writing")

    monkeypatch.setattr(H, "task_comment", half)
    applied, errors = B._comment_instead(c, ANA, FINANCE, [(f"task:{task['id']}", "Run the ads\nGo.")], "test")
    assert applied == [] and "failed after writing" in errors[0]
    assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before


def test_the_cli_and_the_mcp_tool_offer_the_decisions_the_server_takes():
    """`tico needs-you respond --decision` and tico_needs_you_respond send what models.BatchRespond accepts: an MCP
    agent that said approve or decline was refused on every item."""
    import argparse
    from typing import get_args

    from backend import models as M
    from clients import hubcli, hubtools

    (literal,) = [arg for arg in get_args(M.BatchRespond.model_fields["decision"].annotation) if get_args(arg)]
    taken = set(get_args(literal))
    assert taken == set(B.DECISIONS)
    schema = hubtools.BY_NAME["tico_needs_you_respond"]["inputSchema"]["properties"]["decision"]
    assert set(schema["enum"]) == taken

    def sub(parser, *names):
        for name in names:
            action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
            parser = action.choices[name]
        return parser

    respond = sub(hubcli.parser(), "needs-you", "respond")
    (decision,) = [a for a in respond._actions if a.dest == "decision"]
    assert set(decision.choices) == taken


def _asked(api, title="Run the LinkedIn ads"):
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", title, "Q4.", "bot:finance", lint=False)
        H.task_ask(
            c,
            "bot:finance",
            made["id"],
            "human:ana",
            "Spend $1,200?",
            kind="ok",
            shows=X.shown(c),
            seen_version=made["version"],
        )


def _open_batches(api):
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT id FROM batches WHERE person='human:ana' AND state='open'")]


def test_starting_a_batch_reads_the_fleet_outside_the_write_lock_and_a_second_start_resumes_it(api, monkeypatch):
    """The fleet's alerts and the candidates are read before the write transaction, which held every writer 30-38 s
    when they were read inside it (TIDY). A second start resumes the open batch; a retried key answers the same."""
    from backend import views
    from backend.tests.helpers.api import post

    _asked(api)
    reads = []
    for module, name in ((B, "fleet_alerts"), (B, "candidates")):
        real = getattr(module, name)

        def spy(c, *args, _real=real, _name=name, **kw):
            reads.append((_name, bool(getattr(c, "write_transaction", False))))
            return _real(c, *args, **kw)

        monkeypatch.setattr(module, name, spy)

    def whole(*_args, **_kw):
        raise AssertionError("a start reads the alerts alone, not the whole fleet snapshot")

    monkeypatch.setattr(views, "fleet_snapshot", whole)
    first = post(api, "batch", {}, key="start-1")
    assert first["total"] >= 1 and not first["resumed"]
    assert ("fleet_alerts", False) in reads and ("candidates", False) in reads
    assert not any(locked for _, locked in reads)
    reads.clear()
    again = post(api, "batch", {}, key="start-2")
    assert again["resumed"] and again["id"] == first["id"]
    assert not any(name == "fleet_alerts" for name, _ in reads)  # a resume reads no alerts
    assert post(api, "batch", {}, key="start-1")["id"] == first["id"]
    assert _open_batches(api) == [first["id"]]


def test_a_batch_started_while_another_start_was_reading_is_resumed_never_doubled(api, monkeypatch):
    """Two starts at once: the one that reads first and writes second finds the other's batch under the write lock
    and resumes it."""
    from backend.tests.helpers.api import post

    _asked(api)
    real, raced = B.prepare, []

    def prepare(c, actor, reader=None):
        found = real(c, actor, reader)
        if not raced:
            with api.app.state.store.transaction() as w:
                raced.append(B.start(w, actor, [], reader=reader, found=real(w, actor, reader))["id"])
        return found

    monkeypatch.setattr(B, "prepare", prepare)
    started = post(api, "batch", {})
    assert started["resumed"] and started["id"] == raced[0]
    assert _open_batches(api) == raced


def test_a_retried_start_replays_its_answer_without_reading_the_fleet_or_the_candidates(api, monkeypatch):
    """A retry of a start already answered (the same Idempotency-Key) is replayed from its saved answer: it read the
    fleet's alerts (every open task) and the candidates again first, only for `mutate` to throw them away."""
    from backend import views
    from backend.tests.helpers.api import post

    _asked(api)
    first = post(api, "batch", {}, key="start-once")
    assert first["total"] >= 1 and not first["resumed"]

    def refused(*_args, **_kw):
        raise AssertionError("a replay reads the fleet or the candidates")

    monkeypatch.setattr(views, "fleet_snapshot", refused)
    monkeypatch.setattr(B, "fleet_alerts", refused)
    monkeypatch.setattr(B, "prepare", refused)
    assert post(api, "batch", {}, key="start-once") == first
    assert _open_batches(api) == [first["id"]]


def test_a_commit_reads_the_next_lineup_after_its_write_and_a_retry_reads_it_afresh(api, monkeypatch):
    """The commit's next line-up is a read of all of Needs you: read after the durable write commits, never under its
    lock, and not saved in the receipt, so a retried key answers the commit's own result with the line-up as it is
    now."""
    from backend.tests.helpers.api import post

    _asked(api)
    bid = post(api, "batch", {})["id"]
    post(api, f"batch/{bid}/respond", {"kind": "decide", "decision": "ok", "text": ""})
    real, reads = B.candidates, []

    def spy(c, *args, **kw):
        reads.append(bool(getattr(c, "write_transaction", False)))
        return real(c, *args, **kw)

    monkeypatch.setattr(B, "candidates", spy)
    done = post(api, f"batch/{bid}/commit", {}, key="commit-1")
    assert done["committed"] and reads == [False], reads
    assert done["lineup"] == [] and done["up_next"] is None
    with api.app.state.store.read() as c:
        (saved,) = c.execute("SELECT response FROM idempotency WHERE key='commit-1'").fetchone()
    assert "lineup" not in saved
    _asked(api, "Plan the spring ads")  # something new waits on her since
    again = post(api, f"batch/{bid}/commit", {}, key="commit-1")
    assert reads == [False, False], reads
    assert {k: v for k, v in again.items() if k not in ("lineup", "up_next")} == {
        k: v for k, v in done.items() if k not in ("lineup", "up_next")
    }
    assert [g["who"] for g in again["lineup"]] == ["bot:finance"] and again["up_next"]["who"] == "bot:finance"
