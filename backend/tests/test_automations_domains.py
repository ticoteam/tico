"""The domains split out of automations.py: every moved name still reads as `automations.<name>` and is the moved
module's own object, each domain module loads without automations (so automations can import it at its top), and the
moved code reaches automations' names at call time, so a test that patches `automations.<name>` (fire, H, MAIL_CATEGORIES;
test_system_jobs_list's _monotonic and remove) patches the moved callers too. Moved code logs as `backend.automations`."""

import logging
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import automations
from backend import automation_access, automation_builtins, automation_mail, automation_triggers

ROOT = Path(__file__).resolve().parents[2]

MOVED = {
    automation_access: (
        "_key",
        "Chart",
        "_managers_down",
        "may_change",
        "may_pause",
        "_intake_inbox",
        "_may_end_intake_hold",
        "readable_intake_ids",
        "may_see",
        "may_reference",
        "_seen_if_builtin",
        "deletable",
        "_require",
        "_approved",
        "_stamp_blocked",
        "_by_agent_ops",
        "_bot_draft",
        "_owner_known",
        "_checked",
        "BOT_ARGS",
        "_bot_ids",
        "_actions",
        "_step_actions",
        "RUN_MODEL_KEYS",
        "_run_model_steps",
        "_stamp",
        "_stamps",
        "_checked_run_models",
        "_finds",
        "may_tell",
        "_chooser_fits",
        "_assistants",
        "owner_person",
        "owner_mailboxes",
        "_channel_readable",
        "may_read_inbox",
    ),
    automation_builtins: (
        "BUILTINS",
        "LIBRARIAN",
        "BRIEFING_KEY",
        "BRIEFING_PROMPT",
        "LISTENING_NAME",
        "LISTENING_MADE",
        "LISTENING_PROMPT",
        "briefing_flow",
        "is_briefing_routine",
        "_market_builtins",
        "listening_flow",
        "ensure_listening",
        "_posts_market",
        "_stands_down",
        "top_person",
        "_catalog",
        "ensure_builtins",
        "MIRROR_VIA",
        "MIRRORS_SQL",
        "HEALTH",
        "MIRROR_RETRY_SECONDS",
        "_mirror_failed",
        "_monotonic",
        "_health_mirror",
        "sync_system_mirrors",
    ),
    automation_triggers: (
        "_count",
        "_ring",
        "_guard",
        "LAST_RELEASE_SQL",
        "OPEN_HOLD",
        "_hold_row",
        "_counted",
        "RUNNABLE",
        "_runnable",
        "hold_of",
        "_hold",
        "_hold_told",
        "_unhold",
        "_absorbed",
        "_bot_away",
        "_no_input",
        "_stored_ref",
        "queue",
        "_queue",
        "_insert_run",
        "INTAKE_AUTOMATION",
        "replay_intake",
        "queue_intake",
        "queue_sweep",
        "_turn_chain",
        "_attempt_chain",
        "acting_for",
        "for_attempt",
        "turn_source",
        "fire",
        "hub_checks",
        "on_event",
        "_received_task",
        "MAIL_CATEGORIES",
        "_mail_category",
        "_calendar_invite",
        "mail_watch",
        "on_mail",
        "on_slack",
        "on_webhook",
        "_run_flow",
        "_only_if",
        "_bind_only_if",
        "turn_done",
        "_take_parked",
        "_take",
    ),
    automation_mail: (
        "_entries",
        "settle_mail",
        "_cancel_mail",
        "_chain_end",
        "_requeue",
        "_settle_run",
        "restate",
        "_mail_report",
        "_MAIL_DUE",
        "_send_off",
        "_computer_lease_ran_out",
        "_claim_workspace_mail",
        "_workspace_mail",
        "drain_workspace_mail",
    ),
}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_automations(module, name):
    assert getattr(automations, name) is getattr(module, name)
    if callable(getattr(module, name)) and not isinstance(getattr(module, name), re.Pattern):
        assert getattr(module, name).__module__ == module.__name__


def test_each_domain_lists_what_automations_re_exports():
    for module, names in MOVED.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


@pytest.mark.parametrize("module", sorted(m.__name__ for m in MOVED))
def test_a_domain_module_loads_without_automations(module):
    probe = f"import sys, {module}; print('backend.automations' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_every_automations_name_a_moved_module_reads_is_on_automations(module):
    # The moved code reaches automations' names at call time (`AU.H`, `AU.holds`): an import automations no longer
    # uses itself must stay, or the moved code fails only when it runs.
    read = set(re.findall(r"\bAU\.(\w+)", Path(module.__file__).read_text()))
    assert sorted(name for name in read if not hasattr(automations, name)) == []


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_moved_code_logs_as_automations(module):
    # test_system_jobs_list reads the mirror sync's warnings from the `backend.automations` logger.
    assert not hasattr(module, "log")
    assert automations.log.name == "backend.automations"


def test_a_failed_trigger_warns_on_the_automations_logger(monkeypatch, caplog):
    # fire never raises into the trigger's write: it logs and answers no runs. Alerts read `backend.automations`.
    def broken(c):
        raise RuntimeError("chain lookup failed")

    monkeypatch.setattr(automations, "_turn_chain", broken)
    with caplog.at_level(logging.WARNING):
        assert automations.fire(None, "event", {}, "e:1", lambda t: True) == []
    failed = [r for r in caplog.records if r.getMessage() == "automation trigger event failed"]
    assert [r.name for r in failed] == ["backend.automations"]


def test_a_patch_of_automations_fire_reaches_the_moved_webhook_trigger(monkeypatch):
    calls = []
    monkeypatch.setattr(automations, "fire", lambda c, kind, payload, ref, match, **kw: calls.append((kind, ref)) or [])
    assert automations.on_webhook(None, "tr-1", "Deploys", "json", "d-1", {"ok": True}, "") == []
    assert calls == [("webhook", "webhook:tr-1:d-1")]


def test_a_patch_of_automations_h_reaches_a_moved_trigger_check(monkeypatch):
    monkeypatch.setattr(automations, "flow_of", lambda row: {"owner": "bot:ops"})
    monkeypatch.setattr(automations, "H", SimpleNamespace(bot=lambda c, slug: {"state": "paused"}))
    assert automation_triggers._bot_away(None, {}) == "its bot is paused"
    monkeypatch.setattr(automations, "H", SimpleNamespace(bot=lambda c, slug: {"state": "active"}))
    assert automation_triggers._bot_away(None, {}) is None


def test_a_patch_of_a_moved_constant_on_automations_reaches_its_own_module(monkeypatch):
    # Moved code reads even its own module's names through automations.
    assert automations._mail_category(["INBOX", "CATEGORY_SOCIAL"]) == "social"
    monkeypatch.setattr(automations, "MAIL_CATEGORIES", {"CATEGORY_SOCIAL": "people"})
    assert automations._mail_category(["INBOX", "CATEGORY_SOCIAL"]) == "people"


def test_moved_pure_helpers_answer_as_before():
    assert automations._entries({"type": "action", "outputs": {"ok": True}}) == [{"ok": True}]
    assert automations._entries({"type": "filter", "outputs": {"actions": [{"ok": 1}, "x"]}}) == [{"ok": 1}]
    assert automations._calendar_invite([{"type": "text/calendar"}])
    assert automations._calendar_invite([{"name": "Invite.ICS"}])
    assert automations._calendar_invite(["x.ics"])  # a bare name is read as the name alone
    assert not automations._calendar_invite([{"name": "notes.txt"}, "notes.txt"])
    assert automations._key("person:ana") == "p:ana"
