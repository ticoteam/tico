//! What a turn spent and how it is billed: the usage meter, the usage part this server takes, and the billing
//! class of a runtime's sign-in.

use regex::Regex;
use serde_json::{json, Map, Value};

/// What a turn spent (runner/usage.py Meter): the sum of each `tokens` event's `usage` increment. A host that learns
/// the model from its harness (Muse Code) puts it on the event; it names the run's model when the config does not.
/// A host that sees each model request (Claude, pi) lists them as `requests`, so the server can price each on its own; a
/// fourth count, when the host sends one, is 1 for the bot's own request and 0 for a subagent's.
#[derive(Default)]
pub(crate) struct Meter {
    input: i64,
    cached: i64,
    /// The part of `input` written to the prompt cache (Claude, Cursor and pi report it); 0 from a host that reports
    /// none (Codex, Gemini, Antigravity, Muse Code).
    cache_write: i64,
    /// The part of `cache_write` written with the 1-hour TTL, when a host reports the split (Claude); None from one
    /// that does not, so the server guesses it from the sign-in.
    cache_write_1h: Option<i64>,
    /// An event wrote to the cache without a split: the segment's split is unknown and is not reported.
    cache_write_unsplit: bool,
    output: i64,
    model: String,
    requests: Option<Vec<Value>>,
}

/// The most requests a usage report lists (backend/models.py RunUsagePart). The server prices any it is not sent at
/// the lower rate and says the estimate may be low.
pub(super) const MAX_REQUESTS: usize = 2000;

pub(crate) fn count(v: &Value) -> i64 {
    v.as_i64()
        .or_else(|| v.as_f64().map(|f| f as i64))
        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
        .unwrap_or(0)
        .max(0)
}

impl Meter {
    pub(crate) fn add(&mut self, event: &Value) {
        let u = &event["usage"];
        if u.is_object() {
            if let Some(m) = event["model"].as_str().filter(|m| !m.is_empty()) {
                self.model = m.into();
            }
            self.input += count(&u["input"]);
            self.cached += count(&u["cached"]);
            self.cache_write += count(&u["cache_write"]);
            if !u["cache_write_1h"].is_null() {
                self.cache_write_1h =
                    Some(self.cache_write_1h.unwrap_or(0) + count(&u["cache_write_1h"]));
            } else if count(&u["cache_write"]) > 0 {
                self.cache_write_unsplit = true;
            }
            self.output += count(&u["output"]);
            if let Some(more) = u["requests"].as_array() {
                let requests = self.requests.get_or_insert_with(Vec::new);
                for r in more
                    .iter()
                    .take(MAX_REQUESTS.saturating_sub(requests.len()))
                {
                    let mut entry = vec![
                        json!(count(&r[0])),
                        json!(count(&r[1])),
                        json!(count(&r[2])),
                    ];
                    if let Some(main) = r.get(3) {
                        entry.push(json!(count(main).min(1)));
                    }
                    requests.push(Value::Array(entry));
                }
            }
        }
    }

    /// Whether the segment used any tokens: one that used none is left out of the completion's usage.
    pub(crate) fn used(&self) -> bool {
        self.input != 0 || self.output != 0
    }

    pub(crate) fn report(
        &self,
        model: &str,
        runtime: &str,
        billing: &str,
    ) -> Option<Map<String, Value>> {
        let cached = self.cached.min(self.input);
        let cache_write = self.cache_write.min(self.input - cached);
        if !self.used() {
            return None;
        }
        let model =
            if (model.trim().is_empty() || model.trim() == "default") && !self.model.is_empty() {
                &self.model
            } else {
                model
            };
        let mut m = Map::new();
        m.insert(
            "input_tokens".into(),
            json!(self.input - cached - cache_write),
        );
        m.insert("cached_tokens".into(), json!(cached));
        m.insert("cache_write_tokens".into(), json!(cache_write));
        if let Some(hour) = self.cache_write_1h.filter(|_| !self.cache_write_unsplit) {
            m.insert("cache_write_1h_tokens".into(), json!(hour.min(cache_write)));
        }
        m.insert("output_tokens".into(), json!(self.output));
        m.insert(
            "model".into(),
            json!(model.chars().take(120).collect::<String>()),
        );
        m.insert(
            "runtime".into(),
            json!(runtime.chars().take(60).collect::<String>()),
        );
        m.insert("billing".into(), json!(billing));
        if let Some(requests) = &self.requests {
            m.insert("requests".into(), json!(requests));
        }
        Some(m)
    }
}

/// A segment's usage as this server takes it (`feature`: what the server said it takes, follow::feature): without
/// `usage_requests` no per-request list, without `usage_request_main` no request's fourth count, without
/// `usage_cache_writes` no `cache_write_tokens`, counted in `input_tokens` as before, and without
/// `usage_cache_write_1h` no `cache_write_1h_tokens`, whose split the server then guesses (an older server refuses each).
pub(super) fn served(
    meter: &Meter,
    model: &str,
    runtime: &str,
    billing: &str,
    feature: impl Fn(&str) -> bool,
) -> Option<Map<String, Value>> {
    let mut part = meter.report(model, runtime, billing)?;
    if !feature("usage_cache_writes") || !feature("usage_cache_write_1h") {
        part.remove("cache_write_1h_tokens");
    }
    if !feature("usage_cache_writes") {
        let writes = part
            .remove("cache_write_tokens")
            .and_then(|v| v.as_i64())
            .unwrap_or(0);
        let input = part["input_tokens"].as_i64().unwrap_or(0);
        part.insert("input_tokens".into(), json!(input + writes));
    }
    if !feature("usage_requests") {
        part.remove("requests");
    } else if !feature("usage_request_main") {
        if let Some(Value::Array(requests)) = part.get_mut("requests") {
            for r in requests.iter_mut() {
                if let Value::Array(counts) = r {
                    counts.truncate(3);
                }
            }
        }
    }
    Some(part)
}

/// `subscription` when the runtime is signed in with a plan (ChatGPT, Claude, Cursor, Meta), else `api` (usage.billing_for).
pub fn billing_for(runtime: &str, detail: &str) -> &'static str {
    let lower = detail.to_lowercase();
    let key = Regex::new(r"(?i)api[ _-]?key").unwrap();
    if !lower.starts_with("signed in") || key.is_match(detail) {
        return "api";
    }
    // A subscription login's status names it (`subscription_marker`); any other sign-in is billed per call.
    let marker = crate::harness_tools::caps(runtime).subscription_marker;
    if !marker.is_empty() && lower.contains(&marker) {
        "subscription"
    } else {
        "api"
    }
}
