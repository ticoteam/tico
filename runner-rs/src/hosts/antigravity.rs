//! The Antigravity host: `agy acp`, speaking ACP (JSON-RPC 2.0 over stdio) as T3 Code does: `initialize`,
//! `authenticate` with the sign-in's method (`auth_method`), `session/resume` of the thread's saved conversation
//! (`session/load` on an agy without resume) or `session/new`, the model and thinking level as the session's config
//! options, then `session/prompt`, whose `session/update`s are the turn's events. Its `--gemini-dir` is the turn's home:
//! a plan's own (model_subscriptions.rs TURN_HOMES), else the bot's `~/.gemini`, where the computer's own sign-in is.
//! The conversation id is saved beside the stable thread id (`<home>/<thread>.json`, supervisor-only), so the next turn
//! resumes it on any model or effort. A failed or interrupted turn is never replayed.
//!
//! The process stays up after a turn that completed or was stopped (crate::keeper, as T3 Code keeps it), holding
//! the thread's conversation open: the thread's next turn sets only the model and thinking level it asks for and sends
//! its prompt there. A turn that would start agy differently (another home, environment, folder or MCP servers), a
//! conversation the process does not hold, or a process that has exited gets a new one, which resumes the saved
//! conversation; a kept process that is gone before the prompt went is replaced so, never after. A plan turn's is kept
//! too, for the thread's next turn on the same plan and sign-in, its home held until it goes
//! (model_subscriptions::keep_home). A stop of the turn is `session/cancel`, which keeps the process when
//! agy ends the prompt as cancelled in time. `agy` runs in a process group of its own, owned by the shared process
//! owner: a stop reaches the group, and whatever of it is left when `agy` exits goes too.
//!
//! A command, schedule or child agent of the turn's that agy leaves running when it answers the prompt keeps the turn
//! open (`hold`, T3 Code's post-settle hold) for the reply agy gives by itself once that ends, children read from agy's
//! own records (`children_at_work`); a kept process with such work running stays past the idle time
//! (`Session::background`). On agy 1.5.0 and later a message for the running turn is another
//! `session/prompt` (`steer`), which agy takes as a steer of it.
//!
//! The prompt goes only once agy has resumed the saved conversation or begun the turn's own: a turn that must continue
//! the saved one is never sent into another, and stops instead. On any other turn a conversation agy could not resume
//! gives way to a new one in the same process, given the whole prompt with the conversation's history when there is one
//! (`full_prompt`); the thread moves to it only once the model has worked there, its record asking that the next turn
//! be told everything again (`needs_history`) unless this one was and succeeded. A conversation the model will no
//! longer take (a thinking block's signature it refuses, BROKEN) is let go: the thread's next turn begins a new one,
//! told everything. A prompt agy says nothing on for PROMPT_SILENCE while no tool runs fails, its process gone with it.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::process::{ChildStdin, ChildStdout};
use tokio::sync::{oneshot, watch};

use super::acp::{self, Line, Message};
pub(crate) mod acp_wire {
    pub(crate) use super::super::acp::{
        answer, cancel, chunk, classify, new_message, new_session, prompt, request, Message,
        Permission,
    };
}
use super::{event, failed, is_limit, Events, HostError, Settings};
use crate::env::Env;
use crate::keeper::{Held, Inputs, Keeper, Session};
use crate::util::{log, py_dumps, text_of};

pub const DEFAULT_MODEL: &str = "gemini-4-neon";
/// The thinking levels agy's model ids end in (`gemini-4-neon-low`), in order. An id ending in any other word is a model
/// of its own to `listed_models` (`gemini-4-neon-ultra`) until that word is added here.
const EFFORTS: &[&str] = &["minimal", "low", "medium", "high", "xhigh", "max"];
pub(crate) const DEFAULT_EFFORT: &str = "high";
/// The most models a readiness row lists (backend/models.py RuntimeReadiness.listed_models); more sends none.
const MAX_LISTED: usize = 100;
/// Where agy keeps its sign-in, settings and conversations under its `--gemini-dir` (model_subscriptions::AGY_TOKEN).
pub const APP_DATA_DIR: &str = "antigravity-cli";
/// The Google account's sign-in method, which `authenticate` names (T3 Code's `oauth-personal`).
pub const AUTH_METHOD: &str = "oauth-personal";
/// What a typed `refusal` is: agy gives it for the model API's QUOTA_EXHAUSTED only (T3 Code's turnFailure).
const QUOTA: &str =
    "Antigravity usage limit: you have reached your Antigravity quota for this period (QUOTA_EXHAUSTED)";
/// The native session log's step that records an error (CORTEX_STEP_TYPE_ERROR_MESSAGE), and how much of what it says
/// is read: the error leads, a Go stack trace follows.
const ERROR_STEP: i64 = 17;
/// The step that records the model's answer (CORTEX_STEP_TYPE_PLANNER_RESPONSE): after one, a 404 is the edge losing
/// that answer, not the model (T3 Code's transientNotFound).
const ANSWER_STEP: i64 = 15;
/// What agy is told, once, when the edge lost the model's answer with a 404: go on in the same conversation.
const CONTINUE: &str = "continue";
const ERROR_PAYLOAD: i64 = 16_384;
/// The furthest reset an error step's delay is taken for (backend/login_holds.py LIMIT_RESET_MAX, a weekly window).
const RESET_MAX_S: f64 = 8.0 * 86_400.0;
/// What agy prints in place of a protocol line when it would have a person open a sign-in link.
const AUTH_LINK: &str = "Open the following link to authenticate the ACP server: ";
// A test's stuck fake waits out the grace; a second is as good a proof as five.
const STOP_GRACE: Duration = Duration::from_secs(if cfg!(test) { 1 } else { 5 });
/// How long `agy` has to exit on its own once its input closes after the turn, before it is stopped.
const EXIT_WAIT: Duration = Duration::from_secs(1);
/// How long agy has to end a prompt as cancelled after `session/cancel` before its process is stopped (T3 Code's).
const CANCEL_WAIT: Duration = crate::keeper::INTERRUPT_WAIT;
/// How long `initialize` may take: agy unpacks its runtime on every start before it answers.
const START_WAIT: Duration = Duration::from_secs(if cfg!(test) { 10 } else { 120 });
/// How long any other request before the prompt may take.
const REQUEST_WAIT: Duration = Duration::from_secs(if cfg!(test) { 2 } else { 60 });
/// How long `session/new` and `session/resume` may take: a long conversation resumes slowly (T3 Code's 90 s).
const SESSION_WAIT: Duration = Duration::from_secs(if cfg!(test) { 4 } else { 90 });
/// How long a prompt may go with nothing from agy while no tool it started is still running, before the turn fails
/// and its process goes (T3 Code's promptInactivityTimeout).
const PROMPT_SILENCE: Duration = Duration::from_secs(if cfg!(test) { 3 } else { 15 * 60 });
/// How long the output of an agy that has exited is still read when a program it left running holds the pipe open.
const HELD_OUTPUT_GRACE: Duration = Duration::from_secs(1);
/// How a prompt agy went silent on fails (`silent`).
const SILENT: &str = "Antigravity sent nothing for";
/// The session updates that are the prompt's progress (T3 Code's ACP_PROMPT_ACTIVITY_UPDATES): metadata is not.
const PROGRESS: &[&str] = &[
    "agent_message",
    "agent_message_chunk",
    "agent_thought",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "tool_call_content_chunk",
    "terminal_output_chunk",
    "terminal_update",
    "plan",
    "plan_update",
    "plan_removed",
    "compaction_update",
    "compaction_summary_chunk",
];
/// What a turn whose conversation the model will no longer take fails with (T3 Code's INVALID_THINKING_SIGNATURE).
const BROKEN: &str = "Antigravity's saved conversation can no longer be sent to the model. The next message starts a new Antigravity conversation with this thread's context";
/// Lines that are not JSON (a banner, a warning) skipped before the stream counts as broken, and how many of the last
/// ones a failure's error keeps (each cut to KEPT_CHARS).
const SKIP_MAX: usize = 100;
const SKIP_KEPT: usize = 5;
const KEPT_CHARS: usize = 300;
/// The most of what `agy` said (stderr and skipped lines) a failure's error carries.
const ERROR_CHARS: usize = 1000;
/// What resuming a thread whose record is gone says: worded for continuity::missing, so the turn moves to a new thread.
const MISSING: &str = "No conversation found for this Antigravity thread on this computer";
/// A turn that must continue its saved conversation, which `agy` would not resume.
const LOST: &str = "No conversation found: Antigravity could not resume the saved conversation, so this turn was not sent";
/// A turn that must continue its saved conversation, which `agy` did not say it resumed in time.
const UNCONFIRMED: &str = "No conversation found: Antigravity did not say it resumed the saved conversation, so this turn was not sent";

/// Private scratch for sign-in, readiness and version checks. Turns and the shell
/// commands they run keep the computer's temp folder. Startup clears abandoned checks.
pub fn scratch_root() -> PathBuf {
    scratch_root_in(&std::env::temp_dir())
}

fn scratch_root_in(base: &Path) -> PathBuf {
    // SAFETY: geteuid cannot fail.
    base.join(format!("{}{}", crate::temp_names::AGY, unsafe {
        libc::geteuid()
    }))
}

/// The scratch root, made if missing: a folder (never a link) this runner's user owns, which others may pass through
/// to the folder of their own a start makes there, never list or write.
fn own_scratch(base: &Path) -> Result<PathBuf, String> {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt};
    let root = scratch_root_in(base);
    match std::fs::DirBuilder::new().mode(0o711).create(&root) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(e) => return Err(format!("could not make {}: {e}", root.display())),
    }
    let md = std::fs::symlink_metadata(&root).map_err(|e| e.to_string())?;
    // SAFETY: geteuid cannot fail.
    if !md.is_dir() || md.uid() != unsafe { libc::geteuid() } {
        return Err(format!(
            "{} is not this runner's own folder",
            root.display()
        ));
    }
    std::fs::set_permissions(&root, std::fs::Permissions::from_mode(0o711))
        .map_err(|e| e.to_string())?;
    Ok(root)
}

/// One `agy` start's folder in the scratch root, held while it is in use: a lock file beside it (`<name>.lock`) is
/// locked for as long as this lives, so a sweep (`clear_scratch`, by this runner or another of the same user) never
/// takes a folder a live process still holds. Dropped, the folder and its lock go; a killed process's lock is free, so
/// the next sweep takes what it left.
pub struct Scratch {
    dir: PathBuf,
    lock: PathBuf,
    _held: std::fs::File,
}

impl Scratch {
    pub fn path(&self) -> &Path {
        &self.dir
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
        let _ = std::fs::remove_file(&self.lock);
    }
}

/// Lock `file` for this open file only, without waiting: false when another holds it.
fn lock_now(file: &std::fs::File) -> bool {
    use std::os::fd::AsRawFd;
    // SAFETY: flock on a descriptor this process owns.
    unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) == 0 }
}

/// A new folder for one `agy` start (`what`: a sign-in's `check`) in the scratch root, 0700
/// and, where turns are isolated, the bot user's.
pub fn scratch(what: &str) -> Result<Scratch, String> {
    scratch_in(&std::env::temp_dir(), what)
}

fn scratch_in(base: &Path, what: &str) -> Result<Scratch, String> {
    use std::os::unix::fs::OpenOptionsExt;
    let root = own_scratch(base)?;
    // A sweep can take a lock in the moment between its making and its locking here (a free lock is a leftover to
    // it): then the lock locked here is not the one at its name any more, and a new name is tried.
    for _ in 0..3 {
        let name = format!("{what}-{}", uuid::Uuid::new_v4().simple());
        // The lock first: a folder with no lock beside it is a leftover to any sweep.
        let lock = root.join(format!("{name}.lock"));
        let held = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&lock)
            .map_err(|e| e.to_string())?;
        if !lock_now(&held) || !still_at(&held, &lock) {
            if still_at(&held, &lock) {
                let _ = std::fs::remove_file(&lock);
            }
            continue;
        }
        let scratch = Scratch {
            dir: root.join(&name),
            lock,
            _held: held,
        };
        crate::isolation::mkdir(&scratch.dir, 0o700).map_err(|e| e.to_string())?;
        return Ok(scratch);
    }
    Err(format!("could not lock a folder in {}", root.display()))
}

/// Whether `file` is still the file at `path`, not one a sweep removed from there.
fn still_at(file: &std::fs::File, path: &Path) -> bool {
    use std::os::unix::fs::MetadataExt;
    match (file.metadata(), std::fs::symlink_metadata(path)) {
        (Ok(a), Ok(b)) => (a.dev(), a.ino()) == (b.dev(), b.ino()),
        _ => false,
    }
}

/// At runner start, before any turn: what a killed check, or an earlier release's agy (its TMPDIR, with the runtime it
/// unpacked there), left goes, so it never fills the disk. A folder another live process holds stays.
pub fn clear_scratch() {
    let cleared = clear_scratch_in(&std::env::temp_dir());
    if cleared > 0 {
        log(&format!(
            "antigravity: cleared {cleared} folder(s) a stopped agy left in {}",
            scratch_root().display()
        ));
    }
}

fn clear_scratch_in(base: &Path) -> usize {
    let Ok(root) = own_scratch(base) else {
        return 0;
    };
    let mut cleared = 0;
    for entry in std::fs::read_dir(&root).into_iter().flatten().flatten() {
        let path = entry.path();
        let name = entry.file_name().to_string_lossy().into_owned();
        let lock = match name.strip_suffix(".lock") {
            // A lock whose folder is gone, or not yet made: taken only when free.
            Some(dir) if root.join(dir).exists() => continue,
            Some(_) => path.clone(),
            None => root.join(format!("{name}.lock")),
        };
        // Held while the folder and its lock go, so no one takes the name meanwhile.
        let held = match std::fs::OpenOptions::new().write(true).open(&lock) {
            Ok(f) if lock_now(&f) => Some(f),
            Ok(_) => continue, // a live process holds it
            Err(_) => None,    // no lock: a leftover
        };
        let gone = if path == lock {
            std::fs::remove_file(&path)
        } else {
            match entry.file_type() {
                Ok(t) if t.is_dir() => std::fs::remove_dir_all(&path),
                _ => std::fs::remove_file(&path),
            }
        };
        if held.is_some() && path != lock {
            let _ = std::fs::remove_file(&lock);
        }
        cleared += usize::from(gone.is_ok());
    }
    cleared
}

/// `agy acp` on `home` (its `--gemini-dir`), everything of its own in APP_DATA_DIR there.
pub fn acp_argv(cmd: &[String], home: &str) -> Vec<String> {
    let mut argv = cmd.to_vec();
    argv.extend(["acp", "--gemini-dir", home, "--app-data-dir", APP_DATA_DIR].map(String::from));
    argv
}

/// The environment `agy acp` runs in (T3 Code's antigravityEnvironment): `env` without what would point it at another
/// home, override file-storage / unified-login isolation, or open a browser, then its home, no self-update, unbuffered
/// output and, on Linux, a CA bundle its own Python may not find. Its TMPDIR is the turn's own, as T3 Code's since
/// 30 Nov 2026: the shell commands it runs see the same temp folder as the bot's Claude or Codex turns, and what they
/// leave there outlives the process. A Google sign-in is kept in files of its home, never the keychain or keyring: it
/// sets `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` (required by agy 1.5.16+ and 1.5.30+ unified sessions, T3 Code #55951)
/// alongside `SSH_CONNECTION` for older 1.5 releases. A plan's (`plan`) also goes without any other Google sign-in;
/// any other keeps the computer's own key or Application Default Credentials, and, signed in with one of those, gets
/// neither forced file token storage nor fake `SSH_CONNECTION`.
pub fn acp_env(env: &Env, home: &str, plan: bool) -> Env {
    let t = crate::model_subscriptions::turn_home("antigravity");
    let mut strip: Vec<String> = vec![
        "GEMINI_HOME".into(),
        "BROWSER".into(),
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE".into(),
        "AGY_UNIFIED_LOGIN".into(),
    ];
    if plan {
        strip.extend(t.iter().flat_map(|t| t.strip.iter().map(|k| k.to_string())));
        strip.extend(crate::harness_tools::api_key_env("antigravity"));
    }
    let mut out: Env = env
        .iter()
        .filter(|(k, _)| {
            !strip.contains(*k) && !k.starts_with("AGY_ACP_") && !(plan && k.starts_with("AGY_"))
        })
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    out.extend(crate::harness_tools::env_for("antigravity"));
    for (k, v) in [
        ("GEMINI_HOME", home),
        ("AGY_CLI_DISABLE_AUTO_UPDATE", "true"),
        ("PYTHONUNBUFFERED", "1"),
    ] {
        out.insert(k.into(), v.into());
    }
    if let Some(ca) = ca_bundle(env) {
        out.insert("SSL_CERT_FILE".into(), ca);
    }
    out.insert("AGY_ACP_FORCE_FILE_STORAGE".into(), "1".into());
    if plan {
        out.extend(
            t.iter()
                .flat_map(|t| t.env.iter().map(|(k, v)| (k.to_string(), v.to_string()))),
        );
    } else if auth_method(env, false) == AUTH_METHOD {
        let (fk, fv) = crate::model_subscriptions::CLI_FILE_STORAGE;
        out.insert(fk.into(), fv.into());
        let (k, v) = crate::model_subscriptions::OVER_SSH;
        let own = env.get(k).filter(|v| !v.is_empty());
        out.insert(k.into(), own.map_or(v, String::as_str).into());
    } else {
        out.remove(crate::model_subscriptions::CLI_FILE_STORAGE.0);
        match env.get("SSH_CONNECTION") {
            Some(v) => out.insert("SSH_CONNECTION".into(), v.clone()),
            None => out.remove("SSH_CONNECTION"),
        };
    }
    out
}

/// The method `authenticate` names (T3 Code's authMethod): a plan's is always the Google account's. Any other turn keeps
/// the computer's own sign-in as `env` selects it: a Gemini API key, Google Cloud (its key or its Application Default
/// Credentials), else the Google account.
pub fn auth_method(env: &Env, plan: bool) -> &'static str {
    let set = |k: &str| env.get(k).is_some_and(|v| !v.trim().is_empty());
    if plan {
        AUTH_METHOD
    } else if set("GEMINI_API_KEY") {
        "gemini-api-key"
    } else if [
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "AGY_ADC_AUTH",
    ]
    .iter()
    .any(|k| set(k))
        || env
            .get("GOOGLE_GENAI_USE_VERTEXAI")
            .is_some_and(|v| matches!(v.trim().to_lowercase().as_str(), "1" | "true"))
    {
        "agent-platform"
    } else {
        AUTH_METHOD
    }
}

/// A CA bundle for agy's own Python on Linux, which may look for one where this distribution has none, unless `env`
/// names one already.
fn ca_bundle(env: &Env) -> Option<String> {
    if !cfg!(target_os = "linux")
        || env.contains_key("SSL_CERT_FILE")
        || env.contains_key("SSL_CERT_DIR")
    {
        return None;
    }
    env.get("NIX_SSL_CERT_FILE")
        .cloned()
        .into_iter()
        .chain(
            [
                "/etc/ssl/certs/ca-bundle.crt",
                "/etc/ssl/certs/ca-certificates.crt",
                "/etc/pki/tls/certs/ca-bundle.crt",
                "/etc/ssl/cert.pem",
            ]
            .map(String::from),
        )
        .find(|p| Path::new(p).is_absolute() && Path::new(p).exists())
}

/// `initialize`'s parameters: Tico reads and writes files itself and runs no terminal for agy.
pub fn initialize_params() -> Value {
    let mut params = acp::initialize();
    params["clientCapabilities"]["terminal"] = json!(false);
    params["clientInfo"] =
        json!({"name": "tico", "title": "Tico", "version": env!("CARGO_PKG_VERSION")});
    params
}

/// How many models a session offers: its `model` config option's values, else ACP's `models` list.
pub fn models(session: &Value) -> usize {
    match option(&session["configOptions"], |o| o["id"] == "model") {
        Some(o) => values(o).len(),
        None => session["models"]["availableModels"]
            .as_array()
            .map_or(0, Vec::len),
    }
}

/// The values a select config option offers, its groups' included.
fn values(option: &Value) -> Vec<String> {
    option["options"]
        .as_array()
        .into_iter()
        .flatten()
        .flat_map(|o| match o.get("options").and_then(Value::as_array) {
            Some(group) => group.clone(),
            None => vec![o.clone()],
        })
        .filter_map(|o| o["value"].as_str().map(String::from))
        .collect()
}

fn option(options: &Value, which: impl Fn(&Value) -> bool) -> Option<&Value> {
    options
        .as_array()?
        .iter()
        .find(|o| o["type"] == "select" && which(o))
}

/// The model and effort a turn asks for: effort high unless set; a model id that names an effort (`gemini-4-neon-low`)
/// takes this turn's in its place. Any one-word effort goes through, so a level a newer runner reported (and the server
/// then offers, backend/harness_models.py) runs here too; agy itself refuses one it does not take.
fn model_effort(settings: &Settings, effort: Option<&str>) -> Result<(String, String), HostError> {
    let model = settings
        .model
        .clone()
        .filter(|m| !m.is_empty())
        .unwrap_or_else(|| DEFAULT_MODEL.into());
    let effort = effort
        .filter(|e| !e.is_empty())
        .or(settings.effort.as_deref().filter(|e| !e.is_empty()))
        .unwrap_or(DEFAULT_EFFORT);
    if !is_word(effort) {
        return Err(failed("Unsupported Antigravity effort"));
    }
    let base = EFFORTS
        .iter()
        .chain(std::iter::once(&effort))
        .find_map(|e| model.strip_suffix(&format!("-{e}")))
        .unwrap_or(&model);
    Ok((base.to_string(), effort.to_string()))
}

fn is_word(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= 20
        && text
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
}

/// The models `agy models` prints (`gemini-4-neon-high<TAB>Gemini 4 Neon (High)`, one a line, after a
/// "Fetching available models..." line) as `{slug, efforts, default_effort, display_name}` rows: one row per model, its
/// levels gathered from the ids that end in one of EFFORTS, in that order; an id ending in another word is its own
/// model. Other lines are skipped; a list past MAX_LISTED is none, since a cut list would hide models.
pub fn listed_models(text: &str) -> Vec<Value> {
    let mut rows: Vec<(String, Vec<&str>, Option<String>)> = vec![];
    for line in text.lines() {
        let line = line.trim();
        let (id, name) = line
            .split_once(char::is_whitespace)
            .map_or((line, ""), |(id, name)| (id, name.trim()));
        let valid = id.len() <= 80
            && id.starts_with(|c: char| c.is_ascii_lowercase())
            && id
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '.');
        if !valid {
            continue;
        }
        let (base, effort) = EFFORTS
            .iter()
            .find_map(|e| id.strip_suffix(&format!("-{e}")).map(|b| (b, Some(*e))))
            .unwrap_or((id, None));
        // "Gemini 4 Neon (High)" names the model at one level: the model's own name is what precedes it.
        let name = match effort {
            Some(e) => name
                .strip_suffix(')')
                .and_then(|n| n.rsplit_once(" ("))
                .filter(|(_, level)| level.eq_ignore_ascii_case(e))
                .map_or(name, |(n, _)| n.trim()),
            None => name,
        };
        let name = Some(name).filter(|n| !n.is_empty() && n.chars().count() <= 80);
        let at = match rows.iter().position(|(slug, _, _)| slug == base) {
            Some(at) => at,
            None => {
                rows.push((base.to_string(), vec![], None));
                rows.len() - 1
            }
        };
        let row = &mut rows[at];
        if let Some(e) = effort.filter(|e| !row.1.contains(e)) {
            row.1.push(e);
        }
        if row.2.is_none() {
            row.2 = name.map(String::from);
        }
    }
    if rows.len() > MAX_LISTED {
        return vec![];
    }
    rows.into_iter()
        .map(|(slug, mut efforts, name)| {
            efforts.sort_by_key(|e| EFFORTS.iter().position(|k| k == e));
            let default = efforts.contains(&DEFAULT_EFFORT).then_some(DEFAULT_EFFORT);
            json!({"slug": slug, "efforts": efforts, "default_effort": default, "display_name": name})
        })
        .collect()
}

/// A resumed conversation whose options agy did not name, and whose model and effort it then did not confirm.
const UNLISTED: &str = "Antigravity resumed the conversation without its model list, and the bot's model and effort could not be confirmed. The next turn opens the conversation again.";

/// The value to set the session's `model` option to for `model` at `effort` (T3 Code's
/// applyAntigravityAcpModelSelection): the model when listed, else its id with the effort when that is (an older agy
/// lists them so); None when it is current or the session offers no choice. Err when the account does not have it.
pub(crate) fn model_value(
    options: &Value,
    model: &str,
    effort: &str,
) -> Result<Option<String>, String> {
    let Some(o) = option(options, |o| o["id"] == "model") else {
        return Ok(None);
    };
    let listed = values(o);
    let legacy = format!("{model}-{effort}");
    let want = if listed.iter().any(|v| v == model) {
        model.to_string()
    } else if listed.contains(&legacy) {
        legacy
    } else {
        return Err(format!("Antigravity model '{model}' is unavailable for this Google account. Select an available model."));
    };
    Ok((o["currentValue"].as_str() != Some(want.as_str())).then_some(want))
}

/// Whether the session's options say it runs on `model` at `effort`: that model with that thinking level, or the
/// model id that names the effort (`model_value`'s older agy).
fn settings_held(options: &Value, model: &str, effort: &str) -> bool {
    let current = |o: Option<&Value>| o.and_then(|o| o["currentValue"].as_str().map(String::from));
    let now = current(option(options, |o| o["id"] == "model"));
    let level = current(option(options, |o| o["category"] == "thought_level"));
    (now.as_deref() == Some(model) && level.as_deref() == Some(effort))
        || now == Some(format!("{model}-{effort}"))
}

/// The id of the session's thinking level option (`thought_level`, offered for the current model only) to set to
/// `effort`: None when there is none, it does not offer `effort`, or that is current.
pub(crate) fn effort_option(options: &Value, effort: &str) -> Option<String> {
    let o = option(options, |o| o["category"] == "thought_level")?;
    (values(o).iter().any(|v| v == effort) && o["currentValue"].as_str() != Some(effort))
        .then(|| text_of(&o["id"]))
}

/// The `mcpServers` a session of agy's is opened with, as T3 Code passes them (AcpSessionRuntime's sessionMcpServers,
/// adapter.ts's acpMcpContext): Tico's own tools as a stdio server (`clients/hubmcp.py`, the hub's tools over the
/// turn's credential), which every ACP agent takes and agy 1.5.16 advertises nothing beyond, then the bot's servers
/// (ACP's names) of the transports agy says it takes (`mcpCapabilities`) only. The hub
/// server reads HUB_TOKEN from the token file agy itself reads (`token`, crate::warm), so a kept session's server
/// follows each turn's lease and the token itself is never in the request. Nothing in the operator's own agy
/// configuration is read or written.
fn servers(settings: &Settings, init: &Value, token: Option<&Path>) -> Value {
    let caps = &init["agentCapabilities"]["mcpCapabilities"];
    let taken: Vec<Value> = settings
        .mcp_servers
        .iter()
        .filter(|s| caps[text_of(&s["transport"]).as_str()] == true)
        .cloned()
        .collect();
    let mut env = super::bot_env(settings);
    // hub_mcp_server's own test (an empty token is none) before the token becomes the file's name.
    let held = env.get("HUB_TOKEN").is_some_and(|t| !t.is_empty());
    if let (Some(file), true) = (token, held) {
        env.insert("HUB_TOKEN".into(), format!("tico-file:{}", file.display()));
    }
    let hub = super::hub_mcp_server(&env).map(|hub| {
        let mut vars: Vec<Value> = hub["env"]
            .as_object()
            .into_iter()
            .flatten()
            .map(|(k, v)| json!({"name": k, "value": v}))
            .collect();
        // The CA bundle agy is started with (acp_env), so the server reaches an https hub wherever agy does.
        let ca = ["SSL_CERT_FILE", "SSL_CERT_DIR"]
            .into_iter()
            .filter_map(|k| env.get(k).filter(|v| !v.is_empty()).map(|v| (k, v.clone())))
            .collect::<Vec<_>>();
        let ca = if ca.is_empty() {
            ca_bundle(&env).map(|f| ("SSL_CERT_FILE", f)).into_iter().collect()
        } else {
            ca
        };
        vars.extend(ca.into_iter().map(|(k, v)| json!({"name": k, "value": v})));
        json!({"name": crate::mcp::TICO_SERVER, "command": hub["command"], "args": hub["args"], "env": vars})
    });
    let mut out: Vec<Value> = hub.into_iter().collect();
    out.extend(crate::mcp::acp_config(&taken, &settings.env));
    json!(out)
}

/// Shared network-transport failure markers for OAuth / Google endpoints (Orca #69067).
pub(crate) fn is_network_transport_error(message: &str) -> bool {
    let lower = message.to_ascii_lowercase();
    [
        "no such host",
        "dial tcp",
        "connection refused",
        "i/o timeout",
        "network is unreachable",
        "temporary failure in name resolution",
        "tls: ",
    ]
    .iter()
    .any(|needle| lower.contains(needle))
}

/// Transient OAuth / Google network or 5xx errors in ACP replies (requiring an OAuth/Google context so a local MCP
/// server's `connection refused` or 503 is never misreported as "could not reach Google").
fn is_oauth_network_error(message: &str) -> bool {
    let lower = message.to_ascii_lowercase();
    let oauth_ctx = [
        "oauth",
        "googleapis",
        "accounts.google",
        "token refresh",
        "token exchange",
    ]
    .iter()
    .any(|ctx| lower.contains(ctx));
    if !oauth_ctx {
        return false;
    }
    is_network_transport_error(message)
        || [
            "500 internal server error",
            "502 bad gateway",
            "503 service unavailable",
            "504 gateway timeout",
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "status 502",
            "status 503",
            "status 504",
        ]
        .iter()
        .any(|needle| lower.contains(needle))
}

/// Full ACP error text (message + data) in memory only, for classification. Never emitted raw.
fn acp_error_all(error: &Value) -> String {
    let message = error["message"].as_str().unwrap_or_default();
    let data = error.get("data").map(|d| match d {
        Value::String(d) => d.clone(),
        d => d.to_string(),
    });
    format!("{message} {}", data.unwrap_or_default())
}

/// Whether an ACP error (message or data) is a transient OAuth / transport network failure (Orca #69067).
fn is_acp_network_error(error: &Value) -> bool {
    is_oauth_network_error(&acp_error_all(error))
}

/// A sign-in agy has not got (T3 Code's isAntigravitySignInRequiredError): `Authentication required` (-32000) unless
/// it is an OAuth DNS/network error (Orca #69067), or the 1.5 CLI's -32603 when it has no sign-in and no browser.
fn signed_out(error: &Value) -> bool {
    if is_acp_network_error(error) {
        return false;
    }
    let message = error["message"].as_str().unwrap_or_default();
    match error["code"].as_i64() {
        Some(-32000) => true,
        Some(-32603) => message.starts_with("No browser is available here"),
        _ => false,
    }
}

/// What agy said refusing a request: its message, scrubbed of credentials and bounded, never its `data` as it is. The
/// data is read in memory only, for a network failure, usage limit, or sign-in agy has not got
/// (hosts::is_auth_rejected_on), which the text then names.
fn said(error: &Value, scrub: &crate::redact::Redactor) -> String {
    if is_acp_network_error(error) {
        return "Antigravity could not reach Google (network error)".into();
    }
    let message = error["message"].as_str().unwrap_or_default();
    let text: String = crate::run_diagnostics::safe(message.trim(), scrub)
        .chars()
        .take(ERROR_CHARS)
        .collect();
    let text = if text.is_empty() {
        format!("error {}", error["code"])
    } else {
        text
    };
    let all = acp_error_all(error);
    let auth = |t: &str| super::is_auth_rejected_on("antigravity", t);
    if (signed_out(error) || auth(&all)) && !auth(&text) {
        format!("Authentication required: {text}")
    } else if is_limit(&all) && !is_limit(&text) {
        format!("Antigravity usage limit: {text}")
    } else {
        text
    }
}

/// The turn's native session log (T3 Code's AntigravityTurnOutcome): agy records each step of `session`'s conversation
/// in it, an error it streams as chat text and ends with `end_turn` among them.
pub(crate) fn session_log(home: &str, session: &str) -> PathBuf {
    Path::new(home)
        .join(APP_DATA_DIR)
        .join("conversations")
        .join(format!("{session}.db"))
}

/// `read` on the session log's `steps` table, read only: Some(None) when it has no such table yet, None when the log
/// is not a plain file (a link could be another session's) or cannot be read.
fn steps<T>(
    log: &Path,
    read: impl FnOnce(&rusqlite::Connection) -> rusqlite::Result<T>,
) -> Option<Option<T>> {
    use rusqlite::OpenFlags;
    if !std::fs::symlink_metadata(log).ok()?.is_file() {
        return None;
    }
    let db = rusqlite::Connection::open_with_flags(
        log,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .ok()?;
    db.busy_timeout(Duration::from_millis(100)).ok()?;
    let tables: i64 = db
        .query_row(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'steps'",
            [],
            |r| r.get(0),
        )
        .ok()?;
    if tables == 0 {
        return Some(None);
    }
    read(&db).ok().map(Some)
}

/// The log's last step before the prompt: -1 when there is no log yet (a conversation agy begins with this turn); None
/// when it cannot be read, and only the prompt's typed answer counts, so no earlier step is taken for this turn's.
pub(crate) fn last_step(log: &Path) -> Option<i64> {
    match std::fs::symlink_metadata(log) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Some(-1),
        Err(_) => return None,
        Ok(_) => {}
    }
    let last = steps(log, |db| {
        db.query_row("SELECT coalesce(max(idx), -1) FROM steps", [], |r| r.get(0))
    })?;
    Some(last.unwrap_or(-1))
}

/// What the prompt's last step says when it records an error, and whether the model answered in a step before it:
/// steps after `before` only, so never an earlier turn's.
pub(crate) fn step_error(log: &Path, before: i64) -> Option<(String, bool)> {
    use rusqlite::types::Value as Sql;
    let (kind, payload, answered) = steps(log, |db| {
        // One snapshot for both reads, so a model step agy writes meanwhile is never taken for one before the error.
        let tx = db.unchecked_transaction()?;
        let (kind, payload) = tx.query_row(
            "SELECT step_type, substr(step_payload, 1, ?1) FROM steps WHERE idx > ?2 ORDER BY idx DESC LIMIT 1",
            rusqlite::params![ERROR_PAYLOAD, before],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Sql>(1)?)),
        )?;
        let answered = tx.query_row(
            "SELECT EXISTS (SELECT 1 FROM steps WHERE idx > ?1 AND step_type = ?2)",
            rusqlite::params![before, ANSWER_STEP],
            |r| r.get::<_, bool>(0),
        )?;
        Ok((kind, payload, answered))
    })??;
    (kind == ERROR_STEP).then(|| {
        let text = match payload {
            Sql::Text(t) => t,
            Sql::Blob(b) => String::from_utf8_lossy(&b).into_owned(),
            _ => String::new(),
        };
        (text, answered)
    })
}

/// The reset an error step names (T3 Code's resetAtFrom), as `2026-11-09T01:05:00Z`: its quotaResetTimeStamp when that
/// is a real time, else the first delay of quotaResetDelay, retryDelay (a plain rate limit's google.rpc.RetryInfo) and
/// Antigravity 1.5's "Resets in 4m42s" in the message, from `now` (epoch seconds). None when it names none. Each field
/// is read in the Go-map form (`quotaResetDelay:3600s`) and the HTTP JSON body's (`"quotaResetDelay": "3600s"`).
fn reset_at(text: &str, now: f64) -> Option<String> {
    use regex::Regex;
    use std::sync::OnceLock;
    static R: OnceLock<[Regex; 5]> = OnceLock::new();
    let [stamp, quota_delay, retry_delay, resets_in, part] = R.get_or_init(|| {
        let duration = r"((?:\d{1,9}(?:\.\d{1,9})?(?:ns|us|µs|μs|ms|h|m|s)){1,6})";
        [
            Regex::new(&format!(
                r"\bquotaResetTimeStamp{FIELD}(\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}(?:\.\d{{1,9}})?Z)"
            ))
            .unwrap(),
            // regex has no look-ahead: the duration's end is checked below.
            Regex::new(&format!(r"\bquotaResetDelay{FIELD}{duration}")).unwrap(),
            Regex::new(&format!(r"\bretryDelay{FIELD}{duration}")).unwrap(),
            Regex::new(&format!(r"\bResets in {duration}")).unwrap(),
            Regex::new(r"(\d{1,9}(?:\.\d{1,9})?)(ns|us|µs|μs|ms|h|m|s)").unwrap(),
        ]
    });
    let iso = |epoch: f64| {
        crate::util::iso(&json!(epoch.ceil()))
            .as_str()
            .map(|t| t.replace("+00:00", "Z"))
    };
    if let Some(c) = stamp.captures(text) {
        let named = &c[1];
        let epoch = crate::util::parse_iso(named);
        // A stamp shaped right that names no real time (month 13) does not read back the same, and one already past
        // or further off than any plan's period is of no use: the delay decides.
        let real = iso(epoch.floor()).as_deref().map(|t| &t[..19]) == Some(&named[..19]);
        let ahead = epoch - now;
        if epoch > 0.0 && real && ahead > 0.0 && ahead <= RESET_MAX_S {
            return iso(epoch);
        }
    }
    let seconds = |delay: &str| -> f64 {
        part.captures_iter(delay)
            .map(|c| {
                let unit = match &c[2] {
                    "ns" => 1e-9,
                    "us" | "µs" | "μs" => 1e-6,
                    "ms" => 1e-3,
                    "s" => 1.0,
                    "m" => 60.0,
                    _ => 3600.0,
                };
                c[1].parse::<f64>().unwrap_or(0.0) * unit
            })
            .sum()
    };
    // The first delay that is usable: never one of no time, nor one past any plan's period (the server's hold falls
    // back to its backoff when none is), so a quota delay of 0s gives way to a retry's.
    [quota_delay, retry_delay, resets_in]
        .into_iter()
        .filter_map(|r| {
            let c = r.captures(text)?;
            let m = c.get(1).unwrap();
            let mut next = text[m.end()..].chars();
            let ended = match next.next() {
                None => true,
                Some('.') => !next.next().is_some_and(|d| d.is_ascii_digit()),
                Some(ch) => !(ch.is_alphanumeric() || ch == '_'),
            };
            ended.then(|| seconds(m.as_str()))
        })
        .find(|s| *s > 0.0 && *s <= RESET_MAX_S)
        .and_then(|s| iso(now + s))
}

/// The quota failure, with the reset it names when there is one: the server holds the login until then
/// (backend/login_holds.py `reset_from_text`).
fn quota_failure(reset: Option<String>) -> String {
    match reset {
        Some(at) => format!("{QUOTA}; it resets at {at}"),
        None => QUOTA.into(),
    }
}

/// The model API's error in what an error step says: its HTTP code, message and status name.
fn api_error(text: &str) -> Option<(String, String, String)> {
    use regex::Regex;
    use std::sync::OnceLock;
    static R: OnceLock<[Regex; 2]> = OnceLock::new();
    let [api, status] = R.get_or_init(|| {
        [
            // The Go harness's rendering of a Google API error.
            Regex::new(r"(?s)Error (\d{3}), Message: (.+?), Status: ([A-Z_]+|\d{3}[^,\n]*)")
                .unwrap(),
            // Antigravity 1.5 with a Google account: "STATUS (code NNN): message".
            Regex::new(r"(?:^|[^A-Z_])([A-Z_]+) \(code (\d{3})\): ([^\x00-\x1f\x7f]+)").unwrap(),
        ]
    });
    match (api.captures(text), status.captures(text)) {
        (Some(c), _) => Some((c[1].to_string(), c[2].to_string(), c[3].to_string())),
        (None, Some(c)) => Some((c[2].to_string(), c[3].to_string(), c[1].to_string())),
        (None, None) => None,
    }
}

/// An error step that is the edge losing the model's answer (T3 Code's transientNotFound): a 404 after the model
/// answered in this prompt. agy is told to continue rather than the turn failing.
fn lost_answer(text: &str, answered: bool) -> bool {
    answered && api_error(text).is_some_and(|(code, _, _)| code == "404")
}

/// A Google API error detail's field separator, in the Go-map form (`reason:QUOTA_EXHAUSTED`) or the HTTP JSON body's
/// (`"reason": "QUOTA_EXHAUSTED"`, pretty-printed or compact), as T3 Code reads both.
const FIELD: &str = r#""?\s{0,8}:\s{0,8}"?"#;

/// Google Cloud Code API's structured quota exhaustion marker in Antigravity session error steps / ACP error payloads.
fn quota_exhausted_re() -> &'static regex::Regex {
    use std::sync::OnceLock;
    static R: OnceLock<regex::Regex> = OnceLock::new();
    R.get_or_init(|| regex::Regex::new(&format!(r"\breason{FIELD}QUOTA_EXHAUSTED\b")).unwrap())
}

/// A reply chunk that is wholly agy's own notice that the account or model ran out of quota, which agy may send as the
/// answer's text and end the prompt as if it succeeded: "⚠ Individual quota reached. Please upgrade your subscription to
/// increase your limits. Resets in 2h30m0s." (Orca's isAntigravityQuotaNotice). Only these leads are agy's, on one line
/// of at most 2048 characters: other warning prose naming a quota is the model's.
pub(crate) fn quota_notice(text: &str) -> bool {
    use std::sync::OnceLock;
    static R: OnceLock<regex::Regex> = OnceLock::new();
    let lead = R.get_or_init(|| {
        regex::Regex::new(concat!(
            r"^\x{26a0} (?:(?:Individual|Third-party|Weekly) quota reached",
            r"|(?:5-hour|Weekly) (?:third-party )?(?:(?:usage|quota) )?limit reached",
            r"|(?:Third-party (?:usage|quota)|Usage|Quota) limit reached",
            r"|You have exhausted your (?:quota|capacity) on this model",
            r"|Your organization's prepaid balance is insufficient",
            r"|Your AI credits balance is too low to continue)\b",
        ))
        .unwrap()
    });
    let line = text.trim();
    text.len() <= 2048 && !line.contains('\n') && lead.is_match(line)
}

/// Shared classification for a parsed Google / Antigravity HTTP error (`code`, `name`):
/// - `429` / `RESOURCE_EXHAUSTED` with quota or a reset -> `usage_limit` / `api_error_429` (shared login hold).
/// - `429` / `RESOURCE_EXHAUSTED` that is temporary capacity only (`is_capacity`: no quota or reset named; a
///   google.rpc.RetryInfo hint beside it is the provider's, not the login's) -> `usage_limit` /
///   `api_error_529` with `capacity: true` (matches `hosts::failure::claude`, never falsely parking a shared plan or
///   overriding `drive.rs`'s `capacity && acted` continuation).
/// - `401` / `UNAUTHENTICATED` -> `permission_error` / `api_error_401`.
/// - Anything else (503, 500, 404, ...) -> unclassified plain failure.
fn classify_api_error(
    code: &str,
    name: &str,
    text: String,
    raw: &str,
    now: f64,
    append_reset: bool,
) -> Failure {
    if code == "429" || name == "RESOURCE_EXHAUSTED" {
        if super::is_capacity(raw) {
            return Failure::capacity_limit(text);
        }
        let reset = reset_at(raw, now);
        let text = match &reset {
            Some(at) if append_reset => format!("{text}; it resets at {at}"),
            _ => text,
        };
        return Failure::usage_limit(text, reset);
    }
    if code == "401" || name == "UNAUTHENTICATED" {
        return Failure::auth_error(text, "api_error_401");
    }
    text.into()
}

/// An anchored agy CLI error line (`Error: STATUS (code NNN): ...` or `Error: Error NNN, Message: ...`), ignoring
/// unanchored child-process/MCP stderr noise.
fn cli_line_error(line: &str) -> Option<(String, String, String)> {
    let rest = line.trim().strip_prefix("Error:")?.trim();
    api_error(rest)
}

/// A failure from what an error step says (T3 Code's turnFailure): quota exhaustion, broken thinking signature,
/// Google account verification (with its link, scrubbed of known secrets only), or the model API's own message and
/// status (a 404 before the model answered names a model the account cannot use). When ACP returned `stopReason:
/// "refusal"`, specific non-quota step errors (verification, 401, 5xx) still win; quota/429 or an unparsed step
/// reports `QUOTA` with its reset. Structured `usage_limit` / `api_error_429` and `permission_error` / `api_error_401`
/// fields travel to `backend/login_holds.py` so pools rotate off spent or revoked plans.
fn step_failure(
    text: &str,
    answered: bool,
    refused: bool,
    now: f64,
    scrub: &crate::redact::Redactor,
) -> Failure {
    use regex::Regex;
    use std::sync::OnceLock;
    static BROKEN_RE: OnceLock<Regex> = OnceLock::new();
    let broken = BROKEN_RE.get_or_init(|| {
        // The model refuses a thinking block saved without a valid signature. It sits in agy's own history, so every
        // later prompt in that conversation fails the same way (T3 Code's INVALID_THINKING_SIGNATURE).
        Regex::new(r"\bmessages\.\d+\.content\.\d+(?:\.thinking\.signature: Field required|: Invalid `signature` in `thinking` block)").unwrap()
    });
    if quota_exhausted_re().is_match(text) {
        let reset = reset_at(text, now);
        return Failure::usage_limit(quota_failure(reset.clone()), reset);
    }
    if broken.is_match(text) {
        return BROKEN.into();
    }
    if let Some(link) = verification(text) {
        return Failure {
            text: VERIFY.into(),
            verify: Some(scrub.scrub_text(&link).into_owned()),
            ..Failure::default()
        };
    }
    if let Some((code, message, name)) = api_error(text) {
        if refused && (code == "429" || name == "RESOURCE_EXHAUSTED") {
            let reset = reset_at(text, now);
            return Failure::usage_limit(quota_failure(reset.clone()), reset);
        }
        let unknown = if code == "404" && !answered {
            "the model is unknown or not allowed for this account: "
        } else {
            ""
        };
        let bounded = |text: &str, most: usize| -> String {
            crate::run_diagnostics::safe(text.trim(), scrub)
                .chars()
                .take(most)
                .collect()
        };
        let said = format!(
            "Antigravity stopped this turn: HTTP {code} {}: {unknown}{}",
            bounded(&name, KEPT_CHARS),
            bounded(&message, ERROR_CHARS)
        );
        return classify_api_error(&code, &name, said, text, now, true);
    }
    if refused {
        let reset = reset_at(text, now);
        return Failure::usage_limit(quota_failure(reset.clone()), reset);
    }
    "Antigravity stopped this turn because of an error".into()
}

/// A turn the Cloud Code API refused until a person verifies the Google account agy signs in with: worded as a sign-in
/// agy has not got (hosts::is_auth_rejected_on), so this login takes no more work here and the turn is not retried, and
/// the server asks a person to verify it with the link the failure carries (backend/reconnects.py `verify_needed`).
const VERIFY: &str = "Authentication required: verify the Google account Antigravity signs in with, then retry this turn (VALIDATION_REQUIRED)";

/// The longest verification link passed on (backend/reconnects.py LINK_CHARS).
const LINK_CHARS: usize = 2048;

/// A turn's failure: its words, optional structured failure classification (shared rate-limit / auth holds in
/// `backend/login_holds.py`), and when the Google account must be verified first (`verification`), the link to do it
/// at ("" when agy gave none on a Google host).
#[derive(Debug, Default)]
struct Failure {
    text: String,
    verify: Option<String>,
    class: Option<&'static str>,
    code: Option<&'static str>,
    resets_at: Option<String>,
    capacity: bool,
    retryable: Option<bool>,
}

impl Failure {
    fn usage_limit(text: String, resets_at: Option<String>) -> Failure {
        Failure {
            text,
            class: Some(super::failure::USAGE_LIMIT),
            code: Some("api_error_429"),
            resets_at,
            capacity: false,
            retryable: Some(true),
            verify: None,
        }
    }

    fn capacity_limit(text: String) -> Failure {
        Failure {
            text,
            class: Some(super::failure::USAGE_LIMIT),
            code: Some("api_error_529"),
            resets_at: None,
            capacity: true,
            retryable: Some(true),
            verify: None,
        }
    }

    fn auth_error(text: String, code: &'static str) -> Failure {
        Failure {
            text,
            class: Some(super::failure::PERMISSION_ERROR),
            code: Some(code),
            retryable: Some(false),
            ..Failure::default()
        }
    }

    fn apply_fields(&self, fields: &mut Value) {
        if let Some(class) = self.class {
            fields["class"] = json!(class);
            if class == super::failure::USAGE_LIMIT {
                fields["capacity"] = json!(self.capacity);
            }
        }
        if let Some(code) = self.code {
            fields["code"] = json!(code);
        }
        if let Some(retryable) = self.retryable {
            fields["retryable"] = json!(retryable);
        }
        if let Some(resets_at) = &self.resets_at {
            fields["resets_at"] = json!(resets_at);
        }
        if let Some(link) = &self.verify {
            fields["verify_url"] = json!(link);
        }
    }
}

impl From<String> for Failure {
    fn from(text: String) -> Failure {
        Failure {
            text,
            ..Failure::default()
        }
    }
}

impl From<&str> for Failure {
    fn from(text: &str) -> Failure {
        text.to_string().into()
    }
}

/// The JSON object `text` starts with, by its braces outside strings: None when it is cut short.
fn balanced(text: &str) -> Option<&str> {
    let (mut depth, mut string, mut escaped) = (0usize, false, false);
    for (i, b) in text.bytes().enumerate() {
        if string {
            match b {
                _ if escaped => escaped = false,
                b'\\' => escaped = true,
                b'"' => string = false,
                _ => {}
            }
            continue;
        }
        match b {
            b'"' => string = true,
            b'{' => depth += 1,
            b'}' => {
                depth = depth.checked_sub(1)?;
                if depth == 0 {
                    return Some(&text[..=i]);
                }
            }
            _ => {}
        }
    }
    None
}

/// Whether `link` is an https link on Google's own host (google.com or a subdomain), with no user part, port or
/// spaces, short enough to pass on: the only verification link a person is asked to open.
fn google_link(link: &str) -> bool {
    let Ok(url) = url::Url::parse(link) else {
        return false;
    };
    link.len() <= LINK_CHARS
        && !link.chars().any(|c| c.is_whitespace() || c.is_control())
        && url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
        && url
            .host_str()
            .is_some_and(|h| h == "google.com" || h.ends_with(".google.com"))
}

/// A 403 the Cloud Code API answers when the Google account must be verified (T3 Code's verificationErrorInfo, from
/// the HTTP body agy attaches to the error step): Some with its `validation_url` when an `{"error": ...}` object in
/// `text` is that refusal, Some("") when it carries no https link on a Google host (`google_link`), else None.
fn verification(text: &str) -> Option<String> {
    use regex::Regex;
    use std::sync::OnceLock;
    static START: OnceLock<Regex> = OnceLock::new();
    let start = START.get_or_init(|| Regex::new(r#"\{\s*"error"\s*:"#).unwrap());
    for found in start.find_iter(text) {
        let Some(body) = balanced(&text[found.start()..])
            .and_then(|object| serde_json::from_str::<Value>(object).ok())
        else {
            continue;
        };
        let error = &body["error"];
        if error["code"] != 403 || error["status"] != "PERMISSION_DENIED" {
            continue;
        }
        let info = error["details"].as_array().into_iter().flatten().find(|d| {
            d["@type"] == "type.googleapis.com/google.rpc.ErrorInfo"
                && d["domain"] == "cloudcode-pa.googleapis.com"
                && d["reason"] == "VALIDATION_REQUIRED"
        });
        if let Some(info) = info {
            let link = info["metadata"]["validation_url"].as_str();
            return Some(
                link.filter(|l| google_link(l))
                    .unwrap_or_default()
                    .to_string(),
            );
        }
    }
    None
}

/// Whether a tool call launches a child agent (T3 Code's classifyAntigravitySubagentToolCall): `invoke_subagent` or
/// `start_subagent`, or `swarm` with the action `add`; never an MCP server's tool of that name.
fn launches_child(u: &Value) -> bool {
    if u["kind"].as_str().is_some_and(|k| k != "other") || u["_meta"]["is_mcp_tool_call"] == true {
        return false;
    }
    let title = u["title"].as_str().unwrap_or_default().trim();
    let swarm = &u["_meta"]["antigravity"]["swarm"];
    let named = swarm["tool"]
        .as_str()
        .filter(|t| ["swarm", "post_message", "read_board", "swarm_wait"].contains(t));
    let legacy = ["swarm", "post_message", "read_board", "swarm_wait"]
        .into_iter()
        .find(|t| {
            [
                format!("Running {t}"),
                format!("Run {t}?"),
                format!("Run {t}"),
            ]
            .contains(&title.to_string())
        });
    if let Some(tool) = named.or(legacy) {
        let action = swarm["action"]
            .as_str()
            .map(str::trim)
            .filter(|a| !a.is_empty())
            .or_else(|| u["rawInput"]["action"].as_str().map(str::trim));
        return tool == "swarm" && action.is_some_and(|a| a.eq_ignore_ascii_case("add"));
    }
    [
        "Running start_subagent",
        "Run start_subagent?",
        "Running invoke_subagent",
        "Run invoke_subagent?",
        "Run invoke_subagent",
    ]
    .contains(&title)
}

/// What a prompt agy said nothing on for `quiet` fails with.
fn silent(quiet: Duration) -> String {
    let minutes = (quiet.as_secs() / 60).max(1);
    let unit = if minutes == 1 { "minute" } else { "minutes" };
    format!("{SILENT} {minutes} {unit}, so the turn was stopped and Antigravity restarted. Send a message to continue")
}

/// What a stop reason that ends the turn unfinished means, as the turn's failure: None for `end_turn` and `cancelled`.
fn stopped(stop: &str) -> Option<Failure> {
    match stop {
        "refusal" => Some(Failure::usage_limit(QUOTA.into(), None)),
        "error" => Some("Antigravity stopped: error".into()),
        "max_tokens" => {
            Some("Antigravity stopped: the answer reached the model's output token limit".into())
        }
        "max_turn_requests" => {
            Some("Antigravity stopped: the turn reached its limit of model requests".into())
        }
        _ => None,
    }
}

/// Python's `str(uuid.UUID(text))`: the canonical lower-case hyphenated form, or None when it is no uuid.
fn canonical(text: &str) -> Option<String> {
    uuid::Uuid::parse_str(text.trim())
        .ok()
        .map(|u| u.hyphenated().to_string())
}

/// A conversation id agy names: a uuid in its canonical form, else a plain token as it is.
pub(crate) fn conversation(text: &str) -> Option<String> {
    canonical(text).or_else(|| {
        let t = text.trim();
        (!t.is_empty()
            && t.len() <= 128
            && t.chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_'))
        .then(|| t.to_string())
    })
}

/// A prompt's own usage: this turn's, however long the conversation, as input, output and cached. agy's input leaves out
/// what it read from the cache, which Tico's input counts.
fn usage(result: &Value) -> (i64, i64, i64) {
    let (input, cached, _, output) = acp::usage(result, count);
    (input, output, cached)
}

/// A usage count (super::int_of), never below 0.
fn count(v: &Value) -> i64 {
    super::int_of(v).max(0)
}

/// `error`, followed by the last ERROR_CHARS of what agy `said` (stderr, skipped lines) when it said anything.
fn with_said(error: &str, said: &str) -> String {
    if said.is_empty() {
        return error.to_string();
    }
    let skip = said.chars().count().saturating_sub(ERROR_CHARS);
    format!("{error}: {}", said.chars().skip(skip).collect::<String>())
}

/// The turn's `--gemini-dir`: its plan's home, else the bot's own `~/.gemini`.
fn home_for(settings: &Settings) -> Result<String, HostError> {
    if let Some(home) = &settings.plan_home {
        return Ok(home.clone());
    }
    settings
        .env
        .get("HOME")
        .cloned()
        .or_else(|| std::env::var("HOME").ok())
        .filter(|h| !h.is_empty())
        .map(|h| Path::new(&h).join(".gemini").display().to_string())
        .ok_or_else(|| failed("Antigravity needs a HOME"))
}

/// A running `agy`, owned by the shared process owner (super::own_with_before_reap): its exit code once reaped.
#[derive(Clone)]
struct Proc {
    stopper: super::Stopper,
    exited: watch::Receiver<Option<i32>>,
    /// The `lease-token` file it reads HUB_TOKEN from, blanked before terminating.
    lease: Arc<crate::warm::LeaseToken>,
    /// Detached children carrying `TICO_TURN_MARK` or tracked ancestry, swept once `agy` exits.
    sweep: Arc<Mutex<Option<crate::turn_sweep::Turn>>>,
}

impl Proc {
    /// Unless it has gone: blank `lease-token`, then SIGTERM to the group, SIGKILL after STOP_GRACE (or immediately if
    /// blanking failed).
    fn terminate(&self) {
        if self.exited.borrow().is_none() {
            self.stopper.terminate(self.lease.revoke());
        }
    }

    async fn sweep_leftovers(&self) {
        let target = self.sweep.lock().unwrap_or_else(|p| p.into_inner()).take();
        if let Some(target) = target {
            let _ = crate::turn_sweep::finish(target, "antigravity", None).await;
        }
    }

    /// `terminate`, then until it has gone, then sweep any detached children (`turn_sweep::finish`): whatever it was
    /// given (its home, the turn's folder) is not removed while it runs, and detached daemons cannot outlive it.
    async fn reap(&self) {
        let tracking = self
            .sweep
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .as_ref()
            .and_then(|s| s.tracking.clone());
        if let Some(tracking) = tracking {
            let _ = tokio::time::timeout(
                Duration::from_millis(250),
                tokio::task::spawn_blocking(move || crate::turn_sweep::Tracking::sample(&tracking)),
            )
            .await;
        }
        self.terminate();
        let _ = super::exit(self.exited.clone()).await;
        self.sweep_leftovers().await;
    }
}

/// agy's input, which a stop of the turn writes to as well as its reader.
type Stdin = Arc<acp::Input<ChildStdin>>;

/// The two ends of agy's protocol stream.
struct Io {
    stdin: Stdin,
    stdout: acp::Reader<ChildStdout>,
    /// Once agy has exited, when its output is given up (HELD_OUTPUT_GRACE).
    until: Option<tokio::time::Instant>,
    /// The last request id used: a steer (`AntigravityHost::steer`) takes the next one too.
    next: Arc<AtomicI64>,
}

/// What agy goes on running after its prompt has ended (`outlives`), by `toolCallId`, true for a schedule: a turn waits
/// on what it started itself (`hold`), and a kept process stays past the idle time while any of it runs
/// (`Session::background`).
type Outliving = Arc<Mutex<std::collections::BTreeMap<String, bool>>>;

/// agy's own `schedule` call, which it keeps in progress until the wake fires and then replies by itself (T3 Code's
/// ANTIGRAVITY_SCHEDULE_TITLES).
const SCHEDULE_TITLES: &[&str] = &["Run schedule", "Running schedule"];

/// Whether tool update `u` starts what agy goes on running once its prompt has ended and reports on by itself (T3 Code's
/// antigravityToolOutlivesPrompt): a command that is not a daemon (a daemon may never end), or a schedule.
fn outlives(u: &Value) -> Option<bool> {
    if schedule(u) {
        Some(true)
    } else {
        (u["kind"] == "execute" && u["rawInput"]["IsDaemon"] != true).then_some(false)
    }
}

fn schedule(u: &Value) -> bool {
    u["title"]
        .as_str()
        .is_some_and(|t| SCHEDULE_TITLES.contains(&t))
}

/// Tool update `u` in `outliving`: one that outlives the prompt is added while it runs, and goes once it has completed
/// or failed. True when one went.
fn track(outliving: &Outliving, u: &Value) -> bool {
    if !matches!(
        u["sessionUpdate"].as_str(),
        Some("tool_call" | "tool_call_update")
    ) {
        return false;
    }
    let Some(id) = u["toolCallId"].as_str() else {
        return false;
    };
    let mut open = outliving.lock().unwrap_or_else(|p| p.into_inner());
    match u["status"].as_str() {
        Some("completed" | "failed") => open.remove(id).is_some(),
        _ => {
            if let Some(schedule) = outlives(u) {
                open.insert(id.to_string(), schedule);
            }
            false
        }
    }
}

/// The most a child agent record is read of, how many children and messages are read at all, as T3 Code bounds them.
const CHILD_FILE_BYTES: u64 = 1024 * 1024;
const CHILDREN_MAX: usize = 64;
const MESSAGES_MAX: usize = 256;

/// `rel` under `home` as agy wrote it: every part of the path there, none a link (T3 Code's antigravityManagedPath),
/// so a record never leads to another conversation's.
fn managed(home: &Path, rel: &[&str], dir: bool) -> Option<PathBuf> {
    let mut path = home.to_path_buf();
    for (i, part) in rel.iter().enumerate() {
        path.push(part);
        let md = std::fs::symlink_metadata(&path).ok()?;
        let want_dir = dir || i + 1 < rel.len();
        if md.file_type().is_symlink() || md.is_dir() != want_dir {
            return None;
        }
    }
    Some(path)
}

/// The JSON files of a folder agy keeps (`read.json`, its read receipts, aside), each parsed: None past a bound or
/// on a file that cannot be read, so nothing is taken as proven.
fn records(home: &Path, rel: &[&str], max: usize) -> Option<Vec<(String, Value)>> {
    let Some(dir) = managed(home, rel, true) else {
        return Some(vec![]);
    };
    let mut names: Vec<String> = std::fs::read_dir(&dir)
        .ok()?
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n.ends_with(".json") && n != "read.json")
        .collect();
    if names.len() > max {
        return None;
    }
    names.sort();
    names
        .into_iter()
        .map(|name| {
            let mut file = rel.to_vec();
            file.push(&name);
            let path = managed(home, &file, false)?;
            if std::fs::metadata(&path).ok()?.len() > CHILD_FILE_BYTES {
                return None;
            }
            let v = serde_json::from_str(&std::fs::read_to_string(&path).ok()?).ok()?;
            Some((name.trim_end_matches(".json").to_string(), v))
        })
        .collect()
}

/// The child agents conversation `root` launched that are still at work (T3 Code's readAntigravityChildrenAtWork):
/// agy 1.5 records each under the root's `subagents`, reports no end for one over ACP, and puts its message (or, for
/// one that ends its turn without send_message, a `system` idle notice naming it) in the root's inbox once it is done
/// or waits for guidance; a killed one never reports. With `launches`, only children
/// started by those tool calls (named in the child's own inbox); with none, every child. Zero when the records prove
/// nothing.
fn children_at_work(home: &Path, root: &str, launches: Option<&[String]>) -> usize {
    let at_work = || -> Option<usize> {
        conversation(root).filter(|r| r == root)?;
        let brain = |id: &str, folder: &str| {
            [APP_DATA_DIR, "brain", id, ".system_generated", folder].map(String::from)
        };
        fn rel(p: &[String]) -> Vec<&str> {
            p.iter().map(String::as_str).collect()
        }
        let kids = records(home, &rel(&brain(root, "subagents")), CHILDREN_MAX)?;
        // The root's inbox past its bound or unreadable proves no report, so it is None here and only a child outside
        // the roster depends on it: a swarm worker's board notices filling the inbox must not hide the worker.
        let reported: Option<Vec<String>> =
            records(home, &rel(&brain(root, "messages")), MESSAGES_MAX).map(|ms| {
                ms.into_iter()
                    .filter_map(|(_, m)| {
                        // A child that ends its turn without send_message is reported by agy's "has gone idle" notice, sent by
                        // `system` and naming the child only in its metadata (T3 Code 1068d8a6c6).
                        let reporter = if m["sender"] == "system" {
                            &m["sourceMetadata"]["conversationId"]
                        } else {
                            &m["sender"]
                        };
                        reporter.as_str().map(String::from)
                    })
                    .collect()
            });
        let members = managed(
            home,
            &[rel(&brain(root, "swarm")), vec!["members.json"]].concat(),
            false,
        )
        .filter(|p| std::fs::metadata(p).is_ok_and(|m| m.len() <= CHILD_FILE_BYTES))
        .and_then(|p| serde_json::from_str::<Value>(&std::fs::read_to_string(p).ok()?).ok())
        .unwrap_or(Value::Null);
        let member = |child: &str| {
            members["members"]
                .as_object()?
                .values()
                .find(|m| m["conversation_id"] == child)
        };
        // A swarm member killed, stopped, or parked until it is mentioned, is not at work (T3 Code c1cb1f6b63).
        let idle = |m: &Value| {
            m["killed"] == true
                || ["KILLED", "STOPPED"]
                    .iter()
                    .any(|s| m["desired_state"] == *s || m["phase"] == *s)
                || m["wake_mode"] == "mentions"
                || m["wake_mode"] == "anything"
        };
        let mut n = 0;
        for (child, record) in kids {
            // A swarm member posts board notices to the root's inbox while it works on, so the live roster decides for
            // one; only a child outside it is done once it has reported, and is not counted when the inbox is unread.
            let done = match member(&child) {
                Some(m) => idle(m),
                None => reported.as_ref().is_none_or(|r| r.contains(&child)),
            };
            if conversation(&child).as_deref() != Some(child.as_str())
                || done
                || record["state"] == "SUBAGENT_STATE_KILLED"
                || record["conversationId"]
                    .as_str()
                    .is_some_and(|c| c != child)
            {
                continue;
            }
            let ours = match launches {
                None => true,
                Some(launches) => {
                    launches.contains(&format!("swarm:{child}"))
                        // A child's own inbox that cannot be read proves no launch of ours for it alone.
                        || records(home, &rel(&brain(&child, "messages")), MESSAGES_MAX)
                            .unwrap_or_default()
                            .iter()
                            .any(|(_, m)| {
                                let call = &m["sourceMetadata"]["tool"]["toolCall"];
                                m["sender"] == root
                                    && ["invoke_subagent", "swarm"]
                                        .contains(&call["name"].as_str().unwrap_or_default())
                                    && call["id"]
                                        .as_str()
                                        .is_some_and(|id| launches.iter().any(|l| l == id))
                            })
                }
            };
            n += usize::from(ours);
        }
        Some(n)
    };
    at_work().unwrap_or(0)
}

/// agy 1.5.0 and later take a `session/prompt` sent while one runs as a steer of it: the running prompt is answered
/// `end_turn` and the turn carries on under the new one, its tools and subagents left alone (T3 Code's
/// antigravitySteersWithPrompt, by `initialize`'s agentInfo.version); the 1.4 harness queues it.
fn steers_with_prompt(init: &Value) -> bool {
    use std::sync::OnceLock;
    static RE: OnceLock<regex::Regex> = OnceLock::new();
    let re = RE
        .get_or_init(|| regex::Regex::new(r"^(?:v|agy_acp_server_)?(\d+)\.(\d+)\.(\d+)").unwrap());
    let version = init["agentInfo"]["version"]
        .as_str()
        .unwrap_or_default()
        .trim();
    re.captures(version).is_some_and(|c| {
        let n = |i: usize| c[i].parse::<u64>().unwrap_or(0);
        (n(1), n(2), n(3)) >= (1, 5, 0)
    })
}

/// The running turn's prompts agy has not answered yet, the first and each steer, while it takes a steer.
struct Steering {
    stdin: Stdin,
    session: String,
    next: Arc<AtomicI64>,
    open: Vec<i64>,
}

/// A running `agy acp`: its stream, its stderr, and what a later turn needs to go on in it.
struct Agent {
    proc: Proc,
    io: Io,
    stderr: crate::run_diagnostics::Stderr,
    sink: super::StderrSink,
    /// What it was started with (`fingerprint`); None when it is not to be kept (a plan whose home it cannot hold).
    key: Option<Inputs>,
    /// Its `--gemini-dir`, and a plan's home held while it runs.
    home: String,
    _plan: Option<crate::model_subscriptions::KeptHome>,
    /// The scope it was launched in where turns are limited (crate::turn_limits::launch_unit).
    unit: Option<String>,
    /// The turn-sweep mark this process and all it starts carry (`TICO_TURN_MARK`).
    mark: String,
    _live_mark: crate::turn_sweep::LiveMark,
    /// For as long as it runs: a stop ends it with its commands, a killed runner does not.
    _running: Option<crate::turn_sweep::Running>,
    /// The conversation it holds open, and that session's config options as they now stand.
    session: Option<String>,
    options: Value,
    /// It takes a prompt sent mid-turn as a steer (`steers_with_prompt`).
    steers: bool,
    /// What it goes on running after its prompt ended.
    outliving: Outliving,
    /// Its output ended.
    closed: bool,
    /// Where what it says after this attempt's turn goes while it is kept (`between`): set per attempt (`on_late`).
    wake: Option<Wake>,
    /// The secrets of the attempt whose wake that is: what agy says after it is scrubbed of them before the next turn
    /// carries it (`take`), as that turn's own redactor does not hold them.
    scrub: Option<Arc<crate::redact::Redactor>>,
    /// Permissions it asked for while kept, held unanswered for the next turn to give (`call`).
    held: Vec<(Value, Value)>,
    /// What it said and asked while kept, for the keeper (`Session::background`) and the next turn (`call`).
    waiting: Arc<Mutex<Waiting>>,
}

/// A kept agy's late reply as the keeper and the next turn see it (`between`).
#[derive(Default)]
struct Waiting {
    /// Until when it stays kept past the idle time: from the late reply's first words, through its wake, to the turn
    /// that wake asked for, `WAKE_HOLD` in all.
    until: Option<std::time::Instant>,
    /// What it said after its wake went: the start of the next turn's reply, so it reaches the thread too.
    after: String,
    /// How many permissions it is waiting on (`Agent::held`).
    held: usize,
}

impl Agent {
    fn waiting(&self) -> std::sync::MutexGuard<'_, Waiting> {
        self.waiting.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Kept for its late reply, from now up to `WAKE_HOLD`, unless already.
    fn hold(&self) {
        self.waiting()
            .until
            .get_or_insert_with(|| std::time::Instant::now() + WAKE_HOLD);
    }
}

impl Agent {
    fn attach(&self, tx: Option<Events>) {
        self.sink.attach(tx);
    }
}

/// agy's adapter for the session keeper (crate::keeper): kept with its token blanked and its stderr going nowhere, what
/// it says meanwhile read by `between`. Its background work, which keeps it past the idle time: a command or schedule
/// it left running (T3's hasPendingBackgroundWork) or a child agent still at work, up to the keeper's 4 hours; and a
/// reply after its own turn (`Waiting::until`), while that reply comes and for the turn it wakes, up to `WAKE_HOLD`.
impl Session for Agent {
    fn alive(&self) -> bool {
        !self.closed && self.proc.exited.borrow().is_none()
    }

    fn background(&self) -> Option<crate::keeper::Probe> {
        let waiting = self.waiting.clone();
        let outliving = self.outliving.clone();
        let (home, session) = (PathBuf::from(&self.home), self.session.clone());
        Some(Arc::new(move || {
            waiting
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .until
                .is_some_and(|until| std::time::Instant::now() < until)
                || !outliving
                    .lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .is_empty()
                || session
                    .as_deref()
                    .is_some_and(|root| children_at_work(&home, root, None) > 0)
        }))
    }

    fn lend(&self, token: &str) -> bool {
        self.proc.lease.lend(token)
    }

    fn park(self: Box<Self>, wanted: oneshot::Receiver<()>) -> crate::keeper::Parked {
        self.attach(None);
        Box::pin(async move { Box::new(between(*self, wanted).await) as Box<dyn Session> })
    }

    /// Its input closed, then reaped (Proc::reap).
    fn stop(&self) -> crate::keeper::Stopping<'_> {
        Box::pin(async move {
            drop(self.io.stdin.lock().await.take());
            self.proc.reap().await;
        })
    }

    /// SIGKILL to its group now (no grace), then until it has gone, then sweep any detached children.
    fn kill(&self) -> crate::keeper::Kill {
        let proc = self.proc.clone();
        Arc::new(move || {
            proc.lease.revoke();
            proc.stopper.terminate(Duration::ZERO);
            let proc = proc.clone();
            Box::pin(async move {
                let _ = super::exit(proc.exited.clone()).await;
                proc.sweep_leftovers().await;
            })
        })
    }

    fn into_any(self: Box<Self>) -> Box<dyn std::any::Any + Send> {
        self
    }
}

impl Drop for Agent {
    fn drop(&mut self) {
        self.proc.terminate();
        let _ = std::fs::remove_dir_all(self.proc.lease.folder());
    }
}

/// Where a kept agy's reply after its turn goes (crate::afterwatch::late_reply): given `{text, asked}`, it answers
/// whether the bot was woken for it (None: not known).
pub type Wake = Arc<
    dyn Fn(Value) -> std::pin::Pin<Box<dyn std::future::Future<Output = Option<bool>> + Send>>
        + Send
        + Sync,
>;

/// How long a turn waits on a command or schedule agy left running with nothing heard from it (T3 Code's
/// postSettleCommandHold, there for commands only), how long on a reply begun after one ended before its
/// `usage_update` (T3's ACP_OPEN_REPLY_QUIET_LIMIT), and how long for a reply to begin once the last ended (T3's 3
/// seconds, which it pairs with a read of agy's session log for a reply still to come; Tico waits longer instead).
const COMMAND_HOLD: Duration = Duration::from_secs(if cfg!(test) { 3 } else { 30 * 60 });
const REPLY_QUIET: Duration = Duration::from_secs(if cfg!(test) { 6 } else { 2 * 60 });
const SETTLE: Duration = Duration::from_secs(if cfg!(test) { 2 } else { 10 });
/// How often a turn waiting on child agents looks at their records again.
const CHILD_POLL: Duration = Duration::from_millis(if cfg!(test) { 100 } else { 5000 });
/// The updates that are a reply agy is giving.
const REPLY_KINDS: &[&str] = &[
    "agent_message_chunk",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "plan",
];

/// How long a kept agy is given to read an answer to what it asked between turns.
const REPLY_WAIT: Duration = Duration::from_secs(5);
/// How long a reply after the turn may go quiet before it is taken as ended, when agy sends no usage update to end it
/// (T3 Code's replyEndsWithUsageUpdate).
const LATE_QUIET: Duration = Duration::from_secs(if cfg!(test) { 1 } else { 20 });
/// How long after such a reply's end what agy asks next still goes in the same wake.
const LATE_SETTLE: Duration = Duration::from_millis(if cfg!(test) { 300 } else { 2000 });
/// What a permission agy asked for with no title is called in the wake.
const UNTITLED: &str = "an action it gave no name";
/// How much of the reply the wake carries.
const LATE_CHARS: usize = 6000;
/// How much of it is held until it goes: more than goes, so a secret across that cut is still whole when it is masked.
const LATE_HELD_CHARS: usize = 2 * LATE_CHARS;
/// How long a kept agy that woke its thread stays past the idle time for the turn that wake asked for.
const WAKE_HOLD: Duration = Duration::from_secs(30 * 60);

/// A reply agy gives while kept, before it goes to the hub (`between`).
#[derive(Default)]
struct Late {
    text: String,
    /// What it asked permission for meanwhile, by title.
    asked: Vec<String>,
    /// When it is sent if nothing more comes.
    due: Option<tokio::time::Instant>,
    /// It went: one wake per keep (the hub wakes once per attempt).
    sent: bool,
    /// The hub's answer, once it went.
    answer: Option<oneshot::Receiver<Option<bool>>>,
    /// The hub woke no one: what agy asks is refused, as no turn will give it.
    unheard: bool,
}

impl Late {
    /// Due `wait` from now: never later than it was while agy waits on a permission it asked (`asking`), which is
    /// sent `LATE_SETTLE` after it asked however long it goes on speaking.
    fn later(&mut self, wait: Duration, asking: bool) {
        let at = tokio::time::Instant::now() + wait;
        self.due = Some(match self.due {
            Some(due) if asking => due.min(at),
            _ => at,
        });
    }

    fn send(&mut self, agent: &Agent) {
        let Some(wake) = agent.wake.clone().filter(|_| !self.sent) else {
            return;
        };
        self.sent = true;
        self.due = None;
        agent.hold();
        let text = masked_start(self.text.trim(), agent.scrub.as_deref(), LATE_CHARS);
        let body = json!({"text": text, "asked": self.asked});
        let (tx, rx) = oneshot::channel();
        self.answer = Some(rx);
        tokio::spawn(async move {
            let _ = tx.send(wake(body).await);
        });
    }
}

/// The first `chars` of `text` with `scrub`'s secrets masked: before the cut, as half a secret no longer matches.
fn masked_start(text: &str, scrub: Option<&crate::redact::Redactor>, chars: usize) -> String {
    match scrub {
        Some(r) => r.scrub_text(text).chars().take(chars).collect(),
        None => text.chars().take(chars).collect(),
    }
}

/// Whatever the hub answered a wake, or never once there is none.
async fn heard(answer: &mut Option<oneshot::Receiver<Option<bool>>>) -> Option<bool> {
    match answer {
        Some(rx) => rx.await.ok().flatten(),
        None => std::future::pending().await,
    }
}

/// `reply` written to a kept agy, unless it is wanted back meanwhile: false when the stream cannot be used again.
async fn answer_between(agent: &Agent, wanted: &mut oneshot::Receiver<()>, reply: &Value) -> bool {
    // agy may have stopped reading: the write is given up when the agent is wanted back or after a while, and a
    // stream left mid-line is not used again.
    let sent = tokio::select! {
        _ = wanted => None,
        sent = tokio::time::timeout(REPLY_WAIT, write(&agent.io, reply)) => sent.ok(),
    };
    matches!(sent, Some(Ok(())))
}

/// What a kept agy says between turns, until it is wanted back or its output ends. A reply it gives in its own
/// conversation (a command, schedule or child agent it left running ended: T3 Code's post-settle continuation) goes to
/// the thread as one wake (`Wake`), its process kept for the turn that wake starts; a permission it asks for in that
/// conversation is held for that turn to give (T3's wakeOnDetachedRequest). With no wake to send, or once the hub woke
/// no one, a permission is refused as no turn runs; anything else it asks is answered as unsupported, and the rest is
/// dropped, so the next turn reads only its own. A command or schedule it left running is followed to its end (`track`).
async fn between(mut agent: Agent, mut wanted: oneshot::Receiver<()>) -> Agent {
    let mut late = Late::default();
    loop {
        let due = late.due;
        let line = tokio::select! {
            _ = &mut wanted => {
                // Taken back before its reply went: that turn's reply starts with it instead.
                if !late.sent && !late.text.trim().is_empty() {
                    let mut waiting = agent.waiting();
                    waiting.after.insert_str(0, &late.text);
                }
                return agent;
            }
            woke = heard(&mut late.answer) => {
                late.answer = None;
                if woke == Some(false) {
                    late.unheard = true;
                    {
                        let mut waiting = agent.waiting();
                        waiting.until = None;
                        waiting.held = 0;
                    }
                    for (id, params) in std::mem::take(&mut agent.held) {
                        let reply = acp::answer(id, "session/request_permission", &params, acp::Permission::Refuse);
                        if !answer_between(&agent, &mut wanted, &reply).await {
                            agent.closed = true;
                            return agent;
                        }
                    }
                }
                continue;
            }
            _ = tokio::time::sleep_until(due.unwrap_or_else(tokio::time::Instant::now)), if due.is_some() => {
                late.send(&agent);
                continue;
            }
            line = agent.io.stdout.next() => line,
        };
        let Ok(Some(line)) = line else {
            agent.closed = true;
            return agent;
        };
        let Line::Message(msg) = line else {
            continue;
        };
        let msg = acp::classify(&msg);
        if let Message::Notification { method, params } = &msg {
            if method == "session/update" {
                track(&agent.outliving, &params["update"]);
            }
        }
        let ours = |params: &Value| {
            agent.session.is_some() && params["sessionId"].as_str() == agent.session.as_deref()
        };
        match msg {
            Message::Request { id, method, params }
                if method == "session/request_permission"
                    && agent.wake.is_some()
                    && !late.unheard
                    && ours(&params) =>
            {
                // ACP's title is optional: one it left out is still named, so the wake always says something.
                let title = text_of(&params["toolCall"]["title"]);
                if !late.sent {
                    let title = if title.trim().is_empty() {
                        UNTITLED
                    } else {
                        title.trim()
                    };
                    late.asked
                        .push(masked_start(title, agent.scrub.as_deref(), 200));
                }
                agent.held.push((id, params));
                agent.waiting().held = agent.held.len();
                agent.hold();
                // Sent after a moment, so a reply that follows it goes in the same wake.
                let soon = tokio::time::Instant::now() + LATE_SETTLE;
                if !late.sent && late.due.is_none_or(|due| due > soon) {
                    late.due = Some(soon);
                }
            }
            Message::Request { id, method, params } => {
                let reply = acp::answer(id, &method, &params, acp::Permission::Refuse);
                if !answer_between(&agent, &mut wanted, &reply).await {
                    agent.closed = true;
                    return agent;
                }
            }
            Message::Notification { method, params }
                if method == "session/update" && ours(&params) && agent.wake.is_some() =>
            {
                let u = &params["update"];
                match u["sessionUpdate"].as_str().unwrap_or_default() {
                    // What it says once its wake went is kept for the next turn's reply.
                    "agent_message_chunk" if late.sent => {
                        if let Some(text) = u["content"]["text"].as_str() {
                            let mut waiting = agent.waiting();
                            let room =
                                LATE_HELD_CHARS.saturating_sub(waiting.after.chars().count());
                            waiting.after.extend(text.chars().take(room));
                        }
                    }
                    "agent_message_chunk" => {
                        if let Some(text) = u["content"]["text"].as_str() {
                            let room = LATE_HELD_CHARS.saturating_sub(late.text.chars().count());
                            late.text.extend(text.chars().take(room));
                        }
                        if !late.text.trim().is_empty() {
                            // Kept while it is still speaking: the keeper's idle time does not cut the reply off.
                            agent.hold();
                            late.later(LATE_QUIET, !agent.held.is_empty());
                        }
                    }
                    // The reply's end: sent once what it asks next has had a moment to come.
                    "usage_update" if !late.sent && !late.text.trim().is_empty() => {
                        late.later(LATE_SETTLE, !agent.held.is_empty());
                    }
                    _ => {}
                }
            }
            _ => {}
        }
    }
}

/// What a process for this turn would be started with, the turn's own token and memory scope aside: its command line
/// (its home among it, a plan's named by the plan), environment, folder, records and MCP servers, and the model and
/// effort its session was set to: a turn on another one goes on in a new process, which resumes the conversation and
/// sets them (T3 Code re-opens the session rather than trust a kept one's settings).
fn fingerprint(
    argv: &[String],
    env: &Env,
    settings: &Settings,
    records: &Path,
    (model, effort): (&str, &str),
) -> Inputs {
    let mut inputs = Inputs::default();
    inputs.add("model", model);
    inputs.add("effort", effort);
    inputs.add("argv", &json!(argv).to_string());
    inputs.env(env, &["GEMINI_HOME"]);
    inputs.add("folder", &settings.cwd);
    // The folder itself as well as its name: a kept agy never goes on in a folder made again in its place
    // (crate::sessions::PersonalCopy::make).
    let folder = {
        use std::os::unix::fs::MetadataExt;
        std::fs::metadata(&settings.cwd)
            .map_or(String::new(), |m| format!("{}:{}", m.dev(), m.ino()))
    };
    inputs.add("folder_id", &folder);
    inputs.add("records", &records.display().to_string());
    inputs.add("mcp_servers", &json!(settings.mcp_servers).to_string());
    // A session reads its skills as it opens, so a bot whose skills changed goes on in a new process.
    inputs.add(
        "company_skills",
        &json!(settings.company_skills).to_string(),
    );
    inputs
}

/// `params` of a session's opening with the turn's staged company skills folder (crate::company_skills::stage) among
/// its folders, on an `agy` whose `initialize` answer says it takes them. Given to the session, never written to its
/// home, which may be the operator's own `~/.gemini`.
fn with_skills(mut params: Value, init: &Value, settings: &Settings) -> Value {
    let takes = &init["agentCapabilities"]["sessionCapabilities"]["additionalDirectories"];
    if let (Some(dir), true) = (&settings.company_skills, takes.is_object()) {
        params["additionalDirectories"] = json!([dir]);
    }
    params
}

/// One turn's stream as the reader sees it.
#[derive(Default)]
struct Stream {
    /// The session the turn runs in: only its updates are the turn's.
    session: String,
    /// The prompt has gone: updates from here on are the turn's events.
    prompting: bool,
    /// Live text keeps paragraph breaks across messages.
    streamed: String,
    /// The latest assistant block, separate from runner-authored question notices.
    reply: String,
    questions: Vec<String>,
    new_message: bool,
    /// The `messageId` of the last text chunk.
    message: Option<String>,
    /// The model worked in this conversation (a reply, a thought or a tool).
    worked: bool,
    /// A conversation agy began for this turn: kept only once the model works in it or the turn succeeds, so a refusal
    /// before any work leaves the saved one as it was.
    staged: Option<String>,
    /// agy could not resume the saved conversation, so `staged` is in its place.
    restored: bool,
    /// The turn's prompt was the whole one, the conversation's history included.
    told_all: bool,
    skipped: Vec<String>,
    skipped_count: usize,
    /// The tool calls reported (by `toolCallId`): each once, from its `tool_call` or an update that came first.
    tools: Vec<Value>,
    /// The tool calls still running (by `toolCallId`): while any is, a silent prompt is waited for.
    running: Vec<Value>,
    /// The child agent launches (by `toolCallId`) that did not fail: agy reports no end for a child (it outlives its
    /// launch), so while any is here the prompt is waited for.
    children: Vec<Value>,
    /// What the turn's earlier prompts spent (a continued turn's first answer): input, output, cached.
    spent: (i64, i64, i64),
    /// agy's quota notice, sent as reply text (`quota_notice`): the turn fails on the usage limit it names.
    notice: Option<String>,
}

impl Stream {
    /// An earlier prompt's answer `result` spent toward the turn.
    fn spend(&mut self, result: &Value) {
        let (i, o, c) = usage(result);
        let spent = &mut self.spent;
        *spent = (spent.0 + i, spent.1 + o, spent.2 + c);
    }
}

/// The longest question a reply quotes.
const QUESTION_CHARS: usize = 500;

/// The reply's paragraph for a question agy asked that was cancelled: the whole question redacted, then shortened, so
/// a secret that crosses the limit is masked whole rather than cut to a prefix the redactor no longer knows.
fn question_note(question: &str, scrub: &crate::redact::Redactor) -> String {
    let safe: String = crate::run_diagnostics::safe(question, scrub)
        .chars()
        .take(QUESTION_CHARS)
        .collect();
    format!(
        "Antigravity asked a question during the run that no one could answer, so it was cancelled: {}. \
         Ask it on the task to get an answer.",
        safe.trim_end().trim_end_matches('.')
    )
}

/// How a turn's stream ended.
enum End {
    /// `session/prompt` answered: its result, and the failure the session log recorded for an `end_turn`.
    Result(Value, Option<Failure>),
    /// agy refused a request, or did not answer it in time: why (with the link to verify the Google account at, when
    /// the session log says that is why).
    Failed(Failure),
    /// The stream closed, or broke (why).
    Closed(Option<String>),
    /// `agy` did not continue the saved conversation on a turn that must continue it: why.
    Mismatch(&'static str),
}

/// What a turn started that agy goes on with once its prompt is answered (`AntigravityHost::work`).
#[derive(Default)]
struct Work {
    commands: usize,
    schedules: usize,
    children: usize,
}

impl Work {
    fn total(&self) -> usize {
        self.commands + self.schedules + self.children
    }
}

/// What a turn's reader acts on (`AntigravityHost::read`).
enum Next {
    Response(Value, acp::Reply),
    /// agy asked something, and was answered.
    Asked,
    /// An update of the turn's, by its `sessionUpdate`; `ended` when a command or schedule left running ended with it.
    Update {
        kind: String,
        ended: bool,
    },
    Late,
    /// What the reader waited on besides agy came (`read`'s `until`).
    Woken,
}

/// How agy answered a prompt and the steers of it (by request id): its last answer, with the usage of all of them.
fn last_answer(mut answered: Vec<(i64, acp::Reply)>) -> Answer {
    answered.sort_by_key(|(id, _)| *id);
    let Some((_, last)) = answered.pop() else {
        return Answer::Late;
    };
    let mut result = match last {
        Err(e) => return Answer::Err(e),
        Ok(result) => result,
    };
    if result.is_object() {
        for earlier in answered.iter().filter_map(|(_, a)| a.as_ref().ok()) {
            for k in ["inputTokens", "outputTokens", "cachedReadTokens"] {
                let n = count(&earlier["usage"][k]);
                if n > 0 {
                    result["usage"][k] = json!(count(&result["usage"][k]) + n);
                }
            }
        }
    }
    Answer::Ok(result)
}

/// A request's answer.
enum Answer {
    Ok(Value),
    Err(Value),
    /// None in the time it had.
    Late,
}

/// Structured failure from an ACP JSON-RPC error object: carries `api_error_429`, `api_error_401`, or
/// `authentication_failed` only when the ACP response itself signals a structured rate limit, quota, or auth refusal
/// (never for transient OAuth network errors or plain generic error text).
fn said_failure(error: &Value, scrub: &crate::redact::Redactor, now: f64) -> Failure {
    if is_acp_network_error(error) {
        return "Antigravity could not reach Google (network error)".into();
    }
    let text = said(error, scrub);
    if signed_out(error) {
        return Failure::auth_error(text, "authentication_failed");
    }
    let all = acp_error_all(error);
    if quota_exhausted_re().is_match(&all) {
        let reset = reset_at(&all, now);
        return Failure::usage_limit(text, reset);
    }
    if let Some((code, _, name)) = api_error(&all) {
        return classify_api_error(&code, &name, text, &all, now, false);
    }
    text.into()
}

/// `method` refused (or not answered in time) before the prompt went.
fn refused(method: &str, answer: Answer, scrub: &crate::redact::Redactor) -> String {
    match answer {
        Answer::Err(e) => format!("Antigravity {method} failed: {}", said(&e, scrub)),
        _ => format!("Antigravity did not answer {method} in time"),
    }
}

/// `method` refused (or not answered in time) before the prompt went, preserving structured failure fields.
fn refused_failure(
    method: &str,
    answer: Answer,
    scrub: &crate::redact::Redactor,
    now: f64,
) -> Failure {
    match answer {
        Answer::Err(e) => {
            let mut failure = said_failure(&e, scrub, now);
            failure.text = format!("Antigravity {method} failed: {}", failure.text);
            failure
        }
        _ => format!("Antigravity did not answer {method} in time").into(),
    }
}

/// What one turn's reader works with.
struct Conv<'a> {
    tid: &'a str,
    turn: &'a str,
    agent: &'a mut Agent,
    stream: &'a mut Stream,
    scrub: &'a crate::redact::Redactor,
    /// `authenticate` names the Google account: a sign-in link agy prints ends the turn, as no person is there to open
    /// it. On a key or Google Cloud sign-in it is only skipped.
    oauth: bool,
}

struct Inner {
    up: bool,
    thread: Option<String>,
    settings: Option<Settings>,
    provider: Option<String>,
    /// The saved conversation was not the one `agy` ran: it began a new one for the thread.
    restored: bool,
    /// The thread's conversation lacks the conversation's history (its record's `needs_history`).
    needs_history: bool,
    /// `needs_history` was set during this turn: a turn told everything does not clear it then.
    flagged: bool,
    /// What a new conversation begun in place of the saved one is given instead of the turn's prompt.
    full_prompt: Option<String>,
    turn: Option<String>,
    /// The running turn's process, which a stop reaps while its reader holds it.
    proc: Option<Proc>,
    reader: Option<tokio::task::JoinHandle<()>>,
    /// The process between this attempt's turns, holding the thread's conversation open (`release`).
    agent: Option<Agent>,
    /// The prompt in flight: where `session/cancel` goes, and for which session.
    live: Option<(Stdin, String)>,
    /// Where a steer goes while the running prompt takes one.
    steering: Option<Steering>,
    /// A stop of the running turn came: a turn waiting on what agy left running ends (`hold`).
    cancelled: bool,
    /// The attempt's first process was a kept one already running (its timings' `warm`): set once.
    warm: Option<bool>,
    /// The launch scopes of the processes this attempt went on in (`scopes`).
    units: Vec<String>,
    /// The turn-sweep marks of the processes this attempt went on in (`turn_marks`).
    marks: Vec<String>,
    tx: Events,
}

struct Shared {
    /// Held while `session/prompt` is written, and by `stop` while it records the stop: no prompt goes after one.
    gate: tokio::sync::Mutex<()>,
    /// Told when what a reader waits on besides agy may have come (`read`'s `until`): a stop of the running turn
    /// (`Inner::cancelled`), or a steer given up.
    wake: tokio::sync::Notify,
    allocation: super::Allocation,
    home: PathBuf,
    cmd: Vec<String>,
    keeper: Arc<Keeper>,
    inner: Mutex<Inner>,
}

#[derive(Clone)]
pub struct AntigravityHost(Arc<Shared>);

impl AntigravityHost {
    pub fn new(home: &Path, cmd: Vec<String>, tx: Events, keeper: Arc<Keeper>) -> AntigravityHost {
        AntigravityHost(Arc::new(Shared {
            gate: tokio::sync::Mutex::new(()),
            wake: tokio::sync::Notify::new(),
            allocation: super::Allocation::default(),
            home: home.to_path_buf(),
            cmd,
            keeper,
            inner: Mutex::new(Inner {
                up: false,
                thread: None,
                settings: None,
                provider: None,
                restored: false,
                needs_history: false,
                flagged: false,
                full_prompt: None,
                turn: None,
                proc: None,
                reader: None,
                agent: None,
                live: None,
                steering: None,
                cancelled: false,
                warm: None,
                units: vec![],
                marks: vec![],
                tx,
            }),
        }))
    }

    fn inner(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.0.inner.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn emit(&self, ev: Value) {
        let _ = self.inner().tx.send(ev);
    }

    pub fn start(&self) -> Result<(), HostError> {
        use std::os::unix::fs::PermissionsExt;
        std::fs::create_dir_all(&self.0.home)
            .map_err(|e| failed(format!("could not make the Antigravity home: {e}")))?;
        if !std::fs::symlink_metadata(&self.0.home)
            .map_err(|e| failed(e.to_string()))?
            .is_dir()
        {
            return Err(failed("Antigravity home must not be a symbolic link"));
        }
        // Only the runner reads the conversation records; agy is never given this folder.
        std::fs::set_permissions(&self.0.home, std::fs::Permissions::from_mode(0o700))
            .map_err(|e| failed(e.to_string()))?;
        self.inner().up = true;
        Ok(())
    }

    pub fn track_allocation(&self, turn: std::sync::Arc<std::sync::atomic::AtomicBool>) {
        self.0.allocation.track(turn);
    }

    /// Whether this host takes turns.
    pub fn alive(&self) -> bool {
        self.inner().up
    }

    /// Whether this attempt's first process was a kept one already running.
    pub fn warm(&self) -> bool {
        self.inner().warm.unwrap_or(false)
    }

    /// The launch scopes of the processes this attempt went on in (Host::kept_scopes): a kept one is still in the
    /// scope of the attempt that started it.
    pub fn scopes(&self) -> Vec<String> {
        self.inner().units.clone()
    }

    pub fn turn_marks(&self) -> Vec<String> {
        self.inner().marks.clone()
    }

    fn path(&self, thread: &str) -> Option<PathBuf> {
        canonical(thread).map(|t| self.0.home.join(format!("{t}.json")))
    }

    pub fn start_thread(&self, settings: &Settings) -> String {
        let id = uuid::Uuid::new_v4().to_string();
        let mut inner = self.inner();
        inner.thread = Some(id.clone());
        inner.settings = Some(settings.clone());
        inner.provider = None;
        inner.restored = false;
        inner.needs_history = false;
        inner.full_prompt = None;
        id
    }

    pub fn resume_thread(&self, thread_id: &str, settings: &Settings) -> Result<String, HostError> {
        let missing = || failed(MISSING);
        let path = self.path(thread_id).ok_or_else(missing)?;
        let record: Value =
            serde_json::from_str(&std::fs::read_to_string(path).map_err(|_| missing())?)
                .map_err(|_| missing())?;
        let provider = record["conversation_id"].as_str().and_then(conversation);
        // A thread whose conversation the model would no longer take (`forget`) begins a new one, told everything; a
        // turn that must continue the conversation finds none.
        if provider.is_none()
            && (record["needs_history"] != true || settings.require_existing_session)
        {
            return Err(missing());
        }
        let mut inner = self.inner();
        inner.provider = provider;
        inner.thread = Some(thread_id.into());
        inner.settings = Some(settings.clone());
        inner.restored = false;
        inner.needs_history = record["needs_history"] == true;
        inner.full_prompt = None;
        Ok(thread_id.into())
    }

    /// Whether `thread_id`'s conversation lacks the conversation's history (hosts::Host::needs_history).
    pub fn needs_history(&self, thread_id: &str) -> bool {
        let inner = self.inner();
        inner.needs_history && inner.thread.as_deref() == Some(thread_id)
    }

    /// A turn that told `thread_id` everything completed: its record stops asking for the history, unless agy moved it
    /// during that turn.
    pub fn history_told(&self, thread_id: &str) {
        let mut inner = self.inner();
        if inner.thread.as_deref() != Some(thread_id) || !inner.needs_history || inner.flagged {
            return;
        }
        if let Some(cid) = inner.provider.clone() {
            if let Err(e) = self.save(&mut inner, &cid, false) {
                log(&format!(
                    "Antigravity: the conversation record was not updated: {e}"
                ));
            }
        }
    }

    pub fn full_prompt(&self, thread_id: &str, text: Option<String>) {
        let mut inner = self.inner();
        if inner.thread.as_deref() == Some(thread_id) {
            inner.full_prompt = text;
        }
    }

    /// Whether `agy` began a new conversation for `thread_id` in place of its saved one.
    pub fn restored(&self, thread_id: &str) -> bool {
        let inner = self.inner();
        inner.restored && inner.thread.as_deref() == Some(thread_id)
    }

    /// Save `cid` as the thread's conversation, and whether it lacks the conversation's history: one write, so the id
    /// is never kept without what the next turn must be told.
    fn save(&self, inner: &mut Inner, cid: &str, needs_history: bool) -> Result<(), String> {
        let record = if needs_history {
            json!({"conversation_id": cid, "needs_history": true})
        } else {
            json!({"conversation_id": cid})
        };
        self.write_record(inner, &record)?;
        inner.provider = Some(cid.into());
        inner.needs_history = needs_history;
        inner.flagged |= needs_history;
        Ok(())
    }

    /// Let the thread's conversation go, as the model will no longer take it: its record keeps only that the next turn,
    /// which begins a new conversation, is told everything.
    fn forget(&self, inner: &mut Inner) -> Result<(), String> {
        self.write_record(inner, &json!({"needs_history": true}))?;
        inner.provider = None;
        inner.needs_history = true;
        inner.flagged = true;
        Ok(())
    }

    /// The model will no longer take the conversation (`failure` is BROKEN): the thread lets it go, so its next turn
    /// begins a new one told everything rather than fail the same way for good.
    fn let_broken_go(&self, inner: &mut Inner, failure: Option<&str>) {
        if failure == Some(BROKEN) {
            if let Err(e) = self.forget(inner) {
                log(&format!(
                    "Antigravity: could not let the broken conversation go: {e}"
                ));
            }
        }
    }

    /// Write the thread's record (supervisor-only) in one step.
    fn write_record(&self, inner: &Inner, record: &Value) -> Result<(), String> {
        let path = inner
            .thread
            .as_deref()
            .and_then(|t| self.path(t))
            .ok_or("not a thread id")?;
        let tmp = path.with_extension("tmp");
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tmp)
            .map_err(|e| e.to_string())?;
        f.write_all(py_dumps(record).as_bytes())
            .map_err(|e| e.to_string())?;
        std::fs::rename(&tmp, &path).map_err(|e| e.to_string())
    }

    /// The conversation agy began for this turn, once the model worked in it or the turn succeeded: a new thread's own,
    /// or one in place of the saved one, which then reads restored, its record saying it lacks the history (it holds
    /// this turn only) until a turn told everything succeeds there. Nothing is started again once the prompt went, so
    /// no work runs twice.
    fn commit(&self, inner: &mut Inner, stream: &mut Stream) -> Result<(), String> {
        if let Some(cid) = stream.staged.take() {
            if stream.restored {
                inner.restored = true;
            }
            // A new conversation for a thread whose last one was let go (`forget`) is owed the history as that was,
            // until a turn told everything completes there (`history_told`).
            let owed = inner.needs_history && !stream.restored;
            let flagged = inner.flagged;
            self.save(inner, &cid, stream.restored || owed)?;
            if owed {
                inner.flagged = flagged;
            }
        }
        Ok(())
    }

    /// `agy acp` for a turn on `home`, reading HUB_TOKEN from `token` when given (crate::warm),
    /// in a process group of its own, so a stop reaches the tools it started too.
    fn command(
        &self,
        settings: &Settings,
        home: &str,
        token: Option<&Path>,
    ) -> Result<tokio::process::Command, HostError> {
        // A plan's turn (model_subscriptions.rs TURN_HOMES): its sign-in is the file in its own home, and nothing else
        // may sign it in. Without that file in place agy is not started at all, so it never runs on the computer's own
        // sign-in instead.
        if let Some(home) = &settings.plan_home {
            crate::model_subscriptions::turn_home("antigravity")
                .ok_or_else(|| failed("Antigravity plans are not supported here"))?
                .sign_in(home)
                .map_err(failed)?;
        }
        let argv = acp_argv(&self.0.cmd, home);
        let mut env = super::bot_env(settings);
        if let (Some(file), true) = (token, env.contains_key("HUB_TOKEN")) {
            env.insert("HUB_TOKEN".into(), format!("tico-file:{}", file.display()));
        }
        let mut command = acp::command(&argv, &acp_env(&env, home, settings.plan_home.is_some()));
        command.current_dir(&settings.cwd);
        Ok(command)
    }

    /// Start a new `agy acp` for `settings` on `home`, reading HUB_TOKEN from a token file of its own.
    fn spawn(
        &self,
        settings: &Settings,
        home: &str,
        key: Option<Inputs>,
    ) -> Result<Agent, HostError> {
        // A plan's home stays while the process runs, or it is not kept.
        let plan = match &settings.plan_home {
            Some(home) => crate::model_subscriptions::keep_home(Path::new(home)),
            None => None,
        };
        let key = key.filter(|_| settings.plan_home.is_none() || plan.is_some());
        let tokens = self.0.keeper.folder().map_err(failed)?;
        let env = super::bot_env(settings);
        let lease = lease_file(&tokens, env.get("HUB_TOKEN").map_or("", String::as_str))?;
        let mark = uuid::Uuid::new_v4().to_string();
        let started = self
            .command(settings, home, Some(lease.path()))
            .and_then(|mut c| {
                c.env(crate::turn_sweep::MARK_ENV, &mark)
                    .spawn()
                    .map_err(|e| failed(format!("could not start agy: {e}")))
            });
        let mut child = match started {
            Ok(child) => child,
            Err(e) => {
                let _ = std::fs::remove_dir_all(&tokens);
                return Err(e);
            }
        };
        self.0.allocation.mark();
        let pid = child.id();
        let unit = crate::turn_limits::launch_unit(&env, pid);
        let tracking = pid.map(crate::turn_sweep::Tracking::new);
        #[cfg(target_os = "macos")]
        if let Some(tracking) = &tracking {
            crate::turn_sweep::Tracking::watch(tracking);
        }
        let stem = env.get(crate::turn_limits::SCOPE_ENV).map(String::as_str);
        let sweep = crate::turn_sweep::Turn {
            mark: mark.clone(),
            groups: pid.into_iter().collect(),
            cgroups: pid
                .and_then(|p| crate::turn_limits::scope_dir(stem, p))
                .into_iter()
                .collect(),
            tracking: tracking.clone(),
            ..Default::default()
        };
        let running = crate::turn_sweep::Running::new(&mark, tracking);
        let live_mark = crate::turn_sweep::LiveMark::new(&mark);
        let sink = super::StderrSink::to(self.inner().tx.clone());
        let stderr =
            crate::run_diagnostics::Stderr::capture_with(&mut child, sink.sender(), &settings.env);
        log(&format!(
            "antigravity: agy started pid {}",
            pid.map_or("?".into(), |p| p.to_string())
        ));
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| failed("agy has no stdout"))?;
        let stdin = child.stdin.take();
        // Whatever is left of its group when agy exits, however it exits, goes with it.
        let (stopper, exited) = acp::own(child, true);
        Ok(Agent {
            proc: Proc {
                stopper,
                exited,
                lease: Arc::new(lease),
                sweep: Arc::new(Mutex::new(Some(sweep))),
            },
            io: Io {
                stdin: Arc::new(tokio::sync::Mutex::new(stdin)),
                stdout: acp::Reader::new(stdout),
                until: None,
                next: Arc::new(AtomicI64::new(0)),
            },
            stderr,
            sink,
            key,
            home: home.to_string(),
            _plan: plan,
            unit,
            mark,
            _live_mark: live_mark,
            _running: running,
            session: None,
            options: Value::Null,
            steers: false,
            outliving: Outliving::default(),
            closed: false,
            wake: None,
            scrub: None,
            held: vec![],
            waiting: Arc::default(),
        })
    }

    /// The process for this turn on `thread`, and whether it was already running: the one this attempt or the keeper
    /// holds when it was started as this turn would start it and holds the thread's saved conversation open, else a
    /// new one. A plan's is named by the plan and the sign-in this turn was handed, so a turn no longer handed it
    /// never goes on in its process.
    async fn agent(
        &self,
        thread: &str,
        settings: &Settings,
        chosen: (&str, &str),
    ) -> Result<(Agent, bool), HostError> {
        let home = home_for(settings)?;
        let named = match &settings.plan_home {
            Some(plan) => {
                crate::model_subscriptions::turn_plan(Path::new(plan)).map(|p| format!("plan:{p}"))
            }
            None => Some(home.clone()),
        };
        let key = named.map(|named| {
            fingerprint(
                &acp_argv(&self.0.cmd, &named),
                &super::bot_env(settings),
                settings,
                &self.0.home,
                chosen,
            )
        });
        let env = super::bot_env(settings);
        let token = env.get("HUB_TOKEN").map_or("", String::as_str);
        let held = self.inner().agent.take();
        let (held, pooled) = match (held, &key) {
            (Some(agent), _) => (Some(agent), false),
            (None, Some(key)) => {
                let agent = self.0.keeper.take::<Agent>(thread, key, token).await;
                let pooled = agent.is_some();
                (agent, pooled)
            }
            (None, None) => {
                self.0.keeper.release(thread).await;
                (None, false)
            }
        };
        if let Some(mut agent) = held {
            let saved = self.inner().provider.clone();
            if key.is_some()
                && agent.key == key
                && agent.alive()
                && agent.session.is_some()
                && agent.session == saved
                && (pooled || agent.lend(token))
            {
                // What it wrote while kept is read while it still goes nowhere.
                agent.stderr.settle().await;
                agent.stderr.clear();
                agent.attach(Some(self.inner().tx.clone()));
                // This turn is the one any wake asked for; a later keep is given its own attempt's wake.
                agent.wake = None;
                let scrub = agent.scrub.take();
                {
                    let mut waiting = agent.waiting();
                    waiting.until = None;
                    waiting.after = masked_start(&waiting.after, scrub.as_deref(), LATE_CHARS);
                }
                if let Some(plan) = &agent._plan {
                    plan.hide_current();
                }
                self.0.allocation.mark();
                let mut inner = self.inner();
                inner.warm.get_or_insert(pooled);
                inner.units.extend(agent.unit.clone());
                if !inner.marks.contains(&agent.mark) {
                    inner.marks.push(agent.mark.clone());
                }
                drop(inner);
                return Ok((agent, true));
            }
            agent.stop().await;
        }
        let agent = self.spawn(settings, &home, key)?;
        {
            let mut inner = self.inner();
            inner.warm.get_or_insert(false);
            if !inner.marks.contains(&agent.mark) {
                inner.marks.push(agent.mark.clone());
            }
        }
        Ok((agent, false))
    }

    pub async fn start_turn(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        let turn = uuid::Uuid::new_v4().to_string();
        let busy = || failed("Antigravity is unavailable or already running a turn");
        let settings = {
            let inner = self.inner();
            if !inner.up || inner.thread.as_deref() != Some(thread_id) || inner.turn.is_some() {
                return Err(busy());
            }
            inner.settings.clone().unwrap_or_default()
        };
        let (model, effort) = model_effort(&settings, effort)?;
        let (agent, warm) = self.agent(thread_id, &settings, (&model, &effort)).await?;
        let unused = {
            let mut inner = self.inner();
            if !inner.up || inner.turn.is_some() {
                Some(agent)
            } else {
                inner.flagged = false;
                inner.cancelled = false;
                inner.proc = Some(agent.proc.clone());
                inner.turn = Some(turn.clone());
                let host = self.clone();
                let (tid, id, text) = (thread_id.to_string(), turn.clone(), text.to_string());
                inner.reader = Some(tokio::spawn(async move {
                    host.run(&tid, &id, &text, (&model, &effort), agent, warm)
                        .await
                }));
                let _ = inner.tx.send(event(
                    "status",
                    Some(thread_id),
                    Some(&turn),
                    json!({"state": "active"}),
                ));
                None
            }
        };
        if let Some(agent) = unused {
            agent.stop().await;
            return Err(busy());
        }
        Ok(turn)
    }

    /// The turn's one reader: it alone says how the turn ended.
    async fn run(
        &self,
        tid: &str,
        turn: &str,
        text: &str,
        (model, effort): (&str, &str),
        mut agent: Agent,
        mut warm: bool,
    ) {
        let mut stream = Stream::default();
        let settings = self.inner().settings.clone().unwrap_or_default();
        let scrub = crate::redact::Redactor::new(&crate::redact::env_secrets(&settings.env));
        let oauth =
            auth_method(&super::bot_env(&settings), settings.plan_home.is_some()) == AUTH_METHOD;
        let end = loop {
            let end = {
                let mut c = Conv {
                    tid,
                    turn,
                    agent: &mut agent,
                    stream: &mut stream,
                    scrub: &scrub,
                    oauth,
                };
                self.converse(&mut c, text, model, effort, warm).await
            };
            // A kept process gone before the prompt went: a new one resumes the saved conversation instead. Once the
            // prompt went, nothing is sent again.
            if !(warm && matches!(end, End::Closed(_)) && !stream.prompting && self.inner().up) {
                break end;
            }
            warm = false;
            agent.stop().await;
            // A stop while the old one went owns the host now: no new process it would never reap.
            let ours = |inner: &Inner| inner.up && inner.turn.as_deref() == Some(turn);
            if !ours(&self.inner()) {
                break end;
            }
            let key = agent.key.clone();
            let respawned = home_for(&settings).and_then(|home| self.spawn(&settings, &home, key));
            match respawned {
                Ok(new) => {
                    agent = new;
                    let stored = {
                        let mut inner = self.inner();
                        ours(&inner) && {
                            inner.proc = Some(agent.proc.clone());
                            if !inner.marks.contains(&agent.mark) {
                                inner.marks.push(agent.mark.clone());
                            }
                            true
                        }
                    };
                    if !stored {
                        agent.stop().await;
                        break end;
                    }
                    stream = Stream::default();
                }
                Err(e) => break End::Failed(e.to_string().into()),
            }
        };
        {
            let mut inner = self.inner();
            inner.live = None;
            inner.steering = None;
        }
        // agy answered the prompt cleanly and goes on: it stays for the thread's next turn (`release`). A failed answer
        // (a step error, a refusal, a cut-off) ends it like any failure, its stderr read for the turn's error.
        let clean = matches!(&end, End::Result(result, None)
            if stopped(result["stopReason"].as_str().unwrap_or("end_turn")).is_none());
        let healthy = clean && agent.alive();
        let kept = healthy && {
            let mut inner = self.inner();
            inner.up && inner.turn.as_deref() == Some(turn) && {
                inner.proc = None;
                true
            }
        };
        let mut code = None;
        if !kept {
            // Its input closes: agy takes that as the end of its work and exits.
            drop(agent.io.stdin.lock().await.take());
            // A stopped turn says nothing more, so nothing waits for its code.
            if self.inner().up {
                let wait = if matches!(end, End::Closed(_)) {
                    STOP_GRACE
                } else {
                    EXIT_WAIT
                };
                code = super::exit_within(agent.proc.exited.clone(), wait).await;
            }
            // Gone, its group with it, before the turn ends: the next turn is never admitted beside it.
            agent.proc.reap().await;
            agent.stderr.drained().await;
        } else {
            agent.stderr.settle().await;
        }
        let stderr = agent.stderr.tail();
        if kept {
            // Held before the turn ends, so the next turn finds it; a stop meanwhile stops it here.
            let left = {
                let mut inner = self.inner();
                if inner.up {
                    inner.agent = Some(agent);
                    None
                } else {
                    Some(agent)
                }
            };
            if let Some(agent) = left {
                agent.stop().await;
            }
        }
        match end {
            End::Result(result, failure) => {
                self.finish(tid, turn, &result, failure, &stream, &stderr)
            }
            // A continuation that failed: the first answer's usage is still the turn's.
            End::Failed(error) => {
                self.tokens(tid, turn, stream.spent);
                self.fail(tid, turn, &error, &stderr)
            }
            End::Closed(why) => {
                self.tokens(tid, turn, stream.spent);
                if let Some(why) = &why {
                    log(&format!("Antigravity stream failed: {why}"));
                }
                self.fail_closed(tid, turn, code, why.as_deref(), &stderr, &stream);
            }
            // The saved conversation stays as it was: a continuation must not run on another one.
            End::Mismatch(error) => self.end(
                tid,
                turn,
                event(
                    "turn_failed",
                    Some(tid),
                    Some(turn),
                    json!({"error": error, "limit": false}),
                ),
            ),
        }
    }

    /// The turn's whole conversation with agy, from `initialize` (in a process already running, from the model and
    /// effort) to the prompt's answer.
    async fn converse(
        &self,
        c: &mut Conv<'_>,
        text: &str,
        model: &str,
        effort: &str,
        warm: bool,
    ) -> End {
        let settings = self.inner().settings.clone().unwrap_or_default();
        let opened = match (warm, c.agent.session.clone()) {
            (true, Some(session)) => Ok((session, c.agent.options.clone(), false)),
            _ => self
                .open(c, &settings)
                .await
                .map(|(session, options)| (session, options, c.stream.staged.is_none())),
        };
        let (session, mut options, resumed) = match opened {
            Ok(opened) => opened,
            Err(end) => return end,
        };
        c.stream.session = session.clone();
        c.agent.session = Some(session.clone());
        c.agent.options = options.clone();
        // agy can resume a conversation without naming its config options (T3 Code 2325ccf6ae: a Google account's,
        // after a restart). The model is set all the same and the options agy answers with are the session's from
        // then on; a refusal fails the turn and ends its process, so the next turn opens the conversation again.
        let recovered = resumed && option(&options, |o| o["id"] == "model").is_none();
        // On that recovery only what agy itself answers counts: an answer naming no options confirms nothing.
        let mut said = true;
        if recovered {
            match self.set(c, &session, &options, "model", model).await {
                Ok((now, true)) if option(&now, |o| o["id"] == "model").is_some() => options = now,
                Ok(_) => return End::Failed(UNLISTED.into()),
                Err(end) => return end,
            }
        }
        match model_value(&options, model, effort) {
            Err(e) => return End::Failed(e.into()),
            Ok(Some(value)) => match self.set(c, &session, &options, "model", &value).await {
                Ok((now, from_agy)) => (options, said) = (now, said && from_agy),
                Err(end) => return end,
            },
            Ok(None) => {}
        }
        if let Some(id) = effort_option(&options, effort) {
            match self.set(c, &session, &options, &id, effort).await {
                Ok((now, from_agy)) => (options, said) = (now, said && from_agy),
                Err(end) => return end,
            }
        }
        // The model and effort agy runs on are unknown until it says both: no prompt on a guessed one, nor on another
        // model at the bot's effort.
        if recovered && !(said && settings_held(&options, model, effort)) {
            return End::Failed(UNLISTED.into());
        }
        c.agent.options = options;
        self.prompt(c, &session, text).await
    }

    /// `initialize`, `authenticate` and the thread's conversation resumed or begun: its id and config options.
    async fn open(&self, c: &mut Conv<'_>, settings: &Settings) -> Result<(String, Value), End> {
        let plan = settings.plan_home.is_some();
        let init = match self
            .call(c, "initialize", initialize_params(), Some(START_WAIT))
            .await
        {
            Ok(Answer::Ok(v)) => v,
            Ok(a) => {
                return Err(End::Failed(refused_failure(
                    "initialize",
                    a,
                    c.scrub,
                    crate::util::epoch_s(),
                )))
            }
            Err(why) => return Err(End::Closed(why)),
        };
        c.agent.steers = steers_with_prompt(&init);
        let method = auth_method(&super::bot_env(settings), plan);
        match self
            .call(
                c,
                "authenticate",
                json!({"methodId": method}),
                Some(REQUEST_WAIT),
            )
            .await
        {
            Ok(Answer::Ok(_)) => {}
            Ok(a) if plan => {
                return Err(End::Failed(refused_failure(
                    "authenticate",
                    a,
                    c.scrub,
                    crate::util::epoch_s(),
                )))
            }
            // The session says whether the computer's own sign-in holds at all.
            Ok(a) => log(&format!(
                "Antigravity: {}",
                refused("authenticate", a, c.scrub)
            )),
            Err(why) => return Err(End::Closed(why)),
        }
        let servers = servers(settings, &init, Some(c.agent.proc.lease.path()));
        let saved = self.inner().provider.clone();
        let mut resumed = None;
        if let Some(saved) = saved {
            // Resumed, as T3 Code does: a load would replay the conversation's history as updates.
            let method = acp::resume_method(&init).unwrap_or_default();
            let answer = if method.is_empty() {
                Answer::Err(json!({"message": "this agy cannot resume a conversation"}))
            } else {
                let params = acp::open_session(&saved, &settings.cwd, servers.clone());
                let params = with_skills(params, &init, settings);
                match self.call(c, method, params, Some(SESSION_WAIT)).await {
                    Ok(a) => a,
                    Err(why) => return Err(End::Closed(why)),
                }
            };
            match answer {
                Answer::Ok(v) => resumed = Some((saved, v)),
                Answer::Err(e) if signed_out(&e) || is_acp_network_error(&e) => {
                    return Err(End::Failed(refused_failure(
                        method,
                        Answer::Err(e),
                        c.scrub,
                        crate::util::epoch_s(),
                    )))
                }
                Answer::Err(_) if settings.require_existing_session => {
                    return Err(End::Mismatch(LOST))
                }
                Answer::Late if settings.require_existing_session => {
                    return Err(End::Mismatch(UNCONFIRMED))
                }
                // agy could not resume it: a new conversation takes its place, given everything when that is to hand.
                _ => c.stream.restored = true,
            }
        }
        let (session, setup) = match resumed {
            Some(resumed) => resumed,
            None => {
                let params = with_skills(acp::new_session(&settings.cwd, servers), &init, settings);
                let v = match self
                    .call(c, "session/new", params, Some(SESSION_WAIT))
                    .await
                {
                    Ok(Answer::Ok(v)) => v,
                    Ok(a) => {
                        return Err(End::Failed(refused_failure(
                            "session/new",
                            a,
                            c.scrub,
                            crate::util::epoch_s(),
                        )))
                    }
                    Err(why) => return Err(End::Closed(why)),
                };
                // Kept as agy named it, which its updates name it by too.
                let Some(id) = v["sessionId"]
                    .as_str()
                    .filter(|id| conversation(id).is_some())
                    .map(String::from)
                else {
                    return Err(End::Failed(
                        "Antigravity session/new named no conversation".into(),
                    ));
                };
                c.stream.staged = Some(id.clone());
                (id, v)
            }
        };
        Ok((session, setup["configOptions"].clone()))
    }

    /// The turn's prompt in `session`, and how agy answered it.
    async fn prompt(&self, c: &mut Conv<'_>, session: &str, text: &str) -> End {
        let full = if c.stream.restored {
            self.inner().full_prompt.take()
        } else {
            None
        };
        let prompt = match full {
            Some(full) => {
                c.stream.told_all = true;
                self.emit(event(
                    "diagnostic",
                    Some(c.tid),
                    Some(c.turn),
                    json!({"text": super::claude::RESTORING}),
                ));
                full
            }
            None => text.to_string(),
        };
        let native = session_log(&c.agent.home, session);
        let mut prompt = prompt;
        let mut continued = false;
        let (answer, failure) = loop {
            // Where the session log stands before the prompt, so only the steps it adds are read after.
            let path = native.clone();
            let before = tokio::task::spawn_blocking(move || last_step(&path))
                .await
                .ok()
                .flatten();
            let params = acp::prompt(session, &prompt);
            let mut answer = match self.call(c, "session/prompt", params, None).await {
                // An answer with neither a result nor an error is no answer.
                Ok(Answer::Ok(result)) if !result.is_object() => Answer::Err(
                    json!({"message": "Antigravity answered the prompt with no result"}),
                ),
                Ok(a) => a,
                Err(why) => return End::Closed(why),
            };
            // Work of this turn's agy goes on with (a command, a schedule, a child agent): the turn waits for what agy
            // says once it ends (`hold`).
            if let Answer::Ok(result) = &mut answer {
                let stop = result["stopReason"].as_str().unwrap_or("end_turn");
                if stop == "end_turn" && self.work(c).await.total() > 0 {
                    match self.hold(c).await {
                        Ok(true) => result["stopReason"] = json!("cancelled"),
                        Ok(false) => {}
                        Err(why) => {
                            // The stream closed while agy's work went on: this prompt's usage is still the turn's.
                            c.stream.spend(result);
                            return End::Closed(why);
                        }
                    }
                }
            }
            // An end_turn whose last step records an error: the model API failed and agy streamed that as its answer. A
            // prompt agy went silent on is read the same way: its log may say why (T3 Code's outcome check on retiring
            // it). A typed refusal (the quota) reads it too, for the reset it names.
            let refused = matches!(&answer, Answer::Ok(r) if r["stopReason"] == "refusal");
            let read_log = match &answer {
                Answer::Ok(result) => {
                    refused || stopped(result["stopReason"].as_str().unwrap_or_default()).is_none()
                }
                Answer::Late => true,
                Answer::Err(_) => false,
            };
            let error = match before.filter(|_| read_log) {
                Some(before) => {
                    let path = native.clone();
                    tokio::task::spawn_blocking(move || step_error(&path, before))
                        .await
                        .ok()
                        .flatten()
                }
                None => None,
            };
            // The edge lost the model's answer: agy goes on in the same conversation, once a turn (T3 Code's). Only a
            // prompt agy ended: a silent one is still open, a cancelled one was stopped, and a refusal is the quota.
            if let Some((text, answered)) = &error {
                let ended =
                    !refused && matches!(&answer, Answer::Ok(r) if r["stopReason"] != "cancelled");
                if !continued && ended && lost_answer(text, *answered) {
                    continued = true;
                    if let Answer::Ok(result) = &answer {
                        c.stream.spend(result);
                    }
                    // Its reply starts a paragraph of its own, whether or not agy names its messages.
                    c.stream.new_message = true;
                    log("Antigravity: a 404 came after the model answered; telling it to continue");
                    prompt = CONTINUE.into();
                    continue;
                }
            }
            // A continuation's 404 is never an unknown model: the model answered earlier in this turn.
            let now = crate::util::epoch_s();
            let notice = c.stream.notice.take();
            let failure = error
                .map(|(text, answered)| {
                    step_failure(&text, answered || continued, refused, now, c.scrub)
                })
                .or_else(|| {
                    // agy's quota notice in place of an answer: the usage limit, with the reset it names.
                    let reset = reset_at(&notice?, now);
                    Some(Failure::usage_limit(quota_failure(reset.clone()), reset))
                });
            break (answer, failure);
        };
        let mut inner = self.inner();
        let stream = &mut *c.stream;
        let ok = matches!(&answer, Answer::Ok(result)
            if failure.is_none() && stopped(result["stopReason"].as_str().unwrap_or_default()).is_none());
        // A refusal before any work leaves the saved conversation as it was.
        if ok || stream.worked {
            if let Err(e) = self.commit(&mut inner, stream) {
                return End::Closed(Some(e));
            }
        }
        self.let_broken_go(&mut inner, failure.as_ref().map(|f| f.text.as_str()));
        match answer {
            Answer::Ok(result) => {
                let stop = result["stopReason"].as_str().unwrap_or_default();
                // A turn told everything that completed in the conversation it began holds the history. Its answer
                // stands if that is not written down: the next turn is told everything again.
                if ok
                    && stop != "cancelled"
                    && stream.restored
                    && stream.told_all
                    && inner.needs_history
                {
                    let cid = inner.provider.clone().unwrap_or_default();
                    if let Err(e) = self.save(&mut inner, &cid, false) {
                        log(&format!(
                            "Antigravity: could not note the conversation holds its history: {e}"
                        ));
                    }
                }
                End::Result(result, failure)
            }
            Answer::Err(e) => End::Failed(said_failure(&e, c.scrub, crate::util::epoch_s())),
            // agy went silent on the prompt: the turn fails, and its process goes with it (`run`).
            Answer::Late => End::Failed(failure.unwrap_or_else(|| silent(PROMPT_SILENCE).into())),
        }
    }

    /// Set the session's config option `id` to `value`: the session's options as they are now, as agy says them, else
    /// `options` with that value current; and whether agy said them.
    async fn set(
        &self,
        c: &mut Conv<'_>,
        session: &str,
        options: &Value,
        id: &str,
        value: &str,
    ) -> Result<(Value, bool), End> {
        let params = json!({"sessionId": session, "configId": id, "value": value});
        match self
            .call(c, "session/set_config_option", params, Some(REQUEST_WAIT))
            .await
        {
            Ok(Answer::Ok(v)) => Ok(match v.get("configOptions").filter(|o| o.is_array()) {
                Some(now) => (now.clone(), true),
                None => {
                    let mut now = options.clone();
                    if let Some(o) = now
                        .as_array_mut()
                        .and_then(|all| all.iter_mut().find(|o| o["id"] == id))
                    {
                        o["currentValue"] = json!(value);
                    }
                    (now, false)
                }
            }),
            Ok(a) => Err(End::Failed(refused_failure(
                "session/set_config_option",
                a,
                c.scrub,
                crate::util::epoch_s(),
            ))),
            Err(why) => Err(End::Closed(why)),
        }
    }

    /// Send `method` and read agy's stream until it answers, within `wait` when given: what agy asks meanwhile is
    /// answered, and the session's updates once the prompt went are the turn's events. The prompt is Late once agy has
    /// said nothing of it for PROMPT_SILENCE while no tool it started is running (T3 Code's inactivity watchdog). Err(why) when the stream ended
    /// (None: it closed, or the turn stopped).
    async fn call(
        &self,
        c: &mut Conv<'_>,
        method: &str,
        params: Value,
        wait: Option<Duration>,
    ) -> Result<Answer, Option<String>> {
        let id = c.agent.io.next.fetch_add(1, Ordering::SeqCst) + 1;
        let gate = match method {
            "session/prompt" => Some(self.0.gate.lock().await),
            _ => None,
        };
        if gate.is_some() && !self.inner().up {
            return Err(None);
        }
        // A stop after the turn's last prompt answered: the turn ends as stopped, and nothing more goes to agy.
        if gate.is_some() && c.stream.prompting && self.inner().cancelled {
            return Ok(Answer::Ok(json!({"stopReason": "cancelled"})));
        }
        let prompted = (method == "session/prompt").then(|| text_of(&params["sessionId"]));
        // What agy asked while kept is this turn's to answer, as it answers what it asks during the turn.
        c.agent.waiting().held = 0;
        for (asked, params) in std::mem::take(&mut c.agent.held) {
            let reply = acp::answer(
                asked,
                "session/request_permission",
                &params,
                acp::Permission::Give,
            );
            write(&c.agent.io, &reply).await?;
        }
        write(&c.agent.io, &acp::request(id, method, params)).await?;
        // The prompt went: updates from here on are the turn's, and a stop of the turn is agy's `session/cancel`, which
        // agy reads only after the prompt. An agy that takes a steer takes it from now until it has answered.
        if let Some(session) = prompted {
            c.stream.prompting = true;
            {
                let mut inner = self.inner();
                inner.live = Some((c.agent.io.stdin.clone(), session.clone()));
                if c.agent.steers {
                    inner.steering = Some(Steering {
                        stdin: c.agent.io.stdin.clone(),
                        session,
                        next: c.agent.io.next.clone(),
                        open: vec![id],
                    });
                }
            }
            // What agy said while kept after its wake went starts this turn's reply: the thread sees it too.
            let after = std::mem::take(&mut c.agent.waiting().after);
            if !after.trim().is_empty() {
                super::add_piece(&mut c.stream.reply, false, after.trim());
                let piece = super::add_piece(&mut c.stream.streamed, false, after.trim());
                c.stream.new_message = true;
                self.emit(acp::text_delta(Some(c.tid), Some(c.turn), &piece));
            }
        }
        drop(gate);
        let by = wait.map(|w| tokio::time::Instant::now() + w);
        let watched = method == "session/prompt";
        let mut heard = tokio::time::Instant::now();
        let mut answered = vec![];
        loop {
            let quiet = (watched && c.stream.running.is_empty() && c.stream.children.is_empty())
                .then(|| heard + PROMPT_SILENCE);
            // A steer given up before agy read it may leave nothing more to wait for.
            let got = !answered.is_empty();
            let done = |i: &Inner| got && i.steering.as_ref().is_some_and(|s| s.open.is_empty());
            let at = by.into_iter().chain(quiet).min();
            let (asked, reply) = match self.read(c, at, &done).await? {
                Next::Response(asked, reply) => (asked, reply),
                Next::Late => return Ok(Answer::Late),
                Next::Asked => {
                    heard = tokio::time::Instant::now();
                    continue;
                }
                Next::Update { kind, .. } => {
                    if PROGRESS.contains(&kind.as_str()) {
                        heard = tokio::time::Instant::now();
                    }
                    continue;
                }
                Next::Woken => {
                    self.inner().steering = None;
                    return Ok(last_answer(answered));
                }
            };
            let Some(asked) = asked.as_i64() else {
                continue;
            };
            // The prompt and each steer of it: the turn goes on until agy has answered the last of them.
            let (ours, left) = {
                let mut inner = self.inner();
                match inner.steering.as_mut() {
                    Some(s) if s.open.contains(&asked) => {
                        s.open.retain(|o| *o != asked);
                        let left = !s.open.is_empty();
                        if !left {
                            inner.steering = None;
                        }
                        (true, left)
                    }
                    _ => (asked == id, false),
                }
            };
            if ours {
                answered.push((asked, reply));
                if !left {
                    return Ok(last_answer(answered));
                }
            }
        }
    }

    /// What agy says next that its caller acts on: an answer, a request of agy's (answered), an update of the turn's (its
    /// events sent on the way), Late once `by` has passed, or Woken once `until` holds (looked at again whenever
    /// `Shared::wake` is told).
    async fn read(
        &self,
        c: &mut Conv<'_>,
        by: Option<tokio::time::Instant>,
        until: &(dyn Fn(&Inner) -> bool + Sync),
    ) -> Result<Next, Option<String>> {
        loop {
            let wake = self.0.wake.notified();
            tokio::pin!(wake);
            wake.as_mut().enable();
            if until(&self.inner()) {
                return Ok(Next::Woken);
            }
            // Reading a line is cancel safe: one cut short by the stop or the time is read whole by the next read.
            let until = c.agent.io.until;
            let at = by.into_iter().chain(until).min();
            let exited = super::exit(c.agent.proc.exited.clone());
            let line = async {
                match at {
                    Some(at) => tokio::time::timeout_at(at, c.agent.io.stdout.next())
                        .await
                        .ok(),
                    None => Some(c.agent.io.stdout.next().await),
                }
            };
            let next = tokio::select! {
                _ = &mut wake => continue,
                // What agy wrote is still read, but the end of its output is not waited for: a program it left in a
                // session of its own may hold it open for as long as it runs.
                _ = exited, if until.is_none() => {
                    c.agent.io.until = Some(tokio::time::Instant::now() + HELD_OUTPUT_GRACE);
                    continue;
                }
                next = line => match next {
                    Some(next) => next,
                    None if until.is_some_and(|at| at <= tokio::time::Instant::now()) => return Err(None),
                    None => return Ok(Next::Late),
                },
            };
            let msg = match next {
                Ok(Some(Line::Message(v))) => v,
                Ok(None) => return Err(None),
                Err(e) => return Err(Some(e.to_string())),
                Ok(Some(Line::Text(line))) => {
                    // Its link is never passed on or kept: no person is there to open it.
                    if line.starts_with(AUTH_LINK) {
                        if !c.oauth {
                            continue;
                        }
                        return Err(Some(
                            "Authentication required: Antigravity asked for a Google sign-in in a browser".into(),
                        ));
                    }
                    // A banner or warning: skipped, and the last few kept, redacted, for a failure's error.
                    let stream = &mut *c.stream;
                    stream.skipped_count += 1;
                    if stream.skipped_count > SKIP_MAX {
                        return Err(Some("too many lines that are not JSON".into()));
                    }
                    let kept = crate::run_diagnostics::safe(&line, c.scrub);
                    stream
                        .skipped
                        .push(kept.trim().chars().take(KEPT_CHARS).collect());
                    if stream.skipped.len() > SKIP_KEPT {
                        stream.skipped.remove(0);
                    }
                    continue;
                }
            };
            if !self.inner().up {
                return Err(None);
            }
            match acp::classify(&msg) {
                Message::Response { id, reply } => return Ok(Next::Response(id, reply)),
                // agy asks its client: a tool's permission is given, as the turn runs with every permission (T3 Code
                // keeps such a session in its `default` mode and answers; the CLI refuses `yolo`). A question to its
                // user is cancelled, as no one is there to answer it, and the reply says what it asked.
                Message::Request {
                    id: asked,
                    method,
                    params,
                } => {
                    let reply = acp::answer(asked, &method, &params, acp::Permission::Give);
                    write(&c.agent.io, &reply).await?;
                    if let Some(question) = acp::question(&method, &params) {
                        if c.stream.prompting {
                            self.unanswered(c.tid, c.turn, c.stream, &question, c.scrub);
                        }
                    }
                    return Ok(Next::Asked);
                }
                Message::Notification { method, params } if method == "session/update" => {
                    let (p, u) = (&params, &params["update"]);
                    let ended = track(&c.agent.outliving, u);
                    if c.stream.prompting && text_of(&p["sessionId"]) == c.stream.session {
                        let done = {
                            let mut inner = self.inner();
                            self.on_update(&mut inner, c.tid, c.turn, c.stream, u)
                        };
                        done.map_err(Some)?;
                        let kind = text_of(&u["sessionUpdate"]);
                        return Ok(Next::Update { kind, ended });
                    }
                }
                _ => {}
            }
        }
    }

    /// What this turn started that agy goes on with: its commands and schedules still running (`outlives`) and its
    /// child agents still at work (`children_at_work`). Work a past turn left is not this turn's to wait on: it only
    /// keeps the process (`Session::background`).
    async fn work(&self, c: &Conv<'_>) -> Work {
        let mut work = Work::default();
        for (id, schedule) in c
            .agent
            .outliving
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .iter()
        {
            if c.stream
                .tools
                .iter()
                .any(|t| t.as_str() == Some(id.as_str()))
            {
                *(if *schedule {
                    &mut work.schedules
                } else {
                    &mut work.commands
                }) += 1;
            }
        }
        if !c.stream.children.is_empty() {
            let launches: Vec<String> = c.stream.children.iter().map(text_of).collect();
            let (home, root) = (PathBuf::from(&c.agent.home), c.stream.session.clone());
            work.children = tokio::task::spawn_blocking(move || {
                children_at_work(&home, &root, Some(&launches))
            })
            .await
            .unwrap_or(0);
        }
        work
    }

    /// After agy answered the prompt with work of this turn's still going on (`work`), the turn stays open as T3 Code
    /// keeps it: agy wakes when that ends and replies by itself, with no prompt open, each reply ending with a
    /// `usage_update`. The turn ends once nothing is left and that reply has ended, or SETTLE after the last ended with
    /// no reply begun. A schedule or a child agent is waited for until it ends (a schedule's wake), the turn is
    /// stopped or its run's time is up; agy can lose a command's end, so a turn waiting only on commands ends after
    /// COMMAND_HOLD with nothing heard, its process kept past the idle time while they run. Children are looked for
    /// again every CHILD_POLL, as agy says nothing of their end. True when a stop of the turn ended it.
    async fn hold(&self, c: &mut Conv<'_>) -> Result<bool, Option<String>> {
        let (mut heard, mut replying, mut replied) = (tokio::time::Instant::now(), false, false);
        let mut before = usize::MAX;
        loop {
            let work = self.work(c).await;
            // Work that ended is replied to after it.
            if work.total() < before {
                replied = false;
            }
            before = work.total();
            if work.total() == 0 && replied {
                return Ok(false);
            }
            let quiet = if work.schedules + work.children > 0 {
                None
            } else if work.commands > 0 {
                Some(heard + COMMAND_HOLD)
            } else if replying {
                Some(heard + REPLY_QUIET)
            } else {
                Some(heard + SETTLE)
            };
            let poll =
                (!c.stream.children.is_empty()).then(|| tokio::time::Instant::now() + CHILD_POLL);
            let stopped = |i: &Inner| i.cancelled;
            match self
                .read(c, quiet.into_iter().chain(poll).min(), &stopped)
                .await?
            {
                Next::Late if quiet.is_some_and(|q| tokio::time::Instant::now() >= q) => {
                    return Ok(false)
                }
                Next::Late => {}
                Next::Woken => return Ok(true),
                Next::Update { kind, ended } => {
                    heard = tokio::time::Instant::now();
                    if ended {
                        replied = false;
                    }
                    if kind == "usage_update" {
                        replied |= std::mem::take(&mut replying);
                    } else if !ended && REPLY_KINDS.contains(&kind.as_str()) {
                        // The update that ends a command or schedule is not its reply.
                        (replying, replied) = (true, false);
                    }
                }
                Next::Asked => heard = tokio::time::Instant::now(),
                Next::Response(..) => {}
            }
        }
    }

    /// A question agy asked its user during the turn, which was cancelled: a paragraph of the reply says what it was,
    /// so it reaches the task the turn runs for.
    fn unanswered(
        &self,
        tid: &str,
        turn: &str,
        stream: &mut Stream,
        question: &str,
        scrub: &crate::redact::Redactor,
    ) {
        let note = question_note(question, scrub);
        let piece = super::add_piece(&mut stream.streamed, true, &note);
        stream.questions.push(note);
        stream.new_message = true;
        self.emit(acp::text_delta(Some(tid), Some(turn), &piece));
    }

    /// One of the turn's session updates; Err ends the stream.
    fn on_update(
        &self,
        inner: &mut Inner,
        tid: &str,
        turn: &str,
        stream: &mut Stream,
        u: &Value,
    ) -> Result<(), String> {
        let text = acp::chunk(u).filter(|t| t.is_string());
        let (tid, turn) = (Some(tid), Some(turn));
        match u["sessionUpdate"].as_str().unwrap_or_default() {
            "agent_message_chunk" => match text.and_then(Value::as_str) {
                // agy's quota notice is no answer and no work: the turn fails on it (`run`), unless more of the reply
                // follows, when it was the model's own words.
                Some(text) if quota_notice(text) => stream.notice = Some(text.to_string()),
                // agy's line break after it is still the notice's.
                Some(text) if text.trim().is_empty() && stream.notice.is_some() => {
                    stream.notice.get_or_insert_default().push_str(text)
                }
                text => {
                    stream.worked = true;
                    let quoted = text.and_then(|_| stream.notice.take());
                    for text in quoted.as_deref().into_iter().chain(text) {
                        let moved = acp::new_message(&mut stream.message, u);
                        let new_message = std::mem::take(&mut stream.new_message) || moved;
                        if moved {
                            stream.reply.clear();
                        }
                        super::add_piece(&mut stream.reply, new_message, text);
                        let piece = super::add_piece(&mut stream.streamed, new_message, text);
                        let _ = inner.tx.send(acp::text_delta(tid, turn, &piece));
                    }
                }
            },
            "agent_thought_chunk" => {
                stream.worked = true;
                if let Some(text) = text {
                    let _ = inner.tx.send(acp::thought_delta(tid, turn, text));
                }
            }
            // A tool call ends the message before it. It is reported once, by its kind, never its title or input:
            // from its update when that comes first, so a tool that ran always counts as one.
            kind @ ("tool_call" | "tool_call_update") => {
                stream.worked = true;
                let id = u.get("toolCallId").cloned().unwrap_or(Value::Null);
                // A child agent works on after its launch completes, and agy says nothing of its end; a launch that
                // failed started none (T3 Code's subagent status).
                if u["status"] == "failed" {
                    stream.children.retain(|t| *t != id);
                } else if launches_child(u) && !stream.children.contains(&id) {
                    stream.children.push(id.clone());
                }
                // Running until it says it completed or failed; a call that names no status is pending (ACP's).
                match u["status"].as_str() {
                    Some("completed" | "failed") => stream.running.retain(|t| *t != id),
                    Some("pending" | "in_progress") | None
                        if !id.is_null()
                            && (kind == "tool_call" || u["status"].is_string())
                            && !stream.running.contains(&id) =>
                    {
                        stream.running.push(id.clone())
                    }
                    _ => {}
                }
                if id.is_null() || !stream.tools.contains(&id) {
                    stream.reply.clear();
                    stream.new_message = true;
                    if !id.is_null() {
                        stream.tools.push(id);
                    }
                    let _ = inner.tx.send(acp::tool_started(tid, turn, u));
                }
            }
            "plan" => stream.worked = true,
            _ => {}
        }
        if stream.worked {
            self.commit(inner, stream)?;
        }
        Ok(())
    }

    /// The turn's events from the prompt's answer.
    fn finish(
        &self,
        tid: &str,
        turn: &str,
        result: &Value,
        failure: Option<Failure>,
        stream: &Stream,
        stderr: &str,
    ) {
        // A turn stopped meanwhile says nothing more: no usage or answer after the stop.
        {
            let inner = self.inner();
            if !inner.up || inner.turn.as_deref() != Some(turn) {
                return;
            }
        }
        let (i, o, c) = usage(result);
        let (si, so, sc) = stream.spent;
        self.tokens(tid, turn, (i + si, o + so, c + sc));
        let stop = result["stopReason"].as_str().unwrap_or("end_turn");
        // A refusal's failure from the session log is the quota with its reset; any other stop says why it stopped.
        let failure = match (stop, failure) {
            ("refusal", Some(f)) => Some(f),
            (_, f) => stopped(stop).or(f),
        };
        if let Some(failure) = failure {
            return self.fail(tid, turn, &failure, stderr);
        }
        let reply = std::iter::once(stream.reply.trim())
            .filter(|text| !text.is_empty())
            .chain(stream.questions.iter().map(String::as_str))
            .collect::<Vec<_>>()
            .join("\n\n");
        self.emit(event(
            "message",
            Some(tid),
            Some(turn),
            json!({"text": reply, "final": true}),
        ));
        self.end(
            tid,
            turn,
            event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": acp::completed_status(stop)}),
            ),
        );
    }

    /// What the turn's prompts spent. A refusal before any model call spent nothing, and says so by sending no usage:
    /// the hub may queue it again.
    /// A turn stopped meanwhile says nothing more.
    fn tokens(&self, tid: &str, turn: &str, (i, o, c): (i64, i64, i64)) {
        let ours = {
            let inner = self.inner();
            inner.up && inner.turn.as_deref() == Some(turn)
        };
        if ours && i + o + c > 0 {
            self.emit(event(
                "tokens",
                Some(tid),
                Some(turn),
                json!({"input": i + c, "output": o, "cached": c, "total": i + c + o, "usage": {"input": i + c, "cached": c, "output": o}}),
            ));
        }
    }

    /// A turn agy refused: one failure carrying what it printed too (stderr, redacted and bounded:
    /// run_diagnostics::Stderr), which may name the reason a refusal does not, a sign-in or a quota. Structured
    /// `class` / `code` / `resets_at` / `capacity` fields travel with the event so `backend/login_holds.py` can hold
    /// spent or signed-out pool plans and rotate to healthy ones. `verify` is the link a person verifies the Google
    /// account at, when that is why: kept whole in its own field (`verify_url`), since the error's words are cut and
    /// scrubbed of long runs on their way to the server.
    fn fail(&self, tid: &str, turn: &str, failure: &Failure, stderr: &str) {
        // The quota (a typed refusal, or the session log's QUOTA_EXHAUSTED) is a usage limit whatever stderr says.
        let usage_limit =
            failure.class == Some(super::failure::USAGE_LIMIT) || failure.text.starts_with(QUOTA);
        let error = with_said(&failure.text, stderr.trim());
        let limit = failure.class != Some(super::failure::PERMISSION_ERROR)
            && (usage_limit || is_limit(&error));
        let mut fields = json!({"error": error, "limit": limit});
        failure.apply_fields(&mut fields);
        self.end(
            tid,
            turn,
            event("turn_failed", Some(tid), Some(turn), fields),
        );
    }

    /// A process that ended with no answer: one failure carrying what it said, so a refusal it printed (on stderr or as
    /// a plain line) is read as one. Anchored `Error: STATUS (code NNN): ...` lines from agy itself carry structured
    /// `api_error_429` / `api_error_401` codes so spent or revoked pool plans still rotate on early process exit.
    fn fail_closed(
        &self,
        tid: &str,
        turn: &str,
        code: Option<i32>,
        why: Option<&str>,
        stderr: &str,
        stream: &Stream,
    ) {
        let reason = match (why, code) {
            (Some(why), _) => format!("Antigravity stream failed: {why}"),
            (None, Some(c)) => crate::run_diagnostics::process_reason(c, stderr),
            (None, None) => "Antigravity stream ended before a result".into(),
        };
        let said: Vec<&str> = stream
            .skipped
            .iter()
            .map(String::as_str)
            .chain(stderr.lines())
            .map(str::trim)
            .filter(|l| !l.is_empty())
            .collect();
        let error = with_said(&reason, &said.join("\n"));
        // The last anchored error line, read with what follows it: agy prints the HTTP JSON body (and its reset) below.
        let classified = said
            .iter()
            .enumerate()
            .rev()
            .find_map(|(i, line)| cli_line_error(line).map(|(c, _, n)| (i, c, n)))
            .map(|(i, c, n)| {
                let raw = said[i..].join("\n");
                classify_api_error(&c, &n, error.clone(), &raw, crate::util::epoch_s(), false)
            });
        let limit = match classified.as_ref().and_then(|f| f.class) {
            Some(super::failure::PERMISSION_ERROR) => false,
            Some(super::failure::USAGE_LIMIT) => true,
            _ => is_limit(&error),
        };
        let mut fields = json!({"error": error, "limit": limit});
        if let Some(f) = &classified {
            f.apply_fields(&mut fields);
        }
        let mut failure = event("turn_failed", Some(tid), Some(turn), fields);
        if let Some(c) = code.filter(|c| *c != 0) {
            failure["exit_code"] = json!(c);
            failure["process_exit"] = json!(true);
        }
        self.end(tid, turn, failure);
    }

    /// The turn's last events, unless it was stopped: a stop says nothing more.
    fn end(&self, tid: &str, turn: &str, outcome: Value) {
        let mut inner = self.inner();
        if !inner.up || inner.turn.as_deref() != Some(turn) {
            return;
        }
        let _ = inner.tx.send(outcome);
        let _ = inner.tx.send(event(
            "status",
            Some(tid),
            Some(turn),
            json!({"state": "idle"}),
        ));
        inner.turn = None;
    }

    /// A message for the running turn, sent as another `session/prompt` while its prompt runs on an agy that takes it
    /// as a steer (`steers_with_prompt`), as T3 Code steers it: cancelling and starting again would stop its
    /// subagents. Any other time it is refused, and the message gets a turn of its own.
    pub async fn steer(&self, thread: &str, turn: &str, text: &str) -> Result<(), HostError> {
        let refused = || {
            HostError::SteerRefused(
                "Antigravity is not running a prompt that takes a message".into(),
            )
        };
        // As a prompt: written whole, and never after a stop.
        let _gate = self.0.gate.lock().await;
        let (stdin, id, params) = {
            let mut inner = self.inner();
            // A stop of the turn takes no more input, sent or not.
            if !inner.up
                || inner.cancelled
                || inner.thread.as_deref() != Some(thread)
                || inner.turn.as_deref() != Some(turn)
            {
                return Err(refused());
            }
            let Some(s) = inner.steering.as_mut() else {
                return Err(refused());
            };
            let id = s.next.fetch_add(1, Ordering::SeqCst) + 1;
            s.open.push(id);
            (s.stdin.clone(), id, acp::prompt(&s.session, text))
        };
        // Reserved before it is written, as agy may answer it at once; given up unless the write ends whole, this
        // future dropped mid-write included, so the turn never waits on an answer to a prompt agy never read.
        let mut reserved = Reserved(self, Some(id));
        let msg = acp::request(id, "session/prompt", params);
        let sent = tokio::time::timeout(REQUEST_WAIT, acp::write(&stdin, &msg)).await;
        if matches!(sent, Ok(Ok(()))) {
            reserved.1 = None;
            return Ok(());
        }
        Err(failed(
            "Antigravity did not take the message for its running turn",
        ))
    }

    /// A stop of the running turn (T3 Code's): once its prompt went, agy is told `session/cancel` and ends the prompt
    /// as cancelled, and the process stays for the thread's next turn; one that does not within CANCEL_WAIT, or a turn
    /// not yet prompting, is stopped. With no turn running there is nothing to stop.
    pub async fn interrupt(&self) {
        let (running, live) = {
            let inner = self.inner();
            (inner.turn.is_some(), inner.live.clone())
        };
        if !running {
            return;
        }
        // One deadline for the cancel and the prompt's end: agy may have stopped reading while the reader's own write
        // holds its input.
        let by = tokio::time::Instant::now() + CANCEL_WAIT;
        // A turn waiting on what agy left running ends now (`hold`); `session/cancel` stops that work in agy. Recorded
        // under the prompt gate, so a prompt the turn would send after its answer (a continuation) never goes.
        {
            let gate = tokio::time::timeout_at(by, self.0.gate.lock()).await;
            self.inner().cancelled = true;
            drop(gate);
        }
        self.0.wake.notify_waiters();
        if let Some((stdin, session)) = live {
            if acp::cancel_by(&stdin, &session, by).await {
                // Lent while waited on, and given back however the wait ends (this future dropped too), so `stop`
                // still joins it.
                let mut lent = Lent(self, self.inner().reader.take());
                if let Some(reader) = lent.1.as_mut() {
                    if tokio::time::timeout_at(by, reader).await.is_ok() {
                        lent.1 = None;
                        return;
                    }
                }
            }
        }
        self.stop().await;
    }

    /// The late-reply state of the process this attempt holds, for tests to wait on.
    #[cfg(test)]
    fn waiting_of(&self) -> Arc<Mutex<Waiting>> {
        self.inner()
            .agent
            .as_ref()
            .expect("a process")
            .waiting
            .clone()
    }

    /// Where what the process says after this attempt's turn goes while it is kept (`between`).
    /// `scrub`: this attempt's secrets, which what it says reaches the next turn scrubbed of.
    pub fn on_late(&self, wake: Wake, scrub: Option<Arc<crate::redact::Redactor>>) {
        if let Some(agent) = self.inner().agent.as_mut() {
            agent.wake = Some(wake);
            agent.scrub = scrub;
        }
    }

    /// The attempt is over: with `keep`, a process holding the thread's conversation goes to the keeper with its token
    /// blanked, for the thread's next turn, with `held` (what its folder needs while it is kept, crate::keeper::Held);
    /// any other is stopped.
    pub async fn release(&self, keep: bool, held: Option<Held>) {
        let (agent, thread) = {
            let mut inner = self.inner();
            (inner.agent.take(), inner.thread.clone())
        };
        let Some(agent) = agent else { return };
        match (thread, agent.key.clone()) {
            (Some(thread), Some(key)) if keep && agent.alive() => {
                // Once kept, what it says goes nowhere: what it wrote since the turn ended is this attempt's.
                agent.stderr.settle().await;
                self.0.keeper.put(&thread, key, agent, held).await
            }
            _ => agent.stop().await,
        }
    }

    /// Stop the turn's process (Proc::reap), its reader, and the process this attempt holds.
    pub async fn stop(&self) {
        // A prompt being written finishes first, unless agy has stopped reading it: its stop ends that write.
        let gate = tokio::time::timeout(STOP_GRACE, self.0.gate.lock()).await;
        let (proc, reader, agent) = {
            let mut inner = self.inner();
            inner.up = false;
            inner.turn = None;
            inner.live = None;
            inner.steering = None;
            (inner.proc.take(), inner.reader.take(), inner.agent.take())
        };
        drop(gate);
        if let Some(p) = proc {
            p.reap().await;
        }
        if let Some(agent) = agent {
            agent.stop().await;
        }
        if let Some(r) = reader {
            let _ = tokio::time::timeout(Duration::from_secs(2), r).await;
        }
    }
}

/// A steer's prompt id, kept among the prompts the turn waits on (`Steering::open`) only once it was written.
struct Reserved<'a>(&'a AntigravityHost, Option<i64>);

impl Drop for Reserved<'_> {
    fn drop(&mut self) {
        if let Some(id) = self.1 {
            if let Some(s) = self.0.inner().steering.as_mut() {
                s.open.retain(|o| *o != id);
            }
            self.0 .0.wake.notify_waiters();
        }
    }
}

/// The turn's reader taken from the host by `interrupt`, back in its place when dropped.
struct Lent<'a>(&'a AntigravityHost, Option<tokio::task::JoinHandle<()>>);

impl Drop for Lent<'_> {
    fn drop(&mut self) {
        if let Some(reader) = self.1.take() {
            self.0.inner().reader.get_or_insert(reader);
        }
    }
}

/// One protocol line to agy. A write that fails is agy gone: its exit says why.
async fn write(io: &Io, msg: &Value) -> Result<(), Option<String>> {
    acp::write(&io.stdin, msg).await.map_err(|_| None)
}

/// `tokens`' lease-token file holding `token`; when it cannot be written, `tokens` goes and agy does not start, as
/// it would have no hub credential.
fn lease_file(tokens: &Path, token: &str) -> Result<crate::warm::LeaseToken, HostError> {
    let lease = crate::warm::LeaseToken::new(tokens.to_path_buf(), None, STOP_GRACE);
    if lease.lend(token) {
        return Ok(lease);
    }
    let _ = std::fs::remove_dir_all(tokens);
    Err(failed("could not write Antigravity's lease token"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;
    use std::process::Stdio;
    use tokio::sync::mpsc;

    const SAVED: &str = "6f9619ff-8b86-d011-b42d-00c04fc964ff";
    const OTHER: &str = "0b2e6f1c-3a1d-4f43-9a51-6c2f2f7e9d10";
    /// agy 1.5.16's own answers with no sign-in, as it gave them on a Linux computer told it runs over SSH.
    const NO_BROWSER: &str = "No browser is available here (this is a remote (SSH) session, so the browser's sign-in redirect can't reach this machine). Run `agy acp --login` in a terminal on this machine, then retry; or use a Gemini API key.";

    #[tokio::test]
    async fn turn_launch_keeps_the_bot_identity_and_a_supervisor_only_record() {
        if !super::super::isolationtests::child("hosts::antigravity::tests::turn_launch_keeps_the_bot_identity_and_a_supervisor_only_record") { return; }
        let f = super::super::isolationtests::Fixture::new();
        let mut settings = f.settings();
        let host = AntigravityHost::new(
            &f.root.join("agy/acme"),
            f.argv(),
            mpsc::unbounded_channel().0,
            Arc::new(Keeper::new(f.root.join("agy-warm"), 4)),
        );
        let home = home_for(&settings).unwrap();
        super::super::isolationtests::prefix(
            &host.command(&settings, &home, None).unwrap(),
            &acp_argv(&f.argv(), &home),
        );
        if !f.actual() {
            return;
        }
        host.start().unwrap();
        let thread = host.start_thread(&settings);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        let record = host.path(&thread).unwrap();
        settings
            .env
            .insert("TEST_PRIVATE".into(), record.display().to_string());
        f.run(host.command(&settings, &home, None).unwrap(), &[], &[])
            .await;
        use std::os::unix::fs::MetadataExt;
        assert_eq!(
            record.metadata().unwrap().uid(),
            0,
            "conversation record stays supervisor-only"
        );
    }

    /// An `agy acp` for one turn, answering as agy 1.5.16 does (its `initialize` as it gave it). It logs its argv, its
    /// pid, every request after `initialize` (`.calls`), its client's answers (`.replies`) and the prompt (`.prompts`).
    /// A prompt is answered with the fixture (`$FIXTURE`: its lines, `@ID@` the prompt's id and `@SID@` the session's;
    /// a permission request in it waits for its answer; with its `.stderr` beside it, that on stderr and exit 1 in place of an answer), or with the prompt as the reply.
    /// `session/new` begins `$NEW` (else SAVED). A resume is refused with `$LOSE`, never answered with `$NOINIT`, and
    /// answered without config options with `$BARE_RESUME`. `session/set_config_option` is refused once with
    /// `$REFUSE_SET`, answered without config options with `$BARE_SET`, and once with the model option alone with
    /// `$MODEL_ONLY_SET`; once, a thinking level is answered without options with `$BARE_EFFORT_SET`, and with
    /// another model current with `$WRONG_MODEL_SET`. With
    /// `$REFUSE_FRESH` a prompt in a conversation it began is refused; with `$SIGNED_OUT` it has no sign-in; with `$LINK`
    /// it prints a sign-in link on `authenticate` and has no Google sign-in. A prompt adds a `$STEP` step (`$STEP_TEXT`)
    /// to the conversation's session log, and logs the token its HUB_TOKEN file holds (`.tokens`). A prompt `hang` is
    /// answered only by `session/cancel`, as cancelled, and a prompt `crossing` is answered by it too, as ended; a prompt `wait` streams `early`, then ` late` once `.go` is
    /// there; a prompt `silent` streams one chunk and then nothing; a prompt `tool` holds a tool open for
    /// `$TOOL_SECONDS` before it answers; a prompt `child` launches a child agent whose launch completes at once and
    /// which works on in its own session for `$TOOL_SECONDS`; a prompt `failed child` launches one that fails at once and
    /// then says nothing. A resume waits `$SLOW_RESUME` seconds first. A prompt `later`
    /// is answered at once, then replied to again once `.go` is there (with `$LATE_ASK`, asking a permission after;
    /// with `$LATE_HOLD_END`, its end only once `.end` is there; with `$LATE_ASK_FIRST`, asking first, then a line, and
    /// another (`$LATE_AFTER`, else " Pushed.") once `.more` is there, or with `$LATE_TALKING` a dot every 50 ms until
    /// `.stop` is there; `$LATE_ASK_UNTITLED` asks with no title). A gate never opened ends the fake. Requests and answers are also logged in order (`.order`). With `$STUCK`
    /// it ignores SIGTERM (then writes `.ready`) and never answers; with `$ORPHAN` it leaves a tool that ignores SIGTERM
    /// in its group. It exits when its input closes.
    fn fake_agy(dir: &Path) -> String {
        let path = dir.join("fake-agy");
        crate::util::write_script(
            &path,
            &r##"#!/usr/bin/env python3
import json, os, signal, subprocess, sys, threading, time
env = os.environ.get
log = env("ARGS_LOG")
open(log, "a").write(" ".join(sys.argv[1:]) + "\n")
open(log + ".pid", "w").write(str(os.getpid()))
open(log + ".tmpdir", "w").write(env("TMPDIR") or "")
if env("STUCK"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(log + ".ready", "w").close()
    while True:
        time.sleep(1)
if env("ORPHAN"):
    tool = subprocess.Popen(["sh", "-c", "trap '' TERM; exec sleep 30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(log + ".orphan", "w").write(str(tool.pid))
INIT = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True, "audio": False, "embeddedContext": True}, "sessionCapabilities": {"resume": {}, "close": {}, "load": {}, "list": {}, "additionalDirectories": {}}, "auth": {"logout": {}}, "_meta": {"antigravity": {"tier": True, "systemPrompt": {"append": True}}}}, "agentInfo": {"name": "Antigravity ACP Server", "version": env("VERSION") or "1.5.16"}, "authMethods": [{"id": "oauth-personal", "name": "Log in with Google", "description": "Log in with your Google account"}]}
NO_BROWSER = "@NO_BROWSER@"
model, level, sid, fresh, hung, steered, servers = "gemini-4-neon", "high", None, False, None, None, []
out = threading.Lock()
prompted = 0
crossing = None
hub = env("HUB_TOKEN") or ""
open(log + ".hub", "w").write(hub)
def chunk(text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
def options():
    return [{"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": model,
             "options": [{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}, {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"}]},
            {"id": "thinking_level", "name": "Thinking", "category": "thought_level", "type": "select", "currentValue": level,
             "options": [{"value": e, "name": e} for e in ("low", "medium", "high", "xhigh")]}]
def send_line(text):
    with out:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
def update(u):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
def command(call, daemon=False):
    update({"sessionUpdate": "tool_call", "toolCallId": call, "title": "run_command", "kind": "execute", "status": "in_progress", "rawInput": {"CommandLine": "pytest", "IsDaemon": daemon}})
def reply_after(call, text):
    # Like agy: what it left running ends after the prompt was answered, and agy replies by itself, with no prompt
    # open, the reply ending with a usage_update.
    if call:
        update({"sessionUpdate": "tool_call_update", "toolCallId": call, "status": "completed"})
    chunk(text)
    update({"sessionUpdate": "usage_update", "used": 100, "size": 1000})
def answered(i):
    answer(i, {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 2}})
    open(log + ".answered", "a").write(str(i) + "\n")
def when(path, then):
    # Waits for the test's go-ahead (a file it makes), never for a time.
    def wait():
        while not os.path.exists(path):
            time.sleep(0.02)
        then()
    threading.Thread(target=wait, daemon=True).start()
def brain(conv, folder):
    # Like agy: its records go under the app-data dir it was started with, in the gemini dir.
    home = sys.argv[sys.argv.index("--gemini-dir") + 1]
    app = sys.argv[sys.argv.index("--app-data-dir") + 1]
    path = os.path.join(home, app, "brain", conv, ".system_generated", folder)
    os.makedirs(path, exist_ok=True)
    return path
def send(m):
    send_line(json.dumps(m))
def answer(i, result):
    send({"jsonrpc": "2.0", "id": i, "result": result})
def refuse(i, code, message):
    send({"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": message}})
for line in sys.stdin:
    m = json.loads(line)
    i, method, p = m.get("id"), m.get("method"), m.get("params") or {}
    if method is None:
        open(log + ".replies", "a").write(line)
        open(log + ".order", "a").write("reply " + str(i) + "\n")
        continue
    if method != "initialize":
        open(log + ".calls", "a").write(method + " " + json.dumps(p, sort_keys=True) + "\n")
        open(log + ".order", "a").write("call " + method + "\n")
    if method in ("session/new", "session/resume", "session/load"):
        servers = [s for s in p.get("mcpServers", []) if "command" in s]
    if method == "session/cancel":
        if hung is not None:
            answer(hung, {"stopReason": "cancelled"})
            hung = None
        if crossing is not None:
            # Answered as agy does when the answer crossed the cancel: ended, not cancelled.
            answer(*crossing)
            crossing = None
    elif method == "initialize":
        answer(i, INIT)
    elif method == "authenticate":
        if env("LINK"):
            send_line("Open the following link to authenticate the ACP server: https://accounts.acme.example/o/oauth2/auth?state=s1")
        if env("SIGNED_OUT") or (env("LINK") and p["methodId"] == "oauth-personal"):
            refuse(i, -32603, NO_BROWSER)
        else:
            answer(i, {})
    elif method in ("session/resume", "session/load"):
        if env("SLOW_RESUME"):
            time.sleep(float(env("SLOW_RESUME")))
        if env("SIGNED_OUT"):
            refuse(i, -32000, "Authentication required")
        elif env("LOSE"):
            refuse(i, -32603, "Conversation not found")
        elif not env("NOINIT"):
            sid = p["sessionId"]
            # Like a Google-account agy after a restart: the conversation resumed without its config options.
            answer(i, {} if env("BARE_RESUME") else {"configOptions": options()})
    elif method == "session/new":
        if env("SIGNED_OUT"):
            refuse(i, -32000, "Authentication required")
        else:
            sid, fresh = env("NEW") or "@SAVED@", True
            answer(i, {"sessionId": sid, "configOptions": options()})
    elif method == "session/set_config_option" and env("REFUSE_SET") and not os.path.exists(log + ".refused"):
        # Refused once per test: the next process takes it.
        open(log + ".refused", "w").close()
        refuse(i, -32602, "Invalid config option")
    elif method == "session/set_config_option" and env("BARE_SET"):
        answer(i, {})
    elif method == "session/set_config_option" and p["configId"] != "model" and env("BARE_EFFORT_SET") and not os.path.exists(log + ".acked"):
        # Once per test: the effort taken, and agy's answer names no options.
        open(log + ".acked", "w").close()
        level = p["value"]
        answer(i, {})
    elif method == "session/set_config_option" and p["configId"] != "model" and env("WRONG_MODEL_SET") and not os.path.exists(log + ".drifted"):
        # Once per test: the effort taken, and the answer names another model as current.
        open(log + ".drifted", "w").close()
        level, model = p["value"], "gemini-4-neon"
        answer(i, {"configOptions": options()})
    elif method == "session/set_config_option" and env("MODEL_ONLY_SET") and not os.path.exists(log + ".partial"):
        # Once per test: the model taken, and only the model option named.
        open(log + ".partial", "w").close()
        if p["configId"] == "model":
            model = p["value"]
        answer(i, {"configOptions": options()[:1]})
    elif method == "session/set_config_option":
        if p["configId"] == "model":
            model = p["value"]
        else:
            level = p["value"]
        answer(i, {"configOptions": options()})
    elif method == "session/prompt":
        text = p["prompt"][0]["text"]
        n, prompted = prompted, prompted + 1
        # USAGE: each prompt's [input, output] tokens, the last again for any after it.
        spent = json.loads(env("USAGE") or "[[10, 2]]")
        spent = spent[min(n, len(spent) - 1)]
        usage = {"inputTokens": spent[0], "outputTokens": spent[1]}
        open(log + ".prompts", "a").write(text + "\n")
        if hub.startswith("tico-file:"):
            open(log + ".tokens", "a").write(open(hub[len("tico-file:"):]).read() + "\n")
        if env("MCP"):
            # As agy does with a stdio server: start it with the environment the session gave it and nothing else,
            # list its tools and call one.
            for server in servers:
                mcp = subprocess.Popen([server["command"]] + server["args"], env={v["name"]: v["value"] for v in server["env"]},
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                def rpc(n, name, params):
                    mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": name, "params": params}) + "\n")
                    mcp.stdin.flush()
                    return json.loads(mcp.stdout.readline())
                rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "agy"}})
                listed = [t["name"] for t in rpc(2, "tools/list", {})["result"]["tools"]]
                called = rpc(3, "tools/call", {"name": env("MCP"), "arguments": {}})["result"]["content"][0]["text"]
                mcp.stdin.close()
                mcp.wait()
                open(log + ".mcp", "a").write(json.dumps({"server": server["name"], "listed": env("MCP") in listed, "called": called}) + "\n")
        if env("STEP"):
            import sqlite3
            home = sys.argv[sys.argv.index("--gemini-dir") + 1]
            folder = os.path.join(home, "antigravity-cli", "conversations")
            os.makedirs(folder, exist_ok=True)
            db = sqlite3.connect(os.path.join(folder, sid + ".db"))
            db.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
            db.execute("INSERT INTO steps (step_type, step_payload) VALUES (?, ?)", (int(env("STEP")), (env("STEP_TEXT") or "").encode()))
            db.commit()
            db.close()
        if env("STEPS"):
            # Each prompt's own steps, [type, payload] each; the last prompt's again for any after it.
            import sqlite3
            plan = json.loads(env("STEPS"))
            rows = plan[min(n, len(plan) - 1)]
            home = sys.argv[sys.argv.index("--gemini-dir") + 1]
            folder = os.path.join(home, "antigravity-cli", "conversations")
            os.makedirs(folder, exist_ok=True)
            db = sqlite3.connect(os.path.join(folder, sid + ".db"))
            db.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
            db.executemany("INSERT INTO steps (step_type, step_payload) VALUES (?, ?)", [(k, t.encode()) for k, t in rows])
            db.commit()
            db.close()
        fixture = env("FIXTURE")
        if fixture:
            for row in open(fixture).read().splitlines():
                if row.strip():
                    sys.stdout.write(row.replace("@ID@", str(i)).replace("@SID@", sid) + "\n")
                    if '"session/request_permission"' in row:
                        # Like agy, wait for the answer before the turn goes on.
                        sys.stdout.flush()
                        asked = json.loads(row)["id"]
                        for reply in sys.stdin:
                            if json.loads(reply).get("method") is None:
                                open(log + ".replies", "a").write(reply)
                                if json.loads(reply).get("id") == asked:
                                    break
            sys.stdout.flush()
            stderr = fixture[: -len(".jsonl")] + ".stderr"
            if os.path.exists(stderr):
                sys.stderr.write(open(stderr).read())
                sys.stderr.flush()
                sys.exit(1)
        elif steered is not None:
            # agy 1.5: a prompt while one runs steers it, the running one answered end_turn and the turn carried on.
            answer(steered, {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 2}})
            steered = None
            chunk(" " + text)
            answer(i, {"stopReason": "end_turn", "usage": {"inputTokens": 5, "outputTokens": 1}})
        elif text == "steerable":
            chunk("working")
            steered = i
        elif text == "background":
            command("cmd1")
            command("srv1", daemon=True)
            answered(i)
            reply_after("cmd1", "tests passed")
        elif text == "background forever":
            command("cmd2")
            answered(i)
        elif text == "background quiet":
            # The command ends, and agy says nothing after it.
            command("cmd3")
            answered(i)
            update({"sessionUpdate": "tool_call_update", "toolCallId": "cmd3", "status": "completed"})
        elif text == "schedule":
            update({"sessionUpdate": "tool_call", "toolCallId": "wake1", "title": "Run schedule", "kind": "other", "status": "in_progress", "rawInput": {"DurationSeconds": 3600, "Prompt": "check the build"}})
            answered(i)
            when(log + ".wake", lambda: reply_after("wake1", "woke"))
        elif text == "child at work":
            # agy 1.5: the launch call completes at once, the child works on, recorded in the root's brain folder, and
            # reports by a message in the root's inbox.
            kid = "0b7c4e2a-1d3f-4a5b-9c6d-7e8f90a1b2c3"
            json.dump({"conversationId": kid, "state": "SUBAGENT_STATE_RUNNING"}, open(os.path.join(brain(sid, "subagents"), kid + ".json"), "w"))
            json.dump({"sender": sid, "content": "go", "sourceMetadata": {"tool": {"toolCall": {"id": "launch1", "name": "invoke_subagent"}}}}, open(os.path.join(brain(kid, "messages"), "m1.json"), "w"))
            update({"sessionUpdate": "tool_call", "toolCallId": "launch1", "title": "Run invoke_subagent", "kind": "other", "status": "completed", "rawInput": {"Role": "tester", "Prompt": "run the tests"}})
            answered(i)
            def report():
                json.dump({"sender": kid, "content": "all green"}, open(os.path.join(brain(sid, "messages"), "r1.json"), "w"))
                reply_after(None, "child done")
            when(log + ".report", report)
        elif env("REFUSE_FROM") and n >= int(env("REFUSE_FROM")):
            refuse(i, -32603, "Antigravity backend unavailable")
        elif env("REFUSE_FRESH") and fresh:
            refuse(i, -32603, "no")
        elif text == "hang":
            hung = i
        elif text == "silent":
            chunk("thinking")
        elif text == "tool":
            tool = {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "execute", "status": "in_progress"}}
            send({"jsonrpc": "2.0", "method": "session/update", "params": tool})
            time.sleep(float(env("TOOL_SECONDS") or "0"))
            tool["update"] = {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"}
            send({"jsonrpc": "2.0", "method": "session/update", "params": tool})
            chunk("done")
            answer(i, {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 2}})
        elif text == "failed child":
            launch = {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Run invoke_subagent", "kind": "other", "status": "in_progress"}}
            send({"jsonrpc": "2.0", "method": "session/update", "params": launch})
            launch["update"] = {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "failed"}
            send({"jsonrpc": "2.0", "method": "session/update", "params": launch})
        elif text == "child":
            # agy 1.5: invoke_subagent completes at once, its child works on in a session of its own.
            launch = {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Run invoke_subagent", "kind": "other", "status": "in_progress"}}
            send({"jsonrpc": "2.0", "method": "session/update", "params": launch})
            launch["update"] = {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed", "rawOutput": {"conversation_id": "child-1"}}
            send({"jsonrpc": "2.0", "method": "session/update", "params": launch})
            child = {"sessionId": "child-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working"}}}
            time.sleep(float(env("TOOL_SECONDS") or "0"))
            send({"jsonrpc": "2.0", "method": "session/update", "params": child})
            chunk("done")
            answer(i, {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 2}})
        elif text == "later":
            # Answered at once; once `.go` is there it replies again with no prompt open, as agy does when a command
            # it left running ends: a reply ended by a usage update, and with $LATE_ASK a permission it waits for.
            answer(i, {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 2}})
            def until(name):
                for _ in range(500):
                    if os.path.exists(log + name):
                        return
                    time.sleep(0.02)
                # A gate the test never opened: the fake ends, rather than say what the test held back.
                sys.stderr.write(f"fake agy: {name} never arrived\n")
                sys.stderr.flush()
                os._exit(3)
            def ask():
                call = {"toolCallId": "t9"} if env("LATE_ASK_UNTITLED") else {"toolCallId": "t9", "title": "Push the branch"}
                send({"jsonrpc": "2.0", "id": "ask-1", "method": "session/request_permission", "params": {"sessionId": sid, "toolCall": call, "options": [{"optionId": "allow", "kind": "allow_once", "name": "Allow"}, {"optionId": "deny", "kind": "reject_once", "name": "Deny"}]}})
            def late(sid=sid):
                until(".go")
                if env("LATE_ASK_FIRST"):
                    # Asks first, says a line at once, and goes on once `.more` is there.
                    ask()
                    chunk("Pushing now.")
                    if env("LATE_TALKING"):
                        # Goes on speaking until `.stop` is there.
                        for _ in range(400):
                            if os.path.exists(log + ".stop"):
                                return
                            chunk(".")
                            time.sleep(0.05)
                        return
                    until(".more")
                    chunk(env("LATE_AFTER") or " Pushed.")
                    return
                if env("LATE_HOLD_END"):
                    # One chunk, so a test that sees its first words has all of them; the reply stays open until
                    # `.end` is there.
                    chunk("Tests passed. All 12.")
                    until(".end")
                else:
                    chunk("Tests passed.")
                    chunk(" All 12.")
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 900, "size": 1000000}}})
                if env("LATE_ASK"):
                    ask()
            threading.Thread(target=late, daemon=True).start()
        elif text == "leave":
            # agy dies with a command running, and a program in a session of its own still holds agy's output.
            command("cmd4")
            chunk("almost done")
            left = subprocess.Popen(["sleep", "30"], start_new_session=True, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            open(log + ".left", "w").write(str(left.pid))
            os._exit(3)
        elif text == "crossing":
            chunk("early")
            crossing = (i, {"stopReason": "end_turn", "usage": usage})
        elif text == "wait":
            chunk("early")
            for _ in range(500):
                if os.path.exists(log + ".go"):
                    break
                time.sleep(0.02)
            chunk(" late")
            answer(i, {"stopReason": "end_turn", "usage": usage})
        else:
            if text.startswith("warn "):
                sys.stderr.write(text[5:] + "\n")
                sys.stderr.flush()
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
            answer(i, {"stopReason": "end_turn", "usage": usage})
    else:
        refuse(i, -32601, "unknown")
"##
            .replace("@SAVED@", SAVED)
            .replace("@NO_BROWSER@", NO_BROWSER),
        );
        path.display().to_string()
    }

    #[test]
    fn usage_counts_read_as_python_int_reads_them_in_an_answer_and_across_steers() {
        let odd = json!({"usage": {"inputTokens": " 12 ", "outputTokens": true, "cachedReadTokens": "-3"}});
        assert_eq!(usage(&odd), (12, 1, 0));
        let answered = vec![
            (1, Ok(odd)),
            (
                2,
                Ok(
                    json!({"stopReason": "end_turn", "usage": {"inputTokens": "5", "outputTokens": 2.0, "cachedReadTokens": true}}),
                ),
            ),
        ];
        let Answer::Ok(last) = last_answer(answered) else {
            panic!("the last answer is a result");
        };
        assert_eq!(usage(&last), (17, 3, 1));
    }

    #[test]
    fn a_question_is_redacted_whole_before_it_is_shortened() {
        // A secret the turn knows that crosses the question limit: cut first, its prefix would no longer match.
        let secret = "acme-vault/value!7Qx#pZ".to_string();
        let scrub = crate::redact::Redactor::new(std::slice::from_ref(&secret));
        let words = "ab ".repeat((QUESTION_CHARS - 12) / 3);
        let asked = format!("{words}{secret} ok?");
        let note = question_note(&asked, &scrub);
        assert!(!note.contains("acme-vault"), "{note}");
        assert!(note.contains(&words), "{note}");
        assert!(note.chars().count() < QUESTION_CHARS + 200, "{note}");
    }

    #[test]
    fn agy_never_starts_when_its_lease_token_cannot_be_written() {
        let tokens =
            std::env::temp_dir().join(format!("tico-lease-{}", uuid::Uuid::new_v4().simple()));
        // A folder where the token file goes: the write fails, whoever runs it.
        std::fs::create_dir_all(tokens.join("lease-token/in-the-way")).unwrap();
        assert!(lease_file(&tokens, "hub-token").is_err());
        assert!(
            !tokens.exists(),
            "the token folder goes with the failed start"
        );
        std::fs::create_dir_all(&tokens).unwrap();
        let lease = lease_file(&tokens, "hub-token").unwrap();
        assert_eq!(std::fs::read_to_string(lease.path()).unwrap(), "hub-token");
        let _ = std::fs::remove_dir_all(&tokens);
    }

    #[test]
    fn a_plan_turns_agy_runs_on_nothing_but_the_plan_and_any_google_sign_in_is_a_file() {
        use crate::model_subscriptions as subs;
        let rig = Rig::new();
        let value = r#"{"token":{"access_token":"ya29.synthetic-access-token-0123456789"}}"#;
        let items = json!([{"id": "agyplan", "runtime": "antigravity", "kind": "antigravity_login",
                            "file": subs::AGY_TOKEN, "value": value, "revision": 1, "billing": "subscription"}]);
        let mut env = rig.settings(&[]).env;
        env.insert("GEMINI_API_KEY".into(), "AIza-computer-key".into());
        // The computer's Google Cloud credentials (Application Default Credentials), which no plan turn may use.
        env.insert("AGY_ADC_AUTH".into(), "1".into());
        env.insert("BROWSER".into(), "firefox".into());
        env.insert("TMPDIR".into(), "/var/computer-tmp".into());
        let mut got = subs::apply(
            &rig.dir,
            &items,
            &mut env,
            &mut vec![],
            &mut Default::default(),
        );
        subs::start(&mut got, "antigravity", &mut env).unwrap();
        let plan_home = subs::plan_home(&got, "antigravity");
        let home = PathBuf::from(plan_home.clone().unwrap());
        assert_eq!(env["GEMINI_HOME"], home.display().to_string());
        assert_eq!(
            std::fs::read_to_string(home.join(subs::AGY_TOKEN)).unwrap(),
            value
        );
        let command = |env: &crate::env::Env, plan_home: &Option<String>| {
            let settings = Settings {
                env: env.clone(),
                plan_home: plan_home.clone(),
                ..rig.settings(&[])
            };
            let (host, _rx) = rig.host();
            let home = home_for(&settings).unwrap();
            host.command(&settings, &home, None).map(|command| {
                let command = command.as_std();
                let args: Vec<String> = command
                    .get_args()
                    .map(|a| a.to_string_lossy().to_string())
                    .collect();
                let envs = command
                    .get_envs()
                    .map(|(k, v)| {
                        (
                            k.to_string_lossy().to_string(),
                            v.map(|v| v.to_string_lossy().to_string()),
                        )
                    })
                    .collect::<BTreeMap<String, Option<String>>>();
                (args, envs)
            })
        };
        // A plan turn's agy, and one started again on the same turn whatever its environment says, runs over SSH on
        // the plan's home, with its sign-in in a file there, and nothing else.
        let mut lost = env.clone();
        lost.remove("GEMINI_HOME");
        for env in [&env, &lost] {
            let (args, plan) = command(env, &plan_home).unwrap();
            assert_eq!(
                args.join(" "),
                format!(
                    "acp --gemini-dir {} --app-data-dir antigravity-cli",
                    home.display()
                )
            );
            assert_eq!(plan["SSH_CONNECTION"].as_deref(), Some(subs::OVER_SSH.1));
            assert_eq!(plan["GEMINI_HOME"], plan_home);
            assert_eq!(plan["AGY_ACP_FORCE_FILE_STORAGE"].as_deref(), Some("1"));
            assert_eq!(plan["AGY_CLI_DISABLE_AUTO_UPDATE"].as_deref(), Some("true"));
            // The computer's own temp folder, as any other turn of the bot.
            assert_eq!(plan["TMPDIR"].as_deref(), Some("/var/computer-tmp"));
            for key in ["GEMINI_API_KEY", "AGY_ADC_AUTH", "BROWSER"] {
                assert!(plan.get(key).is_none_or(Option::is_none), "{plan:?}");
            }
        }
        // Tico's own commands in the turn (git) get the turn's environment, which never says SSH and keeps the bot's key.
        assert!(!env.contains_key("SSH_CONNECTION") && env.contains_key("GEMINI_API_KEY"));
        // On the computer's own sign-in agy runs on the bot's own ~/.gemini and keeps the computer's key: signed in
        // with that key, it is not told it runs over SSH.
        let mut own = env.clone();
        own.remove("GEMINI_HOME");
        let (args, computer) = command(&own, &None).unwrap();
        let gemini = format!("{}/.gemini", own["HOME"]);
        assert!(
            args.join(" ").contains(&format!("--gemini-dir {gemini} ")),
            "{args:?}"
        );
        assert_eq!(computer["GEMINI_HOME"].as_deref(), Some(gemini.as_str()));
        assert!(!computer.contains_key("SSH_CONNECTION"), "{computer:?}");
        assert_eq!(
            computer["GEMINI_API_KEY"].as_deref(),
            Some("AIza-computer-key")
        );
        assert!(!computer.contains_key("BROWSER"));
        // The computer's Google sign-in is in the file of that home, never the keychain or keyring a runner started as
        // a background service cannot reach (#4470): told it runs over SSH, with file storage (T3 Code's).
        own.remove("GEMINI_API_KEY");
        own.remove("AGY_ADC_AUTH");
        let (_, google) = command(&own, &None).unwrap();
        assert_eq!(google["SSH_CONNECTION"].as_deref(), Some(subs::OVER_SSH.1));
        own.insert("SSH_CONNECTION".into(), "10.0.0.2 50000 10.0.0.1 22".into());
        let (_, over_ssh) = command(&own, &None).unwrap();
        assert_eq!(
            over_ssh["SSH_CONNECTION"].as_deref(),
            Some("10.0.0.2 50000 10.0.0.1 22")
        );
        for env in [&computer, &google] {
            assert_eq!(env["AGY_ACP_FORCE_FILE_STORAGE"].as_deref(), Some("1"));
        }
        // Its sign-in gone (a home let go), a plan turn's agy is not started at all.
        subs::finish(&mut got);
        assert!(!home.exists());
        assert!(command(&env, &plan_home).is_err());
    }

    async fn turn_events(rx: &mut mpsc::UnboundedReceiver<Value>) -> Vec<Value> {
        let mut got = vec![];
        while let Ok(Some(mut ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await
        {
            if ev["kind"] == "diagnostic" && ev.get("stderr_tail").is_some() {
                continue;
            }
            let end = ev["kind"] == "status" && ev["state"] == "idle";
            ev.as_object_mut()
                .unwrap()
                .retain(|k, _| k != "thread_id" && k != "turn_id");
            got.push(ev);
            if end {
                break;
            }
        }
        got
    }

    struct Rig {
        dir: PathBuf,
        cmd: String,
        pool: Arc<Keeper>,
    }

    impl Rig {
        fn new() -> Rig {
            let dir =
                std::env::temp_dir().join(format!("fake-agy-{}", uuid::Uuid::new_v4().simple()));
            std::fs::create_dir_all(&dir).unwrap();
            let cmd = fake_agy(&dir);
            let pool = Arc::new(Keeper::new(dir.join("agy-warm"), 4));
            Rig { dir, cmd, pool }
        }

        fn settings(&self, vars: &[(&str, String)]) -> Settings {
            let mut s = Settings {
                cwd: self.dir.display().to_string(),
                model: Some("gemini-4-hydrogen".into()),
                ..Default::default()
            };
            s.env.insert("PATH".into(), "/usr/bin:/bin".into());
            s.env
                .insert("HOME".into(), self.dir.join("home").display().to_string());
            s.env.insert(
                "ARGS_LOG".into(),
                self.dir.join("args.log").display().to_string(),
            );
            for (k, v) in vars {
                s.env.insert(k.to_string(), v.clone());
            }
            s
        }

        fn host(&self) -> (AntigravityHost, mpsc::UnboundedReceiver<Value>) {
            self.host_on(self.pool.clone())
        }

        fn host_on(&self, pool: Arc<Keeper>) -> (AntigravityHost, mpsc::UnboundedReceiver<Value>) {
            let (tx, rx) = mpsc::unbounded_channel();
            let host =
                AntigravityHost::new(&self.dir.join("agy/acme"), vec![self.cmd.clone()], tx, pool);
            host.start().unwrap();
            (host, rx)
        }

        fn pid(&self) -> i32 {
            self.read(".pid").trim().parse().unwrap()
        }

        fn read(&self, what: &str) -> String {
            std::fs::read_to_string(self.dir.join(format!("args.log{what}"))).unwrap_or_default()
        }

        /// Waits until agy answered the turn's prompt.
        async fn answered(&self) {
            let by = std::time::Instant::now() + Duration::from_secs(10);
            while self.read(".answered").is_empty() {
                assert!(
                    std::time::Instant::now() < by,
                    "the prompt was never answered"
                );
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }

        /// Lets the fake go on (`when` in it).
        fn go(&self, what: &str) {
            std::fs::write(self.dir.join(format!("args.log{what}")), "").unwrap();
        }

        fn runs(&self) -> Vec<String> {
            self.read("").lines().map(String::from).collect()
        }
    }

    impl Drop for Rig {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    #[tokio::test]
    async fn every_antigravity_fixture_gives_its_events() {
        let rig = Rig::new();
        for (path, expected) in crate::hosts::fixtures::cases("antigravity") {
            let (host, mut rx) = rig.host();
            let s = rig.settings(&[("FIXTURE", path.display().to_string())]);
            let thread = host.start_thread(&s);
            let before = crate::util::epoch_s();
            host.start_turn(&thread, "hello", None).await.unwrap();
            let mut got = turn_events(&mut rx).await;
            let after = crate::util::epoch_s();
            if path.file_name().and_then(|n| n.to_str()) == Some("quota.jsonl") {
                // quota.jsonl's fixed timestamp is in the past, so reset_at falls back to quotaResetDelay:3600s.
                let failed = got
                    .iter_mut()
                    .find(|e| e["kind"] == "turn_failed")
                    .expect("quota fixture fails");
                let at = failed
                    .as_object_mut()
                    .and_then(|o| o.remove("resets_at"))
                    .expect("quota fixture carries resets_at");
                let iso = at.as_str().expect("resets_at is a string");
                let parsed = crate::util::parse_iso(iso);
                assert!(
                    parsed >= (before + 3600.0).floor() && parsed <= after + 3601.0,
                    "quota resets_at {iso} outside expected +3600s window"
                );
            }
            assert_eq!(got, expected, "{}", path.display());
            host.stop().await;
        }
        // The tool's permission agy asked for was given, once and never always: an always saves a consent rule that
        // outlives the run.
        let replies: Vec<Value> = rig
            .read(".replies")
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        let reply = |id: i64| {
            replies
                .iter()
                .find(|r| r["id"] == id)
                .map(|r| r["result"].clone())
                .unwrap_or_else(|| panic!("no reply to {id}: {replies:?}"))
        };
        assert_eq!(
            reply(97),
            json!({"outcome": {"outcome": "selected", "optionId": "once"}})
        );
        assert!(
            replies
                .iter()
                .any(|r| r["result"]["outcome"]["optionId"] == "allow"),
            "{replies:?}"
        );
        // Its question to the user was not answered by guess (question.jsonl).
        assert_eq!(
            reply(96).get("outcome"),
            Some(&json!({"outcome": "cancelled"}))
        );
    }

    /// agy, and every shell command it runs, keeps the turn's own temp folder, as a Claude or Codex turn of the same
    /// bot does (T3 Code since 30 Nov 2026): what a command leaves there outlives the process.
    #[tokio::test]
    async fn agy_and_its_shells_keep_the_turns_own_temp_folder() {
        let rig = Rig::new();
        let own = rig.dir.join("computer-tmp");
        std::fs::create_dir_all(&own).unwrap();
        let s = rig.settings(&[("TMPDIR", own.display().to_string())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        turn_events(&mut rx).await;
        assert_eq!(PathBuf::from(rig.read(".tmpdir")), own);
        host.stop().await;
        assert!(own.is_dir(), "the turn's temp folder stays");
    }

    /// A unique base standing in for the system's temp folder, so clearing it never reaches another test's agy.
    fn base() -> PathBuf {
        let base =
            std::env::temp_dir().join(format!("agy-scratch-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&base).unwrap();
        base
    }

    /// What a runner killed mid-run leaves: the folder, its runtime unpacked, and a lock no one holds any more.
    fn left_by_a_killed_runner(base: &Path, what: &str) -> PathBuf {
        let root = own_scratch(base).unwrap();
        let dir = root.join(format!("{what}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("runtime/lib")).unwrap();
        std::fs::write(dir.join("runtime/lib/blob"), b"unpacked").unwrap();
        std::fs::write(
            root.join(format!(
                "{}.lock",
                dir.file_name().unwrap().to_string_lossy()
            )),
            b"",
        )
        .unwrap();
        dir
    }

    #[test]
    fn a_killed_runs_unpacked_runtime_goes_at_the_next_runner_start() {
        use std::os::unix::fs::PermissionsExt;
        let base = base();
        let run = left_by_a_killed_runner(&base, "run");
        let check = left_by_a_killed_runner(&base, "check");
        let login = left_by_a_killed_runner(&base, "login");
        // One from before folders had locks, and a lock whose folder is already gone.
        let root = scratch_root_in(&base);
        std::fs::create_dir_all(root.join("run-old/runtime")).unwrap();
        std::fs::write(root.join("run-gone.lock"), b"").unwrap();
        clear_scratch_in(&base);
        assert!(!run.exists() && !check.exists() && !login.exists());
        assert_eq!(std::fs::read_dir(&root).unwrap().count(), 0);
        let mode = std::fs::metadata(&root).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o711);
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn a_runner_starting_beside_a_live_one_leaves_its_running_agy_alone() {
        let base = base();
        // Another runner of the same user, with its own state folder, has agy running and a sign-in starting.
        let live = scratch_in(&base, "run").unwrap();
        std::fs::create_dir_all(live.path().join("runtime")).unwrap();
        std::fs::write(live.path().join("runtime/blob"), b"in use").unwrap();
        let starting = scratch_in(&base, "login").unwrap();
        let left = left_by_a_killed_runner(&base, "run");
        // This runner starts: only what the killed one left goes.
        clear_scratch_in(&base);
        assert!(!left.exists());
        assert!(live.path().join("runtime/blob").exists() && starting.path().exists());
        // Once the live agy has gone, so has its folder, and the next start finds nothing.
        let (dir, lock) = (live.path().to_path_buf(), live.lock.clone());
        drop(live);
        drop(starting);
        assert!(!dir.exists() && !lock.exists());
        assert_eq!(
            std::fs::read_dir(scratch_root_in(&base)).unwrap().count(),
            0
        );
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn a_lock_a_sweep_took_before_it_was_locked_is_never_held_as_ours() {
        let base = base();
        let root = own_scratch(&base).unwrap();
        let lock = root.join("run-raced.lock");
        let file = std::fs::File::create(&lock).unwrap();
        assert!(still_at(&file, &lock));
        // The sweep found it free and removed it, and another start made a new one at the name.
        std::fs::remove_file(&lock).unwrap();
        assert!(!still_at(&file, &lock));
        std::fs::write(&lock, b"").unwrap();
        assert!(!still_at(&file, &lock));
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn a_scratch_root_someone_else_put_there_is_never_used_or_cleared() {
        let base = base();
        let elsewhere = base.join("elsewhere");
        std::fs::create_dir_all(&elsewhere).unwrap();
        std::fs::write(elsewhere.join("keep"), b"theirs").unwrap();
        std::os::unix::fs::symlink(&elsewhere, scratch_root_in(&base)).unwrap();
        assert!(scratch_in(&base, "run").is_err());
        clear_scratch_in(&base);
        assert!(elsewhere.join("keep").exists());
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[tokio::test]
    async fn a_new_process_resumes_the_conversation_on_any_effort() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", Some("medium"))
            .await
            .unwrap();
        let first = turn_events(&mut rx).await;
        assert!(
            first.contains(&json!({"kind": "message", "text": "one", "final": true})),
            "{first:?}"
        );
        host.stop().await;
        // The next turn, on another effort and another host: the saved conversation goes on.
        let (cold, mut rx) = rig.host();
        assert!(crate::continuity::missing(
            &cold
                .resume_thread(&uuid::Uuid::new_v4().to_string(), &s)
                .unwrap_err()
                .to_string()
        ));
        cold.resume_thread(&thread, &s).unwrap();
        cold.start_turn(&thread, "two", Some("xhigh"))
            .await
            .unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "two", "final": true})));
        assert!(!cold.restored(&thread));
        cold.stop().await;
        let home = rig.dir.join("home/.gemini");
        let argv = format!(
            "acp --gemini-dir {} --app-data-dir antigravity-cli",
            home.display()
        );
        assert_eq!(rig.runs(), [argv.clone(), argv]);
        let calls: Vec<String> = rig.read(".calls").lines().map(String::from).collect();
        let cwd = rig.dir.display().to_string();
        let set = |id: &str, value: &str| {
            format!(
                r#"session/set_config_option {{"configId": "{id}", "sessionId": "{SAVED}", "value": "{value}"}}"#
            )
        };
        assert_eq!(
            calls[..4],
            [
                r#"authenticate {"methodId": "oauth-personal"}"#.to_string(),
                format!(r#"session/new {{"cwd": "{cwd}", "mcpServers": []}}"#),
                set("model", "gemini-4-hydrogen"),
                set("thinking_level", "medium"),
            ]
        );
        assert_eq!(
            calls[5..9],
            [
                r#"authenticate {"methodId": "oauth-personal"}"#.to_string(),
                format!(
                    r#"session/resume {{"cwd": "{cwd}", "mcpServers": [], "sessionId": "{SAVED}"}}"#
                ),
                set("model", "gemini-4-hydrogen"),
                set("thinking_level", "xhigh"),
            ]
        );
    }

    /// The requests after `authenticate` from the line `from` of `.calls` on, the prompt's own left out.
    fn after_auth(rig: &Rig, from: usize) -> Vec<String> {
        rig.read(".calls")
            .lines()
            .skip(from)
            .filter(|l| !l.starts_with("authenticate") && !l.starts_with("session/prompt"))
            .map(String::from)
            .collect()
    }

    fn set_call(id: &str, value: &str) -> String {
        format!(
            r#"session/set_config_option {{"configId": "{id}", "sessionId": "{SAVED}", "value": "{value}"}}"#
        )
    }

    #[tokio::test]
    async fn a_turn_gets_its_company_skills_and_a_new_process_only_when_they_change() {
        let rig = Rig::new();
        let turn = |skills: &str| Settings {
            company_skills: Some(rig.dir.join(skills).display().to_string()),
            ..rig.settings(&[])
        };
        let mut thread: Option<String> = None;
        for (at, skills) in ["ops-1", "ops-1", "ops-2"].into_iter().enumerate() {
            let s = turn(skills);
            let (host, mut rx) = rig.host();
            let id = match &thread {
                None => host.start_thread(&s),
                Some(id) => {
                    host.resume_thread(id, &s).unwrap();
                    id.clone()
                }
            };
            host.start_turn(&id, "go", Some("medium")).await.unwrap();
            let events = turn_events(&mut rx).await;
            assert!(
                events.iter().any(|e| e["kind"] == "turn_completed"),
                "turn {at}: {events:?}"
            );
            host.release(true, None).await;
            thread = Some(id);
        }
        let opened: Vec<(String, Value)> = rig
            .read(".calls")
            .lines()
            .filter_map(|l| l.split_once(' '))
            .filter(|(m, _)| ["session/new", "session/resume"].contains(m))
            .map(|(m, p)| {
                let params: Value = serde_json::from_str(p).unwrap();
                (m.to_string(), params["additionalDirectories"].clone())
            })
            .collect();
        let dirs = |skills: &str| json!([rig.dir.join(skills)]);
        assert_eq!(
            opened,
            [
                ("session/new".to_string(), dirs("ops-1")),
                ("session/resume".to_string(), dirs("ops-2")),
            ]
        );
    }

    #[test]
    fn an_agy_that_takes_no_folders_is_sent_none() {
        let s = Settings {
            company_skills: Some("/state/skill-sessions/ops-1".into()),
            ..Default::default()
        };
        let params = acp::new_session("/work", json!([]));
        assert_eq!(with_skills(params.clone(), &json!({}), &s), params);
    }

    #[tokio::test]
    async fn a_conversation_resumed_without_its_options_still_runs_on_the_bots_model_and_effort() {
        // agy (a Google account's, after a runner restart) resumes the saved conversation and names no config options.
        // The model and effort are set all the same, and the options agy then names are the kept process's.
        let rig = Rig::new();
        let s = rig.settings(&[("BARE_RESUME", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.start_turn(&thread, "one", Some("medium"))
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        let cwd = rig.dir.display().to_string();
        assert_eq!(
            after_auth(&rig, 0),
            [
                format!(
                    r#"session/resume {{"cwd": "{cwd}", "mcpServers": [], "sessionId": "{SAVED}"}}"#
                ),
                set_call("model", "gemini-4-hydrogen"),
                set_call("thinking_level", "medium"),
            ]
        );
        host.release(true, None).await;
        // The next turn on the same model and effort goes on in the kept process, which needs nothing set again.
        let before = rig.read(".calls").lines().count();
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", Some("medium"))
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        assert!(next.warm());
        assert_eq!(rig.runs().len(), 1, "one process");
        assert!(after_auth(&rig, before).is_empty());
        next.stop().await;
    }

    #[tokio::test]
    async fn a_refused_model_on_a_conversation_resumed_without_options_ends_its_process() {
        // As T3 Code does (2325ccf6ae): the turn fails, and the next one opens the conversation again in a new agy.
        let rig = Rig::new();
        let s = rig.settings(&[("BARE_RESUME", "1".into()), ("REFUSE_SET", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.start_turn(&thread, "one", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_failed"),
            "{events:?}"
        );
        assert!(!rig.dir.join("args.log.prompts").exists(), "never prompted");
        host.start_turn(&thread, "two", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        assert_eq!(rig.runs().len(), 2, "a new process");
        assert_eq!(rig.read(".prompts"), "two\n");
        let resumes = rig.read(".calls").matches("session/resume").count();
        assert_eq!(resumes, 2, "resumed again");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_resumed_conversation_whose_effort_agy_does_not_confirm_is_never_prompted() {
        // After a bare resume, agy takes the model but its answer names no thinking level (once), or does not offer
        // the effort asked for: the turn fails before its prompt, its process goes, and the next turn resumes again.
        // An answer that names no options, or another model than the bot's, confirms nothing either.
        for (flag, effort) in [
            ("MODEL_ONLY_SET", "medium"),
            ("BARE_RESUME", "max"),
            ("BARE_EFFORT_SET", "medium"),
            ("WRONG_MODEL_SET", "medium"),
        ] {
            let rig = Rig::new();
            let s = rig.settings(&[("BARE_RESUME", "1".into()), (flag, "1".into())]);
            let (host, mut rx) = rig.host();
            let thread = host.start_thread(&s);
            host.save(&mut host.inner(), SAVED, false).unwrap();
            host.start_turn(&thread, "one", Some(effort)).await.unwrap();
            let events = turn_events(&mut rx).await;
            let failed = events.iter().find(|e| e["kind"] == "turn_failed");
            assert!(failed.is_some(), "{flag}: {events:?}");
            assert!(
                !rig.dir.join("args.log.prompts").exists(),
                "{flag}: never prompted"
            );
            assert!(gone(rig.pid()).await, "{flag}: not kept");
            host.start_turn(&thread, "two", Some(effort)).await.unwrap();
            let events = turn_events(&mut rx).await;
            assert_eq!(rig.runs().len(), 2, "{flag}: a new process");
            let resumed = format!(
                r#"session/resume {{"cwd": "{}", "mcpServers": [], "sessionId": "{SAVED}"}}"#,
                rig.dir.display()
            );
            let calls = rig.read(".calls");
            assert_eq!(
                calls.matches(&resumed).count(),
                2,
                "{flag}: the same conversation"
            );
            // Each odd answer came once: the new process confirms the settings and runs. "max" is never offered.
            let ran = events.iter().any(|e| e["kind"] == "turn_completed");
            assert_eq!(ran, effort != "max", "{flag}: {events:?}");
            host.stop().await;
        }
    }

    #[tokio::test]
    async fn a_model_agy_takes_without_naming_its_options_does_not_run_on_a_guessed_effort() {
        // agy took the model but named no options, so its thinking level option is unknown: the turn fails, its
        // process with it, rather than run on agy's default effort.
        let rig = Rig::new();
        let s = rig.settings(&[("BARE_RESUME", "1".into()), ("BARE_SET", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.start_turn(&thread, "one", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert!(text_of(&failed["error"]).contains("model list"), "{failed}");
        assert!(!rig.dir.join("args.log.prompts").exists(), "never prompted");
        assert!(gone(rig.pid()).await, "not kept");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_sign_in_agy_has_not_got_fails_the_turn_as_one() {
        // agy's own answers with no sign-in: authenticate's (a computer's own sign-in may be another method, so the
        // turn goes on to ask for a session), then session/new's.
        let rig = Rig::new();
        let s = rig.settings(&[("SIGNED_OUT", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        let error = text_of(&failed["error"]);
        assert!(
            super::super::is_auth_rejected_on("antigravity", &error),
            "{error}"
        );
        assert_eq!(failed["limit"], false);
        host.stop().await;
        assert!(!rig.dir.join("args.log.prompts").exists(), "never sent");
        // A plan turn's authenticate refusal, and a -32000 by any words, read as a sign-in it has not got too.
        for refusal in [
            json!({"code": -32603, "message": NO_BROWSER}),
            json!({"code": -32000, "message": "Not signed in"}),
        ] {
            let error = refused(
                "authenticate",
                Answer::Err(refusal),
                &crate::redact::Redactor::new(&[]),
            );
            assert!(
                super::super::is_auth_rejected_on("antigravity", &error),
                "{error}"
            );
        }
        // Its data is read for what it is, never passed on.
        let data = json!({"code": -32603, "message": "Internal error",
                          "data": {"token": "ya29.synthetic-secret", "reason": "QUOTA_EXHAUSTED"}});
        let text = said(&data, &crate::redact::Redactor::new(&[]));
        assert!(!text.contains("ya29") && is_limit(&text), "{text}");
        assert!(!super::super::is_auth_rejected_on(
            "antigravity",
            &said(
                &json!({"code": -32603, "message": "Internal error"}),
                &crate::redact::Redactor::new(&[])
            )
        ));
    }

    #[tokio::test]
    async fn a_key_or_google_cloud_turn_keeps_its_method_and_a_sign_in_link_does_not_end_it() {
        for (var, method) in [
            ("GEMINI_API_KEY", "gemini-api-key"),
            ("AGY_ADC_AUTH", "agent-platform"),
        ] {
            let rig = Rig::new();
            let s = rig.settings(&[(var, "1".into()), ("LINK", "1".into())]);
            let (host, mut rx) = rig.host();
            let thread = host.start_thread(&s);
            host.start_turn(&thread, "hi", None).await.unwrap();
            let events = turn_events(&mut rx).await;
            assert!(
                events.iter().any(|e| e["kind"] == "turn_completed"),
                "{var}: {events:?}"
            );
            assert!(events
                .iter()
                .all(|e| !e.to_string().contains("accounts.acme.example")));
            host.stop().await;
            assert!(
                rig.read(".calls")
                    .starts_with(&format!(r#"authenticate {{"methodId": "{method}"}}"#)),
                "{}",
                rig.read(".calls")
            );
        }
        // On the Google account the link ends the turn as a sign-in it has not got, and a plan's is always that.
        let rig = Rig::new();
        let s = rig.settings(&[("LINK", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert!(super::super::is_auth_rejected_on(
            "antigravity",
            &text_of(&failed["error"])
        ));
        host.stop().await;
        let key: Env = [("GEMINI_API_KEY".to_string(), "k".to_string())].into();
        assert_eq!(auth_method(&key, true), AUTH_METHOD);
        assert_eq!(auth_method(&Env::new(), false), AUTH_METHOD);
    }

    #[tokio::test]
    async fn an_error_the_session_log_records_fails_the_turn_agy_ended_as_an_answer() {
        let rig = Rig::new();
        let error = "Error 503, Message: The model is overloaded., Status: UNAVAILABLE, Details: []\ngoroutine 1";
        let quota = "Error 429, Message: Quota exhausted., Status: RESOURCE_EXHAUSTED, Details: [reason:QUOTA_EXHAUSTED]";
        let turn = |vars: Vec<(&'static str, String)>, resume: Option<String>| {
            let s = rig.settings(&vars);
            let (host, mut rx) = rig.host();
            let thread = match resume {
                Some(t) => {
                    host.resume_thread(&t, &s).unwrap();
                    t
                }
                None => host.start_thread(&s),
            };
            async move {
                host.start_turn(&thread, "hi", None).await.unwrap();
                let events = turn_events(&mut rx).await;
                host.stop().await;
                (thread, events)
            }
        };
        let end = |events: &[Value]| {
            events
                .iter()
                .find(|e| e["kind"] == "turn_failed" || e["kind"] == "turn_completed")
                .cloned()
                .unwrap()
        };
        // The model API failed: agy streamed that as its answer and ended the turn, its log's last step an error.
        let (thread, events) = turn(
            vec![("STEP", "17".into()), ("STEP_TEXT", error.into())],
            None,
        )
        .await;
        let failed = end(&events);
        assert_eq!(failed["kind"], "turn_failed", "{events:?}");
        assert_eq!(
            failed["error"],
            "Antigravity stopped this turn: HTTP 503 UNAVAILABLE: The model is overloaded."
        );
        assert!(events.iter().all(|e| e["kind"] != "message"), "{events:?}");
        // The next turn's own steps are read, never that error before it.
        let (thread, events) = turn(vec![("STEP", "15".into())], Some(thread)).await;
        assert_eq!(end(&events)["kind"], "turn_completed", "{events:?}");
        let (_, events) = turn(
            vec![("STEP", "17".into()), ("STEP_TEXT", quota.into())],
            Some(thread),
        )
        .await;
        let failed = end(&events);
        assert_eq!(
            (failed["error"].as_str(), failed["limit"].as_bool()),
            (Some(QUOTA), Some(true))
        );
        // A typed refusal is the quota, whatever agy printed.
        let refusal = json!({"jsonrpc": "2.0", "id": "@ID@", "result": {"stopReason": "refusal"}});
        let (host, _, events) = played(&rig, "typed-refusal", &[refusal], None).await;
        let failed = end(&events);
        assert_eq!(
            (failed["error"].as_str(), failed["limit"].as_bool()),
            (Some(QUOTA), Some(true))
        );
        host.stop().await;
    }

    /// A Google account the Cloud Code API wants verified (T3 Code's verificationErrorInfo), as agy 1.5 records it:
    /// the harness's message, then the HTTP body, pretty-printed.
    fn validation_step(url: &str) -> String {
        let body = json!({"error": {
            "code": 403,
            "message": "Verify your account to continue. {an unclosed brace",
            "status": "PERMISSION_DENIED",
            "details": [
                {"@type": "type.googleapis.com/google.rpc.Help", "links": [{"url": "https://support.google.com/x"}]},
                {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "VALIDATION_REQUIRED",
                 "domain": "cloudcode-pa.googleapis.com", "metadata": {"validation_url": url}}
            ]
        }});
        format!(
            "PERMISSION_DENIED (code 403): Verify your account to continue.\n{}\ngoroutine 1 [running]:",
            serde_json::to_string_pretty(&body).unwrap()
        )
    }

    #[test]
    fn a_validation_required_refusal_is_read_with_its_link() {
        let link = "https://accounts.google.com/signin/continue?sarp=1&scc=1&plt=AKgnsbvSyntheticPlt0123456789abcdefghijKLMNOP";
        assert_eq!(verification(&validation_step(link)).as_deref(), Some(link));
        // Compact, after an earlier error object that is not this one, with braces inside its strings.
        let compact = format!(
            r#"{{"error": {{"code": 500, "message": "a }} in {{ text", "status": "INTERNAL"}}}} then {}"#,
            serde_json::to_string(&json!({"error": {"code": 403, "status": "PERMISSION_DENIED", "details": [
                {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "VALIDATION_REQUIRED",
                 "domain": "cloudcode-pa.googleapis.com", "metadata": {"validation_url": link}}]}}))
            .unwrap()
        );
        assert_eq!(verification(&compact).as_deref(), Some(link));
        // A link that is not Google's own sign-in, or none at all: still a verification, with no link to pass on.
        for other in [
            "https://accounts.google.com.evil.example/verify",
            "https://evil.example@accounts.google.com/verify",
            r"https://acme.example\.google.com/verify",
            "https://acme.example%2F.google.com/verify",
            "http://accounts.google.com/verify",
            "https://accounts.google.com/a b",
            "javascript:alert(1)",
        ] {
            assert_eq!(
                verification(&validation_step(other)).as_deref(),
                Some(""),
                "{other}"
            );
        }
        let none = validation_step(link).replace(r#""validation_url""#, r#""other""#);
        assert_eq!(verification(&none).as_deref(), Some(""));
        // Any other 403, another domain or reason, or a body cut short is no verification.
        for text in [
            validation_step(link).replace("VALIDATION_REQUIRED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"),
            validation_step(link).replace("cloudcode-pa.googleapis.com", "other.googleapis.com"),
            validation_step(link).replace("\"code\": 403", "\"code\": 401"),
            validation_step(link)[..120].to_string(),
            "Error 403, Message: Permission denied., Status: PERMISSION_DENIED".to_string(),
        ] {
            assert_eq!(verification(&text), None, "{text}");
        }
    }

    #[tokio::test]
    async fn a_google_account_to_verify_fails_the_turn_as_a_sign_in_with_its_link() {
        let rig = Rig::new();
        let link = "https://accounts.google.com/signin/continue?sarp=1&scc=1&plt=AKgnsbvSyntheticPlt0123456789abcdefghijKLMNOP";
        let s = rig.settings(&[("STEP", "17".into()), ("STEP_TEXT", validation_step(link))]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        host.stop().await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        let error = text_of(&failed["error"]);
        assert_eq!(error, VERIFY, "{events:?}");
        // A sign-in agy has not got: the runner takes no more of this login's work and the turn is not retried.
        assert!(super::super::is_auth_rejected_on("antigravity", &error));
        assert_eq!(failed["limit"], false);
        // The link the person follows, whole: the turn's error text is scrubbed of long runs, this field is not.
        assert_eq!(failed["verify_url"], link);
    }

    #[tokio::test]
    async fn a_thread_whose_conversation_has_a_broken_thinking_signature_goes_on_in_a_new_one_told_everything(
    ) {
        // The model refuses a thinking block saved in the conversation: every later prompt there fails the same way,
        // so the thread lets that conversation go and its next turn begins a new one, told everything.
        let rig = Rig::new();
        let broken = "Error 400, Message: messages.3.content.0: Invalid `signature` in `thinking` block, Status: INVALID_ARGUMENT, Details: []";
        let s = rig.settings(&[("STEP", "17".into()), ("STEP_TEXT", broken.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.resume_thread(&thread, &s).unwrap();
        host.start_turn(&thread, "one", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["error"], BROKEN, "{events:?}");
        assert!(host.needs_history(&thread));
        host.stop().await;
        let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert!(
            !record.contains(SAVED) && record.contains("needs_history"),
            "{record}"
        );
        // A turn that must continue the dropped conversation finds none.
        let mut must = rig.settings(&[]);
        must.require_existing_session = true;
        let (cold, mut rx) = rig.host();
        assert!(crate::continuity::missing(
            &cold.resume_thread(&thread, &must).unwrap_err().to_string()
        ));
        // Any other turn begins a new conversation, still asking for the history until a turn told it completes.
        let s = rig.settings(&[("NEW", OTHER.into())]);
        cold.resume_thread(&thread, &s).unwrap();
        assert!(cold.needs_history(&thread));
        cold.start_turn(&thread, "everything", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        assert!(!cold.restored(&thread));
        let calls = rig.read(".calls");
        let opened: Vec<&str> = methods(&calls)
            .into_iter()
            .filter(|m| ["session/resume", "session/new"].contains(m))
            .collect();
        assert_eq!(opened, ["session/resume", "session/new"]);
        let record = std::fs::read_to_string(cold.path(&thread).unwrap()).unwrap();
        assert!(
            record.contains(OTHER) && record.contains("needs_history"),
            "{record}"
        );
        cold.history_told(&thread);
        let record = std::fs::read_to_string(cold.path(&thread).unwrap()).unwrap();
        assert!(
            record.contains(OTHER) && !record.contains("needs_history"),
            "{record}"
        );
        cold.stop().await;
    }

    #[tokio::test]
    async fn a_prompt_agy_goes_silent_on_fails_and_its_process_goes() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "silent", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed");
        assert!(
            failed.is_some_and(|f| f["error"].as_str().unwrap_or_default().starts_with(SILENT)),
            "{events:?}"
        );
        assert!(gone(rig.pid()).await, "the process is replaced");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_tool_running_longer_than_the_silence_wait_holds_the_prompt_open() {
        let rig = Rig::new();
        let s = rig.settings(&[(
            "TOOL_SECONDS",
            (PROMPT_SILENCE.as_secs_f64() + 1.5).to_string(),
        )]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "tool", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_child_agent_working_on_after_its_launch_holds_the_prompt_open() {
        let rig = Rig::new();
        let s = rig.settings(&[(
            "TOOL_SECONDS",
            (PROMPT_SILENCE.as_secs_f64() + 1.5).to_string(),
        )]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "child", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_child_launch_that_failed_leaves_a_silent_prompt_watched() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "failed child", None)
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed");
        assert!(
            failed.is_some_and(|f| f["error"].as_str().unwrap_or_default().starts_with(SILENT)),
            "{events:?}"
        );
        host.stop().await;
    }

    #[test]
    fn child_agents_are_agys_own_subagent_and_swarm_launches_only() {
        let child = |u: Value| launches_child(&u);
        assert!(child(
            json!({"title": "Run invoke_subagent", "kind": "other"})
        ));
        assert!(child(json!({"title": "Running start_subagent"})));
        assert!(child(
            json!({"_meta": {"antigravity": {"swarm": {"tool": "swarm", "action": "add"}}}})
        ));
        assert!(child(
            json!({"title": "Run swarm", "rawInput": {"action": "Add"}})
        ));
        assert!(!child(
            json!({"title": "Run swarm", "rawInput": {"action": "list"}})
        ));
        assert!(!child(
            json!({"title": "Run post_message", "rawInput": {"action": "add"}})
        ));
        assert!(!child(
            json!({"title": "Run invoke_subagent", "_meta": {"is_mcp_tool_call": true}})
        ));
        assert!(!child(
            json!({"title": "Run invoke_subagent", "kind": "execute"})
        ));
    }

    #[test]
    fn a_child_agy_reports_idle_without_send_message_is_no_longer_at_work() {
        let home = std::env::temp_dir().join(format!("agy-idle-{}", uuid::Uuid::new_v4().simple()));
        let root = "4f1e2d3c-0b9a-4876-9543-210fedcba987";
        let kid = "0b7c4e2a-1d3f-4a5b-9c6d-7e8f90a1b2c3";
        let write = |id: &str, folder: &str, name: &str, v: Value| {
            let dir = home.join(format!(
                "{APP_DATA_DIR}/brain/{id}/.system_generated/{folder}"
            ));
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join(name), v.to_string()).unwrap();
        };
        // Shapes as agy 1.5.19 writes them when a child ends its turn without send_message (T3 Code 1068d8a6c6): the
        // record stays ALIVE and the root's inbox gets a `system` notice naming the child only in its metadata.
        write(
            root,
            "subagents",
            &format!("{kid}.json"),
            json!({"conversationId": kid, "subagentDescriptor": {"typeName": "self", "role": "self"}, "state": "SUBAGENT_STATE_ALIVE"}),
        );
        write(
            kid,
            "messages",
            "launch.json",
            json!({"sender": root, "content": "Reply directly with PONG.", "sourceMetadata": {"tool": {"conversationId": root, "toolCall": {"id": "call_idle", "name": "invoke_subagent"}}}}),
        );
        let launches = ["call_idle".to_string()];
        assert_eq!(children_at_work(&home, root, Some(&launches)), 1);
        // A system message that names no child reports nothing.
        write(
            root,
            "messages",
            "other.json",
            json!({"sender": "system", "content": "Context was compacted."}),
        );
        assert_eq!(children_at_work(&home, root, Some(&launches)), 1);
        write(
            root,
            "messages",
            "idle.json",
            json!({
                "id": "idle",
                "recipient": root,
                "sender": "system",
                "priority": "MESSAGE_PRIORITY_HIGH",
                "content": format!("Subagent {kid} has gone idle. This was the subagent's most recent response: PONG"),
                "sourceMetadata": {"conversationId": kid, "stepIndex": 1, "rootConversationId": root, "contentKind": "CONTENT_KIND_CONVERSATION"},
            }),
        );
        assert_eq!(children_at_work(&home, root, Some(&launches)), 0);
        assert_eq!(children_at_work(&home, root, None), 0);
        std::fs::remove_dir_all(&home).unwrap();
    }

    #[test]
    fn a_swarm_worker_is_at_work_by_the_live_roster_not_by_its_board_notices() {
        let home =
            std::env::temp_dir().join(format!("agy-roster-{}", uuid::Uuid::new_v4().simple()));
        let root = "4f1e2d3c-0b9a-4876-9543-210fedcba987";
        let write = |id: &str, folder: &str, name: &str, v: Value| {
            let dir = home.join(format!(
                "{APP_DATA_DIR}/brain/{id}/.system_generated/{folder}"
            ));
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join(name), v.to_string()).unwrap();
        };
        let workers = [
            ("killed", "11111111-1111-4000-8000-111111111111"),
            ("stopping", "22222222-2222-4000-8000-222222222222"),
            ("stopped", "33333333-3333-4000-8000-333333333333"),
            ("working", "44444444-4444-4000-8000-444444444444"),
        ];
        let classic = "55555555-5555-4000-8000-555555555555";
        for (_, kid) in workers.iter().chain([&("classic", classic)]) {
            write(
                root,
                "subagents",
                &format!("{kid}.json"),
                json!({"conversationId": kid, "state": "SUBAGENT_STATE_ALIVE"}),
            );
        }
        write(
            classic,
            "messages",
            "launch.json",
            json!({"sender": root, "content": "Classic task", "sourceMetadata": {"tool": {"conversationId": root, "toolCall": {"id": "call_classic", "name": "invoke_subagent"}}}}),
        );
        // The roster as agy writes it once the swarm has stopped three workers (T3 Code c1cb1f6b63): `killed`, or a
        // STOPPED desired state or phase, while their subagent records stay ALIVE.
        let roster = |last: &str| {
            write(
                root,
                "swarm",
                "members.json",
                json!({"title": "Shards", "members": {
                    "coordinator": {"conversation_id": root, "role": "coordinator", "wake_mode": "mentions"},
                    "killed": {"conversation_id": workers[0].1, "role": "worker", "killed": true, "wake_mode": "working"},
                    "stopping": {"conversation_id": workers[1].1, "role": "worker", "desired_state": "STOPPED", "wake_mode": "working"},
                    "stopped": {"conversation_id": workers[2].1, "role": "worker", "phase": "STOPPED", "wake_mode": "working"},
                    "working": {"conversation_id": workers[3].1, "role": "worker", "wake_mode": last},
                }}),
            )
        };
        roster("working");
        // A working member posts a board notice to the coordinator's inbox and works on; a classic child's message
        // to the root is still its report.
        write(
            root,
            "messages",
            "board-1.json",
            json!({"sender": workers[3].1, "content": "[swarm] new board message #1"}),
        );
        write(
            root,
            "messages",
            "classic-report.json",
            json!({"sender": classic, "content": "Finished classic task"}),
        );
        let mut launches: Vec<String> = workers.iter().map(|(_, k)| format!("swarm:{k}")).collect();
        launches.push("call_classic".into());
        assert_eq!(children_at_work(&home, root, Some(&launches)), 1);
        assert_eq!(children_at_work(&home, root, None), 1);
        // Parked until mentioned, the last worker is no longer at work either.
        roster("anything");
        assert_eq!(children_at_work(&home, root, Some(&launches)), 0);
        std::fs::remove_dir_all(&home).unwrap();
    }

    #[test]
    fn a_swarm_worker_is_at_work_when_the_roots_inbox_is_full_or_unreadable() {
        let home =
            std::env::temp_dir().join(format!("agy-inbox-{}", uuid::Uuid::new_v4().simple()));
        let root = "4f1e2d3c-0b9a-4876-9543-210fedcba987";
        let worker = "44444444-4444-4000-8000-444444444444";
        let classic = "55555555-5555-4000-8000-555555555555";
        let write = |id: &str, folder: &str, name: &str, v: &str| {
            let dir = home.join(format!(
                "{APP_DATA_DIR}/brain/{id}/.system_generated/{folder}"
            ));
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join(name), v).unwrap();
        };
        for kid in [worker, classic] {
            let record = json!({"conversationId": kid, "state": "SUBAGENT_STATE_ALIVE"});
            write(
                root,
                "subagents",
                &format!("{kid}.json"),
                &record.to_string(),
            );
        }
        let launch = json!({"sender": root, "content": "Classic task", "sourceMetadata": {"tool": {"conversationId": root, "toolCall": {"id": "call_classic", "name": "invoke_subagent"}}}});
        write(classic, "messages", "launch.json", &launch.to_string());
        let roster = json!({"members": {
            "coordinator": {"conversation_id": root, "role": "coordinator", "wake_mode": "mentions"},
            "working": {"conversation_id": worker, "role": "worker", "wake_mode": "working"},
        }});
        write(root, "swarm", "members.json", &roster.to_string());
        let launches = [format!("swarm:{worker}"), "call_classic".to_string()];
        // A long-running worker's board notices fill the coordinator's inbox past what is read of it: the roster still
        // says the worker is at work, while the classic child's report cannot be read and so proves nothing.
        for i in 0..=MESSAGES_MAX {
            let notice =
                json!({"sender": worker, "content": format!("[swarm] new board message #{i}")});
            write(
                root,
                "messages",
                &format!("board-{i:03}.json"),
                &notice.to_string(),
            );
        }
        assert_eq!(children_at_work(&home, root, Some(&launches)), 1);
        assert_eq!(children_at_work(&home, root, None), 1);
        // The same with an inbox that holds a message agy has not finished writing.
        std::fs::remove_dir_all(home.join(format!(
            "{APP_DATA_DIR}/brain/{root}/.system_generated/messages"
        )))
        .unwrap();
        write(root, "messages", "partial.json", "{\"sender\": ");
        assert_eq!(children_at_work(&home, root, Some(&launches)), 1);
        assert_eq!(children_at_work(&home, root, None), 1);
        // With the root's inbox read, a classic child whose own inbox cannot be read is not proven ours, and the
        // worker still counts.
        std::fs::remove_dir_all(home.join(format!(
            "{APP_DATA_DIR}/brain/{root}/.system_generated/messages"
        )))
        .unwrap();
        write(classic, "messages", "partial.json", "{\"sender\": ");
        assert_eq!(children_at_work(&home, root, Some(&launches)), 1);
        // The roster stopping the worker still ends it.
        let roster = json!({"members": {
            "working": {"conversation_id": worker, "role": "worker", "desired_state": "STOPPED"},
        }});
        write(root, "swarm", "members.json", &roster.to_string());
        assert_eq!(children_at_work(&home, root, Some(&launches)), 0);
        std::fs::remove_dir_all(&home).unwrap();
    }

    #[tokio::test]
    async fn a_broken_signature_agy_logs_before_going_silent_still_lets_the_conversation_go() {
        let rig = Rig::new();
        let broken = "Error 400, Message: messages.1.content.0.thinking.signature: Field required, Status: INVALID_ARGUMENT, Details: []";
        let s = rig.settings(&[("STEP", "17".into()), ("STEP_TEXT", broken.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.resume_thread(&thread, &s).unwrap();
        host.start_turn(&thread, "silent", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["error"], BROKEN, "{events:?}");
        host.stop().await;
        let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert!(
            !record.contains(SAVED) && record.contains("needs_history"),
            "{record}"
        );
        // The next message begins a new conversation, told everything.
        let s = rig.settings(&[("NEW", OTHER.into())]);
        let (cold, mut rx) = rig.host();
        cold.resume_thread(&thread, &s).unwrap();
        assert!(cold.needs_history(&thread));
        cold.start_turn(&thread, "everything", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        cold.stop().await;
    }

    #[tokio::test]
    async fn a_resume_slower_than_other_requests_may_be_still_continues_the_conversation() {
        let rig = Rig::new();
        // Longer than any other request may take, within what a resume may.
        let slow = (REQUEST_WAIT + SESSION_WAIT).as_secs_f64() / 2.0;
        let s = rig.settings(&[("SLOW_RESUME", slow.to_string()), ("NEW", OTHER.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.resume_thread(&thread, &s).unwrap();
        host.start_turn(&thread, "two", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "message", "text": "two", "final": true})),
            "{events:?}"
        );
        assert!(!host.restored(&thread));
        assert!(!rig.read(".calls").contains("session/new"));
        host.stop().await;
    }

    #[tokio::test]
    async fn a_404_after_the_model_answered_is_continued_in_the_same_conversation_and_one_before_fails(
    ) {
        let rig = Rig::new();
        let missing = "Error 404, Message: Requested entity was not found., Status: NOT_FOUND, Details: []\ngoroutine 1";
        let turn = |steps: Value| {
            let s = rig.settings(&[("STEPS", steps.to_string())]);
            let (host, mut rx) = rig.host();
            let thread = host.start_thread(&s);
            async move {
                host.start_turn(&thread, "hi", None).await.unwrap();
                let events = turn_events(&mut rx).await;
                host.stop().await;
                events
            }
        };
        let end = |events: &[Value]| {
            events
                .iter()
                .find(|e| e["kind"] == "turn_failed" || e["kind"] == "turn_completed")
                .cloned()
                .unwrap()
        };
        let prompts = |calls: &str| -> Vec<(String, String)> {
            calls
                .lines()
                .filter_map(|l| l.strip_prefix("session/prompt "))
                .map(|p| {
                    let p: Value = serde_json::from_str(p).unwrap();
                    (text_of(&p["sessionId"]), text_of(&p["prompt"][0]["text"]))
                })
                .collect()
        };
        // The model answered (a planner response step), then the edge lost it with a 404: agy is told to continue,
        // once, in the same conversation, and the turn ends as that answer does.
        let events = turn(json!([[[15, ""], [17, missing]], [[15, ""]]])).await;
        assert_eq!(end(&events)["kind"], "turn_completed", "{events:?}");
        // The continuation's reply is a paragraph of its own, never run into the first answer's.
        assert!(
            events.contains(&json!({"kind": "message", "text": "hi\n\ncontinue", "final": true})),
            "{events:?}"
        );
        assert_eq!(
            prompts(&rig.read(".calls")),
            [
                (SAVED.into(), "hi".into()),
                (SAVED.into(), "continue".into())
            ]
        );
        let _ = std::fs::remove_file(rig.dir.join("args.log.calls"));
        // Only once: a second 404 fails the turn.
        let events = turn(json!([[[15, ""], [17, missing]]])).await;
        let failed = end(&events);
        assert_eq!(failed["kind"], "turn_failed", "{events:?}");
        assert_eq!(
            failed["error"],
            "Antigravity stopped this turn: HTTP 404 NOT_FOUND: Requested entity was not found."
        );
        assert_eq!(prompts(&rig.read(".calls")).len(), 2);
        let _ = std::fs::remove_file(rig.dir.join("args.log.calls"));
        // The continuation's own 404 before it answers is no unknown model: the model answered earlier in this turn.
        let events = turn(json!([[[15, ""], [17, missing]], [[17, missing]]])).await;
        assert_eq!(
            end(&events)["error"],
            "Antigravity stopped this turn: HTTP 404 NOT_FOUND: Requested entity was not found."
        );
        let _ = std::fs::remove_file(rig.dir.join("args.log.calls"));
        // Before the model answered, a 404 is a model this account cannot use: the turn fails, saying so.
        let events = turn(json!([[[17, missing]]])).await;
        let failed = end(&events);
        assert_eq!(failed["kind"], "turn_failed", "{events:?}");
        assert_eq!(
            failed["error"],
            "Antigravity stopped this turn: HTTP 404 NOT_FOUND: the model is unknown or not allowed for this account: Requested entity was not found."
        );
        assert_eq!(prompts(&rig.read(".calls")).len(), 1);
    }

    #[tokio::test]
    async fn a_continued_turn_counts_both_prompts_tokens_however_it_ends() {
        let rig = Rig::new();
        let missing =
            "Error 404, Message: Requested entity was not found., Status: NOT_FOUND, Details: []";
        let steps = json!([[[15, ""], [17, missing]], [[15, ""]]]).to_string();
        let usage = json!([[100, 7], [20, 3]]).to_string();
        let turn = |more: Vec<(&'static str, String)>| {
            let mut vars = vec![("STEPS", steps.clone()), ("USAGE", usage.clone())];
            vars.extend(more);
            let s = rig.settings(&vars);
            let (host, mut rx) = rig.host();
            let thread = host.start_thread(&s);
            async move {
                host.start_turn(&thread, "hi", None).await.unwrap();
                let events = turn_events(&mut rx).await;
                host.stop().await;
                events
            }
        };
        let spent = |events: &[Value]| -> Vec<(i64, i64)> {
            events
                .iter()
                .filter(|e| e["kind"] == "tokens")
                .map(|e| (e["input"].as_i64().unwrap(), e["output"].as_i64().unwrap()))
                .collect()
        };
        let ended = |events: &[Value]| {
            events
                .iter()
                .find(|e| e["kind"] == "turn_failed" || e["kind"] == "turn_completed")
                .map(|e| e["kind"].clone())
        };
        // Both prompts' usage, once, for the turn that the continuation completed.
        let events = turn(vec![]).await;
        assert_eq!(ended(&events), Some(json!("turn_completed")), "{events:?}");
        assert_eq!(spent(&events), [(120, 10)]);
        // A continuation agy refuses still reports what the first prompt spent.
        let refused = json!([[[15, ""], [17, missing]], []]).to_string();
        let events = turn(vec![("REFUSE_FROM", "1".into()), ("STEPS", refused)]).await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed");
        let error = failed.map(|e| text_of(&e["error"])).unwrap_or_default();
        assert!(
            error.contains("Antigravity backend unavailable"),
            "{events:?}"
        );
        assert_eq!(spent(&events), [(100, 7)]);
        // A second 404 fails the turn with both prompts' usage, once.
        let again = json!([[[15, ""], [17, missing]]]).to_string();
        let events = turn(vec![("STEPS", again)]).await;
        assert_eq!(ended(&events), Some(json!("turn_failed")), "{events:?}");
        assert_eq!(spent(&events), [(120, 10)]);
    }

    #[tokio::test]
    async fn a_stop_before_the_continuation_ends_the_turn_without_sending_it() {
        let rig = Rig::new();
        let missing =
            "Error 404, Message: Requested entity was not found., Status: NOT_FOUND, Details: []";
        let steps = json!([[[15, ""], [17, missing]], [[15, ""]]]).to_string();
        let s = rig.settings(&[("STEPS", steps)]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        // agy answers the prompt as ended only on the cancel, as when its answer crosses the stop: the stop is
        // recorded before that answer is read, with no wait on the test's own timing.
        host.start_turn(&thread, "crossing", None).await.unwrap();
        let by = std::time::Instant::now() + Duration::from_secs(10);
        while rig.read(".prompts").is_empty() {
            assert!(std::time::Instant::now() < by, "the prompt never went");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let stopping = {
            let host = host.clone();
            tokio::spawn(async move { host.interrupt().await })
        };
        let events = turn_events(&mut rx).await;
        stopping.await.unwrap();
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "interrupted"})),
            "{events:?}"
        );
        assert_eq!(rig.read(".prompts"), "crossing\n");
        host.stop().await;
    }

    #[tokio::test]
    async fn a_quota_failure_keeps_the_reset_agy_named() {
        // T3 Code's resetAtFrom: the stamp wins, else a delay (quotaResetDelay, retryDelay, "Resets in") from now.
        let rig = Rig::new();
        let turn = |vars: Vec<(&'static str, String)>| {
            let s = rig.settings(&vars);
            let (host, mut rx) = rig.host();
            async move {
                let thread = host.start_thread(&s);
                host.start_turn(&thread, "hi", None).await.unwrap();
                let events = turn_events(&mut rx).await;
                host.stop().await;
                events
                    .into_iter()
                    .find(|e| e["kind"] == "turn_failed")
                    .expect("the turn fails")
            }
        };
        // A stamp two hours from now (one already past gives way to the delay, below).
        let stamp = crate::util::iso(&json!((crate::util::epoch_s() + 7200.0).floor()))
            .as_str()
            .unwrap()
            .replace("+00:00", "Z");
        let details = format!("Error 429, Message: Quota exhausted., Status: RESOURCE_EXHAUSTED, Details: [map[metadata:map[quotaResetDelay:3600s quotaResetTimeStamp:{stamp}] reason:QUOTA_EXHAUSTED]]");
        let failed = turn(vec![("STEP", "17".into()), ("STEP_TEXT", details)]).await;
        assert_eq!(
            (failed["error"].as_str(), failed["limit"].as_bool()),
            (
                Some(format!("{QUOTA}; it resets at {stamp}").as_str()),
                Some(true)
            )
        );
        // Antigravity 1.5 names the reset only in its message; a typed refusal reads the session log for it too.
        let refusal = rig.dir.join("refusal.jsonl");
        std::fs::write(
            &refusal,
            "{\"jsonrpc\": \"2.0\", \"id\": @ID@, \"result\": {\"stopReason\": \"refusal\"}}\n",
        )
        .unwrap();
        let resets_in = "RESOURCE_EXHAUSTED (code 429): You have exhausted your capacity on this model. Resets in 4m42s.";
        let before = crate::util::epoch_s();
        let failed = turn(vec![
            ("STEP", "17".into()),
            ("STEP_TEXT", resets_in.into()),
            ("FIXTURE", refusal.display().to_string()),
        ])
        .await;
        let after = crate::util::epoch_s();
        let error = failed["error"].as_str().unwrap();
        let at = error
            .strip_prefix(&format!("{QUOTA}; it resets at "))
            .unwrap_or_else(|| panic!("{error}"));
        let at = crate::util::parse_iso(at);
        assert!(
            at >= (before + 282.0).floor() && at <= after + 283.0,
            "{error}"
        );
        assert_eq!(failed["limit"], true);
        // A plain rate limit carries google.rpc.RetryInfo instead: its delay is the reset, and a stamp that names no
        // real time falls back to it.
        let retry = "Error 429, Message: Too many requests., Status: RESOURCE_EXHAUSTED, Details: [map[@type:type.googleapis.com/google.rpc.RetryInfo retryDelay:30s] map[metadata:map[quotaResetTimeStamp:2026-13-45T99:00:00Z]]]";
        let before = crate::util::epoch_s();
        let failed = turn(vec![("STEP", "17".into()), ("STEP_TEXT", retry.into())]).await;
        let after = crate::util::epoch_s();
        let error = failed["error"].as_str().unwrap();
        let (said, at) = error
            .split_once("; it resets at ")
            .unwrap_or_else(|| panic!("{error}"));
        assert_eq!(
            said,
            "Antigravity stopped this turn: HTTP 429 RESOURCE_EXHAUSTED: Too many requests."
        );
        let at = crate::util::parse_iso(at);
        assert!(
            at >= (before + 30.0).floor() && at <= after + 31.0,
            "{error}"
        );
        // A stamp already past gives way to the quota's delay.
        let past = "Details: [map[metadata:map[quotaResetDelay:3600s quotaResetTimeStamp:2020-01-01T00:00:00Z]] reason:QUOTA_EXHAUSTED]";
        let before = crate::util::epoch_s();
        let failed = turn(vec![("STEP", "17".into()), ("STEP_TEXT", past.into())]).await;
        let after = crate::util::epoch_s();
        let error = failed["error"].as_str().unwrap();
        let at = error
            .strip_prefix(&format!("{QUOTA}; it resets at "))
            .unwrap_or_else(|| panic!("{error}"));
        let at = crate::util::parse_iso(at);
        assert!(
            at >= (before + 3600.0).floor() && at <= after + 3601.0,
            "{error}"
        );
        // A quota delay of no time gives way to the retry's.
        let zero = "Details: [map[metadata:map[quotaResetDelay:0s]] map[retryDelay:60s] reason:QUOTA_EXHAUSTED]";
        let before = crate::util::epoch_s();
        let failed = turn(vec![("STEP", "17".into()), ("STEP_TEXT", zero.into())]).await;
        let after = crate::util::epoch_s();
        let error = failed["error"].as_str().unwrap();
        let at = error
            .strip_prefix(&format!("{QUOTA}; it resets at "))
            .unwrap_or_else(|| panic!("{error}"));
        let at = crate::util::parse_iso(at);
        assert!(
            at >= (before + 60.0).floor() && at <= after + 61.0,
            "{error}"
        );
        // No reset named: the quota as it was.
        let failed = turn(vec![
            ("STEP", "17".into()),
            ("STEP_TEXT", "Details: [reason:QUOTA_EXHAUSTED]".into()),
        ])
        .await;
        assert_eq!(failed["error"].as_str(), Some(QUOTA));
    }

    #[tokio::test]
    async fn a_conversation_agy_did_not_resume_is_replaced_and_the_turn_runs_once() {
        // agy refuses to resume the saved conversation. With no fuller prompt to give, the turn runs in the one it
        // begins instead: kept after its work, the thread reads restored, and the record asks for the history on the
        // next turn.
        let rig = Rig::new();
        let s = rig.settings(&[("LOSE", "1".into()), ("NEW", OTHER.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.start_turn(&thread, "short", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let message = events.iter().find(|e| e["kind"] == "message").unwrap();
        assert_eq!(message["text"], "short");
        assert!(host.restored(&thread));
        host.stop().await;
        assert_eq!(rig.runs().len(), 1, "one process");
        let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert!(
            record.contains(OTHER) && record.contains("needs_history"),
            "{record}"
        );
    }

    #[tokio::test]
    async fn a_conversation_agy_did_not_resume_is_given_everything_when_there_is_more() {
        let rig = Rig::new();
        let s = rig.settings(&[("LOSE", "1".into()), ("NEW", OTHER.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.full_prompt(&thread, Some("everything".into()));
        host.start_turn(&thread, "short", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let message = events.iter().find(|e| e["kind"] == "message").unwrap();
        assert_eq!(message["text"], "everything");
        assert!(events.iter().any(|e| e["kind"] == "turn_completed"));
        assert!(host.restored(&thread));
        assert!(!host.needs_history(&thread), "it was told everything");
        host.stop().await;
        assert_eq!(
            rig.read(".prompts"),
            "everything\n",
            "only the whole prompt went"
        );
        let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert!(
            record.contains(OTHER) && !record.contains("needs_history"),
            "{record}"
        );
    }

    #[tokio::test]
    async fn a_replacement_refused_before_any_work_keeps_the_saved_record() {
        let rig = Rig::new();
        let s = rig.settings(&[
            ("LOSE", "1".into()),
            ("NEW", OTHER.into()),
            ("REFUSE_FRESH", "1".into()),
        ]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, true).unwrap();
        let before = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        host.full_prompt(&thread, Some("everything".into()));
        host.start_turn(&thread, "short", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_failed"),
            "{events:?}"
        );
        assert!(!host.restored(&thread));
        assert!(host.needs_history(&thread));
        host.stop().await;
        let after = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert_eq!(after, before);
    }

    #[tokio::test]
    async fn a_refusal_before_any_work_keeps_the_saved_conversation() {
        let rig = Rig::new();
        let (host, thread, events) = played(
            &rig,
            "refusal",
            &[json!({"jsonrpc": "2.0", "id": "@ID@", "error": {"code": -32603, "message": "no"}})],
            Some(SAVED),
        )
        .await;
        assert!(events.iter().any(|e| e["kind"] == "turn_failed"));
        host.stop().await;
        let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert!(
            record.contains(SAVED) && !host.restored(&thread),
            "{record}"
        );
    }

    /// A turn whose prompt `agy` answers with `lines` (protocol lines, one per line), on a new thread of a new host, or
    /// on `saved`; its events.
    async fn played(
        rig: &Rig,
        name: &str,
        lines: &[Value],
        saved: Option<&str>,
    ) -> (AntigravityHost, String, Vec<Value>) {
        let dir = rig.dir.join(name);
        std::fs::create_dir_all(&dir).unwrap();
        let fixture = dir.join("turn.jsonl");
        let text: String = lines
            .iter()
            .map(|l| format!("{l}\n").replace(r#""@ID@""#, "@ID@"))
            .collect();
        std::fs::write(&fixture, text).unwrap();
        let s = rig.settings(&[
            ("FIXTURE", fixture.display().to_string()),
            ("NEW", OTHER.into()),
        ]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        if let Some(cid) = saved {
            host.save(&mut host.inner(), cid, false).unwrap();
        }
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        (host, thread, events)
    }

    #[tokio::test]
    async fn a_tool_boundary_excludes_earlier_chunks_from_the_final_message() {
        let rig = Rig::new();
        let update = |u: Value| {
            json!({"jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "@SID@", "update": u}})
        };
        let chunk = |text: &str| {
            update(json!({"sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text}}))
        };
        let tool = update(json!({"sessionUpdate": "tool_call_update",
            "toolCallId": "t1", "status": "completed"}));
        let end = json!({"jsonrpc": "2.0", "id": "@ID@", "result": {"stopReason": "end_turn"}});
        let (host, _, events) = played(
            &rig,
            "post-tool",
            &[
                chunk("Waiting for the tests."),
                tool,
                chunk("All tests "),
                chunk("passed."),
                end,
            ],
            None,
        )
        .await;
        assert!(
            events
                .contains(&json!({"kind": "message", "text": "All tests passed.", "final": true})),
            "{events:?}"
        );
        host.stop().await;
    }

    #[test]
    fn only_agys_own_quota_notices_are_read_as_one() {
        for notice in [
            "\u{26a0} Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 30h12m5s.",
            "\n\u{26a0} Weekly quota reached. Resets in 2h30m0s.\n",
            "\u{26a0} 5-hour third-party usage limit reached. Resets in 1h.",
            "\u{26a0} You have exhausted your capacity on this model.",
            "\u{26a0} Your AI credits balance is too low to continue.",
        ] {
            assert!(quota_notice(notice), "{notice}");
        }
        for reply in [
            // The model's prose, a notice quoted in a longer answer, another warning, and a line too long to be agy's.
            "Individual quota reached. Resets in 2h.",
            "agy said:\n\u{26a0} Individual quota reached. Resets in 2h.",
            "\u{26a0} The quota on this project looks low.",
            &format!("\u{26a0} Individual quota reached. {}", "x".repeat(2048)),
        ] {
            assert!(!quota_notice(reply), "{reply}");
        }
    }

    #[tokio::test]
    async fn agys_quota_notice_as_reply_text_fails_the_turn_on_its_usage_limit() {
        let rig = Rig::new();
        let chunk = |text: &str| {
            json!({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "@SID@",
                   "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
        };
        let end = json!({"jsonrpc": "2.0", "id": "@ID@", "result": {"stopReason": "end_turn"}});
        // As agy 1.6 sends it (Tico Team #7931): the notice framed on lines of its own, the prompt ended as answered.
        let notice = "\n\u{26a0} Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 30h0m0s.\n";
        let before = crate::util::epoch_s();
        let (host, _, events) = played(&rig, "notice", &[chunk(notice), end.clone()], None).await;
        host.stop().await;
        // Its line break in a chunk of its own leaves it the notice.
        let bare = notice.trim();
        let parts = [chunk(bare), chunk("\n"), end.clone()];
        let (host, _, apart) = played(&rig, "notice-apart", &parts, None).await;
        host.stop().await;
        assert!(
            apart
                .iter()
                .any(|e| e["kind"] == "turn_failed" && e["class"] == "usage_limit"),
            "{apart:?}"
        );
        let failed = events
            .iter()
            .find(|e| e["kind"] == "turn_failed")
            .unwrap_or_else(|| panic!("{events:?}"));
        assert_eq!(failed["limit"], true, "{failed}");
        assert_eq!(failed["class"], "usage_limit", "{failed}");
        let reset = crate::util::parse_iso(failed["resets_at"].as_str().unwrap());
        assert!((reset - before - 30.0 * 3600.0).abs() < 120.0, "{failed}");
        assert!(
            !events
                .iter()
                .any(|e| e.to_string().contains("Individual quota")),
            "the notice is no answer: {events:?}"
        );
        // A reply that quotes it is the model's answer, in one chunk or with the notice in a chunk of its own.
        let quoted = "agy said:\n\u{26a0} Individual quota reached. Resets in 2h.";
        let (host, _, events) = played(&rig, "quoted", &[chunk(quoted), end.clone()], None).await;
        host.stop().await;
        assert!(
            events.contains(&json!({"kind": "message", "text": quoted, "final": true})),
            "{events:?}"
        );
        let split = [
            chunk("agy said: "),
            chunk("\u{26a0} Individual quota reached. Resets in 2h."),
            chunk(" So wait two hours."),
            end,
        ];
        let (host, _, events) = played(&rig, "split", &split, None).await;
        host.stop().await;
        assert!(
            events.iter().all(|e| e["kind"] != "turn_failed"),
            "{events:?}"
        );
        assert!(
            events.contains(&json!({"kind": "message", "final": true,
                "text": "agy said: \u{26a0} Individual quota reached. Resets in 2h. So wait two hours."})),
            "{events:?}"
        );
    }

    #[tokio::test]
    async fn a_turn_cut_short_fails_and_a_tool_seen_only_in_an_update_still_ran() {
        let rig = Rig::new();
        let chunk = json!({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "@SID@",
                           "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial"}}}});
        let failed = |events: &[Value]| {
            events
                .iter()
                .find(|e| e["kind"] == "turn_failed")
                .cloned()
                .unwrap_or_else(|| panic!("{events:?}"))
        };
        // A truncated answer is not a completed turn, and an answer with no result is none.
        for (name, result) in [
            ("max-tokens", json!({"stopReason": "max_tokens"})),
            ("max-requests", json!({"stopReason": "max_turn_requests"})),
            ("no-result", Value::Null),
        ] {
            let answer = json!({"jsonrpc": "2.0", "id": "@ID@", "result": result});
            let (host, _, events) = played(&rig, name, &[chunk.clone(), answer], None).await;
            assert!(events.iter().all(|e| e["kind"] != "message"), "{events:?}");
            assert_eq!(failed(&events)["limit"], false, "{name}");
            host.stop().await;
        }
        // A completed tool agy reports only by its update ran, and is reported once; the quota after it stays a limit.
        let update = json!({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "@SID@",
                            "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t9", "status": "completed"}}});
        let refusal = json!({"jsonrpc": "2.0", "id": "@ID@", "result": {"stopReason": "refusal"}});
        let (host, _, events) = played(
            &rig,
            "update-only",
            &[update.clone(), update, refusal],
            None,
        )
        .await;
        let tools: Vec<&Value> = events.iter().filter(|e| e["kind"] == "tool").collect();
        assert_eq!(
            tools,
            [&json!({"kind": "tool", "tool": "tool", "status": "started", "item_id": "t9"})]
        );
        assert_eq!(failed(&events)["limit"], true);
        host.stop().await;
        // A session id agy names in capitals is kept as it is, so its updates are the turn's.
        let upper = OTHER.to_uppercase();
        let dir = rig.dir.join("upper");
        std::fs::create_dir_all(&dir).unwrap();
        let fixture = dir.join("turn.jsonl");
        std::fs::write(
            &fixture,
            format!(
                "{chunk}\n{}\n",
                json!({"jsonrpc": "2.0", "id": "@ID@", "result": {"stopReason": "end_turn"}})
            )
            .replace(r#""@ID@""#, "@ID@"),
        )
        .unwrap();
        let s = rig.settings(&[
            ("FIXTURE", fixture.display().to_string()),
            ("NEW", upper.clone()),
        ]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "partial", "final": true})));
        host.stop().await;
        assert!(std::fs::read_to_string(host.path(&thread).unwrap())
            .unwrap()
            .contains(&upper));
    }

    #[tokio::test]
    async fn a_new_threads_conversation_is_kept_only_once_the_model_worked_or_the_turn_succeeded() {
        let rig = Rig::new();
        let refusal =
            json!({"jsonrpc": "2.0", "id": "@ID@", "error": {"code": -32603, "message": "no"}});
        let (host, thread, events) = played(&rig, "new-refusal", &[refusal.clone()], None).await;
        assert!(events.iter().any(|e| e["kind"] == "turn_failed"));
        assert!(!host.path(&thread).unwrap().exists());
        host.stop().await;
        // Work before the refusal: the conversation holds it, so it is the thread's.
        let chunk = json!({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "@SID@",
                           "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "a"}}}});
        let (host, thread, _) = played(&rig, "new-work", &[chunk, refusal], None).await;
        let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
        assert!(
            record.contains(OTHER) && !record.contains("needs_history"),
            "{record}"
        );
        assert!(!host.restored(&thread) && !host.needs_history(&thread));
        host.stop().await;
    }

    #[tokio::test]
    async fn a_tool_left_in_agys_group_goes_with_it_when_agy_exits_first() {
        let rig = Rig::new();
        let s = rig.settings(&[("ORPHAN", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .iter()
            .any(|e| e["kind"] == "turn_completed"));
        let orphan: i32 = rig.read(".orphan").trim().parse().unwrap();
        host.stop().await;
        let gone = (0..50).any(|_| {
            std::thread::sleep(Duration::from_millis(20));
            (unsafe { libc::kill(orphan, 0) }) == -1
        });
        assert!(gone, "the tool agy left ignoring SIGTERM is gone");
    }

    #[tokio::test]
    async fn a_turn_that_must_continue_its_conversation_stops_rather_than_start_another() {
        let rig = Rig::new();
        for (flag, error) in [("LOSE", LOST), ("NOINIT", UNCONFIRMED)] {
            let mut s = rig.settings(&[(flag, "1".into()), ("NEW", OTHER.into())]);
            s.require_existing_session = true;
            let (host, mut rx) = rig.host();
            let thread = host.start_thread(&s);
            host.save(&mut host.inner(), SAVED, false).unwrap();
            host.start_turn(&thread, "go on", None).await.unwrap();
            let events = turn_events(&mut rx).await;
            let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
            assert_eq!(failed["error"], error);
            assert!(crate::continuity::missing(error));
            host.stop().await;
            assert!(
                !rig.read(".calls").contains("session/new") && rig.read(".prompts").is_empty(),
                "no other conversation, and the prompt never went"
            );
            let record = std::fs::read_to_string(host.path(&thread).unwrap()).unwrap();
            assert!(
                record.contains(SAVED) && !record.contains(OTHER),
                "{record}"
            );
        }
    }

    #[tokio::test]
    async fn any_other_resumed_turn_agy_does_not_confirm_begins_a_new_conversation_after_the_wait()
    {
        let rig = Rig::new();
        let s = rig.settings(&[("NOINIT", "1".into()), ("NEW", OTHER.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.save(&mut host.inner(), SAVED, false).unwrap();
        host.start_turn(&thread, "hello", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        assert!(host.restored(&thread));
        host.stop().await;
    }

    #[tokio::test]
    async fn stop_waits_for_a_process_that_ignores_sigterm_to_go() {
        let rig = Rig::new();
        let s = rig.settings(&[("STUCK", "1".into())]);
        let (host, _rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        // Its SIGTERM is ignored once it says it is ready, so the stop must escalate.
        let ready = rig.dir.join("args.log.ready");
        let by = std::time::Instant::now() + Duration::from_secs(10);
        while !ready.exists() {
            assert!(std::time::Instant::now() < by, "the fake never got ready");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let pid: i32 = rig.read(".pid").trim().parse().unwrap();
        host.stop().await;
        assert_eq!(
            unsafe { libc::kill(pid, 0) },
            -1,
            "agy is gone once stop returns"
        );
    }

    #[test]
    fn agy_models_lists_one_row_per_model_with_its_levels_in_order() {
        let text = "Fetching available models...\n\
            gemini-helium-high\tGemini Helium (High)\n\
            gemini-helium-low\tGemini Helium (Low)\n\
            gemini-helium-xhigh\tGemini Helium (XHigh)\n\
            gemini-pro-orchestrator\tGemini Pro Orchestrator\n\
            claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n\
            \n\
            Error: something\n";
        assert_eq!(
            listed_models(text),
            vec![
                json!({"slug": "gemini-helium", "efforts": ["low", "high", "xhigh"], "default_effort": "high",
                       "display_name": "Gemini Helium"}),
                json!({"slug": "gemini-pro-orchestrator", "efforts": [], "default_effort": null,
                       "display_name": "Gemini Pro Orchestrator"}),
                json!({"slug": "claude-opus-5-5", "efforts": ["medium"], "default_effort": null,
                       "display_name": "Claude Opus 5.5"}),
            ]
        );
        assert_eq!(
            listed_models("gemini-4-neon-low"),
            vec![
                json!({"slug": "gemini-4-neon", "efforts": ["low"], "default_effort": null, "display_name": null})
            ]
        );
        assert!(listed_models("Please sign in\n").is_empty());
        let many: String = (0..=MAX_LISTED)
            .map(|i| format!("gemini-{i}-high\n"))
            .collect();
        assert!(listed_models(&many).is_empty(), "a cut list is none");
    }

    #[test]
    fn efforts_default_to_high_and_pick_the_sessions_model_and_thinking_level() {
        let s = Settings {
            effort: Some("very high".into()),
            ..Default::default()
        };
        assert!(model_effort(&s, None).is_err());
        assert_eq!(
            model_effort(&s, Some("xhigh")).unwrap(),
            ("gemini-4-neon".to_string(), "xhigh".to_string())
        );
        // A level newer than EFFORTS, which the server offers once `agy models` lists it.
        let newer = Settings {
            model: Some("gemini-helium-ultra".into()),
            ..Default::default()
        };
        assert_eq!(
            model_effort(&newer, Some("ultra")).unwrap(),
            ("gemini-helium".to_string(), "ultra".to_string())
        );
        let named = Settings {
            model: Some("gemini-4-hydrogen-low".into()),
            ..Default::default()
        };
        assert_eq!(
            model_effort(&named, None).unwrap(),
            ("gemini-4-hydrogen".to_string(), "high".to_string())
        );
        let options = json!([
            {"id": "model", "type": "select", "currentValue": "gemini-4-neon", "options": [
                {"group": "g", "name": "Gemini", "options": [{"value": "gemini-4-neon"}, {"value": "gemini-4-hydrogen"}]}]},
            {"id": "thinking_level", "category": "thought_level", "type": "select", "currentValue": "high",
             "options": [{"value": "low"}, {"value": "high"}]}]);
        assert_eq!(models(&json!({"configOptions": options})), 2);
        assert_eq!(models(&json!({"sessionId": "s"})), 0);
        assert_eq!(
            model_value(&options, "gemini-4-hydrogen", "low"),
            Ok(Some("gemini-4-hydrogen".into()))
        );
        assert_eq!(model_value(&options, "gemini-4-neon", "low"), Ok(None));
        assert!(model_value(&options, "gemini-9", "low")
            .unwrap_err()
            .contains("unavailable for this Google account"));
        // An older agy lists each model with its level in its id.
        let legacy = json!([{"id": "model", "type": "select", "currentValue": "x", "options": [{"value": "gemini-4-neon-low"}]}]);
        assert_eq!(
            model_value(&legacy, "gemini-4-neon", "low"),
            Ok(Some("gemini-4-neon-low".into()))
        );
        assert_eq!(model_value(&Value::Null, "gemini-4-neon", "low"), Ok(None));
        assert_eq!(
            effort_option(&options, "low"),
            Some("thinking_level".into())
        );
        assert_eq!(effort_option(&options, "high"), None);
        assert_eq!(effort_option(&options, "xhigh"), None);
    }

    #[test]
    fn mcp_servers_go_to_agy_only_in_a_transport_it_says_it_takes() {
        let settings = Settings {
            mcp_servers: vec![
                json!({"name": "docs", "transport": "http", "url": "https://docs.acme.example/mcp"}),
                json!({"name": "feed", "transport": "sse", "url": "https://feed.acme.example/sse"}),
            ],
            ..Default::default()
        };
        // agy 1.5.16 says none.
        assert_eq!(
            servers(&settings, &json!({"agentCapabilities": {}}), None),
            json!([])
        );
        let http = servers(
            &settings,
            &json!({"agentCapabilities": {"mcpCapabilities": {"http": true}}}),
            None,
        );
        assert_eq!(
            http,
            json!([{"type": "http", "name": "docs", "url": "https://docs.acme.example/mcp", "headers": []}])
        );
    }

    #[test]
    fn a_turns_agy_gets_ticos_own_tools_as_a_stdio_server_whatever_transports_it_advertises() {
        let mut settings = Settings {
            mcp_servers: vec![
                json!({"name": "docs", "transport": "http", "url": "https://docs.acme.example/mcp"}),
            ],
            ..Default::default()
        };
        for (k, v) in [
            ("HUB_API_URL", "https://tico.acme.example"),
            ("HUB_TOKEN", "run-token-1"),
            ("HUB_BOT", "builder"),
            ("PATH", "/usr/bin:/bin"),
            // The CA bundle agy is told of reaches the server too, so it reaches an https hub where agy does.
            ("SSL_CERT_FILE", "/etc/acme/ca.pem"),
        ] {
            settings.env.insert(k.into(), v.into());
        }
        let file = Path::new("/run/tico/agy-1/lease-token");
        let tico = |init: Value| servers(&settings, &init, Some(file));
        let hub = |got: &Value| got[0].clone();
        // agy 1.5.16 advertises no transport: Tico's tools still go, as stdio, reading the token from agy's file.
        let none = tico(json!({"agentCapabilities": {}}));
        assert_eq!(none.as_array().unwrap().len(), 1, "{none}");
        let script = crate::env::root().join("clients").join("hubmcp.py");
        assert_eq!(
            hub(&none),
            json!({"name": "tico", "command": crate::env::python().display().to_string(),
                   "args": [script.display().to_string()],
                   "env": [{"name": "HUB_API_URL", "value": "https://tico.acme.example"},
                           {"name": "HUB_TOKEN", "value": "tico-file:/run/tico/agy-1/lease-token"},
                           {"name": "HUB_BOT", "value": "builder"},
                           {"name": "SSL_CERT_FILE", "value": "/etc/acme/ca.pem"}]})
        );
        assert!(
            !none.to_string().contains("run-token-1"),
            "the token itself never goes in the request"
        );
        // One that takes http gets the bot's http server too, after Tico's own.
        let http = tico(json!({"agentCapabilities": {"mcpCapabilities": {"http": true}}}));
        assert_eq!(hub(&http)["name"], "tico");
        assert_eq!(http[1]["name"], "docs");
        // An empty token is no credential: no server that could only be refused.
        settings.env.insert("HUB_TOKEN".into(), String::new());
        assert_eq!(
            servers(&settings, &json!({"agentCapabilities": {}}), Some(file)),
            json!([])
        );
        // Outside a turn (no hub address or token) there is nothing of Tico's to pass.
        settings.env.remove("HUB_TOKEN");
        assert_eq!(
            servers(&settings, &json!({"agentCapabilities": {}}), Some(file)),
            json!([])
        );
    }

    /// A hub at a loopback address that answers every request with `body`, and the Authorization header of each.
    fn fake_hub(body: &'static str) -> (String, Arc<Mutex<Vec<String>>>) {
        use std::io::{BufRead, BufReader, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let seen = Arc::new(Mutex::new(vec![]));
        let got = seen.clone();
        std::thread::spawn(move || {
            for mut stream in listener.incoming().flatten() {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let (mut auth, mut length) = (String::new(), 0usize);
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 || line.trim().is_empty() {
                        break;
                    }
                    let lower = line.to_ascii_lowercase();
                    if lower.starts_with("authorization:") {
                        auth = line["authorization:".len()..].trim().to_string();
                    } else if let Some(n) = lower.strip_prefix("content-length:") {
                        length = n.trim().parse().unwrap_or(0);
                    }
                }
                let mut rest = vec![0u8; length];
                let _ = std::io::Read::read_exact(&mut reader, &mut rest);
                got.lock().unwrap().push(auth);
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        (url, seen)
    }

    #[tokio::test]
    async fn an_antigravity_turn_lists_and_calls_a_tico_tool_with_its_own_lease() {
        let rig = Rig::new();
        let (url, seen) = fake_hub(r#"{"name": "Acme Team", "members": []}"#);
        let settings = rig.settings(&[
            ("HUB_API_URL", url),
            ("HUB_TOKEN", "attempt-one".into()),
            ("MCP", "tico_team_show".into()),
        ]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "one", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "one", "final": true})));
        let mcp: Value = serde_json::from_str(rig.read(".mcp").trim()).unwrap();
        assert_eq!(mcp["server"], "tico");
        assert_eq!(mcp["listed"], true, "agy sees the tico tools");
        assert!(
            mcp["called"].as_str().unwrap().contains("Acme Team"),
            "the call reached the hub: {mcp}"
        );
        let seen = seen.lock().unwrap().clone();
        assert!(
            !seen.is_empty() && seen.iter().all(|a| a == "Bearer attempt-one"),
            "{seen:?}"
        );
        assert!(
            !rig.read(".calls").contains("attempt-one"),
            "the token is not in any request to agy"
        );
        host.release(false, None).await;
    }

    /// Whether process `pid` has gone (a stop reaps it at once; a kill is reaped by its owner soon after).
    async fn gone(pid: i32) -> bool {
        for _ in 0..100 {
            if unsafe { libc::kill(pid, 0) } == -1 {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        false
    }

    fn methods(calls: &str) -> Vec<&str> {
        calls.lines().filter_map(|l| l.split(' ').next()).collect()
    }

    #[tokio::test]
    async fn a_kept_agys_short_turns_each_have_their_own_stderr() {
        let rig = Rig::new();
        let settings = rig.settings(&[]);
        let (first, first_rx) = rig.host();
        let thread = first.start_thread(&settings);
        let (next, next_rx) = rig.host();
        for (host, mut rx, warm, warning) in [
            (first, first_rx, false, "nearly full"),
            (next, next_rx, true, "one more thing"),
        ] {
            if warm {
                host.resume_thread(&thread, &settings).unwrap();
            }
            let prompt = format!("warn {warning}");
            host.start_turn(&thread, &prompt, None).await.unwrap();
            // Read directly because turn_events skips stderr diagnostics.
            let mut tails = Vec::new();
            let mut replied = false;
            tokio::time::timeout(Duration::from_secs(10), async {
                loop {
                    let ev = rx.recv().await.expect("turn ended without idle");
                    if let Some(tail) = ev["stderr_tail"].as_str() {
                        assert_eq!(ev["kind"], "diagnostic");
                        tails.push(tail.to_owned());
                    }
                    if ev["kind"] == "message" && ev["final"] == true && ev["text"] == prompt {
                        replied = true;
                    }
                    if ev["kind"] == "status" && ev["state"] == "idle" {
                        break;
                    }
                }
            })
            .await
            .unwrap();
            assert!(replied);
            assert_eq!(host.warm(), warm);
            assert_eq!(tails, [warning]);
            host.release(true, None).await;
            while let Ok(ev) = rx.try_recv() {
                assert!(ev.get("stderr_tail").is_none(), "{ev:?}");
            }
        }
        assert_eq!(rig.runs().len(), 1);
        rig.pool.prune(true).await;
    }

    #[tokio::test]
    async fn a_threads_next_turn_goes_on_in_the_process_kept_for_it_holding_no_token_between() {
        let rig = Rig::new();
        // On a computer with turn limits each attempt names its own scope (execute.rs): not a start input.
        let scope = crate::turn_limits::SCOPE_ENV;
        let first = crate::turn_limits::scope_key("attempt-one");
        let mut s = rig.settings(&[("HUB_TOKEN", "attempt-one".into()), (scope, first.clone())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", Some("medium"))
            .await
            .unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "one", "final": true})));
        assert!(!host.warm());
        host.release(true, None).await;
        // Kept, its token file blank.
        let file = rig.read(".hub");
        let file = file.strip_prefix("tico-file:").unwrap();
        assert_eq!(std::fs::read_to_string(file).unwrap(), "");
        let pid = rig.pid();
        // The next attempt's host on the thread, on the same model and effort: the same process and conversation,
        // with no handshake again and nothing to set.
        s.env.insert("HUB_TOKEN".into(), "attempt-two".into());
        s.env
            .insert(scope.into(), crate::turn_limits::scope_key("attempt-two"));
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        let before = methods(&rig.read(".calls")).len();
        next.start_turn(&thread, "two", Some("medium"))
            .await
            .unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "two", "final": true})));
        assert!(next.warm());
        assert_eq!(rig.runs().len(), 1, "one process");
        assert_eq!(methods(&rig.read(".calls"))[before..], ["session/prompt"]);
        assert_eq!(rig.read(".prompts"), "one\ntwo\n", "each prompt once");
        assert_eq!(rig.read(".tokens"), "attempt-one\nattempt-two\n");
        // It is still in the first attempt's scope: a memory kill now is this attempt's (turn_limits::oom_failure).
        assert_eq!(next.scopes(), vec![format!("{first}-{pid}.scope")]);
        next.release(true, None).await;
        rig.pool.prune(true).await;
        assert!(gone(pid).await, "the runner stopping stops it");
    }

    #[tokio::test]
    async fn a_new_model_or_effort_is_never_run_in_a_process_kept_on_another() {
        // The model and effort are among what a kept agy was started for: a turn on another one goes on in a new agy,
        // which resumes the conversation and sets them, never in a process whose settings may not have been taken.
        let rig = Rig::new();
        // On agy's own default model first, so the later change to another one must be set in the new process.
        let mut s = rig.settings(&[]);
        s.model = Some("gemini-4-neon".into());
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", Some("medium"))
            .await
            .unwrap();
        turn_events(&mut rx).await;
        host.release(true, None).await;
        let first = rig.pid();
        // Another effort.
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", Some("xhigh"))
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        assert!(!next.warm());
        assert_eq!(rig.runs().len(), 2, "a new process for the new effort");
        assert!(gone(first).await, "the old one went");
        let calls = rig.read(".calls");
        assert!(calls.contains(r#""configId": "thinking_level", "sessionId": "6f9619ff-8b86-d011-b42d-00c04fc964ff", "value": "xhigh""#), "{calls}");
        next.release(true, None).await;
        // Another model, the effort as before.
        let second = rig.pid();
        s.model = Some("gemini-4-hydrogen".into());
        let before = rig.read(".calls").lines().count();
        let (last, mut rx) = rig.host();
        last.resume_thread(&thread, &s).unwrap();
        last.start_turn(&thread, "three", Some("xhigh"))
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.iter().any(|e| e["kind"] == "turn_completed"),
            "{events:?}"
        );
        assert!(!last.warm());
        assert_eq!(rig.runs().len(), 3, "a new process for the new model");
        assert!(gone(second).await, "the old one went");
        assert!(
            after_auth(&rig, before).contains(&set_call("model", "gemini-4-hydrogen")),
            "{}",
            rig.read(".calls")
        );
        assert_eq!(
            rig.read(".prompts"),
            "one\ntwo\nthree\n",
            "each prompt once"
        );
        last.stop().await;
        rig.pool.prune(true).await;
    }

    /// A late-reply wake that records what it was given and answers `woke`.
    fn recording_wake(woke: Option<bool>) -> (Wake, mpsc::UnboundedReceiver<Value>) {
        let (tx, rx) = mpsc::unbounded_channel();
        let wake: Wake = Arc::new(move |body| {
            let _ = tx.send(body);
            Box::pin(async move { woke })
        });
        (wake, rx)
    }

    /// Until `what` is in the fake's log `file`, for up to `tries` times 20 ms.
    async fn logged(rig: &Rig, file: &str, what: &str, tries: usize) -> bool {
        for _ in 0..tries {
            if rig.read(file).contains(what) {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        false
    }

    #[tokio::test]
    async fn a_reply_agy_gives_after_its_turn_ended_wakes_the_thread_once_and_its_process_waits_for_that_turn(
    ) {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        host.release(true, None).await;
        let pid = rig.pid();
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        let body = tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        assert_eq!(body, json!({"text": "Tests passed. All 12.", "asked": []}));
        // Kept past the idle time while that wake's turn comes, which goes on in the same process and conversation.
        let kept = std::time::Instant::now();
        rig.pool
            .prune_at(kept + crate::keeper::IDLE + Duration::from_secs(1), false)
            .await;
        assert_eq!(unsafe { libc::kill(pid, 0) }, 0, "kept for the wake's turn");
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "two", "final": true})));
        assert!(next.warm());
        assert_eq!(rig.runs().len(), 1, "one process");
        assert!(woke.try_recv().is_err(), "one wake");
        next.stop().await;
    }

    /// Until `check` holds of the process's late-reply state, for up to 10 s.
    async fn waited(waiting: &Arc<Mutex<Waiting>>, check: impl Fn(&Waiting) -> bool) -> bool {
        for _ in 0..500 {
            if check(&waiting.lock().unwrap()) {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        false
    }

    #[tokio::test]
    async fn a_permission_agy_asks_after_its_turn_ended_waits_for_the_next_turn_which_gives_it() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_ASK", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        let waiting = host.waiting_of();
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        let body = tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        // What it asks just after its reply ends is named in the same wake.
        assert_eq!(
            body,
            json!({"text": "Tests passed. All 12.", "asked": ["Push the branch"]})
        );
        // Held: read by the kept process and not answered by the time the next turn starts.
        assert!(waited(&waiting, |w| w.held == 1).await);
        let calls = rig.read(".order").lines().count();
        assert!(!rig.read(".order").contains("reply ask-1"));
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        turn_events(&mut rx).await;
        assert!(next.warm());
        // The next turn gives it before anything else it sends.
        let order: Vec<String> = rig.read(".order").lines().map(String::from).collect();
        assert_eq!(order[calls], "reply ask-1", "{order:?}");
        assert!(order[calls + 1].starts_with("call "), "{order:?}");
        let replies = rig.read(".replies");
        let given = replies
            .lines()
            .find(|l| l.contains("ask-1"))
            .expect("answered");
        assert!(given.contains(r#""optionId":"allow""#), "{given}");
        next.stop().await;
    }

    #[tokio::test]
    async fn a_late_reply_still_being_spoken_keeps_its_process_past_the_idle_time() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_HOLD_END", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        let waiting = host.waiting_of();
        host.release(true, None).await;
        let pid = rig.pid();
        let kept = std::time::Instant::now();
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        // Its first words are in, its end is not: past the idle time it is still kept, and nothing has gone yet.
        assert!(waited(&waiting, |w| w.until.is_some()).await);
        rig.pool
            .prune_at(kept + crate::keeper::IDLE + Duration::from_secs(1), false)
            .await;
        assert_eq!(unsafe { libc::kill(pid, 0) }, 0, "kept while it speaks");
        assert!(woke.try_recv().is_err());
        std::fs::write(rig.dir.join("args.log.end"), "").unwrap();
        let body = tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        assert_eq!(body, json!({"text": "Tests passed. All 12.", "asked": []}));
        rig.pool.prune(true).await;
    }

    #[tokio::test]
    async fn what_agy_says_after_asking_reaches_the_thread_in_the_wake_and_the_next_turns_reply() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_ASK_FIRST", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        let waiting = host.waiting_of();
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        // The line it says right after asking goes in the same wake as the ask.
        let body = tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        assert_eq!(
            body,
            json!({"text": "Pushing now.", "asked": ["Push the branch"]})
        );
        // What it says once the wake went starts the next turn's reply.
        std::fs::write(rig.dir.join("args.log.more"), "").unwrap();
        assert!(waited(&waiting, |w| w.after.contains("Pushed.")).await);
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "message", "text": "Pushed.\n\ntwo", "final": true})),
            "{events:?}"
        );
        assert!(rig.read(".order").contains("reply ask-1"));
        next.stop().await;
    }

    #[tokio::test]
    async fn when_the_hub_wakes_no_one_a_permission_agy_asks_after_its_turn_is_refused() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_ASK", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        // The hub woke no one (its task has ended): what agy asks is refused, as no turn will give it.
        let (wake, mut woke) = recording_wake(Some(false));
        host.on_late(wake, None);
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        assert!(logged(&rig, ".replies", "ask-1", 500).await);
        let replies = rig.read(".replies");
        let refused = replies.lines().find(|l| l.contains("ask-1")).unwrap();
        assert!(refused.contains("cancelled"), "{refused}");
        rig.pool.prune(true).await;
    }

    #[tokio::test]
    async fn a_late_reply_cut_off_by_the_next_turn_starts_that_turns_reply() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_HOLD_END", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        let waiting = host.waiting_of();
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        // Its words are in, its end is not, when the thread's next turn takes the process.
        assert!(waited(&waiting, |w| w.until.is_some()).await);
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(
                &json!({"kind": "message", "text": "Tests passed. All 12.\n\ntwo", "final": true})
            ),
            "{events:?}"
        );
        assert!(
            woke.try_recv().is_err(),
            "no wake: that turn is already here"
        );
        next.stop().await;
    }

    #[tokio::test]
    async fn a_permission_agy_asks_with_no_title_is_still_named_in_the_wake() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_ASK", "1".into()), ("LATE_ASK_UNTITLED", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        let body = tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        // The hub takes no wake that says nothing: an unnamed ask is still an ask.
        assert_eq!(body["asked"], json!([UNTITLED]));
        rig.pool.prune(true).await;
    }

    #[tokio::test]
    async fn agy_speaking_on_after_it_asked_does_not_hold_back_the_wake() {
        let rig = Rig::new();
        let s = rig.settings(&[("LATE_ASK_FIRST", "1".into()), ("LATE_TALKING", "1".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        host.on_late(wake, None);
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        // It keeps speaking until the test has the wake: the wake for its ask comes while it does.
        let body = tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake while it speaks")
            .unwrap();
        std::fs::write(rig.dir.join("args.log.stop"), "").unwrap();
        assert_eq!(body["asked"], json!(["Push the branch"]));
        assert!(text_of(&body["text"]).starts_with("Pushing now."), "{body}");
        rig.pool.prune(true).await;
    }

    #[tokio::test]
    async fn what_agy_says_after_its_wake_reaches_the_next_turn_scrubbed_of_the_earlier_attempts_secrets(
    ) {
        let rig = Rig::new();
        // The second one lies across the cut of what is passed on.
        let said = " Pushed with tok-SYNTH-41.";
        let pad = ".".repeat(LATE_CHARS - 6 - said.len());
        let s = rig.settings(&[
            ("LATE_ASK_FIRST", "1".into()),
            ("LATE_AFTER", format!("{said}{pad}tok-SYNTH-41")),
        ]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "later", None).await.unwrap();
        turn_events(&mut rx).await;
        let (wake, mut woke) = recording_wake(Some(true));
        let secrets = Arc::new(crate::redact::Redactor::new(&["tok-SYNTH-41".to_string()]));
        host.on_late(wake, Some(secrets));
        let waiting = host.waiting_of();
        host.release(true, None).await;
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        tokio::time::timeout(Duration::from_secs(10), woke.recv())
            .await
            .expect("a wake")
            .unwrap();
        std::fs::write(rig.dir.join("args.log.more"), "").unwrap();
        assert!(waited(&waiting, |w| w.after.contains("Pushed")).await);
        // The next turn holds its own secrets only, not the earlier attempt's.
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let said = format!("{events:?}");
        assert!(said.contains("Pushed with"), "{said}");
        assert!(!said.contains("tok-"), "{said}");
        next.stop().await;
    }

    #[tokio::test]
    async fn a_kept_process_goes_when_idle_and_another_home_gets_its_own() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        // Unused for T3's two minutes: stopped (as of then: the keeper's clock is its caller's).
        let idle = Arc::new(Keeper::new(rig.dir.join("idle"), 4));
        let (host, mut rx) = rig.host_on(idle.clone());
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", None).await.unwrap();
        turn_events(&mut rx).await;
        host.release(true, None).await;
        let pid = rig.pid();
        let kept = std::time::Instant::now();
        idle.prune_at(kept + crate::keeper::IDLE - Duration::from_secs(5), false)
            .await;
        assert_eq!(
            unsafe { libc::kill(pid, 0) },
            0,
            "kept within the two minutes"
        );
        idle.prune_at(kept + crate::keeper::IDLE, false).await;
        assert!(gone(pid).await, "evicted once idle");
        // Another home: a process of its own, the kept one stopped.
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", None).await.unwrap();
        turn_events(&mut rx).await;
        host.release(true, None).await;
        let kept = rig.pid();
        let mut other = s.clone();
        other
            .env
            .insert("HOME".into(), rig.dir.join("other").display().to_string());
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &other).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        turn_events(&mut rx).await;
        assert!(!next.warm() && gone(kept).await);
        assert!(rig.runs()[2].contains(&rig.dir.join("other/.gemini").display().to_string()));
        next.stop().await;
    }

    #[tokio::test]
    async fn a_kept_process_that_died_is_replaced_by_one_that_resumes_and_nothing_is_sent_twice() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", None).await.unwrap();
        turn_events(&mut rx).await;
        host.release(true, None).await;
        let pid = rig.pid();
        unsafe { libc::kill(pid, libc::SIGKILL) };
        assert!(gone(pid).await);
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "two", "final": true})));
        assert!(!next.warm());
        next.stop().await;
        assert_eq!(rig.runs().len(), 2);
        assert!(rig.read(".calls").contains(&format!(
            r#"session/resume {{"cwd": "{}", "mcpServers": [], "sessionId": "{SAVED}"}}"#,
            rig.dir.display()
        )));
        assert_eq!(rig.read(".prompts"), "one\ntwo\n");
    }

    #[tokio::test]
    async fn a_stopped_turn_is_cancelled_in_agy_and_its_process_kept() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hang", None).await.unwrap();
        let by = std::time::Instant::now() + Duration::from_secs(10);
        while !rig.read(".prompts").contains("hang") {
            assert!(std::time::Instant::now() < by, "the prompt never went");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        host.interrupt().await;
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "interrupted"})),
            "{events:?}"
        );
        assert!(rig.read(".calls").contains("session/cancel"));
        // Nothing runs now, so a second stop leaves it.
        host.interrupt().await;
        assert!(host.alive());
        host.release(true, None).await;
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .iter()
            .any(|e| e["kind"] == "turn_completed"));
        assert!(next.warm() && rig.runs().len() == 1);
        next.stop().await;
    }

    #[tokio::test]
    async fn a_command_agy_left_running_holds_the_turn_until_its_reply() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "background", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        // What agy said once the command it put in the background ended is the turn's own answer, in this thread; a
        // daemon it started does not hold the turn.
        let message = events.iter().find(|e| e["kind"] == "message").unwrap();
        assert_eq!(message["text"], "tests passed", "{events:?}");
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        assert!(host.alive());
        host.stop().await;
    }

    #[tokio::test]
    async fn a_command_that_never_reports_back_ends_the_turn_and_pins_its_process() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let pool = Arc::new(Keeper::new(rig.dir.join("pinned"), 4));
        let (host, mut rx) = rig.host_on(pool.clone());
        let thread = host.start_thread(&s);
        let started = std::time::Instant::now();
        host.start_turn(&thread, "background forever", None)
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        // Held for the command's quiet time first (T3's 30 minutes; a second in tests).
        assert!(started.elapsed() >= COMMAND_HOLD, "{:?}", started.elapsed());
        host.release(true, None).await;
        let pid = rig.pid();
        // Kept past the idle time while the command runs: background work pins it (keeper::MAX_PIN).
        let kept = std::time::Instant::now();
        pool.prune_at(kept + crate::keeper::IDLE + Duration::from_secs(1), false)
            .await;
        assert_eq!(unsafe { libc::kill(pid, 0) }, 0, "pinned by its command");
        pool.prune(true).await;
        assert!(gone(pid).await);
    }

    #[tokio::test]
    async fn an_agy_that_exits_fails_its_turn_though_a_program_it_left_running_holds_its_output() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        let started = std::time::Instant::now();
        host.start_turn(&thread, "leave", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            started.elapsed() < Duration::from_secs(15),
            "turn waited for the 30s detached child instead of ending after HELD_OUTPUT_GRACE: {:?}",
            started.elapsed()
        );
        let left: i32 = rig.read(".left").trim().parse().unwrap();
        // `turn_sweep::finish` now reaps detached session children carrying `TICO_TURN_MARK` when agy exits.
        assert!(
            gone(left).await,
            "the detached program agy left running should have been swept on exit"
        );
        assert!(
            events.iter().any(|e| e["kind"] == "turn_failed"),
            "{events:?}"
        );
        assert!(
            events.iter().any(|e| e.to_string().contains("almost done")),
            "what agy wrote before it exited is kept: {events:?}"
        );
    }

    #[tokio::test]
    async fn a_command_left_after_its_turn_ends_with_its_process_when_that_turn_is_to_end() {
        let rig = Rig::new();
        let s = rig.settings(&[("ORPHAN", "1".into())]);
        let pool = Arc::new(Keeper::new(rig.dir.join("ended"), 4));
        let (host, mut rx) = rig.host_on(pool.clone());
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "background forever", None)
            .await
            .unwrap();
        turn_events(&mut rx).await;
        host.release(true, None).await;
        assert!(pool.ran(&thread, "a1"), "its command still runs");
        assert_eq!(pool.working(), ["a1"]);
        let pid = rig.pid();
        // A real child in agy's process group, as a command it runs is.
        let child: i32 = rig.read(".orphan").trim().parse().unwrap();
        assert_eq!(pool.end_ran(&["another".into()]), 0);
        assert_eq!(
            unsafe { (libc::kill(pid, 0), libc::kill(child, 0)) },
            (0, 0)
        );
        assert_eq!(pool.end_ran(&["a1".into()]), 1);
        assert!(gone(pid).await && gone(child).await);
        assert!(pool.working().is_empty());
    }

    #[tokio::test]
    async fn a_stop_while_the_turn_waits_on_a_command_ends_it_and_cancels_in_agy() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "background forever", None)
            .await
            .unwrap();
        rig.answered().await;
        host.interrupt().await;
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "interrupted"})),
            "{events:?}"
        );
        // Told to stop the command too; the turn ends without waiting for agy to read it.
        let by = std::time::Instant::now() + Duration::from_secs(10);
        while !rig.read(".calls").contains("session/cancel") {
            assert!(std::time::Instant::now() < by, "agy was never told");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(host.alive());
        host.stop().await;
    }

    /// What the turn sent so far, without waiting.
    fn sent(rx: &mut mpsc::UnboundedReceiver<Value>) -> Vec<Value> {
        std::iter::from_fn(|| rx.try_recv().ok()).collect()
    }

    #[tokio::test]
    async fn a_schedule_agy_set_holds_the_turn_past_a_commands_quiet_time() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "schedule", None).await.unwrap();
        rig.answered().await;
        // A schedule is waited on until it fires (T3 holds commands only 30 minutes), not ended at a command's time.
        tokio::time::sleep(COMMAND_HOLD + SETTLE).await;
        let early = sent(&mut rx);
        assert!(
            !early.iter().any(|e| e["kind"] == "turn_completed"),
            "{early:?}"
        );
        rig.go(".wake");
        let events = turn_events(&mut rx).await;
        let message = events.iter().find(|e| e["kind"] == "message").unwrap();
        assert_eq!(message["text"], "woke", "{events:?}");
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_child_agent_still_at_work_holds_the_turn_until_it_reports() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "child at work", None)
            .await
            .unwrap();
        rig.answered().await;
        // Its launch completed at once; agy's own records say the child works on, so the turn is not over.
        tokio::time::sleep(SETTLE + Duration::from_secs(1)).await;
        let early = sent(&mut rx);
        assert!(
            !early.iter().any(|e| e["kind"] == "turn_completed"),
            "{early:?}"
        );
        rig.go(".report");
        let events = turn_events(&mut rx).await;
        let message = events.iter().find(|e| e["kind"] == "message").unwrap();
        assert_eq!(message["text"], "child done", "{events:?}");
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        host.stop().await;
    }

    #[tokio::test]
    async fn a_command_ending_with_no_reply_ends_the_turn_after_the_settle_time() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        let started = std::time::Instant::now();
        host.start_turn(&thread, "background quiet", None)
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        // The update that ended the command is not a reply begun, waited on for REPLY_QUIET.
        assert!(started.elapsed() < REPLY_QUIET, "{:?}", started.elapsed());
        host.stop().await;
    }

    #[tokio::test]
    async fn a_command_left_by_an_earlier_turn_does_not_hold_the_next() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "background forever", None)
            .await
            .unwrap();
        turn_events(&mut rx).await;
        // agy never said the command ended: the process stays pinned by it, but only a turn's own work holds that turn.
        let started = std::time::Instant::now();
        host.start_turn(&thread, "two", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        assert!(started.elapsed() < SETTLE, "{:?}", started.elapsed());
        host.stop().await;
    }

    #[tokio::test]
    async fn a_message_mid_turn_steers_agy_with_another_prompt() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        let turn = host.start_turn(&thread, "steerable", None).await.unwrap();
        let by = std::time::Instant::now() + Duration::from_secs(10);
        while !rig.read(".prompts").contains("steerable") {
            assert!(std::time::Instant::now() < by, "the prompt never went");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        host.steer(&thread, &turn, "also this").await.unwrap();
        let events = turn_events(&mut rx).await;
        // One turn, carried on under the steer: its answer is both prompts', its usage both prompts' too.
        let message = events.iter().find(|e| e["kind"] == "message").unwrap();
        assert_eq!(message["text"], "working also this", "{events:?}");
        let tokens = events.iter().find(|e| e["kind"] == "tokens").unwrap();
        assert_eq!(
            (tokens["input"].clone(), tokens["output"].clone()),
            (json!(15), json!(3))
        );
        assert_eq!(
            events
                .iter()
                .filter(|e| e["kind"] == "turn_completed")
                .count(),
            1,
            "{events:?}"
        );
        assert_eq!(rig.read(".prompts"), "steerable\nalso this\n");
        // Over, the turn takes no steer: the message gets a turn of its own.
        assert!(matches!(
            host.steer(&thread, &turn, "late").await,
            Err(HostError::SteerRefused(_))
        ));
        host.stop().await;
    }

    #[tokio::test]
    async fn an_agy_older_than_1_5_is_never_steered() {
        let rig = Rig::new();
        let s = rig.settings(&[("VERSION", "1.4.9".into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        let turn = host.start_turn(&thread, "hang", None).await.unwrap();
        let by = std::time::Instant::now() + Duration::from_secs(10);
        while !rig.read(".prompts").contains("hang") {
            assert!(std::time::Instant::now() < by, "the prompt never went");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        // Its harness queues a prompt sent mid-turn (T3's PROMPT_STEERING_RELEASE): the message waits for its own turn.
        assert!(matches!(
            host.steer(&thread, &turn, "also this").await,
            Err(HostError::SteerRefused(_))
        ));
        assert_eq!(rig.read(".prompts"), "hang\n");
        host.interrupt().await;
        turn_events(&mut rx).await;
        host.stop().await;
    }

    #[tokio::test]
    async fn the_reply_streams_as_agy_sends_it() {
        let rig = Rig::new();
        let s = rig.settings(&[]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "wait", None).await.unwrap();
        // agy holds the rest of its answer back until told: its first words are passed on before it.
        let first = loop {
            let ev = tokio::time::timeout(Duration::from_secs(10), rx.recv())
                .await
                .unwrap()
                .unwrap();
            assert!(
                ev["kind"] != "message" && ev["kind"] != "turn_completed",
                "{ev}"
            );
            if ev["kind"] == "delta" {
                break ev;
            }
        };
        assert_eq!(
            (&first["text"], &first["delta_kind"]),
            (&json!("early"), &json!("text"))
        );
        std::fs::write(rig.dir.join("args.log.go"), "").unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "early late", "final": true})));
        host.stop().await;
    }

    /// A turn on the plan `items` hand: its home made and held as a turn's, the settings that run on it, and the home.
    fn plan_turn(
        rig: &Rig,
        items: &Value,
    ) -> (
        Settings,
        Vec<crate::model_subscriptions::Delivered>,
        PathBuf,
    ) {
        use crate::model_subscriptions as subs;
        let mut env = rig.settings(&[]).env;
        let mut got = subs::apply(
            &rig.dir,
            items,
            &mut env,
            &mut vec![],
            &mut Default::default(),
        );
        subs::start(&mut got, "antigravity", &mut env).unwrap();
        let home = subs::plan_home(&got, "antigravity").unwrap();
        let settings = Settings {
            env,
            plan_home: Some(home.clone()),
            ..rig.settings(&[])
        };
        (settings, got, PathBuf::from(home))
    }

    #[tokio::test]
    async fn a_plan_turns_agy_goes_on_for_the_same_plan_and_its_home_goes_with_it() {
        use crate::model_subscriptions as subs;
        let rig = Rig::new();
        let items = json!([{"id": "agyplan", "runtime": "antigravity", "kind": "antigravity_login",
                            "file": subs::AGY_TOKEN, "revision": 1, "billing": "subscription",
                            "value": r#"{"token":{"access_token":"ya29.synthetic-plan-token-0123456789"}}"#}]);
        let (s, mut got, first) = plan_turn(&rig, &items);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "one", None).await.unwrap();
        turn_events(&mut rx).await;
        host.release(true, None).await;
        subs::finish(&mut got);
        // The turn is over, its process kept: the home and its sign-in stay while it runs.
        assert!(first.join(subs::AGY_TOKEN).exists());
        let pid = rig.pid();
        // The next turn on the same plan, handed a home of its own, goes on in that process.
        let (s, mut got, second) = plan_turn(&rig, &items);
        assert_ne!(first, second);
        let (next, mut rx) = rig.host();
        next.resume_thread(&thread, &s).unwrap();
        next.start_turn(&thread, "two", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "message", "text": "two", "final": true})));
        assert!(next.warm());
        assert_eq!(rig.runs().len(), 1, "one process");
        next.release(true, None).await;
        subs::finish(&mut got);
        assert!(!second.exists() && first.join(subs::AGY_TOKEN).exists());
        // Released after two minutes unused: its home and sign-in go with it.
        rig.pool
            .prune_at(std::time::Instant::now() + crate::keeper::IDLE, false)
            .await;
        assert!(gone(pid).await);
        assert!(!first.exists(), "no copy left behind");
        // A turn no longer handed the plan gets a process of its own.
        let own = rig.settings(&[]);
        let (last, mut rx) = rig.host();
        last.resume_thread(&thread, &own).unwrap();
        last.start_turn(&thread, "three", None).await.unwrap();
        turn_events(&mut rx).await;
        assert!(!last.warm());
        assert_eq!(rig.runs().len(), 2);
        last.stop().await;
    }

    #[tokio::test]
    async fn proc_reap_blanks_lease_token_before_sigterm() {
        let dir =
            std::env::temp_dir().join(format!("agy-revoke-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let lease = crate::warm::LeaseToken::new(dir.clone(), None, STOP_GRACE);
        assert!(lease.lend("secret-agy-tok"));
        let script = dir.join("fake-agy");
        let ready = dir.join("ready");
        let at_term = dir.join("at-term");
        crate::util::write_script(
            &script,
            &format!(
                r#"#!/usr/bin/env python3
import os, signal, time
def on_term(*_):
    with open({out:?}, "w") as f:
        f.write(open({lease:?}).read())
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
with open({ready:?}, "w") as f:
    f.write("ok")
while True:
    time.sleep(0.1)
"#,
                out = at_term.display().to_string(),
                lease = lease.path().display().to_string(),
                ready = ready.display().to_string(),
            ),
        );
        let mut cmd = tokio::process::Command::new(&script);
        cmd.stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        super::super::new_group(&mut cmd);
        let child = cmd.spawn().unwrap();
        let (stopper, exited_rx) = super::super::own(child);
        let exited = super::super::exit_code(exited_rx);
        let by = std::time::Instant::now() + Duration::from_secs(5);
        while !ready.exists() {
            assert!(std::time::Instant::now() < by, "fake agy did not start");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let proc = Proc {
            stopper,
            exited,
            lease: Arc::new(lease),
            sweep: Arc::new(Mutex::new(None)),
        };
        proc.reap().await;
        assert_eq!(
            std::fs::read_to_string(&at_term).unwrap(),
            "",
            "antigravity Proc::reap must blank lease-token before SIGTERM"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn acp_env_forces_file_token_storage_for_google_oauth_only_and_strips_ambient_overrides() {
        let mut base = Env::new();
        base.insert("HOME".into(), "/home/bot".into());
        base.insert("AGY_CLI_FORCE_FILE_TOKEN_STORAGE".into(), "0".into());
        base.insert("AGY_UNIFIED_LOGIN".into(), "0".into());
        base.insert("AGY_ACP_FORCE_FILE_STORAGE".into(), "0".into());
        base.insert("GEMINI_API_KEY".into(), "AIza-key".into());

        // Plan turn: always Google OAuth, strips API key & ambient overrides, sets forced file token storage.
        let plan_env = acp_env(&base, "/tmp/plan-home", true);
        assert_eq!(
            plan_env
                .get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
                .map(String::as_str),
            Some("1")
        );
        assert_eq!(
            plan_env.get("SSH_CONNECTION").map(String::as_str),
            Some("127.0.0.1 0 127.0.0.1 0")
        );
        assert!(!plan_env.contains_key("AGY_UNIFIED_LOGIN"));
        assert!(!plan_env.contains_key("GEMINI_API_KEY"));

        // Non-plan API-key turn: keeps GEMINI_API_KEY, omits forced file token storage and fake SSH_CONNECTION.
        let key_env = acp_env(&base, "/home/bot/.gemini", false);
        assert_eq!(
            key_env.get("GEMINI_API_KEY").map(String::as_str),
            Some("AIza-key")
        );
        assert!(!key_env.contains_key("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"));
        assert!(!key_env.contains_key("SSH_CONNECTION"));

        // Non-plan personal Google turn: forces file token storage and sets SSH_CONNECTION.
        base.remove("GEMINI_API_KEY");
        let personal_env = acp_env(&base, "/home/bot/.gemini", false);
        assert_eq!(
            personal_env
                .get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
                .map(String::as_str),
            Some("1")
        );
        assert_eq!(
            personal_env.get("SSH_CONNECTION").map(String::as_str),
            Some("127.0.0.1 0 127.0.0.1 0")
        );
        assert!(!personal_env.contains_key("AGY_UNIFIED_LOGIN"));
    }

    #[test]
    fn signed_out_ignores_oauth_network_and_dns_errors() {
        assert!(signed_out(
            &json!({"code": -32000, "message": "Authentication required"})
        ));
        assert!(signed_out(
            &json!({"code": -32603, "message": "No browser is available here"})
        ));
        assert!(!signed_out(&json!({
            "code": -32000,
            "message": "Post \"https://oauth2.googleapis.com/token\": dial tcp: lookup oauth2.googleapis.com: no such host"
        })));
        assert!(!signed_out(&json!({
            "code": -32000,
            "message": "token refresh failed: connection refused"
        })));
        let data_dns = json!({
            "code": -32000,
            "message": "Authentication required",
            "data": {"detail": "dial tcp: lookup oauth2.googleapis.com: no such host"}
        });
        assert!(!signed_out(&data_dns));
        assert!(is_acp_network_error(&data_dns));
        let scrub = crate::redact::Redactor::new(&[]);
        let emitted = said(&data_dns, &scrub);
        assert_eq!(
            emitted,
            "Antigravity could not reach Google (network error)"
        );
        assert!(!crate::hosts::is_auth_rejected_on("antigravity", &emitted));
        // Non-OAuth localhost transport error (e.g. MCP server) must NOT be misreported as "could not reach Google".
        let mcp_err = json!({
            "code": -32603,
            "message": "MCP server failed: dial tcp 127.0.0.1:9999: connection refused"
        });
        assert!(!is_acp_network_error(&mcp_err));
        assert!(said(&mcp_err, &scrub).contains("MCP server failed"));
    }

    #[test]
    fn a_quota_error_sent_as_json_keeps_its_reset() {
        // Antigravity 1.5 can attach the quota details only as the HTTP JSON body, pretty-printed or compact (T3 Code
        // b4b9059c0f): it is the same quota, with the same reset, as the Go-map form.
        let now = 1_797_459_500.0; // 2026-12-16T22:18:20Z
        let scrub = crate::redact::Redactor::new(&[]);
        let json_quota = |metadata: Value, compact: bool| {
            let body = json!({"error": {
                "code": 429,
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "domain": "cloudcode-pa.googleapis.com",
                     "metadata": metadata, "reason": "QUOTA_EXHAUSTED"},
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "42s"},
                ],
                "message": "Quota exhausted for test model.",
                "status": "RESOURCE_EXHAUSTED",
            }});
            let body = if compact {
                serde_json::to_string(&body).unwrap()
            } else {
                serde_json::to_string_pretty(&body).unwrap()
            };
            format!("RESOURCE_EXHAUSTED (code 429): Quota exhausted for test model.\u{1a}HTTP 429 Too Many Requests\n\n{body}\n")
        };
        for compact in [false, true] {
            // The stamp wins over the delays.
            let text = json_quota(
                json!({"quotaResetDelay": "3600s", "quotaResetTimeStamp": "2026-12-17T00:00:00Z"}),
                compact,
            );
            let f = step_failure(&text, false, false, now, &scrub);
            assert_eq!(f.code, Some("api_error_429"), "{text}");
            assert_eq!(
                f.resets_at.as_deref(),
                Some("2026-12-17T00:00:00Z"),
                "{text}"
            );
            assert_eq!(
                f.text,
                format!("{QUOTA}; it resets at 2026-12-17T00:00:00Z")
            );
            // The quota's delay outranks the retry's.
            let text = json_quota(json!({"quotaResetDelay": "3600s"}), compact);
            let f = step_failure(&text, false, false, now, &scrub);
            assert_eq!(
                f.resets_at.as_deref(),
                Some("2026-12-16T23:18:20Z"),
                "{text}"
            );
            // With no quota reset, the retry's delay.
            let text = json_quota(json!({}), compact);
            let f = step_failure(&text, false, false, now, &scrub);
            assert_eq!(
                f.resets_at.as_deref(),
                Some("2026-12-16T22:19:02Z"),
                "{text}"
            );
            assert_eq!(
                f.text,
                format!("{QUOTA}; it resets at 2026-12-16T22:19:02Z")
            );
        }
        // A model at capacity is the provider's, not the login's: a retry hint beside it, in either form, names no quota
        // reset, so it stays a capacity failure and never holds the shared login.
        for hint in [
            "Details: [map[@type:type.googleapis.com/google.rpc.RetryInfo retryDelay:42s]]",
            r#"{"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "42s"}]}}"#,
            r#"{"error":{"details":[{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"42s"}]}}"#,
        ] {
            let text = format!(
                "Error 429, Message: Selected model is at capacity., Status: RESOURCE_EXHAUSTED\n{hint}"
            );
            let f = step_failure(&text, false, false, now, &scrub);
            assert_eq!(f.code, Some("api_error_529"), "{text}");
            assert!(f.capacity, "{text}");
            assert!(f.resets_at.is_none(), "{text}");
        }
    }

    #[tokio::test]
    async fn a_quota_body_after_agy_exits_keeps_its_reset() {
        // agy exits after printing its anchored 429 line and the HTTP JSON body below it: the reset is in the body.
        let rig = Rig::new();
        let stamp = crate::util::iso(&json!((crate::util::epoch_s() + 7200.0).floor()))
            .as_str()
            .unwrap()
            .replace("+00:00", "Z");
        let body = serde_json::to_string_pretty(&json!({"error": {
            "code": 429,
            "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                         "metadata": {"quotaResetDelay": "3600s", "quotaResetTimeStamp": stamp},
                         "reason": "QUOTA_EXHAUSTED"}],
            "message": "Quota exhausted for test model.",
            "status": "RESOURCE_EXHAUSTED",
        }}))
        .unwrap();
        let closed = rig.dir.join("closed-json.jsonl");
        std::fs::write(&closed, "").unwrap();
        std::fs::write(
            rig.dir.join("closed-json.stderr"),
            format!(
                "Error: RESOURCE_EXHAUSTED (code 429): Quota exhausted for test model.\n{body}\n"
            ),
        )
        .unwrap();
        let s = rig.settings(&[("FIXTURE", closed.display().to_string())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        host.stop().await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["code"], "api_error_429", "{failed}");
        assert_eq!(failed["resets_at"], json!(stamp), "{failed}");
    }

    #[tokio::test]
    async fn antigravity_429_quota_and_auth_refusals_emit_structured_failure_codes() {
        use crate::hosts::failure;
        let rig = Rig::new();
        let now = 1_797_459_500.0; // 2026-12-16T22:18:20Z
        let scrub = crate::redact::Redactor::new(&[]);

        // 1. Live Antigravity 1.5 quota exhaustion ("HTTP 429 RESOURCE_EXHAUSTED: Individual quota reached...").
        let quota_429 = "RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 78h4m15s.";
        let f = step_failure(quota_429, false, false, now, &scrub);
        assert_eq!(f.class, Some(failure::USAGE_LIMIT));
        assert_eq!(f.code, Some("api_error_429"));
        assert_eq!(f.retryable, Some(true));
        assert!(!f.capacity);
        assert!(f.resets_at.is_some());

        // 2. End-to-end host turn_failed event carries class/code/resets_at/capacity so login_holds holds & rotates the pool.
        let s = rig.settings(&[("STEP", "17".into()), ("STEP_TEXT", quota_429.into())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        host.stop().await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["limit"], true, "{failed}");
        assert_eq!(failed["class"], "usage_limit", "{failed}");
        assert_eq!(failed["code"], "api_error_429", "{failed}");
        assert_eq!(failed["capacity"], false, "{failed}");
        assert_eq!(failed["retryable"], true, "{failed}");
        assert!(failed["resets_at"].as_str().is_some(), "{failed}");

        // 3. Typed ACP refusal without a readable session log still emits structured api_error_429, while a refusal
        // whose session log names a specific non-quota error (503, 401, verification) lets that step win.
        let refusal = json!({"jsonrpc": "2.0", "id": "@ID@", "result": {"stopReason": "refusal"}});
        let (host, _, events) = played(&rig, "structured-refusal", &[refusal], None).await;
        host.stop().await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["limit"], true, "{failed}");
        assert_eq!(failed["class"], "usage_limit", "{failed}");
        assert_eq!(failed["code"], "api_error_429", "{failed}");
        assert_eq!(failed["capacity"], false, "{failed}");

        let overload_503 = "Error 503, Message: The model is overloaded., Status: UNAVAILABLE";
        let f = step_failure(overload_503, false, true, now, &scrub);
        assert_eq!(f.class, None);
        assert_eq!(f.code, None);
        let unauth = "Error 401, Message: Request had invalid authentication credentials., Status: UNAUTHENTICATED";
        let f = step_failure(unauth, false, true, now, &scrub);
        assert_eq!(f.class, Some(failure::PERMISSION_ERROR));
        assert_eq!(f.code, Some("api_error_401"));

        // 4. Temporary capacity 429 with no reset uses api_error_529 (capacity=true), never api_error_429, so it
        // neither falsely parks a shared pool plan nor overrides drive.rs's capacity && acted continuation.
        let cap_429 =
            "Error 429, Message: Selected model is at capacity., Status: RESOURCE_EXHAUSTED";
        let f = step_failure(cap_429, false, false, now, &scrub);
        assert_eq!(f.class, Some(failure::USAGE_LIMIT));
        assert_eq!(f.code, Some("api_error_529"));
        assert!(f.capacity);
        assert!(f.resets_at.is_none());

        // 5. HTTP 401 UNAUTHENTICATED and ACP signed_out (-32000) emit structured permission_error codes (limit=false).
        let f = step_failure(unauth, false, false, now, &scrub);
        assert_eq!(f.class, Some(failure::PERMISSION_ERROR));
        assert_eq!(f.code, Some("api_error_401"));
        assert_eq!(f.retryable, Some(false));

        let rpc_signed_out = json!({"code": -32000, "message": "Authentication required"});
        let f = said_failure(&rpc_signed_out, &scrub, now);
        assert_eq!(f.class, Some(failure::PERMISSION_ERROR));
        assert_eq!(f.code, Some("authentication_failed"));
        assert_eq!(f.retryable, Some(false));

        // 6. ACP JSON-RPC 429 error emits api_error_429.
        let rpc_429 = json!({
            "code": -32603,
            "message": "RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 2h."
        });
        let f = said_failure(&rpc_429, &scrub, now);
        assert_eq!(f.class, Some(failure::USAGE_LIMIT));
        assert_eq!(f.code, Some("api_error_429"));
        assert!(!f.capacity);
        assert!(f.resets_at.is_some());

        // 7. fail_closed classifies agy's own anchored CLI error lines (401/429) while ignoring unanchored MCP lines.
        assert_eq!(
            cli_line_error(
                "Error: UNAUTHENTICATED (code 401): Request had invalid authentication credentials."
            )
            .map(|(c, _, n)| (c, n)),
            Some(("401".into(), "UNAUTHENTICATED".into()))
        );
        assert_eq!(
            cli_line_error("Error: RESOURCE_EXHAUSTED (code 429): Individual quota reached.")
                .map(|(c, _, n)| (c, n)),
            Some(("429".into(), "RESOURCE_EXHAUSTED".into()))
        );
        assert!(
            cli_line_error("mcp-server: RESOURCE_EXHAUSTED (code 429): upstream busy").is_none()
        );

        let closed_429 = rig.dir.join("closed-429.jsonl");
        std::fs::write(&closed_429, "").unwrap();
        std::fs::write(
            rig.dir.join("closed-429.stderr"),
            "Error: RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 2h.\n",
        )
        .unwrap();
        let s = rig.settings(&[("FIXTURE", closed_429.display().to_string())]);
        let (host, mut rx) = rig.host();
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hi", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        host.stop().await;
        let failed = events.iter().find(|e| e["kind"] == "turn_failed").unwrap();
        assert_eq!(failed["limit"], true, "{failed}");
        assert_eq!(failed["class"], "usage_limit", "{failed}");
        assert_eq!(failed["code"], "api_error_429", "{failed}");
        assert_eq!(failed["capacity"], false, "{failed}");

        // 8. Non-429/401 failures (503 overloaded, OAuth DNS network error, OAuth 503) emit NO shared failure code.
        let f = step_failure(overload_503, false, false, now, &scrub);
        assert_eq!(f.class, None);
        assert_eq!(f.code, None);

        for transient in [
            json!({
                "code": -32000,
                "message": "Post \"https://oauth2.googleapis.com/token\": dial tcp: lookup oauth2.googleapis.com: no such host"
            }),
            json!({
                "code": -32000,
                "message": "oauth2: cannot fetch token: 503 Service Unavailable"
            }),
        ] {
            assert!(!signed_out(&transient), "{transient}");
            let f = said_failure(&transient, &scrub, now);
            assert_eq!(f.class, None, "{transient}");
            assert_eq!(f.code, None, "{transient}");
        }
    }
}
