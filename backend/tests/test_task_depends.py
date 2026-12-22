"""A task that depends on another one ("Blocked by #304", backend/task_depends.py). Nov 13: 10 of 13 snoozed Engineering
tasks were really waiting on another task (#304, #311, #264, the fix for a red main) and slept to a guessed date, several
past the moment their blocker cleared. A dependency is a relation with no date: the task shows Blocked by the task, it is
nobody's turn, holds no slot, and its owner is woken once, the moment its last open dependency ends. The stage's
Late rule catches it only when its blockers have gone quiet too (backend/stage_rule_timers.py)."""

import pytest

from backend import never_stuck as NS
from backend import task_depends as D
from backend import task_engine as E
from backend import task_relations as TR
from backend import waiting_on as W
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.task_depends import APP, merged_pr, published

B = "bot:builder"
# The column the until-released migration (20261113070100) adds: a table from before it has no such line.
UNTIL_COLUMN = "  until TEXT CHECK (until IS NULL OR (kind = 'depends_on' AND until = 'released')),\n"
# task_relations as a new database has it; the migration tests take pieces away to make the shapes before them.
RELATIONS = """
CREATE TABLE IF NOT EXISTS task_relations(
  from_task TEXT NOT NULL REFERENCES tasks(id), to_task TEXT NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL CHECK (kind IN ('parent','related','duplicate_of','follow_up','after','depends_on')),
  created_by TEXT, created_at TEXT NOT NULL,
  until TEXT CHECK (until IS NULL OR (kind = 'depends_on' AND until = 'released')),
  PRIMARY KEY(from_task, to_task, kind),
  CHECK (from_task <> to_task), CHECK (kind <> 'related' OR from_task < to_task));
CREATE INDEX IF NOT EXISTS task_relations_to ON task_relations(to_task, kind);
CREATE INDEX IF NOT EXISTS task_relations_from ON task_relations(from_task, kind);
CREATE UNIQUE INDEX IF NOT EXISTS task_relations_one_parent ON task_relations(from_task) WHERE kind='parent';
"""


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


def build(c, minutes=None, release=None):
    """Build, owned by the Builder bot, left when the owner says done; with `release`, a Release stage whose In a
    release has those settings."""
    X.bot(c, "builder")
    stages = [
        {
            "name": "Build",
            "owner": B,
            "timer_minutes": minutes,
            "requirements": [{"kind": "owner_done"}],
        },
        {"name": "Review", "owner": B, "requirements": [{"kind": "owner_done"}]},
    ]
    if release is not None:
        stages.append({"name": "Release", "owner": B, "requirements": [X.github("in_release", settings=release)]})
    return X.pipeline(c, "eng", "Engineering", stages=tuple(stages))


def task(c, title):
    return X.new_task(c, X.ANA, title, "eng")["id"]


def ref(c, task_id):
    return D.ref(E.task(c, task_id))


def bodies(c, task_id, what=D.WAKE):
    """The bodies of the wakes the engine sent about the task for an ended dependency."""
    return [
        row[0]
        for row in c.execute(
            "SELECT body FROM messages WHERE wake_key LIKE ? ORDER BY created_at, id", (f"{task_id}:%:{what}:%",)
        )
    ]


def ended(c, task_id, to=E.DONE):
    E.move(c, task_id, to, X.ANA, "Finished" if to == E.DONE else "Not needed")


def test_a_task_that_depends_on_another_is_blocked_by_it_and_nobodys_turn(c):
    build(c)
    blocker, blocked = task(c, "Growth synced sources part 1"), task(c, "Growth synced sources part 2")
    entered = X.wakes(c, blocked, B)  # Build's, on entering
    assert TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    waits = W.waiting_on(c, blocked)
    assert [(w.state, w.who, w.line) for w in waits] == [
        (W.TASKS, blocker, "Blocked by Growth synced sources part 1, in Build")
    ]
    assert D.is_wait(waits[0].requirement_id)
    assert W.turn(c, E.task(c, blocked)) is None and W.turns(c, E.task(c, blocked)) == set()
    # Read from both ends: it depends on #304, and #304 blocks it.
    both = TR.grouped(c, [blocked, blocker])
    assert [(e["id"], e["direction"]) for e in both[blocked]["depends_on"]] == [(blocker, "out")]
    assert [(e["id"], e["direction"]) for e in both[blocker]["depends_on"]] == [(blocked, "in")]
    assert TR.readback(c, blocked, blocker, "depends_on")[1].startswith(f"{ref(c, blocker)} ")
    assert " blocks " in TR.readback(c, blocked, blocker, "depends_on")[1]
    # A reader who may not open the blocker is not told its title.
    hidden = W.unnamed(waits[0], lambda _task_id: False)
    assert (hidden.who, hidden.line) == (None, D.UNNAMED)
    # The never-stuck pass does not wake the Builder for it.
    NS.check(c, later(60))
    assert X.wakes(c, blocked, B) == entered


def test_the_owner_is_woken_once_when_the_last_open_dependency_is_done(c):
    build(c)
    first, second, blocked = task(c, "Part 1"), task(c, "Fix main"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, first, "depends_on")
    TR.relate(c, X.ANA, blocked, second, "depends_on")
    entered = X.wakes(c, blocked, B)
    ended(c, first)
    # Still blocked by the fix: nobody is woken.
    assert [w.line for w in W.waiting_on(c, blocked)] == ["Blocked by Fix main, in Build"]
    assert bodies(c, blocked) == [] and X.wakes(c, blocked, B) == entered
    ended(c, second)
    (body,) = bodies(c, blocked)
    assert f"{ref(c, second)} is done" in body
    waits = W.waiting_on(c, blocked)
    assert not any(D.is_wait(w.requirement_id) for w in waits) and W.turn(c, E.task(c, blocked)) == B
    # Once: the never-stuck pass and a second end change nothing more.
    NS.check(c)
    assert len(bodies(c, blocked)) == 1


def test_a_dependency_closed_without_doing_it_wakes_the_owner_to_re_plan(c):
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    X.settled(c)
    ended(c, blocker, E.CLOSED)
    (body,) = bodies(c, blocked)
    assert f"{ref(c, blocker)} was closed without doing it" in body


def test_a_blocked_task_whose_work_is_finished_waits_and_moves_on_when_unblocked(c):
    """The Builder said done while still blocked: the task does not move on until the blocker ends; then it moves on by
    itself, as a task does when what it filed ends."""
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    X.say_done(c, E.task(c, blocked))
    assert E.advance(c, blocked) is None
    NS.check(c)
    assert E.task(c, blocked)["stage"]["name"] == "Build"
    ended(c, blocker)
    assert E.task(c, blocked)["stage"]["name"] == "Review"


def test_a_loop_a_dependency_on_an_ended_task_and_on_itself_are_refused(c):
    build(c)
    a, b, d = task(c, "A"), task(c, "B"), task(c, "D")
    TR.relate(c, X.ANA, a, b, "depends_on")
    TR.relate(c, X.ANA, b, d, "depends_on")
    with pytest.raises(H.Refused) as loop:
        TR.relate(c, X.ANA, d, a, "depends_on")
    assert loop.value.rule == "kind" and "loop" in loop.value.detail
    with pytest.raises(H.Refused):
        TR.relate(c, X.ANA, a, a, "depends_on")
    done = task(c, "Done already")
    ended(c, done)
    # Depending on an already-done task is an already-met no-op, not a refusal.
    assert TR.relate(c, X.ANA, a, done, "depends_on") is False
    assert not any(w.requirement_id.endswith(done) for w in W.waiting_on(c, a))
    assert "already done" in TR.readback(c, a, done, "depends_on", changed=False)[0]
    # Private done tasks omit their title from the no-edge readback so cached idempotency replays cannot leak it.
    priv_done = H.task_create(c, X.ANA, "Secret payroll cut", "x", B, private=True, lint=False)["id"]
    ended(c, priv_done)
    assert TR.relate(c, X.ANA, a, priv_done, "depends_on") is False
    priv_line = TR.readback(c, a, priv_done, "depends_on", changed=False)[0]
    assert "already done" in priv_line and "Secret payroll" not in priv_line
    # Depending on a closed (dropped) task or from an ended task is still refused.
    closed = task(c, "Dropped task")
    E.move(c, closed, E.CLOSED, X.ANA, "Dropped", E.task(c, closed)["version"])
    with pytest.raises(H.Refused) as gone:
        TR.relate(c, X.ANA, a, closed, "depends_on")
    assert gone.value.rule == "task_ended"
    with pytest.raises(H.Refused) as ended_later:
        TR.relate(c, X.ANA, done, b, "depends_on")
    assert ended_later.value.rule == "task_ended"
    # Taking it off: the task is no longer blocked by it.
    assert TR.relate(c, X.ANA, a, b, "depends_on", remove=True)
    assert not any(D.is_wait(w.requirement_id) for w in W.waiting_on(c, a))


def test_a_bot_with_only_its_own_task_may_make_it_wait_on_another_owners_main_red_task(c):
    """Nov 13: the Builder, Reviewer, QA Owner and Release Owner templates tell a bot whose checks fail only because main
    is red to make its own task depend on the one open "Main red:" task, which another bot owns. A dependency is the
    waiting task's alone, so that bot may write it; relating the two any other way changes the main-red task too and is
    refused, which is why the templates say to comment on it instead."""
    build(c)
    fixer = X.bot(c, "release-owner")
    main_red = X.new_task(c, X.ANA, "Main red: inboxes.cts, since #3335", "general", assignee=fixer)["id"]
    mine = task(c, "My change")
    assert E.task(c, mine)["owner_id"] == B and E.task(c, main_red)["owner_id"] == fixer
    assert TR.relate(c, B, mine, main_red, "depends_on") is True
    assert D.blocked(c, mine)
    for other_way in (
        lambda: TR.relate(c, B, mine, main_red, "related"),
        lambda: TR.relate(c, B, main_red, mine, "depends_on"),
    ):
        with pytest.raises(H.Refused) as refused:
            other_way()
        assert refused.value.rule == "identity"


def later(minutes):
    return H.shift(H.now(), minutes=minutes)


def test_a_blocked_task_is_not_handed_on(c):
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    entered = X.wakes(c, blocked)
    NS.check(c, later(180))
    NS.check(c, later(300))
    assert X.wakes(c, blocked) == entered
    assert (E.task(c, blocked)["visit"].get("level") or "owner") == "owner"


def blocked_since(c, task_id, minutes):
    """The task entered its stage and its dependency was written `minutes` ago."""
    at = H.shift(H.now(), minutes=-minutes)
    c.execute("UPDATE visits SET entered_at=? WHERE task_id=? AND left_at IS NULL", (at, task_id))
    c.execute("UPDATE task_relations SET created_at=? WHERE from_task=? AND kind='depends_on'", (at, task_id))
    c.execute(
        "UPDATE history_events SET created_at=? WHERE subject_type='task' AND subject_id=? AND kind='depends_on'",
        (at, task_id),
    )


def test_a_deleted_blocker_wakes_the_owner_once(c):
    from backend import task_delete

    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    number = ref(c, blocker)
    assert task_delete.delete_tasks(c, [blocker], apply=True, actor=X.ANA, keep_work=True)["applied"]
    (body,) = bodies(c, blocked)
    assert f"{number} was deleted" in body


def test_taking_the_last_dependency_off_wakes_the_owner_once_as_its_end_would(c):
    """A "blocked by" link to a follow-up meant as non-blocking froze a task, and taking the link off woke nobody. It
    releases the task the way the blocker's end does, once a visit: the blocker ending later in the same visit, even
    after it was linked again, wakes nobody twice."""
    build(c)
    blocker, blocked = task(c, "Follow-up"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    X.settled(c)
    TR.relate(c, X.ANA, blocked, blocker, "depends_on", remove=True)
    (body,) = bodies(c, blocked)
    assert f"{ref(c, blocker)} no longer blocks this task" in body
    assert W.turn(c, E.task(c, blocked)) == B
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    ended(c, blocker)
    assert len(bodies(c, blocked)) == 1


def test_the_note_for_a_dependency_taken_off_names_a_private_blocker_only_if_every_reader_may_open_it(c):
    """The wake is kept in the waiting task's thread: a private blocker one of its readers may not open is "a task",
    never its number, as the Blocked by line says it to them (waiting_on.unnamed)."""
    import json

    build(c)
    blocker, blocked = task(c, "Salary numbers"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps([X.ANA]), blocker))
    c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps(["human:ben"]), blocked))
    X.settled(c)
    TR.relate(c, X.ANA, blocked, blocker, "depends_on", remove=True)
    (body,) = bodies(c, blocked)
    assert "A private task no longer blocks this task" in body and ref(c, blocker) not in body


def test_taking_one_of_two_dependencies_off_wakes_nobody(c):
    build(c)
    first, second, blocked = task(c, "Part 1"), task(c, "Fix main"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, first, "depends_on")
    TR.relate(c, X.ANA, blocked, second, "depends_on")
    entered = X.wakes(c, blocked, B)
    TR.relate(c, X.ANA, blocked, first, "depends_on", remove=True)
    assert [w.line for w in W.waiting_on(c, blocked)] == ["Blocked by Fix main, in Build"]
    assert bodies(c, blocked) == [] and X.wakes(c, blocked, B) == entered


@pytest.mark.parametrize("by", [X.ANA, B])
def test_a_task_with_nothing_else_missing_moves_on_when_its_dependency_is_taken_off(c, by):
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    X.say_done(c, E.task(c, blocked))
    assert E.task(c, blocked)["stage"]["name"] == "Build"
    TR.relate(c, by, blocked, blocker, "depends_on", remove=True)
    assert E.task(c, blocked)["stage"]["name"] == "Review"
    assert bodies(c, blocked) == []


def test_the_owner_bot_that_takes_the_dependency_off_itself_is_not_woken_for_it(c):
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, B, blocked, blocker, "depends_on")
    X.settled(c)
    entered = X.wakes(c, blocked, B)
    TR.relate(c, B, blocked, blocker, "depends_on", remove=True)
    assert not D.blocked(c, blocked) and W.turn(c, E.task(c, blocked)) == B
    assert bodies(c, blocked) == [] and X.wakes(c, blocked, B) == entered


def test_a_person_owner_is_sent_nothing_when_a_dependency_is_taken_off(c):
    build(c)
    X.pipeline(c)  # General: To do, the assignee's
    blocker = task(c, "Part 1")
    mine = X.new_task(c, X.ANA, "Write the copy", assignee=X.ANA)["id"]
    TR.relate(c, X.ANA, mine, blocker, "depends_on")
    assert D.blocked(c, mine)
    sent = c.execute("SELECT count(*) FROM messages").fetchone()[0]
    TR.relate(c, X.ANA, mine, blocker, "depends_on", remove=True)
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == sent
    assert not D.blocked(c, mine)


def test_a_dependency_holds_only_until_its_task_first_ends(c):
    """Review 1: a blocker reopened after its dependent went on does not silently block the dependent again."""
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    ended(c, blocker)
    E.move(c, blocker, E.REOPEN, X.ANA, "Found another case")
    assert not D.blocked(c, blocked)
    assert not any(D.is_wait(w.requirement_id) for w in W.waiting_on(c, blocked))
    # Both tasks' history says it came off when the blocker ended.
    assert "depends_on" in X.events(c, blocked) and "blocks" in X.events(c, blocker)


def test_a_refused_move_of_the_dependent_never_stops_its_blocker_ending(c, monkeypatch):
    """Review 1: release moves the dependent inside the blocker's own move; a refusal there must not refuse the end."""
    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")

    def refuse(conn, task_id):
        H.refuse(conn, "system", "stage_rule", "A rule holds it")

    monkeypatch.setattr(E, "advance", refuse)
    ended(c, blocker)
    assert E.task(c, blocker)["status"] == "done"
    (body,) = bodies(c, blocked)
    assert f"{ref(c, blocker)} is done" in body


@pytest.mark.parametrize("how", ["done", "unrelate", "delete"])
def test_blocked_time_is_time_in_the_stage_so_late_comes_at_once_however_the_block_ends(company, how):
    """Taking the dependency off, deleting the blocker or finishing it: the task is its owner bot's again, three hours
    into a one-hour stage, and the facts-only in_stage timer rule wakes the owner on the next sweep."""
    from backend import stage_rule_timers as T
    from backend import stage_rules as SR
    from backend import task_delete

    with company.transaction() as c:
        build(c, minutes=60)
        if SR.get(c, SR.STUCK_CHECK):
            SR.retire(c, X.ANA, SR.STUCK_CHECK)
        blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
        TR.relate(c, X.ANA, blocked, blocker, "depends_on")
        blocked_since(c, blocked, 180)
        if how == "done":
            ended(c, blocker)
        elif how == "unrelate":
            TR.relate(c, X.ANA, blocked, blocker, "depends_on", remove=True)
        else:
            assert task_delete.delete_tasks(c, [blocker], apply=True, actor=X.ANA, keep_work=True)["applied"]
        X.ran(c, blocked, B)
    assert T.monitor_sweep(company, later(1), engine=None)["acted"] == 1
    with company.read() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor_action')='wake_owner'",
                (B,),
            ).fetchone()[0]
            == 1
        )


def test_a_blocker_restored_from_the_trash_does_not_block_again(c):
    """Review 2: the dependents were released (and told) when the blocker was deleted; restoring it changes nothing
    for them."""
    from backend import task_delete

    build(c)
    blocker, blocked = task(c, "Part 1"), task(c, "Part 2")
    TR.relate(c, X.ANA, blocked, blocker, "depends_on")
    assert task_delete.delete_tasks(c, [blocker], apply=True, actor=X.ANA, keep_work=True)["applied"]
    told = bodies(c, blocked)
    task_delete.restore_tasks(c, [blocker], actor=X.ANA)
    assert E.task(c, blocker) and not D.blocked(c, blocked)
    assert bodies(c, blocked) == told


# ----------------------------------------------------------------------------- until released
def test_until_released_stays_blocked_after_done_and_wakes_once_when_production_runs_its_release(c):
    """The spec's acceptance: a Validate task that depends on its Engineering task until released stays blocked when
    that task is Done; when production runs a release holding its merged PRs, its owner is woken once. Nov 13: 45 tasks
    were snoozed to a guessed release date instead."""
    build(c)
    work, check = task(c, "Growth synced sources"), task(c, "Validate growth synced sources")
    merged_pr(c, work, 7, "m7")
    D.on_release(c, "0.6.0-rc.8", APP)  # production runs rc.8
    assert TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    assert TR.grouped(c, [check])[check]["depends_on"][0]["until"] == "released"
    assert TR.readback(c, check, work, "depends_on")[0].endswith("until it is released")
    ended(c, work)
    assert D.blocked(c, check) and bodies(c, check) == []
    (wait,) = W.waiting_on(c, check)
    assert (wait.state, wait.line) == (
        W.TASKS,
        "Blocked by Growth synced sources, done, until production runs its release",
    )
    assert W.turn(c, E.task(c, check)) is None
    # rc.9 is cut with the merge, but production still runs rc.8: nothing.
    published(c, "v0.6.0-rc.9", "m7")
    assert D.on_release(c, "0.6.0-rc.8", APP) == [] and D.blocked(c, check)
    # Production runs rc.10 (after rc.9, not before it as text would sort): it holds the merge. Woken once.
    assert D.on_release(c, "0.6.0-rc.10", "Acme/App") == [check]
    assert not D.blocked(c, check)
    (body,) = bodies(c, check)
    assert f"{ref(c, work)} is in production: it runs 0.6.0-rc.10" in body
    assert D.on_release(c, "0.6.0-rc.11", APP) == [] and len(bodies(c, check)) == 1


def test_a_task_held_after_done_until_released_counts_as_blocked_everywhere_a_snooze_does(c):
    """BLOCKED is the filter beside every open-snooze filter (never-stuck, Health, stage picks, turns): a Validate task
    held past its Engineering task's Done must match it, or it is reported as stuck while it waits for a release."""
    build(c)
    work, check, free = task(c, "Part 1"), task(c, "Validate part 1"), task(c, "Something else")
    merged_pr(c, work, 7, "m7")
    D.on_release(c, "1.1.0", APP)
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work)
    matched = {str(r[0]) for r in c.execute(f"SELECT t.id FROM tasks t WHERE {D.BLOCKED % 't'}")}
    assert check in matched and free not in matched


def test_a_done_task_whose_release_was_never_read_is_read_again_and_its_dependent_woken(company):
    """Review 1 of #3660, Probe A: the Engineering task reached Done (moved by hand, or Release pushed past) before any
    release holding its merge was read. Nothing read its releases again once it was Done, so the Validate task stayed
    blocked for good and nobody was told. The background re-read now reads them while a dependency waits; the moment it
    finds the merge in the release production runs, the owner is woken once."""
    from backend.item_sources import github as G
    from backend.tests.helpers.fake_github import FakeGitHub

    gh = FakeGitHub()
    with company.transaction() as c:
        build(c)
        work, check = task(c, "Part 1"), task(c, "Validate part 1")
        merged_pr(c, work, 7, "m7")
        D.on_release(c, "1.1.0", APP)
        TR.relate(c, X.ANA, check, work, "depends_on", until="released")
        ended(c, work)
        assert D.blocked(c, check)
    gh.history[APP] = ["m7"]
    gh.publish(APP, "v1.2.0")
    G._refresh_releases(company, gh, H.now())
    with company.transaction() as c:
        assert G.release_of(c, APP, "m7", prereleases=True)["tag"] == "v1.2.0"
        assert D.blocked(c, check) and bodies(c, check) == []  # read, but production still runs 1.1.0
        assert D.on_release(c, "1.2.0", APP) == [check]
        assert len(bodies(c, check)) == 1


def test_a_release_read_after_start_up_that_production_already_runs_wakes_the_dependent_then(company):
    """Production started on 1.2.0 before Tico read that 1.2.0 holds the merge: the read itself releases the task,
    not the next start-up."""
    from backend.item_sources import github as G
    from backend.tests.helpers.fake_github import FakeGitHub

    gh = FakeGitHub()
    with company.transaction() as c:
        build(c)
        work, check = task(c, "Part 1"), task(c, "Validate part 1")
        merged_pr(c, work, 7, "m7")
        D.on_release(c, "1.2.0", APP)
        TR.relate(c, X.ANA, check, work, "depends_on", until="released")
        ended(c, work)
        assert D.blocked(c, check)
    gh.history[APP] = ["m7"]
    gh.publish(APP, "v1.2.0")
    G._refresh_releases(company, gh, H.now())
    with company.transaction() as c:
        assert not D.blocked(c, check)
        (body,) = bodies(c, check)
        assert f"{ref(c, work)} is in production: it runs 1.2.0" in body


def test_until_released_reads_the_release_repo_the_engineering_release_stage_names(c):
    """The Release stage's In a release may read another repository's releases (`release_repo`), and production's
    release comes from there: the merge is looked for where Release found it, not in the PR's own repository."""
    from backend.item_sources import github as G

    shipped = "acme/app-releases"
    build(c, release={"release_repo": shipped})
    work, check = task(c, "Part 1"), task(c, "Validate part 1")
    merged_pr(c, work, 7, "m7")
    D.on_release(c, "1.1.0", shipped)
    E.move(c, work, "Release", X.ANA, "Merged")
    published(c, "v1.2.0", "m7", repo=shipped)
    G.saw_releases(c, shipped, G.version_now())
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work)
    assert D.blocked(c, check)
    assert D.on_release(c, "1.2.0", shipped) == [check]


def test_until_released_waits_for_every_merged_pr_of_the_task(c):
    build(c)
    work, check = task(c, "Part 1"), task(c, "Validate part 1")
    merged_pr(c, work, 7, "m7")
    merged_pr(c, work, 8, "m8")
    merged_pr(c, work, 9, "o9", repo="acme/other")  # another product's code: this server never runs it
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work)
    published(c, "v1.2.0", "m7")
    assert D.on_release(c, "1.2.0", APP) == []
    published(c, "v1.3.0", "m8")
    assert D.on_release(c, "1.3.0", APP) == [check]


def test_until_released_on_a_task_production_already_runs_comes_off_when_it_is_done(c):
    """Production may run the release before the Engineering task reaches Done: Done then releases at once."""
    build(c)
    work, check = task(c, "Part 1"), task(c, "Validate part 1")
    merged_pr(c, work, 7, "m7")
    published(c, "v1.2.0", "m7")
    D.on_release(c, "1.2.0", APP)
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work)
    assert not D.blocked(c, check)
    (body,) = bodies(c, check)
    assert f"{ref(c, work)} is in production: it runs 1.2.0" in body


@pytest.mark.parametrize("how", ["closed", "nothing merged"])
def test_until_released_ends_with_the_task_when_there_is_no_release_to_wait_for(c, how):
    build(c)
    work, check = task(c, "Part 1"), task(c, "Validate part 1")
    D.on_release(c, "1.2.0", APP)
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work, E.CLOSED if how == "closed" else E.DONE)
    assert not D.blocked(c, check)
    (body,) = bodies(c, check)
    assert (f"{ref(c, work)} was closed without doing it" if how == "closed" else f"{ref(c, work)} is done") in body


def test_a_validate_task_may_depend_on_a_done_task_until_released_but_not_on_one_in_production(c):
    """A Validate task reaches Validate when its Engineering task is Done, so that is when it is related."""
    build(c)
    work, check, late = task(c, "Part 1"), task(c, "Validate part 1"), task(c, "Validate again")
    merged_pr(c, work, 7, "m7")
    D.on_release(c, "1.1.0", APP)
    ended(c, work)
    # Plain depends_on an already-done task is an already-met no-op.
    assert TR.relate(c, X.ANA, check, work, "depends_on") is False
    assert not D.blocked(c, check)
    assert TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    assert D.blocked(c, check)
    published(c, "v1.2.0", "m7")
    assert D.on_release(c, "1.2.0", APP) == [check]
    # Once already in production, until="released" is also an already-met no-op.
    assert TR.relate(c, X.ANA, late, work, "depends_on", until="released") is False
    assert not D.blocked(c, late)
    assert "already in production" in TR.readback(c, late, work, "depends_on", changed=False, until="released")[0]


def test_until_released_on_another_products_task_is_refused_with_why(c):
    """Review 1 of #3660, Probe B: a task whose PRs merged into another product's repository never reaches the release
    this server runs. Until released cannot wait for it, and the refusal says so instead of "in production already"."""
    build(c)
    work, check = task(c, "Lights part 1"), task(c, "Validate lights part 1")
    merged_pr(c, work, 7, "l7", repo="acme/lights")
    D.on_release(c, "1.1.0", APP)
    ended(c, work)
    with pytest.raises(H.Refused, match=f"merged nothing into {APP}, whose release this server runs") as refused:
        TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    assert "in production" not in str(refused.value)


def test_a_held_dependency_on_a_done_task_cannot_be_written_plain_again(c):
    """Writing it again without --until would leave a plain dependency on a Done task: a row that blocks nothing and is
    never taken off. It is refused, as a new plain dependency on a Done task is."""
    build(c)
    work, check = task(c, "Part 1"), task(c, "Validate part 1")
    merged_pr(c, work, 7, "m7")
    D.on_release(c, "1.1.0", APP)
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work)
    with pytest.raises(H.Refused, match="has ended"):
        TR.relate(c, X.ANA, check, work, "depends_on")
    assert TR.until_of(c, check, work, "depends_on") == "released" and D.blocked(c, check)


def test_until_is_only_released_and_only_on_a_dependency(c):
    build(c)
    one, two = task(c, "Part 1"), task(c, "Part 2")
    with pytest.raises(H.Refused, match="Only a depends_on"):
        TR.relate(c, X.ANA, two, one, "follow_up", until="released")
    with pytest.raises(H.Refused, match="Only a depends_on"):
        TR.relate(c, X.ANA, two, one, "depends_on", until="merged")
    # A plain dependency written again until released holds until released; written plain again, it no longer does.
    TR.relate(c, X.ANA, two, one, "depends_on")
    assert TR.relate(c, X.ANA, two, one, "depends_on", until="released")
    assert TR.until_of(c, two, one, "depends_on") == "released"
    assert not TR.relate(c, X.ANA, two, one, "depends_on", until="released")
    assert TR.relate(c, X.ANA, two, one, "depends_on")
    assert TR.until_of(c, two, one, "depends_on") is None


def test_a_dependency_that_comes_off_because_nothing_merged_here_never_says_in_production(c):
    """Review 2: a server with no release manifest counts every repository, so the dependency holds; once it runs one
    (or a Release stage's release repo changes), the task merged nothing there. It comes off, and its owner is told
    that, not "is in production"."""
    build(c)
    work, check = task(c, "Lights firmware"), task(c, "Validate lights firmware")
    merged_pr(c, work, 7, "m7", repo="acme/lights")
    D.on_release(c, "1.1.0", "")
    TR.relate(c, X.ANA, check, work, "depends_on", until="released")
    ended(c, work)
    assert D.blocked(c, check)
    assert D.on_release(c, "1.2.0", APP) == [check]
    (body,) = bodies(c, check)
    assert "in production" not in body and f"{ref(c, work)} is done" in body and f"merged nothing into {APP}" in body


def _dev_board(c):
    """A Dev-like pipeline: Build -> Rejected (side) -> Bot QA -> Human QA -> Release hold (side) -> Release ready ->
    Candidate. Bot QA and Human QA unblock when a same-pipeline blocker reaches Bot QA; Release ready unblocks when it
    reaches Release ready."""
    X.bot(c, "builder")
    X.bot(c, "qa")
    X.bot(c, "releaser")
    return X.pipeline(
        c,
        "dev",
        "Dev",
        stages=(
            {"name": "Build", "owner": B, "requirements": [{"kind": "owner_done"}]},
            {"name": "Rejected", "owner": B, "side": True, "by_hand": True},
            {
                "name": "Bot QA",
                "owner": "bot:qa",
                "unblock_when_blocker_at": "Bot QA",
                "requirements": [{"kind": "owner_done"}],
            },
            {
                "name": "Human QA",
                "owner": X.ANA,
                "unblock_when_blocker_at": "Bot QA",
                "requirements": [{"kind": "owner_done"}],
            },
            {"name": "Release hold", "owner": "bot:releaser", "side": True, "by_hand": True},
            {
                "name": "Release ready",
                "owner": "bot:releaser",
                "by_hand": True,
                "unblock_when_blocker_at": "Release ready",
            },
            {"name": "Candidate", "owner": "bot:releaser", "by_hand": True},
        ),
    )


def test_stage_blocker_threshold_unblocks_qa_and_reblocks_at_release_ready(c):
    _dev_board(c)
    backend = X.new_task(c, X.ANA, "Upsell backend", "dev")["id"]
    frontend = X.new_task(c, X.ANA, "Upsell frontend", "dev")["id"]
    E.move(c, frontend, "Bot QA", X.ANA, "Ready for QA")
    assert TR.relate(c, X.ANA, frontend, backend, "depends_on")

    # Blocker still in Build: frontend stays blocked in Bot QA.
    assert D.blocked(c, frontend)
    assert W.turn(c, E.task(c, frontend)) is None
    assert c.execute(f"SELECT 1 FROM tasks t WHERE t.id=? AND {D.BLOCKED % 't'}", (frontend,)).fetchone() is not None

    # Blocker enters Bot QA: frontend unblocks immediately and QA is woken once.
    X.settled(c)
    E.move(c, backend, "Bot QA", X.ANA, "On sandbox3")
    assert not D.blocked(c, frontend)
    assert W.turn(c, E.task(c, frontend)) == "bot:qa"
    assert c.execute(f"SELECT 1 FROM tasks t WHERE t.id=? AND {D.BLOCKED % 't'}", (frontend,)).fetchone() is None
    (body,) = bodies(c, frontend)
    assert f"{ref(c, backend)} reached Bot QA" in body

    # Blocker moves onward to Human QA while frontend is still in Bot QA: no duplicate wake.
    E.move(c, backend, "Human QA", X.ANA, "Bot QA passed")
    assert len(bodies(c, frontend)) == 1 and not D.blocked(c, frontend)

    # Blocker bounces to Rejected (side stage): frontend re-blocks automatically.
    E.move(c, backend, "Rejected", X.ANA, "Regression")
    assert D.blocked(c, frontend) and W.turn(c, E.task(c, frontend)) is None

    # Blocker returns to Bot QA: frontend unblocks and wakes QA again.
    E.move(c, backend, "Bot QA", X.ANA, "Fixed on sandbox3")
    assert not D.blocked(c, frontend) and W.turn(c, E.task(c, frontend)) == "bot:qa"
    assert len(bodies(c, frontend)) == 2

    # Frontend passes Bot QA -> Human QA (still unblocked) -> Release ready (re-blocks while backend is in Bot QA).
    X.say_done(c, E.task(c, frontend))
    assert E.advance(c, frontend)["stage"]["name"] == "Human QA"
    assert not D.blocked(c, frontend)
    X.say_done(c, E.task(c, frontend))
    assert E.advance(c, frontend)["stage"]["name"] == "Release ready"
    assert D.blocked(c, frontend) and W.turn(c, E.task(c, frontend)) is None

    # Backend moves to Release ready: frontend unblocks in Release ready.
    E.move(c, backend, "Release ready", X.ANA, "Ready to cut")
    assert not D.blocked(c, frontend)

    # Backend pulled to Release hold (side stage): frontend re-blocks again.
    E.move(c, backend, "Release hold", X.ANA, "Hold back")
    assert D.blocked(c, frontend)

    # Cross-pipeline blocker never clears via a same-pipeline threshold.
    other = X.new_task(c, X.ANA, "Unrelated general task", "general")["id"]
    E.move(c, backend, "Release ready", X.ANA, "Back in cut")
    assert not D.blocked(c, frontend)
    TR.relate(c, X.ANA, frontend, other, "depends_on")
    assert D.blocked(c, frontend)


def test_saving_stage_blocker_threshold_releases_already_waiting_tasks(c):
    from backend import pipeline_settings as PS

    _dev_board(c)
    # Remove threshold from Bot QA first, put both tasks in Bot QA with frontend blocked by backend.
    rec = PS.read(c, "dev")
    assert rec is not None
    for stage in rec["stages"]:
        stage["unblock_when_blocker_at"] = None
    PS.save(c, X.ANA, rec)

    backend = X.new_task(c, X.ANA, "Backend PR", "dev")["id"]
    frontend = X.new_task(c, X.ANA, "Frontend PR", "dev")["id"]
    E.move(c, backend, "Bot QA", X.ANA, "On sandbox3")
    E.move(c, frontend, "Bot QA", X.ANA, "Ready for QA")
    TR.relate(c, X.ANA, frontend, backend, "depends_on")
    assert D.blocked(c, frontend) and W.turn(c, E.task(c, frontend)) is None

    # Saving unblock_when_blocker_at on Bot QA immediately unblocks and wakes QA on frontend.
    X.settled(c)
    rec = PS.read(c, "dev")
    assert rec is not None
    for stage in rec["stages"]:
        if stage["name"] == "Bot QA":
            stage["unblock_when_blocker_at"] = stage["id"]
    PS.save(c, X.ANA, rec)
    assert not D.blocked(c, frontend)
    assert W.turn(c, E.task(c, frontend)) == "bot:qa"
    assert len(bodies(c, frontend)) == 1
