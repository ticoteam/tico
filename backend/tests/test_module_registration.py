"""Core reaches Support only through the hooks Support registers (backend/modules/support/registration.py): one call
fills each, and a second changes nothing (backend/api_routing.py register_modules)."""

from backend import api_routing, assistant, auth, health, onboarding, outbound_actions, scheduler, task_asks
from backend import task_effects, team_rules, vault_rotate, watchers
from backend.modules.support import registration, support_access, support_hq, support_triage


def test_each_core_hook_holds_supports_once_however_often_it_registers():
    api_routing.register_modules()
    api_routing.register_modules()
    assert auth._support_sessions is support_access
    assert isinstance(watchers.desk, registration.SupportDesk)
    assert scheduler.HOURLY_SWEEPS.count(registration.hourly_sweep) == 1
    assert task_effects.ENGINEERING_DONE.count(registration.engineering_done) == 1
    assert team_rules.SUPPORT_ACCESS_OFF.count(registration.access_off) == 1
    assert task_asks.ON_OK["support"] is registration.report_ok
    assert assistant.CARD_CHECKS["/api/v2/support/tickets"] is registration.check_card
    assert onboarding.PAGE_FIELDS.count(registration.page_fields) == 1
    assert health.CLAIMED_REPORTS == [registration.claimed_reports]
    assert outbound_actions.ADAPTERS[support_hq.CHANNEL] is registration.HELP_REPLIES
    assert vault_rotate.CONTEXTS["support_tickets.hq_secret"] is registration.ticket_context


def test_without_support_a_watcher_event_is_never_a_help_ticket():
    """Core's own HelpDesk, for a server with no Support: nothing is held, nothing is HQ's, every event applies."""
    desk = watchers.HelpDesk()
    assert desk.help_event(support_triage.WATCHER, support_triage.KEY_PREFIX + "1") is False
    assert desk.foreign_ref(support_hq.ORIGIN_PREFIX + "x") is False
    assert desk.pending(None, "bot", "hq:1") is False and desk.held(None, "bot", "hq:1", {"owner_id": "x"}) is False
    supported = registration.SupportDesk()
    assert supported.help_event(support_triage.WATCHER, support_triage.KEY_PREFIX + "1") is True
    assert supported.foreign_ref(support_hq.ORIGIN_PREFIX + "x") is True


def test_core_reaches_slack_calendar_and_mail_through_the_channels_registration():
    """backend/channel_hooks.py holds the channels' registration once register_modules ran, however often."""
    from backend import channel_hooks
    from backend.modules.channels import registration as channels

    api_routing.register_modules()
    api_routing.register_modules()
    assert channel_hooks.slack() is channels.SLACK
    assert channel_hooks.calendar() is channels.CALENDAR
    assert channel_hooks.mail() is channels.MAIL


def test_what_core_reads_of_mail_before_it_registers_is_mails_own():
    """Mail's errors Core raises and catches (automations' mail actions), and the values Core reads when it loads (the
    largest raw email, postal mail's relay trigger, the needs-owner label), live in Core and Mail reads them back: one
    class and one value each, so a Mail refusal is still caught as a refusal."""
    from backend import channel_hooks, gmail_live, hook_relay, system_routines
    from backend.modules.channels.mail import email_content, mail_lib, postal_mail
    from backend.modules.channels.mail.mail_lib import labels

    assert mail_lib.Refused is channel_hooks.Refused and mail_lib.Failure is channel_hooks.Failure
    assert labels.Refused is channel_hooks.Refused  # what label_name raises is what automations catches
    assert system_routines.failure_words(mail_lib.Refused("no")) == "Failed: Tico refused it"
    assert email_content.MAX_RAW == channel_hooks.MAX_RAW_EMAIL == gmail_live.MAX_RAW
    assert postal_mail.TRIGGER == channel_hooks.POSTAL_TRIGGER and postal_mail.TRIGGER in hook_relay.SYSTEM_TRIGGERS
    assert labels.NEEDS_OWNER == channel_hooks.NEEDS_OWNER_LABEL


def test_a_channel_nobody_registered_is_an_error_not_an_empty_channel(monkeypatch):
    import pytest

    from backend import channel_hooks

    monkeypatch.setattr(channel_hooks, "_slack", None)
    monkeypatch.setattr(channel_hooks, "_calendar", None)
    monkeypatch.setattr(channel_hooks, "_mail", None)
    with pytest.raises(LookupError, match="register_modules"):
        channel_hooks.slack()
    with pytest.raises(LookupError, match="register_modules"):
        channel_hooks.calendar()
    with pytest.raises(LookupError, match="register_modules"):
        channel_hooks.mail()
