//! formal/AcpHostLifecycle.tla against the real AcpHost: configure (start_thread), stop, interrupt and the cancel
//! timer's give_up_on and retire, on the test's acme agent (crate::fv_trace).
//!
//! Processes are named p1, p2, ... in the order the agent's life file says they started. What each model variable is
//! read from: `child` from the host's tracked process (its pid is the one in the newest thread's session id); `live`
//! from which of those pids still exist; `group` from which of their process groups still have a member (kill(-pgid,
//! 0)); `used` from the life file; `retiring` from the tracked process's flag; `cfg` from which start_thread calls have
//! returned; `turnA`, `timerA` and `turnB` from the turn events and the cancel timer's gate. `lock` is free at every
//! observation.
//!
//! configure() checks for a process and spawns one in a single call, and stop() signals the group and reaps in a single
//! call: each run is checked with `everystate conform -hidden N` (scripts/check_formal.py RUST_TRACES) so the model's
//! CfgCheck and KillGroup may happen unobserved just before the CfgSpawn or End they belong to.

use super::*;
use crate::fv_trace::Trace;

const MODEL: &str = "AcpHostLifecycle";

/// Where the schedule is, beside what the host and the processes show.
struct Seen {
    life: std::path::PathBuf,
    /// The pid of the process serving the newest thread.
    current: Option<i32>,
    cfg: [&'static str; 2],
    turn_a: &'static str,
    timer_a: bool,
    turn_b: &'static str,
}

impl Seen {
    fn new(life: std::path::PathBuf) -> Seen {
        Seen {
            life,
            current: None,
            cfg: ["idle", "idle"],
            turn_a: "running",
            timer_a: false,
            turn_b: "none",
        }
    }

    fn started(&self) -> Vec<i32> {
        std::fs::read_to_string(&self.life)
            .unwrap_or_default()
            .lines()
            .filter_map(|l| l.strip_prefix("start ")?.trim().parse().ok())
            .collect()
    }

    fn thread(&mut self, thread: &str) {
        self.current = Some(pid_of(thread).parse().unwrap());
    }
}

fn group_alive(pid: i32) -> bool {
    unsafe { libc::kill(-pid, 0) == 0 }
}

/// What a stop or a retire leaves takes a moment to be reaped: wait (up to 10 s) until nothing but the tracked process
/// and its group is left running, so an observation is of the settled state. One that never settles is observed as it
/// is, and the run then fails.
async fn settle(host: &AcpHost, seen: &Seen) {
    for _ in 0..200 {
        let tracked = host
            .0
            .child
            .lock()
            .unwrap()
            .is_some()
            .then_some(seen.current)
            .flatten();
        if seen
            .started()
            .iter()
            .all(|&p| Some(p) == tracked || (!exists(p) && !group_alive(p)))
        {
            return;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

fn observe(host: &AcpHost, seen: &Seen, turns: bool) -> Value {
    let pids = seen.started();
    let name = |pid: i32| {
        let at = pids
            .iter()
            .position(|&p| p == pid)
            .expect("a process the life file names");
        format!("p{}", at + 1)
    };
    let names = |keep: &dyn Fn(i32) -> bool| -> Vec<String> {
        pids.iter()
            .copied()
            .filter(|&p| keep(p))
            .map(name)
            .collect()
    };
    let retiring = host
        .0
        .child
        .lock()
        .unwrap()
        .as_ref()
        .map(|r| r.retiring.load(Ordering::SeqCst));
    let child = match retiring {
        None => "none".to_string(),
        Some(_) => name(seen.current.expect("a tracked process serves a thread")),
    };
    let mut state = json!({
        "cfg": {"c1": seen.cfg[0], "c2": seen.cfg[1]},
        "lock": "none",
        "child": child,
        "retiring": retiring.unwrap_or(false),
        "live": names(&exists),
        "group": names(&group_alive),
        "used": names(&|_| true),
        "turnA": seen.turn_a,
        "timerA": seen.timer_a,
        "turnB": seen.turn_b,
    });
    if !turns {
        for key in ["turnA", "timerA", "turnB"] {
            state.as_object_mut().unwrap().remove(key);
        }
    }
    state
}

struct Rig {
    fake: Fake,
    host: AcpHost,
    rx: mpsc::UnboundedReceiver<Value>,
    settings: Settings,
    seen: Seen,
}

fn rig(cancel_timeout: Option<Duration>) -> Rig {
    let fake = Fake::new();
    let (tx, rx) = mpsc::unbounded_channel();
    let mut spec = acme("load", "turn");
    if let Some(timeout) = cancel_timeout {
        spec.cancel_timeout = timeout;
    }
    let host = AcpHost::new("acme", "acme", &fake.program, spec, tx);
    let life = fake.dir.join("life");
    let settings = settings(
        &fake,
        fake.env("{}", &[("FAKE_LIFE", &life.display().to_string())]),
    );
    Rig {
        host,
        rx,
        settings,
        seen: Seen::new(life),
        fake,
    }
}

impl Rig {
    fn trace(&self, run: &'static str) -> Trace {
        Trace::new(MODEL, run, observe(&self.host, &self.seen, true))
    }

    fn step(&self, trace: &mut Trace, action: &str, params: &[&str], turns: bool) {
        trace.step(action, params, observe(&self.host, &self.seen, turns));
    }

    /// The agent has started the child a "spawn" turn asks for.
    async fn spawned(&self) {
        let by = tokio::time::Instant::now() + Duration::from_secs(10);
        while !std::fs::read_to_string(&self.seen.life)
            .unwrap_or_default()
            .contains("child ")
        {
            assert!(
                tokio::time::Instant::now() < by,
                "the agent started no child"
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    }

    /// stop(): the group is signalled and the process reaped (KillGroup, then End).
    async fn stop(&mut self, trace: &mut Trace) {
        self.host.stop().await;
        settle(&self.host, &self.seen).await;
        self.step(trace, "End", &[], false);
        let last = trace.last();
        assert_eq!(
            (&last["child"], &last["live"], &last["group"]),
            (&json!("none"), &json!([]), &json!([])),
            "the stop left a process or a member of its group running"
        );
    }
}

/// The lifecycle as it is meant to go: one start, a second thread on the same process, a turn that ends, the next
/// turn with a child of its own in the agent's group, and a stop that ends the agent and its child.
#[tokio::test]
async fn fv_trace_an_agent_starts_once_serves_its_turns_and_stops_with_its_group() {
    let mut r = rig(None);
    let mut trace = r.trace("normal");
    let a = r.host.start_thread("acme", &r.settings).await.unwrap();
    r.seen.thread(&a);
    r.seen.cfg[0] = "done";
    r.step(&mut trace, "CfgSpawn", &["c1"], true);
    let b = r.host.start_thread("acme", &r.settings).await.unwrap();
    assert_eq!(
        pid_of(&a),
        pid_of(&b),
        "the second thread reuses the process"
    );
    r.seen.cfg[1] = "done";
    r.step(&mut trace, "CfgCheck", &["c2"], true);
    r.host.start_turn(&a, "usage").await.unwrap();
    let events = until(&mut r.rx, &["turn_completed", "turn_failed"]).await;
    assert_eq!(events.last().unwrap()["status"], "completed");
    r.seen.turn_a = "done";
    r.step(&mut trace, "FinishA", &[], true);
    r.host.start_turn(&b, "ignore cancel, spawn").await.unwrap();
    r.spawned().await;
    r.seen.turn_b = "running";
    r.step(&mut trace, "StartB", &[], true);
    r.stop(&mut trace).await;
    assert_eq!(
        trace.actions(),
        ["CfgSpawn", "CfgCheck", "FinishA", "StartB", "End"]
    );
    trace.finish();
    drop(r.fake);
}

/// Two threads start at once on a host with no process: configure() is serialized, so one process starts and the
/// other thread goes on in it, never a second one beside it.
#[tokio::test]
async fn fv_trace_two_threads_started_at_once_share_one_agent() {
    let mut r = rig(None);
    let mut trace = r.trace("configure-race");
    let (a, b) = tokio::join!(
        r.host.start_thread("acme", &r.settings),
        r.host.start_thread("acme", &r.settings)
    );
    let (a, b) = (a.unwrap(), b.unwrap());
    assert_eq!(pid_of(&a), pid_of(&b), "two agents were started");
    assert_eq!(r.seen.started().len(), 1, "two agents were started");
    r.seen.thread(&a);
    r.seen.cfg = ["done", "done"];
    // Which caller took the lock first is not seen: the last step is the other's check, finding the process there.
    r.step(&mut trace, "CfgCheck", &[], true);
    r.stop(&mut trace).await;
    trace.finish();
    drop(r.fake);
}

/// The race the model found: turn A is cancelled and the agent answers, turn B starts on the same agent, and then
/// A's cancel timer comes due. It must leave the healthy agent and turn B alone.
#[tokio::test]
async fn fv_trace_a_cancel_timer_due_after_its_turn_ended_never_drops_the_next_turn() {
    let mut r = rig(Some(Duration::from_secs(1)));
    let mut trace = r.trace("cancel-answered");
    let a = r.host.start_thread("acme", &r.settings).await.unwrap();
    r.seen.thread(&a);
    r.seen.cfg[0] = "done";
    r.step(&mut trace, "CfgSpawn", &["c1"], true);
    r.host.start_turn(&a, "wait").await.unwrap();
    let mut due = gate_give_ups();
    r.host.interrupt(&a).await.unwrap();
    r.seen.turn_a = "canceling";
    r.seen.timer_a = true;
    r.step(&mut trace, "CancelA", &[], true);
    let events = until(&mut r.rx, &["turn_completed", "turn_failed"]).await;
    assert_eq!(events.last().unwrap()["status"], "interrupted");
    r.seen.turn_a = "done";
    r.step(&mut trace, "FinishA", &[], true);
    r.host.start_turn(&a, "wait").await.unwrap();
    r.seen.turn_b = "running";
    r.step(&mut trace, "StartB", &[], true);
    give_up(&mut due, &mut Vec::new(), &a).await;
    GIVE_UP_GATE.with(|g| g.borrow_mut().take());
    r.seen.timer_a = false;
    let ended: Vec<Value> = std::iter::from_fn(|| r.rx.try_recv().ok())
        .filter(|e| e["kind"] == "turn_completed" || e["kind"] == "turn_failed")
        .collect();
    if !ended.is_empty() || r.host.active_turn(&a).is_none() {
        r.seen.turn_b = "dropped";
    }
    r.step(&mut trace, "TimerA", &[], true);
    assert_eq!(
        trace.last()["turnB"],
        "running",
        "the cancel timer dropped turn B: {ended:?}"
    );
    assert_eq!(
        trace.last()["retiring"],
        false,
        "the cancel timer stopped a healthy agent"
    );
    r.stop(&mut trace).await;
    assert_eq!(
        trace.actions(),
        ["CfgSpawn", "CancelA", "FinishA", "StartB", "TimerA", "End"]
    );
    trace.finish();
    drop(r.fake);
}

/// A cancelled turn the agent never ends: its timer retires the agent, which is stopped with what it started, and the
/// next thread starts a new agent only once the old one is gone.
#[tokio::test]
async fn fv_trace_a_stuck_agent_is_retired_with_its_group_before_the_next_one_starts() {
    let mut r = rig(Some(Duration::from_secs(1)));
    let mut trace = r.trace("cancel-stuck");
    let a = r.host.start_thread("acme", &r.settings).await.unwrap();
    r.seen.thread(&a);
    r.seen.cfg[0] = "done";
    r.step(&mut trace, "CfgSpawn", &["c1"], true);
    let turn = r.host.start_turn(&a, "ignore cancel, spawn").await.unwrap();
    r.spawned().await;
    let mut due = gate_give_ups();
    r.host.interrupt(&a).await.unwrap();
    r.seen.turn_a = "canceling";
    r.seen.timer_a = true;
    r.step(&mut trace, "CancelA", &[], true);
    give_up(&mut due, &mut Vec::new(), &a).await;
    GIVE_UP_GATE.with(|g| g.borrow_mut().take());
    r.seen.timer_a = false;
    let by = tokio::time::Instant::now() + Duration::from_secs(20);
    while r.host.0.child.lock().unwrap().is_some() {
        assert!(
            tokio::time::Instant::now() < by,
            "the retired agent was never reaped"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    settle(&r.host, &r.seen).await;
    // TimerA marked and signalled it, Reap dropped it. The timer ended turn A itself (the model leaves that to FinishA).
    let events = until(&mut r.rx, &["turn_completed", "turn_failed"]).await;
    let end = events.last().unwrap();
    assert_eq!(
        (&end["kind"], &end["turn_id"], &end["status"]),
        (
            &json!("turn_completed"),
            &json!(turn),
            &json!("interrupted")
        ),
        "the retire did not end the stuck turn as interrupted: {events:?}"
    );
    let mut seen = observe(&r.host, &r.seen, true);
    seen.as_object_mut().unwrap().remove("turnA");
    trace.step("Reap", &[], seen);
    assert_eq!(
        (&trace.last()["live"], &trace.last()["group"]),
        (&json!([]), &json!([])),
        "the retired agent or its child outlived the retire"
    );
    let b = r.host.start_thread("acme", &r.settings).await.unwrap();
    assert_ne!(pid_of(&a), pid_of(&b), "the retired agent was reused");
    r.seen.thread(&b);
    r.seen.cfg[1] = "done";
    r.step(&mut trace, "CfgSpawn", &["c2"], false);
    r.stop(&mut trace).await;
    assert_eq!(
        trace.actions(),
        ["CfgSpawn", "CancelA", "Reap", "CfgSpawn", "End"]
    );
    trace.finish();
    drop(r.fake);
}
