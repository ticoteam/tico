//! Antigravity through a plan exit. agy is a Go binary and honours HTTPS_PROXY, so a turn on another computer points it
//! at a proxy on 127.0.0.1 (`serve_local`, behind the turn's own token and OS user). Each connection agy opens to a
//! Google host goes through the relay to the plan's exit, which dials that host on 443 and moves the bytes: agy's own
//! TLS, end to end, so Google sees one address for the plan whichever computer runs the turn. Every other host (an MCP
//! server, a page a tool reads) is dialled from here, as agy would without the proxy.
//!
//! Unlike Claude and Codex no credential crosses the tunnel: agy signs in with the plan's file in the turn's home
//! (model_subscriptions.rs TURN_HOMES), and its refreshes, being connections to Google, go through the exit too. The
//! exit (`serve_exit`) dials only a Google host on 443 at a public address (browser_exit::dial).
use super::*;

/// The proxy's user name in HTTPS_PROXY; the turn's token is its password.
pub(super) const USER: &str = "tico";
const ESTABLISHED: &[u8] = b"HTTP/1.1 200 Connection established\r\n\r\n";
/// The domains whose connections go through the exit: Google's APIs, sign-in, account pictures and Antigravity's own.
const GOOGLE: &[&str] = &[
    "googleapis.com",
    "google.com",
    "googleusercontent.com",
    "gstatic.com",
    "google",
];

/// Whether `host` is Google's: its connections go through the exit, never from the turn's computer.
pub(crate) fn google(host: &str) -> bool {
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    GOOGLE.iter().any(|domain| {
        host.strip_suffix(domain)
            .is_some_and(|rest| rest.ends_with('.'))
    })
}

#[derive(Debug, PartialEq)]
enum Target {
    Connect {
        host: String,
        port: u16,
    },
    /// An absolute-form plain-http request, sent on as `head` (origin-form, one request) to the host.
    Plain {
        host: String,
        port: u16,
        head: Vec<u8>,
    },
}

fn authority(text: &str, default: Option<u16>) -> Option<(String, u16)> {
    let (host, port) = if let Some(rest) = text.strip_prefix('[') {
        let (host, after) = rest.split_once(']')?;
        match after.strip_prefix(':') {
            Some(p) => (host, p.parse().ok()?),
            None if after.is_empty() => (host, default?),
            None => return None,
        }
    } else {
        match text.rsplit_once(':') {
            Some((h, p)) => (h, p.parse().ok()?),
            None => (text, default?),
        }
    };
    (crate::browser_exit::valid_host(host) && port > 0).then(|| (host.to_ascii_lowercase(), port))
}

fn authorized(value: &str, token: &str) -> bool {
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    let Some(encoded) = value.trim().strip_prefix("Basic ") else {
        return false;
    };
    let decoded = STANDARD.decode(encoded.trim()).unwrap_or_default();
    same(
        std::str::from_utf8(&decoded).unwrap_or_default(),
        &format!("{USER}:{token}"),
    )
}

/// The request agy sent the proxy, or the status and words to refuse it with.
fn parse(head: &[u8], token: &str) -> Result<Target, (u16, &'static str)> {
    let text = std::str::from_utf8(head).map_err(|_| (400, BAD_REQUEST))?;
    let mut lines = text.split("\r\n");
    let mut parts = lines.next().unwrap_or_default().split(' ');
    let (method, target, version) = match (parts.next(), parts.next(), parts.next(), parts.next()) {
        (Some(m), Some(t), Some(v), None) if v.starts_with("HTTP/1.") => (m, t, v),
        _ => return Err((400, BAD_REQUEST)),
    };
    let headers: Vec<(&str, &str)> = lines
        .filter(|l| !l.is_empty())
        .map(|l| l.split_once(':').unwrap_or((l, "")))
        .collect();
    if !headers
        .iter()
        .any(|(n, v)| n.trim().eq_ignore_ascii_case("proxy-authorization") && authorized(v, token))
    {
        return Err((407, "model_exit_forbidden"));
    }
    if method == "CONNECT" {
        let (host, port) = authority(target, None).ok_or((400, BAD_REQUEST))?;
        return Ok(Target::Connect { host, port });
    }
    let rest = target.strip_prefix("http://").ok_or((400, BAD_REQUEST))?;
    let (place, path) = rest
        .find('/')
        .map_or((rest, "/"), |i| (&rest[..i], &rest[i..]));
    let (host, port) = authority(place, Some(80)).ok_or((400, BAD_REQUEST))?;
    let mut out = format!("{method} {path} {version}\r\n");
    for (name, value) in headers {
        let lower = name.trim().to_ascii_lowercase();
        if !matches!(
            lower.as_str(),
            "proxy-connection" | "proxy-authorization" | "connection" | "keep-alive"
        ) {
            out.push_str(&format!("{name}:{value}\r\n"));
        }
    }
    out.push_str("Connection: close\r\n\r\n");
    Ok(Target::Plain {
        host,
        port,
        head: out.into_bytes(),
    })
}

async fn refuse(tcp: &mut TcpStream, status: u16, code: &str) -> io::Result<()> {
    let body = json!({"error": {"code": code}}).to_string();
    let reason = match status {
        400 => "Bad Request",
        403 => "Forbidden",
        407 => "Proxy Authentication Required",
        _ => "Bad Gateway",
    };
    let challenge = if status == 407 {
        "Proxy-Authenticate: Basic realm=\"tico\"\r\n"
    } else {
        ""
    };
    let head = format!(
        "HTTP/1.1 {status} {reason}\r\n{challenge}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    tcp.write_all(head.as_bytes()).await?;
    tcp.write_all(body.as_bytes()).await?;
    tcp.shutdown().await
}

async fn direct(
    mut tcp: TcpStream,
    host: &str,
    port: u16,
    first: &[u8],
    established: bool,
) -> io::Result<()> {
    let mut upstream = match tokio::time::timeout(TIME, TcpStream::connect((host, port))).await {
        Ok(Ok(upstream)) => upstream,
        _ => return refuse(&mut tcp, 502, UNAVAILABLE).await,
    };
    if established {
        tcp.write_all(ESTABLISHED).await?;
    }
    upstream.write_all(first).await?;
    let _ = tokio::io::copy_bidirectional(&mut tcp, &mut upstream).await;
    Ok(())
}

/// One connection of agy's on the turn's computer.
pub(super) async fn serve_local(mut tcp: TcpStream, turn: &Turn) -> io::Result<()> {
    let Ok(Some((head, rest))) = tokio::time::timeout(TIME, read_head(&mut tcp)).await else {
        return Ok(());
    };
    match parse(&head, &turn.token) {
        Err((status, code)) => refuse(&mut tcp, status, code).await,
        Ok(Target::Connect { host, port: 443 }) if google(&host) => {
            through_exit(tcp, turn, &host, rest).await
        }
        // Google's connections leave from the exit or not at all.
        Ok(Target::Connect { host, .. } | Target::Plain { host, .. }) if google(&host) => {
            refuse(&mut tcp, 403, BAD_REQUEST).await
        }
        Ok(Target::Connect { host, port }) => direct(tcp, &host, port, &rest, true).await,
        Ok(Target::Plain { host, port, head }) => {
            direct(tcp, &host, port, &[head, rest].concat(), false).await
        }
    }
}

async fn through_exit(
    mut tcp: TcpStream,
    turn: &Turn,
    host: &str,
    rest: Vec<u8>,
) -> io::Result<()> {
    let request = turn.transport.connection();
    let mut ws = match open(turn).await {
        Ok(ws) => ws,
        Err(code) => {
            record_refusal(Some(request), code);
            return refuse(&mut tcp, 502, code).await;
        }
    };
    let code = match ws
        .send(Message::Binary(format!("{host}:443").into_bytes().into()))
        .await
    {
        Err(_) => UNAVAILABLE,
        Ok(()) => match tokio::time::timeout(TIME, next_data(&mut ws)).await {
            Ok(Some(Message::Binary(bytes))) if bytes.as_ref() == ESTABLISHED => {
                request.settle(false);
                tcp.write_all(ESTABLISHED).await?;
                if !rest.is_empty() && ws.send(Message::Binary(rest.into())).await.is_err() {
                    return tcp.shutdown().await;
                }
                crate::browser_exit::pump(tcp, ws).await;
                return Ok(());
            }
            Ok(Some(Message::Text(text))) => refusal(&text),
            Ok(Some(Message::Close(Some(frame)))) => error_code(&frame.reason),
            _ => UNAVAILABLE,
        },
    };
    record_refusal(Some(request), code);
    refuse(&mut tcp, 502, code).await
}

/// The exit's side, after it redeemed the tunnel: the Google host the turn asks for, dialled here, and the socket to
/// move the bytes over once the turn is told it is through.
pub(super) async fn serve_exit(ws: &mut Socket) -> Result<TcpStream, &'static str> {
    let Ok(Some(Message::Binary(target))) = tokio::time::timeout(TIME, next_data(ws)).await else {
        return Err(BAD_REQUEST);
    };
    let host = std::str::from_utf8(&target)
        .ok()
        .and_then(|t| t.strip_suffix(":443"))
        .filter(|h| crate::browser_exit::valid_host(h) && google(h))
        .ok_or(BAD_REQUEST)?;
    let tcp = dial(host).await.ok_or(UNAVAILABLE)?;
    ws.send(Message::Binary(Bytes::from_static(ESTABLISHED)))
        .await
        .map_err(|_| UNAVAILABLE)?;
    Ok(tcp)
}

#[cfg(test)]
pub(super) static TEST_DIAL: Mutex<Option<std::net::SocketAddr>> = Mutex::new(None);

async fn dial(host: &str) -> Option<TcpStream> {
    #[cfg(test)]
    {
        let test = *TEST_DIAL.lock().unwrap();
        if let Some(addr) = test {
            return TcpStream::connect(addr).await.ok();
        }
    }
    crate::browser_exit::dial(host, 443).await.ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn basic(token: &str) -> String {
        use base64::{engine::general_purpose::STANDARD, Engine as _};
        format!("Basic {}", STANDARD.encode(format!("{USER}:{token}")))
    }

    #[test]
    fn only_google_hosts_go_through_the_exit() {
        for host in [
            "daily-cloudcode-pa.googleapis.com",
            "oauth2.googleapis.com",
            "www.googleapis.com",
            "accounts.google.com",
            "lh3.googleusercontent.com",
            "antigravity.google",
            "AICODE.GOOGLEAPIS.COM.",
        ] {
            assert!(google(host), "{host}");
        }
        for host in [
            "googleapis.com.evil.example",
            "notgoogleapis.com",
            "google",
            "hub.tico.example",
            "142.250.0.1",
            "evilgoogle.com",
        ] {
            assert!(!google(host), "{host}");
        }
    }

    #[test]
    fn the_proxy_takes_only_the_turns_token() {
        let connect = |auth: &str| {
            format!("CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\nHost: oauth2.googleapis.com:443\r\n{auth}")
        };
        assert_eq!(
            parse(
                connect(&format!("Proxy-Authorization: {}\r\n", basic("t0k"))).as_bytes(),
                "t0k"
            ),
            Ok(Target::Connect {
                host: "oauth2.googleapis.com".into(),
                port: 443
            })
        );
        for auth in [
            String::new(),
            format!("Proxy-Authorization: {}\r\n", basic("other")),
            "Proxy-Authorization: Bearer t0k\r\n".into(),
        ] {
            assert_eq!(
                parse(connect(&auth).as_bytes(), "t0k"),
                Err((407, "model_exit_forbidden"))
            );
        }
    }

    #[test]
    fn plain_http_is_sent_on_one_request_without_the_proxy_headers() {
        let head = format!(
            "GET http://mcp.example:8080/x?y=1 HTTP/1.1\r\nHost: mcp.example:8080\r\nProxy-Authorization: {}\r\nProxy-Connection: keep-alive\r\nAccept: */*",
            basic("t0k")
        );
        let Ok(Target::Plain { host, port, head }) = parse(head.as_bytes(), "t0k") else {
            panic!("not plain");
        };
        assert_eq!((host.as_str(), port), ("mcp.example", 8080));
        assert_eq!(
            String::from_utf8(head).unwrap(),
            "GET /x?y=1 HTTP/1.1\r\nHost: mcp.example:8080\r\nAccept: */*\r\nConnection: close\r\n\r\n"
        );
    }
}
