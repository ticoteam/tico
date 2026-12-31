//! The small server relays the run loop follows each tick (service.py `poll_logins`, the subscription refresh
//! poll, `poll_credential_imports`, `step_harnesses`): browser sign-ins, weekly-allowance reads, full Claude logins,
//! credential imports, and harness installs and owner actions. Each runs on its own task so the claim loop never waits,
//! never two of the same at once, asked when the event stream says so and on its own backup timer.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;

use serde_json::Value;

use crate::client::ApiError;
use crate::events::{is_hub_down, BACKUP_POLL_S};
use crate::runner::{describe, Runner};
use crate::sandbox::Activity;
use crate::util::{log, text_of};

type Slot<T> = Arc<tokio::sync::Mutex<T>>;

#[cfg(test)]
thread_local! {
    /// One test's run loop starts no relay: they are the process's, shared by every test, and install real harnesses.
    pub static PAUSED: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

#[derive(Default)]
struct HarnessRelay {
    relay: Option<crate::harness_tools::Relay>,
    config: Value,
    default_at: Option<Instant>,
    /// Whether the last config read was answered: a failed one is tried again on HARNESS_CONFIG_S, not the backstop.
    config_ok: bool,
    /// The run loop's assignments answer the runtimes were last worked out from (Runner::assignments_seen).
    rows: Option<Arc<Vec<Value>>>,
}

/// How often the harness relay reads the company's config (its default and Gateway runtimes) on its own; while the
/// server tells this computer of every change to them (events.rs relays_pushed), every BACKUP_POLL_S and on its word.
const HARNESS_CONFIG_S: f64 = 60.0;

struct Relays {
    logins: Slot<crate::login::Logins>,
    refresh: Slot<crate::subscription_refresh::Refreshes>,
    claude: Slot<crate::claude_login::Logins>,
    imports: Slot<()>,
    harness: Slot<HarnessRelay>,
    polled: Mutex<HashMap<&'static str, Instant>>,
    errors: Mutex<HashMap<&'static str, String>>,
}

fn relays() -> &'static Relays {
    static R: OnceLock<Relays> = OnceLock::new();
    R.get_or_init(|| Relays {
        logins: Default::default(),
        refresh: Default::default(),
        claude: Default::default(),
        imports: Default::default(),
        harness: Default::default(),
        polled: Mutex::new(HashMap::new()),
        errors: Mutex::new(HashMap::new()),
    })
}

/// The stream said the company's providers changed (service.py `tick`): the default runtime is read again at once.
static CONFIG_CHANGED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

pub fn config_changed() {
    CONFIG_CHANGED.store(true, std::sync::atomic::Ordering::SeqCst);
    crate::fallback::config_stale();
}

/// service.py `wants`: the stream asked for `channel`, it never ran, or its interval passed (`every` while the
/// stream is down past its grace window, BACKUP_POLL_S while it is up or in grace). Suppressed while hub-down
/// backoff is active so idle relays do not pile onto Caddy's 30 s hold during a server restart.
fn wants(runner: &Runner, channel: &'static str, every: f64) -> bool {
    if runner.events.hub_backing_off() {
        return false;
    }
    let now = Instant::now();
    let mut polled = relays().polled.lock().unwrap();
    let due = runner.events.take(channel)
        || polled.get(channel).is_none_or(|at| {
            now.duration_since(*at).as_secs_f64()
                >= if runner.events.polling_live() {
                    BACKUP_POLL_S
                } else {
                    every
                }
        });
    if due {
        polled.insert(channel, now);
    }
    due
}

/// A relay failure is logged once per distinct error, never a runner outage; hub-down errors share backoff state.
fn note(runner: &Runner, what: &'static str, result: Result<(), ApiError>, says: &str) {
    let mut errors = relays().errors.lock().unwrap();
    match result {
        Ok(()) => {
            runner.events.note_hub_up();
            errors.remove(what);
        }
        Err(e) => {
            if is_hub_down(&e) {
                runner.events.note_hub_down();
            }
            let text = describe(&e);
            if errors.get(what) != Some(&text) {
                log(&format!("Tico runner: {says} failed ({text}); will retry"));
                errors.insert(what, text);
            }
        }
    }
}

/// What the relays keep the computer awake for: a person's sign-in or a plan's read under way is work; a relay that is
/// merely asking the server now, or installing, is let finish.
pub fn activity() -> Activity {
    let r = relays();
    let (logins, refresh) = (r.logins.try_lock(), r.refresh.try_lock());
    if logins.as_ref().is_ok_and(|l| l.busy()) || refresh.as_ref().is_ok_and(|r| r.busy()) {
        return Activity::Busy;
    }
    let free = logins.is_ok()
        && refresh.is_ok()
        && r.claude.try_lock().is_ok()
        && r.imports.try_lock().is_ok()
        && r.harness.try_lock().is_ok()
        && !crate::pool_prompt::busy();
    if free {
        Activity::Idle
    } else {
        Activity::Settling
    }
}

/// One tick's relays. Called from `Runner::tick` after the heartbeat; returns at once.
pub fn poll(runner: &Arc<Runner>) {
    #[cfg(test)]
    if PAUSED.with(|paused| paused.get()) {
        return;
    }
    if runner.stopping() {
        if let Ok(l) = relays().logins.try_lock() {
            l.stop();
        }
        if let Ok(r) = relays().refresh.try_lock() {
            r.stop();
        }
        return;
    }
    let r = relays();
    let backing_off = runner.events.hub_backing_off();
    if let Ok(mut logins) = r.logins.clone().try_lock_owned() {
        let me = runner.clone();
        tokio::spawn(async move {
            // One under way is followed on its own timer (its terminal moves); otherwise asked when the server says.
            let result = if logins.busy() {
                logins.poll(&me, false).await
            } else if wants(&me, "logins", crate::login::POLL_S) {
                logins.poll(&me, true).await
            } else {
                Ok(())
            };
            note(&me, "logins", result, "sign-in poll");
        });
    }
    if backing_off {
        return;
    }
    if let Ok(mut refresh) = r.refresh.clone().try_lock_owned() {
        let me = runner.clone();
        tokio::spawn(async move {
            // Optional on older servers: a failure is dropped, as service.py does.
            let ask = if refresh.busy() {
                None
            } else {
                Some(wants(
                    &me,
                    "refresh",
                    crate::subscription_refresh::POLL_SECONDS,
                ))
            };
            if ask != Some(false) {
                if let Err(e) = refresh.poll(&me, ask).await {
                    if is_hub_down(&e) {
                        me.events.note_hub_down();
                    }
                }
            }
        });
    }
    if let Ok(mut logins) = r.claude.clone().try_lock_owned() {
        let me = runner.clone();
        tokio::spawn(async move {
            // Full Claude logins: new tokens for turns here, leased refreshes and usage reads (claude_login.rs).
            // A Codex app-server asked for its ChatGPT plan's new access token (codex_plans.rs): asked now.
            let ask = crate::codex_plans::take_asked()
                | wants(&me, "claude_logins", crate::claude_login::POLL_S);
            note(
                &me,
                "claude_logins",
                logins.poll(&me, ask).await,
                "Claude plan poll",
            );
        });
    }
    if let Ok(held) = r.imports.clone().try_lock_owned() {
        if wants(runner, "imports", crate::credential_imports::POLL_S) {
            let me = runner.clone();
            tokio::spawn(async move {
                let _held = held;
                note(
                    &me,
                    "imports",
                    crate::credential_imports::poll(&me).await,
                    "credential import poll",
                );
            });
        }
    }
    if let Ok(mut harness) = r.harness.clone().try_lock_owned() {
        let me = runner.clone();
        tokio::spawn(async move {
            let tools = crate::harness_tools::init(&me.config);
            let result = async {
                // Install what this computer's bots run on and the optional defaults, including the Gateway
                // before subscription sign-in. A computer with no bots yet also takes the company default.
                let changed = CONFIG_CHANGED.swap(false, std::sync::atomic::Ordering::SeqCst);
                // The bots' runtimes: while the event stream is up (or in down grace), from the run loop's own
                // assignments answer, which it reads again whenever the server says they changed (and on its backup
                // timer), so this relay asks for nothing the loop already has; with the stream down past grace, read
                // here every minute as before.
                // Loaded first: the loop publishes the list before it says so, so `seen` is then the server's answer.
                // A branch follows its original's runtimes, and the hub tells only the original's computer when they
                // change: a computer that runs a branch keeps reading here every minute.
                let loaded = me.events.polling_live() && me.assignments_read();
                let seen = me.assignments_seen();
                let shared = loaded && !has_branch(&seen);
                // The config on the server's word and every BACKUP_POLL_S while it pushes (and the last read was
                // answered, and no branch keeps the assignments read here on the minute); else every minute.
                let every = if me.events.relays_pushed() && shared && harness.config_ok {
                    BACKUP_POLL_S
                } else {
                    HARNESS_CONFIG_S
                };
                let due = changed
                    || harness
                        .default_at
                        .is_none_or(|t| t.elapsed().as_secs_f64() >= every);
                if (due || (shared && moved(harness.rows.as_ref(), &seen)))
                    && !me.events.hub_backing_off()
                {
                    if due {
                        harness.default_at = Some(Instant::now());
                        let answer = me.client.get("config").await;
                        harness.config_ok = answer.is_ok();
                        match answer {
                            Ok(c) => {
                                me.events.note_hub_up();
                                crate::fallback::remember(&c);
                                harness.config = c;
                            }
                            Err(ref e) if is_hub_down(e) => me.events.note_hub_down(),
                            Err(_) => {}
                        }
                    }
                    let rows = if shared {
                        Some(seen)
                    } else if me.events.hub_backing_off() {
                        None
                    } else {
                        match me.client.get("runners/assignments").await {
                            Ok(rows) => {
                                me.events.note_hub_up();
                                Some(Arc::new(rows.as_array().cloned().unwrap_or_default()))
                            }
                            Err(ref e) if is_hub_down(e) => {
                                me.events.note_hub_down();
                                None
                            }
                            Err(_) => None,
                        }
                    };
                    if let Some(rows) = rows {
                        let runtimes = harness_runtimes(&rows);
                        let default = harness_defaults(
                            &runtimes,
                            &harness.config,
                            crate::gateway_relay::runs_gateway(),
                        );
                        let runtimes: Vec<String> = runtimes.into_iter().collect();
                        // The lock may be held over a slow version check: waited for off the async workers.
                        let wanted = tools.clone();
                        if let Ok(policy) = tokio::task::spawn_blocking(move || {
                            let mut tools = wanted.lock().unwrap();
                            tools.want(&runtimes, &default);
                            tools.key_policy()
                        })
                        .await
                        {
                            me.sign_in.set_key_policy(policy);
                        }
                        harness.rows = shared.then_some(rows);
                    }
                }
                // Read at the moment of a switch, not here: a turn can start while `tick` waits on the server.
                let turns = me.clone();
                let busy =
                    move || crate::harness_tools::busy(&turns.active.lock().unwrap().clone());
                let ask = wants(&me, "harness", crate::harness_tools::POLL_S);
                harness
                    .relay
                    .get_or_insert_with(crate::harness_tools::Relay::new)
                    .tick(&tools, &me.client, &me.sign_in, busy, ask)
                    .await
            }
            .await;
            note(&me, "harness", result, "harness step");
        });
    }
}

/// Whether any of these bots is a branch of another bot (backend/shared_bots.py `shared_from`).
fn has_branch(rows: &[Value]) -> bool {
    rows.iter()
        .any(|row| !text_of(&row["config"]["shared_from"]).is_empty())
}

/// Whether the run loop's assignments answer is another than the one the harness runtimes were worked out from: it
/// replaces the list whole on each full pass, so a new pass is a new pointer.
fn moved(last: Option<&Arc<Vec<Value>>>, seen: &Arc<Vec<Value>>) -> bool {
    last.is_none_or(|rows| !Arc::ptr_eq(rows, seen))
}

/// Optional computer defaults: the first bot's runtime and the Gateway runtime the company chose.
/// Only computers that run Gateway turns (gateway_relay.rs runs_gateway) want its harness. Passing these as defaults
/// keeps the owner's off choice effective, while a bot's explicit primary/task model/fallback still makes its harness
/// required.
pub fn harness_defaults(runtimes: &HashSet<String>, config: &Value, gateway: bool) -> Vec<String> {
    let mut defaults = vec![];
    if runtimes.is_empty() {
        defaults.push(text_of(&config["default_runtime"]));
    }
    if gateway {
        defaults.push(text_of(&config["gateway_runtime"]));
    }
    defaults.retain(|r| !r.is_empty());
    defaults.sort();
    defaults.dedup();
    defaults
}

/// The runtimes this computer's bots run on: each assigned bot's own, its task model's and its fallback's.
pub fn harness_runtimes(rows: &[Value]) -> HashSet<String> {
    let mut found = HashSet::new();
    for row in rows {
        found.insert(text_of(&row["config"]["runtime"]));
        let task_model = &row["config"]["task_model"];
        if !text_of(&task_model["model"]).trim().is_empty() {
            found.insert(text_of(&task_model["runtime"]));
        }
        if let Some(hop) = crate::fallback::configured(&row["config"]) {
            found.insert(hop.runtime);
        }
    }
    found.remove("");
    found
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn the_harness_relay_reworks_runtimes_only_when_the_loop_read_assignments_again() {
        let first = Arc::new(vec![json!({"bot": "a", "config": {"runtime": "claude"}})]);
        assert!(moved(None, &first), "nothing worked out yet");
        let kept = Some(first.clone());
        assert!(!moved(kept.as_ref(), &first.clone()), "the same answer");
        // A full pass replaces the list whole, even with the same rows: worked out again.
        let again = Arc::new((*first).clone());
        assert!(moved(kept.as_ref(), &again));
    }

    #[test]
    fn a_computer_that_runs_a_branch_reads_its_assignments_itself() {
        let own = vec![json!({"bot": "a", "config": {"runtime": "claude"}})];
        assert!(!has_branch(&own));
        let branch = json!({"bot": "b", "config": {"runtime": "claude", "shared_from": "a"}});
        assert!(has_branch(&[own[0].clone(), branch]));
    }
}
