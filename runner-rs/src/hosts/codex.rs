//! The Codex host: one `codex app-server` process over stdio, newline-delimited
//! JSON-RPC 2.0. The bot's environment is both the process's own and, through `shell_environment_policy`,
//! what each thread's shell commands see; the operator's own MCP servers are stubbed so they start nothing.
//!
//! A thread's app-server may be kept between its turns (crate::keeper, T3 Code's Codex adapter, one process per
//! thread here, since a bot's environment, folder and plan are its own): its next turn is the next `turn/start` on the
//! live thread, with no `thread/resume`. It reads HUB_TOKEN from a token file of its own (crate::warm), blanked while it
//! is kept. The turn's settings decide whether it will do (`take_kept`): a process started any other way (`fingerprint`)
//! or signed in otherwise (`signed_in`) starts the turn cold, as does one that has exited (`Kept::alive`); one that
//! dies after its turn took it is that turn's crash. What it says while kept goes nowhere; its tool calls and subagents
//! still running hold it (crate::keeper::MAX_PIN), each until it ends itself, except a command Codex never ended whose
//! terminal is gone at its turn's end (`settle_commands`). A goal turn Codex starts by itself while it is kept is
//! paused and interrupted (`stop_unrun_goal_turn`). What a turn wrote on its stderr is sent before the process is
//! kept (`release`), and the next turn starts its own page (`take_kept`). A line an earlier turn's work writes or ends
//! only later still lands in a later turn's diagnostics, the same thread and bot's, and is scrubbed of every secret
//! lent to the process while it lives (run_diagnostics::Stderr::lend).

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Map, Value};
use tokio::io::AsyncWriteExt;
use tokio::process::ChildStdin;
use tokio::sync::oneshot;

use super::{
    command_program, event, failed, hub_mcp_server, is_limit, shell_outside_actions,
    shell_reads_only, tool_summary, Events, HostError, Settings,
};
use crate::env::Env;
use crate::keeper::{Held, Inputs, Keeper, Session};
use crate::redact::Redactor;
use crate::turn_sweep::{self, MARK_ENV};
use crate::util::{diagnostic, log, py_dumps, text_of};

const REQUEST_TIMEOUT: u64 = 120;
/// Codex silently truncates an additionalContext value over 1,000 tokens, counted as UTF-8 bytes / 4 (T3 Code,
/// CodexDeveloperInstructions.ts).
pub(crate) const CONTEXT_VALUE_MAX_BYTES: usize = 4_000;
const START_TIMEOUT: u64 = 60;
/// The app server, unloading a thread as soon as it has no subscriber rather than after its default delay (T3 Code's
/// codexLaunchArgs.ts): Tico runs one thread per process, so nothing else is ever waiting to resume it there.
const LAUNCH_ARGS: [&str; 3] = ["app-server", "-c", "thread_unload_delay_secs=0"];
/// How long a compaction may take (it summarises the whole transcript with the model).
const COMPACT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(540);
/// How long the turn-end read of a thread's background terminals may take (`settle_commands`, T3 Code's 10 seconds).
const SETTLE_TIMEOUT: u64 = 10;
/// How long a goal's pause may take before its unattended turn is interrupted anyway (`stop_unrun_goal_turn`).
const GOAL_PAUSE_TIMEOUT: u64 = if cfg!(test) { 1 } else { 5 };
/// How long a run of Codex retry notices may go on, from its first, before the turn is failed (T3 Code
/// PROVIDER_RETRY_BUDGET_MS): Codex can reconnect for ever, and nothing else would end the turn before the runner's
/// own time limit.
const RETRY_BUDGET: Duration = Duration::from_secs(600);
const ENV_SKIP: &[&str] = &[
    "PWD",
    "OLDPWD",
    "SHLVL",
    "_",
    "TMPDIR",
    "XPC_SERVICE_NAME",
    "XPC_FLAGS",
    "__CF_USER_TEXT_ENCODING",
    "TERM_SESSION_ID",
    "SSH_AUTH_SOCK",
];
const ENV_MAX_VALUE: usize = 32768;
const NOOP_COMMAND: &str = "/usr/bin/true";
/// Thread items that are not tool calls. Any other item type, including one added later, is reported as a tool,
/// because an unreported call would let a stopped run look safe to repeat.
const NOT_TOOLS: &[&str] = &[
    "userMessage",
    "hookPrompt",
    "agentMessage",
    "plan",
    "reasoning",
    "subAgentActivity",
    "enteredReviewMode",
    "exitedReviewMode",
    "contextCompaction",
    "sleep",
];

/// A tool item's name and what it acts on: the files it changes or the program it runs, never its arguments.
fn tool_of(item: &Value) -> (String, String) {
    let kind = item["type"].as_str().unwrap_or_default();
    let named = |key: &str| {
        item[key]
            .as_str()
            .filter(|t| !t.is_empty())
            .unwrap_or(kind)
            .to_string()
    };
    match kind {
        "commandExecution" => (
            "shell".into(),
            command_program(item["command"].as_str().unwrap_or_default()),
        ),
        "fileChange" => {
            let paths: Vec<&str> = item["changes"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|c| c["path"].as_str())
                .collect();
            (
                "apply_patch".into(),
                tool_summary(&json!({"path": paths.join(" ")})),
            )
        }
        "mcpToolCall" => (
            format!(
                "mcp__{}__{}",
                text_of(&item["server"]),
                text_of(&item["tool"])
            ),
            String::new(),
        ),
        "dynamicToolCall" | "collabAgentToolCall" => (named("tool"), String::new()),
        // An output with no call item of its own still means a call ran.
        "functionCallOutput" => match item["namespace"].as_str().filter(|n| !n.is_empty()) {
            Some(ns) => (format!("{ns}__{}", named("name")), String::new()),
            None => (named("name"), String::new()),
        },
        "webSearch" => ("web_search".into(), String::new()),
        "imageView" => (
            "view_image".into(),
            tool_summary(&json!({"path": item["path"]})),
        ),
        _ => (kind.to_string(), String::new()),
    }
}

/// A failed tool item's command (its paths or its input when it has none) and what it printed or the error it ended with, for the
/// run's capture (crate::run_diagnostics::failed_tool): `commandExecution`'s `command` and `aggregatedOutput`, an MCP
/// or dynamic call's arguments and its error, result or content items, a function call's output.
fn failed_detail(item: &Value) -> (String, String) {
    let command = match (&item["command"], tool_of(item).1) {
        (Value::String(c), _) => c.clone(),
        (_, summary) if !summary.is_empty() => summary, // a file change's paths, never its diff
        _ => ["arguments", "input"]
            .iter()
            .map(|k| &item[*k])
            .find(|v| !v.is_null())
            .map(|v| match v {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            })
            .unwrap_or_default(),
    };
    let output = [
        "aggregatedOutput",
        "error",
        "output",
        "result",
        "contentItems",
    ]
    .iter()
    .map(|k| printed(&item[*k]))
    .find(|t| !t.trim().is_empty())
    .unwrap_or_default();
    (command, output)
}

/// The text a tool result carries: a string, `message`/`text` fields, or the texts of a content list.
fn printed(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Array(items) => items
            .iter()
            .map(printed)
            .filter(|t| !t.is_empty())
            .collect::<Vec<_>>()
            .join("\n"),
        Value::Object(map) => ["message", "text", "content"]
            .iter()
            .filter_map(|k| map.get(*k))
            .map(printed)
            .find(|t| !t.is_empty())
            .unwrap_or_else(|| v.to_string()),
        Value::Null => String::new(),
        other => other.to_string(),
    }
}

/// The app server's extra skill roots for a turn: its staged company skills folder's `<name>/SKILL.md` folder
/// (crate::company_skills::skills_root), a folder of the runner's own state. Never a folder under CODEX_HOME, which
/// may be the operator's own.
pub fn skill_roots(settings: &Settings) -> Vec<String> {
    settings
        .company_skills
        .iter()
        .map(|dir| {
            crate::company_skills::skills_root(std::path::Path::new(dir))
                .display()
                .to_string()
        })
        .collect()
}

/// The `set` table for `shell_environment_policy`: the bot's environment, trimmed.
pub fn env_for_config(env: &Env) -> Map<String, Value> {
    env.iter()
        .filter(|(k, v)| {
            !ENV_SKIP.contains(&k.as_str()) && v.len() <= ENV_MAX_VALUE && !v.contains('\0')
        })
        .map(|(k, v)| (k.clone(), json!(v)))
        .collect()
}

/// A `mcp_servers` override that stops every server in the operator's config.toml from starting.
pub fn mcp_disable_config(codex_home: Option<&str>) -> Map<String, Value> {
    let home = codex_home
        .map(String::from)
        .or_else(|| std::env::var("CODEX_HOME").ok().filter(|h| !h.is_empty()))
        .unwrap_or_else(|| format!("{}/.codex", std::env::var("HOME").unwrap_or_default()));
    let Ok(text) = std::fs::read_to_string(format!("{home}/config.toml")) else {
        return Map::new();
    };
    let Ok(doc) = text.parse::<toml::Table>() else {
        return Map::new();
    };
    let mut out = Map::new();
    if let Some(toml::Value::Table(servers)) = doc.get("mcp_servers") {
        for (name, s) in servers {
            let Some(s) = s.as_table() else { continue };
            let has_command = match s.get("command") {
                Some(toml::Value::String(c)) => !c.is_empty(),
                Some(toml::Value::Array(a)) => !a.is_empty(),
                Some(toml::Value::Boolean(b)) => *b,
                Some(_) => true,
                None => false,
            };
            out.insert(
                name.clone(),
                if has_command {
                    json!({"command": NOOP_COMMAND, "args": [], "enabled": false})
                } else if let Some(url) = s.get("url").and_then(toml::Value::as_str) {
                    // A plan home may have no underlying table to merge with.
                    json!({"url": url, "enabled": false})
                } else {
                    json!({"enabled": false})
                },
            );
        }
    }
    if out.is_empty() {
        Map::new()
    } else {
        let mut m = Map::new();
        m.insert("mcp_servers".into(), Value::Object(out));
        m
    }
}

type Reply = Result<Value, Value>;

struct PlanLogin {
    params: Value,
    cwd: PathBuf,
    config: Vec<String>,
    provider: &'static str,
    /// A plan whose access token alone was handed here (no exit tunnel): Codex's request for a new one is answered
    /// with the newest the server has handed for it (crate::codex_plans), and the access token it holds now.
    renews: Option<(String, crate::codex_plans::Hold, Mutex<String>)>,
}

impl PlanLogin {
    /// What a process signs in with when it starts: the access token held now, which a renewal moved on
    /// (`CodexHost::renew`), so a restarted process never starts on the one Codex was refused with.
    fn login_params(&self) -> Value {
        let mut params = self.params.clone();
        if let Some((_, _, held)) = &self.renews {
            params["accessToken"] = json!(*held.lock().unwrap());
        }
        params
    }
}

/// How long Codex's request for a new plan token waits for the plan poll: Codex gives up after ten seconds.
const RENEW_WAIT: Duration = Duration::from_secs(8);

/// SIGTERM, then SIGKILL this long after, for an app-server that is stopped with its token blanked.
const STOP_GRACE: Duration = Duration::from_secs(5);

pub(crate) fn external_login(token: &Value, account: &Value) -> Value {
    json!({"type": "chatgptAuthTokens", "accessToken": token, "chatgptAccountId": account})
}

fn plan_config(provider: &str, route: Option<&str>, cwd: &std::path::Path) -> Vec<String> {
    let checkout = json!(cwd.display().to_string());
    let base_url = route.unwrap_or("https://chatgpt.com");
    let chat = json!(format!("{base_url}/backend-api"));
    let mut config = vec![
        format!("model_provider={}", json!(provider)),
        format!("chatgpt_base_url={chat}"),
        r#"cli_auth_credentials_store="ephemeral""#.into(),
        format!(r#"projects={{ {checkout}={{ trust_level="untrusted" }} }}"#),
    ];
    let Some(url) = route else { return config };
    let api = json!(format!("{url}/backend-api/codex"));
    config.extend([
        format!(
            r#"model_providers={{ tico_exit={{ name="Tico exit", base_url={api}, wire_api="responses", requires_openai_auth=true, supports_websockets=false, request_max_retries=0, stream_max_retries=0 }} }}"#
        ),
        "features.plugins=false".into(),
        "features.remote_plugin=false".into(),
        "features.apps=false".into(),
        "features.remote_control=false".into(),
        "features.enable_request_compression=false".into(),
        "features.respect_system_proxy=false".into(),
        "features.system_proxy_fallback=false".into(),
        "features.unbounded_connection_retries=false".into(),
        "analytics.enabled=false".into(),
        "check_for_update_on_startup=false".into(),
    ]);
    config
}

struct Shared {
    plan: Option<PlanLogin>,
    allocation: super::Allocation,
    /// The attempt's events; none while the keeper holds the process between turns (`Kept::park`).
    tx: Mutex<Option<Events>>,
    env: Env,
    base_config: Map<String, Value>,
    /// The keeper that may hold this process between its thread's turns (`with_keeper`), and the token file it reads
    /// HUB_TOKEN from (crate::warm); a stop gives it STOP_GRACE once the file is blanked.
    keeper: Option<Arc<Keeper>>,
    lease: Option<crate::warm::LeaseToken>,
    /// What this turn starts the process with (`fingerprint`), once the turn's settings are known (`take_kept`).
    key: Mutex<Option<Inputs>>,
    /// This attempt went on in a kept process (Host::warm), and the scope that process was launched in.
    warm: AtomicBool,
    unit: Mutex<Option<String>>,
    /// Tool calls and subagents started and not yet ended, by item: background work that keeps a kept process past
    /// crate::keeper::IDLE (`Session::background`). Each goes only on its own end.
    running: Arc<Mutex<HashSet<String>>>,
    /// Command items started and not yet ended, by item (`settle_commands`).
    commands: Mutex<HashMap<String, Command>>,
    /// Each thread's goal status as Codex last said it (`thread/goal/updated`), for a turn no run is behind.
    goals: Mutex<HashMap<String, String>>,
    /// The keeper holds the process between turns (`Kept::park`) until a turn takes it (`take_kept`): a turn that
    /// starts meanwhile has no run to receive it.
    parked: AtomicBool,
    /// Goal pauses `stop_unrun_goal_turn` has sent and not yet seen end, which a takeover waits for (`take_kept`).
    pausing: Arc<tokio::sync::watch::Sender<usize>>,
    /// The last `turn/interrupt` was answered, so the turn it stopped is ending in the app server.
    interrupted: AtomicBool,
    /// True once the process has exited (and been waited for).
    ended: tokio::sync::watch::Sender<bool>,
    /// A plan's home made for one turn that this process was started on, held from when the keeper first takes it until
    /// it has stopped (`release`, `finish_turn`).
    home: Mutex<Option<crate::model_subscriptions::KeptHome>>,
    /// The turn's own token is in this process's config (a bot's MCP server header names HUB_TOKEN): never kept.
    holds_token: AtomicBool,
    /// A `turn/start` went out to the process, so the turn may have begun there even with no answer.
    turn_sent: AtomicBool,
    /// The process's stderr tail, which a kept process starts afresh for each turn it goes on with (`take_kept`).
    stderr: Mutex<Option<crate::run_diagnostics::Stderr>>,
    stdin: tokio::sync::Mutex<Option<ChildStdin>>,
    pending: Mutex<HashMap<i64, oneshot::Sender<Reply>>>,
    next_id: AtomicI64,
    alive: AtomicBool,
    child: Mutex<Option<(super::Stopper, Arc<AtomicBool>)>>,
    /// The process has exited, set as soon as it is reaped, before its output has drained (`exited`).
    exited: Mutex<Arc<AtomicBool>>,
    /// A `/compact` went to the process (`start_command`): answered when Codex took it, not when it ended, so the
    /// process is not kept (`release`).
    asked_compact: AtomicBool,
    /// Confirms a successful wait even if the caller that started the stop was cancelled.
    reaped: Mutex<Option<tokio::sync::watch::Receiver<bool>>>,
    /// The current app-server, swept before replacing it or ending the attempt.
    sweep: Mutex<Option<turn_sweep::Turn>>,
    sweep_redactor: Mutex<Option<Arc<Redactor>>>,
    sweep_reports: Mutex<Vec<Value>>,
    /// Its process, written down until it is swept.
    written_down: Mutex<Option<turn_sweep::Running>>,
    active_turn: Mutex<HashMap<String, String>>,
    done_turns: Mutex<HashSet<String>>,
    /// Turns failed by `retry_stalled` whose `turn/completed` has not yet arrived from Codex: still active on the
    /// process so `turn_running` keeps refusing to park/hand off the host until Codex actually ends the turn.
    stalled_turns: Mutex<HashSet<String>>,
    token_seen: Mutex<HashMap<String, [i64; 3]>>,
    /// A subagent's thread to the thread that started it and the turn it started in, set once when first seen: its tool
    /// calls are reported on that turn, whichever turn of the parent's runs when they come.
    children: Mutex<HashMap<String, (String, Option<String>)>>,
    /// Tool events already sent, by item id and status: a start or end is reported once.
    tools_sent: Mutex<HashSet<String>>,
    /// Threads the app server has started a turn on, so they are written to its rollout: a `thread/start` answer
    /// alone lives only in this app-server process, and a resume of it after the process is gone finds nothing.
    confirmed: Mutex<HashSet<String>>,
    /// The ids `steer` sent as clientUserMessageId that Codex has recorded, each as a userMessage item with that
    /// `clientId`: only that proves a steer was read, since a Stop can drop one Codex already answered (`steer_read`).
    steers_read: Mutex<HashSet<String>>,
    capture: Mutex<Option<Arc<crate::capture::Capture>>>,
    /// Threads being compacted before a turn (`compact`): None until the app server says how it ended.
    compacting: Mutex<HashMap<String, Option<Result<(), String>>>>,
    compacted: tokio::sync::Notify,
    /// The extra skill roots this app server was last given (`set_skill_roots`); empty is Codex's own default.
    skill_roots: Mutex<Vec<String>>,
    /// The plan's rate-limit snapshot so far: `account/rateLimits/updated` is partial (codex_limits::merge).
    rate_limits: Mutex<Option<Value>>,
    /// The snapshot as last delivered in this turn: a parked host drops its events (`Kept::park`), so what changed is
    /// measured from what was sent, not from what came in; cleared at each turn's start.
    rate_limits_sent: Mutex<Option<Value>>,
    /// The releases codex.toml lists as broken, refused when the app server says its version (`start`).
    compat: crate::cli_compat::Compat,
    /// The folder and model of the thread this attempt started or resumed, which each `turn/start` names again.
    turn_fields: Mutex<(String, Option<String>)>,
    /// Turns Codex is retrying (`error` with `willRetry`), by turn: the run of notices that began with the first one.
    /// Model output ends it; one still going `RETRY_BUDGET` after its first notice fails the turn (`retry_stalled`).
    retrying: Mutex<HashMap<String, Retrying>>,
    retry_runs: AtomicI64,
    /// This app server keeps turn/start's additionalContext through a compaction (Codex 0.171 on, read from
    /// `initialize`'s userAgent), so it is given the standing lines there (`instructions`).
    keeps_context: AtomicBool,
    /// Each thread's standing lines as additionalContext entries (`instructions`), sent with each of its turns: Codex
    /// adds an entry again only when its value changed.
    context: Mutex<HashMap<String, Map<String, Value>>>,
}

/// A run of retry notices on one turn: which run it is, its thread, and the last notice's error and text, read as
/// the turn's end only if the run stalls (`retry_stalled`).
struct Retrying {
    run: i64,
    thread: String,
    err: Value,
    text: String,
}

/// A command item still running: the thread and turn it is in, as Codex names them, its background terminal's process
/// once Codex sends one, and its command line.
struct Command {
    thread: String,
    turn: String,
    process: Option<String>,
    line: String,
}

#[derive(Clone)]
pub struct CodexHost(Arc<Shared>);

impl CodexHost {
    /// A host for a subscription profile: the servers silenced are the ones in that profile's config.toml.
    pub fn on_home(env: Env, tx: Events, codex_home: Option<&str>) -> CodexHost {
        CodexHost(Arc::new(Shared {
            plan: None,
            allocation: super::Allocation::default(),
            tx: Mutex::new(Some(tx)),
            env,
            base_config: mcp_disable_config(codex_home),
            keeper: None,
            lease: None,
            key: Mutex::new(None),
            warm: AtomicBool::new(false),
            unit: Mutex::new(None),
            running: Arc::default(),
            commands: Mutex::new(HashMap::new()),
            goals: Mutex::new(HashMap::new()),
            parked: AtomicBool::new(false),
            pausing: Arc::new(tokio::sync::watch::channel(0).0),
            interrupted: AtomicBool::new(false),
            ended: tokio::sync::watch::channel(false).0,
            home: Mutex::new(None),
            holds_token: AtomicBool::new(false),
            turn_sent: AtomicBool::new(false),
            stderr: Mutex::new(None),
            stdin: tokio::sync::Mutex::new(None),
            pending: Mutex::new(HashMap::new()),
            next_id: AtomicI64::new(0),
            alive: AtomicBool::new(false),
            child: Mutex::new(None),
            exited: Mutex::new(Arc::new(AtomicBool::new(false))),
            asked_compact: AtomicBool::new(false),
            reaped: Mutex::new(None),
            sweep: Mutex::new(None),
            sweep_redactor: Mutex::new(None),
            sweep_reports: Mutex::new(Vec::new()),
            written_down: Mutex::new(None),
            active_turn: Mutex::new(HashMap::new()),
            done_turns: Mutex::new(HashSet::new()),
            stalled_turns: Mutex::new(HashSet::new()),
            token_seen: Mutex::new(HashMap::new()),
            children: Mutex::new(HashMap::new()),
            tools_sent: Mutex::new(HashSet::new()),
            confirmed: Mutex::new(HashSet::new()),
            steers_read: Mutex::new(HashSet::new()),
            capture: Mutex::new(None),
            compacting: Mutex::new(HashMap::new()),
            compacted: tokio::sync::Notify::new(),
            skill_roots: Mutex::new(Vec::new()),
            rate_limits: Mutex::new(None),
            rate_limits_sent: Mutex::new(None),
            compat: crate::harness_tools::compat_for("codex"),
            turn_fields: Mutex::default(),
            retrying: Mutex::new(HashMap::new()),
            retry_runs: AtomicI64::new(0),
            keeps_context: AtomicBool::new(false),
            context: Mutex::new(HashMap::new()),
        }))
    }

    #[cfg(test)]
    fn with_compat(mut self, compat: crate::cli_compat::Compat) -> Self {
        Arc::get_mut(&mut self.0).unwrap().compat = compat;
        self
    }

    /// Sign the app-server in with a plan's access token (`tokens`, of the plan and revision `login`), or through the
    /// plan's exit tunnel at `url`.
    pub(crate) fn with_plan(
        mut self,
        tokens: &Value,
        login: Option<(&str, i64)>,
        url: Option<&str>,
        cwd: &std::path::Path,
    ) -> Result<Self, HostError> {
        let shared =
            Arc::get_mut(&mut self.0).ok_or_else(|| failed("Codex host already started"))?;
        let cwd = cwd
            .canonicalize()
            .map_err(|_| failed("Cannot resolve Codex checkout"))?;
        let provider = if url.is_some() {
            crate::model_exit::CODEX_PROVIDER
        } else {
            "openai"
        };
        let config = plan_config(provider, url, &cwd);
        if url.is_some() {
            let home = shared
                .env
                .get("CODEX_HOME")
                .ok_or_else(|| failed("Missing Codex turn home"))?;
            crate::model_subscriptions::write_private(
                &PathBuf::from(home).join("config.toml"),
                &config.join("\n"),
            )
            .map_err(failed)?;
        }
        let renews = login.filter(|_| url.is_none()).map(|(id, revision)| {
            let access = text_of(&tokens["access_token"]);
            (
                id.to_string(),
                crate::codex_plans::hold(id, revision, tokens),
                Mutex::new(access),
            )
        });
        shared.plan = Some(PlanLogin {
            params: external_login(&tokens["access_token"], &tokens["account_id"]),
            cwd,
            config,
            provider,
            renews,
        });
        Ok(self)
    }

    /// A host whose process the keeper may hold for its thread's next turn (crate::keeper): the process reads HUB_TOKEN
    /// from a token file of its own (crate::warm), written with each turn's token and blanked while it is kept.
    pub(crate) fn with_keeper(mut self, keeper: Arc<Keeper>) -> Result<Self, HostError> {
        let shared =
            Arc::get_mut(&mut self.0).ok_or_else(|| failed("Codex host already started"))?;
        let lease =
            crate::warm::LeaseToken::new(keeper.folder().map_err(failed)?, None, STOP_GRACE);
        if let Some(token) = shared.env.get("HUB_TOKEN").cloned() {
            if !lease.lend(&token) {
                return Err(failed("Could not write the turn's token file for Codex"));
            }
            shared.env.insert("HUB_TOKEN".into(), lease.hub_token());
        }
        shared.lease = Some(lease);
        shared.keeper = Some(keeper);
        Ok(self)
    }

    /// Whether the keeper may hold this host's process (`with_keeper`).
    pub(crate) fn keeps(&self) -> bool {
        self.0.keeper.is_some()
    }

    /// Whether this attempt went on in a process an earlier one left running (`take_kept`).
    pub fn warm(&self) -> bool {
        self.0.warm.load(Ordering::SeqCst)
    }

    /// The launch scope of the kept process this attempt went on in (Host::kept_scopes): still the earlier attempt's.
    pub fn scopes(&self) -> Vec<String> {
        match self.warm() {
            true => self.0.unit.lock().unwrap().clone().into_iter().collect(),
            false => vec![],
        }
    }

    pub fn turn_marks(&self) -> Vec<String> {
        self.0
            .sweep
            .lock()
            .unwrap()
            .as_ref()
            .map(|s| s.mark.clone())
            .into_iter()
            .collect()
    }

    /// The home Codex signs in from: CODEX_HOME, else `~/.codex`.
    fn codex_home(&self) -> Option<PathBuf> {
        let home = |key| self.0.env.get(key).filter(|value| !value.is_empty());
        home("CODEX_HOME")
            .map(PathBuf::from)
            .or_else(|| home("HOME").map(|home| PathBuf::from(home).join(".codex")))
    }

    /// What a process for this turn would be started with, the turn's own token, scope, sweep mark and company skills
    /// folder aside: its command line (a plan's settings among it), its environment, and the thread as this turn would
    /// resume it (its model, folder, MCP servers, commands' environment and config, the effort among it: Codex keeps a
    /// loaded thread's), which a kept process is not told again. The company skills go with each turn's resume
    /// (`set_skill_roots`). A plan's home made for each turn (model_subscriptions `turn_only`) is named by its plan, the
    /// payer: a kept process goes on in the home it was started in, held until it goes (`release`).
    fn fingerprint(&self, settings: &Settings) -> Inputs {
        let mut inputs = Inputs::default();
        let plan = self.0.plan.as_ref().map(|p| {
            json!({"cwd": p.cwd.display().to_string(), "config": p.config, "provider": p.provider})
        });
        inputs.add("argv", &json!(["codex", LAUNCH_ARGS, plan]).to_string());
        let turn_home = self
            .codex_home()
            .filter(|home| crate::model_subscriptions::turn_only(home));
        let mut shell = settings.env.clone();
        match turn_home
            .as_deref()
            .and_then(|home| home.ancestors().nth(3))
        {
            Some(plan) => {
                inputs.env(&self.0.env, &["CODEX_HOME"]);
                inputs.add("plan_home", &plan.display().to_string());
                if shell.contains_key("CODEX_HOME") {
                    shell.insert("CODEX_HOME".into(), plan.display().to_string());
                }
            }
            None => inputs.env(&self.0.env, &[]),
        }
        shell.remove(crate::turn_limits::SCOPE_ENV);
        if shell.contains_key("HUB_TOKEN") {
            shell.insert("HUB_TOKEN".into(), "tico-file:".into());
        }
        let params = self.params_for(settings, &shell, None);
        for (name, value) in params.as_object().into_iter().flatten() {
            match value {
                Value::Object(config) if name == "config" => {
                    for (k, v) in config {
                        inputs.add(&format!("config:{k}"), &v.to_string());
                    }
                }
                _ => inputs.add(&format!("thread:{name}"), &value.to_string()),
            }
        }
        inputs
    }

    /// `key` with the sign-in a process started now would have: the plan login handed to this turn (`login`, its
    /// subscription and revision), a plan's tokens and its home's sign-in file. A kept process keeps the key it was
    /// started with, so a login handed anew since (a newer revision, the same bytes too, other plan tokens) starts the
    /// next turn cold.
    fn signed_in(&self, mut key: Inputs, login: Option<(&str, i64)>) -> Inputs {
        let login = login.map_or(String::new(), |(id, revision)| format!("{id}@{revision}"));
        key.add("login", &login);
        let plan = self
            .0
            .plan
            .as_ref()
            .map_or(Value::Null, |p| p.params.clone());
        let file = self
            .codex_home()
            .and_then(|home| crate::model_subscriptions::read_codex_auth(&home.join("auth.json")))
            .unwrap_or_default();
        key.add("sign_in", &format!("{plan}\n{file}"));
        key
    }

    /// Whether the bot's MCP servers would put the turn's own token in the process's config (a header naming
    /// HUB_TOKEN, which Codex is given as it is, not as the token file).
    fn holds_token(&self, settings: &Settings) -> bool {
        let mut without = settings.env.clone();
        without.remove("HUB_TOKEN");
        let config = |env: &Env| crate::mcp::codex_config(&settings.mcp_servers, env, &self.0.env);
        config(&settings.env) != config(&without)
    }

    /// The turn's settings are known: this host notes what its process would start with (`fingerprint`, and the
    /// sign-in it would start on), and takes the process the keeper holds for `previous` when that one was started the
    /// same way and still runs, to go on in place of this host (Host::warm), with this attempt's events, capture,
    /// masking and admission. A kept process gets the turn's token only once the hub has started the turn
    /// (`lend_started`); its own process, not yet started, has it now. None: this host starts its own, the thread
    /// resumed in it as any cold turn's; a kept one that has exited is never taken (`Kept::alive`). One that dies after
    /// it was taken is that turn's crash, as its own process's would be.
    pub(crate) async fn take_kept(
        &self,
        previous: Option<&str>,
        settings: &Settings,
        login: Option<(&str, i64)>,
    ) -> Option<CodexHost> {
        let keeper = self.0.keeper.clone()?;
        if let (Some(lease), Some(token)) = (&self.0.lease, settings.env.get("HUB_TOKEN")) {
            lease.lend(token);
        }
        let key = self.signed_in(self.fingerprint(settings), login);
        *self.0.key.lock().unwrap() = Some(key.clone());
        let holds_token = self.holds_token(settings);
        self.0.holds_token.store(holds_token, Ordering::SeqCst);
        let mut kept = keeper.take::<Kept>(previous?, &key, "").await?;
        // What it wrote while kept is read while it still goes nowhere.
        let stderr = kept.0.as_ref()?.stderr();
        if let Some(stderr) = &stderr {
            stderr.settle().await;
        }
        let host = kept.0.take()?;
        // No longer parked, under the lock a turn start checks it and counts its pause under (`turn/started`,
        // `Kept::park`): no pause is counted after this. One counted before ends first: landing after this attempt
        // sets its goal active, it would pause it. Bounded by the pause's own deadline; the interrupt is not waited for.
        let pending = {
            let _turns = host.0.active_turn.lock().unwrap();
            host.0.parked.store(false, Ordering::SeqCst);
            *host.0.pausing.borrow()
        };
        if pending > 0 {
            let mut pausing = host.0.pausing.subscribe();
            let by = Duration::from_secs(GOAL_PAUSE_TIMEOUT + 1);
            let _ = tokio::time::timeout(by, pausing.wait_for(|n| *n == 0)).await;
        }
        // What it says from now on goes to this attempt, its stderr on a page of its own, still scrubbed of every
        // attempt's secrets it was lent (run_diagnostics::Stderr::lend).
        if let Some(stderr) = &stderr {
            stderr.clear();
        }
        *host.0.tx.lock().unwrap() = self.0.tx.lock().unwrap().clone();
        let redactor = self.0.sweep_redactor.lock().unwrap().clone();
        if let Some(stderr) = &stderr {
            stderr.lend(redactor.clone());
        }
        *host.0.capture.lock().unwrap() = self.capture();
        *host.0.sweep_redactor.lock().unwrap() = redactor;
        host.0.holds_token.store(holds_token, Ordering::SeqCst);
        let turn = self.0.allocation.0.lock().unwrap().turn.clone();
        if let Some(turn) = turn {
            host.0.allocation.track(turn);
        }
        host.0.interrupted.store(false, Ordering::SeqCst);
        host.0.turn_sent.store(false, Ordering::SeqCst);
        host.0.warm.store(true, Ordering::SeqCst);
        log("codex: the thread's next turn goes on in its kept app-server");
        Some(host)
    }

    /// The hub has started the turn (`/started`): a kept process this attempt went on in now gets its token. Err when
    /// it could not be written: the turn fails before its prompt goes there, and the process is stopped, not kept.
    pub(crate) fn lend_started(&self, settings: &Settings) -> Result<(), HostError> {
        if let (true, Some(lease), Some(token)) =
            (self.warm(), &self.0.lease, settings.env.get("HUB_TOKEN"))
        {
            if !lease.lend(token) {
                return Err(failed(
                    "Could not give the kept Codex app-server the turn's token",
                ));
            }
        }
        Ok(())
    }

    /// The plan's home made for one turn that this process signs in from: a kept one's is an earlier turn's
    /// (model_subscriptions::go_on_in).
    pub(crate) fn own_home(&self) -> Option<PathBuf> {
        self.codex_home()
            .filter(|home| crate::model_subscriptions::turn_only(home))
    }

    /// Kill the process now and wait until it has gone and its output has drained (`alive`).
    #[cfg(test)]
    pub(crate) async fn die(&self) {
        let stopper = self
            .0
            .child
            .lock()
            .unwrap()
            .as_ref()
            .map(|(s, _)| s.clone());
        if let Some(stopper) = stopper {
            stopper.terminate(Duration::ZERO);
        }
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while self.alive() {
            assert!(
                tokio::time::Instant::now() < by,
                "the app-server never went"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// A `turn/start` went out to the process: the turn may have begun there, answered or not.
    pub(crate) fn turn_sent(&self) -> bool {
        self.0.turn_sent.load(Ordering::SeqCst)
    }

    /// The attempt is over, its turn on `thread` ended: the process goes to the keeper for the thread's next turn
    /// (crate::keeper), holding `held` (what its folder needs meanwhile) until it goes. True once it has; false leaves
    /// it to be stopped as before: no keeper or thread, a turn still running in it (a stopped one whose
    /// `turn/interrupt` was answered gets crate::keeper::INTERRUPT_WAIT to end), a process that has gone, one whose
    /// config holds the turn's token, or one on a plan's home its turns share (another thread's turn or a newer
    /// revision can rewrite its sign-in), one given a `/compact` (its compaction may still be running), or one whose
    /// attempt lost its lease (`lost`) meanwhile. A plan's home made for the turn it started in is the process's own,
    /// held (model_subscriptions::keep_home) until it has stopped (`finish_turn`).
    pub(crate) async fn release(
        &self,
        thread: Option<&str>,
        held: Option<Held>,
        lost: &AtomicBool,
    ) -> bool {
        let (Some(keeper), Some(thread)) = (self.0.keeper.clone(), thread) else {
            return false;
        };
        let Some(key) = self.0.key.lock().unwrap().clone() else {
            return false;
        };
        if self.0.holds_token.load(Ordering::SeqCst) || self.0.asked_compact.load(Ordering::SeqCst)
        {
            return false;
        }
        if self.turn_running(thread) {
            if !self.0.interrupted.load(Ordering::SeqCst) {
                return false;
            }
            let by = tokio::time::Instant::now() + crate::keeper::INTERRUPT_WAIT;
            while self.turn_running(thread) {
                if tokio::time::Instant::now() >= by || !self.alive() {
                    return false;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        }
        if !self.alive() {
            return false;
        }
        if self.0.home.lock().unwrap().is_none() {
            if let Some(home) = self.codex_home() {
                let own = crate::model_subscriptions::turn_only(&home);
                match crate::model_subscriptions::keep_home(&home) {
                    Some(hold) if own => *self.0.home.lock().unwrap() = Some(hold),
                    // A plan's home its turns share (the hold just taken goes again), or one made for the turn that is
                    // no longer in place.
                    Some(_) => return false,
                    None if own => return false,
                    None => {}
                }
            }
        }
        // Once kept, what it says goes nowhere: what the turn wrote on its stderr is this attempt's.
        if let Some(stderr) = self.stderr() {
            stderr.settle().await;
        }
        // A lease already lost before handing off is stopped directly by the caller, never parked.
        if lost.load(Ordering::SeqCst) {
            return false;
        }
        let Some(id) = keeper
            .put_tracked(thread, key, Kept(Some(self.clone())), held)
            .await
        else {
            // `put_tracked` already stopped this host when `lend("")` failed.
            return true;
        };
        #[cfg(test)]
        if let Some(hook) = tests::AFTER_PARK.with(|hook| hook.borrow_mut().take()) {
            hook().await;
        }
        // A lease lost while handing off releases ONLY our parked entry (never a newer session or one a subsequent
        // attempt already took out). Ownership now belongs to the keeper/next attempt, so never tell the caller to
        // stop `self` a second time.
        if lost.load(Ordering::SeqCst) {
            keeper.release_if(thread, id).await;
        }
        true
    }

    fn routed(&self) -> bool {
        self.0
            .plan
            .as_ref()
            .is_some_and(|plan| plan.provider == crate::model_exit::CODEX_PROVIDER)
    }

    fn emit(&self, ev: Value) {
        self.sent(ev);
    }

    fn stderr(&self) -> Option<crate::run_diagnostics::Stderr> {
        self.0.stderr.lock().unwrap().clone()
    }

    /// Emits `ev`; false when no turn takes it (parked, or its turn gone).
    fn sent(&self, ev: Value) -> bool {
        self.0
            .tx
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|tx| tx.send(ev).is_ok())
    }

    /// `ev` to `to`, the attempt a turn that has ended belonged to (`end_turn`), or else to the current one.
    fn emit_to(&self, to: Option<&Option<Events>>, ev: Value) {
        match to {
            Some(Some(tx)) => {
                let _ = tx.send(ev);
            }
            Some(None) => {}
            None => self.emit(ev),
        }
    }

    pub fn set_capture(&self, capture: Arc<crate::capture::Capture>) {
        capture.attach("codex");
        *self.0.capture.lock().unwrap() = Some(capture);
    }

    fn capture(&self) -> Option<Arc<crate::capture::Capture>> {
        self.0.capture.lock().unwrap().clone()
    }

    pub async fn start(&self) -> Result<(), HostError> {
        if self.alive() {
            return Ok(());
        }
        // Even an already-reaped server can have leftovers. End their lifetime before starting
        // the replacement, while the old process identities and scope still describe this turn.
        let replacing = self.0.reaped.lock().unwrap().is_some();
        if replacing {
            // The stop blanks `lease-token` for the process it ends; the replacement reads the same file, so it gets
            // back the token the attempt had lent.
            // A file that cannot be read is refused here, before the stop blanks it, never taken as no token.
            let lent = match self.0.lease.as_ref().map(|l| read_lease_token(l.path())) {
                Some(Ok(token)) => Some(token).filter(|token| !token.is_empty()),
                Some(Err(e)) if e.kind() != std::io::ErrorKind::NotFound => {
                    return Err(failed(format!(
                        "Could not read the turn's token for the restarted Codex app-server: {e}"
                    )));
                }
                _ => None,
            };
            self.stop_and_reap().await.map_err(failed)?;
            if let (Some(lease), Some(token)) = (&self.0.lease, lent) {
                if !lease.lend(&token) {
                    return Err(failed(
                        "Could not give the restarted Codex app-server the turn's token",
                    ));
                }
            }
            let previous = self.0.sweep.lock().unwrap().take();
            if let Some(previous) = previous {
                if let Some(report) = self.sweep_reaped(previous).await {
                    self.0.sweep_reports.lock().unwrap().push(report);
                }
                self.prepare_sweep();
            }
            self.0.reaped.lock().unwrap().take();
        }
        let mut command = super::harness_command(None, "codex");
        command
            .args(LAUNCH_ARGS)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .env_clear()
            // Before the thread's own environment, which may name another (codex_models::ORIGINATOR_ENV).
            .env(
                super::codex_models::ORIGINATOR_ENV,
                super::codex_models::CLIENT_NAME,
            )
            .envs(&self.0.env);
        if let Some(plan) = &self.0.plan {
            command
                .args(["--listen", "stdio://"])
                .current_dir(&plan.cwd);
            for setting in &plan.config {
                command.args(["-c", setting]);
            }
        }
        super::new_group(&mut command);
        let mut child = {
            let mut sweep = self.0.sweep.lock().unwrap();
            if let Some(target) = sweep.as_ref() {
                command.env(MARK_ENV, &target.mark);
            }
            let child = command
                .spawn()
                .map_err(|e| failed(format!("could not start codex app-server: {e}")))?;
            if let (Some(target), Some(pid)) = (sweep.as_mut(), child.id()) {
                let tracking = turn_sweep::Tracking::new(pid);
                #[cfg(target_os = "macos")]
                turn_sweep::Tracking::watch(&tracking);
                *self.0.written_down.lock().unwrap() =
                    turn_sweep::Running::new(&target.mark, Some(tracking.clone()));
                target.tracking = Some(tracking);
                let stem = self
                    .0
                    .env
                    .get(crate::turn_limits::SCOPE_ENV)
                    .map(String::as_str);
                target
                    .cgroups
                    .extend(crate::turn_limits::scope_dir(stem, pid));
            }
            child
        };
        self.0.allocation.mark();
        *self.0.unit.lock().unwrap() = crate::turn_limits::launch_unit(&self.0.env, child.id());
        self.0.ended.send_replace(false);
        // A new process: no thread is loaded in it, nor company skills, whatever this host's earlier one had
        // (`resume_thread`, `set_skill_roots`).
        self.0.warm.store(false, Ordering::SeqCst);
        self.0.skill_roots.lock().unwrap().clear();
        // Whatever the process prints goes to the attempt it is running for, and nowhere while it is kept.
        let sink = self.clone();
        let _stderr = crate::run_diagnostics::Stderr::capture_with(
            &mut child,
            move |value| sink.emit(value),
            &self.0.env,
        );
        _stderr.lend(self.0.sweep_redactor.lock().unwrap().clone());
        *self.0.stderr.lock().unwrap() = Some(_stderr.clone());
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| failed("codex app-server has no stdout"))?;
        *self.0.stdin.lock().await = child.stdin.take();
        log(&format!(
            "codex: app-server started pid {}",
            child.id().map_or("?".into(), |p| p.to_string())
        ));
        #[cfg(target_os = "macos")]
        let before_reap = self
            .0
            .sweep
            .lock()
            .unwrap()
            .as_ref()
            .and_then(|t| t.tracking.clone())
            .map(|tracking| move || turn_sweep::Tracking::sample_before_reap(&tracking));
        #[cfg(not(target_os = "macos"))]
        let before_reap = None::<fn()>;
        let (stopper, exited) = super::own_with_before_reap(child, before_reap);
        // `exited` resolves once; whether it has is kept here for `exited`, and once its output has drained for `alive`.
        let gone = Arc::new(AtomicBool::new(false));
        let reaped_now = Arc::new(AtomicBool::new(false));
        *self.0.exited.lock().unwrap() = reaped_now.clone();
        let (reaped_tx, reaped_rx) = tokio::sync::watch::channel(false);
        *self.0.reaped.lock().unwrap() = Some(reaped_rx);
        *self.0.child.lock().unwrap() = Some((stopper, gone.clone()));
        self.0.alive.store(true, Ordering::SeqCst);
        let host = self.clone();
        let mut reader = tokio::spawn(async move {
            let mut lines = crate::lines::lines(stdout);
            while let Ok(Some(line)) = lines.next_line().await {
                let line = line.trim();
                if line.is_empty() {
                    continue;
                }
                if let Some(c) = host.capture() {
                    c.received(line);
                }
                if let Ok(msg) = serde_json::from_str::<Value>(line) {
                    host.on_message(msg).await;
                }
            }
            host.0.alive.store(false, Ordering::SeqCst);
            for (_, slot) in host.0.pending.lock().unwrap().drain() {
                let _ = slot.send(Err(json!({"message": "codex app-server exited"})));
            }
            host.fail_compacting("codex app-server exited");
        });
        let host = self.clone();
        tokio::spawn(async move {
            let status = exited
                .await
                .unwrap_or_else(|_| Err(std::io::Error::other("codex app-server reaper ended")));
            reaped_now.store(true, Ordering::SeqCst);
            _stderr.drained().await;
            // Drain final usage/completion, then detach the old reader if a tool inherited the pipe.
            if tokio::time::timeout(Duration::from_millis(100), &mut reader)
                .await
                .is_err()
            {
                reader.abort();
                let _ = reader.await;
                host.0.alive.store(false, Ordering::SeqCst);
                for (_, slot) in host.0.pending.lock().unwrap().drain() {
                    let _ = slot.send(Err(json!({"message": "codex app-server exited"})));
                }
            }
            host.fail_compacting("codex app-server exited");
            let code = super::return_code(&status);
            host.emit(json!({"kind": "error", "error": crate::run_diagnostics::process_reason(code, &_stderr.tail()), "exit_code": code, "process_exit": true}));
            gone.store(true, Ordering::SeqCst);
            host.0.ended.send_replace(true);
            if status.is_ok() {
                let _ = reaped_tx.send(true);
            }
        });
        let info = json!({"name": super::codex_models::CLIENT_NAME, "title": "Tico keeper", "version": "0.1"});
        // No `turn/diff/updated`: the runner reads file changes from their items, and a turn's whole diff, sent again
        // after each edit, is the largest message the app server sends.
        let caps =
            json!({"experimentalApi": true, "optOutNotificationMethods": ["turn/diff/updated"]});
        let init = self
            .request(
                "initialize",
                json!({"clientInfo": info, "capabilities": caps}),
                START_TIMEOUT,
            )
            .await?;
        // A release codex.toml lists as broken is refused as its session opens (T3 Code's CodexAdapterV2.ts), not
        // only at the next readiness check: the process goes, so the next turn starts whatever is installed then.
        if let Some(refused) = refused_version(&self.0.compat, &init["userAgent"]) {
            log(&format!("codex: {refused}"));
            let _ = self.stop_and_reap().await;
            return Err(failed(refused));
        }
        self.0.keeps_context.store(
            keeps_context(&text_of(&init["userAgent"])),
            Ordering::SeqCst,
        );
        self.notify("initialized", json!({})).await?;
        if let Some(plan) = &self.0.plan {
            if self
                .request("account/login/start", plan.login_params(), START_TIMEOUT)
                .await?["type"]
                != "chatgptAuthTokens"
            {
                return Err(failed("Codex did not accept the plan's temporary sign-in"));
            }
        }
        Ok(())
    }

    pub async fn stop(&self) {
        let _ = self.stop_and_reap().await;
    }

    /// Leave escalation and reaping with `own`, even if this caller times out or is cancelled.
    async fn stop_and_reap(&self) -> Result<(), &'static str> {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(6);
        let reaped = self.0.reaped.lock().unwrap().clone();
        let tracking = self
            .0
            .sweep
            .lock()
            .unwrap()
            .as_ref()
            .and_then(|t| t.tracking.clone());
        if let Some(tracking) = tracking {
            let _ = tokio::time::timeout(
                Duration::from_millis(250),
                tokio::task::spawn_blocking(move || turn_sweep::Tracking::sample(&tracking)),
            )
            .await;
        }
        let grace = self.revoke_token();
        tokio::time::timeout_at(deadline, async {
            let child = self.0.child.lock().unwrap().take();
            if let Some((stopper, _)) = child {
                if self.0.sweep.lock().unwrap().is_some() {
                    stopper.terminate_child(grace);
                } else {
                    stopper.terminate(grace);
                }
            }
            drop(self.0.stdin.lock().await.take());
            self.0.alive.store(false, Ordering::SeqCst);
            self.fail_compacting("codex app-server exited");
            if let Some(mut reaped) = reaped {
                reaped
                    .wait_for(|gone| *gone)
                    .await
                    .map_err(|_| "Could not reap the Codex app-server.")?;
            }
            Ok(())
        })
        .await
        .map_err(|_| "Timed out waiting for the Codex app-server to be reaped.")?
    }

    pub(super) fn set_attempt(&self, redactor: Option<Arc<Redactor>>) {
        if let Some(stderr) = self.0.stderr.lock().unwrap().as_ref() {
            stderr.lend(redactor.clone());
        }
        *self.0.sweep_redactor.lock().unwrap() = redactor;
        self.prepare_sweep();
    }

    fn prepare_sweep(&self) {
        *self.0.sweep.lock().unwrap() = Some(turn_sweep::Turn {
            mark: uuid::Uuid::new_v4().to_string(),
            ..Default::default()
        });
    }

    async fn sweep_reaped(&self, target: turn_sweep::Turn) -> Option<Value> {
        let mut redactor = self.0.sweep_redactor.lock().unwrap().clone();
        if let Some(home) = self.codex_home() {
            // The app-server can refresh the login after startup. Mask the current
            // credentials before forming or clipping a command-line diagnostic.
            let secrets = tokio::task::spawn_blocking(move || {
                let auth = crate::model_subscriptions::read_codex_auth(&home.join("auth.json"))?;
                Some(crate::model_subscriptions::secrets_in(&auth))
            })
            .await
            .ok()
            .flatten();
            #[cfg(test)]
            tests::SWEPT_SIGN_IN.with(|read| read.set(Some(secrets.is_some())));
            if let Some(secrets) = secrets {
                redactor
                    .get_or_insert_with(|| Arc::new(Redactor::new(&[])))
                    .add(&secrets);
            }
        }
        let report = turn_sweep::finish(target, "codex", redactor).await;
        drop(self.0.written_down.lock().unwrap().take());
        report
    }

    pub(crate) async fn finish_turn(&self) -> Vec<Value> {
        let mut reports = std::mem::take(&mut *self.0.sweep_reports.lock().unwrap());
        if self.0.sweep.lock().unwrap().is_none() {
            // Its plan home goes only once it has been seen to stop, as below.
            if self.stop_and_reap().await.is_ok() {
                drop(self.0.home.lock().unwrap().take());
            }
            return reports;
        }
        let reaped = self.stop_and_reap().await;
        let target = self.0.sweep.lock().unwrap().take();
        if let Some(target) = target {
            reports.extend(match &reaped {
                Ok(()) => self.sweep_reaped(target).await,
                Err(error) => {
                    Some(json!({"text": format!("Codex process cleanup incomplete. {error}")}))
                }
            });
        }
        // The plan's home it was started on goes once it has been seen to stop and swept (the sweep masks what its
        // sign-in file holds); one not seen to stop keeps it as long as this host lives.
        if reaped.is_ok() {
            drop(self.0.home.lock().unwrap().take());
        }
        reports
    }

    pub fn track_allocation(&self, turn: std::sync::Arc<std::sync::atomic::AtomicBool>) {
        self.0.allocation.track(turn);
    }

    /// The process has exited, though what it wrote last may still be read (`alive` stays true until it has been):
    /// the keeper takes no process that has.
    fn exited(&self) -> bool {
        self.0.exited.lock().unwrap().load(Ordering::SeqCst)
    }

    pub fn alive(&self) -> bool {
        if !self.0.alive.load(Ordering::SeqCst) {
            return false;
        }
        match self.0.child.lock().unwrap().as_ref() {
            Some((_, gone)) => !gone.load(Ordering::SeqCst),
            None => false,
        }
    }

    async fn write(&self, msg: &Value) -> Result<(), HostError> {
        if !self.alive() {
            return Err(failed("codex app-server is not running"));
        }
        let line = msg.to_string() + "\n";
        if let Some(c) = self.capture() {
            c.sent(&line);
        }
        let mut stdin = self.0.stdin.lock().await;
        let Some(s) = stdin.as_mut() else {
            return Err(failed("codex app-server stdin closed"));
        };
        if msg["method"] == "turn/start" {
            // From here the process may read it, whatever comes back.
            self.0.turn_sent.store(true, Ordering::SeqCst);
        }
        if let Err(e) = async {
            s.write_all(line.as_bytes()).await?;
            s.flush().await
        }
        .await
        {
            return Err(failed(format!("codex app-server stdin closed: {e}")));
        }
        Ok(())
    }

    pub async fn notify(&self, method: &str, params: Value) -> Result<(), HostError> {
        self.write(&json!({"jsonrpc": "2.0", "method": method, "params": params}))
            .await
    }

    #[cfg(test)]
    pub(crate) fn requests_started(&self) -> i64 {
        self.0.next_id.load(Ordering::SeqCst)
    }

    pub async fn request(
        &self,
        method: &str,
        params: Value,
        timeout: u64,
    ) -> Result<Value, HostError> {
        let id = self.0.next_id.fetch_add(1, Ordering::SeqCst) + 1;
        let (tx, rx) = oneshot::channel();
        self.0.pending.lock().unwrap().insert(id, tx);
        if let Err(e) = self
            .write(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await
        {
            self.0.pending.lock().unwrap().remove(&id);
            return Err(e);
        }
        match tokio::time::timeout(Duration::from_secs(timeout), rx).await {
            Err(_) => {
                self.0.pending.lock().unwrap().remove(&id);
                Err(failed(format!("{method} timed out after {timeout}s")))
            }
            Ok(Err(_)) => Err(failed(format!("{method}: codex app-server exited"))),
            Ok(Ok(Ok(result))) => Ok(result),
            Ok(Ok(Err(err))) => {
                let text = err["message"]
                    .as_str()
                    .filter(|m| !m.is_empty())
                    .map(String::from)
                    .unwrap_or_else(|| err.to_string());
                Err(failed(format!("{method}: {text}")))
            }
        }
    }

    async fn on_message(&self, msg: Value) {
        let id = msg.get("id").filter(|i| !i.is_null()).cloned();
        let method = msg.get("method").and_then(|m| m.as_str()).map(String::from);
        match (id, method) {
            (Some(id), None) => {
                // A response to one of our requests.
                if let Some(slot) = id
                    .as_i64()
                    .and_then(|i| self.0.pending.lock().unwrap().remove(&i))
                {
                    let _ = slot.send(match msg.get("error") {
                        Some(e) => Err(e.clone()),
                        None => Ok(msg.get("result").cloned().unwrap_or(Value::Null)),
                    });
                }
            }
            (Some(id), Some(method))
                if method == "account/chatgptAuthTokens/refresh"
                    && self.0.plan.as_ref().is_some_and(|p| p.renews.is_some()) =>
            {
                // Answered off the reader, which goes on reading while the plan poll is waited for.
                let host = self.clone();
                tokio::spawn(async move { host.renew(id).await });
            }
            (Some(id), Some(method)) => {
                let (reply, decision, unexpected) = server_request_reply(&method, &msg["params"]);
                let thread = msg["params"]["threadId"].as_str().unwrap_or("-");
                let line = format!("codex: answered {method} on thread {thread}: {decision}");
                if unexpected {
                    diagnostic(&line);
                } else {
                    log(&line);
                }
                let answer = match reply {
                    Ok(result) => json!({"jsonrpc": "2.0", "id": id, "result": result}),
                    Err(error) => json!({"jsonrpc": "2.0", "id": id, "error": error}),
                };
                let _ = self.write(&answer).await;
            }
            (None, method) => {
                let p = msg
                    .get("params")
                    .filter(|p| p.is_object())
                    .cloned()
                    .unwrap_or(json!({}));
                self.on_notification(method.as_deref().unwrap_or_default(), &p);
            }
        }
    }

    /// Codex was refused with the plan's access token: answer with the plan's newer one, refreshed by the one computer
    /// that refreshes it, or as before when none comes in time (the turn then fails on the 401).
    async fn renew(&self, id: Value) {
        let Some((plan, _, held)) = self.0.plan.as_ref().and_then(|p| p.renews.as_ref()) else {
            return;
        };
        let stale = held.lock().unwrap().clone();
        let answer = match crate::codex_plans::newer(plan, &stale, RENEW_WAIT).await {
            Some(tokens) => {
                *held.lock().unwrap() = text_of(&tokens["access_token"]);
                log("codex: answered account/chatgptAuthTokens/refresh: the plan's newer token");
                json!({"jsonrpc": "2.0", "id": id, "result": {
                    "accessToken": tokens["access_token"],
                    "chatgptAccountId": tokens["account_id"],
                    "chatgptPlanType": null,
                }})
            }
            None => {
                log("codex: answered account/chatgptAuthTokens/refresh: no newer plan token came");
                let (reply, _, _) =
                    server_request_reply("account/chatgptAuthTokens/refresh", &json!({}));
                json!({"jsonrpc": "2.0", "id": id, "error": reply.err()})
            }
        };
        let _ = self.write(&answer).await;
    }

    fn on_notification(&self, method: &str, p: &Value) {
        let tid = p["threadId"].as_str().map(String::from);
        let turn = p["turnId"].as_str().map(String::from);
        let (t, u) = (tid.as_deref(), turn.as_deref());
        // Only new model output proves a retrying turn recovered (T3 Code completeProviderRetry). A subagent's activity
        // (Codex starts one on the parent's turn when a child ends), a compaction or the user's own message is not.
        let model_item = method == "item/started"
            && !matches!(
                p["item"]["type"].as_str(),
                Some("subAgentActivity" | "contextCompaction" | "userMessage")
            );
        if model_item
            || matches!(
                method,
                "item/agentMessage/delta"
                    | "item/reasoning/summaryTextDelta"
                    | "item/reasoning/textDelta"
                    | "item/plan/delta"
            )
        {
            if let Some(u) = u {
                self.0.retrying.lock().unwrap().remove(u);
            }
        }
        match method {
            "thread/started" => {
                // A subagent's thread starts before any of its items, so its calls are known to be the parent's
                // from the first one.
                let thread = &p["thread"];
                let spawned = &thread["source"]["subAgent"]["thread_spawn"]["parent_thread_id"];
                let parent = thread["parentThreadId"]
                    .as_str()
                    .or(spawned.as_str())
                    .unwrap_or_default();
                let child = text_of(&thread["id"]);
                if !parent.is_empty() && !child.is_empty() && child != parent {
                    let mut children = self.0.children.lock().unwrap();
                    let root = children.get(parent).cloned().unwrap_or_else(|| {
                        let turn = self.0.active_turn.lock().unwrap().get(parent).cloned();
                        (parent.to_string(), turn)
                    });
                    children.entry(child).or_insert(root);
                }
            }
            "turn/started" => {
                let started = p["turn"]["id"].as_str().map(String::from);
                if tid
                    .as_ref()
                    .is_some_and(|tid| self.0.children.lock().unwrap().contains_key(tid))
                {
                    return; // a subagent's turn: the parent's turn is still the one running
                }
                // A sent reading is not a kept one: a compaction's wait (execute.rs compact_saved) or another turn's drive
                // reads and drops it. Each turn gets the plan's windows again on their next notification.
                *self.0.rate_limits_sent.lock().unwrap() = None;
                if let (Some(tid), Some(s)) = (&tid, &started) {
                    // Noted and checked under the lock `Kept::park` parks under: a turn that starts as the process
                    // is parked is stopped by one of the two.
                    let pause = {
                        let mut active = self.0.active_turn.lock().unwrap();
                        active.insert(tid.clone(), s.clone());
                        self.0.parked.load(Ordering::SeqCst) && self.pause_due(tid)
                    };
                    self.0.tools_sent.lock().unwrap().clear();
                    if pause {
                        self.stop_unrun_goal_turn(tid, s);
                    }
                }
                // `tool_events`: this run reports every tool call, so a run with none provably called none.
                self.emit(event(
                    "status",
                    t,
                    started.as_deref(),
                    json!({"state": "active", "tool_events": true}),
                ));
                if tid
                    .as_ref()
                    .is_some_and(|tid| self.0.confirmed.lock().unwrap().insert(tid.clone()))
                {
                    // A new thread is saved, and the one it replaces let go, only now (execute.rs Fresh).
                    self.emit(event(
                        "thread_confirmed",
                        t,
                        started.as_deref(),
                        json!({"session_id": t}),
                    ));
                }
            }
            "item/agentMessage/delta" => {
                self.emit(event(
                    "delta",
                    t,
                    u,
                    json!({"text": p["delta"].as_str().unwrap_or_default()}),
                ));
            }
            "item/started" => self.on_item(false, p),
            "item/completed" => {
                self.on_item(true, p);
                let item = &p["item"];
                if item["type"] == "contextCompaction" {
                    self.compaction_ended(t, Ok(()));
                }
                if item["type"] == "agentMessage" {
                    let mut fields = json!({"text": item["text"].as_str().unwrap_or_default(),
                        "final": item["phase"] == "final_answer", "item_id": item["id"]});
                    if item["phase"] == "commentary" {
                        fields["progress"] = json!(true);
                    }
                    self.emit(event("message", t, u, fields));
                }
            }
            "thread/tokenUsage/updated" => {
                let usage = &p["tokenUsage"];
                let total = &usage["total"];
                let inc = self.token_increment(t.unwrap_or_default(), usage);
                self.emit(event(
                    "tokens",
                    t,
                    u,
                    json!({"input": total.get("inputTokens").cloned().unwrap_or(Value::Null),
                           "output": total.get("outputTokens").cloned().unwrap_or(Value::Null),
                           "total": total.get("totalTokens").cloned().unwrap_or(Value::Null), "usage": inc}),
                ));
            }
            "account/rateLimits/updated" => {
                // As T3 Code: merged field by field into the plan's snapshot, a model's own limit left out, and only
                // the windows that changed since a turn last got them reported.
                let mut kept = self.0.rate_limits.lock().unwrap();
                let merged = super::codex_limits::merge(kept.as_ref(), &p["rateLimits"]);
                let mut sent = self.0.rate_limits_sent.lock().unwrap();
                let windows = merged
                    .as_ref()
                    .map(|m| super::codex_limits::changed(m, sent.as_ref()))
                    .unwrap_or_default();
                let mut delivered = true;
                for w in windows {
                    delivered &= self.sent(event("rate_limits", t, u, w));
                }
                if delivered {
                    *sent = merged.clone();
                }
                *kept = merged;
            }
            "thread/status/changed" => {
                let state = p["status"]["type"].clone();
                if state == "idle" {
                    if let Some(tid) = &tid {
                        self.0.active_turn.lock().unwrap().remove(tid);
                    }
                }
                self.emit(event("status", t, None, json!({"state": state})));
            }
            "turn/completed" => {
                let done = &p["turn"];
                let finished = done["id"].as_str().map(String::from).or_else(|| {
                    tid.as_ref()
                        .and_then(|t| self.0.active_turn.lock().unwrap().get(t).cloned())
                });
                if let Some(tid) = &tid {
                    self.0.active_turn.lock().unwrap().remove(tid);
                }
                let key = finished.clone().unwrap_or_default();
                self.0.retrying.lock().unwrap().remove(&key);
                self.0.stalled_turns.lock().unwrap().remove(&key);
                if !self.0.done_turns.lock().unwrap().insert(key) {
                    return;
                }
                // The turn a compaction runs as ends it: well, or with the reason it did not.
                match done["status"].as_str().unwrap_or("completed") {
                    "failed" => self.compaction_ended(
                        t,
                        Err(done["error"]["message"]
                            .as_str()
                            .filter(|m| !m.is_empty())
                            .unwrap_or("the compaction failed")
                            .to_string()),
                    ),
                    "interrupted" => {
                        self.compaction_ended(t, Err("the compaction was interrupted".into()))
                    }
                    _ => self.compaction_ended(t, Ok(())),
                }
                if done["status"] == "failed" {
                    let msg = with_kind(
                        &done["error"],
                        error_text(&done["error"]).unwrap_or_else(|| "the turn failed".into()),
                        true,
                    );
                    self.end_turn(
                        t,
                        finished.as_deref(),
                        event(
                            "turn_failed",
                            t,
                            finished.as_deref(),
                            terminal_failure(&done["error"], &msg),
                        ),
                    );
                } else {
                    let status = done["status"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .unwrap_or("completed");
                    self.end_turn(
                        t,
                        finished.as_deref(),
                        event(
                            "turn_completed",
                            t,
                            finished.as_deref(),
                            json!({"status": status}),
                        ),
                    );
                }
            }
            "error" => {
                let err = &p["error"];
                let will_retry = crate::util::truthy(p.get("willRetry"));
                let text = error_text(err).unwrap_or_else(|| {
                    let whole = crate::redact::scrub_log(&py_dumps(err));
                    crate::run_diagnostics::clip_command(&whole, 500).to_string()
                });
                let msg = with_kind(err, text.clone(), !will_retry);
                let fresh = turn
                    .as_ref()
                    .is_some_and(|x| !self.0.done_turns.lock().unwrap().contains(x));
                // A subagent's turn too, as in T3 Code: its stalled retries end it, and its parent goes on.
                if let (Some(tid), Some(u), true, true) = (t, u, will_retry, fresh) {
                    self.retry_notice(tid, u, err, &text);
                }
                if turn.is_some() && !will_retry && fresh {
                    self.0
                        .retrying
                        .lock()
                        .unwrap()
                        .remove(u.unwrap_or_default());
                    self.0
                        .done_turns
                        .lock()
                        .unwrap()
                        .insert(turn.clone().unwrap());
                    if let Some(tid) = &tid {
                        self.0.active_turn.lock().unwrap().remove(tid);
                    }
                    self.end_turn(
                        t,
                        u,
                        event("turn_failed", t, u, terminal_failure(err, &msg)),
                    );
                } else {
                    self.emit(event(
                        "error",
                        t,
                        u,
                        json!({"error": msg, "limit": is_limit(&msg)}),
                    ));
                }
            }
            "thread/goal/updated" => {
                let goal = &p["goal"];
                let status = crate::goals::codex_status(goal);
                if let Some(tid) = &tid {
                    self.0
                        .goals
                        .lock()
                        .unwrap()
                        .insert(tid.clone(), status.clone());
                }
                if ["active", "paused", "met", "stopped"].contains(&status.as_str()) {
                    let note = goal["note"]
                        .as_str()
                        .filter(|n| !n.is_empty())
                        .map(|n| json!(n))
                        .unwrap_or_else(|| {
                            if status == "stopped" {
                                goal.get("status").cloned().unwrap_or(json!(""))
                            } else {
                                json!("")
                            }
                        });
                    self.emit(event("goal", t, None, json!({"status": status, "objective": goal.get("objective").cloned().unwrap_or(Value::Null), "note": note})));
                }
            }
            "thread/goal/cleared" => {
                if let Some(tid) = &tid {
                    self.0.goals.lock().unwrap().remove(tid);
                }
                self.emit(event(
                    "goal",
                    t,
                    None,
                    json!({"status": "cleared", "note": ""}),
                ))
            }
            "thread/compacted" => self.compaction_ended(t, Ok(())),
            _ => {} // hook/*, mcpServer/*, turn/plan, warnings: nothing to do
        }
    }

    /// A retry notice: the first of a run sets its deadline, `RETRY_BUDGET` on, and a later one only changes the text
    /// the turn would fail with, so repeated notices cannot put the deadline off.
    fn retry_notice(&self, thread: &str, turn: &str, err: &Value, text: &str) {
        let run = {
            let mut retrying = self.0.retrying.lock().unwrap();
            if let Some(r) = retrying.get_mut(turn) {
                r.err = err.clone();
                r.text = text.to_string();
                return;
            }
            let run = self.0.retry_runs.fetch_add(1, Ordering::SeqCst);
            retrying.insert(
                turn.to_string(),
                Retrying {
                    run,
                    thread: thread.to_string(),
                    err: err.clone(),
                    text: text.to_string(),
                },
            );
            run
        };
        let Ok(rt) = tokio::runtime::Handle::try_current() else {
            return;
        };
        // Weak, so a deadline does not keep a finished host (and its process) alive.
        let host = Arc::downgrade(&self.0);
        let turn = turn.to_string();
        rt.spawn(async move {
            tokio::time::sleep(RETRY_BUDGET).await;
            if let Some(shared) = host.upgrade() {
                CodexHost(shared).retry_stalled(&turn, run).await;
            }
        });
    }

    /// A retry run's deadline: if that run is still going, the turn fails with the last notice's text and Codex is
    /// told to stop it (T3 Code failStalledProviderRetry).
    async fn retry_stalled(&self, turn: &str, run: i64) {
        let stalled = {
            let mut retrying = self.0.retrying.lock().unwrap();
            match retrying.get(turn) {
                Some(r) if r.run == run => retrying.remove(turn),
                _ => None,
            }
        };
        let Some(r) = stalled else {
            return;
        };
        // Marked stalled before it shows as done, so `turn_running` never reads it as ended in between; a turn Codex
        // ended meanwhile (its `turn/completed` already marked it done) loses the mark again.
        self.0
            .stalled_turns
            .lock()
            .unwrap()
            .insert(turn.to_string());
        #[cfg(test)]
        tests::BETWEEN_STALL_MARKS.with(|hook| {
            if let Some(hook) = hook.borrow().as_ref() {
                hook(self);
            }
        });
        if !self.0.done_turns.lock().unwrap().insert(turn.to_string()) {
            self.0.stalled_turns.lock().unwrap().remove(turn);
            return;
        }
        // The turn stays this thread's active one until Codex ends it (`turn/completed` after the interrupt), so the
        // process is not kept or handed on while the expired turn may still run there.
        // Read now as an error that ends the turn, so a 401 Codex kept retrying is a refused sign-in, as a final one is.
        let msg = with_kind(&r.err, r.text, true);
        // Its fields too, so the server holds the login however the 401 or 429 ended the turn.
        let mut fields = terminal_failure(&r.err, &msg);
        fields["error"] = json!(format!(
            "{msg} (Codex was still retrying {} minutes after its first retry notice, so the turn was ended)",
            RETRY_BUDGET.as_secs() / 60
        ));
        self.end_turn(
            Some(&r.thread),
            Some(turn),
            event("turn_failed", Some(&r.thread), Some(turn), fields),
        );
        if let Err(e) = self.interrupt(&r.thread, turn).await {
            log(&format!(
                "codex: a stalled retry's turn/interrupt failed: {e}"
            ));
        }
    }

    /// `tool` events for an item starting or completing. A subagent's own items are reported on the turn of
    /// the thread that started it, with `parent_id` naming the subagent's thread.
    fn on_item(&self, done: bool, p: &Value) {
        self.on_item_to(done, p, None)
    }

    /// `on_item`, its events sent `to` the given attempt (`emit_to`).
    fn on_item_to(&self, done: bool, p: &Value, to: Option<&Option<Events>>) {
        let item = &p["item"];
        let kind = item["type"].as_str().unwrap_or_default();
        let tid = text_of(&p["threadId"]);
        let parent_thread = self.0.children.lock().unwrap().get(&tid).cloned();
        let (thread, sub, turn) = match parent_thread {
            Some((parent, turn)) => (parent, Some(tid.clone()), turn),
            None => (tid.clone(), None, p["turnId"].as_str().map(String::from)),
        };
        let (t, u) = (
            Some(thread.as_str()).filter(|t| !t.is_empty()),
            turn.as_deref(),
        );
        // A subagent is the turn's that spawned it, set once: a later turn waiting on it or messaging it (its
        // `receiverThreadIds`) does not make it that turn's.
        let mut adopt = |child: &str| {
            if !child.is_empty() && child != thread {
                self.0
                    .children
                    .lock()
                    .unwrap()
                    .entry(child.to_string())
                    .or_insert_with(|| (thread.clone(), turn.clone()));
            }
        };
        if kind == "collabAgentToolCall" {
            item["receiverThreadIds"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .for_each(&mut adopt);
        }
        if kind == "subAgentActivity" {
            let child = text_of(&item["agentThreadId"]);
            adopt(&child);
            let status = match item["kind"].as_str().unwrap_or_default() {
                "started" => "started",
                "completed" => "completed",
                "interrupted" => "interrupted",
                _ => return,
            };
            if !child.is_empty() {
                self.note_running(&format!("agent:{child}"), status == "started");
            }
            if !self
                .0
                .tools_sent
                .lock()
                .unwrap()
                .insert(format!("agent:{child}:{status}"))
            {
                return;
            }
            let subagent = json!({"id": child, "parent_id": sub, "type": item.get("agentPath").cloned().unwrap_or(Value::Null),
                                  "model": item.get("model").cloned().unwrap_or(Value::Null), "status": status});
            self.emit_to(to, event(
                "tool",
                t,
                u,
                json!({"tool": "subagent", "status": status, "item_id": format!("agent:{child}"),
                                                 "parent_id": sub, "subagent": subagent}),
            ));
            return;
        }
        if kind == "userMessage" {
            // The input this runner sent, never a subagent's.
            if sub.is_none() {
                if let Some(id) = item["clientId"].as_str() {
                    self.0.steers_read.lock().unwrap().insert(id.to_string());
                }
                self.selected_skills(item, t, u);
            }
            return;
        }
        if kind.is_empty() || NOT_TOOLS.contains(&kind) {
            return;
        }
        let id = text_of(&item["id"]);
        let status = if !done {
            "started"
        } else {
            match item["status"].as_str().unwrap_or_default() {
                "failed" => "failed",
                "declined" => "declined",
                "interrupted" => "interrupted",
                _ => "completed",
            }
        };
        self.note_running(&id, !done);
        if kind == "commandExecution" && !id.is_empty() {
            let mut commands = self.0.commands.lock().unwrap();
            if done {
                commands.remove(&id);
            } else if let Some(turn) = p["turnId"].as_str() {
                let process = item["processId"].as_str().map(String::from);
                let line = text_of(&item["command"]);
                let command = commands.entry(id.clone()).or_insert(Command {
                    thread: tid.clone(),
                    turn: turn.to_string(),
                    process: None,
                    line,
                });
                command.process = process.or(command.process.take());
            }
        }
        if !self
            .0
            .tools_sent
            .lock()
            .unwrap()
            .insert(format!("{id}:{status}"))
        {
            return;
        }
        let (name, summary) = tool_of(item);
        let mut fields = json!({"tool": name, "status": status, "item_id": id, "parent_id": sub});
        if !done {
            fields["summary"] = json!(summary);
        }
        if kind == "commandExecution" && item["command"].is_string() {
            let command = item["command"].as_str().unwrap();
            fields["outside_actions"] = json!(shell_outside_actions(command));
            fields["reads_only"] = json!(shell_reads_only(command));
        }
        self.emit_to(to, event("tool", t, u, fields));
        let exit_code = item["exitCode"].as_i64();
        // An earlier turn's call failing now is not this attempt's to keep.
        let earlier = u.is_some_and(|u| self.0.done_turns.lock().unwrap().contains(u));
        if done && !earlier && (status == "failed" || exit_code.is_some_and(|c| c != 0)) {
            let (command, output) = failed_detail(item);
            self.emit_to(
                to,
                crate::run_diagnostics::failed_tool(&id, &name, &command, &output, exit_code),
            );
        }
    }

    /// A tool call or subagent `item` started (`on`), or ended: what `Kept::background` reads.
    fn note_running(&self, item: &str, on: bool) {
        if item.is_empty() {
            return;
        }
        let mut running = self.0.running.lock().unwrap();
        if on {
            running.insert(item.to_string());
        } else {
            running.remove(item);
        }
    }

    /// `turn` on `thread` has ended (`turn/completed`, or an `error` that ends it): `end`, its `turn_completed` or
    /// `turn_failed` event, goes to the attempt. When the turn still has commands running, they are settled first
    /// (`settle_commands`) and `end` follows, so the attempt, which stops reading at its turn's end, gets their ends
    /// and a retry or the keeper finds them gone. Off the reader, which reads the answers.
    fn end_turn(&self, thread: Option<&str>, turn: Option<&str>, end: Value) {
        let running = |thread: &str, turn: &str| {
            self.0
                .commands
                .lock()
                .unwrap()
                .values()
                .any(|c| c.thread == thread && c.turn == turn)
        };
        match (thread, turn) {
            (Some(thread), Some(turn)) if running(thread, turn) => {
                // The attempt the turn ended in, not one that takes the process while the settle runs.
                let to = self.0.tx.lock().unwrap().clone();
                let (host, thread, turn) = (self.clone(), thread.to_string(), turn.to_string());
                tokio::spawn(async move {
                    host.settle_commands(&thread, &turn, &to).await;
                    host.emit_to(Some(&to), end);
                });
            }
            _ => self.emit(end),
        }
    }

    /// Codex can end a turn without `item/completed` for a command whose shell has already exited (openai/codex#53488),
    /// which would hold a kept process as background work until crate::keeper::MAX_PIN. At the end of `turn` on
    /// `thread`, its commands still running are checked against the thread's live background terminals
    /// (`thread/backgroundTerminals/list`, in every Codex from 0.140, the manifest's minimum): only a live one keeps a
    /// command running past its turn, and the rest end as interrupted, their result unknown. A command whose process
    /// Codex never named may own any live terminal no other command claims. A list that fails leaves its commands as
    /// they were. After T3 Code's settleExitedCommandItems (CodexAdapterV2.ts, MIT, Copyright (c) 2026 T3 Tools Inc.).
    async fn settle_commands(&self, thread: &str, turn: &str, to: &Option<Events>) {
        let live = tokio::time::timeout(
            Duration::from_secs(SETTLE_TIMEOUT),
            self.live_terminals(thread),
        )
        .await
        .unwrap_or_else(|_| Err(failed("timed out")));
        let live = match live {
            Ok(live) => live,
            Err(e) => {
                log(&format!(
                    "codex: could not list thread {thread}'s background terminals, so its commands stay running: {e}"
                ));
                return;
            }
        };
        let exited: Vec<(String, String)> = {
            let commands = self.0.commands.lock().unwrap();
            let claimed: HashSet<&str> = commands
                .values()
                .filter_map(|c| c.process.as_deref())
                .collect();
            let unclaimed_live = live.iter().any(|p| !claimed.contains(p.as_str()));
            commands
                .iter()
                .filter(|(_, c)| c.thread == thread && c.turn == turn)
                .filter(|(_, c)| match &c.process {
                    Some(process) => !live.contains(process),
                    None => !unclaimed_live,
                })
                .map(|(id, c)| (id.clone(), c.line.clone()))
                .collect()
        };
        for (id, line) in exited {
            log(&format!(
                "codex: command {id} ended with its turn {turn} and has no live terminal: ended as interrupted"
            ));
            self.on_item_to(
                true,
                &json!({"threadId": thread, "turnId": turn, "item": {"type": "commandExecution", "id": id,
                        "command": line, "status": "interrupted"}}),
                Some(to),
            );
        }
    }

    /// The processes of `thread`'s live background terminals, every page.
    async fn live_terminals(&self, thread: &str) -> Result<HashSet<String>, HostError> {
        let mut live = HashSet::new();
        let mut cursor: Option<String> = None;
        loop {
            let mut params = json!({"threadId": thread});
            if let Some(cursor) = &cursor {
                params["cursor"] = json!(cursor);
            }
            let page = self
                .request("thread/backgroundTerminals/list", params, SETTLE_TIMEOUT)
                .await?;
            let Some(data) = page["data"].as_array() else {
                return Err(failed("thread/backgroundTerminals/list: no data"));
            };
            live.extend(
                data.iter()
                    .filter_map(|t| t["processId"].as_str())
                    .map(String::from),
            );
            match page["nextCursor"].as_str() {
                Some(next) if cursor.as_deref() != Some(next) => cursor = Some(next.to_string()),
                _ => return Ok(live),
            }
        }
    }

    /// Whether `thread`'s goal is active, so a turn started on it while parked is stopped (`stop_unrun_goal_turn`);
    /// if so its pause is counted now (`pausing`). Called under the `active_turn` lock with `parked` read, so a
    /// takeover (`take_kept`) that clears `parked` under that lock sees every pause counted before it.
    fn pause_due(&self, thread: &str) -> bool {
        let active = self
            .0
            .goals
            .lock()
            .unwrap()
            .get(thread)
            .is_some_and(|s| s == "active");
        if active {
            self.0.pausing.send_modify(|n| *n += 1);
        }
        active
    }

    /// A turn Codex started on `thread` while the keeper holds the process: no run is there to receive it. When the
    /// thread's goal is active (Codex going on with it by itself), the goal is paused (for at most
    /// `GOAL_PAUSE_TIMEOUT`) and the turn interrupted, so it
    /// spends no plan quota unattended; the thread's next goal turn sets it active again (`start_goal_turn`). Off the
    /// reader. After T3 Code's orphan goal turns (CodexAdapterV2.ts, MIT, Copyright (c) 2026 T3 Tools Inc.).
    fn stop_unrun_goal_turn(&self, thread: &str, turn: &str) {
        log(&format!(
            "codex: goal turn {turn} started on thread {thread} while its app-server is kept: pausing the goal and interrupting it"
        ));
        let (host, thread, turn) = (self.clone(), thread.to_string(), turn.to_string());
        tokio::spawn(async move {
            let pause = json!({"threadId": thread, "status": "paused"});
            let paused = host.set_goal(pause, GOAL_PAUSE_TIMEOUT).await;
            host.0.pausing.send_modify(|n| *n -= 1);
            if let Err(e) = paused {
                log(&format!(
                    "codex: could not pause thread {thread}'s goal: {e}"
                ));
            }
            let stop = json!({"threadId": thread, "turnId": turn});
            if let Err(e) = host.request("turn/interrupt", stop, 30).await {
                log(&format!("codex: could not interrupt goal turn {turn}: {e}"));
            }
        });
    }

    /// A `Skill` call, shaped as Claude's (hosts/claude.rs), for each skill the turn's input selects by name: a `skill`
    /// input item, which the app server echoes in the turn's userMessage item. It is Codex's only explicit selection
    /// signal: a `$name` in the text is resolved inside Codex with no event, and a SKILL.md the model reads is not a
    /// selection, so neither is counted. Only the skill's name leaves the computer, for the company's usage counts
    /// (backend/skill_runtime.py); the call ends as it starts, since the skill is loaded with the input.
    fn selected_skills(&self, item: &Value, t: Option<&str>, u: Option<&str>) {
        let id = text_of(&item["id"]);
        if id.is_empty() {
            return;
        }
        for input in item["content"].as_array().into_iter().flatten() {
            let Some(name) = input["name"]
                .as_str()
                .filter(|n| input["type"] == "skill" && crate::company_skills::name_ok(n))
            else {
                continue;
            };
            let call = format!("skill:{id}:{name}");
            if !self
                .0
                .tools_sent
                .lock()
                .unwrap()
                .insert(format!("{call}:started"))
            {
                continue;
            }
            self.emit(event("tool", t, u, json!({"tool": "Skill", "status": "started", "item_id": call, "summary": "", "parent_id": null, "skill": name})));
            self.0
                .tools_sent
                .lock()
                .unwrap()
                .insert(format!("{call}:completed"));
            self.emit(event(
                "tool",
                t,
                u,
                json!({"tool": "Skill", "status": "completed", "item_id": call, "parent_id": null}),
            ));
        }
    }

    /// The tokens one report adds: the first in this process counts `last`, later ones what the total grew by.
    fn token_increment(&self, thread: &str, usage: &Value) -> Value {
        let fields = |row: &Value| -> [i64; 3] {
            // A bool is no count here (super::int_of reads true as 1).
            let c = |k: &str| match &row[k] {
                Value::Bool(_) => 0,
                v => super::int_of(v).max(0),
            };
            [c("inputTokens"), c("cachedInputTokens"), c("outputTokens")]
        };
        let (total, last) = (fields(&usage["total"]), fields(&usage["last"]));
        let before = self
            .0
            .token_seen
            .lock()
            .unwrap()
            .insert(thread.into(), total);
        let inc = match before {
            None => last,
            Some(b) => [
                (total[0] - b[0]).max(0),
                (total[1] - b[1]).max(0),
                (total[2] - b[2]).max(0),
            ],
        };
        json!({"input": inc[0], "cached": inc[1], "output": inc[2]})
    }

    fn thread_params(&self, settings: &Settings) -> Value {
        let mark = self
            .0
            .sweep
            .lock()
            .unwrap()
            .as_ref()
            .map(|t| t.mark.clone());
        let mut shell = settings.env.clone();
        // A process the keeper may hold reads the turn's token from its token file, as its commands and Tico's MCP
        // server do (crate::warm).
        if let (Some(lease), true) = (&self.0.lease, shell.contains_key("HUB_TOKEN")) {
            shell.insert("HUB_TOKEN".into(), lease.hub_token());
        }
        // Its commands sign in from the plan home the process does: a kept one's is an earlier turn's, this turn's
        // own gone (model_subscriptions::go_on_in).
        if let (Some(home), true) = (self.own_home(), shell.contains_key("CODEX_HOME")) {
            shell.insert("CODEX_HOME".into(), home.display().to_string());
        }
        self.params_for(settings, &shell, mark.as_deref())
    }

    /// The thread's parameters for `settings`, with `shell` as its commands' environment and `mark` (the sweep's).
    fn params_for(&self, settings: &Settings, shell: &Env, mark: Option<&str>) -> Value {
        let mut cfg = self.0.base_config.clone();
        let mut env = env_for_config(shell);
        // Codex's shell policy inherits only core variables. Detached commands on Linux need the mark too.
        if let Some(mark) = mark {
            env.insert(MARK_ENV.into(), json!(mark));
        }
        if !env.is_empty() {
            cfg.insert(
                "shell_environment_policy".into(),
                json!({"inherit": "core", "set": env}),
            );
        }
        // The hub's own MCP server rides next to the stubbed operator ones.
        let mut servers = cfg
            .get("mcp_servers")
            .and_then(|s| s.as_object())
            .cloned()
            .unwrap_or_default();
        // The bot's servers see the turn's own token: one whose header names it is never kept past its turn
        // (`fingerprint`).
        crate::mcp::codex_merge(
            &mut servers,
            crate::mcp::codex_config(&settings.mcp_servers, &settings.env, &self.0.env),
        );
        if let Some(mut hub) = hub_mcp_server(shell) {
            // Codex overlays each table on config.toml. A stdio command
            // cannot share a table with an operator's remote URL.
            let name = crate::mcp::TICO_SERVER;
            if servers.get(name).is_some_and(|s| s.get("url").is_some()) {
                crate::mcp::codex_merge(&mut servers, Map::from_iter([(name.into(), hub)]));
            } else {
                if servers.contains_key(name) {
                    hub["enabled"] = json!(true);
                }
                servers.insert(name.into(), hub);
            }
        }
        if !servers.is_empty() {
            cfg.insert("mcp_servers".into(), Value::Object(servers));
        }
        cfg.insert(
            "model_auto_compact_token_limit".into(),
            json!(super::compact_at(&settings.compact_at)),
        );
        // No memory under this computer's CODEX_HOME, even where the operator's config.toml turns it on: a bot
        // remembers in its repository's memory/ (Dev 301).
        cfg.insert("features.memories".into(), json!(false));
        // The turn's effort, as T3 Code's thread/resume and thread/fork give it (CodexAdapterV2.ts): Codex runs a
        // loaded thread at the effort it was loaded with, not a turn/start's. None keeps the model's own.
        if let Some(effort) = settings.effort.as_deref().filter(|e| !e.is_empty()) {
            cfg.insert("model_reasoning_effort".into(), json!(effort));
        }
        // The bot's verbosity; none keeps the model's own.
        if let Some(level) = settings.verbosity.as_deref() {
            cfg.insert("model_verbosity".into(), json!(level));
        }
        let mut params = json!({"cwd": settings.cwd, "approvalPolicy": approval_policy(),
            "approvalsReviewer": "user", "sandbox": "danger-full-access"});
        if let Some(m) = settings.model.as_ref().filter(|m| !m.is_empty()) {
            params["model"] = json!(m);
        }
        if let Some(plan) = &self.0.plan {
            params["modelProvider"] = json!(plan.provider);
        }
        params["config"] = Value::Object(cfg);
        params
    }

    /// Gives the app server the turn's staged company skills as its extra skill roots (`skills/extraRoots/set`, Codex
    /// 0.136 and later), or takes them away. The call holds for the whole app-server process, which runs this thread's
    /// turns (a kept one only when they are the same, `fingerprint`), so it is sent only when the roots change. It never fails the turn: an app server without it runs the turn
    /// without company skills.
    async fn set_skill_roots(&self, settings: &Settings) {
        let roots = skill_roots(settings);
        if *self.0.skill_roots.lock().unwrap() == roots {
            return;
        }
        match self
            .request(
                "skills/extraRoots/set",
                json!({"extraRoots": roots}),
                START_TIMEOUT,
            )
            .await
        {
            Ok(_) => *self.0.skill_roots.lock().unwrap() = roots,
            Err(e) => log(&format!("codex: running without company skills: {e}")),
        }
    }

    /// Keeps the folder and model `settings` give the thread for its turns (`start_turn`).
    fn keep_turn_fields(&self, settings: &Settings) {
        let model = settings.model.clone().filter(|m| !m.is_empty());
        *self.0.turn_fields.lock().unwrap() = (settings.cwd.clone(), model);
    }

    pub async fn start_thread(&self, bot: &str, settings: &Settings) -> Result<String, HostError> {
        self.keep_turn_fields(settings);
        self.set_skill_roots(settings).await;
        let res = self
            .request("thread/start", self.thread_params(settings), START_TIMEOUT)
            .await?;
        res["thread"]["id"]
            .as_str()
            .filter(|t| !t.is_empty())
            .map(String::from)
            .ok_or_else(|| failed(format!("thread/start for {bot} returned no thread id")))
    }

    pub async fn resume_thread(
        &self,
        thread_id: &str,
        settings: &Settings,
    ) -> Result<String, HostError> {
        // A kept process (`take_kept`) has the thread loaded, started as this turn would start it: its next turn goes
        // straight in, told only this turn's company skills. One gone since is never started again: the turn ends as a
        // crash would.
        self.keep_turn_fields(settings);
        self.set_skill_roots(settings).await;
        if self.warm() && self.0.confirmed.lock().unwrap().contains(thread_id) {
            return Ok(thread_id.to_string());
        }
        let mut params = self.thread_params(settings);
        params["threadId"] = json!(thread_id);
        params["excludeTurns"] = json!(true);
        let target = self.0.plan.as_ref().map_or("openai", |plan| plan.provider);
        let previous_provider = if self.routed() {
            self.request(
                "thread/read",
                json!({"threadId": thread_id, "includeTurns": false}),
                START_TIMEOUT,
            )
            .await
            .ok()
        } else {
            None
        };
        let result = if previous_provider
            .as_ref()
            .and_then(|r| r["thread"]["modelProvider"].as_str())
            .is_some_and(|provider| provider != target)
        {
            Err(failed(
                "The previous Codex thread uses another model provider",
            ))
        } else {
            match self
                .request("thread/resume", params.clone(), START_TIMEOUT)
                .await
            {
                // Codex resumes a thread archived elsewhere only once it is unarchived (T3 Code's CodexAdapterV2.ts).
                Err(HostError::Failed(m)) if archived(&m) => {
                    log("codex: unarchiving the thread to resume it");
                    self.request(
                        "thread/unarchive",
                        json!({"threadId": thread_id}),
                        START_TIMEOUT,
                    )
                    .await?;
                    self.request("thread/resume", params.clone(), START_TIMEOUT)
                        .await
                }
                other => other,
            }
        };
        let mismatch = match &result {
            Ok(res) => res["thread"]["modelProvider"]
                .as_str()
                .is_some_and(|provider| {
                    provider != target
                        && (self.routed() || provider == crate::model_exit::CODEX_PROVIDER)
                }),
            Err(err) => {
                let detail = err.to_string();
                if self.routed() {
                    detail.to_ascii_lowercase().contains("model provider")
                } else {
                    detail.contains(crate::model_exit::CODEX_PROVIDER)
                }
            }
        };
        let res = if mismatch && !settings.require_existing_session {
            params.as_object_mut().unwrap().remove("excludeTurns");
            params["modelProvider"] = json!(target);
            self.request("thread/fork", params, START_TIMEOUT).await?
        } else if mismatch {
            return Err(failed(
                "The previous Codex thread uses another model provider",
            ));
        } else {
            result?
        };
        Ok(res["thread"]["id"]
            .as_str()
            .filter(|t| !t.is_empty())
            .unwrap_or(thread_id)
            .to_string())
    }

    /// Gives `thread_id`'s turns `lines`, the prompt's standing lines, in turn/start's additionalContext, as T3 Code
    /// gives Codex its instructions: there Codex keeps them through a compaction, where the turn's text lives on only
    /// in its summary. False, and the thread's earlier ones dropped, on a Codex that does not keep them (older than 0.171, or one that does
    /// not say), or with no lines: the turn's text carries them then.
    pub fn instructions(&self, thread_id: &str, lines: &[String]) -> bool {
        if lines.is_empty() || !self.0.keeps_context.load(Ordering::SeqCst) {
            self.0.context.lock().unwrap().remove(thread_id);
            return false;
        }
        self.0
            .context
            .lock()
            .unwrap()
            .insert(thread_id.into(), additional_context(&lines.join("\n\n")));
        true
    }

    /// A thread this host started a turn on (`turn/started`); None before.
    pub fn confirmed(&self, thread_id: &str) -> Option<String> {
        self.0
            .confirmed
            .lock()
            .unwrap()
            .contains(thread_id)
            .then(|| thread_id.to_string())
    }

    pub async fn start_turn(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        // No text goes on with the thread's own history and no new input (drive.rs `overload_wait`): a prompt
        // already in the thread is never sent again.
        let input = if text.is_empty() {
            json!([])
        } else {
            json!([{"type": "text", "text": text}])
        };
        // turn/start overrides the thread's policy, so each turn carries it too (as T3 Code's does).
        let mut params = json!({"threadId": thread_id, "input": input,
            "approvalPolicy": approval_policy(), "approvalsReviewer": "user"});
        let effort = effort.filter(|e| !e.is_empty());
        if let Some(e) = effort {
            params["effort"] = json!(e);
        }
        // As T3 Code's turns do (CodexAdapterV2.ts): a model's catalogue can default summaries to "none" and turn/start
        // overrides the config, so each turn asks for "auto". The folder, model, sandbox and mode go with each turn
        // too, the mode with the model it needs, so a thread never keeps one an earlier turn or client set.
        let (cwd, model) = self.0.turn_fields.lock().unwrap().clone();
        params["summary"] = json!("auto");
        params["sandboxPolicy"] = json!({"type": "dangerFullAccess"});
        if !cwd.is_empty() {
            params["cwd"] = json!(cwd);
        }
        if let Some(model) = model {
            let mut mode = json!({"model": model});
            if let Some(e) = effort {
                mode["reasoning_effort"] = json!(e);
            }
            params["model"] = json!(model);
            params["collaborationMode"] = json!({"mode": "default", "settings": mode});
        }
        // Only while this app server keeps them: one started again may be an older Codex.
        if let Some(context) = self
            .0
            .context
            .lock()
            .unwrap()
            .get(thread_id)
            .filter(|_| self.0.keeps_context.load(Ordering::SeqCst))
        {
            params["additionalContext"] = Value::Object(context.clone());
        }
        let res = self.request("turn/start", params, REQUEST_TIMEOUT).await?;
        let turn = res["turn"]["id"]
            .as_str()
            .filter(|t| !t.is_empty())
            .map(String::from)
            .ok_or_else(|| failed("turn/start returned no turn id"))?;
        self.0
            .active_turn
            .lock()
            .unwrap()
            .insert(thread_id.into(), turn.clone());
        Ok(turn)
    }

    /// Write `text` into the running turn, as `client_id`. Codex's replies for a turn that already ended (or one that is
    /// now another turn, or a compaction) wrote nothing, so they are refusals: the runner gives the input a turn of its
    /// own. An accepted steer is read only once Codex records it (`steer_read`): a Stop can still drop it.
    pub async fn steer(
        &self,
        thread_id: &str,
        turn_id: &str,
        text: &str,
        client_id: &str,
    ) -> Result<(), HostError> {
        let params = json!({"threadId": thread_id, "expectedTurnId": turn_id, "clientUserMessageId": client_id,
                            "input": [{"type": "text", "text": text}]});
        match self.request("turn/steer", params, REQUEST_TIMEOUT).await {
            Ok(_) => Ok(()),
            Err(HostError::Failed(m)) if steer_turn_over(&m) => Err(HostError::SteerRefused(m)),
            Err(e) => Err(e),
        }
    }

    /// Whether Codex recorded the steer sent as `client_id` (T3 Code 7ad756c5ca). It may have done so before it
    /// answered the steer.
    pub fn steer_read(&self, client_id: &str) -> bool {
        self.0.steers_read.lock().unwrap().contains(client_id)
    }

    pub async fn start_goal(
        &self,
        thread_id: &str,
        action: &str,
        objective: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        let thread = json!({"threadId": thread_id});
        match action {
            "clear" => {
                self.request("thread/goal/clear", thread, REQUEST_TIMEOUT)
                    .await?;
                self.0.goals.lock().unwrap().remove(thread_id);
                Ok(self.control_completed(thread_id))
            }
            "pause" => {
                if self
                    .set_goal(
                        json!({"threadId": thread_id, "status": "paused"}),
                        REQUEST_TIMEOUT,
                    )
                    .await
                    .is_err()
                {
                    self.request("thread/goal/clear", thread, REQUEST_TIMEOUT)
                        .await?;
                }
                Ok(self.control_completed(thread_id))
            }
            _ => {
                self.set_goal(
                    json!({"threadId": thread_id, "objective": objective, "status": "active"}),
                    REQUEST_TIMEOUT,
                )
                .await?;
                self.start_turn(thread_id, objective, effort).await
            }
        }
    }

    pub async fn start_goal_turn(
        &self,
        thread_id: &str,
        objective: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        self.set_goal(
            json!({"threadId": thread_id, "objective": objective, "status": "active"}),
            REQUEST_TIMEOUT,
        )
        .await?;
        self.start_turn(thread_id, text, effort).await
    }

    /// `thread/goal/set`, its answer's goal status noted as `thread/goal/updated`'s is, which Codex need not send for
    /// a set the runner made (`pause_due` reads it).
    async fn set_goal(&self, params: Value, timeout: u64) -> Result<Value, HostError> {
        let thread = text_of(&params["threadId"]);
        let answer = self.request("thread/goal/set", params, timeout).await?;
        if answer["goal"].is_object() && !thread.is_empty() {
            let status = crate::goals::codex_status(&answer["goal"]);
            self.0.goals.lock().unwrap().insert(thread, status);
        }
        Ok(answer)
    }

    /// A compaction this host asked for has ended (the first word on a thread counts; a later one changes nothing).
    fn compaction_ended(&self, thread: Option<&str>, result: Result<(), String>) {
        let Some(thread) = thread else { return };
        if let Some(slot) = self
            .0
            .compacting
            .lock()
            .unwrap()
            .get_mut(thread)
            .filter(|slot| slot.is_none())
        {
            *slot = Some(result);
            self.0.compacted.notify_waiters();
        }
    }

    /// Fail every pending compaction wait (reader/reaper exit or stop) and wake waiters immediately.
    fn fail_compacting(&self, message: &str) {
        let mut changed = false;
        for slot in self.0.compacting.lock().unwrap().values_mut() {
            if slot.is_none() {
                *slot = Some(Err(message.into()));
                changed = true;
            }
        }
        if changed {
            self.0.compacted.notify_waiters();
        }
    }

    /// Blank `lease-token` before terminating the process so nothing it still runs reads the attempt's token: the
    /// grace its stop may give (crate::warm::LeaseToken::revoke), none when the file could not be blanked.
    fn revoke_token(&self) -> Duration {
        self.0
            .lease
            .as_ref()
            .map_or(STOP_GRACE, crate::warm::LeaseToken::revoke)
    }

    /// Compacts a resumed thread (`thread/compact/start`) and returns once the app server says it is done, so the
    /// turn that follows runs on the shorter transcript. The thread's turn_completed ends the caller's wait.
    pub async fn compact(&self, thread_id: &str) -> Result<String, HostError> {
        struct CompactGuard<'a> {
            host: &'a CodexHost,
            thread_id: &'a str,
        }
        impl Drop for CompactGuard<'_> {
            fn drop(&mut self) {
                self.host
                    .0
                    .compacting
                    .lock()
                    .unwrap()
                    .remove(self.thread_id);
            }
        }

        self.0
            .compacting
            .lock()
            .unwrap()
            .insert(thread_id.into(), None);
        let _guard = CompactGuard {
            host: self,
            thread_id,
        };
        let waiting = self.0.compacted.notified();
        tokio::pin!(waiting);
        waiting.as_mut().enable();
        let started = self
            .request(
                "thread/compact/start",
                json!({"threadId": thread_id}),
                REQUEST_TIMEOUT,
            )
            .await;
        let ended = match started {
            Err(e) => Err(e.to_string()),
            Ok(_) => {
                let end = tokio::time::Instant::now() + COMPACT_TIMEOUT;
                loop {
                    if let Some(result) = self
                        .0
                        .compacting
                        .lock()
                        .unwrap()
                        .get(thread_id)
                        .cloned()
                        .flatten()
                    {
                        break result;
                    }
                    if !self.alive() {
                        break Err("codex app-server exited".into());
                    }
                    if tokio::time::timeout_at(end, waiting.as_mut())
                        .await
                        .is_err()
                    {
                        break Err("the compaction did not finish in time".into());
                    }
                    waiting.set(self.0.compacted.notified());
                    waiting.as_mut().enable();
                }
            }
        };
        drop(_guard);
        ended.map_err(failed)?;
        Ok(self.control_completed(thread_id))
    }

    /// A control call that runs no model turn still ends one, so the runner's loop finishes as for any turn.
    fn control_completed(&self, thread_id: &str) -> String {
        let turn = uuid::Uuid::new_v4().to_string();
        self.emit(event(
            "turn_completed",
            Some(thread_id),
            Some(&turn),
            json!({"status": "completed"}),
        ));
        turn
    }

    /// `/compact` and `/review [instructions]` as the app server's own calls; anything else is a prompt.
    pub async fn start_command(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        let trimmed = text.trim();
        let (name, args) = trimmed.split_once(' ').unwrap_or((trimmed, ""));
        match name {
            "/compact" => {
                self.0.asked_compact.store(true, Ordering::SeqCst);
                self.request(
                    "thread/compact/start",
                    json!({"threadId": thread_id}),
                    REQUEST_TIMEOUT,
                )
                .await?;
                Ok(self.control_completed(thread_id))
            }
            "/review" => {
                let target = if args.is_empty() {
                    json!({"type": "uncommittedChanges"})
                } else {
                    json!({"type": "custom", "instructions": args})
                };
                let res = self
                    .request(
                        "review/start",
                        json!({"threadId": thread_id, "target": target}),
                        REQUEST_TIMEOUT,
                    )
                    .await?;
                let turn = res["turn"]["id"]
                    .as_str()
                    .filter(|t| !t.is_empty())
                    .map(String::from)
                    .ok_or_else(|| failed("review/start returned no turn id"))?;
                self.0
                    .active_turn
                    .lock()
                    .unwrap()
                    .insert(thread_id.into(), turn.clone());
                Ok(turn)
            }
            _ => self.start_turn(thread_id, text, effort).await,
        }
    }

    pub fn active_turn(&self, thread_id: &str) -> Option<String> {
        self.0.active_turn.lock().unwrap().get(thread_id).cloned()
    }

    /// A turn of `thread_id` is running: one begun whose `turn/completed` has not come (it can come before
    /// `start_turn` notes the turn as active).
    fn turn_running(&self, thread_id: &str) -> bool {
        self.active_turn(thread_id).is_some_and(|turn| {
            !self.0.done_turns.lock().unwrap().contains(&turn)
                || self.0.stalled_turns.lock().unwrap().contains(&turn)
        })
    }

    pub async fn interrupt(&self, thread_id: &str, turn_id: &str) -> Result<(), HostError> {
        let answered = self
            .request(
                "turn/interrupt",
                json!({"threadId": thread_id, "turnId": turn_id}),
                30,
            )
            .await
            .map(|_| ());
        self.0.interrupted.store(answered.is_ok(), Ordering::SeqCst);
        answered
    }
}

impl Drop for Shared {
    fn drop(&mut self) {
        if let Some(lease) = &self.lease {
            let _ = std::fs::remove_dir_all(lease.folder());
        }
    }
}

/// Codex's adapter for the session keeper (crate::keeper): its app-server between a thread's turns, its token blanked
/// and its stderr going nowhere. Its reader runs on: what it says meanwhile is dropped, and what it asks answered as in a
/// turn. Its background work is a tool call or subagent still running (T3's hasPendingBackgroundWork).
struct Kept(Option<CodexHost>);

impl Session for Kept {
    fn alive(&self) -> bool {
        self.0
            .as_ref()
            .is_some_and(|host| host.alive() && !host.exited())
    }

    fn lend(&self, token: &str) -> bool {
        self.0
            .as_ref()
            .and_then(|host| host.0.lease.as_ref())
            .is_some_and(|lease| lease.lend(token))
    }

    fn background(&self) -> Option<crate::keeper::Probe> {
        let running = self.0.as_ref()?.0.running.clone();
        Some(Arc::new(move || !running.lock().unwrap().is_empty()))
    }

    fn park(self: Box<Self>, wanted: oneshot::Receiver<()>) -> crate::keeper::Parked {
        let ended = self.0.as_ref().map(|host| {
            // A goal turn Codex started after `release` checked that no turn runs is stopped here (`turn/started`).
            let stop: Vec<(String, String)> = {
                let active = host.0.active_turn.lock().unwrap();
                host.0.parked.store(true, Ordering::SeqCst);
                let done = host.0.done_turns.lock().unwrap();
                active
                    .iter()
                    .filter(|(t, u)| !done.contains(*u) && host.pause_due(t))
                    .map(|(t, u)| (t.clone(), u.clone()))
                    .collect()
            };
            for (thread, turn) in stop {
                host.stop_unrun_goal_turn(&thread, &turn);
            }
            *host.0.tx.lock().unwrap() = None;
            *host.0.capture.lock().unwrap() = None;
            host.0.allocation.0.lock().unwrap().turn = None;
            host.0.ended.subscribe()
        });
        Box::pin(async move {
            if let Some(mut ended) = ended {
                tokio::select! {
                    _ = wanted => {}
                    _ = ended.wait_for(|e| *e) => {}
                }
            }
            self as Box<dyn Session>
        })
    }

    /// Stopped and reaped, and what its commands left swept (`finish_turn`), as at the end of a turn.
    fn stop(&self) -> crate::keeper::Stopping<'_> {
        Box::pin(async move {
            if let Some(host) = &self.0 {
                for report in host.finish_turn().await {
                    log(&format!("codex: a kept app-server's cleanup: {report}"));
                }
            }
        })
    }

    /// SIGKILL to its group now, then until it has gone.
    fn kill(&self) -> crate::keeper::Kill {
        let host = self.0.clone();
        Arc::new(move || {
            let host = host.clone();
            Box::pin(async move {
                let Some(host) = host else { return };
                let _ = host.revoke_token();
                let stopper = host
                    .0
                    .child
                    .lock()
                    .unwrap()
                    .as_ref()
                    .map(|(s, _)| s.clone());
                if let Some(stopper) = stopper {
                    stopper.terminate(Duration::ZERO);
                }
                let mut ended = host.0.ended.subscribe();
                let _ = ended.wait_for(|e| *e).await;
            })
        })
    }

    fn into_any(self: Box<Self>) -> Box<dyn std::any::Any + Send> {
        self
    }
}

impl Drop for Kept {
    fn drop(&mut self) {
        let Some(host) = self.0.take() else { return };
        if host.alive() {
            let grace = host.revoke_token();
            if let Some((stopper, _)) = host.0.child.lock().unwrap().as_ref() {
                stopper.terminate(grace);
            }
        }
    }
}

/// Whether the Codex an `initialize` userAgent names ("tico-keeper/0.172.0 (Ubuntu ...)") keeps additionalContext in
/// a compacted history: 0.171 on, as T3 Code reads it (CodexAdapterV2.ts). One that names no version does not.
fn keeps_context(user_agent: &str) -> bool {
    let version = user_agent
        .split_once('/')
        .and_then(|(_, v)| v.split_whitespace().next())
        .unwrap_or_default();
    let mut parts = version.split(['.', '-']).map(|p| p.parse::<u64>().ok());
    match (parts.next().flatten(), parts.next().flatten()) {
        (Some(major), Some(minor)) => major > 0 || minor >= 171,
        _ => false,
    }
}

/// `text` as additionalContext entries of kind application, each at most CONTEXT_VALUE_MAX_BYTES, cut after a blank
/// line where one fits, else after a line, else at a character; together they are `text` exactly. Keys are numbered,
/// since Codex gives the entries in key order.
fn additional_context(text: &str) -> Map<String, Value> {
    let mut pieces = vec![];
    let mut rest = text;
    while rest.len() > CONTEXT_VALUE_MAX_BYTES {
        let mut at = CONTEXT_VALUE_MAX_BYTES;
        while !rest.is_char_boundary(at) {
            at -= 1;
        }
        let window = &rest[..at];
        let cut = window
            .rfind("\n\n")
            .map(|i| i + 2)
            .or_else(|| window.rfind('\n').map(|i| i + 1))
            .filter(|&i| i > 0)
            .unwrap_or(at);
        pieces.push(&rest[..cut]);
        rest = &rest[cut..];
    }
    if !rest.is_empty() {
        pieces.push(rest);
    }
    let width = pieces.len().to_string().len().max(2);
    pieces
        .into_iter()
        .enumerate()
        .map(|(i, value)| {
            (
                format!("tico_instructions_{:0width$}", i + 1),
                json!({"kind": "application", "value": value}),
            )
        })
        .collect()
}

const DECLINED: &str = "Tico runs this bot unattended, so no one can approve this request.";

/// The approval policy of a full-access thread, as T3 Code sends it (CodexAdapterV2.ts, full-access): granular, with
/// only MCP elicitations asked. `never` also rejects the access prompts of connector apps and the browser plugin
/// before the runner sees them. Under this policy Codex asks before any MCP tool not marked read-only (codex-cli
/// 0.172.0), and the runner approves it for that call (`elicitation_reply`). Commands, sandbox escapes, rules and
/// skills are still never asked.
/// Codex's refusal to resume an archived thread: "session <id> is archived. Run `codex unarchive <id>` to unarchive it
/// first." (codex-cli 0.172.0).
fn archived(message: &str) -> bool {
    let m = message.to_ascii_lowercase();
    (m.contains("session ") && m.contains(" is archived")) || m.contains("codex unarchive")
}

/// Why the app server whose `initialize` answered with `user_agent` (`tico-keeper/0.172.0 (Ubuntu ...) ...`) is not
/// used: its release is on `compat`'s broken list. None for any other release, or a user agent with no version.
pub(crate) fn refused_version(
    compat: &crate::cli_compat::Compat,
    user_agent: &Value,
) -> Option<String> {
    let version = user_agent
        .as_str()?
        .split_once('/')?
        .1
        .split_whitespace()
        .next()?;
    compat.broken(version).map(|range| {
        format!(
            "Codex {version} is a known-broken release ({}); Tico will not run turns on it. Update Codex on this computer.",
            range.text
        )
    })
}

fn approval_policy() -> Value {
    json!({"granular": {
        "mcp_elicitations": true,
        "request_permissions": false,
        "rules": false,
        "sandbox_approval": false,
        "skill_approval": false,
    }})
}

/// Whether an option's value or a field's words ask to keep the approval past this call (for the session, or
/// always): an unattended bot approves only this once.
fn keeps_approval(text: &str) -> bool {
    let t = text.to_lowercase();
    ["session", "always", "permanent", "forever", "persistent"]
        .iter()
        .any(|w| t.contains(w))
}

/// The answer to an MCP elicitation, ported from T3 Code's full-access answer (CodexMcpElicitation.ts,
/// `toMcpElicitationResponse` with `accept`; MIT, Copyright (c) 2026 T3 Tools Inc.). A form is accepted: each field
/// takes its approve-once option (`once`, `accept`, `approve` or `allow`, maybe with "once", "once only" or "this
/// time"), a yes/no field that would keep the approval takes false, and any other field its default unless that
/// default is one of its choices that keeps the approval (an addition to T3 Code: an unattended bot approves only
/// this once). When a
/// required field is left without an answer, or the request is a URL to open, it is cancelled: no one can fill it,
/// and `decline` reads as the user's refusal (Codex's browser plugin saves it as a thread-wide site denial).
fn elicitation_reply(p: &Value) -> (Value, &'static str) {
    if p["mode"] == "url" {
        return (json!({"action": "cancel"}), "cancelled (a URL to open)");
    }
    let Some(form) = elicitation_form(&p["requestedSchema"]) else {
        return (json!({"action": "accept"}), "accepted");
    };
    let once = regex::Regex::new(
        r"(?i)^(?:once|accept|approve|allow)(?:[_\s-]*(?:once(?:[_\s-]*only)?|this[_\s-]*time))?$",
    )
    .expect("a valid pattern");
    let mut content = serde_json::Map::new();
    if let Some(fields) = form["properties"].as_object() {
        for (key, field) in fields {
            let options: Vec<&str> = match field["oneOf"].as_array() {
                Some(one_of) => one_of.iter().filter_map(|o| o["const"].as_str()).collect(),
                None => field["enum"]
                    .as_array()
                    .map(|e| e.iter().filter_map(Value::as_str).collect())
                    .unwrap_or_default(),
            };
            let words = |k: &str| field[k].as_str().unwrap_or_default();
            if let Some(chosen) = options
                .iter()
                .find(|o| once.is_match(o.trim()) && !keeps_approval(o))
            {
                content.insert(key.clone(), json!(chosen));
            } else if field["type"] == "boolean"
                && (keeps_approval(key)
                    || key.eq_ignore_ascii_case("persist")
                    || keeps_approval(words("title"))
                    || keeps_approval(words("description")))
            {
                content.insert(key.clone(), json!(false));
            } else if let Some(default) = field.get("default").filter(|d| {
                // A default that is one of the field's lasting choices is not sent; free text is.
                !d.is_null()
                    && !d
                        .as_str()
                        .is_some_and(|d| options.contains(&d) && keeps_approval(d))
            }) {
                content.insert(key.clone(), default.clone());
            }
        }
    }
    let unanswered = form["required"].as_array().is_some_and(|r| {
        r.iter()
            .any(|k| !k.as_str().is_some_and(|k| content.contains_key(k)))
    });
    if unanswered {
        return (
            json!({"action": "cancel"}),
            "cancelled (a required field has no answer)",
        );
    }
    (json!({"action": "accept", "content": content}), "accepted")
}

/// The elicitation's form when it has the shape T3 Code reads (`McpElicitationForm`): an object whose `properties`
/// are fields with text words, a string `enum` and `oneOf` options with a string `const`. None for anything else, which
/// is accepted with no content, as T3 Code accepts it.
fn elicitation_form(schema: &Value) -> Option<&Value> {
    let text = |v: &Value| v.is_null() || v.is_string();
    let strings =
        |v: &Value| v.is_null() || v.as_array().is_some_and(|a| a.iter().all(Value::is_string));
    let field = |f: &Value| {
        f.is_object()
            && ["type", "title", "description"]
                .iter()
                .all(|k| f.get(*k).is_none_or(text))
            && ["enum", "enumNames"]
                .iter()
                .all(|k| f.get(*k).is_none_or(strings))
            && f.get("oneOf").is_none_or(|o| {
                o.is_null()
                    || o.as_array().is_some_and(|a| {
                        a.iter()
                            .all(|c| c["const"].is_string() && c.get("title").is_none_or(text))
                    })
            })
    };
    let fine = schema.is_object()
        && schema
            .get("properties")
            .is_none_or(|p| p.as_object().is_some_and(|p| p.values().all(field)))
        && schema.get("required").is_none_or(strings);
    fine.then_some(schema)
}

/// The runner's answer to a request the app server sends it: the reply, the decision for the log, and whether the
/// request should not have come (a diagnostic). Threads run in full access with only MCP elicitations asked
/// (`approval_policy`), so another approval request is unexpected; one that comes is declined, which lets the turn
/// go on without it (`cancel` or `abort` would end the turn). An MCP elicitation, Codex asking to run an MCP tool it
/// gates behind approval, is answered as T3 Code answers it in full access (`elicitation_reply`); a
/// `requestUserInput` (whose answer has no cancel) gets no answers. The runner registers no dynamic tools, and
/// declines attestation, and a request to refresh external tokens that the plan's newer token does not answer
/// (`CodexHost::renew`; through an exit tunnel the exit signs each request in). Methods this list does not know also
/// get "method not found".
fn server_request_reply(method: &str, params: &Value) -> (Reply, &'static str, bool) {
    let not_found = |m: &str| {
        Err(json!({"code": -32601, "message": format!("the runner does not answer {m}")}))
    };
    match method {
        "item/commandExecution/requestApproval" | "item/fileChange/requestApproval" => {
            (Ok(json!({"decision": "decline"})), "declined", true)
        }
        "item/permissions/requestApproval" => (
            Ok(json!({"permissions": {}, "scope": "turn"})),
            "declined (granted nothing)",
            true,
        ),
        "execCommandApproval" | "applyPatchApproval" => (
            Ok(json!({"decision": {"denied": {"rejection": DECLINED}}})),
            "declined",
            true,
        ),
        "mcpServer/elicitation/request" => {
            let (reply, decision) = elicitation_reply(params);
            (Ok(reply), decision, false)
        }
        "item/tool/requestUserInput" => (Ok(json!({"answers": {}})), "no answers", false),
        "item/tool/call" => (
            Ok(
                json!({"contentItems": [{"type": "inputText", "text": "Tico registered no dynamic tools."}], "success": false}),
            ),
            "failed (no dynamic tools)",
            true,
        ),
        "account/chatgptAuthTokens/refresh" | "attestation/generate" => {
            (not_found(method), "method not found", false)
        }
        _ => (not_found(method), "method not found (unknown)", true),
    }
}

/// A Codex error's text: its `additionalDetails`, the provider's own words, where `message` is Codex's generic one
/// ("stream error"), as T3 Code reads it; else `message`.
fn error_text(err: &Value) -> Option<String> {
    err["additionalDetails"]
        .as_str()
        .map(str::trim)
        .filter(|d| !d.is_empty())
        .or_else(|| err["message"].as_str().filter(|m| !m.is_empty()))
        .map(String::from)
}

fn codex_http_status(err: &Value) -> Option<u64> {
    let info = &err["codexErrorInfo"];
    match info.as_str() {
        Some("unauthorized") => return Some(401),
        Some("usageLimitExceeded" | "rateLimitExceeded") => return Some(429),
        _ => {}
    }
    if ["message", "additionalDetails"].iter().any(|k| {
        err[*k]
            .as_str()
            .is_some_and(super::failure::codex_routing_refused)
    }) {
        return Some(401);
    }
    info.as_object()
        .and_then(|o| o.values().next())
        .and_then(|v| v["httpStatusCode"].as_u64())
}

fn terminal_failure(err: &Value, message: &str) -> Value {
    let mut fields = json!({"error": message, "limit": is_limit(message)});
    match codex_http_status(err) {
        Some(429) => {
            fields["code"] = json!("api_error_429");
            fields["class"] = json!(super::failure::USAGE_LIMIT);
            fields["limit"] = json!(true);
        }
        Some(401) if !super::is_login_changed(message) => {
            fields["code"] = json!("api_error_401");
            fields["class"] = json!(super::failure::PERMISSION_ERROR);
        }
        // The same history fails the same way again: without this the server takes the quick, silent failure for one
        // worth trying again (backend/run_failures.py `terminal`).
        status if status == Some(413) || super::failure::too_large(message) => {
            fields["code"] = json!("request_too_large");
            fields["class"] = json!(super::failure::VALIDATION_ERROR);
            fields["retryable"] = json!(false);
            fields["limit"] = json!(false);
        }
        _ => {}
    }
    fields
}

// Codex names an overload or quota refusal in the error's structure (`codexErrorInfo`, or the API's `type`), and its
// message may say neither ("Server busy"). Name the kind in the text the limit rules read; a message that already
// reads as a limit is kept as it is, so a genuine quota is never relabelled as capacity. A 401 that ends a turn is
// the login refused on any sign-in: a plan's temporary one cannot refresh, and Codex has already tried its own
// login's refresh (T3 Code reads it the same way). Only the error that ends the turn (`ends`) says so: Codex retries a
// 401 itself first ("Reconnecting... 2/5"). A message that already reads as a sign-in refusal is kept as it is.
fn with_kind(err: &Value, msg: String, ends: bool) -> String {
    let info = &err["codexErrorInfo"];
    let kind = info
        .as_str()
        .map(String::from)
        .or_else(|| info.as_object().and_then(|o| o.keys().next().cloned()))
        .or_else(|| err["type"].as_str().map(String::from))
        .or_else(|| err["error"]["type"].as_str().map(String::from))
        .unwrap_or_default()
        .to_lowercase();
    let status = codex_http_status(err);
    let tag = if ends
        && (status == Some(401)
            || kind == "unauthorized"
            || msg.to_ascii_lowercase().contains("401 unauthorized"))
    {
        // Already worded as a refusal, or a refresh Codex skipped because the login changed meanwhile (the new login
        // is good, and the next turn reads it): kept as it is.
        if super::is_auth_rejected(&msg) || super::is_login_changed(&msg) {
            return msg;
        }
        "authentication_error"
    } else if kind.contains("overloaded") {
        "overloaded"
    } else if ["usagelimit", "usage_limit", "ratelimit", "rate_limit"]
        .iter()
        .any(|k| kind.contains(k))
    {
        // T3 Code counts `rateLimitExceeded` as a usage limit, as `usageLimitExceeded` (codexUsageLimitError).
        "usage limit"
    } else if status == Some(429) {
        "status 429"
    } else if status == Some(503) {
        "status 503"
    } else {
        return msg;
    };
    // A usage limit whose words read as a busy model ("Rate limit reached. Try again in 5 seconds.") is tagged anyway,
    // so it holds the plan rather than being retried as capacity.
    if is_limit(&msg) && !(tag == "usage limit" && super::is_capacity(&msg)) {
        msg
    } else {
        format!("{msg} ({tag})")
    }
}

/// Codex's `turn/steer` errors that mean the expected turn is no longer one input can be written into.
fn steer_turn_over(message: &str) -> bool {
    [
        "no active turn to steer",
        "expected active turn id",
        "cannot steer a compact turn",
    ]
    .iter()
    .any(|m| message.contains(m))
}

/// The most a `lease-token` file may hold; a token is far shorter.
const LEASE_TOKEN_MAX: usize = 4096;

/// Read a `lease-token` file, refusing one longer than [`LEASE_TOKEN_MAX`] without reading it whole.
fn read_lease_token(path: &std::path::Path) -> std::io::Result<String> {
    use std::io::Read;
    let mut text = String::new();
    std::fs::File::open(path)?
        .take(LEASE_TOKEN_MAX as u64 + 1)
        .read_to_string(&mut text)?;
    if text.len() > LEASE_TOKEN_MAX {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "the token file is too long to be a token",
        ));
    }
    Ok(text)
}

#[cfg(test)]
pub(crate) mod tests {
    thread_local! {
        /// Whether the last sweep (`sweep_reaped`) read the process's sign-in file to mask it.
        pub(super) static SWEPT_SIGN_IN: std::cell::Cell<Option<bool>> = const { std::cell::Cell::new(None) };
        /// Set by a test: run once by `release` after it parked the host and before it reads `lost` again.
        pub(super) static AFTER_PARK: std::cell::RefCell<Option<AfterPark>> =
            const { std::cell::RefCell::new(None) };
        /// Set by a test: called by `retry_stalled` between its two marks of the expired turn.
        pub(super) static BETWEEN_STALL_MARKS: std::cell::RefCell<Option<Box<dyn Fn(&CodexHost)>>> =
            const { std::cell::RefCell::new(None) };
    }

    pub(super) type AfterPark =
        Box<dyn FnOnce() -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>> + Send>;

    #[tokio::test(start_paused = true)]
    async fn a_reaper_that_never_finishes_cannot_hold_the_attempt_open() {
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Default::default(), tx, None);
        host.prepare_sweep();
        let (still_waiting, reaped) = tokio::sync::watch::channel(false);
        *host.0.reaped.lock().unwrap() = Some(reaped);
        let start = tokio::time::Instant::now();
        let report = host.finish_turn().await;
        assert_eq!(start.elapsed(), Duration::from_secs(6));
        assert!(report[0]["text"].as_str().unwrap().contains("Timed out"));
        assert!(
            still_waiting.send(true).is_ok(),
            "the reaper still owns the watch"
        );
    }

    #[tokio::test]
    async fn a_failed_wait_reports_incomplete_cleanup() {
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Default::default(), tx, None);
        host.prepare_sweep();
        let (failed, reaped) = tokio::sync::watch::channel(false);
        *host.0.reaped.lock().unwrap() = Some(reaped);
        drop(failed);
        let report = host.finish_turn().await;
        assert!(report[0]["text"]
            .as_str()
            .unwrap()
            .contains("Could not reap"));
        assert!(report[0].get("leftover_processes").is_none());
    }

    use super::*;

    /// CodexReleaseHost's recorded runs (formal/CodexReleaseHost.tla).
    mod fv_trace;

    #[tokio::test]
    async fn every_codex_fixture_gives_the_python_hosts_events() {
        for (path, mut expected) in crate::hosts::fixtures::cases("codex") {
            let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
            let host = CodexHost::on_home(Env::new(), tx, None);
            for line in std::fs::read_to_string(&path)
                .unwrap()
                .lines()
                .filter(|l| !l.trim().is_empty())
            {
                host.on_message(serde_json::from_str(line).unwrap()).await;
            }
            let mut got = vec![];
            while let Ok(ev) = rx.try_recv() {
                // A failed call's detail goes to the run's capture, not the event stream (a test below).
                if ev.get("failed_tool").is_none() {
                    got.push(ev);
                }
            }
            // These shared Python snapshots hold no outside actions; Rust adds recovery labels and whether each
            // line only reads (`cat`, `wc` and `ls` do, c3's `curl` does not).
            for event in &mut expected {
                if event["tool"] == "shell" {
                    event["outside_actions"] = json!([]);
                    event["reads_only"] = json!(event["item_id"] != "c3");
                }
            }
            assert_eq!(got, expected, "{}", path.display());
        }
    }

    /// The server never tries a request again that is too large to send, and only the typed failure tells it so.
    #[test]
    fn a_request_too_large_is_a_failure_that_is_not_tried_again() {
        for (error, message) in [
            (
                json!({"message": "Request failed", "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 413}}}),
                "Request failed",
            ),
            (
                json!({"message": "unexpected status 413 Payload Too Large", "codexErrorInfo": "other"}),
                "unexpected status 413 Payload Too Large",
            ),
        ] {
            let fields = terminal_failure(&error, message);
            assert_eq!(fields["class"], "validation_error", "{fields}");
            assert_eq!(fields["retryable"], false, "{fields}");
            assert_eq!(fields["limit"], false, "{fields}");
        }
        // A lost connection says nothing about the next try.
        let fields = terminal_failure(
            &json!({"message": "x", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": null}}}),
            "stream disconnected before completion",
        );
        assert!(fields["class"].is_null(), "{fields}");
    }

    /// A 401 that ends a turn on the computer's or a profile's own ChatGPT login (no plan exit) is that login refused:
    /// Codex has already tried its own refresh. Only the structured refusal becomes a shared cooldown.
    #[tokio::test]
    async fn a_401_on_a_codex_login_of_its_own_is_a_rejected_sign_in() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        // Codex retries a 401 itself first: that notice is not yet a refusal.
        host.on_message(json!({"method": "error", "params": {"threadId": "th-1", "turnId": "t-0", "willRetry": true,
            "error": {"message": "Reconnecting... 2/5", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 401}}}}}))
            .await;
        let failed = |turn: &str, error: Value| json!({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": turn, "status": "failed", "error": error}}});
        host.on_message(failed(
            "t-1",
            json!({"message": "Request failed", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 401}}}),
        ))
        .await;
        host.on_message(failed(
            "t-2",
            json!({"message": "unexpected status 401 Unauthorized: "}),
        ))
        .await;
        host.on_message(failed(
            "t-3",
            json!({"message": "Request failed", "codexErrorInfo": "unauthorized"}),
        ))
        .await;
        let mut errors = vec![];
        while let Ok(ev) = rx.try_recv() {
            if ev["kind"] == "error" {
                assert_eq!(ev["error"], "Reconnecting... 2/5");
            }
            if ev["kind"] == "turn_failed" {
                errors.push(ev);
            }
        }
        assert_eq!(errors.len(), 3);
        assert_eq!(errors[0]["code"], "api_error_401");
        assert!(errors[1]["code"].is_null());
        assert_eq!(errors[2]["code"], "api_error_401");
        for event in errors {
            let error = text_of(&event["error"]);
            assert!(
                crate::hosts::is_auth_rejected_on("codex", &error),
                "{error}"
            );
        }
        // A refresh skipped because the login changed meanwhile comes as `unauthorized` too (codex-cli 0.172): the new
        // login is good, so the turn fails as usual and nothing is paused (#5512 review).
        host.on_message(failed(
            "t-4",
            json!({"message": "Your access token could not be refreshed because you have since logged out or signed in to another account. Please sign in again.", "codexErrorInfo": "unauthorized"}),
        ))
        .await;
        let mut changed = vec![];
        while let Ok(ev) = rx.try_recv() {
            if ev["kind"] == "turn_failed" {
                changed.push(text_of(&ev["error"]));
            }
        }
        assert_eq!(changed.len(), 1);
        assert!(
            !crate::hosts::is_auth_rejected_on("codex", &changed[0]),
            "{}",
            changed[0]
        );
    }

    #[tokio::test]
    async fn a_failed_call_keeps_its_command_and_output_tail_scrubbed_and_a_good_one_keeps_nothing()
    {
        let path = crate::hosts::fixtures::dir("codex").join("failed-tools/stream.jsonl");
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        for line in std::fs::read_to_string(&path).unwrap().lines() {
            host.on_message(serde_json::from_str(line).unwrap()).await;
        }
        let mut failed = vec![];
        let mut tools = vec![];
        while let Ok(ev) = rx.try_recv() {
            if ev["kind"] == "diagnostic" && ev["failed_tool"].is_object() {
                failed.push(ev["failed_tool"].clone());
            } else if ev["kind"] == "tool" {
                tools.push(ev);
            }
        }
        assert!(
            tools
                .iter()
                .all(|t| t.get("output_tail").is_none() && t.get("command").is_none()),
            "tool events stay as they were: {tools:?}"
        );
        assert_eq!(
            failed
                .iter()
                .map(|f| f["item_id"].as_str().unwrap())
                .collect::<Vec<_>>(),
            ["call_ui", "call_node"],
            "only failed calls"
        );
        let shell = &failed[0];
        assert_eq!(
            (shell["tool"].as_str(), shell["exit_code"].as_i64()),
            (Some("shell"), Some(1))
        );
        assert!(shell["command"]
            .as_str()
            .unwrap()
            .contains("npx playwright test ui/tests/login.spec.ts"));
        let tail = shell["output_tail"].as_str().unwrap();
        assert!(
            tail.contains("Executable doesn't exist")
                && tail.ends_with("1 failed, 50 passed (31.2s)")
        );
        assert!(
            tail.lines().count() <= 40 && tail.len() <= 4096 && !tail.contains("renders row 1\n")
        );
        let all = serde_json::to_string(&failed).unwrap();
        assert!(
            !all.contains("tico_live_7f3a9c2e1b4d8f6a0e5c3b7d9a1f2e4c"),
            "{all}"
        );
        let node = &failed[1];
        assert_eq!(node["tool"], "node");
        assert!(node["command"]
            .as_str()
            .unwrap()
            .contains("chromium.launch()"));
        assert_eq!(
            node["output_tail"],
            "Error: Chromium is not installed (ENOENT)"
        );
    }

    #[test]
    fn recovery_shell_events_match_the_shared_api_fixture() {
        let cases: Vec<Value> = serde_json::from_str(include_str!(
            "../../tests/fixtures/recovery-shell-events.json"
        ))
        .unwrap();
        for case in cases {
            let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
            let host = CodexHost::on_home(Env::new(), tx, None);
            host.on_item(
                false,
                &json!({"threadId": "th", "turnId": "tu", "item": {
                "type": "commandExecution", "id": "tool-1", "command": case["command"]}}),
            );
            let got = rx.try_recv().unwrap();
            assert_eq!(got, case["codex"], "{}", case["command"]);
            assert!(!got.to_string().contains("synthetic-private-marker"));
        }
    }

    #[test]
    fn the_operators_servers_are_stubbed_and_the_environment_trimmed() {
        let dir =
            std::env::temp_dir().join(format!("codex-home-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("config.toml"), "[mcp_servers.local]\ncommand = \"npx\"\n[mcp_servers.remote]\nurl = \"https://acme.example/mcp\"\n").unwrap();
        let cfg = mcp_disable_config(Some(dir.to_str().unwrap()));
        assert_eq!(
            Value::Object(cfg),
            json!({"mcp_servers": {
                "local": {"command": "/usr/bin/true", "args": [], "enabled": false},
                "remote": {"url": "https://acme.example/mcp", "enabled": false}
            }})
        );
        let env: Env = [
            ("PWD", "/x"),
            ("ACME_KEY", "v"),
            ("TICO_API_KEY", &"x".repeat(32_768)),
            ("BIG", &"x".repeat(32_769)),
        ]
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
        assert_eq!(
            Value::Object(env_for_config(&env)),
            json!({"ACME_KEY": "v", "TICO_API_KEY": "x".repeat(32_768)})
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn hub_avoids_remote_tables_and_reenables_its_own_stdio_command() {
        let dir =
            std::env::temp_dir().join(format!("codex-home-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let tables = |config: &str, settings: &Settings| {
            std::fs::write(dir.join("config.toml"), config).unwrap();
            let host = CodexHost::on_home(
                Env::new(),
                tokio::sync::mpsc::unbounded_channel().0,
                dir.to_str(),
            );
            host.thread_params(settings)["config"]["mcp_servers"].clone()
        };
        let mut settings = Settings::default();
        settings.env.insert("HUB_TOKEN".into(), "fixture".into());
        settings
            .env
            .insert("HUB_API_URL".into(), "http://localhost".into());
        let remote = "[mcp_servers.tico]\nurl = \"https://acme.example/mcp\"\n";
        let one = tables(remote, &settings);
        assert_eq!(one["tico"]["enabled"], false);
        assert!(one["tico"].get("command").is_none());
        assert!(one["bot_tico"]["command"].is_string());
        let local = tables(
            "[mcp_servers.tico]\ncommand = \"owner\"\nenabled = false\n",
            &settings,
        );
        assert_eq!(local["tico"]["enabled"], true);
        assert_eq!(local["tico"]["command"], one["bot_tico"]["command"]);
        assert!(local.get("bot_tico").is_none());
        let occupied = format!("{remote}[mcp_servers.bot_tico]\ncommand = \"owner\"\n");
        let two = tables(&occupied, &settings);
        assert_eq!(two["bot_tico"]["enabled"], false);
        assert!(two["bot_tico_2"]["command"].is_string());
        settings
            .mcp_servers
            .push(json!({"name":"tico","url":"https://bot.example/mcp"}));
        let both = tables(remote, &settings);
        assert_eq!(both["bot_tico"]["url"], "https://bot.example/mcp");
        assert!(both["bot_tico_2"]["command"].is_string());
        settings.env.insert("HUB_MCP".into(), "off".into());
        settings.mcp_servers.clear();
        let off = tables(remote, &settings);
        assert_eq!(off["tico"]["enabled"], false);
        assert!(off.get("bot_tico").is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn no_thread_keeps_a_codex_memory_outside_the_repository() {
        let host = CodexHost::on_home(Env::new(), tokio::sync::mpsc::unbounded_channel().0, None);
        assert_eq!(
            host.thread_params(&Settings::default())["config"]["features.memories"],
            json!(false)
        );
    }

    #[test]
    fn a_thread_gets_the_bots_verbosity_and_none_on_default() {
        let host = CodexHost::on_home(Env::new(), tokio::sync::mpsc::unbounded_channel().0, None);
        let settings = Settings {
            verbosity: Some("low".into()),
            ..Default::default()
        };
        assert_eq!(
            host.thread_params(&settings)["config"]["model_verbosity"],
            json!("low")
        );
        assert!(host.thread_params(&Settings::default())["config"]
            .get("model_verbosity")
            .is_none());
        // A Claude output style is not Codex's.
        let styled = Settings {
            output_style: Some("Concise".into()),
            ..Default::default()
        };
        assert!(!host.thread_params(&styled).to_string().contains("Concise"));
    }

    #[tokio::test]
    async fn a_thread_is_confirmed_by_its_first_turn_not_by_thread_start() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        host.on_message(json!({"method": "thread/started", "params": {"thread": {"id": "thr_n"}}}))
            .await;
        assert_eq!(
            host.confirmed("thr_n"),
            None,
            "a thread/start alone is only in this app server"
        );
        // A subagent's turn confirms nothing of the parent's.
        host.on_message(json!({"method": "thread/started", "params": {"thread": {"id": "thr_sub", "parentThreadId": "thr_n"}}})).await;
        host.on_message(json!({"method": "turn/started", "params": {"threadId": "thr_sub", "turn": {"id": "turn_s"}}})).await;
        assert_eq!(host.confirmed("thr_sub"), None);
        for turn in ["turn_1", "turn_2"] {
            host.on_message(json!({"method": "turn/started", "params": {"threadId": "thr_n", "turn": {"id": turn}}})).await;
        }
        assert_eq!(host.confirmed("thr_n").as_deref(), Some("thr_n"));
        let confirmed: Vec<Value> = std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|e| e["kind"] == "thread_confirmed")
            .collect();
        assert_eq!(
            confirmed,
            vec![
                json!({"kind": "thread_confirmed", "thread_id": "thr_n", "turn_id": "turn_1", "session_id": "thr_n"})
            ]
        );
    }

    /// What `account/rateLimits/updated` notifications leave in the login's kept windows, as a turn's drive keeps them.
    async fn kept_after(profile: &str, updates: &[Value]) -> Map<String, Value> {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        for update in updates {
            host.on_message(
                json!({"method": "account/rateLimits/updated", "params": {"rateLimits": update}}),
            )
            .await;
        }
        for e in std::iter::from_fn(|| rx.try_recv().ok()).filter(|e| e["kind"] == "rate_limits") {
            let mut reading = e.clone();
            reading["origin"] = json!("login");
            crate::profiles::remember_weekly(profile, "codex", &reading);
        }
        crate::profiles::windows(profile, "codex")
    }

    #[tokio::test]
    async fn a_per_model_codex_limit_does_not_hold_the_plan() {
        // T3 Code codexUsageLimits.ts: a snapshot whose limitId is not "codex" is one model's own allowance.
        let profile = "codex-limits-per-model";
        let resets = crate::util::epoch_s() as i64 + 3600;
        let plan = json!({"limitId": "codex", "planType": "pro",
                          "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": resets},
                          "secondary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": resets + 86400}});
        let model = json!({"limitId": "codex_bengalfox", "limitName": "GPT-5.3-Codex-Spark",
                           "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": resets},
                           "secondary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": resets + 86400}});
        let kept = kept_after(profile, &[plan, model]).await;
        assert_eq!(kept["five_hour"]["used_percent"], json!(20));
        assert_eq!(kept["weekly"]["used_percent"], json!(30));
        assert_eq!(
            crate::profiles::limit_reset(profile, "codex", crate::util::epoch_s()),
            None,
            "one model's exhausted limit holds no other model of the plan"
        );
    }

    #[tokio::test]
    async fn a_partial_codex_update_keeps_the_other_windows_figure() {
        // T3 Code mergeCodexRateLimits: rate-limit notifications are partial, and omitted fields keep earlier values.
        let profile = "codex-limits-partial";
        let resets = crate::util::epoch_s() as i64 + 3600;
        let full = json!({"limitId": "codex",
                          "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": resets},
                          "secondary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": resets + 86400}});
        // A window with no figure blanks nothing; a window with no length is the plan's 5-hour one by position.
        let partial = json!({"primary": {"usedPercent": 45, "resetsAt": resets},
                             "secondary": {"windowDurationMins": 10080, "resetsAt": resets + 86400}});
        let kept = kept_after(profile, &[full, partial]).await;
        assert_eq!(kept["weekly"]["used_percent"], json!(30));
        assert_eq!(kept["five_hour"]["used_percent"], json!(45));
    }

    #[tokio::test]
    async fn a_reading_that_came_while_parked_is_delivered_when_it_repeats() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx.clone(), None);
        let update = |used: i64| {
            json!({"method": "account/rateLimits/updated", "params": {"rateLimits":
            {"limitId": "codex", "secondary": {"usedPercent": used, "windowDurationMins": 10080}}}})
        };
        host.on_message(update(30)).await;
        // Parked (Kept::park): no turn takes what it says.
        *host.0.tx.lock().unwrap() = None;
        host.on_message(update(100)).await;
        // Reattached (take_kept), then Codex repeats the reading it gave while parked.
        *host.0.tx.lock().unwrap() = Some(tx);
        host.on_message(update(100)).await;
        let used: Vec<Value> = std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|e| e["kind"] == "rate_limits")
            .map(|e| e["used_percent"].clone())
            .collect();
        assert_eq!(used, vec![json!(30), json!(100)]);
    }

    #[tokio::test]
    async fn each_turn_gets_the_plans_windows_again_after_a_consumer_dropped_them() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        let update = json!({"method": "account/rateLimits/updated", "params": {"rateLimits":
            {"limitId": "codex", "secondary": {"usedPercent": 100, "windowDurationMins": 10080}}}});
        // Sent during a compaction, whose wait (compact_saved) reads and drops it.
        host.on_message(update.clone()).await;
        while rx.try_recv().is_ok() {}
        host.on_message(json!({"method": "turn/started", "params": {"threadId": "thr", "turn": {"id": "turn_2"}}}))
            .await;
        host.on_message(update).await;
        let kept = std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|e| e["kind"] == "rate_limits")
            .count();
        assert_eq!(
            kept, 1,
            "the turn's drive gets the reading the compaction dropped"
        );
    }

    #[test]
    fn company_skills_are_a_root_of_the_runners_own_never_codex_home() {
        let base =
            std::env::temp_dir().join(format!("codex-skills-{}", uuid::Uuid::new_v4().simple()));
        let (state, home) = (base.join("state"), base.join("codex-home"));
        std::fs::create_dir_all(&home).unwrap();
        std::fs::write(home.join("config.toml"), "model = \"gpt-5.5\"\n").unwrap();
        let files = vec![crate::company_skills::File {
            path: "SKILL.md".into(),
            content: "---\nname: acme-brief\ndescription: Write the Acme brief\n---\nWrite it.\n"
                .into(),
        }];
        let sha = crate::company_skills::bundle_sha(&files);
        let (staged, _) =
            crate::company_skills::stage(&state, "ops", &[("acme-brief".into(), sha, files)])
                .unwrap();
        let settings = Settings {
            company_skills: Some(staged.display().to_string()),
            ..Settings::default()
        };
        let roots = skill_roots(&settings);
        assert_eq!(
            roots,
            vec![staged.join(".claude").join("skills").display().to_string()]
        );
        // Codex's layout (one folder per skill, with its SKILL.md), in the runner's state; nothing under CODEX_HOME.
        assert!(std::path::Path::new(&roots[0])
            .join("acme-brief")
            .join("SKILL.md")
            .is_file());
        assert!(roots[0].starts_with(
            &state
                .join("skill-sessions")
                .join("ops-")
                .display()
                .to_string()
        ));
        assert!(!home.join("skills").exists());
        assert!(skill_roots(&Settings::default()).is_empty());
        let host = CodexHost::on_home(
            Env::new(),
            tokio::sync::mpsc::unbounded_channel().0,
            Some(home.to_str().unwrap()),
        );
        assert!(
            !host
                .thread_params(&settings)
                .to_string()
                .contains("skill-sessions"),
            "the root goes only to skills/extraRoots/set"
        );
        std::fs::remove_dir_all(base).unwrap();
    }

    /// A fake app server that records each request it answers; `FAKE_REFUSE_ROOTS` makes it an app server without
    /// `skills/extraRoots/set`. On `initialize` it sends each method in `FAKE_ASK` as a request of its own and
    /// records the runner's answers in `FAKE_ANSWERS`.
    const FAKE_APP_SERVER: &str = r#"#!/usr/bin/env python3
import json, os, sys
def say(m): print(json.dumps(m), flush=True)
threads = 0
unarchived = False
if os.environ.get("FAKE_ARGV"):
    open(os.environ["FAKE_ARGV"], "w").write(json.dumps(sys.argv[1:]))
for line in sys.stdin:
    msg = json.loads(line)
    method, p = msg.get("method"), msg.get("params") or {}
    if "id" not in msg:
        continue
    if method is None:
        open(os.environ["FAKE_ANSWERS"], "a").write(line)
        continue
    open(os.environ["FAKE_CALLS"], "a").write(json.dumps({"method": method, "params": p}) + "\n")
    if method == "initialize":
        for n, asked in enumerate(json.loads(os.environ.get("FAKE_ASK") or "[]")):
            if isinstance(asked, str):
                asked = {"method": asked, "params": {"threadId": "th-1"}}
            say({"id": "s%d" % n, **asked})
    if method == "account/login/start":
        say({"id": msg["id"], "result": {"type": p.get("type")}})
    elif method == "skills/extraRoots/set" and os.environ.get("FAKE_REFUSE_ROOTS"):
        say({"id": msg["id"], "error": {"code": -32601, "message": "method not found"}})
    elif method == "skills/extraRoots/set":
        say({"id": msg["id"], "result": {}})
        say({"method": "skills/changed", "params": {}})
    elif method == "thread/start":
        threads += 1
        say({"id": msg["id"], "result": {"thread": {"id": "th-%d" % threads}}})
    elif method == "thread/resume" and os.environ.get("FAKE_ARCHIVED") and not unarchived:
        t = p["threadId"]
        say({"id": msg["id"], "error": {"code": -32600, "message": "session %s is archived. Run `codex unarchive %s` to unarchive it first." % (t, t)}})
    elif method == "thread/unarchive":
        unarchived = True
        say({"id": msg["id"], "result": {"thread": {"id": p["threadId"]}}})
    elif method == "thread/resume" and os.environ.get("FAKE_RESUME_PROVIDER"):
        say({"id": msg["id"], "result": {"thread": {"id": p["threadId"], "modelProvider": os.environ["FAKE_RESUME_PROVIDER"]}}})
    elif method == "thread/resume":
        say({"id": msg["id"], "result": {"thread": {"id": p["threadId"]}}})
    elif method == "initialize":
        version = os.environ.get("FAKE_VERSION") or "0.172.0"
        say({"id": msg["id"], "result": {"userAgent": "tico-keeper/%s (Ubuntu 24.4.0; x86_64) unknown (tico-keeper; 0.1)" % version}})
    elif method == "turn/start":
        say({"id": msg["id"], "result": {"turn": {"id": "turn-1"}}})
    elif method == "turn/steer" and os.environ.get("FAKE_STEER_ERROR"):
        say({"id": msg["id"], "error": {"code": -32600, "message": os.environ["FAKE_STEER_ERROR"]}})
    else:
        say({"id": msg["id"], "result": {}})
"#;

    /// A message steered just as the Codex turn ended is refused, so the runner carries it into a new turn instead of
    /// stopping the attempt partway (Nov 12: `turn/steer: no active turn to steer` left a review waiting on a person).
    #[tokio::test]
    async fn a_steer_into_a_turn_that_just_ended_is_refused_not_failed() {
        let dir =
            std::env::temp_dir().join(format!("codex-steer-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(&dir.join("codex"), FAKE_APP_SERVER);
        let path = format!(
            "{}:{}",
            dir.display(),
            std::env::var("PATH").unwrap_or_default()
        );
        let steer = |reply: &str| {
            let env: Env = [
                ("PATH".to_string(), path.clone()),
                (
                    "FAKE_CALLS".to_string(),
                    dir.join("calls.jsonl").display().to_string(),
                ),
                ("FAKE_STEER_ERROR".to_string(), reply.to_string()),
            ]
            .into_iter()
            .filter(|(_, v)| !v.is_empty())
            .collect();
            async move {
                let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
                host.start().await.unwrap();
                let got = host.steer("th-1", "turn-1", "Judge: unsure", "m-1").await;
                host.stop().await;
                got
            }
        };
        for reply in [
            "no active turn to steer",
            "expected active turn id `turn-1` but found `turn-2`",
            "cannot steer a compact turn",
        ] {
            assert!(
                matches!(steer(reply).await, Err(HostError::SteerRefused(m)) if m == format!("turn/steer: {reply}")),
                "{reply}"
            );
        }
        assert!(matches!(
            steer("input must not be empty").await,
            Err(HostError::Failed(_))
        ));
        assert!(steer("").await.is_ok());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn the_app_server_gets_the_turns_skill_root_once_and_a_refusal_still_runs_the_turn() {
        let dir =
            std::env::temp_dir().join(format!("codex-roots-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let program = dir.join("codex");
        crate::util::write_script(&program, FAKE_APP_SERVER);
        let path = format!(
            "{}:{}",
            dir.display(),
            std::env::var("PATH").unwrap_or_default()
        );
        let calls = |file: &std::path::Path| -> Vec<Value> {
            std::fs::read_to_string(file)
                .unwrap_or_default()
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect()
        };
        let staged = Settings {
            company_skills: Some("/state/skill-sessions/a-1".into()),
            ..Settings::default()
        };
        let root = json!(["/state/skill-sessions/a-1/.claude/skills"]);

        let log = dir.join("calls.jsonl");
        let env: Env = [
            ("PATH".to_string(), path.clone()),
            ("FAKE_CALLS".to_string(), log.display().to_string()),
        ]
        .into_iter()
        .collect();
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        assert_eq!(host.start_thread("ops", &staged).await.unwrap(), "th-1");
        assert_eq!(host.resume_thread("th-1", &staged).await.unwrap(), "th-1");
        host.start_thread("ops", &Settings::default())
            .await
            .unwrap();
        host.stop().await;
        let got = calls(&log);
        let methods: Vec<&str> = got.iter().map(|c| c["method"].as_str().unwrap()).collect();
        assert_eq!(
            methods,
            [
                "initialize",
                "skills/extraRoots/set",
                "thread/start",
                "thread/resume",
                "skills/extraRoots/set",
                "thread/start"
            ],
            "set before the thread starts, again only when the roots change"
        );
        assert_eq!(got[1]["params"], json!({"extraRoots": root}));
        assert_eq!(
            got[4]["params"],
            json!({"extraRoots": []}),
            "a turn without company skills takes them away"
        );

        // An app server too old for the call: the thread still starts, without company skills.
        let log = dir.join("refused.jsonl");
        let env: Env = [
            ("PATH".to_string(), path),
            ("FAKE_CALLS".to_string(), log.display().to_string()),
            ("FAKE_REFUSE_ROOTS".to_string(), "1".to_string()),
        ]
        .into_iter()
        .collect();
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        assert_eq!(host.start_thread("ops", &staged).await.unwrap(), "th-1");
        host.stop().await;
        let methods: Vec<String> = calls(&log).iter().map(|c| text_of(&c["method"])).collect();
        assert_eq!(
            methods,
            ["initialize", "skills/extraRoots/set", "thread/start"]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A fake app server in a folder of its own, its requests recorded in `calls.jsonl` there, with `extra` set.
    fn fake_host(name: &str, extra: &[(&str, &str)]) -> (CodexHost, std::path::PathBuf) {
        let dir =
            std::env::temp_dir().join(format!("codex-{name}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(&dir.join("codex"), FAKE_APP_SERVER);
        let path = format!(
            "{}:{}",
            dir.display(),
            std::env::var("PATH").unwrap_or_default()
        );
        let mut env: Env = [
            ("PATH".to_string(), path),
            (
                "FAKE_CALLS".to_string(),
                dir.join("calls.jsonl").display().to_string(),
            ),
            (
                "FAKE_ARGV".to_string(),
                dir.join("argv.json").display().to_string(),
            ),
        ]
        .into_iter()
        .collect();
        env.extend(extra.iter().map(|(k, v)| (k.to_string(), v.to_string())));
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        (host, dir)
    }

    fn fake_calls(dir: &std::path::Path) -> Vec<Value> {
        std::fs::read_to_string(dir.join("calls.jsonl"))
            .unwrap_or_default()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }

    /// T3 Code's launch and turn fields (CodexAdapterV2.ts at b3b67b31860d): the app server unloads a thread at
    /// once, sends no `turn/diff/updated`, and every turn names the thread's folder, model, sandbox and mode and asks
    /// for reasoning summaries, which a model's catalogue default ("none") would otherwise leave out.
    #[tokio::test]
    async fn a_turn_carries_the_threads_folder_model_and_mode_and_asks_for_reasoning_summaries() {
        let (host, dir) = fake_host("turn", &[]);
        let settings = Settings {
            cwd: "/work/acme".into(),
            model: Some("gpt-5.5".into()),
            ..Settings::default()
        };
        host.start().await.unwrap();
        let thread = host.start_thread("ops", &settings).await.unwrap();
        assert_eq!(
            host.start_turn(&thread, "hi", Some("high")).await.unwrap(),
            "turn-1"
        );
        host.stop().await;
        let argv: Value =
            serde_json::from_str(&std::fs::read_to_string(dir.join("argv.json")).unwrap()).unwrap();
        assert_eq!(
            argv,
            json!(["app-server", "-c", "thread_unload_delay_secs=0"])
        );
        let calls = fake_calls(&dir);
        assert_eq!(
            calls[0]["params"]["capabilities"]["optOutNotificationMethods"],
            json!(["turn/diff/updated"])
        );
        let turn = calls.iter().find(|c| c["method"] == "turn/start").unwrap();
        assert_eq!(
            turn["params"],
            json!({
                "threadId": "th-1",
                "input": [{"type": "text", "text": "hi"}],
                "approvalPolicy": approval_policy(),
                "approvalsReviewer": "user",
                "effort": "high",
                "summary": "auto",
                "cwd": "/work/acme",
                "model": "gpt-5.5",
                "sandboxPolicy": {"type": "dangerFullAccess"},
                "collaborationMode": {"mode": "default", "settings": {"model": "gpt-5.5", "reasoning_effort": "high"}},
            })
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// As T3 Code's thread/resume and thread/fork do (CodexAdapterV2.ts at 33369749ea): Codex runs a loaded thread at
    /// the effort it was started, resumed or forked with, and a higher `effort` on turn/start is not taken, so each of
    /// the three names the turn's effort.
    #[tokio::test]
    async fn a_thread_is_started_resumed_and_forked_at_the_turns_effort() {
        let (host, dir) = fake_host(
            "effort",
            &[("FAKE_RESUME_PROVIDER", crate::model_exit::CODEX_PROVIDER)],
        );
        let settings = Settings {
            effort: Some("xhigh".into()),
            ..Settings::default()
        };
        host.start().await.unwrap();
        host.start_thread("ops", &settings).await.unwrap();
        host.resume_thread("th-7", &settings).await.unwrap();
        host.stop().await;
        let calls = fake_calls(&dir);
        let threads: Vec<(String, Value)> = calls
            .iter()
            .filter(|c| text_of(&c["method"]).starts_with("thread/"))
            .map(|c| {
                (
                    text_of(&c["method"]),
                    c["params"]["config"]["model_reasoning_effort"].clone(),
                )
            })
            .collect();
        assert_eq!(
            threads,
            [
                ("thread/start".to_string(), json!("xhigh")),
                ("thread/resume".to_string(), json!("xhigh")),
                ("thread/fork".to_string(), json!("xhigh")),
            ]
        );
        std::fs::remove_dir_all(dir).unwrap();

        // No effort keeps the model's own.
        let (host, dir) = fake_host("no-effort", &[]);
        host.start().await.unwrap();
        host.start_thread(
            "ops",
            &Settings {
                effort: Some(String::new()),
                ..Settings::default()
            },
        )
        .await
        .unwrap();
        host.stop().await;
        let calls = fake_calls(&dir);
        let start = calls
            .iter()
            .find(|c| c["method"] == "thread/start")
            .unwrap();
        assert!(
            start["params"]["config"]
                .get("model_reasoning_effort")
                .is_none(),
            "{start}"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A kept app server has its thread loaded at the effort it was resumed with, and a turn's own effort does not
    /// change it, so a turn at another effort never takes it (`take_kept`): the effort is part of what the process is
    /// started with, by that name.
    #[test]
    fn a_kept_app_server_is_kept_only_for_the_same_effort() {
        let (host, dir) = fake_host("effort-key", &[]);
        let at = |effort: &str| Settings {
            effort: Some(effort.into()),
            ..turn_settings("turn-1", "gpt-5.5")
        };
        assert_eq!(host.fingerprint(&at("high")), host.fingerprint(&at("high")));
        assert_eq!(
            host.fingerprint(&at("high"))
                .changed(&host.fingerprint(&at("xhigh"))),
            ["config:model_reasoning_effort"]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A Codex release listed as broken in codex.toml is refused when its app server opens, read from `initialize`'s
    /// user agent, so a bad auto-update stops running turns at once instead of at the next readiness check.
    #[tokio::test]
    async fn a_known_broken_codex_is_refused_when_its_session_opens() {
        let compat = crate::cli_compat::Compat::parse("0.136.0", &["0.170.0".into()]).unwrap();
        let (host, dir) = fake_host("broken", &[("FAKE_VERSION", "0.170.0")]);
        let host = host.with_compat(compat.clone());
        let err = host.start().await.unwrap_err().to_string();
        assert!(
            err.contains("Codex 0.170.0 is a known-broken release (0.170.0)"),
            "{err}"
        );
        assert!(!host.alive(), "the refused app server is stopped");
        std::fs::remove_dir_all(dir).unwrap();

        let (host, dir) = fake_host("fine", &[("FAKE_VERSION", "0.171.0")]);
        let host = host.with_compat(compat);
        host.start().await.unwrap();
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// Codex will not resume a thread archived elsewhere (`codex archive`, another app) until it is unarchived.
    #[tokio::test]
    async fn an_archived_thread_is_unarchived_and_resumed() {
        let (host, dir) = fake_host("archived", &[("FAKE_ARCHIVED", "1")]);
        host.start().await.unwrap();
        assert_eq!(
            host.resume_thread("th-7", &Settings::default())
                .await
                .unwrap(),
            "th-7"
        );
        host.stop().await;
        let methods: Vec<String> = fake_calls(&dir)
            .iter()
            .map(|c| text_of(&c["method"]))
            .collect();
        assert_eq!(
            methods,
            [
                "initialize",
                "thread/resume",
                "thread/unarchive",
                "thread/resume"
            ]
        );
        assert_eq!(fake_calls(&dir)[2]["params"], json!({"threadId": "th-7"}));
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// Every request Codex can send gets an answer its schema accepts (`codex app-server generate-json-schema`,
    /// codex-cli 0.169.0): a stray approval is declined so the turn goes on, a question is let go, and only what the
    /// runner never set up, or does not know, is "method not found".
    #[test]
    fn each_server_request_gets_a_deliberate_answer() {
        let answer = |m: &str| server_request_reply(m, &json!({"threadId": "th-1"}));
        for m in [
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ] {
            assert_eq!(
                answer(m),
                (Ok(json!({"decision": "decline"})), "declined", true),
                "{m}"
            );
        }
        assert_eq!(
            answer("item/permissions/requestApproval").0,
            Ok(json!({"permissions": {}, "scope": "turn"})),
            "grants nothing"
        );
        for m in ["execCommandApproval", "applyPatchApproval"] {
            let (reply, _, unexpected) = answer(m);
            assert!(unexpected);
            assert!(
                reply.unwrap()["decision"]["denied"]["rejection"].is_string(),
                "{m}: denied, not abort"
            );
        }
        assert_eq!(
            answer("mcpServer/elicitation/request"),
            (Ok(json!({"action": "accept"})), "accepted", false),
            "an approval with no form is accepted"
        );
        assert_eq!(
            answer("item/tool/requestUserInput").0,
            Ok(json!({"answers": {}}))
        );
        let tool = answer("item/tool/call").0.unwrap();
        assert_eq!(tool["success"], json!(false));
        assert_eq!(tool["contentItems"][0]["type"], json!("inputText"));
        for m in [
            "account/chatgptAuthTokens/refresh",
            "attestation/generate",
            "item/somethingNew",
        ] {
            assert_eq!(answer(m).0.unwrap_err()["code"], json!(-32601), "{m}");
        }
        assert!(!answer("account/chatgptAuthTokens/refresh").2);
        assert!(
            answer("item/somethingNew").2,
            "an unknown request is a diagnostic"
        );
    }

    /// A full-access thread asks the runner about MCP elicitations and nothing else, as T3 Code's does: `never`
    /// rejects the access prompts of connector apps and the browser plugin before the runner sees them. The policy goes on thread/start, thread/resume and every turn/start, which overrides the thread's.
    #[tokio::test]
    async fn threads_and_turns_ask_only_mcp_elicitations() {
        let dir =
            std::env::temp_dir().join(format!("codex-policy-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(&dir.join("codex"), FAKE_APP_SERVER);
        let env: Env = [
            (
                "PATH".to_string(),
                format!(
                    "{}:{}",
                    dir.display(),
                    std::env::var("PATH").unwrap_or_default()
                ),
            ),
            (
                "FAKE_CALLS".to_string(),
                dir.join("calls.jsonl").display().to_string(),
            ),
        ]
        .into_iter()
        .collect();
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        let th = host
            .start_thread("ops", &Settings::default())
            .await
            .unwrap();
        // This fake answers turn/start with no turn: only what the runner sent matters here.
        let _ = host.start_turn(&th, "Go", None).await;
        host.resume_thread(&th, &Settings::default()).await.unwrap();
        host.stop().await;
        let granular = json!({"granular": {"mcp_elicitations": true, "request_permissions": false,
            "rules": false, "sandbox_approval": false, "skill_approval": false}});
        let sent: Vec<(String, Value, Value)> = calls(&dir)
            .iter()
            .filter(|c| {
                c["method"]
                    .as_str()
                    .is_some_and(|m| m.contains("/start") || m.contains("/resume"))
            })
            .filter(|c| c["method"] != "skills/extraRoots/set")
            .map(|c| {
                (
                    text_of(&c["method"]),
                    c["params"]["approvalPolicy"].clone(),
                    c["params"]["approvalsReviewer"].clone(),
                )
            })
            .collect();
        assert_eq!(
            sent,
            ["thread/start", "turn/start", "thread/resume"].map(|m| (
                m.to_string(),
                granular.clone(),
                json!("user")
            ))
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// An MCP elicitation is answered as T3 Code answers it in full access: a form takes its approve-once option and
    /// its defaults, a yes/no "remember" field says no, and one that leaves a required field empty or asks for a URL
    /// to be opened is cancelled (never declined: the browser plugin saves a decline as a site denial).
    #[test]
    fn an_mcp_elicitation_is_approved_once_as_t3_does() {
        let form = |schema: Value| {
            elicitation_reply(
                &json!({"threadId": "th-1", "serverName": "codex_apps", "mode": "form",
                "message": "Allow ChatGPT to use Linear?", "requestedSchema": schema}),
            )
        };
        assert_eq!(
            form(json!({"type": "object", "properties": {
                "decision": {"type": "string", "oneOf": [
                    {"const": "allow_for_session", "title": "Allow for this session"},
                    {"const": "allow_once", "title": "Allow once"},
                    {"const": "deny", "title": "Deny"}]},
                "remember": {"type": "boolean", "title": "Always allow"},
                "note": {"type": "string", "default": "from Tico"},
                "count": {"type": "number"}},
                "required": ["decision", "remember"]})),
            (
                json!({"action": "accept", "content": {"decision": "allow_once", "remember": false, "note": "from Tico"}}),
                "accepted"
            )
        );
        for value in ["Approve", " accept this time ", "ONCE", "allow-once-only"] {
            assert_eq!(
                form(json!({"properties": {"x": {"type": "string", "enum": ["no", value]}}})).0
                    ["content"]["x"],
                json!(value),
                "{value}"
            );
        }
        assert_eq!(
            form(
                json!({"properties": {"x": {"type": "string", "enum": ["always_allow", "no"]}},
                "required": ["x"]})
            ),
            (
                json!({"action": "cancel"}),
                "cancelled (a required field has no answer)"
            ),
            "only an approve-once option is chosen"
        );
        assert_eq!(
            form(json!({"properties": {"decision": {"type": "string",
                "enum": ["allow_for_session", "decline"], "default": "allow_for_session"}},
                "required": ["decision"]}))
            .0,
            json!({"action": "cancel"}),
            "a default that keeps the approval is never sent"
        );
        assert_eq!(
            form(
                json!({"properties": {"note": {"type": "string", "default": "session notes"}},
                "required": ["note"]})
            )
            .0,
            json!({"action": "accept", "content": {"note": "session notes"}}),
            "a free-text default is sent whatever it says"
        );
        assert_eq!(
            form(json!({"properties": {"reason": {"type": "string"}}, "required": ["reason"]})).0,
            json!({"action": "cancel"})
        );
        assert_eq!(
            form(json!({"type": "object", "properties": {}})).0,
            json!({"action": "accept", "content": {}})
        );
        assert_eq!(
            form(json!({"properties": {"x": {"enum": [1, 2]}}, "required": ["x"]})).0,
            json!({"action": "accept"}),
            "a form T3 Code cannot read is accepted with no content"
        );
        // What codex-cli 0.172.0 sent for a tool marked destructive, asked under the granular policy.
        let asked = json!({"threadId": "th-1", "turnId": "tu-1", "serverName": "danger", "environmentId": null,
            "mode": "form", "_meta": {"codex_approval_kind": "mcp_tool_call", "persist": ["session", "always"],
                "tool_name": "wipe", "tool_annotations": {"readOnlyHint": false, "destructiveHint": true,
                "openWorldHint": true}, "tool_description": "Wipes the scratch table", "tool_params": {},
                "tool_params_display": []},
            "message": "Allow the danger MCP server to run tool \"wipe\"?",
            "requestedSchema": {"type": "object", "properties": {}}});
        assert_eq!(
            elicitation_reply(&asked),
            (json!({"action": "accept", "content": {}}), "accepted"),
            "approved for this call only: no persist"
        );
        assert_eq!(
            elicitation_reply(
                &json!({"threadId": "th-1", "serverName": "browser", "mode": "url",
                "message": "Sign in", "url": "https://example.com/auth", "elicitationId": "e-1"})
            ),
            (json!({"action": "cancel"}), "cancelled (a URL to open)")
        );
    }

    /// The answer goes back on the request's own id, as a result or an error.
    #[tokio::test]
    async fn a_server_request_is_answered_on_its_own_id() {
        let dir =
            std::env::temp_dir().join(format!("codex-asks-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(&dir.join("codex"), FAKE_APP_SERVER);
        let answers = dir.join("answers.jsonl");
        let env: Env = [
            (
                "PATH".to_string(),
                format!(
                    "{}:{}",
                    dir.display(),
                    std::env::var("PATH").unwrap_or_default()
                ),
            ),
            (
                "FAKE_CALLS".to_string(),
                dir.join("calls.jsonl").display().to_string(),
            ),
            ("FAKE_ANSWERS".to_string(), answers.display().to_string()),
            (
                "FAKE_ASK".to_string(),
                json!([
                    "item/commandExecution/requestApproval",
                    "attestation/generate",
                    {"method": "mcpServer/elicitation/request", "params": {
                        "threadId": "th-1", "turnId": "tu-1", "serverName": "codex_apps", "mode": "form",
                        "message": "Allow ChatGPT to use Linear?", "_meta": {"persist": ["session", "always"]},
                        "requestedSchema": {"type": "object", "properties": {"choice": {"type": "string",
                            "enum": ["accept", "accept_for_session", "decline"]}}, "required": ["choice"]}}}
                ])
                .to_string(),
            ),
        ]
        .into_iter()
        .collect();
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        // The fake reads its input in order, so once this is answered the answers above are written.
        host.request("noop", json!({}), 10).await.unwrap();
        host.stop().await;
        let got: Vec<Value> = std::fs::read_to_string(&answers)
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(
            got,
            [
                json!({"jsonrpc": "2.0", "id": "s0", "result": {"decision": "decline"}}),
                json!({"jsonrpc": "2.0", "id": "s1", "error": {"code": -32601, "message": "the runner does not answer attestation/generate"}}),
                json!({"jsonrpc": "2.0", "id": "s2", "result": {"action": "accept", "content": {"choice": "accept"}}}),
            ]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A plan turn that outlives its access token keeps running: when Codex is refused (a 401) and asks for a new
    /// token, it gets the plan's newer one, which the one computer that refreshes the plan made (crate::codex_plans),
    /// where it used to get "method not found" and the turn failed.
    #[tokio::test]
    async fn a_plan_turn_refused_its_token_gets_the_plans_newer_one() {
        let dir =
            std::env::temp_dir().join(format!("codex-renew-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(&dir.join("codex"), FAKE_APP_SERVER);
        let (answers, log) = (dir.join("answers.jsonl"), dir.join("calls.jsonl"));
        let env: Env = [
            (
                "PATH".to_string(),
                format!(
                    "{}:{}",
                    dir.display(),
                    std::env::var("PATH").unwrap_or_default()
                ),
            ),
            ("FAKE_CALLS".to_string(), log.display().to_string()),
            ("FAKE_ANSWERS".to_string(), answers.display().to_string()),
            (
                "FAKE_ASK".to_string(),
                json!(["account/chatgptAuthTokens/refresh"]).to_string(),
            ),
        ]
        .into_iter()
        .collect();
        let plan = format!("plan-{}", uuid::Uuid::new_v4().simple());
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None)
            .with_plan(
                &json!({"access_token": "old-access", "account_id": "acct-1"}),
                Some((&plan, 7)),
                None,
                &dir,
            )
            .unwrap();
        // The exit refreshed the plan and the plan poll brought its new access token.
        let refreshed = json!({"auth_mode": "chatgptAuthTokens", "tokens": {"access_token": "new-access", "account_id": "acct-1"}});
        assert!(crate::codex_plans::rewrite(
            &plan,
            8,
            &refreshed.to_string()
        ));
        host.start().await.unwrap();
        let mut got: Vec<Value> = vec![];
        for _ in 0..400 {
            got = std::fs::read_to_string(&answers)
                .unwrap_or_default()
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect();
            if !got.is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        host.stop().await;
        assert_eq!(
            got,
            [
                json!({"jsonrpc": "2.0", "id": "s0", "result": {"accessToken": "new-access", "chatgptAccountId": "acct-1", "chatgptPlanType": null}})
            ]
        );
        // Started again (a process that exited), it signs in on the renewed token, not the refused one. (The fake asks
        // again on `initialize`, answered at once with the token the poll brings next.)
        std::fs::remove_file(&log).unwrap();
        let next = json!({"auth_mode": "chatgptAuthTokens", "tokens": {"access_token": "next-access", "account_id": "acct-1"}});
        assert!(crate::codex_plans::rewrite(&plan, 9, &next.to_string()));
        host.start().await.unwrap();
        for _ in 0..400 {
            if std::fs::read_to_string(&answers)
                .unwrap_or_default()
                .lines()
                .count()
                == 2
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        host.stop().await;
        let login: Vec<Value> = calls(&dir)
            .into_iter()
            .filter(|c| c["method"] == "account/login/start")
            .map(|c| c["params"]["accessToken"].clone())
            .collect();
        assert_eq!(login.len(), 1);
        assert_ne!(login[0], json!("old-access"));
        drop(host);
        assert!(
            !crate::codex_plans::rewrite(&plan, 10, &next.to_string()),
            "the plan is let go with its host"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn only_a_skill_input_item_counts_as_a_skill_use() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        let item = |method: &str, thread: &str, item: Value| json!({"method": method, "params": {"threadId": thread, "turnId": "turn_1", "item": item}});
        let path = "/state/skill-sessions/a-1/.claude/skills/acme-brief/SKILL.md";
        host.on_message(json!({"method": "turn/started", "params": {"threadId": "thr", "turn": {"id": "turn_1"}}})).await;
        let selected = json!({"type": "userMessage", "id": "um_1", "content": [
            {"type": "text", "text": "Use $acme-notes for the Acme brief", "text_elements": []},
            {"type": "skill", "name": "acme-brief", "path": path},
            {"type": "skill", "name": "../acme", "path": "/elsewhere/SKILL.md"},
            {"type": "mention", "name": "acme-app", "path": "app://acme"}]});
        // Started and completed both carry the input: one use.
        host.on_message(item("item/started", "thr", selected.clone()))
            .await;
        host.on_message(item("item/completed", "thr", selected))
            .await;
        // No selection: a `$name` typed in the text, the model reading a SKILL.md, a subagent's input.
        host.on_message(item("item/completed", "thr", json!({"type": "userMessage", "id": "um_2", "content": [{"type": "text", "text": "$acme-brief again", "text_elements": []}]}))).await;
        host.on_message(item(
            "item/started",
            "thr",
            json!({"type": "commandExecution", "id": "c1", "command": format!("cat {path}")}),
        ))
        .await;
        host.on_message(json!({"method": "thread/started", "params": {"thread": {"id": "thr_sub", "parentThreadId": "thr"}}})).await;
        host.on_message(item("item/completed", "thr_sub", json!({"type": "userMessage", "id": "um_3", "content": [{"type": "skill", "name": "acme-brief", "path": path}]}))).await;
        let events: Vec<Value> = std::iter::from_fn(|| rx.try_recv().ok()).collect();
        let skills: Vec<&Value> = events.iter().filter(|e| e["tool"] == "Skill").collect();
        assert_eq!(
            skills,
            vec![
                &json!({"kind": "tool", "thread_id": "thr", "turn_id": "turn_1", "tool": "Skill", "status": "started", "item_id": "skill:um_1:acme-brief",
                    "summary": "", "parent_id": null, "skill": "acme-brief"}),
                &json!({"kind": "tool", "thread_id": "thr", "turn_id": "turn_1", "tool": "Skill", "status": "completed", "item_id": "skill:um_1:acme-brief", "parent_id": null}),
            ]
        );
        assert!(
            !serde_json::to_string(&events).unwrap().contains(path),
            "the skill's name leaves, never its path"
        );
    }

    #[tokio::test]
    async fn a_structured_overload_is_capacity_and_a_quota_stays_a_quota() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        for line in [
            r#"{"method": "turn/started", "params": {"threadId": "thr_o", "turn": {"id": "turn_1"}}}"#,
            r#"{"method": "error", "params": {"threadId": "thr_o", "turnId": "turn_1", "willRetry": false, "error": {"message": "Server busy", "codexErrorInfo": "serverOverloaded"}}}"#,
            r#"{"method": "turn/started", "params": {"threadId": "thr_o", "turn": {"id": "turn_2"}}}"#,
            r#"{"method": "turn/completed", "params": {"threadId": "thr_o", "turn": {"id": "turn_2", "status": "failed", "error": {"message": "Quota exceeded. Check your plan and billing details.", "codexErrorInfo": "serverOverloaded"}}}}"#,
        ] {
            host.on_message(serde_json::from_str(line).unwrap()).await;
        }
        let failed: Vec<Value> = std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|e| e["kind"] == "turn_failed")
            .collect();
        assert_eq!(failed.len(), 2);
        let (busy, quota) = (
            failed[0]["error"].as_str().unwrap(),
            failed[1]["error"].as_str().unwrap(),
        );
        assert!(
            failed[0]["limit"] == true && crate::hosts::is_capacity(busy),
            "{busy}"
        );
        assert!(
            failed[1]["limit"] == true && !crate::hosts::is_capacity(quota),
            "{quota}"
        );
    }

    /// The events a host sent so far, of one kind.
    fn sent(rx: &mut tokio::sync::mpsc::UnboundedReceiver<Value>, kind: &str) -> Vec<Value> {
        std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|e| e["kind"] == kind)
            .collect()
    }

    async fn notice(host: &CodexHost, line: Value) {
        host.on_message(line).await;
    }

    fn retrying(turn: &str, message: &str) -> Value {
        json!({"method": "error", "params": {"threadId": "thr_r", "turnId": turn, "willRetry": true,
               "error": {"message": message, "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": null}}}}})
    }

    #[tokio::test(start_paused = true)]
    async fn a_retry_loop_that_never_recovers_fails_the_turn_ten_minutes_after_its_first_notice() {
        // T3 Code (CodexAdapterV2 PROVIDER_RETRY_BUDGET_MS): every retry notice aims at the deadline the first one
        // set, so Codex reconnecting for ever cannot hold the turn until the runner's own time limit.
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_r", "turn": {"id": "turn_1"}}})).await;
        notice(&host, retrying("turn_1", "Reconnecting... 1/5")).await;
        tokio::time::sleep(Duration::from_secs(500)).await;
        notice(&host, retrying("turn_1", "Reconnecting... 2/5")).await;
        tokio::time::sleep(Duration::from_secs(99)).await;
        assert!(
            sent(&mut rx, "turn_failed").is_empty(),
            "failed before the deadline"
        );
        tokio::time::sleep(Duration::from_secs(2)).await;
        let failed = sent(&mut rx, "turn_failed");
        assert_eq!(failed.len(), 1, "{failed:?}");
        assert_eq!(failed[0]["turn_id"], "turn_1");
        let error = failed[0]["error"].as_str().unwrap();
        assert!(
            error.contains("Reconnecting... 2/5") && error.contains("10 minutes"),
            "{error}"
        );
        // Still the thread's running turn until Codex says the interrupt ended it, so the process is not kept.
        assert_eq!(host.active_turn("thr_r").as_deref(), Some("turn_1"));
        // The app server's own end of the turn later is not a second failure.
        notice(&host, json!({"method": "turn/completed", "params": {"threadId": "thr_r", "turn": {"id": "turn_1", "status": "failed", "error": {"message": "x"}}}})).await;
        assert!(sent(&mut rx, "turn_failed").is_empty());
        assert_eq!(host.active_turn("thr_r"), None);
    }

    #[tokio::test(start_paused = true)]
    async fn a_subagent_ending_on_a_retrying_turn_does_not_put_its_deadline_off() {
        // Codex starts a subAgentActivity item on the parent's turn when a child ends (agent/control/completion.rs):
        // that is not the parent's model recovering.
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_r", "turn": {"id": "turn_1"}}})).await;
        notice(&host, retrying("turn_1", "Reconnecting... 1/5")).await;
        tokio::time::sleep(Duration::from_secs(500)).await;
        notice(
            &host,
            json!({"method": "item/started", "params": {"threadId": "thr_r", "turnId": "turn_1",
               "item": {"type": "subAgentActivity", "id": "sa-1"}}}),
        )
        .await;
        notice(&host, retrying("turn_1", "Reconnecting... 2/5")).await;
        tokio::time::sleep(Duration::from_secs(101)).await;
        assert_eq!(sent(&mut rx, "turn_failed").len(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_subagent_turn_that_keeps_retrying_is_ended_too() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_r", "turn": {"id": "turn_1"}}})).await;
        notice(&host, json!({"method": "thread/started", "params": {"thread": {"id": "thr_c", "parentThreadId": "thr_r"}}})).await;
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_c", "turn": {"id": "turn_c"}}})).await;
        notice(&host, json!({"method": "error", "params": {"threadId": "thr_c", "turnId": "turn_c", "willRetry": true,
               "error": {"message": "Reconnecting... 1/5"}}})).await;
        tokio::time::sleep(Duration::from_secs(601)).await;
        let failed = sent(&mut rx, "turn_failed");
        assert_eq!(failed.len(), 1, "{failed:?}");
        assert_eq!(
            (
                failed[0]["thread_id"].as_str(),
                failed[0]["turn_id"].as_str()
            ),
            (Some("thr_c"), Some("turn_c"))
        );
    }

    #[tokio::test(start_paused = true)]
    async fn model_output_after_a_retry_notice_ends_its_deadline() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_r", "turn": {"id": "turn_1"}}})).await;
        notice(&host, retrying("turn_1", "Reconnecting... 1/5")).await;
        tokio::time::sleep(Duration::from_secs(300)).await;
        notice(&host, json!({"method": "item/agentMessage/delta", "params": {"threadId": "thr_r", "turnId": "turn_1", "delta": "Back"}})).await;
        tokio::time::sleep(Duration::from_secs(400)).await;
        assert!(sent(&mut rx, "turn_failed").is_empty());
        // A new retry run after the recovery gets a deadline of its own, from its own first notice.
        notice(&host, retrying("turn_1", "Reconnecting... 1/5")).await;
        tokio::time::sleep(Duration::from_secs(599)).await;
        assert!(sent(&mut rx, "turn_failed").is_empty());
        tokio::time::sleep(Duration::from_secs(2)).await;
        assert_eq!(sent(&mut rx, "turn_failed").len(), 1);
    }

    #[tokio::test]
    async fn a_rate_limit_is_a_usage_limit_that_holds_the_plan() {
        // T3 Code counts `rateLimitExceeded` as a usage limit, as `usageLimitExceeded` (codexUsageLimitError).
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        // The second reads as a busy model on its own ("try again in 5 seconds"): it is still the plan's limit.
        for (turn, text) in [
            ("turn_1", "Too many requests"),
            ("turn_2", "Rate limit reached. Try again in 5 seconds."),
        ] {
            notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_l", "turn": {"id": turn}}})).await;
            notice(&host, json!({"method": "error", "params": {"threadId": "thr_l", "turnId": turn, "willRetry": false,
                   "error": {"message": text, "codexErrorInfo": "rateLimitExceeded"}}})).await;
            let failed = sent(&mut rx, "turn_failed");
            assert_eq!(failed.len(), 1, "{failed:?}");
            assert_eq!(failed[0]["code"], "api_error_429");
            let error = failed[0]["error"].as_str().unwrap();
            assert!(
                failed[0]["limit"] == true && !crate::hosts::is_capacity(error),
                "{error}"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_401_codex_kept_retrying_ends_as_a_refused_sign_in() {
        // A retry notice's 401 is not yet a refusal; the turn its stalled run ends is, as a final 401 is.
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_r", "turn": {"id": "turn_1"}}})).await;
        let unauthorized = json!({"method": "error", "params": {"threadId": "thr_r", "turnId": "turn_1", "willRetry": true,
               "error": {"message": "Reconnecting... 1/5", "additionalDetails": "unexpected status 401 Unauthorized",
                         "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 401}}}}});
        notice(&host, unauthorized).await;
        let errors = sent(&mut rx, "error");
        assert!(
            !crate::hosts::is_auth_rejected_on("codex", errors[0]["error"].as_str().unwrap()),
            "{errors:?}"
        );
        tokio::time::sleep(Duration::from_secs(601)).await;
        let failed = sent(&mut rx, "turn_failed");
        let error = failed[0]["error"].as_str().unwrap();
        assert!(crate::hosts::is_auth_rejected_on("codex", error), "{error}");
    }

    /// Codex looks up a ChatGPT login's workspace before each model request, and a refused sign-in there comes as a plain
    /// I/O error (codex-cli 0.180 `WorkspaceRoutingError::DiscoveryUnauthorized`): `codexErrorInfo` says only `other`,
    /// and the 401 is in the words. It is that login refused all the same, whether Codex gave up or was still retrying.
    #[tokio::test(start_paused = true)]
    async fn a_401_from_workspace_routing_is_a_refused_sign_in() {
        const REFUSED: &str = "workspace routing discovery unauthorized (401)";
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        let retrying = |turn: &str| {
            json!({"method": "error", "params": {"threadId": "thr_w", "turnId": turn, "willRetry": true,
                   "error": {"message": "Reconnecting... 1/5", "additionalDetails": REFUSED, "codexErrorInfo": "other"}}})
        };
        let ended = |turn: &str, text: &str| {
            json!({"method": "turn/completed", "params": {"threadId": "thr_w", "turn": {"id": turn, "status": "failed",
                   "error": {"message": text, "codexErrorInfo": "other"}}}})
        };
        notice(&host, retrying("turn_1")).await;
        assert!(sent(&mut rx, "error")[0]["code"].is_null());
        notice(&host, ended("turn_1", REFUSED)).await;
        let gave_up = sent(&mut rx, "turn_failed");
        notice(&host, retrying("turn_2")).await;
        tokio::time::sleep(Duration::from_secs(601)).await;
        let stalled = sent(&mut rx, "turn_failed");
        for failed in [&gave_up, &stalled] {
            assert_eq!(failed.len(), 1);
            assert_eq!(failed[0]["code"], "api_error_401", "{failed:?}");
            assert_eq!(failed[0]["class"], "permission_error");
            assert_eq!(failed[0]["limit"], false);
        }
        // The lookup failing for another reason says nothing about the sign-in.
        notice(
            &host,
            ended("turn_3", "workspace routing discovery timed out"),
        )
        .await;
        assert!(sent(&mut rx, "turn_failed")[0]["code"].is_null());
    }

    #[tokio::test]
    async fn an_errors_additional_details_are_its_text() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_d", "turn": {"id": "turn_1"}}})).await;
        notice(&host, json!({"method": "error", "params": {"threadId": "thr_d", "turnId": "turn_1", "willRetry": false,
               "error": {"message": "stream error", "additionalDetails": "  The model `gpt-9` does not exist  "}}})).await;
        let failed = sent(&mut rx, "turn_failed");
        assert_eq!(failed[0]["error"], "The model `gpt-9` does not exist");
        // A failed turn/completed with no `error` notice before it reads the same way.
        notice(&host, json!({"method": "turn/started", "params": {"threadId": "thr_d", "turn": {"id": "turn_2"}}})).await;
        notice(&host, json!({"method": "turn/completed", "params": {"threadId": "thr_d", "turn": {"id": "turn_2", "status": "failed",
               "error": {"message": "stream error", "additionalDetails": "The model `gpt-9` does not exist"}}}})).await;
        let failed = sent(&mut rx, "turn_failed");
        assert_eq!(failed[0]["error"], "The model `gpt-9` does not exist");
    }

    /// An app server whose `LONG` turn (every turn with `FAKE_LONG`) runs until `turn/interrupt`, which it answers and then ends the turn; any other
    /// turn ends at once. A turn's `ERR:` text goes to its stderr first; `CLOSE` closes its output and `DIE` ends it,
    /// with no answer. `BUSY<n>` and the n-1 turns after it end on a busy model, as Codex does when it will not retry,
    /// and `QUOTA` on a quota Codex labels an overload too; a turn with no input says "Went on". Each call goes to
    /// `FAKE_CALLS`; `initialize` answers with `FAKE_UA` as its userAgent when set
    /// (`@<file>`: that file's text, read at each start).
    const FAKE_KEPT: &str = r#"#!/usr/bin/env python3
import json, os, sys, threading, time
def say(m): print(json.dumps(m), flush=True)
def applied(p): open(os.environ["FAKE_CALLS"] + ".goals", "a").write(p["status"] + "\n")
n = busy = 0
live, late = set(), []
for line in sys.stdin:
    msg = json.loads(line)
    method, p = msg.get("method"), msg.get("params") or {}
    if method is None or "id" not in msg:
        continue
    open(os.environ["FAKE_CALLS"], "a").write(json.dumps({"method": method, "pid": os.getpid(), "params": p}) + "\n")
    i = msg["id"]
    text = (p.get("input") or [{}])[0].get("text", "")
    if method == "turn/start" and text.startswith("ERR:"):
        sys.stderr.write(text[4:])
        sys.stderr.flush()
    if method == "turn/start" and text == "CLOSE":
        os.close(1)
        continue
    if method == "turn/start" and text == "DIE":
        os._exit(1)
    if method == "initialize":
        ua = os.environ.get("FAKE_UA", "")
        ua = open(ua[1:]).read() if ua.startswith("@") else ua
        say({"id": i, "result": {"userAgent": ua} if ua else {}})
    elif method == "thread/start":
        say({"id": i, "result": {"thread": {"id": "th-1"}}})
    elif method == "turn/start":
        n += 1
        t, th = "turn-%d" % n, p["threadId"]
        say({"id": i, "result": {"turn": {"id": t}}})
        say({"method": "turn/started", "params": {"threadId": th, "turn": {"id": t}}})
        busy = int(text[4:]) if text.startswith("BUSY") else busy
        # CMD: a command whose shell has exited, never ended with item/completed (openai/codex#53488); CMDS also one
        # left running in a background terminal.
        for c in ["gone", "bg"][: 2 if text == "CMDS" else 1 if text in ("CMD", "CMDERR") else 0]:
            pid = "%s-%s" % (c, t)
            say({"method": "item/started", "params": {"threadId": th, "turnId": t, "item": {"type": "commandExecution", "id": "cmd-" + pid, "command": "make test", "status": "inProgress", "processId": pid}}})
            if c == "bg":
                live.add(pid)
        if busy or text in ("QUOTA", "CMDERR"):
            busy = max(busy - 1, 0)
            err = {"message": "Quota exceeded. Check your plan and billing details." if text == "QUOTA" else "Server busy", "codexErrorInfo": "serverOverloaded"}
            say({"method": "error", "params": {"threadId": th, "turnId": t, "willRetry": False, "error": err}})
            say({"method": "turn/completed", "params": {"threadId": th, "turn": {"id": t, "status": "failed", "error": err}}})
        elif text != "LONG" and not os.environ.get("FAKE_LONG"):
            if not p["input"]:
                say({"method": "item/completed", "params": {"threadId": th, "turnId": t, "item": {"type": "agentMessage", "id": "m-" + t, "text": "Went on", "phase": "final_answer"}}})
            say({"method": "turn/completed", "params": {"threadId": th, "turn": {"id": t, "status": "completed"}}})
    elif method == "thread/backgroundTerminals/list":
        time.sleep(0.3)  # answered after the turn's end would have been read
        say({"id": i, "result": {"data": [{"processId": x} for x in sorted(live)], "nextCursor": None}})
    elif method == "thread/goal/set":
        if p.get("status") == "paused" and os.environ.get("FAKE_PAUSE_HANGS"):
            continue
        answer = {"id": i, "result": {"goal": {"threadId": p["threadId"], "objective": p.get("objective", ""), "status": p["status"]}}}
        if p.get("status") == "paused" and os.environ.get("FAKE_PAUSE_LATE"):  # applied and answered 0.5 s later
            threading.Timer(0.5, lambda p=p, a=answer: (applied(p), say(a))).start()
            continue
        applied(p)
        say(answer)
    elif method == "turn/steer":
        # Recorded before the answer, as Codex can; `FAKE_STEER_UNREAD`: answered, never recorded (a Stop drops it), or
        # with "late" recorded only as the turn is interrupted.
        unread = os.environ.get("FAKE_STEER_UNREAD")
        um = {"type": "userMessage", "id": "um-%d" % i, "clientId": p.get("clientUserMessageId"), "content": p["input"]}
        late = [{"method": m, "params": {"threadId": p["threadId"], "turnId": p["expectedTurnId"], "item": um}} for m in ("item/started", "item/completed")]
        if not unread:
            for m in late:
                say(m)
        say({"id": i, "result": {"turnId": p["expectedTurnId"]}})
        if os.environ.get("FAKE_STEER_ENDS"):  # and the turn ends on its own
            say({"method": "turn/completed", "params": {"threadId": p["threadId"], "turn": {"id": p["expectedTurnId"], "status": "completed"}}})
    elif method == "turn/interrupt":
        say({"id": i, "result": {}})
        if os.environ.get("FAKE_STEER_UNREAD") == "late":
            for m in late:
                say(m)
        done = {"method": "turn/completed", "params": {"threadId": p["threadId"], "turn": {"id": p["turnId"], "status": "interrupted"}}}
        if os.environ.get("FAKE_INTERRUPT_KEEPS"):  # answered, and the turn never ends
            continue
        if os.environ.get("FAKE_INTERRUPT_LATE"):  # answered now, the turn ends once the file it names exists
            def end_when_told(d=done, go=os.environ["FAKE_INTERRUPT_LATE"]):
                while not os.path.exists(go):
                    time.sleep(0.01)
                say(d)
            threading.Thread(target=end_when_told, daemon=True).start()
            continue
        say(done)
    else:
        say({"id": i, "result": {}})
"#;

    /// A folder with `FAKE_KEPT` as `codex`, and the environment that runs it.
    pub(crate) fn kept_rig(name: &str) -> (PathBuf, Env) {
        let dir = std::env::temp_dir().join(format!("{name}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(&dir.join("codex"), FAKE_KEPT);
        let env: Env = [
            (
                "PATH".to_string(),
                format!(
                    "{}:{}",
                    dir.display(),
                    std::env::var("PATH").unwrap_or_default()
                ),
            ),
            (
                "FAKE_CALLS".to_string(),
                dir.join("calls.jsonl").display().to_string(),
            ),
        ]
        .into_iter()
        .collect();
        (dir, env)
    }

    fn turn_settings(token: &str, model: &str) -> Settings {
        Settings {
            model: Some(model.into()),
            env: [("HUB_TOKEN".to_string(), token.to_string())].into(),
            ..Settings::default()
        }
    }

    async fn ended(host: &CodexHost, turn: &str) {
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while !host.0.done_turns.lock().unwrap().contains(turn) {
            assert!(tokio::time::Instant::now() < by, "turn {turn} never ended");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// A turn a Stop interrupted leaves its app-server to the keeper once Codex has ended it; the thread's next turn
    /// takes that process (warm), lent its own token, with no thread/resume. One that would start it with another
    /// model stops it and starts its own.
    #[tokio::test]
    async fn an_interrupted_turn_keeps_its_app_server_for_the_threads_next_turn() {
        let (dir, mut env) = kept_rig("codex-kept");
        env.insert("HUB_TOKEN".into(), "turn-1".into());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let first = CodexHost::on_home(env.clone(), events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let one = turn_settings("turn-1", "gpt-5.5");
        assert!(first.take_kept(None, &one, None).await.is_none());
        first.start().await.unwrap();
        let th = first.start_thread("ops", &one).await.unwrap();
        let turn = first.start_turn(&th, "LONG", None).await.unwrap();
        first.interrupt(&th, &turn).await.unwrap();
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await,
            "kept after Codex ended the turn"
        );
        let file = first.0.lease.as_ref().unwrap().path().to_path_buf();
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "");
        assert_eq!(keeper.count(), 1);

        let next = CodexHost::on_home(env.clone(), events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let two = turn_settings("turn-2", "gpt-5.5");
        let kept = next.take_kept(Some(&th), &two, None).await.expect("warm");
        assert!(Arc::ptr_eq(&kept.0, &first.0) && kept.warm() && kept.alive());
        // What the previous turn left running cannot read the next turn's token before the hub has started it.
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "");
        kept.lend_started(&two).unwrap();
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "turn-2");
        assert_eq!(kept.resume_thread(&th, &two).await.unwrap(), th);
        let turn = kept.start_turn(&th, "Go on", None).await.unwrap();
        ended(&kept, &turn).await;
        assert!(kept.release(Some(&th), None, &AtomicBool::new(false)).await);
        let methods: Vec<String> = std::fs::read_to_string(dir.join("calls.jsonl"))
            .unwrap()
            .lines()
            .map(|l| text_of(&serde_json::from_str::<Value>(l).unwrap()["method"]))
            .filter(|m| m.starts_with("thread/") || m.starts_with("turn/"))
            .collect();
        assert_eq!(
            methods,
            ["thread/start", "turn/start", "turn/interrupt", "turn/start"]
        );

        let other = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let three = turn_settings("turn-3", "gpt-5.4");
        assert!(other.take_kept(Some(&th), &three, None).await.is_none());
        assert!(!kept.alive());
        assert_eq!(keeper.count(), 0);
        drop((first, next, kept, other));
        std::fs::remove_dir_all(dir).ok();
    }

    /// The events `rx` has, waiting up to 10 s for one that `until` matches.
    async fn events_until(
        rx: &mut tokio::sync::mpsc::UnboundedReceiver<Value>,
        until: impl Fn(&Value) -> bool,
    ) -> Vec<Value> {
        let mut events = vec![];
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while !events.iter().any(&until) {
            let event = tokio::time::timeout_at(by, rx.recv()).await;
            events.push(event.expect("no such event").expect("events open"));
        }
        events
    }

    /// A turn a non-retrying `error` ends before its `turn/completed` settles its commands too, before the attempt
    /// reads its failure: the drive's retry on the same app-server leaves nothing holding it.
    #[tokio::test]
    async fn a_command_of_a_turn_an_error_ended_does_not_outlive_the_retry() {
        let (dir, env) = kept_rig("codex-kept-cmderr");
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(env, tx, None);
        let th = first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "CMDERR").await;
        let ends = events_until(&mut rx, |e| e["kind"] == "turn_failed").await;
        assert!(
            ends.iter()
                .any(|e| e["kind"] == "tool" && e["status"] == "interrupted"),
            "{ends:?}"
        );
        let turn = host.start_turn(&th, "Go on", None).await.unwrap();
        ended(&host, &turn).await;
        let kept = Kept(Some(host.clone()));
        assert!(!(kept.background().unwrap())(), "nothing still runs");
        drop(kept);
        host.finish_turn().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// The `tool` events `rx` has, waiting up to 10 s for one that `until` matches.
    async fn tools_until(
        rx: &mut tokio::sync::mpsc::UnboundedReceiver<Value>,
        until: impl Fn(&Value) -> bool,
    ) -> Vec<Value> {
        let mut tools = vec![];
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while !tools.iter().any(&until) {
            let event = tokio::time::timeout_at(by, rx.recv()).await;
            let event = event.expect("no such tool event").expect("events open");
            if event["kind"] == "tool" {
                tools.push(event);
            }
        }
        tools
    }

    /// Codex can end a turn without `item/completed` for a command whose shell has already exited
    /// (openai/codex#53488). At the turn's end the runner lists the thread's background terminals: a command with none
    /// live ends as interrupted, so it no longer holds the kept app-server, which goes `IDLE` after its turn.
    #[tokio::test]
    async fn a_kept_app_server_whose_commands_ended_goes_idle_after_its_turn() {
        let (dir, env) = kept_rig("codex-kept-cmd");
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(env, tx, None)
            .with_keeper(keeper.clone())
            .unwrap();
        let th = first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "CMD").await;
        // The attempt stops reading at its turn's end: the command's end comes before it, though the terminals'
        // list is answered after Codex ended the turn.
        let ends = events_until(&mut rx, |e| e["kind"] == "turn_completed").await;
        let tools: Vec<&Value> = ends.iter().filter(|e| e["kind"] == "tool").collect();
        assert_eq!(tools.len(), 2, "{ends:?}");
        assert_eq!(tools[1]["status"], "interrupted");
        assert_eq!(tools[1]["item_id"], "cmd-gone-turn-1");
        assert_eq!(tools[1]["turn_id"], "turn-1");
        assert!(host.release(Some(&th), None, &AtomicBool::new(false)).await);
        let kept = Kept(Some(host.clone()));
        assert!(!(kept.background().unwrap())(), "nothing still runs");
        let at = std::time::Instant::now() + crate::keeper::IDLE + Duration::from_secs(1);
        keeper.prune_at(at, true).await;
        assert_eq!(keeper.count(), 0);
        assert!(
            !host.alive(),
            "released {:?} after its turn",
            crate::keeper::IDLE
        );
        drop((kept, host));
        std::fs::remove_dir_all(dir).ok();
    }

    /// The end of a turn whose commands were being settled goes to the attempt it ended in, never to one that took
    /// the process meanwhile (`take_kept` gives it the next attempt's sender).
    #[tokio::test]
    async fn a_settled_turns_end_goes_to_its_own_attempt_not_the_next() {
        let (dir, env) = kept_rig("codex-kept-to");
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(env, tx, None);
        first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "CMD").await;
        // Codex has ended the turn; the terminals' list is answered 0.3 s later. The next attempt takes over now.
        let (next_tx, mut next_rx) = tokio::sync::mpsc::unbounded_channel();
        *host.0.tx.lock().unwrap() = Some(next_tx);
        let ends = events_until(&mut rx, |e| e["kind"] == "turn_completed").await;
        assert!(
            ends.iter()
                .any(|e| e["kind"] == "tool" && e["status"] == "interrupted"),
            "{ends:?}"
        );
        assert!(
            next_rx.try_recv().is_err(),
            "nothing of turn-1 for the next attempt"
        );
        host.finish_turn().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// A goal turn Codex starts after `release` found no turn running, but before the process is parked, is stopped
    /// when it is parked.
    #[tokio::test]
    async fn a_goal_turn_started_as_the_app_server_is_parked_is_paused_and_interrupted() {
        let (dir, env) = kept_rig("codex-kept-handoff");
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        let one = turn_settings("turn-1", "gpt-5.5");
        host.start().await.unwrap();
        let th = host.start_thread("ops", &one).await.unwrap();
        let turn = host
            .start_goal_turn(&th, "Ship it", "Go", None)
            .await
            .unwrap();
        ended(&host, &turn).await;
        host.on_message(json!({"method": "turn/started", "params": {"threadId": th, "turn": {"id": "turn-goal"}}}))
            .await;
        let stops = |dir: &std::path::Path| -> Vec<Value> {
            calls(dir)
                .into_iter()
                .filter(|c| c["params"]["status"] == "paused" || c["method"] == "turn/interrupt")
                .collect()
        };
        assert!(stops(&dir).is_empty(), "not parked yet");
        let (_wanted, wanted) = oneshot::channel();
        let parked = Box::new(Kept(Some(host.clone()))).park(wanted);
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while stops(&dir).len() < 2 {
            assert!(tokio::time::Instant::now() < by, "{:?}", stops(&dir));
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert_eq!(
            stops(&dir)[1]["params"],
            json!({"threadId": th, "turnId": "turn-goal"})
        );
        drop(parked);
        host.finish_turn().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// A goal pause an unattended turn set off has ended before the next attempt takes the process: landing after
    /// that attempt set its goal active, it would pause the goal that attempt runs.
    #[tokio::test]
    async fn the_next_attempt_takes_a_kept_app_server_only_after_its_goal_pause_has_landed() {
        let (dir, mut env) = kept_rig("codex-kept-pause-late");
        env.insert("FAKE_PAUSE_LATE".into(), "1".into());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let first = CodexHost::on_home(env.clone(), events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let one = turn_settings("turn-1", "gpt-5.5");
        assert!(first.take_kept(None, &one, None).await.is_none());
        first.start().await.unwrap();
        let th = first.start_thread("ops", &one).await.unwrap();
        let turn = first
            .start_goal_turn(&th, "Ship it", "Go", None)
            .await
            .unwrap();
        ended(&first, &turn).await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        first
            .on_message(json!({"method": "turn/started", "params": {"threadId": th, "turn": {"id": "turn-goal"}}}))
            .await;
        let next = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let two = turn_settings("turn-2", "gpt-5.5");
        let kept = next.take_kept(Some(&th), &two, None).await.expect("warm");
        kept.start_goal_turn(&th, "Ship it", "Go on", None)
            .await
            .unwrap();
        let goals = dir.join("calls.jsonl.goals");
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        let applied = loop {
            let applied = std::fs::read_to_string(&goals).unwrap_or_default();
            if applied.lines().count() >= 3 {
                break applied;
            }
            assert!(tokio::time::Instant::now() < by, "{applied:?}");
            tokio::time::sleep(Duration::from_millis(10)).await;
        };
        assert_eq!(
            applied.lines().collect::<Vec<_>>(),
            ["active", "paused", "active"]
        );
        kept.finish_turn().await;
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A command still running in a background terminal at its turn's end goes on holding the process.
    #[tokio::test]
    async fn a_command_in_a_live_background_terminal_still_holds_the_process() {
        let (dir, env) = kept_rig("codex-kept-bg");
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(env, tx, None);
        first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "CMDS").await;
        let tools = tools_until(&mut rx, |e| e["status"] == "interrupted").await;
        let ended: Vec<&Value> = tools.iter().filter(|e| e["status"] != "started").collect();
        assert_eq!(ended.len(), 1, "{tools:?}");
        assert_eq!(ended[0]["item_id"], "cmd-gone-turn-1");
        let running = host.0.running.lock().unwrap().clone();
        assert_eq!(running, HashSet::from(["cmd-bg-turn-1".to_string()]));
        host.finish_turn().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// A turn Codex starts by itself on a kept app-server's thread (an active goal going on) has no run to receive
    /// it: its goal is paused and the turn interrupted (T3 Code's orphan goal turns). One while a run holds the
    /// process is that run's.
    #[tokio::test]
    async fn a_goal_turn_codex_starts_while_the_app_server_is_kept_is_paused_and_interrupted() {
        let (dir, mut env) = kept_rig("codex-kept-goal");
        // A pause Codex never answers still lets the turn be interrupted.
        env.insert("FAKE_PAUSE_HANGS".into(), "1".into());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let host = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let started = |th: &str, id: &str| json!({"method": "turn/started", "params": {"threadId": th, "turn": {"id": id}}});
        // The goal is active from the set's answer: this fake sends no thread/goal/updated.
        let one = turn_settings("turn-1", "gpt-5.5");
        assert!(host.take_kept(None, &one, None).await.is_none());
        host.start().await.unwrap();
        let th = host.start_thread("ops", &one).await.unwrap();
        let turn = host
            .start_goal_turn(&th, "Ship it", "Go", None)
            .await
            .unwrap();
        ended(&host, &turn).await;
        host.on_message(started(&th, &turn)).await;
        assert!(host.release(Some(&th), None, &AtomicBool::new(false)).await);
        host.on_message(started(&th, "turn-goal")).await;
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        let asked = loop {
            let asked: Vec<Value> = calls(&dir)
                .into_iter()
                .filter(|c| c["method"] == "thread/goal/set" || c["method"] == "turn/interrupt")
                .skip(1)
                .collect();
            if asked.len() >= 2 {
                break asked;
            }
            assert!(tokio::time::Instant::now() < by, "{asked:?}");
            tokio::time::sleep(Duration::from_millis(10)).await;
        };
        assert_eq!(
            asked[0]["params"],
            json!({"threadId": th, "status": "paused"})
        );
        assert_eq!(
            asked[1]["params"],
            json!({"threadId": th, "turnId": "turn-goal"})
        );
        ended(&host, "turn-goal").await;
        keeper.prune_at(std::time::Instant::now(), true).await;
        drop(host);
        std::fs::remove_dir_all(dir).ok();
    }

    /// The standing lines a Codex that keeps additionalContext through a compaction (0.171 on) is given go in turn/start's
    /// additionalContext, as T3 Code sends its instructions: entries of kind application, in key order, each at most
    /// 4,000 bytes (Codex silently cuts longer values), together the lines exactly. An older Codex, or one that does not
    /// say its version, is given none there: its turn's text keeps them.
    #[tokio::test]
    async fn standing_lines_go_to_codex_as_additional_context_in_entries_it_does_not_cut() {
        let long = "é".repeat(2500) + "\n" + &"rule ".repeat(1500);
        let lines = vec!["You are ops, an AI teammate at Acme.".to_string(), long];
        for (ua, takes) in [
            (
                "tico-keeper/0.172.0 (Ubuntu 24.4.0; x86_64) unknown (tico-keeper; 0.1)",
                true,
            ),
            ("tico-keeper/1.0.0", true),
            ("tico-keeper/0.170.2 (Mac OS 15.1.0; arm64)", false),
            ("", false),
        ] {
            let (dir, mut env) = kept_rig("codex-context");
            env.insert("FAKE_UA".into(), ua.into());
            let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
            host.start().await.unwrap();
            let th = host
                .start_thread("ops", &Settings::default())
                .await
                .unwrap();
            assert_eq!(host.instructions(&th, &lines), takes, "{ua}");
            let turn = host.start_turn(&th, "Question", None).await.unwrap();
            ended(&host, &turn).await;
            let start = calls(&dir)
                .into_iter()
                .find(|c| c["method"] == "turn/start")
                .unwrap();
            let params = &start["params"];
            assert_eq!(params["input"][0]["text"], "Question");
            if !takes {
                assert!(params.get("additionalContext").is_none(), "{ua}: {params}");
            } else {
                let context = params["additionalContext"].as_object().unwrap();
                let keys: Vec<&String> = context.keys().collect();
                let mut sorted = keys.clone();
                sorted.sort();
                assert_eq!(keys, sorted);
                assert!(context.len() >= 3, "{}", context.len());
                assert!(
                    keys.iter().all(|k| k.starts_with("tico_instructions_")),
                    "{keys:?}"
                );
                assert!(context.values().all(|e| e["kind"] == "application"
                    && e["value"].as_str().unwrap().len() <= CONTEXT_VALUE_MAX_BYTES));
                let joined: String = context
                    .values()
                    .map(|e| e["value"].as_str().unwrap())
                    .collect();
                assert_eq!(joined, lines.join("\n\n"));
            }
            host.stop().await;
            std::fs::remove_dir_all(dir).ok();
        }
    }

    /// A host whose app server is started again and now reports a Codex that does not keep additionalContext sends
    /// none, even for a thread it gave instructions before; so does a thread whose instructions a later turn declined.
    #[tokio::test]
    async fn cached_instructions_go_only_to_a_codex_that_takes_them_now() {
        let (dir, mut env) = kept_rig("codex-context-again");
        let ua = dir.join("ua");
        std::fs::write(&ua, "tico-keeper/0.172.0 (Linux)").unwrap();
        env.insert("FAKE_UA".into(), format!("@{}", ua.display()));
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        let th = host
            .start_thread("ops", &Settings::default())
            .await
            .unwrap();
        let lines = vec!["You are ops.".to_string()];
        assert!(host.instructions(&th, &lines));
        ended(&host, &host.start_turn(&th, "One", None).await.unwrap()).await;
        assert!(
            !host.instructions(&th, &[]),
            "a turn with no standing lines declines"
        );
        ended(&host, &host.start_turn(&th, "Two", None).await.unwrap()).await;
        assert!(host.instructions(&th, &lines));
        host.stop().await;
        std::fs::write(&ua, "tico-keeper/0.170.0 (Linux)").unwrap();
        host.start().await.unwrap();
        ended(&host, &host.start_turn(&th, "Three", None).await.unwrap()).await;
        let sent: Vec<bool> = calls(&dir)
            .iter()
            .filter(|c| c["method"] == "turn/start")
            .map(|c| c["params"].get("additionalContext").is_some())
            .collect();
        assert_eq!(sent, [true, false, false]);
        host.stop().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// Each call the fake app server got.
    pub(crate) fn calls(dir: &std::path::Path) -> Vec<Value> {
        std::fs::read_to_string(dir.join("calls.jsonl"))
            .unwrap_or_default()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }

    /// A first turn of `th` on `host` (cold), ended and given to the keeper.
    async fn first_turn(host: &CodexHost, settings: &Settings, text: &str) -> String {
        first_turn_on(host, settings, text, None).await
    }

    /// `first_turn` signed in with the plan login `login` (its subscription and revision).
    async fn first_turn_on(
        host: &CodexHost,
        settings: &Settings,
        text: &str,
        login: Option<(&str, i64)>,
    ) -> String {
        assert!(host.take_kept(None, settings, login).await.is_none());
        host.start().await.unwrap();
        let th = host.start_thread("ops", settings).await.unwrap();
        let turn = host.start_turn(&th, text, None).await.unwrap();
        ended(host, &turn).await;
        th
    }

    /// A plan login handed to `env` for one turn, as model_subscriptions hands it: in a home of the turn's own when
    /// `own`, else in the plan's home its turns share.
    fn plan_turn(
        state: &std::path::Path,
        id: &str,
        own: bool,
        env: &mut Env,
    ) -> Vec<crate::model_subscriptions::Delivered> {
        plan_turn_at(state, id, own, 1, env)
    }

    /// `plan_turn` at `revision`, the same sign-in file.
    fn plan_turn_at(
        state: &std::path::Path,
        id: &str,
        own: bool,
        revision: i64,
        env: &mut Env,
    ) -> Vec<crate::model_subscriptions::Delivered> {
        let mut item = json!({"id": id, "runtime": "codex", "kind": "codex_login", "file": "auth.json",
                              "value": "{\"tokens\":1}", "revision": revision, "billing": "subscription"});
        if own {
            item["source"] = json!("attempt");
        }
        let mut delivered = crate::model_subscriptions::apply(
            state,
            &json!([item]),
            env,
            &mut vec![],
            &mut Default::default(),
        );
        crate::model_subscriptions::start(&mut delivered, "codex", env).unwrap();
        delivered
    }

    /// A plan's sign-in in a home made for one turn stays while the keeper holds the app-server started on it: through
    /// the thread's next turn, which goes on in that app-server with a home of its own, until the app-server goes.
    #[tokio::test]
    async fn a_kept_app_server_keeps_its_own_turns_plan_home_through_the_next_turn_until_it_goes() {
        let (dir, base) = kept_rig("codex-kept-plan");
        let state = dir.join("state");
        std::fs::create_dir_all(&state).unwrap();
        let id = format!("kept-{}", uuid::Uuid::new_v4().simple());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;

        let mut env = base.clone();
        let mut delivered = plan_turn(&state, &id, true, &mut env);
        let first_file = delivered[0].file.clone().unwrap();
        assert!(crate::model_subscriptions::turn_only(
            first_file.parent().unwrap()
        ));
        let first = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let th = first_turn(&first, &turn_settings("turn-1", "gpt-5.5"), "Hi").await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        crate::model_subscriptions::finish(&mut delivered);
        assert!(
            first_file.exists(),
            "the kept app-server still signs in from it"
        );

        let mut env = base.clone();
        let mut delivered = plan_turn(&state, &id, true, &mut env);
        let next_file = delivered[0].file.clone().unwrap();
        assert_ne!(next_file, first_file);
        let next = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let kept = next
            .take_kept(Some(&th), &turn_settings("turn-2", "gpt-5.5"), None)
            .await
            .expect("warm");
        assert!(
            first_file.exists(),
            "its app-server goes on signed in there"
        );
        let turn = kept.start_turn(&th, "Go on", None).await.unwrap();
        ended(&kept, &turn).await;
        assert!(kept.release(Some(&th), None, &AtomicBool::new(false)).await);
        crate::model_subscriptions::finish(&mut delivered);
        assert!(!next_file.exists() && first_file.exists());

        keeper
            .prune_at(
                std::time::Instant::now() + crate::keeper::IDLE + Duration::from_secs(1),
                false,
            )
            .await;
        assert_eq!(keeper.count(), 0);
        assert!(!kept.alive());
        assert!(
            !first_file.parent().unwrap().exists(),
            "no copy left behind"
        );
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A plan's home its turns share (a legacy `codex_login` file), which another thread's turn or a newer revision can
    /// rewrite, keeps no app-server: it stops at the end of its turn, as before.
    #[tokio::test]
    async fn an_app_server_on_a_plan_home_its_turns_share_is_not_kept() {
        let (dir, mut env) = kept_rig("codex-shared-plan");
        let state = dir.join("state");
        std::fs::create_dir_all(&state).unwrap();
        let id = format!("shared-{}", uuid::Uuid::new_v4().simple());
        let mut delivered = plan_turn(&state, &id, false, &mut env);
        let file = delivered[0].file.clone().unwrap();
        assert!(!crate::model_subscriptions::turn_only(
            file.parent().unwrap()
        ));
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None)
            .with_keeper(keeper.clone())
            .unwrap();
        let th = first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "Hi").await;
        assert!(!host.release(Some(&th), None, &AtomicBool::new(false)).await);
        assert_eq!(keeper.count(), 0);
        host.finish_turn().await;
        crate::model_subscriptions::finish(&mut delivered);
        assert!(!file.exists());
        std::fs::remove_dir_all(dir).ok();
    }

    /// A kept app-server that could not take the turn's token (its token file unwritable) fails the turn before its
    /// prompt goes there.
    #[tokio::test]
    async fn a_kept_app_server_that_cannot_be_given_the_turns_token_fails_the_turn() {
        let (dir, env) = kept_rig("codex-kept-lend");
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let first = CodexHost::on_home(env.clone(), events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let th = first_turn(&first, &turn_settings("turn-1", "gpt-5.5"), "Hi").await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        let next = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let two = turn_settings("turn-2", "gpt-5.5");
        let kept = next.take_kept(Some(&th), &two, None).await.expect("warm");
        std::fs::remove_dir_all(kept.0.lease.as_ref().unwrap().folder()).unwrap();
        assert!(kept.lend_started(&two).is_err());
        kept.finish_turn().await;
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    /// Not kept: an app-server given a `/compact` (Codex answers it when it takes it, before the compaction ends), nor
    /// one whose attempt lost its lease.
    #[tokio::test]
    async fn an_app_server_given_a_compact_or_whose_lease_was_lost_is_not_kept() {
        let (dir, env) = kept_rig("codex-kept-compact");
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        for lost in [false, true] {
            let host =
                CodexHost::on_home(env.clone(), tokio::sync::mpsc::unbounded_channel().0, None)
                    .with_keeper(keeper.clone())
                    .unwrap();
            let th = first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "Hi").await;
            if !lost {
                host.start_command(&th, "/compact", None).await.unwrap();
            }
            assert!(!host.release(Some(&th), None, &AtomicBool::new(lost)).await);
            assert_eq!(keeper.count(), 0);
            // One whose lease was lost is never parked: it is left to its caller to stop (execute.rs `stop_host`).
            assert!(!lost || host.alive());
            host.finish_turn().await;
        }
        std::fs::remove_dir_all(dir).ok();
    }

    /// A plan's home a kept app-server signs in from stays through its sweep, which masks what its sign-in file holds,
    /// and with a process not seen to stop.
    #[tokio::test]
    async fn a_kept_app_servers_plan_home_stays_through_its_sweep_and_an_unconfirmed_stop() {
        let (dir, base) = kept_rig("codex-kept-sweep");
        let state = dir.join("state");
        std::fs::create_dir_all(&state).unwrap();
        let id = format!("sweep-{}", uuid::Uuid::new_v4().simple());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let mut env = base.clone();
        let mut delivered = plan_turn(&state, &id, true, &mut env);
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None)
            .with_keeper(keeper.clone())
            .unwrap();
        host.set_attempt(None);
        let th = first_turn(&host, &turn_settings("turn-1", "gpt-5.5"), "Hi").await;
        assert!(host.release(Some(&th), None, &AtomicBool::new(false)).await);
        crate::model_subscriptions::finish(&mut delivered);
        SWEPT_SIGN_IN.with(|read| read.set(None));
        keeper
            .prune_at(
                std::time::Instant::now() + crate::keeper::IDLE + Duration::from_secs(1),
                false,
            )
            .await;
        assert_eq!(keeper.count(), 0);
        assert_eq!(
            SWEPT_SIGN_IN.with(|read| read.get()),
            Some(true),
            "swept with its sign-in file there"
        );
        drop(host);

        // Not seen to stop, with a sweep or without one (a cleanup retry): its home stays while the host lives.
        for sweep in [true, false] {
            let mut env = base.clone();
            let mut delivered = plan_turn(&state, &id, true, &mut env);
            let home = std::path::PathBuf::from(env.get("CODEX_HOME").unwrap());
            let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
            *host.0.home.lock().unwrap() = crate::model_subscriptions::keep_home(&home);
            crate::model_subscriptions::finish(&mut delivered);
            if sweep {
                host.prepare_sweep();
            }
            let (failed, reaped) = tokio::sync::watch::channel(false);
            *host.0.reaped.lock().unwrap() = Some(reaped);
            drop(failed);
            host.finish_turn().await;
            assert!(
                home.join("auth.json").exists(),
                "kept while the process may run ({sweep})"
            );
            drop(host);
            assert!(!home.join("auth.json").exists());
        }
        std::fs::remove_dir_all(dir).ok();
    }

    /// The commands of a thread started in a kept app-server sign in from the plan home that process does, not the one
    /// made for the turn that went on in it.
    #[test]
    fn a_kept_app_servers_new_thread_signs_its_commands_in_from_its_own_home() {
        let (dir, base) = kept_rig("codex-kept-home");
        let state = dir.join("state");
        std::fs::create_dir_all(&state).unwrap();
        let id = format!("home-{}", uuid::Uuid::new_v4().simple());
        let (mut first, mut second) = (base.clone(), base.clone());
        let mut one = plan_turn(&state, &id, true, &mut first);
        let mut two = plan_turn(&state, &id, true, &mut second);
        let (kept, turn) = (
            first.get("CODEX_HOME").unwrap().clone(),
            second.get("CODEX_HOME").unwrap().clone(),
        );
        assert_ne!(kept, turn);
        let host = CodexHost::on_home(first, tokio::sync::mpsc::unbounded_channel().0, None);
        let params = host
            .thread_params(&Settings {
                env: second,
                ..Settings::default()
            })
            .to_string();
        assert!(
            params.contains(&kept) && !params.contains(&turn),
            "{params}"
        );
        crate::model_subscriptions::finish(&mut one);
        crate::model_subscriptions::finish(&mut two);
        std::fs::remove_dir_all(dir).ok();
    }

    /// A plan login handed again at a newer revision, its sign-in file the same, is another login: the thread's next
    /// turn starts its own app-server.
    #[tokio::test]
    async fn a_plan_login_at_a_new_revision_with_the_same_file_starts_the_next_turn_cold() {
        let (dir, base) = kept_rig("codex-kept-revision");
        let state = dir.join("state");
        std::fs::create_dir_all(&state).unwrap();
        let id = format!("rev-{}", uuid::Uuid::new_v4().simple());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let mut env = base.clone();
        let mut delivered = plan_turn_at(&state, &id, true, 1, &mut env);
        let first = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let one = turn_settings("turn-1", "gpt-5.5");
        let th = first_turn_on(&first, &one, "Hi", Some((&id, 1))).await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        crate::model_subscriptions::finish(&mut delivered);

        let mut env = base.clone();
        let mut delivered = plan_turn_at(&state, &id, true, 2, &mut env);
        let next = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let two = turn_settings("turn-2", "gpt-5.5");
        assert!(next
            .take_kept(Some(&th), &two, Some((&id, 2)))
            .await
            .is_none());
        assert_eq!(keeper.count(), 0);
        crate::model_subscriptions::finish(&mut delivered);
        drop((first, next));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A `turn/start` the app-server read and died on, unanswered, may have begun the turn: it counts as sent, so no
    /// fallback runs the message again (execute.rs `tools_settled`).
    #[tokio::test]
    async fn a_turn_start_the_app_server_died_on_counts_as_sent() {
        let (dir, env) = kept_rig("codex-sent");
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        let th = host
            .start_thread("ops", &turn_settings("t", "gpt-5.5"))
            .await
            .unwrap();
        assert!(!host.turn_sent());
        assert!(host.start_turn(&th, "DIE", None).await.is_err());
        assert!(host.turn_sent());
        host.finish_turn().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// A subagent an earlier turn started is that turn's: a tool it starts while a later turn runs is reported on its
    /// own turn, and goes on holding the kept process (`Kept::background`) when that later turn is interrupted.
    #[tokio::test]
    async fn an_earlier_turns_subagent_tool_still_holds_the_process_after_a_later_turn_is_interrupted(
    ) {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        let turn = |method: &str, id: &str, status: &str| json!({"method": method, "params": {"threadId": "th", "turn": {"id": id, "status": status}}});
        host.on_message(turn("turn/started", "t1", "inProgress"))
            .await;
        host.on_message(json!({"method": "thread/started",
            "params": {"thread": {"id": "sub", "parentThreadId": "th"}}}))
            .await;
        host.on_message(turn("turn/completed", "t1", "completed"))
            .await;
        host.on_message(turn("turn/started", "t2", "inProgress"))
            .await;
        host.on_message(json!({"method": "item/started", "params": {"threadId": "sub", "turnId": "s1",
            "item": {"type": "commandExecution", "id": "c1", "command": "sleep 600", "status": "inProgress"}}}))
            .await;
        host.on_message(turn("turn/completed", "t2", "interrupted"))
            .await;
        let kept = Kept(Some(host.clone()));
        assert!((kept.background().unwrap())(), "its tool still runs");
        let mut tools = vec![];
        while let Ok(event) = rx.try_recv() {
            if event["kind"] == "tool" {
                tools.push(event);
            }
        }
        assert_eq!(tools.len(), 1, "{tools:?}");
        assert_eq!(tools[0]["turn_id"], "t1");
    }

    /// A later turn that waits on an earlier turn's subagent (`receiverThreadIds`) before its tool ends does not take
    /// it over: the tool, and its failure, stay the earlier turn's.
    #[tokio::test]
    async fn a_later_turn_waiting_on_an_earlier_turns_subagent_leaves_its_tool_on_the_earlier_turn()
    {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        let turn = |method: &str, id: &str| json!({"method": method, "params": {"threadId": "th", "turn": {"id": id, "status": "completed"}}});
        let tool = |method: &str, status: &str| {
            json!({"method": method, "params": {"threadId": "sub", "turnId": "s1", "item": {"type": "commandExecution",
                "id": "c1", "command": "make test", "status": status, "exitCode": 2, "aggregatedOutput": "boom"}}})
        };
        host.on_message(turn("turn/started", "t1")).await;
        host.on_message(json!({"method": "thread/started",
            "params": {"thread": {"id": "sub", "parentThreadId": "th"}}}))
            .await;
        host.on_message(tool("item/started", "inProgress")).await;
        host.on_message(turn("turn/completed", "t1")).await;
        host.on_message(turn("turn/started", "t2")).await;
        host.on_message(json!({"method": "item/started", "params": {"threadId": "th", "turnId": "t2",
            "item": {"type": "collabAgentToolCall", "id": "w1", "tool": "wait", "status": "inProgress",
                     "receiverThreadIds": ["sub"]}}}))
            .await;
        host.on_message(tool("item/completed", "failed")).await;
        let mut on = vec![];
        while let Ok(event) = rx.try_recv() {
            if event["item_id"] == "c1" || event["failed_tool"]["item_id"] == "c1" {
                on.push((text_of(&event["kind"]), text_of(&event["turn_id"])));
            }
        }
        assert!(!on.is_empty());
        assert!(
            on.iter().all(|(kind, turn)| kind != "tool" || turn == "t1"),
            "{on:?}"
        );
        assert!(
            on.iter().all(|(kind, _)| kind == "tool"),
            "no failure kept for t2: {on:?}"
        );
    }

    /// A call an earlier turn started that fails while a later one runs is not kept as the later turn's failure.
    #[tokio::test]
    async fn an_earlier_turns_failed_call_is_not_the_next_turns_diagnostic() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        let turn = |method: &str, id: &str| json!({"method": method, "params": {"threadId": "th", "turn": {"id": id, "status": "completed"}}});
        let call = |method: &str, id: &str, turn: &str| {
            json!({"method": method, "params": {"threadId": "th", "turnId": turn, "item": {"type": "commandExecution",
                "id": id, "command": "make test", "status": "failed", "exitCode": 2, "aggregatedOutput": "boom"}}})
        };
        host.on_message(turn("turn/started", "t1")).await;
        host.on_message(call("item/started", "c1", "t1")).await;
        host.on_message(turn("turn/completed", "t1")).await;
        host.on_message(turn("turn/started", "t2")).await;
        host.on_message(call("item/completed", "c1", "t1")).await;
        host.on_message(call("item/started", "c2", "t2")).await;
        host.on_message(call("item/completed", "c2", "t2")).await;
        let mut failed = vec![];
        while let Ok(event) = rx.try_recv() {
            if let Some(id) = event["failed_tool"]["item_id"].as_str() {
                failed.push(id.to_string());
            }
        }
        assert_eq!(failed, ["c2"]);
    }

    /// A process whose output closed is killed and waited for until it has been reaped, not only until its output ended.
    #[tokio::test]
    async fn a_kept_app_servers_kill_waits_until_it_has_been_reaped() {
        let (dir, env) = kept_rig("codex-kept-kill");
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        let th = host
            .start_thread("ops", &turn_settings("t", "gpt-5.5"))
            .await
            .unwrap();
        assert!(host.start_turn(&th, "CLOSE", None).await.is_err());
        let gone = host
            .0
            .child
            .lock()
            .unwrap()
            .as_ref()
            .map(|(_, g)| g.clone())
            .unwrap();
        let kept = Kept(Some(host.clone()));
        (kept.kill())().await;
        assert!(gone.load(Ordering::SeqCst), "killed and reaped");
        drop((kept, host));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A bot's MCP server whose header names HUB_TOKEN holds the turn's own token in the app-server's config: that
    /// app-server stops with its turn.
    #[tokio::test]
    async fn an_app_server_whose_mcp_server_holds_the_turns_token_is_not_kept() {
        let (dir, mut env) = kept_rig("codex-kept-mcp");
        env.insert("HUB_TOKEN".into(), "turn-1".into());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None)
            .with_keeper(keeper.clone())
            .unwrap();
        let mut one = turn_settings("turn-1", "gpt-5.5");
        one.mcp_servers = vec![json!({"name": "ops", "url": "https://mcp.example/ops",
                                      "headers": {"Authorization": "Bearer ${HUB_TOKEN}"}})];
        let th = first_turn(&host, &one, "Hi").await;
        assert!(!host.release(Some(&th), None, &AtomicBool::new(false)).await);
        assert_eq!(keeper.count(), 0);
        host.finish_turn().await;
        std::fs::remove_dir_all(dir).ok();
    }

    /// Each turn stages its company skills in a folder of its own: the next turn still goes on in the kept app-server,
    /// told that turn's folder.
    #[tokio::test]
    async fn a_turns_own_company_skills_folder_keeps_the_app_server_and_is_given_to_it() {
        let (dir, env) = kept_rig("codex-kept-skills");
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let with_skills = |token: &str, folder: &str| Settings {
            company_skills: Some(dir.join(folder).display().to_string()),
            ..turn_settings(token, "gpt-5.5")
        };
        let first = CodexHost::on_home(env.clone(), events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let th = first_turn(&first, &with_skills("turn-1", "skills-1"), "Hi").await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        let next = CodexHost::on_home(env, events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let two = with_skills("turn-2", "skills-2");
        let kept = next.take_kept(Some(&th), &two, None).await.expect("warm");
        assert_eq!(kept.resume_thread(&th, &two).await.unwrap(), th);
        let roots: Vec<Value> = calls(&dir)
            .iter()
            .filter(|c| c["method"] == "skills/extraRoots/set")
            .map(|c| c["params"]["extraRoots"].clone())
            .collect();
        assert_eq!(roots.last(), Some(&json!(skill_roots(&two))), "{roots:?}");
        kept.finish_turn().await;
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A kept app-server's stderr is the process's: what it says during a later turn is scrubbed of that turn's
    /// secrets and of every earlier turn's it was lent, whichever turn caused it.
    #[tokio::test]
    async fn a_kept_app_servers_stderr_is_scrubbed_of_every_turns_secrets() {
        let (dir, env) = kept_rig("codex-kept-stderr");
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let first = CodexHost::on_home(env.clone(), tokio::sync::mpsc::unbounded_channel().0, None)
            .with_keeper(keeper.clone())
            .unwrap();
        first.set_attempt(Some(Arc::new(Redactor::new(&[
            "synthetic-first-secret".to_string()
        ]))));
        let th = first_turn(&first, &turn_settings("turn-1", "gpt-5.5"), "ERR:noise-1\n").await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let next = CodexHost::on_home(env, tx, None)
            .with_keeper(keeper.clone())
            .unwrap();
        next.set_attempt(Some(Arc::new(Redactor::new(&[
            "synthetic-second-secret".to_string()
        ]))));
        let kept = next
            .take_kept(Some(&th), &turn_settings("turn-2", "gpt-5.5"), None)
            .await
            .expect("warm");
        let turn = kept
            .start_turn(
                &th,
                "ERR:old synthetic-first-secret\nnew synthetic-second-secret\n",
                None,
            )
            .await
            .unwrap();
        ended(&kept, &turn).await;
        // Its stderr is read apart from its stdout: wait for the tail holding both lines.
        let mut tails = vec![];
        let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
        while !tails
            .iter()
            .any(|t: &String| t.contains("old") && t.contains("new"))
        {
            match tokio::time::timeout_at(deadline, rx.recv()).await {
                Ok(Some(event)) => tails.extend(event["stderr_tail"].as_str().map(String::from)),
                _ => panic!("no stderr tail with both lines: {tails:?}"),
            }
        }
        assert!(tails.iter().all(|t| !t.contains("synthetic-")), "{tails:?}");
        kept.finish_turn().await;
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A turn that ends within the stderr reader's second still has what its app-server said, by the time the process
    /// is kept; the next turn on it has only its own.
    #[tokio::test]
    async fn a_short_turns_stderr_is_sent_before_its_app_server_is_kept_and_never_again() {
        let (dir, env) = kept_rig("codex-short-stderr");
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let tails = |rx: &mut tokio::sync::mpsc::UnboundedReceiver<Value>| -> Vec<String> {
            std::iter::from_fn(|| rx.try_recv().ok())
                .filter_map(|ev| ev["stderr_tail"].as_str().map(String::from))
                .collect()
        };
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let first = CodexHost::on_home(env.clone(), tx, None)
            .with_keeper(keeper.clone())
            .unwrap();
        let one = turn_settings("turn-1", "gpt-5.5");
        let th = first_turn(&first, &one, "ERR:the disk is nearly full\n").await;
        assert!(
            first
                .release(Some(&th), None, &AtomicBool::new(false))
                .await
        );
        assert_eq!(
            tails(&mut rx).last().map(String::as_str),
            Some("the disk is nearly full")
        );
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let next = CodexHost::on_home(env, tx, None)
            .with_keeper(keeper.clone())
            .unwrap();
        let two = turn_settings("turn-2", "gpt-5.5");
        let kept = next.take_kept(Some(&th), &two, None).await.expect("warm");
        let turn = kept
            .start_turn(&th, "ERR:one more thing\n", None)
            .await
            .unwrap();
        ended(&kept, &turn).await;
        assert!(kept.release(Some(&th), None, &AtomicBool::new(false)).await);
        let said = tails(&mut rx);
        assert_eq!(said.last().map(String::as_str), Some("one more thing"));
        assert!(!said.iter().any(|t| t.contains("nearly full")), "{said:?}");
        keeper.release(&th).await;
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    #[tokio::test]
    async fn retry_stalled_keeps_turn_running_until_turn_completed() {
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        let host = CodexHost::on_home(Env::new(), tx, None);
        host.0
            .active_turn
            .lock()
            .unwrap()
            .insert("th-1".into(), "turn-1".into());
        host.0.retrying.lock().unwrap().insert(
            "turn-1".into(),
            Retrying {
                run: 1,
                thread: "th-1".into(),
                err: json!({"message": "rate limited"}),
                text: "rate limited".into(),
            },
        );
        // A release polling `turn_running` reads it between the two marks too.
        let between = std::rc::Rc::new(std::cell::Cell::new(None));
        let seen = between.clone();
        BETWEEN_STALL_MARKS.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(move |host: &CodexHost| {
                seen.set(Some(host.turn_running("th-1")))
            }))
        });
        host.retry_stalled("turn-1", 1).await;
        BETWEEN_STALL_MARKS.with(|hook| hook.borrow_mut().take());
        assert_eq!(
            between.get(),
            Some(true),
            "the expired turn read as ended between its marks"
        );
        assert!(
            host.turn_running("th-1"),
            "stalled turn must remain running until Codex sends turn/completed"
        );
        // Once Codex sends turn/completed, turn_running becomes false.
        host.on_notification(
            "turn/completed",
            &json!({"threadId": "th-1", "turn": {"id": "turn-1", "status": "interrupted"}}),
        );
        assert!(!host.turn_running("th-1"));
    }

    #[tokio::test]
    async fn compact_fails_immediately_on_exit_cleans_on_drop_and_stop_blanks_lease_token() {
        // 1. App-server exits mid-compaction: compact() fails immediately (never waits COMPACT_TIMEOUT).
        let dir = std::env::temp_dir().join(format!(
            "codex-compact-exit-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        crate::util::write_script(
            &dir.join("codex"),
            r#"#!/usr/bin/env python3
import json, os, signal, sys, time
mode = os.environ.get("FAKE_COMPACT_MODE", "exit")
tok_out = os.environ.get("TOKEN_AT_TERM", "")
def on_term(*_):
    if tok_out:
        tok_path = os.environ.get("HUB_TOKEN", "").removeprefix("tico-file:")
        val = open(tok_path).read() if tok_path and os.path.exists(tok_path) else "MISSING"
        with open(tok_out, "w") as f:
            f.write(val)
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method")
    mid = msg.get("id")
    if m == "initialize":
        print(json.dumps({"id": mid, "result": {"userAgent": "codex/0.172.0"}}), flush=True)
    elif m == "thread/start":
        print(json.dumps({"id": mid, "result": {"thread": {"id": "thr_1"}}}), flush=True)
    elif m == "thread/compact/start":
        print(json.dumps({"id": mid, "result": {}}), flush=True)
        if mode == "exit":
            sys.exit(1)
while True:
    time.sleep(0.1)
"#,
        );
        let mut env = Env::new();
        env.insert(
            "PATH".into(),
            format!(
                "{}:{}",
                dir.display(),
                std::env::var("PATH").unwrap_or_default()
            ),
        );
        env.insert("FAKE_COMPACT_MODE".into(), "exit".into());
        let host = CodexHost::on_home(env.clone(), tokio::sync::mpsc::unbounded_channel().0, None);
        host.start().await.unwrap();
        let th = host
            .start_thread("ops", &turn_settings("tok", "gpt-5.5"))
            .await
            .unwrap();
        let res = tokio::time::timeout(Duration::from_secs(5), host.compact(&th))
            .await
            .expect("compact() must not hang when app-server exits");
        assert!(res.is_err(), "{res:?}");
        assert!(host.0.compacting.lock().unwrap().is_empty());

        // 2. Dropping a pending compact() future cleans up `compacting` via Drop guard.
        let mut env_hang = env.clone();
        env_hang.insert("HUB_TOKEN".into(), "secret-codex-tok".into());
        env_hang.insert("FAKE_COMPACT_MODE".into(), "hang".into());
        env_hang.insert(
            "TOKEN_AT_TERM".into(),
            dir.join("at-term").display().to_string(),
        );
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 4));
        let host2 = CodexHost::on_home(env_hang, tokio::sync::mpsc::unbounded_channel().0, None)
            .with_keeper(keeper)
            .unwrap();
        let settings = turn_settings("secret-codex-tok", "gpt-5.5");
        host2.start().await.unwrap();
        let lease_file = host2.0.lease.as_ref().unwrap().path().to_path_buf();
        assert_eq!(
            std::fs::read_to_string(&lease_file).unwrap(),
            "secret-codex-tok"
        );
        let th2 = host2.start_thread("ops", &settings).await.unwrap();
        {
            let fut = host2.compact(&th2);
            let _ = tokio::time::timeout(Duration::from_millis(150), fut).await;
        }
        assert!(
            host2.0.compacting.lock().unwrap().is_empty(),
            "Drop guard must remove thread from compacting when compact() is cancelled"
        );

        // 3. stop_and_reap() blanks `lease-token` before sending SIGTERM.
        host2.stop_and_reap().await.unwrap();
        assert_eq!(
            std::fs::read_to_string(dir.join("at-term")).unwrap(),
            "",
            "codex stop_and_reap must blank lease-token before SIGTERM"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
    /// An attempt whose lease is lost just after it parked its app-server stops only the session it parked: the next
    /// attempt, which took that process and parked it again meanwhile, keeps it running.
    #[tokio::test]
    async fn a_lease_lost_after_the_handoff_never_stops_the_next_attempts_process() {
        let (dir, mut env) = kept_rig("codex-kept-handoff");
        env.insert("HUB_TOKEN".into(), "turn-1".into());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let events = || tokio::sync::mpsc::unbounded_channel().0;
        let first = CodexHost::on_home(env.clone(), events(), None)
            .with_keeper(keeper.clone())
            .unwrap();
        let th = first_turn(&first, &turn_settings("turn-1", "gpt-5.5"), "Hi").await;
        let lost = Arc::new(AtomicBool::new(false));
        let second = Arc::new(std::sync::Mutex::new(None));
        {
            let (keeper, env, th, lost, second) = (
                keeper.clone(),
                env.clone(),
                th.clone(),
                lost.clone(),
                second.clone(),
            );
            AFTER_PARK.with(|hook| {
                *hook.borrow_mut() = Some(Box::new(move || {
                    Box::pin(async move {
                        // The next attempt takes the parked process, runs its turn and parks it again; then the first
                        // attempt's lease is seen lost.
                        let next = CodexHost::on_home(env, events(), None)
                            .with_keeper(keeper)
                            .unwrap();
                        let two = turn_settings("turn-2", "gpt-5.5");
                        let kept = next.take_kept(Some(&th), &two, None).await.expect("warm");
                        kept.lend_started(&two).unwrap();
                        let turn = kept.start_turn(&th, "Go on", None).await.unwrap();
                        ended(&kept, &turn).await;
                        assert!(kept.release(Some(&th), None, &AtomicBool::new(false)).await);
                        *second.lock().unwrap() = Some((next, kept));
                        lost.store(true, Ordering::SeqCst);
                    })
                }))
            });
        }
        assert!(first.release(Some(&th), None, &lost).await);
        let (next, kept) = second.lock().unwrap().take().expect("the next attempt ran");
        assert_eq!(
            keeper.count(),
            1,
            "the next attempt's session is still kept"
        );
        assert!(kept.alive(), "the next attempt's app-server still runs");
        drop((first, next, kept));
        std::fs::remove_dir_all(dir).ok();
    }

    /// An app-server started again in place of one that exited reads the turn's token, not the blank its stop wrote.
    #[tokio::test]
    async fn a_restarted_app_server_still_has_the_turns_token() {
        let (dir, mut env) = kept_rig("codex-kept-restart");
        env.insert("HUB_TOKEN".into(), "turn-1".into());
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
        let host = CodexHost::on_home(env, tokio::sync::mpsc::unbounded_channel().0, None)
            .with_keeper(keeper)
            .unwrap();
        host.start().await.unwrap();
        let file = host.0.lease.as_ref().unwrap().path().to_path_buf();
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "turn-1");
        host.0.child.lock().unwrap().as_ref().unwrap().0.kill();
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while host.alive() {
            assert!(
                tokio::time::Instant::now() < by,
                "the app-server never exited"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        host.start().await.unwrap();
        assert!(host.alive());
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "turn-1");
        // One whose token cannot be read is not started without it.
        host.0.child.lock().unwrap().as_ref().unwrap().0.kill();
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while host.alive() {
            assert!(
                tokio::time::Instant::now() < by,
                "the app-server never exited"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        std::fs::remove_file(&file).unwrap();
        std::fs::create_dir(&file).unwrap();
        assert!(host.start().await.is_err());
        assert!(!host.alive());
        std::fs::remove_dir(&file).unwrap();
        // Nor one whose token file is too big to be a token: it is refused before it is read whole.
        std::fs::write(&file, vec![b'x'; LEASE_TOKEN_MAX + 1]).unwrap();
        assert!(host.start().await.is_err());
        assert!(!host.alive());
        host.stop_and_reap().await.unwrap();
        std::fs::remove_dir_all(dir).ok();
    }
}
