"""A bulk task change selects its tasks once under the write lock, and reads a task's tags only to change them. What it
changes, skips, holds and answers stays the same, and so does Run now, which checks who may start a task without its
tags."""

import contextlib
import json
import sys
from pathlib import Path

import pytest

from backend import task_text_keys
from backend.auth import Auth
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post
from backend.tests.helpers.bot_headers import as_bot
from backend.tests.helpers.org_rule_check import COLOR, hold_row, ruled  # noqa: F401  (ruled is a fixture)
from backend.tests.helpers.org_rules import rule
from backend.tests.helpers.statement_scope import belongs, measuring

ROUTES = "task_bulk_routes.py"
TAG_READ = H.TASK_TAGS_SQL.partition("%s")[0]
# The shared read helpers a statement passes through: who called them is what a test names.
READ_THROUGH = {"hydrate_task_tags", "task", "task_untagged", "tasks", "_one"}
READ_FILES = {Path(__file__).name, "read_cache.py", "store.py"}
STAGES = (
    {"name": "Draft", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Legal review", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
)
BREAKS = "Our favorite color is red."
KEY = "".join(["gh", "p_", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z"])  # in parts: no scanner takes it for a real one


@pytest.fixture
def locked(api, monkeypatch):
    """Run a request; answer its result and the (function, statement) of each read the bulk routes made under the write
    lock."""
    store, original = api.app.state.store, api.app.state.store.transaction
    seen, reads = [], []

    def record(sql):
        if not belongs(seen):
            return
        frame = sys._getframe(1)
        while frame.f_code.co_name in READ_THROUGH or Path(frame.f_code.co_filename).name in READ_FILES:
            frame = frame.f_back
        if Path(frame.f_code.co_filename).name == ROUTES:
            reads.append((frame.f_code.co_name, sql))

    @contextlib.contextmanager
    def transaction(*args, **kwargs):
        with original(*args, **kwargs) as c:
            c.set_trace_callback(record)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "transaction", transaction)

    def run(path, body, token="ana-test", expected=200):
        reads.clear()
        with measuring(seen):
            answer = post(api, path, body, token, expected=expected)
        return answer, list(reads)

    return run


def tag_readers(reads):
    return {name for name, sql in reads if sql.startswith(TAG_READ)}


def selections(reads):
    return sum(name == "_bulk_select_rows" and sql.startswith("SELECT id FROM tasks") for name, sql in reads)


def named_once(reads):
    """The tasks the answer names are read in one statement."""
    return [name for name, sql in reads if sql.startswith("SELECT id, number, title FROM tasks")] == ["bulk_work"]


def bulk(action, label="launch", dry_run=False, **change):
    status = {"status": change.pop("status")} if "status" in change else {}
    return {"filter": {"label": label, **status}, "action": action, "dry_run": dry_run, **change}


def filed(api, title, owner, token="ana-test", **more):
    body = {"owner": owner, "title": title, "body": "Two lines.", "labels": ["launch"], **more}
    return post(api, "tasks", body, token=token)


def stored(api, *tasks):
    with api.app.state.store.read() as c:
        return [H.task(c, t["id"]) for t in tasks]


def line(task):
    return {"id": task["id"], "number": task["number"], "title": task["title"]}


def by_id(rows):
    return {row["id"]: row for row in rows}


def counts(out):
    return tuple(out[k] for k in ("matched", "changed", "unchanged", "skipped"))


@pytest.fixture
def launch(api):
    """Cara's tasks (two hers, one private, one Ben's, one closed), one of Ana's she reads and may not work, and a
    private one she may not read."""
    made = {
        "one": filed(api, "Write the launch note", "cara", "cara-test"),
        "two": filed(api, "Write the launch post", "cara", "cara-test"),
        "private": filed(api, "Plan the launch bonus", "cara", "cara-test", private=True),
        "bens": filed(api, "Book the launch room", "ben", "cara-test"),
        "closed": filed(api, "Print the launch flyer", "cara", "cara-test"),
        "theirs": filed(api, "Draft the launch script", "ops"),
        "unseen": filed(api, "Review the launch salaries", "ops", private=True),
    }
    with api.app.state.store.transaction() as c:
        H.task_close(c, "human:cara", made["closed"]["id"], "Not needed")
    return made


def test_a_bulk_close_answers_each_task_and_reads_no_tags_past_its_selection(api, locked, launch):
    mine = [launch[k] for k in ("one", "two", "private", "bens")]
    before = [t["version"] for t in stored(api, *mine)]
    for dry_run in (True, False):
        out, reads = locked("task-bulk", bulk("close", why="Not needed", dry_run=dry_run), "cara-test")
        assert (out["dry_run"], out["cap"], counts(out)) == (dry_run, 200, (6, 4, 1, 1))
        assert by_id(out["tasks"]["changed"]) == {t["id"]: line(t) for t in mine}
        [skipped] = out["tasks"]["skipped"]
        assert skipped.pop("reason").startswith("This task is worked by its owner")
        assert skipped == {**line(launch["theirs"]), "code": "identity"}
        if dry_run:
            assert [t["version"] for t in stored(api, *mine)] == before
        assert (selections(reads), tag_readers(reads)) == (1, {"_bulk_select_rows"})
        assert named_once(reads)
    assert {t["status"] for t in stored(api, *mine)} == {"closed"}
    assert {t["status"] for t in stored(api, launch["theirs"], launch["unseen"])} == {"open"}


def test_a_task_an_earlier_one_closed_is_read_again_before_its_turn(api, locked):
    parent = filed(api, "Plan the launch", "ben")
    child = filed(api, "Write the launch note", "ben", parent=parent["id"])
    with api.app.state.store.transaction() as c:  # the parent's turn is first
        for day, t in enumerate((parent, child), 1):
            c.execute("UPDATE tasks SET rank=NULL, created_at=? WHERE id=?", (f"2026-01-0{day}T00:00:00.000Z", t["id"]))
    out, _ = locked("task-bulk", bulk("close", why="Not needed"))
    assert counts(out) == (2, 1, 1, 0)
    assert out["tasks"]["changed"] == [line(parent)]
    assert {t["status"] for t in stored(api, parent, child)} == {"closed"}


@pytest.fixture
def targets(monkeypatch):
    """The new owners a bulk change resolved to write to."""
    asked, original = [], Auth.target

    def target(self, c, who, ref, need="see"):
        if need == "write":
            asked.append(ref)
        return original(self, c, who, ref, need=need)

    monkeypatch.setattr(Auth, "target", target)
    return asked


def test_a_bulk_owner_change_resolves_the_new_owner_once(api, locked, launch, targets):
    moved = [launch[k] for k in ("one", "two", "private")]
    out, reads = locked("task-bulk", bulk("owner", owner="ben", status="open"), "cara-test")
    assert counts(out) == (5, 3, 1, 1)
    assert by_id(out["tasks"]["changed"]) == {t["id"]: line(t) for t in moved}
    assert [(t["id"], t["code"]) for t in out["tasks"]["skipped"]] == [(launch["theirs"]["id"], "identity")]
    assert {t["owner_id"] for t in stored(api, *moved)} == {"human:ben"}
    assert stored(api, launch["theirs"])[0]["owner_id"] == "bot:ops"
    assert targets == ["ben"]
    assert (selections(reads), tag_readers(reads), named_once(reads)) == (1, {"_bulk_select_rows"}, True)


@pytest.mark.parametrize("owner", ["nobody-here", "inbox"])  # no such actor; a bot Cara may not see
def test_an_owner_the_caller_may_not_name_skips_each_task(api, locked, launch, targets, owner):
    out, _ = locked("task-bulk", bulk("owner", owner=owner, status="open"), "cara-test")
    tried = [launch[k] for k in ("one", "two", "private", "bens", "theirs")]
    refusal = {"code": "not_found", "reason": "Unknown recipient"}
    assert counts(out) == (5, 0, 0, 5) and out["tasks"]["changed"] == []
    assert by_id(out["tasks"]["skipped"]) == {t["id"]: {**line(t), **refusal} for t in tried}
    assert [t["version"] for t in stored(api, *tried)] == [t["version"] for t in tried]
    assert targets == [owner] * 5


def test_a_bulk_owner_change_that_selects_nothing_names_nobody(api, locked, targets):
    out, _ = locked("task-bulk", bulk("owner", owner="nobody-here"))
    assert counts(out) == (0, 0, 0, 0) and out["tasks"] == {"changed": [], "skipped": []}
    assert targets == []


def test_a_bulk_move_reads_no_tags_past_its_selection(api, locked):
    with api.app.state.store.transaction() as c:
        pid = X.pipeline(c, "campaign", "Campaign", STAGES)["id"]
    drafts = [
        filed(api, "Draft the launch post", "ops", pipeline=pid),
        filed(api, "Draft the launch budget", "ops", pipeline=pid, private=True),
    ]
    elsewhere = filed(api, "Draft the launch footer", "ops")
    out, reads = locked("task-bulk", bulk("move", to="Legal review", why="Copy is final"))
    assert counts(out) == (3, 2, 0, 1)
    assert by_id(out["tasks"]["changed"]) == {t["id"]: line(t) for t in drafts}
    [skipped] = out["tasks"]["skipped"]
    assert skipped.pop("reason").startswith("No such stage in this pipeline")
    assert skipped == {**line(elsewhere), "code": "task_no_such_stage"}
    assert {t["stage_id"] for t in stored(api, *drafts)} == {"campaign-legal-review"}
    assert (selections(reads), tag_readers(reads), named_once(reads)) == (1, {"_bulk_select_rows"}, True)


def test_a_bulk_tag_change_starts_from_the_tags_each_task_has(api, locked):
    tagged = filed(api, "Write the launch note", "ops", labels=["q4", "launch"])
    private = filed(api, "Plan the launch bonus", "ops", private=True, labels=["q4"])
    already = filed(api, "Write the press note", "ops", labels=["q4", "press"])
    out, reads = locked("task-bulk", bulk("tags", label="q4", add=["Press"], remove=["launch"]))
    assert counts(out) == (3, 2, 1, 0)
    assert by_id(out["tasks"]["changed"]) == {t["id"]: line(t) for t in (tagged, private)}
    assert [H.task_labels(t) for t in stored(api, tagged, private, already)] == [["q4", "press"]] * 3
    assert (selections(reads), tag_readers(reads)) == (1, {"_bulk_select_rows", "bulk_work"})
    assert named_once(reads)


def test_a_key_in_the_why_is_refused_on_each_task_selected(api):
    tasks = [filed(api, "Write the launch note", "ops"), filed(api, "Plan the launch", "ben")]
    post(api, "task-bulk", bulk("close", why="It used " + KEY), expected=422)
    with api.app.state.store.read() as c:
        refused = c.execute("SELECT target FROM events WHERE action=?", (task_text_keys.ACTION,)).fetchall()
    assert sorted(r[0] for r in refused) == sorted(t["id"] for t in tasks)
    assert {t["status"] for t in stored(api, *tasks)} == {"open"}


def test_a_warned_bulk_change_selects_its_tasks_once(ruled, locked):  # noqa: F811
    api, _ = ruled
    tasks = [filed(api, "Write the launch note", "ops"), filed(api, "Plan the launch", "finance", private=True)]
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}, "if_broken": "warn"})
    out, reads = locked("task-bulk", bulk("close", why=BREAKS))
    assert counts(out) == (2, 2, 0, 0) and out["rule_warning"]["rules"][0]["text"] == COLOR
    assert {t["status"] for t in stored(api, *tasks)} == {"closed"}
    assert (selections(reads), tag_readers(reads)) == (1, {"_bulk_select_rows"})


def test_a_held_bulk_change_names_a_private_tasks_people_to_its_readers_only(ruled, locked):  # noqa: F811
    api, _ = ruled
    tasks = [filed(api, "Write the launch note", "ops"), filed(api, "Plan the launch", "finance", private=True)]
    everyone = {"kind": "internal", "text": COLOR, "who": {"everyone": True}}
    rule(api, {**everyone, "if_broken": "escalate", "reviewer": "ben"})
    out, reads = locked("task-bulk", bulk("close", why=BREAKS))
    assert out["held"] and "changed" not in out
    assert {"bot:ops", "bot:finance"} <= set(json.loads(hold_row(api, out["held"]["id"])["destinations"]))
    assert get(api, f"rule-holds/{out['held']['id']}", token="ben-test")["to"] == ["ops"]
    assert {t["status"] for t in stored(api, *tasks)} == {"open"}
    assert (selections(reads), tag_readers(reads)) == (1, {"_bulk_select_rows"})


def test_a_task_that_joins_the_selection_after_the_check_is_never_changed_unchecked(ruled, locked):  # noqa: F811
    api, judge = ruled
    first, late = filed(api, "Write the launch note", "ops"), []
    rule(api, {"kind": "internal", "text": COLOR, "who": {"everyone": True}})

    def judged(*args, **kwargs):
        if not late:
            with api.app.state.store.transaction() as c:
                made = H.task_create(c, "human:ana", "Plan the launch", "Soon.", "bot:finance", lint=False)
                late.append(H.task_update(c, "human:ana", made["id"], labels=["launch"]))
        return judge(*args, **kwargs)

    api.app.state.judge = judged
    out, _ = locked("task-bulk", bulk("close", why="Not needed"), expected=409)
    assert out["error"] == "task_changed" and late
    assert {t["status"] for t in stored(api, first, *late)} == {"open"}
    assert counts(locked("task-bulk", bulk("close", why="Not needed"))[0]) == (2, 2, 0, 0)


@pytest.mark.parametrize("caller", ["person", "agent ops"])
def test_run_now_checks_who_may_start_the_task_without_its_tags(api, locked, monkeypatch, caller):
    task = filed(api, "Write the launch note", "cpo")
    if caller == "agent ops":
        as_bot(api, "ops")
        monkeypatch.setattr(H, "FLEET_MAINTAINER", "ops")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='cpo'")
    out, reads = locked(f"tasks/{task['id']}/run-now", {}, "ana-test" if caller == "person" else "ops-test")
    assert out["queued"] is True
    assert {k: out["task"][k] for k in ("id", "number", "title", "labels")} == {**line(task), "labels": ["launch"]}
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM jobs WHERE bot_id='cpo' AND state='queued'").fetchone()[0] == 1
    assert tag_readers(reads) == set()
