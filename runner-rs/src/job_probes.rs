//! What this computer proves about the Pool jobs it runs, before the hub places them by it (backend/compute_jobs.py).
//!
//! - A job without Docker is kept apart (`PLAIN`) when it starts in the memory slice that turns and jobs share
//!   (crate::turn_limits) and its user cannot reach Docker: no Docker socket or local port answers it, nor does Docker
//!   through `docker` or `sudo`. A container started from such a job would hold memory that no limit of the job counts.
//!   Until a computer passes, its jobs run as they did before (`crate::jobs::CAPABILITY`).
//! - Where such jobs run as a user of their own (crate::job_user), that user is what is looked at, from inside: a command
//!   started just as a job is (`PROBE`), which must not reach the runner's registration, state or home either. Until it
//!   passes, no job runs as that user.
//! - A Docker job is taken where the daemon puts containers in `tico-docker.slice`, which has a memory limit of its own,
//!   checked with a container, or by what the daemon is set to while it has no image to start one from. Nothing here
//!   makes that slice or sets up the daemon: that takes root, so it comes with the computer.
//! - A Tico machine (crate::cloud_machine) whose image does not set that up takes Docker jobs all the same, with no limit
//!   to report: one at a time, its command in the shared slice, and what it leaves removed or counted as anywhere else.
//! - The limits stop work that uses more than was expected. They do not hold a command that sets out to leave them: it
//!   runs as the user whose systemd manager keeps them.
//! - What a Docker job leaves in Docker is removed by its Compose project and its `tico.job` label. Any other container,
//!   network or volume that appeared while it ran and is still there closes this computer to Docker jobs: an agent's turn
//!   or a person may have made it. Only an unnamed volume that no container uses is removed as well (`clear`), since many
//!   images make one. That is worked out again from what Docker lists at each heartbeat, so it opens again once they are
//!   gone.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::job_user::JobUser;
use crate::turn_limits;

/// The capability of a computer that keeps jobs without Docker apart.
pub const PLAIN: &str = "compute_jobs_v2";
const EVERY: Duration = Duration::from_secs(300);
/// A command that does not answer by then proves nothing.
const ANSWER: Duration = Duration::from_secs(if cfg!(test) { 60 } else { 10 });
/// How long the first heartbeat waits for the first look.
const FIRST: Duration = Duration::from_secs(20);
const PROBE_NAME: &str = "tico-probe-";

/// One look at this computer: the memory limit jobs share with turns, or why a job without Docker is not kept apart;
/// and Docker's own limit if it has one, or why no Docker job is taken.
#[derive(Clone, Debug)]
struct Look {
    /// Whom `plain` is about, where that is a user of its own.
    user: Option<JobUser>,
    work: Option<u64>,
    plain: Result<(), String>,
    docker: Result<Option<u64>, String>,
}

/// What the last heartbeat told the hub, so a job placed by it is started by the same.
static TOLD: Mutex<Option<Look>> = Mutex::new(None);
static NEXT: Mutex<Option<Look>> = Mutex::new(None);
static LOOKED: Mutex<Option<Instant>> = Mutex::new(None);
static LOOKING: AtomicBool = AtomicBool::new(false);
/// One at a time reads and writes what is known of leftovers.
static LEFTOVERS: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// Whether a job without Docker is kept apart here.
pub fn plain() -> bool {
    TOLD.lock()
        .unwrap()
        .as_ref()
        .is_some_and(|l| l.plain.is_ok())
}

/// The user of its own that the hub was told is kept apart. Jobs run as no other: one whose `sudo` is not set up can fail
/// every job, or change what goes through it.
pub fn proved() -> Option<JobUser> {
    let told = TOLD.lock().unwrap();
    told.as_ref().filter(|l| l.plain.is_ok())?.user.clone()
}

/// Whether a job without Docker that runs as `user` is still what the hub was told of.
pub fn stands(user: Option<&JobUser>) -> bool {
    proved().as_ref() == user
}

/// Whether Docker jobs are taken here.
pub fn takes_docker() -> bool {
    TOLD.lock()
        .unwrap()
        .as_ref()
        .is_some_and(|l| l.docker.is_ok())
}

/// Whether the heartbeat says `PLAIN`.
pub fn offers() -> bool {
    crate::jobs::RUNS_HERE && crate::fallback::server_takes_compute_jobs() && plain()
}

/// `readiness.compute` for this heartbeat. `docker_job`: one runs here now, so what it made is not left over yet.
/// `config`: the runner's registration, which holds its token.
pub async fn report(state: &Path, config: &Path, closing: bool, docker_job: bool) -> Value {
    if LOOKED
        .lock()
        .unwrap()
        .is_none_or(|at| at.elapsed() >= EVERY)
        && !LOOKING.swap(true, Ordering::SeqCst)
    {
        *LOOKED.lock().unwrap() = Some(Instant::now());
        let mut computer = Computer::this();
        // Whole paths: the job user looks from another folder, where a relative one names nothing.
        computer.secrets = [config, state, Path::new(&computer.home)]
            .into_iter()
            .filter(|p| *p != Path::new("/"))
            .map(|p| std::path::absolute(p).unwrap_or_else(|_| p.into()))
            .collect();
        let look = tokio::spawn(async move {
            let seen = look(&computer).await;
            *NEXT.lock().unwrap() = Some(seen);
            LOOKING.store(false, Ordering::SeqCst);
        });
        if TOLD.lock().unwrap().is_none() {
            let _ = tokio::time::timeout(FIRST, look).await;
        }
    }
    let next = NEXT.lock().unwrap().take();
    if next.is_some() {
        *TOLD.lock().unwrap() = next;
    }
    let told = TOLD.lock().unwrap().clone();
    let left = match docker_job {
        true => Some(0),
        false => after(&Computer::this(), state).await,
    };
    said(told, left, closing)
}

/// `left`: how many leftovers Docker still lists, None when it did not answer.
fn said(look: Option<Look>, left: Option<usize>, closing: bool) -> Value {
    let look = look.unwrap_or(Look {
        user: None,
        work: None,
        plain: Err("not checked yet".into()),
        docker: Err("not checked yet".into()),
    });
    let why = look.plain.as_ref().err().cloned().unwrap_or_default();
    json!({
        "plain": look.plain.is_ok(),
        "why": why.chars().take(200).collect::<String>(),
        "docker": look.docker.is_ok() && left == Some(0),
        "residue": left.unwrap_or(0),
        "closing": closing,
        "work_bytes": look.work,
        "docker_bytes": look.docker.ok().flatten(),
    })
}

async fn look(computer: &Computer) -> Look {
    let work = turn_limits::work_bytes();
    let tico = crate::cloud_machine::detected();
    Look {
        user: computer.user.clone(),
        plain: kept_apart(computer, &work).await,
        docker: with_docker(computer, tico, &work, turn_limits::docker_bytes()).await,
        work: work.ok(),
    }
}

/// Where a job's user could find Docker on this computer.
#[derive(Clone)]
pub struct Computer {
    path: String,
    home: String,
    docker_host: Option<String>,
    sockets: Vec<PathBuf>,
    ports: Vec<u16>,
    /// What this computer's own daemon is set to.
    daemon: PathBuf,
    /// Whom its jobs without Docker run as, where that is a user of its own.
    pub user: Option<JobUser>,
    /// What only the runner reads or enters.
    secrets: Vec<PathBuf>,
}

const VERSION: [&str; 3] = ["version", "--format", "{{.Server.Version}}"];

impl Computer {
    pub fn this() -> Computer {
        let var = |name: &str| std::env::var(name).ok().filter(|v| !v.is_empty());
        let home = var("HOME").unwrap_or_else(|| "/".into());
        // SAFETY: geteuid has no preconditions.
        let own = format!("/run/user/{}", unsafe { libc::geteuid() });
        let mut sockets: Vec<PathBuf> = [
            "/var/run/docker.sock",
            "/run/docker.sock",
            "/run/containerd/containerd.sock",
            "/run/podman/podman.sock",
        ]
        .map(PathBuf::from)
        .into();
        sockets.extend([
            Path::new(&own).join("docker.sock"),
            Path::new(&own).join("podman/podman.sock"),
            Path::new(&home).join(".docker/run/docker.sock"),
        ]);
        Computer {
            path: var("PATH").unwrap_or_default(),
            docker_host: var("DOCKER_HOST"),
            home,
            sockets,
            ports: vec![2375, 2376],
            daemon: "/etc/docker/daemon.json".into(),
            user: JobUser::detect(),
            secrets: vec![],
        }
    }

    fn which(&self, name: &str) -> Option<PathBuf> {
        crate::env::which(name, &self.path)
    }

    /// Run `program` as a job's user with this HOME: its output, None when it failed, or why there is no answer.
    async fn ask(
        &self,
        program: &Path,
        args: &[&str],
        home: &str,
    ) -> Result<Option<String>, String> {
        let mut cmd = crate::isolation::command(program);
        cmd.args(args)
            .env_clear()
            .env("PATH", &self.path)
            .env("HOME", home)
            .envs(self.docker_host.iter().map(|h| ("DOCKER_HOST", h)))
            .stdin(std::process::Stdio::null())
            .kill_on_drop(true);
        let name = program.file_name().unwrap_or_default().to_string_lossy();
        match tokio::time::timeout(ANSWER, cmd.output()).await {
            Err(_) => Err(format!(
                "{name} did not answer within {} s",
                ANSWER.as_secs()
            )),
            Ok(Err(e)) => Err(format!("{name}: {e}")),
            Ok(Ok(out)) => Ok(out
                .status
                .success()
                .then(|| String::from_utf8_lossy(&out.stdout).into_owned())),
        }
    }

    /// What `docker <args>` prints, reached as a job reaches it: not through a context the runner's own HOME names.
    async fn docker(&self, args: &[&str]) -> Option<String> {
        self.ask(&self.which("docker")?, args, "/").await.ok()?
    }

    /// Whether the daemon's settings put its containers in Docker's slice.
    fn set_to_slice(&self) -> bool {
        let read = std::fs::read(&self.daemon).ok();
        let doc: Option<Value> = read.and_then(|b| serde_json::from_slice(&b).ok());
        let parent = doc.as_ref().and_then(|d| d["cgroup-parent"].as_str());
        // By its name with Docker's systemd driver, by its path with the other one.
        self.docker_host.is_none()
            && parent.is_some_and(|p| {
                p == turn_limits::DOCKER_SLICE
                    || turn_limits::DOCKER_SLICE.rsplit('/').next() == Some(p)
            })
    }
}

/// Whether a job without Docker is kept apart: `work` is the memory it would share with turns.
async fn kept_apart(computer: &Computer, work: &Result<u64, String>) -> Result<(), String> {
    work.clone()?;
    if crate::isolation::enabled() {
        return Err("its jobs run as another user than its runner".into());
    }
    if let Some(user) = &computer.user {
        return user_kept_apart(computer, user).await;
    }
    for socket in &computer.sockets {
        if tokio::net::UnixStream::connect(socket).await.is_ok() {
            return Err(format!("a job reaches Docker at {}", socket.display()));
        }
    }
    for port in &computer.ports {
        let there = tokio::net::TcpStream::connect(("127.0.0.1", *port));
        if matches!(tokio::time::timeout(ANSWER, there).await, Ok(Ok(_))) {
            return Err(format!("a job reaches Docker at port {port}"));
        }
    }
    if let Some(docker) = computer.which("docker") {
        if computer
            .ask(&docker, &VERSION, &computer.home)
            .await?
            .is_some()
        {
            return Err("a job reaches Docker with docker".into());
        }
    }
    if let Some(sudo) = computer.which("sudo") {
        // `-l` answers without a password when any command may be run without one.
        let docker = [["-n", "docker"].as_slice(), VERSION.as_slice()].concat();
        for args in [
            ["-n", "true"].as_slice(),
            ["-n", "-l"].as_slice(),
            docker.as_slice(),
        ] {
            if computer.ask(&sudo, args, &computer.home).await?.is_some() {
                return Err("a job reaches Docker with sudo".into());
            }
        }
    }
    Ok(())
}

/// What `user` can reach from where its jobs run: prints `ok`, or why it is not kept apart. It uses only the system's
/// Python, since the user cannot run the runner's own program. No answer within `ANSWER` proves nothing.
const PROBE: &str = r#"
import json, os, shutil, signal, socket, subprocess, sys
signal.alarm(10)
q = json.loads(sys.argv[1])
def no(why):
    print(why)
    sys.exit()
def works(*argv):
    path = shutil.which(argv[0])
    quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    return bool(path) and subprocess.run([path, *argv[1:]], **quiet).returncode == 0
if set(os.getresuid()) != {q["uid"]} or {*os.getresgid(), *os.getgroups()} != {q["gid"]}:
    no("a job runs as user %s in groups %s" % (os.getuid(), os.getgroups()))
status = dict(line.split(":	", 1) for line in open("/proc/self/status").read().splitlines() if ":	" in line)
if status["NoNewPrivs"] != "1" or int(status["CapPrm"], 16) or int(status["CapEff"], 16):
    no("a job may gain privileges")
if any(os.isatty(fd) for fd in (0, 1, 2)):
    no("a job gets a terminal from sudo, which changes the files that pass through it")
if "/tico-work.slice/%s-" % q["scope"] not in open("/proc/self/cgroup").read():
    no("a job leaves its memory limit when it changes user")
for path in q["sockets"]:
    try:
        socket.socket(socket.AF_UNIX).connect(path)
    except (FileNotFoundError, NotADirectoryError, PermissionError, ConnectionRefusedError):
        continue
    no("a job reaches Docker at " + path)
for port in q["ports"]:
    try:
        socket.create_connection(("127.0.0.1", port), 2)
    except OSError:
        continue
    no("a job reaches Docker at port %s" % port)
docker = ["docker", *q["docker"]]
if works(*docker):
    no("a job reaches Docker with docker")
if any(works("sudo", "-n", *argv) for argv in (["true"], ["-l"], docker)):
    no("a job may use sudo")
for path in q["secrets"]:
    if any(os.access(path, how) for how in (os.R_OK, os.W_OK, os.X_OK)):
        no("a job reaches " + path)
if not os.access(q["root"], os.W_OK | os.X_OK):
    no("a job cannot write in " + q["root"])
print("ok")
"#;

/// Whether `user` is kept apart, seen by a command that is started as its jobs are.
async fn user_kept_apart(computer: &Computer, user: &JobUser) -> Result<(), String> {
    // What a job left is found by its folder's name.
    std::fs::read_dir(&user.root).map_err(|e| format!("{}: {e}", user.root.display()))?;
    // This process's own: another runner of this user may look at the same time.
    let id = format!("probe{}", std::process::id());
    let parent = turn_limits::job_prefix(&id, 256 << 20, true).ok_or("its jobs have no scope")?;
    let own = PathBuf::from(format!("/run/user/{}", user.uid));
    let mut sockets = computer.sockets.clone();
    sockets.extend(["docker.sock", "podman/podman.sock"].map(|s| own.join(s)));
    let asked = json!({
        "uid": user.uid, "gid": user.gid, "scope": turn_limits::job_stem(&id), "sockets": sockets,
        "ports": computer.ports, "docker": VERSION, "secrets": computer.secrets, "root": user.root,
    });
    let path = crate::job_user::path(&computer.path, &computer.home);
    let mut env = vec![("PATH", path.into()), ("HOME", "/".into())];
    env.extend(
        computer
            .docker_host
            .iter()
            .map(|h| ("DOCKER_HOST", h.into())),
    );
    let mut probe = user.start(&parent, &env, "/usr/bin/python3");
    probe
        .args(["-I", "-S", "-c", PROBE, &asked.to_string()])
        .stdin(std::process::Stdio::null())
        .kill_on_drop(true);
    let answer = tokio::time::timeout(ANSWER * 2, probe.output()).await;
    // What of it still runs is no process the runner may signal.
    turn_limits::kill_job(&id);
    let out = answer
        .map_err(|_| "a command as the job user did not end".to_string())?
        .map_err(|e| e.to_string())?;
    let said = String::from_utf8_lossy(&out.stdout).trim().to_string();
    match (out.status.success(), said.as_str()) {
        (true, "ok") => Ok(()),
        (true, why) if !why.is_empty() => Err(why.into()),
        _ => {
            let why = String::from_utf8_lossy(&out.stderr);
            let why = why.trim().lines().last().unwrap_or("no answer");
            Err(format!("the job user could not be checked: {why}"))
        }
    }
}

/// Docker's own memory limit where Docker jobs are taken, None on a machine of `tico` that has none yet, or why they are
/// not taken. `work`: the limit their commands run under.
async fn with_docker(
    computer: &Computer,
    tico: bool,
    work: &Result<u64, String>,
    limit: Result<u64, String>,
) -> Result<Option<u64>, String> {
    work.clone()?;
    let why = match capped(computer, limit).await {
        Ok(bytes) => return Ok(Some(bytes)),
        Err(why) => why,
    };
    if !tico {
        return Err(why);
    }
    match computer.docker(&VERSION).await {
        Some(_) => Ok(None),
        None => Err("Docker does not answer".into()),
    }
}

/// Docker's memory limit, once a container started here is seen under it. `limit`: what its slice says.
async fn capped(computer: &Computer, limit: Result<u64, String>) -> Result<u64, String> {
    let limit = limit?;
    let listed = [
        "images",
        "--no-trunc",
        "--format",
        "{{.ID}} {{.Repository}}:{{.Tag}}",
    ];
    let images = computer
        .docker(&listed)
        .await
        .ok_or("Docker does not answer")?;
    let wanted = std::env::var("TICO_RUNNER_PROBE_IMAGE").ok();
    let Some(image) = crate::readiness_extra::pick_image(&images, wanted.as_deref()) else {
        // A new computer holds no image, and none is pulled to look: the first job brings one, and the next look uses it.
        return match images.trim().is_empty() && computer.set_to_slice() {
            true => Ok(limit),
            false => Err("Docker has no image to check with".into()),
        };
    };
    let name = format!("{PROBE_NAME}{}", uuid::Uuid::new_v4().simple());
    // With the computer's cgroup namespace the container reads its place as the computer sees it.
    let run = [
        "run",
        "--rm",
        "--name",
        &name,
        "--label",
        crate::readiness_extra::PROBE_LABEL,
        "--network",
        "none",
        "--cgroupns",
        "host",
        "--entrypoint",
        "cat",
        &image,
        "/proc/self/cgroup",
    ];
    let Some(cgroup) = computer.docker(&run).await else {
        let _ = computer.docker(&["rm", "-fv", &name]).await;
        return Err("Docker started no container".into());
    };
    let inside = format!("0::{}/", turn_limits::DOCKER_SLICE);
    if !cgroup.lines().any(|l| l.starts_with(&inside)) {
        return Err(format!(
            "Docker's containers are not in {}",
            turn_limits::DOCKER_SLICE
        ));
    }
    Ok(limit)
}

/// What Docker holds for the jobs run here. Kept on disk: a runner that stopped under a Docker job still has to find
/// what that job left.
#[derive(Default, Deserialize, Serialize)]
struct Leftovers {
    /// The Docker job started last and what Docker held before it, until what it left is known.
    job: Option<String>,
    before: BTreeSet<String>,
    left: BTreeSet<String>,
}

impl Leftovers {
    fn file(state: &Path) -> PathBuf {
        state.join("docker-jobs.json")
    }

    fn read(state: &Path) -> Leftovers {
        std::fs::read(Self::file(state))
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default()
    }

    fn save(&self, state: &Path) -> std::io::Result<()> {
        if self.job.is_none() && self.left.is_empty() {
            return match std::fs::remove_file(Self::file(state)) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
                _ => Ok(()),
            };
        }
        save(&Self::file(state), &serde_json::to_vec(self)?)
    }
}

/// Write a file whole or not at all, and have it survive a computer that stops right after.
pub fn save(file: &Path, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write as _;
    use std::os::unix::fs::OpenOptionsExt as _;
    let new = file.with_extension("new");
    let mut out = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&new)?;
    out.write_all(bytes)?;
    out.sync_all()?;
    std::fs::rename(&new, file)
}

/// Every container, network and volume Docker holds, but the runner's own probes; None when it does not answer.
async fn objects(computer: &Computer) -> Option<BTreeSet<String>> {
    let mut all = BTreeSet::new();
    let listings: [&[&str]; 3] = [
        &["ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
        &["network", "ls", "--no-trunc", "--format", "{{.ID}}"],
        &["volume", "ls", "--format", "{{.Name}}"],
    ];
    for args in listings {
        for line in computer.docker(args).await?.lines() {
            let (id, name) = line.trim().split_once(' ').unwrap_or((line.trim(), ""));
            if !id.is_empty() && !name.starts_with(PROBE_NAME) {
                all.insert(format!("{} {id}", args[0]));
            }
        }
    }
    Some(all)
}

/// The Compose project of a job, which names what `docker compose` makes for it.
pub fn project(id: &str) -> String {
    format!("tico-{id}")
}

/// Remove what is marked as job `id`'s: containers first, since they hold the others.
async fn remove(computer: &Computer, id: &str) {
    let marks = [
        format!("label=com.docker.compose.project={}", project(id)),
        format!("label=tico.job={id}"),
    ];
    let kinds: [(&[&str], &[&str]); 3] = [
        (&["ps", "-aq"], &["rm", "-fv"]),
        (&["network", "ls", "-q"], &["network", "rm"]),
        (&["volume", "ls", "-q"], &["volume", "rm", "-f"]),
    ];
    for (list, remove) in kinds {
        for mark in &marks {
            let found = computer
                .docker(&[list, &["--filter", mark]].concat())
                .await
                .unwrap_or_default();
            let ids: Vec<&str> = found.split_whitespace().collect();
            if !ids.is_empty() {
                computer.docker(&[remove, &ids].concat()).await;
            }
        }
    }
}

/// Remove the unnamed volumes of `left` that no container uses, and nothing else: whose the rest is, Docker does not say.
/// Without `-f`, Docker itself keeps a volume that came into use since.
async fn clear(computer: &Computer, left: &BTreeSet<String>) {
    let unused = [
        "volume",
        "ls",
        "-q",
        "--filter",
        "dangling=true",
        "--filter",
        "label=com.docker.volume.anonymous",
    ];
    let found = computer.docker(&unused).await.unwrap_or_default();
    let ours = |v: &&str| left.contains(&format!("volume {v}"));
    let volumes: Vec<&str> = found.split_whitespace().filter(ours).collect();
    if !volumes.is_empty() {
        let remove = ["volume", "rm"];
        computer
            .docker(&[remove.as_slice(), volumes.as_slice()].concat())
            .await;
    }
}

/// Remember what Docker holds before job `id` starts in it. An error: Docker does not answer, or an earlier job left
/// something in it.
pub async fn before(computer: &Computer, state: &Path, id: &str) -> Result<(), String> {
    match after(computer, state).await {
        Some(0) => {}
        Some(n) => return Err(format!("an earlier job left {n} things in Docker")),
        None => return Err("Docker does not answer".into()),
    }
    let _one = LEFTOVERS.lock().await;
    let now = objects(computer).await.ok_or("Docker does not answer")?;
    let noted = Leftovers {
        job: Some(id.into()),
        before: now,
        ..Leftovers::default()
    };
    noted.save(state).map_err(|e| e.to_string())
}

/// Once the last Docker job has ended, remove what it marked as its own and the unused unnamed volumes it left (`clear`),
/// and count what else it left; None when Docker does not answer.
pub async fn after(computer: &Computer, state: &Path) -> Option<usize> {
    let _one = LEFTOVERS.lock().await;
    let mut known = Leftovers::read(state);
    if known.job.is_none() && known.left.is_empty() {
        return Some(0);
    }
    if let Some(id) = &known.job {
        remove(computer, id).await;
    }
    let mut now = objects(computer).await?;
    if known.job.take().is_some() {
        known.left.extend(now.difference(&known.before).cloned());
        known.before.clear();
    }
    known.left.retain(|o| now.contains(o));
    // Kept before `clear`: what others make in Docker from here on is never taken for the job's.
    known.save(state).ok()?;
    if known.left.is_empty() {
        return Some(0);
    }
    clear(computer, &known.left).await;
    now = objects(computer).await?;
    known.left.retain(|o| now.contains(o));
    known.save(state).ok()?;
    Some(known.left.len())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// A computer whose `docker` and `sudo` are scripts. Docker's objects are files under `held`, named `kind.id,label`.
    /// A container labelled `uses=<id>` holds the volume of that id.
    pub(crate) struct Fake {
        pub dir: PathBuf,
        pub computer: Computer,
    }

    const DOCKER: &str = r#"#!/bin/sh
cd "$(dirname "$0")/../held" || exit 9
[ -e ../stopped ] && exit 1
list() { for f in "$1".*; do [ -e "$f" ] || continue; f=${f#"$1".}
  case "$f" in *",$2"*) echo "${f%%,*}";; esac; done; }
used() { for f in ps.*,uses="$1"; do [ -e "$f" ] && return 0; done; return 1; }
gone() { kind=$1; shift; for id in "$@"; do
  [ "$kind" = volume ] && used "$id" || rm -f "$kind.$id",*; done; }
case "$*" in
  "version "*) echo 27.0;;
  "images "*) [ -e ../bare ] || echo "sha256:1 busybox:latest";;
  "run "*) cat ../place;;
  "ps -a "*) list ps "";;
  "ps -aq"*) list ps "${4#label=}";;
  "network ls"*) [ "$3" = -q ] && list network "${5#label=}" || list network "";;
  "volume ls -q --filter dangling=true"*) for id in $(list volume "${7#label=}"); do
    used "$id" || echo "$id"; done;;
  "volume ls"*) [ "$3" = -q ] && list volume "${5#label=}" || list volume "";;
  "rm -fv"*) shift 2; gone ps "$@";;
  "network rm"*) shift 2; gone network "$@";;
  "volume rm"*) shift 2; [ "$1" = -f ] && shift; gone volume "$@";;
  *) exit 8;;
esac
"#;

    impl Fake {
        pub(crate) fn new() -> Fake {
            let dir = std::env::temp_dir().join(format!("probe-{}", uuid::Uuid::new_v4().simple()));
            for part in ["bin", "held", "state"] {
                std::fs::create_dir_all(dir.join(part)).unwrap();
            }
            let bin = dir.join("bin");
            let path = format!("{}:/usr/bin:/bin", bin.display());
            let computer = Computer {
                path,
                home: "/".into(),
                docker_host: None,
                sockets: vec![dir.join("docker.sock")],
                ports: vec![],
                daemon: dir.join("daemon.json"),
                user: None,
                secrets: vec![],
            };
            let fake = Fake { dir, computer };
            // Both stand in front of the ones the computer that runs the test may have.
            fake.sudo("exit 1");
            crate::util::write_script(&fake.dir.join("bin/docker"), "#!/bin/sh\nexit 1\n");
            fake
        }

        pub(crate) fn sudo(&self, does: &str) {
            let script = format!("#!/bin/sh\n{does}\n");
            crate::util::write_script(&self.dir.join("bin/sudo"), &script);
        }

        pub(crate) fn docker(&self) {
            crate::util::write_script(&self.dir.join("bin/docker"), DOCKER);
        }

        pub(crate) fn state(&self) -> PathBuf {
            self.dir.join("state")
        }

        pub(crate) fn make(&self, object: &str, label: &str) {
            std::fs::write(self.dir.join("held").join(format!("{object},{label}")), "").unwrap();
        }

        pub(crate) fn holds(&self) -> Vec<String> {
            let mut names: Vec<String> = std::fs::read_dir(self.dir.join("held"))
                .unwrap()
                .map(|e| e.unwrap().file_name().into_string().unwrap())
                .collect();
            names.sort();
            names
        }

        pub(crate) async fn plain(&self, work: Result<u64, String>) -> Result<(), String> {
            kept_apart(&self.computer, &work).await
        }

        /// Whether Docker jobs are taken where a container is seen at `place` and Docker's slice allows `limit` GB.
        pub(crate) async fn takes(
            &self,
            tico: bool,
            place: &str,
            limit: Option<u64>,
        ) -> Result<Option<u64>, String> {
            std::fs::write(self.dir.join("place"), place).unwrap();
            let limit = limit.map(|gb| gb << 30).ok_or("no slice".into());
            with_docker(&self.computer, tico, &Ok(8 << 30), limit).await
        }

        /// The same without the slice a Docker job's own command runs in.
        pub(crate) async fn takes_unkept(&self, tico: bool) -> Result<Option<u64>, String> {
            with_docker(&self.computer, tico, &Err("no slice".into()), Ok(4 << 30)).await
        }

        pub(crate) async fn before(&self, id: &str) -> Result<(), String> {
            before(&self.computer, &self.state(), id).await
        }

        pub(crate) async fn after(&self) -> Option<usize> {
            after(&self.computer, &self.state()).await
        }

        /// The `docker` this computer's heartbeat says, for what it has left, where Docker has no limit to report.
        pub(crate) async fn admits(&self) -> bool {
            let said = said(Some(seen(Ok(()), Ok(None))), self.after().await, false);
            assert_eq!(said["docker_bytes"], Value::Null);
            said["docker"] == true
        }
    }

    impl Drop for Fake {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn seen(plain: Result<(), String>, docker: Result<Option<u64>, String>) -> Look {
        Look {
            user: None,
            work: Some(1 << 30),
            plain,
            docker,
        }
    }

    /// Say what this computer proved, for a test of what goes by it.
    pub(crate) fn tell(plain: Option<bool>) {
        let no = || "no".to_string();
        *TOLD.lock().unwrap() = plain.map(|ok| seen(ok.then_some(()).ok_or_else(no), Err(no())));
    }

    /// Say whether `user` was proved to be kept apart here.
    pub(crate) fn tell_user(user: &JobUser, plain: Result<(), String>) {
        let user = Some(user.clone());
        *TOLD.lock().unwrap() = Some(Look {
            user,
            ..seen(plain, Err("no".into()))
        });
    }

    /// Say that Docker jobs are taken here, with no limit of Docker's own.
    pub(crate) fn tell_docker() {
        *TOLD.lock().unwrap() = Some(seen(Err("a job reaches Docker".into()), Ok(None)));
    }

    /// What Docker labels a volume that an image asked for and nobody named.
    const UNNAMED: &str = "com.docker.volume.anonymous=";

    #[tokio::test]
    async fn an_unnamed_volume_of_a_docker_job_goes_once_no_container_uses_it() {
        let pc = Fake::new();
        pc.docker();
        pc.make("volume.earlier", UNNAMED);
        pc.before("a").await.unwrap();
        pc.make("ps.db", "tico.job=a");
        pc.make("volume.made", UNNAMED);
        assert_eq!(pc.after().await, Some(0));
        assert_eq!(pc.holds(), [format!("volume.earlier,{UNNAMED}")]);
        assert!(!Leftovers::file(&pc.state()).exists());

        // Someone else's container holds the next one: both stay and count until that container is gone.
        pc.before("b").await.unwrap();
        pc.make("volume.made", UNNAMED);
        pc.make("ps.theirs", "uses=made");
        assert_eq!(pc.after().await, Some(2));
        assert_eq!(pc.holds().len(), 3);
        std::fs::remove_file(pc.dir.join("held/ps.theirs,uses=made")).unwrap();
        assert_eq!(pc.after().await, Some(0));
        assert_eq!(pc.holds(), [format!("volume.earlier,{UNNAMED}")]);
    }

    #[tokio::test]
    async fn a_computer_closed_by_an_unnamed_volume_opens_by_itself() {
        let pc = Fake::new();
        pc.docker();
        pc.make("volume.stuck", UNNAMED);
        pc.make("volume.other", UNNAMED);
        let noted = r#"{"job":null,"before":[],"left":["volume stuck"]}"#;
        std::fs::write(Leftovers::file(&pc.state()), noted).unwrap();
        assert_eq!(pc.after().await, Some(0));
        // Not noted as a job's, so not touched, though nothing uses it either.
        assert_eq!(pc.holds(), [format!("volume.other,{UNNAMED}")]);
        assert!(!Leftovers::file(&pc.state()).exists());
        assert!(pc.admits().await);
    }

    #[tokio::test]
    async fn what_a_turn_made_in_docker_during_a_job_is_kept() {
        let pc = Fake::new();
        pc.docker();
        pc.before("a").await.unwrap();
        for object in ["network.net", "ps.web", "volume.data"] {
            pc.make(object, "");
        }
        pc.make("volume.made", UNNAMED);
        assert_eq!(pc.after().await, Some(3));
        assert_eq!(pc.holds(), ["network.net,", "ps.web,", "volume.data,"]);
        assert!(!pc.admits().await);
    }
}
