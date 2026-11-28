//! One claimed turn (`Runner.execute` in the old Python runner): lanes, the subscription profile, environment and
//! credentials, the host, the drive loop (runner-rs/src/drive.rs), a fallback harness, and the result. Events
//! stream to the server as they arrive: a flusher posts the outbox paced by crate::upload_pace (first text and
//! control events at once, later deltas in a 50 ms to 1 s window that widens with load), where Python posts it on
//! a 1 s tick.

use std::collections::BTreeMap;
use std::future::Future;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use tokio::sync::Notify;

use crate::client::ApiError;
use crate::drive::{from_person, tries, Drive, GoalRun, Segment};
use crate::env::{Env, EnvContext, Vault};
use crate::goals;
use crate::hosts::{
    self,
    antigravity::AntigravityHost,
    claude::{ClaudeHost, ClaudeProcess, TurnUsage},
    codex::CodexHost,
    Host, HostError, Settings,
};
use crate::profiles::{Profile, Unavailable};
use crate::redact::{self, Redactor};
use crate::runner::{describe, Runner};
use crate::util::{log, mark, text_of, truthy};
use crate::wire::{decode, StartPlaceAnswer};

mod conversation;
mod history;
mod meter;
mod voice;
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
use voice::{voice_answer, voice_question};

/// A run with no max_run_minutes of its own may last a day (backend run_diagnostics MAX_RUN_MINUTES), as long as the Gateway
/// already holds a run to: long builds and reviews finish in one turn. A computer that goes quiet loses its lease in minutes.
const DEFAULT_RUN_MINUTES: f64 = 24.0 * 60.0;
const RENEW_INTERVAL: Duration = Duration::from_secs(10);
const VOICE_CONTEXT_TOKENS: i64 = 24_000;
const VOICE_INTERRUPT_WAIT: Duration = Duration::from_secs(2);
const CONTINUE_LOST: &str = "This turn continues one the model's capacity stopped after it acted, but its thread could not be resumed on this computer; a fresh thread could repeat what it did, so the run is held for review";
/// `started` answered `start_wait` this many times in a row: the server will not start this lease (a refused start
/// stays refused, backend/execution.py refuse_start), so the turn gives up and reports itself interrupted, which the
/// server settles as skipped. A fresh wake comes on a new lease.
const START_WAIT_TRIES: u32 = 5;
const START_REFUSED: &str =
    "Execution interrupted after stop: the server kept refusing this turn's start";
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
    /// Why the hub stopped the turn when it said (a quarantine, Dev 573); a person's Stop gives none.
    pub(crate) stop_reason: Mutex<Option<String>>,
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
    match redactor {
        Some(r) => r.add(&secrets),
        None => {
            let r = Arc::new(Redactor::new(&secrets));
            redact::register(aid, r.clone());
            *redactor = Some(r);
        }
    }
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

/// How long a granted start place is kept without asking the hub again (`keep_start_place`). The hub holds it for
/// start_reservation_seconds (180 s); a turn whose preparation took longer than this asks again, as before.
const KEEP_GRANT_FOR: Duration = Duration::from_secs(30);

/// Whether the turn holds a start place the hub granted it less than KEEP_GRANT_FOR ago and has not given back.
fn grant_kept(flags: &Flags) -> bool {
    flags
        .granted
        .lock()
        .unwrap()
        .is_some_and(|at| at.elapsed() < KEEP_GRANT_FOR)
}

/// The place is given back, refused or lost: the next ask goes to the hub.
fn grant_gone(flags: &Flags) {
    *flags.granted.lock().unwrap() = None;
}

/// A host that allocates nothing before the turn's `started` (Claude: no process until `start_turn` spawns it), so an
/// ask before `started` learns nothing that `started`'s own admission (backend start_places.reserve) does not.
fn allocates_at_spawn(runtime: &str) -> bool {
    runtime == "claude"
}

/// Whether a turn takes the cold sign-in path (one at a time on this computer, `claude_cold_start`): its runtime renews
/// a stale login on its first call, and the login it reads (the profile's, else the computer's own) is stale. A turn
/// that a company plan signs in (`plan_signs_in`: a setup-token in its environment, or a full login whose token the
/// plan's refresher keeps fresh in the turn's own config home) reads neither, so it never waits.
fn cold_sign_in(
    runtime: &str,
    profile: Option<&crate::profiles::Profile>,
    plan_signs_in: bool,
) -> bool {
    !plan_signs_in
        && crate::harness_tools::caps(runtime).serial_cold_start
        && crate::hosts::token_cold(runtime, profile)
}

/// One cold Claude sign-in renewal at a time on this computer (service.py claude_cold_start).
fn claude_cold_start() -> &'static tokio::sync::Mutex<()> {
    static L: std::sync::OnceLock<tokio::sync::Mutex<()>> = std::sync::OnceLock::new();
    L.get_or_init(Default::default)
}
const CLAUDE_COLD_START_HOLD_S: u64 = 45;

/// How long pre-start work may run on a granted place before it gives the place back (`pre_start_lock`).
#[cfg_attr(test, allow(dead_code))] // tests choose their own grace (tests::GRACE_OVERRIDE)
const PRE_START_GRACE: Duration = Duration::from_millis(1500);

fn pre_start_grace() -> Duration {
    // Tests keep the immediate release unless they set a grace of their own.
    #[cfg(test)]
    let grace = tests::GRACE_OVERRIDE
        .with(|v| v.get())
        .unwrap_or(Duration::ZERO);
    #[cfg(not(test))]
    let grace = PRE_START_GRACE;
    grace
}

impl Runner {
    /// A delivery lease keeps waiting work alive; only a short server reservation permits a new start.
    async fn wait_start_place(&self, attempt: &Value, flags: &Flags) -> Result<(), Fail> {
        while !self.try_start_place(attempt, flags).await? {
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        Ok(())
    }

    /// `wait_start_place` for a turn that may still hold the place the hub granted it moments ago (KEEP_GRANT_FOR):
    /// only the local checks run (stop, lease, this computer's memory and turn limit), with no start-place round
    /// trip. Used only where no harness is allocated before `started`, which asks the hub's same admission
    /// (start_places.reserve) again; a place given back, refused or older asks the hub as before.
    async fn keep_start_place(&self, attempt: &Value, flags: &Flags) -> Result<(), Fail> {
        while !self.place(attempt, flags, true).await? {
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        Ok(())
    }

    /// One ask for a computer place: false while this computer is full or the server says wait.
    async fn try_start_place(&self, attempt: &Value, flags: &Flags) -> Result<bool, Fail> {
        self.place(attempt, flags, false).await
    }

    async fn place(&self, attempt: &Value, flags: &Flags, keep: bool) -> Result<bool, Fail> {
        #[cfg(not(test))]
        let memory = if cfg!(target_os = "linux") && !flags.harness_allocated.load(Ordering::SeqCst)
        {
            crate::perf::start_memory().await
        } else {
            None
        };
        // Synthetic turns must not depend on the test host's load; memory admission tests supply their readings.
        #[cfg(test)]
        let memory = Some(
            tests::MEMORY_OVERRIDE
                .with(|reading| reading.get())
                .unwrap_or_else(|| {
                    if tests::MEMORY_RISES_AFTER_ALLOCATION.with(|on| on.get())
                        && flags.harness_allocated.load(Ordering::SeqCst)
                    {
                        98.0
                    } else {
                        0.0
                    }
                }),
        );
        self.place_with_memory(attempt, flags, memory, crate::runner::platform(), keep)
            .await
    }

    #[cfg(test)]
    async fn start_place_with_memory(
        &self,
        attempt: &Value,
        flags: &Flags,
        memory: Option<f64>,
        platform: &str,
    ) -> Result<bool, Fail> {
        self.place_with_memory(attempt, flags, memory, platform, false)
            .await
    }

    async fn place_with_memory(
        &self,
        attempt: &Value,
        flags: &Flags,
        memory: Option<f64>,
        platform: &str,
        keep: bool,
    ) -> Result<bool, Fail> {
        let aid = text_of(&attempt["id"]);
        unstopped(flags)?;
        if flags.lost.load(Ordering::SeqCst)
            || Instant::now() >= *flags.deadline.lock().unwrap()
            || self.stop.load(Ordering::SeqCst)
        {
            return Err(Fail::runtime("Lease expired before the turn started"));
        }
        let memory = memory
            .filter(|_| platform == "linux" && !flags.harness_allocated.load(Ordering::SeqCst));
        let memory_held = {
            let mut held = self.memory_hold.lock().unwrap();
            if let Some(mem) = memory {
                *held = mem >= 85.0 || (*held && mem >= 80.0);
            }
            memory.is_some() && *held
        };
        if memory_held {
            // The server's minute-old sample may still say there is room. Keep the delivery lease, but release
            // an unstarted place before allocating a harness. An acknowledged turn keeps its running place.
            if !flags.start_acknowledged.load(Ordering::SeqCst) {
                self.wait_before_start(
                    attempt,
                    flags,
                    &format!("computer busy: memory {:.0}%", memory.unwrap()),
                )
                .await?;
            }
            return Ok(false);
        }
        if flags.start_acknowledged.load(Ordering::SeqCst) {
            return Ok(true);
        }
        if attempt.get("start_reservation_seconds").is_none() {
            return Ok(true); // an older server still owns its original capacity gate
        }
        let local_free = {
            let mut places = self.places.lock().unwrap();
            if places.contains(&aid) || places.len() < self.turn_limit.load(Ordering::SeqCst) {
                places.insert(aid.clone());
                true
            } else {
                false
            }
        };
        if !local_free {
            return Ok(false);
        }
        if keep && grant_kept(flags) {
            return Ok(true);
        }
        let mut body = json!({});
        if flags.harness_allocated.load(Ordering::SeqCst) {
            body["harness_allocated"] = json!(true);
        }
        mark("start_asked", &aid);
        let asked = Instant::now();
        let place = self
            .post_allocated(&format!("attempts/{aid}/start-place"), &body, None)
            .await;
        let answer = match place.and_then(decode::<StartPlaceAnswer>) {
            Ok(answer) => answer,
            Err(e) => {
                grant_gone(flags);
                self.places.lock().unwrap().remove(&aid);
                return Err(e.into());
            }
        };
        if answer.stop == Some(true) {
            grant_gone(flags);
            self.places.lock().unwrap().remove(&aid);
            return Err(Fail::runtime(
                "Execution interrupted after stop before the turn started",
            ));
        }
        if answer.reserved {
            // Timed from the ask: never kept longer than the hub's own grant.
            flags.granted.lock().unwrap().get_or_insert(asked);
            self.places.lock().unwrap().insert(aid.clone());
            return Ok(true);
        }
        grant_gone(flags);
        self.places.lock().unwrap().remove(&aid);
        Ok(false)
    }

    /// A rollback server keeps its original admission contract.
    async fn post_allocated(
        &self,
        path: &str,
        body: &Value,
        key: Option<&str>,
    ) -> Result<Value, crate::client::ApiError> {
        match self.client.post(path, body, key).await {
            Err(e)
                if e.status == 422
                    && body.get("harness_allocated").is_some()
                    && e.detail.contains("harness_allocated") =>
            {
                let mut legacy = body.clone();
                legacy.as_object_mut().unwrap().remove("harness_allocated");
                self.client.post(path, &legacy, key).await
            }
            answer => answer,
        }
    }

    /// Keep the keyed request alive through a drain so a committed start can finish its turn.
    async fn acknowledge_start(
        &self,
        aid: &str,
        flags: &Flags,
        body: &Value,
        tries: u32,
    ) -> Result<bool, Fail> {
        self.check_drain(aid)?;
        let key = if tries == 0 {
            format!("started:{aid}")
        } else {
            format!("started:{aid}:{tries}")
        };
        match self
            .post_allocated(&format!("attempts/{aid}/started"), body, Some(&key))
            .await
        {
            Ok(_) => {
                self.drain.acknowledged(aid);
                flags.start_acknowledged.store(true, Ordering::SeqCst);
                self.state.phase(aid, "running")?;
                mark("acknowledged", aid);
                crate::company_skills::receipt_landed(aid).await;
                Ok(true)
            }
            Err(e) if e.code == "start_wait" => {
                self.check_drain(aid)?;
                grant_gone(flags);
                self.places.lock().unwrap().remove(aid);
                Ok(false)
            }
            Err(e) if e.code == "burst_draining" => {
                self.drain.refused_burst_start(aid);
                Err(self.drain_failure(aid, crate::drain::WAITING))
            }
            Err(e) => Err(e.into()),
        }
    }

    /// After the `tries`-th `start_wait` in a row: a pause that doubles (1, 2, 4, 8 seconds) before the turn asks for
    /// its place and its start again, and at START_WAIT_TRIES the turn gives up as interrupted. A runner with no
    /// managed start place asked `started` again at once, for ever, while renew kept its lease alive.
    async fn after_start_wait(&self, tries: u32) -> Result<(), Fail> {
        if tries >= START_WAIT_TRIES {
            return Err(Fail::runtime(START_REFUSED));
        }
        let pause = if cfg!(test) {
            Duration::from_millis(1)
        } else {
            Duration::from_secs(1 << tries.saturating_sub(1).min(4))
        };
        tokio::time::sleep(pause).await;
        Ok(())
    }

    async fn wait_before_start(
        &self,
        attempt: &Value,
        flags: &Flags,
        reason: &str,
    ) -> Result<(), Fail> {
        grant_gone(flags);
        if attempt.get("start_reservation_seconds").is_some() {
            let aid = text_of(&attempt["id"]);
            let path = format!("attempts/{aid}/start-place");
            match self
                .client
                .post(&path, &json!({"waiting": reason}), None)
                .await
            {
                // Older servers accept only the original closed list of wait reasons.
                Err(e) if e.status == 422 && reason.starts_with("computer busy: memory ") => {
                    self.client
                        .post(&path, &json!({"waiting": "pre-start requirements"}), None)
                        .await?;
                }
                Err(e) => return Err(e.into()),
                Ok(_) => {}
            }
            self.places.lock().unwrap().remove(&aid);
        }
        Ok(())
    }

    /// A fallback whose primary never started still waits for admission, including a hold that arrives after its grant.
    async fn start_fallback(
        &self,
        attempt: &Value,
        flags: &Flags,
        thread: &str,
    ) -> Result<(), Fail> {
        let aid = text_of(&attempt["id"]);
        if flags.start_acknowledged.load(Ordering::SeqCst) {
            return self
                .during_drain(&aid, self.wait_start_place(attempt, flags))
                .await;
        }
        let mut tries = 0;
        loop {
            self.during_drain(&aid, self.wait_start_place(attempt, flags))
                .await?;
            let active = self.active.lock().unwrap().len();
            let mut started =
                crate::perf::with_snapshot(json!({"thread_id": thread}), active).await;
            if flags.harness_allocated.load(Ordering::SeqCst) {
                started["harness_allocated"] = json!(true);
            }
            if self.acknowledge_start(&aid, flags, &started, tries).await? {
                return Ok(());
            }
            tries += 1;
            self.during_drain(&aid, self.after_start_wait(tries))
                .await?;
        }
    }

    /// A Gateway turn's leased OS user. While every user is busy the turn gives its computer place back and
    /// waits rather than failing before it starts: an unstarted failure is refused by the
    /// server (only `not_isolated` settles before a start), and a hand-back spends one of its pre-start tries.
    async fn take_turn_user<T>(
        &self,
        attempt: &Value,
        flags: &Flags,
        mut take: impl FnMut() -> Result<T, String>,
    ) -> Result<T, Fail> {
        let mut said = false;
        loop {
            match take() {
                Ok(user) => return Ok(user),
                Err(why) if why != crate::turn_users::BUSY => return Err(Fail::runtime(why)),
                // A user kept with an idle pi (hosts/pi.rs Pool) goes back for this turn.
                Err(_) if self.pi.evict().await => continue,
                Err(_) if !said => {
                    said = true;
                    log(&format!(
                        "Tico runner: turn {}: waiting for a free Docker turn user",
                        text_of(&attempt["id"])
                    ));
                }
                Err(_) => {}
            }
            self.wait_before_start(attempt, flags, "Docker turn user")
                .await?;
            tokio::time::sleep(if cfg!(test) {
                Duration::from_millis(5)
            } else {
                Duration::from_secs(1)
            })
            .await;
            self.wait_start_place(attempt, flags).await?;
        }
    }

    /// A Gateway turn's git: its leased user trusts exactly its checkout (git refuses a work tree another user owns),
    /// runs no repository-named program (crate::safegit::for_turn_user) and asks for GitHub tokens through its own
    /// owner-only socket, since the shared one is the bot user's.
    /// The leased turn user's git: its config, and its own credential socket unless the turn gets no git credentials
    /// (`credentials` false: a personal claim).
    fn turn_git(
        &self,
        vault: &mut Vault,
        env: &mut Env,
        paths: &[PathBuf],
        credentials: bool,
    ) -> Result<(), Fail> {
        let Some(user) = &mut vault.turn_user else {
            return Ok(());
        };
        crate::safegit::for_turn_user(
            env,
            paths,
            &user.dir.join("gitconfig"),
            Some(user.identity()),
        )
        .map_err(|e| Fail::runtime(format!("cannot prepare the turn user's git: {e}")))?;
        let Some(shared) = self.socket.as_ref().filter(|_| credentials) else {
            return Ok(());
        };
        if let Some(own) = user.socket() {
            shared.repoint(env, &own.path); // a fallback hop on the same lease
            return Ok(());
        }
        let own = shared
            .serve_for(env, &user.dir.join("git-credential.sock"), user.identity())
            .map_err(|e| {
                Fail::runtime(format!(
                    "cannot give the turn user its credential socket: {e}"
                ))
            })?;
        user.hold_socket(own);
        Ok(())
    }

    /// A lease failure before the start. `not_isolated` is the one failure the server settles unstarted, and only
    /// from its `error` event; anything else goes back as an interrupted (handed-back) run.
    fn lease_failed(&self, aid: &str, e: Fail, drove: &mut Drove) -> Fail {
        if e.text.contains("(not_isolated)") {
            let _ = self.state.append(aid, "error", &json!({"error": e.text}));
            drove.outcome = "failed".into();
            drove.reply = e.text.clone();
            drove.retryable = false;
        }
        e
    }

    /// Release capacity only if preparation really blocks: work still running after PRE_START_GRACE gives the place
    /// back and needs a fresh grant once it is done. Ordinary git (a fetch, a push) finishes inside the grace and
    /// keeps the place, with no `waiting` post and no second ask; the server holds a place for start_reservation_seconds.
    async fn pre_start_lock<T>(
        &self,
        attempt: &Value,
        flags: &Flags,
        waiting: impl Future<Output = Result<T, Fail>>,
    ) -> Result<T, Fail> {
        let mut waiting = std::pin::pin!(waiting);
        let first =
            std::future::poll_fn(|cx| std::task::Poll::Ready(waiting.as_mut().poll(cx))).await;
        let grace = pre_start_grace();
        let first = match first {
            std::task::Poll::Pending if !grace.is_zero() => {
                match tokio::time::timeout(grace, waiting.as_mut()).await {
                    Ok(result) => std::task::Poll::Ready(result),
                    Err(_) => std::task::Poll::Pending,
                }
            }
            other => other,
        };
        match first {
            std::task::Poll::Ready(result) => result,
            std::task::Poll::Pending => {
                if let Err(error) = self
                    .wait_before_start(attempt, flags, "pre-start requirements")
                    .await
                {
                    // The first poll may have started git; finish it with its locks before returning an API error.
                    let _ = waiting.await;
                    return Err(error);
                }
                let result = waiting.await?;
                self.during_drain(
                    &text_of(&attempt["id"]),
                    self.wait_start_place(attempt, flags),
                )
                .await?;
                Ok(result)
            }
        }
    }

    /// Acquire sign-in serialization only while a computer place is already granted.
    async fn wait_cold_start(
        &self,
        attempt: &Value,
        flags: &Flags,
    ) -> Result<tokio::sync::MutexGuard<'static, ()>, Fail> {
        loop {
            self.wait_start_place(attempt, flags).await?;
            if let Ok(guard) = claude_cold_start().try_lock() {
                return Ok(guard);
            }
            self.wait_before_start(attempt, flags, "shared login")
                .await?;
            let lock = claude_cold_start().lock();
            tokio::pin!(lock);
            let guard = loop {
                tokio::select! {
                    guard = &mut lock => break guard,
                    _ = tokio::time::sleep(Duration::from_secs(1)) => {
                        unstopped(flags)?;
                        if flags.lost.load(Ordering::SeqCst) || Instant::now() >= *flags.deadline.lock().unwrap() || self.stopping() {
                            return Err(Fail::runtime("Lease expired while waiting for sign-in renewal"));
                        }
                    }
                }
            };
            // Kept while asking once for a place: tokio's Mutex hands a dropped lock straight to the next waiter, so
            // dropping it here and asking again with try_lock lost it to the queue every time, and the turns waiting
            // passed it round without one starting (Steven's runner, Oct 29: 13 start-place asks a second).
            if self.try_start_place(attempt, flags).await? {
                return Ok(guard);
            }
            // Never hold the shared sign-in lock while waiting for computer capacity.
            drop(guard);
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
    }

    /// Posts the outbox as events land, paced by crate::upload_pace: the turn's first text and every control event
    /// at once, later deltas together once the load-aware window, their age or their size says so. Every row still
    /// goes up once, in order, through `flush`.
    pub(crate) async fn stream_loop(
        self: Arc<Self>,
        aid: String,
        wake: Arc<Notify>,
        flags: Arc<Flags>,
    ) {
        let mut active = crate::upload_pace::Active::new(&self.upload_load);
        let bounds = self.upload_bounds;
        let mut pacer = crate::upload_pace::Pacer::default();
        // When to look at the outbox again without a new event: its rows' due time, or None to wait for one.
        let mut due: Option<Instant> = None;
        loop {
            match due {
                None => wake.notified().await,
                Some(at) => {
                    tokio::select! {
                        _ = wake.notified() => {}
                        _ = tokio::time::sleep_until(at.into()) => {}
                    }
                }
            }
            if flags.done.load(Ordering::SeqCst) {
                return;
            }
            let waiting = self.state.outbox.waiting(&aid);
            // A voice call's text is never paced: speech waits on each sentence.
            let shown = !self.unpaced.lock().unwrap().contains(&aid)
                && self.first_posted.lock().unwrap().contains(&aid);
            let now = Instant::now();
            // Counted in before the window is taken, so a turn that starts streaming paces with itself included.
            let recheck = active.update(now, waiting.count > 0, pacer.last_post());
            due = pacer.due(
                now,
                &waiting,
                shown,
                self.upload_load.window(&bounds),
                &bounds,
            );
            if due.is_none_or(|at| at > now) {
                due = match (due, recheck) {
                    (Some(a), Some(b)) => Some(a.min(b)),
                    (a, b) => a.or(b),
                };
                continue;
            }
            // A failed post leaves the events in the outbox; they are tried again a second later (or by the drive
            // loop's 1 s pass), not on every event (service.py drive). Events that landed meanwhile woke `wake`.
            let ok = self.flush(&aid).await.is_ok();
            pacer.posted(Instant::now(), ok);
            due = Some(Instant::now());
        }
    }

    async fn voice_inputs(&self, aid: &str, phase: &str) -> Result<Value, Fail> {
        let key = format!("voice-input:{}", uuid::Uuid::new_v4());
        let path = format!("attempts/{aid}/inputs?voice={phase}");
        let mut answer = self.client.post(&path, &json!({}), Some(&key)).await?;
        Ok(answer["call_voice"].take())
    }

    async fn claude_voice_session(
        &self,
        d: &Drive<'_>,
        claude: &ClaudeHost,
        call_id: &str,
        primer: &str,
        mut notes_stamp: String,
        meter: &mut Meter,
    ) -> Result<(), Fail> {
        let mut inputs = self.events.voice_inputs();
        let state = self.voice_inputs(d.aid, "busy").await?;
        if state.is_null() || state["closed"] == true {
            return Ok(());
        }
        unstopped(d.flags)?;
        let mut resident =
            ClaudeProcess::spawn(claude, d.thread, d.effort, d.aid, "voice session")?;
        resident.send_turn(primer).await?;
        let mut warming = true;
        let mut active: Option<String> = None;
        let mut last = String::new();
        let mut interrupt_at: Option<tokio::time::Instant> = None;
        let mut restart = None;
        let mut spoken = String::new();
        let mut model = String::new();
        let mut text_block = false;
        let mut clock = voice::VoiceClock::default();
        // The poll runs beside the session's output, so a slow poll never holds back a frame.
        let mut input_poll = None;
        let mut poll_began = Instant::now();
        loop {
            if let Some(grace) = restart.take() {
                input_poll = None;
                resident.stop(grace).await?;
                let state = self.voice_inputs(d.aid, "restart").await?;
                if state.is_null() || state["closed"] == true {
                    return Ok(());
                }
                let fresh = state["primer"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| Fail::runtime("The call did not supply a fresh primer"))?;
                notes_stamp = text_of(&state["notes_stamp"]);
                unstopped(d.flags)?;
                resident.restart(Some(fresh)).await?;
                warming = true;
            }
            tokio::select! {
                frame = resident.next_event() => {
                    let frame = match frame {
                        Ok(frame) => frame,
                        Err(_) if interrupt_at.take().is_some() => {
                            meter.add(&resident.take_usage().tokens);
                            active = None;
                            restart = Some(Duration::ZERO);
                            continue;
                        }
                        Err(error) => {
                            meter.add(&resident.take_usage().tokens);
                            return Err(error.into());
                        }
                    };
                    if hosts::claude::ends_turn(&frame) {
                        let TurnUsage { context_tokens: context, tokens } = resident.take_usage();
                        meter.add(&tokens);
                        let canceled = interrupt_at.take().is_some();
                        if frame["is_error"] == true && !canceled {
                            return Err(Fail::runtime(text_of(&frame["result"])));
                        }
                        // The busy read leaves pending utterances for the first ready read.
                        if warming || canceled {
                            inputs.refresh();
                        }
                        warming = false;
                        let Some(turn) = active.take() else { continue };
                        if !canceled {
                            clock.text();
                            let answer = text_of(&frame["result"]);
                            let answer = voice_answer(&spoken, &answer);
                            self.voice_event(d, "message", json!({
                                "voice_turn": turn, "text": answer, "model": model, "final": true,
                                "timing": clock.json(),
                            })).await?;
                        }
                        if context >= VOICE_CONTEXT_TOKENS {
                            restart = Some(Duration::from_millis(250));
                        }
                    } else if let Some(turn) = active.as_ref().filter(|_| interrupt_at.is_none()) {
                        clock.frame();
                        if frame["type"] == "assistant" && frame["parent_tool_use_id"].is_null() {
                            model = text_of(&frame["message"]["model"]);
                        }
                        if let Some(text) = hosts::claude::voice_delta(&frame) {
                            clock.text();
                            text_block = true;
                            spoken.push_str(text);
                            self.voice_event(d, "delta", json!({"voice_turn": turn, "text": text})).await?;
                        } else if frame["type"] == "stream_event" && frame["parent_tool_use_id"].is_null()
                            && frame["event"]["type"] == "content_block_stop" && std::mem::take(&mut text_block)
                            && voice::needs_sentence_boundary(&spoken)
                        {
                            spoken.push(' ');
                            self.voice_event(d, "delta", json!({"voice_turn": turn, "text": " "})).await?;
                        }
                    }
                }
                _ = async {
                    match interrupt_at {
                        Some(at) => tokio::time::sleep_until(at).await,
                        None => std::future::pending().await,
                    }
                } => {
                    meter.add(&resident.take_usage().tokens);
                    interrupt_at = None;
                    active = None;
                    restart = Some(Duration::ZERO);
                }
                _ = inputs.wait(d.aid, call_id), if input_poll.is_none() && interrupt_at.is_none() => {
                    if d.flags.lost.load(Ordering::SeqCst) || d.flags.stopped.load(Ordering::SeqCst) {
                        meter.add(&resident.take_usage().tokens);
                        return Err(Fail::runtime("Voice session lease ended"));
                    }
                    let phase = if warming || active.is_some() { "busy" } else { "ready" };
                    poll_began = Instant::now();
                    input_poll = Some(Box::pin(self.voice_inputs(d.aid, phase)));
                }
                input = voice::in_flight(&mut input_poll) => {
                    input_poll = None;
                    let input = input?;
                    let poll_ms = u64::try_from(poll_began.elapsed().as_millis()).unwrap_or(u64::MAX);
                    if input.is_null() || input["closed"] == true {
                        meter.add(&resident.take_usage().tokens);
                        return Ok(());
                    }
                    let turn = text_of(&input["turn"]["id"]);
                    if let Some(in_progress) = &active {
                        if *in_progress != turn && interrupt_at.is_none() {
                            let at = tokio::time::Instant::now() + VOICE_INTERRUPT_WAIT;
                            let sent = tokio::time::timeout_at(at, resident.cancel_turn()).await;
                            interrupt_at = Some(match sent {
                                Ok(Ok(())) => at,
                                _ => tokio::time::Instant::now(),
                            });
                        }
                        continue;
                    }
                    if warming || turn.is_empty() || turn == last {
                        continue;
                    }
                    let question = voice_question(&input["turn"], &mut notes_stamp);
                    resident.send_turn(&question).await?;
                    clock = voice::VoiceClock::sent(Some(poll_ms));
                    spoken.clear();
                    model.clear();
                    text_block = false;
                    last.clone_from(&turn);
                    active = Some(turn);
                }
            }
        }
    }

    async fn voice_event(&self, d: &Drive<'_>, kind: &str, payload: Value) -> Result<(), Fail> {
        let payload = d
            .redactor
            .map_or_else(|| payload.clone(), |r| r.scrub_json(&payload).into_owned());
        let (aid, kind) = (d.aid.to_owned(), kind.to_owned());
        self.state
            .off(move |s| s.append(&aid, &kind, &payload))
            .await?;
        d.wake.notify_one();
        Ok(())
    }

    async fn ack_input(&self, aid: &str, mid: &str) -> Result<(), ApiError> {
        match self
            .client
            .post(
                &format!("attempts/{aid}/inputs/{mid}/ack"),
                &json!({}),
                Some(&format!("input-ack:{aid}:{mid}")),
            )
            .await
        {
            Err(e) if e.status != 404 => Err(e),
            _ => Ok(()),
        }
    }

    /// This attempt's inputs the hub holds for it: what `steer_inputs` takes.
    pub(crate) async fn fetch_inputs(&self, aid: &str) -> Result<Vec<Value>, Fail> {
        let result = self
            .client
            .post(&format!("attempts/{aid}/inputs"), &json!({}), None)
            .await?;
        Ok(result["messages"].as_array().cloned().unwrap_or_default())
    }

    /// Steer inputs `fetch_inputs` read into the running turn, each acknowledged once applied; one the turn refused as
    /// it ended is carried.
    pub(crate) async fn steer_inputs(
        &self,
        aid: &str,
        host: &Host,
        thread: &str,
        turn: &str,
        carried: &mut BTreeMap<String, Value>,
        messages: &[Value],
    ) -> Result<(), Fail> {
        for message in messages {
            let mid = text_of(&message["id"]);
            let phase = self.state.input_phase(aid, &mid, None)?;
            if phase.as_deref() == Some("dispatching") {
                return Err(Fail::runtime(
                    "Input delivery is uncertain; stop before dispatching it twice",
                ));
            }
            // Carried once is carried for good: the hub hands it over again until it is acknowledged, and a turn that
            // takes steers by then (a busy-model retry, drive.rs) must not get it before the carried turn does too. An
            // input after a carried one waits behind it, in order.
            if phase.as_deref() == Some("carried")
                || (!carried.is_empty() && phase.as_deref() != Some("applied"))
            {
                if phase.as_deref() != Some("carried") {
                    self.state.input_phase(aid, &mid, Some("carried"))?;
                }
                carried.insert(mid, message.clone());
                continue;
            }
            if phase.as_deref() != Some("applied") {
                self.state.input_phase(aid, &mid, Some("dispatching"))?;
                match host.steer(thread, turn, &input_text(message, false)).await {
                    Ok(()) => {}
                    Err(HostError::SteerRefused(_)) => {
                        self.state.input_phase(aid, &mid, Some("carried"))?;
                        carried.insert(mid, message.clone());
                        continue;
                    }
                    Err(e) => return Err(e.into()),
                }
                self.state.input_phase(aid, &mid, Some("applied"))?;
            }
            self.ack_input(aid, &mid).await?;
        }
        Ok(())
    }

    pub(crate) async fn carry_inputs(
        &self,
        aid: &str,
        host: &Host,
        thread: &str,
        carried: &mut BTreeMap<String, Value>,
        effort: Option<&str>,
    ) -> Result<String, Fail> {
        for mid in carried.keys() {
            self.state.input_phase(aid, mid, Some("dispatching"))?;
        }
        let text = carried
            .values()
            .map(|m| input_text(m, true))
            .collect::<Vec<_>>()
            .join("\n\n");
        let turn = host.start_turn(thread, &text, effort).await?;
        for mid in carried.keys() {
            self.state.input_phase(aid, mid, Some("applied"))?;
            self.ack_input(aid, mid).await?;
        }
        carried.clear();
        Ok(turn)
    }

    fn diagnose(&self, aid: &str, text: &str) {
        let _ = self.state.append(aid, "diagnostic", &json!({"text": text}));
    }

    async fn stop_host(&self, host: &Host, aid: &str) {
        if let Host::Codex(codex) = host {
            for report in codex.finish_turn().await {
                let _ = self.state.append(aid, "diagnostic", &report);
            }
        } else {
            host.stop().await;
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
            "Gateway credential lifetime (24 hours)".into()
        } else {
            format!("max_run_minutes ({minutes} minutes)")
        };
        if clamped {
            self.diagnose(aid, "Tico Gateway limits this attempt to just under 24 hours from when it received its key, including any fallback, so the key remains valid after rotation.");
        }
        if limit <= run_clock() {
            let _ = self.state.append(
                aid,
                "diagnostic",
                &json!({"end_reason": format!("Timeout: {name}")}),
            );
            return Err(Fail::runtime("Tico Gateway run time limit reached; start a new attempt to continue with its current key"));
        }
        Ok((limit, name))
    }

    /// publish_history with the turn's token, logged when it changes (service.py publish).
    /// After a completed turn: its reports and artifacts as Tico files, and its memory commits (service.py).
    async fn after_completed(
        &self,
        attempt: &Value,
        root: &Path,
        pushed: bool,
        skipped: &[String],
        memory_before: &str,
        own_turn: bool,
    ) {
        let bot = text_of(&attempt["bot"]);
        crate::files_publish::after_turn(&self.state, &self.client, attempt, root, pushed, skipped)
            .await;
        crate::memory_history::report(
            &self.state,
            &self.client,
            &bot,
            root,
            &text_of(&attempt["id"]),
            memory_before,
            own_turn,
        )
        .await;
    }

    /// The bot's own bot.yaml MCP servers and its granted MCP tools' (`vault.mcp`) this harness can reach
    /// (crate::perbot::mcp_for_run); each problem is a diagnostic on the turn.
    fn mcp_servers(
        &self,
        aid: &str,
        path: &Path,
        env: &Env,
        vault: &crate::env::Vault,
        runtime: &str,
    ) -> Vec<Value> {
        let (servers, problems) =
            crate::perbot::mcp_for_run(path, env, &vault.names, runtime, &vault.tools, &vault.mcp);
        for line in problems {
            self.diagnose(aid, &line);
        }
        servers
    }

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

    /// The host for `runtime` on this turn: Claude Code runs the installed (or tools-dir) `claude`, Codex its app
    /// server on the profile's CODEX_HOME.
    fn make_host(
        &self,
        bot: &str,
        runtime: &str,
        env: &Env,
        profile: Option<&Profile>,
        tx: hosts::Events,
    ) -> Result<Host, Fail> {
        #[cfg(test)]
        if let Some(command) = tests::HOST_COMMANDS
            .with(|commands| commands.borrow().get(runtime).cloned())
            .or_else(|| tests::HOST_COMMAND.with(|command| command.borrow().clone()))
        {
            if runtime == "claude" || tests::HOST_CLAUDE.with(|claude| claude.get()) {
                // A fake Claude takes the next turn's prompt as a steer, so tests keep it only when they ask to.
                let keeper = tests::KEEP_CLAUDE
                    .with(|keep| keep.get())
                    .then(|| self.keeper.clone());
                return Ok(Host::Claude(ClaudeHost::with_keeper(
                    bot, command, tx, keeper,
                )));
            }
            if runtime == "antigravity" {
                let home = self.state.directory.join("agy").join(bot);
                return Ok(Host::Antigravity(AntigravityHost::new(
                    &home,
                    command,
                    tx,
                    self.keeper.clone(),
                )));
            }
            return Ok(Host::Pi(crate::hosts::pi::PiHost::new(
                bot,
                command,
                tx,
                self.pi.clone(),
            )));
        }
        #[cfg(test)]
        if let Some(mut own) = tests::HOST_CODEX.with(|env| env.borrow().clone()) {
            // The plan home the turn signs in from, as a real host gets it.
            if let Some(home) = env.get("CODEX_HOME") {
                own.insert("CODEX_HOME".into(), home.clone());
            }
            return Ok(Host::Codex(CodexHost::on_home(own, tx, None)));
        }
        // A CLI whose manifest says `protocol = "acp"` needs no host of its own. Its state folder is the bot's, where
        // the CLI's glue keeps one (the Gemini CLI's home, `gemini/<bot>` as before it moved onto this host).
        if let Some(spec) = crate::harness_tools::acp_spec(runtime) {
            return Ok(Host::Acp(crate::hosts::acp_host::AcpHost::on_home(
                bot,
                runtime,
                &crate::harness_tools::executable_for(runtime),
                spec,
                tx,
                Some(self.state.directory.join(runtime).join(bot)),
            )));
        }
        Ok(match runtime {
            "claude" => Host::Claude(ClaudeHost::with_keeper(
                bot,
                vec![crate::harness_tools::executable_for("claude")],
                tx,
                Some(self.keeper.clone()),
            )),
            "codex" => Host::Codex(CodexHost::on_home(
                env.clone(),
                tx,
                profile
                    .and_then(|p| p.home("codex"))
                    .map(|h| h.display().to_string())
                    .as_deref(),
            )),
            // Its conversation records, and the `agy` kept between the bot's turns (crate::keeper).
            "antigravity" => Host::Antigravity(AntigravityHost::new(
                &self.state.directory.join("agy").join(bot),
                vec![crate::harness_tools::executable_for("antigravity")],
                tx,
                self.keeper.clone(),
            )),
            "musecode" => Host::MuseCode(crate::hosts::musecode::MuseCodeHost::on_config(
                bot,
                vec![crate::harness_tools::executable_for("musecode")],
                None,
                crate::isolation::bot_state(&self.state.directory).join("musecode"),
                (
                    crate::hosts::musecode::config_home(profile),
                    crate::hosts::musecode::data_home(profile),
                ),
                tx,
            )),
            "pi" => Host::Pi(crate::hosts::pi::PiHost::new(
                bot,
                vec![crate::harness_tools::executable_for("pi")],
                tx,
                self.pi.clone(),
            )),
            "" => return Err(Fail::runtime(crate::readiness::NO_RUNTIME)),
            other => return Err(Fail::runtime(format!("Unsupported local runtime: {other}"))),
        })
    }

    /// `subscription` when the runtime is signed in with a plan on this profile, else `api` (service.py billing).
    fn billing(&self, runtime: &str, profile: Option<&Profile>) -> &'static str {
        let rows = self.runtime_rows.lock().unwrap();
        let mut row = rows.get(runtime).cloned().unwrap_or(Value::Null);
        if let Some(p) = profile {
            if row["profiles"][&p.name].is_object() {
                row = row["profiles"][&p.name].clone();
            }
        }
        billing_for(runtime, &text_of(&row["detail"]))
    }

    /// The key on this computer a turn of `runtime` signs in with, set unless a grant set one: always for a CLI that
    /// reads its key from the turn's environment only (`api_key_in_turn`), and for one that reads it there or from a
    /// login of its own (Claude Code) when the key is this computer's own from the app (a person added it in place of
    /// any login) or readiness found no login and reported the key. Never for a subscription with its own home.
    fn turn_key(&self, runtime: &str, profile: Option<&Profile>) -> Option<(String, String)> {
        let caps = crate::harness_tools::caps(runtime);
        if profile.is_some_and(|p| !p.share_operator) {
            return None;
        }
        let (name, key) = self.sign_in.headless_secret(runtime)?;
        let own = self
            .sign_in
            .key_source(runtime)
            .is_some_and(|(_, source)| source == "computer");
        let reported = || {
            text_of(
                &self
                    .runtime_rows
                    .lock()
                    .unwrap()
                    .get(runtime)
                    .cloned()
                    .unwrap_or_default()["detail"],
            ) == format!("Signed in with {name}")
        };
        let by_key = caps.api_key_in_turn
            || caps.api_keys == "computer" && caps.api_key_login.is_empty() && (own || reported());
        by_key.then_some((name, key))
    }

    fn turn_profile(&self, attempt: &Value) -> Result<Option<Profile>, Fail> {
        let rows = self.runtime_rows.lock().unwrap().clone();
        let assignments = self.assignments_seen();
        let bot = text_of(&attempt["bot"]);
        let rejected =
            |runtime: &str, p: &Profile| self.sign_in.rejection(runtime, Some(p), &bot).is_some();
        crate::profiles::turn_profile(
            &self.config_now().data,
            attempt,
            &rows,
            &assignments,
            &rejected,
        )
        .map_err(Fail::unavailable)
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

    /// One turn, start to result. Err only when the result could not be settled; the loop then saves an
    /// interrupted result for recovery.
    pub async fn execute(self: Arc<Self>, mut attempt: Value) -> Result<(), String> {
        let aid = text_of(&attempt["id"]);
        let bot = text_of(&attempt["bot"]);
        self.drain.register(&aid);
        // Pushes from the task's worktrees from here on are this turn's (crate::worktrees::pushes).
        let begun = crate::util::epoch_s() as i64;
        self.state.record(&attempt)?;
        let source_resume = crate::source_resume::apply(&mut attempt);
        let config = attempt["config"].clone();
        let key = session_key(&attempt);
        let session_fence = attempt["session_fence"].as_i64();
        // Goal continuations count per thread: one task's stuck goal does not pause another's.
        let mut goal = GoalRun {
            chat_goal: attempt["chat_goal"]
                .is_object()
                .then(|| attempt["chat_goal"].clone()),
            controlled: false,
            failure: None,
            failed_at: None,
            paused: None,
            tries_key: (bot.clone(), key.clone()),
        };
        if from_person(&attempt["message"]) {
            tries().take(&goal.tries_key);
        }
        let lease = attempt["lease_seconds"].as_f64().unwrap_or(60.0);
        let flags = Arc::new(Flags {
            lost: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
            stop_reason: Mutex::new(None),
            done: AtomicBool::new(false),
            harness_allocated: Arc::new(AtomicBool::new(false)),
            start_acknowledged: AtomicBool::new(false),
            granted: Mutex::new(None),
            done_notify: Notify::new(),
            deadline: Mutex::new(Instant::now() + Duration::from_secs_f64((lease - 15.0).max(0.0))),
            tool_ran: std::sync::atomic::AtomicBool::new(false),
        });
        let wake = Arc::new(Notify::new());
        // On the lease thread, so blocking work on this runtime's two workers cannot starve it (Dev 242).
        let renew_every = RENEW_INTERVAL;
        #[cfg(test)]
        let renew_every = tests::RENEW_EVERY.with(|v| v.borrow().unwrap_or(renew_every));
        let renewer = crate::lease::spawn(&self.client, aid.clone(), flags.clone(), renew_every);
        let streamer = tokio::spawn(self.clone().stream_loop(
            aid.clone(),
            wake.clone(),
            flags.clone(),
        ));
        let runtime = text_of(&config["runtime"]);
        let mut conv = key.clone();
        // The key a thread of this turn's subscription was saved under before every Claude plan shared one
        // (model_subscriptions::Delivered::legacy_binding).
        let mut legacy_conv: Option<String> = None;
        // A stateless bot (the Rules Owner) keeps nothing from one task to the next: a task resumes only its own session, and a
        // chat turn (no task) starts a new session each time and saves none (crate::continuity::stateless).
        let stateless = crate::continuity::stateless(&config);
        let voice_call = attempt["message"]["sender_id"] == "keeper"
            && attempt["message"]["refs"]["live_meeting"]["voice_call"].is_string();
        let voice_reply = voice_call || config["voice_requires_subscription"] == true;
        let fresh_chat = voice_call || stateless_chat(&attempt);
        // A person's own Assistant chat runs in a copy of its own (crate::sessions::PersonalCopy): only an agy kept for
        // the room holds it past the turn (below, at release).
        let relationship = crate::sessions::relationship_claim(&attempt);
        let personal_claim = crate::sessions::personal_claim(&attempt) || relationship;
        let personal = personal_claim && !attempt["make_page"]["task"].is_object();
        let owner = format!("{bot}\n{key}");
        let effort = Some(text_of(&config["reasoning_effort"])).filter(|e| !e.is_empty());
        let model = Some(text_of(&config["model"])).filter(|m| !m.is_empty());
        let mut execution_path: PathBuf = crate::sessions::local_path(&self.config, &bot, &config);
        let mut vault = Vault::default();
        // A canceled turn drops its scratch before the vault can return its UID.
        let mut place: Option<crate::sessions::Place> = None;
        let mut skipped: Vec<String> = vec![];
        #[cfg(test)]
        {
            vault.relay = tests::RUN_RELAY.with(|relay| relay.borrow_mut().take());
        }
        let mut env: Env = Env::new();
        let burst_repository = attempt["burst_repository"].as_str().map(str::to_owned);
        let mut burst_checkout = None;
        let mut base_env: Option<Env> = None;
        let mut host: Option<Host> = None;
        let mut receivers = Vec::new();
        let (mut thread, mut turn): (Option<String>, Option<String>) = (None, None);
        let mut drove = Drove::interrupted();
        let mut fresh: Option<Fresh> = None;
        let mut redactor: Option<Arc<Redactor>> = None;
        let mut voice_scope = None;
        let mut capture: Option<Arc<crate::capture::Capture>> = None;
        let mut started_at = String::new();
        let mut memory_before = String::new();
        let mut segments: Vec<Segment> = vec![];
        let mut carried: BTreeMap<String, Value> = BTreeMap::new();
        let mut auth_rejected: Option<(String, String)> = None;
        let mut selected: Option<Profile> = None;
        let mut subscription_unavailable: Option<Value> = None;
        let mut fallback: Option<String> = source_resume.as_ref().map(|s| s.harness.clone());
        let mut source_saved = source_resume.clone();
        // How this turn's session began: resumed, or new and why (crate::continuity). Sent with the result.
        let mut session: Option<crate::continuity::Session> = None;
        // What the prompt this turn sent did with the task's notes lists (crate::prompt::notes_sent), for the result.
        let mut notes_report: Option<Value> = None;
        // The prompt a resumed session's replacement is given if the saved one turns out to be missing: its notes
        // report replaces the resumed prompt's then.
        let mut replacement_text: Option<String> = None;
        // A turn that ran in a side session (a task-model fallback) never saves its thread over the conversation's own:
        // it keeps its own, per model, under `side_conv` (crate::continuity::side_session).
        let mut side_run = false;
        // The server holds the bot's own login after a usage limit and let this turn through for its fallback
        // (backend/execution.py login_refusal): when the hold ends. The held login is never tried.
        let paid_by = attempt["attempt_credential_required"] == true
            || crate::env::model_exit_entry(&attempt).is_some();
        let held = Some(text_of(&config["primary_held"])).filter(|u| !u.is_empty() && !paid_by);
        let (mut unavailable, mut prepared) = (false, false);
        let token = text_of(&attempt["token"]);
        let refs = attempt["message"]["refs"].clone();
        // The thread a turn the model's capacity stopped after it acted left to continue (backend/execution.py
        // capacity_continuation): only that thread, on the bot's own login, takes it; never a fallback or a fresh one.
        let continuing = text_of(&attempt["continue_thread"]);
        // A job the server released warm names the bot's latest session on this computer (lanes::FORK_SESSION): a
        // turn that would start a brand-new thread starts it on a fork of that one instead, which is left as it was.
        let fork_thread = text_of(&attempt["fork_thread"]);
        // A job the server releases as a run of its own (lanes::FRESH_SESSION) starts a new thread too, never resuming the
        // conversation's saved one.
        let fresh_session = truthy(attempt.get("fresh_session"));
        // Either makes a release run: it never resumes the conversation's saved session. In a conversation that has one
        // (the bot's room) the run is one-off and is never saved over it, so the room's long-lived session stays the one
        // its next ordinary turn resumes; in one that has none (a routine's new task) its thread is that conversation's
        // first session and is kept like any other. Set once the turn's kind is known.
        let mut release_run = false;
        let mut one_off = false;
        let mut uses: Vec<String> = vec![runtime.clone()];
        if let Some(hop) = crate::fallback::configured(&config) {
            uses.push(hop.runtime);
        }
        crate::harness_tools::turn_runtimes(&aid, &uses);

        // A hub that granted the turn its place at the claim says so (`start_reserved`, backend start_places.admit):
        // the place is kept, not asked for again a moment later. An older hub omits it and is asked, as before.
        if attempt.get("start_reservation_seconds").is_some()
            && truthy(attempt.get("start_reserved"))
        {
            *flags.granted.lock().unwrap() = Some(Instant::now());
        }
        // Where no harness is allocated before `started` (Claude), an ask before it is kept too.
        let late_allocation = allocates_at_spawn(&runtime);
        let mut ran: Result<(), Fail> = async {
            // Every harness this runner runs is its own runtime (crate::readiness::unsupported): a pair from a server
            // that has not moved it (runtime gemini, harness antigravity) would start the wrong CLI on its model.
            let harness = text_of(&config["harness"]);
            if !harness.is_empty() && harness != runtime {
                return Err(Fail::runtime(format!(
                    "This computer runs the {harness} harness as runtime {harness}, not {runtime}: update the server, then run the turn again"
                )));
            }
            self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?;
            // Pin the home before preparation: a server upgrade or a local edit cannot move a fallback to another account.
            selected = self.turn_profile(&attempt)?;
            // A lane runs one turn at a time. A main-lane turn holds the bot's checkout for the whole turn; a task
            // lane works in its own worktree and takes the checkout only to refresh it (sessions.rs).
            let lanes = self.during_drain(&aid, self.pre_start_lock(&attempt, &flags, async {
                self.enter_lanes(&attempt, &flags.lost).await.map_err(Fail::runtime)
            })).await?;
            if let Some(repository) = &burst_repository {
                if !crate::readiness::burst_checkout_ready(&lanes.main_path, repository).await {
                    burst_checkout = Some("mismatch");
                    self.events.ask(&["heartbeat"]);
                    return Err(Fail::runtime("The prepared Burst checkout is no longer available"));
                }
            }
            let p = place.insert(lanes);
            execution_path = p.main_path.clone();
            // Lanes taken within PRE_START_GRACE kept the place; a longer wait gave it back and asks again.
            self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?;
            // A turn that will run Claude or Codex reads its company skills while it is placed (company_skills::early);
            // dropped unused if it runs on anything else.
            let mut early_skills = (held.is_none() && matches!(runtime.as_str(), "claude" | "codex"))
                .then(|| crate::company_skills::early(&self.client, &self.state.directory, &aid, &bot));
            segments.push(Segment {
                meter: Meter::default(),
                config: config.clone(),
                profile: selected.as_ref().map(|p| p.name.clone()),
                billing: self.billing(&runtime, selected.as_ref()),
                // The company subscription is set below, once the turn is placed on it.
                subscription: None,
            });
            let ctx = EnvContext { url: &self.config.url(), projects_dir: &self.config.projects_dir(), state_dir: &self.state.directory };
            // Only the Gateway and harnesses that can sign in without the shared home can use a leased UID.
            let harness = crate::harness_tools::caps(&runtime);
            let separation = crate::gateway_relay::separation();
            let isolated = uses_turn_user(&harness, crate::hosts::pi::is_gateway(model.as_deref()), crate::turn_users::available(), separation);
            if isolated {
                // The user and relay this conversation's kept pi runs with (hosts/pi.rs Pool), when it has one.
                // Only a turn that stays on the kept pi takes it: reclaim removes it from the pool, so any other turn
                // would drop its lease. Left in the pool, idle eviction releases it the normal way.
                // A fresh stateless chat turn reclaims no kept pi: it starts its own (crate::continuity::stateless).
                let kept = if runtime == "pi" && !fresh_chat && !personal { self.pi.reclaim(&owner) } else { None };
                if let Some(held) = kept {
                    (vault.turn_user, vault.relay) = (held.user, held.relay);
                } else {
                    let taken = self.during_drain(&aid, self.take_turn_user(&attempt, &flags, crate::turn_users::Lease::take)).await;
                    vault.turn_user = Some(taken.map_err(|e| self.lease_failed(&aid, e, &mut drove))?);
                }
            }
            // A hub that sends the retired meeting lane still scopes GitHub tokens to that turn.
            let own = if p.disposable && !personal_claim { crate::client::Client::new(&self.config.url(), &token, 10, 0).ok() } else { None };
            let own_tokens = crate::gitcred::TokenCache::new();
            let (client, tokens) = own.as_ref().map_or((&self.client, &*self.tokens), |c| (c, &own_tokens));
            // Three independent asks at once: the turn's credentials (over connections the runner keeps for them), its
            // GitHub token and its Gateway key. Each is applied below in the order it always was.
            let (built, granted, pinned) = tokio::join!(
                crate::env::turn_environment(&ctx, &attempt, &mut vault, &self.credentials),
                // A personal claim asks for the runner's GitHub token only to refresh a checkout (Make page has none).
                async {
                    if personal_claim && !p.has_checkout() {
                        Ok(json!({}))
                    } else {
                        tokens.get(client, json!({"bot": bot})).await
                    }
                },
                crate::gateway_relay::prefetch(&self.client, &attempt, separation),
            );
            if let Some(fields) = attempt.as_object_mut() {
                fields.remove("attempt_credential");
            }
            env = built.map_err(Fail::runtime)?;
            if relationship || attempt["make_page"]["task"].is_object() {
                // Captured in base_env too, so every fallback keeps the same disposable workspace.
                for key in ["HUB_WORKSPACE", "TICO_PROJECTS_DIR"] {
                    env.insert(key.into(), execution_path.display().to_string());
                }
            }
            // The subscription this bot runs on: Claude keys its login to HOME, so it is the turn's own environment,
            // the same one the host process and the turn's shell commands get.
            if let Some(p) = &selected {
                env = p.environment(&runtime, &env);
            }
            // This computer's company subscription for the runtime signs it in instead (backend/model_subscriptions.py),
            // when it will run: a held login's turn goes to its fallback, which is signed in when it starts.
            if held.is_none() {
                let placed = crate::model_subscriptions::start(&mut vault.subscriptions, &runtime, &mut env)
                    .map_err(Fail::runtime)?;
                vault.values.extend(placed);
            }
            if paid_by && crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime).is_none() {
                return Err(Fail::runtime(crate::env::PAYER_UNAVAILABLE));
            }
            if let (Some(d), Some(s)) = (crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime), segments.last_mut()) {
                s.billing = d.billing;
                // The turn signs in with it only when it was started with it (above): a held login's turn does not.
                if held.is_none() {
                    s.subscription = Some(d.id.clone());
                }
            }
            if voice_reply && (held.is_some()
                || voice_call && !crate::harness_tools::caps_of(&config).voice_session
                || !crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime)
                    .is_some_and(|plan| plan.billing == "subscription")) {
                return Err(Fail::runtime("Voice requires a company subscription for its model"));
            }
            // A personal claim (a person's own Assistant chat, a Make page one included) is given no git credentials
            // at all: no credential socket, nothing in the turn's environment. The runner's own token only refreshes
            // the checkout before its copy is made (`refresh_env`).
            let socket_path = if personal_claim { None } else { self.socket.as_ref().map(|s| {
                match &own {
                    Some(client) => s.register_as(&token, &bot, client.clone()),
                    None => s.register(&token, &bot),
                }
                s.path.clone()
            }) };
            if let Some(p) = &socket_path {
                env.insert(crate::gitcred::SOCKET_ENV.into(), p.display().to_string());
            }
            let refresh_env = crate::gitcred::for_turn(&mut env, granted, &bot, socket_path.as_deref(), &self.state.directory, personal_claim);
            let hop_runtime = crate::fallback::configured(&config).map(|h| h.runtime);
            for keyed in std::iter::once(runtime.as_str()).chain(hop_runtime.as_deref()) {
                if crate::model_subscriptions::for_runtime(&vault.subscriptions, keyed).is_some() {
                    continue;   // signed in with the company subscription, never the computer's key
                }
                if attempt["local_model_keys_only"] == true && self.sign_in.team_key_only(keyed) {
                    continue;
                }
                if let Some((name, key)) = self.turn_key(keyed, selected.as_ref()) {
                    if env.get(&name).is_none_or(|v| v.is_empty()) {
                        env.insert(name, key);
                    }
                }
            }
            // The Gateway's key stays with this runner: the turn gets a relay and a token good for this turn only.
            if let Err(why) = crate::gateway_relay::hand_to_turn_with(&self.client, &attempt, &mut env, &mut vault, separation, pinned).await {
                // A failed turn whose error carries its code: the server settles it unstarted (`not_isolated`), so it
                // is said once and not retried.
                let _ = self.state.append(&aid, "error", &json!({"error": why}));
                drove.outcome = "failed".into();
                drove.reply = why.clone();
                drove.retryable = !why.contains("(not_isolated)");
                return Err(Fail::runtime(why));
            }
            if crate::turn_limits::active() {
                // Names this attempt's harness scopes, so a kill at the limit is told as such (crate::turn_limits).
                // Before base_env: a fallback hop's harness is this attempt's too.
                env.insert(crate::turn_limits::SCOPE_ENV.into(), crate::turn_limits::scope_key(&aid));
            }
            base_env = Some(env.clone());
            let turn_identity = vault.for_model(&mut env, model.as_deref(), isolated).map_err(Fail::runtime)?;
            vault.model_exit_environment(&self.state.directory, &mut env).map_err(Fail::runtime)?;
            let codex_login = crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime)
                .and_then(|d| d.codex_external().map(|tokens| (tokens, d.id.clone(), d.revision)));
            if codex_login.is_some() {
                env.retain(|key, _| key == "CODEX_HOME" || !crate::env::competing_codex_env(key));
            }
            if relationship {
                // The model's normal identity can use the directory. The attempt owns its lifetime.
                if let Some((uid, gid)) = turn_identity.or_else(crate::isolation::identity) {
                    std::os::unix::fs::lchown(&execution_path, Some(uid), Some(gid))
                        .map_err(|e| Fail::runtime(format!("cannot hand over relationship scratch directory: {e}")))?;
                }
            }
            let pairs: Vec<(String, String)> = env.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
            // Always a masker, even with no secrets yet: a website login typed mid-turn (browser/) is added to it.
            redactor = Some(redact::for_turn(&pairs, &vault.values).unwrap_or_else(|| Arc::new(Redactor::new(&[]))));
            if let Some(s) = &self.socket {
                let r = redactor.get_or_insert_with(|| Arc::new(Redactor::new(&[]))).clone();
                s.set_redactor(&token, r);
            }
            if let Some(r) = &redactor {
                redact::register(&aid, r.clone());
            }
            if crate::capture::wanted(&config) {
                // Opened only once the turn's secrets are registered: every frame is scrubbed as it is written.
                capture = crate::capture::Capture::open(&self.state.directory, &aid)
                    .map_err(|e| log(&format!("Tico runner: {bot}: could not open the stream capture: {e}")))
                    .ok();
            }
            if let Some(p) = &selected {
                // A thread begun on one login is never resumed on another.
                conv = format!("{conv}:profile:{}:{}", p.name, p.binding());
            }
            if let Some(d) = crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime) {
                // nor across the computer's login and its subscriptions; one Claude plan's thread resumes on another
                legacy_conv = d.legacy_binding().map(|old| format!("{conv}{old}"));
                if let Some(b) = d.binding() {
                    conv.push_str(&b);
                }
            }
            let start_attempt = attempt.clone();
            mark("prepared", &aid);
            // The turn's refreshes share their fetches (crate::fetch_fresh): a repository fetched a moment ago by this
            // turn is not fetched again for its worktree, and a chat turn starts on the runner's fetch from moments ago.
            let chat = crate::sessions::chat_refresh(p, &attempt);
            let place_env = refresh_env.as_ref().unwrap_or(&env);
            let placed = crate::fetch_fresh::in_turn(&aid, chat, async {
                if p.has_checkout() {
                    // A returning bot's old clone is caught up to GitHub once per placement (crate::placement).
                    crate::placement::catch_up(&bot, &attempt["generation"], &execution_path, place_env).await;
                    // A checkout with no upstream yet: give its history a home first (service.py prepare_history), and
                    // run no turn on a copy that shares no history with GitHub's.
                    // A personal claim publishes nothing, the shared checkout's history included.
                    let (published, detail) = if personal_claim {
                        ("skipped", String::new())
                    } else {
                        self.publish_before_start(&start_attempt, &flags, &bot, &execution_path, place_env).await?
                    };
                    if published == "failed" && detail.contains("unrelated history") {
                        return Err(Fail::runtime(format!("this computer's copy of {bot} shares no history with GitHub ({detail}); no turn runs on it")));
                    }
                    // A task refresh that may push product files asks the hub first: a push cannot be taken back.
                    if !p.task.is_empty()
                        && !p.disposable
                        && (crate::product_files::unpushed(&bot)
                            || crate::product_files::refresh_due(&bot, &attempt["config"]))
                    {
                        Box::pin(self.during_drain(&aid, self.wait_start_place(&start_attempt, &flags))).await?;
                    }
                    let refresh = async {
                        self.refresh_checkout(p, &mut attempt, place_env).await.map_err(Fail::runtime)?;
                        Ok(())
                    };
                    if p.task.is_empty() {
                        refresh.await?;
                    } else {
                        // A task refresh can wait on the shared git lock before pushing product files.
                        self.pre_start_lock(&start_attempt, &flags, refresh).await?;
                    }
                }
                mark("refreshed", &aid);
                // Task placement can wait for git, retry its worktree, then wait indefinitely for the checkout.
                // Keep the delivery lease and all lane/checkout locks, but hold no start place during that wait.
                self.pre_start_lock(&start_attempt, &flags, async {
                    self.place_turn(p, &mut attempt, place_env, &flags.lost).await.map_err(Fail::runtime)
                }).await
            }).await?;
            conv.push_str(placed);
            if let Some(old) = legacy_conv.as_mut() {
                old.push_str(placed);
            }
            if source_resume.is_some() {
                // Save and lookup share the actual login binding and confirmed checkout placement.
                conv = crate::source_resume::scope(&attempt, selected.as_ref(), p.session_path.is_some());
                legacy_conv = None;
            }
            mark("placed", &aid);
            execution_path = p.execution_path.clone();
            if personal_claim {
                // Nothing to push with, ambient credentials included (crate::gitcred::without_credentials); a copy is
                // its whole workspace (crate::sessions::PersonalCopy).
                for e in std::iter::once(&mut env).chain(base_env.as_mut()) {
                    crate::gitcred::without_credentials(e);
                    if p.personal {
                        for key in ["HUB_WORKSPACE", "TICO_PROJECTS_DIR"] {
                            e.insert(key.into(), execution_path.display().to_string());
                        }
                    }
                }
            }
            // The instruction file the harness loads by itself, AGENTS.md with Tico's standing section, before the
            // turn starts (crate::instructions): an older AGENT.md and state.md are moved over in one commit.
            let app = self.names().await.app;
            match crate::instructions::ensure(&execution_path, &env, &app, stateless).await {
                Ok(true) => log(&format!("Tico runner: {bot}: brought its instruction file up to date ({})", crate::instructions::FILE)),
                Ok(false) => {}
                Err(e) => log(&format!("Tico runner: {bot}: could not bring its instruction file up to date: {e}")),
            }
            // git off the async threads: it can take a moment on a large checkout.
            memory_before = {
                let path = execution_path.clone();
                tokio::task::spawn_blocking(move || redact::head(&path)).await.unwrap_or_default()
            };
            if redactor.is_some() {
                started_at = memory_before.clone();
            }
            let mut cleared = false;
            self.state.fence_session(&bot, &conv, session_fence)?;
            if let Some((conversation_id, epoch)) = clear_epoch(&attempt, &key) {
                // A person cleared a chat (or a settings change reset the bot's sessions): a new provider thread, told
                // only what came after the clear. A Hub that sends no epoch keeps today's resume.
                if self.state.epoch_moved(&bot, &conversation_id, &conv, epoch)? {
                    log(&format!("Tico runner: {bot}: session cleared in Tico; starting a new {runtime} thread"));
                    cleared = true;
                }
            }
            // Task-model turns on another runtime are absent from the bot runtime's older thread. A server-marked
            // task-model fallback runs in a side session of its own, started from the task's checkpoint (prompt()
            // supplies it), and never touches the thread this runtime saved: the turns that use that thread resume it.
            side_run = key.starts_with("task:") && truthy(config.get("task_model_fallback"));
            // The side session is kept apart from the conversation's own, one per model: the task's next fallback turn
            // on the same model resumes it, so its prompt cache is read again instead of written anew.
            let side_conv = crate::continuity::side_session(&conv, model.as_deref().unwrap_or_default());
            let binding_changed = source_resume.as_ref().is_some_and(|s|
                s.profile != selected.as_ref().map_or("", |p| p.name.as_str()) || s.epoch != clear_epoch(&attempt, &key));
            release_run = (fresh_session || !fork_thread.is_empty()) && continuing.is_empty() && !side_run && !fresh_chat;
            if release_run {
                let adopted = if conv == key { adopted_key(&key) } else { legacy_conv.clone() };
                one_off = self.state.session(&bot, &conv, &runtime)?.is_some()
                    || match adopted {
                        Some(old) => self.state.session(&bot, &old, &runtime)?.is_some(),
                        None => false,
                    };
            }
            // Legacy keys only hold threads from before computer fences were tracked.
            let can_adopt = session_fence.unwrap_or_default() == 0 && !(side_run || binding_changed || fresh_chat || release_run);
            let mut previous = if binding_changed || fresh_chat || release_run {
                None
            } else {
                self.state.session(&bot, if side_run { &side_conv } else { &conv }, &runtime)?
            };
            if previous.is_none() && can_adopt && conv == key {
                // The first native-threads turn of a root resumes the thread its conversation had (adopted_key).
                if let Some(old) = adopted_key(&key) {
                    previous = self.state.session(&bot, &old, &runtime)?;
                    if let Some(thread) = previous.as_ref() {
                        self.state.save_session(&bot, &key, &runtime, thread)?;
                    }
                }
            }
            if previous.is_none() && can_adopt {
                // A Claude plan's thread an older runner saved under the plan's own key is taken over once, unless a
                // Clear (or a person's change of sign-in) moved its epoch since.
                if let Some(old) = legacy_conv.as_deref() {
                    let moved = match clear_epoch(&attempt, &key) {
                        Some((conversation_id, epoch)) => self.state.epoch_moved(&bot, &conversation_id, old, epoch)?,
                        None => false,
                    };
                    if !moved {
                        previous = self.state.session(&bot, old, &runtime)?;
                        if let Some(thread) = previous.as_ref() {
                            self.state.save_session(&bot, &conv, &runtime, thread)?;
                        }
                    }
                }
            }
            let (limit, limit_name) = self.run_deadline(&aid, &config, vault.relay.as_ref())?;
            prepared = true;
            if held.is_some() {
                return Ok(()); // the fallback takes the turn below; this harness never starts
            }
            // A saved thread that cannot be resumed or compacted is left for a new one, told only what the room said
            // since its last turn. It is forgotten only once the new one is up and saved (Fresh): a turn that fails
            // before then leaves it, so its retry starts from the same seed.
            let mut since: Option<String> = None;
            let mut left: Option<String> = None;
            let (tx, rx) = self.attempt_events(&aid, redactor.clone());
            receivers.push((tx.clone(), rx));
            let rx = &mut receivers.last_mut().unwrap().1;
            let own = tx.clone();
            // Every turn's checkouts get their own groups, so a leased turn of another bot cannot enter them; a leased
            // turn is given exactly these (crate::checkout_groups).
            if !relationship {
                let paths = p.granted_paths();
                let gids = crate::checkout_groups::gate(paths.clone()).await;
                if let Some((uid, _)) = turn_identity {
                    crate::checkout_groups::grant(uid, &gids);
                    self.turn_git(&mut vault, &mut env, &paths, !personal_claim)?;
                    crate::turn_users::share_workspace(paths).await.map_err(Fail::runtime)?;
                }
            }
            if personal_claim {
                crate::gitcred::without_credentials(&mut env);
            }
            // The ask before a harness is allocated. Claude allocates at its spawn, after `started`.
            if late_allocation {
                self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?;
            } else {
                self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
            }
            // A relationship turn keeps its Antigravity conversation records with its execution, removed with it.
            let made = if runtime == "antigravity" && relationship {
                Host::Antigravity(AntigravityHost::new(
                    &execution_path.join(".antigravity"),
                    vec![crate::harness_tools::executable_for("antigravity")],
                    tx,
                    self.keeper.clone(),
                ))
            } else {
                self.make_host(&bot, &runtime, &env, selected.as_ref(), tx)?
            };
            let made = match (made, codex_login) {
                (Host::Codex(h), Some((login, id, revision))) => {
                    let url = vault.model_exit.as_ref().map(|exit| exit.url.as_str());
                    Host::Codex(h.with_plan(&login, Some((&id, revision)), url, &execution_path)?)
                }
                (host, _) => host,
            };
            // A thread's Codex app-server is kept between its turns (crate::keeper) when nothing in it is this turn's
            // alone: not a fresh stateless chat, a relationship turn or a one-off thread, a fallback's turn (a task
            // model's side session, or a turn going on in the harness it fell back to), a voice call, a Model exit or
            // Gateway relay, or a leased user. The hub claims and completes each turn as before; only the process goes on.
            let made = match made {
                Host::Codex(h)
                    if !fresh_chat
                        && !relationship
                        && !one_off
                        && !side_run
                        && source_resume.is_none()
                        && !voice_call
                        && vault.model_exit.is_none()
                        && vault.relay.is_none()
                        && vault.turn_user.is_none() =>
                {
                    Host::Codex(h.with_keeper(self.keeper.clone())?)
                }
                host => host,
            };
            let h = host.insert(made);
            if voice_call && matches!(h, Host::Codex(_)) {
                let call_id = text_of(&refs["live_meeting"]["voice_call"]);
                let job = text_of(&attempt["job_id"]);
                let scope = format!("call-voice:{call_id}:{job}:{conv}");
                previous = self.state.session(&bot, &scope, &runtime)?;
                voice_scope = Some(scope);
            }
            h.track_allocation(flags.harness_allocated.clone());
            h.set_attempt(&aid, redactor.clone());
            if let Some(c) = &capture {
                h.set_capture(c);
            }
            // A Codex host the keeper may hold starts once its settings say whether the thread's kept one will do.
            let deferred = matches!(&*h, Host::Codex(c) if c.keeps());
            if !deferred {
                h.start().await?;
                mark("harness_started", &aid);
            }
            // The bot's company skills, in a folder of this turn's own that Claude is given with --add-dir and Codex as
            // its extra skill root. A failure runs the turn without them.
            let company_skills = if matches!(h, Host::Claude(_) | Host::Codex(_)) {
                crate::company_skills::prepare_with(&self.client, &self.state.directory, &aid, &bot, early_skills.take()).await
            } else {
                None
            };
            drop(early_skills.take());
            mark("skills_ready", &aid);
            let settings = Settings {
                identity: turn_identity,
                cwd: execution_path.display().to_string(),
                model: model.clone(),
                effort: effort.clone(),
                env: env.clone(),
                model_exit: vault.model_exit.is_some(),
                slug: bot.clone(),
                compact_at: config.get("compact_at").cloned().unwrap_or(Value::Null),
                gateway_inputs: config.get("gateway_inputs").cloned().unwrap_or(Value::Null),
                add_dirs: crate::company_skills::with_dir(p.add_dirs.clone(), company_skills.as_deref()),
                company_skills: company_skills.as_ref().map(|d| d.display().to_string()),
                mcp_servers: self.mcp_servers(&aid, &execution_path, &env, &vault, &runtime),
                background_wait: hosts::background_wait(&config),
                require_existing_session: !continuing.is_empty(),
                memory_dir: crate::instructions::memory_dir(&execution_path, stateless || p.disposable),
                output_style: hosts::output_style(&config),
                verbosity: hosts::verbosity(&config),
                plan_home: crate::model_subscriptions::plan_home(&vault.subscriptions, &runtime),
            };
            if deferred {
                let login = crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime)
                    .map(|d| (d.id.as_str(), d.revision));
                let kept = match &*h {
                    Host::Codex(c) => c.take_kept(previous.as_deref(), &settings, login).await,
                    _ => None,
                };
                match kept {
                    Some(kept) => {
                        // The turn goes on in the kept app-server: the plan login it refreshes in its own home is this
                        // turn's to send back (model_subscriptions::go_on_in). One that dies from now on is a crash, as
                        // a process started for the turn would be.
                        if let Some(home) = kept.own_home() {
                            crate::model_subscriptions::go_on_in(&mut vault.subscriptions, &runtime, &home);
                        }
                        *h = Host::Codex(kept);
                    }
                    None => h.start().await?,
                }
                mark("harness_started", &aid);
            }
            let mut resumed = false;
            let moved_session = previous.is_none() && session_fence.is_some_and(|f| f > 0)
                && !cleared && !binding_changed && !fresh_chat && !release_run && continuing.is_empty();
            if side_run && previous.is_none() {
                session = Some(crate::continuity::Session::new(crate::continuity::FALLBACK_SIDE, None));
            } else if let Some(prev) = &previous {
                // Be very reluctant to start a new session: a refusal is retried once, and only a thread this
                // computer does not have, or a second refusal, gives it up. One whose transcript the provider refused
                // (continuity::transcript_refused, after a move to another plan) is not tried again.
                let refused = self.state.repo_rules(&crate::continuity::refused_key(prev), None)?.as_deref() == Some("1");
                let tried = if refused {
                    Err((false, crate::continuity::TRANSCRIPT_REFUSED.to_string()))
                } else {
                    self.resume_saved(h, prev, &settings, &attempt, &flags, late_allocation).await
                };
                match tried {
                    Ok(t) => {
                        session = Some(if t != *prev && matches!(h, Host::Codex(_)) {
                            left = Some(prev.clone());
                            crate::continuity::Session::new(crate::continuity::FORKED, None)
                        } else {
                            crate::continuity::Session::resumed()
                        });
                        thread = Some(t);
                        resumed = true;
                    }
                    Err((missing, error)) => {
                        let why = if missing { crate::continuity::NOT_FOUND } else { crate::continuity::RESUME_FAILED };
                        // A side session that cannot be resumed is simply begun again, from the task's checkpoint.
                        session = Some(if side_run {
                            crate::continuity::Session::new(crate::continuity::FALLBACK_SIDE, None)
                        } else {
                            crate::continuity::Session::new(why, Some(error))
                        });
                    }
                }
                // The turn after a failed one for prompt-too-long: compact the saved thread first (one-shot flag). A
                // continuation compacts only the thread it continues; another one is left as it is for CONTINUE_LOST.
                let other = !continuing.is_empty() && prev != &continuing && thread.as_deref() != Some(continuing.as_str());
                if resumed && !voice_call && !other && truthy(config.get("compact_first")) && !truthy(refs.get("command")) {
                    let th = thread.clone().unwrap_or_default();
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                    match self.compact_saved(&aid, h, &th, effort.as_deref(), &runtime, rx, segments.last_mut().map(|s| &mut s.meter)).await {
                        Ok(()) => session = Some(crate::continuity::Session::compacted()),
                        Err(error) => {
                            resumed = false;
                            thread = None;
                            session = Some(crate::continuity::Session::new(crate::continuity::COMPACT_FAILED, Some(error)));
                        }
                    }
                }
                if !resumed {
                    left = Some(prev.clone());
                    if !side_run {
                        since = self.state.cursor(prev, None)?;
                    }
                }
            } else {
                let why = if release_run { crate::continuity::FRESH } else if moved_session { crate::continuity::NOT_FOUND } else { crate::continuity::NONE_SAVED };
                session = Some(crate::continuity::Session::new(why, None));
            }
            if thread.is_none() {
                if late_allocation {
                    self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?;
                } else {
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                }
                // A capacity continuation must acknowledge its lost thread so the server holds it for review,
                // without creating or saving a replacement session before that acknowledgement.
                // A one-off thread the server named a session for starts on a fork of it.
                let fork = release_run && !fork_thread.is_empty();
                thread = Some(if !continuing.is_empty() {
                    continuing.clone()
                } else if fork {
                    let (th, forked) = h.start_thread_forked(&bot, &settings, &fork_thread).await?;
                    if forked {
                        session = Some(crate::continuity::Session::new(crate::continuity::FORKED, None));
                    }
                    th
                } else {
                    h.start_thread(&bot, &settings).await?
                });
            }
            let th = thread.clone().unwrap();
            self.note_session(&aid, &bot, session.as_ref());
            // A new thread on a host that says when its session is up is kept only then (Fresh): until it is, the
            // thread it replaces stays this conversation's, here and on the task, so a session that never comes up
            // leaves the next turn the old one.
            fresh = ((!resumed || left.is_some()) && !side_run && !one_off && continuing.is_empty() && !fresh_chat && h.confirms_threads()).then(|| Fresh {
                bot: bot.clone(),
                conversation: conv.clone(),
                runtime: runtime.clone(),
                aid: aid.clone(),
                told: if thread_updates() { left.clone().or_else(|| previous.clone()).unwrap_or_else(|| th.clone()) } else { th.clone() },
                left: left.clone(),
                confirmed: Mutex::new(None),
                source: None,
            });
            if fresh.is_none() && !side_run && !one_off && continuing.is_empty() && !fresh_chat {
                self.state.save_session(&bot, &conv, &runtime, &th)?;
                if let Some(old) = left.as_deref().filter(|old| *old != th) {
                    self.state.forget_session(&bot, &conv, &runtime, old)?;
                }
            }
            // A turn a company plan signs in (placed above, not held) never reads the computer's own login, so that
            // login's age is no reason to wait for the cold sign-in path.
            let plan_signs_in = held.is_none() && crate::model_subscriptions::for_runtime(&vault.subscriptions, &runtime).is_some();
            let cold = cold_sign_in(&runtime, selected.as_ref(), plan_signs_in);
            let mut cold_guard = if cold { Some(self.during_drain(&aid, self.wait_cold_start(&attempt, &flags)).await?) } else { None };
            if flags.lost.load(Ordering::SeqCst) || Instant::now() >= *flags.deadline.lock().unwrap() {
                return Err(Fail::runtime("Lease expired while preparing runtime"));
            }
            unstopped(&flags)?;
            // `started` asks the hub's same admission (start_places.reserve): a place kept from moments ago is not asked
            // for again just before it.
            if !cold { self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?; }
            // Acknowledge before execution. Any later crash is explicitly uncertain.
            let active = self.active.lock().unwrap().len();
            // The thread the task has until the new one is confirmed (Fresh::told).
            let told = fresh.as_ref().map_or(th.as_str(), |f| f.told.as_str());
            let mut started = crate::perf::with_snapshot(json!({"thread_id": told}), active).await;
            if flags.harness_allocated.load(Ordering::SeqCst) { started["harness_allocated"] = json!(true); }
            let mut start_try = 0;
            while !self.acknowledge_start(&aid, &flags, &started, start_try).await? {
                drop(cold_guard.take());
                start_try += 1;
                self.during_drain(&aid, self.after_start_wait(start_try)).await?;
                if cold {
                    cold_guard = Some(self.during_drain(&aid, self.wait_cold_start(&attempt, &flags)).await?);
                } else {
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                }
            }
            // Only now, started, does a kept app-server's token file hold this turn's token.
            if let Host::Codex(c) = &*h {
                c.lend_started(&settings)?;
            }
            if !continuing.is_empty() && (!resumed || (th != continuing && previous.as_deref() != Some(continuing.as_str()))) {
                // Started, so the server holds it for review rather than queueing it again; no prompt was sent.
                return Err(Fail::runtime(CONTINUE_LOST));
            }
            if voice_call {
                self.unpaced.lock().unwrap().insert(aid.clone());
                let d = Drive { limit_name: &limit_name, aid: &aid, host: h, thread: &th, effort: effort.as_deref(), limit, flags: &flags, wake: &wake, redactor: redactor.as_ref(), runtime: &runtime, bot: &bot, session: &key, fresh: None };
                let primer = voice::with_header(&text_of(&attempt["message"]["body"]), attempt["run_header"].as_str());
                let meeting = &attempt["message"]["refs"]["live_meeting"];
                let call_id = meeting["voice_call"].as_str().unwrap_or_default();
                let stamp = text_of(&meeting["notes_stamp"]);
                let segment = segments.last_mut().expect("the primary segment was added");
                self.during_drain(&aid, async {
                    tokio::time::timeout_at(d.limit.into(), async {
                        match (&*h, voice_scope.as_deref()) {
                            (Host::Claude(claude), _) => {
                                self.claude_voice_session(&d, claude, call_id, &primer, stamp, &mut segment.meter).await?;
                                drove.outcome = "completed".into();
                            }
                            (Host::Codex(codex), Some(scope)) => {
                                let start = voice::Start { primer: &primer, call: call_id, notes_stamp: stamp, scope, resumed, replacing: previous.is_some() };
                                match self.codex_voice_session(&d, codex, rx, start, segment).await? {
                                    voice::End::Closed => {
                                        drop_session(&self.state, &bot, scope, &runtime, &th).await?;
                                        if let Some(old) = previous.as_deref().filter(|old| *old != th) {
                                            drop_session(&self.state, &bot, scope, &runtime, old).await?;
                                        }
                                        drove.outcome = "completed".into();
                                    }
                                    voice::End::Restart => drove.yielded = true,
                                }
                            }
                            _ => return Err(Fail::runtime("The voice session host is unavailable")),
                        }
                        Ok(())
                    }).await.map_err(|_| Fail::runtime(format!("Timeout: {}", d.limit_name)))?
                }).await?;
                return Ok(());
            }
            // A resumed thread that its harness moved to a new conversation after a turn's model work had begun
            // (Antigravity: Host::needs_history, kept in agy's own record beside the id) holds none of what came before:
            // it is told everything again, as a new one is, until a turn has completed with it.
            let refresh = resumed && h.needs_history(&th);
            let told = resumed && !refresh;
            // A resumed thread already holds the repo rules unless they changed since it was given them, or a
            // compaction first may have taken them out.
            let digest = p.rules_digest.clone();
            let compacted_first = session.as_ref().is_some_and(|s| s.why == Some(crate::continuity::COMPACTED));
            attempt["_repo_rules_changed"] = json!(!digest.is_empty() && (refresh || compacted_first || self.state.repo_rules(&th, None)?.as_deref() != Some(digest.as_str())));
            let names = self.names().await;
            let after = if told { self.state.cursor(left.as_deref().unwrap_or(&th), None)? } else { since.clone() };
            attempt["_stale_playbook"] = json!(crate::playbook::note(&crate::readiness::local_path(&self.config, &bot), &attempt));
            // The tools this turn calls through the Tico proxy, for their prompt line (crate::prompt `proxied_tools`).
            attempt["_proxied_tools"] = json!(vault.tools.iter().map(|t| json!({"name": t.name, "env": t.env, "url_env": t.url_env})).collect::<Vec<_>>());
            // A new session that replaces a saved one is given the room since the old one's last turn, its own replies
            // included; a resumed one that a side session ran after is given them too, and the task's checkpoint.
            // A resumed side session is given the same: the conversation's own session may have run since its last turn.
            let side_ran = resumed && (side_run || self.state.repo_rules(&crate::continuity::side_key(&th), None)?.as_deref() == Some("1"));
            let after_interrupt = resumed && self.state.repo_rules(&crate::continuity::interrupted_key(&th), None)?.as_deref() == Some("1");
            attempt["_replaced"] = json!(session.as_ref().is_some_and(|s| s.replaces()));
            attempt["_side_ran"] = json!(side_ran);
            // A resumed thread that still holds its standing instructions and its task, both unchanged, is given a
            // line for each instead (crate::prompt::build): only on a host that says when it compacts, and never when
            // anything since may have taken them out (a compaction, a side session, an interruption).
            // It must also have clear room before the harness compacts it, so this turn is unlikely to compact the
            // short form's standing lines away before it acts on them: its last turn's context and the whole prompt
            // are under 60% of Compact at. Should it compact anyway, the host gives the turn what it left out.
            let prompt_turn = !side_run && !truthy(refs.get("command")) && !truthy(refs.get("goal_action")) && h.reports_compaction();
            let last_context = self.state.repo_rules(&crate::continuity::context_key(&th), None)?.and_then(|c| c.parse::<i64>().ok());
            // A stateless bot gets its whole prompt each turn: the short form points at state.md, which it does not keep.
            // A task-model fallback's side session is given its whole prompt each turn but for the notes lists, which it
            // holds as a primary session does: the turns between are the primary's, and take nothing out of it.
            let notes_turn = prompt_turn
                || (side_run && !truthy(refs.get("command")) && !truthy(refs.get("goal_action")) && h.reports_compaction());
            let notes_seen = || -> Result<(String, String), Fail> {
                let notes = self.state.repo_rules(&crate::continuity::notes_key(&th), None)?.unwrap_or_default();
                let (pipeline_notes, stage_notes) = notes.split_once('\n').unwrap_or_default();
                Ok((pipeline_notes.to_string(), stage_notes.to_string()))
            };
            let mut seen = if !stateless && prompt_turn && told && last_context.is_some() && !compacted_first && !side_ran && !after_interrupt {
                let (pipeline_notes, stage_notes) = notes_seen()?;
                crate::prompt::Seen {
                    standing: self.state.repo_rules(&crate::continuity::standing_key(&th), None)?.unwrap_or_default(),
                    task: self.state.repo_rules(&crate::continuity::task_key(&th), None)?.unwrap_or_default(),
                    pipeline_notes,
                    stage_notes,
                }
            } else if !stateless && side_run && notes_turn && told && last_context.is_some() && !compacted_first && !after_interrupt {
                let (pipeline_notes, stage_notes) = notes_seen()?;
                crate::prompt::Seen { pipeline_notes, stage_notes, ..Default::default() }
            } else {
                crate::prompt::Seen::default()
            };
            // Until this turn completes with no compaction, the thread may not hold what it is given, repo rules included.
            for key in [th.clone(), crate::continuity::standing_key(&th), crate::continuity::task_key(&th), crate::continuity::notes_key(&th), crate::continuity::context_key(&th)] {
                self.state.repo_rules(&key, Some(""))?;
            }
            // What the standing lines tell the bot to read, and who reads them: a change to either sends them again.
            let agent = match crate::regular_file::read(crate::instructions::path(&execution_path).unwrap_or_else(|| execution_path.join(crate::instructions::FILE)), crate::regular_file::CONTENT) {
                Ok(bytes) => crate::gitrun::sha256_hex(&bytes),
                Err(_) => {
                    // A failed hash (including a symlink) cannot establish that the rules are unchanged.
                    seen.standing.clear();
                    String::new()
                }
            };
            let context = format!("{runtime} {} {agent}", text_of(&config["model"]));
            // The first turn under a native-threads key (none saved, nothing to adopt, not a Clear): the old `bot` thread
            // is not carried into it, so it is given the conversation's latest messages instead.
            let first_turn = previous.is_none() && !cleared && !binding_changed && !side_run && !fresh_chat && continuing.is_empty()
                && first_turn_key(&key);
            let replay = if moved_session {
                crate::fallback::moved_turn_pack(&attempt, crate::fallback::REPLAY_TOKENS)
            } else if first_turn || refresh || (runtime == "antigravity" && truthy(attempt.get("_replaced"))) {
                // Also a new Antigravity conversation in place of one not on this computer: it holds nothing of the
                // conversation, and agy has no transcript of its own to carry over.
                crate::fallback::first_turn_pack(&attempt, crate::fallback::REPLAY_TOKENS)
            } else { String::new() };
            let mut built = crate::prompt::build(&attempt, &names, after.as_deref(), told, &replay, &seen, &context);
            if built.text != built.full && !crate::continuity::headroom(last_context, built.full.len(), config.get("compact_at").unwrap_or(&Value::Null)) {
                // Sized by the whole prompt: a compaction during the turn gives it the rest too.
                built = crate::prompt::build(&attempt, &names, after.as_deref(), told, &replay, &crate::prompt::Seen::default(), &context);
            }
            let mut tail = String::new();
            if let Some(note) = session.as_ref().and_then(|s| s.prompt_note(truthy(Some(&attempt["task"]["checkpoint"])), stateless)) {
                tail = format!("{tail}\n\n{note}");
            }
            if side_ran {
                let after = if side_run { crate::continuity::SIDE_RESUMED } else { crate::continuity::AFTER_SIDE };
                tail = format!("{tail}\n\n{after}");
            }
            if after_interrupt {
                tail = format!("{tail}\n\n{}", crate::continuity::AFTER_INTERRUPT);
            }
            if let Some(line) = crate::afterwatch::still_running(&bot, &key) {
                tail = format!("{tail}\n\n{line}");
            }
            let sent = if h.instructions(&th, &built.standing_lines) { &built.turn_text } else { &built.text };
            let prompt = crate::prompt::before_header(&attempt, sent, &tail);
            #[cfg(test)]
            tests::kill_kept_at(h).await;
            // A resumed session that turns out to be missing restarts as a new one under its id (hosts::Host::full_prompt),
            // given what a new session that replaces it is given: the repo rules, the checkpoint, the room since its
            // last turn with its own replies, and the new-session note. A new Antigravity conversation also gets the
            // conversation's history, as a fresh one does: agy has no transcript of its own to carry over.
            replacement_text = resumed.then(|| {
                let mut replacing = attempt.clone();
                replacing["_replaced"] = json!(true);
                replacing["_side_ran"] = json!(false);
                let replay = if runtime == "antigravity" {
                    crate::fallback::first_turn_pack(&replacing, crate::fallback::REPLAY_TOKENS)
                } else {
                    String::new()
                };
                replacement_prompt(&replacing, &names, after.as_deref(), &bot, &key, &replay)
            });
            h.full_prompt(&th, replacement_text.clone());
            h.compaction_refresh(&th, Some(built.restore.clone()).filter(|r| notes_turn && !r.is_empty()));
            // A compaction before this prompt (compact_first's own) is already accounted for above.
            let _ = h.compacted(&th);
            let _ = h.refreshed(&th);
            let t = if let Some(_one) = cold_guard {
                // Held only until the sign-in this turn triggers has landed, not for the length of the turn: the
                // others follow a few seconds behind, warm.
                let t = self.start_turn(&aid, &bot, h, &th, &prompt, effort.as_deref(), &refs, &attempt, &mut goal, &own).await?;
                let warm_by = Instant::now() + Duration::from_secs(CLAUDE_COLD_START_HOLD_S);
                while Instant::now() < warm_by && crate::profiles::claude_token_cold(selected.as_ref()) {
                    if self.stopping() || flags.lost.load(Ordering::SeqCst) {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(500)).await;
                }
                t
            } else {
                self.start_turn(&aid, &bot, h, &th, &prompt, effort.as_deref(), &refs, &attempt, &mut goal, &own).await?
            };
            // Only once the harness took the prompt: a turn that never started it reports no notes as given.
            notes_report = crate::prompt::notes_sent(&attempt, &prompt);
            mark("harness_spawned", &aid);
            crate::flight::fact_once(&aid, "warm", json!(h.warm()));
            if side_ran || after_interrupt {
                // Told once: this turn now holds what they said.
                for key in [crate::continuity::side_key(&th), crate::continuity::interrupted_key(&th)] {
                    let _ = self.state.repo_rules(&key, Some("0"));
                }
            }
            turn = Some(t.clone());
            let d = Drive { limit_name: &limit_name, aid: &aid, host: h, thread: &th, effort: effort.as_deref(), limit, flags: &flags, wake: &wake, redactor: redactor.as_ref(), runtime: &runtime, bot: &bot, session: &key, fresh: fresh.as_ref() };
            drove = self.during_drain(&aid, self.drive(&d, rx, t, segments.last_mut().unwrap(), &mut carried, &mut auth_rejected, &mut goal)).await?;
            turn = Some(drove.turn.clone());
            h.compaction_refresh(&th, None);
            if resumed && drove.outcome == "failed" && !drove.acted
                && [goal.failure.as_deref().unwrap_or_default(), drove.reply.as_str()].iter().any(|e| crate::continuity::transcript_refused(e))
            {
                // The provider will not take this session's transcript (a plan moved to another account it does not
                // accept it from): never silently, the next turn starts a new session told what the room said since.
                for thread in [th.clone(), h.session_id(&th)] {
                    self.state.repo_rules(&crate::continuity::refused_key(&thread), Some("1"))?;
                }
                let line = "The provider refused this session's transcript; the next turn starts a new session, told what was said since.";
                log(&format!("Tico runner: {bot}: {line}"));
                self.diagnose(&aid, line);
            }
            // The harness compacted the session during the turn, or began a new one in place of a missing one, or the
            // turn did not complete: the next turn is given everything again, the repo rules included.
            let kept = !h.compacted(&th) && !h.restored(&th) && drove.outcome == "completed";
            // A compaction gave the turn back what its prompt left out (`compaction_refresh`): lists it held were given.
            if h.refreshed(&th) && notes_report.is_some() {
                notes_report = crate::prompt::notes_sent(&attempt, &format!("{prompt}\n\n{}", built.restore));
            }
            // A thread told everything again (`refresh`) holds it once this turn has completed with it, unless agy moved
            // it to a new conversation again during the turn (the host keeps that mark then).
            if refresh && drove.outcome == "completed" {
                h.history_told(&th);
            }
            // The session holds the rules if it held them already or this turn's prompt carried them; a command's
            // prompt and a goal action carry none.
            let held = resumed && !truthy(attempt.get("_repo_rules_changed"));
            if kept && !digest.is_empty() && (held || (built.rules && !truthy(refs.get("goal_action")))) {
                self.state.repo_rules(&th, Some(&digest))?;
            }
            if kept && notes_turn {
                self.state.repo_rules(&crate::continuity::notes_key(&th), Some(&format!("{}\n{}", built.pipeline_notes, built.stage_notes)))?;
                let context = h.context_tokens(&th).map(|c| c.to_string()).unwrap_or_default();
                self.state.repo_rules(&crate::continuity::context_key(&th), Some(&context))?;
            }
            if kept && prompt_turn {
                self.state.repo_rules(&crate::continuity::standing_key(&th), Some(&built.standing))?;
                self.state.repo_rules(&crate::continuity::task_key(&th), Some(&built.task))?;
            }
            // A runtime that cannot sign itself in is as unavailable as one out of quota: a bot with a fallback
            // harness runs the turn there instead of losing it.
            unavailable = drove.limited || drove.retryable;
            Ok(())
        }.await;
        // Init can replace the requested thread ID while the model runs. Persist it outside the cancellable
        // future, before a fallback can stop this host or settlement applies the interrupt-resume capability.
        if let (Some(h), Some(th)) = (&host, &thread) {
            let saved = h.session_id(th);
            if session
                .as_ref()
                .is_some_and(|s| s.why == Some(crate::continuity::FORKED))
                && h.restored(th)
            {
                // The session it was to fork is not on this computer: Claude Code began a plain new one.
                session = Some(crate::continuity::Session::new(
                    crate::continuity::FRESH,
                    Some("the session it was to fork is not on this computer".into()),
                ));
            } else if session.as_ref().is_some_and(|s| s.resumed) && h.restored(th) {
                // Claude Code and Gemini find out only when the turn runs that the saved session is not on this computer.
                session = Some(crate::continuity::Session::new(
                    crate::continuity::NOT_FOUND,
                    None,
                ));
                self.note_session(&aid, &bot, session.as_ref());
                // The new session was given the replacement prompt, not the resumed one: report what that did with the notes.
                if notes_report.is_some() {
                    if let Some(text) = replacement_text.as_deref() {
                        notes_report = crate::prompt::notes_sent(&attempt, text);
                    }
                }
            }
            let persisted = async {
                // Resident calls keep their provider state under the call's own job, outside ordinary conversation history.
                if voice_call {
                    return Ok(());
                }
                if let Some(f) = fresh
                    .as_ref()
                    .filter(|f| f.confirmed.lock().unwrap().is_none())
                {
                    // The host can confirm while the drive is blocked or being canceled for a drain.
                    if let Some(session) = h.confirmed(th) {
                        self.confirm_thread(f, &session).await?;
                    }
                }
                // A continuation already has its saved thread: never write it back over a Clear, a replacement,
                // or a refused resume. A fresh session that never came up is not kept; a side session is kept under
                // its own key, never the conversation's.
                if continuing.is_empty() && side_run {
                    let side_conv = crate::continuity::side_session(
                        &conv,
                        model.as_deref().unwrap_or_default(),
                    );
                    keep_session(&self.state, &bot, &side_conv, &runtime, &saved).await?;
                } else if continuing.is_empty()
                    && !one_off
                    && fresh
                        .as_ref()
                        .is_none_or(|f| f.confirmed.lock().unwrap().is_some())
                {
                    keep_session(&self.state, &bot, &conv, &runtime, &saved).await?;
                }
                Ok::<(), Fail>(())
            }
            .await;
            if let Err(e) = persisted {
                if drove.outcome == "completed" {
                    // A local save failure cannot make completed work safe to execute a second time.
                    self.diagnose(&aid, "Completed turn kept; local session state could not be saved. Inspect this computer's runner state before continuing.");
                } else {
                    ran = Err(e.into());
                }
            }
        }
        if held.is_some() && ran.is_ok() {
            unavailable = true;
        }

        let payer_returned = ran
            .as_ref()
            .err()
            .and_then(|error| error.api.as_ref())
            .is_some_and(|error| error.code == "payer_wait");
        if drove.outcome != "completed"
            && vault
                .model_exit
                .as_ref()
                .is_some_and(|exit| exit.transport_failed())
        {
            let _ = self.state.append(
                &aid,
                "status",
                &json!({"yielded": "The plan exit connection was interrupted"}),
            );
            drove = Drove {
                outcome: "interrupted".into(),
                limited: false,
                capacity: false,
                continues: false,
                retryable: false,
                yielded: true,
                ..drove
            };
            auth_rejected = None;
            unavailable = false;
        } else if let Err(e) = &ran {
            if payer_returned || e.text == crate::env::PAYER_UNAVAILABLE {
                drove.yielded = true;
                unavailable = false;
            } else if self.drain.returning(&aid) || e.text == crate::drain::WAITING {
                unavailable = false;
            } else if let Some(u) = &e.subscription {
                self.settle_unavailable(
                    &aid,
                    u,
                    &mut drove,
                    &mut auth_rejected,
                    &mut subscription_unavailable,
                );
                unavailable = false;
            } else {
                self.report_failure(
                    &aid,
                    &bot,
                    e,
                    redactor.as_ref(),
                    &vault,
                    &token,
                    "execution interrupted",
                );
                // On an older hub, a fallback cannot run without the same isolated checkout.
                unavailable = !OWN_INTERRUPT.iter().any(|p| e.text.contains(p))
                    && !e.text.starts_with(crate::sessions::PRIVATE_COPY_FAILED);
            }
        }
        let native_control = truthy(refs.get("command"))
            || goal
                .chat_goal
                .as_ref()
                .is_some_and(|g| g["status"] == "active");
        let hit_limit = drove.limited;
        // Out of quota here until its reset (or for a while): no other bot's fallback picks this login meanwhile. A
        // model at capacity is the provider's moment, not the login's quota: the server's short hold covers it.
        if held.is_none() {
            crate::fallback::settle_limit(
                &runtime,
                selected.as_ref(),
                hit_limit && !drove.capacity,
                drove.outcome == "completed",
            );
        }
        let fallback_config = if hit_limit || held.is_some() {
            crate::fallback::limited_config(&config, selected.as_ref())
        } else {
            config.clone()
        };
        // A turn whose tools ran is never taken again by a fallback, named or the company's: it may already have
        // changed things.
        let fallback_allowed = !paid_by
            && (burst_checkout.is_none() || !self.drain.burst_managed())
            && !voice_reply
            && !native_control
            && continuing.is_empty()
            // A `turn/start` the app-server may have read, answered or not, may have begun the turn there.
            && tools_settled(&drove, &flags, ran.is_err() && (turn.is_some() || matches!(&host, Some(Host::Codex(c)) if c.turn_sent())));
        let mut pending = if unavailable && drove.outcome != "completed" && fallback_allowed {
            crate::fallback::configured_for(
                &fallback_config,
                &self.sign_in,
                selected.as_ref(),
                &bot,
                |rt| crate::model_subscriptions::available(&vault.subscriptions, &attempt, rt),
            )
        } else {
            None
        };
        let turn_env = base_env.clone().unwrap_or_default();
        if pending.is_none() && (hit_limit || held.is_some()) && fallback_allowed && prepared {
            // Out of quota with no fallback of its own: another provider signed in on this computer runs the turn
            // once (Settings > Computers can turn this off for the company).
            let choices = self.default_fallbacks().await;
            pending =
                crate::fallback::default_choice(&fallback_config, &choices, &turn_env, |rt| {
                    crate::model_subscriptions::available(&vault.subscriptions, &attempt, rt)
                        || self.fallback_ready(rt, selected.as_ref(), &bot)
                });
        }
        // A Tico fallback needs the turn's relay; without one it is left out and the primary's outcome stands.
        pending = crate::gateway_relay::admit(pending, vault.relay.is_some());
        if relationship || self.drain.returning(&aid) {
            pending = None;
        }
        if let (Some(until), None, true) = (&held, &pending, ran.is_ok()) {
            // No fallback is ready here after all: the turn ends on the hold, unstarted, and waits for it like any
            // limited turn; the server keeps the hold as it was (backend/login_holds.py record).
            let why = crate::fallback::held_note(&runtime, until, None);
            let _ = self
                .state
                .append(&aid, "error", &json!({"error": why, "limit": true}));
            drove.outcome = "failed".into();
            drove.reply = why;
            drove.limited = true;
        }
        // Only a server that sent `fallback_models` knows the field (an older one refuses unknown fields).
        let primary_limited = pending.as_ref().is_some_and(|h| h.default && hit_limit);
        // Where the turn ran, by slot: the Gateway counts apart from the pi it runs on (fallback.rs `slot`).
        let mut tried: Vec<String> =
            vec![crate::fallback::slot(&runtime, &text_of(&config["model"]))];
        // Why the turn left the harness before the hop, for its diagnostic: the primary, then each spent hop.
        let mut left = None;
        // Whether a fallback host acknowledged the turn of a held login (below): until it does, nothing has run.
        let mut acked = false;
        // Whether that fallback's start was refused (start_refusal) before it acknowledged the turn.
        let mut start_refused = false;
        // Whether the last fallback's turn failed: its agy is never kept (below).
        let mut hop_failed = false;
        while let (Some(hop), true, Some(base)) = (pending.take(), prepared, base_env.clone()) {
            tried.push(crate::fallback::slot(&hop.runtime, &hop.model));
            uses.push(hop.runtime.clone());
            crate::harness_tools::turn_runtimes(&aid, &uses);
            // The primary's thread stays this conversation's: the fallback runs in a side session, from the task's
            // checkpoint or what the prompt replays, and the next turn on the primary resumes its own.
            if let Some(h) = &host {
                self.stop_host(h, &aid).await;
            }
            fallback = Some(hop.harness.clone());
            drove = Drove::interrupted();
            let primary = Some(text_of(&config["harness"]))
                .filter(|h| !h.is_empty())
                .unwrap_or_else(|| runtime.clone());
            let hopped: Result<(), Fail> = async {
                let hop_config = hop.config(&config);
                let requested = text_of(&attempt["profile"]);
                if !requested.is_empty() && !crate::profiles::covers(&hop_config) {
                    return Err(Fail::unavailable(Unavailable {
                        problem: format!("Subscription {requested} doesn't cover {}", hop.runtime),
                        profile: requested, runtime: hop.runtime.clone(),
                    }));
                }
                // Signed in with its own subscription only: the primary's leaves the copied environment, and its home
                // is let go now that its host has stopped.
                let mut hop_env = selected.as_ref().map_or_else(|| base.clone(), |p| p.environment(&hop.runtime, &base));
                if crate::model_subscriptions::pending(&attempt, &hop.runtime) {
                    match crate::model_subscriptions::activate(&self.config.url(), &text_of(&attempt["token"]),
                            &self.state.directory, &attempt, &hop.runtime, &mut hop_env).await {
                        Ok((given, secrets)) => {
                            vault.subscriptions.retain(|d| d.runtime != hop.runtime);
                            vault.subscriptions.extend(given);
                            mask(&aid, &mut redactor, &mut vault, secrets);
                        }
                        Err(_) => {
                            // No cached login is used after removal, rejection, a hold or an unreachable server.
                            drove.limited = true;
                            return Err(Fail::runtime("Automatic fallback subscription could not be activated"));
                        }
                    }
                }
                let placed = crate::model_subscriptions::start(&mut vault.subscriptions, &hop.runtime, &mut hop_env)
                    .map_err(Fail::runtime)?;
                mask(&aid, &mut redactor, &mut vault, placed);
                let delivered = crate::model_subscriptions::for_runtime(&vault.subscriptions, &hop.runtime);
                segments.push(Segment {
                    meter: Meter::default(),
                    config: hop_config.clone(),
                    profile: selected.as_ref().map(|p| p.name.clone()),
                    billing: delivered.map_or_else(|| self.billing(&hop.runtime, selected.as_ref()), |d| d.billing),
                    subscription: delivered.map(|d| d.id.clone()),
                });
                let own = crate::harness_tools::caps(&hop.runtime).isolated_user;
                if own && vault.turn_user.is_none() && crate::turn_users::available() {
                    // Leased only now, so a primary that runs as `bot` costs no lease and cleanup sweep. The turn has
                    // started, so it does not wait for a free user: with none free the fallback runs as `bot`.
                    let mut taken = crate::turn_users::Lease::take();
                    while taken.as_ref().is_err_and(|e| e == crate::turn_users::BUSY) && self.pi.evict().await {
                        taken = crate::turn_users::Lease::take();
                    }
                    match taken {
                        Ok(user) => vault.turn_user = Some(user),
                        Err(e) => log(&format!("Tico runner: turn {aid}: its {} fallback runs as the bot user: {e}", hop.harness)),
                    }
                }
                let turn_identity = vault.for_model(&mut hop_env, Some(&hop.model), own).map_err(Fail::runtime)?;
                env = hop_env.clone();
                // Named with the harness it moved to, so the task's Runs say where the turn went and why.
                let note = match &left {
                    None if held.is_some() => {
                        json!({"text": crate::fallback::held_note(&primary, held.as_deref().unwrap_or_default(), Some(&hop)), "fallback": hop.harness})
                    }
                    _ => {
                        let (from, limited) = left.clone().unwrap_or_else(|| (primary.clone(), hit_limit));
                        json!({"text": crate::fallback::diagnostic(&from, &hop, limited), "fallback": hop.harness})
                    }
                };
                let _ = self.state.append(&aid, "diagnostic", &note);
                // The primary's promise to report every tool call ends here; the fallback host makes its own.
                let _ = self.state.append(&aid, "status", &json!({"tool_events": false}));
                let (tx, rx) = self.attempt_events(&aid, redactor.clone());
                receivers.push((tx.clone(), rx));
                let rx = &mut receivers.last_mut().unwrap().1;
                if let Some((uid, _)) = turn_identity {
                    // The primary's own grants: a person's own chat gets its copy alone (sessions::Place::granted_paths).
                    let paths = place.as_ref().map_or_else(|| vec![execution_path.clone()], |p| p.granted_paths());
                    crate::checkout_groups::grant(uid, &crate::checkout_groups::gate(paths.clone()).await);
                    self.turn_git(&mut vault, &mut hop_env, &paths, !personal_claim)?;
                    crate::turn_users::share_workspace(paths).await.map_err(Fail::runtime)?;
                }
                if personal_claim {
                    crate::gitcred::without_credentials(&mut hop_env);
                }
                if !flags.harness_allocated.load(Ordering::SeqCst) {
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                }
                let h = host.insert(self.make_host(&bot, &hop.runtime, &hop_env, selected.as_ref(), tx)?);
                h.track_allocation(flags.harness_allocated.clone());
                h.set_attempt(&aid, redactor.clone());
                if let Some(c) = &capture {
                    h.set_capture(c);
                }
                let (limit, limit_name) = self.run_deadline(&aid, &config, vault.relay.as_ref())?;
                h.start().await?;
                let company_skills = if matches!(h, Host::Claude(_) | Host::Codex(_)) {
                    crate::company_skills::prepare(&self.client, &self.state.directory, &aid, &bot).await
                } else {
                    None
                };
                let settings = Settings {
                    identity: turn_identity,
                    cwd: execution_path.display().to_string(),
                    model: Some(hop.model.clone()),
                    effort: hop.reasoning_effort.clone(),
                    env: hop_env.clone(),
                    model_exit: false,
                    slug: bot.clone(),
                    compact_at: crate::fallback::compact_at(&config, &hop),
                    gateway_inputs: config.get("gateway_inputs").cloned().unwrap_or(Value::Null),
                    add_dirs: crate::company_skills::with_dir(place.as_ref().map(|p| p.add_dirs.clone()).unwrap_or_default(), company_skills.as_deref()),
                    company_skills: company_skills.as_ref().map(|d| d.display().to_string()),
                    mcp_servers: self.mcp_servers(&aid, &execution_path, &hop_env, &vault, &hop.runtime),
                    background_wait: hosts::background_wait(&config),
                    require_existing_session: false,
                    memory_dir: crate::instructions::memory_dir(&execution_path, stateless || place.as_ref().is_none_or(|p| p.disposable)),
                    output_style: hosts::output_style(&config),
                    verbosity: hosts::verbosity(&config),
                    plan_home: crate::model_subscriptions::plan_home(&vault.subscriptions, &hop.runtime),
                };
                if !flags.harness_allocated.load(Ordering::SeqCst) {
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                }
                let kept_runtime = hop.runtime.clone();
                // A task's hop keeps a side session per model, the one a task-model fallback on that model keeps
                // (continuity::side_session under `conv`, which names the bot's login and a Clear empties): the task's
                // next hop on the model resumes it, reading its prompt cache instead of writing it again. Its own
                // subscription's binding goes after the model, so a thread is never resumed on another login.
                let side_conv = (key.starts_with("task:") && source_resume.is_none() && !fresh_chat).then(|| {
                    let bound = crate::model_subscriptions::for_runtime(&vault.subscriptions, &hop.runtime).and_then(|d| d.binding());
                    format!("{}{}", crate::continuity::side_session(&conv, &hop.model), bound.unwrap_or_default())
                });
                // One the server asks to compact first (it failed for its size) is not resumed: resumed again it would
                // fail the same way, and that second failure clears the task's conversation, the primary's session
                // with it. The hop begins a new one, which is the task's side session from then on. The mark is the
                // conversation's and does not say which session was too large, so a healthy side session is dropped too
                // when the primary took it: one cache write, against the risk of that clear.
                let saved_side = match &side_conv {
                    Some(side) if !truthy(config.get("compact_first")) => {
                        self.state.session(&bot, side, &kept_runtime).map_err(Fail::runtime)?
                    }
                    _ => None,
                };
                // One that cannot be resumed (gone, or refused twice) is begun again, from the checkpoint and the replay.
                let resumed_side = match &saved_side {
                    Some(prev) => match self.resume_saved(h, prev, &settings, &attempt, &flags, false).await {
                        Ok(t) => Some(t),
                        Err((missing, error)) => {
                            let why = if missing { "is not on this computer" } else { "was refused" };
                            self.diagnose(&aid, &format!("The task's fallback side session {why} ({}); a new one begins.",
                                crate::continuity::trim(&error)));
                            None
                        }
                    },
                    None => None,
                };
                let side_resumed = resumed_side.is_some();
                let th = match resumed_side {
                    Some(t) => t,
                    None => h.start_thread(&bot, &settings).await?,
                };
                thread = Some(th.clone());
                // Said once the fallback's host is up: a hop that cannot start has run nothing.
                session = Some(if side_resumed {
                    crate::continuity::Session::resumed()
                } else {
                    crate::continuity::Session::new(crate::continuity::FALLBACK_SIDE, None)
                });
                self.note_session(&aid, &bot, session.as_ref());
                if held.is_some() {
                    // The primary never started (its login was held by the server), so this host
                    // acknowledges the turn instead, before it acts.
                    unstopped(&flags)?;
                    self.start_fallback(&attempt, &flags, &th).await?;
                    acked = true;
                }
                let names = self.names().await;
                let replay = crate::fallback::replay(&attempt, crate::fallback::REPLAY_TOKENS);
                let because = if hit_limit || held.is_some() {
                    format!("{primary} hit its usage limit")
                } else {
                    format!("{primary} was unavailable")
                };
                let note = crate::fallback::prompt_note(&because, &primary, &hop);
                let fresh = crate::prompt::build(&attempt, &names, None, false, &replay, &crate::prompt::Seen::default(), "");
                let fresh_text = crate::prompt::before_header(&attempt, &fresh.text, &format!("\n\n{note}"));
                // A side session agy moved to a new conversation holds only its last hop: told everything again, once.
                let side_refresh = side_resumed && h.needs_history(&th);
                // A resumed side session holds the notes lists its last completed turn gave (saved below), as a primary
                // session does: unchanged ones are left out, on a host that says when it compacts and gives them back.
                let side_seen = if side_resumed && !side_refresh && h.reports_compaction() {
                    let notes = self.state.repo_rules(&crate::continuity::notes_key(&th), None).map_err(Fail::runtime)?.unwrap_or_default();
                    let (pipeline_notes, stage_notes) = notes.split_once('\n').unwrap_or_default();
                    crate::prompt::Seen { pipeline_notes: pipeline_notes.into(), stage_notes: stage_notes.into(), ..Default::default() }
                } else {
                    crate::prompt::Seen::default()
                };
                // Until this hop completes with no compaction, the side session may not hold what it is given.
                self.state.repo_rules(&crate::continuity::notes_key(&th), Some("")).map_err(Fail::runtime)?;
                let (text, side_notes, side_restore) = if side_resumed && !side_refresh {
                    // Resumed: the checkpoint and the room since its last turn here, its own replies included, not the
                    // replay a new thread needs; the repo rules again, since nothing records that this thread holds them.
                    let mut resuming = attempt.clone();
                    resuming["_side_ran"] = json!(true);
                    resuming["_repo_rules_changed"] = json!(true);
                    let after = self.state.cursor(&th, None).map_err(Fail::runtime)?;
                    let built = crate::prompt::build(&resuming, &names, after.as_deref(), true, "", &side_seen, "");
                    let sent = if h.instructions(&th, &built.standing_lines) { &built.turn_text } else { &built.text };
                    let text = crate::prompt::before_header(&resuming, sent, &format!("\n\n{note}\n\n{}", crate::continuity::SIDE_RESUMED));
                    (text, format!("{}\n{}", built.pipeline_notes, built.stage_notes), built.restore)
                } else {
                    let text = if h.instructions(&th, &fresh.standing_lines) {
                        crate::prompt::before_header(&attempt, &fresh.turn_text, &format!("\n\n{note}"))
                    } else {
                        fresh_text.clone()
                    };
                    (text, format!("{}\n{}", fresh.pipeline_notes, fresh.stage_notes), String::new())
                };
                h.compaction_refresh(&th, Some(side_restore.clone()).filter(|r| !r.is_empty()));
                let _ = h.compacted(&th);
                let _ = h.refreshed(&th);
                // A resumed session that turns out to be missing restarts under its id with what a new one is given.
                replacement_text = side_resumed.then(|| fresh_text.clone());
                h.full_prompt(&th, replacement_text.clone());
                let live_source = source_continue() && thread_updates();
                let scope = crate::source_resume::scope(&attempt, selected.as_ref(),
                    place.as_ref().is_some_and(|p| p.session_path.is_some()));
                let fallback_fresh = if live_source {
                    // Fence the old primary identity before this side session can do any work.
                    self.client.post(&format!("attempts/{aid}/thread"), &json!({"thread_id": th, "source_pending": true}),
                        Some(&format!("source-pending:{aid}:{}", hop.harness))).await?;
                    if let Some((conversation, epoch)) = clear_epoch(&attempt, &key) {
                        self.state.epoch_moved(&bot, &conversation, &scope, epoch).map_err(Fail::runtime)?;
                    }
                    self.state.fence_session(&bot, &scope, session_fence).map_err(Fail::runtime)?;
                    Some(Fresh {
                        bot: bot.clone(), conversation: scope.clone(), runtime: kept_runtime.clone(), aid: aid.clone(),
                        left: None, told: th.clone(), confirmed: Mutex::new(None),
                        source: Some(crate::source_resume::Saved {
                            thread_id: th.clone(), runtime: hop.runtime.clone(), harness: hop.harness.clone(),
                            model: hop.model.clone(), reasoning_effort: hop.reasoning_effort.clone().unwrap_or_default(),
                            profile: selected.as_ref().map_or(String::new(), |p| p.name.clone()), epoch: clear_epoch(&attempt, &key),
                        }),
                    })
                } else { None };
                // A resumed side session's id is known before the turn: it is confirmed at once.
                if !h.confirms_threads() || side_resumed {
                    if let Some(fresh) = &fallback_fresh {
                        self.confirm_thread(fresh, &h.session_id(&th)).await?;
                    }
                }
                let t = h.start_turn(&th, &text, hop.reasoning_effort.as_deref()).await?;
                notes_report = crate::prompt::notes_sent(&attempt, &text);
                crate::flight::fact_once(&aid, "warm", json!(h.warm()));
                turn = Some(t.clone());
                let d = Drive {
                    limit_name: &limit_name,
                    aid: &aid,
                    host: h,
                    thread: &th,
                    effort: hop.reasoning_effort.as_deref(),
                    limit,
                    flags: &flags,
                    wake: &wake,
                    redactor: redactor.as_ref(),
                    runtime: &hop.runtime,
                    bot: &bot,
                    session: &key,
                    // Its confirmed thread belongs to the job, never to the primary conversation.
                    fresh: fallback_fresh.as_ref(),
                };
                drove = self.during_drain(&aid, self.drive(&d, rx, t, segments.last_mut().unwrap(), &mut carried, &mut auth_rejected, &mut goal)).await?;
                if side_refresh && drove.outcome == "completed" {
                    h.history_told(&th);
                }
                // A compaction gave the hop back what its prompt left out: lists it held were given.
                if h.refreshed(&th) && notes_report.is_some() {
                    notes_report = crate::prompt::notes_sent(&attempt, &format!("{text}\n\n{side_restore}"));
                }
                if !h.compacted(&th) && !h.restored(&th) && drove.outcome == "completed" {
                    self.state.repo_rules(&crate::continuity::notes_key(&th), Some(&side_notes)).map_err(Fail::runtime)?;
                }
                if side_resumed && h.restored(&th) {
                    // Claude Code finds out only as the turn runs that the saved session is gone: it began a new one.
                    session = Some(crate::continuity::Session::new(crate::continuity::FALLBACK_SIDE, None));
                    self.note_session(&aid, &bot, session.as_ref());
                }
                // However the hop ended, its thread is the task's side session on this model for the next hop. A
                // failed local save only costs that hop a new session: it never fails work this one already did.
                if let Some(side) = &side_conv {
                    if keep_session(&self.state, &bot, side, &kept_runtime, &h.session_id(&th)).await.is_err() {
                        self.diagnose(&aid, "Fallback side session not kept on this computer; the task's next fallback turn starts a new one.");
                    }
                }
                if let Some(fresh) = fallback_fresh.as_ref().filter(|f| f.confirmed.lock().unwrap().is_none()) {
                    if let Some(confirmed) = h.confirmed(&th) {
                        // A transient handoff failure must not erase a completed result or start a new provider.
                        if self.confirm_thread(fresh, &confirmed).await.is_err() {
                            self.diagnose(&aid, "Fallback session kept locally; its cloud handoff is still unconfirmed.");
                        }
                    }
                }
                // Keep the actual fallback thread under this job, separate from every normal conversation session.
                // A refusal before any message or tool call can still use the next ready fallback.
                // A host that has not confirmed its provider session cannot promise strict continuation.
                if (drove.limited && !drove.capacity && drove.acted || drove.continues) && source_continue()
                    && (!h.confirms_threads() || h.confirmed(&th).is_some()) {
                    let saved = h.session_id(&th);
                    let kept_runtime = hop.runtime.clone();
                    let scope = crate::source_resume::scope(&attempt, selected.as_ref(),
                        place.as_ref().is_some_and(|p| p.session_path.is_some()));
                    if let Some((conversation, epoch)) = clear_epoch(&attempt, &key) {
                        self.state.epoch_moved(&bot, &conversation, &scope, epoch).map_err(Fail::runtime)?;
                    }
                    self.state.fence_session(&bot, &scope, session_fence).map_err(Fail::runtime)?;
                    keep_session(&self.state, &bot, &scope, &kept_runtime, &saved).await?;
                    source_saved = Some(crate::source_resume::Saved {
                        thread_id: saved, runtime: hop.runtime.clone(), harness: hop.harness.clone(),
                        model: hop.model.clone(), reasoning_effort: hop.reasoning_effort.clone().unwrap_or_default(),
                        profile: selected.as_ref().map_or(String::new(), |p| p.name.clone()),
                        epoch: clear_epoch(&attempt, &key),
                    });
                }
                turn = Some(drove.turn.clone());
                let how = if drove.outcome == "completed" { String::new() } else { format!(" ({})", drove.outcome) };
                let why = format!("{primary} {}", if hit_limit { "hit its usage limit" } else { "unavailable" });
                log(&format!("Tico runner: {bot}: {why}; ran the turn on {}{how}", hop.harness));
                Ok(())
            }.await;
            start_refused = matches!(&hopped, Err(e) if !acked && start_refusal(e));
            hop_failed = hopped.is_err();
            if let Err(e) = hopped {
                if self.drain.returning(&aid) {
                    // The regular settlement below saves and hands the continuation back.
                } else if let Some(u) = &e.subscription {
                    self.settle_unavailable(
                        &aid,
                        u,
                        &mut drove,
                        &mut auth_rejected,
                        &mut subscription_unavailable,
                    );
                } else {
                    self.diagnose(
                        &aid,
                        &format!(
                            "{}: fallback harness interrupted; inspect local runner",
                            e.kind
                        ),
                    );
                }
            }
            crate::fallback::settle_limit(
                &hop.runtime,
                selected.as_ref(),
                drove.limited && !drove.capacity,
                drove.outcome == "completed",
            );
            // That login is out of quota too: the next of the company's providers takes the turn. Only while at most
            // one segment has used tokens, since a completion reports two at most (backend/models.py RunUsage).
            let spent = segments.iter().filter(|s| s.meter.used()).count();
            if drove.limited
                && tools_settled(&drove, &flags, false)
                && hop.default
                && !native_control
                && spent < 2
                && source_saved.is_none()
            {
                left = Some((hop.harness.clone(), true));
                let choices = self.default_fallbacks().await;
                let next = crate::fallback::next_choice(
                    &fallback_config,
                    &choices,
                    &turn_env,
                    &tried,
                    |rt| {
                        crate::model_subscriptions::available(&vault.subscriptions, &attempt, rt)
                            || self.fallback_ready(rt, selected.as_ref(), &bot)
                    },
                );
                pending = crate::gateway_relay::admit(next, vault.relay.is_some());
            }
        }
        if let (Some(_), false, Some(f)) = (&held, acked, fallback.clone()) {
            // Sent away from a held login, its fallback failed before it acknowledged the turn: nothing ran. It ends
            // like a turn with no fallback ready, so the server settles it unstarted and the bot waits out the hold
            // instead of the job being leased to the same fallback again and again.
            // A start the server refused for good stays interrupted, so the server settles it as skipped.
            let why = format!("{runtime} login held (usage limit); its fallback {f} did not start on this computer");
            let (ended, error) = std::mem::replace(&mut drove, Drove::interrupted())
                .unacked_fallback(start_refused, why);
            drove = ended;
            if let Some(why) = error {
                let _ = self
                    .state
                    .append(&aid, "error", &json!({"error": why, "limit": true}));
            }
            fallback = None;
            subscription_unavailable = None;
        }
        // A turn the model's capacity stopped after it acted continues its kept thread in the job's next turn, where the
        // server takes that (backend/execution.py capacity_continuation): the primary or an explicitly saved fallback.
        let continues = drove.continues
            && (fallback.is_none() && !side_run || source_saved.is_some())
            && capacity_continue();
        // Generic drain interruptions resume the primary. Other fallback interruptions need the explicit
        // saved-source contract; the primary session does not contain their work.
        let resumable = fallback.is_none() && !side_run;
        // An interrupted turn queued to continue at an update drain's cap ran and may have acted; when it cannot
        // resume, a fresh thread could repeat that, so it is held for review like any interrupt. A claim the drain
        // returned before it started did nothing and still goes back in the queue.
        if !resumable && self.drain.capped(&aid) {
            drove = Drove {
                outcome: "interrupted".into(),
                yielded: false,
                limited: false,
                retryable: false,
                ..drove
            };
            self.diagnose(&aid, crate::drain::HELD);
            auth_rejected = None;
            subscription_unavailable = None;
        } else if self.drain.returning(&aid) {
            drove = Drove {
                outcome: "interrupted".into(),
                reply: String::new(),
                yielded: true,
                limited: false,
                retryable: false,
                ..drove
            };
            auth_rejected = None;
            subscription_unavailable = None;
        }
        let ran_on = fallback.clone().unwrap_or_else(|| runtime.clone());
        if let Some((rt, reason)) = auth_rejected
            .as_ref()
            .filter(|_| drove.outcome == "failed")
            .filter(|(rt, _)| {
                crate::model_subscriptions::for_runtime(&vault.subscriptions, rt).is_none()
            })
        {
            // Retrying cannot help: this runtime takes no work here until a credential changes. A refused subscription
            // is the server's to mark (it needs reconnecting); the computer's own login is not touched.
            self.sign_in.reject(rt, reason, selected.as_ref(), &bot);
            let scope = if crate::signin::bot_keyed(rt) && selected.is_none() {
                format!("{bot} takes no {rt} work")
            } else {
                format!("this computer takes no {rt} work on this profile")
            };
            log(&format!("Tico runner: {bot}: {rt} sign-in was rejected; {scope} until the key or sign-in changes"));
        }
        if drove.capacity {
            log(&format!("Tico runner: {bot}: {ran_on} model is at capacity for now; the cloud will retry shortly"));
        } else if continues {
            log(&format!("Tico runner: {bot}: {ran_on} model is at capacity after the turn acted; its thread is kept and continues after a short wait"));
        } else if drove.limited {
            log(&format!(
                "Tico runner: {bot} hit a {ran_on} usage limit; the cloud will retry later"
            ));
        } else if drove.retryable && subscription_unavailable.is_none() {
            log(&format!("Tico runner: {bot}: {ran_on} could not renew its sign-in and the turn never started; the cloud will retry it"));
        }

        // The result: settle the host, scrub, save, send. Each step's mark lets the flight file name a slow one.
        mark("model_done", &aid);
        // Read an unexpected process exit before cleanup. A signal sent by h.stop() is not the failure's cause.
        if let Some((tx, rx)) = receivers.last_mut() {
            let _ = tx.send(json!({"kind": "_diagnostics_drained"}));
            while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(2), rx.recv()).await {
                if ev["kind"] == "_diagnostics_drained" {
                    break;
                }
                if voice_scope.is_some()
                    && ev["kind"] == "tokens"
                    && ev["thread_id"].as_str() == thread.as_deref()
                {
                    segments.last_mut().unwrap().meter.add(&ev);
                }
                if ev["process_exit"] == true {
                    // What the CLI said as it exited may hold a plan token it refreshed: masked before it is kept.
                    crate::model_subscriptions::notice_refreshes();
                    let clean = redactor
                        .as_ref()
                        .map(|r| r.scrub_json(&ev).into_owned())
                        .unwrap_or(ev);
                    let _ = self.state.append(&aid, "error", &clean);
                }
            }
        }
        // The Gateway's reset, read before a kept pi takes the relay with it.
        let gateway_reset = vault.relay.as_ref().and_then(|relay| relay.limit_reset());
        if let Some(h) = &host {
            if drove.outcome == "interrupted" && !drove.yielded {
                // A deadline or drain can cancel the voice loop while a turn is still active.
                if let (Some(_), Host::Codex(codex), Some(th)) = (&voice_scope, h, &thread) {
                    if let Some(active) = codex.active_turn(th) {
                        let _ = tokio::time::timeout(
                            VOICE_INTERRUPT_WAIT,
                            codex.interrupt(th, &active),
                        )
                        .await;
                    }
                }
            }
            if let (Some(th), Some(t)) = (&thread, &turn) {
                if drove.outcome == "interrupted" {
                    let _ = h.interrupt(th, t).await;
                }
            }
            // A host that keeps its process between turns gives it back below, after a turn that completed (Antigravity's
            // and Codex's and Claude's after one a person's Stop or a drain cancelled too, which leaves its process
            // running; never after a timeout, a lost lease or an error); a fresh stateless chat turn, a relationship turn
            // and a one-off thread (saved nowhere, so never looked up) keep none (crate::continuity::stateless).
            // A person's own Assistant chat keeps its agy, claude or Codex app-server with a hold on the room's copy,
            // which goes when the keeper lets it go (crate::sessions::PersonalCopy::hold); pi keeps its sessions in the
            // copy, so it keeps none.
            let holds = matches!(h, Host::Antigravity(_) | Host::Claude(_))
                || matches!(h, Host::Codex(c) if c.keeps());
            let copy = if holds && personal {
                place.as_ref().and_then(|p| p.hold_copy())
            } else {
                None
            };
            let keeps = !fresh_chat
                && match h {
                    Host::Pi(_) => !personal,
                    Host::Antigravity(_) | Host::Claude(_) => {
                        !relationship && !one_off && (!personal || copy.is_some())
                    }
                    Host::Codex(c) => {
                        c.keeps() && !relationship && !one_off && (!personal || copy.is_some())
                    }
                    _ => false,
                };
            // Never once the lease was lost: a final answer can still come in while the turn is salvaged (drive.rs).
            let ended = !flags.lost.load(Ordering::SeqCst)
                && (drove.outcome == "completed"
                    || (drove.outcome == "interrupted"
                        && matches!(h, Host::Antigravity(_) | Host::Codex(_) | Host::Claude(_))
                        && ran.is_ok()
                        && !hop_failed));
            let mut hold = copy.map(|c| Box::new(c) as crate::keeper::Held);
            // Codex gives its app-server to the keeper only once its turn there has ended (CodexHost::release).
            let kept = keeps
                && ended
                && match h {
                    Host::Codex(codex) => {
                        codex
                            .release(thread.as_deref(), hold.take(), &flags.lost)
                            .await
                    }
                    _ => true,
                };
            if !kept {
                self.stop_host(h, &aid).await;
            }
            match h {
                Host::Antigravity(agy) => {
                    // Only the bot's own agy: the turn a late reply wakes runs on the bot's primary harness, so a
                    // fallback's kept process (a side session) is never the one it takes.
                    if kept && fallback.is_none() && !side_run {
                        agy.on_late(
                            crate::afterwatch::late_reply(
                                self.client.clone(),
                                &aid,
                                &bot,
                                redactor.clone(),
                            ),
                            redactor.clone(),
                        );
                    }
                    agy.release(kept, hold).await
                }
                Host::Claude(claude) => claude.release(kept, hold).await,
                _ => {}
            }
            if let Host::Pi(pi) = h {
                // A primary pi on a leased user is kept with that user and its relay; a fallback's never is.
                let held = if fallback.is_none() && !relationship {
                    crate::hosts::pi::Held {
                        user: vault.turn_user.take(),
                        relay: vault.relay.take(),
                    }
                } else {
                    Default::default()
                };
                let back = pi.release(kept, &owner, held).await;
                vault.turn_user = vault.turn_user.take().or(back.user);
                vault.relay = vault.relay.take().or(back.relay);
            }
        }
        // A barrier settles final stderr before last_seq is frozen; cleanup's process exits are discarded.
        for (tx, rx) in &mut receivers {
            let _ = tx.send(json!({"kind": "_diagnostics_drained"}));
            while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(2), rx.recv()).await {
                if ev["kind"] == "_diagnostics_drained" {
                    break;
                }
                if voice_scope.is_some()
                    && ev["kind"] == "tokens"
                    && ev["thread_id"].as_str() == thread.as_deref()
                {
                    segments.last_mut().unwrap().meter.add(&ev);
                }
            }
        }
        // A stopped harness may leave detached descendants. Revoke the relay, kill the whole leased UID,
        // and hand workspace ownership back before bot-user scrubbing, history and publication.
        if let Some(relay) = &mut vault.relay {
            relay.stop().await;
        }
        if let Some(mut exit) = vault.model_exit.take() {
            exit.stop().await;
        }
        if let Some(user) = &mut vault.turn_user {
            user.permit_reuse();
        }
        vault.remove_files();
        // The subscription homes' sign-in files go now; a login Codex refreshed is masked in all that follows (the
        // reply, the changes, the result) before it is sent back.
        let refreshed = crate::model_subscriptions::finish(&mut vault.subscriptions);
        mask(&aid, &mut redactor, &mut vault, refreshed);
        let scratch = if relationship {
            place
                .as_mut()
                .and_then(crate::sessions::Place::take_scratch)
        } else {
            None
        };
        let cleanup = (scratch, vault.turn_user.take());
        let _ = tokio::task::spawn_blocking(move || drop(cleanup)).await;
        // What the next turn on the primary session is told: that this one was cut off, or that a side session ran.
        if host.is_some() && (side_run || fallback.is_some() || drove.outcome == "interrupted") {
            let kept = if side_run || fallback.is_some() {
                self.state.session(&bot, &conv, &runtime).ok().flatten()
            } else {
                thread.clone()
            };
            if let Some(kept) = kept {
                let key = if side_run || fallback.is_some() {
                    crate::continuity::side_key(&kept)
                } else {
                    crate::continuity::interrupted_key(&kept)
                };
                let _ = self.state.repo_rules(&key, Some("1"));
            }
        }
        let mut reply = std::mem::take(&mut drove.reply);
        let mut committed_secret = false;
        if let Some(r) = &redactor {
            reply = r.scrub_text(&reply).into_owned();
            if host.is_some() && !relationship {
                let tree = scrub_changes(r, &execution_path, &started_at).await;
                mark("scrubbed", &aid);
                let mut stamps: Vec<(String, String)> = vec![];
                let mut reasons: BTreeMap<String, &str> = BTreeMap::new();
                for (why, paths) in [
                    ("too large to commit", &tree.too_large),
                    ("contains a secret", &tree.left_out),
                ] {
                    for p in paths {
                        let path = PathBuf::from(p);
                        let name = path
                            .strip_prefix(&execution_path)
                            .unwrap_or(&path)
                            .display()
                            .to_string();
                        let stamp = std::fs::symlink_metadata(&path)
                            .map(|m| {
                                use std::os::unix::fs::MetadataExt;
                                format!(
                                    "{}:{}",
                                    m.size(),
                                    m.mtime() as i128 * 1_000_000_000 + m.mtime_nsec() as i128
                                )
                            })
                            .unwrap_or_default();
                        stamps.push((name.clone(), stamp));
                        skipped.push(path.display().to_string());
                        reasons.insert(name, why);
                    }
                }
                let who = bot.clone();
                for name in self
                    .state
                    .off(move |s| s.unreported(&who, &stamps))
                    .await
                    .unwrap_or_default()
                {
                    let line = format!("left out of the commit: {name} ({})", reasons[&name]);
                    reply = if reply.is_empty() {
                        line
                    } else {
                        format!("{reply}\n\n{line}")
                    };
                }
                if tree.committed {
                    committed_secret = true;
                    let line = "not pushed: a commit made this turn contains a secret";
                    reply = if reply.is_empty() {
                        line.into()
                    } else {
                        format!("{reply}\n\n{line}")
                    };
                    log(&format!("Tico runner: {bot}: a commit made this turn contains a granted secret; it was not pushed"));
                }
            }
        }
        if drove.outcome == "completed" {
            let scrubbed = scrub_reply(&reply);
            if scrubbed != reply {
                log(&format!(
                    "Tico runner: {bot}: took local file links out of the reply"
                ));
                reply = scrubbed;
            }
        }
        if let Some(g) = goal.chat_goal.as_ref().filter(|g| g["status"] == "active") {
            if drove.outcome != "completed"
                && !drove.limited
                && !drove.retryable
                && !drove.yielded
                && !continues
            {
                let note = goal
                    .failure
                    .clone()
                    .unwrap_or_else(|| format!("The harness run {}", drove.outcome));
                let _ = self.state.append(&aid, "goal", &json!({"goal_id": g["id"], "revision": g["updated_at"], "status": "stopped", "note": note}));
            }
        }
        let mut completion = Map::new();
        if drove.yielded {
            // Back in the queue to continue: neither answered nor held for review (backend/execution.py complete).
            completion.insert("outcome".into(), json!("interrupted"));
            completion.insert("yielded".into(), json!(true));
        } else {
            completion.insert("outcome".into(), json!(drove.outcome));
        }
        // A turn interrupted at the end of its grace stopped at no safe point: its partial answer stays in the run's
        // events but does not become the task's checkpoint (backend/execution.py complete).
        let unsafe_yield = drove.yielded && drove.outcome != "completed";
        completion.insert(
            "text".into(),
            json!(if unsafe_yield { "" } else { reply.as_str() }),
        );
        // A reply to a message in a sub-thread goes under that message, so the Hub keeps it in the sub-thread.
        if let Some(parent) = reply_parent(&attempt) {
            completion.insert("parent_message_id".into(), json!(parent));
        }
        completion.insert(
            "tokens_in".into(),
            drove.tokens.get("input").cloned().unwrap_or(Value::Null),
        );
        completion.insert(
            "tokens_out".into(),
            drove.tokens.get("output").cloned().unwrap_or(Value::Null),
        );
        if !carried.is_empty() {
            completion.insert(
                "undelivered".into(),
                json!(carried.keys().collect::<Vec<_>>()),
            );
        }
        // An older server refuses the field, and a refused result would never arrive: it only loses the count.
        if host.is_some() && crate::follow::feature("run_pushes") {
            let pushed = self.task_pushes(&attempt, &bot, begun).await;
            if !pushed.is_empty() {
                completion.insert("pushes".into(), json!(pushed));
            }
        }
        crate::continuity::session_field(
            &mut completion,
            session.as_ref().filter(|_| host.is_some()),
            serves_session,
        );
        // Which notes lists the prompt gave, held back or retracted: how anyone checks that notes reach the bot, since
        // the run's stored input is only its message. An older server refuses the field (`run_notes`).
        if let Some(notes) = notes_report.filter(|_| host.is_some() && serves_session("run_notes"))
        {
            completion.insert("notes".into(), notes);
        }
        // A ChatGPT login Codex refreshed in a subscription's home goes back, so the next computer starts from it.
        crate::model_subscriptions::send_back(&self.client, &aid, &vault.subscriptions).await;
        let profile_used = selected
            .as_ref()
            .filter(|_| host.is_some())
            .map(|p| p.name.clone());
        if let Some(name) = &profile_used {
            completion.insert("profile_used".into(), json!(name));
        }
        let mut parts: Vec<Map<String, Value>> = vec![];
        for s in &segments {
            let ran = &s.config;
            let rt = text_of(&ran["runtime"]);
            if let Some(mut part) = served(
                &s.meter,
                &text_of(&ran["model"]),
                &rt,
                s.billing,
                crate::follow::feature,
            ) {
                let harness = Some(text_of(&ran["harness"]))
                    .filter(|h| !h.is_empty())
                    .unwrap_or(rt);
                part.insert("harness".into(), json!(harness));
                part.insert("effort".into(), json!(text_of(&ran["reasoning_effort"])));
                part.insert(
                    "profile_used".into(),
                    s.profile.as_ref().map_or(Value::Null, |p| json!(p)),
                );
                parts.push(part);
            }
        }
        if let Some(last) = parts.last() {
            let mut spent = last.clone();
            for k in ["input_tokens", "cached_tokens", "output_tokens"] {
                spent.insert(
                    k.into(),
                    json!(parts.iter().map(|p| count(&p[k])).sum::<i64>()),
                );
            }
            spent.remove("requests"); // each segment carries its own
            spent.insert("segments".into(), json!(parts));
            completion.insert("usage".into(), Value::Object(spent));
        }
        if drove.limited || continues {
            if let Some(saved) = source_saved.as_ref().filter(|_| source_continue()) {
                completion.insert("source_continuation".into(), json!(saved));
            }
        }
        if drove.limited {
            completion.insert("limited".into(), json!(true));
            // The provider's own reset, so the bot resumes then; only a server that takes the field is sent it.
            let reset = drove.resets_at.clone().or_else(|| {
                segments.last().and_then(|s| {
                    if crate::hosts::pi::is_gateway(s.config["model"].as_str()) {
                        gateway_reset.clone()
                    } else {
                        crate::hosts::codex_limits::turn_reset(
                            s.profile.as_deref().unwrap_or_default(),
                            &text_of(&s.config["runtime"]),
                            goal.failure.as_deref(),
                            goal.failed_at,
                            crate::util::epoch_s(),
                        )
                    }
                })
            });
            if let Some(at) = reset.filter(|_| crate::follow::feature("limit_resets_at")) {
                completion.insert("limit_resets_at".into(), json!(at));
            }
        }
        if drove.retryable && !drove.limited {
            completion.insert("retryable".into(), json!(true));
        }
        if let Some(f) = drove
            .failure
            .as_ref()
            .filter(|_| drove.outcome == "failed" && crate::follow::feature("run_failure"))
        {
            // The server holds and retries on this over its error's words (backend/models.py RunFailure).
            completion.insert("failure".into(), f.clone());
        }
        if continues {
            completion.insert("continues".into(), json!(true));
        }
        if held.is_some() {
            // The server held the bot's own login and it was never tried; with no fallback either, the turn ends
            // unstarted and the server settles it on the hold (backend/execution.py complete).
            completion.insert("primary_held".into(), json!(true));
        }
        if let Some(f) = &fallback {
            completion.insert("fallback".into(), json!(f));
            if primary_limited {
                completion.insert("primary_limited".into(), json!(true));
            }
        }
        if let Some(u) = &subscription_unavailable {
            completion.insert("subscription_unavailable".into(), u.clone());
        }
        if let Some((rt, reason)) = auth_rejected.as_ref().filter(|_| drove.outcome == "failed") {
            completion.insert(
                "auth_rejected".into(),
                json!({"runtime": rt, "reason": hosts::rejection_reason(rt, reason)}),
            );
        }
        let active = self.active.lock().unwrap().len();
        let mut completion = crate::perf::with_snapshot(Value::Object(completion), active)
            .await
            .as_object()
            .unwrap()
            .clone();
        mark("finished", &aid);
        // Where the turn's time went, up to here, kept with its result: saved before sending, so a resent result is
        // the same. An older server refuses the field (`run_timings`).
        if crate::follow::feature("run_timings") {
            if let Some(timings) = crate::flight::timings(&aid) {
                let timings = if crate::follow::feature("run_timings_turn") {
                    timings
                } else {
                    crate::flight::legacy(timings)
                };
                completion.insert("timings".into(), timings);
            }
        }
        // A nightly memory tidy pass commits and pushes nothing, whatever ended its turn: what it changed in its
        // checkout is discarded here, before the turn settles, and the run log says what it was (criterion 24).
        if crate::continuity::memory_pass(&attempt["config"]) {
            if let Some(p) = place.as_ref() {
                match self.discard_pass_place(p, &env).await {
                    Ok(changed) if changed.is_empty() => {}
                    Ok(changed) => self.diagnose(&aid, &format!("Nightly memory tidy: this pass changed {} in its checkout; those changes were discarded and nothing was committed or pushed.", changed.join(", "))),
                    Err(problem) => self.diagnose(&aid, &format!("Nightly memory tidy: could not discard this pass's checkout ({problem}); nothing was pushed.")),
                }
            }
        }
        let mut burst_pushed = false;
        if let Some(repository) = &burst_repository {
            if let Some(p) = place
                .as_ref()
                .filter(|p| flags.start_acknowledged.load(Ordering::SeqCst) && !p.disposable)
            {
                burst_pushed = !committed_secret
                    && skipped.is_empty()
                    && p.session_path.is_none()
                    && self
                        .publish_burst_checkout(&p.main_path, repository, &env, true)
                        .await;
                if !burst_pushed {
                    burst_checkout = Some("unpublished");
                } else {
                    crate::product_files::pushed(&bot);
                }
            }
            if let Some(problem) = burst_checkout {
                completion.insert("burst_checkout".into(), json!(problem));
                completion.insert("outcome".into(), json!("interrupted"));
            }
        }
        let settled: Result<(), String> = async {
            let id = aid.clone();
            if payer_returned {
                return self.state.off(move |s| s.phase(&id, "historical")).await;
            }
            let completion = self.state.off(move |s| s.finish(&id, &completion)).await?;
            mark("saved", &aid);
            let sent: Result<(), ApiError> = async {
                self.flush(&aid).await?;
                mark("flushed", &aid);
                if let Some(stream) = capture.take().and_then(|c| c.finish()) {
                    // Before completion, while the attempt is still this runner's; a capture is never worth a turn.
                    if let Err(e) = self.client.post(&format!("attempts/{aid}/capture"), &stream, Some(&format!("capture:{aid}"))).await {
                        log(&format!("Tico runner: {bot}: the stream capture for {aid} was not kept ({})", describe(&e)));
                    }
                }
                self.complete(&aid, &completion).await?;
                Ok(())
            }
            .await;
            match sent {
                Ok(()) => {
                    if drove.outcome == "completed" && burst_checkout.is_none() {
                        // The next turn on this thread forwards only what the room said after this.
                        if let Some(th) = &thread {
                            let (th, message) = (th.clone(), text_of(&attempt["message"]["id"]));
                            self.state.off(move |s| s.cursor(&th, Some(&message))).await?;
                        }
                    }
                    let id = aid.clone();
                    self.state.off(move |s| s.phase(&id, "synced")).await?;
                    if let Some(p) = place.as_ref().filter(|p| drove.outcome == "completed" && host.is_some() && !p.disposable && burst_checkout.is_none()) {
                        if burst_repository.is_none() && !committed_secret && p.session_path.is_none() && !crate::continuity::memory_pass(&attempt["config"]) {
                            self.publish(&bot, &execution_path, &env).await;
                        }
                        let closed = p.session_path.is_some() && self.task_closed(&attempt).await;
                        // A nightly memory tidy pass was discarded above and never pushes (criterion 24).
                        let pushed = if burst_repository.is_some() {
                            burst_pushed
                        } else if crate::continuity::memory_pass(&attempt["config"]) {
                            false
                        } else {
                            self.finish_place(p, &attempt, &env, &skipped, committed_secret).await
                        };
                        let relative: Vec<String> = skipped
                            .iter()
                            .map(|f| Path::new(f).strip_prefix(&execution_path).map_or_else(|_| f.clone(), |r| r.display().to_string()))
                            .collect();
                        // A task lane's commits carry their run's trailer; other lanes' commits sit beside them.
                        let own = !crate::sessions::is_shared(&config) && p.session_path.is_none();
                        self.after_completed(&attempt, &execution_path, pushed, &relative, &memory_before, own).await;
                        if closed {
                            self.drop_place(p, &env).await;
                        }
                    }
                    Ok(())
                }
                Err(e) if !e.retryable => {
                    // This computer holds the only copy of the result until the cloud takes it: say so out loud.
                    log(&format!("Tico runner: {bot}: {} result for {aid} refused ({}); kept on this Mac only", drove.outcome, describe(&e)));
                    let id = aid.clone();
                    self.state.off(move |s| s.phase(&id, "historical")).await?;
                    if drove.outcome == "completed" && (e.code == "escape" || e.code == "privacy") {
                        let mut refused = completion.clone();
                        refused["outcome"] = json!("failed");
                        refused["text"] = json!(format!("The hub refused this turn's reply: {}", e.detail));
                        let _ = self.client.post(&format!("attempts/{aid}/complete"), &refused, Some(&format!("complete:{aid}:refused"))).await;
                    }
                    Ok(())
                }
                Err(e) => Err(describe(&e)),
            }
        }
        .await;
        if let Some(s) = &self.socket {
            s.unregister(&token);
        }
        redact::release(&aid);
        // Worktree maintenance scrubs a closed task's snapshot with what this bot was last granted.
        self.lanes.keep_vault(&bot, vault.values.clone());
        vault.remove_files();
        crate::harness_tools::turn_done(&aid);
        // A turn that never started still drops its skills receipt's handle.
        crate::company_skills::receipt_landed(&aid).await;
        flags.done.store(true, Ordering::SeqCst);
        flags.done_notify.notify_waiters();
        renewer.abort();
        streamer.abort();
        self.forget_flush(&aid);
        crate::flight::turn_end(&aid, &bot, &ran_on, &drove.outcome, settled.is_ok());
        settled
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
        late_allocation: bool,
    ) -> Result<String, (bool, String)> {
        let mut last = String::new();
        for attempt in 0..2 {
            // A host that allocates at its spawn (Claude) resumes a thread without one: a kept place is not asked for.
            let placed = if late_allocation && attempt == 0 {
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
        let _ = self.state.append(aid, "diagnostic", &json!({"text": "Compacting the saved session before this turn (the last turn ran out of room)."}));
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
        let masked = redact::scrub_credentials(&scrub.scrub_text(&e.text), &[]);
        let cause: String = masked.chars().take(300).collect();
        let detail = if cause.is_empty() {
            String::new()
        } else {
            format!(" ({cause})")
        };
        let mut said = json!({"runner_error": cause, "error_type": e.kind});
        if e.text.starts_with(crate::sessions::PRIVATE_COPY_FAILED) {
            said["code"] = json!("private_checkout"); // older hubs recognize the terminal placement failure
        }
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
