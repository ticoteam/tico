"""The task calls everything outside the engine uses (backend/task_calls.py, re-exported by hubdb), and what a task's
life looks like through them: made by `H.task_create`, worked with `H.task_done`, `task_move`, `task_close`,
`task_reassign`, `task_ask`, `task_answer`, `task_snooze`, edited with `H.task_update`, deleted and restored.

A bot's question to a person is a comment that @mentions them (backend/person_asks.py); what a task waits on is an OK. A
bot's OK shows what it approves (`shows`), a person's need not."""

import json

import pytest

from backend import task_delete
from backend import task_engine as E
from backend import task_reads
from backend.store import H
from backend.tests.helpers import engine as X

ANA, BEN = "human:ana", "human:ben"
BUILDER, HELPER, MANAGER = "bot:builder", "bot:helper", "bot:manager"
BODY = "What to do and how to tell it is done."


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "helper", "manager"):
            X.bot(conn, slug)
        conn.execute("UPDATE pipelines SET manager_id=? WHERE id='general'", (MANAGER,))
        yield conn


def _refused(rule):
    return pytest.raises(H.Refused, match=rule)


def _new(c, by=ANA, owner=BUILDER, title="Write the launch note", **more):
    return H.task_create(c, by, title, BODY, owner, lint=False, **more)


def _version(c, task_id):
    return H.task(c, task_id)["version"]


def _events(c, task_id=None):
    """(action, target) of the audit rows, oldest first, for one task or all."""
    rows = c.execute("SELECT action, target FROM events ORDER BY rowid").fetchall()
    return [tuple(r) for r in rows if task_id is None or r[1] == task_id]


def _visits(c, task_id):
    return c.execute("SELECT COUNT(*), SUM(left_at IS NULL) FROM visits WHERE task_id=?", (task_id,)).fetchone()


def _ok(c, task_id, person=ANA, line="OK the launch note?", by=BUILDER, shows=None):
    """A bot's OK of a person on the task, showing what it approves (a page, unless `shows` names one): the task waits on
    it."""
    shows = shows or X.shown(c)
    return H.task_ask(c, by, task_id, person, line, kind="ok", shows=shows, seen_version=_version(c, task_id))


# ----------------------------------------------------------------------------- create
def test_a_new_task_is_open_in_the_first_stage_of_general_with_one_visit_and_its_owner_bot_woken_once(c):
    row = _new(c, wake_refs={"automation_run": "run-1"})
    assert (row["status"], row["pipeline_id"], row["stage_id"]) == ("open", "general", "general-todo")
    assert (row["owner_id"], row["assignee_id"], row["requester_id"]) == (BUILDER, BUILDER, ANA)
    assert tuple(_visits(c, row["id"])) == (1, 1)
    wakes = X.wakes(c, row["id"])
    assert [w[1] for w in wakes] == [BUILDER]
    refs = json.loads(c.execute("SELECT refs FROM messages WHERE wake_key=?", (wakes[0][0],)).fetchone()[0])
    assert (refs["wake"], refs["task"], refs["news"], refs["automation_run"]) == (
        "task_turn",
        row["id"],
        "assignment",
        "run-1",
    )
    assert refs["version"] == row["version"]


def test_a_task_for_a_person_wakes_nobody_and_is_their_turn_in_tasks_not_needs_you(c):
    from backend import waiting_on as W

    row = _new(c, by=BUILDER, owner=ANA, title="Pick the launch date")
    assert X.wakes(c, row["id"]) == []
    assert [(w.state, w.who) for w in W.waiting_on(c, row["id"])] == [("person", ANA)]
    assert not [item for item in W.needs(c, ANA) if item["task_id"] == row["id"]]  # nothing is asked of her


def test_a_sub_task_is_linked_both_ways_and_its_parent_waits_on_nothing_it_did_not_ask_for(c):
    parent = _new(c)
    child = _new(c, by=BUILDER, owner=HELPER, title="Gather the numbers", parent_id=parent["id"])
    link = c.execute("SELECT from_task_id, kind FROM links WHERE to_task_id=?", (child["id"],)).fetchone()
    assert tuple(link) == (parent["id"], "sub_task")
    assert H.TR.parent_of(c, child["id"]) == parent["id"]
    view = H.task_view(c, parent["id"], ANA)
    assert [f["id"] for f in view["filed"]] == [child["id"]]
    assert H.task_view(c, child["id"], ANA)["filed_by"] == parent["id"]


def test_a_refused_create_leaves_no_row_no_thread_and_no_wake(c):
    before = [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tasks", "conversations", "messages")]
    with _refused("task_no_such_stage"):
        _new(c, pipeline="no-such-pipeline")
    chain = _new(c)
    for depth in range(E.MAX_DEPTH):
        chain = _new(c, by=BUILDER, owner=BUILDER, title=f"Level {depth}", parent_id=chain["id"])
    counted = [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tasks", "conversations", "messages")]
    with _refused("task_too_deep"):
        _new(c, by=BUILDER, owner=BUILDER, title="One too deep", parent_id=chain["id"])
    after = [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tasks", "conversations", "messages")]
    assert after == counted and counted[0] == before[0] + 1 + E.MAX_DEPTH


# ----------------------------------------------------------------------------- done, and going on anyway
def test_done_from_the_owner_finishes_the_task_and_what_a_move_causes_happens_once(c):
    row = _new(c, by=HELPER)
    X.settled(c)
    out = H.task_done(c, BUILDER, row["id"], "Wrote it and posted the link.", _version(c, row["id"]))
    assert (out["status"], out["stage_id"]) == ("done", "general-done")
    assert tuple(_visits(c, row["id"])) == (2, 1)
    assert ("task.update", row["id"]) in _events(c, row["id"])
    told = c.execute(
        "SELECT recipient_id, body FROM messages WHERE wake_key LIKE ? AND wake_key LIKE '%:result'",
        (row["id"] + ":%",),
    ).fetchall()
    assert [(t[0], t[1].splitlines()[0]) for t in told] == [(HELPER, "Finished: Write the launch note")]
    # The bot that asked for it reads it on its next run: nothing wakes a bot about a Done task (never-stuck rule 7).
    queued = "SELECT 1 FROM jobs j JOIN messages m ON m.id = j.message_id WHERE m.wake_key LIKE '%:result'"
    assert c.execute(queued).fetchall() == []
    assert H.task_done(c, BUILDER, row["id"], "Again.", _version(c, row["id"]))["status"] == "done"  # already done
    assert len(c.execute("SELECT 1 FROM messages WHERE wake_key LIKE '%:result'").fetchall()) == 1


def test_done_never_pushes_past_and_a_move_with_a_reason_does(c):
    row = _new(c)
    asked = _ok(c, row["id"])
    with _refused("identity"):
        H.task_done(c, HELPER, row["id"], "Looks finished to me.", _version(c, row["id"]))  # not on the task
    H.task_done(c, BUILDER, row["id"], "Drafted both.", _version(c, row["id"]))
    still = H.task(c, row["id"])
    assert (still["status"], still["stage_id"]) == ("open", "general-todo")  # waits on Ana's OK
    with _refused("task_not_met") as refusal:
        H.task_move(c, BUILDER, row["id"], H.TASK_NEXT, None, _version(c, row["id"]))
    assert refusal.value.extra["missing"] and refusal.value.extra["version"] == _version(c, row["id"])
    assert any("tico task move" in command for command in refusal.value.extra["next"])
    moved = H.task_move(c, BUILDER, row["id"], H.TASK_NEXT, "Ana is away; Friday is safe.", _version(c, row["id"]))
    assert moved["status"] == "done"
    assert asked["requirement_id"]


def test_a_person_says_a_bots_task_is_done_and_tico_finishing_one_needs_no_push(c):
    one = _new(c)
    assert H.task_done(c, BEN, one["id"], "Saw it live.", mover=True)["status"] == "done"
    two = _new(c, title="File the receipts")
    assert H.task_done(c, H.TICO_ACTOR, two["id"], "The bot was archived.")["status"] == "done"


# ----------------------------------------------------------------------------- ask and answer
def test_a_bot_asks_a_person_for_an_ok_who_answers_and_the_bot_is_woken_with_the_answer(c):
    row = _new(c)
    X.settled(c)
    rid = _ok(c, row["id"], line="OK shipping it on Friday?")["requirement_id"]
    view = H.task_view(c, row["id"], ANA)
    ask = next(r for r in view["to_leave"] if r["requirement_id"] == rid)
    assert (ask["kind"], ask["met"], ask["who"], ask["asked_by"]) == ("ok", False, ANA, BUILDER)
    assert {"ok", "no", "give"} <= set(ask["may"])
    assert (view["turn"]["state"], view["turn"]["who"]) == ("person", ANA)
    assert "ok" not in next(r for r in H.task_view(c, row["id"], BEN)["to_leave"] if r["requirement_id"] == rid)["may"]
    with _refused("task_requirement"):
        H.task_answer(c, BEN, row["id"], rid, "ok")
    H.task_answer(c, ANA, row["id"], rid, "ok")
    after = next(r for r in H.task_view(c, row["id"], ANA)["to_leave"] if r["requirement_id"] == rid)
    assert (after["met"], after["answer"]["value"], after["answer"]["by"]) == (True, "ok", ANA)
    assert [w[1] for w in X.wakes(c, row["id"]) if ":answer:" in w[0]] == [BUILDER]


def test_a_bots_open_ask_counts_as_waiting_on_a_person_until_it_is_answered(c):
    """An OK it asked counts until the person answers it."""
    row = _new(c)
    before = H.status_counts(c, BUILDER)
    asked = _ok(c, row["id"])
    assert H.status_counts(c, BUILDER) == (before[0], before[1] + 1)
    H.task_answer(c, ANA, row["id"], asked["requirement_id"], "ok")
    assert H.status_counts(c, BUILDER) == before


def test_a_bots_ask_allows_references_and_refuses_internal_storage_links(c):
    row = _new(c)
    with _refused("lint") as refusal:
        _ok(c, row["id"], line="Approve the draft at s3://acme-bucket/draft?")
    assert "s3://" in str(refusal.value) and "acme-bucket" not in str(refusal.value)
    assert [r["kind"] for r in H.task_view(c, row["id"], ANA)["to_leave"]] == ["owner_done"]

    asked = _ok(c, row["id"], line="Approve reports/2026-10-14-trial.md at commit db14c907?")
    assert H.task_view(c, row["id"], ANA)["turn"]["requirement_id"] == asked["requirement_id"]


# ----------------------------------------------------------------------------- close and reopen
def test_a_bot_cannot_close_what_a_person_asked_for_unless_it_owns_it_and_a_person_closes_it_with_its_sub_tasks(c):
    row = _new(c)
    child = _new(c, by=BUILDER, owner=HELPER, title="Gather the numbers", parent_id=row["id"])
    # The pipeline's manager works the task but does not own it (C8: only its owner bot closes it).
    with _refused("task_needs_person") as refusal:
        H.task_close(c, MANAGER, row["id"], "Not possible this week.", _version(c, row["id"]))
    expected = f'tico task comment {row["id"]} "@<person> <question>"'
    assert any(command.startswith(expected) for command in refusal.value.extra["next"])
    closed = H.task_close(c, ANA, row["id"])
    assert (closed["status"], closed["closed_by_id"]) == ("closed", ANA)
    assert H.task(c, child["id"])["status"] == "closed"
    assert ("task.close", row["id"]) in _events(c, row["id"])


def _told(c, child_id, parent_id):
    """What the bot that filed `child_id` heard of how it ended: its result, or the engine's wake on the parent."""
    rows = c.execute(
        "SELECT recipient_id, wake_key FROM messages WHERE wake_key LIKE ? OR wake_key LIKE ?",
        (f"{child_id}:%:result", f"{parent_id}:%:filed:{child_id}"),
    ).fetchall()
    return [(r[0], "filed" if ":filed:" in r[1] else "result") for r in rows]


@pytest.mark.parametrize(
    "how,heard",
    [
        ("parent_closed", "result"),
        # A bot's snooze on the parent was a wait for what it filed: it ends, and the engine wakes the bot there.
        ("bot_snoozed", "filed"),
        # A person's snooze is theirs to end: the bot hears the result as news.
        ("person_snoozed", "result"),
        ("parent_told", "filed"),
    ],
)
def test_a_bot_that_filed_a_sub_task_hears_once_how_it_ended(c, how, heard):
    parent = _new(c)
    child = _new(c, by=BUILDER, owner=HELPER, title="Gather the numbers", parent_id=parent["id"])
    if how == "parent_closed":
        H.task_close(c, ANA, parent["id"], "The launch is off.")  # its sub-task closes with it
    else:
        if how.endswith("_snoozed"):
            by = BUILDER if how == "bot_snoozed" else ANA
            H.task_snooze(c, by, parent["id"], "Waiting on the numbers.", None, _version(c, parent["id"]))
        H.task_done(c, HELPER, child["id"], "Here they are.", _version(c, child["id"]))
    assert H.task(c, child["id"])["status"] in ("done", "closed")
    # Once: the result, or the engine's wake on the parent when it gave one.
    assert _told(c, child["id"], parent["id"]) == [(BUILDER, heard)]
    assert bool(E.task(c, parent["id"]).get("snooze")) == (how == "person_snoozed")


def test_an_explicit_reopen_still_needs_a_reason(c):
    row = _new(c)
    H.task_close(c, ANA, row["id"], "Not now.")
    with _refused("task_why"):
        H.task_move(c, ANA, row["id"], H.TASK_REOPEN)
    back = H.task_move(c, ANA, row["id"], H.TASK_REOPEN, "The date moved up.")
    assert (back["status"], back["stage_id"], back["closed_at"]) == ("open", "general-todo", None)
    assert [w[1] for w in X.wakes(c, row["id"])][-1] == BUILDER


def test_moving_a_closed_task_to_a_named_work_stage_reopens_it(c):
    row = _new(c)
    H.task_close(c, ANA, row["id"], "Not now.")
    moved = H.task_move(c, ANA, row["id"], "general-todo")
    assert (moved["status"], moved["stage_id"], moved["closed_at"]) == ("open", "general-todo", None)


def test_a_bot_closes_what_a_bot_asked_for_with_a_reason(c):
    row = _new(c, by=HELPER)
    with _refused("task_why"):
        H.task_close(c, HELPER, row["id"], "", _version(c, row["id"]))
    assert H.task_close(c, HELPER, row["id"], "No longer needed.", _version(c, row["id"]))["status"] == "closed"


# ----------------------------------------------------------------------------- reassign
def test_reassign_gives_the_task_to_its_new_owner_and_tells_the_automations_once(c):
    row = _new(c)
    X.settled(c)
    version = _version(c, row["id"])
    out = H.task_reassign(c, ANA, row["id"], HELPER, "Helper has the numbers.")
    assert (out["owner_id"], out["assignee_id"], out["version"]) == (HELPER, HELPER, version + 1)
    assert [w[1] for w in X.wakes(c, row["id"])][-1] == HELPER
    assert H.task_reassign(c, ANA, row["id"], HELPER)["version"] == version + 1  # the same owner: no change
    with _refused("task_requirement|identity|reach"):
        H.task_reassign(c, ANA, row["id"], "bot:nobody")


def test_reassign_keeps_the_tasks_place_in_its_stage(c):
    """Seen on TIDY (D-20021): a person put a task at the top of On Deck (rank 1.0, the next at 556 and 564). Giving it
    to someone else set its rank to the end of the new owner's queue (200225.0), so it dropped to the bottom of the
    stage. A reassignment keeps the task in its stage, so it keeps its rank and its place there."""
    top, second, third = (
        _new(c, title="Top of the stage"),
        _new(c, title="Second"),
        _new(c, owner=HELPER, title="Third"),
    )
    for task_id, rank in ((top["id"], 1.0), (second["id"], 556.0), (third["id"], 564.0)):
        c.execute("UPDATE tasks SET rank=? WHERE id=?", (rank, task_id))
    for n in range(3):  # the new owner's queue already ends far below the stage's top
        c.execute("UPDATE tasks SET rank=? WHERE id=?", (200224.0 - n, _new(c, owner=HELPER, title=f"Later {n}")["id"]))
    X.settled(c)

    def stage_order():
        return [t["id"] for t in H.tasks(c, status="open") if t["stage_id"] == top["stage_id"]]

    assert stage_order()[:3] == [top["id"], second["id"], third["id"]]
    out = H.task_reassign(c, ANA, top["id"], HELPER, "Helper has the numbers.", _version(c, top["id"]))
    assert (out["owner_id"], out["stage_id"], out["rank"]) == (HELPER, top["stage_id"], 1.0)
    assert stage_order()[:3] == [top["id"], second["id"], third["id"]]
    assert [t["id"] for t in H.tasks(c, owner=HELPER, status="open")][0] == top["id"]  # first in its new owner's queue

    # A task with no rank yet still takes the end of the new owner's queue.
    unranked = _new(c, title="Never ranked")
    c.execute("UPDATE tasks SET rank=NULL WHERE id=?", (unranked["id"],))
    out = H.task_reassign(c, ANA, unranked["id"], HELPER, "Helper has the numbers.", _version(c, unranked["id"]))
    assert out["rank"] == 200225.0


def _pr(c, task_id, number, repo="acme/app"):
    c.execute(
        "INSERT INTO task_links(id,task_id,kind,url,repo,number,created_at) VALUES(?,?,'pr',?,?,?,?)",
        (H.new_id(), task_id, f"https://github.com/{repo}/pull/{number}", repo, number, H.now()),
    )


def test_a_finding_on_a_pipeline_tasks_own_pull_request_is_never_handed_to_a_person(c):
    """Seen live on PR #3390: Reviewer 2 filed a real bug on its task's own PR to the Engineering Manager, which gave
    it to a person. A finding on the PR is the review verdict, the Builder's to fix: a bot can't give a person a General
    task that links or names it, by reassigning or by filing one."""
    X.pipeline(c, "engineering", "Engineering", stages=[{"name": "Review 2", "owner": HELPER}])
    work = X.new_task(c, ANA, "Order export totals", pipeline_id="engineering", assignee=BUILDER)
    _pr(c, work["id"], 12)
    finding = _new(c, by=HELPER, owner=MANAGER, title="Bug in the totals")
    _pr(c, finding["id"], 12, repo="Acme/App")
    with _refused("review_route") as refused:
        H.task_reassign(c, MANAGER, finding["id"], ANA, "Only a person should see this.", _version(c, finding["id"]))
    assert "acme/app#12" in str(refused.value) and "Order export totals" in str(refused.value)
    assert H.task(c, finding["id"])["owner_id"] == MANAGER
    named = H.task_create(
        c, MANAGER, "Look at this", "See https://github.com/acme/app/pull/12 line 4.", ANA, lint=False
    )
    with _refused("review_route"):
        H.review_finding_route(c, MANAGER, named["id"], ANA)  # app.task_create's check, once its links are written
    # Bot to bot, a person's own hand-over, another PR, and a PR whose pipeline task ended all pass.
    assert (
        H.task_reassign(c, MANAGER, finding["id"], BUILDER, "Yours.", _version(c, finding["id"]))["owner_id"] == BUILDER
    )
    assert H.task_reassign(c, ANA, finding["id"], BEN, "Yours.", _version(c, finding["id"]))["owner_id"] == BEN
    other = _new(c, by=HELPER, owner=MANAGER, title="Pick a release date")
    _pr(c, other["id"], 13)
    assert (
        H.task_reassign(c, MANAGER, other["id"], ANA, "A date is Ana's.", _version(c, other["id"]))["owner_id"] == ANA
    )
    H.task_close(c, ANA, work["id"], "Dropped", _version(c, work["id"]))
    H.review_finding_route(c, MANAGER, named["id"], ANA)


def test_a_review_route_refusal_never_names_a_private_task_the_bot_cannot_read(c):
    """Found in review of the hubdb split (PR 5599): the refusal named the pipeline task that owns the pull request by
    its title and stage. When that task is private and the bot giving the finding to a person cannot read it, the bot is
    still refused, but the refusal names neither the task's title nor its stage. A bot that can read it still hears
    both."""
    X.pipeline(c, "engineering", "Engineering", stages=[{"name": "Review 2", "owner": HELPER}])
    work = X.new_task(c, ANA, "Salary bands rework", pipeline_id="engineering", assignee=BUILDER)
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps([ANA, HELPER]), work["id"]))
    _pr(c, work["id"], 12)
    assert not H.task_private_readable(c, MANAGER, H.task(c, work["id"]))
    finding = _new(c, by=ANA, owner=MANAGER, title="Bug in the totals")
    _pr(c, finding["id"], 12)
    with _refused("review_route") as refused:
        H.task_reassign(c, MANAGER, finding["id"], ANA, "Only a person should see this.", _version(c, finding["id"]))
    said = str(refused.value)
    assert "acme/app#12" in said
    assert "Salary bands" not in said and "Review 2" not in said
    assert H.task(c, finding["id"])["owner_id"] == MANAGER
    assert H.task_private_readable(c, HELPER, H.task(c, work["id"]))  # one of its readers
    with _refused("review_route") as refused:
        H.review_finding_route(c, HELPER, finding["id"], ANA)
    assert "Salary bands rework" in str(refused.value) and "Review 2" in str(refused.value)
    # What is kept on record (and copied into an Agent Ops review task) names neither, for any caller.
    kept = [r[0] for r in c.execute("SELECT detail FROM refusals WHERE rule='review_route'")]
    assert len(kept) == 2 and all("acme/app#12" in d and "Salary bands" not in d for d in kept)


# ----------------------------------------------------------------------------- field edits
def test_an_edit_changes_fields_raises_the_version_once_and_never_the_status(c):
    row = _new(c)
    version = _version(c, row["id"])
    out = H.task_update(c, ANA, row["id"], title="Write the launch note today", due="2026-12-01", seen_version=version)
    assert (out["title"], out["due_at"], out["version"], out["status"]) == (
        "Write the launch note today",
        "2026-12-01",
        version + 1,
        "open",
    )
    with _refused("task_changed"):
        H.task_update(c, ANA, row["id"], title="Stale", seen_version=version)
    assert H.task_update(c, ANA, row["id"], title="Write the launch note today")["version"] == version + 1  # no change
    with pytest.raises(ValueError, match="open, done or closed"):
        H.task_update(c, ANA, row["id"], status="doing")


def test_metadata_edits_merge_with_stale_version_and_links_normalize_bare_domains(c):
    row = _new(c)
    v0 = _version(c, row["id"])
    # Bump version with one metadata edit, then apply scalar metadata + label deltas with stale seen_version.
    H.task_update(c, BUILDER, row["id"], note="First note", seen_version=v0)
    merged = H.task_update(c, BUILDER, row["id"], due="2026-12-15", rank=2.0, labels_add=["triage"], seen_version=v0)
    assert (
        merged["note"] == "First note"
        and merged["due_at"] == "2026-12-15"
        and merged["rank"] == 2.0
        and "triage" in H.task_labels(merged)
    )
    # Concurrent label deltas merge atomically without losing either tag; full-list `labels` still enforces seen_version.
    merged2 = H.task_update(c, BUILDER, row["id"], labels_add=["urgent"], seen_version=v0)
    assert set(H.task_labels(merged2)) == {"triage", "urgent"}
    trimmed = H.task_update(c, BUILDER, row["id"], labels_remove=["triage"], seen_version=v0)
    assert H.task_labels(trimmed) == ["urgent"]
    # S1: labels_add past the 20-label cap refuses loudly instead of silently dropping the new tag.
    H.task_update(c, BUILDER, row["id"], labels=[f"tag-{i}" for i in range(20)])
    with _refused("kind"):
        H.task_update(c, BUILDER, row["id"], labels_add=["tag-21"])
    swapped = H.task_update(c, BUILDER, row["id"], labels_remove=["tag-0"], labels_add=["tag-21"])
    assert "tag-21" in H.task_labels(swapped) and "tag-0" not in H.task_labels(swapped)
    with pytest.raises(ValueError, match="not both"):
        H.task_update(c, BUILDER, row["id"], labels=["x"], labels_add=["y"])
    # Structural, note, full-list labels, and stateful edits still enforce seen_version.
    for stale_kwargs in (
        {"title": "Stale title"},
        {"note": "Stale note"},
        {"labels": ["wipe"]},
        {"status": "done", "note": "Done"},
    ):
        with _refused("task_changed"):
            H.task_update(c, BUILDER, row["id"], seen_version=v0, **stale_kwargs)
    # Bare domain links auto-prepend https:// and keep PR kind inference; unsafe schemes and bare filenames stay refused.
    pr = H.task_link(c, BUILDER, row["id"], "github.com/acme/app/pull/42")
    assert pr["url"] == "https://github.com/acme/app/pull/42" and pr["kind"] == "pr"
    plain = H.task_link(c, BUILDER, row["id"], "app.acme.example/clients/123")
    assert plain["url"] == "https://app.acme.example/clients/123" and plain["kind"] == "url"
    sub = H.task_link(c, BUILDER, row["id"], "app.acme.example")
    assert sub["url"] == "https://app.acme.example" and sub["kind"] == "url"
    for bad in ("javascript:alert(1)", "ftp://example.com/a", "not a url", "localhost", "README.md", "app.py"):
        with _refused("kind"):
            H.task_link(c, BUILDER, row["id"], bad)
    # Links and notes succeed on ended (Done) tasks.
    done = H.task_done(c, BUILDER, row["id"], "Shipped", _version(c, row["id"]))
    assert done["status"] == "done"
    post_link = H.task_link(c, BUILDER, row["id"], "app.acme.example/homekeepers/99")
    assert post_link["url"] == "https://app.acme.example/homekeepers/99"
    noted = H.task_update(c, HELPER, row["id"], note="Post-ship verification note")
    assert noted["note"] == "Post-ship verification note"


def test_the_old_way_of_saying_done_closed_reopen_and_a_new_owner_goes_through_the_engine(c):
    row = _new(c, by=HELPER)
    assert H.task_update(c, ANA, row["id"], owner=HELPER, note="Helper has it.")["owner_id"] == HELPER
    done = H.task_update(c, HELPER, row["id"], status="done", note="Sent.", seen_version=_version(c, row["id"]))
    assert (done["status"], done["stage_id"]) == ("done", "general-done")
    again = H.task_update(c, ANA, row["id"], status="open", note="One more pass.")
    assert (again["status"], again["stage_id"]) == ("open", "general-todo")
    assert H.task_update(c, ANA, row["id"], status="closed", note="Dropped.")["status"] == "closed"
    assert tuple(_visits(c, row["id"])) == (4, 1)


# ----------------------------------------------------------------------------- snooze, attempt
def test_a_snoozed_task_wakes_nobody_until_it_is_unsnoozed(c):
    row = _new(c)
    with _refused("task_why"):
        H.task_snooze(c, BUILDER, row["id"], None, "2026-12-01T00:00:00Z", _version(c, row["id"]))
    out = H.task_snooze(
        c, BUILDER, row["id"], "The vendor replies by Dec 1.", "2026-12-01T00:00:00Z", _version(c, row["id"])
    )
    assert out["snooze"]["until_at"] == "2026-12-01T00:00:00Z"
    view = H.task_view(c, row["id"], ANA)
    assert (view["turn"]["state"], view["snooze"]["why"]) == ("snoozed", "The vendor replies by Dec 1.")
    assert H.task_unsnooze(c, ANA, row["id"])["snooze"] is None


def test_attempt_undoes_a_refused_call_alone(c):
    row = _new(c)
    H.task_update(c, ANA, row["id"], title="Kept")
    assert H.attempt(c, H.task_close, MANAGER, row["id"], "Not mine to close.", _version(c, row["id"])) is None
    assert (H.task(c, row["id"])["title"], H.task(c, row["id"])["status"]) == ("Kept", "open")
    assert H.attempt(c, H.task_done, BUILDER, row["id"], "Done.", _version(c, row["id"]))["status"] == "done"


# ----------------------------------------------------------------------------- who may
def test_a_bot_that_is_not_on_the_task_cannot_work_it_and_the_pipelines_manager_can(c):
    row = _new(c)
    with _refused("identity"):
        H.task_snooze(c, HELPER, row["id"], "Parking it.", None, _version(c, row["id"]))
    assert H.task_snooze(c, MANAGER, row["id"], "Parking it.", None, _version(c, row["id"]))["snooze"]


def test_a_private_task_is_not_found_by_someone_who_may_not_read_it(c):
    row = _new(c, private=True)
    with _refused("not-found"):
        H.task_done(c, BEN, row["id"], "Done.")
    with _refused("not-found"):
        H.task_answer(c, BEN, row["id"], "any", "ok")


# ----------------------------------------------------------------------------- the trash
@pytest.mark.parametrize("ended", [None, "done", "closed"])
def test_a_deleted_task_keeps_no_stage_and_a_restored_one_comes_back_as_it_stood(c, ended):
    row = _new(c)
    _ok(c, row["id"])
    if ended == "done":
        H.task_move(c, ANA, row["id"], H.TASK_DONE, "Good enough.")
    elif ended == "closed":
        H.task_close(c, ANA, row["id"], "Not now.")
    X.settled(c)
    woken = len(X.wakes(c, row["id"], BUILDER))
    report = task_delete.delete_tasks(c, [row["id"]], apply=True, keep_work=True)
    assert report["applied"]
    for table in ("visits", "snoozes"):
        assert c.execute(f"SELECT COUNT(*) FROM {table} WHERE task_id=?", (row["id"],)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM requirements WHERE visit_id IS NOT NULL").fetchone()[0] == 0
    assert task_delete.restore_tasks(c, [row["id"]], ANA)["restored"] == [row["id"]]
    back = E.task(c, row["id"])
    assert (back["status"], back["pipeline_id"], back["owner_id"]) == (ended or "open", "general", BUILDER)
    assert back["stage"]["kind"] == {None: "work", "done": "done", "closed": "closed"}[ended]
    assert tuple(_visits(c, row["id"])) == (1, 1)
    assert [r["kind"] for r in H.task_view(c, row["id"], ANA)["to_leave"]] == (["owner_done"] if not ended else [])
    # An open task is its owner's turn again: one new wake. One that ended wakes nobody.
    assert len(X.wakes(c, row["id"], BUILDER)) == woken + (1 if ended is None else 0)


def test_a_restored_task_goes_back_only_where_its_pipeline_lets_it_in_now(c):
    """An open task comes back by the engine's own rules: into the stage it was in while that stage is still in its
    pipeline, has room and an owner who can read it, else into the first stage, as a new task would. If no stage may
    take it the restore is refused, says why, and the task stays in the trash."""
    X.bot(c, "reviewer")
    X.bot(c, "editor")
    stages = (
        {"name": "Draft", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
        {"name": "Review", "owner": "bot:reviewer", "requirements": [{"kind": "owner_done"}]},
    )
    X.pipeline(c, "notes", "Notes", stages, manager=MANAGER)

    def in_review(**more):
        row = _new(c, pipeline="notes", **more)
        if more.get("private"):
            H.set_task_readers(c, ANA, row["id"], add=["bot:reviewer"])
        H.task_done(c, BUILDER, row["id"], "Drafted.", _version(c, row["id"]))
        if more.get("private"):
            H.set_task_readers(c, ANA, row["id"], add=[BUILDER])  # no longer its owner: a reader, to take it back
        X.settled(c)
        return row["id"]

    def trash(tid):
        assert task_delete.delete_tasks(c, [tid], apply=True, keep_work=True)["applied"]

    def placed(tid):
        back = E.task(c, tid)
        return back["stage"]["name"], back["owner_id"]

    kept = in_review()
    trash(kept)
    assert task_delete.restore_tasks(c, [kept], ANA)["restored"] == [kept]
    assert placed(kept) == ("Review", "bot:reviewer")  # its stage: as it stood
    secret = in_review(private=True, title="Salary numbers")
    trash(secret)
    # Review's new owner is a person who cannot read it (a bot the pipeline names would read it while it holds the
    # stage: test_private_stage_reads).
    c.execute("UPDATE stages SET owner=? WHERE id='notes-review'", (BEN,))
    assert task_delete.restore_tasks(c, [secret], ANA)["restored"] == [secret]
    assert placed(secret) == ("Draft", BUILDER)
    assert not H.task_private_readable(c, BEN, H.task(c, secret))
    assert X.wakes(c, secret, BEN) == []
    trash(secret)
    c.execute("UPDATE stages SET owner=? WHERE id='notes-draft'", (BEN,))  # and Draft's too
    refused = task_delete.restore_tasks(c, [secret], ANA)
    assert refused["restored"] == [] and "Who can see" not in refused["not_shared"][secret]["fix"]
    assert "Ben" in refused["not_shared"][secret]["cause"]
    assert c.execute("SELECT 1 FROM tasks WHERE id=?", (secret,)).fetchone() is None
    assert c.execute("SELECT 1 FROM task_trash WHERE task_id=?", (secret,)).fetchone()


# ----------------------------------------------------------------------------- privacy
def test_a_private_sub_tasks_title_is_not_shown_to_someone_who_reads_only_its_parent(c):
    parent = _new(c, by=BEN, owner=BUILDER, title="Plan the offsite")
    child = _new(c, by=BUILDER, owner=HELPER, title="Salary numbers for the offsite", parent_id=parent["id"])
    c.execute("UPDATE tasks SET private=1 WHERE id=?", (child["id"],))
    c.execute("UPDATE requirements SET kind='linked_done' WHERE stage_id='general-todo'")
    text = json.dumps(H.task_view(c, parent["id"], BEN))
    assert "Salary" not in text and "A sub-task" in text
    assert "Salary" in json.dumps(H.task_view(c, parent["id"]))  # the engine's own read hides nothing


def test_a_private_task_it_depends_on_is_not_named_to_someone_who_reads_only_the_dependent(c):
    """Nov 23 gate review: the task head shows what a blocked task waits on on every tab. A private task it depends on
    that it did not file is no more named to a reader who may not open it than a filed one: not its title, nor its id."""
    from backend import task_depends as D
    from backend import task_relations as TR

    blocked = _new(c, by=BEN, owner=BUILDER, title="Plan the offsite")
    blocker = _new(c, by=ANA, owner=HELPER, title="Salary numbers", private=True)
    assert not H.task_private_readable(c, BEN, H.task(c, blocker["id"]))
    assert TR.relate(c, ANA, blocked["id"], blocker["id"], "depends_on")
    ben = H.task_view(c, blocked["id"], BEN)
    assert (ben["turn"]["state"], ben["turn"]["who"], ben["turn"]["line"]) == ("tasks", None, D.UNNAMED)
    assert "Salary" not in json.dumps(ben) and blocker["id"] not in json.dumps(ben)
    assert D.is_wait(ben["turn"]["requirement_id"])
    # a list row (a board card, Needs you) says it the same way
    (row,) = task_reads.brief(c, [H.task(c, blocked["id"])], "private = 0", BEN)
    assert row["turn"]["line"] == D.UNNAMED and blocker["id"] not in json.dumps(row, default=str)
    assert "Salary" in H.task_view(c, blocked["id"], ANA)["turn"]["line"]  # Ana reads it: it is named to her


def test_the_wake_that_says_a_tasks_sub_tasks_ended_names_only_those_everyone_who_reads_it_may_read(c):
    """Codex review 2: the wake on the parent, kept in its thread, says each filed task ended. One the woken bot may not
    open, or a private one whose readers are not the parent's (Ben reads the parent and its thread, not it), is "A
    sub-task": that it ended, never its title."""
    from backend import task_privacy

    parent = _new(c, by=BEN, owner=BUILDER, title="Plan the offsite")
    hidden = _new(c, by=ANA, owner=HELPER, title="Salary numbers", parent_id=parent["id"], private=True)
    own = _new(c, by=BUILDER, owner=HELPER, title="Venue shortlist", parent_id=parent["id"], private=True)
    shared = _new(c, by=BUILDER, owner=HELPER, title="Book the coach", parent_id=parent["id"])
    assert not H.task_private_readable(c, BUILDER, H.task(c, hidden["id"]))
    assert not H.task_private_readable(c, BEN, H.task(c, own["id"]))
    for child in (own, shared, hidden):
        H.task_done(c, HELPER, child["id"], "Here.", _version(c, child["id"]))
    (wake,) = c.execute(
        "SELECT id, recipient_id, body FROM messages WHERE wake_key LIKE ?", (f"{parent['id']}:%:filed:%",)
    ).fetchall()
    assert wake["recipient_id"] == BUILDER
    assert "Salary" not in wake["body"] and "Venue" not in wake["body"], wake["body"]
    assert "Book the coach: Done" in wake["body"] and wake["body"].count("A sub-task: Done") == 2, wake["body"]
    assert task_privacy.message_readable(c, BEN, H.message(c, wake["id"]))  # Ben reads it in the parent's thread


def test_a_task_names_the_tasks_it_filed_and_the_one_that_filed_it_only_to_who_may_read_them(c):
    """Nobody who may not read a private task learns its title, its id, its status or that it exists: the parent's
    `filed` leaves it out whole, and the child's `filed_by` says nothing of a private parent."""
    parent = _new(c, by=BEN, owner=BUILDER, title="Plan the offsite")
    child = _new(c, by=BUILDER, owner=HELPER, title="Salary numbers for the offsite", parent_id=parent["id"])
    shown = _new(c, by=BUILDER, owner=HELPER, title="Book the venue", parent_id=parent["id"])
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps([ANA]), child["id"]))
    ben = H.task_view(c, parent["id"], BEN)
    assert [f["id"] for f in ben["filed"]] == [shown["id"]]
    assert child["id"] not in json.dumps(ben)
    assert [f["id"] for f in H.task_view(c, parent["id"], ANA)["filed"]] == [child["id"], shown["id"]]
    # A private parent (Ben asked for it, so he still reads it), a public child: Cara reads only the child and is
    # not told which task filed it.
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps([ANA]), parent["id"]))
    assert H.task_view(c, shown["id"], "human:cara")["filed_by"] is None
    assert H.task_view(c, shown["id"], ANA)["filed_by"] == parent["id"]


def _offsite(company):
    """A public task Ben asked for, with a private sub-task Ana reads and Ben does not. Its stage waits on it."""
    with company.transaction() as c:
        for slug in ("builder", "helper", "manager"):
            X.bot(c, slug)
        parent = _new(c, by=BEN, owner=BUILDER, title="Plan the offsite")
        child = _new(c, by=BUILDER, owner=HELPER, title="Salary numbers for the offsite", parent_id=parent["id"])
        c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps([ANA]), child["id"]))
        c.execute("UPDATE requirements SET kind='linked_done' WHERE stage_id='general-todo'")
        assert H.task_private_readable(c, ANA, H.task(c, child["id"]))
        assert not H.task_private_readable(c, BEN, H.task(c, child["id"]))
    return parent["id"]


def _move_through_the_store(company, who, task_id, key):
    """A move as a route makes it: one write with an idempotency key. Returns the refusal (a Problem)."""
    from backend.auth import Identity
    from backend.store import Problem

    with pytest.raises(Problem) as refused:
        company.mutate(
            Identity(who, "human"),
            f"/api/v2/tasks/{task_id}/move",
            key,
            {"to": "next"},
            lambda c: H.task_move(c, who, task_id, H.TASK_NEXT, None, None, mover=True),
        )
    return refused.value


def test_a_refusal_names_a_private_sub_task_only_to_who_may_read_it_and_never_on_record(company):
    parent = _offsite(company)
    ben = _move_through_the_store(company, BEN, parent, "ben-1")
    assert ben.code == "task_not_met"
    assert "Salary" not in json.dumps([ben.detail, ben.extra]) and "A sub-task" in json.dumps(ben.extra["missing"])
    ana = _move_through_the_store(company, ANA, parent, "ana-1")
    assert "Salary" in json.dumps([ana.detail, ana.extra["missing"]])  # Ana reads it: she is told which
    with company.transaction() as c:
        kept = [r[0] for r in c.execute("SELECT detail FROM refusals WHERE rule='task_not_met'")]
        kept += [r[0] for r in c.execute("SELECT detail FROM events WHERE action='refused'")]
        kept += [r[0] for r in c.execute("SELECT response FROM idempotency WHERE key IN ('ben-1','ana-1')")]
    assert len(kept) >= 6 and not [k for k in kept if "Salary" in k]  # the audit and the receipts keep neither


def test_a_replayed_refusal_on_a_private_task_says_again_what_is_missing_to_who_may_read_it(company):
    """The receipt keeps no private words; its replay (store.replayed_refusal, which Store.mutate runs on a replayed
    receipt) builds `missing` and `next` again from the task for a caller who may read it."""
    from backend import store

    with company.transaction() as c:
        for slug in ("builder", "helper", "manager"):
            X.bot(c, slug)
        row = _new(c, by=BEN, owner=BUILDER, private=True)
        _ok(c, row["id"], BEN, "OK dropping the Acme contract?")
    first = _move_through_the_store(company, BEN, row["id"], "ben-1")
    assert first.code == "task_not_met" and "Acme" in json.dumps(first.extra["missing"])
    assert "next" not in first.extra  # a person in the app is told what is missing, never a `tico task ...` line
    with company.transaction() as c:
        stored = c.execute("SELECT response FROM idempotency WHERE key='ben-1'").fetchone()[0]
        assert "Acme" not in stored  # never kept: built again on a replay
        receipt = json.loads(stored)
        replayed = store.replayed_refusal(c, BEN, receipt)["_refusal"]
        assert (replayed["code"], replayed["detail"]) == ("task_not_met", "Private task write refused")
        assert replayed["extra"]["missing"] == first.extra["missing"] and "next" not in replayed["extra"]
        assert store.replayed_refusal(c, "human:cara", receipt) == receipt  # may not read it: the receipt as kept


def test_a_bot_never_answers_its_own_ask_and_an_ok_is_asked_only_of_a_person(c):
    row = _new(c, by=BEN, owner=BUILDER)
    for to in (BUILDER, HELPER):
        with _refused("task_requirement"):
            _ok(c, row["id"], to)
    assert len(H.task_view(c, row["id"], BEN)["to_leave"]) == 1  # nothing was asked
    assert _ok(c, row["id"], BEN)["requirement_id"]


def test_a_persons_own_ask_is_okd_only_by_their_own_click(c):
    """A person who asked for an OK may give it to themself: their own signed-in click is what an OK is. The
    Assistant or Agent Ops acting for them, or a token (no own click), never gives it; a bot never answers an OK."""
    row = _new(c, by=BEN, owner=BUILDER)
    asked = H.task_ask(c, ANA, row["id"], BEN, "Ship it on Monday?", kind="ok")["requirement_id"]
    H.task_give(c, ANA, row["id"], asked, ANA)  # given back to the one who asked it
    with _refused("task_requirement"):
        H.task_answer(c, ANA, row["id"], asked, "ok")  # a token, or any call that is not her own click
    via = H.VIA.set("assistant")
    try:
        with _refused("task_requirement"):
            H.task_answer(c, ANA, row["id"], asked, "ok", own_click=True)
    finally:
        H.VIA.reset(via)
    with _refused("task_requirement"):
        H.task_answer(
            c, BUILDER, row["id"], asked, "no", "Not yet", _version(c, row["id"])
        )  # a bot answers no OK, not even a send back
    H.task_answer(c, ANA, row["id"], asked, "ok", own_click=True)
    mine = H.task_ask(c, ANA, row["id"], ANA, "OK my own wording?", kind="ok")["requirement_id"]  # asked of herself
    H.task_answer(c, ANA, row["id"], mine, "ok", own_click=True)
    met = {r["requirement_id"]: r["met"] for r in H.task_view(c, row["id"], ANA)["to_leave"]}
    assert met[asked] and met[mine]


def test_a_bots_new_ask_keeps_what_was_decided_and_replaces_only_its_open_ask(c):
    """C15: a bot's new ask replaces its ask that is still open, a sent back one included (nothing was decided). An
    OK'd OK stays on the task, met, with its answer (smoke 2026-11-10, item 3)."""
    row = _new(c, by=BEN, owner=BUILDER)
    back = _ok(c, row["id"], BEN, "OK the old CRM?", shows=X.shown(c, "Old CRM"))
    H.task_answer(c, BEN, row["id"], back["requirement_id"], "no", "Use the new CRM")
    ok = _ok(c, row["id"], BEN, "OK the budget?", shows=X.shown(c))
    H.task_answer(c, BEN, row["id"], ok["requirement_id"], "ok")
    open_one = _ok(c, row["id"], BEN, "OK the launch day?", shows=X.shown(c))
    last = _ok(c, row["id"], BEN, "OK the launch week?", shows=X.shown(c))
    shown = {r["requirement_id"]: r for r in H.task_view(c, row["id"], BEN)["to_leave"]}
    assert open_one["requirement_id"] not in shown  # it was still open: replaced
    assert back["requirement_id"] not in shown  # sent back, the bot's to revise: replaced too
    assert shown[ok["requirement_id"]]["met"] and shown[ok["requirement_id"]]["standing"] == "OK'd"
    assert not shown[last["requirement_id"]]["met"]


def test_a_bots_new_ask_never_drops_an_ok_given_for_exact_content_it_has_not_used(c):
    from backend import task_asks

    row = _new(c, by=BEN, owner=BUILDER)
    asked = task_asks.ask_ok(
        c,
        BUILDER,
        BEN,
        "Raise the budget?",
        shows=[],
        subject="budget_raise:b1",
        content={"cents": 500},
        task_id=row["id"],
    )
    rid = asked["requirement_id"]
    task_asks.show(c, BEN, rid, {"cents": 500}, own_click=True)
    task_asks.give_ok(c, BEN, rid, task_asks.content_hash({"cents": 500}), own_click=True)
    _ok(c, row["id"], BEN, "OK the launch week?")  # asked beside it: a bound OK is never replaced
    assert task_asks.standing(c, rid) == task_asks.OK  # still good, for that content only
    task_asks.use(c, rid, "budget_raise:b1", {"cents": 500}, BUILDER)
    assert task_asks.standing(c, rid) == task_asks.USED
    assert rid in {r["requirement_id"] for r in H.task_view(c, row["id"], BEN)["to_leave"]}  # what was decided stays


def test_an_answer_the_assistant_gives_for_a_person_says_so_on_the_task(c):
    row = _new(c, by=BEN, owner=BUILDER)
    asked = _ok(c, row["id"], BEN, "OK the old CRM?")["requirement_id"]
    via = H.VIA.set("assistant")
    try:
        H.task_answer(c, BEN, row["id"], asked, "no", "Use the new CRM")  # a send back: the Assistant gives no OK
    finally:
        H.VIA.reset(via)
    answer = next(r for r in H.task_view(c, row["id"], BEN)["to_leave"] if r["requirement_id"] == asked)["answer"]
    assert (answer["by"], answer["via"]) == (BEN, "assistant")
    history = [e for e in H.task_history(c, row["id"]) if e["field"] == "answer"]
    assert [(e["actor"], e["via"]) for e in history] == [(BEN, "assistant")]


def test_an_ask_on_a_private_task_makes_nobody_a_reader_and_says_how_to_share_it(c):
    """Not even the bot that owns a private task no person is on brings a person in by asking them: the ask (a
    question or an OK) is refused with the fix, and nothing is written. Once they are added under Who can see, the same
    OK goes."""
    row = _new(c, by=HELPER, owner=BUILDER, private=True)
    for ask in (
        lambda: H.task_ask(c, BUILDER, row["id"], BEN, "Which vendor?", seen_version=_version(c, row["id"])),
        lambda: E.add_requirement(
            c, row["id"], BUILDER, "ok", BEN, "OK the vendor?", shows=X.shown(c), seen_version=_version(c, row["id"])
        ),
    ):
        with _refused("private") as refused:
            ask()
        # A bot is told whom to ask, never how to share it itself (task #392); with no human reader, no name leaks.
        assert (
            "Ask someone who can see this task to let them see it" in refused.value.detail
            and "Who can see" not in refused.value.detail
        )
    task = H.task(c, row["id"])
    assert H.task_readers(task) == [BUILDER] and not H.task_private_readable(c, BEN, task)
    assert len(H.task_view(c, row["id"], BUILDER)["to_leave"]) == 1
    H.set_task_readers(c, BUILDER, row["id"], add=[ANA])
    with _refused("private") as refused:
        H.task_ask(c, BUILDER, row["id"], BEN, "Which vendor?", seen_version=_version(c, row["id"]))
    assert "Ask Ana to let them see it" in refused.value.detail and "Who can see" not in refused.value.detail
    asked = _ok(c, row["id"], ANA, "OK the vendor?")
    with _refused("private"):
        H.task_give(c, BUILDER, row["id"], asked["requirement_id"], BEN)
    H.set_task_readers(c, BUILDER, row["id"], add=[BEN])
    assert _ok(c, row["id"], BEN, "OK the vendor?")["requirement_id"]


def test_a_bot_asks_only_a_person_in_its_reach_or_who_handed_it_the_task(c, monkeypatch):
    """By default a bot reaches its manager, its reports, its peers and its team (reach.py, mode nearby). An ask or a
    comment that @mentions a person is a write to them like a message is, so one outside that reach is refused and nothing is asked; the person who
    handed the bot the task may always be asked about it."""
    from backend import reach
    from backend.auth import Identity

    def question(person):  # the bot's own comment asking them, checked as the comments route checks it
        who = Identity(BUILDER, "bot", agent="test")
        return H.task_comment(c, BUILDER, row["id"], f"@{H.actor_id(person)} Which vendor do we keep?", reach=who)

    monkeypatch.setenv("TICO_REACH_DEFAULT", "nearby")  # conftest starts tests open
    row = _new(c, by=BEN, owner=BUILDER)
    with pytest.raises(reach.Refused) as refused:
        H.task_ask(c, BUILDER, row["id"], "human:cara", "Which vendor do we keep?", seen_version=_version(c, row["id"]))
    assert refused.value.code == "reach_closed"
    with pytest.raises(reach.Refused) as refused:
        question("human:cara")
    assert refused.value.code == "reach_closed"
    assert len(H.task_view(c, row["id"], BEN)["to_leave"]) == 1  # only the owner's own done
    assert not c.execute("SELECT 1 FROM messages WHERE body LIKE '@cara %'").fetchone()
    assert question(BEN)["body"].startswith("@ben ")


def test_a_refused_write_on_a_private_task_is_recorded_without_its_words(c):
    row = _new(c, by=BEN, owner=BUILDER, private=True)
    _ok(c, row["id"], BEN, "OK dropping the Acme contract?")
    with _refused("task_not_met") as refusal:
        H.task_move(c, BUILDER, row["id"], H.TASK_NEXT, None, _version(c, row["id"]))
    assert refusal.value.private is True
    recorded = c.execute("SELECT detail FROM refusals WHERE rule='task_not_met' ORDER BY created_at DESC").fetchone()[0]
    assert "Acme" not in recorded and "Private task write refused" in recorded


# ----------------------------------------------------------------------------- versions, owners, the trash
def test_a_bot_that_sends_no_version_is_refused_the_old_way_of_saying_done_too(c):
    row = _new(c)
    with _refused("task_changed"):
        H.task_update(c, BUILDER, row["id"], status="done", note="Sent.")
    assert H.task(c, row["id"])["status"] == "open"
    assert H.task_update(c, ANA, row["id"], status="done", note="Sent.")["status"] == "done"  # a person may


def test_qa_stage_moves_keep_the_developer_assigned_and_preserve_rank(c):
    stages = (
        {"name": "In progress", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
        {"name": "Bot QA", "owner": HELPER, "requirements": [{"kind": "owner_done"}]},
        {"name": "Human QA", "owner": BEN, "requirements": [{"kind": "owner_done"}]},
    )
    X.pipeline(c, "notes", "Notes", stages, manager=MANAGER)
    row = _new(c, pipeline="notes")
    task_id = row["id"]
    rank = -10.0
    H.task_update(c, ANA, task_id, rank=rank, mover=True)

    def check(stage, owner):
        task = E.task(c, task_id)
        assert (task["stage"]["name"], task["owner_id"], task["assignee_id"], task["rank"]) == (
            stage,
            owner,
            BUILDER,
            rank,
        )

    check("In progress", BUILDER)
    wake = c.execute("SELECT id FROM messages WHERE wake_key LIKE ?", (task_id + ":%",)).fetchone()[0]
    c.execute(
        "INSERT INTO task_delegations (task_id, delegate, requested_by, message_id, expires_at) VALUES (?,?,?,?,?)",
        (task_id, MANAGER, ANA, wake, "2099-01-01T00:00:00Z"),
    )
    H.task_done(c, BUILDER, task_id, "Drafted.", _version(c, task_id))
    check("Bot QA", HELPER)
    assert c.execute("SELECT COUNT(*) FROM task_delegations WHERE task_id=?", (task_id,)).fetchone()[0] == 0
    H.task_done(c, HELPER, task_id, "Checked.", _version(c, task_id))
    check("Human QA", BEN)
    H.task_move(c, ANA, task_id, "In progress", "Address QA feedback.", _version(c, task_id))
    check("In progress", BUILDER)


COUNSEL = "bot:counsel"


def _private_owner(c, approver):
    """A pipeline whose Check stage is owned by a bot that keeps its tasks private and asks `approver` for an OK."""
    from backend import bot_settings as BS

    X.bot(c, "counsel")
    BS.write(c, "counsel", {"name": "counsel", "runtime": "fake", "status": "active", "private_tasks_default": True})
    stages = (
        {"name": "Draft", "owner": "assignee", "requirements": [{"kind": "ok", "person": approver, "line": "OK it"}]},
        {"name": "Check", "owner": COUNSEL, "requirements": [{"kind": "ok", "person": approver, "line": "OK it"}]},
    )
    X.pipeline(c, "terms", "Terms", stages, manager=MANAGER)


def _published(monkeypatch):
    """(event, whether the task was private when it went out) for each event a move publishes."""
    from backend import task_effects

    out, real = [], task_effects._publish

    def publish(conn, name, row, *rest):
        out.append((name, H.task_private(conn, H.task(conn, row["id"]))))
        return real(conn, name, row, *rest)

    monkeypatch.setattr(task_effects, "_publish", publish)
    return out


@pytest.mark.parametrize("how", ["move", "reassign"])
def test_a_task_that_goes_private_with_its_new_owner_is_private_before_anyone_hears(c, monkeypatch, how):
    _private_owner(c, HELPER)  # the stage asks the bot that asked for the task: it reads it once it is private
    row = _new(c, by=HELPER, pipeline="terms")  # a bot's task for a bot: nobody else reads it once it is private
    published = _published(monkeypatch)
    before = {w[0] for w in X.wakes(c, row["id"])}
    if how == "move":
        out = H.task_move(c, BUILDER, row["id"], "Check", "Drafted; Ben checks it there.", _version(c, row["id"]))
    else:
        out = H.task_reassign(c, BUILDER, row["id"], COUNSEL, "Counsel drafts this.", _version(c, row["id"]))
    assert out["owner_id"] == COUNSEL and H.task_private(c, H.task(c, row["id"]))
    assert published and all(private for _, private in published), published
    # Nobody was made a reader.
    task = H.task(c, row["id"])
    assert H.task_readers(task) == [] and not H.task_private_readable(c, BEN, task)
    for key, who in X.wakes(c, row["id"]):
        assert key in before or H.task_private_readable(c, who, task), (key, who)


def test_a_move_into_a_stage_whose_asked_bot_could_not_read_the_private_task_is_held_and_shares_nothing(c):
    """The engine never adds a reader to a private task: a move into a stage that asks a bot who could not read the
    task there (here it goes private with Counsel) is refused with its cause and its fix, and the task stays."""
    _private_owner(c, "bot:reviewer")
    X.bot(c, "reviewer")
    row = _new(c, by=HELPER, pipeline="terms")
    with _refused("task_not_shared") as refused:
        H.task_move(c, BUILDER, row["id"], "Check", "Drafted.", _version(c, row["id"]))
    extra = refused.value.extra
    assert "reviewer" in extra["cause"] and extra["fix"] == "Ask Ana to let them see it"  # a bot asks (#392)
    after = E.task(c, row["id"])
    assert (after["stage"]["name"], after["owner_id"], H.task_private(c, after)) == ("Draft", BUILDER, False)
    assert H.task_readers(after) == []
    assert not c.execute("SELECT 1 FROM history_events WHERE subject_id=? AND kind='reader'", (row["id"],)).fetchone()


def test_a_private_task_is_not_made_into_a_first_stage_that_asks_someone_who_cannot_read_it(c):
    """Codex review 5: creation keeps the rule a move keeps (task_engine.shut_out). A first stage that waits on Ben's OK
    takes a private task only when Ben may read it: else the task would wait on him, out of his Needs you, with
    nobody's turn and no deadline. Refused as a move is, and nothing is left behind; made with Ben under Who can see,
    it goes in."""
    stages = ({"name": "Approve", "owner": "assignee", "requirements": [{"kind": "ok", "person": BEN, "line": "OK"}]},)
    X.pipeline(c, "payroll", "Payroll", stages, manager=MANAGER)
    before = [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tasks", "conversations", "messages")]
    with _refused("task_not_shared") as refused:
        _new(c, pipeline="payroll", private=True, title="Salary bands")
    assert "Ben" in refused.value.extra["cause"] and refused.value.extra["fix"] == "Add Ben under Who can see"
    after = [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tasks", "conversations", "messages")]
    assert after == before
    made = E.task(c, _new(c, pipeline="payroll", private=True, title="Salary bands", readers=[BEN])["id"])
    assert made["stage"]["name"] == "Approve" and H.task_readers(made) == [BEN, BUILDER]
    assert _new(c, pipeline="payroll", title="Office hours")["status"] == "open"  # a company task: Ben reads it


def test_a_private_task_waits_before_a_stage_whose_owner_cannot_read_it_until_someone_who_can_shares_it(c):
    """Everything is met, and the next stage's owner cannot read the private task: the engine does not move it (that
    would make the owner a party), says why and what fixes it, and wakes nobody there. Once a person who reads it
    adds the owner under Who can see, the never-stuck pass moves it on. The owner here is a person: a bot the pipeline
    names for the stage reads the task while it holds it (test_private_stage_reads)."""
    from backend import never_stuck

    stages = (
        {"name": "Draft", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
        {"name": "Review", "owner": BEN, "requirements": [{"kind": "owner_done"}]},
    )
    X.pipeline(c, "notes", "Notes", stages, manager=MANAGER)
    row = _new(c, pipeline="notes", private=True)
    with _refused("task_not_shared"):
        H.task_move(c, ANA, row["id"], "Review", None, _version(c, row["id"]))
    H.task_done(c, BUILDER, row["id"], "Drafted.", _version(c, row["id"]))
    held = E.task(c, row["id"])
    assert (held["stage"]["name"], held["owner_id"]) == ("Draft", BUILDER)
    assert not H.task_private_readable(c, BEN, H.task(c, row["id"]))
    assert X.wakes(c, row["id"], BEN) == []
    turn = H.task_view(c, row["id"], ANA)["turn"]
    assert "Ben" in turn["line"] and turn["share"] == [BEN], turn
    from backend import waiting_on as W

    waits = W.waiting_on(c, row["id"])  # Needs you shows Ana the share card right away; ROOM names the next step
    assert any(w.line == "Stuck in Draft: Ben can't see this task" and w.share == (BEN,) for w in waits), waits
    assert any(w.line == "Waits on Ana: Ben does the next step but can't see this private task" for w in waits), waits
    never_stuck.check(c)
    assert E.task(c, row["id"])["stage"]["name"] == "Draft"  # still held: nothing was shared
    H.set_task_readers(c, ANA, row["id"], add=[BEN])
    never_stuck.check(c)
    moved = E.task(c, row["id"])
    assert (moved["stage"]["name"], moved["owner_id"]) == ("Review", BEN)


def test_a_task_is_never_replaced_by_an_insert(c):
    import sqlite3

    row = _new(c)
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
        c.execute("INSERT OR REPLACE INTO tasks (id, status, owner_id) VALUES (?, 'open', ?)", (row["id"], HELPER))
    assert E.task(c, row["id"])["owner_id"] == BUILDER


def test_an_ok_taken_back_before_the_task_moves_on_stays_taken_back_whatever_the_clock_says(c, monkeypatch):
    """Ana OKs an email, then it changes and her OK is taken back; the task moves on once Ben OKs where to send it.
    Her OK stays withdrawn and cannot be used, even when every write lands in the same instant: a met OK is not
    told from a taken-back one by two timestamps that happen to match."""
    from backend import hubdb
    from backend import task_asks as K

    monkeypatch.setattr(hubdb, "now", lambda: "2026-11-10T12:00:00.000000Z")
    email = {"to": ["pat@example.com"], "subject": "Your invoice", "body_sha256": "b" * 64}
    row = _new(c, by=ANA, owner=BUILDER)
    asked = K.ask_ok(
        c,
        BUILDER,
        ANA,
        "Send this email?",
        shows=["email:e2"],
        subject="hq_reply:TK-2",
        content=email,
        task_id=row["id"],
    )
    office = H.task_ask(
        c, ANA, row["id"], BEN, "OK sending it to the office?", kind="ok", seen_version=_version(c, row["id"])
    )
    H.task_done(c, BUILDER, row["id"], "Drafted.", _version(c, row["id"]))
    shown = K.show(c, ANA, asked["requirement_id"], email, own_click=True)
    K.give_ok(c, ANA, asked["requirement_id"], shown, own_click=True)
    K.withdraw(c, asked["requirement_id"], "The email changed")
    H.task_answer(c, BEN, row["id"], office["requirement_id"], "ok")
    assert H.task(c, row["id"])["status"] == "done"
    assert K.standing(c, asked["requirement_id"]) == K.WITHDRAWN
    with pytest.raises(Exception):
        K.use(c, asked["requirement_id"], "hq_reply:TK-2", email, BUILDER)
