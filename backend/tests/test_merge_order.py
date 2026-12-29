"""A task that merges after another one ("after #40", backend/merge_order.py). Drill B, Nov 12: B6 (#40) and B7 (#42)
changed the same line; the order "B6, then B7" lived on a side task, both were queued at once, both were ejected for a
conflict and B7 merged first. With the order on B7 itself, Merge holds B7 until B6 has merged, then queues it (or says
to rebase it onto B6). GitHub is backend/tests/helpers/fake_github.py."""

import pytest

from backend import merge_order as MO
from backend import never_stuck as NS
from backend import task_engine as E
from backend import task_relations as TR
from backend import task_requirements as R
from backend import waiting_on as W
from backend.item_sources import github as MQ
from backend.migrations import renames as _renames  # noqa: F401 - the migrations package loads its helpers first
from backend.store import H
from backend.task_delete import delete_tasks
from backend.tests.helpers import engine as X
from backend.tests.helpers.fake_github import FakeGitHub
from backend.tests.helpers.github_facts_merge_queue import (
    EM,
    REPO,
    RM,
    B,
    effects,
    engineering,
    later,
    new,
    seen,
    stage,
)


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


def refused(fn, rule):
    with pytest.raises(H.Refused) as raised:
        fn()
    assert raised.value.rule == rule, raised.value
    return raised.value.detail


def green(c, gh, number):
    """The PR opens with green checks: its task leaves Build for Merge."""
    gh.set_checks(REPO, gh.open_pr(REPO, number), "success")
    seen(c, gh, number)


def pair(c):
    """B6 with PR 1 and B7 with PR 2, B7 after B6, both in Build."""
    engineering(c)
    b6, b7 = new(c, 1), new(c, 2)
    TR.relate(c, X.ANA, b7, b6, "after")
    return b6, b7


def ref(c, task_id):
    return MO.ref(E.task(c, task_id))


def merged_line(c, task_id):
    row = E.task(c, task_id)
    s = next(s for s in R.standings(c, row) if s.requirement.get("condition") == "pr_merged")
    return (s.state, s.on, s.line)


def turn(c, task_id):
    return W.of(c, E.task(c, task_id))[0]


def test_a_later_task_builds_side_by_side_and_waits_in_merge_until_the_earlier_one_merges(company):
    """B7 reaches Merge while B6 is still in Build: nothing held it in Build, but Merge does not queue it. Its turn is
    B6's ("After #40: waits for it to merge"), nobody is woken for it, and `tico task show` says so. B6 merges: B7 is
    queued on the same pass and GitHub queues it."""
    gh = FakeGitHub()
    with company.transaction() as c:
        b6, b7 = pair(c)
        green(c, gh, 2)
        assert stage(c, b7) == "Merge" and stage(c, b6) == "Build"  # the order changes nothing before Merge
        assert effects(c, b7) == []
        wait = turn(c, b7)
        assert (wait.state, wait.who, wait.line) == (W.TASKS, b6, f"After {ref(c, b6)}: waits for it to merge")
        assert merged_line(c, b7) == (R.WAITING, "github", f"Not queued until {ref(c, b6)} merges")
        assert W.turn(c, E.task(c, b7)) is None
        assert [who for _, who in X.wakes(c, b7)] == [B]  # Build's only
        green(c, gh, 1)
        assert stage(c, b6) == "Merge" and effects(c, b6) == [("act", "owed")] and effects(c, b7) == []
    assert MQ.run(company, gh) == 1  # B6 alone
    assert [call[2] for call in gh.calls if call[0] == "enqueue"] == [1]
    gh.merge(REPO, 1)
    MQ.refresh(company, gh, later())
    with company.transaction() as c:
        assert stage(c, b6) == "Release"
        assert effects(c, b7) == [("act", "owed")]
        assert merged_line(c, b7) == (R.WAITING, "github", "Queuing the PR")
        assert [who for _, who in X.wakes(c, b7)] == [B]
    assert MQ.run(company, gh) == 1
    assert gh.prs[(REPO, 2)]["queue_state"] == "queued"


def test_a_task_waiting_on_its_order_is_not_late_and_wakes_nobody(c):
    """A timer on Merge on the bot's turn is an hour; B7 waits three on B6. It is nobody's turn, so the timer passes it
    by: nobody can move it."""
    gh = FakeGitHub()
    b6, b7 = pair(c)
    stage_id, pipeline_id = c.execute("SELECT id, pipeline_id FROM stages WHERE name='Merge'").fetchone()
    X.stage_timer(c, stage_id, "Merge", pipeline_id, 60)
    green(c, gh, 2)
    before = X.wakes(c, b7)  # the Builder's, in Build
    NS.check(c, later(180))
    NS.check(c, later(240))
    assert X.wakes(c, b7) == before and "stage_rule" not in X.events(c, b7)
    assert W.turn(c, E.task(c, b7)) is None


def test_a_conflict_after_the_earlier_task_merged_sends_it_back_to_rebase_onto_that_task(company):
    gh = FakeGitHub()
    with company.transaction() as c:
        b6, b7 = pair(c)
        green(c, gh, 1)
        green(c, gh, 2)
        b6_ref = ref(c, b6)
    MQ.run(company, gh)
    gh.merge(REPO, 1)
    gh.mergeable(REPO, 2, "CONFLICTING")  # B6's merge changed the same line
    MQ.refresh(company, gh, later())
    assert MQ.run(company, gh, later(1)) == 1
    with company.transaction() as c:
        assert effects(c, b7) == [("act", "failed")]
        (key,) = [key for key, _ in X.wakes(c, b7, RM) if ":queue_refused:" in key]
        body = c.execute("SELECT body FROM messages WHERE wake_key=?", (key,)).fetchone()[0]
        assert f"rebase it onto {b6_ref}" in body and "QA" in body


def test_an_earlier_task_with_one_closed_and_one_merged_pr_has_merged(company):
    """B6 opened PR 3, closed it unmerged and merged PR 1 instead: B6 has merged, so B7 is queued. Counting the closed
    PR would hold B7 forever."""
    gh = FakeGitHub()
    with company.transaction() as c:
        engineering(c)
        b6, b7 = new(c, 1, 3), new(c, 2)
        TR.relate(c, X.ANA, b7, b6, "after")
        gh.open_pr(REPO, 1)
        gh.open_pr(REPO, 3)
        gh.close(REPO, 3)
        seen(c, gh, 3)
        seen(c, gh, 1)
        green(c, gh, 2)
        assert MO.waits_for(c, b7)["id"] == b6 and effects(c, b7) == []  # PR 1 is still open
    gh.merge(REPO, 1)
    MQ.refresh(company, gh, later())
    with company.transaction() as c:
        assert MO.merged(c, E.task(c, b6)) and MO.waits_for(c, b7) is None
        assert effects(c, b7) == [("act", "owed")]


def test_an_earlier_task_closed_without_merging_ends_the_order_and_it_is_the_owner_s_turn_once(c):
    gh = FakeGitHub()
    b6, b7 = pair(c)
    green(c, gh, 2)
    b6_ref = ref(c, b6)
    E.move(c, b6, E.CLOSED, X.ANA, "Not needed after all")
    said = f"{b6_ref} closed without merging. Queue it, or send it back."
    assert merged_line(c, b7) == (R.NOT_MET, RM, said)
    assert effects(c, b7) == []  # Tico does not queue it by itself
    assert [k for k, _ in X.wakes(c, b7, RM) if ":after_closed:" in k] == [
        f"{b7}:{E.task(c, b7)['visit']['id']}:after_closed:{b6}"
    ]
    MO.release(c, b6, E.SYSTEM)  # read again: told once
    assert len([k for k, _ in X.wakes(c, b7, RM) if ":after_closed:" in k]) == 1
    # The Release Owner queues it.
    MQ.requeue(c, b7, RM, seen_version=E.task(c, b7)["version"])
    assert effects(c, b7) == [("act", "owed")]


@pytest.mark.parametrize("when", ["in_merge", "in_build"])
def test_an_earlier_task_deleted_without_merging_is_the_owner_s_to_judge_and_never_queues_it(c, when):
    """FV-14 bug 1. Deleting B6 removed the order with it, so B7 was no longer held and the next read of it (a PR
    webhook, entering Merge) queued it, as if B6 had merged. A deleted earlier task that never merged ends the order as
    one closed without merging does: Tico does not queue B7 by itself, and its owner is told once."""
    gh = FakeGitHub()
    b6, b7 = pair(c)
    if when == "in_merge":
        green(c, gh, 2)
    b6_ref = ref(c, b6)
    assert delete_tasks(c, [b6], apply=True, actor=X.ANA, keep_work=True)["applied"] is True
    if when == "in_build":
        green(c, gh, 2)
    assert stage(c, b7) == "Merge"
    MO.release_one(c, b7, E.SYSTEM)  # read again, as a PR webhook does
    seen(c, gh, 2)
    assert effects(c, b7) == []  # Tico does not queue it by itself
    said = f"{b6_ref} was deleted without merging. Queue it, or send it back."
    assert merged_line(c, b7) == (R.NOT_MET, RM, said)
    assert len([k for k, _ in X.wakes(c, b7, RM) if ":after_closed:" in k]) == 1
    MQ.requeue(c, b7, RM, seen_version=E.task(c, b7)["version"])
    assert effects(c, b7) == [("act", "owed")]


def test_a_bot_may_not_queue_a_held_task_and_a_person_may_with_history_saying_so(c):
    gh = FakeGitHub()
    b6, b7 = pair(c)
    green(c, gh, 2)
    for bot in (RM, EM):
        detail = refused(lambda: MQ.requeue(c, b7, bot, seen_version=E.task(c, b7)["version"]), "task_requirement")
        assert detail == MQ.HELD_FOR.format(earlier=ref(c, b6))
    assert effects(c, b7) == []
    MQ.requeue(c, b7, X.ANA)
    assert effects(c, b7) == [("act", "owed")]
    note = c.execute(
        "SELECT note FROM history_events WHERE subject_id=? AND kind='pr_queued' ORDER BY rowid DESC", (b7,)
    ).fetchone()[0]
    assert note == f"Queued before {ref(c, b6)} merged"
    assert not MO.held(c, E.task(c, b7))  # queued: nothing holds it any more


def test_taking_the_order_off_queues_a_held_task(c):
    gh = FakeGitHub()
    b6, b7 = pair(c)
    green(c, gh, 2)
    assert effects(c, b7) == []
    TR.relate(c, X.ANA, b7, b6, "after", remove=True)
    assert effects(c, b7) == [("act", "owed")]


def test_an_earlier_task_with_no_pr_releases_it_when_it_is_done(c):
    """A Product task has no PR: the wait ends when it is Done."""
    gh = FakeGitHub()
    engineering(c)
    spec = X.new_task(c, X.ANA, "The spec", "general")["id"]
    b7 = new(c, 2)
    TR.relate(c, X.ANA, b7, spec, "after")
    green(c, gh, 2)
    assert effects(c, b7) == [] and turn(c, b7).who == spec
    E.move(c, spec, E.DONE, X.ANA, "Written")
    assert effects(c, b7) == [("act", "owed")]


def test_an_order_that_would_loop_or_names_an_ended_task_is_refused(c):
    engineering(c)
    a, b, d = new(c, 1), new(c, 2), new(c, 3)
    TR.relate(c, X.ANA, b, a, "after")
    TR.relate(c, X.ANA, d, b, "after")
    detail = refused(lambda: TR.relate(c, X.ANA, a, d, "after"), "kind")
    assert detail == (
        f"That would make a loop ({ref(c, a)} → {ref(c, d)} → {ref(c, b)} → {ref(c, a)}): "
        f"{ref(c, d)} already goes after {ref(c, a)}."
    )
    assert "loop" in refused(lambda: TR.relate(c, X.ANA, a, b, "after"), "kind")
    refused(lambda: TR.relate(c, X.ANA, a, a, "after"), "kind")
    E.move(c, a, E.CLOSED, X.ANA, "Not needed")
    e = new(c, 4)
    assert "has ended" in refused(lambda: TR.relate(c, X.ANA, e, a, "after"), "task_ended")
    assert "has ended" in refused(lambda: TR.relate(c, X.ANA, a, e, "after"), "task_ended")


def test_both_tasks_show_the_order_and_a_reader_who_cannot_open_the_earlier_one_is_not_told_it(c):
    gh = FakeGitHub()
    b6, b7 = pair(c)
    green(c, gh, 2)
    c.execute("UPDATE tasks SET number=CASE id WHEN ? THEN 40 ELSE 41 END WHERE id IN (?,?)", (b6, b6, b7))
    later_rows = TR.grouped(c, [b7])[b7]["after"]
    earlier_rows = TR.grouped(c, [b6])[b6]["after"]
    assert [(r["id"], r["direction"], r["stage"]) for r in later_rows] == [(b6, "out", "Build")]
    assert [(r["id"], r["direction"], r["stage"]) for r in earlier_rows] == [(b7, "in", "Merge")]
    # Both halves of the relations read carry the other task's number: "After #40" and "Before #41".
    assert ([r["number"] for r in later_rows], [r["number"] for r in earlier_rows]) == ([40], [41])
    wait = turn(c, b7)
    shown = W.view(wait, lambda task_id: task_id != b6)
    assert (shown["who"], shown["line"]) == (None, MO.UNNAMED)


def test_a_pr_whose_metadata_comes_after_the_task_entered_merge_is_held_too(c):
    b6, b7 = pair(c)
    c.execute("UPDATE requirements SET can_push_past=1")
    E.move(c, b7, "next", X.ANA, "Reviewed by hand")
    assert stage(c, b7) == "Merge" and effects(c, b7) == []
    gh = FakeGitHub()
    gh.open_pr(REPO, 2)
    seen(c, gh, 2)
    assert effects(c, b7) == []
    assert turn(c, b7).who == b6


def test_an_earlier_task_that_merged_but_stays_in_merge_still_releases_it(company):
    """B6's PR merges while a person's snooze keeps B6 itself in Merge: B7 goes on its PR's merge, not B6's move."""
    gh = FakeGitHub()
    with company.transaction() as c:
        b6, b7 = pair(c)
        green(c, gh, 1)
        green(c, gh, 2)
        E.snooze(c, b6, X.ANA, "Holding it here", later(600))
    MQ.run(company, gh)
    gh.merge(REPO, 1)
    MQ.refresh(company, gh, later())
    with company.transaction() as c:
        assert stage(c, b6) == "Merge"
        assert effects(c, b7) == [("act", "owed")]


def test_an_earlier_task_closed_before_the_later_one_reaches_merge_is_the_owner_s_to_judge(c):
    gh = FakeGitHub()
    b6, b7 = pair(c)
    E.move(c, b6, E.CLOSED, X.ANA, "Not needed after all")
    green(c, gh, 2)
    assert stage(c, b7) == "Merge" and effects(c, b7) == []
    assert merged_line(c, b7)[:2] == (R.NOT_MET, RM)


def test_who_may_change_the_later_task_sets_its_order_and_need_only_read_the_earlier_one(c):
    """The Builder has B7 and can only read the Spec task: it may say B7 goes after the Spec and that the two are
    related, never that the Spec goes after B7."""
    engineering(c)
    spec = X.new_task(c, X.ANA, "The spec", "general")["id"]
    b7 = new(c, 2)
    assert TR.relate(c, B, b7, spec, "after") is True
    assert TR.relate(c, B, b7, spec, "related") is True
    refused(lambda: TR.relate(c, B, spec, b7, "after"), "identity")


def _cli_sent(monkeypatch):
    """`tico` through clients/remotecli.py, as a bot runs it, with a Client that records what it would send."""
    from clients import hubcli, remotecli

    sent = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def features(self):
            return {}

        def get(self, path, **query):
            sent.append(("GET", path, None))
            return {"actor": "bot:builder", "kind": "bot"} if path == "me" else {}

        def post(self, path, body=None, key=None, **kwargs):
            sent.append(("POST", path, body))
            return {"ok": True}

        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            sent.append((method, path, body))
            return {"ok": True}

    monkeypatch.setattr(remotecli, "Client", Client)
    monkeypatch.setenv("HUB_API_URL", "https://hub.example.test")
    return sent, lambda *argv: remotecli.run(hubcli.parser().parse_args(list(argv)))


def test_tico_task_after_from_the_cli_sends_the_order_and_remove_takes_it_off(monkeypatch):
    """#76's production check, Nov 13: `tico task after` answered "not supported by the remote API" (exit 2), because
    the remote CLI never routed it to tico_task_after."""
    sent, cli = _cli_sent(monkeypatch)
    cli("task", "after", "42", "#40")
    assert sent[-1] == ("POST", "tasks/42/relations", {"task": "40", "kind": "after", "remove": False})
    cli("task", "after", "42", "40", "--remove")
    assert sent[-1] == ("POST", "tasks/42/relations", {"task": "40", "kind": "after", "remove": True})


def test_every_task_command_the_cli_parses_reaches_the_remote_api(monkeypatch, tmp_path):
    """No `tico task <sub>` falls through to "not supported by the remote API" (`task after`, `task caps` and `task cap set` did). Each
    is run with a placeholder for each positional; what the server would say does not matter here, only that the CLI
    sends something. `task wait` runs in hubcli itself, in a person's shell (clients/hubcli_pipelines.py)."""
    import argparse

    from clients import hubcli
    from clients.tico import APIError

    _, cli = _cli_sent(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "X").write_text("x")
    task = next(a for a in hubcli.parser()._actions if isinstance(a, argparse._SubParsersAction)).choices["task"]
    subs = next(a for a in task._actions if isinstance(a, argparse._SubParsersAction)).choices

    def leaves(words, parser):
        """Each runnable command under `parser`, two-word ones (`task cap set`) included."""
        nested = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not nested:
            yield words + ["X" for a in parser._actions if not a.option_strings and a.nargs != argparse.SUPPRESS]
        for action in nested:
            for word, child in sorted(action.choices.items()):
                yield from leaves(words + [word], child)

    unsupported = []
    for name, sub in sorted(subs.items()):
        if name == "wait":
            continue
        for argv in leaves(["task", name], sub):
            try:
                cli(*argv)
            except APIError as e:
                if e.code == "unsupported":
                    unsupported.append(" ".join(argv[1:]))
            except (SystemExit, Exception):  # noqa: BLE001, S110 - a placeholder the command cannot use: not a routing gap
                pass
    assert unsupported == []


def test_tico_task_cap_set_from_the_cli_sets_a_cap_and_without_per_day_removes_it(monkeypatch):
    sent, cli = _cli_sent(monkeypatch)
    cli("task", "cap", "set", "bot:writer", "bot:manager", "--per-day", "3")
    assert sent[-1] == ("PUT", "task-caps", {"sender": "bot:writer", "receiver": "bot:manager", "per_day": 3})
    cli("task", "cap", "set", "bot:writer", "bot:manager")
    assert sent[-1] == ("PUT", "task-caps", {"sender": "bot:writer", "receiver": "bot:manager", "per_day": None})


def test_after_an_already_done_task_is_a_harmless_noop(c):
    X.bot(c, "builder")
    X.bot(c, "manager")
    X.pipeline(c, manager="bot:manager")
    earlier = X.new_task(c, X.ANA, "Earlier PR", assignee="bot:builder")
    later_task = X.new_task(c, X.ANA, "Later PR", assignee="bot:builder")
    E.move(c, earlier["id"], E.DONE, "bot:builder", seen_version=earlier["version"])

    assert MO.already_met(E.task(c, later_task["id"]), E.task(c, earlier["id"])) is True
    assert TR.relate(c, X.ANA, later_task["id"], earlier["id"], "after") is False
    assert MO.earlier_ids(c, later_task["id"]) == []
    public_rb = TR.readback(c, later_task["id"], earlier["id"], "after", changed=False)
    assert public_rb == [f'{TR._name(c, earlier["id"])} is already done (no wait needed)']

    # Private already-done target never leaks its title in readback
    secret = X.new_task(c, X.ANA, "Top Secret Payroll Fix", assignee="bot:builder")
    c.execute("UPDATE tasks SET private=1 WHERE id=?", (secret["id"],))
    E.move(c, secret["id"], E.DONE, "bot:builder", seen_version=secret["version"])
    assert TR.relate(c, X.ANA, later_task["id"], secret["id"], "after") is False
    private_rb = TR.readback(c, later_task["id"], secret["id"], "after", changed=False)
    assert private_rb == ["That task is already done (no wait needed)"]
    assert "Payroll" not in " ".join(private_rb)

    # Closed earlier task or ended later task still refuses task_ended
    cancelled = X.new_task(c, X.ANA, "Cancelled PR", assignee="bot:builder")
    E.move(c, cancelled["id"], E.CLOSED, X.ANA, "Not needed")
    refused(lambda: TR.relate(c, X.ANA, later_task["id"], cancelled["id"], "after"), "task_ended")
    refused(lambda: TR.relate(c, X.ANA, earlier["id"], later_task["id"], "after"), "task_ended")
