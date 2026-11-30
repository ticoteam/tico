//! formal/CodexReleaseHost.tla against the real CodexHost::release, Keeper and finish_turn (crate::fv_trace).
//!
//! Attempt 1's process is s1, started by a first turn on the test's app-server before the run begins; attempt 2 is a
//! second CodexHost on the same keeper that takes s1 (Take2) or starts its own s2 (Fresh2). What each model variable is
//! read from: `lost` from the attempt's own flag; `parked` from the keeper (`count()`, and which process the last
//! put handed it); `killed` from each started process's `alive()`; `turn1` from s1's own record of the thread's turn
//! (`turn_running`, and whether its `turn/interrupt` was answered); `pc1` from where attempt 1's release is (inside it
//! after the keeper took the process is "releasing", the AFTER_PARK point); `a2`, `parkedBy` and `foreignEvicted`
//! (attempt 2's entry gone from the keeper without attempt 2 taking it) from the schedule.
//!
//! The in-flight runs start attempt 1 with a turn still running (the fake's `LONG`); FAKE_INTERRUPT_LATE makes the fake
//! end an interrupted turn only once the test creates the file it names (`go` in the run's folder), and
//! FAKE_INTERRUPT_KEEPS never.

use super::*;
use crate::fv_trace::Trace;
use std::future::Future;
use std::sync::Mutex;
use std::task::{Context, Poll, Waker};

const MODEL: &str = "CodexReleaseHost";

/// The schedule's own part of the state, and the processes whose `alive()` makes `killed`.
struct World {
    keeper: Arc<Keeper>,
    lost: Arc<AtomicBool>,
    s1: CodexHost,
    /// Attempt 1's thread, whose turn is `turn1`.
    th: String,
    s2: Option<CodexHost>,
    pc1: &'static str,
    a2: &'static str,
    /// What the keeper was last handed, and by whom.
    put: Option<(&'static str, &'static str)>,
}

impl World {
    fn seen(&self) -> Value {
        let count = self.keeper.count();
        assert!(
            count <= 1,
            "the keeper holds {count} processes for one thread"
        );
        let (parked, by) = match (count, self.put) {
            (0, _) => ("none", "none"),
            (_, Some(put)) => put,
            (_, None) => panic!("the keeper holds a process nobody put there"),
        };
        let mut killed = vec![];
        if !self.s1.alive() {
            killed.push("s1");
        }
        if self.s2.as_ref().is_some_and(|s2| !s2.alive()) {
            killed.push("s2");
        }
        let turn1 = if !self.s1.turn_running(&self.th) {
            "ended"
        } else if self.s1.0.interrupted.load(Ordering::SeqCst) {
            "interrupted"
        } else {
            "running"
        };
        json!({
            "pc1": self.pc1,
            "turn1": turn1,
            "lost": self.lost.load(Ordering::SeqCst),
            "parked": parked,
            "parkedBy": by,
            "a2": self.a2,
            "killed": killed,
            "foreignEvicted": count == 0 && self.put.is_some_and(|(_, by)| by == "a2"),
        })
    }
}

type Shared = Arc<Mutex<(World, Trace)>>;

fn step(shared: &Shared, action: &str, change: impl FnOnce(&mut World)) {
    let mut guard = shared.lock().unwrap();
    let (world, trace) = &mut *guard;
    change(world);
    let seen = world.seen();
    trace.step(action, &[], seen);
}

/// Attempt 1 has ended its first turn on s1; nothing is kept yet.
async fn begin(name: &str, run: &'static str) -> (PathBuf, Env, Arc<Keeper>, String, Shared) {
    let (dir, env, keeper, th, _, shared) = begin_with(name, run, "Hi", None).await;
    (dir, env, keeper, th, shared)
}

/// Attempt 1 on s1 with its first turn sent as `text` (`LONG` stays running), the fake told `fake` (set to the path of
/// `go` in the run's folder). Also gives the turn's id.
async fn begin_with(
    name: &str,
    run: &'static str,
    text: &str,
    fake: Option<&str>,
) -> (PathBuf, Env, Arc<Keeper>, String, String, Shared) {
    let (dir, mut env) = kept_rig(name);
    env.insert("HUB_TOKEN".into(), "turn-1".into());
    if let Some(fake) = fake {
        env.insert(fake.into(), dir.join("go").display().to_string());
    }
    let keeper = Arc::new(Keeper::new(dir.join("kept"), 8));
    let s1 = CodexHost::on_home(env.clone(), tokio::sync::mpsc::unbounded_channel().0, None)
        .with_keeper(keeper.clone())
        .unwrap();
    let settings = turn_settings("turn-1", "gpt-5.5");
    assert!(s1.take_kept(None, &settings, None).await.is_none());
    s1.start().await.unwrap();
    let th = s1.start_thread("ops", &settings).await.unwrap();
    let turn = s1.start_turn(&th, text, None).await.unwrap();
    if text != "LONG" {
        ended(&s1, &turn).await;
    }
    let world = World {
        keeper: keeper.clone(),
        lost: Arc::new(AtomicBool::new(false)),
        s1,
        th: th.clone(),
        s2: None,
        pc1: "running",
        a2: "idle",
        put: None,
    };
    let trace = Trace::new(MODEL, run, world.seen());
    (
        dir,
        env,
        keeper,
        th,
        turn,
        Arc::new(Mutex::new((world, trace))),
    )
}

fn attempt2(env: &Env, keeper: &Arc<Keeper>) -> CodexHost {
    CodexHost::on_home(env.clone(), tokio::sync::mpsc::unbounded_channel().0, None)
        .with_keeper(keeper.clone())
        .unwrap()
}

/// Attempt 2 takes s1 from the keeper, runs its turn in it and releases it again.
async fn take_run_park(
    shared: &Shared,
    env: &Env,
    keeper: &Arc<Keeper>,
    th: &str,
) -> (CodexHost, CodexHost) {
    let next = attempt2(env, keeper);
    let two = turn_settings("turn-2", "gpt-5.5");
    let kept = next
        .take_kept(Some(th), &two, None)
        .await
        .expect("s1 was kept for the thread");
    assert!(
        Arc::ptr_eq(&kept.0, &shared.lock().unwrap().0.s1.0),
        "the next turn was handed another process than s1"
    );
    step(shared, "Take2", |w| w.a2 = "s1");
    kept.lend_started(&two).unwrap();
    let turn = kept.start_turn(th, "Go on", None).await.unwrap();
    ended(&kept, &turn).await;
    assert!(kept.release(Some(th), None, &AtomicBool::new(false)).await);
    step(shared, "Park2", |w| {
        w.a2 = "released";
        w.put = Some(("s1", "a2"));
    });
    (next, kept)
}

/// Attempt 2 finds nothing kept for the thread, starts its own s2, runs a turn there and releases it.
async fn fresh_run_park(shared: &Shared, env: &Env, keeper: &Arc<Keeper>, th: &str) -> CodexHost {
    let s2 = attempt2(env, keeper);
    let settings = turn_settings("turn-2", "gpt-5.5");
    assert!(
        s2.take_kept(Some(th), &settings, None).await.is_none(),
        "something was kept for the thread"
    );
    s2.start().await.unwrap();
    step(shared, "Fresh2", |w| {
        w.a2 = "s2";
        w.s2 = Some(s2.clone());
    });
    let th2 = s2.start_thread("ops", &settings).await.unwrap();
    let turn = s2.start_turn(&th2, "Hi", None).await.unwrap();
    ended(&s2, &turn).await;
    assert!(s2.release(Some(&th2), None, &AtomicBool::new(false)).await);
    step(shared, "Park2", |w| {
        w.a2 = "released";
        w.put = Some(("s2", "a2"));
    });
    s2
}

/// Run `then` at release's AFTER_PARK point, once Park1 has been recorded there.
fn after_park<F>(shared: &Shared, then: F)
where
    F: FnOnce(Shared) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
        + Send
        + 'static,
{
    let shared = shared.clone();
    AFTER_PARK.with(|hook| {
        *hook.borrow_mut() = Some(Box::new(move || {
            step(&shared, "Park1", |w| {
                w.pc1 = "releasing";
                w.put = Some(("s1", "a1"));
            });
            then(shared)
        }))
    });
}

async fn until_stopped(host: &CodexHost) {
    let by = tokio::time::Instant::now() + Duration::from_secs(10);
    while host.alive() {
        assert!(
            tokio::time::Instant::now() < by,
            "the app-server never stopped"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

/// One poll of `release`: Ready when it decided without waiting, Pending once it waits for a turn to end.
fn poll_once<F: Future>(release: std::pin::Pin<&mut F>) -> Poll<F::Output> {
    release.poll(&mut Context::from_waker(Waker::noop()))
}

fn end(shared: Shared, dir: PathBuf) -> Vec<String> {
    let (_world, trace) = Arc::try_unwrap(shared)
        .ok()
        .expect("the run is over")
        .into_inner()
        .unwrap();
    let actions = trace.actions();
    trace.finish();
    std::fs::remove_dir_all(dir).ok();
    actions
}

/// The hand-off as it is meant to go: attempt 1 parks s1 with its lease held, and the thread's next turn takes it,
/// runs in it and parks it again.
#[tokio::test]
async fn fv_trace_a_released_process_is_taken_by_the_threads_next_turn() {
    let (dir, env, keeper, th, shared) = begin("fv-codex-handoff", "handoff").await;
    after_park(&shared, |_| Box::pin(async {}));
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    assert!(s1.release(Some(&th), None, &lost).await);
    step(&shared, "ReleaseIf", |w| w.pc1 = "done");
    let (next, kept) = take_run_park(&shared, &env, &keeper, &th).await;
    assert!(kept.alive() && keeper.count() == 1);
    drop((next, kept));
    let actions = end(shared, dir);
    assert_eq!(actions, ["Park1", "ReleaseIf", "Take2", "Park2"]);
}

/// A lease lost before release looks at it: nothing is parked, the caller stops s1 (execute.rs stop_host), and the
/// next turn starts its own process.
#[tokio::test]
async fn fv_trace_a_lease_lost_before_release_stops_the_process_and_the_next_turn_starts_fresh() {
    let (dir, env, keeper, th, shared) = begin("fv-codex-lost-early", "lost-before-release").await;
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    step(&shared, "Lose", |w| w.lost.store(true, Ordering::SeqCst));
    assert!(
        !s1.release(Some(&th), None, &lost).await,
        "a lost lease is the caller's to stop"
    );
    step(&shared, "Park1", |w| w.pc1 = "stopping");
    s1.finish_turn().await;
    step(&shared, "Stop1", |w| w.pc1 = "done");
    assert!(!s1.alive());
    let s2 = fresh_run_park(&shared, &env, &keeper, &th).await;
    assert!(s2.alive() && keeper.count() == 1);
    s2.finish_turn().await;
    let actions = end(shared, dir);
    assert_eq!(actions, ["Lose", "Park1", "Stop1", "Fresh2", "Park2"]);
}

/// The race the model found: attempt 1's lease is lost just after the keeper took s1, the thread's next turn takes
/// s1, runs and parks it again, and only then does release read `lost`. It must stop nothing attempt 2 holds.
#[tokio::test]
async fn fv_trace_a_lease_lost_after_the_handoff_leaves_the_next_turns_process_alone() {
    let (dir, env, keeper, th, shared) = begin("fv-codex-race", "lost-after-park").await;
    let next = Arc::new(std::sync::Mutex::new(None));
    {
        let (env, keeper, th, next) = (env.clone(), keeper.clone(), th.clone(), next.clone());
        after_park(&shared, move |shared| {
            Box::pin(async move {
                step(&shared, "LoseKept", |w| {
                    w.lost.store(true, Ordering::SeqCst)
                });
                *next.lock().unwrap() = Some(take_run_park(&shared, &env, &keeper, &th).await);
            })
        });
    }
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    assert!(s1.release(Some(&th), None, &lost).await);
    step(&shared, "ReleaseIf", |w| w.pc1 = "done");
    let (attempt, kept) = next.lock().unwrap().take().expect("the next turn ran");
    assert!(
        kept.alive(),
        "attempt 1 stopped the process attempt 2 parked"
    );
    assert_eq!(
        keeper.count(),
        1,
        "attempt 1 took attempt 2's entry out of the keeper"
    );
    drop((attempt, kept));
    let actions = end(shared, dir);
    assert_eq!(
        actions,
        ["Park1", "LoseKept", "Take2", "Park2", "ReleaseIf"]
    );
}

/// A lease lost just after the keeper took s1, with no next turn yet: release stops its own entry, and the next turn
/// starts its own process.
#[tokio::test]
async fn fv_trace_a_lease_lost_after_parking_stops_only_its_own_entry() {
    let (dir, env, keeper, th, shared) = begin("fv-codex-lost-kept", "lost-kept").await;
    after_park(&shared, |shared| {
        Box::pin(async move {
            step(&shared, "LoseKept", |w| {
                w.lost.store(true, Ordering::SeqCst)
            })
        })
    });
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    assert!(
        s1.release(Some(&th), None, &lost).await,
        "the keeper owns it: the caller stops nothing"
    );
    until_stopped(&s1).await;
    step(&shared, "ReleaseIf", |w| w.pc1 = "done");
    assert_eq!(keeper.count(), 0);
    let s2 = fresh_run_park(&shared, &env, &keeper, &th).await;
    assert!(s2.alive());
    s2.finish_turn().await;
    let actions = end(shared, dir);
    assert_eq!(
        actions,
        ["Park1", "LoseKept", "ReleaseIf", "Fresh2", "Park2"]
    );
}

/// Release called while attempt 1's turn is still running and nobody interrupted it: release refuses at once without
/// waiting, the caller stops s1 with its turn, and the next turn starts its own process.
#[tokio::test]
async fn fv_trace_a_turn_still_running_is_never_parked() {
    let (dir, env, keeper, th, _, shared) =
        begin_with("fv-codex-running", "turn-running", "LONG", None).await;
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    let release = std::pin::pin!(s1.release(Some(&th), None, &lost));
    match poll_once(release) {
        Poll::Ready(parked) => assert!(!parked, "a process with a running turn went to the keeper"),
        Poll::Pending => panic!("release waited for a turn nobody interrupted"),
    }
    step(&shared, "Refuse1", |w| w.pc1 = "stopping");
    assert_eq!(keeper.count(), 0);
    s1.finish_turn().await;
    step(&shared, "Stop1", |w| w.pc1 = "done");
    assert!(!s1.alive());
    let s2 = fresh_run_park(&shared, &env, &keeper, &th).await;
    s2.finish_turn().await;
    let actions = end(shared, dir);
    assert_eq!(actions, ["Refuse1", "Stop1", "Fresh2", "Park2"]);
}

/// A Stop interrupted attempt 1's turn and Codex ends it 0.5 s later, while release waits: it parks s1 only once the
/// turn has ended (TurnEnds1 falls inside release, unrecorded), and the next turn takes it.
#[tokio::test]
async fn fv_trace_an_interrupted_turn_is_parked_once_it_ends() {
    let (dir, env, keeper, th, turn, shared) = begin_with(
        "fv-codex-interrupt-ends",
        "interrupt-ends",
        "LONG",
        Some("FAKE_INTERRUPT_LATE"),
    )
    .await;
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    s1.interrupt(&th, &turn).await.unwrap();
    step(&shared, "Interrupt1", |_| {});
    assert_eq!(
        shared.lock().unwrap().1.last()["turn1"],
        "interrupted",
        "the turn ended before release was called"
    );
    after_park(&shared, |shared| {
        Box::pin(async move {
            let w = &shared.lock().unwrap().0;
            assert!(!w.s1.turn_running(&w.th), "parked with its turn running");
        })
    });
    let mut release = std::pin::pin!(s1.release(Some(&th), None, &lost));
    assert!(
        poll_once(release.as_mut()).is_pending(),
        "release did not wait for the interrupted turn"
    );
    // Only now, with release waiting, does Codex end the turn.
    std::fs::write(dir.join("go"), "").unwrap();
    assert!(release.await);
    step(&shared, "ReleaseIf", |w| w.pc1 = "done");
    let (next, kept) = take_run_park(&shared, &env, &keeper, &th).await;
    assert!(kept.alive() && keeper.count() == 1);
    drop((next, kept));
    let actions = end(shared, dir);
    assert_eq!(
        actions,
        ["Interrupt1", "Park1", "ReleaseIf", "Take2", "Park2"]
    );
}

/// A Stop interrupted attempt 1's turn and Codex never ends it: release gives up after INTERRUPT_WAIT, the caller stops
/// s1, and the next turn starts its own process.
#[tokio::test]
async fn fv_trace_an_interrupted_turn_that_never_ends_is_not_parked() {
    let (dir, env, keeper, th, turn, shared) = begin_with(
        "fv-codex-interrupt-timeout",
        "interrupt-timeout",
        "LONG",
        Some("FAKE_INTERRUPT_KEEPS"),
    )
    .await;
    let (s1, lost) = {
        let w = &shared.lock().unwrap().0;
        (w.s1.clone(), w.lost.clone())
    };
    s1.interrupt(&th, &turn).await.unwrap();
    step(&shared, "Interrupt1", |_| {});
    let asked = tokio::time::Instant::now();
    let mut release = std::pin::pin!(s1.release(Some(&th), None, &lost));
    assert!(
        poll_once(release.as_mut()).is_pending(),
        "release refused an interrupted turn without waiting for it"
    );
    assert!(
        !release.await,
        "a process whose turn never ended went to the keeper"
    );
    assert!(asked.elapsed() >= crate::keeper::INTERRUPT_WAIT);
    step(&shared, "GiveUp1", |w| w.pc1 = "stopping");
    assert_eq!(keeper.count(), 0);
    s1.finish_turn().await;
    step(&shared, "Stop1", |w| w.pc1 = "done");
    assert!(!s1.alive());
    let s2 = fresh_run_park(&shared, &env, &keeper, &th).await;
    s2.finish_turn().await;
    let actions = end(shared, dir);
    assert_eq!(
        actions,
        ["Interrupt1", "GiveUp1", "Stop1", "Fresh2", "Park2"]
    );
}
