//! The Muse Code host: one `muse exec --json` process per turn (Meta's coding CLI).
//!
//! A thread is a Muse session whose id Tico makes (a UUID): every turn runs with `--session-id <id>`, and an id
//! the CLI already has continues that session, so a restart resumes it. The prompt goes in a file the turn can
//! read (the CLI takes no prompt on stdin). Events are one JSON object per line: `run.output.delta` streams text,
//! `run.terminal.completed|failed|cancelled` ends the run with the final `text` or a `reason`. Token counts are not
//! in that stream (Muse Code 1.4.8): they are `model_completed` records in the session's durable log, read after
//! each turn (`session_usage`), with the model `run.model.configured` named. The hub and the bot's remote MCP servers are per-run
//! `-c mcp_servers.<name>=...` settings whose secrets stay `${VAR}` in the environment; on a Muse that takes it the hub
//! is `"mode": "optional"`, so a hub server that cannot start does not fail the run. MUSE_NO_AUTO_UPDATE=1
//! stops the launcher updating itself; the runner updates harnesses.

use std::collections::{HashMap, HashSet};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use regex::Regex;
use serde_json::{json, Map, Value};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::{ChildStdout, Command};

use super::{event, failed, hub_mcp_server_by_name, is_limit, Events, HostError, Settings};
use crate::env::Env;
use crate::util::{log, text_of, truthy};

pub const MODELS: &[&str] = &["muse-spark-1.3", "muse-wonder-1.0", "muse-wonder-full-1.0"];
pub const DEFAULT_MODEL: &str = "muse-spark-1.3";
const EFFORTS: &[&str] = &[
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
];
const DEFAULT_EFFORT: &str = "medium";
const STOP_TIMEOUT: Duration = Duration::from_secs(10);
/// How long a process may stay up after its run's terminal record before it is stopped.
const AFTER_TERMINAL: Duration = Duration::from_secs(5);
/// Set on every Muse process, the sign-in check's and `--version`'s too, so the launcher never updates itself. The
/// file credential backend keeps a login whole in its config folder's auth.json: on macOS Muse otherwise keeps the token
/// in the login Keychain, outside the files a switch moves into place or a cancel keeps.
pub const QUIET: &[(&str, &str)] = &[
    ("MUSE_NO_AUTO_UPDATE", "1"),
    ("NO_COLOR", "1"),
    ("TBH_CREDENTIAL_BACKEND", "file"),
];

/// The catalog id as the CLI's model id; anything else passes through, so a model Meta adds works unchanged.
pub fn model_for(model: Option<&str>) -> String {
    let m = model.unwrap_or_default().trim();
    if m.is_empty() || m == "default" {
        DEFAULT_MODEL.into()
    } else {
        m.into()
    }
}

pub fn effort_for(effort: Option<&str>) -> String {
    let e = effort.unwrap_or_default().trim().to_lowercase();
    if EFFORTS.contains(&e.as_str()) {
        e
    } else {
        DEFAULT_EFFORT.into()
    }
}

/// Python's `int(row[key])` for the first of `keys` that is set and whole, else 0.
fn count(row: &Map<String, Value>, keys: &[&str]) -> i64 {
    for key in keys {
        let n = match row.get(*key) {
            None | Some(Value::Null) => continue,
            Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
            Some(Value::String(s)) => s.trim().parse::<i64>().ok(),
            Some(Value::Bool(b)) => Some(*b as i64),
            _ => None,
        };
        if let Some(n) = n {
            return n;
        }
    }
    0
}

/// The tool a JSONL event starts, if any. Real Muse 1.4.7 runs announce a tool call as
/// `task.lifecycle.proposed` with `event.task_kind` "tool.<name>"; `tool.*.started` is the older shape.
fn tool_started(kind: &str, payload: &Value) -> Option<String> {
    if kind == "task.lifecycle.proposed" {
        let task = payload["event"]["task_kind"].as_str()?;
        return task
            .strip_prefix("tool.")
            .filter(|n| !n.is_empty())
            .map(str::to_string);
    }
    if kind.starts_with("tool.") && kind.ends_with(".started") {
        let name = ["tool_name", "name", "tool"]
            .iter()
            .find(|k| truthy(payload.get(**k)))
            .map(|k| text_of(&payload[*k]));
        return Some(name.unwrap_or_else(|| "tool".into()));
    }
    None
}

/// A model response the run starts: real runs propose one as a `model.<provider>.response` task. Its text is a new
/// message, not more of the one before it.
fn response_started(kind: &str, payload: &Value) -> bool {
    kind == "task.lifecycle.proposed"
        && payload["event"]["task_kind"]
            .as_str()
            .is_some_and(|k| k.starts_with("model."))
}

/// (input, cached, output) from one event's own token counters, or None. A session's `cumulative` running totals
/// are skipped: a resumed session's totals include earlier turns.
pub fn usage_of(payload: &Value) -> Option<(i64, i64, i64)> {
    let mut found: Option<(i64, i64, i64)> = None;
    let mut stack = vec![payload];
    while let Some(row) = stack.pop() {
        let Some(row) = row.as_object() else { continue };
        let has = |a: &str, b: &str| row.contains_key(a) || row.contains_key(b);
        if has("inputTokens", "input_tokens") && has("outputTokens", "output_tokens") {
            let inp = count(row, &["inputTokens", "input_tokens"]);
            let cached = count(
                row,
                &[
                    "cacheReadTokens",
                    "cache_read_tokens",
                    "cachedTokens",
                    "cached_tokens",
                ],
            );
            let out = count(row, &["outputTokens", "output_tokens"]);
            let (a, b, c) = found.unwrap_or_default();
            found = Some((a + inp, b + cached, c + out));
            continue;
        }
        stack.extend(
            row.iter()
                .filter(|(k, v)| *k != "cumulative" && v.is_object())
                .map(|(_, v)| v),
        );
    }
    found
}

/// The session's durable log under Muse's data folder (`$XDG_DATA_HOME/muse/sessions/<yyyy>/<mm>/<dd>/<id>/`,
/// `~/.local/share` without XDG_DATA_HOME), or None before its first turn wrote one.
pub fn session_log(env: &Env, session_id: &str) -> Option<PathBuf> {
    let data = match env.get("XDG_DATA_HOME").filter(|d| !d.is_empty()) {
        Some(d) => PathBuf::from(d),
        None => PathBuf::from(env.get("HOME").filter(|h| !h.is_empty())?)
            .join(".local")
            .join("share"),
    };
    if session_id.is_empty() || session_id.contains('/') {
        return None;
    }
    let dirs = |p: &Path| -> Vec<PathBuf> {
        let mut v: Vec<PathBuf> = std::fs::read_dir(p)
            .into_iter()
            .flatten()
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        v.sort();
        v
    };
    let mut found = None;
    for y in dirs(&data.join("muse").join("sessions")) {
        for m in dirs(&y) {
            for d in dirs(&m) {
                let log = d.join(session_id).join("session.jsonl");
                if log.is_file() {
                    found = Some(log);
                }
            }
        }
    }
    found
}

/// (input, cached, output, model, model requests) over the `model_completed` records of `run_id` (any run when None)
/// from byte `offset` on, in one read, or None when there are none: each request is counted once, by the run record
/// it came from. Records that repeat the same counts (`goal_usage_attribution`) are not counted.
pub fn session_usage(
    path: &Path,
    offset: u64,
    run_id: Option<&str>,
) -> Option<(i64, i64, i64, String, usize)> {
    let mut file = std::fs::File::open(path).ok()?;
    let size = file.metadata().ok()?.len();
    if offset > 0 && offset <= size {
        file.seek(SeekFrom::Start(offset)).ok()?; // a log that shrank (rewritten) is read whole, by run id
    }
    let mut bytes = vec![];
    file.read_to_end(&mut bytes).ok()?;
    let (mut found, mut model): (Option<(i64, i64, i64)>, String) = (None, String::new());
    let mut requests = std::collections::HashSet::new();
    for line in String::from_utf8_lossy(&bytes)
        .lines()
        .filter(|l| l.contains("model_completed"))
    {
        let Ok(rec) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        let (payload, event) = (&rec["payload"], &rec["payload"]["event"]);
        if event["kind"] != "model_completed"
            || run_id.is_some_and(|r| payload["run_id"].as_str() != Some(r))
        {
            continue;
        }
        let empty = Map::new();
        let u = event["usage"].as_object().unwrap_or(&empty);
        let row = (
            count(u, &["input_tokens", "inputTokens"]),
            count(
                u,
                &[
                    "cache_read_tokens",
                    "cacheReadTokens",
                    "cached_tokens",
                    "cachedTokens",
                ],
            ),
            count(u, &["output_tokens", "outputTokens"]),
        );
        let (a, b, c) = found.unwrap_or_default();
        found = Some((a + row.0, b + row.1, c + row.2));
        let request = payload["source_run_record_id"]
            .as_str()
            .or(rec["id"].as_str());
        requests.insert(request.unwrap_or(line).to_string());
        if let Some(m) = event["model"].as_str().filter(|m| !m.is_empty()) {
            model = m.into();
        }
    }
    found.map(|(a, b, c)| (a, b, c, model, requests.len()))
}

fn placeholder_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\$\{([A-Z_][A-Z0-9_]*)\}").unwrap())
}

/// `clients/mcp_servers.muse_config`: the `mcp_servers.<name>` values for the bot's remote servers ({name, url,
/// headers}), and the extra environment they need. Muse takes a secret only as a header that is exactly one
/// `${VAR}`, so any other header (`Bearer ${VAR}`) is resolved into a variable of its own, `TICO_MCP_<n>`, that
/// only this run's environment carries.
pub fn muse_config(servers: &[Value], env: &Env) -> (Map<String, Value>, Env) {
    let (mut out, mut extra) = (Map::new(), Env::new());
    for s in servers {
        let mut headers = Map::new();
        for (name, value) in s["headers"].as_object().into_iter().flatten() {
            let value = text_of(value);
            let found: Vec<&str> = placeholder_re()
                .captures_iter(&value)
                .map(|c| c.get(1).unwrap().as_str())
                .collect();
            if found.len() == 1 && value.trim() == format!("${{{}}}", found[0]) {
                headers.insert(name.clone(), json!(value.trim()));
                continue;
            }
            let var = format!("TICO_MCP_{}", extra.len() + 1);
            let expanded = placeholder_re().replace_all(&value, |c: &regex::Captures| {
                env.get(&c[1]).cloned().unwrap_or_default()
            });
            extra.insert(var.clone(), expanded.into_owned());
            headers.insert(name.clone(), json!(format!("${{{var}}}")));
        }
        let mut server = Map::new();
        server.insert("transport".into(), json!("streamable_http"));
        server.insert("url".into(), s["url"].clone());
        if !headers.is_empty() {
            server.insert("headers".into(), Value::Object(headers));
        }
        out.insert(text_of(&s["name"]), Value::Object(server));
    }
    (out, extra)
}

/// The first Muse Code release seen to take `"mode": "optional"` on a `-c mcp_servers.<name>` server (1.4.25, checked
/// 2026-11-28). An unknown key there refuses the run, so an older or unread release keeps Muse's required default.
const OPTIONAL_MCP_SINCE: (u64, u64, u64) = (1, 4, 25);

/// The release on Muse Code's own `--version` line, `Muse Code 1.4.25 (1.4.25-R9361.1)`: a wrapper in front of it that
/// answers with its own number never decides what a run is passed.
pub fn own_version(text: &str) -> Option<(u64, u64, u64)> {
    static R: OnceLock<Regex> = OnceLock::new();
    let r = R.get_or_init(|| Regex::new(r"(?mi)^\s*Muse Code (\d+)\.(\d+)\.(\d+)\b").unwrap());
    let c = r.captures(text)?;
    Some((c[1].parse().ok()?, c[2].parse().ok()?, c[3].parse().ok()?))
}

/// Whether each command's Muse takes an optional MCP server, as the readiness probe last read its version.
fn optional_mcp() -> &'static Mutex<HashMap<Vec<String>, bool>> {
    static C: OnceLock<Mutex<HashMap<Vec<String>, bool>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(HashMap::new()))
}

/// The readiness probe's `--version` line for the Muse at `cmd` (hosts::note_version), so a turn starts no process
/// to learn it. A probe that read nothing (it failed, or the file at that path no longer answers) cannot vouch for
/// what an earlier probe found, so it turns the optional mode off until a probe reads a release that takes it.
pub fn note_version(cmd: &[String], version: &str) {
    let takes = own_version(version).is_some_and(|v| v >= OPTIONAL_MCP_SINCE);
    optional_mcp()
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .insert(cmd.to_vec(), takes);
}

fn takes_optional_mcp(cmd: &[String]) -> bool {
    optional_mcp()
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .get(cmd)
        .copied()
        .unwrap_or(false)
}

/// (["-c", "mcp_servers.<name>=<json>", ...], extra environment) for one run: the hub as a stdio server, then
/// the bot's remote servers. Secrets stay in the environment as `${VAR}`. With `optional_hub` the hub is
/// `"mode": "optional"`, as T3 Code marks its own server: a hub server that cannot start leaves the run without
/// Tico's tools instead of failing it.
pub fn mcp_overrides(settings: &Settings, optional_hub: bool) -> (Vec<String>, Env) {
    let mut args = vec![];
    if let Some(hub) = hub_mcp_server_by_name(&settings.env) {
        let mut server = json!({"transport": "stdio", "command": hub["command"], "args": hub["args"], "env": hub["env"]});
        if optional_hub {
            server["mode"] = json!("optional");
        }
        args.extend(["-c".into(), format!("mcp_servers.tico={server}")]);
    }
    let (config, extra) = muse_config(&settings.mcp_servers, &settings.env);
    for (name, server) in config {
        args.extend(["-c".into(), format!("mcp_servers.{name}={server}")]);
    }
    (args, extra)
}

/// Muse's saved credential store as far as Tico can tell from it.
#[derive(Debug, PartialEq)]
enum Store {
    /// No Meta login: never signed in, or signed out (logout leaves `providers` empty).
    Empty,
    /// A Meta login held in the file itself, the file backend's form: an API key or an OAuth access token.
    Login,
    /// A pointer to a token in the macOS Keychain, outside this folder's files.
    Keychain,
    /// Unreadable, or a shape this check does not know: never taken for a login.
    Unknown,
}

fn store(path: &Path) -> Store {
    match std::fs::symlink_metadata(path) {
        Ok(m) if m.is_file() => {}
        Ok(_) => return Store::Unknown,
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
            ) =>
        {
            return Store::Empty
        }
        Err(_) => return Store::Unknown,
    }
    let Some(bytes) = read_auth(path, Duration::from_secs(5)).filter(|b| b.len() <= 65536) else {
        return Store::Unknown;
    };
    let Ok(auth) = serde_json::from_slice::<Value>(&bytes) else {
        return Store::Unknown;
    };
    // 1 is the file backend's store; 2 is the one whose credentials are Keychain pointers.
    let (Some(version @ (1 | 2)), Some(providers)) = (
        auth["schema_version"].as_u64(),
        auth["providers"].as_object(),
    ) else {
        return Store::Unknown;
    };
    let meta = match providers.get("meta") {
        None | Some(Value::Null) => return Store::Empty,
        Some(Value::Object(meta)) if meta.is_empty() => return Store::Empty,
        Some(Value::Object(meta)) => meta,
        _ => return Store::Unknown,
    };
    let text = |key: &str| {
        meta.get(key)
            .and_then(Value::as_str)
            .is_some_and(|v| !v.trim().is_empty())
    };
    match meta.get("storage") {
        Some(Value::String(s)) if s == "keychain" => return Store::Keychain,
        None if version == 1 => {}
        Some(Value::String(s)) if s == "file" && version == 1 => {}
        _ => return Store::Unknown,
    }
    let oauth = text("access_token") && meta.get("mechanism").is_none_or(|m| m == "oauth");
    if text("api_key") || oauth {
        Store::Login
    } else {
        Store::Unknown
    }
}

/// Whether Muse's saved credential store holds a Meta login of its own. Logout leaves the store with no Meta entry;
/// an unreadable store, a Keychain pointer or any other shape gives no answer, never a "signed in" from the file alone.
pub fn signed_in(path: &Path) -> Option<bool> {
    match store(path) {
        Store::Empty => Some(false),
        Store::Login => Some(true),
        Store::Keychain | Store::Unknown => None,
    }
}

/// Why the saved store cannot be used, when the reason is one the person can act on.
pub fn store_problem(path: &Path) -> Option<String> {
    (store(path) == Store::Keychain).then(|| {
        "Muse Code sign-in is saved in the macOS Keychain, outside Tico's Muse folder: sign in again from Tico".into()
    })
}

/// Read as the CLI's user, with bounded output and time. A file swapped for a pipe after the metadata check
/// must not stall readiness or sign-out, and credential contents never belong in diagnostics.
fn read_auth(path: &Path, timeout: Duration) -> Option<Vec<u8>> {
    let mut child = crate::isolation::std_command("head")
        .args(["-c", "65537", "--"])
        .arg(path)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let stdout = child.stdout.take()?;
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let result = stdout.take(65537).read_to_end(&mut bytes).map(|_| bytes);
        let _ = tx.send(result);
    });
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                if !status.success() {
                    return None;
                }
                return rx
                    .recv_timeout(deadline.saturating_duration_since(std::time::Instant::now()))
                    .ok()?
                    .ok();
            }
            Ok(None) if std::time::Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10))
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
}

static STATE_DIR: OnceLock<PathBuf> = OnceLock::new();

/// The runner's state directory, set once at start, so readiness and profiles find Tico's own Muse folder.
pub fn set_state_dir(dir: &Path) {
    let _ = STATE_DIR.set(dir.to_path_buf());
}

/// Muse Code's XDG_CONFIG_HOME for bot turns, sign-in and readiness (service.muse_config_home): a subscription
/// profile's own folder, else the runner's. Never the operator's ~/.config, whose Muse MCP servers would load
/// in every bot turn.
pub fn config_home(profile: Option<&crate::profiles::Profile>) -> PathBuf {
    if let Some(home) = profile.and_then(|p| p.home("musecode")) {
        return home;
    }
    own_folder("config")
}

/// `musecode/<name>` in the runner's bot-owned host state.
fn own_folder(name: &str) -> PathBuf {
    let state = STATE_DIR
        .get()
        .cloned()
        .unwrap_or_else(|| std::env::temp_dir().join("tico-runner-state"));
    crate::isolation::bot_state(&state)
        .join("musecode")
        .join(name)
}

/// Muse Code's XDG_DATA_HOME (sessions, their locks and logs): the runner's own `musecode/data`, or
/// `musecode/profiles/<name>/data` for a subscription profile with a home of its own, so two logins never share
/// sessions. Never `~/.local/share`, which turns made as another user before isolation may still own, and never
/// inside a config home: those are handed to the bot user whole (`prepare_config`, `profiles::hand_to_bot`), which
/// would take over a folder this check must refuse.
pub fn data_home(profile: Option<&crate::profiles::Profile>) -> PathBuf {
    match profile.filter(|p| p.home("musecode").is_some()) {
        Some(p) if crate::profiles::valid_name(&p.name) => {
            own_folder("profiles").join(&p.name).join("data")
        }
        Some(p) => own_folder("profiles")
            .join(
                p.name
                    .bytes()
                    .map(|b| format!("{b:02x}"))
                    .collect::<String>(),
            )
            .join("data"),
        None => own_folder("data"),
    }
}

/// Whether the user a turn runs as may create entries in directory `path`: judged from its owner and mode under
/// isolation (the supervisor's own access check would pass on DAC_OVERRIDE), else by this process's access.
fn turn_can_write(path: &Path) -> bool {
    use std::os::unix::fs::MetadataExt;
    let Some((uid, gid)) = crate::isolation::identity() else {
        let Ok(c) = std::ffi::CString::new(path.as_os_str().as_encoded_bytes()) else {
            return false;
        };
        // SAFETY: access on a NUL-terminated path.
        return unsafe { libc::access(c.as_ptr(), libc::W_OK | libc::X_OK) } == 0;
    };
    let Ok(m) = std::fs::metadata(path) else {
        return false;
    };
    can_write(m.mode(), (m.uid(), m.gid()), (uid, gid))
}

/// The kernel's rule for a directory `mode` owned by `owner`, for a user with no supplementary groups (turns run
/// with `--clear-groups`): the owner's bits alone when it owns it, else the group's when it is in that group, else
/// the others'. Creating an entry needs write and search.
fn can_write(mode: u32, owner: (u32, u32), user: (u32, u32)) -> bool {
    let bits = if owner.0 == user.0 {
        0o300
    } else if owner.1 == user.1 {
        0o030
    } else {
        0o003
    };
    mode & bits == bits
}

/// The first folder of Muse's data home that a turn's user cannot write (the home, `muse` and `muse/sessions`,
/// where Muse makes each session's lock), as a problem naming it; None when every one there is writable. A folder
/// not made yet is no problem: the runner makes it for the bot user.
pub fn data_problem(home: &Path) -> Option<String> {
    let muse = home.join("muse");
    for dir in [home.to_path_buf(), muse.clone(), muse.join("sessions")] {
        match std::fs::symlink_metadata(&dir) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return None,
            Ok(m) if m.is_dir() && turn_can_write(&dir) => continue,
            Ok(m) if !m.is_dir() => {
                return Some(format!(
                    "Muse Code data folder {} is not a plain folder (symbolic links are refused)",
                    dir.display()
                ))
            }
            _ => {}
        }
        return Some(format!("Muse Code can't save sessions: the bot user can't write {} (another user owns it or it is read-only)", dir.display()));
    }
    None
}

/// Make `home` (XDG_DATA_HOME) ready for a bot turn: a 0700 folder the bot user owns, or the reason a turn could
/// not write it. Under isolation the bot user makes it (`mkdir` as the bot), so a link it planted in its own folders
/// never leads the supervisor's rights anywhere; folders already there are never handed over.
pub fn prepare_data(home: &Path) -> Result<(), HostError> {
    if let Some(problem) = data_problem(home) {
        return Err(failed(problem));
    }
    let made = if crate::isolation::enabled() {
        crate::isolation::std_command("mkdir")
            .args(["-p", "-m", "700", "--"])
            .arg(home)
            .stdin(Stdio::null())
            .output()
            .and_then(|out| {
                if out.status.success() {
                    Ok(())
                } else {
                    Err(std::io::Error::other(
                        String::from_utf8_lossy(&out.stderr).trim().to_string(),
                    ))
                }
            })
    } else {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(home)
    };
    made.map_err(|e| failed(format!("Muse Code data folder {}: {e}", home.display())))?;
    data_problem(home).map_or(Ok(()), |problem| Err(failed(problem)))
}

/// Make `home` (XDG_CONFIG_HOME) ready for a bot turn: `muse/` exists and its settings name no MCP servers, so
/// none but this run's own load. The folder is Tico's own, never a person's.
pub fn prepare_config(home: &Path) -> Result<PathBuf, HostError> {
    for path in [home.to_path_buf(), home.join("muse")] {
        match std::fs::symlink_metadata(path) {
            Ok(m) if !m.is_dir() => {
                return Err(failed("Muse config directories must not be symbolic links"))
            }
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                return Err(failed(e.to_string()))
            }
            _ => {}
        }
    }
    let directory = crate::isolation::mkdir(&home.join("muse"), 0o700)
        .map_err(|e| failed(format!("Muse settings folder: {e}")))?;
    // Only this login's Muse home, not the profile directory or the runner's private state.
    crate::isolation::adopt_store(&[home.to_path_buf()]);
    let path = directory.join("settings.json");
    let stored = match std::fs::read_to_string(&path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(directory),
        Err(e) => return Err(failed(format!("Muse settings are not readable: {e}"))),
        Ok(text) => serde_json::from_str::<Value>(&text).ok(),
    };
    let cleaned = match stored {
        Some(Value::Object(m))
            if !m.contains_key("mcpServers") && !m.contains_key("mcp_servers") =>
        {
            return Ok(directory)
        }
        Some(Value::Object(mut m)) => {
            m.remove("mcpServers");
            m.remove("mcp_servers");
            Value::Object(m)
        }
        _ => json!({"schema_version": 1}), // Muse refuses a broken file anyway; this one is ours to rewrite
    };
    let temporary = directory.join(format!(".settings-{}.json", uuid::Uuid::new_v4().simple()));
    let written = std::fs::write(
        &temporary,
        serde_json::to_string_pretty(&cleaned).unwrap_or_default(),
    )
    .and_then(|_| {
        crate::isolation::chown(&temporary);
        std::fs::rename(&temporary, &path)
    });
    let _ = std::fs::remove_file(&temporary);
    written.map_err(|e| failed(format!("Muse settings could not be written: {e}")))?;
    Ok(directory)
}

/// Where Muse keeps its Meta-account login for this environment: MUSE_AUTH_PATH, else the XDG config dir.
pub fn auth_file(env: &Env) -> PathBuf {
    if let Some(p) = env.get("MUSE_AUTH_PATH").filter(|p| !p.is_empty()) {
        return PathBuf::from(p);
    }
    let config = env
        .get("XDG_CONFIG_HOME")
        .filter(|p| !p.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            let home = env
                .get("HOME")
                .filter(|h| !h.is_empty())
                .cloned()
                .unwrap_or_default();
            PathBuf::from(home).join(".config")
        });
    config.join("muse").join("auth.json")
}

#[derive(Default)]
struct Turn {
    reply: String,
    /// Text streamed since the last tool call: the answer when the terminal carries no text of its own.
    streamed: String,
    /// A model response started since the last streamed text: its first piece opens a new paragraph.
    new_message: bool,
    terminal: String,
    reason: String,
    usage: Option<(i64, i64, i64)>,
    /// This turn's run id (`run_stream.id`), so only its records in the session log count.
    run: String,
    /// The model the run used (`run.model.configured`, else the session log's).
    model: String,
    /// Its model requests: the session log's `model_completed` records, each once, wherever its usage came from.
    calls: Option<usize>,
    /// Its stdout's `run.model.completed` records: the count when the session log has none.
    streamed_calls: usize,
}

#[derive(Default)]
struct Inner {
    up: bool,
    threads: HashMap<String, Settings>,
    turn: Option<(String, String)>,
    stopper: Option<super::Stopper>,
    interrupted: HashSet<String>,
    done_turns: HashSet<String>,
    reader: Option<tokio::task::JoinHandle<()>>,
}

struct Shared {
    allocation: super::Allocation,
    bot: String,
    cmd: Vec<String>,
    /// `echo` is Muse's offline provider (tests and smoke runs); it takes no model or effort.
    provider: Option<String>,
    state_dir: PathBuf,
    /// Muse's XDG_CONFIG_HOME for every turn (see `config_home`): never the operator's.
    config_home: PathBuf,
    /// Muse's XDG_DATA_HOME for every turn (see `data_home`), so sessions stay apart per login.
    data_home: PathBuf,
    tx: Events,
    inner: Mutex<Inner>,
}

#[derive(Clone)]
pub struct MuseCodeHost(Arc<Shared>);

impl MuseCodeHost {
    #[cfg(test)]
    pub fn new(
        bot: &str,
        cmd: Vec<String>,
        provider: Option<String>,
        state_dir: PathBuf,
        tx: Events,
    ) -> MuseCodeHost {
        let (config_home, data_home) = (state_dir.join("config"), state_dir.join("data"));
        Self::on_config(bot, cmd, provider, state_dir, (config_home, data_home), tx)
    }

    /// `homes`: Muse's (XDG_CONFIG_HOME, XDG_DATA_HOME) for every turn.
    pub fn on_config(
        bot: &str,
        cmd: Vec<String>,
        provider: Option<String>,
        state_dir: PathBuf,
        homes: (PathBuf, PathBuf),
        tx: Events,
    ) -> MuseCodeHost {
        let (config_home, data_home) = homes;
        MuseCodeHost(Arc::new(Shared {
            allocation: super::Allocation::default(),
            bot: bot.into(),
            cmd,
            provider,
            state_dir,
            config_home,
            data_home,
            tx,
            inner: Mutex::new(Inner::default()),
        }))
    }

    fn inner(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.0.inner.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn emit(&self, ev: Value) {
        let _ = self.0.tx.send(ev);
    }

    pub fn start(&self) {
        self.inner().up = true;
    }

    pub async fn stop(&self) {
        let reader = {
            let mut inner = self.inner();
            inner.up = false;
            if let Some((_, turn)) = inner.turn.clone() {
                inner.interrupted.insert(turn);
                if let Some(s) = &inner.stopper {
                    s.terminate(STOP_TIMEOUT);
                }
            }
            inner.reader.take()
        };
        if let Some(r) = reader {
            let _ = tokio::time::timeout(STOP_TIMEOUT + Duration::from_secs(1), r).await;
        }
    }

    pub fn track_allocation(&self, turn: std::sync::Arc<std::sync::atomic::AtomicBool>) {
        self.0.allocation.track(turn);
    }

    pub fn alive(&self) -> bool {
        self.inner().up
    }

    /// The session is created by its first turn; the id is ours so a restart can name it.
    pub fn start_thread(&self, settings: &Settings) -> String {
        let id = uuid::Uuid::new_v4().to_string();
        self.inner().threads.insert(id.clone(), settings.clone());
        id
    }

    pub fn resume_thread(&self, thread_id: &str, settings: &Settings) -> String {
        self.inner()
            .threads
            .insert(thread_id.into(), settings.clone());
        thread_id.into()
    }

    pub fn argv(
        &self,
        thread_id: &str,
        settings: &Settings,
        prompt_file: &Path,
        effort: Option<&str>,
    ) -> Vec<String> {
        let mut argv = self.0.cmd.clone();
        argv.extend(
            [
                "exec",
                "--json",
                "--yolo",
                "--approval-mode",
                "never",
                "--approval-judge",
                "off",
                "--user-input-auto-resolve",
                "--workspace",
            ]
            .map(String::from),
        );
        argv.extend([
            settings.cwd.clone(),
            "--session-id".into(),
            thread_id.into(),
        ]);
        if let Some(p) = &self.0.provider {
            argv.extend(["--provider".into(), p.clone()]);
        }
        if self.0.provider.as_deref() != Some("echo") {
            argv.extend(["--model".into(), model_for(settings.model.as_deref())]);
            argv.extend([
                "--reasoning-effort".into(),
                effort_for(effort.or(settings.effort.as_deref())),
            ]);
        }
        argv.extend(mcp_overrides(settings, takes_optional_mcp(&self.0.cmd)).0);
        argv.extend(["--prompt-file".into(), prompt_file.display().to_string()]);
        argv
    }

    /// The turn's environment (this process's when the settings carry none), HOME kept, Tico's own Muse folders,
    /// QUIET and the MCP variables.
    pub fn env(&self, settings: &Settings) -> Env {
        let mut env = if settings.env.is_empty() {
            std::env::vars().collect()
        } else {
            settings.env.clone()
        };
        if env.get("HOME").is_none_or(|h| h.is_empty()) {
            if let Ok(home) = std::env::var("HOME") {
                env.insert("HOME".into(), home);
            }
        }
        env.insert(
            "XDG_CONFIG_HOME".into(),
            self.0.config_home.display().to_string(),
        );
        env.insert(
            "XDG_DATA_HOME".into(),
            self.0.data_home.display().to_string(),
        );
        env.extend(QUIET.iter().map(|(k, v)| (k.to_string(), v.to_string())));
        env.extend(mcp_overrides(settings, takes_optional_mcp(&self.0.cmd)).1);
        env
    }

    fn prompt_file(&self, text: &str) -> std::io::Result<PathBuf> {
        use std::os::unix::fs::OpenOptionsExt;
        crate::isolation::mkdir(&self.0.state_dir, 0o700)?;
        crate::isolation::chown(&self.0.state_dir);
        let path = self
            .0
            .state_dir
            .join(format!("prompt-{}.md", uuid::Uuid::new_v4().simple()));
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)?;
        if let Err(e) = f
            .write_all(text.as_bytes())
            .and_then(|_| crate::isolation::chown_file(&f))
        {
            let _ = std::fs::remove_file(&path);
            return Err(e);
        }
        Ok(path)
    }

    fn command(
        &self,
        thread_id: &str,
        settings: &Settings,
        prompt: &Path,
        effort: Option<&str>,
    ) -> Command {
        let argv = self.argv(thread_id, settings, prompt, effort);
        let mut command = super::harness_command(None, &argv[0]);
        command
            .args(&argv[1..])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .current_dir(&settings.cwd)
            .env_clear()
            .envs(self.env(settings));
        super::new_group(&mut command);
        command
    }

    pub fn start_turn(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        let turn = uuid::Uuid::new_v4().to_string();
        let (stdout, exited, stderr, prompt, pid, env, offset) = {
            let mut inner = self.inner();
            if !inner.up {
                return Err(failed("muse host is not running"));
            }
            if inner.turn.is_some() {
                return Err(failed("muse host already has a turn running"));
            }
            let settings = inner
                .threads
                .get(thread_id)
                .cloned()
                .ok_or_else(|| failed(format!("unknown muse thread {thread_id}")))?;
            // The data folder first: nothing is handed to the bot user before a folder it must not have is refused.
            prepare_data(&self.0.data_home)?;
            prepare_config(&self.0.config_home)?;
            let env = self.env(&settings);
            let offset = session_log(&env, thread_id)
                .and_then(|p| std::fs::metadata(p).ok())
                .map_or(0, |m| m.len());
            let prompt = self
                .prompt_file(text)
                .map_err(|e| failed(format!("could not start muse: {e}")))?;
            let spawned = (|| {
                // Drain stderr independently so a noisy harness cannot block its own exit.
                let mut child = self
                    .command(thread_id, &settings, &prompt, effort)
                    .stderr(Stdio::piped())
                    .spawn()?;
                self.0.allocation.mark();
                let stderr =
                    crate::run_diagnostics::Stderr::capture(&mut child, self.0.tx.clone(), &env);
                Ok::<_, std::io::Error>((child, stderr))
            })();
            let (mut child, stderr) = match spawned {
                Ok(c) => c,
                Err(e) => {
                    let _ = std::fs::remove_file(&prompt);
                    return Err(failed(format!("could not start muse: {e}")));
                }
            };
            let pid = child.id();
            let stdout = child.stdout.take();
            let (stopper, exited) = super::own(child);
            inner.stopper = Some(stopper);
            inner.turn = Some((thread_id.into(), turn.clone()));
            (stdout, exited, stderr, prompt, pid, env, offset)
        };
        log(&format!(
            "muse[{}]: turn started pid {}",
            self.0.bot,
            pid.map_or("?".into(), |p| p.to_string())
        ));
        self.emit(event(
            "status",
            Some(thread_id),
            None,
            json!({"state": "active"}),
        ));
        let host = self.clone();
        let (tid, t2) = (thread_id.to_string(), turn.clone());
        let reader = tokio::spawn(async move {
            host.read_loop(stdout, exited, stderr, (prompt, env, offset), tid, t2)
                .await
        });
        self.inner().reader = Some(reader);
        Ok(turn)
    }

    /// `files`: the prompt file to remove, and the turn's environment and session-log size before it ran.
    async fn read_loop(
        &self,
        stdout: Option<ChildStdout>,
        exited: tokio::sync::oneshot::Receiver<std::io::Result<std::process::ExitStatus>>,
        mut stderr: crate::run_diagnostics::Stderr,
        files: (PathBuf, Env, u64),
        tid: String,
        turn: String,
    ) {
        let (prompt, env, offset) = files;
        let mut state = Turn::default();
        if let Some(stdout) = stdout {
            let mut lines = BufReader::new(stdout).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                if let Ok(ev) = serde_json::from_str::<Value>(line.trim()) {
                    self.on_event(&ev, &tid, &turn, &mut state);
                }
                // The run's terminal record is its last word. A process, or a child that inherited its stdout, that
                // stays up after it would otherwise hold the turn and the attempt's lease open with the run over.
                if !state.terminal.is_empty() {
                    break;
                }
            }
        }
        let mut exited = exited;
        let rc = if state.terminal.is_empty() {
            exited.await.map_or(-1, |s| super::return_code(&s))
        } else {
            match tokio::time::timeout(AFTER_TERMINAL, &mut exited).await {
                Ok(status) => status.map_or(-1, |s| super::return_code(&s)),
                Err(_) => {
                    log(&format!(
                        "muse[{}]: run ended {} but the process stayed up; stopping it",
                        self.0.bot, state.terminal
                    ));
                    let stopper = self.inner().stopper.clone();
                    if let Some(s) = stopper {
                        s.terminate(STOP_TIMEOUT);
                    }
                    let _ = exited.await;
                    0 // the run had already ended on its own terms; the stop is ours, not its outcome
                }
            }
        };
        let _ = std::fs::remove_file(&prompt);
        let run = Some(state.run.as_str()).filter(|r| !r.is_empty());
        let log = session_log(&env, &tid).and_then(|p| session_usage(&p, offset, run));
        state.calls = log
            .as_ref()
            .map(|l| l.4)
            .or((state.streamed_calls > 0).then_some(state.streamed_calls));
        if state.usage.is_none() {
            if let Some((a, b, c, model, _)) = log {
                state.usage = Some((a, b, c));
                if !model.is_empty() {
                    state.model = model;
                }
            }
        }
        stderr.drained().await;
        self.finish(&tid, &turn, rc, &stderr_tail(&mut stderr), state);
    }

    /// One JSONL event. Unknown payload types are skipped: the CLI adds them freely.
    fn on_event(&self, ev: &Value, tid: &str, turn: &str, state: &mut Turn) {
        if !ev.is_object() {
            return;
        }
        let kind = text_of(&ev["payload_type"]);
        let empty = json!({});
        let payload = if ev["payload"].is_object() {
            &ev["payload"]
        } else {
            &empty
        };
        if let Some((a, b, c)) = usage_of(payload) {
            let (x, y, z) = state.usage.unwrap_or_default();
            state.usage = Some((x + a, y + b, z + c));
        }
        if state.run.is_empty() {
            if let Some(id) = payload["run_stream"]["id"].as_str() {
                state.run = id.into();
            }
        }
        if kind == "run.model.completed" {
            state.streamed_calls += 1;
        }
        if kind == "run.model.configured" {
            if let Some(m) = payload["model_id"].as_str().filter(|m| !m.is_empty()) {
                state.model = m.into();
            }
        }
        if kind == "run.output.delta" {
            if let Some(text) = payload["text"].as_str().filter(|t| !t.is_empty()) {
                let text = super::add_piece(
                    &mut state.streamed,
                    std::mem::take(&mut state.new_message),
                    text,
                );
                self.emit(event(
                    "delta",
                    Some(tid),
                    Some(turn),
                    json!({"text": text, "delta_kind": "text"}),
                ));
            }
        } else if response_started(&kind, payload) {
            state.new_message = true;
        } else if let Some(name) = tool_started(&kind, payload) {
            state.streamed.clear(); // text before a tool call is progress, not the answer
            self.emit(event(
                "tool",
                Some(tid),
                Some(turn),
                json!({"name": name, "tool": name, "phase": "tool_execution_start"}),
            ));
        } else if kind.starts_with("run.terminal.") {
            state.terminal = if truthy(payload.get("terminal")) {
                text_of(&payload["terminal"])
            } else {
                kind.rsplit('.').next().unwrap_or_default().to_string()
            };
            state.reason = if truthy(payload.get("reason")) {
                text_of(&payload["reason"])
            } else {
                String::new()
            };
            if let Some(t) = payload["text"].as_str() {
                state.reply = t.into();
            }
        }
    }

    fn finish(&self, tid: &str, turn: &str, rc: i32, stderr: &str, state: Turn) {
        let interrupted = {
            let mut inner = self.inner();
            if inner.turn.as_ref().is_some_and(|(_, t)| t == turn) {
                inner.turn = None;
                inner.stopper = None;
            }
            if !inner.done_turns.insert(turn.into()) {
                return;
            }
            inner.interrupted.contains(turn)
        };
        if let Some((inp, cached, out)) = state.usage {
            let mut body = json!({"input": inp, "output": out, "total": inp + out, "usage": {"input": inp, "cached": cached, "output": out}});
            if !state.model.is_empty() {
                body["model"] = json!(state.model);
            }
            self.emit(event("tokens", Some(tid), Some(turn), body));
        }
        if let Some(count) = state.calls {
            // For the run's timings only, with or without token counts (drive.rs: never kept or sent on).
            self.emit(event(
                "model_calls",
                Some(tid),
                Some(turn),
                json!({"count": count}),
            ));
        }
        if interrupted {
            self.emit(event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": "interrupted"}),
            ));
        } else if state.terminal == "completed" && rc == 0 {
            let reply = if state.reply.is_empty() {
                state.streamed.trim().to_string()
            } else {
                state.reply
            };
            if !reply.is_empty() {
                self.emit(event(
                    "message",
                    Some(tid),
                    Some(turn),
                    json!({"text": reply, "final": true}),
                ));
            }
            self.emit(event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": "completed"}),
            ));
        } else {
            let process_exit = rc < 0 || state.reason.is_empty() && rc != 0;
            let error = if !state.reason.is_empty() {
                state.reason
            } else if !stderr.is_empty() {
                crate::run_diagnostics::process_reason(rc, stderr)
            } else if !state.terminal.is_empty() {
                format!("muse run ended {}", state.terminal)
            } else {
                format!("muse exited {rc}")
            };
            let limit = is_limit(&error);
            let mut failure = event(
                "turn_failed",
                Some(tid),
                Some(turn),
                json!({"error": error, "limit": limit}),
            );
            if process_exit {
                failure["exit_code"] = json!(rc);
                failure["process_exit"] = json!(true);
            }
            self.emit(failure);
        }
        self.emit(event("status", Some(tid), None, json!({"state": "idle"})));
    }

    pub fn interrupt(&self, _thread_id: &str, turn_id: &str) {
        let mut inner = self.inner();
        if inner.turn.as_ref().is_none_or(|(_, t)| t != turn_id) {
            return;
        }
        inner.interrupted.insert(turn_id.into());
        if let Some(s) = &inner.stopper {
            s.terminate(STOP_TIMEOUT);
        }
    }
}

/// The bounded stderr retained independently of the provider stream.
fn stderr_tail(file: &mut crate::run_diagnostics::Stderr) -> String {
    file.tail()
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::sync::mpsc;

    #[tokio::test]
    async fn turn_launch_keeps_the_bot_identity_and_prompt_access() {
        if !super::super::isolationtests::child(
            "hosts::musecode::tests::turn_launch_keeps_the_bot_identity_and_prompt_access",
        ) {
            return;
        }
        let f = super::super::isolationtests::Fixture::new();
        let host = MuseCodeHost::new(
            "acme",
            f.argv(),
            Some("echo".into()),
            f.root.join("muse"),
            mpsc::unbounded_channel().0,
        );
        let settings = f.settings();
        let prompt = f.root.join("muse/prompt.md");
        super::super::isolationtests::prefix(
            &host.command("thread", &settings, &prompt, None),
            &host.argv("thread", &settings, &prompt, None),
        );
        if !f.actual() {
            return;
        }
        prepare_config(&host.0.config_home).unwrap();
        let auth = host.0.config_home.join("muse/auth.json");
        std::fs::write(&auth, "fixture login").unwrap();
        prepare_config(&host.0.config_home).unwrap();
        prepare_data(&host.0.data_home).unwrap();
        let session = host.0.data_home.join("session-probe");
        let prompt = host.prompt_file("fixture prompt").unwrap();
        f.run(
            host.command("thread", &settings, &prompt, None),
            &[&prompt, &auth],
            &[&auth, &session],
        )
        .await;
        use std::os::unix::fs::MetadataExt;
        assert_eq!(prompt.metadata().unwrap().uid(), 10003);
        assert_eq!(host.0.data_home.metadata().unwrap().uid(), 10003);
    }

    fn script(dir: &Path, name: &str, body: &str) -> String {
        let path = dir.join(name);
        crate::util::write_script(&path, body);
        path.display().to_string()
    }

    async fn until_idle(rx: &mut mpsc::UnboundedReceiver<Value>, secs: u64) -> Vec<Value> {
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(secs), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        got
    }

    fn temp(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("{name}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[tokio::test]
    async fn every_musecode_fixture_gives_the_python_hosts_events() {
        let dir = temp("fake-muse");
        let cmd = script(&dir, "muse", "#!/bin/sh\ncat \"$FIXTURE\"\n");
        for (path, expected) in crate::hosts::fixtures::cases("musecode") {
            let (tx, mut rx) = mpsc::unbounded_channel();
            let host = MuseCodeHost::new("acme", vec![cmd.clone()], None, dir.join("state"), tx);
            host.start();
            let mut settings = Settings {
                cwd: dir.display().to_string(),
                ..Default::default()
            };
            settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
            settings
                .env
                .insert("FIXTURE".into(), path.display().to_string());
            let thread = host.start_thread(&settings);
            host.start_turn(&thread, "hello", None).unwrap();
            let mut got = until_idle(&mut rx, 10).await;
            // `model_calls` is the runner's own count, never kept or sent on (drive.rs).
            let calls: Vec<Value> = got
                .iter()
                .filter(|e| e["kind"] == "model_calls")
                .map(|e| e["count"].clone())
                .collect();
            got.retain(|e| e["kind"] != "model_calls");
            if path.ends_with("failed.jsonl") {
                // No session log: its stdout's one `run.model.completed` is the count.
                assert_eq!(calls, [json!(1)]);
            }
            for ev in &mut got {
                ev.as_object_mut()
                    .unwrap()
                    .retain(|k, _| k != "thread_id" && k != "turn_id");
            }
            assert_eq!(got, expected, "{}", path.display());
        }
        // Every prompt file is gone once its turn ends.
        assert_eq!(
            std::fs::read_dir(dir.join("state"))
                .unwrap()
                .flatten()
                .filter(|e| e.file_name() != "config" && e.file_name() != "data")
                .count(),
            0
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_stdout_model_completion_without_usage_still_counts_for_the_timings() {
        let dir = temp("fake-muse");
        let failed = crate::hosts::fixtures::dir("musecode").join("failed.jsonl");
        let stream: Vec<String> = std::fs::read_to_string(failed)
            .unwrap()
            .lines()
            .map(|l| {
                let mut v: Value = serde_json::from_str(l).unwrap();
                v["payload"].as_object_mut().unwrap().remove("usage");
                v.to_string()
            })
            .collect();
        let fixture = dir.join("no-usage.jsonl");
        std::fs::write(&fixture, stream.join("\n")).unwrap();
        let cmd = script(&dir, "muse", "#!/bin/sh\ncat \"$FIXTURE\"\n");
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new("acme", vec![cmd], None, dir.join("state"), tx);
        host.start();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        settings
            .env
            .insert("FIXTURE".into(), fixture.display().to_string());
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let got = until_idle(&mut rx, 10).await;
        assert!(!got.iter().any(|e| e["kind"] == "tokens"), "{got:?}");
        let calls: Vec<&Value> = got.iter().filter(|e| e["kind"] == "model_calls").collect();
        assert_eq!(calls.len(), 1, "{got:?}");
        assert_eq!(calls[0]["count"], 1);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_runs_model_calls_count_each_request_once_and_only_its_own() {
        let dir = temp("muse-calls");
        let log = dir.join("session.jsonl");
        let rec = |id: &str, run: &str, source: &str| {
            json!({"id": id, "payload": {"kind": "run", "run_id": run, "source_run_record_id": source,
                   "event": {"kind": "model_completed", "usage": {"input_tokens": 1}}}})
            .to_string()
        };
        let lines = [
            rec("r1", "run-a", "s1"),
            rec("r2", "run-a", "s1"), // the same request recorded again
            rec("r3", "run-a", "s2"),
            rec("r4", "run-b", "s3"),
        ];
        std::fs::write(&log, lines.join("\n")).unwrap();
        assert_eq!(session_usage(&log, 0, Some("run-a")).map(|u| u.4), Some(2));
        assert_eq!(session_usage(&log, 0, Some("run-c")), None);
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// `muse exec --json` (1.4.8) carries no token counts: they are `model_completed` records in the session's
    /// durable log. Only this turn's run counts; the attribution copies and an earlier turn do not.
    #[tokio::test]
    async fn usage_and_model_come_from_the_session_log_the_turn_appended() {
        let dir = temp("fake-muse");
        let fixtures = crate::hosts::fixtures::dir("musecode");
        let stream = fixtures.join("real-tool.jsonl");
        let sid = serde_json::from_str::<Value>(
            std::fs::read_to_string(&stream)
                .unwrap()
                .lines()
                .next()
                .unwrap(),
        )
        .unwrap()["stream"]["id"]
            .as_str()
            .unwrap()
            .to_string();
        // Under the turn's own XDG_DATA_HOME, not HOME's ~/.local/share.
        let log = dir
            .join("state/data/muse/sessions/2026/10/14")
            .join(&sid)
            .join("session.jsonl");
        std::fs::create_dir_all(log.parent().unwrap()).unwrap();
        std::fs::write(&log, "").unwrap(); // the session existed before this turn
        let cmd = script(
            &dir,
            "muse",
            "#!/bin/sh\ncat \"$SESSION\" > \"$LOG\"\ncat \"$FIXTURE\"\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new("assistant", vec![cmd], None, dir.join("state"), tx);
        host.start();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin".to_string()),
            ("HOME", dir.join("home").display().to_string()),
            ("FIXTURE", stream.display().to_string()),
            (
                "SESSION",
                fixtures
                    .join("session-logs/real-tool.session.jsonl")
                    .display()
                    .to_string(),
            ),
            ("LOG", log.display().to_string()),
        ] {
            settings.env.insert(k.into(), v);
        }
        let thread = host.resume_thread(&sid, &settings);
        host.start_turn(&thread, "x", None).unwrap();
        let got = until_idle(&mut rx, 10).await;
        let calls = got.iter().find(|e| e["kind"] == "model_calls").unwrap();
        assert!(calls["count"].as_u64().unwrap() >= 1, "{calls}");
        let tokens: Vec<Value> = got.into_iter().filter(|e| e["kind"] == "tokens").collect();
        assert_eq!(tokens.len(), 1, "{tokens:?}");
        assert_eq!(
            host.env(&settings)["XDG_DATA_HOME"],
            dir.join("state/data").display().to_string()
        );
        assert_eq!(
            tokens[0]["usage"],
            json!({"input": 37200, "cached": 24200, "output": 215})
        );
        assert_eq!(tokens[0]["model"], "muse-spark-1.3");
        let mut meter = crate::execute::Meter::default();
        meter.add(&tokens[0]);
        let r = meter.report("", "musecode", "subscription").unwrap();
        assert_eq!(
            (
                r["input_tokens"].clone(),
                r["cached_tokens"].clone(),
                r["model"].clone()
            ),
            (json!(13000), json!(24200), json!("muse-spark-1.3"))
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_turn_names_its_session_keeps_secrets_off_argv_and_reads_the_prompt_from_a_file() {
        let dir = temp("fake-muse");
        // Records its argv, its environment and the prompt file's text, then answers like `--provider echo`.
        let cmd = script(
            &dir,
            "muse",
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$OUT/argv\"\nenv > \"$OUT/env\"\nwhile [ $# -gt 1 ]; do [ \"$1\" = --prompt-file ] && cat \"$2\" > \"$OUT/prompt\"; shift; done\n\
             echo '{\"payload_type\":\"run.terminal.completed\",\"payload\":{\"terminal\":\"completed\",\"text\":\"done\"}}'\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new("assistant", vec![cmd], None, dir.join("state"), tx);
        host.start();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            model: Some("muse-spark-1.3".into()),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HOME", "/home/x"),
            ("HUB_API_URL", "https://hub.test"),
            ("HUB_TOKEN", "tok-secret"),
            ("HUB_BOT", "assistant"),
            ("LINEAR_API_KEY", "lin-secret"),
            ("OUT", &dir.display().to_string()),
        ] {
            settings.env.insert(k.into(), v.into());
        }
        settings.mcp_servers = vec![
            json!({"name": "linear", "service": "linear", "url": "https://mcp.linear.app/mcp", "transport": "http",
                                           "env": "LINEAR_API_KEY", "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}", "X-Key": "${LINEAR_API_KEY}"}}),
        ];
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "Say hi", None).unwrap();
        let got = until_idle(&mut rx, 10).await;
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "completed"),
            "{got:?}"
        );
        let argv: Vec<String> = std::fs::read_to_string(dir.join("argv"))
            .unwrap()
            .lines()
            .map(String::from)
            .collect();
        let after = |flag: &str| argv[argv.iter().position(|a| a == flag).unwrap() + 1].clone();
        assert_eq!(&argv[..2], &["exec", "--json"]);
        assert_eq!(after("--session-id"), thread);
        assert_eq!(after("--model"), "muse-spark-1.3");
        assert_eq!(after("--reasoning-effort"), "medium");
        assert_eq!(
            std::fs::read_to_string(dir.join("prompt")).unwrap(),
            "Say hi"
        );
        assert!(
            !argv
                .iter()
                .any(|a| a.contains("Say hi") || a.contains("secret")),
            "{argv:?}"
        );
        let overrides: Vec<&String> = argv
            .iter()
            .filter(|a| a.starts_with("mcp_servers."))
            .collect();
        let hub: Value =
            serde_json::from_str(overrides[0].strip_prefix("mcp_servers.tico=").unwrap()).unwrap();
        assert_eq!(hub["transport"], "stdio");
        assert_eq!(hub["env"]["HUB_TOKEN"], "${HUB_TOKEN}");
        let linear: Value =
            serde_json::from_str(overrides[1].strip_prefix("mcp_servers.linear=").unwrap())
                .unwrap();
        assert_eq!(
            linear,
            json!({"transport": "streamable_http", "url": "https://mcp.linear.app/mcp",
                                  "headers": {"Authorization": "${TICO_MCP_1}", "X-Key": "${LINEAR_API_KEY}"}})
        );
        let env = std::fs::read_to_string(dir.join("env")).unwrap();
        assert!(env.lines().any(|l| l == "TICO_MCP_1=Bearer lin-secret"));
        assert!(env.lines().any(|l| l == "MUSE_NO_AUTO_UPDATE=1"));
        assert!(
            env.lines().any(|l| l == "TBH_CREDENTIAL_BACKEND=file"),
            "a turn must never fall back to the shared Keychain"
        );
        // A restarted runner resumes the same session by its id.
        assert_eq!(host.resume_thread(&thread, &settings), thread);
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A hub that cannot start must not fail the run, as T3 Code marks its own server: Muse's default for a session's
    /// MCP server is required, and a required one that fails to start ends the run with "Required MCP server `tico`
    /// failed during startup". `mode` goes only to a Muse whose version line says it takes it, because an unknown key
    /// refuses the run.
    #[tokio::test]
    async fn the_hub_server_is_optional_only_on_a_muse_known_to_take_the_mode() {
        let dir = temp("muse-optional");
        let cmd = dir.join("muse").display().to_string();
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new("assistant", vec![cmd.clone()], None, dir.join("state"), tx);
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        for (k, v) in [
            ("HUB_API_URL", "https://hub.test"),
            ("HUB_TOKEN", "tok-secret"),
            ("HUB_BOT", "assistant"),
        ] {
            settings.env.insert(k.into(), v.into());
        }
        settings.mcp_servers =
            vec![json!({"name": "linear", "url": "https://mcp.acme.example/mcp"})];
        let servers = |host: &MuseCodeHost| -> (Value, Value) {
            let argv = host.argv("t", &settings, Path::new("prompt"), None);
            let server = |name: &str| {
                let prefix = format!("mcp_servers.{name}=");
                let arg = argv.iter().find_map(|a| a.strip_prefix(&prefix)).unwrap();
                serde_json::from_str::<Value>(arg).unwrap()
            };
            (
                server("tico")["mode"].clone(),
                server("linear")["mode"].clone(),
            )
        };
        assert_eq!(
            servers(&host),
            (Value::Null, Value::Null),
            "a version not read yet keeps the default"
        );
        note_version(&[cmd.clone()], "Muse Code 1.4.20 (1.4.20-R9000.1)");
        assert_eq!(
            servers(&host),
            (Value::Null, Value::Null),
            "older than the first release seen to take it"
        );
        note_version(&[cmd.clone()], "npx 11.2.0");
        assert_eq!(
            servers(&host),
            (Value::Null, Value::Null),
            "a wrapper's own number decides nothing"
        );
        note_version(&[cmd.clone()], "Muse Code 1.4.25 (1.4.25-R9361.1)");
        assert_eq!(
            servers(&host),
            (json!("optional"), Value::Null),
            "the hub is optional; a bot's own server stays as its owner set it up"
        );
        // A probe that read nothing (it failed, timed out, or the file at this path is now an older Muse that
        // answers nothing) cannot vouch for the mode any more: the run goes back to the default until a probe reads
        // a release that takes it again.
        note_version(&[cmd.clone()], "");
        assert_eq!(
            servers(&host),
            (Value::Null, Value::Null),
            "a failed probe after a supported one keeps the default"
        );
        note_version(&[cmd.clone()], "Muse Code 1.4.25 (1.4.25-R9361.1)");
        assert_eq!(
            servers(&host).0,
            json!("optional"),
            "a later probe that reads a supported release turns it back on"
        );
        // The readiness probe notes the version under the command every Muse turn starts with.
        let exe = crate::harness_tools::executable_for("musecode");
        crate::hosts::note_version("musecode", "Muse Code 1.4.26 (1.4.26-R9400.1)", None).await;
        let (tx, _rx) = mpsc::unbounded_channel();
        let runner_host = MuseCodeHost::new("assistant", vec![exe], None, dir.join("state"), tx);
        assert_eq!(servers(&runner_host).0, json!("optional"));
    }

    #[tokio::test]
    async fn an_interrupted_turn_is_interrupted_not_failed() {
        let dir = temp("fake-muse");
        let cmd = script(&dir, "muse", "#!/bin/sh\necho '{\"payload_type\":\"run.output.delta\",\"payload\":{\"text\":\"Working\"}}'\nexec sleep 30\n");
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new("assistant", vec![cmd], None, dir.join("state"), tx);
        host.start();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let turn = host.start_turn(&thread, "x", None).unwrap();
        while let Some(ev) = rx.recv().await {
            if ev["kind"] == "delta" {
                break;
            }
        }
        host.interrupt(&thread, &turn);
        let got = until_idle(&mut rx, 15).await;
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "interrupted"),
            "{got:?}"
        );
        assert!(!got.iter().any(|e| e["kind"] == "turn_failed"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A quota failure whose process (and a child holding its stdout) stays up still settles the turn as a limit
    /// failure, so the attempt ends, the quota hold is kept and nothing is retried on its own.
    #[tokio::test]
    async fn a_terminal_failure_settles_the_turn_while_the_process_stays_up() {
        let dir = temp("fake-muse");
        let limit = crate::hosts::fixtures::dir("musecode").join("limit.jsonl");
        let cmd = script(
            &dir,
            "muse",
            "#!/bin/sh\ncat \"$FIXTURE\"\nsleep 20 &\nexec sleep 30\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new("assistant", vec![cmd], None, dir.join("state"), tx);
        host.start();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        settings
            .env
            .insert("FIXTURE".into(), limit.display().to_string());
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "x", None).unwrap();
        let got = until_idle(&mut rx, 15).await;
        let failed: Vec<&Value> = got.iter().filter(|e| e["kind"] == "turn_failed").collect();
        assert_eq!(failed.len(), 1, "{got:?}");
        assert_eq!(failed[0]["limit"], true);
        assert_eq!(
            failed[0]["error"],
            "provider error: rate limit exceeded (status 429)"
        );
        assert!(failed[0].get("auth_retry").is_none());
        assert!(
            got.last()
                .is_some_and(|e| e["kind"] == "status" && e["state"] == "idle"),
            "{got:?}"
        );
        assert!(host.inner().turn.is_none() && host.inner().stopper.is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn flags_usage_and_sign_in_follow_the_python_host() {
        assert_eq!(model_for(None), "muse-spark-1.3");
        assert_eq!(model_for(Some("default")), "muse-spark-1.3");
        assert_eq!(model_for(Some("muse-next")), "muse-next");
        assert_eq!(effort_for(Some("MAX")), "max");
        assert_eq!(effort_for(Some("turbo")), "medium");
        let u = json!({"usage": {"inputTokens": 100, "outputTokens": 7, "cacheReadTokens": 40,
                                 "cumulative": {"inputTokens": 900, "outputTokens": 70}}, "other": {"input_tokens": "3", "output_tokens": 1}});
        assert_eq!(usage_of(&u), Some((103, 40, 8)));
        assert_eq!(usage_of(&json!({"text": "x"})), None);
        let mut env = Env::new();
        env.insert("HOME".into(), "/home/x".into());
        assert_eq!(
            auth_file(&env),
            PathBuf::from("/home/x/.config/muse/auth.json")
        );
        env.insert("XDG_CONFIG_HOME".into(), "/cfg".into());
        assert_eq!(auth_file(&env), PathBuf::from("/cfg/muse/auth.json"));
        assert!(crate::hosts::is_auth_rejected(
            "invalid run configuration: missing Meta credentials"
        ));
        // A config folder the runner cannot read is "could not be checked", not "signed out".
        use std::os::unix::fs::PermissionsExt;
        let dir = temp("muse-auth");
        assert_eq!(signed_in(&dir.join("auth.json")), Some(false));
        std::fs::write(dir.join("auth.json"), "malformed").unwrap();
        assert_eq!(signed_in(&dir.join("auth.json")), None);
        std::fs::write(
            dir.join("auth.json"),
            r#"{"schema_version":1,"providers":{}}"#,
        )
        .unwrap();
        assert_eq!(signed_in(&dir.join("auth.json")), Some(false));
        std::fs::write(
            dir.join("auth.json"),
            r#"{"schema_version":1,"providers":{"meta":{"api_key":"fixture"}}}"#,
        )
        .unwrap();
        assert_eq!(signed_in(&dir.join("auth.json")), Some(true));
        // Field names as Muse 1.4.9 writes them: the file backend's inline login, the Keychain backend's pointer.
        let keychain = r#"{"schema_version":2,"providers":{"meta":{"storage":"keychain","subs_active":true}}}"#;
        for (store, expected) in [
            (r#"{"schema_version":2,"providers":{}}"#, Some(false)),
            (r#"{"schema_version":3,"providers":{}}"#, None),
            (
                r#"{"schema_version":1,"providers":{"meta":{}}}"#,
                Some(false),
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":null}}"#,
                Some(false),
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":{"mechanism":"oauth","access_token":"t","obtained_via":"device_code"}}}"#,
                Some(true),
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":{"storage":"file","api_key":"k"}}}"#,
                Some(true),
            ),
            (keychain, None),
            (
                r#"{"schema_version":1,"providers":{"meta":{"storage":"keychain"}}}"#,
                None,
            ),
            (
                r#"{"schema_version":2,"providers":{"meta":{"api_key":"k"}}}"#,
                None,
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":{"subs_active":true,"user_email":"a@acme.example"}}}"#,
                None,
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":{"api_key":" "}}}"#,
                None,
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":{"mechanism":"other","access_token":"t"}}}"#,
                None,
            ),
            (
                r#"{"schema_version":1,"providers":{"meta":{"storage":"vault","api_key":"k"}}}"#,
                None,
            ),
        ] {
            std::fs::write(dir.join("auth.json"), store).unwrap();
            assert_eq!(signed_in(&dir.join("auth.json")), expected, "{store}");
            assert_eq!(
                store_problem(&dir.join("auth.json")).is_some(),
                store.contains(r#""storage":"keychain""#),
                "{store}"
            );
        }
        std::fs::write(dir.join("auth.json"), " ".repeat(65537)).unwrap();
        assert_eq!(signed_in(&dir.join("auth.json")), None);
        std::fs::rename(dir.join("auth.json"), dir.join("target.json")).unwrap();
        std::os::unix::fs::symlink(dir.join("target.json"), dir.join("auth.json")).unwrap();
        assert_eq!(signed_in(&dir.join("auth.json")), None);
        std::fs::remove_file(dir.join("auth.json")).unwrap();
        std::fs::write(
            dir.join("auth.json"),
            r#"{"schema_version":1,"providers":{}}"#,
        )
        .unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o000)).unwrap();
        let locked = signed_in(&dir.join("auth.json"));
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        std::fs::remove_dir_all(&dir).unwrap();
        if unsafe { libc::geteuid() } != 0 {
            assert_eq!(locked, None);
        }
    }

    #[test]
    fn a_pipe_swapped_in_for_auth_cannot_stall_the_reader() {
        let dir = temp("muse-auth-pipe");
        let path = dir.join("auth.json");
        let cpath = std::ffi::CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(cpath.as_ptr(), 0o600) }, 0);
        let start = std::time::Instant::now();
        assert_eq!(read_auth(&path, Duration::from_millis(100)), None);
        assert!(start.elapsed() < Duration::from_secs(5));
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// The installed CLI on its offline echo provider, two turns on one thread with the hub MCP server (optional from
    /// 1.4.25): both land
    /// in one session. `MUSE_BIN=/path/to/muse cargo test real_muse -- --ignored` (needs no account).
    #[tokio::test]
    #[ignore]
    async fn real_muse_two_turns_share_one_session() {
        let Ok(bin) = std::env::var("MUSE_BIN") else {
            return;
        };
        let dir = temp("real-muse");
        std::fs::create_dir_all(dir.join("repo")).unwrap();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::new(
            "assistant",
            vec![bin.clone()],
            Some("echo".into()),
            dir.join("state"),
            tx,
        );
        host.start();
        let mut settings = Settings {
            cwd: dir.join("repo").display().to_string(),
            ..Default::default()
        };
        settings.env = std::env::vars().collect();
        settings
            .env
            .insert("HUB_API_URL".into(), "http://127.0.0.1:9".into());
        settings.env.insert("HUB_TOKEN".into(), "tok-test".into());
        settings.env.insert("HUB_BOT".into(), "assistant".into());
        // As the readiness probe would: a Muse that takes it runs the hub as an optional server.
        let version = std::process::Command::new(&bin)
            .arg("--version")
            .output()
            .unwrap();
        note_version(&[bin.clone()], &String::from_utf8_lossy(&version.stdout));
        let thread = host.start_thread(&settings);
        for text in ["first", "second"] {
            host.start_turn(&thread, text, None).unwrap();
            let got = until_idle(&mut rx, 120).await;
            let messages: Vec<&Value> = got
                .iter()
                .filter(|e| e["kind"] == "message")
                .map(|e| &e["text"])
                .collect();
            assert_eq!(messages, vec![&json!(format!("echo: {text}"))], "{got:?}");
        }
        println!("session {thread}");
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn turns_run_on_ticos_own_muse_folder_with_no_settings_mcp_servers() {
        let dir = temp("muse-config");
        let home = dir.join("config");
        assert_eq!(prepare_config(&home).unwrap(), home.join("muse"));
        let settings = home.join("muse").join("settings.json");
        std::fs::write(&settings, r#"{"schema_version": 1, "theme": "dark", "mcpServers": {"mine": {}}, "mcp_servers": {}}"#).unwrap();
        prepare_config(&home).unwrap();
        let kept: Value =
            serde_json::from_str(&std::fs::read_to_string(&settings).unwrap()).unwrap();
        assert_eq!(kept, json!({"schema_version": 1, "theme": "dark"}));
        std::fs::write(&settings, "not json").unwrap();
        prepare_config(&home).unwrap();
        assert_eq!(
            serde_json::from_str::<Value>(&std::fs::read_to_string(&settings).unwrap()).unwrap(),
            json!({"schema_version": 1})
        );
        let (tx, _rx) = mpsc::unbounded_channel();
        let data = dir.join("data");
        let host = MuseCodeHost::on_config(
            "assistant",
            vec!["muse".into()],
            None,
            dir.join("state"),
            (home.clone(), data.clone()),
            tx,
        );
        let mut s = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        s.env
            .insert("XDG_CONFIG_HOME".into(), "/operator/.config".into());
        s.env
            .insert("XDG_DATA_HOME".into(), "/operator/.local/share".into());
        assert_eq!(host.env(&s)["XDG_CONFIG_HOME"], home.display().to_string());
        assert_eq!(host.env(&s)["XDG_DATA_HOME"], data.display().to_string());
        let _ = std::fs::remove_dir_all(dir);
    }
    /// Sessions (and their locks) go to a folder of Tico's own per login: the runner's beside its config home, a
    /// subscription profile's in that profile's Muse home, so two profiles never share one.
    #[test]
    fn each_login_keeps_its_sessions_in_its_own_data_folder() {
        use crate::profiles::Profile;
        let dir = temp("muse-data");
        let (a, b) = (
            Profile::new("a", &dir.join("a").display().to_string(), false),
            Profile::new("b", &dir.join("b").display().to_string(), false),
        );
        assert_eq!(
            data_home(Some(&a)),
            config_home(None).with_file_name("profiles").join("a/data")
        );
        assert_ne!(data_home(Some(&a)), data_home(Some(&b)));
        assert_eq!(
            data_home(Some(&Profile::new("mine", "~", true))),
            data_home(None)
        ); // the operator's own logins
        assert_eq!(data_home(None).parent(), config_home(None).parent());
        assert_ne!(data_home(None), config_home(None));
        // Never inside a folder that is handed to the bot user whole: a config home or the profile's own folder.
        for (p, home) in [
            (Some(&a), &dir.join("a")),
            (Some(&b), &dir.join("b")),
            (None, &config_home(None)),
        ] {
            assert!(
                !data_home(p).starts_with(home) && !data_home(p).starts_with(config_home(p)),
                "{p:?}"
            );
        }
        let mut env = Env::new();
        assert!(crate::hosts::use_own_config_home(
            "musecode",
            Some(&b),
            &mut env
        ));
        assert_eq!(
            env["XDG_DATA_HOME"],
            data_home(Some(&b)).display().to_string()
        );
        let _ = std::fs::remove_dir_all(dir);
    }

    /// A data folder made 0700 for the bot user; one already there that the turn's user cannot write fails the turn
    /// (and readiness) naming that folder, before Muse can fail on its session lock.
    #[tokio::test]
    async fn a_data_folder_the_turn_cannot_write_is_named_not_a_lock_failure() {
        use std::os::unix::fs::PermissionsExt;
        let dir = temp("muse-data");
        let data = dir.join("data");
        assert_eq!(data_problem(&data), None);
        prepare_data(&data).unwrap();
        assert_eq!(
            std::fs::metadata(&data).unwrap().permissions().mode() & 0o777,
            0o700
        );
        std::os::unix::fs::symlink(&data, dir.join("link")).unwrap();
        assert!(prepare_data(&dir.join("link"))
            .unwrap_err()
            .to_string()
            .contains("not a plain folder"));
        let sessions = data.join("muse/sessions");
        std::fs::create_dir_all(&sessions).unwrap();
        std::fs::set_permissions(&sessions, std::fs::Permissions::from_mode(0o555)).unwrap();
        let cmd = script(&dir, "muse", "#!/bin/sh\ntouch \"$OUT\"\n");
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = MuseCodeHost::on_config(
            "assistant",
            vec![cmd],
            None,
            dir.join("state"),
            (dir.join("config"), data.clone()),
            tx,
        );
        host.start();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        settings
            .env
            .insert("OUT".into(), dir.join("ran").display().to_string());
        let thread = host.start_thread(&settings);
        let started = host.start_turn(&thread, "x", None);
        let problem = data_problem(&data);
        std::fs::set_permissions(&sessions, std::fs::Permissions::from_mode(0o755)).unwrap();
        if unsafe { libc::geteuid() } != 0 {
            let error = started.unwrap_err().to_string();
            assert!(
                error.contains(&sessions.display().to_string()) && error.contains("can't write"),
                "{error}"
            );
            assert_eq!(problem.as_deref(), Some(error.as_str()));
            assert!(!dir.join("ran").exists(), "muse never started");
            // Refused before the config home was prepared, so nothing was handed to the bot user first.
            assert!(
                !dir.join("config").exists(),
                "config home prepared before the data check"
            );
            assert_eq!(crate::hosts::data_problem("claude", None), None);
        }
        let _ = std::fs::remove_dir_all(dir);
    }

    /// Under isolation the supervisor's own access check would pass (DAC_OVERRIDE): a folder there that another
    /// user owns, like the ~/.local/share/muse pre-isolation turns left, is judged by the turn's uid and named.
    #[test]
    fn under_isolation_a_data_folder_another_user_owns_is_named() {
        if !super::super::isolationtests::child(
            "hosts::musecode::tests::under_isolation_a_data_folder_another_user_owns_is_named",
        ) {
            return;
        }
        use std::os::unix::fs::PermissionsExt;
        let dir = temp("muse-data");
        let data = dir.join("data");
        std::fs::create_dir_all(data.join("muse/sessions")).unwrap();
        std::fs::set_permissions(&data, std::fs::Permissions::from_mode(0o700)).unwrap();
        let problem = data_problem(&data).expect("a folder the bot user does not own");
        assert!(problem.contains(&data.display().to_string()), "{problem}");
        assert!(prepare_data(&data)
            .unwrap_err()
            .to_string()
            .contains(&data.display().to_string()));
        let _ = std::fs::remove_dir_all(dir);
    }

    /// The data check follows the kernel for a turn's user with no supplementary groups: the owner's bits alone decide
    /// for the owner (even where group or others could write), then the group's, then the others'; and making an
    /// entry needs both write and search.
    #[test]
    fn the_data_check_follows_owner_then_group_then_other() {
        let (bot, other_group) = ((10003, 10002), (10003, 20000));
        for (mode, owner, user, writable) in [
            (0o700, (10003, 10002), bot, true),          // owner
            (0o077, (10003, 10002), bot, false), // owner precedence: group and others' bits don't count
            (0o500, (10003, 10002), bot, false), // owner, no write
            (0o600, (10003, 10002), bot, false), // owner, no search
            (0o770, (10002, 10002), bot, true),  // group
            (0o707, (10002, 10002), bot, false), // group precedence: others' bits don't count
            (0o750, (10002, 10002), bot, false), // group, no write (the pre-isolation ~/.local/share/muse)
            (0o760, (10002, 10002), bot, false), // group, no search
            (0o777, (10002, 10002), other_group, true), // other
            (0o775, (10002, 10002), other_group, false), // other, no write
            (0o776, (10002, 10002), other_group, false), // other, no search
        ] {
            assert_eq!(
                can_write(mode, owner, user),
                writable,
                "{mode:o} owner {owner:?} user {user:?}"
            );
        }
    }
}
