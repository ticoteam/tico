//! formal/RunnerUpdateDrain.tla against the real Follower::decide and Follower::blocks_claims (crate::fv_trace).
//!
//! What each model variable is read from: `pending`, `running` and `state` from the follower's own state (`state`
//! "idle" with an "update paused" error is the drain's deferral, the model's "deferred"); `launches` and
//! `updaterAlive` from the test's Docker updater, which counts each `/update` and keeps running once started;
//! `claimedWhileUpdating` from blocks_claims(false) answering false (a claim goes out) while that updater runs;
//! `decides`, `dpc` and `bpc` from where the test is in the schedule. `epoch`, `dEpoch` and `dVerdict` are left to the
//! model.

use super::*;
use crate::fv_trace::Trace;
use std::cell::RefCell;
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::Notify;

const MODEL: &str = "RunnerUpdateDrain";
const RUNNING: &str = "0.3.46";
const WANT: &str = "0.3.47";

/// The Docker updater: `/update` starts the update to WANT and counts it; `/status` says it is restarting into WANT
/// once started, else that RUNNING is up. With `hold` set, the next `/status` notes its answer, notifies `asked` and
/// waits for `open` before it gives it: a decide() parked on its await. Every `/status` after it gives that same
/// answer until `thaw`, so the parked decide() (which asks twice, hold_reason and outcome) has one verdict from where
/// it started, as the model's DecideStart reads it.
struct Updater {
    url: String,
    launches: Arc<AtomicUsize>,
    hold: Arc<AtomicBool>,
    frozen: Arc<std::sync::Mutex<Option<bool>>>,
    asked: Arc<Notify>,
    open: Arc<Notify>,
}

impl Updater {
    async fn start() -> Updater {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        let launches = Arc::new(AtomicUsize::new(0));
        let hold = Arc::new(AtomicBool::new(false));
        let frozen = Arc::new(std::sync::Mutex::new(None));
        let (asked, open) = (Arc::new(Notify::new()), Arc::new(Notify::new()));
        {
            let (launches, hold, frozen, asked, open) = (
                launches.clone(),
                hold.clone(),
                frozen.clone(),
                asked.clone(),
                open.clone(),
            );
            tokio::spawn(async move {
                while let Ok((mut stream, _)) = listener.accept().await {
                    let (launches, hold, frozen, asked, open) = (
                        launches.clone(),
                        hold.clone(),
                        frozen.clone(),
                        asked.clone(),
                        open.clone(),
                    );
                    tokio::spawn(async move {
                        let mut head = Vec::new();
                        let mut buf = [0u8; 4096];
                        while !head.windows(4).any(|w| w == b"\r\n\r\n") {
                            match stream.read(&mut buf).await {
                                Ok(0) | Err(_) => return,
                                Ok(n) => head.extend_from_slice(&buf[..n]),
                            }
                        }
                        let text = if head.starts_with(b"POST /update") {
                            launches.fetch_add(1, Ordering::SeqCst);
                            "{}".to_string()
                        } else {
                            let now = launches.load(Ordering::SeqCst) > 0;
                            let held = hold.swap(false, Ordering::SeqCst);
                            let started = {
                                let mut frozen = frozen.lock().unwrap();
                                if held {
                                    *frozen = Some(now);
                                }
                                frozen.unwrap_or(now)
                            };
                            if held {
                                asked.notify_one();
                                open.notified().await;
                            }
                            if started {
                                format!(r#"{{"state": "restarting", "to": "v{WANT}"}}"#)
                            } else {
                                format!(r#"{{"state": "healthy", "to": "v{RUNNING}"}}"#)
                            }
                        };
                        let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len());
                        let _ = stream.write_all(reply.as_bytes()).await;
                    });
                }
            });
        }
        Updater {
            url,
            launches,
            hold,
            frozen,
            asked,
            open,
        }
    }

    fn launches(&self) -> usize {
        self.launches.load(Ordering::SeqCst)
    }

    fn thaw(&self) {
        *self.frozen.lock().unwrap() = None;
    }
}

/// Where the schedule is, beside what the follower and the updater show.
#[derive(Clone, Copy, Default)]
struct At {
    decides: usize,
    awaiting: bool,
    deferring: bool,
    claimed_while_updating: bool,
}

fn state_of(s: &Inner) -> &'static str {
    match s.state.as_str() {
        "updating" => "updating",
        "waiting" => "waiting",
        "idle" if s.error.starts_with("update paused") => "deferred",
        "idle" => "idle",
        other => panic!("follower state {other:?} is not one RunnerUpdateDrain has"),
    }
}

fn seen(f: &Follower, launches: usize, at: At) -> Value {
    let s = f.inner.lock().unwrap();
    json!({
        "pending": s.pending.is_some(),
        "running": s.running,
        "state": state_of(&s),
        "decides": at.decides,
        "dpc": if at.awaiting { "awaiting" } else { "idle" },
        "bpc": if at.deferring { "deferring" } else { "idle" },
        "launches": launches,
        "updaterAlive": launches > 0,
        "claimedWhileUpdating": at.claimed_while_updating,
    })
}

/// decide() run alone: DecideStart reads (the state is as before it), DecideEnd writes.
async fn decide(f: &Follower, u: &Updater, at: &mut At, trace: &mut Trace) {
    at.decides += 1;
    at.awaiting = true;
    trace.step("DecideStart", &[], seen(f, u.launches(), *at));
    f.decide().await;
    at.awaiting = false;
    trace.step("DecideEnd", &[], seen(f, u.launches(), *at));
}

/// blocks_claims(false), the claim loop with no work running: launches a pending update, or lets a claim go out.
async fn idle_check(
    f: &Follower,
    launches: impl Fn() -> usize,
    at: &mut At,
    trace: &mut Trace,
) -> bool {
    let blocks = f.blocks_claims(false).await;
    if !blocks {
        at.claimed_while_updating |= launches() > 0;
    }
    trace.step("IdleCheck", &[], seen(f, launches(), *at));
    blocks
}

fn docker(dir: &Path, u: &Updater) -> Follower {
    let f = docker_follower(dir, &u.url, RUNNING);
    f.inner.lock().unwrap().desired = Some(WANT.into());
    f
}

fn temp_dir() -> PathBuf {
    let dir =
        std::env::temp_dir().join(format!("tico-fv-follow-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// The update as it is meant to go: a claim while nothing is due, a check that finds the runner behind, the launch
/// at the next idle claim check, claims closed while it runs, and a check that sees it under way.
#[tokio::test]
async fn fv_trace_an_update_is_found_launched_once_and_holds_claims() {
    let dir = temp_dir();
    let u = Updater::start().await;
    let f = docker(&dir, &u);
    let mut at = At::default();
    let mut trace = Trace::new(MODEL, "normal", seen(&f, 0, at));
    assert!(
        !idle_check(&f, || u.launches(), &mut at, &mut trace).await,
        "nothing due: the claim goes out"
    );
    decide(&f, &u, &mut at, &mut trace).await;
    assert_eq!(trace.last()["state"], "waiting");
    assert!(idle_check(&f, || u.launches(), &mut at, &mut trace).await);
    assert!(
        idle_check(&f, || u.launches(), &mut at, &mut trace).await,
        "claims stay closed while it runs"
    );
    decide(&f, &u, &mut at, &mut trace).await;
    assert!(idle_check(&f, || u.launches(), &mut at, &mut trace).await);
    assert_eq!(u.launches(), 1);
    assert_eq!(trace.last()["state"], "updating");
    assert_eq!(trace.last()["claimedWhileUpdating"], false);
    trace.finish();
    let _ = std::fs::remove_dir_all(dir);
}

/// The race the model found: a check starts while the update is pending, the claim loop launches it while the check
/// waits on the updater, then the check ends. Its verdict, from before the launch, must not put the update back to
/// pending (which would launch the updater a second time and let a claim out between).
#[tokio::test]
async fn fv_trace_a_check_that_started_before_the_launch_never_undoes_it() {
    let dir = temp_dir();
    let u = Updater::start().await;
    let f = docker(&dir, &u);
    let mut at = At::default();
    let mut trace = Trace::new(MODEL, "decide-race", seen(&f, 0, at));
    decide(&f, &u, &mut at, &mut trace).await;
    assert_eq!(trace.last()["pending"], true);
    u.hold.store(true, Ordering::SeqCst);
    let trace = Rc::new(RefCell::new(trace));
    let at = Rc::new(RefCell::new(at));
    let race = async {
        u.asked.notified().await;
        {
            let mut a = at.borrow_mut();
            a.decides += 1;
            a.awaiting = true;
            trace
                .borrow_mut()
                .step("DecideStart", &[], seen(&f, u.launches(), *a));
        }
        // blocks_claims holds no RefCell across its await: the trace is borrowed only to record.
        let blocks = f.blocks_claims(false).await;
        assert!(blocks, "the launch closes claims");
        trace
            .borrow_mut()
            .step("IdleCheck", &[], seen(&f, u.launches(), *at.borrow()));
        u.open.notify_one();
    };
    tokio::time::timeout(Duration::from_secs(20), async {
        tokio::join!(f.decide(), race)
    })
    .await
    .expect("the check ended");
    u.thaw();
    let (mut trace, mut at) = (
        Rc::try_unwrap(trace).ok().unwrap().into_inner(),
        Rc::try_unwrap(at).ok().unwrap().into_inner(),
    );
    at.awaiting = false;
    trace.step("DecideEnd", &[], seen(&f, u.launches(), at));
    assert_eq!(
        trace.last()["pending"],
        false,
        "the stale check put the update back to pending"
    );
    assert_eq!(trace.last()["running"], true);
    assert!(
        idle_check(&f, || u.launches(), &mut at, &mut trace).await,
        "claims stay closed"
    );
    decide(&f, &u, &mut at, &mut trace).await;
    assert!(idle_check(&f, || u.launches(), &mut at, &mut trace).await);
    assert_eq!(u.launches(), 1, "the updater was launched twice");
    assert_eq!(trace.last()["claimedWhileUpdating"], false);
    trace.finish();
    let _ = std::fs::remove_dir_all(dir);
}

/// A checkout runner's drain past its timeout, with work still running: the pending update is deferred and claims
/// open again; the idle claim check after it launches nothing.
#[tokio::test]
async fn fv_trace_a_drain_timeout_defers_the_update_and_gives_claims_back() {
    std::env::set_var("TICO_SUPERVISED", "1");
    let f = checkout_follower();
    f.inner.lock().unwrap().desired = Some("0.3.45".into());
    let launched = || usize::from(updater_running(&f.directory).unwrap_or(true));
    let mut at = At::default();
    let mut trace = Trace::new(MODEL, "drain", seen(&f, 0, at));
    at.decides += 1;
    at.awaiting = true;
    trace.step("DecideStart", &[], seen(&f, launched(), at));
    f.decide().await;
    at.awaiting = false;
    trace.step("DecideEnd", &[], seen(&f, launched(), at));
    assert_eq!(trace.last()["state"], "waiting");
    // The drain has waited past its timeout (time is not in the model).
    f.inner.lock().unwrap().pending_since =
        Instant::now().checked_sub(Duration::from_secs(DRAIN_S + DRAIN_WAIT_S + 1));
    let trace = Rc::new(RefCell::new(trace));
    {
        let (trace, decides) = (trace.clone(), at.decides);
        BEFORE_DEFERRAL.with(|hook| {
            *hook.borrow_mut() = Some(Box::new(move |f: &Follower| {
                let at = At {
                    decides,
                    deferring: true,
                    ..At::default()
                };
                trace.borrow_mut().step("DrainStart", &[], seen(f, 0, at));
            }))
        });
    }
    let blocks = f.blocks_claims(true).await;
    BEFORE_DEFERRAL.with(|hook| hook.borrow_mut().take());
    let mut trace = Rc::try_unwrap(trace).ok().unwrap().into_inner();
    assert!(!blocks, "the drain timeout gives claims back");
    trace.step("DrainEnd", &[], seen(&f, launched(), at));
    assert_eq!(trace.last()["state"], "deferred");
    assert!(
        !idle_check(&f, launched, &mut at, &mut trace).await,
        "a deferred update launches nothing"
    );
    assert_eq!(
        trace.actions(),
        [
            "DecideStart",
            "DecideEnd",
            "DrainStart",
            "DrainEnd",
            "IdleCheck"
        ]
    );
    trace.finish();
    let _ = std::fs::remove_dir_all(&f.directory);
}
