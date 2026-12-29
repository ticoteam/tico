"""Shared by the Inbox's Decide tests (backend/tests/test_inbox_cache.py, test_inbox_threads.py): a fake Decide."""

from clients import judge as J

from backend import decide_groups as DG


class FakeDecide:
    """Answers each item as the Gateway would: `hide` for an item whose title or subject is in `hidden`, a low priority
    for one in `low`. `gate`, when set, holds every call until it opens; `fail` raises instead. `calls` has the items of
    each call."""

    model, provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER

    def __init__(self):
        self.calls, self.hidden, self.low, self.fail, self.gate = [], set(), set(), None, None

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        items = [(one, mine) for _, one, mine in parts] if parts else [(state, {q: q for q in questions})]
        self.calls.append([one["item"] for one, _ in items])
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.fail:
            raise self.fail
        answers = {}
        for one, mine in items:
            names = {one["item"].get("title"), one["item"].get("subject")}
            hide = bool(names & self.hidden)
            answers[mine["priority"]] = {"score": 0.0 if hide else 1.0 if names & self.low else 3.0, "confidence": 0.9}
            answers[mine["needs_me"]] = {"noul": 0.1 if hide else 0.9}
            answers[mine["hide"]] = {"noul": 0.95 if hide else 0.05}
        return {
            "model": self.model,
            "provider": self.provider,
            "usage": {"input_tokens": 300},
            "ms": 5,
            "answers": answers,
        }
