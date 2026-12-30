//! The runner's own limit on open files. Each turn holds about six, and a service can start with a soft limit of 256
//! (launchd's), which some forty turns use up. The runner raises its soft limit when it starts. What it runs for a turn
//! gets the limit the runner was started with: a program that uses `select` breaks on a descriptor past 1024, and one
//! that closes every possible descriptor takes long with a high limit.

use std::sync::atomic::{AtomicU64, Ordering};

/// For the most turns a computer runs at once (256) with their browsers and idle processes. macOS takes no more.
const WANTED: libc::rlim_t = 10_240;

/// The soft limit the runner was started with, once raised; 0 before.
static STARTED_WITH: AtomicU64 = AtomicU64::new(0);

fn limits() -> Option<libc::rlimit> {
    let mut limits = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: getrlimit only writes `limits`.
    (unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut limits) } == 0).then_some(limits)
}

/// Raises the soft limit towards the hard one, up to `WANTED`. A higher one stays.
pub fn raise() {
    let Some(mut limits) = limits() else { return };
    let before = limits.rlim_cur;
    let wanted = WANTED.min(limits.rlim_max);
    if before >= wanted {
        return;
    }
    limits.rlim_cur = wanted;
    // SAFETY: setrlimit only reads `limits`.
    if unsafe { libc::setrlimit(libc::RLIMIT_NOFILE, &limits) } == 0 {
        STARTED_WITH.store(before, Ordering::SeqCst);
    } else {
        crate::util::log(&format!(
            "Tico runner: the limit on open files stays at {before}: {}",
            std::io::Error::last_os_error()
        ));
    }
}

/// Gives a process between fork and exec the soft limit the runner was started with. Only system calls: no allocation,
/// no lock.
pub fn give_back() {
    let before = STARTED_WITH.load(Ordering::SeqCst);
    if before == 0 {
        return;
    }
    if let Some(mut limits) = limits() {
        limits.rlim_cur = before.min(limits.rlim_max);
        // SAFETY: setrlimit only reads `limits`.
        unsafe { libc::setrlimit(libc::RLIMIT_NOFILE, &limits) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const RUN: &str = "TICO_OPEN_FILES_TEST";

    /// The limit belongs to the whole process, so this runs in one of its own (`a_low_limit_...`).
    #[tokio::test]
    async fn as_runner() {
        if std::env::var_os(RUN).is_none() {
            return;
        }
        raise();
        let open: Vec<_> = (0..600)
            .map_while(|_| std::fs::File::open("/dev/null").ok())
            .collect();
        let mut child = tokio::process::Command::new("/bin/sh");
        child.args(["-c", "ulimit -Sn"]);
        let child = crate::hosts::new_group(&mut child).output().await;
        let child = child.map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
        println!("\nopened {} child {child:?}", open.len());
    }

    #[test]
    fn a_low_limit_is_raised_for_the_runner_and_not_for_a_turn() {
        assert!(WANTED > 256);
        let out = std::process::Command::new("/bin/sh")
            .args(["-c", "ulimit -Sn 256 && exec \"$0\" \"$@\""])
            .arg(std::env::current_exe().unwrap())
            .args([
                "open_files::tests::as_runner",
                "--exact",
                "--test-threads=1",
                "--nocapture",
            ])
            .env(RUN, "1")
            .output()
            .unwrap();
        let said = String::from_utf8_lossy(&out.stdout).into_owned();
        assert!(said.contains("opened 600 child Ok(\"256\")"), "{said}");
    }
}
