//! Whether and when a turn may start on this computer: the start place the hub grants and the turn keeps or gives
//! back, the start handshake and its waits, a Gateway turn's leased OS user and git, and the one-at-a-time cold sign-in.

use std::future::Future;
use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::client::ApiError;
use crate::env::{Env, Vault};
use crate::runner::Runner;
use crate::util::{log, mark, text_of};
use crate::wire::{decode, StartPlaceAnswer};

use super::{unstopped, Drove, Fail, Flags};

#[cfg(test)]
use super::tests;

/// `started` answered `start_wait` this many times in a row: the server will not start this lease (a refused start
/// stays refused, backend/execution.py refuse_start), so the turn gives up and reports itself interrupted, which the
/// server settles as skipped. A fresh wake comes on a new lease.
pub(super) const START_WAIT_TRIES: u32 = 5;
const START_REFUSED: &str =
    "Execution interrupted after stop: the server kept refusing this turn's start";

/// How long a granted start place is kept without asking the hub again (`keep_start_place`). The hub holds it for
/// start_reservation_seconds (180 s); a turn whose preparation took longer than this asks again, as before.
pub(super) const KEEP_GRANT_FOR: Duration = Duration::from_secs(30);

/// How long a waiting turn's asks may go unanswered (`ask_before_start`) before it fails as it would have at the first:
/// longer than a hub's restart, and an end for a hub that renews the lease but fails this one request.
const HUB_AWAY: Duration = Duration::from_secs(if cfg!(test) { 3 } else { 120 });
const ASK_AGAIN: Duration = Duration::from_millis(if cfg!(test) { 10 } else { 1000 });

/// How full memory may get before no turn starts, in percent (shared with `memory_watchdog`).
const MEMORY_HOLD_AT: f64 = crate::memory_watchdog::PRESSURE_MEM_PCT;

/// How long a harness grows after its start: until then a reading may not show its memory, so it is counted whole.
const GROWS_FOR: Duration = Duration::from_secs(20);

/// A turn that got its place less than GROWS_FOR ago.
pub(crate) struct Starting {
    aid: String,
    at: Instant,
    /// Memory in use when it got it, in percent.
    used: f64,
}

/// How long one Codex start may keep others waiting: one that takes longer goes on beside them.
const CODEX_START_MOST: Duration = Duration::from_secs(10);

/// How long a turn keeps its start place while it waits for its turn to start Codex. The hub's grant ends after
/// start_reservation_seconds (180 s) and is not renewed, so a longer wait gives it back and asks again at its end.
const CODEX_QUEUE_KEEPS_PLACE: Duration =
    Duration::from_millis(if cfg!(test) { 200 } else { 60_000 });

/// One Codex app-server may come up per processor, and at least two. Bringing one up is mostly processor work, so more
/// at once end no sooner: they only end together, the first as late as the last.
pub(crate) fn codex_starts() -> Arc<tokio::sync::Semaphore> {
    let processors = std::thread::available_parallelism().map_or(2, |n| n.get());
    Arc::new(tokio::sync::Semaphore::new(processors.max(2)))
}

/// A turn whose Codex app-server is coming up. Dropping it, or CODEX_START_MOST, lets the next one start.
pub(super) struct CodexStart(tokio::task::JoinHandle<()>);

impl CodexStart {
    pub(super) fn hold(permit: tokio::sync::OwnedSemaphorePermit, most: Duration) -> Self {
        Self(tokio::spawn(async move {
            tokio::time::sleep(most).await;
            drop(permit);
        }))
    }
}

impl Drop for CodexStart {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// Memory in use once the turns of `starting` (oldest first) and one more have grown to `turn` percent each: `now`, or
/// what a start found plus that start and those after it, whichever is more.
fn memory_with(starting: &[Starting], now: f64, turn: f64) -> f64 {
    let grown = starting
        .iter()
        .rev()
        .zip(1..)
        .map(|(s, turns)| s.used + turn * f64::from(turns));
    grown.fold(now, f64::max) + turn
}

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
pub(super) fn allocates_at_spawn(runtime: &str) -> bool {
    runtime == "claude"
}

/// Whether a turn takes the cold sign-in path (one at a time on this computer, `claude_cold_start`): its runtime renews
/// a stale login on its first call, and the login it reads (the profile's, else the computer's own) is stale. A turn
/// that a company plan signs in (`plan_signs_in`: a setup-token in its environment, or a full login whose token the
/// plan's refresher keeps fresh in the turn's own config home) reads neither, so it never waits.
pub(super) fn cold_sign_in(
    runtime: &str,
    profile: Option<&crate::profiles::Profile>,
    plan_signs_in: bool,
) -> bool {
    !plan_signs_in
        && crate::harness_tools::caps(runtime).serial_cold_start
        && crate::hosts::token_cold(runtime, profile)
}

/// One cold Claude sign-in renewal at a time on this computer (service.py claude_cold_start).
pub(super) fn claude_cold_start() -> &'static tokio::sync::Mutex<()> {
    static L: std::sync::OnceLock<tokio::sync::Mutex<()>> = std::sync::OnceLock::new();
    L.get_or_init(Default::default)
}
pub(super) const CLAUDE_COLD_START_HOLD_S: u64 = 45;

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

/// What preparation came to. Work or a wait that a Stop came during ends as the Stop; any other failure keeps its words.
fn prepared<T>(result: Result<T, Fail>, flags: &Flags) -> Result<T, Fail> {
    match result {
        Err(e) if e.text != crate::sessions::WAIT_ENDED => Err(e),
        result => unstopped(flags).and(result),
    }
}

impl Runner {
    /// A delivery lease keeps waiting work alive; only a short server reservation permits a new start.
    pub(super) async fn wait_start_place(
        &self,
        attempt: &Value,
        flags: &Flags,
    ) -> Result<(), Fail> {
        while !self.try_start_place(attempt, flags).await? {
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        Ok(())
    }

    /// `wait_start_place` for a turn that may still hold the place the hub granted it moments ago (KEEP_GRANT_FOR):
    /// only the local checks run (stop, lease, this computer's memory and turn limit), with no start-place round
    /// trip. Used where no process is about to start: `started` asks the hub's same admission
    /// (start_places.reserve) again. A place given back, refused or older asks the hub as before.
    pub(super) async fn keep_start_place(
        &self,
        attempt: &Value,
        flags: &Flags,
    ) -> Result<(), Fail> {
        while !self.place(attempt, flags, true).await? {
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        Ok(())
    }

    /// `wait_start_place` for a turn about to start a Codex app-server, then its turn among the few that come up at once
    /// (`codex_starts`). The place is checked again after that wait, and one lost meanwhile is waited for without
    /// keeping another turn from starting.
    pub(super) async fn codex_start_place(
        &self,
        attempt: &Value,
        flags: &Flags,
    ) -> Result<CodexStart, Fail> {
        loop {
            self.wait_start_place(attempt, flags).await?;
            let start = {
                let mut turn = std::pin::pin!(self.codex_start_turn(flags));
                match tokio::time::timeout(CODEX_QUEUE_KEEPS_PLACE, turn.as_mut()).await {
                    Ok(start) => start?,
                    Err(_) => {
                        self.wait_before_start(attempt, flags, "pre-start requirements")
                            .await?;
                        turn.await?
                    }
                }
            };
            // Its memory grows from now on, not from when it got its place.
            let aid = text_of(&attempt["id"]);
            self.starting.lock().unwrap().retain(|s| s.aid != aid);
            if self.place(attempt, flags, true).await? {
                return Ok(start);
            }
        }
    }

    /// The wait of `codex_start_place` alone, for a turn that needs no start place: it runs already.
    pub(super) async fn codex_start_turn(&self, flags: &Flags) -> Result<CodexStart, Fail> {
        let permit = self
            .while_may_start(flags, self.codex_starts.clone().acquire_owned())
            .await?
            .map_err(|e| Fail::runtime(e.to_string()))?;
        Ok(CodexStart::hold(permit, CODEX_START_MOST))
    }

    /// One ask for a computer place: false while this computer is full or the server says wait.
    async fn try_start_place(&self, attempt: &Value, flags: &Flags) -> Result<bool, Fail> {
        self.place(attempt, flags, false).await
    }

    async fn place(&self, attempt: &Value, flags: &Flags, keep: bool) -> Result<bool, Fail> {
        #[cfg(not(test))]
        let reading =
            if cfg!(target_os = "linux") && !flags.harness_allocated.load(Ordering::SeqCst) {
                crate::perf::start_memory().await
            } else {
                crate::perf::MemoryReading::default()
            };
        // Synthetic turns must not depend on the test host's load; memory admission tests supply their readings.
        #[cfg(test)]
        let reading = crate::perf::MemoryReading {
            mem_pct: Some(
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
            ),
            ..Default::default()
        };
        // On the heap: a turn's future holds this one more than once, and is near what a thread's stack takes.
        let platform = crate::runner::platform();
        Box::pin(self.place_with_memory(attempt, flags, reading, platform, keep)).await
    }

    #[cfg(test)]
    pub(super) async fn start_place_with_memory(
        &self,
        attempt: &Value,
        flags: &Flags,
        memory: Option<f64>,
        platform: &str,
    ) -> Result<bool, Fail> {
        self.start_place_with_memory_and_psi(attempt, flags, memory, None, platform)
            .await
    }

    #[cfg(test)]
    pub(super) async fn start_place_with_memory_and_psi(
        &self,
        attempt: &Value,
        flags: &Flags,
        memory: Option<f64>,
        psi: Option<f64>,
        platform: &str,
    ) -> Result<bool, Fail> {
        let reading = crate::perf::MemoryReading {
            mem_pct: memory,
            psi_some10: psi,
            ..Default::default()
        };
        self.place_with_memory(attempt, flags, reading, platform, false)
            .await
    }

    /// A start on Linux with `memory` percent in use, where each turn grows to `turn` percent.
    #[cfg(test)]
    pub(super) async fn start_place_with_turns_of(
        &self,
        attempt: &Value,
        flags: &Flags,
        memory: f64,
        turn: f64,
    ) -> Result<bool, Fail> {
        let reading = crate::perf::MemoryReading {
            mem_pct: Some(memory),
            room_pct: Some(memory),
            turn_pct: turn,
            ..Default::default()
        };
        self.place_with_memory(attempt, flags, reading, "linux", false)
            .await
    }

    /// A start on a Linux computer with memory to spare, where a slice or a service has `room` percent of its own
    /// limit in use.
    #[cfg(test)]
    pub(super) async fn start_place_in_slice(
        &self,
        attempt: &Value,
        flags: &Flags,
        room: f64,
    ) -> Result<bool, Fail> {
        let reading = crate::perf::MemoryReading {
            mem_pct: Some(10.0),
            room_pct: Some(room),
            turn_pct: 1.0,
            ..Default::default()
        };
        self.place_with_memory(attempt, flags, reading, "linux", false)
            .await
    }

    /// Memory is short: the longest-idle kept harness of each kind goes, at most one a second, so a turn never waits
    /// behind harnesses that wait for theirs.
    fn free_idle(&self) {
        {
            let mut freed = self.idle_freed.lock().unwrap();
            if freed.is_some_and(|at| at.elapsed() < Duration::from_secs(1)) {
                return;
            }
            *freed = Some(Instant::now());
        }
        self.keeper.end_oldest();
        self.pi.end_oldest();
    }

    /// Whether the turn may still start: no Stop, and its lease and this runner still hold.
    fn may_start(&self, flags: &Flags) -> Result<(), Fail> {
        unstopped(flags)?;
        if flags.lost.load(Ordering::SeqCst)
            || Instant::now() >= *flags.deadline.lock().unwrap()
            || self.stop.load(Ordering::SeqCst)
        {
            return Err(Fail::runtime("Lease expired before the turn started"));
        }
        Ok(())
    }

    /// Long work before the turn's start, given up as soon as the turn may no longer start.
    pub(super) async fn while_may_start<T>(
        &self,
        flags: &Flags,
        work: impl Future<Output = T>,
    ) -> Result<T, Fail> {
        let mut work = std::pin::pin!(work);
        loop {
            self.may_start(flags)?;
            if let Ok(done) = tokio::time::timeout(ASK_AGAIN, work.as_mut()).await {
                return Ok(done);
            }
        }
    }

    /// Ask the hub something the turn's start depends on, and ask again while it does not answer: a hub that is
    /// restarting says nothing about this turn, whose lease outlives the restart. Every ask of `started` has the same
    /// `key` and body, so a start the hub took without its answer arriving is answered again rather than refused.
    /// Ends unanswered with the turn's own right to start, or after HUB_AWAY.
    async fn ask_before_start(
        &self,
        flags: &Flags,
        path: &str,
        body: &Value,
        key: Option<&str>,
    ) -> Result<Value, ApiError> {
        let since = Instant::now();
        loop {
            let answer = self.client.post(path, body, key).await;
            match &answer {
                Err(e)
                    if e.retryable
                        && since.elapsed() < HUB_AWAY
                        && self.may_start(flags).is_ok() =>
                {
                    tokio::time::sleep(ASK_AGAIN).await;
                }
                _ => return answer,
            }
        }
    }

    /// Why a turn whose ask came to `e` does not start: a Stop or a lease that ended while the hub was away is the
    /// reason itself, so no fallback is tried for it.
    fn unstarted(&self, flags: &Flags, e: ApiError) -> Fail {
        match self.may_start(flags) {
            Err(why) if e.retryable => why,
            _ => e.into(),
        }
    }

    async fn place_with_memory(
        &self,
        attempt: &Value,
        flags: &Flags,
        reading: crate::perf::MemoryReading,
        platform: &str,
        keep: bool,
    ) -> Result<bool, Fail> {
        let aid = text_of(&attempt["id"]);
        self.may_start(flags)?;
        let linux_unallocated =
            platform == "linux" && !flags.harness_allocated.load(Ordering::SeqCst);
        let memory = reading.mem_pct.filter(|_| linux_unallocated);
        let psi = reading.psi_some10.filter(|_| linux_unallocated);
        let memory_held = {
            let mut held = self.memory_hold.lock().unwrap();
            if let Some(mem) = memory {
                *held = mem >= MEMORY_HOLD_AT
                    || (*held && mem >= crate::memory_watchdog::CLEAR_MEM_PCT);
            }
            memory.is_some() && *held
        };
        let psi_held = {
            let mut held = self.psi_hold.lock().unwrap();
            if let Some(p) = psi {
                *held = p >= crate::memory_watchdog::PRESSURE_PSI
                    || (*held && p >= crate::memory_watchdog::CLEAR_PSI);
            }
            psi.is_some() && *held
        };
        if memory_held {
            self.free_idle();
        }
        if memory_held || psi_held {
            // The server's minute-old sample may still say there is room. Keep the delivery lease, but release
            // an unstarted place before allocating a harness. An acknowledged turn keeps its running place.
            if !flags.start_acknowledged.load(Ordering::SeqCst) {
                let pct = if memory_held {
                    memory.unwrap()
                } else {
                    memory.or(psi).unwrap()
                }
                .clamp(0.0, 100.0)
                .round() as u8;
                self.wait_before_start(attempt, flags, &format!("computer busy: memory {pct}%"))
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
        let (local_free, tight, short) = {
            let limit = self.turn_limit.load(Ordering::SeqCst);
            let limit = if crate::drive::in_person_name(&attempt["message"]) {
                limit
            } else {
                crate::config::routine_limit(limit)
            };
            let mut places = self.places.lock().unwrap();
            let mut starting = self.starting.lock().unwrap();
            starting.retain(|s| s.at.elapsed() < GROWS_FOR && places.contains(&s.aid));
            // Counted already, or not to be counted (not Linux, or its harness runs).
            let counted = starting.iter().any(|s| s.aid == aid);
            let memory = reading.room_pct.filter(|_| linux_unallocated && !counted);
            // One turn alone may always start under these limits, however small they are or whatever else fills them.
            // Its place is taken before this lock goes, so the next of a burst finds it.
            let others = places
                .iter()
                .any(|p| *p != aid && !p.starts_with(crate::runner::CLAIM_PLACE));
            let room = places.contains(&aid) || places.len() < limit;
            let tight = memory
                .map(|now| memory_with(&starting, now, reading.turn_pct))
                .filter(|then| room && *then >= MEMORY_HOLD_AT);
            let short = tight.filter(|_| others);
            let free = room && short.is_none();
            if free {
                places.insert(aid.clone());
                starting.extend(memory.map(|used| Starting {
                    aid: aid.clone(),
                    at: Instant::now(),
                    used,
                }));
            }
            (free, tight.is_some(), short)
        };
        if tight {
            self.free_idle();
        }
        if let Some(pct) = short {
            let pct = pct.min(100.0).round() as u8;
            self.wait_before_start(attempt, flags, &format!("computer busy: memory {pct}%"))
                .await?;
            return Ok(false);
        }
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
        let path = format!("attempts/{aid}/start-place");
        let place = self.ask_before_start(flags, &path, &body, None).await;
        let answer = match place.and_then(decode::<StartPlaceAnswer>) {
            Ok(answer) => answer,
            Err(e) => {
                grant_gone(flags);
                self.places.lock().unwrap().remove(&aid);
                return Err(self.unstarted(flags, e));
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

    /// Keep the keyed request alive through a drain so a committed start can finish its turn.
    pub(super) async fn acknowledge_start(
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
            .ask_before_start(flags, &format!("attempts/{aid}/started"), body, Some(&key))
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
            Err(e) => Err(self.unstarted(flags, e)),
        }
    }

    /// After the `tries`-th `start_wait` in a row: a pause that doubles (1, 2, 4, 8 seconds) before the turn asks for
    /// its place and its start again, and at START_WAIT_TRIES the turn gives up as interrupted. A runner with no
    /// managed start place asked `started` again at once, for ever, while renew kept its lease alive.
    pub(super) async fn after_start_wait(&self, tries: u32) -> Result<(), Fail> {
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

    pub(super) async fn wait_before_start(
        &self,
        attempt: &Value,
        flags: &Flags,
        reason: &str,
    ) -> Result<(), Fail> {
        grant_gone(flags);
        if attempt.get("start_reservation_seconds").is_some() {
            let aid = text_of(&attempt["id"]);
            let path = format!("attempts/{aid}/start-place");
            // The hub ends a granted place that is neither started nor given back, so it has to hear of the wait.
            match self
                .ask_before_start(flags, &path, &json!({"waiting": reason}), None)
                .await
            {
                // Older servers accept only the original closed list of wait reasons.
                Err(e) if e.status == 422 && reason.starts_with("computer busy: memory ") => {
                    self.client
                        .post(&path, &json!({"waiting": "pre-start requirements"}), None)
                        .await?;
                }
                Err(e) => return Err(self.unstarted(flags, e)),
                Ok(_) => {}
            }
            self.places.lock().unwrap().remove(&aid);
        }
        Ok(())
    }

    /// A fallback whose primary never started still waits for admission, including a hold that arrives after its grant.
    pub(super) async fn start_fallback(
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
    pub(super) async fn take_turn_user<T>(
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
    pub(super) fn turn_git(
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
    pub(super) fn lease_failed(&self, aid: &str, e: Fail, drove: &mut Drove) -> Fail {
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
    /// A Stop ends it: nothing begins after one, a wait for a lock ends at once, and git under way finishes first.
    pub(super) async fn pre_start_lock<T>(
        &self,
        attempt: &Value,
        flags: &Flags,
        waiting: impl Future<Output = Result<T, Fail>>,
    ) -> Result<T, Fail> {
        unstopped(flags)?;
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
            std::task::Poll::Ready(result) => prepared(result, flags),
            std::task::Poll::Pending => {
                if let Err(error) = self
                    .wait_before_start(attempt, flags, "pre-start requirements")
                    .await
                {
                    // The first poll may have started git; finish it with its locks before returning an API error.
                    let _ = waiting.await;
                    return Err(error);
                }
                let result = prepared(waiting.await, flags)?;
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
    pub(super) async fn wait_cold_start(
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
}
