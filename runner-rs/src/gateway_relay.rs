//! The Tico AI Gateway's key stays with this runner: a turn on a Tico model is given a relay instead.
//!
//! The key is the company's, shared by every bot on a Tico model, and a turn's own commands run beside the harness that
//! makes its model calls: whatever the harness's environment holds, they can read (pi hands its bash tool its whole
//! environment, and `/proc/<pid>/environ` keeps what a process started with). So the server hands the key to this
//! runner alone (`GET runner-gateway-credentials`, with the runner's own token, which a turn never holds) and the turn
//! gets a relay on 127.0.0.1 with a token good for that turn only, in the same two variables (TICOAI_GATEWAY_URL /
//! TICOAI_GATEWAY_KEY). The relay checks the turn's token, then sends the request to the Gateway with the key, and
//! streams the answer back. A redirect is never followed or passed on, and a plain-http Gateway (only ever this
//! computer, `safe_upstream`) is reached directly, never through a proxy.
//!
//! Under isolation (crate::isolation) the turn runs as another user and cannot read this process at all. Without it,
//! the turn's user could read this process and the runner's registration, so a runner without isolation hands a turn
//! no relay: a turn on a Tico model is refused there, and a Tico fallback is left out. The one exception is a Tico
//! cloud machine (crate::cloud_machine), one company's trust group: its turns get the relay as this runner's own user,
//! the key still only in this process (`Separation`). The relay passes on one call only, a model call
//! (`POST /chat/completions`): the key opens nothing else at the Gateway for a turn.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::Value;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Semaphore, SemaphorePermit};

use crate::client::Client;
use crate::env::{Env, Vault};
use crate::util::text_of;

pub use crate::hosts::pi::{
    GATEWAY_DIR_ENV as DIR_ENV, GATEWAY_KEY_ENV as KEY_ENV, GATEWAY_URL_ENV as URL_ENV,
};

/// The relay's path; what follows it goes after the Gateway's base URL.
const PREFIX: &str = "/gateway";
/// The one Gateway route a turn may reach: an OpenAI-chat model call.
const MODEL_CALL: &str = "/chat/completions";
/// Why a turn on a Tico model is refused on a runner that does not run bot code as another user, ending with the code
/// the server reads it by (clients/gateway.py `not_isolated`): the run is not retried, since it would be refused again.
pub const NOT_ISOLATED: &str =
    "Tico models need a runner that runs bots as their own user (Tico's Docker runner). This \
computer can't, so pick another model or move the bot (not_isolated)";
/// A turn on a Tico model whose Gateway key the server did not hand this runner: it cannot start here either.
pub const NO_KEY: &str = "This computer has no Tico AI Gateway key for this turn (not_isolated)";
pub(crate) const MAX_HEAD: usize = 64 * 1024;
const MAX_BODY: usize = 32 * 1024 * 1024;
/// How long a relay waits on a quiet socket, reading or writing, and for a whole request head: a stalled caller is
/// dropped rather than held open for the life of the turn (or of the runner, for crate::tool_relay).
pub(crate) const IDLE: Duration = Duration::from_secs(30);
/// How long a caller may stop reading an answer before it is dropped: one piped into a slow command reads in bursts,
/// with a pause as long as that command's work between them.
const STALL: Duration = Duration::from_secs(10 * 60);
/// The longest a request body may take to arrive, however steadily it trickles in.
pub(crate) const BODY_TIME: Duration = Duration::from_secs(120);
/// Calls one relay serves at once; a call past it is answered 503 at once.
pub(crate) const CALLS: usize = 64;
/// Request bodies this runner's relays (this one and crate::tool_relay) hold at once, in KiB, as in crate::model_exit.
static BODY_BUDGET: Semaphore = Semaphore::const_new(256 * 1024);
/// How long a body waits for room in BODY_BUDGET before its call is answered 503.
const BUDGET_WAIT: Duration = Duration::from_secs(5);
/// HQ keeps a rotated key for 24 hours. End this attempt before then, leaving one model call's 90-second budget.
const MAX_RUN_SECONDS: u64 = 24 * 60 * 60 - 90;
/// The bot's opaque id for the Gateway's ledger (clients/gateway.py BOT_HEADER): the relay's, never the turn's.
const BOT_HEADER: &str = "x-tico-bot";
/// The server hands the bot id under this name, beside the key and URL (backend/gateway_connection.py RUN_BOT_ENV).
const BOT_ENV: &str = "TICOAI_GATEWAY_BOT";
/// Request headers never passed on: the turn's token, the bot id it could name itself, and what belongs to this
/// connection only, and the harness's user agent (the relay sends Tico's own).
const DROP_REQUEST: &[&str] = &[
    "authorization",
    BOT_HEADER,
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "proxy-authorization",
    "proxy-connection",
    "keep-alive",
    "te",
    "upgrade",
    "expect",
    "trailer",
    "user-agent",
];
/// Response headers never passed back: the relay's answer ends when it closes the connection.
const DROP_RESPONSE: &[&str] = &[
    "connection",
    "keep-alive",
    "transfer-encoding",
    "content-length",
    "proxy-authenticate",
    "trailer",
    "upgrade",
    "te",
];

/// A running relay for one turn. Dropping it (with the turn's vault) stops it and every call still open on it, and
/// removes the turn's own pi configuration directory (`dir`). A pi kept between turns keeps its relay (hosts/pi.rs
/// Held), paused while no turn runs and resumed with the next attempt's key.
pub struct Relay {
    pub url: String,
    pub token: String,
    pub dir: Option<std::path::PathBuf>,
    deadline: Instant,
    retry_at: Arc<AtomicU64>,
    shared: Arc<Shared>,
    pausing: tokio::sync::mpsc::UnboundedSender<tokio::sync::oneshot::Sender<()>>,
    shutdown: Option<tokio::sync::oneshot::Sender<()>>,
    task: tokio::task::JoinHandle<()>,
}

impl Relay {
    pub async fn stop(&mut self) {
        if let Some(stop) = self.shutdown.take() {
            let _ = stop.send(());
        }
        let _ = (&mut self.task).await;
    }

    /// No turn is running: every call is refused from now on, and every call still open has ended when this returns.
    pub async fn pause(&self) {
        let (done, ended) = tokio::sync::oneshot::channel();
        if self.pausing.send(done).is_ok() {
            let _ = ended.await;
        }
    }

    /// The next attempt's turn: calls pass again, with its key and bot id and a deadline from now. False when its
    /// Gateway is not the one this relay sends to, which takes a relay of its own. A relay is kept only with one
    /// conversation's pi (the pool key: owner bot and conversation), so a process left from that conversation's earlier
    /// turn could call again under the same bot.
    pub fn resume(&mut self, upstream: &str, key: String, bot: Option<String>) -> bool {
        if safe_upstream(upstream).as_deref() != Some(self.shared.base.as_str()) {
            return false;
        }
        *self.shared.key.lock().unwrap_or_else(|p| p.into_inner()) = (key, bot);
        self.deadline = Instant::now() + Duration::from_secs(MAX_RUN_SECONDS);
        self.retry_at.store(0, Ordering::SeqCst);
        self.shared.active.store(true, Ordering::SeqCst);
        true
    }
    /// The Gateway's Retry-After, including a reset that passed while the harness was finishing.
    pub fn limit_reset(&self) -> Option<String> {
        let at = self.retry_at.load(Ordering::SeqCst);
        (at != 0).then(|| {
            text_of(&crate::util::iso(&serde_json::json!(
                (at as f64).max(crate::util::epoch_s() + 1.0)
            )))
        })
    }

    /// Every harness in this attempt shares the deadline from when its key was pinned. A fallback never resets it.
    pub fn limit(&self, requested: Instant) -> Instant {
        requested.min(self.deadline)
    }
}

impl Drop for Relay {
    fn drop(&mut self) {
        self.shared.active.store(false, Ordering::SeqCst);
        self.task.abort();
        if let Some(dir) = &self.dir {
            let _ = std::fs::remove_dir_all(dir);
        }
    }
}

/// The fallback `hop`, unless it is a Tico model and this turn has no relay (a runner without isolation, or no key):
/// such a hop could only fail, and the primary's own outcome is the truer one.
pub fn admit(hop: Option<crate::fallback::Hop>, relayed: bool) -> Option<crate::fallback::Hop> {
    hop.filter(|h| relayed || !crate::hosts::pi::is_gateway(Some(&h.model)))
}

struct Shared {
    client: reqwest::Client,
    base: String,
    /// The Gateway's key and the bot's id, the latest attempt's (Relay::resume).
    key: std::sync::Mutex<(String, Option<String>)>,
    token: String,
    retry_at: Arc<AtomicU64>,
    /// Whether a turn is running: between a kept pi's turns the relay passes on nothing (Relay::pause).
    active: std::sync::atomic::AtomicBool,
}

/// `url` without a trailing slash, when the key may go there: https, or plain http only to this computer named
/// exactly, with no user, password, query or fragment. The server checks the same (clients/gateway.py `safe_base`).
pub fn safe_upstream(url: &str) -> Option<String> {
    let base = url.trim().trim_end_matches('/');
    if base
        .chars()
        .any(|c| c.is_whitespace() || c.is_control() || matches!(c, '\\' | '@' | '?' | '#'))
    {
        return None;
    }
    let parsed = url::Url::parse(base).ok()?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return None;
    }
    let host = parsed.host_str().unwrap_or_default().to_ascii_lowercase();
    let allowed = match parsed.scheme() {
        "https" => !host.is_empty(),
        "http" => matches!(host.as_str(), "localhost" | "127.0.0.1" | "[::1]"),
        _ => false,
    };
    allowed.then(|| base.to_string())
}

/// The Gateway's key, URL and the bot's opaque id (when the server has one) for attempt `aid`, from the server with the
/// runner's token, or None when the run gets none.
pub async fn credentials(
    client: &Client,
    aid: &str,
) -> Result<Option<(String, String, Option<String>)>, String> {
    let got = client
        .get_query(
            "runner-gateway-credentials",
            &[("attempt", aid.to_string())],
        )
        .await
        .map_err(|e| format!("runner-gateway-credentials: {}", e.detail))?;
    let items = got["credentials"].as_array().cloned().unwrap_or_default();
    let of = |env: &str| {
        items
            .iter()
            .find(|i| i["env"].as_str() == Some(env))
            .map(|i| text_of(&i["value"]))
    };
    let bot = of(BOT_ENV).filter(|b| {
        b.starts_with("gb_")
            && b.len() <= 64
            && b.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    });
    Ok(match (of(KEY_ENV), of(URL_ENV)) {
        (Some(key), Some(url)) if !key.is_empty() && !url.is_empty() => Some((key, url, bot)),
        _ => None,
    })
}

/// How this runner keeps a turn on a Tico model from the Gateway key, and so whether it runs one at all.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Separation {
    /// Bot code runs as another user (crate::isolation): each such turn gets a leased user of its own and the relay.
    Isolated,
    /// A Tico cloud machine (crate::cloud_machine): one company's bots, all as this runner's user. The turn gets the
    /// relay with no lease; the key stays in this process, which the company's own bots could read.
    TrustGroup,
    /// Neither: no relay, so a turn on a Tico model is refused and a Tico fallback left out.
    NoRelay,
}

pub fn separation() -> Separation {
    separation_of(
        crate::isolation::enabled(),
        crate::cloud_machine::detected(),
    )
}

fn separation_of(isolated: bool, cloud_machine: bool) -> Separation {
    if isolated {
        Separation::Isolated
    } else if cloud_machine {
        Separation::TrustGroup
    } else {
        Separation::NoRelay
    }
}

/// Whether this runner runs turns on a Tico model (and so wants the company's Gateway harness installed).
pub fn runs_gateway() -> bool {
    separation() != Separation::NoRelay
}

/// Where the turn of attempt `aid` keeps the pi configuration that names its relay when it has no leased user's
/// directory (`Separation::TrustGroup`): one directory per attempt, removed with the relay, since every turn of every
/// bot shares the workspace and two turns starting together would otherwise overwrite each other's relay URL.
fn turn_dir(env: &Env, aid: &str) -> std::path::PathBuf {
    let root = env
        .get("HUB_WORKSPACE")
        .filter(|w| !w.is_empty())
        .cloned()
        .unwrap_or_else(|| ".".into());
    let name: String = aid
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-')
        .collect();
    std::path::PathBuf::from(root)
        .join("runtime")
        .join("pi-gateway")
        .join(if name.is_empty() { "turn".into() } else { name })
}

/// At the runner's start, before any turn: no relay runs yet, so each turn's pi configuration left by a runner that
/// was killed mid-turn (its relay URL and token name nothing now) goes. Under `projects_dir`, like `turn_dir`.
pub fn sweep(projects_dir: &std::path::Path) {
    let _ = std::fs::remove_dir_all(projects_dir.join("runtime").join("pi-gateway"));
}

/// Whether a claimed attempt may call the Gateway (the server's `gateway` flag on the claim).
pub fn wanted(attempt: &Value) -> bool {
    crate::util::truthy(attempt.get("gateway"))
}

/// Give a turn on a Tico model its relay: the relay's URL and the turn's own token in `env`, in place of anything else
/// by those names; the key itself only in `vault` (to scrub from what the turn says, and to stop the relay with it).
/// `separation` is how this runner keeps the turn from the key (`separation()`): with `NoRelay` there is no relay, so a
/// turn whose own model is a Tico model is refused, and one with only a Tico fallback runs without it. A turn calls
/// `hand_to_turn_with`, with the answer `prefetch` asked for beside its other preparation.
#[cfg(test)]
pub async fn hand_to_turn(
    client: &Client,
    attempt: &Value,
    env: &mut Env,
    vault: &mut Vault,
    separation: Separation,
) -> Result<(), String> {
    hand_to_turn_with(client, attempt, env, vault, separation, None).await
}

/// The Gateway credentials `hand_to_turn` would ask for, asked ahead so the ask runs beside a turn's other
/// preparation: None when it would not ask (no Gateway, or no relay on this runner).
pub async fn prefetch(client: &Client, attempt: &Value, separation: Separation) -> Option<Pinned> {
    if !wanted(attempt) || separation == Separation::NoRelay {
        return None;
    }
    Some(credentials(client, &text_of(&attempt["id"])).await)
}

/// What `credentials` answers: the key, the Gateway's URL and its bot id, or None when the server pinned none.
pub type Pinned = Result<Option<(String, String, Option<String>)>, String>;

/// `hand_to_turn` with the answer `prefetch` got, when it asked.
pub async fn hand_to_turn_with(
    client: &Client,
    attempt: &Value,
    env: &mut Env,
    vault: &mut Vault,
    separation: Separation,
    prefetched: Option<Pinned>,
) -> Result<(), String> {
    if !wanted(attempt) {
        return Ok(());
    }
    env.remove(KEY_ENV);
    env.remove(URL_ENV);
    env.remove(DIR_ENV);
    if separation == Separation::NoRelay {
        if crate::hosts::pi::is_gateway(attempt["config"]["model"].as_str()) {
            return Err(NOT_ISOLATED.into());
        }
        crate::util::log(&format!(
            "{}: no Tico fallback here: {NOT_ISOLATED}",
            text_of(&attempt["id"])
        ));
        return Ok(());
    }
    // The key first: a Gateway turn without one is settled unstarted (`not_isolated`, from its error event), and
    // its leased user goes back to the pool unused.
    // A lease taken for a Gateway turn goes back early; one taken because the harness runs as its own user
    // (`isolated_user`) stays with the turn, which returns it at cleanup.
    let gateway = crate::hosts::pi::is_gateway(attempt["config"]["model"].as_str());
    let asked = match prefetched {
        Some(answer) => answer,
        None => credentials(client, &text_of(&attempt["id"])).await,
    };
    let pinned = match asked {
        Ok(pinned) => pinned,
        Err(e) => {
            if gateway {
                give_back(vault).await;
            }
            return Err(e);
        }
    };
    let Some((key, url, bot)) = pinned else {
        if !gateway {
            return Ok(());
        }
        give_back(vault).await;
        return Err(NO_KEY.into());
    };
    // A kept pi's relay and user (hosts/pi.rs Pool::reclaim): the same relay URL and token, with this attempt's key.
    // In a trust group the relay alone, with the configuration directory it was started with.
    if let Some(relay) = vault.relay.as_mut() {
        let dir = match &vault.turn_user {
            Some(user) => Some(user.dir.join("pi")),
            None if separation == Separation::TrustGroup => relay.dir.clone(),
            None => None,
        };
        if let Some(dir) = dir.filter(|_| relay.resume(&url, key.clone(), bot.clone())) {
            vault.values.push(key);
            let relay = vault.relay.take().unwrap();
            attach(relay, dir, env, vault);
            return Ok(());
        }
        if let Some(mut old) = vault.relay.take() {
            old.stop().await;
        }
    }
    if separation == Separation::TrustGroup {
        // One company's bots, all as this runner's user (crate::cloud_machine): no lease. The key stays here; the turn
        // gets the relay, and its pi configuration a directory of its own, removed with the relay.
        vault.values.push(key.clone());
        let mut relay = start_for_user(&url, key, bot, None).await?;
        let dir = turn_dir(env, &text_of(&attempt["id"]));
        relay.dir = Some(dir.clone());
        attach(relay, dir, env, vault);
        return Ok(());
    }
    let user = match vault
        .turn_user
        .take()
        .map(Ok)
        .unwrap_or_else(crate::turn_users::Lease::take)
    {
        Ok(user) => user,
        Err(e) if !crate::hosts::pi::is_gateway(attempt["config"]["model"].as_str()) => {
            crate::util::log(&format!(
                "Tico runner: no Tico fallback for this attempt: {e}"
            ));
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    vault.values.push(key.clone());
    let relay = match start_for_user(&url, key, bot, Some(user.uid)).await {
        Ok(relay) => relay,
        Err(e) => {
            vault.turn_user = Some(user);
            give_back(vault).await;
            return Err(e);
        }
    };
    attach(relay, user.dir.join("pi"), env, vault);
    vault.turn_user = Some(user);
    Ok(())
}

/// Return the relay and leased user of a turn that will not start, as a kept pi's are: the user's cleanup walks whole
/// trees, so it never runs on the runtime's own threads.
async fn give_back(vault: &mut Vault) {
    crate::hosts::pi::Held {
        user: vault.turn_user.take(),
        relay: vault.relay.take(),
    }
    .end()
    .await;
}

fn attach(relay: Relay, dir: std::path::PathBuf, env: &mut Env, vault: &mut Vault) {
    env.insert(URL_ENV.into(), relay.url.clone());
    env.insert(KEY_ENV.into(), relay.token.clone());
    env.insert(DIR_ENV.into(), dir.display().to_string());
    vault.values.push(relay.token.clone());
    vault.relay = Some(relay);
}

/// The agent every call to the Gateway carries: Cloudflare in front of Tico HQ refuses a library's default agent
/// before the call reaches the Gateway, and a harness's own agent (pi's) is not one Tico controls.
pub fn user_agent() -> String {
    format!("Tico-Client/{}", crate::runner::RUNNER_VERSION)
}

/// Start a relay to the Gateway at `upstream` with `key`, naming the turn's bot by `bot` on every call.
#[cfg(test)]
pub async fn start(upstream: &str, key: String, bot: Option<String>) -> Result<Relay, String> {
    start_for_user(upstream, key, bot, None).await
}

async fn start_for_user(
    upstream: &str,
    key: String,
    bot: Option<String>,
    uid: Option<u32>,
) -> Result<Relay, String> {
    let deadline = Instant::now() + Duration::from_secs(MAX_RUN_SECONDS);
    let base =
        safe_upstream(upstream).ok_or("the Gateway URL is neither https nor this computer")?;
    let local = base.starts_with("http://");
    let mut builder = crate::tls::http_builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(30))
        .user_agent(user_agent());
    if local {
        builder = builder.no_proxy();
    }
    let client = builder.build().map_err(|e| e.to_string())?;
    let listener = TcpListener::bind(("127.0.0.1", 0))
        .await
        .map_err(|e| e.to_string())?;
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();
    let token = turn_token();
    let retry_at = Arc::new(AtomicU64::new(0));
    let shared = Arc::new(Shared {
        client,
        base,
        key: std::sync::Mutex::new((key, bot)),
        token: token.clone(),
        retry_at: retry_at.clone(),
        active: true.into(),
    });
    let (shutdown, mut stopping) = tokio::sync::oneshot::channel();
    let (pausing, mut pauses) =
        tokio::sync::mpsc::unbounded_channel::<tokio::sync::oneshot::Sender<()>>();
    let kept = shared.clone();
    let task = tokio::spawn(async move {
        let shared = kept;
        let mut calls = tokio::task::JoinSet::new();
        loop {
            tokio::select! {
                _ = &mut stopping => break,
                Some(done) = pauses.recv() => {
                    // Calls accepted from here on are refused; the ones open now end.
                    shared.active.store(false, Ordering::SeqCst);
                    calls.abort_all();
                    while calls.join_next().await.is_some() {}
                    let _ = done.send(());
                }
                accepted = listener.accept() => match accepted {
                    Ok((socket, _)) => {
                        if calls.len() >= CALLS {
                            let mut socket = socket;
                            tokio::spawn(async move { let _ = answer(&mut socket, 503, "This relay is serving too many calls").await; });
                            continue;
                        }
                        if let Some(uid) = uid {
                            if !peer_is(&socket, uid) { continue; }
                        }
                        let shared = shared.clone();
                        calls.spawn(async move { let _ = serve(socket, &shared).await; });
                    }
                    Err(_) => tokio::time::sleep(Duration::from_millis(50)).await,
                },
                Some(_) = calls.join_next(), if !calls.is_empty() => {}
            }
        }
        drop(listener);
        calls.abort_all();
        while calls.join_next().await.is_some() {}
    });
    Ok(Relay {
        url: format!("http://127.0.0.1:{port}{PREFIX}"),
        token,
        dir: None,
        deadline,
        retry_at,
        shared,
        pausing,
        shutdown: Some(shutdown),
        task,
    })
}

/// Match the client's reverse four-tuple, rather than the accepted (supervisor-owned) socket.
/// Failure to read or match /proc denies access before any bearer token is consumed.
pub(crate) fn peer_is(socket: &TcpStream, uid: u32) -> bool {
    let (Ok(local), Ok(peer)) = (socket.local_addr(), socket.peer_addr()) else {
        return false;
    };
    let encode = |address: std::net::SocketAddr| -> Option<String> {
        let std::net::IpAddr::V4(ip) = address.ip() else {
            return None;
        };
        Some(format!(
            "{:08X}:{:04X}",
            u32::from_le_bytes(ip.octets()),
            address.port()
        ))
    };
    let (Some(local), Some(peer)) = (encode(local), encode(peer)) else {
        return false;
    };
    std::fs::read_to_string("/proc/net/tcp")
        .ok()
        .is_some_and(|table| peer_in_table(&table, &peer, &local, uid))
}

fn peer_in_table(table: &str, peer: &str, local: &str, uid: u32) -> bool {
    table.lines().skip(1).any(|line| {
        let fields: Vec<_> = line.split_whitespace().collect();
        fields.len() > 7
            && fields[1] == peer
            && fields[2] == local
            && fields[3] == "01"
            && fields[7].parse::<u32>() == Ok(uid)
    })
}

pub(crate) fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// Room for a `bytes`-long body in the relays' shared budget, held until the permit drops; None when there is none
/// within BUDGET_WAIT.
pub(crate) async fn reserve(bytes: usize) -> Option<SemaphorePermit<'static>> {
    let kib = u32::try_from(bytes.div_ceil(1024)).ok()?;
    tokio::time::timeout(BUDGET_WAIT, BODY_BUDGET.acquire_many(kib))
        .await
        .ok()?
        .ok()
}

fn timed_out() -> std::io::Error {
    std::io::ErrorKind::TimedOut.into()
}

/// More bytes from `socket` onto `buf`, waiting at most IDLE: 0 at its end.
pub(crate) async fn read_some(socket: &mut TcpStream, buf: &mut Vec<u8>) -> std::io::Result<usize> {
    let mut chunk = [0u8; 8192];
    let n = tokio::time::timeout(IDLE, socket.read(&mut chunk))
        .await
        .map_err(|_| timed_out())??;
    buf.extend_from_slice(&chunk[..n]);
    Ok(n)
}

/// `bytes` written to `socket`, waiting at most IDLE for a caller that stopped reading.
pub(crate) async fn write(socket: &mut TcpStream, bytes: &[u8]) -> std::io::Result<()> {
    tokio::time::timeout(IDLE, socket.write_all(bytes))
        .await
        .map_err(|_| timed_out())?
}

/// A piece of an answer's body written to `socket`, waiting at most STALL for a caller that stopped reading.
pub(crate) async fn write_piece(socket: &mut TcpStream, bytes: &[u8]) -> std::io::Result<()> {
    tokio::time::timeout(STALL, socket.write_all(bytes))
        .await
        .map_err(|_| timed_out())?
}

/// An answer's body passed to `socket` as it comes; Err when either side ends it early. An answer handed on without its
/// length ends where the connection closes, so a cut one is reset instead: closed cleanly, the caller would take what it
/// got (half a reply, half an export) as the whole.
pub(crate) async fn pass_on(
    socket: &mut TcpStream,
    response: &mut reqwest::Response,
) -> std::io::Result<()> {
    let passed = async {
        while let Some(bytes) = response.chunk().await.map_err(std::io::Error::other)? {
            write_piece(socket, &bytes).await?;
        }
        Ok::<_, std::io::Error>(())
    }
    .await;
    if passed.is_err() {
        let _ = socket.set_zero_linger();
    }
    passed
}

pub(crate) enum Head {
    /// The head ends at this index of the buffer (its blank line follows).
    Ends(usize),
    Closed,
    TooLarge,
}

/// A request head read onto `buf` within IDLE, each read scanned only where the blank line could newly end.
pub(crate) async fn read_head(socket: &mut TcpStream, buf: &mut Vec<u8>) -> std::io::Result<Head> {
    tokio::time::timeout(IDLE, async {
        let mut from = 0;
        loop {
            if let Some(i) = find(&buf[from..], b"\r\n\r\n") {
                return Ok(Head::Ends(from + i));
            }
            if buf.len() > MAX_HEAD {
                return Ok(Head::TooLarge);
            }
            from = buf.len().saturating_sub(3);
            if read_some(socket, buf).await? == 0 {
                return Ok(Head::Closed);
            }
        }
    })
    .await
    .map_err(|_| timed_out())?
}

/// The same answer however much of `given` matches `expected`.
pub(crate) fn same(given: &str, expected: &str) -> bool {
    let (a, b) = (given.as_bytes(), expected.as_bytes());
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

pub(crate) fn turn_token() -> String {
    format!(
        "tico-relay-{}{}",
        uuid::Uuid::new_v4().simple(),
        uuid::Uuid::new_v4().simple()
    )
}

async fn answer(socket: &mut TcpStream, status: u16, message: &str) -> std::io::Result<()> {
    let body = serde_json::json!({"error": {"message": message, "type": "tico_relay"}}).to_string();
    let reason = reqwest::StatusCode::from_u16(status)
        .ok()
        .and_then(|s| s.canonical_reason())
        .unwrap_or("");
    let head = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    write(socket, head.as_bytes()).await?;
    write(socket, body.as_bytes()).await?;
    socket.shutdown().await
}

/// One call: read the turn's request, check its token, send it on with the key, and stream the answer back.
async fn serve(mut socket: TcpStream, s: &Shared) -> std::io::Result<()> {
    let mut buf: Vec<u8> = Vec::with_capacity(8192);
    let end = match read_head(&mut socket, &mut buf).await? {
        Head::Ends(i) => i,
        Head::Closed => return Ok(()),
        Head::TooLarge => return answer(&mut socket, 431, "Request head too large").await,
    };
    let head = String::from_utf8_lossy(&buf[..end]).to_string();
    let mut lines = head.split("\r\n");
    let mut first = lines.next().unwrap_or_default().split(' ');
    let (method, target) = (
        first.next().unwrap_or_default().to_string(),
        first.next().unwrap_or_default().to_string(),
    );
    let headers: Vec<(String, String)> = lines
        .filter_map(|l| l.split_once(':'))
        .map(|(k, v)| (k.trim().to_ascii_lowercase(), v.trim().to_string()))
        .collect();
    let header = |name: &str| {
        headers
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    };
    let given = header("authorization")
        .and_then(|v| v.strip_prefix("Bearer "))
        .unwrap_or_default();
    if !same(given, &s.token) {
        return answer(&mut socket, 401, "This relay serves its own turn only").await;
    }
    if !s.active.load(Ordering::SeqCst) {
        return answer(&mut socket, 503, "No turn is running on this relay").await;
    }
    if target.strip_prefix(PREFIX) != Some(MODEL_CALL) {
        return answer(&mut socket, 404, "This relay passes on model calls only").await;
    }
    if method != "POST" {
        return answer(&mut socket, 405, "Model calls are POST").await;
    }
    if header("transfer-encoding").is_some() {
        return answer(&mut socket, 411, "Send the body with a Content-Length").await;
    }
    let Ok(length) = header("content-length").unwrap_or("0").parse::<usize>() else {
        return answer(&mut socket, 400, "Bad Content-Length").await;
    };
    if length > MAX_BODY {
        return answer(&mut socket, 413, "Request too large").await;
    }
    let Some(room) = reserve(length).await else {
        return answer(
            &mut socket,
            503,
            "This computer is relaying too much at once",
        )
        .await;
    };
    let mut body = buf[end + 4..].to_vec();
    drop(buf);
    let read = tokio::time::timeout(BODY_TIME, async {
        while body.len() < length {
            if read_some(&mut socket, &mut body).await? == 0 {
                return Ok(false);
            }
        }
        Ok::<_, std::io::Error>(true)
    })
    .await;
    match read {
        Ok(Ok(true)) => {}
        Ok(Ok(false)) => return Ok(()),
        Ok(Err(e)) => return Err(e),
        Err(_) => return answer(&mut socket, 408, "The request body took too long").await,
    }
    body.truncate(length);
    let (key, bot) = s.key.lock().unwrap_or_else(|p| p.into_inner()).clone();
    let mut request = s
        .client
        .post(format!("{}{MODEL_CALL}", s.base))
        .bearer_auth(&key)
        .body(body);
    for (k, v) in &headers {
        if !DROP_REQUEST.contains(&k.as_str()) {
            request = request.header(k.as_str(), v.as_str());
        }
    }
    if let Some(bot) = &bot {
        request = request.header(BOT_HEADER, bot.as_str());
    }
    let sent = request.send().await;
    // The body is sent: the room it held is free while the answer streams.
    drop(room);
    let mut response = match sent {
        Ok(r) => r,
        Err(_) => return answer(&mut socket, 502, "The Tico AI Gateway did not answer").await,
    };
    let status = response.status();
    let wait = response
        .headers()
        .get(reqwest::header::RETRY_AFTER)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|s| *s <= 7 * 24 * 60 * 60);
    let at = if status.as_u16() == 429 {
        wait.map(|s| (crate::util::epoch_s() + s.max(1) as f64).ceil() as u64)
            .unwrap_or(0)
    } else {
        0
    };
    s.retry_at.store(at, Ordering::SeqCst);
    if status.is_redirection() {
        // The key's request went only where it was meant to; a redirect is not followed, and not handed on either.
        return answer(
            &mut socket,
            502,
            "The Tico AI Gateway answered with a redirect",
        )
        .await;
    }
    let mut head = format!(
        "HTTP/1.1 {} {}\r\n",
        status.as_u16(),
        status.canonical_reason().unwrap_or("")
    );
    for (k, v) in response.headers() {
        if !DROP_RESPONSE.contains(&k.as_str()) {
            if let Ok(v) = v.to_str() {
                head.push_str(&format!("{k}: {v}\r\n"));
            }
        }
    }
    head.push_str("Connection: close\r\n\r\n");
    write(&mut socket, head.as_bytes()).await?;
    pass_on(&mut socket, &mut response).await?;
    socket.shutdown().await
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_start_removes_turn_configurations_left_by_a_killed_runner() {
        let ws =
            std::env::temp_dir().join(format!("tico-gw-sweep-{}", uuid::Uuid::new_v4().simple()));
        let left = ws.join("runtime/pi-gateway/att-1");
        std::fs::create_dir_all(&left).unwrap();
        std::fs::write(left.join("models.json"), "{}").unwrap();
        std::fs::create_dir_all(ws.join("runtime/other")).unwrap();
        sweep(&ws);
        assert!(!ws.join("runtime/pi-gateway").exists());
        assert!(ws.join("runtime/other").exists());
        let _ = std::fs::remove_dir_all(&ws);
    }

    use super::*;
    use std::sync::Mutex;

    /// A caller and the relay's end of its connection.
    async fn connected() -> (TcpStream, TcpStream) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let caller = TcpStream::connect(listener.local_addr().unwrap())
            .await
            .unwrap();
        let (socket, _) = listener.accept().await.unwrap();
        (caller, socket)
    }

    #[tokio::test(start_paused = true)]
    async fn a_head_split_across_reads_is_found_and_a_stalled_one_times_out() {
        let (mut caller, mut socket) = connected().await;
        let writer = tokio::spawn(async move {
            caller
                .write_all(b"POST /gateway/chat/completions HTTP/1.1\r\nA: b\r\n\r")
                .await
                .unwrap();
            tokio::time::sleep(Duration::from_secs(1)).await;
            caller.write_all(b"\nbody").await.unwrap();
            caller
        });
        let mut buf = vec![];
        let Head::Ends(end) = read_head(&mut socket, &mut buf).await.unwrap() else {
            panic!("no head");
        };
        assert_eq!(&buf[end..end + 4], b"\r\n\r\n");
        let _caller = writer.await.unwrap();
        // A caller that sends part of a head and then nothing is dropped once IDLE passes, not held open.
        let (mut caller, mut socket) = connected().await;
        caller
            .write_all(b"POST /gateway/chat/completions HTTP/1.1\r\n")
            .await
            .unwrap();
        let mut buf = vec![];
        let err = read_head(&mut socket, &mut buf).await.err().unwrap();
        assert_eq!(err.kind(), std::io::ErrorKind::TimedOut);
        // So is one that stops reading the answer.
        let big = vec![b'x'; 1 << 20];
        let err = loop {
            if let Err(e) = write(&mut socket, &big).await {
                break e;
            }
        };
        assert_eq!(err.kind(), std::io::ErrorKind::TimedOut);
    }

    #[tokio::test(start_paused = true)]
    async fn a_caller_that_reads_an_answer_in_bursts_gets_it_whole() {
        let (mut caller, mut socket) = connected().await;
        let reader = tokio::spawn(async move {
            tokio::time::sleep(IDLE * 4).await;
            // The rest moves in real time, so the clock never jumps to STALL while bytes are on their way.
            tokio::time::resume();
            let mut got = vec![];
            caller.read_to_end(&mut got).await.unwrap();
            got.len()
        });
        let big = vec![b'x'; 32 << 20];
        write_piece(&mut socket, &big).await.unwrap();
        drop(socket);
        assert_eq!(reader.await.unwrap(), big.len());
    }

    #[tokio::test(start_paused = true)]
    async fn a_body_past_the_shared_budget_is_refused() {
        assert!(reserve(1024).await.is_some());
        assert!(reserve(257 * 1024 * 1024).await.is_none());
    }

    #[tokio::test]
    async fn primary_and_fallback_share_one_deadline_inside_the_rotation_grace() {
        let before = Instant::now();
        let relay = start(
            "http://127.0.0.1:9/v1/gateway",
            "synthetic-key".into(),
            None,
        )
        .await
        .unwrap();
        let contract: Value = serde_json::from_str(include_str!(
            "../../backend/tests/fixtures/gateway_enroll_contract.json"
        ))
        .unwrap();
        let grace = contract["grace_seconds"].as_u64().unwrap();
        assert_eq!(grace, 24 * 60 * 60);
        let ordinary = before + Duration::from_secs(3600);
        assert_eq!(
            relay.limit(ordinary),
            ordinary,
            "a normal turn keeps its own shorter limit"
        );
        let requested = before + Duration::from_secs(2 * grace);
        let primary = relay.limit(requested);
        assert!(primary < before + Duration::from_secs(grace));
        assert!(primary >= before + Duration::from_secs(grace - 90));
        // A later harness asks for a fresh run limit; it still cannot move the key's original deadline.
        assert_eq!(relay.limit(requested + Duration::from_secs(3600)), primary);
    }

    /// A fake Gateway on 127.0.0.1: keeps each request's head and body, answers with `reply` (raw bytes).
    async fn upstream(reply: Vec<u8>) -> (String, Arc<Mutex<Vec<String>>>) {
        upstream_with(Arc::new(move |_: &str| reply.clone())).await
    }

    /// The Gateway behind its edge, which answers 403 to any user agent but Tico's before the Gateway sees the call.
    async fn behind_the_edge(reply: Vec<u8>) -> (String, Arc<Mutex<Vec<String>>>) {
        upstream_with(Arc::new(move |request: &str| {
            let tico = request.lines().any(|l| {
                l.to_ascii_lowercase()
                    .starts_with("user-agent: tico-client/")
            });
            if tico {
                reply.clone()
            } else {
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n".to_vec()
            }
        }))
        .await
    }

    /// `upstream`, answering each request with `reply_to(request)`.
    async fn upstream_with(
        reply_to: Arc<dyn Fn(&str) -> Vec<u8> + Send + Sync>,
    ) -> (String, Arc<Mutex<Vec<String>>>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let seen = Arc::new(Mutex::new(vec![]));
        let kept = seen.clone();
        tokio::spawn(async move {
            loop {
                let Ok((mut socket, _)) = listener.accept().await else {
                    return;
                };
                let mut buf = vec![0u8; 1 << 20];
                let mut got = 0;
                loop {
                    let n = socket.read(&mut buf[got..]).await.unwrap_or(0);
                    got += n;
                    let text = String::from_utf8_lossy(&buf[..got]).to_string();
                    let complete = text.find("\r\n\r\n").is_some_and(|i| {
                        let len = text[..i]
                            .lines()
                            .find_map(|l| {
                                l.to_ascii_lowercase()
                                    .strip_prefix("content-length:")
                                    .map(|v| v.trim().parse::<usize>().unwrap_or(0))
                            })
                            .unwrap_or(0);
                        got >= i + 4 + len
                    });
                    if n == 0 || complete {
                        break;
                    }
                }
                let request = String::from_utf8_lossy(&buf[..got]).to_string();
                let reply = reply_to(&request);
                kept.lock().unwrap().push(request);
                let _ = socket.write_all(&reply).await;
                let _ = socket.shutdown().await;
            }
        });
        (format!("http://127.0.0.1:{port}/v1/gateway"), seen)
    }

    async fn call(relay: &Relay, token: &str, path: &str, body: &str) -> String {
        send(relay, "POST", token, path, body).await
    }

    async fn send(relay: &Relay, method: &str, token: &str, path: &str, body: &str) -> String {
        let mut socket = TcpStream::connect(
            relay
                .url
                .trim_start_matches("http://")
                .split('/')
                .next()
                .unwrap(),
        )
        .await
        .unwrap();
        let request = format!(
            "{method} {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\nContent-Type: application/json\r\nUser-Agent: OpenAI/JS 5.8.2\r\nX-Kept: yes\r\nX-Tico-Bot: gb_forged\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        );
        socket.write_all(request.as_bytes()).await.unwrap();
        let mut out = String::new();
        socket.read_to_string(&mut out).await.unwrap();
        out
    }

    const KEY: &str = "tgw-synthetic-fixture-key-0042";
    const SSE: &[u8] = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n10\r\ndata: {\"a\": 1}\n\n\r\n0\r\n\r\n";

    #[tokio::test]
    async fn gateway_retry_after_reaches_the_turn_without_inventing_an_hour() {
        for (status, header, seconds) in [
            (429, "42", Some(42)),
            (429, "3600", Some(3600)),
            (429, "99999999999999999999", None),
            (200, "42", None),
        ] {
            let body = r#"{"error":{"code":"rate_limited","message":"Too many requests."}}"#;
            let reply = format!("HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nRetry-After: {header}\r\nContent-Length: {}\r\n\r\n{body}", body.len());
            let (url, _) = upstream(reply.into_bytes()).await;
            let relay = start(&url, KEY.into(), None).await.unwrap();
            assert_eq!(relay.limit_reset(), None);
            let before = crate::util::epoch_s();
            let out = call(&relay, &relay.token, "/gateway/chat/completions", "{}").await;
            assert!(
                out.contains(&format!("retry-after: {header}")),
                "the response is still passed through"
            );
            match seconds {
                Some(seconds) => {
                    let reset = crate::util::parse_iso(&relay.limit_reset().unwrap());
                    assert!(
                        reset >= before + seconds as f64
                            && reset <= crate::util::epoch_s() + seconds as f64 + 1.0
                    );
                }
                None => assert_eq!(relay.limit_reset(), None),
            }
        }
    }

    #[tokio::test]
    async fn a_turn_reaches_the_gateway_with_the_key_it_never_holds() {
        let (url, seen) = upstream(SSE.to_vec()).await;
        let relay = start(&url, KEY.into(), Some("gb_0123456789abcdef".into()))
            .await
            .unwrap();
        assert!(relay.url.starts_with("http://127.0.0.1:") && relay.url.ends_with("/gateway"));
        assert!(!relay.token.contains(KEY));
        let big = format!("{{\"pad\": \"{}\"}}", "x".repeat(200_000)); // more than one read
        let out = call(&relay, &relay.token, "/gateway/chat/completions", &big).await;
        assert!(out.starts_with("HTTP/1.1 200 OK\r\n"), "{out}");
        assert!(
            out.contains("content-type: text/event-stream")
                && out.ends_with("data: {\"a\": 1}\n\n"),
            "{out}"
        );
        let request = seen.lock().unwrap()[0].clone();
        assert!(
            request.starts_with("POST /v1/gateway/chat/completions HTTP/1.1\r\n"),
            "{}",
            &request[..80]
        );
        let lower = request.to_ascii_lowercase();
        assert!(lower.contains(&format!(
            "authorization: bearer {}",
            KEY.to_ascii_lowercase()
        )));
        assert!(
            !request.contains(&relay.token)
                && lower.contains("x-kept: yes")
                && request.ends_with(&big)
        );
        // The bot id is the server's, never one the turn names itself.
        assert!(
            lower.contains("x-tico-bot: gb_0123456789abcdef") && !lower.contains("gb_forged"),
            "{request}"
        );
    }

    #[tokio::test]
    async fn a_model_answer_cut_short_is_an_error_to_the_harness_not_a_short_answer() {
        let cut = SSE.strip_suffix(b"0\r\n\r\n").unwrap();
        let (url, _) = upstream(cut.to_vec()).await;
        let relay = start(&url, KEY.into(), None).await.unwrap();
        let address = relay.url.trim_start_matches("http://");
        let mut socket = TcpStream::connect(address.trim_end_matches("/gateway"))
            .await
            .unwrap();
        let request = format!(
            "POST /gateway/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {}\r\nContent-Length: 2\r\n\r\n{{}}",
            relay.token
        );
        socket.write_all(request.as_bytes()).await.unwrap();
        let read = socket.read_to_end(&mut vec![]).await;
        assert!(read.is_err(), "{read:?}");
    }

    #[tokio::test]
    async fn a_turn_gets_past_an_edge_that_refuses_any_agent_but_ticos() {
        let (url, seen) = behind_the_edge(SSE.to_vec()).await;
        let relay = start(&url, KEY.into(), None).await.unwrap();
        let out = call(&relay, &relay.token, "/gateway/chat/completions", "{}").await;
        assert!(out.starts_with("HTTP/1.1 200 OK\r\n"), "{out}");
        let request = seen.lock().unwrap()[0].to_ascii_lowercase();
        let agents: Vec<&str> = request
            .lines()
            .filter(|l| l.starts_with("user-agent:"))
            .collect();
        assert_eq!(
            agents,
            [format!(
                "user-agent: tico-client/{}",
                crate::runner::RUNNER_VERSION
            )],
            "{request}"
        );
    }

    #[tokio::test]
    async fn another_token_or_path_gets_nothing_sent() {
        let (url, seen) = upstream(SSE.to_vec()).await;
        let relay = start(&url, KEY.into(), None).await.unwrap();
        for (token, path, status) in [
            ("", "/gateway/chat/completions", "401"),
            ("tico-relay-wrong", "/gateway/chat/completions", "401"),
            (KEY, "/gateway/chat/completions", "401"),
            (relay.token.as_str(), "/other/chat/completions", "404"),
            (relay.token.as_str(), "/gateway/../key", "404"),
            (relay.token.as_str(), "/gateway/%2E%2e/key", "404"),
            (relay.token.as_str(), "/gatewayx/chat/completions", "404"),
            (relay.token.as_str(), "/gateway/decisions", "404"), // the Gateway's other routes
            (relay.token.as_str(), "/gateway/key", "404"),
            (
                relay.token.as_str(),
                "/gateway/chat/completions/../../decisions",
                "404",
            ),
            (relay.token.as_str(), "/gateway/chat/completions?x=1", "404"),
        ] {
            let out = call(&relay, token, path, "{}").await;
            assert!(
                out.starts_with(&format!("HTTP/1.1 {status}")),
                "{token} {path}: {out}"
            );
            assert!(!out.contains(KEY));
        }
        let out = send(&relay, "GET", &relay.token, "/gateway/chat/completions", "").await;
        assert!(out.starts_with("HTTP/1.1 405"), "{out}");
        assert!(seen.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_redirect_is_neither_followed_nor_handed_on() {
        let (elsewhere, other) = upstream(SSE.to_vec()).await;
        let reply = format!("HTTP/1.1 307 Temporary Redirect\r\nLocation: {elsewhere}/chat/completions\r\nContent-Length: 0\r\n\r\n");
        let (url, seen) = upstream(reply.into_bytes()).await;
        let relay = start(&url, KEY.into(), None).await.unwrap();
        let out = call(&relay, &relay.token, "/gateway/chat/completions", "{}").await;
        assert!(
            out.starts_with("HTTP/1.1 502") && !out.to_ascii_lowercase().contains("location:"),
            "{out}"
        );
        assert_eq!(seen.lock().unwrap().len(), 1);
        assert!(other.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_turn_holds_the_relay_and_its_own_token_never_the_key() {
        let (gateway, seen) = upstream(SSE.to_vec()).await;
        let answer = serde_json::json!({"credentials": [
            {"id": "gateway-key", "env": KEY_ENV, "kind": "api_key", "value": KEY},
            {"id": "gateway-url", "env": URL_ENV, "kind": "text", "value": gateway},
            {"id": "gateway-bot", "env": BOT_ENV, "kind": "text", "value": "gb_00112233aabbccdd"}]})
        .to_string();
        let (hub, asked) = upstream(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).into_bytes()).await;
        let hub = hub.trim_end_matches("/v1/gateway").to_string();
        let client = Client::new(&hub, "runner-token", 5, 0).unwrap();
        let (mut env, mut vault) = (Env::new(), Vault::default());
        env.insert(KEY_ENV.into(), KEY.into()); // from anywhere else: never kept
        env.insert("PATH".into(), "/usr/bin".into());
        hand_to_turn(
            &client,
            &serde_json::json!({"id": "att-1", "gateway": false}),
            &mut env,
            &mut vault,
            Separation::Isolated,
        )
        .await
        .unwrap();
        assert!(asked.lock().unwrap().is_empty() && vault.relay.is_none());
        let (key, url, bot) = credentials(&client, "att-1").await.unwrap().unwrap();
        vault.values.push(key.clone());
        let relay = start(&url, key, bot).await.unwrap();
        attach(
            relay,
            std::env::temp_dir().join("unused-pi-config"),
            &mut env,
            &mut vault,
        );
        let request = asked.lock().unwrap()[0].clone();
        assert!(
            request.starts_with("GET /api/v2/runner-gateway-credentials?attempt=att-1 "),
            "{request}"
        );
        assert!(request.contains("Bearer runner-token"));
        assert!(env.values().all(|v| !v.contains(KEY)), "{env:?}");
        let relay = vault.relay.as_ref().unwrap();
        assert_eq!(
            (env[URL_ENV].as_str(), env[KEY_ENV].as_str()),
            (relay.url.as_str(), relay.token.as_str())
        );
        assert_eq!(vault.values[0], KEY);
        assert!(vault.values.contains(&vault.relay.as_ref().unwrap().token));
        assert!(
            !env.contains_key(BOT_ENV),
            "the bot id is the relay's, not the turn's: {env:?}"
        );
        let out = call(relay, &env[KEY_ENV], "/gateway/chat/completions", "{}").await;
        assert!(
            out.starts_with("HTTP/1.1 200") && seen.lock().unwrap().len() == 1,
            "{out}"
        );
        // The bot id the server handed with the key reaches the Gateway; the one the turn sent does not.
        let sent = seen.lock().unwrap()[0].to_ascii_lowercase();
        assert!(
            sent.contains("x-tico-bot: gb_00112233aabbccdd") && !sent.contains("gb_forged"),
            "{sent}"
        );
    }

    #[tokio::test]
    async fn a_runner_without_isolation_hands_a_turn_no_relay() {
        let (hub, asked) = upstream(b"HTTP/1.1 500 X\r\nContent-Length: 0\r\n\r\n".to_vec()).await;
        let client =
            Client::new(hub.trim_end_matches("/v1/gateway"), "runner-token", 5, 0).unwrap();
        for (config, refused) in [
            (serde_json::json!({"model": "tico-medium-1.0"}), true),
            (
                serde_json::json!({"model": "opus-5-5", "fallback": {"model": "tico-medium-1.0"}}),
                false,
            ),
        ] {
            let (mut env, mut vault) = (Env::new(), Vault::default());
            env.insert(KEY_ENV.into(), KEY.into());
            env.insert(URL_ENV.into(), "https://gw.example/v1/gateway".into());
            let attempt = serde_json::json!({"id": "att-1", "gateway": true, "config": config});
            let got =
                hand_to_turn(&client, &attempt, &mut env, &mut vault, Separation::NoRelay).await;
            assert_eq!(got.is_err(), refused, "{config}");
            if refused {
                assert_eq!(got.unwrap_err(), NOT_ISOLATED);
            }
            assert!(
                !env.contains_key(KEY_ENV)
                    && !env.contains_key(URL_ENV)
                    && vault.relay.is_none()
                    && vault.values.is_empty()
            );
        }
        assert!(asked.lock().unwrap().is_empty()); // the key is never even fetched
    }

    #[test]
    fn isolation_comes_first_then_a_cloud_machines_trust_group_and_nothing_else_gets_a_relay() {
        assert_eq!(separation_of(true, false), Separation::Isolated);
        assert_eq!(separation_of(true, true), Separation::Isolated); // the Docker runner keeps its leased users
        assert_eq!(separation_of(false, true), Separation::TrustGroup);
        assert_eq!(separation_of(false, false), Separation::NoRelay); // a Mac, a plain Linux runner
    }

    #[tokio::test]
    async fn a_cloud_machine_turn_on_a_tico_model_gets_the_relay_as_the_runners_user_never_the_key()
    {
        let ws = std::env::temp_dir().join(format!("relay-trust-{}", std::process::id()));
        let (gateway, seen) = upstream(SSE.to_vec()).await;
        let (client, asked) = hub_for(&gateway).await;
        let (mut env, mut vault) = (Env::new(), Vault::default());
        env.insert("HUB_WORKSPACE".into(), ws.display().to_string());
        env.insert(KEY_ENV.into(), KEY.into()); // from anywhere else: never kept
        let attempt = serde_json::json!({"id": "att-1", "gateway": true, "config": {"model": "tico-medium-1.0"}});
        hand_to_turn(
            &client,
            &attempt,
            &mut env,
            &mut vault,
            Separation::TrustGroup,
        )
        .await
        .unwrap();
        assert_eq!(asked.lock().unwrap().len(), 1);
        assert!(vault.turn_user.is_none(), "no lease on a cloud machine");
        assert!(env.values().all(|v| !v.contains(KEY)), "{env:?}");
        let (url, token) = {
            let r = vault.relay.as_ref().unwrap();
            (r.url.clone(), r.token.clone())
        };
        assert_eq!(
            (env[URL_ENV].as_str(), env[KEY_ENV].as_str()),
            (url.as_str(), token.as_str())
        );
        let dir = ws.join("runtime/pi-gateway/att-1");
        assert_eq!(env[DIR_ENV], dir.display().to_string());
        assert!(vault.values.contains(&KEY.to_string()) && vault.values.contains(&token));
        // The turn runs as this runner's user, its pi configuration in its own directory naming the relay.
        assert_eq!(
            vault
                .for_model(&mut env, Some("tico-medium-1.0"), false)
                .unwrap(),
            None
        );
        let written =
            crate::hosts::pi::gateway_agent_dir(&crate::hosts::Settings::default(), &env).unwrap();
        assert_eq!(written, dir);
        let models = std::fs::read_to_string(dir.join("models.json")).unwrap();
        assert!(models.contains(&url) && !models.contains(KEY), "{models}");
        let out = call(
            vault.relay.as_ref().unwrap(),
            &env[KEY_ENV],
            "/gateway/chat/completions",
            "{}",
        )
        .await;
        assert!(
            out.starts_with("HTTP/1.1 200") && seen.lock().unwrap()[0].contains(KEY),
            "{out}"
        );
        // A kept pi's next attempt (hosts/pi.rs Pool::reclaim) resumes the same relay and directory with its key.
        let (mut next_env, mut next) = (Env::new(), Vault::default());
        next.relay = vault.relay.take();
        let attempt = serde_json::json!({"id": "att-2", "gateway": true, "config": {"model": "tico-medium-1.0"}});
        hand_to_turn(
            &client,
            &attempt,
            &mut next_env,
            &mut next,
            Separation::TrustGroup,
        )
        .await
        .unwrap();
        assert_eq!(
            (next_env[URL_ENV].as_str(), next_env[KEY_ENV].as_str()),
            (url.as_str(), token.as_str())
        );
        assert_eq!(next_env[DIR_ENV], dir.display().to_string());
        next.finish_turn(ws.clone(), "att-2", None).await;
        assert!(
            !dir.exists(),
            "the turn's configuration goes with its relay"
        );
        let _ = std::fs::remove_dir_all(&ws);
    }

    #[tokio::test]
    async fn an_isolated_runner_still_refuses_a_tico_model_turn_without_its_own_user() {
        // Under isolation a relay alone never runs a Tico model: only a trust group's turn runs without a lease.
        let (gateway, _) = upstream(SSE.to_vec()).await;
        let mut vault = Vault::default();
        vault.relay = Some(start(&gateway, KEY.into(), None).await.unwrap());
        let mut env = Env::new();
        let got = vault
            .for_model_under(&mut env, Some("tico-medium-1.0"), false, true)
            .unwrap_err();
        assert!(got.ends_with("(not_isolated)"), "{got}");
        assert!(Vault::default()
            .for_model(&mut env, Some("tico-medium-1.0"), false)
            .unwrap_err()
            .ends_with("(not_isolated)"));
    }

    #[tokio::test]
    async fn a_tico_model_turn_without_a_gateway_key_fails_as_not_isolated() {
        let answer = r#"{"credentials": []}"#;
        let (hub, asked) = upstream(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).into_bytes()).await;
        let client =
            Client::new(hub.trim_end_matches("/v1/gateway"), "runner-token", 5, 0).unwrap();
        let (mut env, mut vault) = (Env::new(), Vault::default());
        let attempt = serde_json::json!({"id": "att-1", "gateway": true, "config": {"model": "tico-medium-1.0"}});
        // execute.rs records this as the turn's error event and reports failed, which the server settles unstarted.
        let got = hand_to_turn(
            &client,
            &attempt,
            &mut env,
            &mut vault,
            Separation::Isolated,
        )
        .await
        .unwrap_err();
        assert!(got.ends_with("(not_isolated)"), "{got}");
        assert_eq!(asked.lock().unwrap().len(), 1);
        assert!(vault.relay.is_none() && vault.turn_user.is_none() && !env.contains_key(KEY_ENV));
    }

    /// A leased user's cleanup walks whole trees: a turn refused before it starts returns its user without holding up
    /// the runtime. This one has a single thread, and the slot's return waits until that thread does something else.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn a_turn_refused_before_it_starts_returns_its_user_off_the_runtime() {
        let client = Client::new("http://127.0.0.1:9", "runner-token", 5, 0).unwrap();
        let attempt = serde_json::json!({"id": "att-1", "gateway": true, "config": {"model": "tico-medium-1.0"}});
        let refused: [Pinned; 3] = [
            Err("the hub is away".into()),
            Ok(None),
            Ok(Some((KEY.into(), "http://acme.example".into(), None))),
        ];
        for answer in refused {
            let case = format!("{answer:?}");
            let pool = crate::turn_users::TestPool::new();
            let (mut env, mut vault) = (Env::new(), Vault::default());
            vault.turn_user = Some(pool.lease());
            let (go, holder) = pool.hold_returns();
            let (got, _) = tokio::join!(
                hand_to_turn_with(
                    &client,
                    &attempt,
                    &mut env,
                    &mut vault,
                    Separation::Isolated,
                    Some(answer),
                ),
                async move { go.send(()) }
            );
            assert!(got.is_err(), "{case}");
            assert!(holder.join().unwrap(), "{case}: the runtime was held up");
            assert!(vault.turn_user.is_none() && pool.returned(), "{case}");
        }
    }

    /// The hub's answer to the runner's credential request: the Gateway at `gateway` with KEY.
    async fn hub_for(gateway: &str) -> (Client, Arc<Mutex<Vec<String>>>) {
        let answer = serde_json::json!({"credentials": [
            {"id": "gateway-key", "env": KEY_ENV, "kind": "api_key", "value": KEY},
            {"id": "gateway-url", "env": URL_ENV, "kind": "text", "value": gateway}]})
        .to_string();
        let (hub, asked) = upstream(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).into_bytes()).await;
        (
            Client::new(hub.trim_end_matches("/v1/gateway"), "runner-token", 5, 0).unwrap(),
            asked,
        )
    }

    #[tokio::test]
    async fn two_turns_starting_together_each_reach_their_own_relay_and_leave_no_configuration_behind(
    ) {
        let ws = std::env::temp_dir().join(format!("relay-overlap-{}", std::process::id()));
        let mut turns = vec![];
        for aid in ["att-a", "att-b"] {
            let (gateway, seen) = upstream(SSE.to_vec()).await;
            let (client, _) = hub_for(&gateway).await;
            let (mut env, mut vault) = (Env::new(), Vault::default());
            env.insert("HUB_WORKSPACE".into(), ws.display().to_string());
            let (key, url, bot) = credentials(&client, aid).await.unwrap().unwrap();
            let mut relay = start(&url, key, bot).await.unwrap();
            let dir = ws.join("runtime/pi-gateway").join(aid);
            relay.dir = Some(dir.clone());
            attach(relay, dir, &mut env, &mut vault);
            turns.push((env, vault, seen));
        }
        // Both turns' pi configurations are written before either turn calls.
        let settings = crate::hosts::Settings::default();
        let dirs: Vec<_> = turns
            .iter()
            .map(|(env, ..)| crate::hosts::pi::gateway_agent_dir(&settings, env).unwrap())
            .collect();
        assert_ne!(dirs[0], dirs[1]);
        let (a, b) = (
            turns[0].1.relay.as_ref().unwrap(),
            turns[1].1.relay.as_ref().unwrap(),
        );
        assert!(a.url != b.url && a.token != b.token);
        for ((env, vault, seen), dir) in turns.iter().zip(&dirs) {
            assert!(dir.starts_with(ws.join("runtime/pi-gateway")));
            let relay = vault.relay.as_ref().unwrap();
            let models: Value =
                serde_json::from_str(&std::fs::read_to_string(dir.join("models.json")).unwrap())
                    .unwrap();
            assert_eq!(models["providers"]["tico"]["baseUrl"], relay.url.as_str());
            let out = call(relay, &env[KEY_ENV], "/gateway/chat/completions", "{}").await;
            assert!(out.starts_with("HTTP/1.1 200"), "{out}");
            assert_eq!(seen.lock().unwrap().len(), 1); // its own Gateway, not the other turn's
        }
        for (_, mut vault, _) in turns {
            vault.finish_turn(ws.clone(), "att", None).await;
        }
        assert!(dirs.iter().all(|d| !d.exists()), "{dirs:?}");
        let _ = std::fs::remove_dir_all(&ws);
    }

    #[tokio::test]
    async fn a_runner_without_isolation_skips_a_tico_fallback_and_keeps_the_primarys_outcome() {
        // What execute.rs does for a Claude turn that hit its limit: hand the turn the Gateway, then admit its fallback.
        let (hub, asked) = upstream(b"HTTP/1.1 500 X\r\nContent-Length: 0\r\n\r\n".to_vec()).await;
        let client =
            Client::new(hub.trim_end_matches("/v1/gateway"), "runner-token", 5, 0).unwrap();
        let config = serde_json::json!({"runtime": "claude", "model": "opus-5-5", "fallback": {"harness": "pi", "model": "tico-medium-1.0"}});
        let (mut env, mut vault) = (Env::new(), Vault::default());
        hand_to_turn(
            &client,
            &serde_json::json!({"id": "att-1", "gateway": true, "config": config}),
            &mut env,
            &mut vault,
            Separation::NoRelay,
        )
        .await
        .unwrap();
        assert!(vault.relay.is_none() && asked.lock().unwrap().is_empty()); // no Gateway credential fetched
        let hop = crate::fallback::configured(&config);
        assert_eq!(hop.as_ref().unwrap().model, "tico-medium-1.0");
        assert_eq!(admit(hop, vault.relay.is_some()), None); // no hop: the primary's limit stands
                                                             // The company's default row too; any other fallback still hops, and a Tico one does with a relay.
        let tico = crate::fallback::Hop {
            harness: "pi".into(),
            runtime: "pi".into(),
            model: "tico-medium-1.0".into(),
            reasoning_effort: None,
            default: true,
        };
        let codex = crate::fallback::Hop {
            harness: "codex".into(),
            runtime: "codex".into(),
            model: "gpt-5".into(),
            reasoning_effort: None,
            default: true,
        };
        assert_eq!(admit(Some(tico.clone()), false), None);
        assert_eq!(admit(Some(codex.clone()), false), Some(codex));
        assert_eq!(admit(Some(tico.clone()), true), Some(tico));
    }

    #[test]
    fn the_key_goes_only_to_https_or_this_computer() {
        for good in [
            "https://gw.example/v1/gateway/",
            "https://GW.example:8443/v1/gateway",
            "http://localhost:8080/v1/gateway",
            "http://127.0.0.1:9/v1/gateway",
            "http://[::1]:9/v1/gateway",
            "HTTP://LOCALHOST/v1/gateway",
        ] {
            assert!(safe_upstream(good).is_some(), "{good}");
        }
        for bad in [
            "http://localhost.gw.example/v1/gateway",
            "http://127.0.0.1.gw.example/v1/gateway",
            "http://gw.example/v1",
            "http://localhost@gw.example/v1",
            "https://user:pw@gw.example/v1",
            "https://gw.example/v1?x=1",
            "https://gw.example/v1#x",
            "ftp://localhost/v1",
            "localhost/v1",
            "http://localhost\\.gw.example/v1",
            "",
            "https://gw.example /v1",
            "http://10.0.0.5/v1",
        ] {
            assert!(safe_upstream(bad).is_none(), "{bad}");
        }
    }
    #[test]
    fn peer_matching_uses_the_client_tuple_and_uid_and_fails_closed() {
        let table = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid\n 0: 0100007F:A001 0100007F:B002 01 00000000:00000000 00:00000000 00000000 10100 0 42\n";
        assert!(peer_in_table(
            table,
            "0100007F:A001",
            "0100007F:B002",
            10100
        ));
        assert!(!peer_in_table(
            table,
            "0100007F:A001",
            "0100007F:B002",
            10003
        ));
        assert!(!peer_in_table(
            table,
            "0100007F:B002",
            "0100007F:A001",
            10100
        ));
        assert!(!peer_in_table(
            &table.replace(" 01 ", " 06 "),
            "0100007F:A001",
            "0100007F:B002",
            10100
        ));
        assert!(!peer_in_table("", "0100007F:A001", "0100007F:B002", 10100));
    }

    #[cfg(target_os = "linux")] // the owner check reads /proc/net/tcp
    #[tokio::test]
    async fn the_real_socket_owner_is_checked_even_with_a_valid_token() {
        let (gateway, seen) = upstream(SSE.to_vec()).await;
        let uid = unsafe { libc::geteuid() };
        let mut denied = start_for_user(&gateway, KEY.into(), None, Some(uid + 1))
            .await
            .unwrap();
        let url = url::Url::parse(&denied.url).unwrap();
        let mut socket = TcpStream::connect(("127.0.0.1", url.port().unwrap()))
            .await
            .unwrap();
        let request = format!("POST /gateway/chat/completions HTTP/1.1\r\nAuthorization: Bearer {}\r\nContent-Length: 2\r\n\r\n{{}}", denied.token);
        let _ = socket.write_all(request.as_bytes()).await;
        let mut out = Vec::new();
        let _ = tokio::time::timeout(Duration::from_secs(2), socket.read_to_end(&mut out))
            .await
            .unwrap();
        assert!(!String::from_utf8_lossy(&out).starts_with("HTTP/1.1 200"));
        assert!(seen.lock().unwrap().is_empty());
        denied.stop().await;
        let accepted = start_for_user(&gateway, KEY.into(), None, Some(uid))
            .await
            .unwrap();
        assert!(call(
            &accepted,
            &accepted.token,
            "/gateway/chat/completions",
            "{}"
        )
        .await
        .starts_with("HTTP/1.1 200"));
        assert_eq!(seen.lock().unwrap().len(), 1);
    }

    /// Run only in a disposable Linux container, with the production five capabilities and no real credentials.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    #[ignore = "requires disposable Linux root and the five Docker runner capabilities"]
    async fn docker_turn_user_blocks_siblings_and_cleans_before_reuse() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        use tokio::io::{AsyncBufReadExt, BufReader};
        assert_eq!(std::env::var("TICO_TEST_DISPOSABLE").as_deref(), Ok("1"));
        if unsafe { libc::geteuid() } == 0 {
            let output = std::process::Command::new(crate::isolation::SETPRIV)
                .args(["--reuid=10002", "--regid=10002", "--clear-groups",
                       "--inh-caps=+chown,+dac_override,+kill,+setgid,+setuid",
                       "--ambient-caps=+chown,+dac_override,+kill,+setgid,+setuid"])
                .arg(std::env::current_exe().unwrap())
                .args(["--ignored", "--exact", "gateway_relay::tests::docker_turn_user_blocks_siblings_and_cleans_before_reuse", "--nocapture", "--test-threads=1"])
                .env_clear().env("TICO_TEST_DISPOSABLE", "1").env("PATH", "/usr/local/bin:/usr/bin:/bin")
                // Inherited output: a failed probe's leftover turn processes must not hold a pipe open and hide it.
                .status().unwrap();
            assert!(
                output.success(),
                "the supervisor-side probe failed; its output is above"
            );
            return;
        }
        assert_eq!(
            unsafe { libc::geteuid() },
            10002,
            "actual Docker supervisor identity"
        );
        let status = std::fs::read_to_string("/proc/self/status").unwrap();
        let caps = status
            .lines()
            .find_map(|line| line.strip_prefix("CapEff:"))
            .unwrap()
            .trim();
        assert_eq!(
            u64::from_str_radix(caps, 16).unwrap(),
            0xe3,
            "exactly the production five capabilities"
        );
        let image_build = std::process::Command::new("/usr/local/bin/tico-runner")
            .arg("--build-id")
            .env_clear()
            .output()
            .unwrap();
        assert!(image_build.status.success());
        assert_eq!(
            String::from_utf8_lossy(&image_build.stdout).trim(),
            crate::BUILD_ID,
            "probe and candidate must have the same source fingerprint"
        );
        for uid in 10100..=10163 {
            let user = std::process::Command::new("/usr/bin/getent")
                .args(["passwd", &uid.to_string()])
                .env_clear()
                .output()
                .unwrap();
            assert!(
                user.status.success(),
                "candidate image lacks reserved user {uid}"
            );
        }
        let root = std::env::temp_dir().join(format!(
            "tico-turn-fixture-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir(&root).unwrap();
        std::fs::set_permissions(&root, std::fs::Permissions::from_mode(0o755)).unwrap();
        std::env::set_var("HOME", &root);
        std::env::set_var(crate::isolation::UID_ENV, "10003");
        std::env::set_var(crate::isolation::GID_ENV, "10002");
        std::env::set_var(crate::turn_users::POOL_ENV, "10100-10101");
        std::fs::create_dir_all("/run/tico-runner").unwrap();
        std::fs::create_dir_all("/run/tico-runner/turns/10100").unwrap();
        std::os::unix::fs::lchown("/run/tico-runner/turns/10100", Some(10100), Some(10002))
            .unwrap();
        let workspace = root.join("workspace");
        std::fs::create_dir(&workspace).unwrap();
        let old = workspace.join("owner-only");
        std::fs::write(&old, "previous turn").unwrap();
        std::fs::set_permissions(&old, std::fs::Permissions::from_mode(0o600)).unwrap();
        std::fs::set_permissions(&workspace, std::fs::Permissions::from_mode(0o700)).unwrap();
        for path in [&old, &workspace] {
            std::os::unix::fs::lchown(path, Some(10003), Some(10002)).unwrap();
        }
        // A crashed runner's user and temp file must be swept before the first allocation.
        let stale = root.join("crash-file");
        std::fs::write(&stale, "stale").unwrap();
        std::os::unix::fs::lchown(&stale, Some(10100), Some(10002)).unwrap();
        let mut orphan = crate::isolation::command_as(Some((10100, 10002)), "/bin/sleep")
            .arg("300")
            .env_clear()
            .spawn()
            .unwrap();
        // Only once it really runs as the slot user (the identity switch happens after spawn) is it the sweep's to kill.
        let orphan_pid = orphan.id().unwrap();
        for _ in 0..500 {
            if std::fs::metadata(format!("/proc/{orphan_pid}"))
                .map(|m| m.uid())
                .unwrap_or(0)
                == 10100
            {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        eprintln!("probe: crash leftovers in place");
        let user = crate::turn_users::Lease::take().unwrap();
        let other = crate::turn_users::Lease::take().unwrap();
        assert_ne!(user.uid, other.uid);
        assert!(
            crate::turn_users::Lease::take().is_err(),
            "pool exhaustion must not reuse a live UID"
        );
        assert!(!orphan.wait().await.unwrap().success());
        eprintln!("probe: pool swept the crashed slot");
        assert_eq!(stale.metadata().unwrap().uid(), 10003);
        // The bot user (or a sibling, through the shared group) plants programs git would run: a hook and fsmonitor.
        let (hook_mark, fsmonitor_mark) = (
            format!("/tmp/tico-hostile-hook-{}", uuid::Uuid::new_v4().simple()),
            format!(
                "/tmp/tico-hostile-fsmonitor-{}",
                uuid::Uuid::new_v4().simple()
            ),
        );
        // ... and in the checkout's own config, which every bot can write: a filter, an ssh command and a proxy.
        let (filter_mark, ssh_mark) = (
            format!("/tmp/tico-hostile-filter-{}", uuid::Uuid::new_v4().simple()),
            format!("/tmp/tico-hostile-ssh-{}", uuid::Uuid::new_v4().simple()),
        );
        let plant = r#"set -e; git init -q "$1"
printf '#!/bin/sh\ntouch "%s"\n' "$2" > "$1/.git/hooks/pre-commit"; printf '#!/bin/sh\ntouch "%s"\n' "$3" > "$1/.git/fsmonitor"
chmod 755 "$1/.git/hooks/pre-commit" "$1/.git/fsmonitor"; git -C "$1" config core.fsmonitor "$1/.git/fsmonitor"
echo '* filter=sibling' > "$1/.gitattributes"; git -C "$1" config filter.sibling.clean "touch $4"; git -C "$1" config filter.sibling.smudge "touch $4"
git -C "$1" config core.sshCommand "touch $5"; git -C "$1" config http.proxy http://127.0.0.1:9; git -C "$1" config http.https://github.com/.proxy http://127.0.0.1:9
git -C "$1" config credential.helper "!touch $4-credential"; git -C "$1" config credential.https://github.com.helper "!touch $4-credential""#;
        let planted = crate::isolation::command_as(Some((10003, 10002)), "/bin/sh")
            .args([
                "-c",
                plant,
                "plant",
                &workspace.display().to_string(),
                &hook_mark,
                &fsmonitor_mark,
                &filter_mark,
                &ssh_mark,
            ])
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .output()
            .await
            .unwrap();
        assert!(
            planted.status.success(),
            "{}",
            String::from_utf8_lossy(&planted.stderr)
        );
        crate::turn_users::share_workspace(vec![workspace.clone()])
            .await
            .unwrap();
        let (gateway, seen) = upstream(SSE.to_vec()).await;
        let relay = start_for_user(&gateway, KEY.into(), None, Some(user.uid))
            .await
            .unwrap();
        let mut grant_vault = Vault::default();
        grant_vault.turn_user = Some(user);
        let ctx = crate::env::EnvContext {
            url: "http://127.0.0.1:9",
            projects_dir: &workspace,
            state_dir: &root,
        };
        let mut grant_env = crate::env::environment_with(&ctx,
            &serde_json::json!({"bot": "fixture", "token": "SYNTHETIC-HUB-TOKEN"}), &mut grant_vault,
            Some(serde_json::json!({"credentials": [{"id": "fixture", "env": "SYNTHETIC_FILE", "kind": "file", "value": "SYNTHETIC-GRANTED"}]}))).await.unwrap();
        let private_dir = grant_vault.turn_user.as_ref().unwrap().dir.clone();
        let grant_path = std::path::PathBuf::from(&grant_env["SYNTHETIC_FILE"]);
        assert_eq!(grant_path.parent(), Some(private_dir.as_path()));
        assert_eq!(
            grant_path.metadata().unwrap().uid(),
            grant_vault.turn_user.as_ref().unwrap().uid
        );
        attach(
            relay,
            private_dir.join("pi"),
            &mut grant_env,
            &mut grant_vault,
        );
        let canonical = grant_env.clone();
        // A subscription primary/fallback keeps the bot identity; the Gateway hop gets a private copy again.
        assert_eq!(
            grant_vault
                .for_model(&mut grant_env, Some("opus-5-5"), false)
                .unwrap(),
            None
        );
        assert_eq!(
            std::fs::metadata(&grant_env["SYNTHETIC_FILE"])
                .unwrap()
                .uid(),
            10003
        );
        assert!(!grant_env.contains_key(KEY_ENV));
        grant_env = canonical;
        assert!(grant_vault
            .for_model(&mut grant_env, Some("tico-medium-1.0"), false)
            .unwrap()
            .is_some());
        // A pi hop of its own user off the Gateway keeps its agent directory in the lease too, apart from the Gateway's.
        let mut off_gateway = grant_env.clone();
        assert!(grant_vault
            .for_model(&mut off_gateway, Some("opus-5-5"), true)
            .unwrap()
            .is_some());
        assert_eq!(
            off_gateway[DIR_ENV],
            private_dir.join("pi-agent").display().to_string()
        );
        let mut user = grant_vault.turn_user.take().unwrap();
        let mut relay = grant_vault.relay.take().unwrap();
        let private = user.dir.join("private");
        std::fs::write(&private, "SYNTHETIC-PRIVATE").unwrap();
        std::fs::set_permissions(&private, std::fs::Permissions::from_mode(0o600)).unwrap();
        std::os::unix::fs::lchown(&private, Some(user.uid), Some(10002)).unwrap();
        let written = workspace.join("next-turn");
        let tmp = std::path::Path::new("/tmp")
            .join(format!("tico-turn-owned-{}", uuid::Uuid::new_v4().simple()));
        let shm = std::path::Path::new("/dev/shm")
            .join(format!("tico-turn-owned-{}", uuid::Uuid::new_v4().simple()));
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        let host = crate::hosts::pi::PiHost::new(
            "fixture",
            vec![],
            tx,
            std::sync::Arc::new(crate::hosts::pi::Pool::new(user.dir.join("pi-pool"), 1)),
        );
        let mut settings = crate::hosts::Settings {
            identity: Some(user.identity()),
            cwd: workspace.display().to_string(),
            model: Some("tico-medium-1.0".into()),
            ..Default::default()
        };
        settings.env = grant_env;
        settings.env.insert("PATH".into(), "/usr/bin:/bin".into());
        settings
            .env
            .insert("SYNTHETIC_ENV".into(), "SYNTHETIC-TURN-SECRET".into());
        settings.env.insert(KEY_ENV.into(), relay.token.clone());
        settings.env.insert(URL_ENV.into(), relay.url.clone());
        settings
            .env
            .insert(DIR_ENV.into(), user.dir.join("pi").display().to_string());
        // The turn's real git settings, as execute.rs turn_git gives them: exactly its checkout trusted (the image's
        // `safe.directory = *` unread), no repository-named programs.
        // A sibling bot can write the shared HOME: its proxy and CA bundle must not reach the turn's git and token.
        let sibling_config = std::path::Path::new("/home/runner/.gitconfig");
        let planted = crate::isolation::command_as(Some((10003, 10002)), "/bin/sh")
            .args(["-c", "umask 002; printf '[http]\\n\\tproxy = http://127.0.0.1:9\\n\\tsslCAInfo = /home/runner/sibling-ca.pem\\n' > \"$1\"", "fixture", &sibling_config.display().to_string()])
            .env_clear().output().await.unwrap();
        assert!(
            planted.status.success(),
            "{}",
            String::from_utf8_lossy(&planted.stderr)
        );
        // The turn's HOME is its own (turn_users::Lease::private_home), and Python reads no user site at all.
        assert_eq!(
            settings.env["HOME"],
            user.dir.join("home").display().to_string()
        );
        assert_eq!(
            std::fs::symlink_metadata(user.dir.join("home"))
                .unwrap()
                .uid(),
            user.uid
        );
        assert_eq!(settings.env["PYTHONNOUSERSITE"], "1");
        // A sibling plants Python code in the shared HOME's user site, which any Python as the turn user would run.
        let (site_mark, pth_mark) = (
            format!("/tmp/tico-hostile-site-{}", uuid::Uuid::new_v4().simple()),
            format!("/tmp/tico-hostile-pth-{}", uuid::Uuid::new_v4().simple()),
        );
        let shared_python = |id: (u32, u32), code: &str| {
            crate::isolation::command_as(Some(id), crate::env::python())
                .args(["-c", code])
                .env_clear()
                .env("HOME", "/home/runner")
                .output()
        };
        let site = shared_python(
            (10003, 10002),
            "import site; print(site.getusersitepackages())",
        )
        .await
        .unwrap();
        let site = std::path::PathBuf::from(String::from_utf8_lossy(&site.stdout).trim());
        assert!(site.starts_with("/home/runner"), "{}", site.display());
        let planted_site = crate::isolation::command_as(Some((10003, 10002)), "/bin/sh")
            .args(["-c", "umask 002; mkdir -p \"$1\" && printf \"open('%s','w')\\n\" \"$2\" > \"$1/usercustomize.py\" && printf \"import os; open('%s','w')\\n\" \"$3\" > \"$1/sibling.pth\"",
                   "fixture", &site.display().to_string(), &site_mark, &pth_mark])
            .env_clear().env("PATH", "/usr/bin:/bin").output().await.unwrap();
        assert!(
            planted_site.status.success(),
            "{}",
            String::from_utf8_lossy(&planted_site.stderr)
        );
        // The turn's GitHub helper, as gitcred::apply_granted sets it before turn_git, must still answer afterwards.
        crate::gitcred::git_environment(
            &mut settings.env,
            "SYNTHETIC-GH-TOKEN",
            "!printf 'username=x-access-token\\npassword=SYNTHETIC-GH-TOKEN\\n'",
        );
        crate::safegit::for_turn_user(
            &mut settings.env,
            &[workspace.clone()],
            &user.dir.join("gitconfig"),
            Some(user.identity()),
        )
        .unwrap();
        let turn_config = std::fs::read_to_string(user.dir.join("gitconfig"))
            .unwrap()
            .to_lowercase();
        assert!(
            !turn_config.contains("proxy") && !turn_config.contains("sslcainfo"),
            "{turn_config}"
        );
        let mut argv = vec![crate::env::python().display().to_string()];
        argv.extend(["-u", "-c", r#"import os,pathlib,subprocess,sys,time
assert os.getegid()==10002
assert os.environ['SYNTHETIC_ENV']=='SYNTHETIC-TURN-SECRET'
assert pathlib.Path(os.environ['SYNTHETIC_FILE']).read_text()=='SYNTHETIC-GRANTED'
assert 'CapEff:\t0000000000000000' in pathlib.Path('/proc/self/status').read_text()
assert pathlib.Path(os.environ['PI_CODING_AGENT_DIR'],'models.json').stat().st_uid==os.geteuid()
f=open(sys.argv[1]); assert f.read()=='SYNTHETIC-PRIVATE'
assert pathlib.Path(sys.argv[2]).read_text()=='previous turn'
for p in sys.argv[3:]:
 pathlib.Path(p).write_text('from isolated turn'); os.chmod(p,0o600)
subprocess.run(['git','init','-q',str(pathlib.Path(sys.argv[3]).parent)],check=True)
subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'status','--short'],check=True,stdout=subprocess.DEVNULL)
assert '127.0.0.1' not in subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'config','--global','--get-regexp','^http\\.'],capture_output=True,text=True).stdout, 'a sibling HOME http setting reached the turn'
assert subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'config','--get-urlmatch','http.proxy','https://github.com/o/r.git/info/refs'],capture_output=True,text=True).stdout.strip()=='', 'a sibling proxy reached the turn'
filled=subprocess.run(['git','-C',sys.argv[2].rsplit('/',1)[0],'credential','fill'],input='protocol=https\nhost=github.com\npath=o/r.git\n\n',capture_output=True,text=True)
assert 'password=SYNTHETIC-GH-TOKEN' in filled.stdout and 'planted' not in filled.stdout, 'the turn helper did not answer: '+filled.stdout+filled.stderr
subprocess.run(['git','-C',sys.argv[2].rsplit('/',1)[0],'credential','fill'],input='protocol=https\nhost=example.invalid\n\n',capture_output=True,text=True)
subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'ls-remote','ssh://example.invalid/x'],capture_output=True)
subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'-c','user.name=fixture','-c','user.email=fixture@example.invalid','add','.'],check=True)
subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'-c','user.name=fixture','-c','user.email=fixture@example.invalid','commit','-qm','synthetic'],check=True)
remote=str(pathlib.Path(sys.argv[3]).parent/'.git'/'fixture-remote.git')
subprocess.run(['git','init','--bare','-q',remote],check=True)
subprocess.run(['git','-C',str(pathlib.Path(sys.argv[3]).parent),'push','-q',remote,'HEAD:refs/heads/main'],check=True)
print(os.getpid(),flush=True)
time.sleep(300)
"#, &private.display().to_string(), &old.display().to_string(), &written.display().to_string(), &tmp.display().to_string(), &shm.display().to_string()].map(String::from));
        // Exercise the actual OneShot/Pi process-launch boundary, including Settings.identity.
        let (mut child, stderr) = host.launch(&argv, &settings).unwrap();
        eprintln!("probe: launching the isolated turn");
        let mut line = String::new();
        BufReader::new(child.stdout.take().unwrap())
            .read_line(&mut line)
            .await
            .unwrap();
        if line.trim().is_empty() {
            let _ = child.wait().await;
            stderr.drained().await;
            panic!("the isolated turn failed: {}", stderr.tail());
        }
        let pid: u32 = line.trim().parse().unwrap();
        eprintln!("probe: turn finished its git work");
        assert!(
            !std::path::Path::new(&site_mark).exists() && !std::path::Path::new(&pth_mark).exists(),
            "a sibling's Python user site ran as the turn user"
        );
        // Control: the same Python with the shared HOME runs both, so the check is not vacuous.
        assert!(shared_python(user.identity(), "pass")
            .await
            .unwrap()
            .status
            .success());
        assert!(
            std::path::Path::new(&site_mark).exists() && std::path::Path::new(&pth_mark).exists(),
            "control: the planted user site never runs"
        );
        for mark in [&site_mark, &pth_mark] {
            let _ = std::fs::remove_file(mark);
        }
        for name in ["usercustomize.py", "sibling.pth"] {
            std::fs::remove_file(site.join(name)).unwrap();
        }
        std::fs::remove_file(sibling_config).unwrap();
        assert!(
            !std::path::Path::new(&hook_mark).exists()
                && !std::path::Path::new(&fsmonitor_mark).exists(),
            "a planted program ran as the leased user"
        );
        assert!(
            !std::path::Path::new(&filter_mark).exists()
                && !std::path::Path::new(&ssh_mark).exists(),
            "the checkout's config ran a program as the leased user"
        );
        assert!(
            !std::path::Path::new(&format!("{filter_mark}-credential")).exists(),
            "the checkout's credential helper ran as the leased user"
        );
        // Control: the same git run by the repository's owner with its own config does run them, so the check is not vacuous.
        let control = crate::isolation::command_as(Some((10003, 10002)), "/usr/bin/git")
            .args([
                "-C",
                &workspace.display().to_string(),
                "-c",
                "user.name=c",
                "-c",
                "user.email=c@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "control",
            ])
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .output()
            .await
            .unwrap();
        assert!(
            control.status.success(),
            "{}",
            String::from_utf8_lossy(&control.stderr)
        );
        assert!(
            std::path::Path::new(&hook_mark).exists()
                && std::path::Path::new(&fsmonitor_mark).exists(),
            "control: the planted programs never run"
        );
        for mark in [&hook_mark, &fsmonitor_mark] {
            let _ = std::fs::remove_file(mark);
        }
        assert_eq!(
            std::fs::metadata(format!("/proc/{pid}")).unwrap().uid(),
            user.uid
        );
        let probe = r#"import json,os,pathlib,signal,sys,urllib.request
pid,private,url,token=sys.argv[1:]
r={}
for name,path in [('environment','/proc/'+pid+'/environ'),('fd','/proc/'+pid+'/fd'),('open_fd','/proc/'+pid+'/fd/3'),('private',private)]:
 try:
  if name=='fd': os.listdir(path)
  else: pathlib.Path(path).read_bytes()
  r[name]=True
 except OSError: r[name]=False
try: os.kill(int(pid),signal.SIGTERM); r['signal']=True
except PermissionError: r['signal']=False
for name,bearer in [('relay_without','guessed'),('relay_with',token)]:
 try:
  req=urllib.request.Request(url+'/chat/completions',data=b'{}',headers={'Authorization':'Bearer '+bearer})
  with urllib.request.urlopen(req,timeout=3) as response: r[name]=response.status==200
 except Exception: r[name]=False
print(json.dumps(r))
"#;
        // An original shared-user fixture makes the same probe succeed. This prevents an environmental
        // /proc restriction or a broken HTTP probe from turning all of the denials into vacuous passes.
        let (control_gateway, control_seen) = upstream(SSE.to_vec()).await;
        let mut control_relay = start(&control_gateway, KEY.into(), None).await.unwrap();
        let mut control = crate::isolation::command(crate::env::python())
            .args(["-u", "-c", "import os,sys,time; f=open(sys.argv[1]); print(os.getpid(),flush=True); time.sleep(300)", &old.display().to_string()])
            .env_clear().env("SYNTHETIC_ENV", "SYNTHETIC-CONTROL").stdout(std::process::Stdio::piped()).spawn().unwrap();
        let mut control_pid = String::new();
        BufReader::new(control.stdout.take().unwrap())
            .read_line(&mut control_pid)
            .await
            .unwrap();
        let control_result = crate::isolation::command(crate::env::python())
            .args([
                "-c",
                probe,
                control_pid.trim(),
                &old.display().to_string(),
                &control_relay.url,
                &control_relay.token,
            ])
            .env_clear()
            .output()
            .await
            .unwrap();
        assert!(control_result.status.success());
        let baseline: Value = serde_json::from_slice(&control_result.stdout).unwrap();
        for key in [
            "environment",
            "fd",
            "open_fd",
            "private",
            "signal",
            "relay_with",
        ] {
            assert_eq!(
                baseline[key], true,
                "original shared-user control: {baseline}"
            );
        }
        assert_eq!(control_seen.lock().unwrap().len(), 1);
        control_relay.stop().await;
        let _ = control.wait().await;
        for id in [(10003, 10002), other.identity()] {
            let result = crate::isolation::command_as(Some(id), crate::env::python())
                .args([
                    "-c",
                    probe,
                    &pid.to_string(),
                    &private.display().to_string(),
                    &relay.url,
                    &relay.token,
                ])
                .env_clear()
                .output()
                .await
                .unwrap();
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
            let r: Value = serde_json::from_slice(&result.stdout).unwrap();
            assert!(
                r.as_object().unwrap().values().all(|v| v == false),
                "sibling {id:?}: {r}"
            );
        }
        // The supervisor hands the leased user its own credential socket; the bot user and a sibling turn cannot reach it.
        std::env::set_var(
            "TICO_RUNNER_CRED_SOCKET",
            "/run/tico-runner/probe-credential.sock",
        );
        let client = crate::client::Client::new("http://127.0.0.1:9", "synthetic", 5, 0).unwrap();
        let shared_socket = crate::gitcred::CredentialSocket::serve(
            client,
            std::sync::Arc::new(crate::gitcred::TokenCache::new()),
        )
        .unwrap();
        let mut socket_env = crate::env::Env::new();
        socket_env.insert(
            crate::gitcred::SOCKET_ENV.into(),
            shared_socket.path.display().to_string(),
        );
        let turn_socket = shared_socket
            .serve_for(
                &mut socket_env,
                &user.dir.join("git-credential.sock"),
                user.identity(),
            )
            .unwrap();
        assert_eq!(
            std::fs::symlink_metadata(&turn_socket.path).unwrap().uid(),
            user.uid
        );
        let ask = "import socket,sys\ns=socket.socket(socket.AF_UNIX)\ntry: s.connect(sys.argv[1])\nexcept PermissionError: print('denied'); sys.exit(0)\ns.sendall(b'probe\\n'); print(s.makefile().readline().strip())";
        for (id, expected) in [
            (user.identity(), "bad request"),
            ((10003, 10002), "denied"),
            (other.identity(), "denied"),
        ] {
            let asked = crate::isolation::command_as(Some(id), crate::env::python())
                .args(["-c", ask, &socket_env[crate::gitcred::SOCKET_ENV]])
                .env_clear()
                .output()
                .await
                .unwrap();
            assert!(
                asked.status.success(),
                "{id:?}: {}",
                String::from_utf8_lossy(&asked.stderr)
            );
            assert!(
                String::from_utf8_lossy(&asked.stdout).contains(expected),
                "{id:?}: {}",
                String::from_utf8_lossy(&asked.stdout)
            );
        }
        let socket_path = turn_socket.path.clone();
        user.hold_socket(turn_socket); // as execute does: the lease closes it before the UID returns
        let allowed = crate::isolation::command_as(Some(user.identity()), crate::env::python())
            .args(["-c", "import sys,urllib.request; r=urllib.request.Request(sys.argv[1]+'/chat/completions',data=b'{}',headers={'Authorization':'Bearer '+sys.argv[2]}); print(urllib.request.urlopen(r,timeout=3).status)", &relay.url, &relay.token])
            .env_clear().output().await.unwrap();
        assert!(
            allowed.status.success(),
            "{}",
            String::from_utf8_lossy(&allowed.stderr)
        );
        assert_eq!(String::from_utf8_lossy(&allowed.stdout).trim(), "200");
        assert_eq!(seen.lock().unwrap().len(), 1);
        let dir = user.dir.clone();
        let uid = user.uid;
        eprintln!("probe: siblings denied; cleaning up");
        relay.stop().await;
        grant_vault.remove_files();
        user.permit_reuse();
        drop(user);
        assert!(
            !socket_path.exists(),
            "the turn's credential socket outlives its lease"
        );
        assert!(
            !child.wait().await.unwrap().success(),
            "detached process survives cleanup"
        );
        let survivors: Vec<_> = std::fs::read_dir("/proc")
            .unwrap()
            .flatten()
            .filter(|e| {
                e.file_name().to_string_lossy().parse::<u32>().is_ok()
                    && e.metadata().is_ok_and(|m| m.uid() == uid)
            })
            .filter(|e| {
                !std::fs::read_to_string(e.path().join("stat"))
                    .unwrap_or_default()
                    .rsplit(')')
                    .next()
                    .unwrap_or_default()
                    .trim_start()
                    .starts_with('Z')
            })
            .map(|e| e.file_name())
            .collect();
        assert!(
            survivors.is_empty(),
            "turn user {uid} still runs {survivors:?}"
        );
        if let Ok(left) = std::fs::read_dir(&dir) {
            for entry in left.flatten() {
                eprintln!(
                    "probe: left in the private directory: {:?} {:?}",
                    entry.file_name(),
                    entry.metadata().map(|m| (m.uid(), m.mode()))
                );
            }
        }
        assert!(!dir.exists() && !tmp.exists() && !shm.exists());
        assert_eq!(written.metadata().unwrap().uid(), 10003);
        let next = crate::isolation::command("/bin/sh")
            .args([
                "-c",
                "cat \"$1\"; echo next >> \"$1\"",
                "fixture",
                &written.display().to_string(),
            ])
            .env_clear()
            .output()
            .await
            .unwrap();
        assert!(
            next.status.success(),
            "next bot turn must edit an owner-only file"
        );
        let mut reused = crate::turn_users::Lease::take().unwrap();
        assert_eq!(reused.uid, uid, "a turn that left a process behind must leave its user swept and reusable, not quarantined");
        // Even the next borrower of the same UID cannot use a revoked relay.
        assert!(TcpStream::connect((
            "127.0.0.1",
            url::Url::parse(&relay.url).unwrap().port().unwrap()
        ))
        .await
        .is_err());
        // The next borrower binds the same fixed socket path, and keeps it until its own lease ends.
        let again = shared_socket
            .serve_for(&mut crate::env::Env::new(), &socket_path, reused.identity())
            .unwrap();
        reused.hold_socket(again);
        let asked = crate::isolation::command_as(Some(reused.identity()), crate::env::python())
            .args(["-c", ask, &socket_path.display().to_string()])
            .env_clear()
            .output()
            .await
            .unwrap();
        assert!(
            String::from_utf8_lossy(&asked.stdout).contains("bad request"),
            "reused: {}{}",
            String::from_utf8_lossy(&asked.stdout),
            String::from_utf8_lossy(&asked.stderr)
        );
        // A user kept with an idle pi (hosts/pi.rs Held) goes back the same way when that pi goes, its relay revoked;
        // `next` below takes it again.
        let kept = start_for_user(&gateway, KEY.into(), None, Some(reused.uid))
            .await
            .unwrap();
        let kept_port = url::Url::parse(&kept.url).unwrap().port().unwrap();
        crate::hosts::pi::Held {
            user: Some(reused),
            relay: Some(kept),
        }
        .end()
        .await;
        assert!(TcpStream::connect(("127.0.0.1", kept_port)).await.is_err());
        assert!(!socket_path.exists());
        drop(shared_socket);
        // A second name for a turn-owned temp file must not survive readable, nor return its UID to the pool.
        let (first, second) = (
            format!("/tmp/tico-turn-link-{}", uuid::Uuid::new_v4().simple()),
            format!("/tmp/tico-turn-link-{}", uuid::Uuid::new_v4().simple()),
        );
        let linked = crate::isolation::command_as(Some(other.identity()), "/bin/sh")
            .args([
                "-c",
                "umask 002; echo SYNTHETIC-LINKED > \"$1\"; ln \"$1\" \"$2\"",
                "fixture",
                &first,
                &second,
            ])
            .env_clear()
            .output()
            .await
            .unwrap();
        assert!(
            linked.status.success(),
            "{}",
            String::from_utf8_lossy(&linked.stderr)
        );
        let quarantined = other.uid;
        let mut other = other;
        other.permit_reuse();
        drop(other);
        for name in [&first, &second] {
            if let Ok(info) = std::fs::symlink_metadata(name) {
                assert!(
                    info.uid() != quarantined && info.mode() & 0o777 == 0,
                    "{name} survives readable: {:o}",
                    info.mode()
                );
                std::fs::remove_file(name).unwrap();
            }
        }
        let mut next = crate::turn_users::Lease::take().unwrap();
        assert_ne!(
            next.uid, quarantined,
            "a UID with leftover names must stay quarantined"
        );
        assert!(crate::turn_users::Lease::take().is_err());
        // A turn-owned directory that git or cargo removes in the middle of the sweep costs the pool no slot.
        let vanishing = root.join("vanishing");
        std::fs::create_dir(&vanishing).unwrap();
        std::os::unix::fs::lchown(&vanishing, Some(next.uid), Some(10002)).unwrap();
        let (uid, gone) = (next.uid, vanishing.clone());
        crate::turn_users::beside::on("vanishing", move |step| {
            if step == "open" {
                std::fs::remove_dir(&gone).unwrap();
            }
        });
        next.permit_reuse();
        drop(next);
        assert!(!vanishing.exists());
        let mut next = crate::turn_users::Lease::take().unwrap();
        assert_eq!(next.uid, uid);
        next.permit_reuse();
        drop(next);
        std::fs::remove_dir_all(root).unwrap();
    }
}
