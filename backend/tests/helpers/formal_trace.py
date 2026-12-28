"""A recorded run of real backend code in a TLA+ model's own action and variable names, for `everystate conform`
(docs/dev/formal-verification.md, Stopping spec rot). A harness test builds one Trace per run and calls `observe` after
each step of the real code that the model names; `save` writes the run as JSON Lines into the folder
TICO_FORMAL_TRACE_DIR names (scripts/check_formal.py sets it and checks each file against the model), and does
nothing without it, so the test still runs alone as an ordinary test of the code."""

import json
import os
from pathlib import Path

TRACE_DIR = "TICO_FORMAL_TRACE_DIR"


class Trace:
    def __init__(self, spec, run, state):
        """`state()` reads the model's variables from the real system now; the first observation is its initial state."""
        self.spec, self.run, self.state = spec, run, state
        self.lines = [{"state": state()}]

    @property
    def now(self):
        return self.lines[-1]["state"]

    def observe(self, action, *params):
        """One step of the model happened: record it with the state the real code is in after it."""
        return self.record(action, self.state(), *params)

    def record(self, action, state, *params):
        """One step of the model, with the state read when it committed (two racing steps are read in their own
        transactions and recorded afterwards, in the order they committed)."""
        line = {"action": action, "state": state}
        if params:
            line["params"] = list(params)
        self.lines.append(line)
        return line["state"]

    def unchanged(self, what):
        """A call the model has no step for (a refusal, a result only filed) left every model variable as it was."""
        assert self.state() == self.now, f"{what} changed the model's state"

    def actions(self):
        return [line.get("action") for line in self.lines[1:]]

    def save(self):
        folder = os.environ.get(TRACE_DIR)
        if not folder:
            return None
        path = Path(folder) / f"{self.spec}-{self.run}.jsonl"
        path.write_text("".join(json.dumps(line, sort_keys=True) + "\n" for line in self.lines), encoding="utf-8")
        return path
