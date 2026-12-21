//! Opt-in Inbox rewrites run on an authorized computer through the official Claude Code CLI.
//!
//! When the server's first `runner-claude-logins` poll answer includes `"inbox_rewrites": true`, this runner spawns at
//! most one background worker (never blocking the relay loop and skipped while stopping) that drains serial jobs
//! (`runner-inbox-rewrites/claim` -> `runner-inbox-rewrites/complete`) until the queue is empty, an error occurs, the
//! runner is stopping, `DRAIN_BUDGET` elapses between claims, or `MAX_JOBS` is reached. A wake arriving while the
//! worker is busy queues one fresh serial drain without concurrency. Each job runs in a fresh ephemeral home, config
//! directory, and empty working directory with strictly its delivered Claude subscription (`claude_token` or
//! `claude_login`) bound and cleaned up through `model_subscriptions`, with no ambient credentials, no tools, no MCP
//! servers, no settings, no hooks, no session persistence, and `source` delivered over stdin only.
//!
//! Never logs tokens, prompts, source content, or CLI output.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::watch;

use crate::env::Env;
use crate::model_subscriptions::Delivered;
use crate::runner::Runner;

const MAX_JOBS: usize = 24;
const DRAIN_BUDGET: Duration = Duration::from_secs(80);
const EXEC_TIMEOUT: Duration = Duration::from_secs(25);
const MAX_RESULT_BYTES: usize = 4096;
const MAX_STDOUT_BYTES: usize = 256 * 1024;
const MAX_SYSTEM_BYTES: usize = 64 * 1024;
const MAX_SOURCE_BYTES: usize = 256 * 1024;

/// Process environment keys safe to pass into an isolated Claude print invocation (plus `LC_*`).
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

/// Whether an inbox rewrite drain is running on this computer.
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
    for claimed in 0..max_jobs {
        if runner.closing_work() {
            break;
        }
        if claimed > 0 && started.elapsed() >= budget {
            break;
        }
        let answer = match runner
            .client
            .post("runner-inbox-rewrites/claim", &json!({}), None)
            .await
        {
            Ok(a) => {
                runner.events.note_hub_up();
                a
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
        match runner
            .client
            .post("runner-inbox-rewrites/complete", &body, None)
            .await
        {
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

struct Job {
    model: String,
    system: String,
    source: String,
    kind: &'static str,
    subscription: Value,
}

fn valid_model(model: &str) -> bool {
    model.starts_with("claude-")
        && model.len() <= 128
        && model
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
}

fn empty_or_absent(v: Option<&Value>) -> bool {
    v.is_none_or(|v| v.is_null() || v.as_str() == Some(""))
}

fn validated_subscription(sub: &Value) -> Option<(&'static str, Value)> {
    if !sub.is_object() || sub.get("runtime").and_then(Value::as_str) != Some("claude") {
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
    match sub.get("kind").and_then(Value::as_str)? {
        "claude_token" => {
            if sub.get("env").and_then(Value::as_str) != Some("CLAUDE_CODE_OAUTH_TOKEN")
                || !empty_or_absent(sub.get("file"))
                || !empty_or_absent(sub.get("home_env"))
            {
                return None;
            }
            let value = sub.get("value").and_then(Value::as_str)?;
            if value.is_empty()
                || value.contains('\0')
                || value.contains('\n')
                || value.contains('\r')
            {
                return None;
            }
            Some(("claude_token", sub.clone()))
        }
        "claude_login" => {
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
            if access.is_empty() || !oauth.get("refreshToken").is_none_or(Value::is_null) {
                return None;
            }
            Some(("claude_login", sub.clone()))
        }
        _ => None,
    }
}

fn parse_job(job: &Value) -> Option<Job> {
    let model = job.get("model").and_then(Value::as_str)?;
    if !valid_model(model) {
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
    let (kind, subscription) = validated_subscription(job.get("subscription")?)?;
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
    fn create(state_dir: &Path) -> Option<Self> {
        let base = crate::isolation::bot_state(state_dir);
        crate::isolation::mkdir(&base, 0o700).ok()?;
        let parent = base.join("inbox-rewrites");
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
        crate::model_subscriptions::write_private(
            &ws.config.join(".claude.json"),
            "{\"hasCompletedOnboarding\":true}",
        )
        .ok()?;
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

fn isolated_env(base_env: &Env, ws: &EphemeralWorkspace) -> Env {
    let mut env: Env = base_env
        .iter()
        .filter(|(k, _)| {
            (SAFE_ENV_KEYS.contains(&k.as_str()) || k.starts_with("LC_"))
                && !crate::env::competing_claude_env(k)
        })
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    for key in crate::harness_tools::api_key_env("claude") {
        env.remove(&key);
    }
    env.insert("HOME".into(), ws.home.display().to_string());
    env.insert("USERPROFILE".into(), ws.home.display().to_string());
    env.insert("TMPDIR".into(), ws.tmp.display().to_string());
    env.insert(
        "XDG_CONFIG_HOME".into(),
        ws.xdg_config.display().to_string(),
    );
    env.insert("XDG_CACHE_HOME".into(), ws.xdg_cache.display().to_string());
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

fn verify_bound_env(kind: &str, env: &Env, ws: &EphemeralWorkspace) -> bool {
    if env.contains_key("ANTHROPIC_API_KEY")
        || env.contains_key("ANTHROPIC_AUTH_TOKEN")
        || env.contains_key("ANTHROPIC_BASE_URL")
    {
        return false;
    }
    match kind {
        "claude_token" => {
            env.get("CLAUDE_CODE_OAUTH_TOKEN")
                .is_some_and(|v| !v.is_empty())
                && env.get("CLAUDE_CONFIG_DIR") == Some(&ws.config.display().to_string())
        }
        "claude_login" => {
            !env.contains_key("CLAUDE_CODE_OAUTH_TOKEN")
                && env
                    .get("CLAUDE_CONFIG_DIR")
                    .is_some_and(|dir| crate::model_subscriptions::is_config_home(dir))
        }
        _ => false,
    }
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
    let result = v.get("result").and_then(Value::as_str)?;
    if result.trim().is_empty() || result.len() > MAX_RESULT_BYTES {
        return None;
    }
    Some(result.to_string())
}

async fn execute_job(
    state_dir: &Path,
    raw_job: &Value,
    base_env: &Env,
    timeout: Duration,
) -> Option<String> {
    let job = parse_job(raw_job)?;
    let ws = EphemeralWorkspace::create(state_dir)?;
    let mut env = isolated_env(base_env, &ws);
    let path = env.get("PATH").map(String::as_str).unwrap_or_default();
    let exe = crate::env::which(&crate::harness_tools::executable_for("claude"), path)?;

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
        || delivered[0].runtime != "claude"
        || delivered[0].kind != job.kind
        || delivered[0].billing != "subscription"
    {
        return None;
    }
    let mut sub_guard = SubscriptionGuard(delivered);
    let start_secrets =
        crate::model_subscriptions::start(&mut sub_guard.0, "claude", &mut env).ok()?;
    for secret in &start_secrets {
        crate::redact::hide_everywhere(secret, false);
    }
    if !verify_bound_env(job.kind, &env, &ws) {
        return None;
    }

    let settings = flag_settings();
    let out = run_cli(&exe, &ws.work, &env, &job, &settings, timeout).await;
    drop(sub_guard);
    drop(ws);
    out.and_then(|bytes| parse_cli_result(&bytes))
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
    cmd.args([
        "-p",
        "--output-format",
        "json",
        "--model",
        &job.model,
        "--system-prompt",
        &job.system,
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
    ])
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
    use std::os::unix::fs::PermissionsExt;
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

    fn write_fake_claude(bin_dir: &Path, script: &str) -> PathBuf {
        std::fs::create_dir_all(bin_dir).unwrap();
        let exe = bin_dir.join("claude");
        std::fs::write(&exe, script).unwrap();
        std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
        exe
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
        assert!(!state.join("inbox-rewrites").exists());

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
        assert!(!state.join("inbox-rewrites").exists());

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
        assert!(!state.join("inbox-rewrites").exists());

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
            "/api/v2/runner-inbox-rewrites/claim" => {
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
            "/api/v2/runner-inbox-rewrites/complete" => {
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
            "/api/v2/runner-inbox-rewrites/claim" => {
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
            "/api/v2/runner-inbox-rewrites/complete" => {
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
                "/api/v2/runner-inbox-rewrites/claim" => {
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
                "/api/v2/runner-inbox-rewrites/complete" => {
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
            "/api/v2/runner-inbox-rewrites/claim" => {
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

        // Absent, false, and non-boolean values are ignored.
        for reply in [
            json!({"tokens": []}),
            json!({"tokens": [], "inbox_rewrites": false}),
            json!({"tokens": [], "inbox_rewrites": "true"}),
        ] {
            *mode.lock().unwrap() = reply;
            logins.poll(&runner, true).await.unwrap();
            tokio::task::yield_now().await;
            assert_eq!(*claims.lock().unwrap(), 0);
        }

        // Boolean true triggers background drain without blocking Logins::poll.
        *mode.lock().unwrap() = json!({"tokens": [], "inbox_rewrites": true});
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

        drop(server);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
