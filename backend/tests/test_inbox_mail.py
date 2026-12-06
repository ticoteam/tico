"""The Inbox's Mail lane (backend/modules/channels/mail/inbox_mail.py): the person's own mailbox's unread INBOX mail,
read live as metadata and kept in memory, never stored.

Guards: Gmail is asked for headers and labels only (format=metadata and a field mask with no snippet and no body); a
read is kept for half an hour and read again when Tico organizes the mailbox, when the watcher hears new mail and on a
refresh; a mailbox Gmail refuses or that does not answer is a status beside the other lanes, never a failed Inbox; only
the person's own personal mailbox is read, never a shared one; personal mail shown to an Assistant turn taints it.
Fictional people only: ben, ana."""

import urllib.parse

import pytest

from backend import channel_hooks, gmail_live, gmail_watch
from backend.modules.channels.mail import inbox_mail as M
from backend.store import H, Problem
from backend.tests.helpers.api import get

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
    """Gmail's REST answers for a list of unread messages, keeping each URL asked."""

    def __init__(self, messages):
        self.messages, self.urls = messages, []

    def __call__(self, url, *, token, data=None, **_kw):
        self.urls.append(url)
        path = urllib.parse.urlparse(url).path
        if path.endswith("/messages"):
            return 200, {"messages": [{"id": m["id"]} for m in self.messages], "resultSizeEstimate": len(self.messages)}
        if path.endswith("/labels"):
            return 200, {"labels": [{"id": "Label_9", "name": "hub/needs-owner", "type": "user"}]}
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
        "at": "1764900000000",
    },
    {
        "id": "m2",
        "thread": "t1",
        "from": "Ana <ana@acme.example>",
        "subject": "Re: Lease",
        "labels": ["INBOX", "UNREAD", "Label_9"],
        "at": "1764900600000",
    },
    {
        "id": "m3",
        "thread": "t2",
        "from": "News <news@list.example>",
        "subject": "Weekly",
        "labels": ["INBOX", "UNREAD"],
        "at": "1764800000000",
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
    reads = [u for u in gmail.urls if "/messages/" in u]
    assert reads and all("format=metadata" in u for u in reads)
    for url in reads:
        fields = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["fields"][0]
        assert "snippet" not in fields and "body" not in fields and "parts" not in fields
    asked = len(gmail.urls)
    mail_items(api)
    assert len(gmail.urls) == asked, "kept: no second read"
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM preferences WHERE value LIKE '%Lease%'").fetchone(), "nothing stored"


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


def test_organize_drops_the_kept_read(api, gmail, monkeypatch):
    mail_items(api)
    monkeypatch.setattr(gmail_live, "organize", lambda *a, **k: None)
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    from backend.modules.channels.mail import mail as mail_module

    monkeypatch.setattr(mail_module.mailbox_access, "may", lambda *a: {"organize": True})
    monkeypatch.setattr(mail_module.google_tokens, "covered", lambda *a: True)
    r = api.post(
        "/api/v2/mail/messages/organize",
        json={"mailbox": "ben@acme.example", "action": "mark_read", "ids": ["m1"]},
        headers={"Authorization": "Bearer ben-test", "Idempotency-Key": "k-1"},
    )
    assert r.status_code == 200, r.text
    asked = len(gmail.urls)
    mail_items(api)
    assert len(gmail.urls) > asked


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


def test_personal_mail_shown_taints_the_reader_turn(api, gmail, monkeypatch):
    tainted = []
    monkeypatch.setattr(
        type(channel_hooks.mail()), "taint_personal_read", lambda self, store, who, box: tainted.append(box)
    )
    get(api, "inbox/count", token="ben-test")
    assert tainted == [], "counts carry no sender or subject"
    mail_items(api)
    assert tainted == ["ben@acme.example"]
