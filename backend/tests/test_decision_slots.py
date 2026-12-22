"""The pause after a run of failed Decide calls (backend/decision_slots.py): short, and over at the first answer."""

from backend import decision_slots as CS


def test_five_failures_pause_calls_for_seconds_and_one_answer_ends_the_pause(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(CS.time, "monotonic", lambda: now)
    calls = CS.Calls(4, "Rule checks")
    for _ in range(CS.BREAKER_FAILURES):
        assert calls.admit() == (None, False)
        calls.done(False, False)
        calls.slots.release()
    assert calls.admit() == ("breaker", False)
    # Held writes wait on this, so it is seconds, not a minute.
    now += CS.BREAKER_SECONDS
    assert CS.BREAKER_SECONDS <= 15 and calls.admit() == (None, True)
    assert calls.admit() == ("breaker", False), "one probe at a time"
    calls.done(True, True)
    calls.slots.release()
    assert calls.admit() == (None, False)
