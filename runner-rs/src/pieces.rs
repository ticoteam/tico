//! Masks the text a harness sends in pieces. A secret split between two of them is in neither, so what may be the
//! start of one waits for the piece after it: usually nothing, so the text a person reads is not held up. What waits
//! is only in memory, and is written however the turn ends, a cancelled one included (`Drop`). Only a runner that is
//! killed loses it: at most three characters, since a longer start of a secret is written as a mask when it is cut off.
//! Saving it as it comes would add a write to the streaming path for that, and the provider's own record of the text
//! cannot be masked after a restart, which loses the turn's redactor.

use std::sync::Arc;

use serde_json::{json, Value};
use tokio::sync::Notify;

use crate::drive::Drive;
use crate::redact::{Redactor, LOGIN_MIN_LENGTH, MASK};
use crate::state::State;
use crate::util::text_of;

/// Whether two events are alike but for the values under `keys`.
pub fn differ_only_in(a: &Value, b: &Value, keys: &[&str]) -> bool {
    match (a.as_object(), b.as_object()) {
        (Some(a), Some(b)) => {
            a.len() == b.len()
                && a.iter()
                    .all(|(k, v)| keys.contains(&k.as_str()) || b.get(k) == Some(v))
        }
        _ => false,
    }
}

/// One turn's `delta` events on their way to the outbox.
pub struct Pieces<'a> {
    state: &'a State,
    aid: &'a str,
    wake: &'a Notify,
    redactor: Option<&'a Arc<Redactor>>,
    /// The last piece's end, not masked, when it may be the start of a secret.
    held: Option<Value>,
}

impl<'a> Pieces<'a> {
    pub fn new(state: &'a State, d: &Drive<'a>) -> Self {
        Pieces {
            state,
            aid: d.aid,
            wake: d.wake,
            redactor: d.redactor,
            held: None,
        }
    }

    /// The events to write for the `delta` `event`, masked, in the order their text came.
    pub fn next(&mut self, mut event: Value) -> Vec<Value> {
        let Some(r) = self.redactor else {
            return vec![event];
        };
        let mut out = vec![];
        if let Some(held) = &self.held {
            if !differ_only_in(held, &event, &["text"]) {
                // A thought gives way to the reply once it is whole. Another turn begins where one was cut off.
                let cut = !differ_only_in(held, &event, &["text", "delta_kind"]);
                out.extend(self.end(cut));
            }
        }
        let Some(text) = event["text"].as_str().filter(|t| !t.is_empty()) else {
            out.push(r.scrub_json(&event).into_owned());
            return out;
        };
        let text = match self.held.take() {
            Some(held) => text_of(&held["text"]) + text,
            None => text.to_string(),
        };
        let (now, later) = text.split_at(r.settled(text.as_bytes()));
        if !later.is_empty() {
            let mut held = event.clone();
            held["text"] = json!(later);
            self.held = Some(held);
        }
        if !now.is_empty() {
            event["text"] = json!(now);
            out.push(r.scrub_json(&event).into_owned());
        }
        out
    }

    /// The text has ended: what still waits. When it was `cut` off part way, a start of a secret long enough to tell
    /// is masked; a shorter one is most likely an ordinary word's end, and stays.
    pub fn end(&mut self, cut: bool) -> Option<Value> {
        let mut held = self.held.take()?;
        if cut && text_of(&held["text"]).chars().count() >= LOGIN_MIN_LENGTH {
            held["text"] = json!(MASK);
        }
        Some(self.redactor?.scrub_json(&held).into_owned())
    }

    /// Writes what still waits of a text that nothing more will come of.
    pub fn cut_off(&mut self) {
        if let Some(rest) = self.end(true) {
            let _ = self.state.append(self.aid, "delta", &rest);
            self.wake.notify_one();
        }
    }
}

impl Drop for Pieces<'_> {
    fn drop(&mut self) {
        self.cut_off();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_possible_start_of_a_secret_waits_and_the_rest_is_written_at_once() {
        let dir = std::env::temp_dir().join(format!("tico-pieces-{}", uuid::Uuid::new_v4()));
        let (state, wake) = (State::open(&dir).unwrap(), Notify::new());
        let redactor = Arc::new(Redactor::new(&["granted-secret-of-acme".to_string()]));
        let mut pieces = Pieces {
            state: &state,
            aid: "a1",
            wake: &wake,
            redactor: Some(&redactor),
            held: None,
        };
        // Another turn's secrets, which this text could be the start of, hold nothing back.
        crate::redact::register("a-turn-in-pieces", redactor.clone());
        crate::redact::hide_everywhere("Fridays-login-of-another", false);
        crate::redact::hide_everywhere("300417", true);
        crate::redact::release("a-turn-in-pieces");
        for (piece, written) in [
            ("Acme's", "Acme's"),
            (" renewal", " renewal"),
            (" is due", " is due"),
            (" on Friday", " on Friday"),
            (". It is 3004", ". It is 3004"),
            (" ", " "),
            // Its last letter may begin the secret, so that alone waits, and only until the next piece.
            (", paying", ", payin"),
            (" Ana", "g Ana"),
            (" is granted", " is "),
            (" leave.", "granted leave."),
        ] {
            let out = pieces.next(json!({"kind": "delta", "text": piece}));
            let out: Vec<_> = out.iter().map(|event| text_of(&event["text"])).collect();
            assert_eq!(out, [written], "{piece}");
        }
        assert!(pieces.end(false).is_none());
        drop(pieces);
        std::fs::remove_dir_all(dir).ok();
    }
}
