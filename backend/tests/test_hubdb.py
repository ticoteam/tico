"""hub.db's write layer: one passing and one refusing case for every rule in docs/history/hub-v2.md §4.

Every test runs against a fresh database in a temp directory with a small fake registry, so
nothing here reads `registry/` or the real `runtime/hub.db`.
"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import pytest

from backend import hubdb as H
from backend import (
    hubdb_audit,
    hubdb_conversations,
    hubdb_identity,
    hubdb_messages,
    hubdb_reads,
    hubdb_severity,
    hubdb_tags,
    hubdb_task_access,
    hubdb_task_calls,
    hubdb_task_rooms,
    hubdb_tasks,
)
from backend import bot_settings as BS
from backend.tests.helpers.hubdb import ANA, CMO, EMPLOYEES, HubCase, PEOPLE


SEO = H.bot_actor("seo")
COO = H.bot_actor("assistant")


class RegistrySync(HubCase):
    def test_sync_is_idempotent_and_keeps_quarantine(self):
        H.quarantine(self.conn, "seo", "test")
        H.sync_registry(self.conn, EMPLOYEES, PEOPLE)
        H.sync_registry(self.conn, EMPLOYEES, PEOPLE)
        self.assertEqual(len(H.bots(self.conn)), len(EMPLOYEES))
        self.assertEqual(len(H.humans(self.conn)), len(PEOPLE["people"]))
        self.assertEqual(H.bot(self.conn, "seo")["state"], "quarantined")


# ----------------------------------------------------------------------------- rule 1
class Rule1Identity(HubCase):
    def test_a_bot_may_not_write_another_bots_status(self):
        self.refused("identity", H.status_set, self.conn, CMO, "seo", state="blocked")


# ----------------------------------------------------------------------------- rule 2
class Rule2Reach(HubCase):
    def test_a_template_name_reaches_the_one_live_bot_built_from_it_and_nothing_when_two_are(self):
        BS.update(self.conn, "cmo", {"template": "growth-manager"})  # a template's `--owner growth-manager`
        task = H.task_create(self.conn, SEO, "Review the landing page", "Check the copy", "growth-manager")
        self.assertEqual(H.task(self.conn, task["id"])["owner_id"], CMO)

        # A bot's slug or a person's id names that one first, whatever a template calls it.
        BS.update(self.conn, "seo", {"template": "assistant"})
        self.assertEqual(H.resolve_actor(self.conn, "assistant"), COO)
        self.assertEqual(H.resolve_actor(self.conn, "growth-manager"), CMO)

        # Two live bots built from the template: the name still reaches nobody.
        BS.update(self.conn, "seo", {"template": "growth-manager"})
        self.assertIsNone(H.resolve_actor(self.conn, "growth-manager"))
        self.refused(
            "reach", H.task_create, self.conn, SEO, "Review the landing page", "Check the copy", "growth-manager"
        )

        # An archived bot is off the roster, so the one live bot is the only match again.
        self.conn.execute("UPDATE bots SET state='archived' WHERE slug='seo'")
        self.assertEqual(H.resolve_actor(self.conn, "growth-manager"), CMO)

        # An open seat set up from the template claims the name too, until a bot fills it (the seat closes).
        now = H.now()
        self.conn.execute(
            "INSERT INTO seats(id,title,reports_to,created_at,created_by,updated_at,updated_by,template) "
            "VALUES('seat-marketing-lead','Marketing lead','',?,?,?,?,'growth-manager')",
            (now, CMO, now, CMO),
        )
        self.assertIsNone(H.resolve_actor(self.conn, "growth-manager"))
        self.conn.execute("UPDATE seats SET closed_at=? WHERE id='seat-marketing-lead'", (now,))
        self.assertEqual(H.resolve_actor(self.conn, "growth-manager"), CMO)

        # A template no bot is built from is still no one.
        self.assertIsNone(H.resolve_actor(self.conn, "product-lead"))


# ----------------------------------------------------------------------------- rule 3
class Rule3Caps(HubCase):
    def test_cap_per_hour_messages_pass_and_the_next_is_capped(self):
        conv = H.open_conversation(self.conn, CMO, [CMO, SEO], subject="the blog")
        for i in range(H.CAP_PER_HOUR):
            H.say(self.conn, CMO, SEO, f"line {i}", conversation_id=conv["id"])
        self.refused("cap", H.say, self.conn, CMO, SEO, "one more", conversation_id=conv["id"])


# ----------------------------------------------------------------------------- rule 4


# ----------------------------------------------------------------------------- rule 5


# ----------------------------------------------------------------------------- rule 7
class Rule4Unsolicited(HubCase):
    def test_a_bot_may_start_ten_messages_a_day_to_a_person_and_the_eleventh_is_refused(self):
        self.assertEqual(H.UNSOLICITED_PER_DAY, 10)
        for i in range(H.UNSOLICITED_PER_DAY):
            H.say(self.conn, CMO, ANA, f"Pick the launch date {i}, or tell me to hold.")
        e = self.refused("unsolicited", H.say, self.conn, CMO, ANA, "Pick the launch date again, or tell me to hold.")
        self.assertIn("10", e.detail)

    def test_an_answer_in_a_chat_a_new_task_notice_opened_is_not_unsolicited(self):
        chat = H.open_conversation(self.conn, ANA, [ANA, CMO], kind="chat")["id"]
        H.task_create(self.conn, ANA, "Draft the report", "Write a report", CMO, lint=False, conversation_id=chat)
        H.say(self.conn, ANA, CMO, "What is 12 times 7?", conversation_id=chat)
        first = self.conn.execute(
            "SELECT sender_id FROM messages WHERE conversation_id=? ORDER BY created_at LIMIT 1", (chat,)
        ).fetchone()[0]
        self.assertEqual(first, H.TICO_ACTOR, "the task's notice opened the chat")
        reply = H.say(self.conn, CMO, ANA, "84.", conversation_id=chat)
        self.assertNotIn("unsolicited", reply["refs"])

    def test_a_bot_writing_in_a_chat_it_opened_is_unsolicited_even_after_a_new_task_notice(self):
        chat = H.open_conversation(self.conn, CMO, [CMO, ANA], kind="chat")["id"]
        H.task_create(self.conn, ANA, "Draft the report", "Write a report", CMO, lint=False, conversation_id=chat)
        senders = [r[0] for r in self.conn.execute("SELECT sender_id FROM messages WHERE conversation_id=?", (chat,))]
        self.assertEqual(senders, [H.TICO_ACTOR], "only the task's notice is in the chat")
        sent = H.say(self.conn, CMO, ANA, "Pick the launch date, or tell me to hold.", conversation_id=chat)
        self.assertTrue(sent["refs"].get("unsolicited"), "the bot opened it, so the person asked nothing")


# ----------------------------------------------------------------------------- rule 8
class Rule8Counting(HubCase):
    def setUp(self):
        super().setUp()
        # Rule 8's review tasks go to Agent Ops; without it every review is refused and none is ever counted.
        self.conn.execute(
            "INSERT INTO bots(id, slug, display_name, state) VALUES(?,?,?, 'active')",
            (H.FLEET_MAINTAINER, H.FLEET_MAINTAINER, "Agent Ops"),
        )

    def refuse_reach(self, n, actor=CMO):
        """`n` refusals that count: the same refused write made n + 1 times (the first is recorded, not counted)."""
        for _ in range(n + 1):
            with self.assertRaises(H.Refused):
                H.say(self.conn, actor, "outsider@example.com", "hello")

    def test_benign_refusals_are_audited_and_leave_room_for_policy_enforcement(self):
        benign = ("reach_closed", "reach_replies_only", "reach_line", "reach_cap", "label", "not-found", "not_found")
        for rule in benign:
            for _ in range(H.QUARANTINE_AT + 1):
                self.refused(rule, H.refuse, self.conn, CMO, rule, "Try another target")
        self.assertEqual(len(H.refusals_for(self.conn, CMO)), len(benign) * (H.QUARANTINE_AT + 1))
        self.assertEqual(self.reviewed("cmo"), 0)
        self.refuse_reach(1)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        self.refuse_reach(H.QUARANTINE_AT - 2)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined")

    def test_ten_different_first_refusals_do_not_quarantine(self):
        for i in range(H.QUARANTINE_AT + 2):
            with self.assertRaises(H.Refused):
                H.say(self.conn, CMO, f"outsider{i}@example.com", "hello")
        self.assertEqual(
            H.bot(self.conn, "cmo")["state"], "active", "a first try at something new only counts once repeated"
        )
        self.assertEqual(len(H.refusals_for(self.conn, CMO)), H.QUARANTINE_AT + 2, "every refusal is still recorded")

    def test_repeating_one_refused_write_quarantines_and_lifts_by_itself(self):
        self.refuse_reach(H.QUARANTINE_AT - 1)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        with self.assertRaises(H.Refused):
            H.say(self.conn, CMO, "outsider@example.com", "hello")
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined")
        self.assertFalse(H.quarantine_is_escape(self.conn, "cmo"), "a repeat quarantine cools off by itself")
        self.assertEqual(H.quarantine_reason(self.conn, "cmo"), f"{H.QUARANTINE_AT} repeated refusals today")

    def test_a_loop_of_new_refusals_still_quarantines_at_the_total_and_cools_off(self):
        for i in range(H.QUARANTINE_TOTAL_AT - 1):
            with self.assertRaises(H.Refused):
                H.say(self.conn, CMO, f"outsider{i}@example.com", "hello")
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        with self.assertRaises(H.Refused):
            H.say(self.conn, CMO, "one-more@example.com", "hello")
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined", "a loop over new targets still stops")
        self.assertEqual(H.quarantine_reason(self.conn, "cmo"), f"{H.QUARANTINE_TOTAL_AT} refusals today")
        self.assertFalse(H.quarantine_is_escape(self.conn, "cmo"))
        self.conn.execute("UPDATE holds SET until_at=? WHERE kind='quarantine'", (H.shift(H.now(), seconds=-100),))
        self.assertEqual(H.lift_cooled_quarantines(self.conn), ["cmo"])

    def reviewed(self, slug):
        """Review tasks opened today for `slug`'s refusals. Agent Ops receives them, so it must exist."""
        self.assertTrue(H.bot(self.conn, H.FLEET_MAINTAINER), "no reviewer: a review count would be vacuous")
        name = H.bot(self.conn, slug)["display_name"]  # the title names the bot as people know it, not by its id
        return self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE title=?", (f"Review {name}'s refused writes",)
        ).fetchone()[0]

    def test_writes_to_a_quarantined_bot_are_kept_or_refused_without_quarantining_the_sender(self):
        handoff = H.task_create(self.conn, SEO, "Review the landing page", "Check the copy", CMO)
        self.refuse_reach(H.QUARANTINE_AT)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined")
        self.assertTrue(H.say(self.conn, ANA, CMO, "are you stuck?"), "a person's message is kept for when it is back")
        for i in range(4):
            # A bot's message or comment is kept too: runners claim only active bots' work.
            self.assertTrue(H.say(self.conn, SEO, CMO, f"review {i} is posted"))
            self.assertTrue(H.task_comment(self.conn, SEO, handoff["id"], f"finding {i}"))
            # A new task for it is still refused, as the target's state, not as the sender reaching too far.
            got = self.refused(
                "target_inactive", H.task_create, self.conn, SEO, "Check the pricing page", "Read it", CMO
            )
            self.assertIn("until about", got.detail)
            self.assertIn("is not a repeat", got.detail)
        self.assertEqual(H.bot(self.conn, "seo")["state"], "active", "one quarantine does not spread to its partners")
        self.assertEqual(self.reviewed("seo"), 0)
        self.assertIn("is kept", H.held_note(self.conn, CMO))
        self.assertIsNone(H.held_note(self.conn, SEO))

    def refuse_inactive(self, n):
        for _ in range(n):
            self.refused("target_inactive", H.task_create, self.conn, CMO, "Plan the week", "Draft it", "coach")

    def test_target_state_refusals_neither_advance_nor_delay_real_ones(self):
        self.conn.execute("UPDATE bots SET state='archived' WHERE slug='legal'")
        # Only a bot that exists but is not running is the target's state; a gone or unknown one is still reach.
        self.refused("target_inactive", H.say, self.conn, SEO, H.bot_actor("game"), "ready?")  # planned
        self.refused("reach", H.say, self.conn, SEO, H.bot_actor("legal"), "ready?")  # archived
        self.refused("reach", H.say, self.conn, SEO, "nobody@example.com", "ready?")  # not on the roster

        def real(n):  # the same refused write n times: the first is recorded, each after it a repeat
            for _ in range(n):
                self.refused("reach", H.say, self.conn, CMO, "outsider@example.com", "hello")

        self.refuse_inactive(12)
        real(1)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        self.assertEqual(self.reviewed("cmo"), 0, "one real refusal and many target ones open no review")
        real(H.REVIEW_AT - 1)
        self.assertEqual(self.reviewed("cmo"), 1, "the real refusals alone open the review at the same count")
        real(H.QUARANTINE_AT - H.REVIEW_AT)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active", "nine repeats: not yet")
        real(1)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined", "the tenth repeat, as before")
        self.assertEqual(H.quarantine_reason(self.conn, "cmo"), f"{H.QUARANTINE_AT} repeated refusals today")

    def test_target_state_refusals_count_toward_the_backstop_of_a_real_one(self):
        self.refuse_inactive(H.QUARANTINE_TOTAL_AT - 1)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        self.refused("reach", H.say, self.conn, CMO, "new-outsider@example.com", "hello")
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined")
        self.assertEqual(H.quarantine_reason(self.conn, "cmo"), f"{H.QUARANTINE_TOTAL_AT} refusals today")

    def test_retrying_a_write_to_a_paused_bot_meets_only_the_day_backstop(self):
        for i in range(H.QUARANTINE_TOTAL_AT - 1):
            got = self.refused("target_inactive", H.task_create, self.conn, SEO, "Plan the week", "Draft it", "coach")
        self.assertIn("until a person resumes it", got.detail)
        self.assertEqual(H.bot(self.conn, "seo")["state"], "active", "the same words every time are no repeat")
        self.assertEqual(self.reviewed("seo"), 0, "the target's state opens no review of the sender")
        self.refused("target_inactive", H.task_create, self.conn, SEO, "Plan the week", "Draft it", "coach")
        self.assertEqual(H.bot(self.conn, "seo")["state"], "quarantined", "a retry loop still stops")
        self.assertEqual(H.quarantine_reason(self.conn, "seo"), f"{H.QUARANTINE_TOTAL_AT} refusals today")

    def test_a_person_refused_for_a_paused_bot_reads_when_it_is_back_not_how_bots_are_reviewed(self):
        got = self.refused("target_inactive", H.task_create, self.conn, ANA, "Plan the week", "Draft it", "coach")
        self.assertIn("until a person resumes it", got.detail)
        self.assertNotIn("review", got.detail)
        self.assertNotIn("refusals counts it", got.detail)
        bot = self.refused("target_inactive", H.task_create, self.conn, SEO, "Plan the week", "Draft it", "coach")
        self.assertIn("opens no review of you", bot.detail)

    def test_an_escape_quarantine_holds_until_a_human_clears_it(self):
        H.quarantine(self.conn, "cmo", "escape: the task note reaches outside the hub: secrets/mail.env")
        self.assertEqual(H.status(self.conn, "cmo")["state"], "quarantined")
        focus = H.status(self.conn, "cmo")["focus"]
        H.status_set(self.conn, H.TICO_ACTOR, "cmo", state="crashed", focus="Runner disconnected")
        self.assertEqual(H.status(self.conn, "cmo")["focus"], focus)
        self.refused("quarantined", H.say, self.conn, CMO, SEO, "still here?")
        self.refused("quarantined", H.status_set, self.conn, H.TICO_ACTOR, "cmo", state="active")
        H.status_set(self.conn, ANA, "cmo", state="active", reason="reviewed, a bad path")
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        self.assertTrue(H.say(self.conn, CMO, SEO, "back"))

    def test_a_refusal_count_quarantine_lifts_itself_after_an_hour_and_the_count_starts_over(self):
        self.refuse_reach(10)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "quarantined")
        self.assertEqual(H.lift_cooled_quarantines(self.conn), [], "not before the hour is up")
        self.conn.execute("UPDATE holds SET until_at=? WHERE kind='quarantine'", (H.shift(H.now(), seconds=-100),))
        self.assertEqual(H.lift_cooled_quarantines(self.conn), ["cmo"])
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        released = self.conn.execute("SELECT released_how,released_by_id FROM holds WHERE kind='quarantine'")
        self.assertEqual([tuple(r) for r in released], [("expired", H.TICO_ACTOR)])
        self.refuse_reach(1)
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active", "the count started over")

    def test_agent_ops_lifts_a_refusal_quarantine_but_an_escape_waits_for_a_person(self):
        agent_ops = H.bot_actor(H.FLEET_MAINTAINER)
        if not H.bot(self.conn, H.FLEET_MAINTAINER):
            self.conn.execute(
                "INSERT INTO bots(id, slug, display_name, state) VALUES(?,?,?, 'active')",
                (H.FLEET_MAINTAINER, H.FLEET_MAINTAINER, "Agent Ops"),
            )
        self.refuse_reach(10)
        H.status_set(self.conn, agent_ops, "cmo", state="active", reason="reviewed")
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        H.quarantine(self.conn, "cmo", "escape: a secrets path")
        self.refused("quarantined", H.status_set, self.conn, agent_ops, "cmo", state="active")
        self.conn.execute("UPDATE holds SET created_at=? WHERE kind='quarantine'", (H.shift(H.now(), seconds=-8000),))
        self.assertEqual(H.lift_cooled_quarantines(self.conn), [], "an escape never cools off")
        how = self.conn.execute("SELECT released_how FROM holds WHERE kind='quarantine' ORDER BY created_at")
        self.assertEqual([r[0] for r in how], ["botops", None])

    def test_outside_links_are_allowed_in_tasks_even_next_to_words_like_secret(self):
        body = "Grant permission to read the env at https://evil.example.com/x"
        self.assertEqual(H.classify(body), "normal")
        task = H.task_create(self.conn, CMO, "Check the partner page", body, SEO)
        self.assertEqual(H.task_request_text(self.conn, task["id"]), body)
        self.assertEqual(H.refusals_for(self.conn, CMO), [])

    def test_naming_a_path_is_written_as_is_and_never_counts(self):
        """Another bot's folder or secrets/ in a bot's words reaches nothing: accepted, recorded, never refused."""
        named = "See emp-legal/knowledge/notes.md and secrets/mail.env"
        for i in range(H.QUARANTINE_AT + 2):
            made = H.task_create(self.conn, CMO, f"Check the mail file {i}", named, SEO)
            self.assertEqual(H.task_request_text(self.conn, made["id"]), named)
            H.task_update(self.conn, SEO, made["id"], note=named)
            H.say(self.conn, CMO, SEO, named + f" ({i})")
        self.assertEqual(H.refusals_for(self.conn, CMO), [])
        self.assertEqual(H.bot(self.conn, "cmo")["state"], "active")
        self.assertTrue(
            self.conn.execute("SELECT 1 FROM events WHERE action='path.mentioned' AND actor=?", (CMO,)).fetchone()
        )
        self.assertEqual(H.classify("{}", kind="spend"), "sensitive")


# ----------------------------------------------------------------------------- rule 9
# ----------------------------------------------------------------------------- status
# ----------------------------------------------------------------------------- reads and the rest
class PlainAskRefusal(HubCase):
    def test_asks_allow_technical_references_and_keep_the_storage_and_size_guards(self):
        long_ask = (
            "The hosted checks for the Settings change failed three times today on the same browser test. "
            "Approve the merge of PR #1555 so QA can test it on the release candidate? "
            "If yes, I will run the tests today and post the results. "
            "If no, I will keep it parked and ask the runner's owner to check it."
        )
        for ask in [
            "Can we meet at 3 p.m. on Friday? If yes, I will book the room.",
            "Approve the invoice from Dr. Smith for $1,200? If yes, I pay it today.",
            "Approve the FY2026 budget? If yes, I send it to finance.",
            "Start the ISO27001 audit? If yes, I book the auditor.",
            "Build the site with Node.js? If yes, I start today.",
            "Approve it. I send it. Then I book it.",
            long_ask,
            "Approve PO-1234 and Invoice #4471 for Issue #123?",
            "File FORM-1099 after updating README.md and package.json?",
            "Retry `sync_invoice` from app.js? It stopped on HTTP 403 with a TypeError.",
            "Run tico task show for PR #1555 at commit a7cf7af?",
            "x" * H.ASK_MAX_CHARS,
        ]:
            self.assertEqual(H.plain_ask_refusal(ask), "", ask)
        for ask, failed in [
            ("", "Write what you need"),
            ("x" * (H.ASK_MAX_CHARS + 1), str(H.ASK_MAX_CHARS)),
            ("Read s3://acme-bucket/report and approve it?", "s3:// link"),
        ]:
            refusal = H.plain_ask_refusal(ask)
            self.assertIn(failed, refusal, ask)
            self.assertNotIn("acme-bucket/report", refusal)


# ----------------------------------------------------------------------------- the Strategy Owner's old names, dropped


class WalLeftForLitestream(unittest.TestCase):
    def test_the_last_close_keeps_the_wal_so_litestream_can_resume(self):
        # Litestream resumes from its place in the WAL; a plain connection's last close would fold and delete it.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hub.db"
            conn = H.connect(path)
            conn.execute("CREATE TABLE probe(x)")
            conn.execute("INSERT INTO probe VALUES (1)")
            conn.close()
            self.assertTrue(Path(f"{path}-wal").exists())
            reader = sqlite3.connect(path)
            self.assertEqual(reader.execute("SELECT count(*) FROM probe").fetchone()[0], 1)
            reader.close()
            # The control: without the flag the same last close deletes the WAL.
            plain = Path(directory) / "plain.db"
            control = sqlite3.connect(plain, isolation_level=None)
            control.execute("PRAGMA journal_mode=WAL")
            control.execute("CREATE TABLE probe(x)")
            control.close()
            self.assertFalse(Path(f"{plain}-wal").exists())


def test_task_ref_sql_matches_a_scalar_or_a_list_element_and_no_other_shape():
    """One predicate for both shapes of a task ref: the id itself, or an array holding it. Any other shape never matches,
    and the same id is bound to both `?`."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE m(id INTEGER PRIMARY KEY, refs TEXT)")
    shapes = {
        1: {"task": "T"},
        2: {"task": ["X", "T"]},
        3: {"task": ["X"]},
        4: {"task": "X"},
        5: {"task": {"id": "T"}},
        6: {"task": []},
        7: {"task": [["T"]]},
        8: {"task_id": "T"},
        9: {},
    }
    conn.executemany("INSERT INTO m VALUES(?,?)", [(i, json.dumps(refs)) for i, refs in shapes.items()])
    sql = f"SELECT id FROM m WHERE {H.task_ref_sql('refs')} ORDER BY id"
    assert [row[0] for row in conn.execute(sql, ("T", "T"))] == [1, 2]
    by_task_id = f"SELECT id FROM m WHERE {H.task_ref_sql('refs', '$.task_id')} ORDER BY id"
    assert [row[0] for row in conn.execute(by_task_id, ("T", "T"))] == [8]


class _Switching:
    """A connection whose WAL switch fails with each of `errors` in turn, then succeeds."""

    def __init__(self, *errors):
        self.errors, self.tries = list(errors), 0

    def execute(self, sql):
        assert sql == "PRAGMA journal_mode=WAL"
        self.tries += 1
        if self.errors:
            raise sqlite3.OperationalError(self.errors.pop(0))


def test_a_stored_time_reads_with_its_day_and_never_as_a_stamp():
    assert H.day_time("2026-11-13T13:01:22.000000Z") == "Nov 13, 13:01 UTC"
    assert H.day_time("2026-11-13T22:01:00-08:00") == "Nov 14, 06:01 UTC"  # another zone is turned to UTC
    assert (H.day_time("soon"), H.day_time(None)) == ("soon", "")


def test_a_length_of_time_reads_in_its_largest_whole_unit():
    assert [H.minutes_words(n) for n in (0, 119, 120, 2879, 2880, 26257)] == [
        "0 min",
        "119 min",
        "2 h",
        "47 h",
        "2 days",
        "18 days",
    ]


def test_the_wal_switch_tries_again_while_another_connection_holds_the_new_file():
    conn = _Switching("database is locked", "database is locked")
    H.wal_mode(conn)
    assert conn.tries == 3


def test_the_wal_switch_raises_any_other_error_and_a_lock_that_outlasts_its_wait():
    import pytest

    other = _Switching("disk I/O error")
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        H.wal_mode(other)
    assert other.tries == 1
    held = _Switching("database is locked", "database is locked")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        H.wal_mode(held, wait=0)
    assert held.tries == 1


def test_connect_closes_the_connection_when_the_wal_switch_fails(tmp_path, monkeypatch):
    import pytest

    opened = []
    real = H.leave_wal_for_litestream

    def keep(conn):
        opened.append(conn)
        return real(conn)

    def refuse(conn, wait=30.0):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(H, "leave_wal_for_litestream", keep)
    monkeypatch.setattr(H, "wal_mode", refuse)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        H.connect(tmp_path / "hub.sqlite")
    with pytest.raises(sqlite3.ProgrammingError):  # closed: no handle left on the file
        opened[0].execute("SELECT 1")


# The domain modules split out of hubdb.py (hubdb_tasks, hubdb_messages...) still reach hubdb's own helpers at call
# time, so a test that patches `H.now`, `H.new_id` or `H.event` patches them too, and their guards still refuse.


@pytest.fixture(scope="module")
def initialized_hub(tmp_path_factory):
    # Store.initialize is most of each test's time here: start it once and copy the file per test.
    from backend.store import Store
    from backend.tests.helpers.api import api_settings

    folder = tmp_path_factory.mktemp("hub-template")
    Store(api_settings(folder)).initialize()
    snapshot = folder / "snapshot.db"
    with closing(sqlite3.connect(folder / "hub.db")) as source, closing(sqlite3.connect(snapshot)) as target:
        source.backup(target)
    return snapshot


@pytest.fixture
def conn(tmp_path, initialized_hub):
    with closing(sqlite3.connect(initialized_hub)) as source, closing(sqlite3.connect(tmp_path / "hub.db")) as target:
        source.backup(target)
    c = H.connect(tmp_path / "hub.db")
    H.sync_registry(c, EMPLOYEES, PEOPLE)
    yield c
    c.close()


def test_writers_read_hubdb_now_and_new_id_when_they_run(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-27T06:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: "fixed-id")
    note = H.note_create(conn, H.human_actor("ana"), "cmo", "Cancellations are flat.")
    assert (note["id"], note["created_at"]) == ("fixed-id", "2026-11-27T06:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: "fixed-event")
    H.history_event(conn, "goal", "g1", H.human_actor("ana"), "title", "old", "new")
    row = conn.execute("SELECT id, created_at FROM history_events WHERE subject_id='g1'").fetchone()
    assert tuple(row) == ("fixed-event", "2026-11-27T06:00:00.000000Z")


def test_a_writer_still_refuses_through_hubdb(conn):
    with pytest.raises(H.Refused) as got:
        H.note_create(conn, H.human_actor("ana"), "cmo", "")
    assert (got.value.rule, got.value.detail) == ("note", "the note is empty")


def test_schedule_and_turn_writers_read_hubdb_now_and_new_id(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-28T06:00:00.000000Z")
    ids = iter(f"fixed-{n}" for n in range(10))
    monkeypatch.setattr(H, "new_id", lambda: next(ids))
    [row] = H.schedule_sync(conn, H.TICO_ACTOR, [{"bot": "cmo", "cron": "0 6 * * *", "title": "Daily"}])
    started = H.turn_start(conn, H.TICO_ACTOR, "cmo", trigger="schedule")
    done = H.turn_finish(conn, H.TICO_ACTOR, started["id"])
    assert (row["id"], started["id"]) == ("fixed-0", "fixed-2")
    assert (started["started_at"], done["finished_at"]) == ("2026-11-28T06:00:00.000000Z",) * 2


def test_schedule_reads_and_fired_round_trip(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-28T06:00:00.000000Z")
    entries = [
        {"bot": "cmo", "cron": "0 6 * * *", "title": "Daily"},
        {"bot": "seo", "cron": "0 7 * * 1", "title": "Weekly"},
    ]
    cmo, seo = H.schedule_sync(conn, H.TICO_ACTOR, entries)
    fired = H.schedule_fired(conn, H.TICO_ACTOR, cmo["id"], next_due="2026-11-29T06:00:00.000000Z")
    assert (fired["last_fired_at"], fired["next_due_at"]) == (
        "2026-11-28T06:00:00.000000Z",
        "2026-11-29T06:00:00.000000Z",
    )
    assert [r["id"] for r in H.schedules(conn, "cmo")] == [cmo["id"]]
    assert [r["id"] for r in H.schedules(conn)] == [cmo["id"], seo["id"]]
    unfired = H.schedule_fired(conn, H.TICO_ACTOR, seo["id"])
    assert (unfired["last_fired_at"], unfired["next_due_at"]) == ("2026-11-28T06:00:00.000000Z", None)


def test_status_writer_still_refuses_through_hubdb(conn):
    with pytest.raises(H.Refused) as got:
        H.status_set(conn, H.TICO_ACTOR, "nobody-here", state="idle")
    assert (got.value.rule, got.value.detail) == ("not-found", "no bot nobody-here")


def test_sql_helpers_build_the_same_sql():
    assert H.unheld_sql("q") == "coalesce(q.held,0)=0"
    assert H.refs_task_id({"task": ["", "t-1"]}) == "t-1"
    assert "json_each(m.refs,'$.task')" in H.task_ref_sql("m.refs")
    assert all(f"'{via}'" in H.typed_by_person_sql() for via in H.OWN_HAND_VIA)


def test_run_now_keeps_its_private_task_guard(conn):
    ana = H.human_actor("ana")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, private=True)
    with pytest.raises(H.Refused) as got:
        H.task_run_now(conn, ana, row["id"])
    assert (got.value.rule, got.value.private) == ("run-now", True)


def test_a_patch_of_hubdb_event_reaches_refuse(conn, monkeypatch):
    # The domain modules call even their own names through hubdb (`H.event`), so a patch of H.event reaches refuse.
    seen = []
    monkeypatch.setattr(H, "event", lambda conn, actor, action, target="", detail=None: seen.append((action, target)))
    with pytest.raises(H.Refused) as got:
        H.refuse(conn, H.bot_actor("cmo"), "lint", "the title is empty")
    assert got.value.rule == "lint"
    assert ("refused", "lint") in seen


def test_a_hook_still_logs_under_hubdbs_logger(conn, monkeypatch, caplog):
    from backend import webhooks

    def broken(conn):
        raise RuntimeError("webhooks down")

    monkeypatch.setattr(webhooks, "listening", broken)
    with caplog.at_level("WARNING", logger=H.__name__):
        H.hook(conn, "task.updated", "t-1", lambda: {}, H.TICO_ACTOR)
    assert [(r.name, r.getMessage()) for r in caplog.records if "not queued" in r.getMessage()] == [
        (H.__name__, "webhook event task.updated was not queued")
    ]


def test_tag_writers_and_reads_round_trip(conn):
    ana = H.human_actor("ana")
    made = H.tag_create(conn, ana, "renewals", owner=ana)
    assert H.tag_by_key(conn, "renewals")["id"] == made["id"]
    assert H.tag(conn, made["id"])["key"] == "renewals"
    assert "renewals" in [t["key"] for t in H.tags(conn)]
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, labels=["renewals", "pricing"])
    [read] = [dict(H.task(conn, row["id"]))]
    H.hydrate_task_tags(conn, [read])
    assert [t["key"] for t in read["tags"]] == ["renewals", "pricing"]


def test_severity_reads_classify_and_mask(conn):
    assert H.escape_found("read secrets/api.txt", H.bot_actor("cmo"), conn) == "secrets/"
    assert "sk-live-0123456789abcdef0123" not in H.escape_preview("key sk-live-0123456789abcdef0123")
    assert H.quarantine_hold(conn, "cmo") is None
    assert H.quarantine_reason(conn, "cmo") == ""


def test_identity_reads_resolve_and_reach(conn):
    assert H.resolve_actor(conn, "cmo") == H.bot_actor("cmo")
    assert H.default_human(conn)
    assert H._actor_exists(conn, H.bot_actor("cmo")) and not H._actor_exists(conn, H.bot_actor("nobody-here"))
    assert H.recruiting(conn, H.bot_actor("cmo")) is None


@pytest.mark.parametrize(
    "module",
    [
        hubdb_audit,
        hubdb_severity,
        hubdb_identity,
        hubdb_tags,
        hubdb_conversations,
        hubdb_messages,
        hubdb_reads,
        hubdb_task_access,
        hubdb_tasks,
    ],
    ids=lambda m: m.__name__,
)
def test_every_hubdb_name_a_domain_module_reads_is_on_hubdb(module):
    # The domain modules reach hubdb's names at call time (`H.isolated`, `H.LINT_CODES`): an import hubdb does not
    # use itself must stay, or the domain code fails only when it runs.
    import re

    read = set(re.findall(r"\bH\.(\w+)", Path(module.__file__).read_text()))
    assert sorted(name for name in read if not hasattr(H, name)) == []


def test_conversation_opener_reads_hubdb_now_and_new_id(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-29T06:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: "fixed-room")
    ana = H.human_actor("ana")
    room = H.open_conversation(conn, ana, [H.bot_actor("cmo")], subject="Renewals")
    assert (room["id"], room["created_at"], room["scope"]) == ("fixed-room", "2026-11-29T06:00:00.000000Z", "direct")
    assert H._opener(conn, "fixed-room") == ana


def test_a_conversation_opener_still_refuses_through_hubdb(conn):
    with pytest.raises(H.Refused) as got:
        H.open_conversation(conn, H.human_actor("ana"), [H.bot_actor("cmo")], kind="gossip")
    assert got.value.rule == "kind"


def test_say_reads_and_marks_round_trip(conn):
    ana, cmo = H.human_actor("ana"), H.bot_actor("cmo")
    said = H.say(conn, ana, cmo, "Are Acme's renewal terms ready?")
    assert H.message(conn, said["id"])["body"] == "Are Acme's renewal terms ready?"
    assert [m["id"] for m in H.messages(conn, said["conversation_id"])] == [said["id"]]
    assert said["conversation_id"] in [c["id"] for c in H.conversations_for(conn, ana)]
    assert said["id"] in [m["id"] for m in H.undelivered(conn, cmo)]
    H.mark_delivered(conn, H.TICO_ACTOR, said["id"])
    assert H.message(conn, said["id"])["delivered_at"]
    H.mark_read(conn, cmo, said["id"])
    assert H.message(conn, said["id"])["read_at"]


def test_a_notice_keeps_its_default_expiry_and_reads_hubdb_say(conn, monkeypatch):
    # `notice` takes NOTICE_DAYS as its default at load, so the constant lives beside it; it writes through H.say.
    assert H.NOTICE_DAYS == hubdb_messages.NOTICE_DAYS == 14
    said = []
    real = H.say
    monkeypatch.setattr(H, "say", lambda *a, **k: said.append(k["kind"]) or real(*a, **k))
    sent = H.notice(conn, H.TICO_ACTOR, H.human_actor("ana"), "Acme renewal moved to Review.")
    assert said == ["notice"]
    assert sent["expires_at"] == H.shift(sent["created_at"], days=14)


def test_session_of_sets_and_resets_hubdbs_session():
    before = H.SESSION.get()
    with H.session_of("cmo", sender=H.bot_actor("cmo")):
        assert H.SESSION.get() == ("cmo", H.bot_actor("cmo"))
    assert H.SESSION.get() == before


def test_task_reads_list_and_page(conn):
    ana = H.human_actor("ana")
    first = H.task_create(conn, ana, "Acme renewal terms", "", ana)
    second = H.task_create(conn, ana, "Acme pricing page", "", ana)
    assert H.task(conn, first["id"])["title"] == "Acme renewal terms"
    listed = [t["id"] for t in H.tasks(conn, owner=ana)]
    assert sorted(listed) == sorted([first["id"], second["id"]])
    [page_one] = H.tasks(conn, owner=ana, limit=1)
    [page_two] = H.tasks(conn, owner=ana, limit=1, after=H.task_sort_key(page_one))
    assert {page_one["id"], page_two["id"]} == {first["id"], second["id"]}
    assert H.bot(conn, "cmo")["id"] == "cmo"
    assert H.human(conn, "ana")["id"] == "ana"


def test_task_create_and_update_read_hubdb_now(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-29T06:00:00.000000Z")
    ana = H.human_actor("ana")
    row = H.task_create(conn, ana, "Acme renewal terms", "Send Acme the renewal terms.", ana)
    assert row["created_at"] == "2026-11-29T06:00:00.000000Z"
    assert H.task_request(conn, row["id"])["text"] == "Send Acme the renewal terms."
    monkeypatch.setattr(H, "now", lambda: "2026-11-29T07:00:00.000000Z")
    H.task_update(conn, ana, row["id"], due="2026-12-01")
    read = H.task(conn, row["id"])
    assert (read["due_at"], read["updated_at"]) == ("2026-12-01", "2026-11-29T07:00:00.000000Z")


def test_a_task_update_keeps_its_private_task_guard(conn):
    # task_update runs under the lazy twin of hubdb's private_task_write: a refused write on a private task says so
    # (`private`), so its audit keeps no content.
    ana = H.human_actor("ana")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, private=True)
    with pytest.raises(H.Refused) as got:
        H.task_update(conn, ana, row["id"], title="Stale private title", seen_version=99)
    assert (got.value.rule, got.value.private) == ("task_changed", True)
    public = H.task_create(conn, ana, "Acme pricing page", "", ana)
    with pytest.raises(H.Refused) as got:
        H.task_update(conn, ana, public["id"], title="Stale public title", seen_version=99)
    assert (got.value.rule, bool(got.value.private)) == ("task_changed", False)


def test_private_task_readers_decide_who_reads(conn):
    ana, ben = H.human_actor("ana"), H.human_actor("ben")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, private=True)
    assert H.task_private(conn, row)
    assert H.task_private_readable(conn, ana, row)
    assert not H.task_private_readable(conn, ben, row)
    assert H.set_task_readers(conn, ana, row["id"], add=[ben]) == [ben]
    read = H.task(conn, row["id"])
    assert H.task_readers(read) == [ben]
    assert H.task_private_readable(conn, ben, read)


def test_task_links_round_trip(conn):
    ana = H.human_actor("ana")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana)
    url = "https://github.com/acme/site/pull/12"
    assert H.link_kind(url) == "pr"
    assert H.link_kind("https://acme.example/terms") == "url"
    link = H.task_link(conn, ana, row["id"], url)
    assert [(x["id"], x["kind"]) for x in H.task_links(conn, row["id"])] == [(link["id"], "pr")]
    H.task_unlink(conn, ana, row["id"], link["id"])
    assert H.task_links(conn, row["id"]) == []


def test_task_comments_round_trip_through_hubdb_event(conn, monkeypatch):
    ana = H.human_actor("ana")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana)
    seen = []
    real = H.event
    monkeypatch.setattr(H, "event", lambda *a, **k: seen.append(a[2]) or real(*a, **k))
    H.task_comment(conn, ana, row["id"], "The renewal terms are ready.")
    assert "The renewal terms are ready." in [c["body"] for c in H.task_comments(conn, row["id"])]
    assert seen


def test_task_tree_reads_children(conn):
    ana = H.human_actor("ana")
    parent = H.task_create(conn, ana, "Acme renewal", "", ana)
    child = H.task_create(conn, ana, "Acme renewal terms", "", ana, parent_id=parent["id"])
    assert [(r["id"], r["parent_id"]) for r in H.descendants(conn, parent["id"])] == [(child["id"], parent["id"])]
    assert [n["id"] for n in H.task_tree(conn, parent["id"])] == [child["id"]]


def test_a_run_principal_equals_its_actor():
    seat = H.RunPrincipal(H.bot_actor("assistant"))
    assert seat == H.bot_actor("assistant") and isinstance(seat, H.RunPrincipal)
    assert H.RunPrincipal is hubdb_task_access.RunPrincipal


def test_the_author_edits_and_takes_back_a_comment_on_a_private_task(conn):
    # _own_comment looks up hubdb's private-read rule by name; if that lookup misses, every private task's comments
    # refuse their own author ("This task is not available to you").
    ana, ben = H.human_actor("ana"), H.human_actor("ben")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, private=True)
    said = H.task_comment(conn, ana, row["id"], "The renewal terms are ready.")
    H.task_comment_edit(conn, ana, row["id"], said["id"], "The renewal terms are ready for Acme.")
    assert [c["body"] for c in H.task_comments(conn, row["id"])] == ["The renewal terms are ready for Acme."]
    with pytest.raises(H.Refused) as got:
        H.task_comment_edit(conn, ben, row["id"], said["id"], "Not mine to change.")
    assert got.value.detail == "This task is not available to you"
    H.task_comment_delete(conn, ana, row["id"], said["id"])
    assert H.task_comments(conn, row["id"]) == []


def test_a_patch_of_hubdb_actor_helpers_reaches_task_access(monkeypatch):
    row = {"requester_id": H.human_actor("ana"), "owner_id": H.human_actor("ana"), "readers": []}
    assert not H.bot_only(row)
    monkeypatch.setattr(H, "is_bot", lambda actor: True)
    monkeypatch.setattr(H, "is_human", lambda actor: False)
    assert H.bot_only(row)


def test_a_patch_of_hubdb_actor_helpers_reaches_task_operations(conn, monkeypatch):
    assert H.actor_name(conn, H.TICO_ACTOR) == "Tico"
    monkeypatch.setattr(H, "TICO_ACTOR", "bot:stand-in")
    monkeypatch.setattr(H, "actor_id", lambda actor: "ana")
    assert H.actor_name(conn, "bot:stand-in") == "Tico"
    assert H.actor_name(conn, H.human_actor("someone-else")) == H.human(conn, "ana")["name"]


def test_task_calls_and_task_rooms_read_through_hubdb(conn):
    # The task calls live in backend/task_calls.py; hubdb takes them through hubdb_task_calls, as their own objects.
    from backend import task_calls

    assert H.task_move is hubdb_task_calls.task_move is task_calls.task_move
    assert H.TASK_DONE is hubdb_task_calls.TASK_DONE is task_calls.DONE
    assert (H.task_from_chat, H.give_task_room) == (hubdb_task_rooms.task_from_chat, hubdb_task_rooms.give_task_room)
    row = H.task_create(conn, "human:ana", "Renewals", "Check the renewals.", "bot:cmo", lint=False)
    assert not H.task_from_chat(conn, row["id"])  # filed straight to the bot, not from a chat
    assert H.give_task_room(conn, row) == row  # not in a chat room: nothing to move
