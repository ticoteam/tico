"""Filing a task reads its tags once, for the task it answers with; a comment, a link, a session, a parent check, going
private, a review finding's route and a rename check read none. What each writes, answers and refuses stays the same."""

import json
import sys
from pathlib import Path

import pytest

from backend import wake_rules
from backend.store import H
from backend.tests.helpers import engine as X

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
BUILDER, HELPER = "bot:builder", "bot:helper"
BODY = "What to do and how to tell it is done."


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "helper"):
            X.bot(conn, slug)
        yield conn


@pytest.fixture
def tag_reads(c, monkeypatch):
    """(file, function) of each caller that asks for a task's tags. Asking counts even when the transaction's read cache
    holds the answer: whether it does depends on what was written just before."""
    seen, original = [], H.hydrate_task_tags

    def hydrate(conn, rows):
        frame = sys._getframe(1)
        while frame.f_code.co_name == "task":  # H.task itself: who called it is what a test names
            frame = frame.f_back
        seen.append((Path(frame.f_code.co_filename).name, frame.f_code.co_name))
        return original(conn, rows)

    monkeypatch.setattr(H, "hydrate_task_tags", hydrate)
    return seen


def ours(seen):
    """The functions of hubdb_tasks.py that ask for tags; the label writer and the event hook are other files' reads."""
    return [function for file, function in seen if file == "hubdb_tasks.py"]


def filed(c, title="Write the launch note", by=ANA, owner=BUILDER, **more):
    return H.task_create(c, by, title, BODY, owner, lint=False, **{"labels": ["launch"], **more})


def open_tasks(c):
    return c.execute("SELECT open_tasks FROM bot_status WHERE bot='builder'").fetchone()[0]


def wake_of(c, task_id):
    return c.execute("SELECT id FROM messages WHERE wake_key LIKE ?", (task_id + ":%",)).fetchone()[0]


def pull_request(c, task_id, number):
    c.execute(
        "INSERT INTO task_links(id,task_id,kind,url,repo,number,created_at) VALUES(?,?,'pr',?,'acme/app',?,?)",
        (H.new_id(), task_id, f"https://github.com/acme/app/pull/{number}", number, H.now()),
    )


def test_a_new_task_is_answered_as_stored_after_one_read_of_its_tags(c, tag_reads):
    c.execute("INSERT OR IGNORE INTO bot_status(bot) VALUES('builder')")
    made = filed(c, labels=["launch", "copy"])
    read = ours(tag_reads)
    assert made == H.task(c, made["id"]) and H.task_labels(made) == ["launch", "copy"]
    assert (made["status"], made["stage_id"], made["owner_id"]) == ("open", "general-todo", BUILDER)
    assert open_tasks(c) == 1
    assert read == ["task_create"]


def test_a_private_rule_task_reaches_its_readers_and_its_chat_after_one_read_of_its_tags(c, tag_reads):
    c.execute(
        "INSERT OR REPLACE INTO registry_metadata VALUES('owner',?)", (json.dumps({"email": "ana@acme.example"}),)
    )
    chat = H.open_conversation(c, BEN, [BEN, BUILDER])["id"]
    more = {"private": True, "readers": [CARA], "labels": ["launch", "make-rule"], "conversation_id": chat}
    made = filed(c, "Never promise a date", by=BEN, **more)
    read = ours(tag_reads)
    stored = H.task(c, made["id"])
    assert {k: made[k] for k in stored} == stored and H.task_labels(made) == ["launch", "make-rule"]
    assert made["private"] and H.task_readers(made) == [ANA, CARA, BUILDER]  # Ana adopts the rule
    said = [r[0] for r in c.execute("SELECT body FROM messages WHERE conversation_id=?", (chat,))]
    assert said == ["Started task: Never promise a date"]
    assert read == ["task_create"]


def test_comments_are_written_edited_and_taken_back_without_reading_tags(c, tag_reads):
    tid = filed(c, visibility="public", public_title="The launch")["id"]
    inside = filed(c, "Price the launch")["id"]
    c.execute("INSERT OR IGNORE INTO bot_status(bot) VALUES('builder')")
    c.execute("UPDATE bot_status SET open_tasks=0")
    tag_reads.clear()
    said = H.task_comment(c, ANA, tid, "It ships Monday.", public=True)
    assert (said["body"], bool(said["public"]), said["refs"]["task"]) == ("It ships Monday.", True, tid)
    with pytest.raises(H.Refused, match="Public comments require a public task"):
        H.task_comment(c, ANA, inside, "It ships Monday.", public=True)
    own = H.task_comment(c, BUILDER, tid, "The draft is up.")
    skipped = c.execute("SELECT target FROM events WHERE action=?", (wake_rules.SKIPPED,)).fetchall()
    assert [r[0] for r in skipped] == [own["id"]]  # a bot's own comment never wakes it
    edited = H.task_comment_edit(c, ANA, tid, said["id"], "It ships Tuesday.")
    assert edited["body"] == "It ships Tuesday." and edited["edited_at"]
    with pytest.raises(H.Refused, match="only they change it"):
        H.task_comment_edit(c, ANA, tid, own["id"], "Mine now.")
    deleted = H.task_comment_delete(c, ANA, tid, said["id"])
    assert deleted["deleted_at"] and deleted["body"] == ""
    assert open_tasks(c) == 2  # the owner bot is counted again
    assert ours(tag_reads) == []


def test_links_and_a_bots_session_are_kept_without_reading_tags(c, tag_reads):
    tid = filed(c)["id"]
    wake = wake_of(c, tid)

    def links():
        return [(r["kind"], r["url"]) for r in c.execute("SELECT kind,url FROM task_links WHERE task_id=?", (tid,))]

    tag_reads.clear()
    plan = H.task_link(c, BUILDER, tid, "docs.acme.example/plan", "Plan")
    assert links() == [("url", "https://docs.acme.example/plan")]
    H.task_session_started(c, "helper", f"task:{tid}", wake, "thread-2", "fake")  # not the task's owner: no link
    H.task_session_started(c, "builder", f"task:{tid}", wake, "thread-1", "fake")
    assert links()[1:] == [("session", "session:builder/thread-1")]
    assert H.task_unlink(c, ANA, tid, plan["id"])["title"] == "Plan"
    assert links() == [("session", "session:builder/thread-1")]
    assert tag_reads == []


def test_a_subtask_checks_its_parent_without_reading_its_tags(c, tag_reads):
    parent = filed(c)["id"]
    tag_reads.clear()
    child = filed(c, "Price the launch", by=BUILDER, parent_id=parent)
    read = ours(tag_reads)
    assert H.TR.parent_of(c, child["id"]) == parent
    with pytest.raises(H.Refused, match="file a subtask under it"):
        filed(c, "Print the launch", by=HELPER, owner=HELPER, parent_id=parent)
    assert ours(tag_reads) == read == ["task_create"]


def test_a_task_gone_private_leaves_the_shared_chat_without_reading_tags(c, tag_reads):
    chat = H.open_conversation(c, ANA, [ANA, BUILDER, CARA])["id"]
    tid = filed(c, conversation_id=chat, own_room=False)["id"]
    assert H.task(c, tid)["conversation_id"] == chat
    H.delegate(c, tid, HELPER, ANA, wake_of(c, tid))
    assert H.task_delegated(c, tid, HELPER)
    tag_reads.clear()
    H._made_private(c, ANA, tid)
    assert ours(tag_reads) == []
    row = H.task(c, tid)
    room = H.conversation(c, row["conversation_id"])
    assert (row["private"], row["visibility"], H.task_labels(row)) == (1, "private", ["launch"])
    assert (room["task_id"], room["subject"], room["participants"]) == (tid, row["title"], [ANA, BUILDER])
    assert not H.task_delegated(c, tid, HELPER)


def test_a_finding_on_another_tasks_pull_request_is_refused_without_reading_tags(c, tag_reads):
    X.pipeline(c, "engineering", "Engineering", stages=[{"name": "Review", "owner": HELPER}])
    work = filed(c, "Order export totals", pipeline="engineering")["id"]
    finding = filed(c, "Bug in the totals", owner=HELPER)["id"]
    pull_request(c, work, 12)
    pull_request(c, finding, 12)
    tag_reads.clear()
    with pytest.raises(H.Refused, match="Order export totals.*now in Review"):
        H.review_finding_route(c, BUILDER, finding, ANA)
    c.execute("UPDATE tasks SET private=1 WHERE id=?", (work,))
    H.review_finding_route(c, ANA, finding, ANA)  # a person's own hand-over passes
    outsider = X.bot(c, "outsider")
    with pytest.raises(H.Refused, match="a pipeline task you can't read") as hidden:
        H.review_finding_route(c, outsider, finding, ANA)
    assert "Order export totals" not in str(hidden.value)
    assert ours(tag_reads) == []


def test_a_rename_to_an_open_tasks_title_is_refused_without_reading_tags(c, tag_reads):
    first = filed(c, private=True)["id"]
    second = filed(c, "Draft the launch note")["id"]
    tag_reads.clear()
    with pytest.raises(H.Refused, match=f"{first} already asks builder for this"):
        H.task_update(c, ANA, second, title="write the launch note!")
    via = H.VIA.set("botops")
    try:
        with pytest.raises(H.Refused, match="An existing task already asks for this work") as unnamed:
            H.task_update(c, ANA, second, title="write the launch note!")
    finally:
        H.VIA.reset(via)
    assert first not in str(unnamed.value)
    assert ours(tag_reads) == []
    # Someone who cannot read the private one is told nothing of it: the rename goes through.
    renamed = H.task_update(c, BEN, second, title="Write the launch note", mover=True)
    assert (renamed["title"], H.task_labels(renamed)) == ("Write the launch note", ["launch"])
