//! The environment a turn runs in (`Runner.environment` in the old Python runner): the process's own settings,
//! the bot's live vault grants, and the hub variables, PATH and git identity Tico sets itself.

use std::collections::{BTreeMap, BTreeSet};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::client::Client;
use crate::util::text_of;

pub type Env = BTreeMap<String, String>;

/// How a credential file's name starts (a grant of kind "file"): the variable it is granted under holds its path.
pub const CREDENTIAL_FILE: &str = "tico-credential-";

/// Whether a variable of `env` points at a credential file: one written for each attempt and removed when it settles.
pub fn has_credential_file(env: &Env) -> bool {
    env.values().any(|v| {
        Path::new(v)
            .file_name()
            .and_then(|n| n.to_str())
            .is_some_and(|n| n.starts_with(CREDENTIAL_FILE))
    })
}

/// The process settings a turn and the runner's own git keep (`runner_support/safe_git.py` _SETTINGS), plus `LC_*`.
pub const SETTINGS: &[&str] = &[
    "HOME",
    "PATH",
    "SHELL",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "TZ",
    "TERM",
    "COLORTERM",
    "CODEX_HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GIT_SSL_CAINFO",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PYENV_ROOT",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "GOPATH",
    "JAVA_HOME",
    "SSH_AUTH_SOCK",
];
pub const RUNNER_HUB_ENV: &[&str] = &[
    "HUB_TOKEN",
    "HUB_API_URL",
    "HUB_WORKSPACE",
    "HUB_EMPLOYEE",
    "HUB_OPERATION_ID",
    "HUB_BOT",
    "HUB_DIR",
    "HUB_DB",
    "HUB_HUMAN_OVERRIDE",
    "HUB_INGEST_TOKEN",
    "HUB_RUNNER_CONFIG",
    "HUB_TASK_ID",
    "HUB_BOT_FOLDER",
];
pub const RESERVED_ENV: &[&str] = &[
    "HOME",
    "PATH",
    "SHELL",
    "PYTHONPATH",
    "PYTHONHOME",
    "NODE_OPTIONS",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "TICO_AGENT_CONFIG_DIR",
    "TICO_BROWSER_PROXY",
    "TICO_CATALOG_DIR",
    "TICO_CONFIG",
    "TICO_CRED_SOCKET",
    "TICO_ENVIRONMENTS_DIR",
    "TICO_PROFILE",
    "TICO_PROJECTS",
    "TICO_PROJECTS_DIR",
    "TICO_REGISTRY_DIR",
];
pub const RESERVED_PREFIXES: &[&str] = &[
    "TICO_RUNNER_",
    "TICO_TOOL_",
    "TICO_TURN_",
    "TICO_CREDENTIAL_",
    "TICO_ROOT",
    "TICO_HUB_",
    "TICO_GITHUB_",
    "TICO_TOKEN",
    "DYLD_",
    "LD_",
];
/// Keys a turn never inherits unless a grant brings them (`runner_support/op.py` SECRET_KEYS).
pub const SECRET_KEYS: &[&str] = &[
    "OPENROUTER_API_KEY",
    "HUB_INGEST_TOKEN",
    "OP_SERVICE_ACCOUNT_TOKEN",
];

pub fn process_environment() -> Env {
    std::env::vars()
        .filter(|(k, _)| SETTINGS.contains(&k.as_str()) || k.starts_with("LC_"))
        .chain(test_home().map(|home| ("HOME".to_string(), home.display().to_string())))
        .collect()
}

/// The operator's own HOME: this process's.
pub fn operator_home() -> PathBuf {
    test_home().unwrap_or_else(|| PathBuf::from(std::env::var("HOME").unwrap_or_default()))
}

/// A test's private stand-in for this process's HOME (tests::OPERATOR_HOME).
#[cfg(test)]
fn test_home() -> Option<PathBuf> {
    tests::OPERATOR_HOME.with(|h| h.borrow().clone())
}

#[cfg(not(test))]
fn test_home() -> Option<PathBuf> {
    None
}

/// Whether a granted credential's variable is one the turn sets itself or the computer runs on.
pub fn reserved_credential(key: &str) -> bool {
    static NAME: OnceLock<Regex> = OnceLock::new();
    let name = NAME.get_or_init(|| Regex::new(r"^[A-Z_][A-Z0-9_]*$").unwrap());
    !key.is_empty()
        && (!name.is_match(key)
            || RESERVED_ENV.contains(&key)
            || RUNNER_HUB_ENV.contains(&key)
            || RESERVED_PREFIXES.iter().any(|p| key.starts_with(p)))
}

/// The Tico checkout this runner belongs to (`HUB_DIR`): `TICO_ROOT`, else the first directory above the
/// executable that holds `clients/hubmcp.py`.
pub fn root() -> PathBuf {
    static ROOT: OnceLock<PathBuf> = OnceLock::new();
    ROOT.get_or_init(|| {
        if let Ok(r) = std::env::var("TICO_ROOT") {
            if !r.is_empty() {
                return PathBuf::from(r);
            }
        }
        let exe = std::env::current_exe()
            .ok()
            .and_then(|p| p.canonicalize().ok());
        let mut dir = exe.as_deref().and_then(Path::parent).map(Path::to_path_buf);
        while let Some(d) = dir {
            if d.join("clients").join("hubmcp.py").is_file() {
                return d;
            }
            dir = d.parent().map(Path::to_path_buf);
        }
        std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
    })
    .clone()
}

/// The Python that runs `hub` and the hub MCP server: `TICO_RUNNER_PYTHON`, the checkout's runner venv, its
/// cloud venv, else `python3` on PATH. Its directory goes first on the turn's PATH, as the Python runner puts
/// its own interpreter there.
pub fn python() -> PathBuf {
    static PY: OnceLock<PathBuf> = OnceLock::new();
    PY.get_or_init(|| {
        if let Ok(p) = std::env::var("TICO_RUNNER_PYTHON") {
            if !p.is_empty() {
                return PathBuf::from(p);
            }
        }
        for venv in [
            "runtime/runner-venv/bin/python",
            "runtime/cloud-venv/bin/python",
        ] {
            let p = root().join(venv);
            if p.exists() {
                return p;
            }
        }
        which("python3", &std::env::var("PATH").unwrap_or_default())
            .unwrap_or_else(|| PathBuf::from("python3"))
    })
    .clone()
}

pub fn which(name: &str, path: &str) -> Option<PathBuf> {
    if name.contains('/') {
        let p = PathBuf::from(name);
        return is_executable(&p).then_some(p);
    }
    path.split(':')
        .filter(|d| !d.is_empty())
        .map(|d| Path::new(d).join(name))
        .find(|p| is_executable(p))
}

fn is_executable(p: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(p)
        .map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}

/// What one turn's vault grants put in its environment, kept to scrub and to clean up after it.
#[derive(Default)]
pub struct Vault {
    pub values: Vec<String>,
    /// The hub's ids of the secrets among them that a later turn may be granted again.
    pub granted: BTreeSet<String>,
    pub names: BTreeSet<String>,
    pub files: Vec<PathBuf>,
    file_vars: BTreeMap<String, usize>,
    /// The turn's relay to the Tico AI Gateway (gateway_relay.rs), stopped with the vault.
    pub relay: Option<crate::gateway_relay::Relay>,
    pub model_exit: Option<crate::model_exit::Local>,
    model_exit_home: Option<crate::model_subscriptions::ClaudeConfig>,
    pub turn_user: Option<crate::turn_users::Lease>,
    /// The company subscriptions this turn signs in with (crate::model_subscriptions).
    pub subscriptions: Vec<crate::model_subscriptions::Delivered>,
    /// The bot's browser proxy, and the OS users this turn lets use it (crate::browser_exit).
    pub browser_exit: Option<crate::browser_exit::Admission>,
    /// Isolated per-turn Xvfb display and temporary browser profile (crate::screen::TurnDisplay), dropped at turn end.
    pub turn_display: Option<crate::screen::TurnDisplay>,
    /// The granted tools whose calls go through the Tico tool proxy (backend/tool_proxy.py): for the prompt's line.
    pub tools: Vec<ProxiedTool>,
    /// The MCP servers the turn's grants bring, with no bot.yaml entry (crate::mcp::granted).
    pub mcp: Vec<Value>,
    /// The attempt's proxy tokens, lent to the runner's tool relay under the conversation's stand-ins
    /// (crate::tool_relay): dropped with the vault, the stand-ins open nothing.
    pub tool_leases: Vec<crate::tool_relay::Lease>,
}

/// A tool the turn calls through the Tico proxy: the key's variable holds a proxy token, `url_env` the proxy address.
#[derive(Clone, Debug, PartialEq)]
pub struct ProxiedTool {
    pub name: String,
    pub env: String,
    pub url_env: String,
    pub url: String,
    /// The vendor address the proxy forwards to (the tool's API address), or empty from an older server.
    pub base: String,
}

/// A tool's setting (backend/tool_settings.py): a plain variable, delivered as is and never masked.
pub fn is_setting(item: &Value) -> bool {
    item["kind"].as_str() == Some("setting")
}

/// The proxy address a grant names, or None for a grant that carries its real value (a `computer` tool, or a server
/// older than the proxy). Its path is joined to the address this runner reaches the server by, which a Docker or
/// private-network runner may know under another name than the server's public one. Only a `TICO_TOOL_*_URL` name.
pub fn proxied_tool(item: &Value, server: &str) -> Option<ProxiedTool> {
    static NAME: OnceLock<Regex> = OnceLock::new();
    let name = NAME.get_or_init(|| Regex::new(r"^TICO_TOOL_[A-Z0-9_]+_URL$").unwrap());
    let url = item["proxy_url"].as_str().filter(|u| !u.is_empty())?;
    let url_env = item["url_env"].as_str().filter(|k| name.is_match(k))?;
    let path = url.find("/api/v2/tool-proxy/").map(|i| &url[i..]);
    let url = match path {
        Some(p) if !server.is_empty() => format!("{}{p}", server.trim_end_matches('/')),
        _ => url.to_string(),
    };
    let env = item["env"].as_str().unwrap_or_default().to_string();
    let label = item["tool"]
        .as_str()
        .or_else(|| item["name"].as_str())
        .filter(|n| !n.is_empty())
        .unwrap_or(&env)
        .to_string();
    Some(ProxiedTool {
        name: label,
        env,
        url_env: url_env.to_string(),
        url,
        base: item["base_url"].as_str().unwrap_or_default().to_string(),
    })
}

impl Vault {
    pub fn model_exit_environment(&mut self, state: &Path, env: &mut Env) -> Result<(), String> {
        let Some(exit) = &self.model_exit else {
            return Ok(());
        };
        if exit.provider == crate::model_exit::Provider::Codex {
            bypass_loopback_proxy(env);
            return Ok(()); // Codex uses its per-attempt subscription home (hosts/codex.rs).
        }
        let home = crate::model_subscriptions::ClaudeConfig::new(state, env)?;
        env.retain(|key, _| !competing_claude_env(key));
        env.insert("CLAUDE_CONFIG_DIR".into(), home.path.display().to_string());
        env.insert("CLAUDE_CODE_OAUTH_TOKEN".into(), exit.token.clone());
        env.insert("ANTHROPIC_BASE_URL".into(), exit.url.clone());
        env.insert(
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC".into(),
            "1".into(),
        );
        bypass_loopback_proxy(env);
        self.model_exit_home = Some(home);
        Ok(())
    }

    /// A subscription host never receives the Gateway token. Its file grants keep their existing bot UID;
    /// a Gateway primary or fallback gets private copies accessible only by its leased user.
    /// The identity a hop runs as and the files it reads. `isolated` is the hop harness's `isolated_user` capability:
    /// a leased turn runs such a harness as its own user, with private copies of its file credentials, its own HOME and
    /// TMPDIR. Any other harness keeps owner-only sign-in files in the bot's home (Claude Code, Codex and the rest), so
    /// it runs as `bot` with the files in the bot's turn directory, lease or not.
    /// A Tico model needs the relay, and under isolation its own user too; on a cloud machine (gateway_relay.rs
    /// `Separation::TrustGroup`) it runs on the relay alone, as this runner's user.
    pub fn for_model(
        &mut self,
        env: &mut Env,
        model: Option<&str>,
        isolated: bool,
    ) -> Result<Option<(u32, u32)>, String> {
        self.for_model_under(env, model, isolated, crate::isolation::enabled())
    }

    pub(crate) fn for_model_under(
        &mut self,
        env: &mut Env,
        model: Option<&str>,
        isolated: bool,
        isolation: bool,
    ) -> Result<Option<(u32, u32)>, String> {
        let gateway = crate::hosts::pi::is_gateway(model);
        if gateway && (self.relay.is_none() || isolation && self.turn_user.is_none()) {
            return Err("Tico model turn has no private user and relay (not_isolated)".into());
        }
        if !gateway {
            for name in [
                crate::gateway_relay::KEY_ENV,
                crate::gateway_relay::URL_ENV,
                crate::gateway_relay::DIR_ENV,
            ] {
                env.remove(name);
            }
        }
        let Some(user) = &self.turn_user else {
            return Ok(None);
        };
        let own = gateway || isolated;
        let (id, dir) = if own {
            (user.identity(), user.dir.clone())
        } else {
            (
                crate::isolation::identity().ok_or("missing Docker bot identity")?,
                crate::isolation::turn_dir(),
            )
        };
        user.move_files(env, &mut self.files, id, &dir)?;
        if let Some(admission) = self.browser_exit.as_mut() {
            admission.allow(id.0); // the user this hop's browser runs as
        }
        for (name, index) in &self.file_vars {
            env.insert(name.clone(), self.files[*index].display().to_string());
        }
        if own {
            user.private_home(env)?;
            for name in ["TMPDIR", "TMP", "TEMP"] {
                env.insert(name.into(), user.dir.display().to_string());
            }
        }
        if gateway {
            env.insert(
                crate::gateway_relay::DIR_ENV.into(),
                user.dir.join("pi").display().to_string(),
            );
        } else if own {
            // pi's agent directory (hosts::pi::write_agent_dir) is this lease's own too: a folder in the shared
            // workspace made by one leased user cannot be written by the next. Not `pi`, so a fallback hop off the
            // Gateway on this lease reads no Gateway models.json.
            env.insert(
                crate::gateway_relay::DIR_ENV.into(),
                user.dir.join("pi-agent").display().to_string(),
            );
        }
        Ok(own.then_some(user.identity()))
    }

    pub fn remove_files(&mut self) {
        remove_files(&mut self.files);
    }

    fn take_cleanup(&mut self, scratch: Option<crate::sessions::TurnScratch>) -> Cleanup {
        // Revoke access now, even when the blocking pool is busy. Dropping the relay aborts
        // its listener, but its configuration directory belongs to the blocking cleanup.
        self.tool_leases.clear();
        self.browser_exit.take();
        let relay_dir = self.relay.take().and_then(|mut relay| relay.dir.take());
        self.model_exit.take();
        if let Some(display) = &self.turn_display {
            display.disconnect();
        }
        if let Some(user) = &mut self.turn_user {
            user.revoke();
        }
        Cleanup {
            files: std::mem::take(&mut self.files),
            subscriptions: std::mem::take(&mut self.subscriptions),
            model_exit_home: self.model_exit_home.take(),
            turn_display: self.turn_display.take(),
            relay_dir,
            scratch,
            turn_user: self.turn_user.take(),
        }
    }

    /// Only an orderly shutdown drains in-flight calls and permits the UID to be reused.
    pub(crate) async fn finish_turn(
        &mut self,
        state: PathBuf,
        aid: &str,
        scratch: Option<crate::sessions::TurnScratch>,
    ) -> Vec<String> {
        if let Some(relay) = &mut self.relay {
            relay.stop().await;
        }
        if let Some(exit) = &mut self.model_exit {
            exit.stop().await;
        }
        let mut cleanup = self.take_cleanup(scratch);
        let _permit = cleanup
            .turn_user
            .as_mut()
            .map(crate::turn_users::Lease::permit_while_waiting);
        let aid = aid.to_owned();
        let (subscriptions, refreshed) =
            tokio::task::spawn_blocking(move || cleanup.finish(&state, &aid))
                .await
                .expect("turn cleanup failed before refreshed credentials could be masked");
        self.subscriptions = subscriptions;
        refreshed
    }
}

fn remove_files(files: &mut Vec<PathBuf>) {
    for file in files.drain(..) {
        let _ = std::fs::remove_file(file);
    }
}

struct Cleanup {
    files: Vec<PathBuf>,
    subscriptions: Vec<crate::model_subscriptions::Delivered>,
    model_exit_home: Option<crate::model_subscriptions::ClaudeConfig>,
    turn_display: Option<crate::screen::TurnDisplay>,
    relay_dir: Option<PathBuf>,
    scratch: Option<crate::sessions::TurnScratch>,
    turn_user: Option<crate::turn_users::Lease>,
}

impl Cleanup {
    fn has_work(&self) -> bool {
        !self.files.is_empty()
            || self.subscriptions.iter().any(|d| d.held)
            || self.model_exit_home.is_some()
            || self.turn_display.is_some()
            || self.relay_dir.is_some()
            || self.scratch.is_some()
            || self.turn_user.is_some()
    }

    fn finish(
        mut self,
        state: &Path,
        aid: &str,
    ) -> (Vec<crate::model_subscriptions::Delivered>, Vec<String>) {
        remove_files(&mut self.files);
        // The usage probe copies the sign-in while this turn still holds it.
        crate::agy_usage::after_turn(state, &self.subscriptions, aid);
        let refreshed = crate::model_subscriptions::finish(&mut self.subscriptions);
        (std::mem::take(&mut self.subscriptions), refreshed)
    }
}

impl Drop for Cleanup {
    fn drop(&mut self) {
        // Also covers a queued job dropped during runtime shutdown. An orderly finish
        // already took the subscriptions for masking and sending refreshed logins back.
        remove_files(&mut self.files);
        if self.subscriptions.iter().any(|d| d.held) {
            crate::model_subscriptions::finish(&mut self.subscriptions);
        }
        self.model_exit_home.take();
        self.turn_display.take();
        if let Some(dir) = self.relay_dir.take() {
            let _ = std::fs::remove_dir_all(dir);
        }
        self.scratch.take();
        self.turn_user.take();
    }
}

impl Drop for Vault {
    fn drop(&mut self) {
        let cleanup = self.take_cleanup(None);
        if !cleanup.has_work() {
            return;
        }
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            handle.spawn_blocking(move || drop(cleanup));
        } else {
            drop(cleanup);
        }
    }
}

pub struct EnvContext<'a> {
    pub url: &'a str,
    pub projects_dir: &'a Path,
    pub state_dir: &'a Path,
}

/// The task's one GitHub repository as the server names it (`github_repository`), checked as `owner/name`.
fn task_repository(attempt: &Value) -> Option<String> {
    attempt["github_repository"]
        .as_str()
        .and_then(crate::gitcred::repository_name)
}

/// `HUB_MCP=off` for a turn the server says lists no hub tools (the claim's `hub_mcp: false`: an agent Tico runs,
/// backend/mcp.py packs_for_caller), so no Tico MCP server starts for it (crate::hosts::hub_mcp_server); it works
/// through the `tico` command line. Without it (every other turn, or an older server) the server starts as before;
/// the computer's own environment never decides it.
fn hub_mcp_switch(attempt: &Value, env: &mut Env) {
    if attempt["hub_mcp"] == Value::Bool(false) {
        env.insert(crate::hosts::HUB_MCP.into(), "off".into());
    } else {
        env.remove(crate::hosts::HUB_MCP);
    }
}

/// Browsers a turn starts by itself, where Chrome's sandbox cannot start (crate::sandbox): Chromium by name reads
/// CHROMIUM_FLAGS, and Playwright's MCP server its own switch.
fn chrome_without_sandbox(env: &mut Env) {
    let flags = crate::sandbox::without_chrome_sandbox(
        env.get("CHROMIUM_FLAGS").map_or("", String::as_str),
    );
    env.insert("CHROMIUM_FLAGS".into(), flags);
    env.insert("PLAYWRIGHT_MCP_SANDBOX".into(), "false".into());
}

/// The turn's environment, and the vault values it carries. Its credentials are read over `hub`'s connections, with
/// the turn's own token, so a turn opens no new connection of its own to the hub; `hub`'s read timeout applies
/// (Runner::credentials keeps the 15 s a turn's own client had).
pub async fn turn_environment(
    ctx: &EnvContext<'_>,
    attempt: &Value,
    vault: &mut Vault,
    hub: &Client,
) -> Result<Env, String> {
    environment_from(ctx, attempt, vault, None, Some(hub)).await
}

/// `turn_environment` with the grants already read (a watcher's, from `runner-watcher-credentials`).
pub async fn environment_with(
    ctx: &EnvContext<'_>,
    attempt: &Value,
    vault: &mut Vault,
    granted: Option<Value>,
) -> Result<Env, String> {
    environment_from(ctx, attempt, vault, granted, None).await
}

pub const PAYER_UNAVAILABLE: &str = "The attempt’s provider credential is unavailable";

pub fn model_exit_entry(attempt: &Value) -> Option<&Value> {
    attempt["subscriptions"]
        .as_array()?
        .iter()
        .find(|entry| entry["delivery"] == "model_exit")
}

/// Claude Code's provider switches (2.1.331). A routed turn pins each off in its flag settings, which outrank a
/// repo's settings; keep this beside `competing_claude_env`, which strips the same prefix from the process env.
pub(crate) const CLAUDE_PROVIDER_SWITCHES: [&str; 7] = [
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_GATEWAY",
];

pub(crate) fn competing_claude_env(key: &str) -> bool {
    key.starts_with("ANTHROPIC_")
        || key.starts_with("CLAUDE_CODE_USE_")
        || matches!(
            key,
            "CLAUDE_CODE_OAUTH_TOKEN"
                | "CLAUDE_CODE_API_KEY_HELPER"
                | "CLAUDE_CODE_SKIP_BEDROCK_AUTH"
                | "CLAUDE_CODE_SKIP_VERTEX_AUTH"
                | "CLAUDE_CODE_SKIP_FOUNDRY_AUTH"
        )
}

fn bypass_loopback_proxy(env: &mut Env) {
    let inherited = env
        .get("NO_PROXY")
        .or_else(|| env.get("no_proxy"))
        .cloned()
        .unwrap_or_default();
    for key in ["NO_PROXY", "no_proxy"] {
        let bypass = env.entry(key.into()).or_insert_with(|| inherited.clone());
        if bypass.trim() == "*" {
            continue;
        }
        if !bypass.is_empty() {
            bypass.push(',');
        }
        bypass.push_str("127.0.0.1,localhost,::1");
    }
}

pub(crate) fn competing_codex_env(key: &str) -> bool {
    key.starts_with("OPENAI_") || key.starts_with("CODEX_") || key.starts_with("CHATGPT_")
}

fn matching_credential(
    credential: &Value,
    expected: &Value,
    runtime: &Value,
) -> Result<Value, String> {
    if !credential.is_object()
        || expected["source"] != "agent"
        || &credential["runtime"] != runtime
        || ["id", "runtime", "kind", "revision"]
            .iter()
            .any(|key| credential[*key] != expected[*key])
    {
        return Err(PAYER_UNAVAILABLE.into());
    }
    let mut entry = credential.clone();
    entry["source"] = Value::String("attempt".into());
    Ok(entry)
}

fn attempt_subscription(attempt: &Value) -> Result<Value, String> {
    let credential = &attempt["attempt_credential"];
    let expected = attempt["subscriptions"].get(0).unwrap_or(&Value::Null);
    let mut entry = matching_credential(credential, expected, &attempt["config"]["runtime"])?;
    if let Some(fields) = entry.as_object_mut() {
        fields.remove("shell");
    }
    Ok(serde_json::json!([entry]))
}

async fn environment_from(
    ctx: &EnvContext<'_>,
    attempt: &Value,
    vault: &mut Vault,
    granted: Option<Value>,
    hub: Option<&Client>,
) -> Result<Env, String> {
    let bot = attempt["bot"].as_str().unwrap_or_default();
    let token = attempt["token"].as_str().unwrap_or_default();
    let mut env = process_environment();
    let mut vault_keys = BTreeSet::new();
    let model_exit = model_exit_entry(attempt);
    let attempt_subscription = if attempt["attempt_credential_required"] == true {
        Some(attempt_subscription(attempt)?)
    } else {
        None
    };
    if crate::util::truthy(attempt.get("credential_vault")) || granted.is_some() {
        let granted = match granted {
            Some(g) => g,
            None => {
                let client = match hub {
                    Some(hub) => hub.with_token(token, 1),
                    None => Client::new(ctx.url, token, 15, 1)?,
                };
                client
                    .get("credential-runtime")
                    .await
                    .map_err(|e| format!("credential-runtime: {}", e.detail))?
            }
        };
        let items = granted["credentials"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|item| {
                let key = item["env"].as_str().unwrap_or_default();
                match model_exit.and_then(|entry| entry["runtime"].as_str()) {
                    Some("claude") => !competing_claude_env(key),
                    Some("codex") => !competing_codex_env(key),
                    _ => true,
                }
            })
            .cloned()
            .collect::<Vec<_>>();
        // A tool's setting (kind "setting": a host, a region, a project id) is not a secret: it is never masked in
        // what the turn shows. Every other item is.
        vault.values = items
            .iter()
            .filter(|i| !is_setting(i))
            .map(|i| text_of(&i["value"]))
            .collect();
        vault.granted = items
            .iter()
            .filter(|i| !is_setting(i) && !crate::tool_relay::attempt_token(&text_of(&i["value"])))
            .map(|i| text_of(&i["id"]))
            .collect();
        let usable: Vec<&Value> = items
            .iter()
            .filter(|i| !reserved_credential(i["env"].as_str().unwrap_or_default()))
            .collect();
        for item in &items {
            let key = item["env"].as_str().unwrap_or_default();
            if !key.is_empty() && reserved_credential(key) {
                // A credential under one of Tico's own names would replace what the turn runs on.
                let name = item["name"]
                    .as_str()
                    .filter(|n| !n.is_empty())
                    .unwrap_or(key);
                crate::util::diagnostic(&format!(
                    "Tico runner: {bot}: left the credential {name} out of this turn: {key} is a reserved variable name"
                ));
            }
        }
        vault.names = usable
            .iter()
            .filter_map(|i| i["env"].as_str())
            .filter(|k| !k.is_empty())
            .map(String::from)
            .collect();
        let relay = usable
            .iter()
            .any(|i| crate::tool_relay::attempt_token(&text_of(&i["value"])))
            .then(crate::tool_relay::shared)
            .flatten();
        let scope = format!("{bot}\n{}", crate::execute::session_key(attempt));
        let mut relayed_keys: BTreeSet<String> = BTreeSet::new();
        for item in &usable {
            let key = item["env"].as_str().unwrap_or_default();
            if key.is_empty() {
                continue;
            }
            if items
                .iter()
                .any(|o| o["env"].as_str() == Some(key) && o["id"] != item["id"])
            {
                return Err("Multiple granted credentials use the same environment name".into());
            }
            let mut value = text_of(&item["value"]);
            if let Some(tool) = proxied_tool(item, ctx.url) {
                // An attempt's token stays with the runner; the turn gets the conversation's stand-in and the relay's
                // address, the same on each of its attempts, so a kept harness can take the next one.
                let relayed = relay.as_ref().filter(|_| {
                    item["kind"].as_str() != Some("file")
                        && crate::tool_relay::attempt_token(&value)
                });
                match relayed.and_then(|r| proxied_tool(item, r.base()).map(|t| (r, t))) {
                    Some((relay, via)) if via.url.starts_with(relay.base()) => {
                        let lease = relay.lend(&scope, key, &value, ctx.url);
                        value = lease.stand_in().to_string();
                        vault.values.push(value.clone());
                        vault.tool_leases.push(lease);
                        vault.tools.push(via);
                        relayed_keys.insert(key.to_string());
                    }
                    _ => vault.tools.push(tool),
                }
            }
            if item["kind"].as_str() == Some("file") {
                // Under isolation the state directory is closed to the bot user: the file goes where its turn reads.
                let dir = if let Some(user) = &vault.turn_user {
                    user.dir.clone()
                } else if crate::isolation::enabled() {
                    crate::isolation::turn_dir()
                } else {
                    ctx.state_dir.to_path_buf()
                };
                // A leased user's own directory holds one turn's at a time: the same path every attempt, so a pi kept
                // on that user (hosts/pi.rs Pool) is started with the same environment.
                let name = if vault.turn_user.is_some() {
                    key.to_string()
                } else {
                    uuid::Uuid::new_v4().simple().to_string()
                };
                let path = dir.join(format!("{CREDENTIAL_FILE}{name}"));
                if vault.turn_user.is_some() {
                    let _ = std::fs::remove_file(&path);
                }
                let mut f = std::fs::OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(&path)
                    .map_err(|e| format!("cannot write a credential file: {e}"))?;
                vault.files.push(path.clone());
                vault
                    .file_vars
                    .insert(key.to_string(), vault.files.len() - 1);
                if let Some(user) = &vault.turn_user {
                    use std::os::fd::AsRawFd;
                    let (uid, gid) = user.identity();
                    if unsafe { libc::fchown(f.as_raw_fd(), uid, gid) } != 0 {
                        return Err(std::io::Error::last_os_error().to_string());
                    }
                } else {
                    crate::isolation::chown(&path);
                }
                f.write_all(value.as_bytes()).map_err(|e| e.to_string())?;
                env.insert(key.to_string(), path.display().to_string());
            } else {
                env.insert(key.to_string(), value);
                if is_setting(item) {
                    continue; // a plain value: no 1Password reference, never one of SECRET_KEYS
                }
            }
            vault_keys.insert(key.to_string());
        }
        // A granted MCP tool's server (backend/mcp_connect.py), passed when its variable reached the turn.
        // Through the relay when its key went there: the server's header carries the stand-in, which only the relay
        // takes; any other through the server's own address.
        let server_for = |env: &str| match &relay {
            Some(r) if relayed_keys.contains(env) => r.base().to_string(),
            _ => ctx.url.to_string(),
        };
        let (servers, problems) =
            crate::mcp::granted(&granted["mcp_servers"], server_for, &vault.names);
        vault.mcp = servers;
        for line in problems {
            crate::util::diagnostic(&format!("Tico runner: {bot}: {line}"));
        }
        if attempt_subscription.is_none() && model_exit.is_none() {
            vault.subscriptions = crate::model_subscriptions::apply(
                ctx.state_dir,
                &granted["subscriptions"],
                &mut env,
                &mut vault.values,
                &mut vault_keys,
            );
        }
    }
    if let Some(subscription) = attempt_subscription {
        vault.subscriptions = crate::model_subscriptions::apply(
            ctx.state_dir,
            &subscription,
            &mut env,
            &mut vault.values,
            &mut vault_keys,
        );
        if vault.subscriptions.len() != 1 {
            return Err(PAYER_UNAVAILABLE.into());
        }
    }
    if let Some(entry) = model_exit {
        let hub = hub.ok_or(PAYER_UNAVAILABLE)?;
        let id = attempt["id"].as_str().ok_or(PAYER_UNAVAILABLE)?;
        let generation = entry["exit_generation"]
            .as_u64()
            .filter(|g| *g > 0)
            .ok_or(PAYER_UNAVAILABLE)?;
        use crate::model_exit::Provider;
        let provider = match (entry["runtime"].as_str(), entry["kind"].as_str()) {
            (Some("claude"), Some("claude_token" | "claude_login")) => Provider::Claude,
            (Some("codex"), Some("codex_login")) => Provider::Codex,
            _ => return Err(PAYER_UNAVAILABLE.into()),
        };
        if attempt["config"]["runtime"] != entry["runtime"] || !vault.subscriptions.is_empty() {
            return Err(PAYER_UNAVAILABLE.into());
        }
        let uid = vault
            .turn_user
            .as_ref()
            .map(|user| user.identity())
            .or_else(crate::isolation::identity)
            .map(|(uid, _)| uid);
        let exit = crate::model_exit::start(hub.clone(), id.into(), generation, provider, uid)
            .await
            .map_err(|e| format!("Cannot start the plan exit listener: {e}"))?;
        let mut projected = entry.clone();
        if provider == Provider::Codex {
            projected["source"] = json!("attempt");
            projected["file"] = json!("auth.json");
            projected["value"] = json!(json!({
                "auth_mode": "chatgptAuthTokens",
                "tokens": {"access_token": exit.token, "account_id": "tico-exit"},
            })
            .to_string());
        } else {
            projected["value"] = json!(exit.token);
            projected["env"] = json!("CLAUDE_CODE_OAUTH_TOKEN");
        }
        vault.subscriptions = crate::model_subscriptions::apply(
            ctx.state_dir,
            &Value::Array(vec![projected]),
            &mut env,
            &mut vault.values,
            &mut vault_keys,
        );
        vault.model_exit = Some(exit);
    }
    if let Some(shell) = attempt["attempt_credential"].get("shell") {
        let expected = attempt["subscriptions"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|entry| entry["runtime"] == "codex")
            .unwrap_or(&Value::Null);
        let entry = matching_credential(shell, expected, &Value::String("codex".into()))?;
        let delivered = crate::model_subscriptions::apply(
            ctx.state_dir,
            &Value::Array(vec![entry]),
            &mut env,
            &mut vault.values,
            &mut vault_keys,
        );
        if delivered.len() != 1 {
            return Err(PAYER_UNAVAILABLE.into());
        }
        vault.subscriptions.extend(delivered);
    }
    // 1Password references among the grants are read now (crate::op), with the token from `_shared.env`.
    let mut refs: BTreeMap<String, String> = vault_keys
        .iter()
        .filter_map(|k| {
            env.get(k)
                .filter(|v| v.starts_with(crate::op::OP_REF))
                .map(|v| (k.clone(), v.clone()))
        })
        .collect();
    if !refs.is_empty() {
        let shared = crate::signin::read_env(&ctx.projects_dir.join("secrets").join("_shared.env"));
        let token = shared
            .get(crate::op::TOKEN_KEY)
            .filter(|t| !t.is_empty())
            .cloned()
            .or_else(|| std::env::var(crate::op::TOKEN_KEY).ok())
            .unwrap_or_default();
        refs.insert(crate::op::TOKEN_KEY.into(), token);
        crate::op::resolve_op_refs(&mut refs).await;
        for k in &vault_keys {
            if k != crate::op::TOKEN_KEY {
                if let Some(v) = refs.get(k) {
                    env.insert(k.clone(), v.clone());
                }
            }
        }
        vault.values.extend(
            vault_keys
                .iter()
                .filter_map(|k| env.get(k))
                .filter(|v| !v.is_empty())
                .cloned(),
        );
    }
    for key in SECRET_KEYS {
        if !vault_keys.contains(*key) {
            env.remove(*key);
        }
    }
    env.retain(|k, _| {
        !(k.starts_with("TICO_") && !vault.names.contains(k)
            || k == "HUB_DB"
            || k == "HUB_HUMAN_OVERRIDE")
    });
    // The proxy address is set only by a proxy grant.
    for tool in &vault.tools {
        env.insert(tool.url_env.clone(), tool.url.clone());
    }
    // The relay is on 127.0.0.1: a proxy the computer names is not asked to reach it.
    if !vault.tool_leases.is_empty() {
        bypass_loopback_proxy(&mut env);
    }
    let root = root();
    let task_id = attempt
        .get("task")
        .and_then(|t| t.get("id"))
        .map(text_of)
        .unwrap_or_default();
    let path = env
        .get("PATH")
        .cloned()
        .unwrap_or_else(|| "/usr/bin:/bin".into());
    let py_dir = python()
        .parent()
        .map(|p| p.display().to_string())
        .unwrap_or_default();
    let projects = ctx.projects_dir.display().to_string();
    for (k, v) in [
        ("HUB_API_URL", ctx.url.to_string()),
        ("HUB_TOKEN", token.to_string()),
        ("HUB_BOT", bot.to_string()),
        ("HUB_EMPLOYEE", bot.to_string()),
        ("HUB_TASK_ID", task_id),
        ("HUB_DIR", root.display().to_string()),
        ("HUB_WORKSPACE", projects.clone()),
        ("TICO_PROJECTS_DIR", projects),
        (
            "PATH",
            format!("{py_dir}:{}:{path}", root.join("scripts").display()),
        ),
    ] {
        env.insert(k.to_string(), v);
    }
    hub_mcp_switch(attempt, &mut env);
    // The one repository the task's work is in (backend/stage_inputs.py repository): a bare `gh pr checks 46` reads it
    // wherever the turn runs it, a copy with no git remote included, and the gh shim picks its token (crate::gitcred).
    if let Some(repo) = task_repository(attempt) {
        env.insert("GH_REPO".into(), repo);
    }
    // The bot's own checkout folder, as recorded (crate::sessions::named_folder): a bot made with a UUID id is not in
    // bot-<HUB_BOT>, and a rename keeps its folder, so the connectors that read its manifest find it by this.
    match crate::sessions::named_folder(&attempt["config"]) {
        Some(folder) => env.insert("HUB_BOT_FOLDER".into(), folder),
        None => env.remove("HUB_BOT_FOLDER"),
    };
    // A bot with a browser exit browses from that computer's internet: Chrome started by name goes through the proxy,
    // and nothing falls back to this computer's own address (crate::browser_exit). A proxy that can't start fails
    // the turn.
    if let Some(mut admission) = crate::browser_exit::turn_proxy(bot, attempt).await? {
        // Under isolation only this turn's own user may use the proxy: its leased user (Vault::for_model lets that in
        // once it is known), or the shared bot user a turn without a lease runs as.
        if let (Some((uid, _)), None) = (crate::isolation::identity(), &vault.turn_user) {
            admission.allow_always(uid);
        }
        let proxy = admission.url.clone();
        vault.browser_exit = Some(admission);
        let flags = format!(
            "--proxy-server={proxy} --force-webrtc-ip-handling-policy=disable_non_proxied_udp"
        );
        let chromium = match env.get("CHROMIUM_FLAGS").filter(|f| !f.is_empty()) {
            Some(f) => format!("{f} {flags}"),
            None => flags,
        };
        env.insert("CHROMIUM_FLAGS".into(), chromium);
        let path = env.get("PATH").cloned().unwrap_or_default();
        env.insert(
            "PATH".into(),
            format!(
                "{}:{path}",
                root.join("scripts").join("browser-exit").display()
            ),
        );
        env.insert("TICO_BROWSER_PROXY".into(), proxy);
    }
    // Give each Linux turn its own isolated virtual display (and private Chrome profile when no browser exit enforces
    // its own) so concurrent GUI/browser turns never collide; fall back to the shared computer display when unavailable.
    if let Some(turn_display) = crate::screen::acquire_turn_display(bot).await {
        env.insert("DISPLAY".into(), turn_display.display().into());
        if vault.browser_exit.is_none() {
            if let Some(profile) = turn_display.profile_dir() {
                let flag = format!("--user-data-dir={}", profile.display());
                let current = env.get("CHROMIUM_FLAGS").cloned().unwrap_or_default();
                if !current.contains("--user-data-dir") {
                    let chromium = if current.is_empty() {
                        flag
                    } else {
                        format!("{current} {flag}")
                    };
                    env.insert("CHROMIUM_FLAGS".into(), chromium);
                }
            }
        }
        vault.turn_display = Some(turn_display);
    } else if let Some(display) = crate::screen::display() {
        env.insert("DISPLAY".into(), display.into());
    }
    if crate::sandbox::gvisor() {
        chrome_without_sandbox(&mut env);
    }
    // A bot's commits carry the bot's name, never the person whose computer runs it.
    let name = attempt["config"]["display_name"]
        .as_str()
        .filter(|n| !n.is_empty())
        .unwrap_or(bot)
        .to_string();
    for role in ["AUTHOR", "COMMITTER"] {
        env.entry(format!("GIT_{role}_NAME"))
            .or_insert_with(|| name.clone());
        env.entry(format!("GIT_{role}_EMAIL"))
            .or_insert_with(|| format!("{bot}@bots.tico.invalid"));
    }
    Ok(env)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    #[tokio::test(flavor = "current_thread")]
    async fn vault_drop_revokes_tools_without_blocking_the_runtime_on_the_sweep() {
        let pool = crate::turn_users::TestPool::new();
        let (started, sweeping) = tokio::sync::oneshot::channel();
        let (release, wait) = std::sync::mpsc::channel();
        pool.before_clean(move || {
            started.send(std::thread::current().id()).unwrap();
            let _ = wait.recv_timeout(std::time::Duration::from_secs(5));
        });
        let relay = crate::tool_relay::shared().unwrap();
        let lend = || {
            relay.lend(
                "vault-drop",
                "ACME_KEY",
                "synthetic",
                "https://acme.example",
            )
        };
        let mut vault = Vault::default();
        vault.turn_user = Some(pool.lease());
        vault.tool_leases.push(lend());
        let stand_in = vault.tool_leases[0].stand_in().to_owned();

        drop(vault);
        // A second loan gets a different stand-in while the first one is still live.
        assert_eq!(lend().stand_in(), stand_in);
        assert_ne!(
            sweeping.await.unwrap(),
            std::thread::current().id(),
            "the sweep ran on the only Tokio worker"
        );
        tokio::spawn(async move { release.send(()).expect("the runtime was stalled") })
            .await
            .unwrap();
        pool.wait_for_cleanup().await;
        assert!(
            !pool.returned(),
            "an interrupted turn must quarantine its UID"
        );
    }

    #[cfg(target_os = "linux")]
    #[tokio::test(flavor = "current_thread")]
    async fn cancelling_during_the_sweep_quarantines_the_uid() {
        let pool = crate::turn_users::TestPool::new();
        let (started, sweeping) = tokio::sync::oneshot::channel();
        let (release, wait) = std::sync::mpsc::channel();
        pool.before_clean(move || {
            started.send(()).unwrap();
            let _ = wait.recv_timeout(std::time::Duration::from_secs(5));
        });
        let mut vault = Vault::default();
        vault.turn_user = Some(pool.lease());
        let turn = tokio::spawn(async move {
            vault.finish_turn(std::env::temp_dir(), "att", None).await;
        });
        sweeping.await.unwrap();
        assert!(!pool.returned());
        turn.abort();
        assert!(turn.await.unwrap_err().is_cancelled());
        release.send(()).unwrap();
        pool.wait_for_cleanup().await;
        assert!(!pool.returned());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn vault_drop_without_a_runtime_finishes_cleanup_inline() {
        let pool = crate::turn_users::TestPool::new();
        let mut vault = Vault::default();
        let mut user = pool.lease();
        user.permit_reuse();
        vault.turn_user = Some(user);
        let path = std::env::temp_dir().join(format!("tico-vault-{}", uuid::Uuid::new_v4()));
        std::fs::write(&path, "synthetic").unwrap();
        vault.files.push(path.clone());
        drop(vault);
        assert!(!path.exists());
        assert!(pool.returned());
    }

    #[tokio::test]
    async fn a_relayed_mcp_tool_goes_through_the_relay_beside_a_proxied_file_key_that_does_not() {
        use crate::tool_relay::tests::attempt_token_for;
        let dir = std::env::temp_dir().join(format!(
            "tico-env-mcp-relay-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let server = "http://server.acme.example:8080";
        let ctx = EnvContext {
            url: server,
            projects_dir: &dir,
            state_dir: &dir,
        };
        let attempt = json!({"id": "att-1", "bot": "ops", "token": "hub", "task": {"id": "t1"}, "config": {},
                             "conversation": {"id": "c1"}});
        let token = attempt_token_for("att-1");
        let granted = json!({
            "credentials": [
                {"id": "c1", "name": "Errors", "env": "ACME_ERRORS_MCP_TOKEN", "kind": "env", "value": token,
                 "tool": "Acme Errors", "proxy_url": "https://tico.acme.example/api/v2/tool-proxy/acme-errors",
                 "url_env": "TICO_TOOL_ACME_ERRORS_URL"},
                {"id": "c2", "name": "Sheet", "env": "ACME_SHEET_KEY_FILE", "kind": "file", "value": token,
                 "tool": "Acme Sheet", "proxy_url": "https://tico.acme.example/api/v2/tool-proxy/acme-sheet",
                 "url_env": "TICO_TOOL_ACME_SHEET_URL"}],
            "mcp_servers": [
                {"name": "acme-errors", "tool": "Acme Errors", "transport": "http", "env": "ACME_ERRORS_MCP_TOKEN",
                 "url": "https://tico.acme.example/api/v2/tool-proxy/acme-errors/mcp", "proxied": true,
                 "headers": {"Authorization": "Bearer ${ACME_ERRORS_MCP_TOKEN}"}}]});
        let relay = crate::tool_relay::shared().unwrap();
        let mut vault = Vault::default();
        let env = environment_with(&ctx, &attempt, &mut vault, Some(granted))
            .await
            .unwrap();
        assert_ne!(
            env["ACME_ERRORS_MCP_TOKEN"], token,
            "the MCP tool's key is a stand-in"
        );
        assert!(
            env["TICO_TOOL_ACME_SHEET_URL"].starts_with(server),
            "the file key is not relayed"
        );
        // The MCP server's header carries the stand-in, so it is reached through the relay, which takes it.
        assert_eq!(vault.mcp.len(), 1);
        assert_eq!(
            text_of(&vault.mcp[0]["url"]),
            format!(
                "{}/api/v2/tool-proxy/acme-errors/mcp",
                relay.base().trim_end_matches('/')
            )
        );
        drop(vault);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn hub_mcp_is_off_only_when_the_claim_says_so() {
        let turn = Env::from([
            ("HUB_API_URL".into(), "https://hub.example".into()),
            ("HUB_TOKEN".into(), "synthetic".into()),
        ]);
        // An agent Tico runs: the claim says `hub_mcp: false`, and no Tico MCP server is configured.
        let mut env = turn.clone();
        hub_mcp_switch(&serde_json::json!({"hub_mcp": false}), &mut env);
        assert_eq!(env[crate::hosts::HUB_MCP], "off");
        assert!(crate::hosts::hub_mcp_server(&env).is_none());
        assert!(crate::hosts::hub_mcp_server_by_name(&env).is_none());
        // Every other turn, and an older server, omit it: the server starts as before, whatever the computer's own
        // environment says.
        for attempt in [
            serde_json::json!({}),
            serde_json::json!({"hub_mcp": true}),
            serde_json::json!({"hub_mcp": null}),
        ] {
            let mut env = turn.clone();
            env.insert(crate::hosts::HUB_MCP.into(), "off".into());
            hub_mcp_switch(&attempt, &mut env);
            assert!(!env.contains_key(crate::hosts::HUB_MCP), "{attempt}");
            assert!(crate::hosts::hub_mcp_server(&env).is_some(), "{attempt}");
            assert!(
                crate::hosts::hub_mcp_server_by_name(&env).is_some(),
                "{attempt}"
            );
        }
    }

    #[test]
    fn attempt_credential_requires_the_claims_payer() {
        let mut attempt = serde_json::json!({
            "config": {"runtime": "claude"},
            "subscriptions": [{"source": "agent", "id": "one", "kind": "claude_token", "runtime": "claude"}],
        });
        assert!(attempt_subscription(&attempt).is_err());
        attempt["attempt_credential"] = serde_json::json!({
            "id": "other", "kind": "claude_token", "runtime": "claude", "value": "synthetic",
        });
        assert!(attempt_subscription(&attempt).is_err());
        attempt["attempt_credential"]["id"] = serde_json::json!("one");
        assert_eq!(
            attempt_subscription(&attempt).unwrap()[0]["source"],
            "attempt"
        );
    }

    #[tokio::test]
    async fn claude_receives_only_the_placeholder_and_its_previous_transcripts() {
        let root = std::env::temp_dir().join(format!("tico-claude-exit-{}", uuid::Uuid::new_v4()));
        let projects = root.join(".claude/projects");
        std::fs::create_dir_all(&projects).unwrap();
        std::fs::write(projects.join("session.jsonl"), "previous turn").unwrap();
        std::fs::write(root.join(".claude/.credentials.json"), "synthetic-login").unwrap();
        let exit = crate::model_exit::Local::test_handle();
        let (url, token) = (exit.url.clone(), exit.token.clone());
        let mut vault = Vault::default();
        vault.model_exit = Some(exit);
        let mut env = Env::from([
            ("HOME".into(), root.display().to_string()),
            ("ANTHROPIC_API_KEY".into(), "synthetic-key".into()),
            (
                "CLAUDE_CODE_OAUTH_TOKEN".into(),
                "synthetic-direct-token".into(),
            ),
            ("CLAUDE_CODE_USE_FOUNDRY".into(), "1".into()),
            ("no_proxy".into(), "acme.example".into()),
        ]);
        vault.model_exit_environment(&root, &mut env).unwrap();
        assert_eq!(env["ANTHROPIC_BASE_URL"], url);
        assert_eq!(env["CLAUDE_CODE_OAUTH_TOKEN"], token);
        assert_eq!(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1");
        assert!(env["no_proxy"].starts_with("acme.example,127.0.0.1"));
        assert_eq!(env["NO_PROXY"], env["no_proxy"]);
        assert!(!env.contains_key("ANTHROPIC_API_KEY"));
        assert!(!env.contains_key("CLAUDE_CODE_USE_FOUNDRY"));
        let config = PathBuf::from(&env["CLAUDE_CONFIG_DIR"]);
        assert!(!config.join(".credentials.json").exists());
        assert!(config.join("projects/session.jsonl").is_file());
        vault.finish_turn(root.clone(), "att-1", None).await;
        assert!(!config.exists());
        assert!(projects.join("session.jsonl").is_file());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn routed_claude_uses_only_the_loopback_and_closes_it_after_the_turn() {
        let root = std::env::temp_dir().join(format!("tico-model-exit-{}", uuid::Uuid::new_v4()));
        let own = root.join(".claude");
        std::fs::create_dir_all(own.join("projects")).unwrap();
        std::fs::write(own.join("projects/transcript.jsonl"), "previous turn").unwrap();
        let sentinel = "sk-ant-synthetic-direct-credential";
        std::fs::write(own.join(".credentials.json"), sentinel).unwrap();
        let ctx = EnvContext {
            url: "http://127.0.0.1:1",
            projects_dir: &root,
            state_dir: &root,
        };
        let runner = Client::new(ctx.url, "synthetic-runner-token", 1, 0).unwrap();
        let attempt = serde_json::json!({
            "id": "routed-attempt", "config": {"runtime": "claude"},
            "subscriptions": [{
                "id": "plan", "kind": "claude_login", "runtime": "claude", "billing": "subscription",
                "source": "agent", "revision": 1, "delivery": "model_exit", "exit_generation": 3,
            }]
        });
        let granted = serde_json::json!({"credentials": [
            {"id": "one", "env": "ANTHROPIC_API_KEY", "value": sentinel},
            {"id": "two", "env": "ANTHROPIC_AUTH_TOKEN", "value": sentinel},
            {"id": "three", "env": "CLAUDE_CODE_USE_BEDROCK", "value": "1"},
        ]});
        let mut vault = Vault::default();
        let mut env = environment_from(&ctx, &attempt, &mut vault, Some(granted), Some(&runner))
            .await
            .unwrap();
        env.insert("HOME".into(), root.display().to_string());
        vault.model_exit_environment(&root, &mut env).unwrap();
        assert_eq!(vault.subscriptions[0].id, "plan");
        assert_eq!(vault.subscriptions[0].billing, "subscription");
        let address = env["ANTHROPIC_BASE_URL"].strip_prefix("http://").unwrap();
        assert!(address.starts_with("127.0.0.1:"));
        assert!(env["CLAUDE_CODE_OAUTH_TOKEN"].starts_with("tico-relay-"));
        assert_eq!(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1");
        assert!(env["NO_PROXY"].split(',').any(|host| host == "127.0.0.1"));
        assert!(!env.values().any(|value| value.contains(sentinel)));
        assert!(!vault.values.iter().any(|value| value.contains(sentinel)));
        assert!(!env.contains_key("CLAUDE_CODE_USE_BEDROCK"));
        let config = PathBuf::from(&env["CLAUDE_CONFIG_DIR"]);
        assert!(!config.join(".credentials.json").exists());
        assert_eq!(
            std::fs::read_to_string(config.join("projects/transcript.jsonl")).unwrap(),
            "previous turn"
        );

        assert!(tokio::net::TcpStream::connect(address).await.is_ok());
        // stop() awaits the task that owns the listener. A connect afterwards can't prove it closed: a parallel
        // test may already have bound the freed port.
        vault
            .finish_turn(root.clone(), "routed-attempt", None)
            .await;
        assert!(!config.exists());
        assert!(own.join("projects/transcript.jsonl").is_file());
        std::fs::remove_dir_all(root).unwrap();
    }

    thread_local! {
        /// This thread's stand-in for the operator's HOME (`operator_home`, and the HOME a turn inherits), so a test
        /// never reads the developer's own login or config. Tokio tests run their turn on this one thread.
        pub(crate) static OPERATOR_HOME: std::cell::RefCell<Option<PathBuf>> = const { std::cell::RefCell::new(None) };
    }

    #[test]
    fn only_a_gateway_hop_can_receive_the_relay_and_it_needs_a_lease() {
        let mut vault = Vault::default();
        let mut env: Env = [
            (
                crate::gateway_relay::KEY_ENV.into(),
                "synthetic-pass".into(),
            ),
            (
                crate::gateway_relay::URL_ENV.into(),
                "http://127.0.0.1:9/gateway".into(),
            ),
            (
                crate::gateway_relay::DIR_ENV.into(),
                "/synthetic/private".into(),
            ),
        ]
        .into();
        assert!(vault
            .for_model(&mut env.clone(), Some("tico-medium-1.0"), true)
            .is_err());
        assert_eq!(
            vault.for_model(&mut env, Some("opus-5-5"), true).unwrap(),
            None
        );
        for key in [
            crate::gateway_relay::KEY_ENV,
            crate::gateway_relay::URL_ENV,
            crate::gateway_relay::DIR_ENV,
        ] {
            assert!(!env.contains_key(key));
        }
    }

    #[test]
    fn reserved_names_are_the_python_list() {
        for k in [
            "HOME",
            "PATH",
            "HUB_TOKEN",
            "TICO_RUNNER_X",
            "TICO_TOOL_X",
            "TICO_TURN_X",
            "TICO_CREDENTIAL_X",
            "TICO_ROOT",
            "TICO_HUB_X",
            "TICO_GITHUB_TOKENS",
            "TICO_BROWSER_PROXY",
            "TICO_CONFIG",
            "TICO_CRED_SOCKET",
            "TICO_PROFILE",
            "TICO_PROJECTS_DIR",
            "TICO_TOKEN",
            "DYLD_X",
            "LD_PRELOAD",
            "lower",
            "1ABC",
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
        ] {
            assert!(reserved_credential(k), "{k}");
        }
        for k in [
            "GOOGLE_SA_KEY",
            "OPENROUTER_API_KEY",
            "TICO_API_KEY",
            "_X",
            "",
        ] {
            assert!(!reserved_credential(k), "{k}");
        }
    }

    #[tokio::test]
    async fn grants_using_internal_names_never_reach_the_turn() {
        let dir = std::env::temp_dir().join(format!(
            "tico-env-reserved-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let ctx = EnvContext {
            url: "http://hub.invalid",
            projects_dir: &dir,
            state_dir: &dir,
        };
        let granted = serde_json::json!({"credentials": [
            {"id": "c1", "name": "Elsewhere", "env": "CLAUDE_CONFIG_DIR", "kind": "env", "value": "/elsewhere/.claude"},
            {"id": "c2", "name": "Acme", "env": "TICO_API_KEY", "kind": "env", "value": "acme-synthetic"},
            {"id": "c3", "name": "Profile", "env": "TICO_PROFILE", "kind": "env", "value": "elsewhere"},
            {"id": "c4", "name": "Socket", "env": "TICO_CRED_SOCKET", "kind": "env", "value": "/elsewhere/socket"},
        ]});
        let mut vault = Vault::default();
        let env = environment_with(
            &ctx,
            &serde_json::json!({"bot": "ops", "token": "t"}),
            &mut vault,
            Some(granted),
        )
        .await
        .unwrap();
        for name in ["CLAUDE_CONFIG_DIR", "TICO_PROFILE", "TICO_CRED_SOCKET"] {
            assert!(!env.contains_key(name), "{name}");
            assert!(!vault.names.contains(name), "{name}");
        }
        assert_eq!(env["TICO_API_KEY"], "acme-synthetic");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[tokio::test]
    async fn a_tools_setting_reaches_the_turn_as_is_and_is_never_masked() {
        let dir = std::env::temp_dir().join(format!(
            "tico-env-setting-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let ctx = EnvContext {
            url: "http://hub.invalid",
            projects_dir: &dir,
            state_dir: &dir,
        };
        let granted = serde_json::json!({"credentials": [
            {"id": "c1", "name": "Acme", "env": "ACME_API_KEY", "kind": "api_key", "value": "acme-synthetic-key"},
            {"id": "setting:s1", "name": "ACME_HOST", "env": "ACME_HOST", "kind": "setting",
             "value": "eu.acme.example", "tool": "Acme"},
        ]});
        let mut vault = Vault::default();
        let env = environment_with(
            &ctx,
            &serde_json::json!({"bot": "ops", "token": "t"}),
            &mut vault,
            Some(granted),
        )
        .await
        .unwrap();
        assert_eq!(env["ACME_HOST"], "eu.acme.example");
        assert_eq!(env["ACME_API_KEY"], "acme-synthetic-key");
        assert_eq!(vault.values, ["acme-synthetic-key"]);
        assert!(vault.names.contains("ACME_HOST"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[tokio::test]
    async fn a_task_in_one_repository_names_it_to_gh_wherever_the_turn_runs_it() {
        let dir = std::env::temp_dir().join(format!(
            "tico-env-gh-repo-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let ctx = EnvContext {
            url: "http://hub.invalid",
            projects_dir: &dir,
            state_dir: &dir,
        };
        let turn = |attempt: Value| {
            let ctx = &ctx;
            async move {
                environment_with(ctx, &attempt, &mut Vault::default(), None)
                    .await
                    .unwrap()
            }
        };
        let env =
            turn(serde_json::json!({"bot": "po", "token": "t", "github_repository": "Acme/web"}))
                .await;
        assert_eq!(env["GH_REPO"], "Acme/web");
        // A bare `gh pr checks 46` in a copy with no remote reads that repository, and the shim picks its token.
        let argv: Vec<String> = ["pr", "checks", "46"].map(String::from).into();
        assert_eq!(
            crate::gitcred::gh_repository(&argv, env.get("GH_REPO").map(String::as_str)).as_deref(),
            Some("Acme/web")
        );
        // Anything that is not owner/name is never set.
        let env = turn(
            serde_json::json!({"bot": "po", "token": "t", "github_repository": "web; rm -rf /"}),
        )
        .await;
        assert_ne!(
            env.get("GH_REPO").map(String::as_str),
            Some("web; rm -rf /")
        );
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[tokio::test]
    async fn a_proxied_tool_gets_its_token_and_the_proxy_address_on_this_runners_server() {
        let dir =
            std::env::temp_dir().join(format!("tico-env-proxy-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let ctx = EnvContext {
            url: "http://tico.internal:8765",
            projects_dir: &dir,
            state_dir: &dir,
        };
        let granted = serde_json::json!({"credentials": [
            {"id": "c1", "name": "Close key", "env": "CLOSE_API_KEY", "kind": "env", "value": "tpx1.synthetic.token",
             "tool": "Close CRM", "proxy_url": "https://tico.acme.example/api/v2/tool-proxy/close-crm",
             "url_env": "TICO_TOOL_CLOSE_CRM_URL"},
            {"id": "c2", "name": "Bad", "env": "BAD_KEY", "kind": "env", "value": "tpx1.other.token",
             "proxy_url": "https://tico.acme.example/api/v2/tool-proxy/bad", "url_env": "PATH"},
            {"id": "c3", "name": "Old", "env": "OLD_KEY", "kind": "env", "value": "old-synthetic"},
        ]});
        let mut vault = Vault::default();
        let env = environment_with(
            &ctx,
            &serde_json::json!({"bot": "ops", "token": "t"}),
            &mut vault,
            Some(granted),
        )
        .await
        .unwrap();
        assert_eq!(env["CLOSE_API_KEY"], "tpx1.synthetic.token");
        assert_eq!(
            env["TICO_TOOL_CLOSE_CRM_URL"],
            "http://tico.internal:8765/api/v2/tool-proxy/close-crm"
        );
        // A name outside TICO_TOOL_*_URL is never set from a grant; an older server's grant is just its value.
        assert_ne!(
            env.get("PATH").map(String::as_str),
            Some("https://tico.acme.example/api/v2/tool-proxy/bad")
        );
        assert_eq!(env["OLD_KEY"], "old-synthetic");
        assert_eq!(
            vault
                .tools
                .iter()
                .map(|t| t.name.as_str())
                .collect::<Vec<_>>(),
            ["Close CRM"]
        );
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
