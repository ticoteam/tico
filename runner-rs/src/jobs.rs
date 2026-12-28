//! The commands agents run on their Pool (backend/compute_jobs.py). Each heartbeat answer names every job this computer
//! should be running (`Jobs::take`); a job's own task then reads it, runs it, reports its log and its end, and
//! deletes its folder.
//!
//! - A job runs as the bot user, below turns in priority, in a folder of its own that is also its $HOME. Its
//!   environment holds no Tico token and no granted credential.
//! - Where turns and jobs share a memory limit (crate::turn_limits), it runs in a scope of its own under it. One that was
//!   placed here because it is kept apart, or for Docker, does not start without that scope (crate::job_probes).
//! - It ends at its time limit or when it holds more memory than it asked for. When this computer's disk is nearly full,
//!   one job ends for it (`offender`), and the next only if the disk is still short once that one is gone.
//! - One that cannot reach the hub for CUT_OFF is stopped: the hub counts it as lost soon after.
//! - `assigned_at` names one assignment of a job. What is known of it is kept on disk (`Kept`): that the command may have
//!   begun, then how it ended, until the hub took that. A runner that starts again sends a kept end once more and never
//!   runs that command again. One cut off without an end is reported as such (`runner_restart`) once all it left is
//!   stopped, and the hub decides: a `restartable` job comes back as a new assignment, any other has ended.
//! - A restart or an update waits for a running job that is not `restartable`, for at most the hours it asked for, and
//!   turns go on starting meanwhile (`close`).
//! - A hub from before assignments sends no `assigned_at`: its jobs hold nothing back and run again in the same folder.

use std::collections::HashMap;
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime};

use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
use tokio::sync::Notify;
use tokio::time::Instant;

use crate::client::{ApiError, Client};
use crate::job_repo::Miss;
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
/// How long measuring one job's folder may take.
const MEASURE: Duration = Duration::from_secs(120);
const LOG_BYTES: usize = 16_000;
const OUTPUT_BYTES: usize = 10_000_000;
/// The free disk a job stops at: the critical mark of backend/cloud_machines.py.
const FREE_BYTES: u64 = 8 << 30;
const FREE_PERCENT: u64 = 8;
const GB: f64 = (1u64 << 30) as f64;

/// The files are unpacked beside the work folder and moved in whole, so a folder that exists is always complete.
/// `$3` is 1 when `new` already holds the job's checkout (crate::job_repo).
const UNPACK: &str = r#"mkdir -p "$1/out" "$1/tmp" && { [ -d "$1/work" ] || {
{ [ "$3" = 1 ] || { rm -rf "$1/new" && mkdir "$1/new"; }; } && { [ "$2" = 0 ] || tar -xzf - -C "$1/new"; } && mv "$1/new" "$1/work"; }; }"#;
const PACK: &str = r#"[ -z "$(ls -A "$1/out")" ] || exec tar -czf - -C "$1/out" ."#;
/// Linux takes the job before a turn when memory runs out.
const RUN: &str =
    r#"echo 900 2>/dev/null >/proc/self/oom_score_adj; exec nice -n 10 /bin/sh -c "$1""#;

#[derive(Default)]
pub struct Jobs {
    inner: Mutex<Inner>,
    /// Held by the one job that measures the folders to choose which ends for the disk.
    choosing: tokio::sync::Mutex<()>,
}

#[derive(Default)]
struct Inner {
    /// The jobs this process holds.
    held: HashMap<String, Held>,
    /// This computer is about to restart: nothing starts that a restart would have to wait for.
    closing: bool,
    #[cfg(test)]
    closed: u32,
    /// The job that ends to free the disk, and why it does, until it is gone.
    victim: Option<(String, &'static str)>,
}

#[derive(Clone, Default)]
struct Held {
    stop: Arc<Notify>,
    /// The assignment it works on, once the hub said which.
    assigned_at: Option<String>,
    /// A restart waits for it: its command may be running, and may not run twice.
    holds_restart: bool,
    /// It uses Docker, or what it left there is not counted yet.
    docker: bool,
    /// Its command runs in this folder.
    running: Option<Running>,
}

#[derive(Clone)]
struct Running {
    folder: PathBuf,
    disk_gb: Option<f64>,
    docker: bool,
}

/// A held job's place, given back however its task ends.
struct Place(Arc<Jobs>, String);

impl Drop for Place {
    fn drop(&mut self) {
        let mut inner = self.0.inner.lock().unwrap();
        inner.held.remove(&self.1);
        if inner.victim.as_ref().is_some_and(|(id, _)| *id == self.1) {
            inner.victim = None;
        }
    }
}

/// What outlives this process of one assignment whose command may have begun.
#[derive(Deserialize, Serialize)]
struct Kept {
    assigned_at: String,
    end: Option<Receipt>,
}

/// How the command ended, as the hub is told, under the same key each time.
#[derive(Clone, Deserialize, Serialize)]
struct Receipt {
    key: String,
    body: Value,
}

impl Kept {
    fn file(state: &Path, id: &str) -> PathBuf {
        records(state).join(format!("{id}.json"))
    }

    fn read(state: &Path, id: &str) -> Option<Kept> {
        serde_json::from_slice(&std::fs::read(Self::file(state, id)).ok()?).ok()
    }

    fn save(&self, state: &Path, id: &str) -> std::io::Result<()> {
        std::fs::create_dir_all(records(state))?;
        crate::job_probes::save(&Self::file(state, id), &serde_json::to_vec(self)?)
    }

    fn forget(state: &Path, id: &str) {
        let _ = std::fs::remove_file(Self::file(state, id));
    }
}

/// Only the runner reads this folder where bots run as another user.
fn records(state: &Path) -> PathBuf {
    state.join("compute-jobs")
}

const CHECKOUT: &str = ".checkout";

/// Where the repository of job `id` is fetched, before the job's user gets its files.
fn checkout(state: &Path, id: &str) -> PathBuf {
    records(state).join(format!("{id}{CHECKOUT}"))
}

/// The same key for the same word about the same assignment, so the hub counts it once however often it is sent.
fn key(what: &str, id: &str, assigned_at: &str) -> String {
    let digest = crate::gitrun::sha256_hex(format!("{what} {id} {assigned_at}").as_bytes());
    uuid::Uuid::parse_str(&digest[..32]).map_or(digest, |u| u.to_string())
}

/// What one job's task works with.
struct Here {
    jobs: Arc<Jobs>,
    client: Client,
    /// The folder of the job folders, the bot user's.
    root: PathBuf,
    /// The runner's own state.
    state: PathBuf,
    /// Where its jobs find Docker.
    computer: crate::job_probes::Computer,
    /// `keeping`, but for a test: a computer that runs those may have no slice to keep a job in.
    keep: fn(&ComputeJob) -> Result<Keeping, End>,
}

/// How a job ended, before it is told to the hub.
struct End {
    state: &'static str,
    exit_code: Option<i32>,
    reason: String,
    /// Why the runner itself ended it, when the hub may start it again for that.
    kind: Option<&'static str>,
}

impl End {
    fn failed(reason: impl Into<String>) -> End {
        End {
            state: "failed",
            exit_code: None,
            kind: None,
            reason: reason.into(),
        }
    }

    fn cut(kind: &'static str, reason: &str) -> End {
        End {
            kind: Some(kind),
            ..End::failed(reason)
        }
    }

    fn stopped() -> End {
        End {
            state: "stopped",
            exit_code: None,
            kind: None,
            reason: "Stopped".into(),
        }
    }

    fn of(status: std::process::ExitStatus) -> End {
        use std::os::unix::process::ExitStatusExt;
        match (status.code(), status.signal()) {
            (Some(0), _) => End {
                state: "done",
                exit_code: Some(0),
                kind: None,
                reason: String::new(),
            },
            (code, signal) => End {
                state: "failed",
                exit_code: code,
                kind: None,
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
        !self.inner.lock().unwrap().held.is_empty()
    }

    /// Say whether this computer is about to restart, and hear whether a job holds that back. One step: once it is
    /// closing and nothing holds it, no job starts that would.
    pub fn close(&self, closing: bool) -> bool {
        let mut inner = self.inner.lock().unwrap();
        inner.closing = closing;
        #[cfg(test)]
        {
            inner.closed += u32::from(closing);
        }
        inner.held.values().any(|h| h.holds_restart)
    }

    /// How often it was said that this computer is about to restart.
    #[cfg(test)]
    pub(crate) fn closed(&self) -> u32 {
        self.inner.lock().unwrap().closed
    }

    pub fn holds_restart(&self) -> bool {
        self.inner
            .lock()
            .unwrap()
            .held
            .values()
            .any(|h| h.holds_restart)
    }

    /// The heartbeat's `readiness.compute` and `compute_running`, for a hub that reads them.
    pub async fn report(&self, state: &Path) -> Option<(Value, Value)> {
        if !RUNS_HERE || !crate::fallback::server_takes_compute_jobs() {
            return None;
        }
        let (closing, docker) = {
            let inner = self.inner.lock().unwrap();
            (inner.closing, inner.held.values().any(|h| h.docker))
        };
        let proved = crate::job_probes::report(state, closing, docker).await;
        Some((proved, self.running()))
    }

    /// Every assignment this process works on, the telling of its end included.
    fn running(&self) -> Value {
        let inner = self.inner.lock().unwrap();
        let mut rows: Vec<(&String, &String)> = inner
            .held
            .iter()
            .filter_map(|(id, h)| Some((id, h.assigned_at.as_ref()?)))
            .collect();
        rows.sort();
        rows.into_iter()
            .take(64)
            .map(|(id, at)| json!({"id": id, "assigned_at": at}))
            .collect()
    }

    fn note(&self, id: &str, change: impl FnOnce(&mut Held)) {
        if let Some(held) = self.inner.lock().unwrap().held.get_mut(id) {
            change(held);
        }
    }

    /// Whether the job may begin now; from here on a restart waits for one that may not run twice.
    fn admit(&self, id: &str, restartable: bool) -> bool {
        let mut inner = self.inner.lock().unwrap();
        if inner.closing && !restartable {
            return false;
        }
        if let Some(held) = inner.held.get_mut(id) {
            held.holds_restart = !restartable;
        }
        true
    }

    /// Whether Docker is free for job `id`: from here on it is that job's, until it ended and what it left was counted.
    fn takes_docker(&self, id: &str) -> bool {
        let mut inner = self.inner.lock().unwrap();
        if inner.held.iter().any(|(other, h)| h.docker && other != id) {
            return false;
        }
        if let Some(held) = inner.held.get_mut(id) {
            held.docker = true;
        }
        true
    }

    /// Run what the hub lists and is not running yet, and stop what it lists no more or asks to stop. Call it with
    /// each heartbeat's list in turn: an older list would stop a newer job.
    pub fn take(self: &Arc<Self>, client: &Client, state_dir: &Path, listed: Vec<ListedJob>) {
        let root = crate::isolation::bot_state(state_dir).join("jobs");
        let state = state_dir.to_path_buf();
        let mut inner = self.inner.lock().unwrap();
        for id in left_behind(&root, &records(&state), &listed) {
            if inner.held.contains_key(&id) {
                continue;
            }
            inner.held.insert(id.clone(), Held::default());
            let (place, folder, state) = (
                Place(self.clone(), id.clone()),
                root.join(&id),
                state.clone(),
            );
            tokio::spawn(async move {
                let private = checkout(&state, &id);
                // What a runner that stopped while it fetched the job's repository left.
                let fetched = match tokio::fs::remove_dir_all(&private).await {
                    Err(e) => e.kind() == std::io::ErrorKind::NotFound,
                    Ok(()) => true,
                };
                if clear(folder, id).await && fetched {
                    Kept::forget(&state, &place.1);
                } else {
                    tokio::time::sleep(CLEAR_AGAIN).await;
                }
            });
        }
        for (id, held) in inner.held.iter() {
            // A job that comes back as another assignment ends here first; the next list starts it.
            let same = |j: &ListedJob| {
                j.assigned_at.is_none()
                    || held.assigned_at.is_none()
                    || j.assigned_at == held.assigned_at
            };
            if !listed.iter().any(|j| j.id == *id && !j.stop && same(j)) {
                held.stop.notify_one();
            }
        }
        for job in listed {
            // The id names a folder here.
            if uuid::Uuid::parse_str(&job.id).is_err() || inner.held.contains_key(&job.id) {
                continue;
            }
            let held = Held::default();
            let stop = held.stop.clone();
            if job.stop {
                stop.notify_one();
            }
            inner.held.insert(job.id.clone(), held);
            let here = Here {
                jobs: self.clone(),
                client: client.clone(),
                root: root.clone(),
                state: state.clone(),
                computer: crate::job_probes::Computer::this(),
                keep: keeping,
            };
            tokio::spawn(async move {
                let _place = Place(here.jobs.clone(), job.id.clone());
                if let Err(e) = run(&here, &job.id, &stop).await {
                    log(&format!("job[{}]: {} {}", job.id, e.code, e.detail));
                }
            });
        }
    }

    /// Why job `id` ends now that the disk is short, or None when another one does. One job is chosen at a time.
    async fn ends_for_disk(&self, id: &str) -> Option<&'static str> {
        let mine = |inner: &Inner| {
            let (chosen, why) = inner.victim.as_ref()?;
            Some((chosen == id).then_some(*why))
        };
        if let Some(said) = mine(&self.inner.lock().unwrap()) {
            return said;
        }
        let _one = self.choosing.try_lock().ok()?;
        let running: Vec<(String, Running)> = {
            let inner = self.inner.lock().unwrap();
            let rows = inner.held.iter();
            rows.filter_map(|(id, h)| Some((id.clone(), h.running.clone()?)))
                .collect()
        };
        let mut sizes = Vec::new();
        for (id, job) in running {
            let bytes = size(&job.folder).await;
            sizes.push((id, job, bytes));
        }
        let (chosen, why) = offender(&sizes)?;
        let mut inner = self.inner.lock().unwrap();
        // One that ended while the folders were measured freed the disk itself.
        if inner.victim.is_none() && inner.held.get(&chosen)?.running.is_some() {
            log(&format!("job[{chosen}]: ends to free the disk ({why})"));
            inner.victim = Some((chosen, why));
        }
        mine(&inner)?
    }
}

/// The job to end for a short disk: the one furthest over the disk it asked for, else the Docker job, whose images and
/// containers no folder shows, else the one with the largest folder.
fn offender(sizes: &[(String, Running, u64)]) -> Option<(String, &'static str)> {
    let over = |(_, job, bytes): &&(String, Running, u64)| {
        let asked = job.disk_gb.map_or(u64::MAX, |gb| (gb * GB) as u64);
        bytes.saturating_sub(asked)
    };
    if let Some(row) = sizes.iter().max_by_key(over).filter(|r| over(r) > 0) {
        return Some((row.0.clone(), "disk_quota"));
    }
    let docker = sizes.iter().find(|(_, job, _)| job.docker);
    docker
        .or_else(|| sizes.iter().max_by_key(|(_, _, bytes)| *bytes))
        .map(|row| (row.0.clone(), "host_disk_pressure"))
}

/// The disk a job's folder takes; 0 when it cannot be measured.
async fn size(folder: &Path) -> u64 {
    let mut du = crate::isolation::command("du");
    du.arg("-sk")
        .arg(folder)
        .stdin(Stdio::null())
        .kill_on_drop(true);
    let Ok(Ok(out)) = tokio::time::timeout(MEASURE, du.output()).await else {
        return 0;
    };
    let text = String::from_utf8_lossy(&out.stdout);
    let kb: Option<u64> = text.split_whitespace().next().and_then(|n| n.parse().ok());
    kb.unwrap_or(0) * 1024
}

/// The jobs with a folder or a record here that are not this computer's, or no longer.
fn left_behind(root: &Path, records: &Path, listed: &[ListedJob]) -> Vec<String> {
    let mut ids: Vec<String> = [root, records]
        .into_iter()
        .filter_map(|dir| std::fs::read_dir(dir).ok())
        .flatten()
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .map(|name| {
            let id = name.strip_suffix(".json").or(name.strip_suffix(CHECKOUT));
            id.unwrap_or(&name).to_string()
        })
        .filter(|name| uuid::Uuid::parse_str(name).is_ok())
        .filter(|name| !listed.iter().any(|j| j.id == *name))
        .collect();
    ids.sort();
    ids.dedup();
    ids
}

/// Stop every process of a job, those that left its process group included.
async fn end_processes(id: &str, tracking: Option<Arc<Mutex<Tracking>>>) {
    let turn = Turn {
        mark: id.into(),
        tracking: Some(tracking.unwrap_or_default()),
        cgroups: crate::turn_limits::job_scopes(id),
        ..Turn::default()
    };
    let _ = crate::turn_sweep::finish(turn, &format!("job[{id}]"), None).await;
}

/// Whether a process of the job is still there after `end_processes`, where its scope can tell.
fn still_running(id: &str) -> bool {
    crate::turn_limits::job_scopes(id).iter().any(|dir| {
        std::fs::read_to_string(dir.join("cgroup.events")).is_ok_and(|t| t.contains("populated 1"))
    })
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
async fn run(here: &Here, id: &str, stop: &Notify) -> Result<(), ApiError> {
    let path = format!("runners/compute/{id}");
    let folder = here.root.join(id);
    let job: ComputeJob = match here.client.get(&path).await {
        Ok(v) => decode(v)?,
        Err(e) if e.status == 404 => {
            clear(folder, id.into()).await;
            Kept::forget(&here.state, id);
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    here.jobs
        .note(id, |h| h.assigned_at = job.assigned_at.clone());
    end_processes(id, None).await;
    let kept =
        Kept::read(&here.state, id).filter(|k| Some(&k.assigned_at) == job.assigned_at.as_ref());
    let receipt = match kept {
        Some(Kept {
            end: Some(receipt), ..
        }) => receipt,
        Some(Kept { end: None, .. }) => {
            return cut_off(here, &path, folder, &job).await;
        }
        None => match start(here, &path, &folder, &job, stop).await? {
            Some(receipt) => receipt,
            None => return Ok(()),
        },
    };
    report_end(&here.client, &path, &receipt).await;
    clear(folder, id.into()).await;
    Kept::forget(&here.state, id);
    Ok(())
}

/// A command that may have begun and has no end: the runner stopped, or the hub was silent for CUT_OFF.
async fn cut_off(
    here: &Here,
    path: &str,
    folder: PathBuf,
    job: &ComputeJob,
) -> Result<(), ApiError> {
    let restartable = job.restartable == Some(true);
    let mut gone = !still_running(&job.id);
    if job.docker == Some(true) {
        let tico = crate::cloud_machine::detected();
        let left = crate::job_probes::after(&here.computer, &here.state, tico).await;
        gone &= left.is_some();
    }
    if restartable && !gone {
        // Said only once it is so: the hub may start the command again on another computer at once.
        let why = "what it left running could not be stopped yet";
        return Err(ApiError::new("still_running", why, 0, true));
    }
    let end = End::cut("runner_restart", "Its computer's runner restarted");
    report_end(&here.client, path, &receipt(job, &end, "", &[])).await;
    // A restartable one may come right back, and goes on in the same folder; if it does not, the next list clears it.
    if !restartable {
        clear(folder, job.id.clone()).await;
    }
    Kept::forget(&here.state, &job.id);
    Ok(())
}

/// Run a job that has not begun in this assignment, to the end the hub is told. None leaves it to the next heartbeat's
/// list.
async fn start(
    here: &Here,
    path: &str,
    folder: &Path,
    job: &ComputeJob,
    stop: &Notify,
) -> Result<Option<Receipt>, ApiError> {
    let tail = Arc::new(Mutex::new(Vec::new()));
    let end = match prepare(here, path, folder, job).await? {
        Err(reason) => End::failed(reason),
        Ok(()) => {
            if !ready(here, job).await {
                return Ok(None);
            }
            match begin(here, path, job).await? {
                Err(end) => end,
                Ok(()) => match watch(here, path, folder, job, stop, &tail).await {
                    Some(end) => end,
                    None => {
                        log(&format!("job[{}]: stopped, the hub did not answer", job.id));
                        // Its containers are no processes of the job, and the hub may soon start it elsewhere.
                        clean_docker(here, job).await;
                        return Ok(None);
                    }
                },
            }
        }
    };
    clean_docker(here, job).await;
    let (output, end) = match pack(folder).await {
        Ok(output) => (output, end),
        Err(why) => (Vec::new(), noted(end, &why)),
    };
    let receipt = receipt(job, &end, &text(&tail), &output);
    if let Some(assigned_at) = job.assigned_at.clone() {
        let kept = Kept {
            assigned_at,
            end: Some(receipt.clone()),
        };
        match kept.save(&here.state, &job.id) {
            // The end is safe, so a restart need not wait until the hub took it.
            Ok(()) => here.jobs.note(&job.id, |h| h.holds_restart = false),
            Err(e) => log(&format!("job[{}]: its end could not be saved: {e}", job.id)),
        }
    }
    here.jobs.note(&job.id, |h| h.docker = false);
    Ok(Some(receipt))
}

/// Remove what a Docker job left in Docker, and count what may not be removed.
async fn clean_docker(here: &Here, job: &ComputeJob) {
    if job.docker == Some(true) && job.assigned_at.is_some() {
        let tico = crate::cloud_machine::detected();
        crate::job_probes::after(&here.computer, &here.state, tico).await;
    }
}

/// Whether the command may begin here now. Not before a restart that would cut it off, nor in a Docker that is closed to
/// jobs, still another job's or holds what an earlier one left: the hub hears of it in the heartbeat and takes the job
/// back.
async fn ready(here: &Here, job: &ComputeJob) -> bool {
    if job.assigned_at.is_none() {
        return true;
    }
    if !here.jobs.admit(&job.id, job.restartable == Some(true)) {
        return false;
    }
    if job.docker != Some(true) {
        return true;
    }
    if !crate::job_probes::takes_docker() || !here.jobs.takes_docker(&job.id) {
        return false;
    }
    let tico = crate::cloud_machine::detected();
    let before = crate::job_probes::before(&here.computer, &here.state, tico, &job.id).await;
    here.jobs.note(&job.id, |h| h.docker = before.is_ok());
    if let Err(why) = &before {
        log(&format!("job[{}]: not started: {why}", job.id));
    }
    before.is_ok()
}

/// Tell the hub the command is about to begin, and keep that on disk before it does.
async fn begin(here: &Here, path: &str, job: &ComputeJob) -> Result<Result<(), End>, ApiError> {
    let mut body = json!({"state": "running", "starting": true});
    let Some(assigned_at) = &job.assigned_at else {
        let goes = goes_on(&here.client, path, body, None).await?;
        return Ok(goes.then_some(()).ok_or_else(End::stopped));
    };
    body["assigned_at"] = json!(assigned_at);
    // The same key after a crash right here: the command never began, and the hub counts one start.
    let key = key("start", &job.id, assigned_at);
    if !goes_on(&here.client, path, body, Some(&key)).await? {
        return Ok(Err(End::stopped()));
    }
    let kept = Kept {
        assigned_at: assigned_at.clone(),
        end: None,
    };
    let saved = kept.save(&here.state, &job.id);
    Ok(saved.map_err(|e| {
        End::failed(format!(
            "It did not start: no record of it could be kept: {e}"
        ))
    }))
}

/// Tell the hub the job is running, and hear whether it should be: not once it was stopped or is no longer this
/// computer's.
async fn goes_on(
    client: &Client,
    path: &str,
    body: Value,
    key: Option<&str>,
) -> Result<bool, ApiError> {
    match client.post(path, &body, key).await {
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

fn receipt(job: &ComputeJob, end: &End, log_text: &str, output: &[u8]) -> Receipt {
    let mut body = json!({
        "state": end.state,
        "exit_code": end.exit_code,
        "reason": end.reason.chars().take(300).collect::<String>(),
        "log": log_text,
        "output_base64": STANDARD.encode(output),
    });
    if let Some(assigned_at) = &job.assigned_at {
        body["assigned_at"] = json!(assigned_at);
        if let Some(kind) = end.kind {
            body["failure_kind"] = json!(kind);
        }
    }
    Receipt {
        key: uuid::Uuid::new_v4().to_string(),
        body,
    }
}

/// Tell the hub the job ended, for as long as it takes: until then the hub counts it as running here. A hub that
/// refuses the report for good, or no longer has the job here, is not asked again.
async fn report_end(client: &Client, path: &str, end: &Receipt) {
    while let Err(e) = client.post(path, &end.body, Some(&end.key)).await {
        if !e.retryable && (400..500).contains(&e.status) {
            log(&format!("{path}: its end was refused: {}", e.detail));
            return;
        }
        tokio::time::sleep(LOG_EVERY).await;
    }
}

/// The job's folder, with its repository and its files in it. One that is there from an earlier start is kept as it is.
/// The inner error ends the job; the outer one is for the next heartbeat.
async fn prepare(
    here: &Here,
    path: &str,
    folder: &Path,
    job: &ComputeJob,
) -> Result<Result<(), String>, ApiError> {
    let source = job.repo.as_deref().zip(job.revision.as_deref());
    let source = source.filter(|_| !folder.join("work").is_dir());
    if let Some(source) = source {
        if let Err(e) = crate::isolation::mkdir(&here.root, 0o700) {
            return Ok(Err(format!("No folder for it: {e}")));
        }
        let private = checkout(&here.state, &job.id);
        let at = job.assigned_at.as_deref();
        match crate::job_repo::checkout(&here.client, path, at, source, &private, folder).await {
            Ok(()) => {}
            Err(Miss::Later(e)) => return Err(e),
            Err(Miss::Never(why)) => return Ok(Err(why)),
        }
    }
    Ok(unpack(&here.root, folder, &job.files_base64, source.is_some()).await)
}

/// `checked_out`: the job's repository is already in `folder/new`; its files go over it.
async fn unpack(root: &Path, folder: &Path, files: &str, checked_out: bool) -> Result<(), String> {
    let files = STANDARD
        .decode(files)
        .map_err(|_| "Its files could not be read".to_string())?;
    crate::isolation::mkdir(root, 0o700).map_err(|e| format!("No folder for it: {e}"))?;
    let mut child = crate::isolation::command("/bin/sh")
        .args(["-c", UNPACK, "sh"])
        .arg(folder)
        .arg(if files.is_empty() { "0" } else { "1" })
        .arg(if checked_out { "1" } else { "0" })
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

/// How a job's command is kept to its limits here.
struct Keeping {
    /// What the command runs under, if anything.
    parent: Vec<OsString>,
    /// It is told where Docker is.
    docker: bool,
}

/// An error when the job was placed here for limits this computer cannot give it.
fn keeping(job: &ComputeJob) -> Result<Keeping, End> {
    let docker = job.docker == Some(true);
    let apart = job.assigned_at.is_some() && !docker && crate::job_probes::plain();
    let must = apart || (job.assigned_at.is_some() && docker);
    let memory = (job.memory_gb * GB) as u64;
    let parent = crate::turn_limits::job_prefix(&job.id, memory, must);
    if must && parent.is_none() {
        return Err(End::failed(NOT_KEPT));
    }
    Ok(Keeping {
        parent: parent.unwrap_or_default(),
        docker: !apart,
    })
}

const NOT_KEPT: &str = "It did not start: its computer could not keep it to its memory limit";

fn command(folder: &Path, job: &ComputeJob, how: &Keeping) -> tokio::process::Command {
    let work = folder.join("work");
    let mut cmd = crate::isolation::command_after(&how.parent, None, "/bin/sh");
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
        if let Some(value) = std::env::var_os(name).filter(|_| how.docker || name != "DOCKER_HOST")
        {
            cmd.env(name, value);
        }
    }
    if job.docker == Some(true) {
        cmd.env("COMPOSE_PROJECT_NAME", crate::job_probes::project(&job.id));
    }
    cmd
}

/// Why a job must end now, from how long it ran and what it holds.
fn over(job: &ComputeJob, ran: Duration, memory: u64) -> Option<String> {
    if ran.as_secs_f64() >= job.hours * 3600.0 {
        return Some(format!("It reached its limit of {} hours", job.hours));
    }
    (memory as f64 > job.memory_gb * GB).then(|| {
        format!(
            "It used {:.1} GB of memory and asked for {}; ask for more with --memory",
            memory as f64 / GB,
            job.memory_gb
        )
    })
}

/// Whether a disk of (total, free) bytes is so full that a job has to end.
fn short((total, free): (u64, u64)) -> bool {
    free < FREE_BYTES || free < total / 100 * FREE_PERCENT
}

/// A hub from before `failure_kind` knows a job that ended for the disk by these words.
const DISK_SHORT: &str = "Its computer ran short of disk space";

/// Run the command to its end, or end it. None: the hub has not answered for CUT_OFF, so the job may be another
/// computer's by now.
async fn watch(
    here: &Here,
    path: &str,
    folder: &Path,
    job: &ComputeJob,
    stop: &Notify,
    tail: &Arc<Mutex<Vec<u8>>>,
) -> Option<End> {
    let how = match (here.keep)(job) {
        Ok(how) => how,
        Err(end) => return Some(end),
    };
    let mut child = match command(folder, job, &how).spawn() {
        Ok(child) => child,
        Err(e) => return Some(End::failed(format!("It could not start: {e}"))),
    };
    here.jobs.note(&job.id, |h| {
        h.running = Some(Running {
            folder: folder.to_path_buf(),
            disk_gb: job.disk_gb,
            docker: job.docker == Some(true),
        });
    });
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
    let mut end = loop {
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
        if let Some(why) = over(job, began.elapsed(), memory) {
            break Some(End::failed(why));
        }
        if disk.is_some_and(short) {
            if let Some(kind) = here.jobs.ends_for_disk(&job.id).await {
                break Some(End::cut(kind, DISK_SHORT));
            }
        }
        if told.elapsed() < LOG_EVERY {
            continue;
        }
        told = Instant::now();
        // Sent with nothing new to say too: the answer is how this computer knows the job is still its own.
        let mut body = json!({"state": "running", "log": text(tail)});
        if let Some(assigned_at) = &job.assigned_at {
            body["assigned_at"] = json!(assigned_at);
        }
        match goes_on(&here.client, path, body, None).await {
            Ok(true) => heard = Instant::now(),
            Ok(false) => break Some(End::stopped()),
            Err(_) if heard.elapsed() >= CUT_OFF => break None,
            Err(_) => {}
        }
    };
    here.jobs.note(&job.id, |h| h.running = None);
    end_processes(&job.id, tracking).await;
    // Nothing of the job is left to hold the pipes, so what it printed last is all there; a process that could not be
    // stopped does not hold up the end.
    let _ =
        tokio::time::timeout(TICK, async { while readers.join_next().await.is_some() {} }).await;
    if let Some(end) = end
        .as_mut()
        .filter(|e| e.state == "failed" && e.kind.is_none())
    {
        let refused = format!(
            "tico-runner {}: this job is not",
            crate::turn_limits::JOB_FLAG
        );
        if end.exit_code == Some(crate::turn_limits::NOT_KEPT) && text(tail).contains(&refused) {
            end.reason = NOT_KEPT.into();
        } else if !how.parent.is_empty() && crate::turn_limits::job_oom(&job.id).await {
            end.reason = format!(
                "It was stopped for memory: it asked for {} GB; ask for more with --memory",
                job.memory_gb
            );
        }
    }
    end
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::client::tests::serve;

    /// An id of its own for each test: a job's end stops every process that carries its id, and tests run side by side.
    fn id() -> &'static str {
        Box::leak(uuid::Uuid::new_v4().to_string().into_boxed_str())
    }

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

    fn here(dir: &Folder, client: Client) -> Here {
        Here {
            jobs: Arc::default(),
            client,
            root: dir.0.join("jobs"),
            state: dir.0.join("state"),
            computer: crate::job_probes::Computer::this(),
            keep: keeping,
        }
    }

    fn silent(dir: &Folder) -> Here {
        here(dir, Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap())
    }

    async fn hub(
        dir: &Folder,
        answers: Vec<(u16, &'static str)>,
    ) -> (Here, Arc<Mutex<Vec<String>>>) {
        let (url, seen) = serve(answers).await;
        (
            here(dir, Client::new(&url, "SYNTH_TOKEN_1", 5, 0).unwrap()),
            seen,
        )
    }

    fn job(command: &str) -> ComputeJob {
        serde_json::from_value(json!({
            "id": id(), "command": command, "memory_gb": 1.0, "hours": 1.0,
            "files_base64": "",
        }))
        .unwrap()
    }

    fn body(request: &str) -> Value {
        serde_json::from_str(request.split_once("\r\n\r\n").unwrap().1).unwrap()
    }

    fn answer(id: &str, command: &str) -> &'static str {
        let job = json!({"id": id, "command": command, "memory_gb": 1.0, "hours": 1.0, "files_base64": ""});
        Box::leak(job.to_string().into_boxed_str())
    }

    #[tokio::test]
    async fn a_job_runs_in_its_folder_with_a_bare_environment_and_reports_its_log_files_and_end() {
        let id = id();
        let dir = Folder::new();
        let answers = vec![
            (
                200,
                answer(id, "echo hello > $OUT/result; pwd; env; exit 3"),
            ),
            (200, r#"{"stop": false}"#),
            (200, r#"{"stop": true}"#),
        ];
        let (here, seen) = hub(&dir, answers).await;
        run(&here, id, &Notify::new()).await.unwrap();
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
        assert!(end.get("assigned_at").is_none() && end.get("failure_kind").is_none());
        let work = here.root.join(id).join("work");
        assert!(printed.starts_with(&work.display().to_string()));
        assert!(printed.contains(&format!("HOME={}", work.display())));
        assert!(!printed.contains("SYNTH_TOKEN_1") && !printed.contains("CARGO"));
        let files = STANDARD
            .decode(end["output_base64"].as_str().unwrap())
            .unwrap();
        assert!(!files.is_empty());
        assert!(!here.root.join(id).exists(), "its folder goes with it");
    }

    #[tokio::test]
    async fn a_second_start_finds_the_folder_as_the_first_left_it() {
        let id = id();
        let dir = Folder::new();
        let folder = dir.0.join(id);
        unpack(&dir.0, &folder, "", false).await.unwrap();
        std::fs::write(folder.join("work/progress"), "7").unwrap();
        unpack(&dir.0, &folder, "", false).await.unwrap();
        assert_eq!(
            std::fs::read_to_string(folder.join("work/progress")).unwrap(),
            "7"
        );
        let refused = unpack(
            &dir.0,
            &dir.0.join("other"),
            &STANDARD.encode("not a tar"),
            false,
        )
        .await;
        assert!(refused.unwrap_err().contains("unpacked"));
    }

    #[tokio::test]
    async fn a_stop_ends_every_process_of_the_job() {
        let dir = Folder::new();
        let job = job("sleep 900 & echo $!; wait");
        let folder = dir.0.join(&job.id);
        unpack(&dir.0, &folder, "", false).await.unwrap();
        let here = silent(&dir);
        let tail = Arc::new(Mutex::new(Vec::new()));
        let stop = Notify::new();
        let stopping = async {
            while !text(&tail).contains('\n') {
                tokio::task::yield_now().await;
            }
            stop.notify_one();
        };
        let (end, ()) = tokio::join!(watch(&here, "x", &folder, &job, &stop, &tail), stopping);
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
        unpack(&dir.0, &folder, "", false).await.unwrap();
        // As a turn's helper starts: in this process's session, with no mark.
        let mut other = tokio::process::Command::new("sleep")
            .arg("900")
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let here = silent(&dir);
        let (tail, stop) = (Arc::default(), Notify::new());
        let end = watch(&here, "x", &folder, &job, &stop, &tail).await;
        assert_eq!(end.unwrap().state, "done");
        assert!(other.try_wait().unwrap().is_none(), "it was stopped too");
        let mut leader = command(&folder, &job, &keeping(&job).ok().unwrap())
            .spawn()
            .unwrap();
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
        unpack(&dir.0, &folder, "", false).await.unwrap();
        let here = silent(&dir);
        let (tail, stop, began) = (Arc::default(), Notify::new(), Instant::now());
        let end = watch(&here, "x", &folder, &job, &stop, &tail).await;
        assert_eq!(end.map(|e| e.reason), None);
        assert!(began.elapsed() >= CUT_OFF);
        assert!(folder.join("work").is_dir());
    }

    #[tokio::test]
    async fn a_folder_its_command_locked_is_deleted_and_one_never_made_counts_as_gone() {
        let dir = Folder::new();
        let id = uuid::Uuid::new_v4().to_string();
        let folder = dir.0.join(&id);
        unpack(&dir.0, &folder, "", false).await.unwrap();
        std::fs::write(folder.join("work/kept"), "x").unwrap();
        let locked = std::os::unix::fs::PermissionsExt::from_mode(0o500);
        std::fs::set_permissions(folder.join("work"), locked).unwrap();
        assert!(clear(folder.clone(), id.clone()).await && !folder.exists());
        assert!(clear(folder, id).await);
    }

    #[test]
    fn a_job_ends_at_what_it_asked_for_and_before_the_disk_is_full() {
        let job = job("true");
        let minute = Duration::from_secs(60);
        assert_eq!(over(&job, minute, 1 << 30), None);
        let hour = over(&job, Duration::from_secs(3600), 0).unwrap();
        assert!(hour.contains("hours"));
        assert!(over(&job, minute, 2 << 30).unwrap().contains("--memory"));
        assert!(!short((100 << 30, 50 << 30)));
        assert!(short((100 << 30, 7 << 30)) && short((1000 << 30, 70 << 30)));
    }

    #[test]
    fn only_folders_of_jobs_that_moved_on_are_left_behind() {
        let id = id();
        let dir = Folder::new();
        let gone = "22222222-2222-4222-8222-222222222222";
        let ended = "33333333-3333-4333-8333-333333333333";
        let records = dir.0.join("records");
        for name in [id, gone, "notes", "records"] {
            std::fs::create_dir(dir.0.join(name)).unwrap();
        }
        for name in [id, gone, ended] {
            std::fs::write(records.join(format!("{name}.json")), "{}").unwrap();
        }
        let fetching = "44444444-4444-4444-8444-444444444444";
        for name in [id, fetching] {
            std::fs::create_dir(records.join(format!("{name}.checkout"))).unwrap();
        }
        let listed = [ListedJob {
            id: id.into(),
            stop: false,
            assigned_at: None,
        }];
        assert_eq!(
            left_behind(&dir.0, &records, &listed),
            [gone, ended, fetching]
        );
    }

    #[tokio::test]
    async fn a_checkout_a_stopped_runner_left_is_deleted() {
        let dir = Folder::new();
        let private = checkout(&dir.0, id());
        std::fs::create_dir_all(private.join("objects")).unwrap();
        let jobs: Arc<Jobs> = Arc::default();
        jobs.take(&silent(&dir).client, &dir.0, vec![]);
        let gone = async {
            while private.exists() || jobs.busy() {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        };
        let waited = tokio::time::timeout(Duration::from_secs(20), gone).await;
        assert!(waited.is_ok(), "it is still there");
    }

    const AT: &str = "2026-12-26T10:00:00.000001Z";

    /// What the hub answers for job `id` in the assignment `at`.
    fn assignment(
        id: &str,
        command: &str,
        at: &str,
        restartable: bool,
        docker: bool,
    ) -> &'static str {
        let job = json!({"id": id, "command": command, "memory_gb": 1.0, "hours": 1.0, "files_base64": "",
                         "assigned_at": at, "disk_gb": 5.0, "restartable": restartable, "docker": docker,
                         "repo": null, "ref": null});
        Box::leak(job.to_string().into_boxed_str())
    }

    fn key_of(request: &str) -> String {
        let head = request.to_lowercase();
        let line = head
            .lines()
            .find_map(|l| l.strip_prefix("idempotency-key: "));
        line.unwrap().to_string()
    }

    const OK: (u16, &str) = (200, r#"{"stop": false}"#);

    #[tokio::test]
    async fn an_end_is_kept_until_the_hub_has_it_and_its_command_never_runs_twice() {
        let id = id();
        let dir = Folder::new();
        let effects = dir.0.join("effects");
        let ran = || {
            std::fs::read_to_string(&effects)
                .unwrap_or_default()
                .lines()
                .count()
        };
        let command = format!("echo once >> {}", effects.display());
        // The hub's answer to the end is lost with the runner: the first process stops while it is still telling.
        let first = vec![
            (200, assignment(id, &command, AT, false, false)),
            OK,
            (
                503,
                r#"{"error": {"code": "unavailable", "detail": "busy", "retryable": true}}"#,
            ),
        ];
        let (here, seen) = hub(&dir, first).await;
        here.jobs
            .inner
            .lock()
            .unwrap()
            .held
            .insert(id.into(), Held::default());
        let stop = Notify::new();
        let telling = run(&here, id, &stop);
        let stopped = async {
            while seen.lock().unwrap().len() < 3 {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        };
        tokio::select! {
            _ = telling => panic!("it gave up on the hub"),
            () = stopped => {}
        }
        assert_eq!(ran(), 1);
        // Its end is on disk, so a restart no longer waits for it, and the hub still hears it is held here.
        assert!(!here.jobs.close(true));
        assert_eq!(here.jobs.running(), json!([{"id": id, "assigned_at": AT}]));
        let sent = seen.lock().unwrap()[2].clone();
        assert_eq!(body(&sent)["assigned_at"], AT);

        // The next process sends the same end under the same key, and nothing runs.
        let second = vec![
            (200, assignment(id, &command, AT, false, false)),
            (200, r#"{"stop": true}"#),
        ];
        let (here, seen) = hub(&dir, second).await;
        // One that began again would wait for answers this hub does not have.
        tokio::time::timeout(Duration::from_secs(20), run(&here, id, &Notify::new()))
            .await
            .expect("it sends the end it kept")
            .unwrap();
        let seen = seen.lock().unwrap().clone();
        assert_eq!((seen.len(), ran()), (2, 1));
        assert_eq!(
            (body(&seen[1]), key_of(&seen[1])),
            (body(&sent), key_of(&sent))
        );
        assert!(!here.root.join(id).exists() && Kept::read(&here.state, id).is_none());
    }

    #[tokio::test]
    async fn a_command_cut_off_is_reported_and_runs_again_only_as_a_new_assignment() {
        let id = id();
        for restartable in [false, true] {
            let dir = Folder::new();
            let effects = dir.0.join("effects");
            let command = format!("echo ran >> {}", effects.display());
            let ran = || {
                std::fs::read_to_string(&effects)
                    .unwrap_or_default()
                    .lines()
                    .count()
            };
            // As a runner leaves it that died under the command.
            let state = dir.0.join("state");
            let begun = Kept {
                assigned_at: AT.into(),
                end: None,
            };
            begun.save(&state, id).unwrap();
            let folder = dir.0.join("jobs").join(id);
            unpack(&dir.0.join("jobs"), &folder, "", false)
                .await
                .unwrap();
            std::fs::write(folder.join("work/progress"), "7").unwrap();
            let answers = vec![
                (200, assignment(id, &command, AT, restartable, false)),
                (200, r#"{"stop": true}"#),
            ];
            let (here, seen) = hub(&dir, answers).await;
            run(&here, id, &Notify::new()).await.unwrap();
            let told = body(&seen.lock().unwrap()[1]);
            assert_eq!(
                (&told["state"], &told["failure_kind"]),
                (&json!("failed"), &json!("runner_restart"))
            );
            assert_eq!((ran(), folder.exists()), (0, restartable));
            if !restartable {
                continue;
            }
            // The hub gives it back under a new assignment, and it goes on from its folder.
            let later = "2026-12-26T10:05:00.000001Z";
            let again = format!("{command}; cat progress");
            let answers = vec![
                (200, assignment(id, &again, later, true, false)),
                OK,
                (200, r#"{"stop": true}"#),
            ];
            let (here, seen) = hub(&dir, answers).await;
            run(&here, id, &Notify::new()).await.unwrap();
            let seen = seen.lock().unwrap().clone();
            assert_eq!(
                (
                    body(&seen[1])["starting"].clone(),
                    body(&seen[1])["assigned_at"].clone()
                ),
                (json!(true), json!(later))
            );
            assert_eq!(
                (
                    body(&seen[2])["state"].clone(),
                    body(&seen[2])["log"].clone()
                ),
                (json!("done"), json!("7"))
            );
            assert_eq!(ran(), 1);
        }
    }

    #[tokio::test]
    async fn a_planned_restart_waits_for_a_job_that_may_not_run_twice_and_starts_no_other() {
        let id = id();
        let dir = Folder::new();
        let effects = dir.0.join("effects");
        let go = dir.0.join("go");
        let command = format!(
            "echo once >> {}; while [ ! -e {} ]; do sleep 0.05; done",
            effects.display(),
            go.display()
        );
        let answers = vec![
            (200, assignment(id, &command, AT, false, false)),
            OK,
            (200, r#"{"stop": true}"#),
        ];
        let (here, seen) = hub(&dir, answers).await;
        here.jobs
            .inner
            .lock()
            .unwrap()
            .held
            .insert(id.into(), Held::default());
        let stop = Notify::new();
        let restarting = async {
            while !effects.exists() {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            assert!(here.jobs.close(true), "the restart waits");
            assert!(!here.jobs.admit(id, false), "no other such job starts");
            assert!(
                here.jobs.admit("other", true),
                "one that may run again does"
            );
            std::fs::write(&go, "").unwrap();
        };
        let (ended, ()) = tokio::join!(run(&here, id, &stop), restarting);
        ended.unwrap();
        let told = body(&seen.lock().unwrap()[2]);
        assert_eq!(
            (&told["state"], &told["exit_code"]),
            (&json!("done"), &json!(0))
        );
        assert_eq!(std::fs::read_to_string(&effects).unwrap(), "once\n");
        assert!(!here.jobs.close(true), "and goes ahead once it ended");

        // Asked for while closing, such a job is left unbegun: the hub hears nothing of a start and takes it back.
        let (closed, seen) = hub(
            &dir,
            vec![(200, assignment(id, &command, AT, false, false))],
        )
        .await;
        closed.jobs.close(true);
        run(&closed, id, &Notify::new()).await.unwrap();
        assert_eq!(seen.lock().unwrap().len(), 1);
        assert!(Kept::read(&closed.state, id).is_none());
    }

    #[tokio::test]
    async fn a_short_disk_ends_one_job_the_one_that_took_more_than_it_asked_for_first() {
        let job = |disk_gb: f64, docker: bool| Running {
            folder: PathBuf::new(),
            disk_gb: Some(disk_gb),
            docker,
        };
        let gb = |n: u64| n << 30;
        let row = |id: &str, job: Running, bytes: u64| (id.to_string(), job, bytes);
        // 40 GB in a folder that asked for 50 is fine; 12 where 10 were asked for is not, Docker beside it or not.
        let mut rows = vec![
            row("large", job(50.0, false), gb(40)),
            row("docker", job(20.0, true), gb(1)),
        ];
        rows.push(row("over", job(10.0, false), gb(12)));
        assert_eq!(offender(&rows), Some(("over".into(), "disk_quota")));
        rows.pop();
        assert_eq!(
            offender(&rows),
            Some(("docker".into(), "host_disk_pressure"))
        );
        rows.pop();
        rows.insert(0, row("small", job(50.0, false), gb(3)));
        assert_eq!(
            offender(&rows),
            Some(("large".into(), "host_disk_pressure"))
        );
        assert_eq!(offender(&[]), None);

        // One decision stands until that job is gone, whoever asks and however often.
        let dir = Folder::new();
        let jobs = Arc::new(Jobs::default());
        for (id, bytes) in [("a", 10), ("b", 200_000)] {
            let folder = dir.0.join(id);
            std::fs::create_dir(&folder).unwrap();
            std::fs::write(folder.join("data"), vec![1u8; bytes]).unwrap();
            let running = Some(Running {
                folder,
                disk_gb: Some(1.0),
                docker: false,
            });
            let held = Held {
                running,
                ..Held::default()
            };
            jobs.inner.lock().unwrap().held.insert(id.into(), held);
        }
        assert_eq!(jobs.ends_for_disk("a").await, None);
        assert_eq!(jobs.ends_for_disk("b").await, Some("host_disk_pressure"));
        assert_eq!(jobs.ends_for_disk("a").await, None);
        drop(Place(jobs.clone(), "b".into()));
        assert_eq!(jobs.ends_for_disk("a").await, Some("host_disk_pressure"));
    }

    #[tokio::test]
    #[allow(clippy::await_holding_lock)] // held only to keep other tests' capabilities out of this one
    async fn plain_job_v2_probes_v1_fallback_and_compose_cleanup_residue_gate() {
        use crate::job_probes::tests::{tell, Fake};
        let id = id();
        let _turn = crate::lanes::holding();
        let slice = || Ok(8 << 30);
        let pc = Fake::new();
        // No Docker and no sudo without a password: kept apart, once the memory slice is there.
        assert_eq!(pc.plain(slice()).await, Ok(()));
        assert_eq!(
            pc.plain(Err("no slice".into())).await,
            Err("no slice".into())
        );
        // Docker denied to the user itself is still reached through sudo, for all commands or for one.
        for sudo in ["exit 0", r#"[ "$2" = -l ]"#, r#"[ "$2" = docker ]"#] {
            pc.sudo(sudo);
            assert!(
                pc.plain(slice()).await.unwrap_err().contains("sudo"),
                "{sudo}"
            );
        }
        pc.sudo("exit 1");
        let socket = std::os::unix::net::UnixListener::bind(pc.dir.join("docker.sock")).unwrap();
        assert!(pc.plain(slice()).await.unwrap_err().contains("docker.sock"));
        drop(socket);
        pc.docker();
        assert!(pc.plain(slice()).await.unwrap_err().contains("with docker"));

        // Until it passes, a computer offers no v2, and a plain job runs there as before, Docker and all.
        let offer = |proved| {
            tell(proved);
            crate::lanes::capabilities(false).contains(&crate::job_probes::PLAIN)
        };
        crate::fallback::remember(&json!({"readiness_compute_jobs": true}));
        assert_eq!((offer(None), offer(Some(false))), (false, false));
        let plain: ComputeJob =
            decode(serde_json::from_str(assignment(id, "true", AT, false, false)).unwrap())
                .unwrap();
        assert!(keeping(&plain).ok().unwrap().docker);
        // Once it passes, v2 is offered, and a job placed by it never starts without its limits: this test's computer
        // has none.
        assert_eq!(offer(Some(true)), RUNS_HERE);
        assert_eq!(keeping(&plain).err().unwrap().reason, NOT_KEPT);
        let composed: ComputeJob =
            decode(serde_json::from_str(assignment(id, "true", AT, false, true)).unwrap()).unwrap();
        assert_eq!(keeping(&composed).err().unwrap().reason, NOT_KEPT);
        crate::fallback::remember(&json!({}));
        assert!(
            !offer(Some(true)),
            "a hub that does not read it is not sent it"
        );
        tell(None);

        // Docker jobs need a container seen under Docker's own limit, but on a Tico machine, whose image may not set
        // one yet.
        let inside = "0::/tico.slice/tico-docker.slice/docker-1.scope";
        for tico in [false, true] {
            assert_eq!(pc.takes(tico, inside, Some(4)).await, Ok(Some(4 << 30)));
            let unkept = pc.takes_unkept(tico).await;
            assert!(unkept.is_err(), "its own command would have no limit");
        }
        for (elsewhere, limit) in [
            ("0::/system.slice/docker-1.scope", Some(4)),
            ("0::/", Some(4)),
            ("0::/tico.slice/tico-docker.slice-2/x", Some(4)),
            (inside, None),
        ] {
            assert!(
                pc.takes(false, elsewhere, limit).await.is_err(),
                "{elsewhere}"
            );
            assert_eq!(pc.takes(true, elsewhere, limit).await, Ok(None));
        }
        // A new computer has no image to start a container from: what its daemon is set to counts, with the slice there.
        std::fs::write(pc.dir.join("bare"), "").unwrap();
        for (parent, counts) in [
            ("system.slice", false),
            ("tico-docker.slice", true),
            ("/tico.slice/tico-docker.slice", true),
        ] {
            assert!(!counts || pc.takes(false, "", Some(4)).await.is_err());
            let set = json!({ "cgroup-parent": parent }).to_string();
            std::fs::write(pc.dir.join("daemon.json"), set).unwrap();
            let found = pc.takes(false, "", Some(4)).await;
            assert_eq!(found.ok(), counts.then_some(Some(4 << 30)), "{parent}");
            assert!(pc.takes(false, "", None).await.is_err());
            std::fs::remove_file(pc.dir.join("daemon.json")).unwrap();
        }
        std::fs::remove_file(pc.dir.join("bare")).unwrap();
        std::fs::write(pc.dir.join("stopped"), "").unwrap();
        assert!(pc.takes(true, "", None).await.is_err(), "no Docker answers");
        std::fs::remove_file(pc.dir.join("stopped")).unwrap();

        // A job's Compose project and what it labelled go when it ends; what was there before is never touched.
        let how = Keeping {
            parent: vec![],
            docker: true,
        };
        let ran = command(Path::new("/"), &composed, &how);
        let project = format!("tico-{id}");
        let named = ran
            .as_std()
            .get_envs()
            .any(|(k, v)| k == "COMPOSE_PROJECT_NAME" && v == Some(std::ffi::OsStr::new(&project)));
        assert!(named);
        let compose = format!("com.docker.compose.project={project}");
        let own = format!("tico.job={id}");
        pc.make("ps.foreign", "");
        pc.make("volume.data", "com.docker.compose.project=acme");
        pc.before(id).await.unwrap();
        pc.make("ps.web", &compose);
        pc.make("network.net", &compose);
        pc.make("volume.db", &compose);
        pc.make("ps.tool", &own);
        assert_eq!(pc.after().await, Some(0));
        assert_eq!(
            pc.holds(),
            ["ps.foreign,", "volume.data,com.docker.compose.project=acme"]
        );
        assert!(pc.admits().await);

        // The runner died under the next one, which left an unmarked container and volume. They stay, and close the
        // computer to Docker jobs until someone removes both.
        pc.before(id).await.unwrap();
        pc.make("ps.web", &compose);
        pc.make("ps.stray", "");
        pc.make("volume.cache", "");
        assert_eq!(pc.after().await, Some(2));
        assert!(!pc.holds().iter().any(|o| o.starts_with("ps.web")));
        assert!(!pc.admits().await && pc.before("next").await.is_err());
        std::fs::remove_file(pc.dir.join("held/ps.stray,")).unwrap();
        assert!(!pc.admits().await);
        // A Docker that does not answer proves nothing gone.
        std::fs::write(pc.dir.join("stopped"), "").unwrap();
        std::fs::remove_file(pc.dir.join("held/volume.cache,")).unwrap();
        assert!(!pc.admits().await);
        std::fs::remove_file(pc.dir.join("stopped")).unwrap();
        assert!(pc.admits().await, "it opens again by itself");
        assert_eq!(pc.before("next").await, Ok(()));
    }

    #[tokio::test]
    #[allow(clippy::await_holding_lock)] // held only to keep other tests' capabilities out of this one
    async fn a_docker_job_cut_off_from_its_hub_leaves_no_container_and_one_runs_at_a_time() {
        use crate::job_probes::tests::{tell, tell_docker, Fake};
        let id = id();
        let _turn = crate::lanes::holding();
        let (dir, pc) = (Folder::new(), Fake::new());
        pc.docker();
        // Docker jobs are taken with no limit of Docker's own, as on a Tico machine whose image sets none yet.
        tell_docker();
        let began = dir.0.join("began");
        let command = format!("touch {}; sleep 900", began.display());
        let docker = |id| -> ComputeJob {
            decode(serde_json::from_str(assignment(id, &command, AT, false, true)).unwrap())
                .unwrap()
        };
        let (mut here, _) = hub(&dir, vec![OK]).await;
        (here.computer, here.state) = (pc.computer.clone(), pc.state());
        here.keep = |_| {
            Ok(Keeping {
                parent: vec![],
                docker: true,
            })
        };
        for held in [id, "other"] {
            let mut inner = here.jobs.inner.lock().unwrap();
            inner.held.insert(held.into(), Held::default());
        }
        let (job, folder, stop) = (docker(id), here.root.join(id), Notify::new());
        let silence = async {
            let begins = async {
                while !began.exists() {
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            };
            let waited = tokio::time::timeout(Duration::from_secs(20), begins).await;
            assert!(waited.is_ok(), "it never began");
            pc.make("ps.web", &format!("com.docker.compose.project=tico-{id}"));
            pc.make("ps.tool", &format!("tico.job={id}"));
            assert!(!ready(&here, &docker("other")).await, "Docker is taken");
            assert_eq!(pc.holds().len(), 2, "and nobody touches what is in it");
            tokio::time::pause();
            tokio::time::advance(CUT_OFF).await;
            tokio::time::resume();
        };
        let running = start(&here, "x", &folder, &job, &stop);
        let both = async { tokio::join!(running, silence).0 };
        let ended = tokio::time::timeout(CUT_OFF + Duration::from_secs(60), both).await;
        assert!(matches!(ended, Ok(Ok(None))), "no end is known");
        assert!(pc.holds().is_empty(), "{:?}", pc.holds());

        // What it left unmarked closes Docker to the next one.
        here.jobs.note(id, |h| h.docker = false);
        pc.before(id).await.unwrap();
        pc.make("ps.stray", "");
        assert!(!ready(&here, &docker("other")).await);
        std::fs::remove_file(pc.dir.join("held/ps.stray,")).unwrap();
        assert!(ready(&here, &docker("other")).await);
        tell(Some(false));
        assert!(!ready(&here, &docker("other")).await, "closed to them all");
        tell(None);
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
