"""Updates: every bot reports in on its own cadence, one bot asked at a time, deepest first among the due; an update is a
static snapshot with no read marks and no replies, and people write none."""

import json
from datetime import datetime, timezone

import pytest

from backend import threads, updates
from backend.auth import Identity
from backend.store import H, Problem, digest
from backend.tests.helpers.api import get, headers, post, setup_attempt  # noqa: F401
from backend.tests.helpers.engine import ok_ask

MORNING = datetime(2026, 9, 29, 13, 0, tzinfo=timezone.utc)  # Tuesday 06:00 Pacific
FRIDAY = datetime(2026, 10, 2, 13, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 9, 29, 10, 0, tzinfo=timezone.utc)  # 03:00 Pacific, before the queue
BEFORE_FIVE = datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc)  # Monday 03:00 Pacific: no queue of its own yet


def out(c):
    return [dict(r) for r in c.execute("SELECT bot, state, kind FROM update_queue WHERE state='sent'")]


def bot_id(c, slug):
    """A bot's id by its slug: updates are written and read by the bot's id."""
    return H.resolve_bot(c, slug)["id"]


def bid(api, slug):
    with api.app.state.store.read() as c:
        return bot_id(c, slug)


def test_update_requests_never_wake_counsel_which_cannot_publish(api):
    """A stored cadence does not let the Rules Owner publish."""
    from backend.tests.helpers.counsel import counsel_on

    counsel_on(api)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO update_settings(bot,every_hours) VALUES(?,1)", (H.RULES_OWNER,))
        updates.build_queue(c, "2026-09-29")
        assert not c.execute("SELECT 1 FROM update_queue WHERE bot=?", (H.RULES_OWNER,)).fetchone()
        assert c.execute("SELECT 1 FROM update_queue WHERE bot='ops'").fetchone()
        assert H.RULES_OWNER not in updates.redo(c, "2026-09-29")
        with pytest.raises(Problem):
            updates.redo(c, "2026-09-29", [H.RULES_OWNER])
        assert updates.settings(c, H.RULES_OWNER) == {"every_hours": 0}
        with pytest.raises(Problem) as refused:
            updates.set_settings(c, H.RULES_OWNER, 24)
        assert refused.value.status == 422


def test_an_old_queued_counsel_update_is_skipped_without_sending_a_request(api):
    from backend.tests.helpers.counsel import counsel_on

    counsel_on(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO update_queue(id,bot,kind,day,rank,state) VALUES(?,?,'daily',?,0,'queued')",
            ("old-counsel-update", H.RULES_OWNER, MORNING.date().isoformat()),
        )
        assert updates.dispatch(c, MORNING, build=False) is None
        row = c.execute("SELECT state,message_id FROM update_queue WHERE id='old-counsel-update'").fetchone()
        assert tuple(row) == ("skipped", None)
        assert not c.execute("SELECT 1 FROM jobs WHERE bot_id=?", (H.RULES_OWNER,)).fetchone()


def test_the_queue_asks_one_bot_at_a_time_and_moves_on_when_it_posts(api):
    store = api.app.state.store
    with store.transaction() as c:
        assert updates.dispatch(c, NIGHT) is None and not c.execute("SELECT 1 FROM update_queue").fetchone()
        first = updates.dispatch(c, MORNING)
        queued = c.execute("SELECT count(*) FROM update_queue WHERE day='2026-09-29'").fetchone()[0]
        active = c.execute("SELECT count(*) FROM bots WHERE state='active'").fetchone()[0]
    assert first and queued == active, "every active bot is queued, and the first one asked"
    with store.transaction() as c:
        # The request waits for a warm session (a shipped routine's release policy): while it waits it is not out,
        # and once the release check lets it go, it holds the queue.
        job = c.execute(
            "SELECT id,held,release FROM jobs WHERE bot_id=? ORDER BY rowid DESC LIMIT 1", (first,)
        ).fetchone()
        assert job["held"] == 1 and json.loads(job["release"])["wait"] == updates.SHIPPED_WAIT
        c.execute(
            "UPDATE jobs SET held=0,released=? WHERE id=?",
            (json.dumps({"warm": True, "waited": 0, "at": H.now()}), job["id"]),
        )
        assert updates.dispatch(c, MORNING) is None, "one at a time: nothing more while it is out"
        request = c.execute(
            "SELECT m.body, m.refs FROM update_queue q JOIN messages m ON m.id=q.message_id WHERE q.state='sent'"
        ).fetchone()
        assert "tico_update_create" in request["body"] and "Finished since your last update" in request["body"]
        assert c.execute("SELECT 1 FROM jobs WHERE bot_id=?", (first,)).fetchone(), "the request wakes the bot"
        updates.post(c, first, "- Shipped the pricing page", day="2026-09-29")
        second = updates.dispatch(c, MORNING)
        assert second and second != first
        assert (
            c.execute("SELECT state FROM update_queue WHERE bot=? AND day='2026-09-29'", (first,)).fetchone()[0]
            == "posted"
        )


def test_update_requests_are_read_only_by_their_parties(api):
    from dataclasses import replace

    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        recipient = bot_id(c, "ops")
        updates.build_queue(c, "2026-09-29")
        row = c.execute("SELECT * FROM update_queue WHERE bot=?", (recipient,)).fetchone()
        message = updates.send_request(c, row)
        owner = auth.owner_identity(c)
        # Guard S4: synthetic owner_identity (direct_human=False) never gets Owner chain read on a non-participant DM.
        assert threads.readable(c, threads.viewer(auth, owner), message["conversation_id"]) is False
        owner_browser = replace(owner, via_proxy=True, direct_human=True)
        people = [
            owner_browser,
            Identity("human:ben", "human", "ben@acme.example", via_proxy=True, direct_human=True),
            Identity("human:cara", "human", "cara@acme.example", via_proxy=True, direct_human=True),
        ]
        bots = [Identity(H.bot_actor(bot["id"]), "bot", agent="standing") for bot in H.bots(c)]
        expected = {owner.actor, H.bot_actor(recipient)}

        # A request can carry Learn's sources and task facts. Read access to another bot's activity must not
        # turn its request into a company conversation.
        before = set()
        for who in people + bots:
            try:
                auth.conversation(c, who, message["conversation_id"])
                before.add(who.actor)
            except Problem:
                pass
        assert before == expected
        for target in (message["conversation_id"], H.message(c, message["id"])):
            after = {who.actor for who in people + bots if threads.readable(c, threads.viewer(auth, who), target)}
            assert after == expected


def test_a_bot_posts_once_a_day_and_an_update_takes_no_read_marks_or_replies(api, monkeypatch):
    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")
    r, msg, attempt = setup_attempt(api, "ops")
    bot = {"Authorization": "Bearer " + attempt["token"]}
    first = api.post(
        "/api/v2/updates", json={"body": "- Drafted the checklist"}, headers={**bot, "Idempotency-Key": "u1"}
    )
    assert first.status_code == 200, first.text
    again = api.post(
        "/api/v2/updates", json={"body": "- Drafted and sent the checklist"}, headers={**bot, "Idempotency-Key": "u2"}
    ).json()["update"]
    assert again["id"] == first.json()["update"]["id"], "posting again replaces the day's update"
    labelled = api.post(
        "/api/v2/updates",
        json={"body": "- Drafted and sent the checklist\n- Next: send it"},
        headers={**bot, "Idempotency-Key": "u3"},
    )
    assert labelled.status_code == 200 and "warning" not in labelled.json()["update"], "its shape is not linted"
    empty = api.post("/api/v2/updates", json={"body": ""}, headers={**bot, "Idempotency-Key": "u4"})
    assert empty.status_code == 422, "an empty update is still refused"
    feed = get(api, "updates")
    assert [u["headline"] for u in feed["updates"]] == ["Drafted and sent the checklist"]
    assert "unread" not in feed and "read" not in feed["updates"][0] and "replies" not in feed["updates"][0]
    assert "thread" not in get(api, "updates/" + again["id"])
    for path in ("updates/read", f"updates/{again['id']}/reply"):
        assert api.post("/api/v2/" + path, json={"ids": [again["id"]], "text": "x"}, headers=headers()).status_code in (
            404,
            405,
        ), path
    # A chat message can no longer carry an update reference: talking about an update is a chat with its bot.
    refused = post(api, "chat/ops", {"text": "About your update", "refs": {"update": again["id"]}}, expected=422)
    assert refused["error"]["code"] == "reference"


def test_an_owner_can_have_a_past_day_redone_and_a_bot_never_back_dates_its_own(api):
    r, msg, attempt = setup_attempt(api, "ops")
    bot = {"Authorization": "Bearer " + attempt["token"]}
    send = lambda body, n: api.post("/api/v2/updates", json=body, headers={**bot, "Idempotency-Key": f"w-{n}"})
    friday = "2026-10-02"
    back = send({"body": "- Shipped four landing pages", "day": friday}, 4)
    assert back.status_code == 422, "a bot never back-dates a post on its own"
    post(api, "updates/redo", {"day": friday}, token="ben-test", expected=403)
    asked = post(api, "updates/redo", {"day": friday, "bots": ["ops"]})
    assert asked == {"day": friday, "bots": ["ops"]}
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops'")  # its run is over, so it is free
        assert updates.dispatch(c, BEFORE_FIVE) == "ops", "a redo of a past day is sent like today's requests"
        request = c.execute(
            "SELECT m.body FROM update_queue q JOIN messages m ON m.id=q.message_id WHERE q.state='sent' AND q.redo=1"
        ).fetchone()["body"]
    assert "with day 2026-10-02" in request and "This redoes your update for 2026-10-02" in request
    redone = send({"body": "- Shipped four landing pages", "day": friday}, 5)
    assert redone.status_code == 200 and redone.json()["update"]["day"] == friday, redone.text
    with store.transaction() as c:
        updates.dispatch(c, BEFORE_FIVE)
        assert (
            c.execute("SELECT state FROM update_queue WHERE bot='ops' AND day=?", (friday,)).fetchone()[0] == "posted"
        )
        # Asked again, it is shown what it posted then.
        updates.redo(c, friday, ["ops"])
        assert "What you posted then:\n- Shipped four landing pages" in updates.request_text(c, "ops", friday, True)


def test_people_post_no_update_and_alerts_come_only_from_direct_reports(api, monkeypatch):
    """An update is a bot's: a person's post is refused, the Assistant posts none for them, and the direct scope keeps
    one level of the chart, so a report's report never alerts."""
    from backend.tests.helpers.bot_contact import bot

    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")
    bot(api, "boss", "Manager", reports_to="human:ana")
    bot(api, "analyst", "Analyst", reports_to="boss")
    store = api.app.state.store
    with store.transaction() as c:
        boss, analyst = bot_id(c, "boss"), bot_id(c, "analyst")
        updates.post(c, boss, "- Planned the launch", day="2026-09-29")
        updates.post(c, analyst, "- Sized the market", day="2026-09-29")
    post(api, "updates", {"body": "- Met three customers"}, token="ben-test", expected=403)
    assert {boss, analyst} == {u["bot"] for u in get(api, "updates")["updates"]}
    direct = {u["bot"] for u in get(api, "updates?scope=direct")["updates"]}
    assert boss in direct and analyst not in direct, "only one level down alerts"
    get(api, "updates?scope=everyone", expected=422)
    # An external agent is outside the company: it sees its own bot's update.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by,last_seen_at) VALUES(?,?,?,?,?,?)",
            (analyst, "hermes", digest("agent-test"), H.now(), "human:ana", H.now()),
        )
    outside = {u["bot"] for u in get(api, "updates", token="agent-test")["updates"]}
    assert analyst in outside
    # The Assistant acting for ben in his chat posts no update for him.
    from backend.tests.helpers.assistant import asked, assistant_turn

    _, attempt = assistant_turn(api, "ben-test", "Post my update")
    asked(api, "updates", {"body": "- From my chat"}, attempt["token"], "turn", expected=403)
    # Nor as a card for him to confirm: posting an update is not a route the Assistant can propose.
    post(
        api,
        "assistant/actions",
        {"summary": "Post my update", "path": "/api/v2/updates", "body": {"body": "- From my chat"}},
        token=attempt["token"],
        expected=422,
    )


def test_updates_roll_up_the_org_chart_with_reports_updates_in_the_managers_request(api):
    """The deepest bots are asked first; a manager's request carries its reports' updates and names
    who had none, and its update links the ones it was written from."""
    from backend.tests.helpers.bot_contact import bot

    bot(api, "boss", "Manager", reports_to="human:ana")
    bot(api, "analyst", "Analyst", reports_to="boss")
    bot(api, "writer", "Writer", reports_to="boss")
    store = api.app.state.store
    with store.transaction() as c:
        analyst, writer, boss = bot_id(c, "analyst"), bot_id(c, "writer"), bot_id(c, "boss")
        first = updates.dispatch(c, MORNING)
        ranks = {r["bot"]: r["rank"] for r in c.execute("SELECT bot, rank FROM update_queue")}
        assert first in (analyst, writer) and ranks[boss] > max(ranks[analyst], ranks[writer])
        updates.post(c, first, "- Sized the market", day="2026-09-29")
        other_name = "Writer" if first == analyst else "Analyst"
        text = updates.request_text(c, boss, "2026-09-29")
        assert "Sized the market" in text and "No update yet from: " + other_name in text
        posted = updates.post(c, boss, "- The team sized the market", day="2026-09-29")
        mine = c.execute("SELECT id FROM updates WHERE bot=?", (first,)).fetchone()["id"]
        assert posted["inputs"] == [{"id": mine, "author": first}], (
            "the manager's update links the reports' updates it was written from"
        )
        assert updates.redo(c, "2026-09-29", ["analyst"], managers=True) == [analyst, boss], (
            "a redo with managers rewrites the roll-up above, deepest first"
        )


def test_a_manager_never_waits_on_a_busy_report_or_wakes_a_fresh_one(api, monkeypatch):
    """Only due bots are queued, deepest first: a manager whose report is busy is asked with what is in, and a manager
    due hourly never wakes a report whose weekly update is still fresh; it reads that update with its date."""
    from backend.tests.helpers.bot_contact import bot

    bot(api, "boss", "Manager", reports_to="human:ana")
    bot(api, "analyst", "Analyst", reports_to="boss")
    store = api.app.state.store
    with store.transaction() as c:
        boss, analyst = bot_id(c, "boss"), bot_id(c, "analyst")
        c.execute("UPDATE bots SET state='paused' WHERE id NOT IN (?,?)", (boss, analyst))
    monkeypatch.setattr(updates, "_busy", lambda c, bot: bot == analyst)
    with store.transaction() as c:
        assert updates.dispatch(c, MORNING) == boss, "its report is busy: the manager is not held for it"
        assert c.execute("SELECT state FROM update_queue WHERE bot=?", (analyst,)).fetchone()[0] == "queued"
    monkeypatch.undo()
    with store.transaction() as c:
        c.execute("DELETE FROM update_queue")
        updates.set_settings(c, boss, 1)
        updates.set_settings(c, analyst, 168)
        updates.post(c, analyst, "- Sized the market", day="2026-09-29")
        assert updates.build_queue(c, "2026-09-29") == 1
        assert [r[0] for r in c.execute("SELECT bot FROM update_queue")] == [boss], "the fresh report is not woken"
        text = updates.request_text(c, boss, "2026-09-29")
        stamp = c.execute("SELECT updated_at FROM updates WHERE bot=?", (analyst,)).fetchone()[0]
    assert "Sized the market" in text and stamp[:16].replace("T", " ") + " UTC" in text


def test_a_managers_card_links_only_the_report_updates_its_reader_may_read(api, monkeypatch):
    from backend.tests.helpers.bot_contact import bot

    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")
    bot(api, "boss", "Manager", reports_to="human:ana")
    bot(api, "analyst", "Analyst", reports_to="boss")
    bot(api, "writer", "Writer", reports_to="boss")
    with api.app.state.store.transaction() as c:
        updates.post(c, bot_id(c, "analyst"), "- Sized the market", day="2026-09-29")
        updates.post(c, bot_id(c, "writer"), "- Wrote the launch post", day="2026-09-29")
        updates.post(c, bot_id(c, "boss"), "- Planned the launch", day="2026-09-29")
    feed = {u["bot"]: u for u in get(api, "updates")["updates"]}
    boss, analyst_id, writer_id = feed[bid(api, "boss")], bid(api, "analyst"), bid(api, "writer")
    assert boss["body"] == "- Planned the launch"
    direct = {u["bot"] for u in get(api, "updates?scope=direct")["updates"]}
    assert boss["bot"] in direct and analyst_id not in direct, "a report's report never alerts"
    # The manager's card links the reports' updates it was written from, only those the reader may read.
    links = {i["author"]: i["id"] for i in boss["inputs"]}
    assert set(links) == {analyst_id, writer_id} and links[analyst_id] == feed[analyst_id]["id"]
    from backend.tests.helpers.api import restrict

    with api.app.state.store.transaction() as c:
        restrict(c, "writer", people=["ana"])
    uid = boss["id"]
    for path in ("updates", f"updates/{uid}"):
        seen = get(api, path, token="cara-test")
        assert links[analyst_id] in json.dumps(seen) and links[writer_id] not in json.dumps(seen), path
        assert f'"{writer_id}"' not in json.dumps(seen), path + ": no hidden author either"
    assert get(api, f"updates/{uid}", token="cara-test")["update"]["inputs"] == [
        {"id": links[analyst_id], "author": analyst_id}
    ]
    assert len(get(api, f"updates/{uid}")["update"]["inputs"]) == 2, "the owner still sees both"
    direct = next(u for u in get(api, "updates?scope=direct")["updates"] if u["id"] == uid)
    assert len(direct["inputs"]) == 2, "showing only direct reports narrows the cards, not a card's links"
    # A bot Cara may not read is not in her feed at all; its report's update still is.
    with api.app.state.store.transaction() as c:
        restrict(c, "boss", people=["ana"])
    hers = get(api, "updates", token="cara-test")
    assert "Planned the launch" not in str(hers) and analyst_id in {u["bot"] for u in hers["updates"]}


def test_the_feed_reads_a_page_in_fixed_statements(api, monkeypatch):
    """Nov 4 web pass: a longer page of history takes no more statements."""
    from backend.tests.helpers.health_queries import counted

    store = api.app.state.store
    with store.transaction() as c:
        bots = [bot_id(c, slug) for slug in ("ops", "finance", "product-design")]
        made = [updates.post(c, b, f"- Shipped part {n}", day=f"2026-10-0{n + 1}")["id"] for n, b in enumerate(bots)]
    assert len(made) == 3
    page = "/api/v2/updates?limit=40&include_archive=true"  # with history: older days of the same bots
    feed, few = counted(api, monkeypatch, page)
    assert {u["id"] for u in feed["updates"]} == set(made)
    with store.transaction() as c:
        now = H.now()
        c.executemany(
            "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at,inputs,meetings) "
            "VALUES(?,?,'daily',?,?,'- x',?,?,'[]',0)",
            [
                (
                    H.new_id(),
                    bots[n % 3],
                    f"2026-08-{n + 1:02d}",
                    f"Older {n}",
                    H.shift(now, days=-40 - n),
                    H.shift(now, days=-40 - n),
                )
                for n in range(30)
            ],
        )
    history, many = counted(api, monkeypatch, page)
    assert len(history["updates"]) == 33 and many == few, "thirty more updates on the page take no more statements"


def test_hourly_reports_due_again_never_jump_ahead_of_a_manager_waiting_in_the_queue(api, monkeypatch):
    """Four reports on a 1-hour cadence and their manager: by the time the last report has written, the first is due
    again. Each build is a wave behind the requests already queued, so the manager is asked next, not starved."""
    from backend import maintenance_limits
    from backend.tests.helpers.bot_contact import bot

    monkeypatch.setattr(maintenance_limits, "allow", lambda *a, **k: True)
    bot(api, "boss", "Manager", reports_to="human:ana")
    for n in range(4):
        bot(api, f"analyst{n}", "Analyst", reports_to="boss")
    store = api.app.state.store
    with store.transaction() as c:
        boss = bot_id(c, "boss")
        reports = [bot_id(c, f"analyst{n}") for n in range(4)]
        c.execute("UPDATE bots SET state='paused' WHERE id NOT IN (" + ",".join("?" * 5) + ")", (boss, *reports))
        for report in reports:
            updates.set_settings(c, report, 1)
        updates.set_settings(c, boss, 24)
    asked = []
    for _ in reports:
        with store.transaction() as c:
            sent = updates.dispatch(c, MORNING)
            asked.append(sent)
            updates.post(c, sent, "- Sized the market", day=updates.today(MORNING))
            c.execute("UPDATE jobs SET state='completed' WHERE bot_id=?", (sent,))
            # An hour on: every report that has written is due again.
            old = H.shift(H.now(), hours=-2)
            marks = ",".join("?" * len(reports))
            c.execute(f"UPDATE updates SET created_at=?, updated_at=? WHERE bot IN ({marks})", (old, old, *reports))
            c.execute(
                f"UPDATE update_queue SET sent_at=?, asked_at=? WHERE bot IN ({marks}) AND sent_at IS NOT NULL",
                (old, old, *reports),
            )
    assert sorted(asked) == sorted(reports), "each report once, deepest first"
    with store.transaction() as c:
        assert updates.dispatch(c, MORNING) == boss, "the manager waiting since the first wave goes next"
        assert updates.queue_row(c, asked[0], updates.today(MORNING))["state"] == "queued", "due again, behind it"


def test_a_bot_cannot_skip_its_update_it_posts_one_honest_line(api, monkeypatch):
    """Every asked bot posts: a skip is refused with how to answer instead, and one honest line is a whole update."""
    monkeypatch.setattr(updates, "today", lambda at=None: "2026-09-29")
    _, _, attempt = setup_attempt(api, "ops")
    bot = {"Authorization": "Bearer " + attempt["token"]}
    skipped = api.post("/api/v2/updates", json={"skip": True}, headers={**bot, "Idempotency-Key": "skip-1"})
    assert skipped.status_code == 422 and "one honest line" in skipped.text, skipped.text
    line = api.post(
        "/api/v2/updates", json={"body": "- Nothing new since Friday"}, headers={**bot, "Idempotency-Key": "skip-2"}
    )
    assert line.status_code == 200 and not line.json()["update"].get("warning"), line.text


def test_an_update_waiting_for_a_warm_session_does_not_hold_the_queue_or_count_as_missed(api):
    """A shipped update routine's request waits for a warm session (backend/wake_presets.py): meanwhile the queue asks
    the next bot, and the request is not given up on at the pickup limit. Once let go, its limits run from then."""
    store = api.app.state.store
    with store.transaction() as c:
        first = updates.dispatch(c, MORNING)
        c.execute("UPDATE update_queue SET sent_at=? WHERE bot=?", (H.shift(H.now(), minutes=-30), first))
        second = updates.dispatch(c, MORNING)
        assert second and second != first
        assert c.execute("SELECT state FROM update_queue WHERE bot=?", (first,)).fetchone()[0] == "sent"
        job = c.execute("SELECT id FROM jobs WHERE bot_id=? ORDER BY rowid DESC LIMIT 1", (first,)).fetchone()[0]
        c.execute(
            "UPDATE jobs SET held=0,released=? WHERE id=?",
            (json.dumps({"warm": True, "waited": 1800, "at": H.now()}), job),
        )
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id=? AND held=1", (second,))  # the second is not out
        assert updates.dispatch(c, MORNING) is None  # let go just now: it is out, and inside its pickup limit
        assert c.execute("SELECT state FROM update_queue WHERE bot=?", (first,)).fetchone()[0] == "sent"


@pytest.mark.parametrize("redo", [False, True])
def test_an_update_posted_after_midnight_settles_only_a_scheduled_request(api, redo):
    store = api.app.state.store
    with store.transaction() as c:
        ops = bot_id(c, "ops")
        day, following = "2026-09-29", "2026-09-30"
        updates.requeue(c, ops, day, 1, None, redo=int(redo))
        updates.send_request(c, updates.queue_row(c, ops, day))
        outgoing = updates.queue_row(c, ops, day)
        c.execute("UPDATE jobs SET state='completed' WHERE message_id=?", (outgoing["message_id"],))
        updates.post(c, ops, "- Sent the invoices", day=following)

        assert not updates.settle_sent(c, outgoing)
        assert updates.queue_row(c, ops, day)["state"] == ("queued" if redo else "posted")


def test_onboarding_keeps_an_update_waiting_and_names_the_miss(api):
    from backend import statuses

    with api.app.state.store.transaction() as c:
        ops = bot_id(c, "ops")
        day = updates.today(MORNING)
        c.execute("UPDATE bot_config SET onboarding_state=? WHERE bot=?", (statuses.NEEDS_SETUP, ops))
        updates.requeue(c, ops, day, 1, None)

        assert updates.dispatch(c, MORNING, build=False) is None
        queued = updates.queue_row(c, ops, day)
        assert queued["state"] == "queued" and queued["message_id"] is None

        next_morning = datetime(2026, 9, 30, 13, 0, tzinfo=timezone.utc)
        assert updates.dispatch(c, next_morning) != ops
        missed = updates.queue_row(c, ops, day)
        assert missed["state"] == "missed"
        assert "onboarding" in missed["reason"]

        c.execute("UPDATE bot_config SET onboarding_state=NULL WHERE bot=?", (ops,))
        c.execute("UPDATE update_queue SET state='skipped' WHERE bot<>?", (ops,))
        assert updates.dispatch(c, next_morning) == ops
        assert updates.queue_row(c, ops, updates.today(next_morning))["state"] == "sent"


def test_an_expired_queue_row_does_not_block_the_next_cycle(api):
    with api.app.state.store.transaction() as c:
        ops = bot_id(c, "ops")
        c.execute("UPDATE bots SET state='paused' WHERE id<>?", (ops,))
        updates.requeue(c, ops, "2026-09-28", 1, None)

        assert updates.dispatch(c, MORNING) == ops
        assert updates.queue_row(c, ops, "2026-09-28")["state"] == "missed"
        assert updates.queue_row(c, ops, updates.today(MORNING))["state"] == "sent"


def test_a_late_post_also_settles_an_expired_retry(api):
    with api.app.state.store.transaction() as c:
        ops = bot_id(c, "ops")
        day, following = "2026-09-28", updates.today(MORNING)
        updates.requeue(c, ops, day, 1, None)
        updates.send_request(c, updates.queue_row(c, ops, day))
        outgoing = updates.queue_row(c, ops, day)
        c.execute("UPDATE jobs SET state='completed' WHERE message_id=?", (outgoing["message_id"],))
        assert not updates.settle_sent(c, outgoing)
        assert updates.queue_row(c, ops, day)["state"] == "queued"
        updates.post(c, ops, "- Sent the invoices", day=following)

        assert updates.dispatch(c, MORNING, build=False) is None
        assert updates.queue_row(c, ops, day)["state"] == "posted"
