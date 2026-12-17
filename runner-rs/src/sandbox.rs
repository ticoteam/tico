//! What a runner in a provider's sandbox does differently (docs/cloud-machines.md "Other providers"): the sandbox has no
//! systemd, may run under gVisor, and bills for every second it is awake. Its supervisor (runner_support/cloud_machine.py
//! `sandbox`) sets these variables; every other runner leaves them unset and behaves as before.

use std::path::Path;
use std::time::{Duration, Instant};

/// Set by the supervisor: the exit code that asks it for a new runner, so 0 is left to mean "let the sandbox sleep".
pub const RESTART_CODE_ENV: &str = "TICO_RESTART_EXIT_CODE";

/// Whether systemd manages this computer, by the directory `sd_booted(3)` looks at. Read once: it cannot change.
pub fn systemd_booted() -> bool {
    static BOOTED: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *BOOTED.get_or_init(|| booted_in(Path::new("/run/systemd/system")))
}

fn booted_in(dir: &Path) -> bool {
    std::fs::symlink_metadata(dir).is_ok_and(|m| m.is_dir())
}

/// gVisor is itself the isolation boundary and has no user namespaces for Chrome's own sandbox, so browsers start
/// without it there.
pub fn gvisor() -> bool {
    is_gvisor(&std::env::var("TICO_SANDBOX_RUNTIME").unwrap_or_default())
}

pub fn is_gvisor(runtime: &str) -> bool {
    runtime.trim().eq_ignore_ascii_case("gvisor")
}

/// `flags` with `--no-sandbox`, once.
pub fn without_chrome_sandbox(flags: &str) -> String {
    if flags.split_whitespace().any(|f| f == "--no-sandbox") {
        flags.to_string()
    } else {
        format!("{flags} --no-sandbox").trim_start().to_string()
    }
}

/// The exit code of a runner that stopped for anything but idleness.
pub fn restart_code() -> i32 {
    code_from(&std::env::var(RESTART_CODE_ENV).unwrap_or_default())
}

fn code_from(value: &str) -> i32 {
    value
        .trim()
        .parse()
        .ok()
        .filter(|c| (1..=125).contains(c))
        .unwrap_or(0)
}

/// What the runner is doing, as far as letting its sandbox sleep goes.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Activity {
    /// Work runs, or may be waiting: the idle time starts over.
    Busy,
    /// Nothing runs for a bot, but a short task of the runner's own is under way: not now, and the time keeps counting.
    Settling,
    Idle,
}

/// TICO_IDLE_EXIT_SECS: the runner exits once it has been idle this long. Unset, 0 or not a number, it never does.
pub struct IdleExit {
    after: Option<Duration>,
    since: Option<Instant>,
}

impl IdleExit {
    pub fn from_env() -> Self {
        Self::after(&std::env::var("TICO_IDLE_EXIT_SECS").unwrap_or_default())
    }

    fn after(value: &str) -> Self {
        IdleExit {
            after: value
                .trim()
                .parse()
                .ok()
                .filter(|s| *s > 0)
                .map(Duration::from_secs),
            since: None,
        }
    }

    pub fn enabled(&self) -> bool {
        self.after.is_some()
    }

    pub fn due(&mut self, now: Instant, activity: Activity) -> bool {
        let Some(after) = self.after else {
            return false;
        };
        if activity == Activity::Busy {
            self.since = None;
            return false;
        }
        let since = *self.since.get_or_insert(now);
        activity == Activity::Idle && now.saturating_duration_since(since) >= after
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_runner_exits_only_after_an_unbroken_idle_time() {
        let start = Instant::now();
        let at = |s| start + Duration::from_secs(s);
        let mut idle = IdleExit::after("60");
        assert!(!idle.due(at(0), Activity::Idle));
        assert!(!idle.due(at(59), Activity::Idle));
        assert!(!idle.due(at(59), Activity::Busy), "work starts it over");
        assert!(!idle.due(at(61), Activity::Idle));
        assert!(
            !idle.due(at(121), Activity::Settling),
            "never in the middle of the runner's own work"
        );
        assert!(idle.due(at(122), Activity::Idle));
        for off in ["", "0", "-5", "soon"] {
            let mut never = IdleExit::after(off);
            assert!(!never.enabled());
            assert!(!never.due(at(0), Activity::Idle) && !never.due(at(99_999), Activity::Idle));
        }
    }

    #[test]
    fn only_the_supervisors_code_replaces_a_clean_exit() {
        assert_eq!(code_from("75"), 75);
        for other in ["", "0", "-1", "256", "x"] {
            assert_eq!(code_from(other), 0);
        }
    }

    #[test]
    fn a_computer_without_systemds_directory_is_not_managed_by_it() {
        let dir = std::env::temp_dir().join(format!("tico-sd-{}", uuid::Uuid::new_v4().simple()));
        assert!(!booted_in(&dir));
        std::fs::create_dir_all(&dir).unwrap();
        assert!(booted_in(&dir));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn gvisor_turns_chromes_sandbox_off_once() {
        assert!(is_gvisor("gvisor") && is_gvisor(" gVisor "));
        assert!(!is_gvisor("") && !is_gvisor("firecracker"));
        assert_eq!(without_chrome_sandbox(""), "--no-sandbox");
        assert_eq!(
            without_chrome_sandbox("--proxy-server=x"),
            "--proxy-server=x --no-sandbox"
        );
        assert_eq!(
            without_chrome_sandbox("--no-sandbox --a"),
            "--no-sandbox --a"
        );
    }
}
