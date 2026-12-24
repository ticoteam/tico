//! The commands agents run on their Pool (backend/compute_jobs.py). Each heartbeat answer names every job this computer
//! should be running (`Jobs::take`); a job's own task then reads it, runs it, reports its log and its end, and
//! deletes its folder.
//!
//! - A job runs as the bot user, below turns in priority, in a folder of its own that is also its $HOME. Its
//!   environment holds no Tico token and no granted credential.
//! - It ends at its time limit, when it holds more memory than it asked for, or when this computer's disk is nearly
//!   full: it shares the computer with turns.
//! - One that cannot reach the hub for CUT_OFF is stopped with its folder kept: the hub gives it to another computer
//!   soon after. If it is still this computer's once the hub answers, it starts again there.
//! - A runner that starts again stops what the last one left running and runs the command again in the same folder, so
//!   a command that saves its progress there goes on from it. Jobs hold back neither a restart nor an update.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime};

use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde_json::{json, Value};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
use tokio::sync::Notify;
use tokio::time::Instant;

use crate::client::{ApiError, Client};
use crate::turn_sweep::{Tracking, Turn, MARK_ENV};
use crate::util::log;
use crate::wire::{decode, ComputeAnswer, ComputeJob, ListedJob};

pub const CAPABILITY: &str = "compute_jobs_v1";
/// Only on Linux. macOS hides the environment of its own programs, /bin/sh among them, so a runner that starts again
/// there could not find and stop what the last one left running.
pub const RUNS_HERE: bool = cfg!(target_os = "linux");
/// How often a job's memory, time and the disk are looked at.
const TICK: Duration = Duration::from_secs(5);
const LOG_EVERY: Duration = Duration::from_secs(60);
/// How long a job goes on without an answer from the hub: less than the hub's GONE_SECONDS, after which it may run on
/// another computer.
const CUT_OFF: Duration = Duration::from_secs(25 * 60);
/// How long a folder that could not be deleted waits for the next try.
const CLEAR_AGAIN: Duration = Duration::from_secs(600);
const LOG_BYTES: usize = 16_000;
const OUTPUT_BYTES: usize = 10_000_000;
/// The free disk a job stops at: the critical mark of backend/cloud_machines.py.
const FREE_BYTES: u64 = 8 << 30;
const FREE_PERCENT: u64 = 8;
const GB: f64 = (1u64 << 30) as f64;

/// The files are unpacked beside the work folder and moved in whole, so a folder that exists is always complete.
const UNPACK: &str = r#"mkdir -p "$1/out" "$1/tmp" && { [ -d "$1/work" ] || {
rm -rf "$1/new" && mkdir "$1/new" && { [ "$2" = 0 ] || tar -xzf - -C "$1/new"; } && mv "$1/new" "$1/work"; }; }"#;
const PACK: &str = r#"[ -z "$(ls -A "$1/out")" ] || exec tar -czf - -C "$1/out" ."#;
/// Linux takes the job before a turn when memory runs out.
const RUN: &str =
    r#"echo 900 2>/dev/null >/proc/self/oom_score_adj; exec nice -n 10 /bin/sh -c "$1""#;

#[derive(Default)]
pub struct Jobs {
    /// The jobs this process holds, each with what stops it.
    held: Mutex<HashMap<String, Arc<Notify>>>,
}

/// How a job ended, before it is told to the hub.
struct End {
    state: &'static str,
    exit_code: Option<i32>,
    reason: String,
}

impl End {
    fn failed(reason: impl Into<String>) -> End {
        End {
            state: "failed",
            exit_code: None,
            reason: reason.into(),
        }
    }

    fn stopped() -> End {
        End {
            state: "stopped",
            exit_code: None,
            reason: "Stopped".into(),
        }
    }

    fn of(status: std::process::ExitStatus) -> End {
        use std::os::unix::process::ExitStatusExt;
        match (status.code(), status.signal()) {
            (Some(0), _) => End {
                state: "done",
                exit_code: Some(0),
                reason: String::new(),
            },
            (code, signal) => End {
                state: "failed",
                exit_code: code,
                reason: match signal {
                    Some(n) => format!("Ended by signal {n}"),
                    None => format!("Exit code {}", code.unwrap_or(-1)),
                },
            },
        }
    }
}

impl Jobs {
    pub fn busy(&self) -> bool {
        !self.held.lock().unwrap().is_empty()
    }

    /// Run what the hub lists and is not running yet, and stop what it lists no more or asks to stop. Call it with
    /// each heartbeat's list in turn: an older list would stop a newer job.
    pub fn take(self: &Arc<Self>, client: &Client, state_dir: &Path, listed: Vec<ListedJob>) {
        let root = crate::isolation::bot_state(state_dir).join("jobs");
        let mut held = self.held.lock().unwrap();
        for id in left_behind(&root, &listed) {
            if held.contains_key(&id) {
                continue;
            }
            held.insert(id.clone(), Arc::default());
            let (jobs, folder) = (self.clone(), root.join(&id));
            tokio::spawn(async move {
                if !clear(folder, id.clone()).await {
                    tokio::time::sleep(CLEAR_AGAIN).await;
                }
                jobs.held.lock().unwrap().remove(&id);
            });
        }
        for (id, stop) in held.iter() {
            if !listed.iter().any(|j| j.id == *id && !j.stop) {
                stop.notify_one();
            }
        }
        for job in listed {
            // The id names a folder here.
            if uuid::Uuid::parse_str(&job.id).is_err() || held.contains_key(&job.id) {
                continue;
            }
            let stop = Arc::new(Notify::new());
            if job.stop {
                stop.notify_one();
            }
            held.insert(job.id.clone(), stop.clone());
            let (jobs, client, root) = (self.clone(), client.clone(), root.clone());
            tokio::spawn(async move {
                if let Err(e) = run(&client, &root, &job.id, &stop).await {
                    log(&format!("job[{}]: {} {}", job.id, e.code, e.detail));
                }
                jobs.held.lock().unwrap().remove(&job.id);
            });
        }
    }
}

/// The folders of jobs that are not this computer's, or no longer.
fn left_behind(root: &Path, listed: &[ListedJob]) -> Vec<String> {
    std::fs::read_dir(root)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|name| uuid::Uuid::parse_str(name).is_ok())
        .filter(|name| !listed.iter().any(|j| j.id == *name))
        .collect()
}

/// Stop every process of a job, those that left its process group included.
async fn end_processes(id: &str, tracking: Option<Arc<Mutex<Tracking>>>) {
    let turn = Turn {
        mark: id.into(),
        tracking: Some(tracking.unwrap_or_default()),
        ..Turn::default()
    };
    let _ = crate::turn_sweep::finish(turn, &format!("job[{id}]"), None).await;
}

/// Stop what is left of a job and delete its folder; whether it is gone.
async fn clear(folder: PathBuf, id: String) -> bool {
    end_processes(&id, None).await;
    // Both as the bot user: the folder holds whatever the command put there. The first is for folders the command made
    // read-only, which not even their owner can empty.
    let _ = crate::isolation::command("chmod")
        .args(["-R", "u+rwX"])
        .arg(&folder)
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;
    let done = crate::isolation::command("rm")
        .arg("-rf")
        .arg(&folder)
        .stdin(Stdio::null())
        .status()
        .await;
    let gone = matches!(done, Ok(status) if status.success());
    if !gone {
        log(&format!("job[{id}]: its folder could not be deleted"));
    }
    gone
}

/// One job, from reading it to deleting its folder. An error leaves it to the next heartbeat's list.
async fn run(client: &Client, root: &Path, id: &str, stop: &Notify) -> Result<(), ApiError> {
    let path = format!("runners/compute/{id}");
    let folder = root.join(id);
    let job: ComputeJob = match client.get(&path).await {
        Ok(v) => decode(v)?,
        Err(e) if e.status == 404 => {
            clear(folder, id.into()).await;
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    end_processes(id, None).await;
    let tail = Arc::new(Mutex::new(Vec::new()));
    let end = match prepare(root, &folder, &job.files_base64).await {
        Err(reason) => End::failed(reason),
        Ok(()) => {
            if goes_on(client, &path, json!({"state": "running", "starting": true})).await? {
                match watch(client, &path, &folder, &job, stop, &tail).await {
                    Some(end) => end,
                    None => {
                        log(&format!("job[{id}]: stopped, the hub did not answer"));
                        return Ok(());
                    }
                }
            } else {
                End::stopped()
            }
        }
    };
    let (output, end) = match pack(&folder).await {
        Ok(output) => (output, end),
        Err(why) => (Vec::new(), noted(end, &why)),
    };
    report_end(client, &path, &end, &text(&tail), &output).await;
    clear(folder, id.into()).await;
    Ok(())
}

/// Tell the hub the job is running, and hear whether it should be: not once it was stopped or is no longer this
/// computer's.
async fn goes_on(client: &Client, path: &str, body: Value) -> Result<bool, ApiError> {
    match client.post(path, &body, None).await {
        Ok(v) => Ok(!decode::<ComputeAnswer>(v)?.stop),
        Err(e) if e.status == 404 => Ok(false),
        Err(e) => Err(e),
    }
}

fn noted(mut end: End, why: &str) -> End {
    if !end.reason.is_empty() {
        end.reason.push_str(". ");
    }
    end.reason.push_str(why);
    end
}

/// Tell the hub the job ended, for as long as it takes: until then the hub counts it as running here. A hub that
/// refuses the report for good, or no longer has the job here, is not asked again.
async fn report_end(client: &Client, path: &str, end: &End, log_text: &str, output: &[u8]) {
    let body = json!({
        "state": end.state,
        "exit_code": end.exit_code,
        "reason": end.reason.chars().take(300).collect::<String>(),
        "log": log_text,
        "output_base64": STANDARD.encode(output),
    });
    let key = uuid::Uuid::new_v4().to_string();
    while let Err(e) = client.post(path, &body, Some(&key)).await {
        if !e.retryable && (400..500).contains(&e.status) {
            log(&format!("{path}: its end was refused: {}", e.detail));
            return;
        }
        tokio::time::sleep(LOG_EVERY).await;
    }
}

/// The job's folder with its files in it. One that is there from an earlier start is kept as it is.
async fn prepare(root: &Path, folder: &Path, files: &str) -> Result<(), String> {
    let files = STANDARD
        .decode(files)
        .map_err(|_| "Its files could not be read".to_string())?;
    crate::isolation::mkdir(root, 0o700).map_err(|e| format!("No folder for it: {e}"))?;
    let mut child = crate::isolation::command("/bin/sh")
        .args(["-c", UNPACK, "sh"])
        .arg(folder)
        .arg(if files.is_empty() { "0" } else { "1" })
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| format!("No folder for it: {e}"))?;
    let mut stdin = child.stdin.take().expect("piped stdin");
    // A folder that is already there reads nothing: the closed pipe is no failure.
    let write = async move {
        let _ = stdin.write_all(&files).await;
    };
    let (_, done) = tokio::join!(write, child.wait_with_output());
    let done = done.map_err(|e| e.to_string())?;
    if done.status.success() {
        return Ok(());
    }
    let said = String::from_utf8_lossy(&done.stderr);
    Err(format!(
        "Its files could not be unpacked: {}",
        said.lines().next().unwrap_or("tar failed")
    ))
}

/// What the command left in $OUT, as a tar.gz; empty for nothing.
async fn pack(folder: &Path) -> Result<Vec<u8>, String> {
    let mut child = crate::isolation::command("/bin/sh")
        .args(["-c", PACK, "sh"])
        .arg(folder)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| format!("$OUT could not be read: {e}"))?;
    let mut data = Vec::new();
    let stdout = child.stdout.take().expect("piped stdout");
    let read = stdout
        .take(OUTPUT_BYTES as u64 + 1)
        .read_to_end(&mut data)
        .await;
    if data.len() > OUTPUT_BYTES {
        return Err("The files in $OUT are over 10 MB, so they were not kept".into());
    }
    match (read, child.wait().await) {
        (Ok(_), Ok(status)) if status.success() => Ok(data),
        _ => Err("The files in $OUT could not be read".into()),
    }
}

/// Keep the end of what the command prints.
async fn keep_tail(mut from: impl AsyncRead + Unpin, tail: Arc<Mutex<Vec<u8>>>) {
    let mut buf = vec![0u8; 8192];
    while let Ok(n @ 1..) = from.read(&mut buf).await {
        let mut tail = tail.lock().unwrap();
        tail.extend_from_slice(&buf[..n]);
        let over = tail.len().saturating_sub(LOG_BYTES);
        tail.drain(..over);
    }
}

fn text(tail: &Mutex<Vec<u8>>) -> String {
    String::from_utf8_lossy(&tail.lock().unwrap()).replace('\0', "")
}

fn command(folder: &Path, job: &ComputeJob) -> tokio::process::Command {
    let work = folder.join("work");
    let mut cmd = crate::isolation::command("/bin/sh");
    cmd.args(["-c", RUN, "sh", &job.command])
        .current_dir(&work)
        .env_clear()
        .env("HOME", &work)
        .env("TMPDIR", folder.join("tmp"))
        .env("OUT", folder.join("out"))
        .env("TICO_JOB_ID", &job.id)
        .env(MARK_ENV, &job.id)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    // A session of its own: what the sweep finds by session is then the job's, never the runner's other processes.
    crate::hosts::new_group(&mut cmd);
    // DOCKER_HOST: the Docker the runner says works here (readiness_extra.rs) is then the one the job reaches.
    for name in ["PATH", "LANG", "TZ", "DOCKER_HOST"] {
        if let Some(value) = std::env::var_os(name) {
            cmd.env(name, value);
        }
    }
    cmd
}

/// Why a job must end now, from what it holds and what the disk (total, free) has left.
fn over(job: &ComputeJob, ran: Duration, memory: u64, disk: Option<(u64, u64)>) -> Option<String> {
    if ran.as_secs_f64() >= job.hours * 3600.0 {
        return Some(format!("It reached its limit of {} hours", job.hours));
    }
    if memory as f64 > job.memory_gb * GB {
        return Some(format!(
            "It used {:.1} GB of memory and asked for {}; ask for more with --memory",
            memory as f64 / GB,
            job.memory_gb
        ));
    }
    // The hub starts a job that ended for this elsewhere: it knows it by these words (backend/compute_jobs.py).
    disk.filter(|&(total, free)| free < FREE_BYTES || free < total / 100 * FREE_PERCENT)
        .map(|_| "Its computer ran short of disk space".into())
}

/// Run the command to its end, or end it. None: the hub has not answered for CUT_OFF, so the job may be another
/// computer's by now.
async fn watch(
    client: &Client,
    path: &str,
    folder: &Path,
    job: &ComputeJob,
    stop: &Notify,
    tail: &Arc<Mutex<Vec<u8>>>,
) -> Option<End> {
    let mut child = match command(folder, job).spawn() {
        Ok(child) => child,
        Err(e) => return Some(End::failed(format!("It could not start: {e}"))),
    };
    let began = Instant::now();
    let tracking = child.id().map(Tracking::new);
    let mut readers = tokio::task::JoinSet::new();
    readers.spawn(keep_tail(
        child.stdout.take().expect("piped stdout"),
        tail.clone(),
    ));
    readers.spawn(keep_tail(
        child.stderr.take().expect("piped stderr"),
        tail.clone(),
    ));
    let mut tick = tokio::time::interval(TICK);
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let (mut told, mut heard) = (began, began);
    let mut awake = SystemTime::now();
    let end = loop {
        tokio::select! {
            status = child.wait() => break Some(match status {
                Ok(status) => End::of(status),
                Err(e) => End::failed(e.to_string()),
            }),
            _ = stop.notified() => break Some(End::stopped()),
            _ = tick.tick() => {}
        }
        // A computer that slept is as good as cut off, and `Instant` does not count its sleep.
        if awake.elapsed().is_ok_and(|gap| gap >= CUT_OFF) {
            break None;
        }
        awake = SystemTime::now();
        let (tracked, at) = (tracking.clone(), folder.to_path_buf());
        let (memory, disk) = crate::util::off_worker(move || {
            (
                tracked.map_or(0, |t| Tracking::memory(&t)),
                crate::readiness::disk_usage(&at),
            )
        })
        .await;
        if let Some(why) = over(job, began.elapsed(), memory, disk) {
            break Some(End::failed(why));
        }
        if told.elapsed() < LOG_EVERY {
            continue;
        }
        told = Instant::now();
        // Sent with nothing new to say too: the answer is how this computer knows the job is still its own.
        match goes_on(client, path, json!({"state": "running", "log": text(tail)})).await {
            Ok(true) => heard = Instant::now(),
            Ok(false) => break Some(End::stopped()),
            Err(_) if heard.elapsed() >= CUT_OFF => break None,
            Err(_) => {}
        }
    };
    end_processes(&job.id, tracking).await;
    // Nothing of the job is left to hold the pipes, so what it printed last is all there; a process that could not be
    // stopped does not hold up the end.
    let _ =
        tokio::time::timeout(TICK, async { while readers.join_next().await.is_some() {} }).await;
    end
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::client::tests::serve;

    const ID: &str = "11111111-1111-4111-8111-111111111111";

    struct Folder(PathBuf);

    impl Folder {
        fn new() -> Folder {
            let dir = std::env::temp_dir().join(format!("jobs-{}", uuid::Uuid::new_v4().simple()));
            std::fs::create_dir_all(&dir).unwrap();
            Folder(std::fs::canonicalize(dir).unwrap())
        }
    }

    impl Drop for Folder {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// Each with an id of its own: a job's end stops every process that carries its id, and tests run side by side.
    fn job(command: &str) -> ComputeJob {
        serde_json::from_value(json!({
            "id": uuid::Uuid::new_v4().to_string(), "command": command, "memory_gb": 1.0, "hours": 1.0,
            "files_base64": "",
        }))
        .unwrap()
    }

    fn body(request: &str) -> Value {
        serde_json::from_str(request.split_once("\r\n\r\n").unwrap().1).unwrap()
    }

    fn answer(command: &str) -> &'static str {
        let job = json!({"id": ID, "command": command, "memory_gb": 1.0, "hours": 1.0, "files_base64": ""});
        Box::leak(job.to_string().into_boxed_str())
    }

    #[tokio::test]
    async fn a_job_runs_in_its_folder_with_a_bare_environment_and_reports_its_log_files_and_end() {
        let dir = Folder::new();
        let (url, seen) = serve(vec![
            (200, answer("echo hello > $OUT/result; pwd; env; exit 3")),
            (200, r#"{"stop": false}"#),
            (200, r#"{"stop": true}"#),
        ])
        .await;
        let client = Client::new(&url, "SYNTH_TOKEN_1", 5, 0).unwrap();
        run(&client, &dir.0, ID, &Notify::new()).await.unwrap();
        let seen = seen.lock().unwrap().clone();
        assert_eq!(
            body(&seen[1]),
            json!({"state": "running", "starting": true})
        );
        let end = body(&seen[2]);
        assert_eq!(
            (&end["state"], &end["exit_code"]),
            (&json!("failed"), &json!(3))
        );
        let printed = end["log"].as_str().unwrap();
        let work = dir.0.join(ID).join("work");
        assert!(printed.starts_with(&work.display().to_string()));
        assert!(printed.contains(&format!("HOME={}", work.display())));
        assert!(!printed.contains("SYNTH_TOKEN_1") && !printed.contains("CARGO"));
        let files = STANDARD
            .decode(end["output_base64"].as_str().unwrap())
            .unwrap();
        assert!(!files.is_empty());
        assert!(!dir.0.join(ID).exists(), "its folder goes with it");
    }

    #[tokio::test]
    async fn a_second_start_finds_the_folder_as_the_first_left_it() {
        let dir = Folder::new();
        let folder = dir.0.join(ID);
        prepare(&dir.0, &folder, "").await.unwrap();
        std::fs::write(folder.join("work/progress"), "7").unwrap();
        prepare(&dir.0, &folder, "").await.unwrap();
        assert_eq!(
            std::fs::read_to_string(folder.join("work/progress")).unwrap(),
            "7"
        );
        let refused = prepare(&dir.0, &dir.0.join("other"), &STANDARD.encode("not a tar")).await;
        assert!(refused.unwrap_err().contains("unpacked"));
    }

    #[tokio::test]
    async fn a_stop_ends_every_process_of_the_job() {
        let dir = Folder::new();
        let job = job("sleep 900 & echo $!; wait");
        let folder = dir.0.join(&job.id);
        prepare(&dir.0, &folder, "").await.unwrap();
        let client = Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        let tail = Arc::new(Mutex::new(Vec::new()));
        let stop = Notify::new();
        let stopping = async {
            while !text(&tail).contains('\n') {
                tokio::task::yield_now().await;
            }
            stop.notify_one();
        };
        let (end, ()) = tokio::join!(watch(&client, "x", &folder, &job, &stop, &tail), stopping);
        assert_eq!(end.unwrap().state, "stopped");
        let child: i32 = text(&tail).trim().parse().unwrap();
        // SAFETY: signal 0 only asks whether the process this test started is there.
        assert_ne!(unsafe { libc::kill(child, 0) }, 0, "its child went on");
    }

    #[tokio::test]
    async fn the_runners_other_processes_are_not_the_jobs() {
        let dir = Folder::new();
        let job = job("exit 0");
        let folder = dir.0.join(&job.id);
        prepare(&dir.0, &folder, "").await.unwrap();
        // As a turn's helper starts: in this process's session, with no mark.
        let mut other = tokio::process::Command::new("sleep")
            .arg("900")
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let client = Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        let (tail, stop) = (Arc::default(), Notify::new());
        let end = watch(&client, "x", &folder, &job, &stop, &tail).await;
        assert_eq!(end.unwrap().state, "done");
        assert!(other.try_wait().unwrap().is_none(), "it was stopped too");
        let mut leader = command(&folder, &job).spawn().unwrap();
        let pid = leader.id().unwrap() as i32;
        // SAFETY: getsid only reads the session of a process this test started.
        assert_ne!(unsafe { libc::getsid(pid) }, unsafe { libc::getsid(0) });
        leader.kill().await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn a_job_whose_hub_is_silent_stops_and_keeps_its_folder() {
        let dir = Folder::new();
        let job = job("sleep 900");
        let folder = dir.0.join(&job.id);
        prepare(&dir.0, &folder, "").await.unwrap();
        let client = Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        let (tail, stop, began) = (Arc::default(), Notify::new(), Instant::now());
        let end = watch(&client, "x", &folder, &job, &stop, &tail).await;
        assert_eq!(end.map(|e| e.reason), None);
        assert!(began.elapsed() >= CUT_OFF);
        assert!(folder.join("work").is_dir());
    }

    #[tokio::test]
    async fn a_folder_its_command_locked_is_deleted_and_one_never_made_counts_as_gone() {
        let dir = Folder::new();
        let id = uuid::Uuid::new_v4().to_string();
        let folder = dir.0.join(&id);
        prepare(&dir.0, &folder, "").await.unwrap();
        std::fs::write(folder.join("work/kept"), "x").unwrap();
        let locked = std::os::unix::fs::PermissionsExt::from_mode(0o500);
        std::fs::set_permissions(folder.join("work"), locked).unwrap();
        assert!(clear(folder.clone(), id.clone()).await && !folder.exists());
        assert!(clear(folder, id).await);
    }

    #[test]
    fn a_job_ends_at_what_it_asked_for_and_before_the_disk_is_full() {
        let job = job("true");
        let (minute, roomy) = (Duration::from_secs(60), Some((100 << 30, 50 << 30)));
        assert_eq!(over(&job, minute, 1 << 30, roomy), None);
        assert!(over(&job, Duration::from_secs(3600), 0, roomy)
            .unwrap()
            .contains("hours"));
        assert!(over(&job, minute, 2 << 30, roomy)
            .unwrap()
            .contains("--memory"));
        assert!(over(&job, minute, 0, Some((100 << 30, 7 << 30)))
            .unwrap()
            .contains("disk"));
    }

    #[test]
    fn only_folders_of_jobs_that_moved_on_are_left_behind() {
        let dir = Folder::new();
        let gone = "22222222-2222-4222-8222-222222222222";
        for name in [ID, gone, "notes"] {
            std::fs::create_dir(dir.0.join(name)).unwrap();
        }
        let listed = [ListedJob {
            id: ID.into(),
            stop: false,
        }];
        assert_eq!(left_behind(&dir.0, &listed), [gone]);
    }

    #[tokio::test]
    async fn the_log_keeps_the_end_of_what_was_printed() {
        let tail = Arc::new(Mutex::new(Vec::new()));
        let printed = format!("{}last", "x".repeat(LOG_BYTES * 2));
        keep_tail(printed.as_bytes(), tail.clone()).await;
        assert_eq!(text(&tail).len(), LOG_BYTES);
        assert!(text(&tail).ends_with("xlast"));
    }
}
