"""People write no updates, but databases still hold rows people's drafts left behind (`human:<id>`), some flagged
`meetings` because their facts held a meeting summary. No reader gets a person's row, and a row flagged `meetings` stays
out for anyone who may not read meetings (backend/sql.py's rule: the owner and people with an email on file): any bot
and a member with no email get it as not found, and the feed, links and batch actions leave it out. Fixtures are
made-up strings only."""

import json

from backend import updates
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, post, restrict, setup_attempt

DAY = "2026-09-29"


def legacy(store, author, body, meetings=0, inputs=None, day=DAY):
    """A row as an earlier version wrote it."""
    uid = H.new_id()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at,drafted_by,meetings,inputs) "
            "VALUES(?,?,'update',?,?,?,?,?,?,?,?)",
            (uid, author, day, body, body, H.now(), H.now(), "assistant", meetings, json.dumps(inputs or [])),
        )
    return uid


def test_a_persons_legacy_update_is_no_ones_and_a_flagged_one_reaches_only_meeting_readers(api, monkeypatch):
    monkeypatch.setitem(api.app.state.auth.settings.test_identities, "dan-test", Identity("human:dan", "human", ""))
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("INSERT INTO humans(id,name,email) VALUES('dan','Dan',NULL)")
    person = legacy(store, "human:ben", "- Synthetic person bullet")
    flagged_person = legacy(store, "human:ben", "- Synthetic flagged person bullet", meetings=1, day="2026-09-28")
    flagged_bot = legacy(store, "ops", "- Synthetic flagged bot bullet", meetings=1)
    with store.transaction() as c:
        plain = updates.post(c, "ops", "- Synthetic plain bullet", day="2026-09-30", inputs=[flagged_bot, person])

    bot_token = setup_attempt(api, "ops")[2]["token"]
    missing = api.get("/api/v2/updates/" + H.new_id(), headers={"Authorization": "Bearer ana-test"})
    for token in ("ana-test", "cara-test", "dan-test", bot_token):
        for uid in (person, flagged_person):
            shown = api.get("/api/v2/updates/" + uid, headers={"Authorization": "Bearer " + token})
            assert (shown.status_code, shown.json()) == (missing.status_code, missing.json()), token
        feed = json.dumps(get(api, "updates?include_archive=true", token=token))
        assert "Synthetic person" not in feed and "Synthetic flagged person" not in feed, token
    for token in ("dan-test", bot_token):  # neither may read meetings
        get(api, "updates/" + flagged_bot, token=token, expected=404)
        feed = get(api, "updates?include_archive=true", token=token)
        assert flagged_bot not in json.dumps(feed) and plain["id"] in [u["id"] for u in feed["updates"]], token
        assert get(api, "updates/" + plain["id"], token=token)["update"]["inputs"] == [], token + ": no link to it"
    post(api, "updates/archive", {"ids": [flagged_bot], "archived": True}, token="dan-test", expected=404)
    post(api, "updates/archive", {"ids": [person], "archived": True}, expected=404)
    for token in ("ana-test", "cara-test"):  # the owner and a person with an email
        assert get(api, "updates/" + flagged_bot, token=token)["update"]["body"] == "- Synthetic flagged bot bullet"
        inputs = get(api, "updates/" + plain["id"], token=token)["update"]["inputs"]
        assert [i["id"] for i in inputs] == [flagged_bot], token + ": a person's row is never linked"


def test_a_bot_managers_request_names_a_flagged_report_without_its_text(api, monkeypatch):
    monkeypatch.setattr(
        updates, "direct_reports", lambda c, author, chart=None: ["inbox", "human:ben"] if author == "ops" else []
    )
    store = api.app.state.store
    legacy(store, "inbox", "- Synthetic flagged report", meetings=1)
    legacy(store, "human:ben", "- Synthetic person report")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='ops' WHERE bot='inbox'")
        text = updates.request_text(c, "ops", DAY)
        label = updates._label(c, "inbox")
    assert "Synthetic flagged report" not in text and label + ": posted an update" in text
    assert "Synthetic person report" not in text, "a person is never a manager's report in a request"


def test_people_post_no_update(api):
    refused = post(api, "updates", {"body": "- Synthetic words"}, token="cara-test", expected=403)
    assert refused["error"]["code"] == "identity"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM updates").fetchone()[0] == 0


def test_a_redo_never_quotes_its_own_flagged_update(api):
    store = api.app.state.store
    legacy(store, "ops", "- Synthetic flagged own words", meetings=1)
    legacy(store, "ops", "- Synthetic plain own words", day="2026-09-28")
    with store.transaction() as c:
        flagged = updates.request_text(c, "ops", DAY, redo=True)
        plain = updates.request_text(c, "ops", "2026-09-28", redo=True)
    assert "Synthetic flagged" not in flagged and "What you posted then" not in flagged
    assert "What you posted then:\n- Synthetic plain own words" in plain


def test_a_flagged_update_supersedes_nothing_its_reader_cannot_see(api, monkeypatch):
    monkeypatch.setitem(api.app.state.auth.settings.test_identities, "dan-test", Identity("human:dan", "human", ""))
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("INSERT INTO humans(id,name,email) VALUES('dan','Dan',NULL)")
    older = legacy(store, "ops", "- Synthetic older plain bullet", day="2026-09-28")
    legacy(store, "ops", "- Synthetic newer flagged bullet", meetings=1)
    feed = [u["id"] for u in get(api, "updates", token="dan-test")["updates"]]
    assert older in feed, "the newer update dan may not read leaves the older one current for him"
    assert get(api, "updates/" + older, token="dan-test")["update"]["archived"] is False
    assert older not in [u["id"] for u in get(api, "updates", token="ana-test")["updates"]], "superseded for ana"
    assert get(api, "updates/" + older, token="ana-test")["update"]["archived"] is True


def test_todays_queue_counts_only_bots_the_reader_may_read(api):
    store = api.app.state.store
    with store.transaction() as c:
        restrict(c, "finance", people=["ana"])
        for author, state in (("finance", "queued"), ("human:ben", "sent"), ("ops", "posted")):
            c.execute(
                "INSERT INTO update_queue(id,bot,kind,day,rank,state) VALUES(?,?,'update',?,0,?)",
                (H.new_id(), author, updates.today(), state),
            )
    assert get(api, "updates", token="cara-test")["today"] == {"posted": 1}
    assert get(api, "updates", token="ana-test")["today"] == {"posted": 1, "queued": 1}
