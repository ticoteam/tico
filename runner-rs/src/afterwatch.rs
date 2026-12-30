//! Background commands a Claude turn left running when it ended on its wait (hosts::claude `end_waiting`). They are
//! watched here until they end, then the bot gets one wake for the turn, carrying each command's exit code and the
//! end of its output (`POST attempts/{aid}/background-done`). One still running at the run's time limit is killed.
//! The list lives in the runner's state directory, so a restarted runner carries on watching.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use crate::redact::Redactor;
use crate::runner::Runner;
use crate::util::{epoch_s, log, text_of};

const EVERY: Duration = Duration::from_secs(10);
/// How much of each command's output the wake carries.
const TAIL_CHARS: usize = 2000;
const FILE: &str = "background.json";
/// How long past the run's time limit an exited command waits for a parent that does not reap it, in seconds.
const UNREAPED_GRACE: f64 = 60.0;

/// One turn's kept commands: `{aid, bot, session, status_file, deadline, secrets, commands: [{task_id, description,
/// command, ci_watch, pid, output_file, kept_at, exit, killed, ended}]}`. `ended` is set once the command is over.
/// `secrets`: the turn held values to hide, so its descriptions and commands are stored already scrubbed and its
/// output is only ever sent through its redactor (withheld once a restart has lost it).
struct Watched {
    turns: Vec<Value>,
    /// Each run's secrets, while this runner still has them (not across a restart).
    redactors: std::collections::HashMap<String, Arc<Redactor>>,
}

fn watched() -> &'static Mutex<Watched> {
    static W: std::sync::OnceLock<Mutex<Watched>> = std::sync::OnceLock::new();
    W.get_or_init(|| {
        Mutex::new(Watched {
            turns: vec![],
            redactors: Default::default(),
        })
    })
}

fn save(dir: &Path, turns: &[Value]) {
    let path = dir.join(FILE);
    if turns.is_empty() {
        let _ = std::fs::remove_file(path);
        return;
    }
    let tmp = dir.join(format!("{FILE}.tmp"));
    if std::fs::write(&tmp, Value::Array(turns.to_vec()).to_string()).is_ok() {
        let _ = std::fs::rename(tmp, path);
    }
}

/// Watch the shells a turn kept (the host's `background_kept` event). `deadline`: the run's time limit, epoch seconds.
pub fn keep(
    dir: &Path,
    aid: &str,
    bot: &str,
    session: &str,
    deadline: f64,
    event: &Value,
    redactor: Option<&Arc<Redactor>>,
) {
    let now = epoch_s();
    let commands: Vec<Value> = event["kept"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|k| {
            let mut c = k.clone();
            c["kept_at"] = json!(now);
            // Stored scrubbed: background.json outlives the turn's redactor.
            if let Some(r) = redactor {
                for field in ["description", "command"] {
                    if let Some(t) = c[field].as_str() {
                        c[field] = json!(r.scrub_text(t));
                    }
                }
            }
            c
        })
        .collect();
    if commands.is_empty() {
        return;
    }
    let mut w = watched().lock().unwrap();
    w.turns.push(json!({"aid": aid, "bot": bot, "session": session, "status_file": event["status_file"], "deadline": deadline, "secrets": redactor.is_some(), "commands": commands}));
    if let Some(r) = redactor {
        w.redactors.insert(aid.into(), r.clone());
    }
    save(dir, &w.turns);
}

/// Whether commands a turn left running are still watched.
pub fn watching() -> bool {
    !watched().lock().unwrap().turns.is_empty()
}

/// One line for a new turn on a session whose earlier turn left commands running, so the model does not start
/// them again. Claude itself says on resuming that they did not finish, which is wrong.
pub fn still_running(bot: &str, session: &str) -> Option<String> {
    let w = watched().lock().unwrap();
    let running: Vec<String> = w
        .turns
        .iter()
        .filter(|t| t["bot"] == bot && t["session"] == session)
        .flat_map(|t| t["commands"].as_array().cloned().unwrap_or_default())
        .filter(|c| c["ended"].is_null())
        .map(|c| {
            format!(
                "\"{}\" (kept since {})",
                text_of(&c["description"]),
                text_of(&crate::util::iso(&c["kept_at"])).replace("+00:00", "Z")
            )
        })
        .collect();
    (!running.is_empty()).then(|| {
        format!(
            "Background commands from an earlier turn are still running: {}. If Claude reports they did not finish, that is wrong: the runner kept them, and you get one message with each exit code and the end of its output when they end. Do not start them again.",
            running.join("; ")
        )
    })
}

/// A kept shell's process, as `poll` finds it.
#[derive(PartialEq)]
enum Shell {
    Runs,
    /// Exited or exiting, and not reaped yet: its exit code is still to come.
    Ending,
    /// Reaped, or the pid belongs to another process now.
    Gone,
}

fn shell(pid: u32, output_file: &str) -> Shell {
    if pid != 0 && holds(pid, output_file) {
        Shell::Runs
    } else if pid != 0 && ending_unreaped(pid) {
        Shell::Ending
    } else {
        Shell::Gone
    }
}

/// `pid` is on its way out or a zombie. A process closes its files before it can be reaped, so `holds` says no for one
/// whose parent has yet to learn its exit code.
fn ending_unreaped(pid: u32) -> bool {
    #[cfg(target_os = "linux")]
    {
        const PF_EXITING: u64 = 0x4;
        let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
            return false;
        };
        // After the command's closing paren: state, ppid, pgrp, session, tty, tpgid, flags.
        let Some((_, rest)) = stat.rsplit_once(')') else {
            return false;
        };
        let mut fields = rest.split_whitespace();
        let state = fields.next().unwrap_or_default();
        let flags: u64 = fields.nth(5).and_then(|f| f.parse().ok()).unwrap_or(0);
        matches!(state, "Z" | "X") || flags & PF_EXITING != 0
    }
    #[cfg(not(target_os = "linux"))]
    {
        // No shell has a reaping parent here (hosts::claude), so there is no exit code to wait for.
        let _ = pid;
        false
    }
}

/// The process `pid` is still the kept shell: alive, and writing to its output file.
fn holds(pid: u32, output_file: &str) -> bool {
    #[cfg(target_os = "linux")]
    {
        std::fs::read_link(format!("/proc/{pid}/fd/1"))
            .is_ok_and(|o| o.display().to_string() == output_file)
    }
    #[cfg(not(target_os = "linux"))]
    {
        crate::hosts::claude::stdout_of(pid).is_some_and(|o| o == output_file)
    }
}

/// The end of a command's output, longer than what is sent: it is masked before `last_chars` cuts it, and a secret cut in
/// half is not one the masker knows.
fn ending(path: &str) -> String {
    use std::io::{Read, Seek, SeekFrom};
    let Ok(mut f) = std::fs::File::open(path) else {
        return String::new();
    };
    let len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let start = len.saturating_sub(8 * TAIL_CHARS as u64);
    let _ = f.seek(SeekFrom::Start(start));
    let mut bytes = vec![];
    let _ = f.read_to_end(&mut bytes);
    // The line this begins part way through may begin inside a secret, and masking may shorten the rest enough to
    // show it. A line longer than what is sent is kept.
    let spare = if start > 0 { bytes.len() / 2 } else { 0 };
    let cut = bytes[..spare].iter().position(|b| *b == b'\n');
    String::from_utf8_lossy(&bytes[cut.map_or(0, |n| n + 1)..]).into_owned()
}

/// The last `TAIL_CHARS` characters of `text`.
fn last_chars(text: &str) -> String {
    let n = text.chars().count();
    text.chars().skip(n.saturating_sub(TAIL_CHARS)).collect()
}

/// Ends a kept command and everything it runs, not just its shell: a suite's runner and workers would run on. That is
/// the shell's process group (Claude starts each background shell as a group leader) and every process under the
/// shell, all found before any is signalled. A job another command started is in neither and is left alone.
fn kill_workload(pid: u32) {
    let parent = crate::hosts::claude::parents();
    let mut tree = vec![pid];
    let mut i = 0;
    while i < tree.len() {
        let at = tree[i];
        tree.extend(parent.iter().filter(|(_, &p)| p == at).map(|(&c, _)| c));
        i += 1;
    }
    // SAFETY: the kept shell, its group and the processes under it, found a moment ago; the shell is not reaped yet.
    unsafe {
        if libc::getpgid(pid as i32) == pid as i32 {
            libc::kill(-(pid as i32), libc::SIGKILL);
        }
        for p in tree {
            libc::kill(p as i32, libc::SIGKILL);
        }
    }
}

/// Moves one turn's commands on; true when every one has ended.
///
/// Its reaping parent records a command's status before it reaps it (crate::reap), so once the process is gone the status
/// is in the file, if it ever will be. The file is therefore read after the process was looked at, never only before.
fn poll(turn: &mut Value, now: f64) -> bool {
    let codes = |file: &Value| {
        file.as_str()
            .map(|p| crate::reap::statuses(Path::new(p)))
            .unwrap_or_default()
    };
    let status_file = turn["status_file"].clone();
    let known = codes(&status_file);
    let deadline = turn["deadline"].as_f64();
    let late = deadline.is_some_and(|d| now >= d);
    let reaped = !status_file.is_null();
    let waits = reaped && !deadline.is_some_and(|d| now >= d + UNREAPED_GRACE);
    let Some(commands) = turn["commands"].as_array_mut() else {
        return true;
    };
    for c in commands.iter_mut().filter(|c| c["ended"].is_null()) {
        let pid = c["pid"].as_u64().unwrap_or(0) as u32;
        #[cfg(test)]
        tests::after_statuses();
        let mut code = known.get(&pid).copied();
        if code.is_none() {
            match shell(pid, &text_of(&c["output_file"])) {
                Shell::Runs => {
                    if late && c["killed"].is_null() {
                        // Its reaping parent has not reaped it, so the pid is still this shell's.
                        kill_workload(pid);
                        c["killed"] = json!(true);
                        if !reaped {
                            c["ended"] = json!(now);
                        }
                    }
                    continue;
                }
                Shell::Ending if waits => continue,
                // Still none: no reaping parent, or the parent went.
                _ => code = codes(&status_file).get(&pid).copied(),
            }
        }
        if let Some(code) = code {
            c["exit"] = json!(code);
        }
        c["ended"] = json!(now);
    }
    commands.iter().all(|c| !c["ended"].is_null())
}

/// Said in place of a command's output when it cannot be scrubbed.
const WITHHELD: &str = "[output withheld: the runner restarted while this command ran, and no longer holds the run's secrets to redact it]";

/// What the wake says about one turn's commands. A turn that held secrets (or one stored before `secrets` was
/// recorded) and whose redactor this runner no longer has, after a restart, gets no output at all: fail closed.
fn report(turn: &Value, redactor: Option<&Arc<Redactor>>) -> Value {
    let blind = redactor.is_none() && turn["secrets"] != false;
    let scrub = |t: &str| {
        redactor
            .map(|r| r.scrub_text(t).into_owned())
            .unwrap_or_else(|| t.to_string())
    };
    let description = |c: &Value| {
        if blind && turn["secrets"].is_null() {
            UNNAMED.to_string()
        } else {
            scrub(&text_of(&c["description"]))
        }
    };
    let output = |c: &Value| {
        if blind {
            WITHHELD.to_string()
        } else {
            last_chars(&scrub(&ending(&text_of(&c["output_file"]))))
        }
    };
    let commands: Vec<Value> = turn["commands"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|c| {
            json!({
                "description": description(c).chars().take(300).collect::<String>(),
                "exit": c["exit"],
                "killed": c["killed"] == true,
                "ci_watch": c["ci_watch"],
                "tail": output(c),
            })
        })
        .collect();
    json!({"commands": commands})
}

async fn tick(runner: &Runner) {
    let dir = runner.state.directory.clone();
    let now = epoch_s();
    // Polling runs `lsof` and `ps` on a Mac, and saving writes a file: on the blocking pool, not an async worker.
    let saving = dir.clone();
    let (done, redactors) = crate::util::off_worker(move || {
        let mut w = watched().lock().unwrap();
        let before = w.turns.clone();
        let mut done = vec![];
        for t in w.turns.iter_mut() {
            if poll(t, now) {
                done.push(t.clone());
            }
        }
        if w.turns != before {
            save(&saving, &w.turns);
        }
        (done, w.redactors.clone())
    })
    .await;
    for turn in done {
        let aid = text_of(&turn["aid"]);
        let body = report(&turn, redactors.get(&aid));
        let sent = runner
            .client
            .post(
                &format!("attempts/{aid}/background-done"),
                &body,
                Some(&format!("background-done:{aid}")),
            )
            .await;
        if let Err(e) = &sent {
            if e.retryable {
                continue; // the next tick tries again
            }
            log(&format!(
                "Tico runner: {}: the wake for background commands of {aid} was refused: {}",
                text_of(&turn["bot"]),
                e.detail
            ));
        }
        let mut w = watched().lock().unwrap();
        w.turns.retain(|t| t["aid"] != turn["aid"]);
        w.redactors.remove(&aid);
        save(&dir, &w.turns);
        if let Some(p) = turn["status_file"].as_str() {
            let _ = std::fs::remove_file(p);
        }
    }
}

/// How many times a late reply's wake is tried, `EVERY` apart, while the hub cannot be reached.
const LATE_TRIES: u32 = 6;

/// The wake for a reply a kept Antigravity process gives after attempt `aid`'s turn ended (hosts::antigravity
/// `between`): `POST attempts/{aid}/late-reply` with its text scrubbed by the turn's redactor, answering whether the bot
/// was woken (None: the hub could not be reached or refused it). Kept processes do not outlive the runner, so it is
/// not stored across a restart as kept commands are.
pub fn late_reply(
    client: crate::client::Client,
    aid: &str,
    bot: &str,
    redactor: Option<Arc<Redactor>>,
) -> crate::hosts::antigravity::Wake {
    let (aid, bot) = (aid.to_string(), bot.to_string());
    Arc::new(move |mut body: Value| {
        let (client, aid, bot) = (client.clone(), aid.clone(), bot.clone());
        if let Some(r) = &redactor {
            body["text"] = json!(r.scrub_text(&text_of(&body["text"])));
            if let Some(asked) = body["asked"].as_array_mut() {
                for a in asked {
                    *a = json!(r.scrub_text(&text_of(a)));
                }
            }
        }
        Box::pin(async move {
            for _ in 0..LATE_TRIES {
                match client
                    .post(
                        &format!("attempts/{aid}/late-reply"),
                        &body,
                        Some(&format!("late-reply:{aid}")),
                    )
                    .await
                {
                    Ok(answer) => return answer["woke"].as_bool(),
                    Err(e) if e.retryable => tokio::time::sleep(EVERY).await,
                    Err(e) => {
                        log(&format!(
                            "Tico runner: {bot}: the wake for Antigravity's late reply of {aid} was refused: {}",
                            e.detail
                        ));
                        return None;
                    }
                }
            }
            None
        })
    })
}

/// Said in place of a description that was stored before descriptions were stored scrubbed.
const UNNAMED: &str = "A background command";

/// Takes up what an earlier runner left in the state directory. Their redactors went with it. A turn stored before
/// `secrets` was recorded may hold raw text, so it is cleaned before anything reads it (the next turn's prompt, the
/// wake): its descriptions become `UNNAMED`, its commands are dropped, and it counts as holding secrets.
fn restore(dir: &Path) {
    let path: PathBuf = dir.join(FILE);
    let Some(mut turns) = std::fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str::<Vec<Value>>(&t).ok())
    else {
        return;
    };
    for t in turns.iter_mut().filter(|t| t["secrets"].is_null()) {
        t["secrets"] = json!(true);
        for c in t["commands"].as_array_mut().into_iter().flatten() {
            c["description"] = json!(UNNAMED);
            if let Some(c) = c.as_object_mut() {
                c.remove("command");
            }
        }
    }
    watched().lock().unwrap().turns.extend(turns);
}

/// Watches until the runner stops, starting with what an earlier runner left in the state directory.
pub async fn run_loop(runner: Arc<Runner>) {
    restore(&runner.state.directory);
    let mut ticker = tokio::time::interval(EVERY);
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    while !runner.stopping() {
        ticker.tick().await;
        tick(&runner).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::process::ExitStatusExt;

    struct WatchGuard {
        _one: std::sync::MutexGuard<'static, ()>,
    }
    impl Drop for WatchGuard {
        fn drop(&mut self) {
            let mut w = watched().lock().unwrap();
            w.turns.clear();
            w.redactors.clear();
        }
    }

    /// Each fixture represents a separate runner. A panic must not leave watches for the next fixture to persist
    /// or deliver to its server, including when it simulates a restart.
    fn serial() -> WatchGuard {
        static S: Mutex<()> = Mutex::new(());
        WatchGuard {
            _one: S.lock().unwrap_or_else(|e| e.into_inner()),
        }
    }

    struct Child(std::process::Child);
    impl std::ops::Deref for Child {
        type Target = std::process::Child;
        fn deref(&self) -> &Self::Target {
            &self.0
        }
    }
    impl std::ops::DerefMut for Child {
        fn deref_mut(&mut self) -> &mut Self::Target {
            &mut self.0
        }
    }
    impl Drop for Child {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    /// Gone, or a zombie no one has reaped yet.
    fn gone(pid: u32) -> bool {
        // SAFETY: signal 0 only checks the pid.
        if unsafe { libc::kill(pid as i32, 0) } != 0 {
            return true;
        }
        #[cfg(target_os = "linux")]
        {
            std::fs::read_to_string(format!("/proc/{pid}/stat")).is_ok_and(|s| {
                s.rsplit_once(')')
                    .is_some_and(|(_, r)| r.trim_start().starts_with('Z'))
            })
        }
        #[cfg(not(target_os = "linux"))]
        {
            std::process::Command::new("ps")
                .args(["-p", &pid.to_string(), "-o", "stat="])
                .output()
                .is_ok_and(|o| {
                    String::from_utf8_lossy(&o.stdout)
                        .trim_start()
                        .starts_with('Z')
                })
        }
    }

    thread_local! {
        /// What a test runs in `poll` once the status file is read and before the command's process is looked at.
        static AFTER_STATUSES: std::cell::RefCell<Option<Box<dyn FnOnce()>>> = const { std::cell::RefCell::new(None) };
    }

    pub(super) fn after_statuses() {
        if let Some(hook) = AFTER_STATUSES.with(|h| h.borrow_mut().take()) {
            hook();
        }
    }

    /// A kept command that has exited with 7 and that nothing has reaped, and its turn.
    fn exited_command(name: &str) -> (PathBuf, Child, Value) {
        let dir = std::env::temp_dir().join(format!("{name}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let out = std::fs::canonicalize(&dir).unwrap().join("s1.output");
        let shell = Child(
            std::process::Command::new("/bin/sh")
                .args(["-c", "exit 7"])
                .stdout(std::fs::File::create(&out).unwrap())
                .spawn()
                .unwrap(),
        );
        let deadline = std::time::Instant::now() + Duration::from_secs(30);
        while !crate::hosts::exited_unreaped(shell.id() as i32) {
            assert!(std::time::Instant::now() < deadline, "the command runs on");
            std::thread::yield_now();
        }
        let turn = json!({"aid": "a5", "deadline": epoch_s() + 3600.0, "status_file": dir.join("status"),
                          "commands": [{"task_id": "s1", "description": "Run the full suite", "pid": shell.id(), "output_file": out}]});
        (dir, shell, turn)
    }

    /// The command has exited and its reaping parent has not run since.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_command_its_parent_has_not_reaped_yet_keeps_its_exit_code() {
        let (dir, mut shell, mut turn) = exited_command("afterwatch-unreaped");
        let over = poll(&mut turn, epoch_s());
        std::fs::write(dir.join("status"), format!("{} 7\n", shell.id())).unwrap();
        shell.wait().unwrap();
        assert!(!over, "ended before its exit code was there: {turn}");
        assert!(poll(&mut turn, epoch_s()));
        assert_eq!(turn["commands"][0]["exit"], 7);
        std::fs::remove_dir_all(dir).ok();
    }

    /// The command is recorded and reaped after the status file was read and before its process is looked at.
    #[test]
    fn a_command_reaped_while_it_is_looked_at_keeps_its_exit_code() {
        let (dir, mut shell, mut turn) = exited_command("afterwatch-between");
        let status = dir.join("status");
        AFTER_STATUSES.with(|h| {
            *h.borrow_mut() = Some(Box::new(move || {
                std::fs::write(&status, format!("{} 7\n", shell.id())).unwrap();
                shell.wait().unwrap();
            }))
        });
        assert!(poll(&mut turn, epoch_s()));
        assert_eq!(turn["commands"][0]["exit"], 7, "{turn}");
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn the_run_limit_ends_a_kept_commands_whole_workload_and_nothing_else() {
        use std::os::unix::process::CommandExt;
        let dir =
            std::env::temp_dir().join(format!("afterwatch-tree-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let dir = std::fs::canonicalize(dir).unwrap();
        let out = dir.join("s1.output");
        // The child writes `ready` only after its worker has started; the parent snapshot then describes the whole
        // workload rather than racing shell startup.
        let ready = dir.join("ready");
        let mut shell = Child(
            std::process::Command::new("sh")
                .arg("-c")
                .arg(format!(
                    "sh -c 'sleep 30 & echo ready > {}; wait; true'; true",
                    ready.display()
                ))
                .stdout(std::fs::File::create(&out).unwrap())
                .process_group(0)
                .spawn()
                .unwrap(),
        );
        // Another command's job, in a group of its own.
        let mut other = Child(
            std::process::Command::new("sleep")
                .arg("30")
                .stdout(std::process::Stdio::null())
                .process_group(0)
                .spawn()
                .unwrap(),
        );
        // A long timeout is only a deadlock guard. Normal progress is driven by the child readiness marker.
        let setup_deadline = std::time::Instant::now() + Duration::from_secs(30);
        while !ready.exists() {
            assert!(
                std::time::Instant::now() < setup_deadline,
                "the suite worker did not start"
            );
            std::thread::yield_now();
        }
        let workload = loop {
            let parent = crate::hosts::claude::parents();
            let under: Vec<u32> = parent
                .iter()
                .filter(|(_, &p)| p == shell.id() || parent.get(&p) == Some(&shell.id()))
                .map(|(&c, _)| c)
                .collect();
            if under.len() >= 2 {
                break under;
            }
            assert!(
                std::time::Instant::now() < setup_deadline,
                "the suite process tree did not appear"
            );
            std::thread::yield_now();
        };
        assert_eq!(workload.len(), 2, "the suite and its worker");
        let mut turn = json!({"aid": "a2", "deadline": epoch_s() - 1.0, "status_file": null,
                              "commands": [{"task_id": "s1", "description": "Run the full suite", "pid": shell.id(), "output_file": out.display().to_string()}]});
        assert!(poll(&mut turn, epoch_s()));
        assert_eq!(shell.wait().unwrap().signal(), Some(libc::SIGKILL));
        let reap_deadline = std::time::Instant::now() + Duration::from_secs(30);
        let mut left = workload.clone();
        while !left.is_empty() {
            left.retain(|p| !gone(*p));
            if left.is_empty() {
                break;
            }
            assert!(
                std::time::Instant::now() < reap_deadline,
                "the killed suite workload did not exit: {left:?}"
            );
            std::thread::yield_now();
        }
        let other_alive = !gone(other.id());
        let _ = other.kill();
        let _ = other.wait();
        std::fs::remove_dir_all(dir).unwrap();
        assert!(
            left.is_empty(),
            "the suite ran on after its shell was killed: {left:?}"
        );
        assert!(other_alive, "another command's job was killed");
        assert_eq!(report(&turn, None)["commands"][0]["killed"], true);
    }

    const MARKER: &str = "SYNTH_SECRET_9f3a";

    /// A runner whose state directory holds one kept, already ended command that printed `MARKER`, its description
    /// naming it too. Keeps it with the turn's redactor, then (`restart`) drops everything held in memory and takes
    /// the list up again from background.json, as a new runner would. Returns each POST the server saw over two ticks.
    async fn deliver(restart: bool) -> Vec<String> {
        let _one = serial();
        let (url, seen) = crate::client::tests::serve(vec![
            (200, r#"{"woke": true}"#),
            (200, r#"{"woke": false}"#),
        ])
        .await;
        let dir = std::env::temp_dir().join(format!(
            "afterwatch-redact-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = crate::config::Config::load(&path).unwrap();
        let mut client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        client.backoff_scale = 0.0;
        let runner = Runner::new(
            config,
            client,
            crate::state::State::open(&dir.join("state")).unwrap(),
        );
        let state = runner.state.directory.clone();
        let out = state.join("s1.output");
        let mut shell = std::process::Command::new("sh")
            .arg("-c")
            .arg(format!("echo 'token={MARKER}'; echo '12 passed'"))
            .stdout(std::fs::File::create(&out).unwrap())
            .spawn()
            .unwrap();
        shell.wait().unwrap();
        let status = state.join("status");
        std::fs::write(&status, format!("{} 0\n", shell.id())).unwrap();
        let aid = format!("a-{}", uuid::Uuid::new_v4().simple());
        let event = json!({"kept": [{"task_id": "s1", "description": format!("Deploy with {MARKER}"), "command": format!("deploy --key {MARKER}"),
                                     "pid": shell.id(), "output_file": out.display().to_string()}], "status_file": status});
        let redactor = Arc::new(Redactor::new(&[MARKER.to_string()]));
        keep(
            &state,
            &aid,
            "acme-afterwatch",
            "task:t9",
            epoch_s() + 3600.0,
            &event,
            Some(&redactor),
        );
        let stored = std::fs::read_to_string(state.join(FILE)).unwrap();
        assert!(
            !stored.contains(MARKER),
            "a granted value was written to the watch list: {stored}"
        );
        if restart {
            {
                let mut w = watched().lock().unwrap();
                w.turns.retain(|t| t["aid"] != aid.as_str());
                w.redactors.remove(&aid);
            }
            restore(&state);
        }
        tick(&runner).await;
        tick(&runner).await;
        assert!(
            !watched()
                .lock()
                .unwrap()
                .turns
                .iter()
                .any(|t| t["aid"] == aid.as_str()),
            "the turn is done with"
        );
        assert!(!state.join(FILE).exists());
        std::fs::remove_dir_all(dir).ok();
        let seen = seen.lock().unwrap().clone();
        seen.into_iter()
            .filter(|r| r.starts_with(&format!("POST /api/v2/attempts/{aid}/background-done")))
            .collect()
    }

    #[tokio::test]
    async fn a_late_reply_goes_to_its_attempts_wake_scrubbed_and_says_whether_the_bot_woke() {
        let (url, seen) = crate::client::tests::serve(vec![(200, r#"{"woke": true}"#)]).await;
        let mut client = crate::client::Client::new(&url, "t", 5, 0).unwrap();
        client.backoff_scale = 0.0;
        let redactor = Arc::new(Redactor::new(&[MARKER.to_string()]));
        let wake = late_reply(client, "a-late", "acme-agy", Some(redactor));
        let woke = wake(json!({"text": format!("Pushed with {MARKER}."), "asked": [format!("Run deploy {MARKER}")]})).await;
        assert_eq!(woke, Some(true));
        let seen = seen.lock().unwrap().clone();
        let sent: Vec<&String> = seen
            .iter()
            .filter(|r| r.starts_with("POST /api/v2/attempts/a-late/late-reply"))
            .collect();
        assert_eq!(sent.len(), 1, "{seen:?}");
        let body = body_of(sent[0]);
        assert!(!body.to_string().contains(MARKER), "{body}");
        assert!(body["text"].as_str().unwrap().starts_with("Pushed with"));
        assert_eq!(body["asked"].as_array().unwrap().len(), 1);
    }

    fn body_of(request: &str) -> Value {
        serde_json::from_str(&request[request.find("\r\n\r\n").unwrap() + 4..]).unwrap()
    }

    #[tokio::test]
    async fn after_a_restart_a_turn_that_held_secrets_gets_one_wake_with_its_output_withheld() {
        let posts = deliver(true).await;
        assert_eq!(posts.len(), 1, "one wake for the turn: {posts:?}");
        assert!(
            !posts[0].contains(MARKER),
            "a granted value reached the server: {}",
            posts[0]
        );
        let c = &body_of(&posts[0])["commands"][0];
        assert_eq!(c["exit"], 0);
        assert_eq!(c["tail"], WITHHELD);
        assert_eq!(
            c["description"],
            format!("Deploy with {}", crate::redact::MASK)
        );
    }

    #[tokio::test]
    async fn without_a_restart_the_output_is_sent_scrubbed() {
        let posts = deliver(false).await;
        assert_eq!(posts.len(), 1, "one wake for the turn: {posts:?}");
        assert!(
            !posts[0].contains(MARKER),
            "a granted value reached the server: {}",
            posts[0]
        );
        let c = &body_of(&posts[0])["commands"][0];
        assert_eq!(c["exit"], 0);
        assert_eq!(
            c["tail"],
            format!("token={}\n12 passed\n", crate::redact::MASK)
        );
        assert_eq!(
            c["description"],
            format!("Deploy with {}", crate::redact::MASK)
        );
    }

    #[test]
    fn a_restored_legacy_watch_names_no_raw_description_in_the_next_turns_prompt() {
        let _one = serial();
        let dir = std::env::temp_dir().join(format!(
            "afterwatch-legacy-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let aid = format!("a-{}", uuid::Uuid::new_v4().simple());
        // Stored by an earlier runner, before `secrets` was recorded: raw description and command, still running.
        let legacy = json!([{"aid": aid, "bot": "acme-legacy", "session": "task:t7", "status_file": null, "deadline": epoch_s() + 3600.0,
                             "commands": [{"task_id": "s1", "description": format!("Deploy with {MARKER}"), "command": format!("deploy --key {MARKER}"),
                                           "pid": 0, "output_file": "/nonexistent", "kept_at": epoch_s()}]}]);
        std::fs::write(dir.join(FILE), legacy.to_string()).unwrap();
        watched().lock().unwrap().redactors.remove(&aid);
        restore(&dir);
        let line = still_running("acme-legacy", "task:t7").expect("the reminder for the next turn");
        let held = watched()
            .lock()
            .unwrap()
            .turns
            .iter()
            .find(|t| t["aid"] == aid.as_str())
            .cloned()
            .unwrap();
        watched()
            .lock()
            .unwrap()
            .turns
            .retain(|t| t["aid"] != aid.as_str());
        std::fs::remove_dir_all(dir).ok();
        assert!(
            !line.contains(MARKER),
            "a raw description reached the prompt: {line}"
        );
        assert!(
            line.contains(&format!("\"{UNNAMED}\"")) && line.contains("Do not start them again"),
            "{line}"
        );
        assert!(!held.to_string().contains(MARKER), "{held}");
        assert_eq!(report(&held, None)["commands"][0]["tail"], WITHHELD);
    }

    #[test]
    fn a_secret_where_a_long_output_is_cut_leaves_no_part_of_it() {
        let dir =
            std::env::temp_dir().join(format!("afterwatch-cut-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let out = dir.join("s1.output");
        let secret = format!("granted-secret-{}-acme", "0123456789".repeat(4));
        let r = Arc::new(Redactor::new(&[secret.to_string()]));
        let turn = json!({"aid": "a4", "secrets": true, "commands": [{"description": "d", "exit": 0, "output_file": out}]});
        let sent = |text: String| {
            std::fs::write(&out, text).unwrap();
            text_of(&report(&turn, Some(&r))["commands"][0]["tail"])
        };
        // The last characters sent begin half way through the secret.
        let rest = TAIL_CHARS - secret.len() / 2;
        let tail = sent(format!("{}{secret}{}", "x".repeat(5000), ".".repeat(rest)));
        assert_eq!(
            tail,
            format!(
                "{}••••{}",
                "x".repeat(TAIL_CHARS - 4 - rest),
                ".".repeat(rest)
            )
        );
        // What is read begins half way through one, and masking leaves less than what may be sent.
        let line = format!("{secret}\n");
        let lines = 8 * TAIL_CHARS / line.len();
        assert!(lines * "••••\n".chars().count() < TAIL_CHARS);
        assert_ne!(8 * TAIL_CHARS % line.len(), 0);
        assert_eq!(sent(line.repeat(lines * 2)), "••••\n".repeat(lines));
        // One long line is not left out for the break that ends it.
        let long = format!("{}\n", "y".repeat(10 * TAIL_CHARS));
        assert_eq!(sent(long).len(), TAIL_CHARS);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_turn_stored_before_secrets_were_recorded_says_nothing_it_cannot_scrub() {
        let turn = json!({"aid": "a3", "commands": [{"description": format!("Deploy with {MARKER}"), "exit": 0, "output_file": "/nonexistent"}]});
        let sent = report(&turn, None);
        assert!(!sent.to_string().contains(MARKER), "{sent}");
        assert_eq!(sent["commands"][0]["tail"], WITHHELD);
    }
}
