//! The Claude Code host: one Claude session per bot thread, run by a `claude -p` process. The prompt goes in on stdin as
//! a stream-json user message and stdin stays open for steers; `--replay-user-messages` echoes each message as Claude
//! reads it, so a `result` ends the runner's turn only when no steer is unread and no background task of the session
//! still runs. Claude stays up for its background tasks either way; open stdin lets a follow-up in meanwhile. Steers
//! go in as T3 Code sends them: a user message with priority "next", behind a `background_tasks` control request for
//! each subagent the bot runs in the foreground. Stops go in as the Agent SDK sends them: an `interrupt` request.
//!
//! With the runner's session keeper (crate::keeper, `with_keeper`) the process outlives the turn, as T3 Code's Claude
//! adapter keeps its streaming-input query: the thread's next turn is the next user message on the same stdin. Whether
//! it goes on there is decided once, as the turn takes the process and before its token is lent (`reuse`): the turn
//! would start Claude the same way (`fingerprint`: its command line with model and effort, environment, whether it has
//! a hub token, folder by path and inode, background wait, and a plan login's plan at its sign-in's revision), the
//! process still runs, a plan login's sign-in file is still the one Claude started on, and Claude runs nothing beyond
//! what it ran at its system init, nothing was added to its session's transcript that it did not say (a person's
//! `claude --resume` in a terminal), and the `claude` it was started as is still the same program (an update did not
//! replace it). Any other is stopped then, and the turn starts cold. Once the prompt is queued a death is a crash: the
//! turn fails, and nothing is sent again. A turn stopped on Claude's interrupt never keeps the process: Claude is
//! closed once it has answered the stop, and the next turn resumes the session before the stop's abort rows when they
//! follow a finished answer, else with them (`resume_from`). Between turns it reads HUB_TOKEN from a
//! blanked token file (crate::warm), blanked or removed whenever it is stopped, and nothing reads what it says. A full
//! Claude login's turn home stays while it runs (model_subscriptions::keep_home), and gets each new token as every home
//! of that plan does. Without a keeper, or once a turn cannot keep it, stdin closes when the turn is over and the
//! process exits.
//!
//! Not kept: a turn with a credential file (each attempt's own), one that leaves any process under Claude beyond what
//! it ran at its system init (its MCP servers and what they ran) or whose process table cannot be read whole, one whose
//! Claude did not echo the prompt by the id it was written with, and one whose Claude said something before that echo
//! (work of its own, which no turn may take for its answer). Claude naming another session than the thread's before
//! or in that echo fails the turn. Nor is one kept that ends with background work running: it ends only once that work
//! has, or on its wait with Claude killed, so T3 Code's pin of a kept process for its background work is not here. A
//! turn with a granted tool reached through the hub's tool proxy starts cold each time: the proxy token is each
//! attempt's own. The process-tree check is best effort: a job one of Claude's helpers starts after it reads the lease
//! Claude holds then, which is that same bot's on that same thread.
//!
//! Whatever the turn started and left running is stopped (crate::turn_sweep) once the turn is over, except the kept
//! Claude with all it runs, and the shells a turn that ended on its wait keeps.

use std::collections::{HashMap, HashSet};
use std::io::{Read, Seek, SeekFrom};
use std::process::Stdio;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;
use tokio::process::{Child, ChildStdin, ChildStdout};
use tokio::sync::{mpsc, oneshot, watch};
use tokio::time::Instant;

use super::{
    event, failed, hub_mcp_server_by_name, is_auth_retryable, is_limit, shell_outside_actions,
    shell_reads_only, tool_summary, Events, HostError, Settings,
};
use crate::keeper::{Held, Inputs, Keeper, Session};
use crate::run_diagnostics::clip_command;
use crate::util::{iso, log, py_dumps, text_of};

pub mod listed;
mod process;
pub(crate) use process::{ends_turn, ClaudeProcess, TurnUsage};

pub const STREAM_ARGS: &[&str] = &[
    "--input-format",
    "stream-json",
    "--replay-user-messages",
    "--output-format",
    "stream-json",
    "--verbose",
    "--include-partial-messages",
];
/// Claude Code's refusal of bypassPermissions as root, which it explains only on stderr (T3 Code ClaudeAdapterV2.ts).
const ROOT_REFUSAL: &str =
    "--dangerously-skip-permissions cannot be used with root/sudo privileges for security reasons";
const EFFORTS: &[&str] = &["low", "medium", "high", "xhigh", "max"];
const STOP_TIMEOUT: Duration = Duration::from_secs(10);
/// How long a stopped turn has to end on Claude's own interrupt before its process is closed and killed.
const INTERRUPT_GRACE: Duration = if cfg!(test) {
    Duration::from_secs(2)
} else {
    Duration::from_secs(10)
};
/// How long a kept Claude has to echo a turn's prompt before it is stopped and the turn fails: no output before the
/// echo is the turn's, so without one the turn would wait on nothing.
const ECHO_WAIT: Duration = if cfg!(test) {
    Duration::from_secs(2)
} else {
    Duration::from_secs(120)
};
/// How long a turn waits, after a `result`, with a steer unread and nothing at all on stdout.
pub const STEER_READ_TIMEOUT_S: u64 = 120;
/// How long a turn waits for Claude's `result` after Claude reported a usage limit and did no further model work.
const LIMIT_SETTLE: Duration = if cfg!(test) {
    Duration::from_millis(500)
} else {
    Duration::from_secs(20)
};
const STEER_MIN_VERSION: (u64, u64, u64) = (2, 1, 296);
/// The first Claude Code with `--effort`; an older one refuses the whole command for an unknown option. Every other
/// flag `argv` passes is as old as the manifest's `[version] minimum` (runner-rs/harnesses/claude-code.toml).
const EFFORT_MIN_VERSION: (u64, u64, u64) = (2, 1, 38);
/// The first Claude Code with `--thinking-display` (2.1.92 lacks it). Print mode reads the display from this flag only.
const THINKING_DISPLAY_MIN_VERSION: (u64, u64, u64) = (2, 1, 94);
/// The first Claude Code with `--name` (2.1.76, found in its published `cli.js`): named, a new session is not titled by
/// a model request of Claude Code's own.
const NAME_MIN_VERSION: (u64, u64, u64) = (2, 1, 76);
/// How long `claude --version` may take, in the readiness probe and at a turn's first start: T3 Code's 20 s
/// (ClaudeProvider.ts `CLAUDE_VERSION_CHECK_TIMEOUT_MS`). A slow start read as no version turns its features off.
pub const VERSION_WAIT: Duration = Duration::from_secs(20);
/// The tool-call limit of the `tico` MCP server, T3 Code's for its own server (`CLAUDE_T3_MCP_TOOL_TIMEOUT_MS`). For
/// this stdio server it raises Claude Code's 30-minute idle limit to 65 minutes and lowers its wall-clock limit (about
/// 28 hours when unset) to the same.
const TICO_MCP_TOOL_TIMEOUT_MS: u64 = 65 * 60 * 1_000;
/// The tools that start a subagent: `Agent`, called `Task` by older Claude Code.
const AGENT_TOOLS: &[&str] = &["Agent", "Task"];
/// The tools whose every call keeps running in the background.
const BACKGROUND_TOOLS: &[&str] = &["Monitor"];
/// How often a turn still thinking says so (`ClaudeHost::thinking_signal`): an empty `thought` delta, never the thinking
/// itself, so the chat reads "Thinking" instead of the last tool while the model is quiet.
const THOUGHT_EVERY: Duration = Duration::from_secs(10);

/// Whether a call is reported as soon as the model starts writing it (its stream's `content_block_start`), before its
/// input has streamed: one whose report needs nothing from its input. A shell's label and its outside actions are read
/// from its command, a subagent's from its type and a skill's from its name, so those wait for the whole call.
fn starts_before_input(name: &str) -> bool {
    !name.is_empty()
        && name != "Bash"
        && name != "Skill"
        && !AGENT_TOOLS.contains(&name)
        && !BACKGROUND_TOOLS.contains(&name)
}
pub const RESTORING: &str =
    "Saved provider session is unavailable; restoring this conversation's context.";

/// The version on Claude Code's own `--version` line, `2.1.326 (Claude Code)`, and nothing else: a launcher or wrapper
/// in front of it (`npx`, `op run --`) that answers with its own number never decides which flags a turn passes.
pub fn own_version(text: &str) -> Option<(u64, u64, u64)> {
    static R: OnceLock<regex::Regex> = OnceLock::new();
    let r = R.get_or_init(|| {
        regex::Regex::new(r"(?mi)(?:^|\s)(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?[ \t]+\(Claude Code\)").unwrap()
    });
    let c = r.captures(text)?;
    Some((c[1].parse().ok()?, c[2].parse().ok()?, c[3].parse().ok()?))
}

/// The Claude models a turn may name, each with the oldest Claude Code that runs it (none: any release at the manifest's
/// `[version] minimum`). Taken from T3 Code's model manifest, `providers.claudeAgent.models` in
/// apps/server/src/provider/model-manifest.json at pingdotgg/t3code b3b67b31860d (2026-11-28; MIT, Copyright (c) 2026
/// T3 Tools Inc.), plus Opus 5.6 and Sonnet 5.6 (2026-12-21, Claude Code 2.1.354).
pub const MODELS: &[(&str, Option<(u64, u64, u64)>)] = &[
    ("claude-opus-5-6", Some((2, 1, 354))),
    ("claude-sonnet-5-6", Some((2, 1, 354))),
    ("claude-opus-5-5", Some((2, 1, 280))),
    ("claude-sonnet-5-5", Some((2, 1, 284))),
    ("claude-fable-5-2", Some((2, 1, 321))),
    ("claude-fable-5-1", Some((2, 1, 257))),
    ("claude-fable-5", Some((2, 1, 169))),
    ("claude-opus-5", Some((2, 1, 219))),
    ("claude-opus-4-8", Some((2, 1, 154))),
    ("claude-opus-4-7", Some((2, 1, 111))),
    ("claude-opus-4-6", None),
    ("claude-opus-4-5", None),
    ("claude-sonnet-5", None),
    ("claude-sonnet-4-6", None),
    ("claude-haiku-5-5", Some((2, 1, 293))),
    ("claude-haiku-4-5", None),
];

/// The models in MODELS that the Claude Code whose `--version` line is `version` can run, as T3 Code hides the ones
/// the installed CLI cannot. A line that is not Claude Code's own (a wrapper's) or none hides nothing: a turn on a
/// model the CLI cannot run is refused, and `needs_update` names the fix.
pub fn models(version: &str) -> Vec<String> {
    let own = own_version(version);
    MODELS
        .iter()
        .filter(|(_, min)| match (own, min) {
            (Some(v), Some(min)) => v >= *min,
            _ => true,
        })
        .map(|(slug, _)| slug.to_string())
        .collect()
}

/// Claude Code's refusal of a model its release cannot run, as T3 Code reads it (ClaudeAdapterV2.ts
/// CLAUDE_UNSUPPORTED_VERSION_ERROR): the reported and the required version.
fn unsupported_version(error: &str) -> Option<((u64, u64, u64), (u64, u64, u64))> {
    static R: OnceLock<regex::Regex> = OnceLock::new();
    let r = R.get_or_init(|| {
        regex::Regex::new(r"(?m)^API Error: 400 Claude Code (\d+)\.(\d+)\.(\d+) does not support this model; version (\d+)\.(\d+)\.(\d+) or newer is required\.").unwrap()
    });
    let c = r.captures(error.trim())?;
    let n = |i: usize| c[i].parse::<u64>().ok();
    Some(((n(1)?, n(2)?, n(3)?), (n(4)?, n(5)?, n(6)?)))
}

fn dotted((a, b, c): (u64, u64, u64)) -> String {
    format!("{a}.{b}.{c}")
}

/// What a turn refused with Claude Code's "does not support this model" 400 says instead: update Claude Code, followed
/// by Claude Code's own line, which the server reads as a refused request (backend/login_holds.py `_REFUSED_RE`) on a
/// turn also flagged limited. When the computer's own Claude Code (`installed`, its `--version` line) already meets the
/// requirement and the refusal names an older release, the version was likely rewritten on the way (an API endpoint or
/// a proxy), and an update would not help (as T3 Code says it).
pub fn needs_update(error: &str, installed: &str) -> Option<String> {
    let (reported, required) = unsupported_version(error)?;
    let advice = match own_version(installed) {
        Some(own) if own >= required && reported < own => format!(
            "This computer runs Claude Code {}, but the refusal names Claude Code {}: an API endpoint or a proxy in \
             front of it may have rewritten the version, and updating Claude Code will not fix that.",
            dotted(own),
            dotted(reported)
        ),
        _ => format!(
            "Update Claude Code on this computer: version {} cannot run this model, which needs {} or newer.",
            dotted(reported),
            dotted(required)
        ),
    };
    Some(format!("{advice} Claude Code said: {}", error.trim()))
}

/// `claude --version` (or `--help`); "" when it cannot be read.
pub async fn installed_version(cmd: &[String], flag: &str) -> String {
    let run = crate::isolation::command(&cmd[0])
        .args(&cmd[1..])
        .arg(flag)
        .stdin(Stdio::null())
        .kill_on_drop(true)
        .output();
    match tokio::time::timeout(VERSION_WAIT, run).await {
        Ok(Ok(out)) if out.status.success() => {
            let stdout = String::from_utf8_lossy(&out.stdout).to_string();
            let text = if stdout.is_empty() {
                String::from_utf8_lossy(&out.stderr).to_string()
            } else {
                stdout
            };
            text.trim().to_string()
        }
        _ => String::new(),
    }
}

pub fn effort_for(effort: Option<&str>) -> Option<String> {
    let e = effort.unwrap_or_default().trim().to_lowercase();
    EFFORTS.contains(&e.as_str()).then_some(e)
}

/// `--model`, or None for Claude's default: the registry's defaults name a Codex model Claude would refuse.
pub fn model_for(model: Option<&str>) -> Option<String> {
    let m = model.unwrap_or_default().trim();
    if m.is_empty() || m == "default" || m.to_lowercase().starts_with("gpt-") {
        return None;
    }
    Some(m.to_string())
}

fn count(u: &Value, key: &str) -> i64 {
    super::int_of(&u[key])
}

/// (input, output) from a Claude usage object; cached prompt tokens count as input.
pub fn usage_tokens(usage: &Value) -> (i64, i64) {
    let inp = count(usage, "input_tokens")
        + count(usage, "cache_creation_input_tokens")
        + count(usage, "cache_read_input_tokens");
    (inp, count(usage, "output_tokens"))
}

/// A model request's usage from a stream-json line: (its message id, when the line names one; uncached input with cache
/// writes, cache reads, output, and the cache writes alone). `message_start` and each content block's `assistant` line
/// carry the request's usage so far; the `message_delta` that ends it names no id and carries the final output count.
fn request_usage(msg: &Value) -> Option<(Option<&str>, [i64; 4])> {
    let ev = &msg["event"];
    let (id, u) = match (
        msg["type"].as_str()?,
        ev["type"].as_str().unwrap_or_default(),
    ) {
        ("assistant", _) => (msg["message"]["id"].as_str(), &msg["message"]["usage"]),
        ("stream_event", "message_start") => {
            (ev["message"]["id"].as_str(), &ev["message"]["usage"])
        }
        ("stream_event", "message_delta") => (None, &ev["usage"]),
        _ => return None,
    };
    let cached = count(u, "cache_read_input_tokens");
    let tokens = [
        usage_tokens(u).0 - cached,
        cached,
        count(u, "output_tokens"),
        count(u, "cache_creation_input_tokens"),
    ];
    tokens[..3]
        .iter()
        .any(|n| *n > 0)
        .then_some((id.filter(|id| !id.is_empty()), tokens))
}

/// A user message for stdin. `priority` "next" is a steer: Claude reads it as soon as the calls in flight end, with
/// their output kept ("now" would cancel them and report them to the model as the user refusing them).
pub fn user_line(mid: &str, text: &str, priority: Option<&str>) -> String {
    let mut msg = json!({"type": "user", "uuid": mid, "message": {"role": "user", "content": [{"type": "text", "text": text}]}});
    if let Some(p) = priority {
        msg["priority"] = json!(p);
    }
    py_dumps(&msg) + "\n"
}

/// The stream-json control request that moves the foreground task one tool call started (a subagent) to the
/// background, as the Agent SDK's `backgroundTasks(toolUseId)` sends it: the call returns at once and the task goes on.
pub fn background_line(request_id: &str, tool_use_id: &str) -> String {
    py_dumps(&json!({"type": "control_request", "request_id": request_id,
                     "request": {"subtype": "background_tasks", "tool_use_id": tool_use_id}}))
        + "\n"
}

/// The stream-json control request that interrupts the running turn, as the Agent SDK's `interrupt()` sends it.
/// `cancel_queued` drops the follow-ups Claude has not started on too (older Claude Code ignores it).
pub fn interrupt_line(request_id: &str) -> String {
    py_dumps(&json!({"type": "control_request", "request_id": request_id,
                     "request": {"subtype": "interrupt", "cancel_queued": true}}))
        + "\n"
}

pub(crate) fn voice_delta(frame: &Value) -> Option<&str> {
    let event = &frame["event"];
    (frame["type"] == "stream_event"
        && frame["parent_tool_use_id"].is_null()
        && event["type"] == "content_block_delta"
        && event["delta"]["type"] == "text_delta")
        .then(|| event["delta"]["text"].as_str())
        .flatten()
        .filter(|text| !text.is_empty())
}

#[derive(Clone)]
pub(crate) struct Thread {
    settings: Settings,
    started: bool,
    fork_from: Option<String>,
    session_id: Option<String>,
    /// The saved session was not on this computer and the thread restarted as a new one under the same id.
    restored: bool,
}

/// One process's stdin: what is still to write, whether it takes more, and which messages Claude has not read.
struct Pipe {
    lines: mpsc::UnboundedSender<Option<String>>,
    open: bool,
    first: String,
    unread: HashSet<String>,
    order: Vec<String>,
    /// The follow-ups written after the prompt, in order: a restart of a missing session writes them again.
    followups: Vec<String>,
    /// What the session had spent, by Claude's own cumulative count, before this process's next `result`: the
    /// transcript's last `cost-state` when the process started (Claude restores it on `--resume`, a fork's too), then
    /// each `result`'s. None when that start is not known.
    cost: Option<Spent>,
    awaiting: Option<Instant>,
    timed_out: bool,
    /// Claude reported a usage limit: unless model work follows, the turn ends here, `result` or not.
    limit_at: Option<Instant>,
    limit_text: Option<String>,
    /// The session's own background tasks still running (subagents, shells, monitors), from Claude's last
    /// `background_tasks_changed`. Claude stays up until they end, so stdin stays open for steers meanwhile.
    background: usize,
    /// A `result` read every message written: once no background task runs, the turn is over.
    answered: bool,
    stopper: super::Stopper,
    /// The held background tasks as Claude last listed them.
    held: Vec<Value>,
    /// The tool call that started each background task, by task id (`task_started`).
    task_calls: HashMap<String, String>,
    /// Since when the answered turn has waited on nothing but background shells, with no model work.
    idle_since: Option<Instant>,
    /// How long it may (Settings::background_wait).
    wait: Option<Duration>,
    /// Claude's pid, for finding its shells.
    pid: Option<u32>,
    /// The id of the interrupt request a stop sent: the turn's `result`, or Claude's answer to it, closes stdin.
    interrupting: Option<String>,
    /// The token file the process reads HUB_TOKEN from, when it may be kept.
    lease: Option<Arc<crate::warm::LeaseToken>>,
    /// The turn ended on its wait: Claude was killed so its shells run on, and these are the ones kept.
    kept: Option<Vec<Value>>,
    /// Claude runs under a reaping parent that writes its shells' exit codes here.
    reaping: Option<std::path::PathBuf>,
    /// The process may be kept for the thread's next turn: the turn's end leaves stdin open.
    keep: bool,
    /// The turn is over and its process is kept (`end`).
    done: bool,
    /// Stdin was closed.
    shut: bool,
}

impl Pipe {
    /// Writes a follow-up message after the prompt; Claude has not read it until it replays it.
    fn follow_up(&mut self, text: &str, priority: Option<&str>) {
        let mid = uuid::Uuid::new_v4().to_string();
        self.unread.insert(mid.clone());
        self.order.push(mid.clone());
        self.followups.push(text.to_string());
        self.answered = false;
        let _ = self.lines.send(Some(user_line(&mid, text, priority)));
    }

    /// Closes stdin: a process whose stdin is closed is never kept, whenever it is closed.
    fn close(&mut self) {
        self.open = false;
        self.keep = false;
        self.done = false;
        if !self.shut {
            self.shut = true;
            let _ = self.lines.send(None);
        }
    }

    /// Stops the process now: its token revoked first, so nothing it still runs reads it, then its stdin closed and it
    /// signalled; killed with its group at once when the token could not be blanked.
    fn kill(&mut self) {
        let grace = self.lease.as_ref().map_or(STOP_TIMEOUT, |l| l.revoke());
        self.close();
        self.stopper.terminate(grace);
    }

    /// The turn is over with nothing of it left unread: a process that may be kept takes no more input and stays up
    /// with its stdin open; any other has its stdin closed and exits. So does one sent a stop, as T3 Code closes its
    /// query after the interrupt: what the stopped turn left half done (input Claude queued, a subagent) would carry
    /// into the next one, and the next turn resumes the session fresh (`resume_from`).
    fn end(&mut self) {
        if self.keep && self.interrupting.is_none() {
            self.open = false;
            self.done = true;
        } else {
            self.close();
        }
    }

    /// Ends the turn once it is over: every message read and answered, and no background task left.
    fn close_if_done(&mut self) {
        if self.answered && self.background == 0 && self.unread.is_empty() {
            self.end();
        }
    }

    /// The bot answered and nothing is left but shells it started in the background: no subagent works, no
    /// follow-up is unread. Not once stopped: a stop ends the shells too.
    fn only_waiting(&self) -> bool {
        self.open
            && self.interrupting.is_none()
            && self.answered
            && self.unread.is_empty()
            && self.background > 0
            && self.held.iter().all(is_shell)
    }

    /// When the turn stops waiting on its shells, if it only waits on them.
    fn wait_deadline(&self) -> Option<Instant> {
        self.idle_since
            .zip(self.wait)
            .map(|(since, wait)| since + wait)
    }
}

/// Claude's stdin, which each turn's writer shares while the process lasts.
type Stdin = Arc<tokio::sync::Mutex<Option<ChildStdin>>>;

/// How long a kept Claude has to exit once its stdin closed before it is stopped.
const CLOSE_WAIT: Duration = Duration::from_secs(5);

/// A running Claude: its stream, its stderr, and what a later turn of its thread needs to go on in it.
struct Live {
    stdin: Stdin,
    stdout: crate::lines::Lines<ChildStdout>,
    stopper: super::Stopper,
    exited: watch::Receiver<Option<i32>>,
    stderr: crate::run_diagnostics::Stderr,
    sink: super::StderrSink,
    /// What its stderr is masked of: each turn's secrets are added as it goes on in it.
    scrub: Arc<crate::redact::Redactor>,
    /// The process the runner started: Claude, or the reaping parent it runs under (`reaping`).
    pid: Option<u32>,
    reaping: Option<std::path::PathBuf>,
    /// The turn mark it and all it starts carry (crate::turn_sweep), and the scope stem it was launched under.
    mark: String,
    _live_mark: crate::turn_sweep::LiveMark,
    stem: Option<String>,
    /// Every process it started, followed even out of its group and session (crate::turn_sweep::Tracking).
    tracking: Option<Arc<Mutex<crate::turn_sweep::Tracking>>>,
    thread: String,
    /// What it was started with (`fingerprint`); None when it is not to be kept.
    key: Option<Inputs>,
    /// The session it runs, once Claude said (its system init).
    session: Option<String>,
    /// Claude's own count of the session's spend after its last `result` (Pipe::cost).
    cost: Option<Spent>,
    /// The token file it reads HUB_TOKEN from (crate::warm), when it may be kept; a stop gives it STOP_TIMEOUT once
    /// the file is blanked.
    lease: Option<Arc<crate::warm::LeaseToken>>,
    /// The scope it was launched in where turns are limited (crate::turn_limits::launch_unit).
    unit: Option<String>,
    /// A plan login's turn home, held while it runs, and the digest of the sign-in it held when Claude started.
    plan: Option<crate::model_subscriptions::KeptHome>,
    signed: Option<String>,
    /// Its output ended, or it began work no turn reads.
    closed: bool,
    /// Everything Claude ran, at any depth, when it said it was up (its system init): its MCP servers and what they
    /// run. A process under Claude at a turn's end beyond these is the turn's own work. None when it could not be read.
    helpers: Option<HashSet<u32>>,
    /// Left running on purpose when dropped: the reaping parent of the shells a turn kept.
    spare: bool,
    /// The command it was started as (`replaced`).
    argv0: String,
    /// The uuid of each of the session's own messages it emitted (`missed_transcript`).
    emitted: HashSet<String>,
    /// Its HOME, under which Claude keeps the session's transcript (`transcript`).
    home: String,
    /// The PATH `program` was found on, and the real path of the program it was started as, when it could be read.
    path: String,
    program: Option<std::path::PathBuf>,
}

impl Live {
    /// Why it may not take another turn (`Session::alive`), or None when it may: its output ended, it exited, its plan
    /// login was signed in again, what runs under it cannot be read or grew past its helpers, its program was replaced,
    /// or it missed writing a message to the session's transcript.
    fn unfit(&self) -> Option<&'static str> {
        if self.closed {
            return Some("closed");
        }
        if !self.running() {
            return Some("exited");
        }
        if !self
            .plan
            .as_ref()
            .is_none_or(|plan| plan.sign_in().is_some_and(|s| Some(s) == self.signed))
        {
            return Some("signed_in_again");
        }
        let Some(helpers) = &self.helpers else {
            return Some("helpers_unknown");
        };
        match descendants(self.pid, self.reaping.as_deref()) {
            None => return Some("helpers_unknown"),
            Some(now) if !now.is_subset(helpers) => return Some("helper_running"),
            Some(_) => {}
        }
        if self.replaced() {
            return Some("replaced");
        }
        if self.missed_transcript() {
            return Some("missed_transcript");
        }
        None
    }

    fn attach(&self, tx: Option<Events>) {
        self.sink.attach(tx);
    }

    fn running(&self) -> bool {
        self.exited.borrow().is_none()
    }

    /// An update replaced the program it was started as (T3 Code's claudeProgramWasReplaced): one that cannot be
    /// read now or then is not.
    fn replaced(&self) -> bool {
        let now = self
            .program
            .as_ref()
            .and_then(|_| program_of(&self.argv0, &self.path));
        matches!((&self.program, now), (Some(then), Some(now)) if *then != now)
    }

    /// Its session's transcript may hold messages it never emitted, after the last one it did: someone else (a
    /// person's `claude --resume`) went on in the session, and a turn here would fork or write over that. As T3 Code's
    /// liveProcessMissedTranscriptMessages, except that what cannot be told counts as missed: a transcript not found
    /// or not read, or one whose last 32 MiB hold none of its messages (a terminal may have added more than that).
    /// A cold start costs a few seconds; a turn on a stale process loses the person's work. One that emitted nothing
    /// of the session has nothing to compare and is not held to it.
    fn missed_transcript(&self) -> bool {
        if self.emitted.is_empty() {
            return false;
        }
        let Some(path) = self
            .session
            .as_deref()
            .and_then(|session| transcript_in(&self.home, session))
        else {
            return true;
        };
        for max in [TRANSCRIPT_TAIL, TRANSCRIPT_WIDE_TAIL] {
            let Some((lines, whole)) = tail_lines(&path, max) else {
                return true;
            };
            if let Some(missed) = unseen_after(&lines, &self.emitted) {
                return missed;
            }
            if whole {
                break;
            }
        }
        true
    }

    /// Its exit code, once it has exited.
    async fn exit_code(&self) -> i32 {
        super::exit(self.exited.clone()).await.unwrap_or(-1)
    }

    /// What its turns may have left running, it and all it runs aside when `spare` names it (crate::turn_sweep).
    fn leftovers(&self, spare: bool) -> crate::turn_sweep::Turn {
        let (keep, keep_trees) = match (spare, self.pid) {
            (true, Some(pid)) => match self.reaping.as_deref().and_then(crate::reap::claude) {
                Some(claude) => (vec![pid], vec![claude]),
                None => (vec![], vec![pid]),
            },
            _ => (vec![], vec![]),
        };
        crate::turn_sweep::Turn {
            mark: self.mark.clone(),
            groups: self.pid.into_iter().collect(),
            cgroups: self
                .pid
                .and_then(|pid| crate::turn_limits::scope_dir(self.stem.as_deref(), pid))
                .into_iter()
                .collect(),
            keep,
            keep_trees,
            tracking: self.tracking.clone(),
        }
    }
}

/// Claude's adapter for the session keeper (crate::keeper): kept with its token blanked and its stderr going nowhere,
/// what it says meanwhile read by `between`. It reports no background work: a turn ends only once the session's
/// background tasks have, or ends on its wait with Claude killed, so a kept Claude has none left.
impl Session for Live {
    /// Up, with nothing said that no turn reads, a plan login's home still holding the sign-in Claude started on (a
    /// turn may have replaced it, and a process that may run on another account takes no other turn), and nothing
    /// running under Claude beyond what it ran at its init. Asked once as a turn takes it, before its token is lent.
    fn alive(&self) -> bool {
        self.unfit().is_none()
    }

    /// Its stderr is masked of the token before Claude can read it.
    fn lend(&self, token: &str) -> bool {
        if !token.is_empty() {
            self.scrub.add(&[token.to_string()]);
        }
        self.lease.as_ref().is_some_and(|l| l.lend(token))
    }

    fn park(self: Box<Self>, wanted: oneshot::Receiver<()>) -> crate::keeper::Parked {
        self.attach(None);
        Box::pin(async move { Box::new(between(*self, wanted).await) as Box<dyn Session> })
    }

    /// Its token blanked and its stdin closed, so Claude ends as it does after a turn and saves the session's spend;
    /// stopped if it does not exit in time, or killed with its group at once when its token could not be blanked (the
    /// token file is removed then). Then what its turns left running is stopped.
    fn stop(&self) -> crate::keeper::Stopping<'_> {
        Box::pin(async move {
            if self.lease.as_ref().is_some_and(|l| l.revoke().is_zero()) {
                self.stopper.terminate(Duration::ZERO);
            }
            if let Ok(mut stdin) = tokio::time::timeout(CLOSE_WAIT, self.stdin.lock()).await {
                drop(stdin.take());
            }
            if super::exit_within(self.exited.clone(), CLOSE_WAIT)
                .await
                .is_none()
            {
                self.stopper.terminate(CLOSE_WAIT);
                let _ = super::exit(self.exited.clone()).await;
            }
            let _ = crate::turn_sweep::finish(self.leftovers(false), "claude", None).await;
        })
    }

    /// SIGKILL to its group now (no grace), then until it has gone.
    fn kill(&self) -> crate::keeper::Kill {
        let (stopper, exited) = (self.stopper.clone(), self.exited.clone());
        Arc::new(move || {
            stopper.terminate(Duration::ZERO);
            let exited = exited.clone();
            Box::pin(async move {
                let _ = super::exit(exited).await;
            })
        })
    }

    fn into_any(self: Box<Self>) -> Box<dyn std::any::Any + Send> {
        self
    }
}

/// The cleanup no cancellation skips: a reader task aborted, or a turn dropped, mid-way drops the process it holds.
impl Drop for Live {
    fn drop(&mut self) {
        // Its token goes before it is signalled: what it runs may outlive it.
        if let Some(lease) = &self.lease {
            lease.revoke();
            let _ = std::fs::remove_dir_all(lease.folder());
        }
        if !self.spare && self.running() {
            self.stopper.terminate(Duration::ZERO);
        }
    }
}

/// What a kept Claude says between turns, until it is wanted back or its output ends. Claude says nothing then unless it
/// starts work of its own (a wakeup it scheduled): no turn would read that, so the process is not handed to another.
async fn between(mut live: Live, mut wanted: oneshot::Receiver<()>) -> Live {
    loop {
        // What it said goes first: a process handed back with a line unread would give it to the next turn.
        let line = tokio::select! {
            biased;
            line = live.stdout.next_line() => line,
            _ = &mut wanted => return live,
        };
        let Ok(Some(line)) = line else {
            live.closed = true;
            return live;
        };
        let Ok(msg) = serde_json::from_str::<Value>(line.trim()) else {
            continue;
        };
        if matches!(
            msg["type"].as_str(),
            Some("assistant" | "stream_event" | "user" | "result")
        ) {
            live.closed = true;
            return live;
        }
    }
}

/// Everything Claude runs now, at any depth: `pid` is the process the runner started, Claude's reaping parent when
/// `reaping`. None when Claude is not found among the running processes, or they cannot all be read.
fn descendants(pid: Option<u32>, reaping: Option<&std::path::Path>) -> Option<HashSet<u32>> {
    let claude = match reaping {
        Some(path) => crate::reap::claude(path),
        None => pid,
    }?;
    let parents = process_table()?;
    if !parents.contains_key(&claude) {
        return None;
    }
    let mut children: HashMap<u32, Vec<u32>> = HashMap::new();
    for (pid, parent) in parents {
        children.entry(parent).or_default().push(pid);
    }
    let (mut tree, mut next) = (HashSet::new(), vec![claude]);
    while let Some(pid) = next.pop() {
        for child in children.get(&pid).into_iter().flatten() {
            if tree.insert(*child) {
                next.push(*child);
            }
        }
    }
    Some(tree)
}

/// Whether `l` may take a turn of `thread_id` started with `key`: it runs that thread's session, started the same way.
/// Whether it is still fit to (`Live::alive`) is asked apart, once.
fn fits(l: &Live, thread_id: &str, t: &Thread, key: Option<&Inputs>) -> bool {
    l.thread == thread_id
        && key.is_some()
        && l.key.as_ref() == key
        && t.started
        && t.fork_from.is_none()
        && l.session.as_deref() == Some(session_of(thread_id, t).as_str())
}

/// The reaping parent's program and arguments up to the command it runs.
fn reaper(status: &std::path::Path) -> Vec<std::ffi::OsString> {
    let exe = std::env::current_exe().unwrap_or_else(|_| "tico-runner".into());
    vec![
        exe.into(),
        crate::reap::FLAG.into(),
        status.into(),
        "--".into(),
    ]
}

/// How much of a background command a kept shell carries.
const COMMAND_CHARS: usize = 300;

/// What a command that only watches CI waits for: `gh pr checks <n> --watch` a pull request's checks, `gh run watch
/// <id>` one workflow run. The hub's own check watch does the first without a process.
pub fn ci_watch(command: &str) -> Option<Value> {
    let words: Vec<&str> = command.split_whitespace().collect();
    let at = words
        .windows(2)
        .position(|w| w[0] == "gh" && (w[1] == "pr" || w[1] == "run"))?;
    let rest = &words[at + 1..];
    // One command, not a watch followed by more work.
    if rest
        .iter()
        .any(|w| ["&&", ";", "||", "|"].iter().any(|op| w.contains(op)))
    {
        return None;
    }
    let number = |from: &[&str]| {
        from.iter()
            .find(|w| !w.is_empty() && w.chars().all(|c| c.is_ascii_digit()))
            .and_then(|w| w.parse::<u64>().ok())
    };
    match rest {
        ["pr", "checks", args @ ..] if args.contains(&"--watch") => {
            number(args).map(|n| json!({"pr": n}))
        }
        ["run", "watch", args @ ..] => number(args).map(|n| json!({"run": n})),
        _ => None,
    }
}

/// A background task that is a command, not model work: a shell, or a monitor's command.
fn is_shell(task: &Value) -> bool {
    matches!(
        task["task_type"].as_str(),
        Some("local_bash") | Some("monitor")
    )
}

/// Every process's parent, by pid.
pub(crate) fn parents() -> HashMap<u32, u32> {
    read_parents().0
}

/// Every running process's parent, or None when any could not be read (one that exits meanwhile aside).
fn process_table() -> Option<HashMap<u32, u32>> {
    let (parents, whole) = read_parents();
    whole.then_some(parents)
}

/// Whether a `/proc/<pid>/stat` read that failed leaves the table whole: the process exited since the folder was
/// listed, or it is hidden from this reader (a `hidepid` mount, an LSM) and owned by a user other than Claude's.
/// `owner` is the uid on the process's `/proc` folder. Claude runs as `claude_uid`, which is not always the reader's
/// own: under two-user isolation the supervisor reads the bot user's processes. A hidden process Claude's user owns
/// (one that made itself non-dumpable) may be Claude's, and so may one whose owner cannot be read: neither is skipped.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))] // read on Linux only; tested everywhere
fn not_ours_to_read(e: &std::io::Error, owner: std::io::Result<u32>, claude_uid: u32) -> bool {
    let gone = |e: &std::io::Error| {
        e.kind() == std::io::ErrorKind::NotFound || e.raw_os_error() == Some(libc::ESRCH)
    };
    if gone(e) {
        return true;
    }
    e.kind() == std::io::ErrorKind::PermissionDenied
        && match owner {
            Ok(uid) => uid != claude_uid,
            Err(o) => gone(&o),
        }
}

/// The user Claude and what it starts run as: the bot user under two-user isolation, else this process's.
#[cfg(target_os = "linux")]
fn claude_uid() -> u32 {
    // SAFETY: geteuid has no preconditions.
    crate::isolation::identity()
        .map(|(uid, _)| uid)
        .unwrap_or_else(|| unsafe { libc::geteuid() })
}

/// Each running process's parent, and whether all were read.
fn read_parents() -> (HashMap<u32, u32>, bool) {
    let mut parent: HashMap<u32, u32> = HashMap::new();
    #[cfg(target_os = "linux")]
    let whole = {
        let Ok(entries) = std::fs::read_dir("/proc") else {
            return (parent, false);
        };
        use std::os::unix::fs::MetadataExt;
        let claude = claude_uid();
        let mut whole = true;
        for entry in entries {
            let Ok(entry) = entry else {
                whole = false;
                continue;
            };
            let Some(pid) = entry
                .file_name()
                .to_str()
                .and_then(|n| n.parse::<u32>().ok())
            else {
                continue;
            };
            let stat = match std::fs::read_to_string(entry.path().join("stat")) {
                Ok(stat) => stat,
                Err(e) if not_ours_to_read(&e, entry.metadata().map(|m| m.uid()), claude) => {
                    continue
                }
                Err(_) => {
                    whole = false;
                    continue;
                }
            };
            // After the command's closing paren: state, then ppid.
            match stat
                .rsplit_once(')')
                .and_then(|(_, rest)| rest.split_whitespace().nth(1))
                .and_then(|p| p.parse().ok())
            {
                Some(ppid) => {
                    parent.insert(pid, ppid);
                }
                None => whole = false,
            }
        }
        whole
    };
    #[cfg(not(target_os = "linux"))]
    let whole = match std::process::Command::new("ps")
        .args(["-A", "-o", "pid=,ppid="])
        .stderr(Stdio::null())
        .output()
    {
        Ok(out) => {
            let mut whole = out.status.success();
            for line in String::from_utf8_lossy(&out.stdout).lines() {
                let mut cols = line
                    .split_whitespace()
                    .filter_map(|c| c.parse::<u32>().ok());
                match (cols.next(), cols.next()) {
                    (Some(pid), Some(ppid)) => {
                        parent.insert(pid, ppid);
                    }
                    _ => whole &= line.trim().is_empty(),
                }
            }
            whole
        }
        Err(_) => false,
    };
    (parent, whole)
}

/// The file a process's standard output goes to.
pub fn stdout_of(pid: u32) -> Option<String> {
    #[cfg(target_os = "linux")]
    {
        std::fs::read_link(format!("/proc/{pid}/fd/1"))
            .ok()
            .map(|o| o.display().to_string())
    }
    #[cfg(not(target_os = "linux"))]
    {
        let out = std::process::Command::new("lsof")
            .args(["-a", "-p", &pid.to_string(), "-d", "1", "-Fn"])
            .stderr(Stdio::null())
            .output()
            .ok()?;
        String::from_utf8_lossy(&out.stdout)
            .lines()
            .find_map(|l| l.strip_prefix('n').map(str::to_string))
    }
}

/// What Claude (`claude`) still runs besides the shells it keeps (`kept`) and what they run: its MCP servers and any
/// other helper of its own, stopped with it so an ended turn leaves nothing behind. A job the bot detached itself
/// (`setsid`, `nohup ... &` from a command that has ended) has already left Claude's tree for the reaping parent's, and
/// is not here.
fn strays_of(claude: u32, kept: &[u32]) -> Vec<u32> {
    let parent = parents();
    // Whatever a kept shell runs under stays too: killing it would only orphan the shell.
    let mut over_kept = HashSet::new();
    for &k in kept {
        let mut at = k;
        while let Some(&p) = parent.get(&at).filter(|&&p| p != claude && p > 1) {
            over_kept.insert(p);
            at = p;
        }
    }
    let mut strays = vec![];
    for &pid in parent.keys().filter(|p| !over_kept.contains(*p)) {
        let mut at = pid;
        while let Some(&p) = parent.get(&at) {
            if kept.contains(&at) {
                break;
            }
            if p == claude {
                strays.push(pid);
                break;
            }
            if p <= 1 {
                break;
            }
            at = p;
        }
    }
    strays
}

/// Stops Claude (`claude`) where it is, if it is still the child of its reaping parent (`reaper`).
fn hold(claude: u32, reaper: u32) {
    if parents().get(&claude) == Some(&reaper) {
        // SAFETY: Claude, the reaping parent's child a moment ago.
        unsafe { libc::kill(claude as i32, libc::SIGSTOP) };
    }
}

/// The pid of each shell Claude (`claude`) runs for one of `tasks`, by the output file Claude points its stdout at
/// (`.../tasks/<task_id>.output`).
fn shells_of(claude: u32, tasks: &[Value]) -> Vec<Value> {
    let mut found = vec![];
    let parent = parents();
    let under = |mut pid: u32| {
        while let Some(&p) = parent.get(&pid) {
            if p == claude {
                return true;
            }
            if p <= 1 {
                break;
            }
            pid = p;
        }
        false
    };
    for (&pid, _) in parent.iter().filter(|(&pid, _)| under(pid)) {
        let Some(out) = stdout_of(pid) else { continue };
        for t in tasks {
            let id = t["task_id"].as_str().unwrap_or_default();
            if id.is_empty() || !out.ends_with(&format!("/tasks/{id}.output")) {
                continue;
            }
            // The task's own shell, not a command inside it writing to the same file.
            if parent
                .get(&pid)
                .is_some_and(|&p| p != claude && stdout_of(p).as_deref() == Some(out.as_str()))
            {
                continue;
            }
            let mut kept = json!({"task_id": id, "description": t["description"], "pid": pid, "output_file": out});
            for key in ["command", "ci_watch"] {
                if !t[key].is_null() {
                    kept[key] = t[key].clone();
                }
            }
            found.push(kept);
        }
    }
    found
}

#[derive(Default)]
struct Usage {
    input: i64,
    output: i64,
    cached: i64,
    /// Prompt tokens written to the cache (`cache_creation_input_tokens`), a part of `input`.
    cache_write: i64,
    /// The part of `cache_write` written with the 1-hour TTL (`cache_creation.ephemeral_1h_input_tokens`); None until a
    /// result reports the split (an older Claude Code reports none), so the server guesses it.
    cache_write_1h: Option<i64>,
    /// A result wrote to the cache without saying for how long: the turn's split is unknown and is not reported.
    cache_write_unsplit: bool,
    cost: Option<f64>,
    /// Each model request this turn, the bot's and its subagents', in the order Claude made them ([`request_usage`]);
    /// true for the bot's own.
    requests: Vec<(String, [i64; 4], bool)>,
    /// How many of `requests` a `result` has accounted for: those after it no result counted yet.
    settled: usize,
    /// A `result` spent money this turn that could not be told apart from the session's earlier spend: the turn's
    /// cost is left unknown, and the server prices its tokens (backend/execution.py run_usage), never a session total.
    cost_unknown: bool,
    /// The request each stream (the bot's, or a subagent's by its `parent_tool_use_id`) is in, for its `message_delta`.
    streaming: HashMap<String, String>,
}

impl Usage {
    fn add_result_counts(&mut self, result: &Value) {
        let usage = &result["usage"];
        let (input, output) = usage_tokens(usage);
        self.input += input;
        self.output += output;
        self.cached += count(usage, "cache_read_input_tokens");
        let writes = count(usage, "cache_creation_input_tokens");
        self.cache_write += writes;
        let split = &usage["cache_creation"];
        if !split["ephemeral_1h_input_tokens"].is_null() {
            self.cache_write_1h =
                Some(self.cache_write_1h.unwrap_or(0) + count(split, "ephemeral_1h_input_tokens"));
        } else if writes > 0 {
            self.cache_write_unsplit = true;
        }
    }

    fn record_request(&mut self, msg: &Value, id: Option<&str>, tokens: [i64; 4]) {
        let stream = msg["parent_tool_use_id"].as_str().unwrap_or_default();
        let id = match id {
            Some(id) => {
                self.streaming.insert(stream.to_owned(), id.to_owned());
                Some(id)
            }
            None => self.streaming.get(stream).map(String::as_str),
        };
        if let Some(id) = id {
            match self.requests.iter_mut().find(|(seen, _, _)| seen == id) {
                Some((_, had, _)) => (0..4).for_each(|i| had[i] = had[i].max(tokens[i])),
                None => self
                    .requests
                    .push((id.to_owned(), tokens, stream.is_empty())),
            }
        }
    }

    fn context_tokens(&self) -> i64 {
        self.requests
            .iter()
            .rev()
            .find(|(_, _, main)| *main)
            .map_or(self.input + self.output, |(_, r, _)| r[0] + r[1] + r[2])
    }

    fn token_event(&self) -> Value {
        let mut tokens = json!({
            "input": self.input, "output": self.output, "total": self.input + self.output,
            "cost_usd": self.cost.filter(|_| !self.cost_unknown),
            "usage": {
                "input": self.input, "cached": self.cached, "cache_write": self.cache_write, "output": self.output,
                // The fourth count tells the server which requests describe the main context.
                "requests": self.requests.iter().map(|(_, r, main)| json!([r[0], r[1], r[2], i64::from(*main)]))
                    .collect::<Vec<_>>()
            }
        });
        if let Some(hour) = self.cache_write_1h.filter(|_| !self.cache_write_unsplit) {
            tokens["usage"]["cache_write_1h"] = json!(hour);
        }
        tokens
    }

    /// Adds the requests no `result` has accounted for yet to the turn's totals; false when they used nothing. Their
    /// cache writes come with no TTL, so they leave the turn's 1-hour split unknown.
    fn add_unsettled(&mut self) -> bool {
        let mut used = false;
        for (_, [inp, cached, out, writes], _) in self.requests.iter().skip(self.settled) {
            self.input += inp + cached;
            self.cached += cached;
            self.cache_write += writes;
            self.cache_write_unsplit |= *writes > 0;
            self.output += out;
            used |= inp + cached + out > 0;
        }
        self.settled = self.requests.len();
        used
    }
}

/// A Claude session's spend so far as Claude counts it: a `result`'s `total_cost_usd` and `modelUsage`, or the
/// transcript's `cost-state` record (`totalCostUSD`, `modelUsage`) that Claude writes as a process exits and restores
/// when a later process resumes or forks the session.
#[derive(Clone, Debug, Default, PartialEq)]
struct Spent {
    cost: f64,
    models: serde_json::Map<String, Value>,
}

/// The `modelUsage` counts compared: uncached input, cache reads, cache writes, output.
const MODEL_TOKENS: [&str; 4] = [
    "inputTokens",
    "cacheReadInputTokens",
    "cacheCreationInputTokens",
    "outputTokens",
];

/// How far back from a transcript's end its last `cost-state` is looked for: past that the start is unknown.
const COST_STATE_SCAN: u64 = 8 << 20;

impl Spent {
    fn of(cost: &Value, models: &Value) -> Option<Spent> {
        let cost = cost.as_f64().filter(|c| c.is_finite() && *c >= 0.0)?;
        let models = models.as_object().cloned().unwrap_or_default();
        Some(Spent { cost, models })
    }

    fn of_result(result: &Value) -> Option<Spent> {
        Spent::of(&result["total_cost_usd"], &result["modelUsage"])
    }

    /// What was spent since `before`: (USD, [uncached input, cache reads, cache writes, output]). None when this
    /// count cannot have grown from `before`, as when Claude restored a different start than the runner read: less
    /// money, a model's count that shrank or went missing, or fewer tokens than the `result` itself reports (`used`).
    fn since(&self, before: &Spent, used: i64) -> Option<(f64, [i64; 4])> {
        let cost = self.cost - before.cost;
        if cost < -1e-9 {
            return None;
        }
        let mut added = [0i64; 4];
        for (model, had) in &before.models {
            let now = self.models.get(model)?;
            if MODEL_TOKENS.iter().any(|k| count(now, k) < count(had, k)) {
                return None;
            }
        }
        for (model, now) in &self.models {
            let had = before.models.get(model);
            for (i, k) in MODEL_TOKENS.iter().enumerate() {
                added[i] += count(now, k) - had.map_or(0, |h| count(h, k));
            }
        }
        if !self.models.is_empty() && added.iter().sum::<i64>() < used {
            return None;
        }
        Some((cost.max(0.0), added))
    }
}

/// What the session a turn's Claude starts from had spent: nothing for a new one, else the last `cost-state` in the
/// transcript it resumes (a fork's source's, which Claude restores too). None when it cannot be read.
fn start_spent(t: &Thread, thread_id: &str) -> Option<Spent> {
    let from = match &t.fork_from {
        Some(from) => from.clone(),
        None if t.started => session_of(thread_id, t),
        None => return Some(Spent::default()),
    };
    let path = transcript(&t.settings, &from)?;
    last_cost_state(&path, COST_STATE_SCAN)
        .ok()
        .map(Option::unwrap_or_default)
}

/// The last `cost-state` record in a transcript, read back from its end: Ok(None) when it has none, Err when it cannot
/// be read, the record is garbled, or none is within `limit` bytes of the end of a longer file.
fn last_cost_state(path: &std::path::Path, limit: u64) -> Result<Option<Spent>, ()> {
    const CHUNK: u64 = 64 << 10;
    // A line longer than this is not a cost-state record (a few hundred bytes a model): it is skipped, not kept whole.
    const RECORD: usize = 256 << 10;
    let mut file = std::fs::File::open(path).map_err(|_| ())?;
    let len = file.metadata().map_err(|_| ())?.len();
    // `tail`: the start of the line the chunks after this one began, or nothing while skipping a long line (`long`).
    let (mut end, mut tail, mut long) = (len, Vec::new(), false);
    while end > 0 {
        if len - end >= limit {
            return Err(());
        }
        let start = end.saturating_sub(CHUNK);
        let mut buf = vec![0; (end - start) as usize];
        file.seek(SeekFrom::Start(start)).map_err(|_| ())?;
        file.read_exact(&mut buf).map_err(|_| ())?;
        buf.extend_from_slice(&tail);
        end = start;
        // The first line may begin in the chunk before: it waits for that one, unless this is the file's start.
        let whole = match buf.iter().position(|b| *b == b'\n') {
            _ if start == 0 => 0,
            Some(i) => i + 1,
            None => {
                long |= buf.len() > RECORD;
                tail = if long { vec![] } else { buf };
                continue;
            }
        };
        let mut lines: Vec<&[u8]> = buf[whole..].split(|b| *b == b'\n').collect();
        if std::mem::take(&mut long) {
            lines.pop(); // where the long line began
        }
        for line in lines.into_iter().rev() {
            if !line.windows(10).any(|w| w == b"cost-state") {
                continue;
            }
            let record: Value = serde_json::from_slice(line).map_err(|_| ())?;
            if record["type"] == "cost-state" {
                return Spent::of(&record["totalCostUSD"], &record["modelUsage"])
                    .map(Some)
                    .ok_or(());
            }
        }
        tail = buf[..whole].to_vec();
        long = tail.len() > RECORD;
        if long {
            tail.clear();
        }
    }
    Ok(None)
}

/// A thinking block, for `ClaudeHost::progress_line`.
struct Thinking {
    message: Value,
    model: String,
    text: String,
    /// It came right after another thinking block of the same message.
    follows_thinking: bool,
}

impl Thinking {
    /// Whether the block is what the model says before the call that follows it (`ClaudeHost::progress_line`).
    fn is_update(&self) -> bool {
        self.follows_thinking
            && !self.text.trim().is_empty()
            && writes_updates_as_thinking(&self.model)
    }
}

/// Whether the model writes what it says before a tool call as a thinking block: Claude 5.1 and later (as T3 Code's
/// `claudeWritesUpdatesAsThinking`). A dated id (`claude-opus-5-20251101`) is 5.0.
fn writes_updates_as_thinking(model: &str) -> bool {
    static R: OnceLock<regex::Regex> = OnceLock::new();
    let r =
        R.get_or_init(|| regex::Regex::new(r"claude-[a-z]+-(\d+)(?:-(\d{1,2}))?(?:\D|$)").unwrap());
    let Some(c) = r.captures(model) else {
        return false;
    };
    let number = |i| c.get(i).and_then(|m| m.as_str().parse::<u64>().ok());
    let major = number(1).unwrap_or_default();
    major > 5 || (major == 5 && number(2).unwrap_or_default() >= 1)
}

#[derive(PartialEq, Eq)]
enum LimitSource {
    Notice,
    Rejected,
}

#[derive(Default)]
struct Inner {
    up: bool,
    threads: HashMap<String, Thread>,
    turn: Option<(String, String)>,
    pipe: Option<Pipe>,
    reply: HashMap<String, String>,
    last_message: HashMap<String, (Value, String)>,
    /// Each turn's last thinking block of the bot's own messages (Claude 5.1+ writes its progress lines as thinking).
    thinking: HashMap<String, Thinking>,
    limited: HashMap<String, LimitSource>,
    /// Turns an assistant message of which said `error: "authentication_failed"`: Claude's sign-in is gone.
    auth_failed: HashSet<String>,
    usage: HashMap<String, Usage>,
    interrupted: HashSet<String>,
    done_turns: HashSet<String>,
    replay_fallback_logged: bool,
    reader: Option<tokio::task::JoinHandle<()>>,
    /// The process that started the active turn, watched during the cold sign-in hold.
    started_process: Option<watch::Receiver<Option<i32>>>,
    /// The status file of the reaping parent the last launched Claude runs under (crate::reap).
    reaping: Option<std::path::PathBuf>,
    /// What the session the last launched Claude starts from had spent (Pipe::cost).
    start_spent: Option<Spent>,
    /// The turn mark of the process the running turn reads (Live::mark), and what it started (Live::tracking).
    mark: Option<String>,
    tracking: Option<Arc<Mutex<crate::turn_sweep::Tracking>>>,
    /// How far each thread's transcript has been read for goal records.
    goal_offsets: HashMap<String, u64>,
    /// This turn's tool calls by `tool_use` id, the bot's own and its subagents'.
    tools: HashMap<String, ToolCall>,
    /// Threads whose session Claude compacted (a `compact_boundary`) since the runner last asked.
    compacted: HashSet<String>,
    /// What a resumed thread's turn gives a missing session restarted as new, in place of its prompt.
    full_prompts: HashMap<String, String>,
    /// What a shortened turn's prompt left out, written into the turn if Claude compacts the session during it.
    refresh: HashMap<String, String>,
    /// Threads whose running turn was given its `refresh` after a compaction, since the runner last asked.
    refreshed: HashSet<String>,
    /// Each thread's context size after its last turn (Host::context_tokens).
    context: HashMap<String, i64>,
    /// The process the last turn ended in and kept running, or the one the keeper gave back for the next turn
    /// (`pooled`).
    live: Option<Live>,
    pooled: bool,
    /// Whether this attempt's first turn went on in a process already running.
    warm: Option<bool>,
    /// Why the next turn will not go on in a running process (`reuse`), told with its start.
    warm_miss: Option<&'static str>,
    /// When the running turn last said it is thinking (`ClaudeHost::thinking_signal`).
    thought_at: Option<Instant>,
    /// The launch scopes of the kept processes this attempt went on in (Host::kept_scopes).
    units: Vec<String>,
    /// Called each time a turn's pipe has just been published (ordering tests).
    #[cfg(test)]
    pipe_opened: Option<Arc<dyn Fn(&ClaudeHost) + Send + Sync>>,
    /// Called during `sweep` before deciding whether to keep `live` (ordering tests).
    #[cfg(test)]
    during_sweep: Option<Arc<dyn Fn(&ClaudeHost) + Send + Sync>>,
    /// Called after `live` is parked and before the turn is finished (ordering tests).
    #[cfg(test)]
    parked: Option<Arc<dyn Fn(&ClaudeHost) + Send + Sync>>,
}

/// A tool call reported as started, kept until its end is reported once.
#[derive(Clone)]
struct ToolCall {
    name: String,
    /// The `Agent` call whose subagent made this call; none for the bot's own.
    parent: Option<String>,
    /// For a subagent's start: what the hub is told about it.
    subagent: Option<Value>,
    /// A backgrounded call (a subagent, a shell or a monitor) returns at once; it ends with its `task_notification`.
    background: bool,
    ended: bool,
    /// A shell's or a monitor's command, clipped.
    command: Option<String>,
    /// What a failed call is shown with in the run's capture: the command, or its input when it has none, clipped.
    input: String,
    /// Reported from its stream's first piece, before its input came (`starts_before_input`).
    early: bool,
}

struct Shared {
    allocation: super::Allocation,
    bot: String,
    cmd: Vec<String>,
    tx: Events,
    steer: std::sync::atomic::AtomicBool,
    effort: std::sync::atomic::AtomicBool,
    /// `--thinking-display` (Features::thinking_display).
    thinking_display: std::sync::atomic::AtomicBool,
    name: std::sync::atomic::AtomicBool,
    inner: Mutex<Inner>,
    capture: Mutex<Option<Arc<crate::capture::Capture>>>,
    /// The run this host's turn belongs to, for its timing marks (flight.rs); empty until the runner names it.
    attempt: Mutex<String>,
    /// The runner's session keeper: with one, a turn's process may outlive it.
    keeper: Option<Arc<Keeper>>,
}

#[derive(Clone)]
pub struct ClaudeHost(Arc<Shared>);

/// The features of the Claude Code at a command, as the readiness probe last read them, with the version they were read at.
#[derive(Clone)]
struct Features {
    version: String,
    /// Steering (STEER_MIN_VERSION), read from Claude Code's own version line only; unknown leaves it off.
    steer: bool,
    /// `--effort` (EFFORT_MIN_VERSION), read from Claude Code's own version line only; unknown leaves it out.
    effort: bool,
    /// `--thinking-display` (THINKING_DISPLAY_MIN_VERSION), read the same way.
    thinking_display: bool,
    /// `--name` (NAME_MIN_VERSION), read the same way.
    name: bool,
    /// The file the command ran when its version was read (`stamp`): the features hold only while it is the same.
    stamp: Option<String>,
}

fn features() -> &'static Mutex<HashMap<Vec<String>, Features>> {
    static C: OnceLock<Mutex<HashMap<Vec<String>, Features>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Steering (it needs a Claude Code that replays its input) and `--effort` are both read from the version line that is
/// Claude Code's own: a wrapper's number never turns either on.
fn read_features(version: &str) -> Features {
    let own = own_version(version);
    Features {
        version: version.to_string(),
        steer: own.is_some_and(|v| v >= STEER_MIN_VERSION),
        effort: own.is_some_and(|v| v >= EFFORT_MIN_VERSION),
        thinking_display: own.is_some_and(|v| v >= THINKING_DISPLAY_MIN_VERSION),
        name: own.is_some_and(|v| v >= NAME_MIN_VERSION),
        stamp: None,
    }
}

/// The file `cmd` runs, as it is now: its real path, device, inode, size and modification and change times. A Claude
/// Code updated or rolled back at the same path is another file, so the features read for the old one are not used
/// for it. None for a command not on PATH. A launcher in front of Claude Code (`npx`) is stamped as itself.
pub fn stamp(cmd: &[String]) -> Option<String> {
    use std::os::unix::fs::MetadataExt;
    let path = crate::env::which(cmd.first()?, &std::env::var("PATH").unwrap_or_default())?;
    let real = std::fs::canonicalize(path).ok()?;
    let m = std::fs::metadata(&real).ok()?;
    Some(format!(
        "{} {}:{} {} {}.{} {}.{}",
        real.display(),
        m.dev(),
        m.ino(),
        m.len(),
        m.mtime(),
        m.mtime_nsec(),
        m.ctime(),
        m.ctime_nsec()
    ))
}

/// The readiness probe's version of the Claude Code at `cmd` (readiness::runtime_readiness): its features are read again
/// only when that version differs from the one they were read at, so a turn never runs them itself.
#[cfg(test)]
pub async fn note_version(cmd: &[String], version: &str) {
    note_version_of(cmd, version, stamp(cmd));
}

/// `note_version` for the file `stamp` names, taken before its version was read, so a file replaced meanwhile is never
/// recorded with the old one's version.
pub fn note_version_of(cmd: &[String], version: &str, stamp: Option<String>) {
    if version.is_empty() {
        return;
    }
    let mut cache = features().lock().unwrap();
    if cache
        .get(cmd)
        .is_some_and(|f| f.version == version && f.stamp == stamp)
    {
        return;
    }
    cache.insert(
        cmd.to_vec(),
        Features {
            stamp,
            ..read_features(version)
        },
    );
}

impl ClaudeHost {
    /// A host with no keeper, its turns' processes never kept (tests; the runner always passes its keeper).
    #[cfg(test)]
    pub fn new(bot: &str, cmd: Vec<String>, tx: Events) -> ClaudeHost {
        ClaudeHost::with_keeper(bot, cmd, tx, None)
    }

    /// A host whose turns' processes may be kept for their thread's next turn by `keeper`.
    pub fn with_keeper(
        bot: &str,
        cmd: Vec<String>,
        tx: Events,
        keeper: Option<Arc<Keeper>>,
    ) -> ClaudeHost {
        ClaudeHost(Arc::new(Shared {
            allocation: super::Allocation::default(),
            bot: bot.into(),
            cmd,
            tx,
            steer: false.into(),
            effort: false.into(),
            thinking_display: false.into(),
            name: false.into(),
            inner: Mutex::new(Inner::default()),
            capture: Mutex::new(None),
            attempt: Mutex::new(String::new()),
            keeper,
        }))
    }

    /// Names the run this host's turns belong to, so its own marks land on that run's timings.
    pub fn set_attempt(&self, aid: &str) {
        *self.0.attempt.lock().unwrap_or_else(|p| p.into_inner()) = aid.to_string();
    }

    fn attempt(&self) -> String {
        self.0
            .attempt
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .clone()
    }

    /// A timing mark on the named run (crate::util::mark); nothing before `set_attempt`.
    fn mark(&self, name: &str) {
        let aid = self.attempt();
        if !aid.is_empty() {
            crate::util::mark(name, &aid);
        }
    }

    fn inner(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.0.inner.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn emit(&self, ev: Value) {
        let _ = self.0.tx.send(ev);
    }

    pub fn set_capture(&self, capture: Arc<crate::capture::Capture>) {
        capture.attach("claude");
        *self.0.capture.lock().unwrap_or_else(|p| p.into_inner()) = Some(capture);
    }

    fn capture(&self) -> Option<Arc<crate::capture::Capture>> {
        self.0
            .capture
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .clone()
    }

    pub fn supports_steer(&self) -> bool {
        self.0.steer.load(std::sync::atomic::Ordering::Relaxed)
    }

    /// The features of this command's Claude Code, as the readiness probe read them: no process starts here. A command
    /// the probe has not read (none on a computer where it is installed) is read once for this turn.
    pub async fn start(&self) -> Result<(), HostError> {
        let key = self.0.cmd.clone();
        let now = stamp(&key);
        let known = features()
            .lock()
            .unwrap()
            .get(&key)
            .filter(|f| f.stamp == now)
            .cloned();
        let known = match known {
            Some(f) => f,
            None => {
                // Before the first probe has read this command, or once the file it runs has changed (an update or a
                // rollback in place): read it here, and keep it under its version and that file.
                let read = Features {
                    stamp: now,
                    ..read_features(&installed_version(&key, "--version").await)
                };
                features().lock().unwrap().insert(key.clone(), read.clone());
                read
            }
        };
        self.0
            .steer
            .store(known.steer, std::sync::atomic::Ordering::Relaxed);
        self.0
            .effort
            .store(known.effort, std::sync::atomic::Ordering::Relaxed);
        self.0
            .thinking_display
            .store(known.thinking_display, std::sync::atomic::Ordering::Relaxed);
        self.0
            .name
            .store(known.name, std::sync::atomic::Ordering::Relaxed);
        self.inner().up = true;
        Ok(())
    }

    pub async fn stop(&self) {
        let reader = {
            let mut inner = self.inner();
            inner.up = false;
            if let Some((_, turn)) = inner.turn.clone() {
                inner.interrupted.insert(turn);
            }
            // A turn that ended on its wait left its reaping parent for the shells it kept: they outlive the runner.
            if let Some(p) = inner.pipe.as_mut().filter(|p| p.kept.is_none()) {
                p.kill();
            }
            inner.reader.take()
        };
        if let Some(r) = reader {
            self.end_reader(r, STOP_TIMEOUT + Duration::from_secs(1))
                .await;
        }
        let live = self.inner().live.take();
        if let Some(live) = live {
            live.stop().await;
        }
    }

    /// Whether this attempt's first turn went on in a process already running.
    pub fn warm(&self) -> bool {
        self.inner().warm.unwrap_or(false)
    }

    /// The launch scopes of the processes this attempt went on in (Host::kept_scopes): a kept one is still in the
    /// scope of the attempt that started it.
    pub fn scopes(&self) -> Vec<String> {
        self.inner().units.clone()
    }

    pub fn turn_marks(&self) -> Vec<String> {
        self.inner().mark.clone().into_iter().collect()
    }

    /// What a process for a turn of `thread_id` would be started with, the turn's own token, scope and plan home
    /// aside: its command line (model and effort among it, the session it resumes not), environment, whether it has
    /// a hub token, folder (by path, device and inode: a copy made again at the same path is another), background
    /// wait, and a plan login's plan with its sign-in's revision. Why not, as a `warm_miss` word, when it is not to be
    /// kept: no keeper, Claude routed through a plan exit (its base URL and token are the attempt's own listener's, in
    /// its environment and `--settings`, gone when the attempt settles), a credential file (each attempt's own, removed
    /// when it settles), a command line that cannot be built, a folder that cannot be read, or a plan whose home cannot
    /// be held.
    fn fingerprint(
        &self,
        thread_id: &str,
        t: &Thread,
        effort: Option<&str>,
    ) -> Result<Inputs, &'static str> {
        if self.0.keeper.is_none() {
            return Err("no_keeper");
        }
        if t.settings.model_exit {
            return Err("model_exit");
        }
        let env = turn_env(&t.settings);
        if crate::env::has_credential_file(&env) {
            return Err("credential_file");
        }
        let fresh = Thread {
            started: false,
            fork_from: None,
            session_id: None,
            ..t.clone()
        };
        let mut argv = self
            .argv(thread_id, &fresh, effort)
            .map_err(|_| "command_line")?;
        // `--session-id <thread>`: the keeper holds one process per thread already.
        argv.truncate(argv.len().saturating_sub(2));
        let mut inputs = Inputs::default();
        inputs.add("argv", &json!(argv).to_string());
        inputs.env(&env, &["CLAUDE_CONFIG_DIR"]);
        // The token itself is each attempt's own (crate::warm::PER_ATTEMPT); a Claude started without one has no
        // HUB_TOKEN at all to read it from.
        let hub = env.get("HUB_TOKEN").is_some_and(|t| !t.is_empty());
        inputs.add("hub_token", if hub { "yes" } else { "no" });
        let folder = std::fs::metadata(&t.settings.cwd).map_err(|_| "folder")?;
        inputs.add(
            "folder",
            &format!(
                "{} {}:{}",
                t.settings.cwd,
                std::os::unix::fs::MetadataExt::dev(&folder),
                std::os::unix::fs::MetadataExt::ino(&folder)
            ),
        );
        inputs.add(
            "background_wait",
            &format!("{:?}", t.settings.background_wait),
        );
        if let Some(home) = env.get("CLAUDE_CONFIG_DIR") {
            let plan =
                crate::model_subscriptions::turn_plan(std::path::Path::new(home)).ok_or("plan")?;
            inputs.add("plan", &plan);
        }
        Ok(inputs)
    }

    /// Before a turn of `thread_id`, the one place it is decided whether the turn goes on in a running process: one the
    /// host or the keeper holds for the thread does when the turn would start it the same way, on the session it runs
    /// (`fits`), and it is still fit to (`Live::alive`); then the turn's token is lent to it. Any other is stopped now,
    /// before a new one starts on that session, and `start_turn` starts one. A thread whose turn would not be kept lets
    /// go of any. Why the turn does not go on in a running process is left for `start_turn` to tell (`warm_miss`).
    pub async fn reuse(&self, thread_id: &str, effort: Option<&str>) {
        let miss = self.reused(thread_id, effort).await;
        self.inner().warm_miss = miss;
    }

    /// `reuse`, answering why no running process takes the turn: None when one does (or a turn is already running).
    async fn reused(&self, thread_id: &str, effort: Option<&str>) -> Option<&'static str> {
        let (key, token, started, stale, have) = {
            let mut inner = self.inner();
            if inner.turn.is_some() {
                return None;
            }
            let Some(t) = inner.threads.get(thread_id).cloned() else {
                return Some("unknown_thread");
            };
            let key = self.fingerprint(thread_id, &t, effort);
            let token = t.settings.env.get("HUB_TOKEN").cloned().unwrap_or_default();
            let stale = inner.live.take_if(|l| {
                !(fits(l, thread_id, &t, key.as_ref().ok()) && l.alive() && l.lend(&token))
            });
            if stale.is_some() {
                inner.pooled = false;
            }
            (key, token, t.started, stale, inner.live.is_some())
        };
        if let Some(stale) = stale {
            stale.stop().await;
        }
        if have {
            return None;
        }
        let Some(keeper) = self.0.keeper.clone() else {
            return Some("no_keeper");
        };
        if !started {
            // Its first turn: there is no session yet for a process to have kept.
            return Some("new_session");
        }
        let key = match key {
            Ok(key) => key,
            Err(why) => {
                keeper.release(thread_id).await;
                return Some(why);
            }
        };
        let Some(live) = keeper.take::<Live>(thread_id, &key, &token).await else {
            // None was kept, or the one kept was started another way (the keeper logs which inputs changed), was past
            // its time, or was no longer fit (the turn that left it logged why it was not kept).
            return Some("none_kept");
        };
        // What it wrote while kept is read while it still goes nowhere; `start_turn` clears it.
        live.stderr.settle().await;
        // The keeper asked `alive` and lent the token; what it cannot tell is the session, and whether the host was
        // stopped or given another turn meanwhile.
        let extra = {
            let mut inner = self.inner();
            let fit = inner
                .threads
                .get(thread_id)
                .is_some_and(|t| fits(&live, thread_id, t, Some(&key)));
            let miss = if !fit {
                Some("session_mismatch")
            } else if !inner.up {
                Some("exited")
            } else if inner.live.is_some() || inner.turn.is_some() {
                Some("host_busy")
            } else {
                None
            };
            match miss {
                None => {
                    inner.live = Some(live);
                    inner.pooled = true;
                    None
                }
                Some(why) => Some((live, why)),
            }
        };
        match extra {
            Some((live, why)) => {
                live.stop().await;
                Some(why)
            }
            None => None,
        }
    }

    /// The attempt is over: with `keep`, the process its last turn kept goes to the keeper with its token blanked, for
    /// the thread's next turn, with `held` (what its folder needs while it is kept, crate::keeper::Held); else it stops.
    pub async fn release(&self, keep: bool, held: Option<Held>) {
        // A stopped turn ends on Claude's interrupt, or is killed once out of time (`interrupt`): its process is given
        // back only once it has.
        let reader = self.inner().reader.take();
        if let Some(r) = reader {
            self.end_reader(r, INTERRUPT_GRACE + STOP_TIMEOUT).await;
        }
        let live = self.inner().live.take();
        let Some(live) = live else { return };
        let why = match (&self.0.keeper, &live.key) {
            (None, _) => "no_keeper",
            // The runner keeps none for a fresh or one-off chat, a personal chat with no copy of its own, or a turn
            // that did not end well (execute/turn.rs `keeps`).
            _ if !keep => "not_asked",
            (_, None) => "no_key",
            _ => live.unfit().unwrap_or_default(),
        };
        match (&self.0.keeper, live.key.clone()) {
            (Some(keeper), Some(key)) if why.is_empty() => {
                let thread = live.thread.clone();
                // Once kept, what it says goes nowhere: what it wrote since the turn ended is this attempt's.
                live.stderr.settle().await;
                keeper.put(&thread, key, live, held).await
            }
            _ => {
                if self.0.keeper.is_some() {
                    log(&format!("claude[{}]: process not kept: {why}", self.0.bot));
                }
                live.stop().await
            }
        }
    }

    /// Waits up to `wait` for a turn's reader to end, then ends it and waits until it has: the process it holds is
    /// stopped as it drops, its token revoked first and its plan home let go. What the turn left running is stopped
    /// then too, unless it kept shells on its wait: those outlive it.
    async fn end_reader(&self, mut reader: tokio::task::JoinHandle<()>, wait: Duration) {
        if tokio::time::timeout(wait, &mut reader).await.is_ok() {
            return;
        }
        reader.abort();
        let _ = reader.await;
        let (mark, tracking) = {
            let mut inner = self.inner();
            // An empty `kept` names no shell to leave: a wait cut short while it looked for them (`end_waiting`), say.
            let kept = inner
                .pipe
                .as_ref()
                .and_then(|p| p.kept.as_ref())
                .is_some_and(|kept| !kept.is_empty());
            (inner.mark.clone().filter(|_| !kept), inner.tracking.take())
        };
        if let Some(mark) = mark {
            let left = crate::turn_sweep::Turn {
                mark,
                groups: vec![],
                cgroups: vec![],
                tracking,
                keep: vec![],
                keep_trees: vec![],
            };
            let _ = crate::turn_sweep::finish(left, &format!("claude[{}]", self.0.bot), None).await;
        }
    }

    pub fn track_allocation(&self, turn: std::sync::Arc<std::sync::atomic::AtomicBool>) {
        self.0.allocation.track(turn);
    }

    pub fn alive(&self) -> bool {
        self.inner().up
    }

    /// A host that is up and steers without a Claude process, for tests that feed its events themselves.
    #[cfg(test)]
    pub(crate) fn pretend_up(&self, steer: bool) {
        self.inner().up = true;
        self.0
            .steer
            .store(steer, std::sync::atomic::Ordering::Relaxed);
    }

    /// Claude's running turn on `thread`, as tests set it; Claude itself never says (crate::hosts::Host::active_turn).
    #[cfg(test)]
    pub(crate) fn running_turn(&self, thread: &str) -> Option<String> {
        self.inner()
            .turn
            .clone()
            .filter(|(t, _)| t == thread)
            .map(|(_, u)| u)
    }

    /// Release the shared sign-in hold when the process that was to renew it exits.
    pub(crate) async fn wait_for_process_exit(&self, turn: &str) {
        let exited = {
            let inner = self.inner();
            inner.started_process.clone().filter(|_| {
                inner
                    .turn
                    .as_ref()
                    .is_some_and(|(_, active)| active == turn)
            })
        };
        if let Some(exited) = exited {
            super::exit(exited).await;
        }
    }

    pub fn start_thread(&self, settings: &Settings) -> String {
        self.new_thread(settings, None)
    }

    /// A new thread whose first turn reads session `from` and leaves it as it is (`--resume <from> --fork-session`
    /// under the new id). A `from` not on this computer restarts it as a plain new session (`restored`).
    pub fn start_thread_forked(&self, settings: &Settings, from: &str) -> String {
        self.new_thread(settings, Some(from.to_string()))
    }

    fn new_thread(&self, settings: &Settings, fork_from: Option<String>) -> String {
        let id = uuid::Uuid::new_v4().to_string();
        self.inner().threads.insert(
            id.clone(),
            Thread {
                settings: settings.clone(),
                started: false,
                fork_from,
                session_id: None,
                restored: false,
            },
        );
        id
    }

    pub fn resume_thread(&self, thread_id: &str, settings: &Settings) -> String {
        self.inner().threads.insert(
            thread_id.into(),
            Thread {
                settings: settings.clone(),
                started: true,
                fork_from: None,
                session_id: None,
                restored: false,
            },
        );
        thread_id.into()
    }

    pub fn session_id(&self, thread_id: &str) -> String {
        self.inner()
            .threads
            .get(thread_id)
            .and_then(|t| t.session_id.clone())
            .unwrap_or_else(|| thread_id.to_string())
    }

    /// Whether the thread's saved session was not on this computer, so Claude began a new one under its id.
    pub fn restored(&self, thread_id: &str) -> bool {
        self.inner()
            .threads
            .get(thread_id)
            .is_some_and(|t| t.restored)
    }

    /// The session Claude said it runs `thread_id` as (its system init), once it has.
    pub fn confirmed(&self, thread_id: &str) -> Option<String> {
        self.inner()
            .threads
            .get(thread_id)
            .and_then(|t| t.session_id.clone())
    }

    /// Whether Claude compacted `thread_id`'s session since this was last asked.
    pub fn compacted(&self, thread_id: &str) -> bool {
        self.inner().compacted.remove(thread_id)
    }

    /// Whether a turn on `thread_id` was given its `refresh` after a compaction since the runner last asked.
    pub fn refreshed(&self, thread_id: &str) -> bool {
        self.inner().refreshed.remove(thread_id)
    }

    pub fn context_tokens(&self, thread_id: &str) -> Option<i64> {
        self.inner().context.remove(thread_id)
    }

    pub fn full_prompt(&self, thread_id: &str, text: Option<String>) {
        let mut inner = self.inner();
        match text {
            Some(t) => inner.full_prompts.insert(thread_id.into(), t),
            None => inner.full_prompts.remove(thread_id),
        };
    }

    pub fn compaction_refresh(&self, thread_id: &str, text: Option<String>) {
        let mut inner = self.inner();
        match text {
            Some(t) => inner.refresh.insert(thread_id.into(), t),
            None => inner.refresh.remove(thread_id),
        };
    }

    fn argv(
        &self,
        thread_id: &str,
        t: &Thread,
        effort: Option<&str>,
    ) -> std::io::Result<Vec<String>> {
        let mut argv = self.0.cmd.clone();
        argv.push("-p".into());
        argv.extend(STREAM_ARGS.iter().map(|s| s.to_string()));
        let mut servers = crate::mcp::claude_config(&t.settings.mcp_servers);
        // `--mcp-config` is on the command line, which any user on the computer can read: the hub's token and other
        // values go as `${VAR}`, which Claude expands from the turn's environment (`turn_env`).
        if let Some(mut hub) = hub_mcp_server_by_name(&t.settings.env) {
            hub["timeout"] = json!(TICO_MCP_TOOL_TIMEOUT_MS);
            servers.insert("tico".into(), hub);
        }
        // Only the hub, the bot's declared servers and the bot repo's own `.mcp.json`, for every bot:
        // `--strict-mcp-config` keeps out the operator's own servers (~/.claude.json, user settings, plugins,
        // claude.ai connectors). Every turn excludes the operator's own instructions, settings and hooks, even
        // when HOME is the operator's.
        argv.extend(["--setting-sources".into(), "project,local".into()]);
        // Where the computer's managed-mcp.json exists, Claude runs only the servers that file names and refuses
        // both `--strict-mcp-config` and any `--mcp-config` (T3 Code ClaudeHome.ts `hasClaudeManagedMcpConfig`).
        let managed = managed_dir();
        let managed_mcp = managed.join("managed-mcp.json").exists();
        if !managed_mcp {
            argv.push("--strict-mcp-config".into());
        }
        let env = turn_env(&t.settings);
        let user_home = env.get("HOME").map(std::path::PathBuf::from);
        let config_home = env
            .get("CLAUDE_CONFIG_DIR")
            .map(std::path::PathBuf::from)
            .or_else(|| user_home.as_ref().map(|h| h.join(".claude")));
        let mode = permission_mode(
            &managed,
            config_home.as_deref(),
            user_home.as_deref(),
            std::path::Path::new(&t.settings.cwd),
        );
        argv.extend(["--permission-mode".into(), mode.into()]);
        // No one answers Claude's own question to the user in a turn: it would be denied without a word.
        argv.extend(["--disallowedTools".into(), "AskUserQuestion".into()]);
        let project =
            std::fs::read_to_string(std::path::Path::new(&t.settings.cwd).join(".mcp.json"))
                .ok()
                .and_then(|text| serde_json::from_str::<Value>(&text).ok())
                .and_then(|v| v.get("mcpServers").and_then(Value::as_object).cloned())
                .unwrap_or_default();
        let mut merged = project;
        // `tico` is the hub's reserved name (crate::mcp::TICO_SERVER): a project's own `tico` never starts, even on a
        // turn that starts no hub server (`HUB_MCP` off).
        merged.remove(crate::mcp::TICO_SERVER);
        merged.extend(servers);
        servers = merged;
        if managed_mcp {
            if !servers.is_empty() {
                log(&format!(
                    "claude[{}]: this computer's managed-mcp.json decides the MCP servers; the turn runs without \
                     its own ({})",
                    self.0.bot,
                    servers.keys().cloned().collect::<Vec<_>>().join(", ")
                ));
            }
        } else if !servers.is_empty() {
            argv.push("--mcp-config".into());
            argv.push(py_dumps(&json!({"mcpServers": servers})));
        }
        // The task's worktrees in other repos (sessions.rs repo rules), each readable and writable by the session.
        for directory in &t.settings.add_dirs {
            argv.extend(["--add-dir".into(), directory.clone()]);
        }
        if let Some(m) = model_for(t.settings.model.as_deref()) {
            argv.extend(["--model".into(), m]);
        }
        // Only to a Claude Code that has the flag (start): an older one would refuse the turn, so it runs at its default.
        if let Some(e) = effort_for(effort.or(t.settings.effort.as_deref()))
            .filter(|_| self.0.effort.load(std::sync::atomic::Ordering::Relaxed))
        {
            argv.extend(["--effort".into(), e]);
        }
        // Thinking comes back summarized, not empty: on Claude 5.1+ the summary before a tool call is the bot's
        // progress line (progress_line). Print mode reads only this flag; an older Claude Code would refuse it.
        if self
            .0
            .thinking_display
            .load(std::sync::atomic::Ordering::Relaxed)
        {
            argv.extend(["--thinking-display".into(), "summarized".into()]);
        }
        // Where it compacts is the turn's "Compact at", handed over in the environment (turn_env). Its auto memory is
        // kept in the bot's repository (Settings::memory_dir), as a flag setting the bot's own settings cannot move,
        // and the bot's output style goes in the same one `--settings` (a second would replace the first).
        let mut flag = serde_json::Map::new();
        // As T3 Code passes it beside `--thinking-display`: the setting the interactive app reads for the same display.
        flag.insert("showThinkingSummaries".into(), json!(true));
        if let Some(dir) = t.settings.memory_dir.as_deref() {
            flag.insert("autoMemoryDirectory".into(), json!(dir));
        }
        if let Some(style) = t.settings.output_style.as_deref() {
            flag.insert("outputStyle".into(), json!(style));
        }
        if t.settings.model_exit {
            // Flag settings outrank repo env settings. The token is the turn's loopback placeholder.
            // Credentials from a project's apiKeyHelper go to the pinned loopback, which rejects them.
            let mut env = json!({
                "ANTHROPIC_BASE_URL": t.settings.env.get("ANTHROPIC_BASE_URL"),
                "CLAUDE_CODE_OAUTH_TOKEN": t.settings.env.get("CLAUDE_CODE_OAUTH_TOKEN"),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_AUTH_TOKEN": "",
            });
            for key in crate::env::CLAUDE_PROVIDER_SWITCHES {
                env[key] = json!("0");
            }
            // A repo proxy setting must not take the loopback request elsewhere.
            for key in ["NO_PROXY", "no_proxy"] {
                if let Some(value) = t.settings.env.get(key) {
                    env[key] = json!(value);
                }
            }
            flag.insert("env".into(), env);
            let dir = t
                .settings
                .env
                .get("CLAUDE_CONFIG_DIR")
                .filter(|dir| crate::model_subscriptions::is_config_home(dir))
                .ok_or_else(|| std::io::Error::other("Claude's plan exit config is unavailable"))?;
            let path = std::path::Path::new(dir).join("turn-settings.json");
            crate::model_subscriptions::write_private(&path, &py_dumps(&Value::Object(flag)))
                .map_err(std::io::Error::other)?;
            argv.extend(["--settings".into(), path.display().to_string()]);
        } else if !flag.is_empty() {
            argv.extend(["--settings".into(), py_dumps(&Value::Object(flag))]);
        }
        // A new or forked session is named, so Claude Code makes no request of its own to title it (T3 Code passes
        // `title` for this). The bot's name, never the task's title: any user on the computer can read a command line,
        // and a task's title may be private. A resumed session keeps the name it has.
        if !t.started && self.0.name.load(std::sync::atomic::Ordering::Relaxed) {
            argv.extend(["--name".into(), format!("Tico {}", self.0.bot)]);
        }
        if let Some(from) = &t.fork_from {
            argv.extend([
                "--resume".into(),
                from.clone(),
                "--fork-session".into(),
                "--session-id".into(),
                thread_id.into(),
            ]);
        } else if t.started {
            argv.extend([
                "--resume".into(),
                t.session_id.clone().unwrap_or_else(|| thread_id.into()),
            ]);
        } else {
            argv.extend(["--session-id".into(), thread_id.into()]);
        }
        Ok(argv)
    }

    /// Starts Claude for one turn: the process, its stderr tail, and its reaping parent's status file if it has one.
    fn launch(
        &self,
        thread_id: &str,
        t: &Thread,
        effort: Option<&str>,
        mark: &str,
    ) -> std::io::Result<(
        Child,
        crate::run_diagnostics::Stderr,
        Option<std::path::PathBuf>,
    )> {
        let (mut command, reaping) = self.command(thread_id, t, effort, mark)?;
        let mut child = command.spawn()?;
        self.0.allocation.mark();
        let stderr = crate::run_diagnostics::Stderr::capture(
            &mut child,
            self.0.tx.clone(),
            &turn_env(&t.settings),
        );
        Ok((child, stderr, reaping))
    }

    /// Starts Claude for a turn as a process that may be kept for the thread's next turn (`Live`): with a `key`, it
    /// reads HUB_TOKEN from a token file of its own, and a plan login's home is held while it runs, with what its
    /// sign-in held then (`Live::alive`).
    fn spawn(
        &self,
        thread_id: &str,
        t: &Thread,
        effort: Option<&str>,
        mark: &str,
        key: Option<Inputs>,
    ) -> std::io::Result<Live> {
        let env = turn_env(&t.settings);
        let plan = env
            .get("CLAUDE_CONFIG_DIR")
            .filter(|_| key.is_some())
            .and_then(|home| crate::model_subscriptions::keep_home(std::path::Path::new(home)));
        let signed = plan.as_ref().and_then(|p| p.sign_in());
        let key = key.filter(|_| signed.is_some() || !env.contains_key("CLAUDE_CONFIG_DIR"));
        let token = env.get("HUB_TOKEN").filter(|t| !t.is_empty());
        let (mut command, reaping) = self.command(thread_id, t, effort, mark)?;
        // The keeper's storage serves only a later turn: without a written token file Claude starts as one that is not
        // kept, with the turn's token in its environment.
        let lease = match (&self.0.keeper, &key) {
            (Some(keeper), Some(_)) => keeper.folder().ok().and_then(|dir| {
                let lease = crate::warm::LeaseToken::new(dir, None, STOP_TIMEOUT);
                if lease.lend(token.map_or("", String::as_str)) {
                    return Some(Arc::new(lease));
                }
                let _ = std::fs::remove_dir_all(lease.folder());
                None
            }),
            _ => None,
        };
        let key = key.filter(|_| lease.is_some());
        if let Some(lease) = lease.as_ref().filter(|_| token.is_some()) {
            command.env("HUB_TOKEN", lease.hub_token());
        }
        // Resolved before the start, so an update that swaps `claude` meanwhile is seen as one (`Live::replaced`).
        let program = program_of(&self.0.cmd[0], env.get("PATH").map_or("", String::as_str));
        let mut child = match command.spawn() {
            Ok(child) => child,
            Err(e) => {
                if let Some(lease) = &lease {
                    let _ = std::fs::remove_dir_all(lease.folder());
                }
                return Err(e);
            }
        };
        self.0.allocation.mark();
        let sink = super::StderrSink::to(self.0.tx.clone());
        let scrub = Arc::new(crate::redact::Redactor::new(&crate::redact::env_secrets(
            &env,
        )));
        let stderr = crate::run_diagnostics::Stderr::capture_scrubbed(
            &mut child,
            sink.sender(),
            scrub.clone(),
        );
        let pid = child.id();
        // On macOS a child that leaves Claude's group and session, and whose environment (its mark) cannot be read,
        // is found only by having been followed from Claude (as CodexHost does).
        let tracking = pid.map(crate::turn_sweep::Tracking::new);
        #[cfg(target_os = "macos")]
        if let Some(tracking) = &tracking {
            crate::turn_sweep::Tracking::watch(tracking);
        }
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| std::io::Error::other("claude has no stdout"))?;
        let stdin = child.stdin.take();
        #[cfg(target_os = "macos")]
        let before_reap = tracking
            .clone()
            .map(|tracking| move || crate::turn_sweep::Tracking::sample_before_reap(&tracking));
        #[cfg(not(target_os = "macos"))]
        let before_reap = None::<fn()>;
        let (stopper, status) = super::own_with_before_reap(child, before_reap);
        let exited = super::exit_code(status);
        Ok(Live {
            stdin: Arc::new(tokio::sync::Mutex::new(stdin)),
            stdout: crate::lines::lines(stdout),
            stopper,
            exited,
            stderr,
            sink,
            scrub,
            pid,
            reaping,
            mark: mark.to_string(),
            _live_mark: crate::turn_sweep::LiveMark::new(mark),
            stem: env.get(crate::turn_limits::SCOPE_ENV).cloned(),
            tracking,
            thread: thread_id.to_string(),
            unit: crate::turn_limits::launch_unit(&env, pid),
            key,
            session: None,
            cost: None,
            lease,
            plan,
            signed,
            closed: false,
            helpers: None,
            spare: false,
            program,
            argv0: self.0.cmd[0].clone(),
            path: env.get("PATH").cloned().unwrap_or_default(),
            home: env.get("HOME").cloned().unwrap_or_default(),
            emitted: HashSet::new(),
        })
    }

    /// The command that starts Claude for a turn, and its reaping parent's status file if it runs under one.
    fn command(
        &self,
        thread_id: &str,
        t: &Thread,
        effort: Option<&str>,
        mark: &str,
    ) -> std::io::Result<(tokio::process::Command, Option<std::path::PathBuf>)> {
        let mut argv = self.argv(thread_id, t, effort)?;
        // A resume of the thread's own session starts before the abort rows a stop or a kill left, as T3 Code's.
        let resume = (t.started && t.fork_from.is_none())
            .then(|| resume_from(&t.settings, &session_of(thread_id, t)));
        if let Some(Resume { at: Some(at) }) = &resume {
            // Before `--resume <session>`, which ends the command line.
            let end = argv.len().saturating_sub(2);
            argv.splice(end..end, ["--resume-session-at".to_string(), at.clone()]);
        }
        // Drain stderr independently; only the bounded, scrubbed tail is kept.
        // A turn that may end on its background wait runs under a reaping parent, which learns its shells' exit codes.
        let reaping =
            (cfg!(target_os = "linux") && t.settings.background_wait.is_some()).then(|| {
                #[cfg(test)]
                if let Some(path) = crate::reap::tests::STATUS_PATH.with(|p| p.borrow_mut().take())
                {
                    return path;
                }
                std::env::temp_dir().join(format!(
                    "{}{}",
                    crate::temp_names::CLAUDE_REAP,
                    uuid::Uuid::new_v4().simple()
                ))
            });
        let mut command = match &reaping {
            // A test binary runs the parent from one test, with everything it runs in the environment.
            Some(_) if cfg!(test) => {
                tokio::process::Command::new(reaper(std::path::Path::new("")).remove(0))
            }
            Some(path) => {
                // The reaping parent goes inside the turn's scope too, with the shells it keeps.
                let parent: Vec<_> = crate::turn_limits::prefix()
                    .into_iter()
                    .flatten()
                    .chain(reaper(path))
                    .collect();
                let mut c = crate::isolation::command_under(&parent, &argv[0]);
                c.args(&argv[1..]);
                c
            }
            None => {
                let mut c = super::harness_command(None, &argv[0]);
                c.args(&argv[1..]);
                c
            }
        };
        // Claude, or its reaping parent with Claude under it, leads a group of its own: a stop ends what the turn
        // started too, and a background-wait end, which kills Claude alone, leaves the shells it keeps in that group.
        super::new_group(&mut command);
        #[cfg(test)]
        if reaping.is_some() {
            command.args([
                "reap::tests::as_parent",
                "--exact",
                "--test-threads=1",
                // The reaper calls process::exit, so libtest would discard its captured stderr.
                "--nocapture",
                "-q",
            ]);
        }
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .current_dir(&t.settings.cwd);
        let mut env = turn_env(&t.settings);
        // A resumed session's first request otherwise goes out before its MCP servers (the tico tools among them)
        // connect, and Claude tells the turn they disconnected; T3 Code waits for them on every resume (a fork reads
        // a session too). A value the turn sets still wins.
        if (t.started || t.fork_from.is_some()) && !env.contains_key("MCP_CONNECTION_NONBLOCKING") {
            env.insert("MCP_CONNECTION_NONBLOCKING".into(), "0".into());
        }
        for name in RESUME_ENV {
            env.remove(name);
        }
        command.env_clear().envs(env);
        // Inherited by all the turn starts, a job that leaves its session too: what is left when it ends is stopped.
        command.env(crate::turn_sweep::MARK_ENV, mark);
        #[cfg(test)]
        if let Some(path) = &reaping {
            let mut args = vec![json!(path), json!("--")];
            args.extend(argv.iter().map(|a| json!(a)));
            command.env(crate::reap::tests::ARGS, Value::Array(args).to_string());
        }
        Ok((command, reaping))
    }

    pub fn start_turn(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        self.start_turn_with(thread_id, text, effort, vec![])
    }

    fn start_turn_with(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
        carried: Vec<String>,
    ) -> Result<String, HostError> {
        let turn = uuid::Uuid::new_v4().to_string();
        // Read before the turn takes the lock: a long transcript is read back a chunk at a time. A kept process
        // counts its own spend.
        let (thread, kept) = {
            let inner = self.inner();
            (inner.threads.get(thread_id).cloned(), inner.live.is_some())
        };
        let spent = thread
            .as_ref()
            .filter(|_| !kept)
            .and_then(|t| start_spent(t, thread_id));
        let (live, warm, miss, transcript_bytes) = {
            let mut inner = self.inner();
            if !inner.up {
                return Err(failed("claude host is not running"));
            }
            if inner.turn.is_some() {
                return Err(failed("claude host already has a turn running"));
            }
            let t = inner
                .threads
                .get(thread_id)
                .cloned()
                .ok_or_else(|| failed(format!("unknown claude thread {thread_id}")))?;
            let size = transcript(&t.settings, &session_of(thread_id, &t))
                .and_then(|p| std::fs::metadata(p).ok())
                .map(|m| m.len());
            if let Some(size) = size {
                inner.goal_offsets.insert(thread_id.into(), size);
            }
            // A process `reuse` left goes on, its token lent; with none, Claude starts.
            let pooled = std::mem::take(&mut inner.pooled);
            let reused = inner.live.take();
            let warm = reused.is_some();
            // A turn started without `reuse` (one the host itself carries on) says no more than that.
            let miss = inner.warm_miss.take().unwrap_or("not_reused");
            let live = match reused {
                Some(l) => {
                    l.scrub
                        .add(&crate::redact::env_secrets(&turn_env(&t.settings)));
                    l.stderr.clear();
                    l.attach(Some(self.0.tx.clone()));
                    self.0.allocation.mark();
                    inner.start_spent = l.cost.clone();
                    inner.warm.get_or_insert(pooled);
                    if let Some(unit) = l.unit.clone().filter(|u| !inner.units.contains(u)) {
                        inner.units.push(unit);
                    }
                    if let Some(th) = inner.threads.get_mut(thread_id) {
                        th.session_id = l.session.clone();
                    }
                    l
                }
                None => {
                    inner.start_spent = spent;
                    inner.warm.get_or_insert(false);
                    let key = self.fingerprint(thread_id, &t, effort).ok();
                    self.spawn(thread_id, &t, effort, &turn, key)
                        .map_err(|e| failed(format!("could not start claude: {e}")))?
                }
            };
            inner.reaping = live.reaping.clone();
            inner.mark = Some(live.mark.clone());
            inner.tracking = live.tracking.clone();
            inner.turn = Some((thread_id.into(), turn.clone()));
            inner.started_process = Some(live.exited.clone());
            inner.reply.insert(turn.clone(), String::new());
            inner.tools.clear();
            inner.thought_at = None;
            inner.context.remove(thread_id);
            (live, warm, (!warm).then_some(miss), size.unwrap_or(0))
        };
        // Spawned now: whatever the runner holds the turn for after this (a cold sign-in) is not Claude's boot.
        if !warm {
            self.mark("claude_spawned");
        }
        // The session Claude resumes, by size: whether resuming takes longer as a thread grows.
        crate::flight::fact(
            &self.attempt(),
            "transcript_bytes",
            serde_json::json!(transcript_bytes),
        );
        log(&format!(
            "claude[{}]: turn started {}pid {}{}",
            self.0.bot,
            if warm { "in kept " } else { "" },
            live.pid.map_or("?".into(), |p| p.to_string()),
            miss.map_or(String::new(), |m| format!(", not warm: {m}"))
        ));
        // `tool_events`: this run reports every tool call, so a run with none provably called none. `warm_miss`: why it
        // did not go on in a process an earlier turn left running, so the run's own events say it.
        let mut status = json!({"state": "active", "tool_events": true, "warm": warm});
        if let Some(miss) = miss {
            status["warm_miss"] = json!(miss);
        }
        self.emit(event("status", Some(thread_id), None, status));
        let host = self.clone();
        let (tid, t2, text, effort) = (
            thread_id.to_string(),
            turn.clone(),
            text.to_string(),
            effort.map(String::from),
        );
        let reader = tokio::spawn(async move {
            host.read_loop(live, warm, tid, t2, text, effort, carried)
                .await
        });
        self.inner().reader = Some(reader);
        Ok(turn)
    }

    /// Publishes the turn's pipe with the prompt and any carried follow-ups already queued, under one lock: a
    /// steer is let in only once the pipe is open, so it always lands after them. A turn stopped, or a host stopped,
    /// before then queues nothing: its process is stopped, and the turn ends.
    fn open_pipe(&self, tid: &str, live: &Live, text: &str, carried: Vec<String>) {
        let (tx, mut rx) = mpsc::unbounded_channel::<Option<String>>();
        let first = uuid::Uuid::new_v4().to_string();
        let stdin = live.stdin.clone();
        let capture = self.capture();
        // Its own task: a prompt can be larger than the pipe's buffer, and nothing else waits on it. Stdin closes on
        // `close` or a failed write; a pipe the turn let go of leaves it open for the next turn of a kept process.
        tokio::spawn(async move {
            while let Some(line) = rx.recv().await {
                let mut input = stdin.lock().await;
                let Some(line) = line else {
                    drop(input.take());
                    break;
                };
                let Some(s) = input.as_mut() else {
                    break;
                };
                if let Some(c) = &capture {
                    c.sent(&line);
                }
                if s.write_all(line.as_bytes()).await.is_err() || s.flush().await.is_err() {
                    drop(input.take());
                    break;
                }
            }
        });
        let mut inner = self.inner();
        let wait = inner
            .threads
            .get(tid)
            .and_then(|t| t.settings.background_wait);
        let reaping = inner.reaping.take();
        let keep = live.key.is_some() && live.lease.is_some();
        let lease = live.lease.clone();
        let mut pipe = Pipe {
            lines: tx,
            open: true,
            first: first.clone(),
            unread: HashSet::from([first.clone()]),
            order: vec![first],
            followups: vec![],
            cost: inner.start_spent.take(),
            awaiting: None,
            timed_out: false,
            limit_at: None,
            limit_text: None,
            background: 0,
            answered: false,
            stopper: live.stopper.clone(),
            held: vec![],
            task_calls: HashMap::new(),
            idle_since: None,
            wait,
            pid: live.pid,
            kept: None,
            reaping,
            interrupting: None,
            lease,
            keep,
            done: false,
            shut: false,
        };
        let stopped = !inner.up
            || inner
                .turn
                .as_ref()
                .is_some_and(|(_, turn)| inner.interrupted.contains(turn));
        if stopped {
            pipe.kill();
        } else {
            let _ = pipe.lines.send(Some(user_line(&pipe.first, text, None)));
            // Written right behind the prompt, they steer no running step.
            for text in carried {
                pipe.follow_up(&text, None);
            }
        }
        inner.pipe = Some(pipe);
    }

    /// Reads the turn's stream from `live`, a process kept from an earlier turn when `warm`, until the turn is over.
    #[allow(clippy::too_many_arguments)]
    async fn read_loop(
        &self,
        mut live: Live,
        mut warm: bool,
        tid: String,
        turn: String,
        mut text: String,
        effort: Option<String>,
        carried: Vec<String>,
    ) {
        let mut recovered = false;
        // What the turn starts with behind its prompt (a goal turn's task prompt), and on a restarted session the
        // follow-ups the missing one never read.
        let mut requeued: Vec<String> = carried;
        // Each Claude process of the turn (a restored session has two): the groups and scopes it left.
        let mut launched: Vec<(u32, Option<String>)> = vec![];
        // A kept process's turns all carry the mark it was started with.
        let mark = live.mark.clone();
        // Until the turn is swept, below.
        let mut _running = None;
        loop {
            _running = crate::turn_sweep::Running::new(&mark, live.tracking.clone());
            launched.extend(live.pid.map(|pid| (pid, live.stem.clone())));
            self.open_pipe(&tid, &live, &text, std::mem::take(&mut requeued));
            #[cfg(test)]
            let opened = self.inner().pipe_opened.clone();
            #[cfg(test)]
            if let Some(opened) = opened {
                opened(self);
            }
            let mut result: Option<Value> = None;
            let mut saw_event = false;
            // A kept process's output counts for this turn only from Claude's echo of its prompt, by the id it was
            // written with: whatever it says before is no turn's, and it is not kept again. Nor is one that does not
            // echo that id, as no later turn could tell its output from what came before.
            let first = self.inner().pipe.as_ref().map(|p| p.first.clone());
            let mut read = !warm;
            let (mut unattributed, mut echoed) = (false, false);
            // A kept Claude that names another session than the thread's, before or in its echo, is answering there.
            let mut elsewhere: Option<String> = None;
            let mut echo_by = (!read).then(|| Instant::now() + ECHO_WAIT);
            let mut unechoed = false;
            // What Claude runs is read once per process, when it says it is up.
            let mut init = warm;
            // Once Claude has exited, a job of its turn may still hold its output open: what is left is read for a
            // short while, then the turn is over.
            let mut exited = live.exited.clone();
            let mut gone_at: Option<Instant> = None;
            let (pid, reaping) = (live.pid, live.reaping.clone());
            {
                let lines = &mut live.stdout;
                loop {
                    if self.inner().pipe.as_ref().is_some_and(|p| p.done) {
                        break;
                    }
                    let deadline = self.inner().pipe.as_ref().and_then(|p| {
                        p.awaiting
                            .into_iter()
                            .chain(p.limit_at)
                            .chain(p.wait_deadline())
                            .chain(gone_at)
                            .chain(echo_by.filter(|_| !read))
                            .min()
                    });
                    let next = tokio::select! {
                        l = lines.next_line() => Some(l),
                        _ = tokio::time::sleep_until(deadline.unwrap_or_else(Instant::now)), if deadline.is_some() => None,
                        _ = exited.wait_for(|e| e.is_some()), if gone_at.is_none() => {
                            gone_at = Some(Instant::now() + CLOSE_WAIT);
                            continue;
                        }
                    };
                    let line = match next {
                        None => {
                            if gone_at.is_some_and(|at| at <= Instant::now()) {
                                break;
                            }
                            if self.end_waiting().await {
                                continue;
                            }
                            let mut inner = self.inner();
                            if !read && echo_by.is_some_and(|at| at <= Instant::now()) {
                                echo_by = None;
                                unechoed = true;
                                if let Some(p) = inner.pipe.as_mut() {
                                    p.kill(); // the reader sees EOF and fails the turn
                                }
                                continue;
                            }
                            if let Some(p) = inner.pipe.as_mut() {
                                if p.limit_at.is_some_and(|at| at <= Instant::now()) {
                                    // A limit with no `result` behind it: stdin stays open for steers, so Claude
                                    // can wait there with no model work at all. End the turn as limited.
                                    p.limit_at = None;
                                    p.awaiting = None;
                                    p.kill();
                                    continue;
                                }
                                if p.awaiting.is_some() && p.open && !p.unread.is_empty() {
                                    p.awaiting = None;
                                    p.timed_out = true;
                                    p.kill(); // the reader sees EOF and fails the turn
                                } else {
                                    p.awaiting = None;
                                }
                            }
                            continue;
                        }
                        Some(Ok(Some(line))) => line,
                        Some(_) => break,
                    };
                    if let Some(c) = self.capture() {
                        c.received(&line);
                    }
                    {
                        let mut inner = self.inner();
                        if let Some(p) = inner.pipe.as_mut().filter(|p| p.awaiting.is_some()) {
                            p.awaiting =
                                Some(Instant::now() + Duration::from_secs(STEER_READ_TIMEOUT_S));
                        }
                    }
                    let line = line.trim();
                    if line.is_empty() {
                        continue;
                    }
                    let Ok(msg) = serde_json::from_str::<Value>(line) else {
                        continue;
                    };
                    // The session's own messages, as Claude writes them to its transcript (`missed_transcript`).
                    if matches!(msg["type"].as_str(), Some("user" | "assistant"))
                        && !crate::util::truthy(msg.get("parent_tool_use_id"))
                    {
                        if let Some(uuid) = msg["uuid"].as_str() {
                            live.emitted.insert(uuid.to_string());
                        }
                    }
                    let replay = msg["type"] == "user"
                        && crate::util::truthy(msg.get("isReplay"))
                        && !crate::util::truthy(msg.get("parent_tool_use_id"));
                    let own = replay && msg["uuid"].as_str() == first.as_deref();
                    let kind = (msg["type"].as_str(), msg["subtype"].as_str());
                    if !read && (own || kind == (Some("system"), Some("init"))) {
                        if let Some(other) = msg["session_id"]
                            .as_str()
                            .filter(|s| Some(*s) != live.session.as_deref())
                        {
                            elsewhere = Some(other.to_string());
                            if let Some(p) = self.inner().pipe.as_mut() {
                                p.kill();
                            }
                            break;
                        }
                    }
                    echoed |= own;
                    read |= own;
                    if !read {
                        // Before the echo Claude says how it stands, which is no turn's output: its init, state
                        // changes, hooks, command lifecycle and rate limits. Only its init and rate limits are acted
                        // on. Anything else is work of its own, or not known: a compaction, background tasks, output,
                        // another echo.
                        let standing = match kind {
                            (
                                Some("system"),
                                Some("compact_boundary" | "background_tasks_changed"),
                            ) => false,
                            (Some("system" | "command_lifecycle" | "rate_limit_event"), _) => true,
                            _ => false,
                        };
                        if !standing {
                            unattributed = true;
                            continue;
                        }
                        if !matches!(
                            kind,
                            (Some("system"), Some("init")) | (Some("rate_limit_event"), _)
                        ) {
                            continue;
                        }
                    }
                    if !init && msg["type"] == "system" && msg["subtype"] == "init" {
                        init = true;
                        live.helpers = descendants(pid, reaping.as_deref());
                    }
                    if replay {
                        self.replayed(msg.get("uuid").and_then(|u| u.as_str()));
                    } else if self.on_message(&msg, &tid, &turn) {
                        if self.before_prompt(&msg) {
                            continue;
                        }
                        self.mark("claude_result");
                        self.settle(&turn, &msg);
                        self.track_wait(&msg);
                        result = Some(msg);
                        continue;
                    } else {
                        saw_event = true;
                    }
                    self.track_wait(&msg);
                }
            }
            let (unread, followups, timed_out, limit_text, held) = {
                let mut inner = self.inner();
                match inner.pipe.as_mut() {
                    Some(p) => {
                        if !p.done {
                            p.close();
                        }
                        p.awaiting = None;
                        p.limit_at = None;
                        (
                            p.unread.iter().any(|m| *m != p.first),
                            std::mem::take(&mut p.followups),
                            p.timed_out,
                            p.limit_text.take(),
                            p.done,
                        )
                    }
                    None => (false, vec![], false, None, false),
                }
            };
            let (kept, reaping) = self
                .inner()
                .pipe
                .as_ref()
                .map_or((false, false), |p| (p.kept.is_some(), p.reaping.is_some()));
            let mut stopped_after_eof = false;
            let rc = if held {
                // Kept running for the thread's next turn.
                0
            } else if kept && reaping {
                // Its parent stays for the shells it kept; the turn is over now.
                live.spare = true;
                0
            } else {
                match tokio::time::timeout(CLOSE_WAIT, live.exit_code()).await {
                    Ok(code) => code,
                    Err(_) => {
                        stopped_after_eof = true;
                        let grace = live.lease.as_ref().map_or(STOP_TIMEOUT, |l| l.revoke());
                        live.stopper.terminate(grace);
                        live.exit_code().await
                    }
                }
            };
            // Killed on its wait, after its answer, or stopped by this host for staying up after a result with no
            // error: the turn completed. After an error result the stop's code stands, so the missing-session restart
            // below still runs.
            let errored = result
                .as_ref()
                .is_some_and(|r| crate::util::truthy(r.get("is_error")));
            let by_host =
                stopped_after_eof && !errored && (rc == -libc::SIGTERM || rc == -libc::SIGKILL);
            let rc = if (kept && rc == -libc::SIGKILL) || by_host {
                0
            } else {
                rc
            };
            let clean = result
                .as_ref()
                .is_some_and(|r| !crate::util::truthy(r.get("is_error")))
                && rc == 0;
            if timed_out {
                self.emit(event("diagnostic", Some(&tid), Some(&turn), json!({"end_reason": format!("Timeout: follow-up read limit ({STEER_READ_TIMEOUT_S} seconds)")})));
            }
            let failure = if let Some(other) = &elsewhere {
                live.key = None;
                Some(format!(
                    "Claude's kept process went on in another session ({other}); it was stopped"
                ))
            } else if unechoed {
                Some(format!(
                    "Claude's kept process did not take the message within {} s; it was stopped",
                    ECHO_WAIT.as_secs()
                ))
            } else if timed_out {
                Some(format!("Claude did not read a follow-up message within {STEER_READ_TIMEOUT_S} s; it was not applied"))
            } else if let Some(text) = limit_text.filter(|_| result.is_none()) {
                Some(text)
            } else if unread && clean {
                Some(
                    "Claude exited before reading a follow-up message; it was not applied"
                        .to_string(),
                )
            } else {
                None
            };
            if held {
                live.stderr.settle().await;
            } else {
                live.stderr.drained().await;
            }
            let tail = stderr_tail(&mut live.stderr);
            // Claude answers only with an error result when the session file is not on this computer: restart once
            // as a new session under the same id. Never after an event. A follow-up that went in meanwhile did nothing
            // there either, so the new session is given it again after its prompt.
            let missing = result.as_ref().is_some_and(|r| {
                error_text(Some(r), rc, &tail).starts_with("No conversation found with session ID")
            });
            if missing && !recovered && !saw_event && rc != 0 {
                let retry = {
                    let mut inner = self.inner();
                    let up = inner.up && !inner.interrupted.contains(&turn);
                    match inner.threads.get_mut(&tid) {
                        Some(t)
                            if up
                                && !t.settings.require_existing_session
                                && (t.started || t.fork_from.is_some()) =>
                        {
                            t.started = false;
                            t.fork_from = None;
                            t.session_id = None;
                            t.restored = true;
                            let t = t.clone();
                            // A new session: Claude restores no earlier spend.
                            inner.start_spent = Some(Spent::default());
                            let key = self.fingerprint(&tid, &t, effort.as_deref()).ok();
                            self.spawn(&tid, &t, effort.as_deref(), &mark, key)
                                .ok()
                                .inspect(|l| {
                                    inner.reaping = l.reaping.clone();
                                    inner.tracking = l.tracking.clone();
                                })
                        }
                        _ => None,
                    }
                };
                if let Some(l) = retry {
                    live = l;
                    warm = false;
                    recovered = true;
                    requeued = followups;
                    // The new session holds none of what the short prompt left out.
                    let full = {
                        let mut inner = self.inner();
                        inner.refresh.remove(&tid);
                        inner.full_prompts.remove(&tid)
                    };
                    if let Some(full) = full {
                        text = full;
                    }
                    self.emit(event(
                        "diagnostic",
                        Some(&tid),
                        Some(&turn),
                        json!({"text": RESTORING}),
                    ));
                    continue;
                }
            }
            // A process under Claude beyond what it ran when it said it was up is the turn's own work, which would read
            // the next attempt's token; what Claude said before echoing the prompt was no turn's. Either way, or when
            // either cannot be told, the process is not kept again, and goes with all it runs when the attempt lets go
            // of it.
            let unkept = if !held || live.key.is_none() {
                None
            } else if unattributed {
                Some("unattributed_output")
            } else if !echoed {
                Some("prompt_not_echoed")
            } else {
                match (
                    &live.helpers,
                    descendants(live.pid, live.reaping.as_deref()),
                ) {
                    (Some(h), Some(now)) if now.is_subset(h) => None,
                    (Some(_), Some(_)) => Some("helper_running"),
                    _ => Some("helpers_unknown"),
                }
            };
            if let Some(why) = unkept {
                log(&format!("claude[{}]: process not kept: {why}", self.0.bot));
                live.key = None;
            }
            self.sweep(&tid, &turn, &mark, &launched, held.then_some(&live))
                .await;
            #[cfg(test)]
            {
                let hook = self.inner().during_sweep.clone();
                if let Some(hook) = hook {
                    hook(self);
                }
            }
            if held {
                // Given back before the turn is reported over, so the attempt's release finds it. Re-check under the
                // lock: an interrupt or stop during `sweep` closed stdin and signalled the process, so stop it instead
                // of parking a dying `Live`.
                let stop_live = {
                    let mut inner = self.inner();
                    let still_keep = !inner.interrupted.contains(&turn)
                        && inner.up
                        && inner.pipe.as_ref().is_none_or(|p| !p.shut);
                    if still_keep {
                        live.session = inner.threads.get(&tid).and_then(|t| t.session_id.clone());
                        // A result with no count (a stop's) leaves the last one standing.
                        if let Some(cost) = inner.pipe.as_ref().and_then(|p| p.cost.clone()) {
                            live.cost = Some(cost);
                        }
                        if let Some(old) = inner.live.replace(live) {
                            drop(inner);
                            tokio::spawn(async move { old.stop().await });
                        }
                        None
                    } else {
                        Some(live)
                    }
                };
                if let Some(mut live) = stop_live {
                    live.key = None;
                    live.stop().await;
                }
                #[cfg(test)]
                {
                    let hook = self.inner().parked.clone();
                    if let Some(hook) = hook {
                        hook(self);
                    }
                }
            }
            self.finish(&tid, &turn, result, rc, &tail, failure);
            return;
        }
    }

    /// Stops what the ended turn left running (crate::turn_sweep) and says so on the turn. Claude has exited, was
    /// killed on its wait (then the shells it kept stay with what they run, and their reaping parent stays for them),
    /// or is kept for the thread's next turn (`held`: then it stays with all it runs).
    async fn sweep(
        &self,
        tid: &str,
        turn: &str,
        mark: &str,
        launched: &[(u32, Option<String>)],
        held: Option<&Live>,
    ) {
        // Let go here, so its macOS watch ends with the process that holds it (a kept one) or now.
        let tracking = self.inner().tracking.take();
        let target = if let Some(live) = held {
            live.leftovers(true)
        } else {
            let inner = self.inner();
            let (keep, keep_trees) = match inner
                .pipe
                .as_ref()
                .and_then(|p| p.kept.as_ref().map(|k| (p, k)))
            {
                Some((p, kept)) => (
                    p.reaping.as_ref().and(p.pid).into_iter().collect(),
                    kept.iter()
                        .filter_map(|k| k["pid"].as_u64())
                        .map(|pid| pid as u32)
                        .collect(),
                ),
                None => (vec![], vec![]),
            };
            crate::turn_sweep::Turn {
                mark: mark.to_string(),
                groups: launched.iter().map(|(pid, _)| *pid).collect(),
                cgroups: launched
                    .iter()
                    .filter_map(|(pid, stem)| crate::turn_limits::scope_dir(stem.as_deref(), *pid))
                    .collect(),
                keep,
                keep_trees,
                tracking,
            }
        };
        if let Some(report) =
            crate::turn_sweep::finish(target, &format!("claude[{}]", self.0.bot), None).await
        {
            self.emit(event("diagnostic", Some(tid), Some(turn), report));
        }
    }

    /// Claude read message `mid`; one missing or not written here stands for the oldest unread message.
    fn replayed(&self, mid: Option<&str>) {
        let mut inner = self.inner();
        let mut log_fallback = false;
        if let Some(p) = inner.pipe.as_mut() {
            let mid = match mid.filter(|m| p.order.iter().any(|o| o == m)) {
                Some(m) => Some(m.to_string()),
                None => {
                    log_fallback = true;
                    p.order.iter().find(|m| p.unread.contains(*m)).cloned()
                }
            };
            if let Some(m) = mid {
                p.unread.remove(&m);
            }
            if p.awaiting.is_some() && p.unread.iter().all(|m| *m == p.first) {
                p.awaiting = None; // read: its own result follows
            }
        }
        if log_fallback && !inner.replay_fallback_logged {
            inner.replay_fallback_logged = true;
            drop(inner);
            log(&format!("claude[{}]: a replayed message did not carry the uuid written; counting replays in order instead", self.0.bot));
        }
    }

    /// Starts or stops the clock on an answered turn that waits only on its background shells: any model work, a
    /// follow-up or a finished task stops it.
    fn track_wait(&self, msg: &Value) {
        let mut inner = self.inner();
        let Some(p) = inner.pipe.as_mut() else { return };
        let worked = matches!(
            msg["type"].as_str(),
            Some("assistant") | Some("stream_event")
        ) || (msg["type"] == "user" && !crate::util::truthy(msg.get("isReplay")))
            || msg["subtype"] == "task_notification";
        if worked || !p.only_waiting() {
            p.idle_since = None;
        }
        if !worked && p.only_waiting() && p.idle_since.is_none() {
            p.idle_since = Some(Instant::now());
        }
    }

    /// The turn has waited its bound on nothing but its shells: it ends as completed and its shells run on. Claude is
    /// killed outright, since a stop lets it end them first.
    async fn end_waiting(&self) -> bool {
        let (pid, reaper, held, waited) = {
            let mut inner = self.inner();
            let inner = &mut *inner;
            let Some(p) = inner.pipe.as_mut() else {
                return false;
            };
            if !p.wait_deadline().is_some_and(|at| at <= Instant::now()) || p.kept.is_some() {
                return false;
            }
            if !p.only_waiting() {
                p.idle_since = None;
                return false;
            }
            // Taken under the lock that `steer` takes: from here a follow-up is refused and goes to the next turn,
            // never accepted into a Claude about to be killed.
            p.close();
            p.idle_since = None;
            p.kept = Some(vec![]);
            let mut held = p.held.clone();
            for t in held.iter_mut() {
                let call = p.task_calls.get(t["task_id"].as_str().unwrap_or_default());
                if let Some(c) = call
                    .and_then(|c| inner.tools.get(c))
                    .and_then(|c| c.command.clone())
                {
                    t["ci_watch"] = ci_watch(&c).unwrap_or(Value::Null);
                    t["command"] = json!(c);
                }
            }
            // Under a reaping parent, the pid the runner holds is the parent's; Claude is its child.
            let claude = match &p.reaping {
                Some(path) => crate::reap::claude(path),
                None => p.pid,
            };
            // The parent that is to learn the shells' exit codes.
            let reaper = p.reaping.as_ref().and(p.pid);
            (claude, reaper, held, p.wait.unwrap_or_default())
        };
        // `ps` and `lsof` (per shell, on a Mac) run on the blocking pool, not on one of the runtime's async workers, and
        // the strays they find are stopped there too, with no await between finding and signalling them.
        let tasks = held.clone();
        #[cfg(test)]
        let host = self.clone();
        let (kept, strays) = crate::util::off_worker(move || {
            #[cfg(test)]
            tests::before_discovery(&host);
            // Claude is held still from here until it is killed: it reaps a shell that ends meanwhile, and the exit code
            // would go with it. A shell it cannot reap goes to the reaping parent when Claude dies.
            if let (Some(claude), Some(reaper)) = (pid, reaper) {
                hold(claude, reaper);
            }
            let kept = pid.map(|pid| shells_of(pid, &tasks)).unwrap_or_default();
            let kept_pids: Vec<u32> = kept
                .iter()
                .filter_map(|k| k["pid"].as_u64())
                .map(|p| p as u32)
                .collect();
            let strays = pid
                .map(|pid| strays_of(pid, &kept_pids))
                .unwrap_or_default();
            for stray in &strays {
                // SAFETY: a process under the Claude this turn started, found a moment ago; Claude has not exited.
                unsafe { libc::kill(*stray as i32, libc::SIGKILL) };
            }
            #[cfg(test)]
            tests::after_discovery(&host, &kept_pids);
            (kept, strays)
        })
        .await;
        let ((tid, turn), reaping) = {
            let mut inner = self.inner();
            let ids = inner.turn.clone().unwrap_or_default();
            let mut reaping = None;
            if let Some(p) = inner.pipe.as_mut() {
                p.kept = Some(kept.clone());
                match &p.reaping {
                    Some(path) => {
                        reaping = Some(path.display().to_string());
                        p.stopper.signal(crate::reap::KEEP);
                    }
                    None => p.stopper.kill(),
                }
            } else if let (Some(claude), Some(_)) = (pid, reaper) {
                // The turn was cut short meanwhile. What stops it asks Claude to end first.
                // SAFETY: SIGCONT does nothing to a process that runs.
                unsafe { libc::kill(claude as i32, libc::SIGCONT) };
            }
            (ids, reaping)
        };
        let names: Vec<String> = held.iter().map(|t| text_of(&t["description"])).collect();
        log(&format!(
            "claude[{}]: turn ended: background wait ({} of {} shells kept)",
            self.0.bot,
            kept.len(),
            held.len()
        ));
        self.emit(event(
            "diagnostic",
            Some(&tid),
            Some(&turn),
            json!({"text": format!("Turn ended: background wait. The answer was in and only background commands were left: {}.", names.join("; ")),
                   "background_wait": {"waited_s": waited.as_secs(), "commands": held.len(), "kept": kept.len()}}),
        ));
        // This computer's side of it: pids, files and commands stay off the run's events.
        self.emit(event(
            "background_kept",
            Some(&tid),
            Some(&turn),
            json!({"kept": kept, "status_file": reaping, "stopped": strays}),
        ));
        true
    }

    /// A resumed session first reports what its previous process left (a background task it no longer runs) and
    /// closes that with an empty, successful `result` of no model turns, before it reads this turn's prompt: that one
    /// answers nothing. An error result before the prompt (a session not on this computer, a refused sign-in) is the
    /// turn's outcome, and stays one.
    fn before_prompt(&self, result: &Value) -> bool {
        let empty = result["subtype"] == "success"
            && !crate::util::truthy(result.get("is_error"))
            && result["result"].as_str().is_none_or(str::is_empty);
        empty
            && result["num_turns"] == 0
            && self
                .inner()
                .pipe
                .as_ref()
                .is_some_and(|p| p.unread.contains(&p.first))
    }

    /// A `result` arrived: the turn is over when Claude read every message written to it.
    fn settle(&self, turn: &str, result: &Value) {
        let (inp, out) = usage_tokens(&result["usage"]);
        let mut inner = self.inner();
        // `total_cost_usd` and `modelUsage` are the session's whole spend, a resumed one's from before this process
        // too: the turn is charged what they grew by since the process's last known count.
        let before = inner.pipe.as_ref().and_then(|p| p.cost.clone());
        let now = Spent::of_result(result);
        let added = before
            .as_ref()
            .zip(now.as_ref())
            .and_then(|(b, n)| n.since(b, inp + out));
        let u = inner.usage.entry(turn.into()).or_default();
        if inp + out > 0 {
            u.add_result_counts(result);
        } else {
            // A step cut short ends on a result of no usage though its request ran, and a /compact's
            // summary request is in no stream at all. The session's count has both, when its start is known; else
            // the stream's requests since the last result do.
            match added.filter(|(_, t)| t.iter().any(|n| *n > 0)) {
                Some((_, [i, c, w, o])) => {
                    u.input += i + c + w;
                    u.cached += c;
                    // The session's count says nothing of the writes' TTL.
                    u.cache_write += w;
                    u.cache_write_unsplit |= w > 0;
                    u.output += o;
                }
                None => {
                    u.add_unsettled();
                }
            }
        }
        u.settled = u.requests.len();
        match (&now, added) {
            (_, Some((cost, _))) => u.cost = Some(u.cost.unwrap_or(0.0) + cost),
            (Some(n), None) if n.cost > 0.0 => u.cost_unknown = true,
            _ => {}
        }
        if let Some(p) = inner.pipe.as_mut() {
            // This process's own count from here on, whatever it started from; none, and the next is unknown.
            p.cost = now;
            let first = p.first.clone();
            p.unread.remove(&first);
            if crate::util::truthy(result.get("is_error")) {
                p.close();
            } else if p.unread.is_empty() {
                // With background work running Claude stays up and wakes itself when it ends; stdin stays open
                // so a follow-up meanwhile is read at once instead of waiting for that work.
                p.answered = true;
                p.close_if_done();
            } else {
                p.awaiting = Some(Instant::now() + Duration::from_secs(STEER_READ_TIMEOUT_S));
            }
        }
    }

    /// One stream-json line to host events; true when it is the turn's result.
    fn on_message(&self, msg: &Value, tid: &str, turn: &str) -> bool {
        if msg.is_object() {
            // Before the call's own `tool` event, so the thread reads the line and then the call it introduces.
            self.progress_line(msg, tid, turn);
            self.on_tools(msg, tid, turn);
        }
        if let Some((id, tokens)) = request_usage(msg) {
            self.inner()
                .usage
                .entry(turn.into())
                .or_default()
                .record_request(msg, id, tokens);
        }
        if !msg.is_object() || crate::util::truthy(msg.get("parent_tool_use_id")) {
            return false; // subagent traffic is not the bot's reply
        }
        if let Some(status) = crate::goals::claude_status(msg) {
            self.emit(event("goal", Some(tid), None, Value::Object(status)));
            return false;
        }
        match msg["type"].as_str().unwrap_or_default() {
            "stream_event" => {
                if let Some(p) = self.inner().pipe.as_mut() {
                    p.limit_at = None;
                }
                let ev = &msg["event"];
                let delta = &ev["delta"];
                self.thinking_signal(ev, tid, turn);
                if ev["type"] == "content_block_delta" && delta["type"] == "text_delta" {
                    if let Some(text) = voice_delta(msg) {
                        self.emit(event(
                            "delta",
                            Some(tid),
                            Some(turn),
                            json!({"text": text, "delta_kind": "text"}),
                        ));
                    }
                }
            }
            "assistant" => {
                // A reply the limit blocked carries the limit itself, and Claude does not repeat an unchanged
                // `rate_limit_event`, so this may be the only sign of it.
                if msg["error"] == "rate_limit" || msg["api_error"] == "usage_limit_reached" {
                    self.rate_limit_info(&msg["api_error_params"]["rate_limit_info"], tid, turn);
                }
                if msg["error"] == "authentication_failed" {
                    self.inner().auth_failed.insert(turn.into());
                }
                let m = &msg["message"];
                let blocks = m["content"].as_array().map_or(&[][..], Vec::as_slice);
                let last_tool = blocks.iter().rposition(|b| b["type"] == "tool_use");
                let trailing = &blocks[last_tool.map_or(0, |last| last + 1)..];
                let progress = last_tool.is_some() && !trailing.iter().any(|b| b["type"] == "text");
                let text: String = if progress { blocks } else { trailing }
                    .iter()
                    .filter(|c| c["type"] == "text")
                    .map(|c| c["text"].as_str().unwrap_or_default())
                    .collect();
                let id = m.get("id").cloned().unwrap_or(Value::Null);
                let limit = limit_notice(msg, &text);
                let mut inner = self.inner();
                if last_tool.is_some() {
                    inner.reply.remove(turn);
                }
                if limit {
                    inner
                        .limited
                        .entry(turn.into())
                        .or_insert(LimitSource::Notice);
                }
                if let Some(p) = inner.pipe.as_mut() {
                    if limit {
                        p.limit_at = Some(Instant::now() + LIMIT_SETTLE);
                        p.limit_text = Some(text.trim().to_string())
                            .filter(|t| !t.is_empty())
                            .or(p.limit_text.take());
                    } else {
                        p.limit_at = None; // the model is working: whatever limit came first did not stop it
                    }
                }
                if !text.is_empty()
                    && inner.last_message.get(turn) != Some(&(id.clone(), text.clone()))
                {
                    inner
                        .last_message
                        .insert(turn.into(), (id.clone(), text.clone()));
                    if !progress {
                        inner.reply.insert(turn.into(), text.clone());
                    }
                    drop(inner);
                    let mut fields = json!({"text": text, "final": false, "item_id": id});
                    if progress {
                        fields["progress"] = json!(true);
                    }
                    self.emit(event("message", Some(tid), Some(turn), fields));
                }
            }
            "system" if msg["subtype"] == "background_tasks_changed" => {
                if let Some(p) = self.inner().pipe.as_mut() {
                    // Claude does not wait for an ambient watcher or a task already awaited, so neither holds the turn.
                    let held = |t: &&Value| t["ambient"] != true && t["awaited"] != true;
                    p.held = msg["tasks"]
                        .as_array()
                        .map_or(vec![], |t| t.iter().filter(held).cloned().collect());
                    p.background = p.held.len();
                    p.close_if_done();
                }
            }
            "system" if msg["subtype"] == "compact_boundary" => {
                // Claude summarised the session, manually or on its own: what earlier turns said may be gone. A turn
                // whose prompt left out what the session already held is given it again at once, after each compaction.
                let mut inner = self.inner();
                inner.compacted.insert(tid.into());
                let running = inner
                    .turn
                    .as_ref()
                    .is_some_and(|(t, u)| t == tid && u == turn);
                if let Some(text) = inner.refresh.get(tid).cloned().filter(|_| running) {
                    if let Some(p) = inner
                        .pipe
                        .as_mut()
                        .filter(|p| p.open && p.limit_at.is_none())
                    {
                        p.follow_up(&text, None);
                        inner.refreshed.insert(tid.into());
                    }
                }
            }
            "system" if msg["subtype"] == "init" => {
                self.mark("claude_init");
                let session = msg["session_id"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or(tid)
                    .to_string();
                if let Some(t) = self.inner().threads.get_mut(tid) {
                    // Claude owns the id now: resume from here on.
                    t.started = true;
                    t.fork_from = None;
                    t.session_id = Some(session.clone());
                }
                // The session is up: a new thread is saved, and the one it replaces let go, only now (execute.rs Fresh).
                self.emit(event(
                    "thread_confirmed",
                    Some(tid),
                    Some(turn),
                    json!({"session_id": session}),
                ));
            }
            "rate_limit_event" => self.rate_limit_info(&msg["rate_limit_info"], tid, turn),
            "control_response" => {
                let mut inner = self.inner();
                if let Some(p) = inner.pipe.as_mut() {
                    // Claude took the stop: the turn is over, and Claude is closed (`Pipe::end`).
                    if p.interrupting.is_some()
                        && msg["response"]["request_id"].as_str() == p.interrupting.as_deref()
                    {
                        p.close();
                    }
                }
            }
            "result" => {
                if let Some(p) = self
                    .inner()
                    .pipe
                    .as_mut()
                    .filter(|p| p.interrupting.is_some())
                {
                    p.close();
                }
                return true;
            }
            _ => {}
        }
        false
    }

    /// On Claude 5.1+ what the model says before a tool call comes as a second thinking block of the message, right
    /// before the `tool_use`: that block is shown as a `message`, as T3 Code does (ClaudeAdapterV2.ts, MIT, (c) 2026
    /// T3 Tools Inc.). It is marked `progress`: shown in the thread, never the turn's reply (drive.rs). Subagents'
    /// messages are not the bot's.
    fn progress_line(&self, msg: &Value, tid: &str, turn: &str) {
        if crate::util::truthy(msg.get("parent_tool_use_id")) {
            return;
        }
        // A call reported before its input streams (`starts_before_input`) is introduced by its line then: the
        // thinking block before it is the turn's last, of the message streaming.
        let (ev, block) = (&msg["event"], &msg["event"]["content_block"]);
        if msg["type"] == "stream_event" && ev["type"] == "message_start" {
            let mut inner = self.inner();
            if inner
                .thinking
                .get(turn)
                .is_some_and(|t| t.message != ev["message"]["id"])
            {
                inner.thinking.remove(turn);
            }
            return;
        }
        if msg["type"] == "stream_event"
            && ev["type"] == "content_block_start"
            && block["type"] == "tool_use"
            && starts_before_input(block["name"].as_str().unwrap_or_default())
        {
            let update = self
                .inner()
                .thinking
                .remove(turn)
                .filter(Thinking::is_update);
            if let Some(t) = update {
                self.emit_progress(&t.message, t.text, tid, turn);
            }
            return;
        }
        if msg["type"] != "assistant" {
            return;
        }
        let m = &msg["message"];
        let id = m.get("id").cloned().unwrap_or(Value::Null);
        let model = m["model"].as_str().unwrap_or_default();
        let mut lines = vec![];
        {
            let mut inner = self.inner();
            for b in m["content"].as_array().into_iter().flatten() {
                if b["type"] == "thinking" {
                    let follows_thinking =
                        inner.thinking.get(turn).is_some_and(|t| t.message == id);
                    let text = b["thinking"].as_str().unwrap_or_default().to_string();
                    inner.thinking.insert(
                        turn.into(),
                        Thinking {
                            message: id.clone(),
                            model: model.into(),
                            text,
                            follows_thinking,
                        },
                    );
                    continue;
                }
                if let Some(t) = inner
                    .thinking
                    .remove(turn)
                    .filter(|t| b["type"] == "tool_use" && t.message == id && t.is_update())
                {
                    lines.push(t.text);
                }
            }
        }
        for text in lines {
            self.emit_progress(&id, text, tid, turn);
        }
    }

    fn emit_progress(&self, message: &Value, text: String, tid: &str, turn: &str) {
        let item = format!("{}:thinking", message.as_str().unwrap_or_default());
        self.emit(event(
            "message",
            Some(tid),
            Some(turn),
            json!({"text": text, "final": false, "progress": true, "item_id": item}),
        ));
    }

    /// While the model thinks, an empty `thought` delta: as each thinking block starts, and then at most once every
    /// THOUGHT_EVERY. The thinking's words stay with Claude.
    fn thinking_signal(&self, ev: &Value, tid: &str, turn: &str) {
        let starts =
            ev["type"] == "content_block_start" && ev["content_block"]["type"] == "thinking";
        let thinks = ev["type"] == "content_block_delta" && ev["delta"]["type"] == "thinking_delta";
        if !starts && !thinks {
            return;
        }
        {
            let mut inner = self.inner();
            let now = Instant::now();
            if !starts
                && inner
                    .thought_at
                    .is_some_and(|at| now.duration_since(at) < THOUGHT_EVERY)
            {
                return;
            }
            inner.thought_at = Some(now);
        }
        self.emit(event(
            "delta",
            Some(tid),
            Some(turn),
            json!({"text": "", "delta_kind": "thought"}),
        ));
    }

    /// `tool` events from one stream-json line: a call starting (`tool_use`), moving to the background
    /// (`task_started`), ending (`tool_result`), or a backgrounded call finishing (`task_notification`). A subagent's
    /// start and end carry `subagent`; a background call's carry `background`.
    fn on_tools(&self, msg: &Value, tid: &str, turn: &str) {
        let parent = msg["parent_tool_use_id"].as_str().filter(|p| !p.is_empty());
        let blocks = || msg["message"]["content"].as_array().into_iter().flatten();
        if msg["subtype"] == "task_started" {
            if let (Some(task), Some(call), Some(p)) = (
                msg["task_id"].as_str(),
                msg["tool_use_id"].as_str(),
                self.inner().pipe.as_mut(),
            ) {
                p.task_calls.insert(task.into(), call.into());
            }
        }
        match (
            msg["type"].as_str().unwrap_or_default(),
            msg["subtype"].as_str().unwrap_or_default(),
        ) {
            ("assistant", _) => {
                for b in blocks().filter(|b| b["type"] == "tool_use") {
                    self.tool_started(b, parent, tid, turn, false);
                }
            }
            // The call is reported as the model starts writing it: a large input (a file being written) can take
            // minutes to stream, and the turn would read as still on its last call until then.
            ("stream_event", _) => {
                let (ev, block) = (&msg["event"], &msg["event"]["content_block"]);
                if ev["type"] == "content_block_start"
                    && block["type"] == "tool_use"
                    && starts_before_input(block["name"].as_str().unwrap_or_default())
                {
                    self.tool_started(block, parent, tid, turn, true);
                }
            }
            ("user", _) => {
                // A subagent moved to the background mid-call (a steer asks for that) returns at once with a launch
                // result, `tool_use_result.status` "async_launched", before or after its `task_updated` says so: the
                // call goes on until its `task_notification`. The structured result is the message's one call's.
                let results = blocks().filter(|b| b["type"] == "tool_result").count();
                let launched = results == 1 && msg["tool_use_result"]["status"] == "async_launched";
                for b in blocks().filter(|b| b["type"] == "tool_result") {
                    let status = if crate::util::truthy(b.get("is_error")) {
                        "failed"
                    } else {
                        "completed"
                    };
                    let id = b["tool_use_id"].as_str().unwrap_or_default();
                    if launched && status == "completed" {
                        self.moved_to_background(id, tid, turn);
                        continue;
                    }
                    let ended = self.tool_ended(id, status, false, &Value::Null, tid, turn);
                    if let (Some(call), "failed") = (ended, status) {
                        // A failed call's command and the end of what it printed, for the run's capture only. A
                        // failed Bash result starts `Exit code N`.
                        let text = result_text(&b["content"]);
                        let code = text
                            .strip_prefix("Exit code ")
                            .and_then(|r| r.lines().next())
                            .and_then(|n| n.trim().parse().ok());
                        self.emit(crate::run_diagnostics::failed_tool(
                            id,
                            &call.name,
                            &call.input,
                            &text,
                            code,
                        ));
                    }
                }
            }
            ("system", "task_started") if msg["is_backgrounded"] == true => {
                let id = msg["tool_use_id"].as_str().unwrap_or_default();
                self.moved_to_background(id, tid, turn);
            }
            // A task started in the foreground and moved to the background later, by its task id.
            ("system", "task_updated") if msg["patch"]["is_backgrounded"] == true => {
                let task = msg["task_id"].as_str().unwrap_or_default();
                let call = self
                    .inner()
                    .pipe
                    .as_ref()
                    .and_then(|p| p.task_calls.get(task).cloned());
                if let Some(id) = call {
                    self.moved_to_background(&id, tid, turn);
                }
            }
            ("system", "task_notification") => {
                let status = match msg["status"].as_str().unwrap_or_default() {
                    "completed" => "completed",
                    "failed" | "error" => "failed",
                    _ => "interrupted",
                };
                // The call's id is optional on a notification: else the call that started the task, by its id.
                let id = match msg["tool_use_id"].as_str().filter(|id| !id.is_empty()) {
                    Some(id) => id.to_string(),
                    None => self
                        .inner()
                        .pipe
                        .as_ref()
                        .and_then(|p| {
                            p.task_calls
                                .get(msg["task_id"].as_str().unwrap_or_default())
                                .cloned()
                        })
                        .unwrap_or_default(),
                };
                let id = id.as_str();
                let ended = self.tool_ended(id, status, true, &msg["usage"], tid, turn);
                if let (Some(call), "failed") = (ended, status) {
                    self.emit(crate::run_diagnostics::failed_tool(
                        id,
                        &call.name,
                        &call.input,
                        &text_of(&msg["summary"]),
                        None,
                    ));
                }
            }
            _ => {}
        }
    }

    /// A call that did not ask for the background at its start was moved there while it ran: it ends with its
    /// `task_notification`, not its `tool_result`. Said once.
    fn moved_to_background(&self, id: &str, tid: &str, turn: &str) {
        let moved = match self.inner().tools.get_mut(id) {
            Some(call) if !call.background && !call.ended => {
                call.background = true;
                Some(call.clone())
            }
            _ => None,
        };
        if let Some(call) = moved {
            let fields = json!({"tool": call.name, "status": "backgrounded", "item_id": id, "parent_id": call.parent,
                                "background": true});
            self.emit(event("tool", Some(tid), Some(turn), fields));
        }
    }

    /// A call starting: from its stream's first piece when `early` (its input still to come), else from the whole call.
    /// A call reported early is reported again once whole only when its input adds to what was said (its summary,
    /// that it runs in the background).
    fn tool_started(
        &self,
        block: &Value,
        parent: Option<&str>,
        tid: &str,
        turn: &str,
        early: bool,
    ) {
        let id = block["id"].as_str().unwrap_or_default();
        let name = block["name"]
            .as_str()
            .filter(|n| !n.is_empty())
            .unwrap_or("tool");
        let input = &block["input"];
        let background = input.get("run_in_background") == Some(&Value::Bool(true))
            || BACKGROUND_TOOLS.contains(&name);
        let subagent = AGENT_TOOLS.contains(&name).then(|| {
            json!({"id": id, "parent_id": parent, "type": input.get("subagent_type").cloned().unwrap_or(Value::Null),
                   "model": input.get("model").cloned().unwrap_or(Value::Null), "status": "started"})
        });
        // A tool server's arguments are its own: a `path` or `command` there can carry anything.
        let summary = if name.starts_with("mcp__") || early {
            String::new()
        } else {
            tool_summary(input)
        };
        // Masked whole before it is cut: a secret with a space or a line break in it can be cut between its words.
        let clipped =
            |text: &str| clip_command(&crate::redact::scrub_log(text), COMMAND_CHARS).to_string();
        let command: Option<String> = input["command"].as_str().map(clipped);
        let shown = match &command {
            Some(c) => c.clone(),
            None => clipped(&input.to_string()),
        };
        {
            let mut inner = self.inner();
            if id.is_empty() {
                return;
            }
            let mut call = ToolCall {
                name: name.into(),
                parent: parent.map(String::from),
                subagent: subagent.clone(),
                background,
                ended: false,
                command,
                input: shown,
                early,
            };
            match inner.tools.get_mut(id) {
                // Whole now: what its end and the run's capture read comes from its input.
                Some(had) if had.early && !early && !had.ended => {
                    call.background |= had.background;
                    *had = call;
                    if summary.is_empty() && !background {
                        return;
                    }
                }
                // Claude repeats an assistant message as it grows; a call starts once.
                Some(_) => return,
                None => {
                    inner.tools.insert(id.into(), call);
                }
            }
        }
        let mut fields = json!({"tool": name, "status": "started", "item_id": id, "summary": summary, "parent_id": parent});
        if name == "Bash" {
            if let Some(command) = input["command"].as_str() {
                fields["outside_actions"] = json!(shell_outside_actions(command));
                fields["reads_only"] = json!(shell_reads_only(command));
            }
        }
        if name == "Skill" {
            // The skill's name alone, for the company's usage counts (backend/skill_runtime.py); never its arguments.
            if let Some(skill) = input["skill"]
                .as_str()
                .filter(|s| crate::company_skills::name_ok(s))
            {
                fields["skill"] = json!(skill);
            }
        }
        if let Some(s) = subagent {
            fields["subagent"] = s;
        }
        if background {
            fields["background"] = json!(true);
        }
        self.emit(event("tool", Some(tid), Some(turn), fields));
    }

    fn tool_ended(
        &self,
        id: &str,
        status: &str,
        notified: bool,
        usage: &Value,
        tid: &str,
        turn: &str,
    ) -> Option<ToolCall> {
        let call = {
            let mut inner = self.inner();
            match inner.tools.get_mut(id) {
                Some(c) if !c.ended && (notified || !c.background) => {
                    c.ended = true;
                    c.clone()
                }
                _ => return None,
            }
        };
        let ended = call.clone();
        let mut fields =
            json!({"tool": call.name, "status": status, "item_id": id, "parent_id": call.parent});
        if call.background {
            fields["background"] = json!(true);
        }
        if let Some(mut s) = call.subagent {
            s["status"] = json!(status);
            for key in ["tool_uses", "duration_ms"] {
                if let Some(v) = usage.get(key) {
                    s[key] = v.clone();
                }
            }
            fields["subagent"] = s;
        }
        self.emit(event("tool", Some(tid), Some(turn), fields));
        Some(ended)
    }

    fn finish(
        &self,
        tid: &str,
        turn: &str,
        result: Option<Value>,
        rc: i32,
        stderr: &str,
        failure: Option<String>,
    ) {
        let (interrupted, usage, reply, limited, auth_failed) = {
            let mut inner = self.inner();
            if inner.turn.as_ref().is_some_and(|(_, t)| t == turn) {
                inner.turn = None;
                inner.started_process = None;
                inner.pipe = None;
            }
            let reply = inner.reply.remove(turn).unwrap_or_default();
            inner.last_message.remove(turn);
            inner.thinking.remove(turn);
            let limited = inner.limited.remove(turn);
            let auth_failed = inner.auth_failed.remove(turn);
            if !inner.done_turns.insert(turn.into()) {
                return;
            }
            let mut usage = inner.usage.remove(turn);
            if let Some(u) = usage.as_mut() {
                // Requests no `result` came after (a stopped or killed process) ran all the same; what they cost
                // Claude never said, so a cost from earlier results is not the turn's.
                if u.add_unsettled() {
                    u.cost_unknown = true;
                }
                // The newest of the bot's own requests is the session's context; without them, the turn's whole usage
                // is more than it, never less.
                let last = u.context_tokens();
                if last > 0 {
                    inner.context.insert(tid.into(), last);
                }
            }
            (
                inner.interrupted.contains(turn),
                usage,
                reply,
                limited,
                auth_failed,
            )
        };
        if let Some(u) = usage.as_ref().filter(|u| u.input + u.output > 0) {
            self.emit(event("tokens", Some(tid), Some(turn), u.token_event()));
        }
        self.poll_goal(tid);
        let ok = result
            .as_ref()
            .is_some_and(|r| !crate::util::truthy(r.get("is_error")))
            && rc == 0
            && failure.is_none();
        if interrupted {
            self.emit(event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": "interrupted"}),
            ));
        } else if ok {
            let text = result
                .as_ref()
                .and_then(|r| r["result"].as_str())
                .filter(|text| !text.trim().is_empty())
                .map_or(reply, str::to_owned);
            if !text.is_empty() {
                self.emit(event(
                    "message",
                    Some(tid),
                    Some(turn),
                    json!({"text": text, "final": true}),
                ));
            }
            let stop = result
                .as_ref()
                .and_then(|r| r.get("stop_reason"))
                .cloned()
                .unwrap_or(Value::Null);
            self.emit(event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": "completed", "stop_reason": stop}),
            ));
        } else {
            let process_exit = failure.is_none() && (rc < 0 || result.is_none() && rc != 0);
            let error = failure.unwrap_or_else(|| error_text(result.as_ref(), rc, stderr));
            // Claude's own fields first (`api_error_status`, `terminal_reason`, a sign-in failure); the words after.
            let class = super::failure::claude(
                result.as_ref(),
                auth_failed,
                limited == Some(LimitSource::Rejected),
                &error,
                crate::util::epoch_s(),
            );
            // Read on the refusal as Claude wrote it; then what people see says to update Claude Code, with
            // Claude's line kept for the server's text rules.
            let installed = features()
                .lock()
                .unwrap()
                .get(&self.0.cmd)
                .map(|f| f.version.clone())
                .unwrap_or_default();
            let error = needs_update(&error, &installed).unwrap_or(error);
            let mut fields = class.fields();
            if process_exit && error.starts_with(crate::reap::STATUS_OPEN_ERROR) {
                fields["process_exit_detail"] = json!(&error);
            }
            fields["error"] = json!(error);
            fields["limit"] = json!(
                (limited.is_some() || class.is_limit() || is_limit(&error))
                    && class.retryable != Some(false)
            );
            fields["auth_retry"] = json!(
                is_auth_retryable(&error) && class.retryable != Some(false) && !class.sign_in
            );
            let mut failure = event("turn_failed", Some(tid), Some(turn), fields);
            if process_exit {
                failure["exit_code"] = json!(rc);
                failure["process_exit"] = json!(true);
            }
            self.emit(failure);
        }
        self.emit(event("status", Some(tid), None, json!({"state": "idle"})));
    }

    /// `/goal <objective>`, or `/goal clear` to pause or clear, as a turn of its own.
    pub fn start_goal(
        &self,
        thread_id: &str,
        action: &str,
        objective: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        let text = if action == "pause" || action == "clear" {
            "/goal clear".to_string()
        } else {
            format!("/goal {objective}")
        };
        self.start_turn(thread_id, &text, effort)
    }

    /// `/goal` first, as the turn's input, and the prompt written right behind it: Claude reads it as the goal
    /// starts (a steer), so the goal works on the task's own prompt. Needs steering.
    pub fn start_goal_turn(
        &self,
        thread_id: &str,
        objective: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        if !self.supports_steer() {
            return Err(failed(
                "this Claude Code cannot take a goal and a prompt in one turn",
            ));
        }
        // Carried straight into `open_pipe` so it is queued behind `/goal` under one lock, never racing pipe startup
        // and never steering the goal's first step short.
        self.start_turn_with(
            thread_id,
            &format!("/goal {objective}"),
            effort,
            vec![text.to_string()],
        )
    }

    /// Goal records this session's transcript gained since the turn began (Claude writes some only there). A pass
    /// reads only the bytes past the offset, which stops at the last whole line: a transcript can be tens of MB.
    pub fn poll_goal(&self, thread_id: &str) {
        let (path, offset) = {
            let inner = self.inner();
            let Some(t) = inner.threads.get(thread_id) else {
                return;
            };
            let Some(path) = transcript(&t.settings, &session_of(thread_id, t)) else {
                return;
            };
            (
                path,
                inner.goal_offsets.get(thread_id).copied().unwrap_or(0),
            )
        };
        let Ok(mut file) = std::fs::File::open(&path) else {
            return;
        };
        let Ok(len) = file.metadata().map(|m| m.len()) else {
            return;
        };
        if len <= offset {
            // Nothing new. A transcript cut below the offset is read again from its new end.
            if len < offset {
                self.inner().goal_offsets.insert(thread_id.into(), len);
            }
            return;
        }
        if file.seek(SeekFrom::Start(offset)).is_err() {
            return;
        }
        let mut rest = Vec::with_capacity((len - offset) as usize);
        if (&mut file)
            .take(len - offset)
            .read_to_end(&mut rest)
            .is_err()
        {
            return;
        }
        if (rest.len() as u64) < len - offset {
            // Cut while it was read: start again from its end now, as a whole read would have.
            if let Ok(now) = file.metadata().map(|m| m.len()) {
                if now < offset {
                    self.inner().goal_offsets.insert(thread_id.into(), now);
                    return;
                }
            }
        }
        let complete = rest.iter().rposition(|b| *b == b'\n').map_or(0, |i| i + 1);
        for line in rest[..complete].split(|b| *b == b'\n') {
            let Ok(message) = serde_json::from_slice::<Value>(line) else {
                continue;
            };
            if let Some(status) = crate::goals::claude_status(&message)
                .filter(|_| !crate::util::truthy(message.get("isSidechain")))
            {
                self.emit(event("goal", Some(thread_id), None, Value::Object(status)));
            }
        }
        self.inner()
            .goal_offsets
            .insert(thread_id.into(), offset + complete as u64);
    }

    /// Write `text` into the running turn, or refuse with nothing written once it is over or ending. It goes as T3
    /// Code sends a steer (ClaudeAdapterV2 `steerTurn`): with priority "next", so a running command finishes and the
    /// model reads its output and then the message. Each subagent the bot runs in the foreground is first asked to
    /// move to the background, so the message need not wait for it; one Claude cannot move still holds it back.
    pub fn steer(&self, thread_id: &str, turn_id: &str, text: &str) -> Result<(), HostError> {
        self.write_in(thread_id, turn_id, text, Some("next"))
    }

    fn write_in(
        &self,
        thread_id: &str,
        turn_id: &str,
        text: &str,
        priority: Option<&str>,
    ) -> Result<(), HostError> {
        let mut guard = self.inner();
        let inner = &mut *guard;
        let running = inner
            .turn
            .as_ref()
            .is_some_and(|(t, u)| t == thread_id && u == turn_id);
        match inner.pipe.as_mut() {
            // Not once Claude reported a limit: the turn is ending, so the input goes to the next one.
            Some(p) if running && p.open && p.limit_at.is_none() && p.interrupting.is_none() => {
                if priority.is_some() {
                    // The bot's own subagents only, as T3 Code does: a nested one ends with its parent.
                    let mut foreground: Vec<&String> = inner
                        .tools
                        .iter()
                        .filter(|(_, c)| {
                            AGENT_TOOLS.contains(&c.name.as_str())
                                && c.parent.is_none()
                                && !c.background
                                && !c.ended
                        })
                        .map(|(id, _)| id)
                        .collect();
                    foreground.sort();
                    for id in foreground {
                        let request = uuid::Uuid::new_v4().to_string();
                        let _ = p.lines.send(Some(background_line(&request, id)));
                    }
                }
                p.follow_up(text, priority);
                Ok(())
            }
            _ => Err(HostError::SteerRefused(format!(
                "claude turn {turn_id} is over or ending"
            ))),
        }
    }

    /// Whether a replayed message was matched by order rather than by the uuid written (replay tests).
    #[cfg(test)]
    pub fn replay_fallback_used(&self) -> bool {
        self.inner().replay_fallback_logged
    }

    /// Stops the turn as T3 Code's interruptTurn does: an interrupt request on stdin, so Claude ends the turn itself and
    /// saves it; its `result`, or its answer to the request, closes stdin and the process exits, never kept. A turn
    /// not over within `INTERRUPT_GRACE`, or one whose stdin is already closed, is closed and killed with all it
    /// started.
    pub fn interrupt(&self, _thread_id: &str, turn_id: &str) {
        let mut inner = self.inner();
        if inner.turn.as_ref().is_none_or(|(_, t)| t != turn_id) {
            return; // already over; nothing to stop
        }
        inner.interrupted.insert(turn_id.into());
        let Some(p) = inner.pipe.as_mut() else { return };
        if !p.open || p.interrupting.is_some() {
            if p.interrupting.is_none() {
                p.kill();
                // Parked for the next turn between its answer and `finish`: it is dying now, so never reused or kept.
                let pid = p.pid;
                if pid.is_some() && inner.live.as_ref().is_some_and(|l| l.pid == pid) {
                    if let Some(mut dying) = inner.live.take() {
                        drop(inner);
                        dying.key = None;
                        tokio::spawn(async move { dying.stop().await });
                    }
                }
            }
            return;
        }
        let id = uuid::Uuid::new_v4().to_string();
        let _ = p.lines.send(Some(interrupt_line(&id)));
        p.interrupting = Some(id);
        p.awaiting = None;
        p.limit_at = None;
        drop(inner);
        let host = self.clone();
        let turn = turn_id.to_string();
        tokio::spawn(async move {
            tokio::time::sleep(INTERRUPT_GRACE).await;
            let mut inner = host.inner();
            if inner.turn.as_ref().is_some_and(|(_, t)| *t == turn) {
                if let Some(p) = inner.pipe.as_mut().filter(|p| p.kept.is_none()) {
                    log(&format!(
                        "claude[{}]: the turn did not end on its interrupt; stopping Claude",
                        host.0.bot
                    ));
                    p.kill();
                }
            }
        });
    }

    /// Records a `rate_limit_info` (from a `rate_limit_event`, or a reply the limit blocked) and passes on its usage
    /// windows. A rejection extra usage does not pay for ends the turn as limited.
    fn rate_limit_info(&self, info: &Value, tid: &str, turn: &str) {
        if !info.is_object() {
            return;
        }
        if limit_rejected(info) {
            let mut inner = self.inner();
            inner.limited.insert(turn.into(), LimitSource::Rejected);
            if let Some(p) = inner.pipe.as_mut() {
                p.limit_at.get_or_insert(Instant::now() + LIMIT_SETTLE);
                p.limit_text
                    .get_or_insert_with(|| "Claude usage limit reached".into());
            }
        }
        for payload in rate_limit_windows(info) {
            self.emit(event("rate_limits", Some(tid), Some(turn), payload));
        }
    }
}

/// A rejection that stops the model: overage allowed or in use pays for the request and the model keeps working.
fn limit_rejected(info: &Value) -> bool {
    let overage = matches!(
        info["overageStatus"].as_str(),
        Some("allowed" | "allowed_warning")
    ) || info["isUsingOverage"] == true
        || info["overageInUse"] == true;
    info["status"] == "rejected" && !overage
}

/// The usage windows of a `rate_limit_event` as `rate_limits` payloads. Claude Code 2.1.30x adds `unifiedWindows`
/// (`five_hour`, `seven_day`), each with a `utilization` from 0 to 1; that field is undocumented, so a window whose
/// utilization is missing or out of range reads unknown (null), never 0 or 100, and any other window name is left out.
/// `rateLimitType`'s own window also takes the event's top-level `utilization` (0 to 1) where no unified window gives
/// one, as T3 Code reads it (pingdotgg/t3code apps/server/src/provider/claudeUsageLimits.ts, MIT). A model-scoped week
/// (`seven_day_overage_included`) goes with no window, so it is never read as the plan's week.
pub(crate) fn rate_limit_windows(info: &Value) -> Vec<Value> {
    let minutes = |name: &str| match name {
        "five_hour" => Some(300),
        "seven_day" => Some(7 * 24 * 60),
        _ => None,
    };
    let named = info["rateLimitType"].as_str().unwrap_or_default();
    let status = |name: &str, own: &Value| match own.as_str() {
        Some(s) => json!(s),
        None if name == named => info.get("status").cloned().unwrap_or(Value::Null),
        None => Value::Null,
    };
    let fraction = |v: &Value| {
        v.as_f64()
            .filter(|u| v.is_number() && u.is_finite() && (0.0..=1.0).contains(u))
    };
    // Two decimals for the bar, but never 100 below full: 100 reads as spent (profiles::limit_reset).
    let percent = |u: f64| {
        let p = (u * 10000.0).round() / 100.0;
        if u < 1.0 {
            p.min(99.99)
        } else {
            p
        }
    };
    // One model's own week (T3 Code's model-scoped weekly window): no length of its own, so it is marked as a model's
    // and never stands for the plan's week (the server shows it on that model's row, model_subscriptions._plan_usage).
    let model = named == "seven_day_overage_included";
    let own = fraction(&info["utilization"]).filter(|_| minutes(named).is_some() || model);
    let mut out = vec![];
    let mut covered = false;
    for (name, window) in info["unifiedWindows"].as_object().into_iter().flatten() {
        let Some(mins) = minutes(name).filter(|_| window.is_object()) else {
            continue;
        };
        let used = fraction(&window["utilization"]).or(own.filter(|_| name == named));
        let reset = if window["resetsAt"].is_null() && name == named {
            &info["resetsAt"]
        } else {
            &window["resetsAt"]
        };
        covered |= name == named;
        out.push(
            json!({"used_percent": used.map(percent), "window_minutes": mins,
                        "resets_at": iso(reset), "status": status(name, &window["status"])}),
        );
    }
    if !covered {
        let window = minutes(named).map_or(Value::Null, |m| json!(m));
        let used = own.map(percent);
        let mut reading = json!({"used_percent": used, "window_minutes": window, "resets_at": iso(&info["resetsAt"]),
                        "status": info.get("status").cloned().unwrap_or(Value::Null)});
        if model {
            reading["scope"] = json!("model");
        }
        out.push(reading);
    }
    out
}

/// Claude Code's own notice that the subscription is out of usage: an assistant message it writes itself
/// (`error`, or the `<synthetic>` model), never the bot's words about limits.
fn limit_notice(msg: &Value, text: &str) -> bool {
    let error = msg["error"].as_str().unwrap_or_default();
    matches!(error, "rate_limit" | "billing_error")
        || ((!error.is_empty() || msg["message"]["model"] == "<synthetic>") && is_limit(text))
}

fn session_of(thread_id: &str, t: &Thread) -> String {
    t.session_id
        .clone()
        .unwrap_or_else(|| thread_id.to_string())
}

/// This exact session's transcript: other bots' and people's transcripts stay private.
fn transcript(settings: &Settings, session: &str) -> Option<std::path::PathBuf> {
    // Where the turn's Claude keeps it: its HOME's .claude, as turn_env lets no other CLAUDE_CONFIG_DIR through (a full
    // login's links `projects` back there).
    transcript_in(
        &turn_env(settings).remove("HOME").unwrap_or_default(),
        session,
    )
}

/// `transcript` under the HOME `home`.
fn transcript_in(home: &str, session: &str) -> Option<std::path::PathBuf> {
    let dir = std::path::Path::new(home).join(".claude");
    let name = format!("{session}.jsonl");
    std::fs::read_dir(dir.join("projects"))
        .ok()?
        .flatten()
        .map(|e| e.path().join(&name))
        .find(|p| p.is_file())
}

/// What a cold resume asks for: start the session at `at`, before the abort rows it ends on, as T3 Code's
/// claudeResumeSessionAt, but only when what is left ends on a finished answer (`resume_at`).
#[derive(Debug, PartialEq)]
struct Resume {
    at: Option<String>,
}

/// What would have Claude go on by itself with a turn it was cut off in (T3 Code sets them on every resume). Never
/// given, and removed from what a turn inherits: Claude would re-run work a person stopped, and the runner would take
/// that re-run's answer for the new message's, which it starts reading at once on a cold start.
const RESUME_ENV: [&str; 2] = [
    "CLAUDE_CODE_RESUME_INTERRUPTED_TURN",
    "CLAUDE_CODE_RESUME_REASON",
];

/// How much of a transcript's end is read for its last messages (its lines can pass 100 KB), and the one wider read
/// when that holds none of a process's own.
const TRANSCRIPT_TAIL: u64 = 2 * 1024 * 1024;
const TRANSCRIPT_WIDE_TAIL: u64 = 32 * 1024 * 1024;

/// How a resume of `session` starts (`Resume`), from the end of its transcript. One not found resumes where it is.
fn resume_from(settings: &Settings, session: &str) -> Resume {
    let lines = transcript(settings, session)
        .and_then(|path| tail_lines(&path, TRANSCRIPT_TAIL))
        .map(|(lines, _)| lines)
        .unwrap_or_default();
    Resume {
        at: resume_at(&conversation(&lines)),
    }
}

/// The message to resume at so the abort rows `rows` end on are left out, when the one before them is a finished
/// answer: an assistant message with text and no tool call (a thinking block alone is no answer). Anything else keeps the stop in the history. Cut back to the
/// stopped prompt (a stop while Claude was thinking), to a tool result (a stop after a tool ran) or to a tool call
/// (a stop in one), Claude Code 2.1.332 sends that as pending work with the next message, so the model would go on
/// with what the person stopped. A predecessor outside the tail read is not known to be an answer either.
fn resume_at(rows: &[Value]) -> Option<String> {
    let end = before_trailing_aborts(rows);
    if end == rows.len() || end == 0 {
        return None;
    }
    let last = &rows[end - 1];
    let answered = last["type"] == "assistant"
        && blocks(last).iter().any(|b| b["type"] == "text")
        && blocks(last).iter().all(|b| b["type"] != "tool_use");
    answered
        .then(|| last["uuid"].as_str().map(String::from))
        .flatten()
}

/// The complete lines of the last `max` bytes of `path`, and whether that is the whole file: the first is dropped when
/// the read starts within it, the last when Claude is still writing it.
fn tail_lines(path: &std::path::Path, max: u64) -> Option<(Vec<String>, bool)> {
    let mut file = std::fs::File::open(path).ok()?;
    let len = file.metadata().ok()?.len();
    let start = len.saturating_sub(max);
    // From the byte before the cut: a newline there means the read starts on a whole line, which is kept.
    let from = start.saturating_sub(1);
    file.seek(SeekFrom::Start(from)).ok()?;
    let mut bytes = Vec::new();
    file.take(len - from).read_to_end(&mut bytes).ok()?;
    let text = String::from_utf8_lossy(&bytes);
    let mut lines: Vec<String> = text.split('\n').map(String::from).collect();
    lines.pop();
    if start > 0 && !lines.is_empty() {
        // The piece before the first newline: the byte before the cut alone (empty) when that was a newline, else
        // the cut line.
        lines.remove(0);
    }
    Some((lines, start == 0))
}

/// A transcript line that is one of the session's messages (T3 Code's isClaudeTranscriptConversationLine).
fn is_conversation(row: &Value) -> bool {
    let content = &row["message"]["content"];
    row["uuid"].is_string()
        && match row["type"].as_str() {
            Some("assistant") => content.is_array(),
            Some("user") => content.is_array() || content.is_string(),
            _ => false,
        }
}

/// The main chain's messages among `lines`, in order: no subagent's (sidechain) and no injected context (meta).
fn conversation(lines: &[String]) -> Vec<Value> {
    lines
        .iter()
        .filter_map(|l| serde_json::from_str::<Value>(l).ok())
        .filter(|row| {
            is_conversation(row)
                && !crate::util::truthy(row.get("isSidechain"))
                && !crate::util::truthy(row.get("isMeta"))
        })
        .collect()
}

/// A message's content blocks: a string is one text block.
fn blocks(row: &Value) -> Vec<Value> {
    match &row["message"]["content"] {
        Value::String(text) => vec![json!({"type": "text", "text": text})],
        Value::Array(blocks) => blocks.clone(),
        _ => vec![],
    }
}

const ABORTED: &str = "[Request interrupted by user]";
const ABORTED_TOOL: &str = "[Request interrupted by user for tool use]";

/// How many of `rows` come before the abort rows they end on (T3 Code's claudeMessagesBeforeTrailingAborts): a stop's
/// "[Request interrupted by user]", and after one "for tool use" the refused tool results before it.
fn before_trailing_aborts(rows: &[Value]) -> usize {
    let (mut end, mut tool) = (rows.len(), false);
    while end > 0 {
        let row = &rows[end - 1];
        let blocks = blocks(row);
        if row["type"] != "user" || blocks.is_empty() {
            break;
        }
        let aborted = |b: &Value| {
            b["type"] == "text"
                && b["text"]
                    .as_str()
                    .is_some_and(|t| t == ABORTED || t == ABORTED_TOOL)
        };
        if blocks.iter().all(aborted) {
            tool |= blocks.iter().any(|b| b["text"] == ABORTED_TOOL);
            end -= 1;
            continue;
        }
        let refused = |b: &Value| {
            b["type"] == "tool_result"
                && b["is_error"] == true
                && b["content"].as_str().is_some_and(|c| {
                    c.starts_with("The user doesn't want to proceed with this tool use.")
                })
        };
        if tool && blocks.iter().all(refused) {
            end -= 1;
            continue;
        }
        break;
    }
    end
}

/// Whether `lines` hold a message after the last of `emitted` that is none of them and is not only abort rows (T3
/// Code's claudeTranscriptHasUnseenMessages). None when none of `emitted` is among them: what is there may all
/// predate the process.
fn unseen_after(lines: &[String], emitted: &HashSet<String>) -> Option<bool> {
    let (mut anchored, mut unseen) = (false, vec![]);
    for line in lines {
        let Ok(row) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if !is_conversation(&row) {
            continue;
        }
        if row["uuid"].as_str().is_some_and(|u| emitted.contains(u)) {
            anchored = true;
            unseen.clear();
            continue;
        }
        if ["isSidechain", "isMeta", "isCompactSummary"]
            .iter()
            .any(|k| row[*k] == true)
        {
            continue;
        }
        unseen.push(row);
    }
    anchored.then(|| before_trailing_aborts(&unseen) > 0)
}

/// The real path of the program `name` runs, found on `path` as a command would be.
fn program_of(name: &str, path: &str) -> Option<std::path::PathBuf> {
    crate::env::which(name, path).and_then(|p| std::fs::canonicalize(p).ok())
}

/// A `tool_result`'s text: a string, or the text blocks of a content list (an image block has none).
fn result_text(content: &Value) -> String {
    match content {
        Value::String(s) => s.clone(),
        Value::Array(blocks) => blocks
            .iter()
            .filter_map(|b| b["text"].as_str())
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    }
}

fn stderr_tail(file: &mut crate::run_diagnostics::Stderr) -> String {
    file.tail()
}

pub fn error_text(result: Option<&Value>, rc: i32, stderr: &str) -> String {
    if result.is_none() && stderr.contains(ROOT_REFUSAL) {
        return "Claude Code will not run a turn in bypass permission mode as root: run the Tico runner as a \
                user other than root"
            .into();
    }
    if let Some(r) = result {
        if let Some(errors) = r["errors"].as_array().filter(|e| !e.is_empty()) {
            return errors.iter().map(text_of).collect::<Vec<_>>().join("; ");
        }
        if let Some(t) = r["result"].as_str().filter(|t| !t.is_empty()) {
            return t.into();
        }
        if crate::util::truthy(r.get("subtype")) {
            return text_of(&r["subtype"]);
        }
    }
    // A reaper that cannot open its status file exits before starting Claude.
    if result.is_none() && rc == 2 {
        if let Some(reason) = stderr
            .lines()
            .find(|line| line.starts_with(crate::reap::STATUS_OPEN_ERROR))
        {
            return reason.to_string();
        }
    }
    if !stderr.is_empty() {
        return crate::run_diagnostics::process_reason(rc, stderr);
    }
    format!("claude exited {rc}")
}

/// Where Claude Code reads the computer's managed settings and managed MCP servers (T3 Code ClaudeHome.ts).
fn managed_dir() -> std::path::PathBuf {
    #[cfg(test)]
    if let Some(dir) = tests::MANAGED.with(|d| d.borrow().clone()) {
        return dir;
    }
    std::path::PathBuf::from(if cfg!(target_os = "macos") {
        "/Library/Application Support/ClaudeCode"
    } else {
        "/etc/claude-code"
    })
}

/// The mode a turn runs in, as T3 Code picks it (ClaudeAdapterV2.ts `claudeRuntimeQueryPolicyForRuntimePolicy`):
/// bypassPermissions, unless a setting this turn's Claude reads turns it off
/// (`permissions.disableBypassPermissionsMode: "disable"`); then auto, or default where auto is off as well
/// (`disableAutoMode`, top level or under `permissions`). Claude reads the managed settings, the config home's
/// remote-settings.json and, under `--setting-sources project,local`, the project's settings.json at the cwd and its
/// settings.local.json where Claude keeps it (`local_settings_dir`). At the home folder those two would be the user's
/// own settings, which the turn does not read. A file that is missing or not JSON turns nothing off.
fn permission_mode(
    managed: &std::path::Path,
    config_home: Option<&std::path::Path>,
    user_home: Option<&std::path::Path>,
    cwd: &std::path::Path,
) -> &'static str {
    let mut files = vec![managed.join("managed-settings.json")];
    if let Ok(entries) = std::fs::read_dir(managed.join("managed-settings.d")) {
        let mut more: Vec<_> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().is_some_and(|x| x == "json"))
            .collect();
        more.sort();
        files.extend(more);
    }
    files.extend(config_home.map(|h| h.join("remote-settings.json")));
    let is_home = |dir: &std::path::Path| user_home.is_some_and(|h| same_dir(h, dir));
    if !is_home(cwd) {
        files.push(cwd.join(".claude/settings.json"));
    }
    let local = local_settings_dir(cwd, user_home);
    if !is_home(&local) {
        files.push(local.join(".claude/settings.local.json"));
    }
    let (mut bypass_off, mut auto_off) = (false, false);
    for file in files {
        let Some(v) = std::fs::read_to_string(&file)
            .ok()
            .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        else {
            continue;
        };
        bypass_off |= v["permissions"]["disableBypassPermissionsMode"] == "disable";
        auto_off |=
            v["disableAutoMode"] == "disable" || v["permissions"]["disableAutoMode"] == "disable";
    }
    match (bypass_off, auto_off) {
        (false, _) => "bypassPermissions",
        (true, false) => "auto",
        (true, true) => "default",
    }
}

fn same_dir(a: &std::path::Path, b: &std::path::Path) -> bool {
    a == b
        || std::fs::canonicalize(a)
            .ok()
            .is_some_and(|a| std::fs::canonicalize(b).is_ok_and(|b| a == b))
}

/// Where Claude keeps a project's settings.local.json (T3 Code ClaudeHome.ts `claudeLocalSettingsDirectory`): the root
/// of the checkout holding `cwd`, and for a linked worktree its main checkout's; the cwd outside a checkout or when that
/// root is the home folder.
fn local_settings_dir(
    cwd: &std::path::Path,
    user_home: Option<&std::path::Path>,
) -> std::path::PathBuf {
    // Claude runs in the real folder (its cwd is the resolved path), so a link to a checkout's subfolder walks up
    // from where it points.
    let real = std::fs::canonicalize(cwd).unwrap_or_else(|_| cwd.to_path_buf());
    let Some(checkout) = real.ancestors().find(|d| d.join(".git").exists()) else {
        return cwd.to_path_buf();
    };
    let root = main_checkout_root(checkout);
    if user_home.is_some_and(|h| same_dir(h, &root)) {
        cwd.to_path_buf()
    } else {
        root
    }
}

/// A linked worktree's `.git` file points at `<main>/.git/worktrees/<name>`, whose `commondir` leads back to
/// `<main>/.git` (T3 Code ClaudeHome.ts `mainCheckoutRoot`). A bare repository has no main checkout, so its worktree
/// keeps its own; so does anything unreadable.
fn main_checkout_root(checkout: &std::path::Path) -> std::path::PathBuf {
    let main = || -> Option<std::path::PathBuf> {
        let pointer = std::fs::read_to_string(checkout.join(".git")).ok()?;
        let git_dir = checkout.join(pointer.lines().next()?.strip_prefix("gitdir:")?.trim());
        let common = std::fs::read_to_string(git_dir.join("commondir")).ok()?;
        let common = std::fs::canonicalize(git_dir.join(common.trim())).ok()?;
        (common.file_name()? == ".git")
            .then(|| common.parent().map(std::path::Path::to_path_buf))?
    };
    main().unwrap_or_else(|| checkout.to_path_buf())
}

/// The turn's environment (hosts/claude.py _env): the given one, else this process's. Claude's auto memory is on, as
/// for a person, when the turn names a folder for it in the bot's repository (`memory_dir`, given in `argv`), so what a
/// bot remembers is where its owner sees and edits it, never only under this computer's ~/.claude; otherwise it is off.
/// No turn loads the claude.ai connectors.
fn turn_env(settings: &Settings) -> crate::env::Env {
    let mut env: crate::env::Env = if settings.env.is_empty() {
        std::env::vars().collect()
    } else {
        settings.env.clone()
    };
    if settings.memory_dir.is_some() {
        env.remove("CLAUDE_CODE_DISABLE_AUTO_MEMORY");
    } else {
        env.insert("CLAUDE_CODE_DISABLE_AUTO_MEMORY".into(), "1".into());
    }
    // Belt and braces: `--strict-mcp-config` already skips the claude.ai connectors.
    env.insert("ENABLE_CLAUDEAI_MCP_SERVERS".into(), "false".into());
    // MCP tools' schemas stay out of the first request until the model searches for them, as the local CLI starts:
    // a smaller prompt to send and cache on every turn. A value the turn sets still wins. Set here, not at spawn, so a
    // kept process's fingerprint (`ClaudeHost::fingerprint`) reads the same value it was started with.
    env.entry("ENABLE_TOOL_SEARCH".into())
        .or_insert_with(|| "true".into());
    // The turn's "Compact at", as Codex gets it (`model_auto_compact_token_limit`): Claude Code's auto-compact window,
    // which it reads ahead of every setting and keeps within its own range and the model's window. Any Claude Code
    // reads it without a version check; one older than the variable ignores it. A turn given none keeps Claude's own.
    if let Some(tokens) = super::compact_at_set(&settings.compact_at) {
        env.insert("CLAUDE_CODE_AUTO_COMPACT_WINDOW".into(), tokens.to_string());
    }
    // The login and the session files live under HOME; a trimmed environment must keep it.
    super::fill_home(&mut env);
    // Claude reads CLAUDE_CONFIG_DIR ahead of HOME: one inherited from this process (or brought by a grant) would run
    // the turn on some other folder's login, not the one its sign-in and readiness check wrote under HOME. The one
    // exception is the home of a full Claude login handed to this turn (model_subscriptions.rs), which links the rest
    // of HOME's .claude in, `projects` among it.
    if !env
        .get("CLAUDE_CONFIG_DIR")
        .is_some_and(|d| crate::model_subscriptions::is_config_home(d))
    {
        env.remove("CLAUDE_CONFIG_DIR");
    }
    env
}

#[cfg(test)]
mod tests {
    use super::*;

    thread_local! {
        /// The managed settings folder this test thread's turns read instead of the computer's (`managed_dir`).
        pub(super) static MANAGED: std::cell::RefCell<Option<std::path::PathBuf>> =
            const { std::cell::RefCell::new(None) };
    }

    #[test]
    fn a_computer_reports_the_claude_models_its_claude_code_can_run() {
        let current = [
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-fable-5-2",
            "claude-haiku-5-5",
        ];
        let new = crate::hosts::models("claude", None, "2.1.354 (Claude Code)");
        for m in current {
            assert!(new.iter().any(|n| n == m), "{m} missing from {new:?}");
        }
        // 2.1.353 predates Opus 5.6 and Sonnet 5.6 (2.1.354).
        let before_5_6 = crate::hosts::models("claude", None, "2.1.353 (Claude Code)");
        assert!(
            !before_5_6.iter().any(|m| m == "claude-opus-5-6"),
            "{before_5_6:?}"
        );
        assert!(
            !before_5_6.iter().any(|m| m == "claude-sonnet-5-6"),
            "{before_5_6:?}"
        );
        // 2.1.290 runs Opus 5.5 (2.1.280) and Sonnet 5.5 (2.1.284) but not Haiku 5.5 (2.1.293) or Fable 5.2 (2.1.321).
        let older = crate::hosts::models("claude", None, "2.1.290 (Claude Code)");
        assert!(older.iter().any(|m| m == "claude-opus-5-5"), "{older:?}");
        assert!(older.iter().any(|m| m == "claude-sonnet-5-5"), "{older:?}");
        assert!(older.iter().any(|m| m == "claude-sonnet-5"), "{older:?}");
        assert!(!older.iter().any(|m| m == "claude-haiku-5-5"), "{older:?}");
        assert!(!older.iter().any(|m| m == "claude-fable-5-2"), "{older:?}");
        // A version that is not Claude Code's own (a wrapper's) or none at all hides nothing: a turn's refusal says it.
        assert_eq!(crate::hosts::models("claude", None, ""), new);
        assert_eq!(crate::hosts::models("claude", None, "0.4.1"), new);
    }

    #[test]
    fn a_model_the_installed_claude_code_cannot_run_asks_for_an_update() {
        let refused = "API Error: 400 Claude Code 2.1.296 does not support this model; version 2.1.321 or newer is required. Run claude update.";
        // Claude Code's own line stays after the guidance: the server reads it as a refused request
        // (backend/login_holds.py _REFUSED_RE), not a usage limit, when the turn is also flagged limited.
        assert_eq!(
            needs_update(refused, "2.1.296 (Claude Code)").as_deref(),
            Some("Update Claude Code on this computer: version 2.1.296 cannot run this model, which needs 2.1.321 or newer. Claude Code said: API Error: 400 Claude Code 2.1.296 does not support this model; version 2.1.321 or newer is required. Run claude update.")
        );
        assert!(needs_update(refused, "").is_some_and(|m| m.starts_with("Update Claude Code")));
        // An endpoint that rewrote the version while this computer's Claude Code is new enough: no update can fix it.
        let rewritten = needs_update(refused, "2.1.330 (Claude Code)").unwrap();
        assert!(!rewritten.contains("Update Claude Code"), "{rewritten}");
        assert!(
            rewritten.contains("does not support this model"),
            "{rewritten}"
        );
        assert!(
            rewritten.contains("2.1.330") && rewritten.contains("2.1.296"),
            "{rewritten}"
        );
        assert_eq!(
            needs_update(
                "API Error: 400 invalid_request_error: bad",
                "2.1.296 (Claude Code)"
            ),
            None
        );
    }

    #[tokio::test]
    async fn a_turn_refused_for_an_old_claude_code_fails_saying_update_claude_code() {
        let refused = r#"{"type": "result", "subtype": "success", "is_error": true, "num_turns": 1, "result": "API Error: 400 Claude Code 2.1.296 does not support this model; version 2.1.321 or newer is required.", "usage": {"input_tokens": 0, "output_tokens": 0}}"#;
        let got = error_first_turn(&format!("{refused}\n"), "", false, false).await;
        let failed = got
            .iter()
            .find(|e| e["kind"] == "turn_failed")
            .expect("a failed turn");
        assert_eq!(
            text_of(&failed["error"]),
            "Update Claude Code on this computer: version 2.1.296 cannot run this model, which needs 2.1.321 or newer. Claude Code said: API Error: 400 Claude Code 2.1.296 does not support this model; version 2.1.321 or newer is required.",
            "{failed}"
        );
    }

    #[test]
    fn a_thread_started_forked_reads_the_old_session_and_keeps_its_own_id() {
        let host = ClaudeHost::new(
            "synthetic",
            vec!["claude".into()],
            tokio::sync::mpsc::unbounded_channel().0,
        );
        let settings = Settings::default();
        let thread = host.start_thread_forked(&settings, "old-session");
        assert_ne!(thread, "old-session");
        let argv = host
            .argv(&thread, &host.inner().threads[&thread].clone(), None)
            .unwrap();
        assert_eq!(
            &argv[argv.len() - 5..],
            &[
                "--resume".to_string(),
                "old-session".into(),
                "--fork-session".into(),
                "--session-id".into(),
                thread.clone(),
            ]
        );
        // A fresh thread is not a fork.
        let fresh = host.start_thread(&settings);
        let argv = host
            .argv(&fresh, &host.inner().threads[&fresh].clone(), None)
            .unwrap();
        assert!(!argv.contains(&"--fork-session".to_string()), "{argv:?}");
    }

    #[tokio::test]
    async fn a_crashed_turn_keeps_stderr_out_of_failure_events() {
        let dir =
            std::env::temp_dir().join(format!("claude-stderr-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(&path, "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) exit 0;; esac\nIFS= read -r line\nprintf '%3000s\\nprivate-stderr-marker\\n' x >&2\nkill -TERM $$\n");
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let mut events = Vec::new();
        loop {
            let ev = tokio::time::timeout(Duration::from_secs(10), rx.recv())
                .await
                .unwrap()
                .unwrap();
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            events.push(ev);
            if idle {
                break;
            }
        }
        assert!(events.iter().any(|e| e["stderr_tail"]
            .as_str()
            .is_some_and(|t| t.contains("private-stderr-marker"))));
        let failure = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failure["error"], "Process exited (signal 15)");
        assert!(!failure.to_string().contains("private-stderr-marker"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A `claude` that writes a fixture once the prompt arrives and exits when stdin closes, as Claude does.
    fn fake_claude(dir: &std::path::Path) -> String {
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat \"$FIXTURE\"\ncat >/dev/null\n",
        );
        path.display().to_string()
    }

    #[tokio::test]
    async fn every_claude_fixture_gives_the_python_hosts_events() {
        let dir =
            std::env::temp_dir().join(format!("fake-claude-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let cmd = fake_claude(&dir);
        for (path, mut expected) in crate::hosts::fixtures::cases("claude") {
            let (tx, mut rx) = mpsc::unbounded_channel();
            let host = ClaudeHost::new("acme", vec![cmd.clone()], tx);
            host.start().await.unwrap();
            assert!(host.supports_steer());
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
            let mut got = vec![];
            while let Ok(Some(mut ev)) =
                tokio::time::timeout(Duration::from_secs(10), rx.recv()).await
            {
                let idle = ev["kind"] == "status" && ev["state"] == "idle";
                ev.as_object_mut()
                    .unwrap()
                    .retain(|k, _| k != "thread_id" && k != "turn_id");
                got.push(ev);
                if idle {
                    break;
                }
            }
            // These shared Python snapshots hold no outside actions; Rust adds recovery labels and whether each
            // line only reads (their `cat` and `wc` lines do, `sleep 4; echo done` does not).
            // Rust's start also says the turn did not go on in a kept process, and why (no `reuse` before it here).
            for event in &mut expected {
                if event["tool"] == "Bash" && event["status"] == "started" {
                    event["outside_actions"] = json!([]);
                    event["reads_only"] =
                        json!(matches!(event["summary"].as_str(), Some("cat" | "wc")));
                }
                if event["kind"] == "status" && event["state"] == "active" {
                    event["warm"] = json!(false);
                    event["warm_miss"] = json!("not_reused");
                }
            }
            assert_eq!(got, expected, "{}", path.display());
            // The init line hands the session to Claude: the next turn resumes it.
            let sid = host.session_id(&thread);
            assert_ne!(sid, thread);
            let argv = host
                .argv(&thread, &host.inner().threads[&thread].clone(), None)
                .unwrap();
            assert_eq!(&argv[argv.len() - 2..], &["--resume".to_string(), sid]);
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_failed_bash_keeps_its_command_and_output_tail_scrubbed_and_a_good_one_keeps_nothing() {
        let path = crate::hosts::fixtures::dir("claude").join("failed-tools/stream.jsonl");
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![], tx);
        for line in std::fs::read_to_string(&path).unwrap().lines() {
            host.on_tools(&serde_json::from_str(line).unwrap(), "th", "tu");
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
        assert_eq!(tools.len(), 6, "{tools:?}");
        assert!(tools
            .iter()
            .all(|t| t.get("output_tail").is_none() && t.get("command").is_none()));
        assert_eq!(
            failed
                .iter()
                .map(|f| f["item_id"].as_str().unwrap())
                .collect::<Vec<_>>(),
            ["toolu_ui", "toolu_edit"],
            "only failed calls"
        );
        let bash = &failed[0];
        assert_eq!(
            (bash["tool"].as_str(), bash["exit_code"].as_i64()),
            (Some("Bash"), Some(1))
        );
        assert!(bash["command"]
            .as_str()
            .unwrap()
            .ends_with("npx playwright test ui/tests/login.spec.ts"));
        let tail = bash["output_tail"].as_str().unwrap();
        assert!(tail.contains("Executable doesn't exist") && tail.ends_with("1 failed, 50 passed"));
        assert!(tail.lines().count() <= 40 && !tail.contains("Exit code 1"));
        let all = serde_json::to_string(&failed).unwrap();
        assert!(
            !all.contains("ghp_abcdefghijklmnopqrstuvwxyz0123")
                && !all.contains("abcdefghijklmnopqrstuvwxyz012345"),
            "{all}"
        );
        let edit = &failed[1];
        assert!(edit["command"]
            .as_str()
            .unwrap()
            .contains("/work/acme/notes.md"));
        assert!(edit["output_tail"]
            .as_str()
            .unwrap()
            .contains("File has not been read yet"));
    }

    #[test]
    fn recovery_shell_events_match_the_shared_api_fixture() {
        let cases: Vec<Value> = serde_json::from_str(include_str!(
            "../../tests/fixtures/recovery-shell-events.json"
        ))
        .unwrap();
        for case in cases {
            let (tx, mut rx) = mpsc::unbounded_channel();
            let host = ClaudeHost::new("acme", vec![], tx);
            host.tool_started(
                &json!({"id": "tool-1", "name": "Bash", "input": {"command": case["command"]}}),
                None,
                "th",
                "tu",
                false,
            );
            let got = rx.try_recv().unwrap();
            assert_eq!(got, case["claude"], "{}", case["command"]);
            assert!(!got.to_string().contains("synthetic-private-marker"));
        }
    }

    #[test]
    fn a_turn_falls_back_from_bypass_where_a_setting_turns_it_off() {
        let dir =
            std::env::temp_dir().join(format!("claude-mode-{}", uuid::Uuid::new_v4().simple()));
        let (repo, linked, managed, home) = (
            dir.join("repo"),
            dir.join("linked"),
            dir.join("managed"),
            dir.join("home"),
        );
        for d in [
            repo.join(".git/worktrees/linked"),
            repo.join("app"),
            linked.clone(),
            managed.join("managed-settings.d"),
            home.join(".claude"),
        ] {
            std::fs::create_dir_all(d).unwrap();
        }
        // A linked worktree, laid out as `git worktree add` leaves it.
        std::fs::write(
            linked.join(".git"),
            format!("gitdir: {}\n", repo.join(".git/worktrees/linked").display()),
        )
        .unwrap();
        std::fs::write(repo.join(".git/worktrees/linked/commondir"), "../..\n").unwrap();
        MANAGED.with(|m| *m.borrow_mut() = Some(managed.clone()));
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let mut settings = Settings::default();
        for (k, v) in [
            ("HOME", home.display().to_string()),
            ("HUB_API_URL", "http://hub.invalid".into()),
            ("HUB_TOKEN", "t".into()),
            ("HUB_BOT", "acme".into()),
        ] {
            settings.env.insert(k.into(), v);
        }
        let argv = |cwd: &std::path::Path| {
            let mut settings = settings.clone();
            settings.cwd = cwd.display().to_string();
            let thread = host.start_thread(&settings);
            host.argv(&thread, &host.inner().threads[&thread].clone(), None)
                .unwrap()
        };
        let mode = |cwd: &std::path::Path| {
            let argv = argv(cwd);
            argv[argv.iter().position(|a| a == "--permission-mode").unwrap() + 1].clone()
        };
        let off = |path: std::path::PathBuf, body: &str| {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, body).unwrap();
        };
        let bypass_off = r#"{"permissions": {"disableBypassPermissionsMode": "disable"}}"#;

        let plain = argv(&repo);
        assert_eq!(mode(&repo), "bypassPermissions");
        assert!(plain.contains(&"--strict-mcp-config".to_string()));
        assert!(plain.contains(&"--mcp-config".to_string()));
        // Nobody answers Claude's question to the user in a turn, in any mode.
        let at = plain.iter().position(|a| a == "--disallowedTools").unwrap();
        assert_eq!(plain[at + 1], "AskUserQuestion");
        // A setting that leaves bypass on, or a file that is not JSON, changes nothing.
        off(
            repo.join(".claude/settings.json"),
            r#"{"permissions": {"disableBypassPermissionsMode": false}}"#,
        );
        off(repo.join(".claude/settings.local.json"), "{not json");
        assert_eq!(mode(&repo), "bypassPermissions");

        // The repository's own settings turn bypass off: the turn runs in auto.
        off(repo.join(".claude/settings.json"), bypass_off);
        assert_eq!(mode(&repo), "auto");
        // With auto off as well (here in its local settings), it runs in default.
        off(
            repo.join(".claude/settings.local.json"),
            r#"{"disableAutoMode": "disable"}"#,
        );
        assert_eq!(mode(&repo), "default");
        std::fs::remove_dir_all(repo.join(".claude")).unwrap();
        assert_eq!(mode(&repo), "bypassPermissions");

        // Claude keeps the local settings at the checkout's root, and a linked worktree's at its main checkout's.
        off(repo.join(".claude/settings.local.json"), bypass_off);
        assert_eq!(mode(&repo.join("app")), "auto");
        assert_eq!(mode(&linked), "auto");
        // A link to a checkout's subfolder walks up from where it points.
        std::os::unix::fs::symlink(repo.join("app"), dir.join("app-link")).unwrap();
        assert_eq!(mode(&dir.join("app-link")), "auto");
        std::fs::remove_dir_all(repo.join(".claude")).unwrap();
        assert_eq!(mode(&linked), "bypassPermissions");

        // At the home folder, .claude/settings.json is the user's own, which the turn does not read.
        off(home.join(".claude/settings.json"), bypass_off);
        off(home.join(".claude/settings.local.json"), bypass_off);
        assert_eq!(mode(&home), "bypassPermissions");
        std::fs::remove_file(home.join(".claude/settings.local.json")).unwrap();

        // The computer's managed settings, a drop-in among them, and the config home's remote settings count too.
        off(managed.join("managed-settings.d/50-tico.json"), bypass_off);
        assert_eq!(mode(&repo), "auto");
        std::fs::remove_file(managed.join("managed-settings.d/50-tico.json")).unwrap();
        off(managed.join("managed-settings.json"), bypass_off);
        assert_eq!(mode(&repo), "auto");
        std::fs::remove_file(managed.join("managed-settings.json")).unwrap();
        off(home.join(".claude/remote-settings.json"), bypass_off);
        off(
            home.join(".claude/settings.json"),
            r#"{"permissions": {"disableAutoMode": "disable"}}"#,
        );
        assert_eq!(mode(&repo), "auto", "user settings are not read");
        std::fs::remove_file(home.join(".claude/remote-settings.json")).unwrap();
        assert_eq!(mode(&repo), "bypassPermissions");

        // A managed-mcp.json makes Claude refuse --strict-mcp-config and any --mcp-config, the hub's included.
        off(managed.join("managed-mcp.json"), r#"{"mcpServers": {}}"#);
        let managed_argv = argv(&repo);
        assert!(!managed_argv.contains(&"--strict-mcp-config".to_string()));
        assert!(!managed_argv.contains(&"--mcp-config".to_string()));
        MANAGED.with(|m| *m.borrow_mut() = None);
        std::fs::remove_dir_all(dir).ok();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn reaper_disk_quota_error_is_a_local_process_failure() {
        let quota = std::io::Error::from_raw_os_error(libc::EDQUOT);
        let reason = format!(
            "{prefix}/tmp/reap-status: {quota}",
            prefix = crate::reap::STATUS_OPEN_ERROR
        );
        let error = error_text(None, 2, &reason);
        assert!(error.contains("/tmp/reap-status"), "{error}");
        assert!(
            error.contains("Disk quota exceeded (os error 122)"),
            "{error}"
        );
        assert!(!super::super::is_limit(&error), "{error}");
    }

    #[test]
    fn claudes_refusal_to_run_as_root_is_the_turns_plain_reason() {
        let stderr = "Error: --dangerously-skip-permissions cannot be used with root/sudo privileges for security reasons\n";
        let error = error_text(None, 1, stderr);
        assert!(error.contains("as root"), "{error}");
        assert!(
            error.contains("run the Tico runner as a user other than root"),
            "{error}"
        );
        // A turn that answered keeps its own result.
        assert_eq!(
            error_text(Some(&json!({"result": "done"})), 1, stderr),
            "done"
        );
    }

    #[test]
    fn a_turn_gets_only_tico_declared_and_project_mcp_servers() {
        let dir =
            std::env::temp_dir().join(format!("claude-mcp-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join(".mcp.json"),
            r#"{"mcpServers": {"repo": {"command": "x"}, "tico": {"command": "stale"}}}"#,
        )
        .unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        for (k, v) in [
            ("HUB_API_URL", "http://hub.invalid"),
            ("HUB_TOKEN", "t"),
            ("HUB_BOT", "acme"),
        ] {
            settings.env.insert(k.into(), v.into());
        }
        let thread = host.start_thread(&settings);
        let argv = host
            .argv(&thread, &host.inner().threads[&thread].clone(), None)
            .unwrap();
        assert!(argv.contains(&"--strict-mcp-config".to_string()));
        // A bot without branches keeps out the operator's own CLAUDE.md, settings and hooks as a branch bot does.
        let at = argv
            .iter()
            .position(|a| a == "--setting-sources")
            .expect("--setting-sources on every turn");
        assert_eq!(argv[at + 1], "project,local");
        let routed = crate::model_subscriptions::ClaudeConfig::new(
            &dir,
            &crate::hosts::Env::from([("HOME".into(), dir.display().to_string())]),
        )
        .unwrap();
        settings.env.insert(
            "CLAUDE_CONFIG_DIR".into(),
            routed.path.display().to_string(),
        );
        let routed_thread = host.start_thread(&settings);
        let routed_argv = host
            .argv(
                &routed_thread,
                &host.inner().threads[&routed_thread].clone(),
                None,
            )
            .unwrap();
        assert_eq!(routed_argv[at + 1], "project,local");
        drop(routed);
        let config: Value =
            serde_json::from_str(&argv[argv.iter().position(|a| a == "--mcp-config").unwrap() + 1])
                .unwrap();
        assert_eq!(config["mcpServers"]["repo"]["command"], "x");
        assert_ne!(config["mcpServers"]["tico"]["command"], "stale");
        assert!(config["mcpServers"].get("hub").is_none());
        // A turn that starts no hub server (`HUB_MCP` off) never starts the project's own `tico` in its place.
        let mut off = settings.clone();
        off.env.insert(crate::hosts::HUB_MCP.into(), "off".into());
        let off_thread = host.start_thread(&off);
        let off_argv = host
            .argv(
                &off_thread,
                &host.inner().threads[&off_thread].clone(),
                None,
            )
            .unwrap();
        let off_config: Value = serde_json::from_str(
            &off_argv[off_argv.iter().position(|a| a == "--mcp-config").unwrap() + 1],
        )
        .unwrap();
        assert_eq!(off_config["mcpServers"]["repo"]["command"], "x");
        assert!(off_config["mcpServers"].get("tico").is_none());
        let env = turn_env(&settings);
        assert_eq!(env["ENABLE_CLAUDEAI_MCP_SERVERS"], "false");
        // A turn with no memory folder (a stateless bot) keeps auto memory off, over an inherited setting too.
        assert_eq!(env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1");
        assert!(!argv.iter().any(|a| a.contains("autoMemoryDirectory")));
        settings
            .env
            .insert("CLAUDE_CODE_DISABLE_AUTO_MEMORY".into(), "0".into());
        assert_eq!(turn_env(&settings)["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn no_secret_value_is_on_the_claude_command_line() {
        // Synthetic values only: any process on the computer can read a command line.
        let token = "synthetic-run-token-0f3a9c";
        let header = "synthetic-header-secret-7b21";
        let dir =
            std::env::temp_dir().join(format!("claude-argv-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            mcp_servers: vec![json!({"name": "linear", "transport": "http",
                "url": "https://mcp.invalid/mcp", "headers": {"Authorization": "Bearer ${LINEAR_KEY}"}})],
            ..Default::default()
        };
        for (k, v) in [
            ("HUB_API_URL", "http://hub.invalid"),
            ("HUB_TOKEN", token),
            ("HUB_BOT", "acme"),
            ("HUB_EMPLOYEE", "acme"),
            ("HUB_DIR", "/hub.invalid"),
            ("LINEAR_KEY", header),
        ] {
            settings.env.insert(k.into(), v.into());
        }
        // Every kind of Claude turn builds its command line here: a fresh, a resumed and a forked one.
        let fresh = host.start_thread(&settings);
        let forked = host.start_thread_forked(&settings, "old-session");
        for thread in [&fresh, &forked] {
            let argv = host
                .argv(thread, &host.inner().threads[thread].clone(), Some("high"))
                .unwrap();
            for arg in &argv {
                assert!(!arg.contains(token), "run token in {arg}");
                assert!(!arg.contains(header), "header secret in {arg}");
            }
            let config: Value = serde_json::from_str(
                &argv[argv.iter().position(|a| a == "--mcp-config").unwrap() + 1],
            )
            .unwrap();
            let tico = &config["mcpServers"]["tico"];
            for k in crate::hosts::HUB_MCP_ENV {
                assert_eq!(tico["env"][*k], format!("${{{k}}}"));
            }
            assert_eq!(
                config["mcpServers"]["linear"]["headers"]["Authorization"],
                "Bearer ${LINEAR_KEY}"
            );
        }
        // Claude expands the placeholders from the turn's own environment, which keeps the values.
        let env = turn_env(&settings);
        assert_eq!(env["HUB_TOKEN"], token);
        assert_eq!(env["LINEAR_KEY"], header);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn routed_claude_pins_its_loopback_settings_without_changing_direct_argv() {
        use std::os::unix::fs::PermissionsExt;

        let dir = std::env::temp_dir().join(format!("claude-routed-{}", uuid::Uuid::new_v4()));
        let config = crate::model_subscriptions::ClaudeConfig::new(
            &dir,
            &crate::hosts::Env::from([("HOME".into(), dir.display().to_string())]),
        )
        .unwrap();
        let token = "turn-placeholder";
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let settings = Settings {
            memory_dir: Some("/w/bot-acme/memory/claude".into()),
            output_style: Some("Concise".into()),
            ..Default::default()
        };
        let id = host.start_thread(&settings);
        let mut thread = host.inner().threads[&id].clone();
        let direct = host.argv(&id, &thread, None).unwrap();
        let at = direct.iter().position(|arg| arg == "--settings").unwrap() + 1;
        let direct_settings: Value = serde_json::from_str(&direct[at]).unwrap();
        assert_eq!(
            direct_settings,
            json!({
                "autoMemoryDirectory": "/w/bot-acme/memory/claude",
                "outputStyle": "Concise",
                "showThinkingSummaries": true,
            })
        );

        thread.settings.env.extend([
            ("ANTHROPIC_BASE_URL".into(), "http://127.0.0.1:1234".into()),
            ("CLAUDE_CODE_OAUTH_TOKEN".into(), token.into()),
            ("NO_PROXY".into(), "127.0.0.1,localhost".into()),
            ("no_proxy".into(), "127.0.0.1,localhost".into()),
            (
                "CLAUDE_CONFIG_DIR".into(),
                config.path.display().to_string(),
            ),
        ]);
        assert_eq!(host.argv(&id, &thread, None).unwrap(), direct);
        thread.settings.model_exit = true;
        let mut routed = host.argv(&id, &thread, None).unwrap();
        assert!(!routed.iter().any(|arg| arg.contains(token)));
        let path = std::path::Path::new(&routed[at]);
        assert_eq!(path.parent(), Some(config.path.as_path()));
        assert_eq!(
            std::fs::metadata(path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let routed_settings: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        drop(config);
        assert!(!path.exists());
        std::fs::remove_dir_all(dir).unwrap();
        let mut expected = direct_settings;
        expected["env"] = json!({
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:1234",
            "CLAUDE_CODE_OAUTH_TOKEN": token,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_AUTH_TOKEN": "",
            "CLAUDE_CODE_USE_BEDROCK": "0",
            "CLAUDE_CODE_USE_VERTEX": "0",
            "CLAUDE_CODE_USE_FOUNDRY": "0",
            "CLAUDE_CODE_USE_MANTLE": "0",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "0",
            "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "0",
            "CLAUDE_CODE_USE_GATEWAY": "0",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        });
        assert_eq!(routed_settings, expected);
        assert!(routed
            .windows(2)
            .any(|args| args == ["--setting-sources", "project,local"]));
        routed[at] = direct[at].clone();
        assert_eq!(routed, direct);
    }

    #[test]
    fn auto_memory_is_on_in_the_repository_and_claude_compacts_at_the_turns_compact_at() {
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let mut settings = Settings {
            cwd: "/w/bot-acme".into(),
            compact_at: json!(120_000),
            memory_dir: Some("/w/bot-acme/memory/claude".into()),
            ..Default::default()
        };
        // Inherited from a runner that itself runs under Claude Code with auto memory off.
        settings
            .env
            .insert("CLAUDE_CODE_DISABLE_AUTO_MEMORY".into(), "1".into());
        let thread = host.start_thread(&settings);
        let argv = host
            .argv(&thread, &host.inner().threads[&thread].clone(), None)
            .unwrap();
        let at = argv
            .iter()
            .position(|a| a == "--settings")
            .expect("--settings");
        let given: Value = serde_json::from_str(&argv[at + 1]).unwrap();
        assert_eq!(
            given,
            json!({"autoMemoryDirectory": "/w/bot-acme/memory/claude", "showThinkingSummaries": true})
        );
        assert!(!argv.contains(&"--autocompact".to_string()), "{argv:?}");
        let env = turn_env(&settings);
        assert!(!env.contains_key("CLAUDE_CODE_DISABLE_AUTO_MEMORY"));
        assert_eq!(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "120000");
    }

    #[test]
    fn the_output_style_goes_in_the_one_settings_flag_beside_auto_memory_and_default_adds_none() {
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let given = |settings: &Settings| -> Vec<Value> {
            let thread = host.start_thread(settings);
            let argv = host
                .argv(&thread, &host.inner().threads[&thread].clone(), None)
                .unwrap();
            argv.iter()
                .enumerate()
                .filter(|(_, a)| *a == "--settings")
                .map(|(i, _)| serde_json::from_str(&argv[i + 1]).unwrap())
                .collect()
        };
        let mut settings = Settings {
            cwd: "/w/bot-acme".into(),
            memory_dir: Some("/w/bot-acme/memory/claude".into()),
            output_style: Some("Concise".into()),
            ..Default::default()
        };
        assert_eq!(
            given(&settings),
            vec![
                json!({"autoMemoryDirectory": "/w/bot-acme/memory/claude", "outputStyle": "Concise", "showThinkingSummaries": true})
            ]
        );
        settings.memory_dir = None;
        assert_eq!(
            given(&settings),
            vec![json!({"outputStyle": "Concise", "showThinkingSummaries": true})]
        );
        // Default (none saved, or an older server) passes no outputStyle; thinking summaries are always asked for.
        settings.output_style = None;
        assert_eq!(
            given(&settings),
            vec![json!({"showThinkingSummaries": true})]
        );
        settings.memory_dir = Some("/w/bot-acme/memory/claude".into());
        assert_eq!(
            given(&settings),
            vec![
                json!({"autoMemoryDirectory": "/w/bot-acme/memory/claude", "showThinkingSummaries": true})
            ]
        );
    }

    /// One stream-json `assistant` line: Claude Code writes each content block of a message on its own line.
    fn block_line(model: &str, id: &str, block: Value) -> Value {
        json!({"type": "assistant", "parent_tool_use_id": null,
               "message": {"id": id, "model": model, "role": "assistant", "content": [block]}})
    }

    /// The `message` and `tool` events the lines make, in order, as (kind, text or tool name, a progress line: marked
    /// `progress` and not `final`).
    fn shown(model: &str, blocks: &[Value]) -> (Vec<(String, String, bool)>, Option<String>) {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        for b in blocks {
            host.on_message(&block_line(model, "msg_1", b.clone()), "th", "tu");
        }
        let mut got = vec![];
        while let Ok(ev) = rx.try_recv() {
            match ev["kind"].as_str() {
                Some("message") => got.push((
                    "message".into(),
                    text_of(&ev["text"]),
                    ev["progress"] == true && ev["final"] == false,
                )),
                Some("tool") => got.push(("tool".into(), text_of(&ev["name"]), false)),
                _ => {}
            }
        }
        let reply = host.inner().reply.get("tu").cloned();
        (got, reply)
    }

    #[test]
    fn on_claude_5_1_and_later_the_thinking_before_a_tool_call_shows_as_a_progress_line() {
        let thinking = |t: &str| json!({"type": "thinking", "thinking": t, "signature": "s"});
        let tool = json!({"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}});
        let update = "Reading the runner's Claude host.";
        let turn = [thinking(""), thinking(update), tool.clone()];
        for model in [
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-fable-5-1",
            "claude-fable-5-2",
            "claude-haiku-6",
        ] {
            let (got, reply) = shown(model, &turn);
            assert_eq!(
                got.first(),
                Some(&("message".to_string(), update.to_string(), true)),
                "{model}: {got:?}"
            );
            assert_eq!(
                got.iter().filter(|e| e.0 == "message").count(),
                1,
                "{model}: {got:?}"
            );
            assert!(got.iter().any(|e| e.0 == "tool"), "{model}: {got:?}");
            // A progress line is not the turn's reply: the final reply stays what the model last wrote as text.
            assert_eq!(reply, None, "{model}");
        }
        // Before 5.1 thinking is the model's own and stays out of the thread.
        for model in [
            "claude-opus-5",
            "claude-sonnet-4-5",
            "claude-opus-5-20251101",
        ] {
            let (got, _) = shown(model, &turn);
            assert!(got.iter().all(|e| e.0 != "message"), "{model}: {got:?}");
        }
        // Only a second thinking block of the same message, right before a tool call, is the update (as T3 Code).
        for blocks in [
            vec![thinking(update), tool.clone()],
            vec![
                thinking(""),
                thinking(update),
                json!({"type": "text", "text": "Done."}),
            ],
            vec![thinking(""), thinking("   "), tool.clone()],
        ] {
            let (got, _) = shown("claude-opus-5-5", &blocks);
            let updates: Vec<_> = got
                .iter()
                .filter(|e| e.0 == "message" && (e.1 == update || e.1.trim().is_empty()))
                .collect();
            assert!(updates.is_empty(), "{blocks:?}: {got:?}");
        }
        // Thinking of another message does not carry over to this one's tool call.
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        for (id, b) in [
            ("msg_1", thinking("")),
            ("msg_1", thinking(update)),
            ("msg_2", tool),
        ] {
            host.on_message(&block_line("claude-opus-5-5", id, b), "th", "tu");
        }
        while let Ok(ev) = rx.try_recv() {
            assert_ne!(ev["kind"], "message", "{ev}");
        }
    }

    #[test]
    fn only_a_hidden_process_another_user_owns_leaves_the_process_table_whole() {
        use std::io::{Error, ErrorKind};
        let claude = 10003;
        let owner = |uid: u32| -> std::io::Result<u32> { Ok(uid) };
        // Exited since the folder was listed: whoever owned it.
        for e in [
            Error::from(ErrorKind::NotFound),
            Error::from_raw_os_error(libc::ESRCH),
        ] {
            assert!(not_ours_to_read(&e, owner(claude), claude), "{e}");
            assert!(
                not_ours_to_read(&e, Err(Error::from(ErrorKind::NotFound)), claude),
                "{e}"
            );
        }
        for e in [
            Error::from(ErrorKind::PermissionDenied),
            Error::from_raw_os_error(libc::EACCES),
            Error::from_raw_os_error(libc::EPERM),
        ] {
            // Hidden and another user's (a container's root processes, the supervisor's own under isolation).
            assert!(not_ours_to_read(&e, owner(0), claude), "{e}");
            assert!(not_ours_to_read(&e, owner(10002), claude), "{e}");
            // Hidden but Claude's user's (a child that made itself non-dumpable): may be Claude's.
            assert!(!not_ours_to_read(&e, owner(claude), claude), "{e}");
            // Owner unreadable: may be Claude's, unless it exited meanwhile.
            assert!(
                !not_ours_to_read(&e, Err(Error::from(ErrorKind::PermissionDenied)), claude),
                "{e}"
            );
            assert!(
                not_ours_to_read(&e, Err(Error::from(ErrorKind::NotFound)), claude),
                "{e}"
            );
        }
        assert!(!not_ours_to_read(
            &Error::from_raw_os_error(libc::EIO),
            owner(0),
            claude
        ));
    }

    #[test]
    fn claude_searches_its_tools_unless_the_turn_says_otherwise() {
        let mut settings = Settings::default();
        settings.env.insert("HOME".into(), "/h".into());
        assert_eq!(turn_env(&settings)["ENABLE_TOOL_SEARCH"], "true");
        settings
            .env
            .insert("ENABLE_TOOL_SEARCH".into(), "false".into());
        assert_eq!(turn_env(&settings)["ENABLE_TOOL_SEARCH"], "false");
    }

    fn stream_line(event: Value) -> Value {
        json!({"type": "stream_event", "parent_tool_use_id": null, "event": event})
    }

    fn tool_start_line(id: &str, name: &str) -> Value {
        stream_line(json!({"type": "content_block_start", "index": 1,
                           "content_block": {"type": "tool_use", "id": id, "name": name, "input": {}}}))
    }

    fn drain(rx: &mut mpsc::UnboundedReceiver<Value>) -> Vec<Value> {
        std::iter::from_fn(|| rx.try_recv().ok()).collect()
    }

    #[test]
    fn a_call_is_reported_as_the_model_starts_writing_it_and_once_more_only_with_what_its_input_adds(
    ) {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let model = "claude-opus-5-5";
        // A file being written: reported before its content streams, then once whole with its path.
        host.on_message(&tool_start_line("t1", "Write"), "th", "tu");
        let early = drain(&mut rx);
        assert_eq!(early.len(), 1, "{early:?}");
        assert_eq!(
            (
                &early[0]["kind"],
                &early[0]["tool"],
                &early[0]["status"],
                &early[0]["item_id"],
                &early[0]["summary"]
            ),
            (
                &json!("tool"),
                &json!("Write"),
                &json!("started"),
                &json!("t1"),
                &json!("")
            )
        );
        let write = json!({"type": "tool_use", "id": "t1", "name": "Write",
                           "input": {"file_path": "/w/notes.md", "content": "long"}});
        host.on_message(&block_line(model, "msg_1", write.clone()), "th", "tu");
        let whole = drain(&mut rx);
        assert_eq!(whole.len(), 1, "{whole:?}");
        assert_eq!(whole[0]["item_id"], "t1");
        assert_eq!(whole[0]["summary"], "/w/notes.md");
        host.on_message(&block_line(model, "msg_1", write), "th", "tu");
        assert!(drain(&mut rx).is_empty(), "a call starts once");
        // A tool server's input adds nothing it may show: reported once.
        host.on_message(&tool_start_line("t2", "mcp__tico__task_list"), "th", "tu");
        let mcp = json!({"type": "tool_use", "id": "t2", "name": "mcp__tico__task_list", "input": {"q": "x"}});
        host.on_message(&block_line(model, "msg_1", mcp), "th", "tu");
        let once = drain(&mut rx);
        assert_eq!(once.len(), 1, "{once:?}");
        assert!(host
            .tool_ended("t2", "completed", false, &Value::Null, "th", "tu")
            .is_some());
        drain(&mut rx);
        // A shell's label and outside actions are read from its command: it waits for the whole call.
        host.on_message(&tool_start_line("t3", "Bash"), "th", "tu");
        assert!(drain(&mut rx).is_empty());
        let bash = json!({"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "gh pr merge 4"}});
        host.on_message(&block_line(model, "msg_1", bash), "th", "tu");
        let shell = drain(&mut rx);
        assert_eq!(shell.len(), 1, "{shell:?}");
        assert_eq!(shell[0]["outside_actions"], json!(["merge pull request"]));
    }

    #[test]
    fn a_call_reported_early_still_follows_the_line_that_introduces_it() {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let model = "claude-opus-5-5";
        let thinking = |t: &str| json!({"type": "thinking", "thinking": t, "signature": "s"});
        let update = "Writing the notes.";
        host.on_message(
            &stream_line(
                json!({"type": "message_start", "message": {"id": "msg_1", "model": model}}),
            ),
            "th",
            "tu",
        );
        host.on_message(&block_line(model, "msg_1", thinking("")), "th", "tu");
        host.on_message(&block_line(model, "msg_1", thinking(update)), "th", "tu");
        host.on_message(&tool_start_line("t1", "Write"), "th", "tu");
        let write =
            json!({"type": "tool_use", "id": "t1", "name": "Write", "input": {"content": "x"}});
        host.on_message(&block_line(model, "msg_1", write), "th", "tu");
        let kinds: Vec<(String, String)> = drain(&mut rx)
            .iter()
            .filter(|e| e["kind"] != "delta")
            .map(|e| (text_of(&e["kind"]), text_of(&e["text"])))
            .collect();
        assert_eq!(
            kinds,
            [
                ("message".to_string(), update.to_string()),
                ("tool".to_string(), String::new())
            ]
        );
        // The thinking of a message that ended is not the next message's line.
        host.on_message(&block_line(model, "msg_2", thinking("")), "th", "tu");
        host.on_message(&block_line(model, "msg_2", thinking(update)), "th", "tu");
        host.on_message(
            &stream_line(
                json!({"type": "message_start", "message": {"id": "msg_3", "model": model}}),
            ),
            "th",
            "tu",
        );
        host.on_message(&tool_start_line("t2", "Write"), "th", "tu");
        assert!(drain(&mut rx).iter().all(|e| e["kind"] != "message"));
    }

    #[test]
    fn a_secret_with_spaces_across_the_end_of_a_long_command_leaves_no_part_of_it() {
        let secret = "correct horse battery\nstaple of acme";
        let aid = "a-long-command-turn";
        crate::redact::register(
            aid,
            Arc::new(crate::redact::Redactor::new(&[secret.to_string()])),
        );
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let start = "deploy ".repeat(COMMAND_CHARS / 7 - 2);
        assert!(start.len() + 20 <= COMMAND_CHARS && start.len() + secret.len() > COMMAND_CHARS);
        let said = format!("{start}{secret} now");
        for (id, name, input) in [
            ("t1", "Bash", json!({"command": said})),
            ("t2", "Write", json!({"content": said})),
        ] {
            host.tool_started(
                &json!({"id": id, "name": name, "input": input}),
                None,
                "th",
                "tu",
                false,
            );
        }
        crate::redact::release(aid);
        let inner = host.inner();
        for id in ["t1", "t2"] {
            let shown = &inner.tools[id].input;
            assert!(shown.contains("deploy deploy"), "{shown}");
            assert!(!shown.contains("correct"), "{shown}");
        }
        assert_eq!(
            inner.tools["t1"].command.as_ref(),
            Some(&inner.tools["t1"].input)
        );
    }

    #[test]
    fn a_thinking_model_says_it_thinks_at_most_every_few_seconds_and_never_what() {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let secret = "The private Q3 numbers say";
        host.on_message(&stream_line(json!({"type": "content_block_start", "index": 0,
                                            "content_block": {"type": "thinking", "thinking": ""}})), "th", "tu");
        for _ in 0..1000 {
            host.on_message(&stream_line(json!({"type": "content_block_delta", "index": 0,
                                                "delta": {"type": "thinking_delta", "thinking": secret}})), "th", "tu");
        }
        let said = drain(&mut rx);
        assert_eq!(
            said,
            [
                json!({"kind": "delta", "thread_id": "th", "turn_id": "tu", "text": "", "delta_kind": "thought"})
            ]
        );
        // A later thinking block is a new stretch of thinking: said again at once.
        host.on_message(&stream_line(json!({"type": "content_block_start", "index": 2,
                                            "content_block": {"type": "thinking", "thinking": ""}})), "th", "tu");
        let again = drain(&mut rx);
        assert_eq!(again.len(), 1);
        assert!(!again[0].to_string().contains(secret));
        // Then once more only after THOUGHT_EVERY.
        host.inner().thought_at = Some(Instant::now() - THOUGHT_EVERY);
        host.on_message(&stream_line(json!({"type": "content_block_delta", "index": 2,
                                            "delta": {"type": "thinking_delta", "thinking": secret}})), "th", "tu");
        assert_eq!(drain(&mut rx).len(), 1);
    }

    #[test]
    fn a_process_is_not_kept_for_a_plan_exit_or_a_credential_file_and_says_so() {
        let dir =
            std::env::temp_dir().join(format!("claude-miss-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let keeper = Arc::new(Keeper::new(dir.join("warm"), 4));
        let host = ClaudeHost::with_keeper("acme", vec!["claude".into()], tx.clone(), Some(keeper));
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings
            .env
            .insert("HOME".into(), dir.display().to_string());
        let id = host.start_thread(&settings);
        let thread = || host.inner().threads[&id].clone();
        assert!(host.fingerprint(&id, &thread(), None).is_ok());
        let mut t = thread();
        t.settings.model_exit = true;
        assert_eq!(host.fingerprint(&id, &t, None).err(), Some("model_exit"));
        let mut t = thread();
        t.settings.env.insert(
            "ACME_KEY_FILE".into(),
            dir.join(format!("{}acme", crate::env::CREDENTIAL_FILE))
                .display()
                .to_string(),
        );
        assert_eq!(
            host.fingerprint(&id, &t, None).err(),
            Some("credential_file")
        );
        let mut t = thread();
        t.settings.cwd = dir.join("gone").display().to_string();
        assert_eq!(host.fingerprint(&id, &t, None).err(), Some("folder"));
        let bare = ClaudeHost::new("acme", vec!["claude".into()], tx);
        assert_eq!(
            bare.fingerprint(&id, &thread(), None).err(),
            Some("no_keeper")
        );
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn claude_gets_the_compact_at_it_is_given_and_none_when_it_is_given_none() {
        let mut settings = Settings::default();
        settings.env.insert("HOME".into(), "/h".into());
        // The 1M variant gets the same: the setting, never Claude's own ~967k "auto".
        settings.model = Some("claude-opus-5-5[1m]".into());
        settings.compact_at = json!(400_000);
        assert_eq!(
            turn_env(&settings)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"],
            "400000"
        );
        settings.compact_at = json!("150000");
        assert_eq!(
            turn_env(&settings)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"],
            "150000"
        );
        for none in [json!(null), json!(0), json!(""), json!("auto")] {
            settings.compact_at = none.clone();
            assert!(
                !turn_env(&settings).contains_key("CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
                "{none}"
            );
        }
    }

    #[tokio::test]
    async fn a_turn_starts_claude_with_its_compact_at() {
        let dir = std::env::temp_dir().join(format!(
            "tico-claude-compact-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let exe = dir.join("claude");
        crate::util::write_script(
            &exe,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.325 (Claude Code)'; exit 0;; esac\nprintf '%s' \"$CLAUDE_CODE_AUTO_COMPACT_WINDOW\" > window.txt\nIFS= read -r line\nexit 0\n",
        );
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![exe.display().to_string()], tx);
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            compact_at: json!(300_000),
            ..Default::default()
        };
        settings
            .env
            .insert("HOME".into(), dir.display().to_string());
        settings
            .env
            .insert("PATH".into(), std::env::var("PATH").unwrap_or_default());
        let thread = host.start_thread(&settings);
        let t = host.inner().threads[&thread].clone();
        let (mut child, _stderr, _status) = host.launch(&thread, &t, None, "turn").unwrap();
        drop(child.stdin.take());
        child.wait().await.unwrap();
        assert_eq!(
            std::fs::read_to_string(dir.join("window.txt")).unwrap(),
            "300000"
        );
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_turn_never_runs_claude_on_an_inherited_or_granted_config_dir() {
        const CHILD: &str = "TICO_TEST_TURN_CONFIG_DIR";
        let Some(root) = std::env::var_os(CHILD).map(std::path::PathBuf::from) else {
            // A process of its own, whose environment points Claude at a folder outside the turn's HOME.
            let root = std::env::temp_dir().join(format!(
                "tico-turn-config-dir-{}",
                uuid::Uuid::new_v4().simple()
            ));
            let out = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "hosts::claude::tests::a_turn_never_runs_claude_on_an_inherited_or_granted_config_dir", "--nocapture"])
                .env(CHILD, &root).env("HOME", root.join("home")).env("CLAUDE_CONFIG_DIR", root.join("outside")).output().unwrap();
            std::fs::remove_dir_all(&root).ok();
            let said = String::from_utf8_lossy(&out.stdout);
            assert!(
                out.status.success() && said.contains("1 passed"),
                "{said}{}",
                String::from_utf8_lossy(&out.stderr)
            );
            return;
        };
        // The same session's transcript in both folders: the turn's is the one under its HOME.
        for dir in ["home/.claude", "outside", "profile/.claude"] {
            std::fs::create_dir_all(root.join(dir).join("projects/p")).unwrap();
            std::fs::write(root.join(dir).join("projects/p/s1.jsonl"), dir).unwrap();
        }
        // No environment given: this process's, without its CLAUDE_CONFIG_DIR.
        let bare = Settings::default();
        let env = turn_env(&bare);
        assert_eq!(env["HOME"], root.join("home").display().to_string());
        assert!(!env.contains_key("CLAUDE_CONFIG_DIR"), "{env:?}");
        assert_eq!(
            transcript(&bare, "s1"),
            Some(root.join("home/.claude/projects/p/s1.jsonl"))
        );
        // A profile's environment that carries one anyway (an inherited or granted value): left out too.
        let mut given = Settings::default();
        given
            .env
            .insert("HOME".into(), root.join("profile").display().to_string());
        given.env.insert(
            "CLAUDE_CONFIG_DIR".into(),
            root.join("outside").display().to_string(),
        );
        let env = turn_env(&given);
        assert_eq!(env["HOME"], root.join("profile").display().to_string());
        assert!(!env.contains_key("CLAUDE_CONFIG_DIR"), "{env:?}");
        assert_eq!(
            transcript(&given, "s1"),
            Some(root.join("profile/.claude/projects/p/s1.jsonl"))
        );
    }

    /// Runs one turn on a `claude` that writes `first`, waits a second, writes `then`, and exits when stdin closes.
    async fn limit_turn(
        first: &str,
        then: &str,
        steer_after_first: bool,
    ) -> (Vec<Value>, Option<bool>) {
        let dir =
            std::env::temp_dir().join(format!("claude-limit-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("first.jsonl"), first).unwrap();
        std::fs::write(dir.join("then.jsonl"), then).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat first.jsonl\nsleep 1\ncat then.jsonl\ncat >/dev/null\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let turn = host.start_turn(&thread, "hello", None).unwrap();
        let (mut got, mut steered) = (vec![], None);
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            if steer_after_first && steered.is_none() && ev["kind"] == "message" {
                steered = Some(host.steer(&thread, &turn, "one more thing").is_ok());
            }
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        std::fs::remove_dir_all(dir).unwrap();
        (got, steered)
    }

    /// Runs one turn on a `claude` that writes `first` (a background task starts, then a `result`), then writes `then`
    /// once a steer arrives on stdin, or `idle` after a second with none, and exits when stdin closes. With `steer`,
    /// one goes in after the first `result` was read.
    async fn background_turn(
        first: &str,
        then: &str,
        idle: &str,
        steer: bool,
    ) -> (Vec<Value>, Option<bool>) {
        let dir = std::env::temp_dir().join(format!("claude-bg-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        for (name, text) in [
            ("first.jsonl", first),
            ("then.jsonl", then),
            ("idle.jsonl", idle),
        ] {
            std::fs::write(dir.join(name), text).unwrap();
        }
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat first.jsonl\nif [ -s then.jsonl ]; then IFS= read -r steer && cat then.jsonl; else sleep 1; cat idle.jsonl; fi\ncat >/dev/null\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let turn = host.start_turn(&thread, "hello", None).unwrap();
        let mut steered = None;
        if steer {
            // Once the first `result` is read: the turn's own answer is in, its background task still runs.
            let deadline = Instant::now() + Duration::from_secs(10);
            while !host
                .inner()
                .pipe
                .as_ref()
                .is_some_and(|p| p.answered || !p.open)
                && Instant::now() < deadline
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            steered = Some(host.steer(&thread, &turn, "Did you delegate this?").is_ok());
        }
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        std::fs::remove_dir_all(dir).unwrap();
        (got, steered)
    }

    /// A `modelUsage` for one model: uncached input, cache reads, cache writes, output.
    fn model_usage(n: [i64; 4]) -> Value {
        json!({"claude-haiku-5-5": {"inputTokens": n[0], "cacheReadInputTokens": n[1], "cacheCreationInputTokens": n[2],
                                    "outputTokens": n[3], "costUSD": 0}})
    }

    fn cost_state(cost: f64, n: [i64; 4]) -> String {
        json!({"type": "cost-state", "sessionId": "s", "totalCostUSD": cost, "modelUsage": model_usage(n)}).to_string()
    }

    fn cost_result(cost: f64, usage: [i64; 4], session: [i64; 4]) -> String {
        json!({"type": "result", "subtype": "success", "is_error": false, "result": "Done.", "num_turns": 1,
               "total_cost_usd": cost, "modelUsage": model_usage(session),
               "usage": {"input_tokens": usage[0], "cache_read_input_tokens": usage[1],
                         "cache_creation_input_tokens": usage[2], "output_tokens": usage[3]}})
        .to_string()
    }

    /// One turn whose Claude prints `out`: on a new session, on a resumed one or on a fork of "old-session", with
    /// `saved` as the transcript the resumed or forked session starts from (none: not on this computer). Its events.
    async fn cost_turn(how: &str, saved: Option<&str>, out: &str) -> Vec<Value> {
        let dir =
            std::env::temp_dir().join(format!("claude-cost-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join(".claude/projects/acme")).unwrap();
        std::fs::write(dir.join("out.jsonl"), out).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.327 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat out.jsonl\ncat >/dev/null\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        settings
            .env
            .insert("HOME".into(), dir.display().to_string());
        let (thread, session) = match how {
            "new" => (host.start_thread(&settings), String::new()),
            "fork" => (
                host.start_thread_forked(&settings, "old-session"),
                "old-session".to_string(),
            ),
            _ => {
                let id = uuid::Uuid::new_v4().to_string();
                (host.resume_thread(&id, &settings), id)
            }
        };
        if let Some(saved) = saved {
            std::fs::write(
                dir.join(format!(".claude/projects/acme/{session}.jsonl")),
                saved,
            )
            .unwrap();
        }
        host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        std::fs::remove_dir_all(dir).unwrap();
        got
    }

    fn tokens_of(got: &[Value]) -> Value {
        got.iter()
            .find(|e| e["kind"] == "tokens")
            .cloned()
            .unwrap_or_else(|| panic!("no tokens: {got:?}"))
    }

    /// A transcript as Claude leaves it: messages, the cost-state its last process wrote as it exited, and what a
    /// later killed process wrote with no cost-state of its own; a message that names the record is not one.
    fn saved(cost: f64, n: [i64; 4]) -> String {
        [
            r#"{"type": "user", "message": {"role": "user", "content": "hello"}}"#.to_string(),
            cost_state(0.4, [1, 100, 100, 10]),
            r#"{"type": "system", "subtype": "compact_boundary"}"#.to_string(),
            cost_state(cost, n),
            r#"{"type": "user", "message": {"role": "user", "content": "what is a cost-state record?"}}"#.to_string(),
        ]
        .join("\n")
            + "\n"
    }

    #[tokio::test]
    async fn a_resumed_session_records_only_what_this_turn_spent() {
        // Claude restores the session's 1.50 and counts on from it: this turn spent 0.25 of the 1.75 it reports.
        let out = cost_result(1.75, [2, 3000, 500, 40], [12, 23000, 2500, 240]) + "\n";
        let got = cost_turn("resume", Some(&saved(1.5, [10, 20000, 2000, 200])), &out).await;
        let tokens = tokens_of(&got);
        assert!(
            (tokens["cost_usd"].as_f64().unwrap() - 0.25).abs() < 1e-9,
            "{tokens}"
        );
        assert_eq!(tokens["usage"]["input"], json!(3502), "{tokens}");
    }

    #[tokio::test]
    async fn a_fork_records_only_what_it_spent_past_its_source() {
        // `--fork-session` restores the source session's spend as well (Claude Code 2.1.327).
        let out = cost_result(2.1, [2, 3000, 500, 40], [12, 23000, 2500, 240]) + "\n";
        let got = cost_turn("fork", Some(&saved(2.0, [10, 20000, 2000, 200])), &out).await;
        assert!(
            (tokens_of(&got)["cost_usd"].as_f64().unwrap() - 0.1).abs() < 1e-9,
            "{got:?}"
        );
    }

    #[tokio::test]
    async fn a_new_session_records_what_it_reports() {
        let out = cost_result(0.3, [2, 3000, 500, 40], [2, 3000, 500, 40]) + "\n";
        let got = cost_turn("new", None, &out).await;
        assert!(
            (tokens_of(&got)["cost_usd"].as_f64().unwrap() - 0.3).abs() < 1e-9,
            "{got:?}"
        );
    }

    #[tokio::test]
    async fn an_unknown_start_leaves_the_cost_to_the_server_never_the_session_total() {
        let out = cost_result(1.75, [2, 3000, 500, 40], [12, 23000, 2500, 240]) + "\n";
        // No transcript where the turn's Claude keeps it; a garbled cost-state; a start Claude did not restore (less
        // spent than it, or fewer tokens): the tokens still go, at no cost of the runner's.
        let garbled = saved(1.5, [10, 20000, 2000, 200])
            + "{\"type\": \"cost-state\", \"totalCostUSD\": 1.\n";
        let more = saved(2.5, [10, 20000, 2000, 200]);
        let fewer = saved(1.0, [10, 90000, 2000, 200]);
        for (start, why) in [
            (None, "missing"),
            (Some(garbled.as_str()), "garbled"),
            (Some(more.as_str()), "not restored"),
            (Some(fewer.as_str()), "fewer tokens"),
        ] {
            let got = cost_turn("resume", start, &out).await;
            let tokens = tokens_of(&got);
            assert_eq!(tokens["cost_usd"], Value::Null, "{why}: {tokens}");
            assert_eq!(tokens["usage"]["input"], json!(3502), "{why}: {tokens}");
        }
    }

    #[tokio::test]
    async fn a_step_a_steer_cut_short_keeps_the_tokens_its_stream_reported() {
        // Claude Code 2.1.327 ends the cut-short step on a result of no usage; the steer's own result follows.
        let start = r#"{"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3704, "cache_read_input_tokens": 14877, "output_tokens": 8}}}}"#;
        let delta = r#"{"type": "stream_event", "event": {"type": "message_delta", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3704, "cache_read_input_tokens": 14877, "output_tokens": 8}}}"#;
        let cut = cost_result(0.0009, [0, 0, 0, 0], [2, 14877, 3704, 8]);
        let steer = r#"{"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m2", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 79, "cache_read_input_tokens": 18556, "output_tokens": 4}}}}"#;
        let done = cost_result(0.0011, [2, 18556, 79, 4], [4, 33433, 3783, 12]);
        let out = [start, delta, &cut, steer, &done].join("\n") + "\n";
        let got = cost_turn("new", None, &out).await;
        let tokens = tokens_of(&got);
        assert_eq!(
            (
                &tokens["usage"]["input"],
                &tokens["usage"]["cached"],
                &tokens["usage"]["cache_write"],
                &tokens["usage"]["output"]
            ),
            (
                &json!(3706 + 14877 + 18637),
                &json!(14877 + 18556),
                &json!(3704 + 79),
                &json!(12)
            ),
            "{tokens}"
        );
        assert!(
            (tokens["cost_usd"].as_f64().unwrap() - 0.0011).abs() < 1e-9,
            "{tokens}"
        );
    }

    #[tokio::test]
    async fn a_resumed_turns_unsettled_cache_writes_leave_the_one_hour_split_unreported() {
        // The result's 500 writes were all 1-hour; a later request no result followed wrote 100 more of no stated TTL.
        // Reporting 500 as the 1-hour share of 600 would understate it: no split is reported and the server falls back.
        let mut first: Value = serde_json::from_str(&cost_result(
            1.75,
            [2, 3000, 500, 40],
            [12, 23000, 2500, 240],
        ))
        .unwrap();
        first["usage"]["cache_creation"] =
            json!({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 500});
        let more = r#"{"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m2", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 3500, "output_tokens": 5}}}}"#;
        let out = [first.to_string().as_str(), more].join("\n") + "\n";
        let got = cost_turn("resume", Some(&saved(1.5, [10, 20000, 2000, 200])), &out).await;
        let tokens = tokens_of(&got);
        assert_eq!(tokens["usage"]["cache_write"], json!(600), "{tokens}");
        assert!(tokens["usage"].get("cache_write_1h").is_none(), "{tokens}");
    }

    #[tokio::test]
    async fn a_request_no_result_followed_keeps_its_tokens_and_leaves_the_cost_unknown() {
        // A priced result, then a follow-up's request the process was stopped in: what that cost Claude never said.
        let first = cost_result(0.05, [2, 10584, 5833, 8], [2, 10584, 5833, 8]);
        let more = r#"{"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m2", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 16000, "output_tokens": 30}}}}"#;
        let got = cost_turn("new", None, &[first.as_str(), more].join("\n")).await;
        let tokens = tokens_of(&got);
        assert_eq!(tokens["cost_usd"], Value::Null, "{tokens}");
        assert_eq!(
            (&tokens["usage"]["input"], &tokens["usage"]["output"]),
            (&json!(16419 + 16102), &json!(38)),
            "{tokens}"
        );
    }

    #[tokio::test]
    async fn a_compaction_counts_its_summary_from_the_session_count() {
        // /compact's summary request is in no stream and its result reports no usage; the session's count grew.
        // Claude echoes the /compact it read, so this result answers it.
        let read = r#"{"type": "user", "isReplay": true, "message": {"role": "user", "content": "/compact"}}"#;
        let out = read.to_string()
            + "\n"
            + &json!({"type": "result", "subtype": "success", "is_error": false, "result": "", "num_turns": 0,
                         "total_cost_usd": 0.0856146, "modelUsage": model_usage([2000, 23378, 9460, 407]),
                         "usage": {"input_tokens": 0, "output_tokens": 0}})
        .to_string()
            + "\n";
        let got = cost_turn("resume", Some(&saved(0.0488888, [2, 10584, 5833, 5])), &out).await;
        let tokens = tokens_of(&got);
        assert_eq!(
            (
                &tokens["usage"]["input"],
                &tokens["usage"]["cached"],
                &tokens["usage"]["cache_write"],
                &tokens["usage"]["output"]
            ),
            (
                &json!(1998 + 12794 + 3627),
                &json!(12794),
                &json!(3627),
                &json!(402)
            ),
            "{tokens}"
        );
        assert!(
            (tokens["cost_usd"].as_f64().unwrap() - 0.0367258).abs() < 1e-9,
            "{tokens}"
        );
    }

    #[test]
    fn the_last_cost_state_is_read_back_across_chunks() {
        let dir = std::env::temp_dir().join(format!("claude-cs-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("t.jsonl");
        let filler = |n: usize| {
            (0..n)
                .map(|i| {
                    json!({"type": "assistant", "text": "x".repeat(700 + i % 300)}).to_string()
                        + "\n"
                })
                .collect::<String>()
        };
        // Records far from the end and straddling a chunk edge: the last one wins.
        let text = filler(150)
            + &cost_state(1.0, [1, 2, 3, 4])
            + "\n"
            + &filler(100)
            + &cost_state(2.0, [1, 2, 3, 4])
            + "\n"
            + &filler(180);
        std::fs::write(&path, &text).unwrap();
        assert_eq!(
            last_cost_state(&path, COST_STATE_SCAN)
                .unwrap()
                .unwrap()
                .cost,
            2.0
        );
        // Not within reach of a longer file's end: unknown, unlike a file with none.
        assert!(last_cost_state(&path, 4096).is_err());
        std::fs::write(&path, filler(200)).unwrap();
        assert_eq!(last_cost_state(&path, COST_STATE_SCAN), Ok(None));
        // A line far longer than any record, between two records, is skipped over.
        let huge = json!({"type": "assistant", "text": "y".repeat(3 << 20)}).to_string();
        std::fs::write(
            &path,
            cost_state(4.0, [1, 2, 3, 4]) + "\n" + &huge + "\n" + &filler(3),
        )
        .unwrap();
        assert_eq!(
            last_cost_state(&path, COST_STATE_SCAN)
                .unwrap()
                .unwrap()
                .cost,
            4.0
        );
        std::fs::write(
            &path,
            huge.clone() + "\n" + &cost_state(5.0, [1, 2, 3, 4]) + "\n" + &huge,
        )
        .unwrap();
        assert_eq!(
            last_cost_state(&path, COST_STATE_SCAN)
                .unwrap()
                .unwrap()
                .cost,
            5.0
        );
        // The first line of the file, and a file of one line with no newline.
        std::fs::write(&path, cost_state(3.0, [1, 2, 3, 4])).unwrap();
        assert_eq!(
            last_cost_state(&path, COST_STATE_SCAN)
                .unwrap()
                .unwrap()
                .cost,
            3.0
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn voice_uses_the_handed_model_effort_and_style_for_both_utterances() {
        let dir = std::env::temp_dir().join(format!("claude-voice-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            r#"#!/bin/sh
case "$1" in --version) echo '2.1.296 (Claude Code)'; exit 0;; esac
echo "$$" >> launches
printf '%s\n' "$@" > args
IFS= read -r line || exit 1
case "$line" in *READY*) printf '%s\n' '{"type":"result","result":"READY"}';; *) exit 2;; esac
IFS= read -r line || exit 1
case "$line" in *First*) printf '%s\n' '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"Here."}}}' '{"type":"result","result":"Here."}';; *) exit 3;; esac
IFS= read -r line || exit 1
case "$line" in *Second*) printf '%s\n' '{"type":"result","result":"Again."}';; *) exit 4;; esac
"#,
        );
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let thread = host.start_thread(&Settings {
            cwd: dir.display().to_string(),
            model: Some("synthetic-voice-model".into()),
            effort: Some("low".into()),
            output_style: Some("Concise".into()),
            ..Default::default()
        });
        let mut resident =
            ClaudeProcess::spawn(&host, &thread, None, "voice-attempt", "voice session").unwrap();
        tokio::time::timeout(Duration::from_secs(10), async {
            resident.send_turn("Reply with READY").await.unwrap();
            assert_eq!(resident.next_event().await.unwrap()["result"], "READY");
            resident.send_turn("First utterance").await.unwrap();
            assert_eq!(
                voice_delta(&resident.next_event().await.unwrap()),
                Some("Here.")
            );
            assert_eq!(resident.next_event().await.unwrap()["result"], "Here.");
            resident.send_turn("Second utterance").await.unwrap();
            assert_eq!(resident.next_event().await.unwrap()["result"], "Again.");
        })
        .await
        .expect("the resident Claude process did not answer each input");
        drop(resident);
        let argv = std::fs::read_to_string(dir.join("args")).unwrap();
        let args: Vec<_> = argv.lines().collect();
        let value_after = |flag| args.windows(2).find(|pair| pair[0] == flag).unwrap()[1];
        assert_eq!(value_after("--model"), "synthetic-voice-model");
        assert_eq!(value_after("--effort"), "low");
        let settings: Value = serde_json::from_str(value_after("--settings")).unwrap();
        assert_eq!(settings["outputStyle"], "Concise");
        assert_eq!(
            std::fs::read_to_string(dir.join("launches"))
                .unwrap()
                .lines()
                .count(),
            1
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_turn_marks_its_spawn_init_and_result_and_its_transcript_size() {
        let dir =
            std::env::temp_dir().join(format!("claude-marks-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("out.jsonl"),
            concat!(
                r#"{"type": "system", "subtype": "init", "session_id": "s-marks"}"#,
                "\n",
                r#"{"type": "result", "subtype": "success", "is_error": false, "result": "Done.", "usage": {"input_tokens": 1, "output_tokens": 1}}"#,
                "\n"
            ),
        )
        .unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat out.jsonl\ncat >/dev/null\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        settings
            .env
            .insert("HOME".into(), dir.display().to_string());
        let thread = host.start_thread(&settings);
        // The session it resumes: its size goes with the turn's marks.
        let folder = dir.join(".claude/projects/acme");
        std::fs::create_dir_all(&folder).unwrap();
        std::fs::write(folder.join(format!("{thread}.jsonl")), "x".repeat(1234)).unwrap();
        let aid = format!("marks-{}", uuid::Uuid::new_v4().simple());
        crate::flight::track();
        crate::flight::phase("claimed", &aid);
        host.set_attempt(&aid);
        host.start_turn(&thread, "hello", None).unwrap();
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            if ev["kind"] == "status" && ev["state"] == "idle" {
                break;
            }
        }
        let t = crate::flight::timings(&aid).unwrap();
        let at = |name: &str| {
            t["phases"][name]
                .as_u64()
                .unwrap_or_else(|| panic!("{name}: {t}"))
        };
        assert!(at("claude_spawned") <= at("claude_init"), "{t}");
        assert!(at("claude_init") <= at("claude_result"), "{t}");
        assert_eq!(t["transcript_bytes"], 1234, "{t}");
        crate::flight::turn_end(&aid, "acme", "claude", "completed", true);
        std::fs::remove_dir_all(dir).unwrap();
    }

    const BG_STARTED: &str = r#"{"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "a1", "task_type": "local_agent", "description": "Build concept A"}]}"#;
    const BG_DONE: &str =
        r#"{"type": "system", "subtype": "background_tasks_changed", "tasks": []}"#;

    fn result_line(text: &str) -> String {
        format!(
            r#"{{"type": "result", "subtype": "success", "is_error": false, "result": "{text}", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}"#
        )
    }

    fn assistant_line(id: &str, text: &str) -> String {
        format!(
            r#"{{"type": "assistant", "message": {{"id": "{id}", "content": [{{"type": "text", "text": "{text}"}}]}}}}"#
        )
    }

    #[tokio::test]
    async fn a_follow_up_is_answered_while_background_work_runs() {
        let first = format!(
            "{BG_STARTED}\n{}\n{}\n",
            assistant_line("m1", "Three builders are working."),
            result_line("Three builders are working.")
        );
        let echo = r#"{"type": "user", "isReplay": true, "message": {"role": "user", "content": "Did you delegate this?"}}"#;
        let then = format!(
            "{echo}\n{}\n{}\n{BG_DONE}\n",
            assistant_line("m2", "No, I am building them myself."),
            result_line("No, I am building them myself.")
        );
        let (got, steered) = background_turn(&first, &then, "", true).await;
        assert_eq!(steered, Some(true), "{got:?}");
        let last = got
            .iter()
            .rev()
            .find(|e| e["kind"] == "message" && e["final"] == true)
            .unwrap();
        assert_eq!(last["text"], "No, I am building them myself.");
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
    }

    #[tokio::test]
    async fn the_turn_ends_when_its_background_work_does() {
        let first = format!("{BG_STARTED}\n{}\n", result_line("Started."));
        let (got, _) = background_turn(&first, "", &format!("{BG_DONE}\n"), false).await;
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
        // An ambient watcher alone does not hold it: Claude does not wait for one.
        let ambient = r#"{"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "w1", "task_type": "monitor_ws", "ambient": true}]}"#;
        let (got, _) = background_turn(
            &format!("{ambient}\n{}\n", result_line("Watching.")),
            "",
            "",
            false,
        )
        .await;
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
        // A turn with no background task ends at its `result`, as before.
        let (got, _) = background_turn(&format!("{}\n", result_line("Done.")), "", "", false).await;
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
    }

    /// Runs one turn, waiting at most `wait` on background shells, on a `claude` that starts a real shell writing
    /// to `tasks/s1.output` (its pid in `bg.pid`), writes `first`, then runs `rest` and never exits by itself. Returns
    /// the events, how long the turn took, and the shell's pid.
    async fn wait_turn(first: &str, rest: &str, wait: Duration) -> (Vec<Value>, Duration, i32) {
        wait_turn_as("acme", first, rest, wait).await
    }

    async fn wait_turn_as(
        bot: &str,
        first: &str,
        rest: &str,
        wait: Duration,
    ) -> (Vec<Value>, Duration, i32) {
        let dir =
            std::env::temp_dir().join(format!("claude-wait-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("tasks")).unwrap();
        std::fs::write(dir.join("first.jsonl"), first).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            &format!("#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\nsleep 30 > tasks/s1.output 2>&1 &\necho $! > bg.pid\ncat first.jsonl\n{rest}\nwhile :; do sleep 1 >/dev/null; done\n"),
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new(bot, vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            background_wait: Some(wait),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let started = Instant::now();
        host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        let took = started.elapsed();
        let pid: i32 = std::fs::read_to_string(dir.join("bg.pid"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
        (got, took, pid)
    }

    const SHELL_STARTED: &str = r#"{"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "s1", "task_type": "local_bash", "description": "Run the full suite"}]}"#;

    fn alive(pid: i32) -> bool {
        // SAFETY: signal 0 only checks the pid.
        unsafe { libc::kill(pid, 0) == 0 }
    }

    #[tokio::test]
    async fn an_answered_turn_waiting_only_on_its_shell_ends_and_the_shell_runs_on() {
        let first = format!(
            "{SHELL_STARTED}\n{}\n{}\n",
            assistant_line("m1", "Suite running; I'll wait for the notification."),
            result_line("Suite running; I'll wait for the notification.")
        );
        let (got, took, pid) = wait_turn(&first, "", Duration::from_millis(300)).await;
        let survived = alive(pid);
        // SAFETY: the shell this test's fake started.
        unsafe { libc::kill(pid, libc::SIGTERM) };
        #[cfg(target_os = "linux")]
        {
            // Its parent stayed for it and has its exit code.
            let kept = got
                .iter()
                .find(|e| e["kind"] == "background_kept")
                .expect("the kept shells");
            let status = std::path::PathBuf::from(kept["status_file"].as_str().unwrap());
            let deadline = Instant::now() + Duration::from_secs(5);
            while !crate::reap::statuses(&status).contains_key(&(pid as u32))
                && Instant::now() < deadline
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            assert_eq!(
                crate::reap::statuses(&status).get(&(pid as u32)),
                Some(&-libc::SIGTERM)
            );
            let _ = std::fs::remove_file(status);
        }
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "completed"),
            "{got:?}"
        );
        assert!(!got.iter().any(|e| e["kind"] == "turn_failed"), "{got:?}");
        assert!(took < Duration::from_secs(5), "{took:?}");
        let ended = got
            .iter()
            .find(|e| e["kind"] == "diagnostic" && e["background_wait"].is_object())
            .expect("a background-wait event");
        assert_eq!(ended["background_wait"]["commands"], 1);
        assert!(survived, "the shell was killed with the turn");
        assert_eq!(ended["background_wait"]["kept"], 1, "{ended}");
        assert_eq!(
            got.iter().find(|e| e["kind"] == "background_kept").unwrap()["kept"][0]["pid"],
            pid
        );
    }

    /// A turn that ends on its wait keeps the shell it waited on, and stops a job the bot left behind that is no
    /// background task of Claude's and has left Claude's tree (double-forked), which the wait's own stray stop misses.
    #[tokio::test]
    async fn a_turn_ended_on_its_wait_keeps_its_shell_and_stops_the_rest() {
        let stray_file = std::env::temp_dir().join(format!(
            "claude-wait-stray-{}.pid",
            uuid::Uuid::new_v4().simple()
        ));
        let rest = format!(
            "( sleep 900 </dev/null >/dev/null 2>&1 & echo $! > {} )",
            stray_file.display()
        );
        let first = format!(
            "{SHELL_STARTED}\n{}\n{}\n",
            assistant_line("m1", "Suite running."),
            result_line("Suite running.")
        );
        let (got, _, pid) = wait_turn(&first, &rest, Duration::from_millis(300)).await;
        let stray: i32 = std::fs::read_to_string(&stray_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let _ = std::fs::remove_file(&stray_file);
        let deadline = Instant::now() + Duration::from_secs(3);
        while alive(stray) && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let (shell_up, stray_up) = (alive(pid), alive(stray));
        // SAFETY: processes this test's fake started.
        unsafe {
            libc::kill(pid, libc::SIGKILL);
            libc::kill(stray, libc::SIGKILL);
        }
        assert!(shell_up, "the kept shell was stopped");
        assert!(!stray_up, "a job the turn left outlived it");
        let swept = got
            .iter()
            .find(|e| e["kind"] == "diagnostic" && e["leftover_processes"].is_object())
            .expect("the turn says what it stopped");
        assert!(
            swept["text"].as_str().unwrap().contains("sleep 900"),
            "{swept}"
        );
    }

    #[tokio::test]
    async fn a_stopped_turn_leaves_nothing_it_started_running() {
        let dir = std::env::temp_dir().join(format!(
            "claude-stop-group-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        // A tool command, and one that ignores SIGTERM (a server that traps it), left running while Claude works.
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) exit 0;; esac\nIFS= read -r line\necho $$ > group.pid\nsleep 900 </dev/null >/dev/null 2>&1 &\necho $! > tool.pid\nsh -c 'trap \"\" TERM; exec sleep 900' </dev/null >/dev/null 2>&1 &\necho $! > deaf.pid\nwhile :; do sleep 1 >/dev/null; done\n",
        );
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let read = |name: &str| {
            std::fs::read_to_string(dir.join(name))
                .ok()
                .and_then(|s| s.trim().parse::<i32>().ok())
        };
        let deadline = Instant::now() + Duration::from_secs(10);
        while read("deaf.pid").is_none() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let (group, tool, deaf) = (
            read("group.pid").unwrap(),
            read("tool.pid").unwrap(),
            read("deaf.pid").unwrap(),
        );
        // SAFETY: getpgid only reads.
        assert_eq!(
            unsafe { libc::getpgid(tool) },
            group,
            "the tool runs in Claude's own group"
        );
        host.stop().await;
        let gone = || {
            // SAFETY: signal 0 only checks whether any process of the group is left.
            unsafe {
                libc::kill(-group, 0) == -1
                    && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
            }
        };
        let deadline = Instant::now() + Duration::from_secs(3);
        while !gone() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let (tool_alive, deaf_alive, group_gone) = (alive(tool), alive(deaf), gone());
        // SAFETY: processes this test's fake started.
        unsafe {
            libc::kill(tool, libc::SIGKILL);
            libc::kill(deaf, libc::SIGKILL);
        }
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(!tool_alive, "the turn's tool command outlived the stop");
        assert!(!deaf_alive, "a process ignoring SIGTERM outlived the stop");
        assert!(
            group_gone,
            "something of the turn's group outlived the stop"
        );
    }

    /// A turn that ends on its own (the answer is in, stdin closes, Claude exits) leaves none of what it started
    /// running: a background job, one that double-forked away, and on Linux one that left the session (`setsid`).
    /// Nothing is stopped while the turn still runs, and a process of no turn of this one's is never stopped.
    #[tokio::test]
    async fn an_ended_turn_leaves_nothing_it_started_running_and_a_running_one_keeps_it() {
        let dir = std::env::temp_dir().join(format!(
            "claude-leftovers-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("first.jsonl"),
            format!(
                "{}\n{}\n",
                assistant_line("m1", "Done."),
                result_line("Done.")
            ),
        )
        .unwrap();
        let setsid = if cfg!(target_os = "linux") {
            "setsid sh -c 'echo $$ > detached.pid; exec sleep 900' </dev/null >/dev/null 2>&1 &\n"
        } else {
            "echo 0 > detached.pid\n"
        };
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            &format!(
                "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\n\
                 sh -c 'while :; do sleep 1; done' </dev/null >/dev/null 2>&1 &\necho $! > job.pid\n\
                 ( sleep 900 </dev/null >/dev/null 2>&1 & echo $! > forked.pid )\n{setsid}\
                 while [ ! -e go ]; do sleep 0.05; done\ncat first.jsonl\ncat >/dev/null\n"
            ),
        );
        let mut bystander = std::process::Command::new("sleep")
            .arg("900")
            .spawn()
            .unwrap();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            // As on a cloud machine: on Linux, Claude runs under its reaping parent.
            background_wait: Some(Duration::from_secs(60)),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let read = |name: &str| {
            std::fs::read_to_string(dir.join(name))
                .ok()
                .and_then(|s| s.trim().parse::<i32>().ok())
        };
        let deadline = Instant::now() + Duration::from_secs(10);
        while ["job.pid", "forked.pid", "detached.pid"]
            .iter()
            .any(|n| read(n).is_none())
            && Instant::now() < deadline
        {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let (job, forked, detached) = (
            read("job.pid").unwrap(),
            read("forked.pid").unwrap(),
            read("detached.pid").unwrap(),
        );
        let running = [job, forked, detached]
            .iter()
            .filter(|&&p| p > 0)
            .all(|&p| alive(p));
        std::fs::write(dir.join("go"), "").unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        let deadline = Instant::now() + Duration::from_secs(3);
        let left = || -> Vec<i32> {
            [job, forked, detached]
                .into_iter()
                .filter(|&p| p > 0 && alive(p))
                .collect()
        };
        while !left().is_empty() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let left = left();
        let bystander_up = alive(bystander.id() as i32);
        let _ = bystander.kill();
        let _ = bystander.wait();
        for pid in [job, forked, detached].into_iter().filter(|&p| p > 0) {
            // SAFETY: processes this test's fake started.
            unsafe { libc::kill(pid, libc::SIGKILL) };
        }
        host.stop().await;
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(running, "a process was stopped while its turn still ran");
        assert!(left.is_empty(), "outlived the turn: {left:?} of {got:?}");
        assert!(bystander_up, "a process of no turn was stopped");
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "completed"),
            "{got:?}"
        );
        let swept = got
            .iter()
            .find(|e| e["kind"] == "diagnostic" && e["leftover_processes"].is_object())
            .expect("the turn says what it stopped");
        let least = if cfg!(target_os = "linux") { 3 } else { 2 };
        assert!(
            swept["leftover_processes"]["count"].as_u64().unwrap() >= least,
            "{swept}"
        );
        assert!(
            swept["text"].as_str().unwrap().contains("sleep 900"),
            "{swept}"
        );
    }

    type Hook = Arc<dyn Fn(&ClaudeHost) + Send + Sync>;

    /// Per bot, what a test runs in `end_waiting` once it has decided to end the turn and before it looks for shells.
    fn hooks() -> &'static Mutex<HashMap<String, Hook>> {
        static H: OnceLock<Mutex<HashMap<String, Hook>>> = OnceLock::new();
        H.get_or_init(Default::default)
    }

    pub(super) fn before_discovery(host: &ClaudeHost) {
        let hook = hooks().lock().unwrap().get(&host.0.bot).cloned();
        if let Some(hook) = hook {
            hook(host);
        }
    }

    type Found = Arc<dyn Fn(&[u32]) + Send + Sync>;

    /// Per bot, what a test runs in `end_waiting` once the shells to keep are found and before Claude is killed.
    fn found_hooks() -> &'static Mutex<HashMap<String, Found>> {
        static H: OnceLock<Mutex<HashMap<String, Found>>> = OnceLock::new();
        H.get_or_init(Default::default)
    }

    pub(super) fn after_discovery(host: &ClaudeHost, kept: &[u32]) {
        let hook = found_hooks().lock().unwrap().get(&host.0.bot).cloned();
        if let Some(hook) = hook {
            hook(kept);
        }
    }

    /// A shell that ends after it was found and before Claude is killed: Claude must not take its exit code along.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn a_shell_that_ends_just_before_claude_is_killed_keeps_its_exit_code() {
        let first = format!("{SHELL_STARTED}\n{}\n", result_line("Suite running."));
        found_hooks().lock().unwrap().insert(
            "acme-late".into(),
            Arc::new(|kept: &[u32]| {
                for pid in kept {
                    // SAFETY: the shell this test's fake started.
                    unsafe { libc::kill(*pid as i32, libc::SIGTERM) };
                    // As long as a Claude that runs takes to reap it, and longer.
                    let until = Instant::now() + Duration::from_secs(3);
                    while alive(*pid as i32) && Instant::now() < until {
                        std::thread::sleep(Duration::from_millis(20));
                    }
                }
            }),
        );
        let (got, _, pid) = wait_turn_as("acme-late", &first, "", Duration::from_millis(300)).await;
        found_hooks().lock().unwrap().remove("acme-late");
        let kept = got
            .iter()
            .find(|e| e["kind"] == "background_kept")
            .expect("the kept shells");
        assert_eq!(kept["kept"][0]["pid"], pid);
        let status = std::path::PathBuf::from(kept["status_file"].as_str().unwrap());
        let deadline = Instant::now() + Duration::from_secs(5);
        while !crate::reap::statuses(&status).contains_key(&(pid as u32))
            && Instant::now() < deadline
        {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let codes = crate::reap::statuses(&status);
        let _ = std::fs::remove_file(status);
        assert_eq!(codes.get(&(pid as u32)), Some(&-libc::SIGTERM));
    }

    /// A turn's reader ended while its wait still looks for the shells to keep has none on record, so what the turn
    /// started is stopped as any other cut-short turn's is, not left running with nothing watching it.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn a_turn_cut_short_while_its_wait_looks_for_shells_leaves_nothing_running() {
        let dir =
            std::env::temp_dir().join(format!("claude-cut-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let first = format!("{SHELL_STARTED}\n{}\n", result_line("Suite running."));
        std::fs::write(dir.join("first.jsonl"), first).unwrap();
        let path = dir.join("claude");
        // Out of Claude's group and session, as Claude Code starts a command: only the sweep finds it.
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\nsetsid sh -c 'echo $$ > shell.pid; exec sleep 900' </dev/null >/dev/null 2>&1 &\nwhile [ ! -s shell.pid ]; do sleep 0.05; done\ncat first.jsonl\nwhile :; do sleep 1 >/dev/null; done\n",
        );
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme-cut", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            background_wait: Some(Duration::from_millis(100)),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let (looking, mut looks) = mpsc::unbounded_channel();
        let (go, wait) = std::sync::mpsc::channel::<()>();
        let wait = Mutex::new(wait);
        hooks().lock().unwrap().insert(
            "acme-cut".into(),
            Arc::new(move |_: &ClaudeHost| {
                let _ = looking.send(());
                let _ = wait.lock().unwrap().recv_timeout(Duration::from_secs(20));
            }),
        );
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        tokio::time::timeout(Duration::from_secs(10), looks.recv())
            .await
            .expect("the wait never ended the turn");
        let shell: i32 = std::fs::read_to_string(dir.join("shell.pid"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let reader = host.inner().reader.take().unwrap();
        host.end_reader(reader, Duration::ZERO).await;
        let deadline = Instant::now() + Duration::from_secs(3);
        while alive(shell) && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let left = alive(shell);
        let _ = go.send(());
        hooks().lock().unwrap().remove("acme-cut");
        // SAFETY: the shell this test's fake started.
        unsafe { libc::kill(shell, libc::SIGKILL) };
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(!left, "the turn's shell outlived it, with no record of it");
    }

    #[tokio::test]
    async fn a_follow_up_sent_while_the_wait_ends_is_refused_for_the_next_turn_not_lost() {
        let refused = Arc::new(Mutex::new(None));
        let seen = refused.clone();
        hooks().lock().unwrap().insert(
            "acme-steer".into(),
            Arc::new(move |host: &ClaudeHost| {
                let (thread, turn) = host.inner().turn.clone().unwrap();
                let sent = host.steer(&thread, &turn, "Also check the docs.");
                *seen.lock().unwrap() = Some(matches!(sent, Err(HostError::SteerRefused(_))));
            }),
        );
        let first = format!("{SHELL_STARTED}\n{}\n", result_line("Suite running."));
        let (got, _, shell) =
            wait_turn_as("acme-steer", &first, "", Duration::from_millis(300)).await;
        hooks().lock().unwrap().remove("acme-steer");
        // SAFETY: the shell this test's fake started.
        unsafe { libc::kill(shell, libc::SIGKILL) };
        // Refused, so the runner carries it to the next turn instead of acknowledging it into this one.
        assert_eq!(*refused.lock().unwrap(), Some(true), "{got:?}");
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "completed"),
            "{got:?}"
        );
    }

    #[tokio::test]
    async fn a_turn_still_working_or_running_a_subagent_waits_as_before() {
        // Model output keeps coming past the wait: the turn stays open until the shell ends.
        let first = format!("{SHELL_STARTED}\n{}\n", result_line("Started."));
        let delta = r#"{"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "."}}}"#;
        let rest = format!("for i in 1 2 3 4 5 6 7 8; do echo '{delta}'; sleep 0.1; done\necho '{BG_DONE}'\nexit 0");
        let (got, took, pid) = wait_turn(&first, &rest, Duration::from_millis(300)).await;
        unsafe { libc::kill(pid, libc::SIGKILL) };
        assert!(
            !got.iter().any(|e| e["background_wait"].is_object()),
            "{got:?}"
        );
        assert!(took >= Duration::from_millis(800), "{took:?}");
        // A subagent is model work: the turn waits for it however long it takes.
        let agent = format!("{BG_STARTED}\n{}\n", result_line("Started."));
        let (got, took, pid) = wait_turn(
            &agent,
            &format!("sleep 1\necho '{BG_DONE}'\nexit 0"),
            Duration::from_millis(300),
        )
        .await;
        unsafe { libc::kill(pid, libc::SIGKILL) };
        assert!(
            !got.iter().any(|e| e["background_wait"].is_object()),
            "{got:?}"
        );
        assert!(took >= Duration::from_secs(1), "{took:?}");
    }

    #[test]
    fn only_a_bare_ci_watch_is_one() {
        assert_eq!(
            ci_watch("gh pr checks 958 --watch --interval 30"),
            Some(json!({"pr": 958}))
        );
        assert_eq!(
            ci_watch("cd /w && gh pr checks --watch 958"),
            Some(json!({"pr": 958}))
        );
        assert_eq!(
            ci_watch("gh run watch 39278780247 --exit-status"),
            Some(json!({"run": 39278780247_u64}))
        );
        assert_eq!(ci_watch("gh pr checks 958"), None);
        assert_eq!(
            ci_watch("gh pr checks 958 --watch && gh pr merge 958 --squash"),
            None
        );
        assert_eq!(ci_watch("python3 -m pytest -q"), None);
    }

    /// One turn on a `claude` that writes `first` and exits 1 the first time it runs, and `then` the next time.
    async fn error_first_turn(
        first: &str,
        then: &str,
        resumed: bool,
        require_existing_session: bool,
    ) -> Vec<Value> {
        error_first_turn_with(first, then, resumed, require_existing_session, false).await
    }

    /// `error_first_turn`; with `linger`, the first run closes its output after `first` and stays up until stopped.
    async fn error_first_turn_with(
        first: &str,
        then: &str,
        resumed: bool,
        require_existing_session: bool,
        linger: bool,
    ) -> Vec<Value> {
        let dir =
            std::env::temp_dir().join(format!("claude-err-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        if linger {
            std::fs::write(dir.join("linger"), "").unwrap();
        }
        std::fs::write(dir.join("first.jsonl"), first).unwrap();
        std::fs::write(dir.join("then.jsonl"), then).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\nif [ -f ran ]; then cat then.jsonl; cat >/dev/null; exit 0; fi\ntouch ran\ncat first.jsonl\nif [ -f linger ]; then exec 1>&-; while :; do sleep 0.1; done; fi\nexit 1\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.require_existing_session = require_existing_session;
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = if resumed {
            host.resume_thread(&uuid::Uuid::new_v4().to_string(), &settings)
        } else {
            host.start_thread(&settings)
        };
        host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        std::fs::remove_dir_all(dir).unwrap();
        got
    }

    #[tokio::test]
    async fn a_zero_turn_error_before_the_prompt_is_still_the_turns_outcome() {
        // A resumed session that is not on this computer: restarted once as a new session, as before.
        let missing = r#"{"type": "result", "subtype": "error_during_execution", "is_error": true, "num_turns": 0, "errors": ["No conversation found with session ID: 5b1"], "usage": {"input_tokens": 0, "output_tokens": 0}}"#;
        let got = error_first_turn(
            &format!("{missing}\n"),
            &format!(
                "{}\n{}\n",
                assistant_line("m1", "Recovered."),
                result_line("Recovered.")
            ),
            true,
            false,
        )
        .await;
        assert!(
            got.iter()
                .any(|e| e["kind"] == "diagnostic" && e["text"] == RESTORING),
            "{got:?}"
        );
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
        // Any other error before the prompt, on a fresh session too, fails the turn with its own text.
        let refused = r#"{"type": "result", "subtype": "success", "is_error": true, "num_turns": 0, "result": "Invalid API key · Please run /login", "usage": {"input_tokens": 0, "output_tokens": 0}}"#;
        let got = error_first_turn(&format!("{refused}\n"), "", false, false).await;
        let failed = got
            .iter()
            .find(|e| e["kind"] == "turn_failed")
            .expect("a failed turn");
        assert!(
            text_of(&failed["error"]).contains("Invalid API key"),
            "{failed}"
        );
    }

    #[tokio::test]
    async fn a_missing_session_answer_from_a_claude_stopped_after_its_output_closed_still_restarts()
    {
        // The error result, then Claude stays up past CLOSE_WAIT and dies of the host's stop: still an error exit.
        let missing = r#"{"type": "result", "subtype": "error_during_execution", "is_error": true, "num_turns": 0, "errors": ["No conversation found with session ID: 5b1"], "usage": {"input_tokens": 0, "output_tokens": 0}}"#;
        let got = error_first_turn_with(
            &format!("{missing}\n"),
            &format!(
                "{}\n{}\n",
                assistant_line("m1", "Recovered."),
                result_line("Recovered.")
            ),
            true,
            false,
            true,
        )
        .await;
        assert!(
            got.iter()
                .any(|e| e["kind"] == "diagnostic" && e["text"] == RESTORING),
            "{got:?}"
        );
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
    }

    #[tokio::test]
    async fn a_capacity_continuation_with_a_missing_claude_session_never_restarts() {
        let missing = r#"{"type":"result","is_error":true,"num_turns":0,"errors":["No conversation found with session ID: 5b1"]}"#;
        let then = format!(
            "{}\n{}\n",
            assistant_line("m1", "Repeated work."),
            result_line("Repeated work.")
        );
        let got = error_first_turn(&format!("{missing}\n"), &then, true, true).await;
        assert!(
            got.iter().any(|e| e["kind"] == "turn_failed"
                && text_of(&e["error"]).contains("No conversation found")),
            "{got:?}"
        );
        assert!(
            !got.iter().any(|e| e["kind"] == "turn_completed"
                || (e["kind"] == "diagnostic" && e["text"] == RESTORING)),
            "{got:?}"
        );
    }

    #[tokio::test]
    async fn a_missing_session_restores_with_its_follow_ups_in_order() {
        // Oct 23: a follow-up went in before Claude answered "No conversation found"; the turn failed outright.
        let missing = r#"{"type": "result", "subtype": "error_during_execution", "is_error": true, "num_turns": 0, "errors": ["No conversation found with session ID: 5b1"], "usage": {"input_tokens": 0, "output_tokens": 0}}"#;
        let replay = |text: &str| {
            format!(
                r#"{{"type": "user", "isReplay": true, "message": {{"role": "user", "content": "{text}"}}}}"#
            )
        };
        let then = format!(
            "{}\n{}\n{}\n{}\n{}\n",
            replay("hello"),
            replay("Also the QA result."),
            replay("Then this."),
            assistant_line("m1", "All read."),
            result_line("All read.")
        );
        let dir =
            std::env::temp_dir().join(format!("claude-missing-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("first.jsonl"), format!("{missing}\n")).unwrap();
        std::fs::write(dir.join("then.jsonl"), then).unwrap();
        let path = dir.join("claude");
        // The first process answers only after the follow-up is on its stdin; the second records the three lines it reads.
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\nIFS= read -r steer\nif [ -f ran ]; then IFS= read -r later; printf '%s\\n%s\\n%s\\n' \"$line\" \"$steer\" \"$later\" > read.jsonl; cat then.jsonl; cat >/dev/null; exit 0; fi\ntouch ran\ncat first.jsonl\nif [ -f linger ]; then exec 1>&-; while :; do sleep 0.1; done; fi\nexit 1\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        // A steer the moment each pipe is published: the first into the missing session, the second into the
        // restored one, where it must land after the carried follow-up.
        let steered = Arc::new(Mutex::new(vec![]));
        let record = steered.clone();
        host.inner().pipe_opened = Some(Arc::new(move |h: &ClaudeHost| {
            let (thread, turn) = h.inner().turn.clone().unwrap();
            let mut record = record.lock().unwrap();
            let text = ["Also the QA result.", "Then this."][record.len().min(1)];
            record.push(h.steer(&thread, &turn, text).is_ok());
        }));
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.resume_thread(&uuid::Uuid::new_v4().to_string(), &settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        let read = std::fs::read_to_string(dir.join("read.jsonl")).unwrap_or_default();
        std::fs::remove_dir_all(dir).unwrap();
        assert_eq!(*steered.lock().unwrap(), [true, true]);
        assert!(
            got.iter()
                .any(|e| e["kind"] == "diagnostic" && e["text"] == RESTORING),
            "{got:?}"
        );
        assert!(!got.iter().any(|e| e["kind"] == "turn_failed"), "{got:?}");
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
        // The restored session read the prompt, the carried follow-up, then the newer one.
        let lines: Vec<Value> = read
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        let texts: Vec<&Value> = lines
            .iter()
            .map(|l| &l["message"]["content"][0]["text"])
            .collect();
        assert_eq!(
            texts,
            [
                &json!("hello"),
                &json!("Also the QA result."),
                &json!("Then this.")
            ],
            "{read}"
        );
    }

    #[tokio::test]
    async fn a_resumed_sessions_empty_result_before_the_prompt_is_not_the_answer() {
        // Real Claude 2.1.303 on resuming a session whose process was killed with a background shell running.
        let notice = r#"{"type": "system", "subtype": "task_notification", "task_id": "b1", "status": "stopped", "output_file": "", "summary": "Background shell command didn't finish before the previous session ended"}"#;
        let empty = r#"{"type": "result", "subtype": "success", "is_error": false, "num_turns": 0, "result": "", "usage": {"input_tokens": 0, "output_tokens": 0}}"#;
        let prompt = r#"{"type": "user", "isReplay": true, "message": {"role": "user", "content": "hello"}}"#;
        let first = format!(
            "{notice}\n{empty}\n{prompt}\n{}\n",
            assistant_line("m1", "Checking.")
        );
        let echo = r#"{"type": "user", "isReplay": true, "message": {"role": "user", "content": "Also the docs."}}"#;
        let then = format!(
            "{echo}\n{}\n{}\n",
            assistant_line("m2", "Docs too."),
            result_line("Docs too.")
        );
        let dir =
            std::env::temp_dir().join(format!("claude-resume-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("first.jsonl"), first).unwrap();
        std::fs::write(dir.join("then.jsonl"), then).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat first.jsonl\nIFS= read -r steer && cat then.jsonl\ncat >/dev/null\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let turn = host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        let mut steered = None;
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            if steered.is_none() && ev["kind"] == "message" && ev["text"] == "Checking." {
                // The model is mid-turn: a follow-up goes in, as in any turn.
                steered = Some(host.steer(&thread, &turn, "Also the docs.").is_ok());
            }
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        std::fs::remove_dir_all(dir).unwrap();
        assert_eq!(steered, Some(true), "{got:?}");
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
        let last = got
            .iter()
            .rev()
            .find(|e| e["kind"] == "message" && e["final"] == true)
            .unwrap();
        assert_eq!(last["text"], "Docs too.");
    }

    /// One turn mid-way through which a test command runs, a subagent runs in the foreground with one of its own,
    /// and one subagent already runs in the background; a steer goes in then. Claude echoes it, writes `after`, then
    /// answers. Its events, every line the runner wrote after the prompt (up to and with the steer), and whether the
    /// steer was taken.
    async fn steered_turn(after: &[String]) -> (Vec<Value>, Vec<Value>, Option<bool>) {
        let calls = r#"{"type": "assistant", "message": {"id": "m0", "content": [{"type": "tool_use", "id": "bash-1", "name": "Bash", "input": {"command": "cargo test"}}, {"type": "tool_use", "id": "agent-1", "name": "Agent", "input": {"prompt": "read"}}, {"type": "tool_use", "id": "agent-3", "name": "Agent", "input": {"prompt": "watch", "run_in_background": true}}]}}"#;
        let nested = r#"{"type": "assistant", "parent_tool_use_id": "agent-1", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "agent-2", "name": "Agent", "input": {"prompt": "deeper"}}]}}"#;
        let prompt = r#"{"type": "user", "isReplay": true, "message": {"role": "user", "content": "hello"}}"#;
        let first = format!(
            "{prompt}\n{calls}\n{nested}\n{}\n",
            assistant_line("m2", "Checking.")
        );
        let echo = r#"{"type": "user", "isReplay": true, "message": {"role": "user", "content": "Also the docs."}}"#;
        let mut then = vec![echo.to_string()];
        then.extend(after.iter().cloned());
        then.push(assistant_line("m3", "Docs too."));
        then.push(result_line("Docs too."));
        let dir =
            std::env::temp_dir().join(format!("claude-steer-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("first.jsonl"), first).unwrap();
        std::fs::write(dir.join("then.jsonl"), then.join("\n") + "\n").unwrap();
        let path = dir.join("claude");
        // Every line after the prompt goes to `calls`, up to and with the steer.
        crate::util::write_script(
            &path,
            "#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\nIFS= read -r line\ncat first.jsonl\nwhile IFS= read -r l; do printf '%s\\n' \"$l\" >> calls; case \"$l\" in *'\"type\": \"user\"'*) break;; esac; done\ncat then.jsonl\ncat >/dev/null\n",
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let turn = host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        let mut steered = None;
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            if steered.is_none() && ev["kind"] == "message" && ev["text"] == "Checking." {
                steered = Some(host.steer(&thread, &turn, "Also the docs.").is_ok());
            }
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        // Read only after the turn's end, which the fake gives after logging the steer.
        let written: Vec<Value> = std::fs::read_to_string(dir.join("calls"))
            .unwrap_or_default()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        std::fs::remove_dir_all(dir).unwrap();
        (got, written, steered)
    }

    #[tokio::test]
    async fn a_steer_waits_for_the_running_command_and_moves_a_running_subagent_to_the_background()
    {
        let (got, written, steered) = steered_turn(&[]).await;
        assert_eq!(steered, Some(true), "{got:?}");
        // The foreground subagent the bot started is asked to move to the background, so the steer need not wait
        // for it; the test command, the nested subagent and the one already in the background are left alone.
        let moves: Vec<&Value> = written
            .iter()
            .filter(|m| m["type"] == "control_request")
            .map(|m| &m["request"])
            .collect();
        assert_eq!(
            moves,
            [&json!({"subtype": "background_tasks", "tool_use_id": "agent-1"})],
            "{written:?}"
        );
        // The steer itself goes last, as "next": Claude reads it once the running calls end and keeps their output.
        // "now" would cancel the test command and report it to the model as the user refusing it.
        let steer = written.last().unwrap();
        assert_eq!(steer["type"], "user", "{written:?}");
        assert_eq!(steer["priority"], "next", "{written:?}");
        assert_eq!(steer["message"]["content"][0]["text"], "Also the docs.");
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
    }

    #[tokio::test]
    async fn a_subagent_a_steer_moved_runs_on_until_it_ends_and_keeps_its_failure() {
        // As Claude Code reports a foreground subagent it moved: a `task_updated` and the call's launch result, in
        // either order, then the subagent's own end.
        let started = r#"{"type": "system", "subtype": "task_started", "task_id": "t-a1", "tool_use_id": "agent-1", "is_backgrounded": false}"#;
        let updated = r#"{"type": "system", "subtype": "task_updated", "task_id": "t-a1", "patch": {"is_backgrounded": true}}"#;
        let launched = r#"{"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "agent-1", "content": "Async agent launched successfully."}]}, "tool_use_result": {"status": "async_launched", "agentId": "a1", "description": "read", "prompt": "read"}}"#;
        // A Claude that gives no structured result: the update alone says the call was moved.
        let plain = r#"{"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "agent-1", "content": "Async agent launched successfully."}]}}"#;
        let failed = r#"{"type": "system", "subtype": "task_notification", "task_id": "t-a1", "tool_use_id": "agent-1", "status": "failed", "summary": "The subagent hit an error."}"#;
        // The call's id is optional on a notification: the task's id finds the call.
        let failed_by_task = r#"{"type": "system", "subtype": "task_notification", "task_id": "t-a1", "status": "failed", "summary": "The subagent hit an error."}"#;
        for (name, order, end) in [
            ("update first", [updated, launched], failed),
            ("launch result first", [launched, updated], failed),
            (
                "update, then a plain launch result",
                [updated, plain],
                failed,
            ),
            (
                "an end naming only the task",
                [launched, updated],
                failed_by_task,
            ),
        ] {
            let after: Vec<String> = [started, order[0], order[1], end]
                .iter()
                .map(|l| l.to_string())
                .collect();
            let (got, _, steered) = steered_turn(&after).await;
            assert_eq!(steered, Some(true), "{name}: {got:?}");
            let agent: Vec<(&str, bool)> = got
                .iter()
                .filter(|e| e["kind"] == "tool" && e["item_id"] == "agent-1")
                .map(|e| (e["status"].as_str().unwrap(), e["background"] == true))
                .collect();
            // Moved, not done: it ends once, failed, with its subagent saying so.
            assert_eq!(
                agent,
                [("started", false), ("backgrounded", true), ("failed", true)],
                "{name}: {got:?}"
            );
            let end = got
                .iter()
                .find(|e| {
                    e["kind"] == "tool" && e["item_id"] == "agent-1" && e["status"] == "failed"
                })
                .unwrap();
            assert_eq!(end["subagent"]["status"], "failed", "{name}");
            assert!(
                got.iter()
                    .any(|e| e["kind"] == "diagnostic" && e["failed_tool"]["item_id"] == "agent-1"),
                "{name}: the failure's diagnostic: {got:?}"
            );
        }
    }

    #[tokio::test]
    async fn each_model_request_is_counted_once_with_its_final_output() {
        // A request's usage so far rides on message_start and every content block's line; its message_delta has the
        // final output. A subagent streams its own request meanwhile, under its parent tool call.
        let long = r#""usage": {"input_tokens": 2, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 120000, "output_tokens": 16}"#;
        let start = format!(
            r#"{{"type": "stream_event", "event": {{"type": "message_start", "message": {{"id": "m1", {long}}}}}}}"#
        );
        let think = format!(
            r#"{{"type": "assistant", "message": {{"id": "m1", "content": [{{"type": "thinking", "thinking": ""}}], {long}}}}}"#
        );
        let tool = format!(
            r#"{{"type": "assistant", "message": {{"id": "m1", "content": [{{"type": "tool_use", "id": "t1", "name": "Task", "input": {{}}}}], {long}}}}}"#
        );
        let sub_start = r#"{"type": "stream_event", "parent_tool_use_id": "t1", "event": {"type": "message_start", "message": {"id": "m2", "usage": {"input_tokens": 900, "output_tokens": 1}}}}"#;
        let delta = r#"{"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 78}}}"#;
        let sub_delta = r#"{"type": "stream_event", "parent_tool_use_id": "t1", "event": {"type": "message_delta", "usage": {"output_tokens": 5}}}"#;
        let result = r#"{"type": "result", "subtype": "success", "is_error": false, "result": "Done.", "usage": {"input_tokens": 902, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 120000, "output_tokens": 83}}"#;
        let lines = [
            start.as_str(),
            &think,
            sub_start,
            &tool,
            delta,
            sub_delta,
            result,
        ]
        .join("\n")
            + "\n";
        let (got, _) = background_turn(&lines, "", "", false).await;
        let tokens = got.iter().find(|e| e["kind"] == "tokens").unwrap();
        assert_eq!(
            tokens["usage"]["requests"],
            json!([[3002, 120000, 78, 1], [900, 0, 5, 0]]),
            "{got:?}"
        );
        // Together they are the whole run, so the server prices every token at its request's own rate.
        assert_eq!(
            (
                &tokens["usage"]["input"],
                &tokens["usage"]["cached"],
                &tokens["usage"]["output"]
            ),
            (&json!(123902), &json!(120000), &json!(83))
        );
        // Cache writes are counted apart (they cost more than input): the input above includes them.
        assert_eq!(tokens["usage"]["cache_write"], json!(3000), "{got:?}");
        // A result without `cache_creation` says nothing of their TTL: the server guesses it.
        assert!(tokens["usage"].get("cache_write_1h").is_none(), "{got:?}");
    }

    #[tokio::test]
    async fn one_hour_cache_writes_are_reported_from_the_results_split() {
        let result = r#"{"type": "result", "subtype": "success", "is_error": false, "result": "Done.", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 500, "output_tokens": 7, "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 3000}}}"#;
        let (got, _) = background_turn(&format!("{result}\n"), "", "", false).await;
        let tokens = got.iter().find(|e| e["kind"] == "tokens").unwrap();
        assert_eq!(
            (
                &tokens["usage"]["cache_write"],
                &tokens["usage"]["cache_write_1h"]
            ),
            (&json!(3000), &json!(3000)),
            "{got:?}"
        );
    }

    #[tokio::test]
    async fn a_steer_after_a_limit_notice_waits_for_the_next_turn() {
        let notice = r#"{"type": "assistant", "message": {"id": "m", "model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your session limit · resets 12:40am (UTC)"}]}, "error": "rate_limit"}"#;
        let (got, steered) = limit_turn(&format!("{notice}\n"), "", true).await;
        assert_eq!(steered, Some(false));
        let failed = got.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["limit"], true);
    }

    #[tokio::test]
    async fn a_limit_paid_by_overage_keeps_the_turn_running() {
        let overage = r#"{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "isUsingOverage": true, "rateLimitType": "five_hour", "resetsAt": 1760488800}}"#;
        let result = r#"{"type": "result", "subtype": "success", "is_error": false, "result": "done", "usage": {"input_tokens": 1, "output_tokens": 1}}"#;
        let (got, _) = limit_turn(&format!("{overage}\n"), &format!("{result}\n"), false).await;
        assert!(got.iter().any(|e| e["kind"] == "turn_completed"), "{got:?}");
        assert!(!got.iter().any(|e| e["kind"] == "turn_failed"), "{got:?}");
    }

    #[tokio::test]
    async fn a_gateway_429_fails_the_turn_as_a_limit_until_its_reset() {
        // An API-key session gets no rate_limit_info: the gateway's cooldown in the result is the only reset.
        let result = r#"{"type": "result", "subtype": "success", "is_error": true, "terminal_reason": "api_error", "api_error_status": 429, "result": "API Error: Request rejected (429) · All credentials for model claude-opus-4-5 are cooling down (reset after 1h30m)"}"#;
        let before = crate::util::epoch_s();
        let (got, _) = limit_turn(&format!("{result}\n"), "", false).await;
        let failed = got.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(
            (&failed["limit"], &failed["class"], &failed["retryable"]),
            (&json!(true), &json!("usage_limit"), &json!(true)),
            "{failed}"
        );
        let at = crate::util::parse_iso(failed["resets_at"].as_str().unwrap());
        assert!(
            at >= (before + 5400.0).floor() && at <= crate::util::epoch_s() + 5400.0,
            "{failed}"
        );
    }

    #[tokio::test]
    async fn an_authentication_failed_turn_is_a_sign_in_to_renew_not_a_retry() {
        // Claude's own field says the sign-in failed; its words match none of the text rules.
        let said = r#"{"type": "assistant", "message": {"id": "m", "model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": "Your Claude session could not be verified."}]}, "parent_tool_use_id": null, "error": "authentication_failed"}"#;
        let result = r#"{"type": "result", "subtype": "success", "is_error": true, "result": "Your Claude session could not be verified."}"#;
        let (got, _) = limit_turn(&format!("{said}\n{result}\n"), "", false).await;
        let failed = got.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(
            (
                &failed["auth_rejected"],
                &failed["class"],
                &failed["auth_retry"],
                &failed["limit"]
            ),
            (
                &json!(true),
                &json!("permission_error"),
                &json!(false),
                &json!(false)
            ),
            "{failed}"
        );
    }

    #[tokio::test]
    async fn a_request_too_large_is_not_retried_or_taken_for_a_limit() {
        let result = r#"{"type": "result", "subtype": "success", "is_error": true, "terminal_reason": "api_error", "api_error_status": 413, "result": "API Error: 413 Request Entity Too Large (rate_limit_error)"}"#;
        let (got, _) = limit_turn(&format!("{result}\n"), "", false).await;
        let failed = got.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(
            (
                &failed["class"],
                &failed["retryable"],
                &failed["limit"],
                &failed["auth_retry"]
            ),
            (
                &json!("validation_error"),
                &json!(false),
                &json!(false),
                &json!(false)
            ),
            "{failed}"
        );
    }

    #[tokio::test]
    async fn a_reply_the_limit_blocked_marks_the_limit_and_its_reset_with_no_rate_limit_event() {
        // Claude Code does not repeat an unchanged `rate_limit_event`; each reply the limit blocks carries it instead.
        let blocked = r#"{"type": "assistant", "message": {"id": "m", "model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": "API Error: Request rejected (429)"}]}, "parent_tool_use_id": null, "error": "rate_limit", "api_error": "usage_limit_reached", "api_error_params": {"rate_limit_info": {"status": "rejected", "rateLimitType": "seven_day", "resetsAt": 4102444800, "overageStatus": "rejected", "isUsingOverage": false}}}"#;
        let (got, _) = limit_turn(&format!("{blocked}\n"), "", false).await;
        let failed = got.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["code"], "api_error_429", "{got:?}");
        assert_eq!(failed["limit"], true, "{got:?}");
        let window = got.iter().find(|e| e["kind"] == "rate_limits").unwrap();
        assert_eq!(
            (
                &window["status"],
                &window["window_minutes"],
                &window["resets_at"]
            ),
            (
                &json!("rejected"),
                &json!(10080),
                &json!("2100-01-01T00:00:00+00:00")
            ),
            "{got:?}"
        );
    }

    #[test]
    fn a_rejection_extra_usage_pays_for_is_no_limit() {
        let rejected = json!({"status": "rejected", "rateLimitType": "five_hour"});
        assert!(limit_rejected(&rejected));
        for paid in [
            json!({"isUsingOverage": true}),
            json!({"overageInUse": true}),
            json!({"overageStatus": "allowed"}),
            json!({"overageStatus": "allowed_warning"}),
        ] {
            let mut info = rejected.clone();
            info.as_object_mut()
                .unwrap()
                .extend(paid.as_object().unwrap().clone());
            assert!(!limit_rejected(&info), "{info}");
        }
        assert!(!limit_rejected(&json!({"status": "allowed_warning"})));
    }

    /// Runs one turn on a `claude` that writes an assistant line, keeps the next line it reads in `sent`, and then
    /// runs `after`; a SIGTERM leaves a `termed` file. Stops the turn once the assistant line is read and returns the
    /// events, the line Claude was sent, whether it was signalled, and how long the turn took to end after the stop.
    async fn stopped_turn(after: &str) -> (Vec<Value>, Value, bool, Duration) {
        let dir =
            std::env::temp_dir().join(format!("claude-stop-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            &format!("#!/bin/sh\ncase \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac\ntrap 'touch termed; exit 143' TERM\nIFS= read -r line\necho '{}'\nIFS= read -r line\nprintf '%s\\n' \"$line\" > sent\nid=$(printf '%s' \"$line\" | sed -n 's/.*\"request_id\": *\"\\([^\"]*\\)\".*/\\1/p')\n{after}\n", assistant_line("m1", "Working on it.")),
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        let turn = host.start_turn(&thread, "hello", None).unwrap();
        let (mut got, mut stopped) = (vec![], None);
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            if stopped.is_none() && ev["kind"] == "message" {
                host.interrupt(&thread, &turn);
                stopped = Some(Instant::now());
            }
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        let took = stopped.expect("the turn was stopped").elapsed();
        let sent = std::fs::read_to_string(dir.join("sent")).unwrap_or_default();
        let sent = serde_json::from_str(sent.trim()).unwrap_or(Value::Null);
        let termed = dir.join("termed").exists();
        std::fs::remove_dir_all(dir).unwrap();
        (got, sent, termed, took)
    }

    #[tokio::test]
    async fn a_stop_asks_claude_to_interrupt_and_the_turn_ends_on_its_answer() {
        // Claude answers the request, ends the turn with its `result`, and exits once stdin closes.
        let answer = r#"printf '{"type": "control_response", "response": {"subtype": "success", "request_id": "%s"}}\n' "$id"
echo '{"type": "result", "subtype": "error_during_execution", "is_error": true, "num_turns": 1, "result": "", "usage": {"input_tokens": 1, "output_tokens": 1}}'
cat >/dev/null"#;
        let (got, sent, termed, took) = stopped_turn(answer).await;
        assert_eq!(sent["type"], "control_request", "{sent}");
        assert_eq!(sent["request"]["subtype"], "interrupt", "{sent}");
        // The grace ends in a SIGTERM, so a turn that ended on it was never signalled.
        assert!(
            !termed,
            "Claude was signalled though it ended the turn itself, {took:?} after the stop"
        );
        let end: Vec<_> = got
            .iter()
            .filter(|e| e["kind"].as_str().is_some_and(|k| k.starts_with("turn_")))
            .collect();
        assert_eq!(end.len(), 1, "{got:?}");
        assert_eq!(end[0]["kind"], "turn_completed");
        assert_eq!(end[0]["status"], "interrupted");
    }

    #[tokio::test]
    async fn a_stop_claude_does_not_answer_closes_and_kills_it_after_the_grace() {
        let (got, sent, termed, took) = stopped_turn("while :; do sleep 0.05; done").await;
        assert_eq!(sent["request"]["subtype"], "interrupt", "{sent}");
        assert!(termed, "the turn ended without its process being stopped");
        assert!(took >= INTERRUPT_GRACE, "{took:?}");
        let end = got.iter().find(|e| e["kind"] == "turn_completed").unwrap();
        assert_eq!(end["status"], "interrupted", "{got:?}");
    }

    #[test]
    fn both_usage_windows_carry_their_percentage() {
        // Claude Code 2.1.301's event, as read on a Max login (Oct 16 2026).
        let info: Value = serde_json::from_str(r#"{"status":"allowed","resetsAt":1792120200,"rateLimitType":"five_hour","overageStatus":"rejected","isUsingOverage":false,
            "unifiedWindows":{"five_hour":{"utilization":0.53,"resetsAt":1792120200},"seven_day":{"utilization":0.17,"resetsAt":1792440000}}}"#).unwrap();
        let got = rate_limit_windows(&info);
        assert_eq!(
            got,
            vec![
                json!({"used_percent": 53.0, "window_minutes": 300, "resets_at": iso(&json!(1792120200)), "status": "allowed"}),
                json!({"used_percent": 17.0, "window_minutes": 10080, "resets_at": iso(&json!(1792440000)), "status": null}),
            ]
        );
        assert_eq!(got[0]["resets_at"], "2026-10-16T03:10:00+00:00");
        // Odd or missing utilization reads unknown, never 0 or 100; an unlabelled window is left out.
        let odd = json!({"status": "allowed", "rateLimitType": "seven_day", "resetsAt": 1792440000,
                         "unifiedWindows": {"five_hour": {"utilization": 1.5, "resetsAt": 1792120200}, "seven_day": {"utilization": "0.2"},
                                            "seven_day_opus": {"utilization": 0.9, "resetsAt": 1792440000}, "monthly": {"utilization": 0.1}}});
        let got = rate_limit_windows(&odd);
        assert_eq!(got.len(), 2, "{got:?}");
        assert!(got.iter().all(|w| w["used_percent"].is_null()), "{got:?}");
        assert_eq!(
            got[1],
            json!({"used_percent": null, "window_minutes": 10080, "resets_at": iso(&json!(1792440000)), "status": "allowed"})
        );
        for bad in [json!(-0.01), json!(null), json!(f64::MAX)] {
            let one = rate_limit_windows(
                &json!({"unifiedWindows": {"five_hour": {"utilization": bad, "resetsAt": 1792120200}}}),
            );
            assert!(one[0]["used_percent"].is_null(), "{bad}");
        }
        assert_eq!(
            rate_limit_windows(&json!({"unifiedWindows": {"five_hour": {"utilization": 0}}}))[0]
                ["used_percent"],
            0.0
        );
        // An older CLI: the one window it names, no percentage, as before.
        let older = json!({"status": "allowed_warning", "rateLimitType": "five_hour", "resetsAt": 1792120200});
        assert_eq!(
            rate_limit_windows(&older),
            vec![
                json!({"used_percent": null, "window_minutes": 300, "resets_at": iso(&json!(1792120200)), "status": "allowed_warning"})
            ]
        );
    }

    #[test]
    fn the_named_window_takes_the_events_own_utilization() {
        // The event as T3 Code reads it (claudeUsageLimits.ts:167-184): `rateLimitType` with a top-level `utilization`
        // from 0 to 1, and no `unifiedWindows`.
        let week = json!({"status": "allowed", "rateLimitType": "seven_day", "utilization": 0.42, "resetsAt": 1792440000});
        assert_eq!(
            rate_limit_windows(&week),
            vec![
                json!({"used_percent": 42.0, "window_minutes": 10080, "resets_at": iso(&json!(1792440000)), "status": "allowed"})
            ]
        );
        let session = json!({"status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.905, "resetsAt": 1792120200});
        assert_eq!(rate_limit_windows(&session)[0]["used_percent"], 90.5);
        // A unified window keeps its own reading; the top-level one fills only a window it leaves unknown.
        let both = json!({"rateLimitType": "five_hour", "utilization": 0.6, "resetsAt": 1792120200,
                          "unifiedWindows": {"five_hour": {"utilization": 0.53, "resetsAt": 1792120200},
                                             "seven_day": {"utilization": null, "resetsAt": 1792440000}}});
        let got = rate_limit_windows(&both);
        assert_eq!(
            (
                got[0]["used_percent"].clone(),
                got[1]["used_percent"].clone()
            ),
            (json!(53.0), json!(null))
        );
        let unknown = json!({"rateLimitType": "five_hour", "utilization": 0.6, "unifiedWindows": {"five_hour": {"utilization": "x"}}});
        assert_eq!(rate_limit_windows(&unknown)[0]["used_percent"], 60.0);
        // Out of range or not a number still reads unknown.
        for bad in [json!(1.01), json!(-0.1), json!("0.4"), json!(null)] {
            let got =
                rate_limit_windows(&json!({"rateLimitType": "seven_day", "utilization": bad}));
            assert!(got[0]["used_percent"].is_null(), "{bad}: {got:?}");
        }
        // A plan's week read from a turn's stream now has its percentage.
        let line = format!(
            "{}\n",
            json!({"type": "rate_limit_event", "rate_limit_info": week})
        );
        assert_eq!(
            crate::subscription_refresh::plan_week(line.as_bytes())["plan"]["used_percent"],
            42.0
        );
    }

    #[test]
    fn a_models_own_week_carries_its_percentage_and_says_it_is_one_models() {
        // `seven_day_overage_included` is one model's weekly allowance (T3 Code, claudeUsageLimits.ts:166-215): its
        // percentage goes out marked as a model's, with no window length (`a_model_scoped_week_is_never_the_plans_week`).
        let info = json!({"status": "allowed_warning", "rateLimitType": "seven_day_overage_included", "utilization": 0.85,
                          "resetsAt": 1792440000});
        assert_eq!(
            rate_limit_windows(&info),
            vec![
                json!({"used_percent": 85.0, "window_minutes": null, "resets_at": iso(&json!(1792440000)),
                       "status": "allowed_warning", "scope": "model"})
            ]
        );
        // Another unknown window still goes out unknown, and unmarked.
        let other = rate_limit_windows(&json!({"rateLimitType": "monthly", "utilization": 0.5}));
        assert!(
            other[0]["used_percent"].is_null() && other[0].get("scope").is_none(),
            "{other:?}"
        );
    }

    #[test]
    fn a_window_just_short_of_full_is_never_read_as_spent() {
        // 0.99996 rounded to two decimals is 100.00: the runner would read the five-hour window as spent and, after a
        // quota failure on the week, hold the login until the later five-hour reset instead of the week's own.
        let now = crate::util::epoch_s();
        let (soon, later) = (now + 3600.0, now + 4.0 * 3600.0);
        let info = json!({"status": "rejected", "rateLimitType": "seven_day", "utilization": 1.0, "resetsAt": soon,
                          "unifiedWindows": {"five_hour": {"utilization": 0.99996, "resetsAt": later, "status": "allowed"},
                                             "seven_day": {"utilization": 1.0, "resetsAt": soon}}});
        let fallback = json!({"status": "allowed", "rateLimitType": "five_hour", "utilization": 0.99996, "resetsAt": later});
        let got = rate_limit_windows(&info);
        let used = |w: &Value| w["used_percent"].as_f64().unwrap();
        assert!(used(&got[0]) < 100.0 && used(&got[0]) > 99.9, "{got:?}");
        assert_eq!(used(&got[1]), 100.0);
        assert!(used(&rate_limit_windows(&fallback)[0]) < 100.0);
        let week_reset = got[1]["resets_at"].clone();
        let profile = "near-full-test";
        for w in got {
            crate::profiles::remember_weekly(profile, "claude", &w);
        }
        assert_eq!(
            crate::profiles::limit_reset(profile, "claude", now).map(|at| json!(at)),
            Some(week_reset)
        );
    }

    #[test]
    fn a_model_scoped_week_is_never_the_plans_week() {
        // `seven_day_overage_included` is one model's weekly allowance (T3 Code maps it to that model's row only once
        // a usage read named the model). The plan's own week must not take its percentage.
        let scoped = json!({"status": "allowed", "rateLimitType": "seven_day_overage_included", "utilization": 0.97, "resetsAt": 1792440000});
        let got = rate_limit_windows(&scoped);
        assert!(
            got.iter()
                .all(|w| w["window_minutes"] != 10080 && w["window_minutes"] != 300),
            "{got:?}"
        );
        let line = format!(
            "{}\n",
            json!({"type": "rate_limit_event", "rate_limit_info": scoped})
        );
        assert_eq!(
            crate::subscription_refresh::plan_week(line.as_bytes())["state"],
            "failed"
        );
    }

    #[test]
    fn a_tool_server_call_carries_no_summary() {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let input = json!({"command": "curl -H 'Authorization: Bearer sk-live-1' x", "path": "/work/a.txt"});
        host.tool_started(
            &json!({"id": "t1", "name": "mcp__repo__run", "input": input}),
            None,
            "th",
            "tu",
            false,
        );
        host.tool_started(
            &json!({"id": "t2", "name": "Bash", "input": input}),
            None,
            "th",
            "tu",
            false,
        );
        let (server, bash) = (rx.try_recv().unwrap(), rx.try_recv().unwrap());
        assert_eq!(
            (server["tool"].as_str(), server["summary"].as_str()),
            (Some("mcp__repo__run"), Some(""))
        );
        assert_eq!(bash["summary"], "/work/a.txt");
    }

    #[test]
    fn a_skill_call_carries_its_name_and_nothing_else() {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        host.tool_started(&json!({"id": "s1", "name": "Skill", "input": {"skill": "acme-brief", "args": "the private Q3 numbers"}}), None, "th", "tu", false);
        host.tool_started(
            &json!({"id": "s2", "name": "Skill", "input": {"skill": "plugin:Other Name"}}),
            None,
            "th",
            "tu",
            false,
        );
        host.tool_started(&json!({"id": "s3", "name": "Read", "input": {"skill": "acme-brief", "file_path": "/w/a.md"}}), None, "th", "tu", false);
        let (named, plugin, other) = (
            rx.try_recv().unwrap(),
            rx.try_recv().unwrap(),
            rx.try_recv().unwrap(),
        );
        assert_eq!(
            (
                named["tool"].as_str(),
                named["status"].as_str(),
                named["item_id"].as_str(),
                named["skill"].as_str()
            ),
            (
                Some("Skill"),
                Some("started"),
                Some("s1"),
                Some("acme-brief")
            )
        );
        assert!(!named.to_string().contains("private"), "{named}");
        assert!(plugin.get("skill").is_none() && other.get("skill").is_none());
    }

    #[test]
    fn a_refused_turns_event_gives_the_reset() {
        // `rate_limit_event` as Claude Code sends it when the five-hour window refuses a turn.
        let info: Value = serde_json::from_str(r#"{"status":"rejected","resetsAt":4102444800,"rateLimitType":"five_hour","overageStatus":"rejected","isUsingOverage":false}"#).unwrap();
        for w in rate_limit_windows(&info) {
            crate::profiles::remember_weekly("claude-reset-test", "claude", &w);
        }
        let now = 4102444800.0 - 3000.0;
        assert_eq!(
            crate::profiles::limit_reset("claude-reset-test", "claude", now).as_deref(),
            Some("2100-01-01T00:00:00+00:00")
        );
        crate::profiles::forget_windows("claude-reset-test", "claude");
    }

    #[test]
    fn only_claudes_own_notice_is_a_limit() {
        let text = "You've hit your session limit · resets 12:40am (UTC)";
        assert!(limit_notice(
            &json!({"error": "rate_limit", "message": {"model": "claude-opus-5-5"}}),
            text
        ));
        assert!(limit_notice(
            &json!({"message": {"model": "<synthetic>"}}),
            text
        ));
        assert!(!limit_notice(
            &json!({"message": {"model": "claude-opus-5-5"}}),
            text
        ));
        assert!(!limit_notice(
            &json!({"message": {"model": "<synthetic>"}}),
            "No response requested."
        ));
    }

    /// `--model` and `--effort` of a turn on a Claude Code whose `--version` the probe read as `version`.
    async fn model_and_effort(version: &str) -> (Option<String>, Option<String>) {
        let (tx, _rx) = mpsc::unbounded_channel();
        // A command of its own, so the features noted here are this case's alone.
        let cmd = vec![format!("claude-{}", uuid::Uuid::new_v4().simple())];
        note_version(&cmd, version).await;
        let host = ClaudeHost::new("acme", cmd, tx);
        host.start().await.unwrap();
        let settings = Settings {
            model: Some("claude-haiku-5-5".into()),
            effort: Some("xhigh".into()),
            ..Default::default()
        };
        let thread = host.start_thread(&settings);
        let argv = host
            .argv(&thread, &host.inner().threads[&thread].clone(), None)
            .unwrap();
        let after = |flag: &str| {
            argv.iter()
                .position(|a| a == flag)
                .map(|i| argv[i + 1].clone())
        };
        (after("--model"), after("--effort"))
    }

    #[tokio::test]
    async fn a_bots_model_and_effort_reach_a_claude_code_that_has_the_flag() {
        let both = (Some("claude-haiku-5-5".into()), Some("xhigh".into()));
        assert_eq!(model_and_effort("2.1.38 (Claude Code)").await, both);
        assert_eq!(model_and_effort("2.1.326 (Claude Code)").await, both);
        // Older than `--effort`: the turn runs at Claude Code's default rather than failing on an unknown option.
        let model_only = (Some("claude-haiku-5-5".into()), None);
        assert_eq!(model_and_effort("2.1.37 (Claude Code)").await, model_only);
        // A wrapper's own number is not Claude Code's version: unknown, so the flag stays out.
        assert_eq!(model_and_effort("2.1.999").await, model_only);
    }

    #[tokio::test]
    async fn thinking_summaries_are_asked_for_with_the_flag_print_mode_reads() {
        // In print mode Claude Code takes the display from `--thinking-display` only (its showThinkingSummaries
        // setting is read by the interactive app), so a turn on a Claude Code that has the flag passes it.
        let display = |version: &'static str| async move {
            let (tx, _rx) = mpsc::unbounded_channel();
            let cmd = vec![format!("claude-{}", uuid::Uuid::new_v4().simple())];
            note_version(&cmd, version).await;
            let host = ClaudeHost::new("acme", cmd, tx);
            host.start().await.unwrap();
            let thread = host.start_thread(&Settings::default());
            let argv = host
                .argv(&thread, &host.inner().threads[&thread].clone(), None)
                .unwrap();
            argv.iter()
                .position(|a| a == "--thinking-display")
                .map(|i| argv[i + 1].clone())
        };
        assert_eq!(
            display("2.1.94 (Claude Code)").await.as_deref(),
            Some("summarized")
        );
        assert_eq!(
            display("2.1.332 (Claude Code)").await.as_deref(),
            Some("summarized")
        );
        // Older than the flag (2.1.92), or a version that is not Claude Code's own: left out, so the turn starts.
        assert_eq!(display("2.1.92 (Claude Code)").await, None);
        assert_eq!(display("2.1.999").await, None);
    }

    /// `--name` of a new, a resumed and a forked turn on a Claude Code whose `--version` the probe read as `version`.
    async fn session_names(version: &str) -> [Option<String>; 3] {
        let (tx, _rx) = mpsc::unbounded_channel();
        let cmd = vec![format!("claude-{}", uuid::Uuid::new_v4().simple())];
        note_version(&cmd, version).await;
        let host = ClaudeHost::new("acme", cmd, tx);
        host.start().await.unwrap();
        let settings = Settings::default();
        let fresh = host.start_thread(&settings);
        let resumed = host.resume_thread("saved-session", &settings);
        let forked = host.start_thread_forked(&settings, "old-session");
        [fresh, resumed, forked].map(|thread| {
            let argv = host
                .argv(&thread, &host.inner().threads[&thread].clone(), None)
                .unwrap();
            argv.iter()
                .position(|a| a == "--name")
                .map(|i| argv[i + 1].clone())
        })
    }

    /// Named, Claude Code skips the request it would make to title the session (T3 Code passes `title` for the
    /// same reason). The name is the bot's, never the task's title: any user on the computer can read a command line.
    #[tokio::test]
    async fn a_new_session_is_named_so_claude_code_asks_for_no_title() {
        let named = Some("Tico acme".to_string());
        assert_eq!(
            session_names("2.1.332 (Claude Code)").await,
            [named.clone(), None, named.clone()],
            "a new and a forked session are named; a resumed one keeps its own"
        );
        assert_eq!(
            session_names("2.1.76 (Claude Code)").await,
            [named.clone(), None, named]
        );
        // Older than `--name`, or a version that is not Claude Code's own: left out, so the turn is not refused.
        assert_eq!(
            session_names("2.1.75 (Claude Code)").await,
            [None, None, None]
        );
        assert_eq!(session_names("2.1.999").await, [None, None, None]);
    }

    /// A Claude Code rolled back in place (2.1.332 to 2.1.75 at the same path) after the probe read it is read again
    /// before the next turn: the cached 2.1.332 features would pass `--name`, which 2.1.75 refuses before the session
    /// starts.
    #[tokio::test]
    async fn a_claude_code_rolled_back_at_the_same_path_is_read_again_before_a_turn() {
        let dir =
            std::env::temp_dir().join(format!("claude-rollback-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let exe = dir.join("claude");
        let cmd = vec![exe.display().to_string()];
        let named = |cmd: Vec<String>| async move {
            let (tx, _rx) = mpsc::unbounded_channel();
            let host = ClaudeHost::new("acme", cmd, tx);
            host.start().await.unwrap();
            let thread = host.start_thread(&Settings::default());
            let argv = host
                .argv(&thread, &host.inner().threads[&thread].clone(), None)
                .unwrap();
            argv.iter().any(|a| a == "--name")
        };
        crate::util::write_script(&exe, "#!/bin/sh\necho '2.1.332 (Claude Code)'\n");
        note_version(&cmd, &installed_version(&cmd, "--version").await).await;
        assert!(named(cmd.clone()).await, "2.1.332 is named");
        crate::util::write_script(&exe, "#!/bin/sh\necho '2.1.75 (Claude Code)'\n");
        assert!(!named(cmd.clone()).await, "the rolled-back 2.1.75 is not");
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A long tico call is not cut at Claude Code's default tool-call limit: the tico server gets 65 minutes, as T3 Code
    /// gives its own server. A bot's declared server keeps whatever its own config says.
    #[test]
    fn the_tico_server_gives_a_tool_call_sixty_five_minutes() {
        let dir =
            std::env::temp_dir().join(format!("claude-mcp-wait-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec!["claude".into()], tx);
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            mcp_servers: vec![
                json!({"name": "linear", "transport": "http", "url": "https://mcp.invalid/mcp"}),
            ],
            ..Default::default()
        };
        for (k, v) in [
            ("HUB_API_URL", "http://hub.invalid"),
            ("HUB_TOKEN", "synthetic-token"),
        ] {
            settings.env.insert(k.into(), v.into());
        }
        let thread = host.start_thread(&settings);
        let argv = host
            .argv(&thread, &host.inner().threads[&thread].clone(), None)
            .unwrap();
        let config: Value =
            serde_json::from_str(&argv[argv.iter().position(|a| a == "--mcp-config").unwrap() + 1])
                .unwrap();
        assert_eq!(config["mcpServers"]["tico"]["timeout"], json!(3_900_000));
        assert_eq!(config["mcpServers"]["linear"].get("timeout"), None);
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// A Claude Code slow to start (a cold disk, a busy computer) still answers `--version` within T3 Code's 20 s;
    /// read as unknown, it would run with steering and `--effort` off.
    #[tokio::test]
    async fn a_claude_code_slow_to_answer_its_version_is_still_read() {
        let dir =
            std::env::temp_dir().join(format!("claude-slow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let exe = dir.join("claude");
        crate::util::write_script(&exe, "#!/bin/sh\nsleep 6\necho '2.1.332 (Claude Code)'\n");
        let version = installed_version(&[exe.display().to_string()], "--version").await;
        assert_eq!(version, "2.1.332 (Claude Code)");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn only_claude_codes_own_version_line_counts() {
        assert_eq!(own_version("2.1.326 (Claude Code)"), Some((2, 1, 326)));
        assert_eq!(own_version("  2.1.38 (claude code)\n"), Some((2, 1, 38)));
        assert_eq!(own_version("2.1.40-beta.1 (Claude Code)"), Some((2, 1, 40)));
        // A launcher that prints its own version first, then Claude Code's line.
        assert_eq!(
            own_version("op 2.30.0\n2.1.300 (Claude Code)"),
            Some((2, 1, 300))
        );
        for other in [
            "2.1.326",
            "npx 10.9.2",
            "v2.1.326 (Claude Code)",
            "codex-cli 0.169.0",
            "",
        ] {
            assert_eq!(own_version(other), None, "{other:?}");
        }
    }

    #[tokio::test]
    async fn a_bare_or_wrapped_version_leaves_steering_and_goals_off() {
        // Steering and goals read Claude Code's own version line, as --effort does: a number on any other line (a
        // bare `2.1.999`, a launcher's `npx 10.9.2`) is not Claude Code's version, so none of the three turns on.
        for text in ["2.1.999", "npx 10.9.2"] {
            let features = read_features(text);
            assert!(!features.steer && !features.effort, "{text:?}");
            let (supported, commands) =
                crate::hosts::probe_goals("claude", std::path::Path::new("claude"), text).await;
            assert!(
                !supported && commands.is_empty(),
                "{text:?} turned goals on"
            );
            // The turn a probe that read this version starts: its features come from the version alone.
            let (tx, _rx) = mpsc::unbounded_channel();
            let cmd = vec![format!("claude-{}", uuid::Uuid::new_v4().simple())];
            note_version(&cmd, text).await;
            let host = ClaudeHost::new("acme", cmd, tx);
            host.start().await.unwrap();
            assert!(!host.supports_steer(), "{text:?} turned steering on");
        }
        let own = "2.1.999 (Claude Code)";
        assert!(read_features(own).steer);
        let (supported, _) =
            crate::hosts::probe_goals("claude", std::path::Path::new("claude"), own).await;
        assert!(supported);
    }

    #[test]
    fn flags_follow_the_python_host() {
        assert_eq!(model_for(Some("gpt-5.4")), None);
        assert_eq!(
            model_for(Some(" claude-opus-5 ")).as_deref(),
            Some("claude-opus-5")
        );
        assert_eq!(effort_for(Some("XHIGH")).as_deref(), Some("xhigh"));
        assert_eq!(effort_for(Some("minimal")), None);
        assert_eq!(
            usage_tokens(
                &json!({"input_tokens": 3, "cache_creation_input_tokens": 4, "cache_read_input_tokens": "5", "output_tokens": 7})
            ),
            (12, 7)
        );
    }

    /// A transcript the poll tests write into: this thread's session file under HOME, where Claude keeps it.
    fn poll_transcript(
        dir: &std::path::Path,
    ) -> (
        ClaudeHost,
        mpsc::UnboundedReceiver<Value>,
        String,
        std::path::PathBuf,
    ) {
        let (tx, rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![], tx);
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings
            .env
            .insert("HOME".into(), dir.display().to_string());
        let thread = host.start_thread(&settings);
        let folder = dir.join(".claude/projects/acme");
        std::fs::create_dir_all(&folder).unwrap();
        let path = folder.join(format!("{thread}.jsonl"));
        (host, rx, thread, path)
    }

    fn append_transcript(path: &std::path::Path, text: &str) {
        use std::io::Write as _;
        std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(path)
            .unwrap()
            .write_all(text.as_bytes())
            .unwrap();
    }

    /// A goal record as Claude writes it to the transcript while the goal is still being worked on.
    fn goal_line(uuid: &str) -> String {
        format!(
            "{}\n",
            json!({"uuid": uuid, "type": "attachment", "attachment": {"type": "goal_status", "condition": "ship it", "reason": "not yet"}})
        )
    }

    /// The record ids of the goal events a poll emitted, in order.
    fn goal_records(rx: &mut mpsc::UnboundedReceiver<Value>) -> Vec<String> {
        std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|ev| ev["kind"] == "goal")
            .map(|ev| text_of(&ev["record"]))
            .collect()
    }

    #[test]
    fn transcript_goal_records_are_each_seen_once_across_polls() {
        let dir = std::env::temp_dir().join(format!(
            "claude-goal-poll-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let (host, mut rx, thread, path) = poll_transcript(&dir);
        host.poll_goal(&thread); // no transcript yet: nothing read, nothing said
        assert!(goal_records(&mut rx).is_empty());
        // Record b is cut mid-line: it is read whole on the poll that completes it, never half.
        append_transcript(&path, &(goal_line("a") + &goal_line("b")[..20]));
        host.poll_goal(&thread);
        assert_eq!(goal_records(&mut rx), ["a"]);
        append_transcript(&path, &goal_line("b")[20..]);
        host.poll_goal(&thread);
        assert_eq!(goal_records(&mut rx), ["b"]);
        append_transcript(&path, &(goal_line("c") + &goal_line("d")[..5]));
        host.poll_goal(&thread);
        host.poll_goal(&thread); // nothing new since: nothing again
        assert_eq!(goal_records(&mut rx), ["c"]);
        append_transcript(&path, &goal_line("d")[5..]);
        host.poll_goal(&thread);
        assert_eq!(goal_records(&mut rx), ["d"]);
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[cfg(test)]
mod feature_tests {
    use super::*;

    /// A fake Claude Code that logs each run's arguments.
    fn fake_claude(root: &std::path::Path) -> (Vec<String>, std::path::PathBuf) {
        let exe = root.join("claude");
        let log = root.join("spawns.log");
        std::fs::write(&exe, format!("#!/bin/sh\necho \"$*\" >> '{}'\necho '2.1.300 (Claude Code)'\necho '--autocompact'\n", log.display())).unwrap();
        // Read the script through the shell so parallel forks cannot hold its writable inode open at exec.
        (vec!["/bin/sh".into(), exe.display().to_string()], log)
    }

    fn runs(log: &std::path::Path) -> usize {
        std::fs::read_to_string(log)
            .map(|s| s.lines().count())
            .unwrap_or(0)
    }

    #[tokio::test]
    async fn a_turn_starts_with_the_features_the_probe_noted_and_a_new_version_is_read_once() {
        let root =
            std::env::temp_dir().join(format!("tico-features-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&root).unwrap();
        let (cmd, log) = fake_claude(&root);
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        // The probe passes the version as `installed_version` reads it, which is what a turn's start is keyed by too.
        let version = installed_version(&cmd, "--version").await;
        assert_eq!(
            version, "2.1.300 (Claude Code)\n--autocompact",
            "the version probe runs the fixture"
        );
        let read = runs(&log);
        note_version(&cmd, &version).await;
        assert_eq!(
            runs(&log),
            read,
            "a new version's features come from the version alone"
        );
        note_version(&cmd, &version).await;
        assert_eq!(runs(&log), read, "the same version reads nothing again");
        let before_turns = runs(&log);
        for _ in 0..40 {
            let host = ClaudeHost::new("bench", cmd.clone(), tx.clone());
            host.start().await.unwrap();
            assert!(host.supports_steer(), "2.1.300 steers");
        }
        assert_eq!(runs(&log), before_turns, "forty turn starts run no process");
        note_version(&cmd, "2.1.301 (Claude Code)").await;
        assert_eq!(
            runs(&log),
            before_turns,
            "a changed version runs no process either"
        );
        std::fs::remove_dir_all(root).ok();
    }
}

#[cfg(test)]
mod warm_tests {
    use super::*;
    use crate::hosts::Host;

    /// A `claude -p` that answers each user message on its stdin until stdin closes, as Claude does with streaming
    /// input. It notes each start (`starts`: its pid, HUB_TOKEN and arguments), each message it reads (`prompts`: its
    /// pid, the hub token it could read then, and the text), and its start, the children it starts and its end with the
    /// token it could read then (`events`). "stall" is answered with no `result`, so the turn waits for a stop, and "think" gets no answer at all; an
    /// interrupt is answered and the turn's `result` follows. "race" ends on its own as the stop comes, which goes
    /// unanswered. "late" comes as work of Claude's own ends: its answer is out before the message's replay. "orphan"
    /// leaves a job holding its output and dies. "spawn" leaves a child running, and "leak" writes the token it reads to
    /// stderr. "stale" echoes an old message and answers it before echoing its own; "bare" echoes it with no id. "other"
    /// says it is up on another session, and "elsewhere" echoes it from another session; "mute" is never echoed. "eat" makes the next message
    /// the last it reads: it dies on it unanswered. With WARM_HELPER set it runs a helper from the start, and "deep" has
    /// that helper start a job of its own. With WARM_TRANSCRIPT set it writes the session's transcript under HOME as
    /// Claude does: each message it emits, and the "[Request interrupted by user]" row a stop leaves.
    const FAKE: &str = r#"#!/usr/bin/env python3
import json, os, subprocess, sys, time
args = sys.argv[1:]
if args[:1] in (["--version"], ["--help"]):
    print("2.1.330 (Claude Code)")
    sys.exit(0)
folder = os.environ["WARM_DIR"]
hub = os.environ.get("HUB_TOKEN", "")
def note(name, value):
    with open(os.path.join(folder, name), "a") as f:
        f.write(json.dumps(value) + "\n")
def send(m):
    print(json.dumps(m), flush=True)
def token():
    return open(hub[len("tico-file:"):]).read() if hub.startswith("tico-file:") else hub
def record(m):
    # With WARM_TRANSCRIPT, the session's file as Claude writes it under HOME: each message it emits, by its uuid.
    if os.environ.get("WARM_TRANSCRIPT"):
        folder = os.path.join(os.environ["HOME"], ".claude", "projects", "p")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, sid + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": m["type"], "uuid": m["uuid"], "message": m["message"]}) + "\n")
def said(mid, text):
    m = {"type": "assistant", "uuid": "a-" + mid, "message": {"id": "m-" + mid, "role": "assistant", "content": [{"type": "text", "text": text}], "usage": {"input_tokens": 2, "output_tokens": 1}}}
    record(m)
    send(m)
def result(text, cost=None):
    r = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": text, "usage": {"input_tokens": 2, "output_tokens": 1}}
    if cost is not None:
        r["total_cost_usd"] = cost
    send(r)
note("starts", {"pid": os.getpid(), "hub": hub, "args": args, "mcp_nonblocking": os.environ.get("MCP_CONNECTION_NONBLOCKING"), "tool_search": os.environ.get("ENABLE_TOOL_SEARCH"), "resume": [os.environ.get("CLAUDE_CODE_RESUME_INTERRUPTED_TURN"), os.environ.get("CLAUDE_CODE_RESUME_REASON")]})
note("events", ["start", os.getpid()])
sid = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
helper = None
if os.environ.get("WARM_HELPER"):
    helper = subprocess.Popen(["sh", "-c", 'read go; sleep 30 & echo $! > "$WARM_DIR/deep"; wait'], stdin=subprocess.PIPE)
cost, init, racing, eat = 0.0, False, False, False
for line in sys.stdin:
    m = json.loads(line)
    if m.get("type") == "control_request":
        if racing:
            racing = False
            cost += 0.25
            result("Said: race", cost)
            continue
        record({"type": "user", "uuid": "x-" + m["request_id"], "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}})
        send({"type": "control_response", "response": {"subtype": "success", "request_id": m["request_id"]}})
        send({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 1, "result": "", "usage": {"input_tokens": 1, "output_tokens": 1}})
        continue
    if m.get("type") != "user":
        continue
    # What Claude says before it echoes each message, in its order; hooks and a rate limit before the first.
    send({"type": "command_lifecycle", "state": "started"})
    send({"type": "system", "subtype": "session_state_changed", "state": "running"})
    send({"type": "system", "subtype": "session_state_changed", "state": "running"})
    send({"type": "command_lifecycle", "state": "running"})
    send({"type": "command_lifecycle", "state": "running"})
    if not init:
        init = True
        send({"type": "system", "subtype": "hook_started", "hook_name": "SessionStart"})
        send({"type": "system", "subtype": "hook_response", "hook_name": "SessionStart"})
        send({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})
    text = m["message"]["content"][0]["text"]
    send({"type": "system", "subtype": "init", "session_id": "another" if text == "other" else sid})
    if eat:
        note("prompts", [os.getpid(), token(), text])
        os._exit(1)
    if text == "late":
        said("wake", "Woke up")
        result("Woke up")
    if text == "mute":
        continue
    if text == "stale":
        send({"type": "user", "isReplay": True, "uuid": "old", "message": m["message"]})
        result("Old")
    echo = {"type": "user", "isReplay": True, "message": m["message"], "session_id": "another" if text == "elsewhere" else sid}
    if text != "bare":
        echo["uuid"] = m["uuid"]
        record(echo)
    send(echo)
    note("prompts", [os.getpid(), token(), text])
    if text == "eat":
        eat = True
    if text == "deep":
        # As a tool's call reaches a helper, well after Claude said it was up.
        time.sleep(1)
        helper.stdin.write(b"go\n")
        helper.stdin.flush()
        deep = os.path.join(folder, "deep")
        while not (os.path.exists(deep) and open(deep).read().strip()):
            time.sleep(0.05)
        note("events", ["child", int(open(deep).read())])
    if text == "orphan":
        job = subprocess.Popen(["sleep", "20"], start_new_session=True)
        note("events", ["child", job.pid])
        os._exit(3)
    if text == "spawn":
        # As a tool's command comes, well after Claude said it was up.
        time.sleep(1)
        job = subprocess.Popen(["sleep", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        note("events", ["child", job.pid])
    if text.startswith("warn "):
        sys.stderr.write(text[5:] + "\n")
        sys.stderr.flush()
    if text == "leak":
        sys.stderr.write("leaked " + token() + "\n")
        sys.stderr.flush()
        time.sleep(1.5)
    if text == "think":
        # Thinking streams, and the stop comes before its block is written to the transcript.
        send({"type": "stream_event", "parent_tool_use_id": None, "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Hmm"}}})
        continue
    said(m["uuid"], "Said: " + text)
    if text == "stall":
        continue
    if text == "race":
        racing = True
        continue
    cost += 0.25
    result("Said: " + text, cost)
time.sleep(0.5)
note("events", ["exit", os.getpid(), token()])
"#;

    struct Rig {
        dir: std::path::PathBuf,
        keeper: Arc<Keeper>,
        cmd: Vec<String>,
    }

    /// One attempt: its thread, events, and whether its turn went on in a process already running.
    struct Ran {
        thread: String,
        events: Vec<Value>,
        warm: bool,
    }

    impl Ran {
        fn status(&self) -> String {
            self.events
                .iter()
                .find(|e| e["kind"] == "turn_completed" || e["kind"] == "turn_failed")
                .map(|e| text_of(&e["status"]))
                .unwrap_or_default()
        }
    }

    fn running(pid: u64) -> bool {
        // SAFETY: signal 0 only checks the pid.
        unsafe { libc::kill(pid as i32, 0) == 0 }
    }

    async fn gone(pid: u64) -> bool {
        for _ in 0..200 {
            if !running(pid) {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        false
    }

    /// One turn of `thread` on `host` saying `text`, stopped once Claude answers when `stop`: its events, to idle.
    async fn turn(
        host: &ClaudeHost,
        rx: &mut mpsc::UnboundedReceiver<Value>,
        thread: &str,
        text: &str,
        effort: Option<&str>,
        stop: bool,
    ) -> Vec<Value> {
        let turn = Host::Claude(host.clone())
            .start_turn(thread, text, effort)
            .await
            .unwrap();
        let (mut events, mut stopped) = (vec![], false);
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            // "think" says nothing: it is stopped on its first event past the turn's start, as it thinks.
            if stop
                && !stopped
                && (ev["kind"] == "message" || (text == "think" && ev["kind"] != "status"))
            {
                host.interrupt(thread, &turn);
                stopped = true;
            }
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            events.push(ev);
            if idle {
                break;
            }
        }
        events
    }

    impl Rig {
        fn new() -> Rig {
            let dir =
                std::env::temp_dir().join(format!("claude-warm-{}", uuid::Uuid::new_v4().simple()));
            std::fs::create_dir_all(&dir).unwrap();
            let exe = dir.join("claude");
            crate::util::write_script(&exe, FAKE);
            Rig {
                keeper: Arc::new(Keeper::new(dir.join("warm"), 4)),
                cmd: vec![exe.display().to_string()],
                dir,
            }
        }

        /// A turn's settings on `model`, with a hub token of its own, as each attempt has.
        fn settings(&self, model: &str) -> Settings {
            let mut settings = Settings {
                cwd: self.dir.display().to_string(),
                model: Some(model.into()),
                ..Default::default()
            };
            settings
                .env
                .insert("PATH".into(), std::env::var("PATH").unwrap_or_default());
            settings
                .env
                .insert("WARM_DIR".into(), self.dir.display().to_string());
            // Claude always writes the session's transcript, which a kept process is checked against.
            settings
                .env
                .insert("HOME".into(), self.dir.display().to_string());
            settings.env.insert("WARM_TRANSCRIPT".into(), "1".into());
            settings.env.insert(
                "HUB_TOKEN".into(),
                format!("token-{}", uuid::Uuid::new_v4().simple()),
            );
            settings
        }

        /// One attempt on a host of its own: a turn of `thread` (a new one when None) saying `text`, stopped once Claude
        /// answers when `stop`, then its process given back to the keeper.
        async fn attempt(
            &self,
            thread: Option<&str>,
            settings: &Settings,
            text: &str,
            stop: bool,
        ) -> Ran {
            self.attempt_with(thread, settings, text, stop, true).await
        }

        /// `attempt`, its process kept only when `keep`.
        async fn attempt_with(
            &self,
            thread: Option<&str>,
            settings: &Settings,
            text: &str,
            stop: bool,
            keep: bool,
        ) -> Ran {
            let (host, mut rx) = self.host().await;
            let thread = match thread {
                Some(t) => host.resume_thread(t, settings),
                None => host.start_thread(settings),
            };
            let events = turn(&host, &mut rx, &thread, text, None, stop).await;
            let warm = host.warm();
            host.release(keep, None).await;
            Ran {
                thread,
                events,
                warm,
            }
        }

        async fn host(&self) -> (ClaudeHost, mpsc::UnboundedReceiver<Value>) {
            let (tx, rx) = mpsc::unbounded_channel();
            let host =
                ClaudeHost::with_keeper("acme", self.cmd.clone(), tx, Some(self.keeper.clone()));
            host.start().await.unwrap();
            (host, rx)
        }

        /// The fake's notes of `what` ("start", "child" or "exit"), in order: `[what, pid, ...]`.
        fn events(&self, what: &str) -> Vec<Value> {
            self.lines("events")
                .into_iter()
                .filter(|e| e[0] == what)
                .collect()
        }

        fn lines(&self, name: &str) -> Vec<Value> {
            std::fs::read_to_string(self.dir.join(name))
                .unwrap_or_default()
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect()
        }

        fn starts(&self) -> Vec<Value> {
            self.lines("starts")
        }

        /// The texts the process `pid` read.
        fn read_by(&self, pid: &Value) -> Vec<String> {
            self.lines("prompts")
                .iter()
                .filter(|p| p[0] == *pid)
                .map(|p| text_of(&p[2]))
                .collect()
        }

        async fn done(self) {
            self.keeper.prune(true).await;
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    #[tokio::test]
    async fn the_next_message_goes_into_the_kept_claude_which_holds_no_token_between_turns() {
        let rig = Rig::new();
        let (first, second) = (rig.settings("opus"), rig.settings("opus"));
        let one = rig.attempt(None, &first, "first", false).await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        assert!(!one.warm);
        let start = rig.starts()[0].clone();
        let file = text_of(&start["hub"]);
        let file = file.strip_prefix("tico-file:").expect("a token file");
        assert_eq!(std::fs::read_to_string(file).unwrap(), "");
        let two = rig
            .attempt(Some(&one.thread), &second, "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(two.warm);
        assert_eq!(rig.starts().len(), 1, "{:?}", rig.starts());
        let prompts = rig.lines("prompts");
        assert_eq!(
            prompts,
            vec![
                json!([start["pid"], first.env["HUB_TOKEN"], "first"]),
                json!([start["pid"], second.env["HUB_TOKEN"], "second"])
            ]
        );
        assert!(two
            .events
            .iter()
            .any(|e| e["kind"] == "message" && e["final"] == true && e["text"] == "Said: second"));
        // Charged what the session's count grew by in the kept process, not the whole session's.
        let tokens = two.events.iter().find(|e| e["kind"] == "tokens").unwrap();
        assert_eq!(tokens["cost_usd"], json!(0.25), "{tokens}");
        assert_eq!(std::fs::read_to_string(file).unwrap(), "");
        let pid = start["pid"].as_u64().unwrap();
        rig.done().await;
        assert!(gone(pid).await);
    }

    #[tokio::test]
    async fn a_claude_kept_past_its_idle_time_goes_and_the_next_turn_resumes_with_only_its_message()
    {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let pid = rig.starts()[0]["pid"].as_u64().unwrap();
        rig.keeper
            .prune_at(std::time::Instant::now() + crate::keeper::IDLE, false)
            .await;
        assert!(gone(pid).await);
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        let starts = rig.starts();
        assert_eq!(starts.len(), 2);
        let args: Vec<String> = starts[1]["args"]
            .as_array()
            .unwrap()
            .iter()
            .map(text_of)
            .collect();
        assert_eq!(
            &args[args.len() - 2..],
            ["--resume".to_string(), one.thread.clone()]
        );
        assert_eq!(rig.read_by(&starts[1]["pid"]), ["second"]);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_cold_resume_waits_for_its_mcp_servers_unless_the_turn_says_otherwise() {
        let rig = Rig::new();
        let one = rig
            .attempt_with(None, &rig.settings("opus"), "first", false, false)
            .await;
        let two = rig
            .attempt_with(
                Some(&one.thread),
                &rig.settings("opus"),
                "second",
                false,
                false,
            )
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        let mut given = rig.settings("opus");
        given
            .env
            .insert("MCP_CONNECTION_NONBLOCKING".into(), "1".into());
        rig.attempt_with(Some(&one.thread), &given, "third", false, false)
            .await;
        let starts = rig.starts();
        assert_eq!(starts.len(), 3);
        // A new session is left as Claude starts it; a resumed one's first request waits for its MCP servers (the
        // tico tools among them), as T3 Code runs it; a value the turn sets still wins.
        assert_eq!(starts[0]["mcp_nonblocking"], Value::Null);
        assert_eq!(starts[1]["mcp_nonblocking"], "0");
        assert_eq!(starts[2]["mcp_nonblocking"], "1");
        rig.done().await;
    }

    #[tokio::test]
    async fn each_turn_says_whether_it_went_on_in_a_kept_claude_and_why_not() {
        let rig = Rig::new();
        let said = |r: &Ran| {
            let s = r
                .events
                .iter()
                .find(|e| e["kind"] == "status" && e["state"] == "active")
                .cloned()
                .unwrap();
            (s["warm"].clone(), s["warm_miss"].clone())
        };
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        assert_eq!(said(&one), (json!(false), json!("new_session")));
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert!(two.warm);
        assert_eq!(said(&two), (json!(true), Value::Null));
        let three = rig
            .attempt(Some(&one.thread), &rig.settings("sonnet"), "third", false)
            .await;
        assert_eq!(said(&three), (json!(false), json!("none_kept")));
        // Tool search is on in every process started, warm or cold, and the kept one was started with it.
        let starts = rig.starts();
        assert_eq!(starts.len(), 2);
        assert!(
            starts.iter().all(|s| s["tool_search"] == "true"),
            "{starts:?}"
        );
        let mut given = rig.settings("sonnet");
        given
            .env
            .insert("ENABLE_TOOL_SEARCH".into(), "false".into());
        let four = rig
            .attempt(Some(&one.thread), &given, "fourth", false)
            .await;
        assert_eq!(said(&four), (json!(false), json!("none_kept")));
        assert_eq!(rig.starts()[2]["tool_search"], "false");
        rig.done().await;
    }

    #[tokio::test]
    async fn a_turn_that_would_start_claude_differently_gets_a_new_one() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("sonnet"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        let starts = rig.starts();
        assert_eq!(starts.len(), 2);
        assert!(gone(starts[0]["pid"].as_u64().unwrap()).await);
        assert!(starts[1]["args"].to_string().contains("\"sonnet\""));
        assert_eq!(rig.read_by(&starts[1]["pid"]), ["second"]);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_kept_claude_that_died_gives_a_cold_resume_without_the_earlier_prompt() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let pid = rig.starts()[0]["pid"].as_u64().unwrap();
        // SAFETY: the fake Claude this test started.
        unsafe { libc::kill(pid as i32, libc::SIGKILL) };
        assert!(gone(pid).await);
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        let starts = rig.starts();
        assert_eq!(starts.len(), 2);
        assert!(starts[1]["args"].to_string().contains("--resume"));
        assert_eq!(rig.read_by(&starts[1]["pid"]), ["second"]);
        rig.done().await;
    }

    /// The settings of a turn whose Claude writes its transcript under the rig's folder (`record` in FAKE).
    fn transcribed(rig: &Rig) -> Settings {
        rig.settings("opus")
    }

    /// The transcript the fake wrote for `thread`'s session.
    fn transcript_of(rig: &Rig, thread: &str) -> std::path::PathBuf {
        rig.dir
            .join(".claude/projects/p")
            .join(format!("{thread}.jsonl"))
    }

    fn args_of(start: &Value) -> Vec<String> {
        start["args"]
            .as_array()
            .unwrap()
            .iter()
            .map(text_of)
            .collect()
    }

    /// As T3 Code's interruptTurn: the stop is answered, then Claude is closed and the next turn starts it again on the
    /// session, before the stop's abort row when it follows a finished answer, and never asked to go on by itself.
    #[tokio::test]
    async fn a_stopped_turn_ends_claude_and_the_next_resumes_it_before_the_stop() {
        let rig = Rig::new();
        let one = rig.attempt(None, &transcribed(&rig), "stall", true).await;
        assert_eq!(one.status(), "interrupted", "{:?}", one.events);
        let first = rig.starts()[0].clone();
        assert!(gone(first["pid"].as_u64().unwrap()).await);
        assert_eq!(first["resume"], json!([null, null]), "a new session");
        let rows: Vec<Value> = std::fs::read_to_string(transcript_of(&rig, &one.thread))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(rows.len(), 3, "{rows:?}");
        let answer = text_of(&rows[1]["uuid"]);
        assert!(answer.starts_with("a-"), "{rows:?}");
        let two = rig
            .attempt(Some(&one.thread), &transcribed(&rig), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        let starts = rig.starts();
        assert_eq!(starts.len(), 2, "{starts:?}");
        let args = args_of(&starts[1]);
        assert_eq!(
            &args[args.len() - 4..],
            [
                "--resume-session-at".to_string(),
                answer,
                "--resume".to_string(),
                one.thread.clone()
            ]
        );
        assert_eq!(starts[1]["resume"], json!([null, null]));
        assert_eq!(rig.read_by(&starts[1]["pid"]), ["second"]);
        rig.done().await;
    }

    /// Stopped while Claude was still thinking, the stop's row follows the prompt itself: resumed before it, Claude
    /// would send the stopped prompt again as pending with the next message. The stop stays in the history.
    #[tokio::test]
    async fn a_turn_stopped_before_any_answer_resumes_with_its_stop() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "think", true)
            .await;
        assert_eq!(one.status(), "interrupted", "{:?}", one.events);
        let rows = std::fs::read_to_string(transcript_of(&rig, &one.thread))
            .unwrap_or_else(|e| panic!("{e} {:?}", one.events));
        assert_eq!(rows.lines().count(), 2, "{rows}");
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        let start = rig.starts()[1].clone();
        let args = args_of(&start);
        assert!(
            !args.contains(&"--resume-session-at".to_string()),
            "{args:?}"
        );
        assert_eq!(
            &args[args.len() - 2..],
            ["--resume".to_string(), one.thread.clone()]
        );
        rig.done().await;
    }

    /// The runner's own environment may carry Claude's go-on variables: a turn never passes them to Claude, which would
    /// re-run a cut-off turn whose answer the runner then takes for the new message's.
    #[tokio::test]
    async fn a_resume_never_asks_claude_to_go_on_with_the_cut_off_turn() {
        let rig = Rig::new();
        let mut settings = rig.settings("opus");
        settings
            .env
            .insert("CLAUDE_CODE_RESUME_INTERRUPTED_TURN".into(), "1".into());
        settings
            .env
            .insert("CLAUDE_CODE_RESUME_REASON".into(), "user_resume".into());
        let one = rig
            .attempt_with(None, &settings, "first", false, false)
            .await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let two = rig
            .attempt(Some(&one.thread), &settings, "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        for start in rig.starts() {
            assert_eq!(start["resume"], json!([null, null]), "{start}");
        }
        rig.done().await;
    }

    fn append(path: &std::path::Path, row: &Value) {
        use std::io::Write;
        let mut f = std::fs::OpenOptions::new().append(true).open(path).unwrap();
        writeln!(f, "{row}").unwrap();
    }

    /// A person who ran `claude --resume` on the bot's session meanwhile added to it what the kept Claude never saw: the
    /// next turn starts Claude again on the session, rather than going on in one that would write over theirs.
    #[tokio::test]
    async fn a_kept_claude_whose_session_was_resumed_elsewhere_is_replaced() {
        let rig = Rig::new();
        let one = rig.attempt(None, &transcribed(&rig), "first", false).await;
        let two = rig
            .attempt(Some(&one.thread), &transcribed(&rig), "second", false)
            .await;
        assert!(two.warm, "its own rows are no reason: {:?}", two.events);
        let path = transcript_of(&rig, &one.thread);
        append(
            &path,
            &json!({"type": "user", "uuid": "t-1", "message": {"role": "user", "content": "from a terminal"}}),
        );
        append(
            &path,
            &json!({"type": "assistant", "uuid": "t-2", "message": {"role": "assistant",
                "content": [{"type": "text", "text": "Hello"}]}}),
        );
        let three = rig
            .attempt(Some(&one.thread), &transcribed(&rig), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm);
        let starts = rig.starts();
        assert_eq!(starts.len(), 2, "{starts:?}");
        assert!(gone(starts[0]["pid"].as_u64().unwrap()).await);
        assert_eq!(rig.read_by(&starts[1]["pid"]), ["third"]);
        rig.done().await;
    }

    /// A transcript the check cannot tell from (gone, or holding none of the kept Claude's messages, as when a terminal
    /// added more than the tail read) counts as changed: the next turn starts Claude again on the session.
    #[tokio::test]
    async fn a_kept_claude_whose_transcript_cannot_be_checked_is_replaced() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let path = transcript_of(&rig, &one.thread);
        std::fs::write(
            &path,
            json!({"type": "user", "uuid": "t-1", "message": {"role": "user", "content": "from a terminal"}})
                .to_string()
                + "\n",
        )
        .unwrap();
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm, "no message of its own to anchor on");
        std::fs::remove_file(&path).unwrap();
        let three = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm, "no transcript found");
        assert_eq!(rig.starts().len(), 3);
        rig.done().await;
    }

    /// An update moved the `claude` on PATH to a new program: the next turn starts the new one, as T3 Code's
    /// claudeProgramWasReplaced.
    #[tokio::test]
    async fn a_kept_claude_whose_program_an_update_replaced_is_replaced() {
        let mut rig = Rig::new();
        let (old, new, link) = (rig.dir.join("v1"), rig.dir.join("v2"), rig.dir.join("bin"));
        for dir in [&old, &new, &link] {
            std::fs::create_dir_all(dir).unwrap();
        }
        crate::util::write_script(&old.join("claude"), FAKE);
        crate::util::write_script(&new.join("claude"), FAKE);
        std::os::unix::fs::symlink(old.join("claude"), link.join("claude")).unwrap();
        rig.cmd = vec![link.join("claude").display().to_string()];
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert!(two.warm, "the same program: {:?}", two.events);
        std::fs::remove_file(link.join("claude")).unwrap();
        std::os::unix::fs::symlink(new.join("claude"), link.join("claude")).unwrap();
        let three = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    fn finals(ran: &Ran) -> Vec<Value> {
        ran.events
            .iter()
            .filter(|e| e["kind"] == "message" && e["final"] == true)
            .map(|e| e["text"].clone())
            .collect()
    }

    #[tokio::test]
    async fn what_a_kept_claude_says_before_it_reads_the_message_is_not_the_turns_and_it_goes() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "late", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(two.warm);
        assert_eq!(finals(&two), [json!("Said: late")], "{:?}", two.events);
        let three = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_turn_that_leaves_a_child_of_claude_running_does_not_keep_it() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "spawn", false)
            .await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        assert_eq!(rig.starts().len(), 2);
        let child = rig.events("child")[0][1].as_u64().unwrap();
        assert!(gone(child).await);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_claude_that_dies_with_its_output_held_open_ends_the_turn_and_its_job_is_stopped() {
        let rig = Rig::new();
        let started = Instant::now();
        let one = rig
            .attempt(None, &rig.settings("opus"), "orphan", false)
            .await;
        assert!(
            one.events.iter().any(|e| e["kind"] == "turn_failed"),
            "{:?}",
            one.events
        );
        assert!(started.elapsed() < Duration::from_secs(15));
        let job = rig.events("child")[0][1].as_u64().unwrap();
        assert!(gone(job).await);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_turn_with_a_credential_file_is_not_kept() {
        let rig = Rig::new();
        let mut settings = rig.settings("opus");
        let file = rig.dir.join("tico-credential-x");
        std::fs::write(&file, "secret").unwrap();
        settings
            .env
            .insert("KEY_FILE".into(), file.display().to_string());
        let one = rig.attempt(None, &settings, "first", false).await;
        assert!(gone(rig.starts()[0]["pid"].as_u64().unwrap()).await);
        let two = rig
            .attempt(Some(&one.thread), &settings, "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_kept_claude_another_turn_cannot_use_has_gone_before_the_next_starts() {
        let rig = Rig::new();
        let (host, mut rx) = rig.host().await;
        let thread = host.start_thread(&rig.settings("opus"));
        let one = turn(&host, &mut rx, &thread, "first", None, false).await;
        assert!(one.iter().any(|e| e["kind"] == "turn_completed"), "{one:?}");
        let two = turn(&host, &mut rx, &thread, "second", Some("high"), false).await;
        assert!(two.iter().any(|e| e["kind"] == "turn_completed"), "{two:?}");
        host.release(true, None).await;
        let starts = rig.starts();
        assert_eq!(starts.len(), 2);
        let notes = rig.lines("events");
        let at = |what: &str, pid: &Value| {
            notes
                .iter()
                .position(|e| e[0] == what && e[1] == *pid)
                .unwrap()
        };
        assert!(
            at("exit", &starts[0]["pid"]) < at("start", &starts[1]["pid"]),
            "{notes:?}"
        );
        // Its token was blanked before it was let go.
        assert_eq!(rig.events("exit")[0][2], "");
        rig.done().await;
    }

    #[tokio::test]
    async fn a_claude_let_go_holds_no_token_while_it_stops() {
        let rig = Rig::new();
        let one = rig
            .attempt_with(None, &rig.settings("opus"), "first", false, false)
            .await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let exits = rig.events("exit");
        assert_eq!(exits.len(), 1, "{exits:?}");
        assert_eq!(exits[0][2], "");
        rig.done().await;
    }

    /// Turns that end within the stderr reader's second: each has what Claude said in it, and nothing of the other's.
    #[tokio::test]
    async fn a_kept_claudes_short_turns_each_have_their_own_stderr() {
        let rig = Rig::new();
        let settings = rig.settings("opus");
        let tails = |ran: &Ran| -> Vec<String> {
            ran.events
                .iter()
                .filter_map(|e| e["stderr_tail"].as_str().map(String::from))
                .collect()
        };
        let one = rig
            .attempt(None, &settings, "warn nearly full", false)
            .await;
        assert_eq!(tails(&one).last().map(String::as_str), Some("nearly full"));
        let two = rig
            .attempt(Some(&one.thread), &settings, "warn one more thing", false)
            .await;
        assert!(two.warm);
        let said = tails(&two);
        assert_eq!(said.last().map(String::as_str), Some("one more thing"));
        assert!(!said.iter().any(|t| t.contains("nearly full")), "{said:?}");
        rig.done().await;
    }

    #[tokio::test]
    async fn a_kept_claudes_stderr_is_scrubbed_of_each_turns_token() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let mut second = rig.settings("opus");
        // Not shaped like a secret, so only the turn's own scrub masks it.
        let token = format!(
            "hub.{}.tok",
            &uuid::Uuid::new_v4().simple().to_string()[..8]
        );
        second.env.insert("HUB_TOKEN".into(), token.clone());
        let two = rig.attempt(Some(&one.thread), &second, "leak", false).await;
        assert!(two.warm);
        assert!(
            two.events.iter().any(|e| e["stderr_tail"].is_string()),
            "{:?}",
            two.events
        );
        assert!(
            !two.events.iter().any(|e| e.to_string().contains(&token)),
            "{:?}",
            two.events
        );
        rig.done().await;
    }

    #[tokio::test]
    async fn a_turn_with_a_hub_token_never_goes_on_in_a_claude_started_without_one() {
        let rig = Rig::new();
        let mut first = rig.settings("opus");
        first.env.remove("HUB_TOKEN");
        let one = rig.attempt(None, &first, "first", false).await;
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        let starts = rig.starts();
        assert_eq!(starts.len(), 2);
        assert!(text_of(&starts[1]["hub"]).starts_with("tico-file:"));
        rig.done().await;
    }

    #[tokio::test]
    async fn a_turn_that_ends_as_its_stop_goes_in_does_not_keep_claude() {
        let rig = Rig::new();
        let one = rig.attempt(None, &rig.settings("opus"), "race", true).await;
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    #[tokio::test]
    async fn what_a_kept_claude_says_before_it_echoes_the_messages_own_id_is_not_the_turns() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "stale", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(two.warm);
        assert_eq!(finals(&two), [json!("Said: stale")], "{:?}", two.events);
        let three = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    #[tokio::test]
    async fn what_claude_says_of_its_state_before_each_echo_keeps_it_for_every_turn() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let mut thread = one.thread.clone();
        for text in ["second", "third"] {
            let ran = rig
                .attempt(Some(&one.thread), &rig.settings("opus"), text, false)
                .await;
            assert_eq!(ran.status(), "completed", "{:?}", ran.events);
            assert!(ran.warm, "{text}: {:?}", ran.events);
            assert_eq!(finals(&ran), [json!(format!("Said: {text}"))]);
            thread = ran.thread;
        }
        assert_eq!(thread, one.thread);
        assert_eq!(rig.starts().len(), 1, "{:?}", rig.starts());
        rig.done().await;
    }

    #[tokio::test]
    async fn a_claude_that_echoes_a_message_without_its_id_is_not_kept() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "bare", false)
            .await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_turn_that_leaves_a_job_under_one_of_claudes_helpers_does_not_keep_it() {
        let rig = Rig::new();
        let settings = || {
            let mut s = rig.settings("opus");
            s.env.insert("WARM_HELPER".into(), "1".into());
            s
        };
        let one = rig.attempt(None, &settings(), "deep", false).await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let two = rig
            .attempt(Some(&one.thread), &settings(), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        assert_eq!(rig.starts().len(), 2);
        let job = rig.events("child")[0][1].as_u64().unwrap();
        assert!(gone(job).await);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_message_a_kept_claude_took_before_dying_is_never_sent_again() {
        let rig = Rig::new();
        let one = rig.attempt(None, &rig.settings("opus"), "eat", false).await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "second", false)
            .await;
        assert!(two.warm);
        assert!(
            two.events.iter().any(|e| e["kind"] == "turn_failed"),
            "{:?}",
            two.events
        );
        assert_eq!(rig.starts().len(), 1, "{:?}", rig.starts());
        let took: Vec<_> = rig
            .lines("prompts")
            .into_iter()
            .filter(|p| p[2] == "second")
            .collect();
        assert_eq!(took.len(), 1, "{took:?}");
        rig.done().await;
    }

    #[tokio::test]
    async fn a_folder_replaced_at_the_same_path_gets_a_new_claude() {
        let rig = Rig::new();
        let copy = rig.dir.join("copy");
        std::fs::create_dir(&copy).unwrap();
        let settings = || {
            let mut s = rig.settings("opus");
            s.cwd = copy.display().to_string();
            s
        };
        let one = rig.attempt(None, &settings(), "first", false).await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        std::fs::rename(&copy, rig.dir.join("old")).unwrap();
        std::fs::create_dir(&copy).unwrap();
        let two = rig
            .attempt(Some(&one.thread), &settings(), "second", false)
            .await;
        assert_eq!(two.status(), "completed", "{:?}", two.events);
        assert!(!two.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_kept_claude_whose_sign_in_changed_under_it_is_not_used() {
        use crate::model_subscriptions as subs;
        let rig = Rig::new();
        let state = rig.dir.join("state");
        std::fs::create_dir(&state).unwrap();
        let id = format!("cl{}", uuid::Uuid::new_v4().simple());
        let file = |token: &str| json!({"claudeAiOauth": {"accessToken": token}}).to_string();
        let item = json!([{"id": id, "runtime": "claude", "kind": "claude_login", "file": subs::CREDENTIALS,
                           "home_env": "CLAUDE_CONFIG_DIR", "value": file("sk-ant-oat01-first-synthetic"),
                           "revision": 3, "billing": "subscription"}]);
        let mut env: crate::env::Env =
            [("HOME".into(), state.join("ana").display().to_string())].into();
        let mut got = subs::apply(
            &state,
            &item,
            &mut env,
            &mut vec![],
            &mut std::collections::BTreeSet::new(),
        );
        subs::start(&mut got, "claude", &mut env).unwrap();
        let home = env["CLAUDE_CONFIG_DIR"].clone();
        let settings = || {
            let mut s = rig.settings("opus");
            s.env.insert("CLAUDE_CONFIG_DIR".into(), home.clone());
            s
        };
        let one = rig.attempt(None, &settings(), "first", false).await;
        assert_eq!(one.status(), "completed", "{:?}", one.events);
        let two = rig
            .attempt(Some(&one.thread), &settings(), "second", false)
            .await;
        assert!(two.warm, "{:?}", two.events);
        std::fs::write(
            std::path::Path::new(&home).join(subs::CREDENTIALS),
            file("sk-ant-oat01-other-synthetic"),
        )
        .unwrap();
        let three = rig
            .attempt(Some(&one.thread), &settings(), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm);
        assert_eq!(rig.starts().len(), 2);
        rig.done().await;
        subs::finish(&mut got);
    }

    #[tokio::test]
    async fn a_kept_claude_that_never_echoes_the_message_fails_the_turn_in_time_and_goes() {
        let rig = Rig::new();
        let one = rig
            .attempt(None, &rig.settings("opus"), "first", false)
            .await;
        let started = Instant::now();
        let two = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "mute", false)
            .await;
        assert!(two.warm);
        assert!(started.elapsed() < ECHO_WAIT + STOP_TIMEOUT);
        let failed = two.events.iter().find(|e| e["kind"] == "turn_failed");
        assert!(
            failed.is_some_and(|e| text_of(&e["error"]).contains("did not take the message")),
            "{:?}",
            two.events
        );
        assert!(gone(rig.starts()[0]["pid"].as_u64().unwrap()).await);
        let three = rig
            .attempt(Some(&one.thread), &rig.settings("opus"), "third", false)
            .await;
        assert_eq!(three.status(), "completed", "{:?}", three.events);
        assert!(!three.warm);
        rig.done().await;
    }

    #[tokio::test]
    async fn a_kept_claude_that_names_another_session_fails_the_turn_and_goes() {
        for text in ["other", "elsewhere"] {
            let rig = Rig::new();
            let one = rig
                .attempt(None, &rig.settings("opus"), "first", false)
                .await;
            let two = rig
                .attempt(Some(&one.thread), &rig.settings("opus"), text, false)
                .await;
            assert!(two.warm, "{text}");
            let failed = two.events.iter().find(|e| e["kind"] == "turn_failed");
            assert!(
                failed.is_some_and(|e| text_of(&e["error"]).contains("another session (another)")),
                "{text}: {:?}",
                two.events
            );
            assert!(finals(&two).is_empty(), "{text}: {:?}", two.events);
            assert!(
                gone(rig.starts()[0]["pid"].as_u64().unwrap()).await,
                "{text}"
            );
            let three = rig
                .attempt(Some(&one.thread), &rig.settings("opus"), "third", false)
                .await;
            assert_eq!(three.status(), "completed", "{text}: {:?}", three.events);
            assert!(!three.warm, "{text}");
            assert_eq!(rig.starts().len(), 2, "{text}");
            rig.done().await;
        }
    }
}

#[cfg(test)]
mod resume_tests {
    use super::*;

    fn rows(lines: &[Value]) -> Vec<String> {
        lines.iter().map(|l| l.to_string()).collect()
    }

    fn user(uuid: &str, content: Value) -> Value {
        json!({"type": "user", "uuid": uuid, "message": {"role": "user", "content": content}})
    }

    fn said(uuid: &str) -> Value {
        json!({"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Hi"}]}})
    }

    fn at(lines: &[Value]) -> Option<String> {
        resume_at(&conversation(&rows(lines)))
    }

    fn assistant(uuid: &str, content: Value) -> Value {
        json!({"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": content}})
    }

    fn stop(uuid: &str, text: &str) -> Value {
        user(uuid, json!([{"type": "text", "text": text}]))
    }

    /// Each stop timing the review probed on Claude Code 2.1.332: only a stop after a finished answer loses its row.
    #[test]
    fn a_stop_is_trimmed_only_back_to_a_finished_answer() {
        let ask = user("u1", json!("Fix it"));
        let call = assistant(
            "c1",
            json!([{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]),
        );
        let ran = user(
            "r1",
            json!([{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]),
        );
        let refused = user(
            "r2",
            json!([{"type": "tool_result", "tool_use_id": "t", "is_error": true,
                "content": "The user doesn't want to proceed with this tool use. The tool use was rejected."}]),
        );
        let aborted = stop("x1", "[Request interrupted by user]");
        let aborted_tool = stop("x2", "[Request interrupted by user for tool use]");
        // After a finished answer the stop goes.
        assert_eq!(
            at(&[ask.clone(), said("a1"), aborted.clone()]).as_deref(),
            Some("a1")
        );
        // While thinking: what is left is the prompt, which Claude would send again as pending.
        assert_eq!(at(&[ask.clone(), aborted.clone()]), None);
        let thought = assistant("h1", json!([{"type": "thinking", "thinking": "..."}]));
        assert_eq!(at(&[ask.clone(), thought, aborted.clone()]), None);
        // After a tool ran: what is left is its result, sent again as pending.
        assert_eq!(at(&[ask.clone(), call.clone(), ran, aborted.clone()]), None);
        // In a tool call: trimmed with its refused result, what is left is the call.
        assert_eq!(at(&[ask.clone(), call, refused, aborted_tool]), None);
        // Nothing to trim: the session resumes where it is.
        assert_eq!(at(&[ask.clone(), said("a1")]), None);
        // Only abort rows in the tail read: what came before is not known to be an answer.
        assert_eq!(at(&[aborted.clone()]), None);
        // A subagent's row is not the conversation's.
        let side = json!({"type": "user", "uuid": "s1", "isSidechain": true,
            "message": {"content": "[Request interrupted by user]"}});
        assert_eq!(at(&[ask, said("a1"), aborted, side]).as_deref(), Some("a1"));
    }

    #[test]
    fn only_messages_after_the_processs_own_that_are_not_stops_mean_someone_else_went_on() {
        let own: HashSet<String> = ["u1".to_string(), "a1".to_string()].into();
        let mine = [user("u1", json!("Hi")), said("a1")];
        assert_eq!(unseen_after(&rows(&mine), &own), Some(false));
        // What came before the process's first message is no sign.
        let before = [
            user("p0", json!("Earlier")),
            said("p1"),
            user("u1", json!("Hi")),
            said("a1"),
        ];
        assert_eq!(unseen_after(&rows(&before), &own), Some(false));
        let stop = [
            user("u1", json!("Hi")),
            said("a1"),
            user("x", json!("[Request interrupted by user]")),
        ];
        assert_eq!(unseen_after(&rows(&stop), &own), Some(false));
        let elsewhere = [
            user("u1", json!("Hi")),
            said("a1"),
            user("t1", json!("From a terminal")),
        ];
        assert_eq!(unseen_after(&rows(&elsewhere), &own), Some(true));
        // None of its own in what was read: it proves nothing.
        assert_eq!(unseen_after(&rows(&[user("t1", json!("Hi"))]), &own), None);
    }

    #[test]
    fn a_transcript_tail_drops_the_line_it_starts_in_and_the_one_still_written() {
        let dir =
            std::env::temp_dir().join(format!("claude-tail-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("s.jsonl");
        std::fs::write(&path, "first line\nsecond\nthird\npartial").unwrap();
        assert_eq!(
            tail_lines(&path, 1024).unwrap(),
            (
                vec!["first line".to_string(), "second".into(), "third".into()],
                true
            )
        );
        // 22 bytes from the end starts inside "first line".
        assert_eq!(
            tail_lines(&path, 22).unwrap(),
            (vec!["second".to_string(), "third".into()], false)
        );
        // 20 bytes from the end starts exactly on "second": it is whole, and kept.
        assert_eq!(
            tail_lines(&path, 20).unwrap(),
            (vec!["second".to_string(), "third".into()], false)
        );
        // 19 bytes starts one byte into it.
        assert_eq!(
            tail_lines(&path, 19).unwrap(),
            (vec!["third".to_string()], false)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn start_goal_turn_delivers_task_prompt_behind_goal_without_pipe_race() {
        let dir = std::env::temp_dir().join(format!(
            "claude-goal-turn-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        // Reads two stdin lines (the `/goal` line and the carried task prompt), logs them, echoes their uuids, and
        // completes the turn.
        crate::util::write_script(
            &path,
            r#"#!/usr/bin/env python3
import json, os, sys
if len(sys.argv) > 1 and sys.argv[1] == "--version":
    print("2.1.296 (Claude Code)")
    sys.exit(0)
if len(sys.argv) > 1 and sys.argv[1] == "--help":
    print("  --autocompact <tokens>")
    sys.exit(0)
seen = []
for _ in range(2):
    line = sys.stdin.readline()
    if not line:
        break
    msg = json.loads(line)
    seen.append(msg)
    print(json.dumps({"type": "user", "isReplay": True, "uuid": msg["uuid"], "message": msg["message"]}), flush=True)
with open("stdin.jsonl", "w") as f:
    for m in seen:
        f.write(json.dumps(m) + "\n")
print(json.dumps({"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "On it."}]}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "On it.", "usage": {"input_tokens": 1, "output_tokens": 1}}), flush=True)
sys.stdin.read()
"#,
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings
            .env
            .insert("PATH".into(), "/usr/bin:/bin:/usr/local/bin".into());
        let thread = host.start_thread(&settings);
        host.start_goal_turn(&thread, "Ship it", "Do the work", None)
            .unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "completed"),
            "{got:?}"
        );
        let read: Vec<Value> = std::fs::read_to_string(dir.join("stdin.jsonl"))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(read.len(), 2, "{read:?}");
        assert_eq!(read[0]["message"]["content"][0]["text"], "/goal Ship it");
        assert_eq!(read[1]["message"]["content"][0]["text"], "Do the work");
        assert!(
            read[1].get("priority").is_none(),
            "carried prompt must not be a steer priority"
        );
        host.stop().await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn non_kept_read_loop_terminates_claude_that_stays_alive_after_stdout_eof() {
        let dir =
            std::env::temp_dir().join(format!("claude-eof-hang-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        // Emits a result, closes stdout, and stays alive ignoring stdin EOF until SIGTERM, which ends it (no trap).
        crate::util::write_script(
            &path,
            r#"#!/bin/sh
case "$1" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) echo '  --autocompact <tokens>'; exit 0;; esac
echo $$ > pid
IFS= read -r _
printf '{"type":"assistant","uuid":"a1","message":{"role":"assistant","content":[{"type":"text","text":"Done"}]}}\n'
printf '{"type":"result","subtype":"success","is_error":false,"result":"Done","usage":{"input_tokens":1,"output_tokens":1}}\n'
exec 1>&-
while true; do sleep 0.1; done
"#,
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::new("acme", vec![path.display().to_string()], tx);
        host.start().await.unwrap();
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        let finished = tokio::time::timeout(CLOSE_WAIT + Duration::from_secs(5), async {
            while let Some(ev) = rx.recv().await {
                let idle = ev["kind"] == "status" && ev["state"] == "idle";
                got.push(ev);
                if idle {
                    break;
                }
            }
        })
        .await;
        assert!(finished.is_ok(), "non-kept read_loop hung on stdout EOF");
        let pid: libc::pid_t = std::fs::read_to_string(dir.join("pid"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        // SAFETY: signal 0 only checks that the process exists.
        assert_ne!(
            unsafe { libc::kill(pid, 0) },
            0,
            "read_loop should terminate lingering process after CLOSE_WAIT"
        );
        // Stopped by the host after a successful result: the turn completed, with its answer.
        assert!(
            got.iter()
                .any(|e| e["kind"] == "turn_completed" && e["status"] == "completed"),
            "{got:?}"
        );
        host.stop().await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn interrupt_during_sweep_does_not_park_dying_live_in_keeper() {
        an_interrupt_at(|h, hook| h.inner().during_sweep = Some(hook)).await;
    }

    #[tokio::test]
    async fn interrupt_after_parking_takes_the_dying_live_out_before_finish() {
        an_interrupt_at(|h, hook| h.inner().parked = Some(hook)).await;
    }

    /// A kept-process turn whose interrupt comes at the point `install` hooks: what it stops is never parked or kept.
    async fn an_interrupt_at(
        install: impl FnOnce(&ClaudeHost, Arc<dyn Fn(&ClaudeHost) + Send + Sync>),
    ) {
        let dir = std::env::temp_dir().join(format!(
            "claude-sweep-int-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("claude");
        crate::util::write_script(
            &path,
            r#"#!/usr/bin/env python3
import json, os, signal, sys
if len(sys.argv) > 1 and sys.argv[1] == "--version":
    print("2.1.296 (Claude Code)")
    sys.exit(0)
if len(sys.argv) > 1 and sys.argv[1] == "--help":
    print("  --autocompact <tokens>")
    sys.exit(0)
with open("pid", "w") as f:
    f.write(str(os.getpid()))
def bye(*_):
    with open("stopped", "w") as f:
        f.write("yes")
    os._exit(0)
signal.signal(signal.SIGTERM, bye)
line = sys.stdin.readline()
msg = json.loads(line)
sid = "sess-sweep-1"
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
print(json.dumps({"type": "user", "isReplay": True, "uuid": msg["uuid"], "session_id": sid, "message": msg["message"]}), flush=True)
print(json.dumps({"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done"}]}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Done", "usage": {"input_tokens": 1, "output_tokens": 1}}), flush=True)
sys.stdin.read()
with open("stopped", "w") as f:
    f.write("eof")
"#,
        );
        let keeper = Arc::new(Keeper::new(dir.join("kept"), 4));
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = ClaudeHost::with_keeper(
            "acme",
            vec![path.display().to_string()],
            tx,
            Some(keeper.clone()),
        );
        host.start().await.unwrap();
        install(
            &host,
            Arc::new(|h: &ClaudeHost| {
                let (tid, turn) = h.inner().turn.clone().unwrap();
                h.interrupt(&tid, &turn);
            }),
        );
        let mut settings = Settings {
            cwd: dir.display().to_string(),
            ..Default::default()
        };
        settings
            .env
            .insert("PATH".into(), "/usr/bin:/bin:/usr/local/bin".into());
        settings.env.insert("HUB_TOKEN".into(), "tok-1".into());
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).unwrap();
        let mut got = vec![];
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            got.push(ev);
            if idle {
                break;
            }
        }
        assert!(
            host.inner().live.is_none(),
            "interrupted Live must not be stored in inner.live"
        );
        host.release(true, None).await;
        assert_eq!(
            keeper.count(),
            0,
            "release must not park an interrupted process in Keeper"
        );
        let by = std::time::Instant::now() + Duration::from_secs(5);
        while !dir.join("stopped").exists() && std::time::Instant::now() < by {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(
            dir.join("stopped").exists(),
            "interrupted Live must be stopped"
        );
        host.stop().await;
        let _ = std::fs::remove_dir_all(&dir);
    }
}
