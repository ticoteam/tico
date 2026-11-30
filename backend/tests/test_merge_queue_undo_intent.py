"""An old visit's undo never takes out a PR that an open visit still wants queued (SM-02, docs/dev/pipelines-v3.md
Merge). The undo is moot while an open visit (the task's next one, or another task's on the same PR) wants the PR
queued at the same head; one that reached GitHub anyway owes that visit's queue again. A PR GitHub removed for
failed checks still waits for an explicit queue-again, and a merged PR stays merged.

Each schedule below drives the real task moves and the Heartbeat's source-action step (`MQ.run`) against the in-memory
GitHub; a GitHub call held open on a thread stands for a slow GitHub answer."""

import threading

from backend import task_engine as E
from backend.task_delete import delete_tasks
from backend.item_sources import github as MQ
from backend.tests.helpers import engine as X
from backend.tests.helpers.fake_github import FakeGitHub, GitHubError
from backend.tests.helpers.github_facts_merge_queue import REPO, RM, in_merge, later, new, seen, stage


def held(gh, call):
    """Hold the next `call` to GitHub open until `release` is set: it is out when `out` is set. Later calls go
    through at once."""
    real = getattr(gh, call)
    out, release = threading.Event(), threading.Event()

    def slow(*args):
        setattr(gh, call, real)
        out.set()
        assert release.wait(15)
        return real(*args)

    setattr(gh, call, slow)
    return out, release


def in_background(store, gh):
    thread = threading.Thread(target=MQ.run, args=(store, gh))
    thread.start()
    return thread


def finish(thread, release):
    release.set()
    thread.join(15)
    assert not thread.is_alive()


def current(c, task_id):
    """The open visit's queue actions and the task's actions still owed."""
    visit = E.task(c, task_id)["visit"]["id"]
    acts = [(e["kind"], e["state"]) for e in MQ.effects(c, visit)]
    owed = [
        r[0]
        for r in c.execute(
            "SELECT e.kind FROM effects e JOIN visits v ON v.id = e.visit_id WHERE v.task_id=? AND e.state='owed'",
            (task_id,),
        )
    ]
    return acts, owed


def queue_calls(gh):
    return [call[0] for call in gh.calls if call[0] in ("enqueue", "dequeue")]


def undo_states(c, task_id):
    return [
        r[0]
        for r in c.execute(
            "SELECT e.state FROM effects e JOIN visits v ON v.id = e.visit_id WHERE v.task_id=? AND e.kind='undo' "
            "ORDER BY e.created_at, e.rowid",
            (task_id,),
        )
    ]


def back_and_forward(c, task_id):
    E.move(c, task_id, "Build", X.ANA, "Review again")
    E.move(c, task_id, "next", X.ANA)


def close_and_reopen(c, task_id):
    E.move(c, task_id, E.CLOSED, X.ANA, "Not now", E.task(c, task_id)["version"])
    E.move(c, task_id, E.REOPEN, X.ANA, "Try again", E.task(c, task_id)["version"])
    E.move(c, task_id, "next", X.ANA)


def test_back_and_forward_while_the_queue_call_is_out_leaves_the_pr_queued(company):
    """Merge -> Build -> Merge while the first visit's enqueue is out: it succeeds after its visit left, which owes an
    undo; the new visit wants the same PR at the same head, so that undo is moot and GitHub is never asked to dequeue."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    out, release = held(gh, "enqueue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        back_and_forward(c, task_id)
    finish(thread, release)
    MQ.run(company, gh)
    with company.read() as c:
        assert stage(c, task_id) == "Merge"
        assert current(c, task_id) == ([("act", "done")], [])
        assert undo_states(c, task_id) == ["moot"]
        assert MQ.pr(c, REPO, 1)["queue_state"] == "queued"
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert "dequeue" not in queue_calls(gh)


def test_close_and_reopen_while_the_queue_call_is_out_leaves_the_pr_queued(company):
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    out, release = held(gh, "enqueue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        close_and_reopen(c, task_id)
        assert stage(c, task_id) == "Merge"
    finish(thread, release)
    MQ.run(company, gh)
    with company.read() as c:
        assert current(c, task_id) == ([("act", "done")], [])
        assert undo_states(c, task_id) == ["moot"]
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert "dequeue" not in queue_calls(gh)


def test_one_task_leaving_merge_keeps_the_pr_another_task_on_merge_queued(company):
    """Two tasks link one PR and both reach Merge; one is sent back. Its undo is moot: the other task still wants the
    PR queued at that head, and its `tico/merge-ok` stays success."""
    gh = FakeGitHub()
    with company.transaction() as c:
        first = in_merge(c, gh, 1)
        second = new(c, 1)
        seen(c, gh, 1)
        assert stage(c, second) == "Merge"
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, first, "Build", X.ANA, "Review again")
    MQ.run(company, gh)
    head = gh.prs[(REPO, 1)]["head_sha"]
    with company.read() as c:
        assert undo_states(c, first) == ["moot"]
        assert current(c, second) == ([("act", "done")], [])
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert "dequeue" not in queue_calls(gh)
    assert gh.merge_ok[(REPO, head)][-1][0] is True


def test_an_undo_already_out_when_the_new_visit_queues_owes_the_queue_again(company):
    """The old visit's dequeue is out; the task comes back to Merge and another pass queues the PR before that dequeue
    lands. The dequeue took out what the new visit wants, so its queue is owed again and the next pass restores it."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
    out, release = held(gh, "dequeue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        E.move(c, task_id, "next", X.ANA)
    MQ.run(company, gh)  # the new visit's queue goes out while the old dequeue is still out
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    finish(thread, release)
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"  # the old dequeue landed
    with company.read() as c:
        assert current(c, task_id) == ([("act", "owed")], ["act"])
    MQ.run(company, gh)
    with company.read() as c:
        assert current(c, task_id) == ([("act", "done")], [])
        assert MQ.pr(c, REPO, 1)["queue_state"] == "queued"
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    # the second pass dequeues too (the new queue was only owed then), and the held dequeue lands after it queued
    assert queue_calls(gh) == ["enqueue", "dequeue", "enqueue", "dequeue", "enqueue"]


def test_an_old_undo_at_another_head_runs_and_the_new_head_is_queued_again(company):
    """A new commit while the task is back in Build: the old visit's undo is pinned to the old head, so it is carried
    out (failure on the old head), and when its dequeue lands after the new head was queued, the new head is owed its
    queue again. Success ends on the new head."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    old_head = gh.prs[(REPO, 1)]["head_sha"]
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
    out, release = held(gh, "dequeue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
        assert stage(c, task_id) == "Merge"
    MQ.run(company, gh)
    finish(thread, release)
    MQ.run(company, gh)
    with company.read() as c:
        assert current(c, task_id) == ([("act", "done")], [])
        assert undo_states(c, task_id) == ["done"]
        assert [e["pinned"] for e in MQ.effects(c, E.task(c, task_id)["visit"]["id"])] == [new_head]
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert gh.merge_ok[(REPO, old_head)][-1][0] is False
    assert gh.merge_ok[(REPO, new_head)][-1][0] is True


def test_a_pr_github_removed_for_failed_checks_waits_for_an_explicit_queue_again(company):
    """GitHub took the PR out for failed checks. One of two tasks on it goes back: its undo is moot, the other's queue is
    not owed again by itself, and only `tico task queue` puts it back."""
    gh = FakeGitHub()
    with company.transaction() as c:
        first = in_merge(c, gh, 1)
        second = new(c, 1)
        seen(c, gh, 1)
    MQ.run(company, gh)
    gh.drop(REPO, 1, "The merge group's checks failed", check="e2e", url="https://ci.example/run/9")
    MQ.refresh(company, gh, later(10))
    with company.transaction() as c:
        E.move(c, first, "Build", X.ANA, "Review again")
    MQ.run(company, gh)
    with company.read() as c:
        assert undo_states(c, first) == ["moot"]
        assert current(c, second) == ([("act", "done")], [])
    assert gh.prs[(REPO, 1)]["queue_state"] == "removed"
    assert queue_calls(gh) == ["enqueue", "enqueue"]
    with company.transaction() as c:
        MQ.requeue(c, second, RM, seen_version=E.task(c, second)["version"])
    MQ.run(company, gh)
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"


def test_a_pr_github_merged_stays_merged(company):
    """The enqueue is out across back and forward, and GitHub merges the PR before the next pass: the task moves on,
    the old undo's dequeue finds it merged, and nothing queues it again."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    out, release = held(gh, "enqueue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        back_and_forward(c, task_id)
    finish(thread, release)
    gh.merge(REPO, 1)
    with company.transaction() as c:
        seen(c, gh, 1)
    MQ.run(company, gh)
    with company.read() as c:
        assert stage(c, task_id) == "Release"
        assert MQ.pr(c, REPO, 1)["state"] == "merged"
        assert [r[0] for r in c.execute("SELECT kind FROM effects WHERE state='owed'")] == []
    assert gh.prs[(REPO, 1)]["state"] == "merged"
    assert queue_calls(gh) == ["enqueue", "dequeue"]


def test_an_undo_is_not_skipped_for_a_queue_that_is_only_owed(company):
    """Back and forward: the old visit's undo is not moot against the new visit's queue while that queue is only owed.
    The new queue's call fails once, and the task goes back before its retry: that owed queue is mooted unrun (no undo
    of its own), so the old undo must already have taken the PR out."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        back_and_forward(c, task_id)
    gh.fail_next("ready")  # the new visit's first call fails: tried again later
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
    MQ.run(company, gh)
    with company.read() as c:
        assert stage(c, task_id) == "Build"
        assert [r[0] for r in c.execute("SELECT kind FROM effects WHERE state='owed'")] == []
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"


def test_an_old_undo_retried_after_a_new_head_was_queued_still_runs(company):
    """The old visit's undo is pinned to the old head: a new visit that queued a newer head does not make it moot. Its
    dequeue fails once, the new head is queued meanwhile, and the retried undo still posts failure on the old head;
    the new head ends queued with success."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    old_head = gh.prs[(REPO, 1)]["head_sha"]
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
    gh.fail_next("dequeue")  # the old undo fails once; the new head's queue is done meanwhile
    MQ.run(company, gh)
    MQ.run(company, gh, later(10))
    MQ.run(company, gh, later(20))
    with company.read() as c:
        assert undo_states(c, task_id) == ["done"]
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert gh.merge_ok[(REPO, old_head)][-1][0] is False
    assert gh.merge_ok[(REPO, new_head)][-1][0] is True


def test_an_owed_queue_mooted_while_an_earlier_call_is_out_is_never_carried_out(company):
    """FV-14 bug 2a. The Heartbeat reads a batch of owed actions, then calls GitHub for each one. The task leaves Merge
    while the first PR's enqueue is out, which moots the second PR's queue, still owed. That queue is read again
    before its call: it is moot now, so GitHub is never asked to queue it and no `tico/merge-ok` success is posted."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1, 2)
    out, release = held(gh, "enqueue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
    finish(thread, release)
    second = gh.prs[(REPO, 2)]["head_sha"]
    assert [call[2] for call in gh.calls if call[0] == "enqueue"] == [1]
    assert gh.merge_ok_on(REPO, second) is None
    assert gh.prs[(REPO, 2)]["queue_state"] != "queued"


def test_an_owed_queue_whose_visit_closed_without_an_undo_is_settled_not_left_owed(company):
    """FV-14 bug 2a, review. A visit can close with its queue still owed and no undo owed for it (a move on to Done
    runs no undo). The re-check before the call must settle that queue as moot: left owed, it would come back in
    every batch, and fifty of them would crowd out every other action."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
        c.execute("UPDATE visits SET left_at=entered_at, how='met' WHERE task_id=? AND left_at IS NULL", (task_id,))
    MQ.run(company, gh)
    with company.read() as c:
        states = [
            r[0]
            for r in c.execute(
                "SELECT e.state FROM effects e JOIN visits v ON v.id = e.visit_id WHERE v.task_id=? AND e.kind='act'",
                (task_id,),
            )
        ]
    assert states == ["moot"]
    assert queue_calls(gh) == []


def due_now(company):
    """Every owed action is due now: a failed call's retry wait has passed."""
    with company.transaction() as c:
        c.execute("UPDATE effects SET next_try_at=NULL WHERE state='owed'")


def test_a_failed_post_after_the_dequeue_still_queues_what_the_open_visit_wants(company):
    """FV-14 bug 4. The task goes back and comes again with a new head, and the new visit's queue runs before the old
    visit's undo (the undo's first call failed). The undo's dequeue then takes the new head out and GitHub fails the
    failure post (a 5xx): the call is tried again, and the retry's dequeue finds the PR already out (`absent`). The PR
    must not be left out of the queue with the task on Merge: the undo posts first now, and a retry that finds it
    absent still owes the open visit's queue again."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
        assert stage(c, task_id) == "Merge"
    gh.fail_next("dequeue")
    MQ.run(company, gh)  # the undo's call fails; the new visit's queue runs
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    gh.fail_next("post_check")
    for _ in range(3):
        due_now(company)
        MQ.run(company, gh)
    with company.read() as c:
        assert stage(c, task_id) == "Merge"
        assert undo_states(c, task_id) == ["done"]
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert gh.merge_ok_on(REPO, new_head) is True


def test_deleting_a_task_on_merge_takes_its_pr_out_of_the_queue(company):
    """FV-14 bug 1. A task on Merge whose PR is queued is deleted. The delete used to remove its visit's actions with
    the visit, so nothing took the PR out: it stayed queued with Tico's `tico/merge-ok` success and merged into main.
    The delete owes the undo as a close does, and the Heartbeat carries it out: the PR leaves the queue, its check fails,
    and a merge group GitHub builds in between is failed, not passed as nobody's PR."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    head = gh.prs[(REPO, 1)]["head_sha"]
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued" and gh.merge_ok_on(REPO, head) is True
    with company.transaction() as c:
        assert delete_tasks(c, [task_id], apply=True, actor=X.ANA, keep_work=True)["applied"] is True
    group = gh.group(REPO, 1)
    assert MQ.answer_merge_group(company, gh, group)["ok"] is False
    MQ.run(company, gh)
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"
    assert gh.merge_ok_on(REPO, head) is False
    with company.read() as c:
        assert c.execute("SELECT count(*) FROM effects WHERE state='owed'").fetchone()[0] == 0


def test_deleting_a_task_while_its_queue_call_is_out_still_takes_the_pr_out(company):
    """FV-14 bug 1, the in-flight window. The task is deleted while GitHub is queuing its PR: the enqueue lands after
    the delete, which owes its undo then (`source_actions._record`). That undo must still be carried out, so the
    deleted task's visit stays, ended, while it has actions."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    head = gh.prs[(REPO, 1)]["head_sha"]
    out, release = held(gh, "enqueue")
    thread = in_background(company, gh)
    assert out.wait(10)
    with company.transaction() as c:
        assert delete_tasks(c, [task_id], apply=True, actor=X.ANA, keep_work=True)["applied"] is True
    finish(thread, release)
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    MQ.run(company, gh)
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"
    assert gh.merge_ok_on(REPO, head) is False


def test_a_task_deleted_on_merge_and_restored_has_one_open_visit_and_its_pr_leaves_the_queue(company):
    """The visit a delete keeps for its undo is ended: a restore opens one new visit beside it (where `restore` places
    it), and the old visit's undo still takes the PR out of the queue."""
    from backend.task_delete import restore_tasks

    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        delete_tasks(c, [task_id], apply=True, actor=X.ANA, keep_work=True)
        restore_tasks(c, [task_id], actor=X.ANA)
        assert E.task(c, task_id)["status"] == "open"
        opened = c.execute("SELECT count(*) FROM visits WHERE task_id=? AND left_at IS NULL", (task_id,)).fetchone()
        assert opened[0] == 1
    MQ.run(company, gh)
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"


def lost_dequeue(gh):
    """The next dequeue reaches GitHub, which takes the PR out, and then fails (a 5xx after it acted)."""
    real = gh.dequeue

    def lost(*args):
        gh.dequeue = real
        real(*args)
        raise GitHubError("Bad gateway")

    gh.dequeue = lost


def test_an_undo_given_up_after_its_dequeue_landed_still_queues_what_the_open_visit_wants(company):
    """Found by formal/MergeQueueSourceActions.tla (NoStrandedActiveVisit). The old visit's undo fails three times;
    the last time GitHub took the PR out before the 5xx. The undo is given up, and `gave_up` owes the open visit's
    queue again, so the PR does not stay out of the queue with the task on Merge."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
    gh.fail_next("dequeue")
    MQ.run(company, gh)  # the undo's first try fails; the new visit's queue runs
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    gh.fail_next("dequeue")
    due_now(company)
    MQ.run(company, gh)
    lost_dequeue(gh)
    due_now(company)
    MQ.run(company, gh)
    with company.read() as c:
        assert undo_states(c, task_id) == ["failed"]
    MQ.run(company, gh)
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert gh.merge_ok_on(REPO, new_head) is True


def test_an_undo_whose_dequeue_landed_and_whose_later_tries_fail_first_still_queues_what_the_open_visit_wants(company):
    """Found by formal/MergeQueueSourceActions.tla (NoStrandedActiveVisit). The undo's dequeue lands and its answer is
    lost; its two later tries fail at the failure post, before any dequeue. That the dequeue was called stays on the
    undo's error, so giving it up still owes the open visit's queue again."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
    gh.fail_next("dequeue")
    MQ.run(company, gh)  # the undo's first try fails before GitHub acts; the new visit's queue runs
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    lost_dequeue(gh)
    due_now(company)
    MQ.run(company, gh)  # GitHub takes the PR out, then the answer is lost
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"
    gh.fail_next("post_check")
    due_now(company)
    MQ.run(company, gh)  # the last try fails at the post: given up
    with company.read() as c:
        assert undo_states(c, task_id) == ["failed"]
    due_now(company)
    MQ.run(company, gh)
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert gh.merge_ok_on(REPO, new_head) is True


def test_an_undo_given_up_before_any_dequeue_never_queues_a_pr_a_person_took_out(company):
    """FV-14 review. The old visit's undo fails at its first call, the failure post, every time. Meanwhile the open
    visit queues the new head and a person takes the PR out of the queue. When the undo is given up, Tico never called
    the dequeue, so the PR is out by the person's hand: it stays out until someone queues it (`removed`)."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
    gh.fail_next("post_check")
    MQ.run(company, gh)  # the undo's post fails; the new visit's queue runs
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    gh.prs[(REPO, 1)]["queue_state"] = "none"  # a person takes it out on GitHub
    for _ in range(2):
        gh.fail_next("post_check")
        due_now(company)
        MQ.run(company, gh)
    with company.read() as c:
        assert undo_states(c, task_id) == ["failed"]
    due_now(company)
    MQ.run(company, gh)
    assert [call[0] for call in gh.calls].count("enqueue") == 2  # the first head, then the new one: never again
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"


def test_a_task_deleted_after_its_queue_was_owed_again_takes_the_success_back(company):
    """FV-14 review. The old visit's undo takes the PR out after the open visit queued the new head, so that queue is
    owed again, its success still posted on the new head. The task is deleted before the queue runs again: mooting it
    must also owe its undo, which fails the success, rather than leave an untracked PR with Tico's green on its head
    (a person queuing it would then pass its merge group as nobody's)."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
    gh.fail_next("dequeue")
    MQ.run(company, gh)  # the undo's first try fails; the new visit's queue runs
    assert gh.merge_ok_on(REPO, new_head) is True
    due_now(company)
    MQ.run(company, gh)  # the undo takes the PR out: the open visit's queue is owed again
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"
    with company.transaction() as c:
        delete_tasks(c, [task_id], apply=True, actor=X.ANA, keep_work=True)
    due_now(company)
    MQ.run(company, gh)
    assert gh.merge_ok_on(REPO, new_head) is False
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"


def test_a_deleted_tasks_pr_whose_undo_was_given_up_fails_its_merge_group(company):
    """Found by formal/MergeQueueSourceActions.tla (NoMergeOfUnapprovedOrDeletedTask). The deleted task's undo fails
    for good and the PR stays queued. No open task links it any more, but Tico gave up taking it out: its merge group
    fails, rather than passing as nobody's PR."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        delete_tasks(c, [task_id], apply=True, actor=X.ANA, keep_work=True)
    for _ in range(3):
        gh.fail_next("post_check")
        due_now(company)
        MQ.run(company, gh)
    with company.read() as c:
        assert undo_states(c, task_id) == ["failed"]
    assert gh.prs[(REPO, 1)]["queue_state"] == "queued"
    assert MQ.answer_merge_group(company, gh, gh.group(REPO, 1))["ok"] is False


def test_a_queue_owed_again_whose_visit_closed_on_a_done_move_takes_the_success_back(company):
    """FV-14 review. As above, but the open visit closes on a move on to Done (which owes no undo) before its queue
    owed again runs. The re-check before the call moots that queue; its success still stands on the head Tico had
    queued, so mooting it must owe its undo too, or Tico's green outlives the dequeue."""
    gh = FakeGitHub()
    with company.transaction() as c:
        task_id = in_merge(c, gh, 1)
    MQ.run(company, gh)
    with company.transaction() as c:
        E.move(c, task_id, "Build", X.ANA, "Review again")
        new_head = gh.push(REPO, 1)
        gh.set_checks(REPO, new_head, "success")
        seen(c, gh, 1)
        if stage(c, task_id) != "Merge":
            E.move(c, task_id, "next", X.ANA)
    gh.fail_next("dequeue")
    MQ.run(company, gh)
    due_now(company)
    MQ.run(company, gh)  # the undo takes the PR out: the open visit's queue is owed again
    assert gh.merge_ok_on(REPO, new_head) is True
    with company.transaction() as c:
        c.execute("UPDATE visits SET left_at=?, how='met' WHERE task_id=? AND left_at IS NULL", (later(0), task_id))
    due_now(company)
    MQ.run(company, gh)
    MQ.run(company, gh)
    assert gh.merge_ok_on(REPO, new_head) is False
    assert gh.prs[(REPO, 1)]["queue_state"] == "none"
