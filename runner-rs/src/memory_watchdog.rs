//! Deterministic software self-healing and non-systemd per-turn memory limiting for Linux runners (ticoteam/tico#121).
//!
//! One 15 s loop handles both per-turn RSS ceilings (on Docker / non-systemd Linux where `turn_limits` systemd
//! scopes are unavailable) and host-wide memory pressure escalation (no LLM needed):
//! 1. **Per-turn memory ceiling (non-systemd Linux):** Uses `turn_limits::limits_from()` (`max(4 GiB, 60% RAM)` or
//!    `TICO_TURN_MEMORY_MAX`) against container/host RAM. When total RAM is `>= 50%`, one `/proc` + `TICO_TURN_MARK`
//!    scan sums each active turn's private RSS; a turn over its limit for 2 ticks (or 1 tick when total RAM `>= 85%`)
//!    is stopped cleanly as `turn_memory_limit`.
//! 2. **60 s sustained pressure** (`mem_pct >= 85%` or `psi_some10 >= 10%`):
//!    - Drop idle kept harnesses (`keeper` / `pi`).
//!    - While turns are running: reap *stale-marked* `BOT_UID` orphans (processes carrying a `TICO_TURN_MARK` no
//!      longer in `turn_sweep::live_marks()`) without disturbing healthy turns or non-turn services.
//!    - While idle (`0` active turns): atomically sweep all `BOT_UID` processes via `turn_users::stop_bot_processes()`,
//!      clear `memory_hold` / `psi_hold`, and wake claims.
//! 3. **60 s sustained emergency pressure while busy** (`mem_pct >= 92%` or `psi_some10 >= 25%`):
//!    - Force-evict ALL kept sessions (including background-pinned ones via `keeper.end_all_for_memory()`).
//!    - Reap stale-marked orphans, and kill the single highest-RSS active turn (`turn_memory_limit`) so one wedged
//!      turn cannot hold the whole computer hostage.
//! 4. **5 min sustained critical pressure** (`mem_pct >= 95%` even after reaping/eviction, whether idle or still
//!    wedged with active turns): stop remaining turns, sweep `BOT_UID`, and exit with code 75 so Docker / systemd
//!    boots a clean slate, guarded by a 3/hour circuit breaker (`<state_dir>/memory-resets.json`).

use std::collections::HashMap;
use std::path::Path;
use std::time::{Duration, Instant};
#[cfg(target_os = "linux")]
use std::time::{SystemTime, UNIX_EPOCH};

/// Poll cadence for the Linux memory self-healing watchdog.
#[cfg(target_os = "linux")]
pub const POLL_EVERY: Duration = Duration::from_secs(15);
/// Memory or PSI pressure thresholds (shared with `execute/start.rs`).
pub const PRESSURE_MEM_PCT: f64 = 85.0;
pub const CLEAR_MEM_PCT: f64 = 80.0;
pub const PRESSURE_PSI: f64 = 10.0;
pub const CLEAR_PSI: f64 = 5.0;
/// Emergency thresholds where background-pinned kept sessions and the single highest-RSS active turn are evicted.
pub const EMERGENCY_MEM_PCT: f64 = 92.0;
pub const EMERGENCY_PSI: f64 = 25.0;
/// Critical memory threshold that triggers last-resort self-reset if reaping and eviction fail to recover.
pub const CRITICAL_MEM_PCT: f64 = 95.0;
/// Minimum host/container memory percentage before running per-turn RSS scans (zero scan overhead on light boxes).
#[cfg(target_os = "linux")]
const SCAN_ABOVE_MEM_PCT: f64 = 50.0;
/// How long continuous pressure must persist before dropping warm harnesses & reaping orphans.
pub const REAP_AFTER: Duration = Duration::from_secs(60);
/// Minimum interval between repeated orphan sweeps so we don't spin if non-bot memory is high.
pub const REAP_COOLDOWN: Duration = Duration::from_secs(120);
/// How long continuous emergency pressure must persist before evicting background-pinned sessions & largest turn.
pub const EMERGENCY_AFTER: Duration = Duration::from_secs(60);
/// Minimum interval between consecutive active-turn evictions (evict one turn, let memory settle, re-measure).
pub const EMERGENCY_COOLDOWN: Duration = Duration::from_secs(60);
/// How long continuous critical pressure (`>= 95%`) must persist before last-resort self-reset.
pub const SELF_RESET_AFTER: Duration = Duration::from_secs(300);
/// Circuit breaker: at most this many self-resets within `RESET_WINDOW_S`.
pub const MAX_RESETS_PER_WINDOW: usize = 3;
pub const RESET_WINDOW_S: u64 = 3600;
const RESETS_FILE: &str = "memory-resets.json";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    None,
    /// Pressure lasted `REAP_AFTER` while turns are running: drop idle kept harnesses + reap stale-marked orphans.
    DropAndReapStale,
    /// Pressure lasted `REAP_AFTER` while completely idle: drop idle harnesses + atomic `BOT_UID` sweep.
    ReapOrphans,
    /// Emergency pressure (`>= 92%` RAM / `>= 25%` PSI) lasted `EMERGENCY_AFTER` while busy: evict all kept sessions
    /// (including background-pinned) + kill the single highest-RSS active turn.
    EvictMemoryHog,
    /// Critical pressure (`>= 95%`) lasted `SELF_RESET_AFTER` despite prior reaping/eviction: exit 75 for clean restart.
    SelfReset,
}

/// Pure deterministic state machine for memory pressure escalation (unit-tested independently of `/proc`).
#[derive(Debug, Default)]
pub struct Watchdog {
    pressure_since: Option<Instant>,
    emergency_since: Option<Instant>,
    critical_since: Option<Instant>,
    last_reap: Option<Instant>,
    last_evict: Option<Instant>,
    acted_in_episode: bool,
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
        let emergency = mem_pct.is_some_and(|m| m >= EMERGENCY_MEM_PCT)
            || psi_some10.is_some_and(|p| p >= EMERGENCY_PSI);
        let critical = mem_pct.is_some_and(|m| m >= CRITICAL_MEM_PCT);
        let calm =
            mem_pct.is_none_or(|m| m < CLEAR_MEM_PCT) && psi_some10.is_none_or(|p| p < CLEAR_PSI);
        if calm {
            self.pressure_since = None;
            self.emergency_since = None;
            self.critical_since = None;
            self.acted_in_episode = false;
            return Action::None;
        }
        if under_pressure && self.pressure_since.is_none() {
            self.pressure_since = Some(now);
        }
        if emergency {
            if self.emergency_since.is_none() {
                self.emergency_since = Some(now);
            }
        } else {
            self.emergency_since = None;
        }
        if critical {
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

        // Last-resort self-reset: >= 95% RAM for 5+ minutes after prior reaping/eviction, even if a wedged turn
        // kept the computer from becoming idle.
        if self.acted_in_episode
            && self
                .critical_since
                .is_some_and(|c| now.saturating_duration_since(c) >= SELF_RESET_AFTER)
        {
            return Action::SelfReset;
        }

        // Emergency active eviction: >= 92% RAM or >= 25% PSI for 60s while turns are running.
        if !idle
            && self
                .emergency_since
                .is_some_and(|e| now.saturating_duration_since(e) >= EMERGENCY_AFTER)
            && self
                .last_evict
                .is_none_or(|at| now.saturating_duration_since(at) >= EMERGENCY_COOLDOWN)
        {
            self.last_evict = Some(now);
            self.acted_in_episode = true;
            return Action::EvictMemoryHog;
        }

        let cooldown_ok = self
            .last_reap
            .is_none_or(|at| now.saturating_duration_since(at) >= REAP_COOLDOWN);
        if !cooldown_ok {
            return Action::None;
        }
        self.last_reap = Some(now);
        self.acted_in_episode = true;
        if idle {
            Action::ReapOrphans
        } else {
            Action::DropAndReapStale
        }
    }
}

/// Consecutive-strike tracker for per-turn userspace memory limits on non-systemd Linux runners.
#[derive(Debug, Default)]
pub struct PerTurnLimiter {
    strikes: HashMap<String, u8>,
}

impl PerTurnLimiter {
    /// Returns `(aid, rss_bytes)` for each active turn that exceeded `limit_bytes` for 2 consecutive ticks
    /// (or immediately on 1 tick when the computer itself is already under memory pressure).
    pub fn check(
        &mut self,
        rss_by_aid: &HashMap<String, u64>,
        limit_bytes: u64,
        under_pressure: bool,
    ) -> Vec<(String, u64)> {
        if limit_bytes == 0 {
            self.strikes.clear();
            return vec![];
        }
        self.strikes
            .retain(|aid, _| rss_by_aid.get(aid).is_some_and(|&b| b > limit_bytes));
        let threshold = if under_pressure { 1 } else { 2 };
        let mut kill = Vec::new();
        for (aid, &bytes) in rss_by_aid {
            if bytes > limit_bytes {
                let count = self.strikes.entry(aid.clone()).or_default();
                *count = count.saturating_add(1);
                if *count >= threshold {
                    kill.push((aid.clone(), bytes));
                }
            }
        }
        for (aid, _) in &kill {
            self.strikes.remove(aid);
        }
        kill.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        kill
    }
}

/// Map active turns' `TICO_TURN_MARK` sets to summed private RSS bytes from one `/proc` mark scan.
pub fn rss_by_turn(
    live_turns: &[(String, Vec<String>)],
    rss_by_mark: &HashMap<String, u64>,
) -> HashMap<String, u64> {
    let mut out = HashMap::new();
    for (aid, marks) in live_turns {
        let total: u64 = marks
            .iter()
            .filter_map(|m| rss_by_mark.get(m))
            .copied()
            .sum();
        if total > 0 {
            out.insert(aid.clone(), total);
        }
    }
    out
}

/// Pick the single highest-RSS active turn to evict under emergency pressure, falling back to the sole active
/// turn if only one is running (e.g. a wedged turn whose mark was not recorded yet).
pub fn pick_eviction_target(
    live_aids: &[String],
    rss_by_aid: &HashMap<String, u64>,
) -> Option<(String, u64)> {
    if let Some((aid, &bytes)) = rss_by_aid
        .iter()
        .max_by(|a, b| a.1.cmp(b.1).then_with(|| a.0.cmp(b.0)))
    {
        return Some((aid.clone(), bytes));
    }
    if live_aids.len() == 1 {
        return Some((live_aids[0].clone(), 0));
    }
    None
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

/// Userspace per-turn memory ceiling on Linux runners without systemd scopes (`turn_limits::active() == false`).
/// Uses the exact same formula and `TICO_TURN_LIMITS` / `TICO_TURN_MEMORY_MAX` overrides as `turn_limits.rs`.
#[cfg(target_os = "linux")]
fn userspace_turn_limit() -> Option<u64> {
    if crate::turn_limits::active() {
        return None;
    }
    let switch = std::env::var("TICO_TURN_LIMITS")
        .unwrap_or_default()
        .to_ascii_lowercase();
    if matches!(switch.as_str(), "0" | "off" | "false" | "no") {
        return None;
    }
    let ram = crate::perf::effective_mem_total()?;
    let cores = std::thread::available_parallelism().map_or(1, |n| n.get() as u64);
    match crate::turn_limits::limits_from(|k| std::env::var(k).ok(), ram, cores) {
        Ok(limits) => {
            crate::util::log(&format!(
                "Tico runner: userspace per-turn memory limit on: {:.1} GB per turn (non-systemd Linux)",
                limits.memory_max as f64 / (1u64 << 30) as f64
            ));
            Some(limits.memory_max)
        }
        Err(why) => {
            crate::util::log(&format!(
                "Tico runner: userspace per-turn memory limit skipped: {why}"
            ));
            None
        }
    }
}

#[cfg(target_os = "linux")]
pub async fn run_loop(runner: std::sync::Arc<crate::runner::Runner>) {
    let mut dog = Watchdog::default();
    let mut limiter = PerTurnLimiter::default();
    let per_turn_limit = userspace_turn_limit();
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
        let under_pressure = mem.is_some_and(|m| m >= PRESSURE_MEM_PCT)
            || reading.psi_some10.is_some_and(|p| p >= PRESSURE_PSI);

        // One `/proc` + mark scan per tick, only when memory is elevated or the watchdog needs it.
        let mut scan_cache: Option<(HashMap<String, u64>, Vec<crate::turn_sweep::Process>)> = None;
        let live_snapshot = || -> Vec<(String, Vec<String>)> {
            runner
                .live_turns
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .iter()
                .map(|(aid, t)| (aid.clone(), t.marks.clone()))
                .collect()
        };

        if let Some(limit_bytes) = per_turn_limit {
            if !idle && mem.is_some_and(|m| m >= SCAN_ABOVE_MEM_PCT) {
                if let Ok(Ok(scanned)) =
                    tokio::task::spawn_blocking(crate::turn_sweep::scan_mark_memory).await
                {
                    let live = live_snapshot();
                    let by_aid = rss_by_turn(&live, &scanned.0);
                    let to_kill = limiter.check(&by_aid, limit_bytes, under_pressure);
                    for (aid, bytes) in to_kill {
                        let msg = crate::turn_limits::oom_message(limit_bytes);
                        if kill_live_turn(&runner, &aid, msg) {
                            crate::util::log(&format!(
                                "Tico runner: memory watchdog stopped turn {aid} at {:.1} GB RSS (limit {:.1} GB)",
                                bytes as f64 / (1u64 << 30) as f64,
                                limit_bytes as f64 / (1u64 << 30) as f64,
                            ));
                        }
                    }
                    scan_cache = Some(scanned);
                }
            } else {
                limiter.strikes.clear();
            }
        }

        match dog.step(Instant::now(), mem, reading.psi_some10, idle) {
            Action::None => {
                if mem.is_none_or(|m| m < CLEAR_MEM_PCT) {
                    circuit_logged = false;
                }
            }
            Action::DropAndReapStale => {
                let dropped = drop_all_idle_harnesses(&runner);
                let stale = match scan_cache.take() {
                    Some((_, stale)) => stale,
                    None => tokio::task::spawn_blocking(crate::turn_sweep::scan_mark_memory)
                        .await
                        .ok()
                        .and_then(Result::ok)
                        .map(|(_, stale)| stale)
                        .unwrap_or_default(),
                };
                let reaped = if stale.is_empty() {
                    0
                } else {
                    tokio::task::spawn_blocking(move || {
                        crate::turn_sweep::stop_processes_by_id(&stale)
                    })
                    .await
                    .unwrap_or(0)
                };
                if dropped > 0 || reaped > 0 {
                    crate::util::log(&format!(
                        "Tico runner: memory watchdog at {:.1}% memory dropped {dropped} idle harness(es) and reaped {reaped} stale-marked orphan(s)",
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
            Action::EvictMemoryHog => {
                let dropped = runner.keeper.end_all_for_memory() + drop_all_idle_pi(&runner);
                let (rss_map, stale) = match scan_cache.take() {
                    Some(s) => s,
                    None => tokio::task::spawn_blocking(crate::turn_sweep::scan_mark_memory)
                        .await
                        .ok()
                        .and_then(Result::ok)
                        .unwrap_or_default(),
                };
                let reaped = if stale.is_empty() {
                    0
                } else {
                    tokio::task::spawn_blocking(move || {
                        crate::turn_sweep::stop_processes_by_id(&stale)
                    })
                    .await
                    .unwrap_or(0)
                };
                let live = live_snapshot();
                let aids: Vec<String> = live.iter().map(|(a, _)| a.clone()).collect();
                let by_aid = rss_by_turn(&live, &rss_map);
                let evicted = pick_eviction_target(&aids, &by_aid).and_then(|(aid, bytes)| {
                    let msg = format!(
                        "This turn was stopped because its computer stayed at {:.0}% memory (this turn held {:.1} GB). \
                         Run fewer or smaller processes at once, or retry once memory frees.",
                        mem.unwrap_or(EMERGENCY_MEM_PCT),
                        bytes as f64 / (1u64 << 30) as f64,
                    );
                    kill_live_turn(&runner, &aid, msg).then_some((aid, bytes))
                });
                crate::util::log(&format!(
                    "Tico runner: memory watchdog emergency at {:.1}% memory: evicted {dropped} kept session(s), reaped {reaped} stale orphan(s){}",
                    mem.unwrap_or(0.0),
                    evicted.map_or_else(String::new, |(aid, bytes)| format!(
                        ", stopped largest turn {aid} ({:.1} GB RSS)",
                        bytes as f64 / (1u64 << 30) as f64
                    ))
                ));
            }
            Action::SelfReset => {
                let now_unix = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_secs();
                if allow_self_reset(&runner.state.directory, now_unix) {
                    let active_count = runner.active.lock().unwrap().len();
                    crate::util::log(&format!(
                        "Tico runner: memory watchdog exiting for clean restart after 5m at {:.1}% memory ({active_count} active turn(s))",
                        mem.unwrap_or(0.0)
                    ));
                    for (aid, _) in live_snapshot() {
                        kill_live_turn(
                            &runner,
                            &aid,
                            "This computer restarted automatically after sustained critical memory pressure.".into(),
                        );
                    }
                    let _ = runner.keeper.end_all_for_memory();
                    let _ = drop_all_idle_pi(&runner);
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
fn kill_live_turn(runner: &crate::runner::Runner, aid: &str, reason: String) -> bool {
    let flags = runner
        .live_turns
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .get(aid)
        .map(|t| t.flags.clone());
    if let Some(flags) = flags {
        flags.kill_for_memory(reason);
        true
    } else {
        false
    }
}

#[cfg(target_os = "linux")]
fn drop_all_idle_pi(runner: &crate::runner::Runner) -> usize {
    let mut n = 0usize;
    while runner.pi.end_oldest() {
        n += 1;
    }
    n
}

#[cfg(target_os = "linux")]
fn drop_all_idle_harnesses(runner: &crate::runner::Runner) -> usize {
    let mut n = 0usize;
    while runner.keeper.end_oldest() {
        n += 1;
    }
    n + drop_all_idle_pi(runner)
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

        // After 5 minutes of continuous >= 95% critical pressure: triggers SelfReset.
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
    fn watchdog_reaps_stale_marks_at_85_and_evicts_hog_then_self_resets_when_wedged_active() {
        let mut dog = Watchdog::default();
        let t0 = Instant::now();

        // At 88% RAM while busy: drops idle harnesses and reaps stale-marked orphans without killing active turns.
        assert_eq!(dog.step(t0, Some(88.0), None, false), Action::None);
        assert_eq!(
            dog.step(t0 + REAP_AFTER, Some(88.0), None, false),
            Action::DropAndReapStale
        );

        // Escalates to >= 95% while a wedged turn keeps idle=false (Jan 1 aws-pool-1 failure mode).
        let t_crit = t0 + REAP_AFTER + Duration::from_secs(15);
        assert_eq!(dog.step(t_crit, Some(99.9), None, false), Action::None);
        // After 60s at emergency pressure while busy: evicts all kept sessions + highest-RSS active turn.
        let t_evict = t_crit + EMERGENCY_AFTER;
        assert_eq!(
            dog.step(t_evict, Some(99.9), None, false),
            Action::EvictMemoryHog
        );
        // Inside emergency cooldown: waits for memory to settle before evicting another turn.
        assert_eq!(
            dog.step(t_evict + Duration::from_secs(30), Some(99.9), None, false),
            Action::None
        );
        // After 5m continuous >= 95% RAM even while still non-idle: triggers last-resort SelfReset.
        let t_reset = t_crit + SELF_RESET_AFTER;
        assert_eq!(
            dog.step(t_reset, Some(99.9), None, false),
            Action::SelfReset
        );
    }

    #[test]
    fn per_turn_limiter_requires_two_strikes_when_calm_and_one_under_pressure() {
        let mut lim = PerTurnLimiter::default();
        let limit = 10 << 30; // 10 GiB
        let mut rss = HashMap::new();
        rss.insert("a1".into(), 12 << 30);
        rss.insert("a2".into(), 2 << 30);

        // First tick when calm: records strike 1, does not kill transient spike.
        assert!(lim.check(&rss, limit, false).is_empty());
        // Second consecutive tick over limit: kills a1 only.
        assert_eq!(lim.check(&rss, limit, false), vec![("a1".into(), 12 << 30)]);

        // Under host memory pressure (>= 85%): kills over-limit turn on first strike immediately.
        let mut rss2 = HashMap::new();
        rss2.insert("a3".into(), 15 << 30);
        assert_eq!(lim.check(&rss2, limit, true), vec![("a3".into(), 15 << 30)]);
    }

    #[test]
    fn rss_by_turn_and_eviction_target_pick_largest_or_sole_wedged_turn() {
        let live = vec![
            ("a1".into(), vec!["m1".into()]),
            ("a2".into(), vec!["m2".into(), "m3".into()]),
        ];
        let mut by_mark = HashMap::new();
        by_mark.insert("m1".into(), 3 << 30);
        by_mark.insert("m2".into(), 4 << 30);
        by_mark.insert("m3".into(), 5 << 30);
        let by_aid = rss_by_turn(&live, &by_mark);
        assert_eq!(by_aid.get("a1"), Some(&(3 << 30)));
        assert_eq!(by_aid.get("a2"), Some(&(9 << 30)));
        assert_eq!(
            pick_eviction_target(&["a1".into(), "a2".into()], &by_aid),
            Some(("a2".into(), 9 << 30))
        );
        // Sole active turn with no recorded marks still gets evicted when wedged.
        assert_eq!(
            pick_eviction_target(&["wedged".into()], &HashMap::new()),
            Some(("wedged".into(), 0))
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
