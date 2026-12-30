use super::conversation::{REPLY_CHARS, REPLY_CUT};
use super::meter::MAX_REQUESTS;
use super::start::{
    allocates_at_spawn, claude_cold_start, cold_sign_in, CodexStart, KEEP_GRANT_FOR,
    START_WAIT_TRIES,
};
use super::*;
use std::cell::RefCell;
use std::collections::{BTreeMap, VecDeque};
use std::future::Future;
use std::path::PathBuf;
use tokio::sync::mpsc::unbounded_channel;

thread_local! {
    pub(super) static MEMORY_OVERRIDE: std::cell::Cell<Option<f64>> = const { std::cell::Cell::new(None) };
    pub(super) static MEMORY_RISES_AFTER_ALLOCATION: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    pub(super) static RENEW_EVERY: RefCell<Option<Duration>> = const { RefCell::new(None) };
    pub(super) static GRACE_OVERRIDE: std::cell::Cell<Option<Duration>> = const { std::cell::Cell::new(None) };
    pub(super) static RUN_CLOCK: RefCell<VecDeque<Instant>> = const { RefCell::new(VecDeque::new()) };
    pub(super) static RUN_RELAY: RefCell<Option<crate::gateway_relay::Relay>> = const { RefCell::new(None) };
    pub(super) static HOST_COMMAND: RefCell<Option<Vec<String>>> = const { RefCell::new(None) };
    pub(super) static HOST_COMMANDS: RefCell<std::collections::HashMap<String, Vec<String>>> = RefCell::new(std::collections::HashMap::new());
    pub(super) static THREAD_UPDATES: std::cell::Cell<Option<bool>> = const { std::cell::Cell::new(None) };
    pub(super) static SOURCE_CONTINUE: std::cell::Cell<Option<bool>> = const { std::cell::Cell::new(None) };
    pub(super) static CAPACITY_CONTINUE: std::cell::Cell<Option<bool>> = const { std::cell::Cell::new(None) };
    pub(super) static HOST_CLAUDE: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    pub(super) static KEEP_CLAUDE: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    pub(super) static RUN_SESSION: std::cell::Cell<Option<bool>> = const { std::cell::Cell::new(None) };
    pub(super) static HOST_CODEX: RefCell<Option<Env>> = const { RefCell::new(None) };
    /// A turn that went on in a kept Codex app-server kills it once the hub has started the turn.
    pub(super) static KILL_KEPT: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    /// The next turn panics once its harness is up.
    static PANICS: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    /// The runner dies once the hub has the next result, before anything that comes after it.
    static DIES_OWING: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    /// Set: the next turn dies once its harness is done, before its commits are looked through.
    static DIES_UNCHECKED: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    /// What the recording server answers next to a request whose path ends so, in order, in place of its own answer.
    static HUB_SAYS: RefCell<Vec<(&'static str, &'static str, Value)>> = const { RefCell::new(vec![]) };
}

fn hub_says(route: &'static str, status: &'static str, answer: Value) {
    HUB_SAYS.with(|says| says.borrow_mut().push((route, status, answer)));
}

/// The hub is restarting for the next `requests` whose path ends in `route`.
fn hub_away(route: &'static str, requests: usize) {
    for _ in 0..requests {
        hub_says(route, "503 Service Unavailable", Value::Null);
    }
}

/// The runner dies here, before it looked through what the turn committed, when DIES_UNCHECKED says so.
pub(super) fn dies_unchecked() {
    let dies = DIES_UNCHECKED.with(|dies| dies.take());
    assert!(!dies, "synthetic death before the check");
}

/// Whether the runner dies here, as DIES_OWING says.
pub(super) fn dies_owing() -> bool {
    DIES_OWING.with(|dies| dies.take())
}

/// Kill the kept app-server `h` went on in, and wait until it has gone, when KILL_KEPT says so. Panic when PANICS does.
pub(super) async fn kill_kept_at(h: &Host) {
    assert!(!PANICS.with(|panics| panics.take()), "synthetic panic");
    if !KILL_KEPT.with(|at| at.get()) {
        return;
    }
    if let Host::Codex(c) = h {
        if c.warm() {
            c.die().await;
        }
    }
}

struct RunControls;

impl Drop for RunControls {
    fn drop(&mut self) {
        crate::sessions::WORKTREE_WAIT.with(|v| v.set(None));
        RENEW_EVERY.with(|v| v.borrow_mut().take());
        GRACE_OVERRIDE.with(|v| v.set(None));
        RUN_CLOCK.with(|clock| clock.borrow_mut().clear());
        RUN_RELAY.with(|relay| relay.borrow_mut().take());
        HOST_COMMAND.with(|command| command.borrow_mut().take());
        HOST_COMMANDS.with(|commands| commands.borrow_mut().clear());
        crate::fallback::TEST_CHOICES.with(|c| c.borrow_mut().take());
        THREAD_UPDATES.with(|on| on.set(None));
        CAPACITY_CONTINUE.with(|on| on.set(None));
        SOURCE_CONTINUE.with(|on| on.set(None));
        HOST_CLAUDE.with(|claude| claude.set(false));
        KEEP_CLAUDE.with(|keep| keep.set(false));
        RUN_SESSION.with(|on| on.set(None));
        HOST_CODEX.with(|env| env.borrow_mut().take());
        KILL_KEPT.with(|at| at.set(false));
        PANICS.with(|panics| panics.set(false));
        DIES_OWING.with(|dies| dies.set(false));
        DIES_UNCHECKED.with(|dies| dies.set(false));
        HUB_SAYS.with(|says| says.borrow_mut().clear());
        MEMORY_RISES_AFTER_ALLOCATION.with(|on| on.set(false));
        MEMORY_OVERRIDE.with(|reading| reading.set(None));
        hosts::TEST_STARTS.with(|starts| starts.set(0));
        crate::follow::OWN.with(|own| own.set(None));
        crate::relays::PAUSED.with(|paused| paused.set(false));
    }
}

/// A private operator HOME for this test's turns (crate::env::tests::OPERATOR_HOME), holding a Claude login that
/// is warm until 2100 or already expired, so whether a turn takes the cold sign-in path (profiles::claude_token_cold)
/// is the test's choice, never the developer's own login. Restores the real HOME and removes the folder when dropped.
struct PrivateHome(PathBuf);

impl PrivateHome {
    fn claude(warm: bool) -> Self {
        let home = std::env::temp_dir().join(format!(
            "tico-private-home-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(home.join(".claude")).unwrap();
        let expires_ms: u64 = if warm { 4_102_444_800_000 } else { 1_000 };
        std::fs::write(
            home.join(".claude/.credentials.json"),
            json!({"claudeAiOauth": {"accessToken": "synthetic", "expiresAt": expires_ms}})
                .to_string(),
        )
        .unwrap();
        crate::env::tests::OPERATOR_HOME.with(|h| *h.borrow_mut() = Some(home.clone()));
        assert_eq!(crate::profiles::claude_token_cold(None), !warm);
        PrivateHome(home)
    }
}

#[test]
fn a_turn_a_plan_signs_in_skips_the_cold_sign_in_path() {
    let stale = PrivateHome::claude(false);
    // The computer's own Claude login is stale: a turn on it waits its turn to renew it.
    assert!(cold_sign_in("claude", None, false));
    // A turn signed in by a company plan never reads that login, so the stale file holds it up for nothing.
    assert!(!cold_sign_in("claude", None, true));
    drop(stale);
    let _warm = PrivateHome::claude(true);
    assert!(!cold_sign_in("claude", None, false));
    // Other runtimes renew nothing on a first call.
    assert!(!cold_sign_in("codex", None, false));
}

impl Drop for PrivateHome {
    fn drop(&mut self) {
        crate::env::tests::OPERATOR_HOME.with(|h| h.borrow_mut().take());
        std::fs::remove_dir_all(&self.0).ok();
    }
}

#[test]
fn make_page_uses_its_own_provider_session() {
    let mut turn = json!({"id": "a1", "bot": "assistant", "config": {"session": "bot"},
        "conversation": {"id": "personal", "root_id": "personal", "audience_class": "private"},
        "make_page": {"task": {"id": "t1"}}});
    assert_eq!(session_key(&turn), "make-page:a1");
    assert!(stateless_chat(&turn));
    turn["id"] = json!("a2");
    assert_eq!(session_key(&turn), "make-page:a2");
    turn.as_object_mut().unwrap().remove("make_page");
    assert_eq!(session_key(&turn), "root:personal:private");
    assert!(!stateless_chat(&turn));
}

#[test]
fn the_shared_bot_thread_moves_with_the_bots_epoch_and_any_other_with_its_conversations() {
    let attempt =
        json!({"conversation": {"id": "c-ben"}, "session_epoch": 0, "bot_session_epoch": 3});
    // Ana's Clear moved the bot's epoch: Ben's turn on the shared thread sees it, though his own chat never moved.
    assert_eq!(clear_epoch(&attempt, "bot"), Some((String::new(), 3)));
    assert_eq!(
        clear_epoch(&attempt, "conversation:c-ben"),
        Some(("c-ben".into(), 0))
    );
    assert_eq!(clear_epoch(&attempt, "task:t1"), Some(("c-ben".into(), 0)));
    // A Hub from before either field: today's resume.
    assert_eq!(
        clear_epoch(&json!({"conversation": {"id": "c-ben"}}), "bot"),
        None
    );
}

#[test]
fn a_reply_longer_than_the_hub_takes_is_cut_to_what_it_takes() {
    let fits = "é".repeat(REPLY_CHARS);
    assert_eq!(postable(&fits), fits);
    let cut = postable(&format!("{fits}é")).into_owned();
    assert_eq!(cut.chars().count(), REPLY_CHARS);
    assert!(cut.starts_with("éé") && cut.ends_with(REPLY_CUT));
}

#[test]
fn a_reply_to_a_sub_thread_message_goes_under_that_message() {
    // A conversation that is a sub-thread names the message it sits under; the main thread names none.
    let sub =
        json!({"conversation": {"id": "c2", "parent_message_id": "m1"}, "message": {"id": "m2"}});
    assert_eq!(reply_parent(&sub), Some("m1".into()));
    assert_eq!(
        reply_parent(&json!({"conversation": {"id": "c1", "parent_message_id": ""}})),
        None
    );
    // A Hub from before sub-threads sends no field at all: the reply stays in the main thread, as it always did.
    assert_eq!(reply_parent(&json!({"conversation": {"id": "c1"}})), None);
}

#[test]
fn a_completions_parent_is_only_ever_echoed_from_the_claim() {
    // The claim's message names the parent (contracts/runner/wire.json): that is what goes back.
    let claimed =
        json!({"message": {"id": "m2", "parent_message_id": "m1"}, "conversation": {"id": "c2"}});
    assert_eq!(reply_parent(&claimed), Some("m1".into()));
    // Nothing the turn produced can name one: a parent in the message's refs, the body or a reply-like field is
    // not the claim's, and an older Hub's claim (no parent anywhere) never sends the field.
    let crafted = json!({"message": {"id": "m2", "body": "parent_message_id: m9", "refs": {"parent_message_id": "m9"}},
                         "conversation": {"id": "c1"}, "reply": {"parent_message_id": "m9"}});
    assert_eq!(reply_parent(&crafted), None);
}

#[test]
fn a_chat_clear_resets_its_root_session_and_its_sub_threads_and_not_the_bots_shared_thread() {
    // A Clear moves the chat's own epoch (session_epoch), not the bot's (bot_session_epoch stays 0).
    let turn = |conversation: Value| {
        json!({"bot": "ops", "config": {}, "conversation": conversation,
                                             "session_epoch": 1, "bot_session_epoch": 0})
    };
    let root = turn(json!({"id": "r1", "root_id": "r1", "audience_class": "private"}));
    let key = session_key(&root);
    assert_eq!(key, "root:r1:private");
    assert_eq!(
        clear_epoch(&root, &key),
        Some(("r1".into(), 1)),
        "the root key resets on the chat's own epoch"
    );
    // A sub-thread's turn continues the root's session and is recorded against the root, with the root's epoch.
    let sub = turn(
        json!({"id": "s1", "root_id": "r1", "parent_message_id": "m1", "audience_class": "private"}),
    );
    assert_eq!(session_key(&sub), key);
    assert_eq!(
        clear_epoch(&sub, &session_key(&sub)),
        Some(("r1".into(), 1))
    );
    // The bot-wide epoch still governs only the shared threads.
    assert_eq!(clear_epoch(&root, "public"), Some((String::new(), 0)));

    // Through the runner's own state: a moved chat epoch drops the root session's saved thread, and only it.
    let dir =
        std::env::temp_dir().join(format!("tico-root-clear-{}", uuid::Uuid::new_v4().simple()));
    let state = crate::state::State::open(&dir.join("state")).unwrap();
    state
        .save_session("ops", "root:r1:private", "claude", "old-thread")
        .unwrap();
    state
        .save_session("ops", "root:r2:private", "claude", "other-thread")
        .unwrap();
    state
        .save_session("ops", "public", "claude", "public-thread")
        .unwrap();
    assert!(
        !state
            .epoch_moved("ops", "r1", "root:r1:private", 0)
            .unwrap(),
        "first seen at 0: resumes"
    );
    assert!(
        state
            .epoch_moved("ops", "r1", "root:r1:private", 1)
            .unwrap(),
        "the Clear moved it"
    );
    assert_eq!(
        state.session("ops", "root:r1:private", "claude").unwrap(),
        None
    );
    assert_eq!(
        state
            .session("ops", "root:r2:private", "claude")
            .unwrap()
            .as_deref(),
        Some("other-thread")
    );
    assert_eq!(
        state.session("ops", "public", "claude").unwrap().as_deref(),
        Some("public-thread")
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn session_keys_follow_clients_sessions() {
    let a = |config: Value, task: Value| json!({"bot": "ops", "config": config, "task": task, "conversation": {"id": "c1"}});
    assert_eq!(session_key(&a(json!({}), Value::Null)), "bot");
    assert_eq!(
        session_key(&a(json!({}), json!({"id": "t1", "session_task_id": "t0"}))),
        "task:t0"
    );
    assert_eq!(
        session_key(&a(json!({"session": "bot"}), json!({"id": "t1"}))),
        "bot"
    );
    assert_eq!(
        session_key(&a(json!({"session": "task"}), Value::Null)),
        "conversation:c1"
    );
    let agent_ops = json!({"bot": "botops", "config": {}, "conversation": {"id": "c2"}});
    assert_eq!(session_key(&agent_ops), "conversation:c2");
    // A bot on `session: bot` keeps the bot thread for its chatless work, while a chat handed `session: task` keys
    // every follow-up on that chat alone.
    let manager_turn = |config: Value, conversation: &str| json!({"bot": "general-manager", "config": config, "task": null, "conversation": {"id": conversation}});
    assert_eq!(
        session_key(&manager_turn(json!({"session": "bot"}), "c-goals")),
        "bot"
    );
    assert_eq!(
        session_key(&manager_turn(json!({"session": "task"}), "c-owner")),
        "conversation:c-owner"
    );
}

#[test]
fn a_private_tasks_turns_on_session_bot_never_share_the_bots_shared_thread() {
    let turn = |task: Value, conversation: Value| {
        json!({"bot": "ops", "config": {"session": "bot"}, "task": task,
        "conversation": conversation, "session_epoch": 2, "bot_session_epoch": 7})
    };
    let public = json!({"id": "c-pub", "root_id": "r1", "audience_class": "public"});
    let private_room = json!({"id": "c-task", "root_id": "c-task", "audience_class": "private"});
    // A private task keeps its own session wherever its turn comes from, on a Hub with threads or an older one.
    for private in [json!(1), json!(true)] {
        assert_eq!(
            session_key(&turn(
                json!({"id": "t1", "private": private}),
                public.clone()
            )),
            "task:t1"
        );
        assert_eq!(
            session_key(&turn(
                json!({"id": "t1", "private": private}),
                json!({"id": "c1"})
            )),
            "task:t1"
        );
    }
    // A subtask worked in its root's session keys on the root, like any task session.
    assert_eq!(
        session_key(&turn(
            json!({"id": "t2", "session_task_id": "t1", "private": 1}),
            public.clone()
        )),
        "task:t1"
    );
    // A non-private task's turn in a private thread keeps its own session too; in a public one it shares the bot's.
    assert_eq!(
        session_key(&turn(json!({"id": "t3", "private": 0}), private_room)),
        "task:t3"
    );
    assert_eq!(
        session_key(&turn(json!({"id": "t3", "private": 0}), public.clone())),
        "bot"
    );
    assert_eq!(
        session_key(&turn(
            json!({"id": "t3", "private": false}),
            json!({"id": "c1"})
        )),
        "bot"
    );
    // Home and public chat stay on the shared threads.
    assert_eq!(session_key(&turn(Value::Null, public.clone())), "public");
    assert_eq!(session_key(&turn(Value::Null, json!({"id": "c1"}))), "bot");
    // The private task's session clears with its own thread, never with the bot-wide epoch.
    assert_eq!(
        clear_epoch(&turn(json!({"id": "t1", "private": 1}), public), "task:t1"),
        Some(("r1".into(), 2))
    );
    // A stateless bot already keys its tasks on themselves.
    let stateless = json!({"bot": "ops", "config": {"session": "bot", "stateless": true}, "task": {"id": "t4", "private": 0},
        "conversation": {"id": "c1"}});
    assert_eq!(session_key(&stateless), "task:t4");
}

#[test]
fn native_thread_turns_key_on_their_root_and_never_cross_audience_classes() {
    let turn = |config: Value, task: Value, class: &str| {
        json!({"bot": "ops", "config": config, "task": task,
        "conversation": {"id": "sub", "root_id": "r1", "audience_class": class}})
    };
    assert_eq!(
        session_key(&turn(json!({}), Value::Null, "public")),
        "root:r1:public"
    );
    assert_eq!(
        session_key(&turn(json!({}), Value::Null, "private")),
        "root:r1:private"
    );
    assert_eq!(
        session_key(&turn(json!({}), json!({"id": "t1"}), "private")),
        "task:t1"
    );
    assert_eq!(
        session_key(&turn(json!({"session": "task"}), Value::Null, "public")),
        "root:r1:public"
    );
    // `session: bot`: one public thread, never the old "bot" one; each private thread keeps its own.
    assert_eq!(
        session_key(&turn(json!({"session": "bot"}), Value::Null, "public")),
        "public"
    );
    assert_eq!(
        session_key(&turn(json!({"session": "bot"}), Value::Null, "private")),
        "root:r1:private"
    );
    assert_eq!(
        session_key(&turn(
            json!({"session": "bot"}),
            json!({"id": "t1"}),
            "public"
        )),
        "bot"
    );
    assert_eq!(
        session_key(&turn(
            json!({"session": "bot"}),
            json!({"id": "t1", "private": 0}),
            "public"
        )),
        "bot"
    );
    assert_eq!(
        adopted_key("root:r1:private"),
        Some("conversation:r1".into())
    );
    assert_eq!(
        (
            adopted_key("public"),
            adopted_key("bot"),
            adopted_key("task:t1")
        ),
        (None, None, None)
    );
    let epochs = json!({"conversation": {"id": "c"}, "session_epoch": 0, "bot_session_epoch": 4});
    assert_eq!(clear_epoch(&epochs, "public"), Some((String::new(), 4)));
    assert_eq!(
        crate::sessions::turn_lane(&turn(json!({}), Value::Null, "public")),
        "main"
    );
}

#[test]
fn a_stateless_chat_is_told_apart_by_its_task_not_its_session_key() {
    let turn = |config: Value, task: Value| json!({"bot": "rules-owner", "config": config, "task": task, "conversation": {"id": "c1"}});
    let stateless = json!({"stateless": true});
    let on_bot = json!({"stateless": true, "session": "bot"});
    // A chat message has no task: a new session each time, none saved, no process reused.
    assert!(stateless_chat(&turn(stateless, Value::Null)));
    assert!(stateless_chat(&turn(on_bot.clone(), Value::Null)));
    assert!(
        !stateless_chat(&turn(json!({}), Value::Null)),
        "an ordinary bot's chat is not stateless"
    );
    // A task turn is its own, even on `session: bot`, which keys every turn "bot": it never shares that thread.
    assert!(!stateless_chat(&turn(on_bot.clone(), json!({"id": "t1"}))));
    assert_eq!(
        session_key(&turn(on_bot.clone(), json!({"id": "t1"}))),
        "task:t1"
    );
    assert_eq!(session_key(&turn(on_bot, Value::Null)), "bot");
}

#[test]
fn replies_lose_local_links_and_billing_reads_the_sign_in() {
    assert_eq!(
        scrub_reply("see [the log](file:///tmp/x.log) and file:///etc/hosts."),
        "see the log and (a file on the runner's Mac)"
    );
    assert_eq!(
        billing_for("claude", "Signed in with claude.ai"),
        "subscription"
    );
    assert_eq!(
        billing_for("claude", "Signed in with ANTHROPIC_API_KEY"),
        "api"
    );
    assert_eq!(
        billing_for("codex", "Signed in with ChatGPT"),
        "subscription"
    );
    assert_eq!(billing_for("codex", "Signed in with an API key"), "api");
}

#[tokio::test]
async fn start_place_wait_releases_capacity_and_needs_an_atomic_grant() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":false,"waiting":"computer busy"}"#),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":false,"stop":true}"#),
    ])
    .await;
    let dir = std::env::temp_dir().join(format!(
        "tico-start-place-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "synthetic", "runner_id": "r1", "capacity": 1,
                               "projects_dir": dir.join("projects")})
        .to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    );
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    runner
        .active
        .lock()
        .unwrap()
        .extend(["a1".into(), "another-waiter".into()]);
    runner.places.lock().unwrap().insert("a1".into());
    runner
        .wait_before_start(&turn, &flags, "shared login")
        .await
        .unwrap();
    assert_eq!(runner.active.lock().unwrap().len(), 2);
    assert!(
        runner.places.lock().unwrap().is_empty(),
        "waiting workers hold no local place"
    );
    runner.wait_start_place(&turn, &flags).await.unwrap();
    assert!(runner.places.lock().unwrap().contains("a1"));
    runner
        .wait_before_start(&turn, &flags, "pre-start requirements")
        .await
        .unwrap();
    assert!(runner
        .wait_start_place(&turn, &flags)
        .await
        .unwrap_err()
        .text
        .contains("stop"));
    assert!(runner.places.lock().unwrap().is_empty());
    assert_eq!(seen.lock().unwrap().len(), 5);
    std::fs::remove_dir_all(dir).unwrap();
}

fn lease_runner(url: &str, name: &str) -> (Runner, std::path::PathBuf) {
    let dir = std::env::temp_dir().join(format!("tico-{name}-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "synthetic", "runner_id": "r1", "capacity": 1,
                               "projects_dir": dir.join("projects")})
        .to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    (
        Runner::new(
            config,
            client,
            crate::state::State::open(&dir.join("state")).unwrap(),
        ),
        dir,
    )
}

fn lease_flags() -> Flags {
    Flags {
        lost: AtomicBool::new(false),
        stopped: AtomicBool::new(false),
        ended: AtomicBool::new(false),
        stop_reason: Mutex::new(None),
        done: AtomicBool::new(false),
        harness_allocated: Arc::new(AtomicBool::new(false)),
        start_acknowledged: AtomicBool::new(false),
        granted: Mutex::new(None),
        done_notify: Notify::new(),
        deadline: Mutex::new(Instant::now() + Duration::from_secs(30)),
        tool_ran: std::sync::atomic::AtomicBool::new(false),
    }
}

#[tokio::test]
async fn a_kept_start_place_is_not_asked_for_again_until_it_is_given_back_or_old() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":true}"#),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"reserved":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "kept-place");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let asks = || seen.lock().unwrap().len();
    let flags = lease_flags();
    // Granted at its claim (`start_reserved`): no ask, and the local place is taken.
    *flags.granted.lock().unwrap() = Some(Instant::now());
    runner.keep_start_place(&turn, &flags).await.unwrap();
    assert_eq!(asks(), 0);
    assert!(runner.places.lock().unwrap().contains("a1"));
    // An ask before a harness allocation still asks.
    runner.wait_start_place(&turn, &flags).await.unwrap();
    assert_eq!(asks(), 1);
    // Given back (a wait before start): the next keep asks, and its grant is then kept.
    runner
        .wait_before_start(&turn, &flags, "pre-start requirements")
        .await
        .unwrap();
    assert_eq!(asks(), 2, "the wait is posted");
    assert!(flags.granted.lock().unwrap().is_none());
    runner.keep_start_place(&turn, &flags).await.unwrap();
    assert_eq!(asks(), 3);
    runner.keep_start_place(&turn, &flags).await.unwrap();
    assert_eq!(asks(), 3);
    // A grant older than KEEP_GRANT_FOR is asked for again.
    *flags.granted.lock().unwrap() = Some(Instant::now() - KEEP_GRANT_FOR);
    runner.keep_start_place(&turn, &flags).await.unwrap();
    assert_eq!(asks(), 4);
    // No grant at all (an older hub's claim): asked.
    let fresh = lease_flags();
    runner.keep_start_place(&turn, &fresh).await.unwrap();
    assert_eq!(asks(), 5);
    // A stop heard on the event stream ends the wait without an ask, kept place or not.
    fresh.stopped.store(true, Ordering::SeqCst);
    assert!(runner
        .keep_start_place(&turn, &fresh)
        .await
        .unwrap_err()
        .text
        .contains("stop"));
    assert_eq!(asks(), 5);
    // A hub with no start places (no start_reservation_seconds) is never asked.
    runner
        .keep_start_place(&json!({"id": "a2"}), &lease_flags())
        .await
        .unwrap();
    assert_eq!(asks(), 5);
    assert!(allocates_at_spawn("claude"));
    assert!(!allocates_at_spawn("antigravity"));
    assert!(!allocates_at_spawn("codex"));
    std::fs::remove_dir_all(dir).unwrap();
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn lazy_claude_checks_memory_after_waiting_for_cold_start_until_it_really_spawns() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = lease_runner(&url, "lazy-memory-admission");
    let attempt = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    let host = Host::Claude(crate::hosts::claude::ClaudeHost::new(
        "ops",
        vec!["/bin/true".into()],
        unbounded_channel().0,
    ));
    host.track_allocation(flags.harness_allocated.clone());
    host.start().await.unwrap();
    let thread = host
        .start_thread(
            "ops",
            &Settings {
                cwd: dir.display().to_string(),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    assert!(
        !flags.harness_allocated.load(Ordering::SeqCst),
        "start and thread preparation launch no Claude process"
    );
    let blocker = claude_cold_start().lock().await;
    let monitor = async {
        while !seen
            .lock()
            .unwrap()
            .iter()
            .any(|(_, _, body)| body["waiting"] == "shared login")
        {
            tokio::task::yield_now().await;
        }
        MEMORY_OVERRIDE.with(|reading| reading.set(Some(98.0)));
        drop(blocker);
        while !seen
            .lock()
            .unwrap()
            .iter()
            .any(|(_, _, body)| body["waiting"] == "computer busy: memory 98%")
        {
            tokio::task::yield_now().await;
        }
        assert!(!flags.harness_allocated.load(Ordering::SeqCst));
        MEMORY_OVERRIDE.with(|reading| reading.set(Some(79.0)));
    };
    let (guard, ()) = tokio::time::timeout(Duration::from_secs(10), async {
        tokio::join!(runner.wait_cold_start(&attempt, &flags), monitor)
    })
    .await
    .unwrap();
    drop(guard.unwrap());
    host.start_turn(&thread, "Next", None).await.unwrap();
    assert!(
        flags.harness_allocated.load(Ordering::SeqCst),
        "the successful process launch crosses admission"
    );
    assert!(runner
        .start_place_with_memory(&attempt, &flags, Some(98.0), "linux")
        .await
        .unwrap());
    runner
        .start_fallback(&attempt, &flags, &thread)
        .await
        .unwrap();
    assert!(seen
        .lock()
        .unwrap()
        .iter()
        .any(|(_, path, body)| path.ends_with("/started") && body["harness_allocated"] == true));
    host.stop().await;
    assert!(
        flags.harness_allocated.load(Ordering::SeqCst),
        "fallback retains this turn's allocation boundary"
    );
    server.abort();
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn planned_drain_resolves_the_in_flight_start_before_deciding_to_hand_back() {
    for (status, body) in [
        (200, r#"{"started":true}"#),
        (
            409,
            r#"{"error":{"code":"start_wait","detail":"No start place"}}"#,
        ),
    ] {
        let (url, _) = crate::client::tests::serve(vec![(status, body)]).await;
        let (runner, dir) = lease_runner(&url, "drain-start-ack");
        let aid = "a1";
        runner.state.record(&json!({"id": aid})).unwrap();
        runner.drain.register(aid);
        let flags = lease_flags();
        let started = json!({"thread_id": "t1"});
        let mut request = std::pin::pin!(runner.acknowledge_start(aid, &flags, &started, 0));
        // The HTTP request has begun, and this single-threaded test has yet to let the server answer.
        let first =
            std::future::poll_fn(|cx| std::task::Poll::Ready(request.as_mut().poll(cx))).await;
        assert!(first.is_pending());
        let now = Instant::now();
        runner.drain.begin(now);
        let result = request.await;
        let events = runner.state.pending(aid).unwrap();
        if status == 200 {
            assert!(result.unwrap());
            assert!(flags.start_acknowledged.load(Ordering::SeqCst));
            assert_eq!(runner.drain.due(aid, now), None);
            assert!(events.is_empty());
        } else {
            assert_eq!(result.unwrap_err().text, crate::drain::WAITING);
            assert!(!flags.start_acknowledged.load(Ordering::SeqCst));
            assert_eq!(events[0]["payload"]["planned_drain"], true);
        }
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[tokio::test]
async fn a_start_the_hub_did_not_answer_is_asked_again_as_the_same_request() {
    let (url, seen) = crate::client::tests::serve(vec![
        (503, "{}"),
        (200, r#"{"reserved":true}"#),
        (503, "{}"),
        (503, "{}"),
        (200, r#"{"started":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "start-unanswered");
    runner.state.record(&json!({"id": "a1"})).unwrap();
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    runner.wait_start_place(&turn, &flags).await.unwrap();
    assert!(runner
        .acknowledge_start("a1", &flags, &json!({"thread_id": "t1"}), 0)
        .await
        .unwrap());
    let asks: Vec<String> = seen.lock().unwrap()[2..].to_vec();
    assert_eq!(asks.len(), 3);
    for ask in &asks {
        let head = ask.to_ascii_lowercase();
        assert!(head.contains("idempotency-key: started:a1\r\n"), "{ask}");
        assert!(ask.ends_with(r#"{"thread_id":"t1"}"#), "{ask}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_lease_that_ends_while_the_hub_is_away_ends_the_start_as_that() {
    let (runner, dir) = lease_runner("http://127.0.0.1:1", "start-lease-ends");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    *flags.deadline.lock().unwrap() = Instant::now() + Duration::from_millis(100);
    let ended = runner.wait_start_place(&turn, &flags).await.unwrap_err();
    assert!(ended.text.starts_with("Lease expired"), "{}", ended.text);
    assert!(runner.places.lock().unwrap().is_empty());
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn acknowledged_unallocated_fallback_waits_only_on_local_memory() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":true}"#),
        (200, r#"{"started":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "acked-fallback-memory");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    runner
        .start_fallback(&turn, &flags, "thread1")
        .await
        .unwrap();
    assert!(flags.start_acknowledged.load(Ordering::SeqCst));
    assert!(!flags.harness_allocated.load(Ordering::SeqCst));
    assert!(!runner
        .start_place_with_memory(&turn, &flags, Some(98.0), "linux")
        .await
        .unwrap());
    assert!(!runner
        .start_place_with_memory(&turn, &flags, Some(82.0), "linux")
        .await
        .unwrap());
    assert!(runner
        .start_place_with_memory(&turn, &flags, Some(79.0), "linux")
        .await
        .unwrap());
    assert!(runner
        .start_place_with_memory(&turn, &flags, Some(98.0), "darwin")
        .await
        .unwrap());
    runner
        .start_fallback(&turn, &flags, "thread2")
        .await
        .unwrap();
    assert!(
        runner.places.lock().unwrap().contains("a1"),
        "an acknowledged turn keeps its running place"
    );
    assert_eq!(
        seen.lock().unwrap().len(),
        2,
        "no pre-start admission or duplicate acknowledgement after /started"
    );
    flags.stopped.store(true, Ordering::SeqCst);
    assert!(runner
        .start_place_with_memory(&turn, &flags, Some(79.0), "linux")
        .await
        .is_err());
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn memory_pressure_parks_a_granted_start_until_memory_recovers() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "memory-admission");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    runner.active.lock().unwrap().insert("a1".into());
    runner
        .places
        .lock()
        .unwrap()
        .extend(["a1".into(), "already-running".into()]);
    assert!(!runner
        .start_place_with_memory(&turn, &flags, Some(98.0), "linux")
        .await
        .unwrap());
    assert!(!runner.places.lock().unwrap().contains("a1"));
    assert!(
        runner.active.lock().unwrap().contains("a1"),
        "waiting keeps the delivery lease"
    );
    assert!(
        runner.places.lock().unwrap().contains("already-running"),
        "existing work keeps running"
    );
    assert!(!runner
        .start_place_with_memory(&turn, &flags, Some(82.0), "linux")
        .await
        .unwrap());
    runner.places.lock().unwrap().remove("already-running");
    assert!(runner
        .start_place_with_memory(&turn, &flags, Some(79.0), "linux")
        .await
        .unwrap());
    let requests = seen.lock().unwrap();
    assert_eq!(requests.len(), 3);
    assert!(
        requests[0].contains("computer busy: memory 98%")
            && requests[1].contains("computer busy: memory 82%")
    );
    assert!(
        !requests[2].contains("computer busy: memory"),
        "recovery asks for a fresh grant"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

/// Few Codex app-servers come up at once: a turn that waits for its turn among them starts nothing, a Stop ends its
/// wait, and one that takes too long to come up no longer keeps the next one waiting.
#[tokio::test]
async fn a_codex_start_waits_for_the_ones_coming_up_and_a_stop_ends_the_wait() {
    let (runner, dir) = lease_runner("http://127.0.0.1:9", "codex-starts");
    let turn = |n: usize| json!({"id": format!("a{n}")});
    let places = runner.codex_starts.available_permits();
    assert!(places >= 2);
    let mut up = vec![];
    for n in 0..places {
        up.push(
            runner
                .codex_start_place(&turn(n), &lease_flags())
                .await
                .unwrap(),
        );
    }
    let flags = lease_flags();
    let (next, stopped) = (turn(places), turn(places + 1));
    let waits = runner.codex_start_place(&next, &flags);
    tokio::pin!(waits);
    assert!(
        tokio::time::timeout(Duration::from_millis(50), &mut waits)
            .await
            .is_err(),
        "all are coming up"
    );
    let ended = lease_flags();
    let (end, ()) = tokio::join!(runner.codex_start_place(&stopped, &ended), async {
        tokio::time::sleep(Duration::from_millis(50)).await;
        ended.stopped.store(true, Ordering::SeqCst);
    });
    assert!(end
        .err()
        .expect("a Stop ends the wait")
        .text
        .contains("stop"));
    up.pop();
    let started = tokio::time::timeout(Duration::from_secs(5), waits)
        .await
        .expect("one came up, so the next one starts")
        .unwrap();
    drop((up, started));
    let all = tokio::time::timeout(
        Duration::from_secs(5),
        runner.codex_starts.acquire_many(places as u32),
    )
    .await
    .expect("every start gives its turn back")
    .unwrap();
    drop(all);

    let slow = CodexStart::hold(
        runner.codex_starts.clone().acquire_owned().await.unwrap(),
        Duration::from_millis(20),
    );
    let all = tokio::time::timeout(
        Duration::from_secs(5),
        runner.codex_starts.acquire_many(places as u32),
    )
    .await
    .expect("a slow start stops holding the others")
    .unwrap();
    drop(all);
    drop(slow);
    std::fs::remove_dir_all(dir).unwrap();
}

/// The hub's grant is not renewed, so a turn that waits long for its turn to start Codex gives its place back, and asks
/// again before it starts.
#[tokio::test]
async fn a_codex_start_that_waits_long_gives_its_place_back_and_asks_again() {
    let reserved = (200, r#"{"reserved":true}"#);
    let (url, seen) =
        crate::client::tests::serve(vec![reserved, (200, r#"{"reserved":false}"#), reserved]).await;
    let (runner, dir) = lease_runner(&url, "codex-long-wait");
    let places = runner.codex_starts.available_permits() as u32;
    let all = runner.codex_starts.acquire_many(places).await.unwrap();
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    let (started, ()) = tokio::join!(runner.codex_start_place(&turn, &flags), async {
        while seen.lock().unwrap().len() < 2 {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert!(!runner.places.lock().unwrap().contains("a1"));
        assert!(flags.granted.lock().unwrap().is_none());
        drop(all);
    });
    drop(started.unwrap());
    let seen = seen.lock().unwrap().clone();
    assert_eq!(seen.len(), 3);
    assert!(seen[1].contains("pre-start requirements"));
    assert!(runner.places.lock().unwrap().contains("a1"));
    assert!(flags.granted.lock().unwrap().is_some());
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_burst_counts_the_memory_of_turns_that_just_started() {
    let reserved = (200, r#"{"reserved":true}"#);
    let waiting = (200, r#"{"reserved":false}"#);
    let mut answers = vec![reserved; 5];
    answers.extend([waiting, waiting, reserved, reserved]);
    let (url, seen) = crate::client::tests::serve(answers).await;
    let (runner, dir) = lease_runner(&url, "memory-burst");
    runner.turn_limit.store(64, Ordering::SeqCst);
    let turn = |n: usize| json!({"id": format!("a{n}"), "start_reservation_seconds": 180});
    let flags = lease_flags();
    // 2 GB, 5% in use, each turn growing to 300 MB: no reading shows any of them yet.
    for n in 0..5 {
        assert!(runner
            .start_place_with_turns_of(&turn(n), &flags, 5.0, 14.65)
            .await
            .unwrap());
    }
    for memory in [5.0, 78.0] {
        assert!(!runner
            .start_place_with_turns_of(&turn(5), &flags, memory, 14.65)
            .await
            .unwrap());
        assert!(!runner.places.lock().unwrap().contains("a5"));
    }
    assert!(seen.lock().unwrap()[5].contains("computer busy: memory 93%"));
    for ended in ["a0", "a1"] {
        runner.places.lock().unwrap().remove(ended);
    }
    assert!(
        runner
            .start_place_with_turns_of(&turn(5), &flags, 49.0, 14.65)
            .await
            .unwrap(),
        "a waiting turn starts once others have ended"
    );
    runner.places.lock().unwrap().clear();
    assert!(
        runner
            .start_place_with_turns_of(&turn(6), &flags, 79.0, 29.3)
            .await
            .unwrap(),
        "one turn alone starts on the smallest computer"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_full_slice_holds_a_turn_only_while_another_has_a_place() {
    let reserved = (200, r#"{"reserved":true}"#);
    let waiting = (200, r#"{"reserved":false}"#);
    let answers = vec![reserved, waiting, waiting, reserved, waiting];
    let (url, seen) = crate::client::tests::serve(answers).await;
    let (runner, dir) = lease_runner(&url, "slice-memory");
    runner.turn_limit.store(64, Ordering::SeqCst);
    let turn = |id: &str| json!({"id": id, "start_reservation_seconds": 180});
    let flags = lease_flags();
    assert!(
        runner
            .start_place_in_slice(&turn("a1"), &flags, 90.0)
            .await
            .unwrap(),
        "a job that fills the slice does not keep a lone turn waiting"
    );
    for next in ["a2", "a3"] {
        assert!(
            !runner
                .start_place_in_slice(&turn(next), &flags, 90.0)
                .await
                .unwrap(),
            "the first start is counted before the next one asks"
        );
    }
    assert!(seen.lock().unwrap()[1].contains("computer busy: memory 92%"));
    runner.places.lock().unwrap().remove("a1");
    assert!(runner
        .start_place_in_slice(&turn("a2"), &flags, 90.0)
        .await
        .unwrap());
    runner.places.lock().unwrap().clear();
    assert!(
        !runner
            .start_place_with_turns_of(&turn("a3"), &flags, 90.0, 1.0)
            .await
            .unwrap(),
        "a full computer holds a lone turn too"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn memory_pressure_holds_legacy_starts_and_a_stop_still_wins() {
    let (runner, dir) = lease_runner("http://127.0.0.1:9", "legacy-memory-admission");
    let turn = json!({"id": "a1"});
    let flags = lease_flags();
    assert!(!runner
        .start_place_with_memory(&turn, &flags, Some(85.0), "linux")
        .await
        .unwrap());
    assert!(!runner
        .start_place_with_memory(&turn, &flags, Some(80.0), "linux")
        .await
        .unwrap());
    assert!(runner
        .start_place_with_memory(&turn, &flags, Some(79.9), "linux")
        .await
        .unwrap());
    assert!(
        runner
            .start_place_with_memory(&turn, &flags, None, "linux")
            .await
            .unwrap(),
        "unknown memory is not invented"
    );
    flags.stopped.store(true, Ordering::SeqCst);
    assert!(runner
        .start_place_with_memory(&turn, &flags, Some(98.0), "linux")
        .await
        .is_err());
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn macos_memory_never_parks_a_turn_even_with_a_previous_hold() {
    let (url, seen) = crate::client::tests::serve(vec![(200, r#"{"reserved":true}"#)]).await;
    let (runner, dir) = lease_runner(&url, "mac-memory-admission");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    *runner.memory_hold.lock().unwrap() = true;
    assert!(runner
        .start_place_with_memory(&turn, &lease_flags(), Some(98.0), "darwin")
        .await
        .unwrap());
    assert_eq!(seen.lock().unwrap().len(), 1);
    assert!(!seen.lock().unwrap()[0].contains("waiting"));
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn linux_psi_at_10_holds_start_below_85_mem_and_clears_below_5() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"reserved":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "linux-psi-admission");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    // 12% PSI holds even with plenty of MemAvailable (70% used).
    assert!(!runner
        .start_place_with_memory_and_psi(&turn, &flags, Some(70.0), Some(12.0), "linux")
        .await
        .unwrap());
    // 7% PSI stays held via hysteresis (clears below 5%).
    assert!(!runner
        .start_place_with_memory_and_psi(&turn, &flags, Some(70.0), Some(7.0), "linux")
        .await
        .unwrap());
    // 4% PSI releases the hold.
    assert!(runner
        .start_place_with_memory_and_psi(&turn, &flags, Some(70.0), Some(4.0), "linux")
        .await
        .unwrap());
    // macOS never parks on PSI.
    assert!(runner
        .start_place_with_memory_and_psi(&turn, &flags, Some(70.0), Some(25.0), "darwin")
        .await
        .unwrap());
    let requests = seen.lock().unwrap();
    assert_eq!(requests.len(), 4);
    assert!(requests[0].contains("computer busy: memory 70%"));
    assert!(requests[1].contains("computer busy: memory 70%"));
    assert!(!requests[2].contains("waiting"));
    assert!(!requests[3].contains("waiting"));
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn an_older_server_can_still_park_a_local_memory_wait() {
    let (url, seen) = crate::client::tests::serve(vec![
        (422, r#"{"error":{"code":"validation","detail":"waiting"}}"#),
        (200, r#"{"reserved":false}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "old-memory-wait");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    runner.places.lock().unwrap().insert("a1".into());
    assert!(!runner
        .start_place_with_memory(&turn, &lease_flags(), Some(98.0), "linux")
        .await
        .unwrap());
    assert!(runner.places.lock().unwrap().is_empty());
    let requests = seen.lock().unwrap();
    assert_eq!(requests.len(), 2);
    assert!(requests[0].contains("computer busy: memory 98%"));
    assert!(requests[1].contains("pre-start requirements"));
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn fallback_start_waits_again_when_pressure_arrives_after_its_grant() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":true}"#),
        (
            409,
            r#"{"error":{"code":"start_wait","message":"computer busy: memory"}}"#,
        ),
        (
            200,
            r#"{"reserved":false,"waiting":"computer busy: memory"}"#,
        ),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"started":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "fallback-admission");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    runner
        .start_fallback(&turn, &lease_flags(), "thread1")
        .await
        .unwrap();
    let requests = seen.lock().unwrap();
    assert_eq!(requests.len(), 5);
    assert!(requests[1].contains("started:a1") && requests[4].contains("started:a1:1"));
    assert!(runner.places.lock().unwrap().contains("a1"));
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_held_logins_fallback_whose_start_is_refused_stays_interrupted_so_the_server_skips_it() {
    // The server keeps answering start_wait (the task no longer wants this lease, backend/execution.py
    // refuse_start), then says stop: the fallback never acknowledged the turn, and its end stays interrupted,
    // not a failure on the login's limit that the server would queue again as a wait for quota.
    let mut answers = Vec::new();
    for _ in 0..START_WAIT_TRIES {
        answers.push((200, r#"{"reserved":true}"#));
        answers.push((
            409,
            r#"{"error":{"code":"start_wait","message":"The task no longer waits on this turn"}}"#,
        ));
    }
    let (url, _seen) = crate::client::tests::serve(answers).await;
    let (runner, dir) = lease_runner(&url, "fallback-refused");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let refused = runner
        .start_fallback(&turn, &lease_flags(), "thread1")
        .await
        .unwrap_err();
    assert!(start_refusal(&refused), "{}", refused.text);
    let (ended, error) = Drove::interrupted().unacked_fallback(true, "held".into());
    assert_eq!(
        (ended.outcome.as_str(), ended.limited, error),
        ("interrupted", false, None)
    );
    // Any other failure before the fallback started is the hold's: failed on the limit, its error recorded.
    assert!(!start_refusal(&Fail::runtime("no such harness here")));
    let (ended, error) = Drove::interrupted().unacked_fallback(false, "held".into());
    assert_eq!(
        (ended.outcome.as_str(), ended.limited, error.as_deref()),
        ("failed", true, Some("held"))
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_runner_without_turn_users_reports_not_isolated_as_an_error_event() {
    let (runner, dir) = lease_runner("http://127.0.0.1:9", "no-pool");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    runner.state.record(&turn).unwrap();
    let failed = runner
        .take_turn_user(&turn, &lease_flags(), || -> Result<(), String> {
            Err("Tico models need the current Docker runner image (not_isolated)".into())
        })
        .await
        .unwrap_err();
    let mut drove = Drove::interrupted();
    runner.lease_failed("a1", failed, &mut drove);
    // backend/execution.py complete settles a pre-start failure only from this event's code.
    let events = runner.state.pending("a1").unwrap();
    assert!(
        events.iter().any(
            |e| e.to_string().contains("\"error\"") && e.to_string().contains("(not_isolated)")
        ),
        "{events:?}"
    );
    assert_eq!((drove.outcome.as_str(), drove.retryable), ("failed", false));
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_busy_turn_user_pool_waits_for_a_user_without_completing() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"waiting":true}"#),
        (200, r#"{"reserved":true}"#),
        (200, r#"{"waiting":true}"#),
        (200, r#"{"reserved":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "busy-pool");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    runner.state.record(&turn).unwrap();
    runner.places.lock().unwrap().insert("a1".into());
    let mut tries = 0;
    let user = runner
        .take_turn_user(&turn, &lease_flags(), || {
            tries += 1;
            if tries < 3 {
                Err(crate::turn_users::BUSY.to_string())
            } else {
                Ok(10100)
            }
        })
        .await
        .unwrap();
    assert_eq!((user, tries), (10100, 3));
    // Each busy wait gave the place back and took a fresh grant; nothing was reported as failed.
    assert_eq!(seen.lock().unwrap().len(), 4);
    assert!(runner.places.lock().unwrap().contains("a1"));
    assert!(runner.state.pending("a1").unwrap().is_empty());
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_turn_short_of_a_turn_user_takes_the_one_an_idle_kept_pi_holds_instead_of_waiting() {
    let (url, seen) = crate::client::tests::serve(vec![]).await;
    let (runner, dir) = lease_runner(&url, "kept-pool");
    let relay = crate::gateway_relay::start(
        "http://127.0.0.1:9/v1/gateway",
        "tgw-synthetic".into(),
        None,
    )
    .await
    .unwrap();
    let owner = "acme\nchat:c1";
    crate::hosts::pi::testing::kept(
        runner.pi.clone(),
        &dir,
        owner,
        crate::hosts::pi::Held {
            user: None,
            relay: Some(relay),
        },
    )
    .await;
    assert!(crate::hosts::pi::testing::has_held(&runner.pi, owner));
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    runner.state.record(&turn).unwrap();
    // Observe the held resource itself: a closed ephemeral port can be reused
    // by another parallel fixture before a TCP probe gets to it.
    let user = runner
        .take_turn_user(&turn, &lease_flags(), || {
            if crate::hosts::pi::testing::has_held(&runner.pi, owner) {
                Err(crate::turn_users::BUSY.to_string())
            } else {
                Ok(10100)
            }
        })
        .await
        .unwrap();
    assert_eq!(user, 10100);
    assert!(!crate::hosts::pi::testing::has_held(&runner.pi, owner));
    assert!(
        seen.lock().unwrap().is_empty(),
        "the turn never gave its place back to wait"
    );
    assert!(
        std::fs::read_to_string(dir.join("exits.log"))
            .unwrap()
            .lines()
            .count()
            == 1,
        "the kept pi was stopped"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn preparation_keeps_a_place_and_only_a_blocked_lane_releases_it() {
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":false,"waiting":"computer busy"}"#),
        (200, r#"{"reserved":true}"#),
    ])
    .await;
    let dir = std::env::temp_dir().join(format!(
        "tico-preparation-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "synthetic", "runner_id": "r1", "capacity": 1,
                               "projects_dir": dir.join("projects")})
        .to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    );
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    runner.places.lock().unwrap().insert("a1".into());
    runner
        .pre_start_lock(&turn, &flags, async { Ok(()) })
        .await
        .unwrap();
    assert_eq!(
        runner.places.lock().unwrap().len(),
        runner.capacity,
        "immediate preparation blocks new claims"
    );
    assert!(
        seen.lock().unwrap().is_empty(),
        "preparation must not unconditionally release its claim"
    );
    runner
        .pre_start_lock(&turn, &flags, async {
            tokio::task::yield_now().await;
            assert!(
                runner.places.lock().unwrap().is_empty(),
                "a real lane wait holds no place"
            );
            Ok(())
        })
        .await
        .unwrap();
    assert!(
        runner.places.lock().unwrap().contains("a1"),
        "preparation resumes only after a new server grant"
    );
    assert_eq!(seen.lock().unwrap().len(), 3);
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn preparation_inside_the_grace_keeps_its_place_and_longer_work_gives_it_back() {
    let _controls = RunControls;
    let (url, seen) = crate::client::tests::serve(vec![
        (200, r#"{"reserved":false}"#),
        (200, r#"{"reserved":true}"#),
    ])
    .await;
    let (runner, dir) = lease_runner(&url, "pre-start-grace");
    let turn = json!({"id": "a1", "start_reservation_seconds": 180});
    let flags = lease_flags();
    runner.places.lock().unwrap().insert("a1".into());
    // A fetch that takes a moment: the work waits, but ends inside the grace.
    GRACE_OVERRIDE.with(|v| v.set(Some(Duration::from_secs(60))));
    runner
        .pre_start_lock(&turn, &flags, async {
            tokio::task::yield_now().await;
            tokio::task::yield_now().await;
            Ok(())
        })
        .await
        .unwrap();
    assert!(
        seen.lock().unwrap().is_empty(),
        "work inside the grace posted a wait or asked again"
    );
    assert!(runner.places.lock().unwrap().contains("a1"));
    // Work still running past the grace gives the place back, and goes on only after a new grant.
    GRACE_OVERRIDE.with(|v| v.set(Some(Duration::from_millis(1))));
    runner
        .pre_start_lock(&turn, &flags, async {
            while runner.places.lock().unwrap().contains("a1") {
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
            Ok(())
        })
        .await
        .unwrap();
    let seen = seen.lock().unwrap();
    assert_eq!(seen.len(), 2, "{seen:?}");
    assert!(
        seen[0].contains("/start-place") && seen[0].contains("waiting"),
        "{}",
        seen[0]
    );
    assert!(
        seen[1].contains("/start-place") && !seen[1].contains("waiting"),
        "{}",
        seen[1]
    );
    assert!(runner.places.lock().unwrap().contains("a1"));
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn the_owners_turn_limit_decides_how_many_starts_this_computer_admits() {
    let (url, seen) = crate::client::tests::serve(vec![(200, r#"{"reserved":true}"#)]).await;
    let dir = std::env::temp_dir().join(format!(
        "tico-turn-limit-gate-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "synthetic", "runner_id": "r1", "capacity": 2,
                               "projects_dir": dir.join("projects")})
        .to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    );
    let start = |id: &str| json!({"id": id, "start_reservation_seconds": 180, "message": {"from_actor": "human:ana"}});
    // The owner sets 1 under the machine's 2: a turn is running, so a second start waits and asks nothing.
    runner.turn_limit.store(
        crate::config::turn_limit(Some(1), runner.capacity),
        Ordering::SeqCst,
    );
    runner.places.lock().unwrap().insert("a1".into());
    let waited = tokio::time::timeout(
        Duration::from_millis(300),
        runner.wait_start_place(&start("a2"), &lease_flags()),
    )
    .await;
    assert!(
        waited.is_err() && seen.lock().unwrap().is_empty(),
        "a start past the owner's limit reached the server"
    );
    // The owner raises it to 3 above the machine's 2: with two turns running, a third start is admitted.
    runner.turn_limit.store(
        crate::config::turn_limit(Some(3), runner.capacity),
        Ordering::SeqCst,
    );
    runner.places.lock().unwrap().insert("a2".into());
    assert!(runner
        .wait_start_place(&start("a3"), &lease_flags())
        .await
        .is_ok());
    let seen = seen.lock().unwrap();
    assert_eq!(seen.len(), 1, "{seen:?}");
    assert!(
        seen[0].starts_with("POST /api/v2/attempts/a3/start-place"),
        "{}",
        seen[0]
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn failed_start_place_release_finishes_inflight_preparation_before_returning() {
    let (url, seen) = crate::client::tests::serve(vec![(
        409,
        r#"{"error":{"code":"synthetic_release_failure","detail":"synthetic release refused"}}"#,
    )])
    .await;
    let (runner, dir) = lease_runner(&url, "release-failure");
    let turn = json!({"id": "a-release-fail", "start_reservation_seconds": 180});
    let finished = AtomicBool::new(false);
    let result = runner
        .pre_start_lock(&turn, &lease_flags(), async {
            tokio::task::yield_now().await;
            finished.store(true, Ordering::SeqCst);
            // Returning the release error must not depend on the preparation succeeding.
            Err::<(), _>(Fail::runtime("synthetic git failure"))
        })
        .await;
    assert!(
        finished.load(Ordering::SeqCst),
        "a release API error dropped preparation in flight"
    );
    assert!(result
        .unwrap_err()
        .text
        .contains("synthetic release refused"));
    assert_eq!(
        seen.lock().unwrap().len(),
        1,
        "do not reserve after the release failed"
    );
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_stop_ends_a_wait_for_the_checkout_and_begins_no_further_preparation() {
    let (url, seen) = crate::client::tests::serve(vec![(200, r#"{"reserved":false}"#)]).await;
    let (runner, dir) = lease_runner(&url, "stop-ends-preparation");
    let turn = json!({"id": "a-stop", "bot": "ops", "lane": "main", "config": {}, "start_reservation_seconds": 180});
    let flags = lease_flags();
    let _other_turn = runner.lanes.checkout("ops").lock_owned().await;
    let work = runner.pre_start_lock(&turn, &flags, async {
        runner
            .enter_lanes(&turn, &flags.ended)
            .await
            .map_err(Fail::runtime)
    });
    let stop = async {
        while seen.lock().unwrap().is_empty() {
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
        flags.stop();
    };
    let (result, ()) =
        tokio::time::timeout(Duration::from_secs(10), async { tokio::join!(work, stop) })
            .await
            .expect("the wait for the checkout ignored Stop");
    // Said as a Stop, not as a lost lease, so the turn ends stopped.
    assert!(start_refusal(&result.err().unwrap()));
    assert!(
        runner.lanes.lane("ops", "main").try_lock_owned().is_ok(),
        "a stopped turn kept its lane"
    );
    let began = AtomicBool::new(false);
    let next = runner
        .pre_start_lock(&turn, &flags, async {
            began.store(true, Ordering::SeqCst);
            Ok(())
        })
        .await;
    assert!(start_refusal(&next.unwrap_err()) && !began.load(Ordering::SeqCst));
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn drain_cancels_the_fresh_start_grant_after_placement_finishes() {
    let (url, seen, server) = recording_server_waiting_to_start(None, Some(false)).await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    let turn = json!({"id": "a-regrant", "start_reservation_seconds": 180});
    runner.state.record(&turn).unwrap();
    runner.drain.register("a-regrant");
    let flags = lease_flags();
    let work = runner.pre_start_lock(&turn, &flags, async {
        tokio::task::yield_now().await;
        Ok(())
    });
    let drain = async {
        tokio::time::timeout(Duration::from_secs(5), async {
            while seen.lock().unwrap().len() < 2 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("fixture never reached its fresh-grant capacity wait");
        runner.shut_down();
    };
    let (result, ()) =
        tokio::time::timeout(Duration::from_secs(3), async { tokio::join!(work, drain) })
            .await
            .expect("fresh-grant wait ignored the pre-start drain");
    assert!(result.is_err());
    assert!(runner.drain.returning("a-regrant"));
    assert!(runner
        .state
        .pending("a-regrant")
        .unwrap()
        .iter()
        .any(|e| e["payload"]["yielded"].is_string()));
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

#[test]
fn a_claude_turn_signs_in_with_the_key_added_for_this_computer() {
    let dir = std::env::temp_dir().join(format!("tico-turn-key-{}", uuid::Uuid::new_v4().simple()));
    let secrets = dir.join("projects/secrets");
    std::fs::create_dir_all(&secrets).unwrap();
    let path = dir.join("runner.json");
    std::fs::write(&path, json!({"url": "http://127.0.0.1:9", "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 1, 0).unwrap();
    let mut runner = Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    );
    // A key in this process's environment is the terminal's and would come first: the test starts with none, on
    // any machine, so every assertion below runs everywhere (the test never returns early).
    runner.sign_in.process_env.clear();
    let (computer, team) = (
        secrets.join(crate::signin::COMPUTER_KEYS_FILE),
        secrets.join(crate::signin::TEAM_KEYS_FILE),
    );
    let signed_in = |detail: &str| {
        *runner.runtime_rows.lock().unwrap() = [(
            "claude".to_string(),
            json!({"status": "ready", "detail": detail}),
        )]
        .into_iter()
        .collect();
    };
    // Claude Code has a browser login and the company's key: the login signs it in, as readiness reported.
    std::fs::write(&team, "ANTHROPIC_API_KEY=sk-ant-team-0123\n").unwrap();
    signed_in("Signed in with claude.ai");
    assert_eq!(runner.turn_key("claude", None), None);
    // No login, so readiness reported the key: the turn carries it.
    signed_in("Signed in with ANTHROPIC_API_KEY");
    assert_eq!(
        runner.turn_key("claude", None),
        Some(("ANTHROPIC_API_KEY".into(), "sk-ant-team-0123".into()))
    );
    // A key added for this computer replaces the old one and any login.
    std::fs::write(&computer, "ANTHROPIC_API_KEY=sk-ant-mine-0123\n").unwrap();
    signed_in("Signed in with claude.ai");
    assert_eq!(
        runner.turn_key("claude", None),
        Some(("ANTHROPIC_API_KEY".into(), "sk-ant-mine-0123".into()))
    );
    std::fs::write(&computer, "ANTHROPIC_API_KEY=sk-ant-next-0123\n").unwrap();
    assert_eq!(
        runner.turn_key("claude", None).unwrap().1,
        "sk-ant-next-0123"
    );
    // A named subscription keeps its own login; a cleared key reaches no turn.
    let own_home = crate::profiles::Profile {
        name: "lab".into(),
        directory: dir.join("lab"),
        share_operator: false,
    };
    assert_eq!(runner.turn_key("claude", Some(&own_home)), None);
    runner.sign_in.forget_keys("claude").unwrap();
    assert_eq!(runner.turn_key("claude", None), None);
    // Codex turns its key into a login of its own: the turn never carries it.
    std::fs::write(&computer, "OPENAI_API_KEY=sk-mine-0123\n").unwrap();
    assert_eq!(runner.turn_key("codex", None), None);
    std::fs::remove_dir_all(dir).ok();
}

/// A server that answers `{}` to every request (events: acknowledged) and keeps each one: (method, path, JSON body).
/// What `credential-runtime` answers a turn whose run token is the key: its grants and subscriptions.
fn grants() -> &'static Mutex<std::collections::HashMap<String, Value>> {
    static GRANTS: std::sync::OnceLock<Mutex<std::collections::HashMap<String, Value>>> =
        std::sync::OnceLock::new();
    GRANTS.get_or_init(Default::default)
}

/// The grants of the turn whose run token a request's head carries.
fn granted(head: &str) -> Option<Value> {
    let grants = grants().lock().unwrap();
    grants
        .iter()
        .find(|(token, _)| head.contains(token.as_str()))
        .map(|(_, answer)| answer.clone())
}

/// A turn signed in with the Claude plan `id` (a setup-token subscription): its `attempt` fields for the rig.
fn on_plan(id: &str) -> Value {
    let token = format!("run-{id}-{}", uuid::Uuid::new_v4().simple());
    grants().lock().unwrap().insert(token.clone(), json!({"subscriptions": [{
        "id": id, "runtime": "claude", "kind": "claude_token", "env": "CLAUDE_CODE_OAUTH_TOKEN",
        "value": format!("sk-ant-oat01-synthetic-{id}-0123456789abcdef"), "revision": 1, "billing": "subscription"}]}));
    json!({"attempt": {"token": token, "credential_vault": true}})
}

async fn recording_server() -> (
    String,
    Arc<Mutex<Vec<(String, String, Value)>>>,
    tokio::task::JoinHandle<()>,
) {
    recording_server_holding_inputs(None).await
}

async fn recording_server_holding_inputs(
    hold: Option<Arc<Notify>>,
) -> (
    String,
    Arc<Mutex<Vec<(String, String, Value)>>>,
    tokio::task::JoinHandle<()>,
) {
    recording_server_waiting_to_start(hold, None).await
}

async fn recording_server_waiting_to_start(
    hold: Option<Arc<Notify>>,
    revoke_start: Option<bool>,
) -> (
    String,
    Arc<Mutex<Vec<(String, String, Value)>>>,
    tokio::task::JoinHandle<()>,
) {
    recording_server_start_window(hold, revoke_start, None, None, false).await
}

/// A synthetic server clock: renewals keep the delivery alive but cannot extend a hard start deadline.
struct StartWindow {
    now: u64,
    until: Option<u64>,
    expired: bool,
    started: bool,
    renewed_at: Option<u64>,
    publish_repository: bool,
    burst_draining: bool,
}

impl StartWindow {
    fn answer(&mut self, path: &str, body: &Value) -> Option<(bool, Value)> {
        if self.publish_repository && path.ends_with("/github/token") {
            // No token or remote call: a non-git checkout skips history publication after the queue frees.
            return Some((
                false,
                json!({"configured": true, "repository": "acme/synthetic-bot"}),
            ));
        }
        if !["/renew", "/start-place", "/started"]
            .iter()
            .any(|p| path.ends_with(p))
        {
            return None;
        }
        if !self.started && self.until.is_some_and(|until| self.now >= until) {
            self.expired = true;
        }
        if self.expired {
            return Some((
                true,
                json!({"error": {"code": "stale_lease", "detail": "Start reservation expired"}}),
            ));
        }
        if self.started && (path.ends_with("/start-place") || path.ends_with("/started")) {
            return Some((
                true,
                json!({"error": {"code": "already_started", "detail": "This attempt was already started"}}),
            ));
        }
        if path.ends_with("/start-place") {
            let waiting = body.get("waiting").is_some();
            self.until = (!waiting).then_some(self.now + 180);
            return Some((false, json!({"reserved": !waiting})));
        }
        if path.ends_with("/started") {
            if self.burst_draining {
                return Some((true, json!({"error": {"code": "burst_draining"}})));
            }
            assert!(
                self.until.is_some(),
                "the runner must reserve before starting"
            );
            self.started = true;
        } else {
            self.renewed_at = Some(self.now);
        }
        Some((false, json!({"lease_seconds": 120})))
    }
}

struct VoiceFixture {
    turns: Arc<[Value]>,
    stream: Option<Arc<VoiceStreamFixture>>,
}

#[derive(Default)]
struct VoiceStreamFixture {
    idle_attempt: &'static str,
    held: AtomicBool,
    busy_poll: Notify,
    first_sentence: Notify,
    release_poll: Notify,
}

async fn recording_server_start_window(
    hold: Option<Arc<Notify>>,
    revoke_start: Option<bool>,
    window: Option<Arc<Mutex<StartWindow>>>,
    voice: Option<Arc<VoiceFixture>>,
    payer_wait: bool,
) -> (
    String,
    Arc<Mutex<Vec<(String, String, Value)>>>,
    tokio::task::JoinHandle<()>,
) {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let seen = Arc::new(Mutex::new(Vec::<(String, String, Value)>::new()));
    let kept = seen.clone();
    // Voice turns a ready poll has claimed, in order.
    let claimed = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let server = tokio::spawn(async move {
        loop {
            let Ok((mut socket, _)) = listener.accept().await else {
                return;
            };
            let kept = kept.clone();
            let hold = hold.clone();
            let window = window.clone();
            let voice = voice.clone();
            let claimed = claimed.clone();
            tokio::spawn(async move {
                let mut request = Vec::new();
                let mut buffer = [0u8; 8192];
                let head = loop {
                    if let Some(at) = request.windows(4).position(|part| part == b"\r\n\r\n") {
                        break at;
                    }
                    let n = socket.read(&mut buffer).await.unwrap_or(0);
                    if n == 0 {
                        return;
                    }
                    request.extend_from_slice(&buffer[..n]);
                };
                let text = String::from_utf8_lossy(&request[..head]).to_string();
                let length = text
                    .lines()
                    .find_map(|l| {
                        l.to_ascii_lowercase()
                            .strip_prefix("content-length:")
                            .map(|v| v.trim().parse::<usize>().unwrap_or(0))
                    })
                    .unwrap_or(0);
                while request.len() < head + 4 + length {
                    let n = socket.read(&mut buffer).await.unwrap_or(0);
                    if n == 0 {
                        break;
                    }
                    request.extend_from_slice(&buffer[..n]);
                }
                let mut first = text.lines().next().unwrap_or_default().split_whitespace();
                let (method, path) = (
                    first.next().unwrap_or_default().to_string(),
                    first.next().unwrap_or_default().to_string(),
                );
                let body = serde_json::from_slice(&request[head + 4..]).unwrap_or(Value::Null);
                let said = HUB_SAYS.with(|says| {
                    let mut says = says.borrow_mut();
                    let next = says.iter().position(|(route, _, _)| path.ends_with(*route));
                    next.map(|at| says.remove(at))
                });
                if let Some((_, status, answer)) = said {
                    kept.lock().unwrap().push((method, path, body));
                    let answer = answer.to_string();
                    let response = format!("HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{answer}", answer.len());
                    let _ = socket.write_all(response.as_bytes()).await;
                    let _ = socket.shutdown().await;
                    return;
                }
                let model = window
                    .as_ref()
                    .and_then(|w| w.lock().unwrap().answer(&path, &body));
                let exit_offline = path.ends_with("/browser-exit/tunnels");
                let rejected = model.as_ref().map_or(
                    exit_offline
                        || (revoke_start.is_some() || payer_wait) && path.ends_with("/started"),
                    |(rejected, _)| *rejected,
                );
                let waiting = revoke_start.is_some_and(|after_start| {
                    !after_start
                        || kept
                            .lock()
                            .unwrap()
                            .iter()
                            .any(|(_, p, _)| p.ends_with("/started"))
                });
                // Events are acknowledged up to the last one sent, as the server does.
                let answer = match (body["events"].as_array().and_then(|e| e.last()), voice.as_deref()) {
                    (Some(last), _) => json!({"ack_seq": last["seq"]}),
                    (None, _) if model.is_some() => model.unwrap().1,
                    (None, _) if exit_offline => json!({"error": {"code": "model_exit_offline"}}),
                    (None, _) if path.ends_with("/a-exit/goal") => json!({"goal": plan_exit_test_goal()}),
                    (None, _) if rejected && payer_wait => json!({"error": {"code": "payer_wait", "detail": "Paid by: the provider credential is unavailable"}}),
                    (None, _) if rejected => json!({"error": {"code": "start_wait", "detail": "Synthetic reservation expired"}}),
                    (None, _) if path.ends_with("/start-place") => json!({"reserved": !waiting}),
                    (None, _) if path.contains("/credential-runtime") => granted(&text).unwrap_or_else(|| json!({})),
                    (None, Some(voice)) if path.contains("/inputs?voice=") => {
                        let seen = kept.lock().unwrap();
                        let events = seen.iter().filter(|(_, p, _)| p.ends_with("/events"))
                            .flat_map(|(_, _, b)| b["events"].as_array().into_iter().flatten());
                        let mut completed = 0;
                        let mut stalled = false;
                        let mut ending = false;
                        for event in events {
                            if event["kind"] == "message" && event["payload"]["final"] == true {
                                completed += 1;
                            }
                            stalled |= event["kind"] == "delta" && event["payload"]["text"] == "Stalled";
                            ending |= event["kind"] == "delta" && event["payload"]["text"] == "Ending";
                        }
                        let next = completed + usize::from(stalled);
                        let payload = if ending || next >= voice.turns.len() {
                            json!({"closed": true})
                        } else if path.ends_with("voice=restart") {
                            json!({"closed": false, "primer": "Reply exactly READY. Recent transcript from the server.",
                                   "notes_stamp": crate::gitrun::sha256_hex(b"Current call notes.")})
                        } else if path.ends_with("voice=busy") && stalled && completed == 2
                            || voice.stream.as_ref().is_some_and(|s| path.contains(s.idle_attempt)) {
                            json!({"closed": false})
                        } else if path.ends_with("voice=busy") && next >= claimed.load(Ordering::SeqCst) {
                            // As on the hub, a busy poll reports only a turn a ready poll already claimed.
                            json!({"closed": false})
                        } else {
                            claimed.fetch_max(next + 1, Ordering::SeqCst);
                            json!({"closed": false, "turn": voice.turns[next]})
                        };
                        json!({"messages": [], "call_voice": payload})
                    },
                    (None, _) => json!({}),
                }
                .to_string();
                let (holding, hold_busy_poll) = {
                    let mut seen = kept.lock().unwrap();
                    let holding = path.ends_with("/inputs")
                        && seen.iter().filter(|(_, p, _)| p == &path).count() == 1;
                    let stream = voice.as_ref().and_then(|v| v.stream.as_ref());
                    let hold_busy_poll = stream.is_some_and(|stream| {
                        path.ends_with("voice=busy")
                            && seen.iter().any(|(_, p, _)| p.ends_with("voice=ready"))
                            && !stream.held.swap(true, Ordering::SeqCst)
                    });
                    if let Some(stream) = stream {
                        if body["events"].as_array().into_iter().flatten().any(|e| {
                            e["kind"] == "delta"
                                && e["payload"]["voice_turn"] == "turn-0"
                                && e["payload"]["text"] == " "
                        }) {
                            stream.first_sentence.notify_one();
                        }
                    }
                    seen.push((method, path, body));
                    (holding, hold_busy_poll)
                };
                if hold_busy_poll {
                    let stream = voice.as_ref().unwrap().stream.as_ref().unwrap();
                    stream.busy_poll.notify_one();
                    stream.release_poll.notified().await;
                }
                if holding {
                    if let Some(hold) = hold {
                        hold.notified().await;
                    }
                }
                let status = if rejected { "409 Conflict" } else { "200 OK" };
                let response = format!("HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{answer}", answer.len());
                let _ = socket.write_all(response.as_bytes()).await;
                let _ = socket.shutdown().await;
            });
        }
    });
    (url, seen, server)
}

async fn execute_after_harness_memory_rises(fallback: bool) {
    let _home = PrivateHome::claude(true);
    let _controls = RunControls;
    hosts::TEST_STARTS.with(|starts| starts.set(0));
    MEMORY_RISES_AFTER_ALLOCATION.with(|on| on.set(true));
    let dir = std::env::temp_dir().join(format!(
        "tico-bounded-prepare-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/turn.jsonl");
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(crate::hosts::pi::testing::fake(&dir, &fixture))
    });
    let (url, seen, server) = recording_server().await;
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url":url, "token":"synthetic", "runner_id":"r1", "capacity":1,
                               "projects_dir":dir.join("projects")})
        .to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    ));
    runner.runtime_rows.lock().unwrap().insert(
        "pi".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    runner.places.lock().unwrap().insert("prepare-1".into());
    let mut attempt = json!({"id":"prepare-1", "job_id":"j1", "bot":"ops", "token":"synthetic-turn",
        "start_reservation_seconds":180, "lease_seconds":120, "conversation":{"id":"c1","kind":"chat"},
        "message":{"id":"m1","from_actor":"human:ana@acme.example","body":"Next","refs":{}},
        "history":[], "config":{"runtime":"pi","harness":"pi","model":"kimi-k3"}});
    if fallback {
        attempt["config"] = json!({"runtime": "claude", "harness": "claude", "model": "synthetic-primary",
            "primary_held": "2099-01-01T00:00:00Z", "fallback": {"harness": "pi", "model": "synthetic-fallback"}});
    }
    tokio::time::timeout(Duration::from_secs(30), runner.clone().execute(attempt))
        .await
        .unwrap()
        .unwrap();
    server.abort();
    let requests = seen.lock().unwrap();
    assert_eq!(hosts::TEST_STARTS.with(|starts| starts.get()), 1);
    assert!(
        requests
            .iter()
            .any(|(_, path, _)| path.ends_with("/started")),
        "the fixture must actually start"
    );
    assert!(requests
        .iter()
        .any(|(_, path, body)| path.ends_with("/complete") && body["outcome"] == "completed"));
    let places: Vec<_> = requests
        .iter()
        .filter(|(_, path, _)| path.ends_with("/start-place"))
        .collect();
    assert!(!places.is_empty());
    assert!(
        places
            .iter()
            .all(|(_, _, body)| body.get("waiting").is_none()),
        "unblocked preparation must keep its claim instead of permitting unbounded new workers"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn execute_holds_its_claim_when_memory_rises_after_primary_harness_start() {
    execute_after_harness_memory_rises(false).await;
}

#[tokio::test]
async fn execute_holds_its_claim_when_memory_rises_after_fallback_harness_start() {
    execute_after_harness_memory_rises(true).await;
}

#[tokio::test]
async fn lazy_claude_spawn_failure_after_start_acknowledgement_runs_the_fallback() {
    lazy_claude_fallback(false).await;
}

/// A hub that granted the place at the claim (`start_reserved`): a Claude turn asks for none up to `started`.
#[tokio::test]
async fn a_claude_turn_granted_at_its_claim_asks_for_no_start_place_before_started() {
    lazy_claude_fallback(true).await;
}

#[tokio::test]
async fn a_paid_turn_returned_at_started_posts_no_completion() {
    let _home = PrivateHome::claude(true);
    let _controls = RunControls;
    let (url, seen, server) = recording_server_start_window(None, None, None, None, true).await;
    let (runner, dir) = runner_at(&url, "payer-wait");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    runner.runtime_rows.lock().unwrap().insert(
        "claude".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    let attempt = json!({"id": "payer-1", "job_id": "j1", "bot": "ops", "token": "synthetic-turn",
        "start_reservation_seconds": 180, "lease_seconds": 120, "start_reserved": true,
        "conversation": {"id": "c1", "kind": "chat"}, "history": [],
        "message": {"id": "m1", "from_actor": "human:ana@acme.example", "body": "Next", "refs": {}},
        "config": {"runtime": "claude", "harness": "claude", "model": "synthetic-primary"},
        "attempt_credential_required": true,
        "subscriptions": [{"id": "plan", "runtime": "claude", "revision": 1, "source": "agent"}],
        "attempt_credential": {"id": "plan", "runtime": "claude", "revision": 1, "billing": "subscription",
                               "env": "CLAUDE_CODE_OAUTH_TOKEN", "value": "synthetic-plan-token"}});
    runner.clone().execute(attempt).await.unwrap();
    server.abort();
    assert_eq!(posted(&seen, "/attempts/payer-1/started"), 1);
    assert_eq!(posted(&seen, "/attempts/payer-1/complete"), 0);
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn burst_start_fence_yields_before_the_runner_hears_the_drain() {
    let _home = PrivateHome::claude(true);
    let _controls = RunControls;
    let window = Arc::new(Mutex::new(StartWindow {
        now: 0,
        until: Some(180),
        expired: false,
        started: false,
        renewed_at: None,
        publish_repository: false,
        burst_draining: true,
    }));
    let (url, seen, server) =
        recording_server_start_window(None, None, Some(window), None, false).await;
    let (runner, dir) = runner_at(&url, "burst-fence");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    runner.runtime_rows.lock().unwrap().insert(
        "claude".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    runner.drain.confirm_burst(
        Instant::now(),
        crate::wire::BurstLease {
            confirmed_at_ms: 1,
            run_seconds: 180,
            draining: false,
        },
    );
    let attempt = json!({"id": "fenced", "job_id": "j1", "bot": "ops", "token": "synthetic-turn",
        "start_reservation_seconds": 180, "lease_seconds": 120, "start_reserved": true,
        "conversation": {"id": "c1", "kind": "chat"}, "history": [],
        "message": {"id": "m1", "from_actor": "human:ana@acme.example", "body": "Next", "refs": {}},
        "config": {"runtime": "claude", "harness": "claude", "model": "synthetic-primary"}});
    runner.clone().execute(attempt).await.unwrap();
    server.abort();
    assert_eq!(posted(&seen, "/attempts/fenced/started"), 1);
    assert!(runner.drain.claims_closed());
    let requests = seen.lock().unwrap();
    let (_, _, completion) = requests
        .iter()
        .find(|(_, path, _)| path.ends_with("/attempts/fenced/complete"))
        .unwrap();
    assert_eq!(completion["outcome"], "interrupted");
    assert_eq!(completion["yielded"], true);
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_turn_whose_harness_never_took_its_prompt_reports_no_notes_given() {
    let _home = PrivateHome::claude(true);
    let _controls = RunControls;
    RUN_SESSION.with(|on| on.set(Some(true)));
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "notes-never-sent");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    HOST_COMMANDS.with(|commands| {
        commands.borrow_mut().insert(
            "claude".into(),
            vec![dir.join("missing-claude").display().to_string()],
        )
    });
    runner.runtime_rows.lock().unwrap().insert(
        "claude".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    let attempt = json!({"id": "unsent-1", "job_id": "j1", "bot": "ops", "token": "synthetic-turn",
        "lease_seconds": 120, "conversation": {"id": "c1", "kind": "task"}, "task": {"id": "t1", "title": "Fix the smoke test"},
        "message": {"id": "m1", "from_actor": "human:ana@acme.example", "body": "Next", "refs": {}},
        "pipeline_notes": {"pipeline": "Notes for Engineering (what we learned; follow them):\n- Big test runs go to RunsOn."},
        // The missing executable fails at spawn, before the harness has the prompt.
        "history": [], "config": {"runtime": "claude", "harness": "claude", "model": "synthetic-primary", "background_wait_s": 0}});
    tokio::time::timeout(Duration::from_secs(30), runner.clone().execute(attempt))
        .await
        .unwrap()
        .unwrap();
    server.abort();
    let requests = seen.lock().unwrap();
    let (_, _, completion) = requests
        .iter()
        .find(|(_, path, _)| path.ends_with("/attempts/unsent-1/complete"))
        .expect("the failed turn reports");
    assert_ne!(completion["outcome"], "completed", "{completion}");
    assert!(completion.get("notes").is_none(), "{completion}");
    drop(requests);
    std::fs::remove_dir_all(dir).unwrap();
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn cold_claude_turn_releases_the_hold_and_reports_an_early_reaper_exit() {
    let _home = PrivateHome::claude(false);
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "cold-reaper-exit");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    HOST_COMMANDS.with(|commands| {
        commands
            .borrow_mut()
            .insert("claude".into(), vec!["/bin/true".into()]);
    });
    runner.runtime_rows.lock().unwrap().insert(
        "claude".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    let path = dir.join("absent/reap-status");
    crate::reap::tests::STATUS_PATH.with(|p| *p.borrow_mut() = Some(path.clone()));
    let attempt = json!({
        "id": "cold-reap", "job_id": "j1", "bot": "ops", "token": "synthetic-turn",
        "start_reservation_seconds": 180, "lease_seconds": 120,
        "conversation": {"id": "c1", "kind": "chat"},
        "message": {"id": "m1", "from_actor": "human:ana", "body": "Next", "refs": {}},
        "history": [], "config": {"runtime": "claude", "harness": "claude", "model": "synthetic"}
    });
    tokio::time::timeout(Duration::from_secs(10), runner.execute(attempt))
        .await
        .expect("an early reaper exit must settle before the 45-second sign-in hold")
        .unwrap();
    assert_eq!(completion(&seen, "cold-reap")["outcome"], "failed");
    let requests = seen.lock().unwrap();
    let error = requests
        .iter()
        .filter(|(_, path, _)| path.ends_with("/cold-reap/events"))
        .flat_map(|(_, _, body)| body["events"].as_array().into_iter().flatten())
        .find(|event| event["kind"] == "error" && event["payload"]["process_exit"] == true)
        .expect("the process exit is reported");
    let reason = error["payload"]["error"].as_str().unwrap();
    assert!(
        reason.starts_with(crate::reap::STATUS_OPEN_ERROR),
        "{error}"
    );
    assert!(reason.contains("absent/reap-status"), "{error}");
    assert!(reason.contains("No such file or directory"), "{error}");
    drop(requests);
    server.abort();
    std::fs::remove_dir_all(dir).unwrap();
}

async fn lazy_claude_fallback(start_reserved: bool) {
    let _home = PrivateHome::claude(true);
    let _controls = RunControls;
    hosts::TEST_STARTS.with(|starts| starts.set(0));
    let window = Arc::new(Mutex::new(StartWindow {
        now: 0,
        until: Some(180),
        expired: false,
        started: false,
        renewed_at: None,
        publish_repository: false,
        burst_draining: false,
    }));
    let (url, seen, server) =
        recording_server_start_window(None, None, Some(window), None, false).await;
    let (runner, dir) = runner_at(&url, "lazy-spawn-fallback");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/turn.jsonl");
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(crate::hosts::pi::testing::fake(&dir, &fixture))
    });
    HOST_COMMANDS.with(|commands| {
        commands.borrow_mut().insert(
            "claude".into(),
            vec![dir.join("missing-claude").display().to_string()],
        )
    });
    for runtime in ["claude", "pi"] {
        runner.runtime_rows.lock().unwrap().insert(
            runtime.into(),
            json!({"installed": true, "authenticated": "ready"}),
        );
    }
    let attempt = json!({"id": "lazy-1", "job_id": "j1", "bot": "ops", "token": "synthetic-turn",
        "start_reservation_seconds": 180, "lease_seconds": 120, "conversation": {"id": "c1", "kind": "chat"},
        "message": {"id": "m1", "from_actor": "human:ana@acme.example", "body": "Next", "refs": {}},
        // Disable the Linux reaper so the missing executable fails at spawn, before any process is allocated.
        "history": [], "config": {"runtime": "claude", "harness": "claude", "model": "synthetic-primary", "background_wait_s": 0,
            "fallback": {"harness": "pi", "model": "synthetic-fallback"}}});
    let mut attempt = attempt;
    if start_reserved {
        attempt["start_reserved"] = json!(true);
    }
    tokio::time::timeout(Duration::from_secs(30), runner.clone().execute(attempt))
        .await
        .unwrap()
        .unwrap();
    server.abort();
    let requests = seen.lock().unwrap();
    let started = requests
        .iter()
        .position(|(_, path, _)| path.ends_with("/started"))
        .unwrap();
    assert_ne!(
        requests[started].2["harness_allocated"], true,
        "lazy Claude acknowledged before any process existed"
    );
    assert!(requests[started + 1..]
        .iter()
        .all(|(_, path, _)| !path.ends_with("/start-place") && !path.ends_with("/started")));
    assert_eq!(
        hosts::TEST_STARTS.with(|starts| starts.get()),
        2,
        "both primary and fallback hosts were reached"
    );
    // An older hub's claim names no grant: the turn asks once, then keeps the place up to `started`, asking again
    // only after it gave the place back.
    let asks = |waiting: bool| {
        requests[..started]
            .iter()
            .filter(|(_, path, body)| {
                path.ends_with("/start-place") && body.get("waiting").is_some() == waiting
            })
            .count()
    };
    // Granted at the claim, it asks only after giving the place back.
    assert_eq!(
        asks(false),
        usize::from(!start_reserved) + asks(true),
        "{requests:?}"
    );
    assert!(
        requests
            .iter()
            .any(|(_, path, body)| path.ends_with("/complete")
                && body["outcome"] == "completed"
                && body["fallback"] == "pi"),
        "{requests:?}"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

async fn expired_gateway_harness_is_not_started(fallback: bool) {
    let _controls = RunControls;
    let dir = std::env::temp_dir().join(format!(
        "tico-gateway-deadline-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let (url, seen, server) = recording_server().await;
    let path = dir.join("runner.json");
    std::fs::write(&path, json!({"url": url, "token": "synthetic", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    ));
    // Pin a real relay before orchestration, then move only this test's clock. No isolation or provider is used.
    let before = Instant::now();
    let relay =
        crate::gateway_relay::start("http://127.0.0.1:9/v1/gateway", "synthetic".into(), None)
            .await
            .unwrap();
    RUN_RELAY.with(|slot| *slot.borrow_mut() = Some(relay));
    let after = before + Duration::from_secs(48 * 60 * 60);
    let times = if fallback {
        vec![before, before, after, after]
    } else {
        vec![after, after]
    };
    RUN_CLOCK.with(|clock| *clock.borrow_mut() = times.into());
    // A faulty guard can only start this harmless shell, never a real installed provider harness.
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec!["/bin/sh".into(), "-c".into(), "exit 1".into()])
    });
    hosts::TEST_STARTS.with(|starts| starts.set(0));
    let mut turn_config = json!({"runtime": "pi", "harness": "pi", "model": "synthetic-primary",
                                 "max_run_minutes": 2 * 24 * 60,
                                 "fallback": {"harness": "pi", "model": "synthetic-fallback"}});
    if fallback {
        // Preparation reaches the primary's clamp but its held login leaves execution to the fallback.
        turn_config["primary_held"] = json!("2099-01-01T00:00:00Z");
    }
    let attempt = json!({"id": "a-deadline", "job_id": "j1", "bot": "ops", "token": "synthetic-turn", "lease_seconds": 120,
                         "conversation": {"id": "c1"}, "message": {"refs": {}}, "config": turn_config});
    let result =
        tokio::time::timeout(Duration::from_secs(10), runner.clone().execute(attempt)).await;
    server.abort();
    assert!(result.is_ok(), "execution did not settle");
    result.unwrap().unwrap();
    let events: Vec<(String, String)> = runner
        .state
        .with(|c| {
            c.prepare("SELECT kind,payload FROM events WHERE attempt_id='a-deadline' ORDER BY seq")?
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect()
        })
        .unwrap();
    let diagnostics: Vec<Value> = events
        .iter()
        .filter(|(kind, _)| kind == "diagnostic")
        .map(|(_, payload)| serde_json::from_str(payload).unwrap())
        .collect();
    assert!(
        diagnostics
            .iter()
            .any(|d| text_of(&d["text"]).contains("24 hours from when it received its key")),
        "missing clamp diagnostic: {events:?}"
    );
    if fallback {
        assert!(
            diagnostics.iter().any(|d| d["fallback"] == "pi"),
            "fallback branch was not reached: {events:?}"
        );
        assert!(
            diagnostics
                .iter()
                .any(|d| text_of(&d["text"]).contains("fallback harness interrupted")),
            "missing fallback refusal: {events:?}"
        );
    } else {
        assert!(
            events
                .iter()
                .any(|(_, p)| p.contains("Tico Gateway run time limit reached")),
            "missing primary expiry refusal: {events:?}"
        );
    }
    assert!(
        RUN_CLOCK.with(|clock| clock.borrow().is_empty()),
        "a primary/fallback deadline check was skipped"
    );
    assert_eq!(
        hosts::TEST_STARTS.with(|starts| starts.get()),
        0,
        "expired work reached Host::start"
    );
    assert!(
        !seen
            .lock()
            .unwrap()
            .iter()
            .any(|(_, p, _)| p.ends_with("/attempts/a-deadline/started")),
        "expired work was acknowledged as started"
    );
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn an_expired_gateway_primary_is_refused_before_its_harness_starts() {
    expired_gateway_harness_is_not_started(false).await;
}

#[tokio::test]
async fn an_expired_gateway_fallback_is_refused_before_its_harness_starts() {
    expired_gateway_harness_is_not_started(true).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_held_logins_fallback_that_fails_before_it_starts_ends_the_turn_unstarted_on_the_hold() {
    // The server held the bot's own Claude login and sent the turn to its fallback, which cannot start on this
    // computer (no such harness here): the turn is never acknowledged, and its completion is the one the server
    // settles unstarted and requeues (backend/tests/test_login_holds.py replays it from the shared fixture).
    let dir = std::env::temp_dir().join(format!(
        "tico-held-unacked-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let (url, seen, server) = recording_server().await;
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")})
            .to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    ));
    let fixture: Value = serde_json::from_str(include_str!(
        "../../tests/fixtures/held_fallback_unstarted.json"
    ))
    .unwrap();
    let attempt = json!({"id": "a-held", "job_id": "j1", "bot": "ops", "token": "turn-token", "lease_seconds": 120,
                         "conversation": {"id": "c1"}, "message": {"refs": {}}, "config": fixture["config"]});
    let ran = tokio::time::timeout(Duration::from_secs(60), runner.clone().execute(attempt)).await;
    let seen = seen.lock().unwrap().clone();
    assert!(
        ran.is_ok(),
        "the turn did not end: {:?}",
        seen.iter()
            .map(|(m, p, _)| format!("{m} {p}"))
            .collect::<Vec<_>>()
    );
    ran.unwrap().unwrap();
    server.abort();
    std::fs::remove_dir_all(&dir).ok();

    let posted = |end: &str| {
        seen.iter()
            .filter(|(m, p, _)| m == "POST" && p.ends_with(end))
            .map(|(_, _, b)| b.clone())
            .collect::<Vec<_>>()
    };
    assert!(
        posted("/attempts/a-held/started").is_empty(),
        "the fallback never acknowledged the turn: {seen:?}"
    );
    let completions = posted("/attempts/a-held/complete");
    assert_eq!(completions.len(), 1, "{seen:?}");
    let sent = &completions[0];
    for (k, v) in fixture["completion"].as_object().unwrap() {
        assert_eq!(&sent[k], v, "completion field {k}: {sent}");
    }
    assert!(
        sent.get("fallback").is_none(),
        "no fallback ran the turn: {sent}"
    );
    // The diagnostic and the limit error, in order, as the server's login_holds.chain reads them.
    let events: Vec<Value> = seen
        .iter()
        .filter(|(_, p, _)| p.ends_with("/attempts/a-held/events"))
        .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
        .collect();
    let replayed: Vec<Value> = events
        .iter()
        .filter(|e| ["diagnostic", "error"].contains(&e["kind"].as_str().unwrap_or_default()))
        .map(|e| json!({"kind": e["kind"], "payload": e["payload"]}))
        .collect();
    assert_eq!(json!(replayed), fixture["events"], "{events:?}");
}

/// One turn of `session_turns`: (message id, the message's refs, config merged over the bot's).
type Turn = (&'static str, Value, Value);

/// What `session_turns` saw.
struct Ran {
    /// The session id each turn's command line named.
    sessions: Vec<String>,
    prompts: Vec<String>,
    /// The result Tico got for each turn.
    completions: Vec<Value>,
    /// The thread saved for the bot after each turn.
    saved: Vec<Option<String>>,
    /// Every diagnostic text of each turn.
    diagnostics: Vec<Vec<String>>,
    /// How many pi processes the turns started.
    starts: usize,
    /// Every event the turns sent Tico, in order.
    events: Vec<Value>,
    /// The stderr tail kept for each turn that had one.
    stderr: Vec<String>,
}

/// Turns on one session through a fake `pi --mode rpc` that reads 348 input tokens a turn (runner-rs/tests/fixtures/pi), one per
/// entry of `turns`, on a task's room or (`task` false) the bot's main chat; `serves` is whether the server says
/// it takes `session` in a result.
async fn session_turns(task: bool, serves: bool, turns: &[Turn]) -> Ran {
    session_turns_limited(task, serves, turns, &[]).await
}

/// `session_turns`, with pi refusing each prompt of `limited` (counted from 0 across all turns) for its usage
/// limit; `prompts` then holds every prompt pi was sent, in order.
async fn session_turns_limited(task: bool, serves: bool, turns: &[Turn], limited: &[usize]) -> Ran {
    session_turns_playing(task, serves, turns, limited, "pi/error.jsonl", &[]).await
}

/// `session_turns_limited`, with pi playing fixture `refusal` (under tests/fixtures; one outside pi/, which is
/// pi's event fixtures with their expected events) for each prompt of `limited`,
/// and the runtimes `ready` signed in here for a fallback.
async fn session_turns_playing(
    task: bool,
    serves: bool,
    turns: &[Turn],
    limited: &[usize],
    refusal: &str,
    ready: &[&str],
) -> Ran {
    let _controls = RunControls;
    RUN_SESSION.with(|on| on.set(Some(serves)));
    // Attempt ids of this call's own: masking (redact::release) finds a running turn by its id, so one of two tests'
    // turns of one id would take the other's masker with it.
    let run = uuid::Uuid::new_v4().simple().to_string();
    let dir = std::env::temp_dir().join(format!("tico-session-{run}"));
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap(); // the bot's checkout, where its harness starts
    std::fs::write(dir.join("projects/bot-ops/AGENT.md"), "# Ops\n").unwrap();
    if turns
        .iter()
        .any(|(_, _, extra)| extra["attempt"]["personal"] == true)
    {
        // A person's own chat runs in a copy of the bot's checkout (crate::sessions::PersonalCopy): a repository.
        let main = dir.join("projects/bot-ops");
        repo_git(&main, &["init", "-q"]);
        repo_git(&main, &["add", "-A"]);
        repo_git(&main, &["commit", "-qm", "start"]);
    }
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/turn.jsonl");
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(crate::hosts::pi::testing::fake(&dir, &fixture))
    });
    for n in limited {
        std::fs::copy(
            Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("tests/fixtures")
                .join(refusal),
            dir.join(format!("fixture-{n}")),
        )
        .unwrap();
    }
    let (url, seen, server) = recording_server().await;
    let path = dir.join("runner.json");
    std::fs::write(&path, json!({"url": url, "token": "synthetic", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let runner = Arc::new(Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    ));
    for runtime in ready {
        runner.runtime_rows.lock().unwrap().insert(
            runtime.to_string(),
            json!({"installed": true, "authenticated": "ready"}),
        );
    }
    let history = json!([
        {"id": "m1", "created": "2026-10-22T07:59:00Z", "from_actor": "human:ana@acme.example", "body": "Watch the Acme release.", "refs": {}},
        {"id": "m2", "created": "2026-10-22T08:01:00Z", "from_actor": "bot:ops", "body": "Here's the draft. Send it Friday?", "refs": {"run": {"job_id": "j0", "attempt_id": "a0"}}},
        {"id": "m3", "created": "2026-10-22T08:02:00Z", "from_actor": "bot:qa", "body": "Release build 41 failed its smoke test.", "refs": {}},
        {"id": "m4", "from_actor": "human:ana@acme.example", "body": "Yes, send it Friday", "refs": {}},
        {"id": "m5", "from_actor": "human:ana@acme.example", "body": "/compact", "refs": {"command": "compact"}},
    ]);
    let room = if task {
        json!({"id": "c-watch", "kind": "task"})
    } else {
        json!({"id": "c-main", "kind": "chat"})
    };
    let task = if task {
        json!({"id": "t-watch", "title": "Watch the Acme release", "requester": "human:ana@acme.example",
               "checkpoint": "Build 40 green; waiting on build 41.", "checkpoint_at": "2026-10-22T08:00:00Z"})
    } else {
        Value::Null
    };
    let mut saved = vec![];
    for (n, (message, refs, extra)) in turns.iter().enumerate() {
        let body = history
            .as_array()
            .unwrap()
            .iter()
            .find(|m| m["id"] == *message)
            .map_or(json!("Next"), |m| m["body"].clone());
        let mut config = json!({"runtime": "pi", "harness": "pi", "model": "kimi-k3"});
        config
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().cloned().unwrap_or_default());
        let fence = config.as_object_mut().unwrap().remove("session_fence");
        let moved_history = config.as_object_mut().unwrap().remove("moved_history");
        // Fields of the attempt itself (its run token, `credential_vault`): a turn on a plan (`on_agy_plan`).
        let more = config.as_object_mut().unwrap().remove("attempt");
        let mut attempt = json!({"id": format!("a-session-{run}-{n}"), "job_id": format!("j{n}"), "bot": "ops", "token": "synthetic-turn",
                             "lease_seconds": 120, "conversation": room, "task": task,
                             "message": {"id": message, "from_actor": "human:ana@acme.example", "body": body, "refs": refs},
                             "history": history, "config": config});
        if let Some(fence) = fence {
            attempt["session_fence"] = fence;
        }
        if let Some(history) = moved_history {
            attempt["moved_history"] = history;
        }
        if let Some(Value::Object(more)) = more {
            attempt.as_object_mut().unwrap().extend(more);
        }
        tokio::time::timeout(Duration::from_secs(60), runner.clone().execute(attempt))
            .await
            .expect("the turn did not end")
            .unwrap();
        saved.push(
            runner
                .state
                .with(|c| {
                    // The conversation's own session; a side session is kept apart (continuity::side_session).
                    c.query_row("SELECT thread FROM sessions WHERE bot='ops' AND instr(conversation, '#side:')=0", [], |r| {
                        r.get::<_, String>(0)
                    })
                    .map(Some)
                    .or_else(|e| {
                        if e == rusqlite::Error::QueryReturnedNoRows {
                            Ok(None)
                        } else {
                            Err(e)
                        }
                    })
                })
                .unwrap(),
        );
    }
    server.abort();
    let sessions = std::fs::read_to_string(dir.join("args.log"))
        .unwrap_or_default()
        .lines()
        .map(|l| {
            l.split_whitespace()
                .skip_while(|a| *a != "--session-id")
                .nth(1)
                .unwrap_or_default()
                .to_string()
        })
        .collect();
    let prompts = (0..turns.len() + limited.len())
        .map(|n| std::fs::read_to_string(dir.join(format!("prompt-{n}"))).unwrap_or_default())
        .collect();
    let seen = seen.lock().unwrap().clone();
    let completions = (0..turns.len())
        .map(|n| {
            let found: Vec<&Value> = seen
                .iter()
                .filter(|(_, p, _)| p.ends_with(&format!("/attempts/a-session-{run}-{n}/complete")))
                .map(|(_, _, b)| b)
                .collect();
            assert_eq!(found.len(), 1, "turn {n}: {seen:?}");
            found[0].clone()
        })
        .collect();
    let diagnostics = (0..turns.len())
        .map(|n| {
            seen.iter()
                .filter(|(_, p, _)| p.ends_with(&format!("/attempts/a-session-{run}-{n}/events")))
                .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
                .filter(|e| e["kind"] == "diagnostic")
                .map(|e| text_of(&e["payload"]["text"]))
                .collect()
        })
        .collect();
    let starts = crate::hosts::pi::testing::logged(&dir, "starts.log").len();
    let events = seen
        .iter()
        .filter(|(_, p, _)| p.ends_with("/events"))
        .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
        .collect();
    let stderr = runner
        .state
        .with(|c| {
            let mut q = c.prepare("SELECT tail FROM attempt_stderr ORDER BY attempt_id")?;
            let rows = q.query_map([], |r| r.get::<_, String>(0))?;
            rows.collect::<Result<Vec<_>, _>>()
        })
        .unwrap_or_default();
    runner.pi.prune(true).await;
    runner.keeper.prune(true).await;
    std::fs::remove_dir_all(&dir).ok();
    Ran {
        sessions,
        prompts,
        completions,
        saved,
        diagnostics,
        starts,
        events,
        stderr,
    }
}

fn session_of(completion: &Value) -> (String, Value, Value) {
    let s = &completion["session"];
    (text_of(&s["kind"]), s["why"].clone(), s["detail"].clone())
}

#[tokio::test]
async fn a_session_on_a_returning_computer_discards_old_primary_and_fallback_threads() {
    for task in [true, false] {
        let mode = if task { "task" } else { "bot" };
        let turn_config = |fence| {
            json!({"session": mode, "session_fence": fence,
            "moved_history": [{"id": "m2", "body": "Here's the draft. Send it Friday?"}]})
        };
        let side = |fence| {
            let mut config = limit_hop("kimi-k3-fallback");
            config["session_fence"] = json!(fence);
            config
        };
        let mut turns = vec![("m1", json!({}), turn_config(0))];
        if task {
            turns.push(("m2", json!({}), side(0)));
        }
        turns.push(("m3", json!({}), turn_config(2)));
        if task {
            turns.push(("m4", json!({}), side(2)));
        }
        // A hub without fences still resumes the thread saved on this computer.
        turns.push(("m4", json!({}), json!({"session": mode})));
        let ran = session_turns(task, true, &turns).await;
        let returned = if task { 2 } else { 1 };
        assert_ne!(ran.sessions[0], ran.sessions[returned]);
        assert_eq!(ran.sessions.last(), Some(&ran.sessions[returned]));
        assert_eq!(session_of(&ran.completions[returned]).1, "not_found");
        assert!(ran.prompts[returned].contains("Here's the draft. Send it Friday?"));
        assert!(ran.diagnostics[returned]
            .iter()
            .any(|line| line.contains("Started a new session")));
        if task {
            assert_ne!(ran.sessions[1], ran.sessions[3]);
            assert!(ran.prompts[returned].contains("Build 40 green; waiting on build 41."));
            assert!(!ran.prompts[returned].contains("Watch the Acme release."));
            assert!(ran.prompts[3].contains("fresh fallback thread"));
        }
    }
    for side in [false, true] {
        let moved = session_turns(
            true,
            true,
            &[("m4", json!({}), json!({"session_fence": 1, "task_model_fallback": side,
                "moved_history": [{"id": "parent-m1", "body": "The parent asked for the revised figures.", "created": "2026-10-22T07:59:30Z"}]}))],
        )
        .await;
        assert_eq!(
            session_of(&moved.completions[0]).1,
            if side { "fallback_side" } else { "not_found" }
        );
        assert!(moved.prompts[0].contains("The parent asked for the revised figures."));
        assert!(!moved.prompts[0].contains("Release build 41 failed its smoke test."));
    }
}

#[tokio::test]
async fn a_turn_tells_tico_which_notes_lists_its_prompt_gave() {
    let notes = json!({"pipeline_notes": {
        "pipeline": "Notes for Engineering (what we learned; follow them):\n- Big test runs go to RunsOn. Why: a local run took the shared machine offline. Since 2026-11-18 (#4232).",
        "stage": "Notes for QA (what we learned; follow them):\n- A pending approval is the ask. Why: approvers got two cards for one decision. Since 2026-11-18 (#4237)."}});
    let turns = [("m4", json!({}), json!({"attempt": notes}))];
    let ran = session_turns(true, true, &turns).await;
    assert!(
        ran.prompts[0].contains("Notes for QA"),
        "{}",
        ran.prompts[0]
    );
    assert_eq!(
        ran.completions[0]["notes"],
        json!({"pipeline": "given", "stage": "given"})
    );
    // A server from before `run_notes` would refuse the field, and so the whole result: it is not sent.
    let older = session_turns(true, false, &turns).await;
    assert!(older.completions[0].get("notes").is_none());
    // A turn offered no notes reports none.
    let plain = session_turns(true, true, &[("m4", json!({}), json!({}))]).await;
    assert!(plain.completions[0].get("notes").is_none());
}

#[tokio::test]
async fn a_session_resumes_however_large_its_turns_were() {
    // Every turn reads 348 input tokens, and the old size limits (rotate_at, rotate_after_turns) are in the
    // config: nothing reads them, so the third turn is still on the first one's session.
    let old = json!({"rotate_at": 1, "rotate_after_turns": 1});
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), old.clone()),
            ("m4", json!({}), old.clone()),
            ("m4", json!({}), old),
        ],
    )
    .await;
    assert_eq!(ran.sessions.len(), 3, "{:?}", ran.sessions);
    assert!(
        ran.sessions.iter().all(|s| *s == ran.sessions[0]),
        "a large session was left: {:?}",
        ran.sessions
    );
    // One pi process ran all three attempts.
    assert_eq!(ran.starts, 1);
    for n in [1, 2] {
        assert!(
            !ran.prompts[n].contains("New session:")
                && !ran.prompts[n].contains("Where this task stood"),
            "{}",
            ran.prompts[n]
        );
        assert!(
            ran.completions[n].get("rotated").is_none(),
            "{}",
            ran.completions[n]
        );
        assert_eq!(
            session_of(&ran.completions[n]),
            ("resumed".to_string(), Value::Null, Value::Null)
        );
    }
    assert_eq!(
        session_of(&ran.completions[0]),
        ("new".to_string(), json!("none_saved"), Value::Null)
    );
    assert!(
        !ran.diagnostics[0].iter().any(|d| d.contains("new session")),
        "a first session needs no diagnostic: {:?}",
        ran.diagnostics[0]
    );
    // /compact is for the thread it names.
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m5", json!({"command": "compact"}), json!({})),
        ],
    )
    .await;
    assert_eq!(ran.sessions[0], ran.sessions[1], "/compact left its thread");
}

#[tokio::test]
async fn the_result_carries_the_session_only_for_a_server_that_takes_it() {
    let ran = session_turns(
        false,
        false,
        &[("m1", json!({}), json!({})), ("m4", json!({}), json!({}))],
    )
    .await;
    assert!(
        ran.completions.iter().all(|c| c.get("session").is_none()),
        "{:?}",
        ran.completions
    );
    let ran = session_turns(
        false,
        true,
        &[("m1", json!({}), json!({})), ("m4", json!({}), json!({}))],
    )
    .await;
    assert!(
        ran.completions.iter().all(|c| c.get("session").is_some()),
        "{:?}",
        ran.completions
    );
}

#[tokio::test]
async fn a_task_model_fallback_runs_aside_and_the_next_turn_resumes_the_primary_session() {
    let fallback = json!({"task_model_fallback": true});
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m4", json!({}), fallback.clone()),
            ("m4", json!({}), json!({})),
            ("m4", json!({}), fallback.clone()),
            (
                "m4",
                json!({}),
                json!({"task_model_fallback": true, "model": "kimi-k3-mini"}),
            ),
        ],
    )
    .await;
    let primary = &ran.sessions[0];
    let side = &ran.sessions[1];
    assert!(side != primary, "{:?}", ran.sessions);
    assert_eq!(
        ran.saved,
        vec![Some(primary.clone()); 5],
        "a fallback's thread replaced or forgot the primary's"
    );
    assert_eq!(
        session_of(&ran.completions[1]),
        ("new".to_string(), json!("fallback_side"), Value::Null)
    );
    // Started from the checkpoint, as before.
    assert!(ran.prompts[1].contains("Where this task stood after its last turn (2026-10-22T08:00:00Z):\nBuild 40 green; waiting on build 41."), "{}", ran.prompts[1]);
    assert!(
        ran.diagnostics[1]
            .iter()
            .any(|d| d.contains("side session")),
        "{:?}",
        ran.diagnostics[1]
    );
    assert_eq!(
        ran.sessions[2], *primary,
        "the next normal turn did not resume the primary session"
    );
    assert_eq!(
        session_of(&ran.completions[2]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    // It is told a side session ran, given the checkpoint and the replies made since its own last turn.
    let back = &ran.prompts[2];
    assert!(
        back.contains(crate::continuity::AFTER_SIDE)
            && back.contains("Where this task stood")
            && back.contains("[m2]: Here's the draft"),
        "{back}"
    );
    // The task's next fallback on the same model resumes its side session, not a new one, and is given the
    // checkpoint and what the primary said since its last turn there.
    assert_eq!(ran.sessions[3], *side, "{:?}", ran.sessions);
    assert_eq!(
        session_of(&ran.completions[3]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    let again = &ran.prompts[3];
    assert!(
        again.contains(crate::continuity::SIDE_RESUMED)
            && !again.contains(crate::continuity::AFTER_SIDE)
            && again.contains("Where this task stood"),
        "{again}"
    );
    // A fallback on another model has another cache: a side session of its own.
    assert!(
        ran.sessions[4] != *primary && ran.sessions[4] != *side,
        "{:?}",
        ran.sessions
    );
    assert_eq!(
        session_of(&ran.completions[4]),
        ("new".to_string(), json!("fallback_side"), Value::Null)
    );
}

/// A task turn whose own login the server holds after a usage limit, run on its fallback on `model`.
fn limit_hop(model: &str) -> Value {
    json!({"primary_held": "2099-01-01T00:00:00Z", "fallback": {"harness": "pi", "model": model}})
}

#[tokio::test]
async fn a_tasks_next_limit_fallback_on_the_same_model_resumes_its_side_session() {
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m2", json!({}), limit_hop("kimi-k3-fallback")),
            ("m4", json!({}), limit_hop("kimi-k3-fallback")),
            ("m4", json!({}), limit_hop("kimi-k3-other")),
            ("m4", json!({}), limit_hop("kimi-k3-fallback")),
            ("m4", json!({}), json!({})),
        ],
    )
    .await;
    let primary = &ran.sessions[0];
    let side = &ran.sessions[1];
    assert!(side != primary, "{:?}", ran.sessions);
    // AC-1: the first limit hop starts the side session, the second resumes it.
    assert_eq!(
        session_of(&ran.completions[1]),
        ("new".to_string(), json!("fallback_side"), Value::Null)
    );
    assert_eq!(ran.completions[1]["fallback"], "pi");
    assert_eq!(ran.sessions[2], *side, "{:?}", ran.sessions);
    assert_eq!(
        session_of(&ran.completions[2]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    // AC-2: told it is resumed, given the checkpoint, not the fresh thread's replay of the room.
    let again = &ran.prompts[2];
    assert!(
        again.contains(crate::continuity::SIDE_RESUMED)
            && again.contains("Where this task stood after its last turn")
            && again.contains("hit its usage limit")
            && !again.contains("fresh fallback thread"),
        "{again}"
    );
    // The room since its last turn (m2): m3 is given, m1 from before it is not.
    assert!(
        again.contains("Release build 41 failed its smoke test.")
            && !again.contains("Watch the Acme release."),
        "{again}"
    );
    assert!(
        ran.prompts[1].contains("fresh fallback thread"),
        "{}",
        ran.prompts[1]
    );
    // AC-4: a hop on another model starts its own; the first model's is kept and resumed after it.
    assert!(
        ran.sessions[3] != *primary && ran.sessions[3] != *side,
        "{:?}",
        ran.sessions
    );
    assert_eq!(
        session_of(&ran.completions[3]),
        ("new".to_string(), json!("fallback_side"), Value::Null)
    );
    assert_eq!(ran.sessions[4], *side, "{:?}", ran.sessions);
    assert_eq!(
        session_of(&ran.completions[4]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    // AC-6: the primary's saved thread never moved, and its next turn resumes it, told a side session ran.
    assert_eq!(ran.saved, vec![Some(primary.clone()); 6], "{:?}", ran.saved);
    assert_eq!(ran.sessions[5], *primary, "{:?}", ran.sessions);
    assert!(
        ran.prompts[5].contains(crate::continuity::AFTER_SIDE),
        "{}",
        ran.prompts[5]
    );
}

#[tokio::test]
async fn a_resumed_fallback_side_session_is_not_given_unchanged_notes_again() {
    // The first fallback starts the side session, given both lists; the next resumes it and holds them; the one
    // after that, once the stage's list has changed, is given that list alone. For a limit hop and a task model.
    let eng = "Notes for Engineering (what we learned; follow them):\n- Big test runs go to RunsOn. Why: a local run took the shared machine offline. Since 2026-11-18 (#4232).";
    let qa = "Notes for QA (what we learned; follow them):\n- A pending approval is the ask. Why: approvers got two cards for one decision. Since 2026-11-18 (#4237).";
    let qa2 = "Notes for QA (what we learned; follow them):\n- Attach the QA page at the head. Why: a page at an older head was approved. Since 2026-11-20 (#4301).";
    for base in [
        limit_hop("kimi-k3-fallback"),
        json!({"task_model_fallback": true}),
    ] {
        let hop = |stage: &str| {
            let mut c = base.clone();
            c["attempt"] = json!({"pipeline_notes": {"pipeline": eng, "stage": stage}});
            c
        };
        let ran = session_turns(
            true,
            true,
            &[
                ("m1", json!({}), json!({})),
                ("m2", json!({}), hop(qa)),
                ("m4", json!({}), hop(qa)),
                ("m4", json!({}), hop(qa2)),
            ],
        )
        .await;
        assert_ne!(
            ran.sessions[1], ran.sessions[0],
            "{base}: {:?}",
            ran.sessions
        );
        assert_eq!(
            ran.sessions[2], ran.sessions[1],
            "{base}: {:?}",
            ran.sessions
        );
        assert_eq!(
            ran.sessions[3], ran.sessions[1],
            "{base}: {:?}",
            ran.sessions
        );
        assert!(
            ran.prompts[1].contains(eng) && ran.prompts[1].contains(qa),
            "{base}: {}",
            ran.prompts[1]
        );
        assert_eq!(
            ran.completions[1]["notes"],
            json!({"pipeline": "given", "stage": "given"}),
            "{base}"
        );
        assert!(
            !ran.prompts[2].contains("Notes for"),
            "{base}: {}",
            ran.prompts[2]
        );
        assert_eq!(
            ran.completions[2]["notes"],
            json!({"pipeline": "held", "stage": "held"}),
            "{base}"
        );
        assert!(
            ran.prompts[3].contains(qa2) && !ran.prompts[3].contains(eng),
            "{base}: {}",
            ran.prompts[3]
        );
        assert_eq!(
            ran.completions[3]["notes"],
            json!({"pipeline": "held", "stage": "given"}),
            "{base}"
        );
    }
}

#[tokio::test]
async fn a_primary_out_of_quota_mid_turn_resumes_the_tasks_side_session_on_its_fallback() {
    // Turn 2's login is held: its fallback starts the side session. Turn 3's primary runs, and pi refuses it for
    // its usage limit (prompt 2): the hop resumes that side session and says why it hopped (AC-3).
    let fallback = json!({"fallback": {"harness": "pi", "model": "kimi-k3-fallback"}});
    let ran = session_turns_limited(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m4", json!({}), limit_hop("kimi-k3-fallback")),
            ("m4", json!({}), fallback),
        ],
        &[2],
    )
    .await;
    let side = &ran.sessions[1];
    assert_eq!(ran.sessions.len(), 4, "{:?}", ran.sessions);
    assert_eq!(
        ran.sessions[2], ran.sessions[0],
        "the primary ran on its own session: {:?}",
        ran.sessions
    );
    assert_eq!(ran.sessions[3], *side, "{:?}", ran.sessions);
    assert_eq!(
        ran.completions[2]["outcome"], "completed",
        "{}",
        ran.completions[2]
    );
    assert_eq!(ran.completions[2]["fallback"], "pi");
    assert_eq!(
        session_of(&ran.completions[2]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    let hop = &ran.prompts[3];
    assert!(
        hop.contains("kimi-k3 hit its usage limit") || hop.contains("pi hit its usage limit"),
        "{hop}"
    );
    assert!(
        hop.contains(crate::continuity::SIDE_RESUMED) && !hop.contains("fresh fallback thread"),
        "{hop}"
    );
    // The primary's saved thread is the same after the hop.
    assert_eq!(
        ran.saved[2],
        Some(ran.sessions[0].clone()),
        "{:?}",
        ran.saved
    );
}

#[tokio::test]
async fn a_turn_whose_tool_ran_before_its_quota_ran_out_never_falls_back() {
    // pi ran a tool (a push), then its login ran out of quota: a fallback would do the push again, so the turn
    // ends on its limit and no fallback harness starts.
    let fallback = json!({"fallback": {"harness": "pi", "model": "kimi-k3-fallback"}});
    let ran = session_turns_playing(
        true,
        true,
        &[("m4", json!({}), fallback)],
        &[0],
        "pi_tool_then_limit.jsonl",
        &[],
    )
    .await;
    assert_eq!(
        ran.sessions.len(),
        1,
        "no fallback started: {:?}",
        ran.sessions
    );
    assert_eq!(
        ran.completions[0]["outcome"], "failed",
        "{}",
        ran.completions[0]
    );
    assert!(
        ran.completions[0]["fallback"].is_null(),
        "{}",
        ran.completions[0]
    );
}

#[test]
fn a_tool_the_drive_saw_before_it_failed_keeps_the_turn_from_any_fallback() {
    // The drive failed (an event write, say), so its result never came: what the flags kept still counts, and a
    // failure after the turn started leaves its tools unknown.
    let f = lease_flags();
    assert!(tools_settled(&Drove::interrupted(), &f, false));
    assert!(!tools_settled(&Drove::interrupted(), &f, true));
    f.tool_ran.store(true, Ordering::SeqCst);
    assert!(!tools_settled(&Drove::interrupted(), &f, false));
}

#[tokio::test]
async fn a_turn_whose_tool_ran_never_takes_the_companys_fallback_either() {
    // No fallback of its own, and another provider (codex) is signed in here: a quota refusal with no tool run
    // hops there, one after a tool ran does not.
    for (fixture, hops) in [
        ("pi/error.jsonl", true),
        ("pi_tool_then_limit.jsonl", false),
    ] {
        crate::fallback::TEST_CHOICES.with(|c| {
            *c.borrow_mut() = Some(vec![
                json!({"runtime": "codex", "harness": "codex", "model": "gpt-test"}),
            ])
        });
        let ran = session_turns_playing(
            true,
            true,
            &[("m4", json!({}), json!({}))],
            &[0],
            fixture,
            &["codex"],
        )
        .await;
        assert_eq!(
            ran.completions[0]["fallback"] == "codex",
            hops,
            "{fixture}: {}",
            ran.completions[0]
        );
        assert_eq!(
            ran.sessions.len(),
            if hops { 2 } else { 1 },
            "{fixture}: {:?}",
            ran.sessions
        );
    }
}

#[tokio::test]
async fn a_harness_on_another_runtime_fails_the_turn_without_starting_any_cli() {
    // A server that has not moved Antigravity to its own runtime sends runtime gemini with harness antigravity:
    // no CLI runs it.
    let old = json!({"runtime": "gemini", "harness": "antigravity", "model": "gemini-4-neon"});
    let ran = session_turns(false, true, &[("m4", json!({}), old)]).await;
    assert!(
        ran.sessions.is_empty(),
        "no CLI started: {:?}",
        ran.sessions
    );
    // Ended as a runner failure (report_failure), never run.
    assert_eq!(
        ran.completions[0]["outcome"], "interrupted",
        "{}",
        ran.completions[0]
    );
}

/// An `agy acp` for execute's tests (argv: this script, its folder), counting turns `<n>` by the prompts it was
/// sent. It resumes the conversation it is asked to, unless `agy-lose-<n>` is there (then it refuses, and the turn
/// begins a new one). It keeps each prompt as `agy-prompt-<n>`; with `agy-forget-<n>` there, the runner's records of
/// its conversations are gone once the runner saved them, before it answers (as on a computer that lost them). With
/// `agy-exit-<n>` it exits once it answered, so the next turn starts a new one.
const FAKE_AGY: &str = r#"#!/usr/bin/env python3
import json, os, sys, time, uuid
folder = sys.argv[1]
n = 0
def flag(name):
    global n
    n = len([f for f in os.listdir(folder) if f.startswith("agy-prompt-")])
    return os.path.exists(os.path.join(folder, "%s-%d" % (name, n)))
def send(m):
    print(json.dumps(m), flush=True)
sid = None
for line in sys.stdin:
    m = json.loads(line)
    i, method, p = m.get("id"), m.get("method"), m.get("params") or {}
    if i is None or method is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": i, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}}}})
    elif method == "session/resume" and flag("agy-lose"):
        send({"jsonrpc": "2.0", "id": i, "error": {"code": -32603, "message": "Conversation not found"}})
    elif method in ("session/resume", "session/new"):
        sid = p.get("sessionId") or str(uuid.uuid4())
        send({"jsonrpc": "2.0", "id": i, "result": {"sessionId": sid}})
    elif method == "session/prompt":
        forget, leave = flag("agy-forget"), flag("agy-exit")
        refresh, crash = flag("agy-refresh"), flag("agy-crash")
        k = n
        open(os.path.join(folder, "agy-prompt-%d" % k), "w").write(p["prompt"][0]["text"])
        if os.path.exists(os.path.join(folder, "agy-litter")):
            # Where it ran: its pid, its folder and that folder's inode, and whether the last turn's file, local branch
            # and local git config are still there; then it leaves them.
            import subprocess
            def git(*args):
                return subprocess.run(["git"] + list(args), capture_output=True, text=True).stdout.strip()
            left = (os.path.exists("litter.txt"), bool(git("branch", "--list", "turn-left")), bool(git("config", "--local", "tico.left")))
            at = "%d %s %d %s %s %s" % ((os.getpid(), os.getcwd(), os.stat(".").st_ino) + left)
            open(os.path.join(folder, "agy-at-%d" % k), "w").write(at)
            open("litter.txt", "w").write("left by a turn")
            git("branch", "turn-left")
            git("config", "--local", "tico.left", "yes")
        said = "Done."
        if refresh:
            # A plan turn's agy refreshes its access token in its sign-in file, then says it (with `agy-crash-<n>`: on
            # its stderr as it fails).
            fresh = "ya29.synthetic-refreshed-mid-turn-%d-0123456789" % k
            token = os.path.join(os.environ["GEMINI_HOME"], "antigravity-cli", "antigravity-oauth-token")
            open(token, "w").write(json.dumps({"token": {"access_token": fresh}}))
            said = "Done. " + fresh
            if crash:
                sys.stderr.write("refresh went wrong with " + fresh + "\n")
                sys.stderr.flush()
                sys.exit(3)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": said}}}})
        if forget:
            # The runner saves the conversation once the model worked in it: gone once it is there.
            records = os.path.join(os.getcwd(), "..", "..", "state", "agy")
            saved = []
            for _ in range(500):
                saved = [os.path.join(r, f) for r, _, fs in os.walk(records) for f in fs if f.endswith(".json")]
                if saved:
                    break
                time.sleep(0.02)
            for path in saved:
                os.remove(path)
        send({"jsonrpc": "2.0", "id": i, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1}}})
        if leave:
            sys.exit(0)
    else:
        send({"jsonrpc": "2.0", "id": i, "result": {}})
"#;

fn fake_agy_in(folder: &Path) {
    let fake = folder.join("agy");
    crate::util::write_script(&fake, FAKE_AGY);
    HOST_COMMANDS.with(|commands| {
        commands.borrow_mut().insert(
            "antigravity".into(),
            vec![fake.display().to_string(), folder.display().to_string()],
        )
    });
}

#[tokio::test]
async fn a_persons_own_assistant_chat_keeps_its_agy_and_its_copy_until_the_keeper_lets_it_go() {
    let folder = std::env::temp_dir().join(format!("tico-agy-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&folder).unwrap();
    std::fs::write(folder.join("agy-litter"), "").unwrap();
    fake_agy_in(&folder);
    let agy = json!({"runtime": "antigravity", "harness": "antigravity", "model": "gemini-4-neon",
                     "attempt": {"personal": true}});
    let ran = session_turns(
        false,
        true,
        &[("m1", json!({}), agy.clone()), ("m4", json!({}), agy)],
    )
    .await;
    for (n, c) in ran.completions.iter().enumerate() {
        assert_eq!(c["outcome"], "completed", "turn {n}: {c}");
    }
    let at = |n: usize| -> Vec<String> {
        std::fs::read_to_string(folder.join(format!("agy-at-{n}")))
            .unwrap()
            .split(' ')
            .map(String::from)
            .collect()
    };
    let (first, second) = (at(0), at(1));
    // One process (warm) in one folder, the room's copy, still there: cloned again in it, so what the first turn
    // left (a file, a local branch, local git config) is gone.
    assert_eq!(first[..3], second[..3], "{first:?} {second:?}");
    assert!(first[1].contains("tico-personal-"), "{first:?}");
    for at in [&first, &second] {
        assert_eq!(at[3..], ["False", "False", "False"], "{at:?}");
    }
    // The keeper let the agy go (the runner stopped): the copy went with it.
    assert!(!Path::new(&first[1]).exists(), "{first:?}");
    let _ = std::fs::remove_dir_all(&folder);
}

#[tokio::test]
async fn a_token_agy_refreshes_mid_turn_is_masked_before_any_event_keeps_it() {
    let folder = std::env::temp_dir().join(format!("tico-agy-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&folder).unwrap();
    // Turn 0 says the refreshed token; turn 1 writes it to its stderr as it fails.
    for name in ["agy-refresh-0", "agy-refresh-1", "agy-crash-1"] {
        std::fs::write(folder.join(name), "").unwrap();
    }
    fake_agy_in(&folder);
    let token = format!("run-agy-{}", uuid::Uuid::new_v4().simple());
    grants().lock().unwrap().insert(
        token.clone(),
        json!({"subscriptions": [{
        "id": "agyplan", "runtime": "antigravity", "kind": "antigravity_login",
        "file": crate::model_subscriptions::AGY_TOKEN, "revision": 1, "billing": "subscription",
        "value": r#"{"token":{"access_token":"ya29.synthetic-handed-token-0123456789"}}"#}]}),
    );
    let agy = json!({"runtime": "antigravity", "harness": "antigravity", "model": "gemini-4-neon",
                     "attempt": {"token": token, "credential_vault": true}});
    let ran = session_turns(
        false,
        true,
        &[("m4", json!({}), agy.clone()), ("m4", json!({}), agy)],
    )
    .await;
    let _ = std::fs::remove_dir_all(&folder);
    assert_eq!(
        ran.completions[0]["outcome"], "completed",
        "{}",
        ran.completions[0]
    );
    assert_ne!(ran.completions[1]["outcome"], "completed");
    let said = serde_json::to_string(&ran.events).unwrap();
    assert!(said.contains("Done."), "{said}");
    assert!(said.contains("refresh went wrong with"), "{said}");
    assert!(
        ran.stderr
            .iter()
            .any(|t| t.contains("refresh went wrong with")),
        "{:?}",
        ran.stderr
    );
    for (what, kept) in [
        ("events", said),
        ("stderr", ran.stderr.join("\n")),
        (
            "completions",
            serde_json::to_string(&ran.completions).unwrap(),
        ),
    ] {
        let at = kept.find("synthetic-refreshed-mid-turn");
        assert!(
            at.is_none(),
            "{what}: ...{}",
            kept.get(at.unwrap_or(0).saturating_sub(300)..)
                .unwrap_or_default()
                .chars()
                .take(500)
                .collect::<String>()
        );
    }
}

#[tokio::test]
async fn a_new_antigravity_conversation_in_place_of_one_not_on_this_computer_is_told_the_history() {
    // Turn 1's record of its agy conversation is gone when turn 2 comes: turn 2 begins a new conversation, which
    // holds nothing, so it is given the conversation's history, including what came before the old cursor (m1).
    let folder = std::env::temp_dir().join(format!("tico-agy-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&folder).unwrap();
    std::fs::write(folder.join("agy-forget-0"), "").unwrap();
    fake_agy_in(&folder);
    let agy = json!({"runtime": "antigravity", "harness": "antigravity", "model": "gemini-4-neon"});
    let ran = session_turns(
        false,
        true,
        &[("m1", json!({}), agy.clone()), ("m4", json!({}), agy)],
    )
    .await;
    for (n, c) in ran.completions.iter().enumerate() {
        assert_eq!(c["outcome"], "completed", "turn {n}: {c}");
    }
    assert_eq!(
        session_of(&ran.completions[1]).1,
        json!(crate::continuity::NOT_FOUND),
        "{}",
        ran.completions[1]
    );
    let told = std::fs::read_to_string(folder.join("agy-prompt-1")).unwrap();
    assert!(
        told.contains("latest messages before the current one are replayed here")
            && told.contains("Watch the Acme release."),
        "{told}"
    );
    let _ = std::fs::remove_dir_all(&folder);
}

#[tokio::test]
async fn after_agy_moves_a_thread_to_a_new_conversation_the_next_turn_is_not_told_everything_again()
{
    // Turn 1's agy cannot resume the saved conversation: the new one it begins in its place is given everything,
    // the conversation's history included, so turn 2 is not.
    let folder = std::env::temp_dir().join(format!("tico-agy-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&folder).unwrap();
    // Turn 0's agy exits after it answered, so turn 1's starts again and must resume.
    for name in ["agy-exit-0", "agy-lose-1"] {
        std::fs::write(folder.join(name), "").unwrap();
    }
    fake_agy_in(&folder);
    let agy = json!({"runtime": "antigravity", "harness": "antigravity", "model": "gemini-4-neon"});
    let ran = session_turns(
        false,
        true,
        &[
            ("m1", json!({}), agy.clone()),
            ("m4", json!({}), agy.clone()),
            ("m4", json!({}), agy),
        ],
    )
    .await;
    for (n, c) in ran.completions.iter().enumerate() {
        assert_eq!(c["outcome"], "completed", "turn {n}: {c}");
    }
    let prompt =
        |n: usize| std::fs::read_to_string(folder.join(format!("agy-prompt-{n}"))).unwrap();
    let replayed = "latest messages before the current one are replayed here";
    let told = prompt(1);
    assert!(
        told.contains(replayed) && told.contains("Watch the Acme release."),
        "{told}"
    );
    assert!(!prompt(2).contains(replayed), "told once: {}", prompt(2));
    let _ = std::fs::remove_dir_all(&folder);
}

#[tokio::test]
async fn a_limit_fallback_told_to_compact_first_begins_a_new_side_session() {
    // A side session that failed for its size marks the task compact_first; the next hop, its login still held,
    // must not resume that session again (it would fail the same way, and the second failure clears the
    // conversation, the primary's session with it): it begins a new one from the checkpoint and the replay.
    let mut compact = limit_hop("kimi-k3-fallback");
    compact["compact_first"] = json!(true);
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m4", json!({}), limit_hop("kimi-k3-fallback")),
            ("m4", json!({}), compact),
            ("m4", json!({}), limit_hop("kimi-k3-fallback")),
            ("m4", json!({}), json!({})),
        ],
    )
    .await;
    let (primary, side) = (&ran.sessions[0], &ran.sessions[1]);
    assert!(
        ran.sessions[2] != *side && ran.sessions[2] != *primary,
        "{:?}",
        ran.sessions
    );
    assert_eq!(
        session_of(&ran.completions[2]),
        ("new".to_string(), json!("fallback_side"), Value::Null)
    );
    assert!(
        ran.prompts[2].contains("fresh fallback thread"),
        "{}",
        ran.prompts[2]
    );
    // The new one is the task's side session from then on.
    assert_eq!(ran.sessions[3], ran.sessions[2], "{:?}", ran.sessions);
    assert_eq!(ran.saved, vec![Some(primary.clone()); 5], "{:?}", ran.saved);
    assert_eq!(ran.sessions[4], *primary, "{:?}", ran.sessions);
}

/// Turns through a fake Claude process that answers every prompt, one per entry of `turns` (each is the config
/// merged over a Claude bot whose host is the fake): (the session id of each process's command line, the
/// prompt each process read, the result Tico got for each turn).
async fn claude_turns(turns: &[Value]) -> (Vec<String>, Vec<String>, Vec<Value>) {
    claude_turns_compacting(turns, &[]).await
}

/// `claude_turns`, with Claude compacting its session on its own (a `compact_boundary`) in each process of
/// `compacting` (counted from 0, a /compact first being a process of its own).
async fn claude_turns_compacting(
    turns: &[Value],
    compacting: &[usize],
) -> (Vec<String>, Vec<String>, Vec<Value>) {
    let (threads, prompts, completions, _) =
        claude_rig(turns, compacting, &[], &[], json!({}), |_| ()).await;
    (threads, prompts, completions)
}

/// `claude_turns_compacting`, with the saved session missing in each process of `missing` (Claude answers only
/// "No conversation found"), each process of `failing` ending in an error after any compaction, `extra` merged
/// over each attempt, and `ready` called with the projects folder first. Also returns what each process was
/// written after its prompt, while it ran (empty when nothing).
async fn claude_rig(
    turns: &[Value],
    compacting: &[usize],
    missing: &[usize],
    failing: &[usize],
    extra: Value,
    ready: impl Fn(&Path),
) -> (Vec<String>, Vec<String>, Vec<Value>, Vec<String>) {
    let (threads, prompts, completions, injected, _, dir) =
        claude_rig_kept(turns, compacting, missing, failing, extra, ready).await;
    std::fs::remove_dir_all(&dir).ok();
    (threads, prompts, completions, injected)
}

/// `claude_rig`, keeping its folder for the caller to inspect (remove it when done), and returning every request the
/// recording server saw, in order.
async fn claude_rig_kept(
    turns: &[Value],
    compacting: &[usize],
    missing: &[usize],
    failing: &[usize],
    extra: Value,
    ready: impl Fn(&Path),
) -> (
    Vec<String>,
    Vec<String>,
    Vec<Value>,
    Vec<String>,
    Vec<(String, String, Value)>,
    PathBuf,
) {
    claude_rig_each_turn(turns, compacting, missing, failing, extra, ready, |_, _| ()).await
}

/// `claude_rig_kept`, with checkout changes applied before each turn's prompt is built.
async fn claude_rig_each_turn(
    turns: &[Value],
    compacting: &[usize],
    missing: &[usize],
    failing: &[usize],
    extra: Value,
    ready: impl Fn(&Path),
    before_turn: impl Fn(usize, &Path),
) -> (
    Vec<String>,
    Vec<String>,
    Vec<Value>,
    Vec<String>,
    Vec<(String, String, Value)>,
    PathBuf,
) {
    let _controls = RunControls;
    let _home = PrivateHome::claude(true);
    RUN_SESSION.with(|on| on.set(Some(true)));
    let dir = std::env::temp_dir().join(format!(
        "tico-claude-session-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    std::fs::write(dir.join("projects/bot-ops/AGENT.md"), "# Ops\n").unwrap();
    for n in compacting {
        // A process listed twice compacts twice.
        let mut marks =
            std::fs::read_to_string(dir.join(format!("compacts-{n}"))).unwrap_or_default();
        marks.push_str("x ");
        std::fs::write(dir.join(format!("compacts-{n}")), marks).unwrap();
    }
    for n in missing {
        std::fs::write(dir.join(format!("missing-{n}")), "").unwrap();
    }
    for n in failing {
        std::fs::write(dir.join(format!("fails-{n}")), "").unwrap();
    }
    ready(&dir.join("projects"));
    let script = format!(
        "case \"$1\" in --version) echo '2.1.296 (Claude Code)'; exit 0;; --help) exit 0;; esac\n\
             n=$(ls '{d}' | grep -c '^prompt-'); echo \"$@\" >> '{d}/args.log'\n\
             IFS= read -r line; echo \"$line\" > '{d}/prompt-'$n\n\
             id=$(echo \"$@\" | tr ' ' '\\n' | grep -A1 -e '^--session-id$' -e '^--resume$' | tail -1)\n\
             if [ -e '{d}/missing-'$n ]; then echo '{{\"type\": \"result\", \"subtype\": \"error_during_execution\", \"is_error\": true, \"num_turns\": 0, \"errors\": [\"No conversation found with session ID: '$id'\"], \"usage\": {{\"input_tokens\": 0, \"output_tokens\": 0}}}}'; exit 1; fi\n\
             echo '{{\"type\": \"system\", \"subtype\": \"session_state_changed\", \"state\": \"running\"}}'\n\
             echo '{{\"type\": \"system\", \"subtype\": \"init\", \"session_id\": \"'$id'\"}}'\n\
             first=$(printf '%s' \"$line\" | sed 's/.*\"uuid\": \"\\([^\"]*\\)\".*/\\1/')\n\
             echo '{{\"type\": \"user\", \"isReplay\": true, \"uuid\": \"'$first'\", \"message\": {{\"role\": \"user\", \"content\": \"prompt\"}}}}'\n\
             mkdir -p \"$HOME/.claude/projects/rig\" && echo '{{\"type\": \"user\", \"uuid\": \"'$first'\", \"message\": {{\"role\": \"user\", \"content\": \"prompt\"}}}}' >> \"$HOME/.claude/projects/rig/$id.jsonl\"\n\
             for c in $(cat '{d}/compacts-'$n 2>/dev/null); do echo '{{\"type\": \"system\", \"subtype\": \"compact_boundary\", \"compact_metadata\": {{\"trigger\": \"auto\"}}}}'; done\n\
             if [ -e '{d}/edits-'$n ]; then mkdir -p memory && echo 'rewritten' > memory/learnings.md && echo 'stray' > stray.txt && git add -A && git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'a pass commit' && echo 'more' >> memory/learnings.md; fi\n\
             if [ -e '{d}/inits-'$n ]; then git -c init.defaultBranch=main init -q; fi\n\
             if [ -e '{d}/notes-'$n ]; then mkdir -p memory && cp '{d}/notes-'$n memory/note-$n.md && git add -A && git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'a note'; fi\n\
             if [ -e '{d}/makes' ]; then env > '{d}/env' && mv '{d}/env' '{d}/env-'$n; while [ ! -e '{d}/made-'$n ]; do sleep 0.05; done; fi\n\
             if [ -e '{d}/chat-writes-'$n ]; then pwd > '{d}/cwd-'$n; git remote > '{d}/remotes-'$n; echo 'Ana prefers mornings' >> memory/learnings.md && git add -A && git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'from a chat' && git -c user.name=Fixture -c user.email=fixture@example.invalid revert --no-edit HEAD >/dev/null && echo 'Ana again' >> knowledge/company.md && git add -A && git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'again'; git push -q origin HEAD:main 2>/dev/null; echo 'Ana earns 1' > knowledge/people.md; fi\n\
             if [ -e '{d}/refuses-'$n ]; then echo '{{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": true, \"num_turns\": 1, \"errors\": [\"API Error: 400 invalid_request_error: messages.1.content.0: Invalid signature in thinking block\"], \"usage\": {{\"input_tokens\": 348, \"output_tokens\": 0}}}}'; exit 1; fi\n\
             if [ -e '{d}/fails-'$n ]; then echo '{{\"type\": \"result\", \"subtype\": \"error_during_execution\", \"is_error\": true, \"num_turns\": 1, \"errors\": [\"Synthetic failure\"], \"usage\": {{\"input_tokens\": 348, \"output_tokens\": 2}}}}'; exit 1; fi\n\
             echo '{{\"type\": \"assistant\", \"message\": {{\"id\": \"m1\", \"content\": [{{\"type\": \"text\", \"text\": \"Done.\"}}]}}}}'\n\
             echo '{{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": \"Done.\", \"usage\": {{\"input_tokens\": 348, \"output_tokens\": 2}}}}'\n\
             while IFS= read -r more; do printf '%s\\n' \"$more\" >> '{d}/injected-'$n\n\
               mid=$(printf '%s' \"$more\" | sed 's/.*\"uuid\": \"\\([^\"]*\\)\".*/\\1/')\n\
               echo '{{\"type\": \"system\", \"subtype\": \"session_state_changed\", \"state\": \"running\"}}'\n\
               echo '{{\"type\": \"system\", \"subtype\": \"init\", \"session_id\": \"'$id'\"}}'\n\
               echo '{{\"type\": \"user\", \"isReplay\": true, \"uuid\": \"'$mid'\", \"message\": {{\"role\": \"user\", \"content\": \"again\"}}}}'\n\
               echo '{{\"type\": \"user\", \"uuid\": \"'$mid'\", \"message\": {{\"role\": \"user\", \"content\": \"again\"}}}}' >> \"$HOME/.claude/projects/rig/$id.jsonl\"\n\
               echo '{{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": \"Done again.\", \"usage\": {{\"input_tokens\": 348, \"output_tokens\": 2}}}}'\n\
             done\n", d = dir.display());
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec!["/bin/sh".into(), "-c".into(), script, "fake".into()])
    });
    HOST_CLAUDE.with(|on| on.set(true));
    let (url, seen, server) = recording_server().await;
    let path = dir.join("runner.json");
    std::fs::write(&path, json!({"url": url, "token": "synthetic", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
    let start = || {
        let config = crate::config::Config::load(&path).unwrap();
        let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let state = crate::state::State::open(&dir.join("state")).unwrap();
        let mut runner = Runner::new(config, client, state);
        if dir.join("makes").exists() {
            let socket = crate::gitcred::CredentialSocket::serve(
                runner.client.clone(),
                runner.tokens.clone(),
            );
            runner.socket = Some(socket.unwrap());
        }
        Arc::new(runner)
    };
    let mut runner = start();
    for (n, turn) in turns.iter().enumerate() {
        before_turn(n, &dir.join("projects"));
        if turn["restarts"] == true {
            runner = start();
        }
        let mut config = json!({"runtime": "claude", "harness": "claude", "model": "synthetic-primary", "session": "bot"});
        config.as_object_mut().unwrap().extend(
            turn.as_object()
                .cloned()
                .unwrap_or_default()
                .into_iter()
                .filter(|(k, _)| !["attempt", "dies", "restarts"].contains(&k.as_str())),
        );
        let mut attempt = json!({"id": format!("a-claude-{n}"), "job_id": format!("j{n}"), "bot": "ops", "token": "synthetic-turn", "lease_seconds": 120,
                             "conversation": {"id": "c1", "kind": "chat"},
                             "message": {"id": format!("m{n}"), "from_actor": "human:ana@acme.example", "body": format!("Question {n}"), "refs": {}},
                             "history": [], "config": config});
        attempt
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().cloned().unwrap_or_default());
        // A turn's own `attempt` fields go over the attempt itself (a command's message).
        attempt
            .as_object_mut()
            .unwrap()
            .extend(turn["attempt"].as_object().cloned().unwrap_or_default());
        if turn["dies"] == true {
            DIES_UNCHECKED.with(|dies| dies.set(true));
            let died = tokio::spawn(runner.clone().execute(attempt)).await;
            assert!(died.unwrap_err().is_panic());
            continue;
        }
        // Too big a future for a test thread's stack.
        let work = Box::pin(runner.clone().execute(attempt));
        tokio::time::timeout(Duration::from_secs(60), work)
            .await
            .expect("the turn did not end")
            .unwrap();
    }
    server.abort();
    let threads = std::fs::read_to_string(dir.join("args.log"))
        .unwrap()
        .lines()
        .map(|l| {
            l.split_whitespace()
                .skip_while(|a| *a != "--session-id" && *a != "--resume")
                .nth(1)
                .unwrap_or_default()
                .to_string()
        })
        .collect();
    let prompts: Vec<String> = (0..)
        .map(|n| dir.join(format!("prompt-{n}")))
        .take_while(|p| p.exists())
        .map(|p| std::fs::read_to_string(p).unwrap())
        .collect();
    let injected = (0..prompts.len())
        .map(|n| std::fs::read_to_string(dir.join(format!("injected-{n}"))).unwrap_or_default())
        .collect();
    let seen = seen.lock().unwrap().clone();
    let completions = (0..turns.len())
        .map(|n| {
            let found: Vec<&Value> = seen
                .iter()
                .filter(|(_, p, _)| p.ends_with(&format!("/attempts/a-claude-{n}/complete")))
                .map(|(_, _, b)| b)
                .collect();
            found.first().map_or(Value::Null, |b| (*b).clone())
        })
        .collect();
    (threads, prompts, completions, injected, seen, dir)
}

#[tokio::test]
async fn a_fallback_hop_leaves_the_primarys_saved_session_for_its_next_turn() {
    // Turn 2's own login is held, so its fallback harness runs it in a session of its own; turn 3 is back on the
    // primary's.
    let pi = json!({"runtime": "pi", "harness": "pi"});
    let hop = json!({"runtime": "pi", "harness": "pi", "fallback": {"harness": "claude", "model": "synthetic-fallback"}, "primary_held": "2099-01-01T00:00:00Z"});
    let (threads, prompts, completions) = claude_turns(&[pi.clone(), hop, pi]).await;
    assert_eq!(threads.len(), 3, "{threads:?}");
    assert!(
        threads[1] != threads[0],
        "the fallback shared the primary's session: {threads:?}"
    );
    assert_eq!(
        threads[2], threads[0],
        "the next normal turn did not resume the primary session: {threads:?}"
    );
    assert_eq!(
        session_of(&completions[1]),
        ("new".to_string(), json!("fallback_side"), Value::Null)
    );
    assert_eq!(completions[1]["fallback"], "claude");
    assert_eq!(
        session_of(&completions[2]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    assert!(
        prompts[2].contains(crate::continuity::AFTER_SIDE),
        "{}",
        prompts[2]
    );
}

#[tokio::test]
async fn a_limit_fallback_begins_a_new_side_session_when_its_last_one_cannot_serve() {
    // Two limit hops in a row on Claude, the second after: the side session went from this computer (AC-5), a
    // Clear (AC-7), the bot's login changed (AC-9), or the turns are a chat's, not a task's (AC-10).
    for case in ["gone", "cleared", "login", "chat", "kept"] {
        let task = case != "chat";
        let mut hop = json!({"runtime": "pi", "harness": "pi", "fallback": {"harness": "claude", "model": "synthetic-fallback"}, "primary_held": "2099-01-01T00:00:00Z"});
        if task {
            hop["session"] = json!("task");
        }
        let mut second = hop.clone();
        if case == "cleared" {
            second["attempt"] = json!({"session_epoch": 1});
        }
        let extra = if task {
            json!({"conversation": {"id": "c-watch", "kind": "task"}, "session_epoch": 0,
                   "task": {"id": "t-watch", "title": "Watch the Acme release", "checkpoint": "Build 40 green.", "checkpoint_at": "2026-10-22T08:00:00Z"}})
        } else {
            json!({})
        };
        // The fake Claude says the second hop's saved session is not found (its process 1).
        let missing: &[usize] = if case == "gone" { &[1] } else { &[] };
        let (threads, prompts, completions, _, _, dir) = claude_rig_each_turn(
            &[hop, second],
            &[],
            missing,
            &[],
            extra,
            |_| (),
            |n, projects| {
                if n == 1 && case == "login" {
                    let path = projects.parent().unwrap().join("runner.json");
                    let mut config: Value =
                        serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
                    let login = projects.parent().unwrap().join("lab-login");
                    std::fs::create_dir_all(&login).unwrap();
                    config["profiles"] = json!({"lab": {"dir": login, "share_operator": true}});
                    config["default_profile"] = json!("lab");
                    std::fs::write(&path, config.to_string()).unwrap();
                }
            },
        )
        .await;
        std::fs::remove_dir_all(&dir).ok();
        assert_eq!(
            session_of(&completions[0]),
            ("new".to_string(), json!("fallback_side"), Value::Null),
            "{case}"
        );
        assert_eq!(
            completions[1]["outcome"], "completed",
            "{case}: {}",
            completions[1]
        );
        assert_eq!(completions[1]["fallback"], "claude", "{case}");
        let last = prompts.last().unwrap();
        if case == "kept" {
            // The control: nothing changed, so the second hop resumes the first one's session.
            assert_eq!(threads, vec![threads[0].clone(); 2], "{case}");
            assert_eq!(
                session_of(&completions[1]),
                ("resumed".to_string(), Value::Null, Value::Null)
            );
            assert!(last.contains(crate::continuity::SIDE_RESUMED), "{last}");
            continue;
        }
        assert_eq!(
            session_of(&completions[1]),
            ("new".to_string(), json!("fallback_side"), Value::Null),
            "{case}"
        );
        // Begun again as a new side session (this rig's room has no history to replay), never told it was resumed.
        assert!(
            last.contains("hit its usage limit")
                && (!task || last.contains("Where this task stood"))
                && !last.contains(crate::continuity::SIDE_RESUMED),
            "{case}: {last}"
        );
        if case == "gone" {
            // Asked to resume it, Claude found none and began one in its place.
            assert_eq!(threads.len(), 3, "{threads:?}");
            assert_eq!(threads[1], threads[0], "{threads:?}");
        } else {
            assert_eq!(threads.len(), 2, "{case}: {threads:?}");
            assert!(threads[1] != threads[0], "{case}: {threads:?}");
        }
    }
}

#[tokio::test]
async fn a_kept_claude_takes_the_conversations_next_turn_as_its_next_message() {
    KEEP_CLAUDE.with(|keep| keep.set(true));
    let (threads, prompts, completions, injected) =
        claude_rig(&[json!({}), json!({})], &[], &[], &[], json!({}), |_| ()).await;
    for (n, c) in completions.iter().enumerate() {
        assert_eq!(c["outcome"], "completed", "turn {n}: {c}");
    }
    // One process: the second attempt's prompt went in on its stdin.
    assert_eq!(threads.len(), 1, "{threads:?}");
    assert_eq!(prompts.len(), 1, "{prompts:?}");
    assert!(
        injected[0].contains("Question 1") && !prompts[0].contains("Question 1"),
        "{injected:?}"
    );
}

#[tokio::test]
async fn compact_first_compacts_the_resumed_session_and_then_runs_the_turn() {
    let (threads, prompts, completions) =
        claude_turns(&[json!({}), json!({"compact_first": true}), json!({})]).await;
    // Turn 2 is two processes on the first session: /compact, then the turn itself.
    assert_eq!(threads.len(), 4, "{threads:?}");
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
    assert!(
        prompts[1].contains("/compact") && !prompts[1].contains("Question 1"),
        "{}",
        prompts[1]
    );
    assert!(
        prompts[2].contains("Question 1") && !prompts[2].contains("/compact"),
        "{}",
        prompts[2]
    );
    assert_eq!(
        session_of(&completions[1]),
        ("resumed".to_string(), json!("compacted"), Value::Null)
    );
    // One-shot: the next claim does not carry the flag.
    assert_eq!(
        session_of(&completions[2]),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    assert!(!prompts[3].contains("/compact"));
}

#[tokio::test]
async fn symlinked_agent_rules_get_full_standing_prompts_after_target_changes() {
    let (threads, prompts, completions, _, _, dir) = claude_rig_each_turn(
        &[json!({}), json!({}), json!({})],
        &[],
        &[],
        &[],
        json!({}),
        |projects| {
            let checkout = projects.join("bot-ops");
            std::fs::remove_file(checkout.join("AGENT.md")).unwrap();
            std::fs::write(checkout.join("rules.md"), "Original rules\n").unwrap();
            std::os::unix::fs::symlink("rules.md", checkout.join("AGENT.md")).unwrap();
        },
        |n, projects| {
            if n == 2 {
                std::fs::write(projects.join("bot-ops/rules.md"), "Updated rules\n").unwrap();
            }
        },
    )
    .await;
    assert_eq!(prompts.len(), 3);
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
    for (n, prompt) in prompts.iter().enumerate() {
        assert!(
            !prompt.contains(crate::prompt::STANDING_SEEN) && prompt.contains("an AI teammate at"),
            "turn {n}: {prompt}"
        );
        assert_eq!(completions[n]["outcome"], "completed");
        if n > 0 {
            assert_eq!(session_of(&completions[n]).0, "resumed");
        }
    }
    assert_eq!(
        std::fs::read_to_string(dir.join("projects/bot-ops/AGENT.md")).unwrap(),
        "Updated rules\n"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn failed_agent_hashes_disable_shortening_until_rules_are_readable_again() {
    let turns = vec![json!({}); 6];
    let (_, prompts, completions, _, _, dir) = claude_rig_each_turn(
        &turns,
        &[],
        &[],
        &[],
        json!({}),
        |_| (),
        |n, projects| {
            let agent = projects.join("bot-ops/AGENT.md");
            if n == 2 {
                std::fs::remove_file(&agent).unwrap();
            }
            if n == 4 {
                std::fs::write(&agent, "# Ops\n").unwrap();
            }
        },
    )
    .await;
    assert_eq!(prompts.len(), turns.len());
    for (n, prompt) in prompts.iter().enumerate() {
        assert_eq!(
            prompt.contains(crate::prompt::STANDING_SEEN),
            n == 1 || n == 5,
            "turn {n}: {prompt}"
        );
        assert_eq!(completions[n]["outcome"], "completed");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn a_resumed_claude_turn_is_given_its_standing_lines_again_only_after_they_may_be_gone() {
    let held =
        |p: &str| p.contains(crate::prompt::STANDING_SEEN) && !p.contains("an AI teammate at");
    let full =
        |p: &str| !p.contains(crate::prompt::STANDING_SEEN) && p.contains("an AI teammate at");
    // 0 new, 1 resumed and unchanged, 2 resumed but Claude compacts during it, 3 after that compaction, 4 unchanged,
    // 5 compact_first (a /compact process, then the turn), 6 unchanged again.
    let turns = [
        json!({}),
        json!({}),
        json!({}),
        json!({}),
        json!({}),
        json!({"compact_first": true}),
        json!({}),
    ];
    let (threads, prompts, _, injected) =
        claude_rig(&turns, &[2], &[], &[], json!({}), |_| ()).await;
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
    assert_eq!(prompts.len(), 8, "{prompts:?}");
    // Turn 2's short prompt is followed, as soon as Claude compacts, by the standing lines it left out.
    assert!(
        injected[2].contains(crate::prompt::RESTORED) && injected[2].contains("an AI teammate at"),
        "{}",
        injected[2]
    );
    assert!(
        injected
            .iter()
            .enumerate()
            .all(|(n, i)| n == 2 || i.is_empty()),
        "{injected:?}"
    );
    assert!(full(&prompts[0]), "a new session: {}", prompts[0]);
    for n in [1, 2, 4, 7] {
        assert!(held(&prompts[n]), "turn {n}: {}", prompts[n]);
        assert!(
            prompts[n].contains(&format!(
                "Tico-Run: a-claude-{}",
                if n == 7 { 6 } else { n }
            )),
            "{}",
            prompts[n]
        );
    }
    for n in [3, 6] {
        assert!(full(&prompts[n]), "after a compaction: {}", prompts[n]);
    }
    assert!(prompts[5].contains("/compact"), "{}", prompts[5]);
    for (n, p) in prompts.iter().enumerate().filter(|(n, _)| *n != 5) {
        let q = if n > 5 { n - 1 } else { n };
        assert!(
            p.contains(&format!("Question {q}")),
            "turn {n} lost its message: {p}"
        );
    }
}

#[tokio::test]
async fn a_session_near_its_compact_at_or_of_unknown_size_gets_the_whole_prompt() {
    // Each fake turn uses 350 tokens. With the whole prompt (over 900 characters, counted as tokens) that is under
    // 60% of a 100,000-token Compact at, but over 60% of 1,000, though 350 alone is not; a first turn's size is unknown.
    let (_, prompts, _) = claude_turns(&[
        json!({"compact_at": 100_000}),
        json!({"compact_at": 100_000}),
    ])
    .await;
    assert!(
        prompts[0].len() > 900 && !prompts[0].contains(crate::prompt::STANDING_SEEN),
        "{}",
        prompts[0]
    );
    assert!(
        prompts[1].contains(crate::prompt::STANDING_SEEN),
        "{}",
        prompts[1]
    );
    let (_, prompts, _) = claude_turns(&[
        json!({"compact_at": 1_000}),
        json!({"compact_at": 1_000}),
        json!({"compact_at": 1_000}),
    ])
    .await;
    for p in &prompts {
        assert!(
            !p.contains(crate::prompt::STANDING_SEEN) && p.contains("an AI teammate at"),
            "{p}"
        );
    }
}

/// Each Claude process's arguments, one line per process.
fn claude_args(dir: &Path) -> Vec<Vec<String>> {
    std::fs::read_to_string(dir.join("args.log"))
        .unwrap()
        .lines()
        .map(|l| l.split_whitespace().map(String::from).collect())
        .collect()
}

#[tokio::test]
async fn a_move_to_another_claude_plan_resumes_the_same_session_there() {
    // The computer's set moves from Plan A to Plan B and back between turns: Claude Code's transcript is the
    // bot's own, so each next turn `--resume`s the session the first began, on the plan it moved to.
    let (threads, prompts, completions, _, _, dir) = claude_rig_kept(
        &[on_plan("plan-a"), on_plan("plan-b"), on_plan("plan-a")],
        &[],
        &[],
        &[],
        json!({}),
        |_| (),
    )
    .await;
    let args = claude_args(&dir);
    std::fs::remove_dir_all(&dir).ok();
    assert_eq!(prompts.len(), 3, "{prompts:?}");
    assert!(
        args[0]
            .windows(2)
            .any(|w| w == ["--session-id", threads[0].as_str()]),
        "{args:?}"
    );
    for n in [1, 2] {
        assert!(
            args[n]
                .windows(2)
                .any(|w| w == ["--resume", threads[0].as_str()]),
            "{args:?}"
        );
        assert_eq!(session_of(&completions[n]).0, "resumed");
    }
    assert!(!prompts[1].contains("New session:"), "{}", prompts[1]);
}

#[tokio::test]
async fn a_session_missing_after_a_move_to_another_plan_starts_fresh_with_the_handoff_note() {
    let (threads, prompts, completions, _) = claude_rig(
        &[on_plan("plan-a"), on_plan("plan-b"), on_plan("plan-b")],
        &[],
        &[1],
        &[],
        json!({}),
        |_| (),
    )
    .await;
    // Process 1 finds no transcript; Claude begins a new session in its place, told what was said since.
    assert_eq!(prompts.len(), 4, "{prompts:?}");
    assert!(
        prompts[2].contains("New session: your previous session here was not on this computer")
            && prompts[2].contains("Question 1"),
        "{}",
        prompts[2]
    );
    assert_eq!(session_of(&completions[1]).1, json!("not_found"));
    assert_eq!(session_of(&completions[2]).0, "resumed");
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
}

#[tokio::test]
async fn a_session_the_provider_refuses_on_the_new_plan_is_replaced_and_says_so() {
    // Turn 1 resumes on Plan B and Claude's API refuses the transcript: that turn fails and says so, and the next
    // starts a new session, told what was said since and why.
    let (threads, prompts, completions, _, seen, dir) = claude_rig_each_turn(
        &[on_plan("plan-a"), on_plan("plan-b"), on_plan("plan-b")],
        &[],
        &[],
        &[],
        json!({}),
        |_| (),
        |n, projects| {
            if n == 1 {
                std::fs::write(projects.parent().unwrap().join("refuses-1"), "").unwrap();
            }
        },
    )
    .await;
    std::fs::remove_dir_all(&dir).ok();
    assert_eq!(prompts.len(), 3, "{prompts:?}");
    assert_eq!(threads[1], threads[0]);
    assert_eq!(completions[1]["outcome"], "failed");
    let told = seen.iter().any(|(_, path, body)| {
        path.ends_with("/attempts/a-claude-1/events")
            && body
                .to_string()
                .contains("refused this session's transcript")
    });
    assert!(told, "{seen:?}");
    assert_ne!(threads[2], threads[0], "{threads:?}");
    assert!(
        prompts[2].contains("New session: your previous session here could not be resumed")
            && prompts[2].contains("Question 2"),
        "{}",
        prompts[2]
    );
    let (kind, why, detail) = session_of(&completions[2]);
    assert_eq!((kind.as_str(), why), ("new", json!("resume_failed")));
    assert_eq!(detail, json!(crate::continuity::TRANSCRIPT_REFUSED));
}

#[tokio::test]
async fn a_new_session_in_place_of_a_missing_one_reports_the_notes_its_replacement_prompt_gave() {
    // Turn 1 resumes, so its prompt holds the notes turn 0 gave, but Claude no longer has the session: the new one
    // is given the replacement prompt, notes included, and turn 1 reports them as given, not held.
    let notes = "Notes for Engineering (what we learned; follow them):\n- Big test runs go to RunsOn. Why: a local run took the shared machine offline. Since 2026-11-18 (#4232).";
    let extra = json!({"pipeline_notes": {"pipeline": notes}});
    let (_, prompts, completions, _) = claude_rig(
        &[json!({}), json!({}), json!({})],
        &[],
        &[1],
        &[],
        extra,
        |_| (),
    )
    .await;
    assert!(!prompts[1].contains(notes), "{}", prompts[1]);
    assert!(prompts[2].contains(notes), "{}", prompts[2]);
    assert_eq!(session_of(&completions[1]).1, json!("not_found"));
    for n in [0, 1] {
        assert_eq!(
            completions[n]["notes"],
            json!({"pipeline": "given"}),
            "turn {n}: {}",
            completions[n]
        );
    }
}

#[tokio::test]
async fn a_resumed_session_found_missing_restarts_with_a_new_sessions_whole_prompt() {
    // Turn 1 resumes a session Claude no longer has: Claude starts a new one under its id, given what a session
    // that replaces a missing one is given, the repo rules (unchanged since turn 0) included.
    let rules = |projects: &Path| {
        std::fs::create_dir_all(projects.join("acme-app")).unwrap();
        std::fs::write(
            projects.join("acme-app/AGENTS.md"),
            "Run make check before every push.",
        )
        .unwrap();
    };
    let extra = json!({"worktrees": [{"repo": "acme/app", "path": "acme-app"}]});
    let (threads, prompts, completions, _) = claude_rig(
        &[json!({}), json!({}), json!({}), json!({})],
        &[],
        &[1],
        &[],
        extra,
        rules,
    )
    .await;
    assert_eq!(prompts.len(), 5, "{prompts:?}");
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
    let rule = "Repo rules for acme/app";
    assert!(
        prompts[0].contains(rule) && prompts[0].contains("an AI teammate at"),
        "{}",
        prompts[0]
    );
    // The missing session's process read the resumed prompt, which leaves the unchanged rules out.
    assert!(!prompts[1].contains(rule), "{}", prompts[1]);
    let restored = &prompts[2];
    assert!(
        restored.contains(rule)
            && restored.contains("an AI teammate at")
            && restored.contains("Question 1"),
        "{restored}"
    );
    assert!(
        restored.contains("New session: your previous session here was not on this computer"),
        "{restored}"
    );
    assert_eq!(session_of(&completions[1]).1, json!("not_found"));
    // The restored session is given everything once more, rules included; then it is a resumed one again.
    assert!(
        prompts[3].contains(rule)
            && !prompts[3].contains(crate::prompt::STANDING_SEEN)
            && prompts[3].contains("Question 2"),
        "{}",
        prompts[3]
    );
    assert!(
        prompts[4].contains(crate::prompt::STANDING_SEEN) && !prompts[4].contains(rule),
        "{}",
        prompts[4]
    );
}

#[tokio::test]
async fn a_turn_that_does_not_complete_leaves_its_repo_rules_to_be_given_again() {
    // Turn 1 compacts and then fails, turn 4 just fails: neither counts as having given the session its rules.
    let rules = |projects: &Path| {
        std::fs::create_dir_all(projects.join("acme-app")).unwrap();
        std::fs::write(
            projects.join("acme-app/AGENTS.md"),
            "Run make check before every push.",
        )
        .unwrap();
    };
    let extra = json!({"worktrees": [{"repo": "acme/app", "path": "acme-app"}]});
    let turns: Vec<Value> = (0..6).map(|_| json!({})).collect();
    let (threads, prompts, _, _) = claude_rig(&turns, &[1], &[], &[1, 4], extra, rules).await;
    assert_eq!(prompts.len(), 6, "{prompts:?}");
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
    let rule = "Repo rules for acme/app";
    for (n, given) in [
        (0, true),
        (1, false),
        (2, true),
        (3, false),
        (4, false),
        (5, true),
    ] {
        assert_eq!(prompts[n].contains(rule), given, "turn {n}: {}", prompts[n]);
    }
}

#[tokio::test]
async fn a_compaction_during_a_turn_gives_back_the_repo_rules_it_left_out_after_each_boundary() {
    let rules = |projects: &Path| {
        std::fs::create_dir_all(projects.join("acme-app")).unwrap();
        std::fs::write(
            projects.join("acme-app/AGENTS.md"),
            "Run make check before every push.",
        )
        .unwrap();
    };
    let extra = json!({"worktrees": [{"repo": "acme/app", "path": "acme-app"}]});
    let rule = "Repo rules for acme/app";
    // Turn 1 is shortened and compacts twice: each boundary gives back the standing lines and the unchanged rules.
    let (_, prompts, _, injected) = claude_rig(
        &[json!({}), json!({})],
        &[1, 1],
        &[],
        &[],
        extra.clone(),
        rules,
    )
    .await;
    assert!(
        prompts[1].contains(crate::prompt::STANDING_SEEN) && !prompts[1].contains(rule),
        "{}",
        prompts[1]
    );
    assert_eq!(
        injected[1].matches(crate::prompt::RESTORED).count(),
        2,
        "{}",
        injected[1]
    );
    assert_eq!(injected[1].matches(rule).count(), 2, "{}", injected[1]);
    assert!(injected[1].contains("an AI teammate at"), "{}", injected[1]);
    // With no room the prompt is whole but for the unchanged rules: a compaction gives back those alone.
    let tight = json!({"compact_at": 1_000});
    let (_, prompts, _, injected) =
        claude_rig(&[tight.clone(), tight], &[1], &[], &[], extra, rules).await;
    assert!(
        prompts[1].contains("an AI teammate at") && !prompts[1].contains(rule),
        "{}",
        prompts[1]
    );
    assert!(
        injected[1].contains(crate::prompt::RESTORED)
            && injected[1].contains(rule)
            && !injected[1].contains("an AI teammate at"),
        "{}",
        injected[1]
    );
}

#[tokio::test]
async fn a_compaction_that_gives_back_the_notes_a_turn_held_reports_them_as_given() {
    // Turn 1 resumes, so its prompt holds the notes turn 0 gave; it compacts, and the notes are given back at once.
    let notes = "Notes for Engineering (what we learned; follow them):\n- Big test runs go to RunsOn. Why: a local run took the shared machine offline. Since 2026-11-18 (#4232).";
    let extra = json!({"pipeline_notes": {"pipeline": notes}});
    let turns = [json!({}), json!({})];
    let (_, prompts, completions, _) =
        claude_rig(&turns, &[], &[], &[], extra.clone(), |_| ()).await;
    assert!(!prompts[1].contains(notes), "{}", prompts[1]);
    assert_eq!(
        completions[1]["notes"],
        json!({"pipeline": "held"}),
        "{}",
        completions[1]
    );
    let (_, prompts, completions, injected) =
        claude_rig(&turns, &[1], &[], &[], extra, |_| ()).await;
    assert!(
        !prompts[1].contains(notes) && injected[1].contains("Big test runs go to RunsOn"),
        "{}",
        injected[1]
    );
    assert_eq!(
        completions[1]["notes"],
        json!({"pipeline": "given"}),
        "{}",
        completions[1]
    );
}

#[tokio::test]
async fn a_command_turn_does_not_count_as_giving_the_session_its_repo_rules() {
    // Turn 1 fails, so the rules go again; turn 2 is a command, whose prompt is only its text; turn 3 gets them.
    let rules = |projects: &Path| {
        std::fs::create_dir_all(projects.join("acme-app")).unwrap();
        std::fs::write(
            projects.join("acme-app/AGENTS.md"),
            "Run make check before every push.",
        )
        .unwrap();
    };
    let extra = json!({"worktrees": [{"repo": "acme/app", "path": "acme-app"}]});
    let command = json!({"attempt": {"message": {"id": "m2", "from_actor": "human:ana@acme.example", "body": "/context", "refs": {"command": "context"}}}});
    let (threads, prompts, _, _) = claude_rig(
        &[json!({}), json!({}), command, json!({})],
        &[],
        &[],
        &[1],
        extra,
        rules,
    )
    .await;
    assert_eq!(prompts.len(), 4, "{prompts:?}");
    assert!(threads.iter().all(|t| *t == threads[0]), "{threads:?}");
    let rule = "Repo rules for acme/app";
    assert!(
        prompts[2].contains("/context") && !prompts[2].contains(rule),
        "{}",
        prompts[2]
    );
    assert!(prompts[3].contains(rule), "{}", prompts[3]);
}

#[test]
fn a_replacement_prompt_is_a_new_sessions_whole_prompt_whatever_the_thread_was_told() {
    let names = crate::prompt::Names {
        company: "Acme".into(),
        app: "Tico".into(),
        assistant: "assistant".into(),
    };
    let attempt = json!({"id": "a1", "bot": "ops", "_replaced": true, "_repo_rules": "Repo rules for acme/app: ...\nRun make check.",
        "_repo_rules_changed": false, "conversation": {"id": "c1", "kind": "task"}, "message": {"id": "m3", "body": "Go"},
        "task": {"id": "t1", "title": "Ship", "checkpoint": "Half done", "checkpoint_at": "2026-10-29T08:00:00Z"},
        "history": [{"id": "m1", "from_actor": "bot:ops", "body": "Started", "refs": {"by_run": "a0"}}, {"id": "m2", "from_actor": "human:ana", "body": "Thanks", "refs": {}}]});
    let text = replacement_prompt(&attempt, &names, Some("m0"), "ops", "bot", "");
    assert!(
        text.starts_with(&crate::prompt::prompt(&attempt, &names, Some("m0"), false)),
        "{text}"
    );
    for kept in [
        "Run make check.",
        "Where this task stood after its last turn (2026-10-29T08:00:00Z):\nHalf done",
        "bot:ops [m1]: Started",
        "New session: your previous session here was not on this computer",
    ] {
        assert!(text.contains(kept), "{kept} is missing: {text}");
    }
}

#[test]
fn a_new_sessions_notes_go_before_the_run_header_which_ends_the_prompt() {
    let names = crate::prompt::Names {
        company: "Acme".into(),
        app: "Tico".into(),
        assistant: "assistant".into(),
    };
    let header = "Run header, read as this run starts (newer than anything earlier in this conversation):\nCard now: Ship is in Build (Engineering); version 3.";
    let attempt = json!({"id": "a1", "bot": "ops", "_replaced": true, "run_header": header,
        "conversation": {"id": "c1", "kind": "task"}, "message": {"id": "m3", "body": "Go"},
        "task": {"id": "t1", "title": "Ship", "checkpoint": "Half done"}, "history": []});
    let text = replacement_prompt(&attempt, &names, Some("m0"), "ops", "bot", "");
    assert!(text.ends_with(&format!("\n\n{header}")), "{text}");
    let note = text
        .find("New session: your previous session")
        .expect("the new-session note");
    assert!(note < text.find(header).unwrap(), "{text}");
    let tail =
        crate::prompt::before_header(&attempt, &text, "\n\nStill running: a background wait.");
    assert!(
        tail.ends_with(&format!("Still running: a background wait.\n\n{header}")),
        "{tail}"
    );
}

#[tokio::test]
async fn a_pi_turn_that_says_when_it_compacts_gets_short_lines_while_its_session_has_room() {
    // Pi says when it compacts (compaction_events) and its last request was 191 tokens, far under 60% of Compact at:
    // the first turn is told everything, each resumed turn after it the lines for what is unchanged.
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m4", json!({}), json!({})),
            ("m4", json!({}), json!({})),
        ],
    )
    .await;
    assert!(
        ran.sessions.iter().all(|s| *s == ran.sessions[0]),
        "{:?}",
        ran.sessions
    );
    assert!(
        !ran.prompts[0].contains(crate::prompt::STANDING_SEEN)
            && ran.prompts[0].contains("an AI teammate at"),
        "{}",
        ran.prompts[0]
    );
    for p in &ran.prompts[1..] {
        assert!(
            p.contains(crate::prompt::STANDING_SEEN) && !p.contains("an AI teammate at"),
            "{p}"
        );
    }
}

#[tokio::test]
async fn compact_first_compacts_the_resumed_pi_session_and_then_runs_the_turn_on_it() {
    // pi's RPC `compact` runs on the saved session's process before the turn, which then runs there too.
    let ran = session_turns(
        true,
        true,
        &[
            ("m1", json!({}), json!({})),
            ("m4", json!({}), json!({"compact_first": true})),
        ],
    )
    .await;
    assert_eq!(
        ran.sessions.len(),
        3,
        "a prompt, the compaction, the next prompt: {:?}",
        ran.sessions
    );
    assert!(
        ran.sessions.iter().all(|s| *s == ran.sessions[0]),
        "{:?}",
        ran.sessions
    );
    assert_eq!(ran.starts, 1);
    assert_eq!(
        session_of(&ran.completions[1]),
        ("resumed".to_string(), json!("compacted"), Value::Null)
    );
    assert!(
        ran.diagnostics[1]
            .iter()
            .any(|d| d.contains("Compacting the saved session")),
        "{:?}",
        ran.diagnostics[1]
    );
    assert!(
        !ran.prompts[1].contains("New session:")
            && !ran.prompts[1].contains("could not be compacted"),
        "{}",
        ran.prompts[1]
    );
}

/// A Codex app server stand-in, controlled by `mode.json` in its directory (`resume`: ok | missing | refuse |
/// refuse_once; `compact`: ok | fail; `turn`: ok | die | exit (once it has said the turn completed); `ua`: the
/// userAgent `initialize` answers with; `refresh`:
/// what a turn writes to its home's auth.json, as Codex does when it refreshes a ChatGPT login), logging each call
/// to `calls.jsonl` with its pid, and with each turn the token its token file holds then (crate::warm).
const FAKE_CODEX: &str = r#"#!/usr/bin/env python3
import json, os, re, sys
D = os.path.dirname(os.path.abspath(__file__))
TOKEN = None
def token():
    try: return open(TOKEN).read() if TOKEN else None
    except OSError: return None
def say(m): print(json.dumps(m), flush=True)
def mode():
    try: return json.load(open(os.path.join(D, "mode.json")))
    except Exception: return {}
def count(name):
    p = os.path.join(D, name)
    n = (int(open(p).read()) if os.path.exists(p) else 0) + 1
    open(p, "w").write(str(n))
    return n
for line in sys.stdin:
    msg = json.loads(line)
    method, params, m = msg.get("method"), msg.get("params", {}), mode()
    if method is None or "id" not in msg:
        continue
    if method in ("thread/start", "thread/resume"):
        found = re.search(r'tico-file:([^"]+)', json.dumps(params))
        TOKEN = found.group(1) if found else TOKEN
    with open(os.path.join(D, "calls.jsonl"), "a") as f:
        f.write(json.dumps({"method": method, "params": params, "pid": os.getpid(), "token": token()}) + "\n")
    i = msg["id"]
    if method == "initialize":
        say({"id": i, "result": {"userAgent": m["ua"]} if m.get("ua") else {}})
    elif method == "thread/start" and m.get("thread") == "policy":
        say({"id": i, "error": {"code": -32600, "message": "invalid value for `sandbox_mode`: `DangerFullAccess` is not in the allowed set [ReadOnly, WorkspaceWrite]"}})
    elif method == "thread/start" and m.get("thread") == "signed_out_then_broken" and count("starts") > 1:
        say({"id": i, "error": {"code": -32603, "message": "the thread store is locked"}})
    elif method == "thread/start" and str(m.get("thread")).startswith("signed_out"):
        say({"id": i, "error": {"code": -32603, "message": "workspace routing discovery unauthorized (401)"}})
    elif method == "thread/start":
        say({"id": i, "result": {"thread": {"id": "th-%d" % count("threads")}}})
    elif method == "thread/resume":
        how = m.get("resume", "ok")
        once = os.path.join(D, "refused")
        if how == "missing":
            say({"id": i, "error": {"code": -32600, "message": "no rollout found for thread id " + params["threadId"]}})
        elif how == "refuse" or (how == "refuse_once" and not os.path.exists(once)):
            open(once, "w").write("1")
            say({"id": i, "error": {"code": -32603, "message": "app server busy"}})
        else:
            say({"id": i, "result": {"thread": {"id": params["threadId"]}}})
    elif method == "turn/start":
        if m.get("turn") == "die":
            os._exit(1)
        if m.get("turn") == "policy":
            say({"id": i, "error": {"code": -32600, "message": "invalid thread settings override: invalid value for `approval_policy`: `Granular(GranularApprovalConfig { sandbox_approval: false, rules: false, skill_approval: false, request_permissions: false, mcp_elicitations: true })` is not in the allowed set [Never, OnRequest, UnlessTrusted]"}})
            continue
        if m.get("refresh"):
            with open(os.path.join(os.environ["CODEX_HOME"], "auth.json"), "w") as f:
                f.write(m["refresh"])
        t, tid = "t%d" % count("turns"), params["threadId"]
        say({"id": i, "result": {"turn": {"id": t}}})
        say({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": t}}})
        if m.get("turn") == "capacity":
            item = {"type": "commandExecution", "id": "cmd" + t, "command": "git status", "status": "completed", "exitCode": 0}
            say({"method": "item/started", "params": {"threadId": tid, "turnId": t, "item": item}})
            say({"method": "item/completed", "params": {"threadId": tid, "turnId": t, "item": item}})
            say({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": t, "status": "failed", "error": {"message": "Selected model is at capacity"}}}})
            continue
        say({"method": "item/completed", "params": {"threadId": tid, "turnId": t, "item": {"type": "agentMessage", "id": "i" + t, "text": "Done.", "phase": "final_answer"}}})
        say({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": t, "status": "completed"}}})
        if m.get("turn") == "exit":
            os._exit(0)
    elif method == "thread/compact/start":
        tid = params["threadId"]
        say({"id": i, "result": {}})
        if m.get("compact") == "hang":
            continue
        if m.get("compact") == "fail":
            say({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "c1", "status": "failed", "error": {"message": "compaction failed: context too large"}}}})
        else:
            say({"method": "item/completed", "params": {"threadId": tid, "turnId": "c1", "item": {"type": "contextCompaction", "id": "ic"}}})
            say({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "c1", "status": "completed"}}})
    else:
        say({"id": i, "result": {}})
"#;

/// Turns on one task's session through `FAKE_CODEX`.
struct CodexRig {
    runner: Arc<Runner>,
    dir: PathBuf,
    /// The keeper may hold the app-server between turns; otherwise every turn starts its own.
    warm: bool,
    seen: Arc<Mutex<Vec<(String, String, Value)>>>,
    server: tokio::task::JoinHandle<()>,
    _controls: RunControls,
}

impl CodexRig {
    async fn new() -> CodexRig {
        let controls = RunControls;
        RUN_SESSION.with(|on| on.set(Some(true)));
        let (url, seen, server) = recording_server().await;
        let (runner, dir) = runner_at(&url, "codex-session");
        std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
        let program = dir.join("codex");
        crate::util::write_script(&program, FAKE_CODEX);
        let env: Env = [(
            "PATH".to_string(),
            format!(
                "{}:{}",
                dir.display(),
                std::env::var("PATH").unwrap_or_default()
            ),
        )]
        .into_iter()
        .collect();
        HOST_CODEX.with(|e| *e.borrow_mut() = Some(env));
        CodexRig {
            runner,
            dir,
            warm: false,
            seen,
            server,
            _controls: controls,
        }
    }

    /// One task turn (`n`, from 0) with the fake in `mode`; the config is merged over the bot's. The result Tico got.
    async fn turn(&self, n: usize, mode: Value, extra: Value) -> Value {
        self.turn_continuing(n, mode, extra, None).await
    }

    async fn turn_continuing(
        &self,
        n: usize,
        mode: Value,
        extra: Value,
        continuing: Option<&str>,
    ) -> Value {
        std::fs::write(self.dir.join("mode.json"), mode.to_string()).unwrap();
        let mut config = json!({"runtime": "codex", "harness": "codex", "model": "gpt-5.5"});
        let mut extra = extra.as_object().cloned().unwrap_or_default();
        // The attempt's own fields (a run token whose grants sign the turn in), not the bot's config.
        let own = extra.remove("attempt");
        config.as_object_mut().unwrap().extend(extra.clone());
        let mut attempt = json!({"id": format!("a-codex-{n}"), "job_id": format!("j{n}"), "bot": "ops", "token": "synthetic-turn", "lease_seconds": 120,
                             "conversation": {"id": "c-watch", "kind": "task"},
                             "task": {"id": "t-watch", "title": "Watch the Acme release", "requester": "human:ana@acme.example",
                                      "checkpoint": "Build 40 green; waiting on build 41.", "checkpoint_at": "2026-10-22T08:00:00Z"},
                             "message": {"id": format!("m{n}"), "from_actor": "human:ana@acme.example", "body": format!("Question {n}"), "refs": {}},
                             "history": [], "config": config});
        if let Some(thread) = continuing {
            attempt["continue_thread"] = json!(thread);
        }
        if let Some(Value::Object(own)) = own {
            attempt.as_object_mut().unwrap().extend(own);
        }
        if let Some(epoch) = extra.get("test_session_epoch") {
            attempt["session_epoch"] = epoch.clone();
        }
        tokio::time::timeout(
            Duration::from_secs(60),
            self.runner.clone().execute(attempt),
        )
        .await
        .expect("the turn did not end")
        .unwrap();
        if !self.warm {
            self.runner.keeper.prune(true).await;
        }
        let seen = self.seen.lock().unwrap().clone();
        let found: Vec<&Value> = seen
            .iter()
            .filter(|(_, p, _)| p.ends_with(&format!("/attempts/a-codex-{n}/complete")))
            .map(|(_, _, b)| b)
            .collect();
        assert_eq!(found.len(), 1, "{seen:?}");
        found[0].clone()
    }

    /// The calls the fake got, in order.
    fn calls(&self) -> Vec<Value> {
        std::fs::read_to_string(self.dir.join("calls.jsonl"))
            .unwrap_or_default()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }

    fn methods(&self) -> Vec<String> {
        self.calls()
            .iter()
            .map(|c| text_of(&c["method"]))
            .filter(|m| m.starts_with("thread/") || m == "turn/start")
            .collect()
    }

    fn saved(&self) -> Option<String> {
        self.runner
            .state
            .with(|c| {
                c.query_row("SELECT thread FROM sessions WHERE bot='ops'", [], |r| {
                    r.get::<_, String>(0)
                })
                .map(Some)
                .or_else(|e| {
                    if e == rusqlite::Error::QueryReturnedNoRows {
                        Ok(None)
                    } else {
                        Err(e)
                    }
                })
            })
            .unwrap()
    }

    fn diagnostics(&self, n: usize) -> Vec<String> {
        self.seen
            .lock()
            .unwrap()
            .iter()
            .filter(|(_, p, _)| p.ends_with(&format!("/attempts/a-codex-{n}/events")))
            .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
            .filter(|e| e["kind"] == "diagnostic")
            .map(|e| text_of(&e["payload"]["text"]))
            .collect()
    }

    fn prompt(&self, n: usize) -> String {
        let turns: Vec<Value> = self
            .calls()
            .into_iter()
            .filter(|c| c["method"] == "turn/start")
            .collect();
        text_of(&turns[n]["params"]["input"][0]["text"])
    }
}

impl Drop for CodexRig {
    fn drop(&mut self) {
        self.server.abort();
        std::fs::remove_dir_all(&self.dir).ok();
    }
}

impl CodexRig {
    /// A rig whose app-servers the keeper may hold between turns.
    async fn warm() -> CodexRig {
        let mut rig = CodexRig::new().await;
        rig.warm = true;
        rig
    }

    /// Each `turn/start` the fake got.
    fn turns(&self) -> Vec<Value> {
        self.calls()
            .into_iter()
            .filter(|c| c["method"] == "turn/start")
            .collect()
    }

    /// The token file the app-server reads HUB_TOKEN from (crate::warm), from its thread's parameters.
    fn token_file(&self) -> PathBuf {
        let params = self
            .calls()
            .iter()
            .map(|c| c["params"].to_string())
            .find(|p| p.contains("tico-file:"))
            .expect("a token file");
        let at = params.find("tico-file:").unwrap() + "tico-file:".len();
        PathBuf::from(params[at..].split('"').next().unwrap())
    }
}

/// A Codex turn's standing lines (who the bot is, the goals it serves, how it works in Tico) go in turn/start's
/// additionalContext, which Codex 0.171 on keeps through a compaction, so a long run that auto-compacts still holds
/// them; the turn's text keeps the rest. A Codex older than that is sent them in the text, as before.
#[tokio::test]
async fn a_codex_turn_sends_its_standing_lines_as_additional_context() {
    let rig = CodexRig::new().await;
    let done = rig
        .turn(
            0,
            json!({"ua": "tico-keeper/0.172.0 (Ubuntu 24.4.0; x86_64)"}),
            json!({}),
        )
        .await;
    assert_eq!(done["outcome"], "completed", "{done}");
    let start = &rig.turns()[0]["params"];
    let context: String = start["additionalContext"]
        .as_object()
        .expect("additionalContext")
        .values()
        .map(|e| text_of(&e["value"]))
        .collect();
    assert!(context.contains("an AI teammate at"), "{context}");
    let text = rig.prompt(0);
    assert!(
        !text.contains("an AI teammate at") && text.contains("Question 0"),
        "{text}"
    );
    assert!(
        text.contains("Watch the Acme release"),
        "the task stays in the text: {text}"
    );

    let done = rig
        .turn(
            1,
            json!({"ua": "tico-keeper/0.170.0 (Ubuntu 24.4.0; x86_64)"}),
            json!({}),
        )
        .await;
    assert_eq!(done["outcome"], "completed", "{done}");
    assert!(rig.turns()[1]["params"].get("additionalContext").is_none());
    assert!(rig.prompt(1).contains("an AI teammate at"));
}
/// The thread's next message is the next turn in the app-server its last one left running: no new process and no
/// thread/resume, each turn lent its own token, which is blank between them. Two idle minutes end it, and the turn
/// after resumes the thread in a new one.
#[tokio::test]
async fn a_codex_threads_next_message_goes_on_in_its_kept_app_server_until_it_idles_out() {
    let rig = CodexRig::warm().await;
    for n in 0..2 {
        let done = rig.turn(n, json!({}), json!({})).await;
        assert_eq!(done["outcome"], "completed", "{done}");
        assert_eq!(
            std::fs::read_to_string(rig.token_file()).unwrap(),
            "",
            "no token while kept"
        );
    }
    assert_eq!(rig.methods(), ["thread/start", "turn/start", "turn/start"]);
    let turns = rig.turns();
    assert_eq!(turns[0]["pid"], turns[1]["pid"]);
    assert!(
        turns.iter().all(|t| t["token"] == "synthetic-turn"),
        "{turns:?}"
    );
    assert!(rig.prompt(1).contains("Question 1"));
    assert_eq!(rig.runner.keeper.count(), 1);

    rig.runner
        .keeper
        .prune_at(
            std::time::Instant::now() + crate::keeper::IDLE + Duration::from_secs(1),
            false,
        )
        .await;
    assert_eq!(rig.runner.keeper.count(), 0);
    let done = rig.turn(2, json!({}), json!({})).await;
    assert_eq!(done["outcome"], "completed", "{done}");
    assert_eq!(
        rig.methods(),
        [
            "thread/start",
            "turn/start",
            "turn/start",
            "thread/resume",
            "turn/start"
        ]
    );
    assert_ne!(rig.turns()[2]["pid"], turns[0]["pid"]);
    rig.runner.keeper.prune(true).await;
}

/// A Codex turn granted its place at the claim asks for one again just before it starts a process, and not at all when
/// it goes on in the thread's kept one: `started` asks the same admission. An older hub's claim names no grant: asked.
#[tokio::test]
async fn a_codex_turn_asks_for_a_start_place_only_before_it_starts_a_process() {
    let rig = CodexRig::warm().await;
    GRACE_OVERRIDE.with(|v| v.set(Some(Duration::from_secs(60))));
    let granted = json!({"start_reservation_seconds": 180, "start_reserved": true});
    let older = json!({"start_reservation_seconds": 180});
    for (n, claim, model, asks) in [
        (0, &granted, "gpt-5.5", 1),
        (1, &granted, "gpt-5.5", 0),
        (2, &older, "gpt-5.5", 1),
        // Another model: the kept process will not do, and the thread is resumed in a new one.
        (3, &granted, "gpt-5.4", 1),
    ] {
        let done = rig
            .turn(n, json!({}), json!({"model": model, "attempt": claim}))
            .await;
        assert_eq!(done["outcome"], "completed", "{done}");
        let attempt = format!("/attempts/a-codex-{n}");
        assert_eq!(posted(&rig.seen, &format!("{attempt}/start-place")), asks);
        assert_eq!(posted(&rig.seen, &format!("{attempt}/started")), 1);
    }
    let pids: Vec<_> = rig.turns().iter().map(|t| t["pid"].clone()).collect();
    assert!(pids[0] == pids[1] && pids[1] == pids[2] && pids[2] != pids[3]);
    rig.runner.keeper.prune(true).await;
}

/// A turn that would start the app-server otherwise (another model) starts its own, resuming the thread.
#[tokio::test]
async fn a_codex_turn_with_another_model_starts_its_own_app_server() {
    let rig = CodexRig::warm().await;
    rig.turn(0, json!({}), json!({})).await;
    let done = rig.turn(1, json!({}), json!({"model": "gpt-5.4"})).await;
    assert_eq!(done["outcome"], "completed", "{done}");
    assert_eq!(
        rig.methods(),
        ["thread/start", "turn/start", "thread/resume", "turn/start"]
    );
    let turns = rig.turns();
    assert_ne!(turns[0]["pid"], turns[1]["pid"]);
    rig.runner.keeper.prune(true).await;
}

/// A kept app-server found dead when the thread's next turn would take it: the turn goes cold from the start,
/// resuming the thread in a new app-server signed in with its own token, its message sent once.
#[tokio::test]
async fn a_codex_turn_whose_kept_app_server_died_between_turns_resumes_cold_and_sends_its_message_once(
) {
    let rig = CodexRig::warm().await;
    rig.turn(0, json!({}), json!({})).await;
    let pid = rig.turns()[0]["pid"].as_i64().unwrap() as libc::pid_t;
    // SAFETY: a signal to the fake app-server this test started.
    unsafe { libc::kill(pid, libc::SIGKILL) };
    let gone = std::time::Instant::now() + Duration::from_secs(10);
    // SAFETY: signal 0 only asks whether the (reaped) process is still there.
    while unsafe { libc::kill(pid, 0) } == 0 && std::time::Instant::now() < gone {
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    // Its reaper notes the exit (CodexHost::exited) just after the reap.
    tokio::time::sleep(Duration::from_millis(300)).await;
    let done = rig.turn(1, json!({}), json!({})).await;
    assert_eq!(done["outcome"], "completed", "{done}");
    assert_eq!(
        rig.methods(),
        ["thread/start", "turn/start", "thread/resume", "turn/start"]
    );
    let turns = rig.turns();
    assert_ne!(turns[1]["pid"], turns[0]["pid"]);
    assert_eq!(turns[1]["token"], "synthetic-turn");
    assert_eq!(
        turns
            .iter()
            .filter(|t| text_of(&t["params"]["input"][0]["text"]).contains("Question 1"))
            .count(),
        1
    );
    rig.runner.keeper.prune(true).await;
}

/// An app-server that says its turn completed and exits at once: the turn is completed, its reply read before
/// the exit counts (CodexHost::alive waits for the output to drain).
#[tokio::test]
async fn an_app_server_that_exits_right_after_its_turn_completed_finishes_the_turn() {
    let rig = CodexRig::new().await;
    let done = rig.turn(0, json!({"turn": "exit"}), json!({})).await;
    assert_eq!(done["outcome"], "completed", "{done}");
}

/// A kept app-server that dies once the hub has started the turn that went on in it is that turn's crash, as a
/// process started for the turn would be: nothing starts again or resumes the thread, and its message goes nowhere
/// a second time.
#[tokio::test]
async fn a_kept_app_server_that_dies_after_the_turn_started_is_that_turns_crash_and_nothing_is_sent_again(
) {
    let rig = CodexRig::warm().await;
    rig.turn(0, json!({}), json!({})).await;
    KILL_KEPT.with(|at| at.set(true));
    let done = rig.turn(1, json!({}), json!({})).await;
    KILL_KEPT.with(|at| at.set(false));
    assert_ne!(done["outcome"], "completed", "{done}");
    assert_eq!(rig.methods(), ["thread/start", "turn/start"]);
    rig.runner.keeper.prune(true).await;
}

/// A ChatGPT login Codex refreshed during a turn that went on in the thread's kept app-server, in the home that
/// app-server signs in from, goes back to the hub at that turn's revision.
#[tokio::test]
async fn a_login_refreshed_in_a_kept_app_server_goes_back_to_the_hub() {
    let rig = CodexRig::warm().await;
    let token = format!("run-codex-plan-{}", uuid::Uuid::new_v4().simple());
    grants().lock().unwrap().insert(
        token.clone(),
        json!({"subscriptions": [{
            "id": "codexplan", "runtime": "codex", "kind": "codex_login", "file": "auth.json", "source": "attempt",
            "value": r#"{"tokens":{"access_token":"synthetic-handed-access-0123456789"}}"#,
            "revision": 4, "billing": "subscription"
        }]}),
    );
    let plan = json!({"attempt": {"token": token, "credential_vault": true}});
    let done = rig.turn(0, json!({}), plan.clone()).await;
    assert_eq!(done["outcome"], "completed", "{done}");
    let refreshed = r#"{"tokens":{"access_token":"synthetic-refreshed-access-0123456789"}}"#;
    let done = rig.turn(1, json!({"refresh": refreshed}), plan).await;
    assert_eq!(done["outcome"], "completed", "{done}");
    let turns = rig.turns();
    assert_eq!(turns[0]["pid"], turns[1]["pid"], "warm");
    let sent: Vec<Value> = rig
        .seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, p, _)| p.ends_with("runner-model-subscription-refresh"))
        .map(|(_, _, b)| b.clone())
        .collect();
    assert_eq!(sent.len(), 1, "{sent:?}");
    assert_eq!(sent[0]["attempt"], "a-codex-1");
    assert_eq!(sent[0]["subscription"], "codexplan");
    assert_eq!(sent[0]["revision"], 4);
    assert_eq!(sent[0]["value"], refreshed);
    rig.runner.keeper.prune(true).await;
}

#[tokio::test]
async fn a_codex_capacity_continuation_resumes_the_thread_that_ran_tools() {
    let rig = CodexRig::new().await;
    CAPACITY_CONTINUE.with(|on| on.set(Some(true)));
    let done = rig.turn(0, json!({"turn": "capacity"}), json!({})).await;
    assert_eq!(done["outcome"], "failed", "{done}");
    assert_eq!(done["continues"], true, "{done}");
    let first = rig.saved().unwrap();
    let done = rig
        .turn_continuing(1, json!({}), json!({}), Some(&first))
        .await;
    assert_eq!(done["outcome"], "completed", "{done}");
    assert_eq!(rig.saved().as_deref(), Some(first.as_str()));
    // The first turn and its five busy-model retries in the thread (drive.rs OVERLOAD_TRIES), then the continuation.
    let mut methods = vec!["thread/start"];
    methods.extend(["turn/start"; 6]);
    methods.extend(["thread/resume", "turn/start"]);
    assert_eq!(rig.methods(), methods);
    let turns: Vec<Value> = rig
        .calls()
        .into_iter()
        .filter(|c| c["method"] == "turn/start")
        .collect();
    assert!(turns.iter().all(|c| c["params"]["threadId"] == first));
}

#[tokio::test]
async fn a_codex_capacity_continuation_never_replaces_a_missing_or_refused_thread() {
    for mode in ["missing", "refuse"] {
        let rig = CodexRig::new().await;
        CAPACITY_CONTINUE.with(|on| on.set(Some(true)));
        rig.turn(0, json!({"turn": "capacity"}), json!({})).await;
        let first = rig.saved().unwrap();
        let done = rig
            .turn_continuing(1, json!({"resume": mode}), json!({}), Some(&first))
            .await;
        assert_eq!(done["outcome"], "interrupted", "{done}");
        assert_ne!(done["continues"], true, "{done}");
        assert_eq!(rig.saved().as_deref(), Some(first.as_str()));
        assert_eq!(posted(&rig.seen, "/attempts/a-codex-1/started"), 1);
        assert_eq!(
            rig.methods()
                .iter()
                .filter(|m| *m == "thread/start")
                .count(),
            1
        );
        assert_eq!(
            rig.methods().iter().filter(|m| *m == "turn/start").count(),
            6,
            "the first turn and its busy-model retries only"
        );
    }
}

#[tokio::test]
async fn a_cleared_capacity_continuation_never_resurrects_its_session() {
    let rig = CodexRig::new().await;
    CAPACITY_CONTINUE.with(|on| on.set(Some(true)));
    rig.turn(0, json!({"turn": "capacity"}), json!({})).await;
    let first = rig.saved().unwrap();
    let done = rig
        .turn_continuing(1, json!({}), json!({"test_session_epoch": 1}), Some(&first))
        .await;
    assert_eq!(done["outcome"], "interrupted", "{done}");
    assert!(
        rig.saved().is_none(),
        "Clear must survive continuation settlement"
    );
    assert_eq!(
        rig.methods(),
        [&["thread/start"][..], &["turn/start"; 6][..]].concat()
    );
    assert_eq!(posted(&rig.seen, "/attempts/a-codex-1/started"), 1);
}

#[tokio::test]
async fn a_codex_capacity_continuation_never_compacts_a_thread_it_does_not_continue() {
    let rig = CodexRig::new().await;
    CAPACITY_CONTINUE.with(|on| on.set(Some(true)));
    rig.turn(0, json!({}), json!({})).await;
    let saved = rig.saved().unwrap();
    let done = rig
        .turn_continuing(
            1,
            json!({}),
            json!({"compact_first": true}),
            Some("another-thread"),
        )
        .await;
    assert_eq!(done["outcome"], "interrupted", "{done}");
    assert!(
        !rig.methods().iter().any(|m| m == "thread/compact/start"),
        "{:?}",
        rig.methods()
    );
    assert_eq!(rig.saved().as_deref(), Some(saved.as_str()));
}

#[tokio::test]
async fn a_refused_resume_is_asked_again_once_and_a_second_refusal_starts_a_new_session() {
    let rig = CodexRig::new().await;
    rig.turn(0, json!({}), json!({})).await;
    let first = rig.saved().unwrap();
    // Refused once: the second ask resumes, and nothing new starts.
    let done = rig
        .turn(1, json!({"resume": "refuse_once"}), json!({}))
        .await;
    assert_eq!(
        session_of(&done),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    assert_eq!(rig.saved().as_deref(), Some(first.as_str()));
    assert_eq!(
        rig.methods()
            .iter()
            .filter(|m| *m == "thread/resume")
            .count(),
        2
    );
    assert_eq!(
        rig.methods()
            .iter()
            .filter(|m| *m == "thread/start")
            .count(),
        1
    );
    // Refused twice: a new session, with why, seeded from the checkpoint and the room since the old one.
    let before = rig
        .methods()
        .iter()
        .filter(|m| *m == "thread/resume")
        .count();
    let done = rig.turn(2, json!({"resume": "refuse"}), json!({})).await;
    let (kind, why, detail) = session_of(&done);
    assert_eq!((kind.as_str(), &why), ("new", &json!("resume_failed")));
    assert!(text_of(&detail).contains("app server busy"), "{detail}");
    assert_eq!(
        rig.methods()
            .iter()
            .filter(|m| *m == "thread/resume")
            .count()
            - before,
        2,
        "asked once more, no more"
    );
    assert_ne!(
        rig.saved().unwrap(),
        first,
        "the new session replaced the old one once it was up"
    );
    assert!(
        rig.diagnostics(2)
            .iter()
            .any(|d| d.contains("could not be resumed") && d.contains("app server busy")),
        "{:?}",
        rig.diagnostics(2)
    );
    let prompt = rig.prompt(
        rig.calls()
            .iter()
            .filter(|c| c["method"] == "turn/start")
            .count()
            - 1,
    );
    assert!(
        prompt.contains("New session:") && prompt.contains("Where this task stood"),
        "{prompt}"
    );
}

#[tokio::test]
async fn a_thread_missing_on_this_computer_starts_a_new_session_at_once() {
    let rig = CodexRig::new().await;
    rig.turn(0, json!({}), json!({})).await;
    let first = rig.saved().unwrap();
    let done = rig.turn(1, json!({"resume": "missing"}), json!({})).await;
    assert_eq!(session_of(&done).1, json!("not_found"));
    assert_eq!(session_of(&done).0, "new");
    assert_eq!(
        rig.methods()
            .iter()
            .filter(|m| *m == "thread/resume")
            .count(),
        1,
        "a missing thread is not asked for twice"
    );
    assert_ne!(rig.saved().unwrap(), first);
    assert!(
        rig.diagnostics(1)
            .iter()
            .any(|d| d.contains("not on this computer")),
        "{:?}",
        rig.diagnostics(1)
    );
    // The first turn on a task has nothing to resume, and says nothing more than that.
    assert!(
        rig.diagnostics(0)
            .iter()
            .all(|d| !d.contains("new session")),
        "{:?}",
        rig.diagnostics(0)
    );
}

#[tokio::test]
async fn a_session_whose_last_turn_was_cut_off_resumes_and_is_told_to_check_what_it_did() {
    let rig = CodexRig::new().await;
    rig.turn(0, json!({}), json!({})).await;
    let first = rig.saved().unwrap();
    // What the end of an interrupted turn (a restart's drain, a Stop) leaves behind.
    rig.runner
        .state
        .repo_rules(&crate::continuity::interrupted_key(&first), Some("1"))
        .unwrap();
    let done = rig.turn(1, json!({}), json!({})).await;
    assert_eq!(
        session_of(&done),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
    assert_eq!(rig.saved().as_deref(), Some(first.as_str()));
    assert!(
        rig.prompt(1).contains(crate::continuity::AFTER_INTERRUPT),
        "{}",
        rig.prompt(1)
    );
    // Told once.
    rig.turn(2, json!({}), json!({})).await;
    assert!(
        !rig.prompt(2).contains(crate::continuity::AFTER_INTERRUPT),
        "{}",
        rig.prompt(2)
    );
}

#[tokio::test]
async fn a_replacement_session_that_never_comes_up_leaves_the_old_one_saved() {
    let rig = CodexRig::new().await;
    rig.turn(0, json!({}), json!({})).await;
    let first = rig.saved().unwrap();
    // The new session's app server dies before its turn starts: the old thread is still this task's.
    let _ = tokio::time::timeout(
        Duration::from_secs(60),
        rig.turn(1, json!({"resume": "missing", "turn": "die"}), json!({})),
    )
    .await;
    assert_eq!(
        rig.saved().as_deref(),
        Some(first.as_str()),
        "a session that never came up replaced the saved one"
    );
    let done = rig.turn(2, json!({}), json!({})).await;
    assert_eq!(
        session_of(&done),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
}

#[tokio::test]
async fn a_codex_managed_requirement_refusing_the_start_fails_the_turn_once_with_its_reason() {
    let rig = CodexRig::new().await;
    let done = rig.turn(0, json!({"turn": "policy"}), json!({})).await;
    // Failed, not interrupted: the server neither retries it for its silence nor holds it as uncertain.
    assert_eq!(done["outcome"], "failed", "{done}");
    let text = text_of(&done["text"]);
    assert!(
        text.contains("approval policy `Granular`") && text.contains("requirements.toml"),
        "{text}"
    );
    assert!(done.get("retryable").is_none(), "{done}");
    assert!(done.get("fallback").is_none(), "{done}");
    assert_eq!(
        rig.methods().iter().filter(|m| *m == "turn/start").count(),
        1
    );
}

#[tokio::test]
async fn a_codex_managed_requirement_refusing_the_thread_fails_the_turn_with_its_reason() {
    let rig = CodexRig::new().await;
    let done = rig.turn(0, json!({"thread": "policy"}), json!({})).await;
    assert_eq!(done["outcome"], "failed", "{done}");
    let text = text_of(&done["text"]);
    assert!(text.contains("sandbox mode `DangerFullAccess`"), "{text}");
    assert!(done.get("retryable").is_none(), "{done}");
    assert_eq!(rig.methods(), ["thread/start"]);
}

#[tokio::test]
async fn a_codex_sign_in_refused_before_the_turn_starts_is_reported_as_the_refused_login() {
    let rig = CodexRig::new().await;
    crate::follow::FEATURE_ON.with(|on| on.set(Some("run_failure")));
    let done = rig
        .turn(0, json!({"thread": "signed_out"}), json!({}))
        .await;
    crate::follow::FEATURE_ON.with(|on| on.set(None));
    // What the server holds the login on (backend/login_holds.py shared_failure): never a run merely cut off.
    assert_eq!(done["outcome"], "failed", "{done}");
    assert_eq!(done["failure"]["code"], "api_error_401", "{done}");
    assert_eq!(done["failure"]["kind"], "permission_error", "{done}");
    assert!(done.get("retryable").is_none(), "{done}");
    // The event carries it too: when a fallback finishes the turn, that is what says which login was refused.
    let seen = rig.seen.lock().unwrap().clone();
    let errors: Vec<&Value> = seen
        .iter()
        .filter(|(_, p, _)| p.ends_with("/events"))
        .flat_map(|(_, _, b)| b["events"].as_array().into_iter().flatten())
        .filter(|e| e["kind"] == "error")
        .collect();
    assert_eq!(errors.len(), 1, "{errors:?}");
    assert_eq!(errors[0]["payload"]["code"], "api_error_401");
    assert_eq!(rig.methods(), ["thread/start"]);
}

/// The requests one Codex rig turn made to the server, by the end of their path.
fn asked(rig: &CodexRig, end: &str) -> usize {
    posted(&rig.seen, &format!("/attempts/a-codex-0/{end}"))
}

fn pi_on(rig: &CodexRig, first: Option<&str>) {
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi");
    if let Some(first) = first {
        std::fs::copy(fixtures.join(first), rig.dir.join("fixture-0")).unwrap();
    }
    let pi = crate::hosts::pi::testing::fake(&rig.dir, &fixtures.join("turn.jsonl"));
    HOST_COMMANDS.with(|commands| commands.borrow_mut().insert("pi".into(), pi));
    for runtime in ["codex", "pi"] {
        rig.runner.runtime_rows.lock().unwrap().insert(
            runtime.into(),
            json!({"installed": true, "authenticated": "ready"}),
        );
    }
}

#[tokio::test]
async fn a_fallback_for_a_sign_in_refused_before_the_start_acknowledges_the_turn_before_it_acts() {
    let rig = CodexRig::new().await;
    pi_on(&rig, None);
    let config = json!({"fallback": {"harness": "pi", "model": "kimi-k3"}});
    let done = rig.turn(0, json!({"thread": "signed_out"}), config).await;
    assert_eq!(done["outcome"], "completed", "{done}");
    assert_eq!(done["fallback"], "pi", "{done}");
    // The server takes neither the fallback's work nor its saved thread on a turn that never started.
    assert_eq!(asked(&rig, "started"), 1);
}

#[tokio::test]
async fn a_fallback_that_cannot_start_leaves_the_primarys_refused_sign_in_to_be_held() {
    let rig = CodexRig::new().await;
    crate::follow::FEATURE_ON.with(|on| on.set(Some("run_failure")));
    // A harness this computer does not know runs as Codex, whose second thread cannot start.
    let config = json!({"fallback": {"harness": "acme-missing", "model": "acme-1"}});
    let done = rig
        .turn(0, json!({"thread": "signed_out_then_broken"}), config)
        .await;
    crate::follow::FEATURE_ON.with(|on| on.set(None));
    assert_eq!(asked(&rig, "started"), 0);
    assert_eq!(done["outcome"], "failed", "{done}");
    assert_eq!(done["failure"]["code"], "api_error_401", "{done}");
    assert!(done.get("fallback").is_none(), "{done}");
}

#[tokio::test]
async fn a_codex_fallback_whose_sign_in_is_refused_before_it_starts_names_its_own_login() {
    // Its primary's login held by the server (never started), then out of quota on this turn (started).
    for held in [true, false] {
        let rig = CodexRig::new().await;
        pi_on(&rig, (!held).then_some("error.jsonl"));
        crate::follow::FEATURE_ON.with(|on| on.set(Some("run_failure")));
        let mut config = json!({"runtime": "pi", "harness": "pi", "model": "kimi-k3",
                                "fallback": {"harness": "codex", "model": "gpt-5.5"}});
        if held {
            config["primary_held"] = json!("2099-01-01T00:00:00Z");
        }
        let done = rig.turn(0, json!({"thread": "signed_out"}), config).await;
        crate::follow::FEATURE_ON.with(|on| on.set(None));
        assert_eq!(asked(&rig, "started"), usize::from(!held));
        assert_eq!(done["outcome"], "failed", "{done}");
        assert_eq!(done["fallback"], "codex", "{done}");
        assert_eq!(done["failure"]["code"], "api_error_401", "{done}");
        // The refusal comes after the note naming the hop, so login_holds.chain puts it on the fallback's login.
        let seen = rig.seen.lock().unwrap().clone();
        let events: Vec<&Value> = seen
            .iter()
            .filter(|(_, p, _)| p.ends_with("/attempts/a-codex-0/events"))
            .flat_map(|(_, _, b)| b["events"].as_array().into_iter().flatten())
            .collect();
        let hop = events
            .iter()
            .position(|e| text_of(&e["payload"]["text"]).contains("running this turn on codex"));
        let refused = events
            .iter()
            .position(|e| e["payload"]["code"] == "api_error_401");
        assert!(hop.is_some() && hop < refused, "{events:?}");
    }
}

#[tokio::test]
async fn a_codex_managed_requirement_refusing_a_task_goal_turn_is_not_sent_again_as_a_plain_turn() {
    let rig = CodexRig::new().await;
    let goal = json!({"id": "g-1", "status": "active", "objective": "Ship the release", "updated_at": "2026-12-21T00:00:00Z"});
    let own = json!({"chat_goal": goal, "task": {"id": "t-watch", "title": "Watch the Acme release",
                     "requester": "human:ana@acme.example", "goal": {"goal_id": "g-1"}}});
    let done = rig
        .turn(0, json!({"turn": "policy"}), json!({"attempt": own}))
        .await;
    assert_eq!(done["outcome"], "failed", "{done}");
    let methods: Vec<String> = rig.calls().iter().map(|c| text_of(&c["method"])).collect();
    assert!(
        methods.iter().any(|m| m == "thread/goal/set"),
        "{methods:?}"
    );
    assert_eq!(
        methods.iter().filter(|m| *m == "turn/start").count(),
        1,
        "{methods:?}"
    );
}

#[tokio::test]
async fn a_codex_fallback_its_managed_requirements_refuse_keeps_the_reason_and_the_primarys_limit()
{
    // pi's login is out of quota; its named fallback, Codex, refuses to start under its managed requirements.
    let rig = CodexRig::new().await;
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    std::fs::copy(fixtures.join("pi/error.jsonl"), rig.dir.join("fixture-0")).unwrap();
    let pi = crate::hosts::pi::testing::fake(&rig.dir, &fixtures.join("pi/turn.jsonl"));
    HOST_COMMANDS.with(|commands| commands.borrow_mut().insert("pi".into(), pi));
    rig.runner.runtime_rows.lock().unwrap().insert(
        "codex".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    let config = json!({"runtime": "pi", "harness": "pi", "model": "kimi-k3",
                        "fallback": {"harness": "codex", "model": "gpt-5.5"}});
    let done = rig.turn(0, json!({"turn": "policy"}), config).await;
    assert_eq!(
        rig.methods().iter().filter(|m| *m == "turn/start").count(),
        1
    );
    // The primary's limit decides when the turn runs again; the fallback's reason is said in plain words.
    assert_eq!(done["limited"], true, "{done}");
    let errors: Vec<String> = rig
        .seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, p, _)| p.ends_with("/attempts/a-codex-0/events"))
        .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
        .filter(|e| e["kind"] == "error")
        .map(|e| text_of(&e["payload"]["error"]))
        .collect();
    assert!(
        errors
            .iter()
            .any(|e| e.contains("approval policy `Granular`")),
        "{errors:?}"
    );
    assert!(
        !rig.diagnostics(0)
            .iter()
            .any(|d| d.contains("fallback harness interrupted")),
        "{:?}",
        rig.diagnostics(0)
    );
}

#[tokio::test]
async fn a_held_logins_codex_fallback_its_managed_requirements_refuse_waits_out_the_hold_and_says_why(
) {
    let rig = CodexRig::new().await;
    let config = json!({"runtime": "pi", "harness": "pi", "model": "kimi-k3",
                        "primary_held": "2026-12-22T00:00:00Z",
                        "fallback": {"harness": "codex", "model": "gpt-5.5"}});
    rig.runner.runtime_rows.lock().unwrap().insert(
        "codex".into(),
        json!({"installed": true, "authenticated": "ready"}),
    );
    let done = rig.turn(0, json!({"turn": "policy"}), config).await;
    assert_eq!(
        rig.methods().iter().filter(|m| *m == "turn/start").count(),
        1
    );
    assert_eq!(
        (&done["outcome"], &done["limited"]),
        (&json!("failed"), &json!(true)),
        "{done}"
    );
    let text = text_of(&done["text"]);
    assert!(
        text.contains("login held") && text.contains("approval policy `Granular`"),
        "{text}"
    );
}

#[tokio::test]
async fn compact_first_compacts_a_codex_thread_before_its_turn_and_a_failed_compaction_starts_a_new_session(
) {
    let rig = CodexRig::new().await;
    rig.turn(0, json!({}), json!({})).await;
    let first = rig.saved().unwrap();
    let done = rig.turn(1, json!({}), json!({"compact_first": true})).await;
    assert_eq!(
        session_of(&done),
        ("resumed".to_string(), json!("compacted"), Value::Null)
    );
    assert_eq!(rig.saved().as_deref(), Some(first.as_str()));
    let methods = rig.methods();
    let at = |m: &str| methods.iter().rposition(|x| x == m).unwrap();
    assert!(
        at("thread/resume") < at("thread/compact/start")
            && at("thread/compact/start") < at("turn/start"),
        "{methods:?}"
    );
    // A compaction that fails leaves the thread for a new session, which says why.
    let done = rig
        .turn(
            2,
            json!({"compact": "fail"}),
            json!({"compact_first": true}),
        )
        .await;
    let (kind, why, detail) = session_of(&done);
    assert_eq!((kind.as_str(), &why), ("new", &json!("compact_failed")));
    assert!(text_of(&detail).contains("context too large"), "{detail}");
    assert_ne!(rig.saved().unwrap(), first);
    assert!(
        rig.diagnostics(2)
            .iter()
            .any(|d| d.contains("could not be compacted")),
        "{:?}",
        rig.diagnostics(2)
    );
    // And the claim after it carries no flag: an ordinary resume.
    let done = rig.turn(3, json!({"compact": "fail"}), json!({})).await;
    assert_eq!(
        session_of(&done),
        ("resumed".to_string(), Value::Null, Value::Null)
    );
}

/// A compaction can take minutes. It ends with a turn that is stopped, loses its lease or is handed back, and the
/// session is still there for the turn that is asked to compact it next.
#[tokio::test]
async fn a_compaction_ends_with_its_turn_and_leaves_the_session() {
    for end in ["stop", "lost lease", "drain"] {
        let rig = CodexRig::new().await;
        rig.turn(0, json!({}), json!({})).await;
        let first = rig.saved();
        RENEW_EVERY.with(|v| *v.borrow_mut() = Some(Duration::from_millis(20)));
        let meanwhile = async {
            while !rig.methods().iter().any(|m| m == "thread/compact/start") {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            let stop = json!({"lease_seconds": 90, "stop": true});
            let lost = json!({"error": {"code": "stale_lease", "detail": "Lease expired"}});
            match end {
                "stop" => hub_says("/renew", "200 OK", stop),
                "lost lease" => hub_says("/renew", "409 Conflict", lost),
                _ => rig.runner.drain.begin(Instant::now()),
            }
        };
        let config = json!({"compact_first": true});
        let turn = rig.turn(1, json!({"compact": "hang"}), config);
        let (done, ()) = tokio::join!(turn, meanwhile);
        assert_eq!(done["outcome"], "interrupted", "{end}: {done}");
        assert_eq!(rig.saved(), first, "{end}");
        // No new session took its place, and the prompt never went out.
        let methods = rig.methods();
        let calls = |method: &str| methods.iter().filter(|m| *m == method).count();
        assert_eq!(
            (calls("thread/start"), calls("turn/start")),
            (1, 1),
            "{end}: {methods:?}"
        );
    }
}

#[test]
fn meter_reports_uncached_input() {
    let mut m = Meter::default();
    assert!(m.report("m", "claude", "api").is_none());
    m.add(&json!({"usage": {"input": 10, "cached": 4, "output": 3}}));
    m.add(&json!({"usage": {"input": 5, "cached": 20, "output": "2"}}));
    let r = m.report("m", "claude", "api").unwrap();
    assert_eq!(
        (
            r["input_tokens"].as_i64(),
            r["cached_tokens"].as_i64(),
            r["output_tokens"].as_i64()
        ),
        (Some(0), Some(15), Some(5))
    );
    assert_eq!(
        r["cache_write_tokens"],
        json!(0),
        "a host with no cache writes reports 0"
    );
    assert!(r.get("requests").is_none());
}

#[test]
fn meter_reports_cache_writes_apart_from_input() {
    let mut m = Meter::default();
    m.add(&json!({"usage": {"input": 3010, "cached": 4, "cache_write": 3000, "output": 3}}));
    m.add(&json!({"usage": {"input": 100, "cached": 20, "cache_write": "50", "output": 2}}));
    let r = m.report("m", "claude", "api").unwrap();
    assert_eq!(
        (
            r["input_tokens"].as_i64(),
            r["cached_tokens"].as_i64(),
            r["cache_write_tokens"].as_i64(),
            r["output_tokens"].as_i64()
        ),
        (Some(36), Some(24), Some(3050), Some(5))
    );
    let server = |takes: &'static [&'static str]| move |name: &str| takes.contains(&name);
    let current = served(&m, "m", "claude", "api", server(&["usage_cache_writes"])).unwrap();
    assert_eq!(
        (&current["input_tokens"], &current["cache_write_tokens"]),
        (&json!(36), &json!(3050))
    );
    let older = served(&m, "m", "claude", "api", server(&[])).unwrap();
    assert_eq!(
        older["input_tokens"],
        json!(3086),
        "an older server counts them as input"
    );
    assert!(older.get("cache_write_tokens").is_none(), "{older:?}");
}

#[test]
fn meter_reports_one_hour_cache_writes_only_to_a_server_that_takes_them() {
    let mut m = Meter::default();
    m.add(&json!({"usage": {"input": 100, "cached": 0, "cache_write": 40, "cache_write_1h": 40, "output": 2}}));
    m.add(&json!({"usage": {"input": 10, "cached": 0, "cache_write": 5, "cache_write_1h": "5", "output": 1}}));
    m.add(&json!({"usage": {"input": 10, "cached": 0, "cache_write": 0, "output": 1}}));
    let r = m.report("m", "claude", "subscription").unwrap();
    assert_eq!(
        (&r["cache_write_tokens"], &r["cache_write_1h_tokens"]),
        (&json!(45), &json!(45))
    );
    let server = |takes: &'static [&'static str]| move |name: &str| takes.contains(&name);
    let current = served(
        &m,
        "m",
        "claude",
        "subscription",
        server(&["usage_cache_writes", "usage_cache_write_1h"]),
    )
    .unwrap();
    assert_eq!(current["cache_write_1h_tokens"], json!(45));
    let older = served(
        &m,
        "m",
        "claude",
        "subscription",
        server(&["usage_cache_writes"]),
    )
    .unwrap();
    assert!(older.get("cache_write_1h_tokens").is_none(), "{older:?}");
    assert_eq!(older["cache_write_tokens"], json!(45));
    let oldest = served(&m, "m", "claude", "subscription", server(&[])).unwrap();
    assert!(oldest.get("cache_write_1h_tokens").is_none(), "{oldest:?}");
    // Writes with no split make the whole segment's split unknown: the server guesses it.
    m.add(&json!({"usage": {"input": 100, "cached": 0, "cache_write": 60, "output": 3}}));
    let r = m.report("m", "claude", "subscription").unwrap();
    assert!(r.get("cache_write_1h_tokens").is_none(), "{r:?}");
    assert_eq!(r["cache_write_tokens"], json!(105));
}

#[test]
fn meter_lists_each_request_up_to_the_cap() {
    let mut m = Meter::default();
    m.add(&json!({"usage": {"input": 150, "cached": 120, "output": 7, "requests": [[10, 20, 3], [20, 100, "4"]]}}));
    m.add(&json!({"usage": {"input": 1, "output": 1}}));
    assert_eq!(
        m.report("m", "claude", "api").unwrap()["requests"],
        json!([[10, 20, 3], [20, 100, 4]])
    );
    m.add(&json!({"usage": {"input": 1, "requests": vec![json!([1, 0, 0]); MAX_REQUESTS]}}));
    assert_eq!(
        m.report("m", "claude", "api").unwrap()["requests"]
            .as_array()
            .unwrap()
            .len(),
        MAX_REQUESTS
    );
}

#[test]
fn a_segments_usage_carries_the_requests_and_marks_only_a_server_takes() {
    let mut m = Meter::default();
    m.add(&json!({"usage": {"input": 150, "cached": 120, "output": 7, "requests": [[10, 20, 3, 1], [20, 100, 4, 0], [5, 0, 1]]}}));
    let server = |takes: &'static [&'static str]| move |name: &str| takes.contains(&name);
    let current = served(
        &m,
        "m",
        "claude",
        "api",
        server(&["usage_requests", "usage_request_main"]),
    )
    .unwrap();
    assert_eq!(
        current["requests"],
        json!([[10, 20, 3, 1], [20, 100, 4, 0], [5, 0, 1]]),
        "marks kept"
    );
    let older = served(&m, "m", "claude", "api", server(&["usage_requests"])).unwrap();
    assert_eq!(
        older["requests"],
        json!([[10, 20, 3], [20, 100, 4], [5, 0, 1]]),
        "three counts for a server without marks"
    );
    let oldest = served(&m, "m", "claude", "api", server(&[])).unwrap();
    assert!(
        oldest.get("requests").is_none(),
        "no list for a server without per-request usage"
    );
    for part in [&current, &older, &oldest] {
        assert_eq!(
            (
                &part["input_tokens"],
                &part["cached_tokens"],
                &part["output_tokens"]
            ),
            (&json!(30), &json!(120), &json!(7))
        );
    }
}

fn runner_at(url: &str, name: &str) -> (Arc<Runner>, PathBuf) {
    let dir = std::env::temp_dir().join(format!("tico-{name}-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let path = dir.join("runner.json");
    std::fs::write(
        &path,
        json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")})
            .to_string(),
    )
    .unwrap();
    (runner_from(&dir), dir)
}

fn runner_from(dir: &Path) -> Arc<Runner> {
    let path = dir.join("runner.json");
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    Arc::new(Runner::new(
        config,
        client,
        crate::state::State::open(&dir.join("state")).unwrap(),
    ))
}

fn posted(seen: &Mutex<Vec<(String, String, Value)>>, end: &str) -> usize {
    seen.lock()
        .unwrap()
        .iter()
        .filter(|(m, p, _)| m == "POST" && p.ends_with(end))
        .count()
}

// This fixture advertises additive drain support without an installed runner or live credentials.
async fn drain_test_runner(limit: u64) -> (Arc<Runner>, PathBuf, tokio::task::JoinHandle<()>) {
    let (url, _, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, limit).await;
    (runner, dir, server)
}

async fn drain_runner_on(url: &str, limit: u64) -> (Arc<Runner>, PathBuf) {
    let (runner, dir) = runner_at(&url, "drain");
    let path = dir.join("runner.json");
    let mut config: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
    config["drain_timeout_seconds"] = json!(limit);
    config["pinned"] = json!(true);
    std::fs::write(&path, config.to_string()).unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let runner = Arc::new(Runner::new(
        config,
        runner.client.clone(),
        runner.state.clone(),
    ));
    crate::follow::init(&runner.config.data, &dir);
    let (features, _) = crate::client::tests::serve(vec![(
        200,
        r#"{"version":"","features":{"runner_drain":true}}"#,
    )])
    .await;
    let client = crate::client::Client::new(&features, "synthetic", 2, 0).unwrap();
    crate::follow::shared().unwrap().poll(&client, None).await;
    (runner, dir)
}

#[tokio::test]
async fn drain_caps_a_midturn_worker_and_keeps_its_session_for_the_queued_continuation() {
    let (runner, dir, server) = drain_test_runner(1).await;
    runner
        .state
        .record(&json!({"id": "a-cap", "bot": "ops"}))
        .unwrap();
    let (tx, mut rx) = unbounded_channel();
    // A process that cannot complete on its own; no real model, login or remote repository is used.
    let host = Host::Pi(crate::hosts::pi::PiHost::new(
        "ops",
        vec![
            "/bin/sh".into(),
            "-c".into(),
            "cat >/dev/null; exec tail -f /dev/null".into(),
        ],
        tx,
        runner.pi.clone(),
    ));
    host.start().await.unwrap();
    let settings = Settings {
        cwd: dir.display().to_string(),
        model: Some("synthetic".into()),
        ..Default::default()
    };
    let th = host.start_thread("ops", &settings).await.unwrap();
    runner
        .state
        .save_session("ops", "c-cap", "pi", &th)
        .unwrap();
    let t = host.start_turn(&th, "Wait", None).await.unwrap();
    let flags = lease_flags();
    *flags.deadline.lock().unwrap() = Instant::now() + Duration::from_secs(60);
    let wake = Notify::new();
    let d = Drive {
        aid: "a-cap",
        host: &host,
        thread: &th,
        effort: None,
        limit: Instant::now() + Duration::from_secs(60),
        limit_name: "synthetic drain",
        flags: &flags,
        wake: &wake,
        redactor: None,
        runtime: "pi",
        bot: "ops",
        session: "c-cap",
        fresh: None,
    };
    let mut segment = Segment {
        meter: Meter::default(),
        config: json!({}),
        profile: None,
        billing: "api",
        subscription: None,
    };
    let mut goal = GoalRun {
        chat_goal: None,
        controlled: false,
        failure: None,
        failed_at: None,
        paused: None,
        tries_key: ("ops".into(), "c-cap".into()),
    };
    let mut carried = BTreeMap::new();
    let mut steered = BTreeMap::new();
    let mut rejected = None;
    let work = runner.drive(
        &d,
        &mut rx,
        t,
        &mut segment,
        &mut carried,
        &mut steered,
        &mut rejected,
        &mut goal,
    );
    let drain = async {
        tokio::task::yield_now().await; // `drive` is polled first and owns the already-started turn
        runner.drain.begin(Instant::now()); // an update's drain: drain_timeout_seconds is its limit
    };
    let result = tokio::time::timeout(Duration::from_secs(5), async {
        let (result, ()) = tokio::join!(work, drain);
        result
    })
    .await;
    host.stop().await;
    server.abort();
    let drove = result
        .expect("midturn worker outlived the drain cap")
        .unwrap();
    assert!(drove.yielded && drove.outcome == "interrupted");
    assert!(
        goal.failure.is_none(),
        "a drain must not stop the task's goal"
    );
    assert_eq!(
        runner
            .state
            .session("ops", "c-cap", "pi")
            .unwrap()
            .as_deref(),
        Some(th.as_str())
    );
    assert!(runner
        .state
        .pending("a-cap")
        .unwrap()
        .iter()
        .any(|e| e["payload"]["yielded"]
            .as_str()
            .is_some_and(|line| line.contains("drain time limit"))));
    std::fs::remove_dir_all(dir).ok();
}

/// How a turn that took a follow-up is cut off: the runner stopping at once (the end a run time limit takes too,
/// drive.rs) fails its drive, a drain's cap cancels it.
#[derive(Clone, Copy, Debug)]
enum CutOff {
    Stopping,
    Drained,
}

/// A person's follow-up steered into a running Codex turn, which is then cut off as `cut` says: the result the turn
/// saved, and whether the follow-up was acknowledged. `unread` is the fake's FAKE_STEER_UNREAD.
async fn cut_off_after_a_steer(cut: CutOff, unread: &str) -> (Value, bool) {
    let _controls = RunControls;
    let follow =
        json!({"id": "m-late", "body": "Also add Q3.", "from_actor": "human:ana@acme.example"});
    let (url, seen) = crate::drive::tests::hub_answering(move |path, body| {
        if path.ends_with("/inputs") {
            ("200 OK", json!({"messages": [follow.clone()]}))
        } else if path.ends_with("/start-place") {
            ("200 OK", json!({"reserved": true}))
        } else {
            crate::drive::tests::events_taken(body)
        }
    })
    .await;
    let (runner, dir) = drain_runner_on(&url, 1).await;
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let (fake, mut env) = crate::hosts::codex::tests::kept_rig("codex-cut-off");
    env.insert("FAKE_LONG".into(), "1".into());
    env.insert("FAKE_STEER_UNREAD".into(), unread.into());
    HOST_CODEX.with(|e| *e.borrow_mut() = Some(env));
    let attempt = json!({"id": "a-cut", "job_id": "j-cut", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
        "conversation": {"id": "c-cut", "kind": "task"}, "history": [],
        "message": {"id": "m-first", "from_actor": "human:ana@acme.example", "body": "Sum up the quarter.", "refs": {}},
        "config": {"runtime": "codex", "harness": "codex", "model": "gpt-5.5"}});
    let work = Box::pin(runner.clone().execute(attempt)); // too big a future for a test thread's stack
    let cutting = async {
        // Accepted by Codex, which has not recorded it.
        while runner
            .state
            .input_phase("a-cut", "m-late", None)
            .unwrap()
            .as_deref()
            != Some("steered")
        {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        match cut {
            CutOff::Stopping => {
                runner.shut_down();
                runner.shut_down(); // a second stop does not wait for the turn
            }
            CutOff::Drained => runner.drain.begin(Instant::now() - Duration::from_secs(5)),
        }
    };
    tokio::time::timeout(Duration::from_secs(60), async {
        tokio::join!(work, cutting)
    })
    .await
    .expect("the cut-off turn did not end")
    .0
    .unwrap();
    let completion: String = runner
        .state
        .with(|c| {
            c.query_row(
                "SELECT completion FROM attempts WHERE id='a-cut'",
                [],
                |r| r.get(0),
            )
        })
        .unwrap();
    let acked = seen
        .lock()
        .unwrap()
        .iter()
        .any(|r| r.contains("/inputs/m-late/ack"));
    std::fs::remove_dir_all(dir).ok();
    std::fs::remove_dir_all(fake).ok();
    (serde_json::from_str(&completion).unwrap(), acked)
}

#[tokio::test]
async fn a_follow_up_codex_never_read_is_reported_undelivered_however_its_turn_is_cut_off() {
    for cut in [CutOff::Stopping, CutOff::Drained] {
        let (completion, acked) = cut_off_after_a_steer(cut, "1").await;
        assert_eq!(completion["outcome"], "interrupted", "{cut:?}");
        assert_eq!(
            completion["undelivered"],
            json!(["m-late"]),
            "{cut:?}: {completion}"
        );
        assert!(!acked, "{cut:?}: acknowledged, though Codex never read it");
    }
}

/// Codex can record a steer as it answers the interrupt: it read that one, so it is not queued to be read again.
#[tokio::test]
async fn a_follow_up_codex_records_as_its_turn_is_cut_off_is_acknowledged_not_sent_again() {
    for cut in [CutOff::Stopping, CutOff::Drained] {
        let (completion, acked) = cut_off_after_a_steer(cut, "late").await;
        assert_eq!(
            completion["undelivered"],
            Value::Null,
            "{cut:?}: {completion}"
        );
        assert!(acked, "{cut:?}: read, but never acknowledged");
    }
}

fn assert_drain_settled(runner: &Runner, aid: &str) {
    let (phase, completion): (String, String) = runner
        .state
        .with(|c| {
            c.query_row(
                "SELECT phase,completion FROM attempts WHERE id=?",
                [aid],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
        })
        .unwrap();
    let completion: Value = serde_json::from_str(&completion).unwrap();
    assert_eq!(phase, "synced", "the durable result was not acknowledged");
    assert_eq!(completion["outcome"], "interrupted");
    assert_eq!(completion["yielded"], true);
    assert_eq!(
        completion["text"], "",
        "a partial answer cannot replace the checkpoint"
    );
}

#[tokio::test]
async fn drain_execute_returns_workers_waiting_for_initial_or_renewed_start_places() {
    let _controls = RunControls;
    for after_start in [false, true] {
        let (url, seen, server) = recording_server_waiting_to_start(None, Some(after_start)).await;
        let (runner, dir) = drain_runner_on(&url, 300).await;
        std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
        // The process cannot complete a model turn even if a start guard regresses.
        HOST_COMMAND.with(|command| {
            *command.borrow_mut() =
                Some(vec!["/bin/sh".into(), "-c".into(), "cat >/dev/null".into()])
        });
        let attempt = json!({"id": "a-start-wait", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
            "start_reservation_seconds": 180, "conversation": {"id": "c1"}, "message": {"refs": {}},
            "config": {"runtime": "pi", "harness": "pi", "model": "synthetic"}});
        hosts::TEST_STARTS.with(|starts| starts.set(0));
        let work = runner.clone().execute(attempt);
        let drain = async {
            tokio::time::timeout(Duration::from_secs(5), async {
                loop {
                    let waiting = {
                        let requests = seen.lock().unwrap();
                        let started = requests
                            .iter()
                            .position(|(_, p, _)| p.ends_with("/started"));
                        requests.iter().enumerate().any(|(i, (_, p, _))| {
                            p.ends_with("/start-place")
                                && (!after_start || started.is_some_and(|j| i > j))
                        })
                    };
                    if waiting {
                        break;
                    }
                    tokio::task::yield_now().await;
                }
            })
            .await
            .expect("fixture never reached its start-place wait");
            runner.shut_down();
        };
        let result = tokio::time::timeout(Duration::from_secs(8), async {
            let (result, ()) = tokio::join!(work, drain);
            result
        })
        .await;
        server.abort();
        result
            .expect("unstarted worker waited for the active-turn drain cap")
            .unwrap();
        assert_drain_settled(&runner, "a-start-wait");
        assert_eq!(
            posted(&seen, "/attempts/a-start-wait/started"),
            usize::from(after_start)
        );
        assert_eq!(
            hosts::TEST_STARTS.with(|starts| starts.get()),
            usize::from(after_start)
        );
        assert_eq!(
            runner.drain.progress(),
            Some(json!({"running": 0, "handed_back": 1}))
        );
        assert!(
            runner.state.pending("a-start-wait").unwrap().is_empty(),
            "handback must flush its history"
        );
        std::fs::remove_dir_all(dir).ok();
    }
}

#[test]
fn relationship_turn_identity_preserves_harness_sign_in() {
    use crate::gateway_relay::Separation::{Isolated, NoRelay, TrustGroup};
    for (runtime, harness) in [
        ("claude", "claude"),
        ("codex", "codex"),
        ("antigravity", "antigravity"),
    ] {
        let caps = crate::harness_tools::caps(runtime);
        assert!(!uses_turn_user(&caps, false, true, Isolated), "{harness}");
    }
    let pi = crate::harness_tools::caps("pi");
    assert!(uses_turn_user(&pi, false, true, Isolated));
    assert!(!uses_turn_user(&pi, false, false, NoRelay));
    assert!(uses_turn_user(&pi, true, false, Isolated));
    assert!(!uses_turn_user(&pi, true, false, TrustGroup));
}

#[tokio::test]
async fn relationship_turns_take_distinct_lanes_sessions_and_scratch() {
    let (runner, dir) = runner_at("http://127.0.0.1:1", "relationship-scratch");
    let bot = crate::sessions::RELATIONSHIP_WORKER;
    let mut checkout = None;
    let lost = AtomicBool::new(false);
    let mut paths = Vec::new();
    let mut places = Vec::new();
    for (id, lane) in [("first", "entity:north"), ("second", "entity:south")] {
        let attempt = json!({"id": id, "bot": bot, "lane": lane, "config": {"session": "bot"}});
        assert_eq!(crate::sessions::turn_lane(&attempt), lane);
        assert_eq!(session_key(&attempt), format!("relationship-run:{id}"));
        assert!(stateless_chat(&attempt));
        let place = runner.enter_lanes(&attempt, &lost).await.unwrap();
        assert!(!place.has_checkout());
        checkout.get_or_insert_with(|| runner.lanes.checkout(bot).try_lock_owned().unwrap());
        let path = place.execution_path.clone();
        assert_eq!(
            path,
            runner
                .state
                .directory
                .join("tmp/relationship-runs")
                .join(id)
        );
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(path.parent().unwrap())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o711
        );
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert!(!path.join("result").exists());
        std::fs::write(path.join("result"), id).unwrap();
        paths.push(path);
        places.push(place);
    }
    assert_ne!(paths[0], paths[1]);
    drop(places.remove(0));
    assert!(!paths[0].exists());
    assert_eq!(
        std::fs::read_to_string(paths[1].join("result")).unwrap(),
        "second"
    );
    drop(places);
    assert!(paths.iter().all(|path| !path.exists()));
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn make_page_placement_discards_outputs_and_never_grants_the_shared_checkout() {
    let (runner, dir) = runner_at("http://127.0.0.1:1", "make-page-scratch");
    let env = crate::env::Env::new();
    let config = json!({"session": "bot"});
    let main = crate::sessions::local_path(&runner.config, "assistant", &config);
    std::fs::create_dir_all(&main).unwrap();
    std::fs::write(main.join("private.txt"), "PRIVATE-SHARED-CHECKOUT").unwrap();
    for id in ["make-first", "make-failed"] {
        let mut attempt = json!({"id": id, "bot": "assistant", "config": config,
            "make_page": {"task": {"id": "t1"}}, "worktrees": [{"path": main.display().to_string()}]});
        let lost = AtomicBool::new(false);
        let mut place = runner.enter_lanes(&attempt, &lost).await.unwrap();
        runner
            .place_turn(&mut place, &mut attempt, &env, &lost)
            .await
            .unwrap();
        let scratch = place.execution_path.clone();
        assert_ne!(scratch, main);
        assert_eq!(place.main_path, scratch);
        assert!(!place.has_checkout() && place.disposable && place.add_dirs.is_empty());
        assert!(!scratch.join("private.txt").exists());
        std::fs::create_dir(scratch.join("reports")).unwrap();
        std::fs::write(scratch.join("reports/page.html"), "PRIVATE-PAGE-OUTPUT").unwrap();
        assert!(place.left(&[]).is_none(), "nothing is pushed or published");
        drop(place);
        assert!(!scratch.exists());
        assert!(!main.join("reports/page.html").exists());
    }
    assert_eq!(
        std::fs::read_to_string(main.join("private.txt")).unwrap(),
        "PRIVATE-SHARED-CHECKOUT"
    );
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_personal_turn_is_granted_its_own_copy_alone_and_the_copy_goes_while_its_lane_is_held() {
    let (runner, dir) = runner_at("http://127.0.0.1:1", "personal-copy");
    let env = crate::env::Env::new();
    let config = json!({"session": "bot"});
    let main = crate::sessions::local_path(&runner.config, "assistant", &config);
    std::fs::create_dir_all(&main).unwrap();
    repo_git(&main, &["init", "-q"]);
    std::fs::write(main.join("AGENTS.md"), "# Assistant\n").unwrap();
    repo_git(&main, &["add", "-A"]);
    repo_git(&main, &["commit", "-qm", "start"]);
    let mut attempt = json!({"id": "a-personal", "bot": "assistant", "config": config, "personal": true,
        "lane": "task:t1", "task": {"id": "t1"}, "conversation": {"id": "c1", "scope": "personal"},
        "worktrees": [{"path": main.display().to_string()}]});
    let lost = AtomicBool::new(false);
    let mut place = runner.enter_lanes(&attempt, &lost).await.unwrap();
    runner
        .place_turn(&mut place, &mut attempt, &env, &lost)
        .await
        .unwrap();
    let copy = place.execution_path.clone();
    // One path per room on this runner's workspace: the same next turn, another runner's elsewhere.
    let path_for = |projects: &Path| crate::sessions::PersonalCopy::path_for(projects, &attempt);
    assert_eq!(copy, path_for(&runner.config.projects_dir()));
    assert_ne!(copy, path_for(Path::new("/other/runner/projects")));
    // Its copy alone, for the primary harness and any fallback: never the shared checkout or the claim's worktrees.
    assert_eq!(place.granted_paths(), vec![copy.clone()]);
    assert!(place.add_dirs.is_empty() && place.session_path.is_none() && place.disposable);
    assert!(!copy.starts_with(dir.join("projects")) && copy.join("AGENTS.md").exists());
    // Objects of its own (`--no-local`): no alternates and no object hard-linked to the shared checkout's.
    assert!(!copy.join(".git/objects/info/alternates").exists());
    let object = repo_git(&main, &["rev-parse", "HEAD"]);
    let loose = main
        .join(".git/objects")
        .join(&object[..2])
        .join(&object[2..]);
    use std::os::unix::fs::MetadataExt;
    assert_eq!(
        std::fs::metadata(loose).unwrap().nlink(),
        1,
        "an object is shared with the copy"
    );
    assert_eq!(repo_git(&copy, &["remote"]), "");
    assert!(place.left(&[]).is_none(), "nothing is pushed or published");
    // The copy goes before the lane is let go: once another turn can take the lane, the copy is already gone.
    let lane = runner
        .lanes
        .lane("assistant", &crate::sessions::turn_lane(&attempt));
    // Pi's sessions are kept in the copy and go with it: a personal turn on Pi never resumes another's.
    let env_for = |workspace: &Path| -> Env {
        [("HUB_WORKSPACE".to_string(), workspace.display().to_string())]
            .into_iter()
            .collect()
    };
    let sessions = crate::hosts::pi::session_dir(
        "assistant",
        &crate::hosts::Settings {
            env: env_for(&copy),
            ..Default::default()
        },
    );
    assert!(sessions.starts_with(&copy));
    std::fs::write(sessions.join("thread-1.jsonl"), "saved").unwrap();
    drop(place);
    assert!(lane.try_lock().is_ok() && !copy.exists() && !sessions.exists());
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_chats_copy_comes_from_the_bots_chat_source_with_nothing_of_the_last_turn_or_what_no_branch_reaches(
) {
    let dir = std::env::temp_dir().join(format!(
        "tico-chat-source-{}",
        uuid::Uuid::new_v4().simple()
    ));
    let (main, projects, state) = (dir.join("main"), dir.join("projects"), dir.join("state"));
    std::fs::create_dir_all(&main).unwrap();
    repo_git(&main, &["init", "-q"]);
    std::fs::write(main.join("AGENTS.md"), "# Assistant\n").unwrap();
    repo_git(&main, &["add", "-A"]);
    repo_git(&main, &["commit", "-qm", "start"]);
    // What no branch of the checkout reaches: another chat's staged file, and a branch the checkout then deletes.
    std::fs::write(main.join("staged.txt"), "ann's draft\n").unwrap();
    repo_git(&main, &["add", "staged.txt"]);
    let staged = repo_git(&main, &["rev-parse", ":staged.txt"]);
    repo_git(&main, &["reset", "-q"]);
    std::fs::remove_file(main.join("staged.txt")).unwrap();
    repo_git(&main, &["checkout", "-qb", "old"]);
    std::fs::write(main.join("old.txt"), "bob's branch\n").unwrap();
    repo_git(&main, &["add", "-A"]);
    repo_git(&main, &["commit", "-qm", "old"]);
    let old = repo_git(&main, &["rev-parse", "HEAD:old.txt"]);
    repo_git(&main, &["checkout", "-q", "main"]);
    let has = |repo: &Path, object: &str| {
        std::process::Command::new("git")
            .args(["-C", repo.to_str().unwrap(), "cat-file", "-e", object])
            .status()
            .unwrap()
            .success()
    };
    let loose = |repo: &Path| {
        std::fs::read_dir(repo.join(".git/objects"))
            .unwrap()
            .flatten()
            .any(|d| {
                d.file_name().len() == 2 && std::fs::read_dir(d.path()).unwrap().next().is_some()
            })
    };
    let room =
        |c: &str| json!({"id": format!("a-{c}"), "bot": "assistant", "conversation": {"id": c}});
    let source = main.join(".git/tico-chat-source.git");

    let first = crate::sessions::PersonalCopy::make(&main, &projects, &state, &room("c1"))
        .await
        .unwrap();
    // A copy of the source's object files (loose objects come over as files; `--no-local` sends one pack), its own
    // files never linked, no remote, and only what a branch reaches.
    assert!(source.join("HEAD").is_file() && loose(&first.0));
    assert!(!first.0.join(".git/objects/info/alternates").exists());
    assert_eq!(repo_git(&first.0, &["remote"]), "");
    assert!(has(&first.0, &old) && !has(&first.0, &staged));
    std::fs::write(first.0.join("AGENTS.md"), "changed by the last turn\n").unwrap();
    std::fs::write(first.0.join("left.txt"), "left by the last turn\n").unwrap();
    let path = first.0.clone();
    drop(first);
    // A file only a copy of the source's object folder brings (the source is repacked below: no loose objects then).
    std::fs::write(source.join("objects/info/from-source"), "").unwrap();
    assert!(!path.exists());

    repo_git(&main, &["branch", "-qD", "old"]);
    std::fs::write(main.join("new.txt"), "since\n").unwrap();
    repo_git(&main, &["add", "-A"]);
    repo_git(&main, &["commit", "-qm", "since"]);
    // Two rooms at once from the one source, each clean, on the checkout's newest commit.
    let (c1, c2) = (room("c1"), room("c2"));
    let (a, b) = tokio::join!(
        crate::sessions::PersonalCopy::make(&main, &projects, &state, &c1),
        crate::sessions::PersonalCopy::make(&main, &projects, &state, &c2),
    );
    let (a, b) = (a.unwrap(), b.unwrap());
    assert_eq!(a.0, path);
    for copy in [&a.0, &b.0] {
        assert!(
            copy.join(".git/objects/info/from-source").exists(),
            "{} was not copied from the source",
            copy.display()
        );
        assert_eq!(repo_git(copy, &["status", "--porcelain", "--ignored"]), "");
        assert_eq!(
            repo_git(copy, &["rev-parse", "HEAD"]),
            repo_git(&main, &["rev-parse", "HEAD"])
        );
        assert_eq!(
            std::fs::read_to_string(copy.join("AGENTS.md")).unwrap(),
            "# Assistant\n"
        );
        assert!(copy.join("new.txt").exists() && !copy.join("left.txt").exists());
        assert_eq!(repo_git(copy, &["remote"]), "");
        // The deleted branch's file is in neither copy, as a clone of the checkout would not send it.
        assert!(!has(copy, &old) && !has(copy, &staged));
    }
    drop((a, b));

    // An annotated tag deleted in the checkout while its commit stays on a branch: its tag object goes too.
    repo_git(&main, &["tag", "-a", "v1", "-m", "release"]);
    let tag = repo_git(&main, &["rev-parse", "v1"]);
    let tagged = crate::sessions::PersonalCopy::make(&main, &projects, &state, &c1)
        .await
        .unwrap();
    assert!(has(&tagged.0, &tag));
    drop(tagged);
    repo_git(&main, &["tag", "-d", "v1"]);
    let untagged = crate::sessions::PersonalCopy::make(&main, &projects, &state, &c1)
        .await
        .unwrap();
    assert!(
        !has(&untagged.0, &tag),
        "a deleted tag's object reached the copy"
    );
    drop(untagged);

    // A refresh cut off before its prune: what it left behind, which no ref names any longer, goes on the next one.
    let left = dir.join("left-behind.txt");
    std::fs::write(&left, "cut off\n").unwrap();
    let blob = repo_git(&source, &["hash-object", "-w", left.to_str().unwrap()]);
    repo_git(&source, &["config", "tico.refreshing", "true"]);
    let after = crate::sessions::PersonalCopy::make(&main, &projects, &state, &c1)
        .await
        .unwrap();
    assert!(!has(&after.0, &blob) && !has(&source, &blob));
    let marked = std::process::Command::new("git")
        .args([
            "-C",
            source.to_str().unwrap(),
            "config",
            "--get",
            "tico.refreshing",
        ])
        .status()
        .unwrap();
    assert!(!marked.success(), "a finished refresh leaves no mark");
    drop(after);
    std::fs::remove_dir_all(dir).ok();
}

/// One personal chat turn's refresh of the bot's checkout, as `execute` runs it; the turn's flight marks. The
/// fetch it leaves running behind it is awaited, so nothing is left writing to the checkout.
async fn personal_refresh_marks(runner: &Runner, config: &Value) -> Value {
    let aid = format!("a-chat-{}", uuid::Uuid::new_v4().simple());
    let mut attempt = json!({"id": aid, "bot": "ops", "config": config, "personal": true,
                             "conversation": {"id": "c1", "scope": "personal"},
                             "message": {"from_actor": "human:ann"}});
    let lost = AtomicBool::new(false);
    let place = runner.enter_lanes(&attempt, &lost).await.unwrap();
    assert!(place.personal && place.disposable);
    let chat = crate::sessions::chat_refresh(&place, &attempt);
    crate::flight::track();
    crate::flight::phase("claimed", &aid);
    let env = crate::env::process_environment();
    crate::fetch_fresh::in_turn(
        &aid,
        chat,
        runner.refresh_checkout(&place, &mut attempt, &env),
    )
    .await
    .unwrap();
    crate::fetch_fresh::behind_done(&place.main_path, &env).await;
    let marks = crate::flight::timings(&aid).unwrap()["phases"].clone();
    crate::flight::turn_end(&aid, "ops", "pi", "completed", true);
    marks
}

#[tokio::test]
async fn a_personal_chat_starts_on_the_runners_recent_fetch() {
    let (runner, dir) = runner_at("http://127.0.0.1:1", "personal-fetch");
    let config = json!({"session": "bot"});
    let (remote, seed) = (dir.join("ops.git"), dir.join("seed"));
    let main = crate::sessions::local_path(&runner.config, "ops", &config);
    repo_git(&dir, &["init", "--bare", "-q", remote.to_str().unwrap()]);
    repo_git(
        &dir,
        &[
            "clone",
            "-q",
            remote.to_str().unwrap(),
            seed.to_str().unwrap(),
        ],
    );
    let push = |file: &str| {
        std::fs::write(seed.join(file), "elsewhere\n").unwrap();
        repo_git(&seed, &["add", "-A"]);
        repo_git(&seed, &["commit", "-qm", file]);
        repo_git(&seed, &["push", "-q", "origin", "HEAD:main"]);
    };
    push("AGENTS.md");
    std::fs::create_dir_all(main.parent().unwrap()).unwrap();
    repo_git(
        &dir,
        &[
            "clone",
            "-q",
            remote.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    // The first personal turn fetches before it starts: the runner has no recent fetch.
    push("first.md");
    let marks = personal_refresh_marks(&runner, &config).await;
    assert!(
        marks.get("fetched_first").is_some() && marks.get("fetch_skipped").is_none(),
        "{marks}"
    );
    assert!(main.join("first.md").is_file());
    // The next one, moments later, starts on that fetch and fetches behind it.
    push("late.md");
    let marks = personal_refresh_marks(&runner, &config).await;
    assert!(
        marks.get("fetch_skipped").is_some() && marks.get("fetched_first").is_none(),
        "{marks}"
    );
    assert!(
        !main.join("late.md").exists(),
        "the personal chat fetched before it started"
    );
    // Past CHAT_FRESH_FOR it fetches first again.
    crate::fetch_fresh::CHAT_OVERRIDE.with(|v| v.set(Some(Duration::ZERO)));
    push("paused.md");
    let marks = personal_refresh_marks(&runner, &config).await;
    crate::fetch_fresh::CHAT_OVERRIDE.with(|v| v.set(None));
    assert!(
        marks.get("fetched_first").is_some() && marks.get("fetch_skipped").is_none(),
        "{marks}"
    );
    assert!(main.join("paused.md").is_file());
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_memory_pass_without_a_checkout_of_its_own_is_refused_and_an_ordinary_task_still_falls_back_to_the_bots_checkout(
) {
    let (url, _seen, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    let env = crate::env::Env::new();
    let bot = format!("pass-{}", uuid::Uuid::new_v4().simple());
    let config = json!({"runtime": "pi", "harness": "pi", "model": "synthetic"});
    // A folder that is no git checkout: its task worktree cannot be made, so the placement has no checkout of its own.
    let main = crate::sessions::local_path(&runner.config, &bot, &config);
    std::fs::create_dir_all(&main).unwrap();
    for pass in [true, false] {
        let mut config = config.clone();
        if pass {
            config["memory_pass"] = json!(true);
        }
        let mut attempt = json!({"id": format!("a-pass-{pass}"), "bot": bot, "token": "synthetic", "lease_seconds": 120,
                                 "lane": "task:t-pass", "task": {"id": "t-pass"},
                                 "conversation": {"id": "c1"}, "message": {"refs": {}}, "config": config});
        let lost = AtomicBool::new(false);
        let mut place = runner.enter_lanes(&attempt, &lost).await.unwrap();
        let placed = runner
            .place_turn(&mut place, &mut attempt, &env, &lost)
            .await;
        if pass {
            assert!(
                placed.unwrap_err().contains("no checkout of its own"),
                "a pass must not run in the bot's checkout"
            );
        } else {
            assert!(
                placed.is_ok(),
                "an ordinary task keeps its fallback: {placed:?}"
            );
            assert!(
                place.session_path.is_none(),
                "an ordinary task runs in the bot's checkout as before"
            );
        }
        drop(place);
    }
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_task_never_falls_back_to_the_bots_checkout_when_its_upstream_cannot_be_read() {
    let _controls = RunControls;
    crate::sessions::WORKTREE_WAIT.with(|v| v.set(Some((Duration::ZERO, Duration::ZERO))));
    let (url, _seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "task-upstream-unreadable");
    let mut env = crate::env::Env::new();
    env.insert(
        "PATH".into(),
        "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin".into(),
    );
    // A checkout Git confirms has no upstream keeps its fallback; one whose upstream is configured but can't be
    // read (its remote is gone) is not known to have none, so the task's turn fails instead.
    for (case, unreadable) in [("no-upstream", false), ("unreadable", true)] {
        let bot = format!("{case}-{}", uuid::Uuid::new_v4().simple());
        let task = format!("task-{case}");
        let config = json!({"runtime": "pi", "harness": "pi", "model": "synthetic"});
        let main = crate::sessions::local_path(&runner.config, &bot, &config);
        std::fs::create_dir_all(&main).unwrap();
        repo_git(&main, &["init", "-q", "-b", "main"]);
        std::fs::write(main.join("AGENT.md"), "# Fixture\n").unwrap();
        repo_git(&main, &["add", "-A"]);
        repo_git(&main, &["commit", "-qm", "start"]);
        if unreadable {
            repo_git(&main, &["config", "branch.main.remote", "missing-remote"]);
            repo_git(&main, &["config", "branch.main.merge", "refs/heads/main"]);
        }
        let mut attempt = json!({
            "id": format!("a-{case}"), "bot": bot, "token": "synthetic", "lease_seconds": 120,
            "lane": format!("task:{task}"), "task": {"id": task},
            "conversation": {"id": "c1"}, "message": {"refs": {}}, "config": config
        });
        let lost = AtomicBool::new(false);
        let mut place = runner.enter_lanes(&attempt, &lost).await.unwrap();
        let session = crate::sessions::path_for(&runner.config.projects_dir(), &bot, &task);
        let placed = runner
            .place_turn(&mut place, &mut attempt, &env, &lost)
            .await;
        assert!(place.session_path.is_none());
        assert!(!session.exists(), "no task worktree was made");
        if unreadable {
            let error =
                placed.expect_err("an unreadable upstream must not use the shared checkout");
            assert!(
                error.contains(crate::sessions::UPSTREAM_LOOKUP_FAILED),
                "{error}"
            );
            assert!(error.contains("fatal:"), "Git's reason is kept: {error}");
            assert!(
                !place.has_checkout(),
                "a refused placement holds no shared checkout"
            );
        } else {
            assert!(placed.is_ok(), "no upstream keeps its fallback: {placed:?}");
            assert!(
                place.has_checkout(),
                "it runs in the bot's checkout as before"
            );
        }
        drop(place);
    }
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

fn repo_git(dir: &Path, args: &[&str]) -> String {
    let out = std::process::Command::new("git")
        .args([
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "init.defaultBranch=main",
            "-c",
            "commit.gpgsign=false",
        ])
        .args(args)
        .current_dir(dir)
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "git {args:?}: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}

fn burst_checkout_fixture(dir: &Path, path: &Path) -> PathBuf {
    let remote = dir.join("remote.git");
    let seed = dir.join("seed");
    let origin = "https://github.com/acme/bot.git";
    repo_git(dir, &["init", "--bare", "-q", remote.to_str().unwrap()]);
    repo_git(
        dir,
        &[
            "clone",
            "-q",
            remote.to_str().unwrap(),
            seed.to_str().unwrap(),
        ],
    );
    std::fs::write(seed.join("AGENT.md"), "# Fixture\n").unwrap();
    repo_git(&seed, &["add", "AGENT.md"]);
    repo_git(&seed, &["commit", "-qm", "seed"]);
    repo_git(&seed, &["push", "-q", "origin", "main"]);
    repo_git(
        dir,
        &[
            "clone",
            "-q",
            remote.to_str().unwrap(),
            path.to_str().unwrap(),
        ],
    );
    repo_git(path, &["remote", "set-url", "origin", origin]);
    repo_git(
        path,
        &[
            "config",
            &format!("url.{}.insteadOf", remote.display()),
            origin,
        ],
    );
    remote
}

#[tokio::test]
async fn burst_checkout_requires_a_clean_tree_published_to_base() {
    let (runner, dir) = runner_at("http://127.0.0.1:1", "burst-checkout");
    let path = dir.join("checkout");
    let remote = burst_checkout_fixture(&dir, &path);
    let env = crate::env::process_environment();
    std::fs::write(path.join("AGENT.md"), "# Published turn\n").unwrap();
    assert!(
        !runner
            .publish_burst_checkout(&path, "acme/bot", &env, true)
            .await
    );
    repo_git(&path, &["commit", "-qam", "turn"]);
    assert!(
        !runner
            .publish_burst_checkout(&path, "acme/other", &env, true)
            .await
    );
    assert!(
        runner
            .publish_burst_checkout(&path, "acme/bot", &env, true)
            .await
    );
    assert_eq!(
        repo_git(&remote, &["show", "main:AGENT.md"]),
        "# Published turn"
    );
    std::fs::rename(&remote, dir.join("unavailable.git")).unwrap();
    assert!(
        !runner
            .publish_burst_checkout(&path, "acme/bot", &env, true)
            .await
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn burst_turns_start_only_on_a_checkout_with_nothing_unpushed() {
    let (runner, dir) = runner_at("http://127.0.0.1:1", "burst-ready");
    let path = dir.join("checkout");
    burst_checkout_fixture(&dir, &path);
    let ready = || crate::readiness::burst_checkout_ready(&path, "acme/bot");
    assert!(ready().await);
    assert!(!crate::readiness::burst_checkout_ready(&path, "acme/other").await);
    std::fs::write(path.join("AGENT.md"), "# Left by a stopped turn\n").unwrap();
    assert!(!ready().await, "a dirty tree is not started on");
    repo_git(&path, &["commit", "-qam", "unscanned"]);
    assert!(!ready().await, "a commit origin lacks is not started on");
    let env = crate::env::process_environment();
    assert!(
        runner
            .publish_burst_checkout(&path, "acme/bot", &env, true)
            .await
    );
    assert!(ready().await, "once published, the checkout is ready again");
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn burst_restart_checks_the_checkout_before_recovering_its_record() {
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "burst-restart");
    let path = runner.config.projects_dir().join("bot-burst-restart");
    let remote = burst_checkout_fixture(&dir, &path);
    for (id, started, problem) in [
        ("published", true, None),
        ("local-commit", true, Some("unpublished")),
        ("claimed", false, None),
    ] {
        if id == "local-commit" {
            std::fs::write(path.join("AGENT.md"), "# Interrupted turn\n").unwrap();
            repo_git(&path, &["commit", "-qam", "interrupted turn"]);
        }
        if !started {
            assert_eq!(repo_git(&remote, &["show", "main:AGENT.md"]), "# Fixture");
            std::fs::rename(&remote, dir.join("unavailable.git")).unwrap();
        }
        let before = runner_from(&dir);
        before
            .state
            .record(&json!({
                "id": id, "bot": "burst-restart", "burst_repository": "acme/bot",
            }))
            .unwrap();
        if started {
            before.state.phase(id, "running").unwrap();
        }
        drop(before);

        runner_from(&dir).recover_output().await;
        let posted = seen.lock().unwrap();
        let route = format!("/attempts/{id}/complete");
        let (_, _, completion) = posted.iter().find(|(_, p, _)| p.ends_with(&route)).unwrap();
        assert_eq!(completion["outcome"], "interrupted");
        assert_eq!(
            completion.get("burst_checkout"),
            problem.map(|value| json!(value)).as_ref()
        );
    }
    server.abort();
    std::fs::remove_dir_all(dir).unwrap();
}

/// Only the hub's own refusal makes a saved result historical. A page in front of the hub is not one.
#[tokio::test]
async fn a_saved_result_is_kept_for_the_hub_when_something_else_answers_for_it() {
    let pages = std::sync::atomic::AtomicUsize::new(1);
    let (url, seen) = crate::drive::tests::hub_answering(move |path, body| {
        if path.ends_with("/events") && pages.swap(0, Ordering::SeqCst) == 1 {
            ("200 OK", json!("Back in a moment"))
        } else {
            crate::drive::tests::events_taken(body)
        }
    })
    .await;
    let (runner, dir) = runner_at(&url, "page-for-hub");
    let state = &runner.state;
    state.record(&json!({"id": "a1", "bot": "ops"})).unwrap();
    state.phase("a1", "running").unwrap();
    state
        .append("a1", "message", &json!({"text": "Done."}))
        .unwrap();
    let done = json!({"outcome": "completed", "text": "Done."});
    state.finish("a1", done.as_object().unwrap(), None).unwrap();
    runner.recover_output().await;
    assert_eq!(
        state.unfinished().unwrap().len(),
        1,
        "the hub never saw the result, so it is still to be sent"
    );
    runner.recover_output().await;
    assert!(state.unfinished().unwrap().is_empty());
    let sent = seen.lock().unwrap().clone();
    assert!(
        sent.iter()
            .any(|r| r.contains("/attempts/a1/complete") && r.contains("Done.")),
        "{sent:?}"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

/// One failed write in this computer's own store, while a turn runs or as it ends, says nothing about its result.
#[tokio::test]
async fn a_failed_local_write_does_not_end_a_turn_or_drop_its_result() {
    result_with_failing_writes("ack").await;
}

/// A disk that cannot take the result does not keep it from the hub.
#[tokio::test]
async fn a_result_that_cannot_be_saved_still_reaches_the_hub() {
    result_with_failing_writes("completion").await;
}

/// The hub gets a turn's own result though every write to `column` of its row fails while it runs.
async fn result_with_failing_writes(column: &str) {
    let _controls = RunControls;
    let _home = PrivateHome::claude(true);
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let db = rusqlite::Connection::open(runner.state.directory.join("runner.sqlite")).unwrap();
    db.execute_batch(&format!(
        "CREATE TRIGGER fail_write BEFORE UPDATE OF {column} ON attempts BEGIN SELECT RAISE(FAIL, 'synthetic failure'); END;"
    ))
    .unwrap();
    let script = "case \"$*\" in *--version*) echo '2.1.999 (Claude Code)'; exit 0;; *--help*) exit 0;; esac\n\
        IFS= read -r line\n\
        echo '{\"type\":\"system\",\"subtype\":\"init\",\"session_id\":\"acme-session\"}'\n\
        echo '{\"type\":\"result\",\"subtype\":\"success\",\"result\":\"Acme completed once.\"}'\n";
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            "/bin/sh".into(),
            "-c".into(),
            script.into(),
            "fake".into(),
        ])
    });
    let attempt = json!({"id": "a-write", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
        "conversation": {"id": "c1"}, "message": {"refs": {}},
        "config": {"runtime": "claude", "harness": "claude", "model": "synthetic-primary", "session": "bot"}});
    // Whether the turn sent its result itself or left it for recovery, the hub gets it.
    let _ = tokio::time::timeout(Duration::from_secs(30), runner.clone().execute(attempt))
        .await
        .expect("the turn did not end");
    db.execute_batch("DROP TRIGGER fail_write").unwrap();
    runner.recover_output().await;
    let sent = seen.lock().unwrap().clone();
    let result = sent
        .iter()
        .find(|(_, p, _)| p.ends_with("/attempts/a-write/complete"))
        .map(|(_, _, b)| b.clone())
        .unwrap_or_else(|| panic!("the result never reached the hub: {sent:?}"));
    assert_eq!(result["outcome"], "completed", "{result}");
    assert_eq!(result["text"], "Acme completed once.");
    server.abort();
    drop(db);
    std::fs::remove_dir_all(dir).unwrap();
}

/// A turn on the main lane that commits to its memory, its checkout having a remote of its own: what the remote holds
/// after it, and how often the turn offered its result.
async fn main_lane_memory_pushed() -> (Value, String, usize) {
    let (completions, seen, dir) = main_lane_memory_turn().await;
    let pushed = repo_git(
        &dir.join("remote.git"),
        &["show", "main:memory/learnings.md"],
    );
    let offers = seen
        .iter()
        .filter(|(_, p, _)| p.ends_with("/complete"))
        .count();
    std::fs::remove_dir_all(dir).unwrap();
    (completions[0].clone(), pushed, offers)
}

/// A turn on the main lane that commits memory in a checkout whose remote is `remote.git` in the returned folder.
async fn main_lane_memory_turn() -> (Vec<Value>, Vec<(String, String, Value)>, PathBuf) {
    let (_threads, _prompts, completions, _injected, seen, dir) = claude_rig_kept(
        &[json!({"session": "task"})],
        &[],
        &[],
        &[],
        json!({
            "lane": "main",
            "conversation": {"id": "c-call", "kind": "chat", "room_key": "live-meeting:call"},
            "message": {"id": "request", "body": "Remember to check the runbook.", "refs": {
                "live_meeting": {"meeting_id": "call", "turn_id": "turn"}
            }}
        }),
        |projects| {
            let root = projects.parent().unwrap();
            let checkout = projects.join("bot-ops");
            let remote = root.join("remote.git");
            repo_git(root, &["init", "--bare", "-q", remote.to_str().unwrap()]);
            repo_git(&checkout, &["init", "-q"]);
            repo_git(&checkout, &["add", "AGENT.md"]);
            repo_git(&checkout, &["commit", "-qm", "start"]);
            repo_git(
                &checkout,
                &["remote", "add", "origin", remote.to_str().unwrap()],
            );
            repo_git(&checkout, &["push", "-qu", "origin", "main"]);
            std::fs::write(root.join("edits-0"), "").unwrap();
        },
    )
    .await;
    (completions, seen, dir)
}

/// The hub shows the turn answered, so nobody would run it again for the commits only this computer has. A later turn in
/// the same checkout may have committed something its own check held back, so then nothing is pushed on its behalf.
#[tokio::test]
async fn a_runner_that_dies_before_it_pushed_a_turns_commits_pushes_them_when_it_is_back() {
    for later in [false, true] {
        DIES_OWING.with(|dies| dies.set(true));
        let (_completions, _seen, dir) = main_lane_memory_turn().await;
        let remote = dir.join("remote.git");
        let head = |at: &Path| repo_git(at, &["rev-parse", "main"]);
        let (before, made) = (head(&remote), head(&dir.join("projects/bot-ops")));
        assert_ne!(before, made, "it died before the push");
        let (runner, server) = started_again(&dir).await;
        if later {
            let claim = json!({"id": "a-later", "bot": "ops", "lane": "main"});
            runner.state.record(&claim).unwrap();
        }
        assert_eq!(runner.state.owing().unwrap().len(), 1);
        runner.pay_owed().await;
        let expected = if later { before } else { made };
        assert_eq!(head(&remote), expected, "later: {later}");
        assert!(runner.state.owing().unwrap().is_empty());
        server.abort();
        std::fs::remove_dir_all(dir).unwrap();
    }
}

/// The runner of a rig's folder, started again on what the last one saved.
async fn started_again(dir: &Path) -> (Arc<Runner>, tokio::task::JoinHandle<()>) {
    let (url, _seen, server) = recording_server().await;
    let projects = dir.join("projects");
    let config = json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": projects});
    std::fs::write(dir.join("runner.json"), config.to_string()).unwrap();
    (runner_from(dir), server)
}

/// The hub token the first turn below is given and commits.
const LEAKED: &str = "synthetic-leaked-value";

/// A bot's checkout with a remote, `remote.git` beside the projects: a rig's first turn commits `first` to it, and each
/// of `later` more an innocent note.
fn notes_ready(projects: &Path, first: &str, later: usize) {
    let root = projects.parent().unwrap();
    let checkout = projects.join("bot-ops");
    let remote = root.join("remote.git");
    repo_git(root, &["init", "--bare", "-q", remote.to_str().unwrap()]);
    repo_git(&checkout, &["init", "-q"]);
    repo_git(&checkout, &["add", "AGENT.md"]);
    repo_git(&checkout, &["commit", "-qm", "start"]);
    repo_git(
        &checkout,
        &["remote", "add", "origin", remote.to_str().unwrap()],
    );
    repo_git(&checkout, &["push", "-qu", "origin", "main"]);
    std::fs::write(root.join("notes-0"), first).unwrap();
    for n in 1..=later {
        std::fs::write(root.join(format!("notes-{n}")), "Innocent\n").unwrap();
    }
}

/// A turn that commits its own token, then one for each of `later`, a token of its own each, that commits an innocent
/// note in the same checkout, on a runner started again. The remote is `remote.git` in the returned folder.
async fn turns_after_a_leak(
    place: Value,
    later: &[&str],
    before_turn: impl Fn(usize, &Path),
) -> (Vec<Value>, PathBuf) {
    let turns: Vec<Value> = [LEAKED]
        .iter()
        .chain(later)
        .map(|token| json!({"session": "task", "restarts": true, "attempt": {"token": token}}))
        .collect();
    let (_, _, completions, _, _, dir) = claude_rig_each_turn(
        &turns,
        &[],
        &[],
        &[],
        place,
        |projects| notes_ready(projects, &format!("key={LEAKED}\n"), later.len()),
        before_turn,
    )
    .await;
    let said = text_of(&completions[0]["text"]);
    assert!(
        said.contains("not pushed: a commit made this turn contains a secret"),
        "{said}"
    );
    (completions, dir)
}

/// The leaked commit is on no branch of the remote, and still in the checkout it was made in.
fn assert_held(dir: &Path, checkout: &Path) {
    let kept = repo_git(checkout, &["log", "-p"]);
    assert!(kept.contains(LEAKED), "the commit is gone: {kept}");
    let sent = repo_git(&dir.join("remote.git"), &["log", "-p", "--all"]);
    assert!(!sent.contains(LEAKED), "the secret went out: {sent}");
}

/// The next turn in a checkout holds back the commit an earlier one left there, whether it was given the secret in it or
/// not. The turn that made the commit said so, and nothing else is held, so this one says nothing.
async fn next_turn_holds_it(place: Value, checkout: &str) {
    for token in [LEAKED, "synthetic-other-value"] {
        let (completions, dir) = turns_after_a_leak(place.clone(), &[token], |_, _| ()).await;
        assert_eq!(completions[1]["outcome"], "completed", "{completions:?}");
        assert_held(&dir, &dir.join("projects").join(checkout));
        let said = text_of(&completions[1]["text"]);
        assert!(!said.contains("not pushed"), "{token}: {said}");
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[tokio::test]
async fn a_commit_held_back_for_a_secret_does_not_go_out_with_the_next_turn_in_the_bots_checkout() {
    next_turn_holds_it(json!({"lane": "main"}), "bot-ops").await;
}

#[tokio::test]
async fn a_commit_held_back_for_a_secret_does_not_go_out_with_the_next_turn_in_a_tasks_worktree() {
    let place = json!({"lane": "task:t-leak", "task": {"id": "t-leak"}});
    let session = crate::sessions::path_for(Path::new(""), "ops", "t-leak");
    next_turn_holds_it(place, session.to_str().unwrap()).await;
}

#[tokio::test]
async fn a_commit_held_back_for_a_secret_does_not_go_out_when_the_runner_starts() {
    let (_, dir) = turns_after_a_leak(json!({"lane": "main"}), &[], |_, _| ()).await;
    push_at_start(&dir).await;
    assert_held(&dir, &dir.join("projects/bot-ops"));
    std::fs::remove_dir_all(dir).unwrap();
}

/// The runner of a rig's folder starts again and pushes what its bot's checkout still has.
async fn push_at_start(dir: &Path) {
    let (runner, server) = started_again(dir).await;
    *runner.assignments.lock().unwrap() =
        Arc::new(vec![json!({"bot": "ops", "runner_id": "r1", "config": {}})]);
    runner.assignments_answers.store(1, Ordering::SeqCst);
    runner.push_backlog().await;
    server.abort();
}

/// A rig's turn that is granted the company's credential, or nothing, and in which the runner may die.
fn granted_turn(granted: bool, dies: bool) -> Value {
    let token = format!("run-{}", uuid::Uuid::new_v4().simple());
    let credential = json!({"id": "cred-acme", "name": "Acme", "env": "ACME_KEY", "kind": "secret", "value": LEAKED});
    let credentials = if granted { vec![credential] } else { vec![] };
    let answer = json!({ "credentials": credentials });
    grants().lock().unwrap().insert(token.clone(), answer);
    let mut attempt = json!({"token": token, "credential_vault": true});
    if dies {
        // Marks are told apart by the runs under way in this process, those of other tests too.
        attempt["id"] = json!(format!("a-dies-{}", uuid::Uuid::new_v4().simple()));
    }
    json!({"session": "task", "dies": dies, "attempt": attempt})
}

/// A turn that commits `first` and is cut off with its runner before that was looked through, then one for each of
/// `later`, granted the first one's credential or nothing.
async fn turns_after_a_death(place: Value, first: &str, later: &[bool]) -> (Vec<Value>, PathBuf) {
    let turns: Vec<Value> = std::iter::once(granted_turn(true, true))
        .chain(later.iter().map(|granted| granted_turn(*granted, false)))
        .collect();
    let ready = |projects: &Path| notes_ready(projects, first, later.len());
    let (_, _, completions, _, _, dir) =
        claude_rig_each_turn(&turns, &[], &[], &[], place, ready, |_, _| ()).await;
    (completions, dir)
}

#[tokio::test]
async fn a_secret_committed_before_the_runner_died_does_not_go_out_when_it_starts() {
    let first = format!("key={LEAKED}\n");
    let (_, dir) = turns_after_a_death(json!({"lane": "main"}), &first, &[]).await;
    push_at_start(&dir).await;
    assert_held(&dir, &dir.join("projects/bot-ops"));
    std::fs::remove_dir_all(dir).unwrap();
}

/// The turns after it in its checkout hold the commit, whether they were granted the secret in it or not. The first says
/// why, and a later one only when it knows more.
async fn later_turns_hold_it(place: Value, checkout: &str) {
    let first = format!("key={LEAKED}\n");
    let unchecked =
        "not pushed: what a turn that was cut off committed is not checked for secrets yet";
    let secret = "not pushed: an earlier commit contains a secret";
    for (later, expected) in [
        (&[false][..], Some(unchecked)),
        (&[false, false], None),
        (&[false, true], Some(secret)),
        (&[true], Some(secret)),
        (&[true, false], None),
    ] {
        let (completions, dir) = turns_after_a_death(place.clone(), &first, later).await;
        let last = completions.last().unwrap();
        assert_eq!(last["outcome"], "completed", "{completions:?}");
        assert_held(&dir, &dir.join("projects").join(checkout));
        let said = text_of(&last["text"]);
        assert_eq!(
            said.matches("not pushed").count(),
            usize::from(expected.is_some()),
            "{later:?}: {said}"
        );
        assert!(
            said.contains(expected.unwrap_or("Done.")),
            "{later:?}: {said}"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}

/// While git cannot read the checkout, one reply says that nothing goes out. What was held before is not news after it.
#[tokio::test]
async fn a_checkout_git_cannot_read_is_held_and_said_once() {
    let was = std::cell::RefCell::new(String::new());
    let (completions, dir) = turns_after_a_leak(
        json!({"lane": "main"}),
        &["synthetic-other-value"; 3],
        |n, projects| {
            let checkout = projects.join("bot-ops");
            let branch = checkout.join(".git/refs/heads/main");
            if n == 1 {
                *was.borrow_mut() = repo_git(&checkout, &["rev-parse", "HEAD"]);
                std::fs::write(branch, "not a commit\n").unwrap();
            } else if n == 3 {
                std::fs::write(branch, format!("{}\n", was.borrow().trim())).unwrap();
            }
        },
    )
    .await;
    let said: Vec<_> = completions.iter().map(|c| text_of(&c["text"])).collect();
    assert!(
        said[1].contains("is not checked for secrets yet"),
        "{said:?}"
    );
    assert!(!said[2].contains("not pushed"), "{said:?}");
    assert!(!said[3].contains("not pushed"), "{said:?}");
    assert_held(&dir, &dir.join("projects/bot-ops"));
    std::fs::remove_dir_all(dir).unwrap();
}

/// A turn makes its folder a repository and commits nothing: nothing to hold back. The next one's commit is looked through.
#[tokio::test]
async fn a_checkout_with_no_commits_yet_holds_nothing() {
    let turns = [0, 1].map(|_| json!({"session": "task", "attempt": {"token": LEAKED}}));
    let (_, _, completions, _, _, dir) = claude_rig_each_turn(
        &turns,
        &[],
        &[],
        &[],
        json!({"lane": "main"}),
        |projects| {
            let root = projects.parent().unwrap();
            std::fs::write(root.join("inits-0"), "").unwrap();
            std::fs::write(root.join("notes-1"), format!("key={LEAKED}\n")).unwrap();
        },
        |n, projects| assert_eq!(projects.join("bot-ops/.git").exists(), n == 1),
    )
    .await;
    let said: Vec<_> = completions.iter().map(|c| text_of(&c["text"])).collect();
    assert!(!said[0].contains("not pushed"), "{said:?}");
    assert!(said[1].contains("contains a secret"), "{said:?}");
    std::fs::remove_dir_all(dir).unwrap();
}

/// Work with no secret in it waits for no more than the next turn that is granted what the one cut off was.
#[tokio::test]
async fn a_note_committed_before_the_runner_died_goes_out_with_the_next_turn_that_can_check_it() {
    let place = json!({"lane": "main"});
    let sent = |dir: &Path| {
        let files = ["ls-tree", "-r", "--name-only", "main"];
        repo_git(&dir.join("remote.git"), &files).contains("memory/note-0.md")
    };
    let (_, dir) = turns_after_a_death(place.clone(), "Innocent\n", &[]).await;
    push_at_start(&dir).await;
    assert!(!sent(&dir), "nobody has checked it");
    std::fs::remove_dir_all(dir).unwrap();
    for (later, goes) in [
        (&[false][..], false),
        (&[true][..], true),
        (&[false, true][..], true),
    ] {
        let (completions, dir) = turns_after_a_death(place.clone(), "Innocent\n", later).await;
        assert_eq!(sent(&dir), goes, "{later:?}");
        let said = text_of(&completions.last().unwrap()["text"]);
        assert_eq!(said.contains("not pushed"), !goes, "{later:?}: {said}");
        let left = std::fs::read_dir(dir.join("projects/bot-ops/.git")).unwrap();
        let marks = left.flatten().filter(|file| {
            let name = file.file_name().to_string_lossy().to_string();
            name.starts_with("tico-unchecked-")
        });
        assert_eq!(marks.count(), usize::from(!goes), "{later:?}");
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[tokio::test]
async fn a_secret_committed_before_the_runner_died_does_not_go_out_with_later_turns_in_the_bots_checkout(
) {
    later_turns_hold_it(json!({"lane": "main"}), "bot-ops").await;
}

#[tokio::test]
async fn a_secret_committed_before_the_runner_died_does_not_go_out_with_later_turns_in_a_tasks_worktree(
) {
    let place = json!({"lane": "task:t-dead", "task": {"id": "t-dead"}});
    let session = crate::sessions::path_for(Path::new(""), "ops", "t-dead");
    later_turns_hold_it(place, session.to_str().unwrap()).await;
}

/// What the first turn of a rig does with `tico task worktree <how>`: it commits `text` in a checkout of its task that
/// was not there when it started.
fn makes_a_checkout(projects: &Path, how: &'static str, text: String) {
    use crate::gittests::{base_clone, routed_server, worktree_turn, writable};
    let (root, projects) = (
        projects.parent().unwrap().to_path_buf(),
        projects.to_path_buf(),
    );
    std::thread::spawn(move || {
        while !root.join("env-0").exists() {
            std::thread::sleep(Duration::from_millis(20));
        }
        let given = std::fs::read_to_string(root.join("env-0")).unwrap();
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        runtime.block_on(async {
            let base = base_clone(&root, &projects);
            let tree = projects.join("tasks/t7/product");
            let (_, _seen, routes, url) = routed_server().await;
            let mut turn = worktree_turn(&root, &projects, &url);
            for key in ["HUB_TOKEN", crate::gitcred::SOCKET_ENV] {
                let line = given.lines().find_map(|l| l.strip_prefix(&format!("{key}=")));
                turn.insert(key.into(), line.unwrap().into());
            }
            let link = json!({"link_id": "link-0007", "branch": "tico/made", "path": "tasks/t7/product",
                              "repo": "org/product", "state": "pending",
                              "checkout_state": if how == "add" { "queued" } else { "attached_pending" }});
            for (route, answer) in [
                ("GET /api/v2/runners/me/repositories", writable("")),
                ("POST /api/v2/tasks/task-0007/worktrees", link.clone()),
                ("POST /api/v2/tasks/task-0007/worktrees/attach", link),
            ] {
                routes.lock().unwrap().insert(route.into(), (200, answer));
            }
            let commits = || {
                std::fs::write(tree.join("note.md"), &text).unwrap();
                repo_git(&tree, &["add", "-A"]);
                repo_git(&tree, &["commit", "-qm", "a note"]);
            };
            let mut named = "org/product";
            if how == "attach" {
                named = "tasks/t7/product";
                let at = tree.to_str().unwrap();
                let add = ["worktree", "add", "-q", "-b", "tico/made", at, "origin/main"];
                repo_git(&base, &add);
                commits();
            }
            let made = crate::worktrees::cli::run(how, named, None, &turn).await;
            made.unwrap_or_else(|e| panic!("{}", e.to_json()));
            if how == "add" {
                commits();
            }
        });
        std::fs::write(root.join("made-0"), "").unwrap();
    });
}

/// What a turn commits in a checkout that it makes or attaches itself goes nowhere until it was looked through: at the
/// turn's end, or by the next turn that is given the checkout when the runner died before that.
#[tokio::test]
async fn commits_in_a_checkout_made_during_a_turn_are_held_until_they_are_looked_through() {
    let unchecked = Some("what a turn committed is not checked for secrets yet");
    let secret = Some("an unpushed commit holds a secret");
    let leaks = format!("key={LEAKED}\n");
    for (how, text, dies, later, expected) in [
        ("add", leaks.as_str(), false, false, secret),
        ("add", "Innocent\n", false, false, None),
        ("add", leaks.as_str(), true, false, unchecked),
        ("add", leaks.as_str(), true, true, secret),
        ("add", "Innocent\n", true, true, None),
        ("attach", leaks.as_str(), false, false, secret),
        ("attach", leaks.as_str(), true, false, unchecked),
    ] {
        let mut turns = vec![granted_turn(true, dies)];
        if later {
            let mut turn = granted_turn(true, false);
            turn["restarts"] = json!(true);
            turn["attempt"]["worktrees"] =
                json!([{"path": "tasks/t7/product", "repo": "org/product"}]);
            turns.push(turn);
        }
        let ready = |projects: &Path| {
            let root = projects.parent().unwrap();
            for file in ["makes", "made-1"] {
                std::fs::write(root.join(file), "").unwrap();
            }
        };
        let makes = |n: usize, projects: &Path| {
            if n == 0 {
                makes_a_checkout(projects, how, text.into());
            }
        };
        let place = json!({"lane": "main"});
        let (_, _, _, _, _, dir) =
            claude_rig_each_turn(&turns, &[], &[], &[], place, ready, makes).await;
        let tree = dir.join("projects/tasks/t7/product");
        assert!(repo_git(&tree, &["log", "-1", "--format=%s"]).contains("a note"));
        let held = redact::held_back(&tree, "HEAD", &[]);
        assert_eq!(
            held, expected,
            "{how} {text:?}, dies: {dies}, later: {later}"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[tokio::test]
async fn a_commit_held_back_for_a_secret_does_not_go_out_with_a_later_turns_late_push() {
    for token in [LEAKED, "synthetic-other-value"] {
        let dies = |n, _: &Path| DIES_OWING.with(|dies| dies.set(n == 1));
        let (_, dir) = turns_after_a_leak(json!({"lane": "main"}), &[token], dies).await;
        let (runner, server) = started_again(&dir).await;
        assert!(!runner.state.owing().unwrap().is_empty());
        runner.pay_owed().await;
        assert!(runner.state.owing().unwrap().is_empty());
        assert_held(&dir, &dir.join("projects/bot-ops"));
        server.abort();
        std::fs::remove_dir_all(dir).unwrap();
    }
}

/// A hub that does not know this computer has said nothing about the result: it is still the hub's to have.
#[tokio::test]
async fn a_result_offered_while_the_hub_does_not_know_this_computer_is_offered_again() {
    let error = json!({"error": {"code": "unauthorized", "detail": "Unknown computer"}});
    hub_says("/complete", "401 Unauthorized", error);
    let rig = CodexRig::new().await;
    std::fs::write(rig.dir.join("mode.json"), "{}").unwrap();
    let config = json!({"runtime": "codex", "harness": "codex", "model": "gpt-5.5"});
    let attempt = room_attempt("a-unknown", json!({ "config": config }));
    rig.runner.clone().execute(attempt).await.unwrap_err();
    rig.runner.keeper.prune(true).await;
    assert_eq!(rig.runner.state.unfinished().unwrap().len(), 1);
    rig.runner.recover_output().await;
    assert!(rig.runner.state.unfinished().unwrap().is_empty());
    assert_eq!(posted(&rig.seen, "/attempts/a-unknown/complete"), 2);
}

#[tokio::test]
async fn a_call_turn_on_the_main_lane_pushes_its_memory() {
    let (completion, pushed, offers) = main_lane_memory_pushed().await;
    assert_eq!(completion["outcome"], "completed");
    assert_eq!(pushed, "rewritten");
    assert_eq!(offers, 1);
}

/// A hub that is away as a turn starts is no failure of its model: the turn keeps the model it was given.
#[tokio::test]
async fn a_hub_restart_before_a_turn_starts_does_not_move_it_to_its_fallback() {
    for route in ["/start-place", "/started"] {
        hub_away(route, 4);
        let (_threads, prompts, completions, _injected, seen, dir) = claude_rig_kept(
            &[json!({"fallback": {"harness": "claude", "model": "synthetic-fallback"}})],
            &[],
            &[],
            &[],
            json!({"start_reservation_seconds": 180}),
            |_| (),
        )
        .await;
        assert_eq!(completions[0]["outcome"], "completed", "{route}");
        assert_eq!(completions[0]["fallback"], Value::Null, "{route}");
        assert_eq!(prompts.len(), 1, "{route}: {prompts:?}");
        let asks = seen.iter().filter(|(_, p, _)| p.ends_with(route)).count();
        assert!(asks >= 5, "{route}: asked {asks} times");
        std::fs::remove_dir_all(dir).unwrap();
    }
}

/// Recovery pushes only on a later pass, so the turn itself outwaits a hub that restarts as it ends.
#[tokio::test]
async fn a_turn_that_ends_while_the_hub_restarts_still_pushes_its_commits() {
    hub_away("/complete", 4);
    let (completion, pushed, offers) = main_lane_memory_pushed().await;
    assert_eq!(completion["outcome"], "completed");
    assert_eq!(pushed, "rewritten");
    assert_eq!(offers, 5, "offered until the hub took it");
}

/// A reply the hub refuses for what it says ends its run as failed, with the reason. The person hears nothing else, so
/// it is said until the hub has it: by the turn, and by recovery for a result that was saved.
#[tokio::test]
async fn a_refused_reply_is_reported_to_a_hub_that_restarts() {
    let refuse = || {
        let error = json!({"code": "escape", "detail": "Synthetic rule"});
        hub_says("/complete", "403 Forbidden", json!({ "error": error }));
    };
    let rig = CodexRig::new().await;
    let offers = |id: &str| -> Vec<Value> {
        let route = format!("/attempts/{id}/complete");
        let seen = rig.seen.lock().unwrap();
        let offers = seen.iter().filter(|(_, p, _)| p.ends_with(&route));
        offers.map(|(_, _, body)| body.clone()).collect()
    };
    let said = "The hub refused this turn's reply: Synthetic rule";

    refuse();
    hub_away("/complete", 3);
    std::fs::write(rig.dir.join("mode.json"), "{}").unwrap();
    let config = json!({"runtime": "codex", "harness": "codex", "model": "gpt-5.5"});
    let attempt = room_attempt("a-live", json!({ "config": config }));
    rig.runner.clone().execute(attempt).await.unwrap();
    rig.runner.keeper.prune(true).await;
    let posts = offers("a-live");
    assert_eq!(posts.len(), 5, "{posts:?}");
    assert_eq!(posts[0]["outcome"], "completed");
    assert!(posts[1..]
        .iter()
        .all(|p| p["outcome"] == "failed" && p["text"] == said));

    let state = &rig.runner.state;
    state
        .record(&json!({"id": "a-saved", "bot": "ops"}))
        .unwrap();
    state.phase("a-saved", "running").unwrap();
    let done = json!({"outcome": "completed", "text": "Done."});
    state
        .finish("a-saved", done.as_object().unwrap(), None)
        .unwrap();
    refuse();
    hub_away("/complete", 1);
    rig.runner.recover_output().await;
    assert_eq!(state.unfinished().unwrap().len(), 1, "not said yet");
    refuse();
    rig.runner.recover_output().await;
    assert!(state.unfinished().unwrap().is_empty());
    let posts = offers("a-saved");
    assert_eq!(posts.len(), 4, "{posts:?}");
    assert_eq!(posts[3]["text"], said);
}

/// Nothing on this computer knows of a turn that could not be saved, so it goes back at once: no recovery reports it.
#[tokio::test]
async fn a_turn_that_cannot_be_saved_goes_back_unstarted() {
    let rig = CodexRig::new().await;
    let state = &rig.runner.state;
    let read_only = |on: bool| {
        state
            .with(|c| c.pragma_update(None, "query_only", on))
            .unwrap()
    };
    read_only(true);
    let config = json!({"runtime": "codex", "harness": "codex", "model": "gpt-5.5"});
    let attempt = room_attempt("a-full", json!({ "config": config }));
    rig.runner.clone().execute(attempt).await.unwrap();
    read_only(false);
    assert_eq!(posted(&rig.seen, "/attempts/a-full/started"), 0);
    let seen = rig.seen.lock().unwrap();
    let told: Vec<&Value> = seen
        .iter()
        .filter(|(_, path, _)| path.ends_with("/attempts/a-full/complete"))
        .map(|(_, _, body)| body)
        .collect();
    assert_eq!(told.len(), 1, "{told:?}");
    assert_eq!(
        (&told[0]["outcome"], &told[0]["last_seq"]),
        (&json!("interrupted"), &json!(0))
    );
}

/// A lease renewed after its turn has gone would hold the turn's work from every computer.
#[tokio::test]
async fn a_turn_that_panics_stops_renewing_its_lease() {
    let rig = CodexRig::new().await;
    RENEW_EVERY.with(|v| *v.borrow_mut() = Some(Duration::from_millis(20)));
    PANICS.with(|panics| panics.set(true));
    let config = json!({"runtime": "codex", "harness": "codex", "model": "gpt-5.5"});
    let attempt = room_attempt("a-panic", json!({ "config": config }));
    let ended = tokio::spawn(rig.runner.clone().execute(attempt)).await;
    assert!(ended.unwrap_err().is_panic());
    let renewals = || posted(&rig.seen, "/attempts/a-panic/renew");
    tokio::time::sleep(Duration::from_millis(200)).await; // one on its way as the turn ended still arrives
    let before = renewals();
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert_eq!(renewals(), before);
}

#[tokio::test]
async fn a_memory_pass_that_edits_commits_and_fails_is_discarded_before_its_turn_settles() {
    let base = Arc::new(Mutex::new(String::new()));
    let remote_path = Arc::new(Mutex::new(PathBuf::new()));
    let (base_out, remote_out) = (base.clone(), remote_path.clone());
    let (_threads, _prompts, completions, _injected, seen, dir) = claude_rig_kept(
        &[json!({"memory_pass": true})],
        &[],
        &[],
        &[0],
        json!({"lane": "task:t-pass", "task": {"id": "t-pass"}}),
        move |projects: &Path| {
            // A real checkout of the bot's repository, with a remote to compare main against.
            let root = projects.parent().unwrap().to_path_buf();
            let checkout = projects.join("bot-ops");
            std::fs::remove_dir_all(&checkout).ok();
            let remote = root.join("remote.git");
            repo_git(
                &root,
                &[
                    "init",
                    "--bare",
                    "-q",
                    "-b",
                    "main",
                    remote.to_str().unwrap(),
                ],
            );
            let seed = root.join("seed");
            repo_git(
                &root,
                &[
                    "clone",
                    "-q",
                    remote.to_str().unwrap(),
                    seed.to_str().unwrap(),
                ],
            );
            std::fs::write(seed.join("AGENT.md"), "# Ops\n").unwrap();
            repo_git(&seed, &["add", "-A"]);
            repo_git(&seed, &["commit", "-qm", "start"]);
            repo_git(&seed, &["push", "-q", "origin", "HEAD:main"]);
            repo_git(
                &root,
                &[
                    "clone",
                    "-q",
                    remote.to_str().unwrap(),
                    checkout.to_str().unwrap(),
                ],
            );
            *base_out.lock().unwrap() = repo_git(&checkout, &["rev-parse", "HEAD"]);
            *remote_out.lock().unwrap() = remote;
            // Process 0 of the fake Claude edits memory, commits, leaves more uncommitted, then fails.
            std::fs::write(root.join("edits-0"), "").unwrap();
        },
    )
    .await;
    let base = base.lock().unwrap().clone();
    let remote = remote_path.lock().unwrap().clone();
    assert_eq!(completions[0]["outcome"], "failed", "{:?}", completions[0]);
    let session = crate::sessions::path_for(&dir.join("projects"), "ops", "t-pass");
    assert_eq!(
        repo_git(&session, &["status", "--porcelain"]),
        "",
        "the pass left nothing uncommitted"
    );
    assert_eq!(
        repo_git(&session, &["rev-parse", "HEAD"]),
        base,
        "the pass's own commit was dropped"
    );
    assert!(
        !session.join("stray.txt").exists() && !session.join("memory").exists(),
        "the pass's files were removed"
    );
    assert_eq!(
        repo_git(&remote, &["rev-parse", "main"]),
        base,
        "main did not move"
    );
    let discarded = seen
        .iter()
        .position(|(_, _, body)| {
            body.to_string()
                .contains("Nightly memory tidy: this pass changed")
        })
        .expect("the discard was not recorded on the run");
    let settled = seen
        .iter()
        .position(|(_, path, _)| path.ends_with("/attempts/a-claude-0/complete"))
        .expect("the turn settled");
    assert!(
        discarded < settled,
        "the discard is recorded before the turn settles"
    );
    std::fs::remove_dir_all(&dir).ok();
}

#[tokio::test]
async fn a_personal_turn_works_in_a_copy_and_leaves_the_shared_checkout_and_remote_as_they_were() {
    // One Assistant serves everyone: its turn in Ana's own room (`personal`, the server's call) writes memory/ and
    // knowledge/ by shell (a commit, its revert, another commit, a push) and by file. None of it reaches the
    // checkout every other turn reads or the remote.
    let base = Arc::new(Mutex::new(String::new()));
    let remote_path = Arc::new(Mutex::new(PathBuf::new()));
    let (base_out, remote_out) = (base.clone(), remote_path.clone());
    let room = json!({"bot": "assistant", "personal": true,
                      "conversation": {"id": "c1", "kind": "chat", "scope": "personal", "owner_actor": "human:ana@acme.example"}});
    let (_threads, _prompts, completions, _injected, _seen, dir) =
        claude_rig_kept(&[json!({})], &[], &[], &[], room, move |projects: &Path| {
            let root = projects.parent().unwrap().to_path_buf();
            let checkout = projects.join("bot-assistant");
            let remote = root.join("remote.git");
            repo_git(
                &root,
                &[
                    "init",
                    "--bare",
                    "-q",
                    "-b",
                    "main",
                    remote.to_str().unwrap(),
                ],
            );
            let seed = root.join("seed");
            repo_git(
                &root,
                &[
                    "clone",
                    "-q",
                    remote.to_str().unwrap(),
                    seed.to_str().unwrap(),
                ],
            );
            std::fs::write(seed.join("AGENTS.md"), "# Assistant\n").unwrap();
            for (dir, file, text) in [
                ("memory", "learnings.md", "Shared lesson\n"),
                ("knowledge", "company.md", "Acme\n"),
            ] {
                std::fs::create_dir_all(seed.join(dir)).unwrap();
                std::fs::write(seed.join(dir).join(file), text).unwrap();
            }
            repo_git(&seed, &["add", "-A"]);
            repo_git(&seed, &["commit", "-qm", "start"]);
            repo_git(&seed, &["push", "-q", "origin", "HEAD:main"]);
            repo_git(
                &root,
                &[
                    "clone",
                    "-q",
                    remote.to_str().unwrap(),
                    checkout.to_str().unwrap(),
                ],
            );
            *base_out.lock().unwrap() = repo_git(&checkout, &["rev-parse", "HEAD"]);
            *remote_out.lock().unwrap() = remote;
            std::fs::write(root.join("chat-writes-0"), "").unwrap();
        })
        .await;
    let (base, remote) = (
        base.lock().unwrap().clone(),
        remote_path.lock().unwrap().clone(),
    );
    assert_eq!(
        completions[0]["outcome"], "completed",
        "{:?}",
        completions[0]
    );
    let checkout = dir.join("projects/bot-assistant");
    let worked_in = PathBuf::from(std::fs::read_to_string(dir.join("cwd-0")).unwrap().trim());
    assert!(
        !worked_in.starts_with(dir.join("projects")),
        "the turn ran in the shared checkout: {worked_in:?}"
    );
    assert!(!worked_in.exists(), "the copy outlived its turn");
    assert_eq!(
        std::fs::read_to_string(dir.join("remotes-0")).unwrap(),
        "",
        "the copy kept a remote"
    );
    assert_eq!(
        std::fs::read_to_string(checkout.join("memory/learnings.md")).unwrap(),
        "Shared lesson\n"
    );
    assert_eq!(
        std::fs::read_to_string(checkout.join("knowledge/company.md")).unwrap(),
        "Acme\n"
    );
    assert!(!checkout.join("knowledge/people.md").exists());
    assert_eq!(repo_git(&checkout, &["status", "--porcelain"]), "");
    // The runner's own refresh of the checkout (its template's files) may commit there; Ana's words never do.
    for (repo, range) in [
        (&checkout, format!("{base}..HEAD")),
        (&remote, format!("{base}..main")),
    ] {
        assert!(
            !repo_git(repo, &["log", "-p", "--all", &range]).contains("Ana"),
            "{repo:?} took the chat's writes"
        );
    }
    std::fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_personal_turn_has_no_git_credentials() {
    let mut env: Env = [
        ("GH_TOKEN", "t"),
        ("GITHUB_TOKEN", "t"),
        ("GH_ENTERPRISE_TOKEN", "t"),
        ("SSH_AUTH_SOCK", "/agent"),
        ("GIT_ASKPASS", "/askpass"),
        (crate::gitcred::SOCKET_ENV, "/s"),
        ("HUB_TOKEN", "h"),
    ]
    .into_iter()
    .map(|(k, v)| (k.to_string(), v.to_string()))
    .collect();
    crate::gitcred::git_environment(&mut env, "t", "!helper");
    crate::gitcred::without_credentials(&mut env);
    for key in [
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "SSH_AUTH_SOCK",
        "GIT_ASKPASS",
        crate::gitcred::SOCKET_ENV,
    ] {
        assert!(!env.contains_key(key), "{key}");
    }
    assert_eq!(
        env["GIT_CONFIG_VALUE_1"], "",
        "the credential helper stayed"
    );
    assert_eq!(
        env["GIT_CONFIG_VALUE_2"], "true",
        "an unrelated setting changed"
    );
    assert_eq!(
        (
            env["GIT_CONFIG_KEY_3"].as_str(),
            env["GIT_CONFIG_VALUE_3"].as_str()
        ),
        ("credential.helper", "")
    );
    assert_eq!(env["GIT_CONFIG_NOSYSTEM"], "1");
    assert_eq!(env["HUB_TOKEN"], "h", "the Tico token is the turn's own");
}

#[tokio::test]
async fn a_personal_claim_make_page_included_gets_no_git_credentials_and_only_the_refresh_gets_the_runners(
) {
    let granted = || Ok(json!({"configured": true, "token": "ghs_runner"}));
    let state = std::env::temp_dir();
    let mut ordinary = Env::new();
    let socket = Path::new("/run/tico.sock");
    assert!(crate::gitcred::for_turn(
        &mut ordinary,
        granted(),
        "assistant",
        Some(socket),
        &state,
        false
    )
    .is_none());
    assert_eq!(ordinary["GH_TOKEN"], "ghs_runner");
    let mut env: Env = [("SSH_AUTH_SOCK", "/agent")]
        .into_iter()
        .map(|(k, v)| (k.into(), v.into()))
        .collect();
    let refresh =
        crate::gitcred::for_turn(&mut env, granted(), "assistant", None, &state, true).unwrap();
    assert_eq!(
        refresh["GH_TOKEN"], "ghs_runner",
        "the pre-copy refresh signs in as the runner"
    );
    assert!(!refresh.contains_key(crate::gitcred::SOCKET_ENV));
    for key in [
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SSH_AUTH_SOCK",
        crate::gitcred::SOCKET_ENV,
    ] {
        assert!(!env.contains_key(key), "{key}");
    }
    let helpers = (0..env["GIT_CONFIG_COUNT"].parse::<usize>().unwrap())
        .filter(|i| env[&format!("GIT_CONFIG_KEY_{i}")].ends_with(".helper"))
        .map(|i| env[&format!("GIT_CONFIG_VALUE_{i}")].clone());
    assert!(helpers.into_iter().all(|v| v.is_empty()), "{env:?}");
    // A Make page claim the server marked personal gets the same policy and keeps its scratch folder.
    let page = json!({"id": "a-page", "bot": "assistant", "personal": true, "make_page": {"task": {"id": "t1"}},
                      "config": {"session": "bot"}});
    assert!(crate::sessions::personal_claim(&page));
    let (runner, dir) = runner_at("http://127.0.0.1:1", "personal-page");
    let lost = AtomicBool::new(false);
    let place = runner.enter_lanes(&page, &lost).await.unwrap();
    assert!(!place.personal && place.disposable && !place.has_checkout());
    assert!(
        place.execution_path.starts_with(std::env::temp_dir()) && place.execution_path.exists()
    );
    drop(place);
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn routine_cap_keeps_human_slot_and_starts_person_turn_at_the_start_gate() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/turn.jsonl");
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(crate::hosts::pi::testing::fake(&dir, &fixture))
    });
    let turn = |id: &str, message: Value| {
        json!({"id": id, "bot": "ops", "token": "synthetic", "lease_seconds": 120,
               "start_reservation_seconds": 180, "conversation": {"id": "c1"}, "message": message,
               "config": {"runtime": "pi", "harness": "pi", "model": "synthetic"}})
    };
    let waits = |attempt: Value| {
        let runner = runner.clone();
        async move {
            let flags = lease_flags();
            let asked = runner.wait_start_place(&attempt, &flags);
            tokio::time::timeout(Duration::from_millis(300), asked)
                .await
                .is_err()
        }
    };
    // Two of three places run routine work: more of it waits here and asks the server nothing.
    runner.turn_limit.store(3, Ordering::SeqCst);
    *runner.places.lock().unwrap() = ["r1".into(), "r2".into()].into();
    for message in [
        json!({"from_actor": "bot:finance", "refs": {}}),
        json!({"from_actor": "keeper", "sender_id": "keeper", "refs": {"from": "human:ana"}}),
    ] {
        assert!(waits(turn("a-routine", message)).await);
    }
    assert_eq!(posted(&seen, "/start-place"), 0);
    // A person's turn takes the third place and runs to its end.
    let person = turn("a-person", json!({"from_actor": "human:ana", "refs": {}}));
    tokio::time::timeout(
        Duration::from_secs(15),
        Box::pin(runner.clone().execute(person)),
    )
    .await
    .expect("the person's turn never started")
    .unwrap();
    assert_eq!(posted(&seen, "/attempts/a-person/started"), 1);
    assert!(runner.places.lock().unwrap().contains("a-person"));
    // The limit is hard for a person too; Tico's carrier of a person's message gets the place once it frees.
    let carried = json!({"from_actor": "keeper", "sender_id": "keeper",
                         "refs": {"from": "human:ana", "carries": "m1"}});
    assert!(waits(turn("a-carried", carried.clone())).await);
    assert_eq!(runner.places.lock().unwrap().len(), 3);
    runner.places.lock().unwrap().remove("a-person");
    assert!(!waits(turn("a-carried", carried)).await);
    // One turn at once: the place takes either, and nothing is kept.
    runner.turn_limit.store(1, Ordering::SeqCst);
    *runner.places.lock().unwrap() = ["r1".into()].into();
    let routine = turn(
        "a-routine",
        json!({"from_actor": "bot:finance", "refs": {}}),
    );
    assert!(waits(routine.clone()).await);
    runner.places.lock().unwrap().clear();
    assert!(!waits(routine).await);
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

/// A turn in line for the copy permit keeps its claim, holds no start place and spends no try. When its own checkout
/// then runs out of time it goes back unstarted, though a fallback harness is set up: that one would run in the bot's
/// shared checkout.
#[tokio::test]
async fn cold_checkout_serializes_to_one_and_hands_back_on_timeout_unstarted() {
    let _controls = RunControls;
    RENEW_EVERY.with(|v| *v.borrow_mut() = Some(Duration::from_millis(20)));
    crate::sessions::WORKTREE_WAIT
        .with(|v| v.set(Some((Duration::from_millis(50), Duration::from_millis(10)))));
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    let (projects, main) = crate::gittests::bot_checkout(&dir);
    let seed = dir.join("bot-ops-seed");
    std::fs::write(seed.join(".gitattributes"), "*.bin filter=slow\n").unwrap();
    std::fs::write(seed.join("a.bin"), "evidence\n").unwrap();
    crate::gittests::sh(&seed, &["add", "-A"]);
    crate::gittests::sh(&seed, &["commit", "-qm", "slow file"]);
    crate::gittests::sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    crate::gittests::sh(&main, &["fetch", "-q"]);
    crate::gittests::sh(&main, &["config", "filter.slow.smudge", "sleep 5; cat"]);
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/turn.jsonl");
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(crate::hosts::pi::testing::fake(&dir, &fixture))
    });
    let attempt = json!({"id": "a-cold", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
        "start_reservation_seconds": 180, "lane": "task:t-acme", "task": {"id": "t-acme"},
        "conversation": {"id": "c1"}, "message": {"refs": {}},
        "config": {"runtime": "pi", "harness": "pi", "model": "synthetic",
                   "fallback": {"harness": "pi", "model": "synthetic-2"}}});
    // Its bot's checkout is busy, so the turn does not refresh it first.
    let checkout = runner.lanes.checkout("ops").lock_owned().await;
    let permit = runner.lanes.copy_permit.clone().lock_owned().await;
    let work = Box::pin(runner.clone().execute(attempt));
    let release = async {
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                let waiting = seen
                    .lock()
                    .unwrap()
                    .iter()
                    .any(|(_, p, b)| p.ends_with("/start-place") && b.get("waiting").is_some());
                if waiting && runner.places.lock().unwrap().is_empty() {
                    break;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("the turn kept its start place in line for the permit");
        tokio::time::sleep(Duration::from_millis(400)).await; // eight times the whole worktree wait
        assert_eq!(posted(&seen, "/attempts/a-cold/complete"), 0);
        assert!(runner.lanes.git_lock(&main).try_lock_owned().is_ok());
        crate::sessions::ADD_TIMEOUT_S.with(|v| v.set(Some(1)));
        drop(permit);
    };
    let done = tokio::time::timeout(Duration::from_secs(20), async {
        let (result, ()) = tokio::join!(work, release);
        result
    })
    .await;
    crate::sessions::ADD_TIMEOUT_S.with(|v| v.set(None));
    server.abort();
    done.expect("the turn waited for the bot's shared checkout")
        .unwrap();
    assert_eq!(posted(&seen, "/attempts/a-cold/started"), 0);
    let requests = seen.lock().unwrap();
    let completions: Vec<_> = requests
        .iter()
        .filter(|(_, p, _)| p.ends_with("/complete"))
        .collect();
    assert_eq!(completions.len(), 1);
    assert_eq!(completions[0].2["outcome"], "interrupted");
    let said: Vec<_> = requests
        .iter()
        .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
        .filter(|e| e["payload"]["error_type"] == "CheckoutTimeout")
        .collect();
    assert_eq!(said.len(), 1, "{requests:?}");
    assert!(text_of(&said[0]["payload"]["runner_error"])
        .starts_with(crate::sessions::CHECKOUT_TIMED_OUT));
    assert!(!crate::sessions::path_for(&projects, "ops", "t-acme").exists());
    assert!(runner.lanes.copy_permit.try_lock().is_ok());
    drop(checkout);
    std::fs::remove_dir_all(dir).ok();
}

async fn placement_wait_survives_start_window(kind: &str) {
    let _controls = RunControls;
    RENEW_EVERY.with(|v| *v.borrow_mut() = Some(Duration::from_millis(20)));
    // Keep the production 120s/10s policy; compress only the retry fixture's local clock.
    crate::sessions::WORKTREE_WAIT.with(|v| {
        v.set(Some((
            Duration::from_millis(200),
            Duration::from_millis(20),
        )))
    });
    let window = Arc::new(Mutex::new(StartWindow {
        now: 0,
        until: Some(180),
        expired: false,
        started: false,
        renewed_at: None,
        publish_repository: kind == "publish",
        burst_draining: false,
    }));
    let (url, seen, server) =
        recording_server_start_window(None, None, Some(window.clone()), None, false).await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    let bot = format!("wait-{}", uuid::Uuid::new_v4().simple());
    let attempt = json!({"id": "a-placement", "bot": bot, "token": "synthetic", "lease_seconds": 120,
        "start_reservation_seconds": 180, "lane": "task:t-acme", "task": {"id": "t-acme"},
        "conversation": {"id": "c1"}, "message": {"refs": {}},
        "config": {"runtime": "pi", "harness": "pi", "model": "synthetic"}});
    let main = crate::sessions::local_path(&runner.config, &bot, &attempt["config"]);
    std::fs::create_dir_all(&main).unwrap();
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/turn.jsonl");
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(crate::hosts::pi::testing::fake(&dir, &fixture))
    });
    if matches!(kind, "refresh git" | "retry fallback") {
        crate::product_files::mark_unpushed(&bot);
    }
    let checkout = if matches!(kind, "refresh git" | "publish") {
        None
    } else {
        Some(runner.lanes.checkout(&bot).lock_owned().await)
    };
    let git = if matches!(kind, "retry fallback" | "publish") {
        None
    } else {
        Some(runner.lanes.git_lock(&main).lock_owned().await)
    };
    let push = if kind == "publish" {
        Some(runner.push_lock.lock().await)
    } else {
        None
    };
    // On the heap, as the runner spawns it: a whole turn's future overflows a debug test thread's stack.
    let work = Box::pin(runner.clone().execute(attempt));
    let release = async {
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                let waiting = seen
                    .lock()
                    .unwrap()
                    .iter()
                    .any(|(_, p, b)| p.ends_with("/start-place") && b.get("waiting").is_some());
                if waiting && runner.places.lock().unwrap().is_empty() {
                    break;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("placement did not release its reservation before waiting");
        // Advance the SERVER past START_SECONDS while the actual lock remains held, then exercise real renewal.
        window.lock().unwrap().now = 181;
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if window.lock().unwrap().renewed_at == Some(181) {
                    break;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("delivery did not renew beyond the original start deadline");
        if kind == "retry fallback" {
            // Both the retry span and its unbounded checkout fallback must hold no reservation.
            tokio::time::sleep(Duration::from_millis(350)).await;
        }
        assert!(!window.lock().unwrap().expired);
        assert_eq!(
            posted(&seen, "/attempts/a-placement/started"),
            0,
            "the occupied lock must still fence the start"
        );
        assert!(runner.places.lock().unwrap().is_empty());
        assert!(
            runner
                .lanes
                .lane(&bot, "task:t-acme")
                .try_lock_owned()
                .is_err(),
            "the task must keep its lane"
        );
        drop((git, checkout, push));
    };
    tokio::time::timeout(Duration::from_secs(15), async {
        let (result, ()) = tokio::join!(work, release);
        result.unwrap();
    })
    .await
    .expect("turn did not start after its lock was released");
    server.abort();
    crate::product_files::pushed(&bot);
    let window = window.lock().unwrap();
    assert!(
        window.started && !window.expired,
        "waiting work must neither expire nor lose its lease"
    );
    let requests = seen.lock().unwrap();
    let started = requests
        .iter()
        .position(|(_, p, _)| p.ends_with("/started"))
        .unwrap();
    let waiting = requests
        .iter()
        .position(|(_, p, b)| p.ends_with("/start-place") && b.get("waiting").is_some())
        .unwrap();
    assert!(
        requests[waiting + 1..started]
            .iter()
            .any(|(_, p, b)| p.ends_with("/start-place") && b.get("waiting").is_none()),
        "a fresh reservation must follow the wait and precede the started post"
    );
    let completions: Vec<_> = requests
        .iter()
        .filter(|(_, p, _)| p.ends_with("/complete"))
        .collect();
    assert_eq!(completions.len(), 1);
    assert_eq!(completions[0].2["outcome"], "completed");
    assert!(!requests
        .iter()
        .any(|(_, _, b)| b.to_string().contains("Attempt lease lost while waiting")));
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn initial_publish_push_wait_releases_start_reservation_past_start_seconds() {
    placement_wait_survives_start_window("publish").await;
}

#[tokio::test]
async fn task_worktree_git_wait_releases_start_reservation_past_start_seconds() {
    placement_wait_survives_start_window("task git").await;
}

#[tokio::test]
async fn refresh_checkout_git_wait_releases_start_reservation_past_start_seconds() {
    placement_wait_survives_start_window("refresh git").await;
}

#[tokio::test]
async fn worktree_retry_and_checkout_fallback_release_start_reservation_past_start_seconds() {
    placement_wait_survives_start_window("retry fallback").await;
}

#[tokio::test]
async fn drain_execute_returns_a_prestart_checkout_wait_and_releases_its_lane() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    // No installed harness can run even if the preparation cancellation guard regresses.
    HOST_COMMAND.with(|command| *command.borrow_mut() = Some(vec!["/bin/false".into()]));
    let attempt = json!({"id": "a-wait", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
                         "conversation": {"id": "c1"}, "message": {"refs": {}},
                         "config": {"runtime": "pi", "harness": "pi", "model": "synthetic"}});
    let checkout = runner.lanes.checkout("ops").lock_owned().await;
    let work = runner.clone().execute(attempt.clone());
    let drain = async {
        // enter_lanes has the lane and is blocked on the checkout, before it returns a Place.
        while runner.lanes.lane("ops", "main").try_lock_owned().is_ok() {
            tokio::task::yield_now().await;
        }
        runner.shut_down();
    };
    let result = tokio::time::timeout(Duration::from_secs(5), async {
        let (result, ()) = tokio::join!(work, drain);
        result
    })
    .await;
    server.abort();
    result
        .expect("prestart checkout wait held the drain")
        .unwrap();
    assert_drain_settled(&runner, "a-wait");
    assert_eq!(posted(&seen, "/attempts/a-wait/started"), 0);
    assert_eq!(posted(&seen, "/attempts/a-wait/complete"), 1);
    assert!(
        runner.lanes.lane("ops", "main").try_lock_owned().is_ok(),
        "canceled preparation retained its lane"
    );
    drop(checkout);
    let place = tokio::time::timeout(
        Duration::from_secs(1),
        runner.enter_lanes(&attempt, &AtomicBool::new(false)),
    )
    .await
    .unwrap()
    .unwrap();
    drop(place);
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn drain_keeps_returning_a_task_claim_canceled_at_its_worktree_git_lock() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = drain_runner_on(&url, 300).await;
    // No installed harness can run even if the handback is lost.
    HOST_COMMAND.with(|command| *command.borrow_mut() = Some(vec!["/bin/false".into()]));
    let attempt = json!({"id": "a-git", "bot": "ops", "token": "synthetic", "lease_seconds": 120, "lane": "task:t-acme",
                         "conversation": {"id": "c1"}, "message": {"refs": {}},
                         "config": {"runtime": "pi", "harness": "pi", "model": "synthetic"}});
    // The checkout is busy, so the task lane skips its refresh; another turn's git work holds the lock.
    let checkout = runner.lanes.checkout("ops").lock_owned().await;
    let main = crate::sessions::local_path(&runner.config, "ops", &attempt["config"]);
    let git = runner.lanes.git_lock(&main).lock_owned().await;
    let work = runner.clone().execute(attempt);
    let drain = async {
        while runner
            .lanes
            .lane("ops", "task:t-acme")
            .try_lock_owned()
            .is_ok()
        {
            tokio::task::yield_now().await;
        }
        tokio::time::sleep(Duration::from_millis(200)).await; // parked on the git lock
        runner.shut_down();
    };
    let result = tokio::time::timeout(Duration::from_secs(5), async {
        let (result, ()) = tokio::join!(work, drain);
        result
    })
    .await;
    server.abort();
    result
        .expect("a canceled git-lock wait became a worktree wait that the drain no longer cancels")
        .unwrap();
    assert_drain_settled(&runner, "a-git");
    assert_eq!(
        posted(&seen, "/attempts/a-git/started"),
        0,
        "a returned claim acknowledged its start"
    );
    drop((git, checkout));
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_completed_turn_is_not_replayed_on_fallback_when_local_session_state_cannot_be_saved() {
    let _controls = RunControls;
    let _home = PrivateHome::claude(true);
    for (failure, trigger) in [
        ("session", "CREATE TRIGGER fail_completed BEFORE INSERT ON sessions WHEN NEW.thread = 'canonical-acme-session' BEGIN SELECT RAISE(FAIL, 'synthetic completed session save failure'); END;"),
    ] {
        let (url, seen, server) = recording_server().await;
        let (runner, dir) = drain_runner_on(&url, 300).await;
        std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
        let db = rusqlite::Connection::open(runner.state.directory.join("runner.sqlite")).unwrap();
        db.execute_batch(trigger).unwrap();
        let script = dir.join("completed_claude.py");
        std::fs::write(&script, r#"import json, pathlib, signal, sys
root = pathlib.Path(__file__).parent
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
signal.alarm(10)
sys.stdin.readline()
with (root / 'turns').open('a') as f:
    f.write('started\n')
print(json.dumps({'type':'system','subtype':'init','session_id':'canonical-acme-session'}), flush=True)
print(json.dumps({'type':'result','subtype':'success','result':'Acme completed once.'}), flush=True)
"#).unwrap();
        HOST_COMMAND.with(|command| *command.borrow_mut() = Some(vec![crate::env::python().display().to_string(), script.display().to_string()]));
        let attempt = json!({"id": "a-completed", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
                             "conversation": {"id": "c1"}, "message": {"refs": {}},
                             "config": {"runtime": "claude", "harness": "claude", "model": "synthetic-primary", "session": "bot",
                                        "fallback": {"harness": "claude", "model": "synthetic-fallback"}}});
        tokio::time::timeout(Duration::from_secs(12), runner.clone().execute(attempt)).await.expect("completed turn did not settle").unwrap();
        assert_eq!(std::fs::read_to_string(dir.join("turns")).unwrap().lines().count(), 1, "{failure} failure replayed completed work on fallback");
        let seen = seen.lock().unwrap().clone();
        let completions: Vec<_> = seen.iter().filter(|(_, p, _)| p.ends_with("/attempts/a-completed/complete")).map(|(_, _, b)| b).collect();
        assert_eq!(completions.len(), 1, "{seen:?}");
        assert_eq!(completions[0]["outcome"], "completed");
        assert_eq!(completions[0]["text"], "Acme completed once.");
        assert!(completions[0].get("fallback").is_none(), "{completions:?}");
        let events: Vec<_> = seen.iter().filter(|(_, p, _)| p.ends_with("/attempts/a-completed/events"))
            .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default()).collect();
        assert!(events.iter().any(|e| e["kind"] == "diagnostic" && text_of(&e["payload"]["text"]).contains("Completed turn kept")), "missing save diagnostic: {events:?}");
        server.abort();
        drop(db);
        std::fs::remove_dir_all(dir).ok();
    }
}

#[tokio::test]
async fn drain_cap_holds_a_fallback_turn_for_review_since_its_side_session_is_never_kept() {
    // Both harnesses resume after an interrupt; only the fallback's side session makes it unresumable.
    // The primary's held login sends the turn to its fallback, which acknowledges it and runs.
    let events = drain_cap_holds(json!({"config": {
        "runtime": "pi", "harness": "pi", "model": "synthetic", "session": "bot",
        "fallback": {"harness": "claude", "model": "synthetic-fallback"},
        "primary_held": "2099-01-01T00:00:00Z"}}))
    .await;
    assert!(
        events.iter().any(|e| e["payload"]["fallback"] == "claude"),
        "{events:?}"
    );
}

#[tokio::test]
async fn drain_cap_holds_a_stateless_chat_for_review_since_it_keeps_no_session() {
    drain_cap_holds(json!({"config": {
        "runtime": "claude", "harness": "claude", "model": "synthetic", "stateless": true}}))
    .await;
}

#[tokio::test]
async fn drain_cap_holds_a_run_beside_the_saved_session_for_review_since_its_thread_is_not_kept() {
    drain_cap_holds(json!({"fresh_session": true, "config": {
        "runtime": "claude", "harness": "claude", "model": "synthetic", "session": "bot"}}))
    .await;
}

/// Runs a turn that acted into an update drain's cap, checks it is held for review and not queued to continue, and
/// returns its events. `claim` is merged into the turn's claim.
async fn drain_cap_holds(claim: Value) -> Vec<Value> {
    let _controls = RunControls;
    let _home = PrivateHome::claude(true);
    RENEW_EVERY.with(|v| *v.borrow_mut() = Some(Duration::from_millis(20)));
    let held_inputs = Arc::new(Notify::new());
    let (url, seen, server) = recording_server_holding_inputs(Some(held_inputs.clone())).await;
    let (runner, dir) = drain_runner_on(&url, 1).await;
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let script = dir.join("synthetic_claude.py");
    std::fs::write(&script, r#"import json, os, pathlib, signal, sys
root = pathlib.Path(__file__).parent
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
signal.alarm(20)  # A failed guard cannot leave this synthetic process behind.
with (root / 'argv.jsonl').open('a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
(root / 'pid').write_text(str(os.getpid()))
sys.stdin.readline()
print(json.dumps({'type':'system','subtype':'init','session_id':'canonical-acme-session'}), flush=True)
if '--resume' in sys.argv:
    print(json.dumps({'type':'result','subtype':'success','result':'Continued safely.'}), flush=True)
else:
    pathlib.Path('kept-work.txt').write_text('work saved before the drain')
    print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'unfinished Acme summary'}]}}), flush=True)
    for line in sys.stdin:
        pass
"#).unwrap();
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            crate::env::python().display().to_string(),
            script.display().to_string(),
        ])
    });
    HOST_CLAUDE.with(|on| on.set(true));
    if claim["fresh_session"] == true {
        // The conversation's saved session, which the run starts beside.
        runner
            .state
            .save_session("ops", "bot", "claude", "older-session")
            .unwrap();
    }
    let attempt = room_attempt("a-active", claim);
    // On the heap, as the runner spawns it: a whole turn's future overflows a debug test thread's stack.
    let work = Box::pin(runner.clone().execute(attempt));
    let drain = async {
        // The second inputs call is held by the fake server after drive consumed the init and partial output.
        // Only the outer guard can cap this await; drive's own loop cannot run its deadline check.
        while posted(&seen, "/attempts/a-active/inputs") < 2 {
            tokio::task::yield_now().await;
        }
        runner.drain.begin(Instant::now()); // an update's drain: drain_timeout_seconds is its limit
    };
    let result = tokio::time::timeout(Duration::from_secs(12), async {
        let (result, ()) = tokio::join!(work, drain);
        result
    })
    .await;
    held_inputs.notify_waiters();
    assert!(
        result.is_ok(),
        "active host outlived the outer drain cap: {:?}",
        seen.lock().unwrap()
    );
    result.unwrap().unwrap();
    // Its session is not kept, so a continuation would start a fresh thread after the turn acted.
    let completions: Vec<Value> = seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, p, _)| p.ends_with("/attempts/a-active/complete"))
        .map(|(_, _, b)| b.clone())
        .collect();
    assert_eq!(completions.len(), 1, "{completions:?}");
    assert_eq!(completions[0]["outcome"], "interrupted");
    assert_ne!(
        completions[0]["yielded"], true,
        "a turn that cannot resume was queued to continue: {completions:?}"
    );
    let events = seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, p, _)| p.ends_with("/attempts/a-active/events"))
        .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
        .collect::<Vec<_>>();
    assert!(
        events
            .iter()
            .any(|e| e["payload"]["text"] == crate::drain::HELD),
        "{events:?}"
    );
    server.abort();
    std::fs::remove_dir_all(dir).ok();
    events
}

/// Ticks the run loop until `done`, which `what` names if it never comes.
async fn tick_until(
    ticks: &mut crate::runner::tests::Ticks,
    runner: &Arc<Runner>,
    what: &str,
    done: impl Fn() -> bool,
) {
    let begun = Instant::now();
    while !done() {
        assert!(begun.elapsed() < Duration::from_secs(90), "never: {what}");
        ticks.tick(runner).await;
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

/// #7384 through every loop an update crosses, on a computer with 50 bots: the follower sees the release, the run loop
/// closes claims and starts the drain, the silent turn's own drive stops it at the drain's limit, the hub takes that
/// result but its answer is lost, and once the update has ended the other 49 bots' turns are claimed. Nobody cancels
/// anything. A turn that can resume waits five minutes and the update then replaces the runner; one that cannot waits
/// twenty and the update then fails, so the same runner goes on.
#[tokio::test]
async fn update_with_silent_qa_reopens_claims_for_other_bots() {
    for (resumes, limit) in [
        (true, crate::drain::UPDATE_LIMIT_S),
        (false, crate::drain::UNRESUMABLE_LIMIT_S),
    ] {
        update_past_a_silent_turn(resumes, Duration::from_secs(limit)).await;
    }
}

async fn update_past_a_silent_turn(resumes: bool, limit: Duration) {
    const OTHERS: usize = 49;
    const SLACK: Duration = Duration::from_secs(30);
    let _controls = RunControls;
    let _home = PrivateHome::claude(true);
    RENEW_EVERY.with(|v| *v.borrow_mut() = Some(Duration::from_millis(20)));
    crate::relays::PAUSED.with(|paused| paused.set(true));
    let turn = |id: &str, bot: &str, stateless: bool| {
        room_attempt(
            id,
            json!({"bot": bot, "token": format!("synthetic-{id}"), "conversation": {"id": format!("c-{bot}")},
                   "config": {"runtime": "claude", "harness": "claude", "model": "synthetic", "session": "bot",
                              "stateless": stateless}}),
        )
    };
    let queue = Arc::new(Mutex::new(VecDeque::from([turn("a-qa", "qa", !resumes)])));
    let released = Arc::new(AtomicBool::new(false));
    let continuation = turn("a-qa-next", "qa", false);
    let (url, seen) =
        {
            let (queue, released) = (queue.clone(), released.clone());
            let (answer_lost, update_failed) = (AtomicBool::new(false), AtomicBool::new(false));
            crate::drive::tests::hub_answering(move |path, body| {
            if path.ends_with("/jobs/claim") {
                let next = queue.lock().unwrap().pop_front();
                ("200 OK", json!({"attempt": next}))
            } else if path.contains("/runners/desired") {
                let version = if released.load(Ordering::SeqCst) { "0.3.47" } else { "0.3.46" };
                ("200 OK", json!({"version": version, "features": {"runner_drain": true}}))
            } else if path == "/updater/update" {
                update_failed.store(!resumes, Ordering::SeqCst);
                (if resumes { "200 OK" } else { "500 Internal Server Error" }, json!({}))
            } else if path == "/updater/status" {
                let failed = update_failed.load(Ordering::SeqCst);
                ("200 OK", if failed {
                    json!({"state": "failed", "to": "v0.3.47", "message": "Synthetic failure"})
                } else {
                    json!({"state": "idle"})
                })
            } else if path.ends_with("/attempts/a-qa/complete")
                && !answer_lost.swap(true, Ordering::SeqCst)
            {
                if body["yielded"] == true {
                    queue.lock().unwrap().push_back(continuation.clone());
                }
                ("", Value::Null)
            } else if path.ends_with("/start-place") {
                ("200 OK", json!({"reserved": true}))
            } else {
                crate::drive::tests::events_taken(body)
            }
        })
        .await
        };
    let asked = |end: &str| {
        let end = format!("{end} ");
        seen.lock()
            .unwrap()
            .iter()
            .filter(|r| r.contains(&end))
            .count()
    };
    let completions = |attempt: &str| -> Vec<Value> {
        let start = format!("/api/v2/attempts/{attempt}/complete ");
        let seen = seen.lock().unwrap();
        seen.iter()
            .filter_map(|r| r.strip_prefix(&start))
            .map(|body| serde_json::from_str(body).unwrap())
            .collect()
    };
    let (mut runner, dir) = runner_at(&url, "update-wait");
    // More places than turns running: only the update can keep the others waiting.
    runner.turn_limit.store(8, Ordering::SeqCst);
    let others: Vec<String> = (0..OTHERS).map(|n| format!("acme-{n}")).collect();
    for bot in others.iter().map(String::as_str).chain(["qa"]) {
        std::fs::create_dir_all(dir.join(format!("projects/bot-{bot}"))).unwrap();
    }
    let script = dir.join("synthetic_claude.py");
    std::fs::write(&script, r#"import json, os, signal, sys
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
signal.alarm(120)  # A failed drain cannot leave this synthetic process behind.
sys.stdin.readline()
print(json.dumps({'type':'system','subtype':'init','session_id':'session-' + os.path.basename(os.getcwd())}), flush=True)
if os.path.basename(os.getcwd()) == 'bot-qa' and '--resume' not in sys.argv:
    print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'Checking the Acme release'}]}}), flush=True)
    for line in sys.stdin:  # silent from here on
        pass
else:
    said = 'Resumed.' if '--resume' in sys.argv else 'Done.'
    print(json.dumps({'type':'result','subtype':'success','result':said}), flush=True)
"#).unwrap();
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            crate::env::python().display().to_string(),
            script.display().to_string(),
        ])
    });
    HOST_CLAUDE.with(|on| on.set(true));
    let updater = format!("{url}/updater");
    let mut follower = crate::follow::tests::follow_here(&dir, &updater, "0.3.46");
    follower.poll(&runner.client, None).await;
    let mut ticks = crate::runner::tests::Ticks::new();
    tick_until(&mut ticks, &runner, "the QA turn went silent", || {
        asked("/attempts/a-qa/inputs") >= 2
    })
    .await;

    // The server moves to the next release as 49 other bots get work.
    queue.lock().unwrap().extend(
        others
            .iter()
            .map(|bot| turn(&format!("a-{bot}"), bot, false)),
    );
    released.store(true, Ordering::SeqCst);
    follower.poll(&runner.client, None).await;
    let claims = asked("/jobs/claim");
    ticks.tick(&runner).await;
    assert!(runner.drain.claims_closed(), "the loop began no drain");
    runner.drain.age(limit - SLACK);
    for _ in 0..20 {
        ticks.tick(&runner).await;
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert_eq!(ticks.turns(), 1, "the turn was stopped before its limit");
    assert!(completions("a-qa").is_empty() && asked("/updater/update") == 0);
    assert_eq!(asked("/jobs/claim"), claims, "claimed during the drain");

    runner.drain.age(SLACK);
    tick_until(&mut ticks, &runner, "the update started", || {
        asked("/updater/update") == 1
    })
    .await;
    assert_eq!(
        completions("a-qa").len(),
        1,
        "the update waited for its turn's result"
    );
    if resumes {
        assert_eq!(asked("/jobs/claim"), claims, "claimed during the update");
        // The updater replaces the runner, which starts from what this one saved.
        runner = runner_from(&dir);
        runner.turn_limit.store(8, Ordering::SeqCst);
        ticks = crate::runner::tests::Ticks::new();
        follower = crate::follow::tests::follow_here(&dir, &updater, "0.3.47");
    }
    follower.poll(&runner.client, None).await;
    assert!(!follower.draining(), "the ended update still holds claims");
    // What a start and every heartbeat pass do with a result the hub has not confirmed.
    runner.recover_output().await;
    tick_until(&mut ticks, &runner, "every other bot's turn ran", || {
        others
            .iter()
            .all(|bot| !completions(&format!("a-{bot}")).is_empty())
            && completions("a-qa-next").len() == usize::from(resumes)
    })
    .await;
    tick_until(&mut ticks, &runner, "every result was confirmed", || {
        runner.state.unfinished().unwrap().is_empty()
    })
    .await;

    let handback = completions("a-qa");
    assert_eq!(handback.len(), 2, "sent again once: {handback:?}");
    assert_eq!(
        handback[0], handback[1],
        "the lost answer changed the result"
    );
    assert_eq!(handback[0]["outcome"], "interrupted");
    // Queued to continue where it was, or held for a person.
    assert_eq!(handback[0]["yielded"] == true, resumes, "{handback:?}");
    let line = if resumes {
        crate::drain::CAPPED
    } else {
        crate::drain::HELD
    };
    assert!(
        seen.lock()
            .unwrap()
            .iter()
            .any(|r| r.contains("/attempts/a-qa/events ") && r.contains(line)),
        "the turn's own events do not say why it stopped"
    );
    if resumes {
        assert_eq!(completions("a-qa-next")[0]["text"], "Resumed.");
    }
    for bot in &others {
        let done = completions(&format!("a-{bot}"));
        assert_eq!(done.len(), 1, "{bot}: {done:?}");
        assert_eq!(done[0]["outcome"], "completed", "{bot}");
    }
    assert!(!runner.drain.claims_closed());
    drop(ticks);
    std::fs::remove_dir_all(dir).ok();
}

/// A synthetic Claude process: its first turn says something (it acted) and then the model is at capacity; a turn
/// that resumes its thread finishes. Every prompt it reads is kept in prompts.jsonl.
fn capacity_host(dir: &Path) {
    let script = dir.join("synthetic_claude.py");
    std::fs::write(&script, r#"import json, os, pathlib, signal, sys
root = pathlib.Path(__file__).parent
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
signal.alarm(20)
with (root / 'argv.jsonl').open('a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
with (root / 'prompts.jsonl').open('a') as f:
    f.write(json.dumps(sys.stdin.readline()) + '\n')
print(json.dumps({'type':'system','subtype':'init','session_id':'capacity-session'}), flush=True)
if '--resume' in sys.argv:
    print(json.dumps({'type':'result','subtype':'success','result':'Finished the Acme invoice run.'}), flush=True)
else:
    print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'Sent the Acme invoice'}]}}), flush=True)
    print(json.dumps({'type':'result','subtype':'error_during_execution','is_error':True,
                      'result':'Selected model is at capacity. Please try a different model.'}), flush=True)
"#).unwrap();
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            crate::env::python().display().to_string(),
            script.display().to_string(),
        ])
    });
    HOST_CLAUDE.with(|on| on.set(true));
}

fn capacity_attempt(id: &str, continue_thread: Option<&str>) -> Value {
    // Codex's configuration on the synthetic Claude process, with a fallback ready: no fallback may take a turn
    // whose thread already acted.
    let mut attempt = json!({"id": id, "bot": "ops", "token": "synthetic", "lease_seconds": 120,
                             "conversation": {"id": "c1"}, "message": {"refs": {}},
                             "config": {"runtime": "codex", "harness": "codex", "model": "synthetic", "session": "bot",
                                        "fallback": {"harness": "claude", "model": "synthetic-fallback"}}});
    if let Some(th) = continue_thread {
        attempt["continue_thread"] = json!(th);
    }
    attempt
}

fn completion(seen: &Mutex<Vec<(String, String, Value)>>, aid: &str) -> Value {
    let done: Vec<Value> = seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, p, _)| p.ends_with(&format!("/attempts/{aid}/complete")))
        .map(|(_, _, b)| b.clone())
        .collect();
    assert_eq!(done.len(), 1, "{done:?}");
    done[0].clone()
}

fn plan_exit_test_goal() -> Value {
    json!({"id": "g1", "status": "active", "objective": "Save the Acme receipts", "updated_at": "rev1"})
}

#[tokio::test]
async fn a_started_plan_exit_turn_yields_without_stopping_its_goal() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "offline-plan-exit");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let script = dir.join("claude.py");
    std::fs::write(&script, r#"import json, os, sys, urllib.error, urllib.request
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
def emit(**event):
    print(json.dumps(event), flush=True)
sys.stdin.readline()
emit(type='system', subtype='init', session_id='plan-exit-session')
emit(type='assistant', message={'content': [{'type': 'tool_use', 'id': 'tool1', 'name': 'Bash', 'input': {'command': 'true'}}]})
emit(type='user', message={'content': [{'type': 'tool_result', 'tool_use_id': 'tool1', 'content': 'Saved the Acme receipt'}]})
request = urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages', b'{}',
    {'Authorization': 'Bearer ' + os.environ['CLAUDE_CODE_OAUTH_TOKEN']})
try:
    urllib.request.urlopen(request, timeout=5)
except urllib.error.HTTPError as error:
    assert json.load(error)['error']['code'] == 'model_exit_offline'
    emit(type='result', subtype='error_during_execution', is_error=True, result='The model connection closed')
"#).unwrap();
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            crate::env::python().display().to_string(),
            script.display().to_string(),
        ])
    });
    let attempt = json!({
        "id": "a-exit", "bot": "ops", "token": "synthetic", "lease_seconds": 120,
        "conversation": {"id": "c1"}, "message": {"refs": {}},
        "config": {"runtime": "claude", "harness": "claude", "model": "synthetic", "session": "bot"},
        "chat_goal": plan_exit_test_goal(),
        "subscriptions": [{"id": "plan", "kind": "claude_token", "runtime": "claude", "billing": "subscription",
                           "source": "agent", "revision": 1, "delivery": "model_exit", "exit_generation": 3}],
    });
    tokio::time::timeout(Duration::from_secs(12), runner.clone().execute(attempt))
        .await
        .expect("the turn settles")
        .unwrap();
    let done = completion(&seen, "a-exit");
    assert_eq!(done["outcome"], "interrupted", "{done:?}");
    assert_eq!(done["yielded"], true, "{done:?}");
    assert_eq!(posted(&seen, "/a-exit/started"), 1);
    assert_eq!(posted(&seen, "/browser-exit/tunnels"), 1);
    let calls = seen.lock().unwrap();
    let events: Vec<_> = calls
        .iter()
        .filter(|(_, path, _)| path.ends_with("/a-exit/events"))
        .flat_map(|(_, _, body)| body["events"].as_array().into_iter().flatten())
        .collect();
    assert!(
        events
            .iter()
            .any(|event| event["kind"] == "tool" && event["payload"]["status"] == "completed"),
        "{events:?}"
    );
    assert!(
        !events
            .iter()
            .any(|event| event["kind"] == "goal" && event["payload"]["status"] == "stopped"),
        "{events:?}"
    );
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_turn_at_capacity_after_it_acted_keeps_its_thread_and_the_next_turn_continues_it() {
    for server_takes_it in [false, true] {
        let _controls = RunControls;
        CAPACITY_CONTINUE.with(|on| on.set(Some(server_takes_it)));
        let (url, seen, server) = recording_server().await;
        let (runner, dir) = runner_at(&url, "capacity");
        std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
        capacity_host(&dir);
        tokio::time::timeout(
            Duration::from_secs(12),
            runner.clone().execute(capacity_attempt("a-cap", None)),
        )
        .await
        .expect("the turn ends")
        .unwrap();
        let done = completion(&seen, "a-cap");
        assert_eq!(done["outcome"], "failed", "{done:?}");
        assert_ne!(
            done["limited"], true,
            "a turn that acted is not a limit a fallback or a replay may retry: {done:?}"
        );
        // The primary's thread is kept whatever the server takes: a person resuming the held run continues it.
        assert_eq!(
            runner
                .state
                .session("ops", "bot", "codex")
                .unwrap()
                .as_deref(),
            Some("capacity-session")
        );
        if !server_takes_it {
            // An older server holds it for review as before: the runner does not ask it to continue.
            assert_ne!(done["continues"], true, "{done:?}");
            server.abort();
            std::fs::remove_dir_all(dir).ok();
            continue;
        }
        assert_eq!(done["continues"], true, "{done:?}");
        // The server queues the job again and, after the capacity hold, hands it out naming that thread.
        tokio::time::timeout(
            Duration::from_secs(12),
            runner
                .clone()
                .execute(capacity_attempt("a-next", Some("capacity-session"))),
        )
        .await
        .expect("the continuation ends")
        .unwrap();
        assert_eq!(completion(&seen, "a-next")["outcome"], "completed");
        let args: Vec<Value> = std::fs::read_to_string(dir.join("argv.jsonl"))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(args.len(), 2, "no fallback or fresh thread ran: {args:?}");
        let resumed: Vec<_> = args[1]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_str)
            .collect();
        assert!(
            resumed
                .windows(2)
                .any(|pair| pair == ["--resume", "capacity-session"]),
            "{args:?}"
        );
        server.abort();
        std::fs::remove_dir_all(dir).ok();
    }
}

/// A synthetic Claude process that answers every turn under the session it was given (`--session-id`, else the one
/// it resumes), and refuses a fork of `gone-session` as a session not on this computer. Every argv is kept in
/// argv.jsonl.
fn one_off_host(dir: &Path) {
    let script = dir.join("synthetic_claude.py");
    std::fs::write(&script, r#"import json, pathlib, sys
root = pathlib.Path(__file__).parent
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
with (root / 'argv.jsonl').open('a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
sys.stdin.readline()
if 'gone-session' in sys.argv:
    print(json.dumps({'type':'result','subtype':'error_during_execution','is_error':True,'num_turns':0,
                      'errors':['No conversation found with session ID: gone-session']}), flush=True)
    sys.exit(1)
flag = '--session-id' if '--session-id' in sys.argv else '--resume'
sid = sys.argv[sys.argv.index(flag) + 1]
print(json.dumps({'type':'system','subtype':'init','session_id':sid}), flush=True)
print(json.dumps({'type':'result','subtype':'success','result':'Sent the Acme invoice.'}), flush=True)
"#).unwrap();
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            crate::env::python().display().to_string(),
            script.display().to_string(),
        ])
    });
    HOST_CLAUDE.with(|on| on.set(true));
    RUN_SESSION.with(|on| on.set(Some(true)));
}

#[tokio::test]
async fn voice_restarts_for_context_and_a_stalled_interrupt_and_meters_the_whole_call() {
    let _controls = RunControls;
    let _home = PrivateHome::claude(true);
    let notes = "Current call notes.";
    let turns = ["First question", "Context limit", "Stall", "Next question"]
        .into_iter()
        .enumerate()
        .map(|(n, text)| json!({"id": format!("turn-{n}"), "text": text, "notes": notes}))
        .collect::<Vec<_>>();
    let voice = Arc::new(VoiceFixture {
        turns: turns.into(),
        stream: None,
    });
    let (url, seen, server) =
        recording_server_start_window(None, None, None, Some(voice), false).await;
    let (runner, dir) = runner_at(&url, "voice-context");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    let script = dir.join("synthetic_voice.py");
    std::fs::write(
        &script,
        r#"import json, pathlib, sys
if '--version' in sys.argv:
    print('2.1.999 (Claude Code)'); sys.exit(0)
if '--help' in sys.argv:
    sys.exit(0)
session = sys.argv[sys.argv.index('--session-id') + 1]
def send(frame):
    print(json.dumps(frame), flush=True)
def delta(text):
    send({'type':'stream_event', 'event':{'type':'content_block_delta',
        'delta':{'type':'text_delta', 'text':text}}})
for line in sys.stdin:
    message = json.loads(line)
    with pathlib.Path(__file__).with_name('prompts.jsonl').open('a') as out:
        if message['type'] == 'control_request':
            out.write(json.dumps([session, 'Interrupt received']) + '\n')
            continue  # a process that never sends result for this interrupt
        assert message['type'] == 'user', message['type']
        prompt = message['message']['content'][0]['text']
        out.write(json.dumps([session, prompt]) + '\n')
    if prompt.startswith('Reply exactly READY'):
        send({'type':'result', 'result':'READY', 'usage':{'input_tokens':100, 'output_tokens':2}})
        continue
    cached = 23994 if 'Context limit' in prompt else 10000
    send({'type':'stream_event', 'parent_tool_use_id':'child', 'event':{'type':'message_start',
        'message':{'id':'child', 'usage':{'cache_read_input_tokens':100000}}}})
    send({'type':'stream_event', 'event':{'type':'message_start',
        'message':{'id':'main', 'usage':{'input_tokens':4, 'cache_read_input_tokens':cached}}}})
    if prompt.endswith('Stall'):
        delta('Stalled')
        continue
    delta(' Agreed.')
    if prompt.endswith('First question'):
        send({'type':'stream_event', 'event':{'type':'content_block_stop'}})
    send({'type':'stream_event', 'event':{'type':'message_delta', 'usage':{'output_tokens':10}}})
    send({'type':'result', 'result':'Agreed. Tomorrow.',
        'usage':{'input_tokens':4,'cache_read_input_tokens':100000+cached,'output_tokens':10}})
"#,
    )
    .unwrap();
    HOST_COMMAND.with(|command| {
        *command.borrow_mut() = Some(vec![
            crate::env::python().display().to_string(),
            script.display().to_string(),
        ])
    });
    HOST_CLAUDE.with(|on| on.set(true));
    let aid = "a-voice-context";
    let primer = "Reply exactly READY to warm up.";
    let mut attempt = room_attempt(aid, on_plan("voice-test")["attempt"].clone());
    attempt["config"]["session"] = json!("task");
    attempt["message"] = json!({"body": primer, "sender_id": "keeper", "refs": {"live_meeting": {
        "voice_call": "call-1", "notes_stamp": crate::gitrun::sha256_hex(b""),
    }}});

    tokio::time::timeout(Duration::from_secs(15), runner.clone().execute(attempt))
        .await
        .expect("voice lease did not finish")
        .unwrap();
    let done = completion(&seen, aid);
    assert_eq!(done["outcome"], "completed", "{done:?}");
    assert_eq!(done["usage"]["input_tokens"], 316);
    assert_eq!(done["usage"]["cached_tokens"], 453994);
    assert_eq!(done["usage"]["output_tokens"], 36);
    assert_eq!(done["usage"]["billing"], "subscription");
    assert_eq!(posted(&seen, "/attempts/a-voice-context/started"), 1);
    let rows: Vec<(String, String)> = std::fs::read_to_string(dir.join("prompts.jsonl"))
        .unwrap()
        .lines()
        .map(|row| serde_json::from_str(row).unwrap())
        .collect();
    let [(first, initial), (s1, first_question), (s2, _), (second, recap), (s3, stall), (interrupted, interrupt), (third, later_recap), (s4, next)] =
        rows.as_slice()
    else {
        panic!("expected three primers, four utterances and one interrupt, saw {rows:?}");
    };
    assert_eq!(initial, primer);
    assert!(first_question.contains(notes));
    assert_eq!([s1, s2], [first; 2]);
    assert_ne!(first, second);
    assert_ne!(second, third);
    assert_eq!(
        recap,
        "Reply exactly READY. Recent transcript from the server."
    );
    assert_eq!(recap, later_recap);
    assert_eq!(s3, second);
    assert_eq!(stall, "Participant utterance:\nStall");
    assert_eq!(interrupted, second);
    assert_eq!(interrupt, "Interrupt received");
    assert_eq!(s4, third);
    assert_eq!(next, "Participant utterance:\nNext question");
    let seen = seen.lock().unwrap();
    let finals = seen
        .iter()
        .filter(|(_, path, _)| path.ends_with("/events"))
        .flat_map(|(_, _, body)| body["events"].as_array().into_iter().flatten())
        .filter(|e| e["kind"] == "message" && e["payload"]["final"] == true)
        .map(|e| {
            (
                text_of(&e["payload"]["voice_turn"]),
                text_of(&e["payload"]["text"]),
            )
        })
        .collect::<Vec<_>>();
    assert_eq!(
        finals,
        ["turn-0", "turn-1", "turn-3"].map(|turn| (turn.into(), "Agreed. Tomorrow.".into()))
    );
    let first_deltas = seen
        .iter()
        .filter(|(_, path, _)| path.ends_with("/events"))
        .flat_map(|(_, _, body)| body["events"].as_array().into_iter().flatten())
        .filter(|e| e["kind"] == "delta" && e["payload"]["voice_turn"] == "turn-0")
        .map(|e| text_of(&e["payload"]["text"]))
        .collect::<Vec<_>>();
    assert_eq!(first_deltas, [" Agreed.", " "]);
    server.abort();
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn codex_voice_streams_interrupts_and_resumes_the_call() {
    use tokio::io::AsyncWriteExt;

    let _controls = RunControls;
    // Another turn's secret never holds a spoken answer back, however its text begins: the hub below answers the poll
    // that says "Second question" only once the first answer's last piece, a space, has reached it.
    crate::redact::hide_everywhere(r#"{"token": "a-login-of-another-turn"}"#, false);
    let idle = "a-voice-codex-idle";
    let stream = Arc::new(VoiceStreamFixture {
        idle_attempt: idle,
        ..Default::default()
    });
    let turns = ["First question", "Second question", "Stall", "Next question", "End the call"]
        .into_iter()
        .enumerate()
        .map(|(n, text)| json!({"id": format!("turn-{n}"), "text": text, "notes": "Current call notes."}))
        .collect::<Vec<_>>();
    let voice = Arc::new(VoiceFixture {
        turns: turns.into(),
        stream: Some(stream.clone()),
    });
    let (url, seen, server) =
        recording_server_start_window(None, None, None, Some(voice), false).await;
    let (runner, dir) = runner_at(&url, "voice-codex");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    crate::util::write_script(
        &dir.join("codex"),
        include_str!("../../tests/fixtures/codex/voice.py"),
    );
    let gate = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    std::fs::write(
        dir.join("stream-gate"),
        gate.local_addr().unwrap().port().to_string(),
    )
    .unwrap();
    let path = format!(
        "{}:{}",
        dir.display(),
        std::env::var("PATH").unwrap_or_default()
    );
    HOST_CODEX.with(|env| *env.borrow_mut() = Some([("PATH".into(), path)].into()));
    let token = format!("run-codex-voice-{}", uuid::Uuid::new_v4().simple());
    grants().lock().unwrap().insert(
        token.clone(),
        json!({"subscriptions": [{
            "id": "voice-test", "runtime": "codex", "kind": "codex_login", "file": "auth.json",
            "value": "{\"tokens\":{}}", "revision": 1, "billing": "subscription"
        }]}),
    );
    let attempt = |aid| {
        room_attempt(
            aid,
            json!({
                "token": token, "credential_vault": true, "job_id": "resident-voice-job",
                "message": {"body": "You are Ops. Reply exactly READY to warm up.", "sender_id": "keeper",
                    "refs": {"live_meeting": {"voice_call": "call-2", "notes_stamp": crate::gitrun::sha256_hex(b"")}}},
                "config": {"runtime": "codex", "harness": "codex", "model": "synthetic", "session": "task", "reasoning_effort": "medium"}
            }),
        )
    };
    let initial = "a-voice-codex";
    let resumed = "a-voice-codex-resumed";
    let room = format!("{}:subscription:voice-test", session_key(&attempt(initial)));
    runner
        .state
        .save_session("ops", &room, "codex", "ordinary-thread")
        .unwrap();
    tokio::time::timeout(Duration::from_secs(15), async {
        let result = runner.clone().execute(attempt(initial));
        let release = async {
            let (mut socket, _) = gate.accept().await.unwrap();
            stream.busy_poll.notified().await;
            socket.write_all(b"y").await.unwrap();
            // The hub holds the busy poll until it gets the complete commentary sentence.
            stream.first_sentence.notified().await;
            stream.release_poll.notify_one();
            socket.write_all(b"z").await.unwrap();
        };
        tokio::try_join!(result, async {
            release.await;
            Ok(())
        })
        .unwrap();
    })
    .await
    .expect("the interrupted voice session ended");
    let first = completion(&seen, initial);
    assert_eq!(first["outcome"], "interrupted", "{first}");
    assert_eq!(first["yielded"], true);
    assert_eq!(first["usage"]["input_tokens"], 300);
    assert_eq!(first["usage"]["cached_tokens"], 100);
    assert_eq!(first["usage"]["output_tokens"], 16);
    assert_eq!(
        runner
            .state
            .session("ops", &room, "codex")
            .unwrap()
            .as_deref(),
        Some("ordinary-thread")
    );
    drop(runner);

    std::fs::write(dir.join("exit-idle"), b"").unwrap();
    let runner = runner_from(&dir);
    tokio::time::timeout(Duration::from_secs(15), runner.execute(attempt(idle)))
        .await
        .expect("the app server exited while the resumed session was idle")
        .unwrap();
    assert_eq!(completion(&seen, idle)["yielded"], true);

    let runner = runner_from(&dir);
    tokio::time::timeout(
        Duration::from_secs(15),
        runner.clone().execute(attempt(resumed)),
    )
    .await
    .expect("the resumed voice session ended")
    .unwrap();
    let second = completion(&seen, resumed);
    assert_eq!(second["outcome"], "completed", "{second}");
    assert_eq!(second["usage"]["input_tokens"], 150);
    assert_eq!(second["usage"]["cached_tokens"], 50);
    assert_eq!(second["usage"]["output_tokens"], 8);
    assert_eq!(second["usage"]["billing"], "subscription");
    assert_eq!(posted(&seen, "/started"), 3);
    assert_eq!(
        runner
            .state
            .session("ops", &room, "codex")
            .unwrap()
            .as_deref(),
        Some("ordinary-thread")
    );

    let calls: Vec<(String, Value)> = std::fs::read_to_string(dir.join("calls.jsonl"))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let thread = |method: &'static str| {
        calls
            .iter()
            .filter(move |(name, _)| name == method)
            .map(|(_, params)| params)
    };
    assert_eq!(thread("initialize").count(), 3);
    assert_eq!(thread("thread/start").count(), 1);
    assert_eq!(thread("thread/start").next().unwrap()["model"], "synthetic");
    assert_eq!(
        thread("thread/resume")
            .map(|p| p["threadId"].clone())
            .collect::<Vec<_>>(),
        [json!("call-thread"), json!("call-thread")]
    );
    assert_eq!(
        thread("turn/interrupt")
            .map(|p| p["turnId"].clone())
            .collect::<Vec<_>>(),
        ["codex-turn-4", "codex-turn-6"]
    );
    let prompts = thread("turn/start")
        .map(|p| {
            assert_eq!(p["effort"], "medium");
            assert_eq!(p["threadId"], "call-thread");
            p["input"][0]["text"].as_str().unwrap()
        })
        .collect::<Vec<_>>();
    assert_eq!(prompts.len(), 6);
    assert!(prompts[0].contains("answer in one or two short spoken sentences"));
    assert!(prompts[0].contains("Reply exactly READY"));
    assert!(prompts[1..]
        .iter()
        .all(|text| text.contains("Participant utterance:")));
    assert!(prompts[4].contains("Current call notes."));
    let seen = seen.lock().unwrap();
    let finals = seen
        .iter()
        .filter(|(_, path, _)| path.ends_with("/events"))
        .flat_map(|(_, _, body)| body["events"].as_array().into_iter().flatten())
        .filter(|e| e["kind"] == "message")
        .map(|e| {
            (
                text_of(&e["payload"]["voice_turn"]),
                text_of(&e["payload"]["text"]),
            )
        })
        .collect::<Vec<_>>();
    assert_eq!(
        finals,
        [
            ("turn-0", "Agreed.\n\nTomorrow."),
            ("turn-1", "Agreed. Tomorrow."),
            ("turn-3", "Agreed. Tomorrow.")
        ]
        .map(|(turn, text)| (turn.into(), text.into()))
    );
    server.abort();
    std::fs::remove_dir_all(dir).unwrap();
}

/// A turn in the bot's own room, with `extra` merged into the claim (`fresh_session`, `fork_thread`).
fn room_attempt(id: &str, extra: Value) -> Value {
    let mut attempt = json!({"id": id, "bot": "ops", "token": "synthetic", "lease_seconds": 120,
           "conversation": {"id": "c1"}, "message": {"refs": {}},
           "config": {"runtime": "claude", "harness": "claude", "model": "synthetic", "session": "bot"}});
    for (k, v) in extra.as_object().cloned().unwrap_or_default() {
        attempt[k] = v;
    }
    attempt
}

async fn run_room_turns(
    runner: &Arc<Runner>,
    seen: &Mutex<Vec<(String, String, Value)>>,
    turns: &[(&str, Value)],
) {
    for (id, extra) in turns {
        tokio::time::timeout(
            Duration::from_secs(12),
            runner.clone().execute(room_attempt(id, extra.clone())),
        )
        .await
        .expect("the turn ends")
        .unwrap();
        assert_eq!(completion(seen, id)["outcome"], "completed", "{id}");
    }
}

fn argvs(dir: &Path) -> Vec<Vec<String>> {
    std::fs::read_to_string(dir.join("argv.jsonl"))
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

fn session_kind_why(completion: &Value) -> (Option<&str>, Option<&str>) {
    (
        completion["session"]["kind"].as_str(),
        completion["session"]["why"].as_str(),
    )
}

#[tokio::test]
async fn a_fresh_release_job_in_the_bots_room_starts_a_new_session_and_leaves_the_rooms_own() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "fresh-session");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    one_off_host(&dir);
    // The room already has its long-lived session (the daily update request posted into the bot's own room).
    runner
        .state
        .save_session("ops", "bot", "claude", "room-session")
        .unwrap();
    run_room_turns(
        &runner,
        &seen,
        &[
            ("a-fresh", json!({"fresh_session": true})),
            ("a-next", json!({})),
        ],
    )
    .await;
    let args = argvs(&dir);
    assert_eq!(args.len(), 2, "{args:?}");
    assert!(!args[0].contains(&"room-session".to_string()), "{args:?}");
    let new = args[0]
        .windows(2)
        .find(|w| w[0] == "--session-id")
        .map(|w| w[1].clone())
        .expect("a new session");
    assert!(!args[0].contains(&"--resume".to_string()), "{args:?}");
    assert_eq!(
        session_kind_why(&completion(&seen, "a-fresh")),
        (Some("new"), Some("fresh"))
    );
    // The room's session is still the one its next ordinary turn resumes; the fresh one was not saved over it.
    assert_eq!(
        runner
            .state
            .session("ops", "bot", "claude")
            .unwrap()
            .as_deref(),
        Some("room-session")
    );
    assert!(
        args[1]
            .windows(2)
            .any(|w| w == ["--resume", "room-session"]),
        "{args:?}"
    );
    assert!(!args[1].contains(&new), "{args:?}");
    assert_eq!(
        session_kind_why(&completion(&seen, "a-next")).0,
        Some("resumed")
    );
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_release_run_in_a_conversation_with_no_session_keeps_its_thread_for_the_next_turn() {
    // A routine's run gets a task of its own, with a conversation that has no session yet: its fresh or forked
    // thread is that conversation's first session, and the next turn there (a person's answer, the next stage)
    // resumes it rather than starting over.
    for (name, extra, why) in [
        ("fresh-empty", json!({"fresh_session": true}), "fresh"),
        (
            "fork-empty",
            json!({"fork_thread": "latest-session"}),
            "forked",
        ),
    ] {
        let _controls = RunControls;
        let (url, seen, server) = recording_server().await;
        let (runner, dir) = runner_at(&url, name);
        std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
        one_off_host(&dir);
        assert!(runner
            .state
            .session("ops", "bot", "claude")
            .unwrap()
            .is_none());
        run_room_turns(&runner, &seen, &[("a-first", extra), ("a-next", json!({}))]).await;
        let args = argvs(&dir);
        assert_eq!(args.len(), 2, "{name}: {args:?}");
        let first = args[0]
            .windows(2)
            .find(|w| w[0] == "--session-id")
            .map(|w| w[1].clone())
            .expect("a new session");
        assert_eq!(
            session_kind_why(&completion(&seen, "a-first")),
            (Some("new"), Some(why)),
            "{name}"
        );
        assert_eq!(
            runner
                .state
                .session("ops", "bot", "claude")
                .unwrap()
                .as_deref(),
            Some(first.as_str()),
            "{name}: the first session is kept as the conversation's"
        );
        assert!(
            args[1]
                .windows(2)
                .any(|w| w == ["--resume", first.as_str()]),
            "{name}: {args:?}"
        );
        assert_eq!(
            session_kind_why(&completion(&seen, "a-next")).0,
            Some("resumed"),
            "{name}"
        );
        server.abort();
        std::fs::remove_dir_all(dir).ok();
    }
}

#[tokio::test]
async fn a_release_job_forks_the_bots_latest_session_and_leaves_the_rooms_own() {
    let _controls = RunControls;
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "fork");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    one_off_host(&dir);
    runner
        .state
        .save_session("ops", "bot", "claude", "room-session")
        .unwrap();
    run_room_turns(
        &runner,
        &seen,
        &[
            ("a-fork", json!({"fork_thread": "latest-session"})),
            ("a-next", json!({})),
            // A fork source that is not on this computer: Claude Code begins a plain new session instead.
            (
                "a-gone",
                json!({"fork_thread": "gone-session", "fresh_session": true}),
            ),
            ("a-last", json!({})),
        ],
    )
    .await;
    let args = argvs(&dir);
    assert_eq!(
        args.len(),
        5,
        "the fork of gone-session restarts once: {args:?}"
    );
    let fork = args[0]
        .windows(5)
        .find(|w| {
            w[..4]
                == [
                    "--resume",
                    "latest-session",
                    "--fork-session",
                    "--session-id",
                ]
        })
        .map(|w| w[4].clone())
        .unwrap_or_else(|| panic!("a fork: {args:?}"));
    assert_ne!(fork, "room-session");
    assert_eq!(
        session_kind_why(&completion(&seen, "a-fork")),
        (Some("new"), Some("forked"))
    );
    assert!(
        args[1]
            .windows(2)
            .any(|w| w == ["--resume", "room-session"]),
        "{args:?}"
    );
    assert!(!args[1].contains(&"--fork-session".to_string()), "{args:?}");
    assert_eq!(
        session_kind_why(&completion(&seen, "a-next")).0,
        Some("resumed")
    );
    assert!(
        args[2]
            .windows(3)
            .any(|w| w == ["--resume", "gone-session", "--fork-session"]),
        "{args:?}"
    );
    assert!(
        !args[3]
            .iter()
            .any(|a| a == "--fork-session" || a == "gone-session" || a == "room-session"),
        "{args:?}"
    );
    let gone = completion(&seen, "a-gone");
    assert_eq!(
        session_kind_why(&gone),
        (Some("new"), Some("fresh")),
        "{gone:?}"
    );
    assert!(
        args[4]
            .windows(2)
            .any(|w| w == ["--resume", "room-session"]),
        "{args:?}"
    );
    assert_eq!(
        runner
            .state
            .session("ops", "bot", "claude")
            .unwrap()
            .as_deref(),
        Some("room-session")
    );
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}

#[tokio::test]
async fn a_continuation_whose_thread_is_gone_is_held_for_review_without_running() {
    let _controls = RunControls;
    CAPACITY_CONTINUE.with(|on| on.set(Some(true)));
    let (url, seen, server) = recording_server().await;
    let (runner, dir) = runner_at(&url, "capacity-lost");
    std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
    capacity_host(&dir);
    // This computer never ran the thread the stopped turn left (the bot moved, or its session was cleared).
    tokio::time::timeout(
        Duration::from_secs(12),
        runner
            .clone()
            .execute(capacity_attempt("a-lost", Some("capacity-session"))),
    )
    .await
    .expect("the turn ends")
    .unwrap();
    assert_eq!(
        posted(&seen, "/attempts/a-lost/started"),
        1,
        "started, so the server holds it rather than queueing it again"
    );
    let done = completion(&seen, "a-lost");
    assert_eq!(done["outcome"], "interrupted", "{done:?}");
    assert!(done["fallback"].is_null(), "{done:?}");
    assert!(
        !dir.join("prompts.jsonl").exists(),
        "no fresh thread or fallback was given the request"
    );
    assert!(
        runner
            .state
            .session("ops", "bot", "codex")
            .unwrap()
            .is_none(),
        "lost continuation must not save its thread"
    );
    let events = seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, p, _)| p.ends_with("/attempts/a-lost/events"))
        .flat_map(|(_, _, b)| b["events"].as_array().cloned().unwrap_or_default())
        .collect::<Vec<_>>();
    assert!(
        events
            .iter()
            .any(|e| e.to_string().contains("could not be resumed")),
        "{events:?}"
    );
    server.abort();
    std::fs::remove_dir_all(dir).ok();
}
#[tokio::test]
async fn quota_capacity_or_computer_stopped_fallback_survives_a_runner_restart_in_its_own_session()
{
    for mode in ["quota", "capacity", "computer"] {
        for (worktree, named) in [(false, false), (true, false), (false, true), (true, true)] {
            let quota = mode == "quota";
            let _controls = RunControls;
            let _home = PrivateHome::claude(true);
            SOURCE_CONTINUE.with(|on| on.set(Some(true)));
            THREAD_UPDATES.with(|on| on.set(Some(true)));
            CAPACITY_CONTINUE.with(|on| on.set(Some(true)));
            let (url, seen, server) = recording_server().await;
            let (runner, dir) = runner_at(&url, "fallback-quota");
            std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
            let runner = if named {
                let mut config = runner.config.clone();
                let login_dir = dir.join("lab-login");
                std::fs::create_dir_all(&login_dir).unwrap();
                config.data.insert(
                    "profiles".into(),
                    json!({"lab": {"dir": login_dir, "share_operator": true}}),
                );
                config.data.insert("default_profile".into(), json!("lab"));
                config.save().unwrap();
                Arc::new(Runner::new(
                    config,
                    runner.client.clone(),
                    runner.state.clone(),
                ))
            } else {
                runner
            };
            if worktree {
                // A real isolated checkout exercises place_turn's worktree suffix, not a fabricated session key.
                let main = dir.join("projects/bot-ops");
                let remote = dir.join("synthetic-origin.git");
                for args in [
                    vec![
                        "init".into(),
                        "--bare".into(),
                        "--initial-branch=main".into(),
                        remote.display().to_string(),
                    ],
                    vec![
                        "init".into(),
                        "--initial-branch=main".into(),
                        main.display().to_string(),
                    ],
                    vec![
                        "-C".into(),
                        main.display().to_string(),
                        "-c".into(),
                        "user.name=Acme".into(),
                        "-c".into(),
                        "user.email=bot@acme.example".into(),
                        "commit".into(),
                        "--allow-empty".into(),
                        "-m".into(),
                        "Synthetic fixture".into(),
                    ],
                    vec![
                        "-C".into(),
                        main.display().to_string(),
                        "remote".into(),
                        "add".into(),
                        "origin".into(),
                        remote.display().to_string(),
                    ],
                    vec![
                        "-C".into(),
                        main.display().to_string(),
                        "push".into(),
                        "-u".into(),
                        "origin".into(),
                        "main".into(),
                    ],
                ] {
                    let out = std::process::Command::new("git")
                        .args(args)
                        .env("GIT_CONFIG_GLOBAL", "/dev/null")
                        .output()
                        .unwrap();
                    assert!(
                        out.status.success(),
                        "{}",
                        String::from_utf8_lossy(&out.stderr)
                    );
                }
            }
            capacity_host(&dir);
            let script = dir.join("synthetic_claude.py");
            let code = std::fs::read_to_string(&script).unwrap().replace(
                "Selected model is at capacity. Please try a different model.",
                "Usage limit reached; resets at 2099-01-01T07:00:00Z",
            );
            if quota {
                std::fs::write(&script, code).unwrap();
            }
            if mode == "computer" {
                let code = std::fs::read_to_string(&script).unwrap().replace(
                "    print(json.dumps({'type':'result','subtype':'error_during_execution'",
                "    import time; time.sleep(5)\n    print(json.dumps({'type':'result','subtype':'error_during_execution'");
                std::fs::write(&script, code).unwrap();
            }
            let mut first = capacity_attempt("a-side", None);
            if worktree {
                first["task"] = json!({"id": "fallback-task", "status": "doing"});
                // Placement follows the claimed lane, not the task object on a main-chat turn.
                first["lane"] = json!("task:fallback-task");
            }
            let profile = runner.turn_profile(&first).unwrap();
            assert_eq!(
                profile.as_ref().map(|p| p.name.as_str()),
                named.then_some("lab")
            );
            let profile_suffix = profile.as_ref().map_or(String::new(), |p| {
                format!(":profile:{}:{}", p.name, p.binding())
            });
            let primary_scope = format!(
                "bot{profile_suffix}{}",
                if worktree { ":worktree" } else { "" }
            );
            // The primary's qualified identity belongs to this epoch and must remain separate from the fallback.
            runner
                .state
                .epoch_moved("ops", "", &primary_scope, 3)
                .unwrap();
            runner
                .state
                .save_session("ops", &primary_scope, "codex", "primary-untouched")
                .unwrap();
            first["job_id"] = json!("job-side");
            first["bot_session_epoch"] = json!(3);
            first["config"]["primary_held"] = json!("2099-01-01T07:00:00Z");
            let observe = async {
                if mode != "computer" {
                    return;
                }
                tokio::time::timeout(Duration::from_secs(20), async {
                    loop {
                        let handed = seen.lock().unwrap().iter().any(|(_, path, body)| {
                            path.ends_with("/attempts/a-side/thread")
                                && body["source_continuation"].is_object()
                        });
                        if handed {
                            break;
                        }
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .expect("the live side session is handed off before its result");
                assert_eq!(posted(&seen, "/attempts/a-side/complete"), 0);
                runner.shut_down();
                runner.shut_down();
            };
            let run = runner.clone();
            let (ran, _) = tokio::join!(
                tokio::time::timeout(Duration::from_secs(30), run.execute(first.clone())),
                observe
            );
            ran.unwrap().unwrap();
            let done = completion(&seen, "a-side");
            if quota {
                assert_eq!(done["limited"], true, "{done}");
            } else if mode == "capacity" {
                assert_eq!(done["continues"], true, "{done}");
            } else {
                assert_eq!(done["outcome"], "interrupted", "{done}");
            }
            let saved = seen
                .lock()
                .unwrap()
                .iter()
                .find_map(|(_, path, body)| {
                    (path.ends_with("/attempts/a-side/thread")
                        && body["source_continuation"].is_object())
                    .then(|| body["source_continuation"].clone())
                })
                .expect("confirmed source persisted while live");
            assert_eq!(saved["thread_id"], "capacity-session", "{done}");
            assert_eq!(saved["runtime"], "claude", "{done}");
            let expected_scope = format!(
                "source:job-side{profile_suffix}{}",
                if worktree { ":worktree" } else { "" }
            );
            assert_eq!(
                runner
                    .state
                    .session("ops", &expected_scope, "claude")
                    .unwrap()
                    .as_deref(),
                Some("capacity-session"),
                "{mode}: worktree={worktree}, named={named}"
            );
            if worktree {
                let path = crate::sessions::path_for(
                    &runner.config.projects_dir(),
                    "ops",
                    "fallback-task",
                );
                assert!(
                    path.join(".git").is_file(),
                    "the task used its real worktree"
                );
            }
            assert_eq!(
                runner
                    .state
                    .session("ops", &primary_scope, "codex")
                    .unwrap()
                    .as_deref(),
                Some("primary-untouched")
            );
            let next = Arc::new(Runner::new(
                runner.config.clone(),
                runner.client.clone(),
                runner.state.clone(),
            ));
            first["id"] = json!("a-side-again");
            first["source_continuation"] = saved;
            first["continue_thread"] = json!("capacity-session");
            tokio::time::timeout(Duration::from_secs(30), next.execute(first))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(completion(&seen, "a-side-again")["outcome"], "completed");
            let args: Vec<Value> = std::fs::read_to_string(dir.join("argv.jsonl"))
                .unwrap()
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect();
            assert_eq!(args.len(), 2, "no primary or fresh replay: {args:?}");
            let resumed: Vec<_> = args[1]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(Value::as_str)
                .collect();
            assert!(
                resumed
                    .windows(2)
                    .any(|p| p == ["--resume", "capacity-session"]),
                "{args:?}"
            );
            assert_eq!(
                runner
                    .state
                    .session("ops", &primary_scope, "codex")
                    .unwrap()
                    .as_deref(),
                Some("primary-untouched")
            );
            server.abort();
            std::fs::remove_dir_all(dir).ok();
        }
    }
}

#[tokio::test]
async fn a_fallback_continuation_with_a_changed_login_or_epoch_never_starts_fresh() {
    for changed_profile in [false, true] {
        let _controls = RunControls;
        let (url, seen, server) = recording_server().await;
        let (runner, dir) = runner_at(&url, "fallback-binding");
        std::fs::create_dir_all(dir.join("projects/bot-ops")).unwrap();
        capacity_host(&dir);
        if changed_profile {
            runner
                .state
                .epoch_moved("ops", "", "source:job-side", 2)
                .unwrap();
        }
        runner
            .state
            .save_session("ops", "source:job-side", "claude", "capacity-session")
            .unwrap();
        let mut attempt = capacity_attempt("a-binding", Some("capacity-session"));
        attempt["job_id"] = json!("job-side");
        attempt["bot_session_epoch"] = json!(2);
        attempt["source_continuation"] = json!({"thread_id":"capacity-session", "runtime":"claude", "harness":"claude",
            "model":"synthetic-fallback", "reasoning_effort":"", "profile": if changed_profile {"old-login"} else {""},
            "epoch": if changed_profile {json!(["",2])} else {json!(["",1])}});
        tokio::time::timeout(Duration::from_secs(12), runner.clone().execute(attempt))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(completion(&seen, "a-binding")["outcome"], "interrupted");
        assert!(
            !dir.join("argv.jsonl").exists(),
            "changed binding must not launch any provider turn"
        );
        server.abort();
        std::fs::remove_dir_all(dir).ok();
    }
}
