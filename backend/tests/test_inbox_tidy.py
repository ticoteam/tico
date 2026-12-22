"""The Inbox's fixed cleanup rules (backend/inbox_tidy.py), with no model asked: an agent-raised thread quiet for
AGENT_QUIET_DAYS is marked Done at its version and comes back on its next message; mail quiet for MAIL_QUIET_DAYS goes
to Hidden; a thread about a finished task leaves, unless a person @'d the reader after it finished. A person's @, a
pinned item and a snoozed one are never touched, and a snooze's wake counts as activity. Fictional people only: ana (the reader), ben, cara; finance (a bot)."""

from datetime import datetime, timedelta, timezone

from backend import hubdb as H
from backend import inbox_rank as R
from backend import task_engine as E
from backend import inbox_threads as IT
from backend import inbox_tidy as T
from backend import threads
from backend.tests.helpers.api import get, put, setup_attempt
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def stamp(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def age(api, root, days):
    """Move every message of the root's tree, and the tree's activity, `days` into the past."""
    at = stamp(days)
    with api.app.state.store.transaction() as c:
        ids = [root] + [r[0] for r in c.execute("SELECT id FROM conversations WHERE root_id=?", (root,))]
        for cid in ids:
            c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (at, cid))
            c.execute("UPDATE conversations SET last_message_at=?, created_at=? WHERE id=?", (at, at, cid))


def lane(api, section="main"):
    body = get(api, f"inbox?lane=threads&section={section}", token="ana-test")
    return {i["thread_id"] for i in body["items"] if i["lane"] == "threads"}


def mark_of(api, root):
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT state, at_version FROM inbox_marks WHERE person_id='human:ana' AND item_ref=?", ("thread:" + root,)
        ).fetchone()
    return dict(row) if row else None


def version(api, root):
    with api.app.state.store.read() as c:
        return IT.versions(c, [root])[root]


def bot_at(api, title):
    root = members_thread(api, title=title)
    say(api, root, f"@ana {title} is ready.", actor="bot:finance")
    return root


def mail(days, **fields):
    created = (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return R.Item(item_ref="mail:b:t", lane="mail", created_at=created, item_version="m1", **fields)


def test_mail_quiet_for_thirty_days_goes_to_hidden_unless_pinned_or_snoozed():
    assert R.section(mail(R.MAIL_QUIET_DAYS - 1), None, NOW) == "main"
    assert R.section(mail(R.MAIL_QUIET_DAYS), None, NOW) == "hidden"
    assert R.section(mail(R.MAIL_QUIET_DAYS + 12), R.Mark(pinned=True), NOW) == "main", "a pin keeps it"
    until = (NOW + timedelta(days=1)).isoformat()
    assert R.section(mail(R.MAIL_QUIET_DAYS + 12), R.Mark("snoozed", until, "m1"), NOW) == "snoozed"
    woke = (NOW - timedelta(days=2)).isoformat()
    assert R.section(mail(R.MAIL_QUIET_DAYS + 12), R.Mark("snoozed", woke, "m1"), NOW) == "main", "a wake is activity"
    long_ago = (NOW - timedelta(days=R.MAIL_QUIET_DAYS)).isoformat()
    assert R.section(mail(R.MAIL_QUIET_DAYS + 12), R.Mark("snoozed", long_ago, "m1"), NOW) == "hidden"
    old_task = R.Item("ask:v:r", "tasks", (NOW - timedelta(days=90)).isoformat(), "v1")
    assert R.section(old_task, None, NOW) == "main", "only mail goes quiet by age here"


def test_an_agent_thread_quiet_for_ten_days_is_marked_done_and_its_next_message_brings_it_back(api):
    setup_attempt(api, "finance")
    quiet = bot_at(api, "Doc Updater can't read #rental-sales")
    fresh = bot_at(api, "Fresh numbers")
    person = members_thread(api, title="From Cara")
    say(api, person, "@ana a word on the lease?")
    for root in (quiet, person):
        age(api, root, T.AGENT_QUIET_DAYS + 1)

    listed = lane(api)
    assert quiet not in listed and fresh in listed
    assert person in listed, "a person's @ is never touched, however old"
    assert mark_of(api, quiet) == {"state": "done", "at_version": version(api, quiet)}
    assert mark_of(api, person) is None and mark_of(api, fresh) is None
    with api.app.state.store.read() as c:
        event = c.execute(
            "SELECT detail FROM events WHERE action='inbox.auto_cleared' AND target=?", ("thread:" + quiet,)
        ).fetchone()
    assert event is not None and '"agent_quiet"' in event[0]
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == len(listed)

    say(api, quiet, "@ana still can't read it.", actor="bot:finance")
    assert quiet in lane(api), "a new message is a new version: the Done lapses"


def test_the_quiet_rule_leaves_pinned_and_snoozed_agent_threads_alone_and_counts_agree(api):
    setup_attempt(api, "finance")
    pinned, snoozed, quiet = bot_at(api, "Pinned"), bot_at(api, "Snoozed"), bot_at(api, "Quiet")
    put(api, "inbox/marks", {"item_ref": "thread:" + pinned, "pinned": True}, token="ana-test")
    until = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    put(
        api,
        "inbox/marks",
        {
            "item_ref": "thread:" + snoozed,
            "state": "snoozed",
            "until": until,
            "expected_version": version(api, snoozed),
        },
        token="ana-test",
    )
    for root in (pinned, snoozed, quiet):
        age(api, root, T.AGENT_QUIET_DAYS + 3)

    count = get(api, "inbox/count", token="ana-test")["lanes"]["threads"]
    assert lane(api) == {pinned} and count == 1, "the count leaves the quiet one out before any read marks it"
    assert lane(api, "snoozed") == {snoozed}
    assert mark_of(api, snoozed)["state"] == "snoozed" and mark_of(api, quiet)["state"] == "done"


def test_a_finished_tasks_thread_leaves_unless_a_person_ats_the_reader_after_it_finished(api):
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        by_bot = H.task_create(c, "human:ben", "Budget review", "Details.", "human:ben", lint=False)
        by_person = H.task_create(c, "human:ben", "Lease review", "Details.", "human:ben", lint=False)
    bot_root, person_root = by_bot["conversation_id"], by_person["conversation_id"]
    with api.app.state.store.transaction() as c:
        for tid in (by_bot["id"], by_person["id"]):
            E.move(c, tid, E.DONE, "human:ben", "Shipped")
        threads.post(c, "bot:finance", bot_root, "@ana the budget total needs your check.")
        threads.post(c, "human:ben", person_root, "@ana one more thing on the lease.")

    listed = lane(api)
    assert bot_root not in listed, "an agent's @ on a finished task leaves with the task"
    assert person_root in listed, "a person's @ made after the task finished stays"
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == len(listed)


def test_an_agent_root_whose_newest_message_is_about_a_finished_task_leaves_and_returns_if_it_reopens(api):
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ben", "PostHog keys", "Details.", "human:ben", lint=False)
        chat = threads.dm(c, "human:ana", ["bot:finance"], title="Finance")["id"]
        threads.post(c, "bot:finance", chat, "Are the three PostHog API keys the same key?", refs={"task": task["id"]})
    assert chat in lane(api)
    with api.app.state.store.transaction() as c:
        E.move(c, task["id"], E.CLOSED, "human:ben", "No longer needed")
    assert chat not in lane(api)
    with api.app.state.store.transaction() as c:
        E.move(c, task["id"], E.REOPEN, "human:ben", "One more pass")
    assert chat in lane(api), "nothing was written: the rule reads the task each time"


def test_a_woken_snooze_brings_an_agent_thread_back_and_the_quiet_window_runs_from_the_wake(api):
    setup_attempt(api, "finance")
    root, other = bot_at(api, "Snoozed a while"), bot_at(api, "Other")
    until = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    put(
        api,
        "inbox/marks",
        {"item_ref": "thread:" + root, "state": "snoozed", "until": until, "expected_version": version(api, root)},
        token="ana-test",
    )
    age(api, root, T.AGENT_QUIET_DAYS + 5)
    with api.app.state.store.transaction() as c:  # the snooze woke an hour ago
        c.execute("UPDATE inbox_marks SET until=? WHERE item_ref=?", (stamp(1 / 24), "thread:" + root))
    put(api, "inbox/marks", {"item_ref": "thread:" + other, "pinned": True}, token="ana-test")  # a write collects
    assert mark_of(api, root)["state"] == "snoozed", "a woken thread snooze is kept for the cleanup rules"
    assert root in lane(api), "back in the main list when it wakes, not marked Done"
    assert mark_of(api, root)["state"] == "snoozed"

    with api.app.state.store.transaction() as c:  # woke longer ago than the quiet window
        c.execute("UPDATE inbox_marks SET until=? WHERE item_ref=?", (stamp(T.AGENT_QUIET_DAYS + 1), "thread:" + root))
    assert root not in lane(api)
    assert mark_of(api, root)["state"] == "done"


def test_a_pinned_thread_stays_when_its_task_finishes(api):
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ben", "Budget review", "Details.", "human:ben", lint=False)
    root = task["conversation_id"]
    say(api, root, "@ana the budget total needs your check.", actor="bot:finance")
    put(api, "inbox/marks", {"item_ref": "thread:" + root, "pinned": True}, token="ana-test")
    with api.app.state.store.transaction() as c:
        E.move(c, task["id"], E.DONE, "human:ben", "Shipped")
    assert root in lane(api), "a pin keeps it"


def _walked(monkeypatch):
    """The roots the Inbox's walk reads (thread_rail._walk) from here on; a listed root not among them came in through
    the open @s on task threads (`extra`)."""
    walked = []
    real_walk = IT.R._walk
    monkeypatch.setattr(
        IT.R, "_walk", lambda *a, **k: (walked.append(it["row"]["id"]) or it for it in real_walk(*a, **k))
    )
    return walked


def _all_read(api, root):
    from backend.auth import Identity

    with api.app.state.store.transaction() as c:
        v = threads.viewer(api.app.state.auth, Identity("human:ana", "owner", "ana@acme.example"))
        threads.mark_all_read(c, v, root)


def test_an_open_at_made_before_the_task_finished_leaves_from_the_walk_and_from_the_task_at_route(api, monkeypatch):
    """Two @s of Ana by a person while the tasks were open, neither answered: one in a task's own thread, which a later
    word there (not an @ of Ana) would bring back into the walk, and one in a task's sub-thread with everything read,
    which only the open-@ route raises. Once the tasks finish, both leave, the first without the walk reading it, and
    the count agrees."""
    with api.app.state.store.transaction() as c:
        walk_task = H.task_create(c, "human:ben", "Budget review", "Details.", "human:ben", lint=False)
        extra_task = H.task_create(c, "human:ben", "Lease review", "Details.", "human:ben", lint=False)
    walk_root, extra_root = walk_task["conversation_id"], extra_task["conversation_id"]
    say(api, walk_root, "@ana can you check the total?", actor="human:cara")
    first = say(api, extra_root, "Draft is up.", actor="human:ben")
    with api.app.state.store.transaction() as c:
        sub = threads.sub_thread(c, "human:ben", first["id"])["id"]
    say(api, sub, "@ana can you approve?", actor="human:ben")
    _all_read(api, extra_root)
    walked = _walked(monkeypatch)
    listed = lane(api)
    assert {walk_root, extra_root} <= listed
    assert walk_root in walked, "the walk read it"
    assert extra_root not in walked, "the sub-thread's @ came in through the open-@ route"

    with api.app.state.store.transaction() as c:
        for tid in (walk_task["id"], extra_task["id"]):
            E.move(c, tid, E.DONE, "human:ben", "Shipped")
    say(api, walk_root, "Thanks all.", actor="human:ben")  # a word after it finished: something new there
    walked.clear()
    listed = lane(api)
    assert walk_root not in walked, "a finished task's thread is set aside before the walk"
    assert walk_root not in listed and extra_root not in listed
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == len(listed)


def test_on_the_task_at_route_a_persons_at_after_it_finished_stays_and_an_agents_leaves(api, monkeypatch):
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        by_person = H.task_create(c, "human:ben", "Lease review", "Details.", "human:ben", lint=False)
        by_bot = H.task_create(c, "human:ben", "Budget review", "Details.", "human:ben", lint=False)
    roots = {}
    for task, who in ((by_person, "human:ben"), (by_bot, "bot:finance")):
        root = task["conversation_id"]
        first = say(api, root, "Draft is up.", actor="human:ben")
        with api.app.state.store.transaction() as c:
            roots[who] = (root, threads.sub_thread(c, "human:ben", first["id"])["id"])
            E.move(c, task["id"], E.DONE, "human:ben", "Shipped")
    for who, (root, sub) in roots.items():
        say(api, sub, "@ana one more thing here.", actor=who)
        _all_read(api, root)
    walked = _walked(monkeypatch)

    listed = lane(api)
    assert roots["human:ben"][0] in listed and roots["human:ben"][0] not in walked
    assert roots["bot:finance"][0] not in listed
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == len(listed)


def test_a_persons_at_after_the_task_finished_keeps_only_its_own_root(api):
    """Two roots about one task (its room, and an older chat filed against it): a person's @ of Ana in one after the
    task finished keeps that one; an agent's @ in the other does not ride along."""
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ben", "Budget review", "Details.", "human:ben", lint=False)
    room = task["conversation_id"]
    older = members_thread(api, members=("human:ana", "human:ben"), title="Budget chat")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (task["id"], older))
        E.move(c, task["id"], E.DONE, "human:ben", "Shipped")
    say(api, room, "@ana one more thing on the budget.", actor="human:ben")
    say(api, older, "@ana the total needs your check.", actor="bot:finance")

    listed = lane(api)
    assert room in listed and older not in listed
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == len(listed)
