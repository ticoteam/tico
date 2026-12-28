"""The Inbox's order (backend/inbox_rank.py): a pure function of the items, the person's marks and the time, so one read
gives one order. Guards the section precedence (a snooze or a Done holds only on the version it was made on; Done only
on a thread with an open @; a pin wins over hiding) and the score's terms."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import inbox_rank as R

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def ts(**shift):
    return (NOW + timedelta(**shift)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def item(ref="ask:v:r", lane="tasks", **fields):
    base = {"created_at": ts(), "item_version": "v1"}
    return R.Item(item_ref=ref, lane=lane, **{**base, **fields})


def test_an_unscored_item_starts_at_the_middle_and_each_boost_adds_its_share():
    assert R.score(item(), NOW) == 0.5
    assert R.score(item(due_at=ts(hours=-1)), NOW) == 0.8  # overdue
    assert R.score(item(due_at=ts(hours=47)), NOW) == 0.65  # due within 48 hours
    assert R.score(item(due_at=ts(hours=49)), NOW) == 0.5
    assert R.score(item(blocking=1), NOW) == 0.6
    assert R.score(item(blocking=5), NOW) == 0.7  # at most 0.20 for what it holds up
    assert R.score(item(direct=True, needs_owner=True), NOW) == 0.7
    # 0.50 * p_needs_me + 0.50 * priority / 3 once a model scores it
    assert R.score(item(p_needs_me=1.0, priority=3), NOW) == 1.0
    assert R.score(item(p_needs_me=0.2, priority=0), NOW) == 0.1


def test_age_sinks_an_item_by_at_most_a_fifth():
    week = R.score(item(created_at=ts(days=-7)), NOW)
    assert week == pytest.approx(0.5 - 0.05 * 3, abs=1e-4)  # log2(1 + 7) = 3
    assert R.score(item(created_at=ts(days=-5000)), NOW) == 0.3


def test_a_snooze_holds_only_while_its_time_is_to_come_and_on_the_version_snoozed():
    snoozed = R.Mark("snoozed", ts(hours=1), "v1")
    assert R.section(item(), snoozed, NOW) == "snoozed"
    assert R.section(item(), R.Mark("snoozed", ts(hours=-1), "v1"), NOW) == "main", "its time came"
    assert R.section(item(item_version="v2"), snoozed, NOW) == "main", "asked again: it is back"


def test_done_is_a_thread_at_the_version_marked_and_nothing_else():
    done = R.Mark("done", None, "41")
    thread = item("thread:t", "threads", item_version="41", open_mention=True)
    assert R.section(thread, done, NOW) == "done"
    assert R.section(item("thread:t", "threads", item_version="42", open_mention=True), done, NOW) == "main"
    assert R.section(item("thread:t", "threads", item_version="41"), done, NOW) == "done", "unread, with no open @"
    assert R.section(item(item_version="41"), done, NOW) == "main", "a task is answered, never Done"
    assert R.section(item("mail:m:t", "mail", item_version="41"), done, NOW) == "main"


def test_the_precedence_is_snoozed_then_done_then_pinned_then_hidden():
    hide = item(p_needs_me=0.1, priority=0, p_hide=0.9)
    assert R.section(hide, None, NOW) == "hidden"
    assert R.section(item(p_needs_me=0.1, priority=0, p_hide=0.69), None, NOW) == "main"
    assert R.section(hide, R.Mark(pinned=True), NOW) == "main", "a pin wins over hiding"
    assert R.section(hide, R.Mark("snoozed", ts(hours=1), "v1", pinned=True), NOW) == "snoozed"
    thread = item("thread:t", "threads", open_mention=True, p_hide=0.9, p_needs_me=0.0, priority=0)
    assert R.section(thread, R.Mark("done", None, "v1", pinned=True), NOW) == "done"


def test_order_is_score_then_oldest_then_ref_and_the_same_on_every_read():
    same_a = item("b", created_at=ts(hours=-1))
    same_b = item("a", created_at=ts(hours=-1))
    older = item("c", created_at=ts(hours=-2))  # older, but sinks a little with age
    urgent = item("d", due_at=ts(hours=-1))
    pairs = [(same_a, None), (older, None), (urgent, None), (same_b, None)]
    first = [r.item.item_ref for r in R.rank(pairs, NOW)]
    assert first == ["d", "a", "b", "c"]
    assert [r.item.item_ref for r in R.rank(list(reversed(pairs)), NOW)] == first
    tie = [(item("z", created_at=ts(hours=-3)), None), (item("y", created_at=ts(hours=-3)), None)]
    assert [r.item.item_ref for r in R.rank(tie, NOW)] == ["y", "z"]


def test_a_thread_the_person_wrote_last_is_hidden_unless_pinned_snoozed_or_done():
    """Sent mail: the ball is in someone else's court. Only a thread's own flag puts it there
    (inbox_threads._mine_last), and the person's own marks still win."""
    mine = item("thread:t", "threads", item_version="41", mine_last=True)
    assert R.section(mine, None, NOW) == "hidden"
    assert R.section(item("thread:t", "threads", item_version="42"), None, NOW) == "main", "someone else wrote: back"
    assert R.section(mine, R.Mark(pinned=True), NOW) == "main", "a pin keeps it where it is"
    assert R.section(mine, R.Mark("snoozed", ts(hours=1), "41"), NOW) == "snoozed"
    assert R.section(mine, R.Mark("done", None, "41"), NOW) == "done"
    assert R.section(mine, R.Mark(passed=True), NOW) == "passed"


def test_mail_from_the_person_or_a_company_inbox_is_hidden_unless_pinned_or_snoozed():
    """Mail from the person's own address or the company's own inboxes (inbox_mail.own_senders) is in Hidden, even
    when a model would keep it; the person's own marks still win, and only mail reads the flag."""
    own = item("mail:b:t", "mail", item_version="m1", own_sender=True, p_needs_me=1.0, priority=3.0, p_hide=0.0)
    assert R.section(own, None, NOW) == "hidden"
    assert R.section(item("mail:b:t", "mail", item_version="m1"), None, NOW) == "main"
    assert R.section(own, R.Mark(pinned=True), NOW) == "main", "a pin keeps it where it is"
    assert R.section(own, R.Mark("snoozed", ts(hours=1), "m1"), NOW) == "snoozed"
    assert R.section(own, R.Mark(passed=True), NOW) == "passed"
    assert R.section(item("ask:v:r", "tasks", own_sender=True), None, NOW) == "main", "a Tasks ask is not mail"
