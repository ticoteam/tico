//! The run loop (`Runner.run`, `tick`, `maintain`, `recover_output` in the old Python runner): heartbeat with
//! readiness, claims on the event stream's word, recovery of results a restart left behind, and one tokio
//! task per turn (runner-rs/src/execute.rs).

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use futures_util::stream::{FuturesUnordered, StreamExt};
use serde_json::{json, Map, Value};
use tokio::task::JoinHandle;

use crate::client::{ApiError, Client};
use crate::config::{machine_capacity, Config};
use crate::events::{is_hub_down, Events, BACKUP_POLL_S, HEARTBEAT_LIVE_S};
use crate::gitcred::{CredentialSocket, TokenCache};
use crate::readiness;
use crate::sandbox::Activity;
use crate::state::{State, Unfinished};
use crate::util::{log, mark, text_of};
use crate::wire::{decode, ClaimAnswer, EventsAnswer, HeartbeatAnswer};

/// The protocol and source version: what the shim matches against runner_support/version.py and what Health checks (a
/// semver). Not the release; see RUNNER_RELEASE.
pub const RUNNER_VERSION: &str = "0.5.4";
/// The release this binary was built for: build.rs stamps TICO_VERSION ("dev" for a source build). Used where the
/// runner reports what it is: the startup log, `--release`, and panic reports.
pub const RUNNER_RELEASE: &str = env!("TICO_RUNNER_RELEASE");
/// The folders of the state directory that hold only the token files kept processes read (crate::warm), pi's and the
/// other harnesses'.
pub const PI_TOKENS: &str = "pi";
pub const KEPT_TOKENS: &str = "kept";
const CLAIM_EVERY: f64 = 0.25;
const CLAIM_IDLE_MAX: f64 = 2.0;
const CLAIM_HINT_S: f64 = 150.0;
/// Free space on the state's volume below which no new work is taken: about what the store's log takes before it is
/// folded in, so that a turn's row and events can be saved (`holds_for_disk`). No more than that, as a small disk that
/// stays nearly full still does its work.
pub const CLAIM_ROOM: u64 = 4 << 20;
/// The claimed turns, parked ones included, a server that grants start places lets this computer hold for each turn it
/// may run (backend/start_places.py LIVE_CAP_FACTOR).
const CLAIMS_PER_PLACE: usize = 2;
/// Claims open at once while turns wait in line at the server, which answers a claim with one turn at most: the line's
/// delay and the server's work for one turn then overlap with the next one's. Two, because the server chooses a turn
/// before it takes the write lock: with more, they often choose the same one and choose again, and four took it twice
/// the processor time and longer than two.
const CLAIMS_AT_ONCE: usize = 2;
/// How the place of a claim that is on its way begins among the `places`: it is no turn.
pub(crate) const CLAIM_PLACE: &str = "<claim ";
/// Keys whose values move on every report without anything having changed (service.py VOLATILE).
const VOLATILE: &[&str] = &[
    "free_bytes",
    "checked_at",
    "reported_at",
    "at",
    "mono",
    "server_time",
];

/// An executing attempt's cancellation handle and harness `TICO_TURN_MARK` values, for `memory_watchdog`.
pub(crate) struct LiveTurn {
    pub(crate) flags: Arc<crate::execute::Flags>,
    pub(crate) marks: Vec<String>,
}

/// Removes an attempt from `Runner::live_turns` when `execute` returns or unwinds.
pub(crate) struct LiveTurnGuard {
    aid: String,
    turns: Arc<Mutex<HashMap<String, LiveTurn>>>,
}

impl Drop for LiveTurnGuard {
    fn drop(&mut self) {
        self.turns
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .remove(&self.aid);
    }
}

pub struct Runner {
    /// runner.json as read at start; its subscription profiles are read again by `config_now`.
    pub config: Config,
    /// runner.json as last read well, for its profiles while the file can't be read.
    profiles_read: Mutex<Map<String, Value>>,
    pub client: Client,
    /// The runner's hub over a pool kept for turns' `credential-runtime` reads, whose answers may each take 15 s
    /// (env::turn_environment): every turn reuses its connections instead of opening one of its own.
    pub(crate) credentials: Client,
    pub state: State,
    pub events: Arc<Events>,
    pub stop: AtomicBool,
    pub(crate) drain: crate::drain::Drain,
    pub capacity: usize,
    /// How many turns may hold a place: the owner's "Turns at once" from the last heartbeat reply, or the machine's
    /// capacity while none is set (config::turn_limit). Only new starts read it; running turns keep their places.
    pub turn_limit: AtomicUsize,
    pub tokens: Arc<TokenCache>,
    pub socket: Option<CredentialSocket>,
    /// Attempts with a live worker here; recovery leaves them alone.
    pub active: Mutex<HashSet<String>>,
    /// Live attempt handles (`Flags` + current harness `TICO_TURN_MARK`s) for `memory_watchdog`.
    pub(crate) live_turns: Arc<Mutex<HashMap<String, LiveTurn>>>,
    /// Workers preparing or running, including one whose lease lapsed while its process still runs.
    pub places: Mutex<HashSet<String>>,
    /// Fresh Linux memory readings hold preparation at 85% until below 80%, independently of diagnostics.
    pub(crate) memory_hold: Mutex<bool>,
    /// Turns that got their place moments ago, whose memory a reading does not show yet (execute/start.rs).
    pub(crate) starting: Mutex<Vec<crate::execute::Starting>>,
    /// Codex app-servers that may come up at once (execute/start.rs `codex_start_place`).
    pub(crate) codex_starts: Arc<tokio::sync::Semaphore>,
    /// When a kept harness was last let go for a start that waits for memory.
    pub(crate) idle_freed: Mutex<Option<Instant>>,
    /// The disk of the runner's state is too full to take work (`holds_for_disk`).
    disk_hold: AtomicBool,
    /// Fresh Linux PSI memory pressure (`some avg10`) holds preparation at 10% until below 5%.
    pub(crate) psi_hold: Mutex<bool>,
    /// One push or history publish at a time on this computer.
    pub push_lock: tokio::sync::Mutex<()>,
    /// Held while a plan's leased sign-in refresh runs here (claude_login.rs): ending it part way loses the login.
    pub(crate) plan_refresh: tokio::sync::Mutex<()>,
    pub sign_in: crate::signin::SignIn,
    /// The last history-publish failure per bot, so it is logged when it changes.
    pub publish_notes: Mutex<HashMap<String, String>>,
    /// The bots whose missing repository is being fetched (crate::fetchrepo fetch_missing).
    pub fetching: crate::fetchrepo::Fetches,
    pub attempt_bots: Mutex<HashMap<String, String>>,
    pub runtime_rows: Mutex<Map<String, Value>>,
    /// The last readiness probe (readiness::probe_all): what the heartbeat's rows are composed from.
    pub probed: Mutex<readiness::Probed>,
    /// Held across a whole probe (probe_now), so probes run one at a time and the rows stored are from the newest reads.
    pub probe_gate: tokio::sync::Mutex<()>,
    names: Mutex<Option<Value>>,
    /// Lane and checkout locks, live turns' lanes, the repositories this computer holds (sessions.rs).
    pub lanes: Arc<crate::sessions::Lanes>,
    pub worktrees: Arc<crate::worktrees::Worktrees>,
    /// The clean-up this computer runs by itself when its workspace volume runs low (crate::disk_clean).
    pub(crate) disk_clean: Arc<crate::disk_clean::DiskClean>,
    /// Each bot's session worktrees here and their size, measured now and then (crate::session_sizes).
    pub(crate) session_sizes: Arc<crate::session_sizes::SessionSizes>,
    /// The server takes `record_updated` on worktree reports (its heartbeat reply said so).
    worktree_stamp: AtomicBool,
    /// The server accepts short start reservations; claims opt in only after its heartbeat says so.
    start_places: AtomicBool,
    /// The claims whose answers never came back: key, body and first send. The next claims send them again, so a job the
    /// server leased meanwhile is handed over instead of stranded until its lease runs out (Dev 612).
    unanswered_claims: Mutex<Vec<(String, Value, Instant)>>,
    /// The server takes runtimes' `credential_source` (its heartbeat reply said so); until then it is left out.
    credential_source: AtomicBool,
    /// The server takes the signed-in account and the 5-hour window (its heartbeat reply said so); until then
    /// they stay on this computer.
    accounts: AtomicBool,
    /// One upload at a time per attempt. The lock holds the highest seq the server acknowledged to this process,
    /// which can be ahead of the stored ack while that is being written (`Bounds::ack_unlocked`).
    flush_locks: Mutex<HashMap<String, Arc<tokio::sync::Mutex<i64>>>>,
    /// Held by the one pass that does what finished turns still owe (`pay_owed`).
    pub(crate) paying: tokio::sync::Mutex<()>,
    /// Attempts whose first streamed text has reached the server (one timing mark each).
    pub first_posted: Mutex<HashSet<String>>,
    /// Voice call attempts: their text goes up as it is written, never paced (speech waits on it).
    pub unpaced: Mutex<HashSet<String>>,
    /// Turns streaming on this runner and recent upload times: how long later text waits (crate::upload_pace).
    pub upload_load: crate::upload_pace::Load,
    pub upload_bounds: crate::upload_pace::Bounds,
    /// The last `runners/assignments` answer. A writer replaces the Arc; a reader takes a clone of it, not the list.
    pub(crate) assignments: Mutex<Arc<Vec<Value>>>,
    burst: Mutex<Vec<Value>>,
    /// How many answers from the server `assignments` has held: none yet while it is the empty list it starts with.
    pub(crate) assignments_answers: AtomicU64,
    published: Mutex<HashMap<String, Option<(i128, u64)>>>,
    beat: Mutex<Option<(String, Instant)>>,
    /// When a person asked for a restart (the Restart button): the runner exits once no turn runs, and claims
    /// no new work so that moment comes; unstarted turns are handed back.
    restart: Mutex<Option<Instant>>,
    /// When that restart arrived, ISO-8601 UTC: every heartbeat says so until the runner has restarted, so Health
    /// names the restart, not a Tico bug, for the work it holds back (backend/health.py `restarting`).
    restart_since: Mutex<Option<String>>,
    /// A restart was asked for on a runner nothing would start again: said once.
    restart_refused: AtomicBool,
    /// When the container was told to stop (`docker stop`, a host update): no new claims, the running turns
    /// finish, then the runner exits; a turn still going after STOP_DRAIN_S is interrupted (fn shut_down).
    shutdown: Mutex<Option<Instant>>,
    /// pi processes kept between a thread's turns (hosts/pi.rs Pool).
    pub pi: Arc<crate::hosts::pi::Pool>,
    /// Harness sessions kept between a thread's turns (crate::keeper): Antigravity's and Claude's.
    pub keeper: Arc<crate::keeper::Keeper>,
    /// What each bot's bot.yaml adds: tools, MCP servers, watchers (crate::perbot).
    pub perbot: crate::perbot::PerBot,
    /// The commands agents run on this computer (crate::jobs).
    jobs: Arc<crate::jobs::Jobs>,
}

pub fn platform() -> &'static str {
    match std::env::consts::OS {
        "macos" => "darwin",
        other => other,
    }
}

/// The value without its volatile keys, with object keys sorted, as `json.dumps(steady(v), sort_keys=True)`.
/// The hub refuses a request body over 2,000,000 bytes (413, backend/app.py); a heartbeat or an events upload stays
/// under this, with room for what the client adds.
pub const HUB_BODY_BYTES: usize = 1_800_000;

/// The `{"events": [...]}` body of the first `rows` that fit in `limit` bytes, at most `cap` of them and at least one,
/// and how many it took. Each row is encoded once, for its size and for the upload alike.
fn events_body(rows: &[Value], limit: usize, cap: usize) -> (Vec<u8>, usize) {
    let mut body = br#"{"events":["#.to_vec();
    let mut taken = 0;
    for row in rows.iter().take(cap.max(1)) {
        let before = body.len();
        if taken > 0 {
            body.push(b',');
        }
        body.extend(serde_json::to_vec(row).unwrap_or_default());
        if taken > 0 && body.len() + b"]}".len() > limit {
            body.truncate(before);
            break;
        }
        taken += 1;
    }
    body.extend_from_slice(b"]}");
    (body, taken)
}

/// At the end of a text cut out of an event the hub would refuse whole.
const EVENT_CUT: &str = "\n\n(Cut here: this was too large to send whole.)";
/// An event this small that is still too large is not what the hub refuses.
const EVENT_LEAST: usize = 1_000;

/// Every text in `value` longer than `most` bytes, cut to that, with the note that it was.
fn cut_texts(value: &mut Value, most: usize) {
    match value {
        Value::String(text) if text.len() > most => {
            let mut end = most;
            while !text.is_char_boundary(end) {
                end -= 1;
            }
            text.truncate(end);
            text.push_str(EVENT_CUT);
        }
        Value::Array(items) => items.iter_mut().for_each(|v| cut_texts(v, most)),
        Value::Object(fields) => fields.values_mut().for_each(|v| cut_texts(v, most)),
        _ => {}
    }
}

/// The body of one event too large for the hub, with only its long texts cut to make it fit in `limit` bytes; one with
/// too many small texts for that becomes a note. The same row and limit always give the same event: one whose answer
/// was lost is sent again, and the hub refuses a seq that comes back with other content.
fn shortened_body(row: &mut Value, limit: usize) -> Vec<u8> {
    let mut most = limit / 2;
    while most >= 100 {
        cut_texts(&mut row["payload"], most);
        let (body, _) = events_body(std::slice::from_ref(row), limit, 1);
        if body.len() <= limit {
            return body;
        }
        most /= 2;
    }
    row["payload"] = json!({"text": "(This was too large to send.)"});
    events_body(std::slice::from_ref(row), limit, 1).0
}

/// A heartbeat the hub refused as too large, made smaller: half the AGENT.md files it carried, else no Mail
/// instructions this time (both are sent again). False when neither is left to drop.
fn shrink_instructions(body: &mut Value) -> bool {
    if let Some(files) = body["agent_instructions"]
        .as_object_mut()
        .filter(|m| !m.is_empty())
    {
        let keep = files.len() / 2;
        let rest: Vec<String> = files.keys().skip(keep).cloned().collect();
        for bot in rest {
            files.remove(&bot);
        }
        return true;
    }
    match body["mail_agent_instructions"]
        .as_object_mut()
        .filter(|m| !m.is_empty())
    {
        Some(mail) => {
            mail.clear();
            true
        }
        None => false,
    }
}

fn steady(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m
                .keys()
                .filter(|k| !VOLATILE.contains(&k.as_str()))
                .collect();
            keys.sort();
            Value::Object(
                keys.into_iter()
                    .map(|k| (k.clone(), steady(&m[k])))
                    .collect(),
            )
        }
        Value::Array(a) => Value::Array(a.iter().map(steady).collect()),
        other => other.clone(),
    }
}

pub fn describe(e: &ApiError) -> String {
    if e.status > 0 {
        format!("HTTP {}: {}", e.status, e.detail)
    } else {
        e.detail.clone()
    }
}

impl Runner {
    pub fn new(mut config: Config, client: Client, state: State) -> Runner {
        if crate::config::retire_old_capacity(&mut config.data) {
            if let Err(e) = config.save() {
                log(&format!("Tico runner: could not save runner.json ({e})"));
            }
        }
        // The warm Antigravity processes' homes, from before each turn started its own: their conversation records
        // are keyed by model and effort, so nothing reads them now (hosts/antigravity.rs keeps its own under agy/).
        let _ = std::fs::remove_dir_all(state.directory.join("antigravity"));
        let projects_dir = config.projects_dir();
        let repositories = Arc::new(crate::repositories::Repositories::new(
            &projects_dir,
            &state.directory,
            client.clone(),
        ));
        let _ = crate::repositories::MIRRORS.set(repositories.clone());
        let worktrees = Arc::new(crate::worktrees::Worktrees::new(
            &projects_dir,
            client.clone(),
        ));
        let capacity = machine_capacity(config.data.get("capacity"));
        let drain_limit = config
            .data
            .get("drain_timeout_seconds")
            .and_then(Value::as_u64)
            .filter(|s| *s > 0)
            .map(Duration::from_secs);
        Runner {
            profiles_read: Mutex::new(config.data.clone()),
            config,
            credentials: client.with_read_timeout(15),
            client,
            events: Events::new(),
            stop: AtomicBool::new(false),
            drain: crate::drain::Drain::new(drain_limit),
            capacity,
            turn_limit: AtomicUsize::new(capacity),
            tokens: Arc::new(TokenCache::new()),
            socket: None,
            active: Mutex::new(HashSet::new()),
            live_turns: Arc::new(Mutex::new(HashMap::new())),
            places: Mutex::new(HashSet::new()),
            memory_hold: Mutex::new(false),
            starting: Mutex::default(),
            codex_starts: crate::execute::codex_starts(),
            idle_freed: Mutex::default(),
            disk_hold: AtomicBool::new(false),
            psi_hold: Mutex::new(false),
            push_lock: tokio::sync::Mutex::new(()),
            plan_refresh: tokio::sync::Mutex::new(()),
            sign_in: crate::signin::SignIn::new(&projects_dir),
            publish_notes: Mutex::new(HashMap::new()),
            fetching: Arc::default(),
            attempt_bots: Mutex::new(HashMap::new()),
            runtime_rows: Mutex::new(Map::new()),
            probed: Mutex::new(readiness::Probed::default()),
            probe_gate: tokio::sync::Mutex::new(()),
            names: Mutex::new(None),
            lanes: Arc::new(crate::sessions::Lanes::new(repositories)),
            worktrees,
            disk_clean: Arc::new(crate::disk_clean::DiskClean::new()),
            session_sizes: Arc::new(crate::session_sizes::SessionSizes::new()),
            worktree_stamp: AtomicBool::new(false),
            start_places: AtomicBool::new(false),
            unanswered_claims: Mutex::new(Vec::new()),
            credential_source: AtomicBool::new(false),
            accounts: AtomicBool::new(false),
            flush_locks: Mutex::new(HashMap::new()),
            paying: tokio::sync::Mutex::new(()),
            first_posted: Mutex::new(HashSet::new()),
            unpaced: Mutex::new(HashSet::new()),
            upload_load: crate::upload_pace::Load::default(),
            upload_bounds: crate::upload_pace::ADAPTIVE,
            assignments: Mutex::new(Arc::new(vec![])),
            burst: Mutex::new(vec![]),
            assignments_answers: AtomicU64::new(0),
            published: Mutex::new(HashMap::new()),
            beat: Mutex::new(None),
            restart: Mutex::new(None),
            restart_since: Mutex::new(None),
            restart_refused: AtomicBool::new(false),
            shutdown: Mutex::new(None),
            pi: Arc::new(crate::hosts::pi::Pool::new(
                state.directory.join(PI_TOKENS),
                capacity.max(8),
            )),
            keeper: Arc::new(crate::keeper::Keeper::new(
                state.directory.join(KEPT_TOKENS),
                capacity.max(8),
            )),
            state,
            perbot: crate::perbot::PerBot::default(),
            jobs: Arc::default(),
        }
    }

    pub fn stopping(&self) -> bool {
        self.stop.load(Ordering::SeqCst)
    }

    /// Track an executing attempt's `Flags` and harness marks until the returned guard drops.
    pub(crate) fn register_live_turn(
        &self,
        aid: &str,
        flags: &Arc<crate::execute::Flags>,
    ) -> LiveTurnGuard {
        self.live_turns
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .insert(
                aid.to_string(),
                LiveTurn {
                    flags: flags.clone(),
                    marks: vec![],
                },
            );
        LiveTurnGuard {
            aid: aid.to_string(),
            turns: self.live_turns.clone(),
        }
    }

    /// Record the harness `TICO_TURN_MARK` values owned by an executing attempt.
    pub(crate) fn set_live_turn_marks(&self, aid: &str, marks: Vec<String>) {
        if let Some(entry) = self
            .live_turns
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .get_mut(aid)
        {
            for mark in marks {
                if !mark.is_empty() && !entry.marks.contains(&mark) {
                    entry.marks.push(mark);
                }
            }
        }
    }

    /// Whether this runner is stopping, restarting, or draining and must not start new background work.
    pub(crate) fn closing_work(&self) -> bool {
        self.stopping()
            || self.shutdown.lock().unwrap().is_some()
            || self.restart.lock().unwrap().is_some()
            || self.drain.claims_closed()
            || crate::follow::shared().is_some_and(|f| f.draining())
    }

    /// A stop that lets the running turns finish (a container's SIGTERM, whose grace is 15 minutes). A second
    /// stop, or SIGINT, stops at once.
    pub fn shut_down(&self) {
        let mut at = self.shutdown.lock().unwrap();
        if at.is_none() {
            *at = Some(Instant::now());
            if crate::follow::feature("runner_drain") {
                // Docker kills the container at the end of its grace: running turns are saved before that.
                self.drain.stop(Instant::now());
            }
            log("Tico runner: stopping; taking no new work and letting the running turns finish");
        } else {
            self.stop.store(true, Ordering::SeqCst);
        }
        self.events.wake.notify_one();
    }

    /// GET config's names, kept once read; a failure keeps the defaults and asks again next turn.
    pub async fn names(&self) -> crate::prompt::Names {
        let known = self.names.lock().unwrap().clone();
        if let Some(c) = known {
            return crate::prompt::Names::from_config(Some(&c));
        }
        match self.client.get("config").await {
            Ok(c) => {
                *self.names.lock().unwrap() = Some(c.clone());
                crate::prompt::Names::from_config(Some(&c))
            }
            Err(_) => crate::prompt::Names::from_config(None),
        }
    }

    /// The last `runners/assignments` answer, shared: a read is a pointer copy, not a copy of every bot's row.
    pub fn assignments_seen(&self) -> Arc<Vec<Value>> {
        Arc::clone(&self.assignments.lock().unwrap())
    }

    /// Whether `assignments_seen` is an answer the server gave, not the empty list before the first full pass.
    pub fn assignments_read(&self) -> bool {
        self.assignments_answers() > 0
    }

    /// How many times the server has answered with the assignments: a larger number later is a newer answer.
    pub(crate) fn assignments_answers(&self) -> u64 {
        self.assignments_answers.load(Ordering::SeqCst)
    }

    /// Stderr has its own capped row, never repeated in the event outbox or ordinary event stream.
    pub(crate) fn attempt_events(
        &self,
        aid: &str,
        redactor: Option<Arc<crate::redact::Redactor>>,
    ) -> (
        crate::hosts::Events,
        tokio::sync::mpsc::UnboundedReceiver<Value>,
    ) {
        let (input, mut rx) = tokio::sync::mpsc::unbounded_channel::<Value>();
        let (out, events) = tokio::sync::mpsc::unbounded_channel();
        let state = self.state.clone();
        let aid = aid.to_string();
        tokio::spawn(async move {
            while let Some(ev) = rx.recv().await {
                if ev["kind"] == "diagnostic"
                    && (ev.get("stderr_tail").is_some() || ev["failed_tool"].is_object())
                {
                    // A plan token its CLI refreshed since may be in what it said: masked before it is kept.
                    crate::model_subscriptions::notice_refreshes();
                }
                if ev["kind"] == "diagnostic" && ev.get("stderr_tail").is_some() {
                    let text = crate::util::text_of(&ev["stderr_tail"]);
                    let own = redactor.as_deref();
                    let text = crate::redact::scrub_credentials_with(&text, own.as_slice());
                    let id = aid.clone();
                    let _ = state.off(move |s| s.stderr(&id, &text)).await;
                } else if ev["kind"] == "diagnostic" && ev["failed_tool"].is_object() {
                    // A failed call's command and output tail: its own capped rows, never an event.
                    let detail = crate::run_diagnostics::scrub_failed_tool(
                        &ev["failed_tool"],
                        redactor.as_deref(),
                    );
                    let id = aid.clone();
                    let _ = state.off(move |s| s.failed_tool(&id, &detail)).await;
                } else {
                    let _ = out.send(ev);
                }
            }
        });
        (input, events)
    }

    async fn upload_stderr(&self, aid: Option<&str>) {
        if !crate::follow::feature("run_diagnostics") {
            return;
        }
        let filter = aid.map(str::to_string);
        let pending = self
            .state
            .off(move |s| s.pending_stderr(filter.as_deref()))
            .await
            .unwrap_or_default();
        for (id, tail, revision) in pending.into_iter().take(10) {
            // Diagnostics never hold up a run result through network retries. The capped row retries on maintenance.
            let sent = tokio::time::timeout(
                Duration::from_secs(2),
                self.client.post(
                    &format!("attempts/{id}/diagnostics"),
                    &json!({"tail": tail}),
                    None,
                ),
            )
            .await;
            if matches!(sent, Ok(Ok(_)))
                || matches!(&sent, Ok(Err(e)) if (400..500).contains(&e.status) && e.status != 429 && e.status != 408)
            {
                let _ = self.state.off(move |s| s.stderr_sent(&id, revision)).await;
            }
        }
        let filter = aid.map(str::to_string);
        let failed = self
            .state
            .off(move |s| s.pending_failed_tools(filter.as_deref()))
            .await
            .unwrap_or_default();
        for (id, rows) in failed.into_iter().take(10) {
            let details: Vec<&Value> = rows.iter().map(|(_, d)| d).collect();
            let sent = tokio::time::timeout(
                Duration::from_secs(2),
                self.client.post(
                    &format!("attempts/{id}/diagnostics"),
                    &json!({"failed_tools": details}),
                    None,
                ),
            )
            .await;
            if matches!(sent, Ok(Ok(_)))
                || matches!(&sent, Ok(Err(e)) if (400..500).contains(&e.status) && e.status != 429 && e.status != 408)
            {
                let items: Vec<String> = rows.into_iter().map(|(item, _)| item).collect();
                let _ = self
                    .state
                    .off(move |s| s.failed_tools_sent(&id, &items))
                    .await;
            }
        }
    }

    /// Send the attempt's unacknowledged events, 100 and at most HUB_BODY_BYTES at a time, keyed on their seq range so
    /// a retry is one write. A single event over that goes up shortened, as a refused one would hold up every event
    /// after it and end the turn without its reply.
    /// Only the events recorded when it starts (once it holds the attempt's flush lock): one recorded during an
    /// upload waits for the next flush, which its append's wake asks for, so a slow server does not turn one flush
    /// into back-to-back uploads of a few deltas each (crate::upload_pace paces those).
    ///
    /// With `Bounds::ack_unlocked`, the store's slow steps stay off the next upload's path: the rows are read on the
    /// store's reader connection, and the lock is released as soon as the server answers, before the ack is written
    /// (a write queued behind every turn's appends). A tool line or a turn's first text recorded meanwhile then
    /// waits only for the upload in flight. The ack the lock holds keeps the next read from sending those rows again;
    /// if the process dies before the stored ack catches up, they are sent again and the server skips them.
    pub async fn flush(&self, aid: &str) -> Result<(), ApiError> {
        let lock = self
            .flush_locks
            .lock()
            .unwrap()
            .entry(aid.to_string())
            .or_default()
            .clone();
        let unlocked = self.upload_bounds.ack_unlocked;
        let mut held = Some(lock.lock().await);
        // Rows from before a restart are not in the in-memory outbox: then everything pending.
        let upto = if self.upload_bounds.flush_snapshot {
            self.state.outbox.last_seq(aid).unwrap_or(i64::MAX)
        } else {
            i64::MAX
        };
        // A server that refused a prefix as too large (413) takes it in halves, and then a single event cut by half.
        let mut cap = usize::MAX;
        let mut most = HUB_BODY_BYTES;
        loop {
            let acked = match held.as_mut() {
                Some(guard) => guard,
                None => held.insert(lock.lock().await),
            };
            let after = **acked;
            let id = aid.to_string();
            let mut batch = self
                .state
                .off(move |s| {
                    if unlocked {
                        s.pending_after(&id, after)
                    } else {
                        s.pending(&id)
                    }
                })
                .await
                .map_err(|e| ApiError::new("state", e, 0, false))?;
            batch.retain(|e| e["seq"].as_i64().is_some_and(|seq| seq <= upto));
            if batch.is_empty() {
                return Ok(());
            }
            let (mut body, sent) = events_body(&batch, HUB_BODY_BYTES, cap);
            batch.truncate(sent);
            if body.len() > most {
                body = shortened_body(&mut batch[0], most);
            }
            let size = body.len();
            let key = format!(
                "events:{aid}:{}:{}",
                batch[0]["seq"],
                batch[batch.len() - 1]["seq"]
            );
            let had_text = batch
                .iter()
                .any(|e| e["kind"] == "delta" || e["kind"] == "message");
            let began = Instant::now();
            let result = self.post_events(aid, body, batch, &key).await;
            self.upload_load.observe(began.elapsed());
            let result = match result {
                Err(e) if e.status == 413 && sent > 1 => {
                    cap = sent / 2;
                    continue;
                }
                Err(e) if e.status == 413 && size > EVENT_LEAST => {
                    (cap, most) = (1, size / 2);
                    continue;
                }
                other => other?,
            };
            most = HUB_BODY_BYTES;
            if had_text && self.first_posted.lock().unwrap().insert(aid.to_string()) {
                mark("first_delta_posted", aid);
            }
            let ack = decode::<EventsAnswer>(result)?.ack_seq;
            if unlocked {
                **acked = (**acked).max(ack);
                self.state.outbox.acked(aid, ack);
                held = None;
            }
            let id = aid.to_string();
            self.state
                .off(move |s| s.ack(&id, ack))
                .await
                .map_err(|e| ApiError::new("state", e, 0, false))?;
            // Everything this flush took is acknowledged: done, without another read of the store.
            if ack >= upto {
                return Ok(());
            }
        }
    }

    /// Uploads `body`, the encoded `events`. The rows themselves are only for a server that refuses `planned_drain`.
    async fn post_events(
        &self,
        aid: &str,
        body: Vec<u8>,
        mut events: Vec<Value>,
        key: &str,
    ) -> Result<Value, ApiError> {
        let path = format!("attempts/{aid}/events");
        let result = self.client.post_encoded(&path, body, key).await;
        if matches!(&result, Err(e) if e.status == 422 && e.detail.contains("planned_drain")) {
            let mut stripped = false;
            for event in &mut events {
                if let Some(payload) = event["payload"].as_object_mut() {
                    stripped |= payload.remove("planned_drain").is_some();
                }
            }
            if stripped {
                return self
                    .client
                    .post(&path, &json!({"events": events}), Some(key))
                    .await;
            }
        }
        result
    }

    pub fn forget_flush(&self, aid: &str) {
        self.flush_locks.lock().unwrap().remove(aid);
        self.state.outbox.forget(aid);
        self.first_posted.lock().unwrap().remove(aid);
        self.unpaced.lock().unwrap().remove(aid);
    }

    /// Send a result under `complete:{aid}`. This runner's server floor takes every field it sends, so
    /// there is no 422 downgrade ladder (service.py `complete` strips fields for older servers).
    pub async fn complete(&self, aid: &str, completion: &Value) -> Result<Value, ApiError> {
        let result = self
            .client
            .post(
                &format!("attempts/{aid}/complete"),
                completion,
                Some(&format!("complete:{aid}")),
            )
            .await;
        if result.is_ok() {
            mark("complete_posted", aid);
        }
        result
    }

    /// End a turn whose finished reply the hub refused (`e`) as failed, with the reason, for the person who waits for
    /// it. Err while the hub does not answer; one that refuses this as well has been told.
    pub async fn say_refused(
        &self,
        aid: &str,
        completion: &Value,
        e: &ApiError,
    ) -> Result<(), ApiError> {
        if e.code != "escape" && e.code != "privacy" {
            return Ok(());
        }
        let mut refused = completion.clone();
        refused["outcome"] = json!("failed");
        refused["text"] = json!(format!("The hub refused this turn's reply: {}", e.detail));
        let key = format!("complete:{aid}:refused");
        match self
            .client
            .post(&format!("attempts/{aid}/complete"), &refused, Some(&key))
            .await
        {
            Err(unsaid) if !unsaid.refused() || unsaid.status == 401 => Err(unsaid),
            _ => Ok(()),
        }
    }

    async fn save_recovery(&self, row: &Unfinished, reason: &str) -> Result<Option<Value>, String> {
        let mut burst_unpublished = false;
        if row.completion.is_none() && row.start_confirmed() {
            if let Ok(attempt) = serde_json::from_str::<Value>(&row.payload) {
                if let Some(repository) = attempt["burst_repository"].as_str() {
                    burst_unpublished = !self.recover_burst_checkout(&attempt, repository).await;
                }
            }
        }
        // A turn that finished since the listing may have saved its own result. Read the row again under the lock.
        let (id, reason) = (row.id.clone(), reason.to_string());
        self.state
            .off(move |s| s.recovery(&id, &reason, burst_unpublished))
            .await
    }

    /// Results a restart or an outage left on this computer, sent before anything new.
    pub async fn recover_output(&self) {
        self.upload_stderr(None).await;
        crate::files_publish::drain(&self.state, &self.client).await; // files a restart or an outage left queued
        let rows = match self.state.off(|s| s.unfinished()).await {
            Ok(rows) => rows,
            Err(e) => {
                return log(&format!(
                    "Tico runner: could not read saved results ({e}); will retry"
                ))
            }
        };
        for row in rows {
            if self.active.lock().unwrap().contains(&row.id) {
                continue;
            }
            let sent: Result<(), ApiError> = async {
                let Some(completion) = self
                    .save_recovery(&row, "Runner restarted during execution")
                    .await
                    .map_err(|e| ApiError::new("state", e, 0, false))?
                else {
                    return Ok(());
                };
                self.flush(&row.id).await?;
                let sent = self.complete(&row.id, &completion).await;
                if let Some(e) = sent.as_ref().err().filter(|e| e.refused()) {
                    if completion["outcome"] == "completed" {
                        self.say_refused(&row.id, &completion, e).await?;
                    }
                }
                sent?;
                self.move_owed_cursor(&row.id)
                    .await
                    .map_err(|e| ApiError::new("state", e, 0, false))?;
                let id = row.id.clone();
                self.state
                    .off(move |s| s.phase(&id, "synced"))
                    .await
                    .map_err(|e| ApiError::new("state", e, 0, false))?;
                Ok(())
            }
            .await;
            self.forget_flush(&row.id);
            if let Err(e) = sent {
                if e.code == "state" {
                    log(&format!(
                        "Tico runner: could not recover {} (OperationalError); will retry",
                        row.id
                    ));
                } else if e.status == 401 {
                    return; // the hub does not know this computer now, which says nothing about its results
                } else if e.refused() {
                    let bot = serde_json::from_str::<Value>(&row.payload)
                        .ok()
                        .map(|p| text_of(&p["bot"]))
                        .filter(|b| !b.is_empty());
                    log(&format!(
                        "Tico runner: {}: recovered result for {} refused ({}); kept on this computer only",
                        bot.unwrap_or_else(|| "?".into()),
                        row.id,
                        describe(&e)
                    ));
                    let id = row.id.clone();
                    let _ = self.state.off(move |s| s.phase(&id, "historical")).await;
                }
            }
        }
    }

    /// The registration with runner.json's subscription profiles as they are now: one a browser sign-in or `profile
    /// add` made, or one taken out by hand, counts at the next heartbeat and turn without a restart. Only the profile
    /// keys are read again; while the file can't be read, the profiles last read stand.
    pub fn config_now(&self) -> Config {
        let mut read = self.profiles_read.lock().unwrap();
        if let Ok(disk) = Config::load(&self.config.path) {
            *read = disk.data;
        }
        self.config.with_profiles_of(&read)
    }

    /// Probes this computer's readiness and keeps the rows (readiness::probe_all). Run by the probe loop, and by a
    /// heartbeat pass only at start-up or when the probe's inputs changed. One probe runs at a time (`probe_gate`), and
    /// the config and assignments are read inside the gate: a probe that waited for an earlier one stores only what it
    /// read after that one, so an older read cannot store last. Returns whether the rows changed.
    fn with_burst(&self, mut candidates: Vec<Value>) -> Vec<Value> {
        for entry in self.burst.lock().unwrap().iter() {
            if !candidates.iter().any(|local| local["bot"] == entry["bot"]) {
                candidates.push(entry.clone());
            }
        }
        candidates
    }

    async fn probe_now(&self) -> bool {
        let _gate = self.probe_gate.lock().await;
        let config = self.config_now();
        let candidates = self.with_burst(readiness_candidates(&self.assignments_seen()));
        let computer_logins = computer_logins_for(&candidates);
        let previous = self.probed.lock().unwrap().rows.clone();
        let (rows, inputs) = readiness::probe_all(
            &config,
            &self.sign_in,
            &self.client,
            &candidates,
            computer_logins,
            &previous,
        )
        .await;
        let changed = rows != previous;
        // Read again after the probe: an input that moved while it ran is not in these rows, so one more probe is asked for.
        let moved = self.inputs_now() != inputs;
        let mut probed = self.probed.lock().unwrap();
        probed.rows = rows;
        probed.inputs = inputs;
        probed.schedule.ran(Instant::now());
        drop(probed);
        if moved {
            readiness::request_probe();
        }
        changed
    }

    /// The inputs a probe would take now (readiness::probe_inputs over the config and candidates probe_now reads).
    fn inputs_now(&self) -> String {
        let config = self.config_now();
        let candidates = self.with_burst(readiness_candidates(&self.assignments_seen()));
        readiness::probe_inputs(&config, &candidates, computer_logins_for(&candidates))
    }

    /// A probe a wait ended on. When an event asked for it and it changed a row, a heartbeat is asked for at once: the
    /// heartbeat that event forced was composed from the row it made stale, so that row is corrected now, not a pass later.
    async fn probe_on(&self, by_event: bool) {
        if self.probe_now().await && by_event {
            self.events.ask(&["heartbeat"]);
        }
    }

    /// The probe's schedule: a probe when an event asks for one (readiness::request_probe) and every PROBE_EVERY otherwise.
    /// It runs for the runner's life beside the heartbeat, which only reads what the probe stored.
    async fn probe_loop(self: Arc<Self>) {
        loop {
            let by_event = readiness::wait_due(&self.probed, readiness::wake()).await;
            self.probe_on(by_event).await;
        }
    }

    /// Readiness and the heartbeat. `full` re-reads this computer's bots from the server; without it the last
    /// answer stands and the heartbeat goes only when `forced`, changed, or HEARTBEAT_LIVE_S has passed.
    pub async fn maintain(self: &Arc<Self>, full: bool, forced: bool) -> Result<(), ApiError> {
        let checked_in = self.check_in(full, forced).await;
        // A hub that refuses this computer's heartbeat still takes its saved results. One that is down takes neither.
        if !checked_in.as_ref().is_err_and(is_hub_down) {
            self.recover_output().await;
            // Pushes take their time, and this pass is the heartbeat's.
            let me = self.clone();
            tokio::spawn(async move { me.pay_owed().await });
        }
        checked_in
    }

    async fn check_in(self: &Arc<Self>, full: bool, forced: bool) -> Result<(), ApiError> {
        // First, so a panic later in this pass (or one that keeps recurring here) is still sent.
        crate::panics::report(&self.client).await;
        let repository_rows = if full {
            self.lanes.repositories.poll().await
        } else {
            None
        };
        if full {
            let assignments = self.client.get("runners/assignments").await?;
            *self.assignments.lock().unwrap() =
                Arc::new(assignments.as_array().cloned().unwrap_or_default());
            self.assignments_answers.fetch_add(1, Ordering::SeqCst);
            // The scaler wakes idle Burst workers when eligible work queues.
            // The offer stands while its repository is still being fetched: another would leave it when it is ready.
            let burst = if self.is_fetching() {
                self.burst.lock().unwrap().clone()
            } else if crate::follow::feature("burst_preparation") {
                self.client
                    .get("runners/assignments?burst=true")
                    .await
                    .ok()
                    .and_then(|entries| entries.as_array().cloned())
                    .unwrap_or_default()
            } else {
                vec![]
            };
            *self.burst.lock().unwrap() = burst;
            // Before the grants are read: a bot from before grants keeps the legacy keys it could read.
            if let Err(e) = crate::credential_migration::migrate(
                &self.config,
                &self.client,
                assignments
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or_default(),
            )
            .await
            {
                log(&format!(
                    "Tico runner: credential migration failed ({}); will retry",
                    describe(&e)
                ));
            }
            crate::readiness_extra::fetch_grants(&self.client).await;
            // What the server takes in a readiness row (fallback.rs remember), before the first report and not only
            // from the harness relay's minute, so the first heartbeat already carries what it takes.
            if !crate::fallback::config_seen() {
                if let Ok(c) = self.client.get("config").await {
                    crate::fallback::remember(&c);
                }
            }
        }
        let assignments = self.assignments_seen();
        let candidates = readiness_candidates(&assignments);
        // A built-in bot is set up from the catalog first; any other (or one whose history is on GitHub) is fetched.
        crate::product_files::bootstrap_missing(&self.config, &candidates).await;
        let prepared = self.with_burst(candidates.clone());
        self.fetch_missing(&prepared, crate::fetchrepo::FETCH_WAIT)
            .await;
        // A checkout fetched just now is closed to other bots' leased turns before any turn of its own runs.
        let workspace = self.config.projects_dir();
        let _ =
            tokio::task::spawn_blocking(move || crate::checkout_groups::gate_workspace(&workspace))
                .await;
        // Profiles as runner.json has them now, so a sign-in made since start is reported and checked.
        let config = self.config_now();
        let computer_logins = computer_logins_for(&prepared);
        // The rows are composed from the last probe; a heartbeat only probes once, at start-up, and when the bots' runtimes,
        // logins or key grants changed. Then the probe runs in this pass, so the payload never carries a row half built
        // from the new inputs. Sign-in, install and credential events ask the probe loop instead.
        let ran_before = self.probed.lock().unwrap().schedule.ran_before();
        let changed = ran_before
            && self.probed.lock().unwrap().inputs
                != readiness::probe_inputs(&config, &prepared, computer_logins);
        if !ran_before || changed {
            self.probe_now().await;
        }
        let runtimes = {
            let probed = self.probed.lock().unwrap();
            readiness::runtime_report(
                &config,
                &self.sign_in,
                &prepared,
                computer_logins,
                &probed.rows,
            )
        };
        *self.runtime_rows.lock().unwrap() = runtimes.clone();
        let mut checks = readiness::preflight(
            &config,
            &self.sign_in,
            &prepared,
            &runtimes,
            computer_logins,
        )
        .await;
        self.perbot.decorate(&self.config, &mut checks, &candidates);
        self.publish_unpublished(&candidates, &mut checks).await;
        let notes = self.publish_notes.lock().unwrap().clone();
        let hosted: Vec<String> = candidates
            .iter()
            .filter(|e| text_of(&e["runner_id"]) == self.config.runner_id())
            .map(|e| text_of(&e["bot"]))
            .collect();
        let mut readiness_doc = readiness::document(&runtimes, &checks, &self.state.directory);
        let compute = self
            .jobs
            .report(&self.state.directory, &self.config.path)
            .await;
        // Every advertised capability, less what an older server refused in the last ten minutes (lanes.rs).
        let mut capabilities = crate::lanes::capabilities(computer_logins);
        if self.drain.burst_managed() {
            capabilities.push(crate::lanes::BURST_LEASE);
        }
        if computer_logins {
            readiness_doc["computer_profile"] =
                json!(crate::profiles::computer_login(&config.data)
                    .map(|p| p.name)
                    .unwrap_or_default());
        }
        if let Some(screen) = crate::screen::readiness() {
            readiness_doc["screen"] = screen; // only while turned on here (crate::screen)
        }
        // Chrome for website tools, found or not: the browser host's Health check says when it is missing. Sent only
        // to a server that takes it (`readiness_browser`): an older one refuses the whole heartbeat.
        if crate::fallback::server_takes_browser() {
            readiness_doc["browser"] = crate::browser::readiness();
        }
        if crate::fallback::server_takes_relationship_lanes() {
            readiness_doc["relationship_lanes"] = json!(true);
        }
        if full {
            // A low workspace volume starts the safe clean-up in the background; its last run is reported. It never
            // touches the runner's state (browser profiles included), configuration or any subscription profile.
            let keep = crate::disk_clean::own_folders(&config, &self.state.directory);
            let mut assigned_dirs: HashSet<String> = HashSet::new();
            let mut record_bot = |key: &str, cfg: &Value| {
                if key.is_empty() {
                    return;
                }
                assigned_dirs.insert(format!("bot-{key}"));
                assigned_dirs.insert(format!("emp-{key}"));
                if let Some(name) = crate::sessions::local_path(&config, key, cfg)
                    .file_name()
                    .and_then(|n| n.to_str())
                {
                    assigned_dirs.insert(name.to_string());
                }
            };
            // `candidates` excludes archived bots so their orphaned `.data` folders can be reclaimed.
            for entry in &candidates {
                let rid = text_of(&entry["runner_id"]);
                if !rid.is_empty() && rid != self.config.runner_id() {
                    continue;
                }
                let cfg = &entry["config"];
                record_bot(&text_of(&entry["bot"]), cfg);
                record_bot(&text_of(&entry["slug"]), cfg);
            }
            // Protect any bot currently running or leased here (including overflow visitors).
            for bot in self.attempt_bots.lock().unwrap().values() {
                record_bot(bot, &Value::Null);
            }
            self.disk_clean.check(
                &self.config.projects_dir(),
                keep,
                Some(assigned_dirs),
                &self.client,
                self.lanes.clone(),
                self.worktrees.clone(),
                Some(self.clone()),
            );
        }
        if let Some(cleanup) = self.disk_clean.report() {
            readiness_doc["disk_cleanup"] = if crate::fallback::server_takes_cleanup_details() {
                cleanup
            } else {
                crate::disk_clean::without_details(cleanup)
            };
        }
        if full {
            self.session_sizes.check(&self.config.projects_dir());
        }
        if let Some(sessions) = self.session_sizes.report() {
            readiness_doc["session_worktrees"] = sessions;
        }
        let mut body = json!({
            "version": RUNNER_VERSION,
            "platform": platform(),
            "capabilities": capabilities,
            "capacity": self.capacity,
            "readiness": readiness_doc,
            "mail_agent_instructions": readiness::mail_agent_instructions(&self.config, &assignments),
            "agent_instructions": {},
        });
        crate::device_id::report(&mut body);
        if let Some((proved, running)) = compute {
            body["readiness"]["compute"] = proved;
            body["compute_running"] = running;
        }
        crate::readiness_extra::extend(
            &mut body["readiness"],
            &runtimes,
            &checks,
            &notes,
            &self.client,
            hosted,
        )
        .await;
        if let Some(follower) = crate::follow::shared() {
            // The server's release (the stream's word, else asked), and where this runner stands on it.
            let said = self
                .events
                .release
                .lock()
                .unwrap()
                .clone()
                .filter(|r| !full && r.is_string())
                .map(|r| text_of(&r));
            let burst = crate::follow::feature("burst_preparation");
            follower.poll(&self.client, said).await;
            if burst != crate::follow::feature("burst_preparation") {
                self.events.ask(&["sync", "claim"]);
            }
            let restarting = self.restart.lock().unwrap().is_some();
            // In the background: this heartbeat carries the last check's checkout, and the one asked for when this
            // check ends carries its own (follow.rs follow_main_soon).
            let events = self.events.clone();
            follower.follow_main_soon(restarting, move || events.ask(&["heartbeat"]));
            follower.fields(&mut body);
            if crate::follow::feature("runner_drain")
                && (restarting || follower.draining())
                && !self.jobs.holds_restart()
            {
                self.drain.begin(Instant::now());
                if let Some(progress) = self.drain.progress().filter(|_| body["update"].is_object())
                {
                    body["update"]["running"] = progress["running"].clone();
                    body["update"]["handed_back"] = progress["handed_back"].clone();
                }
            }
        }
        if !crate::lanes::held_back("profiles") {
            // Profiles only: a subscription login is shared by its bots, so no bot is asked for (signin.refusal_key).
            let rejected = |runtime: &str, name: &str| {
                let profile = crate::profiles::select(&config.data, Some(name));
                profile.is_some_and(|p| self.sign_in.rejection(runtime, Some(&p), "").is_some())
            };
            body["profiles"] = json!(crate::profiles::report(&config.data, &rejected).await);
        }
        let host: Arc<dyn crate::worktrees::Host> = self.lanes.clone();
        let mut worktrees = if full {
            self.worktrees.poll(host.clone(), &[])
        } else {
            self.worktrees.latest()
        };
        if !self.worktree_stamp.load(Ordering::SeqCst) {
            for r in &mut worktrees {
                if let Some(m) = r.as_object_mut() {
                    m.remove("record_updated");
                }
            }
        }
        body["worktrees"] = json!(worktrees);
        if !self.credential_source.load(Ordering::SeqCst) {
            strip_credential_source(&mut body);
        }
        if !self.accounts.load(Ordering::SeqCst) {
            strip_accounts(&mut body);
        }
        let working = self.keeper.working();
        if !working.is_empty() {
            body["kept_sessions"] = json!(working);
        }
        add_restart(&mut body, self.restart_since.lock().unwrap().as_deref());
        // The repositories report rides only on full passes, which are always sent.
        let printed = steady(&body).to_string();
        if let Some(rows) = repository_rows {
            body["repositories"] = json!(rows);
        }
        // What an older server refused in the last ten minutes stays out (service.py _report_heartbeat).
        crate::lanes::drop_held(&mut body);
        crate::readiness_extra::drop_held(&mut body);
        // Instructions last, in what the rest of the body leaves of the hub's limit: the heartbeat itself always fits,
        // and files that do not go on the next one.
        let published = self.published.lock().unwrap().clone();
        let room = HUB_BODY_BYTES.saturating_sub(serde_json::to_vec(&body).map_or(0, |b| b.len()));
        let (agent_instructions, mut versions, more) =
            readiness::changed_agent_instructions(&self.config, &assignments, &published, room);
        let instructing = !agent_instructions.is_empty();
        body["agent_instructions"] = Value::Object(agent_instructions);
        let quiet = {
            let beat = self.beat.lock().unwrap();
            !instructing
                && !full
                && !forced
                && self.events.live()
                && beat.as_ref().is_some_and(|(p, at)| {
                    *p == printed && at.elapsed().as_secs_f64() < HEARTBEAT_LIVE_S
                })
        };
        if !quiet {
            let began = Instant::now();
            let (beat, tries) = self.post_heartbeat(&mut body).await;
            crate::flight::heartbeat(
                began.elapsed().as_millis() as u64,
                tries,
                beat.as_ref().err(),
            );
            let beat = beat?;
            if let Some(lease) = beat.burst_lease {
                let first = !self.drain.burst_managed();
                let closed = self.drain.claims_closed();
                self.drain.confirm_burst(began, lease);
                if first {
                    self.events.ask(&["heartbeat"]);
                } else if closed && !self.drain.claims_closed() {
                    self.events.ask(&["sync"]);
                }
            }
            *self.beat.lock().unwrap() = Some((printed, Instant::now()));
            // Only what the hub took: a body it refused as too large went again with fewer (post_heartbeat).
            let offered = versions.len();
            let sent = body["agent_instructions"].as_object();
            versions.retain(|(bot, _)| sent.is_some_and(|m| m.contains_key(bot)));
            // More waiting: the next heartbeat comes at once, as long as each one takes some.
            if !versions.is_empty() && (more || versions.len() < offered) {
                self.events.ask(&["heartbeat"]);
            }
            self.published.lock().unwrap().extend(versions);
            let actions = beat.worktree_actions.unwrap_or_default();
            note_skipped_actions(beat.worktree_actions_skipped.unwrap_or(0));
            if full || !actions.is_empty() {
                self.worktrees.poll(host, &actions);
            }
            self.start_places
                .store(beat.start_places == Some(true), Ordering::SeqCst);
            self.worktree_stamp
                .store(beat.worktree_record_stamp == Some(true), Ordering::SeqCst);
            self.credential_source.store(
                beat.runtime_credential_source == Some(true),
                Ordering::SeqCst,
            );
            self.accounts
                .store(beat.subscription_accounts == Some(true), Ordering::SeqCst);
            crate::profiles::set_server_takes_usage_sources(
                beat.subscription_usage_sources == Some(true),
                beat.subscription_usage_attempts == Some(true),
                beat.subscription_usage_models == Some(true),
            );
            // Performance diagnostics run only while the computer's owner has them on (crate::perf).
            crate::perf::set_enabled(beat.performance == Some(true));
            // This computer is a browser exit only while its owner shares its internet (crate::browser_exit).
            crate::browser_exit::set_sharing(beat.browser_exit == Some(true));
            crate::browser_exit::set_model_exit(beat.model_exit == Some(true));
            if let Some(bots) = beat.browser_exit_bots.as_deref() {
                crate::browser_exit::keep_proxies(bots, began);
            }
            if let Some(listed) = beat.compute_jobs {
                self.jobs.take(&self.client, &self.state.directory, listed);
            }
            // The next heartbeat, asked for at once, no longer names them.
            if self.keeper.end_ran(&beat.end_kept.unwrap_or_default()) > 0 {
                log("Tico runner: ended what a finished turn left running (stopped, or its task closed)");
                self.events.ask(&["heartbeat"]);
            }
            if beat.restart == Some(true) && self.restart.lock().unwrap().is_none() {
                // Only a supervisor that starts the runner again may let it exit to restart; take main first if safe.
                if supervised() {
                    // Claims close first: the turns an interrupting restart requeued would be claimed again here.
                    *self.restart.lock().unwrap() = Some(Instant::now());
                    if crate::follow::feature("runner_drain") && !self.jobs.close(true) {
                        self.drain.begin(Instant::now());
                    }
                    if let Some(follower) = crate::follow::shared() {
                        follower.take_main().await;
                    }
                    let now = std::time::SystemTime::now()
                        .duration_since(std::time::UNIX_EPOCH)
                        .unwrap_or_default();
                    *self.restart_since.lock().unwrap() = crate::util::iso(&json!(now.as_secs()))
                        .as_str()
                        .map(String::from);
                    log("Tico runner: restart requested; restarting when no turn is running");
                } else if !self.restart_refused.swap(true, Ordering::SeqCst) {
                    log("Tico runner: restart requested, but nothing would start this runner again; run `scripts/tico-computer install` once, or restart it by hand");
                }
            }
        }
        let dir = &self.state.directory;
        // scripts/tico-computer status reads the heartbeat file's mtime.
        if let Ok(f) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(dir.join("heartbeat"))
        {
            let _ = f.set_modified(std::time::SystemTime::now());
        }
        let _ = std::fs::write(
            dir.join("runtimes.json"),
            Value::Object(runtimes).to_string(),
        );
        Ok(())
    }
}

impl Runner {
    /// Send the heartbeat `body`, and how many posts it took. A server older than this runner refuses what it doesn't
    /// know (422): the refused fields are held back for ten minutes and the rest goes again, so a runner updated
    /// before its server still checks in and claims work (runners and servers update independently).
    async fn post_heartbeat(&self, body: &mut Value) -> (Result<HeartbeatAnswer, ApiError>, u32) {
        let mut tries = 0;
        let beat = loop {
            tries += 1;
            let e = match self.client.post("runners/heartbeat", body, None).await {
                Err(e)
                    if (e.status == 422 || e.status == 413)
                        && tries < crate::lanes::MAX_HEARTBEAT_POSTS =>
                {
                    e
                }
                other => break other,
            };
            if e.status == 413 {
                // Too large for the hub: the instructions go in halves, the rest on later heartbeats.
                if shrink_instructions(body) {
                    continue;
                }
                break Err(e);
            }
            if crate::lanes::hold_refused(&e.detail, body) {
                continue;
            }
            if capacity_refused(&e.detail) && body["capacity"].as_u64().unwrap_or(0) > 32 {
                // A server from before larger capacities accepts at most 32 and never hands out more turns
                // than the runner reports, so after a rollback the runner keeps working at 32.
                body["capacity"] = json!(32);
            } else if e.detail.contains("model_weekly") && strip_model_weekly(body) {
                // A server rolled back since it said it reads a model's own week: the rest of the report still goes,
                // and none is sent until a heartbeat answer says subscription_usage_models again.
                crate::profiles::server_refused_model_weeks();
            } else if let Some(hold) =
                crate::readiness_extra::refused(&e.detail, &body["readiness"])
            {
                crate::lanes::hold_back(&hold);
                crate::readiness_extra::drop_held(body);
            } else if strip_credential_source(body) {
                // A rollback to a server from before credential sources: the heartbeat keeps working.
                self.credential_source.store(false, Ordering::SeqCst);
            } else if strip_accounts(body) {
                // A rollback to a server from before accounts: the rest of the report still goes.
                self.accounts.store(false, Ordering::SeqCst);
            } else {
                break Err(e);
            }
        };
        let beat = beat.and_then(decode::<HeartbeatAnswer>);
        if let Ok(reply) = &beat {
            ask_after_preparation(&self.events, &body["readiness"]["bots"]);
            // A server that took voice_inputs_v1 pushes voice hints; one that refused it leaves voice on its poll.
            let pushes = body["capabilities"]
                .as_array()
                .is_some_and(|caps| caps.iter().any(|c| c == crate::lanes::VOICE_INPUTS));
            self.events.voice_push(pushes);
            // A server that took relay_hints_v1 tells this computer of its importer and config changes.
            let hinted = body["capabilities"]
                .as_array()
                .is_some_and(|caps| caps.iter().any(|c| c == crate::lanes::RELAY_HINTS));
            self.events.relay_hints(hinted);
            // Absent or null is automatic: the machine's own capacity is the limit.
            let owner = reply.turns_at_once.map(|n| n as usize);
            self.turn_limit.store(
                crate::config::turn_limit(owner, self.capacity),
                Ordering::SeqCst,
            );
        }
        (beat, tries)
    }

    /// Lease expiry does not mean this worker has stopped: every live worker's lane stays busy, and a bot whose
    /// worktrees are being maintained gets nothing (service.py _claim_next).
    async fn claim_next(&self) -> Result<ClaimAnswer, ApiError> {
        let mut maintaining: Vec<String> = self
            .worktrees
            .maintaining
            .lock()
            .unwrap()
            .iter()
            .cloned()
            .collect();
        maintaining.sort();
        if !crate::lanes::held_back("busy_lanes") {
            // Lanes: a bot with a task turn running here can still take its other tasks' turns.
            let mut body = json!({"next_run": true, "busy_bots": maintaining, "busy_lanes": self.lanes.busy_lanes()});
            if self.start_places.load(Ordering::SeqCst) {
                body["start_places"] = json!(true);
            }
            match self.claim_again_or(Some(body)).await {
                Err(e) if e.status == 422 => {
                    if e.detail.contains("start_places") {
                        self.start_places.store(false, Ordering::SeqCst);
                    } else {
                        crate::lanes::hold_back("busy_lanes");
                    }
                }
                other => return other,
            }
        }
        // A server from before lanes: a bot with a turn running here gets nothing more.
        let active = self.active.lock().unwrap().clone();
        let mut bots: Vec<String> = active
            .iter()
            .filter_map(|aid| self.state_bot(aid))
            .chain(maintaining)
            .collect::<HashSet<_>>()
            .into_iter()
            .collect();
        bots.sort();
        self.claim_again_or(Some(json!({"next_run": true, "busy_bots": bots})))
            .await
    }

    /// Sends this claim, or first the one whose answer was lost: the same key and body, which the server answers from
    /// its record if it leased a job (store.py is_poll). A slow server took 20-60 s per claim on Oct 27 against this
    /// client's 10 s timeout, and every claim it finished after the runner gave up stranded a lease.
    async fn claim_again_or(&self, body: Option<Value>) -> Result<ClaimAnswer, ApiError> {
        let pending = {
            let mut lost = self.unanswered_claims.lock().unwrap();
            lost.retain(|(_, _, at)| at.elapsed() < UNANSWERED_CLAIM_REPLAY);
            lost.pop()
        };
        let replayed = pending.is_some();
        let Some((key, body, at)) = pending
            .or_else(|| body.map(|body| (uuid::Uuid::new_v4().to_string(), body, Instant::now())))
        else {
            return Ok(ClaimAnswer {
                attempt: None,
                paused: None,
                burst_lease: None,
            });
        };
        let sent = Instant::now();
        let result = self.client.post("jobs/claim", &body, Some(&key)).await;
        if matches!(&result, Err(e) if e.retryable) {
            self.unanswered_claims.lock().unwrap().push((key, body, at));
        }
        let mut answer: ClaimAnswer = result.and_then(decode)?;
        if let Some(lease) = answer.burst_lease.take() {
            self.drain.confirm_burst(sent, lease);
        }
        // A replayed answer's start place was granted when the first claim was: too long ago to keep (execute.rs
        // keep_start_place), so the turn asks for it again.
        if replayed {
            if let Some(attempt) = answer.attempt.as_mut() {
                attempt.remove("start_reserved");
            }
        }
        Ok(answer)
    }

    /// Whether this computer may ask for work. Once a server grants start places itself it goes on asking with every
    /// place taken, up to the claims that server lets it hold (backend/start_places.py live_limit): the server then hands
    /// out only a person's message, which starts in the place kept for people or waits first in line for the next one.
    /// Each of the `open` claims may still bring a turn: it counts as one, and has its own entry among the `places`.
    fn may_claim(&self, places: usize, open: usize, limit: usize) -> bool {
        places < limit
            || (self.start_places.load(Ordering::SeqCst)
                && self.active.lock().unwrap().len() + open < CLAIMS_PER_PLACE * limit)
    }

    /// One claim, and the name of the place it holds meanwhile. An unanswered claim may already own a lease:
    /// `replay_only` resolves it even when new claims are closed.
    async fn ask(
        &self,
        place: String,
        replay_only: bool,
    ) -> (String, Result<ClaimAnswer, ApiError>) {
        let result = if replay_only {
            self.claim_again_or(None).await
        } else {
            self.claim_next().await
        };
        (place, result)
    }

    /// Free bytes on the volume of the runner's state; a volume that cannot be read holds nothing back.
    fn free_disk(&self) -> u64 {
        crate::readiness::disk_usage(&self.state.directory).map_or(u64::MAX, |d| d.1)
    }

    /// Whether a disk with `free` bytes holds new work. A turn whose row cannot be saved never starts, and the server
    /// fails a job whose computers keep giving it back; one left in the queue waits for room or for another computer.
    fn holds_for_disk(&self, free: u64) -> bool {
        let held = self.disk_hold.load(Ordering::SeqCst);
        let hold = free < if held { 2 * CLAIM_ROOM } else { CLAIM_ROOM };
        if hold != held {
            self.disk_hold.store(hold, Ordering::SeqCst);
            log(&format!(
                "Tico runner: {} ({:.0} MB free)",
                if hold {
                    "the disk is full, so this computer takes no new work until there is room"
                } else {
                    "the disk has room again, so this computer takes work"
                },
                free as f64 / 1e6
            ));
        }
        hold
    }

    fn has_unanswered_claim(&self) -> bool {
        self.unanswered() > 0
    }

    fn unanswered(&self) -> usize {
        let lost = self.unanswered_claims.lock().unwrap();
        lost.iter()
            .filter(|(_, _, at)| at.elapsed() < UNANSWERED_CLAIM_REPLAY)
            .count()
    }

    fn state_bot(&self, aid: &str) -> Option<String> {
        self.attempt_bots.lock().unwrap().get(aid).cloned()
    }
}

fn ask_after_preparation(events: &Events, bots: &Value) {
    if bots.as_object().is_some_and(|rows| {
        rows.values()
            .any(|row| row["burst_preparation"].is_string())
    }) {
        events.ask(&["claim"]);
    }
}

/// Only live assignments are readiness candidates, one per bot (service.py readiness_candidates). An archived bot
/// keeps its assignment but is never set up or checked: its repository may be gone, and retrying it on every
/// maintenance pass kept an idle computer busy.
pub fn readiness_candidates(assignments: &[Value]) -> Vec<Value> {
    let mut by_bot: std::collections::BTreeMap<String, Value> = Default::default();
    for entry in assignments.iter().filter(|e| e["state"] != "archived") {
        by_bot.insert(text_of(&entry["bot"]), entry.clone());
    }
    by_bot.into_values().collect()
}

/// Whether a supervisor starts the runner again when it exits (service.py supervised): launchd sets
/// XPC_SERVICE_NAME to the job's label, the systemd user unit `scripts/tico-computer install` writes sets TICO_SYSTEMD_UNIT,
/// and TICO_SUPERVISED=1 covers any other supervisor (the Docker runner, runit).
fn supervised() -> bool {
    let var = |k: &str| std::env::var(k).unwrap_or_default();
    var("XPC_SERVICE_NAME").starts_with("team.tico")
        || var("TICO_SYSTEMD_UNIT").starts_with("tico-")
        || var("TICO_SUPERVISED") == "1"
}

/// How long a stopping container's turns may run on; under compose's 15-minute stop_grace_period, so the runner
/// interrupts them itself (and says so) before Docker kills it.
const STOP_DRAIN_S: u64 = 14 * 60;

/// Whether the platform's stop should drain rather than interrupt: a Docker runner, whose compose file gives it
/// 15 minutes. A Mac app or launchd stop keeps stopping at once.
pub fn drains_on_stop() -> bool {
    std::env::var("TICO_RUNNER_KIND").as_deref() == Ok("docker")
        || std::env::var("TICO_STOP_DRAIN").as_deref() == Ok("1")
}

/// A restart under way rides on the heartbeat (an older server that refuses it gets it held back, lanes.rs ROOT_FIELDS).
/// How long a lost claim answer is asked for again: past a lease, any job it leased has expired back to the queue.
const UNANSWERED_CLAIM_REPLAY: Duration = Duration::from_secs(60);

fn restart_blocks_claims(asked: Option<Instant>, now: Instant, drain: bool) -> bool {
    asked.is_some_and(|at| {
        drain || now.saturating_duration_since(at) >= Duration::from_secs(20 * 60)
    })
}

fn add_restart(body: &mut Value, since: Option<&str>) {
    if let Some(since) = since {
        body["restart"] = json!({"since": since});
    }
}

/// Take `credential_source` out of every runtime row; whether there was any (service.py maintain).
fn strip_credential_source(body: &mut Value) -> bool {
    let mut any = false;
    for row in body["readiness"]["runtimes"]
        .as_object_mut()
        .into_iter()
        .flat_map(|m| m.values_mut())
        .filter_map(|v| v.as_object_mut())
    {
        any |= row.remove("credential_source").is_some();
    }
    any
}

/// Take the signed-in accounts and 5-hour windows out of a heartbeat body: what a server from before #610 has no
/// field for, nor for the own login's usage windows. True when there was one.
pub(crate) fn strip_accounts(body: &mut Value) -> bool {
    let mut any = crate::readiness_extra::strip_runtime_usage(&mut body["readiness"]);
    for row in body["readiness"]["runtimes"]
        .as_object_mut()
        .into_iter()
        .flat_map(|m| m.values_mut())
        .filter_map(|v| v.as_object_mut())
    {
        any |= row.remove("account").is_some();
    }
    for profile in body["profiles"].as_array_mut().into_iter().flatten() {
        for state in profile["runtimes"]
            .as_object_mut()
            .into_iter()
            .flat_map(|m| m.values_mut())
            .filter_map(|v| v.as_object_mut())
        {
            any |= state.remove("account").is_some();
            any |= state.remove("five_hour").is_some();
        }
    }
    any
}

/// Take each model's own week (`model_weekly`) off the runtime rows and profiles; whether there was one.
fn strip_model_weekly(body: &mut Value) -> bool {
    let mut any = false;
    let profiles = body["profiles"]
        .as_array_mut()
        .into_iter()
        .flatten()
        .map(|p| &mut p["runtimes"])
        .collect::<Vec<_>>();
    for runtimes in profiles {
        for state in runtimes
            .as_object_mut()
            .into_iter()
            .flat_map(|m| m.values_mut())
        {
            any |= state
                .as_object_mut()
                .is_some_and(|s| s.remove("model_weekly").is_some());
        }
    }
    for row in body["readiness"]["runtimes"]
        .as_object_mut()
        .into_iter()
        .flat_map(|m| m.values_mut())
        .filter_map(|v| v.as_object_mut())
    {
        any |= row.remove("model_weekly").is_some();
    }
    any
}

/// A heartbeat refused for its capacity (`body.capacity: ...` in the 422 detail).
fn capacity_refused(detail: &str) -> bool {
    static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    RE.get_or_init(|| regex::Regex::new(r"(?:^|[ ;])(?:body\.)?capacity:").unwrap())
        .is_match(detail)
}

/// The server leaves out worktree actions for tasks this computer's bots can no longer read; said when the count
/// changes, not on every heartbeat.
fn note_skipped_actions(skipped: u64) {
    static LAST: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    if LAST.swap(skipped, Ordering::SeqCst) != skipped && skipped > 0 {
        log(&format!("Tico runner: readiness skipped {skipped} worktree action(s) for tasks this computer's bots can no longer read"));
    }
}

/// Whether the computer's own logins are the ones readiness reads for these bots (computer_logins_v1).
fn computer_logins_for(candidates: &[Value]) -> bool {
    crate::fallback::server_uses_computer_logins()
        && candidates
            .iter()
            .all(|entry| entry["computer_logins_v1"] == true)
}

/// The loop's own clocks (service.py `wants`, `claim_due`, `claimed`, `claim_wait`).
struct Clock {
    /// When each event channel was last read on its interval, by its index in `events::CHANNELS`.
    polled: [Option<Instant>; crate::events::CHANNELS.len()],
    next_claim: Option<Instant>,
    /// Turns that came one after another, with no claim between them that got none.
    in_a_row: usize,
    idle_claims: u32,
    claim_hint: (Option<Instant>, f64),
    claim_live_at: Option<Instant>,
    last_heartbeat: Option<Instant>,
}

impl Clock {
    fn wants(&mut self, events: &Events, channel: &'static str, every: Option<f64>) -> bool {
        let now = Instant::now();
        let Some(slot) = crate::events::index(channel) else {
            return false;
        };
        let due = if events.take(channel) {
            true
        } else if let Some(every) = every {
            match self.polled[slot] {
                None => true,
                Some(at) => {
                    now.duration_since(at).as_secs_f64()
                        >= if events.polling_live() {
                            BACKUP_POLL_S
                        } else {
                            every
                        }
                }
            }
        } else {
            return false;
        };
        if due {
            self.polled[slot] = Some(now);
        }
        due
    }

    fn claim_due(&mut self, events: &Events) -> bool {
        let now = Instant::now();
        if !events.polling_live() {
            return self.next_claim.is_none_or(|t| now >= t);
        }
        if events.take("claim") {
            self.claim_hint = (
                Some(now + Duration::from_secs_f64(CLAIM_HINT_S)),
                CLAIM_IDLE_MAX,
            );
            return true;
        }
        self.next_claim.is_none() || self.claim_live_at.is_none_or(|t| now >= t)
    }

    /// How many claims may be open now. A second one only once two turns came in a row, so an idle computer and one
    /// lone message cost the server the claims they always did.
    fn claims_at_once(&self) -> usize {
        self.in_a_row.clamp(1, CLAIMS_AT_ONCE)
    }

    fn claimed(&mut self, got: bool) {
        self.in_a_row = if got { self.in_a_row + 1 } else { 0 };
        if got {
            return;
        }
        let now = Instant::now();
        let (until, wait) = self.claim_hint;
        if until.is_some_and(|u| now < u) {
            self.claim_live_at = Some(now + Duration::from_secs_f64(wait));
            self.claim_hint = (until, (wait * 2.0).min(60.0));
        } else {
            self.claim_live_at = Some(now + Duration::from_secs_f64(BACKUP_POLL_S));
        }
    }

    // A continuously full queue can keep one tick claiming for minutes. Only the
    // next tick frees finished workers' lanes and starts a due heartbeat. Wake it
    // immediately, without backing off or cancelling a claim already in flight.
    fn claim_again(&mut self, events: &Events, elapsed: Duration, finished: bool) -> bool {
        self.next_claim = None;
        if finished || elapsed >= Duration::from_secs(1) {
            events.wake.notify_one();
            return false;
        }
        true
    }

    fn claim_wait(&mut self, got: bool) -> f64 {
        self.idle_claims = if got { 0 } else { self.idle_claims + 1 };
        CLAIM_IDLE_MAX.min(CLAIM_EVERY * 2f64.powi(self.idle_claims.min(3) as i32))
    }
}

#[derive(Debug, PartialEq, Eq)]
enum LoopExit {
    Continue,
    Stop(&'static str),
    Sleep,
}

impl Runner {
    /// Kept harness sessions past their time are released every crate::keeper::PRUNE_EVERY, however the claim loop
    /// backs off.
    async fn keeper_loop(self: Arc<Self>) {
        while !self.stopping() {
            tokio::time::sleep(crate::keeper::PRUNE_EVERY).await;
            self.keeper.prune_later();
        }
    }

    fn is_fetching(&self) -> bool {
        !self.fetching.lock().unwrap().is_empty()
    }

    /// Whether no bot turn, unanswered claim, or background pool prompt is active.
    fn is_idle(&self, workers_empty: bool) -> bool {
        workers_empty
            && !self.has_unanswered_claim()
            && !crate::pool_prompt::busy()
            && self.plan_refresh.try_lock().is_ok()
    }

    /// What keeps a sandbox that sleeps when idle awake. `asked`: the hub answered this tick and the last claim found
    /// nothing queued.
    fn activity(&self, asked: bool, turns: bool, maintaining: bool) -> Activity {
        if !asked
            || !self.is_idle(!turns)
            || self.perbot.watchers.busy()
            || self.jobs.busy()
            || crate::afterwatch::watching()
            || crate::follow::shared().is_some_and(|f| f.draining())
        {
            return Activity::Busy;
        }
        match crate::relays::activity() {
            Activity::Idle
                if maintaining
                    || self.is_fetching()
                    || crate::follow::shared().is_some_and(|f| f.main_busy()) =>
            {
                Activity::Settling
            }
            other => other,
        }
    }

    fn loop_exit(
        &self,
        now: Instant,
        workers_empty: bool,
        asked: bool,
        maintaining: bool,
        idle_exit: &mut crate::sandbox::IdleExit,
    ) -> LoopExit {
        let shutdown = *self.shutdown.lock().unwrap();
        let idle = self.is_idle(workers_empty);
        let restart = self.restart.lock().unwrap().is_some()
            || crate::follow::shared().is_some_and(|f| f.restart_due());
        // A check of main in the background may be mid-preparation or rollback: a restart waits for it to end, as it
        // does for a job whose command may not run twice.
        let may_restart = idle
            && !crate::follow::shared().is_some_and(|f| f.main_busy())
            && !(restart && self.jobs.close(true));
        if shutdown.is_some() && idle {
            return LoopExit::Stop("Tico runner: no turn running; stopping");
        }
        if shutdown.is_some_and(|at| {
            now.saturating_duration_since(at) >= Duration::from_secs(STOP_DRAIN_S)
        }) {
            return LoopExit::Stop(
                "Tico runner: turns still running at the stop deadline; interrupting them",
            );
        }
        if self.restart.lock().unwrap().is_some() && may_restart {
            return LoopExit::Stop(
                "Tico runner: no turn running; exiting so the supervisor starts the runner again",
            );
        }
        if crate::follow::shared().is_some_and(|f| f.restart_due()) && may_restart {
            return LoopExit::Stop(
                "Tico runner: no turn running; exiting so the supervisor starts the updated runner",
            );
        }
        if idle_exit.enabled() && shutdown.is_none() && self.restart.lock().unwrap().is_none() {
            let activity = self.activity(asked, !workers_empty, maintaining);
            if idle_exit.due(now, activity) {
                return LoopExit::Sleep;
            }
        }
        LoopExit::Continue
    }

    /// Runs until a stop, a restart or, where TICO_IDLE_EXIT_SECS is set, enough idle time: true for the last.
    pub async fn run(self: Arc<Self>) -> bool {
        if let Err(e) = tokio::task::spawn_blocking(crate::turn_users::initialize)
            .await
            .unwrap_or_else(|e| Err(e.to_string()))
        {
            log(&format!(
                "Tico runner: Tico models turn users unavailable: {e}"
            ));
        }
        // Before their results are recovered: a killed runner's turns no longer change what they worked on.
        crate::turn_sweep::start(&self.state.directory).await;
        let (state, workspace) = (self.state.directory.clone(), self.config.projects_dir());
        let _ = tokio::task::spawn_blocking(move || {
            let root = crate::sessions::TurnScratch::relationship_root(&state);
            if let Err(e) = crate::sessions::TurnScratch::sweep_relationships(&root) {
                log(&format!(
                    "Tico runner: cannot clear old relationship scratch: {e}"
                ));
            }
            crate::checkout_groups::initialize(&state);
            crate::checkout_groups::gate_workspace(&workspace);
            // No turn runs yet: clear any orphaned bot-user daemons from an earlier crash/restart, and drop stale copies.
            if let Ok(reaped) = crate::turn_users::stop_bot_processes() {
                if reaped > 0 {
                    log(&format!(
                        "Tico runner: reaped {reaped} lingering bot process(es) on startup"
                    ));
                }
            }
            crate::sessions::PersonalCopy::sweep(&state);
            crate::screen::sweep();
        })
        .await;
        let names = self.names().await;
        let _ = names;
        self.recover_output().await;
        let me = self.clone();
        tokio::spawn(async move { me.pay_owed().await });
        tokio::spawn(self.clone().push_backlog());
        tokio::spawn(self.events.clone().run(self.client.clone()));
        tokio::spawn(crate::browser_exit::model_link_loop(self.client.clone()));
        tokio::spawn(crate::perf::run_loop(self.clone()));
        #[cfg(target_os = "linux")]
        tokio::spawn(crate::memory_watchdog::run_loop(self.clone()));
        tokio::spawn(crate::idle_load::run_loop(self.clone()));
        #[cfg(target_os = "linux")]
        tokio::spawn(crate::searches::run_loop(self.clone()));
        tokio::spawn(self.clone().probe_loop());
        tokio::spawn(crate::afterwatch::run_loop(self.clone()));
        tokio::spawn(crate::fetch_fresh::run_loop(self.clone()));
        let keeper_task = tokio::spawn(self.clone().keeper_loop());
        let session_sweep = tokio::spawn(self.clone().session_sweep_loop());
        let mut clock = Clock {
            polled: [None; crate::events::CHANNELS.len()],
            next_claim: None,
            in_a_row: 0,
            idle_claims: 0,
            claim_hint: (None, CLAIM_IDLE_MAX),
            claim_live_at: None,
            last_heartbeat: None,
        };
        let mut workers: HashMap<String, JoinHandle<Result<(), String>>> = HashMap::new();
        let mut maintenance: Option<JoinHandle<Result<(), ApiError>>> = None;
        let mut failures = 0u32;
        let mut paused_note = String::new();
        let mut idle_exit = crate::sandbox::IdleExit::from_env();
        let mut slept = false;
        while !self.stopping() {
            let delay = match self
                .tick(&mut clock, &mut workers, &mut maintenance, &mut paused_note)
                .await
            {
                Ok(()) => {
                    self.events.note_hub_up();
                    if failures > 0 {
                        crate::util::diagnostic("Tico runner: the hub answers again");
                    }
                    failures = 0;
                    0.25
                }
                Err(e) => {
                    if is_hub_down(&e) {
                        self.events.note_hub_down();
                    }
                    failures += 1;
                    if failures == 1 {
                        log(&format!(
                            "Tico runner: hub request failing ({}); retrying",
                            describe(&e)
                        ));
                    }
                    (2f64.powi(failures.min(5) as i32)).min(30.0)
                }
            };
            match self.loop_exit(
                Instant::now(),
                workers.is_empty(),
                failures == 0 && clock.idle_claims > 0,
                maintenance.as_ref().is_some_and(|m| !m.is_finished()),
                &mut idle_exit,
            ) {
                LoopExit::Continue => {}
                LoopExit::Stop(msg) => {
                    log(msg);
                    break;
                }
                LoopExit::Sleep => {
                    log("Tico runner: no work for TICO_IDLE_EXIT_SECS; exiting so this computer can sleep");
                    slept = true;
                    break;
                }
            }
            // The stream's word (a `work` event) wakes the loop at once instead of at the next quarter second, and a
            // release's catch-up pass is not left waiting behind a failing hub's longer retry.
            let wait = Duration::from_secs_f64(delay).min(
                self.events
                    .catch_up_in()
                    .map_or(Duration::MAX, |d| d + Duration::from_millis(50)),
            );
            let _ = tokio::time::timeout(wait, self.events.wake.notified()).await;
        }
        self.stop.store(true, Ordering::SeqCst);
        self.events.close();
        for (_, w) in workers {
            let _ = w.await;
        }
        if let Some(m) = maintenance {
            m.abort();
        }
        // No periodic prune sets off a stop after the last one is joined.
        keeper_task.abort();
        session_sweep.abort();
        let _ = session_sweep.await;
        let _ = keeper_task.await;
        self.pi.prune(true).await;
        self.keeper.prune(true).await;
        // Git the runner started for mirrors, checkouts and worktrees goes with it, credential helpers included.
        crate::gitrun::stop_all();
        self.worktrees.settle().await;
        slept
    }

    async fn tick(
        self: &Arc<Self>,
        clock: &mut Clock,
        workers: &mut HashMap<String, JoinHandle<Result<(), String>>>,
        maintenance: &mut Option<JoinHandle<Result<(), ApiError>>>,
        paused_note: &mut String,
    ) -> Result<(), ApiError> {
        // A stop runs its own timer (Drain::stop); it never starts an update's drain.
        let restarting = self.restart.lock().unwrap().is_some();
        let updating = || crate::follow::shared().is_some_and(|f| f.draining());
        // Claims stay open for as long as a job holds the restart back, up to the hours it asked for: turns would
        // otherwise wait as long.
        let held = self.jobs.close(restarting || updating());
        if (restarting || updating()) && !held {
            if crate::follow::feature("runner_drain") {
                self.drain.begin(Instant::now());
            }
        } else {
            self.drain.end(); // a failed or canceled update takes work again
        }
        let finished: Vec<String> = workers
            .iter()
            .filter(|(_, w)| w.is_finished())
            .map(|(a, _)| a.clone())
            .collect();
        for aid in finished {
            let worker = workers.remove(&aid).unwrap();
            let outcome = match worker.await {
                Ok(Ok(())) => None,
                Ok(Err(e)) => Some(e),
                Err(e) => Some(format!("worker ended: {e}")),
            };
            if let Some(why) = outcome {
                // The saved reason names the error, so the turn does not read as a runner restart. Saved while the
                // attempt still counts as active, so recovery cannot save its own reason first.
                log(&format!(
                    "Tico runner: worker {aid} failed ({why}); recovering saved attempt"
                ));
                let id = aid.clone();
                if let Ok(Some(row)) = self.state.off(move |s| s.unfinished_attempt(&id)).await {
                    let reason = format!("The runner stopped this turn on an error ({why}); see this computer's runner log");
                    let _ = self.save_recovery(&row, &reason).await;
                }
            }
            self.drain.finish(&aid);
            self.active.lock().unwrap().remove(&aid);
            self.places.lock().unwrap().remove(&aid);
            self.attempt_bots.lock().unwrap().remove(&aid);
            self.lanes.attempts.lock().unwrap().remove(&aid);
            clock.next_claim = None; // capacity came free: look for the next job now
        }
        self.pi.prune(false).await;
        if maintenance.as_ref().is_some_and(|m| m.is_finished()) {
            match maintenance.take().unwrap().await {
                Ok(Ok(())) => self.events.note_hub_up(),
                Ok(Err(e)) => {
                    if is_hub_down(&e) {
                        self.events.note_hub_down();
                    }
                    log(&format!(
                        "Tico runner: heartbeat failed ({}); will retry",
                        describe(&e)
                    ));
                }
                Err(_) => {}
            }
        }
        // The company's providers changed: the config the harness relay reads (the runtimes it installs, the fallback
        // models) is read again at once, even while a pass is running (relays.rs), and a full pass follows.
        if clock.wants(&self.events, "config", None) {
            crate::relays::config_changed();
            self.events.ask(&["sync"]);
        }
        if maintenance.is_none() && !self.events.hub_backing_off() {
            // A credential changed in the app: its model keys are fetched again by this pass, not after KEY_REFRESH.
            if clock.wants(&self.events, "keys", None) {
                for runtime in crate::harness_tools::runtimes() {
                    if !crate::signin::headless_names(&runtime).is_empty() {
                        self.sign_in.refresh_now(&runtime);
                    }
                }
                readiness::request_probe();
            }
            let full = clock.wants(&self.events, "sync", Some(15.0));
            // A sign-in, sign-out or refusal changed: the heartbeat goes now. No probe is asked for here: a sign-in or
            // sign-out asks once its action has finished (login.rs Session::finish), so the probe reads the result.
            let dirty = self.sign_in.take_dirty();
            let forced = clock.wants(&self.events, "heartbeat", None) | dirty;
            if full
                || forced
                || clock
                    .last_heartbeat
                    .is_none_or(|t| t.elapsed().as_secs_f64() >= 15.0)
            {
                let me = self.clone();
                *maintenance = Some(tokio::spawn(async move { me.maintain(full, forced).await }));
                clock.last_heartbeat = Some(Instant::now());
            }
        }
        crate::relays::poll(self);
        let mut blocked = self.shutdown.lock().unwrap().is_some()
            || restart_blocks_claims(
                self.restart.lock().unwrap().filter(|_| !held),
                Instant::now(),
                crate::follow::feature("runner_drain"),
            );
        if !blocked {
            if let Some(follower) = crate::follow::shared() {
                let active = !self.is_idle(workers.is_empty());
                blocked = follower.holds_claims(&self.jobs, active, restarting).await;
                if !follower.draining() {
                    self.drain.end();
                } // a timed-out drain can release claims in this tick
            }
        }
        if !blocked {
            // Programs bots declare in `watchers:` (crate::watchers); a failure is logged and never stops the runner.
            let assignments = self.assignments_seen();
            let ctx = crate::watchers::Ctx {
                client: self.client.clone(),
                url: self.config.url(),
                projects_dir: self.config.projects_dir(),
                state_dir: self.state.directory.clone(),
            };
            self.perbot.watchers.tick(&self.config, &assignments, ctx);
        }
        // The server reserves starts atomically; waiting workers do not consume computer capacity.
        let claiming_since = Instant::now();
        let mut asks = FuturesUnordered::new();
        let (mut asked, mut over, mut failed) = (0u64, false, None);
        loop {
            let draining = self.drain.claims_closed();
            let replay_only = blocked || draining;
            let lost = self.unanswered();
            let wide = match (over, replay_only) {
                (true, _) => 0,
                (_, true) => lost * usize::from(draining),
                _ => lost.max(clock.claims_at_once()),
            };
            while asks.len() < wide {
                let again = asks.len() < lost;
                let mut places = self.places.lock().unwrap();
                let limit = self.turn_limit.load(Ordering::SeqCst);
                if !replay_only
                    && (!self.may_claim(places.len(), asks.len(), limit)
                        || !(clock.claim_due(&self.events) || again)
                        || (self.holds_for_disk(self.free_disk()) && !again))
                {
                    break;
                }
                asked += 1;
                let place = format!("{CLAIM_PLACE}{asked}>");
                if replay_only || places.len() < limit {
                    places.insert(place.clone());
                }
                asks.push(self.ask(place, replay_only));
            }
            // Every claim is heard out before this pass ends, whatever closes or fails meanwhile.
            let Some((place, result)) = asks.next().await else {
                break;
            };
            {
                let mut places = self.places.lock().unwrap();
                places.remove(&place);
                if let Some(attempt) = result.as_ref().ok().and_then(|r| r.attempt.as_ref()) {
                    // A turn claimed while every place is taken is parked: it asks for a place when one frees.
                    if places.len() < self.turn_limit.load(Ordering::SeqCst)
                        || !attempt.contains_key("start_reservation_seconds")
                    {
                        places.insert(text_of(&attempt["id"]));
                    }
                }
            }
            let result = match result {
                Ok(result) => result,
                Err(e) => {
                    over = true;
                    clock.in_a_row = 0;
                    failed.get_or_insert(e);
                    continue;
                }
            };
            let attempt = result.attempt.map(Value::Object);
            let got = attempt.is_some();
            if let Some(attempt) = attempt {
                let aid = text_of(&attempt["id"]);
                mark("claimed", &aid);
                self.drain.register(&aid);
                self.drain.due(&aid, Instant::now());
                self.active.lock().unwrap().insert(aid.clone());
                self.attempt_bots
                    .lock()
                    .unwrap()
                    .insert(aid.clone(), text_of(&attempt["bot"]));
                self.lanes
                    .attempts
                    .lock()
                    .unwrap()
                    .insert(aid.clone(), crate::sessions::LiveTurn::of(&attempt));
                let saved = attempt.clone();
                if let Err(e) = self.state.off(move |s| s.record(&saved)).await {
                    log(&format!("Tico runner: could not save attempt {aid} ({e})"));
                }
                let me = self.clone();
                workers.insert(aid, tokio::spawn(async move { me.execute(attempt).await }));
            }
            clock.next_claim =
                Some(Instant::now() + Duration::from_secs_f64(clock.claim_wait(got)));
            clock.claimed(got);
            let paused = result.paused.unwrap_or_default();
            if !paused.is_empty() && paused != *paused_note {
                log(&format!(
                    "Tico runner: the server is not giving this computer work: {paused}"
                ));
                *paused_note = paused;
            }
            if got {
                let finished = workers.values().any(JoinHandle::is_finished);
                over |= !clock.claim_again(&self.events, claiming_since.elapsed(), finished);
            }
        }
        failed.map_or(Ok(()), Err)
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::readiness::probe_tests::{fake_runtimes, RuntimePath, PATH_LOCK};

    /// The run loop one tick at a time, with what it keeps between ticks. No heartbeat pass runs beside it.
    pub(crate) struct Ticks {
        clock: Clock,
        workers: HashMap<String, JoinHandle<Result<(), String>>>,
        maintenance: Option<JoinHandle<Result<(), ApiError>>>,
    }

    impl Ticks {
        pub(crate) fn new() -> Self {
            Ticks {
                clock: Clock {
                    polled: [None; crate::events::CHANNELS.len()],
                    next_claim: None,
                    in_a_row: 0,
                    idle_claims: 0,
                    claim_hint: (None, CLAIM_IDLE_MAX),
                    claim_live_at: None,
                    last_heartbeat: None,
                },
                workers: HashMap::new(),
                maintenance: Some(tokio::spawn(std::future::pending())),
            }
        }

        pub(crate) async fn tick(&mut self, runner: &Arc<Runner>) {
            // Boxed: too big a future for a test thread's stack.
            Box::pin(runner.tick(
                &mut self.clock,
                &mut self.workers,
                &mut self.maintenance,
                &mut String::new(),
            ))
            .await
            .unwrap();
        }

        /// The turns the loop has not reaped yet.
        pub(crate) fn turns(&self) -> usize {
            self.workers.len()
        }
    }

    impl Drop for Ticks {
        fn drop(&mut self) {
            if let Some(m) = &self.maintenance {
                m.abort();
            }
        }
    }

    // What a server from before `isolated` (main 95cbeb29) answers a check-in that carries it, word for word.
    const BEFORE_ISOLATED: &str = r#"{"error": {"code": "validation", "retryable": false, "detail": "body.readiness.StructuredReadiness.isolated: Extra inputs are not permitted; body.readiness.dict[constrained-str,bool].runtimes: Input should be a valid boolean; body.readiness.dict[constrained-str,bool].bots: Input should be a valid boolean"}}"#;

    #[tokio::test]
    async fn a_heartbeat_too_large_for_the_hub_goes_again_with_half_its_instructions() {
        let too_large =
            r#"{"error":{"code":"too_large","detail":"Request exceeds the upload limit"}}"#;
        let (url, seen) = crate::client::tests::serve(vec![
            (413, too_large),
            (413, too_large),
            (200, r#"{"ok": true}"#),
        ])
        .await;
        let dir = std::env::temp_dir().join(format!("tico-413-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Runner::new(config, client, State::open(&dir.join("state")).unwrap());
        let mut body = json!({"version": "test", "platform": "linux", "readiness": {"schema_version": 1},
                              "mail_agent_instructions": {"inbox": "# Inbox"},
                              "agent_instructions": {"a": "# A", "b": "# B", "c": "# C", "d": "# D"}});
        let (beat, tries) = runner.post_heartbeat(&mut body).await;
        assert_eq!((beat.is_ok(), tries), (true, 3));
        assert_eq!(body["agent_instructions"], json!({"a": "# A"}));
        assert_eq!(body["mail_agent_instructions"], json!({"inbox": "# Inbox"}));
        assert!(seen.lock().unwrap()[1].contains(r##""b":"# B""##));
        std::fs::remove_dir_all(dir).ok();
    }

    #[tokio::test]
    async fn a_full_disk_holds_new_work_until_there_is_room_again() {
        let dir = std::env::temp_dir().join(format!("tico-disk-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Runner::new(config, client, State::open(&dir.join("state")).unwrap());
        for (free, holds) in [
            (CLAIM_ROOM, false),
            (CLAIM_ROOM - 1, true),
            (CLAIM_ROOM, true), // a disk at the limit does not take and hold work by turns
            (2 * CLAIM_ROOM, false),
            (u64::MAX, false),
        ] {
            assert_eq!(runner.holds_for_disk(free), holds, "{free} bytes free");
        }
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_too_large_heartbeat_sheds_instructions_then_mail_then_gives_up() {
        let mut body = json!({"agent_instructions": {"a": "", "b": ""}, "mail_agent_instructions": {"m": "x"}});
        assert!(shrink_instructions(&mut body));
        assert_eq!(body["agent_instructions"], json!({"a": ""}));
        assert!(shrink_instructions(&mut body));
        assert_eq!(body["agent_instructions"], json!({}));
        assert!(shrink_instructions(&mut body));
        assert_eq!(body["mail_agent_instructions"], json!({}));
        assert!(!shrink_instructions(&mut body));
    }

    #[test]
    fn an_events_batch_stops_before_the_row_that_would_pass_the_limit_but_always_takes_one() {
        let row =
            |n: usize| json!({"seq": n, "kind": "delta", "payload": {"text": "x".repeat(1000)}});
        let rows: Vec<Value> = (1..=10).map(row).collect();
        let one = serde_json::to_vec(&rows[0]).unwrap().len();
        let all = usize::MAX;
        for (limit, cap, taken) in [
            (13 + 3 * one + 2, all, 3),
            (13 + 3 * one + 1, all, 2),
            (10, all, 1),
            (all, all, 10),
            (all, 4, 4),
            (13 + 3 * one + 2, 5, 3),
        ] {
            let (body, sent) = events_body(&rows, limit, cap);
            assert_eq!(sent, taken, "limit {limit}, cap {cap}");
            // The bytes a server has always been sent for these rows, so a retry matches what it stored.
            assert_eq!(
                body,
                serde_json::to_vec(&json!({"events": &rows[..taken]})).unwrap()
            );
        }
    }

    #[test]
    fn a_shortened_event_keeps_its_names_and_short_texts_and_always_fits() {
        let output = "line of \"output\"\n".repeat(200_000);
        let mut row = json!({"seq": 7, "kind": "tool", "payload": {
            "id": "call-1", "status": "completed", "result": {"parts": [output, "kept"]}}});
        let body = shortened_body(&mut row, HUB_BODY_BYTES);
        assert!(body.len() <= HUB_BODY_BYTES && body.len() > HUB_BODY_BYTES / 4);
        let payload = &row["payload"];
        assert_eq!(payload["id"], "call-1");
        assert_eq!(payload["status"], "completed");
        assert_eq!(payload["result"]["parts"][1], "kept");
        let cut = payload["result"]["parts"][0].as_str().unwrap();
        assert!(output.starts_with(cut.strip_suffix(EVENT_CUT).unwrap()));

        let mut row =
            json!({"seq": 8, "kind": "tool", "payload": {"parts": vec!["0123456789"; 200_000]}});
        assert!(shortened_body(&mut row, HUB_BODY_BYTES).len() < 200);
        assert_eq!(row["payload"]["text"], "(This was too large to send.)");
    }

    #[tokio::test]
    async fn a_new_runner_checks_in_with_a_server_from_before_isolation_reports_and_still_claims_work(
    ) {
        let (url, seen) = crate::client::tests::serve(vec![
            (422, r#"{"error":{"code":"validation","detail":"body.device_id: Extra inputs are not permitted"}}"#),
            (422, BEFORE_ISOLATED),
            (200, r#"{"ok": true}"#),
            (200, r#"{"attempt": {"id": "att-1", "bot": "ops"}}"#),
        ]).await;
        let dir =
            std::env::temp_dir().join(format!("tico-old-server-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Runner::new(config, client, State::open(&dir.join("state")).unwrap());
        let mut body = json!({"version": "test", "platform": "linux", "device_id": "a".repeat(64), "readiness": {"schema_version": 1, "isolated": true,
                              "runtimes": {"pi": {"installed": true}}, "bots": {"ops": {"ready": true}}}});
        let (beat, tries) = runner.post_heartbeat(&mut body).await;
        crate::lanes::release("device_id");
        crate::lanes::release("readiness.isolated");
        assert_eq!((beat.is_ok(), tries), (true, 3));
        let claimed = runner.claim_next().await.unwrap();
        assert_eq!(claimed.attempt.unwrap()["id"], "att-1");
        let seen = seen.lock().unwrap();
        assert!(seen[0].contains("device_id") && !seen[1].contains("device_id"));
        assert!(seen[0].contains("\"isolated\":true"), "{}", seen[0]);
        // The same check-in again, less the one field the older server doesn't know: then the claim.
        assert!(
            seen[2].starts_with("POST /api/v2/runners/heartbeat") && !seen[2].contains("isolated"),
            "{}",
            seen[2]
        );
        assert!(
            seen[2].contains("\"ops\":{\"ready\":true}")
                && seen[2].contains("\"pi\":{\"installed\":true}"),
            "{}",
            seen[2]
        );
        assert!(
            seen[3].starts_with("POST /api/v2/jobs/claim"),
            "{}",
            seen[3]
        );
    }

    #[tokio::test]
    #[allow(clippy::await_holding_lock)] // the holds lock is held only to keep other tests' holds out of this one
    async fn a_new_runner_checks_in_with_a_floor_hub_that_refuses_plan_usage_and_the_browser_report(
    ) {
        let _turn = crate::lanes::holding();
        let capabilities = crate::lanes::capabilities(true);
        let index = capabilities
            .iter()
            .position(|c| *c == "plan_usage_v1")
            .unwrap();
        // What a 0.6.0 hub (backend/app.py validation_error) answers each, word for word but for the long enum.
        let plan_usage: &'static str = Box::leak(
            format!(
                r#"{{"error":{{"code":"validation","detail":"body.capabilities.{index}: Input should be 'assignment_instances_v1', 'task_lanes_v2' or 'make_page'"}}}}"#
            )
            .into_boxed_str(),
        );
        let (url, seen) = crate::client::tests::serve(vec![
            (422, plan_usage),
            (422, r#"{"error":{"code":"validation","detail":"body.readiness.StructuredReadiness.browser: Extra inputs are not permitted; body.readiness.dict[constrained-str,bool].schema_version: Input should be a valid boolean"}}"#),
            (200, r#"{"ok": true}"#),
        ])
        .await;
        let dir =
            std::env::temp_dir().join(format!("tico-floor-hub-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Runner::new(config, client, State::open(&dir.join("state")).unwrap());
        let mut body = json!({"version": "test", "platform": "linux", "capabilities": capabilities,
                              "readiness": {"schema_version": 1, "browser": {"found": true}}});
        let (beat, tries) = runner.post_heartbeat(&mut body).await;
        let next = crate::lanes::capabilities(true);
        crate::lanes::release("plan_usage_v1");
        crate::lanes::release("readiness.browser");
        assert_eq!((beat.is_ok(), tries), (true, 3));
        let seen = seen.lock().unwrap();
        assert!(seen[0].contains("\"plan_usage_v1\"") && !seen[1].contains("\"plan_usage_v1\""));
        assert!(
            seen[1].contains("\"browser\":{") && !seen[2].contains("\"browser\":{"),
            "{}",
            seen[2]
        );
        // Every other capability goes on, and the next heartbeat leaves plan usage out from the start.
        for c in capabilities.iter().filter(|c| **c != "plan_usage_v1") {
            assert!(seen[2].contains(&format!("\"{c}\"")), "{c}: {}", seen[2]);
        }
        assert!(!next.contains(&"plan_usage_v1") && next.contains(&"computer_logins_v1"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_panic_since_the_last_pass_is_the_first_thing_a_pass_sends() {
        let _path_guard = PATH_LOCK.lock().await;
        let _one = crate::panics::TEST_LOCK.lock().await;
        let (url, seen) = crate::client::tests::serve(vec![(200, r#"{"ok": true}"#)]).await;
        let dir = std::env::temp_dir().join(format!(
            "tico-panic-report-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Arc::new(Runner::new(
            config,
            client,
            State::open(&dir.join("state")).unwrap(),
        ));
        crate::panics::note_for_test("src/drive.rs", 4242);
        // The rest of the pass finds no server: only what it sent first matters here.
        let _ = tokio::time::timeout(
            std::time::Duration::from_secs(30),
            runner.maintain(false, false),
        )
        .await;
        let seen = seen.lock().unwrap();
        assert!(
            seen[0].starts_with("POST /api/v2/runners/errors")
                && seen[0].contains(r#"{"file":"src/drive.rs","line":4242}"#),
            "{}",
            seen[0]
        );
    }

    /// What a refused heartbeat does to a result an outage left here: the requests the hub got, and what is still saved.
    async fn heartbeat_refused(status: &'static str, taken: bool) -> (Vec<String>, usize) {
        // A pass sends the panics another test noted for itself.
        let _path_guard = PATH_LOCK.lock().await;
        let _one = crate::panics::TEST_LOCK.lock().await;
        let (url, seen) = crate::drive::tests::hub_answering(move |path, body| {
            if path.contains("/attempts/") && taken {
                crate::drive::tests::events_taken(body)
            } else if path.ends_with("/runners/heartbeat") || path.contains("/attempts/") {
                let error = json!({"code": "synthetic", "detail": "Synthetic refusal"});
                (status, json!({ "error": error }))
            } else {
                ("200 OK", json!({}))
            }
        })
        .await;
        let dir = std::env::temp_dir().join(format!(
            "tico-refused-heartbeat-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let state = State::open(&dir.join("state")).unwrap();
        let runner = Arc::new(Runner::new(config, client, state));
        let attempt = json!({"id": "a1", "bot": "ops"});
        runner.state.record(&attempt).unwrap();
        runner.state.phase("a1", "running").unwrap();
        let done = json!({"outcome": "completed", "text": "Done."});
        runner
            .state
            .finish("a1", done.as_object().unwrap(), None)
            .unwrap();
        let checked_in = runner.maintain(false, true).await;
        assert!(checked_in.is_err(), "the heartbeat was refused");
        let left = runner.state.unfinished().unwrap().len();
        std::fs::remove_dir_all(dir).unwrap();
        let seen = seen.lock().unwrap().clone();
        (seen, left)
    }

    #[tokio::test]
    async fn a_saved_result_goes_to_a_hub_that_refuses_the_heartbeat() {
        let (seen, left) = heartbeat_refused("400 Bad Request", true).await;
        assert!(
            seen.iter()
                .any(|r| r.contains("/attempts/a1/complete") && r.contains("Done.")),
            "{seen:?}"
        );
        assert_eq!(left, 0);
    }

    /// A hub that does not know this computer's credential refuses everything it sends, not this result.
    #[tokio::test]
    async fn a_saved_result_outlasts_a_hub_that_does_not_know_this_computer() {
        let (seen, left) = heartbeat_refused("401 Unauthorized", false).await;
        assert_eq!(left, 1, "{seen:?}");
    }

    #[test]
    fn old_servers_keep_the_restart_claim_window() {
        let asked = Instant::now();
        assert!(!restart_blocks_claims(None, asked, true));
        assert!(!restart_blocks_claims(Some(asked), asked, false));
        assert!(!restart_blocks_claims(
            Some(asked),
            asked + Duration::from_secs(1199),
            false
        ));
        assert!(restart_blocks_claims(
            Some(asked),
            asked + Duration::from_secs(1200),
            false
        ));
        assert!(restart_blocks_claims(Some(asked), asked, true));
    }

    #[test]
    fn a_restart_under_way_rides_on_the_heartbeat_and_an_older_server_gets_it_held_back() {
        let mut body = json!({"version": "test"});
        add_restart(&mut body, None);
        assert!(body.get("restart").is_none());
        add_restart(&mut body, Some("2026-10-17T11:41:00+00:00"));
        assert_eq!(
            body["restart"],
            json!({"since": "2026-10-17T11:41:00+00:00"})
        );
        let field =
            crate::lanes::refused_field("body.restart: Extra inputs are not permitted", &body);
        assert_eq!(field.as_deref(), Some("restart"));
        crate::lanes::hold_back("restart");
        crate::lanes::drop_held(&mut body);
        crate::lanes::release("restart");
        assert!(body.get("restart").is_none() && body["version"] == "test");
    }

    #[test]
    fn steady_drops_volatile_keys_and_sorts() {
        let v = json!({"b": 1, "a": {"free_bytes": 5, "total_bytes": 9}, "at": 3});
        assert_eq!(steady(&v).to_string(), r#"{"a":{"total_bytes":9},"b":1}"#);
    }

    #[test]
    fn archived_bots_are_not_readiness_candidates_and_a_capacity_refusal_is_recognised() {
        let live = json!({"bot": "ops", "state": "active"});
        let gone = json!({"bot": "qa-old", "state": "archived"});
        assert_eq!(readiness_candidates(&[gone, live.clone()]), vec![live]);
        assert!(capacity_refused(
            "body.capacity: Input should be less than or equal to 32"
        ));
        assert!(!capacity_refused("body.readiness.capacity_note: bad"));
    }

    #[test]
    fn a_server_rolled_back_loses_only_each_models_own_week() {
        let week = json!({"used_percent": 17});
        let mut body = json!({"readiness": {"runtimes": {"claude": {"installed": true, "weekly": week, "model_weekly": week}}},
                              "profiles": [{"name": "acme", "runtimes": {"claude": {"weekly": week, "model_weekly": week}}}]});
        assert!(strip_model_weekly(&mut body) && !strip_model_weekly(&mut body));
        assert_eq!(
            body,
            json!({"readiness": {"runtimes": {"claude": {"installed": true, "weekly": week}}},
                   "profiles": [{"name": "acme", "runtimes": {"claude": {"weekly": week}}}]})
        );
    }

    #[test]
    fn accounts_stay_here_until_the_server_takes_them() {
        let mut body = json!({"readiness": {"runtimes": {"claude": {"installed": true, "account": {"email": "ops@acme.example"},
                                                               "weekly": {"used_percent": 17}, "five_hour": {"used_percent": 53}}}},
                              "profiles": [{"name": "acme", "runtimes": {"codex": {"signed_in": true, "weekly": {"used_percent": 3},
                                            "account": {"plan": "pro"}, "five_hour": {"used_percent": 9}}}}]});
        assert!(strip_accounts(&mut body) && !strip_accounts(&mut body));
        assert_eq!(
            body["readiness"]["runtimes"]["claude"],
            json!({"installed": true})
        );
        assert_eq!(
            body["profiles"][0]["runtimes"]["codex"],
            json!({"signed_in": true, "weekly": {"used_percent": 3}})
        );
    }

    #[test]
    fn a_profile_made_or_taken_out_while_running_counts_without_a_restart() {
        let dir =
            std::env::temp_dir().join(format!("tico-config-now-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        let start = json!({"url": "http://127.0.0.1:9", "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")});
        std::fs::write(&path, start.to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 1, 0).unwrap();
        let runner = Runner::new(config, client, State::open(&dir.join("state")).unwrap());
        assert!(crate::profiles::configured(&runner.config_now().data).is_empty());
        // A profile written to runner.json while running (`profile add`, or a hand edit).
        crate::profiles::add_profile(&runner.config, "chris-chatgpt").unwrap();
        let now = runner.config_now();
        assert_eq!(
            crate::profiles::select(&now.data, Some("chris-chatgpt"))
                .unwrap()
                .name,
            "chris-chatgpt"
        );
        assert!(
            crate::profiles::configured(&runner.config.data).is_empty(),
            "the start-up copy is unchanged"
        );
        // A file caught unreadable keeps the profiles last read.
        let written = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, "{").unwrap();
        assert_eq!(
            crate::profiles::configured(&runner.config_now().data).len(),
            1
        );
        // Taken out by hand: gone at the next read. Only profile keys are read again.
        let mut edited: Value = serde_json::from_str(&written).unwrap();
        edited.as_object_mut().unwrap().remove("profiles");
        edited["url"] = json!("http://elsewhere.invalid");
        std::fs::write(&path, edited.to_string()).unwrap();
        let now = runner.config_now();
        assert!(crate::profiles::configured(&now.data).is_empty());
        assert_eq!(now.url(), "http://127.0.0.1:9");
        std::fs::remove_dir_all(dir).ok();
    }

    #[tokio::test]
    async fn draining_replays_a_lost_claim_and_hands_back_the_recovered_lease() {
        let (url, seen) = crate::client::tests::serve(vec![
            (503, "{}"),
            (200, r#"{"attempt":{"id":"a1","bot":"ops","start_reserved":true}}"#),
            (422, r#"{"error":{"code":"validation","detail":"body.events.0.payload.planned_drain: Extra inputs are not permitted"}}"#),
            (200, r#"{"ack_seq":1}"#),
            (200, r#"{"outcome":"interrupted"}"#),
        ])
        .await;
        let dir = std::env::temp_dir().join(format!("tico-drain-claim-{}", uuid::Uuid::new_v4()));
        let config = Config {
            path: dir.join("runner.json"),
            data: json!({"projects_dir": dir.join("projects")})
                .as_object()
                .unwrap()
                .clone(),
        };
        let runner = Arc::new(Runner::new(
            config,
            Client::new(&url, "t", 5, 0).unwrap(),
            State::open(&dir.join("state")).unwrap(),
        ));
        let missed = runner.claim_next().await;
        assert!(missed.unwrap_err().retryable && runner.has_unanswered_claim());
        let now = Instant::now();
        *runner.shutdown.lock().unwrap() = Some(now);
        runner.drain.stop(now);
        runner.stop.store(true, Ordering::SeqCst); // keep background relays out of this tick
        let mut ticks = Ticks::new();
        ticks.tick(&runner).await;
        ticks.workers.remove("a1").unwrap().await.unwrap().unwrap();
        assert!(!runner.has_unanswered_claim());
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 5);
        assert_eq!(seen[0], seen[1], "replay the original body and key");
        assert!(
            seen[2].starts_with("POST /api/v2/attempts/a1/events")
                && seen[2].contains("\"planned_drain\":true")
        );
        assert!(!seen[3].contains("planned_drain") && seen[3].contains("\"yielded\":"));
        assert!(
            seen[4].starts_with("POST /api/v2/attempts/a1/complete")
                && seen[4].contains("\"yielded\":true")
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// With every routine place taken, and parked routine claims one short of what the server lets it hold, the computer
    /// still asks for work, so a person's message is claimed into the place kept for it. The hard limit never grows.
    #[tokio::test]
    async fn routine_cap_keeps_human_slot_and_starts_person_turn() {
        let person = r#"{"attempt":{"id":"p1","bot":"ops","start_reservation_seconds":180,"start_reserved":true,"message":{"from_actor":"human:ana"}}}"#;
        let (url, seen) = crate::client::tests::serve(vec![(200, person), (200, person)]).await;
        let dir =
            std::env::temp_dir().join(format!("tico-fast-lane-{}", uuid::Uuid::new_v4().simple()));
        let config = Config {
            path: dir.join("runner.json"),
            data: json!({"projects_dir": dir.join("projects")})
                .as_object()
                .unwrap()
                .clone(),
        };
        let runner = Arc::new(Runner::new(
            config,
            Client::new(&url, "t", 5, 0).unwrap(),
            State::open(&dir.join("state")).unwrap(),
        ));
        runner.stop.store(true, Ordering::SeqCst); // keep background relays out of these ticks
        let mut maintenance = Some(tokio::spawn(std::future::pending()));
        // (turns at once, start places, turns in a place, claimed turns) -> the places after one look for work
        for (limit, managed, placed, claimed, after) in [
            (3, true, 2, 5, Some(3)), // the third place is the person's
            (3, true, 3, 6, None),    // no claim left either
            (3, false, 3, 3, None),   // an older server fills places itself
            (1, true, 1, 1, Some(1)), // claimed and first in line for the only place
            (0, true, 0, 0, None),    // paused
        ] {
            runner.turn_limit.store(limit, Ordering::SeqCst);
            runner.start_places.store(managed, Ordering::SeqCst);
            let ids = |n: usize| (0..n).map(|i| format!("r{i}")).collect::<HashSet<_>>();
            *runner.places.lock().unwrap() = ids(placed).into_iter().collect();
            *runner.active.lock().unwrap() = ids(claimed).into_iter().collect();
            let mut clock = Clock {
                polled: [None; crate::events::CHANNELS.len()],
                next_claim: None,
                in_a_row: 0,
                idle_claims: 0,
                claim_hint: (None, CLAIM_IDLE_MAX),
                claim_live_at: None,
                last_heartbeat: None,
            };
            let mut workers = HashMap::new();
            let asked = seen.lock().unwrap().len();
            runner
                .tick(
                    &mut clock,
                    &mut workers,
                    &mut maintenance,
                    &mut String::new(),
                )
                .await
                .unwrap();
            let case = (limit, managed, placed, claimed);
            let worker = workers.remove("p1");
            assert_eq!(worker.is_some(), after.is_some(), "{case:?}");
            if let Some(worker) = worker {
                worker.abort(); // the turn itself is execute::tests' part
            }
            let asks = seen.lock().unwrap().len() - asked;
            assert_eq!(asks, usize::from(after.is_some()), "{case:?}");
            let places = runner.places.lock().unwrap();
            assert_eq!(places.len(), after.unwrap_or(placed), "{case:?}");
            assert!(places.len() <= limit, "{case:?}");
            assert_eq!(places.contains("p1"), after == Some(3), "{case:?}");
        }
        maintenance.unwrap().abort();
        let seen = seen.lock().unwrap();
        assert!(seen.iter().all(|r| r.starts_with("POST /api/v2/jobs/claim")
            && r.contains("\"start_places\":true")
            && !r.contains("people_only")));
        std::fs::remove_dir_all(dir).ok();
    }

    /// A server that takes `delay` for a claim and answers several at once. It gives each waiting turn out once, to the
    /// key that asked, and loses the first answers of the turns in `loses`. Any other request stays unanswered.
    struct Line {
        waiting: Mutex<Vec<String>>,
        loses: Vec<&'static str>,
        managed: bool,
        delay: Duration,
        given: Mutex<HashMap<String, String>>,
        /// Every claim: its key and body.
        asked: Mutex<Vec<(String, String)>>,
        open: AtomicUsize,
        most_open: AtomicUsize,
        /// Turns given out and claims on their way, at their most.
        most_held: AtomicUsize,
    }

    impl Line {
        async fn serve(
            turns: usize,
            loses: Vec<&'static str>,
            managed: bool,
        ) -> (Arc<Line>, Arc<Runner>, std::path::PathBuf) {
            let line = Arc::new(Line {
                waiting: Mutex::new((1..=turns).rev().map(|n| format!("t{n}")).collect()),
                loses,
                managed,
                delay: Duration::from_millis(60),
                given: Mutex::default(),
                asked: Mutex::default(),
                open: AtomicUsize::new(0),
                most_open: AtomicUsize::new(0),
                most_held: AtomicUsize::new(0),
            });
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let url = format!("http://{}", listener.local_addr().unwrap());
            let hub = line.clone();
            tokio::spawn(async move {
                while let Ok((socket, _)) = listener.accept().await {
                    tokio::spawn(hub.clone().answer(socket));
                }
            });
            let dir =
                std::env::temp_dir().join(format!("tico-line-{}", uuid::Uuid::new_v4().simple()));
            let config = Config {
                path: dir.join("runner.json"),
                data: json!({"projects_dir": dir.join("projects")})
                    .as_object()
                    .unwrap()
                    .clone(),
            };
            let runner = Arc::new(Runner::new(
                config,
                Client::new(&url, "t", 5, 0).unwrap(),
                State::open(&dir.join("state")).unwrap(),
            ));
            runner.stop.store(true, Ordering::SeqCst); // keep background relays out of these ticks
            runner.start_places.store(managed, Ordering::SeqCst);
            runner.turn_limit.store(20, Ordering::SeqCst);
            (line, runner, dir)
        }

        async fn answer(self: Arc<Self>, mut socket: tokio::net::TcpStream) {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            let (mut got, mut buf) = (Vec::new(), [0u8; 8192]);
            let (head, body) = loop {
                let n = socket.read(&mut buf).await.unwrap_or(0);
                if n == 0 {
                    return;
                }
                got.extend_from_slice(&buf[..n]);
                let text = String::from_utf8_lossy(&got).to_string();
                if let Some((head, body)) = text.split_once("\r\n\r\n") {
                    let head = head.to_ascii_lowercase();
                    let length = head
                        .lines()
                        .find_map(|l| l.strip_prefix("content-length:")?.trim().parse().ok());
                    if body.len() >= length.unwrap_or(0) {
                        break (head, body.to_string());
                    }
                }
            };
            if !head.starts_with("post /api/v2/jobs/claim") {
                return std::future::pending().await;
            }
            let key = head
                .lines()
                .find_map(|l| l.strip_prefix("idempotency-key:"))
                .unwrap()
                .trim()
                .to_string();
            let open = self.open.fetch_add(1, Ordering::SeqCst) + 1;
            self.most_open.fetch_max(open, Ordering::SeqCst);
            self.most_held
                .fetch_max(open + self.given.lock().unwrap().len(), Ordering::SeqCst);
            self.asked.lock().unwrap().push((key.clone(), body));
            tokio::time::sleep(self.delay).await;
            let (turn, again) = {
                let mut given = self.given.lock().unwrap();
                let again = given.contains_key(&key);
                if !again {
                    if let Some(next) = self.waiting.lock().unwrap().pop() {
                        given.insert(key.clone(), next);
                    }
                }
                self.open.fetch_sub(1, Ordering::SeqCst);
                (given.get(&key).cloned(), again)
            };
            let lost = turn.as_deref().is_some_and(|t| self.loses.contains(&t)) && !again;
            let mut attempt =
                json!({"id": turn, "bot": turn, "message": {"from_actor": "human:ana"}});
            if self.managed {
                attempt["start_reserved"] = json!(true);
                attempt["start_reservation_seconds"] = json!(180);
            }
            let (status, body) = match (lost, turn) {
                (true, _) => (503, json!({})),
                (_, None) => (200, json!({"attempt": null})),
                _ => (200, json!({"attempt": attempt})),
            };
            let body = body.to_string();
            let reply = format!(
                "HTTP/1.1 {status} X\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = socket.write_all(reply.as_bytes()).await;
        }
    }

    #[tokio::test]
    async fn waiting_turns_are_asked_for_two_at_a_time_and_a_lone_one_as_before() {
        // (turns waiting) -> (claims open at once, claims in all)
        for (turns, open, claims) in [(0, 1, 1), (1, 1, 2), (2, 2, 4), (8, 2, 10)] {
            let (line, runner, dir) = Line::serve(turns, vec![], true).await;
            let mut ticks = Ticks::new();
            ticks.tick(&runner).await;
            assert_eq!(ticks.turns(), turns);
            assert_eq!(
                line.most_open.load(Ordering::SeqCst),
                open,
                "{turns} turns waiting"
            );
            assert_eq!(
                line.asked.lock().unwrap().len(),
                claims,
                "{turns} turns waiting"
            );
            ticks.workers.values().for_each(JoinHandle::abort);
            std::fs::remove_dir_all(dir).ok();
        }
    }

    #[tokio::test]
    async fn claims_on_their_way_count_against_what_this_computer_may_hold() {
        // (turns at once, start places, the most turns the server may have given out or be asked for)
        for (limit, managed, most) in [(3, false, 3), (4, false, 4), (2, true, 4), (3, true, 6)] {
            let (line, runner, dir) = Line::serve(12, vec![], managed).await;
            runner.turn_limit.store(limit, Ordering::SeqCst);
            let mut ticks = Ticks::new();
            ticks.tick(&runner).await;
            let case = (limit, managed);
            assert_eq!(ticks.turns(), most, "{case:?}");
            assert_eq!(line.most_held.load(Ordering::SeqCst), most, "{case:?}");
            let places = runner.places.lock().unwrap().clone();
            assert!(places.len() <= limit, "{case:?}: {places:?}");
            assert!(
                !places.iter().any(|p| p.starts_with("<claim")),
                "{places:?}"
            );
            ticks.workers.values().for_each(JoinHandle::abort);
            std::fs::remove_dir_all(dir).ok();
        }
    }

    /// Two answers are lost at once, each with a turn in it. Both claims go again as they were, also once the computer
    /// may take no new work, and every turn is here once.
    #[tokio::test]
    async fn each_of_two_lost_answers_is_asked_for_again_with_its_key() {
        for stopping in [false, true] {
            let (line, runner, dir) = Line::serve(6, vec!["t3", "t4"], true).await;
            let mut ticks = Ticks::new();
            let missed = Box::pin(runner.tick(
                &mut ticks.clock,
                &mut ticks.workers,
                &mut ticks.maintenance,
                &mut String::new(),
            ))
            .await;
            assert!(missed.unwrap_err().retryable && runner.has_unanswered_claim());
            assert_eq!(ticks.turns(), 2);
            let before = line.asked.lock().unwrap().clone();
            assert_eq!(before.len(), 4);
            if stopping {
                let now = Instant::now();
                *runner.shutdown.lock().unwrap() = Some(now);
                runner.drain.stop(now);
            }
            ticks.tick(&runner).await;
            assert!(!runner.has_unanswered_claim());
            let after = line.asked.lock().unwrap()[4..].to_vec();
            assert!(
                before[2..].iter().all(|lost| after.contains(lost)),
                "{before:?} {after:?}"
            );
            let turns: HashSet<_> = ticks.workers.keys().cloned().collect();
            let given: HashSet<_> = line.given.lock().unwrap().values().cloned().collect();
            assert_eq!(turns, given, "a turn the server gave out is not here");
            assert_eq!(turns.len(), if stopping { 4 } else { 6 });
            if stopping {
                assert_eq!(after.len(), 2, "a new claim while stopping");
                assert!(runner.drain.returning("t3") && runner.drain.returning("t4"));
            }
            ticks.workers.values().for_each(JoinHandle::abort);
            std::fs::remove_dir_all(dir).ok();
        }
    }

    #[tokio::test]
    async fn start_places_are_opt_in_and_a_server_rollback_drops_only_that_protocol() {
        let (url, seen) = crate::client::tests::serve(vec![
            (200, r#"{"attempt":null}"#),
            (200, r#"{"attempt":null}"#),
            (422, r#"{"error":{"code":"validation","detail":"body.start_places: Extra inputs are not permitted"}}"#),
            (200, r#"{"attempt":null}"#),
        ]).await;
        let dir =
            std::env::temp_dir().join(format!("tico-protocol-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url":url, "token":"synthetic", "runner_id":"r1", "projects_dir":dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let runner = Runner::new(
            config.clone(),
            Client::new(&config.url(), &config.token(), 5, 0).unwrap(),
            State::open(&dir.join("state")).unwrap(),
        );
        runner.claim_next().await.unwrap();
        runner.start_places.store(true, Ordering::SeqCst);
        runner.claim_next().await.unwrap();
        runner.claim_next().await.unwrap();
        let requests = seen.lock().unwrap();
        assert!(
            !requests[0].contains("start_places"),
            "older servers get their original contract"
        );
        assert!(requests[1].contains("\"start_places\":true"));
        assert!(requests[2].contains("start_places") && !requests[3].contains("start_places"));
        assert!(!runner.start_places.load(Ordering::SeqCst));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_heartbeat_reply_sets_the_turn_limit_and_an_absent_one_returns_it_to_the_machines_capacity(
    ) {
        let (url, _seen) = crate::client::tests::serve(vec![
            (200, r#"{"ok":true,"turns_at_once":1}"#),
            (200, r#"{"ok":true,"turns_at_once":0}"#),
            (200, r#"{"ok":true}"#),
        ])
        .await;
        let dir =
            std::env::temp_dir().join(format!("tico-turn-limit-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(
            &path,
            json!({"url":url, "token":"synthetic", "runner_id":"r1", "capacity":3,
                                     "projects_dir":dir.join("projects")})
            .to_string(),
        )
        .unwrap();
        let config = Config::load(&path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Runner::new(
            config.clone(),
            client,
            State::open(&dir.join("state")).unwrap(),
        );
        assert_eq!(runner.turn_limit.load(Ordering::SeqCst), 3);
        let mut body = json!({"version": "test"});
        assert!(runner.post_heartbeat(&mut body).await.0.is_ok());
        assert_eq!(runner.turn_limit.load(Ordering::SeqCst), 1);
        assert!(runner.post_heartbeat(&mut body).await.0.is_ok());
        assert_eq!(runner.turn_limit.load(Ordering::SeqCst), 0, "paused");
        assert!(runner.post_heartbeat(&mut body).await.0.is_ok());
        assert_eq!(runner.turn_limit.load(Ordering::SeqCst), 3);
        assert_eq!(
            runner.capacity, 3,
            "the machine's own capacity is what the heartbeat body reports"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_claim_whose_answer_was_lost_is_sent_again_with_its_key() {
        let (url, seen) = crate::client::tests::serve(vec![
            (503, r#"{"error":{"code":"unavailable","detail":"busy"}}"#),
            (200, r#"{"attempt":{"id":"a-late","bot":"ops"}}"#),
            (200, r#"{"attempt":null}"#),
        ])
        .await;
        let dir =
            std::env::temp_dir().join(format!("tico-lost-claim-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url":url, "token":"synthetic", "runner_id":"r1", "projects_dir":dir.join("projects")}).to_string()).unwrap();
        let config = Config::load(&path).unwrap();
        let runner = Runner::new(
            config.clone(),
            Client::new(&config.url(), &config.token(), 5, 0).unwrap(),
            State::open(&dir.join("state")).unwrap(),
        );
        assert!(runner.claim_next().await.is_err());
        runner.start_places.store(true, Ordering::SeqCst); // the next claim's own body differs
        let claimed = runner.claim_next().await.unwrap();
        assert_eq!(claimed.attempt.unwrap()["id"], "a-late");
        runner.claim_next().await.unwrap();
        let requests = seen.lock().unwrap();
        let key = |r: &str| {
            r.lines().find_map(|l| {
                l.split_once(':')
                    .filter(|(k, _)| k.eq_ignore_ascii_case("idempotency-key"))
                    .map(|(_, v)| v.trim().to_string())
            })
        };
        let body = |r: &str| r.split("\r\n\r\n").nth(1).unwrap_or("").to_string();
        assert_eq!(
            key(&requests[0]),
            key(&requests[1]),
            "the lost claim is asked again under its own key"
        );
        assert_eq!(
            body(&requests[0]),
            body(&requests[1]),
            "with the body the key was first sent with"
        );
        assert_ne!(
            key(&requests[1]),
            key(&requests[2]),
            "an answered claim is not repeated"
        );
        assert!(requests[2].contains("start_places"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn burst_preparation_heartbeat_wakes_claim() {
        let events = Events::new();
        ask_after_preparation(&events, &json!({"ops":{"ready":true}}));
        assert!(!events.take("claim"));
        ask_after_preparation(&events, &json!({"ops":{"burst_preparation":"ticket"}}));
        assert!(events.take("claim"));
    }

    #[tokio::test]
    async fn a_full_queue_yields_to_maintenance_and_completed_lanes_without_idle_backoff() {
        let events = Events::new();
        let mut clock = Clock {
            polled: [None; crate::events::CHANNELS.len()],
            next_claim: None,
            in_a_row: 0,
            idle_claims: 0,
            claim_hint: (None, CLAIM_IDLE_MAX),
            claim_live_at: None,
            last_heartbeat: None,
        };
        assert!(clock.claim_again(&events, Duration::ZERO, false));
        for (elapsed, finished) in [(Duration::from_secs(1), false), (Duration::ZERO, true)] {
            clock.next_claim = Some(Instant::now() + Duration::from_secs(60));
            assert!(!clock.claim_again(&events, elapsed, finished));
            tokio::time::timeout(Duration::from_secs(1), events.wake.notified())
                .await
                .unwrap();
            assert!(clock.claim_due(&events));
        }
    }

    #[test]
    fn idle_claims_back_off_to_two_seconds() {
        let mut c = Clock {
            polled: [None; crate::events::CHANNELS.len()],
            next_claim: None,
            in_a_row: 0,
            idle_claims: 0,
            claim_hint: (None, 2.0),
            claim_live_at: None,
            last_heartbeat: None,
        };
        let waits: Vec<f64> = (0..5).map(|_| c.claim_wait(false)).collect();
        assert_eq!(waits, vec![0.5, 1.0, 2.0, 2.0, 2.0]);
        assert_eq!(c.claim_wait(true), 0.25);
    }

    #[test]
    fn a_channel_is_taken_once_per_ask_and_each_channel_keeps_its_own_interval() {
        let events = Events::new();
        let mut c = Clock {
            polled: [None; crate::events::CHANNELS.len()],
            next_claim: None,
            in_a_row: 0,
            idle_claims: 0,
            claim_hint: (None, 2.0),
            claim_live_at: None,
            last_heartbeat: None,
        };
        assert!(c.wants(&events, "sync", Some(15.0)), "never read yet");
        assert!(!c.wants(&events, "sync", Some(15.0)), "read a moment ago");
        assert!(
            !c.wants(&events, "config", None),
            "neither asked for nor on an interval"
        );
        events.ask(&["config"]);
        assert!(c.wants(&events, "config", None) && !c.wants(&events, "config", None));
        assert!(
            !c.wants(&events, "sync", Some(15.0)),
            "the sync interval is its own"
        );
    }

    /// A runner whose probes find only the fake runtimes on PATH (the caller holds readiness::probe_tests::PATH_LOCK).
    fn probe_runner(root: &std::path::Path) -> Runner {
        std::fs::create_dir_all(root.join("projects")).unwrap();
        let data = json!({"projects_dir": root.join("projects").display().to_string()})
            .as_object()
            .unwrap()
            .clone();
        let config = Config {
            path: std::path::PathBuf::new(),
            data,
        };
        let client = Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        Runner::new(config, client, State::open(&root.join("state")).unwrap())
    }

    /// Probes run one at a time: a probe waits at the gate while another holds it, and starts and stores nothing until
    /// it is let through (finding 2).
    #[tokio::test]
    async fn a_probe_waits_at_the_gate_until_the_one_before_it_is_done() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("2.1.303");
        let runner = probe_runner(&fixture.root);
        let held = runner.probe_gate.lock().await;
        assert!(
            tokio::time::timeout(Duration::from_millis(100), runner.probe_now())
                .await
                .is_err(),
            "a probe waits while another holds the gate"
        );
        assert!(
            !runner.probed.lock().unwrap().schedule.ran_before(),
            "and stores nothing meanwhile"
        );
        assert!(
            runner.probed.lock().unwrap().rows.is_empty(),
            "and holds no rows meanwhile"
        );
        drop(held);
        runner.probe_now().await;
        assert!(runner.probed.lock().unwrap().schedule.ran_before());
    }

    /// An event's probe that changes a row asks for a heartbeat at once; a timer's probe asks for none (finding 4).
    #[tokio::test]
    async fn an_event_probe_that_changes_a_row_asks_for_a_heartbeat_at_once() {
        let _guard = PATH_LOCK.lock().await;
        let fixture = fake_runtimes("2.1.304");
        let runner = probe_runner(&fixture.root);
        runner.probe_on(false).await;
        assert!(
            !runner.events.take("heartbeat"),
            "a timer's probe asks for nothing"
        );
        runner.probed.lock().unwrap().rows.clear();
        runner.probe_on(true).await;
        assert!(
            runner.events.take("heartbeat"),
            "an event's probe that changed the rows asks for a heartbeat"
        );
    }

    /// Fake runtimes that hold each run until `gate` exists, so a probe can be caught part way through.
    fn held_runtimes() -> (RuntimePath, std::path::PathBuf, std::path::PathBuf) {
        let runtimes = RuntimePath::new();
        let root = &runtimes.root;
        let gate = root.join("release");
        let bin = root.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let log = root.join("spawns.log");
        for rt in crate::harness_tools::runtimes() {
            let exe = bin.join(crate::harness_tools::executable_for(&rt));
            let script = format!(
                "#!/bin/sh\necho \"{rt} $*\" >> '{log}'\ni=0\nwhile [ ! -f '{gate}' ] && [ $i -lt 400 ]; do sleep 0.05; i=$((i+1)); done\necho '2.1.305 (Claude Code)'\n",
                log = log.display(),
                gate = gate.display()
            );
            std::fs::write(&exe, script).unwrap();
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        (runtimes.install(), gate, log)
    }

    /// An input that changes while a probe runs is not recorded as read: the rows keep the inputs the probe began with,
    /// and one more probe is asked for, which reads the new inputs (finding 1 of the re-review).
    #[tokio::test]
    async fn an_input_that_changes_during_a_probe_is_not_recorded_as_read_and_asks_for_another() {
        let _guard = PATH_LOCK.lock().await;
        let (fixture, gate, log) = held_runtimes();
        let runner = probe_runner(&fixture.root);
        let before = runner.inputs_now();
        let drive = async {
            for _ in 0..200 {
                if std::fs::read_to_string(&log).is_ok_and(|s| !s.is_empty()) {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            *runner.assignments.lock().unwrap() = Arc::new(vec![
                json!({"bot": "mid-probe", "config": {"runtime": "claude"}}),
            ]);
            std::fs::write(&gate, "").unwrap();
        };
        let requested = readiness::requests();
        tokio::join!(runner.probe_now(), drive);
        assert!(
            runner.probed.lock().unwrap().inputs == before,
            "the rows carry the inputs the probe began with"
        );
        assert!(
            runner.inputs_now() != before,
            "and the inputs have moved on"
        );
        assert!(
            readiness::requests() > requested,
            "so one more probe is requested"
        );
    }

    #[tokio::test]
    async fn running_inbox_rewrite_blocks_graceful_exit_and_stops_claiming_new_jobs() {
        use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
        use tokio::net::TcpListener;

        struct RestoreEnv {
            path: String,
            idle: Option<String>,
            root: std::path::PathBuf,
        }
        impl Drop for RestoreEnv {
            fn drop(&mut self) {
                std::env::set_var("PATH", &self.path);
                match &self.idle {
                    Some(v) => std::env::set_var("TICO_IDLE_EXIT_SECS", v),
                    None => std::env::remove_var("TICO_IDLE_EXIT_SECS"),
                }
                let _ = std::fs::remove_dir_all(&self.root);
            }
        }

        let _path_guard = PATH_LOCK.lock().await;
        let _rewrite_guard = crate::pool_prompt::TEST_LOCK.lock().await;

        let root = std::env::temp_dir().join(format!(
            "tico-runner-rewrite-exit-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(root.join("projects")).unwrap();
        let bin = root.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let _restore = RestoreEnv {
            path: std::env::var("PATH").unwrap_or_default(),
            idle: std::env::var("TICO_IDLE_EXIT_SECS").ok(),
            root: root.clone(),
        };

        // Gate socket so the fake claude process pauses deterministically until released.
        let gate_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let gate_port = gate_listener.local_addr().unwrap().port();
        let fake_claude = bin.join(crate::harness_tools::executable_for("claude"));
        let script = format!(
            r#"#!/usr/bin/env python3
import json, os, socket, sys
_ = sys.stdin.read()
s = socket.create_connection(("127.0.0.1", {gate_port}), timeout=10)
info = json.dumps({{
    "cfg": os.environ["CLAUDE_CONFIG_DIR"],
    "home": os.environ["HOME"],
    "cwd": os.getcwd(),
}}) + "\n"
s.sendall(info.encode())
while s.recv(64):
    pass
s.close()
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": json.dumps({{"rewritten": True}}),
}}))
"#
        );
        std::fs::write(&fake_claude, script).unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&fake_claude, std::fs::Permissions::from_mode(0o755)).unwrap();
        std::env::set_var("PATH", format!("{}:{}", bin.display(), _restore.path));
        std::env::set_var("TICO_IDLE_EXIT_SECS", "10");
        let mut idle_exit = crate::sandbox::IdleExit::from_env();
        std::env::remove_var("TICO_IDLE_EXIT_SECS");
        let mut disabled_idle = crate::sandbox::IdleExit::from_env();

        // Async mock hub offering two rewrite jobs so we prove job-2 is never claimed once stopping.
        let hub_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let hub_port = hub_listener.local_addr().unwrap().port();
        let claims = Arc::new(AtomicUsize::new(0));
        let completed = Arc::new(Mutex::new(Vec::<Value>::new()));
        let claims_h = claims.clone();
        let completed_h = completed.clone();
        let hub_task = tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = hub_listener.accept().await else {
                    break;
                };
                let claims_h = claims_h.clone();
                let completed_h = completed_h.clone();
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 4096];
                    let mut header_end = None;
                    let mut content_len = 0usize;
                    while let Ok(n) = sock.read(&mut chunk).await {
                        if n == 0 {
                            break;
                        }
                        buf.extend_from_slice(&chunk[..n]);
                        if header_end.is_none() {
                            if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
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
                        serde_json::from_slice(&buf[end..end + content_len]).unwrap_or(json!({}));
                    let reply_body = match path {
                        "/api/v2/runner-pool-prompts/claim"
                        | "/api/v2/runner-inbox-rewrites/claim" => {
                            let n = claims_h.fetch_add(1, Ordering::SeqCst) + 1;
                            if n <= 2 {
                                json!({
                                    "job": {
                                        "id": format!("job-{n}"),
                                        "model": "claude-haiku-5-5",
                                        "system": "Rewrite.",
                                        "source": json!({"n": n}).to_string(),
                                        "subscription": {
                                            "id": format!("sub-{n}"),
                                            "runtime": "claude",
                                            "kind": "claude_token",
                                            "billing": "subscription",
                                            "env": "CLAUDE_CODE_OAUTH_TOKEN",
                                            "value": format!("synthetic-tok-{n}"),
                                        },
                                    }
                                })
                            } else {
                                json!({})
                            }
                        }
                        "/api/v2/runner-pool-prompts/complete"
                        | "/api/v2/runner-inbox-rewrites/complete" => {
                            completed_h.lock().unwrap().push(body);
                            json!({})
                        }
                        _ => json!({}),
                    };
                    let text = reply_body.to_string();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
                        text.len()
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                });
            }
        });

        let cfg_path = root.join("runner.json");
        std::fs::write(
            &cfg_path,
            json!({
                "url": format!("http://127.0.0.1:{hub_port}"),
                "token": "synthetic-runner-token",
                "runner_id": "r1",
                "projects_dir": root.join("projects"),
            })
            .to_string(),
        )
        .unwrap();
        let config = Config::load(&cfg_path).unwrap();
        let client = Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Arc::new(Runner::new(
            config,
            client,
            State::open(&root.join("state")).unwrap(),
        ));

        // Seed idle timer before rewrite begins so we prove a running rewrite resets it (Activity::Busy, not Settling).
        let t0 = Instant::now();
        assert_eq!(runner.activity(true, false, false), Activity::Idle);
        assert_eq!(
            runner.loop_exit(t0, true, true, false, &mut idle_exit),
            LoopExit::Continue
        );

        // A restart waits for a plan's sign-in refresh, whose single-use token may be spent already.
        let refreshing = runner.plan_refresh.lock().await;
        *runner.restart.lock().unwrap() = Some(t0);
        assert_eq!(
            runner.loop_exit(t0, true, true, false, &mut disabled_idle),
            LoopExit::Continue
        );
        *runner.restart.lock().unwrap() = None;
        drop(refreshing);

        assert!(crate::pool_prompt::trigger(&runner));
        let (gate_sock, _) = tokio::time::timeout(Duration::from_secs(5), gate_listener.accept())
            .await
            .unwrap()
            .unwrap();
        let mut reader = BufReader::new(gate_sock);
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(5), reader.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        let dirs: Value = serde_json::from_str(line.trim()).unwrap();
        let cfg_dir = std::path::PathBuf::from(dirs["cfg"].as_str().unwrap());
        let home_dir = std::path::PathBuf::from(dirs["home"].as_str().unwrap());
        let work_dir = std::path::PathBuf::from(dirs["cwd"].as_str().unwrap());
        assert!(cfg_dir.exists() && home_dir.exists() && work_dir.exists());
        assert!(crate::pool_prompt::busy());

        // 1. Idle exit: running rewrite counts as Busy (resets idle clock) and blocks idle sleep.
        let t1 = t0 + Duration::from_secs(15);
        assert_eq!(runner.activity(true, false, false), Activity::Busy);
        assert_eq!(
            runner.loop_exit(t1, true, true, false, &mut idle_exit),
            LoopExit::Continue
        );

        // 2. Graceful restart: waits while rewrite is running and refuses new rewrite triggers.
        *runner.restart.lock().unwrap() = Some(t1);
        assert_eq!(
            runner.loop_exit(t1, true, true, false, &mut disabled_idle),
            LoopExit::Continue
        );
        assert!(!crate::pool_prompt::trigger(&runner));
        *runner.restart.lock().unwrap() = None;

        // 3. Graceful shutdown: waits while rewrite is running, refuses new triggers, and preserves STOP_DRAIN_S deadline.
        runner.shut_down();
        let shutdown_at = runner.shutdown.lock().unwrap().unwrap();
        assert_eq!(
            runner.loop_exit(shutdown_at, true, true, false, &mut disabled_idle),
            LoopExit::Continue
        );
        assert!(!crate::pool_prompt::trigger(&runner));
        assert!(matches!(
            runner.loop_exit(
                shutdown_at + Duration::from_secs(STOP_DRAIN_S),
                true,
                true,
                false,
                &mut disabled_idle,
            ),
            LoopExit::Stop(_)
        ));

        // Release fake claude: job-1 must post its result, clean scratch, not claim job-2, wake the loop, and allow graceful exit.
        let _ =
            tokio::time::timeout(Duration::from_millis(50), runner.events.wake.notified()).await;
        let woke = runner.events.wake.notified();
        drop(reader);
        tokio::time::timeout(Duration::from_secs(5), crate::pool_prompt::wait_idle())
            .await
            .unwrap();
        tokio::time::timeout(Duration::from_secs(1), woke)
            .await
            .expect("finishing rewrite must wake the runner loop");
        assert!(!crate::pool_prompt::busy());
        assert_eq!(
            claims.load(Ordering::SeqCst),
            1,
            "must not claim job-2 while stopping"
        );
        assert_eq!(
            *completed.lock().unwrap(),
            vec![json!({"id": "job-1", "result": "{\"rewritten\": true}"})]
        );
        assert!(!cfg_dir.exists(), "ephemeral config dir must be cleaned");
        assert!(!home_dir.exists(), "ephemeral home dir must be cleaned");
        assert!(!work_dir.exists(), "ephemeral workdir must be cleaned");

        // Graceful shutdown, restart, and idle exit (after fresh idle window) now proceed cleanly.
        assert!(matches!(
            runner.loop_exit(shutdown_at, true, true, false, &mut disabled_idle),
            LoopExit::Stop(_)
        ));
        *runner.shutdown.lock().unwrap() = None;
        *runner.restart.lock().unwrap() = Some(t1);
        assert!(matches!(
            runner.loop_exit(t1, true, true, false, &mut disabled_idle),
            LoopExit::Stop(_)
        ));
        *runner.restart.lock().unwrap() = None;

        let t2 = t1 + Duration::from_secs(1);
        assert_eq!(
            runner.loop_exit(t2, true, true, false, &mut idle_exit),
            LoopExit::Continue,
            "idle timer must restart fresh after rewrite completed"
        );
        assert_eq!(
            runner.loop_exit(
                t2 + Duration::from_secs(10),
                true,
                true,
                false,
                &mut idle_exit,
            ),
            LoopExit::Sleep
        );

        hub_task.abort();
    }
}
