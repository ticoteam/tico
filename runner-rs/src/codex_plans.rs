//! ChatGPT plans a Codex app-server here runs on with the plan's access token alone (a turn on the plan's exit,
//! backend/model_subscriptions.py `_lease_value`): the one computer that refreshes the plan is the exit (a lease,
//! claude_login.rs), so the app-server never holds the refresh token and never refreshes it itself.
//!
//! When a turn or a kept process outlives that access token, Codex gets a 401 and asks the runner for a new one
//! (`account/chatgptAuthTokens/refresh`, answered within ten seconds or the turn fails). The answer is the newest
//! token the server has handed for that plan: the Claude plan poll (claude_login.rs `Logins::poll`) reports each plan
//! held here at its revision (`live`) and stores what the server hands back for it (`rewrite`). A host that asks
//! before one has come asks that poll to run now (`take_asked`) and waits a few seconds for it (`newer`).
//!
//! In memory only; never logs a token.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, MutexGuard, OnceLock};
use std::time::Duration;

use serde_json::Value;
use tokio::sync::Notify;

#[derive(Default)]
struct Plan {
    /// The hosts running on it here (`Hold`).
    holders: usize,
    /// The newest revision of its sign-in known here, and its tokens (`access_token`, `account_id`).
    revision: i64,
    tokens: Value,
    /// Hosts waiting in `newer` now.
    waiting: usize,
}

fn plans() -> MutexGuard<'static, HashMap<String, Plan>> {
    static PLANS: OnceLock<Mutex<HashMap<String, Plan>>> = OnceLock::new();
    PLANS
        .get_or_init(Default::default)
        .lock()
        .unwrap_or_else(|e| e.into_inner())
}

fn changed() -> &'static Notify {
    static CHANGED: OnceLock<Notify> = OnceLock::new();
    CHANGED.get_or_init(Notify::new)
}

static ASKED: AtomicBool = AtomicBool::new(false);

/// A Codex host's claim on its plan: the plan is reported to the server while any is held.
#[derive(Debug)]
pub struct Hold {
    id: String,
}

impl Drop for Hold {
    fn drop(&mut self) {
        let mut plans = plans();
        if let Some(plan) = plans.get_mut(&self.id) {
            plan.holders = plan.holders.saturating_sub(1);
            if plan.holders == 0 {
                plans.remove(&self.id);
            }
        }
    }
}

/// Hold plan `id` for a host started on `tokens` at `revision`.
pub fn hold(id: &str, revision: i64, tokens: &Value) -> Hold {
    let mut plans = plans();
    let plan = plans.entry(id.to_string()).or_default();
    plan.holders += 1;
    if plan.tokens.is_null() || revision > plan.revision {
        plan.revision = revision;
        plan.tokens = tokens.clone();
        // A host already waiting on this plan (`newer`) takes it at once.
        changed().notify_waiters();
    }
    Hold { id: id.to_string() }
}

/// Each plan held here, with the newest revision known for it (the poll's `live`).
pub fn live() -> Vec<(String, i64)> {
    let mut out: Vec<(String, i64)> = plans()
        .iter()
        .map(|(id, plan)| (id.clone(), plan.revision))
        .collect();
    out.sort();
    out
}

/// The server handed plan `id`'s sign-in at `revision` (`{"auth_mode": "chatgptAuthTokens", "tokens": {...}}`). True
/// when it is a plan held here, whether or not it was newer; its access token is masked in every turn's output.
pub fn rewrite(id: &str, revision: i64, value: &str) -> bool {
    let Ok(auth) = serde_json::from_str::<Value>(value) else {
        return false;
    };
    let tokens = &auth["tokens"];
    let Some(access) = tokens["access_token"].as_str().filter(|t| !t.is_empty()) else {
        return false;
    };
    if auth["auth_mode"] != "chatgptAuthTokens" || !tokens["account_id"].is_string() {
        return false;
    }
    let mut plans = plans();
    let Some(plan) = plans.get_mut(id) else {
        return false;
    };
    crate::redact::hide_plan(id, &[access.to_string()]);
    if revision > plan.revision {
        plan.revision = revision;
        plan.tokens = tokens.clone();
    }
    // Every answer wakes the waiting hosts: each checks again whether what is held now is newer than its own.
    changed().notify_waiters();
    true
}

/// Whether a host asked for a newer token since this was last called: the plan poll then runs now.
pub fn take_asked() -> bool {
    ASKED.swap(false, Ordering::SeqCst)
}

/// Plan `id`'s tokens when their access token is not `stale`, the one Codex was refused with; else, after asking the
/// poll to run, the first such tokens to come within `wait`. None when none came.
pub async fn newer(id: &str, stale: &str, wait: Duration) -> Option<Value> {
    let deadline = tokio::time::Instant::now() + wait;
    loop {
        let notified = changed().notified();
        tokio::pin!(notified);
        notified.as_mut().enable();
        if let Some(tokens) = plans()
            .get(id)
            .map(|plan| plan.tokens.clone())
            .filter(|t| t["access_token"].as_str().is_some_and(|a| a != stale))
        {
            return Some(tokens);
        }
        ASKED.store(true, Ordering::SeqCst);
        set_waiting(id, true);
        let woke = tokio::time::timeout_at(deadline, notified).await.is_ok();
        set_waiting(id, false);
        if !woke {
            return None;
        }
    }
}

fn set_waiting(id: &str, on: bool) {
    if let Some(plan) = plans().get_mut(id) {
        plan.waiting = if on {
            plan.waiting + 1
        } else {
            plan.waiting.saturating_sub(1)
        };
    }
}

#[cfg(test)]
fn waiting(id: &str) -> bool {
    plans().get(id).is_some_and(|plan| plan.waiting > 0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn signed_in(access: &str) -> String {
        json!({"auth_mode": "chatgptAuthTokens", "tokens": {"access_token": access, "account_id": "acct-1"}})
            .to_string()
    }

    /// A host that asks before the poll has the plan's new token asks the poll to run, and gets the token as soon as
    /// the poll stores it; one that waits in vain gets nothing.
    /// A host waiting for its plan's next token takes the one another host here was started on, at a newer revision,
    /// at once: the poll then reports that revision, so the server sends nothing that would wake it.
    #[tokio::test]
    async fn a_waiting_host_takes_the_newer_token_another_host_started_on() {
        let id = format!("plan-{}", uuid::Uuid::new_v4().simple());
        let first = hold(
            &id,
            7,
            &json!({"access_token": "old-access", "account_id": "acct-1"}),
        );
        let asking = tokio::spawn({
            let id = id.clone();
            async move { newer(&id, "old-access", Duration::from_secs(30)).await }
        });
        while !waiting(&id) {
            tokio::task::yield_now().await;
        }
        let second = hold(
            &id,
            8,
            &json!({"access_token": "new-access", "account_id": "acct-1"}),
        );
        let got = tokio::time::timeout(Duration::from_secs(5), asking)
            .await
            .expect("woken by the newer hold, not left to its own wait")
            .unwrap();
        assert_eq!(got.unwrap()["access_token"], "new-access");
        drop((first, second));
    }

    #[tokio::test]
    async fn a_host_asking_for_a_new_token_gets_the_one_the_poll_brings() {
        let id = format!("plan-{}", uuid::Uuid::new_v4().simple());
        let held = hold(
            &id,
            7,
            &json!({"access_token": "old-access", "account_id": "acct-1"}),
        );
        assert!(live().contains(&(id.clone(), 7)));
        let asking = tokio::spawn({
            let id = id.clone();
            async move { newer(&id, "old-access", Duration::from_secs(30)).await }
        });
        while !waiting(&id) {
            tokio::task::yield_now().await;
        }
        assert!(
            ASKED.load(Ordering::SeqCst),
            "the plan poll is asked to run now"
        );
        assert!(!rewrite(&id, 8, "{}"), "not a sign-in");
        assert!(rewrite(&id, 6, &signed_in("older-access")));
        assert!(rewrite(&id, 8, &signed_in("new-access")));
        let got = asking.await.unwrap().expect("the token the poll brought");
        assert_eq!(
            got,
            json!({"access_token": "new-access", "account_id": "acct-1"})
        );
        assert!(live().contains(&(id.clone(), 8)));
        // Already known: no wait.
        assert_eq!(
            newer(&id, "old-access", Duration::ZERO).await.unwrap()["access_token"],
            "new-access"
        );
        assert_eq!(
            newer(&id, "new-access", Duration::from_millis(20)).await,
            None
        );
        drop(held);
        assert!(
            !live().iter().any(|(p, _)| p == &id),
            "let go with its last host"
        );
        assert!(
            !rewrite(&id, 9, &signed_in("later-access")),
            "not held here"
        );
    }
}
