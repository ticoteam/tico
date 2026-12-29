"""Wave 38D: a bot's messaging page reads and asks Gmail about that bot alone, waits on Gmail with no connection open,
and reads its Slack posts' messages together."""

import json

import pytest

from backend import gmail_live, google_tokens
from backend.auth import Identity
from backend.modules.channels.mail import mailbox_access as MA
from backend.modules.channels.slack import slack_bots as SB
from backend.modules.channels.slack import slack_channels as SC
from backend.store import H, Problem, encode
from backend.tests.helpers.api import get
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401
from backend.tests.helpers.task_privacy_reads import traced

SUPPORT, DOWN, REFUSED = "support@acme.example", "down@acme.example", "refused@acme.example"
BILLING, DOCS = "billing@acme.example", "docs@acme.example"
# cpo answers three mailboxes: one that works, one Gmail does not answer for, one no credential covers.
MAILBOXES = {SUPPORT: "cpo", DOWN: "cpo", REFUSED: "cpo", BILLING: "finance", DOCS: "doc-updater"}
CHANNEL, UNREAD = "CCHANNEL1", "CCHANNEL2"
THREAD = "1789800000.000001"


@pytest.fixture
def gmail(api, fake_gmail, monkeypatch):
    """The fake Gmail, which also notes the mailboxes it was given a token for (`minted`) and each call that waited
    while the connection a token was read on was still out of the pool (`waited_open`)."""
    store = api.app.state.store
    out, used, take, give = set(), set(), store._take, store._give
    fake_gmail.minted, fake_gmail.waited_open = [], []

    def taking():
        c = take()
        out.add(id(c))
        return c

    def giving(c):
        out.discard(id(c))
        give(c)

    def token(c, mailbox, service, write=False):
        fake_gmail.minted.append(mailbox)
        used.add(id(c))
        if mailbox == REFUSED:
            raise Problem("not_connected", "No credential covers this mailbox", 403)
        return "fake-gmail-token"

    def call(url, **kw):
        if out & used:
            fake_gmail.waited_open.append(url)
        return fake_gmail(url, **kw)

    monkeypatch.setattr(store, "_take", taking)
    monkeypatch.setattr(store, "_give", giving)
    monkeypatch.setattr(google_tokens, "token", token)
    monkeypatch.setattr(gmail_live, "gmail_call", call)
    return fake_gmail


@pytest.fixture
def world(api, gmail):
    gmail.down.add(DOWN)
    gmail.add(SUPPORT, "owed", subject="Asks for help", epoch=1_783_368_400, labels=("INBOX", "hub/needs-owner"))
    gmail.add(SUPPORT, "ready", subject="Asks again", epoch=1_783_368_500, labels=("INBOX", "hub/drafted"))
    gmail.add(SUPPORT, "plain", subject="Says thanks", epoch=1_783_368_600, labels=("INBOX",))
    gmail.add(BILLING, "bill", labels=("INBOX", "hub/needs-owner"))
    store = api.app.state.store
    with store.transaction() as c:
        people = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        people["people"][0]["inbox_bot"] = "cpo"
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(people),))
        c.execute("INSERT INTO registry_metadata VALUES('slack_workspace_url',?)", (encode("https://acme.slack.com/"),))
        for address, bot in MAILBOXES.items():
            box = MA.ensure_mailbox(c, address, kind="shared", created_by="human:ana")
            MA.grant(c, "person:ben", box["id"], "bot", bot, "read")
        MA.ensure_mailbox(c, "spare@acme.example", kind="shared", created_by="human:ana")
        ana = Identity("human:ana", "owner", "ana@acme.example")
        for cid, name, readers in ((CHANNEL, "release_notes", ["doc-updater"]), (UNREAD, "uncovered", [])):
            SC.add(c, store.settings, ana, cid, readers=readers, post=False, note="", name=name)
        for owner in ("bot:cpo", "bot:finance"):
            c.execute(
                "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
                "updated_at,next_due_at) VALUES(?,'Triage',?,'message',1,'{}',1,?,'person:ana',?,'2030-01-01T00:00:00Z')",
                ("auto-" + owner[4:], owner, H.now(), H.now()),
            )
        c.execute(
            "INSERT INTO automation_runs(id,automation_id,version,trigger_ref,started_at,status) "
            "VALUES('run_1','auto-cpo',1,?,'2026-02-01T00:00:00Z','ok')",
            (f"mail:{SUPPORT}:owed",),
        )
        c.execute(
            "INSERT INTO bot_agent_instructions VALUES('cpo','# Support',?,'2026-01-05T00:00:00Z')", ("runner-1",)
        )
        c.execute(
            "INSERT INTO slack_events(event_id,team_id,channel,channel_kind,thread_ts,reply_ts,ts,user_id,event_type,"
            "text,received_at,state,author,author_name,updated_at) "
            "VALUES('E1','T1',?,'channel',?,'',?,'U1','message','Feature shipped',?,'stored','human','Ana',?)",
            (CHANNEL, THREAD, THREAD, H.now(), H.now()),
        )
        posts = []
        for n in range(7):
            entry = {"id": CHANNEL, "name": "release_notes"}
            posts.append(SB.queue_post(c, "doc-updater", entry, THREAD, f"Post {n}")["message_id"])
            c.execute("UPDATE outbound_actions SET created_at=? WHERE id=?", (f"2026-02-0{n + 1}T00:00:00Z", posts[n]))
        # Of the seven, the owner reads five: one was deleted and one is said in a room of Cara's own.
        hers = H.open_conversation(
            c, "human:cara", ["human:cara", "bot:doc-updater"], kind="chat", subject="Hers", scope="direct"
        )
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), posts[5]))
        c.execute("UPDATE messages SET conversation_id=? WHERE id=?", (hers["id"], posts[6]))
        c.execute(
            "INSERT INTO slack_digests VALUES('digest-1','doc-updater',?,?,?,?,1,0,?)",
            (hers["id"], posts[0], encode(["#release_notes"]), encode(["E1"]), H.now()),
        )
    return api


def asked(gmail):
    """{mailbox: the Gmail calls made for it}, each by its path under the mailbox."""
    out = {}
    for path, _, _ in gmail.calls:
        mailbox, _, tail = path.split("/gmail/v1/users/", 1)[1].partition("/")
        out.setdefault(mailbox, []).append(tail)
    return out


def test_a_bots_page_asks_gmail_about_its_own_mailboxes_with_no_connection_open(world, gmail):
    page = get(world, "messaging/bots/cpo")
    assert set(asked(gmail)) == {SUPPORT, DOWN} and set(gmail.minted) == {SUPPORT, DOWN, REFUSED}
    assert gmail.waited_open == []
    assert gmail.minted.count(SUPPORT) == 1  # the count and the list share one token
    assert {s["name"]: s["needs_review"] for s in page["bot"]["sources"]} == {SUPPORT: 2, DOWN: 0, REFUSED: 0}
    assert page["bot"]["needs_review"] == 2 and page["bot"]["can_manage"] is True
    assert (page["bot"]["automation_count"], page["bot"]["last_run"]) == (1, "2026-02-01T00:00:00Z")
    assert [(m["msg_id"], m["rule_hits"]) for m in page["mail"]] == [("plain", []), ("ready", []), ("owed", ["Triage"])]
    assert page["instructions"] == {"content": "# Support", "updated_at": "2026-01-05T00:00:00Z", "published": True}
    assert [job["id"] for job in page["automations"]] == ["auto-cpo"]
    assert (page["source"], page["slack"], page["slack_posts"]) == ("", [], [])


def test_a_source_reads_its_own_mail_and_the_counts_kept_lately(world, gmail):
    get(world, "messaging/bots/cpo")
    gmail.calls.clear()
    page = get(world, f"messaging/bots/bot:cpo?source=email:{SUPPORT}")
    calls = asked(gmail)
    assert set(calls) == {SUPPORT} and all(tail.startswith("messages") for tail in calls[SUPPORT])
    assert len(page["mail"]) == 3 and page["bot"]["needs_review"] == 2 and gmail.waited_open == []
    # A mailbox Gmail does not answer for shows no mail, and the page still answers.
    assert get(world, f"messaging/bots/cpo?source=email:{DOWN}")["mail"] == []


@pytest.mark.parametrize(
    "path, token, status",
    [
        ("ghost", "ana-test", 404),
        ("ops", "ana-test", 404),  # no source of its own
        ("human:cpo", "ana-test", 404),  # a person's id is no bot's
        ("cpo", "cara-test", 404),  # sees the bot, none of its mailboxes
        (f"cpo?source=email:{BILLING}", "ana-test", 403),
    ],
)
def test_a_page_the_caller_may_not_open_asks_gmail_nothing(world, gmail, path, token, status):
    get(world, "messaging/bots/" + path, token, expected=status)
    assert gmail.calls == [] and gmail.minted == []


def test_a_bots_slack_posts_are_the_readable_ones_with_their_messages_read_at_once(world, gmail):
    page, statements = traced(world, lambda: get(world, f"messaging/bots/doc-updater?source=slack:{CHANNEL}"))
    assert [post["text"] for post in page["slack_posts"]] == [f"Post {n}" for n in (4, 3, 2, 1, 0)]
    assert {(p["channel"], p["thread_ts"], p["state"]) for p in page["slack_posts"]} == {(CHANNEL, THREAD, "ready")}
    assert [event["event_id"] for event in page["slack"]] == ["E1"] and page["mail"] == []
    assert len([s for s in statements if "FROM messages WHERE id" in s]) == 1


@pytest.mark.parametrize("token", ["ana-test", "ben-test"])
def test_the_list_shows_every_bot_without_reading_who_runs_each(world, gmail, token):
    store, auth = world.app.state.store, world.app.state.auth
    listed, statements = traced(world, lambda: get(world, "messaging/bots", token))
    assert not [s for s in statements if s.startswith("SELECT owner_id FROM bot_config WHERE bot=")]
    bots = {bot["bot"]: bot for bot in listed["bots"]}
    assert set(bots) == {"cpo", "finance", "doc-updater"}
    who = store.settings.test_identities[token]
    with store.read() as c:  # no snapshot, so each answer is read for itself
        assert {b: row["can_manage"] for b, row in bots.items()} == {
            b: auth.operator(c, who, b) or auth.manages(c, who, "bot", b) for b in bots
        }
    assert {b: row["needs_review"] for b, row in bots.items()} == {"cpo": 2, "finance": 0, "doc-updater": 0}
    assert [s["needs_review"] for s in bots["finance"]["sources"]] == [1]
    unassigned = ["spare@acme.example", "#uncovered"] if token == "ana-test" else []
    assert [s["name"] for s in listed["unassigned"]] == unassigned
    # A bot's own page says of it what the list does.
    assert get(world, "messaging/bots/cpo", token)["bot"] == bots["cpo"]


def one_snapshot(statements, first, last):
    """Whether the statement holding `first` and the later one holding `last` ran in one transaction."""
    start = next(i for i, s in enumerate(statements) if first in s)
    end = next(i for i, s in enumerate(statements) if last in s)
    between = {s.split()[0] for s in statements[start:end]}
    return start < end and "BEGIN" in statements[:start] and not between & {"BEGIN", "COMMIT", "ROLLBACK"}


def test_a_slack_thread_and_a_pass_are_each_read_in_one_snapshot(world):
    route = "messaging/bots/doc-updater/"
    thread, statements = traced(world, lambda: get(world, f"{route}slack-thread?channel={CHANNEL}&thread_ts={THREAD}"))
    assert [m["event_id"] for m in thread["messages"]] == ["E1"]
    assert one_snapshot(statements, "FROM bots WHERE id='doc-updater' OR slug=", "FROM slack_events WHERE channel=")
    get(world, f"{route}slack-thread?channel={UNREAD}&thread_ts={THREAD}", expected=403)
    get(world, f"{route}slack-thread?channel={CHANNEL}", expected=422)
    get(world, f"{route}slack-thread?channel={CHANNEL}&thread_ts=1.1", expected=404)

    digest, statements = traced(world, lambda: get(world, f"{route}slack-digests/digest-1"))
    assert (digest["id"], [m["event_id"] for m in digest["messages"]]) == ("digest-1", ["E1"])
    assert one_snapshot(statements, "FROM bots WHERE id='doc-updater' OR slug=", "FROM slack_events WHERE event_id")
    get(world, "messaging/bots/ghost/slack-digests/digest-1", expected=404)
    get(world, f"{route}slack-digests/digest-2", expected=404)
