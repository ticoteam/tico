//! A proxied tool's attempt token stays with this runner: the turn is given a stand-in and this relay's address instead.
//!
//! The server hands each attempt a proxy token for each proxied tool (backend/tool_proxy.py `mint`: `tpx1.<claims>.<mac>`,
//! bound to the attempt), in the key's own variable, and the proxy's address in `TICO_TOOL_<ID>_URL`. A harness the
//! runner keeps between turns (crate::keeper, hosts/pi.rs Pool) is started with one environment, so a token in it would
//! be the first attempt's on every later turn, and a new token is a new environment: the kept process could never be
//! taken. So the turn's variable holds a stand-in, the same for every attempt of the bot's conversation (`stand_in`), and
//! the proxy's address names this relay on 127.0.0.1. The relay swaps the stand-in for the attempt's own token, wherever
//! the call carries it (any header, either half of Basic, the query), and passes the call to the server's tool proxy.
//!
//! The stand-in opens nothing by itself: the server refuses it (it is not signed there), and the relay knows it only while
//! an attempt lends it a token (`Lease`, held by the turn's crate::env::Vault). Once the turn is over the lease is gone,
//! and every call with the stand-in is refused here, so a kept process holds no live token between turns. Only calls
//! under the tool proxy's path pass; a redirect is never followed.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use base64::Engine;
use regex::Regex;
use tokio::io::AsyncWriteExt;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Semaphore, SemaphorePermit};

use crate::gateway_relay::{read_head, read_some, reserve, write, write_piece, Head, BODY_TIME};

/// The server's tool proxy path (backend/tool_proxy.py PREFIX): the only calls the relay passes on.
pub const PREFIX: &str = "/api/v2/tool-proxy/";
use crate::gateway_relay::MAX_HEAD;
/// The tool proxy's own body limit (backend/tool_proxy.py MAX_BODY).
const MAX_BODY: usize = 25 * 1024 * 1024;
/// Calls the relay serves at once; a call past it is answered 503 at once. Every turn on the computer shares this one
/// relay, and a proxied MCP server's session holds a call open for its event stream, so it is past
/// crate::gateway_relay::CALLS, which is one turn's. It stays under the calls a server takes on one HTTP/2 connection
/// (250 for Go's, Caddy's), past which a call would wait with no answer.
const CALLS: usize = 128;
/// How much of an answer the server may send ahead of its caller's reading.
const WINDOW: u32 = 512 * 1024;
/// Request headers never passed on: what belongs to the turn's connection to the relay alone.
const DROP_REQUEST: &[&str] = &[
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "expect",
    "keep-alive",
    "te",
    "trailer",
    "upgrade",
    "proxy-authorization",
    "proxy-connection",
];
/// Response headers never passed back: the relay's answer ends when it closes the connection.
const DROP_RESPONSE: &[&str] = &[
    "connection",
    "keep-alive",
    "transfer-encoding",
    "proxy-authenticate",
    "trailer",
    "upgrade",
    "te",
];

fn token_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    // backend/tool_proxy.py TOKEN_RE: a stand-in has the same shape, so whatever scrubs a token scrubs it too.
    R.get_or_init(|| Regex::new(r"tpx1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+").unwrap())
}

/// Whether `token` is a proxy token bound to an attempt (its claims name one, `a`): only those are relayed. A watcher's
/// or an agent's token (`r`, `g`) lasts its own TTL and is never kept in a harness, so it goes to the turn as it is.
pub fn attempt_token(token: &str) -> bool {
    claims(token).is_some_and(|c| c.get("a").is_some_and(|a| !a.is_null()))
}

/// A proxy token's claims, read (never checked: only the server can).
fn claims(token: &str) -> Option<serde_json::Value> {
    let mut parts = token.strip_prefix("tpx1.")?.split('.');
    let (Some(body), Some(mac), None) = (parts.next(), parts.next(), parts.next()) else {
        return None;
    };
    if mac.is_empty() {
        return None;
    }
    let bytes = base64::engine::general_purpose::URL_SAFE_NO_PAD
        .decode(body)
        .ok()?;
    serde_json::from_slice::<serde_json::Value>(&bytes)
        .ok()
        .filter(serde_json::Value::is_object)
}

/// The claims part of a stand-in for `token`: its tool alone (`t`), which `tico tool call` reads to find the variable
/// holding a tool's token (clients/tool_call.py `find`); never the attempt, which changes each time.
fn stand_in_claims(token: &str) -> String {
    let tool = claims(token).map(|c| c["t"].clone()).unwrap_or_default();
    base64::engine::general_purpose::URL_SAFE_NO_PAD
        .encode(serde_json::json!({"t": tool}).to_string())
}

/// What an attempt lent one stand-in: its token, and the server address its tool proxy is reached by.
struct Lent {
    id: u64,
    token: String,
    upstream: String,
}

/// The runner's one relay (`shared`).
pub struct Relay {
    base: String,
    /// Makes each conversation's stand-ins; never leaves this process, and new at each start.
    secret: [u8; 32],
    lent: Mutex<HashMap<String, Lent>>,
    next: AtomicU64,
}

impl Relay {
    /// `http://127.0.0.1:<port>`: a proxied tool's address with this in place of the server's.
    pub fn base(&self) -> &str {
        &self.base
    }

    /// The stand-in for the token of the variable `name`, to the proxy at `upstream`, in the conversation `scope` (its bot
    /// and session): the same for each of its attempts while this runner runs.
    fn stand_in(&self, scope: &str, name: &str, token: &str, upstream: &str) -> String {
        let body = stand_in_claims(token);
        let key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, &self.secret);
        let tag = ring::hmac::sign(
            &key,
            format!("{scope}\n{name}\n{upstream}\n{body}").as_bytes(),
        );
        format!("tpx1.{body}.{}", hex::encode(tag.as_ref()))
    }

    /// Lend `token` under the conversation's stand-in until the lease drops. A stand-in another attempt still holds (two
    /// attempts of one conversation at once) is never taken over: this one gets a stand-in of its own, so its harness
    /// starts cold rather than calling with the other attempt's token.
    pub fn lend(self: &Arc<Self>, scope: &str, name: &str, token: &str, upstream: &str) -> Lease {
        let mut stand_in = self.stand_in(scope, name, token, upstream);
        let id = self.next.fetch_add(1, Ordering::SeqCst);
        let mut lent = lock(&self.lent);
        if lent.contains_key(&stand_in) {
            stand_in = format!(
                "tpx1.{}.{}{}",
                stand_in_claims(token),
                uuid::Uuid::new_v4().simple(),
                uuid::Uuid::new_v4().simple()
            );
        }
        lent.insert(
            stand_in.clone(),
            Lent {
                id,
                token: token.to_string(),
                upstream: upstream.trim_end_matches('/').to_string(),
            },
        );
        Lease {
            relay: self.clone(),
            stand_in,
            id,
        }
    }

    /// The first stand-in lent now among `places`, with its token and upstream.
    fn find<'a>(&self, places: impl Iterator<Item = &'a str>) -> Option<(String, String, String)> {
        let lent = lock(&self.lent);
        for place in places {
            for m in token_re().find_iter(place) {
                if let Some(l) = lent.get(m.as_str()) {
                    return Some((m.as_str().to_string(), l.token.clone(), l.upstream.clone()));
                }
            }
        }
        None
    }
}

fn lock<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|p| p.into_inner())
}

/// One attempt's token lent under a stand-in: dropped (with the turn's vault), the stand-in opens nothing again.
pub struct Lease {
    relay: Arc<Relay>,
    stand_in: String,
    id: u64,
}

impl Lease {
    pub fn stand_in(&self) -> &str {
        &self.stand_in
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        let mut lent = lock(&self.relay.lent);
        if lent.get(&self.stand_in).is_some_and(|l| l.id == self.id) {
            lent.remove(&self.stand_in);
        }
    }
}

/// The runner's relay, started on first use on a thread of its own (its calls never wait for a turn's work), or None
/// when it cannot listen: the turn then gets its tokens as they are.
pub fn shared() -> Option<Arc<Relay>> {
    static SHARED: OnceLock<Option<Arc<Relay>>> = OnceLock::new();
    SHARED
        .get_or_init(|| match start() {
            Ok(relay) => Some(relay),
            Err(e) => {
                crate::util::log(&format!(
                    "Tico runner: proxied tools get their tokens directly, the tool relay cannot start: {e}"
                ));
                None
            }
        })
        .clone()
}

/// Every call shares one HTTP/2 connection to a server, so the connection has room for a full window of each: a few
/// callers that stopped reading would otherwise fill it and hold up every other turn's answers.
fn client() -> reqwest::ClientBuilder {
    crate::tls::http_builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(30))
        .http2_initial_stream_window_size(WINDOW)
        .http2_initial_connection_window_size(WINDOW * CALLS as u32)
}

fn start() -> Result<Arc<Relay>, String> {
    let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).map_err(|e| e.to_string())?;
    listener.set_nonblocking(true).map_err(|e| e.to_string())?;
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();
    let mut secret = [0u8; 32];
    ring::rand::SecureRandom::fill(&ring::rand::SystemRandom::new(), &mut secret)
        .map_err(|_| "no random source".to_string())?;
    let relay = Arc::new(Relay {
        base: format!("http://127.0.0.1:{port}"),
        secret,
        lent: Mutex::new(HashMap::new()),
        next: AtomicU64::new(1),
    });
    let client = client().build().map_err(|e| e.to_string())?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|e| e.to_string())?;
    let serving = relay.clone();
    let room = Arc::new(Semaphore::new(CALLS));
    std::thread::Builder::new()
        .name("tico-tool-relay".into())
        .spawn(move || {
            runtime.block_on(async move {
                let Ok(listener) = TcpListener::from_std(listener) else {
                    return;
                };
                loop {
                    match listener.accept().await {
                        Ok((socket, _)) => {
                            // Past CALLS open calls, a call is answered busy at once.
                            let Ok(permit) = room.clone().try_acquire_owned() else {
                                let mut socket = socket;
                                tokio::spawn(async move {
                                    let _ = answer(&mut socket, BUSY.0, BUSY.1).await;
                                });
                                continue;
                            };
                            let (relay, client) = (serving.clone(), client.clone());
                            tokio::spawn(async move {
                                let _ = serve(socket, &relay, &client).await;
                                drop(permit);
                            });
                        }
                        Err(_) => tokio::time::sleep(Duration::from_millis(50)).await,
                    }
                }
            })
        })
        .map_err(|e| e.to_string())?;
    Ok(relay)
}

async fn answer(socket: &mut TcpStream, status: u16, message: &str) -> std::io::Result<()> {
    let body =
        serde_json::json!({"error": {"message": message, "type": "tico_tool_relay"}}).to_string();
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

/// `value` with the stand-in swapped for the token, Basic credentials decoded to find it.
fn swapped(name: &str, value: &str, stand_in: &str, token: &str) -> String {
    if name == "authorization" {
        if let Some((kind, encoded)) = value.split_once(' ') {
            if kind.eq_ignore_ascii_case("basic") {
                let engine = base64::engine::general_purpose::STANDARD;
                if let Ok(decoded) = engine.decode(encoded.trim()) {
                    let text = String::from_utf8_lossy(&decoded);
                    if text.contains(stand_in) {
                        return format!("{kind} {}", engine.encode(text.replace(stand_in, token)));
                    }
                }
            }
        }
    }
    value.replace(stand_in, token)
}

/// The text of a Basic Authorization header, decoded, for `find`.
fn basic(value: &str) -> Option<String> {
    let (kind, encoded) = value.split_once(' ')?;
    if !kind.eq_ignore_ascii_case("basic") {
        return None;
    }
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(encoded.trim())
        .ok()?;
    Some(String::from_utf8_lossy(&decoded).into_owned())
}

/// More bytes from `socket` onto `buf`: false at its end.
async fn fill(socket: &mut TcpStream, buf: &mut Vec<u8>) -> std::io::Result<bool> {
    Ok(read_some(socket, buf).await? > 0)
}

const BUSY: (u16, &str) = (503, "This computer is relaying too much at once");

/// Room for `bytes` more of a body, added to what `room` holds already.
/// `room` grown to hold a body of `total` bytes so far.
async fn grow(
    room: &mut Option<SemaphorePermit<'static>>,
    total: usize,
) -> Result<(), (u16, &'static str)> {
    let held = room.as_ref().map_or(0, |r| r.num_permits() * 1024);
    if total <= held {
        return Ok(());
    }
    let more = reserve(total - held).await.ok_or(BUSY)?;
    match room {
        Some(held) => held.merge(more),
        None => *room = Some(more),
    }
    Ok(())
}

/// The request body after its head (`rest`): by Content-Length, or chunked, with the room it holds in the relays'
/// shared body budget. Err with the status to answer.
async fn body(
    socket: &mut TcpStream,
    rest: Vec<u8>,
    chunked: bool,
    length: Option<&str>,
) -> Result<(Vec<u8>, Option<SemaphorePermit<'static>>), (u16, &'static str)> {
    let mut room = None;
    let body = read_body(socket, rest, chunked, length, &mut room).await?;
    Ok((body, room))
}

async fn read_body(
    socket: &mut TcpStream,
    mut rest: Vec<u8>,
    chunked: bool,
    length: Option<&str>,
    room: &mut Option<SemaphorePermit<'static>>,
) -> Result<Vec<u8>, (u16, &'static str)> {
    let short = (400, "The request ended early");
    if !chunked {
        let length = match length {
            None => 0,
            Some(l) => l
                .parse::<usize>()
                .map_err(|_| (400, "Bad Content-Length"))?,
        };
        if length > MAX_BODY {
            return Err((413, "Request too large"));
        }
        grow(room, length).await?;
        while rest.len() < length {
            if !fill(socket, &mut rest).await.map_err(|_| short)? {
                return Err(short);
            }
        }
        rest.truncate(length);
        return Ok(rest);
    }
    let mut out = vec![];
    loop {
        let line = loop {
            if let Some(i) = crate::gateway_relay::find(&rest, b"\r\n") {
                break i;
            }
            if rest.len() > 1024 || !fill(socket, &mut rest).await.map_err(|_| short)? {
                return Err((400, "Bad chunked body"));
            }
        };
        let size = String::from_utf8_lossy(&rest[..line]);
        let size = size.split(';').next().unwrap_or_default().trim();
        let size = usize::from_str_radix(size, 16).map_err(|_| (400, "Bad chunked body"))?;
        rest.drain(..line + 2);
        if size == 0 {
            // Trailers, if any, end with an empty line; none of them is passed on.
            while !(rest.starts_with(b"\r\n")
                || crate::gateway_relay::find(&rest, b"\r\n\r\n").is_some())
            {
                if rest.len() > MAX_HEAD || !fill(socket, &mut rest).await.map_err(|_| short)? {
                    break;
                }
            }
            return Ok(out);
        }
        if size > MAX_BODY.saturating_sub(out.len()) {
            return Err((413, "Request too large"));
        }
        grow(room, out.len() + size).await?;
        while rest.len() < size + 2 {
            if !fill(socket, &mut rest).await.map_err(|_| short)? {
                return Err(short);
            }
        }
        out.extend_from_slice(&rest[..size]);
        rest.drain(..size + 2);
    }
}

/// The server's address for a call to `target`: under the server's tool proxy, and still there once the address is
/// read as a URL. A path with a `.` or `..` segment (written plainly or percent-encoded), a backslash, an encoded slash,
/// a fragment, a space or a control character is refused: a URL parser would read it as a path elsewhere on the server.
fn forward_url(upstream: &str, target: &str) -> Option<reqwest::Url> {
    if target
        .chars()
        .any(|c| c.is_whitespace() || c.is_control() || c == '\\' || c == '#')
    {
        return None;
    }
    let path = target.split('?').next().unwrap_or_default();
    let lower = path.to_ascii_lowercase();
    if !path.starts_with(PREFIX) || lower.contains("%2f") || lower.contains("%5c") {
        return None;
    }
    if lower
        .split('/')
        .map(|segment| segment.replace("%2e", "."))
        .any(|segment| segment == "." || segment == "..")
    {
        return None;
    }
    let base = reqwest::Url::parse(upstream).ok()?;
    let url = reqwest::Url::parse(&format!("{}{target}", upstream.trim_end_matches('/'))).ok()?;
    let under = format!("{}{PREFIX}", base.path().trim_end_matches('/'));
    (url.scheme() == base.scheme()
        && url.host_str() == base.host_str()
        && url.port_or_known_default() == base.port_or_known_default()
        && url.username() == base.username()
        && url.password() == base.password()
        && url.path().starts_with(&under))
    .then_some(url)
}

/// One call: read it, find the stand-in an attempt lent, swap in its token, send it to the server's tool proxy and
/// stream the answer back.
async fn serve(
    mut socket: TcpStream,
    relay: &Relay,
    client: &reqwest::Client,
) -> std::io::Result<()> {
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
    let decoded: Vec<String> = headers
        .iter()
        .filter(|(k, _)| k == "authorization")
        .filter_map(|(_, v)| basic(v))
        .collect();
    let places = std::iter::once(target.as_str())
        .chain(headers.iter().map(|(_, v)| v.as_str()))
        .chain(decoded.iter().map(String::as_str));
    let Some((stand_in, token, upstream)) = relay.find(places) else {
        return answer(
            &mut socket,
            401,
            "No running turn holds this tool token: it opens nothing between turns",
        )
        .await;
    };
    if !target.starts_with(PREFIX) {
        return answer(
            &mut socket,
            404,
            "This relay passes on Tico tool proxy calls only",
        )
        .await;
    }
    let Some(url) = forward_url(&upstream, &target.replace(&stand_in, &token)) else {
        return answer(&mut socket, 400, "Not a Tico tool proxy path").await;
    };
    let Ok(method) = reqwest::Method::from_bytes(method.as_bytes()) else {
        return answer(&mut socket, 405, "Unknown method").await;
    };
    if header("expect").is_some_and(|e| e.eq_ignore_ascii_case("100-continue")) {
        write(&mut socket, b"HTTP/1.1 100 Continue\r\n\r\n").await?;
    }
    let chunked =
        header("transfer-encoding").is_some_and(|t| t.to_ascii_lowercase().contains("chunked"));
    let rest = buf[end + 4..].to_vec();
    drop(buf);
    let reading = body(&mut socket, rest, chunked, header("content-length"));
    let (body, room) = match tokio::time::timeout(BODY_TIME, reading).await {
        Ok(Ok(read)) => read,
        Ok(Err((status, why))) => return answer(&mut socket, status, why).await,
        Err(_) => return answer(&mut socket, 408, "The request body took too long").await,
    };
    let mut request = client.request(method.clone(), url).body(body);
    for (k, v) in &headers {
        if !DROP_REQUEST.contains(&k.as_str()) {
            request = request.header(k.as_str(), swapped(k, v, &stand_in, &token));
        }
    }
    let sent = request.send().await;
    // The body is sent: the room it held is free while the answer streams.
    drop(room);
    let mut response = match sent {
        Ok(r) => r,
        Err(_) => return answer(&mut socket, 502, "Tico's tool proxy did not answer").await,
    };
    let status = response.status();
    let mut out = format!(
        "HTTP/1.1 {} {}\r\n",
        status.as_u16(),
        status.canonical_reason().unwrap_or("")
    );
    for (k, v) in response.headers() {
        if !DROP_RESPONSE.contains(&k.as_str()) {
            if let Ok(v) = v.to_str() {
                out.push_str(&format!("{k}: {v}\r\n"));
            }
        }
    }
    out.push_str("Connection: close\r\n\r\n");
    write(&mut socket, out.as_bytes()).await?;
    if method != reqwest::Method::HEAD {
        if let Err(e) = pass_on(&mut socket, &mut response).await {
            // An answer with no length ends where the connection closes, so a cut one must not close cleanly: the caller
            // would take what it got (half an export) as the whole.
            let _ = socket.set_zero_linger();
            return Err(e);
        }
    }
    socket.shutdown().await
}

/// The answer's body to the caller as it comes; Err when either side ends it early.
async fn pass_on(socket: &mut TcpStream, response: &mut reqwest::Response) -> std::io::Result<()> {
    while let Some(bytes) = response.chunk().await.map_err(std::io::Error::other)? {
        write_piece(socket, &bytes).await?;
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use tokio::io::AsyncReadExt;

    /// A proxy token bound to `attempt`, as the server mints one (the mac is not checked here).
    pub(crate) fn attempt_token_for(attempt: &str) -> String {
        let claims =
            serde_json::json!({"a": attempt, "s": "bot:ops", "t": "close-crm"}).to_string();
        format!(
            "tpx1.{}.synthetic-mac-{attempt}",
            base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(claims)
        )
    }

    /// A fake Tico server on 127.0.0.1: answers 200 with "ok" and keeps each request it got, head and body.
    pub(crate) async fn upstream() -> (String, Arc<Mutex<Vec<String>>>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let seen = Arc::new(Mutex::new(vec![]));
        let kept = seen.clone();
        tokio::spawn(async move {
            loop {
                let Ok((mut socket, _)) = listener.accept().await else {
                    return;
                };
                let mut buf = vec![];
                loop {
                    if !fill(&mut socket, &mut buf).await.unwrap_or(false) {
                        break;
                    }
                    let text = String::from_utf8_lossy(&buf).to_string();
                    let complete = text.find("\r\n\r\n").is_some_and(|i| {
                        let len = text[..i]
                            .lines()
                            .find_map(|l| {
                                l.to_ascii_lowercase()
                                    .strip_prefix("content-length:")
                                    .map(|v| v.trim().parse::<usize>().unwrap_or(0))
                            })
                            .unwrap_or(0);
                        buf.len() >= i + 4 + len
                    });
                    if complete {
                        break;
                    }
                }
                kept.lock()
                    .unwrap()
                    .push(String::from_utf8_lossy(&buf).to_string());
                let _ = socket
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nX-Vendor: yes\r\n\r\nok")
                    .await;
                let _ = socket.shutdown().await;
            }
        });
        (format!("http://127.0.0.1:{port}"), seen)
    }

    /// One raw request to the relay at `base`; the whole answer.
    pub(crate) async fn call(base: &str, request: &str) -> String {
        let mut socket = TcpStream::connect(base.trim_start_matches("http://"))
            .await
            .unwrap();
        socket.write_all(request.as_bytes()).await.unwrap();
        let mut out = vec![];
        let _ = socket.read_to_end(&mut out).await;
        String::from_utf8_lossy(&out).to_string()
    }

    pub(crate) fn get(path: &str, auth: &str) -> String {
        format!("GET {path} HTTP/1.1\r\nHost: x\r\nAuthorization: {auth}\r\n\r\n")
    }

    #[test]
    fn only_a_token_bound_to_an_attempt_is_relayed() {
        assert!(attempt_token(&attempt_token_for("att-1")));
        // The stand-in names its tool as the token does (`tico tool call` finds it by that), and no attempt.
        let stand_in =
            shared()
                .unwrap()
                .stand_in("ops\nc1", "K", &attempt_token_for("att-1"), "http://x");
        assert_eq!(
            claims(&stand_in),
            Some(serde_json::json!({"t": "close-crm"}))
        );
        assert!(
            !attempt_token(&stand_in) && token_re().find(&stand_in).unwrap().as_str() == stand_in
        );
        let watcher = format!(
            "tpx1.{}.mac",
            base64::engine::general_purpose::URL_SAFE_NO_PAD
                .encode(r#"{"e":1,"r":"runner-1","s":"bot:ops","t":"x"}"#)
        );
        assert!(!attempt_token(&watcher));
        assert!(!attempt_token("tpx1.synthetic.token"));
        assert!(!attempt_token("plain-key"));
    }

    /// The stand-in is the conversation's for every attempt, another conversation's differs, and the token behind it is
    /// the attempt's that holds the lease: none once it is let go.
    #[tokio::test]
    async fn a_stand_in_carries_only_the_lending_attempts_token_and_nothing_after() {
        let relay = shared().unwrap();
        let (server, seen) = upstream().await;
        let scope = format!("ops\nroom-{}", uuid::Uuid::new_v4().simple());
        let path = "/api/v2/tool-proxy/close-crm/v1/leads?api_key=";
        let first = relay.lend(&scope, "CLOSE_API_KEY", "tpx1.first.mac", &server);
        let stand_in = first.stand_in().to_string();
        assert!(token_re().is_match(&stand_in) && !stand_in.contains("first"));
        let other = relay.lend(
            "ops\nanother-room",
            "CLOSE_API_KEY",
            "tpx1.other.mac",
            &server,
        );
        assert_ne!(other.stand_in(), stand_in);
        // Bearer, either half of Basic, and the query: the stand-in is found and swapped wherever it is.
        let basic = base64::engine::general_purpose::STANDARD.encode(format!("{stand_in}:"));
        for request in [
            get(path, &format!("Bearer {stand_in}")),
            get(path, &format!("Basic {basic}")),
            get(&format!("{path}{stand_in}"), "none"),
        ] {
            let answer = call(relay.base(), &request).await;
            assert!(
                answer.starts_with("HTTP/1.1 200") && answer.ends_with("ok"),
                "{answer}"
            );
        }
        {
            let got = seen.lock().unwrap();
            assert_eq!(got.len(), 3);
            assert!(
                got[0].contains("authorization: Bearer tpx1.first.mac"),
                "{}",
                got[0]
            );
            let sent = base64::engine::general_purpose::STANDARD.encode("tpx1.first.mac:");
            assert!(
                got[1].contains(&format!("authorization: Basic {sent}")),
                "{}",
                got[1]
            );
            assert!(
                got[2].starts_with(&format!("GET {path}tpx1.first.mac ")),
                "{}",
                got[2]
            );
            assert!(got.iter().all(|r| !r.contains(&stand_in)));
        }
        // Between turns: refused here, and nothing reaches the server.
        drop(first);
        let refused = call(relay.base(), &get(path, &format!("Bearer {stand_in}"))).await;
        assert!(refused.starts_with("HTTP/1.1 401"), "{refused}");
        assert_eq!(seen.lock().unwrap().len(), 3);
        // The next attempt lends its own token under the same stand-in.
        let second = relay.lend(&scope, "CLOSE_API_KEY", "tpx1.second.mac", &server);
        assert_eq!(second.stand_in(), stand_in);
        let answer = call(relay.base(), &get(path, &format!("Bearer {stand_in}"))).await;
        assert!(answer.starts_with("HTTP/1.1 200"), "{answer}");
        assert!(seen.lock().unwrap()[3].contains("Bearer tpx1.second.mac"));
        // Two attempts of one conversation at once: the second never takes the first's stand-in over.
        let beside = relay.lend(&scope, "CLOSE_API_KEY", "tpx1.beside.mac", &server);
        assert_ne!(beside.stand_in(), stand_in);
        drop(beside);
        let answer = call(relay.base(), &get(path, &format!("Bearer {stand_in}"))).await;
        assert!(answer.starts_with("HTTP/1.1 200"), "{answer}");
        assert!(seen.lock().unwrap()[4].contains("Bearer tpx1.second.mac"));
    }

    /// The proxy's answer breaks off part way: the caller's read fails, never ends as if that were all of it.
    #[tokio::test]
    async fn an_answer_cut_short_is_an_error_to_the_caller_not_a_short_answer() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let server = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut head = vec![];
            while !head.ends_with(b"\r\n\r\n") {
                assert!(fill(&mut socket, &mut head).await.unwrap());
            }
            socket
                .write_all(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n")
                .await
                .unwrap();
        });
        let relay = shared().unwrap();
        let lease = relay.lend("ops\ncut", "K", "tpx1.cut.mac", &server);
        let mut socket = TcpStream::connect(relay.base().trim_start_matches("http://"))
            .await
            .unwrap();
        let request = get(
            "/api/v2/tool-proxy/close-crm/export",
            &format!("Bearer {}", lease.stand_in()),
        );
        socket.write_all(request.as_bytes()).await.unwrap();
        let read = socket.read_to_end(&mut vec![]).await;
        assert!(read.is_err(), "{read:?}");
    }

    /// Callers that stopped reading never use up the connection the other calls share: what the client tells an HTTP/2
    /// server it may send in all covers every call's own share.
    #[tokio::test]
    async fn paused_callers_leave_the_shared_connection_room() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let url = format!("http://{}/", listener.local_addr().unwrap());
        let http = client().http2_prior_knowledge().build().unwrap();
        let call = tokio::spawn(async move { http.get(url).send().await });
        let (mut socket, _) = listener.accept().await.unwrap();
        let windows = async {
            let mut preface = [0u8; 24];
            socket.read_exact(&mut preface).await.unwrap();
            // What a stream and the connection may be sent before the client says otherwise.
            let (mut stream, mut connection) = (65_535u32, 65_535u32);
            loop {
                let mut head = [0u8; 9];
                socket.read_exact(&mut head).await.unwrap();
                let len = u32::from_be_bytes([0, head[0], head[1], head[2]]);
                let mut frame = vec![0u8; len as usize];
                socket.read_exact(&mut frame).await.unwrap();
                match head[3] {
                    // SETTINGS: INITIAL_WINDOW_SIZE is 4.
                    4 => {
                        for s in frame.as_chunks::<6>().0.iter().filter(|s| s[..2] == [0, 4]) {
                            stream = u32::from_be_bytes(s[2..].try_into().unwrap());
                        }
                    }
                    // WINDOW_UPDATE of the connection (stream 0).
                    8 if head[5..] == [0; 4] => {
                        connection += u32::from_be_bytes(frame[..].try_into().unwrap());
                        return (stream, connection);
                    }
                    _ => {}
                }
            }
        };
        let (stream, connection) = tokio::time::timeout(Duration::from_secs(10), windows)
            .await
            .expect("the client never said what it may be sent");
        call.abort();
        assert!(
            connection as usize >= stream as usize * CALLS,
            "{connection} for {CALLS} calls of {stream}"
        );
    }

    /// Calls other turns hold open (an MCP server's event stream) do not turn this one's away.
    #[tokio::test]
    async fn more_open_calls_than_one_turn_may_have_leave_room_for_another() {
        let relay = shared().unwrap();
        let (server, _seen) = upstream().await;
        let lease = relay.lend("ops\nbusy", "K", "tpx1.busy.mac", &server);
        let mut open = vec![];
        for _ in 0..crate::gateway_relay::CALLS + 8 {
            let mut socket = TcpStream::connect(relay.base().trim_start_matches("http://"))
                .await
                .unwrap();
            socket.write_all(b"GET ").await.unwrap();
            open.push(socket);
        }
        let request = get(
            "/api/v2/tool-proxy/close-crm/v1/leads",
            &format!("Bearer {}", lease.stand_in()),
        );
        let answer = call(relay.base(), &request).await;
        assert!(answer.starts_with("HTTP/1.1 200"), "{answer}");
    }

    #[tokio::test]
    async fn only_tool_proxy_calls_pass_and_a_body_goes_through_whole() {
        let relay = shared().unwrap();
        let (server, seen) = upstream().await;
        let lease = relay.lend("ops\nbody", "K", "tpx1.live.mac", &server);
        let s = lease.stand_in().to_string();
        let elsewhere = call(relay.base(), &get("/api/v2/tasks", &format!("Bearer {s}"))).await;
        assert!(elsewhere.starts_with("HTTP/1.1 404"), "{elsewhere}");
        // Nor a path a URL parser would read as somewhere else on the server.
        for path in [
            "/api/v2/tool-proxy/../../../api/v2/tasks",
            "/api/v2/tool-proxy/close-crm/../../tasks",
            "/api/v2/tool-proxy/%2e%2e/%2E%2e/tasks",
            "/api/v2/tool-proxy/.%2e/x",
            "/api/v2/tool-proxy/./x",
            "/api/v2/tool-proxy/x\\..\\..\\tasks",
            "/api/v2/tool-proxy/x%2f..%2f..%2ftasks",
            "/api/v2/tool-proxy/x%5c..%5ctasks",
        ] {
            let refused = call(relay.base(), &get(path, &format!("Bearer {s}"))).await;
            assert!(refused.starts_with("HTTP/1.1 400"), "{path}: {refused}");
        }
        assert!(
            seen.lock().unwrap().is_empty(),
            "a refused path reached the server"
        );
        assert!(forward_url(
            "http://server:8080",
            "/api/v2/tool-proxy/close-crm/v1/leads?q=a.b"
        )
        .is_some());
        assert!(forward_url(
            "http://server:8080/hub",
            "/api/v2/tool-proxy/close-crm/v1/leads"
        )
        .is_some_and(|u| u.path() == "/hub/api/v2/tool-proxy/close-crm/v1/leads"));
        // A chunk size past what memory can count is refused, not wrapped.
        let huge = format!(
            "POST /api/v2/tool-proxy/close-crm/mcp HTTP/1.1\r\nHost: x\r\nX-Api-Key: {s}\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nh\r\nffffffffffffffff\r\n"
        );
        let refused = call(relay.base(), &huge).await;
        assert!(refused.starts_with("HTTP/1.1 413"), "{refused}");
        let chunked = format!(
            "POST /api/v2/tool-proxy/close-crm/mcp HTTP/1.1\r\nHost: x\r\nX-Api-Key: {s}\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
        );
        let answer = call(relay.base(), &chunked).await;
        assert!(answer.starts_with("HTTP/1.1 200"), "{answer}");
        let got = seen.lock().unwrap().clone();
        assert_eq!(got.len(), 1);
        assert!(got[0].contains("x-api-key: tpx1.live.mac"), "{}", got[0]);
        assert!(got[0].ends_with("\r\n\r\nhello world"), "{}", got[0]);
    }
}
