//! The session keeper (T3 Code's orchestration-v2 ProviderSessionManager): a harness session stays running after its
//! thread's turn ends, so the thread's next message goes into the same process and conversation. The hub still
//! claims, starts and completes every message; only the process is reused.
//!
//! A harness plugs in as a `Session` (hosts/antigravity.rs `Agent`, hosts/claude.rs `Live`, hosts/codex.rs `Kept`). The runner keeps one
//! `Keeper` (Runner::keeper) for all of them, one session per thread, under the start inputs it was started with
//! (`Inputs`: its command line, home or plan, environment, folder and MCP servers, `crate::warm::PER_ATTEMPT` aside). A
//! host `take`s its thread's session for a turn, which comes back only when the turn would start it the same way and
//! it still runs, and `put`s it back when the turn ends well, with whatever its workspace needs while it is kept
//! (`held`: a person's own chat's copy of the checkout, crate::sessions::PersonalCopy). Between turns it holds no token
//! (`Session::lend`, blank; one that cannot be blanked is not kept) and no turn reads what it says (`Session::park`).
//!
//! A kept session is released (stopped, and whatever it held removed with it) after `IDLE` unused, unless it reports
//! background work still running (`Session::background`): then it is pinned and rechecked each `IDLE`, up to
//! `MAX_PIN` in all. It also goes when more than `limit` are kept (the oldest first), when its output ends, when its
//! thread's next turn starts it differently (the inputs that changed are logged by name), and when the runner stops.
//! The runner prunes every `PRUNE_EVERY`, and a turn never takes one past its time. A released conversation comes back
//! by the harness's native resume on the thread's next message.
//!
//! A person's Stop after the turn, and the close of its task, end one that background work holds: the heartbeat names
//! each such session by the last turn it ran (`Keeper::working`) and the answer the ones to end (`Keeper::end_ran`,
//! backend/kept_sessions.py). Named by the turn, so a later turn's session is never stopped for an earlier one's.

use std::any::Any;
use std::collections::{BTreeMap, HashMap};
use std::future::Future;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tokio::sync::oneshot;

/// How long a kept session may sit unused (T3's DEFAULT_IDLE_TIMEOUT_MS, for harnesses with a native resume).
pub const IDLE: Duration = Duration::from_secs(2 * 60);
/// How long background work may keep an unused session past `IDLE` (T3's DEFAULT_MAX_IDLE_PIN_MS).
pub const MAX_PIN: Duration = Duration::from_secs(4 * 60 * 60);
/// How long a stopped turn's harness gets to end it before it is stopped itself (T3's PROVIDER_INTERRUPT_TIMEOUT_MS),
/// and how long a kept session gets to come back or stop before it is dropped (its process group killed).
pub const INTERRUPT_WAIT: Duration = Duration::from_secs(if cfg!(test) { 2 } else { 15 });
/// How often the runner releases what is past its time (Runner::run).
pub const PRUNE_EVERY: Duration = Duration::from_secs(15);

/// Whether a kept session's background work still runs (`Session::background`).
pub type Probe = Arc<dyn Fn() -> bool + Send + Sync>;
/// A session while it is kept: it ends, giving the session back, once wanted or once its output has ended.
pub type Parked = Pin<Box<dyn Future<Output = Box<dyn Session>> + Send>>;
/// A session being stopped.
pub type Stopping<'a> = Pin<Box<dyn Future<Output = ()> + Send + 'a>>;
/// What a kept session's workspace needs while it is kept, dropped once it has gone.
pub type Held = Box<dyn Any + Send>;
/// SIGKILL a session's process group now; done once it has exited.
pub type Kill = Arc<dyn Fn() -> Stopping<'static> + Send + Sync>;

/// How long a killed process group has to exit before what it held goes regardless.
const KILL_WAIT: Duration = Duration::from_secs(5);

/// A harness's running session, as the keeper holds it between turns. Dropped, it kills its process group.
pub trait Session: Any + Send {
    /// Whether it can take another turn: its process runs and its output is open.
    fn alive(&self) -> bool;
    /// The hub token for the turn it runs, or "" while kept (crate::warm::write_token_for on its token file): false when
    /// it could not be written.
    fn lend(&self, token: &str) -> bool;
    /// Its background work (T3's hasPendingBackgroundWork), if it can have any: while that runs, it stays past `IDLE`.
    fn background(&self) -> Option<Probe> {
        None
    }
    /// Held between turns: no turn's events, what it asks answered or refused, until `wanted` fires or its output
    /// ends; then it is given back.
    fn park(self: Box<Self>, wanted: oneshot::Receiver<()>) -> Parked;
    /// Stop it: its input closed, it and its process group reaped. What it held goes when it is dropped.
    fn stop(&self) -> Stopping<'_>;
    /// How to kill it outright once a stop is out of time (taken before it is parked, so it reaches a stuck one).
    fn kill(&self) -> Kill;
    /// Itself, for `take` to give the host its own type back.
    fn into_any(self: Box<Self>) -> Box<dyn Any + Send>;
}

/// What a session was started with, each input by name, as a digest of its value: a session is reused only for the same
/// inputs, and the names of those that changed say why one was not.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Inputs(BTreeMap<String, String>);

impl Inputs {
    pub fn add(&mut self, name: &str, value: &str) {
        let digest = ring::digest::digest(&ring::digest::SHA256, value.as_bytes());
        let hex: String = digest.as_ref().iter().map(|b| format!("{b:02x}")).collect();
        self.0.insert(name.to_string(), hex);
    }

    /// Every variable of `env` but `crate::warm::PER_ATTEMPT` and `skip`, each as `env:<name>`.
    pub fn env(&mut self, env: &crate::env::Env, skip: &[&str]) {
        for (k, v) in env {
            if !crate::warm::PER_ATTEMPT.contains(&k.as_str()) && !skip.contains(&k.as_str()) {
                self.add(&format!("env:{k}"), v);
            }
        }
    }

    /// The names of the inputs that differ from `other`'s.
    pub fn changed(&self, other: &Inputs) -> Vec<String> {
        let mut names: Vec<String> = self
            .0
            .iter()
            .filter(|(k, v)| other.0.get(*k) != Some(*v))
            .map(|(k, _)| k.clone())
            .collect();
        names.extend(other.0.keys().filter(|k| !self.0.contains_key(*k)).cloned());
        names
    }
}

/// One kept session.
struct Kept {
    id: u64,
    /// The last turn it ran (`Keeper::ran`).
    attempt: Option<String>,
    thread: String,
    key: Inputs,
    used: Instant,
    /// Since when background work has kept it past `IDLE`.
    pinned: Option<Instant>,
    background: Option<Probe>,
    wanted: oneshot::Sender<()>,
    task: tokio::task::JoinHandle<Box<dyn Session>>,
    kill: Kill,
    held: Option<Held>,
}

impl Kept {
    /// The session, back from `park` by `by`, and what it holds, still held; one not back by then is killed (its
    /// process group) and its task aborted.
    async fn back(self, by: tokio::time::Instant) -> (Option<Box<dyn Session>>, Option<Held>) {
        let _ = self.wanted.send(());
        let mut task = self.task;
        match tokio::time::timeout_at(by, &mut task).await {
            Ok(session) => (session.ok(), self.held),
            Err(_) => {
                killed(&self.kill).await;
                task.abort();
                let _ = task.await;
                (None, self.held)
            }
        }
    }

    /// Stopped within INTERRUPT_WAIT in all, else killed; what it held goes only after.
    async fn end(self) {
        let by = tokio::time::Instant::now() + INTERRUPT_WAIT;
        let kill = self.kill.clone();
        let (session, held) = self.back(by).await;
        if let Some(session) = session {
            stopped(session.stop(), &kill, by).await;
        }
        drop(held);
    }
}

/// A session's `stop` done by `by`, else its process group killed.
async fn stopped(stop: Stopping<'_>, kill: &Kill, by: tokio::time::Instant) {
    if tokio::time::timeout_at(by, stop).await.is_err() {
        killed(kill).await;
    }
}

async fn killed(kill: &Kill) {
    let _ = tokio::time::timeout(KILL_WAIT, kill()).await;
}

/// Stop `sessions` together, each counted ending for its thread until its own stop has ended.
async fn end_all(sessions: Vec<(Kept, Ending)>) {
    let mut ending = tokio::task::JoinSet::new();
    for (k, counted) in sessions {
        ending.spawn(async move {
            k.end().await;
            drop(counted);
        });
    }
    while ending.join_next().await.is_some() {}
}

/// The kept sessions, and per thread how many of its sessions are still being stopped. One lock for both: `settled`
/// checks the count and takes the session out in one critical section.
#[derive(Default)]
struct State {
    kept: HashMap<String, Kept>,
    ending: HashMap<String, usize>,
}

fn lock(state: &Mutex<State>) -> std::sync::MutexGuard<'_, State> {
    state.lock().unwrap_or_else(|p| p.into_inner())
}

/// One session's stop, counted in `State::ending` for its thread until it drops (also when its stop is cancelled).
struct Ending {
    thread: String,
    state: Arc<Mutex<State>>,
    ended: Arc<tokio::sync::Notify>,
}

impl Drop for Ending {
    fn drop(&mut self) {
        {
            let mut state = lock(&self.state);
            if let Some(n) = state.ending.get_mut(&self.thread) {
                *n -= 1;
                if *n == 0 {
                    state.ending.remove(&self.thread);
                }
            }
        }
        self.ended.notify_waiters();
    }
}

/// The sessions kept between their threads' turns (module doc).
pub struct Keeper {
    /// Where each kept session's token folder goes (`folder`).
    dir: PathBuf,
    limit: usize,
    idle: Duration,
    max_pin: Duration,
    state: Arc<Mutex<State>>,
    /// Woken as each counted stop ends (`Ending`).
    ended: Arc<tokio::sync::Notify>,
    /// Stops `put` set off, joined when the runner stops (`prune` with `close`).
    stopping: Mutex<Vec<tokio::task::JoinHandle<()>>>,
    next_id: std::sync::atomic::AtomicU64,
}

impl Keeper {
    pub fn new(dir: PathBuf, limit: usize) -> Keeper {
        Keeper::with_times(dir, limit, IDLE, MAX_PIN)
    }

    pub fn with_times(dir: PathBuf, limit: usize, idle: Duration, max_pin: Duration) -> Keeper {
        Keeper {
            dir,
            limit,
            idle,
            max_pin,
            state: Arc::default(),
            ended: Arc::default(),
            stopping: Mutex::new(Vec::new()),
            next_id: std::sync::atomic::AtomicU64::new(1),
        }
    }

    /// A new token folder for a session that may be kept (crate::warm::folder).
    pub fn folder(&self) -> Result<PathBuf, String> {
        crate::warm::folder(&self.dir)
    }

    /// The session kept for `thread`, lent `token`, when it was started with `key`, is within its time and still runs;
    /// any other is stopped and None comes back.
    pub async fn take<S: Session>(&self, thread: &str, key: &Inputs, token: &str) -> Option<S> {
        let (mut kept, _ending) = self.settled(thread).await?;
        let changed = kept.key.changed(key);
        let due = self.due(&mut kept, Instant::now());
        let by = tokio::time::Instant::now() + INTERRUPT_WAIT;
        let kill = kept.kill.clone();
        // What it held goes once it is stopped, or once the turn taking it holds its own.
        let (session, _held) = kept.back(by).await;
        let session = session?;
        if !changed.is_empty() {
            // Names only: the values may be secrets.
            crate::util::log(&format!(
                "Tico runner: a kept session starts cold, its start changed: {}",
                changed.join(", ")
            ));
        }
        if !changed.is_empty() || due || !session.alive() {
            stopped(session.stop(), &kill, by).await;
            return None;
        }
        // A thread's key names its harness's own command line, so another harness's session never has it.
        let session = session.into_any().downcast::<S>().ok()?;
        if !session.lend(token) {
            stopped(session.stop(), &kill, by).await;
            return None;
        }
        Some(*session)
    }

    /// Keep `session`, started with `key`, for `thread`'s next turn, with `held` until it goes: its token blanked,
    /// parked until then. One already kept for the thread is stopped; one whose token cannot be blanked is not kept.
    pub async fn put<S: Session>(&self, thread: &str, key: Inputs, session: S, held: Option<Held>) {
        let _ = self.put_tracked(thread, key, session, held).await;
    }

    /// Like `put`, returning the kept entry's unique id when parked (or `None` if `lend("")` failed and it was stopped).
    pub async fn put_tracked<S: Session>(
        &self,
        thread: &str,
        key: Inputs,
        session: S,
        held: Option<Held>,
    ) -> Option<u64> {
        let kill = session.kill();
        if !session.lend("") {
            stopped(
                session.stop(),
                &kill,
                tokio::time::Instant::now() + INTERRUPT_WAIT,
            )
            .await;
            return None;
        }
        let id = self
            .next_id
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let background = session.background();
        let (wanted, parked) = oneshot::channel();
        let task = tokio::spawn(Box::new(session).park(parked));
        let kept = Kept {
            id,
            attempt: None,
            thread: thread.to_string(),
            key,
            used: Instant::now(),
            pinned: None,
            background,
            wanted,
            task,
            kill,
            held,
        };
        // Stopped off the turn's path: the turn that gave this one back does not wait on others' stops.
        self.end_later(self.take_out(Instant::now(), false, Some(kept)));
        Some(id)
    }

    /// `prune` without waiting: the runner's periodic one (Runner::keeper_loop). Its stops are joined at shutdown.
    pub fn prune_later(&self) {
        self.end_later(self.take_out(Instant::now(), false, None));
    }

    /// Attempt `attempt` was the last turn of the session kept for `thread`. Whether what it left still runs.
    pub fn ran(&self, thread: &str, attempt: &str) -> bool {
        let background = {
            let mut state = lock(&self.state);
            let Some(k) = state.kept.get_mut(thread) else {
                return false;
            };
            k.attempt = Some(attempt.to_string());
            k.background.clone()
        };
        background.is_some_and(|busy| busy())
    }

    /// The last turn of each kept session whose background work still runs, sorted. The probes run outside the lock:
    /// each takes its host's own.
    pub fn working(&self) -> Vec<String> {
        let probes: Vec<(String, Probe)> = lock(&self.state)
            .kept
            .values()
            .filter_map(|k| Some((k.attempt.clone()?, k.background.clone()?)))
            .collect();
        let mut out: Vec<String> = probes
            .into_iter()
            .filter(|(_, busy)| busy())
            .map(|(attempt, _)| attempt)
            .collect();
        out.sort();
        out
    }

    /// Stop the sessions whose last turn is one of `attempts`, in the background (`prune_later`). How many.
    pub fn end_ran(&self, attempts: &[String]) -> usize {
        let ending: Vec<(Kept, Ending)> = {
            let mut state = lock(&self.state);
            let threads: Vec<String> = state
                .kept
                .iter()
                .filter(|(_, k)| k.attempt.as_ref().is_some_and(|a| attempts.contains(a)))
                .map(|(thread, _)| thread.clone())
                .collect();
            let out = threads
                .iter()
                .filter_map(|t| state.kept.remove(t))
                .collect();
            self.counted(&mut state, out)
        };
        let n = ending.len();
        self.end_later(ending);
        n
    }

    /// Stop the longest-idle session whose background work, if any, has ended, in the background (`prune_later`):
    /// memory is short and a turn waits for it. False when there is none.
    pub fn end_oldest(&self) -> bool {
        let ending = {
            let mut state = lock(&self.state);
            let oldest = state
                .kept
                .iter()
                .filter(|(_, k)| !k.background.as_ref().is_some_and(|busy| busy()))
                .min_by_key(|(_, k)| k.used)
                .map(|(thread, _)| thread.clone());
            let out = oldest.and_then(|t| state.kept.remove(&t));
            self.counted(&mut state, out.into_iter().collect())
        };
        let any = !ending.is_empty();
        self.end_later(ending);
        any
    }

    /// Emergency eviction for sustained critical memory pressure (`>= 92%` RAM): stop ALL kept sessions,
    /// including ones pinned by background work, in the background (`end_later`). Returns how many were evicted.
    pub fn end_all_for_memory(&self) -> usize {
        let ending = {
            let mut state = lock(&self.state);
            let out: Vec<Kept> = state.kept.drain().map(|(_, k)| k).collect();
            self.counted(&mut state, out)
        };
        let n = ending.len();
        self.end_later(ending);
        n
    }

    /// The sessions to stop as of `now` (`overdue`), after `put` is kept in place of the one it replaces, taken out of
    /// `kept` and counted ending for their threads in the same critical section (`settled`).
    fn take_out(&self, now: Instant, close: bool, put: Option<Kept>) -> Vec<(Kept, Ending)> {
        let mut state = lock(&self.state);
        let mut out = vec![];
        if let Some(k) = put {
            out.extend(state.kept.insert(k.thread.clone(), k));
        }
        out.extend(self.overdue(&mut state.kept, now, close));
        self.counted(&mut state, out)
    }

    /// `out`, just taken out of `state.kept`, each counted ending for its thread.
    fn counted(&self, state: &mut State, out: Vec<Kept>) -> Vec<(Kept, Ending)> {
        out.into_iter()
            .map(|k| {
                *state.ending.entry(k.thread.clone()).or_default() += 1;
                let counted = Ending {
                    thread: k.thread.clone(),
                    state: self.state.clone(),
                    ended: self.ended.clone(),
                };
                (k, counted)
            })
            .collect()
    }

    /// Stop `ending` in the background, tracked for `prune` with `close` to join.
    fn end_later(&self, ending: Vec<(Kept, Ending)>) {
        if !ending.is_empty() {
            let mut stopping = self.stopping.lock().unwrap_or_else(|p| p.into_inner());
            stopping.retain(|stop| !stop.is_finished());
            stopping.push(tokio::spawn(end_all(ending)));
        }
    }

    /// The session kept for `thread`, taken out once none of the thread's stops is still running: a new session for it
    /// never runs beside an old one. The count is checked, the session taken out and an `Ending` registered under one
    /// lock, so the caller's own stop of it (`release`, or `take` turning one down) holds back every other
    /// `take`/`release` of the thread until it has ended.
    async fn settled(&self, thread: &str) -> Option<(Kept, Ending)> {
        self.settled_if(thread, None).await
    }

    /// `settled`, taking the kept session out only while it is entry `id` (when given): a newer one stays kept.
    async fn settled_if(&self, thread: &str, id: Option<u64>) -> Option<(Kept, Ending)> {
        loop {
            let mut ended = std::pin::pin!(self.ended.notified());
            // Registered before the check: a stop ending between the check and the wait still wakes it.
            ended.as_mut().enable();
            {
                let mut state = lock(&self.state);
                if !state.ending.contains_key(thread) {
                    if id.is_some_and(|id| state.kept.get(thread).is_none_or(|k| k.id != id)) {
                        return None;
                    }
                    let kept = state.kept.remove(thread)?;
                    *state.ending.entry(thread.to_string()).or_default() += 1;
                    let ending = Ending {
                        thread: thread.to_string(),
                        state: self.state.clone(),
                        ended: self.ended.clone(),
                    };
                    return Some((kept, ending));
                }
            }
            ended.await;
        }
    }

    /// Stop the session kept for `thread`, if any, once any stop set off for it has ended.
    pub async fn release(&self, thread: &str) {
        if let Some((kept, _ending)) = self.settled(thread).await {
            kept.end().await;
        }
    }

    /// Stop the session kept for `thread` only while it is still entry `id` (`put_tracked`): an attempt that lost its
    /// lease never stops a newer session parked for the thread since. Whether it stopped one.
    pub async fn release_if(&self, thread: &str, id: u64) -> bool {
        let Some((kept, _ending)) = self.settled_if(thread, Some(id)).await else {
            return false;
        };
        kept.end().await;
        true
    }

    /// Whether `k` is past its time as of `now`: unused for `idle`, unless pinned by background work (then checked
    /// again after another idle period, up to `max_pin`).
    fn due(&self, k: &mut Kept, now: Instant) -> bool {
        if now.saturating_duration_since(k.used) < self.idle {
            return false;
        }
        if k.background.as_ref().is_some_and(|busy| busy())
            && now.saturating_duration_since(*k.pinned.get_or_insert(now)) < self.max_pin
        {
            k.used = now;
            return false;
        }
        true
    }

    /// Stop the sessions past their time (module doc), gone, or over the limit (oldest first); every one with `close`,
    /// which also waits for the stops `put` set off. They are stopped together, and all have gone when it returns.
    pub async fn prune(&self, close: bool) {
        self.prune_at(Instant::now(), close).await
    }

    /// `prune` as of `now`.
    pub async fn prune_at(&self, now: Instant, close: bool) {
        end_all(self.take_out(now, close, None)).await;
        if close {
            let stops =
                std::mem::take(&mut *self.stopping.lock().unwrap_or_else(|p| p.into_inner()));
            for stop in stops {
                let _ = stop.await;
            }
        }
    }

    /// Those `prune` stops, taken out: the gone and past their time first, then the oldest while over the limit.
    fn overdue(&self, kept: &mut HashMap<String, Kept>, now: Instant, close: bool) -> Vec<Kept> {
        let mut order: Vec<(String, Instant)> =
            kept.iter().map(|(t, k)| (t.clone(), k.used)).collect();
        order.sort_by_key(|(_, used)| *used);
        let mut out = vec![];
        order.retain(|(thread, _)| {
            let k = kept.get_mut(thread).expect("listed");
            let ends = close || k.task.is_finished() || self.due(k, now);
            if ends {
                out.extend(kept.remove(thread));
            }
            !ends
        });
        for (thread, _) in order {
            if kept.len() <= self.limit {
                break;
            }
            out.extend(kept.remove(&thread));
        }
        out
    }

    /// How many sessions are kept.
    #[cfg(test)]
    pub fn count(&self) -> usize {
        lock(&self.state).kept.len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

    /// A session that records what the keeper does to it.
    #[derive(Default)]
    struct Fake {
        token: Arc<Mutex<String>>,
        stops: Arc<AtomicUsize>,
        busy: Arc<AtomicBool>,
        dead: bool,
        /// Its token file cannot be written.
        stuck_token: bool,
        /// Parked, it never comes back (a write agy stopped reading).
        stuck: bool,
        /// Its stop never ends.
        stuck_stop: bool,
        /// How long its stop takes, and that it has ended.
        stop_for: Duration,
        /// Told when its stop begins, and the stop then waits for `stop_hold`.
        stop_entered: Option<Arc<tokio::sync::Notify>>,
        stop_hold: Option<Arc<tokio::sync::Notify>>,
        stopped: Arc<AtomicBool>,
        killed: Arc<AtomicUsize>,
        dropped: Arc<AtomicBool>,
    }

    impl Drop for Fake {
        fn drop(&mut self) {
            self.dropped.store(true, Ordering::SeqCst);
        }
    }

    impl Session for Fake {
        fn alive(&self) -> bool {
            !self.dead
        }
        fn lend(&self, token: &str) -> bool {
            *self.token.lock().unwrap() = token.into();
            !self.stuck_token
        }
        fn background(&self) -> Option<Probe> {
            let busy = self.busy.clone();
            Some(Arc::new(move || busy.load(Ordering::SeqCst)))
        }
        fn park(self: Box<Self>, wanted: oneshot::Receiver<()>) -> Parked {
            Box::pin(async move {
                if self.stuck {
                    std::future::pending::<()>().await;
                }
                let _ = wanted.await;
                self as Box<dyn Session>
            })
        }
        fn stop(&self) -> Stopping<'_> {
            Box::pin(async move {
                self.stops.fetch_add(1, Ordering::SeqCst);
                if self.stuck_stop {
                    std::future::pending::<()>().await;
                }
                if let Some(entered) = &self.stop_entered {
                    entered.notify_one();
                }
                if let Some(hold) = &self.stop_hold {
                    hold.notified().await;
                }
                tokio::time::sleep(self.stop_for).await;
                self.stopped.store(true, Ordering::SeqCst);
            })
        }
        fn kill(&self) -> Kill {
            let killed = self.killed.clone();
            Arc::new(move || {
                killed.fetch_add(1, Ordering::SeqCst);
                Box::pin(async {})
            })
        }
        fn into_any(self: Box<Self>) -> Box<dyn Any + Send> {
            self
        }
    }

    /// Until `done` (a stop `put` set off in the background), at most a few seconds.
    async fn settled(done: impl Fn() -> bool) -> bool {
        for _ in 0..200 {
            if done() {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        done()
    }

    fn keeper() -> Keeper {
        Keeper::new(std::env::temp_dir().join("tico-keeper-unused"), 4)
    }

    fn key(model: &str) -> Inputs {
        let mut k = Inputs::default();
        k.add("argv", "agy acp");
        k.add("env:MODEL", model);
        k
    }

    #[tokio::test]
    async fn a_kept_session_holds_no_token_and_comes_back_only_for_the_same_start() {
        let k = keeper();
        let f = Fake::default();
        let (token, stops) = (f.token.clone(), f.stops.clone());
        k.put("thread-1", key("a"), f, None).await;
        assert_eq!(*token.lock().unwrap(), "", "blank while kept");
        let back: Fake = k.take("thread-1", &key("a"), "turn-token-2").await.unwrap();
        assert_eq!(*token.lock().unwrap(), "turn-token-2");
        assert_eq!(stops.load(Ordering::SeqCst), 0);
        // A changed start input: the kept one is stopped and the host starts a new one; the change is named.
        assert_eq!(key("a").changed(&key("b")), vec!["env:MODEL"]);
        let mut more = key("a");
        more.add("env:EXTRA", "1");
        assert_eq!(key("a").changed(&more), vec!["env:EXTRA"]);
        k.put("thread-1", key("a"), back, None).await;
        assert!(k.take::<Fake>("thread-1", &key("b"), "t").await.is_none());
        assert_eq!((stops.load(Ordering::SeqCst), k.count()), (1, 0));
        // So is a dead one.
        let mut f = Fake::default();
        f.dead = true;
        let stops = f.stops.clone();
        k.put("thread-2", key("a"), f, None).await;
        assert!(k.take::<Fake>("thread-2", &key("a"), "t").await.is_none());
        assert_eq!(stops.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn only_the_session_an_ended_turn_left_working_is_named_and_ended() {
        let k = keeper();
        let (one, two, quiet) = (Fake::default(), Fake::default(), Fake::default());
        one.busy.store(true, Ordering::SeqCst);
        two.busy.store(true, Ordering::SeqCst);
        let (stopped, other) = (one.stopped.clone(), two.stopped.clone());
        k.put("t1", key("a"), one, None).await;
        k.put("t2", key("a"), two, None).await;
        k.put("t3", key("a"), quiet, None).await;
        assert!(k.working().is_empty(), "no turn named yet");
        assert!(k.ran("t2", "a2") && k.ran("t1", "a1"));
        assert!(!k.ran("t3", "a3") && !k.ran("gone", "a4"));
        assert_eq!(k.working(), ["a1", "a2"]);
        // A later turn took the thread's session back: an end asked of the earlier one no longer reaches it.
        let back: Fake = k.take("t2", &key("a"), "t").await.unwrap();
        k.put("t2", key("a"), back, None).await;
        assert!(k.ran("t2", "a5"));
        assert_eq!(k.end_ran(&["a1".into(), "a2".into()]), 1);
        assert_eq!(k.working(), ["a5"]);
        // The thread's next turn waits for that stop, as for any other.
        assert!(k.take::<Fake>("t1", &key("a"), "t").await.is_none());
        assert!(stopped.load(Ordering::SeqCst) && !other.load(Ordering::SeqCst));
        k.prune(true).await;
    }

    #[tokio::test]
    async fn a_thread_taken_after_two_replacements_waits_for_both_stops() {
        let k = keeper();
        let (slow, fast) = (
            Arc::new(AtomicBool::new(false)),
            Arc::new(AtomicBool::new(false)),
        );
        let mut first = Fake::default();
        first.stop_for = Duration::from_millis(800);
        first.stopped = slow.clone();
        let mut second = Fake::default();
        second.stop_for = Duration::from_millis(100);
        second.stopped = fast.clone();
        k.put("t", key("opus"), first, None).await;
        // Each replaced one is stopped in the background; the first's stop outlasts the second's.
        k.put("t", key("opus"), second, None).await;
        k.put("t", key("opus"), Fake::default(), None).await;
        let back: Option<Fake> = k.take("t", &key("opus"), "tok").await;
        assert!(back.is_some());
        assert!(fast.load(Ordering::SeqCst));
        assert!(slow.load(Ordering::SeqCst));
        k.prune(true).await;
    }

    #[tokio::test]
    async fn a_thread_waits_only_for_its_own_stops_from_a_prune_that_stops_others_too() {
        let k = Keeper::with_times(
            std::env::temp_dir().join("tico-keeper-unused"),
            4,
            Duration::from_millis(50),
            MAX_PIN,
        );
        let (a_stopped, b_stopped) = (
            Arc::new(AtomicBool::new(false)),
            Arc::new(AtomicBool::new(false)),
        );
        let mut a = Fake::default();
        a.stop_for = Duration::from_millis(100);
        a.stopped = a_stopped.clone();
        let mut b = Fake::default();
        // Under INTERRUPT_WAIT (2 s in tests), so it ends by its own stop.
        b.stop_for = Duration::from_millis(1500);
        b.stopped = b_stopped.clone();
        k.put("a", key("opus"), a, None).await;
        k.put("b", key("opus"), b, None).await;
        tokio::time::sleep(Duration::from_millis(100)).await;
        // Both past their time: one prune stops them in the background together.
        k.prune_later();
        let started = Instant::now();
        assert!(k.take::<Fake>("a", &key("opus"), "tok").await.is_none());
        assert!(a_stopped.load(Ordering::SeqCst));
        assert!(!b_stopped.load(Ordering::SeqCst));
        assert!(started.elapsed() < Duration::from_secs(1));
        k.prune(true).await;
        assert!(b_stopped.load(Ordering::SeqCst));
    }

    #[tokio::test]
    async fn a_stop_set_off_while_a_take_waits_is_waited_for_too() {
        let k = keeper();
        let (first_stopped, second_stopped) = (
            Arc::new(AtomicBool::new(false)),
            Arc::new(AtomicBool::new(false)),
        );
        let mut first = Fake::default();
        first.stop_for = Duration::from_millis(300);
        first.stopped = first_stopped.clone();
        let mut second = Fake::default();
        second.stop_for = Duration::from_millis(800);
        second.stopped = second_stopped.clone();
        k.put("t", key("opus"), first, None).await;
        k.put("t", key("opus"), second, None).await;
        // The take waits on the first's stop; meanwhile the second is replaced, and its stop outlasts the first's.
        let opus = key("opus");
        let (back, ()) = tokio::join!(k.take::<Fake>("t", &opus, "tok"), async {
            tokio::time::sleep(Duration::from_millis(100)).await;
            k.put("t", key("opus"), Fake::default(), None).await;
        });
        assert!(back.is_some());
        assert!(first_stopped.load(Ordering::SeqCst));
        assert!(second_stopped.load(Ordering::SeqCst));
        k.prune(true).await;
    }

    #[tokio::test]
    async fn a_thread_taken_while_its_session_is_stopped_off_its_path_waits_until_it_has_gone() {
        let k = Keeper::with_times(
            std::env::temp_dir().join("tico-keeper-unused"),
            4,
            Duration::ZERO,
            MAX_PIN,
        );
        let stopped = Arc::new(AtomicBool::new(false));
        let mut fake = Fake::default();
        fake.stop_for = Duration::from_millis(500);
        fake.stopped = stopped.clone();
        // Past its time as soon as it is kept: stopped in the background.
        k.put("t", key("opus"), fake, None).await;
        k.prune_later();
        assert!(k.take::<Fake>("t", &key("opus"), "tok").await.is_none());
        assert!(stopped.load(Ordering::SeqCst));
        k.prune(true).await;
    }

    #[tokio::test]
    async fn a_session_whose_token_cannot_be_blanked_is_not_kept() {
        let k = keeper();
        let mut f = Fake::default();
        f.stuck_token = true;
        let (stops, dropped) = (f.stops.clone(), f.dropped.clone());
        k.put("thread-1", key("a"), f, None).await;
        assert_eq!(k.count(), 0);
        assert!(stops.load(Ordering::SeqCst) == 1 && dropped.load(Ordering::SeqCst));
    }

    #[tokio::test]
    async fn an_unused_session_goes_after_two_minutes_and_is_never_taken_after() {
        let k = keeper();
        let f = Fake::default();
        let stops = f.stops.clone();
        let start = Instant::now();
        k.put("thread-1", key("a"), f, None).await;
        k.prune_at(start + IDLE - Duration::from_secs(1), false)
            .await;
        assert_eq!((k.count(), stops.load(Ordering::SeqCst)), (1, 0));
        k.prune_at(start + IDLE + Duration::from_secs(1), false)
            .await;
        assert_eq!((k.count(), stops.load(Ordering::SeqCst)), (0, 1));
        assert_eq!(IDLE, Duration::from_secs(120));
        // Past its time but not yet pruned: a turn does not take it.
        let k = Keeper::with_times(
            std::env::temp_dir().join("tico-keeper-unused"),
            4,
            Duration::ZERO,
            MAX_PIN,
        );
        let f = Fake::default();
        let stops = f.stops.clone();
        let (wanted, parked) = oneshot::channel();
        lock(&k.state).kept.insert(
            "thread-1".into(),
            Kept {
                attempt: None,
                id: 99,
                thread: "thread-1".into(),
                key: key("a"),
                used: Instant::now(),
                pinned: None,
                background: None,
                wanted,
                kill: f.kill(),
                task: tokio::spawn(Box::new(f).park(parked)),
                held: None,
            },
        );
        assert!(k.take::<Fake>("thread-1", &key("a"), "t").await.is_none());
        assert_eq!(stops.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn what_a_session_holds_goes_once_it_is_released_and_a_stuck_one_is_dropped() {
        let k = keeper();
        let held = Arc::new(AtomicBool::new(false));
        struct Flag(Arc<AtomicBool>);
        impl Drop for Flag {
            fn drop(&mut self) {
                self.0.store(true, Ordering::SeqCst);
            }
        }
        k.put(
            "thread-1",
            key("a"),
            Fake::default(),
            Some(Box::new(Flag(held.clone()))),
        )
        .await;
        assert!(!held.load(Ordering::SeqCst), "kept with its session");
        k.release("thread-1").await;
        assert!(held.load(Ordering::SeqCst));
        // A session that never comes back from park is killed (its process group) and dropped after INTERRUPT_WAIT.
        let mut f = Fake::default();
        f.stuck = true;
        let (dropped, killed) = (f.dropped.clone(), f.killed.clone());
        k.put("thread-2", key("a"), f, None).await;
        k.release("thread-2").await;
        assert!(dropped.load(Ordering::SeqCst) && killed.load(Ordering::SeqCst) == 1);
        // One whose stop does not end in time is killed, and what it held goes only after.
        struct After(Arc<AtomicUsize>, Arc<AtomicBool>);
        impl Drop for After {
            fn drop(&mut self) {
                self.1
                    .store(self.0.load(Ordering::SeqCst) == 1, Ordering::SeqCst);
            }
        }
        let mut f = Fake::default();
        f.stuck_stop = true;
        let after = Arc::new(AtomicBool::new(false));
        let held = After(f.killed.clone(), after.clone());
        k.put("thread-3", key("a"), f, Some(Box::new(held))).await;
        k.release("thread-3").await;
        assert!(after.load(Ordering::SeqCst), "held until it was killed");
    }

    #[tokio::test]
    async fn background_work_pins_a_session_until_it_ends_or_four_hours_pass() {
        let k = keeper();
        let f = Fake::default();
        let (stops, busy) = (f.stops.clone(), f.busy.clone());
        let start = Instant::now();
        busy.store(true, Ordering::SeqCst);
        k.put("thread-1", key("a"), f, None).await;
        // Rechecked each idle period while the work runs.
        for n in 1..=3 {
            k.prune_at(start + (IDLE + Duration::from_secs(1)) * n, false)
                .await;
            assert_eq!(k.count(), 1, "pinned at check {n}");
        }
        busy.store(false, Ordering::SeqCst);
        k.prune_at(
            start + (IDLE + Duration::from_secs(1)) * 3 + IDLE / 2,
            false,
        )
        .await;
        assert_eq!(k.count(), 1, "not idle long enough since the last check");
        k.prune_at(start + (IDLE + Duration::from_secs(1)) * 5, false)
            .await;
        assert_eq!((k.count(), stops.load(Ordering::SeqCst)), (0, 1));
        // Work that never ends is cut off after MAX_PIN.
        let f = Fake::default();
        let (stops, busy) = (f.stops.clone(), f.busy.clone());
        busy.store(true, Ordering::SeqCst);
        let start = Instant::now();
        k.put("thread-2", key("a"), f, None).await;
        let mut at = start;
        while at < start + MAX_PIN {
            at += IDLE + Duration::from_secs(1);
            k.prune_at(at, false).await;
            if at.duration_since(start) < MAX_PIN {
                assert_eq!(k.count(), 1);
            }
        }
        at += IDLE + Duration::from_secs(1);
        k.prune_at(at, false).await;
        assert_eq!((k.count(), stops.load(Ordering::SeqCst)), (0, 1));
    }

    #[tokio::test]
    async fn the_oldest_goes_past_the_limit_and_every_one_when_the_runner_stops() {
        let k = Keeper::new(std::env::temp_dir().join("tico-keeper-unused"), 1);
        let (a, b) = (Fake::default(), Fake::default());
        let (a_stops, b_stops) = (a.stops.clone(), b.stops.clone());
        k.put("thread-a", key("a"), a, None).await;
        k.put("thread-b", key("a"), b, None).await;
        assert!(settled(|| a_stops.load(Ordering::SeqCst) == 1).await);
        assert_eq!((k.count(), b_stops.load(Ordering::SeqCst)), (1, 0));
        k.release("thread-b").await;
        assert_eq!((k.count(), b_stops.load(Ordering::SeqCst)), (0, 1));
        let c = Fake::default();
        let c_stops = c.stops.clone();
        k.put("thread-c", key("a"), c, None).await;
        k.prune(true).await;
        assert_eq!((k.count(), c_stops.load(Ordering::SeqCst)), (0, 1));
        // The runner stopping waits for a stop `put` set off.
        let mut slow = Fake::default();
        slow.stuck_stop = true;
        let killed = slow.killed.clone();
        k.put("thread-d", key("a"), slow, None).await;
        k.put("thread-e", key("a"), Fake::default(), None).await;
        k.prune(true).await;
        assert_eq!((k.count(), killed.load(Ordering::SeqCst)), (0, 1));
    }

    #[tokio::test]
    async fn a_wait_for_memory_ends_the_longest_idle_session_without_background_work() {
        let k = Keeper::new(std::env::temp_dir().join("tico-keeper-unused"), 8);
        let busy = Fake::default();
        busy.busy.store(true, Ordering::SeqCst);
        let (a, b) = (Fake::default(), Fake::default());
        let (a_stops, b_stops) = (a.stops.clone(), b.stops.clone());
        k.put("thread-busy", key("a"), busy, None).await;
        k.put("thread-a", key("a"), a, None).await;
        k.put("thread-b", key("a"), b, None).await;
        assert!(k.end_oldest());
        assert!(settled(|| a_stops.load(Ordering::SeqCst) == 1).await);
        assert_eq!((k.count(), b_stops.load(Ordering::SeqCst)), (2, 0));
        assert!(k.end_oldest());
        assert!(!k.end_oldest(), "background work stays");
        assert_eq!(
            k.end_all_for_memory(),
            1,
            "emergency memory eviction ends background-pinned sessions too"
        );
        assert_eq!(k.count(), 0);
        k.prune(true).await;
    }

    #[tokio::test]
    async fn release_if_never_evicts_a_newer_session_for_the_same_thread() {
        let k = keeper();
        let first = Fake::default();
        let id1 = k
            .put_tracked("thread-1", key("a"), first, None)
            .await
            .expect("parked first");
        // Second attempt takes first, finishes, and parks a newer session on the same thread.
        let taken = k.take::<Fake>("thread-1", &key("a"), "tok").await;
        assert!(taken.is_some());
        let second = Fake::default();
        let second_stops = second.stops.clone();
        let id2 = k
            .put_tracked("thread-1", key("a"), second, None)
            .await
            .expect("parked second");
        assert_ne!(id1, id2);
        // Stale release_if(id1) must not evict or stop the newer session (id2).
        assert!(!k.release_if("thread-1", id1).await);
        assert_eq!((k.count(), second_stops.load(Ordering::SeqCst)), (1, 0));
        // Matching release_if(id2) stops it cleanly.
        assert!(k.release_if("thread-1", id2).await);
        assert_eq!((k.count(), second_stops.load(Ordering::SeqCst)), (0, 1));
    }

    /// A `take` that comes while `release` or a `take` turning a session down is stopping the thread's old session
    /// waits for that stop to end: a new session never starts beside it.
    #[tokio::test]
    async fn release_and_cold_fallback_take_block_concurrent_take_until_stop_finishes() {
        let k = Arc::new(keeper());
        // The thread's old session goes through `release`, then through a `take` with other start inputs.
        for (thread, cold) in [("thread-1", false), ("thread-2", true)] {
            let (entered, hold) = (
                Arc::new(tokio::sync::Notify::new()),
                Arc::new(tokio::sync::Notify::new()),
            );
            let mut f = Fake::default();
            f.stop_entered = Some(entered.clone());
            f.stop_hold = Some(hold.clone());
            let stopped = f.stopped.clone();
            k.put(thread, key("a"), f, None).await;
            let k1 = k.clone();
            let stopping = tokio::spawn(async move {
                if cold {
                    assert!(k1.take::<Fake>(thread, &key("b"), "t").await.is_none());
                } else {
                    k1.release(thread).await;
                }
            });
            entered.notified().await;
            let k2 = k.clone();
            let (old, waiter_stopped) = (stopped.clone(), stopped.clone());
            let waiter = tokio::spawn(async move {
                let got: Option<Fake> = k2.take(thread, &key("b"), "t").await;
                (got.is_none(), waiter_stopped.load(Ordering::SeqCst))
            });
            for _ in 0..50 {
                tokio::task::yield_now().await;
            }
            assert!(
                !waiter.is_finished(),
                "take returned while the old session was stopping ({thread})"
            );
            assert!(!old.load(Ordering::SeqCst));
            hold.notify_one();
            let (none, was_stopped) = waiter.await.unwrap();
            stopping.await.unwrap();
            assert!(none);
            assert!(
                was_stopped,
                "take returned before the old session's stop ended ({thread})"
            );
        }
    }

    /// Two turns of one conversation with a proxied tool, each attempt with its own proxy token: the turn's environment
    /// holds the conversation's stand-in and the runner's relay address instead, the same start both times, so the
    /// second turn takes the session the first kept. Behind the stand-in is the running attempt's token alone, and
    /// between the turns nothing: a call then is refused by the relay and never reaches the server.
    #[tokio::test]
    async fn consecutive_turns_with_a_proxied_tool_take_the_kept_session_and_rotate_its_token() {
        use crate::tool_relay::tests::{attempt_token_for, call, get, upstream};
        let (server, seen) = upstream().await;
        let dir = std::env::temp_dir().join(format!(
            "tico-keeper-proxy-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let ctx = crate::env::EnvContext {
            url: &server,
            projects_dir: &dir,
            state_dir: &dir,
        };
        let attempt = |aid: &str| {
            serde_json::json!({"id": aid, "bot": "ops", "token": format!("hub-{aid}"), "task": {"id": "t1"},
                               "config": {}, "conversation": {"id": "c1"}})
        };
        let granted = |aid: &str| {
            serde_json::json!({"credentials": [
                {"id": "c1", "name": "Close key", "env": "CLOSE_API_KEY", "kind": "env", "value": attempt_token_for(aid),
                 "tool": "Close CRM", "proxy_url": "https://tico.acme.example/api/v2/tool-proxy/close-crm",
                 "url_env": "TICO_TOOL_CLOSE_CRM_URL"},
                {"id": "c2", "name": "Plain", "env": "PLAIN_KEY", "kind": "env", "value": "plain-synthetic"}]})
        };
        let start = |env: &crate::env::Env| {
            let mut inputs = Inputs::default();
            inputs.add("argv", "claude -p");
            inputs.env(env, &[]);
            inputs
        };
        let relay = crate::tool_relay::shared().unwrap();
        let mut first_vault = crate::env::Vault::default();
        let first = crate::env::environment_with(
            &ctx,
            &attempt("att-1"),
            &mut first_vault,
            Some(granted("att-1")),
        )
        .await
        .unwrap();
        let stand_in = first["CLOSE_API_KEY"].clone();
        assert!(
            first
                .values()
                .all(|v| !v.contains(&attempt_token_for("att-1"))),
            "the token is never in the turn's environment"
        );
        let path = first["TICO_TOOL_CLOSE_CRM_URL"]
            .strip_prefix(relay.base())
            .expect("the proxy address names the relay")
            .to_string()
            + "/v1/leads";
        let bearer = format!("Bearer {stand_in}");
        assert!(call(relay.base(), &get(&path, &bearer))
            .await
            .starts_with("HTTP/1.1 200"));
        assert!(seen.lock().unwrap()[0].contains(&format!("Bearer {}", attempt_token_for("att-1"))));
        // The turn ends well: its session is kept, its hub token blanked, and its vault (and with it the lease) goes.
        let k = keeper();
        let kept = Fake::default();
        let (held, stops) = (kept.token.clone(), kept.stops.clone());
        k.put("thread-1", start(&first), kept, None).await;
        drop(first_vault);
        assert_eq!(*held.lock().unwrap(), "");
        let between = call(relay.base(), &get(&path, &bearer)).await;
        assert!(between.starts_with("HTTP/1.1 401"), "{between}");
        assert_eq!(
            seen.lock().unwrap().len(),
            1,
            "nothing reaches the server between turns"
        );
        // The next attempt: a new proxy token, the same start, and the kept session taken with the new hub token.
        let mut second_vault = crate::env::Vault::default();
        let second = crate::env::environment_with(
            &ctx,
            &attempt("att-2"),
            &mut second_vault,
            Some(granted("att-2")),
        )
        .await
        .unwrap();
        assert_eq!(start(&first).changed(&start(&second)), Vec::<String>::new());
        assert_eq!(second["CLOSE_API_KEY"], stand_in);
        let back: Fake = k
            .take("thread-1", &start(&second), &second["HUB_TOKEN"])
            .await
            .expect("the second turn takes the kept session");
        assert_eq!(*held.lock().unwrap(), "hub-att-2");
        assert_eq!(stops.load(Ordering::SeqCst), 0);
        assert!(call(relay.base(), &get(&path, &bearer))
            .await
            .starts_with("HTTP/1.1 200"));
        assert!(seen.lock().unwrap()[1].contains(&format!("Bearer {}", attempt_token_for("att-2"))));
        drop(second_vault);
        assert!(call(relay.base(), &get(&path, &bearer))
            .await
            .starts_with("HTTP/1.1 401"));
        drop(back);
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
