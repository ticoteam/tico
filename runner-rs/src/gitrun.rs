//! Git the runner runs for checkouts, mirrors and worktrees (`Repositories.run_git`, `worktrees.git`,
//! `task_sessions._git` in the Python runner): each command in its own process group, so a timeout or the
//! computer's shutdown takes its credential helper and ssh with it, never a half-killed parent.

use std::collections::HashSet;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use sha2::{Digest, Sha256};
use tokio::io::AsyncReadExt;

use crate::env::Env;

const TERM_GRACE: Duration = Duration::from_secs(2);

static STOPPING: AtomicBool = AtomicBool::new(false);
static RUNNING: Mutex<Option<HashSet<i32>>> = Mutex::new(None);

pub const STOPPED: &str = "Repository sync interrupted by computer shutdown";

/// What one git command did.
#[derive(Debug, Clone, Default)]
pub struct Out {
    pub code: i32,
    /// Lossy text: invalid bytes read as U+FFFD, so a name read from it may not be the name on disk.
    pub stdout: String,
    /// The exact bytes git wrote. Read names from these, never from `stdout`.
    pub raw: Vec<u8>,
    pub stderr: String,
}

impl Out {
    pub fn ok(&self) -> bool {
        self.code == 0
    }
}

/// Why a command has no exit status: it ran past its time, the computer is shutting down, or it never started.
#[derive(Debug, Clone)]
pub enum Fault {
    Timeout(u64),
    Stopped,
    Io(String),
}

impl std::fmt::Display for Fault {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Fault::Timeout(s) => write!(f, "git timed out after {s} seconds"),
            Fault::Stopped => f.write_str(STOPPED),
            Fault::Io(e) => f.write_str(e),
        }
    }
}

pub type Ran = Result<Out, Fault>;

fn group_signal(pgid: i32, signal: i32) {
    // SAFETY: a plain signal to a process group this runner started.
    unsafe {
        libc::killpg(pgid, signal);
    }
}

/// Stop every git command still running and refuse new ones (the runner's shutdown; `Repositories.close`).
pub fn stop_all() {
    STOPPING.store(true, Ordering::SeqCst);
    let groups: Vec<i32> = RUNNING
        .lock()
        .unwrap()
        .as_ref()
        .map(|s| s.iter().copied().collect())
        .unwrap_or_default();
    for pgid in &groups {
        group_signal(*pgid, libc::SIGTERM);
    }
    if !groups.is_empty() {
        std::thread::sleep(Duration::from_millis(300));
        for pgid in &groups {
            // The parent may have exited while a credential helper kept running.
            group_signal(*pgid, libc::SIGKILL);
        }
    }
}

pub fn stopping() -> bool {
    STOPPING.load(Ordering::SeqCst)
}

/// Run `argv` with exactly `env`, from `cwd` (else the empty hooks folder), for at most `timeout_s`.
pub async fn run(argv: &[String], env: &Env, cwd: Option<&Path>, timeout_s: u64) -> Ran {
    run_as(argv, env, cwd, timeout_s, false).await
}

/// Checkout commands run as the bot; authenticated mirrors and updater commands keep the supervisor.
pub async fn run_as_bot(argv: &[String], env: &Env, cwd: Option<&Path>, timeout_s: u64) -> Ran {
    run_as(argv, env, cwd, timeout_s, true).await
}

async fn run_as(argv: &[String], env: &Env, cwd: Option<&Path>, timeout_s: u64, bot: bool) -> Ran {
    let began = std::time::Instant::now();
    let _gate = crate::gitlocks::command_lock(argv, cwd, timeout_s)
        .await
        .map_err(Fault::Io)?;
    let mut ran = run_once(argv, env, cwd, timeout_s, bot).await;
    if let Ok(out) = &mut ran {
        if !out.ok() {
            if let Some(note) = crate::gitlocks::report(argv, cwd, &out.stderr) {
                out.stderr = note;
            }
        }
    }
    let fault = match &ran {
        Ok(_) => None,
        Err(Fault::Timeout(_)) => Some("timeout"),
        Err(Fault::Stopped) => Some("stopped"),
        Err(Fault::Io(_)) => Some("io"),
    };
    crate::flight::git(
        argv,
        began.elapsed().as_millis() as u64,
        ran.as_ref().ok().map(|o| o.code),
        fault,
    );
    ran
}

/// The most of git's output kept: stdout past it fails the call (`Fault::Io`), stderr past it is cut. Either way git is
/// read to its end, so it never blocks on a full pipe, and the runner never holds more than this of one call.
const MAX_STDOUT: usize = 256 * 1024 * 1024;
const MAX_STDERR: usize = 1024 * 1024;

/// The pipe's bytes, at most `cap`: past it, the rest is read and dropped, and Err when `fail_past` (else the first
/// `cap` bytes).
async fn read_pipe<R: tokio::io::AsyncRead + Unpin>(
    pipe: Option<&mut R>,
    cap: usize,
    fail_past: bool,
) -> std::io::Result<Vec<u8>> {
    let mut buf = Vec::new();
    if let Some(reader) = pipe {
        let kept = (&mut *reader)
            .take(cap as u64)
            .read_to_end(&mut buf)
            .await?;
        if kept == cap {
            let mut rest = vec![0u8; 8192];
            let mut past = false;
            while reader.read(&mut rest).await? > 0 {
                past = true;
            }
            if past && fail_past {
                return Err(std::io::Error::other(format!(
                    "git wrote more than {} MiB",
                    cap >> 20
                )));
            }
        }
    }
    Ok(buf)
}

async fn drain_pipe<R: tokio::io::AsyncRead + Unpin>(pipe: Option<&mut R>) {
    if let Some(reader) = pipe {
        // Heap buffer so `drain_pipe` does not bloat `run_once` / caller async state machines.
        let mut buf = vec![0u8; 4096];
        while matches!(reader.read(&mut buf).await, Ok(n) if n > 0) {}
    }
    std::future::pending::<()>().await;
}

async fn run_once(
    argv: &[String],
    env: &Env,
    cwd: Option<&Path>,
    timeout_s: u64,
    bot: bool,
) -> Ran {
    if stopping() {
        return Err(Fault::Stopped);
    }
    let mut cmd = if bot {
        crate::isolation::command(&argv[0])
    } else {
        tokio::process::Command::new(match argv[0].as_str() {
            "git" => crate::safegit::program(env),
            program => program.into(),
        })
    };
    cmd.args(&argv[1..])
        .env_clear()
        .envs(env)
        .current_dir(cwd.unwrap_or_else(|| crate::safegit::hooks_dir()))
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .process_group(0)
        .kill_on_drop(true);
    let mut child = cmd
        .spawn()
        .map_err(|e| Fault::Io(format!("{}: {e}", argv[0])))?;
    let pgid = child.id().map(|p| p as i32).unwrap_or(0);
    if pgid > 0 {
        RUNNING
            .lock()
            .unwrap()
            .get_or_insert_with(HashSet::new)
            .insert(pgid);
    }
    let mut group = Group { pgid, ended: false };
    // Keep pipe handles alive across the timeout so SIGTERM cleanup output never triggers SIGPIPE.
    let mut stdout = child.stdout.take();
    let mut stderr = child.stderr.take();
    let waited = tokio::time::timeout(Duration::from_secs(timeout_s), async {
        let (status, out, err) = tokio::join!(
            child.wait(),
            read_pipe(stdout.as_mut(), MAX_STDOUT, true),
            read_pipe(stderr.as_mut(), MAX_STDERR, false),
        );
        Ok::<_, std::io::Error>((status?, out?, err?))
    })
    .await;
    match waited {
        Ok(Ok((status, raw, err))) => {
            if pgid > 0 {
                if let Some(s) = RUNNING.lock().unwrap().as_mut() {
                    s.remove(&pgid);
                }
            }
            group.ended = true;
            if stopping() && status.code().is_none() {
                return Err(Fault::Stopped);
            }
            Ok(Out {
                code: status.code().unwrap_or(-1),
                stdout: String::from_utf8_lossy(&raw).into_owned(),
                raw,
                stderr: String::from_utf8_lossy(&err).into_owned(),
            })
        }
        Ok(Err(e)) => {
            if pgid > 0 {
                if let Some(s) = RUNNING.lock().unwrap().as_mut() {
                    s.remove(&pgid);
                }
            }
            group.ended = true;
            Err(Fault::Io(e.to_string()))
        }
        Err(_) => {
            if pgid > 0 {
                // Box the rare timeout teardown so its `select!` state does not grow `run_once`'s future
                // across deep caller frames (debug threads have a 2 MiB stack).
                Box::pin(async {
                    // Keep `child` alive and pipes draining across SIGTERM so Git's own signal handler can
                    // unlink `.git/*.lock` without hitting SIGPIPE or blocking on a full pipe buffer.
                    group_signal(pgid, libc::SIGTERM);
                    let _ = tokio::time::timeout(TERM_GRACE, async {
                        tokio::select! {
                            _ = child.wait() => {}
                            _ = drain_pipe(stdout.as_mut()) => {}
                            _ = drain_pipe(stderr.as_mut()) => {}
                        }
                    })
                    .await;
                    group_signal(pgid, libc::SIGKILL);
                    drop(stdout);
                    drop(stderr);
                    let _ = tokio::time::timeout(Duration::from_millis(500), child.wait()).await;
                    if let Some(s) = RUNNING.lock().unwrap().as_mut() {
                        s.remove(&pgid);
                    }
                })
                .await;
            }
            group.ended = true;
            Err(Fault::Timeout(timeout_s))
        }
    }
}

/// A running command's process group. Dropped before the command ends (its caller gave up, as a wip/ copy past its
/// deadline does), it kills the whole group, credential and transport helpers included, and forgets it: only the
/// direct child goes with `kill_on_drop`.
struct Group {
    pgid: i32,
    ended: bool,
}

impl Drop for Group {
    fn drop(&mut self) {
        if self.pgid <= 0 || self.ended {
            return;
        }
        if let Some(s) = RUNNING.lock().unwrap().as_mut() {
            s.remove(&self.pgid);
        }
        group_signal(self.pgid, libc::SIGKILL);
    }
}

/// Runner git in a checkout: `git <safegit prefix> -C path <args>` (safe_git.prefix).
pub async fn git(path: &Path, env: &Env, args: &[&str], timeout_s: u64) -> Ran {
    let mut argv = vec!["git".to_string()];
    argv.extend(crate::safegit::args(path));
    argv.extend(args.iter().map(|a| a.to_string()));
    run(&argv, env, None, timeout_s).await
}

pub async fn git_as_bot(path: &Path, env: &Env, args: &[&str], timeout_s: u64) -> Ran {
    let mut argv = vec!["git".to_string()];
    argv.extend(crate::safegit::args(path));
    argv.extend(args.iter().map(|a| a.to_string()));
    run_as_bot(&argv, env, None, timeout_s).await
}

/// A bot checkout's fetch run outside the repository's command gate (gitlocks::command_lock). A fetch writes objects
/// and remote-tracking refs under git's own locks, never the index or the working tree, and it can take up to two
/// minutes; holding the gate for that would fail every other runner command on the repository. A ref git cannot lock
/// makes the fetch fail, and the readiness check tries again.
pub async fn fetch_ungated_as_bot(path: &Path, env: &Env, args: &[&str], timeout_s: u64) -> Ran {
    let mut argv = vec!["git".to_string()];
    argv.extend(crate::safegit::args(path));
    argv.extend(args.iter().map(|a| a.to_string()));
    run_once(&argv, env, None, timeout_s, true).await
}

/// A bot checkout's `ls-remote` or `push` run outside the repository's command gate, for the reason a fetch is
/// (`fetch_ungated_as_bot`): it talks to the remote for up to two minutes and writes nothing local but a
/// remote-tracking ref, under git's own lock. A stalled remote must not hold the gate the checkout's inspection,
/// restore or cleanup wait on.
pub async fn remote_ungated_as_bot(path: &Path, env: &Env, args: &[&str], timeout_s: u64) -> Ran {
    fetch_ungated_as_bot(path, env, args, timeout_s).await
}

/// Git outside any checkout with the safegit prefix (safe_git.PREFIX): clones, `check-ref-format`.
pub async fn bare(env: &Env, args: &[&str], timeout_s: u64) -> Ran {
    let mut argv = vec!["git".to_string()];
    argv.extend(crate::safegit::prefix());
    argv.extend(args.iter().map(|a| a.to_string()));
    run(&argv, env, None, timeout_s).await
}

pub async fn bare_as_bot(env: &Env, args: &[&str], timeout_s: u64) -> Ran {
    let mut argv = vec!["git".to_string()];
    argv.extend(crate::safegit::prefix());
    argv.extend(args.iter().map(|a| a.to_string()));
    run_as_bot(&argv, env, None, timeout_s).await
}

/// What `hides_files` reads.
pub const FLAGGED: [&str; 3] = ["ls-files", "-v", "-z"];

/// Whether the checkout at `path` holds a file marked assume-unchanged or skip-worktree, from what git answers
/// `FLAGGED`. `git status` leaves out such a file's edits and `git worktree remove` deletes them without a word. One that
/// is not on disk, as in a sparse checkout, has nothing to lose.
pub fn hides_files(path: &Path, listed: &[u8]) -> bool {
    use std::os::unix::ffi::OsStrExt;
    listed.split(|b| *b == 0).any(|entry| {
        let [tag, b' ', name @ ..] = entry else {
            return false;
        };
        (*tag == b'S' || tag.is_ascii_lowercase())
            && path
                .join(std::ffi::OsStr::from_bytes(name))
                .symlink_metadata()
                .is_ok()
    })
}

pub fn sha256_hex(data: &[u8]) -> String {
    Sha256::digest(data)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// JSON as Python's `json.dumps(value, sort_keys=True, separators=(",", ":"))` writes it (ASCII-escaped).
pub fn compact_sorted(v: &serde_json::Value) -> String {
    use serde_json::Value;
    fn string(s: &str, out: &mut String) {
        out.push('"');
        for ch in s.chars() {
            match ch {
                '"' => out.push_str("\\\""),
                '\\' => out.push_str("\\\\"),
                '\n' => out.push_str("\\n"),
                '\r' => out.push_str("\\r"),
                '\t' => out.push_str("\\t"),
                '\u{8}' => out.push_str("\\b"),
                '\u{c}' => out.push_str("\\f"),
                c if (c as u32) < 0x20 || (c as u32) > 0x7e => {
                    let mut buf = [0u16; 2];
                    for unit in c.encode_utf16(&mut buf) {
                        out.push_str(&format!("\\u{unit:04x}"));
                    }
                }
                c => out.push(c),
            }
        }
        out.push('"');
    }
    fn write(v: &Value, out: &mut String) {
        match v {
            Value::Object(m) => {
                let mut keys: Vec<&String> = m.keys().collect();
                keys.sort();
                out.push('{');
                for (i, k) in keys.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    string(k, out);
                    out.push(':');
                    write(&m[*k], out);
                }
                out.push('}');
            }
            Value::Array(a) => {
                out.push('[');
                for (i, item) in a.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write(item, out);
                }
                out.push(']');
            }
            Value::String(s) => string(s, out),
            other => out.push_str(&other.to_string()),
        }
    }
    let mut out = String::new();
    write(v, &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn output_past_its_cap_is_cut_or_fails_and_is_read_to_its_end() {
        let mut fits: &[u8] = b"0123456789";
        assert_eq!(
            read_pipe(Some(&mut fits), 10, true).await.unwrap(),
            b"0123456789"
        );
        let mut cut: &[u8] = b"0123456789abc";
        assert_eq!(
            read_pipe(Some(&mut cut), 10, false).await.unwrap(),
            b"0123456789"
        );
        assert!(
            cut.is_empty(),
            "the rest is read, so the writer never blocks"
        );
        let mut over: &[u8] = b"0123456789abc";
        assert!(read_pipe(Some(&mut over), 10, true).await.is_err());
        assert!(over.is_empty());
    }

    #[tokio::test]
    async fn a_timed_out_command_takes_its_whole_group_with_it() {
        let mut env = Env::new();
        env.insert("PATH".into(), "/usr/bin:/bin".into());
        let marker =
            std::env::temp_dir().join(format!("tico-gitrun-{}", uuid::Uuid::new_v4().simple()));
        // The child of the shell outlives a plain kill of its parent; the group kill reaches it.
        let script = format!("(sleep 2; touch {}) & sleep 30", marker.display());
        let argv: Vec<String> = vec!["/bin/sh".into(), "-c".into(), script];
        assert!(matches!(
            run(&argv, &env, None, 1).await,
            Err(Fault::Timeout(1))
        ));
        tokio::time::sleep(Duration::from_millis(2500)).await;
        assert!(!marker.exists());
    }

    #[tokio::test]
    async fn a_command_its_caller_gives_up_on_takes_its_whole_group_with_it() {
        let mut env = Env::new();
        env.insert("PATH".into(), "/usr/bin:/bin".into());
        let tag = uuid::Uuid::new_v4().simple().to_string();
        let marker = std::env::temp_dir().join(format!("tico-gitrun-{tag}"));
        let pidfile = std::env::temp_dir().join(format!("tico-gitrun-{tag}.pid"));
        let script = format!(
            "echo $$ > {}; (sleep 2; touch {}) & sleep 30",
            pidfile.display(),
            marker.display()
        );
        let argv: Vec<String> = vec!["/bin/sh".into(), "-c".into(), script];
        // The caller's own deadline drops the command long before its timeout.
        assert!(
            tokio::time::timeout(Duration::from_secs(1), run(&argv, &env, None, 60))
                .await
                .is_err()
        );
        let pgid: i32 = std::fs::read_to_string(&pidfile)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(!RUNNING
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|s| s.contains(&pgid)));
        tokio::time::sleep(Duration::from_millis(2500)).await;
        assert!(!marker.exists());
        let _ = std::fs::remove_file(pidfile);
    }

    #[tokio::test]
    async fn a_timed_out_command_receives_sigterm_before_sigkill_so_it_can_clean_up_locks() {
        let mut env = Env::new();
        env.insert("PATH".into(), "/usr/bin:/bin".into());
        let tag = uuid::Uuid::new_v4().simple().to_string();
        let lock = std::env::temp_dir().join(format!("tico-gitrun-{tag}.lock"));
        let ready = std::env::temp_dir().join(format!("tico-gitrun-{tag}.ready"));
        let script = format!(
            "touch '{lock}'; touch '{ready}'; trap 'rm -f \"{lock}\"; exit 0' TERM; while true; do sleep 0.1; done",
            lock = lock.display(),
            ready = ready.display()
        );
        let argv: Vec<String> = vec!["/bin/sh".into(), "-c".into(), script];
        assert!(matches!(
            run(&argv, &env, None, 1).await,
            Err(Fault::Timeout(1))
        ));
        assert!(ready.exists(), "child never started");
        assert!(
            !lock.exists(),
            "SIGTERM handler did not run before SIGKILL to remove the lock file"
        );
        let _ = std::fs::remove_file(ready);
    }

    #[test]
    fn markers_print_like_pythons_sorted_compact_json() {
        let v = serde_json::json!({"schema": 1, "b": "é", "a": null});
        assert_eq!(compact_sorted(&v), r#"{"a":null,"b":"\u00e9","schema":1}"#);
    }
}
