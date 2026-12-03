"""Goals: every node on the org chart says what it is for; colours, not percentages; KPIs anyone
may log."""

from backend.tests.helpers.api import get, post  # noqa: F401


def company_goal(api, title="Grow revenue 30% this year"):
    return post(api, "goals", {"title": title, "owner": "company"})["goal"]


def test_company_goals_are_the_owners_and_a_sub_goal_gets_its_first_colour_from_its_owner(api):
    top = company_goal(api)
    assert top["status"] is None and top["parent_id"] is None and top["owner_id"] == "company"
    # Only the owner of the environment sets a company goal, and it supports nothing.
    post(api, "goals", {"title": "Ship faster", "owner": "company"}, token="ben-test", expected=403)
    post(api, "goals", {"title": "Nested", "owner": "company", "parent_id": top["id"]}, expected=422)
    # Ben sets his own goal under it: no colour yet.
    mine = post(
        api, "goals", {"title": "Ship the rental stats page", "owner": "me", "parent_id": top["id"]}, token="ben-test"
    )["goal"]
    assert mine["owner_id"] == "human:ben" and mine["status"] is None and mine["chain"][0]["id"] == top["id"]
    # Its owner gives it the first colour by hand, with a sentence; no one above has to agree first.
    post(api, f"goals/{mine['id']}/status", {"status": "green"}, token="ben-test", expected=422)
    first = post(
        api,
        f"goals/{mine['id']}/status",
        {"status": "green", "note": "Design is done, build starts Monday."},
        token="ben-test",
    )["goal"]
    assert first["status"] == "green" and first["status_by_id"] == "human:ben" and first["status_at"]
    # From then on the owner sets the colour, and the history says who said what.
    yellow = post(
        api, f"goals/{mine['id']}/status", {"status": "yellow", "note": "Backend is late."}, token="ben-test"
    )["goal"]
    assert yellow["status"] == "yellow"
    assert [e["new"] for e in yellow["events"] if e["field"] == "status"] == ["green", "yellow"]
    # Ana owns the parent, so she may still set it; Cara is neither the owner nor above him.
    post(api, f"goals/{mine['id']}/status", {"status": "red", "note": "Ana's call."}, expected=200)
    post(api, f"goals/{mine['id']}/status", {"status": "red", "note": "Nope."}, token="cara-test", expected=403)


def test_a_finished_goal_is_reopened_by_whoever_may_set_its_colour_and_undo_puts_its_colour_back(api):
    top = company_goal(api)
    mine = post(
        api, "goals", {"title": "Ship the rental stats page", "owner": "me", "parent_id": top["id"]}, token="ben-test"
    )["goal"]
    post(api, f"goals/{mine['id']}/status", {"status": "green", "note": "Design is done."})
    post(api, f"goals/{mine['id']}/status", {"status": "yellow", "note": "Backend is late."}, token="ben-test")
    # Only a finished goal is reopened.
    post(api, f"goals/{mine['id']}/reopen", {"status": "green", "note": "Back on"}, token="ben-test", expected=422)
    post(api, f"goals/{mine['id']}/status", {"status": "dropped", "note": ""}, token="ben-test")
    # Cara may not set its colour, so she may not reopen it; a reason is required.
    post(api, f"goals/{mine['id']}/reopen", {"status": "green", "note": "Mine now"}, token="cara-test", expected=403)
    post(api, f"goals/{mine['id']}/reopen", {"status": "green", "note": ""}, token="ben-test", expected=422)
    set_at = [e for e in get(api, f"goals/{mine['id']}")["goal"]["events"] if e["new"] == "yellow"][-1]["created_at"]
    # Undo puts back what the history says it had, whatever the page sends: Ben's colour, note and time, though
    # Ana pressed it, and the history says who undid it.
    back = post(api, f"goals/{mine['id']}/reopen", {"status": "green", "note": "Fine", "undo": True})["goal"]
    assert (back["status"], back["status_note"], back["status_source"]) == ("yellow", "Backend is late.", "person")
    assert (back["status_by_id"], back["status_at"]) == ("human:ben", set_at)
    assert back["rank"] is not None
    last = [e for e in back["events"] if e["field"] == "status"][-1]
    assert (last["actor"], last["old"], last["new"], last["note"]) == ("human:ana", "dropped", "yellow", "Undo remove")
    # Done, then reopened with a new colour and one line why.
    post(api, f"goals/{mine['id']}/status", {"status": "done", "note": ""}, token="ben-test")
    again = post(api, f"goals/{mine['id']}/reopen", {"status": "red", "note": "The launch slipped"}, token="ben-test")[
        "goal"
    ]
    assert (again["status"], again["status_by_id"], again["status_note"]) == ("red", "human:ben", "The launch slipped")
    last = [e for e in again["events"] if e["field"] == "status"][-1]
    assert (last["old"], last["new"], last["note"]) == ("done", "red", "Reopened: The launch slipped")
    # Undo is for a removed goal only; a done one is reopened with a reason.
    post(api, f"goals/{mine['id']}/status", {"status": "done", "note": ""}, token="ben-test")
    post(api, f"goals/{mine['id']}/reopen", {"undo": True}, token="ben-test", expected=422)


def test_a_sub_goal_with_no_colour_is_reopened_with_one_by_its_owner(api):
    top = company_goal(api)
    mine = post(
        api, "goals", {"title": "Ship the rental stats page", "owner": "me", "parent_id": top["id"]}, token="ben-test"
    )["goal"]
    post(api, f"goals/{mine['id']}/status", {"status": "dropped", "note": ""}, token="ben-test")
    # Its owner brings it back with its first colour and a reason; nobody above has to accept it first.
    back = post(api, f"goals/{mine['id']}/reopen", {"status": "green", "note": "Back on"}, token="ben-test")["goal"]
    assert back["status"] == "green" and back["status_source"] == "person" and back["status_by_id"] == "human:ben"


def test_reopening_with_auto_puts_back_the_colour_it_had_and_undo_gives_none_when_it_never_had_one(api):
    top = company_goal(api)
    sub = post(
        api, "goals", {"title": "Ship the rental stats page", "owner": "me", "parent_id": top["id"]}, token="ben-test"
    )["goal"]
    post(api, f"goals/{sub['id']}/status", {"status": "dropped", "note": ""}, token="ben-test")
    # Undo gives a goal that never had a colour none, whatever the page sends.
    back = post(
        api, f"goals/{sub['id']}/reopen", {"status": "green", "note": "Back on", "undo": True}, token="ben-test"
    )["goal"]
    assert back["status"] is None and back["status_source"] == "auto"
    # A goal the Strategy Owner coloured gets that colour back when the arithmetic has nothing new to say.
    post(api, f"goals/{sub['id']}/status", {"status": "green", "note": "Set by hand."})
    post(api, f"goals/{sub['id']}/status/auto", {})
    post(api, f"goals/{sub['id']}/status", {"status": "dropped", "note": ""}, token="ben-test")
    auto = post(api, f"goals/{sub['id']}/reopen", {"status": "auto", "note": "Removed by mistake"}, token="ben-test")[
        "goal"
    ]
    assert auto["status_source"] == "auto" and auto["status"] is not None and auto["status"] != "dropped"
    # A colour handed back to the Strategy Owner before the removal comes back automatic, not as the hand-set one.
    post(api, f"goals/{sub['id']}/status", {"status": "dropped", "note": ""}, token="ben-test")
    undone = post(api, f"goals/{sub['id']}/reopen", {"undo": True}, token="ben-test")["goal"]
    assert (undone["status"], undone["status_source"]) == (auto["status"], "auto")


def test_undo_after_an_undo_or_a_reopen_puts_back_the_colour_sentence_not_the_history_reason(api):
    top = company_goal(api)
    mine = post(
        api, "goals", {"title": "Ship the rental stats page", "owner": "me", "parent_id": top["id"]}, token="ben-test"
    )["goal"]
    post(api, f"goals/{mine['id']}/status", {"status": "green", "note": "Accepted."})
    set_at = post(
        api, f"goals/{mine['id']}/status", {"status": "yellow", "note": "Backend is late."}, token="ben-test"
    )["goal"]["status_at"]

    def drop_and_undo():
        post(api, f"goals/{mine['id']}/status", {"status": "dropped", "note": ""}, token="ben-test")
        return post(api, f"goals/{mine['id']}/reopen", {"undo": True})["goal"]

    drop_and_undo()
    twice = drop_and_undo()
    assert (twice["status"], twice["status_note"], twice["status_by_id"], twice["status_at"]) == (
        "yellow",
        "Backend is late.",
        "human:ben",
        set_at,
    )
    post(api, f"goals/{mine['id']}/status", {"status": "done", "note": ""}, token="ben-test")
    reopened = post(
        api, f"goals/{mine['id']}/reopen", {"status": "red", "note": "The launch slipped"}, token="ben-test"
    )["goal"]
    undone = drop_and_undo()
    assert (undone["status"], undone["status_note"], undone["status_by_id"], undone["status_at"]) == (
        "red",
        "The launch slipped",
        "human:ben",
        reopened["status_at"],
    )


def test_every_finished_goal_of_one_owner_is_listed_without_the_rest_of_the_team(api):
    top = company_goal(api)
    for token in ("ben-test", "ana-test"):
        g = post(api, "goals", {"title": "Ship it", "owner": "me", "parent_id": top["id"]}, token=token)["goal"]
        post(api, f"goals/{g['id']}/status", {"status": "dropped", "note": ""}, token=token)
    listed = get(api, "goals?all=1&status=done,dropped&owner=human:ben")["goals"]
    assert [g["owner_id"] for g in listed] == ["human:ben"]
    assert len(get(api, "goals?all=1&status=done,dropped")["goals"]) == 2


def test_a_check_in_says_whose_words_it_is_and_who_recorded_it(api):
    """`from_actor` on the way in is whose words a check-in is (`sender_id` on the way out); `author` is who recorded
    it. Without `from_actor` the words are the caller's."""
    goal = post(api, "goals", {"title": "Grow activation", "owner": "me"})["goal"]
    own = post(api, f"goals/{goal['id']}/checkins", {"body": "On track.", "signal": "on_track"})["checkin"]
    assert own["sender_id"] == own["author"] == "human:ana" and own["sender_name"] == "Ana"
    for_ben = post(
        api, f"goals/{goal['id']}/checkins", {"body": "Ben says the copy is late.", "from_actor": "human:ben"}
    )["checkin"]
    assert for_ben["sender_id"] == "human:ben" and for_ben["author"] == "human:ana"
    listed = get(api, f"goals/{goal['id']}/checkins")["checkins"]
    assert {c["sender_id"] for c in listed} == {"human:ana", "human:ben"}


def test_a_closed_task_earns_a_goal_no_credit_only_a_done_one_does(company):
    """A goal coloured by its tasks counts a task as finished when it is done. A closed task was dropped: it is not
    work done, so a goal whose only tasks were closed has nothing to show, and one closed beside an open one does not
    make it green."""
    from backend import goals as GL
    from backend.store import H
    from backend.tests.helpers import engine as X

    with company.transaction() as c:
        X.bot(c, "ops")
        dropped = GL.create(c, "human:ana", "Open a second city", "human:ana")
        mixed = GL.create(c, "human:ana", "Win back lapsed customers", "human:ana")
        shipped = GL.create(c, "human:ana", "Ship the booking page", "human:ana")

        def filed(goal, title):
            return H.task_create(c, "human:ana", title, "Work it.", "bot:ops", goal_id=goal["id"], lint=False)["id"]

        H.task_close(c, "human:ana", filed(dropped, "Scout Denver"), "Not this year")
        H.task_close(c, "human:ana", filed(mixed, "Email lapsed customers"), "Wrong list")
        filed(mixed, "Call lapsed customers")
        H.task_done(c, "human:ana", filed(shipped, "Build the booking page"), "Live")
        scores = {g["title"]: GL.score(c, GL.goal(c, g["id"])) for g in (dropped, mixed, shipped)}
    assert scores["Open a second city"]["basis"] != "tasks" and scores["Open a second city"]["status"] != "green"
    assert scores["Win back lapsed customers"]["status"] != "green", scores
    assert scores["Ship the booking page"] == {
        "status": "gray",
        "basis": "tasks",
        "reason": "No measure yet: 1 task done",
    }


def test_the_all_tasks_done_note_reads_right_for_one_two_and_many_tasks(company):
    """The one line that says why a goal is gray must read as English: "1 task done", "both tasks done", and
    "all 3 tasks done" only from three up. A closed task is not counted, so 1 done beside 1 closed is "1 task done".
    A goal stored with the old wording gets the new note on the next pass, and keeps its colour."""
    from backend import goals as GL
    from backend.store import H
    from backend.tests.helpers import engine as X

    with company.transaction() as c:
        X.bot(c, "ops")

        def goal_with(title, done, closed=0):
            g = GL.create(c, "human:ana", title, "human:ana")
            for n in range(done):
                tid = H.task_create(c, "human:ana", f"{title} {n}", "Work it.", "bot:ops", goal_id=g["id"], lint=False)
                H.task_done(c, "human:ana", tid["id"], "Done")
            for n in range(closed):
                tid = H.task_create(
                    c, "human:ana", f"{title} dropped {n}", "Work it.", "bot:ops", goal_id=g["id"], lint=False
                )
                H.task_close(c, "human:ana", tid["id"], "Not now")
            return g

        one = goal_with("Ship the booking page", 1)
        two = goal_with("Ship the price page", 2)
        three = goal_with("Ship the help pages", 3)
        one_and_dropped = goal_with("Ship the menu page", 1, closed=1)
        notes = {g["title"]: GL.score(c, GL.goal(c, g["id"]))["reason"] for g in (one, two, three, one_and_dropped)}

        c.execute(
            "UPDATE goals SET status='gray', status_note='No measure yet: all 1 tasks done', status_source='auto', "
            "status_by_id=? WHERE id=?",
            (GL.AUTO_ACTOR, one["id"]),
        )
        GL.refresh(c, [one["id"]])
        stored = GL.goal(c, one["id"])

    assert notes == {
        "Ship the booking page": "No measure yet: 1 task done",
        "Ship the price page": "No measure yet: both tasks done",
        "Ship the help pages": "No measure yet: all 3 tasks done",
        "Ship the menu page": "No measure yet: 1 task done",
    }
    assert (stored["status"], stored["status_note"]) == ("gray", "No measure yet: 1 task done")


def test_finished_tasks_never_make_a_goal_green_only_a_measure_or_a_check_in_does(company):
    """Done tasks show effort, not that a goal is being met: a goal with only finished work shows "No measure yet",
    stored so the page, the CLI and the API all say it. A KPI on target or an on-track check-in still makes it green."""
    from backend import goals as GL, kpis as K
    from backend.store import H
    from backend.tests.helpers import engine as X

    with company.transaction() as c:
        X.bot(c, "ops")

        def goal_with(title, done, open_=0):
            g = GL.create(c, "human:ana", title, "human:ana")
            for n in range(done):
                tid = H.task_create(c, "human:ana", f"{title} {n}", "Work it.", "bot:ops", goal_id=g["id"], lint=False)
                H.task_done(c, "human:ana", tid["id"], "Done")
            for n in range(open_):
                H.task_create(c, "human:ana", f"{title} open {n}", "Work it.", "bot:ops", goal_id=g["id"], lint=False)
            return g

        setup_only = goal_with("Make Finance useful", 1)
        half = goal_with("Make Growth useful", 2, open_=2)
        checked_in = goal_with("Make Threads useful", 1)
        measured = goal_with("Make Company useful", 1)
        by_hand = goal_with("Make Automations useful", 1)

        c.execute(
            "INSERT INTO goal_checkins(id, goal_id, created_at, author, sender_id, body, signal) VALUES(?,?,?,?,?,?,?)",
            (H.new_id(), checked_in["id"], H.now(), "human:ana", "human:ana", "Customers use it daily.", "on_track"),
        )
        kpi = K.create(c, "human:ana", "human:ana", {"name": "Weekly teams", "unit": "teams", "cadence": "weekly"})
        target, error = K.validate_target(kpi, {"kind": "maintain", "min": 10, "max": 100})
        assert error is None
        K.set_link(c, "human:ana", measured["id"], kpi["id"], target)
        K.add_reading(c, "human:ana", kpi, 40)
        GL.set_status(c, "human:ana", by_hand["id"], "green", "I know it is fine.")
        # A goal coloured green from its tasks before this change: the next pass takes the green away, quietly.
        c.execute(
            "UPDATE goals SET status='green', status_note='All 1 tasks done', status_source='auto', status_by_id=? "
            "WHERE id=?",
            (GL.AUTO_ACTOR, setup_only["id"]),
        )
        tasks_before = c.execute("SELECT count(*) FROM tasks").fetchone()[0]
        messages_before = c.execute("SELECT count(*) FROM messages").fetchone()[0]
        GL.refresh(c)
        rows = {g["title"]: GL.goal(c, g["id"]) for g in (setup_only, half, checked_in, measured, by_hand)}
        events = [e for e in GL.history(c, setup_only["id"]) if e["field"] == "status"]
        tasks_after = c.execute("SELECT count(*) FROM tasks").fetchone()[0]
        messages_after = c.execute("SELECT count(*) FROM messages").fetchone()[0]

    def seen(title):
        r = rows[title]
        return r["status"], r["status_note"], r["status_source"]

    assert seen("Make Finance useful") == ("gray", "No measure yet: 1 task done", "auto")
    assert seen("Make Growth useful") == ("gray", "No measure yet: 2 of 4 tasks done, latest today", "auto")
    assert seen("Make Threads useful") == ("green", "Check-in today: on track", "auto")
    assert rows["Make Company useful"]["status"] == "green"
    assert not rows["Make Company useful"]["status_note"].startswith("No measure yet")
    assert seen("Make Automations useful")[0::2] == ("green", "person")
    assert rows["Make Automations useful"]["suggest_status"] is None
    assert [e["new"] for e in events][-1] == "gray" and len([e for e in events if e["new"] == "gray"]) == 1
    # No ask, Needs-you item or notice is filed for the change.
    assert (tasks_after, messages_after) == (tasks_before, messages_before)


def test_stalled_tasks_still_warn_and_a_measure_with_no_reading_says_so(company, monkeypatch):
    """Tasks can still warn: nothing done in two weeks is yellow, nothing moved in thirty days is red. A goal with a
    KPI that has no reading yet keeps the KPI's own reason, not "No measure yet", even when its tasks are all done."""
    from datetime import timedelta

    from backend import goals as GL, kpis as K
    from backend.store import H
    from backend.tests.helpers import engine as X

    with company.transaction() as c:
        X.bot(c, "ops")
        stalled = GL.create(c, "human:ana", "Open a second city", "human:ana")
        H.task_create(c, "human:ana", "Scout Denver", "Work it.", "bot:ops", goal_id=stalled["id"], lint=False)
        waiting = GL.create(c, "human:ana", "Grow weekly teams", "human:ana")
        done = H.task_create(
            c, "human:ana", "Ship onboarding", "Work it.", "bot:ops", goal_id=waiting["id"], lint=False
        )
        H.task_done(c, "human:ana", done["id"], "Live")
        kpi = K.create(c, "human:ana", "human:ana", {"name": "Weekly teams", "unit": "teams", "cadence": "weekly"})
        target, error = K.validate_target(kpi, {"kind": "maintain", "min": 10, "max": 100})
        assert error is None
        K.set_link(c, "human:ana", waiting["id"], kpi["id"], target)
        now = K.now()
        later = {d: GL.score(c, GL.goal(c, stalled["id"]), now + timedelta(days=d)) for d in (20, 40)}
        unread = GL.score(c, GL.goal(c, waiting["id"]))
    assert later[20]["status"] == "yellow" and later[40]["status"] == "red", later
    assert unread["status"] == "gray" and not unread["reason"].startswith("No measure yet"), unread


def test_goal_and_kpi_writes_go_through_the_services_the_handler_was_given(api):
    """A goals write uses the request's injected services end to end, not a second read of the app's own: an override
    of them (a test's recording writer) sees the write, archive and restore included."""
    import dataclasses

    from backend import deps as D

    real = api.app.state.deps
    writes = []

    def recording(*args, **kwargs):
        writes.append(args)
        return real.mutate(*args, **kwargs)

    async def given():
        return dataclasses.replace(real, mutate=recording)

    api.app.dependency_overrides[D.get_deps] = given
    try:
        company_goal(api)
        assert len(writes) == 1
        kid = post(api, "kpis", {"name": "Weekly teams", "unit": "teams", "cadence": "weekly"})["kpi"]["id"]
        post(api, f"kpis/{kid}/archive", {})
        post(api, f"kpis/{kid}/restore", {})
        assert len(writes) == 4
    finally:
        api.app.dependency_overrides.pop(D.get_deps, None)
