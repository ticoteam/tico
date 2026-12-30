//! One turn, start to result: `Runner::execute`, which claims the lease, prepares and starts the harness, drives it,
//! and settles what it did.

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use tokio::sync::Notify;

use crate::client::ApiError;
use crate::drive::{from_person, tries, Drive, GoalRun, Segment};
use crate::env::{Env, EnvContext, Vault};
use crate::hosts::antigravity::AntigravityHost;
use crate::hosts::{self, Host, Settings};
use crate::profiles::{Profile, Unavailable};
use crate::redact::{self, Redactor};
use crate::runner::{describe, Runner};
use crate::util::{log, mark, text_of, truthy};

use super::after::Owed;
use super::start::{allocates_at_spawn, cold_sign_in, CLAUDE_COLD_START_HOLD_S};
use super::{
    adopted_key, capacity_continue, clear_epoch, commits_checked, count, drop_session,
    first_turn_key, keep_session, mask, postable, replacement_prompt, reply_parent, scrub_changes,
    scrub_reply, served, serves_session, session_key, source_continue, start_refusal,
    stateless_chat, thread_updates, tools_settled, unstopped, uses_turn_user, voice, Beside, Drove,
    Fail, Flags, Fresh, Meter, CHECKOUT_TIMEOUT, CONTINUE_LOST, OWN_INTERRUPT, RENEW_INTERVAL,
    UNREAD, VOICE_INTERRUPT_WAIT,
};

#[cfg(test)]
use super::tests;

/// How often a completed turn offers its result again to a hub that does not answer: about ten minutes, longer than a
/// hub's restart or update. Then it is left to recovery (`recover_output`), so an outage does not hold the lane for ever.
const SETTLE_TRIES: u32 = 32;

/// The wait after the `tries`-th unanswered offer: 1, 2, 4, 8 and 16 seconds, then 20.
fn settle_pause(tries: u32) -> Duration {
    if cfg!(test) {
        return Duration::from_millis(10);
    }
    Duration::from_secs((1 << tries.min(5)).min(20))
}

impl Runner {
    /// Whether a completed turn offers the hub its result again after `e`, once the pause before that is over.
    async fn settle_again(&self, aid: &str, bot: &str, e: &ApiError, tries: &mut u32) -> bool {
        if e.refused() || *tries >= SETTLE_TRIES || self.stopping() {
            return false;
        }
        if *tries == 0 {
            log(&format!(
                "Tico runner: {bot}: the result for {aid} is waiting for the hub ({})",
                describe(e)
            ));
        }
        tokio::time::sleep(settle_pause(*tries)).await;
        *tries += 1;
        true
    }

    /// Give back a turn whose row cannot be saved (`e`, as on a full disk). Nothing of it is on this computer, so no
    /// recovery would report it, and the server would wait for its lease to lapse.
    async fn never_saved(&self, aid: &str, bot: &str, e: &str) -> Result<(), String> {
        log(&format!(
            "Tico runner: {bot}: turn {aid} goes back unstarted: it could not be saved ({e})"
        ));
        let text = format!("This computer could not save the turn, so it did not start it: {e}");
        let back = json!({"outcome": "interrupted", "text": text, "last_seq": 0});
        self.complete(aid, &back)
            .await
            .map(|_| ())
            .map_err(|e| describe(&e))
    }

    /// One turn, start to result. Err only when the result could not be settled; the loop then saves an
    /// interrupted result for recovery.
    pub async fn execute(self: Arc<Self>, mut attempt: Value) -> Result<(), String> {
        let aid = text_of(&attempt["id"]);
        let bot = text_of(&attempt["bot"]);
        self.drain.register(&aid);
        // Pushes from the task's worktrees from here on are this turn's (crate::worktrees::pushes).
        let begun = crate::util::epoch_s() as i64;
        if let Err(e) = self.state.record(&attempt) {
            // Boxed, so that every other turn's future does not carry room for it.
            return Box::pin(self.never_saved(&aid, &bot, &e)).await;
        }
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
            ended: AtomicBool::new(false),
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
        let renewer = crate::lease::spawn(
            &self.client,
            aid.clone(),
            flags.clone(),
            renew_every,
            self.events.renewals(&bot),
        );
        let streamer = tokio::spawn(self.clone().stream_loop(
            aid.clone(),
            wake.clone(),
            flags.clone(),
        ));
        let beside = Beside {
            flags: flags.clone(),
            tasks: [renewer, streamer],
        };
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
        // Each checkout the turn was given and the commit it started from there, its own first.
        let mut started_at: Vec<(PathBuf, String)> = vec![];
        let _listed = redact::Listed(aid.clone());
        let mut segments: Vec<Segment> = vec![];
        let mut carried: BTreeMap<String, Value> = BTreeMap::new();
        // Steers their host has not recorded yet, kept here so no way a drive ends loses them (`settle_steers`).
        let mut steered: BTreeMap<String, Value> = BTreeMap::new();
        let mut auth_rejected: Option<(String, String)> = None;
        let mut selected: Option<Profile> = None;
        let mut subscription_unavailable: Option<Value> = None;
        let mut fallback: Option<String> = source_resume.as_ref().map(|s| s.harness.clone());
        // A call would drop, and a chat that keeps no session would start over: both get the longer limit too.
        if fallback.is_some() || fresh_chat {
            self.drain.cannot_resume(&aid);
        }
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
        // Asked before its host is made: any harness but Claude, whose process waits for `started`, and Codex, which
        // asks just before it starts one and not at all when the thread's kept one goes on.
        let asks_first = !allocates_at_spawn(&runtime) && runtime != "codex";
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
                self.enter_lanes(&attempt, &flags.ended).await.map_err(Fail::runtime)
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
            // The turn's company skills are read while it is placed (company_skills::early).
            let mut early_skills = held.is_none()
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
            // A disposable turn that is not a person's own chat (make page, a relationship's) asks for its GitHub tokens
            // with its own token, so they are scoped to that turn.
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
                s.begin(&token, &aid, &vault.granted, self.config.projects_dir());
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
                r.runs_on(vault.subscriptions.iter().map(|d| &d.id));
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
                    self.place_turn(p, &mut attempt, place_env, &flags.ended).await.map_err(Fail::placement)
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
            if !relationship {
                // git off the async threads: it can take a moment on a large checkout.
                let mut roots = vec![execution_path.clone()];
                roots.extend(p.add_dirs.iter().map(PathBuf::from));
                let (run, granted) = (aid.clone(), vault.granted.clone());
                started_at = crate::util::off_worker(move || {
                    let since = |root: PathBuf| (root.clone(), redact::mark(&root, &run, &granted));
                    roots.into_iter().map(since).collect()
                })
                .await;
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
            if side_run {
                self.drain.cannot_resume(&aid);
            }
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
                // Its thread is not saved: its next turn would resume the conversation's older one, without its work.
                if one_off {
                    self.drain.cannot_resume(&aid);
                }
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
            // The ask before a harness is allocated.
            if asks_first {
                self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
            } else {
                self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?;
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
            // Held until a Codex started here has its thread: few come up at once (start.rs `codex_start_place`).
            let mut coming_up = None;
            if !deferred {
                if matches!(&*h, Host::Codex(_)) {
                    coming_up = Some(self.during_drain(&aid, self.codex_start_place(&attempt, &flags)).await?);
                }
                h.start().await?;
                mark("harness_started", &aid);
            }
            // The bot's company skills, whichever harness runs the turn: one that is told to use a skill it was not
            // given searches the whole computer for it. A failure runs the turn without them.
            let company_skills =
                crate::company_skills::prepare_with(&self.client, &self.state.directory, &aid, &bot, early_skills.take()).await;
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
                gateway_limits: config.get("gateway_limits").cloned().unwrap_or(Value::Null),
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
                    None => {
                        coming_up = Some(self.during_drain(&aid, self.codex_start_place(&attempt, &flags)).await?);
                        h.start().await?
                    }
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
                    self.resume_saved(h, prev, &settings, &attempt, &flags, asks_first).await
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
                if resumed {
                    coming_up.take();
                }
                // The turn after a failed one for prompt-too-long: compact the saved thread first (one-shot flag). A
                // continuation compacts only the thread it continues; another one is left as it is for CONTINUE_LOST.
                let other = !continuing.is_empty() && prev != &continuing && thread.as_deref() != Some(continuing.as_str());
                if resumed && !voice_call && !other && truthy(config.get("compact_first")) && !truthy(refs.get("command")) {
                    let th = thread.clone().unwrap_or_default();
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                    // It can take minutes. A turn that ends meanwhile keeps its session: the host is stopped with it, and the
                    // server asks the next turn to compact.
                    let compacted = self.compact_saved(&aid, h, &th, effort.as_deref(), &runtime, rx, segments.last_mut().map(|s| &mut s.meter));
                    match self.during_drain(&aid, self.while_may_start(&flags, compacted)).await? {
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
                if asks_first {
                    self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                } else {
                    self.during_drain(&aid, self.keep_start_place(&attempt, &flags)).await?;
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
            drop(coming_up);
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
                let wait_for_sign_in = async {
                    let warm_by = Instant::now() + Duration::from_secs(CLAUDE_COLD_START_HOLD_S);
                    while Instant::now() < warm_by && crate::profiles::claude_token_cold(selected.as_ref()) {
                        if self.stopping() || flags.lost.load(Ordering::SeqCst) {
                            break;
                        }
                        tokio::time::sleep(Duration::from_millis(500)).await;
                    }
                };
                if let Host::Claude(claude) = &*h {
                    // Leave the host's failure event (with its drained stderr) for drive to settle.
                    tokio::select! {
                        _ = wait_for_sign_in => {},
                        _ = claude.wait_for_process_exit(&t) => {},
                    }
                } else {
                    wait_for_sign_in.await;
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
            drove = self.during_drain(&aid, self.drive(&d, rx, t, segments.last_mut().unwrap(), &mut carried, &mut steered, &mut auth_rejected, &mut goal)).await?;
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
            } else if let Some((f, why)) = crate::hosts::failure::codex_requirement(&e.text) {
                // Codex's managed requirements refuse the approval policy or sandbox every start asks for: the turn
                // fails once with the reason, and neither a retry nor a fallback asks again (backend/run_failures.py
                // terminal).
                let _ = self.state.append(&aid, "error", &json!({"error": why}));
                drove.outcome = "failed".into();
                drove.reply = why;
                drove.retryable = false;
                drove.failure = Some(
                    json!({"kind": f.class, "code": f.code, "retryable": f.retryable, "capacity": false}),
                );
                unavailable = false;
            } else if crate::hosts::failure::codex_routing_refused(&e.text) {
                // The plan's sign-in was refused before the turn began; a fallback still runs it.
                self.sign_in_refused(&aid, &mut drove);
                unavailable = true;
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
                // A checkout out of time goes back unstarted, and the server ends it when it keeps happening
                // (backend/run_diagnostics.py stuck): a fallback harness would run in the shared folder instead.
                unavailable =
                    e.kind != CHECKOUT_TIMEOUT && !OWN_INTERRUPT.iter().any(|p| e.text.contains(p));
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
        // A fallback Codex's managed requirements refused to start, in plain words (hosts::failure::codex_requirement).
        let mut hop_refused: Option<String> = None;
        // Whether the last fallback's own sign-in was refused before its turn: the turn ended on that login.
        let mut hop_signed_out = false;
        while let (Some(hop), true, Some(base)) = (pending.take(), prepared, base_env.clone()) {
            tried.push(crate::fallback::slot(&hop.runtime, &hop.model));
            uses.push(hop.runtime.clone());
            crate::harness_tools::turn_runtimes(&aid, &uses);
            // The primary's thread stays this conversation's: the fallback runs in a side session, from the task's
            // checkpoint or what the prompt replays, and the next turn on the primary resumes its own.
            if let Some(h) = &host {
                self.stop_host(h, &aid).await;
                // One the primary never read goes to the fallback.
                let _ = self
                    .settle_steers(&aid, h, &mut steered, &mut carried, true)
                    .await;
            }
            fallback = Some(hop.harness.clone());
            self.drain.cannot_resume(&aid);
            // What the turn came to before this hop: it stands again when the hop never started (below).
            let before_hop = std::mem::replace(&mut drove, Drove::interrupted());
            hop_refused = None;
            hop_signed_out = false;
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
                let allocated = flags.harness_allocated.load(Ordering::SeqCst);
                let coming_up = match (hop.runtime == "codex", allocated) {
                    (true, false) => Some(self.during_drain(&aid, self.codex_start_place(&attempt, &flags)).await?),
                    (true, true) => Some(self.during_drain(&aid, self.codex_start_turn(&flags)).await?),
                    (false, false) => {
                        self.during_drain(&aid, self.wait_start_place(&attempt, &flags)).await?;
                        None
                    }
                    (false, true) => None,
                };
                let h = host.insert(self.make_host(&bot, &hop.runtime, &hop_env, selected.as_ref(), tx)?);
                h.track_allocation(flags.harness_allocated.clone());
                h.set_attempt(&aid, redactor.clone());
                if let Some(c) = &capture {
                    h.set_capture(c);
                }
                let (limit, limit_name) = self.run_deadline(&aid, &config, vault.relay.as_ref())?;
                h.start().await?;
                let company_skills = crate::company_skills::prepare(&self.client, &self.state.directory, &aid, &bot).await;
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
                    gateway_limits: config.get("gateway_limits").cloned().unwrap_or(Value::Null),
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
                drop(coming_up);
                thread = Some(th.clone());
                // Said once the fallback's host is up: a hop that cannot start has run nothing.
                session = Some(if side_resumed {
                    crate::continuity::Session::resumed()
                } else {
                    crate::continuity::Session::new(crate::continuity::FALLBACK_SIDE, None)
                });
                self.note_session(&aid, &bot, session.as_ref());
                if held.is_some() || !flags.start_acknowledged.load(Ordering::SeqCst) {
                    // The primary never started (its login was held by the server, or refused before the start), so
                    // this host acknowledges the turn instead, before it acts.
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
                drove = self.during_drain(&aid, self.drive(&d, rx, t, segments.last_mut().unwrap(), &mut carried, &mut steered, &mut auth_rejected, &mut goal)).await?;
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
                } else if let Some((_, why)) = crate::hosts::failure::codex_requirement(&e.text) {
                    let _ = self.state.append(&aid, "error", &json!({"error": why}));
                    self.diagnose(
                        &aid,
                        &format!("The fallback {} did not start: {why}", hop.harness),
                    );
                    hop_refused = Some(why);
                } else if crate::hosts::failure::codex_routing_refused(&e.text) {
                    // After the note naming the hop, so the server holds this login and not the primary's
                    // (backend/login_holds.py chain).
                    self.sign_in_refused(&aid, &mut drove);
                    hop_signed_out = true;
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
            // The primary's sign-in was refused before the start, and this fallback never started either: a run that
            // only says it was interrupted would lose the refusal, and the next one would meet it again.
            let never_ran = hop_failed
                && !hop_signed_out
                && !start_refused
                && !flags.start_acknowledged.load(Ordering::SeqCst)
                && before_hop.failure.is_some();
            if (hop_refused.is_some() || never_ran) && held.is_none() && pending.is_none() {
                // The fallback never started, so the turn is what it was before the hop: the primary's limit decides
                // when it runs again, and the refusal is told in the run's errors above.
                drove = before_hop;
                fallback = None;
                if never_ran {
                    (auth_rejected, subscription_unavailable) = (None, None);
                }
            }
        }
        // A fallback its managed requirements refused ran nothing, whether or not its thread had come up.
        // One whose own sign-in was refused ends the turn on that login, as a refusal mid-turn does.
        let ended_there = hop_signed_out || acked && hop_refused.is_none();
        if let (Some(_), false, Some(f)) = (&held, ended_there, fallback.clone()) {
            // Sent away from a held login, its fallback failed before it acknowledged the turn: nothing ran. It ends
            // like a turn with no fallback ready, so the server settles it unstarted and the bot waits out the hold
            // instead of the job being leased to the same fallback again and again.
            // A start the server refused for good stays interrupted, so the server settles it as skipped.
            let why = match &hop_refused {
                Some(refused) => format!("{runtime} login held (usage limit); its fallback {f} did not start: {refused}"),
                None => format!("{runtime} login held (usage limit); its fallback {f} did not start on this computer"),
            };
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
        // saved-source contract; the primary session does not contain their work. A chat that keeps no session, and
        // a run beside the conversation's saved one, have no thread to continue either. A call is taken up again.
        let resumable = fallback.is_none()
            && !side_run
            && !one_off
            && (voice_call || !stateless_chat(&attempt));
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
            // What this turn left running shows in the app, where a person can stop it, from the next heartbeat.
            if let Some(thread) = thread.as_deref().filter(|_| kept) {
                if self.keeper.ran(thread, &aid) {
                    self.events.ask(&["heartbeat"]);
                }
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
                self.leftovers(&aid, pi.take_reports()).await;
                vault.turn_user = vault.turn_user.take().or(back.user);
                vault.relay = vault.relay.take().or(back.relay);
            }
            // The host has said all it will: a steer it never recorded is reported undelivered with the result, whether
            // the turn ended, was stopped, ran out of time or was cut off by a drain.
            let _ = self
                .settle_steers(&aid, h, &mut steered, &mut carried, true)
                .await;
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
        let scratch = if relationship {
            place
                .as_mut()
                .and_then(crate::sessions::Place::take_scratch)
        } else {
            None
        };
        let refreshed = vault
            .finish_turn(self.config.state_dir(), &aid, scratch)
            .await;
        // A login Codex refreshed is masked in the reply, changes and result before it is sent back.
        mask(&aid, &mut redactor, &mut vault, refreshed);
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
                #[cfg(test)]
                tests::dies_unchecked();
                let since = started_at.first().map_or("", |(_, since)| since.as_str());
                let tree = scrub_changes(r, &execution_path, since).await;
                let mut marked = std::mem::take(&mut started_at);
                // And those it made or attached itself, of which every commit no remote has may be its own.
                for made in self.socket.iter().flat_map(|s| s.made(&token)) {
                    let known = |root: &PathBuf| root.canonicalize().is_ok_and(|root| root == made);
                    if !marked.iter().any(|(root, _)| known(root)) {
                        marked.push((made, String::new()));
                    }
                }
                let unchecked = commits_checked(r, &aid, &vault.granted, marked, tree.looked).await;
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
                let (who, checkout) = (bot.clone(), execution_path.display().to_string());
                let kept: Vec<(String, String)> = tree
                    .held
                    .iter()
                    .map(|id| (id.clone(), String::new()))
                    .chain(unchecked.iter().cloned())
                    .collect();
                let looked = tree.looked;
                // The reply of a turn that goes on later may reach nobody, so the one it ends with says it.
                let goes_on = drove.yielded;
                let (left_out, untold) = self
                    .state
                    .off(move |s| {
                        let left_out = s.unreported(&who, &stamps).unwrap_or_default();
                        let told = if goes_on {
                            None
                        } else {
                            s.report(&checkout, &kept, looked).ok()
                        };
                        let untold =
                            told.unwrap_or_else(|| kept.into_iter().map(|(c, _)| c).collect());
                        (left_out, untold)
                    })
                    .await;
                for name in left_out {
                    let line = format!("left out of the commit: {name} ({})", reasons[&name]);
                    reply = if reply.is_empty() {
                        line
                    } else {
                        format!("{reply}\n\n{line}")
                    };
                }
                committed_secret = tree.committed || !tree.held.is_empty() || !unchecked.is_empty();
                if committed_secret {
                    log(&format!(
                        "Tico runner: {bot}: nothing was pushed: a commit contains a secret or is not checked for one"
                    ));
                }
                // The turn that made the commit always says so, and a later one only what no reply said yet.
                let mut whys = vec![];
                if tree.committed {
                    whys.push("a commit made this turn contains a secret");
                } else if untold.iter().any(|cause| tree.held.contains(cause)) {
                    whys.push("an earlier commit contains a secret");
                }
                // While git cannot read the commits, that is the one cause: each turn leaves a mark of its own then.
                let new = |cause: &String| {
                    if looked {
                        unchecked.iter().any(|(mark, _)| mark == cause)
                    } else {
                        whys.is_empty() && cause == UNREAD
                    }
                };
                if untold.iter().any(new) {
                    whys.push(
                        "what a turn that was cut off committed is not checked for secrets yet",
                    );
                }
                for why in whys {
                    let line = format!("not pushed: {why}");
                    reply = if reply.is_empty() {
                        line
                    } else {
                        format!("{reply}\n\n{line}")
                    };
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
            json!(if unsafe_yield {
                "".into()
            } else {
                postable(&reply)
            }),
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
        // The steps after the result has gone, saved with it: a runner that stops first does them when it is back.
        let done = drove.outcome == "completed" && burst_checkout.is_none();
        let memory_pass = crate::continuity::memory_pass(&attempt["config"]);
        let mut owed = Owed::default();
        if done {
            owed.cursor = thread
                .clone()
                .map(|th| (th, text_of(&attempt["message"]["id"])));
            owed.checkout = place
                .as_ref()
                .filter(|_| host.is_some())
                .and_then(|p| p.left(&skipped));
        }
        if let Some(left) = &mut owed.checkout {
            // A Burst turn's checkout went above; a nightly memory tidy pass was discarded there and never pushes
            // (criterion 24); a commit that holds a secret stays here.
            left.push = burst_repository.is_none() && !memory_pass && !committed_secret;
            left.pushed = burst_pushed;
        }
        // On the heap: these steps would make every turn's future, and the stack it is started from, that much larger.
        let settled: Result<(), String> = Box::pin(async {
            let id = aid.clone();
            if payer_returned {
                return self.state.off(move |s| s.phase(&id, "historical")).await;
            }
            let (unsaved, owes) = (completion, owed.saved());
            let mut completion = None;
            let mut tries = 0;
            let (sent, result) = loop {
                if completion.is_none() {
                    let (id, unsaved, owes) = (id.clone(), unsaved.clone(), owes.clone());
                    match self.state.off(move |s| s.finish(&id, &unsaved, owes.as_deref())).await {
                        Ok(saved) => {
                            mark("saved", &aid);
                            completion = Some(saved);
                        }
                        Err(e) => log(&format!("Tico runner: {bot}: could not save the result for {aid} ({e}); sending it unsaved")),
                    }
                }
                let kept = completion.is_some();
                let result = match &completion {
                    Some(saved) => saved.clone(),
                    None => {
                        // A disk too full to write is still read, and the hub is the one that has to have the result.
                        let (id, unsaved) = (id.clone(), unsaved.clone());
                        self.state.off(move |s| s.unsaved(&id, &unsaved)).await?
                    }
                };
                let sent: Result<(), ApiError> = async {
                    self.flush(&aid).await?;
                    mark("flushed", &aid);
                    if let Some(stream) = capture.take().and_then(|c| c.finish()) {
                        // Before completion, while the attempt is still this runner's; a capture is never worth a turn.
                        if let Err(e) = self.client.post(&format!("attempts/{aid}/capture"), &stream, Some(&format!("capture:{aid}"))).await {
                            log(&format!("Tico runner: {bot}: the stream capture for {aid} was not kept ({})", describe(&e)));
                        }
                    }
                    self.complete(&aid, &result).await?;
                    Ok(())
                }
                .await;
                // Recovery sends a saved result and then does the steps below, but only on its next pass: a completed
                // turn waits here for a hub that is restarting, so the turn after it starts from its commits. A result
                // that could not be saved is nowhere else.
                let again = match &sent {
                    Err(e) if drove.outcome == "completed" || !kept => self.settle_again(&aid, &bot, e, &mut tries).await,
                    _ => false,
                };
                if !again {
                    break (sent, result);
                }
            };
            match sent {
                Ok(()) => {
                    if let Some((th, message)) = owed.cursor.clone() {
                        self.state.off(move |s| s.cursor(&th, Some(&message))).await?;
                    }
                    let id = aid.clone();
                    self.state.off(move |s| s.phase(&id, "synced")).await?;
                    #[cfg(test)]
                    if tests::dies_owing() {
                        return Ok(());
                    }
                    if let (Some(p), Some(left)) = (&place, &owed.checkout) {
                        let closed = p.session_path.is_some() && self.task_closed(&attempt).await;
                        self.send_checkout(left, &attempt, &env).await;
                        if closed {
                            self.drop_place(p, &env).await;
                        }
                    }
                    let id = aid.clone();
                    let _ = self.state.off(move |s| s.paid(&id)).await; // done again after a restart otherwise
                    Ok(())
                }
                // A hub that does not know this computer has said nothing about the result: recovery offers it again.
                Err(e) if e.refused() && e.status != 401 => {
                    // This computer holds the only copy of the result until the cloud takes it: say so out loud.
                    log(&format!("Tico runner: {bot}: {} result for {aid} refused ({}); kept on this computer only", drove.outcome, describe(&e)));
                    if drove.outcome == "completed" {
                        let mut tries = 0;
                        while let Err(unsaid) = self.say_refused(&aid, &result, &e).await {
                            if !self.settle_again(&aid, &bot, &unsaid, &mut tries).await {
                                return Err(describe(&unsaid)); // recovery offers the result, and says this, again
                            }
                        }
                    }
                    let id = aid.clone();
                    self.state.off(move |s| s.phase(&id, "historical")).await?;
                    Ok(())
                }
                Err(e) => Err(describe(&e)),
            }
        })
        .await;
        if let Some(s) = &self.socket {
            s.unregister(&token);
        }
        redact::release(&aid);
        // Worktree maintenance scrubs a closed task's snapshot with what this bot was last granted.
        self.lanes.keep_vault(&bot, vault.values.clone());
        crate::harness_tools::turn_done(&aid);
        // A turn that never started still drops its skills receipt's handle.
        crate::company_skills::receipt_landed(&aid).await;
        drop(beside);
        self.forget_flush(&aid);
        crate::flight::turn_end(&aid, &bot, &ran_on, &drove.outcome, settled.is_ok());
        settled
    }
}
