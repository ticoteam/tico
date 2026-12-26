//! What this computer proves about the Pool jobs it runs, before the hub places them by it (backend/compute_jobs.py).
//!
//! - A job without Docker is kept apart (`PLAIN`) when it starts in the memory slice that turns and jobs share
//!   (crate::turn_limits) and its user cannot reach Docker: no Docker socket or local port answers it, nor does Docker
//!   through `docker` or `sudo`. A container started from such a job would hold memory that no limit of the job counts.
//!   Until a computer passes, its jobs run as they did before (`crate::jobs::CAPABILITY`).
//! - A Docker job is taken only where the daemon puts containers in `tico-docker.slice`, which has a memory limit of its
//!   own, checked with a container. Nothing here makes that slice or sets up the daemon: that takes root, so it comes
//!   with the computer.
//! - The limits stop work that uses more than was expected. They do not hold a command that sets out to leave them: it
//!   runs as the user whose systemd manager keeps them.
//! - What a Docker job leaves in Docker is removed by its Compose project and its `tico.job` label. Any other container,
//!   network or volume that appeared while it ran and is still there closes this computer to Docker jobs. That is worked
//!   out again from what Docker lists at each heartbeat, so it opens again once they are gone.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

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
/// and Docker's own limit, where it has one.
#[derive(Clone, Debug)]
struct Look {
    work: Option<u64>,
    plain: Result<(), String>,
    docker: Option<u64>,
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

/// Whether Docker has a memory limit of its own here.
pub fn capped_docker() -> bool {
    TOLD.lock()
        .unwrap()
        .as_ref()
        .is_some_and(|l| l.docker.is_some())
}

/// Whether the heartbeat says `PLAIN`.
pub fn offers() -> bool {
    crate::jobs::RUNS_HERE && crate::fallback::server_takes_compute_jobs() && plain()
}

/// `readiness.compute` for this heartbeat. `docker_job`: one runs here now, so what it made is not left over yet.
pub async fn report(state: &Path, closing: bool, docker_job: bool) -> Value {
    if LOOKED
        .lock()
        .unwrap()
        .is_none_or(|at| at.elapsed() >= EVERY)
        && !LOOKING.swap(true, Ordering::SeqCst)
    {
        *LOOKED.lock().unwrap() = Some(Instant::now());
        let look = tokio::spawn(async {
            let seen = look(&Computer::this()).await;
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
        false => settle(&Computer::this(), state).await,
    };
    said(told, left, closing)
}

/// `left`: how many leftovers Docker still lists, None when it did not answer.
fn said(look: Option<Look>, left: Option<usize>, closing: bool) -> Value {
    let look = look.unwrap_or(Look {
        work: None,
        plain: Err("not checked yet".into()),
        docker: None,
    });
    let why = look.plain.as_ref().err().cloned().unwrap_or_default();
    json!({
        "plain": look.plain.is_ok(),
        "why": why.chars().take(200).collect::<String>(),
        "docker": look.docker.is_some() && left == Some(0),
        "residue": left.unwrap_or(0),
        "closing": closing,
        "work_bytes": look.work,
        "docker_bytes": look.docker,
    })
}

async fn look(computer: &Computer) -> Look {
    let work = turn_limits::work_bytes();
    Look {
        plain: kept_apart(computer, &work).await,
        docker: capped(computer, turn_limits::docker_bytes()).await.ok(),
        work: work.ok(),
    }
}

/// Where a job's user could find Docker on this computer.
struct Computer {
    path: String,
    home: String,
    docker_host: Option<String>,
    sockets: Vec<PathBuf>,
    ports: Vec<u16>,
}

impl Computer {
    fn this() -> Computer {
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
}

/// Whether a job without Docker is kept apart: `work` is the memory it would share with turns.
async fn kept_apart(computer: &Computer, work: &Result<u64, String>) -> Result<(), String> {
    work.clone()?;
    if crate::isolation::enabled() {
        return Err("its jobs run as another user than its runner".into());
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
    let version = ["version", "--format", "{{.Server.Version}}"];
    if let Some(docker) = computer.which("docker") {
        if computer
            .ask(&docker, &version, &computer.home)
            .await?
            .is_some()
        {
            return Err("a job reaches Docker with docker".into());
        }
    }
    if let Some(sudo) = computer.which("sudo") {
        // `-l` answers without a password when any command may be run without one.
        let docker = [["-n", "docker"].as_slice(), version.as_slice()].concat();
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
    let image = crate::readiness_extra::pick_image(&images, wanted.as_deref())
        .ok_or("Docker has no image to check with")?;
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

/// Remember what Docker holds before job `id` starts in it. An error: Docker does not answer, or an earlier job left
/// something in it.
pub async fn before(state: &Path, id: &str) -> Result<(), String> {
    note_before(&Computer::this(), state, id).await
}

async fn note_before(computer: &Computer, state: &Path, id: &str) -> Result<(), String> {
    match settle(computer, state).await {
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

/// Remove what the last Docker job marked as its own, once it has ended, and count what else it left; None when Docker
/// does not answer.
pub async fn after(state: &Path) -> Option<usize> {
    settle(&Computer::this(), state).await
}

async fn settle(computer: &Computer, state: &Path) -> Option<usize> {
    let _one = LEFTOVERS.lock().await;
    let mut known = Leftovers::read(state);
    if known.job.is_none() && known.left.is_empty() {
        return Some(0);
    }
    if let Some(id) = &known.job {
        remove(computer, id).await;
    }
    let now = objects(computer).await?;
    if known.job.take().is_some() {
        known.left.extend(now.difference(&known.before).cloned());
        known.before.clear();
    }
    known.left.retain(|o| now.contains(o));
    known.save(state).ok()?;
    Some(known.left.len())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// A computer whose `docker` and `sudo` are scripts. Docker's objects are files under `held`, named `kind.id,label`.
    pub(crate) struct Fake {
        pub dir: PathBuf,
        computer: Computer,
    }

    const DOCKER: &str = r#"#!/bin/sh
cd "$(dirname "$0")/../held" || exit 9
[ -e ../stopped ] && exit 1
list() { for f in "$1".*; do [ -e "$f" ] || continue; f=${f#"$1".}
  case "$f" in *",$2"*) echo "${f%%,*}";; esac; done; }
gone() { kind=$1; shift; for id in "$@"; do rm -f "$kind.$id",*; done; }
case "$1 $2" in
  "version "*) echo 27.0;;
  "images "*) echo "sha256:1 busybox:latest";;
  "run "*) cat ../place;;
  "ps -a") list ps "";;
  "ps -aq") list ps "${4#label=}";;
  "network ls") [ "$3" = -q ] && list network "${5#label=}" || list network "";;
  "volume ls") [ "$3" = -q ] && list volume "${5#label=}" || list volume "";;
  "rm -fv") shift 2; gone ps "$@";;
  "network rm") shift 2; gone network "$@";;
  "volume rm") shift 3; gone volume "$@";;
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

        pub(crate) async fn capped(&self, place: &str) -> Result<u64, String> {
            std::fs::write(self.dir.join("place"), place).unwrap();
            capped(&self.computer, Ok(4 << 30)).await
        }

        pub(crate) async fn before(&self, id: &str) -> Result<(), String> {
            note_before(&self.computer, &self.state(), id).await
        }

        pub(crate) async fn after(&self) -> Option<usize> {
            settle(&self.computer, &self.state()).await
        }

        /// The `docker` this computer's heartbeat says, for what it has left.
        pub(crate) async fn admits(&self) -> bool {
            let look = Look {
                work: Some(1 << 30),
                plain: Ok(()),
                docker: Some(4 << 30),
            };
            said(Some(look), self.after().await, false)["docker"] == true
        }
    }

    impl Drop for Fake {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    /// Say what this computer proved, for a test of what goes by it.
    pub(crate) fn tell(plain: Option<bool>) {
        *TOLD.lock().unwrap() = plain.map(|ok| Look {
            work: Some(1 << 30),
            plain: ok.then_some(()).ok_or_else(|| "no".into()),
            docker: None,
        });
    }
}
