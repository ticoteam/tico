//! The generic ACP host: any CLI that speaks ACP (Agent Client Protocol, hosts/acp.rs) over its stdin and stdout runs
//! here, described by its harness manifest (`protocol = "acp"` and an `[acp]` table, docs/harnesses.md) rather than by
//! a Rust host of its own. Grok Build (driven as T3 Code drives it), the Gemini CLI and Cursor's agent run here; their
//! manifests say
//!
//!     grok agent --always-approve --no-leader stdio
//!     gemini --acp --model gemini-3.8-flash --approval-mode yolo --skip-trust
//!     cursor-agent --model auto --force --trust acp
//!
//! with the model and effort set on each session (`session/set_model`). One process per bot, started with the first
//! thread once the bot's environment is known; a thread with another command line or environment restarts it, as an
//! ACP session cannot set its tools' environment.
//! `session/prompt` is a long-running request whose answer ends the turn, so it is sent without waiting and its
//! `stopReason` becomes `turn_completed` (or `turn_failed`). Turn ids are the runner's own.
//!
//! What stays per CLI lives beside its manifest: how a login is read and handed to the bot user (hosts/grok.rs,
//! reached through `prepare_login_home` and `file_signed_in` in hosts/mod.rs), and a home of the bot's own that the
//! agent reads its settings from (hosts/gemini.rs, reached through `prepare_agent`).

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::process::ChildStdin;

use super::acp::{self, Message, Reply, RequestError};
use super::{event, failed, is_limit, Events, HostError, Settings};
use crate::env::Env;
use crate::util::{log, text_of, truthy};

/// How a saved conversation is opened again (`[acp] resume`).
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Reopen {
    /// `session/load` (the agent replays the conversation as updates, which no turn takes).
    Load,
    /// `session/resume`.
    Resume,
    /// By what the agent's `initialize` answer says it can do: `session/load` when offered, else `session/resume`
    /// (T3 Code's order).
    Auto,
}

/// How a tool's permission (`session/request_permission`) is answered (`[acp] permission`).
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Permissions {
    /// Always given: for a CLI started with its own always-approve switch.
    Allow,
    /// Given while a turn runs on the session that asks, refused otherwise.
    Turn,
    /// Always refused.
    Refuse,
}

/// The `mcpServers` a session is opened with (`[acp] mcp_servers`).
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum McpServers {
    /// The bot's servers in ACP's own shape (crate::mcp::acp_config).
    Acp,
    /// None: the CLI takes no servers from its client.
    None,
}

/// What a `session/prompt` answer's `usage` says (`[acp] usage`), for the turn's `tokens` event.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Usage {
    /// Not read: the CLI sends none, or none Tico can price (Grok's, Cursor's).
    None,
    /// ACP's own counts: `inputTokens` leaves out the cache reads and writes, which Tico's input counts.
    Acp,
    /// `inputTokens` already holds the cache reads (the Gemini CLI's, from Gemini's `promptTokenCount`).
    InputHoldsCache,
}

/// A manifest's `[acp]` table: everything the generic host needs to run one CLI.
#[derive(Clone, Debug, PartialEq)]
pub struct AcpSpec {
    /// The command line after the executable; `{model}` and `{effort}` are the bot's.
    pub args: Vec<String>,
    /// What errors and logs call the running agent ("grok agent").
    pub label: String,
    /// `{model}` when the bot names none.
    pub default_model: String,
    /// `[acp.models]`: the models Tico offers on this CLI (`model_list = "host"`), each with the CLI's own name for
    /// it. A model not listed passes through as the bot names it. Sorted.
    pub models: Vec<(String, String)>,
    pub usage: Usage,
    /// The efforts the CLI takes, lower case; another is `default_effort`. Empty: any the bot names.
    pub efforts: Vec<String>,
    pub default_effort: String,
    /// Variables set on the agent process only (not on logins or version probes, which `[env]` covers). Sorted.
    pub env: Vec<(String, String)>,
    pub mcp_servers: McpServers,
    pub resume: Reopen,
    pub permission: Permissions,
    /// How long one request may wait for its answer, and one write for the agent to read it.
    pub request_timeout: Duration,
    /// How long a stop waits for the agent's input before ending the process anyway.
    pub stop_wait: Duration,
    /// How long `session/cancel` may wait for the agent's input; None: the keeper's interrupt wait.
    pub cancel_wait: Option<Duration>,
    /// The agent's own JSON-RPC error codes for a usage limit (`limit_codes`: xAI's -32003): a refused prompt with one
    /// is a limit whatever its message says. Codes from -32000 to -32099 are each server's own, so only its manifest
    /// can name them.
    pub limit_codes: Vec<i64>,
    /// The model and effort are set on each session with `session/set_model` (effort as `_meta.reasoningEffort`),
    /// not on the command line, so a change needs no restart.
    pub session_model: bool,
    /// A `session/load` counts as loaded once its replay has been quiet this long, as some agents (Grok) can leave
    /// the request unanswered after the replay ends. None: wait for the answer.
    pub load_idle: Option<Duration>,
    /// The `authenticate` method asked for when opening a session says authentication is required (code -32000);
    /// empty: never authenticate.
    pub auth_method: String,
    /// The method asked for instead when one of `api_key_env` is set for the turn.
    pub api_key_auth_method: String,
    /// The manifest's `auth.api_key_env` (set by harness_tools, not by `[acp]`).
    pub api_key_env: Vec<String>,
    /// `initialize`'s `_meta`: what the client says it is (Grok: `clientType = "extension"`). Empty: none.
    pub initialize_meta: Vec<(String, String)>,
    /// The request that puts a message into a running prompt (Grok: `_x.ai/interject`); empty: no steering.
    pub steer_method: String,
    /// How long a cancelled turn waits for the agent to end it before the host ends it as interrupted and stops the
    /// process (T3 Code's cancel timeout).
    pub cancel_timeout: Duration,
    /// The oldest release whose `session/load` sends all of its history before it answers (`load_minimum`). Set,
    /// the agent's version is read as it starts, and a saved session is never loaded on an older release, or one
    /// whose version cannot be read: history it sends after the answer carries no mark and would join the next reply.
    pub load_minimum: String,
    /// How the CLI says its version: the manifest's `[version] args` and `pattern` (set by harness_tools).
    pub version_args: Vec<String>,
    pub version_pattern: String,
}

const KEYS: &[&str] = &[
    "args",
    "label",
    "default_model",
    "models",
    "usage",
    "efforts",
    "default_effort",
    "env",
    "mcp_servers",
    "resume",
    "permission",
    "request_timeout_s",
    "stop_wait_s",
    "cancel_wait_s",
    "limit_codes",
    "session_model",
    "load_idle_s",
    "auth_method",
    "api_key_auth_method",
    "initialize_meta",
    "steer_method",
    "cancel_timeout_s",
    "load_minimum",
];

impl AcpSpec {
    /// The `[acp]` table of the manifest at `at`, for `executable`; Err names the field.
    pub fn parse(raw: &toml::Value, executable: &str, at: &str) -> Result<AcpSpec, String> {
        let Some(t) = raw.as_table() else {
            return Err(format!("{at}: [acp] must be a table"));
        };
        if let Some(k) = t.keys().find(|k| !KEYS.contains(&k.as_str())) {
            return Err(format!("{at}: unknown acp field {k}"));
        }
        let text = |k: &str| -> Result<String, String> {
            match t.get(k) {
                None => Ok(String::new()),
                Some(v) => v
                    .as_str()
                    .map(|s| s.trim().to_string())
                    .ok_or_else(|| format!("{at}: acp.{k} must be a string")),
            }
        };
        let list = |k: &str| -> Result<Vec<String>, String> {
            match t.get(k) {
                None => Ok(vec![]),
                Some(toml::Value::Array(a)) => a
                    .iter()
                    .map(|v| v.as_str().filter(|s| !s.is_empty()).map(String::from))
                    .collect::<Option<Vec<_>>>()
                    .ok_or_else(|| format!("{at}: acp.{k} must be a list of strings")),
                Some(_) => Err(format!("{at}: acp.{k} must be a list of strings")),
            }
        };
        let choice = |k: &str, default: &str, choices: &[&str]| -> Result<String, String> {
            let v = text(k)?;
            let v = if v.is_empty() { default.to_string() } else { v };
            if choices.contains(&v.as_str()) {
                Ok(v)
            } else {
                Err(format!("{at}: acp.{k} is one of {}", choices.join(", ")))
            }
        };
        let seconds = |k: &str| -> Result<Option<Duration>, String> {
            match t.get(k) {
                None => Ok(None),
                Some(v) => v
                    .as_integer()
                    .filter(|n| *n > 0)
                    .map(|n| Some(Duration::from_secs(n as u64)))
                    .ok_or_else(|| format!("{at}: acp.{k} must be a positive number of seconds")),
            }
        };
        let args = list("args")?;
        if args.is_empty() {
            return Err(format!(
                "{at}: acp.args is the command line after the executable"
            ));
        }
        let uses = |p: &str| args.iter().any(|a| a.contains(p));
        if args.iter().any(|a| {
            let rest = a.replace("{model}", "").replace("{effort}", "");
            rest.contains('{') || rest.contains('}')
        }) {
            return Err(format!(
                "{at}: acp.args may hold {{model}} and {{effort}}, nothing else in braces"
            ));
        }
        let default_model = text("default_model")?;
        if uses("{model}") && default_model.is_empty() {
            return Err(format!(
                "{at}: acp.args uses {{model}}, so acp.default_model is needed"
            ));
        }
        let session_model = match t.get("session_model") {
            None => false,
            Some(v) => v
                .as_bool()
                .ok_or_else(|| format!("{at}: acp.session_model must be true or false"))?,
        };
        if session_model && (uses("{model}") || uses("{effort}")) {
            return Err(format!(
                "{at}: acp.session_model sets the model in the session, so acp.args cannot hold {{model}} or {{effort}}"
            ));
        }
        if session_model && default_model.is_empty() {
            return Err(format!("{at}: acp.session_model needs acp.default_model"));
        }
        let efforts: Vec<String> = list("efforts")?
            .into_iter()
            .map(|e| e.to_lowercase())
            .collect();
        let default_effort = text("default_effort")?.to_lowercase();
        if uses("{effort}") && default_effort.is_empty() {
            return Err(format!(
                "{at}: acp.args uses {{effort}}, so acp.default_effort is needed"
            ));
        }
        if !efforts.is_empty() && !default_effort.is_empty() && !efforts.contains(&default_effort) {
            return Err(format!(
                "{at}: acp.default_effort is not one of acp.efforts"
            ));
        }
        let mut env = vec![];
        match t.get("env") {
            None => {}
            Some(toml::Value::Table(vars)) => {
                for (k, v) in vars {
                    let name_ok = !k.is_empty()
                        && k.starts_with(|c: char| c.is_ascii_uppercase())
                        && k.chars()
                            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_');
                    match v.as_str() {
                        Some(v) if name_ok => env.push((k.clone(), v.to_string())),
                        _ => return Err(format!("{at}: [acp.env] maps variable names to strings")),
                    }
                }
            }
            Some(_) => return Err(format!("{at}: [acp.env] maps variable names to strings")),
        }
        env.sort();
        let limit_codes = match t.get("limit_codes") {
            None => vec![],
            Some(toml::Value::Array(codes)) => codes
                .iter()
                .map(|c| c.as_integer())
                .collect::<Option<Vec<i64>>>()
                .ok_or_else(|| format!("{at}: acp.limit_codes is a list of error codes"))?,
            Some(_) => return Err(format!("{at}: acp.limit_codes is a list of error codes")),
        };
        let mut initialize_meta = vec![];
        match t.get("initialize_meta") {
            None => {}
            Some(toml::Value::Table(fields)) => {
                for (k, v) in fields {
                    match v.as_str() {
                        Some(v) if !k.is_empty() => {
                            initialize_meta.push((k.clone(), v.to_string()))
                        }
                        _ => {
                            return Err(format!(
                                "{at}: [acp.initialize_meta] maps names to strings"
                            ))
                        }
                    }
                }
            }
            Some(_) => return Err(format!("{at}: [acp.initialize_meta] maps names to strings")),
        }
        initialize_meta.sort();
        let auth_method = text("auth_method")?;
        let api_key_auth_method = text("api_key_auth_method")?;
        if !api_key_auth_method.is_empty() && auth_method.is_empty() {
            return Err(format!(
                "{at}: acp.api_key_auth_method needs acp.auth_method"
            ));
        }
        let mut models = vec![];
        match t.get("models") {
            None => {}
            Some(toml::Value::Table(names)) => {
                for (k, v) in names {
                    match v.as_str().map(str::trim) {
                        Some(v) if !k.trim().is_empty() && !v.is_empty() => {
                            models.push((k.trim().to_string(), v.to_string()))
                        }
                        _ => {
                            return Err(format!(
                                "{at}: [acp.models] maps Tico's model names to the CLI's"
                            ))
                        }
                    }
                }
            }
            Some(_) => {
                return Err(format!(
                    "{at}: [acp.models] maps Tico's model names to the CLI's"
                ))
            }
        }
        models.sort();
        let label = text("label")?;
        Ok(AcpSpec {
            limit_codes,
            label: if label.is_empty() {
                executable.to_string()
            } else {
                label
            },
            default_model,
            models,
            usage: match choice("usage", "none", &["none", "acp", "input_holds_cache"])?.as_str() {
                "acp" => Usage::Acp,
                "input_holds_cache" => Usage::InputHoldsCache,
                _ => Usage::None,
            },
            efforts,
            default_effort,
            env,
            mcp_servers: match choice("mcp_servers", "acp", &["acp", "none"])?.as_str() {
                "none" => McpServers::None,
                _ => McpServers::Acp,
            },
            resume: match choice("resume", "auto", &["auto", "load", "resume"])?.as_str() {
                "load" => Reopen::Load,
                "resume" => Reopen::Resume,
                _ => Reopen::Auto,
            },
            permission: match choice("permission", "turn", &["turn", "allow", "refuse"])?.as_str() {
                "allow" => Permissions::Allow,
                "refuse" => Permissions::Refuse,
                _ => Permissions::Turn,
            },
            // T3 Code's startup request timeout (90 s for initialize, session/new, load and resume).
            request_timeout: seconds("request_timeout_s")?.unwrap_or(Duration::from_secs(90)),
            stop_wait: seconds("stop_wait_s")?.unwrap_or(Duration::from_secs(5)),
            cancel_wait: seconds("cancel_wait_s")?,
            session_model,
            load_idle: seconds("load_idle_s")?,
            auth_method,
            api_key_auth_method,
            api_key_env: vec![],
            initialize_meta,
            steer_method: text("steer_method")?,
            cancel_timeout: seconds("cancel_timeout_s")?.unwrap_or(Duration::from_secs(15)),
            load_minimum: match text("load_minimum")? {
                v if crate::cli_compat::Compat::parse(&v, &[]).is_ok() => v,
                v => {
                    return Err(format!(
                        "{at}: acp.load_minimum {v:?} is not a version (1.2.3)"
                    ))
                }
            },
            version_args: vec!["--version".into()],
            version_pattern: r"(\d+\.\d+\.\d+)".into(),
            args,
        })
    }

    /// The effort the CLI is given: the bot's when the CLI takes it, else the default.
    pub fn effort(&self, effort: Option<&str>) -> String {
        let asked = effort.unwrap_or_default().trim().to_lowercase();
        if self.efforts.contains(&asked) || (self.efforts.is_empty() && !asked.is_empty()) {
            asked
        } else {
            self.default_effort.clone()
        }
    }

    /// The CLI's name for the bot's model (else the default).
    pub fn model(&self, model: Option<&str>) -> String {
        let model = model
            .map(str::trim)
            .filter(|m| !m.is_empty())
            .unwrap_or(&self.default_model);
        self.models
            .iter()
            .find(|(ours, _)| ours == model)
            .map_or(model, |(_, theirs)| theirs)
            .to_string()
    }

    /// The models Tico offers on this CLI (`[acp.models]`), by Tico's names.
    pub fn model_names(&self) -> Vec<String> {
        self.models.iter().map(|(ours, _)| ours.clone()).collect()
    }

    /// `program` and `args`, with the bot's model (else the default) and effort in place.
    pub fn argv(&self, program: &str, model: Option<&str>, effort: Option<&str>) -> Vec<String> {
        let model = self.model(model);
        let model = model.as_str();
        let effort = self.effort(effort);
        // One pass: a model whose name holds "{effort}" stays as it is.
        std::iter::once(program.to_string())
            .chain(self.args.iter().map(|a| {
                a.split("{model}")
                    .map(|part| part.replace("{effort}", &effort))
                    .collect::<Vec<_>>()
                    .join(model)
            }))
            .collect()
    }

    fn cancel_wait(&self) -> Duration {
        self.cancel_wait.unwrap_or(crate::keeper::INTERRUPT_WAIT)
    }

    /// The `authenticate` method for a turn in `env`: the API-key one when a key is set, else the default; None when
    /// the manifest names none.
    pub fn auth_method_for(&self, env: &Env) -> Option<&str> {
        let keyed = self
            .api_key_env
            .iter()
            .any(|k| env.get(k).is_some_and(|v| !v.trim().is_empty()));
        if keyed && !self.api_key_auth_method.is_empty() {
            Some(&self.api_key_auth_method)
        } else {
            Some(self.auth_method.as_str()).filter(|m| !m.is_empty())
        }
    }
}

type Client = acp::Client<ChildStdin, Prompt>;

/// A `session/prompt` in flight: its response ends the turn.
struct Prompt {
    session: String,
    turn: String,
}

/// The running process: its command and environment, how to stop it, and two ends watched apart. Its output can
/// close while the process still runs (and holds its login store and folder), so a replacement waits for the exit.
struct Running {
    cmd: Vec<String>,
    env: Env,
    /// The CLI's version as it started, read only for `load_minimum`; empty when not read or unreadable.
    version: String,
    stopper: super::Stopper,
    /// Its output closed: nothing more comes back from it.
    ended: Arc<AtomicBool>,
    /// True once the process is reaped and its error output read.
    exited: tokio::sync::watch::Receiver<bool>,
    /// Being stopped by the cancel timeout (`give_up_on`): it takes no more turns and is given no permission, and it
    /// stays here until reaped, so a replacement still waits for it (`configure` and `end`).
    retiring: Arc<AtomicBool>,
}

impl Running {
    fn alive(&self) -> bool {
        !self.ended.load(Ordering::SeqCst)
            && !*self.exited.borrow()
            && !self.retiring.load(Ordering::SeqCst)
    }
}

/// Waits up to `wait` for the process `exited` watches to be reaped; whether it was.
async fn reaped(mut exited: tokio::sync::watch::Receiver<bool>, wait: Duration) -> bool {
    tokio::time::timeout(wait, exited.wait_for(|done| *done))
        .await
        .is_ok_and(|r| r.is_ok())
}

/// How long a process told to stop has to end before SIGKILL.
const STOP_GRACE: Duration = Duration::from_secs(5);

struct Shared {
    allocation: super::Allocation,
    bot: String,
    /// The manifest runtime this host runs (`grok`), for its capabilities and login glue.
    runtime: String,
    /// A folder of this bot's own for the CLI's state, where its glue keeps one (`prepare_agent`).
    home: Option<PathBuf>,
    program: String,
    spec: AcpSpec,
    tx: Events,
    /// The running process's client, a new one for each process: requests in flight, a `session/prompt`'s answer
    /// coming back to `finish`.
    client: Mutex<Arc<Client>>,
    /// The command and environment it runs with, and how to stop it.
    child: Mutex<Option<Running>>,
    /// The running process's `initialize` answer: what it can do.
    init: Mutex<Value>,
    /// The turn running on each session.
    turns: Mutex<HashMap<String, String>>,
    /// Turns told to stop with `session/cancel`: their permission requests are cancelled, as ACP requires.
    cancelled: Mutex<HashSet<String>>,
    reply: Mutex<HashMap<String, String>>,
    boundary: Mutex<HashSet<String>>,
    /// The `messageId` of each turn's last text chunk.
    message: Mutex<HashMap<String, String>>,
    done_turns: Mutex<HashSet<String>>,
    /// Held while a cancel timeout marks its process and ends its turn (`give_up_on`).
    giving_up: Mutex<()>,
    /// Held by `configure` (which ends and launches) and `stop` (which ends), so two processes never run beside
    /// each other and a stop never misses a process a restart is starting.
    configuring: tokio::sync::Mutex<()>,
    /// Each session a `session/load` is opening with `load_idle`: woken by every update its replay sends.
    loading: Mutex<HashMap<String, Arc<tokio::sync::Notify>>>,
    /// Each running turn's `session/prompt`: the client it went to and its id, retired when the turn ends another way.
    prompts: Mutex<HashMap<String, (Arc<Client>, i64)>>,
}

/// The error code xAI's agent fails a prompt with at its usage limit (T3 Code's `xAiRateLimitedErrorCode`).
pub const USAGE_LIMIT_CODE: i64 = -32003;
/// ACP's "authentication required" error, answered with `authenticate` and one more try.
const AUTH_REQUIRED_CODE: i64 = -32000;
/// The notifications on which xAI's agent says a prompt ended, besides the prompt's own answer.
const XAI_SESSION_NOTIFICATIONS: &[&str] = &[
    "x.ai/session_notification",
    "_x.ai/session_notification",
    "_x.ai/session/update",
];
const XAI_PROMPT_COMPLETE: &[&str] = &[
    "x.ai/session/prompt_complete",
    "_x.ai/session/prompt_complete",
];
/// How long `authenticate` may take: a cached login that is not there can leave it unanswered (Grok 1.0.92).
const AUTH_WAIT: Duration = Duration::from_secs(15);
/// How long the CLI may take to say its version (`load_minimum`) before it counts as unreadable.
const VERSION_WAIT: Duration = Duration::from_secs(15);
/// How long a prompt's own answer is waited for once xAI says the prompt ended well: the answer decides (it can be a
/// -32003 limit), and the notice ends the turn only when no answer comes.
const XAI_ANSWER_GRACE: Duration = Duration::from_secs(2);
/// The prompt ids of xAI's background-task wakes, which are no turn of ours.
const XAI_TASK_WAKE_PREFIX: &str = "task-completed-";

#[derive(Clone)]
pub struct AcpHost(Arc<Shared>);

impl AcpHost {
    #[cfg(test)]
    pub fn new(bot: &str, runtime: &str, program: &str, spec: AcpSpec, tx: Events) -> AcpHost {
        AcpHost::on_home(bot, runtime, program, spec, tx, None)
    }

    /// `new`, with `home` for the CLI's state when its glue keeps one (the Gemini CLI's home: crate::hosts::gemini).
    pub fn on_home(
        bot: &str,
        runtime: &str,
        program: &str,
        spec: AcpSpec,
        tx: Events,
        home: Option<PathBuf>,
    ) -> AcpHost {
        let write_wait = spec.request_timeout;
        AcpHost(Arc::new(Shared {
            allocation: super::Allocation::default(),
            bot: bot.into(),
            runtime: runtime.into(),
            home,
            program: program.into(),
            spec,
            tx,
            client: Mutex::new(Arc::new(Client::new(None, write_wait))),
            child: Mutex::new(None),
            init: Mutex::new(Value::Null),
            turns: Mutex::new(HashMap::new()),
            cancelled: Mutex::new(HashSet::new()),
            reply: Mutex::new(HashMap::new()),
            boundary: Mutex::new(HashSet::new()),
            message: Mutex::new(HashMap::new()),
            done_turns: Mutex::new(HashSet::new()),
            giving_up: Mutex::new(()),
            configuring: tokio::sync::Mutex::new(()),
            loading: Mutex::new(HashMap::new()),
            prompts: Mutex::new(HashMap::new()),
        }))
    }

    /// The manifest runtime this host runs.
    pub fn runtime(&self) -> &str {
        &self.0.runtime
    }

    fn label(&self) -> &str {
        &self.0.spec.label
    }

    fn emit(&self, ev: Value) {
        let _ = self.0.tx.send(ev);
    }

    pub fn track_allocation(&self, turn: Arc<AtomicBool>) {
        self.0.allocation.track(turn);
    }

    pub fn alive(&self) -> bool {
        self.0
            .child
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(Running::alive)
    }

    /// Start the agent with `cmd` in `env` (and the manifest's `[env]` and `[acp.env]`) and say `initialize`. The
    /// process is this host's only once it has answered: one that did not is stopped and reaped, never reused.
    async fn launch(&self, cmd: Vec<String>, env: Env) -> Result<(), HostError> {
        let label = self.label().to_string();
        let mut command = super::harness_command(None, &cmd[0]);
        let mut full = env.clone();
        // `[env]` is the CLI's on every run (Cursor's file credential store), `[acp.env]` the agent's only.
        full.extend(crate::harness_tools::env_for(&self.0.runtime));
        full.extend(self.0.spec.env.iter().cloned());
        command
            .args(&cmd[1..])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .env_clear()
            .envs(&full);
        super::new_group(&mut command);
        let version = self.version(&cmd[0], &full).await;
        let mut child = command
            .spawn()
            .map_err(|e| failed(format!("could not start {label}: {e}")))?;
        self.0.allocation.mark();
        let _stderr = crate::run_diagnostics::Stderr::capture(&mut child, self.0.tx.clone(), &full);
        let stdin = child.stdin.take();
        let Some(stdout) = child.stdout.take() else {
            let (stopper, exited) = super::own(child);
            stopper.terminate(STOP_GRACE);
            let _ = exited.await;
            return Err(failed(format!("{label} has no stdout")));
        };
        let client = Arc::new(Client::new(stdin, self.0.spec.request_timeout));
        log(&format!(
            "{}[{}]: agent started pid {}",
            self.0.runtime,
            self.0.bot,
            child.id().map_or("?".into(), |p| p.to_string())
        ));
        let (stopper, status) = super::own(child);
        let (reaped_tx, exited) = tokio::sync::watch::channel(false);
        let diagnostics = self.0.tx.clone();
        let reaper = format!("{label} reaper ended");
        tokio::spawn(async move {
            let status = status
                .await
                .unwrap_or_else(|_| Err(std::io::Error::other(reaper)));
            _stderr.drained().await;
            let code = super::return_code(&status);
            let _ = diagnostics.send(json!({"kind": "error", "error": crate::run_diagnostics::process_reason(code, &_stderr.tail()), "exit_code": code, "process_exit": true}));
            let _ = reaped_tx.send(true);
        });
        let ended = Arc::new(AtomicBool::new(false));
        let retiring = Arc::new(AtomicBool::new(false));
        let host = self.clone();
        let (reader, closed, stopping) = (client.clone(), ended.clone(), retiring.clone());
        tokio::spawn(async move {
            let mut lines = acp::Reader::new(stdout);
            while let Ok(Some(line)) = lines.next().await {
                if let acp::Line::Message(msg) = line {
                    host.on_message_from(&reader, msg, stopping.load(Ordering::SeqCst))
                        .await;
                }
            }
            closed.store(true, Ordering::SeqCst);
            // Its own client only: a process started since keeps its requests.
            for prompt in reader.close() {
                host.finish(
                    &prompt.session,
                    &prompt.turn,
                    Err(json!({"message": format!("{} exited", host.label())})),
                );
            }
        });
        let mut params = json!({"protocolVersion": acp::PROTOCOL_VERSION, "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false}}});
        if !self.0.spec.initialize_meta.is_empty() {
            params["_meta"] = self
                .0
                .spec
                .initialize_meta
                .iter()
                .map(|(k, v)| (k.clone(), json!(v)))
                .collect::<serde_json::Map<_, _>>()
                .into();
        }
        match self.ask(&client, "initialize", params).await {
            Ok(init) => {
                *self.0.init.lock().unwrap() = init;
                *self.0.client.lock().unwrap() = client;
                *self.0.child.lock().unwrap() = Some(Running {
                    cmd,
                    env,
                    version,
                    stopper,
                    ended,
                    exited,
                    retiring,
                });
                Ok(())
            }
            Err(e) => {
                client.disconnect().await;
                stopper.terminate(STOP_GRACE);
                if !reaped(exited, STOP_GRACE * 2).await {
                    log(&format!(
                        "{}[{}]: {label} did not exit after a failed initialize",
                        self.0.runtime, self.0.bot
                    ));
                }
                Err(e)
            }
        }
    }

    /// The version `program` says in `env`, asked only when the manifest sets `load_minimum`; empty when unread.
    async fn version(&self, program: &str, env: &Env) -> String {
        let spec = &self.0.spec;
        if spec.load_minimum.is_empty() {
            return String::new();
        }
        let mut command = super::harness_command(None, program);
        command
            .args(&spec.version_args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .env_clear()
            .envs(env)
            .kill_on_drop(true);
        let out = tokio::time::timeout(VERSION_WAIT, command.output()).await;
        let Ok(Ok(out)) = out else {
            return String::new();
        };
        regex::Regex::new(&spec.version_pattern)
            .ok()
            .and_then(|re| {
                re.captures(&String::from_utf8_lossy(&out.stdout))
                    .map(|c| c[1].to_string())
            })
            .filter(|_| out.status.success())
            .unwrap_or_default()
    }

    /// Nothing runs until the first thread says which model, effort and environment the bot uses.
    pub fn start(&self) {}

    pub async fn stop(&self) {
        // Never beside a `configure`: its restart would start a process this stop does not see.
        let _serial = self.0.configuring.lock().await;
        self.end().await;
    }

    /// Stop the process and wait for it to be reaped, past its output closing; whether it was (or none ran).
    async fn end(&self) -> bool {
        let client = self.client();
        let exited = {
            let child = self.0.child.lock().unwrap();
            child.as_ref().map(|running| {
                // Signal the process group BEFORE closing stdin so a leader exiting on EOF still has its
                // group stopped (matching `retire`), and keep `child` populated until reaped.
                running.stopper.terminate(STOP_GRACE);
                running.exited.clone()
            })
        };
        // A write the agent is not reading holds its input until the request timeout: the stop does not wait behind
        // it, as ending the process ends that write.
        let _ = tokio::time::timeout(self.0.spec.stop_wait, client.disconnect()).await;
        let Some(exited) = exited else {
            return true;
        };
        // SIGKILL follows the grace, so the reap is due soon after it.
        if !reaped(exited, STOP_GRACE * 2).await {
            return false;
        }
        let mut child = self.0.child.lock().unwrap();
        if Arc::ptr_eq(&self.client(), &client) {
            child.take();
        }
        true
    }

    /// The process for these settings: started, or restarted when the bot's command or environment changed.
    async fn configure(&self, settings: &Settings) -> Result<(), HostError> {
        let _serial = self.0.configuring.lock().await;
        let cmd = self.0.spec.argv(
            &self.0.program,
            settings.model.as_deref(),
            settings.effort.as_deref(),
        );
        let current = self
            .0
            .child
            .lock()
            .unwrap()
            .as_ref()
            .map(|r| (r.cmd.clone(), r.env.clone()));
        let mut env = if !settings.env.is_empty() {
            settings.env.clone()
        } else {
            current
                .as_ref()
                .map(|(_, e)| e.clone())
                .unwrap_or_else(crate::env::process_environment)
        };
        // The CLI's own home and the settings it reads there, rewritten for every new or resumed thread (the Gemini
        // CLI's). What it writes into `env` belongs to the command: a change restarts the agent below.
        if let Some(home) = &self.0.home {
            let model = self.0.spec.model(settings.model.as_deref());
            super::prepare_agent(&self.0.runtime, home, &model, settings, &mut env)
                .map_err(failed)?;
        }
        // A CLI's login store can need handing to the bot user while the agent stays alive (Grok's, API-key sessions
        // included): repair before every new or resumed thread, even when the process can be reused.
        super::prepare_login_home(&self.0.runtime, &env);
        if self.alive()
            && current
                .as_ref()
                .is_some_and(|(c, e)| *c == cmd && *e == env)
        {
            return Ok(());
        }
        if current.is_some() {
            if !self.0.turns.lock().unwrap().is_empty() {
                return Err(failed(format!(
                    "cannot change the {} tool environment during a turn",
                    self.label()
                )));
            }
            // Its replacement never runs beside it: both would hold the same login store and folders.
            if !self.end().await {
                return Err(failed(format!(
                    "the previous {} did not exit",
                    self.label()
                )));
            }
        }
        self.launch(cmd, env).await
    }

    fn running(&self) -> Result<(), HostError> {
        if self.alive() {
            Ok(())
        } else {
            Err(failed(format!("{} is not running", self.label())))
        }
    }

    fn client(&self) -> Arc<Client> {
        self.0.client.lock().unwrap().clone()
    }

    async fn request(&self, method: &str, params: Value) -> Result<Value, HostError> {
        self.running()?;
        self.ask(&self.client(), method, params).await
    }

    /// `method` asked of the process whose client is `client`.
    async fn ask(&self, client: &Client, method: &str, params: Value) -> Result<Value, HostError> {
        let wait = self.0.spec.request_timeout;
        client
            .request(method, params, wait)
            .await
            .map_err(|e| self.refusal(method, e))
    }

    /// Why `method` has no result, in words.
    fn refusal(&self, method: &str, e: RequestError) -> HostError {
        match e {
            RequestError::Write(e) => self.closed(e),
            RequestError::Late => failed(format!(
                "{method} timed out after {}s",
                self.0.spec.request_timeout.as_secs()
            )),
            RequestError::Ended => failed(format!("{method}: {} exited", self.label())),
            RequestError::Refused(err) => failed(format!("{method}: {}", acp::error_text(&err))),
        }
    }

    /// Open a session with `method` (`session/new`, `session/load` or `session/resume`). When the agent says
    /// authentication is required, `authenticate` with the manifest's method and try once more, as T3 Code does.
    async fn open(&self, method: &str, params: Value) -> Result<Value, HostError> {
        self.running()?;
        let first = self.open_once(method, params.clone()).await;
        let auth_required =
            matches!(&first, Err(RequestError::Refused(e)) if e["code"] == AUTH_REQUIRED_CODE);
        let auth = self.auth_method().filter(|_| auth_required);
        let Some(auth) = auth else {
            return first.map_err(|e| self.refusal(method, e));
        };
        log(&format!(
            "{}[{}]: {method} needs authentication; authenticate with {auth}",
            self.0.runtime, self.0.bot
        ));
        // Bounded apart, the write included: a cached login that is missing can leave `authenticate` unanswered.
        let wait = self.0.spec.request_timeout.min(AUTH_WAIT);
        let client = self.client();
        let asked = client.request("authenticate", json!({"methodId": auth}), wait);
        let answer = tokio::time::timeout(wait, asked)
            .await
            .unwrap_or(Err(RequestError::Late));
        answer.map_err(|e| match e {
            RequestError::Late => failed(format!(
                "authenticate with {auth}: no answer in {}s (sign {} in again)",
                wait.as_secs(),
                self.label()
            )),
            e => {
                // A refused sign-in is no evidence the saved session is gone (continuity::missing reads the words).
                let words = self.refusal("authenticate", e).to_string();
                if crate::continuity::missing(&words) {
                    log(&format!("{}[{}]: {words}", self.0.runtime, self.0.bot));
                    failed(format!(
                        "authenticate with {auth} was refused (sign {} in again)",
                        self.label()
                    ))
                } else {
                    failed(words)
                }
            }
        })?;
        self.open_once(method, params)
            .await
            .map_err(|e| self.refusal(method, e))
    }

    /// The `authenticate` method for the environment the running process got (`[acp.env]` over the turn's). Asked
    /// for whether or not the agent lists it: Grok 1.0.92 lists only its interactive sign-in and takes `xai.api_key`.
    fn auth_method(&self) -> Option<String> {
        let mut env = self.0.child.lock().unwrap().as_ref()?.env.clone();
        env.extend(self.0.spec.env.iter().cloned());
        self.0.spec.auth_method_for(&env).map(String::from)
    }

    /// One try at opening a session. A `session/load` with `load_idle` is opened once its replay has been quiet for
    /// that long, though the agent has not answered yet (T3 Code's replay-idle readiness: Grok's `session/load` can
    /// stay unanswered after its replay ends); its answer, should it come, is dropped. Without a replay it waits for
    /// the answer, up to the request timeout either way.
    async fn open_once(&self, method: &str, params: Value) -> Result<Value, RequestError> {
        let client = self.client();
        let wait = self.0.spec.request_timeout;
        let idle = self.0.spec.load_idle.filter(|_| method == "session/load");
        let Some(idle) = idle else {
            return client.request(method, params, wait).await;
        };
        let sid = text_of(&params["sessionId"]);
        let activity = Arc::new(tokio::sync::Notify::new());
        self.0
            .loading
            .lock()
            .unwrap()
            .insert(sid.clone(), activity.clone());
        let quiet = async {
            activity.notified().await;
            while tokio::time::timeout(idle, activity.notified())
                .await
                .is_ok()
            {}
        };
        let got = tokio::select! {
            // The answer first: a refusal ready with the quiet deadline is still a refusal.
            biased;
            got = client.request(method, params, wait) => got,
            () = quiet => {
                log(&format!(
                    "{}[{}]: session/load replay quiet for {}s; the session is open",
                    self.0.runtime,
                    self.0.bot,
                    idle.as_secs()
                ));
                Ok(json!({}))
            }
        };
        let mut loading = self.0.loading.lock().unwrap();
        if loading.get(&sid).is_some_and(|a| Arc::ptr_eq(a, &activity)) {
            loading.remove(&sid);
        }
        got
    }

    /// With `session_model`, the bot's model and effort on session `sid`, unless `opened` (what opening it answered)
    /// says the session has them already.
    async fn choose_model(
        &self,
        sid: &str,
        opened: &Value,
        settings: &Settings,
    ) -> Result<(), HostError> {
        if !self.0.spec.session_model {
            return Ok(());
        }
        let model = settings
            .model
            .as_deref()
            .map(str::trim)
            .filter(|m| !m.is_empty())
            .unwrap_or(&self.0.spec.default_model)
            .to_string();
        let effort = self.0.spec.effort(settings.effort.as_deref());
        let models = &opened["models"];
        let current = models["currentModelId"].as_str().map(str::trim);
        let current_effort = models["availableModels"]
            .as_array()
            .and_then(|all| {
                all.iter()
                    .find(|m| m["modelId"].as_str().map(str::trim) == current)
            })
            .and_then(|m| m["_meta"]["reasoningEffort"].as_str());
        if current == Some(model.as_str())
            && (effort.is_empty() || current_effort == Some(effort.as_str()))
        {
            return Ok(());
        }
        let mut params = json!({"sessionId": sid, "modelId": model});
        if !effort.is_empty() {
            params["_meta"] = json!({"reasoningEffort": effort});
        }
        self.request("session/set_model", params).await.map(|_| ())
    }

    /// The agent's input closed, or a write to it failed or timed out.
    fn closed(&self, e: Option<std::io::Error>) -> HostError {
        match e {
            None => failed(format!("{} stdin closed", self.label())),
            Some(e) => failed(format!("{} stdin closed: {e}", self.label())),
        }
    }

    /// Whether a tool's permission asked for on session `params.sessionId` is given. Never during a turn told to
    /// stop: ACP has the client answer `cancelled` once it sends `session/cancel`.
    fn gives(&self, params: &Value) -> acp::Permission {
        let turn = self
            .0
            .turns
            .lock()
            .unwrap()
            .get(&text_of(&params["sessionId"]))
            .cloned();
        let cancelled = turn
            .as_ref()
            .is_some_and(|t| self.0.cancelled.lock().unwrap().contains(t));
        let give = !cancelled
            && match self.0.spec.permission {
                Permissions::Allow => true,
                Permissions::Refuse => false,
                Permissions::Turn => turn.is_some(),
            };
        if give {
            acp::Permission::Give
        } else {
            acp::Permission::Refuse
        }
    }

    /// One message from the process whose client is `client`.
    #[cfg(test)]
    async fn on_message<W: tokio::io::AsyncWrite + Unpin>(
        &self,
        client: &acp::Client<W, Prompt>,
        msg: Value,
    ) {
        self.on_message_from(client, msg, false).await
    }

    /// One message from the process whose client is `client`. One being stopped (`retiring`) is given no permission,
    /// and its updates reach no turn: a replacement may already run that session's next one.
    async fn on_message_from<W: tokio::io::AsyncWrite + Unpin>(
        &self,
        client: &acp::Client<W, Prompt>,
        msg: Value,
        retiring: bool,
    ) {
        match acp::classify(&msg) {
            Message::Response { id, reply } => {
                if let Some((prompt, reply)) = client.resolve(&id, reply) {
                    self.finish(&prompt.session, &prompt.turn, reply);
                }
            }
            // The agent asks its ACP client something.
            Message::Request { id, method, params } => {
                let give = if retiring {
                    acp::Permission::Refuse
                } else {
                    self.gives(&params)
                };
                let reply = acp::answer(id, &method, &params, give);
                let _ = client.write(&reply).await;
            }
            Message::Notification { .. } if retiring => {}
            Message::Notification { method, params } => {
                let p = Some(params).filter(|p| p.is_object()).unwrap_or(json!({}));
                self.on_notification(&method, &p);
            }
        }
    }

    fn on_notification(&self, method: &str, p: &Value) {
        if XAI_SESSION_NOTIFICATIONS.contains(&method) {
            // xAI's own end of a turn, a backup for the prompt's answer (T3 Code's xaiAcpExtension). Only one that
            // names its prompt: one without could be a background task's, and those wakes have ids of their own.
            let u = &p["update"];
            let prompt = first_text(&[&u["prompt_id"], &u["promptId"]]);
            if u["sessionUpdate"] == "turn_completed"
                && !prompt.is_empty()
                && !prompt.starts_with(XAI_TASK_WAKE_PREFIX)
            {
                self.xai_turn_completed(
                    &text_of(&p["sessionId"]),
                    Some(&prompt),
                    &first_text(&[&u["stop_reason"], &u["stopReason"]]),
                    &u["agent_result"],
                );
            }
            return;
        }
        if XAI_PROMPT_COMPLETE.contains(&method) {
            let prompt = first_text(&[&p["promptId"]]);
            self.xai_turn_completed(
                &text_of(&p["sessionId"]),
                Some(prompt.as_str()).filter(|p| !p.is_empty()),
                &first_text(&[&p["stopReason"]]),
                &p["agentResult"],
            );
            return;
        }
        if method != "session/update" {
            return; // other vendor announcements (`_x.ai/*`) are informational
        }
        let sid = text_of(&p["sessionId"]);
        if let Some(replay) = self.0.loading.lock().unwrap().get(&sid) {
            replay.notify_one();
        }
        // A replayed update (Grok marks them) is history, even one that comes late, after a turn has started.
        if p["_meta"]["isReplay"] == true {
            return;
        }
        let Some(turn) = self.0.turns.lock().unwrap().get(&sid).cloned() else {
            return;
        };
        let u = &p["update"];
        let text = if u["content"].is_object() {
            u["content"]
                .get("text")
                .filter(|t| truthy(Some(t)))
                .cloned()
        } else {
            None
        };
        let (s, t) = (Some(sid.as_str()), Some(turn.as_str()));
        match (u["sessionUpdate"].as_str().unwrap_or_default(), text) {
            ("agent_message_chunk", Some(text)) => {
                // Under the reply lock, which `finish` takes after marking the turn done: a chunk for a turn that has
                // ended (xAI's grace timer) is dropped, and one that comes first is in the reply and emitted before
                // the turn's end.
                let mut reply = self.0.reply.lock().unwrap();
                if self.0.done_turns.lock().unwrap().contains(&turn) {
                    return;
                }
                let piece = {
                    let r = reply.entry(turn.clone()).or_default();
                    if self.0.boundary.lock().unwrap().remove(&turn) {
                        r.clear();
                    }
                    // A chunk names its message: one of another message than the chunk before it starts a new one.
                    let id = u["messageId"].as_str().filter(|i| !i.is_empty());
                    let new_message = id.is_some_and(|id| {
                        self.0
                            .message
                            .lock()
                            .unwrap()
                            .insert(turn.clone(), id.into())
                            .is_some_and(|last| last != id)
                    });
                    super::add_piece(r, new_message, &text_of(&text))
                };
                self.emit(event(
                    "delta",
                    s,
                    t,
                    json!({"text": piece, "delta_kind": "text"}),
                ));
                drop(reply);
            }
            ("tool_call", _) => {
                // A new tool call separates progress from the answer that follows; the call is reported by its
                // kind (read, execute, ...), never its title or input.
                self.0.boundary.lock().unwrap().insert(turn.clone());
                let kind = u
                    .get("kind")
                    .filter(|k| truthy(Some(k)))
                    .map(text_of)
                    .unwrap_or_else(|| "tool".into());
                self.emit(event("tool", s, t, json!({"tool": kind, "status": "started", "item_id": u.get("toolCallId").cloned().unwrap_or(Value::Null)})));
            }
            ("agent_thought_chunk", Some(text)) => {
                self.emit(event(
                    "delta",
                    s,
                    t,
                    json!({"text": text, "delta_kind": "thought"}),
                ));
            }
            _ => {}
        }
    }

    /// xAI says the prompt `prompt` (our turn id; None: the session's one, as T3 Code matches it) on session `sid` ended
    /// with `stop`. A limit or an error ends the turn at once; any other end waits `XAI_ANSWER_GRACE` for the prompt's
    /// own answer, which decides when it comes (it can still be a -32003 limit), and ends the turn when none does.
    fn xai_turn_completed(
        &self,
        sid: &str,
        prompt: Option<&str>,
        stop: &str,
        agent_result: &Value,
    ) {
        let Some(turn) = self.0.turns.lock().unwrap().get(sid).cloned() else {
            return;
        };
        if prompt.is_some_and(|p| p != turn) {
            return;
        }
        let why = agent_result.as_str().map(str::trim).unwrap_or_default();
        let reply = match stop {
            "error" if !why.is_empty() => Err(json!({"code": -32603, "message": why})),
            "rate_limit" | "error" | "cancelled" | "end_turn" | "max_tokens"
            | "max_turn_requests" | "refusal" => Ok(json!({"stopReason": stop})),
            _ => Ok(json!({"stopReason": "end_turn"})),
        };
        if matches!(stop, "rate_limit" | "error") {
            self.finish(sid, &turn, reply);
            return;
        }
        let (host, sid) = (self.clone(), sid.to_string());
        tokio::spawn(async move {
            tokio::time::sleep(XAI_ANSWER_GRACE).await;
            host.finish(&sid, &turn, reply);
        });
    }

    /// End `turn` on session `sid` by `reply`; false when it had already ended.
    fn finish(&self, sid: &str, turn: &str, reply: Reply) -> bool {
        if !self.0.done_turns.lock().unwrap().insert(turn.into()) {
            return false;
        }
        self.finish_claimed(sid, turn, reply);
        true
    }

    /// `finish` for a turn this caller has just marked done itself (`done_turns`).
    fn finish_claimed(&self, sid: &str, turn: &str, reply: Reply) {
        // Ended another way than by its answer: nothing waits for that answer any more.
        if let Some((client, id)) = self.0.prompts.lock().unwrap().remove(turn) {
            client.forget(id);
        }
        // A prompt stopped at its usage limit fails as a limit, like xAI's own -32003 answer.
        let reply = match reply {
            Ok(r) if r["stopReason"] == "rate_limit" => Err(json!({
                "code": USAGE_LIMIT_CODE,
                "message": format!("{} reached its usage limit (stopReason rate_limit)", self.label()),
            })),
            r => r,
        };
        self.end_turn(sid, turn);
        let text = self
            .0
            .reply
            .lock()
            .unwrap()
            .remove(turn)
            .unwrap_or_default();
        self.0.boundary.lock().unwrap().remove(turn);
        self.0.message.lock().unwrap().remove(turn);
        let (s, t) = (Some(sid), Some(turn));
        let result = match reply {
            Err(err) => {
                let msg = acp::error_text(&err);
                // The agent's own code first (hosts::failure): its message may say nothing of a limit.
                let code = err["code"].as_i64();
                let class = match code.filter(|c| self.0.spec.limit_codes.contains(c)) {
                    Some(c) => super::failure::Failure {
                        class: super::failure::USAGE_LIMIT,
                        code: Some(format!("agent_{c}")),
                        retryable: Some(true),
                        ..Default::default()
                    },
                    None => super::failure::from_text(&self.0.runtime, &msg),
                };
                let mut fields = class.fields();
                fields["error"] = json!(msg);
                fields["limit"] =
                    json!((class.is_limit() || is_limit(&msg)) && class.retryable != Some(false));
                self.emit(event("turn_failed", s, t, fields));
                return;
            }
            Ok(result) => result,
        };
        self.tokens(s, t, &result);
        let stop = result
            .get("stopReason")
            .filter(|v| truthy(Some(v)))
            .map(text_of)
            .unwrap_or_else(|| "end_turn".into());
        if !text.is_empty() && stop != "cancelled" {
            self.emit(event("message", s, t, json!({"text": text, "final": true})));
        }
        if stop == "refusal" || stop == "error" {
            self.emit(event(
                "turn_failed",
                s,
                t,
                json!({"error": format!("stopReason {stop}"), "limit": false}),
            ));
        } else {
            let status = if stop == "cancelled" {
                "interrupted"
            } else {
                "completed"
            };
            self.emit(event(
                "turn_completed",
                s,
                t,
                json!({"status": status, "stop_reason": stop}),
            ));
        }
        self.emit(event("status", s, None, json!({"state": "idle"})));
    }

    /// The turn's `tokens` event from its `session/prompt` answer's `usage`, as `[acp] usage` reads it. A turn that
    /// spent nothing sends none.
    fn tokens(&self, s: Option<&str>, t: Option<&str>, result: &Value) {
        let Some((input, cached, written, output)) = counts(self.0.spec.usage, result) else {
            return;
        };
        self.emit(event(
            "tokens",
            s,
            t,
            json!({"input": input, "output": output, "total": input + output,
                   "usage": {"input": input, "cached": cached, "cache_write": written, "output": output}}),
        ));
    }

    /// Session `sid` no longer runs `turn`; a turn started on it since keeps its place.
    fn end_turn(&self, sid: &str, turn: &str) {
        let mut turns = self.0.turns.lock().unwrap();
        if turns.get(sid).is_some_and(|t| t == turn) {
            turns.remove(sid);
        }
        drop(turns);
        self.0.cancelled.lock().unwrap().remove(turn);
    }

    fn servers(&self, settings: &Settings) -> Value {
        match self.0.spec.mcp_servers {
            McpServers::Acp => json!(crate::mcp::acp_config(&settings.mcp_servers, &settings.env)),
            McpServers::None => json!([]),
        }
    }

    pub async fn start_thread(&self, bot: &str, settings: &Settings) -> Result<String, HostError> {
        self.configure(settings).await?;
        let params = acp::new_session(&settings.cwd, self.servers(settings));
        let res = self.open("session/new", params).await?;
        let Some(sid) = res["sessionId"].as_str().filter(|s| !s.is_empty()) else {
            return Err(failed(format!(
                "session/new for {bot} returned no session id"
            )));
        };
        self.choose_model(sid, &res, settings).await?;
        Ok(sid.into())
    }

    /// The method that opens a saved conversation on the running agent.
    fn resume_method(&self) -> Result<&'static str, HostError> {
        match self.0.spec.resume {
            Reopen::Load => Ok("session/load"),
            Reopen::Resume => Ok("session/resume"),
            Reopen::Auto => {
                let init = self.0.init.lock().unwrap();
                // T3 Code prefers session/load; acp::resume_method's order (resume first) stays Antigravity's.
                if init["agentCapabilities"]["loadSession"] == true {
                    return Ok("session/load");
                }
                acp::resume_method(&init).ok_or_else(|| {
                    failed(format!(
                        "{} cannot open a saved conversation (no session/resume or session/load)",
                        self.label()
                    ))
                })
            }
        }
    }

    pub async fn resume_thread(
        &self,
        thread_id: &str,
        settings: &Settings,
    ) -> Result<String, HostError> {
        self.configure(settings).await?;
        let method = self.resume_method()?;
        if method == "session/load" {
            self.loads_history_first()?;
        }
        let params = acp::open_session(thread_id, &settings.cwd, self.servers(settings));
        let res = self.open(method, params).await?;
        // The saved session opened: a refused model is not a missing session (continuity::missing reads the words).
        if let Err(e) = self.choose_model(thread_id, &res, settings).await {
            let words = e.to_string();
            log(&format!("{}[{}]: {words}", self.0.runtime, self.0.bot));
            return Err(failed(if crate::continuity::missing(&words) {
                format!(
                    "the saved session opened, but {} refused its model (session/set_model)",
                    self.label()
                )
            } else {
                format!("the saved session opened, but {words}")
            }));
        }
        Ok(thread_id.into())
    }

    /// Err unless the running agent is at `load_minimum` or newer (or the manifest sets none). The words name no
    /// missing session (continuity::missing): the conversation is kept for a CLI that can load it.
    fn loads_history_first(&self) -> Result<(), HostError> {
        let minimum = &self.0.spec.load_minimum;
        if minimum.is_empty() {
            return Ok(());
        }
        let version = self
            .0
            .child
            .lock()
            .unwrap()
            .as_ref()
            .map(|r| r.version.clone())
            .unwrap_or_default();
        if !version.is_empty()
            && crate::harness_tools::version_key(&version)
                >= crate::harness_tools::version_key(minimum)
        {
            return Ok(());
        }
        let installed = if version.is_empty() {
            "whose version could not be read".to_string()
        } else {
            version
        };
        Err(failed(format!(
            "{} {installed} can send a saved conversation's history after reopening it, into the next reply: update \
             it to {minimum} or newer to continue this conversation",
            self.label()
        )))
    }

    pub async fn start_turn(&self, thread_id: &str, text: &str) -> Result<String, HostError> {
        let turn = uuid::Uuid::new_v4().to_string();
        {
            // One turn per session: a second would take the first's updates, and its end would drop the first's.
            let mut turns = self.0.turns.lock().unwrap();
            if turns.contains_key(thread_id) {
                return Err(failed(format!(
                    "{} already has a turn running on this thread",
                    self.label()
                )));
            }
            turns.insert(thread_id.into(), turn.clone());
        }
        self.0
            .reply
            .lock()
            .unwrap()
            .insert(turn.clone(), String::new());
        let slot = acp::Slot::Hold(Prompt {
            session: thread_id.into(),
            turn: turn.clone(),
        });
        // The turn's id names the prompt, so xAI's own end of it (`turn_completed`) is matched to this turn.
        let mut prompt = acp::prompt(thread_id, text);
        prompt["_meta"] = json!({"promptId": turn, "requestId": turn});
        let client = self.client();
        let sent = match self.running() {
            Ok(()) => client
                .send("session/prompt", prompt, slot)
                .await
                .map_err(|e| match e {
                    RequestError::Write(e) => self.closed(e),
                    _ => failed(format!("{} exited", self.label())),
                }),
            Err(e) => Err(e),
        };
        let id = match sent {
            Ok(id) => id,
            Err(e) => {
                // No turn runs: the thread is free for the next one, or for a new environment.
                self.end_turn(thread_id, &turn);
                self.0.reply.lock().unwrap().remove(&turn);
                return Err(e);
            }
        };
        // The turn may have ended already, by its answer or by xAI's notice: then nothing waits for the answer.
        let mut prompts = self.0.prompts.lock().unwrap();
        if self.0.done_turns.lock().unwrap().contains(&turn) {
            client.forget(id);
        } else {
            prompts.insert(turn.clone(), (client, id));
        }
        drop(prompts);
        Ok(turn)
    }

    /// T3 Code's cancel timeout: when `turn` has not ended `cancel_timeout` from now, it ends as interrupted and the
    /// process that kept it is stopped with its process group. One process serves all the bot's threads, so a turn it
    /// never ends would refuse that thread's next turn and every restart; the next thread starts a new process and
    /// opens the bot's saved sessions again.
    fn give_up_on(&self, thread_id: &str, turn: String) {
        let (host, sid, client) = (self.clone(), thread_id.to_string(), self.client());
        let Some(retiring) = self
            .0
            .child
            .lock()
            .unwrap()
            .as_ref()
            .map(|r| r.retiring.clone())
        else {
            return;
        };
        tokio::spawn(async move {
            tokio::time::sleep(host.0.spec.cancel_timeout).await;
            #[cfg(test)]
            let gate = tests::GIVE_UP_GATE.with(|g| g.borrow().clone());
            #[cfg(test)]
            if let Some(gate) = &gate {
                let (go, wait) = tokio::sync::oneshot::channel();
                let _ = gate.send((sid.clone(), Some(go)));
                let _ = wait.await;
            }
            // Marked before the turn ends: from then on the process is given no permission and takes no turn. The
            // timers of the process's other threads take this step one at a time, and one whose turn had already ended
            // unmarks only a mark it made itself, never one another thread's stop set.
            // The turn is claimed (`done_turns`) before the process is marked, in one step under the lock: a turn
            // that ended another way first (its answer, an exit) is never claimed, so its process is never marked.
            // Once claimed, nothing else ends it, and the mark stays.
            let ended = {
                let _one_at_a_time = host.0.giving_up.lock().unwrap();
                #[cfg(test)]
                tests::BEFORE_CLAIM.with(|hook| {
                    if let Some(hook) = hook.borrow().as_ref() {
                        hook(&host, &sid, &turn);
                    }
                });
                let claimed = host.0.done_turns.lock().unwrap().insert(turn.clone());
                if claimed {
                    retiring.store(true, Ordering::SeqCst);
                    #[cfg(test)]
                    tests::RETIRE_MARKS.with(|marks| marks.set(marks.get() + 1));
                    host.finish_claimed(&sid, &turn, Ok(json!({"stopReason": "cancelled"})));
                }
                claimed
            };
            #[cfg(test)]
            if let Some(gate) = &gate {
                let _ = gate.send((sid.clone(), None));
            }
            if !ended {
                return;
            }
            log(&format!(
                "{}[{}]: {} did not end a cancelled turn in {}s; stopping it",
                host.0.runtime,
                host.0.bot,
                host.label(),
                host.0.spec.cancel_timeout.as_secs()
            ));
            #[cfg(test)]
            if let Some(hold) = tests::HOLD_RETIRE.with(|h| h.borrow().clone()) {
                hold.notified().await;
            }
            host.retire(&client).await;
        });
    }

    /// Stop the process whose client is `client`, if it is still this host's; a process started since is left alone.
    /// It stays in `child` until reaped, so `end` (a stop, or `configure`'s restart) waits for the same exit.
    async fn retire(&self, client: &Arc<Client>) {
        let ours = |host: &AcpHost| Arc::ptr_eq(&host.client(), client);
        let exited = match self.0.child.lock().unwrap().as_ref() {
            Some(running) if ours(self) => running.exited.clone(),
            _ => return,
        };
        // The group is signalled first: a leader that exited on its closed input before the stop was asked would be
        // reaped with no group stop, and what it started (tool commands, MCP servers) would outlive it.
        if let Some(running) = self.0.child.lock().unwrap().as_ref().filter(|_| ours(self)) {
            running.stopper.terminate(STOP_GRACE);
        }
        let _ = tokio::time::timeout(self.0.spec.stop_wait, client.disconnect()).await;
        if !reaped(exited, STOP_GRACE * 2).await {
            log(&format!(
                "{}[{}]: {} did not exit after it was stopped",
                self.0.runtime,
                self.0.bot,
                self.label()
            ));
            return;
        }
        let mut child = self.0.child.lock().unwrap();
        if ours(self) {
            child.take();
        }
    }

    /// Whether a message can go into a running turn: the manifest names the agent's method for it.
    pub fn can_steer(&self) -> bool {
        !self.0.spec.steer_method.is_empty()
    }

    /// `text` into turn `turn_id` running on `thread_id`, with the manifest's `steer_method` (Grok's `_x.ai/interject`,
    /// as T3 Code steers it: the running tool finishes and the model reads the message at its next step). Queued is
    /// delivered. Refused, so the runner gives it the next turn, when that turn is not running or the agent did not
    /// queue it.
    pub async fn steer(&self, thread_id: &str, turn_id: &str, text: &str) -> Result<(), HostError> {
        let method = self.0.spec.steer_method.clone();
        if method.is_empty() {
            return Err(failed(format!(
                "{} cannot steer a running turn",
                self.label()
            )));
        }
        let running = self
            .0
            .turns
            .lock()
            .unwrap()
            .get(thread_id)
            .is_some_and(|t| t == turn_id)
            && !self.0.cancelled.lock().unwrap().contains(turn_id);
        if !running {
            return Err(HostError::SteerRefused(format!(
                "the {} turn has ended",
                self.label()
            )));
        }
        self.running()?;
        let wait = self.0.spec.request_timeout;
        let params = json!({"sessionId": thread_id, "text": text});
        match self.client().request(&method, params, wait).await {
            // Grok 1.0.92 answers {"result": {"status": "queued"}} inside the JSON-RPC result (T3 Code's schema).
            Ok(r) if r["result"]["status"] == "queued" => Ok(()),
            Ok(r) => Err(HostError::SteerRefused(format!(
                "{} did not queue the message ({method}: {r})",
                self.label()
            ))),
            Err(RequestError::Refused(err)) => Err(HostError::SteerRefused(format!(
                "{method}: {}",
                acp::error_text(&err)
            ))),
            Err(e) => Err(self.refusal(&method, e)),
        }
    }

    /// The turn running on `thread_id` now.
    pub fn active_turn(&self, thread_id: &str) -> Option<String> {
        self.0.turns.lock().unwrap().get(thread_id).cloned()
    }

    /// `session/cancel`, given up after the cancel wait when the agent is not reading its input. The turn counts as
    /// cancelled from before the notification goes, so no permission it asks for afterwards is given. One the agent
    /// has not ended within the cancel timeout is ended as interrupted, and the process is stopped (`give_up_on`).
    pub async fn interrupt(&self, thread_id: &str) -> Result<(), HostError> {
        self.running()?;
        let turn = self.0.turns.lock().unwrap().get(thread_id).cloned();
        if let Some(turn) = turn {
            self.0.cancelled.lock().unwrap().insert(turn.clone());
            self.give_up_on(thread_id, turn);
        }
        let by = tokio::time::Instant::now() + self.0.spec.cancel_wait();
        if self.client().cancel_by(thread_id, by).await {
            Ok(())
        } else {
            Err(failed(format!(
                "{} did not take session/cancel",
                self.label()
            )))
        }
    }
}

/// The first of `values` that is a non-empty string, trimmed; empty when none is.
fn first_text(values: &[&Value]) -> String {
    values
        .iter()
        .filter_map(|v| v.as_str().map(str::trim))
        .find(|v| !v.is_empty())
        .unwrap_or_default()
        .to_string()
}

/// A `session/prompt` answer's token counts, as `[acp] usage` reads them: input (cache reads and writes included),
/// cache reads, cache writes and output. None when it is not read, or nothing was spent.
fn counts(usage: Usage, result: &Value) -> Option<(i64, i64, i64, i64)> {
    let u = &result["usage"];
    let n = |k: &str| crate::execute::count(&u[k]);
    let (input, cached, written, output) = match usage {
        Usage::None => return None,
        Usage::Acp => {
            let (read, written) = (n("cachedReadTokens"), n("cachedWriteTokens"));
            (
                n("inputTokens") + read + written,
                read,
                written,
                n("outputTokens"),
            )
        }
        // A Gemini CLI from before ACP's `usage` (0.60) sends only its quota counts, cache reads not split out.
        Usage::InputHoldsCache if u.is_null() => {
            let q = &result["_meta"]["quota"]["token_count"];
            let m = |k: &str| crate::execute::count(&q[k]);
            (m("input_tokens"), 0, 0, m("output_tokens"))
        }
        Usage::InputHoldsCache => (
            n("inputTokens"),
            n("cachedReadTokens"),
            0,
            n("outputTokens"),
        ),
    };
    (input + output > 0).then_some((input, cached, written, output))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::OpenOptionsExt;
    use tokio::sync::mpsc;

    thread_local! {
        /// Set by a test: the cancel timeout's stop waits for it after the turn has ended, before the process stops.
        pub(super) static HOLD_RETIRE: std::cell::RefCell<Option<Arc<tokio::sync::Notify>>> =
            const { std::cell::RefCell::new(None) };
        /// Set by a test: each cancel timer, once due, sends its thread and waits for the go before it marks and ends
        /// the turn, then sends its thread again (with no go) once it has.
        pub(super) static GIVE_UP_GATE: std::cell::RefCell<Option<GiveUpGate>> =
            const { std::cell::RefCell::new(None) };
        /// Set by a test: called by a due cancel timer inside its lock, just before it claims the turn.
        pub(super) static BEFORE_CLAIM: std::cell::RefCell<Option<Box<dyn Fn(&AcpHost, &str, &str)>>> =
            const { std::cell::RefCell::new(None) };
        /// How many times a cancel timer marked its process retiring.
        pub(super) static RETIRE_MARKS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    }

    pub(super) type GiveUpGate =
        mpsc::UnboundedSender<(String, Option<tokio::sync::oneshot::Sender<()>>)>;

    /// AcpHostLifecycle's recorded runs (formal/AcpHostLifecycle.tla).
    mod fv_trace;

    /// The shipped Grok manifest's `[acp]`.
    fn grok() -> AcpSpec {
        crate::harness_tools::acp_spec("grok").expect("grok.toml runs on the generic ACP host")
    }

    fn spec(text: &str) -> Result<AcpSpec, String> {
        let raw: toml::Value = toml::from_str(text).unwrap();
        AcpSpec::parse(&raw, "acme", "acme.toml (acme)")
    }

    #[test]
    fn grok_launches_as_t3_code_launches_it() {
        let g = grok();
        // One command line for every model and effort: those are set on the session, so neither restarts Grok.
        for (model, effort) in [
            (None, Some("XHigh")),
            (Some("grok-5"), Some("max")),
            (Some("  "), None),
        ] {
            assert_eq!(
                g.argv("grok", model, effort).join(" "),
                "grok agent --always-approve --no-leader stdio"
            );
        }
        assert!(g.session_model);
        assert_eq!(
            (g.default_model.as_str(), g.default_effort.as_str()),
            ("grok-4.6", "high")
        );
        for effort in ["low", "medium", "high", "xhigh"] {
            assert_eq!(g.effort(Some(effort)), effort);
        }
        assert_eq!(g.effort(Some("max")), "high");
        assert_eq!(
            g.initialize_meta,
            [("clientType".to_string(), "extension".to_string())]
        );
        // Authenticate as T3 Code does: the cached login, or xAI's API key once XAI_API_KEY is set.
        assert_eq!(
            g.api_key_env,
            ["XAI_API_KEY"],
            "the manifest's auth.api_key_env"
        );
        assert_eq!(g.auth_method_for(&Env::new()), Some("cached_token"));
        let keyed = Env::from([("XAI_API_KEY".to_string(), "synthetic".to_string())]);
        assert_eq!(g.auth_method_for(&keyed), Some("xai.api_key"));
        let blank = Env::from([("XAI_API_KEY".to_string(), " ".to_string())]);
        assert_eq!(g.auth_method_for(&blank), Some("cached_token"));
        assert_eq!(g.load_idle, Some(Duration::from_secs(2)));
        assert_eq!(g.steer_method, "_x.ai/interject");
        assert_eq!(g.label, "grok agent");
        assert_eq!(
            g.resume,
            Reopen::Load,
            "Grok opens a saved session with session/load"
        );
        assert_eq!(
            g.permission,
            Permissions::Allow,
            "grok runs with --always-approve"
        );
        assert_eq!(g.mcp_servers, McpServers::Acp);
        assert_eq!(
            g.request_timeout,
            Duration::from_secs(90),
            "T3 Code's startup request timeout"
        );
        assert_eq!(
            g.cancel_timeout,
            Duration::from_secs(15),
            "T3 Code's cancel timeout"
        );
        assert_eq!(g.stop_wait, Duration::from_secs(5));
        assert_eq!(
            g.cancel_wait, None,
            "the keeper's interrupt wait, as before"
        );
        // The operator's own MCP servers from other tools' files and the xAI account stay off.
        assert_eq!(
            g.env,
            [
                ("GROK_CLAUDE_MCPS_ENABLED", "false"),
                ("GROK_CURSOR_MCPS_ENABLED", "false"),
                ("GROK_MANAGED_MCPS_ENABLED", "false"),
            ]
            .map(|(k, v)| (k.to_string(), v.to_string()))
        );
    }

    #[test]
    fn the_gemini_cli_and_cursors_agent_keep_their_command_lines_on_the_generic_host() {
        let gemini =
            crate::harness_tools::acp_spec("gemini").expect("gemini-cli.toml is an ACP CLI");
        assert_eq!(
            gemini.argv("gemini", None, Some("low")).join(" "),
            "gemini --acp --model gemini-3.8-flash --approval-mode yolo --skip-trust",
            "the effort is the settings file's thinking level, not a flag (hosts::gemini)"
        );
        assert_eq!(
            gemini.argv("gemini", Some("gemini-4-pro"), None)[1..4],
            ["--acp", "--model", "gemini-4-pro"],
            "a model not listed passes through"
        );
        assert_eq!(gemini.model_names(), ["gemini-3.8-flash"]);
        assert_eq!(
            (
                gemini.label.as_str(),
                gemini.resume,
                gemini.permission,
                gemini.mcp_servers,
                gemini.usage
            ),
            (
                "gemini agent",
                Reopen::Load,
                Permissions::Turn,
                McpServers::Acp,
                Usage::InputHoldsCache
            )
        );
        assert_eq!(
            (gemini.load_minimum.as_str(), &gemini.version_args[..]),
            ("0.68.0", &["--version".to_string()][..]),
            "a saved session loads only where Gemini sends its history before the answer"
        );
        assert!(gemini.env.is_empty());

        let cursor =
            crate::harness_tools::acp_spec("cursor").expect("cursor-agent.toml is an ACP CLI");
        for model in [None, Some(""), Some("cursor-auto")] {
            assert_eq!(
                cursor.argv("cursor-agent", model, Some("high")).join(" "),
                "cursor-agent --model auto --force --trust acp",
                "Tico's cursor-auto is the CLI's auto: {model:?}"
            );
        }
        assert_eq!(
            cursor.argv("cursor-agent", Some("gpt-5.5"), None)[1..3],
            ["--model", "gpt-5.5"]
        );
        assert_eq!(cursor.model_names(), ["cursor-auto"]);
        assert_eq!(
            crate::hosts::models("cursor", None, ""),
            ["cursor-auto"],
            "model_list = \"host\" reads [acp.models]"
        );
        assert_eq!(
            crate::hosts::models("gemini", None, ""),
            ["gemini-3.8-flash"]
        );
        assert_eq!(
            (
                cursor.label.as_str(),
                cursor.resume,
                cursor.permission,
                cursor.mcp_servers,
                cursor.usage
            ),
            (
                "cursor agent",
                Reopen::Load,
                Permissions::Turn,
                McpServers::None,
                Usage::None
            ),
            "no MCP servers: cursor-agent reads only its own mcp.json files"
        );
        // Its file credential store reaches the agent through the manifest's [env], with its logins'.
        assert_eq!(
            crate::harness_tools::env_for("cursor"),
            [
                ("AGENT_CLI_CREDENTIAL_STORE".to_string(), "file".to_string()),
                ("NO_OPEN_BROWSER".to_string(), "1".to_string())
            ]
        );
    }

    #[test]
    fn copilot_runs_from_its_acp_registry_entry_on_the_generic_host() {
        // The ACP registry's github-copilot-cli entry runs `@github/copilot --acp`; Tico adds the model, keeps the CLI
        // from updating itself (the runner updates it), and turns off GitHub's built-in MCP servers and account history
        // sync, so a bot gets only what it is given.
        let copilot =
            crate::harness_tools::acp_spec("copilot").expect("copilot.toml is an ACP CLI");
        for model in [None, Some(""), Some("copilot-auto")] {
            assert_eq!(
                copilot.argv("copilot", model, Some("high")).join(" "),
                "copilot --acp --model auto --no-auto-update --disable-builtin-mcps --sync-session=off",
                "Tico's copilot-auto is the CLI's auto: {model:?}"
            );
        }
        assert_eq!(
            copilot.argv("copilot", Some("claude-sonnet-5"), None)[1..4],
            ["--acp", "--model", "claude-sonnet-5"],
            "a model not listed passes through"
        );
        assert_eq!(crate::hosts::models("copilot", None, ""), ["copilot-auto"]);
        assert_eq!(
            (
                copilot.label.as_str(),
                copilot.resume,
                copilot.permission,
                copilot.mcp_servers,
                copilot.usage
            ),
            (
                "copilot agent",
                Reopen::Load,
                Permissions::Turn,
                McpServers::Acp,
                Usage::None
            )
        );
        // No self-update, and its shell commands never import the runner user's login-shell exports.
        assert_eq!(
            copilot.env,
            [
                ("COPILOT_AUTO_UPDATE".to_string(), "false".to_string()),
                (
                    "COPILOT_DISABLE_LOGIN_SHELL_ENV".to_string(),
                    "1".to_string()
                )
            ]
        );
    }

    #[test]
    fn an_acp_table_is_read_with_its_defaults_and_refused_when_wrong() {
        let s = spec(
            r#"args = ["--acp", "--model={model}"]
default_model = "m1""#,
        )
        .unwrap();
        assert_eq!(s.label, "acme", "the executable when no label is given");
        assert_eq!((s.usage, s.model_names()), (Usage::None, vec![]));
        assert_eq!(s.resume, Reopen::Auto);
        assert_eq!(s.permission, Permissions::Turn);
        assert_eq!(s.mcp_servers, McpServers::Acp);
        assert_eq!(
            (s.request_timeout, s.cancel_timeout),
            (Duration::from_secs(90), Duration::from_secs(15)),
            "T3 Code's startup and cancel timeouts"
        );
        assert_eq!(
            s.argv("acme", Some("m{effort}2"), None),
            ["acme", "--acp", "--model=m{effort}2"]
        );
        assert_eq!(
            s.effort(Some(" Turbo ")),
            "turbo",
            "no efforts listed: the bot's own"
        );
        let s = spec(
            r#"args = ["acp"]
resume = "resume"
permission = "refuse"
mcp_servers = "none"
request_timeout_s = 7
stop_wait_s = 2
cancel_wait_s = 3
cancel_timeout_s = 4
[env]
ACME_NO_TELEMETRY = "1""#,
        )
        .unwrap();
        assert_eq!(
            (s.resume, s.permission, s.mcp_servers),
            (Reopen::Resume, Permissions::Refuse, McpServers::None)
        );
        assert_eq!(
            (
                s.request_timeout,
                s.stop_wait,
                s.cancel_wait,
                s.cancel_timeout
            ),
            (
                Duration::from_secs(7),
                Duration::from_secs(2),
                Some(Duration::from_secs(3)),
                Duration::from_secs(4)
            )
        );
        assert_eq!(s.env, [("ACME_NO_TELEMETRY".to_string(), "1".to_string())]);
        // Nothing beyond ACP itself unless the manifest asks for it.
        assert!(!s.session_model && s.load_idle.is_none() && s.initialize_meta.is_empty());
        assert_eq!(s.auth_method_for(&Env::new()), None, "never authenticates");
        assert_eq!(s.steer_method, "");
        for (text, error) in [
            ("label = \"x\"", "acp.args is the command line"),
            ("args = []", "acp.args is the command line"),
            ("args = [\"\"]", "acp.args must be a list of strings"),
            ("args = \"acp\"", "acp.args must be a list of strings"),
            ("args = [\"{modle}\"]", "nothing else in braces"),
            (
                "args = [\"-m\", \"{model}\"]",
                "acp.default_model is needed",
            ),
            ("args = [\"{effort}\"]", "acp.default_effort is needed"),
            (
                "args = [\"{effort}\"]\nefforts = [\"low\"]\ndefault_effort = \"high\"",
                "acp.default_effort is not one of acp.efforts",
            ),
            (
                "args = [\"a\"]\nload_minimum = \"latest\"",
                "acp.load_minimum \"latest\" is not a version",
            ),
            (
                "args = [\"a\"]\nresume = \"never\"",
                "acp.resume is one of auto, load, resume",
            ),
            (
                "args = [\"a\"]\npermission = \"yes\"",
                "acp.permission is one of",
            ),
            (
                "args = [\"a\"]\nmcp_servers = \"stdio\"",
                "acp.mcp_servers is one of acp, none",
            ),
            (
                "args = [\"a\"]\nrequest_timeout_s = 0",
                "positive number of seconds",
            ),
            (
                "args = [\"a\"]\ncancel_wait_s = \"5\"",
                "positive number of seconds",
            ),
            (
                "args = [\"a\"]\n[env]\nlower = \"1\"",
                "[acp.env] maps variable names",
            ),
            (
                "args = [\"a\"]\n[env]\nACME = 1",
                "[acp.env] maps variable names",
            ),
            ("args = [\"a\"]\nmodel = \"m\"", "unknown acp field model"),
            (
                "args = [\"-m\", \"{model}\"]\ndefault_model = \"m\"\nsession_model = true",
                "acp.args cannot hold {model} or {effort}",
            ),
            (
                "args = [\"a\"]\nsession_model = true",
                "acp.session_model needs acp.default_model",
            ),
            (
                "args = [\"a\"]\nsession_model = \"yes\"",
                "acp.session_model must be true or false",
            ),
            (
                "args = [\"a\"]\nload_idle_s = 0",
                "positive number of seconds",
            ),
            (
                "args = [\"a\"]\napi_key_auth_method = \"key\"",
                "acp.api_key_auth_method needs acp.auth_method",
            ),
            (
                "args = [\"a\"]\n[initialize_meta]\nclientType = 1",
                "[acp.initialize_meta] maps names to strings",
            ),
            (
                "args = [\"a\"]\nusage = \"tokens\"",
                "acp.usage is one of none, acp, input_holds_cache",
            ),
            (
                "args = [\"a\"]\nmodels = [\"m\"]",
                "[acp.models] maps Tico's model names",
            ),
            (
                "args = [\"a\"]\n[models]\nm = 1",
                "[acp.models] maps Tico's model names",
            ),
            (
                "args = [\"a\"]\n[models]\nm = \" \"",
                "[acp.models] maps Tico's model names",
            ),
        ] {
            let got = spec(text).unwrap_err();
            assert!(got.contains(error), "{text:?}: {got}");
            assert!(got.starts_with("acme.toml (acme): "), "{got}");
        }
        let not_a_table = AcpSpec::parse(&toml::Value::String("acp".into()), "acme", "at");
        assert_eq!(not_a_table.unwrap_err(), "at: [acp] must be a table");
    }

    /// Every fixture of `runtime` (tests/fixtures/<runtime>), played on its shipped manifest: the agent's side of one
    /// turn on session `sess-1`, whose `session/prompt` was request 3.
    async fn replay(runtime: &str) {
        let spec = crate::harness_tools::acp_spec(runtime).expect("an ACP manifest");
        for (path, expected) in crate::hosts::fixtures::cases(runtime) {
            let (tx, mut rx) = mpsc::unbounded_channel();
            let host = AcpHost::new("acme", runtime, runtime, spec.clone(), tx);
            host.0
                .turns
                .lock()
                .unwrap()
                .insert("sess-1".into(), "turn-1".into());
            let client = Client::new(None, Duration::from_secs(5));
            client.expect(
                3,
                acp::Slot::Hold(Prompt {
                    session: "sess-1".into(),
                    turn: "turn-1".into(),
                }),
            );
            for line in std::fs::read_to_string(&path)
                .unwrap()
                .lines()
                .filter(|l| !l.trim().is_empty())
            {
                host.on_message(&client, serde_json::from_str(line).unwrap())
                    .await;
            }
            tokio::time::sleep(XAI_ANSWER_GRACE * 2).await;
            let mut got = vec![];
            while let Ok(mut ev) = rx.try_recv() {
                ev.as_object_mut()
                    .unwrap()
                    .retain(|k, _| k != "thread_id" && k != "turn_id");
                got.push(ev);
            }
            assert_eq!(got, expected, "{}", path.display());
        }
    }

    #[tokio::test]
    async fn a_turn_xai_ended_stops_waiting_for_its_prompt_answer() {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "grok", "grok", grok(), tx);
        host.0
            .turns
            .lock()
            .unwrap()
            .insert("sess-1".into(), "turn-1".into());
        let client = Arc::new(Client::new(None, Duration::from_secs(5)));
        client.expect(
            3,
            acp::Slot::Hold(Prompt {
                session: "sess-1".into(),
                turn: "turn-1".into(),
            }),
        );
        host.0
            .prompts
            .lock()
            .unwrap()
            .insert("turn-1".into(), (client.clone(), 3));
        host.on_message(
            &client,
            json!({"jsonrpc": "2.0", "method": "x.ai/session_notification", "params": {"sessionId": "sess-1",
                "update": {"sessionUpdate": "turn_completed", "prompt_id": "turn-1", "stop_reason": "rate_limit"}}}),
        )
        .await;
        assert_eq!(
            until(&mut rx, &["turn_failed"]).await.last().unwrap()["limit"],
            true
        );
        assert!(
            client.resolve(&json!(3), Ok(json!({}))).is_none(),
            "the prompt's answer has no slot left waiting for it"
        );
        assert!(host.0.prompts.lock().unwrap().is_empty());
    }

    // Paused time: a turn xAI ended well settles once `XAI_ANSWER_GRACE` passes with no answer.
    #[tokio::test(start_paused = true)]
    async fn every_grok_fixture_gives_the_python_hosts_events() {
        replay("grok").await;
    }

    #[tokio::test(start_paused = true)]
    async fn every_gemini_fixture_gives_its_events_and_usage_on_the_generic_host() {
        // Gemini's usage counts its cache reads in its input; a cancelled turn still spent what it used.
        replay("gemini").await;
    }

    #[tokio::test(start_paused = true)]
    async fn every_cursor_fixture_gives_its_events_on_the_generic_host() {
        // Whole messages, told apart by messageId; its usage limit comes under a bare "Internal error".
        replay("cursor").await;
    }

    /// A tool's permission, asked on `session`: the outcome the host wrote back to the agent.
    async fn permission_answer(host: &AcpHost, session: &str) -> Value {
        let (ours, theirs) = tokio::io::duplex(64 * 1024);
        let client: acp::Client<_, Prompt> = acp::Client::new(Some(ours), Duration::from_secs(5));
        let mut agent = acp::Reader::new(theirs);
        let ask = json!({"jsonrpc": "2.0", "id": "p1", "method": "session/request_permission",
            "params": {"sessionId": session, "options": [{"kind": "allow_once", "optionId": "once"}, {"kind": "reject_once", "optionId": "no"}]}});
        host.on_message(&client, ask).await;
        match agent.next().await.unwrap() {
            Some(acp::Line::Message(m)) => {
                assert_eq!(m["id"], "p1");
                m["result"]["outcome"].clone()
            }
            other => panic!("expected an answer, got {other:?}"),
        }
    }

    #[test]
    fn a_prompts_usage_is_read_as_the_manifest_says() {
        let acp = json!({"usage": {"inputTokens": 10, "outputTokens": 2, "cachedReadTokens": 4, "cachedWriteTokens": 1}});
        assert_eq!(counts(Usage::Acp, &acp), Some((15, 4, 1, 2)));
        assert_eq!(counts(Usage::InputHoldsCache, &acp), Some((10, 4, 0, 2)));
        assert_eq!(counts(Usage::None, &acp), None);
        let quota = json!({"stopReason": "end_turn",
            "_meta": {"quota": {"token_count": {"input_tokens": 9, "output_tokens": 3}, "model_usage": []}}});
        assert_eq!(
            counts(Usage::InputHoldsCache, &quota),
            Some((9, 0, 0, 3)),
            "an older Gemini CLI's quota counts"
        );
        assert_eq!(
            counts(Usage::Acp, &quota),
            None,
            "only Gemini's reading knows its quota counts"
        );
        assert_eq!(
            counts(Usage::InputHoldsCache, &json!({"stopReason": "end_turn"})),
            None
        );
    }

    #[tokio::test]
    async fn a_shipped_clis_tools_are_approved_only_while_its_turn_runs() {
        for runtime in ["gemini", "cursor"] {
            let spec = crate::harness_tools::acp_spec(runtime).unwrap();
            let host = AcpHost::new("acme", runtime, runtime, spec, mpsc::unbounded_channel().0);
            host.0
                .turns
                .lock()
                .unwrap()
                .insert("in-turn".into(), "turn-1".into());
            assert_eq!(
                permission_answer(&host, "in-turn").await,
                json!({"outcome": "selected", "optionId": "once"}),
                "{runtime}"
            );
            assert_eq!(
                permission_answer(&host, "idle").await,
                json!({"outcome": "cancelled"}),
                "{runtime}: no turn runs on that session"
            );
        }
    }

    #[tokio::test]
    async fn a_tools_permission_is_answered_as_the_manifest_says() {
        let allowed = json!({"outcome": "selected", "optionId": "once"});
        let refused = json!({"outcome": "cancelled"});
        let with = |permission| {
            let mut s = grok();
            s.permission = permission;
            let host = AcpHost::new("acme", "grok", "grok", s, mpsc::unbounded_channel().0);
            host.0
                .turns
                .lock()
                .unwrap()
                .insert("in-turn".into(), "turn-1".into());
            host
        };
        let host = with(Permissions::Allow);
        assert_eq!(permission_answer(&host, "in-turn").await, allowed);
        assert_eq!(permission_answer(&host, "idle").await, allowed);
        let host = with(Permissions::Turn);
        assert_eq!(permission_answer(&host, "in-turn").await, allowed);
        assert_eq!(
            permission_answer(&host, "idle").await,
            refused,
            "no turn runs on that session"
        );
        let host = with(Permissions::Refuse);
        assert_eq!(permission_answer(&host, "in-turn").await, refused);
        // A turn told to stop gets none, whatever the manifest gives.
        for permission in [Permissions::Allow, Permissions::Turn] {
            let host = with(permission);
            host.0.cancelled.lock().unwrap().insert("turn-1".into());
            assert_eq!(permission_answer(&host, "in-turn").await, refused);
        }
    }

    /// A fake ACP agent. It records every line it reads in FAKE_CALLS, says FAKE_CAPS (and FAKE_AUTH_METHODS) in its
    /// `initialize` answer, and names each new session after its own pid, with FAKE_MODELS as its models. With
    /// FAKE_NEEDS_AUTH it refuses to open a session (-32000) until `authenticate`. A `session/load` of a `quiet-`
    /// session replays history and is never answered; `_x.ai/interject` is queued into a `wait` turn. A prompt's text picks the turn: `hi` streams "Hello", asks a tool's
    /// permission and ends with " there" once answered; `wait` ends only on `session/cancel`; `exit` exits mid-turn;
    /// `ask after cancel` asks a permission once cancelled; `ignore cancel` never answers (`ignore cancel, linger`: and
    /// outlives its closed input by a second, deaf to SIGTERM; `ignore cancel, spawn`: and starts a child in its group); `close` closes its output and exits a second later,
    /// deaf to SIGTERM; the notification `_acme/ask` makes it ask a permission (`perm-3`), and `_acme/deaf` stop reading
    /// and exit once FAKE_GATE is opened; anything else answers with an error. FAKE_LIFE records when it starts (with a
    /// `beside` line for each agent it started beside, unreaped ones included), its child and when it exits; while the file
    /// FAKE_INIT_FAIL_ONCE exists, `initialize` is refused (once) and the agent keeps running.
    const FAKE_AGENT: &str = r#"#!/usr/bin/env python3
import json, os, signal, sys, time
if sys.argv[1:] == ["--version"]:
    print(os.environ.get("FAKE_VERSION", "1.0.0"))
    sys.exit(0)
def life(what):
    if os.environ.get("FAKE_LIFE"):
        with open(os.environ["FAKE_LIFE"], "a") as f:
            f.write("%s %d\n" % (what, os.getpid()))
def started_beside():
    # An agent started earlier that is still there, reaped or not, ran beside this one.
    if not os.environ.get("FAKE_LIFE") or not os.path.exists(os.environ["FAKE_LIFE"]):
        return
    for line in open(os.environ["FAKE_LIFE"]).read().split("\n"):
        if line.startswith("start "):
            try:
                os.kill(int(line.split()[1]), 0)
                life("beside %s" % line.split()[1])
            except OSError:
                pass
started_beside()
life("start")
def say(m):
    m["jsonrpc"] = "2.0"
    print(json.dumps(m), flush=True)
def chunk(sid, text, mid):
    say({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "messageId": mid, "content": {"type": "text", "text": text}}}})
sessions, waiting, authed, linger, late = 0, {}, False, False, set()
say({"method": "_acme/banner", "params": {}})
print("Welcome to acme", flush=True)
for line in sys.stdin:
    with open(os.environ["FAKE_CALLS"], "a") as calls:
        calls.write(line)
    msg = json.loads(line)
    method, p = msg.get("method"), msg.get("params") or {}
    if method is None:
        if msg.get("id") == "perm-1" and "perm" in waiting:
            pid, sid = waiting.pop("perm")
            chunk(sid, " there", "m1")
            say({"id": pid, "result": {"stopReason": "end_turn"}})
        elif msg.get("id") == "perm-2" and "perm2" in waiting:
            say({"id": waiting.pop("perm2"), "result": {"stopReason": "cancelled"}})
        continue
    if method == "_acme/deaf":
        # Reads no more input until the test opens FAKE_GATE, then exits by itself.
        open(os.environ["FAKE_GATE"]).close()
        os._exit(0)
    if method == "_acme/ask":
        say({"id": "perm-3", "method": "session/request_permission", "params": {"sessionId": p["sessionId"], "toolCall": {"toolCallId": "t3"}, "options": [{"kind": "allow_once", "optionId": "once"}]}})
        continue
    if method == "session/cancel":
        # A `wait` prompt ends on a cancel for its own session.
        if "cancel" in waiting and waiting.get("cancel_sid") == p.get("sessionId"):
            say({"id": waiting.pop("cancel"), "result": {"stopReason": "cancelled"}})
        elif "ask" in waiting:
            # A tool still running when the cancel came asks anyway: the client must answer cancelled.
            say({"id": "perm-2", "method": "session/request_permission", "params": {"sessionId": p["sessionId"], "toolCall": {"toolCallId": "t2"}, "options": [{"kind": "allow_once", "optionId": "once"}]}})
            waiting["perm2"] = waiting.pop("ask")
        continue
    if method == "initialize" and os.path.exists(os.environ.get("FAKE_INIT_FAIL_ONCE") or "/nonexistent"):
        os.remove(os.environ["FAKE_INIT_FAIL_ONCE"])
        say({"id": msg["id"], "error": {"code": -32000, "message": "refused by pid %d" % os.getpid()}})
    elif method == "initialize":
        init = {"protocolVersion": 1, "agentCapabilities": json.loads(os.environ.get("FAKE_CAPS") or "{}"), "agentInfo": {"env": os.environ.get("ACME_ONLY_IN_THE_AGENT"), "seen": {k: os.environ.get(k) for k in ("GEMINI_CLI_HOME", "GEMINI_CLI_SYSTEM_SETTINGS_PATH", "AGENT_CLI_CREDENTIAL_STORE")}}}
        if os.environ.get("FAKE_AUTH_METHODS"):
            init["authMethods"] = json.loads(os.environ["FAKE_AUTH_METHODS"])
        say({"id": msg["id"], "result": init})
    elif method == "authenticate" and os.environ.get("FAKE_AUTH_REFUSED"):
        say({"id": msg["id"], "error": {"code": -32000, "message": "cached login does not exist"}})
    elif method == "authenticate" and os.environ.get("FAKE_AUTH_HANGS"):
        pass  # A cached login that is not there: Grok 1.0.92 never answers.
    elif method == "authenticate":
        authed = True
        say({"id": msg["id"], "result": {}})
    elif method in ("session/new", "session/load", "session/resume") and os.environ.get("FAKE_NEEDS_AUTH") and not authed:
        say({"id": msg["id"], "error": {"code": -32000, "message": "Authentication required"}})
    elif method == "session/new":
        sessions += 1
        result = {"sessionId": "s-%d-%d" % (os.getpid(), sessions)}
        if os.environ.get("FAKE_MODELS"):
            result["models"] = json.loads(os.environ["FAKE_MODELS"])
        say({"id": msg["id"], "result": result})
    elif method == "session/set_model" and os.environ.get("FAKE_SET_MODEL_FAILS"):
        say({"id": msg["id"], "error": {"code": -32602, "message": "model %s does not exist" % p["modelId"]}})
    elif method == "session/set_model":
        say({"id": msg["id"], "result": {}})
    elif method == "_x.ai/interject":
        # Queued into a running `wait` turn, which says it read the message; refused otherwise.
        if "cancel" in waiting and p.get("text") != "not now":
            chunk(p["sessionId"], "read: " + p["text"], "m2")
            say({"id": msg["id"], "result": {"result": {"status": "queued"}}})
        else:
            say({"id": msg["id"], "result": {"result": {"status": "idle"}}})
    elif method == "session/load" and p["sessionId"].startswith("quiet-"):
        # Grok's hang: the replay ends and the load is never answered.
        chunk(p["sessionId"], "old history", "h1")
        chunk(p["sessionId"], " and more", "h1")
    elif method == "session/load" and p["sessionId"].startswith("late-"):
        # Gemini CLI before 0.68: the load answers while its history is still streaming, unmarked.
        say({"id": msg["id"], "result": {}})
        late.add(p["sessionId"])
    elif method in ("session/load", "session/resume"):
        # History replayed before the answer belongs to no turn.
        chunk(p["sessionId"], "old history", "h1")
        say({"id": msg["id"], "result": {}})
    elif method == "session/prompt":
        sid, text = p["sessionId"], p["prompt"][0]["text"]
        if sid in late:
            late.discard(sid)
            chunk(sid, "old history", "h1")
        if text == "hi":
            chunk(sid, "Hello", "m1")
            say({"id": "perm-1", "method": "session/request_permission", "params": {"sessionId": sid, "toolCall": {"toolCallId": "t1"}, "options": [{"kind": "allow_once", "optionId": "once"}, {"kind": "reject_once", "optionId": "no"}]}})
            waiting["perm"] = (msg["id"], sid)
        elif text == "usage":
            chunk(sid, "Counted", "m1")
            say({"id": msg["id"], "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 2, "cachedReadTokens": 4, "cachedWriteTokens": 1, "totalTokens": 17}}})
        elif text == "wait":
            waiting["cancel"], waiting["cancel_sid"] = msg["id"], sid
        elif text == "ask after cancel":
            waiting["ask"] = msg["id"]
        elif text == "ignore cancel":
            pass
        elif text == "ignore cancel, spawn":
            import subprocess
            life("child %d" % subprocess.Popen(["sleep", "300"]).pid)
        elif text == "ignore cancel, linger":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            linger = True
        elif text == "exit":
            sys.exit(3)
        elif text == "close":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            os.close(1)
            time.sleep(1)
            life("exit")
            os._exit(0)
        elif text == "coded":
            say({"id": msg["id"], "error": {"code": -32003, "message": "Request failed"}})
        else:
            say({"id": msg["id"], "error": {"code": -32000, "message": "usage limit reached"}})
    else:
        say({"id": msg["id"], "error": {"code": -32601, "message": "method not found"}})
if linger:
    time.sleep(1)
    life("exit")
"#;

    struct Fake {
        dir: std::path::PathBuf,
        program: String,
    }

    impl Fake {
        fn new() -> Fake {
            let dir =
                std::env::temp_dir().join(format!("acp-host-{}", uuid::Uuid::new_v4().simple()));
            std::fs::create_dir_all(&dir).unwrap();
            let program = dir.join("acme");
            crate::util::write_script(&program, FAKE_AGENT);
            Fake {
                program: program.display().to_string(),
                dir,
            }
        }

        /// The turn's environment: PATH for the agent's interpreter, where it records, and what it can do.
        fn env(&self, caps: &str, extra: &[(&str, &str)]) -> Env {
            let mut env: Env = [
                (
                    "PATH".to_string(),
                    std::env::var("PATH").unwrap_or_default(),
                ),
                (
                    "FAKE_CALLS".to_string(),
                    self.dir.join("calls.jsonl").display().to_string(),
                ),
                ("FAKE_CAPS".to_string(), caps.to_string()),
            ]
            .into_iter()
            .collect();
            env.extend(extra.iter().map(|(k, v)| (k.to_string(), v.to_string())));
            env
        }

        /// Every message the agent read, in order.
        fn calls(&self) -> Vec<Value> {
            std::fs::read_to_string(self.dir.join("calls.jsonl"))
                .unwrap_or_default()
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect()
        }

        fn methods(&self) -> Vec<String> {
            self.calls().iter().map(|c| text_of(&c["method"])).collect()
        }
    }

    impl Drop for Fake {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn acme(resume: &str, permission: &str) -> AcpSpec {
        acme_with(
            r#"args = ["--model", "{model}", "acp"]"#,
            &format!("resume = \"{resume}\"\npermission = \"{permission}\""),
        )
    }

    /// The acme agent's manifest with `args` and the `[acp]` fields in `extra`.
    fn acme_with(args: &str, extra: &str) -> AcpSpec {
        spec(&format!(
            r#"{args}
default_model = "acme-1"
label = "acme agent"
request_timeout_s = 10
cancel_wait_s = 5
{extra}
[env]
ACME_ONLY_IN_THE_AGENT = "yes""#
        ))
        .unwrap()
    }

    fn settings(fake: &Fake, env: Env) -> Settings {
        Settings {
            env,
            cwd: fake.dir.display().to_string(),
            mcp_servers: vec![
                json!({"name": "hub", "transport": "http", "url": "https://mcp.acme.example/mcp",
                "headers": {"Authorization": "Bearer ${HUB_TOKEN}"}}),
            ],
            ..Default::default()
        }
    }

    /// Events until one of `kinds` for a turn, which ends the wait.
    async fn until(rx: &mut mpsc::UnboundedReceiver<Value>, kinds: &[&str]) -> Vec<Value> {
        let mut got = vec![];
        loop {
            let ev = tokio::time::timeout(Duration::from_secs(10), rx.recv())
                .await
                .expect("the turn ended in time")
                .expect("the host is still sending");
            let kind = text_of(&ev["kind"]);
            got.push(ev);
            if kinds.contains(&kind.as_str()) {
                return got;
            }
        }
    }

    fn texts(events: &[Value], kind: &str) -> Vec<String> {
        events
            .iter()
            .filter(|e| e["kind"] == kind)
            .map(|e| text_of(&e["text"]))
            .collect()
    }

    #[tokio::test]
    async fn a_manifest_agent_starts_prompts_answers_a_permission_and_resumes() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        host.start();
        assert!(!host.alive(), "nothing runs before the first thread");
        let env = fake.env("{}", &[("HUB_TOKEN", "synthetic-token")]);
        let mut s = settings(&fake, env);
        s.model = Some("acme-2".into());
        let thread = host.start_thread("acme", &s).await.unwrap();
        assert!(host.alive());
        let calls = fake.calls();
        assert_eq!(calls[0]["method"], "initialize");
        assert_eq!(calls[0]["params"]["protocolVersion"], 1);
        assert_eq!(calls[1]["method"], "session/new");
        assert_eq!(
            calls[1]["params"]["cwd"],
            json!(fake.dir.display().to_string())
        );
        assert_eq!(
            calls[1]["params"]["mcpServers"],
            json!([{"type": "http", "name": "hub", "url": "https://mcp.acme.example/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer synthetic-token"}]}]),
            "the bot's servers in ACP's shape, their variables filled in"
        );
        let cmd = host.0.child.lock().unwrap().as_ref().unwrap().cmd.clone();
        assert_eq!(cmd, [fake.program.as_str(), "--model", "acme-2", "acp"]);
        assert!(
            !s.env.contains_key("ACME_ONLY_IN_THE_AGENT"),
            "[acp.env] goes on the agent's process only"
        );
        assert_eq!(
            host.0.init.lock().unwrap()["agentInfo"]["env"],
            "yes",
            "the agent got [acp.env]"
        );

        let turn = host.start_turn(&thread, "hi").await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(texts(&events, "delta"), ["Hello", " there"]);
        assert_eq!(texts(&events, "message"), ["Hello there"]);
        let done = events.last().unwrap();
        assert_eq!(
            (
                &done["kind"],
                &done["status"],
                &done["turn_id"],
                &done["thread_id"]
            ),
            (
                &json!("turn_completed"),
                &json!("completed"),
                &json!(turn),
                &json!(thread)
            )
        );
        let idle = rx.try_recv().unwrap();
        assert_eq!(
            (&idle["kind"], &idle["state"]),
            (&json!("status"), &json!("idle"))
        );
        // The permission was asked during the turn: given, with the allow option.
        let answer = fake
            .calls()
            .into_iter()
            .find(|c| c["id"] == "perm-1")
            .expect("the host answered the permission");
        assert_eq!(
            answer["result"]["outcome"],
            json!({"outcome": "selected", "optionId": "once"})
        );

        // Resumed on the same process with session/load; the replayed history reaches no turn.
        assert_eq!(host.resume_thread(&thread, &s).await.unwrap(), thread);
        assert_eq!(fake.methods().last().unwrap(), "session/load");
        assert_eq!(
            fake.methods().iter().filter(|m| *m == "initialize").count(),
            1,
            "the agent was reused"
        );
        let after = rx.try_recv();
        assert!(after.is_err(), "history is no turn's: {after:?}");

        // A refused prompt fails the turn with the agent's reason.
        host.start_turn(&thread, "refuse").await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        let failed = events.last().unwrap();
        assert_eq!(
            (&failed["kind"], &failed["error"], &failed["limit"]),
            (
                &json!("turn_failed"),
                &json!("usage limit reached"),
                &json!(true)
            )
        );
        assert!(
            matches!(host.steer(&thread, "any", "more").await, Err(HostError::Failed(m)) if m == "acme agent cannot steer a running turn"),
            "no steer_method: no steering"
        );
        assert!(!host.can_steer());
        host.stop().await;
        assert!(!host.alive());
    }

    /// The `tokens` event of one turn that says "usage" (the fake answers with ACP's usage), if any.
    async fn usage_of(
        host: &AcpHost,
        thread: &str,
        rx: &mut mpsc::UnboundedReceiver<Value>,
    ) -> Option<Value> {
        host.start_turn(thread, "usage").await.unwrap();
        let events = until(rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "completed", "{events:?}");
        events
            .into_iter()
            .find(|e| e["kind"] == "tokens")
            .map(|mut e| {
                e.as_object_mut()
                    .unwrap()
                    .retain(|k, _| k != "thread_id" && k != "turn_id");
                e
            })
    }

    #[tokio::test]
    async fn the_gemini_cli_runs_from_the_bots_own_home_and_restarts_for_a_new_effort() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let home = fake.dir.join("gemini/acme");
        let mut spec = acme("load", "turn");
        spec.usage = Usage::InputHoldsCache;
        let host = AcpHost::on_home(
            "acme",
            "gemini",
            &fake.program,
            spec,
            tx,
            Some(home.clone()),
        );
        let mut s = settings(&fake, fake.env("{}", &[("HUB_TOKEN", "synthetic-token")]));
        // No key: nothing starts, and nothing is written for it.
        assert!(matches!(
            host.start_thread("acme", &s).await,
            Err(HostError::Failed(m)) if m == "Gemini API key is not configured for this bot"
        ));
        assert!(!host.alive() && fake.calls().is_empty() && !home.exists());

        s.env
            .insert("GEMINI_API_KEY".into(), "gemini-synthetic-key".into());
        s.effort = Some("low".into());
        let thread = host.start_thread("acme", &s).await.unwrap();
        let low = crate::hosts::gemini::settings_path(&home, "acme-1", Some("low"));
        assert_eq!(
            host.0.init.lock().unwrap()["agentInfo"]["seen"],
            json!({"GEMINI_CLI_HOME": home.display().to_string(),
                   "GEMINI_CLI_SYSTEM_SETTINGS_PATH": low.display().to_string(),
                   "AGENT_CLI_CREDENTIAL_STORE": null}),
            "the agent reads the bot's own home and settings"
        );
        let written: Value = serde_json::from_str(&std::fs::read_to_string(&low).unwrap()).unwrap();
        assert_eq!(
            written,
            crate::hosts::gemini::settings_file("acme-1", Some("low")),
            "the thinking level is set for the model the agent runs"
        );
        assert_eq!(
            usage_of(&host, &thread, &mut rx).await,
            Some(
                json!({"kind": "tokens", "input": 10, "output": 2, "total": 12,
                        "usage": {"input": 10, "cached": 4, "cache_write": 0, "output": 2}})
            ),
            "Gemini's input already holds its cache reads"
        );
        let _ = rx.try_recv();

        // The same effort reuses the agent; a new one is a new settings file, read only at start.
        host.resume_thread(&thread, &s).await.unwrap();
        s.effort = Some("medium".into());
        host.resume_thread(&thread, &s).await.unwrap();
        assert_eq!(
            fake.methods().iter().filter(|m| *m == "initialize").count(),
            2,
            "{:?}",
            fake.methods()
        );
        assert_eq!(
            host.0.init.lock().unwrap()["agentInfo"]["seen"]["GEMINI_CLI_SYSTEM_SETTINGS_PATH"],
            json!(
                crate::hosts::gemini::settings_path(&home, "acme-1", Some("medium"))
                    .display()
                    .to_string()
            )
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_manifests_env_reaches_the_agent_and_its_usage_is_read_as_it_says() {
        let fake = Fake::new();
        // Cursor's agent: its [env] (the file credential store) on the agent too, no home of its own, no usage.
        let (tx, mut rx) = mpsc::unbounded_channel();
        let home = fake.dir.join("cursor/acme");
        let host = AcpHost::on_home(
            "acme",
            "cursor",
            &fake.program,
            acme("load", "turn"),
            tx,
            Some(home.clone()),
        );
        let s = settings(&fake, fake.env("{}", &[("HUB_TOKEN", "synthetic-token")]));
        let thread = host.start_thread("acme", &s).await.unwrap();
        assert_eq!(
            host.0.init.lock().unwrap()["agentInfo"]["seen"]["AGENT_CLI_CREDENTIAL_STORE"],
            "file"
        );
        assert!(
            !home.exists(),
            "only the Gemini CLI keeps a home of its own"
        );
        assert_eq!(usage_of(&host, &thread, &mut rx).await, None);
        host.stop().await;

        // ACP's own counts: the cache reads and writes are input too.
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.usage = Usage::Acp;
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let thread = host.start_thread("acme", &s).await.unwrap();
        assert_eq!(
            usage_of(&host, &thread, &mut rx).await,
            Some(
                json!({"kind": "tokens", "input": 15, "output": 2, "total": 17,
                        "usage": {"input": 15, "cached": 4, "cache_write": 1, "output": 2}})
            )
        );
        assert_eq!(host.active_turn(&thread), None, "the turn is over");
        host.stop().await;
    }

    #[tokio::test]
    async fn resume_follows_the_manifest_or_what_the_agent_says_it_can_do() {
        let fake = Fake::new();
        let run = |resume: &'static str, caps: &'static str| {
            let fake = &fake;
            async move {
                let host = AcpHost::new(
                    "acme",
                    "acme",
                    &fake.program,
                    acme(resume, "turn"),
                    mpsc::unbounded_channel().0,
                );
                let s = settings(fake, fake.env(caps, &[]));
                let got = host.resume_thread("saved-1", &s).await;
                host.stop().await;
                (got, fake.methods().last().cloned().unwrap_or_default())
            }
        };
        let (got, last) = run("resume", "{}").await;
        assert_eq!(
            (got.unwrap(), last.as_str()),
            ("saved-1".to_string(), "session/resume")
        );
        let (got, last) = run(
            "auto",
            r#"{"sessionCapabilities": {"resume": {}}, "loadSession": true}"#,
        )
        .await;
        assert_eq!(
            (got.unwrap(), last.as_str()),
            ("saved-1".to_string(), "session/load"),
            "T3 Code's order: session/load when the agent offers both"
        );
        let (got, last) = run("auto", r#"{"sessionCapabilities": {"resume": {}}}"#).await;
        assert_eq!(
            (got.unwrap(), last.as_str()),
            ("saved-1".to_string(), "session/resume")
        );
        let (got, last) = run("auto", r#"{"loadSession": true}"#).await;
        assert_eq!(
            (got.unwrap(), last.as_str()),
            ("saved-1".to_string(), "session/load")
        );
        let (got, last) = run("auto", "{}").await;
        assert!(
            matches!(&got, Err(HostError::Failed(m)) if m.contains("acme agent cannot open a saved conversation")),
            "{:?}",
            got.err()
        );
        assert_eq!(
            last, "initialize",
            "nothing was asked of an agent that cannot"
        );
        // The saved conversation is opened in the turn's folder with the bot's servers.
        let open = fake
            .calls()
            .into_iter()
            .rev()
            .find(|c| c["method"] == "session/load")
            .unwrap();
        assert_eq!(open["params"]["sessionId"], "saved-1");
        assert_eq!(open["params"]["cwd"], json!(fake.dir.display().to_string()));
        assert_eq!(open["params"]["mcpServers"][0]["name"], "hub");
    }

    #[tokio::test]
    async fn a_cancel_ends_the_turn_as_interrupted() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        let turn = host.start_turn(&thread, "wait").await.unwrap();
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        let done = events.last().unwrap();
        assert_eq!(
            (
                &done["kind"],
                &done["status"],
                &done["stop_reason"],
                &done["turn_id"]
            ),
            (
                &json!("turn_completed"),
                &json!("interrupted"),
                &json!("cancelled"),
                &json!(turn)
            )
        );
        let cancel = fake
            .calls()
            .into_iter()
            .find(|c| c["method"] == "session/cancel")
            .unwrap();
        assert_eq!(cancel["params"], json!({"sessionId": thread}));
        assert!(
            cancel.get("id").is_none(),
            "session/cancel is a notification"
        );
        host.stop().await;
        // A stopped agent takes no cancel.
        assert!(
            matches!(host.interrupt(&thread).await, Err(HostError::Failed(m)) if m == "acme agent is not running")
        );
    }

    #[tokio::test]
    async fn an_agent_that_ignores_cancel_is_stopped_and_frees_the_bots_next_turn() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.cancel_timeout = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let s = settings(&fake, fake.env(r#"{"loadSession": true}"#, &[]));
        let thread = host.start_thread("acme", &s).await.unwrap();
        let other = host.start_thread("acme", &s).await.unwrap();
        let pid: i32 = pid_of(&thread).parse().unwrap();
        let turn = host.start_turn(&thread, "ignore cancel").await.unwrap();
        let asked = tokio::time::Instant::now();
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        let done = events.last().unwrap();
        assert_eq!(
            (
                &done["kind"],
                &done["status"],
                &done["stop_reason"],
                &done["turn_id"]
            ),
            (
                &json!("turn_completed"),
                &json!("interrupted"),
                &json!("cancelled"),
                &json!(turn)
            ),
            "the turn ends as interrupted once the cancel timeout passes"
        );
        assert!(
            asked.elapsed() >= Duration::from_secs(1),
            "not before the cancel timeout"
        );
        assert!(
            host.0.turns.lock().unwrap().is_empty(),
            "the thread is free"
        );
        for _ in 0..100 {
            if !exists(pid) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert!(
            !exists(pid),
            "the agent that kept the turn is stopped and reaped"
        );
        assert!(!host.alive());
        // The bot's threads open again on a new agent, by session/load, and take turns.
        for t in [&other, &thread] {
            assert_eq!(&host.resume_thread(t, &s).await.unwrap(), t);
        }
        assert_eq!(
            fake.methods().iter().filter(|m| *m == "initialize").count(),
            2
        );
        host.start_turn(&thread, "hi").await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "completed");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_permission_asked_after_the_cancel_timeout_ended_the_turn_is_refused() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "allow");
        spec.cancel_timeout = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let hold = Arc::new(tokio::sync::Notify::new());
        HOLD_RETIRE.with(|h| *h.borrow_mut() = Some(hold.clone()));
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        host.start_turn(&thread, "ignore cancel").await.unwrap();
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "interrupted");
        // The turn is reported interrupted and its agent is not yet stopped: it asks a tool's permission now.
        host.client()
            .write(
                &json!({"jsonrpc": "2.0", "method": "_acme/ask", "params": {"sessionId": thread}}),
            )
            .await
            .unwrap();
        let mut answer = None;
        for _ in 0..200 {
            answer = fake.calls().into_iter().find(|c| c["id"] == "perm-3");
            if answer.is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        let answer = answer.expect("the host answered the permission");
        assert_eq!(
            answer["result"]["outcome"],
            json!({"outcome": "cancelled"}),
            "an agent being stopped is given nothing, even with permission = \"allow\""
        );
        hold.notify_one();
        host.stop().await;
    }

    #[tokio::test]
    async fn the_next_agent_starts_only_once_the_one_the_cancel_timeout_stops_has_exited() {
        // The attempt ends (stop) and the next starts at once, or the next thread opens on this host (configure).
        for stop_first in [true, false] {
            let fake = Fake::new();
            let (tx, mut rx) = mpsc::unbounded_channel();
            let mut spec = acme("load", "turn");
            spec.cancel_timeout = Duration::from_secs(1);
            let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
            let life = fake.dir.join("life");
            let s = settings(
                &fake,
                fake.env(
                    r#"{"loadSession": true}"#,
                    &[("FAKE_LIFE", &life.display().to_string())],
                ),
            );
            let thread = host.start_thread("acme", &s).await.unwrap();
            host.start_turn(&thread, "ignore cancel, linger")
                .await
                .unwrap();
            host.interrupt(&thread).await.unwrap();
            let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
            assert_eq!(events.last().unwrap()["status"], "interrupted");
            if stop_first {
                host.stop().await;
            }
            host.resume_thread(&thread, &s).await.unwrap();
            let new = host.0.child.lock().unwrap().is_some();
            assert!(new && host.alive(), "a new agent runs");
            assert_started_after(&life, &pid_of(&thread), &format!("stop first {stop_first}"));
            host.stop().await;
        }
    }

    /// FAKE_LIFE says agent `old` started, and then one more, once `old` was reaped: none started beside it.
    fn assert_started_after(life: &std::path::Path, old: &str, case: &str) {
        let starts: Vec<String> = std::fs::read_to_string(life)
            .unwrap()
            .lines()
            .filter(|l| l.starts_with("start ") || l.starts_with("beside "))
            .map(String::from)
            .collect();
        assert!(
            starts.len() == 2
                && starts[0] == format!("start {old}")
                && starts[1].starts_with("start "),
            "{case}: the next agent starts once the old one is reaped, not beside it: {starts:?}"
        );
    }

    /// Hold each cancel timer once due (GIVE_UP_GATE); the receiver gets its thread and the go.
    fn gate_give_ups() -> mpsc::UnboundedReceiver<(String, Option<tokio::sync::oneshot::Sender<()>>)>
    {
        let (gate, due) = mpsc::unbounded_channel();
        GIVE_UP_GATE.with(|g| *g.borrow_mut() = Some(gate));
        due
    }

    /// Let the held timer of `thread` mark and end its turn, and wait until it has.
    async fn give_up(
        due: &mut mpsc::UnboundedReceiver<(String, Option<tokio::sync::oneshot::Sender<()>>)>,
        held: &mut Vec<(String, tokio::sync::oneshot::Sender<()>)>,
        thread: &str,
    ) {
        while !held.iter().any(|(t, _)| t == thread) {
            let (t, go) = tokio::time::timeout(Duration::from_secs(10), due.recv())
                .await
                .unwrap()
                .unwrap();
            held.push((t, go.expect("a timer is held before it is let go")));
        }
        let at = held.iter().position(|(t, _)| t == thread).unwrap();
        let _ = held.remove(at).1.send(());
        loop {
            let (t, go) = tokio::time::timeout(Duration::from_secs(10), due.recv())
                .await
                .unwrap()
                .unwrap();
            match go {
                None if t == thread => return,
                None => panic!("{t}'s timer ran without its go"),
                Some(go) => held.push((t, go)),
            }
        }
    }

    #[tokio::test]
    async fn a_cancel_answered_on_another_thread_does_not_undo_the_stop_of_a_stuck_one() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.cancel_timeout = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let life = fake.dir.join("life");
        let s = settings(
            &fake,
            fake.env(
                r#"{"loadSession": true}"#,
                &[("FAKE_LIFE", &life.display().to_string())],
            ),
        );
        let stuck = host.start_thread("acme", &s).await.unwrap();
        let answers = host.start_thread("acme", &s).await.unwrap();
        host.start_turn(&stuck, "ignore cancel, linger")
            .await
            .unwrap();
        host.start_turn(&answers, "wait").await.unwrap();
        let mut due = gate_give_ups();
        let mut held = Vec::new();
        host.interrupt(&stuck).await.unwrap();
        host.interrupt(&answers).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(
            (
                &events.last().unwrap()["status"],
                &events.last().unwrap()["thread_id"]
            ),
            (&json!("interrupted"), &json!(answers)),
            "the agent answers one thread's cancel"
        );
        // The stuck thread's timer marks the agent and ends its turn; then the answered thread's finds nothing to end.
        give_up(&mut due, &mut held, &stuck).await;
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "interrupted");
        give_up(&mut due, &mut held, &answers).await;
        assert!(!host.alive(), "the agent being stopped takes no more turns");
        host.resume_thread(&answers, &s).await.unwrap();
        assert_started_after(&life, &pid_of(&stuck), "after a stuck thread");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_cancel_the_agent_answers_keeps_the_agent() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.cancel_timeout = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        host.start_turn(&thread, "wait").await.unwrap();
        let mut due = gate_give_ups();
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "interrupted");
        // The cancel timer comes due after the agent's answer.
        give_up(&mut due, &mut Vec::new(), &thread).await;
        assert!(
            host.alive(),
            "a turn that ended in time leaves its agent running"
        );
        let late: Vec<Value> = std::iter::from_fn(|| rx.try_recv().ok()).collect();
        assert!(
            late.iter()
                .all(|e| e["kind"] != "turn_completed" && e["kind"] != "turn_failed"),
            "the turn ends once: {late:?}"
        );
        host.stop().await;
    }

    /// A cancel timer that comes due as the agent's answer ends the turn never marks that agent: here the answer lands
    /// inside the timer's lock, just before it would claim the turn.
    #[tokio::test]
    async fn a_turn_answered_as_its_cancel_timer_ends_never_marks_its_agent() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.cancel_timeout = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        host.start_turn(&thread, "ignore cancel").await.unwrap();
        let mut due = gate_give_ups();
        let healthy = std::rc::Rc::new(std::cell::Cell::new(None));
        let seen = healthy.clone();
        BEFORE_CLAIM.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(move |host: &AcpHost, sid: &str, turn: &str| {
                assert!(host.finish(sid, turn, Ok(json!({"stopReason": "end_turn"}))));
                seen.set(Some(host.alive()));
            }))
        });
        RETIRE_MARKS.with(|marks| marks.set(0));
        host.interrupt(&thread).await.unwrap();
        give_up(&mut due, &mut Vec::new(), &thread).await;
        BEFORE_CLAIM.with(|hook| hook.borrow_mut().take());
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "completed");
        assert_eq!(healthy.get(), Some(true));
        assert_eq!(
            RETIRE_MARKS.with(|marks| marks.get()),
            0,
            "a finished turn's agent was marked retiring"
        );
        assert!(host.alive(), "its agent takes the next turn");
        host.stop().await;
    }

    #[tokio::test]
    async fn an_update_from_an_agent_being_stopped_reaches_no_turn() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        host.start_turn(&thread, "wait").await.unwrap();
        let update = |text: &str| {
            json!({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": thread,
                "update": {"sessionUpdate": "agent_message_chunk", "messageId": "late", "content": {"type": "text", "text": text}}}})
        };
        // The same session's turn, as a replacement agent would run it, and a message the stopped one had left unread.
        host.on_message_from(&host.client(), update("from the stopped agent"), true)
            .await;
        host.on_message_from(&host.client(), update("from this agent"), false)
            .await;
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        let said = events.iter().map(|e| e.to_string()).collect::<String>();
        assert!(said.contains("from this agent"), "{said}");
        assert!(!said.contains("from the stopped agent"), "{said}");
        host.stop().await;
    }

    #[tokio::test]
    async fn what_an_agent_the_cancel_timeout_stops_started_is_stopped_with_it() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.cancel_timeout = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let (life, gate) = (fake.dir.join("life"), fake.dir.join("gate"));
        let fifo = std::ffi::CString::new(gate.display().to_string()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);
        let env = fake.env(
            "{}",
            &[
                ("FAKE_LIFE", &life.display().to_string()),
                ("FAKE_GATE", &gate.display().to_string()),
            ],
        );
        let thread = host
            .start_thread("acme", &settings(&fake, env))
            .await
            .unwrap();
        let hold = Arc::new(tokio::sync::Notify::new());
        HOLD_RETIRE.with(|h| *h.borrow_mut() = Some(hold.clone()));
        host.start_turn(&thread, "ignore cancel, spawn")
            .await
            .unwrap();
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(events.last().unwrap()["status"], "interrupted");
        let child: i32 = std::fs::read_to_string(&life)
            .unwrap()
            .lines()
            .find_map(|l| {
                l.strip_prefix("child ")?
                    .split(' ')
                    .next()
                    .map(String::from)
            })
            .expect("the agent started a child")
            .parse()
            .unwrap();
        // The agent reads no more, and a write fills its input, so closing that input waits behind the write.
        let client = host.client();
        client
            .write(&json!({"jsonrpc": "2.0", "method": "_acme/deaf", "params": {}}))
            .await
            .unwrap();
        while !fake.methods().iter().any(|m| m == "_acme/deaf") {
            tokio::task::yield_now().await;
        }
        let big = json!({"jsonrpc": "2.0", "method": "_acme/big", "params": {"text": "x".repeat(1 << 20)}});
        let writer = tokio::spawn(async move { client.write(&big).await });
        tokio::task::yield_now().await;
        // The stop starts; then the agent exits by itself, as one does when its input closes.
        hold.notify_one();
        for _ in 0..10 {
            tokio::task::yield_now().await;
        }
        let _ = std::fs::OpenOptions::new()
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(&gate);
        let _ = writer.await;
        let mut gone = false;
        for _ in 0..200 {
            gone = !exists(child);
            if gone {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        if !gone {
            unsafe { libc::kill(child, libc::SIGKILL) };
        }
        assert!(gone, "the agent's child outlived its stop");
        host.stop().await;
    }

    /// `stop` signals the agent's process group before it closes the agent's input. An agent that exits by itself once
    /// its input stalls is reaped before a signal sent after the close, and a child it started (here holding the input
    /// open, so the close waits its full `stop_wait`) would outlive the stop.
    #[tokio::test]
    async fn a_stopped_agent_that_exits_by_itself_takes_its_child_with_it() {
        let fake = Fake::new();
        let (tx, _rx) = mpsc::unbounded_channel();
        let mut spec = acme("load", "turn");
        spec.stop_wait = Duration::from_secs(1);
        let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
        let (life, gate) = (fake.dir.join("life"), fake.dir.join("gate"));
        let fifo = std::ffi::CString::new(gate.display().to_string()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);
        let env = fake.env(
            "{}",
            &[
                ("FAKE_LIFE", &life.display().to_string()),
                ("FAKE_GATE", &gate.display().to_string()),
            ],
        );
        let thread = host
            .start_thread("acme", &settings(&fake, env))
            .await
            .unwrap();
        let agent: i32 = pid_of(&thread).parse().unwrap();
        host.start_turn(&thread, "ignore cancel, spawn")
            .await
            .unwrap();
        let child = async {
            loop {
                let found = std::fs::read_to_string(&life).ok().and_then(|text| {
                    text.lines().find_map(|l| {
                        l.strip_prefix("child ")?
                            .split(' ')
                            .next()
                            .and_then(|p| p.parse::<i32>().ok())
                    })
                });
                if let Some(pid) = found {
                    break pid;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        };
        let child = tokio::time::timeout(Duration::from_secs(10), child)
            .await
            .expect("the agent started a child");
        // The agent reads no more and a write fills its input; its child shares that input, so the write (and the
        // close behind it) still waits once the agent has gone.
        let client = host.client();
        client
            .write(&json!({"jsonrpc": "2.0", "method": "_acme/deaf", "params": {}}))
            .await
            .unwrap();
        while !fake.methods().iter().any(|m| m == "_acme/deaf") {
            tokio::task::yield_now().await;
        }
        let big = json!({"jsonrpc": "2.0", "method": "_acme/big", "params": {"text": "x".repeat(1 << 20)}});
        let writer = tokio::spawn(async move { client.write(&big).await });
        tokio::task::yield_now().await;
        let stopping = {
            let host = host.clone();
            tokio::spawn(async move { host.stop().await })
        };
        for _ in 0..10 {
            tokio::task::yield_now().await;
        }
        // The agent exits by itself while the close still waits.
        let _ = std::fs::OpenOptions::new()
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(&gate);
        tokio::time::timeout(Duration::from_secs(10), stopping)
            .await
            .expect("the stop ended")
            .expect("the stop did not panic");
        writer.abort();
        let mut gone = false;
        for _ in 0..100 {
            gone = !exists(child);
            if gone {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        if !gone {
            unsafe { libc::kill(child, libc::SIGKILL) };
        }
        assert!(gone, "the agent's child outlived the stop");
        assert!(!exists(agent), "the agent itself was reaped");
    }

    fn pid_of(thread: &str) -> String {
        thread.split('-').nth(1).unwrap().to_string()
    }

    #[tokio::test]
    async fn an_agents_own_limit_code_is_a_limit_whatever_its_message_says() {
        // xAI's -32003 with a neutral message: only a manifest that names the code makes it a limit.
        for (codes, limited) in [("[-32003]", true), ("[]", false)] {
            let fake = Fake::new();
            let (tx, mut rx) = mpsc::unbounded_channel();
            let spec = spec(&format!(
                "args = [\"acp\"]\nlabel = \"acme agent\"\nlimit_codes = {codes}"
            ))
            .unwrap();
            let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
            let s = settings(&fake, fake.env("{}", &[]));
            let thread = host.start_thread("acme", &s).await.unwrap();
            host.start_turn(&thread, "coded").await.unwrap();
            let events = until(&mut rx, &["turn_failed", "turn_completed"]).await;
            let failed = events.last().unwrap();
            assert_eq!(
                (&failed["kind"], &failed["error"], &failed["limit"]),
                (
                    &json!("turn_failed"),
                    &json!("Request failed"),
                    &json!(limited)
                ),
                "{codes}: {failed}"
            );
            assert_eq!(failed["class"] == "usage_limit", limited, "{failed}");
            host.stop().await;
        }
        assert!(spec("args = [\"acp\"]\nlimit_codes = [\"-32003\"]").is_err());
    }

    #[tokio::test]
    async fn an_agent_that_exits_fails_its_turn_and_the_next_thread_restarts_it() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        let s = settings(&fake, fake.env("{}", &[]));
        let thread = host.start_thread("acme", &s).await.unwrap();
        let turn = host.start_turn(&thread, "exit").await.unwrap();
        let events = until(&mut rx, &["turn_failed", "turn_completed"]).await;
        let failed = events.last().unwrap();
        assert_eq!(
            (&failed["kind"], &failed["error"], &failed["turn_id"]),
            (
                &json!("turn_failed"),
                &json!("acme agent exited"),
                &json!(turn)
            )
        );
        // The reaper reports the exit too; then the host is no longer alive.
        for _ in 0..100 {
            if !host.alive() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(!host.alive());
        assert!(
            matches!(host.start_turn(&thread, "hi").await, Err(HostError::Failed(m)) if m == "acme agent is not running")
        );
        assert!(
            host.0.turns.lock().unwrap().is_empty(),
            "a turn that never started holds nothing"
        );
        // The next thread starts a new process with the same command and environment.
        let again = host.start_thread("acme", &s).await.unwrap();
        assert_ne!(pid_of(&again), pid_of(&thread));
        assert!(host.alive());
        assert_eq!(
            fake.methods().iter().filter(|m| *m == "initialize").count(),
            2
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_new_environment_or_model_restarts_the_agent_but_never_during_a_turn() {
        let fake = Fake::new();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            acme("load", "turn"),
            mpsc::unbounded_channel().0,
        );
        let s = settings(&fake, fake.env("{}", &[("TURN", "1")]));
        let first = host.start_thread("acme", &s).await.unwrap();
        let same = host.start_thread("acme", &s).await.unwrap();
        assert_eq!(
            pid_of(&same),
            pid_of(&first),
            "the same settings reuse the agent"
        );
        let other_env = settings(&fake, fake.env("{}", &[("TURN", "2")]));
        let second = host.start_thread("acme", &other_env).await.unwrap();
        assert_ne!(
            pid_of(&second),
            pid_of(&first),
            "another environment restarts it"
        );
        let mut other_model = settings(&fake, fake.env("{}", &[("TURN", "2")]));
        other_model.model = Some("acme-9".into());
        let third = host.start_thread("acme", &other_model).await.unwrap();
        assert_ne!(pid_of(&third), pid_of(&second), "another model restarts it");
        // A running turn keeps its agent: the change is refused, and the turn still ends.
        host.start_turn(&third, "wait").await.unwrap();
        let refused = host.start_thread("acme", &other_env).await;
        assert!(
            matches!(&refused, Err(HostError::Failed(m)) if m == "cannot change the acme agent tool environment during a turn"),
            "{:?}",
            refused.err()
        );
        assert!(host.alive());
        host.interrupt(&third).await.unwrap();
        host.stop().await;
    }

    /// Whether process `pid` still exists (reaped processes do not).
    fn exists(pid: i32) -> bool {
        unsafe { libc::kill(pid, 0) == 0 }
    }

    #[tokio::test]
    async fn an_agent_that_refuses_initialize_is_reaped_and_never_reused() {
        let fake = Fake::new();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            acme("load", "turn"),
            mpsc::unbounded_channel().0,
        );
        let once = fake.dir.join("fail-once");
        std::fs::write(&once, "").unwrap();
        let s = settings(
            &fake,
            fake.env(
                "{}",
                &[("FAKE_INIT_FAIL_ONCE", &once.display().to_string())],
            ),
        );
        let refused = host.resume_thread("saved-1", &s).await;
        let Err(HostError::Failed(m)) = refused else {
            panic!("initialize was refused: {refused:?}");
        };
        let pid: i32 = m
            .strip_prefix("initialize: refused by pid ")
            .unwrap_or_else(|| panic!("{m}"))
            .parse()
            .unwrap();
        assert!(
            !host.alive(),
            "an agent that did not initialize is not ours"
        );
        assert!(
            !exists(pid),
            "and it is stopped and reaped before the error"
        );
        // The retry, with the same settings, starts a new agent and initializes it before opening the conversation.
        assert_eq!(host.resume_thread("saved-1", &s).await.unwrap(), "saved-1");
        assert_eq!(
            fake.methods(),
            ["initialize", "initialize", "session/load"],
            "nothing was asked of the agent that refused"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_restart_waits_for_an_agent_whose_output_closed_to_exit() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        let life = fake.dir.join("life");
        let s = settings(
            &fake,
            fake.env("{}", &[("FAKE_LIFE", &life.display().to_string())]),
        );
        let thread = host.start_thread("acme", &s).await.unwrap();
        host.start_turn(&thread, "close").await.unwrap();
        let events = until(&mut rx, &["turn_failed", "turn_completed"]).await;
        assert_eq!(events.last().unwrap()["error"], "acme agent exited");
        assert!(!host.alive(), "its output closed: it takes no more turns");
        let again = host.start_thread("acme", &s).await.unwrap();
        let (old, new) = (pid_of(&thread), pid_of(&again));
        assert_eq!(
            std::fs::read_to_string(&life)
                .unwrap()
                .lines()
                .collect::<Vec<_>>(),
            [
                format!("start {old}"),
                format!("exit {old}"),
                format!("start {new}")
            ],
            "the replacement started only once the old agent had exited"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_second_turn_on_a_busy_thread_is_refused_and_the_first_keeps_its_updates() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        let first = host.start_turn(&thread, "wait").await.unwrap();
        let second = host.start_turn(&thread, "hi").await;
        assert!(
            matches!(&second, Err(HostError::Failed(m)) if m == "acme agent already has a turn running on this thread"),
            "{second:?}"
        );
        assert_eq!(host.0.turns.lock().unwrap().get(&thread), Some(&first));
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        let done = events.last().unwrap();
        assert_eq!(
            (&done["kind"], &done["turn_id"]),
            (&json!("turn_completed"), &json!(first))
        );
        assert_eq!(
            fake.methods()
                .iter()
                .filter(|m| *m == "session/prompt")
                .count(),
            1,
            "the second prompt never went (read once the turn ended: the fake has logged all it got)"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_cancelled_turn_gets_no_more_permissions() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, acme("load", "turn"), tx);
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        let turn = host.start_turn(&thread, "ask after cancel").await.unwrap();
        host.interrupt(&thread).await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        let done = events.last().unwrap();
        assert_eq!(
            (&done["status"], &done["turn_id"]),
            (&json!("interrupted"), &json!(turn))
        );
        let answer = fake
            .calls()
            .into_iter()
            .find(|c| c["id"] == "perm-2")
            .expect("the host answered the permission asked after the cancel");
        assert_eq!(
            answer["result"]["outcome"],
            json!({"outcome": "cancelled"}),
            "a turn told to stop is given nothing, even with permission = \"turn\""
        );
        assert!(
            host.0.cancelled.lock().unwrap().is_empty(),
            "the ended turn is forgotten"
        );
        host.stop().await;
    }

    /// The acme agent launched as Grok is: model and effort set in the session, `initialize` told the client is an
    /// extension, and `authenticate` when a session needs it.
    fn acme_like_grok() -> AcpSpec {
        let mut s = acme_with(
            r#"args = ["acp"]"#,
            r#"efforts = ["low", "high"]
default_effort = "high"
session_model = true
resume = "load"
auth_method = "cached"
api_key_auth_method = "key"
[initialize_meta]
clientType = "extension""#,
        );
        s.api_key_env = vec!["ACME_API_KEY".into()];
        s
    }

    const MODELS: &str = r#"{"currentModelId": "acme-1", "availableModels": [{"modelId": "acme-1", "_meta": {"reasoningEffort": "high"}}]}"#;

    #[tokio::test]
    async fn a_grok_style_launch_sets_the_model_in_the_session_and_authenticates() {
        let fake = Fake::new();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            acme_like_grok(),
            mpsc::unbounded_channel().0,
        );
        let s = settings(
            &fake,
            fake.env("{}", &[("FAKE_MODELS", MODELS), ("FAKE_NEEDS_AUTH", "1")]),
        );
        let first = host.start_thread("acme", &s).await.unwrap();
        assert_eq!(
            fake.methods(),
            ["initialize", "session/new", "authenticate", "session/new"],
            "authenticated once the agent said so, then opened again; the session had the model and effort already"
        );
        let calls = fake.calls();
        assert_eq!(
            calls[0]["params"]["_meta"],
            json!({"clientType": "extension"})
        );
        assert_eq!(
            calls[2]["params"],
            json!({"methodId": "cached"}),
            "no API key: the cached login"
        );

        // Another model and effort: set on the new session, by the same process.
        let mut other = s.clone();
        other.model = Some("acme-2".into());
        other.effort = Some("Low".into());
        let second = host.start_thread("acme", &other).await.unwrap();
        assert_eq!(
            pid_of(&second),
            pid_of(&first),
            "a model change does not restart the agent"
        );
        let set = fake.calls().pop().unwrap();
        assert_eq!(
            (&set["method"], &set["params"]),
            (
                &json!("session/set_model"),
                &json!({"sessionId": second, "modelId": "acme-2", "_meta": {"reasoningEffort": "low"}})
            )
        );
        // A loaded session says no model: the bot's is set on it.
        host.resume_thread("saved-1", &s).await.unwrap();
        let set = fake.calls().pop().unwrap();
        assert_eq!(
            (&set["method"], &set["params"]),
            (
                &json!("session/set_model"),
                &json!({"sessionId": "saved-1", "modelId": "acme-1", "_meta": {"reasoningEffort": "high"}})
            )
        );
        host.stop().await;

        // With an API key in the turn, the API-key method.
        let fake = Fake::new();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            acme_like_grok(),
            mpsc::unbounded_channel().0,
        );
        let keyed = settings(
            &fake,
            fake.env(
                "{}",
                &[("FAKE_NEEDS_AUTH", "1"), ("ACME_API_KEY", "synthetic")],
            ),
        );
        host.start_thread("acme", &keyed).await.unwrap();
        let auth = fake
            .calls()
            .into_iter()
            .find(|c| c["method"] == "authenticate")
            .unwrap();
        assert_eq!(auth["params"], json!({"methodId": "key"}));
        host.stop().await;

        // Grok lists only its own sign-in method, and still takes the methods it does not list. The key set in `[acp.env]`
        // reaches the process, so it picks the API-key method too.
        let fake = Fake::new();
        let mut keyed_in_manifest = acme_like_grok();
        keyed_in_manifest
            .env
            .push(("ACME_API_KEY".into(), "synthetic".into()));
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            keyed_in_manifest,
            mpsc::unbounded_channel().0,
        );
        let unlisted = settings(
            &fake,
            fake.env(
                "{}",
                &[
                    ("FAKE_NEEDS_AUTH", "1"),
                    ("FAKE_AUTH_METHODS", r#"[{"id": "acme.example"}]"#),
                ],
            ),
        );
        host.start_thread("acme", &unlisted).await.unwrap();
        assert_eq!(
            fake.methods(),
            [
                "initialize",
                "session/new",
                "authenticate",
                "session/new",
                "session/set_model"
            ]
        );
        assert_eq!(fake.calls()[2]["params"], json!({"methodId": "key"}));
        host.stop().await;

        // A refused sign-in while loading a saved session is no sign the session is gone.
        let fake = Fake::new();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            acme_like_grok(),
            mpsc::unbounded_channel().0,
        );
        let refused_login = settings(
            &fake,
            fake.env(
                "{}",
                &[("FAKE_NEEDS_AUTH", "1"), ("FAKE_AUTH_REFUSED", "1")],
            ),
        );
        let refused = host.resume_thread("saved-1", &refused_login).await;
        let Err(HostError::Failed(words)) = &refused else {
            panic!("{refused:?}")
        };
        assert!(!crate::continuity::missing(words), "{words}");
        assert!(
            words.starts_with("authenticate with cached was refused"),
            "{words}"
        );
        host.stop().await;

        // A cached login that never answers fails the start, well before the request timeout.
        let fake = Fake::new();
        let mut patient = acme_like_grok();
        patient.request_timeout = Duration::from_secs(60);
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            patient,
            mpsc::unbounded_channel().0,
        );
        let hangs = settings(
            &fake,
            fake.env("{}", &[("FAKE_NEEDS_AUTH", "1"), ("FAKE_AUTH_HANGS", "1")]),
        );
        let refused = tokio::time::timeout(
            AUTH_WAIT + Duration::from_secs(5),
            host.start_thread("acme", &hangs),
        )
        .await
        .expect("bounded by the authenticate wait, not the request timeout");
        assert!(
            matches!(&refused, Err(HostError::Failed(m)) if m.starts_with("authenticate with cached: no answer in 15s")),
            "{refused:?}"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_model_refused_on_a_loaded_session_is_not_a_missing_session() {
        let fake = Fake::new();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            acme_like_grok(),
            mpsc::unbounded_channel().0,
        );
        let s = settings(&fake, fake.env("{}", &[("FAKE_SET_MODEL_FAILS", "1")]));
        let refused = host.resume_thread("saved-1", &s).await;
        let Err(HostError::Failed(words)) = &refused else {
            panic!("{refused:?}")
        };
        // "does not exist" would read as a lost session, and the runner would start the thread over.
        assert!(!crate::continuity::missing(words), "{words}");
        assert!(words.contains("session/set_model"), "{words}");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_load_left_unanswered_after_its_replay_is_open_once_the_replay_is_quiet() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let quiet = acme_with(
            r#"args = ["acp"]"#,
            "resume = \"load\"\npermission = \"turn\"\nload_idle_s = 1",
        );
        let host = AcpHost::new("acme", "acme", &fake.program, quiet, tx);
        let s = settings(&fake, fake.env("{}", &[]));
        // The request timeout is 10 s: well before it, the replay's quiet second opens the session.
        let opened =
            tokio::time::timeout(Duration::from_secs(6), host.resume_thread("quiet-1", &s))
                .await
                .expect("loaded on the quiet replay, not the request timeout");
        assert_eq!(opened.unwrap(), "quiet-1");
        assert!(rx.try_recv().is_err(), "the replay is no turn's");
        assert!(
            host.0.loading.lock().unwrap().is_empty(),
            "nothing is left watching the session"
        );
        // The session takes turns; an answered load is open on its answer as before.
        host.start_turn("quiet-1", "hi").await.unwrap();
        let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert_eq!(texts(&events, "message"), ["Hello there"]);
        assert_eq!(host.resume_thread("saved-1", &s).await.unwrap(), "saved-1");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_saved_session_is_never_loaded_on_a_cli_that_sends_its_history_after_the_answer() {
        let late = |minimum: &str| {
            acme_with(
                r#"args = ["acp"]"#,
                &format!("resume = \"load\"\npermission = \"turn\"\n{minimum}"),
            )
        };
        let turn = |host: AcpHost, mut rx: mpsc::UnboundedReceiver<Value>, sid: &'static str| async move {
            host.start_turn(sid, "hi").await.unwrap();
            let events = until(&mut rx, &["turn_completed", "turn_failed"]).await;
            host.stop().await;
            events
        };
        // Why: on an agent that answers the load first, history it sends after reaches the next turn unmarked.
        let fake = Fake::new();
        let (tx, rx) = mpsc::unbounded_channel();
        let host = AcpHost::new("acme", "acme", &fake.program, late(""), tx);
        let s = settings(&fake, fake.env("{}", &[("FAKE_VERSION", "0.60.0")]));
        host.resume_thread("late-1", &s).await.unwrap();
        let events = turn(host, rx, "late-1").await;
        assert!(
            texts(&events, "delta").concat().contains("old history"),
            "the hazard load_minimum guards: {events:?}"
        );

        // Below load_minimum, or at a version it cannot read, the load is refused before it is sent, keeping the
        // conversation for an updated CLI (no missing-session words).
        for version in ["0.60.0", "0.67.9", "not a version"] {
            let fake = Fake::new();
            let (tx, mut rx) = mpsc::unbounded_channel();
            let spec = late("load_minimum = \"0.68.0\"");
            let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
            let s = settings(&fake, fake.env("{}", &[("FAKE_VERSION", version)]));
            let refused = host
                .resume_thread("late-1", &s)
                .await
                .unwrap_err()
                .to_string();
            assert!(
                refused.contains("update it to 0.68.0 or newer"),
                "{refused}"
            );
            assert!(!crate::continuity::missing(&refused), "{refused}");
            assert!(
                !fake.methods().iter().any(|m| m == "session/load"),
                "{version}: no load was sent"
            );
            assert!(
                rx.try_recv().iter().all(|e| e["kind"] != "delta"),
                "{version}: no history reached anything"
            );
            host.stop().await;
        }

        // At the minimum, the saved session opens, and its history stays out of the next answer.
        let fake = Fake::new();
        let (tx, rx) = mpsc::unbounded_channel();
        let host = AcpHost::new(
            "acme",
            "acme",
            &fake.program,
            late("load_minimum = \"0.68.0\""),
            tx,
        );
        let s = settings(&fake, fake.env("{}", &[("FAKE_VERSION", "0.68.0")]));
        assert_eq!(host.resume_thread("saved-1", &s).await.unwrap(), "saved-1");
        assert_eq!(fake.methods().last().unwrap(), "session/load");
        let events = turn(host, rx, "saved-1").await;
        assert_eq!(texts(&events, "message"), ["Hello there"]);
        assert!(!texts(&events, "delta").concat().contains("old history"));
    }

    #[tokio::test]
    async fn a_message_mid_turn_reaches_the_running_turn() {
        let fake = Fake::new();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let steering = acme_with(
            r#"args = ["acp"]"#,
            "resume = \"load\"\npermission = \"turn\"\nsteer_method = \"_x.ai/interject\"",
        );
        let host = AcpHost::new("acme", "acme", &fake.program, steering, tx);
        assert!(host.can_steer());
        let thread = host
            .start_thread("acme", &settings(&fake, fake.env("{}", &[])))
            .await
            .unwrap();
        let turn = host.start_turn(&thread, "wait").await.unwrap();
        host.steer(&thread, &turn, "also this").await.unwrap();
        let events = until(&mut rx, &["delta"]).await;
        assert_eq!(
            texts(&events, "delta"),
            ["read: also this"],
            "the running turn read it"
        );
        // Read once the agent answered the steer: it logged the prompt before it.
        let prompt = fake
            .calls()
            .into_iter()
            .find(|c| c["method"] == "session/prompt")
            .unwrap();
        assert_eq!(
            prompt["params"]["_meta"],
            json!({"promptId": turn, "requestId": turn}),
            "the prompt is named by its turn, which xAI's turn_completed names back"
        );
        let interject = fake
            .calls()
            .into_iter()
            .find(|c| c["method"] == "_x.ai/interject")
            .unwrap();
        assert_eq!(
            interject["params"],
            json!({"sessionId": thread, "text": "also this"})
        );
        // Not queued, or for a turn that is not the one running: the runner gives it the next turn.
        assert!(matches!(
            host.steer(&thread, &turn, "not now").await,
            Err(HostError::SteerRefused(_))
        ));
        assert!(matches!(
            host.steer(&thread, "another-turn", "late").await,
            Err(HostError::SteerRefused(m)) if m == "the acme agent turn has ended"
        ));
        host.interrupt(&thread).await.unwrap();
        until(&mut rx, &["turn_completed", "turn_failed"]).await;
        assert!(matches!(
            host.steer(&thread, &turn, "after").await,
            Err(HostError::SteerRefused(_))
        ));
        assert_eq!(
            fake.methods()
                .iter()
                .filter(|m| *m == "_x.ai/interject")
                .count(),
            2,
            "nothing was sent for a turn that was not running"
        );
        host.stop().await;
    }
}
