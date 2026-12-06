"""A Stuck check as the migration 20261206070529_stuck_check_per_stage leaves one: a Monitor that asks the decision
model whether a bot's task quiet for 2 h has stalled, and wakes its owner. No company gets one by default any more, so
a test that watches a stall makes it."""

from backend import stage_rules as SR

ASK = "Has it stalled? Ignore if waiting on CI, a PR review, a watcher, or a person."


def stuck_check(c, pipeline_id="", stages=(), rule_id=SR.STUCK_CHECK):
    """Make the Stuck check on `stages` of `pipeline_id`, or company-wide when neither is given; its id."""
    rule = {
        "id": rule_id,
        "name": "Stuck check",
        "event": "timer",
        "timer": {"kind": "quiet", "hours": 2},
        "cond": {"turn": "bot"},
        "jev": ASK,
        "then": SR.MONITOR,
        "then_params": {"do": "wake_owner"},
        "reason": "A bot's task quiet for 2 h: stalled or waiting on something outside?",
        "builtin": "",
    }
    SR._insert(c, rule, pipeline_id, list(stages))
    return rule_id
