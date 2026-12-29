"""The company rules are read once a snapshot, and the reads that start the browser (/api/me, /api/humans and
/api/changelog) each run in one. The changelog works each task's done note out once. What each answers stays as it is."""

import json

import pytest

from backend import report_order, row_clock, team_rules
from backend.store import H
from backend.tests.helpers.api import headers, post, setup_attempt
from backend.tests.helpers.task_privacy_reads import traced

RULES = f"SELECT value FROM registry_metadata WHERE key='{team_rules.KEY}'"


def page(api, path, token="ana-test"):
    r = api.get("/api/" + path, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def store_rules(c, **stored):
    """The stored record as an older release left it: `save` refuses to add a retired override."""
    c.execute("INSERT OR REPLACE INTO registry_metadata VALUES(?,?)", (team_rules.KEY, json.dumps(stored)))


def snapshot(seen, marker):
    """The statements of the one read transaction that ran `marker`."""
    at = next(i for i, s in enumerate(seen) if marker in s)
    start = max((i for i, s in enumerate(seen[:at]) if s == "BEGIN"), default=None)
    assert start is not None and "COMMIT" not in seen[start:at], "read outside a transaction"
    return seen[start : at + seen[at:].index("COMMIT")]


def compared(api, monkeypatch, path, token):
    """What a page answers and the statements it ran, once it is known to answer the same in more of them when nothing
    it reads is kept for the rest of the request."""
    store = api.app.state.store
    page(api, path, token)  # what the process shares between requests is read
    answer, seen = traced(api, lambda: page(api, path, token))
    with monkeypatch.context() as patch:
        patch.setattr(store, "read_transaction", store.read)
        patch.setattr(H, "bot_roster", H.bots)
        unshared, more = traced(api, lambda: page(api, path, token))
    assert answer == unshared and len(seen) < len(more)
    return answer, seen


def test_the_rules_are_read_once_a_snapshot_and_again_after_a_write(company):
    rule = "members_add_bots_and_keys"
    with company.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        assert team_rules.load(c) == team_rules.load(c)
        assert team_rules.company_rules(c)[rule] is True and team_rules.retired_overrides(c) == []
        assert seen.count(row_clock.ACCESS) == 1 and RULES not in seen
    with company.transaction() as c:
        assert team_rules.load(c)[rule] is True
        assert team_rules.save(c, "human:ana", {rule: False})[rule] is False
        assert team_rules.load(c)[rule] is False
        c.execute("SAVEPOINT tried")
        store_rules(c, **{rule: True})
        assert team_rules.load(c)[rule] is True
        c.execute("ROLLBACK TO tried")
        assert team_rules.load(c)[rule] is False
    with company.read_transaction() as c:
        assert team_rules.load(c)[rule] is False


def test_me_reads_the_rules_once_and_answers_each_caller_as_before(api, monkeypatch):
    _, _, attempt = setup_attempt(api)
    post(api, "bots/ops/app-view", {"on": True})
    view = post(api, "app-view", {}, token=attempt["token"])["token"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id='finance'")
    everyone = ["cpo", "doc-updater", "ops", "product-design"]
    managers = ["cpo", "doc-updater", "inbox", "ops", "product-design"]  # the inbox bot is Ana's, and the Admins'
    for overrides in ({}, {"admin_sql": False, "member_tokens": False}):
        with api.app.state.store.transaction() as c:
            store_rules(c, **overrides)
        allowed = not overrides
        # caller: role, the bots to chat with, the SQL page, personal tokens
        for token, *expected in (
            ("ana-test", "owner", managers, True, True),
            ("ben-test", "admin", managers, allowed, True),
            ("cara-test", "member", everyone, False, allowed),
            (view, "member", everyone, False, False),
        ):
            mine, seen = compared(api, monkeypatch, "me", token)
            assert [mine[k] for k in ("company_role", "chat_bots", "can_see_sql", "can_create_tokens")] == expected
            assert mine.get("read_only_view", False) is (token == view)
            assert RULES not in snapshot(seen, "FROM human_tokens WHERE human=")


def test_me_reads_no_bot_again_after_a_turn_ends(api):
    before = page(api, "me")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET last_turn_at=? WHERE id='ops'", (H.now(),))
    after, seen = traced(api, lambda: page(api, "me"))
    assert after["chat_bots"] == before["chat_bots"] and "ops" in after["chat_bots"]
    assert not [s for s in snapshot(seen, "FROM human_tokens WHERE human=") if "FROM bots" in s]


def test_humans_reads_one_snapshot_and_answers_as_before(api, monkeypatch):
    for token, sees_inbox in (("ana-test", True), ("cara-test", False)):
        chart, seen = compared(api, monkeypatch, "humans", token)
        assert snapshot(seen, f"key='{report_order.KEY}'")
        assert [p["id"] for p in chart["people"]] == ["ana", "ben", "cara"]
        assert all(p["my_access"]["see"] for p in chart["people"])
        assert ("inbox" in chart["people"][0]["bots"]) is sees_inbox


@pytest.fixture
def finished(api):
    """{name: task id}: finished tasks, the newest 121 of them with a note too short to show."""
    ids = {}
    with api.app.state.store.transaction() as c:

        def done(name, at, said, note, owner="bot:ops", private=False, done_at=True):
            task = H.task_create(c, "human:ana", name, "Work on " + name, owner, private=private, lint=False)
            H.task_done(c, "human:ana", task["id"], said)
            c.execute(
                "UPDATE tasks SET note=?,done_at=?,updated_at=? WHERE id=?",
                (note, at if done_at else "", at, task["id"]),
            )
            ids[name] = task["id"]

        done("fallback", "2026-10-02T00:00:00Z", "Done.", "The task's last note, long enough.")
        done("said", "2026-10-04T00:00:00Z", "What the owner said when it was done.", "A later note about other work.")
        done("no done_at", "2026-10-03T00:00:00Z", "Done.", "Dated by its last update instead.", done_at=False)
        done(
            "private",
            "2026-10-05T00:00:00Z",
            "Private outcome for Ana only.",
            "Private note, long enough.",
            private=True,
        )
        done("a person's", "2026-10-06T00:00:00Z", "Ana finished her own work.", "Not a bot's work.", owner="human:ana")
        for i in range(121):
            done(f"short {i}", H.shift("2026-11-01T00:00:00Z", minutes=i), "Done.", "Too short.")
    return ids


def activity(entries):
    return [(e["title"], e["bullets"][0]) for e in entries if e["kind"] == "activity"]


def test_the_changelog_keeps_its_entries_and_their_order(api, finished):
    shown = [
        ("said", "What the owner said when it was done."),
        ("no done_at", "Dated by its last update instead."),
        ("fallback", "The task's last note, long enough."),
    ]
    # The short notes are newer than all of these, and take none of the 120 places.
    assert activity(page(api, "changelog", "ben-test")["entries"]) == shown
    mine = [("private", "Private outcome for Ana only."), *shown]
    listing = page(api, "changelog?kind=activity")
    assert activity(listing["entries"]) == mine
    assert [e["task_id"] for e in listing["entries"]] == [finished[title] for title, _ in mine]

    news = {"title": "Search tasks", "bullets": ["Search your tasks across the team."]}
    assert api.post("/api/changelog", json=news, headers=headers()).status_code == 200
    for query, expected in (("kind=product", False), ("unread=true", False), ("kind=all", True)):
        answer, seen = traced(api, lambda query=query: page(api, "changelog?" + query))
        read = snapshot(seen, "FROM preferences WHERE actor=")
        assert any("FROM tasks WHERE status='done'" in s for s in read) is expected, query
        assert bool(activity(answer["entries"])) is expected and answer["entries"][0]["title"] == "Search tasks"

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET note='Long enough to show now.' WHERE note='Too short.'")
    newest = [f"short {i}" for i in range(120, 0, -1)]
    assert [title for title, _ in activity(page(api, "changelog", "ben-test")["entries"])] == newest


def test_the_changelog_works_each_done_note_out_once(api, finished, monkeypatch):
    store, measured = api.app.state.store, []
    take = store._take

    def length(value):
        measured.append(value)
        return None if value is None else len(value if isinstance(value, (str, bytes)) else str(value))

    def counting():
        c = take()
        c.create_function("length", 1, length, deterministic=True)
        return c

    monkeypatch.setattr(store, "_take", counting)
    said = "What the owner said when it was done."
    assert said in [bullet for _, bullet in activity(page(api, "changelog")["entries"])]
    # Once where the owner's answer is looked for, and once for the note it gives.
    assert measured.count(said) == 2
