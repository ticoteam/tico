//! The model CLIs a runner uses, installed and kept current by the runner itself.
//!
//! Manifests are runner-rs/harnesses/*.toml, read from the checkout (`crate::env::root()`), else the copies
//! built into this binary. Installs go into the runner's own tools directory, never system-wide:
//!
//!     <tools>/<id>/<uid>/     one complete install (an npm prefix, a venv, or a binary)
//!     <tools>/<id>/current    symlink to the install in use
//!     <tools>/bin/<exe>       symlink put at the END of PATH (the START on a cloud machine)
//!
//! A harness already on PATH is used as it is and never touched; a new version is staged beside the old one
//! (on a blocking worker) and switched in by `step` only when no running turn uses that host; a pinned
//! harness is never moved by the daily check. `harnesses.json` is the same file the Python runner keeps.
//!
//! A cloud machine (crate::cloud_machine) is the exception: Tico owns its disk and nobody else keeps a copy on PATH
//! current, so a wanted harness gets its own install here, which wins over PATH once it lands (`Harnesses::own`).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use regex::Regex;
use serde_json::{json, Map, Value};

use crate::client::Client;
use crate::config::Config;
use crate::util::{epoch_s, log, text_of};

const METHODS: &[&str] = &["npm", "pip", "script", "binary"];
const POLICIES: &[&str] = &["latest", "pinned"];
const AUTH_METHODS: &[&str] = &["device-code", "subscription", "api-key"];
const ACTIONS: &[&str] = &["update", "pin", "unpin"];
/// The adapters hosts/mod.rs has (a manifest's `host` must name one).
const HOSTS: &[&str] = &["antigravity", "claude", "codex", "pi", "fake"];
const VERSION_TIMEOUT_S: u64 = 60;
pub const CHECK_EVERY_S: f64 = 24.0 * 3600.0;
const RETRY_AFTER_S: f64 = 30.0 * 60.0;
/// A failed install is tried again this soon, doubling at each failure in a row up to RETRY_AFTER_S: npm can publish a
/// launcher minutes before the native package it needs (Codex 0.175.0, 0.177.3), and a computer with no copy of its
/// own has nothing to run until the complete release lands.
const INSTALL_RETRY_FIRST_S: f64 = 60.0;
const INSTALL_TIMEOUT_S: u64 = 900;
/// A daily update waits until no turn has used its host for this long: the 1-hour prompt cache of every session on it
/// has expired, so the new version's changed system prompt and tools cost nothing extra.
const COLD_AFTER_S: f64 = 3600.0;
/// ...or, when that moment never comes, at most this long; then it goes in at the next moment no turn runs.
const COLD_WAIT_MAX_S: f64 = 48.0 * 3600.0;
pub const POLL_S: f64 = 5.0;

const BUILT_IN: &[(&str, &str)] = &[
    (
        "claude-code.toml",
        include_str!("../harnesses/claude-code.toml"),
    ),
    ("codex.toml", include_str!("../harnesses/codex.toml")),
    ("pi.toml", include_str!("../harnesses/pi.toml")),
    (
        "antigravity.toml",
        include_str!("../harnesses/antigravity.toml"),
    ),
];

fn re(p: &str) -> Regex {
    Regex::new(p).unwrap()
}

#[derive(Clone, Debug)]
pub struct Login {
    pub command: Vec<String>,
    /// Preferred unified sign-in command (e.g. `agy login --no-browser` on agy 1.5.30+); falls back to `command` /
    /// `connect` when an older CLI rejects it before printing a link.
    pub unified: Vec<String>,
    pub terminal: bool,
    /// The CLI's own sign-out (`codex logout`), run by Sign out in Settings > Computers. Empty: not offered.
    pub logout: Vec<String>,
    /// The files under the runtime's home that hold its login, which Switch account moves into place once the new
    /// sign-in has finished on the side.
    pub files: Vec<String>,
    /// Files copied from the home into the switch's own home first, so the CLI's settings in them survive it.
    pub seed: Vec<String>,
    /// Platforms (runner::platform, e.g. "darwin") where the CLI keeps this login in the system keychain rather than in
    /// `files`: a switch cannot sign in on the side there, so it is not offered.
    pub keychain: Vec<String>,
    /// Connect (Settings > Providers): the command that signs a plan in for a company subscription. Empty: not offered.
    pub connect: Vec<String>,
    /// How Connect's result comes out: the command prints a token starting with this...
    pub connect_token: String,
    /// ...or leaves this file in a home of its own, so the computer's own login stays as it was.
    pub connect_file: String,
}

/// How readiness tells whether a CLI is signed in (`[capabilities.sign_in_status]`, docs/harnesses.md).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SignInStatus {
    /// none | command | json | file | bot-key
    pub check: String,
    pub args: Vec<String>,
    /// Lower-case texts in the command's output, any of which means signed in (none: any output of a command that
    /// worked), and text that overrides them.
    pub ready: Vec<String>,
    pub not_ready: String,
    /// The JSON field that is true when signed in, and the one naming the method.
    pub field: String,
    pub method_field: String,
    pub ready_detail: String,
    pub missing_detail: String,
    pub timeout_s: u64,
}

impl SignInStatus {
    /// What a "command" check's answer says: Some((signed in, how)), or None when it says neither. `ok` is a zero exit.
    /// The output of a key login shows part of the key, so none of it is in the answer.
    pub fn command_says(&self, ok: bool, output: &str) -> Option<(bool, String)> {
        let output = output.to_lowercase();
        // First: "not logged in" holds "logged in", and some CLIs exit nonzero for it.
        if !self.not_ready.is_empty() && output.contains(&self.not_ready) {
            return Some((false, String::new()));
        }
        if !ok || !(self.ready.is_empty() || self.ready.iter().any(|r| output.contains(r))) {
            return None;
        }
        let how = if output.contains("api key") {
            "Signed in with an API key".to_string()
        } else {
            self.ready_detail.clone()
        };
        Some((true, how))
    }
}

/// What Tico does differently for one CLI (`[capabilities]`). `Default` is every documented fallback, which is
/// also what a runtime with no manifest gets.
#[derive(Clone, Debug, PartialEq)]
pub struct Capabilities {
    pub terminal_login: Vec<String>,
    /// "" | computer | bot
    pub api_keys: String,
    pub api_key_login: Vec<String>,
    /// A command that asks the provider about the key in its environment, in a home with no login (Switch to API key).
    pub api_key_check: Vec<String>,
    pub api_key_in_turn: bool,
    pub subscription_marker: String,
    pub subscription_profiles: bool,
    pub profile_home: String,
    pub profile_dirs: Vec<String>,
    /// Variables the CLI reads ahead of `profile_home` (Claude Code: CLAUDE_CONFIG_DIR); a profile's environment drops them.
    pub profile_home_overrides: Vec<String>,
    /// "" | refresh | turns | manual
    pub weekly_usage: String,
    /// "" | status-json | app-server: where the signed-in account is read (crate::accounts)
    pub account: String,
    pub tool_events: bool,
    /// The host reports each skill its model uses (a `Skill` tool event with the name), so a bot with none provably
    /// used none. Read by the server's skill coverage (backend/skill_usage.py), not by the runner.
    #[allow(dead_code)]
    pub skill_events: bool,
    pub mcp_transports: Vec<String>,
    pub mcp_unsupported: String,
    pub resume_after_interrupt: bool,
    /// A running turn takes a new message (a steer); without it the message waits for the next turn.
    pub steer: bool,
    pub persistent_session: bool,
    pub voice_session: bool,
    pub goal_runs_across_turns: bool,
    pub serial_cold_start: bool,
    /// The CLI keeps no owner-only state shared across turns (a 0600 sign-in file in the bot's home), so a turn can
    /// run as a leased per-turn OS user (crate::turn_users) and still sign in. Without it the turn runs as `bot`.
    pub isolated_user: bool,
    pub compaction: bool,
    /// The harness compacts on its own default and takes no Compact at (Settings hides it). No built-in harness sets it now.
    pub own_compaction: bool,
    /// The harness says in its stream when it compacts a session, so a resumed turn can leave out what it holds.
    pub compaction_events: bool,
    pub resume_command: String,
    /// "" | host | command
    pub model_list: String,
    pub model_list_args: Vec<String>,
    /// "" | initialize: the runner reads the account's models from the CLI's stream-json `initialize` answer and
    /// reports them as readiness `listed_models` (hosts::claude::listed).
    pub model_report: String,
    pub readiness: bool,
    pub repo_permission_lint: bool,
    pub repo_commands: bool,
    pub sign_in_status: SignInStatus,
}

impl Default for Capabilities {
    fn default() -> Self {
        Capabilities {
            terminal_login: vec![],
            api_keys: String::new(),
            api_key_login: vec![],
            api_key_check: vec![],
            api_key_in_turn: false,
            subscription_marker: String::new(),
            subscription_profiles: false,
            profile_home: String::new(),
            profile_dirs: vec![],
            profile_home_overrides: vec![],
            weekly_usage: String::new(),
            account: String::new(),
            tool_events: false,
            skill_events: false,
            mcp_transports: vec![],
            mcp_unsupported: String::new(),
            resume_after_interrupt: true,
            steer: false,
            persistent_session: false,
            voice_session: false,
            goal_runs_across_turns: false,
            serial_cold_start: false,
            isolated_user: false,
            compaction: false,
            own_compaction: false,
            compaction_events: false,
            resume_command: String::new(),
            model_list: String::new(),
            model_list_args: vec![],
            model_report: String::new(),
            readiness: true,
            repo_permission_lint: false,
            repo_commands: false,
            sign_in_status: SignInStatus {
                check: "none".into(),
                ..Default::default()
            },
        }
    }
}

#[derive(Clone, Debug)]
pub struct Manifest {
    pub id: String,
    pub name: String,
    pub host: String,
    pub executable: String,
    pub catch_all: bool,
    pub install: toml::Table,
    pub version_args: Vec<String>,
    pub version_pattern: String,
    /// The oldest supported release and the known-broken ones (`[version] minimum`, `broken`; cli_compat.rs).
    pub compat: crate::cli_compat::Compat,
    pub policy: String,
    pub pin: String,
    pub api_key_env: Vec<String>,
    pub login: Option<Login>,
    /// What bot configs and the server call this harness (`claude` for claude-code.toml).
    pub runtime: String,
    pub capabilities: Capabilities,
    /// Variables every command the runner runs with this harness sets (version probes, logins), e.g. an
    /// auto-updater's off switch. Sorted by name.
    pub env: Vec<(String, String)>,
}

impl Manifest {
    pub fn method(&self) -> &str {
        self.install
            .get("method")
            .and_then(|v| v.as_str())
            .unwrap_or("")
    }

    fn get(&self, key: &str) -> String {
        self.install
            .get(key)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    }

    /// Whether the runner makes each copy it installs read-only (`install.read_only`): a CLI that would replace itself
    /// with a release the runner never checked cannot, and only the runner's own next install changes what runs.
    pub fn read_only(&self) -> bool {
        self.install
            .get("read_only")
            .and_then(toml::Value::as_bool)
            .unwrap_or(false)
    }

    /// Where the executable sits inside one install directory.
    pub fn bin_relative(&self) -> String {
        match self.method() {
            "npm" => format!("node_modules/.bin/{}", self.executable),
            "pip" => format!("venv/bin/{}", self.executable),
            "script" => self.get("bin"),
            _ => format!("bin/{}", self.executable),
        }
    }
}

fn strings(
    v: Option<&toml::Value>,
    field: &str,
    at: &str,
    pattern: Option<&Regex>,
    minimum: usize,
    default: &[&str],
) -> Result<Vec<String>, String> {
    let list: Vec<toml::Value> = match v {
        None => default
            .iter()
            .map(|s| toml::Value::String(s.to_string()))
            .collect(),
        Some(toml::Value::Array(a)) => a.clone(),
        Some(_) => vec![toml::Value::Integer(0)],
    };
    let ok = list
        .iter()
        .all(|i| i.as_str().is_some_and(|s| !s.is_empty()))
        && list.len() >= minimum;
    if !ok {
        return Err(format!(
            "{at}: {field} must be a list of {}string",
            if minimum > 0 { "at least one " } else { "" }
        ));
    }
    let out: Vec<String> = list
        .iter()
        .map(|i| i.as_str().unwrap().to_string())
        .collect();
    if let Some(p) = pattern {
        if let Some(bad) = out.iter().find(|s| !full(p, s)) {
            return Err(format!("{at}: {field} has an invalid entry '{bad}'"));
        }
    }
    Ok(out)
}

fn full(p: &Regex, s: &str) -> bool {
    p.find(s)
        .is_some_and(|m| m.start() == 0 && m.end() == s.len())
}

fn table<'a>(
    data: &'a toml::Table,
    name: &str,
    at: &str,
) -> Result<std::borrow::Cow<'a, toml::Table>, String> {
    match data.get(name) {
        None => Ok(std::borrow::Cow::Owned(toml::Table::new())),
        Some(toml::Value::Table(t)) => Ok(std::borrow::Cow::Borrowed(t)),
        Some(_) => Err(format!("{at}: [{name}] must be a table")),
    }
}

fn groups(pattern: &str) -> Result<usize, String> {
    Regex::new(pattern)
        .map(|r| r.captures_len() - 1)
        .map_err(|e| e.to_string())
}

/// A validated Manifest from a parsed TOML document (harness_tools.parse).
pub fn parse(data: &toml::Table, source: &str) -> Result<Manifest, String> {
    let mut at = if source.is_empty() {
        "manifest".to_string()
    } else {
        source.to_string()
    };
    let known = [
        "id",
        "name",
        "host",
        "executable",
        "providers",
        "catch_all",
        "install",
        "version",
        "update",
        "auth",
        "login",
        "env",
        "runtime",
        "capabilities",
    ];
    let mut extra: Vec<&String> = data
        .keys()
        .filter(|k| !known.contains(&k.as_str()))
        .collect();
    if !extra.is_empty() {
        extra.sort();
        return Err(format!(
            "{at}: unknown field(s) {}",
            extra
                .iter()
                .map(|s| s.as_str())
                .collect::<Vec<_>>()
                .join(", ")
        ));
    }
    let name_re = re(r"^[a-z0-9][a-z0-9-]*$");
    let exe_re = re(r"^[A-Za-z0-9][A-Za-z0-9._-]*$");
    let env_re = re(r"^[A-Z][A-Z0-9_]*$");
    let ident = data
        .get("id")
        .and_then(|v| v.as_str())
        .filter(|s| name_re.is_match(s));
    let Some(ident) = ident else {
        return Err(format!(
            "{at}: id must be lowercase letters, digits and hyphens"
        ));
    };
    at = format!("{at} ({ident})");
    let name = data
        .get("name")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let Some(name) = name else {
        return Err(format!("{at}: name is required"));
    };
    let host = data.get("host").and_then(|v| v.as_str()).unwrap_or("");
    if !name_re.is_match(host) || !HOSTS.contains(&host) {
        return Err(format!(
            "{at}: host '{host}' is not an adapter in runner-rs/src/hosts/"
        ));
    }
    let executable = data
        .get("executable")
        .and_then(|v| v.as_str())
        .filter(|s| full(&exe_re, s));
    let Some(executable) = executable else {
        return Err(format!("{at}: executable must be a bare file name"));
    };
    let providers = strings(
        data.get("providers"),
        "providers",
        &at,
        Some(&re(r"^[a-z][a-z0-9-]*$")),
        1,
        &[],
    )?;
    if providers.iter().collect::<HashSet<_>>().len() != providers.len() {
        return Err(format!("{at}: providers lists one twice"));
    }
    // No `[install]`: the operator installs the CLI and the runner only finds it on PATH.
    let install = table(data, "install", &at)?.into_owned();
    let s = |k: &str| install.get(k).and_then(|v| v.as_str());
    let method = s("method").unwrap_or("");
    if !(install.is_empty() || METHODS.contains(&method)) {
        return Err(format!(
            "{at}: install.method must be one of {}",
            METHODS.join(", ")
        ));
    }
    if install.get("read_only").is_some_and(|v| !v.is_bool()) {
        return Err(format!("{at}: install.read_only is true or false"));
    }
    let https = |k: &str| s(k).is_some_and(|u| u.starts_with("https://"));
    match method {
        "npm" | "pip" => {
            if !s("package").is_some_and(|p| {
                full(
                    &re(r"^(@[a-z0-9][a-z0-9._-]*/)?[A-Za-z0-9][A-Za-z0-9._-]*$"),
                    p,
                )
            }) {
                return Err(format!("{at}: install.package must be a package name"));
            }
        }
        "script" => {
            if !https("url") {
                return Err(format!("{at}: install.url must be an https URL"));
            }
            if !s("prefix_env").is_some_and(|p| full(&env_re, p)) {
                return Err(format!("{at}: install.prefix_env names the variable that tells the script where to install"));
            }
            let bin = s("bin").unwrap_or("");
            if bin.is_empty()
                || bin.starts_with('/')
                || Path::new(bin).components().any(|c| c.as_os_str() == "..")
            {
                return Err(format!(
                    "{at}: install.bin is the executable's path inside the install directory"
                ));
            }
            if !["sh", "bash"].contains(&s("shell").unwrap_or("sh")) {
                return Err(format!("{at}: install.shell is sh or bash"));
            }
            strings(
                install.get("requires"),
                "install.requires",
                &at,
                Some(&exe_re),
                0,
                &[],
            )?;
        }
        "binary" => {
            if !https("url") {
                return Err(format!("{at}: install.url must be an https URL (with {{os}} and {{arch}} for the platform)"));
            }
            let hex = re(r"^[0-9a-f]{64}$");
            let ok = install
                .get("sha256")
                .and_then(|v| v.as_table())
                .is_some_and(|t| {
                    !t.is_empty()
                        && t.values()
                            .all(|v| v.as_str().is_some_and(|x| hex.is_match(x)))
                });
            if !ok {
                return Err(format!(
                    "{at}: a binary download needs install.sha256 per platform (for example linux-arm64), each a sha256 hex digest"
                ));
            }
        }
        _ => {}
    }
    if install.contains_key("latest_url") {
        if !https("latest_url") {
            return Err(format!("{at}: install.latest_url must be an https URL"));
        }
        match s("latest_pattern").map(groups) {
            Some(Ok(1)) => {}
            Some(Err(e)) => {
                return Err(format!(
                    "{at}: install.latest_pattern is not a regular expression ({e})"
                ))
            }
            _ => {
                return Err(format!(
                    "{at}: install.latest_pattern needs exactly one capture group"
                ))
            }
        }
    }
    let version = table(data, "version", &at)?;
    let version_args = strings(
        version.get("args"),
        "version.args",
        &at,
        None,
        0,
        &["--version"],
    )?;
    let pattern = version
        .get("pattern")
        .and_then(|v| v.as_str())
        .unwrap_or(r"(\d+\.\d+\.\d+)")
        .to_string();
    match groups(&pattern) {
        Ok(1) => {}
        Ok(_) => {
            return Err(format!(
                "{at}: version.pattern needs exactly one capture group"
            ))
        }
        Err(e) => {
            return Err(format!(
                "{at}: version.pattern is not a regular expression ({e})"
            ))
        }
    }
    let minimum = match version.get("minimum") {
        None => String::new(),
        Some(toml::Value::String(s)) => s.clone(),
        Some(_) => return Err(format!("{at}: version.minimum must be a version")),
    };
    let broken = strings(version.get("broken"), "version.broken", &at, None, 0, &[])?;
    let compat = crate::cli_compat::Compat::parse(&minimum, &broken)
        .map_err(|e| format!("{at}: version.minimum or version.broken: {e}"))?;
    let update = table(data, "update", &at)?;
    let policy = update
        .get("policy")
        .and_then(|v| v.as_str())
        .unwrap_or("latest")
        .to_string();
    let pin = match update.get("pin") {
        Some(toml::Value::String(s)) => s.clone(),
        Some(toml::Value::Integer(i)) if *i != 0 => i.to_string(),
        Some(toml::Value::Float(f)) if *f != 0.0 => f.to_string(),
        _ => String::new(),
    };
    if !POLICIES.contains(&policy.as_str()) {
        return Err(format!("{at}: update.policy must be latest or pinned"));
    }
    if policy == "pinned" && !full(&re(r"^[0-9][0-9A-Za-z.+_-]*$"), &pin) {
        return Err(format!(
            "{at}: a pinned harness needs update.pin, a version"
        ));
    }
    let auth = table(data, "auth", &at)?;
    let methods = strings(auth.get("methods"), "auth.methods", &at, None, 0, &[])?;
    if methods.iter().any(|m| !AUTH_METHODS.contains(&m.as_str())) {
        return Err(format!(
            "{at}: auth.methods are {}",
            AUTH_METHODS.join(", ")
        ));
    }
    let keys = strings(
        auth.get("api_key_env"),
        "auth.api_key_env",
        &at,
        Some(&env_re),
        0,
        &[],
    )?;
    if methods.iter().any(|m| m == "api-key") && keys.is_empty() {
        return Err(format!("{at}: api-key sign-in needs auth.api_key_env"));
    }
    let login = if data.contains_key("login") {
        let raw = table(data, "login", &at)?;
        let command = strings(raw.get("command"), "login.command", &at, None, 1, &[])?;
        if !methods
            .iter()
            .any(|m| m == "device-code" || m == "subscription")
        {
            return Err(format!(
                "{at}: login is for device-code or subscription sign-in"
            ));
        }
        let flag = |k: &str| raw.get(k).and_then(|v| v.as_bool()).unwrap_or(false);
        let unified = strings(raw.get("unified"), "login.unified", &at, None, 0, &[])?;
        let logout = strings(raw.get("logout"), "login.logout", &at, None, 0, &[])?;
        // Paths inside the runtime's home: never absolute (a leading / leaves an empty part), never climbing out of it.
        let inside = |k: &str| -> Result<Vec<String>, String> {
            let paths = strings(raw.get(k), &format!("login.{k}"), &at, None, 0, &[])?;
            match paths
                .iter()
                .find(|p| p.split('/').any(|part| part == ".." || part.is_empty()))
            {
                Some(bad) => Err(format!(
                    "{at}: login.{k} names a path inside the runtime's home, not {bad:?}"
                )),
                None => Ok(paths),
            }
        };
        let (files, seed) = (inside("files")?, inside("seed")?);
        if !logout.is_empty() && files.is_empty() {
            return Err(format!(
                "{at}: login.logout needs login.files, the files a Switch account moves into place"
            ));
        }
        if let Some(extra) = seed.iter().find(|p| !files.contains(p)) {
            return Err(format!(
                "{at}: login.seed {extra:?} is not one of login.files"
            ));
        }
        let keychain = strings(raw.get("keychain"), "login.keychain", &at, None, 0, &[])?;
        let connect = strings(raw.get("connect"), "login.connect", &at, None, 0, &[])?;
        let word = |k: &str| {
            raw.get(k)
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string()
        };
        let (connect_token, connect_file) = (word("connect_token"), word("connect_file"));
        if !connect.is_empty() && connect_token.is_empty() == connect_file.is_empty() {
            return Err(format!(
                "{at}: login.connect needs one of login.connect_token and login.connect_file"
            ));
        }
        if !connect_file.is_empty() && !files.contains(&connect_file) {
            return Err(format!(
                "{at}: login.connect_file {connect_file:?} is not one of login.files"
            ));
        }
        Some(Login {
            command,
            unified,
            terminal: flag("terminal"),
            logout,
            files,
            seed,
            keychain,
            connect,
            connect_token,
            connect_file,
        })
    } else if methods.iter().any(|m| m == "device-code") {
        return Err(format!(
            "{at}: device-code sign-in needs a [login] command for the browser relay"
        ));
    } else {
        None
    };
    let mut env = vec![];
    for (k, v) in table(data, "env", &at)?.iter() {
        match v {
            toml::Value::String(v) if full(&env_re, k) => env.push((k.clone(), v.clone())),
            _ => return Err(format!("{at}: [env] maps variable names to strings")),
        }
    }
    env.sort();
    let runtime = match data.get("runtime") {
        None => host.to_string(),
        Some(toml::Value::String(r)) if name_re.is_match(r) => r.clone(),
        Some(_) => {
            return Err(format!(
                "{at}: runtime must be lowercase letters, digits and hyphens"
            ))
        }
    };
    let capabilities = parse_capabilities(data.get("capabilities"), &at)?;
    Ok(Manifest {
        id: ident.into(),
        name: name.into(),
        host: host.into(),
        executable: executable.into(),
        catch_all: data
            .get("catch_all")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        install,
        version_args,
        version_pattern: pattern,
        compat,
        policy,
        pin,
        api_key_env: keys,
        login,
        runtime,
        capabilities,
        env,
    })
}

/// A `[capabilities]` table: every key known and of its type (clients/harness_manifests.py FIELDS), absent keys at
/// their fallback.
fn parse_capabilities(raw: Option<&toml::Value>, at: &str) -> Result<Capabilities, String> {
    let mut c = Capabilities::default();
    let Some(raw) = raw else { return Ok(c) };
    let Some(raw) = raw.as_table() else {
        return Err(format!("{at}: [capabilities] must be a table"));
    };
    let bad = |k: &str, kind: &str| format!("{at}: capabilities.{k} must be a {kind}");
    let text = |k: &str, v: &toml::Value| v.as_str().map(String::from).ok_or_else(|| bad(k, "str"));
    let flag = |k: &str, v: &toml::Value| v.as_bool().ok_or_else(|| bad(k, "bool"));
    let list = |k: &str, v: &toml::Value| {
        strings(Some(v), &format!("capabilities.{k}"), at, None, 0, &[]).map_err(|_| bad(k, "list"))
    };
    let choice = |k: &str, v: &toml::Value, choices: &[&str]| -> Result<String, String> {
        let s = text(k, v)?;
        if s.is_empty() || choices.contains(&s.as_str()) {
            Ok(s)
        } else {
            Err(format!(
                "{at}: capabilities.{k} is one of {}",
                choices.join(", ")
            ))
        }
    };
    for (k, v) in raw {
        match k.as_str() {
            "terminal_login" => c.terminal_login = list(k, v)?,
            "api_keys" => c.api_keys = choice(k, v, &["computer", "bot"])?,
            "api_key_login" => c.api_key_login = list(k, v)?,
            "api_key_check" => c.api_key_check = list(k, v)?,
            "api_key_in_turn" => c.api_key_in_turn = flag(k, v)?,
            "subscription_marker" => c.subscription_marker = text(k, v)?,
            "subscription_profiles" => c.subscription_profiles = flag(k, v)?,
            "profile_home" => c.profile_home = text(k, v)?,
            "profile_dirs" => c.profile_dirs = list(k, v)?,
            "profile_home_overrides" => c.profile_home_overrides = list(k, v)?,
            "weekly_usage" => c.weekly_usage = choice(k, v, &["refresh", "turns", "manual"])?,
            "account" => c.account = choice(k, v, &["status-json", "app-server"])?,
            "tool_events" => c.tool_events = flag(k, v)?,
            "skill_events" => c.skill_events = flag(k, v)?,
            "mcp_transports" => {
                c.mcp_transports = list(k, v)?;
                if c.mcp_transports.iter().any(|t| t != "http" && t != "sse") {
                    return Err(format!(
                        "{at}: capabilities.mcp_transports are http and sse"
                    ));
                }
            }
            "mcp_unsupported" => c.mcp_unsupported = text(k, v)?,
            "resume_after_interrupt" => c.resume_after_interrupt = flag(k, v)?,
            "steer" => c.steer = flag(k, v)?,
            "persistent_session" => c.persistent_session = flag(k, v)?,
            "voice_session" => c.voice_session = flag(k, v)?,
            "voice_session_runner" => {
                // The hub uses this to place a resident job only on runners that support it.
                text(k, v)?;
            }
            "goal_runs_across_turns" => c.goal_runs_across_turns = flag(k, v)?,
            "serial_cold_start" => c.serial_cold_start = flag(k, v)?,
            // Retired with the one-turn-per-login queue; a manifest from an older checkout may still name it.
            "one_turn_per_login" => {
                flag(k, v)?;
            }
            "isolated_user" => c.isolated_user = flag(k, v)?,
            "compaction" => c.compaction = flag(k, v)?,
            "own_compaction" => c.own_compaction = flag(k, v)?,
            "compaction_events" => c.compaction_events = flag(k, v)?,
            "resume_command" => c.resume_command = text(k, v)?,
            "model_list" => c.model_list = choice(k, v, &["host", "command"])?,
            "model_list_args" => c.model_list_args = list(k, v)?,
            "model_report" => c.model_report = choice(k, v, &["initialize"])?,
            "readiness" => c.readiness = flag(k, v)?,
            "repo_permission_lint" => c.repo_permission_lint = flag(k, v)?,
            "repo_commands" => c.repo_commands = flag(k, v)?,
            "sign_in_status" => c.sign_in_status = sign_in_status(v, at)?,
            other => return Err(format!("{at}: unknown capability {other}")),
        }
    }
    Ok(c)
}

fn sign_in_status(v: &toml::Value, at: &str) -> Result<SignInStatus, String> {
    let Some(t) = v.as_table() else {
        return Err(format!("{at}: capabilities.sign_in_status must be a dict"));
    };
    let mut s = SignInStatus {
        check: "none".into(),
        ..Default::default()
    };
    for (k, v) in t {
        let text = || {
            v.as_str()
                .map(String::from)
                .ok_or_else(|| format!("{at}: capabilities.sign_in_status.{k} must be a string"))
        };
        match k.as_str() {
            "check" => s.check = text()?,
            "args" => {
                s.args = strings(
                    Some(v),
                    "capabilities.sign_in_status.args",
                    at,
                    None,
                    0,
                    &[],
                )?
            }
            "ready" => {
                s.ready = strings(
                    Some(v),
                    "capabilities.sign_in_status.ready",
                    at,
                    None,
                    1,
                    &[],
                )?
                .iter()
                .map(|r| r.to_lowercase())
                .collect()
            }
            "not_ready" => s.not_ready = text()?.to_lowercase(),
            "field" => s.field = text()?,
            "method_field" => s.method_field = text()?,
            "ready_detail" => s.ready_detail = text()?,
            "missing_detail" => s.missing_detail = text()?,
            "timeout_s" => {
                s.timeout_s = v.as_integer().filter(|n| *n > 0).ok_or_else(|| {
                    format!("{at}: capabilities.sign_in_status.timeout_s must be a positive number")
                })? as u64
            }
            other => return Err(format!("{at}: unknown sign_in_status field {other}")),
        }
    }
    if !["none", "command", "json", "bot-key"].contains(&s.check.as_str()) {
        return Err(format!(
            "{at}: capabilities.sign_in_status.check is one of none, command, json, bot-key"
        ));
    }
    Ok(s)
}

/// Every manifest, by id, from `files` as (file name, text). Two may not claim a provider, host or executable.
pub fn load_from(files: &[(String, String)]) -> Result<BTreeMap<String, Manifest>, String> {
    let mut found = BTreeMap::new();
    let mut files = files.to_vec();
    files.sort();
    for (file, text) in &files {
        let data: toml::Table = toml::from_str(text).map_err(|e| format!("{file}: {e}"))?;
        let m = parse(&data, file)?;
        if file.strip_suffix(".toml") != Some(m.id.as_str()) {
            return Err(format!(
                "{file}: the file is named for the harness id ({})",
                m.id
            ));
        }
        found.insert(m.id.clone(), m);
    }
    let mut claimed: HashMap<(String, String), String> = HashMap::new();
    // A provider may have more than one CLI; each CLI is one runtime.
    for m in found.values() {
        let pairs = [
            ("host", &m.host),
            ("executable", &m.executable),
            ("runtime", &m.runtime),
        ];
        for (kind, value) in pairs {
            if let Some(other) = claimed.insert((kind.into(), value.clone()), m.id.clone()) {
                return Err(format!(
                    "{}: {kind} {value} is already claimed by {other}",
                    m.id
                ));
            }
        }
    }
    if found.values().filter(|m| m.catch_all).count() > 1 {
        return Err("more than one catch-all harness".into());
    }
    Ok(found)
}

/// The shipped manifests: the checkout's runner-rs/harnesses/, else the copies built in.
pub fn load_all() -> Result<BTreeMap<String, Manifest>, String> {
    let dir = crate::env::root().join("runner-rs").join("harnesses");
    let mut files = vec![];
    if let Ok(entries) = std::fs::read_dir(&dir) {
        for e in entries.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if name.ends_with(".toml") {
                let text =
                    std::fs::read_to_string(e.path()).map_err(|err| format!("{name}: {err}"))?;
                files.push((name, text));
            }
        }
    }
    if files.is_empty() {
        files = BUILT_IN
            .iter()
            .map(|(n, t)| (n.to_string(), t.to_string()))
            .collect();
    }
    load_from(&files)
}

fn manifests() -> &'static BTreeMap<String, Manifest> {
    static M: OnceLock<BTreeMap<String, Manifest>> = OnceLock::new();
    M.get_or_init(|| {
        load_all().unwrap_or_else(|e| {
            log(&format!(
                "Tico runner: harness manifests unusable ({e}); using the built-in ones"
            ));
            load_from(
                &BUILT_IN
                    .iter()
                    .map(|(n, t)| (n.to_string(), t.to_string()))
                    .collect::<Vec<_>>(),
            )
            .unwrap_or_default()
        })
    })
}

/// The program a runtime runs (`antigravity` runs `agy`); the runtime's own name when no manifest says
/// otherwise. For readiness and hosts to find the executable (the parent wires it).
pub fn executable_for(runtime: &str) -> String {
    manifests()
        .values()
        .find(|m| m.host == runtime)
        .map(|m| m.executable.clone())
        .unwrap_or_else(|| runtime.to_string())
}

/// The program of every harness manifest: the model CLIs that run turns on a computer (idle-load sampling leaves them out).
pub fn turn_executables() -> Vec<String> {
    manifests().values().map(|m| m.executable.clone()).collect()
}

/// The login command (argv after the executable) and whether it needs a terminal, per host (login.py COMMANDS).
/// The manifest's `[env]` for a host: set on its logins and version probes (e.g. AGY_CLI_DISABLE_AUTO_UPDATE).
pub fn env_for(runtime: &str) -> Vec<(String, String)> {
    manifests()
        .values()
        .find(|m| m.host == runtime)
        .map(|m| m.env.clone())
        .unwrap_or_default()
}

pub fn login_command(runtime: &str) -> Option<Login> {
    manifests()
        .values()
        .find(|m| m.host == runtime)
        .and_then(|m| m.login.clone())
}

fn manifest_for(runtime: &str) -> Option<&'static Manifest> {
    manifests().values().find(|m| m.runtime == runtime)
}

/// The oldest supported and the known-broken releases of `runtime`'s CLI (`[version]`), none for a runtime with no
/// manifest.
pub fn compat_for(runtime: &str) -> crate::cli_compat::Compat {
    manifest_for(runtime)
        .map(|m| m.compat.clone())
        .unwrap_or_default()
}

/// The capabilities of `runtime`'s manifest, else every fallback (a runtime with no manifest).
pub fn caps(runtime: &str) -> Capabilities {
    manifest_for(runtime)
        .map(|m| m.capabilities.clone())
        .unwrap_or_default()
}

/// The capabilities of what a bot config runs (its `runtime`).
pub fn caps_of(config: &Value) -> Capabilities {
    caps(&text_of(&config["runtime"]))
}

/// Every runtime a manifest names, sorted.
pub fn runtimes() -> Vec<String> {
    let mut out: Vec<String> = manifests().values().map(|m| m.runtime.clone()).collect();
    out.sort();
    out.dedup();
    out
}

/// The runtimes a subscription profile can sign in to its own login (`subscription_profiles`).
pub fn profile_runtimes() -> Vec<String> {
    runtimes()
        .into_iter()
        .filter(|r| caps(r).subscription_profiles)
        .collect()
}

/// A person's name for the runtime's CLI (`Codex`, `Claude Code`), or the runtime itself.
pub fn name_for(runtime: &str) -> String {
    manifest_for(runtime)
        .map(|m| m.name.clone())
        .unwrap_or_else(|| runtime.to_string())
}

/// The variable names that sign `runtime` in (`auth.api_key_env`), most preferred first.
pub fn api_key_env(runtime: &str) -> Vec<String> {
    manifest_for(runtime)
        .map(|m| m.api_key_env.clone())
        .unwrap_or_default()
}

/// Where this runner's tools live: TICO_TOOLS_DIR, the registration's `tools_dir`, else beside runner.json.
pub fn tools_dir(config: &Config) -> PathBuf {
    let chosen = std::env::var("TICO_TOOLS_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .or_else(|| {
            config
                .data
                .get("tools_dir")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(String::from)
        });
    if let Some(c) = chosen {
        return expand(&c);
    }
    config
        .path
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tools")
}

fn expand(p: &str) -> PathBuf {
    match p.strip_prefix("~/") {
        Some(rest) => PathBuf::from(std::env::var("HOME").unwrap_or_default()).join(rest),
        None => PathBuf::from(p),
    }
}

/// `path` with `bin_dir` appended last, unless already there: anything the person installed wins.
pub fn path_with(path: &str, bin_dir: &Path) -> String {
    let bin = bin_dir.display().to_string();
    if path.split(':').any(|e| e == bin) {
        return path.to_string();
    }
    if path.is_empty() {
        bin
    } else {
        format!("{path}:{bin}")
    }
}

/// `path` with `bin_dir` first and nowhere else, on a machine Tico owns: what the runner installed wins. A harness not
/// installed yet has no link in `bin_dir`, so the next one on PATH keeps answering until it lands.
pub fn path_first(path: &str, bin_dir: &Path) -> String {
    let bin = bin_dir.display().to_string();
    std::iter::once(bin.as_str())
        .chain(path.split(':').filter(|e| !e.is_empty() && *e != bin))
        .collect::<Vec<_>>()
        .join(":")
}

fn exposed(path: &str, bin_dir: &Path, owned: bool) -> String {
    if owned {
        path_first(path, bin_dir)
    } else {
        path_with(path, bin_dir)
    }
}

/// Numbers of a version, for comparing releases.
pub fn version_key(text: &str) -> Vec<u64> {
    let head = text
        .split('-')
        .next()
        .unwrap_or("")
        .split('+')
        .next()
        .unwrap_or("");
    re(r"\d+")
        .find_iter(head)
        .filter_map(|m| m.as_str().parse().ok())
        .collect()
}

pub fn newer(latest: &str, installed: &str) -> bool {
    !latest.is_empty() && !installed.is_empty() && version_key(latest) > version_key(installed)
}

fn platform() -> (String, String) {
    let system = match std::env::consts::OS {
        "macos" => "darwin",
        other => other,
    };
    let machine = match std::env::consts::ARCH {
        "x86_64" => "x64",
        "aarch64" => "arm64",
        other => other,
    };
    (system.into(), machine.into())
}

fn sha256_hex(data: &[u8]) -> String {
    ring::digest::digest(&ring::digest::SHA256, data)
        .as_ref()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

fn fetch(url: &str) -> Result<Vec<u8>, String> {
    let handle = tokio::runtime::Handle::try_current()
        .map_err(|_| "no runtime for downloads".to_string())?;
    let url = url.to_string();
    handle.block_on(async move {
        let http = crate::client::http_client(Some(Duration::from_secs(120)));
        let reply = http
            .get(&url)
            .header("User-Agent", "tico-runner")
            .send()
            .await
            .map_err(|e| format!("download failed ({e})"))?;
        if !reply.status().is_success() {
            return Err(format!("HTTP Error {}", reply.status().as_u16()));
        }
        reply
            .bytes()
            .await
            .map(|b| b.to_vec())
            .map_err(|e| format!("download failed ({e})"))
    })
}

#[derive(Clone, Debug)]
struct Job {
    kind: String, // install | update | check
    harness: String,
    version: String,
    request: String,
    staged: Option<(PathBuf, String)>,
}

/// The daily check's own update (not an install, an owner's request or a pin's move): the one that waits for cold
/// sessions.
fn daily(job: &Job) -> bool {
    job.kind == "update" && job.request.is_empty() && job.version.is_empty()
}

type Slot = Arc<Mutex<Option<Result<Value, String>>>>;

/// One runner's tools directory, its manifests, and the work of keeping them current.
pub struct Harnesses {
    pub tools: PathBuf,
    state_path: PathBuf,
    pub manifests: BTreeMap<String, Manifest>,
    check_every: f64,
    owned: bool, // a machine Tico owns (`own`): our install wins, and nobody else keeps one current
    search: Option<String>, // the PATH `locate` looks through; None is this process's
    pub wanted: HashSet<String>,
    needed: HashSet<String>, // what this computer's bots run on: always installed
    default: HashSet<String>, // a computer with no bots: the company default, unless the owner turned it off
    pub loaded: bool, // the bots' runtimes have been read once; until then nothing is removed
    choices_known: bool,
    choices: Choices, // the owner's on/off per harness for this computer; empty from an older server
    requests: Vec<Job>,
    job: Option<(Job, Slot)>,
    staged: BTreeMap<String, Job>,
    versions: HashMap<(String, i128, i128), String>,
    pub results: Vec<(String, String, String)>,
    state: Map<String, Value>,
    /// Seconds since a turn last used a host (`quiet_for`); tests set their own.
    quiet: Box<dyn Fn(&str) -> f64 + Send>,
    /// Compatibility notes already logged (`note`), so a poll every few seconds logs each once.
    noted: HashSet<String>,
}

fn mtime(p: &Path) -> Option<i128> {
    let m = std::fs::metadata(p).ok()?.modified().ok()?;
    Some(m.duration_since(std::time::UNIX_EPOCH).ok()?.as_nanos() as i128)
}

fn sorted(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            Value::Object(
                keys.into_iter()
                    .map(|k| (k.clone(), sorted(&m[k])))
                    .collect(),
            )
        }
        other => other.clone(),
    }
}

/// `json.dumps(value, indent=2, sort_keys=True)`: Python's separators and key order.
pub fn py_pretty(v: &Value) -> String {
    let mut out = Vec::new();
    let fmt = serde_json::ser::PrettyFormatter::with_indent(b"  ");
    let mut ser = serde_json::Serializer::with_formatter(&mut out, fmt);
    serde::Serialize::serialize(&sorted(v), &mut ser).unwrap();
    String::from_utf8(out).unwrap()
}

impl Harnesses {
    pub fn new(
        tools: PathBuf,
        state_path: PathBuf,
        manifests: BTreeMap<String, Manifest>,
    ) -> Harnesses {
        let mut h = Harnesses {
            tools,
            state_path,
            manifests,
            check_every: CHECK_EVERY_S,
            owned: false,
            search: None,
            wanted: HashSet::new(),
            needed: HashSet::new(),
            default: HashSet::new(),
            loaded: false,
            choices_known: false,
            choices: Default::default(),
            requests: vec![],
            job: None,
            staged: BTreeMap::new(),
            versions: HashMap::new(),
            results: vec![],
            state: Map::new(),
            quiet: Box::new(quiet_for),
            noted: HashSet::new(),
        };
        h.state = h.load();
        h
    }

    /// This runner is on a machine Tico owns. A wanted harness found only on PATH gets a managed copy, and that copy
    /// wins. A runner here starts when the machine wakes, so a saved `checked` from before the sleep (or a snapshot)
    /// says nothing about today: every harness is checked again now.
    fn own(&mut self) {
        self.owned = true;
        self.section("checked").clear();
    }

    fn load(&self) -> Map<String, Value> {
        let value: Value = std::fs::read_to_string(&self.state_path)
            .ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .unwrap_or(json!({}));
        let mut out = Map::new();
        for key in ["overrides", "checked", "latest", "failed"] {
            out.insert(
                key.into(),
                value
                    .get(key)
                    .filter(|v| v.is_object())
                    .cloned()
                    .unwrap_or(json!({})),
            );
        }
        // Written only once an update has waited for cold sessions, so the file is otherwise as it was.
        if let Some(w) = value.get("cold_wait").filter(|v| v.is_object()) {
            out.insert("cold_wait".into(), w.clone());
        }
        out
    }

    fn save(&self) {
        let r = (|| -> std::io::Result<()> {
            if let Some(dir) = self.state_path.parent() {
                std::fs::create_dir_all(dir)?;
            }
            let tmp = self.state_path.with_extension("tmp");
            std::fs::write(&tmp, py_pretty(&Value::Object(self.state.clone())))?;
            std::fs::rename(&tmp, &self.state_path)
        })();
        if let Err(e) = r {
            log(&format!(
                "Tico runner: could not save harness state ({:?})",
                e.kind()
            ));
        }
    }

    fn section(&mut self, key: &str) -> &mut Map<String, Value> {
        self.state
            .entry(key.to_string())
            .or_insert(json!({}))
            .as_object_mut()
            .unwrap()
    }

    fn read(&self, key: &str, id: &str) -> Value {
        self.state
            .get(key)
            .and_then(|s| s.get(id))
            .cloned()
            .unwrap_or(Value::Null)
    }

    /// (policy, pin): the owner's choice on this computer, else the manifest's.
    pub fn policy(&self, m: &Manifest) -> (String, String) {
        let o = self.read("overrides", &m.id);
        if let Some(p) = o["policy"].as_str().filter(|p| POLICIES.contains(p)) {
            return (p.into(), text_of(&o["pin"]));
        }
        (m.policy.clone(), m.pin.clone())
    }

    pub fn bin_dir(&self) -> PathBuf {
        self.tools.join("bin")
    }

    /// (path, source) of the executable a turn would run: "path" for the person's own, "tools" for ours. The same
    /// order as the PATH `expose_path` gives this process: on a machine Tico owns ours comes first.
    pub fn locate(&self, m: &Manifest) -> (Option<PathBuf>, &'static str) {
        let bin = self.bin_dir();
        let ours = bin.join(&m.executable);
        let have_ours = std::fs::metadata(&ours)
            .is_ok_and(|md| md.is_file() && md.permissions().mode() & 0o111 != 0);
        if self.owned && have_ours {
            return (Some(ours), "tools");
        }
        let path = self
            .search
            .clone()
            .unwrap_or_else(|| std::env::var("PATH").unwrap_or_else(|_| "/bin:/usr/bin".into()));
        let rest: Vec<&str> = path
            .split(':')
            .filter(|e| !e.is_empty() && Path::new(e) != bin)
            .collect();
        if let Some(found) = crate::env::which(&m.executable, &rest.join(":")) {
            return (Some(found), "path");
        }
        if have_ours {
            return (Some(ours), "tools");
        }
        (None, "")
    }

    /// The installed version, or "" when the executable does not answer.
    pub fn detect(&mut self, m: &Manifest, path: &Path, timeout_s: u64) -> String {
        let real = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
        let (Some(a), Some(b)) = (mtime(path), mtime(&real)) else {
            return String::new();
        };
        let key = (path.display().to_string(), a, b);
        if let Some(v) = self.versions.get(&key) {
            return v.clone();
        }
        let version = version_of(m, path, timeout_s);
        if !version.is_empty() {
            self.versions.insert(key, version.clone());
        }
        version
    }

    pub fn harness_for_runtime(&self, runtime: &str) -> Option<&Manifest> {
        self.manifests.values().find(|m| m.host == runtime)
    }

    fn ids<S: AsRef<str>>(&self, runtimes: &[S]) -> HashSet<String> {
        runtimes
            .iter()
            .filter_map(|r| self.harness_for_runtime(r.as_ref()).map(|m| m.id.clone()))
            .collect()
    }

    /// Install the harnesses these runtimes (this computer's bots, primary and fallback) run on, plus the ones
    /// the owner turned on here. The company's other providers are not installed. `default` (the company
    /// defaults, including the Gateway runtime) is installed unless the owner turned it off. Called once the
    /// bots have been read from the server; only after that is anything removed.
    pub fn want<S: AsRef<str>, D: AsRef<str>>(
        &mut self,
        runtimes: &[S],
        default: &[D],
    ) -> HashSet<String> {
        (self.needed, self.default, self.loaded) = (self.ids(runtimes), self.ids(default), true);
        self.rewant()
    }

    /// The owner's on/off per harness for this computer (`{id: bool}`), as the server keeps it.
    pub fn choose(&mut self, choices: &Map<String, Value>) -> HashSet<String> {
        self.choices_known = true;
        *self.choices.lock().unwrap() = choices
            .iter()
            .filter(|(k, _)| self.manifests.contains_key(*k))
            .map(|(k, v)| (k.clone(), crate::util::truthy(Some(v))))
            .collect();
        self.rewant()
    }

    /// Only an answered request establishes the choices. Older hubs return actions alone.
    pub fn read_choices(&mut self, reply: &Value) -> Option<HashSet<String>> {
        match reply.get("choices") {
            Some(Value::Object(choices)) => {
                self.choose(choices);
            }
            None if reply["actions"].is_array() && !self.choices_known => {
                self.choose(&Map::new());
            }
            _ => {}
        }
        self.key_policy()
    }

    pub fn key_policy(&self) -> Option<HashSet<String>> {
        (self.loaded && self.choices_known).then(|| {
            self.manifests
                .values()
                .filter(|m| self.turned_off(&m.id))
                .map(|m| m.runtime.clone())
                .collect()
        })
    }

    fn rewant(&mut self) -> HashSet<String> {
        let choices = self.choices.lock().unwrap().clone();
        let default = self
            .default
            .iter()
            .filter(|id| choices.get(*id) != Some(&false));
        self.wanted = self
            .needed
            .iter()
            .chain(default)
            .cloned()
            .chain(
                choices
                    .iter()
                    .filter(|(_, on)| **on)
                    .map(|(k, _)| k.clone()),
            )
            .collect();
        self.wanted.clone()
    }

    /// Off on this computer: the owner said so and none of its bots runs on it. Never before the bots have been
    /// read: a saved "off" must not remove what a bot needs while the server is still being asked.
    fn turned_off(&self, id: &str) -> bool {
        self.loaded
            && self.choices.lock().unwrap().get(id) == Some(&false)
            && !self.needed.contains(id)
    }

    /// The bot problem while this runner installs the runtime's harness ("Codex is installing"), else None.
    pub fn installing(&self, runtime: &str) -> Option<String> {
        let m = self.harness_for_runtime(runtime)?;
        (self.wanted.contains(&m.id) && !m.method().is_empty() && !self.backing_off(m))
            .then(|| format!("{} is installing", m.name))
    }

    /// Apply an owner's action: (state, message) with state done | failed | queued.
    pub fn request(&mut self, action: &str, harness: &str, request_id: &str) -> (String, String) {
        let Some(m) = self
            .manifests
            .get(harness)
            .cloned()
            .filter(|_| ACTIONS.contains(&action))
        else {
            return (
                "failed".into(),
                "This computer does not know that harness".into(),
            );
        };
        let (path, source) = self.locate(&m);
        if action == "unpin" {
            self.section("overrides")
                .insert(m.id.clone(), json!({"policy": "latest", "pin": ""}));
            self.save();
            return (
                "done".into(),
                format!("{} follows the newest release again", m.name),
            );
        }
        let Some(path) = path else {
            return (
                "failed".into(),
                format!("{} is not installed on this computer", m.name),
            );
        };
        if source != "tools" {
            return (
                "failed".into(),
                format!(
                    "{} was installed outside Tico ({}); update it where it was installed",
                    m.name,
                    path.display()
                ),
            );
        }
        if action == "pin" {
            let version = self.detect(&m, &path, 15);
            if version.is_empty() {
                return (
                    "failed".into(),
                    format!("Could not read the installed version of {}", m.name),
                );
            }
            self.section("overrides")
                .insert(m.id.clone(), json!({"policy": "pinned", "pin": version}));
            self.save();
            return ("done".into(), format!("{} is pinned to {version}", m.name));
        }
        if self.requests.iter().any(|j| j.harness == m.id)
            || self
                .job
                .as_ref()
                .is_some_and(|(j, _)| j.harness == m.id && !j.request.is_empty())
        {
            return ("queued".into(), "An update is already waiting".into());
        }
        self.requests.push(Job {
            kind: "update".into(),
            harness: m.id.clone(),
            version: String::new(),
            request: request_id.into(),
            staged: None,
        });
        (
            "queued".into(),
            format!("{} updates when no turn is using it", m.name),
        )
    }

    /// One pass: harvest the worker, switch in staged versions whose host no running turn uses, start the next job.
    /// `busy` is asked at each switch, not before: a turn that started a moment ago must hold its install in place.
    /// Returns owner requests that finished: [(id, state, message)].
    pub fn step(&mut self, busy: impl Fn() -> HashSet<String>) -> Vec<(String, String, String)> {
        self.harvest();
        for id in self.staged.keys().cloned().collect::<Vec<_>>() {
            let m = self.manifests[&id].clone();
            // A daily update waiting for cold sessions is void once the owner pins the harness: switching it in
            // later would install the version the pin was set against, then downgrade again.
            if daily(&self.staged[&id]) && self.policy(&m).0 != "latest" {
                let job = self.staged.remove(&id).unwrap();
                if let Some((dir, version)) = &job.staged {
                    remove_install(dir);
                    log(&format!(
                        "Tico runner: dropped the {} {version} update; it is pinned on this computer",
                        m.name
                    ));
                }
                self.section("cold_wait").remove(&m.id);
                self.save();
                continue;
            }
            if busy().contains(&m.host) {
                continue;
            }
            let waiting = self.staged[&id].clone();
            let why = self.may_switch(&m, &waiting);
            if why.is_none() && !self.turned_off(&id) {
                continue;
            }
            let job = self.staged.remove(&id).unwrap();
            if self.turned_off(&id) {
                if let Some((dir, _)) = &job.staged {
                    remove_install(dir);
                }
                if !job.request.is_empty() {
                    self.results.push((
                        job.request.clone(),
                        "failed".into(),
                        format!("{} is turned off on this computer", m.name),
                    ));
                }
                continue;
            }
            self.commit(&m, job, why.unwrap_or_default());
        }
        for (id, m) in self.manifests.clone() {
            // Turned off: removed at a moment no turn uses it and nothing is being installed for it.
            if self.turned_off(&id)
                && !busy().contains(&m.host)
                && !self.staged.contains_key(&id)
                && self.job.as_ref().is_none_or(|(j, _)| j.harness != id)
            {
                self.remove(&m);
            }
        }
        if self.job.is_none() {
            if let Some(job) = self.next() {
                let slot: Slot = Arc::new(Mutex::new(None));
                let (m, tools, into) = (
                    self.manifests[&job.harness].clone(),
                    self.tools.clone(),
                    slot.clone(),
                );
                let job2 = job.clone();
                // A daily update takes the release the last check found; an owner's Update asks for the newest there is.
                let known = if daily(&job) {
                    text_of(&self.read("latest", &job.harness))
                } else {
                    String::new()
                };
                let waiting = self
                    .staged
                    .get(&job.harness)
                    .and_then(|j| j.staged.as_ref())
                    .map(|(dir, _)| dir.clone());
                let work = move || {
                    let result = if job2.kind == "check" {
                        newest(&m).map(Value::String)
                    } else if job2.version.is_empty() {
                        target(&m).and_then(|v| stage(&m, &v, &known, waiting.as_deref(), &tools))
                    } else {
                        stage(&m, &job2.version, "", waiting.as_deref(), &tools)
                    };
                    *into.lock().unwrap() = Some(result);
                };
                if tokio::runtime::Handle::try_current().is_ok() {
                    tokio::task::spawn_blocking(work);
                } else {
                    std::thread::spawn(work);
                }
                self.job = Some((job, slot));
            }
        }
        std::mem::take(&mut self.results)
    }

    /// Whether a staged version whose host no turn is running may go in now, and why (for the log). Only the daily
    /// update waits for cold sessions: an install has no session to spoil, and an owner's Update or pin is asked for.
    /// A new Claude Code changes its system prompt and tools, so a session still inside its 1-hour prompt cache would
    /// write its whole conversation again at the next turn. The wait starts when the version is first staged and is
    /// kept in the state file, so a runner restart does not start it again.
    fn may_switch(&mut self, m: &Manifest, job: &Job) -> Option<String> {
        if !daily(job) {
            return Some("no turn running".into());
        }
        let quiet = (self.quiet)(&m.host);
        if quiet >= COLD_AFTER_S {
            let idle = if quiet < 2.0 * 3600.0 {
                format!("{} minutes", (quiet / 60.0) as u64)
            } else {
                format!("{} hours", (quiet / 3600.0) as u64)
            };
            return Some(format!("no turn on this computer has used it for {idle}"));
        }
        let now = epoch_s();
        let since = match self.read("cold_wait", &m.id).as_f64() {
            Some(t) => t,
            None => {
                self.section("cold_wait").insert(m.id.clone(), json!(now));
                self.save();
                now
            }
        };
        if now - since >= COLD_WAIT_MAX_S {
            return Some(format!(
                "no turn running; sessions stayed warm for {} hours",
                ((now - since) / 3600.0) as u64
            ));
        }
        None
    }

    /// Log a compatibility note once per runner.
    fn note(&mut self, line: &str) {
        if self.noted.insert(line.to_string()) {
            log(&format!("Tico runner: {line}"));
        }
    }

    fn harvest(&mut self) {
        let done = self
            .job
            .as_ref()
            .and_then(|(_, slot)| slot.lock().unwrap().take());
        let Some(result) = done else { return };
        let (mut job, _) = self.job.take().unwrap();
        let m = self.manifests[&job.harness].clone();
        match result {
            Err(e) => self.failed(&m, &job, &e),
            Ok(v) if job.kind == "check" => {
                self.section("checked")
                    .insert(m.id.clone(), json!(epoch_s()));
                self.section("latest").insert(m.id.clone(), v);
                self.save();
            }
            Ok(v) => {
                job.staged = Some((PathBuf::from(text_of(&v["dir"])), text_of(&v["version"])));
                self.staged.insert(m.id.clone(), job);
            }
        }
    }

    fn failed(&mut self, m: &Manifest, job: &Job, message: &str) {
        let words = message.split_whitespace().collect::<Vec<_>>().join(" ");
        let message: String = words
            .chars()
            .rev()
            .take(300)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        if job.kind == "check" {
            // Asked again tomorrow; on a machine Tico owns, in 30 minutes: it may have woken before its network did.
            let at = if self.owned {
                (epoch_s() - self.check_every + RETRY_AFTER_S).max(0.0)
            } else {
                epoch_s()
            };
            self.section("checked").insert(m.id.clone(), json!(at));
        } else {
            let before = self.read("failed", &m.id);
            let tries = if job.kind == "install" && text_of(&before["kind"]) == "install" {
                before["tries"].as_u64().unwrap_or(0) + 1
            } else {
                1
            };
            let retry_after = if job.kind == "install" {
                (INSTALL_RETRY_FIRST_S * 2f64.powi(tries.min(16) as i32 - 1)).min(RETRY_AFTER_S)
            } else {
                RETRY_AFTER_S
            };
            self.section("failed").insert(
                m.id.clone(),
                json!({"at": epoch_s(), "error": message, "kind": job.kind, "tries": tries, "retry_after": retry_after}),
            );
        }
        self.save();
        log(&format!(
            "Tico runner: {} {} failed: {message}",
            m.name, job.kind
        ));
        if !job.request.is_empty() {
            self.results
                .push((job.request.clone(), "failed".into(), message));
        }
    }

    fn backing_off(&self, m: &Manifest) -> bool {
        let f = self.read("failed", &m.id);
        let wait = f["retry_after"].as_f64().unwrap_or(RETRY_AFTER_S);
        f.is_object() && epoch_s() - f["at"].as_f64().unwrap_or(0.0) < wait
    }

    fn next(&mut self) -> Option<Job> {
        if !self.requests.is_empty() {
            return Some(self.requests.remove(0));
        }
        let job = |kind: &str, h: &str, v: &str| {
            Some(Job {
                kind: kind.into(),
                harness: h.into(),
                version: v.into(),
                request: String::new(),
                staged: None,
            })
        };
        for id in self.manifests.keys().cloned().collect::<Vec<_>>() {
            let m = self.manifests[&id].clone();
            // One with no install method is the operator's to install and update.
            if m.method().is_empty() || self.backing_off(&m) || self.staged.contains_key(&id) {
                continue;
            }
            let (path, source) = self.locate(&m);
            let (policy, pin) = self.policy(&m);
            // On a machine Tico owns a copy found only on PATH counts as missing: turns keep using it until ours lands.
            let Some(path) = path.filter(|_| source == "tools" || !self.owned) else {
                if self.wanted.contains(&id) {
                    return job("install", &id, if policy == "pinned" { &pin } else { "" });
                }
                continue;
            };
            if source != "tools" || self.turned_off(&id) {
                continue; // the person's own install, or one on its way out
            }
            let installed = self.detect(&m, &path, 15);
            if policy == "pinned" && installed != pin {
                return job("update", &id, &pin);
            }
            let latest = text_of(&self.read("latest", &id));
            if policy == "latest" && newer(&latest, &installed) {
                // A known-broken release is skipped: the installed one stays until a newer release that is not.
                match m.compat.held(&m.name, &latest, &installed) {
                    None => return job("update", &id, ""),
                    Some(why) => self.note(&why),
                }
            }
            if epoch_s() - self.read("checked", &id).as_f64().unwrap_or(0.0) >= self.check_every {
                return job("check", &id, "");
            }
        }
        None
    }

    /// Uninstall what this runner installed for `m`. A person's own install is theirs.
    fn remove(&mut self, m: &Manifest) {
        let (root, entry) = (self.tools.join(&m.id), self.bin_dir().join(&m.executable));
        let link = std::fs::symlink_metadata(&entry).is_ok_and(|md| md.file_type().is_symlink());
        if !root.exists() && !link {
            return;
        }
        if link {
            let _ = std::fs::remove_file(&entry);
        }
        remove_install(&root);
        self.versions.clear();
        for key in ["checked", "latest", "failed", "cold_wait"] {
            self.section(key).remove(&m.id);
        }
        self.save();
        crate::readiness::request_probe();
        log(&format!(
            "Tico runner: removed {}; it is turned off on this computer",
            m.name
        ));
    }

    /// Make the staged install the one in use. Called only with no running turn on this host.
    fn commit(&mut self, m: &Manifest, job: Job, why: String) {
        let root = self.tools.join(&m.id);
        let (dest, version) = job.staged.clone().unwrap();
        let bin = self.bin_dir();
        let switched = (|| -> std::io::Result<()> {
            if m.read_only() {
                seal(&dest)?;
            }
            let link = root.join(".current.new");
            let _ = std::fs::remove_file(&link);
            std::os::unix::fs::symlink(dest.file_name().unwrap(), &link)?;
            std::fs::rename(&link, root.join("current"))?;
            std::fs::create_dir_all(&bin)?;
            let entry = bin.join(".exe.new");
            let _ = std::fs::remove_file(&entry);
            // bin/<exe> -> ../<id>/current/<bin_relative>
            std::os::unix::fs::symlink(
                Path::new("..")
                    .join(&m.id)
                    .join("current")
                    .join(m.bin_relative()),
                &entry,
            )?;
            std::fs::rename(&entry, bin.join(&m.executable))?;
            for old in std::fs::read_dir(&root)?.flatten() {
                let p = old.path();
                let link = std::fs::symlink_metadata(&p)
                    .map(|md| md.file_type().is_symlink())
                    .unwrap_or(true);
                if p.is_dir() && !link && p != dest {
                    remove_install(&p);
                }
            }
            Ok(())
        })();
        if let Err(e) = switched {
            self.failed(
                m,
                &job,
                &format!("could not switch to the new version ({:?})", e.kind()),
            );
            remove_install(&dest);
            return;
        }
        self.versions.clear();
        self.section("failed").remove(&m.id);
        self.section("cold_wait").remove(&m.id);
        if job.version.is_empty() {
            self.section("latest").insert(m.id.clone(), json!(version));
        }
        if self.policy(m).0 == "pinned" && job.kind == "update" && job.version.is_empty() {
            // An owner's Update on a pinned harness moves the pin with it.
            self.section("overrides")
                .insert(m.id.clone(), json!({"policy": "pinned", "pin": version}));
        }
        self.save();
        crate::readiness::request_probe();
        log(&if job.kind == "update" {
            format!("Tico runner: {} {}d to {version} ({why})", m.name, job.kind)
        } else {
            format!("Tico runner: installed {} {version} ({why})", m.name)
        });
        if !job.request.is_empty() {
            self.results.push((
                job.request,
                "done".into(),
                format!("{} is at {version}", m.name),
            ));
        }
    }

    /// {harness id: {name, runtime, installed, version, managed, source, pinned, pin, authenticated, ...}}.
    pub fn report(&mut self, runtimes: &Map<String, Value>) -> Value {
        let working: Option<Job> = self.job.as_ref().map(|(j, _)| j.clone());
        let queued: HashSet<String> = self.requests.iter().map(|j| j.harness.clone()).collect();
        let mut out = Map::new();
        for (id, m) in self.manifests.clone() {
            let (path, source) = self.locate(&m);
            let installed = path
                .as_ref()
                .map(|p| self.detect(&m, p, 15))
                .unwrap_or_default();
            let (policy, pin) = self.policy(&m);
            let latest = text_of(&self.read("latest", &id));
            let row = runtimes.get(&m.host).cloned().unwrap_or(json!({}));
            let failure = self.read("failed", &id);
            let (state, detail) = match &working {
                Some(j) if j.harness == id && j.kind != "check" => (
                    if j.kind == "install" {
                        "installing"
                    } else {
                        "updating"
                    },
                    String::new(),
                ),
                _ if self.staged.contains_key(&id) => {
                    ("updating", "Waiting for a running turn to finish".into())
                }
                _ if queued.contains(&id) => ("queued", "Waiting for its turn".into()),
                _ if failure.is_object() && self.backing_off(&m) => (
                    "failed",
                    text_of(&failure["error"]).chars().take(300).collect(),
                ),
                _ => ("idle", String::new()),
            };
            // Below the minimum or known broken, else a daily update held back from a known-broken release.
            let held = (policy == "latest" && newer(&latest, &installed))
                .then(|| m.compat.held(&m.name, &latest, &installed))
                .flatten();
            let compat = m.compat.problem(&m.name, &installed).or(held.clone());
            if let Some(line) = &compat {
                self.note(line);
            }
            let detail = match (state, compat) {
                ("idle", Some(line)) => line,
                _ => detail,
            };
            // A runtime whose login a turn refused reads "rejected" (readiness.rs); a harness row takes only
            // ready/missing/failed/unknown (backend/models.py HarnessReadiness), so it reads "failed".
            let authenticated = if path.is_some() {
                row.get("authenticated")
                    .filter(|v| truthy_str(v))
                    .map(|v| {
                        if v == "rejected" {
                            json!("failed")
                        } else {
                            v.clone()
                        }
                    })
                    .unwrap_or(json!("unknown"))
            } else {
                json!("missing")
            };
            let mut entry = json!({
                "name": m.name, "runtime": m.host, "installed": path.is_some(),
                "version": installed.chars().take(100).collect::<String>(), "managed": source == "tools", "source": source,
                "pinned": policy == "pinned", "pin": if policy == "pinned" { pin } else { String::new() },
                "authenticated": authenticated,
                "update_available": source == "tools" && newer(&latest, &installed) && held.is_none(),
                "latest": latest.chars().take(100).collect::<String>(), "wanted": self.wanted.contains(&id), "state": state, "detail": detail,
            });
            for key in ["goals", "commands"] {
                if let Some(v) = row.get(key) {
                    entry[key] = v.clone();
                }
            }
            out.insert(id, entry);
        }
        Value::Object(out)
    }
}

fn truthy_str(v: &Value) -> bool {
    !(v.is_null() || v.as_str() == Some("") || v == &Value::Bool(false))
}

/// Run a command to completion with a timeout: (exit code, stdout + "\n" + stderr).
fn run(
    program: &std::ffi::OsStr,
    args: &[String],
    env: &[(String, String)],
    timeout_s: u64,
) -> Result<(i32, String), String> {
    use std::os::unix::process::CommandExt;
    let mut cmd = Command::new(program);
    cmd.args(args)
        .process_group(0)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (k, v) in env {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().map_err(|e| {
        format!(
            "{} could not start ({:?})",
            Path::new(program).display(),
            e.kind()
        )
    })?;
    let (mut so, mut se) = (child.stdout.take().unwrap(), child.stderr.take().unwrap());
    let a = std::thread::spawn(move || {
        let mut s = String::new();
        let _ = std::io::Read::read_to_string(&mut so, &mut s);
        s
    });
    let b = std::thread::spawn(move || {
        let mut s = String::new();
        let _ = std::io::Read::read_to_string(&mut se, &mut s);
        s
    });
    let deadline = std::time::Instant::now() + Duration::from_secs(timeout_s);
    let status = loop {
        // Keep the leader unreaped while any descendant still has a pipe.
        if a.is_finished() && b.is_finished() {
            if let Some(s) = child.try_wait().map_err(|e| e.to_string())? {
                break s;
            }
        }
        if std::time::Instant::now() >= deadline {
            // SAFETY: this child still owns the process group created above.
            unsafe { libc::killpg(child.id() as i32, libc::SIGKILL) };
            let _ = child.wait();
            return Err(format!(
                "{} timed out after {timeout_s}s",
                Path::new(program).display()
            ));
        }
        std::thread::sleep(Duration::from_millis(50));
    };
    let (out, err) = (a.join().unwrap_or_default(), b.join().unwrap_or_default());
    Ok((status.code().unwrap_or(-1), format!("{out}\n{err}")))
}

fn install_env() -> Vec<(String, String)> {
    [
        ("npm_config_update_notifier", "false"),
        ("npm_config_fund", "false"),
        ("npm_config_audit", "false"),
        ("PIP_DISABLE_PIP_VERSION_CHECK", "1"),
    ]
    .iter()
    .map(|(k, v)| (k.to_string(), v.to_string()))
    .collect()
}

fn exec(argv: &[String], extra: &[(String, String)]) -> Result<String, String> {
    let mut env = install_env();
    env.extend(extra.iter().cloned());
    let (code, out) = run(
        std::ffi::OsStr::new(&argv[0]),
        &argv[1..],
        &env,
        INSTALL_TIMEOUT_S,
    )?;
    if code != 0 {
        let lines: Vec<&str> = out.trim().lines().collect();
        let tail = lines[lines.len().saturating_sub(3)..].join(" | ");
        return Err(format!(
            "{} exited {code}: {tail}",
            Path::new(&argv[0])
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
        ));
    }
    Ok(out)
}

fn need(program: &str) -> Result<(), String> {
    if crate::env::which(program, &std::env::var("PATH").unwrap_or_default()).is_none() {
        return Err(format!(
            "{program} is not installed on this computer, and this harness needs it"
        ));
    }
    Ok(())
}

fn python() -> String {
    crate::env::python().display().to_string()
}

/// The newest release of the harness, or "" when there is no way to ask.
fn newest(m: &Manifest) -> Result<String, String> {
    let text = match m.method() {
        "npm" => {
            need("npm")?;
            exec(
                &[
                    "npm".into(),
                    "view".into(),
                    m.get("package"),
                    "version".into(),
                ],
                &[],
            )?
        }
        "pip" => {
            let t = exec(
                &[
                    python(),
                    "-m".into(),
                    "pip".into(),
                    "index".into(),
                    "versions".into(),
                    m.get("package"),
                ],
                &[],
            )?;
            re(r"\(([0-9][^)]*)\)")
                .captures(&t)
                .map(|c| c[1].to_string())
                .unwrap_or_default()
        }
        _ if !m.get("latest_url").is_empty() => {
            let body = String::from_utf8_lossy(&fetch(&m.get("latest_url"))?).to_string();
            return Ok(Regex::new(&m.get("latest_pattern"))
                .ok()
                .and_then(|r| r.captures(&body).map(|c| c[1].to_string()))
                .unwrap_or_default());
        }
        _ => return Ok(String::new()),
    };
    Ok(re(r"\d+(?:\.\d+)+\S*")
        .find(&text)
        .map(|f| f.as_str().to_string())
        .unwrap_or_default())
}

/// The release an install or Update without a version takes: "" (the newest) unless the newest is known broken, then
/// the newest plain release below it that is supported and not broken (cli_compat.rs). Only npm lists its releases;
/// another method with a broken newest release refuses.
fn target(m: &Manifest) -> Result<String, String> {
    if m.compat.broken.is_empty() {
        return Ok(String::new());
    }
    let latest = newest(m)?;
    let Some(range) = m.compat.broken(&latest) else {
        return Ok(String::new());
    };
    let listed: Vec<String> = if m.method() == "npm" {
        need("npm")?;
        let text = exec(
            &[
                "npm".into(),
                "view".into(),
                m.get("package"),
                "versions".into(),
                "--json".into(),
            ],
            &[],
        )?;
        serde_json::from_str(&text).unwrap_or_default()
    } else {
        vec![]
    };
    let pick = m.compat.newest_allowed(&listed, &latest).ok_or_else(|| {
        format!(
            "{} {latest} is a known-broken release ({}) and no earlier release can be taken",
            m.name, range.text
        )
    })?;
    log(&format!(
        "Tico runner: {} {latest} is a known-broken release ({}); taking {pick}",
        m.name, range.text
    ));
    Ok(pick)
}

/// In a copy that installed whole and answered `--version`: the version it answered.
const CHECKED: &str = ".tico-checked";

/// The copy of `version` an earlier runner process downloaded and never put in use (it restarted while the update
/// waited for its turns), if there is one. Every other copy left that way is removed: only the one in use (`current`)
/// and the one waiting for its switch (`waiting`) are kept.
fn left_over(m: &Manifest, version: &str, waiting: Option<&Path>, root: &Path) -> Option<PathBuf> {
    let current = std::fs::read_link(root.join("current"))
        .ok()
        .map(|l| root.join(l));
    let mut found = None;
    for entry in std::fs::read_dir(root).ok()?.flatten() {
        let dir = entry.path();
        if !entry.file_type().is_ok_and(|t| t.is_dir())
            || Some(&dir) == current.as_ref()
            || Some(dir.as_path()) == waiting
        {
            continue;
        }
        let whole = found.is_none()
            && !version.is_empty()
            && std::fs::read_to_string(dir.join(CHECKED)).is_ok_and(|v| v == version)
            && version_of(m, &dir.join(m.bin_relative()), VERSION_TIMEOUT_S) == version;
        if whole {
            found = Some(dir);
        } else {
            remove_install(&dir);
        }
    }
    found
}

/// Install one complete copy beside whatever is there and prove it answers `--version`, or take the one an earlier
/// runner process left ready. `known` is the release an empty `version` (the newest) is expected to be, if known.
fn stage(
    m: &Manifest,
    version: &str,
    known: &str,
    waiting: Option<&Path>,
    tools: &Path,
) -> Result<Value, String> {
    let root = tools.join(&m.id);
    std::fs::create_dir_all(&root).map_err(|e| e.to_string())?;
    let wanted = if version.is_empty() { known } else { version };
    if let Some(dir) = left_over(m, wanted, waiting, &root) {
        return Ok(json!({"dir": dir.display().to_string(), "version": wanted}));
    }
    let dest = root.join(&uuid::Uuid::new_v4().simple().to_string()[..10]);
    std::fs::create_dir(&dest).map_err(|e| e.to_string())?;
    let result = (|| {
        install(m, version, &dest)?;
        let path = dest.join(m.bin_relative());
        if !path.exists() {
            return Err(format!("the install did not produce {}", m.bin_relative()));
        }
        let found = version_of(m, &path, VERSION_TIMEOUT_S);
        if found.is_empty() {
            return Err(format!(
                "{} does not answer {}",
                m.executable,
                m.version_args.join(" ")
            ));
        }
        std::fs::write(dest.join(CHECKED), &found).map_err(|e| e.to_string())?;
        Ok(json!({"dir": dest.display().to_string(), "version": found}))
    })();
    if result.is_err() {
        remove_install(&dest);
    }
    result
}

/// The version the copy at `path` answers, asked with the harness's own `[env]` (agy's no-self-update setting among
/// them): a new copy's first start comes before it is made read-only, and must not update it. Every check of an
/// installed copy asks the same way. Empty when it does not answer.
fn version_of(m: &Manifest, path: &Path, timeout_s: u64) -> String {
    let mut env = m.env.clone();
    let _scratch = if m.runtime == "antigravity" {
        let Ok(scratch) = crate::hosts::antigravity::scratch("probe") else {
            return String::new();
        };
        env.push(("TMPDIR".into(), scratch.path().display().to_string()));
        Some(scratch)
    } else {
        None
    };
    run(path.as_os_str(), &m.version_args, &env, timeout_s)
        .ok()
        .filter(|(c, _)| *c == 0)
        .and_then(|(_, out)| {
            Regex::new(&m.version_pattern)
                .ok()?
                .captures(&out)
                .map(|c| c[1].to_string())
        })
        .unwrap_or_default()
}

/// Make the copy at `dir` read-only (`install.read_only`): no write bit on any of its folders or files. Symbolic links
/// are left as they are, never followed.
fn seal(dir: &Path) -> std::io::Result<()> {
    let md = std::fs::symlink_metadata(dir)?;
    if md.file_type().is_symlink() {
        return Ok(());
    }
    if md.is_dir() {
        for entry in std::fs::read_dir(dir)? {
            seal(&entry?.path())?;
        }
    }
    std::fs::set_permissions(
        dir,
        std::fs::Permissions::from_mode(md.permissions().mode() & !0o222),
    )
}

/// Remove an installed copy, read-only or not: its folders are made the runner's to change again first, as
/// `remove_dir_all` cannot empty a folder without its write bit.
fn remove_install(dir: &Path) {
    fn open(dir: &Path) {
        let Ok(md) = std::fs::symlink_metadata(dir) else {
            return;
        };
        if !md.is_dir() {
            return;
        }
        let _ = std::fs::set_permissions(
            dir,
            std::fs::Permissions::from_mode(md.permissions().mode() | 0o700),
        );
        for entry in std::fs::read_dir(dir).into_iter().flatten().flatten() {
            open(&entry.path());
        }
    }
    open(dir);
    let _ = std::fs::remove_dir_all(dir);
}

fn install(m: &Manifest, version: &str, dest: &Path) -> Result<(), String> {
    let d = dest.display().to_string();
    match m.method() {
        "npm" => {
            need("npm")?;
            let spec = format!(
                "{}@{}",
                m.get("package"),
                if version.is_empty() {
                    "latest"
                } else {
                    version
                }
            );
            exec(
                &[
                    "npm",
                    "install",
                    "--prefix",
                    &d,
                    "--no-audit",
                    "--no-fund",
                    "--loglevel=error",
                    &spec,
                ]
                .map(String::from),
                &[],
            )?;
        }
        "pip" => {
            exec(
                &[python(), "-m".into(), "venv".into(), format!("{d}/venv")],
                &[],
            )?;
            let spec = if version.is_empty() {
                m.get("package")
            } else {
                format!("{}=={version}", m.get("package"))
            };
            exec(
                &[
                    format!("{d}/venv/bin/pip"),
                    "install".into(),
                    "--no-cache-dir".into(),
                    spec,
                ],
                &[],
            )?;
        }
        "script" => {
            let shell = m
                .install
                .get("shell")
                .and_then(|v| v.as_str())
                .unwrap_or("sh")
                .to_string();
            need(&shell)?;
            for r in m
                .install
                .get("requires")
                .and_then(|v| v.as_array())
                .into_iter()
                .flatten()
                .filter_map(|v| v.as_str())
            {
                need(r)?;
            }
            let url = m.get("url");
            if !version.is_empty() && !url.contains("{version}") {
                return Err(format!("this harness's installer only installs the newest release, so it cannot be moved to {version}"));
            }
            let body = fetch(&url.replace(
                "{version}",
                if version.is_empty() {
                    "latest"
                } else {
                    version
                },
            ))?;
            let expected = m.get("sha256");
            if !expected.is_empty() && sha256_hex(&body) != expected {
                return Err("the install script does not match its pinned checksum".into());
            }
            let script = dest.join("install.sh");
            std::fs::write(&script, &body).map_err(|e| e.to_string())?;
            exec(
                &[shell, script.display().to_string()],
                &[
                    ("NO_COLOR".into(), "1".into()),
                    (m.get("prefix_env"), d.clone()),
                ],
            )?;
            let _ = std::fs::remove_file(&script);
        }
        _ => {
            let (system, machine) = platform();
            let key = format!("{system}-{machine}");
            let digest = m
                .install
                .get("sha256")
                .and_then(|t| t.get(&key))
                .and_then(|v| v.as_str())
                .map(String::from);
            let Some(digest) = digest else {
                return Err(format!("no download is published for {key}"));
            };
            let url = m
                .get("url")
                .replace("{os}", &system)
                .replace("{arch}", &machine)
                .replace(
                    "{version}",
                    if version.is_empty() {
                        "latest"
                    } else {
                        version
                    },
                );
            let body = fetch(&url)?;
            if sha256_hex(&body) != digest {
                return Err("the download does not match its checksum".into());
            }
            let target = dest.join("bin");
            std::fs::create_dir(&target).map_err(|e| e.to_string())?;
            let exe = target.join(&m.executable);
            if url.ends_with(".tar.gz") || url.ends_with(".tgz") {
                let archive = dest.join("download.tgz");
                std::fs::write(&archive, &body).map_err(|e| e.to_string())?;
                let a = archive.display().to_string();
                let listing = exec(&["tar".into(), "-tzf".into(), a.clone()], &[])?;
                let member = listing.lines().find(|l| {
                    Path::new(l.trim())
                        .file_name()
                        .is_some_and(|n| n == m.executable.as_str())
                        && !l.ends_with('/')
                });
                let Some(member) = member else {
                    return Err(format!("the archive holds no {}", m.executable));
                };
                let unpack = dest.join("unpack");
                std::fs::create_dir(&unpack).map_err(|e| e.to_string())?;
                exec(
                    &[
                        "tar".into(),
                        "-xzf".into(),
                        a,
                        "-C".into(),
                        unpack.display().to_string(),
                        member.trim().to_string(),
                    ],
                    &[],
                )?;
                std::fs::rename(unpack.join(member.trim()), &exe).map_err(|e| e.to_string())?;
                let _ = std::fs::remove_dir_all(&unpack);
                let _ = std::fs::remove_file(&archive);
            } else {
                place_download(&exe, &body)?;
            }
            std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755))
                .map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}

/// Put a downloaded binary at `exe` through a child `cp`, the way the tar path's child `tar` does. Written here, the
/// file is open for writing in this process, and a fork by any other runner thread holds that fd until its exec;
/// the `--version` check would then fail with "Text file busy" (ETXTBSY).
fn place_download(exe: &Path, body: &[u8]) -> Result<(), String> {
    let download = PathBuf::from(format!("{}.download", exe.display()));
    std::fs::write(&download, body).map_err(|e| e.to_string())?;
    let copied = exec(
        &[
            "cp".into(),
            download.display().to_string(),
            exe.display().to_string(),
        ],
        &[],
    );
    let _ = std::fs::remove_file(&download);
    copied.map(|_| ())
}

// ---------------------------------------------------------------------------------------------- shared state

static SHARED: OnceLock<Arc<Mutex<Harnesses>>> = OnceLock::new();
static TURNS: OnceLock<Mutex<HashMap<String, Vec<String>>>> = OnceLock::new();
/// When a turn last started or ended on each host, and when this runner started (a session warmed before a restart
/// counts as warm until an hour after it).
static LAST_TURN: OnceLock<Mutex<HashMap<String, f64>>> = OnceLock::new();
static STARTED: OnceLock<f64> = OnceLock::new();

fn turn_seen(hosts: &[String]) {
    let now = epoch_s();
    let mut last = LAST_TURN.get_or_init(Default::default).lock().unwrap();
    for h in hosts {
        last.insert(h.clone(), now);
    }
}

/// Seconds since a turn last used `host` on this computer (a running turn counts as now).
pub fn quiet_for(host: &str) -> f64 {
    let started = *STARTED.get_or_init(epoch_s);
    let last = LAST_TURN
        .get_or_init(Default::default)
        .lock()
        .unwrap()
        .get(host)
        .copied()
        .unwrap_or(0.0);
    epoch_s() - started.max(last)
}

/// This runner's one installer, made on first use (with the tools bin put on PATH, see `expose_path`). Call it before
/// the tokio runtime starts threads when possible (main), so PATH is changed while nothing else reads it.
pub fn init(config: &Config) -> Arc<Mutex<Harnesses>> {
    init_at(config, config.state_dir().join("harnesses.json"))
}

/// `init` with its own state file: `doctor` keeps `harnesses-doctor.json`, as Python did, so a check never
/// rewrites the running runner's.
pub fn init_at(config: &Config, state_path: PathBuf) -> Arc<Mutex<Harnesses>> {
    SHARED
        .get_or_init(|| {
            STARTED.get_or_init(epoch_s);
            let mut h = Harnesses::new(tools_dir(config), state_path, manifests().clone());
            if crate::cloud_machine::detected() {
                h.own();
            }
            expose_path(&h.bin_dir(), h.owned);
            let _ = CHOICES.set(h.choices.clone());
            Arc::new(Mutex::new(h))
        })
        .clone()
}

pub fn shared() -> Option<Arc<Mutex<Harnesses>>> {
    SHARED.get().cloned()
}

/// The owner's on/off per harness for this computer. Its own lock, so a turn asking about it never waits for the
/// installer, which holds its lock over version checks that can take a minute each.
type Choices = Arc<Mutex<BTreeMap<String, bool>>>;
static CHOICES: OnceLock<Choices> = OnceLock::new();

/// The owner turned `runtime`'s harness off on this computer, whatever is still on PATH (a default fallback never goes
/// there).
pub fn chosen_off(runtime: &str) -> bool {
    CHOICES.get().is_some_and(|c| off(c, runtime))
}

fn off(choices: &Choices, runtime: &str) -> bool {
    let harness = manifests().values().find(|m| m.host == runtime);
    harness.is_some_and(|m| choices.lock().unwrap().get(&m.id) == Some(&false))
}

/// Put the tools bin last on this process's PATH, or first on a machine Tico owns. Everything that finds a harness
/// (a turn's environment, readiness, sign-in, profiles) reads this PATH.
pub fn expose_path(bin_dir: &Path, owned: bool) {
    let path = std::env::var("PATH").unwrap_or_default();
    let new = exposed(&path, bin_dir, owned);
    if new != path {
        std::env::set_var("PATH", new);
    }
}

/// On a machine Tico owns, give this process the PATH its turns get, for a command that makes no installer (`profile
/// login`). Called from main while no other thread reads the environment. Anywhere else this does nothing.
pub fn expose_if_owned(config: &Config) {
    if crate::cloud_machine::detected() {
        expose_path(&tools_dir(config).join("bin"), true);
    }
}

/// A turn's hosts (its runtime and its fallback's), so no update is switched in under it. Execute calls this
/// when a turn starts and `turn_done` when it ends (the parent wires it; until then any running turn counts).
pub fn turn_runtimes(aid: &str, runtimes: &[String]) {
    turn_seen(runtimes);
    TURNS
        .get_or_init(Default::default)
        .lock()
        .unwrap()
        .insert(aid.into(), runtimes.to_vec());
}

pub fn turn_done(aid: &str) {
    let hosts = TURNS
        .get_or_init(Default::default)
        .lock()
        .unwrap()
        .remove(aid);
    turn_seen(&hosts.unwrap_or_else(every_host));
}

/// Every host a turn can run on: the adapters and each manifest's.
fn every_host() -> Vec<String> {
    let mut all: Vec<String> = HOSTS.iter().map(|h| h.to_string()).collect();
    all.extend(manifests().values().map(|m| m.host.clone()));
    all.sort();
    all.dedup();
    all
}

/// Host names running turns use; with turns active but none registered, every host (never switch mid-turn).
pub fn busy(active: &HashSet<String>) -> HashSet<String> {
    let turns = TURNS.get_or_init(Default::default).lock().unwrap();
    let mut busy: HashSet<String> = HashSet::new();
    for aid in active {
        match turns.get(aid) {
            Some(r) => busy.extend(r.iter().cloned()),
            None => busy.extend(every_host()),
        }
    }
    busy
}

/// The readiness `harnesses` value (readiness.document adds it); None before the installer exists.
/// Runs the version probes on a blocking thread.
pub async fn report(runtimes: &Map<String, Value>) -> Option<Value> {
    let h = shared()?;
    let runtimes = runtimes.clone();
    tokio::task::spawn_blocking(move || h.lock().unwrap().report(&runtimes))
        .await
        .ok()
}

/// Owner actions from the server (backend/harness_actions.py): take new requests, step the installer, report.
pub struct Relay {
    known: HashMap<String, String>,
}

impl Relay {
    pub fn new() -> Relay {
        Relay {
            known: HashMap::new(),
        }
    }

    async fn send(client: &Client, id: &str, state: &str, message: &str) -> bool {
        let body =
            json!({"state": state, "message": message.chars().take(300).collect::<String>()});
        client
            .post(&format!("runner-harness-actions/{id}/report"), &body, None)
            .await
            .is_ok()
    }

    pub async fn tick(
        &mut self,
        h: &Arc<Mutex<Harnesses>>,
        client: &Client,
        sign: &crate::signin::SignIn,
        busy: impl Fn() -> HashSet<String> + Send + 'static,
        ask: bool,
    ) -> Result<(), crate::client::ApiError> {
        if ask {
            let reply = match client.get("runner-harness-actions").await {
                Ok(reply) => reply,
                Err(e) if e.status == 404 => json!({"actions":[]}),
                Err(e) => return Err(e),
            };
            let h2 = h.clone();
            let (reply, policy) = tokio::task::spawn_blocking(move || {
                let policy = h2.lock().unwrap().read_choices(&reply);
                (reply, policy)
            })
            .await
            .map_err(|_| {
                crate::client::ApiError::new(
                    "harness_choices",
                    "Could not read harness choices",
                    0,
                    true,
                )
            })?;
            sign.set_key_policy(policy);
            for row in reply["actions"].as_array().cloned().unwrap_or_default() {
                let id = text_of(&row["id"]);
                if !row.is_object() || id.is_empty() || self.known.contains_key(&id) {
                    continue;
                }
                let (h2, action, harness, rid) = (
                    h.clone(),
                    text_of(&row["action"]),
                    text_of(&row["harness"]),
                    id.clone(),
                );
                let (state, message) = tokio::task::spawn_blocking(move || {
                    h2.lock().unwrap().request(&action, &harness, &rid)
                })
                .await
                .unwrap_or_else(|_| ("failed".into(), "The request could not be applied".into()));
                self.known.insert(id.clone(), state.clone());
                Self::send(
                    client,
                    &id,
                    if state == "queued" { "running" } else { &state },
                    &message,
                )
                .await;
            }
        }
        let h2 = h.clone();
        let done = tokio::task::spawn_blocking(move || h2.lock().unwrap().step(busy))
            .await
            .unwrap_or_default();
        for (id, state, message) in done {
            self.known.insert(id.clone(), state.clone());
            if !Self::send(client, &id, &state, &message).await {
                h.lock().unwrap().results.push((id, state, message)); // said again next tick
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Writes a download and runs it 200 times while three threads keep forking, counting the runs that fail.
    fn racing_forks(place: fn(&Path, &[u8]) -> Result<(), String>) -> usize {
        let dir =
            std::env::temp_dir().join(format!("tico-harness-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let forkers: Vec<_> = (0..3)
            .map(|_| {
                let stop = stop.clone();
                std::thread::spawn(move || {
                    while !stop.load(std::sync::atomic::Ordering::Relaxed) {
                        let _ = Command::new("/bin/true").status();
                    }
                })
            })
            .collect();
        let mut failed = 0;
        for i in 0..200 {
            let exe = dir.join(format!("tool{i}"));
            place(&exe, b"#!/bin/sh\necho tool 1.2.3\n").unwrap();
            std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
            if !matches!(run(exe.as_os_str(), &[], &[], 10), Ok((0, _))) {
                failed += 1;
            }
        }
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        forkers.into_iter().for_each(|t| t.join().unwrap());
        let _ = std::fs::remove_dir_all(&dir);
        failed
    }

    #[test]
    fn a_downloaded_binary_runs_while_other_threads_fork() {
        assert_eq!(racing_forks(place_download), 0);
    }

    fn built_in() -> BTreeMap<String, Manifest> {
        load_from(
            &BUILT_IN
                .iter()
                .map(|(n, t)| (n.to_string(), t.to_string()))
                .collect::<Vec<_>>(),
        )
        .unwrap()
    }

    #[test]
    fn a_host_without_a_rust_adapter_is_refused() {
        let text = BUILT_IN[1].1.replace("host = \"codex\"", "host = \"acme\"");
        let got = parse(&toml::from_str(&text).unwrap(), "codex.toml").unwrap_err();
        assert!(got.contains("host 'acme' is not an adapter"), "{got}");
    }

    #[test]
    fn a_turn_not_yet_registered_holds_back_every_hosts_update() {
        let aid = format!("unregistered-{}", uuid::Uuid::new_v4().simple());
        let held = busy(&HashSet::from([aid]));
        for host in ["antigravity", "claude", "codex", "pi"] {
            assert!(
                held.contains(host),
                "{host} could update under a running turn: {held:?}"
            );
        }
        assert!(
            busy(&HashSet::new()).is_empty(),
            "no turn holds nothing back"
        );
    }

    /// Codex 0.180 words a key login "API key configured"; a ChatGPT login, and a key login before it, say "Logged in".
    #[test]
    fn codex_login_status_reads_the_same_in_its_old_and_new_words() {
        let status = built_in()["codex"].capabilities.sign_in_status.clone();
        let key = Some((true, "Signed in with an API key".to_string()));
        let out = Some((false, String::new()));
        for (ok, said, expected) in [
            (true, "Logged in using ChatGPT\n", Some((true, "Signed in with ChatGPT".to_string()))),
            (true, "Logged in using an API key - sk-***\n", key.clone()),
            (
                true,
                "API key configured - sk-made-***bcdef\nAuthentication is checked when you send a request.\n",
                key,
            ),
            (false, "Not logged in\n", out.clone()),
            (true, "Not logged in\n", out),
            (false, "API key configured - sk-made-***bcdef\n", None),
            (false, "Error loading configuration\n", None),
            (true, "", None),
        ] {
            assert_eq!(status.command_says(ok, said), expected, "{ok} {said:?}");
        }
    }

    #[test]
    fn shipped_manifests_parse_and_claim_once() {
        let all = built_in();
        assert_eq!(all.len(), 4);
        let claude = &all["claude-code"];
        assert_eq!(
            (
                claude.host.as_str(),
                claude.method(),
                claude.bin_relative().as_str()
            ),
            ("claude", "npm", "node_modules/.bin/claude")
        );
        let login = claude.login.as_ref().unwrap();
        assert_eq!(login.command, vec!["auth", "login", "--claudeai"]);
        assert!(login.terminal);
        let caps = &claude.capabilities;
        assert_eq!(
            (
                claude.runtime.as_str(),
                caps.api_keys.as_str(),
                caps.profile_home.as_str()
            ),
            ("claude", "computer", "HOME")
        );
        assert_eq!(
            (
                caps.sign_in_status.check.as_str(),
                caps.sign_in_status.field.as_str(),
                caps.sign_in_status.timeout_s
            ),
            ("json", "loggedIn", 30)
        );
        assert!(
            caps.compaction
                && caps.repo_commands
                && caps.resume_after_interrupt
                && caps.persistent_session
        );
        assert!(
            all["codex"].capabilities.resume_after_interrupt
                && all["codex"].capabilities.goal_runs_across_turns
                && all["codex"].capabilities.persistent_session
        );
        // Steering is declared, never inferred from a name: Antigravity, Claude Code, Codex and pi take input mid-turn.
        let steers: Vec<&str> = all
            .iter()
            .filter(|(_, m)| m.capabilities.steer)
            .map(|(id, _)| id.as_str())
            .collect();
        assert_eq!(steers, vec!["antigravity", "claude-code", "codex", "pi"]);
        assert!(all["pi"].capabilities.persistent_session && all["pi"].capabilities.compaction);
        // Antigravity is a runtime of its own, kept between turns, installed by its script from Google's updater.
        let agy = &all["antigravity"];
        assert_eq!(
            (
                agy.runtime.as_str(),
                agy.host.as_str(),
                agy.executable.as_str(),
                agy.method(),
                agy.bin_relative().as_str()
            ),
            ("antigravity", "antigravity", "agy", "script", "bin/agy")
        );
        // The script is fetched from the main branch: it runs only at the checksum this manifest pins.
        assert_eq!(
            agy.get("sha256"),
            sha256_hex(include_bytes!("../harnesses/antigravity-install-v1.sh"))
        );
        assert!(
            agy.capabilities.persistent_session
                && agy.capabilities.readiness
                // A plan signs in per turn (model_subscriptions.rs TURN_HOMES); no profile has a home of its own.
                && !agy.capabilities.subscription_profiles
                && agy.capabilities.profile_home.is_empty()
                && agy.capabilities.mcp_transports.is_empty()
        );
        let login = agy.login.as_ref().unwrap();
        assert!(login.terminal && login.connect.contains(&"{home}".to_string()));
        assert_eq!(login.connect_file, crate::model_subscriptions::AGY_TOKEN);
        assert_eq!(
            env_for("antigravity"),
            [
                crate::model_subscriptions::FILE_STORAGE,
                ("AGY_CLI_DISABLE_AUTO_UPDATE", "true"),
                crate::model_subscriptions::CLI_FILE_STORAGE,
                crate::model_subscriptions::OVER_SSH,
            ]
            .map(|(k, v)| (k.to_string(), v.to_string()))
        );
        let variants = BUILT_IN[0].1.to_string() + "\n[variants.other]\nhost = \"claude\"\n";
        assert!(
            parse(&toml::from_str(&variants).unwrap(), "claude-code.toml")
                .unwrap_err()
                .contains("unknown field(s) variants")
        );
        let typo = BUILT_IN[0]
            .1
            .replace("compaction = true", "compactoin = true");
        let data: toml::Table = toml::from_str(&typo).unwrap();
        assert!(parse(&data, "claude-code.toml")
            .unwrap_err()
            .contains("unknown capability compactoin"));
        assert!(all["pi"].catch_all);
        let mut dup = BUILT_IN
            .iter()
            .map(|(n, t)| (n.to_string(), t.to_string()))
            .collect::<Vec<_>>();
        dup.push((
            "other.toml".into(),
            BUILT_IN[1].1.replace("id = \"codex\"", "id = \"other\""),
        ));
        assert!(load_from(&dup).unwrap_err().contains("already claimed"));
        let bad: toml::Table = toml::from_str("id = \"x\"\nname = \"X\"\nhost = \"codex\"\nexecutable = \"x\"\nproviders = [\"x\"]\n[install]\nmethod = \"apt\"").unwrap();
        assert!(parse(&bad, "x.toml")
            .unwrap_err()
            .contains("install.method"));
    }

    #[test]
    fn a_login_moves_only_files_inside_its_home_and_seeds_only_those() {
        // Sign out and Switch account move and remove these as the CLI's user, so a manifest never reaches outside the
        // runtime's home.
        let codex = BUILT_IN[1].1;
        let with = |files: &str| {
            let text = codex.replace("files = [\"auth.json\"]", files);
            assert_ne!(text, codex);
            parse(&toml::from_str(&text).unwrap(), "codex.toml")
        };
        for bad in [
            "/etc/passwd",
            "../auth.json",
            "sub/../../auth.json",
            "sub//auth.json",
            "sub/",
        ] {
            let err = with(&format!("files = [{bad:?}]")).unwrap_err();
            assert!(
                err.contains("login.files names a path inside the runtime's home"),
                "{bad:?}: {err}"
            );
        }
        assert!(with("files = [\"\"]")
            .unwrap_err()
            .contains("login.files must be a list of string"));
        for bad in ["/etc/passwd", "../auth.json"] {
            let err = with(&format!("files = [\"auth.json\"]\nseed = [{bad:?}]")).unwrap_err();
            assert!(
                err.contains("login.seed names a path inside the runtime's home"),
                "{bad:?}: {err}"
            );
        }
        let err = with("files = [\"auth.json\"]\nseed = [\"config.toml\"]").unwrap_err();
        assert!(
            err.contains("login.seed \"config.toml\" is not one of login.files"),
            "{err}"
        );
        let err = with("files = []").unwrap_err();
        assert!(err.contains("login.logout needs login.files"), "{err}");
        let login = with("files = [\"auth.json\", \"sub/state.json\"]\nseed = [\"sub/state.json\"]\nkeychain = [\"darwin\"]").unwrap().login.unwrap();
        assert_eq!(
            (login.files, login.seed, login.keychain),
            (
                vec!["auth.json".to_string(), "sub/state.json".to_string()],
                vec!["sub/state.json".to_string()],
                vec!["darwin".to_string()]
            )
        );
        assert_eq!(
            built_in()["claude-code"].login.as_ref().unwrap().keychain,
            vec!["darwin"]
        );
        assert!(built_in()["codex"]
            .login
            .as_ref()
            .unwrap()
            .keychain
            .is_empty());
    }

    #[test]
    fn versions_compare_by_numbers() {
        assert!(newer("2.1.300", "2.1.299"));
        assert!(!newer("2.1.29", "2.1.299"));
        assert!(!newer("", "1.0.0"));
        assert_eq!(version_key("2026.01.02-abc"), vec![2026, 1, 2]);
    }

    #[test]
    fn state_round_trips_like_python_and_pin_unpin() {
        let dir =
            std::env::temp_dir().join(format!("tico-harness-{}", uuid::Uuid::new_v4().simple()));
        let state = dir.join("harnesses.json");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            &state,
            r#"{"latest": {"codex": "1.2.3"}, "overrides": [], "extra": 1}"#,
        )
        .unwrap();
        let mut h = Harnesses::new(dir.join("tools"), state.clone(), built_in());
        assert_eq!(h.read("latest", "codex"), json!("1.2.3"));
        assert_eq!(h.request("unpin", "codex", "r1").0, "done");
        assert_eq!(
            h.request("pin", "nope", "r2").1,
            "This computer does not know that harness"
        );
        let text = std::fs::read_to_string(&state).unwrap();
        assert_eq!(
            text,
            "{\n  \"checked\": {},\n  \"failed\": {},\n  \"latest\": {\n    \"codex\": \"1.2.3\"\n  },\n  \"overrides\": {\n    \"codex\": {\n      \"pin\": \"\",\n      \"policy\": \"latest\"\n    }\n  }\n}"
        );
        assert_eq!(
            h.policy(&h.manifests["codex"].clone()),
            ("latest".into(), "".into())
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn tools_bin_goes_last_on_path_once() {
        let bin = Path::new("/t/bin");
        assert_eq!(path_with("/usr/bin:/bin", bin), "/usr/bin:/bin:/t/bin");
        assert_eq!(path_with("/usr/bin:/t/bin", bin), "/usr/bin:/t/bin");
    }

    #[test]
    fn tools_bin_goes_first_on_path_once_on_a_machine_tico_owns() {
        let bin = Path::new("/t/bin");
        assert_eq!(path_first("/usr/bin:/bin", bin), "/t/bin:/usr/bin:/bin");
        // A runner restarted by its own update inherits the old order.
        assert_eq!(
            path_first("/usr/bin:/t/bin:/bin", bin),
            "/t/bin:/usr/bin:/bin"
        );
        assert_eq!(path_first("", bin), "/t/bin");
    }

    /// An executable that says `version`, at `exe`. Through `place_download`, so a fork elsewhere can't hold it busy.
    fn fake_cli(exe: &Path, version: &str) {
        std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
        place_download(exe, format!("#!/bin/sh\necho {version}\n").as_bytes()).unwrap();
        std::fs::set_permissions(exe, std::fs::Permissions::from_mode(0o755)).unwrap();
    }

    /// A computer with a stale Claude Code only on PATH and a bot that runs on it: the machine seen live.
    struct Machine {
        dir: PathBuf,
        on_path: PathBuf, // the copy on PATH
        h: Harnesses,
    }

    impl Machine {
        fn new(owned: bool) -> Machine {
            let dir = std::env::temp_dir()
                .join(format!("tico-harness-{}", uuid::Uuid::new_v4().simple()));
            let on_path = dir.join("usr-bin").join("claude");
            fake_cli(&on_path, "2.1.220");
            let mut h = Harnesses::new(dir.join("tools"), dir.join("harnesses.json"), built_in());
            h.manifests.retain(|id, _| id == "claude-code");
            h.search = Some(dir.join("usr-bin").display().to_string());
            if owned {
                h.own();
            }
            h.want(&["claude"], &Vec::<String>::new());
            Machine { dir, on_path, h }
        }

        /// The executable a turn, the readiness check and sign-in would find: the first on the PATH `expose_path` sets.
        fn turn_runs(&self) -> PathBuf {
            crate::env::which(
                "claude",
                &exposed(
                    self.h.search.as_ref().unwrap(),
                    &self.h.bin_dir(),
                    self.h.owned,
                ),
            )
            .unwrap()
        }

        fn managed(&self) -> PathBuf {
            self.h.bin_dir().join("claude")
        }

        /// What a finished install leaves: a checked copy waiting for its switch.
        fn stage(&mut self, version: &str) {
            let copy = self.h.tools.join("claude-code").join(version);
            fake_cli(&copy.join("node_modules/.bin/claude"), version);
            let job = Job {
                kind: "install".into(),
                harness: "claude-code".into(),
                version: String::new(),
                request: String::new(),
                staged: Some((copy, version.into())),
            };
            self.h.staged.insert("claude-code".into(), job);
        }

        /// What the daily check leaves: a newer version, downloaded and checked, waiting for its switch.
        fn stage_daily_update(&mut self, version: &str) {
            self.stage(version);
            self.h.staged.get_mut("claude-code").unwrap().kind = "update".into();
        }

        fn row(&mut self) -> Value {
            self.h.report(&Map::new())["claude-code"].clone()
        }
    }

    impl Drop for Machine {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    #[test]
    fn a_refused_login_reads_failed_on_the_harness_row_and_rejected_only_on_the_runtime() {
        // A turn refused the sign-in (readiness.rs): the backend takes "rejected" on a runtime row only, so a harness
        // row that copied it would fail the whole heartbeat.
        let mut m = Machine::new(false);
        let runtimes = json!({"claude": {"installed": true, "authenticated": "rejected"}});
        let report = m.h.report(runtimes.as_object().unwrap());
        assert_eq!(report["claude-code"]["authenticated"], "failed");
        assert_eq!(runtimes["claude"]["authenticated"], "rejected");
        let ready = json!({"claude": {"authenticated": "ready"}});
        assert_eq!(
            m.h.report(ready.as_object().unwrap())["claude-code"]["authenticated"],
            "ready"
        );
    }

    #[test]
    fn a_path_only_harness_on_a_machine_tico_owns_gets_a_managed_copy_only_if_wanted() {
        let mut m = Machine::new(true);
        assert_eq!(
            m.h.locate(&m.h.manifests["claude-code"].clone()),
            (Some(m.on_path.clone()), "path")
        );
        let job = m.h.next().unwrap();
        assert_eq!(
            (
                job.kind.as_str(),
                job.harness.as_str(),
                job.version.as_str()
            ),
            ("install", "claude-code", "")
        );
        // No bot here runs on it: it is left as it is.
        m.h.want(&Vec::<String>::new(), &Vec::<String>::new());
        assert!(m.h.next().is_none());
    }

    /// The modes of a copy's folders and executable: none may be written once it is read-only.
    fn writable_parts(copy: &Path, exe: &Path) -> Vec<String> {
        let mut parts: Vec<&Path> = exe
            .ancestors()
            .take_while(|p| p.starts_with(copy))
            .collect();
        parts.push(copy);
        parts
            .into_iter()
            .filter(|p| std::fs::symlink_metadata(p).unwrap().permissions().mode() & 0o222 != 0)
            .map(|p| p.display().to_string())
            .collect()
    }

    #[test]
    fn a_read_only_harness_cannot_replace_itself_and_its_old_copy_still_goes() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY; // no `step` here starts a real check
        let id = "claude-code".to_string();
        let mut manifest = m.h.manifests[&id].clone();
        manifest
            .install
            .insert("read_only".into(), toml::Value::Boolean(true));
        m.h.manifests.insert(id.clone(), manifest);
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        assert_eq!(m.turn_runs(), m.managed());
        let first = m.h.tools.join("claude-code").join("2.1.300");
        let exe = first.join("node_modules/.bin/claude");
        assert!(
            writable_parts(&first, &exe).is_empty(),
            "{:?}",
            writable_parts(&first, &exe)
        );
        // What a self-updating CLI does to itself: write over its executable, or put a new one beside it to move in.
        if unsafe { libc::geteuid() } != 0 {
            assert!(std::fs::OpenOptions::new().write(true).open(&exe).is_err());
            assert!(std::fs::write(exe.with_extension("new"), b"#!/bin/sh\n").is_err());
        }
        // It still runs as installed.
        let (code, out) = run(
            exe.as_os_str(),
            &["--version".into()],
            &[],
            VERSION_TIMEOUT_S,
        )
        .unwrap();
        assert_eq!((code, out.trim()), (0, "2.1.300"));
        // Tico's own next version goes in, and the read-only copy it replaces is removed.
        m.stage("2.1.316");
        m.h.step(HashSet::new);
        let second = m.h.tools.join("claude-code").join("2.1.316");
        assert!(!first.exists());
        assert!(writable_parts(&second, &second.join("node_modules/.bin/claude")).is_empty());
        // Turned off: the read-only copy goes too.
        m.h.remove(&m.h.manifests[&id].clone());
        assert!(!m.h.tools.join("claude-code").exists());
    }

    #[test]
    fn a_new_copys_version_check_runs_with_the_harness_env() {
        let dir = std::env::temp_dir().join(format!(
            "tico-version-env-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let exe = dir.join("bin/agy");
        std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
        // An agy that would update itself on this start unless told not to.
        let seen = dir.join("tmpdir");
        // ...and says which temp folder it was given.
        let script = format!(
            "#!/bin/sh\necho \"$TMPDIR\" > {}\n[ \"$AGY_CLI_DISABLE_AUTO_UPDATE\" = true ] && echo 1.5.16 || echo updating\n",
            seen.display()
        );
        place_download(&exe, script.as_bytes()).unwrap();
        std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
        let agy = built_in()["antigravity"].clone();
        let mut h = Harnesses::new(dir.join("tools"), dir.join("harnesses.json"), built_in());
        // A new copy's check before it is sealed, and the check of the installed copy the report and updates make.
        for found in [
            version_of(&agy, &exe, VERSION_TIMEOUT_S),
            h.detect(&agy, &exe, VERSION_TIMEOUT_S),
        ] {
            assert_eq!(found, "1.5.16");
            let tmp = PathBuf::from(std::fs::read_to_string(&seen).unwrap().trim());
            assert_eq!(
                tmp.parent().unwrap(),
                crate::hosts::antigravity::scratch_root()
            );
            assert!(!tmp.exists());
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn only_antigravity_is_installed_read_only() {
        let all = built_in();
        let sealed: Vec<&str> = all
            .values()
            .filter(|m| m.read_only())
            .map(|m| m.id.as_str())
            .collect();
        assert_eq!(sealed, ["antigravity"]);
        let typo = BUILT_IN
            .iter()
            .find(|(n, _)| *n == "antigravity.toml")
            .unwrap()
            .1
            .replace("read_only = true", "read_only = \"yes\"");
        let data: toml::Table = toml::from_str(&typo).unwrap();
        assert!(parse(&data, "antigravity.toml")
            .unwrap_err()
            .contains("install.read_only"));
    }

    #[test]
    fn the_managed_copy_takes_over_between_turns_and_is_then_kept_current() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY; // no `step` here starts a real check
        assert_eq!(m.turn_runs(), m.on_path);
        // Installed while a turn runs: nothing moves under it.
        m.stage("2.1.316");
        m.h.step(|| HashSet::from(["claude".to_string()]));
        assert_eq!(m.turn_runs(), m.on_path);
        let row = m.row();
        assert_eq!(
            (
                &row["source"],
                &row["managed"],
                &row["version"],
                &row["state"]
            ),
            (
                &json!("path"),
                &json!(false),
                &json!("2.1.220"),
                &json!("updating")
            )
        );
        // The turn ended: the turn, the readiness check and the report all see the managed copy.
        m.h.step(HashSet::new);
        assert_eq!(m.turn_runs(), m.managed());
        assert_eq!(
            m.h.locate(&m.h.manifests["claude-code"].clone()),
            (Some(m.managed()), "tools")
        );
        let row = m.row();
        assert_eq!(
            (
                &row["source"],
                &row["managed"],
                &row["version"],
                &row["latest"],
                &row["update_available"]
            ),
            (
                &json!("tools"),
                &json!(true),
                &json!("2.1.316"),
                &json!("2.1.316"),
                &json!(false)
            )
        );
        // The normal check and update apply.
        m.h.check_every = CHECK_EVERY_S;
        assert_eq!(m.h.next().unwrap().kind, "check");
        m.h.section("latest")
            .insert("claude-code".into(), json!("2.1.400"));
        assert_eq!(m.row()["update_available"], json!(true));
        let job = m.h.next().unwrap();
        assert_eq!((job.kind.as_str(), job.version.as_str()), ("update", ""));
    }

    #[test]
    fn a_daily_update_skips_a_known_broken_release_and_says_why() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY; // no `step` here starts a real check
        m.h.manifests.get_mut("claude-code").unwrap().compat =
            crate::cli_compat::Compat::parse("2.1.74", &[">=2.1.400 <2.1.402".into()]).unwrap();
        m.stage("2.1.316");
        m.h.step(HashSet::new);
        assert_eq!(m.turn_runs(), m.managed());
        // The newest release is on the broken list: no update, the installed one stays, and its status says why.
        m.h.section("latest")
            .insert("claude-code".into(), json!("2.1.401"));
        assert!(m.h.next().is_none());
        let row = m.row();
        assert_eq!(
            (&row["version"], &row["update_available"], &row["state"]),
            (&json!("2.1.316"), &json!(false), &json!("idle"))
        );
        assert_eq!(
            row["detail"],
            json!("Claude Code 2.1.401 is a known-broken release (>=2.1.400 <2.1.402); staying on 2.1.316")
        );
        // A newer release that is not broken is taken as usual.
        m.h.section("latest")
            .insert("claude-code".into(), json!("2.1.402"));
        assert_eq!(m.row()["update_available"], json!(true));
        let job = m.h.next().unwrap();
        assert_eq!((job.kind.as_str(), job.version.as_str()), ("update", ""));
        // A pinned harness never updates, so a broken newest release holds nothing back there.
        m.h.section("latest")
            .insert("claude-code".into(), json!("2.1.401"));
        m.h.section("overrides").insert(
            "claude-code".into(),
            json!({"policy": "pinned", "pin": "2.1.316"}),
        );
        assert!(m.h.next().is_none());
        assert_eq!(m.row()["detail"], json!(""));
    }

    #[test]
    fn an_installed_release_below_the_minimum_or_known_broken_is_reported() {
        let mut m = Machine::new(false);
        // A person's own Claude Code on PATH, 2.1.220: never touched, but its status names the problem.
        m.h.manifests.get_mut("claude-code").unwrap().compat =
            crate::cli_compat::Compat::parse("2.1.300", &[]).unwrap();
        let row = m.row();
        assert_eq!(
            (&row["source"], &row["state"]),
            (&json!("path"), &json!("idle"))
        );
        assert_eq!(
            row["detail"],
            json!("Claude Code 2.1.220 is older than 2.1.300, the oldest Tico supports; update it")
        );
        m.h.manifests.get_mut("claude-code").unwrap().compat =
            crate::cli_compat::Compat::parse("2.1.74", &["2.1.220".into()]).unwrap();
        assert!(text_of(&m.row()["detail"]).contains("2.1.220 is a known-broken release (2.1.220)"));
        // Shipped manifests: every entry parses, and a bad one is refused naming the file.
        let all = built_in();
        assert_eq!(all["claude-code"].compat.minimum, "2.1.74");
        assert_eq!(all["codex"].compat.minimum, "0.140.0");
        let bad = BUILT_IN[0]
            .1
            .replace("broken = []", "broken = [\"~2.1.0\"]");
        assert!(parse(&toml::from_str(&bad).unwrap(), "claude-code.toml")
            .unwrap_err()
            .contains("version.minimum or version.broken: \"~2.1.0\" is not a version"));
    }

    #[test]
    fn a_failed_install_keeps_the_path_copy_working_and_backs_off() {
        let mut m = Machine::new(true);
        let job = m.h.next().unwrap();
        assert_eq!(job.kind, "install");
        m.h.job = Some((
            job,
            Arc::new(Mutex::new(Some(
                Err("npm exited 1: no network".to_string()),
            ))),
        ));
        m.h.step(HashSet::new);
        assert!(
            m.h.job.is_none(),
            "nothing is tried again during the back-off"
        );
        assert_eq!(m.turn_runs(), m.on_path);
        let row = m.row();
        assert_eq!(
            (
                &row["installed"],
                &row["source"],
                &row["managed"],
                &row["state"]
            ),
            (
                &json!(true),
                &json!("path"),
                &json!(false),
                &json!("failed")
            )
        );
        assert!(text_of(&row["detail"]).contains("npm exited 1"));
        assert!(m.h.installing("claude").is_none());
        // Tried again once the back-off is over.
        m.h.section("failed").insert(
            "claude-code".into(),
            json!({"at": epoch_s() - RETRY_AFTER_S - 1.0, "error": "x"}),
        );
        assert_eq!(m.h.next().unwrap().kind, "install");
    }

    #[test]
    fn a_failed_install_is_tried_again_in_a_minute_then_backs_off_to_half_an_hour() {
        // npm can publish a CLI's launcher minutes before its native package (Codex 0.175.0 on Dec 9, 0.177.3 on
        // Dec 11): `npm install` succeeds and the copy does not answer --version. The complete release is usually there
        // minutes later, so the computer with no copy of its own asks again soon, backing off while it keeps failing.
        let mut m = Machine::new(true);
        for wait in [
            60.0,
            120.0,
            240.0,
            480.0,
            960.0,
            RETRY_AFTER_S,
            RETRY_AFTER_S,
        ] {
            let job =
                m.h.next()
                    .expect("an install is due once the back-off is over");
            assert_eq!(job.kind, "install");
            m.h.job = Some((
                job,
                Arc::new(Mutex::new(Some(Err(
                    "claude does not answer --version".to_string()
                )))),
            ));
            m.h.step(HashSet::new);
            let failure = m.h.read("failed", "claude-code");
            let ago = |m: &mut Machine, s: f64| {
                let mut f = failure.clone();
                f["at"] = json!(epoch_s() - s);
                m.h.section("failed").insert("claude-code".into(), f);
            };
            ago(&mut m, wait - 5.0);
            assert!(
                m.h.next().is_none(),
                "nothing is tried again during the back-off"
            );
            assert_eq!(m.row()["state"], "failed");
            ago(&mut m, wait + 1.0);
        }

        // The complete release is published: the next try installs it and the failures are forgotten.
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        assert_eq!(m.turn_runs(), m.managed());
        assert!(m.h.read("failed", "claude-code").is_null());

        // A daily update that fails leaves a working copy in place, so it waits the full half hour.
        let job = Job {
            kind: "update".into(),
            harness: "claude-code".into(),
            version: String::new(),
            request: String::new(),
            staged: None,
        };
        m.h.job = Some((job, Arc::new(Mutex::new(Some(Err("x".to_string()))))));
        m.h.step(HashSet::new);
        let mut failure = m.h.read("failed", "claude-code");
        failure["at"] = json!(epoch_s() - RETRY_AFTER_S + 5.0);
        m.h.section("failed").insert("claude-code".into(), failure);
        assert!(m.h.backing_off(&m.h.manifests["claude-code"].clone()));
    }

    #[test]
    fn a_daily_claude_code_update_waits_until_no_session_has_had_a_turn_for_an_hour() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY; // no `step` here starts a real check
        m.stage("2.1.300");
        m.h.step(HashSet::new); // an install goes in at once: no session has a cache to lose
        assert!(m.managed().exists());

        // The daily check downloaded a newer version while a session's cache is still warm: it waits.
        let quiet = Arc::new(Mutex::new(59.0 * 60.0));
        let q = quiet.clone();
        m.h.quiet = Box::new(move |host| {
            assert_eq!(host, "claude");
            *q.lock().unwrap()
        });
        m.stage_daily_update("2.1.316");
        m.h.step(HashSet::new);
        assert!(
            m.h.staged.contains_key("claude-code"),
            "warm: still waiting"
        );
        assert_eq!(
            m.h.detect(&m.h.manifests["claude-code"].clone(), &m.managed(), 15),
            "2.1.300"
        );
        let waiting_since = m.h.read("cold_wait", "claude-code").as_f64().unwrap();
        assert!(epoch_s() - waiting_since < 60.0);

        // A turn running holds it whatever the clock says.
        *quiet.lock().unwrap() = 61.0 * 60.0;
        m.h.step(|| HashSet::from(["claude".to_string()]));
        assert!(m.h.staged.contains_key("claude-code"));

        // An hour with no turn: every cache has expired, so it goes in, and says why.
        let job = m.h.staged["claude-code"].clone();
        assert_eq!(
            m.h.may_switch(&m.h.manifests["claude-code"].clone(), &job)
                .as_deref(),
            Some("no turn on this computer has used it for 61 minutes")
        );
        m.h.step(HashSet::new);
        assert!(!m.h.staged.contains_key("claude-code"));
        assert_eq!(
            m.h.detect(&m.h.manifests["claude-code"].clone(), &m.managed(), 15),
            "2.1.316"
        );
        assert!(
            m.h.read("cold_wait", "claude-code").is_null(),
            "the wait is over"
        );
    }

    #[test]
    fn an_update_downloaded_before_a_restart_is_used_and_other_leftovers_go() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY; // no `step` here starts a real check
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        let root = m.h.tools.join("claude-code");
        let copy = |name: &str, version: &str, checked: bool| {
            let dir = root.join(name);
            fake_cli(&dir.join("node_modules/.bin/claude"), version);
            if checked {
                std::fs::write(dir.join(CHECKED), version).unwrap();
            }
            dir
        };
        // What restarts leave while an update waits: whole copies, one cut off part-way, and an older release.
        let ready = copy("aaaa", "2.1.316", true);
        let older = copy("bbbb", "2.1.310", true);
        let cut_off = copy("cccc", "2.1.316", false);
        let waiting = copy("dddd", "2.1.305", true);
        let manifest = m.h.manifests["claude-code"].clone();

        // The daily update knows the release it is after: nothing is downloaded.
        let staged = stage(&manifest, "", "2.1.316", Some(&waiting), &m.h.tools).unwrap();
        assert_eq!(
            staged,
            json!({"dir": ready.display().to_string(), "version": "2.1.316"})
        );
        assert!(!older.exists() && !cut_off.exists());
        assert!(ready.exists() && waiting.exists());
        assert_eq!(m.h.detect(&manifest, &m.managed(), 15), "2.1.300");
        // So does a pin's exact version.
        assert_eq!(
            stage(&manifest, "2.1.316", "", Some(&waiting), &m.h.tools).unwrap(),
            staged
        );
        // An owner's Update wants the newest there is, so no copy is taken for it.
        assert_eq!(left_over(&manifest, "", Some(&waiting), &root), None);
        assert!(!ready.exists() && waiting.exists());
        assert!(m.managed().exists());
    }

    #[test]
    fn a_daily_update_that_never_finds_cold_sessions_goes_in_after_48_hours_when_no_turn_runs() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY;
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        m.h.quiet = Box::new(|_| 5.0 * 60.0); // a busy computer: some session always had a turn minutes ago
        m.stage_daily_update("2.1.316");
        m.h.step(HashSet::new);
        assert!(m.h.staged.contains_key("claude-code"));

        // Waiting since just under 48 hours (kept in the state file, so a restart does not start it again).
        m.h.section("cold_wait").insert(
            "claude-code".into(),
            json!(epoch_s() - COLD_WAIT_MAX_S + 60.0),
        );
        m.h.step(HashSet::new);
        assert!(m.h.staged.contains_key("claude-code"));

        m.h.section("cold_wait").insert(
            "claude-code".into(),
            json!(epoch_s() - COLD_WAIT_MAX_S - 1.0),
        );
        m.h.step(|| HashSet::from(["claude".to_string()]));
        assert!(
            m.h.staged.contains_key("claude-code"),
            "still never mid-turn"
        );
        let job = m.h.staged["claude-code"].clone();
        assert_eq!(
            m.h.may_switch(&m.h.manifests["claude-code"].clone(), &job)
                .as_deref(),
            Some("no turn running; sessions stayed warm for 48 hours")
        );
        m.h.step(HashSet::new);
        assert!(!m.h.staged.contains_key("claude-code"));
        assert_eq!(
            m.h.detect(&m.h.manifests["claude-code"].clone(), &m.managed(), 15),
            "2.1.316"
        );
    }

    #[test]
    fn an_owners_update_does_not_wait_for_cold_sessions() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY;
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        m.h.quiet = Box::new(|_| 0.0);
        m.stage_daily_update("2.1.316");
        m.h.staged.get_mut("claude-code").unwrap().request = "r1".into();
        m.h.step(HashSet::new);
        assert!(!m.h.staged.contains_key("claude-code"));
        assert_eq!(
            m.h.detect(&m.h.manifests["claude-code"].clone(), &m.managed(), 15),
            "2.1.316"
        );
    }

    #[test]
    fn a_pin_set_while_a_daily_update_waits_drops_that_update() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY;
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        m.h.quiet = Box::new(|_| 5.0 * 60.0); // sessions warm: the update waits
        m.stage_daily_update("2.1.316");
        let copy = m.h.tools.join("claude-code").join("2.1.316");
        m.h.step(HashSet::new);
        assert!(m.h.staged.contains_key("claude-code"));
        assert_eq!(m.h.request("pin", "claude-code", "").0, "done");

        m.h.quiet = Box::new(|_| 61.0 * 60.0); // an hour with no turn
        m.h.step(HashSet::new);
        assert!(!m.h.staged.contains_key("claude-code"));
        assert!(!copy.exists(), "the waiting copy is deleted");
        assert!(m.h.read("cold_wait", "claude-code").is_null());
        assert_eq!(
            m.h.detect(&m.h.manifests["claude-code"].clone(), &m.managed(), 15),
            "2.1.300"
        );
    }

    #[test]
    fn a_turn_marks_its_hosts_warm_when_it_starts_and_ends() {
        let stamp = || {
            LAST_TURN
                .get_or_init(Default::default)
                .lock()
                .unwrap()
                .get("cold-test-host")
                .copied()
        };
        turn_runtimes("cold-test-turn", &["cold-test-host".to_string()]);
        let started = stamp().unwrap();
        assert!(quiet_for("cold-test-host") < 5.0);
        LAST_TURN
            .get_or_init(Default::default)
            .lock()
            .unwrap()
            .insert("cold-test-host".into(), 0.0);
        turn_done("cold-test-turn");
        assert!(stamp().unwrap() >= started, "the end stamps it again");
    }

    /// A server that, on its one request, runs `meanwhile` before it answers `{}`.
    async fn server_that(meanwhile: impl FnOnce() + Send + 'static) -> String {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let _ = socket.read(&mut [0u8; 4096]).await.unwrap();
            meanwhile();
            let reply = "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 2\r\nconnection: close\r\n\r\n{}";
            socket.write_all(reply.as_bytes()).await.unwrap();
        });
        url
    }

    #[tokio::test]
    async fn a_turn_that_starts_while_the_relay_waits_on_the_server_keeps_its_install() {
        let mut m = Machine::new(true);
        m.h.check_every = f64::INFINITY; // no `step` here starts a real check
        m.stage("2.1.300");
        m.h.step(HashSet::new);
        m.stage("2.1.316");
        let old = m.h.tools.join("claude-code").join("2.1.300");
        let spare = Harnesses::new(
            m.dir.join("spare"),
            m.dir.join("spare.json"),
            BTreeMap::new(),
        );
        let tools = Arc::new(Mutex::new(std::mem::replace(&mut m.h, spare)));

        let active: Arc<Mutex<HashSet<String>>> = Default::default();
        let busy = |active: &Arc<Mutex<HashSet<String>>>| {
            let active = active.clone();
            move || crate::harness_tools::busy(&active.lock().unwrap().clone())
        };
        let turn = active.clone();
        let url = server_that(move || {
            turn.lock()
                .unwrap()
                .insert("a-turn-claimed-meanwhile".to_string());
        })
        .await;
        let client = Client::new(&url, "t", 5, 1).unwrap();
        let sign = crate::signin::SignIn::new(&m.dir);
        let mut relay = Relay::new();
        relay
            .tick(&tools, &client, &sign, busy(&active), true)
            .await
            .unwrap();
        assert!(
            old.join("node_modules/.bin/claude").exists(),
            "the turn's install is still there"
        );
        assert!(
            tools.lock().unwrap().staged.contains_key("claude-code"),
            "the new copy waits for the turn"
        );

        // The turn ended: the next tick switches.
        active.lock().unwrap().clear();
        relay
            .tick(&tools, &client, &sign, busy(&active), false)
            .await
            .unwrap();
        assert!(!old.exists());
        assert!(!tools.lock().unwrap().staged.contains_key("claude-code"));
    }

    #[test]
    fn a_persons_machine_or_docker_box_leaves_a_path_install_alone() {
        let mut m = Machine::new(false);
        assert_eq!(
            m.h.locate(&m.h.manifests["claude-code"].clone()),
            (Some(m.on_path.clone()), "path")
        );
        m.h.section("latest")
            .insert("claude-code".into(), json!("2.1.400"));
        assert!(m.h.next().is_none());
        let row = m.row();
        assert_eq!(
            (&row["source"], &row["managed"], &row["update_available"]),
            (&json!("path"), &json!(false), &json!(false))
        );
        // Even with a copy of ours beside it, the person's own still wins.
        m.stage("2.1.316");
        m.h.check_every = f64::INFINITY;
        m.h.step(HashSet::new);
        assert!(m.managed().exists());
        assert_eq!(m.turn_runs(), m.on_path);
        assert_eq!(
            m.h.locate(&m.h.manifests["claude-code"].clone()),
            (Some(m.on_path.clone()), "path")
        );
        // And its daily check keeps the day it was saved with.
        let mut only_ours = Machine::new(false);
        std::fs::remove_file(&only_ours.on_path).unwrap();
        only_ours.stage("2.1.316");
        only_ours.h.check_every = f64::INFINITY;
        only_ours.h.step(HashSet::new);
        only_ours.h.check_every = CHECK_EVERY_S;
        only_ours
            .h
            .section("checked")
            .insert("claude-code".into(), json!(epoch_s()));
        only_ours.h.save();
        let mut again = Harnesses::new(
            only_ours.h.tools.clone(),
            only_ours.dir.join("harnesses.json"),
            only_ours.h.manifests.clone(),
        );
        again.search = only_ours.h.search.clone();
        assert!(again.next().is_none());
    }

    #[test]
    fn a_wake_on_a_machine_tico_owns_checks_at_once_whatever_was_saved() {
        let mut m = Machine::new(true);
        std::fs::remove_file(&m.on_path).unwrap();
        m.stage("2.1.316");
        m.h.check_every = f64::INFINITY;
        m.h.step(HashSet::new);
        for saved in [epoch_s(), epoch_s() + 90.0 * 86400.0] {
            // Checked minutes before the sleep, or by a clock ahead of this one.
            m.h.section("checked")
                .insert("claude-code".into(), json!(saved));
            m.h.save();
            let mut woken = Harnesses::new(
                m.h.tools.clone(),
                m.dir.join("harnesses.json"),
                m.h.manifests.clone(),
            );
            woken.search = m.h.search.clone();
            woken.own();
            assert_eq!(woken.next().unwrap().kind, "check");
        }
        // A wake's check that fails is asked again soon, not tomorrow.
        m.h.check_every = CHECK_EVERY_S;
        let manifest = m.h.manifests["claude-code"].clone();
        let check = Job {
            kind: "check".into(),
            harness: "claude-code".into(),
            version: String::new(),
            request: String::new(),
            staged: None,
        };
        m.h.failed(&manifest, &check, "npm view failed");
        assert!(m.h.next().is_none());
        let at = m.h.read("checked", "claude-code").as_f64().unwrap();
        m.h.section("checked")
            .insert("claude-code".into(), json!(at - RETRY_AFTER_S - 1.0));
        assert_eq!(m.h.next().unwrap().kind, "check");
    }

    #[test]
    fn automatic_keys_wait_for_both_choices_and_assignments_in_either_order() {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        let make = || Harnesses::new(root.join("tools"), root.join("state"), built_in());
        let mut h = make();
        assert_eq!(
            h.read_choices(&json!({"choices":{"claude-code":false}})),
            None
        );
        h.want(&["codex"], &["claude"]);
        assert_eq!(h.key_policy(), Some(HashSet::from(["claude".to_string()])));
        h.want(&["claude"], &["codex"]);
        assert_eq!(h.key_policy(), Some(HashSet::new()));
        let mut legacy = make();
        legacy.want(&["codex"], &["claude"]);
        assert_eq!(legacy.read_choices(&json!({"choices":"bad"})), None);
        assert_eq!(
            legacy.read_choices(&json!({"actions":[]})),
            Some(HashSet::new())
        );
    }

    #[test]
    fn task_models_require_their_runtime_until_cleared_even_when_switched_off() {
        let dir = std::env::temp_dir().join(format!(
            "tico-task-runtime-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let mut h = Harnesses::new(dir.join("tools"), dir.join("harnesses.json"), built_in());
        h.choose(json!({"antigravity": false}).as_object().unwrap());
        // Asked through a handle of its own, which needs no hold on the installer.
        let choices = h.choices.clone();
        assert!(off(&choices, "antigravity") && !off(&choices, "codex"));
        let mut rows = vec![
            json!({"config": {"runtime": "claude", "fallback": {"harness": "codex", "model": "gpt-6.1-sol"},
                                             "task_model": {"runtime": "antigravity", "harness": "antigravity", "model": "gemini-4-neon"}}}),
        ];
        let runtimes = crate::relays::harness_runtimes(&rows);
        assert_eq!(
            runtimes,
            HashSet::from(["claude".into(), "codex".into(), "antigravity".into()])
        );
        let required: Vec<String> = runtimes.into_iter().collect();
        assert!(h
            .want(&required, &Vec::<String>::new())
            .contains("antigravity"));
        assert!(!h.turned_off("antigravity"));
        h.manifests.retain(|id, _| id == "antigravity");
        h.manifests.get_mut("antigravity").unwrap().executable =
            format!("tico-missing-{}", uuid::Uuid::new_v4().simple());
        let job = h.next().unwrap();
        assert_eq!(
            (job.kind.as_str(), job.harness.as_str()),
            ("install", "antigravity")
        );
        rows[0]["config"]
            .as_object_mut()
            .unwrap()
            .remove("task_model");
        let required: Vec<String> = crate::relays::harness_runtimes(&rows).into_iter().collect();
        assert!(!h
            .want(&required, &Vec::<String>::new())
            .contains("antigravity"));
        assert!(h.turned_off("antigravity"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn gateway_turns_prepare_their_harness_without_installing_other_company_providers() {
        let dir =
            std::env::temp_dir().join(format!("tico-harness-{}", uuid::Uuid::new_v4().simple()));
        let mut h = Harnesses::new(dir.join("tools"), dir.join("harnesses.json"), built_in());
        let rows = vec![json!({"config": {"runtime": "claude"}})];
        let runtimes = crate::relays::harness_runtimes(&rows);
        let company = json!({"default_runtime": "codex", "gateway_runtime": "pi", "enabled_providers": ["google"]});
        let defaults = crate::relays::harness_defaults(&runtimes, &company, true);
        let required: Vec<String> = runtimes.iter().cloned().collect();
        assert_eq!(
            h.want(&required, &defaults),
            HashSet::from(["claude-code".into(), "pi".into()])
        );
        // Missing Pi becomes an install job, before any bot can claim its Gateway turn.
        h.manifests.retain(|id, _| id == "pi");
        h.manifests.get_mut("pi").unwrap().executable =
            format!("tico-missing-{}", uuid::Uuid::new_v4().simple());
        let job = h.next().unwrap();
        assert_eq!((job.kind.as_str(), job.harness.as_str()), ("install", "pi"));
        h.choose(json!({"pi": false}).as_object().unwrap());
        assert!(!h.wanted.contains("pi"));
        assert!(crate::relays::harness_defaults(&runtimes, &company, false).is_empty());
        assert!(crate::relays::harness_defaults(&runtimes, &json!({}), true).is_empty());
        assert_eq!(
            crate::relays::harness_defaults(&HashSet::new(), &company, true),
            vec!["codex", "pi"]
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
