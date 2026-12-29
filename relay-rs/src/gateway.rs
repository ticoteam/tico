//! Keep the public origin unchanged without another proxy container.
use super::{browser, runner, App};
use axum::{
    body::Body,
    extract::{ws::WebSocketUpgrade, ConnectInfo, Request, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
    Router,
};
use std::net::{IpAddr, SocketAddr};

#[derive(Clone)]
pub(super) struct Network {
    address: IpAddr,
    prefix: u8,
}

/// An IPv4-mapped IPv6 address (`::ffff:a.b.c.d`, a dual-stack socket's IPv4 peer) as the IPv4 address it is.
fn canonical(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4).unwrap_or(ip),
        IpAddr::V4(_) => ip,
    }
}

impl Network {
    fn contains(&self, ip: IpAddr) -> bool {
        match (self.address, canonical(ip)) {
            (IpAddr::V4(net), IpAddr::V4(ip)) => {
                let mask = u32::MAX.checked_shl(32 - self.prefix as u32).unwrap_or(0);
                u32::from(net) & mask == u32::from(ip) & mask
            }
            (IpAddr::V6(net), IpAddr::V6(ip)) => {
                let mask = u128::MAX.checked_shl(128 - self.prefix as u32).unwrap_or(0);
                u128::from(net) & mask == u128::from(ip) & mask
            }
            _ => false,
        }
    }
}

/// The request header that names the client address when the peer is trusted (TICO_CLIENT_IP_HEADER, read as
/// backend/config.py reads it).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum ClientIpHeader {
    XForwardedFor,
    CfConnectingIp,
}

pub(super) fn client_ip_header(value: &str) -> Result<ClientIpHeader, String> {
    match value.trim().to_ascii_lowercase().as_str() {
        "" | "x-forwarded-for" => Ok(ClientIpHeader::XForwardedFor),
        "cf-connecting-ip" => Ok(ClientIpHeader::CfConnectingIp),
        _ => Err("TICO_CLIENT_IP_HEADER is x-forwarded-for or cf-connecting-ip".into()),
    }
}

pub(super) fn trusted_proxies(value: &str) -> Result<Vec<Network>, String> {
    value
        .split(',')
        .map(str::trim)
        .filter(|v| !v.is_empty())
        .map(|v| {
            let (address, prefix) = v
                .split_once('/')
                .map(|(a, p)| (a, Some(p)))
                .unwrap_or((v, None));
            let parsed: IpAddr = address
                .parse()
                .map_err(|_| "Invalid TICO_TRUSTED_PROXIES")?;
            let max = if parsed.is_ipv4() { 32 } else { 128 };
            let prefix = prefix
                .map(|p| p.parse::<u8>())
                .transpose()
                .map_err(|_| "Invalid proxy prefix")?
                .unwrap_or(max);
            if prefix > max {
                return Err("Invalid proxy prefix".into());
            }
            // A mapped range (::ffff:a.b.c.d/96 or longer) is the IPv4 range it maps, as peers are compared unwrapped.
            let address = canonical(parsed);
            let prefix = if address != parsed {
                if prefix < 96 {
                    return Ok(Network {
                        address: parsed,
                        prefix,
                    });
                }
                prefix - 96
            } else {
                prefix
            };
            Ok(Network { address, prefix })
        })
        .collect()
}

fn client_headers(headers: &mut HeaderMap, peer: IpAddr, trusted: &[Network]) {
    let peer = canonical(peer);
    if trusted.iter().any(|network| network.contains(peer)) {
        let chain = headers
            .get_all("x-forwarded-for")
            .iter()
            .filter_map(|h| h.to_str().ok())
            .map(str::trim)
            .filter(|h| !h.is_empty())
            .collect::<Vec<_>>()
            .join(", ");
        let forwarded = if chain.is_empty() {
            peer.to_string()
        } else {
            format!("{chain}, {peer}")
        };
        if let Ok(value) = forwarded.parse() {
            headers.insert("x-forwarded-for", value);
        }
    } else {
        for name in [
            "forwarded",
            "x-forwarded-for",
            "x-forwarded-proto",
            "x-forwarded-host",
            "x-real-ip",
            "cf-connecting-ip",
        ] {
            headers.remove(name);
        }
        headers.insert("x-forwarded-for", peer.to_string().parse().unwrap());
        headers.insert("x-forwarded-proto", "http".parse().unwrap());
    }
}

/// The address a request came from: the peer, or, when the peer is a trusted proxy (Caddy, cloudflared), the address
/// its client header names (the nearest untrusted X-Forwarded-For hop, or CF-Connecting-IP). None when an
/// X-Forwarded-For chain cannot be read.
pub(super) fn client_ip(
    headers: &HeaderMap,
    peer: IpAddr,
    trusted: &[Network],
    mode: ClientIpHeader,
) -> Option<IpAddr> {
    let peer = canonical(peer);
    if !trusted.iter().any(|network| network.contains(peer)) {
        return Some(peer);
    }
    if mode == ClientIpHeader::CfConnectingIp {
        // As backend/client_ip.py: a missing, oversized or unreadable value is the peer.
        let single = headers
            .get("cf-connecting-ip")
            .and_then(|h| h.to_str().ok())
            .filter(|h| !h.is_empty() && h.len() <= 2048)
            .and_then(|h| h.trim().parse::<IpAddr>().ok());
        return Some(single.map(canonical).unwrap_or(peer));
    }
    let chain = headers
        .get_all("x-forwarded-for")
        .iter()
        .map(|h| h.to_str().ok())
        .collect::<Option<Vec<_>>>()?
        .join(",");
    let mut nearest = peer;
    for hop in chain
        .split(',')
        .map(str::trim)
        .filter(|h| !h.is_empty())
        .rev()
    {
        nearest = canonical(hop.parse().ok()?);
        if !trusted.iter().any(|network| network.contains(nearest)) {
            break;
        }
    }
    Some(nearest)
}

/// The exit computer's link, told the address it connects from (exit.rs `hello`).
async fn exit_link(
    State(app): State<App>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    let seen = client_ip(
        &headers,
        peer.ip(),
        &app.trusted_proxies,
        app.client_ip_header,
    );
    super::exit::link_seen(app, headers, ws, seen).await
}

/// The address an exit computer's request came from (exit.rs `seen`).
async fn exit_seen(
    State(app): State<App>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
) -> Response {
    let seen = client_ip(
        &headers,
        peer.ip(),
        &app.trusted_proxies,
        app.client_ip_header,
    );
    super::exit::seen(app, headers, seen).await
}

fn strip_hop_headers(headers: &mut HeaderMap) {
    let nominated: Vec<String> = headers
        .get_all("connection")
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .map(str::to_owned)
        .collect();
    for name in nominated {
        headers.remove(name.as_str());
    }
    for name in [
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    ] {
        headers.remove(name);
    }
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

fn percent_decode(input: &str) -> Result<String, ()> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                return Err(());
            }
            let hi = hex_value(bytes[i + 1]).ok_or(())?;
            let lo = hex_value(bytes[i + 2]).ok_or(())?;
            out.push((hi << 4) | lo);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).map_err(|_| ())
}

fn validated_target(python: &str, path_and_query: &str) -> Result<reqwest::Url, StatusCode> {
    if !path_and_query.starts_with('/') {
        return Err(StatusCode::BAD_REQUEST);
    }
    let target = reqwest::Url::parse(&format!("{python}{path_and_query}"))
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    let decoded = percent_decode(target.path()).map_err(|_| StatusCode::BAD_REQUEST)?;
    if decoded.split(['/', '\\']).any(|segment| segment == "..") {
        return Err(StatusCode::BAD_REQUEST);
    }
    let normalized = decoded.trim_start_matches('/');
    if normalized == "control"
        || normalized.starts_with("control/")
        || normalized == "_tico"
        || normalized.starts_with("_tico/")
    {
        return Err(StatusCode::FORBIDDEN);
    }
    Ok(target)
}

async fn forward(
    State(app): State<App>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    request: Request,
) -> Response {
    let path_and_query = request
        .uri()
        .path_and_query()
        .map(|p| p.as_str())
        .unwrap_or("/");
    let target = match validated_target(&app.python, path_and_query) {
        Ok(url) => url,
        Err(status) => {
            // The refusal leaves the request body unread, so the server may drop the connection after it; saying so
            // keeps a client from sending its next request on a connection that closes without an answer.
            return (status, [(header::CONNECTION, "close")]).into_response();
        }
    };
    let (mut parts, body) = request.into_parts();
    strip_hop_headers(&mut parts.headers);
    client_headers(&mut parts.headers, peer.ip(), &app.trusted_proxies);
    let response = app
        .proxy
        .request(parts.method, target)
        .headers(parts.headers)
        .body(reqwest::Body::wrap_stream(body.into_data_stream()))
        .send()
        .await;
    match response {
        Ok(response) => {
            let status = response.status();
            let mut headers = response.headers().clone();
            strip_hop_headers(&mut headers);
            let mut output = Response::new(Body::from_stream(response.bytes_stream()));
            *output.status_mut() = status;
            *output.headers_mut() = headers;
            output
        }
        Err(_) => StatusCode::BAD_GATEWAY.into_response(),
    }
}

pub(super) fn routes(app: App) -> Router {
    Router::new()
        .route("/api/v2/runners/{rid}/screen/ws", get(browser))
        .route("/api/v2/runners/me/screen/{sid}/ws", get(runner))
        .route("/api/v2/runners/me/browser-exit/ws", get(exit_link))
        .route("/api/v2/runners/me/browser-exit/seen", get(exit_seen))
        .route(
            "/api/v2/runners/me/browser-exit/tunnels/{tid}/ws",
            get(super::exit::client),
        )
        .route(
            "/api/v2/runners/me/browser-exit/tunnels/{tid}/exit",
            get(super::exit::exit_side),
        )
        .fallback(forward)
        .with_state(app)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_configured_proxies_preserve_client_headers() {
        let trusted = trusted_proxies("127.0.0.1/32,172.20.0.2/32").unwrap();
        let mut headers = HeaderMap::new();
        headers.insert("x-forwarded-for", "198.51.100.9".parse().unwrap());
        headers.insert("cf-connecting-ip", "198.51.100.9".parse().unwrap());
        client_headers(&mut headers, "172.20.0.2".parse().unwrap(), &trusted);
        assert_eq!(headers["x-forwarded-for"], "198.51.100.9, 172.20.0.2");
        assert!(headers.contains_key("cf-connecting-ip"));
        client_headers(&mut headers, "203.0.113.8".parse().unwrap(), &trusted);
        assert_eq!(headers["x-forwarded-for"], "203.0.113.8");
        assert!(!headers.contains_key("cf-connecting-ip"));
    }

    #[test]
    fn the_client_address_is_the_peer_or_the_nearest_untrusted_forwarded_hop() {
        let trusted = trusted_proxies("127.0.0.1/32,172.20.0.0/24").unwrap();
        let empty = HeaderMap::new();
        let ip = |s: &str| s.parse::<IpAddr>().unwrap();
        // An untrusted peer is the client, whatever it claims.
        let mut claims = HeaderMap::new();
        claims.insert("x-forwarded-for", "198.51.100.9".parse().unwrap());
        assert_eq!(
            client_ip(
                &claims,
                ip("81.2.69.160"),
                &trusted,
                ClientIpHeader::XForwardedFor
            ),
            Some(ip("81.2.69.160"))
        );
        // Behind Caddy and cloudflared: the hop before the trusted ones, never a spoofed first entry.
        let mut chain = HeaderMap::new();
        chain.insert(
            "x-forwarded-for",
            "10.9.9.9, 81.2.69.160, 172.20.0.3".parse().unwrap(),
        );
        assert_eq!(
            client_ip(
                &chain,
                ip("172.20.0.2"),
                &trusted,
                ClientIpHeader::XForwardedFor
            ),
            Some(ip("81.2.69.160"))
        );
        let mut mapped = HeaderMap::new();
        mapped.insert("x-forwarded-for", "::ffff:81.2.69.160".parse().unwrap());
        assert_eq!(
            client_ip(
                &mapped,
                ip("::ffff:127.0.0.1"),
                &trusted,
                ClientIpHeader::XForwardedFor
            ),
            Some(ip("81.2.69.160"))
        );
        assert_eq!(
            client_ip(
                &empty,
                ip("127.0.0.1"),
                &trusted,
                ClientIpHeader::XForwardedFor
            ),
            Some(ip("127.0.0.1"))
        );
        let mut junk = HeaderMap::new();
        junk.insert(
            "x-forwarded-for",
            "81.2.69.160, not-an-address".parse().unwrap(),
        );
        assert_eq!(
            client_ip(
                &junk,
                ip("127.0.0.1"),
                &trusted,
                ClientIpHeader::XForwardedFor
            ),
            None
        );
    }

    #[test]
    fn ipv4_mapped_peers_are_their_ipv4_addresses() {
        let trusted = trusted_proxies("172.20.0.2/32,::ffff:10.1.0.0/112").unwrap();
        assert!(trusted[0].contains("::ffff:172.20.0.2".parse().unwrap()));
        assert!(!trusted[0].contains("::ffff:172.20.0.3".parse().unwrap()));
        assert!(trusted[1].contains("10.1.200.7".parse().unwrap()));
        let mut headers = HeaderMap::new();
        headers.insert("x-forwarded-for", "198.51.100.9".parse().unwrap());
        client_headers(&mut headers, "::ffff:172.20.0.2".parse().unwrap(), &trusted);
        assert_eq!(headers["x-forwarded-for"], "198.51.100.9, 172.20.0.2");
        client_headers(
            &mut headers,
            "::ffff:203.0.113.8".parse().unwrap(),
            &trusted,
        );
        assert_eq!(headers["x-forwarded-for"], "203.0.113.8");
    }

    #[test]
    fn cloudflare_mode_reads_the_single_connecting_address_from_a_trusted_peer() {
        use ClientIpHeader::{CfConnectingIp, XForwardedFor};
        let trusted = trusted_proxies("127.0.0.1/32,172.20.0.0/24").unwrap();
        let ip = |s: &str| s.parse::<IpAddr>().unwrap();
        let with = |name: &'static str, value: &str| {
            let mut headers = HeaderMap::new();
            headers.insert(name, value.parse().unwrap());
            headers
        };
        // Cloudflare tunnel to Caddy: the client is in CF-Connecting-IP, and X-Forwarded-For has only proxy hops.
        let mut both = with("cf-connecting-ip", "81.2.69.160");
        both.insert("x-forwarded-for", "172.20.0.3".parse().unwrap());
        assert_eq!(
            client_ip(&both, ip("127.0.0.1"), &trusted, CfConnectingIp),
            Some(ip("81.2.69.160"))
        );
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", " 81.2.69.160 "),
                ip("127.0.0.1"),
                &trusted,
                CfConnectingIp
            ),
            Some(ip("81.2.69.160"))
        );
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", "::ffff:81.2.69.160"),
                ip("127.0.0.1"),
                &trusted,
                CfConnectingIp
            ),
            Some(ip("81.2.69.160"))
        );
        // A missing, empty, oversized or unparseable value is the peer, as in backend/client_ip.py.
        let empty = HeaderMap::new();
        assert_eq!(
            client_ip(&empty, ip("127.0.0.1"), &trusted, CfConnectingIp),
            Some(ip("127.0.0.1"))
        );
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", ""),
                ip("127.0.0.1"),
                &trusted,
                CfConnectingIp
            ),
            Some(ip("127.0.0.1"))
        );
        let oversized = format!("81.2.69.160{}", " ".repeat(2040));
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", &oversized),
                ip("127.0.0.1"),
                &trusted,
                CfConnectingIp
            ),
            Some(ip("127.0.0.1"))
        );
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", "81.2.69.160, 10.9.9.9"),
                ip("127.0.0.1"),
                &trusted,
                CfConnectingIp
            ),
            Some(ip("127.0.0.1"))
        );
        // An untrusted peer is the client, whatever header it sends.
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", "198.51.100.9"),
                ip("203.0.113.8"),
                &trusted,
                CfConnectingIp
            ),
            Some(ip("203.0.113.8"))
        );
        // X-Forwarded-For mode ignores CF-Connecting-IP.
        assert_eq!(
            client_ip(
                &with("cf-connecting-ip", "81.2.69.160"),
                ip("127.0.0.1"),
                &trusted,
                XForwardedFor
            ),
            Some(ip("127.0.0.1"))
        );
    }

    #[test]
    fn client_ip_header_is_one_of_the_two_names_the_server_accepts() {
        use ClientIpHeader::{CfConnectingIp, XForwardedFor};
        assert_eq!(client_ip_header(""), Ok(XForwardedFor));
        assert_eq!(client_ip_header("  "), Ok(XForwardedFor));
        assert_eq!(client_ip_header(" X-Forwarded-For "), Ok(XForwardedFor));
        assert_eq!(client_ip_header("CF-Connecting-IP\n"), Ok(CfConnectingIp));
        assert!(client_ip_header("x-real-ip").is_err());
        assert!(client_ip_header("cf-connecting-ip,x-forwarded-for").is_err());
    }

    #[test]
    fn multiple_x_forwarded_for_headers_are_joined_before_appending_the_trusted_peer() {
        let trusted = trusted_proxies("127.0.0.1/32,172.20.0.2/32").unwrap();
        let mut headers = HeaderMap::new();
        headers.append("x-forwarded-for", "10.9.9.9".parse().unwrap());
        headers.append("x-forwarded-for", "81.2.69.160".parse().unwrap());
        client_headers(&mut headers, "172.20.0.2".parse().unwrap(), &trusted);
        let values: Vec<&str> = headers
            .get_all("x-forwarded-for")
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect();
        assert_eq!(values, vec!["10.9.9.9, 81.2.69.160, 172.20.0.2"]);
        assert_eq!(
            client_ip(
                &headers,
                "127.0.0.1".parse().unwrap(),
                &trusted,
                ClientIpHeader::XForwardedFor
            ),
            Some("81.2.69.160".parse().unwrap())
        );
    }

    #[test]
    fn strip_hop_headers_removes_headers_named_across_all_connection_headers() {
        let mut headers = HeaderMap::new();
        headers.append("connection", "keep-alive".parse().unwrap());
        headers.append("connection", "X-Smuggled-Hop, x-other-hop".parse().unwrap());
        headers.insert("x-smuggled-hop", "forged".parse().unwrap());
        headers.insert("x-other-hop", "forged-2".parse().unwrap());
        headers.insert("x-keep-me", "ok".parse().unwrap());
        strip_hop_headers(&mut headers);
        assert!(!headers.contains_key("connection"));
        assert!(!headers.contains_key("x-smuggled-hop"));
        assert!(!headers.contains_key("x-other-hop"));
        assert_eq!(headers["x-keep-me"], "ok");
    }

    #[test]
    fn ipv6_and_ipv4_mapped_cidr_matching() {
        let trusted =
            trusted_proxies("2001:db8::/32,::ffff:10.0.0.0/104,::ffff:10.0.0.0/64").unwrap();

        // Standard IPv6 CIDR (2001:db8::/32).
        assert!(trusted[0].contains("2001:db8::1".parse().unwrap()));
        assert!(trusted[0].contains("2001:db8:ffff::1".parse().unwrap()));
        assert!(!trusted[0].contains("2001:db9::1".parse().unwrap()));
        assert!(!trusted[0].contains("10.0.0.1".parse().unwrap()));

        // IPv4-mapped IPv6 range >= /96 (::ffff:10.0.0.0/104 -> 10.0.0.0/8).
        assert!(trusted[1].contains("10.255.0.1".parse().unwrap()));
        assert!(trusted[1].contains("::ffff:10.2.3.4".parse().unwrap()));
        assert!(!trusted[1].contains("11.0.0.1".parse().unwrap()));
        assert!(!trusted[1].contains("::ffff:11.0.0.1".parse().unwrap()));

        // IPv4-mapped IPv6 prefix < /96 stays an IPv6 range and does not match unwrapped IPv4 peers.
        assert!(trusted[2].contains("0:0:0:0:1234::1".parse().unwrap()));
        assert!(!trusted[2].contains("2001:db8::1".parse().unwrap()));
        assert!(!trusted[2].contains("10.0.0.1".parse().unwrap()));
        assert!(!trusted[2].contains("::ffff:10.0.0.1".parse().unwrap()));
    }

    async fn send_raw_get(addr: SocketAddr, target: &str) -> (u16, String) {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let mut stream = tokio::net::TcpStream::connect(addr).await.unwrap();
        let req = format!("GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n");
        stream.write_all(req.as_bytes()).await.unwrap();
        let mut raw = Vec::new();
        stream.read_to_end(&mut raw).await.unwrap();
        let text = String::from_utf8(raw).unwrap();
        let (head, body) = text.split_once("\r\n\r\n").unwrap();
        let status = head
            .lines()
            .next()
            .unwrap()
            .split_whitespace()
            .nth(1)
            .unwrap()
            .parse::<u16>()
            .unwrap();
        (status, body.to_owned())
    }

    #[tokio::test]
    async fn forward_blocks_internal_paths_after_normalization_and_decoding() {
        use std::sync::{
            atomic::{AtomicUsize, Ordering},
            Arc, Mutex,
        };

        let hits = Arc::new(AtomicUsize::new(0));
        let upstream_hits = hits.clone();
        let upstream = Router::new().fallback(move |req: Request| {
            let hits = upstream_hits.clone();
            async move {
                hits.fetch_add(1, Ordering::SeqCst);
                req.uri()
                    .path_and_query()
                    .map(|pq| pq.as_str().to_owned())
                    .unwrap_or_else(|| "/".to_owned())
            }
        });
        let upstream_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let upstream_addr = upstream_listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(upstream_listener, upstream).await;
        });

        let app = App {
            hub: Arc::new(Mutex::new(super::super::Hub::new())),
            key: Arc::new("k".repeat(32)),
            python: Arc::new(format!("http://{upstream_addr}")),
            http: super::super::tls::http_builder().build().unwrap(),
            proxy: super::super::tls::http_builder()
                .no_proxy()
                .build()
                .unwrap(),
            trusted_proxies: Arc::new(Vec::new()),
            client_ip_header: ClientIpHeader::XForwardedFor,
        };
        let gateway_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let gateway_addr = gateway_listener.local_addr().unwrap();
        let gateway = routes(app);
        tokio::spawn(async move {
            let _ = axum::serve(
                gateway_listener,
                gateway.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .await;
        });

        for blocked in [
            "/_tico",
            "/_tico/screen/v1/authorize",
            "/control",
            "/control/v1/hello",
            "/a/../_tico/screen/v1/authorize",
            "/%5ftico/screen/v1/authorize",
            "/%5Ftico/screen/v1/authorize",
            "/a/../control/v1/hello",
            "///_tico/screen/v1/authorize",
            "/%2f_tico/screen/v1/authorize",
            "/%63ontrol/v1/hello",
        ] {
            let (status, _) = send_raw_get(gateway_addr, blocked).await;
            assert_eq!(status, 403, "expected 403 for {blocked}");
        }

        for invalid in ["/%ZZ/bad", "/foo%2", "/a/..%2f_tico/screen"] {
            let (status, _) = send_raw_get(gateway_addr, invalid).await;
            assert_eq!(status, 400, "expected 400 for {invalid}");
        }

        assert_eq!(
            hits.load(Ordering::SeqCst),
            0,
            "blocked/invalid requests must not reach upstream"
        );

        for allowed in [
            "/api/v2/health",
            "/controller/status",
            "/api/v2/health?next=/_tico/x",
        ] {
            let (status, body) = send_raw_get(gateway_addr, allowed).await;
            assert_eq!(status, 200, "expected 200 for {allowed}");
            assert_eq!(body, allowed);
        }
        assert_eq!(hits.load(Ordering::SeqCst), 3);
    }
}
