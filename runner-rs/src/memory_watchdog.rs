//! Deterministic software self-healing for Linux runners under sustained memory pressure (ticoteam/tico#121).
//!
//! On Docker runners without systemd per-turn memory slices, backgrounded/escaped bot child processes
//! (`chrome-headless`, `next-server`, `ng build`, `WPEWebProcess`, etc.) can outlive their turns as `BOT_UID`,
//! leaving the container pinned at ~99.9% RAM with 0 running turns while `memory_hold` blocks all new work forever.
//!
//! This watchdog polls Linux memory + PSI every 15 s and escalates deterministically (no LLM needed):
//! 1. **60 s sustained pressure** (`mem_pct >= 85%` or `psi_some10 >= 10%`): drop all idle kept harnesses
//!    (`keeper` / `pi`). When the runner is idle (0 active/starting turns), sweep orphaned `BOT_UID` processes
//!    atomically via `turn_users::stop_bot_processes()` and wake claims.
//! 2. **5 min sustained critical pressure while idle** (`mem_pct >= 95%`, even after orphan reaping):
//!    exit with code 75 so Docker (`restart: unless-stopped`) / systemd (`Restart=always`) boots a clean slate,
//!    guarded by a file-backed circuit breaker (at most 3 self-resets per hour in `<state_dir>/memory-resets.json`).

use std::path::Path;
use std::time::{Duration, Instant};
#[cfg(target_os = "linux")]
use std::time::{SystemTime, UNIX_EPOCH};

/// Poll cadence for the Linux memory self-healing watchdog.
#[cfg(target_os = "linux")]
pub const POLL_EVERY: Duration = Duration::from_secs(15);
/// Memory or PSI pressure thresholds matching `execute/start.rs`.
pub const PRESSURE_MEM_PCT: f64 = 85.0;
pub const CLEAR_MEM_PCT: f64 = 80.0;
pub const PRESSURE_PSI: f64 = 10.0;
pub const CLEAR_PSI: f64 = 5.0;
/// Critical memory threshold that triggers last-resort self-reset if idle reaping fails to recover.
pub const CRITICAL_MEM_PCT: f64 = 95.0;
/// How long continuous pressure must persist before dropping warm harnesses & reaping idle `BOT_UID` orphans.
pub const REAP_AFTER: Duration = Duration::from_secs(60);
/// Minimum interval between repeated orphan sweeps so we don't spin if non-bot memory is high.
pub const REAP_COOLDOWN: Duration = Duration::from_secs(120);
/// How long continuous critical pressure (`>= 95%`) with 0 active turns must persist before self-reset.
pub const SELF_RESET_AFTER: Duration = Duration::from_secs(300);
/// Circuit breaker: at most this many self-resets within `RESET_WINDOW_S`.
pub const MAX_RESETS_PER_WINDOW: usize = 3;
pub const RESET_WINDOW_S: u64 = 3600;
const RESETS_FILE: &str = "memory-resets.json";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    None,
    /// Pressure lasted `REAP_AFTER` while turns are running: drop idle kept harnesses only.
    DropIdleHarnesses,
    /// Pressure lasted `REAP_AFTER` while completely idle: drop idle harnesses + reap `BOT_UID` orphans.
    ReapOrphans,
    /// Critical pressure (`>= 95%`) lasted `SELF_RESET_AFTER` while idle even after reaping: exit for clean restart.
    SelfReset,
}

/// Pure deterministic state machine for memory pressure escalation (unit-tested independently of `/proc`).
#[derive(Debug, Default)]
pub struct Watchdog {
    pressure_since: Option<Instant>,
    critical_since: Option<Instant>,
    last_reap: Option<Instant>,
    reaped_in_episode: bool,
}

impl Watchdog {
    pub fn step(
        &mut self,
        now: Instant,
        mem_pct: Option<f64>,
        psi_some10: Option<f64>,
        idle: bool,
    ) -> Action {
        let under_pressure = mem_pct.is_some_and(|m| m >= PRESSURE_MEM_PCT)
            || psi_some10.is_some_and(|p| p >= PRESSURE_PSI);
        let calm =
            mem_pct.is_none_or(|m| m < CLEAR_MEM_PCT) && psi_some10.is_none_or(|p| p < CLEAR_PSI);
        if calm {
            self.pressure_since = None;
            self.critical_since = None;
            self.reaped_in_episode = false;
            return Action::None;
        }
        if under_pressure && self.pressure_since.is_none() {
            self.pressure_since = Some(now);
        }
        let critical_idle = idle && mem_pct.is_some_and(|m| m >= CRITICAL_MEM_PCT);
        if critical_idle {
            if self.critical_since.is_none() {
                self.critical_since = Some(now);
            }
        } else {
            self.critical_since = None;
        }

        let Some(since) = self.pressure_since else {
            return Action::None;
        };
        if now.saturating_duration_since(since) < REAP_AFTER {
            return Action::None;
        }

        // Last-resort self-reset: idle + >= 95% RAM for 5+ minutes even after an orphan sweep already ran.
        if self.reaped_in_episode
            && self
                .critical_since
                .is_some_and(|c| now.saturating_duration_since(c) >= SELF_RESET_AFTER)
        {
            return Action::SelfReset;
        }

        let cooldown_ok = self
            .last_reap
            .is_none_or(|at| now.saturating_duration_since(at) >= REAP_COOLDOWN);
        if !cooldown_ok {
            return Action::None;
        }
        self.last_reap = Some(now);
        if idle {
            self.reaped_in_episode = true;
            Action::ReapOrphans
        } else {
            Action::DropIdleHarnesses
        }
    }
}

/// Record a self-reset timestamp in `<state_dir>/memory-resets.json` if under the hourly circuit breaker.
/// Returns `true` if a self-reset is permitted, `false` if the circuit breaker is open.
pub fn allow_self_reset(state_dir: &Path, now_unix: u64) -> bool {
    let path = state_dir.join(RESETS_FILE);
    let cutoff = now_unix.saturating_sub(RESET_WINDOW_S);
    let mut stamps: Vec<u64> = std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Vec<u64>>(&s).ok())
        .unwrap_or_default()
        .into_iter()
        .filter(|&t| t >= cutoff && t <= now_unix.saturating_add(60))
        .collect();
    if stamps.len() >= MAX_RESETS_PER_WINDOW {
        return false;
    }
    stamps.push(now_unix);
    if let Ok(text) = serde_json::to_string(&stamps) {
        let tmp = state_dir.join(format!("{RESETS_FILE}.tmp"));
        if std::fs::write(&tmp, text).is_ok() {
            let _ = std::fs::rename(&tmp, &path);
        }
    }
    true
}

#[cfg(target_os = "linux")]
pub async fn run_loop(runner: std::sync::Arc<crate::runner::Runner>) {
    let mut dog = Watchdog::default();
    let mut circuit_logged = false;
    let mut interval = tokio::time::interval(POLL_EVERY);
    interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    // Skip the immediate first tick so startup finishes settling.
    interval.tick().await;
    while !runner.stopping() {
        interval.tick().await;
        if runner.stopping() {
            break;
        }
        #[cfg(not(test))]
        let reading = crate::perf::start_memory().await;
        #[cfg(test)]
        let reading = crate::perf::MemoryReading::default();
        let idle = runner.active.lock().unwrap().is_empty()
            && runner.places.lock().unwrap().is_empty()
            && runner.starting.lock().unwrap().is_empty();
        let mem = reading.room_pct.or(reading.mem_pct);
        match dog.step(Instant::now(), mem, reading.psi_some10, idle) {
            Action::None => {
                if mem.is_none_or(|m| m < CLEAR_MEM_PCT) {
                    circuit_logged = false;
                }
            }
            Action::DropIdleHarnesses => {
                let dropped = drop_all_idle_harnesses(&runner);
                if dropped > 0 {
                    crate::util::log(&format!(
                        "Tico runner: memory watchdog dropped {dropped} idle harness(es) at {:.1}% memory",
                        mem.unwrap_or(0.0)
                    ));
                }
            }
            Action::ReapOrphans => {
                let dropped = drop_all_idle_harnesses(&runner);
                let reaped = tokio::task::spawn_blocking(crate::turn_users::stop_bot_processes)
                    .await
                    .ok()
                    .and_then(Result::ok)
                    .unwrap_or(0);
                if dropped > 0 || reaped > 0 {
                    crate::util::log(&format!(
                        "Tico runner: memory watchdog recovered idle box at {:.1}% memory (dropped {dropped} idle harness(es), reaped {reaped} orphan bot process(es))",
                        mem.unwrap_or(0.0)
                    ));
                    *runner.memory_hold.lock().unwrap() = false;
                    *runner.psi_hold.lock().unwrap() = false;
                    runner.events.ask(&["claim", "sync"]);
                }
            }
            Action::SelfReset => {
                let now_unix = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_secs();
                if allow_self_reset(&runner.state.directory, now_unix) {
                    crate::util::log(&format!(
                        "Tico runner: memory watchdog exiting for clean restart after 5m at {:.1}% memory with 0 running turns",
                        mem.unwrap_or(0.0)
                    ));
                    let _ = drop_all_idle_harnesses(&runner);
                    let _ =
                        tokio::task::spawn_blocking(crate::turn_users::stop_bot_processes).await;
                    runner.stop.store(true, std::sync::atomic::Ordering::SeqCst);
                    std::process::exit(75);
                } else if !circuit_logged {
                    circuit_logged = true;
                    crate::util::log(&format!(
                        "Tico runner: memory watchdog hit self-reset limit ({MAX_RESETS_PER_WINDOW}/hr) at {:.1}% memory; holding without restart loop",
                        mem.unwrap_or(0.0)
                    ));
                }
            }
        }
    }
}

#[cfg(target_os = "linux")]
fn drop_all_idle_harnesses(runner: &crate::runner::Runner) -> usize {
    let mut n = 0usize;
    while runner.keeper.end_oldest() {
        n += 1;
    }
    while runner.pi.end_oldest() {
        n += 1;
    }
    n
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn watchdog_escalates_from_idle_reap_to_self_reset_and_resets_when_calm() {
        let mut dog = Watchdog::default();
        let t0 = Instant::now();

        // Calm reading does nothing.
        assert_eq!(dog.step(t0, Some(50.0), Some(1.0), true), Action::None);

        // First pressure reading starts the 60s timer, does not act immediately.
        let t1 = t0 + Duration::from_secs(15);
        assert_eq!(dog.step(t1, Some(99.9), Some(0.0), true), Action::None);
        assert_eq!(
            dog.step(t1 + Duration::from_secs(45), Some(99.9), Some(0.0), true),
            Action::None
        );

        // At 60s while idle: reaps orphaned bot processes.
        let t_reap = t1 + REAP_AFTER;
        assert_eq!(
            dog.step(t_reap, Some(99.9), Some(0.0), true),
            Action::ReapOrphans
        );

        // Inside cooldown, does not spam reap.
        assert_eq!(
            dog.step(
                t_reap + Duration::from_secs(30),
                Some(99.9),
                Some(0.0),
                true
            ),
            Action::None
        );

        // After 5 minutes of continuous >= 95% critical pressure while still idle: triggers SelfReset.
        let t_reset = t1 + SELF_RESET_AFTER;
        assert_eq!(
            dog.step(t_reset, Some(99.9), Some(0.0), true),
            Action::SelfReset
        );

        // Returning below 80% / 5% PSI clears all timers.
        assert_eq!(
            dog.step(
                t_reset + Duration::from_secs(15),
                Some(40.0),
                Some(0.5),
                true
            ),
            Action::None
        );
        assert_eq!(
            dog.step(
                t_reset + Duration::from_secs(30),
                Some(99.9),
                Some(0.0),
                true
            ),
            Action::None
        );
    }

    #[test]
    fn watchdog_only_drops_idle_harnesses_while_turns_are_running() {
        let mut dog = Watchdog::default();
        let t0 = Instant::now();
        assert_eq!(dog.step(t0, Some(96.0), None, false), Action::None);
        assert_eq!(
            dog.step(t0 + REAP_AFTER, Some(96.0), None, false),
            Action::DropIdleHarnesses
        );
        // Never self-resets while active turns are running.
        assert_eq!(
            dog.step(
                t0 + SELF_RESET_AFTER + REAP_COOLDOWN,
                Some(99.0),
                None,
                false
            ),
            Action::DropIdleHarnesses
        );
    }

    #[test]
    fn self_reset_circuit_breaker_caps_resets_per_hour() {
        let dir = std::env::temp_dir().join(format!(
            "tico-mem-watchdog-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let base = 1_800_000_000u64;
        assert!(allow_self_reset(&dir, base));
        assert!(allow_self_reset(&dir, base + 60));
        assert!(allow_self_reset(&dir, base + 120));
        // 4th reset within the hour is blocked.
        assert!(!allow_self_reset(&dir, base + 180));
        // Once the hour passes, resets are permitted again.
        assert!(allow_self_reset(&dir, base + RESET_WINDOW_S + 1));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
