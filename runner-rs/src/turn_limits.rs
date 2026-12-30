//! A memory and CPU ceiling for each harness process on a Linux cloud machine (docs/cloud-machines.md), so one runaway
//! turn is killed on its own while the runner and the other turns go on.
//!
//! The runner is a systemd user service there (runner_support/systemd_units.py), and the user's manager has the
//! memory and cpu controllers delegated (Ubuntu 24.04, systemd 255, cgroup v2). Each harness starts as
//! `tico-runner --turn-scope ... -- <harness>`: that process asks the user's manager for a transient scope holding
//! itself (`StartTransientUnit`, through busctl) with MemoryMax and CPUQuota, raises its own
//! oom_score_adj so the kernel picks a turn before the runner, and then execs the harness, which keeps its pid, its
//! process group and its pipes. The scope is bound to the runner's unit, so a runner restart still ends its turns, as
//! it did while they shared its cgroup. No MemoryHigh: between High and Max the kernel throttles instead of killing,
//! and a runaway turn would crawl rather than end.
//!
//! When the scope is OOM-killed, systemd stops the whole scope (OOMPolicy=stop) and keeps the unit failed with
//! Result=oom-kill. The turn's attempt id names its scopes (`SCOPE_ENV`), so the drive loop can tell its failed turn
//! was the limit (`oom_failure`) and say so. A process kept between attempts (pi, Antigravity) stays in the scope of
//! the attempt that started it, so a later attempt also asks by that process's launch scope (`launch_unit`).
//!
//! Turns and the Pool's jobs (crate::jobs) share one parent, `tico-work.slice`: MemoryMax is what the computer can spare
//! once `tico-docker.slice` has its own limit, there is no swap, and TasksMax is finite. So all of them together end
//! before the computer does, whatever each may use alone. A computer whose manager cannot make the slice keeps its turns
//! in the runner's own slice, as before. A turn goes on without its limits when its scope cannot be made; a job that was
//! placed here for its limits does not start (`JOB_FLAG`, `must`).
//!
//! Anywhere else (a Mac, a Docker runner, a Linux computer that is not a cloud machine, or one whose scope probe
//! fails) turns run exactly as before. `TICO_TURN_LIMITS=0` turns this off, `=1` turns it on for a non-cloud Linux
//! runner under systemd; `TICO_TURN_MEMORY_MAX` (bytes, K/M/G suffix, or a percentage of RAM) and
//! `TICO_TURN_CPU_QUOTA` (systemd's CPUQuota form, e.g. `600%`; `0` for none) override the defaults.

use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

/// `tico-runner --turn-scope <busctl> <memory max> <cpu usec per s> <runner unit> <bus address> -- <argv>`.
pub const FLAG: &str = "--turn-scope";
/// The scope name stem a turn's harness gets, set in its environment by the runner and removed before the exec.
pub const SCOPE_ENV: &str = "TICO_TURN_SCOPE";
const STEM: &str = "tico-turn";
/// `tico-runner --job-scope <must|may> <busctl> <memory max> <runner unit> <bus address> <slice> <scope stem> -- <argv>`.
pub const JOB_FLAG: &str = "--job-scope";
const JOB_STEM: &str = "tico-job";
/// What the wrapper exits with instead of starting a job it could not put under its limits.
pub const NOT_KEPT: i32 = 125;
/// The parent of every turn's and job's scope, in the user's manager.
pub const WORK_SLICE: &str = "tico-work.slice";
/// Where Docker keeps a job's containers, on a computer set up so. Made with the computer, never by the runner.
pub const DOCKER_SLICE: &str = "/tico.slice/tico-docker.slice";
const CGROUPS: &str = "/sys/fs/cgroup";
/// Far above what turns and jobs start, and far below what a fork bomb needs to take the computer.
const WORK_TASKS: u64 = 16_384;
/// Above the 200 a user manager's services start with: the kernel's OOM killer takes a turn before the runner.
const OOM_SCORE_ADJ: i32 = 500;
const GIB: u64 = 1 << 30;
/// The failure category a turn stopped at its memory limit carries.
pub const CATEGORY: &str = "turn_memory_limit";

#[derive(Clone, Debug, PartialEq)]
pub struct Limits {
    pub memory_max: u64,
    /// CPU time per second of wall time, in microseconds (systemd's CPUQuotaPerSecUSec); None for no quota.
    pub cpu_usec: Option<u64>,
}

/// One turn may use most of the machine but never all of it: max(4 GiB, 60% of RAM), but at most 90% of RAM so the
/// runner keeps room on a small machine, and 75% of the cores.
pub fn defaults(ram: u64, cores: u64) -> Limits {
    let memory_max = (4 * GIB).max(ram / 10 * 6).min(ram / 10 * 9);
    Limits {
        memory_max,
        cpu_usec: Some(cores.max(1) * 750_000),
    }
}

/// The limits after the ops overrides, or why an override cannot be read.
pub fn limits_from(
    get: impl Fn(&str) -> Option<String>,
    ram: u64,
    cores: u64,
) -> Result<Limits, String> {
    let mut limits = defaults(ram, cores);
    if let Some(v) = get("TICO_TURN_MEMORY_MAX").filter(|v| !v.trim().is_empty()) {
        limits.memory_max = parse_bytes(&v, ram)
            .filter(|&b| b >= 256 << 20)
            .ok_or_else(|| format!("TICO_TURN_MEMORY_MAX={v} is not a size of at least 256M"))?;
    }
    if let Some(v) = get("TICO_TURN_CPU_QUOTA").filter(|v| !v.trim().is_empty()) {
        limits.cpu_usec = parse_cpu(&v)
            .ok_or_else(|| format!("TICO_TURN_CPU_QUOTA={v} is not a percentage such as 600%"))?;
    }
    Ok(limits)
}

/// `8G`, `8192M`, `60%` (of `ram`) or plain bytes.
fn parse_bytes(text: &str, ram: u64) -> Option<u64> {
    let t = text.trim();
    if let Some(p) = t.strip_suffix('%') {
        let p: f64 = p.trim().parse().ok()?;
        return (p > 0.0 && p <= 100.0).then(|| (ram as f64 * p / 100.0) as u64);
    }
    let (digits, unit) = match t
        .char_indices()
        .find(|(_, c)| !c.is_ascii_digit() && *c != '.')
    {
        Some((i, _)) => t.split_at(i),
        None => (t, ""),
    };
    let n: f64 = digits.parse().ok()?;
    let scale = match unit.trim().to_ascii_uppercase().trim_end_matches('B') {
        "" => 1u64,
        "K" => 1 << 10,
        "M" => 1 << 20,
        "G" => GIB,
        "T" => 1 << 40,
        _ => return None,
    };
    Some((n * scale as f64) as u64)
}

/// `600%` -> six CPUs' worth; `0` -> no quota.
fn parse_cpu(text: &str) -> Option<Option<u64>> {
    let t = text.trim();
    if t == "0" || t.eq_ignore_ascii_case("off") {
        return Some(None);
    }
    let p: f64 = t.strip_suffix('%')?.trim().parse().ok()?;
    (p > 0.0).then(|| Some((p * 10_000.0) as u64))
}

/// A unit name stem from an attempt id: letters and digits only, bounded.
pub fn scope_key(aid: &str) -> String {
    let clean: String = aid
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .take(40)
        .collect();
    format!("{STEM}-{clean}")
}

/// The scope a harness process gets: its stem (or the bare stem) and its pid, which is the harness's own.
fn scope_name(stem: Option<&str>, pid: u32) -> String {
    let stem = stem
        .filter(|s| s.starts_with(STEM) && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '-'))
        .unwrap_or(STEM);
    format!("{stem}-{pid}.scope")
}

/// The busctl arguments that start `unit` with `pid` in it, bound to the runner's `runner_unit`; `slice`: its parent.
fn start_args(
    address: &str,
    unit: &str,
    pid: u32,
    limits: &Limits,
    runner_unit: &str,
    slice: Option<&str>,
) -> Vec<String> {
    let mut props: Vec<Vec<String>> = vec![
        vec!["PIDs".into(), "au".into(), "1".into(), pid.to_string()],
        vec![
            "MemoryMax".into(),
            "t".into(),
            limits.memory_max.to_string(),
        ],
        vec!["OOMPolicy".into(), "s".into(), "stop".into()],
        vec![
            "BindsTo".into(),
            "as".into(),
            "1".into(),
            runner_unit.into(),
        ],
        vec!["Description".into(), "s".into(), "Tico turn".into()],
    ];
    if let Some(cpu) = limits.cpu_usec {
        props.push(vec![
            "CPUQuotaPerSecUSec".into(),
            "t".into(),
            cpu.to_string(),
        ]);
    }
    if let Some(slice) = slice {
        props.push(vec!["Slice".into(), "s".into(), slice.into()]);
    }
    if unit.starts_with(JOB_STEM) {
        // The user's manager may not signal a job of another user (crate::job_user): it does not wait 90 s to give up.
        props.push(vec!["TimeoutStopUSec".into(), "t".into(), "5000000".into()]);
    }
    let mut args: Vec<String> = [
        &format!("--address={address}"),
        "--timeout=5",
        "call",
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "StartTransientUnit",
        "ssa(sv)a(sa(sv))",
        unit,
        "fail",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    args.push(props.len().to_string());
    args.extend(props.into_iter().flatten());
    args.push("0".into());
    args
}

/// Whether `/proc/<pid>/cgroup` text puts the process in `unit`.
fn in_unit(cgroup: &str, unit: &str) -> bool {
    cgroup.lines().any(|l| {
        l.strip_prefix("0::")
            .is_some_and(|p| p.trim_end().ends_with(&format!("/{unit}")))
    })
}

/// The path of a process's cgroup v2, from its `/proc/<pid>/cgroup` text.
fn cgroup_path(cgroup: &str) -> Option<&str> {
    cgroup
        .lines()
        .find_map(|l| l.strip_prefix("0::"))
        .map(str::trim)
}

/// The memory a slice's processes may hold together, or why it is no ceiling: memory and processes finite, no swap.
pub fn ceiling(dir: &Path) -> Result<u64, String> {
    let read = |file: &str| {
        std::fs::read_to_string(dir.join(file))
            .map(|t| t.trim().to_string())
            .map_err(|e| format!("{}: {e}", dir.join(file).display()))
    };
    let finite = |file: &str| {
        let text = read(file)?;
        text.parse::<u64>()
            .map_err(|_| format!("{} is {text}", dir.join(file).display()))
    };
    if finite("memory.swap.max")? != 0 {
        return Err(format!("{} may use swap", dir.display()));
    }
    finite("pids.max")?;
    finite("memory.max").and_then(|bytes| match bytes {
        0 => Err(format!("{} may use no memory", dir.display())),
        _ => Ok(bytes),
    })
}

/// Whether the process whose `/proc/<pid>/cgroup` text this is runs in `unit`, right under the work slice, and that
/// slice is a ceiling. `root`: where the cgroups are mounted.
fn contained(cgroup: &str, unit: &str, root: &Path) -> Result<(), String> {
    let path = Path::new(
        cgroup_path(cgroup)
            .ok_or("it has no cgroup (v2)")?
            .trim_start_matches('/'),
    );
    let parent = path
        .parent()
        .filter(|p| path.ends_with(unit) && p.ends_with(WORK_SLICE))
        .ok_or_else(|| format!("it is in {}, not in {WORK_SLICE}", path.display()))?;
    ceiling(&root.join(parent)).map(|_| ())
}

/// The `oom_kill` count of a cgroup's memory.events.
fn oom_kills(events: &str) -> u64 {
    events
        .lines()
        .find_map(|l| l.strip_prefix("oom_kill "))
        .and_then(|n| n.trim().parse().ok())
        .unwrap_or(0)
}

/// What the bot and the run's history read when its turn hit the limit.
pub fn oom_message(memory_max: u64) -> String {
    format!(
        "This turn used more than {:.1} GB of memory and was stopped: that is the most one turn may use on this \
         computer. Run fewer or smaller processes at once (for example, fewer test workers).",
        memory_max as f64 / GIB as f64
    )
}

/// The harness side (`FLAG`): enter the scope, then exec the harness. A scope that cannot be made leaves the turn
/// running without limits, never failed.
pub fn main(args: &[String]) -> i32 {
    let (busctl, memory, cpu, runner_unit, address, slice, argv) = match args {
        [busctl, memory, cpu, unit, address, dashes, argv @ ..]
            if dashes == "--" && !argv.is_empty() =>
        {
            (busctl, memory, cpu, unit, address, None, argv)
        }
        [busctl, memory, cpu, unit, address, slice, dashes, argv @ ..]
            if dashes == "--" && !argv.is_empty() =>
        {
            (
                busctl,
                memory,
                cpu,
                unit,
                address,
                Some(slice.as_str()),
                argv,
            )
        }
        _ => {
            eprintln!("usage: tico-runner {FLAG} <busctl> <memory max> <cpu usec> <runner unit> <bus> [slice] -- <command> [args...]");
            return 2;
        }
    };
    let stem = std::env::var(SCOPE_ENV).ok();
    std::env::remove_var(SCOPE_ENV);
    let pid = std::process::id();
    let unit = scope_name(stem.as_deref(), pid);
    let limits = Limits {
        memory_max: memory.parse().unwrap_or(0),
        cpu_usec: cpu.parse().ok().filter(|&c: &u64| c > 0),
    };
    if limits.memory_max > 0 {
        if let Err(why) = enter(
            Path::new(busctl),
            start_args(address, &unit, pid, &limits, runner_unit, slice),
            &unit,
        ) {
            eprintln!("tico-runner: {CATEGORY}: this turn runs without its limits ({unit}): {why}");
        }
    }
    let _ = std::fs::write("/proc/self/oom_score_adj", OOM_SCORE_ADJ.to_string());
    exec(FLAG, argv)
}

fn exec(flag: &str, argv: &[String]) -> i32 {
    use std::os::unix::process::CommandExt;
    let err = std::process::Command::new(&argv[0]).args(&argv[1..]).exec();
    eprintln!("tico-runner {flag}: {}: {err}", argv[0]);
    127
}

/// A job's side (`JOB_FLAG`): enter its scope in the work slice, check that it is there and that the slice is a
/// ceiling, then exec the command. With `must`, one that is not kept is never started (`NOT_KEPT`).
pub fn job_main(args: &[String]) -> i32 {
    let [how, busctl, memory, runner_unit, address, slice, stem, dashes, argv @ ..] = args else {
        eprintln!("usage: tico-runner {JOB_FLAG} <must|may> <busctl> <memory max> <runner unit> <bus> <slice> <scope stem> -- <command> [args...]");
        return 2;
    };
    let limits = Limits {
        memory_max: memory.parse().unwrap_or(0),
        cpu_usec: None,
    };
    let named =
        stem.starts_with(JOB_STEM) && stem.chars().all(|c| c.is_ascii_alphanumeric() || c == '-');
    if dashes != "--" || argv.is_empty() || !named || limits.memory_max == 0 {
        eprintln!("tico-runner {JOB_FLAG}: a job needs a scope name, a memory limit and a command");
        return 2;
    }
    let pid = std::process::id();
    let unit = format!("{stem}-{pid}.scope");
    let started = start_args(address, &unit, pid, &limits, runner_unit, Some(slice));
    let kept = enter(Path::new(busctl), started, &unit).and_then(|()| {
        let own = std::fs::read_to_string("/proc/self/cgroup").unwrap_or_default();
        contained(&own, &unit, Path::new(CGROUPS))
    });
    if let Err(why) = kept {
        eprintln!("tico-runner {JOB_FLAG}: this job is not under its limits ({unit}): {why}");
        if how != "may" {
            return NOT_KEPT;
        }
    }
    exec(JOB_FLAG, argv)
}

/// Ask for the scope (`start_args`) and wait until this process is in it.
fn enter(busctl: &Path, args: Vec<String>, unit: &str) -> Result<(), String> {
    let out = std::process::Command::new(busctl)
        .args(args)
        .stdin(std::process::Stdio::null())
        .output()
        .map_err(|e| format!("busctl: {e}"))?;
    if !out.status.success() {
        let why = String::from_utf8_lossy(&out.stderr);
        return Err(format!(
            "busctl exited {}: {}",
            out.status.code().unwrap_or(-1),
            why.trim().chars().take(200).collect::<String>()
        ));
    }
    // The start job moves this process a moment after the call returns; anything it starts before then would stay
    // outside the scope.
    for _ in 0..200 {
        if std::fs::read_to_string("/proc/self/cgroup").is_ok_and(|c| in_unit(&c, unit)) {
            return Ok(());
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    Err("the scope did not take this process within 2 s".into())
}

/// What the runner needs to wrap a harness: found once, None where limits do not apply.
pub struct Setup {
    pub limits: Limits,
    runner_unit: String,
    busctl: PathBuf,
    bus: crate::env::Env,
    /// The cgroup directory the turn scopes are made in: the work slice's, or the runner's own slice without one.
    slice: PathBuf,
    /// The memory turns and jobs may use together, or why they have no slice of their own.
    work: Result<u64, String>,
}

impl Setup {
    fn parent(&self) -> Option<&'static str> {
        self.work.is_ok().then_some(WORK_SLICE)
    }
}

fn setup() -> Option<&'static Setup> {
    static SETUP: OnceLock<Option<Setup>> = OnceLock::new();
    SETUP
        .get_or_init(|| match detect() {
            Ok(s) => {
                crate::util::log(&format!(
                    "Tico runner: turn limits on: {:.1} GB of memory and {} per turn",
                    s.limits.memory_max as f64 / GIB as f64,
                    s.limits
                        .cpu_usec
                        .map_or("no CPU quota".into(), |c| format!("{}% CPU", c / 10_000)),
                ));
                Some(s)
            }
            Err(Some(why)) => {
                crate::util::log(&format!(
                    "Tico runner: turn_limits_unavailable: turns run without memory or CPU limits: {why}"
                ));
                None
            }
            Err(None) => None,
        })
        .as_ref()
}

/// Whether this runner wraps its harnesses in limited scopes.
pub fn active() -> bool {
    setup().is_some()
}

/// The memory turns and jobs may use together on this computer, or why nothing keeps them to one limit.
pub fn work_bytes() -> Result<u64, String> {
    let s =
        setup().ok_or("its turns have no memory limit (Linux cloud computers with systemd do)")?;
    let bytes = s.work.clone()?;
    // Read again: whoever runs as this user can change the slice while the runner goes on.
    ceiling(&s.slice).map(|now| now.min(bytes))
}

/// The work slice's cgroup folder, which the runner's own cgroup is not in; None where turns run without one.
#[cfg(not(test))]
pub fn work_dir() -> Option<&'static Path> {
    setup()
        .filter(|s| s.work.is_ok())
        .map(|s| s.slice.as_path())
}

/// The memory Docker's containers may use together, where that and the work slice leave the computer its share.
pub fn docker_bytes() -> Result<u64, String> {
    let work = work_bytes()?;
    let docker = ceiling(&Path::new(CGROUPS).join(DOCKER_SLICE.trim_start_matches('/')))?;
    let ram = ram().ok_or("cannot read MemTotal")?;
    if work + docker > spendable(ram) {
        return Err(
            "its Docker slice and its work slice together are over 90% of its memory".into(),
        );
    }
    Ok(docker)
}

/// What turns, jobs and Docker may use together: the runner and the system keep the rest.
fn spendable(ram: u64) -> u64 {
    ram / 10 * 9
}

fn ram() -> Option<u64> {
    let text = std::fs::read_to_string("/proc/meminfo").ok()?;
    let row = text.lines().find_map(|l| l.strip_prefix("MemTotal:"))?;
    Some(row.split_whitespace().next()?.parse::<u64>().ok()? * 1024)
}

/// The scope name stem of job `id`.
pub fn job_stem(id: &str) -> String {
    scope_key(id).replacen(STEM, JOB_STEM, 1)
}

/// The command and arguments a job runs under, or None where there is no work slice. `must`: it was placed here for its
/// limits, so it does not start without them.
pub fn job_prefix(id: &str, memory_max: u64, must: bool) -> Option<Vec<OsString>> {
    let s = setup()?;
    s.work.as_ref().ok()?;
    let exe = std::env::current_exe().ok()?;
    Some(job_argv(exe.into_os_string(), s, id, memory_max, must))
}

fn job_argv(exe: OsString, s: &Setup, id: &str, memory_max: u64, must: bool) -> Vec<OsString> {
    vec![
        exe,
        JOB_FLAG.into(),
        if must { "must" } else { "may" }.into(),
        s.busctl.clone().into_os_string(),
        memory_max.to_string().into(),
        s.runner_unit.clone().into(),
        s.address(),
        WORK_SLICE.into(),
        job_stem(id).into(),
        "--".into(),
    ]
}

/// The cgroups job `id` still has, those of its earlier starts included.
pub fn job_scopes(id: &str) -> Vec<PathBuf> {
    let (Some(s), stem) = (setup(), format!("{}-", job_stem(id))) else {
        return vec![];
    };
    std::fs::read_dir(&s.slice)
        .into_iter()
        .flatten()
        .flatten()
        .filter(|e| e.file_name().to_string_lossy().starts_with(&stem))
        .map(|e| e.path())
        .collect()
}

/// Have the kernel end every process in job `id`'s cgroups, whoever they run as.
pub fn kill_job(id: &str) {
    for dir in job_scopes(id) {
        let _ = std::fs::write(dir.join("cgroup.kill"), "1");
    }
}

/// Whether the kernel stopped job `id` at its memory limit.
pub async fn job_oom(id: &str) -> bool {
    match setup() {
        Some(s) => oom_killed(s, vec![format!("{}-*.scope", job_stem(id))]).await,
        None => false,
    }
}

/// The scope unit harness process `pid` was started in, from the environment it was started with (its `SCOPE_ENV`),
/// or None when that names no scope. A process kept between attempts (crate::warm, hosts/pi.rs Pool) stays in the
/// scope of the attempt that started it: this names it for a later attempt's `oom_failure`.
pub fn launch_unit(env: &crate::env::Env, pid: Option<u32>) -> Option<String> {
    Some(scope_name(Some(env.get(SCOPE_ENV)?), pid?))
}

/// The cgroup directory of the scope harness process `pid` gets under the stem `stem` (its `SCOPE_ENV`), or None
/// where this runner does not limit turns. It is there while any process of the scope is left.
pub fn scope_dir(stem: Option<&str>, pid: u32) -> Option<PathBuf> {
    Some(setup()?.slice.join(scope_name(stem, pid)))
}

/// The command and arguments a harness runs under, or None to run it as before.
pub fn prefix() -> Option<Vec<OsString>> {
    let s = setup()?;
    let exe = std::env::current_exe().ok()?;
    Some(wrapper_argv(exe.into_os_string(), s))
}

impl Setup {
    fn address(&self) -> OsString {
        let address = self.bus.get("DBUS_SESSION_BUS_ADDRESS");
        address.cloned().unwrap_or_default().into()
    }
}

fn wrapper_argv(exe: OsString, s: &Setup) -> Vec<OsString> {
    let mut argv = vec![
        exe,
        FLAG.into(),
        s.busctl.clone().into_os_string(),
        s.limits.memory_max.to_string().into(),
        s.limits.cpu_usec.unwrap_or(0).to_string().into(),
        s.runner_unit.clone().into(),
        s.address(),
    ];
    argv.extend(s.parent().map(OsString::from));
    argv.push("--".into());
    argv
}

/// Err(None): limits do not apply here, nothing to say. Err(Some(why)): they should, and cannot.
fn detect() -> Result<Setup, Option<String>> {
    if !cfg!(target_os = "linux") {
        return Err(None);
    }
    let switch = std::env::var("TICO_TURN_LIMITS")
        .unwrap_or_default()
        .to_ascii_lowercase();
    if matches!(switch.as_str(), "0" | "off" | "false" | "no") {
        return Err(None);
    }
    let forced = matches!(switch.as_str(), "1" | "on" | "true" | "yes");
    if !forced && !crate::cloud_machine::detected() {
        return Err(None);
    }
    // A provider's sandbox is the limit on its own turns, and has no systemd to ask for another.
    if !crate::sandbox::systemd_booted() {
        return Err(forced.then(|| "systemd does not run this computer".into()));
    }
    let runner_unit = std::env::var("TICO_SYSTEMD_UNIT").unwrap_or_default();
    if !runner_unit.ends_with(".service") || runner_unit.contains('/') {
        return Err(Some(
            "the runner is not a systemd service (TICO_SYSTEMD_UNIT)".into(),
        ));
    }
    let own = std::fs::read_to_string("/proc/self/cgroup").unwrap_or_default();
    if !in_unit(&own, &runner_unit) {
        return Err(Some(format!(
            "the runner is not in {runner_unit}'s cgroup (cgroup v2)"
        )));
    }
    let path = own
        .lines()
        .find_map(|l| l.strip_prefix("0::"))
        .unwrap_or_default()
        .trim();
    let slice = Path::new("/sys/fs/cgroup").join(
        Path::new(path.trim_start_matches('/'))
            .parent()
            .unwrap_or(Path::new("")),
    );
    let controllers = std::fs::read_to_string(slice.join("cgroup.controllers")).unwrap_or_default();
    if !controllers.split_whitespace().any(|c| c == "memory") {
        return Err(Some(format!(
            "the memory controller is not delegated to {} ({:?})",
            slice.display(),
            controllers.trim()
        )));
    }
    let busctl = ["/usr/bin/busctl", "/bin/busctl"]
        .iter()
        .map(PathBuf::from)
        .find(|p| p.is_file())
        .ok_or_else(|| Some("busctl is not installed".to_string()))?;
    let ram = ram().ok_or_else(|| Some("cannot read MemTotal".to_string()))?;
    let cores = std::thread::available_parallelism().map_or(1, |n| n.get() as u64);
    let limits = limits_from(|k| std::env::var(k).ok(), ram, cores).map_err(Some)?;
    // SAFETY: geteuid has no preconditions.
    let bus = crate::follow::user_bus_env(&std::env::vars().collect(), unsafe { libc::geteuid() });
    let mut s = Setup {
        limits,
        runner_unit,
        busctl,
        bus,
        slice,
        work: Err("its work slice was not made".into()),
    };
    match work_slice(&s, ram) {
        Ok((dir, bytes)) => {
            let own = std::mem::replace(&mut s.slice, dir);
            s.work = Ok(bytes);
            if let Err(why) = probe(&s) {
                s.slice = own;
                s.work = Err(why);
            }
        }
        Err(why) => s.work = Err(why),
    }
    if let Err(why) = &s.work {
        crate::util::log(&format!(
            "Tico runner: turns and jobs have no memory limit together: {why}"
        ));
        probe(&s).map_err(Some)?;
    }
    // Scopes a runner before this one left failed.
    for stem in [STEM, JOB_STEM] {
        let _ = systemctl(&s, &["reset-failed", &format!("{stem}-*.scope")]);
    }
    Ok(s)
}

/// Make the work slice, or set it again as this computer is now, and read back from the kernel what it is.
fn work_slice(s: &Setup, ram: u64) -> Result<(PathBuf, u64), String> {
    let docker = Path::new(CGROUPS).join(DOCKER_SLICE.trim_start_matches('/'));
    let bytes = spendable(ram).saturating_sub(ceiling(&docker).unwrap_or(0));
    if bytes < GIB {
        return Err("Docker's slice leaves under 1 GB for turns and jobs".into());
    }
    let (memory, tasks) = (
        format!("MemoryMax={bytes}"),
        format!("TasksMax={WORK_TASKS}"),
    );
    systemctl(s, &["start", WORK_SLICE]).ok_or(format!("{WORK_SLICE} did not start"))?;
    let set = [
        "set-property",
        "--runtime",
        WORK_SLICE,
        &memory,
        "MemorySwapMax=0",
        &tasks,
    ];
    systemctl(s, &set).ok_or(format!("{WORK_SLICE} did not take its limits"))?;
    let path = systemctl(
        s,
        &["show", "--property=ControlGroup", "--value", WORK_SLICE],
    )
    .map(|p| p.trim().trim_start_matches('/').to_string())
    .filter(|p| p.ends_with(WORK_SLICE))
    .ok_or(format!("{WORK_SLICE} has no cgroup"))?;
    let dir = Path::new(CGROUPS).join(path);
    let kept = ceiling(&dir)?;
    if kept > bytes {
        return Err(format!("{WORK_SLICE} did not take its memory limit"));
    }
    Ok((dir, kept))
}

/// One real wrap of a command that prints its cgroup: the whole path works, or turns run as before.
fn probe(s: &Setup) -> Result<(), String> {
    let exe =
        std::env::current_exe().map_err(|e| format!("cannot find this runner's binary: {e}"))?;
    let argv = wrapper_argv(exe.into_os_string(), s);
    let out = std::process::Command::new(&argv[0])
        .args(&argv[1..])
        .args(["/bin/cat", "/proc/self/cgroup"])
        .env(SCOPE_ENV, format!("{STEM}-probe"))
        .stdin(std::process::Stdio::null())
        .output()
        .map_err(|e| format!("the scope probe did not start: {e}"))?;
    let cgroup = String::from_utf8_lossy(&out.stdout);
    if out.status.success() && cgroup.contains(&format!("/{STEM}-probe-")) {
        return Ok(());
    }
    let why = String::from_utf8_lossy(&out.stderr);
    Err(format!(
        "the scope probe failed: {}",
        why.trim().chars().take(300).collect::<String>()
    ))
}

fn systemctl(s: &Setup, args: &[&str]) -> Option<String> {
    let out = std::process::Command::new("systemctl")
        .arg("--user")
        .args(args)
        .envs(&s.bus)
        .stdin(std::process::Stdio::null())
        .output()
        .ok()?;
    out.status
        .success()
        .then(|| String::from_utf8_lossy(&out.stdout).into_owned())
}

/// The scope units that are attempt `aid`'s, as systemd unit patterns: every scope under its own stem, and the
/// launch scope of each process it took from an earlier attempt (`kept`, `launch_unit`).
fn turn_units(aid: &str, kept: &[String]) -> Vec<String> {
    let mut units = vec![format!("{}-*.scope", scope_key(aid))];
    for unit in kept {
        if !units.contains(unit) {
            units.push(unit.clone());
        }
    }
    units
}

/// Whether scope `name` is one of `units` (`turn_units`).
fn is_turn_unit(units: &[String], name: &str) -> bool {
    name.ends_with(".scope")
        && units.iter().any(|u| match u.strip_suffix("*.scope") {
            Some(stem) => name.starts_with(stem),
            None => name == u.as_str(),
        })
}

/// The failure text for attempt `aid` when one of its harness scopes was OOM-killed at its limit, else None. Its
/// scopes are those under its own stem and `kept`, the launch units of the processes it reused (`launch_unit`).
/// Reads a live scope's memory.events, then the failed units systemd keeps (and clears them).
pub async fn oom_failure(aid: &str, kept: &[String]) -> Option<String> {
    let s = setup()?;
    let patterns = turn_units(aid, kept);
    let live = std::fs::read_dir(&s.slice).ok().is_some_and(|dir| {
        dir.flatten().any(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            is_turn_unit(&patterns, &name)
                && std::fs::read_to_string(e.path().join("memory.events"))
                    .is_ok_and(|t| oom_kills(&t) > 0)
        })
    });
    (live || oom_killed(s, patterns).await).then(|| oom_message(s.limits.memory_max))
}

/// Whether systemd keeps one of these scopes as failed at its memory limit; the failed ones are cleared.
async fn oom_killed(s: &'static Setup, patterns: Vec<String>) -> bool {
    tokio::task::spawn_blocking(move || {
        let mut args = vec![
            "list-units",
            "--all",
            "--plain",
            "--no-legend",
            "--state=failed",
        ];
        args.extend(patterns.iter().map(String::as_str));
        let listed = systemctl(s, &args)?;
        let units: Vec<String> = listed
            .lines()
            .filter_map(|l| l.split_whitespace().next())
            .filter(|u| is_turn_unit(&patterns, u))
            .map(String::from)
            .collect();
        let oom = units.iter().any(|u| {
            systemctl(s, &["show", "--property=Result", "--value", u])
                .is_some_and(|r| r.trim() == "oom-kill")
        });
        for u in &units {
            let _ = systemctl(s, &["reset-failed", u]);
        }
        Some(oom)
    })
    .await
    .ok()
    .flatten()
    .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_turn_gets_most_of_the_machine_but_never_all_of_it() {
        // The 8 CPU / 16 GB machine a Builder's runner died on: 9.6 GB and six CPUs per turn.
        let large = defaults(16 * GIB, 8);
        assert_eq!(large.memory_max, 16 * GIB / 10 * 6);
        assert_eq!(large.cpu_usec, Some(6_000_000));
        // Small machines keep at least 4 GiB per turn, but never more than 90% of RAM.
        assert_eq!(defaults(6 * GIB, 2).memory_max, 4 * GIB);
        assert_eq!(defaults(4 * GIB, 2).memory_max, 4 * GIB / 10 * 9);
        assert_eq!(defaults(4 * GIB, 0).cpu_usec, Some(750_000));
    }

    #[test]
    fn ops_override_the_limits_and_a_bad_value_says_so() {
        let env = |pairs: &'static [(&'static str, &'static str)]| {
            move |k: &str| {
                pairs
                    .iter()
                    .find(|(n, _)| *n == k)
                    .map(|(_, v)| v.to_string())
            }
        };
        let ram = 16 * GIB;
        assert_eq!(limits_from(env(&[]), ram, 8).unwrap(), defaults(ram, 8));
        let l = limits_from(
            env(&[
                ("TICO_TURN_MEMORY_MAX", "12G"),
                ("TICO_TURN_CPU_QUOTA", "400%"),
            ]),
            ram,
            8,
        )
        .unwrap();
        assert_eq!((l.memory_max, l.cpu_usec), (12 * GIB, Some(4_000_000)));
        assert_eq!(
            limits_from(env(&[("TICO_TURN_MEMORY_MAX", "50%")]), ram, 8)
                .unwrap()
                .memory_max,
            8 * GIB
        );
        assert_eq!(
            limits_from(env(&[("TICO_TURN_MEMORY_MAX", "6144M")]), ram, 8)
                .unwrap()
                .memory_max,
            6 * GIB
        );
        assert_eq!(
            limits_from(env(&[("TICO_TURN_CPU_QUOTA", "0")]), ram, 8)
                .unwrap()
                .cpu_usec,
            None
        );
        for bad in [
            ("TICO_TURN_MEMORY_MAX", "lots"),
            ("TICO_TURN_MEMORY_MAX", "1M"),
            ("TICO_TURN_CPU_QUOTA", "6"),
        ] {
            let pairs: &'static [(&str, &str)] = Box::leak(Box::new([bad]));
            assert!(limits_from(env(pairs), ram, 8).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn the_scope_is_named_for_the_attempt_and_the_harness_pid() {
        assert_eq!(scope_key("a1b2-c3/../x y"), "tico-turn-a1b2c3xy");
        assert_eq!(
            scope_name(Some("tico-turn-a1b2"), 42),
            "tico-turn-a1b2-42.scope"
        );
        // Anything else in the variable is not trusted as a unit name.
        assert_eq!(scope_name(Some("other.service"), 42), "tico-turn-42.scope");
        assert_eq!(scope_name(Some("tico-turn-x;rm"), 42), "tico-turn-42.scope");
        assert_eq!(scope_name(None, 7), "tico-turn-7.scope");
    }

    #[test]
    fn a_reused_process_is_looked_up_by_the_scope_it_was_started_in() {
        let mut env = crate::env::Env::new();
        env.insert(SCOPE_ENV.into(), scope_key("attempt-1"));
        let kept = launch_unit(&env, Some(4242)).unwrap();
        assert_eq!(kept, "tico-turn-attempt1-4242.scope");
        let units = turn_units("attempt-2", std::slice::from_ref(&kept));
        assert!(
            is_turn_unit(&units, "tico-turn-attempt2-77.scope"),
            "its own"
        );
        assert!(is_turn_unit(&units, &kept), "the process it reused");
        // Not another process of the attempt that started it, nor an attempt whose id merely begins the same.
        assert!(!is_turn_unit(&units, "tico-turn-attempt1-5000.scope"));
        assert!(!is_turn_unit(&units, "tico-turn-attempt22-1.scope"));
        assert!(!is_turn_unit(&units, "tico-turn-attempt2-77.service"));
        // By its own stem alone, a memory kill of the reused process was blamed on nothing.
        assert!(!is_turn_unit(&turn_units("attempt-2", &[]), &kept));
        assert_eq!(launch_unit(&crate::env::Env::new(), Some(1)), None);
        assert_eq!(launch_unit(&env, None), None);
    }

    #[test]
    fn the_scope_asks_systemd_for_the_limits_bound_to_the_runner() {
        let limits = Limits {
            memory_max: 10 * GIB,
            cpu_usec: Some(6_000_000),
        };
        let args = start_args(
            "unix:path=/run/user/1000/bus",
            "tico-turn-a-9.scope",
            9,
            &limits,
            "tico-bot.service",
            None,
        );
        let line = args.join(" ");
        assert!(line.starts_with(
            "--address=unix:path=/run/user/1000/bus --timeout=5 call org.freedesktop.systemd1 /org/freedesktop/systemd1 \
             org.freedesktop.systemd1.Manager StartTransientUnit ssa(sv)a(sa(sv)) tico-turn-a-9.scope fail 6 "
        ), "{line}");
        for prop in [
            "PIDs au 1 9",
            "MemoryMax t 10737418240",
            "OOMPolicy s stop",
            "BindsTo as 1 tico-bot.service",
            "CPUQuotaPerSecUSec t 6000000",
        ] {
            assert!(line.contains(prop), "{prop} in {line}");
        }
        assert!(line.ends_with(" 0"));
        assert!(!args.iter().any(|arg| arg == "MemorySwapMax"));
        assert!(!args.iter().any(|arg| arg == "TimeoutStopUSec"));
        let job = start_args("a", "tico-job-a-9.scope", 9, &limits, "r.service", None);
        assert!(job.join(" ").ends_with(" TimeoutStopUSec t 5000000 0"));
        // No quota: one property fewer, and the count says so.
        let none = start_args(
            "a",
            "u.scope",
            1,
            &Limits {
                memory_max: GIB,
                cpu_usec: None,
            },
            "r.service",
            None,
        );
        assert!(
            none.join(" ").contains("u.scope fail 5 PIDs")
                && !none.contains(&"CPUQuotaPerSecUSec".into())
        );
    }

    #[test]
    fn the_wrapper_runs_the_harness_after_its_own_arguments() {
        let mut s = Setup {
            limits: Limits {
                memory_max: 5,
                cpu_usec: None,
            },
            runner_unit: "tico-bot.service".into(),
            busctl: "/usr/bin/busctl".into(),
            bus: [(
                "DBUS_SESSION_BUS_ADDRESS".to_string(),
                "unix:path=/run/user/1000/bus".to_string(),
            )]
            .into(),
            slice: PathBuf::new(),
            work: Err("no slice".into()),
        };
        let argv: Vec<String> = wrapper_argv("/x/tico-runner".into(), &s)
            .into_iter()
            .map(|a| a.into_string().unwrap())
            .collect();
        assert_eq!(
            argv,
            [
                "/x/tico-runner",
                FLAG,
                "/usr/bin/busctl",
                "5",
                "0",
                "tico-bot.service",
                "unix:path=/run/user/1000/bus",
                "--"
            ]
        );
        s.work = Ok(GIB);
        let argv = wrapper_argv("/x/tico-runner".into(), &s);
        assert_eq!(argv[7..], [WORK_SLICE, "--"], "and in the shared slice");
        // `main` reads the same shape back; a malformed call is refused before anything runs.
        assert_eq!(main(&["a".into(), "b".into()]), 2);
    }

    #[test]
    fn v2_job_verifies_parent_slice_and_fails_closed() {
        let root = std::env::temp_dir().join(format!("slice-{}", uuid::Uuid::new_v4().simple()));
        let parent = "user.slice/user-1000.slice/user@1000.service/tico.slice/tico-work.slice";
        let slice = root.join(parent);
        std::fs::create_dir_all(&slice).unwrap();
        let set = |file: &str, value: &str| std::fs::write(slice.join(file), value).unwrap();
        let limits = [
            ("memory.max", "8589934592\n"),
            ("memory.swap.max", "0\n"),
            ("pids.max", "16384\n"),
        ];
        for (file, value) in limits {
            set(file, value);
        }
        let unit = "tico-job-a1-7.scope";
        let there = format!("0::/{parent}/{unit}\n");
        assert_eq!(contained(&there, unit, &root), Ok(()));
        assert_eq!(ceiling(&slice), Ok(8 * GIB));
        // Where a process that stayed with the runner, or went to another scope or slice, says it is.
        for elsewhere in [
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/tico-bot.service\n"
                .to_string(),
            format!("0::/{parent}/tico-job-a1-8.scope\n"),
            format!("0::/user.slice/x/tico-work.slice.d/{unit}\n"),
            "1:memory:/x\n".into(),
        ] {
            assert!(contained(&elsewhere, unit, &root).is_err(), "{elsewhere}");
        }
        // The right place is not enough: each limit has to be there.
        for (file, value) in limits {
            for open in [
                "max\n",
                if file == "memory.swap.max" {
                    "4096\n"
                } else {
                    ""
                },
            ] {
                set(file, open);
                assert!(contained(&there, unit, &root).is_err(), "{file} {open:?}");
            }
            std::fs::remove_file(slice.join(file)).unwrap();
            assert!(contained(&there, unit, &root).is_err(), "no {file}");
            set(file, value);
        }
        std::fs::remove_dir_all(&root).unwrap();

        // A manager that refuses, one that is not there, and one that says yes and moves nothing: the job, which would
        // replace this process, never starts.
        for busctl in ["/usr/bin/false", "/no/busctl", "/usr/bin/true"] {
            let args = [
                "must",
                busctl,
                "1073741824",
                "tico-bot.service",
                "unix:path=/none",
                WORK_SLICE,
                "tico-job-a1",
                "--",
                "/bin/sh",
                "-c",
                "exit 9",
            ];
            assert_eq!(job_main(&args.map(String::from)), NOT_KEPT, "{busctl}");
        }
        // Nor one with no limit to keep, or under a name that is not a job's.
        for (memory, stem) in [("0", "tico-job-a1"), ("1073741824", "tico-turn-a1")] {
            let args = [
                "must",
                "/usr/bin/true",
                memory,
                "u.service",
                "a",
                WORK_SLICE,
                stem,
                "--",
                "/bin/sh",
            ];
            assert_eq!(job_main(&args.map(String::from)), 2);
        }
        assert_eq!(
            job_stem("11111111-1111-4111-8111-111111111111").len(),
            JOB_STEM.len() + 33
        );
    }

    #[test]
    fn a_kill_at_the_limit_is_read_from_the_cgroup() {
        assert!(in_unit(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/tico-bot.service\n",
            "tico-bot.service"
        ));
        assert!(!in_unit(
            "0::/user.slice/x/tico-bot.service.d\n",
            "tico-bot.service"
        ));
        assert_eq!(
            oom_kills("low 0\nhigh 0\nmax 12\noom 1\noom_kill 1\noom_group_kill 0\n"),
            1
        );
        assert_eq!(oom_kills("low 0\noom 0\noom_kill 0\n"), 0);
        assert_eq!(oom_kills(""), 0);
        assert!(oom_message(16 * GIB / 10 * 6)
            .starts_with("This turn used more than 9.6 GB of memory and was stopped"));
    }

    #[test]
    fn nowhere_but_a_linux_cloud_machine_is_limited() {
        // The test computer is no cloud machine (and a Mac is not Linux): harnesses start exactly as before.
        if std::env::var("TICO_TURN_LIMITS").is_err() {
            assert!(prefix().is_none() && !active());
        }
    }
}
