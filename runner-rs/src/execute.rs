//! One claimed turn (`Runner.execute` in the old Python runner): lanes, the subscription profile, environment and
//! credentials, the host, the drive loop (runner-rs/src/drive.rs), a fallback harness, and the result. Events
//! stream to the server as they arrive: a flusher posts the outbox paced by crate::upload_pace (first text and
//! control events at once, later deltas in a 50 ms to 1 s window that widens with load), where Python posts it on
//! a 1 s tick.

use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::sync::Notify;

use crate::client::ApiError;
use crate::drive::{Drive, GoalRun, Segment};
use crate::env::{Env, Vault};
use crate::goals;
use crate::hosts::{self, Host, HostError, Settings};
use crate::profiles::Unavailable;
use crate::redact::{self, Redactor};
use crate::runner::Runner;
use crate::util::{log, text_of, truthy};

mod after;
mod conversation;
mod history;
mod launch;
mod meter;
mod start;
mod stream;
mod turn;
mod voice;
use conversation::postable;
pub use conversation::{
    adopted_key, clear_epoch, first_turn_key, input_text, reply_parent, scrub_reply, session_key,
    stateless_chat,
};
pub(crate) use history::published_already;
use history::{git, git_env};
pub use history::{publish_history, pull_repo, push_repo};
pub use meter::billing_for;
use meter::served;
pub(crate) use meter::{count, Meter};
pub(crate) use start::{codex_starts, Starting};

/// A run with no max_run_minutes of its own may last a day (backend run_diagnostics MAX_RUN_MINUTES), as long as the Gateway
/// already holds a run to: long builds and reviews finish in one turn. A computer that goes quiet loses its lease in minutes.
const DEFAULT_RUN_MINUTES: f64 = 24.0 * 60.0;
const RENEW_INTERVAL: Duration = Duration::from_secs(10);
const VOICE_CONTEXT_TOKENS: i64 = 24_000;
const VOICE_INTERRUPT_WAIT: Duration = Duration::from_secs(2);
const CONTINUE_LOST: &str = "This turn continues one the model's capacity stopped after it acted, but its thread could not be resumed on this computer; a fresh thread could repeat what it did, so the run is held for review";
/// `Fail::kind` of a turn whose checkout ran out of time.
const CHECKOUT_TIMEOUT: &str = "CheckoutTimeout";
const OWN_INTERRUPT: &[&str] = &[
    "Lease expired",
    "Execution interrupted after stop",
    "Timeout:",
    "Runner stopped during execution",
    "Computer lost or heartbeat stopped",
];

fn run_clock() -> Instant {
    #[cfg(test)]
    if let Some(now) = tests::RUN_CLOCK.with(|clock| clock.borrow_mut().pop_front()) {
        return now;
    }
    Instant::now()
}

/// Why a turn stopped early: the Python exception's type name and text, kept for the diagnostic line.
#[derive(Debug)]
pub struct Fail {
    pub kind: &'static str,
    pub text: String,
    pub api: Option<ApiError>,
    /// The turn's subscription cannot run here (SubscriptionUnavailable).
    pub subscription: Option<Unavailable>,
}

impl Fail {
    pub(crate) fn runtime(text: impl Into<String>) -> Fail {
        Fail {
            kind: "RuntimeError",
            text: text.into(),
            api: None,
            subscription: None,
        }
    }

    /// Why a turn got no place to run. One whose checkout ran out of time goes back to the server unstarted; no other
    /// harness is asked to run it.
    fn placement(text: String) -> Fail {
        let kind = if text.starts_with(crate::sessions::CHECKOUT_TIMED_OUT) {
            CHECKOUT_TIMEOUT
        } else {
            "RuntimeError"
        };
        Fail {
            kind,
            ..Fail::runtime(text)
        }
    }

    pub(crate) fn unavailable(u: Unavailable) -> Fail {
        Fail {
            kind: "SubscriptionUnavailable",
            text: u.problem.clone(),
            api: None,
            subscription: Some(u),
        }
    }
}

impl From<ApiError> for Fail {
    fn from(e: ApiError) -> Fail {
        Fail {
            kind: "APIError",
            text: e.detail.clone(),
            api: Some(e),
            subscription: None,
        }
    }
}

impl From<HostError> for Fail {
    fn from(e: HostError) -> Fail {
        Fail {
            kind: "HostError",
            text: e.to_string(),
            api: None,
            subscription: None,
        }
    }
}

impl From<String> for Fail {
    fn from(text: String) -> Fail {
        Fail {
            kind: "OperationalError",
            text,
            api: None,
            subscription: None,
        }
    }
}

fn uses_turn_user(
    harness: &crate::harness_tools::Capabilities,
    gateway: bool,
    pool_available: bool,
    separation: crate::gateway_relay::Separation,
) -> bool {
    (harness.isolated_user && pool_available)
        || (gateway && separation == crate::gateway_relay::Separation::Isolated)
}

/// The secret scrub of what a turn changed, on the blocking pool: it runs git and reads every changed file, which
/// on a busy computer takes long enough to stall every turn sharing the two async workers.
pub(crate) async fn scrub_changes(
    r: &Arc<Redactor>,
    root: &Path,
    since: &str,
) -> crate::redact::Tree {
    let (r, root, since) = (r.clone(), root.to_path_buf(), since.to_string());
    crate::util::off_worker(move || r.scrub_tree(&root, &since)).await
}

/// Kept with a checkout's marks while its commits cannot be looked through.
pub(crate) const UNREAD: &str = "unread";

/// Look through what turn `run` committed in the other checkouts it was given too, and drop its marks (`redact::mark`).
/// `marked` is every checkout and the commit the turn started from, its own first, which `looked` says was read. What
/// that one still has that nobody has checked, by names that stay the same from turn to turn, and `UNREAD` with the
/// commit it is on when it could not be read.
pub(crate) async fn commits_checked(
    r: &Arc<Redactor>,
    run: &str,
    granted: &std::collections::BTreeSet<String>,
    marked: Vec<(std::path::PathBuf, String)>,
    looked: bool,
) -> Vec<(String, String)> {
    let (r, run, granted) = (r.clone(), run.to_string(), granted.clone());
    crate::util::off_worker(move || {
        let mut left = vec![];
        for (n, (root, since)) in marked.iter().enumerate() {
            let looked = if n == 0 {
                looked
            } else {
                r.look(root, since).1
            };
            let marks = if looked {
                redact::checked(root, &run, &granted)
            } else {
                redact::unchecked(root, "HEAD", &[])
            };
            let unread = (!looked).then(|| (UNREAD.to_string(), redact::head(root)));
            let marks = marks.into_iter().map(|mark| (mark, String::new()));
            left.push(unread.into_iter().chain(marks).collect());
        }
        left.into_iter().next().unwrap_or_default()
    })
    .await
}

/// The provider thread a turn resumes next, saved as its model ends, on the blocking pool: two turns ending while
/// the database is busy must not take both async workers from every other turn's events and result.
pub(crate) async fn keep_session(
    state: &crate::state::State,
    bot: &str,
    conversation: &str,
    runtime: &str,
    thread: &str,
) -> Result<(), String> {
    let (bot, conversation, runtime, thread) = (
        bot.to_string(),
        conversation.to_string(),
        runtime.to_string(),
        thread.to_string(),
    );
    state
        .off(move |s| s.save_session(&bot, &conversation, &runtime, &thread))
        .await
}

/// A thread the next turn must not resume, dropped on the blocking pool like `keep_session`.
async fn drop_session(
    state: &crate::state::State,
    bot: &str,
    conversation: &str,
    runtime: &str,
    thread: &str,
) -> Result<(), String> {
    let (bot, conversation, runtime, thread) = (
        bot.to_string(),
        conversation.to_string(),
        runtime.to_string(),
        thread.to_string(),
    );
    state
        .off(move |s| s.forget_session(&bot, &conversation, &runtime, &thread))
        .await
}

/// A new provider thread on a host that says when its session is up (Host::confirms_threads), kept only then:
/// saved for the conversation, the thread it replaces forgotten, and Tico told. Until then the old thread stays this
/// conversation's here and on the task, so a session that never comes up costs nothing but the turn.
pub struct Fresh {
    pub bot: String,
    pub conversation: String,
    pub runtime: String,
    pub aid: String,
    /// The saved thread this new session replaces (one that could not be resumed or compacted), forgotten once the
    /// new one is confirmed.
    pub left: Option<String>,
    /// The thread the turn's `started` named: the one the task had, when this server takes a later update
    /// (`thread_updates`), else the new one as before.
    pub told: String,
    /// The session the host confirmed.
    pub confirmed: Mutex<Option<String>>,
    /// A confirmed fallback is kept under its job and handed to the server before completion.
    pub source: Option<crate::source_resume::Saved>,
}

/// The prompt of a new session that replaces a saved one (`attempt` marked `_replaced`), told since `after`: the
/// whole prompt as a fresh thread gets it, and the new-session note.
pub(crate) fn replacement_prompt(
    attempt: &Value,
    names: &crate::prompt::Names,
    after: Option<&str>,
    bot: &str,
    key: &str,
    replay: &str,
) -> String {
    let text = crate::prompt::replayed(attempt, names, after, false, replay);
    let checkpoint = truthy(Some(&attempt["task"]["checkpoint"]));
    let stateless = crate::continuity::stateless(&attempt["config"]);
    let mut notes = String::new();
    if let Some(note) = crate::continuity::Session::new(crate::continuity::NOT_FOUND, None)
        .prompt_note(checkpoint, stateless)
    {
        notes = format!("{notes}\n\n{note}");
    }
    if let Some(line) = crate::afterwatch::still_running(bot, key) {
        notes = format!("{notes}\n\n{line}");
    }
    crate::prompt::before_header(attempt, &text, &notes)
}

/// How long a saved thread's compaction may take before the turn gives it up for a new session.
fn compact_timeout() -> Duration {
    #[cfg(test)]
    return Duration::from_secs(10);
    #[cfg(not(test))]
    Duration::from_secs(600)
}

/// Whether the server takes `session` (`run_session`) or `notes` (`run_notes`) in a turn's result; an older one refuses
/// the field.
fn serves_session(name: &str) -> bool {
    #[cfg(test)]
    if let Some(on) = tests::RUN_SESSION.with(|on| on.get()) {
        return on && matches!(name, "run_session" | "run_notes");
    }
    crate::follow::feature(name)
}

/// Whether the server takes `continues` and hands out `continue_thread` (backend/execution.py capacity_continuation).
fn capacity_continue() -> bool {
    #[cfg(test)]
    if let Some(on) = tests::CAPACITY_CONTINUE.with(|on| on.get()) {
        return on;
    }
    crate::follow::feature("capacity_continue")
}

fn source_continue() -> bool {
    #[cfg(test)]
    if let Some(on) = tests::SOURCE_CONTINUE.with(|on| on.get()) {
        return on;
    }
    crate::follow::feature("source_continue")
}

/// Whether the server takes a turn's confirmed thread after its start (`attempt_thread`: POST attempts/{aid}/thread;
/// an older one has no such route).
fn thread_updates() -> bool {
    #[cfg(test)]
    if let Some(on) = tests::THREAD_UPDATES.with(|on| on.get()) {
        return on;
    }
    crate::follow::feature("attempt_thread")
}

impl Runner {
    /// The host said the new thread's session is up (`thread_confirmed`): keep it, let the thread it replaces go,
    /// and tell Tico when its `started` named another. Once per turn; a later confirmation changes nothing.
    pub(crate) async fn confirm_thread(&self, fresh: &Fresh, session: &str) -> Result<(), Fail> {
        if fresh.confirmed.lock().unwrap().is_some() {
            return Ok(());
        }
        keep_session(
            &self.state,
            &fresh.bot,
            &fresh.conversation,
            &fresh.runtime,
            session,
        )
        .await?;
        if let Some(old) = fresh.left.as_deref().filter(|old| *old != session) {
            drop_session(
                &self.state,
                &fresh.bot,
                &fresh.conversation,
                &fresh.runtime,
                old,
            )
            .await?;
        }
        if let Some(source) = &fresh.source {
            let mut source = source.clone();
            source.thread_id = session.to_string();
            let aid = &fresh.aid;
            self.client
                .post(
                    &format!("attempts/{aid}/thread"),
                    &json!({"thread_id": session, "source_continuation": source}),
                    Some(&format!("source-thread:{aid}:{}", fresh.runtime)),
                )
                .await?;
            *fresh.confirmed.lock().unwrap() = Some(session.to_string());
            return Ok(());
        }
        *fresh.confirmed.lock().unwrap() = Some(session.to_string());
        if session != fresh.told && thread_updates() {
            let aid = &fresh.aid;
            // Not fatal: the next turn resumes this thread, and its `started` names it.
            if let Err(e) = self
                .client
                .post(
                    &format!("attempts/{aid}/thread"),
                    &json!({"thread_id": session}),
                    Some(&format!("thread:{aid}")),
                )
                .await
            {
                log(&format!(
                    "Tico runner: {}: could not tell Tico the new session of run {aid}: {e}",
                    fresh.bot
                ));
            }
        }
        Ok(())
    }
}

/// The per-turn signals the renewer, the drive loop and the flusher share.
pub(crate) struct Flags {
    pub(crate) lost: AtomicBool,
    pub(crate) stopped: AtomicBool,
    /// `lost` or `stopped`: a wait for a lane, a checkout or a worktree ends here (sessions.rs).
    pub(crate) ended: AtomicBool,
    /// Why the hub stopped the turn when it said (a quarantine, Dev 573); a person's Stop gives none.
    pub(crate) stop_reason: Mutex<Option<String>>,
    /// Set by `memory_watchdog` when killing a runaway turn at its memory limit or under emergency host pressure.
    pub(crate) memory_limit: Mutex<Option<String>>,
    pub(crate) done: AtomicBool,
    /// A harness allocated for this turn must not park on the memory it just allocated.
    pub(crate) harness_allocated: Arc<AtomicBool>,
    /// After the hub accepts /started, fallback admission checks only local memory.
    pub(crate) start_acknowledged: AtomicBool,
    /// When the hub granted this turn the start place it still holds (at its claim, `start_reserved`, or a start-place
    /// answer); None once it is given back or refused. A place kept this way is not asked for again (`keep_start_place`).
    pub(crate) granted: Mutex<Option<Instant>>,
    pub(crate) done_notify: Notify,
    pub(crate) deadline: Mutex<Instant>,
    /// A tool ran in this turn, on the primary or a hop (set by the drive as it sees one): kept outside the drive's
    /// own result, so a drive that fails after it still keeps the turn from any fallback.
    pub(crate) tool_ran: AtomicBool,
}

impl Flags {
    pub(crate) fn new(deadline: Instant) -> Self {
        Self {
            lost: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
            ended: AtomicBool::new(false),
            stop_reason: Mutex::new(None),
            memory_limit: Mutex::new(None),
            done: AtomicBool::new(false),
            harness_allocated: Arc::new(AtomicBool::new(false)),
            start_acknowledged: AtomicBool::new(false),
            granted: Mutex::new(None),
            done_notify: Notify::new(),
            deadline: Mutex::new(deadline),
            tool_ran: AtomicBool::new(false),
        }
    }

    pub(crate) fn stop(&self) {
        self.stopped.store(true, Ordering::SeqCst);
        self.ended.store(true, Ordering::SeqCst);
    }

    pub(crate) fn kill_for_memory(&self, reason: String) {
        *self.memory_limit.lock().unwrap_or_else(|p| p.into_inner()) = Some(reason);
        self.stop();
    }

    pub(crate) fn lose(&self) {
        self.lost.store(true, Ordering::SeqCst);
        self.ended.store(true, Ordering::SeqCst);
    }
}

/// A turn's lease renewals and uploads. Dropping it ends them, at the turn's end or as a panic unwinds the turn: a lease
/// renewed after that would hold its work from every computer. A second panic during an unwind ends the runner, so
/// nothing here may panic.
struct Beside {
    flags: Arc<Flags>,
    tasks: [tokio::task::JoinHandle<()>; 2],
}

impl Drop for Beside {
    fn drop(&mut self) {
        self.flags.done.store(true, Ordering::SeqCst);
        self.flags.done_notify.notify_waiters();
        for task in &self.tasks {
            task.abort();
        }
    }
}

pub(crate) struct Drove {
    pub(crate) outcome: String,
    pub(crate) reply: String,
    pub(crate) tokens: Value,
    pub(crate) limited: bool,
    /// The model produced a message or tool call, so a saved fallback must retain its own work.
    pub(crate) acted: bool,
    /// A tool ran in the turn: what it did outside this computer may not be done again, so no fallback takes the turn.
    /// Not `acted`: a quota notice is a message (Claude's), and a turn stopped by one still falls back.
    pub(crate) tool_ran: bool,
    /// The limit was the provider's temporary model capacity (hosts::is_capacity), not the login's quota.
    pub(crate) capacity: bool,
    /// The model was at capacity after the turn acted: no fallback or fresh thread may take it, but its own thread can
    /// continue it in a later turn (backend/execution.py capacity_continuation).
    pub(crate) continues: bool,
    pub(crate) retryable: bool,
    /// When the limit that failed the turn lifts, from the harness's own failure (a gateway's "reset after"); None
    /// leaves it to the login's remembered windows (profiles::limit_reset).
    pub(crate) resets_at: Option<String>,
    /// The typed failure that ended the turn (hosts::failure): `kind`, `code`, `retryable`, `capacity` for the server's
    /// holds and retries; None when the harness classified nothing.
    pub(crate) failure: Option<Value>,
    /// The turn running when the drive ended (a goal's continuation, a carried input's turn).
    pub(crate) turn: String,
    /// The turn gave its place up and its job goes back in the queue to continue.
    pub(crate) yielded: bool,
}

impl Drove {
    fn interrupted() -> Drove {
        Drove {
            outcome: "interrupted".into(),
            reply: String::new(),
            tokens: json!({}),
            limited: false,
            acted: false,
            tool_ran: false,
            capacity: false,
            continues: false,
            retryable: false,
            resets_at: None,
            failure: None,
            turn: String::new(),
            yielded: false,
        }
    }

    /// How a held login's turn ends when its fallback never acknowledged it: nothing ran. A start the server refused
    /// (`refused`: `started` kept answering start_wait, or start-place said stop) stays interrupted, which the server
    /// settles as skipped (backend/execution.py held_before_start). Any other failure ends like a turn with no fallback
    /// ready: failed on the limit, so the bot waits out the hold. Returns the limit error to record, if any.
    fn unacked_fallback(self, refused: bool, why: String) -> (Drove, Option<String>) {
        if refused {
            let ended = Drove {
                outcome: "interrupted".into(),
                limited: false,
                ..self
            };
            return (ended, None);
        }
        let ended = Drove {
            outcome: "failed".into(),
            reply: why.clone(),
            limited: true,
            ..self
        };
        (ended, Some(why))
    }
}

/// Whether a turn may still go to a fallback once it has run: never after a tool ran (in its result, or seen by the
/// drive before the drive failed: `Flags::tool_ran`), nor after a failure once its turn had started
/// (`failed_after_start`), when what the harness did is not known.
fn tools_settled(drove: &Drove, flags: &Flags, failed_after_start: bool) -> bool {
    !drove.tool_ran && !flags.tool_ran.load(Ordering::SeqCst) && !failed_after_start
}

/// Whether a turn's start failed because the server will not start it, or it was stopped, before it started: the
/// texts of START_REFUSED, `unstopped` and start-place's stop.
fn start_refusal(e: &Fail) -> bool {
    e.text.starts_with("Execution interrupted after stop")
}

/// Err when the turn was stopped before it acknowledged its start (a person's Stop, or its task done or closed while it
/// waited for its login): it ends unstarted, so its job ends with nothing run, not as an uncertain turn the drive stops.
/// Mask `secrets` in all the turn leaves from now on (a sign-in file found in place or refreshed mid-turn).
fn mask(aid: &str, redactor: &mut Option<Arc<Redactor>>, vault: &mut Vault, secrets: Vec<String>) {
    if secrets.is_empty() {
        return;
    }
    let r = redactor.get_or_insert_with(|| {
        let r = Arc::new(Redactor::new(&[]));
        redact::register(aid, r.clone());
        r
    });
    r.runs_on(vault.subscriptions.iter().map(|d| &d.id));
    r.add(&secrets);
    vault.values.extend(secrets);
}

fn unstopped(flags: &Flags) -> Result<(), Fail> {
    if flags.stopped.load(Ordering::SeqCst) {
        return Err(Fail::runtime(
            "Execution interrupted after stop before the turn started",
        ));
    }
    Ok(())
}

impl Runner {
    fn diagnose(&self, aid: &str, text: &str) {
        let _ = self.state.append(aid, "diagnostic", &json!({"text": text}));
    }

    /// A Codex plan's sign-in refused before its turn began (`hosts::failure::codex_routing_refused`): its code holds
    /// the login on the server (backend/login_holds.py shared_failure), as a 401 that ends a turn does.
    fn sign_in_refused(&self, aid: &str, drove: &mut Drove) {
        let why = format!(
            "{} (authentication_error)",
            hosts::failure::CODEX_ROUTING_REFUSED
        );
        let said = json!({"error": why, "limit": false, "code": "api_error_401"});
        let _ = self.state.append(aid, "error", &said);
        drove.outcome = "failed".into();
        drove.reply = why;
        drove.retryable = false;
        drove.failure = Some(
            json!({"kind": hosts::failure::PERMISSION_ERROR, "code": "api_error_401",
                                    "retryable": null, "capacity": false}),
        );
    }

    async fn stop_host(&self, host: &Host, aid: &str) {
        let reports = match host {
            Host::Codex(codex) => codex.finish_turn().await,
            Host::Pi(pi) => {
                pi.stop().await;
                pi.take_reports()
            }
            _ => {
                host.stop().await;
                vec![]
            }
        };
        self.leftovers(aid, reports).await;
    }

    /// Keeps what a harness says of the commands it left running with the run (crate::turn_sweep).
    async fn leftovers(&self, aid: &str, reports: Vec<Value>) {
        for report in reports {
            let _ = self.state.append_off(aid, "diagnostic", report).await;
        }
    }

    fn run_deadline(
        &self,
        aid: &str,
        config: &Value,
        relay: Option<&crate::gateway_relay::Relay>,
    ) -> Result<(Instant, String), Fail> {
        let minutes = config["max_run_minutes"]
            .as_f64()
            .or_else(|| text_of(&config["max_run_minutes"]).parse().ok())
            .unwrap_or(DEFAULT_RUN_MINUTES);
        let requested = run_clock() + Duration::from_secs_f64(60.0 * minutes);
        let limit = relay.map_or(requested, |r| r.limit(requested));
        // The Gateway's hold is a minute or two under the default day: that is the same limit, not a clamp to report.
        let clamped = limit < requested && minutes > DEFAULT_RUN_MINUTES;
        let name = if clamped {
            "Agent Tools credential lifetime (24 hours)".into()
        } else {
            format!("max_run_minutes ({minutes} minutes)")
        };
        if clamped {
            self.diagnose(aid, "Tico Agent Tools limits this attempt to just under 24 hours from when it received its key, including any fallback, so the key remains valid after rotation.");
        }
        if limit <= run_clock() {
            let _ = self.state.append(
                aid,
                "diagnostic",
                &json!({"end_reason": format!("Timeout: {name}")}),
            );
            return Err(Fail::runtime("Tico models run time limit reached; start a new attempt to continue with its current key"));
        }
        Ok((limit, name))
    }

    /// publish_history with the turn's token, logged when it changes (service.py publish).
    pub(crate) async fn publish(
        &self,
        bot: &str,
        path: &Path,
        env: &Env,
    ) -> (&'static str, String) {
        let repository = env
            .get(crate::gitcred::REPOSITORY_KEY)
            .cloned()
            .unwrap_or_default();
        if repository.is_empty() {
            return ("skipped", String::new());
        }
        let (state, detail) = {
            let _one = self.push_lock.lock().await; // one push at a time on this computer
            publish_history(path, &repository, env).await
        };
        self.published(bot, &repository, (state, detail))
    }

    pub(crate) async fn recover_burst_checkout(&self, attempt: &Value, repository: &str) -> bool {
        let bot = text_of(&attempt["bot"]);
        let path = crate::sessions::local_path(&self.config, &bot, &attempt["config"]);
        if crate::repo_safety::outside_installation(&path).is_err() {
            return false;
        }
        let mut env = crate::env::process_environment();
        if let Ok(granted) = self
            .tokens
            .get(
                &self.client,
                json!({"bot": bot, "repository": repository, "purpose": "git"}),
            )
            .await
        {
            let token = crate::gitcred::select_token(&granted, Some(repository));
            if !token.is_empty() {
                env.extend(crate::repositories::token_env(&token));
            }
        }
        // A restart loses the turn's redactor. Hold local commits for review unless they are already on GitHub.
        self.publish_burst_checkout(&path, repository, &env, false)
            .await
    }

    async fn publish_burst_checkout(
        &self,
        path: &Path,
        repository: &str,
        env: &Env,
        allow_push: bool,
    ) -> bool {
        let env = git_env(env);
        if !crate::readiness::burst_checkout_matches(path, repository).await
            || !matches!(git(path, &env, &["status", "--porcelain"], 15).await, Some((true, out, _)) if out.trim().is_empty())
        {
            return false;
        }
        // Base refreshes the repository's default branch. A local or alternate upstream cannot hand it work.
        let branch = git(
            path,
            &env,
            &["symbolic-ref", "refs/remotes/origin/HEAD"],
            15,
        )
        .await;
        let upstream = git(
            path,
            &env,
            &["rev-parse", "--symbolic-full-name", "@{u}"],
            15,
        )
        .await;
        if !matches!((branch, upstream), (Some((true, branch, _)), Some((true, upstream, _))) if branch == upstream)
            || (allow_push && !self.push_checkout(path, &env).await)
            || !matches!(
                git(path, &env, &["fetch", "origin", "HEAD"], 30).await,
                Some((true, _, _))
            )
        {
            return false;
        }
        matches!(
            git(
                path,
                &env,
                &["merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"],
                15
            )
            .await,
            Some((true, _, _))
        )
    }

    /// Initial history publication shares the computer's push queue, but a queued turn holds no start place.
    async fn publish_before_start(
        &self,
        attempt: &Value,
        flags: &Flags,
        bot: &str,
        path: &Path,
        env: &Env,
    ) -> Result<(&'static str, String), Fail> {
        let repository = env
            .get(crate::gitcred::REPOSITORY_KEY)
            .cloned()
            .unwrap_or_default();
        if repository.is_empty() {
            return Ok(("skipped", String::new()));
        }
        // Most turns: the history is on GitHub already, and nothing waits for the computer's push lock to say so.
        if published_already(path, env).await {
            return Ok(self.published(bot, &repository, ("current", String::new())));
        }
        // A push cannot be taken back: the hub is asked first, never a place kept since the claim (keep_start_place).
        // Boxed: keeps the turn's future no larger for a rare ask.
        Box::pin(self.wait_start_place(attempt, flags)).await?;
        let result = self
            .pre_start_lock(attempt, flags, async {
                let _one = self
                    .during_drain(&text_of(&attempt["id"]), async {
                        Ok(self.push_lock.lock().await)
                    })
                    .await?;
                Ok(publish_history(path, &repository, env).await)
            })
            .await?;
        Ok(self.published(bot, &repository, result))
    }

    fn published(
        &self,
        bot: &str,
        repository: &str,
        (state, detail): (&'static str, String),
    ) -> (&'static str, String) {
        let note = if state == "failed" {
            format!("{repository}: {detail}")
        } else {
            String::new()
        };
        let mut notes = self.publish_notes.lock().unwrap();
        if state == "published" {
            log(&format!(
                "Tico runner: {bot}: published its history to {repository}"
            ));
        } else if state == "failed" && notes.get(bot) != Some(&note) {
            log(&format!("Tico runner: {bot}: could not publish its history to {repository} ({detail}); it stays on this computer"));
        }
        if state == "failed" {
            notes.insert(bot.to_string(), note);
        } else if state == "published" || state == "current" {
            notes.remove(bot);
        }
        (state, detail)
    }

    /// The pushes this turn made from its task's worktrees on this computer: those the claim named, and any the
    /// turn added (`tico task worktree add`), which this computer's worktree list names by now.
    async fn task_pushes(&self, attempt: &Value, bot: &str, since: i64) -> Vec<Value> {
        let task = text_of(&attempt["task"]["id"]);
        if task.is_empty() {
            return vec![];
        }
        let mut links: Vec<Value> = attempt["worktrees"].as_array().cloned().unwrap_or_default();
        if let Ok(listed) = self.client.get("runners/me/worktrees").await {
            let owner = format!("bot:{bot}");
            links.extend(
                listed["worktrees"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(|r| text_of(&r["task_id"]) == task && text_of(&r["owner"]) == owner)
                    .cloned(),
            );
        }
        crate::worktrees::pushes(
            &self.config.projects_dir(),
            &links,
            since,
            &crate::env::process_environment(),
        )
        .await
    }

    /// Cancel queue waits and model driving. Preparation's git mutations finish with their lane held, so a
    /// handback cannot kill git while it owns an index lock. The start boundary still rejects a drained claim.
    pub(crate) async fn during_drain<F, T>(&self, aid: &str, work: F) -> Result<T, Fail>
    where
        F: std::future::Future<Output = Result<T, Fail>>,
    {
        tokio::select! {
            biased;
            line = self.drain.wait(aid) => Err(self.drain_failure(aid, line)),
            result = work => result,
        }
    }

    fn check_drain(&self, aid: &str) -> Result<(), Fail> {
        match self.drain.due(aid, Instant::now()) {
            Some(line) => Err(self.drain_failure(aid, line)),
            None => Ok(()),
        }
    }

    fn drain_failure(&self, aid: &str, line: &'static str) -> Fail {
        let mut payload = json!({"yielded": line});
        if line == crate::drain::WAITING {
            payload["planned_drain"] = json!(true);
        }
        let _ = self.state.append(aid, "status", &payload);
        Fail::runtime(line)
    }

    /// Resumes the thread this computer saved. A host that refuses is asked once more after a short pause; one that
    /// says the thread is not on this computer is not (Err: whether it is missing, and the host's words).
    async fn resume_saved(
        &self,
        h: &Host,
        thread: &str,
        settings: &Settings,
        turn: &Value,
        flags: &Flags,
        asks_first: bool,
    ) -> Result<String, (bool, String)> {
        let mut last = String::new();
        for attempt in 0..2 {
            // Claude resumes a thread with no process, and Codex's asked as it started or was kept: the place is too.
            let placed = if !asks_first && attempt == 0 {
                self.during_drain(&text_of(&turn["id"]), self.keep_start_place(turn, flags))
                    .await
            } else {
                self.during_drain(&text_of(&turn["id"]), self.wait_start_place(turn, flags))
                    .await
            };
            placed.map_err(|e| (false, e.text))?;
            match h.resume_thread(thread, settings).await {
                Ok(t) => return Ok(t),
                Err(e) => {
                    last = e.to_string();
                    if crate::continuity::missing(&last) {
                        return Err((true, last));
                    }
                }
            }
            if attempt == 0 {
                tokio::time::sleep(crate::continuity::retry_pause()).await;
                // A host that exited on the refusal is started again for the second ask.
                if !h.alive() {
                    if let Err(e) = h.start().await {
                        return Err((false, format!("{last}; {e}")));
                    }
                }
            }
        }
        Err((false, last))
    }

    /// Compacts the resumed thread before the turn runs on it (`compact_first`), and waits for the harness to say
    /// it is done. Err with why not: a harness that cannot compact, or a compaction that failed or never ended.
    #[allow(clippy::too_many_arguments)]
    async fn compact_saved(
        &self,
        aid: &str,
        h: &Host,
        thread: &str,
        effort: Option<&str>,
        runtime: &str,
        rx: &mut tokio::sync::mpsc::UnboundedReceiver<Value>,
        mut meter: Option<&mut Meter>,
    ) -> Result<(), String> {
        if !crate::harness_tools::caps(runtime).compaction || !h.can_compact() {
            return Err("this harness cannot compact a session".into());
        }
        let _ = self.state.append_off(aid, "diagnostic", json!({"text": "Compacting the saved session before this turn (the last turn ran out of room)."})).await;
        h.compact(thread, effort).await.map_err(|e| e.to_string())?;
        let end = Instant::now() + compact_timeout();
        loop {
            let left = end.saturating_duration_since(Instant::now());
            let Ok(Some(ev)) = tokio::time::timeout(left, rx.recv()).await else {
                return Err("compaction did not finish in time".into());
            };
            if text_of(&ev["thread_id"]) != thread {
                continue;
            }
            match text_of(&ev["kind"]).as_str() {
                "tokens" => {
                    // The compaction's requests are the attempt's too (drive.rs model_requests).
                    if let Some(requests) = crate::drive::model_requests(&ev) {
                        crate::flight::add(aid, "model_calls", requests as u64);
                    }
                    if let Some(m) = meter.as_deref_mut() {
                        m.add(&ev);
                    }
                }
                "turn_completed" if ev["status"] == "interrupted" => {
                    return Err("compaction was interrupted".into())
                }
                "turn_completed" => return Ok(()),
                "turn_failed" => return Err(crate::continuity::trim(&text_of(&ev["error"]))),
                _ => {}
            }
        }
    }

    /// The run's diagnostic for a session that is new for a reason worth saying, in its record and the runner's log.
    fn note_session(&self, aid: &str, bot: &str, session: Option<&crate::continuity::Session>) {
        if let Some((s, line)) = session.and_then(|s| s.diagnostic().map(|l| (s, l))) {
            log(&format!("Tico runner: {bot}: {line}"));
            let _ = self.state.append(
                aid,
                "diagnostic",
                &json!({"text": line, "session": s.report()}),
            );
        }
    }

    /// The turn's first call: a goal control, a harness command, a task goal with the task's prompt, or the prompt.
    #[allow(clippy::too_many_arguments)]
    async fn start_turn(
        &self,
        aid: &str,
        bot: &str,
        h: &Host,
        th: &str,
        prompt: &str,
        effort: Option<&str>,
        refs: &Value,
        attempt: &Value,
        goal: &mut GoalRun,
        own: &hosts::Events,
    ) -> Result<String, Fail> {
        if truthy(refs.get("goal_action")) {
            let latest = self.client.get(&format!("attempts/{aid}/goal")).await?;
            let latest = &latest["goal"];
            if !latest.is_object()
                || latest["id"] != refs["goal_id"]
                || latest["updated_at"] != refs["goal_revision"]
            {
                // A control superseded after leasing settles without touching the native objective.
                goal.chat_goal = None;
                goal.controlled = true;
                let id = format!("goal-control-{aid}");
                let _ = own.send(hosts::event(
                    "turn_completed",
                    Some(th),
                    Some(&id),
                    json!({"status": "completed"}),
                ));
                return Ok(id);
            }
            let objective = goals::native_objective(&text_of(&refs["goal_objective"]));
            return Ok(h
                .start_goal(th, &text_of(&refs["goal_action"]), &objective, effort)
                .await?);
        }
        if truthy(refs.get("command")) {
            return Ok(h.start_command(th, prompt, effort).await?);
        }
        let task_goal = goal
            .chat_goal
            .clone()
            .filter(|_| goals::task_goal_pending(attempt, &self.state, th));
        if let Some(task_goal) = task_goal {
            // The task's goal goes into its session once, beside the task's own prompt; later turns on the task
            // continue it. A harness that cannot take both works it from the prompt line.
            match h
                .start_goal_turn(
                    th,
                    &goals::native_objective(&text_of(&task_goal["objective"])),
                    prompt,
                    effort,
                )
                .await
            {
                Ok(t) => {
                    goals::task_goal_set(&self.state, th, &task_goal);
                    return Ok(t);
                }
                // Codex's managed requirements refuse every start the same way: asking again without the goal
                // would only send the refused request twice.
                Err(e) if hosts::failure::codex_requirement(&e.to_string()).is_some() => {
                    return Err(e.into())
                }
                Err(e) => log(&format!(
                    "Tico runner: {bot}: task goal not set natively ({e}); the prompt carries it"
                )),
            }
        }
        Ok(h.start_turn(th, prompt, effort).await?)
    }

    /// The assigned subscription cannot run here: a failed, retryable result that names it, and a heartbeat now.
    fn settle_unavailable(
        &self,
        aid: &str,
        u: &crate::profiles::Unavailable,
        drove: &mut Drove,
        rejected: &mut Option<(String, String)>,
        out: &mut Option<Value>,
    ) {
        *drove = Drove {
            outcome: "failed".into(),
            reply: u.problem.clone(),
            tokens: json!({}),
            limited: false,
            acted: drove.acted,
            tool_ran: drove.tool_ran,
            capacity: false,
            continues: false,
            retryable: true,
            resets_at: None,
            failure: None,
            turn: drove.turn.clone(),
            yielded: false,
        };
        *rejected = None;
        let _ = self.state.append(
            aid,
            "diagnostic",
            &json!({"text": u.problem, "detail": {"runtime": u.runtime}}),
        );
        *out = Some(u.detail());
        self.events.ask(&["heartbeat"]);
    }

    /// The cause, not just its type, with granted values, the turn's token and URL credentials taken out.
    #[allow(clippy::too_many_arguments)]
    fn report_failure(
        &self,
        aid: &str,
        bot: &str,
        e: &Fail,
        redactor: Option<&Arc<Redactor>>,
        vault: &Vault,
        token: &str,
        what: &str,
    ) {
        let scrub = redactor.cloned().unwrap_or_else(|| {
            let mut values = vault.values.clone();
            values.push(token.to_string());
            Arc::new(Redactor::new(&values))
        });
        let masked = redact::scrub_credentials_with(&e.text, &[&*scrub]);
        let cause: String = masked.chars().take(300).collect();
        let detail = if cause.is_empty() {
            String::new()
        } else {
            format!(" ({cause})")
        };
        let said = json!({"runner_error": cause, "error_type": e.kind});
        let _ = self.state.append(aid, "diagnostic", &said);
        self.diagnose(
            aid,
            &format!("{}: {what}{detail}; inspect local runner", e.kind),
        );
        if !OWN_INTERRUPT.iter().any(|p| e.text.contains(p)) {
            crate::util::diagnostic(&format!(
                "Tico runner: {bot}: turn {aid} stopped: {}{}",
                e.kind,
                if cause.is_empty() {
                    String::new()
                } else {
                    format!(": {cause}")
                }
            ));
        }
    }
}

#[cfg(test)]
mod tests;
