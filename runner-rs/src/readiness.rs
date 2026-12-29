//! What the heartbeat says about this computer (`runtime_readiness`, `preflight` and `readiness` in
//! the old Python runner). Only the checks the chat path needs: runtime install, version, sign-in and models for
//! Claude, Codex, Antigravity and Pi, and per bot its repository, AGENT.md and bot.yaml. The server gates claims on these rows.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use tokio::sync::Notify;

use crate::client::Client;
use crate::config::Config;
use crate::env::{which, Env};
use crate::profiles::{self, Profile};
use crate::signin::{self, SignIn};
use crate::util::text_of;

pub const NO_RUNTIME: &str = "No AI provider is chosen: the owner picks providers and a default model in Settings > Providers";

/// Read both pipes before reaping the leader. A helper keeping a pipe open
/// still counts against the timeout, and the group number cannot be reused.
pub(crate) async fn probe_output(
    cmd: &mut tokio::process::Command,
    wait: Duration,
) -> Result<std::io::Result<std::process::Output>, tokio::time::error::Elapsed> {
    use std::process::{Output, Stdio};
    use tokio::io::AsyncReadExt;

    struct Probe(tokio::process::Child);
    impl Probe {
        fn kill_group(&self) {
            if let Some(pid) = self.0.id().filter(|&pid| pid > 0) {
                // SAFETY: the unreaped child leads the group created below.
                unsafe { libc::killpg(pid as i32, libc::SIGKILL) };
            }
        }
    }
    impl Drop for Probe {
        fn drop(&mut self) {
            self.kill_group();
        }
    }

    let child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0)
        .kill_on_drop(true)
        .spawn();
    let mut probe = match child {
        Ok(child) => Probe(child),
        Err(e) => return Ok(Err(e)),
    };
    let result = tokio::time::timeout(wait, async {
        let child = &mut probe.0;
        let (mut stdout, mut stderr) = (vec![], vec![]);
        tokio::try_join!(
            child.stdout.as_mut().unwrap().read_to_end(&mut stdout),
            child.stderr.as_mut().unwrap().read_to_end(&mut stderr)
        )?;
        Ok(Output {
            status: child.wait().await?,
            stdout,
            stderr,
        })
    })
    .await;
    if result.is_err() {
        probe.kill_group();
        // Let the leader exit before the caller removes its scratch directory.
        // A process stuck in kernel I/O must not stall readiness indefinitely.
        let _ = tokio::time::timeout(Duration::from_secs(2), probe.0.wait()).await;
    }
    result
}

/// Run in `env` (a profile's homes) when given. Err(true) is a timeout, Err(false) a command that did not start.
async fn run_env(
    runtime: &str,
    argv: &[&str],
    timeout_s: u64,
    env: Option<&Env>,
) -> Result<(bool, String, String), bool> {
    let mut cmd = crate::isolation::command(argv[0]);
    cmd.args(&argv[1..]);
    if let Some(env) = env {
        cmd.env_clear().envs(env);
    }
    let _scratch = if runtime == "antigravity" {
        let scratch = crate::hosts::antigravity::scratch("probe").map_err(|_| false)?;
        cmd.env("TMPDIR", scratch.path());
        Some(scratch)
    } else {
        None
    };
    let out = probe_output(&mut cmd, Duration::from_secs(timeout_s))
        .await
        .map_err(|_| true)?
        .map_err(|_| false)?;
    Ok((
        out.status.success(),
        String::from_utf8_lossy(&out.stdout).into(),
        String::from_utf8_lossy(&out.stderr).into(),
    ))
}

fn executable(runtime: &str) -> Option<PathBuf> {
    which(
        &crate::harness_tools::executable_for(runtime),
        &std::env::var("PATH").unwrap_or_default(),
    )
}

pub fn codex_models(home: Option<PathBuf>) -> Vec<String> {
    let home = home.unwrap_or_else(|| {
        std::env::var("CODEX_HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|_| {
                PathBuf::from(std::env::var("HOME").unwrap_or_default()).join(".codex")
            })
    });
    let Ok(text) = std::fs::read_to_string(home.join("models_cache.json")) else {
        return vec![];
    };
    let value: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
    let mut slugs: Vec<String> = value["models"]
        .as_array()
        .map(|rows| {
            rows.iter()
                .filter_map(|r| r["slug"].as_str())
                .filter(|s| !s.is_empty())
                .map(String::from)
                .collect()
        })
        .unwrap_or_default();
    slugs.sort();
    slugs.dedup();
    slugs
}

/// One runtime's row: installed, signed in, version, models, controls, detail, goals, commands. With a
/// profile, every check runs in that profile's home and no shared key signs it in.
#[cfg(test)]
pub async fn runtime_readiness(
    runtime: &str,
    sign: &SignIn,
    client: &Client,
    assignments: &[Value],
    profile: Option<&Profile>,
) -> Map<String, Value> {
    runtime_readiness_from(runtime, sign, client, assignments, profile, None).await
}

/// `runtime_readiness`, given the row the last probe left for this login: its goals and commands stand while the
/// installed version is the same, since they depend on the version alone.
async fn runtime_readiness_from(
    runtime: &str,
    sign: &SignIn,
    client: &Client,
    assignments: &[Value],
    profile: Option<&Profile>,
    previous: Option<&Map<String, Value>>,
) -> Map<String, Value> {
    let caps = crate::harness_tools::caps(runtime);
    let exe = if crate::harness_tools::runtimes()
        .iter()
        .any(|r| r == runtime)
    {
        executable(runtime)
    } else {
        None
    };
    let mut process: Env = std::env::vars().collect();
    if profile.is_some_and(|p| !p.share_operator) {
        for key in crate::harness_tools::api_key_env(runtime) {
            process.remove(&key);
        }
    }
    process.extend(crate::harness_tools::env_for(runtime));
    let env: Option<Env> =
        Some(profile.map_or_else(|| process.clone(), |p| p.environment(runtime, &process)));
    let env = env.as_ref();
    let mut version = String::new();
    let mut stamp = None;
    let heard = std::sync::Mutex::new(None);
    let (authenticated, detail) = match &exe {
        None => ("missing", "Runtime executable is not on PATH".to_string()),
        Some(path) => {
            let state = sign_in_state(
                runtime,
                &caps,
                path,
                sign,
                client,
                assignments,
                profile,
                env,
                &heard,
            )
            .await;
            // The version probe runs with the manifest's [env] (an auto-updater's off switch) and no colour codes.
            let mut quiet = env.cloned().unwrap_or_else(crate::env::process_environment);
            quiet.extend(crate::harness_tools::env_for(runtime));
            quiet.insert("NO_COLOR".into(), "1".into());
            let p = path.to_string_lossy().to_string();
            // Claude Code is given T3 Code's 20 s to answer; read as no version, its turns would lose their features.
            let wait = if runtime == "claude" {
                crate::hosts::claude::VERSION_WAIT.as_secs()
            } else if runtime == "antigravity" {
                15
            } else {
                5
            };
            // The file is stamped before it answers, so one replaced meanwhile is read again at the turn's start.
            stamp = crate::hosts::version_stamp(runtime);
            if let Ok((true, out, err)) =
                run_env(runtime, &[&p, "--version"], wait, Some(&quiet)).await
            {
                let text = if out.trim().is_empty() { err } else { out };
                version = text
                    .trim()
                    .lines()
                    .next()
                    .unwrap_or_default()
                    .chars()
                    .take(100)
                    .collect();
            }
            state
        }
    };
    // A host's per-version facts (Claude Code's features) are read here, when its version is new, so a turn starts no
    // process for them.
    if exe.is_some() {
        crate::hosts::note_version(runtime, &version, stamp).await;
    }
    let models: Vec<String> = if caps.model_list == "host" {
        crate::hosts::models(runtime, profile, &version)
    } else {
        vec![]
    };
    let mut row = Map::new();
    // Which key signs the computer's own login in, by name and where it is kept; never its value.
    if let Some((name, source)) = sign
        .key_source(runtime)
        .filter(|_| profile.is_none() && authenticated == "ready")
    {
        if detail == format!("Signed in with {name}") || detail.contains("API key") {
            row.insert("key".into(), json!({"name": name, "source": source}));
        }
    }
    // The account only beside a sign-in the check just confirmed; a signed-out login forgets it.
    let account_key = profile.map(|p| p.name.clone()).unwrap_or_default();
    if authenticated == "ready" && !caps.account.is_empty() {
        let stored = crate::accounts::without_keys(
            env.cloned().unwrap_or_else(crate::env::process_environment),
        );
        crate::accounts::refresh_in_background(&account_key, runtime, stored);
        if let Some(account) = crate::accounts::account(&account_key, runtime) {
            row.insert("account".into(), account);
        }
    } else if authenticated == "missing" {
        crate::accounts::forget(&account_key, runtime);
        crate::profiles::forget_windows(&account_key, runtime);
        crate::hosts::forget_reported_models(runtime, &account_key);
    }
    row.insert("installed".into(), json!(exe.is_some()));
    row.insert("authenticated".into(), json!(authenticated));
    row.insert("version".into(), json!(version));
    row.insert("models".into(), json!(models));
    // `model_list = "command"`: the sign-in check's own output lists the models, so no second process runs. A signed-in
    // list that reads as none (a changed format) is not sent: it would take every model off the server's pickers.
    let listed = heard.into_inner().unwrap_or_default();
    if let Some(text) = listed.filter(|_| caps.model_list == "command" && authenticated == "ready")
    {
        let rows = crate::hosts::listed_models(runtime, &text);
        if !rows.is_empty() {
            row.insert("listed_models".into(), json!(rows));
        }
    }
    // `model_report = "initialize"`: a signed-in CLI asked for its models without a turn; none is not sent either. Not
    // where a key the app gave signs its turns in (execute/launch.rs turn_key): asked without that key, the CLI would
    // list another login's models or none, so the server's table stands.
    let turn_keyed = profile.is_none_or(|p| p.share_operator)
        && sign.key_source(runtime).is_some_and(|(name, source)| {
            source == "computer" || detail == format!("Signed in with {name}")
        });
    if let Some(path) = exe
        .as_ref()
        .filter(|_| caps.model_report == "initialize" && authenticated == "ready" && !turn_keyed)
    {
        let rows = crate::hosts::reported_models(runtime, path, &account_key, &version, env).await;
        if !rows.is_empty() {
            row.insert("listed_models".into(), json!(rows));
        }
    }
    row.insert(
        "controls".into(),
        if exe.is_some() {
            json!(["interrupt", "new-session"])
        } else {
            json!([])
        },
    );
    row.insert("detail".into(), json!(detail));
    // Kept from the last probe while the version is the same; read again only when it changed (or on the first probe).
    let kept =
        previous.filter(|p| !version.is_empty() && p["version"].as_str() == Some(version.as_str()));
    match kept {
        Some(p) => {
            row.insert(
                "goals".into(),
                p.get("goals").cloned().unwrap_or(json!(false)),
            );
            row.insert(
                "commands".into(),
                p.get("commands").cloned().unwrap_or(json!([])),
            );
        }
        None => row.extend(crate::goals::capabilities(runtime, exe.as_deref(), &version).await),
    }
    row
}

/// Whether `runtime`'s CLI at `path` is signed in, and how, by its manifest's `sign_in_status` and key capabilities.
/// A computer key the CLI reads from each turn's environment (`api_key_in_turn`) wins over a stored login; a key the
/// CLI turns into a login (`api_key_login`) is logged in with when the probe says signed out; any other computer key
/// counts as the sign-in once the probe has said no. A profile is judged on its own login alone.
#[allow(clippy::too_many_arguments)]
async fn sign_in_state(
    runtime: &str,
    caps: &crate::harness_tools::Capabilities,
    path: &Path,
    sign: &SignIn,
    client: &Client,
    assignments: &[Value],
    profile: Option<&Profile>,
    env: Option<&Env>,
    heard: &std::sync::Mutex<Option<String>>,
) -> (&'static str, String) {
    let status = &caps.sign_in_status;
    let name = crate::harness_tools::name_for(runtime);
    let missing = if status.missing_detail.is_empty() {
        format!("{name} login required")
    } else {
        status.missing_detail.clone()
    };
    let timed_out = if profile.is_some() {
        "unknown"
    } else {
        "failed"
    };
    let account_key = profile.map(|p| p.name.clone()).unwrap_or_default();
    let computer_key = caps.api_keys == "computer";
    // A key from the app is asked for again while it signs the runtime in, so one replaced or cleared there arrives.
    let from_app = |sign: &SignIn| {
        sign.key_source(runtime)
            .is_some_and(|(_, source)| source != "terminal")
    };
    let mut changed = false;
    if computer_key
        && profile.is_none()
        && (from_app(sign) || (status.check != "command" && status.check != "json"))
    {
        changed = sign.team_model_keys(client, runtime).await;
    }
    // A key added for this computer in the app signs in a CLI that reads it on each turn (execute.rs turn_key), in
    // place of any login of its own.
    let own_key = computer_key
        && caps.api_key_login.is_empty()
        && sign
            .key_source(runtime)
            .is_some_and(|(_, source)| source == "computer");
    if (caps.api_key_in_turn || own_key) && profile.is_none_or(|p| p.share_operator) {
        if profile.is_some() {
            sign.team_model_keys(client, runtime).await;
        }
        if let Some((key, _)) = sign.headless_secret(runtime) {
            return ("ready", format!("Signed in with {key}"));
        }
    }
    let p = path.to_string_lossy().to_string();
    let argv = |args: &[String]| -> Vec<String> {
        std::iter::once(p.clone())
            .chain(args.iter().cloned())
            .collect()
    };
    let timeout = if status.timeout_s > 0 {
        status.timeout_s
    } else {
        15
    };
    // Ok(Some(detail)) signed in; Ok(None) signed out; Err(true) timed out; Err(false) could not be checked.
    let probe = || async {
        let argv = argv(&status.args);
        let argv: Vec<&str> = argv.iter().map(String::as_str).collect();
        match status.check.as_str() {
            "command" => match run_env(runtime, &argv, timeout, env).await {
                Ok((ok, out, err)) => {
                    let output = format!("{out}\n{err}").trim().to_lowercase();
                    let signed = ok
                        && output.contains(&status.ready)
                        && (status.not_ready.is_empty() || !output.contains(&status.not_ready));
                    if signed && caps.model_list == "command" && caps.model_list_args == status.args
                    {
                        *heard.lock().unwrap() = Some(out.clone());
                    }
                    Ok(signed.then(|| {
                        if output.contains("api key") {
                            "Signed in with an API key".to_string()
                        } else {
                            status.ready_detail.clone()
                        }
                    }))
                }
                Err(e) => Err(e),
            },
            "json" => {
                // A sign-in or sign-out while this runs (accounts::forget) makes its account stale: it is then not kept.
                let since = crate::accounts::read_started(&account_key, runtime);
                let ran = run_env(runtime, &argv, timeout, env).await;
                match &ran {
                    Err(true) => Err(true),
                    _ => match ran
                        .ok()
                        .and_then(|(_, out, _)| serde_json::from_str::<Value>(&out).ok())
                        .filter(|v| v.is_object())
                    {
                        None => Err(false),
                        Some(s) if s[&status.field] == true => {
                            if caps.account == "status-json" {
                                match crate::accounts::from_status_json(&s) {
                                    Some(account) => {
                                        crate::accounts::keep_if_current(
                                            &account_key,
                                            runtime,
                                            since,
                                            || {
                                                crate::accounts::remember(
                                                    &account_key,
                                                    runtime,
                                                    account,
                                                )
                                            },
                                        );
                                    }
                                    None => {
                                        crate::accounts::forget_if_current(
                                            &account_key,
                                            runtime,
                                            since,
                                        );
                                    }
                                }
                            }
                            let method = text_of(&s[&status.method_field]);
                            Ok(Some(if method.is_empty() {
                                status.ready_detail.clone()
                            } else {
                                format!("Signed in with {method}")
                            }))
                        }
                        Some(_) => Ok(None),
                    },
                }
            }
            _ => Err(false),
        }
    };
    match status.check.as_str() {
        "bot-key" => return crate::hosts::bot_key_sign_in(runtime, assignments),
        "none" => {
            return (
                "unknown",
                "Authentication cannot be checked without starting the runtime".into(),
            )
        }
        _ => {}
    }
    let mut result = probe().await;
    if profile.is_none() && computer_key {
        let signed = matches!(result, Ok(Some(_)));
        if !signed {
            changed |= sign.team_model_keys(client, runtime).await;
        }
        // A box with an API key and no browser: sign in once, for the bots that use this runtime, or with the key the
        // app gave this computer or every computer. A key that changed in the app replaces the login an older key
        // made, never a browser or subscription login. Never into a profile's own home.
        let by_key =
            matches!(&result, Ok(Some(detail)) if detail.to_lowercase().contains("api key"));
        if result.is_ok()
            && (!signed || (changed && by_key))
            && !caps.api_key_login.is_empty()
            && sign.headless_secret(runtime).is_some()
            && (from_app(sign) || signin::assigned(assignments, runtime))
        {
            if changed {
                sign.retry_key_login(runtime);
            }
            if sign.key_login(runtime, path).await {
                result = probe().await;
            }
        }
    }
    if let Ok(Some(detail)) = result {
        // A ChatGPT login the status check reads as signed in from its file alone: the app server, which tries the
        // login, has the last word (T3 Code's `account/read`), so a dead refresh token reads missing, not ready.
        if caps.account == "app-server" && detail == status.ready_detail {
            let stored = crate::accounts::without_keys(
                env.cloned().unwrap_or_else(crate::env::process_environment),
            );
            let wait = Duration::from_secs(timeout.max(15));
            if crate::accounts::app_server_signed_out(path, &stored, wait).await == Some(true) {
                return ("missing", missing);
            }
        }
        return ("ready", detail);
    }
    // A key in the environment, `_shared.env` or the company's file signs the CLI in on a headless box even when the
    // status says otherwise; a profile has only its own login.
    if computer_key && caps.api_key_login.is_empty() && profile.is_none() {
        if let Some((key, _)) = sign.headless_secret(runtime) {
            return ("ready", format!("Signed in with {key}"));
        }
    }
    match result {
        Err(true) => (timed_out, format!("{name} sign-in check timed out")),
        Err(false) => ("failed", format!("{name} sign-in could not be checked")),
        _ => ("missing", missing),
    }
}

fn order(row: &Value) -> usize {
    let a = text_of(&row["authenticated"]);
    profiles::SIGN_IN_ORDER
        .iter()
        .position(|s| *s == a)
        .unwrap_or(profiles::SIGN_IN_ORDER.len())
}

fn joined(rows: &Map<String, Value>) -> String {
    let parts: Vec<String> = rows
        .iter()
        .map(|(name, row)| {
            if name.is_empty() {
                text_of(&row["detail"])
            } else {
                format!("{name}: {}", text_of(&row["detail"]))
            }
        })
        .collect();
    parts.join("; ").chars().take(500).collect()
}

/// The logins a runtime's rows are read for: each profile the bots on it use, or the computer's own login alone
/// (named by profile, "" for the computer's own). The probe and the composition both read them from here.
fn logins(
    config: &Config,
    assignments: &[Value],
    computer_logins: bool,
    runtime: &str,
) -> BTreeMap<String, Option<Profile>> {
    let mut used: BTreeMap<String, Option<Profile>> = Default::default();
    if computer_logins {
        let own = profiles::computer_login(&config.data);
        used.insert(
            own.as_ref().map(|p| p.name.clone()).unwrap_or_default(),
            own,
        );
    } else {
        for entry in assignments {
            let requested = text_of(&entry["profile"]);
            let profile = profiles::assignment_profile(&config.data, entry, false);
            if text_of(&entry["config"]["runtime"]) == runtime
                && (profile.is_some() || requested.is_empty())
            {
                used.entry(profile.as_ref().map(|p| p.name.clone()).unwrap_or_default())
                    .or_insert(profile);
            }
        }
    }
    used
}

/// One probe result per runtime and login: (runtime, profile name, "" for the computer's own login).
pub type Rows = BTreeMap<(String, String), Map<String, Value>>;

/// What a probe reads besides the sign-in state: the runtimes the bots use, the logins used on each with the folder and
/// sharing its environment is built from, each runtime's bot-key sign-in (read from the bots' grants), the config
/// entries that pick the logins (`profiles`, `default_profile`, `bot_profiles`), and the server's word on a data problem
/// (fallback.rs). A change in any of them asks for a probe (runner.rs).
pub fn probe_inputs(config: &Config, assignments: &[Value], computer_logins: bool) -> String {
    let mut parts = vec![
        format!("computer_logins={computer_logins}"),
        format!(
            "server_takes_data_problem={}",
            crate::fallback::server_takes_data_problem()
        ),
    ];
    for key in ["profiles", "default_profile", "bot_profiles"] {
        parts.push(format!(
            "{key}={}",
            config
                .data
                .get(key)
                .map(|v| v.to_string())
                .unwrap_or_default()
        ));
    }
    for runtime in crate::harness_tools::runtimes() {
        let used = logins(config, assignments, computer_logins, &runtime);
        let names: Vec<String> = used
            .iter()
            .map(|(name, profile)| match profile {
                Some(p) => format!(
                    "{name:?}@{}:share={}",
                    p.directory.display(),
                    p.share_operator
                ),
                None => format!("{name:?}"),
            })
            .collect();
        parts.push(format!(
            "{runtime} assigned={} logins={names:?} bot_key={:?}",
            crate::signin::assigned(assignments, &runtime),
            crate::hosts::bot_key_sign_in(&runtime, assignments)
        ));
    }
    parts.join("\n")
}

/// Probes every runtime's logins. This is the only place that starts a runtime for its version or sign-in, or asks the
/// hub for a key; the heartbeat never calls it (runner.rs keeps its rows). `previous` is the last probe's rows, whose
/// commands stand while a version is unchanged. Returns the rows and the inputs they were taken with.
pub async fn probe_all(
    config: &Config,
    sign: &SignIn,
    client: &Client,
    assignments: &[Value],
    computer_logins: bool,
    previous: &Rows,
) -> (Rows, String) {
    // Read before the first check: an input that changes while the probe runs is then not in the signature these rows
    // carry, so the next pass sees the difference and probes again (runner.rs probe_now asks for one at once).
    let inputs = probe_inputs(config, assignments, computer_logins);
    let mut rows = Rows::new();
    for runtime in crate::harness_tools::runtimes() {
        let used = logins(config, assignments, computer_logins, &runtime);
        let targets: Vec<(String, Option<Profile>)> = if used.keys().all(|k| k.is_empty()) {
            vec![(String::new(), None)]
        } else {
            used.into_iter().collect()
        };
        for (name, profile) in targets {
            let before = previous.get(&(runtime.clone(), name.clone()));
            let row = runtime_readiness_from(
                &runtime,
                sign,
                client,
                assignments,
                profile.as_ref(),
                before,
            )
            .await;
            rows.insert((runtime.clone(), name), row);
        }
    }
    (rows, inputs)
}

/// When the probe last ran, and whether an event asked for one since. The timer is `PROBE_EVERY`; events are `request`.
#[derive(Default)]
pub struct Schedule {
    last: Option<Instant>,
    requested: bool,
}

/// How long the readiness rows stand when nothing changes: the owner's schedule (a plain timer, not a memo).
pub const PROBE_EVERY: Duration = Duration::from_secs(600);

impl Schedule {
    pub fn request(&mut self) {
        self.requested = true;
    }

    /// Whether a probe is due now: an event asked for one, or the timer has run out. Never before the first probe, which
    /// the start-up pass runs itself.
    pub fn due(&self, now: Instant) -> bool {
        self.requested
            || self
                .last
                .is_some_and(|t| now.duration_since(t) >= PROBE_EVERY)
    }

    pub fn ran(&mut self, now: Instant) {
        self.requested = false;
        self.last = Some(now);
    }

    pub fn ran_before(&self) -> bool {
        self.last.is_some()
    }

    /// How long the probe loop may sleep before the timer makes a probe due; None until the first probe has run.
    pub fn wait(&self, now: Instant) -> Option<Duration> {
        self.last
            .map(|t| (t + PROBE_EVERY).saturating_duration_since(now))
    }
}

/// The last probe's rows, the inputs they were taken with, and the schedule.
#[derive(Default)]
pub struct Probed {
    pub rows: Rows,
    pub inputs: String,
    pub schedule: Schedule,
}

static WAKE: OnceLock<Notify> = OnceLock::new();

/// The probe loop's wake-up (runner.rs).
pub fn wake() -> &'static Notify {
    WAKE.get_or_init(Notify::new)
}

/// Every request so far (`requests`, for the tests that a finished action asked for a probe).
static REQUESTS: AtomicUsize = AtomicUsize::new(0);

/// An event that changes what a probe reads (an install or update finished, a sign-in or sign-out, a credential changed)
/// asks for a probe now rather than at the next scheduled one. A request made while a probe runs keeps its notice, so
/// the next wait ends at once and one more probe runs after it. Several before a wait make one probe.
pub fn request_probe() {
    REQUESTS.fetch_add(1, Ordering::SeqCst);
    wake().notify_one();
}

#[cfg(test)]
pub fn requests() -> usize {
    REQUESTS.load(Ordering::SeqCst)
}

/// Waits until a probe is due: an event has asked for one (`wake`), or the timer has run out. Events before the probe
/// runs are one probe, since `wake` keeps one pending notice. It returns without probing, and whether an event asked
/// (the caller probes and records it with `Schedule::ran`).
pub async fn wait_due(probed: &std::sync::Mutex<Probed>, wake: &Notify) -> bool {
    loop {
        // Before the first probe the wait is a full window; a start-up probe may land in it, and the next wait then runs
        // to the timer from that probe.
        let after = probed
            .lock()
            .unwrap()
            .schedule
            .wait(Instant::now())
            .unwrap_or(PROBE_EVERY);
        let woken = tokio::select! {
            _ = wake.notified() => true,
            _ = tokio::time::sleep(after) => false,
        };
        let mut probed = probed.lock().unwrap();
        if woken {
            probed.schedule.request();
            return true;
        }
        if probed.schedule.due(Instant::now()) {
            return false;
        }
    }
}

/// Readiness per runtime, and per subscription profile for the profiles in use (service.py runtime_report): the
/// runtime row reports the profile that needs attention first and carries every profile's row under `profiles`.
/// A sign-in the provider refused on a real turn shows as `rejected` until its credentials change.
/// Composed from the last probe's `rows`, so it starts no process and reads no sign-in; a login the probe has not
/// read yet is left out until the next probe (runner.rs asks for one).
pub fn runtime_report(
    config: &Config,
    sign: &SignIn,
    assignments: &[Value],
    computer_logins: bool,
    rows: &Rows,
) -> Map<String, Value> {
    let mut report = Map::new();
    for runtime in crate::harness_tools::runtimes() {
        let runtime = runtime.as_str();
        let used = logins(config, assignments, computer_logins, runtime);
        let mut targets = Map::new();
        let names: Vec<String> = if used.keys().all(|k| k.is_empty()) {
            vec![String::new()]
        } else {
            used.keys().cloned().collect()
        };
        for name in names {
            if let Some(row) = rows.get(&(runtime.to_string(), name.clone())) {
                targets.insert(name, Value::Object(row.clone()));
            }
        }
        for (name, status) in targets.iter_mut() {
            let profile = used.get(name).cloned().flatten();
            // The account is read live (accounts.rs), not the copy the probe stored, and only beside a sign-in the probe
            // confirmed, as before: a row that is not ready shows none, even a read that finished after a sign-out.
            let account = if status["authenticated"] == "ready" {
                crate::accounts::account(name, runtime)
            } else {
                None
            };
            let fields = status.as_object_mut().unwrap();
            match account {
                Some(account) => fields.insert("account".into(), account),
                None => fields.remove("account"),
            };
            // A profile whose turns use the computer's own login on this runtime (`share_operator`): the server holds
            // that login once, not once per name (backend/login_holds.py canonical). Only to a server that keeps
            // login holds, since an older one refuses a field it does not know.
            if !name.is_empty()
                && crate::fallback::server_keeps_holds()
                && crate::fallback::login(runtime, profile.as_ref()).is_some_and(|l| l.is_empty())
            {
                status
                    .as_object_mut()
                    .unwrap()
                    .insert("shared_login".into(), json!(true));
            }
            if status["installed"] != true {
                continue;
            }
            // No bot in hand on the runtime's row. A bot-keyed runtime's own key is refused for one bot, so this row
            // shows no refusal for it: each refused bot's own row (preflight) says so, and the others stay ready.
            if let Some(r) = sign.rejection(runtime, profile.as_ref(), "") {
                let source = if name.is_empty() && sign.team_key_only(runtime) {
                    "credentials"
                } else {
                    "computer"
                };
                let detail: String = format!("Sign-in rejected: {}", r.reason)
                    .chars()
                    .take(500)
                    .collect();
                let s = status.as_object_mut().unwrap();
                s.insert("authenticated".into(), json!("rejected"));
                s.remove("data_problem");
                s.insert("rejected_at".into(), json!(r.at));
                s.insert("rejected_reason".into(), json!(r.reason));
                s.insert("credential_source".into(), json!(source));
                s.insert("detail".into(), json!(detail));
            }
        }
        let default = profiles::computer_login(&config.data)
            .map(|p| p.name)
            .unwrap_or_default();
        let own_name = if computer_logins {
            default.as_str()
        } else {
            ""
        };
        let own = crate::profiles::windows_for_server(own_name, runtime);
        report.insert(runtime.into(), computer_row(targets, own, computer_logins));
    }
    report
}

/// Publish the active computer login's usage on its runtime row, even when its physical home has a name.
fn computer_row(
    targets: Map<String, Value>,
    own: Map<String, Value>,
    computer_logins: bool,
) -> Value {
    let mut row = combined(targets, own.clone());
    if computer_logins && row["authenticated"] == "ready" {
        row.as_object_mut().unwrap().extend(own);
    }
    row
}

/// One runtime's row from its logins' rows: the computer's own login alone, or the one that needs attention first with
/// every login's row under `profiles`. The own login's usage windows (`own`) go beside its ready sign-in, whichever
/// row is shown, and a company plan's go up without it; a named profile's are in the profiles report instead.
fn combined(mut targets: Map<String, Value>, own: Map<String, Value>) -> Value {
    let own_ready = targets
        .get("")
        .is_some_and(|r| r["authenticated"] == "ready");
    let own_key = targets.get("").and_then(|r| r.get("key")).cloned();
    let mut row = if targets.len() == 1 && targets.contains_key("") {
        targets
            .remove("")
            .and_then(|r| r.as_object().cloned())
            .unwrap_or_default()
    } else {
        let worst = targets
            .iter()
            .min_by_key(|(name, row)| {
                (
                    row["authenticated"] != "rejected",
                    if row["authenticated"] == "rejected" {
                        0
                    } else {
                        order(row)
                    },
                    (*name).clone(),
                )
            })
            .map(|(_, row)| row.clone())
            .unwrap_or_default();
        let mut row = worst.as_object().cloned().unwrap_or_default();
        row.insert("detail".into(), json!(joined(&targets)));
        row.insert("profiles".into(), Value::Object(targets));
        row
    };
    if own_ready {
        // The own login's key is shown whichever row is: it is the computer's, not a profile's.
        if let Some(key) = own_key {
            row.insert("key".into(), key);
        }
        row.extend(own);
    } else {
        // A company plan's reading (a plan turn's, or `agy usage` after one: crate::agy_usage) is the plan's, not the
        // own login's: it goes up whether or not this computer is signed in itself, for the server to file under the
        // plan it names (backend/model_subscriptions.py `remember_turn_usage`).
        row.extend(
            own.into_iter()
                .filter(|(_, w)| w["origin"] == "subscription"),
        );
    }
    Value::Object(row)
}

/// A bot's checkout: the configured repos entry, else `bot-<slug>` or the older `emp-<slug>` under projects_dir.
pub fn local_path(config: &Config, bot: &str) -> PathBuf {
    if let Some(p) = crate::sessions::shared_path(bot) {
        return p; // a branch of a bot with branches works in the original's checkout
    }
    if let Some(p) = config.repo_for(bot) {
        return p;
    }
    let root = config.projects_dir();
    for prefix in ["bot-", "emp-"] {
        if root.join(format!("{prefix}{bot}")).exists() {
            return root.join(format!("{prefix}{bot}"));
        }
    }
    root.join(format!("bot-{bot}"))
}

/// What an assigned bot needs that this runner does not run, each named in the bot's readiness problems: that
/// bot is not ready here, and the runner runs the others.
pub fn unsupported(entry: &Value) -> Vec<String> {
    let c = &entry["config"];
    let runtime = text_of(&c["runtime"]);
    let mut needs = vec![];
    let harness = text_of(&c["harness"]);
    if !harness.is_empty() && harness != runtime {
        needs.push(format!("the {harness} harness"));
    }
    needs
}

/// Whether a bot.yaml still declares the Antigravity pick it had when Antigravity ran on the Gemini runtime, for the bot
/// the server moved to runtime antigravity: exactly what migration 20261123184253 moved (runtime gemini with harness
/// antigravity, or Neon with no harness), Flash there now Hydrogen. Any other difference is still drift.
fn legacy_antigravity(declared: &Map<String, Value>, expected: &Value) -> bool {
    const NEON: &str = "gemini-4-neon";
    const FLASH: &str = "gemini-3.8-flash";
    let said = |key: &str| declared.get(key).map(text_of).unwrap_or_default();
    let model = said("model");
    let harness = said("harness");
    let was_agy = harness == "antigravity" || (harness.is_empty() && model == NEON);
    let now = text_of(&expected["model"]);
    let same_model =
        model.is_empty() || model == now || (model == FLASH && now == "gemini-4-hydrogen");
    // An omitted runtime is unspecified, as in the ordinary comparison; any other than Gemini is drift.
    text_of(&expected["runtime"]) == "antigravity"
        && matches!(said("runtime").as_str(), "" | "gemini")
        && was_agy
        && same_model
}

pub fn manifest_path(folder: &Path) -> PathBuf {
    for name in ["bot.yaml", "employee.yaml"] {
        if folder.join(name).is_file() {
            return folder.join(name);
        }
    }
    folder.join("bot.yaml")
}

/// Read-only git in a bot's checkout, as runner git always runs (crate::safegit): no hooks or fsmonitor, no secrets.
async fn git(path: &Path, args: &[&str]) -> Option<(bool, String)> {
    let env = crate::safegit::clean_environment(&crate::env::process_environment());
    let mut cmd = crate::isolation::command(crate::safegit::program(&env));
    cmd.args(crate::safegit::args(path))
        .args(args)
        .env_clear()
        .envs(env)
        .stdin(std::process::Stdio::null())
        .kill_on_drop(true);
    let out = tokio::time::timeout(Duration::from_secs(5), cmd.output())
        .await
        .ok()?
        .ok()?;
    Some((
        out.status.success(),
        String::from_utf8_lossy(&out.stdout).into(),
    ))
}

/// Whether the server says this computer's company subscription signs `runtime` in for this bot (runners/assignments
/// `subscriptions`: {runtime: kind}).
fn subscribed(entry: &Value, runtime: &str) -> bool {
    entry["subscriptions"]
        .get(runtime)
        .and_then(Value::as_str)
        .is_some_and(|k| !k.is_empty())
}

/// Each assigned bot's row: what blocks its turns here (`problems`) and what only warns.
pub async fn preflight(
    config: &Config,
    sign: &SignIn,
    assignments: &[Value],
    runtimes: &Map<String, Value>,
    computer_logins: bool,
) -> Vec<Map<String, Value>> {
    let mut rows = vec![];
    let grants = crate::hosts::grants::grant_names();
    for entry in assignments {
        let bot = text_of(&entry["bot"]);
        let expected = &entry["config"];
        let runtime = text_of(&expected["runtime"]);
        let harness = text_of(&expected["harness"]);
        let caps = crate::harness_tools::caps_of(expected);
        let known = crate::harness_tools::runtimes().contains(&runtime);
        let path = crate::sessions::local_path(config, &bot, expected);
        let requested = if computer_logins {
            String::new()
        } else {
            text_of(&entry["profile"])
        };
        let computer = text_of(&entry["computer_label"]);
        let profile = profiles::assignment_profile(&config.data, entry, computer_logins);
        let profile_name = profile.as_ref().map(|p| p.name.clone()).unwrap_or_default();
        // This bot's own subscription, not the worst of the machine's: a signed-out profile blocks its own bots only.
        let status = runtimes
            .get(&runtime)
            .and_then(|r| r["profiles"].get(&profile_name).cloned())
            .or_else(|| runtimes.get(&runtime).cloned())
            .unwrap_or(Value::Null);
        // A folder its turns can't write, from this bot's own login's row only: never another login's, as the
        // fallback above gives a bot whose subscription isn't here.
        let data_problem = runtimes
            .get(&runtime)
            .and_then(
                |r| match r["profiles"].as_object().filter(|p| !p.is_empty()) {
                    Some(rows) => rows.get(&profile_name).cloned(),
                    None => Some(r.clone()),
                },
            )
            .filter(|_| requested.is_empty() || profile.is_some())
            .and_then(|r| r["data_problem"].as_str().map(String::from));
        // A bot-keyed runtime's key refused for this bot (signin.rs refusal_key); the runtime row never carries it.
        let refused = if signin::bot_keyed(&runtime) {
            sign.rejection(&runtime, profile.as_ref(), &bot)
        } else {
            None
        };
        let mut sign_in = status
            .get("authenticated")
            .cloned()
            .unwrap_or(json!("unknown"));
        let mut problems: Vec<String> = vec![];
        let needs_repo = bot != crate::sessions::RELATIONSHIP_WORKER;
        let repo_problem = if needs_repo {
            crate::repo_safety::outside_installation(&path).err()
        } else {
            None
        };
        if let Some(problem) = &repo_problem {
            problems.push(problem.clone());
        }
        let mut warnings: Vec<String> = crate::readiness_extra::credential_warnings(&bot);
        if !requested.is_empty() && !profiles::covers(expected) {
            problems.push(format!("Subscription {requested} doesn't cover {runtime}"));
        }
        if !profiles::missing(&config.data, &requested).is_empty() {
            problems.push(profiles::subscription_problem(
                &config.data,
                assignments,
                &requested,
                false,
                &computer,
            ));
        }
        let repository_present =
            needs_repo && repo_problem.is_none() && crate::instructions::present(&path);
        if needs_repo && !repository_present && repo_problem.is_none() {
            problems.push(
                crate::product_files::problem(&bot)
                    .or_else(|| crate::fetchrepo::problem(&bot))
                    .unwrap_or_else(|| "Missing bot repository or AGENTS.md".into()),
            );
        } else if repository_present {
            // Its harness's permission rules matter only where its turns run on that harness: signed in here, signed
            // in at each turn by a subscription, or with a key granted to the bot. While none is, its turns wait or
            // the Tico AI Gateway runs them on another harness, which never reads those rules.
            let harness_runs = status["authenticated"] == "ready"
                || subscribed(entry, &runtime)
                || (caps.api_key_in_turn
                    && crate::harness_tools::api_key_env(&runtime)
                        .iter()
                        .any(|key| crate::hosts::grants::has_grant(&bot, key)));
            if caps.repo_permission_lint && harness_runs {
                warnings.extend(crate::readiness_extra::deny_warnings(&path));
            }
            if let Some(Ok(text)) = crate::instructions::path(&path).map(std::fs::read) {
                let lines =
                    text.split(|b| *b == b'\n').count() - usize::from(text.ends_with(b"\n"));
                if lines > 150 {
                    warnings.push(format!("AGENTS.md is {lines} lines; keep current rules under 150 and move dated history to memory/decisions.md"));
                }
            }
        }
        let signed_out = |detail: String| {
            if !requested.is_empty() {
                profiles::subscription_problem(
                    &config.data,
                    assignments,
                    &requested,
                    true,
                    &computer,
                )
            } else {
                detail
            }
        };
        if runtime.is_empty() {
            problems.push(NO_RUNTIME.into());
        } else if !known {
            problems.push("Unsupported runtime".into());
        } else if runtimes
            .get(&runtime)
            .is_none_or(|r| r["installed"] != true)
        {
            let installing = crate::harness_tools::shared()
                .and_then(|h| h.try_lock().ok()?.installing(&runtime));
            problems.push(installing.unwrap_or_else(|| "Runtime executable is not on PATH".into()));
        } else if subscribed(entry, &runtime) {
            // Its own or its team's subscription signs this runtime in at each turn (crate::model_subscriptions):
            // this computer's sign-in, missing or refused, does not decide. A missing one reads signed in; a refused one
            // stays as it is, because the claim check reads "ready" as this login being usable if the plan stops covering.
            if sign_in == "missing" {
                sign_in = json!("ready");
            }
        } else if let Some(problem) = &data_problem {
            // Signed in, but its turns can't save a session: the folder is the problem, not the sign-in.
            problems.push(problem.clone());
        } else if let Some(r) = refused {
            sign_in = json!("rejected");
            problems.push(signed_out(
                format!("Sign-in rejected: {}", r.reason)
                    .chars()
                    .take(500)
                    .collect(),
            ));
        } else if status["authenticated"] == "rejected" {
            problems.push(signed_out(text_of(&status["detail"])));
        } else if caps.sign_in_status.check == "bot-key" {
            // Each bot holds its own key on this runtime, so the runtime's row (missing while any bot lacks one)
            // does not decide for this bot: its own grant does, and another bot's missing key blocks nothing here.
            let problem = crate::hosts::bot_key_problem(&runtime, expected, &bot, &grants);
            sign_in = json!(if problem.is_some() {
                "missing"
            } else {
                "ready"
            });
            problems.extend(problem);
        } else if (status["authenticated"] == "missing" || status["authenticated"] == "failed")
            && !(caps.api_key_in_turn
                && crate::harness_tools::api_key_env(&runtime)
                    .iter()
                    .any(|key| crate::hosts::grants::has_grant(&bot, key)))
        {
            // A turn's explicit credential grant is independent of its computer's stored subscription login.
            let d = text_of(&status["detail"]);
            let d = if d.is_empty() {
                "Runtime sign-in is not ready".to_string()
            } else {
                d
            };
            problems.push(signed_out(if profile_name.is_empty() {
                d
            } else {
                format!("{profile_name}: {d}")
            }));
        }
        for need in unsupported(entry) {
            problems.push(format!(
                "This computer's runner does not run {need}; choose another harness for this bot"
            ));
        }
        let mut configuration_valid = known;
        let manifest = manifest_path(&path);
        let (tools, mail_request): (Vec<Value>, Value) = (vec![], Value::Null);
        if repository_present && manifest.is_file() {
            configuration_valid =
                match std::fs::read_to_string(&manifest).map(|t| crate::manifest::parse(&t)) {
                    Ok(Ok(Value::Object(declared))) => {
                        let cloud = expected["model_managed_by"] == "cloud";
                        let shared = text_of(&expected["shared_from"]);
                        let name = declared
                            .get("name")
                            .map(text_of)
                            .filter(|n| !n.is_empty())
                            .unwrap_or_else(|| bot.clone());
                        let same = |key: &str| {
                            cloud
                                || declared
                                    .get(key)
                                    .map(text_of)
                                    .filter(|v| !v.is_empty())
                                    .is_none_or(|v| v == text_of(&expected[key]))
                        };
                        // A bot made after bots got stable ids keeps its slug in bot.yaml (its id is a UUID): the slug it
                        // has now, or the one its folder was named from before a rename.
                        let slug = text_of(&expected["name"]);
                        let named = crate::sessions::named_folder(expected)
                            .is_some_and(|f| crate::sessions::folder_named_from(&f, &name));
                        let known_name = name == bot || (!slug.is_empty() && name == slug) || named;
                        (known_name || (!shared.is_empty() && name == shared))
                            && ((same("runtime") && same("model"))
                                || legacy_antigravity(&declared, expected))
                    }
                    _ => false,
                };
            if !configuration_valid {
                problems.push("Configuration differs from server".into());
            }
        }
        let mut revision = String::new();
        let mut published = Value::Null;
        if repository_present && path.join(".git").exists() {
            // A report can be compared to an independently approved commit. An upstream
            // alone (published below) does not establish that HEAD has been pushed.
            // Both in one start, as every heartbeat asks for every bot: HEAD's commit is on the first line whether or
            // not the branch has an upstream, and only an upstream makes it succeed.
            if let Some((ok, out)) =
                git(&path, &["rev-parse", "HEAD", "--abbrev-ref", "@{u}"]).await
            {
                published = json!(ok);
                revision = out
                    .lines()
                    .next()
                    .filter(|head| head.chars().all(|c| c.is_ascii_hexdigit()))
                    .unwrap_or_default()
                    .into();
            }
        }
        let mut row = Map::new();
        row.insert("bot".into(), json!(bot));
        row.insert("repository".into(), json!(path.to_string_lossy()));
        row.insert("runtime".into(), json!(runtime));
        row.insert(
            "harness".into(),
            json!(if harness.is_empty() {
                &runtime
            } else {
                &harness
            }),
        );
        row.insert("profile".into(), json!(profile_name));
        row.insert("sign_in".into(), sign_in);
        if let Some(problem) = data_problem {
            row.insert("data_problem".into(), json!(problem));
        }
        row.insert("model".into(), json!(text_of(&expected["model"])));
        row.insert("ready".into(), json!(problems.is_empty()));
        row.insert("repository_present".into(), json!(repository_present));
        row.insert("repository_revision".into(), json!(revision));
        row.insert("published".into(), published);
        row.insert("configuration_valid".into(), json!(configuration_valid));
        row.insert("problems".into(), json!(problems));
        row.insert("tools".into(), json!(tools));
        row.insert("mail_request".into(), mail_request);
        row.insert("warnings".into(), json!(warnings));
        if let Some(ticket) = entry["burst_preparation"].as_str() {
            if repository_present
                && configuration_valid
                && burst_checkout_ready(&path, &text_of(&entry["repository"])).await
            {
                row.insert("burst_preparation".into(), json!(ticket));
            }
        }
        rows.push(row);
    }
    rows
}

/// A checkout a Burst turn may start on: the right repository, a clean tree and no commit that origin lacks. A turn
/// that stopped part way can leave unscanned local commits; such a checkout is never prepared or started, so the
/// work stays on Base and the commits wait for recovery instead of riding out with a later turn's push.
pub async fn burst_checkout_ready(path: &Path, repository: &str) -> bool {
    burst_checkout_matches(path, repository).await
        && git(path, &["status", "--porcelain"])
            .await
            .is_some_and(|(ok, out)| ok && out.trim().is_empty())
        && git(
            path,
            &[
                "rev-list",
                "--count",
                "HEAD",
                "--not",
                crate::worktrees::NOT_A_BACKUP,
                "--remotes=origin",
            ],
        )
        .await
        .is_some_and(|(ok, out)| ok && out.trim() == "0")
}

pub async fn burst_checkout_matches(path: &Path, repository: &str) -> bool {
    crate::instructions::present(path)
        && git(path, &["config", "--get", "remote.origin.url"])
            .await
            .is_some_and(|(ok, origin)| {
                ok && crate::repositories::github_origin(origin.trim(), repository)
            })
}

/// Whether a server that takes `listed_models` (`models`, `readiness_listed_models`) and a listed model's `legacy`
/// (`legacy`, `readiness_listed_legacy`) takes this list: one with a `legacy` model (Claude Code's) needs both.
fn takes_listed(listed: Option<&Value>, models: bool, legacy: bool) -> bool {
    let has_legacy = listed
        .and_then(Value::as_array)
        .is_some_and(|rows| rows.iter().any(|m| m.get("legacy").is_some()));
    models && (legacy || !has_legacy)
}

/// The heartbeat's `readiness` document (backend/models.py RunnerReadiness).
pub fn document(
    runtimes: &Map<String, Value>,
    checks: &[Map<String, Value>],
    state_dir: &Path,
) -> Value {
    // The heartbeat contract forbids unknown fields, so the per-profile rows stay local; `detail` names each.
    let runtimes: Map<String, Value> = runtimes
        .iter()
        .map(|(name, row)| {
            let mut row = row.clone();
            if let Some(r) = row.as_object_mut() {
                r.remove("profiles");
                if !takes_listed(
                    r.get("listed_models"),
                    crate::fallback::server_takes_listed_models(),
                    crate::fallback::server_takes_listed_legacy(),
                ) {
                    r.remove("listed_models");
                }
                // Where bots run as their own user, whether this tool's turns also each run as their own leased user
                // ("own") or share the bot user ("bot"), which can enter every bot's checkout (`isolated_user`).
                if crate::isolation::enabled() && crate::fallback::server_takes_turn_user() {
                    let own = crate::harness_tools::caps(name).isolated_user
                        && crate::turn_users::available();
                    r.insert("turn_user".into(), json!(if own { "own" } else { "bot" }));
                }
            }
            (name.clone(), row)
        })
        .collect();
    let mut bots = Map::new();
    for row in checks {
        let mut out = Map::new();
        for key in [
            "ready",
            "runtime",
            "model",
            "repository",
            "repository_present",
            "repository_revision",
            "configuration_valid",
            "problems",
            "profile",
            "sign_in",
            "data_problem",
        ] {
            if let Some(v) = row.get(key) {
                out.insert(key.into(), v.clone());
            }
        }
        if out.get("sign_in") == Some(&json!("rejected")) {
            out.insert("sign_in".into(), json!("failed"));
        }
        if let Some(ticket) = row.get("burst_preparation") {
            out.insert("burst_preparation".into(), ticket.clone());
            out.insert("harness".into(), row["harness"].clone());
        } else if row["bot"] == crate::sessions::RELATIONSHIP_WORKER
            && crate::fallback::server_takes_relationship_lanes()
        {
            out.insert("harness".into(), row["harness"].clone());
        }
        let capability = &runtimes
            .get(&text_of(&row["runtime"]))
            .cloned()
            .unwrap_or(Value::Null);
        for key in ["goals", "commands"] {
            if let Some(v) = capability.get(key) {
                out.insert(key.into(), v.clone());
            }
        }
        // A bot's own skills and commands run like /compact where the harness reads them from the repository; a
        // harness too old for commands offers none.
        let builtins = capability["commands"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        let offers_skills = crate::harness_tools::caps(&text_of(&row["runtime"])).repo_commands
            && !builtins.is_empty();
        if offers_skills
            && row["repository_present"] == true
            && !text_of(&row["repository"]).is_empty()
        {
            out.insert(
                "commands".into(),
                json!(crate::goals::with_repo_commands(
                    &builtins,
                    Path::new(&text_of(&row["repository"]))
                )),
            );
        }
        // The company skills its last turn here staged (crate::company_skills), after the repository's own.
        let staged = if offers_skills {
            crate::company_skills::menu(state_dir, &text_of(&row["bot"]))
        } else {
            vec![]
        };
        if !staged.is_empty() {
            let current = out
                .get("commands")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            out.insert(
                "commands".into(),
                json!(crate::goals::merge_commands(&current, staged)),
            );
        }
        if !row["published"].is_null() {
            out.insert("published".into(), row["published"].clone());
        }
        // Declared access, no values (crate::declared_access), and what bot.yaml asks of its mail.
        for key in ["tools", "mail_request"] {
            if crate::util::truthy(row.get(key)) {
                out.insert(key.into(), row[key].clone());
            }
        }
        out.insert(
            "warnings".into(),
            row.get("warnings").cloned().unwrap_or(json!([])),
        );
        bots.insert(text_of(&row["bot"]), Value::Object(out));
    }
    // `worktree_waits`: a worktree the server reserves for a waiting task is prepared here while its bot is
    // idle (worktrees.rs prepare), so the server records a wait instead of refusing a task at its limit.
    let mut doc = json!({"schema_version": 1, "runtimes": runtimes, "bots": bots, "worktrees": true, "worktree_waits": true, "worktree_recovery": true});
    // Bots run as their own user here, so the server may hand this computer a turn on a Tico model
    // (backend/models_preset.py); without it the server keeps such turns away (gateway_relay.rs refuses them).
    doc["isolated"] = json!(crate::isolation::enabled());
    // Not isolated, but a Tico cloud machine: one company's trust group, whose Gateway turns run on the relay alone
    // (gateway_relay.rs Separation::TrustGroup). Sent only to a server that takes the field.
    if let Some(trust) = trust_field(
        crate::gateway_relay::separation(),
        crate::fallback::server_takes_trust(),
    ) {
        doc["trust"] = json!(trust);
    }
    if let Some((total, free)) = disk_usage(state_dir) {
        doc["disk"] = json!({"total_bytes": total, "free_bytes": free});
    }
    doc
}

/// The readiness `trust` (backend/models.py StructuredReadiness): "cloud_machine" for a trust group, to a server that
/// takes it; isolation says itself (`isolated`).
fn trust_field(
    separation: crate::gateway_relay::Separation,
    server_takes: bool,
) -> Option<&'static str> {
    (server_takes && separation == crate::gateway_relay::Separation::TrustGroup)
        .then_some("cloud_machine")
}

pub fn disk_usage(path: &Path) -> Option<(u64, u64)> {
    use std::os::unix::ffi::OsStrExt;
    let c = std::ffi::CString::new(path.as_os_str().as_bytes()).ok()?;
    let mut s: libc::statvfs = unsafe { std::mem::zeroed() };
    // SAFETY: a valid C string and a zeroed struct the call fills.
    if unsafe { libc::statvfs(c.as_ptr(), &mut s) } != 0 {
        return None;
    }
    #[allow(clippy::unnecessary_cast)] // u32 on some platforms
    let frsize = s.f_frsize as u64;
    Some((s.f_blocks as u64 * frsize, s.f_bavail as u64 * frsize))
}

/// The most entries of each instructions map the hub takes in one heartbeat (backend/models.py).
pub const MAIL_INSTRUCTIONS_MAX: usize = 20;
pub const AGENT_INSTRUCTIONS_MAX: usize = 100;
/// The bytes the Mail map may take of a heartbeat: it is sent whole on every beat, so the rest of the body keeps room.
pub const MAIL_INSTRUCTIONS_BYTES: usize = 600_000;

/// The largest instruction file the hub is sent.
const INSTRUCTIONS_BYTES: u64 = 100_000;

/// A bot's instruction file for the hub, or None when it cannot be read as the plain file it was a moment ago. The bot
/// can swap the name for a link at any moment, and following one would send the hub a file only the runner may read;
/// the next heartbeat looks again.
fn instructions_text(path: &Path) -> Option<String> {
    let bytes = crate::regular_file::read(path, INSTRUCTIONS_BYTES).ok()?;
    Some(String::from_utf8_lossy(&bytes).into_owned())
}

/// What one `"bot": "content"` entry adds to a JSON object, escaping included.
fn entry_bytes(bot: &str, content: &str) -> usize {
    let encoded = |s: &str| serde_json::to_vec(s).map_or(0, |b| b.len());
    encoded(bot) + encoded(content) + 2
}

/// The AGENT.md each inbox bot hosted here runs from, for Mail (service.py mail_agent_instructions). Sent whole on
/// every beat (the hub keeps only an inbox's), up to MAIL_INSTRUCTIONS_MAX entries and MAIL_INSTRUCTIONS_BYTES: past
/// that the heartbeat would be refused whole, so the rest are left out and said once.
pub fn mail_agent_instructions(config: &Config, assignments: &[Value]) -> Map<String, Value> {
    static SAID: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    let mine = config.runner_id();
    let mut result = Map::new();
    let mut bytes = 0;
    let mut left_out = vec![];
    for entry in assignments {
        if !crate::util::truthy(entry.get("mail_agent"))
            || mine.is_empty()
            || text_of(&entry["runner_id"]) != mine
        {
            continue;
        }
        let bot = text_of(&entry["bot"]);
        let checkout = local_path(config, &bot);
        let path = crate::instructions::path(&checkout)
            .unwrap_or_else(|| checkout.join(crate::instructions::FILE));
        let content = match std::fs::symlink_metadata(&path)
            .ok()
            .filter(|m| m.is_file())
        {
            None => String::new(),
            Some(m) if m.len() <= INSTRUCTIONS_BYTES => match instructions_text(&path) {
                Some(text) => text,
                None => continue,
            },
            Some(_) => {
                crate::util::log(&format!(
                    "Tico runner: {bot}: AGENTS.md is too large to show in Mail"
                ));
                continue;
            }
        };
        let size = entry_bytes(&bot, &content);
        if result.len() >= MAIL_INSTRUCTIONS_MAX || bytes + size > MAIL_INSTRUCTIONS_BYTES {
            left_out.push(bot);
            continue;
        }
        bytes += size;
        result.insert(bot, json!(content));
    }
    if !left_out.is_empty() && !SAID.swap(true, std::sync::atomic::Ordering::SeqCst) {
        crate::util::log(&format!(
            "Tico runner: Mail instructions for {} left out of the heartbeat: more than it can carry",
            left_out.join(", ")
        ));
    }
    result
}

/// The AGENT.md of each bot this computer hosts that the hub has not had yet in this version: once, then only when
/// the file changes. Versions are (mtime ns, size); None for a missing file, sent as "" to clear it. At most
/// AGENT_INSTRUCTIONS_MAX entries and `budget` encoded bytes go in one heartbeat; the third value says some changed
/// file is left for the next one. Only the versions returned may be marked as published, once the hub takes them.
#[allow(clippy::type_complexity)] // the bot's file version, as `Runner::published` keeps it
pub fn changed_agent_instructions(
    config: &Config,
    assignments: &[Value],
    published: &std::collections::HashMap<String, Option<(i128, u64)>>,
    budget: usize,
) -> (Map<String, Value>, Vec<(String, Option<(i128, u64)>)>, bool) {
    let mine = config.runner_id();
    let (mut result, mut versions, mut bytes, mut more) = (Map::new(), vec![], 0, false);
    for entry in assignments {
        if mine.is_empty() || text_of(&entry["runner_id"]) != mine {
            continue;
        }
        let bot = text_of(&entry["bot"]);
        let checkout = local_path(config, &bot);
        let path = crate::instructions::path(&checkout)
            .unwrap_or_else(|| checkout.join(crate::instructions::FILE));
        let meta = std::fs::symlink_metadata(&path)
            .ok()
            .filter(|m| m.is_file());
        let version = match &meta {
            None => None,
            Some(m) if m.len() > INSTRUCTIONS_BYTES => continue,
            Some(m) => {
                use std::os::unix::fs::MetadataExt;
                Some((
                    m.mtime() as i128 * 1_000_000_000 + m.mtime_nsec() as i128,
                    m.len(),
                ))
            }
        };
        if published.get(&bot) == Some(&version) {
            continue;
        }
        if result.len() >= AGENT_INSTRUCTIONS_MAX {
            return (result, versions, true);
        }
        let content = match meta {
            None => String::new(),
            Some(_) => match instructions_text(&path) {
                Some(text) => text,
                None => continue,
            },
        };
        let size = entry_bytes(&bot, &content);
        if bytes + size > budget {
            more = true;
            continue;
        }
        bytes += size;
        result.insert(bot.clone(), json!(content));
        versions.push((bot, version));
    }
    (result, versions, more)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn burst_preparation_reaches_the_heartbeat() {
        let row = json!({"bot": "ops", "runtime": "codex", "harness": "codex", "published": true, "burst_preparation": "ticket"});
        let doc = document(
            &Map::new(),
            &[row.as_object().unwrap().clone()],
            Path::new("."),
        );
        assert_eq!(doc["bots"]["ops"]["burst_preparation"], "ticket");
        assert_eq!(doc["bots"]["ops"]["harness"], "codex");
    }

    #[test]
    fn a_bot_yaml_from_before_antigravity_had_its_own_runtime_is_no_drift_but_other_changes_are() {
        let yaml = |text: &str| match crate::manifest::parse(text).unwrap() {
            Value::Object(m) => m,
            other => panic!("{other}"),
        };
        let hydrogen = json!({"runtime": "antigravity", "model": "gemini-4-hydrogen"});
        let neon = json!({"runtime": "antigravity", "model": "gemini-4-neon"});
        for (declared, expected, ok) in [
            (
                "name: ops\nruntime: gemini\nharness: antigravity\nmodel: gemini-3.8-flash\n",
                &hydrogen,
                true,
            ),
            // An omitted runtime is unspecified.
            (
                "name: ops\nharness: antigravity\nmodel: gemini-3.8-flash\n",
                &hydrogen,
                true,
            ),
            (
                "name: ops\nharness: antigravity\nmodel: gemini-4-neon\n",
                &neon,
                true,
            ),
            (
                "name: ops\nharness: gemini\nmodel: gemini-3.8-flash\n",
                &hydrogen,
                false,
            ),
            // A bare Flash, or an explicit Gemini CLI, was never Antigravity's.
            (
                "name: ops\nruntime: gemini\nmodel: gemini-3.8-flash\n",
                &hydrogen,
                false,
            ),
            (
                "name: ops\nruntime: gemini\nharness: gemini\nmodel: gemini-4-neon\n",
                &neon,
                false,
            ),
            (
                "name: ops\nruntime: gemini\nharness: gemini\nmodel: gemini-3.8-flash\n",
                &hydrogen,
                false,
            ),
            (
                "name: ops\nruntime: gemini\nmodel: gemini-4-neon\n",
                &neon,
                true,
            ),
            (
                "name: ops\nruntime: gemini\nharness: antigravity\n",
                &neon,
                true,
            ),
            // Drift that has nothing to do with the move is still drift.
            (
                "name: ops\nruntime: gemini\nmodel: gemini-3.8-flash\n",
                &neon,
                false,
            ),
            (
                "name: ops\nruntime: gemini\nharness: antigravity\nmodel: gemini-3.7-pro\n",
                &neon,
                false,
            ),
            (
                "name: ops\nruntime: gemini\nmodel: gemini-3.7-pro\n",
                &neon,
                false,
            ),
            (
                "name: ops\nruntime: codex\nmodel: gemini-4-neon\n",
                &neon,
                false,
            ),
            (
                "name: ops\nruntime: gemini\nmodel: gemini-3.8-flash\n",
                &json!({"runtime": "gemini", "model": "gemini-3.8-flash"}),
                false,
            ),
        ] {
            assert_eq!(
                legacy_antigravity(&yaml(declared), expected),
                ok,
                "{declared} for {expected}"
            );
        }
    }

    #[test]
    fn only_a_cloud_machine_says_trust_and_only_to_a_server_that_takes_it() {
        use crate::gateway_relay::Separation;
        assert_eq!(
            trust_field(Separation::TrustGroup, true),
            Some("cloud_machine")
        );
        // An older server forbids unknown readiness fields: it gets the heartbeat it knows (and holds Gateway work).
        assert_eq!(trust_field(Separation::TrustGroup, false), None);
        // Isolation is still `isolated`, never relabelled, and a plain computer claims nothing.
        assert_eq!(trust_field(Separation::Isolated, true), None);
        assert_eq!(trust_field(Separation::NoRelay, true), None);
    }

    fn map(v: Value) -> Map<String, Value> {
        v.as_object().cloned().unwrap()
    }

    #[tokio::test]
    async fn relationship_worker_is_ready_without_a_checkout() {
        let projects = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        let config = Config {
            path: projects.join("runner.json"),
            data: map(json!({"projects_dir": projects})),
        };
        let assignments = [
            json!({"bot": crate::sessions::RELATIONSHIP_WORKER, "config": {"runtime": "claude"}}),
            json!({"bot": "ordinary-bot", "config": {"runtime": "claude"}}),
        ];
        let checks = preflight(
            &config,
            &SignIn::new(&projects),
            &assignments,
            &map(json!({"claude": {"installed": true, "authenticated": "ready"}})),
            true,
        )
        .await;
        assert_eq!(checks[0]["repository_present"], false);
        assert_eq!(checks[0]["ready"], true);
        assert_eq!(checks[1]["repository_present"], false);
        assert_eq!(checks[1]["ready"], false);
    }

    #[test]
    fn computer_login_named_default_publishes_its_windows_and_folder_problem() {
        let own =
            map(json!({"weekly": {"used_percent": 45.0}, "five_hour": {"used_percent": 70.0}}));
        let targets = map(json!({"work": {"installed": true, "authenticated": "ready"}}));
        let row = computer_row(targets.clone(), own.clone(), true);
        assert_eq!(row["weekly"]["used_percent"], 45.0);
        assert_eq!(row["five_hour"]["used_percent"], 70.0);
        assert!(computer_row(targets, own.clone(), false)
            .get("weekly")
            .is_none());
        let row = computer_row(
            map(
                json!({"work": {"installed": true, "authenticated": "failed",
            "data_problem": "Sessions folder is not writable"}}),
            ),
            own,
            true,
        );
        assert_eq!(row["data_problem"], "Sessions folder is not writable");
        assert!(row.get("weekly").is_none());
        let doc = document(&map(json!({"codex": row})), &[], Path::new("/tmp"));
        assert_eq!(
            doc["runtimes"]["codex"]["data_problem"],
            "Sessions folder is not writable"
        );
    }

    #[test]
    fn the_own_logins_windows_stay_on_a_computer_whose_worst_row_is_a_named_profile() {
        let own =
            map(json!({"weekly": {"used_percent": 17.0}, "five_hour": {"used_percent": 53.0}}));
        let rows = |own_auth: &str, lab_auth: &str| {
            map(
                json!({"": {"installed": true, "authenticated": own_auth, "detail": "Signed in"},
                       "lab": {"installed": true, "authenticated": lab_auth, "detail": "Not signed in"}}),
            )
        };
        // The AWS box: its own login runs most bots and is signed in; a named profile beside it is signed out.
        let row = combined(rows("ready", "missing"), own.clone());
        assert_eq!(
            row["authenticated"], "missing",
            "the row still shows the login that needs attention"
        );
        assert_eq!(
            (
                row["weekly"]["used_percent"].clone(),
                row["five_hour"]["used_percent"].clone()
            ),
            (json!(17.0), json!(53.0))
        );
        // A rejected profile is shown first too.
        assert_eq!(
            combined(rows("ready", "rejected"), own.clone())["weekly"]["used_percent"],
            json!(17.0)
        );
        // Own login the worst row, or alone: as before.
        assert_eq!(
            combined(rows("ready", "ready"), own.clone())["weekly"]["used_percent"],
            json!(17.0)
        );
        assert_eq!(
            combined(
                map(json!({"": {"installed": true, "authenticated": "ready"}})),
                own.clone()
            )["five_hour"]["used_percent"],
            json!(53.0)
        );
        // Not beside an own login that is not signed in, nor on a computer whose bots all use named profiles.
        let row = combined(rows("missing", "ready"), own.clone());
        assert!(row.get("weekly").is_none() && row.get("five_hour").is_none());
        assert!(combined(
            map(json!({"lab": {"installed": true, "authenticated": "ready"}})),
            own
        )
        .get("weekly")
        .is_none());
    }

    #[test]
    fn a_plans_windows_go_up_from_a_computer_not_signed_in_itself() {
        // `agy usage` after an Antigravity plan's turn on a computer with no Antigravity sign-in of its own.
        let plan = json!({"used_percent": 100.0, "resets_at": "2026-12-20T04:23:05+00:00",
                          "origin": "subscription", "subscription_id": "sub-1", "attempt_id": "a-1"});
        let own = map(
            json!({"weekly": plan.clone(), "five_hour": {"used_percent": 10.0, "origin": "login"}}),
        );
        let missing = map(json!({"": {"installed": true, "authenticated": "missing"}}));
        let row = computer_row(missing.clone(), own.clone(), true);
        assert_eq!(row["authenticated"], "missing");
        assert_eq!(row["weekly"], plan);
        assert!(
            row.get("five_hour").is_none(),
            "the own login's reading stays with its sign-in"
        );
        assert_eq!(combined(missing, own.clone())["weekly"], plan);
        // Beside named profiles only, too.
        let lab = map(json!({"lab": {"installed": true, "authenticated": "ready"}}));
        assert_eq!(combined(lab, own)["weekly"]["subscription_id"], "sub-1");
    }

    #[test]
    fn the_own_logins_key_source_stays_whichever_row_is_shown() {
        let key = json!({"name": "OPENAI_API_KEY", "source": "computer"});
        let rows = map(
            json!({"": {"installed": true, "authenticated": "ready", "detail": "Signed in with an API key", "key": key},
                              "lab": {"installed": true, "authenticated": "missing", "detail": "Not signed in"}}),
        );
        let row = combined(rows, Map::new());
        assert_eq!(
            (row["authenticated"].clone(), row["key"].clone()),
            (json!("missing"), key.clone())
        );
        let alone = combined(
            map(json!({"": {"installed": true, "authenticated": "ready", "key": key}})),
            Map::new(),
        );
        assert_eq!(alone["key"], key);
    }

    #[tokio::test]
    async fn a_refused_bot_key_is_a_problem_for_that_bot_and_not_for_the_others_on_its_runtime() {
        let config = checkouts(&["readiness-alpha", "readiness-beta"]);
        let sign = SignIn::new(Path::new(&config.str("projects_dir")));
        sign.reject(
            "pi",
            "401 invalid OPENROUTER_API_KEY",
            None,
            "readiness-alpha",
        );
        let assignment = |bot: &str, model: &str| {
            json!({"bot": bot, "config": {"runtime": "pi", "harness": "pi",
                                                                                  "model": model}})
        };
        // beta runs the company's gateway model, which needs no key of its own, so only alpha's refusal can stop it.
        let assignments = vec![
            assignment("readiness-alpha", "openrouter/model"),
            assignment("readiness-beta", "tico-medium-1.0"),
        ];
        let runtimes = map(json!({"pi": {"installed": true, "authenticated": "ready"}}));
        let rows = preflight(&config, &sign, &assignments, &runtimes, false).await;
        let (alpha, beta) = (
            row_of(&rows, "readiness-alpha"),
            row_of(&rows, "readiness-beta"),
        );
        assert_eq!(alpha["ready"], json!(false));
        assert!(
            alpha["problems"].to_string().contains("Sign-in rejected"),
            "{:?}",
            alpha["problems"]
        );
        assert_eq!(beta["ready"], json!(true), "{:?}", beta["problems"]);
        let _ = std::fs::remove_dir_all(config.str("projects_dir"));
    }

    #[tokio::test]
    async fn a_row_says_the_commit_its_checkout_is_on_and_whether_its_branch_has_an_upstream() {
        let bots = ["git-empty", "git-local", "git-tracking", "git-detached"];
        let config = checkouts(&bots);
        let projects = PathBuf::from(config.str("projects_dir"));
        let sh = |bot: &str, args: &[&str]| {
            let out = std::process::Command::new("git")
                .arg("-C")
                .arg(projects.join(format!("bot-{bot}")))
                .args([
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@acme.example",
                ])
                .args(args)
                .env_clear()
                .envs(crate::safegit::clean_environment(
                    &crate::env::process_environment(),
                ))
                .output()
                .unwrap();
            let said = String::from_utf8_lossy(&out.stderr);
            assert!(out.status.success(), "{bot} {args:?}: {said}");
            String::from_utf8(out.stdout).unwrap().trim().to_string()
        };
        for bot in bots {
            sh(bot, &["init", "-q", "-b", "main"]);
        }
        for bot in &bots[1..] {
            sh(bot, &["commit", "-q", "--allow-empty", "-m", "first"]);
        }
        for bot in &bots[2..] {
            sh(bot, &["remote", "add", "origin", "."]);
            sh(bot, &["fetch", "-q", "origin"]);
            sh(bot, &["branch", "-q", "--set-upstream-to=origin/main"]);
        }
        sh("git-detached", &["checkout", "-q", "--detach"]);
        let assignments: Vec<Value> = bots
            .iter()
            .map(|bot| json!({"bot": bot, "config": {"runtime": "claude"}}))
            .collect();
        let sign = SignIn::new(&projects);
        let rows = preflight(&config, &sign, &assignments, &Map::new(), false).await;
        for (bot, published) in bots.iter().zip([false, false, true, false]) {
            let head = match *bot {
                "git-empty" => String::new(),
                _ => sh(bot, &["rev-parse", "HEAD"]),
            };
            let row = row_of(&rows, bot);
            assert_eq!(row["repository_revision"], json!(head), "{bot}");
            assert_eq!(row["published"], json!(published), "{bot}");
        }
        let _ = std::fs::remove_dir_all(projects);
    }

    /// A projects folder with an AGENTS.md of `bytes` bytes for each of `count` bots hosted on runner r1.
    fn hosted(count: usize, bytes: usize) -> (Config, Vec<Value>) {
        let root = std::env::temp_dir().join(format!(
            "tico-instructions-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let mut assignments = vec![];
        for n in 0..count {
            let bot = format!("bot{n:03}");
            let path = root.join(format!("bot-{bot}"));
            std::fs::create_dir_all(&path).unwrap();
            std::fs::write(path.join("AGENTS.md"), "#".repeat(bytes)).unwrap();
            assignments.push(json!({"bot": bot, "runner_id": "r1", "mail_agent": true}));
        }
        let config = Config {
            path: PathBuf::new(),
            data: map(json!({"projects_dir": root.display().to_string(), "runner_id": "r1"})),
        };
        (config, assignments)
    }

    #[test]
    fn a_cold_runner_sends_its_instructions_over_several_heartbeats_the_hub_can_take() {
        let (config, assignments) = hosted(150, 10);
        let mut published = std::collections::HashMap::new();
        let (first, versions, more) =
            changed_agent_instructions(&config, &assignments, &published, usize::MAX);
        assert_eq!(
            (first.len(), versions.len(), more),
            (AGENT_INSTRUCTIONS_MAX, 100, true)
        );
        published.extend(versions);
        let (second, versions, more) =
            changed_agent_instructions(&config, &assignments, &published, usize::MAX);
        assert_eq!((second.len(), more), (50, false));
        assert!(second.keys().all(|bot| !first.contains_key(bot)));
        published.extend(versions);
        let (third, _, more) =
            changed_agent_instructions(&config, &assignments, &published, usize::MAX);
        assert!(third.is_empty() && !more);
        // A removed file is sent once as empty, to clear it.
        std::fs::remove_file(local_path(&config, "bot007").join("AGENTS.md")).unwrap();
        let (cleared, _, _) =
            changed_agent_instructions(&config, &assignments, &published, usize::MAX);
        assert_eq!(Value::Object(cleared), json!({"bot007": ""}));
        let _ = std::fs::remove_dir_all(config.projects_dir());
    }

    #[test]
    fn instructions_stop_at_the_byte_budget_and_mail_at_the_hubs_limits() {
        let (config, assignments) = hosted(30, 50_000);
        let budget = 3 * entry_bytes("bot000", &"#".repeat(50_000));
        let (sent, versions, more) =
            changed_agent_instructions(&config, &assignments, &Default::default(), budget);
        assert_eq!((sent.len(), versions.len(), more), (3, 3, true));
        let size: usize = sent
            .iter()
            .map(|(k, v)| entry_bytes(k, v.as_str().unwrap()))
            .sum();
        assert!(size <= budget);
        let mail = mail_agent_instructions(&config, &assignments);
        let size: usize = mail
            .iter()
            .map(|(k, v)| entry_bytes(k, v.as_str().unwrap()))
            .sum();
        assert!(mail.len() <= MAIL_INSTRUCTIONS_MAX && size <= MAIL_INSTRUCTIONS_BYTES);
        assert_eq!(
            mail.len(),
            MAIL_INSTRUCTIONS_BYTES / entry_bytes("bot000", &"#".repeat(50_000))
        );
        let (small, small_assignments) = hosted(25, 10);
        assert_eq!(
            mail_agent_instructions(&small, &small_assignments).len(),
            MAIL_INSTRUCTIONS_MAX
        );
        let _ = std::fs::remove_dir_all(config.projects_dir());
        let _ = std::fs::remove_dir_all(small.projects_dir());
    }

    /// A bot that keeps swapping its AGENTS.md for a link never has the runner send the hub what the link points to.
    #[test]
    fn instructions_swapped_for_a_link_during_a_heartbeat_are_never_followed() {
        use std::sync::atomic::AtomicBool;
        let (config, assignments) = hosted(1, 10);
        let root = config.projects_dir();
        let name = local_path(&config, "bot000").join("AGENTS.md");
        std::fs::write(root.join("private"), "only the runner may read this").unwrap();
        let stop = AtomicBool::new(false);
        let followed = std::thread::scope(|threads| {
            threads.spawn(|| {
                let next = root.join("next");
                while !stop.load(Ordering::Relaxed) {
                    std::fs::write(&next, "# A").unwrap();
                    std::fs::rename(&next, &name).unwrap();
                    std::os::unix::fs::symlink(root.join("private"), &next).unwrap();
                    std::fs::rename(&next, &name).unwrap();
                }
            });
            let private = json!("only the runner may read this");
            let mut followed = (false, false);
            for _ in 0..20_000 {
                let (sent, _, _) = changed_agent_instructions(
                    &config,
                    &assignments,
                    &Default::default(),
                    usize::MAX,
                );
                followed.0 |= sent.get("bot000") == Some(&private);
                let mail = mail_agent_instructions(&config, &assignments);
                followed.1 |= mail.get("bot000") == Some(&private);
            }
            stop.store(true, Ordering::Relaxed);
            followed
        });
        assert_eq!(followed, (false, false));
        let _ = std::fs::remove_dir_all(root);
    }

    /// A config whose projects folder holds a checkout (an AGENT.md) for each bot.
    fn checkouts(bots: &[&str]) -> Config {
        let root =
            std::env::temp_dir().join(format!("tico-preflight-{}", uuid::Uuid::new_v4().simple()));
        for bot in bots {
            let path = root.join(format!("bot-{bot}"));
            std::fs::create_dir_all(&path).unwrap();
            std::fs::write(path.join("AGENT.md"), "# Bot\n").unwrap();
        }
        Config {
            path: PathBuf::new(),
            data: map(json!({"projects_dir": root.display().to_string()})),
        }
    }

    /// Each assigned bot's readiness row for `runtime`, with the runtime's row as its own sign-in check reports it.
    async fn bot_rows(
        config: &Config,
        assignments: &[Value],
        runtime: &str,
    ) -> Vec<Map<String, Value>> {
        let (state, detail) = crate::hosts::bot_key_sign_in(runtime, assignments);
        let mut runtimes = Map::new();
        runtimes.insert(
            runtime.into(),
            json!({"installed": true, "authenticated": state, "detail": detail}),
        );
        let sign = SignIn::new(Path::new(&config.str("projects_dir")));
        preflight(config, &sign, assignments, &runtimes, false).await
    }

    fn row_of<'a>(rows: &'a [Map<String, Value>], bot: &str) -> &'a Map<String, Value> {
        rows.iter().find(|r| r["bot"] == bot).unwrap()
    }

    #[tokio::test]
    async fn explicit_named_and_shared_bot_roots_inside_the_install_are_not_ready() {
        let mut config = checkouts(&["guard-root", "guard-named", "guard-shared"]);
        let projects = config.projects_dir();
        for name in ["alias", "bot-named", "bot-source"] {
            std::os::unix::fs::symlink(crate::env::root(), projects.join(name)).unwrap();
        }
        config.data.insert(
            "repos".into(),
            json!({"guard-root": projects.join("alias/templates")}),
        );
        let assignments = vec![
            json!({"bot": "guard-root", "config": {"runtime": "codex"}}),
            json!({"bot": "guard-named", "config": {"runtime": "codex", "folder": "bot-named"}}),
            json!({"bot": "guard-shared", "config": {"runtime": "codex", "shared_from": "guard-source", "repo": "acme/bot-source"}}),
        ];
        let sign = SignIn::new(&projects);
        let rows = preflight(&config, &sign, &assignments, &Map::new(), false).await;
        for row in rows {
            assert_eq!(row["ready"], false);
            assert!(
                row["problems"]
                    .to_string()
                    .contains("inside the Tico install"),
                "{row:?}"
            );
            assert_eq!(row["repository_present"], false);
        }
        std::fs::remove_dir_all(projects).unwrap();
    }

    #[tokio::test]
    async fn a_bot_key_runtime_is_ready_per_bot_by_its_own_grant() {
        use crate::hosts::grants::set_credential_names;
        let config = checkouts(&["has-key", "no-key", "gateway"]);
        let pi_bots = [
            json!({"bot": "has-key", "config": {"runtime": "pi", "harness": "pi", "model": "kimi-k3"}}),
            json!({"bot": "no-key", "config": {"runtime": "pi", "harness": "pi", "model": "kimi-k3"}}),
            json!({"bot": "gateway", "config": {"runtime": "pi", "harness": "pi", "model": "tico-medium-1.0"}}),
        ];
        // The grants the server sent: one pi bot holds its OpenRouter key.
        set_credential_names(&json!({"has-key": ["OPENROUTER_API_KEY"]}));
        // One bot without its key marks the runtime missing, yet only that bot is not ready.
        // The Tico model needs no key of its own.
        assert_eq!(crate::hosts::bot_key_sign_in("pi", &pi_bots).0, "missing");
        let rows = bot_rows(&config, &pi_bots, "pi").await;
        let (has_key, no_key, gateway) = (
            row_of(&rows, "has-key"),
            row_of(&rows, "no-key"),
            row_of(&rows, "gateway"),
        );
        assert_eq!(
            (has_key["ready"].clone(), has_key["problems"].clone()),
            (json!(true), json!([]))
        );
        assert_eq!(no_key["ready"], json!(false));
        assert_eq!(no_key["problems"], json!(["OpenRouter API key required"]));
        assert_eq!(no_key["sign_in"], json!("missing"));
        assert_eq!(
            (gateway["ready"].clone(), gateway["problems"].clone()),
            (json!(true), json!([]))
        );
        // Once every bot holds its key, the runtime and every bot are ready.
        set_credential_names(&json!({
            "has-key": ["OPENROUTER_API_KEY"], "no-key": ["OPENROUTER_API_KEY"]
        }));
        assert_eq!(crate::hosts::bot_key_sign_in("pi", &pi_bots).0, "ready");
        for row in bot_rows(&config, &pi_bots, "pi").await.iter() {
            assert_eq!(
                (row["ready"].clone(), row["problems"].clone()),
                (json!(true), json!([])),
                "{row:?}"
            );
        }
        set_credential_names(&json!({}));
        let _ = std::fs::remove_dir_all(config.str("projects_dir"));
    }

    #[tokio::test]
    async fn a_bot_a_subscription_signs_in_reads_signed_in_and_one_without_it_still_reads_missing()
    {
        let config = checkouts(&["covered-bot", "bare-bot"]);
        let sign = SignIn::new(Path::new(&config.str("projects_dir")));
        let assignment = |bot: &str, subscriptions: Value| {
            json!({"bot": bot, "subscriptions": subscriptions,
            "config": {"runtime": "claude", "harness": "claude", "model": "claude-sonnet-5"}})
        };
        let assignments = vec![
            assignment("covered-bot", json!({"claude": "claude_token"})),
            assignment("bare-bot", json!({})),
        ];
        // The computer's own Claude login is missing: only the company subscription covers covered-bot.
        let runtimes = map(
            json!({"claude": {"installed": true, "authenticated": "missing", "detail": "Not signed in"}}),
        );
        let rows = preflight(&config, &sign, &assignments, &runtimes, false).await;
        let (covered, bare) = (row_of(&rows, "covered-bot"), row_of(&rows, "bare-bot"));
        assert_eq!(
            (covered["ready"].clone(), covered["sign_in"].clone()),
            (json!(true), json!("ready")),
            "{covered:?}"
        );
        assert_eq!(
            (bare["ready"].clone(), bare["sign_in"].clone()),
            (json!(false), json!("missing")),
            "{bare:?}"
        );
        // A refused login stays visible: the server's claim check must not read it as usable once the plan ends.
        let runtimes = map(
            json!({"claude": {"installed": true, "authenticated": "rejected", "detail": "Refused"}}),
        );
        let rows = preflight(&config, &sign, &assignments, &runtimes, false).await;
        let covered = row_of(&rows, "covered-bot");
        assert_eq!(
            (covered["ready"].clone(), covered["sign_in"].clone()),
            (json!(true), json!("rejected")),
            "{covered:?}"
        );
        let _ = std::fs::remove_dir_all(config.str("projects_dir"));
    }

    #[tokio::test]
    async fn claude_code_denies_are_named_only_where_its_turns_run_on_claude_code() {
        // Acme rc.3: a cloud machine with no Claude sign-in, whose bots all ran on the Gateway, still warned about
        // the Release Owner's Claude Code denies.
        let config = checkouts(&["deny-bot"]);
        let path = config.projects_dir().join("bot-deny-bot");
        std::fs::create_dir_all(path.join(".claude")).unwrap();
        std::fs::write(
            path.join(".claude/settings.json"),
            r#"{"permissions": {"deny": ["Bash(gh pr merge *)"]}}"#,
        )
        .unwrap();
        std::fs::write(
            path.join("AGENT.md"),
            "Merge with `gh pr merge --squash`.\n",
        )
        .unwrap();
        let sign = SignIn::new(Path::new(&config.str("projects_dir")));
        let assignments = vec![json!({"bot": "deny-bot",
            "config": {"runtime": "claude", "harness": "claude", "model": "claude-sonnet-5"}})];
        let denies = |rows: &[Map<String, Value>]| {
            row_of(rows, "deny-bot")["warnings"]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|w| w.as_str().unwrap_or_default().starts_with("Claude Code"))
                .count()
        };
        let missing = map(json!({"claude": {"installed": true, "authenticated": "missing"}}));
        let rows = preflight(&config, &sign, &assignments, &missing, false).await;
        assert_eq!(denies(&rows), 0, "{rows:?}");
        let ready = map(json!({"claude": {"installed": true, "authenticated": "ready"}}));
        let rows = preflight(&config, &sign, &assignments, &ready, false).await;
        assert_eq!(denies(&rows), 2, "{rows:?}");
        let _ = std::fs::remove_dir_all(config.str("projects_dir"));
    }
}

#[cfg(test)]
pub(crate) mod probe_tests {
    use super::*;
    use crate::util::write_script;

    /// PATH is process-wide. Hold this for fake runtimes and for probes, including those in
    /// maintenance. Take it before other test locks. A sync test uses `blocking_lock`.
    pub(crate) static PATH_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

    #[tokio::test]
    async fn timed_out_agy_probe_removes_unpack_and_stops_descendants() {
        let root = crate::gittests::Tmp::new();
        let exe = root.0.join("agy");
        write_script(
            &exe,
            r#"#!/bin/sh
set -e
echo "$TMPDIR" > "$0.tmp"
mkdir "$TMPDIR/runtime"
(sleep 2 && touch "$0.orphan") &
exit 0
"#,
        );
        let ran = run_env("antigravity", &[exe.to_str().unwrap(), "models"], 1, None).await;
        assert_eq!(ran, Err(true));
        let path = PathBuf::from(
            std::fs::read_to_string(exe.with_extension("tmp"))
                .unwrap()
                .trim(),
        );
        assert_eq!(
            path.parent().unwrap(),
            crate::hosts::antigravity::scratch_root()
        );
        assert!(!path.exists() && !path.with_extension("lock").exists());
        tokio::time::sleep(Duration::from_millis(1500)).await;
        assert!(!exe.with_extension("orphan").exists());
    }

    /// The caller holds PATH_LOCK until this drops. Restore PATH before removing the executables,
    /// even if a probe assertion unwinds.
    pub(crate) struct RuntimePath {
        pub(crate) root: PathBuf,
        before: Option<std::ffi::OsString>,
    }

    impl RuntimePath {
        pub(crate) fn new() -> Self {
            Self {
                root: std::env::temp_dir().join(uuid::Uuid::new_v4().to_string()),
                before: std::env::var_os("PATH"),
            }
        }

        pub(crate) fn install(self) -> Self {
            let mut path = self.root.join("bin").into_os_string();
            if let Some(before) = &self.before {
                path.push(":");
                path.push(before);
            }
            std::env::set_var("PATH", path);
            self
        }
    }

    impl Drop for RuntimePath {
        fn drop(&mut self) {
            match &self.before {
                Some(path) => std::env::set_var("PATH", path),
                None => std::env::remove_var("PATH"),
            }
            let removed = std::fs::remove_dir_all(&self.root);
            if !std::thread::panicking() {
                removed.unwrap();
            }
        }
    }

    pub(crate) fn fake_runtimes(version: &str) -> RuntimePath {
        let runtimes = RuntimePath::new();
        let bin = runtimes.root.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        for rt in crate::harness_tools::runtimes() {
            let exe = bin.join(crate::harness_tools::executable_for(&rt));
            write_script(
                &exe,
                &format!("#!/bin/sh\necho '{version} (Claude Code)'\n"),
            );
        }
        runtimes.install()
    }

    #[tokio::test]
    async fn unwinding_a_probe_restores_path_and_removes_its_runtimes() {
        let _guard = PATH_LOCK.lock().await;
        let before = std::env::var_os("PATH");
        let fixture = fake_runtimes("1.0.0");
        let root = fixture.root.clone();
        assert_ne!(std::env::var_os("PATH"), before);
        let result = std::panic::catch_unwind(move || {
            let _fixture = fixture;
            std::panic::resume_unwind(Box::new(()));
        });
        assert!(result.is_err());
        assert!(!root.exists());
        assert_eq!(std::env::var_os("PATH"), before);
    }

    #[tokio::test]
    async fn antigravity_preflight_requires_its_own_sign_in() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("1.0.0");
        let root = &fixture.root;
        let agy = root.join("bin/agy");
        let config = Config {
            path: root.join("runner.json"),
            data: Map::new(),
        };
        let sign = SignIn::new(root);
        let client = Client::new("http://localhost:1", "", 1, 0).unwrap();
        let assignment = json!({"bot": crate::sessions::RELATIONSHIP_WORKER,
            "config": {"runtime": "antigravity", "harness": "antigravity"}});
        let assignments = [assignment];
        let mut reports = vec![];
        for output in [
            "Please sign in to view available models.",
            "Available models",
        ] {
            write_script(
                &agy,
                &format!("#!/bin/sh\n[ \"$1\" = --version ] && echo 1.5.15 && exit\n[ \"$1\" = models ] || exit 1\necho '{output}'\n"),
            );
            let (rows, _) =
                probe_all(&config, &sign, &client, &assignments, true, &Rows::new()).await;
            let runtimes = runtime_report(&config, &sign, &assignments, true, &rows);
            reports.push(
                preflight(&config, &sign, &assignments, &runtimes, true)
                    .await
                    .remove(0),
            );
        }

        assert_eq!(reports[0]["ready"], false);
        assert_eq!(reports[0]["sign_in"], "missing");
        assert_eq!(reports[1]["ready"], true);
        assert_eq!(reports[1]["sign_in"], "ready");
    }

    /// `agy models` is Antigravity's sign-in check and its model list (`model_list = "command"`): one run gives the row
    /// its `listed_models`, which the heartbeat carries only to a server whose config takes them.
    #[tokio::test]
    async fn the_sign_in_checks_agy_models_list_is_the_antigravity_rows_models() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("1.0.0");
        let root = &fixture.root;
        let ran = root.join("models-ran");
        write_script(
            &root.join("bin/agy"),
            &format!(
                "#!/bin/sh\n[ \"$1\" = --version ] && echo 1.5.30 && exit\n[ \"$1\" = models ] || exit 1\n\
                 echo x >> '{}'\necho 'Fetching available models...'\n\
                 printf 'gemini-helium-low\\tGemini Helium (Low)\\ngemini-helium-high\\tGemini Helium (High)\\n'\n",
                ran.display()
            ),
        );
        let config = Config {
            path: root.join("runner.json"),
            data: Map::new(),
        };
        let sign = SignIn::new(root);
        let client = Client::new("http://localhost:1", "", 1, 0).unwrap();
        let (rows, _) = probe_all(&config, &sign, &client, &[], true, &Rows::new()).await;
        let runtimes = runtime_report(&config, &sign, &[], true, &rows);
        let runs = std::fs::read_to_string(&ran)
            .unwrap_or_default()
            .lines()
            .count();
        let doc = document(&runtimes, &[], root);

        assert_eq!(runtimes["antigravity"]["authenticated"], "ready");
        assert_eq!(
            runtimes["antigravity"]["listed_models"],
            json!([{"slug": "gemini-helium", "efforts": ["low", "high"], "default_effort": "high",
                    "display_name": "Gemini Helium"}])
        );
        assert_eq!(runs, 1, "the list is the sign-in check's own output");
        assert!(
            doc["runtimes"]["antigravity"]
                .get("listed_models")
                .is_none(),
            "not to a server whose config has not said it takes them"
        );
    }

    /// A server that takes `listed_models` but not a model's `legacy` is sent a list without one, and a list with one
    /// is withheld whole: dropping only the field would offer Claude Code's older models as current.
    #[test]
    fn a_list_with_a_legacy_model_goes_only_to_a_server_that_takes_legacy() {
        let plain =
            json!([{"slug": "claude-opus-5-5", "efforts": ["high"], "default_effort": null}]);
        let legacy = json!([{"slug": "claude-opus-5-5", "efforts": ["high"], "default_effort": null},
                            {"slug": "claude-opus-4-6", "efforts": [], "default_effort": null, "legacy": true}]);
        let gate = |list: &Value| {
            [(false, false), (true, false), (true, true)]
                .map(|(models, legacy)| takes_listed(Some(list), models, legacy))
        };
        assert_eq!(gate(&plain), [false, true, true]);
        assert_eq!(gate(&legacy), [false, false, true]);
    }

    /// A signed-in Claude Code is asked for its models with a stream-json `initialize` alone (`model_report`), once per
    /// login and version within the hour; the row carries them as `listed_models`, a server that has not said it takes
    /// them gets none, and a signed-out Claude Code, or one the app's key signs in, is not asked.
    #[tokio::test]
    async fn a_signed_in_claude_codes_initialize_answer_is_the_claude_rows_models() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("1.0.0");
        let root = &fixture.root;
        let asked = root.join("asked");
        let status = root.join("status.json");
        let answer = root.join("answer.json");
        std::fs::write(&status, r#"{"loggedIn": true}"#).unwrap();
        let reply = json!({"type": "control_response", "response": {"subtype": "success", "request_id": "tico-models",
        "response": {"models": [
            {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5",
             "supportedEffortLevels": ["low", "high"]},
            {"value": "claude-opus-4-6", "resolvedModel": "claude-opus-4-6", "displayName": "Opus 4.6",
             "overflow": true}
        ]}}});
        std::fs::write(&answer, reply.to_string() + "\n").unwrap();
        write_script(
            &root.join("bin/claude"),
            &format!(
                "#!/bin/sh\ncase \"$1\" in\n--version) echo '2.1.353 (Claude Code)' ;;\nauth) cat '{status}' ;;\n\
                 -p) read -r line; echo x >> '{asked}'; cat '{answer}' ;;\nesac\n",
                status = status.display(),
                asked = asked.display(),
                answer = answer.display()
            ),
        );
        let config = Config {
            path: root.join("runner.json"),
            data: Map::new(),
        };
        let sign = SignIn::new(root);
        let client = Client::new("http://localhost:1", "", 1, 0).unwrap();
        let asks = || {
            std::fs::read_to_string(&asked)
                .unwrap_or_default()
                .lines()
                .count()
        };
        let own = ("claude".to_string(), String::new());
        let (rows, _) = probe_all(&config, &sign, &client, &[], true, &Rows::new()).await;
        let runtimes = runtime_report(&config, &sign, &[], true, &rows);
        let doc = document(&runtimes, &[], root);
        let (again, _) = probe_all(&config, &sign, &client, &[], true, &rows).await;
        let asked_once = asks();
        std::fs::write(&status, r#"{"loggedIn": false}"#).unwrap();
        let (out, _) = probe_all(&config, &sign, &client, &[], true, &again).await;
        let asked_signed_out = asks();
        // A key the app gave this computer signs its turns in, which the ask would go without.
        std::fs::write(&status, r#"{"loggedIn": true}"#).unwrap();
        std::fs::create_dir_all(root.join("secrets")).unwrap();
        std::fs::write(
            root.join("secrets").join(crate::signin::COMPUTER_KEYS_FILE),
            "ANTHROPIC_API_KEY=sk-test\n",
        )
        .unwrap();
        let (keyed, _) = probe_all(&config, &sign, &client, &[], true, &out).await;
        let asked_keyed = asks();

        assert_eq!(runtimes["claude"]["authenticated"], "ready");
        let listed = json!([
            {"slug": "claude-opus-5-5", "efforts": ["low", "high"], "default_effort": null, "display_name": "Opus 5.5"},
            {"slug": "claude-opus-4-6", "efforts": [], "default_effort": null, "display_name": "Opus 4.6",
             "legacy": true}
        ]);
        assert_eq!(runtimes["claude"]["listed_models"], listed);
        assert_eq!(again[&own]["listed_models"], listed);
        assert_eq!(asked_once, 1, "asked once within the hour");
        assert!(
            doc["runtimes"]["claude"].get("listed_models").is_none(),
            "not to a server whose config has not said it takes them"
        );
        assert!(out[&own].get("listed_models").is_none());
        assert_eq!(asked_signed_out, 1, "a signed-out Claude Code is not asked");
        assert_eq!(keyed[&own]["authenticated"], "ready");
        assert!(keyed[&own].get("listed_models").is_none());
        assert_eq!(asked_keyed, 1, "nor one the app's key signs in");
    }

    /// A ChatGPT login whose refresh token died still reads "Logged in using ChatGPT" in `codex login status`, which
    /// only reads its file; Codex's own `account/read` (as T3 Code reads it) then has no account and needs a sign-in,
    /// so the row says missing and Settings offers Reconnect. A Codex that cannot answer it keeps the status's word.
    #[tokio::test]
    async fn a_codex_login_its_app_server_finds_signed_out_is_missing() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("codex-cli 0.172.0");
        let root = &fixture.root;
        let reply = root.join("account.json");
        write_script(
            &root.join("bin/codex"),
            &format!(
                concat!(
                    "#!/bin/sh\n",
                    "case \"$1 $2\" in\n",
                    "  \"login status\") echo 'Logged in using ChatGPT'; exit 0 ;;\n",
                    "  \"--version \") echo 'codex-cli 0.172.0'; exit 0 ;;\n",
                    "  \"app-server \")\n",
                    "    read -r init; echo '{{\"id\":1,\"result\":{{}}}}'\n",
                    "    read -r initialized; read -r account\n",
                    "    case \"$account\" in *'\"account/read\"'*) cat '{}' ;; esac\n",
                    "    read -r rest; exit 0 ;;\n",
                    "esac\n",
                    "exit 2\n",
                ),
                reply.display()
            ),
        );
        let sign = SignIn::new(root);
        let client = Client::new("http://localhost:1", "", 1, 0).unwrap();
        let mut seen = vec![];
        for answer in [
            r#"{"id":2,"result":{"account":null,"requiresOpenaiAuth":true}}"#,
            r#"{"id":2,"result":{"account":{"type":"chatgpt","email":"ops@acme.example","planType":"plus"},"requiresOpenaiAuth":true}}"#,
            r#"{"id":2,"error":{"code":-32601,"message":"method not found"}}"#,
        ] {
            std::fs::write(&reply, format!("{answer}\n")).unwrap();
            let row = runtime_readiness("codex", &sign, &client, &[], None).await;
            seen.push(text_of(&row["authenticated"]));
        }
        assert_eq!(seen, ["missing", "ready", "ready"]);
    }

    /// A Claude Code slow to start still has its version read, as T3 Code waits 20 s for it: read as unknown, every
    /// turn on it would run with steering and `--effort` off.
    #[tokio::test]
    async fn a_claude_code_slow_to_answer_its_version_still_reports_it() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("2.1.332");
        let root = &fixture.root;
        crate::util::write_script(
            &root.join("bin/claude"),
            "#!/bin/sh\n[ \"$1\" = --version ] && sleep 6\necho '2.1.332 (Claude Code)'\n",
        );
        let sign = SignIn::new(root);
        let client = Client::new("http://localhost:1", "", 1, 0).unwrap();
        let row = runtime_readiness("claude", &sign, &client, &[], None).await;
        assert_eq!(row["version"], "2.1.332 (Claude Code)");
    }

    #[test]
    fn the_timer_probes_once_per_ten_minutes_and_each_event_adds_one_probe() {
        let start = Instant::now();
        let at = |secs: u64| start + Duration::from_secs(secs);
        let mut schedule = Schedule::default();
        assert!(
            !schedule.due(at(0)),
            "nothing is due before the start-up probe"
        );
        schedule.ran(at(0));
        let mut probes = 0;
        for pass in 1..=240 {
            // An hour of heartbeat passes, one every 15 s.
            if schedule.due(at(15 * pass)) {
                schedule.ran(at(15 * pass));
                probes += 1;
            }
        }
        assert_eq!(probes, 6, "one probe per ten-minute window");
        schedule.request();
        schedule.request();
        schedule.request();
        assert!(schedule.due(at(3615)), "an event makes a probe due");
        schedule.ran(at(3615));
        assert!(!schedule.due(at(3630)), "one event is one probe");
    }

    #[tokio::test]
    async fn an_event_ends_the_wait_once_and_only_the_timer_ends_it_otherwise() {
        let probed = std::sync::Mutex::new(Probed::default());
        let wake = Notify::new();
        probed.lock().unwrap().schedule.ran(Instant::now());
        wake.notify_one();
        wake.notify_one();
        wake.notify_one();
        tokio::time::timeout(Duration::from_secs(2), wait_due(&probed, &wake))
            .await
            .expect("an event makes a probe due");
        probed.lock().unwrap().schedule.ran(Instant::now());
        assert!(
            tokio::time::timeout(Duration::from_millis(100), wait_due(&probed, &wake))
                .await
                .is_err(),
            "no event and no timer: no probe"
        );
        wake.notify_one();
        tokio::time::timeout(Duration::from_secs(2), wait_due(&probed, &wake))
            .await
            .expect("the next event makes one more probe");
    }

    /// The probe reads each login's folder and sharing, and the config entries that pick it: a change in either changes
    /// the inputs, so a probe runs (runner.rs maintain).
    #[test]
    fn the_probe_inputs_change_with_a_profiles_folder_or_how_it_is_shared() {
        let assignments = json!([{"profile": "acme", "bot": "inbound-sales-owner", "config": {"runtime": "claude"}}]);
        let inputs = |dir: &str, share: bool| {
            let data = json!({"profiles": {"acme": {"dir": dir, "share_operator": share}}, "default_profile": "acme"}).as_object().unwrap().clone();
            probe_inputs(
                &Config {
                    path: PathBuf::new(),
                    data,
                },
                assignments.as_array().unwrap(),
                false,
            )
        };
        let before = inputs("/p/acme", false);
        assert_eq!(
            before,
            inputs("/p/acme", false),
            "the same config reads the same inputs"
        );
        assert_ne!(before, inputs("/p/moved", false), "a moved folder");
        assert_ne!(
            before,
            inputs("/p/acme", true),
            "a login that now shares the operator's"
        );
    }

    /// The probe keeps the account it read, but the row shows the account read last, so a background read that finished
    /// after the probe is on the next heartbeat (finding 5).
    #[test]
    fn a_composed_row_shows_the_account_read_last_not_the_one_the_probe_stored() {
        let config = Config {
            path: PathBuf::new(),
            data: json!({"profiles": {"live-acct": {"dir": "/p/live-acct"}}})
                .as_object()
                .unwrap()
                .clone(),
        };
        let assignments =
            json!([{"profile": "live-acct", "bot": "live-bot", "config": {"runtime": "claude"}}]);
        let root = std::env::temp_dir().join(format!(
            "tico-probe-account-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let sign = SignIn::new(&root.join("projects"));
        let mut rows = Rows::new();
        let stored = json!({"installed": true, "authenticated": "ready", "detail": "Signed in", "version": "2.1.300"});
        rows.insert(
            ("claude".into(), "live-acct".into()),
            stored.as_object().unwrap().clone(),
        );
        let shown = |rows: &Rows| {
            runtime_report(&config, &sign, assignments.as_array().unwrap(), false, rows)["claude"]
                ["profiles"]["live-acct"]["account"]
                .clone()
        };
        crate::accounts::remember("live-acct", "claude", json!({"email": "first@example.com"}));
        assert_eq!(shown(&rows)["email"], "first@example.com");
        crate::accounts::remember(
            "live-acct",
            "claude",
            json!({"email": "second@example.com"}),
        );
        assert_eq!(
            shown(&rows)["email"],
            "second@example.com",
            "the next heartbeat shows the read that finished after the probe"
        );
        crate::accounts::forget("live-acct", "claude");
    }

    /// A row that is not ready shows no account, even one a background read kept after a sign-out: the overlay follows the
    /// sign-in state, as the stored row did before (finding 2 of the re-review).
    #[test]
    fn a_row_that_is_not_ready_shows_no_account() {
        let config = Config {
            path: PathBuf::new(),
            data: json!({"profiles": {"gated-acct": {"dir": "/p/gated-acct"}}})
                .as_object()
                .unwrap()
                .clone(),
        };
        let assignments =
            json!([{"profile": "gated-acct", "bot": "gated-bot", "config": {"runtime": "claude"}}]);
        let root = std::env::temp_dir().join(format!(
            "tico-probe-gated-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let sign = SignIn::new(&root.join("projects"));
        let mut rows = Rows::new();
        let missing = json!({"installed": true, "authenticated": "missing", "detail": "Not signed in", "version": "2.1.300"});
        rows.insert(
            ("claude".into(), "gated-acct".into()),
            missing.as_object().unwrap().clone(),
        );
        crate::accounts::remember("gated-acct", "claude", json!({"email": "old@example.com"}));
        let report = runtime_report(
            &config,
            &sign,
            assignments.as_array().unwrap(),
            false,
            &rows,
        );
        let row = &report["claude"]["profiles"]["gated-acct"];
        assert_eq!(
            row["authenticated"], "missing",
            "the row is there, and not ready"
        );
        assert!(row.get("account").is_none(), "and shows no account");
        // The same login once it is ready shows the account, so the overlay itself still works.
        rows.insert(
            ("claude".into(), "gated-acct".into()),
            json!({"installed": true, "authenticated": "ready", "version": "2.1.300"})
                .as_object()
                .unwrap()
                .clone(),
        );
        let report = runtime_report(
            &config,
            &sign,
            assignments.as_array().unwrap(),
            false,
            &rows,
        );
        assert_eq!(
            report["claude"]["profiles"]["gated-acct"]["account"]["email"],
            "old@example.com"
        );
        crate::accounts::forget("gated-acct", "claude");
    }
}
