"""Flat replies and bot status in threads (docs/dev/threads-contract.md §4.8-4.10): a reply stays in the thread it is
posted to and quotes its target as far as the reader may read it, a person's reply wakes the bot it answers, the flat
timeline pages the whole open subtree in time order, nothing is routed any more, and a thread says which bots it waits
on and why, live and only to its readers. Fictional people only: ana (owner), ben and cara (humans)."""

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import events as E
from backend import queue_refusals, thread_bot_status, threads
from backend.store import H
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner  # noqa: F401  (fixture, helpers)
from backend.tests.helpers.thread_events import read_as, who
from backend.tests.helpers.threads_delivery import bot_post, delivery, queued_job
from backend.tests.helpers.thread_halfway import bot_status, new_thread, say
from backend.tests.helpers.step_briefs import briefs_schema


def timeline(api, thread_id, token="ana-test", **params):
    r = api.get(f"/api/v2/threads/{thread_id}/timeline", params=params, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def sub_thread(api, parent_id, token="ana-test"):
    return post(
        api,
        "threads",
        {"title": "Side", "audience": "members", "members": [], "parent_message_id": parent_id},
        token=token,
    )


def row_of(api, message_id):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone())


# ----------------------------------------------------------------------------- replies
def test_a_reply_stays_in_the_thread_quotes_its_target_and_wakes_the_bot_it_answers(api):
    thread = new_thread(api)
    draft = bot_post(api, "bot:ops", thread["id"], "The **draft** is ready for review")
    reply = say(api, thread["id"], "Looks good, ship it", in_reply_to=draft["id"])
    stored = row_of(api, reply["id"])
    assert stored["conversation_id"] == thread["id"] and stored["in_reply_to"] == draft["id"]
    assert stored["restricted"] == 0  # a reply to a plain message is read as any message is
    assert reply["reply_to"]["id"] == draft["id"] and reply["reply_to"]["author"] == "bot:ops"
    assert "**" not in reply["reply_to"]["excerpt"]
    woken = delivery(api, reply["id"], "bot:ops")
    assert woken["reason"] == "reply" and woken["mode"] == "queue" and queued_job(api, woken["carrier_id"]) == "queued"
    [shown] = [m for m in timeline(api, thread["id"], "ben-test")["messages"] if m["id"] == reply["id"]]
    assert shown["reply_to"]["id"] == draft["id"] and shown["reply_to"]["author_name"]


def test_a_reply_to_ticos_own_post_quotes_it_as_tico_never_its_stored_id(api):
    """Replies to Tico's posts once quoted it as "Keeper", the id Tico is stored under
    (hubdb_core.TICO_ACTOR) read as an agent's slug. Tico's post and the quote of it both carry the name "Tico"."""
    thread = new_thread(api)
    ticos = bot_post(api, H.TICO_ACTOR, thread["id"], "Tico Mentions: please take a look")
    reply = say(api, thread["id"], "On it", in_reply_to=ticos["id"])
    shown = {m["id"]: m for m in timeline(api, thread["id"], "ben-test")["messages"]}
    assert shown[ticos["id"]]["sender_name"] == "Tico"
    assert shown[reply["id"]]["reply_to"]["author"] == "keeper"
    assert shown[reply["id"]]["reply_to"]["author_name"] == "Tico"


def test_a_slack_apps_or_unlinked_teammates_post_is_named_by_its_slack_name_never_tico(api):
    """A Slack app's or unlinked Slack teammate's post is stored under Tico's id with the name Slack showed in
    `refs.slack` (slack_threads._write): it and a reply's quote of it carry that name, else "Slack"; never "Tico"."""
    thread = new_thread(api)
    posts = {
        "GitHub": {"app": "B01", "name": "GitHub"},
        "Dana Slack": {"name": "Dana Slack"},
        "Slack": {"app": True},
    }
    for want, slack in posts.items():
        refs = {"slack": {"channel": "C01", "ts": f"1.{len(want)}", "team": "T01", **slack}}
        carried = bot_post(api, H.TICO_ACTOR, thread["id"], f"*{want}*: build passed", refs=refs)
        reply = say(api, thread["id"], "Thanks", in_reply_to=carried["id"])
        shown = {m["id"]: m for m in timeline(api, thread["id"], "ben-test")["messages"]}
        assert shown[carried["id"]]["sender_name"] == want
        assert shown[reply["id"]]["reply_to"]["author_name"] == want


def test_a_bot_is_not_woken_by_a_reply_to_its_own_message(api):
    thread = new_thread(api)
    first = bot_post(api, "bot:ops", thread["id"], "Step one done")
    again = bot_post(api, "bot:ops", thread["id"], "Step two done", in_reply_to=first["id"])
    assert delivery(api, again["id"], "bot:ops") is None


def test_a_reply_target_must_be_in_the_same_roots_open_subtree(api):
    thread = new_thread(api)
    other = new_thread(api, title="Elsewhere")
    there = say(api, other["id"], "Not this thread")
    top = say(api, thread["id"], "Topic")
    side = sub_thread(api, top["id"])
    inside = say(api, side["id"], "A side note")
    for target in (there["id"], "no-such-message"):
        r = api.post(
            f"/api/v2/threads/{thread['id']}/messages", json={"text": "x", "in_reply_to": target}, headers=headers()
        )
        assert r.status_code == 422 and r.json()["error"]["code"] == "reply_target_invalid", r.text
    both = api.post(
        f"/api/v2/threads/{thread['id']}/messages",
        json={"text": "x", "in_reply_to": top["id"], "parent_message_id": top["id"]},
        headers=headers(),
    )
    assert both.status_code == 422, both.text
    # A message in a sub-thread under the root is a fair target; the reply still goes in the root.
    answer = say(api, thread["id"], "Answering the side note", in_reply_to=inside["id"])
    assert row_of(api, answer["id"])["conversation_id"] == thread["id"]
    r = api.patch(f"/api/v2/threads/{side['id']}", json={"archived": True}, headers=headers())
    assert r.status_code == 200, r.text
    closed = api.post(
        f"/api/v2/threads/{thread['id']}/messages", json={"text": "x", "in_reply_to": inside["id"]}, headers=headers()
    )
    assert closed.status_code == 422, closed.text


def test_an_unreadable_target_is_refused_and_its_quote_is_hidden(api, monkeypatch):
    thread = new_thread(api)
    secret = say(api, thread["id"], "Salary numbers")
    reply = say(api, thread["id"], "Noted", in_reply_to=secret["id"])
    real = threads.message_readable
    monkeypatch.setattr(
        threads,
        "message_readable",
        lambda c, v, m, **kw: (
            m.get("id") != secret["id"] if getattr(v, "actor", "") == "human:ben" else real(c, v, m, **kw)
        ),
    )
    r = api.post(
        f"/api/v2/threads/{thread['id']}/messages",
        json={"text": "x", "in_reply_to": secret["id"]},
        headers=headers("ben-test"),
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "reply_target_invalid", r.text
    [shown] = [m for m in timeline(api, thread["id"], "ben-test")["messages"] if m["id"] == reply["id"]]
    assert shown["reply_to"] == {"id": secret["id"], "hidden": True}
    assert "Salary" not in str(shown)


# ----------------------------------------------------------------------------- flat timeline
def test_the_flat_timeline_is_the_open_subtree_in_time_order_paged_by_the_same_cursor(api):
    thread = new_thread(api)
    a = say(api, thread["id"], "A")
    side = sub_thread(api, a["id"])
    b = say(api, side["id"], "B in the side thread")
    c_ = say(api, thread["id"], "C")
    d = say(api, side["id"], "D in the side thread")
    tree = timeline(api, thread["id"])
    assert {m["id"]: m["depth"] for m in tree["messages"] if m.get("seq")}[b["id"]] == 1
    flat = timeline(api, thread["id"], flat=1)
    ids = [m["id"] for m in flat["messages"] if m.get("seq") is not None]
    assert ids == [a["id"], b["id"], c_["id"], d["id"]]
    assert all(m["depth"] == 0 and not m.get("sub_thread") for m in flat["messages"])
    first = timeline(api, thread["id"], flat=1, limit=2)
    assert [m["id"] for m in first["messages"]] == [c_["id"], d["id"]] and first["next_cursor"]
    rest = timeline(api, thread["id"], flat=1, limit=2, cursor=first["next_cursor"])
    assert [m["id"] for m in rest["messages"]] == [a["id"], b["id"]]
    assert "bot_status" in first and "bot_status" not in rest
    # The byte cap ends a page on a whole message and leaves a cursor for the rest.
    small = timeline(api, thread["id"], flat=1, max_bytes=1)
    assert len(small["messages"]) >= 1 and small["next_cursor"]


def test_a_flat_page_has_the_viewers_read_mark_in_the_root_and_each_sub_thread_on_it(api):
    thread = new_thread(api)
    a = say(api, thread["id"], "A")
    side = sub_thread(api, a["id"])
    b = say(api, side["id"], "B in the side thread")
    c_ = say(api, thread["id"], "C")
    assert "read_marks" not in timeline(api, thread["id"], "ben-test")
    assert timeline(api, thread["id"], "ben-test", flat=1)["read_marks"] == {thread["id"]: 0, side["id"]: 0}
    post(api, f"threads/{thread['id']}/read", {"seq": c_["seq"]}, token="ben-test")
    post(api, f"threads/{side['id']}/read", {"seq": b["seq"]}, token="ben-test")
    marks = timeline(api, thread["id"], "ben-test", flat=1)["read_marks"]
    assert marks == {thread["id"]: c_["seq"], side["id"]: b["seq"]}
    # A page with no sub-thread message still has the root's mark.
    assert timeline(api, thread["id"], "ben-test", flat=1, limit=1)["read_marks"] == {thread["id"]: c_["seq"]}


def test_a_flat_timeline_leaves_out_an_archived_sub_thread(api):
    thread = new_thread(api)
    a = say(api, thread["id"], "A")
    side = sub_thread(api, a["id"])
    gone = say(api, side["id"], "Archived side")
    assert api.patch(f"/api/v2/threads/{side['id']}", json={"archived": True}, headers=headers()).status_code == 200
    assert gone["id"] not in [m["id"] for m in timeline(api, thread["id"], flat=1)["messages"]]


# ----------------------------------------------------------------------------- no routing (D14)
def test_a_message_naming_nobody_is_routed_to_nobody(api):
    thread = new_thread(api, members=("human:ben", "bot:ops", "bot:cpo", "bot:assistant"))
    asked = say(api, thread["id"], "Who can look at the budget?")
    plain = say(api, thread["id"], "@ops thanks")
    # Bots follow a chat at mentions: a message naming nobody reaches none of them; an @mention reaches its bot.
    assert all(delivery(api, asked["id"], b) is None for b in ("bot:ops", "bot:cpo", "bot:assistant"))
    assert delivery(api, plain["id"], "bot:ops")["reason"] == "mention"
    by_id = {m["id"]: m for m in timeline(api, thread["id"], "ben-test")["messages"]}
    assert by_id[asked["id"]]["routed"] is None and by_id[plain["id"]]["routed"] is None


# ----------------------------------------------------------------------------- bot status
def machine_for(api, bots=("ops",)):
    machine = runner(api)
    for bot in bots:
        assign(api, machine, bot)
    ready(api, machine, list(bots))
    return machine


def test_a_bot_whose_computer_is_offline_cant_reply_with_a_fix(api):
    machine = machine_for(api)
    thread = new_thread(api)
    say(api, thread["id"], "@ops can you check this?")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at='2020-01-01T00:00:00Z' WHERE runner_id=?", (machine["runner_id"],)
        )
    [row] = bot_status(api, thread["id"])
    assert row["actor"] == "bot:ops" and row["state"] == "cant_reply" and row["detail"]
    assert row["fix"]["href"] == f"/settings/computers?open=computer%3A{machine['runner_id']}"
    page = timeline(api, thread["id"])
    assert page["bot_status"] == [row]
    read = api.get(f"/api/v2/threads/{thread['id']}/bot-status", headers=headers()).json()
    assert read["version"] and page["bot_status_version"] == read["version"]  # nothing moved between the two reads


def test_a_refused_claim_says_why_and_where_to_fix_it(api):
    machine = machine_for(api)
    thread = new_thread(api)
    say(api, thread["id"], "@ops can you check this?")
    store = api.app.state.store
    document = {
        "schema_version": 1,
        "runtimes": {"fake": {"installed": True, "authenticated": "missing"}},
        "bots": {"ops": {"ready": False, "runtime": "fake", "sign_in": "missing", "problems": ["Sign in"]}},
    }
    with store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (H._dump(document), machine["runner_id"]))
    assert post(api, "jobs/claim", {}, token=machine["token"])["attempt"] is None
    with store.transaction() as c:
        queue_refusals.observe(c, store.settings)
        assert queue_refusals.state(c, "ops")["reason"] == "not_ready"
    [row] = bot_status(api, thread["id"])
    assert row["state"] == "cant_reply" and "Test Mac" in row["detail"]
    assert row["fix"] == {"label": "Open sign-ins", "href": "/team/ops?tab=computer"}


def record_refusal(c, machine, reason):
    [job] = c.execute("SELECT id FROM jobs WHERE bot_id='ops' AND state='queued'").fetchall()
    refusal = {"reason": reason, "runner_id": machine["runner_id"], "job": job["id"], "since": H.now()}
    assert queue_refusals.apply(c, ("ops", queue_refusals.state(c, "ops"), refusal))


FIXES = {
    "limit": ("Open Finance", "/company/finance?tab=budgets"),
    "runaway": ("Open Access & Budgets", "/permissions?tab=caps&scope=bot:ops"),
    "draining": ("Fix", "/team/ops?tab=settings"),
    "scoped": ("Open agent settings", "/team/ops?tab=settings"),
    "uncertain": ("Open Runs", "/settings/history"),
}


def test_a_refused_claim_links_to_its_fix_page(api):
    """Each refusal reason, recorded in turn on the one waiting wake, links to the page that fixes it."""
    machine = machine_for(api)
    thread = new_thread(api)
    say(api, thread["id"], "@ops can you check this?")
    for reason, (label, href) in FIXES.items():
        with api.app.state.store.transaction() as c:
            record_refusal(c, machine, reason)
        [row] = bot_status(api, thread["id"])
        assert row["state"] == "cant_reply" and row["code"] == reason
        assert row["fix"] == {"label": label, "href": href}, reason


def test_a_paused_bot_links_to_its_settings(api):
    machine_for(api)
    thread = new_thread(api)
    say(api, thread["id"], "@ops can you check this?")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE id='ops'")
    [row] = bot_status(api, thread["id"])
    assert row["state"] == "cant_reply" and row["code"] == "paused"
    assert row["fix"] == {"label": "Fix", "href": "/team/ops?tab=settings"}


def test_a_checkout_on_another_computer_links_to_that_computer(api):
    machine = machine_for(api)
    home = runner(api, label="Shared computer")
    task = post(api, "tasks", {"title": "Fix the page", "body": "It looks bad.", "owner": "human:ana"})
    comment = post(api, f"tasks/{task['id']}/comments", {"text": "@ops can you check this?"})["comment"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,state,added_by,created_at,computer_id) "
            "VALUES('fixture-tree',?,'worktree','worktree:fixture','present','bot:ops',?,?)",
            (task["id"], H.now(), home["runner_id"]),
        )
        record_refusal(c, machine, "worktree_home")
    [row] = bot_status(api, comment["conversation_id"])
    assert row["state"] == "cant_reply" and row["code"] == "worktree_home"
    assert row["fix"] == {
        "label": "Open Shared computer",
        "href": f"/settings/computers?open=computer%3A{home['runner_id']}",
    }


def test_a_working_bot_names_its_run_and_up_next_never_names_a_place_the_viewer_cannot_read(api):
    machine = machine_for(api)
    private = new_thread(api, members=("bot:ops",), title="Secret plan")
    say(api, private["id"], "@ops draft the plan")
    attempt = claim(api, machine)
    assert attempt
    [working] = bot_status(api, private["id"])
    assert working["state"] == "working" and working["run_id"] == attempt["id"]
    shared = new_thread(api, title="Shared")
    say(api, shared["id"], "@ops and this one", token="ben-test")
    [for_ben] = bot_status(api, shared["id"], "ben-test")
    assert for_ben["state"] == "up_next" and "Secret" not in for_ben["detail"]
    [for_ana] = bot_status(api, shared["id"])
    assert for_ana["state"] == "up_next" and "Secret plan" in for_ana["detail"]


def test_a_task_comment_that_mentions_an_agent_is_named_on_its_status_row_until_it_replies(api):
    """The task's chat draws "got it", then the work, under the comment that woke the agent: the row names it, in the
    comments' own first page too, until the agent replies."""
    machine = machine_for(api)
    task = post(api, "tasks", {"title": "Fix the page", "body": "It looks bad.", "owner": "human:ana"})
    said = post(api, f"tasks/{task['id']}/comments", {"text": "@ops can you see why this page looks bad?"})
    comment = said["comment"]
    thread = comment["conversation_id"]
    [row] = bot_status(api, thread)
    assert row["actor"] == "bot:ops" and row["state"] == "up_next" and row["message_id"] == comment["id"]
    assert timeline(api, thread, comments="true", flat="1")["bot_status"] == [row]
    attempt = claim(api, machine)
    [working] = bot_status(api, thread)
    assert working["state"] == "working" and working["run_id"] == attempt["id"]
    assert working["message_id"] == comment["id"]
    run_post(api, attempt, "bot:ops", thread, "The page loads an old stylesheet.")
    # its run goes on, but it answered the comment
    [after] = bot_status(api, thread)
    assert (after["state"], after["run_id"], after["message_id"]) == ("replied", None, comment["id"])


def test_a_comment_a_run_posted_can_be_edited_and_deleted_by_its_bot(api):
    """A run's post carries `by_run` (hubdb._write_message): it is still a plain comment its author may change. Here a
    run a chat message started comments on a task it was asked about."""
    machine = machine_for(api)
    task = post(api, "tasks", {"title": "Fix the page", "body": "It looks bad.", "owner": "human:ana"})
    say(api, new_thread(api)["id"], "@ops can you note on the task why this page looks bad?")
    attempt = claim(api, machine)
    said = post(api, f"tasks/{task['id']}/comments", {"text": "Old stylesheet."}, token=attempt["token"])["comment"]
    assert H._json(row_of(api, said["id"])["refs"], {})["by_run"] == attempt["id"]
    post(api, f"tasks/{task['id']}/comments/{said['id']}", {"text": "An old stylesheet."}, token=attempt["token"])
    assert row_of(api, said["id"])["edited_at"]
    post(api, f"tasks/{task['id']}/comments/{said['id']}/delete", {}, token=attempt["token"])
    assert row_of(api, said["id"])["deleted_at"]


def test_another_bots_post_naming_a_run_is_not_that_runs_answer(api):
    machine = machine_for(api)
    thread = new_thread(api, members=("human:ben", "bot:ops", "bot:cpo"))
    asked = say(api, thread["id"], "@ops can you check this?")
    attempt = claim(api, machine)
    bot_post(api, "bot:cpo", thread["id"], "Checked: all fine.", refs={"turn_id": attempt["id"]})
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["run_id"], row["message_id"]) == ("working", attempt["id"], asked["id"])


def test_a_run_token_post_naming_another_run_of_its_bot_answers_only_its_own_run(api):
    machine = machine_for(api)
    first = new_thread(api)
    asked = say(api, first["id"], "@ops can you check this?")
    earlier = claim(api, machine)
    end_run(api, machine, earlier)
    other = new_thread(api, title="Elsewhere")
    say(api, other["id"], "@ops and this one?")
    later = claim(api, machine)
    reset = H.RUN.set(later["id"])
    try:  # the later run's tool post, its caller naming the earlier run
        made = bot_post(api, "bot:ops", first["id"], "See the other thread.", refs={"turn_id": earlier["id"]})
    finally:
        H.RUN.reset(reset)
    assert H._json(row_of(api, made["id"])["refs"], {})["by_run"] == later["id"]
    [row] = bot_status(api, first["id"])
    assert (row["state"], row["message_id"]) == ("no_reply", asked["id"])


def test_a_reply_the_reader_cannot_read_does_not_answer_the_wake_for_them(api, monkeypatch):
    machine = machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?")
    attempt = claim(api, machine)
    reply = run_post(api, attempt, "bot:ops", thread["id"], "Checked: the salary numbers are fine.")
    real = threads.message_readable
    monkeypatch.setattr(
        threads,
        "message_readable",
        lambda c, v, m, **kw: (
            m.get("id") != reply["id"] if getattr(v, "actor", "") == "human:ben" else real(c, v, m, **kw)
        ),
    )
    assert bot_status(api, thread["id"])[0]["state"] == "replied"
    [row] = bot_status(api, thread["id"], "ben-test")
    assert (row["state"], row["message_id"]) == ("working", asked["id"])


def test_a_wake_whose_job_is_queued_again_waits_whatever_its_last_run_posted(api):
    machine = machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?")
    attempt = claim(api, machine)
    run_post(api, attempt, "bot:ops", thread["id"], "Looking at it.")
    assert bot_status(api, thread["id"])[0]["state"] == "replied"
    # the run fails and its job goes back to the queue, still naming the run (execution.complete's requeue)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='failed', finished_at=? WHERE id=?", (H.now(), attempt["id"]))
        c.execute("UPDATE jobs SET state='queued' WHERE attempt_id=?", (attempt["id"],))
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["run_id"], row["message_id"]) == ("up_next", None, asked["id"])


def test_two_status_changes_in_the_same_millisecond_read_as_two_versions(api):
    thread = new_thread(api)
    store, at, seen = api.app.state.store, H.now(), []
    for _ in range(2):
        with store.transaction() as c:
            c.execute(
                "INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) "
                "VALUES('threads','bot_status',?1,?1,?2)",
                (thread["id"], at),
            )
        with store.read() as c:
            seen.append(thread_bot_status.version(c, thread["id"]))
    assert isinstance(seen[0], int) and seen[0] < seen[1]


def run_post(api, attempt, bot, thread_id, text):
    """A post the run makes itself, as a tool call: the run's token sets H.RUN for its requests (app.py)."""
    reset = H.RUN.set(attempt["id"])
    try:
        return bot_post(api, bot, thread_id, text)
    finally:
        H.RUN.reset(reset)


def end_run(api, machine, attempt):
    """The run ends done, with no reply."""
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"]}, token=machine["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, token=machine["token"])


def test_wakes_made_in_the_same_instant_keep_the_order_of_their_messages(api):
    machine = machine_for(api)
    thread = new_thread(api)
    first = say(api, thread["id"], "@ops is the launch date set?")
    attempt = claim(api, machine)
    run_post(api, attempt, "bot:ops", thread["id"], "Friday, on the board.")
    end_run(api, machine, attempt)
    second = say(api, thread["id"], "@ops and the budget?")
    end_run(api, machine, claim(api, machine))
    # one clock tick for both (a frozen clock, or the same microsecond), and ids that sort either way round
    for low, high in ((second, first), (first, second)):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE message_deliveries SET created_at=? WHERE recipient='bot:ops'", (H.now(),))
            for message, mark in ((low, "0"), (high, "z")):
                c.execute(
                    "UPDATE message_deliveries SET id=? WHERE message_id=? AND recipient='bot:ops'",
                    (mark + message["id"], message["id"]),
                )
        rows = bot_status(api, thread["id"])
        # the newest ending first: a chat draws an agent's first row, so the later message's ending is the one said
        assert [(r["state"], r["message_id"]) for r in rows] == [("no_reply", second["id"]), ("replied", first["id"])]


def test_a_post_the_run_makes_itself_answers_its_wake_while_the_run_goes_on(api):
    machine = machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?")
    attempt = claim(api, machine)
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["run_id"]) == ("working", attempt["id"])
    # a tool call: its token's request writes the post, recorded as the run's
    reply = say(api, thread["id"], "Checked: all fine.", token=attempt["token"])
    assert H._json(row_of(api, reply["id"])["refs"], {})["by_run"] == attempt["id"]
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["run_id"], row["message_id"]) == ("replied", None, asked["id"])


def test_a_later_post_of_the_bots_that_no_run_of_the_wake_made_leaves_its_row_and_ending(api):
    machine = machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?")
    attempt = claim(api, machine)
    bot_post(api, "bot:ops", thread["id"], "Unrelated: the nightly report is out.")
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["run_id"], row["message_id"]) == ("working", attempt["id"], asked["id"])
    end_run(api, machine, attempt)
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["message_id"]) == ("no_reply", asked["id"])


def test_a_run_from_a_hidden_carrier_that_ends_between_reads_says_so_on_the_message_that_woke_it(api):
    machine = machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?")
    assert delivery(api, asked["id"], "bot:ops")["carrier_id"]  # its run starts from a carrier no timeline shows
    end_run(api, machine, claim(api, machine))
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["message_id"], row["run_id"]) == ("no_reply", asked["id"], None)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET finished_at=? WHERE bot_id='ops'", (H.shift(H.now(), seconds=-61),))
    assert bot_status(api, thread["id"]) == []  # a minute on, the ending is said no more


def test_a_wake_in_a_sub_thread_the_reader_cannot_open_says_nothing_of_the_bot(api):
    machine_for(api)
    thread = new_thread(api)
    top = say(api, thread["id"], "Topic")
    side = sub_thread(api, top["id"])
    say(api, side["id"], "@ops can you check this?")
    with api.app.state.store.transaction() as c:
        # the side thread now belongs to Ana's private task: Ben reads the root, not this
        secret = H.task_create(c, "human:ana", "Plan the launch", "Private.", "human:ana", private=True, lint=False)
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (secret["id"], side["id"]))
    assert [r["actor"] for r in bot_status(api, thread["id"])] == ["bot:ops"]
    assert bot_status(api, thread["id"], "ben-test") == []
    assert timeline(api, thread["id"], "ben-test")["bot_status"] == []


def test_a_bots_post_in_a_sub_thread_the_reader_cannot_open_leaves_their_wake(api):
    machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?", token="ben-test")
    side = sub_thread(api, say(api, thread["id"], "Topic")["id"])
    bot_post(api, "bot:ops", side["id"], "Checked the launch plan.")
    with api.app.state.store.transaction() as c:
        secret = H.task_create(c, "human:ana", "Plan the launch", "Private.", "human:ana", private=True, lint=False)
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (secret["id"], side["id"]))
    [row] = bot_status(api, thread["id"], "ben-test")
    assert (row["state"], row["message_id"]) == ("up_next", asked["id"])


def test_a_run_whose_waking_message_the_reader_cannot_read_is_never_named_to_them(api):
    """Nothing of a run (no row, run id, step or time) to a reader who does not read the message it took: here a
    message of a migrated Home's old shared history, which only its old readers read (threads.legacy_hidden)."""
    machine = machine_for(api)
    thread = new_thread(api)
    with api.app.state.store.read() as c:
        after = E.latest(c)
    asked = say(api, thread["id"], "@ops the old budget, please")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET legacy_audience='shared:gone' WHERE id=?", (asked["id"],))
    attempt = claim(api, machine)
    assert attempt
    assert bot_status(api, thread["id"], "ben-test") == []
    assert timeline(api, thread["id"], "ben-test")["bot_status"] == []
    sent = [
        d
        for _, topic, d in read_as(api, who(api, "ben-test"), after, ("threads",), (thread["id"],))
        if d.get("kind") == "bot_status"
    ]
    assert all(d["bots"] == [] for d in sent) and attempt["id"] not in str(sent)


def test_a_restricted_wake_or_run_is_never_shown_to_a_reader_who_cannot_read_it(api, monkeypatch):
    from backend import task_privacy

    machine = machine_for(api)
    thread = new_thread(api)
    secret = say(api, thread["id"], "@ops the salary numbers, please")
    real = threads.message_readable
    monkeypatch.setattr(
        threads,
        "message_readable",
        lambda c, v, m, **kw: (
            m.get("id") != secret["id"] if getattr(v, "actor", "") == "human:ben" else real(c, v, m, **kw)
        ),
    )
    assert bot_status(api, thread["id"], "ben-test") == []
    monkeypatch.setattr(threads, "message_readable", real)
    attempt = claim(api, machine)
    real_run = task_privacy.attempt_readable
    monkeypatch.setattr(
        task_privacy,
        "attempt_readable",
        lambda c, actor, aid, *a, **kw: False if "ben" in str(actor) else real_run(c, actor, aid, *a, **kw),
    )
    [for_ben] = bot_status(api, thread["id"], "ben-test")
    # the wake is Ben's to see, the run is not: no run id, step or start time
    assert (for_ben["state"], for_ben["run_id"], for_ben["detail"]) == ("working", None, "")
    assert for_ben["since"] == delivery(api, secret["id"], "bot:ops")["created_at"]
    assert for_ben["message_id"] == secret["id"]
    [for_ana] = bot_status(api, thread["id"])
    assert for_ana["run_id"] == attempt["id"]


def test_a_deleted_waking_message_says_nothing_of_the_bot(api):
    machine_for(api)
    thread = new_thread(api)
    said = say(api, thread["id"], "@ops can you check this?")
    assert bot_status(api, thread["id"])
    # gone while its wake is still open: nobody reads it any more
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), said["id"]))
    assert bot_status(api, thread["id"]) == []


def test_a_queued_mention_is_its_own_row_beside_the_bots_other_run_here(api):
    machine = machine_for(api)
    thread = new_thread(api)
    say(api, thread["id"], "@ops draft it")
    attempt = claim(api, machine)
    later = say(api, thread["id"], "@ops and check the totals")
    rows = bot_status(api, thread["id"])
    assert [(r["state"], r["run_id"]) for r in rows] == [("working", attempt["id"]), ("up_next", None)]
    assert rows[1]["message_id"] == later["id"] and rows[0]["message_id"] != later["id"]


def test_a_run_step_moves_the_status_line_again_one_second_after_its_last_change(api):
    """A step writes its root's bot_status once the root's last one is a second old (events.py _STATUS_QUIET), and a
    step inside that second is sent by the trailing catch-up once the second has passed."""
    machine = machine_for(api)
    thread = new_thread(api)
    say(api, thread["id"], "@ops check the tax table")
    attempt = claim(api, machine)
    root = thread["id"]

    def changes():
        with api.app.state.store.read() as c:
            return c.execute(
                "SELECT COUNT(*) FROM changes WHERE topic='threads' AND kind='bot_status' AND subject_id=?", (root,)
            ).fetchone()[0]

    def age_last_status(seconds):
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE changes SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ','now',?) "
                "WHERE topic='threads' AND kind='bot_status' AND subject_id=?",
                (f"-{seconds} seconds", root),
            )

    def step(seq):
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) "
                "VALUES(?,?,'tool','{}',strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (attempt["id"], seq),
            )

    before = changes()
    age_last_status(1.5)
    step(9001)  # the last status is 1.5 s old: this step writes one at once
    assert changes() == before + 1
    age_last_status(0.5)
    step(9002)  # the last one is half a second old: this step is held back
    assert changes() == before + 1
    age_last_status(1.5)  # the trailing catch-up sends the held step once that second has passed
    with api.app.state.store.transaction() as c:
        roots = thread_bot_status.trailing_roots(c)
        assert roots == [root]
        assert thread_bot_status.send_trailing(c, roots) == 1
    assert changes() == before + 2


def test_bot_status_goes_live_only_to_the_roots_readers(api):
    machine_for(api)
    thread = new_thread(api)
    with api.app.state.store.read() as c:
        after = E.latest(c)
    say(api, thread["id"], "@ops can you check this?")

    def sent(token):
        return [
            d
            for _, topic, d in read_as(api, who(api, token), after, ("threads",), (thread["id"],))
            if topic == "threads" and d.get("kind") == "bot_status"
        ]

    ben = sent("ben-test")
    assert ben and ben[-1]["thread_id"] == thread["id"] and ben[-1]["bots"][0]["actor"] == "bot:ops"
    assert ben[-1]["version"]
    assert sent("cara-test") == []


def test_at_most_five_bots_oldest_wait_first(api):
    bots = ("ops", "cpo", "assistant", "finance", "product-design", "doc-updater")
    machine_for(api, bots)
    thread = new_thread(api, members=("human:ben", *("bot:" + b for b in bots)))
    for bot in bots:
        say(api, thread["id"], f"@{bot} please look")
    rows = bot_status(api, thread["id"])
    assert len(rows) == thread_bot_status.MAX_BOTS
    assert [r["since"] for r in rows] == sorted(r["since"] for r in rows)
    assert rows[0]["actor"] == "bot:ops"


def test_a_reader_of_only_a_migrated_homes_old_history_gets_no_bot_status(api, monkeypatch):
    machine_for(api)
    thread = new_thread(api)
    with api.app.state.store.read() as c:
        after = E.latest(c)
    say(api, thread["id"], "@ops can you check this?")
    assert bot_status(api, thread["id"], "ben-test")
    monkeypatch.setattr(threads, "legacy_reader_only", lambda c, v, row: getattr(v, "actor", "") == "human:ben")
    assert bot_status(api, thread["id"], "ben-test") == []
    assert timeline(api, thread["id"], "ben-test")["bot_status"] == []
    assert bot_status(api, thread["id"])  # the Home's own readers still see it
    sent = [
        d for _, topic, d in read_as(api, who(api, "ben-test"), after, ("threads",)) if d.get("kind") == "bot_status"
    ]
    assert sent == []


def test_a_message_to_one_bot_that_names_another_is_only_the_first_bots_input(api):
    machine = machine_for(api, ("ops", "cpo"))
    thread = new_thread(api, members=("human:ben", "bot:ops", "bot:cpo"))
    say(api, thread["id"], "@ops draft it")
    attempt = claim(api, machine, "ops")
    assert attempt
    both = say(api, thread["id"], "@ops and ask @cpo to check")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (attempt["id"], both["id"])
        )
        # as execution folds a queued message into a running turn: its job is that turn's input
        c.execute(
            "UPDATE jobs SET state='input', attempt_id=?1 WHERE message_id=(SELECT carrier_id FROM message_deliveries "
            "WHERE message_id=?2 AND recipient='bot:ops')",
            (attempt["id"], both["id"]),
        )
    rows = {r["actor"]: r for r in bot_status(api, thread["id"])}
    assert rows["bot:ops"]["run_id"] == attempt["id"]
    assert rows["bot:cpo"]["run_id"] != attempt["id"] and rows["bot:cpo"]["state"] != "working"


def test_fifty_newer_wakes_the_reader_cannot_read_never_hide_one_they_can(api, monkeypatch):
    machine_for(api)
    thread = new_thread(api)
    public = say(api, thread["id"], "@ops can you check this?")
    hidden = say(api, thread["id"], "@ops and the salary numbers")
    with api.app.state.store.transaction() as c:
        clone_wakes(c, hidden["id"], 50, "p")
    real = threads.message_readable
    monkeypatch.setattr(
        threads,
        "message_readable",
        lambda c, v, m, **kw: (
            not str(m.get("id")).startswith(hidden["id"])
            if getattr(v, "actor", "") == "human:ben"
            else real(c, v, m, **kw)
        ),
    )
    [row] = bot_status(api, thread["id"], "ben-test")
    assert (row["state"], row["message_id"]) == ("up_next", public["id"])
    [row] = bot_status(api, thread["id"])
    assert row["message_id"].startswith(hidden["id"])  # Ana reads them all: her row names the newest


def test_an_offline_outside_agent_is_waited_on_without_a_job(api, monkeypatch):
    from backend import agents

    thread = new_thread(api)
    say(api, thread["id"], "@ops can you check this?")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops'")
    assert bot_status(api, thread["id"]) == []  # a bot here: its turn ended, nothing waits
    with api.app.state.store.transaction() as c:
        assert c.execute("UPDATE bot_settings SET harness='hermes' WHERE bot_id='ops'").rowcount == 1
    monkeypatch.setattr(agents, "presence", lambda c, bot, *a, **kw: {"online": False} if bot == "ops" else None)
    [row] = bot_status(api, thread["id"])
    assert row["actor"] == "bot:ops" and row["state"] == "cant_reply" and row["detail"] == thread_bot_status.OFFLINE


def clone_wakes(c, message_id, count, tag):
    """`count` copies of a person's message and its open wakes, as one root's long backlog: new ids, and new seqs from
    the stamp trigger."""

    def columns(table):
        return [r[1] for r in c.execute(f"PRAGMA table_info({table})") if r[1] != "id"]

    m, d = columns("messages"), columns("message_deliveries")
    for n in range(count):
        new = f"{message_id}-{tag}-{n}"
        c.execute(
            f"INSERT INTO messages(id,{','.join(m)}) SELECT ?,{','.join(m)} FROM messages WHERE id=?", (new, message_id)
        )
        picked = ["?" if col == "message_id" else col for col in d]
        c.execute(
            f"INSERT INTO message_deliveries(id,{','.join(d)}) SELECT ?||recipient,{','.join(picked)} "
            "FROM message_deliveries WHERE message_id=?",
            (new + ":", new, message_id),
        )
    # a copy shares its source's origin, which marks it restricted (threads_messages_stamp): the backlog is of plain
    # messages, as people's are
    c.execute("UPDATE messages SET restricted=0 WHERE id LIKE ?", (f"{message_id}-{tag}-%",))


def test_a_thousand_open_wakes_for_one_bot_are_read_in_a_bounded_number_of_statements(api):
    machine_for(api)
    thread = new_thread(api)
    first = say(api, thread["id"], "@ops can you check this?")
    store = api.app.state.store
    ana = who(api, "ana-test")
    with store.transaction() as c:
        clone_wakes(c, first["id"], 1000, "a")

    def read():
        seen = []
        viewer = threads.viewer(None, ana)  # fresh: its per-read caches start empty each time
        with store.read() as c:
            c.set_trace_callback(seen.append)
            found = thread_bot_status.candidates(c, viewer, thread["id"])
            c.set_trace_callback(None)
        return found, len(seen)

    found, statements = read()
    assert {w["recipient"] for w in found} == {"bot:ops"} and len(found) == 1001
    # the bots, the wakes with their jobs and runs, their messages (checked as a timeline checks them)
    assert statements <= 16, statements
    with store.transaction() as c:
        clone_wakes(c, first["id"], 1000, "b")
    found, more_statements = read()
    assert len(found) == 2001 and more_statements == statements


def test_a_long_history_of_closed_wakes_is_never_read_again(api):
    """Five hundred wakes whose runs ended long ago, an outside agent's among them that it read: a status read reads none
    of them, in SQL or in Python."""
    machine = machine_for(api)
    thread = new_thread(api)
    first = say(api, thread["id"], "@ops can you check this?")
    end_run(api, machine, claim(api, machine))
    store = api.app.state.store
    ana = who(api, "ana-test")
    with store.transaction() as c:
        c.execute("UPDATE attempts SET finished_at=? WHERE bot_id='ops'", (H.shift(H.now(), seconds=-3600),))
        # now an outside agent's, which read every carrier it got
        assert c.execute("UPDATE bot_settings SET harness='hermes' WHERE bot_id='ops'").rowcount == 1
        c.execute("UPDATE messages SET delivered_at=?1, read_at=?1 WHERE recipient_id='bot:ops'", (H.now(),))

    def read():
        steps, statements = [0], []
        viewer = threads.viewer(None, ana)
        with store.read() as c:
            c.set_trace_callback(statements.append)
            c.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1), 100)
            try:
                return thread_bot_status.status(c, viewer, thread["id"]), steps[0], len(statements)
            finally:
                c.set_progress_handler(None, 0)
                c.set_trace_callback(None)

    rows, steps, statements = read()
    assert rows == []
    with store.transaction() as c:
        clone_wakes(c, first["id"], 500, "old")
    rows, more_steps, more_statements = read()
    assert rows == [] and more_statements == statements
    assert more_steps - steps <= 5, (steps, more_steps)  # each step is 100 SQLite instructions


def test_an_sse_status_read_with_several_runs_going_reads_a_fixed_number_of_statements(api, monkeypatch):
    """The `threads` stream's status for an authenticated reader: one access map and one provenance read for every
    run, then one step read per run shown."""
    bots = ("ops", "cpo", "finance")
    machine = machine_for(api, bots)
    thread = new_thread(api, members=("human:ben", *("bot:" + b for b in bots)))
    with api.app.state.store.read() as c:
        after = E.latest(c)
    counts, real = [], thread_bot_status.status

    def counted(c, v, root):
        seen = []
        c.set_trace_callback(seen.append)
        try:
            return real(c, v, root)
        finally:
            c.set_trace_callback(None)
            counts.append(len(seen))

    monkeypatch.setattr(thread_bot_status, "status", counted)

    def sent():
        return [
            d
            for _, topic, d in read_as(api, who(api, "ben-test"), after, ("threads",), (thread["id"],))
            if d.get("kind") == "bot_status"
        ][-1]["bots"]

    per = []
    for n, bot in enumerate(bots, 1):
        say(api, thread["id"], f"@{bot} please look")
        assert claim(api, machine, bot)
        counts.clear()
        rows = sent()
        assert [(r["state"], bool(r["run_id"])) for r in rows] == [("working", True)] * n
        per.append(counts[-1])
    # each run adds at most its bot's outside-agent check and its step, never a re-read of the others (measured: 20, 21, 23)
    assert per[0] <= 22 and all(b - a <= 2 for a, b in zip(per, per[1:])), per


def test_a_thought_after_a_tool_reads_as_thinking():
    import sqlite3

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE attempt_events(attempt_id TEXT, seq INTEGER, kind TEXT, payload TEXT, created_at TEXT)")
    briefs_schema(c)

    def add(seq, kind, payload):
        c.execute("INSERT INTO attempt_events VALUES('a', ?, ?, ?, '2026-11-04T00:00:00.000Z')", (seq, kind, payload))

    add(1, "tool", '{"tool": "Bash", "status": "completed", "summary": "npm", "item_id": "t1"}')
    add(2, "delta", '{"delta_kind": "thought", "text": "Checking what failed"}')
    assert thread_bot_status._step(c, "a") == thread_bot_status.THINKING
    add(3, "tool", '{"tool": "Bash", "status": "started", "summary": "git", "item_id": "t2"}')
    assert thread_bot_status._step(c, "a") != thread_bot_status.THINKING


def test_deferred_and_digest_deliveries_report_deferred_status_and_clear_when_settled(api):
    """A deferred or digest human message reports `deferred` in bot_status (with deadline when set), emits a
    `bot_status` change, and clears once carried or delivered."""
    from backend import delivery as D

    store = api.app.state.store
    dm = post(api, "threads/dm", {"members": ["bot:ops"], "private": True})
    dm_id = dm["id"]
    with store.read() as c:
        before = E.latest(c)
    msg = post(
        api,
        f"threads/{dm_id}/messages",
        {"text": "read this on your next wake", "delivery": "defer", "defer_for": "2h"},
    )
    rows = bot_status(api, dm_id)
    assert len(rows) == 1
    assert rows[0]["actor"] == "bot:ops"
    assert rows[0]["state"] == "deferred"
    assert rows[0]["detail"] == thread_bot_status.DEFERRED
    assert rows[0]["until"] is not None
    assert rows[0]["message_id"] == msg["id"]
    with store.read() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM changes WHERE seq>? AND topic='threads' AND kind='bot_status' AND subject_id=?",
                (before, dm_id),
            ).fetchone()[0]
            > 0
        )
        after_defer = E.latest(c)
    # Carrying the deferral settles it and clears the deferred status row live.
    with store.transaction() as c:
        D.carried(c, "ops", "att-carry", [dm_id])
    assert bot_status(api, dm_id) == []
    with store.read() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM changes WHERE seq>? AND topic='threads' AND kind='bot_status' AND subject_id=?",
                (after_defer, dm_id),
            ).fetchone()[0]
            > 0
        )
    # A digest follower gets `deferred` with the digest detail, clearing once delivered.
    thread = new_thread(api, members=("bot:ops", "bot:cpo"))
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,updated_at) "
            "VALUES('f-cpo',?, 'bot:cpo', 1, 'digest', 'manual', 0, ?, ?)",
            (thread["id"], H.now(), H.now()),
        )
    digest_msg = say(api, thread["id"], "FYI for the daily roundup")
    rows = bot_status(api, thread["id"])
    assert len(rows) == 1
    assert rows[0]["actor"] == "bot:cpo"
    assert rows[0]["state"] == "deferred"
    assert rows[0]["detail"] == thread_bot_status.DIGEST
    assert rows[0]["until"] is None
    assert rows[0]["message_id"] == digest_msg["id"]
    with store.transaction() as c:
        c.execute(
            "UPDATE message_deliveries SET state='delivered', updated_at=? WHERE message_id=? AND recipient='bot:cpo'",
            (H.now(), digest_msg["id"]),
        )
    assert bot_status(api, thread["id"]) == []
