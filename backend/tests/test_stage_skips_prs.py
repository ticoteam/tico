"""Skip this stage when on code work, with real PR facts (backend/stage_skips.py, backend/item_sources/github_facts.py):
a skip of Review taken at one commit holds at the merge queue only while that commit, its paths and the trusted
reviewer's label still hold, however the queue comes to be owed (entering Merge, a delayed merge-order release, a PR's
metadata coming in); and every linked PR counts, read or not.

Synthetic rows only (backend/tests/helpers/engine.py); no model is asked: verdicts are recorded by hand."""

import pytest

from backend import merge_order as MO
from backend import stage_skips as SS
from backend import task_engine as E
from backend import task_verdicts as TV
from backend.item_sources import github as F
from backend.item_sources import github_facts as GF
from backend.store import H
from backend.tests.helpers import engine as X

REPO = "acme/app"
HEAD_A, HEAD_B, BASE = "a" * 40, "b" * 40, "c" * 40
OWNER = "bot:builder"
REVIEWER = {"__typename": "User", "login": "Alice", "id": "U_ALICE"}
AUTHOR = {"__typename": "User", "login": "bob", "id": "U_BOB"}
STAGES = (
    {"name": "Build", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Merge", "owner": OWNER, "on_enter": {"act": "github.queue"}, "requirements": [X.github("pr_merged")]},
)
BUILD, REVIEW, MERGE = "eng-build", "eng-review", "eng-merge"


def _graph(head, labeled=True):
    """GraphQL's pull request as the labels read asks for it: Alice applied ai:approved after the head commit."""
    events = (
        [
            {
                "__typename": "LabeledEvent",
                "createdAt": "2026-11-10T11:00:00Z",
                "label": {"id": "L1", "name": "ai:approved"},
                "actor": REVIEWER,
            }
        ]
        if labeled
        else []
    )
    return {
        "headRefOid": head.upper(),
        "author": AUTHOR,
        "commits": {"nodes": [{"commit": {"oid": head, "committedDate": "2026-11-10T10:00:00Z"}}]},
        "labels": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"id": "L1", "name": "ai:approved"}] if labeled else [],
        },
        "pushes": {"nodes": []},
        "events": {"pageInfo": {"hasPreviousPage": False}, "nodes": events},
    }


def facts(c, head, number=1, labeled=True, paths=()):
    """The PR open at `head`, its labels and paths read just now for it."""
    metadata = {"state": "open", "draft": False, "head_sha": head, "base_sha": BASE, "base_ref": "main"}
    assert F.save_pr(c, REPO, number, metadata, F.version_now())
    version = F.version_now()
    read = GF.labels_read_of(_graph(head, labeled), "")
    GF.save_labels(
        c, REPO, number, GF.labels_meta(read, saved_head=head, head_seen_at=None, version=version, now=H.now())
    )
    sides = {"base": {"ref": "main", "sha": BASE}, "head": {"sha": head}}
    files = [{"filename": p, "status": "modified"} for p in paths]
    GF.save_paths(
        c, REPO, number, GF.paths_meta(GF.pr_files_read_of(sides, sides, files, head), version=version, now=H.now())
    )


@pytest.fixture
def store(company):
    with company.transaction() as c:
        X.bot(c, "builder")
        X.github_installed(c)
        X.pipeline(c, "eng", "Engineering", STAGES)
    return company


def _rule(c, **params):
    fields = {"name": "Small", "pipeline_id": "eng", "stages": [REVIEW], "event": "enters", "jev": "Is it tiny?"}
    from backend import stage_rules as SR

    return SR.add(c, X.ANA, {**fields, "then": "skip", "then_params": params or {"trusted_reviewers": ["U_ALICE"]}})


def _ready(c, *numbers):
    """A task in Build linking PRs at HEAD_A, its work done and its skip of Review passed."""
    _rule(c)
    row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="eng")
    for number in numbers or (1,):
        H.task_link(c, X.ANA, row["id"], f"https://github.com/{REPO}/pull/{number}")
        facts(c, HEAD_A, number)
    X.say_done(c, E.task(c, row["id"]))
    assert E.advance(c, row["id"]) is None, "held for the verdict"
    (verdict,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
    TV.record(c, verdict, {"verdict": "met", "reason": "One word"})
    return row["id"]


def _queued(c, task_id):
    return c.execute(
        "SELECT count(*) FROM effects e JOIN visits v ON v.id = e.visit_id WHERE v.task_id=? AND e.action='queue' "
        "AND e.kind='act'",
        (task_id,),
    ).fetchone()[0]


def _held(monkeypatch, held=True):
    monkeypatch.setattr(MO, "stops_queue", lambda conn, row: {"id": "earlier"} if held else None)


def test_a_skip_taken_at_one_commit_is_queued_when_nothing_changed(store):
    with store.transaction() as c:
        task_id = _ready(c)
        assert E.advance(c, task_id)["stage_id"] == MERGE
        assert _queued(c, task_id) == 1
        (pinned,) = c.execute("SELECT heads_json FROM stage_skips WHERE kind='skipped'").fetchone()
        assert HEAD_A in pinned


def test_a_delayed_merge_order_release_after_a_new_commit_sends_the_task_back_not_to_the_queue(store, monkeypatch):
    with store.transaction() as c:
        task_id = _ready(c)
        _held(monkeypatch)
        assert E.advance(c, task_id)["stage_id"] == MERGE and _queued(c, task_id) == 0, "waits for an earlier task"
        facts(c, HEAD_B)
        _held(monkeypatch, held=False)
        assert MO.release_one(c, task_id, E.SYSTEM) == 0
        assert E.task(c, task_id)["stage_id"] == REVIEW
        assert _queued(c, task_id) == 0, "commit B is never queued on a skip taken at A"
        live = c.execute("SELECT kind FROM stage_skips WHERE stage_id=? AND cleared_at IS NULL", (REVIEW,)).fetchall()
        assert [r[0] for r in live] == ["revoked"]


def test_a_label_change_since_the_skip_holds_the_queue_until_it_is_read_again(store, monkeypatch):
    """An unlabeled webhook makes the labels stale: the skip no longer holds, and the task goes back. Read again on
    the same commit with the trusted label still on, the skip holds and the PR is queued."""
    with store.transaction() as c:
        task_id = _ready(c)
        _held(monkeypatch)
        E.advance(c, task_id)
        GF.invalidate(c, REPO, 1, "unlabeled", F.version_now())
        found = SS.revalidate(c, E.task(c, task_id))
        assert found is not None and "labels" in found[1]
        facts(c, HEAD_A)  # read again: same commit, Alice's label still on
        assert SS.revalidate(c, E.task(c, task_id)) is None
        _held(monkeypatch, held=False)
        assert MO.release_one(c, task_id, E.SYSTEM) == 1
        assert E.task(c, task_id)["stage_id"] == MERGE and _queued(c, task_id) == 1


def test_the_trusted_reviewers_label_gone_since_the_skip_sends_the_task_back(store, monkeypatch):
    with store.transaction() as c:
        task_id = _ready(c)
        _held(monkeypatch)
        E.advance(c, task_id)
        facts(c, HEAD_A, labeled=False)
        found = SS.revalidate(c, E.task(c, task_id))
        assert found is not None and "trusted reviewer" in found[1]


def test_a_prs_metadata_coming_in_after_a_new_commit_is_never_queued(store, monkeypatch):
    with store.transaction() as c:
        task_id = _ready(c)
        E.advance(c, task_id)
        before = F.pr(c, REPO, 1)
        facts(c, HEAD_B)
        c.execute("DELETE FROM effects")  # as if the PR's metadata had not come in when the task entered Merge
        F.metadata_changed(c, [task_id], {**F.pr(c, REPO, 1), "repo": REPO, "number": 1}, before)
        assert E.task(c, task_id)["stage_id"] == REVIEW and _queued(c, task_id) == 0


def test_a_new_commit_before_a_person_queues_again_sends_the_task_back(store):
    with store.transaction() as c:
        task_id = _ready(c)
        E.advance(c, task_id)
        c.execute("UPDATE effects SET state='failed'")  # GitHub refused to queue it
        facts(c, HEAD_B)
        assert F.requeue(c, task_id, X.ANA) == []
        assert E.task(c, task_id)["stage_id"] == REVIEW


def test_a_linked_pr_not_read_yet_vetoes_the_skip(store):
    with store.transaction() as c:
        _rule(c)
        row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="eng")
        H.task_link(c, X.ANA, row["id"], f"https://github.com/{REPO}/pull/1")
        H.task_link(c, X.ANA, row["id"], "https://github.com/acme/other/pull/2")
        facts(c, HEAD_A)
        found = SS.assess(c, E.task(c, row["id"]), E.stage(c, REVIEW))
        assert found.state == SS.VETOED and found.snapshot["security"]["paths_truncated"] is True
        assert SS.owe(c, E.task(c, row["id"])).state == SS.VETOED
        assert c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0


def test_a_repo_outside_the_allowed_ones_vetoes_whether_or_not_it_is_read(store):
    with store.transaction() as c:
        _rule(c, repos=[REPO])
        row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="eng")
        H.task_link(c, X.ANA, row["id"], f"https://github.com/{REPO}/pull/1")
        H.task_link(c, X.ANA, row["id"], "https://github.com/acme/other/pull/2")
        facts(c, HEAD_A)
        F.save_pr(c, "acme/other", 2, {"state": "closed", "head_sha": HEAD_B}, F.version_now())
        found = SS.assess(c, E.task(c, row["id"]), E.stage(c, REVIEW))
        assert found.state == SS.VETOED and "protected path" in found.reason


def test_a_protected_path_or_a_cut_short_list_since_the_skip_sends_the_task_back(store, monkeypatch):
    with store.transaction() as c:
        task_id = _ready(c)
        _held(monkeypatch)
        E.advance(c, task_id)
        facts(c, HEAD_A, paths=[".github/workflows/ci.yml"])
        found = SS.revalidate(c, E.task(c, task_id))
        assert found is not None and "protected path" in found[1]


def test_a_task_with_no_pr_on_a_pipeline_that_queues_prs_or_with_labels_not_read_again_is_vetoed(store):
    with store.transaction() as c:
        _rule(c)
        row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="eng")
        found = SS.assess(c, E.task(c, row["id"]), E.stage(c, REVIEW))
        assert found.state == SS.VETOED and "No open pull request" in found.reason, "code work by its pipeline"
        H.task_link(c, X.ANA, row["id"], f"https://github.com/{REPO}/pull/1")
        facts(c, HEAD_A)
        GF.invalidate(c, REPO, 1, "unlabeled", F.version_now())
        found = SS.assess(c, E.task(c, row["id"]), E.stage(c, REVIEW))
        assert found.state == SS.VETOED and "not read" in found.reason


def test_a_skip_taken_with_no_pr_is_checked_again_once_the_task_links_one(store):
    """Skipped before any PR was linked ({} pinned): a PR linked since, read or not, sends the task back."""
    with store.transaction() as c:
        rule = _rule(c)
        row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="eng")
        c.execute(
            "INSERT INTO stage_skips (id, task_id, stage_id, kind, rule_id, visit_id, heads_json, by_actor, created_at) "
            "VALUES (?,?,?,'skipped',?,?,'{}','tico',?)",
            (H.new_id(), row["id"], REVIEW, rule["id"], E.task(c, row["id"])["visit"]["id"], H.now()),
        )
        assert SS.revalidate(c, E.task(c, row["id"])) is None, "no PR then or now"
        H.task_link(c, X.ANA, row["id"], f"https://github.com/{REPO}/pull/1")
        stage, why = SS.revalidate(c, E.task(c, row["id"]))
        assert stage["id"] == REVIEW and "cannot all be read" in why, "linked, not read yet"
        facts(c, HEAD_A)
        stage, why = SS.revalidate(c, E.task(c, row["id"]))
        assert stage["id"] == REVIEW and "linked since" in why
