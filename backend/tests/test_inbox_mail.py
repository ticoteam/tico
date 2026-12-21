"""The Inbox's Mail lane (backend/modules/channels/mail/inbox_mail.py): the person's own mailbox's unread INBOX mail,
read live as metadata and kept in memory, never stored.

Guards: Gmail is asked for headers and labels only (format=metadata and a field mask with no snippet and no body); a
read is kept for half an hour and read again when Tico organizes the mailbox, when the watcher hears new mail and on a
refresh; a mailbox Gmail refuses or that does not answer is a status beside the other lanes, never a failed Inbox; only
the person's own personal mailbox is read, never a shared one; personal mail shown to an Assistant turn taints it.
Fictional people only: ben, ana."""

import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from backend import channel_hooks, gmail_live, gmail_watch
from backend.modules.channels.mail import inbox_mail as M
from backend.store import H, Problem
from backend.tests.helpers.api import get, put
from backend.tests.helpers.assistant import assistant_turn, room
from backend.tests.helpers.mcp import call

# The fixtures' mail moved to two days ago, in its order: mail older than inbox_rank.MAIL_QUIET_DAYS goes to Hidden.
_SHIFT = int((datetime.now(timezone.utc) - timedelta(days=2)).timestamp() * 1000) - 1764900000000


def _at(ms: int) -> str:
    return str(ms + _SHIFT)


BEN = "human:ben"


@pytest.fixture(autouse=True)
def fresh_cache():
    M.clear()
    yield
    M.clear()


def mailbox(api, address="ben@acme.example", person="ben", kind="personal", mid="box-ben"):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES (?,?,?,?,'active',?,?,?)",
            (mid, address, person if kind == "personal" else None, kind, BEN, H.now(), H.now()),
        )


class FakeGmail:
    """Gmail's REST answers for a list of messages across threads, keeping each URL asked."""

    def __init__(self, messages):
        self.messages, self.urls = messages, []

    def __call__(self, url, *, token, data=None, **_kw):
        self.urls.append(url)
        path = urllib.parse.urlparse(url).path
        if path.endswith("/messages"):
            unread = [
                m
                for m in self.messages
                if "INBOX" in m["labels"] and "UNREAD" in m["labels"] and "DRAFT" not in m["labels"]
            ]
            return 200, {
                "messages": [{"id": m["id"], "threadId": m["thread"]} for m in unread],
                "resultSizeEstimate": len(unread),
            }
        if path.endswith("/labels"):
            return 200, {"labels": [{"id": "Label_9", "name": "hub/needs-owner", "type": "user"}]}
        if "/threads/" in path:
            tid = urllib.parse.unquote(path.rsplit("/", 1)[1])
            thread_msgs = [m for m in self.messages if m["thread"] == tid]
            if not thread_msgs:
                return 404, {"error": {"message": "Not found"}}
            return 200, {
                "id": tid,
                "messages": [
                    {
                        "id": m["id"],
                        "threadId": m["thread"],
                        "labelIds": m["labels"],
                        "internalDate": m["at"],
                        "payload": {
                            "headers": [
                                {"name": "From", "value": m["from"]},
                                {"name": "Subject", "value": m["subject"]},
                            ]
                        },
                    }
                    for m in thread_msgs
                ],
            }
        mid = urllib.parse.unquote(path.rsplit("/", 1)[1])
        m = next(x for x in self.messages if x["id"] == mid)
        headers = [{"name": "From", "value": m["from"]}, {"name": "Subject", "value": m["subject"]}]
        return 200, {
            "id": mid,
            "threadId": m["thread"],
            "labelIds": m["labels"],
            "internalDate": m["at"],
            "payload": {"headers": headers},
        }


MESSAGES = [
    {
        "id": "m1",
        "thread": "t1",
        "from": "Ana <ana@acme.example>",
        "subject": "Lease",
        "labels": ["INBOX", "UNREAD"],
        "at": _at(1764900000000),
    },
    {
        "id": "m2",
        "thread": "t1",
        "from": "Ana <ana@acme.example>",
        "subject": "Re: Lease",
        "labels": ["INBOX", "UNREAD", "Label_9"],
        "at": _at(1764900600000),
    },
    {
        "id": "m3",
        "thread": "t2",
        "from": "News <news@list.example>",
        "subject": "Weekly",
        "labels": ["INBOX", "UNREAD"],
        "at": _at(1764800000000),
    },
]


@pytest.fixture
def gmail(api, monkeypatch):
    mailbox(api)
    fake = FakeGmail(MESSAGES)
    monkeypatch.setattr(gmail_live, "gmail_call", fake)
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: "token")
    monkeypatch.setattr(gmail_watch, "watched", lambda c, address: True)
    return fake


def mail_items(api, **query):
    path = "inbox?lane=mail" + "".join(f"&{k}={v}" for k, v in query.items())
    return get(api, path, token="ben-test")


def test_mail_is_read_as_headers_alone_grouped_by_thread_and_kept(api, gmail):
    shown = mail_items(api)
    assert shown["mail_status"] == "ok"
    [lease, weekly] = shown["items"]
    assert (lease["item_ref"], lease["msg_ids"], lease["item_version"]) == ("mail:box-ben:t1", ["m2", "m1"], "m2")
    assert (lease["title"], lease["needs_owner"], weekly["needs_owner"]) == ("Re: Lease", True, False)
    reads = [u for u in gmail.urls if "/threads/" in u]
    assert reads and all("format=metadata" in u for u in reads)
    for url in reads:
        fields = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["fields"][0]
        assert "snippet" not in fields and "body" not in fields and "parts" not in fields
    list_urls = [u for u in gmail.urls if urllib.parse.urlparse(u).path.endswith("/messages")]
    assert list_urls
    q_param = urllib.parse.parse_qs(urllib.parse.urlparse(list_urls[0]).query)["q"][0]
    assert "newer_than:45d" in q_param and "-in:sent" in q_param
    asked = len(gmail.urls)
    mail_items(api)
    assert len(gmail.urls) == asked, "kept: no second read"
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM preferences WHERE value LIKE '%Lease%'").fetchone(), "nothing stored"


def test_a_quick_read_lists_only_mail_read_lately_and_never_asks_google(api, gmail, monkeypatch):
    """The quick first read (`quick=true`) is drawn while the full read runs: a mailbox not read lately waits for the
    full read, so the quick read never waits on Gmail, nor on a token refresh."""
    tokens = []
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: tokens.append(1) or "token")
    cold = mail_items(api, quick="true")
    assert (cold["quick"], cold["items"], cold["next_cursor"]) == (True, [], None)
    assert (gmail.urls, tokens) == ([], []), "a cold mailbox is the full read's to ask Google about"
    full = mail_items(api)
    assert full["quick"] is False and len(full["items"]) == 2
    asked = len(gmail.urls)
    warm = mail_items(api, quick="true")
    assert [i["item_ref"] for i in warm["items"]] == [i["item_ref"] for i in full["items"]]
    assert len(gmail.urls) == asked, "the kept read answers it"


def test_organizing_hearing_new_mail_and_refresh_each_read_gmail_again(api, gmail):
    mail_items(api)
    for drop in (
        lambda: channel_hooks.mail().inbox_mail_heard("ben@acme.example"),  # gmail_watch.check heard new mail
        lambda: M.invalidate("BEN@acme.example"),  # mail.organize on the mailbox
        lambda: None,  # refresh=1 below
    ):
        drop()
        asked = len(gmail.urls)
        mail_items(api, refresh="true")
        assert len(gmail.urls) > asked


def test_organize_drops_the_kept_read_and_read_and_archive_is_one_gmail_change(api, gmail, monkeypatch):
    """Mark read & archive is one Gmail change, never read without archived (or the reverse) when one of two fails."""
    mail_items(api)
    changes = []
    monkeypatch.setattr(
        gmail_live, "organize", lambda c, box, ids, add=(), remove=(): changes.append((ids, add, remove))
    )
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    from backend.modules.channels.mail import mail as mail_module

    monkeypatch.setattr(mail_module.mailbox_access, "may", lambda *a: {"organize": True})
    monkeypatch.setattr(mail_module.google_tokens, "covered", lambda *a: True)
    r = api.post(
        "/api/v2/mail/messages/organize",
        json={"mailbox": "ben@acme.example", "action": "read_and_archive", "ids": ["m1", "m2"]},
        headers={"Authorization": "Bearer ben-test", "Idempotency-Key": "k-1"},
    )
    assert r.status_code == 200, r.text
    assert changes == [(["m1", "m2"], (), ("UNREAD", "INBOX"))]
    assert r.json()["undo"]["action"] == "unread_and_unarchive"
    asked = len(gmail.urls)
    mail_items(api)
    assert len(gmail.urls) > asked


def test_a_read_out_while_the_mailbox_changed_is_not_kept(api, gmail, monkeypatch):
    """Gmail is read outside the lock: an organize (or new mail heard) that lands while the read is out drops it, so the
    read from before the change is never kept for half an hour."""
    real = gmail_live.inbox_unread
    reads = []

    def read_while_organized(c, address, limit, **kw):
        found = real(c, address, limit, **kw)
        reads.append(address)
        if len(reads) == 1:
            M.invalidate("ben@acme.example")  # mail.organize lands while this read is out
        return found

    monkeypatch.setattr(gmail_live, "inbox_unread", read_while_organized)
    mail_items(api)
    mail_items(api)
    assert len(reads) == 2, "the read from before the organize was not kept"
    mail_items(api)
    assert len(reads) == 2, "a read with no change while it was out is kept"


def test_a_mark_on_mail_is_on_a_thread_still_unread_in_the_inbox_read_live(api, gmail):
    """A pin or a clear holds no version, so Gmail is read live to prove the thread is still unread in the inbox; read or
    archived since, the mark is refused (404) and nothing is stored."""
    [lease, _weekly] = mail_items(api)["items"]
    asked = len(gmail.urls)
    put(api, "inbox/marks", {"item_ref": lease["item_ref"], "pinned": True}, token="ben-test")
    assert len(gmail.urls) > asked, "a pin reads Gmail live, not the kept read"
    gmail.messages = [m for m in MESSAGES if m["thread"] != "t1"]  # read or archived in Gmail since
    for body in ({"pinned": False}, {"clear_state": True}):
        put(api, "inbox/marks", {"item_ref": lease["item_ref"], **body}, token="ben-test", expected=404)
    snooze = {"item_ref": lease["item_ref"], "state": "snoozed", "until": H.shift(H.now(), days=1)}
    put(api, "inbox/marks", {**snooze, "expected_version": "m2"}, token="ben-test", expected=404)
    with api.app.state.store.read() as c:
        kept = c.execute("SELECT pinned FROM inbox_marks WHERE item_ref=?", (lease["item_ref"],)).fetchall()
    assert [tuple(r) for r in kept] == [(1,)], "only the pin made while it was there"


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (Problem("gmail_refused", "refused", 403), "refused"),
        (Problem("gmail_unavailable", "down", 502), "unavailable"),
        (TimeoutError("slow"), "unavailable"),
    ],
)
def test_a_gmail_that_refuses_or_is_down_never_fails_the_inbox(api, gmail, monkeypatch, failure, status):
    def fail(*_a, **_k):
        raise failure

    monkeypatch.setattr(gmail_live, "inbox_unread", fail)
    shown = get(api, "inbox", token="ben-test")
    assert shown["mail_status"] == status and not [i for i in shown["items"] if i["lane"] == "mail"]
    assert get(api, "inbox/count", token="ben-test")["mail_status"] == status


def test_only_the_persons_own_personal_mailbox_is_read(api, monkeypatch):
    mailbox(api, "team@acme.example", kind="shared", mid="box-team")
    monkeypatch.setattr(gmail_watch, "watched", lambda c, address: True)
    monkeypatch.setattr(gmail_live, "inbox_unread", lambda *a, **k: pytest.fail("a shared mailbox was read"))
    assert mail_items(api)["mail_status"] == "unconfigured"
    mailbox(api, "ana@acme.example", person="ana", mid="box-ana")
    assert mail_items(api)["mail_status"] == "unconfigured", "Ana's mailbox is not Ben's"


def test_the_taint_never_reads_the_mailbox_kind_again(api, monkeypatch):
    """The lane read the mailbox as personal: a switch to shared between that read and the taint must not skip it."""
    from types import SimpleNamespace

    from backend import visibility

    mailbox(api, kind="shared", mid="box-now-shared")  # what the mailbox is by the time the taint is written
    taints = []
    monkeypatch.setattr(visibility, "taint_assistant_turn", lambda store, who, source: taints.append(source))
    turn = SimpleNamespace(attempt_id="attempt-1", actor=BEN, via="assistant", role="human")
    channel_hooks.mail().taint_personal_read(api.app.state.store, turn, "ben@acme.example")
    assert taints == ["personal_mail"]


def test_personal_mail_shown_taints_the_reader_turn(api, gmail, monkeypatch):
    tainted = []
    monkeypatch.setattr(
        type(channel_hooks.mail()), "taint_personal_read", lambda self, store, who, box: tainted.append(box)
    )
    get(api, "inbox/count", token="ben-test")
    assert tainted == [], "counts carry no sender or subject"
    mail_items(api)
    assert tainted == ["ben@acme.example"]


def test_the_assistants_inbox_tool_shows_personal_mail_and_taints_its_turn(api, gmail):
    """tico_inbox_show is the Inbox's own read: Ben's Assistant sees the senders and subjects of Ben's mail over MCP,
    and its turn is tainted as Mail's routes taint it."""
    _, attempt = assistant_turn(api, "ben-test", "What is in my inbox?")
    assert not room(api, "ben-test").get("personal_tainted")
    err, shown = call(api, "tico_inbox_show", {"lane": "mail"}, token=attempt["token"])
    assert not err, shown
    assert [i["item_ref"] for i in shown["items"]] == ["mail:box-ben:t1", "mail:box-ben:t2"]
    assert room(api, "ben-test")["personal_tainted"] is True


def test_mail_waits_for_queued_automation_filters_and_invalidates_after_archive(api, gmail, monkeypatch):
    """Mail queued for an automation archive/label action is held out of the Inbox, and executing that action drops the
    cached Gmail read so the Inbox never shows stale pre-filter mail."""
    import json
    from datetime import datetime, timedelta, timezone

    from backend import automation_mail

    assert [i["item_ref"] for i in mail_items(api)["items"]] == ["mail:box-ben:t1", "mail:box-ben:t2"]
    # Queue an archive action for t2's message (m3): it is held out of the Inbox right away.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO automation_mail_actions(id, automation_id, mailbox, msg_id, action, args, state, created_at) "
            "VALUES ('act-1', 'auto-1', 'ben@acme.example', 'm3', 'archive', '{}', 'queued', ?)",
            (H.now(),),
        )
    assert [i["item_ref"] for i in mail_items(api)["items"]] == ["mail:box-ben:t1"]

    # Executing the archive invalidates the kept Gmail read so the next read fetches Gmail fresh.
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    monkeypatch.setattr(gmail_live, "organize", lambda *a, **k: None)
    monkeypatch.setattr(type(channel_hooks.mail()), "action_refusal", lambda *a, **k: None)
    row = {
        "id": "act-1",
        "automation_id": "auto-1",
        "run_id": None,
        "mailbox": "ben@acme.example",
        "msg_id": "m3",
        "action": "archive",
        "args": "{}",
        "result": "{}",
    }
    asked = len(gmail.urls)
    assert automation_mail._workspace_mail(api.app.state.store, row) == {"ok": True, "detail": "archived"}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE automation_mail_actions SET state='done' WHERE id='act-1'")
    mail_items(api)
    assert len(gmail.urls) > asked, "automation archive invalidated the Inbox mail cache"

    # Brand-new mail on a mailbox with an enabled message automation waits briefly for gmail_watch checked_at.
    now = datetime.now(timezone.utc)
    fresh_ms = str(int((now - timedelta(seconds=10)).timestamp() * 1000))
    gmail.messages = [
        *MESSAGES,
        {
            "id": "m4",
            "thread": "t4",
            "from": "Promo <p@spam.example>",
            "subject": "Sale",
            "labels": ["INBOX", "UNREAD"],
            "at": fresh_ms,
        },
    ]
    M.clear()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO automations(id, name, owner_id, trigger_type, enabled, builtin, flow, version, created_at, created_by_id, updated_at) "
            "VALUES ('auto-msg', 'Ben inbox', 'person:ben', 'message', 1, 0, ?, 1, ?, ?, ?)",
            (json.dumps({"trigger": {"type": "message", "inbox": "ben@acme.example"}}), H.now(), BEN, H.now()),
        )
        c.execute(
            "UPDATE mailboxes SET checked_at=? WHERE address='ben@acme.example'",
            ((now - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z",),
        )
    refs_waiting = [i["item_ref"] for i in mail_items(api)["items"]]
    assert "mail:box-ben:t4" not in refs_waiting, "held briefly until gmail_watch + pre-filters run"
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE mailboxes SET checked_at=? WHERE address='ben@acme.example'",
            (now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z",),
        )
    refs_after = [i["item_ref"] for i in mail_items(api)["items"]]
    assert "mail:box-ben:t4" in refs_after, "surfaced once gmail_watch checked past it"


def test_mail_skips_self_sent_and_already_replied_threads_but_keeps_drafts_and_new_replies(api, gmail):
    """Threads whose newest active message is SENT (self-sent or already replied to) stay out of Inbox; unsent DRAFTs,
    trashed SENT messages, and threads with a newer external reply still appear."""
    gmail.messages = [
        # t-replied: Ana sent unread msg, Ben already replied (SENT newer) -> hidden
        {
            "id": "r1",
            "thread": "t-replied",
            "from": "Ana <ana@acme.example>",
            "subject": "Re: Sojo",
            "labels": ["INBOX", "UNREAD"],
            "at": _at(1764900000000),
        },
        {
            "id": "r2",
            "thread": "t-replied",
            "from": "Ben <ben@acme.example>",
            "subject": "Re: Sojo",
            "labels": ["SENT"],
            "at": _at(1764900600000),
        },
        # t-self: Ben emailed himself -> hidden
        {
            "id": "s1",
            "thread": "t-self",
            "from": "Ben <ben@acme.example>",
            "subject": "Note to self",
            "labels": ["INBOX", "UNREAD", "SENT"],
            "at": _at(1764901000000),
        },
        # t-draft: Ana sent unread msg, Ben only has an unsent DRAFT -> still shown
        {
            "id": "d1",
            "thread": "t-draft",
            "from": "Ana <ana@acme.example>",
            "subject": "Partnership",
            "labels": ["INBOX", "UNREAD"],
            "at": _at(1764902000000),
        },
        {
            "id": "d2",
            "thread": "t-draft",
            "from": "Ben <ben@acme.example>",
            "subject": "Re: Partnership",
            "labels": ["DRAFT"],
            "at": _at(1764902600000),
        },
        # t-followup: Ben replied, then Ana replied again after Ben -> resurfaces
        {
            "id": "f1",
            "thread": "t-followup",
            "from": "Ana <ana@acme.example>",
            "subject": "Contract",
            "labels": ["INBOX", "UNREAD"],
            "at": _at(1764903000000),
        },
        {
            "id": "f2",
            "thread": "t-followup",
            "from": "Ben <ben@acme.example>",
            "subject": "Re: Contract",
            "labels": ["SENT"],
            "at": _at(1764903300000),
        },
        {
            "id": "f3",
            "thread": "t-followup",
            "from": "Ana <ana@acme.example>",
            "subject": "Re: Contract",
            "labels": ["INBOX", "UNREAD"],
            "at": _at(1764903600000),
        },
        # t-trashed: Ben's SENT reply was trashed -> does not suppress Ana's unread message
        {
            "id": "x1",
            "thread": "t-trashed",
            "from": "Ana <ana@acme.example>",
            "subject": "Question",
            "labels": ["INBOX", "UNREAD"],
            "at": _at(1764904000000),
        },
        {
            "id": "x2",
            "thread": "t-trashed",
            "from": "Ben <ben@acme.example>",
            "subject": "Re: Question",
            "labels": ["SENT", "TRASH"],
            "at": _at(1764904600000),
        },
    ]
    M.clear()
    shown = mail_items(api)["items"]
    refs = {i["item_ref"] for i in shown}
    assert refs == {"mail:box-ben:t-trashed", "mail:box-ben:t-followup", "mail:box-ben:t-draft"}
    followup = next(i for i in shown if i["item_ref"] == "mail:box-ben:t-followup")
    assert followup["msg_ids"] == ["f3", "f1"] and followup["item_version"] == "f3"

    # A 404 on one deleted/purged thread skips only that thread without blanking the Mail lane.
    orig_call = gmail.__call__

    def call_with_missing_thread(url, **kw):
        if "/threads/t-trashed" in url:
            return 404, {"error": {"message": "Requested entity was not found."}}
        return orig_call(url, **kw)

    gmail_live_orig = gmail_live.gmail_call
    gmail_live.gmail_call = call_with_missing_thread
    try:
        M.clear()
        res = mail_items(api)
    finally:
        gmail_live.gmail_call = gmail_live_orig
    assert res["mail_status"] == "ok"
    assert {i["item_ref"] for i in res["items"]} == {"mail:box-ben:t-followup", "mail:box-ben:t-draft"}


def test_mail_from_the_person_or_a_company_inbox_is_hidden_and_never_asked_about(api, gmail, monkeypatch):
    """Mail whose newest message is from one of the person's own addresses (their account email, the Gmail account
    they connected) or from a mailbox the company runs and connected (a shared or agent inbox) goes to Hidden, and
    Decide is not asked about it. A teammate writing from their own work address stays, even at the company's domain
    and even were a shared mailbox row at that address; a pin keeps it in the main list."""
    from backend import inbox_cache, judge
    from backend.tests.helpers.inbox_cache import FakeDecide

    def message(mid, sender, subject, n):
        return {
            "id": mid,
            "thread": "t-" + mid,
            "from": sender,
            "subject": subject,
            "labels": ["INBOX", "UNREAD"],
            "at": _at(1764900000000 + n * 60000),
        }

    gmail.messages = [
        message("ana", "Ana <ana@acme.example>", "Lease", 1),
        message("legal", "Legal <legal@acme.example>", "Re: Settlement offer", 2),
        message("me", "Ben <BEN@acme.example>", "Note from my phone", 3),
        message("home", "Ben <ben.home@gmail.example>", "Receipt", 4),
        message("cara", "Cara <cara@acme.example>", "Question", 5),
        message("news", "News <news@list.example>", "Weekly", 6),
    ]
    mailbox(api, "legal@acme.example", kind="shared", mid="box-legal")
    mailbox(api, "cara@acme.example", kind="shared", mid="box-cara")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT OR IGNORE INTO humans(id,name,email) VALUES('cara','Cara','cara@acme.example')")
        c.execute(
            "INSERT INTO google_connects(person_id,mailbox,status,created_at,updated_at) "
            "VALUES('ben','ben.home@gmail.example','connected','t','t')"
        )
    with api.app.state.store.read() as c:
        who = api.app.state.store.settings.test_identities["ben-test"]
        assert channel_hooks.mail().inbox_mail_own_senders(c, who) == {
            "ben@acme.example": "you",
            "ben.home@gmail.example": "you",
            "legal@acme.example": "company",
        }, "the records alone: never a teammate's address, never the domain"

    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    inbox_cache.CACHE.clear()
    try:
        put(api, "inbox/rules", {"rules": "Hide newsletters."}, token="ben-test")
        mail_items(api)
        assert inbox_cache.idle(10)
        main = {i["thread_id"]: i for i in mail_items(api)["items"]}
        assert set(main) == {"t-ana", "t-cara", "t-news"}
        asked = {item.get("subject") for call in fake.calls for item in call}
        assert asked == {"Lease", "Question", "Weekly"}, asked
        hidden = {i["thread_id"]: i["hidden_by"] for i in mail_items(api, section="hidden")["items"]}
        assert hidden == {"t-legal": "From a company inbox", "t-me": "From you", "t-home": "From you"}
        assert get(api, "inbox/count", token="ben-test")["hidden"] == 3
    finally:
        assert inbox_cache.idle(10)
        inbox_cache.CACHE.clear()

    put(api, "inbox/marks", {"item_ref": "mail:box-ben:t-legal", "pinned": True}, token="ben-test")
    assert "t-legal" in {i["thread_id"] for i in mail_items(api)["items"]}, "a pin keeps it in the main list"


def test_a_message_bots_mailbox_is_its_persons_own_never_a_company_inbox(api):
    """A message bot's mailbox at an address that is not its person's account email is a shared row
    (mailbox_access.kind_for), yet it stands for that person: their own ("you") in their Inbox, and never hidden in a
    teammate's as a company inbox. A stopped shared mailbox is no longer connected: its mail stays."""
    from backend.modules.channels.mail import mailbox_access
    from backend.tests.helpers.mail_api import seed_org
    from backend.tests.helpers.mail_targets import declare

    seed_org(api)
    declare(api, "ana@acme.team")
    with api.app.state.store.transaction() as c:
        mailbox_access.message_bot_changed(c, {"id": "ana", "email": "ana@acme.example"}, None, "", "inbox")
        assert c.execute("SELECT kind FROM mailboxes WHERE address='ana@acme.team'").fetchone()[0] == "shared"
    mailbox(api, "legal@acme.example", kind="shared", mid="box-legal")
    mailbox(api, "old@acme.example", kind="shared", mid="box-old")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE mailboxes SET status='stopped' WHERE id='box-old'")
    who = api.app.state.store.settings.test_identities
    with api.app.state.store.read() as c:
        assert M.own_senders(c, who["ben-test"]) == {"ben@acme.example": "you", "legal@acme.example": "company"}
        assert M.own_senders(c, who["ana-test"]) == {
            "ana@acme.example": "you",
            "ana@acme.team": "you",
            "legal@acme.example": "company",
        }


def test_inbox_mail_cache_and_generations_evict_expired_and_cap_size(monkeypatch):
    from concurrent.futures import Future

    M.clear()
    monkeypatch.setattr(M, "_CACHE_MAX", 3)
    now = 1000.0
    try:
        with M._LOCK:
            M._CACHE["expired@acme.example"] = (now - M.TTL - 5, [])
            M._CACHE["a@acme.example"] = (now - 3, [])
            M._CACHE["b@acme.example"] = (now - 2, [])
            M._CACHE["c@acme.example"] = (now - 1, [])
            M._CACHE["d@acme.example"] = (now, [])
            M._INFLIGHT[("inflight@acme.example", 1)] = Future()
            for addr in (
                "inflight@acme.example",
                "g1@acme.example",
                "g2@acme.example",
                "g3@acme.example",
                "g4@acme.example",
            ):
                M._GEN[addr] = 1
            M._prune_cache_locked(now)
            assert "expired@acme.example" not in M._CACHE
            assert list(M._CACHE) == ["b@acme.example", "c@acme.example", "d@acme.example"]
            assert "inflight@acme.example" in M._GEN
            assert len(M._GEN) == 3
    finally:
        M.clear()
