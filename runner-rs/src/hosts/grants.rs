//! The variable names of the credentials each bot was granted, as the runner's last full sync read them: a harness
//! whose sign-in is a key of the bot's own (`sign_in_status.check = "bot-key"`, pi's OPENROUTER_API_KEY) is ready for a
//! bot only when that bot holds the grant.

use std::sync::{Mutex, OnceLock};

use serde_json::{Map, Value};

fn credential_names() -> &'static Mutex<Map<String, Value>> {
    static N: OnceLock<Mutex<Map<String, Value>>> = OnceLock::new();
    N.get_or_init(|| Mutex::new(Map::new()))
}

/// The variable names of each bot's granted credentials (`GET runner-credential-grants` `bots`), read on each
/// full sync.
pub fn set_credential_names(bots: &Value) {
    *credential_names().lock().unwrap() = bots.as_object().cloned().unwrap_or_default();
}

/// The credential names each bot was granted, as the last `set_credential_names` read them: one snapshot per check.
pub fn grant_names() -> Map<String, Value> {
    credential_names().lock().unwrap().clone()
}

/// Whether `bot` was granted a credential named `key` (pi's OPENROUTER_API_KEY).
pub fn has_grant(bot: &str, key: &str) -> bool {
    has_grant_in(&credential_names().lock().unwrap(), bot, key)
}

/// `has_grant` over a snapshot from `grant_names`.
pub fn has_grant_in(names: &Map<String, Value>, bot: &str, key: &str) -> bool {
    names
        .get(bot)
        .and_then(|n| n.as_array())
        .is_some_and(|n| n.iter().any(|k| k == key))
}
