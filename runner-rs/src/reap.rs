//! The parent of a Claude turn on Linux (`tico-runner --reap <status file> -- <argv>`). It is a child subreaper, so a
//! background shell the turn leaves running when it ends on its wait (hosts::claude) comes here when Claude dies, and
//! its exit status is known. It passes SIGTERM and SIGINT on to Claude and exits with Claude's status, unless the
//! runner sent KEEP: then it kills Claude outright, which runs none of its cleanup, and stays to reap its shells.
//! The status file's first line is `claude <pid>`; then each process that ends is one line, `<pid> <code>` (minus the
//! signal for a killed one), written before the process is reaped.
//! It leads the process group the runner starts it in (hosts::new_group), which Claude and all it starts share: a stop
//! reaches every one of them, while KEEP comes to this process alone.

use std::io::Write;
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};

pub const FLAG: &str = "--reap";
pub const STATUS_OPEN_ERROR: &str = "tico-runner --reap: could not open status file ";
/// The runner's ask to end Claude and keep its shells.
pub const KEEP: i32 = libc::SIGUSR1;

static CHILD: AtomicI32 = AtomicI32::new(0);
static KEEPING: AtomicBool = AtomicBool::new(false);
static GOT_TERM: AtomicI32 = AtomicI32::new(0);

extern "C" fn pass_on(signal: libc::c_int) {
    let _ = GOT_TERM.compare_exchange(0, signal, Ordering::SeqCst, Ordering::SeqCst);
    let child = CHILD.load(Ordering::SeqCst);
    if child > 0 {
        // SAFETY: kill is async-signal-safe.
        unsafe { libc::kill(child, signal) };
    }
}

extern "C" fn keep(_: libc::c_int) {
    KEEPING.store(true, Ordering::SeqCst);
    pass_on(libc::SIGKILL);
}

/// A stop or KEEP that came before `CHILD` named Claude found no one to pass it to: pass it on now.
fn deliver_pending(pid: i32) {
    let pending = GOT_TERM.swap(0, Ordering::SeqCst);
    if KEEPING.load(Ordering::SeqCst) {
        // SAFETY: kill to the child pid just spawned (not yet reaped).
        unsafe { libc::kill(pid, libc::SIGKILL) };
    } else if pending != 0 {
        // SAFETY: kill to the child pid just spawned (not yet reaped).
        unsafe { libc::kill(pid, pending) };
    }
}

/// The exit code of a child `waitid` found, minus the signal for a killed one.
fn code(info: &libc::siginfo_t) -> i32 {
    // SAFETY: waitid filled `info` in for a child that ended.
    let status = unsafe { info.si_status() };
    if info.si_code == libc::CLD_EXITED {
        status
    } else {
        -status
    }
}

/// `args`: the status file, `--`, then the command and its arguments.
pub fn main(args: &[String]) -> i32 {
    let (path, argv) = match args {
        [path, dashes, argv @ ..] if dashes == "--" && !argv.is_empty() => (path, argv),
        _ => {
            eprintln!("usage: tico-runner {FLAG} <status file> -- <command> [args...]");
            return 2;
        }
    };
    let mut status = match std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
    {
        Ok(f) => f,
        Err(e) => {
            eprintln!("{STATUS_OPEN_ERROR}{path}: {e}");
            return 2;
        }
    };
    #[cfg(target_os = "linux")]
    // SAFETY: prctl with these arguments only sets this process's flag.
    unsafe {
        libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
    }
    // SAFETY: handlers only touch atomics and call kill.
    unsafe {
        libc::signal(
            libc::SIGTERM,
            pass_on as extern "C" fn(libc::c_int) as libc::sighandler_t,
        );
        libc::signal(
            libc::SIGINT,
            pass_on as extern "C" fn(libc::c_int) as libc::sighandler_t,
        );
        libc::signal(
            KEEP,
            keep as extern "C" fn(libc::c_int) as libc::sighandler_t,
        );
    }
    let mut command = std::process::Command::new(&argv[0]);
    command.args(&argv[1..]);
    #[cfg(target_os = "linux")]
    {
        use std::os::fd::AsRawFd;
        use std::os::unix::process::CommandExt;
        let named = status.as_raw_fd();
        // SAFETY: the closure only calls prctl, resets the handlers this process set, and writes to an open file.
        unsafe {
            command.pre_exec(move || {
                // Claude dies with this process, so a stop that has to kill it leaves nothing behind.
                libc::prctl(
                    libc::PR_SET_PDEATHSIG,
                    libc::SIGKILL as libc::c_ulong,
                    0,
                    0,
                    0,
                );
                libc::signal(libc::SIGTERM, libc::SIG_DFL);
                libc::signal(libc::SIGINT, libc::SIG_DFL);
                libc::signal(KEEP, libc::SIG_DFL);
                // Who Claude is, written by Claude's own process before it runs: the runner reads it as soon as Claude
                // says it is up (hosts::claude `descendants`), and this parent may not be scheduled again before then.
                name_self(named);
                Ok(())
            })
        };
    }
    let child = match command.spawn() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("tico-runner {FLAG}: {}: {e}", argv[0]);
            return 127;
        }
    };
    let pid = child.id() as i32;
    #[cfg(all(test, target_os = "linux"))]
    tests::hold_until_claude_exits(pid);
    CHILD.store(pid, Ordering::SeqCst);
    deliver_pending(pid);
    // Who Claude is among this parent's children, which come to include what it leaves behind: on Linux Claude's
    // own process wrote it before it ran.
    #[cfg(not(target_os = "linux"))]
    {
        let _ = writeln!(status, "claude {pid}");
        let _ = status.flush();
    }
    // Claude's pipes are Claude's: the runner reads its end of the turn from their closing, which must not wait for
    // this parent.
    if let Ok(null) = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/null")
    {
        use std::os::fd::AsRawFd;
        // SAFETY: dup2 onto this process's own standard input and output.
        unsafe {
            libc::dup2(null.as_raw_fd(), 0);
            libc::dup2(null.as_raw_fd(), 1);
        }
    }
    let mut claude: Option<i32> = None;
    loop {
        // Recorded first and reaped second: whoever finds the process gone finds its status in the file
        // (crate::afterwatch).
        // SAFETY: waits for any child of this process and leaves it to be reaped below; `info` is plain data.
        let (found, info) = unsafe {
            let mut info: libc::siginfo_t = std::mem::zeroed();
            let found = libc::waitid(libc::P_ALL, 0, &mut info, libc::WEXITED | libc::WNOWAIT);
            (found, info)
        };
        if found < 0 {
            if std::io::Error::last_os_error().raw_os_error() == Some(libc::EINTR) {
                continue;
            }
            break; // no child left
        }
        // SAFETY: waitid filled `info` in.
        let ended = unsafe { info.si_pid() };
        let _ = writeln!(status, "{ended} {}", code(&info));
        let _ = status.flush();
        #[cfg(test)]
        tests::between_steps(ended, path);
        if ended == pid {
            // Before its pid can go to another process, which a stop would then reach.
            CHILD.store(0, Ordering::SeqCst);
        }
        // SAFETY: reaps the child found above, which nothing else in this process waits for.
        while unsafe { libc::waitpid(ended, std::ptr::null_mut(), 0) } < 0
            && std::io::Error::last_os_error().raw_os_error() == Some(libc::EINTR)
        {}
        if ended == pid {
            claude = Some(code(&info));
            if !KEEPING.load(Ordering::SeqCst) {
                break; // what Claude leaves behind the runner stops once the turn is over (crate::turn_sweep)
            }
        }
    }
    match claude {
        Some(c) if c >= 0 => c,
        Some(c) => 128 - c,
        None => 1,
    }
}

/// `claude <pid>` for the calling process, appended to `fd`. Between fork and exec: no allocation, no lock.
#[cfg(target_os = "linux")]
fn name_self(fd: std::os::fd::RawFd) {
    let mut line = [0u8; 32];
    line[..7].copy_from_slice(b"claude ");
    let mut digits = [0u8; 10];
    let mut at = digits.len();
    // SAFETY: getpid has no preconditions.
    let mut n = unsafe { libc::getpid() } as u32;
    loop {
        at -= 1;
        digits[at] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    let end = 7 + digits.len() - at;
    line[7..end].copy_from_slice(&digits[at..]);
    line[end] = b'\n';
    // SAFETY: write is async-signal-safe; `line` outlives the call.
    unsafe { libc::write(fd, line.as_ptr().cast(), end + 1) };
}

/// Claude's pid, from its parent's status file.
pub fn claude(path: &std::path::Path) -> Option<u32> {
    std::fs::read_to_string(path)
        .ok()?
        .lines()
        .find_map(|l| l.strip_prefix("claude ")?.trim().parse().ok())
}

/// The exit codes in a status file, by pid.
pub fn statuses(path: &std::path::Path) -> std::collections::HashMap<u32, i32> {
    std::fs::read_to_string(path)
        .unwrap_or_default()
        .lines()
        .filter_map(|l| {
            l.split_once(' ')
                .and_then(|(p, c)| Some((p.parse().ok()?, c.trim().parse().ok()?)))
        })
        .collect()
}

#[cfg(test)]
pub mod tests {
    use super::*;

    pub const ARGS: &str = "TICO_REAP_TEST_ARGS";

    thread_local! {
        pub static STATUS_PATH: std::cell::RefCell<Option<std::path::PathBuf>> = const { std::cell::RefCell::new(None) };
    }

    /// Set for `as_parent`: the parent does nothing after starting Claude until Claude has exited, as a parent the
    /// computer does not schedule again in time. Linux only, as is Claude naming itself before it runs: elsewhere the
    /// parent writes the name after the start, so a held parent would leave Claude unnamed by design.
    #[cfg(target_os = "linux")]
    const HOLD: &str = "TICO_REAP_TEST_HOLD";

    #[cfg(target_os = "linux")]
    pub fn hold_until_claude_exits(pid: i32) {
        if std::env::var_os(HOLD).is_none() {
            return;
        }
        // SAFETY: waits on this process's own child; WNOWAIT leaves it to be reaped as usual.
        unsafe {
            let mut info: libc::siginfo_t = std::mem::zeroed();
            libc::waitid(
                libc::P_PID,
                pid as libc::id_t,
                &mut info,
                libc::WEXITED | libc::WNOWAIT,
            );
        }
    }

    /// The runner reads Claude's pid from the status file as soon as Claude says it has started (hosts::claude
    /// `descendants`); without it, it cannot tell what Claude runs and keeps no process for the thread's next turn.
    #[cfg(target_os = "linux")]
    #[test]
    fn claude_is_named_in_the_status_file_before_it_runs() {
        let dir =
            std::env::temp_dir().join(format!("tico-reap-named-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let status = dir.join("status");
        // Claude's first act: say whether the status file names it yet.
        let first_act = r#"grep -qx "claude $$" "$0" && echo named || echo unnamed"#;
        let args = serde_json::json!([status, "--", "/bin/sh", "-c", first_act, status]);
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "reap::tests::as_parent",
                "--exact",
                "--test-threads=1",
                "--nocapture",
                "-q",
            ])
            .env(ARGS, args.to_string())
            .env(HOLD, "1")
            .output()
            .unwrap();
        let said = String::from_utf8_lossy(&out.stdout).into_owned();
        let _ = std::fs::remove_dir_all(&dir);
        assert!(said.lines().any(|l| l == "named"), "Claude said: {said:?}");
    }

    /// Between the parent's two steps for a process that ended, recording its status and reaping it: says so when the
    /// process is gone and its status is not there, as the runner would find it (crate::afterwatch).
    pub fn between_steps(pid: i32, path: &str) {
        // SAFETY: signal 0 only checks the pid.
        let gone = unsafe { libc::kill(pid, 0) } != 0;
        if gone && !statuses(std::path::Path::new(path)).contains_key(&(pid as u32)) {
            eprintln!("gone without a status");
        }
    }

    #[test]
    fn a_status_is_recorded_before_its_process_is_gone() {
        let dir =
            std::env::temp_dir().join(format!("tico-reap-order-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let status = dir.join("status");
        let run = |script: &str| {
            let args = serde_json::json!([status, "--", "/bin/sh", "-c", script]);
            std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "reap::tests::as_parent",
                    "--exact",
                    "--test-threads=1",
                    "--nocapture",
                    "-q",
                ])
                .env(ARGS, args.to_string())
                .output()
                .unwrap()
        };
        let exited = run("exit 7");
        let killed = run("kill -9 $$");
        let mut codes: Vec<i32> = statuses(&status).into_values().collect();
        codes.sort();
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(codes, [-9, 7]);
        assert_eq!(
            (exited.status.code(), killed.status.code()),
            (Some(7), Some(137))
        );
        let said = String::from_utf8_lossy(&exited.stderr).into_owned();
        assert!(!said.contains("gone without a status"), "{said}");
    }

    #[test]
    fn as_parent() {
        let Ok(args) = std::env::var(ARGS) else {
            return;
        };
        let args: Vec<String> = serde_json::from_str(&args).unwrap();
        std::process::exit(main(&args));
    }

    /// One test: the statics are this process's own.
    #[test]
    fn a_signal_before_claude_is_known_still_reaches_it() {
        use std::os::unix::process::ExitStatusExt;
        let spawn = || {
            std::process::Command::new("/bin/sleep")
                .arg("30")
                .spawn()
                .unwrap()
        };
        CHILD.store(0, Ordering::SeqCst);
        GOT_TERM.store(0, Ordering::SeqCst);
        KEEPING.store(false, Ordering::SeqCst);
        // A stop between the handlers going in and Claude's pid being stored.
        pass_on(libc::SIGTERM);
        let mut child = spawn();
        CHILD.store(child.id() as i32, Ordering::SeqCst);
        deliver_pending(child.id() as i32);
        assert_eq!(child.wait().unwrap().signal(), Some(libc::SIGTERM));
        assert_eq!(GOT_TERM.load(Ordering::SeqCst), 0);
        // KEEP in the same gap: killed outright.
        CHILD.store(0, Ordering::SeqCst);
        keep(KEEP);
        let mut child = spawn();
        CHILD.store(child.id() as i32, Ordering::SeqCst);
        deliver_pending(child.id() as i32);
        assert_eq!(child.wait().unwrap().signal(), Some(libc::SIGKILL));
        CHILD.store(0, Ordering::SeqCst);
        KEEPING.store(false, Ordering::SeqCst);
    }
}
