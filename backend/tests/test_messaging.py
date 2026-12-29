"""Messaging joins bot coverage to real mail and Slack records without widening access."""

from pathlib import Path

from backend.store import H, encode
from backend.tests.helpers.api import as_member, assign, get, post, runner  # noqa: F401
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401
from backend.tests.helpers.mail_api import put_mail, seed_org
from backend.tests.helpers.openapi_v2 import conforms
from backend import bot_settings as BS
from backend.modules.channels.slack import slack_channels as SC
from backend.auth import Identity


def setup_sources(api, tmp_path):
    seed_org(api)
    registry = Path(tmp_path) / "registry"
    registry.mkdir()
    api.app.state.store.settings.registry_dir = registry
    store = api.app.state.store
    with store.transaction() as c:
        ana = Identity("human:ana", "owner", "ana@acme.example")
        for cid, name, note, readers in (
            ("CCHANNEL1", "release_notes", "Product changes", ["doc-updater"]),
            ("CCHANNEL2", "uncovered", "Nobody reads this", []),
        ):
            SC.add(c, store.settings, ana, cid, readers=readers, post=False, note=note, name=name)
    put_mail(
        api,
        "ana@acme.example",
        msg_id="mail1",
        thread_id="thread1",
        subject="Customer asks for help",
        snippet="Please help",
        body="Please help us set up.",
        labels=["INBOX", "hub/triaged/inbox", "hub/needs-owner"],
        rule_hits=[{"id": "needs-human", "actions": {"label": "hub/needs-owner"}}],
    )
    with api.app.state.store.transaction() as c:
        BS.write(c, 'cpo', {'access': [{'service': 'gmail', 'identity': 'ana@acme.example'}]})
        c.execute("INSERT INTO registry_metadata VALUES('slack_workspace_url',?)", (encode("https://acme.slack.com/"),))
        c.execute(
            "INSERT INTO mail_agent_instructions VALUES(?,?,?,?)",
            ("inbox", "# Ana Inbox\n\nTriage incoming mail.", "runner-1", H.now()),
        )
        c.execute(
            "INSERT INTO slack_events(event_id,team_id,channel,channel_kind,thread_ts,reply_ts,ts,"
            "user_id,event_type,text,received_at,state,author,author_name,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "E1",
                "T1",
                "CCHANNEL1",
                "channel",
                "1789800000.000001",
                "",
                "1789800000.000001",
                "U1",
                "message",
                "Feature shipped for customers",
                H.now(),
                "stored",
                "human",
                "Ana",
                H.now(),
            ),
        )
        conv = H.open_conversation(
            c, H.TICO_ACTOR, [H.TICO_ACTOR, "bot:doc-updater"], kind="chat", subject="Slack channels", scope="direct"
        )
        message = H.feed(c, "bot:doc-updater", "New Slack channel message", conv)
        c.execute(
            "INSERT INTO slack_digests VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "digest-1",
                "doc-updater",
                conv["id"],
                message["id"],
                encode(["#release_notes"]),
                encode(["E1"]),
                1,
                0,
                H.now(),
            ),
        )


def test_source_and_message_access_does_not_follow_bot_visibility(api, tmp_path, fake_gmail):
    as_member(api, "ben@acme.example")
    setup_sources(api, tmp_path)
    ben = get(api, "messaging/bots", "ben-test")
    assert all(s["name"] != "ana@acme.example" for bot in ben["bots"] for s in bot["sources"])
    assert all(s["kind"] != "slack" for bot in ben["bots"] for s in bot["sources"])
    get(api, "messaging/bots/doc-updater", "ben-test", expected=404)
    get(api, "messaging/bots/inbox?source=email:ana@acme.example", "ben-test", expected=404)
    get(
        api,
        "messaging/bots/doc-updater/slack-thread?channel=CCHANNEL1&thread_ts=1789800000.000001",
        "ben-test",
        expected=403,
    )
    get(api, "messaging/bots/doc-updater/slack-digests/digest-1", "ben-test", expected=403)


def test_a_bots_slack_source_is_the_channel_it_reads_and_an_old_pass_stays_readable(api, tmp_path, fake_gmail):
    setup_sources(api, tmp_path)
    bots = {bot["bot"]: bot for bot in get(api, "messaging/bots", "ana-test")["bots"]}
    slack = [s for s in bots["doc-updater"]["sources"] if s["kind"] == "slack"]
    assert [(s["id"], s["name"], s["purpose"], s["post"]) for s in slack] == [
        ("slack:CCHANNEL1", "#release_notes", "Product changes", False)
    ]
    assert "slack_interval_minutes" not in bots["doc-updater"]
    assert "slack_digests" not in get(api, "messaging/bots/doc-updater", "ana-test")
    assert get(api, "messaging/bots/doc-updater/slack-digests/digest-1", "ana-test")["id"] == "digest-1"


def test_the_slack_thread_and_pass_answer_as_the_v2_contract_declares(api, tmp_path, fake_gmail):
    setup_sources(api, tmp_path)
    document = get(api, "openapi.json", "ana-test")
    ops = {op["operationId"]: op for methods in document["paths"].values() for op in methods.values()}
    for path, operation in (
        ("messaging/bots/doc-updater/slack-thread?channel=CCHANNEL1&thread_ts=1789800000.000001", "getBotSlackThread"),
        ("messaging/bots/doc-updater/slack-digests/digest-1", "getBotSlackPass"),
    ):
        answer = get(api, path, "ana-test")
        assert [m["event_id"] for m in answer["messages"]] == ["E1"]
        schema = ops[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        assert conforms(answer, schema, document) is None, conforms(answer, schema, document)


def test_a_bots_mail_and_review_count_are_read_from_gmail_with_rule_hits_from_runs(api, tmp_path, fake_gmail):
    from backend.modules.channels.mail import mailbox_access as MA

    setup_sources(api, tmp_path)
    with api.app.state.store.transaction() as c:
        box = MA.ensure_mailbox(c, "ana@acme.example", person_id="ana", created_by="human:ana")
        MA.grant(c, "human:ana", box["id"], "bot", "cpo", "read")
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
            "updated_at) VALUES('triage','Triage','person:ana','message',1,'{}',1,?,'person:ana',?)",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO automation_runs(id,automation_id,version,trigger_ref,started_at,status) "
            "VALUES('run_1','triage',1,'mail:ana@acme.example:mail1',?,'ok')",
            (H.now(),),
        )
    catalog = get(api, "messaging/bots", "ana-test")
    [source] = [s for bot in catalog["bots"] for s in bot["sources"] if s["id"] == "email:ana@acme.example"]
    assert source["needs_review"] == 1  # Gmail's own count of hub/needs-owner
    page = get(api, "messaging/bots/cpo?source=email:ana@acme.example", "ana-test")
    assert [(m["msg_id"], m["subject"], m["rule_hits"]) for m in page["mail"]] == [
        ("mail1", "Customer asks for help", ["Triage"])
    ]


def test_a_hidden_backlog_never_says_more_is_waiting():
    """The inbox's `more_*` flags count only items the caller could read: a tail it may not see stays unmentioned."""
    from backend.app import INBOX_LIMIT, _first_visible

    readable = [{"id": i, "ok": True} for i in range(INBOX_LIMIT)]
    hidden = [{"id": -1, "ok": False}]
    kept, more = _first_visible(readable + hidden, lambda m: m["ok"])
    assert kept == readable and more is False
    kept, more = _first_visible(readable + hidden + [{"id": -2, "ok": True}], lambda m: m["ok"])
    assert kept == readable and more is True
