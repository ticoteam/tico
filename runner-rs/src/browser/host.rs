//! The command loop: `GET runner-browser-commands?wait=20` held open on a task (and a client) of its own, so a
//! browser command never waits behind a claim or a heartbeat, and the reverse. Each account has a worker that runs
//! its commands one at a time and owns its Chrome; different accounts run side by side.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::sync::{mpsc, oneshot, watch, Mutex as AsyncMutex, Notify};

use super::verbs::{failed, Answer, Done, Session};
use super::{fill, launch};
use crate::client::Client;
use crate::config::Config;
use crate::util::{log, text_of};

/// A Chrome idle this long is closed (its profile keeps the sign-in).
const IDLE: Duration = Duration::from_secs(15 * 60);
/// The most Chromes open at once; the least recently used closes first.
pub const MOST_OPEN: usize = 8;
const POLL_SECONDS: u64 = 20;

/// A command from the hub. Not `Debug`: it may carry a login value.
pub struct Command {
    pub id: String,
    pub verb: String,
    pub args: Value,
    pub sites: Vec<String>,
    pub profile: String,
    pub value: Option<String>,
    /// For a session on a bot's own computer: the bot, whose Browse-through proxy it uses.
    pub bot: String,
    pub place: String,
    deadline: Instant,
}

impl Command {
    pub fn from(v: &Value) -> Option<Command> {
        let id = text_of(&v["id"]);
        if id.is_empty() || id.len() > 200 {
            return None;
        }
        Some(Command {
            id,
            verb: text_of(&v["verb"]),
            args: v["args"].clone(),
            sites: v["sites"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|s| s.as_str().map(String::from))
                .collect(),
            profile: text_of(&v["profile"]),
            value: v["value"].as_str().map(String::from),
            bot: text_of(&v["bot"]),
            place: text_of(&v["where"]),
            // Leave room for transport after the hub measures the remaining budget.
            deadline: Instant::now()
                + Duration::from_secs_f64(
                    v["expires_in"]
                        .as_f64()
                        .filter(|s| s.is_finite())
                        .unwrap_or(30.0)
                        .clamp(0.0, 30.0),
                )
                .saturating_sub(Duration::from_millis(250)),
        })
    }

    fn arg(&self, name: &str) -> String {
        text_of(&self.args[name])
    }
}

enum Msg {
    Run(Box<Command>, watch::Receiver<()>),
    Close(oneshot::Sender<()>),
}

struct Slot {
    tx: mpsc::UnboundedSender<Msg>,
    reset: watch::Sender<()>,
    used: Instant,
    open: bool,
}

fn slots() -> &'static Mutex<HashMap<String, Slot>> {
    static SLOTS: OnceLock<Mutex<HashMap<String, Slot>>> = OnceLock::new();
    SLOTS.get_or_init(Default::default)
}

static STOPPING: AtomicBool = AtomicBool::new(false);

fn stop() -> &'static Notify {
    static STOP: OnceLock<Notify> = OnceLock::new();
    STOP.get_or_init(Notify::new)
}

/// How many Chromes are open now.
pub fn open_count() -> usize {
    slots().lock().unwrap().values().filter(|s| s.open).count()
}

fn mark(profile: &str, open: bool) {
    if let Some(s) = slots().lock().unwrap().get_mut(profile) {
        s.open = open;
        s.used = Instant::now();
    }
}

struct Host {
    report: Client,
    state: PathBuf,
}

pub fn start(config: Config) {
    let clients =
        Client::new(&config.url(), &config.token(), POLL_SECONDS + 10, 0).and_then(|poll| {
            Client::new(&config.url(), &config.token(), 30, 2).map(|report| (poll, report))
        });
    let (poll, report) = match clients {
        Ok(c) => c,
        Err(e) => {
            log(&format!("Tico runner: browser sessions are off: {e}"));
            return;
        }
    };
    let host = Arc::new(Host {
        report,
        state: config.state_dir().join("browsers"),
    });
    tokio::spawn(poll_loop(host, poll));
}

pub async fn shutdown() {
    shutdown_in(slots(), &STOPPING, stop()).await;
}

async fn shutdown_in(
    all: &Mutex<HashMap<String, Slot>>,
    stopping: &AtomicBool,
    stop_notify: &Notify,
) {
    stopping.store(true, Ordering::SeqCst);
    stop_notify.notify_waiters();
    let waiting: Vec<oneshot::Receiver<()>> = all
        .lock()
        .unwrap()
        .values()
        .filter_map(|s| {
            let (tx, rx) = oneshot::channel();
            s.tx.send(Msg::Close(tx)).ok().map(|_| rx)
        })
        .collect();
    let _ = tokio::time::timeout(Duration::from_secs(20), async {
        for rx in waiting {
            let _ = rx.await;
        }
    })
    .await;
}

async fn poll_loop(host: Arc<Host>, mut poll: Client) {
    let mut backoff = 1u64;
    while !STOPPING.load(Ordering::SeqCst) {
        if launch::chrome().is_none() {
            pause(Duration::from_secs(60)).await;
            continue;
        }
        let began = Instant::now();
        let query = [("wait", POLL_SECONDS.to_string())];

        let answer = tokio::select! {
            a = poll.get_query("runner-browser-commands", &query) => a,
            _ = stop().notified() => break,
        };
        let wait = match answer {
            Ok(v) => {
                backoff = 1;
                let commands = v["commands"].as_array().cloned().unwrap_or_default();
                let empty = commands.is_empty();
                for c in commands {
                    dispatch(&host, &c);
                }
                // A hub that answers an empty list at once (an older one, or one holding nothing for this computer)
                // is not asked in a tight loop.
                if empty && began.elapsed() < Duration::from_secs(2) {
                    Duration::from_secs(5)
                } else {
                    Duration::ZERO
                }
            }
            // A hub from before website tools.
            Err(e) if e.status == 404 => Duration::from_secs(300),
            Err(e) => {
                if backoff == 1 {
                    log(&format!(
                        "Tico runner: browser command poll failed (HTTP {}); will retry",
                        e.status
                    ));
                }
                // Discard a dead pool immediately. Repeated failures still back off.
                let w = if e.status == 0 && backoff == 1 {
                    poll = poll.detached();
                    Duration::ZERO
                } else {
                    Duration::from_secs(backoff)
                };
                backoff = (backoff * 2).min(60);
                w
            }
        };
        if !wait.is_zero() {
            pause(wait).await;
        }
    }
}

async fn pause(d: Duration) {
    tokio::select! {
        _ = tokio::time::sleep(d) => {}
        _ = stop().notified() => {}
    }
}

fn dispatch(host: &Arc<Host>, v: &Value) {
    if STOPPING.load(Ordering::SeqCst) {
        return;
    }
    let Some(cmd) = Command::from(v) else { return };
    if !super::valid_profile(&cmd.profile) {
        let host = host.clone();
        tokio::spawn(async move {
            let refused: Done<Answer> =
                Err(failed("bad_request", "That account is not a profile name."));
            report(&host, &cmd, refused, None).await;
        });
        return;
    }
    let mut all = slots().lock().unwrap();
    if STOPPING.load(Ordering::SeqCst) {
        return;
    }
    let slot = all.entry(cmd.profile.clone()).or_insert_with(|| {
        let (tx, rx) = mpsc::unbounded_channel();
        tokio::spawn(worker(host.clone(), cmd.profile.clone(), rx));
        Slot {
            tx,
            reset: watch::Sender::new(()),
            used: Instant::now(),
            open: false,
        }
    });
    slot.used = Instant::now();
    // The hub retires this profile's older commands on reset. Don't strand the reset behind
    // an unresponsive DevTools call or report, and skip any old inputs still in the queue.
    if cmd.verb == "reset" {
        slot.reset.send_replace(());
    }
    let _ = slot
        .tx
        .send(Msg::Run(Box::new(cmd), slot.reset.subscribe()));
}

fn drain_close(rx: &mut mpsc::UnboundedReceiver<Msg>) {
    rx.close();
    while let Ok(msg) = rx.try_recv() {
        if let Msg::Close(done) = msg {
            let _ = done.send(());
        }
    }
}

/// One account's commands, in order, and its Chrome.
async fn worker(host: Arc<Host>, profile: String, mut rx: mpsc::UnboundedReceiver<Msg>) {
    let mut session: Option<Session> = None;
    loop {
        let stopped = stop().notified();
        tokio::pin!(stopped);
        stopped.as_mut().enable();
        if STOPPING.load(Ordering::SeqCst) {
            close(&mut session, &profile).await;
            drain_close(&mut rx);
            return;
        }
        let msg = tokio::select! {
            m = rx.recv() => m,
            _ = &mut stopped => {
                close(&mut session, &profile).await;
                drain_close(&mut rx);
                return;
            }
            _ = tokio::time::sleep(IDLE), if session.is_some() => {
                close(&mut session, &profile).await;
                continue;
            }
        };
        match msg {
            Some(Msg::Run(cmd, mut reset)) => {
                if STOPPING.load(Ordering::SeqCst) {
                    close(&mut session, &profile).await;
                    drain_close(&mut rx);
                    return;
                }
                tokio::select! {
                    biased;
                    _ = &mut stopped => {
                        close(&mut session, &profile).await;
                        drain_close(&mut rx);
                        return;
                    }
                    _ = reset.changed() => {}
                    _ = run_and_report(&host, &mut session, &cmd) => {}
                }
                mark(&profile, session.is_some());
            }
            Some(Msg::Close(done)) => {
                close(&mut session, &profile).await;
                let _ = done.send(());
                if STOPPING.load(Ordering::SeqCst) {
                    drain_close(&mut rx);
                    return;
                }
            }
            None => {
                close(&mut session, &profile).await;
                return;
            }
        }
    }
}

async fn run_and_report(host: &Host, session: &mut Option<Session>, cmd: &Command) {
    let left = cmd.deadline.saturating_duration_since(Instant::now());
    let expired = || {
        failed(
            "browser_timeout",
            "This browser command expired; read the page before trying again.",
        )
    };
    if left.is_zero() {
        report(host, cmd, Err(expired()), None).await;
        return;
    }
    let done = match tokio::time::timeout(left, run(host, session, cmd)).await {
        Ok(done) => done,
        Err(_) => {
            close(session, &cmd.profile).await;
            Err(expired())
        }
    };
    if let Some(s) = session.as_ref() {
        s.release().await;
    }
    report(host, cmd, done, session.as_mut()).await;
}

async fn close(session: &mut Option<Session>, profile: &str) {
    if let Some(s) = session.take() {
        s.close().await;
    }
    mark(profile, false);
}

fn starts() -> &'static AsyncMutex<()> {
    static STARTS: OnceLock<AsyncMutex<()>> = OnceLock::new();
    STARTS.get_or_init(|| AsyncMutex::new(()))
}

/// Reserve a browser slot before launching: two accounts cannot evict the same oldest browser and both take its
/// one place. A reservation counts as open until either launch fails or that account closes.
async fn reserve(
    all: &Mutex<HashMap<String, Slot>>,
    gate: &AsyncMutex<()>,
    profile: &str,
) -> Done<()> {
    reserve_with(all, gate, profile, &STOPPING, stop()).await
}

async fn reserve_with(
    all: &Mutex<HashMap<String, Slot>>,
    gate: &AsyncMutex<()>,
    profile: &str,
    stopping: &AtomicBool,
    stop_notify: &Notify,
) -> Done<()> {
    let _guard = gate.lock().await;
    if stopping.load(Ordering::SeqCst) {
        return Err(failed("browser_failed", "The browser host is stopping."));
    }
    let oldest = {
        let slots = all.lock().unwrap();
        if slots.values().filter(|s| s.open).count() < MOST_OPEN {
            None
        } else {
            slots
                .iter()
                .filter(|(p, s)| s.open && p.as_str() != profile)
                .min_by_key(|(_, s)| s.used)
                .map(|(_, s)| s.tx.clone())
        }
    };
    if let Some(tx) = oldest {
        let (done, wait) = oneshot::channel();
        let sent = tx.send(Msg::Close(done)).is_ok();
        let stopped = stop_notify.notified();
        tokio::pin!(stopped);
        stopped.as_mut().enable();
        if stopping.load(Ordering::SeqCst) {
            return Err(failed("browser_failed", "The browser host is stopping."));
        }
        let closed = if !sent {
            false
        } else {
            tokio::select! {
                res = tokio::time::timeout(Duration::from_secs(20), wait) => matches!(res, Ok(Ok(()))),
                _ = &mut stopped => {
                    return Err(failed("browser_failed", "The browser host is stopping."));
                }
            }
        };
        if !closed {
            return Err(failed(
                "browser_timeout",
                "The oldest browser did not close; open this website again.",
            ));
        }
    }
    if stopping.load(Ordering::SeqCst) {
        return Err(failed("browser_failed", "The browser host is stopping."));
    }
    let mut slots = all.lock().unwrap();
    if slots.values().filter(|s| s.open).count() >= MOST_OPEN {
        return Err(failed(
            "browser_timeout",
            "No browser slot is available; open this website again.",
        ));
    }
    let slot = slots.get_mut(profile).ok_or_else(|| {
        failed(
            "browser_failed",
            "This browser worker stopped; open the website again.",
        )
    })?;
    slot.open = true;
    slot.used = Instant::now();
    Ok(())
}

/// The session for `cmd`, started (or restarted after a crash, or for another Browse-through proxy) as needed.
async fn ready<'a>(
    host: &Host,
    session: &'a mut Option<Session>,
    cmd: &Command,
) -> Done<&'a mut Session> {
    if STOPPING.load(Ordering::SeqCst) {
        return Err(failed("browser_failed", "The browser host is stopping."));
    }
    let proxy = if cmd.place == "own" && !cmd.bot.is_empty() {
        crate::browser_exit::runner_proxy(&cmd.bot)
    } else {
        None
    };
    let stale = session
        .as_ref()
        .is_some_and(|s| cmd.verb == "reset" || !s.alive() || s.proxy != proxy);
    // The login values typed before a restart stay hidden in what the new Chrome reports.
    let mut typed = None;
    if stale {
        if let Some(s) = session.take() {
            typed = Some(s.typed.clone());
            if !s.alive() {
                log(&format!(
                    "Tico runner: a browser session stopped ({}); it starts again",
                    s.launched.tail()
                ));
            }
            s.close().await;
            // Release this slot before reserving again, even when all slots were in use.
            mark(&cmd.profile, false);
        }
    }
    if session.is_none() {
        if STOPPING.load(Ordering::SeqCst) {
            return Err(failed("browser_failed", "The browser host is stopping."));
        }
        let exe = launch::chrome()
            .ok_or_else(|| failed("no_chrome", "Google Chrome is not on this computer."))?;

        reserve(slots(), starts(), &cmd.profile).await?;
        if STOPPING.load(Ordering::SeqCst) {
            mark(&cmd.profile, false);
            return Err(failed("browser_failed", "The browser host is stopping."));
        }

        let dir = host.state.join(&cmd.profile);
        // launch clears any orphan lock and reuses the same on-disk profile, including on reset.
        let mut launched = match launch::launch(&exe, &dir.join("profile"), proxy.as_deref()).await
        {
            Ok(launched) => launched,
            Err(e) => {
                mark(&cmd.profile, false);
                return Err(failed("browser_failed", e));
            }
        };
        if STOPPING.load(Ordering::SeqCst) {
            launch::close(&mut launched).await;
            mark(&cmd.profile, false);
            return Err(failed("browser_failed", "The browser host is stopping."));
        }

        log(&format!(
            "Tico runner: Chrome {} started for a website session",
            launched.version
        ));
        let started = Session::start(launched, proxy, dir.join("files")).await;
        match started {
            Ok(mut s) => {
                if STOPPING.load(Ordering::SeqCst) {
                    s.close().await;
                    mark(&cmd.profile, false);
                    return Err(failed("browser_failed", "The browser host is stopping."));
                }
                if let Some(t) = typed {
                    s.typed = t;
                }

                *session = Some(s)
            }
            Err(e) => {
                mark(&cmd.profile, false);
                return Err(e);
            }
        }
    }
    let s = session.as_mut().expect("a session was just started");
    s.follow().await?;
    Ok(s)
}

async fn run(host: &Host, session: &mut Option<Session>, cmd: &Command) -> Done<Answer> {
    let verb = cmd.verb.as_str();
    if matches!(verb, "fill" | "copy") {
        let value = cmd.value.as_deref().unwrap_or("");
        // Hidden before it is used: a page read back, or anything a turn here prints, never shows it.
        let field = cmd.arg("field");
        let code = field == "code";
        if !value.is_empty()
            && (field == "password"
                || code
                || value.chars().count() >= crate::redact::LOGIN_MIN_LENGTH)
        {
            crate::redact::hide_everywhere(value, code);
        }
        if verb == "copy" {
            return fill::copy(value).await.map(|_| Answer::default());
        }
    }
    if verb == "close" {
        close(session, &cmd.profile).await;
        return Ok(Answer::default());
    }
    let s = ready(host, session, cmd).await?;

    if !matches!(verb, "open" | "reset") && !s.opened {
        return Err(failed(
            "session_lost",
            "This browser session was lost; open the website again.",
        ));
    }
    match verb {
        "open" | "reset" => {
            s.open(
                &cmd.arg("url"),
                &cmd.sites,
                verb == "open" && cmd.args["keep"] == true,
            )
            .await
        }
        "read" => s.read().await,
        "click" => s.click(&cmd.arg("ref")).await,
        "type" => {
            s.type_text(
                &cmd.arg("ref"),
                &cmd.arg("text"),
                cmd.args["submit"] == true,
            )
            .await
        }
        "press" | "input_key" => s.press(&cmd.arg("key")).await,
        "scroll" | "input_scroll" => s.scroll(cmd.args["dy"].as_f64().unwrap_or(600.0)).await,
        "back" => s.back().await,
        "screenshot" => s.screenshot().await,
        "download" => s.download().await,
        "upload" => {
            s.upload(&cmd.arg("ref"), &cmd.arg("name"), &cmd.arg("data"))
                .await
        }
        "input_click" => {
            let at = |k: &str| cmd.args[k].as_f64().unwrap_or(-1.0);
            s.input_click(at("x"), at("y")).await
        }
        "input_type" => s.input_type(&cmd.arg("text")).await,
        "fill" => {
            let value = cmd.value.as_deref().unwrap_or("");
            let field = cmd.arg("field");
            let r = cmd.args["ref"].as_str().filter(|r| !r.trim().is_empty());
            // Hidden in this session's reports before it can reach the page, so a fill that stops halfway is
            // covered too.
            if field == "code" {
                s.typed.add_codes(&[value.to_string()]);
            } else if field == "password"
                || value.chars().count() >= crate::redact::LOGIN_MIN_LENGTH
            {
                s.typed.add_login(&[value.to_string()]);
            }
            fill::fill(s, &cmd.sites, &field, r, value)
                .await
                .map(|_| Answer::default())
        }
        _ => Err(failed(
            "bad_request",
            format!(
                "Unknown verb {:?}.",
                verb.chars().take(40).collect::<String>()
            ),
        )),
    }
}

/// The report body for a command's result: no login value in any of it.
fn body(
    done: &Done<Answer>,
    url: Option<String>,
    title: Option<String>,
    scrub: impl Fn(&str) -> String,
) -> Value {
    let mut b = match done {
        Ok(a) => {
            let mut b = json!({"ok": true});
            if let Some(t) = &a.text {
                b["text"] = json!(scrub(t));
            }
            if let Some(i) = &a.image {
                b["image"] = json!(i);
            }
            b
        }
        Err(f) => json!({"ok": false, "error": f.code, "text": scrub(&f.text)}),
    };
    if let Some(u) = url {
        b["url"] = json!(scrub(&u));
    }
    if let Some(t) = title {
        b["title"] = json!(scrub(&t));
    }
    b["signed_in"] = Value::Null;
    b
}

async fn report(host: &Host, cmd: &Command, done: Done<Answer>, session: Option<&mut Session>) {
    let (url, title, session) = match session {
        Some(s) if s.alive() => {
            let (u, t) = s.info().await;
            (Some(u), Some(t), Some(&*s))
        }
        other => (None, None, other.map(|s| &*s)),
    };
    let mut done = done;
    if let Ok(Answer {
        file: Some((name, bytes)),
        ..
    }) = &done
    {
        let path = format!(
            "/api/v2/runner-browser-commands/{}/file?name={}",
            crate::client::quote_plus(&cmd.id),
            crate::client::quote_plus(name)
        );
        let key = format!("browser-file-{}", cmd.id);
        if let Err(e) = host.report.post_raw(&path, bytes.clone(), &key).await {
            log(&format!(
                "Tico runner: a browser download did not reach the hub ({})",
                e.status
            ));
            done = Err(failed("upload_failed", "The file did not reach Tico."));
        }
    }
    let scrub = |text: &str| -> String {
        let own = session.map_or(std::borrow::Cow::Borrowed(text), |s| {
            s.typed.scrub_text(text)
        });
        crate::redact::scrub_log(&own)
    };
    let b = body(&done, url, title, scrub);
    let path = format!(
        "runner-browser-commands/{}/report",
        crate::client::quote_plus(&cmd.id)
    );
    let key = format!("browser-report-{}", cmd.id);
    if let Err(e) = host.report.post(&path, &b, Some(&key)).await {
        log(&format!(
            "Tico runner: a browser command's result did not reach the hub ({} {})",
            e.status, e.code
        ));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn reset_interrupts_a_stalled_report_and_discards_the_old_queue() {
        use tokio::io::{AsyncBufReadExt, BufReader};

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let profile = uuid::Uuid::new_v4().simple().to_string();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let host = Arc::new(Host {
            report: Client::new(&url, "test", 30, 0).unwrap(),
            // A file instead of a state directory prevents a real Chrome launch.
            state: std::env::temp_dir().join(format!("tico-reset-{profile}")),
        });
        std::fs::write(&host.state, []).unwrap();
        let send = |id, verb| dispatch(&host, &json!({"id": id, "verb": verb, "profile": profile}));
        let next_report = || async {
            let (mut peer, _) = listener.accept().await.unwrap();
            let mut line = String::new();
            BufReader::new(&mut peer)
                .read_line(&mut line)
                .await
                .unwrap();
            (peer, line)
        };
        send("first", "close");
        let (_stalled, first) = next_report().await;
        assert!(first.contains("/first/report"));
        send("stale", "read");
        send("fresh", "reset");
        let (_peer, next) = tokio::time::timeout(Duration::from_secs(3), next_report())
            .await
            .unwrap();
        assert!(next.contains("/fresh/report"), "{next}");
        slots().lock().unwrap().remove(&profile);
        std::fs::remove_file(&host.state).unwrap();
    }

    #[tokio::test(flavor = "multi_thread")]
    #[ignore = "requires a local Chrome installation"]
    async fn reset_replaces_live_chrome_and_keeps_the_profile() {
        let profile = uuid::Uuid::new_v4().simple().to_string();
        let site = format!("http://127.0.0.1:{}", super::super::live::serve());
        let host = Host {
            report: Client::new(&site, "test", 30, 0).unwrap(),
            state: std::env::temp_dir().join(format!("tico-reset-{profile}")),
        };
        let (tx, _rx) = mpsc::unbounded_channel();
        slots().lock().unwrap().insert(
            profile.clone(),
            Slot {
                tx,
                reset: watch::Sender::new(()),
                used: Instant::now(),
                open: false,
            },
        );
        let mut cmd = Command::from(&json!({
            "id": "open", "profile": profile, "verb": "open",
            "sites": [site], "args": {"url": format!("{site}/login")}
        }))
        .unwrap();
        let mut session = None;
        run(&host, &mut session, &cmd).await.unwrap();
        let first = session.as_mut().unwrap();
        let child = first.launched.child.id().unwrap();
        first
            .eval("localStorage.setItem('remember', 'saved')", true)
            .await
            .unwrap();
        cmd.verb = "reset".into();
        cmd.args = json!({"url": format!("{site}/")});
        run(&host, &mut session, &cmd).await.unwrap();
        let next = session.as_mut().unwrap();
        assert_ne!(next.launched.child.id().unwrap(), child);
        assert!(next.opened && slots().lock().unwrap()[&profile].open);
        assert_eq!(next.url().await, format!("{site}/"));
        assert_eq!(
            next.eval("localStorage.getItem('remember')", true)
                .await
                .unwrap()["value"],
            "saved"
        );
        close(&mut session, &profile).await;
        assert!(!slots().lock().unwrap().remove(&profile).unwrap().open);
        std::fs::remove_dir_all(&host.state).unwrap();
    }

    #[tokio::test]
    async fn two_starts_at_the_limit_each_reserve_a_different_place() {
        let pool = Arc::new(Mutex::new(HashMap::<String, Slot>::new()));
        let closed = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let mut workers = vec![];
        for n in 0..MOST_OPEN {
            let name = format!("old-{n}");
            let (tx, mut rx) = mpsc::unbounded_channel();
            pool.lock().unwrap().insert(
                name.clone(),
                Slot {
                    tx,
                    reset: watch::Sender::new(()),
                    used: Instant::now() - Duration::from_secs(10),
                    open: true,
                },
            );
            let pool = pool.clone();
            let closed = closed.clone();
            workers.push(tokio::spawn(async move {
                while let Some(Msg::Close(done)) = rx.recv().await {
                    // Both starts reach the limit before the first close can finish without the reservation gate.
                    tokio::task::yield_now().await;
                    pool.lock().unwrap().get_mut(&name).unwrap().open = false;
                    closed.fetch_add(1, Ordering::SeqCst);
                    let _ = done.send(());
                }
            }));
        }
        for name in ["new-a", "new-b"] {
            let (tx, _rx) = mpsc::unbounded_channel();
            pool.lock().unwrap().insert(
                name.into(),
                Slot {
                    tx,
                    reset: watch::Sender::new(()),
                    used: Instant::now(),
                    open: false,
                },
            );
        }
        let gate = AsyncMutex::new(());
        let (a, b) = tokio::time::timeout(Duration::from_secs(3), async {
            tokio::join!(
                reserve(&pool, &gate, "new-a"),
                reserve(&pool, &gate, "new-b")
            )
        })
        .await
        .unwrap();
        a.unwrap();
        b.unwrap();
        {
            let slots = pool.lock().unwrap();
            assert_eq!(slots.values().filter(|s| s.open).count(), MOST_OPEN);
            assert!(slots["new-a"].open && slots["new-b"].open);
        }
        assert_eq!(closed.load(Ordering::SeqCst), 2);
        for worker in workers {
            worker.abort();
            let _ = worker.await;
        }
    }

    #[test]
    fn a_report_carries_the_result_and_never_the_value() {
        let cmd = Command::from(&json!({"id": "bc_1", "account": "c1", "tool": "t1", "verb": "fill",
            "args": {"field": "password"}, "sites": ["acme.example"], "profile": "c1", "value": "pw-canary-9"}))
        .unwrap();
        assert_eq!(
            (cmd.verb.as_str(), cmd.sites.len(), cmd.value.as_deref()),
            ("fill", 1, Some("pw-canary-9"))
        );
        assert!(Command::from(&json!({"verb": "read"})).is_none(), "no id");

        let typed = crate::redact::Redactor::new(&[]);
        typed.add_login(&["pw-canary-9".into()]);
        let scrub = |t: &str| typed.scrub_text(t).into_owned();
        let read: Done<Answer> = Ok(Answer {
            text: Some("[e2] textbox \"Password\" = \"pw-canary-9\"".into()),
            ..Answer::default()
        });
        let b = body(
            &read,
            Some("https://acme.example/?u=pw-canary-9".into()),
            Some("Acme pw-canary-9".into()),
            scrub,
        );
        assert_eq!(b["ok"], true);
        assert_eq!(b["text"], "[e2] textbox \"Password\" = \"••••\"");
        assert_eq!(
            (b["url"].as_str(), b["title"].as_str()),
            (Some("https://acme.example/?u=••••"), Some("Acme ••••"))
        );
        assert!(b["signed_in"].is_null());

        let refused: Done<Answer> = Err(failed(
            "not_on_site",
            "This page is not one of this tool's sites.",
        ));
        let b = body(&refused, None, None, |t: &str| t.to_string());
        assert_eq!(
            (b["ok"].as_bool(), b["error"].as_str()),
            (Some(false), Some("not_on_site"))
        );
        assert!(b.get("url").is_none());
        assert!(b["signed_in"].is_null() && b.get("signed_in").is_some());
        assert!(!b.to_string().contains("pw-canary-9"));
    }

    #[tokio::test]
    async fn shutdown_closes_non_open_slots_and_reserve_aborts_when_stopping() {
        let pool = Arc::new(Mutex::new(HashMap::<String, Slot>::new()));
        let stopping = AtomicBool::new(false);
        let stop_notify = Notify::new();

        // An open slot and one whose worker is still launching Chrome (`open` not yet set): both must be told to close.
        let closed = Arc::new(Mutex::new(Vec::<String>::new()));
        let mut workers = vec![];
        for (name, open) in [("open-slot", true), ("launching-slot", false)] {
            let (tx, mut rx) = mpsc::unbounded_channel();
            pool.lock().unwrap().insert(
                name.into(),
                Slot {
                    tx,
                    reset: watch::Sender::new(()),
                    used: Instant::now(),
                    open,
                },
            );
            let closed = closed.clone();
            let name = name.to_string();
            workers.push(tokio::spawn(async move {
                while let Some(msg) = rx.recv().await {
                    if let Msg::Close(done) = msg {
                        closed.lock().unwrap().push(name);
                        let _ = done.send(());
                        return;
                    }
                }
            }));
        }

        tokio::time::timeout(
            Duration::from_secs(2),
            shutdown_in(&pool, &stopping, &stop_notify),
        )
        .await
        .expect("shutdown must not hang");
        for w in workers {
            tokio::time::timeout(Duration::from_secs(2), w)
                .await
                .expect("every slot, open or not, is sent Close")
                .unwrap();
        }
        let mut got = closed.lock().unwrap().clone();
        got.sort();
        assert_eq!(got, vec!["launching-slot", "open-slot"]);

        // Once stopping, a reservation is refused at once.
        let gate = AsyncMutex::new(());
        let err = reserve_with(&pool, &gate, "launching-slot", &stopping, &stop_notify)
            .await
            .unwrap_err();
        assert_eq!(err.code, "browser_failed");
    }
}
