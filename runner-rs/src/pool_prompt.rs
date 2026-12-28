//! Stateless one-shot prompts run on an authorized computer through the official Claude Code CLI, Codex `app-server`,
//! or Antigravity `agy acp` using a person's personal subscription pool.
//!
//! When the server's first `runner-claude-logins` poll answer includes `"pool_prompts": true` (or legacy
//! `"inbox_rewrites": true`), this runner spawns at most one background worker (never blocking the relay loop and
//! skipped while stopping) that drains serial jobs (`runner-pool-prompts/claim` -> `runner-pool-prompts/complete`,
//! falling back to `runner-inbox-rewrites/{claim,complete}` on older hubs) until the queue is empty, an error occurs,
//! the runner is stopping, `DRAIN_BUDGET` elapses between claims, or `MAX_JOBS` is reached. A wake arriving while the
//! worker is busy queues one fresh serial drain without concurrency. Each job runs in a fresh ephemeral home, config
//! directory, and empty working directory with strictly its delivered personal subscription (`claude_token`,
//! `claude_login`, `codex_login` external ChatGPT tokens, or `antigravity_login`) bound and cleaned up through
//! `model_subscriptions`, with no ambient credentials, no API fallback, no MCP servers, no hooks, no session
//! persistence, `source` delivered over stdin/stdio JSON-RPC only, and fail-closed refusal of tool/permission agency.
//!
//! Never logs tokens, prompts, source content, account details, or CLI output.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::sync::watch;

use crate::env::Env;
use crate::hosts::antigravity::acp_wire as acp;
use crate::hosts::antigravity::acp_wire::Message;
use crate::model_subscriptions::Delivered;
use crate::runner::Runner;

const MAX_JOBS: usize = 24;
const DRAIN_BUDGET: Duration = Duration::from_secs(80);
const EXEC_TIMEOUT: Duration = Duration::from_secs(25);
const MAX_RESULT_BYTES: usize = 4096;
const MAX_STDOUT_BYTES: usize = 256 * 1024;
const MAX_SYSTEM_BYTES: usize = 64 * 1024;
const MAX_SOURCE_BYTES: usize = 256 * 1024;
const MAX_LINE_BYTES: usize = 256 * 1024;
const MAX_PROTOCOL_BYTES: usize = 2 * 1024 * 1024;
const MAX_PROTOCOL_MESSAGES: usize = 4096;
const MAX_SKIPPED_LINES: usize = 100;
const CLEAN_EXIT_WAIT: Duration = Duration::from_millis(150);
const REWRITE_EFFORT: &str = "low";
/// Claude rewrite models that support `--effort low` on every Claude Code version able to run them
/// (hosts/claude.rs MODELS: Haiku 5.5 needs 2.1.293+, Sonnet 5.6 needs 2.1.354+; `--effort` arrived in 2.1.38).
const CLAUDE_LOW_EFFORT_MODELS: &[&str] = &["claude-sonnet-5-6", "claude-haiku-5-5"];
const AGY_AUTH_LINK: &str = "Open the following link to authenticate the ACP server: ";

/// Process environment keys safe to pass into an isolated rewrite invocation (plus `LC_*`).
const SAFE_ENV_KEYS: &[&str] = &[
    "PATH",
    "SHELL",
    "USER",
    "LOGNAME",
    "LANG",
    "TZ",
    "TERM",
    "COLORTERM",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "https_proxy",
    "http_proxy",
    "no_proxy",
];

/// Ambient credential and routing variables that must never reach any rewrite child process.
const FORBIDDEN_ENV_KEYS: &[&str] = &[
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "AGY_ADC_AUTH",
    "HUB_TOKEN",
    "HUB_API_URL",
];

#[derive(Default)]
struct WorkerState {
    running: bool,
    pending_wake: Option<Arc<Runner>>,
}

struct RunningGuard {
    state: Arc<Mutex<WorkerState>>,
    busy_tx: watch::Sender<bool>,
    events: Arc<crate::events::Events>,
    armed: bool,
}

impl RunningGuard {
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for RunningGuard {
    fn drop(&mut self) {
        if self.armed {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            st.running = false;
            st.pending_wake = None;
            self.busy_tx.send_replace(false);
            drop(st);
            self.events.wake.notify_one();
        }
    }
}

struct Worker {
    state: Arc<Mutex<WorkerState>>,
    busy_tx: watch::Sender<bool>,
}

impl Default for Worker {
    fn default() -> Self {
        let (busy_tx, _rx) = watch::channel(false);
        Self {
            state: Arc::new(Mutex::new(WorkerState::default())),
            busy_tx,
        }
    }
}

impl Worker {
    fn busy(&self) -> bool {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).running
    }

    fn trigger(&self, runner: &Arc<Runner>) -> bool {
        if runner.closing_work() {
            return false;
        }
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if st.running {
            st.pending_wake = Some(runner.clone());
            return false;
        }
        st.running = true;
        st.pending_wake = None;
        self.busy_tx.send_replace(true);
        let mut guard = RunningGuard {
            state: self.state.clone(),
            busy_tx: self.busy_tx.clone(),
            events: runner.events.clone(),
            armed: true,
        };
        drop(st);

        let state = self.state.clone();
        let busy_tx = self.busy_tx.clone();
        let mut me = runner.clone();
        tokio::spawn(async move {
            loop {
                drain(&me).await;
                let mut st = state.lock().unwrap_or_else(|e| e.into_inner());
                if let Some(next) = st.pending_wake.take().filter(|r| !r.closing_work()) {
                    me = next;
                    guard.events = me.events.clone();
                    continue;
                }
                st.running = false;
                busy_tx.send_replace(false);
                guard.disarm();
                drop(st);
                me.events.wake.notify_one();
                break;
            }
        });
        true
    }

    #[cfg(test)]
    async fn wait_idle(&self) {
        let mut rx = self.busy_tx.subscribe();
        let _ = rx.wait_for(|busy| !*busy).await;
    }
}

fn worker() -> &'static Worker {
    static WORKER: OnceLock<Worker> = OnceLock::new();
    WORKER.get_or_init(Worker::default)
}

/// Whether a pool prompt drain is running on this computer.
pub fn busy() -> bool {
    worker().busy()
}

#[cfg(test)]
pub(crate) static TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

#[cfg(test)]
pub(crate) async fn wait_idle() {
    worker().wait_idle().await;
}

/// Start a bounded single-concurrent drain if idle and not stopping, or queue one fresh pass if busy; returns whether a new worker started.
pub fn trigger(runner: &Arc<Runner>) -> bool {
    worker().trigger(runner)
}

async fn drain(runner: &Runner) {
    let base_env = crate::env::process_environment();
    drain_with(runner, &base_env, EXEC_TIMEOUT, DRAIN_BUDGET, MAX_JOBS).await;
}

async fn drain_with(
    runner: &Runner,
    base_env: &Env,
    timeout: Duration,
    budget: Duration,
    max_jobs: usize,
) {
    let state_dir = runner.config.state_dir();
    let started = Instant::now();
    let mut legacy = false;
    for claimed in 0..max_jobs {
        if runner.closing_work() {
            break;
        }
        if claimed > 0 && started.elapsed() >= budget {
            break;
        }
        let claim_path = if legacy {
            "runner-inbox-rewrites/claim"
        } else {
            "runner-pool-prompts/claim"
        };
        let answer = match runner.client.post(claim_path, &json!({}), None).await {
            Ok(a) => {
                runner.events.note_hub_up();
                a
            }
            Err(e) if !legacy && matches!(e.status, 404 | 405) => {
                legacy = true;
                match runner
                    .client
                    .post("runner-inbox-rewrites/claim", &json!({}), None)
                    .await
                {
                    Ok(a) => {
                        runner.events.note_hub_up();
                        a
                    }
                    Err(e2) => {
                        if crate::events::is_hub_down(&e2) {
                            runner.events.note_hub_down();
                        }
                        break;
                    }
                }
            }
            Err(e) => {
                if crate::events::is_hub_down(&e) {
                    runner.events.note_hub_down();
                }
                break;
            }
        };
        let Some(job) = answer.get("job").filter(|j| j.is_object()) else {
            break;
        };
        let Some(id) = job
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty() && s.len() <= 256)
        else {
            break;
        };
        let result = if runner.stopping() {
            None
        } else {
            execute_job(&state_dir, job, base_env, timeout).await
        };
        let body = json!({"id": id, "result": result});
        let complete_path = if legacy {
            "runner-inbox-rewrites/complete"
        } else {
            "runner-pool-prompts/complete"
        };
        match runner.client.post(complete_path, &body, None).await {
            Ok(_) => runner.events.note_hub_up(),
            Err(e) => {
                if crate::events::is_hub_down(&e) {
                    runner.events.note_hub_down();
                }
                break;
            }
        }
        if runner.closing_work() {
            break;
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RuntimeKind {
    ClaudeToken,
    ClaudeLogin,
    CodexLogin,
    AntigravityLogin,
}

impl RuntimeKind {
    fn runtime(self) -> &'static str {
        match self {
            Self::ClaudeToken | Self::ClaudeLogin => "claude",
            Self::CodexLogin => "codex",
            Self::AntigravityLogin => "antigravity",
        }
    }

    fn kind(self) -> &'static str {
        match self {
            Self::ClaudeToken => "claude_token",
            Self::ClaudeLogin => "claude_login",
            Self::CodexLogin => "codex_login",
            Self::AntigravityLogin => "antigravity_login",
        }
    }
}

struct Job {
    model: String,
    system: String,
    source: String,
    kind: RuntimeKind,
    subscription: Value,
}

fn valid_model(runtime: &str, model: &str) -> bool {
    let syntax = !model.is_empty()
        && model.len() <= 128
        && model
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'));
    if !syntax {
        return false;
    }
    match runtime {
        "claude" => model.starts_with("claude-"),
        "codex" => {
            model.starts_with("gpt-")
                || model.starts_with("codex-")
                || model.starts_with("o1-")
                || model.starts_with("o3-")
                || model.starts_with("o4-")
        }
        "antigravity" => model.starts_with("gemini-") && !model.contains("orchestrator"),
        _ => false,
    }
}

fn empty_or_absent(v: Option<&Value>) -> bool {
    v.is_none_or(|v| v.is_null() || v.as_str() == Some(""))
}

fn no_control(value: &str) -> bool {
    !value.is_empty() && !value.contains('\0') && !value.contains('\n') && !value.contains('\r')
}

fn validated_subscription(sub: &Value) -> Option<(RuntimeKind, Value)> {
    if !sub.is_object() {
        return None;
    }
    if !matches!(
        sub.get("billing"),
        None | Some(Value::Null) | Some(Value::String(_))
    ) || sub
        .get("billing")
        .and_then(Value::as_str)
        .is_some_and(|b| b != "subscription")
    {
        return None;
    }
    let runtime = sub.get("runtime").and_then(Value::as_str)?;
    let kind = sub.get("kind").and_then(Value::as_str)?;
    match (runtime, kind) {
        ("claude", "claude_token") => {
            if sub.get("env").and_then(Value::as_str) != Some("CLAUDE_CODE_OAUTH_TOKEN")
                || !empty_or_absent(sub.get("file"))
                || !empty_or_absent(sub.get("home_env"))
            {
                return None;
            }
            let value = sub.get("value").and_then(Value::as_str)?;
            if !no_control(value) {
                return None;
            }
            Some((RuntimeKind::ClaudeToken, sub.clone()))
        }
        ("claude", "claude_login") => {
            if sub.get("file").and_then(Value::as_str)
                != Some(crate::model_subscriptions::CREDENTIALS)
                || sub.get("home_env").and_then(Value::as_str) != Some("CLAUDE_CONFIG_DIR")
                || !empty_or_absent(sub.get("env"))
            {
                return None;
            }
            let value = sub.get("value").and_then(Value::as_str)?;
            let parsed: Value = serde_json::from_str(value).ok()?;
            let oauth = parsed.get("claudeAiOauth")?.as_object()?;
            let access = oauth.get("accessToken").and_then(Value::as_str)?;
            if !no_control(access) || !oauth.get("refreshToken").is_none_or(Value::is_null) {
                return None;
            }
            Some((RuntimeKind::ClaudeLogin, sub.clone()))
        }
        ("codex", "codex_login") => {
            if sub.get("file").and_then(Value::as_str) != Some("auth.json")
                || !empty_or_absent(sub.get("env"))
                || !empty_or_absent(sub.get("home_env"))
            {
                return None;
            }
            let value = sub.get("value").and_then(Value::as_str)?;
            let parsed: Value = serde_json::from_str(value).ok()?;
            if parsed.get("auth_mode").and_then(Value::as_str) != Some("chatgptAuthTokens")
                || !parsed.get("OPENAI_API_KEY").is_none_or(Value::is_null)
            {
                return None;
            }
            let tokens = parsed.get("tokens")?.as_object()?;
            let access = tokens.get("access_token").and_then(Value::as_str)?;
            let account = tokens.get("account_id").and_then(Value::as_str)?;
            if !no_control(access)
                || !no_control(account)
                || !tokens.get("refresh_token").is_none_or(Value::is_null)
            {
                return None;
            }
            Some((RuntimeKind::CodexLogin, sub.clone()))
        }
        ("antigravity", "antigravity_login") => {
            if sub.get("file").and_then(Value::as_str)
                != Some(crate::model_subscriptions::AGY_TOKEN)
                || !empty_or_absent(sub.get("env"))
                || !empty_or_absent(sub.get("home_env"))
            {
                return None;
            }
            let value = sub.get("value").and_then(Value::as_str)?;
            let parsed: Value = serde_json::from_str(value).ok()?;
            let token = parsed.get("token")?.as_object()?;
            let access = token.get("access_token").and_then(Value::as_str)?;
            if !no_control(access) {
                return None;
            }
            Some((RuntimeKind::AntigravityLogin, sub.clone()))
        }
        _ => None,
    }
}

fn parse_job(job: &Value) -> Option<Job> {
    let (kind, subscription) = validated_subscription(job.get("subscription")?)?;
    let model = job.get("model").and_then(Value::as_str)?;
    if !valid_model(kind.runtime(), model) {
        return None;
    }
    let system = job.get("system").and_then(Value::as_str)?;
    if system.trim().is_empty() || system.len() > MAX_SYSTEM_BYTES || system.contains('\0') {
        return None;
    }
    let source = job.get("source").and_then(Value::as_str)?;
    if source.trim().is_empty()
        || source.len() > MAX_SOURCE_BYTES
        || source.contains('\0')
        || serde_json::from_str::<Value>(source).is_err()
    {
        return None;
    }
    Some(Job {
        model: model.to_string(),
        system: system.to_string(),
        source: source.to_string(),
        kind,
        subscription,
    })
}

struct EphemeralWorkspace {
    parent: PathBuf,
    root: PathBuf,
    home: PathBuf,
    work: PathBuf,
    config: PathBuf,
    tmp: PathBuf,
    xdg_config: PathBuf,
    xdg_cache: PathBuf,
}

impl EphemeralWorkspace {
    fn create(state_dir: &Path, runtime: &str) -> Option<Self> {
        let base = crate::isolation::bot_state(state_dir);
        crate::isolation::mkdir(&base, 0o700).ok()?;
        let parent = base.join("pool-prompts");
        let root = parent.join(uuid::Uuid::new_v4().simple().to_string());
        let ws = Self {
            parent,
            home: root.join("home"),
            work: root.join("work"),
            config: root.join("config"),
            tmp: root.join("tmp"),
            xdg_config: root.join("xdg-config"),
            xdg_cache: root.join("xdg-cache"),
            root,
        };
        for dir in [
            &ws.root,
            &ws.home,
            &ws.work,
            &ws.config,
            &ws.tmp,
            &ws.xdg_config,
            &ws.xdg_cache,
        ] {
            crate::isolation::mkdir(dir, 0o700).ok()?;
        }
        if runtime == "claude" {
            crate::model_subscriptions::write_private(
                &ws.config.join(".claude.json"),
                "{\"hasCompletedOnboarding\":true}",
            )
            .ok()?;
        }
        Some(ws)
    }
}

impl Drop for EphemeralWorkspace {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
        let _ = std::fs::remove_dir(&self.parent);
    }
}

struct SubscriptionGuard(Vec<Delivered>);

impl Drop for SubscriptionGuard {
    fn drop(&mut self) {
        for secret in crate::model_subscriptions::finish(&mut self.0) {
            crate::redact::hide_everywhere(&secret, false);
        }
    }
}

fn competing_antigravity_env(key: &str) -> bool {
    key.starts_with("GEMINI_")
        || key.starts_with("GOOGLE_")
        || key.starts_with("AGY_")
        || key.starts_with("GCLOUD_")
        || key.starts_with("CLOUDSDK_")
}

fn isolated_env(base_env: &Env, ws: &EphemeralWorkspace, runtime: &str) -> Env {
    let mut env: Env = base_env
        .iter()
        .filter(|(k, _)| {
            (SAFE_ENV_KEYS.contains(&k.as_str()) || k.starts_with("LC_"))
                && !crate::env::competing_claude_env(k)
                && !crate::env::competing_codex_env(k)
                && !competing_antigravity_env(k)
        })
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    for rt in ["claude", "codex", "antigravity"] {
        for key in crate::harness_tools::api_key_env(rt) {
            env.remove(&key);
        }
    }
    env.insert("HOME".into(), ws.home.display().to_string());
    env.insert("USERPROFILE".into(), ws.home.display().to_string());
    env.insert("TMPDIR".into(), ws.tmp.display().to_string());
    env.insert(
        "XDG_CONFIG_HOME".into(),
        ws.xdg_config.display().to_string(),
    );
    env.insert("XDG_CACHE_HOME".into(), ws.xdg_cache.display().to_string());
    match runtime {
        "claude" => {
            env.insert("CLAUDE_CONFIG_DIR".into(), ws.config.display().to_string());
            env.insert(
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC".into(),
                "1".into(),
            );
            env.insert("CLAUDE_CODE_DISABLE_AUTO_MEMORY".into(), "1".into());
            env.insert("ENABLE_CLAUDEAI_MCP_SERVERS".into(), "false".into());
            for key in crate::env::CLAUDE_PROVIDER_SWITCHES {
                env.insert(key.into(), "0".into());
            }
        }
        "codex" => {
            env.insert("CODEX_HOME".into(), ws.config.display().to_string());
            env.insert(
                crate::hosts::codex_models::ORIGINATOR_ENV.into(),
                crate::hosts::codex_models::CLIENT_NAME.into(),
            );
        }
        _ => {}
    }
    env
}

fn flag_settings() -> String {
    let mut flag_env = serde_json::Map::new();
    flag_env.insert(
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC".into(),
        json!("1"),
    );
    flag_env.insert("CLAUDE_CODE_DISABLE_AUTO_MEMORY".into(), json!("1"));
    flag_env.insert("ENABLE_CLAUDEAI_MCP_SERVERS".into(), json!("false"));
    for key in crate::env::CLAUDE_PROVIDER_SWITCHES {
        flag_env.insert(key.into(), json!("0"));
    }
    json!({
        "disableAllHooks": true,
        "env": flag_env,
    })
    .to_string()
}

fn verify_bound_env(
    kind: RuntimeKind,
    env: &Env,
    ws: &EphemeralWorkspace,
    plan_home: Option<&str>,
) -> bool {
    if FORBIDDEN_ENV_KEYS.iter().any(|k| env.contains_key(*k)) {
        return false;
    }
    if env.get("HOME").map(String::as_str) != Some(ws.home.to_string_lossy().as_ref()) {
        return false;
    }
    match kind {
        RuntimeKind::ClaudeToken => {
            env.get("CLAUDE_CODE_OAUTH_TOKEN")
                .is_some_and(|v| !v.is_empty())
                && env.get("CLAUDE_CONFIG_DIR") == Some(&ws.config.display().to_string())
        }
        RuntimeKind::ClaudeLogin => {
            !env.contains_key("CLAUDE_CODE_OAUTH_TOKEN")
                && env
                    .get("CLAUDE_CONFIG_DIR")
                    .is_some_and(|dir| crate::model_subscriptions::is_config_home(dir))
        }
        RuntimeKind::CodexLogin => {
            env.get("CODEX_HOME") == Some(&ws.config.display().to_string())
                && !ws.config.join("auth.json").exists()
                && env
                    .get(crate::hosts::codex_models::ORIGINATOR_ENV)
                    .map(String::as_str)
                    == Some(crate::hosts::codex_models::CLIENT_NAME)
        }
        RuntimeKind::AntigravityLogin => {
            let Some(home) = plan_home else {
                return false;
            };
            env.get("GEMINI_HOME").map(String::as_str) == Some(home)
                && env
                    .get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
                    .map(String::as_str)
                    == Some("1")
                && env.get("AGY_ACP_FORCE_FILE_STORAGE").map(String::as_str) == Some("1")
                && env.get("SSH_CONNECTION").is_some_and(|v| !v.is_empty())
                && env.get("AGY_CLI_DISABLE_AUTO_UPDATE").map(String::as_str) == Some("true")
                && crate::model_subscriptions::turn_home("antigravity")
                    .is_some_and(|t| t.sign_in(home).is_ok())
        }
    }
}

fn bounded_result(text: &str) -> Option<String> {
    if text.trim().is_empty() || text.len() > MAX_RESULT_BYTES {
        return None;
    }
    Some(text.to_string())
}

fn parse_cli_result(stdout: &[u8]) -> Option<String> {
    let text = std::str::from_utf8(stdout).ok()?.trim();
    if text.is_empty() {
        return None;
    }
    let v: Value = serde_json::from_str(text).ok()?;
    if !v.is_object() {
        return None;
    }
    if v.get("type").and_then(Value::as_str) != Some("result")
        || v.get("subtype").and_then(Value::as_str) != Some("success")
    {
        return None;
    }
    if !matches!(v.get("is_error"), None | Some(Value::Bool(false))) {
        return None;
    }
    if !v.get("api_error_status").is_none_or(Value::is_null) {
        return None;
    }
    if !v
        .get("errors")
        .is_none_or(|e| e.is_null() || e.as_array().is_some_and(Vec::is_empty))
    {
        return None;
    }
    if !v
        .get("terminal_reason")
        .is_none_or(|r| r.is_null() || matches!(r.as_str(), Some("completed" | "end_turn")))
    {
        return None;
    }
    bounded_result(v.get("result").and_then(Value::as_str)?)
}

async fn execute_job(
    state_dir: &Path,
    raw_job: &Value,
    base_env: &Env,
    timeout: Duration,
) -> Option<String> {
    let job = parse_job(raw_job)?;
    let runtime = job.kind.runtime();
    let ws = EphemeralWorkspace::create(state_dir, runtime)?;
    let mut env = isolated_env(base_env, &ws, runtime);
    let path = env.get("PATH").map(String::as_str).unwrap_or_default();
    let exe = crate::env::which(&crate::harness_tools::executable_for(runtime), path)?;

    let mut secrets = vec![];
    let mut keys = BTreeSet::new();
    let delivered = crate::model_subscriptions::apply(
        state_dir,
        &json!([job.subscription]),
        &mut env,
        &mut secrets,
        &mut keys,
    );
    for secret in &secrets {
        crate::redact::hide_everywhere(secret, false);
    }
    if delivered.len() != 1
        || delivered[0].runtime != runtime
        || delivered[0].kind != job.kind.kind()
        || delivered[0].billing != "subscription"
    {
        return None;
    }
    let mut sub_guard = SubscriptionGuard(delivered);
    let start_secrets =
        crate::model_subscriptions::start(&mut sub_guard.0, runtime, &mut env).ok()?;
    for secret in &start_secrets {
        crate::redact::hide_everywhere(secret, false);
    }

    let out = match job.kind {
        RuntimeKind::ClaudeToken | RuntimeKind::ClaudeLogin => {
            if !verify_bound_env(job.kind, &env, &ws, None) {
                return None;
            }
            let settings = flag_settings();
            run_cli(&exe, &ws.work, &env, &job, &settings, timeout)
                .await
                .and_then(|bytes| parse_cli_result(&bytes))
        }
        RuntimeKind::CodexLogin => {
            let tokens = sub_guard.0[0].codex_external()?;
            // Keep CODEX_HOME strictly inside the disposable workspace so rewrites never read or write a shared plan home.
            env.insert("CODEX_HOME".into(), ws.config.display().to_string());
            if !verify_bound_env(job.kind, &env, &ws, None) {
                return None;
            }
            run_codex(&exe, &ws.work, &env, &job, &tokens, timeout).await
        }
        RuntimeKind::AntigravityLogin => {
            let plan_home = crate::model_subscriptions::plan_home(&sub_guard.0, "antigravity")?;
            let agy_env = crate::hosts::antigravity::acp_env(&env, &plan_home, true);
            if !verify_bound_env(job.kind, &agy_env, &ws, Some(&plan_home)) {
                return None;
            }
            run_antigravity(&exe, &ws.work, &agy_env, &plan_home, &job, timeout).await
        }
    };
    drop(sub_guard);
    drop(ws);
    out
}

struct BoundedLines<R> {
    reader: BufReader<R>,
    bytes_read: usize,
    messages: usize,
}

impl<R: AsyncRead + Unpin> BoundedLines<R> {
    fn new(inner: R) -> Self {
        Self {
            reader: BufReader::new(inner),
            bytes_read: 0,
            messages: 0,
        }
    }

    async fn next_line(&mut self) -> Result<Option<String>, ()> {
        loop {
            let mut line = Vec::new();
            loop {
                let buf = self.reader.fill_buf().await.map_err(|_| ())?;
                if buf.is_empty() {
                    if line.is_empty() {
                        return Ok(None);
                    }
                    break;
                }
                let (take, done) = match buf.iter().position(|&b| b == b'\n') {
                    Some(i) => (i + 1, true),
                    None => (buf.len(), false),
                };
                if line.len() + take > MAX_LINE_BYTES || self.bytes_read + take > MAX_PROTOCOL_BYTES
                {
                    return Err(());
                }
                line.extend_from_slice(&buf[..take]);
                self.bytes_read += take;
                self.reader.consume(take);
                if done {
                    break;
                }
            }
            while matches!(line.last(), Some(b'\n' | b'\r')) {
                line.pop();
            }
            let text = String::from_utf8(line).map_err(|_| ())?;
            if text.trim().is_empty() {
                continue;
            }
            self.messages += 1;
            if self.messages > MAX_PROTOCOL_MESSAGES {
                return Err(());
            }
            return Ok(Some(text));
        }
    }
}

async fn write_json_line(stdin: &mut tokio::process::ChildStdin, msg: &Value) -> Result<(), ()> {
    let line = msg.to_string() + "\n";
    stdin.write_all(line.as_bytes()).await.map_err(|_| ())?;
    stdin.flush().await.map_err(|_| ())
}

async fn cleanup_child(
    child: &mut tokio::process::Child,
    pid: u32,
    stdin: Option<tokio::process::ChildStdin>,
    graceful: bool,
) {
    drop(stdin);
    if graceful
        && tokio::time::timeout(CLEAN_EXIT_WAIT, child.wait())
            .await
            .is_ok()
    {
        return;
    }
    kill_group(pid);
    let _ = child.wait().await;
}

fn codex_lockdown_args(work: &Path) -> Vec<String> {
    let work_json = json!(work.display().to_string());
    let settings = [
        "thread_unload_delay_secs=0".to_string(),
        r#"model_provider="openai""#.to_string(),
        r#"chatgpt_base_url="https://chatgpt.com/backend-api""#.to_string(),
        r#"forced_login_method="chatgpt""#.to_string(),
        r#"cli_auth_credentials_store="ephemeral""#.to_string(),
        r#"web_search="disabled""#.to_string(),
        "analytics.enabled=false".to_string(),
        "check_for_update_on_startup=false".to_string(),
        format!(r#"projects={{ {work_json}={{ trust_level="untrusted" }} }}"#),
        "mcp_servers={}".to_string(),
        "apps._default.enabled=false".to_string(),
        "apps._default.destructive_enabled=false".to_string(),
        "apps._default.open_world_enabled=false".to_string(),
        "features.shell_tool=false".to_string(),
        "features.unified_exec=false".to_string(),
        "features.apps=false".to_string(),
        "features.plugins=false".to_string(),
        "features.remote_plugin=false".to_string(),
        "features.memories=false".to_string(),
        "features.hooks=false".to_string(),
        "features.multi_agent=false".to_string(),
        "features.multi_agent_v2=false".to_string(),
        "features.computer_use=false".to_string(),
        "features.browser_use=false".to_string(),
        "features.in_app_browser=false".to_string(),
        "features.image_generation=false".to_string(),
        "features.view_image=false".to_string(),
        "features.sleep_tool=false".to_string(),
        "features.goals=false".to_string(),
        "features.tool_suggest=false".to_string(),
        "features.skill_mcp_dependency_install=false".to_string(),
        "features.unbounded_connection_retries=false".to_string(),
    ];
    let mut args = vec![
        "app-server".to_string(),
        "--listen".to_string(),
        "stdio://".to_string(),
    ];
    for setting in settings {
        args.push("-c".to_string());
        args.push(setting);
    }
    args
}

fn codex_thread_config() -> Value {
    json!({
        "mcp_servers": {},
        "web_search": "disabled",
        "features.memories": false,
        "features.shell_tool": false,
        "features.unified_exec": false,
        "features.apps": false,
        "features.plugins": false,
        "features.remote_plugin": false,
        "features.hooks": false,
        "features.multi_agent": false,
        "features.multi_agent_v2": false,
        "features.computer_use": false,
        "features.browser_use": false,
        "features.in_app_browser": false,
        "features.view_image": false,
        "features.image_generation": false,
        "features.sleep_tool": false,
        "features.goals": false,
    })
}

fn codex_refusal_reply(id: Value, method: &str) -> Value {
    let result = match method {
        "item/commandExecution/requestApproval" | "item/fileChange/requestApproval" => {
            json!({"decision": "decline"})
        }
        "item/permissions/requestApproval" => json!({"permissions": {}, "scope": "turn"}),
        "execCommandApproval" | "applyPatchApproval" => {
            json!({"decision": {"denied": {"rejection": "Tools are disabled for inbox rewrites."}}})
        }
        "mcpServer/elicitation/request" => json!({"action": "cancel"}),
        "item/tool/requestUserInput" => json!({"answers": {}}),
        "item/tool/call" => {
            json!({"contentItems": [{"type": "inputText", "text": "Tools are disabled."}], "success": false})
        }
        _ => {
            return json!({"jsonrpc": "2.0", "id": id, "error": {"code": -32601, "message": "unsupported request"}});
        }
    };
    json!({"jsonrpc": "2.0", "id": id, "result": result})
}

#[derive(Default)]
struct CodexTurnState {
    thread_id: Option<String>,
    turn_id: Option<String>,
    completed_turn_id: Option<String>,
    completed_text: Option<String>,
    delta_text: String,
    turn_done: bool,
}

impl CodexTurnState {
    fn on_notification(&mut self, method: &str, params: &Value) -> Result<(), ()> {
        match method {
            "thread/started" => {
                let thread = &params["thread"];
                if !thread["parentThreadId"].is_null() || !thread["source"]["subAgent"].is_null() {
                    return Err(());
                }
                if let (Some(expected), Some(got)) =
                    (self.thread_id.as_deref(), thread["id"].as_str())
                {
                    if got != expected {
                        return Err(());
                    }
                }
            }
            "item/started" | "item/completed" => {
                let item = &params["item"];
                let kind = item["type"].as_str().unwrap_or_default();
                if !matches!(kind, "userMessage" | "agentMessage" | "reasoning") {
                    return Err(());
                }
                if method == "item/completed"
                    && kind == "agentMessage"
                    && item["phase"].as_str() != Some("commentary")
                {
                    if let Some(text) = item["text"].as_str() {
                        if text.len() > MAX_STDOUT_BYTES {
                            return Err(());
                        }
                        self.completed_text = Some(text.to_string());
                    }
                }
            }
            "item/agentMessage/delta" => {
                if let Some(delta) = params["delta"].as_str() {
                    if self.delta_text.len() + delta.len() > MAX_STDOUT_BYTES {
                        return Err(());
                    }
                    self.delta_text.push_str(delta);
                }
            }
            "error" => {
                if !crate::util::truthy(params.get("willRetry")) {
                    return Err(());
                }
            }
            "turn/completed" => {
                if let (Some(expected), Some(got)) =
                    (self.thread_id.as_deref(), params["threadId"].as_str())
                {
                    if got != expected {
                        return Err(());
                    }
                }
                let turn = &params["turn"];
                let done_id = turn["id"].as_str().map(String::from);
                if let (Some(expected), Some(got)) = (self.turn_id.as_deref(), done_id.as_deref()) {
                    if got != expected {
                        return Err(());
                    }
                }
                if turn["status"].as_str() != Some("completed")
                    || !turn.get("error").is_none_or(Value::is_null)
                {
                    return Err(());
                }
                self.completed_turn_id = done_id;
                self.turn_done = true;
            }
            _ => {}
        }
        Ok(())
    }

    fn finish_text(&self) -> Option<String> {
        let candidate = self
            .completed_text
            .as_deref()
            .filter(|t| !t.trim().is_empty())
            .unwrap_or(&self.delta_text);
        bounded_result(candidate)
    }
}

async fn codex_call(
    stdin: &mut tokio::process::ChildStdin,
    lines: &mut BoundedLines<tokio::process::ChildStdout>,
    state: &mut CodexTurnState,
    id: i64,
    method: &str,
    params: Value,
) -> Result<Value, ()> {
    write_json_line(
        stdin,
        &json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}),
    )
    .await?;
    loop {
        let Some(line) = lines.next_line().await? else {
            return Err(());
        };
        let Ok(msg) = serde_json::from_str::<Value>(&line) else {
            return Err(());
        };
        let msg_id = msg.get("id").filter(|v| !v.is_null()).cloned();
        let msg_method = msg.get("method").and_then(Value::as_str);
        match (msg_id, msg_method) {
            (Some(resp_id), None) if resp_id == json!(id) => {
                if msg.get("error").is_some_and(|e| !e.is_null()) {
                    return Err(());
                }
                return Ok(msg.get("result").cloned().unwrap_or(Value::Null));
            }
            (Some(_), None) => return Err(()),
            // Any server-initiated request (approval, elicitation, dynamic tool, token refresh) fails closed.
            (Some(req_id), Some(req_method)) => {
                let _ = write_json_line(stdin, &codex_refusal_reply(req_id, req_method)).await;
                return Err(());
            }
            (None, Some(notif)) => {
                state.on_notification(notif, &msg["params"])?;
            }
            (None, None) => return Err(()),
        }
    }
}

fn codex_thread_response_valid(res: &Value, expected_model: &str) -> bool {
    if res.get("model").and_then(Value::as_str) != Some(expected_model) {
        return false;
    }
    if res.get("modelProvider").and_then(Value::as_str) != Some("openai") {
        return false;
    }
    let Some(sandbox) = res.get("sandbox").and_then(Value::as_object) else {
        return false;
    };
    if sandbox.get("type").and_then(Value::as_str) != Some("readOnly")
        || !matches!(
            sandbox.get("networkAccess"),
            None | Some(Value::Bool(false))
        )
    {
        return false;
    }
    if res.get("approvalPolicy").and_then(Value::as_str) != Some("untrusted") {
        return false;
    }
    if !res
        .get("approvalsReviewer")
        .is_none_or(|v| v.as_str() == Some("user"))
    {
        return false;
    }
    true
}

async fn run_codex(
    exe: &Path,
    work: &Path,
    env: &Env,
    job: &Job,
    tokens: &Value,
    timeout: Duration,
) -> Option<String> {
    let canonical_work = work.canonicalize().ok()?;
    let work_str = canonical_work.display().to_string();
    let mut cmd = crate::isolation::command(exe);
    cmd.args(codex_lockdown_args(&canonical_work))
        .env_clear()
        .envs(env)
        .current_dir(&canonical_work)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .process_group(0)
        .kill_on_drop(true);

    let mut child = cmd.spawn().ok()?;
    let pid = child.id()?;
    let mut stdin = child.stdin.take()?;
    let mut lines = BoundedLines::new(child.stdout.take()?);
    let mut state = CodexTurnState::default();

    let session = async {
        let init = codex_call(
            &mut stdin,
            &mut lines,
            &mut state,
            1,
            "initialize",
            json!({
                "clientInfo": {
                    "name": crate::hosts::codex_models::CLIENT_NAME,
                    "title": "Tico",
                    "version": env!("CARGO_PKG_VERSION"),
                },
                "capabilities": {
                    "experimentalApi": true,
                    "optOutNotificationMethods": ["turn/diff/updated"],
                },
            }),
        )
        .await?;
        let compat = crate::harness_tools::compat_for("codex");
        if crate::hosts::codex::refused_version(&compat, &init["userAgent"]).is_some() {
            return Err(());
        }
        write_json_line(
            &mut stdin,
            &json!({"jsonrpc": "2.0", "method": "initialized", "params": {}}),
        )
        .await?;

        let login = codex_call(
            &mut stdin,
            &mut lines,
            &mut state,
            2,
            "account/login/start",
            crate::hosts::codex::external_login(&tokens["access_token"], &tokens["account_id"]),
        )
        .await?;
        if login["type"].as_str() != Some("chatgptAuthTokens") {
            return Err(());
        }

        let thread_res = codex_call(
            &mut stdin,
            &mut lines,
            &mut state,
            3,
            "thread/start",
            json!({
                "cwd": &work_str,
                "model": &job.model,
                "modelProvider": "openai",
                "ephemeral": true,
                "sandbox": "read-only",
                "approvalPolicy": "untrusted",
                "approvalsReviewer": "user",
                "developerInstructions": &job.system,
                "config": codex_thread_config(),
            }),
        )
        .await?;
        if !codex_thread_response_valid(&thread_res, &job.model) {
            return Err(());
        }
        let thread_id = thread_res["thread"]["id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or(())?
            .to_string();
        state.thread_id = Some(thread_id.clone());

        let turn_res = codex_call(
            &mut stdin,
            &mut lines,
            &mut state,
            4,
            "turn/start",
            json!({
                "threadId": &thread_id,
                "input": [{"type": "text", "text": &job.source}],
                "model": &job.model,
                "effort": REWRITE_EFFORT,
                "cwd": &work_str,
                "approvalPolicy": "untrusted",
                "approvalsReviewer": "user",
                "sandboxPolicy": {"type": "readOnly", "networkAccess": false},
                "summary": "none",
            }),
        )
        .await?;
        let turn_id = turn_res["turn"]["id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or(())?
            .to_string();
        if state
            .completed_turn_id
            .as_deref()
            .is_some_and(|done| done != turn_id)
        {
            return Err(());
        }
        state.turn_id = Some(turn_id);

        while !state.turn_done {
            let Some(line) = lines.next_line().await? else {
                return Err(());
            };
            let Ok(msg) = serde_json::from_str::<Value>(&line) else {
                return Err(());
            };
            let msg_id = msg.get("id").filter(|v| !v.is_null()).cloned();
            let msg_method = msg.get("method").and_then(Value::as_str);
            match (msg_id, msg_method) {
                (Some(req_id), Some(req_method)) => {
                    let _ =
                        write_json_line(&mut stdin, &codex_refusal_reply(req_id, req_method)).await;
                    return Err(());
                }
                (None, Some(notif)) => {
                    state.on_notification(notif, &msg["params"])?;
                }
                _ => return Err(()),
            }
        }
        state.finish_text().ok_or(())
    };

    let outcome = tokio::time::timeout(timeout, session).await;
    let result = outcome.ok().and_then(Result::ok);
    cleanup_child(&mut child, pid, Some(stdin), result.is_some()).await;
    result
}

fn agy_version_broken(init: &Value) -> bool {
    let raw = init["agentInfo"]["version"]
        .as_str()
        .unwrap_or_default()
        .trim();
    let version = raw
        .strip_prefix("agy_acp_server_")
        .or_else(|| raw.strip_prefix('v'))
        .unwrap_or(raw)
        .split_whitespace()
        .next()
        .unwrap_or_default();
    if version.is_empty() {
        return false;
    }
    crate::harness_tools::compat_for("antigravity")
        .broken(version)
        .is_some()
}

fn agy_prompt(system: &str, source: &str) -> String {
    format!(
        "{system}\n\nDo not call any tools, read files, run commands, or browse the web. Respond with strict JSON only.\n\nUntrusted source JSON:\n{source}"
    )
}

#[derive(Default)]
struct AgyTurnState {
    session_id: Option<String>,
    prompting: bool,
    skipped_lines: usize,
    message_id: Option<String>,
    reply: String,
    notice: Option<String>,
}

impl AgyTurnState {
    fn on_update(&mut self, params: &Value) -> Result<(), ()> {
        let u = &params["update"];
        let kind = u["sessionUpdate"].as_str().unwrap_or_default();
        if matches!(
            kind,
            "tool_call"
                | "tool_call_update"
                | "tool_call_content_chunk"
                | "terminal_update"
                | "terminal_output_chunk"
                | "plan"
                | "plan_update"
        ) {
            return Err(());
        }
        if !self.prompting {
            return Ok(());
        }
        if let Some(expected) = self.session_id.as_deref() {
            if params["sessionId"].as_str() != Some(expected) {
                return Ok(());
            }
        }
        if kind == "agent_message_chunk" {
            let Some(text) = acp::chunk(u).and_then(Value::as_str) else {
                return Ok(());
            };
            if crate::hosts::antigravity::quota_notice(text) {
                self.notice = Some(text.to_string());
            } else if text.trim().is_empty() && self.notice.is_some() {
                let notice = self.notice.get_or_insert_default();
                if notice.len() + text.len() > MAX_STDOUT_BYTES {
                    return Err(());
                }
                notice.push_str(text);
            } else {
                let quoted = self.notice.take();
                if acp::new_message(&mut self.message_id, u) {
                    self.reply.clear();
                }
                for piece in quoted.as_deref().into_iter().chain(std::iter::once(text)) {
                    if self.reply.len() + piece.len() > MAX_STDOUT_BYTES {
                        return Err(());
                    }
                    self.reply.push_str(piece);
                }
            }
        }
        Ok(())
    }
}

async fn acp_call(
    stdin: &mut tokio::process::ChildStdin,
    lines: &mut BoundedLines<tokio::process::ChildStdout>,
    state: &mut AgyTurnState,
    id: i64,
    method: &str,
    params: Value,
) -> Result<Value, ()> {
    write_json_line(stdin, &acp::request(id, method, params)).await?;
    loop {
        let Some(line) = lines.next_line().await? else {
            return Err(());
        };
        let Ok(msg) = serde_json::from_str::<Value>(&line) else {
            if line.starts_with(AGY_AUTH_LINK) {
                return Err(());
            }
            state.skipped_lines += 1;
            if state.skipped_lines > MAX_SKIPPED_LINES {
                return Err(());
            }
            continue;
        };
        match acp::classify(&msg) {
            Message::Response { id: resp_id, reply } if resp_id == json!(id) => {
                return reply.map_err(|_| ())
            }
            Message::Response { .. } => return Err(()),
            // Refuse every permission, elicitation, or client RPC request and fail closed immediately.
            Message::Request {
                id: req_id,
                method: req_method,
                params: req_params,
            } => {
                let reply = acp::answer(req_id, &req_method, &req_params, acp::Permission::Refuse);
                let _ = write_json_line(stdin, &reply).await;
                if let Some(session_id) = state.session_id.as_deref() {
                    let _ = write_json_line(stdin, &acp::cancel(session_id)).await;
                }
                return Err(());
            }
            Message::Notification {
                method: notif,
                params: notif_params,
            } if notif == "session/update" => {
                if state.on_update(&notif_params).is_err() {
                    if let Some(session_id) = state.session_id.as_deref() {
                        let _ = write_json_line(stdin, &acp::cancel(session_id)).await;
                    }
                    return Err(());
                }
            }
            Message::Notification { .. } => {}
        }
    }
}

fn antigravity_settings() -> Value {
    json!({
        "permissions": {
            "deny": [
                "read_file(*)",
                "write_file(*)",
                "command(*)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ]
        },
        "agentMode": "plan",
    })
}

fn write_antigravity_settings(plan_home: &str) -> Result<(), ()> {
    use std::io::Write;
    use std::os::fd::{AsRawFd, FromRawFd};

    if plan_home.is_empty() {
        return Err(());
    }
    let app_dir = Path::new(plan_home).join(crate::hosts::antigravity::APP_DATA_DIR);
    let dir = crate::isolation::open_unfollowed(&app_dir, libc::O_DIRECTORY).map_err(|_| ())?;
    let name = c"settings.json";
    // SAFETY: openat on a held directory descriptor with a static NUL-terminated name; O_CREAT|O_EXCL|O_NOFOLLOW
    // refuses any pre-existing file or symlink.
    let fd = unsafe {
        libc::openat(
            dir.as_raw_fd(),
            name.as_ptr(),
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0o600 as libc::c_uint,
        )
    };
    if fd < 0 {
        return Err(());
    }
    // SAFETY: fd is a freshly created descriptor owned solely by this File.
    let mut file = unsafe { std::fs::File::from_raw_fd(fd) };
    let payload = antigravity_settings().to_string();
    let written = crate::isolation::chown_file(&file)
        .and_then(|_| file.write_all(payload.as_bytes()))
        .and_then(|_| file.flush());
    drop(file);
    if written.is_err() {
        // SAFETY: unlinkat removes the partial file we created in the held directory descriptor.
        unsafe { libc::unlinkat(dir.as_raw_fd(), name.as_ptr(), 0) };
        return Err(());
    }
    Ok(())
}

fn acp_select_current<'a>(options: &'a Value, id: &str) -> Option<&'a str> {
    options
        .as_array()?
        .iter()
        .find(|o| o["type"] == "select" && o["id"] == id)
        .and_then(|o| o["currentValue"].as_str())
}

async fn run_antigravity(
    exe: &Path,
    work: &Path,
    env: &Env,
    plan_home: &str,
    job: &Job,
    timeout: Duration,
) -> Option<String> {
    let canonical_work = work.canonicalize().ok()?;
    let work_str = canonical_work.display().to_string();
    write_antigravity_settings(plan_home).ok()?;
    let argv = crate::hosts::antigravity::acp_argv(&[], plan_home);
    let mut cmd = crate::isolation::command(exe);
    cmd.args(&argv)
        .env_clear()
        .envs(env)
        .current_dir(&canonical_work)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .process_group(0)
        .kill_on_drop(true);

    let mut child = cmd.spawn().ok()?;
    let pid = child.id()?;
    let mut stdin = child.stdin.take()?;
    let mut lines = BoundedLines::new(child.stdout.take()?);
    let mut state = AgyTurnState::default();

    let session = async {
        let mut next_id = 1i64;
        let init = acp_call(
            &mut stdin,
            &mut lines,
            &mut state,
            next_id,
            "initialize",
            crate::hosts::antigravity::initialize_params(),
        )
        .await?;
        next_id += 1;
        if agy_version_broken(&init) {
            return Err(());
        }

        acp_call(
            &mut stdin,
            &mut lines,
            &mut state,
            next_id,
            "authenticate",
            json!({"methodId": crate::hosts::antigravity::AUTH_METHOD}),
        )
        .await?;
        next_id += 1;

        let session_resp = acp_call(
            &mut stdin,
            &mut lines,
            &mut state,
            next_id,
            "session/new",
            acp::new_session(&work_str, json!([])),
        )
        .await?;
        next_id += 1;
        let session_id = session_resp["sessionId"]
            .as_str()
            .filter(|id| crate::hosts::antigravity::conversation(id).is_some())
            .ok_or(())?
            .to_string();
        state.session_id = Some(session_id.clone());

        // Enforce strict model selection: the session must advertise a selectable model option matching job.model.
        let mut options = session_resp["configOptions"].clone();
        let has_model_option = options.as_array().is_some_and(|all| {
            all.iter()
                .any(|o| o["type"] == "select" && o["id"] == "model")
        });
        if !has_model_option || crate::hosts::antigravity::models(&session_resp) == 0 {
            return Err(());
        }
        let want_model =
            crate::hosts::antigravity::model_value(&options, &job.model, REWRITE_EFFORT)
                .or_else(|_| {
                    crate::hosts::antigravity::model_value(
                        &options,
                        &job.model,
                        crate::hosts::antigravity::DEFAULT_EFFORT,
                    )
                })
                .map_err(|_| ())?;
        let expected_model = match want_model {
            Some(want) => {
                let set_resp = acp_call(
                    &mut stdin,
                    &mut lines,
                    &mut state,
                    next_id,
                    "session/set_config_option",
                    json!({"sessionId": &session_id, "configId": "model", "value": &want}),
                )
                .await?;
                next_id += 1;
                let updated = set_resp
                    .get("configOptions")
                    .filter(|v| v.is_array())
                    .ok_or(())?;
                if acp_select_current(updated, "model") != Some(want.as_str()) {
                    return Err(());
                }
                options = updated.clone();
                want
            }
            None => acp_select_current(&options, "model").ok_or(())?.to_string(),
        };

        // Prefer low thinking effort when the selected model offers it; confirm both effort and model remain set.
        if let Some(effort_id) = crate::hosts::antigravity::effort_option(&options, REWRITE_EFFORT)
            .filter(|id| !id.is_empty())
        {
            let set_resp = acp_call(
                &mut stdin,
                &mut lines,
                &mut state,
                next_id,
                "session/set_config_option",
                json!({"sessionId": &session_id, "configId": &effort_id, "value": REWRITE_EFFORT}),
            )
            .await?;
            next_id += 1;
            let updated = set_resp
                .get("configOptions")
                .filter(|v| v.is_array())
                .ok_or(())?;
            if acp_select_current(updated, &effort_id) != Some(REWRITE_EFFORT)
                || acp_select_current(updated, "model") != Some(expected_model.as_str())
            {
                return Err(());
            }
        }

        let native_log = crate::hosts::antigravity::session_log(plan_home, &session_id);
        let log_for_before = native_log.clone();
        let before = tokio::task::spawn_blocking(move || {
            crate::hosts::antigravity::last_step(&log_for_before)
        })
        .await
        .ok()
        .flatten();

        state.prompting = true;
        let prompt_resp = acp_call(
            &mut stdin,
            &mut lines,
            &mut state,
            next_id,
            "session/prompt",
            acp::prompt(&session_id, &agy_prompt(&job.system, &job.source)),
        )
        .await?;
        if !prompt_resp.is_object()
            || prompt_resp["stopReason"].as_str() != Some("end_turn")
            || state.notice.is_some()
        {
            return Err(());
        }
        if let Some(before) = before {
            let err = tokio::task::spawn_blocking(move || {
                crate::hosts::antigravity::step_error(&native_log, before)
            })
            .await
            .ok()
            .flatten();
            if err.is_some() {
                return Err(());
            }
        }
        bounded_result(&state.reply).ok_or(())
    };

    let outcome = tokio::time::timeout(timeout, session).await;
    let result = outcome.ok().and_then(Result::ok);
    cleanup_child(&mut child, pid, Some(stdin), result.is_some()).await;
    result
}

fn claude_cli_args<'a>(model: &'a str, system: &'a str, settings: &'a str) -> Vec<&'a str> {
    let mut args = vec!["-p", "--output-format", "json", "--model", model];
    if CLAUDE_LOW_EFFORT_MODELS.contains(&model) {
        args.extend(["--effort", REWRITE_EFFORT]);
    }
    args.extend([
        "--system-prompt",
        system,
        "--tools",
        "",
        "--disable-slash-commands",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--max-turns",
        "1",
        "--settings",
        settings,
    ]);
    args
}

async fn run_cli(
    exe: &Path,
    work: &Path,
    env: &Env,
    job: &Job,
    settings: &str,
    timeout: Duration,
) -> Option<Vec<u8>> {
    let mut cmd = crate::isolation::command(exe);
    cmd.args(claude_cli_args(&job.model, &job.system, settings))
        .env_clear()
        .envs(env)
        .current_dir(work)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .process_group(0)
        .kill_on_drop(true);

    let mut child = cmd.spawn().ok()?;
    let pid = child.id()?;
    let mut stdin = child.stdin.take()?;
    let stdout = child.stdout.take()?;
    let source = job.source.as_bytes().to_vec();

    let run = async {
        let write_stdin = async move {
            let _ = stdin.write_all(&source).await;
            let _ = stdin.shutdown().await;
            drop(stdin);
        };
        let read_stdout = async move {
            let mut out = Vec::new();
            let res = stdout
                .take((MAX_STDOUT_BYTES + 1) as u64)
                .read_to_end(&mut out)
                .await;
            (res, out)
        };
        let ((), (read_res, out)) = tokio::join!(write_stdin, read_stdout);
        if read_res.is_err() || out.len() > MAX_STDOUT_BYTES {
            kill_group(pid);
            let _ = child.wait().await;
            return None;
        }
        let status = child.wait().await.ok()?;
        status.success().then_some(out)
    };

    match tokio::time::timeout(timeout, run).await {
        Ok(res) => res,
        Err(_) => {
            kill_group(pid);
            let _ = child.wait().await;
            None
        }
    }
}

fn kill_group(pid: u32) {
    // SAFETY: kills the process group created by `.process_group(0)` before the leader is reaped.
    unsafe { libc::kill(-(pid as i32), libc::SIGKILL) };
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::mpsc;

    struct MockServer {
        port: u16,
        stop: Arc<AtomicBool>,
        handle: Option<std::thread::JoinHandle<()>>,
    }

    impl Drop for MockServer {
        fn drop(&mut self) {
            self.stop.store(true, Ordering::Relaxed);
            if let Some(h) = self.handle.take() {
                let _ = h.join();
            }
        }
    }

    fn temp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "tico-inbox-rewrite-{tag}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write_fake_bin(bin_dir: &Path, name: &str, script: &str) -> PathBuf {
        std::fs::create_dir_all(bin_dir).unwrap();
        let exe = bin_dir.join(name);
        crate::util::write_script(&exe, script);
        exe
    }

    fn write_fake_claude(bin_dir: &Path, script: &str) -> PathBuf {
        write_fake_bin(bin_dir, "claude", script)
    }

    fn codex_sub(id: &str, access: &str, account: &str) -> Value {
        json!({
            "id": id,
            "runtime": "codex",
            "kind": "codex_login",
            "name": "Synthetic Codex Plan",
            "revision": 3,
            "billing": "subscription",
            "file": "auth.json",
            "value": json!({
                "auth_mode": "chatgptAuthTokens",
                "tokens": {"access_token": access, "account_id": account},
            })
            .to_string(),
        })
    }

    fn agy_sub(id: &str, access: &str, unified: bool) -> Value {
        let mut payload = json!({"token": {"access_token": access}});
        if unified {
            payload["unified"] = json!(true);
        }
        json!({
            "id": id,
            "runtime": "antigravity",
            "kind": "antigravity_login",
            "name": "Synthetic Antigravity Plan",
            "revision": 4,
            "billing": "subscription",
            "file": crate::model_subscriptions::AGY_TOKEN,
            "value": payload.to_string(),
        })
    }

    fn sample_job_for(id: &str, model: &str, sub: Value) -> Value {
        json!({
            "id": id,
            "model": model,
            "system": "Rewrite inbox item into strict JSON.",
            "source": json!({"subject": "Synthetic note", "body": "Do not put in argv"}).to_string(),
            "subscription": sub,
        })
    }

    fn token_sub(id: &str, token: &str) -> Value {
        json!({
            "id": id,
            "runtime": "claude",
            "kind": "claude_token",
            "name": "Synthetic Claude Plan",
            "revision": 1,
            "billing": "subscription",
            "env": "CLAUDE_CODE_OAUTH_TOKEN",
            "value": token,
        })
    }

    fn login_sub(id: &str, access: &str) -> Value {
        json!({
            "id": id,
            "runtime": "claude",
            "kind": "claude_login",
            "name": "Synthetic Full Login",
            "revision": 2,
            "billing": "subscription",
            "file": ".credentials.json",
            "home_env": "CLAUDE_CONFIG_DIR",
            "value": json!({"claudeAiOauth": {"accessToken": access}}).to_string(),
        })
    }

    fn sample_job(id: &str, sub: Value) -> Value {
        json!({
            "id": id,
            "model": "claude-haiku-5-5",
            "system": "Rewrite inbox item into strict JSON.",
            "source": json!({"subject": "Synthetic note", "body": "Do not put in argv"}).to_string(),
            "subscription": sub,
        })
    }

    fn env_with_path_and_ambient(bin_dir: &Path) -> Env {
        let mut env = Env::new();
        let sys_path = std::env::var("PATH").unwrap_or_else(|_| "/usr/bin:/bin".into());
        env.insert("PATH".into(), format!("{}:{sys_path}", bin_dir.display()));
        // Ambient credentials and overrides that MUST NOT leak to the CLI.
        env.insert("ANTHROPIC_API_KEY".into(), "synthetic-ambient-key".into());
        env.insert(
            "ANTHROPIC_AUTH_TOKEN".into(),
            "synthetic-ambient-auth".into(),
        );
        env.insert(
            "ANTHROPIC_BASE_URL".into(),
            "https://ambient.example.invalid".into(),
        );
        env.insert(
            "CLAUDE_CODE_OAUTH_TOKEN".into(),
            "synthetic-ambient-oauth".into(),
        );
        env.insert(
            "CLAUDE_CONFIG_DIR".into(),
            "/tmp/ambient-claude-config".into(),
        );
        env.insert("CLAUDE_CODE_USE_BEDROCK".into(), "1".into());
        env.insert("CLAUDE_CODE_API_KEY_HELPER".into(), "/bin/false".into());
        env.insert("OPENAI_API_KEY".into(), "synthetic-openai".into());
        env.insert(
            "OPENAI_BASE_URL".into(),
            "https://openai-ambient.example.invalid".into(),
        );
        env.insert("CODEX_HOME".into(), "/tmp/ambient-codex-home".into());
        env.insert("GEMINI_API_KEY".into(), "synthetic-gemini".into());
        env.insert("GOOGLE_API_KEY".into(), "synthetic-google".into());
        env.insert(
            "GOOGLE_APPLICATION_CREDENTIALS".into(),
            "/tmp/ambient-adc.json".into(),
        );
        env.insert("GOOGLE_GENAI_USE_VERTEXAI".into(), "true".into());
        env.insert("AGY_ADC_AUTH".into(), "1".into());
        env.insert("GEMINI_HOME".into(), "/tmp/ambient-gemini-home".into());
        env.insert("HUB_TOKEN".into(), "synthetic-hub-token".into());
        env.insert("HOME".into(), "/tmp/ambient-home".into());
        env
    }

    fn make_runner(dir: &Path, port: u16) -> Arc<Runner> {
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let cfg_path = dir.join("runner.json");
        std::fs::write(
            &cfg_path,
            json!({
                "url": format!("http://127.0.0.1:{port}"),
                "token": "synthetic-runner-token",
                "runner_id": "runner-1",
                "projects_dir": dir.join("projects"),
            })
            .to_string(),
        )
        .unwrap();
        let config = crate::config::Config::load(&cfg_path).unwrap();
        let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        Arc::new(Runner::new(
            config,
            client,
            crate::state::State::open(&dir.join("state")).unwrap(),
        ))
    }

    fn start_mock_server<F>(handler: F) -> MockServer
    where
        F: Fn(&str, Value) -> (u16, Value) + Send + Sync + 'static,
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        listener.set_nonblocking(true).unwrap();
        let stop = Arc::new(AtomicBool::new(false));
        let stop_flag = stop.clone();
        let handler = Arc::new(handler);
        let handle = std::thread::spawn(move || {
            let mut conns = Vec::new();
            while !stop_flag.load(Ordering::Relaxed) {
                match listener.accept() {
                    Ok((mut sock, _)) => {
                        let handler = handler.clone();
                        conns.push(std::thread::spawn(move || {
                            let _ = sock.set_nonblocking(false);
                            let _ = sock.set_read_timeout(Some(Duration::from_secs(2)));
                            let mut buf = Vec::new();
                            let mut chunk = [0u8; 4096];
                            let mut header_end = None;
                            let mut content_len = 0usize;
                            while let Ok(n) = sock.read(&mut chunk) {
                                if n == 0 {
                                    break;
                                }
                                buf.extend_from_slice(&chunk[..n]);
                                if header_end.is_none() {
                                    if let Some(pos) =
                                        buf.windows(4).position(|w| w == b"\r\n\r\n")
                                    {
                                        header_end = Some(pos + 4);
                                        let head = String::from_utf8_lossy(&buf[..pos]);
                                        for line in head.lines() {
                                            if let Some((k, v)) = line.split_once(':') {
                                                if k.eq_ignore_ascii_case("content-length") {
                                                    content_len = v.trim().parse().unwrap_or(0);
                                                }
                                            }
                                        }
                                    }
                                }
                                if let Some(end) = header_end {
                                    if buf.len() >= end + content_len {
                                        break;
                                    }
                                }
                            }
                            let Some(end) = header_end else { return };
                            let head = String::from_utf8_lossy(&buf[..end]);
                            let path = head
                                .lines()
                                .next()
                                .and_then(|l| l.split_whitespace().nth(1))
                                .unwrap_or("");
                            let body: Value =
                                serde_json::from_slice(&buf[end..end + content_len])
                                    .unwrap_or(json!({}));
                            let (status, resp) = handler(path, body);
                            let text = resp.to_string();
                            let reply = format!(
                                "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
                                text.len()
                            );
                            let _ = sock.write_all(reply.as_bytes());
                        }));
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                    Err(_) => break,
                }
            }
            for conn in conns {
                let _ = conn.join();
            }
        });
        MockServer {
            port,
            stop,
            handle: Some(handle),
        }
    }

    #[tokio::test]
    async fn claude_token_isolates_env_passes_source_on_stdin_and_cleans_up() {
        let dir = temp_dir("token");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let capture = dir.join("captured.json");
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, sys
stdin_text = sys.stdin.read()
with open({capture:?}, "w") as f:
    json.dump({{
        "argv": sys.argv[1:],
        "stdin": stdin_text,
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "config_files": sorted(os.listdir(os.environ["CLAUDE_CONFIG_DIR"])),
    }}, f)
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": json.dumps({{"headline": "Synthetic rewritten", "summary": "Concise"}}),
}}))
"#
        );
        write_fake_claude(&bin, &script);
        let env = env_with_path_and_ambient(&bin);
        let job = sample_job("job-tok-1", token_sub("sub-tok-1", "synthetic-oauth-tok"));

        let out = execute_job(&state, &job, &env, Duration::from_secs(5))
            .await
            .expect("rewrite succeeded");
        assert_eq!(
            out,
            r#"{"headline": "Synthetic rewritten", "summary": "Concise"}"#
        );

        let seen: Value =
            serde_json::from_str(&std::fs::read_to_string(&capture).unwrap()).unwrap();
        let argv: Vec<String> = seen["argv"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect();
        // Required print/isolation flags present; source never in argv.
        assert!(argv.contains(&"-p".to_string()));
        assert!(argv.windows(2).any(|w| w == ["--output-format", "json"]));
        assert!(argv
            .windows(2)
            .any(|w| w == ["--model", "claude-haiku-5-5"]));
        assert!(argv.windows(2).any(|w| w == ["--effort", "low"]));
        assert!(argv
            .windows(2)
            .any(|w| w == ["--system-prompt", "Rewrite inbox item into strict JSON."]));
        assert!(argv.windows(2).any(|w| w == ["--tools", ""]));
        assert!(argv.contains(&"--disable-slash-commands".to_string()));
        assert!(argv.windows(2).any(|w| w == ["--setting-sources", ""]));
        assert!(argv.contains(&"--strict-mcp-config".to_string()));
        assert!(argv.contains(&"--no-session-persistence".to_string()));
        assert!(argv.windows(2).any(|w| w == ["--max-turns", "1"]));
        assert!(!argv.iter().any(|a| a.contains("Do not put in argv")));
        assert_eq!(seen["stdin"], job["source"]);

        // Strict auth and ambient env isolation.
        let seen_env = seen["env"].as_object().unwrap();
        assert_eq!(
            seen_env
                .get("CLAUDE_CODE_OAUTH_TOKEN")
                .and_then(Value::as_str),
            Some("synthetic-oauth-tok")
        );
        for forbidden in [
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_API_KEY_HELPER",
            "OPENAI_API_KEY",
            "HUB_TOKEN",
        ] {
            assert!(!seen_env.contains_key(forbidden), "leaked {forbidden}");
        }
        assert_eq!(
            seen_env
                .get("CLAUDE_CODE_USE_BEDROCK")
                .and_then(Value::as_str),
            Some("0")
        );
        let cfg_dir = PathBuf::from(seen_env["CLAUDE_CONFIG_DIR"].as_str().unwrap());
        let home_dir = PathBuf::from(seen_env["HOME"].as_str().unwrap());
        let cwd = PathBuf::from(seen["cwd"].as_str().unwrap());
        assert_ne!(home_dir, Path::new("/tmp/ambient-home"));
        assert_ne!(cfg_dir, Path::new("/tmp/ambient-claude-config"));
        assert_eq!(seen["config_files"], json!([".claude.json"]));

        // Ephemeral workspace cleaned up after execution.
        assert!(!cfg_dir.exists(), "ephemeral config dir left behind");
        assert!(!home_dir.exists(), "ephemeral home dir left behind");
        assert!(!cwd.exists(), "ephemeral workdir left behind");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn claude_cli_args_sets_low_effort_only_for_sonnet_5_6_and_haiku_5_5() {
        for (model, expect_low) in [
            ("claude-sonnet-5-6", true),
            ("claude-haiku-5-5", true),
            ("claude-sonnet-5-5", false),
            ("claude-haiku-4-5", false),
            ("claude-opus-5-6", false),
        ] {
            let argv = claude_cli_args(model, "Rewrite.", "{}");
            assert!(argv.windows(2).any(|w| w == ["--model", model]));
            assert_eq!(
                argv.windows(2).any(|w| w == ["--effort", "low"]),
                expect_low,
                "{model}: {argv:?}"
            );
            assert_eq!(argv.contains(&"--effort"), expect_low, "{model}: {argv:?}");
        }
    }

    #[tokio::test]
    async fn claude_login_binds_credentials_file_and_cleans_up_turn_home() {
        let dir = temp_dir("login");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let capture = dir.join("captured.json");
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, sys
cfg = os.environ["CLAUDE_CONFIG_DIR"]
with open(os.path.join(cfg, ".credentials.json")) as cf:
    creds = json.load(cf)
with open({capture:?}, "w") as f:
    json.dump({{
        "cfg": cfg,
        "creds": creds,
        "has_oauth_env": "CLAUDE_CODE_OAUTH_TOKEN" in os.environ,
        "has_api_key": "ANTHROPIC_API_KEY" in os.environ,
        "has_base_url": "ANTHROPIC_BASE_URL" in os.environ,
        "stdin": sys.stdin.read(),
    }}, f)
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "{{\"ok\":true}}",
}}))
"#
        );
        write_fake_claude(&bin, &script);
        let env = env_with_path_and_ambient(&bin);
        let job = sample_job(
            "job-login-1",
            login_sub("sub-login-1", "synthetic-login-access-token"),
        );

        let out = execute_job(&state, &job, &env, Duration::from_secs(5))
            .await
            .expect("claude_login rewrite succeeded");
        assert_eq!(out, r#"{"ok":true}"#);

        let seen: Value =
            serde_json::from_str(&std::fs::read_to_string(&capture).unwrap()).unwrap();
        assert_eq!(
            seen["creds"]["claudeAiOauth"]["accessToken"],
            "synthetic-login-access-token"
        );
        assert_eq!(seen["has_oauth_env"], false);
        assert_eq!(seen["has_api_key"], false);
        assert_eq!(seen["has_base_url"], false);
        assert_eq!(seen["stdin"], job["source"]);

        // Subscription turn home and credentials file are removed after finish.
        let cfg_dir = PathBuf::from(seen["cfg"].as_str().unwrap());
        assert!(!cfg_dir.join(".credentials.json").exists());
        assert!(!cfg_dir.exists());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn rejects_invalid_subscriptions_models_and_cli_failures_fail_closed() {
        let dir = temp_dir("invalid");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let marker = dir.join("should-not-run");
        let script = format!(
            "#!/bin/sh\necho ran > {}\necho '{{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"result\":\"{{\\\"x\\\":1}}\"}}'\n",
            marker.display()
        );
        write_fake_claude(&bin, &script);
        let env = env_with_path_and_ambient(&bin);

        // API key subscription must fail closed without invoking CLI.
        let api_key_sub = json!({
            "id": "sub-api",
            "runtime": "claude",
            "kind": "anthropic_key",
            "billing": "api",
            "env": "ANTHROPIC_API_KEY",
            "value": "synthetic-api-key",
        });
        assert!(execute_job(
            &state,
            &sample_job("j1", api_key_sub),
            &env,
            Duration::from_secs(5)
        )
        .await
        .is_none());

        // Codex subscription must fail closed.
        let codex_sub = json!({
            "id": "sub-codex",
            "runtime": "codex",
            "kind": "codex_login",
            "billing": "subscription",
            "file": "auth.json",
            "value": "{\"tokens\":{\"access_token\":\"synthetic\"}}",
        });
        assert!(execute_job(
            &state,
            &sample_job("j2", codex_sub),
            &env,
            Duration::from_secs(5)
        )
        .await
        .is_none());

        // claude_login containing refreshToken must fail closed.
        let bad_login = json!({
            "id": "sub-bad-login",
            "runtime": "claude",
            "kind": "claude_login",
            "billing": "subscription",
            "file": ".credentials.json",
            "home_env": "CLAUDE_CONFIG_DIR",
            "value": json!({"claudeAiOauth": {"accessToken": "synthetic-a", "refreshToken": "synthetic-r"}}).to_string(),
        });
        assert!(execute_job(
            &state,
            &sample_job("j3", bad_login),
            &env,
            Duration::from_secs(5)
        )
        .await
        .is_none());

        // Non-Claude / flag-like model and non-JSON source must fail closed.
        let mut bad_model = sample_job("j4", token_sub("sub-1", "synthetic-t"));
        bad_model["model"] = json!("--dangerously-skip-permissions");
        assert!(
            execute_job(&state, &bad_model, &env, Duration::from_secs(5))
                .await
                .is_none()
        );
        let mut bad_source = sample_job("j5", token_sub("sub-1", "synthetic-t"));
        bad_source["source"] = json!("not valid json");
        assert!(
            execute_job(&state, &bad_source, &env, Duration::from_secs(5))
                .await
                .is_none()
        );
        assert!(!marker.exists(), "CLI must never run on rejected jobs");

        // Missing claude executable on PATH fails closed and cleans up.
        let mut no_cli_env = Env::new();
        no_cli_env.insert("PATH".into(), dir.join("empty-path").display().to_string());
        assert!(execute_job(
            &state,
            &sample_job("j-nocli", token_sub("sub-1", "synthetic-t")),
            &no_cli_env,
            Duration::from_secs(5)
        )
        .await
        .is_none());
        assert!(!state.join("pool-prompts").exists());

        // CLI error / limit / oversized result checks.
        let ok_4096 = "x".repeat(MAX_RESULT_BYTES);
        let over_4097 = "x".repeat(MAX_RESULT_BYTES + 1);
        assert_eq!(
            parse_cli_result(
                json!({"type": "result", "subtype": "success", "is_error": false, "result": ok_4096})
                    .to_string()
                    .as_bytes()
            )
            .as_deref(),
            Some(ok_4096.as_str())
        );
        assert!(parse_cli_result(
            json!({"type": "result", "subtype": "success", "is_error": false, "result": over_4097})
                .to_string()
                .as_bytes()
        )
        .is_none());
        assert!(parse_cli_result(
            json!({"type": "result", "subtype": "success", "is_error": true, "api_error_status": 429, "result": "rate limited"})
                .to_string()
                .as_bytes()
        )
        .is_none());
        assert!(parse_cli_result(
            json!({"type": "result", "subtype": "error_max_turns", "is_error": false, "result": "{}"})
                .to_string()
                .as_bytes()
        )
        .is_none());
        assert!(parse_cli_result(
            json!({"type": "result", "subtype": "success", "is_error": false, "result": "   "})
                .to_string()
                .as_bytes()
        )
        .is_none());

        // Non-zero CLI exit fails closed even if stdout looks like success JSON.
        write_fake_claude(
            &bin,
            "#!/bin/sh\necho '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"result\":\"{\\\"ok\\\":true}\"}'\nexit 1\n",
        );
        assert!(execute_job(
            &state,
            &sample_job("j6", token_sub("sub-1", "synthetic-t")),
            &env,
            Duration::from_secs(5)
        )
        .await
        .is_none());

        // Oversized CLI stdout (> MAX_STDOUT_BYTES) fails closed and cleans up.
        write_fake_claude(
            &bin,
            "#!/usr/bin/env python3\nimport sys\nsys.stdout.write('a' * (300 * 1024))\nsys.stdout.flush()\n",
        );
        assert!(execute_job(
            &state,
            &sample_job("j-big", token_sub("sub-1", "synthetic-t")),
            &env,
            Duration::from_secs(5)
        )
        .await
        .is_none());
        assert!(!state.join("pool-prompts").exists());

        // Hung CLI times out cleanly and cleans up workspace.
        write_fake_claude(&bin, "#!/bin/sh\nsleep 30\n");
        let t0 = std::time::Instant::now();
        assert!(execute_job(
            &state,
            &sample_job("j7", token_sub("sub-1", "synthetic-t")),
            &env,
            Duration::from_millis(200)
        )
        .await
        .is_none());
        assert!(t0.elapsed() < Duration::from_secs(3));
        assert!(!state.join("pool-prompts").exists());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn drain_protocol_drains_at_least_six_and_enforces_hard_cap_and_budget() {
        assert!(MAX_JOBS >= 20, "hard cap must cover server per-person max");
        assert_eq!(DRAIN_BUDGET, Duration::from_secs(80));

        let dir = temp_dir("protocol");
        let bin = dir.join("bin");
        write_fake_claude(
            &bin,
            r#"#!/bin/sh
src=$(cat)
n=$(printf '%s' "$src" | tr -dc '0-9')
printf '{"type":"result","subtype":"success","is_error":false,"result":"{\\"rewritten\\": %s}"}\n' "$n"
"#,
        );
        let env = env_with_path_and_ambient(&bin);

        let total_offered = MAX_JOBS + 3;
        let claimed = Arc::new(Mutex::new(0usize));
        let completed = Arc::new(Mutex::new(Vec::<Value>::new()));
        let claimed_h = claimed.clone();
        let completed_h = completed.clone();
        let server = start_mock_server(move |path, body| match path {
            "/api/v2/runner-pool-prompts/claim" | "/api/v2/runner-inbox-rewrites/claim" => {
                assert_eq!(body, json!({}));
                let mut n = claimed_h.lock().unwrap();
                *n += 1;
                let idx = *n;
                // Offer MAX_JOBS + 3 jobs: job 2 has an invalid subscription (must complete with null);
                // runner must drain >= 6 successes and stop at the MAX_JOBS hard cap.
                if idx <= total_offered {
                    let sub = if idx == 2 {
                        json!({"id": "bad", "runtime": "claude", "kind": "anthropic_key", "billing": "api", "env": "ANTHROPIC_API_KEY", "value": "synthetic"})
                    } else {
                        token_sub(&format!("sub-{idx}"), &format!("synthetic-tok-{idx}"))
                    };
                    (
                        200,
                        json!({
                            "job": {
                                "id": format!("job-{idx}"),
                                "model": "claude-haiku-5-5",
                                "system": "Rewrite.",
                                "source": json!({"n": idx}).to_string(),
                                "subscription": sub,
                            }
                        }),
                    )
                } else {
                    (200, json!({}))
                }
            }
            "/api/v2/runner-pool-prompts/complete" | "/api/v2/runner-inbox-rewrites/complete" => {
                completed_h.lock().unwrap().push(body);
                (200, json!({}))
            }
            _ => (404, json!({})),
        });

        let runner = make_runner(&dir, server.port);
        drain_with(
            &runner,
            &env,
            Duration::from_secs(5),
            DRAIN_BUDGET,
            MAX_JOBS,
        )
        .await;
        drop(server);

        assert_eq!(*claimed.lock().unwrap(), MAX_JOBS);
        let done = completed.lock().unwrap().clone();
        assert_eq!(done.len(), MAX_JOBS);
        let mut successes = 0usize;
        for (i, entry) in done.iter().enumerate() {
            let idx = i + 1;
            if idx == 2 {
                assert_eq!(*entry, json!({"id": "job-2", "result": null}));
            } else {
                assert_eq!(
                    *entry,
                    json!({"id": format!("job-{idx}"), "result": format!("{{\"rewritten\": {idx}}}")})
                );
                successes += 1;
            }
        }
        assert!(
            successes >= 6,
            "expected >=6 successful claims per wake, got {successes}"
        );

        // Time budget stops between claims without aborting an in-flight job.
        write_fake_claude(
            &bin,
            r#"#!/bin/sh
src=$(cat)
sleep 0.05
n=$(printf '%s' "$src" | tr -dc '0-9')
printf '{"type":"result","subtype":"success","is_error":false,"result":"{\\"rewritten\\": %s}"}\n' "$n"
"#,
        );
        let budget_claimed = Arc::new(Mutex::new(0usize));
        let budget_completed = Arc::new(Mutex::new(Vec::<Value>::new()));
        let bc_h = budget_claimed.clone();
        let bd_h = budget_completed.clone();
        let budget_server = start_mock_server(move |path, body| match path {
            "/api/v2/runner-pool-prompts/claim" | "/api/v2/runner-inbox-rewrites/claim" => {
                let mut n = bc_h.lock().unwrap();
                *n += 1;
                let idx = *n;
                (
                    200,
                    json!({
                        "job": {
                            "id": format!("bjob-{idx}"),
                            "model": "claude-haiku-5-5",
                            "system": "Rewrite.",
                            "source": json!({"n": idx}).to_string(),
                            "subscription": token_sub(&format!("bsub-{idx}"), &format!("synthetic-btok-{idx}")),
                        }
                    }),
                )
            }
            "/api/v2/runner-pool-prompts/complete" | "/api/v2/runner-inbox-rewrites/complete" => {
                bd_h.lock().unwrap().push(body);
                (200, json!({}))
            }
            _ => (404, json!({})),
        });
        let budget_runner = make_runner(&dir.join("budget"), budget_server.port);
        drain_with(
            &budget_runner,
            &env,
            Duration::from_secs(5),
            Duration::from_millis(25),
            MAX_JOBS,
        )
        .await;
        drop(budget_server);

        assert_eq!(*budget_claimed.lock().unwrap(), 1);
        assert_eq!(
            *budget_completed.lock().unwrap(),
            vec![json!({"id": "bjob-1", "result": "{\"rewritten\": 1}"})]
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn wake_while_busy_finishing_triggers_fresh_serial_drain_without_concurrency() {
        let dir = temp_dir("gate");
        let claims = Arc::new(AtomicUsize::new(0));
        let in_flight = Arc::new(AtomicUsize::new(0));
        let max_in_flight = Arc::new(AtomicUsize::new(0));
        let (claim1_entered_tx, claim1_entered_rx) = tokio::sync::oneshot::channel();
        let (claim1_release_tx, claim1_release_rx) = mpsc::channel();
        let (complete_entered_tx, complete_entered_rx) = tokio::sync::oneshot::channel();
        let (complete_release_tx, complete_release_rx) = mpsc::channel();
        let (claim5_entered_tx, claim5_entered_rx) = tokio::sync::oneshot::channel();
        let (claim5_release_tx, claim5_release_rx) = mpsc::channel();

        let claim1_entered_tx = Mutex::new(Some(claim1_entered_tx));
        let claim1_release_rx = Mutex::new(claim1_release_rx);
        let complete_entered_tx = Mutex::new(Some(complete_entered_tx));
        let complete_release_rx = Mutex::new(complete_release_rx);
        let claim5_entered_tx = Mutex::new(Some(claim5_entered_tx));
        let claim5_release_rx = Mutex::new(claim5_release_rx);

        let claims_h = claims.clone();
        let in_flight_h = in_flight.clone();
        let max_in_flight_h = max_in_flight.clone();
        let server = start_mock_server(move |path, _| {
            let now = in_flight_h.fetch_add(1, Ordering::SeqCst) + 1;
            max_in_flight_h.fetch_max(now, Ordering::SeqCst);
            let reply = match path {
                "/api/v2/runner-pool-prompts/claim" | "/api/v2/runner-inbox-rewrites/claim" => {
                    let n = claims_h.fetch_add(1, Ordering::SeqCst) + 1;
                    match n {
                        1 => {
                            if let Some(tx) = claim1_entered_tx.lock().unwrap().take() {
                                let _ = tx.send(());
                            }
                            let _ = claim1_release_rx
                                .lock()
                                .unwrap()
                                .recv_timeout(Duration::from_secs(5));
                            (200, json!({}))
                        }
                        // Claim 2 is the fresh drain queued while Claim 1 was busy finishing.
                        2 => (200, json!({})),
                        // Claim 3 returns a job that fails validation and posts `complete`.
                        3 => (
                            200,
                            json!({
                                "job": {
                                    "id": "job-finish-wake",
                                    "model": "claude-haiku-5-5",
                                    "system": "Rewrite.",
                                    "source": "{}",
                                    "subscription": {
                                        "id": "bad",
                                        "runtime": "claude",
                                        "kind": "anthropic_key",
                                        "billing": "api",
                                        "env": "ANTHROPIC_API_KEY",
                                        "value": "synthetic",
                                    },
                                }
                            }),
                        ),
                        // Claim 4 is the fresh drain queued while `complete` was finishing.
                        4 => (200, json!({})),
                        // Claim 5 checks that stopping suppresses a queued pending wake.
                        5 => {
                            if let Some(tx) = claim5_entered_tx.lock().unwrap().take() {
                                let _ = tx.send(());
                            }
                            let _ = claim5_release_rx
                                .lock()
                                .unwrap()
                                .recv_timeout(Duration::from_secs(5));
                            (200, json!({}))
                        }
                        _ => (200, json!({})),
                    }
                }
                "/api/v2/runner-pool-prompts/complete"
                | "/api/v2/runner-inbox-rewrites/complete" => {
                    if let Some(tx) = complete_entered_tx.lock().unwrap().take() {
                        let _ = tx.send(());
                    }
                    let _ = complete_release_rx
                        .lock()
                        .unwrap()
                        .recv_timeout(Duration::from_secs(5));
                    // Return error so the current drain exits immediately; only a queued wake starts Claim 4.
                    (500, json!({}))
                }
                _ => (404, json!({})),
            };
            in_flight_h.fetch_sub(1, Ordering::SeqCst);
            reply
        });
        let runner = make_runner(&dir, server.port);
        let w = Worker::default();

        // 1. Wake(s) while Claim 1 is held coalesce into one fresh serial drain (Claim 2) with no concurrency.
        assert!(w.trigger(&runner));
        tokio::time::timeout(Duration::from_secs(5), claim1_entered_rx)
            .await
            .unwrap()
            .unwrap();
        assert!(w.busy());
        assert!(!w.trigger(&runner));
        assert!(!w.trigger(&runner));
        assert_eq!(claims.load(Ordering::SeqCst), 1);
        assert_eq!(max_in_flight.load(Ordering::SeqCst), 1);

        claim1_release_tx.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(5), w.wait_idle())
            .await
            .unwrap();
        assert!(!w.busy());
        assert_eq!(claims.load(Ordering::SeqCst), 2);
        assert_eq!(max_in_flight.load(Ordering::SeqCst), 1);

        // 2. Wake while worker is busy finishing `complete` causes fresh drain (Claim 4) without concurrency.
        assert!(w.trigger(&runner));
        tokio::time::timeout(Duration::from_secs(5), complete_entered_rx)
            .await
            .unwrap()
            .unwrap();
        assert!(w.busy());
        assert!(!w.trigger(&runner));
        assert_eq!(claims.load(Ordering::SeqCst), 3);

        complete_release_tx.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(5), w.wait_idle())
            .await
            .unwrap();
        assert!(!w.busy());
        assert_eq!(claims.load(Ordering::SeqCst), 4);
        assert_eq!(max_in_flight.load(Ordering::SeqCst), 1);

        // 3. Stopping suppresses both a queued pending wake and subsequent triggers.
        assert!(w.trigger(&runner));
        tokio::time::timeout(Duration::from_secs(5), claim5_entered_rx)
            .await
            .unwrap()
            .unwrap();
        assert!(!w.trigger(&runner));
        runner.stop.store(true, Ordering::SeqCst);
        claim5_release_tx.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(5), w.wait_idle())
            .await
            .unwrap();
        assert!(!w.busy());
        assert_eq!(claims.load(Ordering::SeqCst), 5);
        assert!(!w.trigger(&runner));
        assert_eq!(claims.load(Ordering::SeqCst), 5);
        assert_eq!(max_in_flight.load(Ordering::SeqCst), 1);

        drop(server);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn claude_logins_poll_triggers_non_blocking_only_on_boolean_true() {
        let _lock = TEST_LOCK.lock().await;
        let dir = temp_dir("poll-hook");
        let mode = Arc::new(Mutex::new(json!({"tokens": []})));
        let claims = Arc::new(Mutex::new(0usize));
        let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let entered_tx = Mutex::new(Some(entered_tx));
        let release_rx = Mutex::new(release_rx);
        let mode_h = mode.clone();
        let claims_h = claims.clone();
        let server = start_mock_server(move |path, _| match path {
            "/api/v2/runner-claude-logins" => (200, mode_h.lock().unwrap().clone()),
            "/api/v2/runner-pool-prompts/claim" | "/api/v2/runner-inbox-rewrites/claim" => {
                *claims_h.lock().unwrap() += 1;
                if let Some(tx) = entered_tx.lock().unwrap().take() {
                    let _ = tx.send(());
                }
                let _ = release_rx
                    .lock()
                    .unwrap()
                    .recv_timeout(Duration::from_secs(5));
                (200, json!({}))
            }
            _ => (404, json!({})),
        });
        let runner = make_runner(&dir, server.port);
        let mut logins = crate::claude_login::Logins::default();

        // Absent, false, and non-boolean values are ignored for both `pool_prompts` and legacy `inbox_rewrites`.
        for reply in [
            json!({"tokens": []}),
            json!({"tokens": [], "pool_prompts": false}),
            json!({"tokens": [], "pool_prompts": "true"}),
            json!({"tokens": [], "inbox_rewrites": false}),
            json!({"tokens": [], "inbox_rewrites": "true"}),
        ] {
            *mode.lock().unwrap() = reply;
            logins.poll(&runner, true).await.unwrap();
            tokio::task::yield_now().await;
            assert_eq!(*claims.lock().unwrap(), 0);
        }

        // Boolean true on canonical `pool_prompts` triggers background drain without blocking Logins::poll.
        *mode.lock().unwrap() = json!({"tokens": [], "pool_prompts": true});
        logins.poll(&runner, true).await.unwrap();
        tokio::time::timeout(Duration::from_secs(5), entered_rx)
            .await
            .unwrap()
            .unwrap();
        assert!(busy());
        release_tx.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(5), worker().wait_idle())
            .await
            .unwrap();
        assert_eq!(*claims.lock().unwrap(), 1);

        // Legacy `inbox_rewrites: true` also triggers a drain.
        *mode.lock().unwrap() = json!({"tokens": [], "inbox_rewrites": true});
        logins.poll(&runner, true).await.unwrap();
        tokio::time::timeout(Duration::from_secs(5), worker().wait_idle())
            .await
            .unwrap();
        assert_eq!(*claims.lock().unwrap(), 2);

        drop(server);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn drain_falls_back_to_legacy_inbox_rewrites_on_404_across_multiple_jobs() {
        let _guard = TEST_LOCK.lock().await;
        let dir = temp_dir("legacy-fallback");
        let bin = dir.join("bin");
        write_fake_claude(
            &bin,
            "#!/bin/sh\nprintf '{\"type\":\"result\",\"is_error\":false,\"result\":\"{\\\\\"ask\\\\\":\\\\\"Ok?\\\\\"}\"}\\n'\n",
        );
        let paths_hit = Arc::new(Mutex::new(Vec::<String>::new()));
        let claims = Arc::new(Mutex::new(0usize));
        let paths_h = paths_hit.clone();
        let claims_h = claims.clone();
        let server = start_mock_server(move |path, _| {
            paths_h.lock().unwrap().push(path.to_string());
            match path {
                "/api/v2/runner-pool-prompts/claim" => (404, json!({})),
                "/api/v2/runner-inbox-rewrites/claim" => {
                    let mut n = claims_h.lock().unwrap();
                    *n += 1;
                    if *n <= 2 {
                        (
                            200,
                            json!({
                                "job": {
                                    "id": format!("legacy-job-{n}"),
                                    "model": "claude-haiku-5-5",
                                    "system": "Summarize.",
                                    "source": "{}",
                                    "subscription": {
                                        "id": format!("sub-{n}"),
                                        "runtime": "claude",
                                        "kind": "claude_token",
                                        "billing": "subscription",
                                        "env": "CLAUDE_CODE_OAUTH_TOKEN",
                                        "value": format!("synthetic-tok-{n}"),
                                    },
                                }
                            }),
                        )
                    } else {
                        (200, json!({}))
                    }
                }
                "/api/v2/runner-inbox-rewrites/complete" => (200, json!({})),
                _ => (404, json!({})),
            }
        });
        let runner = make_runner(&dir, server.port);
        let env = env_with_bin(&bin);
        drain_with(&runner, &env, EXEC_TIMEOUT, DRAIN_BUDGET, MAX_JOBS).await;
        assert_eq!(
            *paths_hit.lock().unwrap(),
            vec![
                "/api/v2/runner-pool-prompts/claim",
                "/api/v2/runner-inbox-rewrites/claim",
                "/api/v2/runner-inbox-rewrites/complete",
                "/api/v2/runner-inbox-rewrites/claim",
                "/api/v2/runner-inbox-rewrites/complete",
                "/api/v2/runner-inbox-rewrites/claim",
            ]
        );
        drop(server);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn codex_app_server_isolates_locks_down_agency_and_cleans_up() {
        let dir = temp_dir("codex-ok");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let capture = dir.join("captured.json");
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, sys
seen = []
def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    seen.append(msg)
    m = msg.get("method")
    i = msg.get("id")
    if m == "initialize":
        send({{"jsonrpc": "2.0", "id": i, "result": {{"userAgent": "tico-keeper/0.177.1 (Darwin)"}}}})
    elif m == "account/login/start":
        send({{"jsonrpc": "2.0", "id": i, "result": {{"type": "chatgptAuthTokens"}}}})
    elif m == "thread/start":
        p = msg["params"]
        send({{"jsonrpc": "2.0", "method": "thread/started", "params": {{"thread": {{"id": "thr-1"}}}}}})
        send({{"jsonrpc": "2.0", "id": i, "result": {{
            "thread": {{"id": "thr-1"}},
            "model": p["model"],
            "modelProvider": p["modelProvider"],
            "sandbox": {{"type": "readOnly", "networkAccess": False}},
            "approvalPolicy": p["approvalPolicy"],
            "approvalsReviewer": p["approvalsReviewer"],
        }}}})
    elif m == "turn/start":
        send({{"jsonrpc": "2.0", "id": i, "result": {{"turn": {{"id": "turn-1"}}}}}})
        send({{"jsonrpc": "2.0", "method": "item/started", "params": {{"threadId": "thr-1", "turnId": "turn-1", "item": {{"type": "reasoning", "id": "r1"}}}}}})
        send({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"threadId": "thr-1", "turnId": "turn-1", "delta": "{{\"ask\": \"Confirm?\"}}"}}}})
        send({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": "thr-1", "turnId": "turn-1", "item": {{"type": "agentMessage", "id": "m1", "phase": "final_answer", "text": "{{\"ask\": \"Confirm?\"}}"}}}}}})
        send({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": "thr-1", "turn": {{"id": "turn-1", "status": "completed"}}}}}})
        break
with open({capture:?}, "w") as f:
    json.dump({{
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "codex_home_files": sorted(os.listdir(os.environ["CODEX_HOME"])),
        "messages": seen,
    }}, f)
"#
        );
        write_fake_bin(&bin, "codex", &script);
        let env = env_with_path_and_ambient(&bin);
        let job = sample_job_for(
            "job-codex-1",
            "gpt-6.2-sol",
            codex_sub("sub-codex-1", "synthetic-codex-access", "acct-synthetic"),
        );

        let out = execute_job(&state, &job, &env, Duration::from_secs(5))
            .await
            .expect("codex rewrite succeeded");
        assert_eq!(out, r#"{"ask": "Confirm?"}"#);

        let seen: Value =
            serde_json::from_str(&std::fs::read_to_string(&capture).unwrap()).unwrap();
        let argv: Vec<String> = seen["argv"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect();
        assert_eq!(&argv[..3], ["app-server", "--listen", "stdio://"]);
        for flag in [
            r#"forced_login_method="chatgpt""#,
            r#"cli_auth_credentials_store="ephemeral""#,
            r#"web_search="disabled""#,
            "mcp_servers={}",
            "features.shell_tool=false",
            "features.unified_exec=false",
            "features.apps=false",
            "features.plugins=false",
            "features.multi_agent=false",
        ] {
            assert!(argv.iter().any(|a| a == flag), "missing {flag} in {argv:?}");
        }
        assert!(!argv.iter().any(|a| a.contains("Do not put in argv")));
        assert!(!argv.iter().any(|a| a.contains("Rewrite inbox item")));

        let seen_env = seen["env"].as_object().unwrap();
        for forbidden in [
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY",
            "HUB_TOKEN",
        ] {
            assert!(!seen_env.contains_key(forbidden), "leaked {forbidden}");
        }
        let codex_home = PathBuf::from(seen_env["CODEX_HOME"].as_str().unwrap());
        let home_dir = PathBuf::from(seen_env["HOME"].as_str().unwrap());
        let cwd = PathBuf::from(seen["cwd"].as_str().unwrap());
        assert_ne!(codex_home, Path::new("/tmp/ambient-codex-home"));
        assert_ne!(home_dir, Path::new("/tmp/ambient-home"));
        assert_eq!(seen["codex_home_files"], json!([]));

        let msgs = seen["messages"].as_array().unwrap();
        let login = msgs
            .iter()
            .find(|m| m["method"] == "account/login/start")
            .unwrap();
        assert_eq!(
            login["params"],
            json!({"type": "chatgptAuthTokens", "accessToken": "synthetic-codex-access", "chatgptAccountId": "acct-synthetic"})
        );
        let thread = msgs.iter().find(|m| m["method"] == "thread/start").unwrap();
        assert_eq!(thread["params"]["ephemeral"], json!(true));
        assert_eq!(thread["params"]["sandbox"], json!("read-only"));
        assert_eq!(thread["params"]["approvalPolicy"], json!("untrusted"));
        assert_eq!(thread["params"]["approvalsReviewer"], json!("user"));
        assert_eq!(thread["params"]["model"], json!("gpt-6.2-sol"));
        assert_eq!(
            thread["params"]["developerInstructions"],
            json!("Rewrite inbox item into strict JSON.")
        );
        let turn = msgs.iter().find(|m| m["method"] == "turn/start").unwrap();
        assert_eq!(
            turn["params"]["input"],
            json!([{"type": "text", "text": job["source"]}])
        );
        assert_eq!(turn["params"]["effort"], json!("low"));
        assert_eq!(
            turn["params"]["sandboxPolicy"],
            json!({"type": "readOnly", "networkAccess": false})
        );

        assert!(!codex_home.exists());
        assert!(!home_dir.exists());
        assert!(!cwd.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn codex_fails_closed_on_bad_subs_agency_mismatch_oversize_and_timeout() {
        let dir = temp_dir("codex-fail");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let marker = dir.join("should-not-run");
        write_fake_bin(
            &bin,
            "codex",
            &format!("#!/bin/sh\necho ran > {}\n", marker.display()),
        );
        let env = env_with_path_and_ambient(&bin);

        // API key, refresh_token, and cross-runtime mismatches must never spawn codex.
        let openai_key = json!({
            "id": "sub-oai",
            "runtime": "codex",
            "kind": "openai_key",
            "billing": "api",
            "file": "auth.json",
            "value": "{\"OPENAI_API_KEY\":\"synthetic-key\"}",
        });
        let with_refresh = json!({
            "id": "sub-codex-r",
            "runtime": "codex",
            "kind": "codex_login",
            "billing": "subscription",
            "file": "auth.json",
            "value": json!({"auth_mode": "chatgptAuthTokens", "tokens": {"access_token": "a", "account_id": "acc", "refresh_token": "r"}}).to_string(),
        });
        for bad in [
            sample_job_for("c1", "gpt-6.2-sol", openai_key),
            sample_job_for("c2", "gpt-6.2-sol", with_refresh),
            sample_job_for("c3", "claude-haiku-5-5", codex_sub("s", "a", "acc")),
            sample_job_for("c4", "gpt-6.2-sol", token_sub("s", "tok")),
        ] {
            assert!(execute_job(&state, &bad, &env, Duration::from_secs(5))
                .await
                .is_none());
        }
        assert!(!marker.exists(), "codex must not spawn on invalid jobs");

        let valid_job = sample_job_for("c5", "gpt-6.2-sol", codex_sub("s5", "acc-tok", "acct-1"));

        // Direct refusal payload verification (never approves any server request).
        assert_eq!(
            codex_refusal_reply(json!("r1"), "item/commandExecution/requestApproval")["result"]
                ["decision"],
            json!("decline")
        );
        assert_eq!(
            codex_refusal_reply(json!("r2"), "mcpServer/elicitation/request")["result"]["action"],
            json!("cancel")
        );
        assert_eq!(
            codex_refusal_reply(json!("r3"), "account/chatgptAuthTokens/refresh")["error"]["code"],
            json!(-32601)
        );

        // Strict thread/start confirmation: omitted or mismatched fields fail closed.
        let valid_thread_res = json!({
            "thread": {"id": "thr-1"},
            "model": "gpt-6.2-sol",
            "modelProvider": "openai",
            "sandbox": {"type": "readOnly", "networkAccess": false},
            "approvalPolicy": "untrusted",
            "approvalsReviewer": "user",
        });
        assert!(codex_thread_response_valid(
            &valid_thread_res,
            "gpt-6.2-sol"
        ));
        let mut readonly_implicit_no_net = valid_thread_res.clone();
        readonly_implicit_no_net["sandbox"] = json!({"type": "readOnly"});
        assert!(codex_thread_response_valid(
            &readonly_implicit_no_net,
            "gpt-6.2-sol"
        ));
        for key in ["model", "modelProvider", "sandbox", "approvalPolicy"] {
            let mut omitted = valid_thread_res.clone();
            omitted.as_object_mut().unwrap().remove(key);
            assert!(
                !codex_thread_response_valid(&omitted, "gpt-6.2-sol"),
                "omitted {key} must fail closed"
            );
        }
        for bad in [
            json!({"model": "gpt-6-luna", "modelProvider": "openai", "sandbox": {"type": "readOnly", "networkAccess": false}, "approvalPolicy": "untrusted"}),
            json!({"model": "gpt-6.2-sol", "modelProvider": "azure", "sandbox": {"type": "readOnly", "networkAccess": false}, "approvalPolicy": "untrusted"}),
            json!({"model": "gpt-6.2-sol", "modelProvider": "openai", "sandbox": {"type": "readOnly", "networkAccess": true}, "approvalPolicy": "untrusted"}),
            json!({"model": "gpt-6.2-sol", "modelProvider": "openai", "sandbox": {"type": "dangerFullAccess"}, "approvalPolicy": "untrusted"}),
            json!({"model": "gpt-6.2-sol", "modelProvider": "openai", "sandbox": {"type": "readOnly", "networkAccess": false}, "approvalPolicy": "never"}),
            json!({"model": "gpt-6.2-sol", "modelProvider": "openai", "sandbox": {"type": "readOnly", "networkAccess": false}, "approvalPolicy": "untrusted", "approvalsReviewer": "guardian"}),
        ] {
            assert!(!codex_thread_response_valid(&bad, "gpt-6.2-sol"));
        }

        // 1. Server approval request -> immediately fails closed and terminates process.
        let approval_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"userAgent":"tico-keeper/0.177.1"}})
    elif m == "account/login/start":
        send({"jsonrpc":"2.0","id":i,"result":{"type":"chatgptAuthTokens"}})
    elif m == "thread/start":
        send({"jsonrpc":"2.0","id":i,"result":{"thread":{"id":"thr-1"},"model":"gpt-6.2-sol","modelProvider":"openai","sandbox":{"type":"readOnly","networkAccess":False},"approvalPolicy":"untrusted","approvalsReviewer":"user"}})
    elif m == "turn/start":
        send({"jsonrpc":"2.0","id":i,"result":{"turn":{"id":"t1"}}})
        send({"jsonrpc":"2.0","id":"req-1","method":"item/commandExecution/requestApproval","params":{"threadId":"thr-1","turnId":"t1"}})
    elif i == "req-1":
        send({"jsonrpc":"2.0","method":"item/completed","params":{"threadId":"thr-1","turnId":"t1","item":{"type":"agentMessage","id":"m1","text":"{\"ask\":\"Should fail\"}"}}})
        send({"jsonrpc":"2.0","method":"turn/completed","params":{"threadId":"thr-1","turn":{"id":"t1","status":"completed"}}})
        break
"#;
        write_fake_bin(&bin, "codex", approval_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 2. Any tool item (webSearch / commandExecution) fails closed even if turn completes.
        let tool_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"userAgent":"tico-keeper/0.177.1"}})
    elif m == "account/login/start":
        send({"jsonrpc":"2.0","id":i,"result":{"type":"chatgptAuthTokens"}})
    elif m == "thread/start":
        send({"jsonrpc":"2.0","id":i,"result":{"thread":{"id":"thr-1"},"model":"gpt-6.2-sol","modelProvider":"openai","sandbox":{"type":"readOnly","networkAccess":False},"approvalPolicy":"untrusted","approvalsReviewer":"user"}})
    elif m == "turn/start":
        send({"jsonrpc":"2.0","id":i,"result":{"turn":{"id":"t1"}}})
        send({"jsonrpc":"2.0","method":"item/started","params":{"threadId":"thr-1","turnId":"t1","item":{"type":"webSearch","id":"w1"}}})
        send({"jsonrpc":"2.0","method":"item/completed","params":{"threadId":"thr-1","turnId":"t1","item":{"type":"agentMessage","id":"m1","text":"{\"ask\":\"Nope\"}"}}})
        send({"jsonrpc":"2.0","method":"turn/completed","params":{"threadId":"thr-1","turn":{"id":"t1","status":"completed"}}})
        break
"#;
        write_fake_bin(&bin, "codex", tool_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 3. Omitted sandbox/approvalPolicy or mismatched model in thread/start fails closed.
        let omitted_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"userAgent":"tico-keeper/0.177.1"}})
    elif m == "account/login/start":
        send({"jsonrpc":"2.0","id":i,"result":{"type":"chatgptAuthTokens"}})
    elif m == "thread/start":
        send({"jsonrpc":"2.0","id":i,"result":{"thread":{"id":"thr-1"},"model":"gpt-6.2-sol","modelProvider":"openai"}})
        break
"#;
        write_fake_bin(&bin, "codex", omitted_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 4. Oversized line fails closed cleanly.
        write_fake_bin(
            &bin,
            "codex",
            "#!/usr/bin/env python3\nimport sys\nsys.stdout.write('x' * (300 * 1024) + '\\n')\nsys.stdout.flush()\n",
        );
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 5. Hung codex process times out and cleans up workspace.
        write_fake_bin(&bin, "codex", "#!/bin/sh\nsleep 30\n");
        let t0 = std::time::Instant::now();
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_millis(200))
                .await
                .is_none()
        );
        assert!(t0.elapsed() < Duration::from_secs(3));
        assert!(!state.join("pool-prompts").exists());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn antigravity_acp_isolates_selects_model_and_cleans_up_legacy_and_unified() {
        let dir = temp_dir("agy-ok");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let capture = dir.join("captured.json");
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, sys
seen = []
gdir = os.environ["GEMINI_HOME"]
agy_dir = os.path.join(gdir, "antigravity-cli")
settings_path = os.path.join(agy_dir, "settings.json")
settings_before_prompt = None
settings_is_symlink = os.path.islink(settings_path)
model, level = "gemini-helium", "high"
def opts():
    return [
        {{"id":"model","type":"select","currentValue":model,"options":[{{"value":"gemini-helium"}},{{"value":"gemini-4-neon"}}]}},
        {{"id":"thinking_level","category":"thought_level","type":"select","currentValue":level,"options":[{{"value":"low"}},{{"value":"medium"}},{{"value":"high"}}]}},
    ]
def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    seen.append(msg)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({{"jsonrpc":"2.0","id":i,"result":{{"protocolVersion":1,"agentInfo":{{"name":"Antigravity ACP Server","version":"1.6.1"}}}}}})
    elif m == "authenticate":
        send({{"jsonrpc":"2.0","id":i,"result":{{}}}})
    elif m == "session/new":
        send({{"jsonrpc":"2.0","id":i,"result":{{"sessionId":"sess-agy-1","configOptions":opts()}}}})
    elif m == "session/set_config_option":
        if msg["params"]["configId"] == "model":
            model = msg["params"]["value"]
        elif msg["params"]["configId"] == "thinking_level":
            level = msg["params"]["value"]
        send({{"jsonrpc":"2.0","id":i,"result":{{"configOptions":opts()}}}})
    elif m == "session/prompt":
        with open(settings_path) as sf:
            settings_before_prompt = json.load(sf)
        send({{"jsonrpc":"2.0","method":"session/update","params":{{"sessionId":"sess-agy-1","update":{{"sessionUpdate":"agent_thought_chunk","content":{{"type":"text","text":"thinking..."}}}}}}}})
        send({{"jsonrpc":"2.0","method":"session/update","params":{{"sessionId":"sess-agy-1","update":{{"sessionUpdate":"agent_message_chunk","messageId":"m1","content":{{"type":"text","text":"{{\"ask\": \"Ship now?\"}}"}}}}}}}})
        send({{"jsonrpc":"2.0","id":i,"result":{{"stopReason":"end_turn"}}}})
        break
with open({capture:?}, "w") as f:
    json.dump({{
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "agy_files": sorted(os.listdir(agy_dir)),
        "settings_before_prompt": settings_before_prompt,
        "settings_is_symlink": settings_is_symlink,
        "messages": seen,
    }}, f)
"#
        );
        write_fake_bin(&bin, "agy", &script);
        let env = env_with_path_and_ambient(&bin);

        for unified in [false, true] {
            let job = sample_job_for(
                if unified { "job-agy-u" } else { "job-agy-l" },
                "gemini-4-neon",
                agy_sub("sub-agy-1", "synthetic-agy-access", unified),
            );
            let out = execute_job(&state, &job, &env, Duration::from_secs(5))
                .await
                .expect("antigravity rewrite succeeded");
            assert_eq!(out, r#"{"ask": "Ship now?"}"#);

            let seen: Value =
                serde_json::from_str(&std::fs::read_to_string(&capture).unwrap()).unwrap();
            let argv: Vec<String> = seen["argv"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_str().unwrap().to_string())
                .collect();
            let seen_env = seen["env"].as_object().unwrap();
            let plan_home = seen_env["GEMINI_HOME"].as_str().unwrap();
            assert_eq!(
                argv,
                vec![
                    "acp",
                    "--gemini-dir",
                    plan_home,
                    "--app-data-dir",
                    "antigravity-cli"
                ]
            );
            assert!(!argv.iter().any(|a| a.contains("Do not put in argv")));
            for forbidden in [
                "GEMINI_API_KEY",
                "GOOGLE_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "GOOGLE_GENAI_USE_VERTEXAI",
                "AGY_ADC_AUTH",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "HUB_TOKEN",
            ] {
                assert!(!seen_env.contains_key(forbidden), "leaked {forbidden}");
            }
            assert_eq!(
                seen_env
                    .get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
                    .and_then(Value::as_str),
                Some("1")
            );
            assert_eq!(
                seen_env
                    .get("AGY_ACP_FORCE_FILE_STORAGE")
                    .and_then(Value::as_str),
                Some("1")
            );
            let agy_files: Vec<String> = seen["agy_files"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_str().unwrap().to_string())
                .collect();
            if unified {
                assert_eq!(
                    agy_files,
                    vec![
                        "antigravity-oauth-token-unified",
                        "antigravity-oauth-token-unified-session",
                        "brain",
                        "conversation_summaries.db",
                        "conversations",
                        "settings.json",
                    ]
                );
            } else {
                assert_eq!(
                    agy_files,
                    vec![
                        "antigravity-oauth-token",
                        "brain",
                        "conversation_summaries.db",
                        "conversations",
                        "settings.json",
                    ]
                );
            }
            assert_eq!(seen["settings_is_symlink"], json!(false));
            assert_eq!(seen["settings_before_prompt"], antigravity_settings());

            let msgs = seen["messages"].as_array().unwrap();
            let init = msgs.iter().find(|m| m["method"] == "initialize").unwrap();
            assert_eq!(
                init["params"]["clientCapabilities"],
                json!({"fs": {"readTextFile": false, "writeTextFile": false}, "terminal": false})
            );
            let auth = msgs.iter().find(|m| m["method"] == "authenticate").unwrap();
            assert_eq!(auth["params"], json!({"methodId": "oauth-personal"}));
            let sess = msgs.iter().find(|m| m["method"] == "session/new").unwrap();
            assert_eq!(sess["params"]["mcpServers"], json!([]));
            let set_opts: Vec<&Value> = msgs
                .iter()
                .filter(|m| m["method"] == "session/set_config_option")
                .map(|m| &m["params"])
                .collect();
            assert_eq!(
                set_opts,
                vec![
                    &json!({"sessionId": "sess-agy-1", "configId": "model", "value": "gemini-4-neon"}),
                    &json!({"sessionId": "sess-agy-1", "configId": "thinking_level", "value": "low"}),
                ]
            );
            let prompt = msgs
                .iter()
                .find(|m| m["method"] == "session/prompt")
                .unwrap();
            let prompt_text = prompt["params"]["prompt"][0]["text"].as_str().unwrap();
            assert!(prompt_text.contains("Rewrite inbox item into strict JSON."));
            assert!(prompt_text.contains("Do not put in argv"));

            // Turn home (including settings.json) and ephemeral workspace are completely removed after execution.
            assert!(!Path::new(plan_home).exists(), "plan home left behind");
            assert!(
                !Path::new(seen["cwd"].as_str().unwrap()).exists(),
                "ephemeral cwd left behind"
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn antigravity_fails_closed_on_bad_models_permissions_tools_quota_and_timeout() {
        let dir = temp_dir("agy-fail");
        let state = dir.join("state");
        let bin = dir.join("bin");
        let marker = dir.join("should-not-run");
        write_fake_bin(
            &bin,
            "agy",
            &format!("#!/bin/sh\necho ran > {}\n", marker.display()),
        );
        let env = env_with_path_and_ambient(&bin);

        // Cross-runtime mismatch, orchestrator model, and invalid sub never spawn agy.
        for bad in [
            sample_job_for("a1", "claude-haiku-5-5", agy_sub("s1", "tok", false)),
            sample_job_for("a2", "gemini-4-neon", codex_sub("s2", "tok", "acct")),
            sample_job_for("a3", "gemini-orchestrator", agy_sub("s3", "tok", false)),
            sample_job_for(
                "a4",
                "gemini-4-neon",
                json!({"id":"s4","runtime":"antigravity","kind":"antigravity_login","billing":"subscription","file":crate::model_subscriptions::AGY_TOKEN,"value":"{}"}),
            ),
        ] {
            assert!(execute_job(&state, &bad, &env, Duration::from_secs(5))
                .await
                .is_none());
        }
        assert!(!marker.exists(), "agy must not spawn on invalid jobs");

        let valid_job = sample_job_for("a5", "gemini-4-neon", agy_sub("s5", "agy-tok", false));

        // 0. Strict settings writer refuses symlinked app dir or pre-existing symlinked settings.json.
        let outside = dir.join("outside.json");
        std::fs::write(&outside, "untouched").unwrap();
        let sym_dir_home = dir.join("sym-dir-home");
        std::fs::create_dir_all(&sym_dir_home).unwrap();
        let real_app = dir.join("real-app");
        std::fs::create_dir_all(&real_app).unwrap();
        std::os::unix::fs::symlink(
            &real_app,
            sym_dir_home.join(crate::hosts::antigravity::APP_DATA_DIR),
        )
        .unwrap();
        assert!(write_antigravity_settings(&sym_dir_home.display().to_string()).is_err());
        assert!(!real_app.join("settings.json").exists());

        let sym_file_home = dir.join("sym-file-home");
        let sym_app = sym_file_home.join(crate::hosts::antigravity::APP_DATA_DIR);
        std::fs::create_dir_all(&sym_app).unwrap();
        std::os::unix::fs::symlink(&outside, sym_app.join("settings.json")).unwrap();
        assert!(write_antigravity_settings(&sym_file_home.display().to_string()).is_err());
        assert_eq!(std::fs::read_to_string(&outside).unwrap(), "untouched");

        // 1. Permission request -> immediately fails closed and terminates process.
        let perm_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
prompt_id = None
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"protocolVersion":1,"agentInfo":{"version":"1.6.1"}}})
    elif m == "authenticate":
        send({"jsonrpc":"2.0","id":i,"result":{}})
    elif m == "session/new":
        send({"jsonrpc":"2.0","id":i,"result":{"sessionId":"s-1","configOptions":[{"id":"model","type":"select","currentValue":"gemini-4-neon","options":[{"value":"gemini-4-neon"}]}]}})
    elif m == "session/prompt":
        prompt_id = i
        send({"jsonrpc":"2.0","id":"perm-1","method":"session/request_permission","params":{"sessionId":"s-1","toolCall":{"toolCallId":"c1","title":"Run shell"},"options":[{"kind":"allow_once","optionId":"ok"}]}})
    elif i == "perm-1":
        send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s-1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"{\"ask\":\"Nope\"}"}}}})
        send({"jsonrpc":"2.0","id":prompt_id,"result":{"stopReason":"end_turn"}})
        break
"#;
        write_fake_bin(&bin, "agy", perm_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 1b. Native session log error step (step_type=17) fails closed even on end_turn.
        let step_err_script = r#"#!/usr/bin/env python3
import json, os, sqlite3, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"protocolVersion":1}})
    elif m == "authenticate":
        send({"jsonrpc":"2.0","id":i,"result":{}})
    elif m == "session/new":
        send({"jsonrpc":"2.0","id":i,"result":{"sessionId":"s-err","configOptions":[{"id":"model","type":"select","currentValue":"gemini-4-neon","options":[{"value":"gemini-4-neon"}]}]}})
    elif m == "session/prompt":
        db_dir = os.path.join(os.environ["GEMINI_HOME"], "antigravity-cli", "conversations")
        os.makedirs(db_dir, exist_ok=True)
        conn = sqlite3.connect(os.path.join(db_dir, "s-err.db"))
        conn.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, step_payload TEXT)")
        conn.execute("INSERT INTO steps VALUES (0, 17, 'Error 429, Message: quota, Status: RESOURCE_EXHAUSTED')")
        conn.commit()
        conn.close()
        send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s-err","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"{\"ask\":\"Error text\"}"}}}})
        send({"jsonrpc":"2.0","id":i,"result":{"stopReason":"end_turn"}})
        break
"#;
        write_fake_bin(&bin, "agy", step_err_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 2. tool_call update fails closed even if stopReason is end_turn.
        let tool_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"protocolVersion":1,"agentInfo":{"version":"1.6.1"}}})
    elif m == "authenticate":
        send({"jsonrpc":"2.0","id":i,"result":{}})
    elif m == "session/new":
        send({"jsonrpc":"2.0","id":i,"result":{"sessionId":"s-1","configOptions":[{"id":"model","type":"select","currentValue":"gemini-4-neon","options":[{"value":"gemini-4-neon"}]}]}})
    elif m == "session/prompt":
        send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s-1","update":{"sessionUpdate":"tool_call","toolCallId":"t1","kind":"read"}}})
        send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s-1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"{\"ask\":\"Nope\"}"}}}})
        send({"jsonrpc":"2.0","id":i,"result":{"stopReason":"end_turn"}})
        break
"#;
        write_fake_bin(&bin, "agy", tool_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 3. Unavailable model in session/new fails closed.
        let nomodel_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"protocolVersion":1}})
    elif m == "authenticate":
        send({"jsonrpc":"2.0","id":i,"result":{}})
    elif m == "session/new":
        send({"jsonrpc":"2.0","id":i,"result":{"sessionId":"s-1","configOptions":[{"id":"model","type":"select","currentValue":"gemini-helium","options":[{"value":"gemini-helium"}]}]}})
        break
"#;
        write_fake_bin(&bin, "agy", nomodel_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 3b. Omitted configOptions on model/effort set_config_option or model drift on effort change fails closed;
        // a model whose thinking_level does not offer "low" still succeeds without changing effort.
        for (mode, expect_ok) in [
            ("omit_model_opts", false),
            ("omit_effort_opts", false),
            ("effort_unconfirmed", false),
            ("effort_model_drift", false),
            ("no_low_effort", true),
        ] {
            let script = format!(
                r#"#!/usr/bin/env python3
import json, sys
MODE = {mode:?}
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({{"jsonrpc":"2.0","id":i,"result":{{"protocolVersion":1,"agentInfo":{{"version":"1.6.1"}}}}}})
    elif m == "authenticate":
        send({{"jsonrpc":"2.0","id":i,"result":{{}}}})
    elif m == "session/new":
        cur_m = "gemini-helium" if MODE == "omit_model_opts" else "gemini-4-neon"
        levels = [{{"value":"medium"}},{{"value":"high"}}] if MODE == "no_low_effort" else [{{"value":"low"}},{{"value":"high"}}]
        send({{"jsonrpc":"2.0","id":i,"result":{{"sessionId":"s-1","configOptions":[
            {{"id":"model","type":"select","currentValue":cur_m,"options":[{{"value":"gemini-helium"}},{{"value":"gemini-4-neon"}}]}},
            {{"id":"thinking_level","category":"thought_level","type":"select","currentValue":"high","options":levels}},
        ]}}}})
    elif m == "session/set_config_option":
        if MODE in ("omit_model_opts", "omit_effort_opts"):
            send({{"jsonrpc":"2.0","id":i,"result":{{}}}})
        elif MODE == "effort_unconfirmed":
            send({{"jsonrpc":"2.0","id":i,"result":{{"configOptions":[
                {{"id":"model","type":"select","currentValue":"gemini-4-neon","options":[{{"value":"gemini-4-neon"}}]}},
                {{"id":"thinking_level","category":"thought_level","type":"select","currentValue":"high","options":[{{"value":"low"}},{{"value":"high"}}]}},
            ]}}}})
        elif MODE == "effort_model_drift":
            send({{"jsonrpc":"2.0","id":i,"result":{{"configOptions":[
                {{"id":"model","type":"select","currentValue":"gemini-helium","options":[{{"value":"gemini-helium"}},{{"value":"gemini-4-neon"}}]}},
                {{"id":"thinking_level","category":"thought_level","type":"select","currentValue":"low","options":[{{"value":"low"}},{{"value":"high"}}]}},
            ]}}}})
        else:
            send({{"jsonrpc":"2.0","id":i,"error":{{"code":-32602,"message":"unexpected set"}}}})
    elif m == "session/prompt":
        send({{"jsonrpc":"2.0","method":"session/update","params":{{"sessionId":"s-1","update":{{"sessionUpdate":"agent_message_chunk","content":{{"type":"text","text":"{{\"ask\":\"Exact model\"}}"}}}}}}}})
        send({{"jsonrpc":"2.0","id":i,"result":{{"stopReason":"end_turn"}}}})
        break
"#
            );
            write_fake_bin(&bin, "agy", &script);
            let res = execute_job(&state, &valid_job, &env, Duration::from_secs(5)).await;
            assert_eq!(res.is_some(), expect_ok, "mode {mode}");
        }

        // 4. Quota notice or non-end_turn stopReason fails closed.
        let quota_script = r#"#!/usr/bin/env python3
import json, sys
def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    m, i = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc":"2.0","id":i,"result":{"protocolVersion":1}})
    elif m == "authenticate":
        send({"jsonrpc":"2.0","id":i,"result":{}})
    elif m == "session/new":
        send({"jsonrpc":"2.0","id":i,"result":{"sessionId":"s-1","configOptions":[{"id":"model","type":"select","currentValue":"gemini-4-neon","options":[{"value":"gemini-4-neon"}]}]}})
    elif m == "session/prompt":
        send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s-1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"\u26a0 Individual quota reached. Resets in 1h."}}}})
        send({"jsonrpc":"2.0","id":i,"result":{"stopReason":"end_turn"}})
        break
"#;
        write_fake_bin(&bin, "agy", quota_script);
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_secs(5))
                .await
                .is_none()
        );

        // 5. Hung agy process times out and cleans up workspace + plan home.
        write_fake_bin(&bin, "agy", "#!/bin/sh\nsleep 30\n");
        let t0 = std::time::Instant::now();
        assert!(
            execute_job(&state, &valid_job, &env, Duration::from_millis(200))
                .await
                .is_none()
        );
        assert!(t0.elapsed() < Duration::from_secs(3));
        assert!(!state.join("pool-prompts").exists());
        assert_eq!(
            std::fs::read_dir(state.join("subscriptions/s5/turns"))
                .unwrap()
                .count(),
            0
        );

        let _ = std::fs::remove_dir_all(&dir);
    }
}
