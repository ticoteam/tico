"""Validation tests for Option C flow primitives (backend/automation_flow.py): `gather`, `bot_turn` targeting
`assistant:<pid>`, `sweep` on a `message` automation, and `notify_person` action."""

import pytest

from backend import automation_actions as AA
from backend import automation_flow as F
from backend.automation_flow import Invalid, check


def message_flow(*steps, **extra):
    return {
        "name": "Inbox · ana",
        "owner": "person:ana",
        "trigger": {"type": "message", "inbox": "ana@acme.example"},
        "steps": list(steps),
        **extra,
    }


def refused(value, words):
    with pytest.raises(Invalid) as caught:
        check(value)
    assert words in str(caught.value), str(caught.value)


def test_action_args_matches_executor_actions():
    assert set(F.ACTIONS) == set(F.ACTION_ARGS) == set(AA.ACTIONS)
    assert "notify_person" in F.ACTIONS
    assert "gather" in F.STEP_TYPES


def test_gather_validates_after_find_and_rejects_bad_placement():
    find = {"id": "find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 20}
    gather = {"id": "gather", "type": "gather", "out": "digest"}
    turn = {"id": "turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": "Summarize: {{digest.items}}"}
    notify = {"id": "notify", "type": "action", "do": "notify_person", "args": {"text": "{{turn.text}}"}}
    saved = check(
        {
            "name": "Sweep",
            "owner": "person:ana",
            "trigger": {"type": "schedule", "cron": "0 8 * * *", "tz": "America/Los_Angeles"},
            "steps": [find, gather, turn, notify],
        }
    )
    assert saved["steps"][1]["type"] == "gather"

    # gather without preceding find is refused
    refused(message_flow(gather), "gather follows a find")
    # two gathers in one flow are refused
    refused(message_flow(find, gather, {"id": "gather2", "type": "gather"}), "at most one gather")
    # nested gather inside paths is refused
    refused(
        message_flow(find, {"id": "p", "type": "paths", "paths": [{"name": "a", "when": [], "steps": [gather]}]}),
        "top-level",
    )
    # invalid out name is refused
    refused(message_flow(find, {"id": "gather", "type": "gather", "out": "123bad"}), "out names")


def test_bot_turn_accepts_assistant_target_and_rejects_invalid_target():
    saved = check(message_flow({"id": "t", "type": "bot_turn", "bot": "assistant:ana", "prompt": "Hello"}))
    assert saved["steps"][0]["bot"] == "assistant:ana"
    refused(message_flow({"id": "t", "type": "bot_turn", "bot": "person:ana", "prompt": "Hello"}), "bot names")
    refused(message_flow({"id": "t", "type": "bot_turn", "bot": "assistant:", "prompt": "Hello"}), "bot names")


def test_notify_person_action_validates_push_boolean():
    check(message_flow({"id": "n", "type": "action", "do": "notify_person", "args": {"text": "VIP", "push": True}}))
    check(message_flow({"id": "n", "type": "action", "do": "notify_person", "args": {"text": "Digest"}}))
    refused(
        message_flow({"id": "n", "type": "action", "do": "notify_person", "args": {"text": "VIP", "push": "yes"}}),
        "push is true or false",
    )


def test_sweep_validates_on_message_automation_and_rejects_invalid_shapes():
    sweep = {
        "times": ["08:00", "16:00"],
        "tz": "America/Los_Angeles",
        "weekend_times": ["10:00"],
        "steps": [
            {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 50},
            {"id": "sw_gather", "type": "gather", "out": "digest"},
            {"id": "sw_turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": "{{digest.items}}"},
            {"id": "sw_notify", "type": "action", "do": "notify_person", "args": {"text": "{{sw_turn.text}}"}},
        ],
    }
    saved = check(
        message_flow(
            {
                "id": "gate",
                "type": "filter",
                "rules": [
                    {
                        "when": [{"field": "message.from", "op": "contains", "value": "vip@"}],
                        "then": [{"do": "notify_person", "args": {"text": "VIP", "push": True}}],
                    }
                ],
            },
            sweep=sweep,
        )
    )
    assert saved["sweep"]["times"] == ["08:00", "16:00"] and saved["sweep"]["weekend_times"] == ["10:00"]

    # Empty weekend_times is allowed (no sweeps on Sat/Sun)
    check(message_flow(sweep={**sweep, "weekend_times": []}))

    # Only allowed on message trigger
    refused(
        {
            "name": "Bad",
            "owner": "person:ana",
            "trigger": {"type": "schedule", "cron": "0 8 * * *", "tz": "UTC"},
            "steps": [],
            "sweep": sweep,
        },
        "message automation only",
    )
    # Invalid clock time, timezone, or weekend_times
    refused(message_flow(sweep={**sweep, "times": ["8am"]}), "clock times")
    refused(message_flow(sweep={**sweep, "times": []}), "clock times")
    refused(message_flow(sweep={**sweep, "tz": "Mars/Olympus"}), "time zone")
    refused(message_flow(sweep={**sweep, "weekend_times": ["25:00"]}), "weekend_times")
    # sweep.steps must start with find
    refused(
        message_flow(sweep={**sweep, "steps": [{"id": "n", "type": "action", "do": "note", "args": {"text": "hi"}}]}),
        "start with a find",
    )
    # Step IDs must be unique across steps and sweep.steps
    refused(
        message_flow({"id": "sw_find", "type": "action", "do": "note", "args": {"text": "hi"}}, sweep=sweep),
        "unique",
    )
    # Invalid together shape inside sweep.steps is rejected at save time
    refused(
        message_flow(
            sweep={
                **sweep,
                "steps": [
                    {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox", "together": True},
                    {"id": "sw_gather", "type": "gather"},
                ],
            }
        ),
        "one bot_turn",
    )
    # Oversized prompt after gather is rejected at save time (both in schedule and in sweep)
    too_big = "x" * (F.MAX_TEXT + 1)
    refused(
        {
            "name": "Big gather",
            "owner": "person:ana",
            "trigger": {"type": "schedule", "cron": "0 8 * * *", "tz": "UTC"},
            "steps": [
                {"id": "f", "type": "find", "source": "mail", "query": "in:inbox"},
                {"id": "g", "type": "gather"},
                {"id": "t", "type": "bot_turn", "bot": "assistant:ana", "prompt": too_big},
            ],
        },
        f"at most {F.MAX_TEXT}",
    )
    refused(
        message_flow(
            sweep={
                **sweep,
                "steps": [
                    {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox"},
                    {"id": "sw_gather", "type": "gather"},
                    {"id": "sw_turn", "type": "bot_turn", "bot": "assistant:ana", "prompt": too_big},
                ],
            }
        ),
        f"at most {F.MAX_TEXT}",
    )
    # Mail find inside a sweep on a slack:* inbox is rejected
    refused(
        {
            "name": "Slack inbox",
            "owner": "person:ana",
            "trigger": {"type": "message", "inbox": "slack:dm"},
            "steps": [],
            "sweep": sweep,
        },
        "Slack inbox",
    )
