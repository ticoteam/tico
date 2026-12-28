"""Delegate Inbox items to 1+ people or bots with an inline Team side chat (backend/inbox_pass.py).

Guards: passing creates/reuses one private `members` thread linked to `(owner_actor, item_ref)`, @mentions recipients
(waking bots), folds `side` onto the original card without duplicating in Threads, moves the item to `passed`
("With others") when `wait=True`, stays in `passed` during delegate-only chatter, returns to `main` on explicit
hand-back (`POST /api/v2/inbox/pass/return`) or a direct `@owner` mention, snapshots mail when `share_mail=True`
and leaks nothing when `share_mail=False`, and refuses non-members. Fictional people only: ana, ben, cara."""

import base64
import time

import pytest

from backend import gmail_live, gmail_watch, google_tokens
from backend.modules.channels.mail import inbox_mail as M
from backend.store import H
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.thread_seed import members_thread

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"


@pytest.fixture(autouse=True)
def fresh_mail_cache():
    M.clear()
    yield
    M.clear()


def _inbox(api, token="ben-test", **query):
    path = "inbox" + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
    return get(api, path, token=token)


def _seed_mail(api, monkeypatch, *, subject="Larkspur discount", body="Can we get 20% off?", attachment_name=None):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES ('box-ben','ben@acme.example','ben','personal','active',?,?,?)",
            (BEN, H.now(), H.now()),
        )
    monkeypatch.setattr(google_tokens, "covered", lambda c, mailbox: True)
    monkeypatch.setattr(google_tokens, "token", lambda c, mailbox, scope="gmail", write=False: "tok")
    monkeypatch.setattr(gmail_live, "_token", lambda *a, **k: "tok")
    monkeypatch.setattr(gmail_watch, "watched", lambda c, address: True)
    raw_body = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")

    def fake_gmail(url, *, token, data=None, **_kw):
        if "/messages" in url and "/threads/" not in url:
            return 200, {"messages": [{"id": "m1", "threadId": "g1"}], "resultSizeEstimate": 1}
        if "/labels" in url:
            return 200, {"labels": []}
        if "/threads/g1" in url:
            payload: dict = {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "Dana Ruiz <dana@larkspur.example>"},
                    {"name": "Subject", "value": subject},
                    {"name": "Date", "value": "Fri, 05 Dec 2026 10:00:00 +0000"},
                ],
                "body": {"data": raw_body},
            }
            if attachment_name:
                payload = {
                    "mimeType": "multipart/mixed",
                    "headers": payload["headers"],
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": raw_body}},
                        {
                            "mimeType": "application/pdf",
                            "filename": attachment_name,
                            "body": {"attachmentId": "att-1", "size": 1024},
                        },
                    ],
                }
            return 200, {
                "id": "g1",
                "messages": [
                    {
                        "id": "m1",
                        "threadId": "g1",
                        "labelIds": ["INBOX", "UNREAD"],
                        "internalDate": str(int(time.time() * 1000) - 3_600_000),  # within inbox_rank.MAIL_QUIET_DAYS
                        "snippet": body,
                        "payload": payload,
                    }
                ],
            }
        return 404, {}

    monkeypatch.setattr(gmail_live, "gmail_call", fake_gmail)


def test_pass_mail_with_snapshot_folds_side_chat_and_returns_only_on_handoff_or_owner_mention(api, monkeypatch):
    _seed_mail(
        api,
        monkeypatch,
        subject="Larkspur discount",
        body="Can we get 20% off?",
        attachment_name="order-form.pdf",
    )
    main_before = _inbox(api, "ben-test")
    assert [i["item_ref"] for i in main_before["items"]] == ["mail:box-ben:g1"]

    # Pass to Ana and Cara (share_mail=True default, wait=True default)
    res = post(
        api,
        "inbox/pass",
        {
            "item_ref": "mail:box-ben:g1",
            "to": [ANA, CARA],
            "note": "Can you check pricing terms?",
            "title": "Larkspur discount",
        },
        token="ben-test",
    )
    tid = res["thread_id"]
    assert res["passed"] is True
    assert set(res["members"]) == {ANA, CARA}

    # S1: mail.read audit event recorded for personal mailbox snapshot.
    with api.app.state.store.read() as c:
        ev = c.execute(
            "SELECT action, target FROM events WHERE actor=? AND action='mail.read' AND target='g1'",
            (BEN,),
        ).fetchone()
    assert ev is not None

    # Ben's Main Inbox no longer shows the mail OR a duplicate standalone side-chat thread.
    main_after = _inbox(api, "ben-test")
    assert main_after["items"] == []
    assert main_after["counts"]["passed"] == 1

    # Ben's With others (section=passed) shows the email with folded `side` chat metadata.
    passed = _inbox(api, "ben-test", section="passed")
    assert len(passed["items"]) == 1
    card = passed["items"][0]
    assert card["item_ref"] == "mail:box-ben:g1"
    assert card["side"]["thread_id"] == tid
    assert card["side"]["passed"] is True
    assert set(card["side"]["members"]) == {ANA, CARA}

    # The opening message in the Team chat contains the quoted email snapshot and attachment filename (S6).
    timeline = get(api, f"threads/{tid}/timeline?flat=1", token="ana-test")
    first_text = timeline["messages"][0]["body"]
    assert "Can you check pricing terms?" in first_text
    assert "Can we get 20% off?" in first_text
    assert "order-form.pdf" in first_text

    # Ana sees the Team chat in her Inbox with `passed_from` so she can hand it back.
    ana_inbox = _inbox(api, "ana-test")
    ana_card = next(i for i in ana_inbox["items"] if i.get("thread_id") == tid)
    assert ana_card["passed_from"]["owner"] == BEN
    assert ana_card["passed_from"]["waiting"] is True

    # Delegate-only chatter (Ana talks to Cara without @ben) does NOT bounce the item back to Ben's Main.
    post(api, f"threads/{tid}/messages", {"text": "Cara, I think 15% max."}, token="ana-test")
    assert _inbox(api, "ben-test")["items"] == []
    assert _inbox(api, "ben-test", section="passed")["items"][0]["side"]["unread"] == 1

    # Explicit hand-back from Ana brings it straight back to Ben's Main with `handed_back_by`,
    # AND clears the thread from Ana's own Inbox (S2).
    ret = post(api, "inbox/pass/return", {"thread_id": tid, "note": "Go with 15% on 2-yr."}, token="ana-test")
    assert ret["thread_id"] == tid and ret["returned"] is True and ret["owner"] == BEN
    # Calling return a second time is an idempotent no-op (no duplicate "Sent back" message).
    ret_dup = post(api, "inbox/pass/return", {"thread_id": tid, "note": "Duplicate"}, token="ana-test")
    assert ret_dup["returned"] is False
    tl_after_ret = get(api, f"threads/{tid}/timeline?flat=1", token="ana-test")
    assert sum(1 for m in tl_after_ret["messages"] if "Sent back to your Inbox." in m["body"]) == 1
    ana_after = _inbox(api, "ana-test")
    assert all(i.get("thread_id") != tid for i in ana_after["items"])
    back = _inbox(api, "ben-test")
    assert [i["item_ref"] for i in back["items"]] == ["mail:box-ben:g1"]
    assert back["items"][0]["side"]["passed"] is False
    assert back["items"][0]["side"]["handed_back_by"] == ANA
    assert back["counts"]["passed"] == 0


def test_pass_mail_without_share_mail_leaks_no_email_body_and_direct_owner_mention_resurfaces(api, monkeypatch):
    _seed_mail(api, monkeypatch, subject="Secret M&A", body="Confidential offer terms $50M")

    res = post(
        api,
        "inbox/pass",
        {
            "item_ref": "mail:box-ben:g1",
            "to": [ANA],
            "note": "Check our standard NDA template.",
            "share_mail": False,
        },
        token="ben-test",
    )
    tid = res["thread_id"]
    timeline = get(api, f"threads/{tid}/timeline?flat=1", token="ana-test")
    first_text = timeline["messages"][0]["body"]
    assert "Check our standard NDA template." in first_text
    assert "Confidential offer terms" not in first_text

    # Direct @ben mention in the Team chat resurfaces the item to Ben's Main inbox automatically.
    post(api, f"threads/{tid}/messages", {"text": "@ben NDA template is ready."}, token="ana-test")
    back = _inbox(api, "ben-test")
    assert [i["item_ref"] for i in back["items"]] == ["mail:box-ben:g1"]
    assert back["items"][0]["side"]["passed"] is False

    # S7: Re-passing with share_mail=True after initial share_mail=False attaches the snapshot once;
    # re-passing again with share_mail=True does not duplicate it, and wait=False returns to Main.
    res2 = post(
        api,
        "inbox/pass",
        {
            "item_ref": "mail:box-ben:g1",
            "to": [ANA],
            "note": "Actually here is the email.",
            "share_mail": True,
            "wait": True,
        },
        token="ben-test",
    )
    assert res2["thread_id"] == tid and res2["passed"] is True
    tl2 = get(api, f"threads/{tid}/timeline?flat=1", token="ana-test")
    snapped = [m for m in tl2["messages"] if "Confidential offer terms" in m["body"]]
    assert len(snapped) == 1

    res3 = post(
        api,
        "inbox/pass",
        {
            "item_ref": "mail:box-ben:g1",
            "to": [ANA],
            "note": "Keeping this in my Main now.",
            "share_mail": True,
            "wait": False,
        },
        token="ben-test",
    )
    assert res3["thread_id"] == tid and res3["passed"] is False
    tl3 = get(api, f"threads/{tid}/timeline?flat=1", token="ana-test")
    assert sum(1 for m in tl3["messages"] if "Confidential offer terms" in m["body"]) == 1
    assert [i["item_ref"] for i in _inbox(api, "ben-test")["items"]] == ["mail:box-ben:g1"]

    # Adding a brand-new reader (Cara) with share_mail=False is refused once the thread contains an email snapshot.
    post(
        api,
        "inbox/pass",
        {"item_ref": "mail:box-ben:g1", "to": [CARA], "note": "No email", "share_mail": False},
        token="ben-test",
        expected=422,
    )


def test_pass_reuses_side_chat_and_refuses_non_member_return(api):
    # Native thread in Ben's Inbox
    src_tid = members_thread(api, members=(ANA, BEN))
    post(api, f"threads/{src_tid}/messages", {"text": "@ben please review this thread."}, token="ana-test")
    ref = f"thread:{src_tid}"

    # Pass to Ana (reuse check on second pass adding Cara)
    first = post(api, "inbox/pass", {"item_ref": ref, "to": [ANA], "note": "First pass"}, token="ben-test")
    # Non-member Cara cannot return a thread she isn't in yet.
    post(api, "inbox/pass/return", {"thread_id": first["thread_id"]}, token="cara-test", expected=404)

    second = post(api, "inbox/pass", {"item_ref": ref, "to": [CARA], "note": "Adding Cara"}, token="ben-test")
    assert second["thread_id"] == first["thread_id"]
    assert set(second["members"]) == {ANA, CARA}

    # Ben's own take-back clears `passed` cleanly.
    post(api, "inbox/pass/return", {"thread_id": first["thread_id"]}, token="ben-test")
    main_refs = [i["item_ref"] for i in _inbox(api, "ben-test")["items"]]
    assert ref in main_refs
    assert f"thread:{first['thread_id']}" not in main_refs

    # S4: Passing a native thread and receiving a direct @ben mention in Team chat resurfaces it into Main.
    post(api, "inbox/pass", {"item_ref": ref, "to": [ANA], "note": "Back to Ana", "wait": True}, token="ben-test")
    assert ref not in [i["item_ref"] for i in _inbox(api, "ben-test")["items"]]
    post(api, f"threads/{first['thread_id']}/messages", {"text": "@ben ready for your call."}, token="ana-test")
    assert ref in [i["item_ref"] for i in _inbox(api, "ben-test")["items"]]

    # Archiving the old side chat and re-passing to Cara starts a fresh thread without leaking Ana in `members`.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), first["thread_id"]))
    fresh = post(api, "inbox/pass", {"item_ref": ref, "to": [CARA], "note": "Fresh thread"}, token="ben-test")
    assert fresh["thread_id"] != first["thread_id"]
    assert fresh["members"] == [CARA]


def test_auto_clear_skips_active_passed_thread(api):
    from backend import inbox as inbox_mod
    from backend import inbox_cache

    src_tid = members_thread(api, members=(ANA, BEN))
    post(api, f"threads/{src_tid}/messages", {"text": "FYI update on Q4."}, token="ana-test")
    ref = f"thread:{src_tid}"
    post(
        api, "inbox/pass", {"item_ref": ref, "to": [CARA], "note": "Please track this.", "wait": True}, token="ben-test"
    )

    from backend import inbox_threads

    put(api, "inbox/rules", {"rules": "Hide updates."}, token="ben-test")
    store = api.app.state.store
    auth = api.app.state.auth
    who = auth.settings.test_identities["ben-test"]
    with store.read_transaction() as c:
        built = inbox_mod.build(c, auth, who, store)
        version = inbox_threads.readable_version(c, auth, who, src_tid)
    assert ref in {item.item_ref for item, _ in built.pairs}
    clear = inbox_mod.auto_clear(store, auth, who, BEN, built)
    key = (BEN, inbox_cache.digest("Hide updates."), inbox_cache.LABEL, ref, "input")
    clear(key, inbox_cache.Verdict(priority=0.0, needs_me=0.0, hide=1.0), str(version))

    # Thread stays in Ben's With others (not marked done by auto_clear).
    passed_refs = [i["item_ref"] for i in _inbox(api, "ben-test", section="passed")["items"]]
    assert ref in passed_refs


def test_pass_to_bot_mentions_and_wakes_bot(api):
    with api.app.state.store.read() as c:
        bot = next(b for b in H.bots(c) if b.get("state") != "archived")
    bot_actor = "bot:" + bot["id"]
    src_tid = members_thread(api, members=(ANA, BEN))
    post(api, f"threads/{src_tid}/messages", {"text": "@ben pricing question."}, token="ana-test")

    res = post(
        api,
        "inbox/pass",
        {"item_ref": f"thread:{src_tid}", "to": [bot_actor], "note": "Draft a response."},
        token="ben-test",
    )
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT reason FROM message_deliveries d JOIN messages m ON m.id=d.message_id "
            "WHERE m.conversation_id=? AND d.recipient=?",
            (res["thread_id"], bot_actor),
        ).fetchone()
    assert row is not None and row["reason"] == "mention"
