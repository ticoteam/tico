//! Recorded runs of the real runner for `everystate conform` (docs/dev/formal-verification.md, scripts/check_formal.py).
//!
//! A `fv_trace_*` test drives the real code through one schedule of a model under formal/ and records, after each
//! step, the model action it took and the model variables it can see. With FV_TRACE_DIR set, `finish` writes the run
//! to `<FV_TRACE_DIR>/<Model>-<run>.jsonl`, one observation per line, the first being the initial state; without it
//! the test still asserts what the run gave, so `cargo test` alone keeps the schedule honest.

use serde_json::{json, Value};

pub(crate) struct Trace {
    model: &'static str,
    run: &'static str,
    lines: Vec<Value>,
}

impl Trace {
    /// A run of `model` named `run`, starting in `init` (some or all of the model's variables).
    pub(crate) fn new(model: &'static str, run: &'static str, init: Value) -> Trace {
        Trace {
            model,
            run,
            lines: vec![json!({ "state": init })],
        }
    }

    /// The real code took `action` (with `params`, when the action has any) and now shows `state`.
    pub(crate) fn step(&mut self, action: &str, params: &[&str], state: Value) {
        let mut line = json!({ "action": action, "state": state });
        if !params.is_empty() {
            line["params"] = json!(params);
        }
        self.lines.push(line);
    }

    /// The actions recorded so far, in order.
    pub(crate) fn actions(&self) -> Vec<String> {
        self.lines
            .iter()
            .skip(1)
            .map(|l| l["action"].as_str().unwrap_or_default().to_string())
            .collect()
    }

    /// The last state recorded.
    pub(crate) fn last(&self) -> &Value {
        &self.lines.last().expect("a trace has its initial state")["state"]
    }

    /// Write the run where FV_TRACE_DIR says, if it says.
    pub(crate) fn finish(self) {
        let Ok(dir) = std::env::var("FV_TRACE_DIR") else {
            return;
        };
        let text: String = self.lines.iter().map(|l| format!("{l}\n")).collect();
        let path = std::path::Path::new(&dir).join(format!("{}-{}.jsonl", self.model, self.run));
        std::fs::write(&path, text).unwrap_or_else(|e| panic!("{}: {e}", path.display()));
    }
}
