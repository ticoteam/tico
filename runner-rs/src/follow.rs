//! Keeps this runner on the release its server runs (runner_support/release_update.py `Follower`, docs/updates.md).
//! The server names its release (`GET runners/desired`, or the event stream's `ready.release`). A checkout (Mac,
//! Linux) hands the move to `python -m runner_support.release_update`, the same separate process the Python runner starts,
//! which checks the tag out, restarts this runner through its supervisor and rolls back if it does not report in.
//! A Docker runner asks its updater sidecar for the matching image. The heartbeat says where it stands (`release`,
//! `kind`, `commit`, `update`), so Settings > Computers and Health see a Rust computer as they see a Python one.
//!
//! A failed update is tried again after six hours, on the server's next release, or as soon as disk space frees
//! after one that ran out of it. A refused (`blocked`) one changed nothing, so it is also tried once on every start of
//! this runner, a refusal over changed checkout files as soon as the checkout is clean, and any refusal every ten
//! minutes while this runner has no work running (#648). Deferrals release claims until the status file's not_before time, with growing
//! waits capped at an hour. On a server that names no release (a development server) a supervised checkout
//! follows origin/main instead (service.py checkout_status, self_update), restarting only once the new runner binary
//! is prepared, and the heartbeat's `checkout` says how it stands against main (backend/models.py Checkout).

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};

use crate::client::Client;
use crate::util::{epoch_s, log, text_of};

const STATUS_FILE: &str = "update-status.json";
/// Held by release_update.py from process start through health checks and rollback, before the checkout lock.
const PROCESS_LOCK: &str = "update-process.lock";
/// The Docker update this runner saw changing containers, until the updater reports how it ended (Follower::unsettled).
const HOLD_FILE: &str = "docker-update-hold.json";
const DRAIN_S: u64 = 20 * 60; // older servers retain their claim window
const DRAIN_WAIT_S: u64 = 10 * 60; // release_update.py waits this long for a drain to settle
const RETRY_AFTER_S: f64 = 6.0 * 3600.0;
const DEFERRAL_DELAYS_S: &[u64] = &[120, 300, 900, 1800, 3600]; // release_update.py DEFERRAL_DELAYS_S
const MAX_DEFERRALS: u64 = 3;
const DEFERRAL_LIMIT_S: f64 = 2.0 * 3600.0;
const STALE_UPDATING_S: f64 = 15.0 * 60.0;
/// How often a refusal over changed checkout files looks at the checkout again: the change can be momentary (a disk
/// still restoring from its snapshot shows files as changed for a few minutes after boot), so it is retried once clean.
const CLEAN_CHECK_EVERY: Duration = Duration::from_secs(120);
/// Any other refusal is tried again this often while the runner is behind and has no work running (a retry drains
/// claims first, so it waits for a quiet moment rather than holding new work every few minutes).
const BLOCKED_RETRY_S: f64 = 10.0 * 60.0;
const CHECKOUT_EVERY: Duration = Duration::from_secs(600);
const PREPARE_LIMIT_S: u64 = 1800; // a cold cargo build (engine.py BUILD_TIMEOUT_S)
const PREPARE_RETRY: Duration = Duration::from_secs(3600);
/// What a restart picks up: a merge touching nothing here needs none (service.py RUNNER_CODE, plus the Rust source).
const RUNNER_CODE: &[&str] = &["runner/", "runner_support/", "runner-rs/", "clients/"];
const NO_SUPERVISOR: &str = "no supervisor would start this runner again after an update: run `scripts/tico-computer install` once on this computer and it updates itself";

/// A semantic version's sort key (release_update.py `key`), or None.
fn key(value: &str) -> Option<(u64, u64, u64, Vec<(u8, u64, String)>)> {
    static R: OnceLock<regex::Regex> = OnceLock::new();
    let r = R
        .get_or_init(|| regex::Regex::new(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$").unwrap());
    let c = r.captures(value.trim().trim_start_matches('v'))?;
    let n = |i: usize| c[i].parse::<u64>().ok();
    // A release sorts after its pre-releases: (1,) against (0, parts...).
    let order = match c.get(4) {
        None => vec![(1, 0, String::new())],
        Some(pre) => std::iter::once((0, 0, String::new()))
            .chain(pre.as_str().split('.').map(|p| {
                p.parse::<u64>()
                    .map_or((1, 0, p.to_string()), |d| (0, d, String::new()))
            }))
            .collect(),
    };
    Some((n(1)?, n(2)?, n(3)?, order))
}

/// Whether `have` should move to `want`: an untagged or unknown release always should.
pub fn behind(have: &str, want: &str) -> bool {
    match (key(have), key(want)) {
        (_, None) => false,
        (None, Some(_)) => true,
        (Some(h), Some(w)) => h < w,
    }
}

pub fn kind() -> &'static str {
    match std::env::var("TICO_RUNNER_KIND").as_deref() {
        Ok("mac") => "mac",
        Ok("linux") => "linux",
        Ok("docker") => "docker",
        _ if Path::new("/.dockerenv").exists() => "docker",
        _ if cfg!(target_os = "macos") => "mac",
        _ => "linux",
    }
}

/// `kind=<kind>` for `runners/desired` and the event stream: a runner asks for its release before its first report,
/// and the server holds a Mac or Linux checkout on its transitional release, never a Docker one
/// (backend/runner_versions.py `through`). A server from before this ignores it.
pub fn kind_query() -> String {
    format!("kind={}", kind())
}

/// The machine's /etc: a cloud machine has `tico/cloud-machine.json` (runner_support/cloud_machine.py MARKER), its boot
/// writes `tico/boot-entry` ("runner_support"; "runner" from a boot through the deleted runner/ package, ENTRY_FILE)
/// and its root boot unit is
/// `systemd/system/tico-cloud-machine.service` (UNIT).
#[cfg_attr(test, allow(dead_code))]
const ETC: &str = "/etc";

#[cfg(test)]
thread_local! {
    static ETC_AT: std::cell::RefCell<PathBuf> = std::cell::RefCell::new(PathBuf::from("/nonexistent/etc"));
}

fn etc() -> PathBuf {
    #[cfg(test)]
    return ETC_AT.with(|p| p.borrow().clone());
    #[cfg(not(test))]
    PathBuf::from(ETC)
}

/// Which package starts this runner, sent beside the release so Computers shows which computers still start through
/// the legacy `runner/` package, which is deleted. "runner" when TICO_RUNNER_ENTRY says so (an older release's
/// runner_support/__main__.py), when this cloud machine's boot record says so, or when its boot unit still names the
/// old module (`python -m runner.cloud_machine`: its next boot fails, docs/updates.md). The record is written by each
/// boot and, once the unit names runner_support, by the runner's start (runner_support/cloud_machine.py
/// move_at_start). On a cloud machine with no clear "runner_support" record (a failed write or move), or whose boot
/// unit is missing, unreadable or names neither module, None: the server shows it as not reported, never as clear.
/// Anywhere else, "runner_support".
pub fn entry() -> Option<&'static str> {
    if std::env::var("TICO_RUNNER_ENTRY").as_deref() == Ok("runner") {
        return Some("runner");
    }
    let etc = etc();
    if !etc.join("tico/cloud-machine.json").exists() {
        return Some("runner_support");
    }
    let unit = std::fs::read_to_string(etc.join("systemd/system/tico-cloud-machine.service"))
        .unwrap_or_default();
    if unit.contains("-m runner.cloud_machine") {
        return Some("runner");
    }
    // Clear only with the unit's own word for it: a record left from before is no proof when the unit is gone,
    // unreadable or names something else.
    // ... on the line systemd runs, never a comment.
    let unit_clear = unit.lines().any(|line| {
        line.trim_start().starts_with("ExecStart=")
            && line.contains("-m runner_support.cloud_machine")
    });
    match std::fs::read_to_string(etc.join("tico/boot-entry"))
        .as_deref()
        .map(str::trim)
    {
        Ok("runner") => Some("runner"),
        Ok("runner_support") if unit_clear => Some("runner_support"),
        _ => None,
    }
}

/// launchd's job label, the systemd unit `scripts/tico-computer install` writes, or TICO_SUPERVISED=1 (service.py supervised).
pub fn supervised() -> bool {
    let var = |k: &str| std::env::var(k).unwrap_or_default();
    var("XPC_SERVICE_NAME").starts_with("team.tico")
        || var("TICO_SYSTEMD_UNIT").starts_with("tico-")
        || var("TICO_SUPERVISED") == "1"
}

fn git(root: &Path, args: &[&str]) -> String {
    let out = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(args)
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .stdin(Stdio::null())
        .output();
    match out {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).trim().to_string(),
        _ => String::new(),
    }
}

fn is_commit(s: &str) -> bool {
    (s.len() == 40 || s.len() == 64)
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// An update that ran out of disk (release_update.py disk_space_error).
fn disk_space_error(error: &str) -> bool {
    let e = error.to_lowercase();
    [
        "no space left",
        "not enough disk space",
        "disk full",
        "enospc",
    ]
    .iter()
    .any(|w| e.contains(w))
}

fn disk_error_message(error: &str) -> String {
    if disk_space_error(error) {
        "Not enough disk space to update. Free space on this computer (Docker: `docker image prune -a`); the update retries when space frees.".into()
    } else {
        error.to_string()
    }
}

const LOCK_NOTE_MARKER: &str = "Check no Git is running, then run: rm -- ";

fn unquote_shell_path(raw: &str) -> Option<String> {
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    let mut out = String::with_capacity(raw.len());
    let mut in_single = false;
    let mut in_double = false;
    let mut escaped = false;
    let mut ended = false;
    for ch in raw.chars() {
        if ended {
            if !ch.is_whitespace() {
                return None;
            }
            continue;
        }
        if escaped {
            out.push(ch);
            escaped = false;
            continue;
        }
        if in_single {
            if ch == '\'' {
                in_single = false;
            } else {
                out.push(ch);
            }
            continue;
        }
        if in_double {
            match ch {
                '"' => in_double = false,
                '\\' => escaped = true,
                _ => out.push(ch),
            }
            continue;
        }
        match ch {
            '\'' => in_single = true,
            '"' => in_double = true,
            '\\' => escaped = true,
            c if c.is_whitespace() => ended = true,
            _ => out.push(ch),
        }
    }
    if in_single || in_double || escaped || out.is_empty() {
        return None;
    }
    Some(out)
}

fn reported_lock_path(status: &Value, error: &str) -> Option<PathBuf> {
    if let Some(path) = status["lock_path"].as_str().filter(|p| !p.is_empty()) {
        return Some(PathBuf::from(path));
    }
    let (_, tail) = error.split_once(LOCK_NOTE_MARKER)?;
    unquote_shell_path(tail).map(PathBuf::from)
}

/// `git -C root <args>` with the runner's whole environment and no prompt (service.py self_update's git):
/// (exit code, stdout), or None when it did not run or ran past `timeout_s`.
async fn git_in(root: &Path, args: &[&str], timeout_s: u64) -> Option<(i32, String)> {
    let mut env: crate::env::Env = std::env::vars().collect();
    env.insert("GIT_TERMINAL_PROMPT".into(), "0".into());
    env.insert("GIT_OPTIONAL_LOCKS".into(), "0".into());
    let mut argv = vec![
        "git".to_string(),
        "-C".into(),
        root.to_string_lossy().into_owned(),
    ];
    argv.extend(args.iter().map(|a| a.to_string()));
    let out = crate::gitrun::run(&argv, &env, None, timeout_s)
        .await
        .ok()?;
    Some((out.code, out.stdout.trim_end().to_string()))
}

/// How the checkout stands against origin/main (service.py checkout_status, #492): commits behind, commits ahead
/// (someone committed here; it never fast-forwards), and whether HEAD moved past what this process runs. None
/// when unknown.
async fn checkout_status(root: &Path, running: &str) -> Option<Value> {
    let ok = |r: Option<(i32, String)>| r.filter(|(c, _)| *c == 0).map(|(_, o)| o);
    ok(git_in(root, &["fetch", "--quiet", "origin", "main"], 30).await)?;
    let head = ok(git_in(root, &["rev-parse", "HEAD"], 30).await)?;
    let counts = ok(git_in(
        root,
        &["rev-list", "--left-right", "--count", "HEAD...origin/main"],
        30,
    )
    .await)?;
    let n: Vec<u64> = counts
        .split_whitespace()
        .filter_map(|n| n.parse().ok())
        .collect();
    let [ahead, behind] = n[..] else { return None };
    let running = if running.is_empty() {
        head.clone()
    } else {
        running.to_string()
    };
    let now = crate::util::iso(&json!(epoch_s().floor()));
    Some(
        json!({"head": head, "running": running, "ahead": ahead, "behind": behind, "checked_at": text_of(&now).replace("+00:00", "Z")}),
    )
}

/// Whether the runner's own code differs between two commits; unknown counts as changed (service.py runner_code_changed).
async fn runner_code_changed(root: &Path, old: &str, new: &str) -> bool {
    if old.is_empty() || new.is_empty() || old == new {
        return old != new;
    }
    match git_in(root, &["diff", "--name-only", old, new], 30).await {
        Some((0, out)) => out
            .split_whitespace()
            .any(|p| RUNNER_CODE.iter().any(|c| p.starts_with(c))),
        _ => true,
    }
}

/// Share the link check and swap with the release updater. Repairs require the caller's checkout lock.
async fn checkout_links(root: &Path, repair: bool) -> Value {
    let mut cmd = tokio::process::Command::new(crate::env::python());
    cmd.args(["-m", "runner_support.checkout_links", "--root"])
        .arg(root);
    if repair {
        cmd.arg("--repair-locked");
    }
    cmd.current_dir(crate::env::root())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    match tokio::time::timeout(Duration::from_secs(60), cmd.output()).await {
        Ok(Ok(out)) if out.status.success() => {
            serde_json::from_slice(&out.stdout).unwrap_or(Value::Null)
        }
        _ => Value::Null,
    }
}

fn flattened_note(found: &Value) -> String {
    let names: Vec<_> = found["flattened"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    if found["only_flattened"] == true {
        format!(
            "only flattened Tico links: {}; repaired automatically on the next update",
            names.join(", ")
        )
    } else if !names.is_empty() {
        format!("flattened links: {}", names.join(", "))
    } else {
        String::new()
    }
}

/// Re-read old branch blocks with the updater's own read-only rules, without switching the install from a heartbeat.
async fn branch_note(root: &Path, want: &str) -> Option<String> {
    let mut cmd = tokio::process::Command::new(crate::env::python());
    cmd.args([
        "-m",
        "runner_support.release_branch",
        "--version",
        want,
        "--root",
    ])
    .arg(root)
    .current_dir(crate::env::root())
    .stdin(Stdio::null())
    .stdout(Stdio::piped())
    .stderr(Stdio::null())
    .kill_on_drop(true);
    match tokio::time::timeout(Duration::from_secs(60), cmd.output()).await {
        Ok(Ok(out)) if out.status.success() => serde_json::from_slice::<Value>(&out.stdout)
            .ok()
            .and_then(|v| {
                v["error"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
            }),
        _ => None,
    }
}

/// Fast-forward the checkout to origin/main when that is safe (service.py self_update): (restart, note), restart
/// when HEAD is now newer than what this process runs, the note saying why nothing was done.
async fn self_update(root: &Path, running: &str) -> (bool, String) {
    let out = |r: Option<(i32, String)>| r.map(|(_, o)| o).unwrap_or_default();
    let common = out(git_in(root, &["rev-parse", "--git-common-dir"], 30).await);
    if common.is_empty() {
        return (false, "cannot find the checkout update lock".into());
    }
    let _lock = match crate::lock::acquire(&root.join(common).join("tico-update.lock")) {
        Ok(lock) => lock,
        Err(_) => return (false, "waiting for the checkout update lock".into()),
    };
    let branch = out(git_in(root, &["rev-parse", "--abbrev-ref", "HEAD"], 30).await);
    if branch != "main" {
        return (
            false,
            format!(
                "checkout is on {}, not main",
                if branch.is_empty() {
                    "an unknown branch"
                } else {
                    &branch
                }
            ),
        );
    }
    let mut repair_note = String::new();
    let mut status =
        match git_in(root, &["status", "--porcelain", "--untracked-files=no"], 30).await {
            Some((0, status)) => status,
            _ => return (false, "could not inspect checkout changes".into()),
        };
    let mut found = Value::Null;
    if !status.is_empty() {
        found = checkout_links(root, true).await;
        let restored = found["restored"].as_array().map_or(0, Vec::len);
        if restored > 0 {
            repair_note = found["note"].as_str().unwrap_or_default().to_string();
            log(&format!("Tico update: {repair_note}"));
        }
        status = match git_in(root, &["status", "--porcelain", "--untracked-files=no"], 30).await {
            Some((0, status)) => status,
            _ => return (false, "could not inspect checkout changes".into()),
        };
    }
    // A refused batch must reach the dirty-checkout path without a second repair changing part of it.
    if status.is_empty() || found["flattened"].as_array().is_none_or(Vec::is_empty) {
        if let Some(note) = crate::repositories::repair_instruction_links(
            root,
            &crate::safegit::clean_environment(&crate::env::process_environment()),
        )
        .await
        {
            let status = git_in(root, &["status", "--porcelain", "--untracked-files=no"], 30)
                .await
                .map(|(_, status)| status)
                .unwrap_or_default();
            return (
                false,
                format!(
                    "{note}; changed files: {}",
                    crate::repositories::changed_file_names(&status)
                ),
            );
        }
        status = match git_in(root, &["status", "--porcelain", "--untracked-files=no"], 30).await {
            Some((0, status)) => status,
            _ => return (false, "could not inspect checkout changes".into()),
        };
    }
    if !status.is_empty() {
        let note = flattened_note(&found);
        return (
            false,
            format!(
                "checkout has uncommitted changes: {}{}",
                crate::repositories::changed_file_names(&status),
                if note.is_empty() {
                    note
                } else {
                    format!("; {note}")
                }
            ),
        );
    }
    let old = out(git_in(root, &["rev-parse", "HEAD"], 30).await);
    if git_in(root, &["fetch", "--quiet", "origin", "main"], 60)
        .await
        .is_none_or(|(c, _)| c != 0)
    {
        return (false, "fetch failed".into());
    }
    let changed = out(git_in(root, &["diff", "--name-only", "HEAD", "origin/main"], 30).await);
    if changed
        .split_whitespace()
        .any(|p| p == "backend/requirements.txt")
    {
        return (false, "backend/requirements.txt changed; a person runs pip install and scripts/tico-computer update".into());
    }
    if !changed.is_empty()
        && git_in(root, &["merge", "--ff-only", "--quiet", "origin/main"], 60)
            .await
            .is_none_or(|(c, _)| c != 0)
    {
        return (false, "main does not fast-forward".into());
    }
    let head = out(git_in(root, &["rev-parse", "HEAD"], 30).await);
    if head != old {
        log(&format!(
            "Tico runner: updated its checkout {}..{}; restarting when no turn is running",
            &old[..old.len().min(7)],
            &head[..head.len().min(7)]
        ));
    }
    (
        !running.is_empty() && !head.is_empty() && head != running,
        repair_note,
    )
}

fn checkout_commit(root: &Path) -> String {
    Some(git(root, &["rev-parse", "HEAD"]))
        .filter(|c| is_commit(c))
        .unwrap_or_default()
}

/// The release a checkout's HEAD is exactly on, the image's TICO_VERSION in Docker, or "".
fn current_release(root: &Path) -> String {
    let value = if kind() == "docker" {
        std::env::var("TICO_VERSION").unwrap_or_default()
    } else {
        git(root, &["describe", "--tags", "--exact-match", "HEAD"])
    };
    let value = value.trim().trim_start_matches('v').to_string();
    if key(&value).is_some() {
        value
    } else {
        String::new()
    }
}

fn manifest_commit(root: &Path) -> String {
    let text = crate::regular_file::text(
        root.join("release-manifest.json"),
        crate::regular_file::CONTENT,
    )
    .unwrap_or_default();
    let value: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
    Some(text_of(&value["commit"]))
        .filter(|c| is_commit(c))
        .unwrap_or_default()
}

/// Which commit this process runs, for `scripts/tico-computer status` and the updater's health check (service.py record_revision).
pub fn record_revision(directory: &Path) {
    let revision = checkout_commit(&crate::env::root());
    let path = directory.join("runner-revision");
    if revision.len() != 40 {
        let _ = std::fs::remove_file(path);
        return;
    }
    let _ = std::fs::write(path, json!({"version": crate::runner::RUNNER_VERSION, "revision": revision, "started": epoch_s()}).to_string());
}

/// Record `head` as what this process runs, after a pull that changed nothing it runs (service.py adopt_revision).
fn adopt_revision(directory: &Path, head: &str) {
    let path = directory.join("runner-revision");
    let mut data: Value = std::fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(json!({}));
    if !data.is_object() {
        data = json!({});
    }
    data["version"] = json!(crate::runner::RUNNER_VERSION);
    data["revision"] = json!(head);
    let _ = std::fs::write(path, data.to_string());
}

fn try_read_status(directory: &Path) -> Result<Value, String> {
    let text =
        match crate::regular_file::text(directory.join(STATUS_FILE), crate::regular_file::SMALL) {
            Ok(text) => text,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(json!({})),
            Err(e) => return Err(format!("cannot read update status: {e}")),
        };
    let value: Value =
        serde_json::from_str(&text).map_err(|e| format!("cannot read update status: {e}"))?;
    if value.is_object() {
        Ok(value)
    } else {
        Err("update status must be an object".into())
    }
}

fn read_status(directory: &Path) -> Value {
    try_read_status(directory).unwrap_or_else(|_| json!({}))
}

/// The saved Docker update hold: None when there is none, an error when one is there but cannot be read.
fn read_hold(path: &Path) -> Result<Option<String>, String> {
    match std::fs::read_to_string(path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.to_string()),
        Ok(text) => match serde_json::from_str::<Value>(&text) {
            Ok(v) if v["to"].as_str().is_some_and(|to| !to.is_empty()) => {
                Ok(Some(text_of(&v["to"])))
            }
            _ => Err("it does not name an update".into()),
        },
    }
}

fn write_hold(directory: &Path, to: &str) -> std::io::Result<()> {
    let tmp = directory.join("docker-update-hold.tmp");
    std::fs::write(&tmp, json!({"to": to}).to_string())?;
    std::fs::rename(tmp, directory.join(HOLD_FILE))
}

fn write_status(directory: &Path, fields: Value) {
    let path = directory.join(STATUS_FILE);
    let tmp = directory.join("update-status.tmp");
    if std::fs::write(&tmp, fields.to_string()).is_ok() {
        let _ = std::fs::rename(tmp, path);
    }
}

/// The same bounded retry and cause history as release_update.py, also for failures before Python starts.
fn defer_update(directory: &Path, want: &str, reason: &str, transient: bool) -> (String, String) {
    let reason = reason
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(250)
        .collect::<String>();
    let before = read_status(directory);
    let before = if before["target"] == want {
        before
    } else {
        json!({})
    };
    let now = epoch_s();
    let count = before["deferrals"]
        .as_u64()
        .unwrap_or(0)
        .saturating_add(1)
        .min(DEFERRAL_DELAYS_S.len() as u64);
    let repeats = before["cause_count"].as_u64().unwrap_or(0);
    let since = before["deferred_since"]
        .as_f64()
        .filter(|s| repeats > 0 && *s >= 0.0 && *s <= now)
        .unwrap_or(now);
    let repeats = if transient {
        0
    } else if before["deferral_cause"] == reason {
        repeats.saturating_add(1).min(MAX_DEFERRALS)
    } else {
        1
    };
    let blocked = !transient && (repeats == MAX_DEFERRALS || now - since >= DEFERRAL_LIMIT_S);
    let prefix = if repeats == MAX_DEFERRALS {
        format!("update blocked after {repeats} tries: ")
    } else if blocked {
        "update blocked after two hours: ".into()
    } else {
        "update paused: ".into()
    };
    let delay = DEFERRAL_DELAYS_S[count as usize - 1];
    let error = format!(
        "{}; retrying in {} minutes",
        format!("{prefix}{reason}")
            .chars()
            .take(250)
            .collect::<String>(),
        delay / 60
    );
    let state = if blocked { "blocked" } else { "idle" };
    write_status(
        directory,
        json!({"state": state, "target": want, "error": error, "at": now,
        "not_before": now + delay as f64, "deferrals": count, "deferred_since": if transient { now } else { since },
        "deferral_cause": if transient { "" } else { &reason }, "cause_count": repeats}),
    );
    (state.into(), error)
}

fn deferred_outcome(status: &Value, want: &str) -> Option<(String, String)> {
    (status["target"] == want
        && matches!(
            status["state"].as_str(),
            Some("idle" | "waiting" | "busy" | "blocked")
        )
        && status["not_before"].as_f64().is_some_and(|t| epoch_s() < t))
    .then(|| (text_of(&status["state"]), text_of(&status["error"])))
}

fn updater_running(directory: &Path) -> Result<bool, String> {
    use std::os::unix::fs::MetadataExt;
    use std::os::unix::io::AsRawFd;
    let file = crate::regular_file::open(
        &directory.join(PROCESS_LOCK),
        std::fs::OpenOptions::new().create(true).append(true),
        crate::regular_file::SMALL,
    )
    .map_err(|e| e.to_string())?;
    if file.metadata().map_err(|e| e.to_string())?.nlink() != 1 {
        return Err("not a regular update lock file".into());
    }
    // SAFETY: flock acts on this open file; the guard releases a successful probe even across concurrent forks.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
        let _guard = crate::lock::FileLock::from_locked(file);
        return Ok(false);
    }
    let error = std::io::Error::last_os_error();
    if error.kind() == std::io::ErrorKind::WouldBlock {
        Ok(true)
    } else {
        Err(error.to_string())
    }
}

fn update_unit(pid: u32) -> String {
    format!("tico-update-{pid}-{}", uuid::Uuid::new_v4().simple())
}

fn one_line(text: &str) -> String {
    text.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .filter(|c| !c.is_control())
        .take(180)
        .collect()
}

fn update_log(path: &Path, message: &str) {
    use std::io::Write;
    if let Ok(mut file) = crate::regular_file::open(
        path,
        std::fs::OpenOptions::new().create(true).append(true),
        u64::MAX,
    ) {
        let _ = writeln!(file, "Tico update: {message}");
    }
}

/// A lingering user manager need not inherit a login shell's bus variables. Keep explicit settings intact.
pub(crate) fn user_bus_env(env: &crate::env::Env, uid: u32) -> crate::env::Env {
    if !env.contains_key("XDG_RUNTIME_DIR") {
        if let Some(address) = env
            .get("DBUS_SESSION_BUS_ADDRESS")
            .filter(|s| !s.is_empty())
        {
            // systemd uses an explicit session bus only when XDG_RUNTIME_DIR is unset.
            return [("DBUS_SESSION_BUS_ADDRESS".into(), address.clone())].into();
        }
    }
    let mut bus = crate::env::Env::new();
    let runtime = env
        .get("XDG_RUNTIME_DIR")
        .filter(|s| !s.is_empty())
        .cloned()
        .unwrap_or_else(|| format!("/run/user/{uid}"));
    let address = env
        .get("DBUS_SESSION_BUS_ADDRESS")
        .filter(|s| !s.is_empty())
        .cloned()
        .unwrap_or_else(|| format!("unix:path={runtime}/bus"));
    bus.insert("XDG_RUNTIME_DIR".into(), runtime);
    bus.insert("DBUS_SESSION_BUS_ADDRESS".into(), address);
    bus
}

/// Only failures before contacting the manager can safely use another launch path. An ambiguous start must not
/// launch a second updater. setsid leaves the cgroup intact, so only KillMode=process/none lets it survive restart.
fn systemd_start(
    cmd: &mut Command,
    unit: &str,
    bus: &crate::env::Env,
    log_path: &Path,
    run: &mut impl FnMut(&mut Command) -> std::io::Result<std::process::Output>,
) -> Result<bool, String> {
    let (error, can_detach) = match run(cmd) {
        Ok(done) if done.status.success() => return Ok(true),
        Ok(done) => {
            let stderr = one_line(&String::from_utf8_lossy(&done.stderr));
            let can_detach = stderr.starts_with("Failed to connect to bus:")
                || stderr.starts_with("Failed to set bus address:")
                || stderr.starts_with("Failed to connect to user scope bus via local transport:");
            let detail = if stderr.is_empty() {
                String::new()
            } else {
                format!(": {stderr}")
            };
            (
                format!(
                    "systemd-run exited {}{detail}",
                    done.status.code().unwrap_or(-1)
                ),
                can_detach,
            )
        }
        Err(e) => (
            format!("systemd-run: {e}"),
            e.kind() == std::io::ErrorKind::NotFound,
        ),
    };
    update_log(log_path, &error);
    if !can_detach {
        return Err(error);
    }
    let mut show = Command::new("systemctl");
    show.args(["--user", "show", "--property=KillMode", "--value", unit])
        .envs(bus)
        .stdin(Stdio::null());
    let mode = run(&mut show)
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
        .unwrap_or_default();
    if matches!(mode.as_str(), "process" | "none") {
        update_log(
            log_path,
            &format!("using a detached updater (KillMode={mode})"),
        );
        return Ok(false);
    }
    let mode = if mode.is_empty() { "unknown" } else { &mode };
    Err(format!("{error}; detached update unsafe (KillMode={mode})"))
}

/// What a fast-forward to main meant for this process (Follower::advance).
enum Moved {
    /// Nothing moved; why, when there is a reason.
    Not(String),
    /// Moved, and nothing the runner runs changed: the new head is what runs.
    Adopted(String),
    /// Moved onto new runner code whose binary is ready: restart once no turn runs.
    Restart,
}

/// The updater sidecar next to a Docker runner (release_update.py `Sidecar`).
struct Sidecar {
    url: String,
    token_file: PathBuf,
}

impl Sidecar {
    fn from_env() -> Sidecar {
        Sidecar {
            url: std::env::var("TICO_UPDATER_URL")
                .unwrap_or_default()
                .trim_end_matches('/')
                .to_string(),
            token_file: PathBuf::from(
                std::env::var("TICO_UPDATER_TOKEN_FILE")
                    .unwrap_or_else(|_| "/control/updater-token".into()),
            ),
        }
    }

    async fn call(&self, post: Option<Value>) -> Result<Value, String> {
        let token = std::fs::read_to_string(&self.token_file)
            .unwrap_or_default()
            .trim()
            .to_string();
        let http = crate::tls::http_builder()
            .timeout(Duration::from_secs(10))
            .build()
            .map_err(|e| e.to_string())?;
        let request = match &post {
            Some(body) => http.post(format!("{}/update", self.url)).json(body),
            None => http.get(format!("{}/status", self.url)),
        };
        let reply = request
            .bearer_auth(token)
            .send()
            .await
            .map_err(|_| "unreachable".to_string())?;
        let status = reply.status().as_u16();
        if !(200..300).contains(&status) {
            return Err(status.to_string());
        }
        Ok(reply.json().await.unwrap_or(json!({})))
    }
}

#[derive(Default)]
struct Inner {
    desired: Option<String>,
    features: Value,
    state: String,
    error: String,
    target: String,
    pending: Option<String>,
    pending_since: Option<Instant>,
    running: bool,
    /// Monotonic generation bumped when `blocks_claims` launches or updates `running`/`pending`, so a concurrent
    /// `decide()` whose `.await` started earlier never clobbers an in-progress launch.
    epoch: u64,
    /// The last disk-full failure seen and the free bytes then: (marker, baseline) (release_update.py space_freed).
    disk_failure: Option<(String, u64)>,
    /// The commit this process runs; a pull that changes no runner code moves it without a restart.
    revision: String,
    checkout: Option<Value>,
    checkout_at: Option<Instant>,
    /// A check of main (follow_main) or a Restart's take_main is under way, preparation and rollback included: the
    /// other waits for none and starts nothing (MainTurn). A preparation can outlast CHECKOUT_EVERY (PREPARE_LIMIT_S).
    main_busy: bool,
    update_note: String,
    /// A main whose runner could not be prepared was backed out; main is not taken again before this.
    prepare_after: Option<Instant>,
    /// The checkout moved to newer runner code: exit once no turn runs, never draining for it (service.py restart_due).
    restart_due: bool,
    /// The Docker update this process saw changing containers (Follower::unsettled): held here as well as on disk,
    /// so a hold that could not be saved is not forgotten while this process runs.
    docker_hold: Option<String>,
    /// When a blocked update's changed checkout files were last looked at (CLEAN_CHECK_EVERY).
    clean_checked_at: Option<Instant>,
    /// Whether work was running at the last claim check (Follower::blocks_claims): a refusal is retried only while idle.
    active: bool,
}

pub struct Follower {
    directory: PathBuf,
    root: PathBuf,
    kind: &'static str,
    release: String,
    started: String,
    commit: String,
    pinned: bool,
    /// The computer's `drain_timeout_seconds` (at least DRAIN_WAIT_S), if it set one: how long a checkout's drain waits
    /// for running turns before it gives claims back and tries the update again later. Without one it waits for them.
    drain_timeout: Option<Duration>,
    /// Supervised, and neither `self_update: false` nor TICO_RUNNER_SELF_UPDATE=0 (service.py under_supervisor).
    self_update: bool,
    /// Gets the runner binary for the checkout as it now is (`python -m runner_support.engine prepare`); non-zero on failure.
    prepare: Vec<String>,
    sidecar: Sidecar,
    /// When this process started (epoch seconds): an update refused before it is tried again once.
    born: f64,
    inner: Mutex<Inner>,
}

/// Clears `Inner::main_busy` when the check or take_main holding it ends, a cancelled or panicking one included.
struct MainTurn<'a>(&'a Follower);

impl Drop for MainTurn<'_> {
    fn drop(&mut self) {
        self.0.inner.lock().unwrap().main_busy = false;
    }
}

static SHARED: OnceLock<Follower> = OnceLock::new();

/// Set up once at start, before the loop.
pub fn init(config: &Map<String, Value>, directory: &Path) {
    let root = crate::env::root();
    let kind = kind();
    let env = |k: &str| std::env::var(k).unwrap_or_default();
    // A checkout with `self_update: false` stays where it is; a container always has that flag, so it uses the sidecar.
    let pinned = config.get("pinned") == Some(&Value::Bool(true))
        || env("TICO_RUNNER_PINNED") == "1"
        || (kind != "docker"
            && (config.get("self_update") == Some(&Value::Bool(false))
                || env("TICO_RUNNER_SELF_UPDATE") == "0"));
    let started = if kind == "docker" {
        String::new()
    } else {
        checkout_commit(&root)
    };
    let commit = Some(manifest_commit(&root))
        .filter(|c| !c.is_empty())
        .unwrap_or_else(|| started.clone());
    let release = current_release(&root);
    let self_update = supervised()
        && config.get("self_update") != Some(&Value::Bool(false))
        && env("TICO_RUNNER_SELF_UPDATE") != "0";
    let _ = SHARED.set(Follower {
        directory: directory.to_path_buf(),
        root,
        kind,
        release,
        commit,
        pinned,
        drain_timeout: config
            .get("drain_timeout_seconds")
            .and_then(Value::as_u64)
            .filter(|s| *s > 0)
            .map(|s| Duration::from_secs(s.max(DRAIN_WAIT_S))),
        self_update,
        prepare: [
            crate::env::python().to_string_lossy().into_owned(),
            "-m".into(),
            "runner_support.engine".into(),
            "prepare".into(),
        ]
        .into(),
        sidecar: Sidecar::from_env(),
        born: epoch_s(),
        inner: Mutex::new(Inner {
            state: "idle".into(),
            revision: started.clone(),
            ..Default::default()
        }),
        started,
    });
}

pub fn shared() -> Option<&'static Follower> {
    #[cfg(test)]
    if let Some(own) = OWN.with(|own| own.get()) {
        return Some(own);
    }
    SHARED.get()
}

#[cfg(test)]
thread_local! {
    /// A feature one test's server takes. The shared follower is every test's, and any of them may poll it.
    pub static FEATURE_ON: std::cell::Cell<Option<&'static str>> = const { std::cell::Cell::new(None) };
    /// The follower one test's loops ask in place of the shared one, for an update only that test sees.
    pub static OWN: std::cell::Cell<Option<&'static Follower>> = const { std::cell::Cell::new(None) };
}

/// Whether the server said it takes `name` (`runners/desired` features); false before it answered.
pub fn feature(name: &str) -> bool {
    #[cfg(test)]
    if FEATURE_ON.with(|on| on.get()) == Some(name) {
        return true;
    }
    shared().is_some_and(|f| f.inner.lock().unwrap().features[name] == true)
}

impl Follower {
    /// Ask the server's release (`desired` when the stream already said it), then decide.
    pub async fn poll(&self, client: &Client, desired: Option<String>) {
        let desired = match desired {
            Some(d) => d,
            None => match client
                .get(&format!("runners/desired?{}", kind_query()))
                .await
            {
                Ok(answer) => {
                    self.inner.lock().unwrap().features = answer["features"].clone();
                    text_of(&answer["version"])
                }
                // A server from before this existed: nothing is sent it.
                Err(e) if e.status == 404 || e.status == 405 => {
                    self.inner.lock().unwrap().desired = None;
                    return self.decide().await;
                }
                Err(_) => return, // a blip: keep what we knew
            },
        };
        self.inner.lock().unwrap().desired = Some(desired);
        self.decide().await;
    }

    /// After an update that ran out of disk: whether space has freed since, so it is tried again at once
    /// (release_update.py space_freed). The baseline is the status's `disk_free`, else the free space first seen.
    fn space_freed(&self, status: &Value, error: &str) -> bool {
        if !disk_space_error(error) {
            return false;
        }
        let at = if self.kind == "docker" {
            PathBuf::from("/")
        } else {
            self.directory.clone()
        };
        let Some((_, free)) = crate::readiness::disk_usage(&at) else {
            return false;
        };
        let to = Some(text_of(&status["to"]))
            .filter(|t| !t.is_empty())
            .unwrap_or_else(|| text_of(&status["target"]));
        let marker = format!("{to}\u{0}{error}\u{0}{}", status["at"]);
        let mut s = self.inner.lock().unwrap();
        let baseline = status["disk_free"]
            .as_u64()
            .unwrap_or_else(|| match &s.disk_failure {
                Some((m, b)) if *m == marker => *b,
                _ => free,
            });
        s.disk_failure = Some((marker, baseline));
        free > baseline
    }

    /// After a failure caused by an old Git lock (`git_locks.py` / `gitlocks.rs`): whether that lock file is
    /// gone now, so the update retries at once instead of waiting RETRY_AFTER_S.
    fn lock_cleared(&self, status: &Value, error: &str) -> bool {
        let Some(lock_path) = reported_lock_path(status, error) else {
            return false;
        };
        if !lock_path.is_absolute()
            || lock_path.extension().and_then(|e| e.to_str()) != Some("lock")
            || lock_path
                .components()
                .any(|c| matches!(c, std::path::Component::ParentDir))
        {
            return false;
        }
        let Some(roots) = crate::gitlocks::checkout_metadata(&self.root) else {
            return false;
        };
        let mut ancestor = lock_path.parent();
        let in_meta = loop {
            let Some(dir) = ancestor else {
                break false;
            };
            match std::fs::symlink_metadata(dir) {
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => ancestor = dir.parent(),
                Ok(_) => match dir.canonicalize() {
                    Ok(real) => break roots.iter().any(|meta| real.starts_with(meta)),
                    Err(_) => break false,
                },
                Err(_) => break false,
            }
        };
        if !in_meta {
            return false;
        }
        matches!(
            std::fs::symlink_metadata(&lock_path),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound
        )
    }

    /// (state, error) of the last update to `want` when it should not be tried again yet.
    async fn outcome(&self, want: &str) -> Option<(String, String)> {
        if self.kind == "docker" {
            // An updater that does not answer cannot start the update, so the update is not due: holding claims for
            // it would leave new work waiting until every running turn ends, for as long as the updater is away.
            let status = match self.sidecar.call(None).await {
                Ok(status) => status,
                Err(code) if code == "unreachable" => {
                    return Some(("failed".into(), "the updater did not answer".into()))
                }
                Err(code) => {
                    return Some(("failed".into(), format!("the updater answered {code}")))
                }
            };
            let to = text_of(&status["to"]);
            if to.trim_start_matches('v') != want {
                return None;
            }
            return match status["state"].as_str().unwrap_or_default() {
                s @ ("rolled_back" | "failed") => {
                    let error = text_of(&status["message"]);
                    (!self.space_freed(&status, &error))
                        .then(|| (s.into(), disk_error_message(&error)))
                }
                "pulling" | "restarting" => Some(("updating".into(), String::new())),
                // The image came up but does not say it is `want`: never loop on pulling it again.
                "healthy" => Some((
                    "failed".into(),
                    format!(
                        "updated to {want}, but this runner still reports {}",
                        if self.release.is_empty() {
                            "no release"
                        } else {
                            &self.release
                        }
                    ),
                )),
                _ => None,
            };
        }
        let status = try_read_status(&self.directory);
        match updater_running(&self.directory) {
            Ok(true) => return Some(("updating".into(), String::new())),
            Err(e) => {
                return Some(
                    status
                        .as_ref()
                        .ok()
                        .and_then(|s| deferred_outcome(s, want))
                        .unwrap_or_else(|| {
                            defer_update(
                                &self.directory,
                                want,
                                &format!("cannot check the updater: {e}"),
                                false,
                            )
                        }),
                )
            }
            Ok(false) => {}
        }
        let status = match status {
            Ok(status) => status,
            Err(e) => return Some(defer_update(&self.directory, want, &e, false)),
        };
        if text_of(&status["target"]) != want {
            return None;
        }
        // A repaired launcher gets one fresh attempt, including failures saved before launchers had build IDs.
        if status["state"] == "failed"
            && text_of(&status["error"]).starts_with("could not start the update:")
            && status["launcher"] != crate::BUILD_ID
        {
            return None;
        }
        let at = status["at"]
            .as_f64()
            .or_else(|| text_of(&status["at"]).parse().ok())
            .unwrap_or(0.0);
        let age = epoch_s() - at;
        // A refusal changed nothing (no checkout, no restart), so trying it again cannot loop: once on every start of
        // this runner, and as soon as the changed files it named are gone.
        if status["state"] == "blocked" && at < self.born {
            return None;
        }
        if status["state"] == "blocked"
            && text_of(&status["error"]).starts_with("the checkout has ")
            && self.checkout_clean_now().await
        {
            return None;
        }
        if matches!(
            status["state"].as_str(),
            Some("idle" | "waiting" | "busy" | "blocked")
        ) {
            if let Some(not_before) = status["not_before"].as_f64() {
                return (epoch_s() < not_before)
                    .then(|| (text_of(&status["state"]), text_of(&status["error"])));
            }
        }
        if status["state"] == "blocked"
            && age >= BLOCKED_RETRY_S
            && !self.inner.lock().unwrap().active
        {
            return None;
        }
        match status["state"].as_str().unwrap_or_default() {
            "updating" if age < STALE_UPDATING_S => Some(("updating".into(), String::new())),
            "updating" => {
                let error = "the update stopped without an outcome";
                write_status(
                    &self.directory,
                    json!({"state": "failed", "target": want, "error": error, "at": epoch_s()}),
                );
                Some(("failed".into(), error.into()))
            }
            s @ ("failed" | "rolled_back" | "blocked") if age < RETRY_AFTER_S => {
                let mut error = text_of(&status["error"]);
                if s == "blocked" && error.starts_with("the checkout is on branch ") {
                    if let Some(note) = branch_note(&self.root, want).await {
                        error = note;
                    }
                }
                if s == "blocked" && error.starts_with("the checkout has ") {
                    let found = checkout_links(&self.root, false).await;
                    let note = flattened_note(&found);
                    if found["only_flattened"] == true {
                        error = note;
                    } else if !note.is_empty() && !error.contains("flattened link") {
                        error = format!("{error}; {note}");
                    }
                }
                // Checkout file names are not disk errors.
                (!self.space_freed(&status, &error) && !self.lock_cleared(&status, &error)).then(
                    || {
                        (
                            s.into(),
                            if s == "blocked" {
                                error
                            } else {
                                disk_error_message(&error)
                            },
                        )
                    },
                )
            }
            _ => None,
        }
    }

    /// Whether the checkout has no changed tracked files now (release_update.py's own check), looked at no more than
    /// every CLEAN_CHECK_EVERY; false when unknown or not yet due.
    async fn checkout_clean_now(&self) -> bool {
        {
            let mut s = self.inner.lock().unwrap();
            if s.clean_checked_at
                .is_some_and(|t| t.elapsed() < CLEAN_CHECK_EVERY)
            {
                return false;
            }
            s.clean_checked_at = Some(Instant::now());
        }
        matches!(
            git_in(&self.root, &["status", "--porcelain", "--untracked-files=no"], 30).await,
            Some((0, out)) if out.trim().is_empty()
        )
    }

    fn no_updater_hint(want: &str) -> String {
        if std::env::var("TICO_RUNNER_COMPOSE").as_deref() == Ok("1") {
            return "no updater is set up; run docker compose pull && docker compose up -d on this box".into();
        }
        format!("no updater is set up; move this runner onto the compose file that has one: on this box run curl -fsSL https://github.com/ticoteam/tico/releases/download/v{want}/install.sh -o install.sh && sh install.sh --runner --url <your Tico address> --code <new code from Settings > Computers > Add computer> --label <name>")
    }

    /// Why this runner must hold work for a Docker update that may still change containers, or None. Once the updater
    /// says `restarting` or `uncertain`, Docker may stop this runner (an accepted stop outlives its client), so the
    /// hold is kept in memory and on disk and ends only when the updater answers with that update's outcome: not when
    /// it stops answering, loses its status, or this runner restarts. A saved hold that cannot be read holds until it
    /// is removed. Only no hold at all, with no such update, lets a missing updater leave the runner claiming.
    async fn unsettled(&self) -> Option<String> {
        if self.kind != "docker" {
            return None;
        }
        let mut unsaved = None;
        let reason = self.hold_reason(&mut unsaved).await?;
        // Until the hold is saved, every check says why a restart would lose it.
        Some(match unsaved {
            Some(e) => {
                format!("{reason} (could not save this hold, so a restart would lose it: {e})")
                    .trim()
                    .to_string()
            }
            None => reason,
        })
    }

    /// Follower::unsettled without the save error, which goes to `unsaved`.
    async fn hold_reason(&self, unsaved: &mut Option<String>) -> Option<String> {
        let path = self.directory.join(HOLD_FILE);
        let mut saved = read_hold(&path);
        let memory = self.inner.lock().unwrap().docker_hold.clone();
        // A hold only memory has is saved again on every check, whatever the updater answers, until it is on disk.
        if let Some(to) = memory.as_ref().filter(|to| !to.is_empty()) {
            if saved.as_ref().ok() != Some(&Some(to.clone())) {
                match write_hold(&self.directory, to) {
                    Ok(()) => saved = Ok(Some(to.clone())),
                    Err(e) => *unsaved = Some(e.to_string()),
                }
            }
        }
        let held: Option<Result<String, String>> = match (&memory, &saved) {
            (Some(to), _) => Some(Ok(to.clone())),
            (None, Ok(to)) => to.clone().map(Ok),
            (None, Err(why)) => Some(Err(why.clone())),
        };
        let unknown = |why: &str| {
            format!("holding work: the saved Docker update hold cannot be read ({why}); end it by hand once Docker shows one runner container (docs/updates.md)")
        };
        if self.sidecar.url.is_empty() {
            return held.map(|h| match h {
                Ok(to) => format!("holding work: the updater was changing containers for {to} and no updater is set up"),
                Err(why) => unknown(&why),
            });
        }
        let answer = self.sidecar.call(None).await;
        let (state, to) = match &answer {
            Ok(status) => (
                status["state"].as_str().unwrap_or_default().to_string(),
                text_of(&status["to"]),
            ),
            Err(_) => (String::new(), String::new()),
        };
        if state == "restarting" || state == "uncertain" {
            self.inner.lock().unwrap().docker_hold = Some(to.clone());
            if saved.as_ref().ok() != Some(&Some(to.clone())) {
                *unsaved = write_hold(&self.directory, &to)
                    .err()
                    .map(|e| e.to_string());
            }
            return Some(
                answer
                    .map(|status| text_of(&status["message"]))
                    .unwrap_or_default(),
            );
        }
        let held = match held? {
            Ok(to) => to,
            Err(why) => return Some(unknown(&why)),
        };
        // Settled only by that update's own outcome; a target that is not known never matches.
        if !held.is_empty()
            && to == held
            && matches!(state.as_str(), "rolled_back" | "failed" | "healthy")
        {
            return match std::fs::remove_file(&path) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                    Some(format!("holding work: the update to {held} settled, but its saved hold could not be removed: {e}"))
                }
                _ => {
                    self.inner.lock().unwrap().docker_hold = None;
                    None
                }
            };
        }
        let held = if held.is_empty() {
            "an unknown release".to_string()
        } else {
            held
        };
        Some(match answer {
            // An updater that lost its status never says: the way out is by hand (docs/updates.md).
            Ok(_) => format!("holding work: the updater was changing containers for {held} and has not said how that ended (it says {}); if it lost its status, end the hold by hand (docs/updates.md)", if state.is_empty() { "nothing" } else { &state }),
            Err(code) if code == "unreachable" => format!("holding work: the updater was changing containers for {held} and does not answer"),
            Err(code) => format!("holding work: the updater was changing containers for {held} and answered {code}"),
        })
    }

    async fn decide(&self) {
        let (want, epoch) = {
            let s = self.inner.lock().unwrap();
            (s.desired.clone().unwrap_or_default(), s.epoch)
        };
        let verdict: Option<(String, String)> = if let Some(error) = self.unsettled().await {
            Some(("updating".into(), error))
        } else if want.is_empty() || !behind(&self.release, &want) {
            Some(("idle".into(), String::new()))
        } else if self.pinned {
            Some((
                "pinned".into(),
                format!("pinned to this release; the server runs {want}"),
            ))
        } else if self.kind != "docker" && !supervised() {
            Some(("blocked".into(), NO_SUPERVISOR.into()))
        } else if self.kind == "docker" && self.sidecar.url.is_empty() {
            Some(("blocked".into(), Self::no_updater_hint(&want)))
        } else {
            self.outcome(&want).await
        };
        let mut s = self.inner.lock().unwrap();
        if s.epoch != epoch {
            // A launch or deferral since this check began: its verdict never replaces that newer state, but an update
            // it saw under way (an unsettled Docker hold, a pull or restart) still closes claims until a later check.
            if let Some((state, error)) = verdict.filter(|(state, _)| state == "updating") {
                if !s.running {
                    s.running = true;
                    s.state = state;
                    s.error = error;
                }
            }
            return;
        }
        s.target = want.clone();
        s.pending = None;
        s.running = false;
        match verdict {
            Some((state, error)) => {
                s.running = state == "updating";
                s.state = state;
                s.error = error;
                s.pending_since = None;
            }
            None => {
                s.state = "waiting".into();
                s.error.clear();
                s.pending = Some(want);
                s.pending_since.get_or_insert_with(Instant::now);
            }
        }
    }

    /// A pending update drains immediately, including a prepared main checkout waiting for restart.
    pub fn draining(&self) -> bool {
        let s = self.inner.lock().unwrap();
        s.pending.is_some() || s.running || s.restart_due
    }

    /// Whether claims stay closed for an update now, with `jobs` closed while it is decided: an update starts the moment
    /// nothing runs, and no job may begin under it. With none due they are left open, not even closed for a moment: the
    /// heartbeat would tell the hub so, and it takes back every job that has not begun.
    pub async fn holds_claims(
        &self,
        jobs: &crate::jobs::Jobs,
        active: bool,
        restarting: bool,
    ) -> bool {
        if !self.draining() {
            self.inner.lock().unwrap().active = active;
            jobs.close(restarting);
            return false;
        }
        let blocked = !jobs.close(true) && self.blocks_claims(active).await;
        jobs.close(restarting || self.draining());
        blocked
    }

    /// True while an update is due or under way; starts it once every claim has settled.
    pub async fn blocks_claims(&self, active: bool) -> bool {
        let (pending, since, drain, planned) = {
            let mut s = self.inner.lock().unwrap();
            s.active = active;
            let drain = s.features["runner_drain"] == true;
            if s.running || (drain && s.restart_due) {
                return true;
            }
            match &s.pending {
                None => return false,
                Some(p) => (
                    p.clone(),
                    s.pending_since,
                    drain,
                    s.features["planned_drain"] == true,
                ),
            }
        };
        if !active {
            // A check of main may be preparing or rolling back this checkout: the release update starts after it.
            if self.main_busy() {
                return true;
            }
            {
                let mut s = self.inner.lock().unwrap();
                if s.running || s.pending.as_deref() != Some(pending.as_str()) {
                    return s.running || s.pending.is_some() || s.restart_due;
                }
                s.pending = None;
                s.pending_since = None;
                s.running = true;
                s.state = "updating".into();
                s.epoch += 1;
            }
            self.launch(&pending).await;
            return self.draining();
        }
        // A drain keeps claims closed until running turns finish; only a configured drain_timeout_seconds gives them back
        // meanwhile (on an old server, after its claim window as well).
        let limit = self.drain_timeout.map(|t| {
            if drain {
                t
            } else {
                t.max(Duration::from_secs(DRAIN_S + DRAIN_WAIT_S))
            }
        });
        if !planned
            && self.kind != "docker"
            && since.zip(limit).is_some_and(|(t, l)| t.elapsed() >= l)
        {
            // Preparation can outlast the turn cap. Give claims back instead of draining without an end.
            let (state, error) = defer_update(
                &self.directory,
                &pending,
                "this computer still has work running",
                true,
            );
            #[cfg(test)]
            tests::BEFORE_DEFERRAL.with(|hook| {
                if let Some(hook) = hook.borrow().as_ref() {
                    hook(self);
                }
            });
            let mut s = self.inner.lock().unwrap();
            // Only the update this deferred: one started meanwhile, or a newer target a check put in its place,
            // still holds claims.
            if s.running || s.pending.as_deref() != Some(pending.as_str()) {
                return s.running || s.pending.is_some() || s.restart_due;
            }
            s.pending = None;
            s.pending_since = None;
            s.state = state;
            s.error = error;
            s.epoch += 1;
            return false;
        }
        drain || since.is_some_and(|t| t.elapsed().as_secs() >= DRAIN_S)
    }

    async fn launch(&self, want: &str) {
        let started = if self.kind == "docker" {
            match self.sidecar.call(Some(json!({"version": want}))).await {
                Ok(_) => Ok(()),
                Err(code) if code == "409" => Ok(()), // the updater is already on it
                Err(code) if code == "unreachable" => Err("the updater did not answer".to_string()),
                Err(code) => Err(format!("the updater answered {code}")),
            }
        } else {
            self.spawn(want)
        };
        self.launched(want, started);
    }

    fn launched(&self, want: &str, started: Result<(), String>) {
        let deferred = started
            .as_ref()
            .err()
            .filter(|_| self.kind != "docker")
            .map(|why| defer_update(&self.directory, want, why, false));
        let mut s = self.inner.lock().unwrap();
        s.pending = None;
        s.pending_since = None;
        s.epoch += 1;
        match started {
            Ok(()) => {
                log(&format!("Tico runner: updating to {want}"));
                s.state = "updating".into();
                s.running = true;
            }
            Err(why) => {
                s.running = false;
                if let Some((state, error)) = deferred {
                    s.state = state;
                    s.error = error;
                } else {
                    s.state = "failed".into();
                    s.error = format!("could not start the update: {why}");
                    write_status(
                        &self.directory,
                        json!({"state": "failed", "target": want, "error": s.error, "at": epoch_s(), "launcher": crate::BUILD_ID}),
                    );
                }
                update_log(&self.directory.join("update.log"), &s.error);
            }
        }
    }

    /// `python -m runner_support.release_update` as its own process, so it outlives the runner it restarts. Under systemd the
    /// runner's unit kills its whole cgroup on restart, so the update is a transient unit of its own (release_update.py spawn).
    fn spawn(&self, want: &str) -> Result<(), String> {
        self.spawn_with(
            want,
            &std::env::vars().collect(),
            |cmd| cmd.output(),
            |cmd| cmd.spawn().map(|_| ()),
        )
    }

    fn spawn_with(
        &self,
        want: &str,
        env: &crate::env::Env,
        mut run: impl FnMut(&mut Command) -> std::io::Result<std::process::Output>,
        mut detach: impl FnMut(&mut Command) -> std::io::Result<()>,
    ) -> Result<(), String> {
        if updater_running(&self.directory).map_err(|e| format!("cannot check the updater: {e}"))? {
            return Ok(());
        }
        let python = crate::env::python();
        let pid = std::process::id().to_string();
        let dir = self.directory.to_string_lossy().to_string();
        let root = self.root.to_string_lossy().to_string();
        let args: Vec<String> = [
            "-m",
            "runner_support.release_update",
            "--root",
            &root,
            "--version",
            want,
            "--state-dir",
            &dir,
            "--pid",
            &pid,
            "--started",
            &self.started,
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        // Another environment can move the shared checkout back to an updater with the old CLI.
        let roots: Vec<_> = crate::gitlocks::owned_roots()
            .iter()
            .map(|p| p.to_string_lossy().into_owned())
            .collect();
        let owned = serde_json::to_string(&roots).map_err(|e| e.to_string())?;
        let log_path = self.directory.join("update.log");
        let unit = env.get("TICO_SYSTEMD_UNIT").cloned().unwrap_or_default();
        // SAFETY: geteuid reads this process's effective UID.
        let bus = user_bus_env(env, unsafe { libc::geteuid() });
        if unit.ends_with(".service") && !unit.contains('/') {
            let mut cmd = Command::new("systemd-run");
            cmd.args([
                "--user",
                "--quiet",
                "--collect",
                "--service-type=exec",
                &format!("--unit={}", update_unit(std::process::id())),
                &format!("--working-directory={root}"),
            ]);
            cmd.envs(&bus)
                .env("SYSTEMD_COLORS", "0")
                .env("SYSTEMD_URLIFY", "0");
            for name in ["PATH", "HOME", "TICO_SUPERVISED", "TICO_RUNNER_KIND"] {
                if let Some(v) = env.get(name) {
                    if !v.is_empty() {
                        cmd.arg(format!("--setenv={name}={v}"));
                    }
                }
            }
            for (name, value) in &bus {
                cmd.arg(format!("--setenv={name}={value}"));
            }
            cmd.arg(format!("--setenv=TICO_SYSTEMD_UNIT={unit}"));
            cmd.arg(format!("--setenv=TICO_GIT_OWNED_ROOTS={owned}"));
            cmd.arg("--setenv=TICO_UPDATE_RETRY=short");
            let log = log_path.to_string_lossy();
            cmd.args([
                "-p",
                &format!("StandardOutput=append:{log}"),
                "-p",
                &format!("StandardError=append:{log}"),
            ]);
            cmd.arg(&python).args(&args).stdin(Stdio::null());
            if systemd_start(&mut cmd, &unit, &bus, &log_path, &mut run)? {
                return Ok(());
            }
        }
        use std::os::unix::process::CommandExt;
        let out = crate::regular_file::open(
            &log_path,
            std::fs::OpenOptions::new().create(true).append(true),
            u64::MAX,
        )
        .map_err(|e| format!("cannot open update.log: {e}"))?;
        let err = out
            .try_clone()
            .map_err(|e| format!("cannot copy update.log handle: {e}"))?;
        let mut cmd = Command::new(&python);
        cmd.args(&args)
            .env("TICO_GIT_OWNED_ROOTS", &owned)
            .env("TICO_UPDATE_RETRY", "short")
            .current_dir(&self.root)
            .stdin(Stdio::null())
            .stdout(out)
            .stderr(err);
        if unit.ends_with(".service") && !unit.contains('/') {
            cmd.envs(&bus);
        }
        // SAFETY: setsid is async-signal-safe; the child gets its own session, as Popen(start_new_session=True).
        unsafe {
            cmd.pre_exec(|| {
                crate::open_files::give_back();
                if libc::setsid() < 0 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
        detach(&mut cmd).map_err(|e| e.to_string())
    }

    /// What a heartbeat adds; nothing for a server that does not name a release.
    pub fn fields(&self, body: &mut Value) {
        let s = self.inner.lock().unwrap();
        if let Some(checkout) = s
            .checkout
            .as_ref()
            .filter(|_| s.desired.as_deref().is_none_or(|d| d.is_empty()))
        {
            body["checkout"] = checkout.clone();
        }
        if s.desired.is_none() {
            return;
        }
        body["release"] = json!(if self.release.is_empty() {
            "dev"
        } else {
            &self.release
        });
        body["kind"] = json!(self.kind);
        if s.features["runner_commit"] == true && !self.commit.is_empty() {
            body["commit"] = json!(self.commit);
        }
        if s.features["runner_entry"] == true {
            if let Some(entry) = entry() {
                body["entry"] = json!(entry);
            }
        }
        body["update"] = json!({"state": s.state, "target": s.target, "error": s.error.chars().take(300).collect::<String>()});
    }

    /// True when the server names a release: this runner follows it, not main.
    fn following(&self) -> bool {
        self.inner
            .lock()
            .unwrap()
            .desired
            .as_deref()
            .is_some_and(|d| !d.is_empty())
    }

    /// `follow_main` off the caller's path. Its `git fetch` of origin/main may take until its own timeout when GitHub is
    /// slow or unreachable, and the heartbeat that starts it must not wait for it: a runner's first heartbeat came 30 s
    /// late, past the conformance test's wait (#4704). `looked` runs once a check has finished, so the next heartbeat
    /// carries what it found; a pass that was not due (or a check still running) does not call it.
    pub fn follow_main_soon(
        &'static self,
        restarting: bool,
        looked: impl FnOnce() + Send + 'static,
    ) {
        tokio::spawn(async move {
            if self.follow_main(restarting).await {
                looked();
            }
        });
    }

    /// A check of main or a Restart's take_main is under way, preparation and rollback included. The loop does not exit
    /// for a restart meanwhile, and a release update does not start: both would cut it off mid-checkout.
    pub fn main_busy(&self) -> bool {
        self.inner.lock().unwrap().main_busy
    }

    /// The one check-and-update of main allowed at a time, or None while another runs.
    fn main_turn(&self) -> Option<MainTurn<'_>> {
        let mut s = self.inner.lock().unwrap();
        if s.main_busy {
            return None;
        }
        s.main_busy = true;
        Some(MainTurn(self))
    }

    /// On a server that names no release, every CHECKOUT_EVERY: how the checkout stands against origin/main, and,
    /// when supervised and only behind, fast-forward it and restart onto it once no turn runs; a pull that changes
    /// no runner code is adopted without one (service.py maintain). `restarting`: a restart is already due. True when
    /// it looked, false when it was not due.
    pub async fn follow_main(&self, restarting: bool) -> bool {
        if self.kind == "docker" || self.following() {
            return false;
        }
        // Held to the end, through any update's preparation and rollback: a pass due again meanwhile skips.
        let Some(_turn) = self.main_turn() else {
            return false;
        };
        let running = {
            let mut s = self.inner.lock().unwrap();
            if s.checkout_at.is_some_and(|t| t.elapsed() < CHECKOUT_EVERY) {
                return false;
            }
            s.checkout_at = Some(Instant::now());
            s.revision.clone()
        };
        let mut checkout = checkout_status(&self.root, &running).await;
        let restarting = restarting || self.restart_due();
        let stands = checkout.clone().unwrap_or(json!({}));
        let stale =
            stands["behind"].as_u64().unwrap_or(0) > 0 || stands["head"] != stands["running"];
        // The server may have named a release while the fetch ran: that release's update takes the checkout, not main.
        if !restarting
            && !self.following()
            && self.self_update
            && stands["ahead"].as_u64().unwrap_or(0) == 0
            && stale
        {
            let note = match self.advance(&running).await {
                Moved::Adopted(head) => {
                    if let Some(c) = checkout.as_mut() {
                        c["running"] = json!(head);
                    }
                    String::new()
                }
                Moved::Restart => {
                    self.inner.lock().unwrap().restart_due = true;
                    String::new()
                }
                Moved::Not(note) => {
                    if !note.is_empty() && note != self.inner.lock().unwrap().update_note {
                        log(&format!("Tico runner: not updating itself: {note}"));
                    }
                    note
                }
            };
            self.inner.lock().unwrap().update_note = note;
        }
        let mut s = self.inner.lock().unwrap();
        // Say why it is not updating, not only that it is behind: a dirty checkout can fall many commits behind.
        if let Some(c) = checkout
            .as_mut()
            .filter(|c| c["behind"].as_u64().unwrap_or(0) > 0 && !s.update_note.is_empty())
        {
            c["blocked"] = json!(s.update_note.chars().take(300).collect::<String>());
        }
        s.checkout = checkout;
        true
    }

    /// The Restart button on a server that names no release: take main first when that is safe (service.py maintain).
    /// False when it did not try: on a release, or while a check of main runs (that check takes main itself, and the
    /// Restart does not wait out its preparation).
    pub async fn take_main(&self) -> bool {
        if self.kind == "docker" || self.following() {
            return false;
        }
        let Some(_turn) = self.main_turn() else {
            return false;
        };
        let running = self.inner.lock().unwrap().revision.clone();
        self.advance(&running).await;
        true
    }

    /// Fast-forward to main and say what that means for this process. New runner code is only restarted onto once
    /// its binary is ready: a computer on a downloaded release binary may have no cargo, and the shim would refuse the
    /// old binary for the new checkout and never start. When it cannot be prepared the checkout goes back to `running`.
    async fn advance(&self, running: &str) -> Moved {
        if self
            .inner
            .lock()
            .unwrap()
            .prepare_after
            .is_some_and(|t| Instant::now() < t)
        {
            return Moved::Not(self.inner.lock().unwrap().update_note.clone());
        }
        let (restart, note) = self_update(&self.root, running).await;
        if note.starts_with("restored ") {
            write_status(
                &self.directory,
                json!({"state": "healthy", "target": "main", "error": "", "note": note, "at": epoch_s()}),
            );
        }
        let head = if restart {
            checkout_commit(&self.root)
        } else {
            String::new()
        };
        if !restart || head.is_empty() {
            return Moved::Not(note);
        }
        if !runner_code_changed(&self.root, running, &head).await {
            // Nothing this process runs changed: it is already running the new code.
            adopt_revision(&self.directory, &head);
            log(&format!(
                "Tico runner: {} changes nothing the runner runs; no restart",
                &head[..7]
            ));
            self.inner.lock().unwrap().revision = head.clone();
            return Moved::Adopted(head);
        }
        let mut env: crate::env::Env = std::env::vars().collect();
        env.insert("TICO_ROOT".into(), self.root.to_string_lossy().into_owned());
        let prepared =
            crate::gitrun::run(&self.prepare, &env, Some(&self.root), PREPARE_LIMIT_S).await;
        if prepared.as_ref().is_ok_and(|o| o.ok()) {
            return Moved::Restart;
        }
        let why = match prepared {
            Ok(o) => o
                .stderr
                .trim()
                .lines()
                .chain(o.stdout.trim().lines())
                .last()
                .unwrap_or("")
                .to_string(),
            Err(e) => e.to_string(),
        };
        let back = git_in(&self.root, &["reset", "--quiet", "--keep", running], 60)
            .await
            .is_some_and(|(c, _)| c == 0);
        log(&format!(
            "Tico runner: could not prepare the runner for main {} ({why}); {}",
            &head[..7],
            if back {
                "kept the checkout on what runs now"
            } else {
                "and could not move the checkout back; see scripts/tico-computer status"
            }
        ));
        self.inner.lock().unwrap().prepare_after = Some(Instant::now() + PREPARE_RETRY);
        let note: String = format!("the runner for main could not be prepared (it needs cargo to build, or a release to download): {why}").chars().take(300).collect();
        self.inner.lock().unwrap().update_note = note.clone();
        Moved::Not(note)
    }

    /// The checkout moved to newer runner code: the loop exits once no turn runs, and the supervisor starts it again.
    pub fn restart_due(&self) -> bool {
        self.inner.lock().unwrap().restart_due
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    thread_local! {
        /// Set by a test: called by the drain timeout after it wrote its deferral and before it takes the lock again.
        pub(super) static BEFORE_DEFERRAL: std::cell::RefCell<Option<Box<dyn Fn(&Follower)>>> =
            const { std::cell::RefCell::new(None) };
    }

    /// RunnerUpdateDrain's recorded runs (formal/RunnerUpdateDrain.tla).
    mod fv_trace;

    /// A check that saw the Docker updater restarting the runner still closes claims when a launch failure since then
    /// made its verdict stale: here `/update` failed while the check's `/status` (answering `restarting`) waited.
    #[tokio::test]
    async fn a_docker_restart_seen_by_a_stale_check_still_holds_claims() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let (asked, open) = (
            std::sync::Arc::new(tokio::sync::Notify::new()),
            std::sync::Arc::new(tokio::sync::Notify::new()),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        {
            let (asked, open) = (asked.clone(), open.clone());
            tokio::spawn(async move {
                while let Ok((mut stream, _)) = listener.accept().await {
                    let (asked, open) = (asked.clone(), open.clone());
                    tokio::spawn(async move {
                        let mut buf = [0u8; 4096];
                        let _ = stream.read(&mut buf).await;
                        asked.notify_one();
                        open.notified().await;
                        let text = r#"{"state": "restarting", "to": "v0.3.47"}"#;
                        let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
                        let _ = stream.write_all(reply.as_bytes()).await;
                    });
                }
            });
        }
        let f = docker_follower(&dir, &url, "0.3.46");
        f.inner.lock().unwrap().desired = Some("0.3.47".into());
        let race = async {
            asked.notified().await;
            // The launch's `/update` failed meanwhile (the updater took it, its answer was lost).
            f.launched("0.3.47", Err("the updater did not answer".into()));
            assert!(!f.inner.lock().unwrap().running);
            open.notify_one();
            std::future::pending::<()>().await;
        };
        tokio::select! {
            _ = f.decide() => {}
            _ = race => unreachable!(),
            _ = tokio::time::sleep(Duration::from_secs(20)) => panic!("the check never ended"),
        }
        assert!(
            f.inner.lock().unwrap().running,
            "claims opened while Docker restarted the runner"
        );
        assert!(f.blocks_claims(false).await && f.blocks_claims(true).await);
        let _ = std::fs::remove_dir_all(dir);
    }

    /// A tick with no update due never says that jobs are about to be cut off.
    #[tokio::test]
    async fn jobs_are_closed_only_while_an_update_is_due() {
        let (f, jobs) = (checkout_follower(), crate::jobs::Jobs::default());
        for active in [true, false] {
            assert!(!f.holds_claims(&jobs, active, false).await);
            assert_eq!((jobs.closed(), f.inner.lock().unwrap().active), (0, active));
        }
        {
            let mut s = f.inner.lock().unwrap();
            s.pending = Some("0.3.45".into());
            s.pending_since = Some(Instant::now());
            s.features = json!({"runner_drain": true});
        }
        assert!(f.holds_claims(&jobs, true, false).await);
        assert_eq!(jobs.closed(), 2, "before it is decided, and after");
        f.inner.lock().unwrap().pending = None;
        assert!(!f.holds_claims(&jobs, true, false).await && jobs.closed() == 2);
        assert!(!f.holds_claims(&jobs, true, true).await && jobs.closed() == 3);
    }

    /// A drain timeout gives claims back only for the update it deferred: a check that put a newer target in its
    /// place meanwhile keeps that one pending, and claims stay closed for it.
    #[tokio::test]
    async fn a_drain_timeout_never_clears_a_newer_pending_update() {
        let f = checkout_follower();
        {
            let mut s = f.inner.lock().unwrap();
            s.desired = Some("0.3.45".into());
            s.pending = Some("0.3.45".into());
            s.pending_since = Instant::now().checked_sub(f.drain_timeout.unwrap());
            s.features = json!({"runner_drain": true});
        }
        BEFORE_DEFERRAL.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(|f: &Follower| {
                // `decide` saw a newer release meanwhile.
                let mut s = f.inner.lock().unwrap();
                s.desired = Some("0.3.46".into());
                s.pending = Some("0.3.46".into());
            }))
        });
        let blocks = f.blocks_claims(true).await;
        BEFORE_DEFERRAL.with(|hook| hook.borrow_mut().take());
        assert!(blocks, "claims opened while 0.3.46 was pending");
        assert_eq!(f.inner.lock().unwrap().pending.as_deref(), Some("0.3.46"));
        assert!(f.draining());
        let _ = std::fs::remove_dir_all(&f.directory);
    }

    fn checkout_follower() -> Follower {
        let dir = std::env::temp_dir().join(format!(
            "tico-update-start-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let mut f = docker_follower(&dir, "", "0.3.44");
        f.kind = "linux";
        f
    }

    fn command_output(
        code: i32,
        stdout: &str,
        stderr: &str,
    ) -> std::io::Result<std::process::Output> {
        use std::os::unix::process::ExitStatusExt;
        Ok(std::process::Output {
            status: std::process::ExitStatus::from_raw(code << 8),
            stdout: stdout.as_bytes().to_vec(),
            stderr: stderr.as_bytes().to_vec(),
        })
    }

    fn systemd_env() -> crate::env::Env {
        [("TICO_SYSTEMD_UNIT".into(), "tico-bot.service".into())].into()
    }

    // The parser check the launch test runs: it reads origin/main's runner_support/release_update.py, or the checkout's own
    // copy when there is no origin/main ref, and runs the updater's parse_args on the launch arguments only.
    const UPDATER_PARSER_CHECK: &str = r#"
import argparse, ast, os, subprocess, sys
from pathlib import Path
if subprocess.run(['git', 'rev-parse', '--verify', '--quiet', 'origin/main^{commit}'], capture_output=True).returncode == 0:
    print('launch arguments checked against origin/main parser', file=sys.stderr)
    source = subprocess.check_output(['git', 'show', 'origin/main:runner_support/release_update.py'], text=True)
else:
    print('no origin/main ref here; launch arguments checked against the checkout parser', file=sys.stderr)
    source = Path(os.environ['TICO_UPDATER_CHECKOUT_PARSER']).read_text()
main = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
parse = next(n for n in ast.walk(main) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
             and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == 'parse_args')
main.body = [n for n in main.body if n.end_lineno < parse.lineno] + [parse]
scope = {'argparse': argparse, 'ROOT': Path('.')}
exec(compile(ast.Module(body=[main], type_ignores=[]), '<origin/main updater parser>', 'exec'), scope)
scope['main'](sys.argv[1:])
"#;

    fn parse_with_updater(
        cwd: &Path,
        owned: &str,
        checkout_parser: &Path,
        launch: &[String],
    ) -> std::process::Output {
        let out = Command::new("python3")
            .arg("-c")
            .arg(UPDATER_PARSER_CHECK)
            .args(launch)
            .env("TICO_GIT_OWNED_ROOTS", owned)
            .env("TICO_UPDATER_CHECKOUT_PARSER", checkout_parser)
            .current_dir(cwd)
            .output()
            .unwrap();
        // libtest captures print output of passing tests; writing to stderr directly keeps the chosen parser in the log.
        std::io::Write::write_all(&mut std::io::stderr(), &out.stderr).unwrap();
        out
    }

    #[test]
    fn updater_launch_arguments_work_with_the_origin_main_parser() {
        let f = checkout_follower();
        let projects = f.directory.join("projects with 'quotes' and : colons");
        crate::gitlocks::own(std::slice::from_ref(&projects));
        let check = |cmd: &Command, systemd: bool| {
            let args: Vec<_> = cmd
                .get_args()
                .map(|a| a.to_string_lossy().into_owned())
                .collect();
            let owned = if systemd {
                args.iter()
                    .find_map(|a| a.strip_prefix("--setenv=TICO_GIT_OWNED_ROOTS="))
                    .unwrap()
                    .to_string()
            } else {
                cmd.get_envs()
                    .find(|(k, _)| *k == "TICO_GIT_OWNED_ROOTS")
                    .unwrap()
                    .1
                    .unwrap()
                    .to_string_lossy()
                    .into_owned()
            };
            let roots: Vec<String> = serde_json::from_str(&owned).unwrap();
            assert!(roots.contains(&projects.to_string_lossy().into_owned()));
            if systemd {
                assert!(args.iter().any(|a| a == "--setenv=TICO_UPDATE_RETRY=short"));
            } else {
                assert_eq!(
                    cmd.get_envs()
                        .find(|(k, _)| *k == "TICO_UPDATE_RETRY")
                        .unwrap()
                        .1
                        .unwrap(),
                    "short"
                );
            }
            let module = args.iter().position(|a| a == "-m").unwrap();
            assert_eq!(args[module + 1], "runner_support.release_update");
            // Execute only origin/main's real parser, without starting an update or touching its status. A checkout without an
            // origin/main ref (a release candidate's clone) reads the checkout's own parser instead.
            let checkout_parser = Path::new(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .unwrap()
                .join("runner_support/release_update.py");
            let launch = &args[module + 2..];
            let out = parse_with_updater(
                Path::new(env!("CARGO_MANIFEST_DIR")),
                &owned,
                &checkout_parser,
                launch,
            );
            assert!(
                out.status.success(),
                "the updater parser refused the launch arguments"
            );
            // Without an origin/main ref the same arguments must still parse, and the checkout parser must be the one chosen.
            let bare = std::env::temp_dir().join(format!(
                "tico-updater-parser-{}",
                uuid::Uuid::new_v4().simple()
            ));
            std::fs::create_dir_all(&bare).unwrap();
            assert!(Command::new("git")
                .arg("init")
                .arg("-q")
                .arg(&bare)
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .unwrap()
                .success());
            let fallback = parse_with_updater(&bare, &owned, &checkout_parser, launch);
            std::fs::remove_dir_all(&bare).unwrap();
            assert!(
                fallback.status.success(),
                "the checkout parser refused the launch arguments without origin/main"
            );
            assert!(
                String::from_utf8_lossy(&fallback.stderr).contains("checkout parser"),
                "the fallback did not choose the checkout parser"
            );
        };
        for mode in ["systemd", "detached", "fallback"] {
            let mut launches = 0;
            let env = if mode == "detached" {
                crate::env::Env::new()
            } else {
                systemd_env()
            };
            f.spawn_with(
                "0.3.45",
                &env,
                |cmd| {
                    if cmd.get_program() == "systemctl" {
                        return command_output(0, "process", "");
                    }
                    check(cmd, true);
                    if mode == "fallback" {
                        command_output(1, "", "Failed to connect to bus: No such file or directory")
                    } else {
                        command_output(0, "", "")
                    }
                },
                |cmd| {
                    check(cmd, false);
                    launches += 1;
                    Ok(())
                },
            )
            .unwrap();
            assert_eq!(launches, usize::from(mode != "systemd"));
        }
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[test]
    fn update_attempts_from_one_pid_use_distinct_units_and_restore_missing_bus_settings() {
        let f = checkout_follower();
        let mut units = vec![];
        for _ in 0..2 {
            f.spawn_with(
                "0.3.45",
                &systemd_env(),
                |cmd| {
                    assert_eq!(cmd.get_program(), "systemd-run");
                    let args: Vec<_> = cmd
                        .get_args()
                        .map(|a| a.to_string_lossy().into_owned())
                        .collect();
                    units.push(
                        args.iter()
                            .find(|a| a.starts_with("--unit="))
                            .unwrap()
                            .clone(),
                    );
                    assert!(args.contains(&"--service-type=exec".into()));
                    assert!(args
                        .iter()
                        .any(|a| a.starts_with("--setenv=XDG_RUNTIME_DIR=/run/user/")));
                    assert!(args.iter().any(
                        |a| a.starts_with("--setenv=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/")
                    ));
                    command_output(0, "", "")
                },
                |_| panic!("systemd started the updater"),
            )
            .unwrap();
        }
        assert_ne!(units[0], units[1]);
        assert!(units
            .iter()
            .all(|u| u.starts_with(&format!("--unit=tico-update-{}-", std::process::id()))));
        let env = [
            ("XDG_RUNTIME_DIR".into(), "/custom/runtime".into()),
            (
                "DBUS_SESSION_BUS_ADDRESS".into(),
                "unix:path=/custom/bus".into(),
            ),
        ]
        .into();
        assert_eq!(user_bus_env(&env, 123), env);
        assert_eq!(
            user_bus_env(&crate::env::Env::new(), 123)["XDG_RUNTIME_DIR"],
            "/run/user/123"
        );
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[test]
    fn a_custom_session_bus_does_not_add_a_runtime_directory() {
        let f = checkout_follower();
        let mut env = systemd_env();
        let address = "unix:path=/custom/bus";
        env.insert("DBUS_SESSION_BUS_ADDRESS".into(), address.into());
        f.spawn_with(
            "0.3.45",
            &env,
            |cmd| {
                assert_eq!(cmd.get_program(), "systemd-run");
                assert!(cmd
                    .get_envs()
                    .any(|(name, value)| name == "DBUS_SESSION_BUS_ADDRESS"
                        && value == Some(std::ffi::OsStr::new(address))));
                assert!(!cmd.get_envs().any(|(name, _)| name == "XDG_RUNTIME_DIR"));
                let args: Vec<_> = cmd
                    .get_args()
                    .map(|a| a.to_string_lossy().into_owned())
                    .collect();
                assert!(args.contains(&format!("--setenv=DBUS_SESSION_BUS_ADDRESS={address}")));
                assert!(!args
                    .iter()
                    .any(|a| a.starts_with("--setenv=XDG_RUNTIME_DIR=")));
                command_output(0, "", "")
            },
            |_| panic!("systemd started the updater"),
        )
        .unwrap();
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[test]
    fn systemd_stderr_reaches_the_error_and_log_without_retrying_an_ambiguous_start() {
        let f = checkout_follower();
        let error = f.spawn_with("0.3.45", &systemd_env(), |cmd| {
            assert_eq!(cmd.get_program(), "systemd-run");
            command_output(1, "", "  Failed to start transient service unit:\n Unit tico-update-42.service already exists.  \n")
        }, |_| panic!("a unit collision must not use a second launch path")).unwrap_err();
        assert_eq!(error, "systemd-run exited 1: Failed to start transient service unit: Unit tico-update-42.service already exists.");
        assert!(std::fs::read_to_string(f.directory.join("update.log"))
            .unwrap()
            .contains(&error));
        assert_eq!(one_line(&"é".repeat(400)).chars().count(), 180);
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[test]
    fn a_bus_failure_detaches_only_when_the_runner_cgroup_will_survive_restart() {
        let f = checkout_follower();
        for stderr in [
            "Failed to connect to bus: No such file or directory",
            "Failed to set bus address: No such file or directory",
            "Failed to connect to user scope bus via local transport: No such file or directory",
        ] {
            for mode in ["control-group", "mixed", "", "process", "none"] {
                let mut detached = false;
                let mut calls = 0;
                let result = f.spawn_with(
                    "0.3.45",
                    &systemd_env(),
                    |cmd| {
                        calls += 1;
                        if cmd.get_program() == "systemd-run" {
                            return command_output(1, "", stderr);
                        }
                        assert_eq!(cmd.get_program(), "systemctl");
                        assert_eq!(
                            cmd.get_args().collect::<Vec<_>>(),
                            [
                                "--user",
                                "show",
                                "--property=KillMode",
                                "--value",
                                "tico-bot.service"
                            ]
                        );
                        command_output(if mode.is_empty() { 1 } else { 0 }, mode, "")
                    },
                    |_| {
                        detached = true;
                        Ok(())
                    },
                );
                assert_eq!(calls, 2, "{stderr}; KillMode={mode}");
                let safe = matches!(mode, "process" | "none");
                assert_eq!(detached, safe, "{stderr}; KillMode={mode}");
                assert_eq!(
                    result.is_ok(),
                    safe,
                    "{stderr}; KillMode={mode}: {result:?}"
                );
                if let Err(error) = result {
                    assert!(error.contains(stderr));
                    assert!(error.contains(&format!(
                        "KillMode={}",
                        if mode.is_empty() { "unknown" } else { mode }
                    )));
                }
            }
        }
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn a_release_update_waits_for_a_check_of_main_to_end_before_it_starts() {
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        // Nothing listens on the discard port: a launch that happens fails at once and clears `pending`.
        let f = docker_follower(&dir, "http://127.0.0.1:9", "0.3.47");
        let pending = |f: &Follower| f.inner.lock().unwrap().pending.clone();
        f.inner.lock().unwrap().pending = Some("0.3.47".into());
        let turn = f.main_turn().unwrap();
        assert!(f.blocks_claims(false).await);
        assert_eq!(
            pending(&f).as_deref(),
            Some("0.3.47"),
            "launched during a check of main"
        );
        drop(turn);
        f.blocks_claims(false).await;
        assert_eq!(pending(&f), None, "never launched once the check ended");
        let _ = std::fs::remove_dir_all(dir);
    }

    #[tokio::test]
    async fn a_check_of_main_waiting_on_its_fetch_holds_no_heartbeat_and_says_when_it_has_looked() {
        // #4704: GitHub was slow, the heartbeat awaited this check's `git fetch origin main`, and a runner's first
        // heartbeat came after the conformance test's 30 s. Here origin's upload-pack waits for a file the test writes.
        let mut f = checkout_follower();
        f.root = f.directory.join("checkout");
        f.inner.lock().unwrap().desired = Some(String::new()); // the server names no release: follow main
        let (origin, asked, release) = (
            f.directory.join("origin.git"),
            f.directory.join("asked"),
            f.directory.join("release"),
        );
        let slow = f.directory.join("slow-upload-pack.sh");
        std::fs::write(
            &slow,
            format!(
                "touch '{}'\nwhile [ ! -e '{}' ]; do sleep 0.05; done\nexec git-upload-pack \"$1\"\n",
                asked.display(),
                release.display()
            ),
        )
        .unwrap();
        std::fs::create_dir(&f.root).unwrap();
        let git = |args: &[&str]| {
            let out = Command::new("git")
                .arg("-C")
                .arg(&f.root)
                .args([
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@acme.example",
                ])
                .args(args)
                .output()
                .unwrap();
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stderr)
            );
        };
        git(&["init", "-q", "-b", "main"]);
        git(&["commit", "-q", "--allow-empty", "-m", "one"]);
        git(&["clone", "-q", "--bare", ".", &origin.to_string_lossy()]);
        git(&["remote", "add", "origin", &origin.to_string_lossy()]);
        git(&[
            "config",
            "remote.origin.uploadpack",
            &format!("sh '{}'", slow.display()),
        ]);
        let f: &'static Follower = Box::leak(Box::new(f));
        let (looked, mut told) = tokio::sync::oneshot::channel();
        f.follow_main_soon(false, move || {
            let _ = looked.send(());
        });
        // The caller (the heartbeat) is back at once while the fetch waits on origin; nothing is reported yet.
        let deadline = Instant::now() + Duration::from_secs(20);
        while !asked.exists() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(asked.exists(), "the check never fetched from origin");
        assert!(told.try_recv().is_err() && f.inner.lock().unwrap().checkout.is_none());
        // A second pass while it runs starts no second check and never says it looked, even once the check is due again
        // (a preparation can outlast CHECKOUT_EVERY); a Restart's take_main does not start an update beside it either.
        assert!(!f.follow_main(false).await);
        f.inner.lock().unwrap().checkout_at = Some(Instant::now() - CHECKOUT_EVERY);
        assert!(!f.follow_main(false).await);
        assert!(!f.take_main().await);
        assert!(f.main_busy()); // the loop does not exit for a restart meanwhile
        std::fs::write(&release, "").unwrap();
        tokio::time::timeout(Duration::from_secs(20), &mut told)
            .await
            .expect("told once the check has looked")
            .unwrap();
        let checkout = f.inner.lock().unwrap().checkout.clone().unwrap();
        assert_eq!(
            (checkout["ahead"].clone(), checkout["behind"].clone()),
            (json!(0), json!(0))
        );
        assert!(!f.main_busy(), "the check's turn ends with it");
        std::fs::remove_dir_all(&f.directory).unwrap();
    }

    #[tokio::test]
    async fn a_refused_update_is_tried_again_once_the_checkout_is_clean_and_on_every_start() {
        // #648: a new cloud machine's disk was still restoring when its first update ran, so git saw changed files for
        // a few minutes. The refusal held for six hours and a restart read the same status.
        let mut f = checkout_follower();
        f.root = f.directory.join("checkout");
        std::fs::create_dir(&f.root).unwrap();
        let sh = |args: &[&str]| {
            let out = Command::new("git")
                .arg("-C")
                .arg(&f.root)
                .args([
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@acme.example",
                ])
                .args(args)
                .output()
                .unwrap();
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stderr)
            );
        };
        sh(&["init", "-q"]);
        std::fs::write(f.root.join("a.txt"), "one").unwrap();
        sh(&["add", "a.txt"]);
        sh(&["commit", "-q", "-m", "one"]);
        std::fs::write(f.root.join("a.txt"), "restoring").unwrap();
        let refused = json!({"state": "blocked", "target": "0.3.45", "at": epoch_s() + 1.0,
            "error": "the checkout has 1 changed file; commit or stash them and the runner updates itself: a.txt"});
        write_status(&f.directory, refused.clone());
        // Still changed: the refusal holds, and the checkout is not looked at again before CLEAN_CHECK_EVERY.
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "blocked");
        std::fs::write(f.root.join("a.txt"), "one").unwrap();
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "blocked");
        // Due again and clean: the update is tried.
        f.inner.lock().unwrap().clean_checked_at = Some(Instant::now() - CLEAN_CHECK_EVERY);
        assert!(f.outcome("0.3.45").await.is_none());
        // Another refusal (a branch) holds while this runner runs, and is tried again once after it restarts.
        let other = json!({"state": "blocked", "target": "0.3.45", "at": epoch_s(), "error": "cannot inspect the checkout commit"});
        write_status(&f.directory, other);
        f.born = epoch_s() - 60.0;
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "blocked");
        f.born = epoch_s() + 1.0;
        assert!(f.outcome("0.3.45").await.is_none());
        // Any refusal is tried again every BLOCKED_RETRY_S while no work runs, never while it does.
        f.born = 0.0;
        let race = json!({"state": "blocked", "target": "0.3.45", "at": epoch_s() - BLOCKED_RETRY_S - 1.0,
            "error": "the checkout changed during the update; retry"});
        write_status(&f.directory, race);
        f.inner.lock().unwrap().active = true;
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "blocked");
        f.inner.lock().unwrap().active = false;
        assert!(f.outcome("0.3.45").await.is_none());
        // A failed or rolled-back update did restart the runner, so a start alone never retries it (no loop).
        write_status(
            &f.directory,
            json!({"state": "rolled_back", "target": "0.3.45", "at": epoch_s() - 5.0, "error": "x"}),
        );
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "rolled_back");
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn saved_branch_blocks_report_current_recovery_safety_without_moving_head() {
        let mut f = checkout_follower();
        f.root = f.directory.join("checkout");
        std::fs::create_dir(&f.root).unwrap();
        let sh = |args: &[&str]| {
            let out = Command::new("git")
                .arg("-C")
                .arg(&f.root)
                .args([
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@acme.example",
                ])
                .args(args)
                .output()
                .unwrap();
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stderr)
            );
            String::from_utf8(out.stdout).unwrap().trim().to_string()
        };
        sh(&["init", "-q", "-b", "tico/b427e9ee-fix-runner"]);
        std::fs::write(f.root.join("app.py"), "keep").unwrap();
        sh(&["add", "."]);
        sh(&["commit", "-qm", "init"]);
        let before = sh(&["rev-parse", "HEAD"]);
        let error = "the checkout is on branch tico/b427e9ee-fix-runner; switch it to main to follow releases";
        write_status(
            &f.directory,
            json!({"state": "blocked", "target": "0.3.45", "error": error, "at": epoch_s()}),
        );
        let (_, note) = f.outcome("0.3.45").await.unwrap();
        assert!(
            note.contains("tico/b427e9ee-fix-runner") && note.contains("automatically"),
            "{note}"
        );
        std::fs::write(f.root.join("app.py"), "work").unwrap();
        let (_, note) = f.outcome("0.3.45").await.unwrap();
        assert!(
            note.contains("cannot recover") && note.contains("app.py"),
            "{note}"
        );
        std::fs::write(f.root.join("app.py"), "keep").unwrap();
        std::fs::write(f.root.join(".git/MERGE_HEAD"), format!("{before}\n")).unwrap();
        assert!(f
            .outcome("0.3.45")
            .await
            .unwrap()
            .1
            .contains("merge in progress"));
        assert_eq!(sh(&["rev-parse", "HEAD"]), before);
        assert_eq!(
            sh(&["branch", "--show-current"]),
            "tico/b427e9ee-fix-runner"
        );
        assert!(sh(&["for-each-ref", "refs/tico/recovered/"]).is_empty());
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn a_live_updater_holds_even_with_stale_status_or_a_new_target_and_a_dead_one_can_retry()
    {
        let f = checkout_follower();
        write_status(
            &f.directory,
            json!({"state": "updating", "target": "0.3.45", "at": 1}),
        );
        let lock = crate::lock::acquire(&f.directory.join(PROCESS_LOCK)).unwrap();
        assert_eq!(
            f.outcome("0.3.46").await,
            Some(("updating".into(), String::new()))
        );
        f.spawn_with(
            "0.3.46",
            &systemd_env(),
            |_| panic!("an updater holds the lock"),
            |_| panic!("an updater holds the lock"),
        )
        .unwrap();
        drop(lock);
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "failed");
        assert_eq!(read_status(&f.directory)["state"], "failed");
        let mut status = read_status(&f.directory);
        status["at"] = json!(epoch_s() - RETRY_AFTER_S - 1.0);
        write_status(&f.directory, status);
        assert!(f.outcome("0.3.45").await.is_none());
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn a_repaired_launcher_retries_a_start_failure_once_then_obeys_the_retry_delay() {
        let f = checkout_follower();
        let mut status = json!({"state": "failed", "target": "0.3.45", "error": "could not start the update: systemd-run exited 1", "at": epoch_s()});
        write_status(&f.directory, status.clone());
        assert!(f.outcome("0.3.45").await.is_none());
        status["launcher"] = json!(crate::BUILD_ID);
        write_status(&f.directory, status.clone());
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "failed");
        assert!(f.outcome("0.3.46").await.is_none());
        status["at"] = json!(epoch_s() - RETRY_AFTER_S - 1.0);
        write_status(&f.directory, status);
        assert!(f.outcome("0.3.45").await.is_none());
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn every_native_prelaunch_failure_defers_and_releases_claims() {
        if !crate::regular_file::in_child(
            "follow::tests::every_native_prelaunch_failure_defers_and_releases_claims",
        )
        .await
        {
            return;
        }
        std::env::set_var("TICO_SUPERVISED", "1");
        for step in [
            "process_open",
            "process_race",
            "process_size",
            "process_symlink",
            "process_fifo",
            "status_read",
            "status_shape",
            "status_symlink",
            "status_fifo",
            "log_open",
            "log_symlink",
            "log_fifo",
            "systemd_start",
            "systemd_missing",
            "systemd_bus",
            "detach",
        ] {
            let f = checkout_follower();
            let target = f.directory.join("keep");
            std::fs::write(&target, "keep this inode and content").unwrap();
            let path = f.directory.join(if step.starts_with("process_") {
                PROCESS_LOCK
            } else if step.starts_with("status_") {
                STATUS_FILE
            } else {
                "update.log"
            });
            match step {
                "process_open" | "process_race" | "log_open" => std::fs::create_dir(&path).unwrap(),
                "process_size" => std::fs::File::create(&path)
                    .unwrap()
                    .set_len(crate::regular_file::SMALL + 1)
                    .unwrap(),
                "process_symlink" | "status_symlink" | "log_symlink" => {
                    std::os::unix::fs::symlink(&target, &path).unwrap()
                }
                "process_fifo" | "status_fifo" | "log_fifo" => crate::regular_file::fifo(&path),
                "status_read" => std::fs::write(&path, "{").unwrap(),
                "status_shape" => std::fs::write(&path, "[]").unwrap(),
                _ => {}
            }
            for attempt in 1..=MAX_DEFERRALS {
                {
                    let mut s = f.inner.lock().unwrap();
                    s.desired = Some("0.3.45".into());
                    s.pending = Some("0.3.45".into());
                    s.pending_since = Some(Instant::now());
                    s.features = json!({"runner_drain": true});
                }
                if step.starts_with("status_")
                    || (step.starts_with("process_") && step != "process_race")
                {
                    f.decide().await;
                } else {
                    let env = if step.starts_with("systemd_") {
                        systemd_env()
                    } else {
                        crate::env::Env::new()
                    };
                    let mut detached = false;
                    let result = f.spawn_with(
                        "0.3.45",
                        &env,
                        |cmd| {
                            if cmd.get_program() == "systemctl" {
                                return command_output(0, "control-group", "");
                            }
                            match step {
                                "systemd_start" => command_output(
                                    1,
                                    "",
                                    "Failed to start transient service unit: denied",
                                ),
                                "systemd_missing" => Err(std::io::Error::new(
                                    std::io::ErrorKind::NotFound,
                                    "systemd-run missing",
                                )),
                                "systemd_bus" => {
                                    command_output(1, "", "Failed to connect to bus: denied")
                                }
                                _ => panic!("unexpected systemd launch at {step}"),
                            }
                        },
                        |_| {
                            detached = true;
                            assert_eq!(step, "detach");
                            Err(std::io::Error::new(
                                std::io::ErrorKind::PermissionDenied,
                                "detached launch denied",
                            ))
                        },
                    );
                    let cause = result.as_ref().unwrap_err().clone();
                    assert_eq!(detached, step == "detach");
                    f.launched("0.3.45", result);
                    assert!(read_status(&f.directory)["deferral_cause"] == cause);
                }
                let status = read_status(&f.directory);
                assert_eq!(
                    status["state"],
                    if attempt == MAX_DEFERRALS {
                        "blocked"
                    } else {
                        "idle"
                    },
                    "{step}"
                );
                assert_eq!(status["deferrals"], attempt, "{step}");
                assert_eq!(status["cause_count"], attempt, "{step}");
                assert!(status["not_before"].as_f64().unwrap() > epoch_s(), "{step}");
                assert!(
                    text_of(&status["error"]).contains(&text_of(&status["deferral_cause"])),
                    "{step}"
                );
                assert!(
                    !f.draining() && !f.blocks_claims(true).await && !f.blocks_claims(false).await,
                    "{step}"
                );
                for _ in 0..2 {
                    f.decide().await;
                    assert!(!f.draining() && !f.blocks_claims(false).await, "{step}");
                    assert_eq!(
                        read_status(&f.directory),
                        status,
                        "a poll must keep the retry time at {step}"
                    );
                }
                assert_eq!(
                    std::fs::read_to_string(&target).unwrap(),
                    "keep this inode and content"
                );
                if !step.starts_with("process_") {
                    assert_eq!(updater_running(&f.directory), Ok(false));
                }
                if step.starts_with("status_") {
                    break;
                } // The deferral replaces the unreadable status.
                let mut due = status;
                due["not_before"] = json!(epoch_s() - 1.0);
                write_status(&f.directory, due);
            }
            std::fs::remove_dir_all(f.directory).unwrap();
        }
    }

    #[tokio::test]
    async fn deferral_statuses_obey_the_due_and_claim_rules() {
        let cases: Vec<Value> = serde_json::from_str(include_str!(
            "../../runner_support/tests/fixtures/update-status-cases.json"
        ))
        .unwrap();
        let f = checkout_follower();
        std::env::set_var("TICO_SUPERVISED", "1");
        for case in cases {
            let state = case["state"].as_str().unwrap();
            let due = case["rust_due"].as_bool().unwrap();
            let mut status = json!({"state": state, "target": "0.3.45", "error": "test cause", "at": epoch_s() - case["age"].as_f64().unwrap()});
            if let Some(wait) = case["retry_in"].as_f64() {
                status["not_before"] = json!(epoch_s() + wait);
            }
            write_status(&f.directory, status);
            {
                let mut s = f.inner.lock().unwrap();
                s.desired = Some("0.3.45".into());
                s.pending_since = Some(Instant::now());
                s.features = json!({"runner_drain": true});
                s.active = false; // a refusal is retried only on a quiet computer (BLOCKED_RETRY_S)
            }
            f.decide().await;
            assert_eq!(f.inner.lock().unwrap().pending.is_some(), due, "{case}");
            assert_eq!(f.draining(), due || state == "updating", "{case}");
            assert_eq!(
                f.blocks_claims(true).await,
                due || state == "updating",
                "{case}"
            );
            if !due && state != "updating" {
                assert!(!f.blocks_claims(false).await, "{case}");
                assert!(f.inner.lock().unwrap().pending_since.is_none(), "{case}");
                let mut body = json!({});
                f.fields(&mut body);
                assert_eq!(body["update"]["state"], state);
                assert_eq!(body["update"]["error"], "test cause");
            }
        }
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn unfinished_drains_release_claims_on_the_short_schedule_and_reset_after_a_new_release()
    {
        let f = checkout_follower();
        std::env::set_var("TICO_SUPERVISED", "1");
        for delay in [120, 300, 900, 1800, 3600, 3600] {
            {
                let mut s = f.inner.lock().unwrap();
                s.desired = Some("0.3.45".into());
                s.pending = Some("0.3.45".into());
                s.pending_since = Some(Instant::now());
                s.features = json!({"runner_drain": true});
            }
            assert!(f.blocks_claims(true).await); // quiet work still gets its normal drain time
            f.inner.lock().unwrap().pending_since =
                Instant::now().checked_sub(f.drain_timeout.unwrap());
            assert!(!f.blocks_claims(true).await);
            assert!(!f.draining());
            let status = read_status(&f.directory);
            assert_eq!(status["state"], "idle");
            assert_eq!(
                status["not_before"].as_f64().unwrap() - status["at"].as_f64().unwrap(),
                delay as f64
            );
            f.decide().await;
            assert!(!f.blocks_claims(false).await && !f.blocks_claims(true).await);
            let restarted = checkout_follower();
            write_status(&restarted.directory, status.clone());
            assert_eq!(restarted.outcome("0.3.45").await.unwrap().0, "idle");
            assert!(restarted.outcome("0.3.46").await.is_none());
            std::fs::remove_dir_all(restarted.directory).unwrap();
        }
        f.inner.lock().unwrap().desired = Some("0.3.46".into());
        f.decide().await;
        assert!(f.draining());
        f.inner.lock().unwrap().pending_since =
            Instant::now().checked_sub(f.drain_timeout.unwrap());
        f.inner.lock().unwrap().features["planned_drain"] = json!(true);
        assert!(f.blocks_claims(true).await);
        f.inner.lock().unwrap().features["planned_drain"] = json!(false);
        assert!(!f.blocks_claims(true).await);
        assert_eq!(read_status(&f.directory)["deferrals"], 1);
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[tokio::test]
    async fn a_checkout_without_a_drain_timeout_keeps_claims_closed_until_its_turns_finish() {
        let mut f = checkout_follower();
        f.drain_timeout = None;
        std::env::set_var("TICO_SUPERVISED", "1");
        {
            let mut s = f.inner.lock().unwrap();
            s.desired = Some("0.3.45".into());
            s.pending = Some("0.3.45".into());
            s.pending_since = Instant::now().checked_sub(Duration::from_secs(6 * 3600));
            s.features = json!({"runner_drain": true});
        }
        assert!(f.blocks_claims(true).await); // six hours on, a running turn still holds the update's drain
        assert!(f.draining());
        assert!(read_status(&f.directory).get("not_before").is_none()); // nothing was deferred
                                                                        // An old server's runner keeps claiming through its claim window, then holds the same way.
        f.inner.lock().unwrap().features = json!({});
        f.inner.lock().unwrap().pending_since = Some(Instant::now());
        assert!(!f.blocks_claims(true).await);
        f.inner.lock().unwrap().pending_since =
            Instant::now().checked_sub(Duration::from_secs(6 * 3600));
        assert!(f.blocks_claims(true).await);
        assert!(read_status(&f.directory).get("not_before").is_none());
        std::fs::remove_dir_all(f.directory).unwrap();
    }

    #[test]
    fn versions_sort_as_release_update_does() {
        assert!(behind("0.3.44", "0.3.45"));
        assert!(behind("", "0.3.45")); // a checkout on main moves to the server's release
        assert!(behind("0.3.45-rc.1", "0.3.45"));
        assert!(!behind("0.3.45", "v0.3.45"));
        assert!(!behind("0.3.46", "0.3.45"));
        assert!(!behind("0.3.45", "")); // a server with no release asks nothing
    }

    #[tokio::test]
    async fn old_servers_keep_the_update_claim_window() {
        let dir = std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4()));
        let f = docker_follower(&dir, "http://127.0.0.1:9", "0.3.47");
        {
            let mut s = f.inner.lock().unwrap();
            s.pending = Some("0.3.48".into());
            s.pending_since = Some(Instant::now());
        }
        assert!(!f.blocks_claims(true).await);
        f.inner.lock().unwrap().pending_since =
            Instant::now().checked_sub(Duration::from_secs(DRAIN_S));
        assert!(f.blocks_claims(true).await);
        {
            let mut s = f.inner.lock().unwrap();
            s.pending_since = Some(Instant::now());
            s.features = json!({"runner_drain": true});
        }
        assert!(f.blocks_claims(true).await);
    }

    #[test]
    fn the_release_report_says_whether_this_runner_started_through_the_old_runner_package() {
        let etc =
            std::env::temp_dir().join(format!("tico-entry-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(etc.join("tico")).unwrap();
        std::fs::create_dir_all(etc.join("systemd/system")).unwrap();
        let f = checkout_follower();
        f.inner.lock().unwrap().desired = Some("0.6.341".into());
        f.inner.lock().unwrap().features = json!({"runner_entry": true});
        ETC_AT.with(|p| *p.borrow_mut() = etc.clone());
        let said = |f: &Follower| {
            let mut body = json!({});
            f.fields(&mut body);
            body.get("entry").cloned()
        };
        let (marker, boot, unit) = (
            etc.join("tico/cloud-machine.json"),
            etc.join("tico/boot-entry"),
            etc.join("systemd/system/tico-cloud-machine.service"),
        );
        // Not a cloud machine: `python -m runner_support run`, or the Docker image running the binary itself.
        std::env::set_var("TICO_RUNNER_ENTRY", "runner_support");
        assert_eq!(said(&f), Some(json!("runner_support")));
        std::env::remove_var("TICO_RUNNER_ENTRY");
        assert_eq!(said(&f), Some(json!("runner_support")));
        // `python -m runner run` (runner/__main__.py): the old package.
        std::env::set_var("TICO_RUNNER_ENTRY", "runner");
        assert_eq!(said(&f), Some(json!("runner")));
        std::env::set_var("TICO_RUNNER_ENTRY", "runner_support");
        // A cloud machine updated and restarted but not booted since this release: no boot record, so not clear.
        std::fs::write(&marker, "{}").unwrap();
        assert_eq!(said(&f), None);
        // Its boot came through `python -m runner.cloud_machine boot`: the old package, read again at each report.
        std::fs::write(&boot, "runner\n").unwrap();
        assert_eq!(said(&f), Some(json!("runner")));
        // A clear record with no boot unit to back it (gone or unreadable): not clear.
        std::fs::write(&boot, "runner_support\n").unwrap();
        assert_eq!(said(&f), None);
        // ... nor with a unit that names neither module.
        std::fs::write(&unit, "[Service]\nExecStart=/bin/true\n").unwrap();
        assert_eq!(said(&f), None);
        std::fs::write(
            &unit,
            "[Service]\n# was: /py -m runner_support.cloud_machine boot\nExecStart=/bin/true\n",
        )
        .unwrap();
        assert_eq!(said(&f), None);
        std::fs::write(
            &unit,
            "[Service]\nExecStart=/home/user/tico/runtime/runner-venv/bin/python -m runner_support.cloud_machine boot\n",
        )
        .unwrap();
        assert_eq!(said(&f), Some(json!("runner_support")));
        std::fs::remove_file(&unit).unwrap();
        // A boot record it cannot trust (a half-written file): not clear.
        std::fs::write(&boot, "").unwrap();
        assert_eq!(said(&f), None);
        // Its boot unit still names the old module, whatever the last boot said: its next boot needs the old package.
        std::fs::write(&boot, "runner_support\n").unwrap();
        std::fs::write(
            &unit,
            "[Service]\nExecStart=/home/user/tico/runtime/runner-venv/bin/python -m runner.cloud_machine boot\n",
        )
        .unwrap();
        assert_eq!(said(&f), Some(json!("runner")));
        std::fs::write(
            &unit,
            "[Service]\nExecStart=/home/user/tico/runtime/runner-venv/bin/python -m runner_support.cloud_machine boot\n",
        )
        .unwrap();
        assert_eq!(said(&f), Some(json!("runner_support")));
        // A server that does not take the field gets none (its heartbeat model refuses unknown fields).
        f.inner.lock().unwrap().features = json!({});
        assert_eq!(said(&f), None);
        std::env::remove_var("TICO_RUNNER_ENTRY");
        std::fs::remove_dir_all(&etc).ok();
    }

    #[tokio::test]
    async fn a_failed_update_waits_and_a_due_one_starts_once_idle() {
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let f = Follower {
            directory: dir.clone(),
            root: dir.clone(),
            kind: "linux",
            release: "0.3.44".into(),
            started: String::new(),
            commit: String::new(),
            pinned: false,
            drain_timeout: Some(Duration::from_secs(DRAIN_WAIT_S)),
            self_update: true,
            prepare: vec!["true".into()],
            sidecar: Sidecar {
                url: String::new(),
                token_file: dir.join("t"),
            },
            born: 0.0, // up since before any status a test writes
            inner: Mutex::new(Inner {
                state: "idle".into(),
                desired: Some("0.3.45".into()),
                features: json!({"runner_drain": true}),
                ..Default::default()
            }),
        };
        std::env::set_var("TICO_SUPERVISED", "1");
        write_status(
            &dir,
            json!({"state": "rolled_back", "target": "0.3.45", "error": "did not report in", "at": epoch_s()}),
        );
        f.decide().await;
        let mut body = json!({});
        f.fields(&mut body);
        assert_eq!(
            body["update"],
            json!({"state": "rolled_back", "target": "0.3.45", "error": "did not report in"})
        );
        assert_eq!(body["release"], "0.3.44");
        assert!(!f.blocks_claims(false).await);

        write_status(
            &dir,
            json!({"state": "rolled_back", "target": "0.3.45", "at": epoch_s() - RETRY_AFTER_S - 1.0}),
        );
        f.decide().await;
        assert_eq!(f.inner.lock().unwrap().state, "waiting");
        assert!(f.blocks_claims(true).await); // drain begins immediately while a turn is running

        // Out of disk: it waits until space frees past what was free when it failed, then tries at once.
        write_status(
            &dir,
            json!({"state": "failed", "target": "0.3.45", "error": "write: No space left on device", "at": epoch_s(), "disk_free": u64::MAX}),
        );
        f.decide().await;
        assert_eq!(f.inner.lock().unwrap().state, "failed");
        assert!(f
            .inner
            .lock()
            .unwrap()
            .error
            .starts_with("Not enough disk space to update."));
        write_status(
            &dir,
            json!({"state": "failed", "target": "0.3.45", "error": "write: No space left on device", "at": epoch_s(), "disk_free": 0}),
        );
        f.decide().await;
        assert_eq!(f.inner.lock().unwrap().state, "waiting");
        let _ = std::fs::remove_dir_all(dir);
    }

    #[tokio::test]
    async fn a_docker_runner_whose_updater_does_not_answer_keeps_claiming() {
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let drained = Instant::now().checked_sub(Duration::from_secs(21 * 60));
        let f = Follower {
            directory: dir.clone(),
            root: dir.clone(),
            kind: "docker",
            release: "0.3.46".into(),
            started: String::new(),
            commit: String::new(),
            pinned: false,
            drain_timeout: Some(Duration::from_secs(DRAIN_WAIT_S)),
            self_update: true,
            prepare: vec!["true".into()],
            // Nothing listens on the discard port: the sidecar is stopped.
            sidecar: Sidecar {
                url: "http://127.0.0.1:9".into(),
                token_file: dir.join("t"),
            },
            born: 0.0, // up since before any status a test writes
            inner: Mutex::new(Inner {
                state: "waiting".into(),
                desired: Some("0.3.47".into()),
                pending_since: drained,
                ..Default::default()
            }),
        };
        f.decide().await;
        let mut body = json!({});
        f.fields(&mut body);
        assert_eq!(
            body["update"],
            json!({"state": "failed", "target": "0.3.47", "error": "the updater did not answer"})
        );
        assert!(!f.blocks_claims(true).await); // past the drain time, a turn running: still claims
        assert!(!f.blocks_claims(false).await); // idle: claims rather than launching an update nobody can run
        let _ = std::fs::remove_dir_all(dir);
    }

    /// A Docker updater on a local port that answers `/status` with whatever `body` holds at the time.
    async fn fake_updater(body: std::sync::Arc<Mutex<String>>) -> String {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    return;
                };
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf).await;
                let text = body.lock().unwrap().clone();
                let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
                let _ = stream.write_all(reply.as_bytes()).await;
            }
        });
        format!("http://127.0.0.1:{port}")
    }

    /// The loops on this thread follow a Docker runner at `release`, whose updater is at `url` and whose computer sets
    /// no `drain_timeout_seconds` (OWN; the test clears it).
    pub(crate) fn follow_here(dir: &Path, url: &str, release: &str) -> &'static Follower {
        let mut follower = docker_follower(dir, url, release);
        follower.drain_timeout = None;
        let follower: &'static Follower = Box::leak(Box::new(follower));
        OWN.with(|own| own.set(Some(follower)));
        follower
    }

    fn docker_follower(dir: &Path, url: &str, release: &str) -> Follower {
        Follower {
            directory: dir.to_path_buf(),
            root: dir.to_path_buf(),
            kind: "docker",
            release: release.into(),
            started: String::new(),
            commit: String::new(),
            pinned: false,
            drain_timeout: Some(Duration::from_secs(DRAIN_WAIT_S)),
            self_update: true,
            prepare: vec!["true".into()],
            sidecar: Sidecar {
                url: url.into(),
                token_file: dir.join("t"),
            },
            born: 0.0, // up since before any status a test writes
            inner: Mutex::new(Inner {
                state: "idle".into(),
                desired: Some(release.into()),
                ..Default::default()
            }),
        }
    }

    #[tokio::test]
    async fn a_docker_runner_holds_work_until_the_updater_reports_how_an_unsettled_update_ended() {
        // Docker accepted a stop of this runner that has not landed yet. The container still up is the new release,
        // so nothing is behind; the hold must outlast the updater going quiet and this runner restarting.
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let body = std::sync::Arc::new(Mutex::new(
            r#"{"state": "uncertain", "from": "v0.3.46", "to": "v0.3.47", "message": "Not settled: docker compose up did not finish"}"#.to_string()));
        let url = fake_updater(body.clone()).await;
        let holds = |f: &Follower| f.inner.lock().unwrap().running;
        let f = docker_follower(&dir, &url, "0.3.47");
        f.decide().await;
        let mut fields = json!({});
        f.fields(&mut fields);
        assert_eq!(fields["update"]["state"], "updating");
        assert_eq!(
            fields["update"]["error"],
            "Not settled: docker compose up did not finish"
        );
        assert!(f.blocks_claims(true).await && f.blocks_claims(false).await);

        // The updater stops answering (nothing listens on the discard port), and this runner restarts.
        let f = docker_follower(&dir, "http://127.0.0.1:9", "0.3.47");
        f.decide().await;
        assert!(holds(&f) && f.blocks_claims(false).await);
        assert!(f.inner.lock().unwrap().error.contains("does not answer"));

        // Back, but with no outcome for that update: a lost status, or an older update's outcome.
        let f = docker_follower(&dir, &url, "0.3.47");
        for answer in [
            r#"{"state": "idle", "to": ""}"#,
            r#"{"state": "healthy", "to": "v0.3.46"}"#,
        ] {
            *body.lock().unwrap() = answer.into();
            f.decide().await;
            assert!(holds(&f) && f.blocks_claims(false).await, "{answer}");
        }

        // Settled: Docker confirmed the old version, and the updater says so for that update. Claims resume.
        *body.lock().unwrap() = r#"{"state": "rolled_back", "to": "v0.3.47", "message": "Docker then confirmed the runner on v0.3.46."}"#.into();
        let f = docker_follower(&dir, &url, "0.3.46");
        *f.inner.lock().unwrap() = Inner {
            state: "idle".into(),
            desired: Some("0.3.46".into()),
            ..Default::default()
        };
        f.decide().await;
        assert!(!holds(&f) && !f.blocks_claims(false).await);
        assert!(!dir.join(HOLD_FILE).exists());
        // With no unsettled update, an updater that does not answer still leaves the runner claiming.
        let f = docker_follower(&dir, "http://127.0.0.1:9", "0.3.46");
        f.decide().await;
        assert!(!f.blocks_claims(false).await);
        let _ = std::fs::remove_dir_all(dir);
    }

    /// A check that started before an update launched never writes its older verdict over it: here the updater's
    /// `/status` is slow, the runner goes idle meanwhile and starts the pending update, and the check then ends.
    #[tokio::test]
    async fn a_check_that_ends_after_the_update_started_leaves_it_running() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        // The check's first `/status` says it came (`asked`) and waits for `open`; every other request answers at once.
        let (asked, open) = (
            std::sync::Arc::new(tokio::sync::Notify::new()),
            std::sync::Arc::new(tokio::sync::Notify::new()),
        );
        let (statuses, posted) = (
            std::sync::Arc::new(AtomicUsize::new(0)),
            std::sync::Arc::new(AtomicUsize::new(0)),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        {
            let (asked, open, statuses, posted) = (
                asked.clone(),
                open.clone(),
                statuses.clone(),
                posted.clone(),
            );
            tokio::spawn(async move {
                while let Ok((mut stream, _)) = listener.accept().await {
                    let (asked, open, statuses, posted) = (
                        asked.clone(),
                        open.clone(),
                        statuses.clone(),
                        posted.clone(),
                    );
                    tokio::spawn(async move {
                        let mut buf = [0u8; 4096];
                        let n = stream.read(&mut buf).await.unwrap_or(0);
                        if buf[..n].starts_with(b"GET") {
                            if statuses.fetch_add(1, Ordering::SeqCst) == 0 {
                                asked.notify_one();
                                open.notified().await;
                            }
                        } else {
                            posted.fetch_add(1, Ordering::SeqCst);
                        }
                        let text = r#"{"state": "idle", "to": ""}"#;
                        let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
                        let _ = stream.write_all(reply.as_bytes()).await;
                    });
                }
            });
        }
        let f = docker_follower(&dir, &url, "0.3.46");
        {
            let mut s = f.inner.lock().unwrap();
            s.desired = Some("0.3.47".into());
            s.state = "waiting".into();
            s.pending = Some("0.3.47".into());
            s.pending_since = Some(Instant::now());
        }
        let race = async {
            asked.notified().await;
            // Idle while the check waits: the pending update starts.
            assert!(f.blocks_claims(false).await);
            assert_eq!(posted.load(Ordering::SeqCst), 1, "the update was launched");
            open.notify_one();
            std::future::pending::<()>().await;
        };
        tokio::select! {
            _ = f.decide() => {}
            _ = race => unreachable!(),
            _ = tokio::time::sleep(Duration::from_secs(20)) => panic!("the check never ended"),
        }
        let s = f.inner.lock().unwrap();
        assert!(
            s.running && s.pending.is_none() && s.state == "updating",
            "the check overwrote the launched update: running {} pending {:?} state {}",
            s.running,
            s.pending,
            s.state
        );
        drop(s);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[tokio::test]
    async fn a_docker_hold_that_cannot_be_saved_or_read_still_holds() {
        let dir =
            std::env::temp_dir().join(format!("tico-follow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let body = std::sync::Arc::new(Mutex::new(
            r#"{"state": "uncertain", "to": "v0.3.47", "message": "Not settled"}"#.to_string(),
        ));
        let url = fake_updater(body.clone()).await;
        let holds = |f: &Follower| f.inner.lock().unwrap().running;
        let behind = |f: &Follower| {
            *f.inner.lock().unwrap() = Inner {
                state: "idle".into(),
                desired: Some("0.3.47".into()),
                ..Default::default()
            }
        };

        // Seen but not saved, with nothing on disk (the save's temporary file is blocked): only memory holds it.
        std::fs::create_dir_all(dir.join("docker-update-hold.tmp")).unwrap();
        let f = docker_follower(&dir, &url, "0.3.47");
        f.decide().await;
        assert!(
            holds(&f)
                && f.inner
                    .lock()
                    .unwrap()
                    .error
                    .contains("could not save this hold")
        );
        assert!(!dir.join(HOLD_FILE).exists());
        let quiet = Follower {
            sidecar: Sidecar {
                url: "http://127.0.0.1:9".into(),
                token_file: dir.join("t"),
            },
            ..f
        };
        quiet.decide().await;
        assert!(holds(&quiet) && quiet.blocks_claims(false).await);
        assert!(quiet
            .inner
            .lock()
            .unwrap()
            .error
            .contains("could not save this hold"));

        // Storage recovers while the updater is still away: the next check saves it, and a restart still holds.
        std::fs::remove_dir(dir.join("docker-update-hold.tmp")).unwrap();
        quiet.decide().await;
        assert!(holds(&quiet) && !quiet.inner.lock().unwrap().error.contains("could not save"));
        assert_eq!(
            read_hold(&dir.join(HOLD_FILE)),
            Ok(Some("v0.3.47".to_string()))
        );
        let restarted = docker_follower(&dir, "http://127.0.0.1:9", "0.3.47");
        restarted.decide().await;
        assert!(holds(&restarted) && restarted.blocks_claims(false).await);
        // The same with no updater set up: a hold only memory has is saved on that check too.
        std::fs::remove_file(dir.join(HOLD_FILE)).unwrap();
        let unset = Follower {
            sidecar: Sidecar {
                url: String::new(),
                token_file: dir.join("t"),
            },
            ..quiet
        };
        unset.decide().await;
        assert!(
            holds(&unset) && read_hold(&dir.join(HOLD_FILE)) == Ok(Some("v0.3.47".to_string()))
        );
        std::fs::remove_file(dir.join(HOLD_FILE)).unwrap();

        // The same with the hold's own place blocked, so it can be neither saved nor read.
        std::fs::create_dir_all(dir.join(HOLD_FILE)).unwrap(); // a directory where the hold goes
        let f = docker_follower(&dir, &url, "0.3.47");
        f.decide().await;
        assert!(
            holds(&f)
                && f.inner
                    .lock()
                    .unwrap()
                    .error
                    .contains("could not save this hold")
        );
        let quiet = Follower {
            sidecar: Sidecar {
                url: "http://127.0.0.1:9".into(),
                token_file: dir.join("t"),
            },
            ..f
        };
        quiet.decide().await;
        assert!(holds(&quiet) && quiet.blocks_claims(false).await);

        // A fresh runner, on the new release or still behind it: the unreadable hold holds, even past an outcome.
        *body.lock().unwrap() = r#"{"state": "rolled_back", "to": "v0.3.47"}"#.into();
        for (url, release) in [
            ("http://127.0.0.1:9", "0.3.47"),
            ("", "0.3.47"),
            (url.as_str(), "0.3.46"),
            ("http://127.0.0.1:9", "0.3.46"),
        ] {
            let f = docker_follower(&dir, url, release);
            behind(&f);
            f.decide().await;
            assert!(holds(&f) && f.blocks_claims(false).await, "{url} {release}");
            assert!(
                f.inner.lock().unwrap().error.contains("cannot be read"),
                "{url} {release}"
            );
        }

        // A saved hold that does not name an update holds the same way, until it is removed.
        std::fs::remove_dir(dir.join(HOLD_FILE)).unwrap();
        for bad in ["{", r#"{"to": ""}"#] {
            std::fs::write(dir.join(HOLD_FILE), bad).unwrap();
            for release in ["0.3.47", "0.3.46"] {
                let f = docker_follower(&dir, "http://127.0.0.1:9", release);
                behind(&f);
                f.decide().await;
                assert!(holds(&f) && f.blocks_claims(false).await, "{bad} {release}");
            }
        }
        std::fs::remove_file(dir.join(HOLD_FILE)).unwrap();
        let f = docker_follower(&dir, "http://127.0.0.1:9", "0.3.46");
        behind(&f);
        f.decide().await;
        assert!(!holds(&f) && !f.blocks_claims(false).await); // no hold at all: a missing updater still claims
        let _ = std::fs::remove_dir_all(dir);
    }

    #[tokio::test]
    async fn a_cleared_git_lock_retries_immediately_without_waiting_six_hours() {
        let base =
            std::env::temp_dir().join(format!("tico-lock-clear-{}", uuid::Uuid::new_v4().simple()));
        let root = base.join("repo with 'quotes' and spaces");
        let git_dir = root.join(".git");
        let state = base.join("state");
        std::fs::create_dir_all(&git_dir).unwrap();
        std::fs::create_dir_all(&state).unwrap();
        let lock = git_dir.join("index.lock");
        std::fs::write(&lock, "stale").unwrap();
        let mut f = checkout_follower();
        std::fs::remove_dir_all(&f.directory).unwrap();
        f.directory = state.clone();
        f.root = root.clone();

        // 1. Legacy error-only status (no lock_path field), with shell-quoted spaces and apostrophes.
        let quoted = format!("'{}'", lock.to_string_lossy().replace('\'', "'\"'\"'"));
        let error = format!(
            "repository copy needs attention: Git lock is 60 minutes old. Check no Git is running, then run: rm -- {quoted}"
        );
        write_status(
            &state,
            json!({"state": "failed", "target": "0.3.45", "error": error, "at": epoch_s()}),
        );
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "failed");
        std::fs::remove_file(&lock).unwrap();
        assert!(f.outcome("0.3.45").await.is_none());

        // 2. Structured lock_path field (works even if the error message was truncated at 300 chars).
        std::fs::write(&lock, "stale").unwrap();
        write_status(
            &state,
            json!({
                "state": "failed",
                "target": "0.3.45",
                "error": "repository copy needs attention: Git lock is 60 minutes old...",
                "lock_path": lock.to_string_lossy(),
                "at": epoch_s(),
            }),
        );
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "failed");
        std::fs::remove_file(&lock).unwrap();
        assert!(f.outcome("0.3.45").await.is_none());

        // 3. A missing lock path outside this checkout's Git metadata never triggers an early retry.
        let outside = base.join("outside.lock");
        write_status(
            &state,
            json!({
                "state": "failed",
                "target": "0.3.45",
                "error": "repository copy needs attention: Git lock is 60 minutes old.",
                "lock_path": outside.to_string_lossy(),
                "at": epoch_s(),
            }),
        );
        assert_eq!(f.outcome("0.3.45").await.unwrap().0, "failed");

        std::fs::remove_dir_all(&base).unwrap();
    }
}
