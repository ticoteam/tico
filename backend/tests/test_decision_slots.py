"""The pause after a run of failed Decide calls (backend/decision_slots.py): short, and over at the first answer."""

import time

from backend import decision_slots as CS


def test_five_failures_pause_calls_for_seconds_and_one_answer_ends_the_pause():
    calls = CS.Calls(4, "Rule checks")
    for _ in range(CS.BREAKER_FAILURES):
        assert calls.admit() == (None, False)
        calls.done(False, False)
        calls.slots.release()
    assert calls.admit() == ("breaker", False)
    # A bot's writes are held meanwhile, so it is seconds, not a minute.
    assert 0 < calls.until - time.monotonic() <= CS.BREAKER_SECONDS <= 15
    calls.until = 0.0  # the pause is over
    assert calls.admit() == (None, True)
    assert calls.admit() == ("breaker", False), "one probe at a time"
    calls.done(True, True)
    calls.slots.release()
    assert calls.admit() == (None, False)
