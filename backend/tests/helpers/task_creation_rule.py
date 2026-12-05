"""Shared test helpers for the server-owned Task Creation Rule (`backend/task_creation_rule.py`)."""


class PlainDecide:
    """Fake Decide for the single `holds` noul question (questions/monitor.json)."""

    def __init__(self, noul=0.1, reason="", *, fail=None, before=None):
        self.noul = noul
        self.reason = reason
        self.fail = fail
        self.before = before
        self.calls = []

    def __call__(self, state, questions, label=None):
        self.calls.append({"state": state, "questions": questions, "label": label})
        if self.before:
            self.before()
        if self.fail:
            raise self.fail
        noul = self.noul(state, questions) if callable(self.noul) else self.noul
        return {
            "model": "jev-1.14",
            "usage": {"input_tokens": 200, "output_tokens": 10},
            "ms": 40,
            "answers": {"holds": {"type": "noul", "noul": noul, "reason": self.reason}},
        }
