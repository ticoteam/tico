//! What pi's JSON lines mean (hosts/pi.rs, its `Wire`), and the thread and turn state they fill in. The host that ran
//! one harness process per turn on a `Wire` went with Cursor's agent, which now runs on the generic ACP host
//! (hosts/acp_host.rs); pi keeps its own process pool.

use serde_json::Value;

use super::Settings;
use crate::env::Env;

#[derive(Clone)]
pub struct Thread {
    pub bot: String,
    pub settings: Settings,
    /// The harness has this session (Pi's `session` event; a resumed thread).
    pub started: bool,
}

/// What one turn's lines have said so far.
#[derive(Default)]
pub struct Turn {
    pub reply: String,
    pub error: String,
    /// The harness said the turn is over (Pi `agent_end`).
    pub ended: bool,
    /// The harness confirmed its session (the thread is `started` from now on).
    pub session: bool,
    /// The harness compacted the session during this turn (Pi's `compaction_end` with a result).
    pub compacted: bool,
    /// The session's size after the turn's newest model request, when the wire says (Host::context_tokens).
    pub context: Option<i64>,
    /// Events to emit, as (kind, fields).
    pub out: Vec<(&'static str, Value)>,
    /// What the wire keeps between lines of one turn.
    pub extra: Value,
}

impl Turn {
    pub fn emit(&mut self, kind: &'static str, fields: Value) {
        self.out.push((kind, fields));
    }
}

pub trait Wire: Send + Sync + 'static {
    /// The host's name in its messages ("pi host is not running").
    #[allow(dead_code)] // pi.rs names itself; nothing reads it since the per-turn host went
    const NAME: &'static str;
    /// The program, in "could not start {program}" and "{program} exited {rc}".
    #[allow(dead_code)] // as NAME
    const PROGRAM: &'static str;
    fn argv(cmd: &[String], thread_id: &str, t: &Thread, effort: Option<&str>) -> Vec<String>;
    fn env(settings: &Settings) -> Env;
    fn on_event(msg: &Value, turn: &mut Turn);
    #[allow(dead_code)] // as NAME: pi's pool decides a turn's end itself
    fn succeeded(rc: i32, turn: &Turn) -> bool;
}

/// Python's `int(value or 0)` for a usage count; anything else is 0.
pub fn int_of(v: &Value) -> i64 {
    match v {
        Value::Number(n) => n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f as i64))
            .unwrap_or(0),
        Value::String(s) => s.trim().parse().unwrap_or(0),
        Value::Bool(b) => *b as i64,
        _ => 0,
    }
}

/// The bot's environment, or the runner's own outside a turn, with HOME filled in.
pub fn base_env(settings: &Settings) -> Env {
    let mut env = if settings.env.is_empty() {
        crate::env::process_environment()
    } else {
        settings.env.clone()
    };
    if env.get("HOME").is_none_or(|h| h.is_empty()) {
        if let Ok(home) = std::env::var("HOME") {
            env.insert("HOME".into(), home);
        }
    }
    env
}

#[cfg(test)]
pub mod testing {
    //! The events of one turn, for the pi host's tests.
    use std::time::Duration;

    use serde_json::Value;
    use tokio::sync::mpsc;

    /// One turn's events, without their thread and turn ids, up to the closing `status idle`.
    pub async fn turn_events(rx: &mut mpsc::UnboundedReceiver<Value>) -> Vec<Value> {
        let mut got = vec![];
        while let Ok(Some(mut ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await
        {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            ev.as_object_mut()
                .unwrap()
                .retain(|k, _| k != "thread_id" && k != "turn_id");
            got.push(ev);
            if idle {
                break;
            }
        }
        got
    }
}
